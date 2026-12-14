"""14일 ATR(변동성) — 종목별 동적 손절선·매수 비중 계산 (v2.33).

왜 필요한가
-----------
예전에는 모든 종목에 같은 -5% 손절선을 썼다. 그런데 하루 등락이 0.8%인 종목과 3%인
종목에 같은 폭을 적용하면, 변동성이 큰 종목은 정상적인 흔들림에도 털리고 변동성이 작은
종목은 손실이 -5%까지 커진 뒤에야 판다. 14일 ATR(Average True Range)로 종목마다 평소
하루 변동 폭을 재서 손절선을 그 종목의 변동성에 맞춘다.

계산
----
1. **True Range(TR)** — 하루 실제 변동 폭:
   `TR = max(high - low, |high - prev_close|, |low - prev_close|)`
   (전일 종가가 없으면 `high - low`.)
2. **ATR(14)** — TR 14개의 Wilder 평균(RMA): 처음 14개의 단순평균을 씨앗으로 두고
   이후 `ATR = (ATR * 13 + TR) / 14`. 일봉이 15개 미만이면 ATR을 만들 수 없다.
3. **ATR%** — `atr_pct = ATR / 현재가 * 100`(현수가 없으면 마지막 종가).
   예: ATR 2,100원 · 현재가 70,000원 → `atr_pct = 3.0`.

쓰임
----
- **동적 손절선**: `stop_loss_pct = clamp(-2 x atr_pct, -8.0, -3.0)` (소수 1자리).
  ATR 1.5% → -3.0%(변동성 작음) / ATR 2.5% → -5.0%(예전 고정값과 같음) /
  ATR 4.0% 이상 → -8.0%(변동성 큼). ATR을 못 구하면 예전 고정 -5%로 안전하게 폴백한다.
- **변동성 역가중**: 신규 매수 배정 금액에 `clamp(2.5 / atr_pct, 0.55, 1.15)`를 곱한다.
  기준 2.5%보다 변동성이 큰 종목은 배정을 줄이고, 안정적인 종목은 조금 늘리되
  기존 안전장치(종목당 30%·최소 주문 10,000원·섹터 40%·하락장 방어·소액 1주 보정)는
  그대로 지켜진다 — 여기서는 **AI·정량이 정한 금액에 곱하는 계수**만 만든다.

비용
----
ATR은 일봉 15개면 계산되고, 일봉은 `stock_tools.get_history`(30분 캐시)를 그대로 쓴다.
여기서는 종목별 (ATR, 마지막 종가)만 30분 캐시하므로 Render 무료 티어에서 추가 부하는
사실상 없다(캐시 적중 시 산수 몇 번). 일봉 구간은 스크리너 예열과 같은 `6mo`를 써서 이미 받아 둔
프레임을 재사용하고, 조회 실패는 3분만 기억해 일시적인 야후 제한에서도 곧 다시 시도한다.
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time

import stock_tools

logger = logging.getLogger("atr")

# --- 계산 기준 ---------------------------------------------------------------
ATR_PERIOD = max(2, int(os.environ.get("PAPER_ATR_PERIOD", "14") or 14))
# 일봉 구간 — 스크리너 예열(`prime_history`)이 6개월 프레임을 캐시에 넣어 두므로 같은 구간을 쓰면
# 보유·후보 종목의 ATR 계산이 **네트워크 0회**로 끝난다(ATR(14)는 15개면 충분하고, Wilder 평균은
# 씨앗이 멀어져도 최근 14개 무게로 수렴한다).
ATR_HISTORY_PERIOD = (os.environ.get("PAPER_ATR_HISTORY_PERIOD") or "6mo").strip() or "6mo"

# --- 동적 손절선 -------------------------------------------------------------
# `-2 x atr_pct`를 이 범위로 자른다. 하한(floor)은 가장 좁은 손절선, 상한(cap)은 가장 넓은 손절선.
ATR_STOP_MULT = float(os.environ.get("PAPER_ATR_STOP_MULT", "2.0") or 2.0)
STOP_LOSS_FLOOR_PCT = float(os.environ.get("PAPER_ATR_STOP_FLOOR", "-3.0") or -3.0)
STOP_LOSS_CAP_PCT = float(os.environ.get("PAPER_ATR_STOP_CAP", "-8.0") or -8.0)
# ATR을 못 구했을 때의 손절선 — v2.32까지 쓰던 고정값 그대로.
FALLBACK_STOP_LOSS_PCT = float(os.environ.get("PAPER_STOP_LOSS_PCT", "-5") or -5.0)

# --- 변동성 역가중(매수 금액) -------------------------------------------------
VOL_BASELINE_ATR_PCT = float(os.environ.get("PAPER_ATR_VOL_BASELINE", "2.5") or 2.5)
VOL_SCALE_FLOOR = float(os.environ.get("PAPER_ATR_VOL_SCALE_FLOOR", "0.55") or 0.55)
VOL_SCALE_CAP = float(os.environ.get("PAPER_ATR_VOL_SCALE_CAP", "1.15") or 1.15)

# --- 캐시 -------------------------------------------------------------------
ATR_CACHE_TTL = float(os.environ.get("PAPER_ATR_CACHE_TTL", "1800") or 1800)
# 조회 실패는 짧게만 기억한다 — 야후 일시 제한(429)으로 한 번 실패한 종목이 10분씩 고정 손절선으로
# 남지 않도록 3분 뒤 다시 시도한다.
ATR_MISS_TTL = float(os.environ.get("PAPER_ATR_MISS_TTL", "180") or 180)
ATR_CACHE_MAX = 2000
_CACHE: dict[str, dict] = {}
_CACHE_LOCK = threading.Lock()


def _num(value) -> float | None:
    """숫자로 바꿀 수 있고 유한한 값만 돌려준다(NaN·inf·문자열 쓰레기 제거)."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def rows_from_frame(frame) -> list[dict]:
    """일봉 DataFrame → `[{"date","high","low","close"}, ...]` (오래된 순).

    야후 프레임의 열 이름(High/Low/Close)을 그대로 쓰고, 값이 없거나 0 이하인 행은 버린다.
    프레임이 없거나 모양이 다르면 빈 목록 — 호출부가 고정 손절선으로 폴백한다.
    """
    if frame is None or getattr(frame, "empty", True):
        return []
    try:
        columns = getattr(frame, "columns", [])
        if "High" not in columns or "Low" not in columns or "Close" not in columns:
            return []
        highs, lows, closes = frame["High"], frame["Low"], frame["Close"]
        index = list(getattr(frame, "index", []))
        rows: list[dict] = []
        for position, stamp in enumerate(index):
            try:
                high = float(highs.iloc[position])
                low = float(lows.iloc[position])
                close = float(closes.iloc[position])
            except (TypeError, ValueError, IndexError):
                continue
            if not all(math.isfinite(value) and value > 0 for value in (high, low, close)):
                continue
            rows.append({"date": str(stamp)[:10], "high": high, "low": low, "close": close})
        return rows
    except Exception as exc:  # 모양이 예상 밖 — ATR 없이 진행
        logger.warning("일봉 정리 실패(ATR): %s: %s", type(exc).__name__, str(exc)[:120])
        return []


