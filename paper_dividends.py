"""AI 모의투자 — 보유 종목 **세후 배당금 자동 입금**.

무엇을 하나
-----------
보유 중인 종목(한국 `.KS`/`.KQ`, 미국)의 배당 이력(배당락일 `ex_date`·주당 배당금)을
`yfinance`로 읽어, **배당락일 전부터 지금까지 들고 있던 종목**에 대해

    보유 수량 × 주당 배당금 × (1 - 원천징수율) × 환율

을 계좌 현금(`cash_krw`)에 넣고 `paper_trades`에 `side="DIVIDEND"` 한 줄을 남긴다.
`initial_cash_krw`(수익률의 기준 원금)는 건드리지 않으므로 배당금만큼 수익률이 올라간다.

세율
----
- 국내(KRW): **15.4%**(소득세 14% + 지방소득세 1.4%)
- 미국(USD): **15%**(한국-미국 조세조약 원천징수)

설계 원칙
---------
- **격리**: 배당 조회는 이 모듈의 백그라운드 주기(`process_all`)에서만 한다. 매매 루프·계좌
  조회(`/api/paper/status`)는 이 함수들을 부르지 않으므로 yfinance가 느리거나 죽어도 화면은
  그대로 뜬다. 조회는 워커 스레드 + 타임아웃으로 감싸 무한 대기를 만들지 않는다.
- **캐시**: 종목별 배당 이력은 `DIVIDEND_TTL`(기본 6시간) 동안 재사용하고, 실패는 `FAIL_TTL`
  (기본 30분)만 기억해 같은 종목을 매 주기 다시 찌르지 않는다. Render 무료 0.1 vCPU에서
  5분마다 도는 루프 안에서도 실제 외부 호출은 하루 종목당 몇 번 수준이다.
- **중복 방지**: 입금은 `paper_store.apply_dividend`가 `(account_id, ticker, ex_date)` 유니크
  제약과 같은 트랜잭션에서 처리한다 — 확인과 입금 사이에 두 번 돌아도 한 번만 들어간다.
- **자격 판정**: 포지션의 `opened_at`(지금 포지션에 들어온 날) ≤ 배당락일. 배당락일 뒤에 산
  종목은 그 배당을 받지 않는다. 이미 입금한 배당락일은 `paper_dividends`에서 걸러진다.

실행: python -m pytest tests/test_paper_dividends.py -q
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import paper_store

logger = logging.getLogger("paper_dividends")

KST = timezone(timedelta(hours=9))

# 원천징수율(%) — 국내 15.4%(소득세 14 + 지방소득세 1.4) · 미국 15%(조세조약).
KR_TAX_PCT = 15.4
US_TAX_PCT = 15.0

# 종목별 배당 이력 캐시(초). 성공은 6시간, 실패는 30분만 기억한다.
DIVIDEND_TTL = float(os.environ.get("PAPER_DIVIDEND_TTL", str(6 * 3600)))
FAIL_TTL = float(os.environ.get("PAPER_DIVIDEND_FAIL_TTL", str(30 * 60)))
# 계좌 전체 점검 주기(초) — 자동 루프(기본 5분)가 이 간격보다 자주 불러도 한 번만 돈다.
PROCESS_TTL = float(os.environ.get("PAPER_DIVIDEND_PROCESS_TTL", str(3600)))
# 배당 조회 한 건에 허용하는 시간(초). 넘으면 이번 주기는 그 종목을 건너뛴다.
FETCH_TIMEOUT = float(os.environ.get("PAPER_DIVIDEND_TIMEOUT", "15"))
# 종목당 기억할 최근 배당 이벤트 수(이력은 수십 년치라 최근 것만 쓴다).
MAX_EVENTS = 24

_CACHE: dict[str, dict] = {}
_CACHE_LOCK = threading.Lock()
_PROCESS_LOCK = threading.Lock()
STATE: dict = {"last_check": None, "last_paid": None, "last_error": None, "checks": 0,
                "last_summary": None}


# --- 세율·계산 ---------------------------------------------------------------

def tax_pct_for(market: str | None) -> float:
    """시장(`KR`/`US`)의 원천징수율(%). 모르는 값은 미국(15%)으로 본다."""
    return KR_TAX_PCT if str(market or "").strip().upper() == "KR" else US_TAX_PCT


def net_amount(gross_krw: float, tax_pct: float) -> dict:
    """세전 원화 금액 → `{"gross_krw", "tax_pct", "tax_krw", "net_krw"}`(원 단위 반올림)."""
    gross = round(float(gross_krw or 0.0), 2)
    tax = round(gross * max(0.0, min(100.0, float(tax_pct or 0.0))) / 100.0, 2)
    return {"gross_krw": gross, "tax_pct": float(tax_pct or 0.0), "tax_krw": tax,
            "net_krw": round(gross - tax, 2)}


def dividend_krw(shares: float, per_share: float, tax_pct: float, fx_rate: float = 1.0) -> dict:
    """수량 × 주당 배당금(종목 통화) → 세후 원화. 미국 종목은 `fx_rate`로 환산한다."""
    gross = float(shares or 0.0) * float(per_share or 0.0) * float(fx_rate or 1.0)
    return net_amount(gross, tax_pct)


# --- 배당 이력 조회 -----------------------------------------------------------

def _event_list(series) -> list[dict]:
    """yfinance `Ticker.dividends`(Series, 인덱스=배당락일) → `[{ex_date, amount}]`.

    배당락일은 그 시계열의 **현지 날짜**를 쓴다(Yahoo는 미국 09:30 ET·한국 09:00 KST로 준다).
    """
    out: list[dict] = []
    for stamp, amount in getattr(series, "items", lambda: [])():
        try:
            value = float(amount)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value <= 0:
            continue
        day = getattr(stamp, "date", None)
        text = day().isoformat() if callable(day) else str(stamp)[:10]
        if len(text) != 10:
            continue
        out.append({"ex_date": text, "amount": value})
    return out[-MAX_EVENTS:]


def _fetch_with_yfinance(ticker: str) -> list[dict]:
    """yfinance로 배당 이력을 읽는다(이 함수 자체는 예외를 그대로 올린다).

    코스닥 표기(`.KQ`)로 못 찾는 종목이 있어, 빈 결과면 코스피 표기(`.KS`)로 한 번 더 본다.
    모든 표기가 실패하면 마지막 오류를 올리고(→ 짧은 실패 캐시), 조회는 됐는데 배당이 없는
    종목은 빈 목록을 6시간 캐시한다(배당 없는 종목을 매 주기 다시 찌르지 않게).
    """
    import yfinance as yf

    symbols = [str(ticker or "").strip().upper()]
    if symbols[0].endswith(".KQ"):   # 코스닥 티커를 야후가 못 찾을 때 코스피 표기로 한 번 더
        symbols.append(symbols[0][:-3] + ".KS")
    last_error: Exception | None = None
    for symbol in [item for item in symbols if item]:
        try:
            frame = getattr(yf.Ticker(symbol), "dividends", None)
        except Exception as exc:  # 다음 표기 시도
            last_error = exc
            continue
        events = _event_list(frame) if frame is not None else []
        if events:
            return events
        last_error = None   # 조회는 성공했고 배당만 없다
    if last_error is not None:
        raise last_error
    return []


def _call_with_timeout(fn, timeout: float):
    """`fn()`을 워커 스레드에서 돌리고 `timeout`까지만 기다린다 — (결과, 오류, 시간 초과 여부)."""
    box: dict = {}

    def _work() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 — 어떤 예외든 이 스레드 안에서 끝낸다
            box["error"] = exc

    worker = threading.Thread(target=_work, name="paper-dividend-fetch", daemon=True)
    started = time.monotonic()
    worker.start()
    worker.join(max(0.1, float(timeout)))
    if worker.is_alive():
        return None, None, True
    return box.get("value"), box.get("error"), False


def events_for(ticker: str, now: float | None = None, fetch_fn=None) -> list[dict]:
    """종목의 최근 배당 이벤트(캐시). 조회 실패·시간 초과면 **빈 목록**(다음 주기에 재시도)."""
    symbol = str(ticker or "").strip().upper()
    if not symbol:
        return []
    stamp = time.time() if now is None else float(now)
    with _CACHE_LOCK:
        item = _CACHE.get(symbol)
        if item and stamp < item.get("expires", 0.0):
            return list(item.get("events") or [])
    events, error, timed_out = _call_with_timeout(
        lambda: (fetch_fn or _fetch_with_yfinance)(symbol), FETCH_TIMEOUT)
    if timed_out or error is not None:
        logger.warning("배당 이력 조회 실패(%s): %s", symbol,
                       "timeout" if timed_out else f"{type(error).__name__}: {str(error)[:120]}")
        with _CACHE_LOCK:
            _CACHE[symbol] = {"events": item.get("events") if item else [], "source": "stale",
                              "expires": stamp + FAIL_TTL}
        return list((item or {}).get("events") or [])
    events = events if isinstance(events, list) else []
    with _CACHE_LOCK:
        _CACHE[symbol] = {"events": events, "source": "yfinance",
                          "expires": stamp + DIVIDEND_TTL}
    return list(events)


def clear_cache() -> None:
    """배당 이력 캐시를 비운다(테스트·수동 점검용)."""
    with _CACHE_LOCK:
        _CACHE.clear()
    STATE.update({"last_check": None, "checks": 0})


def cache_status() -> dict:
    """내부 점검용 — 종목별 캐시 내역까지 보여 준다(**공개 응답에 쓰지 않는다**: 보유 종목이 드러난다)."""
    with _CACHE_LOCK:
        items = {key: {"events": len(value.get("events") or []),
                       "source": value.get("source"),
                       "expires_in": round(value.get("expires", 0.0) - time.time(), 1)}
                 for key, value in _CACHE.items()}
    return {"tickers": len(items), "items": items, "ttl_sec": DIVIDEND_TTL,
            "fail_ttl_sec": FAIL_TTL, "fetch_timeout_sec": FETCH_TIMEOUT,
            **{key: STATE.get(key) for key in ("last_check", "last_paid", "last_error",
                                              "last_summary")}}


def public_status() -> dict:
    """공개 헬스 응답용 — 종목명 없이 **숫자만**(점검 횟수·입금 건수·합계·마지막 오류 타입).

    `GET /`는 로그인 없이 누구나 볼 수 있으므로 티커 목록·건별 금액을 담지 않는다.
    """
    with _CACHE_LOCK:
        tickers = len(_CACHE)
    error = STATE.get("last_error") or None
    summary = STATE.get("last_summary") or None
    return {
        "ttl_sec": DIVIDEND_TTL,
        "fail_ttl_sec": FAIL_TTL,
        "fetch_timeout_sec": FETCH_TIMEOUT,
        "process_ttl_sec": PROCESS_TTL,
        "tickers": tickers,
        "last_check": STATE.get("last_check"),
        "last_paid": STATE.get("last_paid"),
        "last_summary": summary,
        "last_error": ({"at": (summary or {}).get("at"), "type": error.get("type")}
                       if isinstance(error, dict) else None),
    }


# --- 지급 대상 판정 -----------------------------------------------------------

def _entry_day(position: dict) -> str | None:
    """포지션에 들어온 날(YYYY-MM-DD). 없으면 None(그 종목은 이번 점검에서 건너뛴다)."""
    raw = str(position.get("opened_at") or "").strip()
    if len(raw) >= 10:
        return raw[:10]
    return None


def due_events(position: dict, events: list[dict], today: str,
               paid: set[str] | None = None) -> list[dict]:
    """이 포지션이 **지금 받아야 할** 배당 이벤트 목록.

    조건 세 가지: ① 배당락일 ≤ 오늘 ② 포지션 진입일 ≤ 배당락일 ③ 아직 입금하지 않은 배당락일.
    """
    entry = _entry_day(position)
    if entry is None:
        return []
    already = paid or set()
    out: list[dict] = []
    for index, event in enumerate(events or []):
        day = str((event or {}).get("ex_date") or "")[:10]
        if len(day) != 10 or day > today or day < entry or day in already:
            continue
        out.append({**event, "ex_date": day, "order": index})
    return out


def _fx_rate(db_path: str | None = None) -> float:
    """미국 종목 환산용 USD/KRW — `paper_trading`의 환율 캐시를 빌려 쓴다(실패는 고정값)."""
    try:
        from paper_trading import get_usd_krw  # 순환 임포트 방지: 필요할 때만 가져온다

        rate = float((get_usd_krw() or {}).get("rate") or 0.0)
        if rate > 0:
            return rate
    except Exception as exc:  # 환율 장애 — 고정값으로 계산하고 다음 주기에 다시 본다
        logger.warning("배당 환산 환율 조회 실패: %s: %s", type(exc).__name__, str(exc)[:120])
    from paper_trading import DEFAULT_USD_KRW

    return float(DEFAULT_USD_KRW)


def process_account(account_id, positions: list[dict] | None = None,
                    db_path: str | None = None, today: str | None = None,
                    fetch_fn=None, fx_rate: float | None = None,
                    apply_fn=None) -> dict:
    """한 계좌의 보유 종목 배당을 확인해 **아직 안 받은 것만** 입금한다.

    `positions`를 주면 그 목록을 그대로 쓰고(자동 루프의 일괄 조회), 없으면 이 계좌 것만 읽는다.
    `apply_fn`은 테스트 주입점 — 기본은 `paper_store.apply_dividend`(유니크 제약 + 현금 + 체결).
    반환: `{"account_id", "paid": [...], "checked": n, "skipped": n, "tickers": [...]}`
    """
    aid = paper_store.normalize_account_id(account_id)
    day = today or paper_store.kst_today_str()
    rows = positions if positions is not None else paper_store.list_positions(db_path, aid)
    result = {"account_id": aid, "paid": [], "checked": 0, "skipped": 0, "tickers": []}
    if not rows:
        return result
    try:
        paid_map = paper_store.paid_dividend_dates(db_path, aid)
    except Exception as exc:  # 배당 표를 못 읽으면 이번 점검은 건너뛴다(중복 입금 방지)
        logger.warning("배당 입금 내역 조회 실패(계좌 #%s): %s: %s", aid,
                       type(exc).__name__, str(exc)[:120])
        return result
    rate: float | None = fx_rate
    for position in rows:
        ticker = str(position.get("ticker") or "").strip().upper()
        shares = float(position.get("shares") or 0.0)
        if not ticker or shares <= 0:
            continue
        market = str(position.get("market") or paper_store.account_market(aid)).upper()
        currency = str(position.get("currency") or "USD").upper()
        result["tickers"].append(ticker)
        targets = due_events(position, events_for(ticker, fetch_fn=fetch_fn), day,
                             paid_map.get(ticker) or set())
        if not targets:
            result["skipped"] += 1
            continue
        result["checked"] += len(targets)
        if currency != "KRW" and rate is None:
            rate = _fx_rate(db_path)
        for event in targets:
            tax = tax_pct_for(market)
            amount = dividend_krw(shares, event["amount"], tax,
                                  1.0 if currency == "KRW" else float(rate or 1.0))
            reason = (f"배당금 · 배당락일 {event['ex_date']} · 주당 {event['amount']:,.4g} "
                      f"{currency} · 원천징수 {tax:g}%")
            try:
                if apply_fn is None:
                    paid = paper_store.apply_dividend(
                        ticker=ticker, market=market, name=str(position.get("name") or ""),
                        currency=currency, shares=shares, gross_per_share=event["amount"],
                        ex_date=event["ex_date"], tax_pct=tax,
                        fx_rate=1.0 if currency == "KRW" else float(rate or 1.0),
                        reason=reason, db_path=db_path, account_id=aid)
                else:
                    paid = apply_fn(ticker=ticker, market=market, shares=shares,
                                    gross_per_share=event["amount"], ex_date=event["ex_date"],
                                    tax_pct=tax, currency=currency, account_id=aid)
            except Exception as exc:  # 한 종목 실패가 다른 종목 입금을 막지 않는다
                logger.warning("배당금 입금 실패(%s %s): %s: %s", aid, ticker,
                               type(exc).__name__, str(exc)[:160])
                continue
            if paid and paid.get("status") == "paid":
                result["paid"].append({**paid, "net_krw": amount["net_krw"]})
                paid_map.setdefault(ticker, set()).add(event["ex_date"])
    return result


def process_all(db_path: str | None = None, now: datetime | None = None,
                fetch_fn=None, force: bool = False) -> dict:
    """**모든 유저·계좌**의 보유 종목 배당을 확인해 자동 입금한다(기본 1시간에 한 번).

    `PROCESS_TTL` 안에 이미 돌았으면 아무 것도 하지 않는다(`skipped="cached"`). 한 계좌의
    실패가 다른 계좌를 막지 않는다. 자동 매매 루프(`paper_trading._auto_tick`)가 5분마다
    호출하므로 실제 배당 점검은 시간당 1회, 종목 조회는 종목당 6시간에 1회다.
    """
    current = now or datetime.now(KST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=KST)
    current = current.astimezone(KST)
    stamp = time.time()
    with _CACHE_LOCK:
        last = STATE.get("last_check_ts")
    if not force and last and stamp - float(last) < PROCESS_TTL:
        return {"ok": True, "skipped": "cached", "paid": [], "accounts": 0,
                "next_check_in": round(PROCESS_TTL - (stamp - float(last)), 1)}
    if not _PROCESS_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": "running", "paid": [], "accounts": 0}
    try:
        STATE["last_check_ts"] = stamp
        STATE["last_check"] = current.isoformat(timespec="seconds")
        STATE["checks"] = int(STATE.get("checks") or 0) + 1
        today = current.date().isoformat()
        try:
            data = paper_store.accounts_bulk(db_path)
        except Exception as exc:
            STATE["last_error"] = {"at": STATE["last_check"], "type": type(exc).__name__,
                                   "message": str(exc)[:200]}
            logger.warning("배당 점검용 계좌 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
            return {"ok": False, "error": "accounts_failed", "paid": [], "accounts": 0}
        positions = data.get("positions") or {}
        accounts = data.get("accounts") or {}
        paid: list[dict] = []
        errors: list[dict] = []
        checked = 0
        position_count = 0
        for by_market in accounts.values():
            for aid in by_market:
                if not positions.get(aid):
                    continue
                position_count += len(positions.get(aid) or [])
                try:
                    result = process_account(aid, positions=positions.get(aid), db_path=db_path,
                                             today=today, fetch_fn=fetch_fn)
                except Exception as exc:  # 계좌 하나 실패 → 다음 계좌
                    logger.warning("배당 점검 실패(계좌 #%s): %s: %s", aid,
                                   type(exc).__name__, str(exc)[:160])
                    errors.append({"account_id": aid, "type": type(exc).__name__,
                                   "message": str(exc)[:160]})
                    continue
                paid.extend(result.get("paid") or [])
                checked += int(result.get("checked") or 0)
        STATE["last_error"] = errors[0] if errors else None
        STATE["last_summary"] = {"at": STATE["last_check"], "accounts": len(accounts),
                                 "positions": position_count, "due": checked,
                                 "paid": len(paid), "errors": len(errors)}
        if paid:
            STATE["last_paid"] = {"at": STATE["last_check"], "count": len(paid),
                                  "net_krw": round(sum(float(item.get("net_krw") or 0.0)
                                                       for item in paid), 2)}
        logger.info("배당 점검 완료: 계좌 %d · 대상 %d건 · 입금 %d건", len(accounts), checked,
                    len(paid))
        return {"ok": True, "paid": paid, "accounts": len(accounts), "checked": checked,
                "errors": errors, "as_of": STATE["last_check"],
                "net_krw": round(sum(float(item.get("net_krw") or 0.0) for item in paid), 2)}
    finally:
        _PROCESS_LOCK.release()
