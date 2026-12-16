"""🎯 단일 종목 전용 — 1종목 백테스트 · 매수/매도 판단 · ADR 프리미엄 스윙 · 실행 어댑터 (v2.35).

왜 필요한가
-----------
모의투자는 AI가 여러 종목을 골라 **가상 계좌**로 사고팔고, 성적표는 추천이 맞았는지만 본다.
그런데 실제로 한 종목(SK하이닉스 `000660.KS`, 그 ADR `SKHY`, 삼성전자 등)을 들고 있는 사람이
알고 싶은 것은 "이 종목을 **어떤 규칙으로** 사고팔아야 하고, **오늘 얼마치** 사거나 팔아야 하나"다.
이 모듈은 그 한 종목만 떼어 내서

1. **1년·5년 백테스트** — 규칙 4종(장세 자동·추세 트레일링·저점 스윙·단순 보유)과, 본주가
   있는 ADR이면 **ADR 프리미엄 스윙**까지 같은 일봉으로 비교한다.
2. **오늘의 판단** — 고른 규칙으로 현재가·이동평균·RSI·ATR·장세(그리고 ADR 프리미엄)를 계산해
   `BUY`/`SELL`/`HOLD`, 추천 수량·금액, 이유를 낸다.
3. **알림·실행** — 장 마감(한국 15:40 · 미국 06:20 KST)에 등록 종목을 하루 한 번 평가해
   `BUY`/`SELL`이면 기존 `fcm.py`로 푸시하고, 실행 모드에 따라 `signal_only`(신호만) /
   `kis_real`(한투 어댑터 훅) / `webhook`(JSON POST)으로 넘긴다.

AI(LLM)는 쓰지 않는다 — 전부 가격·이동평균·RSI·ATR·프리미엄 공식이다(토큰 비용 0원, 결과가
날마다 말을 바꾸지 않는다). 백테스트 계산은 폰이 아니라 서버에서 하므로 앱은 숫자(몇 KB)만 받는다.

규칙 (2026-12-16 현우님 SK하이닉스·SKHY 실측으로 정한 값)
--------------------------------------------------------
- `auto_regime` — 장세 자동: 상승장=모멘텀(5일선>20일선 정배열) / 중립=신규 매수 쉼 /
  하락장=과매도 저점(RSI≤35 & 20일선 -5% 이하, +5% 익절). 상승장 포지션은 +7%에서 절반 익절.
- `trend_trailing` — 정배열 진입, **+7% 상한 없이** 트레일링(+5% 이후 고점 대비 -4%면 전량) + ATR 손절.
- `dip_swing` — 장세 무관 과매도(RSI≤35 & 20일선 -5%) 진입, +5% 빠른 익절 + ATR 손절.
- `buy_hold` — 단순 보유(사고팔지 않음).
- `adr_premium` — 본주가 있을 때만: `프리미엄% = ADR가 ÷ (본주가 × 비율 ÷ 환율) − 1`.
  저프리미엄(기본 +25% 이하) 매수 / 고프리미엄(기본 +45% 이상) 매도.
  (SKHY는 원주 1주를 DR 10주로 쪼갠 ADR이라 비율 `0.1`이다.)

메모리 (Render 512MB)
---------------------
단일 종목 1~2개의 일봉만 받아 계산하고 곧바로 버린다(`del` + `gc.collect()`). 같은
`(티커, 기간, 본주)` 백테스트는 `BACKTEST_TTL`(1시간) 동안 `BACKTEST_CACHE_MAX`(20건)까지
재사용하므로 앱에서 1년↔5년을 오가도 다시 받지 않는다.
"""

from __future__ import annotations

import gc
import ipaddress
import json
import logging
import math
import os
import threading
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import history_store
import market_regime
import realtime_quotes
import stock_tools

logger = logging.getLogger("single_stock")

KST = timezone(timedelta(hours=9))
TABLE = "single_stock_configs"

# --- 규칙 값 -----------------------------------------------------------------
STRATEGIES = ("auto_regime", "trend_trailing", "dip_swing", "buy_hold", "adr_premium")
STRATEGY_LABELS = {
    "auto_regime": "장세 자동",
    "trend_trailing": "추세 트레일링",
    "dip_swing": "저점 스윙",
    "buy_hold": "단순 보유",
    "adr_premium": "ADR 프리미엄 스윙",
}
STRATEGY_HINTS = {
    "auto_regime": "상승장엔 정배열 추격 · 중립엔 쉼 · 하락장엔 과매도 저점(+5% 익절)",
    "trend_trailing": "정배열에서 사서 +5% 뒤 고점 -4%에 팔고, ATR로 손절(익절 상한 없음)",
    "dip_swing": "RSI 35 이하 & 20일선 -5%에서 사서 +5%에 빨리 팔기",
    "buy_hold": "사고팔지 않고 보유 — 스윙이 안 맞는 종목의 기준선",
    "adr_premium": "본주·환율로 ADR 프리미엄을 재서 싸면 사고 비싸면 팔기",
}
EXECUTION_MODES = ("signal_only", "kis_real", "webhook")
EXECUTION_LABELS = {
    "signal_only": "신호만(직접 주문)",
    "kis_real": "한투 실계좌(KIS)",
    "webhook": "웹훅(외부 API)",
}
MARKETS = ("US", "KR")
MARKET_LABELS = {"US": "🇺🇸 미국", "KR": "🇰🇷 한국"}
CURRENCIES = {"US": "USD", "KR": "KRW"}
MARKET_INDEX = {"US": "^GSPC", "KR": "^KS11"}

# 과매도 저점(하락장·저점 스윙) — `dip_entry`와 같은 기준을 쓴다.
DIP_RSI_MAX = float(os.environ.get("SINGLE_DIP_RSI_MAX", "35"))
DIP_BELOW_MA20_PCT = float(os.environ.get("SINGLE_DIP_BELOW_MA20_PCT", "5"))
DIP_TAKE_PROFIT_PCT = float(os.environ.get("SINGLE_DIP_TAKE_PROFIT_PCT", "5"))
# 추세 포지션 — +5% 뒤 고점 대비 -4%가 트레일링, 상승장 포지션은 +7%에서 절반 익절.
TRAIL_TRIGGER_PCT = float(os.environ.get("SINGLE_TRAIL_TRIGGER", "5"))
TRAIL_GAP_PCT = float(os.environ.get("SINGLE_TRAIL_GAP", "4"))
TREND_PARTIAL_TP_PCT = float(os.environ.get("SINGLE_TREND_TP", "7"))
# ATR 손절: `-2 x ATR%`를 -3% ~ -8%로 자른다(모의투자 v2.33과 같은 규칙).
ATR_STOP_MULT = 2.0
ATR_STOP_FLOOR_PCT = -3.0
ATR_STOP_CAP_PCT = -8.0
FALLBACK_STOP_PCT = -5.0
# 본주 티커 없이 ADR 비율만 넣을 때의 기본값(SKHY = 원주 0.1주).
DEFAULT_ADR_RATIO = 0.1
DEFAULT_ADR_BUY_PREMIUM = float(os.environ.get("SINGLE_ADR_BUY_PREMIUM", "25"))
DEFAULT_ADR_SELL_PREMIUM = float(os.environ.get("SINGLE_ADR_SELL_PREMIUM", "45"))

# 수수료·세금 — `paper_trading.FEE_POLICY`와 같은 숫자(한국 매도 0.195%, 미국 0.15%).
FEE_RATE = {"KR": {"buy": 0.000_15, "sell": 0.001_95},
            "US": {"buy": 0.001_5, "sell": 0.001_5}}

MIN_BUDGET_KRW = 10_000.0
MAX_BUDGET_KRW = 1_000_000_000.0
MIN_ORDER_KRW = 10_000.0

# 백테스트 기간 — 화면의 `1년`/`5년` 버튼과 1:1이다.
PERIODS = {"1y": "1년", "5y": "5년"}
DEFAULT_PERIOD = "1y"

BACKTEST_TTL = float(os.environ.get("SINGLE_BACKTEST_TTL", "3600"))
BACKTEST_CACHE_MAX = int(os.environ.get("SINGLE_BACKTEST_CACHE_MAX", "20"))
BACKTEST_CACHE: dict[tuple, dict] = {}
_BACKTEST_LOCK = threading.Lock()

# 일봉 조회 구간 — 지표(20일선·RSI14·ATR14)에는 1년이면 충분하고, 5년은 사용자가 고를 때만 받는다.
EVAL_PERIOD = "1y"

# 자동 점검 — 모의투자 자동 루프와 같은 시각(한국 15:40 · 미국 06:20 KST).
RUN_AT = {"KR": (15, 40), "US": (6, 20)}
AUTO_INTERVAL_SEC = int(os.environ.get("SINGLE_AUTO_INTERVAL", "300"))
AUTO_MAX_LATE_MIN = int(os.environ.get("SINGLE_AUTO_MAX_LATE_MIN", "120"))
_AUTO_STOP = threading.Event()
_AUTO_THREAD: threading.Thread | None = None
AUTO_STATE: dict = {"started": False, "last_check": None, "last_run": None, "last_error": None}

_ACTION_LABELS = {"BUY": "매수", "SELL": "매도", "HOLD": "관망"}
_ACTION_EMOJI = {"BUY": "🟢", "SELL": "🔴", "HOLD": "⚪"}


