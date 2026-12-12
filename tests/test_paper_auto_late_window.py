"""자동 매매 늦은 실행 차단 — 예정 시각에서 2시간(AUTO_MAX_LATE_MIN)을 넘기면 그날 몫은 건너뛴다.

2026-12-12 장애: Render 북미 서버가 04:52~13:25 KST 503으로 내려가 있는 동안 미국 06:20 몫이
돌지 못했고, 복구되자 `auto_due_markets()`가 상한 없이 "예정 시각이 지났고 오늘 안 돌았음"만
보고 13:28에 뒤늦게 실행해 GILD 손절이 장 마감 7시간 뒤 시세로 체결됐다. 이제 자동 스케줄러는
예정 시각 +2시간 안에서만 돈다.

다루는 것
1. 창 경계 — 미국 06:20~08:20, 한국 15:40~17:40 KST (08:19·08:20은 실행, 08:21·13:28은 건너뜀)
2. `PAPER_AUTO_MAX_LATE_MIN` 환경변수 오버라이드
3. `auto_due_accounts`도 같은 창을 본다(지인 계정 포함)
4. 늦게 깨어나도 **배당금 입금·월 정기 자동 시드**는 그대로 돌고, 매매만 건너뛴다
5. 수동 실행(`trigger="manual"`·`force=True`)은 창과 상관없이 돈다
6. `next_auto_info`가 창을 지난 시각에는 "곧 자동 실행"이라 하지 않고 다음 일정을 안내한다

실행: python -m pytest tests/test_paper_auto_late_window.py -q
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

# 2026-12 달력: 12일 토 · 14일 월 · 15일 화
# 미국 06:20 몫은 KST 화요일 아침(ET 월 16:20)이라 15일을 쓴다.
TUE = 15
MON = 14


def at(day, hour=0, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=KST)


class LateWindowCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
                                          "PAPER_STATUS_PREWARM": "0",
                                          "PAPER_TOKEN_SECRET": "auto-late-window-test"})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("PAPER_AUTO_MAX_LATE_MIN", None)
        self.addCleanup(os.environ.pop, "PAPER_AUTO_MAX_LATE_MIN", None)
        paper_trading.clear_caches()
        paper_trading._AUTO_FAILURES.clear()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        paper_store.init_store()

    def tearDown(self):
        paper_trading.clear_caches()
        paper_trading._AUTO_FAILURES.clear()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()


class UsWindowTests(LateWindowCase):
    def test_us_runs_until_0820_and_skips_from_0821(self):
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 6, 20)), ["US"])
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 8, 19)), ["US"])
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 8, 20)), ["US"])
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 8, 21)), [])

    def test_the_incident_time_is_blocked(self):
        """2026-12-12 13:28처럼 7시간 늦게 깨어난 서버는 미국 몫을 건너뛴다."""
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 13, 28)), [])

    def test_before_the_slot_nothing_runs(self):
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 6, 19)), [])

    def test_late_morning_us_skip_does_not_block_the_kr_afternoon(self):
        """미국 몫을 놓친 날에도 한국 몫은 제 시각 창에서 정상 실행된다."""
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 13, 28)), [])
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 15, 40)), ["KR"])
        # 미국은 오늘 안 돌았지만 이미 창을 지나 다음 주기(내일 06:20)까지 기다린다.
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 17, 39)), ["KR"])


class KrWindowTests(LateWindowCase):
    def test_kr_runs_until_1740_and_skips_from_1741(self):
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 15, 40)), ["KR"])
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 17, 39)), ["KR"])
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 17, 40)), ["KR"])
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 17, 41)), [])

    def test_evening_server_wakeup_does_not_run_the_market(self):
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 19, 30)), [])


class EnvOverrideTests(LateWindowCase):
    def test_env_shortens_the_window(self):
        with patch.dict(os.environ, {"PAPER_AUTO_MAX_LATE_MIN": "60"}):
            self.assertEqual(paper_trading.auto_max_late_min(), 60)
            self.assertEqual(paper_trading.auto_due_markets(at(TUE, 7, 21)), [])
            self.assertEqual(paper_trading.auto_due_markets(at(TUE, 7, 20)), ["US"])

    def test_zero_means_only_the_exact_minute(self):
        with patch.dict(os.environ, {"PAPER_AUTO_MAX_LATE_MIN": "0"}):
            self.assertEqual(paper_trading.auto_due_markets(at(TUE, 6, 20)), ["US"])
            self.assertEqual(paper_trading.auto_due_markets(at(TUE, 6, 21)), [])

    def test_bad_value_falls_back_to_default(self):
        with patch.dict(os.environ, {"PAPER_AUTO_MAX_LATE_MIN": "abc"}):
            self.assertEqual(paper_trading.auto_max_late_min(), paper_trading.AUTO_MAX_LATE_MIN)
            self.assertEqual(paper_trading.auto_max_late_min(), 120)

    def test_status_reports_the_limit(self):
        body = paper_trading.auto_status()
        self.assertEqual(body["max_late_min"], 120)


class DueAccountsWindowTests(LateWindowCase):
    def test_friend_accounts_use_the_same_window(self):
        user, _ = paper_auth.authenticate("민수", "1234", self.db_path)
        self.assertEqual(paper_trading.auto_due_accounts(at(TUE, 8, 19)), [(user["id"], "US")])
        self.assertEqual(paper_trading.auto_due_accounts(at(TUE, 8, 21)), [])
        self.assertEqual(paper_trading.auto_due_accounts(at(TUE, 13, 28)), [])
        self.assertEqual(paper_trading.auto_due_accounts(at(TUE, 17, 39)), [(user["id"], "KR")])
        self.assertEqual(paper_trading.auto_due_accounts(at(TUE, 17, 41)), [])


class AutoTickLateTests(LateWindowCase):
    def test_late_wakeup_still_pays_dividends_and_grants_but_does_not_trade(self):
        calls = []

        def fake_run(market=None, user_id=None, **kwargs):
            calls.append((user_id, market))
            return {"ok": True, "buys": [], "sells": []}

        dividends, grants = [], []
        with patch.object(paper_trading, "run", side_effect=fake_run), \
                patch.object(paper_trading.paper_dividends, "process_all",
                             side_effect=lambda now=None: dividends.append(now) or {"paid": []}), \
                patch.object(paper_trading.paper_store, "run_auto_grants",
                             side_effect=lambda now=None: grants.append(now) or []):
            result = paper_trading._auto_tick(now=at(TUE, 13, 28))
        self.assertIsNone(result)
        self.assertEqual(calls, [])
        self.assertEqual(len(dividends), 1)
        self.assertEqual(len(grants), 1)

    def test_inside_the_window_the_trade_still_runs(self):
        calls = []

        def fake_run(market=None, user_id=None, **kwargs):
            calls.append((user_id, market))
            return {"ok": True, "buys": [], "sells": []}

        with patch.object(paper_trading, "run", side_effect=fake_run), \
                patch.object(paper_trading.memory_guard, "headroom", return_value=True), \
                patch.object(paper_trading, "default_candidates", return_value=[]):
            paper_trading._auto_tick(now=at(TUE, 7, 10))
        self.assertEqual(calls, [(paper_store.DEFAULT_USER_ID, "US")])


class ManualRunLateTests(LateWindowCase):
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

    def test_manual_run_is_not_limited_by_the_window(self):
        result = paper_trading.run(
            market="KR", force=True, trigger="manual", now=at(TUE, 13, 28),
            ai_call=lambda prompt: {"sells": [], "buys": []},
            candidate_fn=self.candidates({"KR": []}), price_fn=self.prices({}), fx_fn=self.fx())
        self.assertTrue(result.get("ok"))
        self.assertNotIn(result.get("skipped"), ("late", "market_closed", "auto_window"))
        account = paper_store.get_account(paper_trading.account_id_of("KR"))
        self.assertEqual(account.get("last_run_kr_date"), paper_store.kst_today_str())


class NextAutoInfoLateTests(LateWindowCase):
    def test_us_past_the_window_shows_the_next_day(self):
        info = paper_trading.next_auto_info(paper_store.get_account(paper_trading.account_id_of("US")),
                                            at(TUE, 13, 28))
        self.assertNotIn("곧 자동 실행", info["label"])
        self.assertTrue(info["at"].startswith("2026-12-16T06:20"), info["at"])

    def test_kr_past_the_window_shows_the_next_day(self):
        info = paper_trading.next_auto_info(paper_store.get_account(paper_trading.account_id_of("KR")),
                                            at(TUE, 17, 41))
        self.assertNotIn("곧 자동 실행", info["label"])
        self.assertTrue(info["at"].startswith("2026-12-16T15:40"), info["at"])

    def test_inside_the_window_still_says_soon(self):
        info = paper_trading.next_auto_info(paper_store.get_account(paper_trading.account_id_of("US")),
                                            at(TUE, 8, 0))
        self.assertIn("곧 자동 실행", info["label"])


if __name__ == "__main__":
    unittest.main()