def true_ranges(rows: list[dict]) -> list[float]:
    """행 목록(오래된 순) → TR 목록. 전일 종가가 없으면 고가-저가를 쓴다."""
    out: list[float] = []
    prev_close: float | None = None
    for row in rows or []:
        high = _num(row.get("high"))
        low = _num(row.get("low"))
        close = _num(row.get("close"))
        if high is None or low is None or close is None or high <= 0 or low <= 0 or close <= 0:
            continue
        if prev_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        out.append(tr)
        prev_close = close
    return out


def atr_value(rows: list[dict], period: int = ATR_PERIOD) -> float | None:
    """Wilder ATR — TR이 `period`개보다 적으면 None."""
    period = max(2, int(period or ATR_PERIOD))
    ranges = true_ranges(rows)
    if len(ranges) < period:
        return None
    value = sum(ranges[:period]) / period
    for tr in ranges[period:]:
        value = (value * (period - 1) + tr) / period
    return value


def atr_pct_from_rows(rows: list[dict], close: float | None = None,
                      period: int = ATR_PERIOD) -> float | None:
    """`atr_pct = ATR / 현재가 x 100` — 현재가가 없으면 마지막 종가를 쓴다."""
    value = atr_value(rows, period)
    if value is None:
        return None
    base = _num(close)
    if base is None or base <= 0:
        valid = [row for row in rows or [] if (_num(row.get("close")) or 0) > 0]
        base = _num(valid[-1].get("close")) if valid else None
    if base is None or base <= 0:
        return None
    return value / base * 100.0