# --- 숫자·지표(순수 함수) ------------------------------------------------------
def _num(value) -> float | None:
    """JSON 호환 숫자 또는 None — NaN·inf·bool은 '값 없음'으로 본다."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _round(value, digits: int = 2) -> float | None:
    number = _num(value)
    return round(number, digits) if number is not None else None


def _num_list(values) -> list[float | None]:
    out: list[float | None] = []
    for value in values or []:
        out.append(_num(value))
    return out


def sma_series(values: list[float | None], window: int) -> list[float | None]:
    """단순 이동평균 — 값이 비어 있는 구간은 None(앞 구간은 창이 안 차서 None)."""
    window = max(1, int(window))
    out: list[float | None] = []
    total = 0.0
    queue: list[float] = []
    for value in values or []:
        number = _num(value)
        if number is None:
            # 결측이 끼면 그 앞 창을 버리고 다시 센다(빈 행을 0으로 세지 않는다).
            queue.clear()
            total = 0.0
            out.append(None)
            continue
        queue.append(number)
        total += number
        if len(queue) > window:
            total -= queue.pop(0)
        out.append(round(total / window, 6) if len(queue) == window else None)
    return out


def rsi_series(closes: list[float | None], period: int = 14) -> list[float | None]:
    """RSI(14) — `stock_tools._calc_rsi`와 같은 단순평균(Cutler) 방식으로 **전 구간**을 낸다.

    백테스트는 과거 어느 날의 RSI가 필요하므로 마지막 값 하나가 아니라 시계열로 만든다.
    """
    period = max(2, int(period))
    out: list[float | None] = []
    gains: list[float] = []
    losses: list[float] = []
    prev: float | None = None
    for value in closes or []:
        number = _num(value)
        if number is None:
            gains.clear()
            losses.clear()
            prev = None
            out.append(None)
            continue
        if prev is None:
            prev = number
            out.append(None)
            continue
        change = number - prev
        prev = number
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
        if len(gains) > period:
            gains.pop(0)
            losses.pop(0)
        if len(gains) < period:
            out.append(None)
            continue
        avg_gain = sum(gains) / period
        avg_loss = sum(losses) / period
        if avg_loss <= 0:
            out.append(100.0)
            continue
        rs = avg_gain / avg_loss
        out.append(round(100.0 - 100.0 / (1.0 + rs), 4))
    return out


def atr_pct_series(highs, lows, closes, period: int = 14) -> list[float | None]:
    """ATR(14)% — 하루 변동 폭을 14일 평균내 현재가로 나눈 값(종목 변동성)."""
    period = max(2, int(period))
    high = _num_list(highs)
    low = _num_list(lows)
    close = _num_list(closes)
    count = min(len(high), len(low), len(close))
    out: list[float | None] = []
    ranges: list[float] = []
    prev_close: float | None = None
    for i in range(count):
        h, l, c = high[i], low[i], close[i]
        if h is None or l is None or c is None or c <= 0:
            ranges.clear()
            prev_close = None
            out.append(None)
            continue
        if prev_close is None:
            tr = h - l
        else:
            tr = max(h - l, abs(h - prev_close), abs(l - prev_close))
        prev_close = c
        ranges.append(max(tr, 0.0))
        if len(ranges) > period:
            ranges.pop(0)
        if len(ranges) < period:
            out.append(None)
            continue
        atr = sum(ranges) / period
        out.append(round(atr / c * 100.0, 4))
    return out


def regime_series(closes: list[float | None], ma_window: int = 20, band_pct: float = 0.5,
                  ret_days: int = 5) -> list[str]:
    """지수 종가 → 매일의 장세(`bull`/`neutral`/`bear`) — `market_regime.classify`와 같은 기준.

    20일선에서 `band_pct`(0.5%) 넘게 위이고 5일 수익률이 +면 상승장, 그 반대면 하락장,
    그 사이(혹은 일봉이 모자람)는 중립이다.
    """
    window = max(2, int(ma_window))
    ret_days = max(1, int(ret_days))
    series = _num_list(closes)
    ma = sma_series(series, window)
    out: list[str] = []
    for i, value in enumerate(series):
        base = ma[i] if i < len(ma) else None
        if value is None or base is None or base <= 0 or i < ret_days:
            out.append("neutral")
            continue
        back = series[i - ret_days]
        if back is None or back <= 0:
            out.append("neutral")
            continue
        above = (value / base - 1.0) * 100.0
        ret = (value / back - 1.0) * 100.0
        if above >= band_pct and ret > 0:
            out.append("bull")
        elif above <= -band_pct and ret < 0:
            out.append("bear")
        else:
            out.append("neutral")
    return out


def stop_loss_pct(atr_pct) -> float:
    """ATR% → 동적 손절선(%) — `clamp(-2 x ATR%, -8.0, -3.0)`, ATR이 없으면 -5%."""
    atr = _num(atr_pct)
    if atr is None or atr <= 0:
        return FALLBACK_STOP_PCT
    raw = -ATR_STOP_MULT * atr
    return round(max(ATR_STOP_CAP_PCT, min(ATR_STOP_FLOOR_PCT, raw)), 2)


def is_aligned(price, ma5, ma20) -> bool:
    """정배열 — 현재가 > 5일선 > 20일선(추세 추종 진입 조건)."""
    p, f, t = _num(price), _num(ma5), _num(ma20)
    return bool(p and f and t and p > f > t)


def is_oversold(price, ma20, rsi) -> bool:
    """과매도 눌림 — RSI ≤ 35 이고 현재가가 20일선보다 5% 이상 아래."""
    p, m, r = _num(price), _num(ma20), _num(rsi)
    if p is None or m is None or r is None or p <= 0 or m <= 0:
        return False
    return r <= DIP_RSI_MAX and p <= m * (1.0 - DIP_BELOW_MA20_PCT / 100.0)


def adr_premium_pct(adr_price_usd, base_price_krw, fx_rate, ratio=DEFAULT_ADR_RATIO):
    """ADR 프리미엄(%) — `ADR ÷ (본주 × 비율 ÷ 환율) − 1`. 하나라도 없으면 None."""
    adr, base, fx, r = _num(adr_price_usd), _num(base_price_krw), _num(fx_rate), _num(ratio)
    if adr is None or base is None or fx is None or r is None or adr <= 0 or base <= 0 or fx <= 0:
        return None
    fair = base * r / fx
    if fair <= 0:
        return None
    return round((adr / fair - 1.0) * 100.0, 2)


def fair_adr_price_usd(base_price_krw, fx_rate, ratio=DEFAULT_ADR_RATIO):
    """프리미엄 0%일 때의 ADR 가격(달러) — 화면이 '지금 프리미엄이면 적정가 얼마'를 보여 준다."""
    base, fx, r = _num(base_price_krw), _num(fx_rate), _num(ratio)
    if base is None or fx is None or r is None or fx <= 0:
        return None
    return round(base * r / fx, 2)


def infer_market(ticker: str, market: str | None = None) -> str:
    """시장 추론 — 지정값이 US/KR이면 그대로, 아니면 접미사(.KS/.KQ)로 한국을 알아본다."""
    scope = str(market or "").strip().upper()
    if scope in MARKETS:
        return scope
    sym = str(ticker or "").strip().upper()
    return "KR" if sym.endswith((".KS", ".KQ")) else "US"


def normalize_ticker(ticker) -> str:
    """티커 정규화 — 공백·소문자 정리. 한국 6자리 코드는 `.KS`를 붙인다(야후 표기)."""
    sym = str(ticker or "").strip().upper()
    if sym.isdigit() and len(sym) == 6:
        return f"{sym}.KS"
    return sym


# --- 일봉 -------------------------------------------------------------------
def load_bars(ticker: str, period: str = EVAL_PERIOD) -> dict:
    """일봉 DataFrame → `{date, high, low, close}` 목록(읽기 전용 사본). 없으면 빈 dict.

    `stock_tools.get_history`의 캐시(30분)를 그대로 쓰므로 한 시간 안에 다시 부르면 네트워크
    호출이 없다. 계산이 끝나면 호출부가 `release_bars`로 5년 프레임까지 놓아 준다.
    """
    sym = normalize_ticker(ticker)
    if not sym:
        return {}
    try:
        frame = stock_tools.get_history(sym, period)
    except Exception as exc:  # 야후 장애 — 신호를 못 내는 것으로 끝내고 500으로 죽지 않는다
        logger.warning("%s 일봉(%s) 조회 실패: %s: %s", sym, period, type(exc).__name__,
                       str(exc)[:160])
        return {}
    if frame is None or getattr(frame, "empty", True):
        return {}
    try:
        dates = [str(getattr(idx, "date", lambda: idx)())[:10] for idx in frame.index]
        close = list(frame["Close"])
        high = list(frame["High"]) if "High" in frame.columns else close
        low = list(frame["Low"]) if "Low" in frame.columns else close
    except Exception as exc:
        logger.warning("%s 일봉 변환 실패: %s: %s", sym, type(exc).__name__, str(exc)[:160])
        return {}
    bars = {"ticker": sym, "date": dates,
            "high": [_num(v) for v in high], "low": [_num(v) for v in low],
            "close": [_num(v) for v in close]}
    frame = None
    return bars


def release_bars(ticker: str, period: str) -> None:
    """일봉 캐시에서 이번에 받은 프레임을 놓아 준다(5년 프레임 메모리 반납)."""
    sym = normalize_ticker(ticker)
    if not sym:
        return
    try:
        stock_tools.drop_history(sym, period)
    except Exception:  # 캐시 정리는 부가 기능 — 실패해도 계산 결과는 그대로
        pass


def bar_metrics(bars: dict) -> dict:
    """마지막 봉 기준 지표 — 현재가(종가)·5/20/60일선·RSI14·ATR%·손절선·고점대비."""
    close = bars.get("close") or []
    if not close:
        return {}
    ma5 = sma_series(close, 5)
    ma20 = sma_series(close, 20)
    ma60 = sma_series(close, 60)
    rsi = rsi_series(close, 14)
    atr = atr_pct_series(bars.get("high"), bars.get("low"), close, 14)
    last = close[-1]
    high60 = [v for v in close[-60:] if _num(v) is not None]
    peak60 = max(high60) if high60 else None
    return {
        "close": _round(last, 4),
        "ma5": _round(ma5[-1] if ma5 else None),
        "ma20": _round(ma20[-1] if ma20 else None),
        "ma60": _round(ma60[-1] if ma60 else None),
        "rsi14": _round(rsi[-1] if rsi else None),
        "atr_pct": _round(atr[-1] if atr else None),
        "stop_loss_pct": stop_loss_pct(atr[-1] if atr else None),
        "aligned": is_aligned(last, ma5[-1] if ma5 else None, ma20[-1] if ma20 else None),
        "oversold": is_oversold(last, ma20[-1] if ma20 else None, rsi[-1] if rsi else None),
        "above_ma20_pct": (round((last / ma20[-1] - 1.0) * 100.0, 2)
                           if _num(ma20[-1] if ma20 else None) and last else None),
        "drawdown_from_60d_high_pct": (round((last / peak60 - 1.0) * 100.0, 2)
                                       if peak60 else None),
        "last_date": bars.get("date", [None])[-1],
        "bars": len(close),
    }


# --- 백테스트 ----------------------------------------------------------------
def _fee_pairs(market: str) -> tuple[float, float]:
    table = FEE_RATE.get(market, FEE_RATE["US"])
    return float(table["buy"]), float(table["sell"])


def simulate(strategy: str, bars: dict, regimes: list[str] | None = None,
             market: str = "US") -> dict:
    """규칙 하나를 일봉 위에서 굴린다 — 순수 함수(네트워크·DB 없음).

    진입은 그날 종가, 청산도 그날 종가로 본다(장 마감 판단과 같은 시점). 수수료·세금은
    시장별 `FEE_RATE`를 매수·매도마다 반영한다. 반환은 누적수익률·MDD·승률·거래 횟수.
    """
    close = _num_list(bars.get("close") or [])
    high = _num_list(bars.get("high") or close)
    low = _num_list(bars.get("low") or close)
    count = len(close)
    if count < 21:
        return {"strategy": strategy, "label": STRATEGY_LABELS.get(strategy, strategy),
                "total_return_pct": None, "mdd_pct": None, "win_rate_pct": None,
                "trades": 0, "bars": count, "available": False,
                "reason": "not_enough_bars"}
    ma5 = sma_series(close, 5)
    ma20 = sma_series(close, 20)
    rsi = rsi_series(close, 14)
    atr = atr_pct_series(high, low, close, 14)
    regime_of = regimes if regimes and len(regimes) == count else None
    buy_fee, sell_fee = _fee_pairs(market)

    if strategy == "buy_hold":
        valid = [c for c in close if c is not None]
        return _curve_stats(strategy, [c / valid[0] for c in valid], trades=0, wins=0)

    cash = 1.0
    shares = 0.0
    entry = 0.0
    peak = 0.0
    atr_at_entry = 2.5
    dip_position = False
    partial_done = False
    trades = 0
    wins = 0
    curve: list[float] = []

    for i in range(count):
        price = close[i]
        m5, m20, r = ma5[i], ma20[i], rsi[i]
        if price is None or m20 is None or r is None:
            curve.append(cash + shares * (price or 0.0))
            continue
        regime = regime_of[i] if regime_of else "neutral"

        # --- 청산 판단 -------------------------------------------------------
        if shares > 0:
            peak = max(peak, price)
            net_ret = (price * (1 - sell_fee)) / max(entry * (1 + buy_fee), 1e-9) - 1.0
            peak_ret = (peak * (1 - sell_fee)) / max(entry * (1 + buy_fee), 1e-9) - 1.0
            stop = stop_loss_pct(atr_at_entry) / 100.0
            sell_all = False
            sell_half = False
            if net_ret <= stop:
                sell_all = True
            elif dip_position:
                if net_ret >= DIP_TAKE_PROFIT_PCT / 100.0:
                    sell_all = True
            elif peak_ret >= TRAIL_TRIGGER_PCT / 100.0 and \
                    (peak_ret - net_ret) >= TRAIL_GAP_PCT / 100.0:
                sell_all = True
            elif strategy == "auto_regime" and net_ret >= TREND_PARTIAL_TP_PCT / 100.0:
                # 상승장 포지션은 +7%에서 절반 익절, 다음 날도 +7% 위면 나머지도 정리한다
                # (모의투자 v2.33 규칙 그대로 — 반만 들고 현금을 놀리지 않는다).
                if not partial_done:
                    sell_half = True
                else:
                    sell_all = True
            if sell_all or sell_half:
                fraction = 0.5 if sell_half else 1.0
                sold = shares * fraction
                cash += sold * price * (1 - sell_fee)
                trades += 1
                if net_ret > 0:
                    wins += 1
                if sell_half:
                    shares -= sold
                    partial_done = True
                else:
                    shares = 0.0
                    entry = peak = 0.0
                    dip_position = False
                    partial_done = False

        # --- 진입 판단 -------------------------------------------------------
        if shares <= 0:
            m5_ok = m5 if m5 is not None else price
            aligned = price > m5_ok > m20
            dip = r <= DIP_RSI_MAX and price <= m20 * (1 - DIP_BELOW_MA20_PCT / 100.0)
            take = False
            is_dip = False
            if strategy == "auto_regime":
                if regime == "bull" and aligned:
                    take = True
                elif regime == "bear" and dip:
                    take, is_dip = True, True
            elif strategy == "trend_trailing":
                take = aligned
            elif strategy == "dip_swing":
                take = dip
                is_dip = dip
            if take:
                shares = (cash * (1 - buy_fee)) / price
                cash = 0.0
                entry = price
                peak = price
                atr_at_entry = atr[i] if atr[i] is not None else 2.5
                dip_position = is_dip
                partial_done = False

        curve.append(cash + shares * price)

    return _curve_stats(strategy, curve, trades=trades, wins=wins)


def _curve_stats(strategy: str, curve: list[float], trades: int, wins: int) -> dict:
    """자산 곡선 → 누적수익률·MDD·승률."""
    values = [v for v in curve if _num(v) is not None]
    if len(values) < 2:
        return {"strategy": strategy, "label": STRATEGY_LABELS.get(strategy, strategy),
                "total_return_pct": None, "mdd_pct": None, "win_rate_pct": None,
                "trades": trades, "bars": len(values), "available": False,
                "reason": "not_enough_bars"}
    base = values[0]
    total = (values[-1] / base - 1.0) * 100.0 if base > 0 else None
    peak = values[0]
    mdd = 0.0
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            mdd = min(mdd, (value / peak - 1.0) * 100.0)
    return {
        "strategy": strategy,
        "label": STRATEGY_LABELS.get(strategy, strategy),
        "total_return_pct": _round(total, 2),
        "mdd_pct": _round(mdd, 2),
        "win_rate_pct": (_round(wins / trades * 100.0, 1) if trades else None),
        "trades": trades,
        "bars": len(values),
        "available": True,
    }


def simulate_adr(bars: dict, base_bars: dict, fx_closes: list[float | None],
                 ratio: float = DEFAULT_ADR_RATIO,
                 buy_premium: float = DEFAULT_ADR_BUY_PREMIUM,
                 sell_premium: float = DEFAULT_ADR_SELL_PREMIUM) -> dict:
    """ADR 프리미엄 스윙 — 매일의 프리미엄이 `buy_premium` 이하면 사고 `sell_premium` 이상이면 판다.

    ADR 일봉 날짜에 맞춰 본주 종가·환율을 붙인다(없으면 직전 값). 프리미엄을 못 구한 날은
    아무것도 하지 않는다 — 근거 없이 사고팔지 않는다.
    """
    dates = bars.get("date") or []
    close = _num_list(bars.get("close") or [])
    if not dates or len(close) != len(dates) or len(dates) < 5:
        return {"strategy": "adr_premium", "label": STRATEGY_LABELS["adr_premium"],
                "total_return_pct": None, "mdd_pct": None, "win_rate_pct": None,
                "trades": 0, "bars": len(dates), "available": False,
                "reason": "not_enough_bars"}
    base_map = {d: c for d, c in zip(base_bars.get("date") or [], _num_list(base_bars.get("close") or []))}
    fx_map = {d: v for d, v in zip(base_bars.get("date") or [], fx_closes or [])}
    base_series = _forward_fill(dates, sorted(base_map.items()))
    fx_series = _forward_fill(dates, sorted(fx_map.items()))
    buy_fee, sell_fee = _fee_pairs("US")

    cash = 1.0
    shares = 0.0
    entry = 0.0
    trades = 0
    wins = 0
    curve: list[float] = []
    premiums: list[float | None] = []
    for i, price in enumerate(close):
        base = base_series[i]
        fx = fx_series[i]
        premium = adr_premium_pct(price, base, fx, ratio) if price else None
        premiums.append(premium)
        if price is None:
            curve.append(cash + shares * (close[i - 1] if i else 0.0))
            continue
        if shares > 0 and premium is not None and premium >= sell_premium:
            net = (price * (1 - sell_fee)) / max(entry * (1 + buy_fee), 1e-9) - 1.0
            cash += shares * price * (1 - sell_fee)
            trades += 1
            if net > 0:
                wins += 1
            shares = 0.0
            entry = 0.0
        if shares <= 0 and premium is not None and premium <= buy_premium:
            shares = (cash * (1 - buy_fee)) / price
            cash = 0.0
            entry = price
        curve.append(cash + shares * price)
    stats = _curve_stats("adr_premium", curve, trades=trades, wins=wins)
    valid = [p for p in premiums if p is not None]
    stats.update({
        "premium_now_pct": premiums[-1] if premiums else None,
        "premium_avg_pct": _round(sum(valid) / len(valid), 2) if valid else None,
        "premium_min_pct": _round(min(valid), 2) if valid else None,
        "premium_max_pct": _round(max(valid), 2) if valid else None,
        "buy_premium": buy_premium,
        "sell_premium": sell_premium,
        "ratio": ratio,
    })
    return stats


def _forward_fill(dates: list[str], items: list[tuple[str, float | None]]) -> list[float | None]:
    """날짜 목록에 다른 시계열을 '직전 값'으로 붙인다(휴장일 차이를 메운다)."""
    out: list[float | None] = []
    idx = 0
    last: float | None = None
    for day in dates:
        while idx < len(items) and items[idx][0] <= day:
            last = items[idx][1]
            idx += 1
        out.append(last)
    return out


def _cache_key(ticker: str, period: str, base_ticker: str, ratio, buy, sell, market: str) -> tuple:
    return (normalize_ticker(ticker), period, normalize_ticker(base_ticker),
            _round(ratio, 6), _round(buy, 2), _round(sell, 2), market)


def _cache_get(key: tuple) -> dict | None:
    now = time.time()
    with _BACKTEST_LOCK:
        item = BACKTEST_CACHE.get(key)
        if not item:
            return None
        if now - float(item.get("ts") or 0) > BACKTEST_TTL:
            BACKTEST_CACHE.pop(key, None)
            return None
        return json.loads(item["data"])


def _cache_put(key: tuple, payload: dict) -> None:
    now = time.time()
    blob = json.dumps(payload, ensure_ascii=False, default=str)
    with _BACKTEST_LOCK:
        BACKTEST_CACHE[key] = {"ts": now, "data": blob}
        if len(BACKTEST_CACHE) > BACKTEST_CACHE_MAX:
            for old in sorted(BACKTEST_CACHE.items(), key=lambda kv: kv[1]["ts"])[
                    :len(BACKTEST_CACHE) - BACKTEST_CACHE_MAX]:
                BACKTEST_CACHE.pop(old[0], None)


def backtest(ticker: str = "", period: str = DEFAULT_PERIOD, base_ticker: str = "",
             adr_ratio=DEFAULT_ADR_RATIO, adr_buy_premium=DEFAULT_ADR_BUY_PREMIUM,
             adr_sell_premium=DEFAULT_ADR_SELL_PREMIUM, market: str | None = None,
             history_fn=None) -> dict:
    """규칙 4종(+ADR 5종) 비교 — 순수 정량 계산(AI 없음).

    `history_fn(ticker, period) -> bars`로 일봉 로더를 갈아 끼울 수 있다(단위 테스트).
    반환: `{"results": [...], "best": "dip_swing", "start": …, "end": …, "cached": bool}`.
    """
    sym = normalize_ticker(ticker)
    if not sym:
        raise ValueError("ticker_required")
    scope = infer_market(sym, market)
    period = str(period or DEFAULT_PERIOD).strip().lower()
    if period not in PERIODS:
        raise ValueError("period_invalid")
    base = normalize_ticker(base_ticker)
    ratio = _num(adr_ratio)
    buy = _num(adr_buy_premium)
    sell = _num(adr_sell_premium)
    ratio = DEFAULT_ADR_RATIO if ratio is None or ratio <= 0 else ratio
    buy = DEFAULT_ADR_BUY_PREMIUM if buy is None else buy
    sell = DEFAULT_ADR_SELL_PREMIUM if sell is None else sell
    if sell <= buy:
        raise ValueError("adr_premium_invalid")

    key = _cache_key(sym, period, base, ratio, buy, sell, scope)
    cached = _cache_get(key)
    if cached is not None:
        cached["cached"] = True
        return cached

    loader = history_fn or load_bars
    bars = loader(sym, period)
    if not bars or not bars.get("close"):
        raise ValueError("history_unavailable")

    dates = bars.get("date") or []
    start, end = (dates[0], dates[-1]) if dates else (None, None)
    results: list[dict] = []
    index_bars = loader(MARKET_INDEX.get(scope, "^GSPC"), period)
    regimes = None
    if index_bars and index_bars.get("close"):
        regimes = _align_regimes(dates, index_bars)
    for strategy in ("auto_regime", "trend_trailing", "dip_swing", "buy_hold"):
        results.append(simulate(strategy, bars, regimes, scope))
    if base:
        base_bars = loader(base, period)
        fx_bars = loader("KRW=X", period)
        fx_closes = _align_closes(dates, fx_bars) if fx_bars else None
        if base_bars and fx_closes:
            results.append(simulate_adr(bars, base_bars, fx_closes, ratio, buy, sell))
        else:
            results.append({"strategy": "adr_premium", "label": STRATEGY_LABELS["adr_premium"],
                            "available": False, "reason": "base_history_unavailable",
                            "total_return_pct": None, "mdd_pct": None,
                            "win_rate_pct": None, "trades": 0})
        del base_bars, fx_bars, fx_closes
    best = _pick_best(results)
    payload = {
        "ok": True,
        "ticker": sym,
        "market": scope,
        "currency": CURRENCIES[scope],
        "period": period,
        "period_label": PERIODS[period],
        "start": start,
        "end": end,
        "bars": len(dates),
        "base_ticker": base or None,
        "results": results,
        "best": best,
        "regime_now": (regimes[-1] if regimes else None),
        "rules": rules_payload(),
        "cached": False,
        "as_of": _now_iso(),
    }
    _cache_put(key, payload)
    # Render 512MB — 계산에 쓴 일봉을 바로 놓아 준다.
    del bars, index_bars, regimes
    if not history_fn:      # 주입된 로더는 테스트 자산이므로 건드리지 않는다
        release_bars(sym, period)
        if base:
            release_bars(base, period)
            release_bars("KRW=X", period)
    gc.collect()
    return payload


def _align_closes(dates: list[str], other: dict) -> list[float | None]:
    """다른 시계열(지수·본주·환율)을 ADR 날짜에 직전 값으로 붙인다."""
    pairs = sorted((d, c) for d, c in
                   zip(other.get("date") or [], _num_list(other.get("close") or [])))
    return _forward_fill(dates, pairs)


def _align_regimes(dates: list[str], index_bars: dict) -> list[str] | None:
    """지수 장세 시계열을 종목 날짜에 붙인다(없는 날은 직전 장세)."""
    idx_dates = index_bars.get("date") or []
    if not idx_dates:
        return None
    regimes = regime_series(index_bars.get("close") or [], 20, 0.5, 5)
    pairs = list(zip(idx_dates, regimes))
    aligned: list[str] = []
    idx = 0
    last = "neutral"
    for day in dates:
        while idx < len(pairs) and pairs[idx][0] <= day:
            last = pairs[idx][1]
            idx += 1
        aligned.append(last)
    return aligned if len(aligned) == len(dates) else None


def _pick_best(results: list[dict]) -> str | None:
    """가장 성적이 좋은 규칙 — 수익률과 MDD를 함께 본다(수익 1%당 낙폭을 벌점으로).

    수익률만 보면 8배 간 종목의 단순 보유가 늘 1등이라, "위험 대비 성과"로 고른다:
    `score = 수익률 - |MDD| x 0.5`. 동률이면 거래가 적은(수수료가 덜 나간) 쪽.
    """
    best_score = None
    best = None
    for row in results:
        if not row.get("available") or row.get("total_return_pct") is None:
            continue
        score = float(row["total_return_pct"]) - abs(float(row.get("mdd_pct") or 0.0)) * 0.5
        if best_score is None or score > best_score:
            best_score, best = score, row["strategy"]
    return best


def rules_payload() -> dict:
    """이 모듈이 쓰는 규칙 숫자 — 화면·응답이 같은 값을 보게 한 곳에서 낸다."""
    return {
        "strategies": list(STRATEGIES),
        "strategy_labels": dict(STRATEGY_LABELS),
        "strategy_hints": dict(STRATEGY_HINTS),
        "dip_rsi_max": DIP_RSI_MAX,
        "dip_below_ma20_pct": DIP_BELOW_MA20_PCT,
        "dip_take_profit_pct": DIP_TAKE_PROFIT_PCT,
        "trail_trigger_pct": TRAIL_TRIGGER_PCT,
        "trail_gap_pct": TRAIL_GAP_PCT,
        "trend_partial_tp_pct": TREND_PARTIAL_TP_PCT,
        "atr_stop_mult": ATR_STOP_MULT,
        "atr_stop_floor_pct": ATR_STOP_FLOOR_PCT,
        "atr_stop_cap_pct": ATR_STOP_CAP_PCT,
        "adr_ratio_default": DEFAULT_ADR_RATIO,
        "adr_buy_premium": DEFAULT_ADR_BUY_PREMIUM,
        "adr_sell_premium": DEFAULT_ADR_SELL_PREMIUM,
        "execution_modes": list(EXECUTION_MODES),
        "execution_labels": dict(EXECUTION_LABELS),
        "periods": dict(PERIODS),
        "fee_pct": {scope: {"buy": FEE_RATE[scope]["buy"] * 100,
                            "sell": FEE_RATE[scope]["sell"] * 100} for scope in MARKETS},
        "min_order_krw": MIN_ORDER_KRW,
    }


# --- 저장소 (SQLite + PostgreSQL) ---------------------------------------------
_SQLITE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          INTEGER NOT NULL DEFAULT 1,
    ticker           TEXT    NOT NULL,
    market           TEXT    NOT NULL DEFAULT 'US',
    total_budget_krw REAL    NOT NULL DEFAULT 0,
    holding_qty      REAL    NOT NULL DEFAULT 0,
    avg_price        REAL    NOT NULL DEFAULT 0,
    strategy         TEXT    NOT NULL DEFAULT 'auto_regime',
    base_ticker      TEXT    NOT NULL DEFAULT '',
    adr_ratio        REAL,
    adr_buy_premium  REAL,
    adr_sell_premium REAL,
    execution_mode   TEXT    NOT NULL DEFAULT 'signal_only',
    webhook_url      TEXT    NOT NULL DEFAULT '',
    enabled          INTEGER NOT NULL DEFAULT 1,
    peak_price       REAL,
    last_action      TEXT    NOT NULL DEFAULT '',
    last_signal      TEXT,
    last_signal_day  TEXT    NOT NULL DEFAULT '',
    last_checked_at  TEXT,
    created_at       TEXT,
    updated_at       TEXT,
    UNIQUE(user_id, ticker)
);
"""

