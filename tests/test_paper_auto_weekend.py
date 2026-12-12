"""주말 자동매매 차단 — 자동 스케줄러만 토·일을 건너뛰고 수동 실행은 그대로 돈다.

다루는 것
1. `is_auto_trading_day`의 요일 판정
   - 한국(KR): KST 월~금 True, 토·일 False
   - 미국(US): **미국 동부시간** 월~금 True → KST 토요일 06:20(미국 금요일 장 마감)은 True,
     KST 일요일 06:20(ET 토요일)·KST 월요일 06:20(ET 일요일)은 False, KST 화요일 06:20은 True
2. `auto_due_markets`·`auto_due_accounts`가 주말에는 아무 계좌도 돌려주지 않는다
   (평일에는 예전처럼 시각·설정만 본다 — 관리자·지인 계정 모두). 요일은 `now`가 아니라
   **그날의 자동 실행 시각**(한국 15:40·미국 06:20)으로 판정하므로, KST 월요일 오후처럼
   미국 장이 닫힌 시각에 밀린 미국 몫이 뒤늦게 돌아가는 일이 없다.
3. 수동 실행(`POST /api/paper/run` → `run(force=...)`)은 주말에도 매매를 건너뛰지 않는다
4. `next_auto_info` 안내도 다음 거래일을 가리킨다(주말 "곧 자동 실행"으로 잘못 안내하지 않는다)

실행: python -m pytest tests/test_paper_auto_weekend.py -q
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

KST = timezone(timedelta(hours=9))

# 2026-12 달력: 4일 금 · 5일 토 · 6일 일 · 7일 월 · 8일 화
FRI, SAT, SUN, MON, TUE = 4, 5, 6, 7, 8


def at(day, hour=0, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=KST)


class WeekendCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
                                          "PAPER_STATUS_PREWARM": "0",
                                          "PAPER_TOKEN_SECRET": "auto-weekend-test"})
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

    def prices(self, mapping):
        def _fn(tickers):
            found = {sym: mapping[sym] for sym in tickers if sym in mapping}
            return found, {sym: "test" for sym in found}
        return _fn

    def candidates(self, rows_by_market):
        def _fn(market, criteria, top_n=paper_trading.CANDIDATES_PER_MARKET):
            return list(rows_by_market.get(market) or [])
        return _fn

    def fx(self):
        return lambda: {"rate": 1300.0, "source": "test"}


class TradingDayTests(WeekendCase):
    def test_kr_uses_kst_weekdays(self):
        self.assertTrue(paper_trading.is_auto_trading_day("KR", at(FRI, 15, 40)))
        self.assertFalse(paper_trading.is_auto_trading_day("KR", at(SAT, 15, 40)))
        self.assertFalse(paper_trading.is_auto_trading_day("KR", at(SUN, 15, 40)))
        self.assertTrue(paper_trading.is_auto_trading_day("KR", at(MON, 15, 40)))

    def test_us_kst_saturday_morning_is_fridays_us_close(self):
        """KST 토 06:20 = ET 금 16:20(서머타임 없을 때) — 미국 금요일 장 마감이라 실행한다."""
        self.assertTrue(paper_trading.is_auto_trading_day("US", at(SAT, 6, 20)))

    def test_us_kst_sunday_and_monday_morning_are_weekend_in_et(self):
        self.assertFalse(paper_trading.is_auto_trading_day("US", at(SUN, 6, 20)))  # ET 토
        self.assertFalse(paper_trading.is_auto_trading_day("US", at(MON, 6, 20)))  # ET 일

    def test_us_tuesday_morning_runs(self):
        """KST 화 06:20 = ET 월 16:20 — 미국 월요일 장 마감이다."""
        self.assertTrue(paper_trading.is_auto_trading_day("US", at(TUE, 6, 20)))

    def test_kr_friday_close_runs_but_saturday_does_not(self):
        self.assertTrue(paper_trading.is_auto_trading_day("KR", at(FRI, 15, 41)))
        self.assertFalse(paper_trading.is_auto_trading_day("KR", at(SAT, 15, 41)))

    def test_naive_datetime_is_read_as_kst(self):
        self.assertFalse(paper_trading.is_auto_trading_day("KR", datetime(2026, 12, SAT, 15, 40)))
        self.assertTrue(paper_trading.is_auto_trading_day("KR", datetime(2026, 12, FRI, 15, 40)))

    def test_unknown_market_is_not_blocked(self):
        self.assertTrue(paper_trading.is_auto_trading_day("", at(SAT, 15, 40)))


class DueMarketsWeekendTests(WeekendCase):
    def setUp(self):
        super().setUp()
        paper_store.init_store()

    def test_saturday_only_the_us_account_is_due(self):
        """토요일은 미국 계좌의 날이다(KST 토 06:20 = ET 금 16:20, 미국 금요일 장 마감)."""
        self.assertEqual(paper_trading.auto_due_markets(at(SAT, 6, 21)), ["US"])
        self.assertEqual(paper_trading.auto_due_markets(at(SAT, 7, 30)), ["US"])
        self.assertEqual(paper_trading.auto_due_markets(at(SAT, 8, 20)), ["US"])
        # 허용 지연(2시간)을 넘기면 미국 몫도 그날은 건너뛴다.
        self.assertEqual(paper_trading.auto_due_markets(at(SAT, 16, 0)), [])
        self.assertEqual(paper_trading.auto_due_markets(at(SAT, 23, 0)), [])

    def test_saturday_never_runs_the_kr_account(self):
        self.assertNotIn("KR", paper_trading.auto_due_markets(at(SAT, 15, 41)))
        self.assertNotIn("KR", paper_trading.auto_due_markets(at(SAT, 23, 0)))

    def test_sunday_has_no_auto_run_at_all(self):
        for hour in (6, 15, 16, 23):
            market_due = paper_trading.auto_due_markets(at(SUN, hour, 0))
            self.assertEqual(market_due, [], f"{hour}시")

    def test_saturday_morning_still_runs_the_us_account(self):
        """"미국 금요일 장 마감" 몫은 KST 토요일 아침에 그대로 돈다."""
        due = paper_trading.auto_due_markets(at(SAT, 6, 21))
        self.assertEqual(due, ["US"])

    def test_sunday_morning_skips_both(self):
        self.assertEqual(paper_trading.auto_due_markets(at(SUN, 6, 21)), [])
        self.assertEqual(paper_trading.auto_due_markets(at(SUN, 16, 0)), [])

    def test_monday_morning_skips_us_but_runs_kr_after_close(self):
        self.assertEqual(paper_trading.auto_due_markets(at(MON, 6, 21)), [])
        self.assertEqual(paper_trading.auto_due_markets(at(MON, 16, 0)), ["KR"])

    def test_us_stays_out_all_monday_kst(self):
        """KST 월요일의 06:20 몫은 ET 일요일이라 그날은 미국 계좌가 아예 안 돈다.

        (KST 월요일 오후는 ET 월요일 새벽·장 닫힘이다 — 밀린 금요일 몫을 그때 사지 않는다.)
        """
        self.assertNotIn("US", paper_trading.auto_due_markets(at(MON, 13, 0)))  # ET 일 23:00
        self.assertNotIn("US", paper_trading.auto_due_markets(at(MON, 16, 0)))  # ET 월 03:00
        self.assertNotIn("US", paper_trading.auto_due_markets(at(MON, 23, 0)))  # ET 월 10:00

    def test_missed_morning_can_catch_up_only_inside_the_window(self):
        """서버가 06:20을 놓쳐도 2시간 안에 깨어나면 그날 몫을 따라잡는다(08:21부터는 건너뛴다)."""
        self.assertEqual(paper_trading.auto_due_markets(at(SAT, 7, 0)), ["US"])
        self.assertEqual(paper_trading.auto_due_markets(at(SAT, 8, 21)), [])
        self.assertEqual(paper_trading.auto_due_markets(at(SAT, 13, 28)), [])

    def test_weekday_schedule_is_unchanged(self):
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 6, 21)), ["US"])
        # 16:00은 한국 창(15:40~17:40) 안이고 미국 창은 이미 지났다.
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 16, 0)), ["KR"])


class DueAccountsWeekendTests(WeekendCase):
    def setUp(self):
        super().setUp()
        paper_store.init_store()

    def test_saturday_skips_the_kr_account_of_every_user(self):
        user, _ = paper_auth.authenticate("민수", "1234", self.db_path)
        due = paper_trading.auto_due_accounts(at(SAT, 6, 30))
        self.assertEqual(due, [(user["id"], "US")])
        self.assertNotIn("KR", [market for _, market in due])
        self.assertEqual(paper_trading.auto_due_accounts(at(SAT, 16, 0)), [])  # 미국 창도 지났다
        self.assertEqual(paper_trading.auto_due_accounts(at(SUN, 16, 0)), [])
        self.assertEqual(paper_trading.auto_due_accounts(at(SUN, 16, 0), include_admin=True), [])
        self.assertNotIn(user["id"], [uid for uid, _ in
                                      paper_trading.auto_due_accounts(at(SUN, 6, 21))])

    def test_saturday_morning_only_the_us_account_is_due(self):
        user, _ = paper_auth.authenticate("민수", "1234", self.db_path)
        due = paper_trading.auto_due_accounts(at(SAT, 6, 21))
        self.assertEqual(due, [(user["id"], "US")])

    def test_weekday_returns_user_accounts_again(self):
        user, _ = paper_auth.authenticate("민수", "1234", self.db_path)
        self.assertIn((user["id"], "KR"),
                      set(paper_trading.auto_due_accounts(at(TUE, 16, 0))))
        self.assertIn((user["id"], "US"),
                      set(paper_trading.auto_due_accounts(at(TUE, 6, 30))))


class ManualRunWeekendTests(WeekendCase):
    def setUp(self):
        super().setUp()
        paper_store.init_store()

    def test_manual_kr_run_still_trades_on_saturday(self):
        result = paper_trading.run(
            market="KR", force=False, trigger="manual", now=at(SAT, 15, 41),
            ai_call=lambda prompt: {"sells": [], "buys": []},
            candidate_fn=self.candidates({"KR": []}), price_fn=self.prices({}), fx_fn=self.fx())
        self.assertTrue(result.get("ok"))
        self.assertNotIn(result.get("skipped"), ("weekend", "market_closed"))
        # 실행 기록이 남는다 = 스케줄러가 아니라 실행 자체는 막히지 않았다.
        account = paper_store.get_account(paper_trading.account_id_of("KR"))
        self.assertEqual(account.get("last_run_kr_date"), paper_store.kst_today_str())

    def test_manual_us_run_still_trades_on_sunday(self):
        result = paper_trading.run(
            market="US", force=True, trigger="manual", now=at(SUN, 12, 0),
            ai_call=lambda prompt: {"sells": [], "buys": []},
            candidate_fn=self.candidates({"US": []}), price_fn=self.prices({}), fx_fn=self.fx())
        self.assertTrue(result.get("ok"))
        self.assertNotIn(result.get("skipped"), ("weekend", "market_closed"))


class NextAutoInfoTests(WeekendCase):
    def test_kr_saturday_shows_monday_not_catch_up(self):
        paper_store.init_store()
        info = paper_trading.next_auto_info(paper_store.get_account(paper_trading.account_id_of("KR")),
                                            at(SAT, 16, 0))
        self.assertNotIn("곧 자동 실행", info["label"])
        self.assertTrue(info["at"].startswith("2026-12-07T15:40"))

    def test_us_sunday_shows_tuesday_morning(self):
        """KST 월 06:20(ET 일)은 건너뛰므로 다음 미국 실행은 KST 화 06:20이다."""
        paper_store.init_store()
        info = paper_trading.next_auto_info(paper_store.get_account(paper_trading.account_id_of("US")),
                                            at(SUN, 12, 0))
        self.assertTrue(info["at"].startswith("2026-12-08T06:20"), info["at"])

    def test_kr_weekday_catch_up_still_says_soon(self):
        paper_store.init_store()
        info = paper_trading.next_auto_info(paper_store.get_account(paper_trading.account_id_of("KR")),
                                            at(TUE, 16, 0))
        self.assertIn("곧 자동 실행", info["label"])


if __name__ == "__main__":
    unittest.main()