def _cache_get(symbol: str) -> tuple[bool, float | None, float | None]:
    """캐시 조회 — `(적중 여부, ATR, 마지막 종가)`. 만료됐으면 적중이 아니다."""
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(symbol)
    if hit is None:
        return False, None, None
    ttl = ATR_CACHE_TTL if hit.get("atr") is not None else ATR_MISS_TTL
    if now - float(hit.get("ts") or 0.0) >= ttl:
        return False, None, None
    return True, hit.get("atr"), hit.get("close")


def _cache_put(symbol: str, value: float | None, close: float | None) -> None:
    now = time.time()
    with _CACHE_LOCK:
        if len(_CACHE) >= ATR_CACHE_MAX:   # 오래된 것부터 정리(메모리 상한)
            for key in sorted(_CACHE, key=lambda item: float(_CACHE[item].get("ts") or 0.0))[:200]:
                _CACHE.pop(key, None)
        _CACHE[symbol] = {"ts": now, "atr": value, "close": close}


def atr_of(ticker: str, history_fn=None, period: int = ATR_PERIOD) -> tuple[float | None, float | None]:
    """종목의 `(ATR 절대값, 마지막 종가)` — 30분 캐시(실패는 10분).

    일봉은 `stock_tools.get_history`(30분 캐시)를 쓰므로, 스크리너·차트 요약이 이미 받아 둔
    프레임이 있으면 네트워크 호출이 없다.
    """
    symbol = str(ticker or "").strip().upper()
    if not symbol:
        return None, None
    hit, value, close = _cache_get(symbol)
    if hit:
        return value, close
    frame = None
    try:
        frame = (history_fn or stock_tools.get_history)(symbol, ATR_HISTORY_PERIOD)
    except Exception as exc:  # 조회 실패 → ATR 없음(고정 손절선 폴백)
        logger.warning("%s: ATR 일봉 조회 실패 → %s: %s", symbol, type(exc).__name__, str(exc)[:160])
        frame = None
    rows = rows_from_frame(frame)
    value = atr_value(rows, period) if rows else None
    close = _num(rows[-1].get("close")) if rows else None
    _cache_put(symbol, value, close)
    return value, close


def cached_pct(ticker: str, close: float | None = None) -> float | None:
    """**이미 계산해 둔** ATR%만 돌려준다(네트워크·계산 없음). 캐시에 없으면 None.

    상태 화면처럼 사용자 응답을 기다리게 하면 안 되는 경로가 쓴다 — 없는 종목은 `warm()`이
    백그라운드에서 채우고, 그때까지는 고정 손절선으로 보인다.
    """
    symbol = str(ticker or "").strip().upper()
    if not symbol:
        return None
    hit, value, last_close = _cache_get(symbol)
    if not hit or value is None:
        return None
    base = _num(close) or last_close
    if base is None or base <= 0:
        return None
    return round(value / base * 100.0, 2)


def cached_map(tickers, closes: dict | None = None) -> dict[str, float]:
    """여러 종목의 캐시된 `{티커: atr_pct}` — 캐시에 없는 종목은 빠진다."""
    unique = [str(t or "").strip().upper() for t in (tickers or [])]
    out: dict[str, float] = {}
    for symbol in dict.fromkeys(symbol for symbol in unique if symbol):
        value = cached_pct(symbol, close=(closes or {}).get(symbol))
        if value is not None:
            out[symbol] = value
    return out


def warm(tickers, history_fn=None, closes: dict | None = None,
         period: int = ATR_PERIOD) -> dict[str, float]:
    """여러 종목의 ATR%를 **순서대로** 계산해 캐시에 채운다(백그라운드 예열용).

    한 번에 하나씩만 부르므로 Render 무료 티어(0.1 vCPU)에 동시 다발 API 호출을 만들지 않는다.
    반환은 이번에 구한 `{티커: atr_pct}`.
    """
    return pct_map(tickers, history_fn=history_fn, closes=closes, period=period)



