"""증시 휴장일(KRX·NYSE/NASDAQ) 표 — 자동 매매가 쉬는 날을 건너뛰게 한다(v2.27).

왜 표를 직접 두나
-----------------
`holidays` 같은 외부 패키지는 연도·국가별 데이터가 패키지 배포 시점에 묶여 오고, 국내
대체공휴일·선거일·연말 휴장처럼 **증시만 쉬는 날**은 따로 들어 있지 않다(근로자의 날,
12/31, 지방선거일, 제헌절 부활 등). 자동 매매가 공휴일에 주문을 내면 그날 시세가 없어
직전 종가로 사고파는 사고가 나므로, 거래소 공지 기준의 **명시적 날짜 표**를 두고 단위
테스트로 고정한다.

범위
----
- `KR`: 한국거래소(KRX) 유가증권·코스닥 휴장일 (주말·공휴일·대체공휴일·근로자의 날·
  지방선거일·연말 휴장 12/31).
- `US`: NYSE/NASDAQ 휴장일 (신정·MLK·대통령의 날·성금요일·메모리얼·Juneteenth·독립기념일·
  노동절·추수감사절·성탄절, 토/일과 겹치면 관측일).
- 표에 없는 연도는 **기존 동작(월~금)**으로 돌아가되, 그 해 첫 판단에서 한 번 경고를 남긴다
  — 조용히 공휴일에 매매하는 것보다 로그에 남는 편이 낫다.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Iterable

logger = logging.getLogger("market_calendar")

# 표를 채운 연도 — 이 밖의 연도는 요일만 본다(경고 1회).
KNOWN_YEARS = (2026, 2027)

# 2026년 KRX 휴장일 (주말·주말과 겹친 공휴일 제외, 거래소 공지 기준 17일).
_KR_2026 = (
    (1, 1, "신정"),
    (2, 16, "설날 연휴"),
    (2, 17, "설날"),
    (2, 18, "설날 연휴"),
    (3, 2, "삼일절 대체공휴일"),
    (5, 1, "근로자의 날"),
    (5, 5, "어린이날"),
    (5, 25, "부처님오신날 대체공휴일"),
    (6, 3, "전국동시지방선거"),
    (7, 17, "제헌절"),
    (8, 17, "광복절 대체공휴일"),
    (9, 24, "추석 연휴"),
    (9, 25, "추석"),
    (10, 5, "개천절 대체공휴일"),
    (10, 9, "한글날"),
    (12, 25, "성탄절"),
    (12, 31, "연말 휴장"),
)

# 2027년 KRX 휴장일 (16일).
_KR_2027 = (
    (1, 1, "신정"),
    (2, 8, "설날 연휴"),
    (2, 9, "설날 대체공휴일"),
    (3, 1, "삼일절"),
    (5, 3, "노동절 대체공휴일"),
    (5, 5, "어린이날"),
    (5, 13, "부처님오신날"),
    (7, 19, "제헌절 대체공휴일"),
    (8, 16, "광복절 대체공휴일"),
    (9, 14, "추석 연휴"),
    (9, 15, "추석"),
    (9, 16, "추석 연휴"),
    (10, 4, "개천절 대체공휴일"),
    (10, 11, "한글날 대체공휴일"),
    (12, 27, "성탄절 대체공휴일"),
    (12, 31, "연말 휴장"),
)

# 2026년 NYSE·NASDAQ 휴장일 (10일).
_US_2026 = (
    (1, 1, "New Year's Day"),
    (1, 19, "Martin Luther King Jr. Day"),
    (2, 16, "Presidents' Day"),
    (4, 3, "Good Friday"),
    (5, 25, "Memorial Day"),
    (6, 19, "Juneteenth"),
    (7, 3, "Independence Day (관측)"),
    (9, 7, "Labor Day"),
    (11, 26, "Thanksgiving Day"),
    (12, 25, "Christmas Day"),
)

# 2027년 NYSE·NASDAQ 휴장일 (10일).
_US_2027 = (
    (1, 1, "New Year's Day"),
    (1, 18, "Martin Luther King Jr. Day"),
    (2, 15, "Presidents' Day"),
    (3, 26, "Good Friday"),
    (5, 31, "Memorial Day"),
    (6, 18, "Juneteenth (관측)"),
    (7, 5, "Independence Day (관측)"),
    (9, 6, "Labor Day"),
    (11, 25, "Thanksgiving Day"),
    (12, 24, "Christmas Day (관측)"),
)


def _to_map(rows: Iterable[tuple[int, int, str]], year: int) -> dict[date, str]:
    return {date(year, month, day): name for month, day, name in rows}


# `{"KR": {연도: {날짜: 사유}}}`
HOLIDAYS: dict[str, dict[int, dict[date, str]]] = {
    "KR": {2026: _to_map(_KR_2026, 2026), 2027: _to_map(_KR_2027, 2027)},
    "US": {2026: _to_map(_US_2026, 2026), 2027: _to_map(_US_2027, 2027)},
}

_WARNED_YEARS: set[tuple[str, int]] = set()


def normalize_market(market: str | None) -> str:
    """`"kr"`/`"kospi"` → `"KR"`, `"us"`/`"nasdaq"` → `"US"`, 모르는 값은 빈 문자열."""
    token = str(market or "").strip().upper()
    if token in ("KR", "KOSPI", "KOSDAQ", "KRX"):
        return "KR"
    if token in ("US", "NYSE", "NASDAQ", "USA"):
        return "US"
    return ""


def holiday_name(market: str | None, day: date) -> str | None:
    """그 날이 휴장일이면 사유(`"성탄절"` 등), 아니면 None. 주말은 여기서 보지 않는다."""
    scope = normalize_market(market)
    if not scope:
        return None
    table = HOLIDAYS.get(scope, {}).get(day.year)
    if table is None:
        key = (scope, day.year)
        if key not in _WARNED_YEARS:   # 연도마다 한 번만 — 로그가 쌓이지 않게
            _WARNED_YEARS.add(key)
            logger.warning("%s 휴장일 표에 %s년이 없습니다 — 주말만 보고 자동 매매합니다"
                           "(market_calendar.KNOWN_YEARS 갱신 필요)", scope, day.year)
        return None
    return table.get(day)


def is_market_holiday(market: str | None, day: date) -> bool:
    """그 시장이 그 날 문을 닫는 공휴일(대체공휴일·연말 휴장 포함)인가."""
    return holiday_name(market, day) is not None


def is_trading_day(market: str | None, day: date) -> bool:
    """평일이면서 휴장일이 아닌 날 — 모르는 시장은 기존 동작(요일만)을 지킨다."""
    if day.weekday() >= 5:
        return False
    scope = normalize_market(market)
    if not scope:
        return True
    return not is_market_holiday(scope, day)


def holidays_in(market: str | None, year: int) -> dict[date, str]:
    """그 해 표(읽기 전용 복사본) — 화면·진단용."""
    scope = normalize_market(market)
    return dict(HOLIDAYS.get(scope, {}).get(year) or {})
