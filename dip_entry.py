"""하락장 과매도 저점매수 — 지수가 20일선 아래에서 밀릴 때의 '되돌림' 전략.

왜 필요한가
-----------
하락장(레짐 `bear`)에서 추세 추종 매수는 '떨어지는 칼'을 잡는 쪽에 가깝다. 20일선 위로
올라선 종목은 하락장에서도 드물고, 그 몇 종목마저 지수와 같이 밀린다. 그래서 하락장에서는
후보를 **과매도(RSI 14 이하 35)이면서 20일선보다 5% 이상 아래로 빠진 종목**으로 바꾸고,
가장 많이 빠진(RSI 가장 낮은) 종목부터 본다. 되돌림은 짧으므로 익절도 짧게 — 저점매수로
들어간 포지션은 **+5% 순수익률에서 전량 익절**한다(`paper_trading._run_locked`가 판단).

이 모듈이 하는 일
-----------------
- 거르기·정렬: `screen(rows)` — 순수 함수. 스크리너 스냅샷 행(`price`·`ma20`·`rsi14`)만 받는다.
- 표식: `DIP_TAG`(`[하락장 저점반등]`)와 `buy_reason()` — 체결 사유·UI·FCM에 그대로 보인다.
- 규칙 값: `RSI_MAX`·`BELOW_MA20_PCT`·`TAKE_PROFIT_PCT` (`PAPER_DIP_*` 환경변수로 바꾼다).

후보 목록을 만드는 일(지표·섹터·정량 점수·실측 확률·ATR)은 `paper_trading.dip_candidates`가
한다 — 이 모듈은 스크리너·시세·DB를 모르는 채로 남겨 테스트하기 쉽게 둔다.
"""

from __future__ import annotations

import math
import os

# 체결 사유·알림에 붙는 표식 — 화면과 FCM이 이 문구로 저점매수 체결을 구분한다.
DIP_TAG = "[하락장 저점반등]"

ENV_ENABLED = "PAPER_DIP_BUY"
# 과매도 기준: RSI(14)가 이 값 이하.
RSI_MAX = float(os.environ.get("PAPER_DIP_RSI_MAX", "35"))
# 20일선 대비 이만큼(%) 이상 아래로 빠져 있어야 '눌림'으로 본다(5 → 현재가 ≤ 20일선 x 0.95).
BELOW_MA20_PCT = float(os.environ.get("PAPER_DIP_BELOW_MA20_PCT", "5"))
# 저점매수 포지션의 빠른 익절 기준(순수익률 %, 전량). 기존 1차 분할 익절(+7%)보다 이르다.
TAKE_PROFIT_PCT = float(os.environ.get("PAPER_DIP_TAKE_PROFIT_PCT", "5"))
# 한 번에 AI·정량 판단에 넘길 저점 후보 수(RSI 낮은 순).
MAX_CANDIDATES = max(1, int(os.environ.get("PAPER_DIP_CANDIDATES", "10")))


def enabled() -> bool:
    """`PAPER_DIP_BUY=0`이면 하락장에서도 예전처럼 추세 추종 후보를 쓴다(진단·롤백 스위치)."""
    return (os.environ.get(ENV_ENABLED) or "1").strip() not in ("0", "false", "False")


