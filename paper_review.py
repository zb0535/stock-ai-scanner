"""AI 매매 복기 — 이미 쌓인 체결(`paper_trades`)로 승률·신호별 성과를 센다.

무엇을 세나
-----------
"이 AI가 잘하고 있나"를 숫자로 보려면 **끝난 거래**만 봐야 한다. 끝난 거래는
`realized_pnl_krw`가 기록된 매도 체결이다. 각 매도 건은 그 종목의 **직전 매수 사유**와
이어 붙여, 어떤 신호로 산 종목이 이겼는지·어떤 매도 규칙이 돈을 남겼는지 나눠 센다.

- 한 건의 손익률 = `realized_pnl_krw / 원가 × 100`. 원가는 `(매도대금 - 비용) - 실현손익`
  이다(`paper_trading._fill_sell`의 회계 그대로 — 매수 수수료가 든 원가를 되돌린 값).
- 승리 = 실현손익 > 0(수수료·세금·환차를 모두 뺀 순액 기준).
- 매도 유형: 손절 / 1차 분할 익절 / 트레일링 스탑 / AI 매도 / 수동 매도 / 배당·기타.
  판정은 `paper_trading`이 체결 사유에 남기는 문구 접두어를 그대로 쓴다.
- 매수 신호: 사유 문장의 키워드(정배열·거래량·RSI·기대값·갭·백분위)와 `quant` 점수 구간.
  한 매수에 키워드가 여럿이면 **각 신호에 모두** 한 건씩 들어간다(그래서 신호별 n 합계는
  전체 건수보다 클 수 있다).

설계 원칙
---------
- 순수 함수(`build_review(trades)`) — DB·네트워크를 모른다. 표본이 0건이어도 깨지지 않고
  `count: 0`, `win_rate_pct: null`로 정확히 알려 준다(0%와 '표본 없음'은 다르다).
- 숫자는 화면이 그대로 쓰도록 소수 둘째 자리까지 반올림한다.
"""

from __future__ import annotations

import re

# 매도 유형 — (키, 화면 라벨, 사유 문구에 이 말이 있으면 그 유형).
# 순서가 곧 우선순위다(수동 매도 문구는 다른 규칙 문구와 겹치지 않지만 먼저 본다).
SELL_KINDS = (
    ("manual", "수동 매도", ("[수동 매도]",)),
    ("ai", "AI 매도", ("AI 매도 판단", "AI 판단 매도")),
    ("stop_loss", "손절", ("손절 기준", "변동성 손절")),
    # v2.34 — 하락장 저점매수 포지션의 +5% 빠른 익절(1차 분할 익절과 구분해 센다).
    ("dip_tp", "저점반등 익절", ("빠른 익절",)),
    ("partial_tp", "분할 익절", ("분할 익절",)),
    ("trailing", "트레일링 스탑", ("트레일링",)),
    ("other", "기타", ()),
)

# 매수 신호 — 사유 문장에 이 키워드가 들어 있으면 그 신호로 산 것으로 본다.
SIGNAL_KEYWORDS = (
    ("ma_align", "정배열", ("정배열",)),
    ("volume", "거래량 급증", ("거래량",)),
    ("rsi", "RSI", ("rsi",)),
    ("expected_value", "기대값 플러스", ("기대값",)),
    ("gap", "갭", ("갭",)),
    ("percentile", "백분위", ("백분위",)),
)
QUANT_HIGH = ("quant_high", "고점수(quant 80+)")
QUANT_MID = ("quant_mid", "중점수(quant 60~79)")
QUANT_LOW = ("quant_low", "저점수(quant 60 미만)")
QUANT_BANDS = (QUANT_HIGH, QUANT_MID, QUANT_LOW)
SIGNAL_LABELS = {key: label for key, label, _ in SIGNAL_KEYWORDS}
SIGNAL_LABELS.update({key: label for key, label in QUANT_BANDS})