_PG_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id               SERIAL PRIMARY KEY,
    user_id          INTEGER NOT NULL DEFAULT 1,
    ticker           TEXT    NOT NULL,
    market           TEXT    NOT NULL DEFAULT 'US',
    total_budget_krw DOUBLE PRECISION NOT NULL DEFAULT 0,
    holding_qty      DOUBLE PRECISION NOT NULL DEFAULT 0,
    avg_price        DOUBLE PRECISION NOT NULL DEFAULT 0,
    strategy         TEXT    NOT NULL DEFAULT 'auto_regime',
    base_ticker      TEXT    NOT NULL DEFAULT '',
    adr_ratio        DOUBLE PRECISION,
    adr_buy_premium  DOUBLE PRECISION,
    adr_sell_premium DOUBLE PRECISION,
    execution_mode   TEXT    NOT NULL DEFAULT 'signal_only',
    webhook_url      TEXT    NOT NULL DEFAULT '',
    enabled          INTEGER NOT NULL DEFAULT 1,
    peak_price       DOUBLE PRECISION,
    last_action      TEXT    NOT NULL DEFAULT '',
    last_signal      TEXT,
    last_signal_day  TEXT    NOT NULL DEFAULT '',
    last_checked_at  TEXT,
    created_at       TEXT,
    updated_at       TEXT,
    UNIQUE(user_id, ticker)
);
"""

_WRITE_LOCK = threading.Lock()
_SQLITE_READY: set[str] = set()
_PG_READY: set[str] = set()
_SCHEMA_LOCK = threading.Lock()


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _sql(query: str, backend: str) -> str:
    return query.replace("?", "%s") if backend == "postgres" else query


def _ensure_sqlite(conn, key: str) -> None:
    if key in _SQLITE_READY:
        return
    with _SCHEMA_LOCK:
        if key in _SQLITE_READY:
            return
        conn.executescript(_SQLITE_SCHEMA)
        conn.commit()
        _SQLITE_READY.add(key)


def _ensure_pg(conn, key: str) -> None:
    if key in _PG_READY:
        return
    with _SCHEMA_LOCK:
        if key in _PG_READY:
            return
        conn.execute(_PG_SCHEMA)
        conn.commit()
        _PG_READY.add(key)


@contextmanager
def _connection(db_path: str | None = None, write: bool = False):
    """(연결, 백엔드) — `paper_store._connection`과 같은 규칙(짧게 열고 닫는다)."""
    if history_store.storage_backend(db_path) == "postgres":
        lock = _WRITE_LOCK if write else _NullLock()
        with lock:
            conn = history_store._pg_connect()
            try:
                _ensure_pg(conn, history_store.database_url())
                yield conn, "postgres"
                if write:
                    conn.commit()
            except BaseException:
                if write:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                raise
            finally:
                conn.close()
        return
    lock = _WRITE_LOCK if write else _NullLock()
    with lock:
        conn = history_store._connect(db_path)
        try:
            _ensure_sqlite(conn, db_path or history_store.get_db_path())
            yield conn, "sqlite"
            if write:
                conn.commit()
        except BaseException:
            if write:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            conn.close()


def _now_iso() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def init_store(db_path: str | None = None) -> str:
    """테이블을 만들고 실제 저장 위치를 돌려준다(멱등)."""
    with _connection(db_path, write=True) as (_conn, backend):
        return (history_store.redact_database_url() if backend == "postgres"
                else (db_path or history_store.get_db_path()))
    return db_path or history_store.get_db_path()


def _row_dict(row) -> dict:
    try:
        return dict(row)
    except (TypeError, ValueError):
        return {}


def _config_from_row(row) -> dict:
    """DB 행 → 화면·계산용 설정(숫자·불리언 정규화, `last_signal`은 JSON 해제)."""
    data = _row_dict(row)
    if not data:
        return {}
    raw_signal = data.get("last_signal")
    signal = None
    if raw_signal:
        try:
            signal = json.loads(raw_signal) if isinstance(raw_signal, str) else raw_signal
        except (TypeError, ValueError):
            signal = None
    market = str(data.get("market") or "US").upper()
    strategy = str(data.get("strategy") or "auto_regime")
    return {
        "id": int(data.get("id") or 0),
        "user_id": int(data.get("user_id") or 0),
        "ticker": str(data.get("ticker") or ""),
        "market": market,
        "currency": CURRENCIES.get(market, "USD"),
        "total_budget_krw": _round(data.get("total_budget_krw"), 2) or 0.0,
        "holding_qty": _round(data.get("holding_qty"), 6) or 0.0,
        "avg_price": _round(data.get("avg_price"), 4) or 0.0,
        "strategy": strategy if strategy in STRATEGIES else "auto_regime",
        "strategy_label": STRATEGY_LABELS.get(strategy, strategy),
        "base_ticker": str(data.get("base_ticker") or ""),
        "adr_ratio": _round(data.get("adr_ratio"), 6),
        "adr_buy_premium": _round(data.get("adr_buy_premium"), 2),
        "adr_sell_premium": _round(data.get("adr_sell_premium"), 2),
        "execution_mode": str(data.get("execution_mode") or "signal_only"),
        "webhook_url": str(data.get("webhook_url") or ""),
        "enabled": bool(data.get("enabled", 1)),
        "peak_price": _round(data.get("peak_price"), 4),
        "last_action": str(data.get("last_action") or ""),
        "last_signal": signal,
        "last_signal_day": str(data.get("last_signal_day") or ""),
        "last_checked_at": data.get("last_checked_at"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
    }


def list_configs(user_id: int | None = None, db_path: str | None = None) -> list[dict]:
    """등록 종목 — `user_id`가 있으면 그 사람 것만(없으면 전체: 자동 점검용)."""
    with _connection(db_path) as (conn, backend):
        if user_id:
            rows = conn.execute(_sql(f"SELECT * FROM {TABLE} WHERE user_id = ? ORDER BY id",
                                     backend), (int(user_id),)).fetchall()
        else:
            rows = conn.execute(f"SELECT * FROM {TABLE} ORDER BY user_id, id").fetchall()
    return [cfg for cfg in (_config_from_row(row) for row in rows) if cfg]


def get_config(config_id: int, user_id: int | None = None,
               db_path: str | None = None) -> dict | None:
    with _connection(db_path) as (conn, backend):
        if user_id:
            row = conn.execute(_sql(f"SELECT * FROM {TABLE} WHERE id = ? AND user_id = ?",
                                    backend), (int(config_id), int(user_id))).fetchone()
        else:
            row = conn.execute(_sql(f"SELECT * FROM {TABLE} WHERE id = ?", backend),
                               (int(config_id),)).fetchone()
    return _config_from_row(row) if row else None


def _validate(payload: dict, current: dict | None = None) -> dict:
    """저장 요청 검증 — 값이 없으면 현재 값을 쓰고, 있으면 범위를 본다."""
    base = dict(current or {})
    ticker = normalize_ticker(payload.get("ticker", base.get("ticker")))
    if not ticker:
        raise ValueError("ticker_required")
    if len(ticker) > 20:
        raise ValueError("ticker_invalid")
    market = infer_market(ticker, payload.get("market") or base.get("market"))

    def pick(name, default=None):
        return payload[name] if name in payload and payload[name] is not None else base.get(name, default)

    budget = _num(pick("total_budget_krw", 0)) or 0.0
    if budget and (budget < MIN_BUDGET_KRW or budget > MAX_BUDGET_KRW):
        raise ValueError("total_budget_invalid")
    qty = _num(pick("holding_qty", 0)) or 0.0
    if qty < 0 or qty > 1_000_000_000:
        raise ValueError("holding_qty_invalid")
    avg = _num(pick("avg_price", 0)) or 0.0
    if avg < 0:
        raise ValueError("avg_price_invalid")

    strategy = str(pick("strategy", "auto_regime") or "auto_regime").strip().lower()
    if strategy not in STRATEGIES:
        raise ValueError("strategy_invalid")
    base_ticker = normalize_ticker(pick("base_ticker", "") or "")
    if strategy == "adr_premium" and not base_ticker:
        raise ValueError("base_ticker_required")
    ratio = _num(pick("adr_ratio")) if pick("adr_ratio") is not None else None
    if ratio is not None and (ratio <= 0 or ratio > 1):
        raise ValueError("adr_ratio_invalid")
    buy = _num(pick("adr_buy_premium")) if pick("adr_buy_premium") is not None else None
    sell = _num(pick("adr_sell_premium")) if pick("adr_sell_premium") is not None else None
    if buy is not None and (buy < -50 or buy > 300):
        raise ValueError("adr_premium_invalid")
    if sell is not None and (sell < -50 or sell > 300):
        raise ValueError("adr_premium_invalid")
    if buy is not None and sell is not None and sell <= buy:
        raise ValueError("adr_premium_invalid")

    mode = str(pick("execution_mode", "signal_only") or "signal_only").strip().lower()
    if mode not in EXECUTION_MODES:
        raise ValueError("execution_mode_invalid")
    webhook = str(pick("webhook_url", "") or "").strip()
    if webhook and mode == "webhook":
        parsed = urllib.parse.urlparse(webhook)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("webhook_url_invalid")
        if len(webhook) > 500:
            raise ValueError("webhook_url_invalid")
    enabled = 1 if (payload.get("enabled", base.get("enabled", True)) in (1, True, "1", "true", "True")) else 0

    return {
        "ticker": ticker,
        "market": market,
        "total_budget_krw": round(budget, 2),
        "holding_qty": round(qty, 6),
        "avg_price": round(avg, 4),
        "strategy": strategy,
        "base_ticker": base_ticker,
        "adr_ratio": (round(ratio, 6) if ratio is not None else
                      (DEFAULT_ADR_RATIO if base_ticker else None)),
        "adr_buy_premium": (round(buy, 2) if buy is not None else
                            (DEFAULT_ADR_BUY_PREMIUM if base_ticker else None)),
        "adr_sell_premium": (round(sell, 2) if sell is not None else
                             (DEFAULT_ADR_SELL_PREMIUM if base_ticker else None)),
        "execution_mode": mode,
        "webhook_url": webhook,
        "enabled": enabled,
        # 보유가 바뀌면 트레일링 기준 고점도 의미가 없다 — 수량이 달라졌을 때만 지운다.
        "peak_price": (None if float(base.get("holding_qty") or 0) != round(qty, 6)
                       else base.get("peak_price")),
    }


def build_config(payload: dict, current: dict | None = None) -> dict:
    """검증된 설정 dict — **등록하지 않고** 그 자리에서 계산할 때(즉시 판단 API) 쓴다."""
    return _validate(payload, current)


def now_iso() -> str:
    """지금 시각(KST, 초 단위) — 응답의 `as_of`·`checked_at` 표기."""
    return _now_iso()


def save_config(user_id: int, payload: dict, db_path: str | None = None) -> dict:
    """등록/수정 — `(user_id, ticker)`가 유니크이므로 같은 티커면 그 행을 고친다."""
    config_id = payload.get("id")
    current = None
    if config_id:
        current = get_config(int(config_id), user_id, db_path)
        if not current:
            raise ValueError("config_not_found")
    values = _validate(payload, current)
    now = _now_iso()
    with _connection(db_path, write=True) as (conn, backend):
        if current:
            assignments = ", ".join(f"{key} = ?" for key in values)
            conn.execute(_sql(f"UPDATE {TABLE} SET {assignments}, updated_at = ? WHERE id = ?"
                              f" AND user_id = ?", backend),
                         (*[values[k] for k in values], now, int(current["id"]), int(user_id)))
            target_id = int(current["id"])
        else:
            # 같은 유저에 같은 티커가 이미 있으면(앱이 id 없이 다시 저장) 그 행을 고친다.
            existing = conn.execute(_sql(f"SELECT id FROM {TABLE} WHERE user_id = ? AND ticker = ?",
                                         backend), (int(user_id), values["ticker"])).fetchone()
            if existing:
                target_id = int(_row_dict(existing).get("id") or existing[0])
                assignments = ", ".join(f"{key} = ?" for key in values)
                conn.execute(_sql(f"UPDATE {TABLE} SET {assignments}, updated_at = ? WHERE id = ?",
                                  backend),
                             (*[values[k] for k in values], now, target_id))
            else:
                columns = list(values) + ["user_id", "created_at", "updated_at"]
                marks = ", ".join("?" for _ in columns)
                conn.execute(_sql(f"INSERT INTO {TABLE} ({', '.join(columns)}) VALUES ({marks})",
                                  backend),
                             (*[values[k] for k in values], int(user_id), now, now))
                row = conn.execute(_sql(f"SELECT id FROM {TABLE} WHERE user_id = ? AND ticker = ?",
                                        backend), (int(user_id), values["ticker"])).fetchone()
                target_id = int(_row_dict(row).get("id") or row[0])
    return get_config(target_id, user_id, db_path) or {}


def delete_config(config_id: int, user_id: int, db_path: str | None = None) -> bool:
    """삭제 — 없는 id·남의 id면 False(404). 있는 행만 지운다."""
    with _connection(db_path, write=True) as (conn, backend):
        row = conn.execute(_sql(f"SELECT id FROM {TABLE} WHERE id = ? AND user_id = ?",
                                backend), (int(config_id), int(user_id))).fetchone()
        if not row:
            return False
        conn.execute(_sql(f"DELETE FROM {TABLE} WHERE id = ? AND user_id = ?", backend),
                     (int(config_id), int(user_id)))
    return True


def record_signal(config_id: int, signal: dict, db_path: str | None = None,
                  peak_price: float | None = None, day: str | None = None) -> None:
    """평가 결과를 저장 — 목록·자동 점검이 '최근 판단'을 다시 계산하지 않고 보여 준다."""
    today = day or kst_today()
    with _connection(db_path, write=True) as (conn, backend):
        conn.execute(_sql(f"UPDATE {TABLE} SET last_action = ?, last_signal = ?,"
                          f" last_signal_day = ?, last_checked_at = ?, peak_price = ?,"
                          f" updated_at = ? WHERE id = ?", backend),
                     (str(signal.get("action") or ""), json.dumps(signal, ensure_ascii=False,
                                                                  default=str),
                      today, signal.get("checked_at") or _now_iso(), peak_price,
                      _now_iso(), int(config_id)))


def kst_today() -> str:
    return datetime.now(KST).date().isoformat()


# --- 오늘의 판단 --------------------------------------------------------------
def position_view(config: dict, price: float | None, fx_rate: float) -> dict:
    """보유 평가 — 평가액·평가손익·총 배정 자산 대비 비중·남은 현금."""
    market = config.get("market") or "US"
    currency = CURRENCIES.get(market, "USD")
    rate = 1.0 if currency == "KRW" else float(fx_rate or 1.0)
    budget = float(config.get("total_budget_krw") or 0.0)
    qty = float(config.get("holding_qty") or 0.0)
    avg = float(config.get("avg_price") or 0.0)
    invested = qty * avg * rate
    value = qty * float(price) * rate if price is not None and qty else 0.0
    pnl = (value - invested) if qty else 0.0
    pnl_pct = ((float(price) / avg - 1.0) * 100.0) if (qty and avg > 0 and price) else None
    cash = max(0.0, budget - invested) if budget else 0.0
    return {
        "currency": currency,
        "holding_qty": round(qty, 6),
        "avg_price": round(avg, 4),
        "eval_price": _round(price, 4),
        "eval_amount_krw": round(value, 2),
        "invested_krw": round(invested, 2),
        "pnl_krw": round(pnl, 2),
        "pnl_pct": _round(pnl_pct, 2),
        "total_budget_krw": round(budget, 2),
        "cash_krw": round(cash, 2),
        "cash_weight_pct": _round((cash / budget * 100.0) if budget > 0 else None, 1),
        "weight_pct": _round((value / budget * 100.0) if budget > 0 else None, 1),
    }


def _buy_plan(config: dict, price: float, fx_rate: float) -> tuple[float, float, str]:
    """매수 수량·금액 — 남은 현금 안에서 정수 주, 수수료 포함, 최소 주문 10,000원."""
    market = config.get("market") or "US"
    currency = CURRENCIES.get(market, "USD")
    rate = 1.0 if currency == "KRW" else float(fx_rate or 1.0)
    view = position_view(config, price, fx_rate)
    cash = float(view.get("cash_krw") or 0.0)
    price_krw = float(price) * rate
    if price_krw <= 0:
        return 0.0, 0.0, "현재가를 확인하지 못했어요."
    if cash < MIN_ORDER_KRW:
        return 0.0, 0.0, "남은 현금이 최소 주문 금액(1만 원)보다 적어요."
    buy_fee = FEE_RATE[market]["buy"]
    affordable = cash / (price_krw * (1 + buy_fee))
    qty = math.floor(affordable * 10000) / 10000     # 소수 4자리(미국 소수점 매수 대비)
    if market == "KR":
        qty = float(math.floor(affordable))          # 한국은 정수 주
    if qty <= 0:
        return 0.0, 0.0, "남은 현금으로 1주도 살 수 없어요."
    amount = qty * price_krw
    if amount < MIN_ORDER_KRW:
        return 0.0, 0.0, "남은 현금이 최소 주문 금액(1만 원)보다 적어요."
    return round(qty, 4), round(amount, 2), ""


def evaluate(config: dict, price_fn=None, fx_fn=None, regime_fn=None,
             bars_fn=None, persist: bool = True, db_path: str | None = None) -> dict:
    """한 종목의 **오늘의 판단** — 고른 규칙으로 `BUY`/`SELL`/`HOLD`와 수량·금액·이유를 낸다.

    네트워크·DB는 주입 가능하다(단위 테스트): `price_fn(ticker) -> float|None`,
    `fx_fn() -> float`, `regime_fn(market) -> dict`, `bars_fn(ticker, period) -> bars`.
    """
    if not config:
        raise ValueError("config_not_found")
    ticker = normalize_ticker(config.get("ticker"))
    market = config.get("market") or infer_market(ticker)
    currency = CURRENCIES.get(market, "USD")
    strategy = config.get("strategy") or "auto_regime"
    if strategy not in STRATEGIES:
        strategy = "auto_regime"

    fetch_fx = fx_fn or _default_fx
    fetch_regime = regime_fn or market_regime.detect
    fetch_bars = bars_fn or load_bars
    base_ticker = normalize_ticker(config.get("base_ticker"))
    # 환율은 달러 자산(미국 종목·ADR 본주 계산)에만 필요하다 — 한국 종목만 있으면 조회하지 않는다.
    need_fx = currency == "USD" or bool(base_ticker)
    fx_rate = float(fetch_fx() or 1.0) if need_fx else 1.0

    bars = fetch_bars(ticker, EVAL_PERIOD)
    if not bars or not bars.get("close"):
        raise ValueError("history_unavailable")
    metrics = bar_metrics(bars)
    metrics["ticker"] = ticker
    metrics["currency"] = currency

    price = None
    source = "daily_close"
    if price_fn:
        price = _num(price_fn(ticker))
        source = "realtime" if price else "daily_close"
    else:
        try:
            quotes = realtime_quotes.get_prices([ticker])
            quote = quotes.get(ticker) or {}
            price = _num(quote.get("price"))
            source = realtime_quotes.source_of(quote) if price else "daily_close"
        except Exception as exc:
            logger.warning("%s 실시간 시세 실패: %s: %s", ticker, type(exc).__name__, str(exc)[:160])
    if price is None:
        price = _num(metrics.get("close"))
    if price is None:
        raise ValueError("price_unavailable")

    regime = {}
    if strategy == "auto_regime":
        try:
            regime = fetch_regime(market) or {}
        except Exception as exc:
            logger.warning("%s 장세 판정 실패: %s: %s", market, type(exc).__name__, str(exc)[:160])
            regime = market_regime.neutral(market, "error")

    adr = None
    if base_ticker:
        ratio = _num(config.get("adr_ratio")) or DEFAULT_ADR_RATIO
        buy_premium = _num(config.get("adr_buy_premium"))
        sell_premium = _num(config.get("adr_sell_premium"))
        buy_premium = DEFAULT_ADR_BUY_PREMIUM if buy_premium is None else buy_premium
        sell_premium = DEFAULT_ADR_SELL_PREMIUM if sell_premium is None else sell_premium
        base_price = None
        base_bars = fetch_bars(base_ticker, EVAL_PERIOD)
        if base_bars and base_bars.get("close"):
            base_price = _num(base_bars["close"][-1])
        premium = adr_premium_pct(price, base_price, fx_rate, ratio)
        adr = {
            "base_ticker": base_ticker,
            "base_price": _round(base_price, 2),
            "fx_rate": round(fx_rate, 2),
            "ratio": ratio,
            "fair_price_usd": fair_adr_price_usd(base_price, fx_rate, ratio),
            "premium_pct": premium,
            "buy_premium": buy_premium,
            "sell_premium": sell_premium,
            "zone": ("cheap" if premium is not None and premium <= buy_premium else
                     "rich" if premium is not None and premium >= sell_premium else "mid"),
        }
        del base_bars

    view = position_view(config, price, fx_rate)
    peak_price = _num(config.get("peak_price"))
    if float(config.get("holding_qty") or 0) > 0:
        peak_price = max(price, peak_price or 0.0) or price
    else:
        peak_price = None

    action, reason, qty, amount, detail = _decide(
        strategy, config, metrics, price, regime, adr, view, peak_price, fx_rate)

    checked_at = _now_iso()
    signal = {
        "ok": True,
        "id": config.get("id"),
        "ticker": ticker,
        "name": ticker,
        "market": market,
        "market_label": MARKET_LABELS.get(market, market),
        "currency": currency,
        "strategy": strategy,
        "strategy_label": STRATEGY_LABELS.get(strategy, strategy),
        "strategy_hint": STRATEGY_HINTS.get(strategy, ""),
        "action": action,
        "action_label": _ACTION_LABELS.get(action, action),
        "action_emoji": _ACTION_EMOJI.get(action, ""),
        "recommended_qty": qty,
        "recommended_amount_krw": amount,
        "reason": reason,
        "detail": detail,
        "metrics": metrics,
        "price": _round(price, 4),
        "price_source": source,
        "price_krw": round(price * (1.0 if currency == "KRW" else fx_rate), 2),
        "fx_rate": round(fx_rate, 2),
        "regime": ({"state": regime.get("regime"),
                    "label": regime.get("label"),
                    "emoji": regime.get("emoji"),
                    "available": regime.get("available")} if regime else None),
        "adr": adr,
        "position": view,
        "peak_price": _round(peak_price, 4),
        "checked_at": checked_at,
        "execution_mode": config.get("execution_mode") or "signal_only",
    }
    if persist and config.get("id"):
        try:
            record_signal(int(config["id"]), signal, db_path=db_path, peak_price=peak_price)
        except Exception as exc:   # 저장 실패가 판단 자체를 깨지 않게
            logger.warning("단일 종목 신호 저장 실패(%s): %s: %s", ticker,
                           type(exc).__name__, str(exc)[:160])
    if not bars_fn:
        release_bars(ticker, EVAL_PERIOD)
        if base_ticker:
            release_bars(base_ticker, EVAL_PERIOD)
    return signal


def _decide(strategy: str, config: dict, metrics: dict, price: float, regime: dict,
            adr: dict | None, view: dict, peak_price: float | None, fx_rate: float = 1.0
            ) -> tuple[str, str, float, float, dict]:
    """규칙 → `(action, reason, qty, amount, detail)`.

    청산 판단이 먼저다(보유 중이면 손절·익절·트레일링), 그다음 신규 진입을 본다.
    """
    qty_held = float(config.get("holding_qty") or 0.0)
    avg = float(config.get("avg_price") or 0.0)
    rate = 1.0 if view.get("currency") == "KRW" else float(fx_rate or 1.0)
    detail = {"stop_loss_pct": metrics.get("stop_loss_pct")}

    def plan_buy(note: str) -> tuple[str, str, float, float, dict]:
        qty, amount, why = _buy_plan(config, price, rate)
        if qty <= 0:
            return "HOLD", f"{note} · 다만 {why}", 0.0, 0.0, detail
        return "BUY", note, qty, amount, detail

    def plan_sell(note: str) -> tuple[str, str, float, float, dict]:
        if qty_held <= 0:
            return "HOLD", "팔 보유 수량이 없어요(보유 수량을 등록해 주세요).", 0.0, 0.0, detail
        amount = qty_held * price * rate
        return "SELL", note, round(qty_held, 4), round(amount, 2), detail

    ret_pct = ((price / avg - 1.0) * 100.0) if (qty_held > 0 and avg > 0) else None
    peak_ret = (((peak_price or price) / avg - 1.0) * 100.0) if (qty_held > 0 and avg > 0) else None
    stop_pct = float(metrics.get("stop_loss_pct") or FALLBACK_STOP_PCT)
    detail.update({"return_pct": _round(ret_pct, 2), "peak_return_pct": _round(peak_ret, 2)})

    # --- 청산(보유 중) --------------------------------------------------------
    if qty_held > 0:
        if strategy == "buy_hold":
            return "HOLD", "단순 보유 규칙 — 매도하지 않고 계속 들고 갑니다.", 0.0, 0.0, detail
        if strategy == "adr_premium" and adr:
            premium = adr.get("premium_pct")
            sell_line = float(adr.get("sell_premium") or DEFAULT_ADR_SELL_PREMIUM)
            if premium is not None and premium >= sell_line:
                return plan_sell(f"ADR 프리미엄 +{premium:.1f}% (기준 +{sell_line:.0f}% 이상) — 비쌀 때 매도")
            return "HOLD", (f"ADR 프리미엄 {premium:+.1f}% — 매도 기준(+{sell_line:.0f}%) 아래"
                            if premium is not None else "ADR 프리미엄을 계산하지 못했어요(본주·환율 확인)"),\
                0.0, 0.0, detail
        if strategy == "dip_swing":
            if ret_pct is not None and ret_pct >= DIP_TAKE_PROFIT_PCT:
                return plan_sell(f"+{ret_pct:.1f}% 익절 (저점 스윙 목표 +{DIP_TAKE_PROFIT_PCT:.0f}%)")
            if ret_pct is not None and ret_pct <= stop_pct:
                return plan_sell(f"ATR 손절선 {stop_pct:.1f}% 이탈 (지금 {ret_pct:+.1f}%)")
            return "HOLD", (f"보유 중 — 익절 +{DIP_TAKE_PROFIT_PCT:.0f}%·손절 {stop_pct:.1f}% 대기"
                            f" (지금 {ret_pct:+.1f}%)" if ret_pct is not None else "보유 중"), 0.0, 0.0, detail
        # auto_regime · trend_trailing 공통 — ATR 손절 → 트레일링 → (자동) +7% 절반 익절
        if ret_pct is not None and ret_pct <= stop_pct:
            return plan_sell(f"ATR 손절선 {stop_pct:.1f}% 이탈 (지금 {ret_pct:+.1f}%)")
        if peak_ret is not None and peak_ret >= TRAIL_TRIGGER_PCT and \
                (peak_ret - (ret_pct or 0.0)) >= TRAIL_GAP_PCT:
            return plan_sell(f"고점 +{peak_ret:.1f}% 뒤 {peak_ret - (ret_pct or 0.0):.1f}%p 밀림 — 트레일링 매도")
        if strategy == "auto_regime" and ret_pct is not None and ret_pct >= TREND_PARTIAL_TP_PCT:
            return plan_sell(f"+{ret_pct:.1f}% — +{TREND_PARTIAL_TP_PCT:.0f}% 익절 구간"
                             f" (백테스트는 절반 익절 뒤 나머지를 트레일링으로 정리)")
        state = (regime or {}).get("regime")
        hold_note = f"보유 중 — 매도 신호 없음 (지금 {ret_pct:+.1f}%)" if ret_pct is not None else "보유 중 — 매도 신호 없음"
        if state == "bear":
            hold_note += " · 하락장이라 손절선을 가까이 봅니다"
        return "HOLD", hold_note, 0.0, 0.0, detail

    # --- 신규 진입(미보유) ----------------------------------------------------
    if strategy == "buy_hold":
        return plan_buy("단순 보유 규칙 — 처음 한 번 사고 계속 들고 갑니다")

    if strategy == "adr_premium":
        if not adr:
            return "HOLD", "ADR 프리미엄을 보려면 본주 티커(예: 000660.KS)를 등록해 주세요.", 0.0, 0.0, detail
        premium = adr.get("premium_pct")
        buy_line = float(adr.get("buy_premium") or DEFAULT_ADR_BUY_PREMIUM)
        if premium is None:
            return "HOLD", "ADR 프리미엄을 계산하지 못했어요(본주·환율 조회 실패).", 0.0, 0.0, detail
        if premium <= buy_line:
            return plan_buy(f"ADR 프리미엄 {premium:+.1f}% (기준 +{buy_line:.0f}% 이하) — 쌀 때 매수")
        return "HOLD", f"ADR 프리미엄 {premium:+.1f}% — 매수 기준(+{buy_line:.0f}% 이하)까지 기다립니다", 0.0, 0.0, detail

    if strategy == "dip_swing":
        if metrics.get("oversold"):
            return plan_buy(f"과매도 저점 — RSI {metrics.get('rsi14')}, 20일선 "
                            f"{metrics.get('above_ma20_pct'):+.1f}% (목표 +{DIP_TAKE_PROFIT_PCT:.0f}% 익절)")
        return "HOLD", (f"과매도 조건 대기 — RSI {metrics.get('rsi14')}, 20일선 "
                        f"{metrics.get('above_ma20_pct'):+.1f}% (기준 RSI≤{DIP_RSI_MAX:.0f} & "
                        f"20일선 -{DIP_BELOW_MA20_PCT:.0f}% 이하)"), 0.0, 0.0, detail

    if strategy == "trend_trailing":
        if metrics.get("aligned"):
            return plan_buy(f"정배열 진입 — 현재가 {price:,.2f} > 5일선 {metrics.get('ma5')} > 20일선 "
                            f"{metrics.get('ma20')} (익절 상한 없이 트레일링)")
        return "HOLD", f"정배열 아니어서 대기 — 5일선 {metrics.get('ma5')} · 20일선 {metrics.get('ma20')}", 0.0, 0.0, detail

    # auto_regime
    state = (regime or {}).get("regime") or "neutral"
    if state == "bull":
        if metrics.get("aligned"):
            return plan_buy("상승장 + 정배열 — 추세 모멘텀 매수(+7% 절반 익절, 나머지 트레일링)")
        return "HOLD", "상승장이지만 정배열이 아니어서 대기", 0.0, 0.0, detail
    if state == "bear":
        if metrics.get("oversold"):
            return plan_buy(f"하락장 과매도 저점 — RSI {metrics.get('rsi14')}, 20일선 "
                            f"{metrics.get('above_ma20_pct'):+.1f}% (목표 +{DIP_TAKE_PROFIT_PCT:.0f}% 익절)")
        return "HOLD", "하락장 — 과매도 저점이 나올 때까지 신규 매수를 쉼", 0.0, 0.0, detail
    return "HOLD", "장세 중립 — 신규 매수 쉼(현금 대기)", 0.0, 0.0, detail


def _default_fx() -> float:
    """USD/KRW — 모의투자와 같은 경로(네이버 → 야후 → 고정 1,350원)."""
    try:
        import paper_trading
        info = paper_trading.get_usd_krw()
        return float(info.get("rate") or 1350.0)
    except Exception as exc:
        logger.warning("환율 조회 실패 → 1,350원 고정: %s: %s", type(exc).__name__, str(exc)[:120])
        return 1350.0


def price_map(tickers: list[str]) -> dict[str, dict]:
    """티커 목록의 실시간 시세 — 실패는 빈 dict(호출부가 일봉 종가로 폴백)."""
    want = [normalize_ticker(t) for t in tickers or [] if t]
    if not want:
        return {}
    try:
        quotes = realtime_quotes.get_prices(want)
    except Exception as exc:
        logger.warning("단일 종목 시세 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        return {}
    out = {}
    for sym in want:
        quote = quotes.get(sym) or {}
        price = _num(quote.get("price"))
        if price:
            out[sym] = {"price": price, "source": realtime_quotes.source_of(quote)}
    return out


def list_payload(user_id: int, db_path: str | None = None) -> dict:
    """목록 화면 — 등록 종목마다 실시간 현재가·평가액·수익률·비중·최근 판단.

    지표(RSI·ATR)는 다시 계산하지 않는다 — 최근 판단(`last_signal`)이 이미 계산해 저장해 두었고,
    목록에서 종목마다 일봉을 받으면 Render 메모리·시간을 낭비한다. 평가액만 실시간 시세로 갱신한다.
    """
    configs = list_configs(user_id, db_path)
    fx_rate = 1.0
    if any((c.get("market") or "US") == "US" for c in configs):
        fx_rate = float(_default_fx() or 1.0)
    prices = price_map([c["ticker"] for c in configs])
    items = []
    for cfg in configs:
        quote = prices.get(cfg["ticker"]) or {}
        price = _num(quote.get("price"))
        if price is None:
            signal = cfg.get("last_signal") or {}
            price = _num(signal.get("price")) or _num((signal.get("metrics") or {}).get("close"))
        view = position_view(cfg, price, fx_rate)
        last = cfg.get("last_signal") or {}
        items.append({
            key: cfg[key] for key in
            ("id", "ticker", "market", "currency", "total_budget_krw", "holding_qty",
             "avg_price", "strategy", "strategy_label", "base_ticker", "adr_ratio",
             "adr_buy_premium", "adr_sell_premium", "execution_mode", "webhook_url", "enabled",
             "last_signal_day", "last_checked_at")
        } | {
            "price": _round(price, 4),
            "price_source": quote.get("source") or ("saved_signal" if price else None),
            "position": view,
            "last_action": cfg.get("last_action") or last.get("action") or "",
            "last_reason": last.get("reason") or "",
            "last_signal": ({"action": last.get("action"), "reason": last.get("reason"),
                             "checked_at": last.get("checked_at"),
                             "adr": last.get("adr"), "regime": last.get("regime")}
                            if last else None),
        })
    return {
        "ok": True,
        "items": items,
        "count": len(items),
        "fx_rate": round(fx_rate, 2),
        "rules": rules_payload(),
        "as_of": _now_iso(),
    }


# --- 실행 어댑터 --------------------------------------------------------------
def _is_private_url(url: str) -> bool:
    """웹훅 주소가 사설망을 가리키는지 — SSRF 방어(명백한 사설 IP·localhost만 막는 최소 검사)."""
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False          # 도메인 이름은 그대로 둔다(DNS 재바인딩까지 막지는 않는다)
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved


def execute_signal(config: dict, signal: dict, db_path: str | None = None,
                   timeout: float = 8.0) -> dict:
    """판단 → 실행 모드별 처리 — `signal_only` · `kis_real`(한투 훅) · `webhook`(JSON POST).

    어떤 경로든 **예외를 밖으로 던지지 않는다**(알림·주문 실패가 판단 결과를 깨지 않게).
    실주문은 `broker.OrderGuard`(킬 스위치·1회/1일 한도·중복 차단·드라이런)를 그대로 지난다.
    """
    mode = str(config.get("execution_mode") or "signal_only").strip().lower()
    action = str(signal.get("action") or "HOLD").upper()
    result = {"mode": mode, "action": action, "ok": True, "status": "signal_only",
              "message": "신호만 기록했습니다.", "at": _now_iso()}
    if action not in ("BUY", "SELL"):
        result.update(status="no_signal", message="매수·매도 신호가 아니어서 실행하지 않았습니다.")
        return result
    if mode == "signal_only":
        return result
    if mode == "webhook":
        url = str(config.get("webhook_url") or "").strip()
        if not url or urllib.parse.urlparse(url).scheme not in ("http", "https"):
            result.update(ok=False, status="webhook_missing", message="웹훅 주소가 없습니다.")
            return result
        if _is_private_url(url):
            result.update(ok=False, status="webhook_blocked",
                          message="사설망 주소로는 웹훅을 보내지 않습니다.")
            return result
        payload = json.dumps({
            "action": action, "ticker": signal.get("ticker"), "market": signal.get("market"),
            "price": signal.get("price"), "currency": signal.get("currency"),
            "qty": signal.get("recommended_qty"), "amount_krw": signal.get("recommended_amount_krw"),
            "strategy": signal.get("strategy"), "reason": signal.get("reason"),
            "checked_at": signal.get("checked_at"), "id": signal.get("id"),
        }, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=payload, method="POST", headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "stock-ai-scanner/single-stock",
        })
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = int(getattr(response, "status", 200) or 200)
            result.update(ok=200 <= status < 300, status=f"webhook_{status}",
                          message=f"웹훅 응답 HTTP {status}")
        except Exception as exc:
            logger.warning("웹훅 전송 실패(%s): %s: %s", url[:60], type(exc).__name__, str(exc)[:160])
            result.update(ok=False, status="webhook_failed",
                          message=f"웹훅 전송 실패: {type(exc).__name__}")
        return result
    if mode == "kis_real":
        try:
            import broker
        except Exception as exc:
            result.update(ok=False, status="broker_unavailable",
                          message=f"브로커 모듈을 불러오지 못했습니다: {type(exc).__name__}")
            return result
        try:
            adapter = broker.get_adapter("kis", market=signal.get("market"), db_path=db_path)
            health = adapter.health()
            if not health.configured or not health.implemented:
                reason = health.message or "한투 API 키·연동 코드가 없습니다."
                result.update(ok=False, status="kis_not_configured",
                              message=f"실주문을 보내지 않았습니다 — {reason}")
                logger.info("KIS 실주문 스킵(%s): %s", signal.get("ticker"), reason)
                return result
            order = broker.OrderRequest(
                side=action, ticker=signal.get("ticker") or "", market=signal.get("market") or "",
                shares=float(signal.get("recommended_qty") or 0.0),
                price=float(signal.get("price") or 0.0), currency=signal.get("currency") or "USD",
                amount_krw=float(signal.get("recommended_amount_krw") or 0.0),
                fx_rate=float(signal.get("fx_rate") or 1.0), reason=signal.get("reason") or "",
                run_id=f"single:{signal.get('id') or 0}:{kst_today()}", db_path=db_path,
            )
            placed = adapter.place_buy(order) if action == "BUY" else adapter.place_sell(order)
            result.update(ok=bool(placed.ok), status=str(placed.status),
                          message=placed.reason or "주문 결과를 받았습니다.",
                          order=placed.as_dict())
        except Exception as exc:
            logger.warning("KIS 주문 처리 실패: %s: %s", type(exc).__name__, str(exc)[:160])
            result.update(ok=False, status="kis_error", message=f"주문 처리 실패: {type(exc).__name__}")
        return result
    result.update(ok=False, status="mode_unknown", message="알 수 없는 실행 모드입니다.")
    return result


# --- 자동 점검 · 푸시 ----------------------------------------------------------
def check_config(config: dict, db_path: str | None = None, execute: bool = True,
                 notify: bool = True) -> dict:
    """종목 하나 평가 → (필요하면) 실행·푸시 — 자동 점검과 `지금 판단 확인`이 함께 쓴다."""
    signal = evaluate(config, persist=True, db_path=db_path)
    if execute:
        signal["execution"] = execute_signal(config, signal, db_path=db_path)
    if notify and signal.get("action") in ("BUY", "SELL"):
        signal["push"] = notify_signal(config, signal, db_path=db_path)
    return signal


def build_push_message(signal: dict) -> dict:
    """푸시 제목·본문 — 매수/매도 신호를 한 줄에(이유 + 수량·금액)."""
    action = signal.get("action")
    label = _ACTION_LABELS.get(action, action)
    emoji = _ACTION_EMOJI.get(action, "🎯")
    ticker = signal.get("ticker")
    currency = signal.get("currency") or "USD"
    price = signal.get("price") or 0
    price_text = (f"₩{price:,.0f}" if currency == "KRW" else f"${price:,.2f}")
    qty = signal.get("recommended_qty") or 0
    amount = signal.get("recommended_amount_krw") or 0
    reason = str(signal.get("reason") or "")[:140]
    body = f"{reason} · {qty:g}주 ≈ ₩{amount:,.0f} (현재가 {price_text})"
    return {
        "title": f"{emoji} {ticker} {label} 신호",
        "body": body,
        "data": {"screen": "single", "id": str(signal.get("id") or ""),
                 "ticker": str(ticker or ""), "action": str(action or "")},
    }


def notify_signal(config: dict, signal: dict, db_path: str | None = None) -> dict:
    """그 종목 주인의 기기로 푸시 — 실패는 조용히(예외를 밖으로 던지지 않는다)."""
    try:
        import fcm
        message = build_push_message(signal)
        return fcm._dispatch(message["title"], message["body"], message["data"], db_path,
                             user_id=int(config.get("user_id") or 1))
    except Exception as exc:
        logger.warning("단일 종목 푸시 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        return {"sent": 0, "configured": False, "error": "push_failed"}


def run_check(db_path: str | None = None, market: str | None = None,
              user_id: int | None = None, force: bool = False,
              execute: bool = True, notify: bool = True) -> dict:
    """등록 종목 일괄 점검 — `enabled`만, 같은 날 같은 신호는 푸시하지 않는다.

    `force=True`면 같은 날 이미 점검했어도 다시 본다(수동 실행).
    """
    configs = list_configs(user_id, db_path)
    scope = (market or "").strip().upper()
    today = kst_today()
    done = []
    skipped = []
    for cfg in configs:
        if not cfg.get("enabled"):
            skipped.append({"id": cfg["id"], "ticker": cfg["ticker"], "reason": "disabled"})
            continue
        if scope in MARKETS and (cfg.get("market") or "US") != scope:
            continue
        try:
            previous = cfg.get("last_action") or ""
            previous_day = cfg.get("last_signal_day") or ""
            signal = evaluate(cfg, persist=True, db_path=db_path)
            if execute:
                signal["execution"] = execute_signal(cfg, signal, db_path=db_path)
            should_push = (notify and signal.get("action") in ("BUY", "SELL")
                           and (force or signal.get("action") != previous
                                or previous_day != today))
            if should_push:
                signal["push"] = notify_signal(cfg, signal, db_path=db_path)
            done.append({"id": cfg["id"], "ticker": cfg["ticker"],
                         "action": signal.get("action"), "reason": signal.get("reason"),
                         "pushed": bool(signal.get("push"))})
        except Exception as exc:
            logger.warning("단일 종목 점검 실패(%s): %s: %s", cfg.get("ticker"),
                           type(exc).__name__, str(exc)[:160])
            skipped.append({"id": cfg["id"], "ticker": cfg.get("ticker"),
                            "reason": type(exc).__name__})
    return {"ok": True, "checked": done, "skipped": skipped, "count": len(done),
            "day": today, "at": _now_iso()}


def _due_markets(now: datetime | None = None) -> list[str]:
    """지금 자동 점검할 시장 — 정해진 시각(한국 15:40 · 미국 06:20 KST)부터 2시간 안."""
    current = (now or datetime.now(KST)).astimezone(KST)
    out = []
    for scope, (hour, minute) in RUN_AT.items():
        slot = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if current < slot:
            continue
        if (current - slot).total_seconds() > AUTO_MAX_LATE_MIN * 60:
            continue
        try:
            import paper_trading
            if not paper_trading.is_auto_trading_day(scope, slot):
                continue
        except Exception:   # 휴장 판정을 못 하면 요일만 본다
            if slot.weekday() >= 5:
                continue
        out.append(scope)
    return out


def _auto_loop() -> None:
    """5분마다 시장별로 하루 한 번 점검 — 실패는 기록만 하고 계속 돈다."""
    ran: dict[str, str] = {}
    while not _AUTO_STOP.is_set():
        try:
            now = datetime.now(KST)
            AUTO_STATE["last_check"] = now.isoformat(timespec="seconds")
            today = now.date().isoformat()
            for scope in _due_markets(now):
                if ran.get(scope) == today:
                    continue
                result = run_check(market=scope, execute=True, notify=True)
                ran[scope] = today
                AUTO_STATE["last_run"] = now.isoformat(timespec="seconds")
                logger.info("단일 종목 자동 점검(%s): %d건", scope, result.get("count") or 0)
        except Exception as exc:
            AUTO_STATE["last_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
            logger.warning("단일 종목 자동 점검 실패: %s", AUTO_STATE["last_error"])
        _AUTO_STOP.wait(max(30, AUTO_INTERVAL_SEC))


def start_auto() -> bool:
    """자동 점검 루프 시작(이미 돌면 False). `SINGLE_AUTO=0`이면 끈다."""
    global _AUTO_THREAD
    if (os.environ.get("SINGLE_AUTO") or "1").strip() in ("0", "false", "False"):
        return False
    with _BACKTEST_LOCK:   # 스레드 생성만 직렬화(락 하나로 충분)
        if _AUTO_THREAD and _AUTO_THREAD.is_alive():
            return False
        _AUTO_STOP.clear()
        _AUTO_THREAD = threading.Thread(target=_auto_loop, name="single-stock-auto", daemon=True)
        _AUTO_THREAD.start()
        AUTO_STATE["started"] = True
        logger.info("단일 종목 자동 점검 루프 시작(한국 %02d:%02d · 미국 %02d:%02d KST)",
                    *RUN_AT["KR"], *RUN_AT["US"])
        return True


def stop_auto() -> None:
    _AUTO_STOP.set()
    AUTO_STATE["started"] = False


def auto_status() -> dict:
    return {
        "enabled": (os.environ.get("SINGLE_AUTO") or "1").strip() not in ("0", "false", "False"),
        "running": bool(_AUTO_THREAD and _AUTO_THREAD.is_alive()),
        "kr_run_at": f"{RUN_AT['KR'][0]:02d}:{RUN_AT['KR'][1]:02d}",
        "us_run_at": f"{RUN_AT['US'][0]:02d}:{RUN_AT['US'][1]:02d}",
        "max_late_min": AUTO_MAX_LATE_MIN,
        **{key: AUTO_STATE.get(key) for key in ("last_check", "last_run", "last_error")},
    }


def clear_cache() -> None:
    """백테스트·시세 캐시 비우기(진단·테스트)."""
    with _BACKTEST_LOCK:
        BACKTEST_CACHE.clear()
    realtime_quotes.clear_cache()