def _num(value):
    """JSON 호환 숫자 또는 None — NaN·inf는 '값 없음'으로 본다."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def rules() -> dict:
    """이 전략의 규칙 값 — 응답 `rules`에 실어 화면·프롬프트가 같은 숫자를 보게 한다."""
    return {
        "dip_buy_enabled": enabled(),
        "dip_rsi_max": RSI_MAX,
        "dip_below_ma20_pct": BELOW_MA20_PCT,
        "dip_take_profit_pct": TAKE_PROFIT_PCT,
    }


def oversold(row: dict | None) -> bool:
    """한 종목 행이 '과매도 눌림' 조건인지 — RSI(14) ≤ 35 이고 현재가가 20일선보다 5% 이상 아래.

    값이 없으면(RSI·20일선을 못 구한 종목) 조건을 만족하지 않은 것으로 본다 — 근거 없이
    '과매도'라고 부르지 않는다.
    """
    if not isinstance(row, dict):
        return False
    rsi = _num(row.get("rsi14"))
    price = _num(row.get("price"))
    ma20 = _num(row.get("ma20"))
    if rsi is None or price is None or ma20 is None or ma20 <= 0 or price <= 0:
        return False
    if rsi > RSI_MAX:
        return False
    return price <= ma20 * (1.0 - BELOW_MA20_PCT / 100.0)


def below_ma20_pct(row: dict | None) -> float | None:
    """현재가가 20일선에서 얼마나 아래인지(%) — 음수면 아래. 모르면 None."""
    if not isinstance(row, dict):
        return None
    price = _num(row.get("price"))
    ma20 = _num(row.get("ma20"))
    if price is None or ma20 is None or ma20 <= 0:
        return None
    return round((price / ma20 - 1.0) * 100.0, 2)


def screen(rows, limit: int | None = None) -> list[dict]:
    """스크리너 스냅샷 행 → 과매도 눌림 후보(RSI 낮은 순).

    반환 행은 입력 행의 **복사본**에 `dip_rsi14`·`dip_below_ma20_pct`를 더한 것이다(원본은
    그대로 둔다 — 스크리너 캐시를 매매가 건드리지 않게). 같은 종목이 두 번 오면 한 번만 남긴다.
    """
    picked: list[dict] = []
    seen: set[str] = set()
    for row in rows or []:
        if not oversold(row):
            continue
        ticker = str(row.get("ticker") or "").strip().upper()
        if not ticker or ticker in seen:
            continue
        seen.add(ticker)
        item = dict(row)
        item["ticker"] = ticker
        item["dip_rsi14"] = round(_num(row.get("rsi14")) or 0.0, 2)
        item["dip_below_ma20_pct"] = below_ma20_pct(row)
        picked.append(item)
    # 가장 많이 빠진(RSI 가장 낮은) 종목부터 — 같으면 20일선에서 더 멀리 떨어진 쪽.
    picked.sort(key=lambda item: (item["dip_rsi14"],
                                  item["dip_below_ma20_pct"]
                                  if item["dip_below_ma20_pct"] is not None else 0.0))
    if limit is not None:
        return picked[:max(0, int(limit))]
    return picked


def buy_reason(reason, row: dict | None = None, rank: int | None = None,
               total: int | None = None) -> str:
    """저점매수 체결 사유 — `[하락장 저점반등] 저점 후보 10종목 중 2위 · RSI 26.4 · 20일선 -7.2% — 사유`.

    `paper_trades.reason`(최대 400자)·`paper_positions.reason`에 그대로 들어가 UI와 FCM 알림에
    보인다. 순위·RSI를 모르면 그 자리를 비운다(지어내지 않는다).
    """
    text = " ".join(str(reason or "").split()).strip()
    row = row if isinstance(row, dict) else {}
    head = DIP_TAG
    if rank and total:
        head += f" 저점 후보 {int(total)}종목 중 {int(rank)}위"
    bits: list[str] = []
    rsi = _num(row.get("rsi14"))
    if rsi is not None:
        bits.append(f"RSI {rsi:.1f}")
    below = _num(row.get("dip_below_ma20_pct"))
    if below is None:
        below = below_ma20_pct(row)
    if below is not None:
        bits.append(f"20일선 {below:+.1f}%")
    if bits:
        head += " · " + " · ".join(bits)
    return (f"{head} — {text}" if text else head)[:400]


def take_profit_reason(pnl_pct, gross_pct=None) -> str:
    """저점매수 포지션의 빠른 익절 사유 — 손절·트레일링과 구분되는 문구(`빠른 익절`)."""
    gross_note = f", 주가 {gross_pct:+.1f}%" if gross_pct is not None else ""
    return (f"{DIP_TAG} 빠른 익절 기준(+{TAKE_PROFIT_PCT:.1f}%) 도달 — 수수료·세금 반영 "
            f"순수익률 {pnl_pct:.1f}%{gross_note}, 전량 매도")