_QUANT_RE = re.compile(r"quant\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
# 매수 사유 앞머리의 후보 순위 — `[후보 10종목 중 2위 · quant 88] …`
_RANK_RE = re.compile(r"\[후보\s*([0-9]+)종목\s*중\s*([0-9]+)위")


def sell_kind(reason) -> tuple[str, str]:
    """매도 사유 문구 → (키, 라벨). 모르는 문구는 기타."""
    text = str(reason or "")
    for key, label, needles in SELL_KINDS:
        if not needles:
            continue
        if any(needle in text for needle in needles):
            return key, label
    return "other", "기타"


def sell_kind_label(reason) -> str:
    return sell_kind(reason)[1]


def quant_score(reason) -> float | None:
    """매수 사유에 적힌 quant 점수(있으면). 없으면 None — 지어내지 않는다."""
    match = _QUANT_RE.search(str(reason or ""))
    if not match:
        return None
    try:
        return float(match.group(1))
    except (TypeError, ValueError):
        return None


def quant_band(reason) -> tuple[str, str] | None:
    score = quant_score(reason)
    if score is None:
        return None
    if score >= 80:
        return QUANT_HIGH
    if score >= 60:
        return QUANT_MID
    return QUANT_LOW


def candidate_rank_of(reason) -> tuple[int | None, int | None]:
    """사유 앞머리의 (순위, 전체 후보 수). 없으면 (None, None)."""
    match = _RANK_RE.search(str(reason or ""))
    if not match:
        return None, None
    try:
        return int(match.group(2)), int(match.group(1))
    except (TypeError, ValueError):
        return None, None


def signals_of(reason) -> list[str]:
    """매수 사유 → 신호 키 목록(중복 없이, 정의 순서대로)."""
    text = str(reason or "")
    lowered = text.lower()
    keys: list[str] = []
    for key, _label, needles in SIGNAL_KEYWORDS:
        if any(needle in lowered for needle in needles):
            keys.append(key)
    band = quant_band(text)
    if band:
        keys.append(band[0])
    rank, total = candidate_rank_of(text)
    if rank and total and rank <= 3:
        keys.append("rank_top")
    return keys


def signal_labels() -> dict:
    labels = dict(SIGNAL_LABELS)
    labels["rank_top"] = "후보 1~3위"
    return labels


def _num(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def _round(value, digits: int = 2):
    if value is None:
        return None
    return round(float(value), digits)


def _rate(wins: int, count: int) -> float | None:
    if count <= 0:
        return None
    return round(wins / count * 100.0, 1)


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), 2)


def _empty_bucket(key: tuple[str, str]) -> dict:
    return {
        "key": key[0], "label": key[1], "count": 0, "wins": 0,
        "win_rate_pct": None, "avg_return_pct": None, "realized_pnl_krw": 0.0,
    }


def _close_rows(trades: list[dict]) -> tuple[list[dict], int]:
    """체결 목록 → 끝난 거래 목록(오래된 것부터)과 '직전 매수 없이 판' 건수.

    매도 한 건마다 그 종목의 **직전 매수**를 짝지어 매수 사유를 붙인다(분할 익절로 두 번 팔아도
    같은 매수의 사유가 두 건에 붙는다). 배당(DIVIDEND)은 짝짓기에 쓰지 않는다.
    """
    last_buy: dict[str, dict] = {}
    closed: list[dict] = []
    unmatched = 0
    for trade in trades or []:
        if not isinstance(trade, dict):
            continue
        side = str(trade.get("side") or "").upper()
        ticker = str(trade.get("ticker") or "").strip().upper()
        if not ticker:
            continue
        if side == "BUY":
            last_buy[ticker] = trade
            continue
        if side != "SELL":
            continue
        realized = _num(trade.get("realized_pnl_krw"))
        if realized is None:
            continue
        amount = _num(trade.get("amount_krw")) or 0.0
        fee = _num(trade.get("fee_krw")) or 0.0
        cost = round(amount - fee - realized, 2)
        return_pct = (round(realized / cost * 100.0, 2) if cost > 0 else None)
        buy = last_buy.get(ticker)
        if buy is None:
            unmatched += 1
        closed.append({
            "ticker": ticker,
            "name": str(trade.get("name") or "").strip(),
            "market": str(trade.get("market") or "").upper(),
            "sell_date": str(trade.get("trade_date") or "")[:10],
            "sell_kind": sell_kind(trade.get("reason"))[0],
            "sell_label": sell_kind_label(trade.get("reason")),
            "sell_reason": str(trade.get("reason") or "")[:160],
            "buy_reason": str((buy or {}).get("reason") or "")[:160],
            "buy_date": str((buy or {}).get("trade_date") or "")[:10],
            "pnl_krw": round(realized, 2),
            "return_pct": return_pct,
            "win": realized > 0,
        })
    return closed, unmatched


