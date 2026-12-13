"""지수 추세로 보는 시장 상태(레짐) — 미국은 S&P 500, 한국은 코스피.

왜 필요한가
-----------
AI 매수는 그동안 "후보가 좋으면 산다"만 봤다. 지수가 20일선 아래에서 밀리는 하락장에도
현금을 다 풀어 사면 계좌 전체가 같이 흔들린다. 여기서는 **지수 하나**만 보고
상승장/중립/하락장을 정하고, 하락장에서만 매수 금액·건수를 줄이고 현금 바닥을 만든다
(그 판단은 `paper_trading._run_locked`가 한다 — 이 모듈은 상태만 알려 준다).

판정 기준 (일봉 종가, 2026-12 기준 상수 — 환경변수로 바꿀 수 있다)
- `close`가 20일 이동평균보다 `MA_BAND_PCT`(기본 0.5%) 넘게 **위**이고 최근 5일 수익률이
  플러스 → **bull**(상승장)
- `close`가 20일선보다 `MA_BAND_PCT` 넘게 **아래**이고 최근 5일 수익률이 마이너스 →
  **bear**(하락장)
- 그 밖(경계선 위아래를 오가는 혼조) → **neutral**(중립)

지수 조회가 실패하거나 일봉이 모자라면 **neutral + `available=False`**로 둔다 — 지수를 못
받았다고 매매가 멈추면 안 된다(기존 규칙 그대로 진행).

캐시
----
계좌 상태를 그릴 때마다 지수 일봉을 받으면 안 되므로 결과를 `REGIME_TTL`(기본 30분) 동안
재사용한다. 조회 실패는 `FAIL_TTL`(2분)만 기억해 곧 다시 시도한다. `warm()`은 기동 직후
한 번 데워 두는 백그라운드 스레드다.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import stock_tools

logger = logging.getLogger("market_regime")

KST = timezone(timedelta(hours=9))

# 지수 티커 — 야후 파이낸스 표기. 미국은 S&P 500, 한국은 코스피 종합.
INDEX_SYMBOLS = {"US": "^GSPC", "KR": "^KS11"}
INDEX_LABELS = {"US": "S&P 500", "KR": "코스피"}
INDEX_NAMES = {"US": "미국 S&P 500", "KR": "한국 코스피"}

MA_WINDOW = int(os.environ.get("PAPER_REGIME_MA", "20"))
# 20일선 바로 위/아래에서 오가는 걸 상승장·하락장으로 부르지 않기 위한 완충 폭(%).
MA_BAND_PCT = float(os.environ.get("PAPER_REGIME_BAND_PCT", "0.5"))
RET5_WINDOW = int(os.environ.get("PAPER_REGIME_RET5_DAYS", "5"))
REGIME_TTL = float(os.environ.get("PAPER_REGIME_TTL", "1800"))
FAIL_TTL = float(os.environ.get("PAPER_REGIME_FAIL_TTL", "120"))
HISTORY_PERIOD = "3mo"

# 하락장에서 적용하는 현금 방어 수치 — 판정과 함께 내려 화면이 "왜 현금을 쥐는지" 설명한다.
BEAR_CASH_TARGET = float(os.environ.get("PAPER_BEAR_CASH_TARGET", "0.35"))
BEAR_BUY_SCALE = float(os.environ.get("PAPER_BEAR_BUY_SCALE", "0.5"))
BEAR_MAX_BUYS = int(os.environ.get("PAPER_BEAR_MAX_BUYS", "1"))

REGIME_EMOJI = {"bull": "📈", "neutral": "⚖️", "bear": "🛡️"}
REGIME_LABELS = {"bull": "상승장", "neutral": "중립", "bear": "하락장 · 현금 방어"}

_CACHE: dict[str, dict] = {}          # 시장 -> {"ts": float, "data": dict}
_LOCK = threading.Lock()
_WARM_STARTED = False


def _now_iso() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def _closes(frame) -> list[float]:
    """일봉 DataFrame → 종가 목록(오래된 것부터). 빈 값·0 이하는 지표를 망치므로 버린다."""
    if frame is None or getattr(frame, "empty", True):
        return []
    try:
        series = frame["Close"]
    except Exception:      # Close 열이 없는 이상한 프레임
        return []
    out: list[float] = []
    try:
        values = list(series)
    except Exception:
        return []
    for value in values:
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number) and number > 0:
            out.append(number)
    return out


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def _pct(part: float | None, base: float | None) -> float | None:
    if part is None or base is None or base <= 0:
        return None
    return (part / base - 1.0) * 100.0


def neutral(market="US", reason: str = "unknown") -> dict:
    """조회 실패·판단 보류 — 매매를 멈추지 않는 중립 상태."""
    scope = str(market or "US").upper()
    if scope not in INDEX_SYMBOLS:
        scope = "US"
    return {
        "market": scope,
        "index": INDEX_LABELS[scope],
        "symbol": INDEX_SYMBOLS[scope],
        "regime": "neutral",
        "emoji": REGIME_EMOJI["neutral"],
        "label": REGIME_LABELS["neutral"],
        "available": False,
        "reason": reason,
        "note": "지수 추세를 확인하지 못해 기존 규칙대로 매매합니다.",
        "close": None,
        "ma20": None,
        "above_ma20_pct": None,
        "ret5_pct": None,
        "ret20_pct": None,
        "as_of": _now_iso(),
        "source": "fallback",
    }


def classify(closes: list[float]) -> dict:
    """종가 목록 → 레짐 판정(순수 함수). 일봉이 `MA_WINDOW + 1`개 미만이면 중립·불가."""
    window = max(2, int(MA_WINDOW))
    ret5 = max(1, int(RET5_WINDOW))
    series = [float(value) for value in (closes or []) if value is not None]
    if len(series) < window + 1:
        return {
            "regime": "neutral", "available": False, "reason": "not_enough_history",
            "close": (series[-1] if series else None),
            "ma": None, "above_ma_pct": None,
            "ret5_pct": None, "ret20_pct": None,
        }
    last = series[-1]
    ma = _mean(series[-window:])
    above = _pct(last, ma)
    # 5일 수익률: 오늘 종가 vs 5거래일 전 종가(지수에 5일이 모자라면 있는 만큼으로).
    base5 = series[-(ret5 + 1)] if len(series) > ret5 else series[0]
    ret5_pct = _pct(last, base5)
    base20 = series[-(window + 1)] if len(series) > window else series[0]
    ret20_pct = _pct(last, base20)
    band = abs(float(MA_BAND_PCT))
    regime = "neutral"
    if above is not None and above >= band and ret5_pct is not None and ret5_pct > 0:
        regime = "bull"
    elif above is not None and above <= -band and ret5_pct is not None and ret5_pct < 0:
        regime = "bear"
    return {
        "regime": regime, "available": True, "reason": "ok",
        "close": round(last, 2), "ma": round(ma, 2) if ma else None,
        "above_ma_pct": round(above, 2) if above is not None else None,
        "ret5_pct": round(ret5_pct, 2) if ret5_pct is not None else None,
        "ret20_pct": round(ret20_pct, 2) if ret20_pct is not None else None,
    }


def detect(market="US", history_fn=None, now: float | None = None) -> dict:
    """시장 하나의 현재 레짐 — `REGIME_TTL` 동안 캐시. 실패는 neutral로 물러난다."""
    scope = str(market or "US").upper()
    if scope not in INDEX_SYMBOLS:
        scope = "US"
    stamp = time.time() if now is None else float(now)
    with _LOCK:
        item = _CACHE.get(scope)
    if item and stamp - float(item.get("ts") or 0.0) < float(item.get("ttl") or 0.0):
        return dict(item["data"])

    symbol = INDEX_SYMBOLS[scope]
    fetch = history_fn or stock_tools.get_history
    try:
        frame = fetch(symbol, HISTORY_PERIOD)
    except Exception as exc:   # 지수 조회 실패 → 중립
        logger.warning("%s(%s) 지수 조회 실패: %s: %s", scope, symbol,
                       type(exc).__name__, str(exc)[:160])
        frame = None
    closes = _closes(frame)
    judged = classify(closes)
    data = {
        "market": scope,
        "index": INDEX_LABELS[scope],
        "index_name": INDEX_NAMES[scope],
        "symbol": symbol,
        "regime": judged["regime"],
        "emoji": REGIME_EMOJI.get(judged["regime"], "⚖️"),
        "label": REGIME_LABELS.get(judged["regime"], "중립"),
        "available": bool(judged["available"]),
        "reason": judged["reason"],
        "note": _note(judged),
        "close": judged["close"],
        "ma20": judged["ma"],
        "above_ma20_pct": judged["above_ma_pct"],
        "ret5_pct": judged["ret5_pct"],
        "ret20_pct": judged["ret20_pct"],
        "buy_scale_pct": (int(round(BEAR_BUY_SCALE * 100))
                          if judged["regime"] == "bear" else 100),
        "max_buys": (max(1, min(BEAR_MAX_BUYS, 3))
                     if judged["regime"] == "bear" else None),
        "cash_target_pct": (int(round(BEAR_CASH_TARGET * 100))
                            if judged["regime"] == "bear" else 0),
        "as_of": _now_iso(),
        "source": "yahoo" if closes else "fallback",
    }
    ttl = REGIME_TTL if data["available"] else FAIL_TTL
    with _LOCK:
        _CACHE[scope] = {"ts": stamp, "ttl": ttl, "data": data}
    return dict(data)


def _note(judged: dict) -> str:
    """화면·AI 프롬프트에 한 줄로 붙는 설명 — 숫자는 판정에 쓴 값 그대로."""
    if not judged.get("available"):
        return "지수 일봉이 모자라 추세를 판단하지 못했습니다 — 기존 규칙대로 매매합니다."
    regime = judged["regime"]
    above = judged.get("above_ma_pct")
    ret5 = judged.get("ret5_pct")
    band = abs(float(MA_BAND_PCT))
    where = "위" if (above or 0) >= 0 else "아래"
    if regime == "bull":
        return (f"지수가 20일선 {abs(above or 0):.1f}% {where}, 최근 5일 {ret5:+.1f}% "
                "— 기존 규칙대로 매수합니다.")
    if regime == "bear":
        return (f"지수가 20일선 {abs(above or 0):.1f}% {where}, 최근 5일 {ret5:+.1f}% "
                f"— 현금 {int(round(BEAR_CASH_TARGET * 100))}% 유지·매수 금액 "
                f"{int(round(BEAR_BUY_SCALE * 100))}%로 줄입니다.")
    return (f"지수가 20일선에서 {band:.1f}% 안쪽({above:+.1f}%), 최근 5일 {ret5:+.1f}% "
            "— 방향이 뚜렷하지 않아 기존 규칙대로 매매합니다.")


def is_bear(regime) -> bool:
    """레짐 dict(또는 문자열)가 하락장인지."""
    if isinstance(regime, dict):
        return str(regime.get("regime") or "").lower() == "bear"
    return str(regime or "").lower() == "bear"


def buy_limits(regime) -> dict:
    """하락장 매수 제한 → `{"scale": 0~1, "max_buys": int|None, "cash_floor_ratio": 0~1}`.

    중립·상승장·판정 불가는 모두 제한 없음(scale 1.0)이다.
    """
    if is_bear(regime):
        return {"scale": max(0.0, min(1.0, float(BEAR_BUY_SCALE))),
                "max_buys": max(1, int(BEAR_MAX_BUYS)),
                "cash_floor_ratio": max(0.0, min(0.9, float(BEAR_CASH_TARGET)))}
    return {"scale": 1.0, "max_buys": None, "cash_floor_ratio": 0.0}


def summary(market="US") -> dict:
    """`/api/paper/status`에 실을 짧은 요약 — 캐시만 읽고 외부 조회는 하지 않는다."""
    scope = str(market or "US").upper()
    if scope not in INDEX_SYMBOLS:
        scope = "US"
    with _LOCK:
        item = _CACHE.get(scope)
    if not item:
        return neutral(scope, reason="not_loaded")
    return dict(item["data"])


def warm(delay: float = 45.0, interval: float | None = None) -> None:
    """기동 직후 두 시장 레짐을 백그라운드에서 한 번 데운다(첫 탭이 지수 조회를 기다리지 않게)."""
    global _WARM_STARTED
    if (os.environ.get("PAPER_REGIME_WARM") or "1").strip() in ("0", "false", "False"):
        return
    with _LOCK:
        if _WARM_STARTED:
            return
        _WARM_STARTED = True
    wait = max(0.0, float(delay))
    period = REGIME_TTL if interval is None else max(60.0, float(interval))

    def _loop() -> None:
        if wait > 0:
            time.sleep(wait)
        while True:
            for scope in INDEX_SYMBOLS:
                try:
                    detect(scope)
                except Exception as exc:   # 예열 실패는 삼킨다(다음 요청이 다시 시도)
                    logger.warning("레짐 예열 실패(%s): %s: %s", scope,
                                   type(exc).__name__, str(exc)[:120])
            time.sleep(period)

    threading.Thread(target=_loop, name="market-regime-warm", daemon=True).start()


def clear_cache() -> None:
    """테스트·수동 초기화용."""
    with _LOCK:
        _CACHE.clear()
