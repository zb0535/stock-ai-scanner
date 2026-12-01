"""최근 6개월 실측 확률·기댓값 엔진.

왜 필요한가
-----------
스크리너·AI 해설은 "지금 이 종목이 싼가/강한가"를 말하지만, **그 자리에서 사면 10거래일 뒤에
얼마를 기대할 수 있는가**는 말해 주지 않는다. 이 모듈은 과거 6개월 일봉(약 120거래일)을
그대로 되감아, 비슷한 자리에서 진입했을 때 실제로 어떻게 됐는지를 센다.

계산하는 값(모두 %)
- `price_percentile_6m`: 최근 6개월 종가 분포에서 현재가의 백분위(0~100). 100이면 6개월 최고가 부근.
- `prob_up_5_first_10d`: 10거래일 안에 -5%보다 **먼저** +5%에 닿은 진입일의 비율.
- `prob_down_5_first_10d`: 10거래일 안에 +5%보다 **먼저** -5%에 닿은 비율.
- `prob_down_10_10d`: 10거래일 안에 어느 날이든 -10% 이하로 내려간 비율(꼬리 위험).
- `expected_value_10d_pct`: 왕복 비용 약 0.25%를 반영한 10거래일 기대 수익률
  = prob_up × (5 − 0.25) − prob_down × (5 + 0.25). 이익은 비용만큼 깎이고 손실은 비용만큼 커진다.

설계 원칙
- **지어내지 않는다**: 표본이 20거래일 미만이면 모든 값을 None으로 돌려준다(화면은 '-').
- **절대 실패하지 않는다**: 함수는 예외를 흡수하고 None 채운 dict를 돌려준다 — 이 값 때문에
  주식 질문·모의투자가 500이 되면 안 된다.
- 하루 안에 +5%와 -5%를 모두 건드린 경우는 **손절이 먼저 닿았다고 보수적으로 센다**(저가를 먼저 본다).
  이런 날은 드물고, 매수 판단에서 낙관적으로 세는 것보다 안전하다.
"""
from __future__ import annotations

import logging

import pandas as pd

import stock_tools

logger = logging.getLogger("prob_stats")

MIN_DAYS = 20              # 이보다 짧으면 통계를 내지 않는다
HORIZON_DAYS = 10          # 향후 관찰 거래일
UP_TARGET_PCT = 5.0        # 익절 목표
DOWN_TARGET_PCT = 5.0      # 손절 목표
DOWN_TAIL_PCT = 10.0       # 꼬리 위험(-10%)
ROUND_TRIP_FEE_PCT = 0.25  # 왕복 비용(수수료·세금·스프레드) — 한국 0.21%, 미국 0.3%의 중간값

# 기대값 = p_up×(목표−비용) − p_down×(손절+비용)
UP_WIN_PCT = UP_TARGET_PCT - ROUND_TRIP_FEE_PCT     # 4.75
DOWN_LOSS_PCT = DOWN_TARGET_PCT + ROUND_TRIP_FEE_PCT  # 5.25

KEYS = ("price_percentile_6m", "prob_up_5_first_10d", "prob_down_5_first_10d",
        "prob_down_10_10d", "expected_value_10d_pct")


def empty() -> dict:
    """값을 계산할 수 없을 때의 모양(키는 항상 있다 — 클라이언트가 분기 없이 읽는다)."""
    out = {key: None for key in KEYS}
    out.update({"samples": 0, "window_days": 0, "horizon_days": HORIZON_DAYS,
                "fee_pct": ROUND_TRIP_FEE_PCT})
    return out


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def _frame(hist) -> pd.DataFrame | None:
    """6개월 일봉 → Close/High/Low만 남긴 정리된 DataFrame(없으면 None)."""
    if hist is None or getattr(hist, "empty", True):
        return None
    cols = [name for name in ("Close", "High", "Low") if name in getattr(hist, "columns", [])]
    if "Close" not in cols:
        return None
    frame = hist[cols].copy()
    if "High" not in frame.columns:
        frame["High"] = frame["Close"]
    if "Low" not in frame.columns:
        frame["Low"] = frame["Close"]
    frame = frame.dropna(subset=["Close", "High", "Low"])
    return frame if len(frame) >= MIN_DAYS else None


def analyze(hist, price=None) -> dict:
    """일봉 DataFrame → 실측 확률·기대값 dict(표본 부족이면 None 값)."""
    out = empty()
    try:
        frame = _frame(hist)
        if frame is None:
            return out
        closes = [float(v) for v in frame["Close"].tolist()]
        highs = [float(v) for v in frame["High"].tolist()]
        lows = [float(v) for v in frame["Low"].tolist()]
        current = _num(price) or closes[-1]
        if current is None or current <= 0:
            return out

        up_hits = 0
        down_hits = 0
        tail_hits = 0
        samples = 0
        last_entry = len(closes) - HORIZON_DAYS
        for index in range(max(0, last_entry)):
            entry = closes[index]
            if entry <= 0:
                continue
            up_level = entry * (1 + UP_TARGET_PCT / 100.0)
            down_level = entry * (1 - DOWN_TARGET_PCT / 100.0)
            tail_level = entry * (1 - DOWN_TAIL_PCT / 100.0)
            samples += 1
            first = None
            tailed = False
            for offset in range(1, HORIZON_DAYS + 1):
                day = index + offset
                if day >= len(closes):
                    break
                low, high = lows[day], highs[day]
                if low <= tail_level:
                    tailed = True
                if first is None:
                    # 같은 날 양쪽을 건드렸다면 손절(저가)이 먼저 닿은 것으로 보수적으로 센다.
                    if low <= down_level:
                        first = "down"
                    elif high >= up_level:
                        first = "up"
            if first == "up":
                up_hits += 1
            elif first == "down":
                down_hits += 1
            if tailed:
                tail_hits += 1

        if samples <= 0:
            return out

        below = sum(1 for value in closes if value <= current)
        percentile = below / len(closes) * 100.0
        prob_up = up_hits / samples * 100.0
        prob_down = down_hits / samples * 100.0
        prob_tail = tail_hits / samples * 100.0
        ev = prob_up / 100.0 * UP_WIN_PCT - prob_down / 100.0 * DOWN_LOSS_PCT

        out.update({
            "price_percentile_6m": round(percentile, 1),
            "prob_up_5_first_10d": round(prob_up, 1),
            "prob_down_5_first_10d": round(prob_down, 1),
            "prob_down_10_10d": round(prob_tail, 1),
            "expected_value_10d_pct": round(ev, 2),
            "samples": samples,
            "window_days": len(closes),
            "up_hits": up_hits,
            "down_hits": down_hits,
            "tail_hits": tail_hits,
        })
        return out
    except Exception as exc:  # 이 값 때문에 요청이 죽으면 안 된다
        logger.warning("실측 확률 계산 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        return empty()


def analyze_ticker(ticker: str, price=None) -> dict:
    """티커 하나의 6개월 일봉으로 확률·기대값을 계산한다(일봉은 `stock_tools` 캐시 재사용)."""
    try:
        hist = stock_tools.get_history(str(ticker or "").strip().upper(), "6mo")
    except Exception as exc:
        logger.warning("%s: 6개월 일봉 조회 실패 → %s: %s", ticker, type(exc).__name__, str(exc)[:120])
        return empty()
    return analyze(hist, price=price)