def build_review(trades: list[dict], recent_limit: int = 8) -> dict:
    """체결 목록(오래된 것부터) → 복기 통계.

    `trades`는 `paper_store.recent_trades()`를 **오래된 것부터** 뒤집어 넘긴다.
    """
    closed, unmatched = _close_rows(trades)
    returns = [row["return_pct"] for row in closed if row["return_pct"] is not None]
    wins = sum(1 for row in closed if row["win"])
    pnl = round(sum(row["pnl_krw"] for row in closed), 2)
    best = max(closed, key=lambda row: row["pnl_krw"]) if closed else None
    worst = min(closed, key=lambda row: row["pnl_krw"]) if closed else None

    by_sell = {key: _empty_bucket((key, label)) for key, label, _ in SELL_KINDS}
    by_signal = {key: _empty_bucket((key, label))
                 for key, label in signal_labels().items()}
    for row in closed:
        bucket = by_sell.get(row["sell_kind"]) or by_sell["other"]
        bucket["count"] += 1
        bucket["wins"] += 1 if row["win"] else 0
        bucket["realized_pnl_krw"] = round(bucket["realized_pnl_krw"] + row["pnl_krw"], 2)
        bucket.setdefault("_returns", []).append(row["return_pct"])
        for key in signals_of(row["buy_reason"]):
            sign = by_signal.get(key)
            if not sign:
                continue
            sign["count"] += 1
            sign["wins"] += 1 if row["win"] else 0
            sign["realized_pnl_krw"] = round(sign["realized_pnl_krw"] + row["pnl_krw"], 2)
            sign.setdefault("_returns", []).append(row["return_pct"])

    def finish(buckets: dict) -> list[dict]:
        out: list[dict] = []
        for bucket in buckets.values():
            values = [value for value in bucket.pop("_returns", []) if value is not None]
            bucket["win_rate_pct"] = _rate(bucket["wins"], bucket["count"])
            bucket["avg_return_pct"] = _mean(values)
            out.append(bucket)
        return out

    sell_rows = finish(by_sell)
    # 표본이 있는 유형을 먼저, 없으면 정의 순서 그대로 — 화면이 늘 같은 순서로 보인다.
    sell_rows.sort(key=lambda row: (row["count"] <= 0,))
    signal_rows = finish(by_signal)

    recent = [
        {
            "ticker": row["ticker"], "name": row["name"], "market": row["market"],
            "sell_date": row["sell_date"], "buy_date": row["buy_date"],
            "sell_kind": row["sell_kind"], "sell_label": row["sell_label"],
            "pnl_krw": row["pnl_krw"], "return_pct": row["return_pct"],
            "buy_reason": row["buy_reason"],
        }
        for row in sorted(closed, key=lambda row: (row["sell_date"], row["ticker"]),
                          reverse=True)[:max(1, int(recent_limit))]
    ]

    return {
        "overall": {
            "closed": len(closed),
            "wins": wins,
            "losses": len(closed) - wins,
            "win_rate_pct": _rate(wins, len(closed)),
            "avg_return_pct": _mean(returns),
            "realized_pnl_krw": pnl,
            "avg_pnl_krw": (round(pnl / len(closed), 2) if closed else None),
            "best": ({"ticker": best["ticker"], "name": best["name"],
                      "pnl_krw": best["pnl_krw"], "return_pct": best["return_pct"]}
                     if best else None),
            "worst": ({"ticker": worst["ticker"], "name": worst["name"],
                       "pnl_krw": worst["pnl_krw"], "return_pct": worst["return_pct"]}
                      if worst else None),
        },
        "by_sell_reason": sell_rows,
        "by_signal": signal_rows,
        "recent": recent,
        "unmatched_sells": unmatched,
        "counts": {"trades": sum(1 for trade in (trades or []) if isinstance(trade, dict))},
    }
