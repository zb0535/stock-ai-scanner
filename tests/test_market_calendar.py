"""증시 휴장일 표 — 자동 매매가 공휴일에 주문하지 않는지(v2.27).

다루는 것
1. `market_calendar` 표 자체: KRX·NYSE 2026~2027 주요 휴장일(대체공휴일·선거일·연말 휴장 포함)
2. `is_auto_trading_day`: 평일이라도 휴장일이면 False, 수동 실행은 막지 않는다
3. 미국은 **동부시간** 날짜로 판정 — KST 토요일 06:20(ET 금요일 마감)이 ET 휴장일이면 False
4. `next_auto_info`: 휴장일 다음 안내가 다음 거래일로 넘어간다
5. 표에 없는 연도는 기존 동작(평일)으로 돌아가고 경고를 한 번 남긴다

실행: python -m pytest tests/test_market_calendar.py -q
"""

import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import market_calendar  # noqa: E402
import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

KST = timezone(timedelta(hours=9))


def kst(year, month, day, hour=0, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=KST)


class CalendarTableTests(unittest.TestCase):
    def test_kr_2026_major_holidays(self):
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 1, 1)))
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 2, 17)))
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 3, 2)), "삼일절 대체")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 5, 1)), "근로자의 날")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 5, 5)))
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 5, 25)), "부처님오신날 대체")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 6, 3)), "지방선거일")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 7, 17)), "제헌절")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 8, 17)), "광복절 대체")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 9, 24)))
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 9, 25)))
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 10, 5)), "개천절 대체")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 10, 9)))
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 12, 25)))
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2026, 12, 31)), "연말 휴장")

    def test_kr_2027_major_holidays(self):
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2027, 1, 1)))
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2027, 2, 9)), "설날 대체")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2027, 3, 1)))
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2027, 5, 3)), "노동절 대체")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2027, 7, 19)), "제헌절 대체")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2027, 9, 15)))
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2027, 10, 11)), "한글날 대체")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2027, 12, 27)), "성탄절 대체")
        self.assertTrue(market_calendar.is_market_holiday("KR", date(2027, 12, 31)))

    def test_us_2026_and_2027_holidays(self):
        for day in (date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
                    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
                    date(2026, 11, 26), date(2026, 12, 25)):
            self.assertTrue(market_calendar.is_market_holiday("US", day), day)
        for day in (date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 3, 26),
                    date(2027, 5, 31), date(2027, 6, 18), date(2027, 7, 5), date(2027, 9, 6),
                    date(2027, 11, 25), date(2027, 12, 24)):
            self.assertTrue(market_calendar.is_market_holiday("US", day), day)

    def test_ordinary_weekdays_are_not_holidays(self):
        for day in (date(2026, 12, 14), date(2026, 12, 24), date(2027, 1, 4), date(2027, 6, 1)):
            self.assertFalse(market_calendar.is_market_holiday("KR", day), day)
            self.assertFalse(market_calendar.is_market_holiday("US", day), day)

    def test_unknown_market_or_year_falls_back_to_weekday(self):
        self.assertTrue(market_calendar.is_trading_day("", date(2026, 12, 14)))
        self.assertFalse(market_calendar.is_trading_day("", date(2026, 12, 13)))
        market_calendar._WARNED_YEARS.clear()
        with self.assertLogs("market_calendar", level="WARNING") as logs:
            self.assertFalse(market_calendar.is_market_holiday("KR", date(2031, 1, 1)))
        self.assertTrue(any("2031" in line for line in logs.output))
        market_calendar._WARNED_YEARS.clear()

    def test_holiday_names_are_readable(self):
        self.assertEqual(market_calendar.holiday_name("KR", date(2026, 12, 25)), "성탄절")
        self.assertEqual(market_calendar.holiday_name("US", date(2026, 12, 25)), "Christmas Day")
        self.assertIsNone(market_calendar.holiday_name("KR", date(2026, 12, 24)))


class AutoTradingDayHolidayTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
                                          "PAPER_STATUS_PREWARM": "0",
                                          "PAPER_TOKEN_SECRET": "calendar-test"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_trading._AUTO_FAILURES.clear()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()

    def tearDown(self):
        paper_trading.clear_caches()
        paper_trading._AUTO_FAILURES.clear()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()

    def test_kr_holiday_on_a_weekday_is_blocked(self):
        self.assertFalse(paper_trading.is_auto_trading_day("KR", kst(2026, 12, 25, 15, 40)))
        self.assertFalse(paper_trading.is_auto_trading_day("KR", kst(2026, 12, 31, 15, 40)))
        self.assertTrue(paper_trading.is_auto_trading_day("KR", kst(2026, 12, 24, 15, 40)))

    def test_us_holiday_is_blocked_in_eastern_time(self):
        # 2026-11-26(목) 추수감사절 — KST 11/27 06:20은 ET 11/26 16:20(휴장일 마감)
        self.assertFalse(paper_trading.is_auto_trading_day("US", kst(2026, 11, 27, 6, 20)))
        self.assertTrue(paper_trading.is_auto_trading_day("US", kst(2026, 11, 28, 6, 20)))

    def test_us_thanksgiving_friday_still_runs(self):
        # ET 11/27(금)은 조기 폐장일 뿐 휴장이 아니다 — KST 11/28 06:20은 정상 실행.
        self.assertTrue(paper_trading.is_auto_trading_day("US", kst(2026, 11, 28, 6, 20)))

    def test_auto_due_markets_skips_kr_holiday(self):
        paper_store.init_store()
        self.assertEqual(paper_trading.auto_due_markets(kst(2026, 12, 25, 15, 41)), [])
        self.assertIn("KR", paper_trading.auto_due_markets(kst(2026, 12, 24, 16, 0)))

    def test_manual_run_is_not_blocked_by_holiday(self):
        paper_store.init_store()
        result = paper_trading.run(
            market="KR", force=True, trigger="manual", now=kst(2026, 12, 25, 15, 41),
            ai_call=lambda prompt: {"sells": [], "buys": []},
            candidate_fn=lambda market, criteria, top_n=8: [],
            price_fn=lambda tickers: ({}, {}),
            fx_fn=lambda: {"rate": 1300.0, "source": "test"})
        self.assertTrue(result.get("ok"))
        self.assertNotIn(result.get("skipped"), ("weekend", "market_closed"))

    def test_next_auto_info_skips_christmas(self):
        paper_store.init_store()
        account = paper_store.get_account(paper_trading.account_id_of("KR"))
        info = paper_trading.next_auto_info(account, kst(2026, 12, 25, 15, 0))
        # 오늘이 성탄절(휴장) → 다음은 12/28(월) 15:40
        self.assertTrue(info["at"].startswith("2026-12-28T15:40"), info["at"])

    def test_next_auto_info_skips_kr_new_year(self):
        paper_store.init_store()
        account = paper_store.get_account(paper_trading.account_id_of("KR"))
        info = paper_trading.next_auto_info(account, kst(2026, 12, 31, 15, 0))
        # 12/31 연말 휴장 → 1/1 신정(금) → 주말 → 1/4(월) 15:40
        self.assertTrue(info["at"].startswith("2027-01-04T15:40"), info["at"])


if __name__ == "__main__":
    unittest.main()