def pct(ticker: str, close: float | None = None, history_fn=None,
        period: int = ATR_PERIOD) -> float | None:
    """한 종목의 14일 `atr_pct` — 없으면 None(호출부가 고정 손절선으로 폴백)."""
    value, last_close = atr_of(ticker, history_fn=history_fn, period=period)
    if value is None:
        return None
    base = _num(close) or last_close
    if base is None or base <= 0:
        return None
    return round(value / base * 100.0, 2)


def pct_map(tickers, history_fn=None, closes: dict | None = None,
            period: int = ATR_PERIOD, budget_sec: float | None = None) -> dict[str, float]:
    """여러 종목의 `{티커: atr_pct}` — 실패·부족 종목은 아예 빼 둔다(호출부가 폴백).

    `budget_sec`을 주면 그 시간을 넘긴 뒤에는 남은 종목 조회를 건너뛴다(상태 화면이
    낯선 종목 여러 개를 처음 받을 때 응답이 늘어지지 않게). 캐시 적중은 즉시 끝난다.
    """
    unique = [str(t or "").strip().upper() for t in (tickers or [])]
    out: dict[str, float] = {}
    started = time.time()
    for symbol in dict.fromkeys(symbol for symbol in unique if symbol):
        if budget_sec is not None and time.time() - started > budget_sec:
            logger.info("ATR 계산 시간 예산(%.1fs) 초과 — 남은 종목은 고정 손절선", budget_sec)
            break
        value = pct(symbol, close=(closes or {}).get(symbol), history_fn=history_fn, period=period)
        if value is not None:
            out[symbol] = value
    return out


def stop_loss_pct(atr_pct: float | None, fallback: float | None = None) -> float:
    """ATR% → 동적 손절선(`clamp(-2 x atr_pct, -8.0, -3.0)`, 소수 1자리).

    ATR을 못 구하면 `fallback`(기본 -5.0%)을 그대로 쓴다 — 예전 동작으로 안전하게 폴백.
    """
    base = FALLBACK_STOP_LOSS_PCT if fallback is None else float(fallback)
    value = _num(atr_pct)
    if value is None or value <= 0:
        return round(base, 1)
    raw = -ATR_STOP_MULT * value
    return round(max(STOP_LOSS_CAP_PCT, min(STOP_LOSS_FLOOR_PCT, raw)), 1)


def volatility_scale(atr_pct: float | None) -> float:
    """매수 배정 금액에 곱할 변동성 계수 — 기준 2.5%보다 변동성이 크면 줄인다.

    `clamp(2.5 / atr_pct, 0.55, 1.15)`. ATR을 모르면 1.0(그대로).
    """
    value = _num(atr_pct)
    if value is None or value <= 0 or VOL_BASELINE_ATR_PCT <= 0:
        return 1.0
    return round(max(VOL_SCALE_FLOOR, min(VOL_SCALE_CAP, VOL_BASELINE_ATR_PCT / value)), 3)


def stop_loss_label(atr_pct: float | None, stop_loss: float | None = None) -> str:
    """화면·프롬프트용 한 줄 — `손절선 -6.2% (ATR 3.1%)` / `손절선 -5.0% (고정)`."""
    value = _num(atr_pct)
    line = round(float(stop_loss), 1) if stop_loss is not None else stop_loss_pct(value)
    if value is None:
        return f"손절선 {line:.1f}% (고정)"
    return f"손절선 {line:.1f}% (ATR {value:.1f}%)"


def rules() -> dict:
    """응답 `rules`에 싣는 ATR 규칙 값(프롬프트·README·화면이 같은 값을 본다)."""
    return {
        "atr_period": ATR_PERIOD,
        "atr_stop_mult": ATR_STOP_MULT,
        "stop_loss_floor_pct": STOP_LOSS_FLOOR_PCT,
        "stop_loss_cap_pct": STOP_LOSS_CAP_PCT,
        "stop_loss_fallback_pct": round(FALLBACK_STOP_LOSS_PCT, 1),
        "vol_baseline_atr_pct": VOL_BASELINE_ATR_PCT,
        "vol_scale_floor": VOL_SCALE_FLOOR,
        "vol_scale_cap": VOL_SCALE_CAP,
    }


def clear_cache() -> None:
    """테스트·진단용 — ATR 캐시를 비운다."""
    with _CACHE_LOCK:
        _CACHE.clear()
