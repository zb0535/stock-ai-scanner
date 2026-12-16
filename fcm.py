"""AI 모의투자 체결 FCM 푸시 알림 — Firebase Admin 초기화·발송·토큰 정리.

설계 원칙
- **키는 환경변수에서만 읽는다**: `FIREBASE_SERVICE_ACCOUNT_JSON`(JSON 문자열 전체 또는 base64)을
  먼저 보고, 없으면 `FIREBASE_CREDENTIALS_PATH`(파일 경로)를 쓴다. 키 JSON은 절대 Git에 올리지
  않는다(`.gitignore`의 `*firebase-adminsdk*.json`). 응답·로그에는 키 본문을 남기지 않는다.
- **설정이 없어도 서버는 산다**: 키가 없거나 SDK 초기화에 실패하면 `configured: false`로
  `skipped`만 돌려주고 로그 한 줄만 남긴다. 모의투자 매매는 그대로 돌아간다.
- **발송이 매매를 막지 않는다**: 모든 예외는 여기서 흡수한다. 발송은 별도 스레드에서 최대
  `SEND_TIMEOUT_SEC`만 기다리므로 FCM이 느려도 `run_paper_trading`의 실행 락이 묶이지 않는다.
- **죽은 토큰은 스스로 정리한다**: `UnregisteredError`·`InvalidArgumentError`(앱 삭제·재설치·
  토큰 회전)로 실패한 토큰은 DB(`paper_fcm_tokens`)에서 지운다.

알림 문구(요청 사양)
- 단건 매수: `🤖 AI 매수 체결 · 현대글로비스` / `1주 · ₩201,500 (수수료 ₩30)`
- 단건 매도: `🤖 AI 매도 체결 · 오리온` / `순손익 +₩12,300 (+4.2%)`
- 다건: `🤖 AI 모의투자 3건 체결` / `현대글로비스 외 2건 매수 · 총 ₩681,300`
- `data`: `{"screen": "paper", "market": ...}` — 알림을 탭하면 앱이 🤖 AI 모의투자 화면으로 연다.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import threading
from typing import Any

import paper_store

logger = logging.getLogger("fcm")

CHANNEL_ID = "paper_trade_alerts"
ANDROID_CHANNEL_NAME = "AI 매매 체결 알림"
ENV_JSON = "FIREBASE_SERVICE_ACCOUNT_JSON"
ENV_PATH = "FIREBASE_CREDENTIALS_PATH"
# 발송 대기 상한(초). 넘으면 '느린 발송'으로 보고 매매 실행은 계속 진행한다.
SEND_TIMEOUT_SEC = 12.0
# FCM 메시지 수명 — 군 일과 중 오프라인 기기도 퇴근·일과 후 받을 수 있도록 24시간 유지.
MESSAGE_TTL_MINUTES = 1440
# 관망 알림 사유 한 줄 상한(글자) — 긴 시장 해설을 알림 본문에 그대로 넣지 않는다.
HOLD_REASON_MAX = 80
# 가격 안내 알림 본문 상한(글자) — 여러 주문을 이어 붙여도 한 줄로 읽히게 자른다.
PRICE_ALERT_BODY_MAX = 140
# 예약 주문용 여유 가격(±%) — 안내한 가격에 바로 지정가 주문을 걸어 둘 수 있게 상한·하한을 같이 보낸다.
# 매수는 +1%(예약 상한), 매도는 -1%(예약 하한)다.
RESERVE_PRICE_PCT = 1.0
HOLD_DEFAULT_REASON = "매수·매도 조건 미충족으로 현금 보유"

_LOCK = threading.Lock()
_APP = None
_INIT_ERROR: str | None = None
_CREDENTIAL_SOURCE: str | None = None
_PROJECT_ID: str | None = None


# --- 자격 증명 ----------------------------------------------------------------


def _decode_service_account(raw: str) -> dict | None:
    """환경변수 문자열 → 서비스 계정 dict. JSON 문자열과 base64 둘 다 받는다."""
    text = (raw or "").strip()
    if not text:
        return None
    if not text.startswith("{"):
        try:
            text = base64.b64decode(text).decode("utf-8")
        except Exception:
            return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("project_id"):
        return None
    if not (data.get("private_key") or data.get("client_email")):
        return None
    # 줄바꿈이 `\\n`으로 한 번 더 이스케이프된 경우(대시보드 복붙 사고)를 교정한다.
    key = data.get("private_key")
    if isinstance(key, str) and "\\n" in key:
        data["private_key"] = key.replace("\\n", "\n")
    return data


def credentials_source() -> str | None:
    """쓸 자격 증명의 출처(환경변수 이름). 없으면 None."""
    if (os.environ.get(ENV_JSON) or "").strip():
        return ENV_JSON
    if (os.environ.get(ENV_PATH) or "").strip():
        return ENV_PATH
    return None


def _load_credentials():
    """(credentials.Certificate, 출처) 또는 (None, 이유). 키 본문은 반환·로그에 남기지 않는다."""
    source = credentials_source()
    if source is None:
        return None, "not_configured"
    try:
        from firebase_admin import credentials
    except Exception as exc:  # firebase-admin 미설치
        return None, f"firebase_admin_missing:{type(exc).__name__}"

    if source == ENV_JSON:
        data = _decode_service_account(os.environ.get(ENV_JSON) or "")
        if data is None:
            return None, "invalid_service_account_json"
        return credentials.Certificate(data), source

    path = (os.environ.get(ENV_PATH) or "").strip()
    if not os.path.exists(path):
        return None, "credentials_path_not_found"
    try:
        return credentials.Certificate(path), source
    except Exception as exc:
        return None, f"invalid_credentials_file:{type(exc).__name__}"


def _get_app():
    """Firebase 앱(1회 초기화). 설정이 없거나 실패하면 None."""
    global _APP, _INIT_ERROR, _CREDENTIAL_SOURCE, _PROJECT_ID
    if _APP is not None:
        return _APP
    with _LOCK:
        if _APP is not None:
            return _APP
        cred, source_or_reason = _load_credentials()
        if cred is None:
            _INIT_ERROR = source_or_reason
            _CREDENTIAL_SOURCE = None
            return None
        try:
            import firebase_admin
            _APP = firebase_admin.initialize_app(cred)
            _CREDENTIAL_SOURCE = source_or_reason
            _PROJECT_ID = getattr(cred, "project_id", None)
            _INIT_ERROR = None
            logger.info("FCM 초기화 완료(프로젝트 %s, 출처 %s)", _PROJECT_ID or "?", source_or_reason)
        except Exception as exc:
            _INIT_ERROR = f"init_failed:{type(exc).__name__}"
            logger.warning("FCM 초기화 실패: %s: %s", type(exc).__name__, str(exc)[:200])
            return None
    return _APP


def is_configured() -> bool:
    """지금 푸시를 보낼 수 있는 상태인가(키가 있고 초기화가 됐는가)."""
    return _get_app() is not None


def status(db_path: str | None = None) -> dict:
    """앱·운영 확인용 상태 — 키 본문 없이 설정 여부와 등록 기기 수만 노출한다."""
    configured = is_configured()
    out = {
        "configured": configured,
        "source": _CREDENTIAL_SOURCE,
        "project_id": _PROJECT_ID,
        "channel_id": CHANNEL_ID,
    }
    # 배포 환경에 firebase-admin이 실제로 설치됐는지(키를 넣기 전에 확인할 수 있게) 버전만 노출한다.
    try:
        import firebase_admin as _sdk
        out["sdk"] = getattr(_sdk, "__version__", "installed")
    except Exception:
        out["sdk"] = None
    if not configured:
        out["reason"] = _INIT_ERROR or "not_configured"
    try:
        out["tokens"] = paper_store.count_fcm_tokens(db_path)
    except Exception as exc:
        out["tokens"] = None
        out["tokens_error"] = type(exc).__name__
    return out


def reset_init() -> None:
    """테스트·키 교체용 — 앱 핸들을 버려 다음 호출에서 다시 초기화한다."""
    global _APP, _INIT_ERROR, _CREDENTIAL_SOURCE, _PROJECT_ID
    with _LOCK:
        _APP = None
        _INIT_ERROR = None
        _CREDENTIAL_SOURCE = None
        _PROJECT_ID = None


# --- 알림 문구 ----------------------------------------------------------------


def _display_name(trade: dict) -> str:
    name = str(trade.get("name") or "").strip()
    ticker = str(trade.get("ticker") or "").strip().upper()
    return name or ticker or "종목"


def _won(value: Any) -> str:
    try:
        return f"₩{int(round(float(value))):,}"
    except (TypeError, ValueError):
        return "₩0"


def _won_signed(value: Any) -> str:
    try:
        amount = int(round(float(value)))
    except (TypeError, ValueError):
        return "₩0"
    return f"+₩{amount:,}" if amount > 0 else (f"-₩{abs(amount):,}" if amount < 0 else "₩0")


def _shares(value: Any) -> str:
    try:
        qty = float(value)
    except (TypeError, ValueError):
        return "0"
    if abs(qty - round(qty)) < 1e-6:
        return f"{int(round(qty)):,}"
    return f"{qty:,.4f}".rstrip("0").rstrip(".")


def _settle_krw(trade: dict) -> float:
    """체결이 실제로 움직인 원화 — 매수는 원금+수수료(나간 돈), 매도는 순수취액(들어온 돈)."""
    amount = float(trade.get("amount_krw") or 0.0)
    fee = float(trade.get("fee_krw") or 0.0)
    return amount + fee if str(trade.get("side") or "").upper() == "BUY" else amount - fee


def _sell_body(trade: dict) -> str:
    realized = trade.get("realized_pnl_krw")
    if realized is None:
        return f"{_shares(trade.get('shares'))}주 · 순수취 {_won(_settle_krw(trade))}"
    net = _settle_krw(trade)
    cost = net - float(realized)
    pct = (float(realized) / cost * 100.0) if cost > 0 else None
    pct_text = f" ({pct:+.1f}%)" if pct is not None else ""
    return f"순손익 {_won_signed(realized)}{pct_text}"


def _reason_snippet(trade: dict, limit: int = 110) -> str:
    """체결 사유 한 줄 — 알림 본문에 붙일 수 있게 공백을 다듬고 자른다(없으면 빈 문자열).

    v2.27 — 매수는 `[후보 10종목 중 2위 · quant 88] …`, 매도는 `손절 기준(-5%) …`·
    `AI 매도 판단: …` 꼴로 `paper_trades.reason`에 저장되므로, 알림에도 그대로 보여 준다.
    """
    text = " ".join(str(trade.get("reason") or "").split()).strip()
    if not text:
        return ""
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text


def _account_badge(markets: list[str]) -> str:
    """체결 시장 → 계좌 구분 표식(`[미국]` / `[한국]` / `[미국+한국]`)."""
    labels = {"US": "미국", "KR": "한국"}
    order = [market for market in ("US", "KR") if market in markets]
    if not order:
        return ""
    return "[" + "+".join(labels[market] for market in order) + "]"


def build_fill_message(sells: list[dict] | None, buys: list[dict] | None) -> dict:
    """체결 목록 → FCM 알림 제목·본문·data payload. 체결이 없으면 빈 dict.

    두 계좌(미국/한국)를 나란히 굴리므로, 알림만 봐도 **어느 계좌의 체결인지** 알 수 있게
    제목에 `[미국]`/`[한국]`, 본문 앞에 `미국 계좌 · `를 붙인다.
    """
    trades = list(sells or []) + list(buys or [])
    if not trades:
        return {}
    markets = sorted({str(t.get("market") or "").upper() for t in trades if t.get("market")})
    badge = _account_badge(markets)
    head = f"🤖 {badge} " if badge else "🤖 "
    account_text = (badge.strip("[]") + " 계좌 · ") if badge else ""
    data = {
        "screen": "paper",
        "market": ",".join(markets) or "ALL",
        "count": str(len(trades)),
    }

    if len(trades) == 1:
        trade = trades[0]
        name = _display_name(trade)
        why = _reason_snippet(trade)
        if str(trade.get("side") or "").upper() == "SELL":
            body = account_text + _sell_body(trade)
            if why:
                body += f"\n{why}"
                data["reason"] = why
            return {"title": f"{head}AI 매도 체결 · {name}", "body": body, "data": data}
        body = f"{_shares(trade.get('shares'))}주 · {_won(trade.get('amount_krw'))}"
        fee = float(trade.get("fee_krw") or 0.0)
        if fee > 0:
            body += f" (수수료 {_won(fee)})"
        if why:
            body += f"\n{why}"
            data["reason"] = why
        return {"title": f"{head}AI 매수 체결 · {name}",
                "body": account_text + body, "data": data}

    buy_rows = [t for t in trades if str(t.get("side") or "").upper() == "BUY"]
    sell_rows = [t for t in trades if str(t.get("side") or "").upper() == "SELL"]
    if buy_rows and not sell_rows:
        detail = f"매수 · 총 {_won(sum(_settle_krw(t) for t in buy_rows))}"
    elif sell_rows and not buy_rows:
        detail = f"매도 · 총 {_won(sum(_settle_krw(t) for t in sell_rows))}"
    else:
        detail = (f"매수 {_won(sum(_settle_krw(t) for t in buy_rows))} · "
                  f"매도 {_won(sum(_settle_krw(t) for t in sell_rows))}")
    body = f"{_display_name(trades[0])} 외 {len(trades) - 1}건 {detail}"
    # 사유가 하나라도 있으면 종목별로 한 줄씩 붙인다(최대 3건) — 여러 건이 체결된 날에도
    # "왜 샀는지·왜 팔았는지"가 알림 안에서 보이게.
    why_lines = [f"· {_display_name(t)} {'매도' if str(t.get('side') or '').upper() == 'SELL' else '매수'}"
                 f" — {why}" for t in trades[:3]
                 for why in [_reason_snippet(t, 90)] if why]
    if why_lines:
        body += "\n" + "\n".join(why_lines)
        if len(trades) > 3:
            body += f"\n· 외 {len(trades) - 3}건"
    return {"title": f"{head}AI 모의투자 {len(trades)}건 체결",
            "body": account_text + body, "data": data}


def build_hold_message(market: str, reason: str | None) -> dict:
    """AI가 **관망(현금 보유)** 판단으로 끝난 실행 → FCM 알림 제목·본문·data.

    체결 알림과 달리 “아무것도 사지도 팔지도 않았다”는 사실과 그 짧은 사유를 전한다 — 사유는
    한 줄 80자 안으로 다듬고, 없으면 기본 문장을 쓴다(알림이 비어 보이지 않게).
    """
    scope = str(market or "").strip().upper()
    scope = scope if scope in ("US", "KR") else "US"
    label = {"US": "미국", "KR": "한국"}[scope]
    text = " ".join(str(reason or "").split()).strip()
    if len(text) > HOLD_REASON_MAX:
        text = text[:HOLD_REASON_MAX - 1].rstrip() + "…"
    body = f"{label} 계좌 · {text or HOLD_DEFAULT_REASON}"
    return {
        "title": f"🤖 [{label}] AI 관망",
        "body": body,
        "data": {"screen": "paper", "market": scope, "count": "0", "action": "hold"},
    }


# --- 매수·매도 가격 안내 (v2.23) ------------------------------------------------


def _object_particle(name: str) -> str:
    """받침에 맞춰 목적격 조사를 붙인다 — `삼성전자를` / `현대글로비스를` / `NVDA를`.

    한글 음절은 받침 유무로, 영문·숫자로 끝나면 `를`을 쓴다(흔히 쓰는 표기).
    """
    text = str(name or "").strip()
    if not text:
        return "종목을"
    last = text[-1]
    if "가" <= last <= "힣":
        has_batchim = (ord(last) - 0xAC00) % 28 != 0
        return text + ("을" if has_batchim else "를")
    return text + "를"


def _price_text(price: Any, currency: str) -> str:
    """가격 표기 — 한국 `72,000원`, 미국 `$211.37`."""
    try:
        value = float(price or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    if str(currency or "").strip().upper() == "USD":
        return f"${value:,.2f}"
    return f"{int(round(value)):,}원"


# 한국 호가 단위 — 가격대별로 1·5·10·50·100·500·1,000원(2023년 이후 KRX 기준).
_KR_TICKS = ((500_000, 1_000), (200_000, 500), (50_000, 100), (20_000, 50),
             (5_000, 10), (2_000, 5), (0, 1))


def _kr_tick(price: float) -> int:
    """그 가격대의 호가 단위(원)."""
    for floor, tick in _KR_TICKS:
        if price >= floor:
            return tick
    return 1


def _reserve_price(price: Any, currency: str, side: str) -> float:
    """예약 주문용 여유 가격 — 매수는 +1%(상한), 매도는 -1%(하한).

    한국은 그 가격대의 **호가 단위**로, 미국은 센트(0.01달러)로 내림해 바로 지정가 주문에
    넣을 수 있는 숫자로 만든다(예: 72,000원 → 72,720원 → 72,700원 · $211.37 → $213.4837 →
    $213.48). 내림이라 매수 상한은 원래 가격보다 낮아지지 않고 매도 하한은 올라가지 않는다.
    """
    try:
        value = float(price or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return 0.0
    factor = 1.0 + RESERVE_PRICE_PCT / 100.0 if str(side).upper() == "BUY" \
        else 1.0 - RESERVE_PRICE_PCT / 100.0
    target = value * factor
    if str(currency or "").strip().upper() == "USD":
        return round(math.floor(round(target, 6) * 100) / 100.0, 2)
    tick = _kr_tick(target)
    return float(math.floor(round(target / tick, 6)) * tick)


def reserve_price(price: Any, currency: str, side: str) -> float:
    """예약 주문용 여유 가격(매수 +1%·매도 -1%)을 바깥(추천 체크리스트)에서도 쓸 수 있게 공개한다."""
    return _reserve_price(price, currency, side)


def _price_alert_line(order: dict) -> str:
    """한 주문 → `"삼성전자를 72,000원(예약 상한 72,700원)에 매수하세요"`.

    괄호 안은 예약 주문용 여유 가격(±1%)이다 — 그 가격에 지정가 주문을 걸어 두면 체결이
    조금 밀려도 잡힌다. 가격이 없으면 괄호 없이 예전 문구 그대로다.
    """
    side = str(order.get("side") or "").strip().upper()
    verb = "매도하세요" if side == "SELL" else "매수하세요"
    name = _object_particle(_display_name(order))
    currency = order.get("currency")
    price_text = _price_text(order.get("price"), currency)
    reserve = _reserve_price(order.get("price"), currency, side)
    if reserve <= 0:
        return f"{name} {price_text}에 {verb}"
    label = "예약 하한" if side == "SELL" else "예약 상한"
    return f"{name} {price_text}({label} {_price_text(reserve, currency)})에 {verb}"


def build_price_alert_message(orders: list[dict] | None, market: str | None = None) -> dict:
    """AI 판단 주문 목록 → "~를 ~ 가격에 매수/매도하세요" 알림(제목·본문·data).

    체결 알림과 **구분되는 별도 알림**이다: 체결 알림은 "무엇이 얼마에 체결됐다"를, 이 알림은
    "지금 이 종목을 이 가격에 사/팔라"는 가격 안내를 전한다. 한 실행에 여러 건이면 앞의 3건만
    줄로 잇고 나머지는 `외 N건`으로 줄인다(알림 본문은 한 줄로 읽혀야 한다).
    """
    rows = [order for order in (orders or []) if isinstance(order, dict) and order.get("ticker")]
    if not rows:
        return {}
    lines = [_price_alert_line(order) for order in rows[:3]]
    body = " · ".join(lines)
    if len(rows) > 3:
        body += f" 외 {len(rows) - 3}건"
    if len(body) > PRICE_ALERT_BODY_MAX:
        body = body[:PRICE_ALERT_BODY_MAX - 1].rstrip() + "…"
    if len(rows) == 1:   # v2.27 — 한 건이면 왜 사/팔라는 건지(순위·사유)도 같이 보여 준다
        why = _reason_snippet(rows[0], 90)
        if why:
            body += f"\n{why}"
    buys = sum(1 for order in rows if str(order.get("side") or "").upper() == "BUY")
    sells = len(rows) - buys
    if len(rows) == 1:
        head = "매도" if sells else "매수"
        title = f"📢 {head} 가격 안내 · {_display_name(rows[0])}"
    elif buys and sells:
        title = f"📢 매수·매도 가격 안내 {len(rows)}건"
    elif sells:
        title = f"📢 매도 가격 안내 {len(rows)}건"
    else:
        title = f"📢 매수 가격 안내 {len(rows)}건"
    scope = str(market or "").strip().upper()
    scope = scope if scope in ("US", "KR") else (
        str(rows[0].get("market") or "").strip().upper() or "ALL")
    return {
        "title": title,
        "body": body,
        "data": {"screen": "paper", "market": scope, "count": str(len(rows)),
                 "action": "price_alert"},
    }


def notify_price_guide(orders: list[dict] | None, market: str | None = None,
                       db_path: str | None = None, user_id: int | None = None) -> dict:
    """AI가 사고팔기로 판단한 가격을 알림으로 전한다 — 유저가 켜 둔 경우에만 발송된다.

    설정 확인은 호출부(`paper_trading.run`)가 `paper_store.price_alert_enabled`로 먼저 한다.
    여기서도 예외를 밖으로 던지지 않는다(알림은 매매·기록과 무관하다).
    """
    try:
        message = build_price_alert_message(orders, market)
        if not message:
            return {"configured": is_configured(), "sent": 0, "failed": 0, "removed": 0,
                    "tokens": 0, "skipped": "no_orders"}
        return _dispatch(message["title"], message["body"], message["data"], db_path, user_id)
    except Exception as exc:
        logger.warning("가격 안내 푸시 처리 실패: %s: %s", type(exc).__name__, str(exc)[:200])
        return {"configured": False, "sent": 0, "failed": 0, "removed": 0, "tokens": 0,
                "error": "push_failed"}


# --- 발송 ---------------------------------------------------------------------


class SendOutcome:
    """발송 결과 — 성공 수, 실패 수, 그리고 지워야 할 죽은 토큰."""

    __slots__ = ("success", "failure", "dead_tokens")

    def __init__(self, success: int = 0, failure: int = 0, dead_tokens: list[str] | None = None):
        self.success = int(success)
        self.failure = int(failure)
        self.dead_tokens = list(dead_tokens or [])


def _is_dead_token(exc: BaseException) -> bool:
    """앱 삭제·재설치·토큰 회전으로 더는 배달할 수 없는 토큰인가."""
    if type(exc).__name__ in ("UnregisteredError", "InvalidArgumentError"):
        return True
    text = str(exc).lower()
    return ("not-registered" in text or "not registered" in text
            or "invalid registration" in text or "requested entity was not found" in text)


def _send_multicast(tokens: list[str], title: str, body: str, data: dict) -> SendOutcome:
    """실제 FCM 호출(테스트는 이 함수를 바꿔 끼운다)."""
    from datetime import timedelta

    from firebase_admin import messaging

    message = messaging.MulticastMessage(
        tokens=list(tokens),
        notification=messaging.Notification(title=title, body=body),
        data={str(k): str(v) for k, v in (data or {}).items()},
        android=messaging.AndroidConfig(
            priority="high",
            ttl=timedelta(minutes=MESSAGE_TTL_MINUTES),
            notification=messaging.AndroidNotification(
                channel_id=CHANNEL_ID,
                sound="default",
            ),
        ),
    )
    app = _get_app()
    response = messaging.send_each_for_multicast(message, app=app)
    dead: list[str] = []
    success = 0
    failure = 0
    for token, single in zip(tokens, response.responses):
        exc = getattr(single, "exception", None)
        if exc is None:
            success += 1
            continue
        failure += 1
        if _is_dead_token(exc):
            dead.append(token)
    return SendOutcome(success=success, failure=failure, dead_tokens=dead)


def _send_with_deadline(tokens: list[str], title: str, body: str, data: dict) -> SendOutcome:
    """발송을 별도 스레드에서 최대 `SEND_TIMEOUT_SEC`만 기다린다(매매 실행을 붙잡지 않는다)."""
    holder: dict[str, Any] = {}

    def _work() -> None:
        try:
            holder["outcome"] = _send_multicast(tokens, title, body, data)
        except BaseException as exc:  # noqa: BLE001 - 발송 실패는 매매와 무관하다
            holder["error"] = exc

    worker = threading.Thread(target=_work, name="fcm-send", daemon=True)
    worker.start()
    worker.join(SEND_TIMEOUT_SEC)
    if worker.is_alive():
        logger.warning("FCM 발송이 %.0f초를 넘겨 기다리지 않습니다(토큰 %d개)", SEND_TIMEOUT_SEC, len(tokens))
        return SendOutcome(failure=len(tokens))
    if "error" in holder:
        error = holder["error"]
        logger.warning("FCM 발송 실패: %s: %s", type(error).__name__, str(error)[:200])
        return SendOutcome(failure=len(tokens))
    return holder.get("outcome") or SendOutcome(failure=len(tokens))


def _dispatch(title: str, body: str, data: dict, db_path: str | None,
              user_id: int | None = None) -> dict:
    """지정 유저의 등록 토큰으로 보내고, 죽은 토큰을 DB에서 정리한 결과를 돌려준다.

    `user_id`가 없으면 예전처럼 전체 기기(관리자 알림 — 기존 동작)로 보낸다.
    """
    ready = is_configured()
    if not ready:
        logger.info("FCM 미설정(%s) — 푸시를 건너뜁니다", _INIT_ERROR or "not_configured")
        try:
            registered = paper_store.count_fcm_tokens(db_path, user_id)
        except Exception:
            registered = 0
        return {"configured": False, "reason": _INIT_ERROR or "not_configured",
                "sent": 0, "failed": 0, "removed": 0, "tokens": registered}
    try:
        tokens = [row["token"] for row in paper_store.list_fcm_tokens(db_path, user_id)]
    except Exception as exc:
        logger.warning("FCM 토큰 조회 실패: %s: %s", type(exc).__name__, str(exc)[:200])
        return {"configured": True, "sent": 0, "failed": 0, "removed": 0, "tokens": 0,
                "error": "token_lookup_failed"}
    if not tokens:
        return {"configured": True, "sent": 0, "failed": 0, "removed": 0, "tokens": 0}

    outcome = _send_with_deadline(tokens, title, body, data)
    removed = 0
    if outcome.dead_tokens:
        try:
            removed = paper_store.remove_fcm_tokens(outcome.dead_tokens, db_path)
        except Exception as exc:
            logger.warning("만료 FCM 토큰 정리 실패: %s", type(exc).__name__)
    if outcome.success or outcome.failure:
        logger.info("FCM 발송: 성공 %d · 실패 %d · 정리 %d (\"%s\")",
                    outcome.success, outcome.failure, removed, title)
    return {"configured": True, "sent": outcome.success, "failed": outcome.failure,
            "removed": removed, "tokens": len(tokens)}


def notify_fills(sells: list[dict] | None, buys: list[dict] | None,
                 db_path: str | None = None, user_id: int | None = None) -> dict:
    """체결 직후 호출 — 실제 체결이 있을 때만 그 유저의 기기로 알림을 보낸다. 예외는 밖으로 던지지 않는다."""
    try:
        message = build_fill_message(sells, buys)
        if not message:
            return {"configured": is_configured(), "sent": 0, "failed": 0, "removed": 0, "tokens": 0}
        return _dispatch(message["title"], message["body"], message["data"], db_path, user_id)
    except Exception as exc:  # 발송은 부가 기능 — 매매 결과를 깨지 않는다
        logger.warning("체결 푸시 처리 실패: %s: %s", type(exc).__name__, str(exc)[:200])
        return {"configured": False, "sent": 0, "failed": 0, "removed": 0, "tokens": 0,
                "error": "push_failed"}


def notify_hold(market: str, reason: str | None = None, db_path: str | None = None,
                user_id: int | None = None) -> dict:
    """AI가 **관망**으로 끝난 실행 직후 호출 — 그 유저의 기기로만 보낸다(예외는 밖으로 던지지 않는다).

    알림 설정을 꺼 두었거나 등록된 기기가 없으면 `sent: 0`으로 조용히 끝난다.
    """
    try:
        message = build_hold_message(market, reason)
        return _dispatch(message["title"], message["body"], message["data"], db_path, user_id)
    except Exception as exc:  # 관망 알림도 부가 기능 — 매매 결과를 깨지 않는다
        logger.warning("관망 푸시 처리 실패: %s: %s", type(exc).__name__, str(exc)[:200])
        return {"configured": False, "sent": 0, "failed": 0, "removed": 0, "tokens": 0,
                "error": "push_failed"}


def build_auction_win_message(round_row: dict) -> dict:
    """🔨 경매 낙찰 알림 문구 — 제목 `🔨 경매 낙찰!`.

    본문은 통화에 맞춘다: 국장 `{종목명} {수량}주 — ₩{낙찰가}원`, 미장 `{종목명} {수량}주 — ${낙찰가}`.
    """
    name = _display_name(round_row)
    shares = _shares(round_row.get("shares"))
    currency = str(round_row.get("currency") or "KRW").strip().upper()
    market = str(round_row.get("market") or ("US" if currency == "USD" else "KR")).upper()
    raw = round_row.get("winning_bid_krw")
    if currency == "USD":
        amount = f"${float(raw or 0):,.2f}".rstrip("0").rstrip(".") if raw else "$0"
        body = f"{name} {shares}주 — {amount}"
    else:
        amount = _won(raw)
        body = f"{name} {shares}주 — {amount}원"
    return {
        "title": "🔨 경매 낙찰!",
        "body": body,
        "data": {"screen": "auction", "market": market, "currency": currency,
                 "ticker": str(round_row.get("ticker") or "").upper(),
                 "round_id": str(round_row.get("round_id") or "")},
    }


def notify_auction_win(round_row: dict, db_path: str | None = None,
                       user_id: int | None = None) -> dict:
    """경매 낙찰 확정 직후 — 낙찰자 기기로만 푸시한다. 실패는 마감 결과를 깨지 않는다."""
    try:
        message = build_auction_win_message(round_row)
        return _dispatch(message["title"], message["body"], message["data"],
                         db_path, user_id)
    except Exception as exc:  # 발송은 부가 기능
        logger.warning("낙찰 푸시 처리 실패: %s: %s", type(exc).__name__, str(exc)[:200])
        return {"configured": False, "sent": 0, "failed": 0, "removed": 0, "tokens": 0,
                "error": "push_failed"}


def build_approval_message(items: list[dict] | None, market: str | None = None) -> dict:
    """Top 3 승인 모드 — "승인해 주세요" 알림 문구(제목·본문·data).

    본문은 `삼성전자 매수 · 72,000원` 처럼 방향·가격을 앞세우고 최대 3건을 이어 붙인다.
    문구를 다듬기 위해 종목명은 `_display_name`, 가격은 통화에 맞춰 표기한다.
    """
    rows = [item for item in (items or []) if isinstance(item, dict) and item.get("ticker")]
    if not rows:
        return {}
    lines = []
    for item in rows[:3]:
        side = "매수" if str(item.get("side") or "").upper() == "BUY" else "매도"
        lines.append(f"{_display_name(item)} {side} · "
                     f"{_price_text(item.get('base_price'), item.get('currency'))}")
    body = " · ".join(lines)
    if len(rows) > 3:
        body += f" 외 {len(rows) - 3}건"
    if len(body) > PRICE_ALERT_BODY_MAX:
        body = body[:PRICE_ALERT_BODY_MAX - 1].rstrip() + "…"
    scope = str(market or "").strip().upper()
    scope = scope if scope in ("US", "KR") else (
        str(rows[0].get("market") or "").strip().upper() or "ALL")
    head = "📝 Top 3 승인 대기" if len(rows) > 1 else "📝 추천 승인 대기"
    return {
        "title": f"{head} · {len(rows)}건",
        "body": body + "\n앱에서 승인 또는 건너뛰기를 눌러 주세요.",
        "data": {"screen": "paper", "market": scope, "count": str(len(rows)),
                 "action": "approval"},
    }


def notify_approvals(items: list[dict] | None, market: str | None = None,
                     db_path: str | None = None, user_id: int | None = None) -> dict:
    """Top 3 승인 대기 저장 직후 — 그 유저의 기기로만 보낸다(예외는 밖으로 던지지 않는다)."""
    try:
        message = build_approval_message(items, market)
        if not message:
            return {"configured": is_configured(), "sent": 0, "failed": 0, "removed": 0,
                    "tokens": 0, "skipped": "no_items"}
        return _dispatch(message["title"], message["body"], message["data"], db_path, user_id)
    except Exception as exc:
        logger.warning("승인 대기 푸시 처리 실패: %s: %s", type(exc).__name__, str(exc)[:200])
        return {"configured": False, "sent": 0, "failed": 0, "removed": 0, "tokens": 0,
                "error": "push_failed"}


def send_test(db_path: str | None = None, user_id: int | None = None) -> dict:
    """`POST /api/paper/fcm/test` — 이 유저의 등록 기기로 테스트 푸시 1건. 체결·계좌에는 손대지 않는다."""
    title = "🔔 테스트 알림 · AI 모의투자"
    body = "푸시 알림이 정상 동작합니다. 매수·매도가 체결되면 바로 알려드릴게요."
    data = {"screen": "paper", "market": "ALL", "test": "1"}
    return _dispatch(title, body, data, db_path, user_id)
