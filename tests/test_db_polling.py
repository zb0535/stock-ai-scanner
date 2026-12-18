"""🪫 백그라운드 스케줄러의 DB 폴링 최소화(v2.37) — 무료 PostgreSQL이 잠들 수 있게.

배경: 30초·5분·3분마다 도는 백그라운드 루프가 매번 DB를 깨워 Neon 100 CU-hrs를 18일 만에
다 썼다. 이제 루프는 메모리에 있는 것만 보고, **정말 필요할 때만** DB를 읽는다.

다루는 것
1. 경매 tick — 아무 일도 없는 주기는 `auction_store.settings`·`open_rounds`를 한 번도 부르지 않는다.
2. 경매 tick — 기동 직후 첫 tick만 DB를 한 번 읽어 메모리 사본을 채운다(재시작 복구).
3. 경매 tick — 마감 시각이 지난 라운드는 메모리 사본만 보고 정산한다(열린 라운드 재조회 없음).
4. 경매 캐시 무효화 — 관리자 설정 저장·수동 오픈·수동 마감·전체 초기화가 사본을 맞춘다.
5. 모의투자 — 자동 실행 창(15:40~17:40 · 06:20~08:20 KST) 밖이면 계좌·유저 표를 읽지 않는다.
6. 모의투자 — 수동 계좌 자산 스냅샷은 오늘 몫을 이미 남긴 시장의 계좌를 다시 읽지 않는다.
7. 모의투자 — 월 정기 자동 시드 점검은 1시간에 한 번(5분마다 전 계좌 SELECT → 하루 24회).
8. 상태 스냅샷 예열 — 이 프로세스에 최근 앱 요청이 없으면 건너뛴다(하트비트가 오면 다시 돈다).

실행: python -m pytest tests/test_db_polling.py -q
"""

import os
import random
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auction  # noqa: E402
import auction_store  # noqa: E402
import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402
import presence  # noqa: E402

KST = auction.KST
# 2026-12-01(화) — 국장·미장 모두 거래일.
TUE = 1
UNIVERSE = [
    {"symbol": "005930.KS", "name": "삼성전자", "market": "KR"},
    {"symbol": "000660.KS", "name": "SK하이닉스", "market": "KR"},
    {"symbol": "035420.KS", "name": "NAVER", "market": "KR"},
    {"symbol": "035720.KS", "name": "카카오", "market": "KR"},
]


def kst(hour=10, minute=0, day=TUE):
    return datetime(2026, 12, day, hour, minute, tzinfo=KST)


def counter_patch(module, name, counter):
    """`module.name` 호출 횟수를 센다(원래 함수는 그대로 실행한다)."""
    original = getattr(module, name)
    key = f"{module.__name__}.{name}"

    def wrapper(*args, **kwargs):
        counter[key] = counter.get(key, 0) + 1
        return original(*args, **kwargs)

    return patch.object(module, name, wrapper), key


class PollingCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "polling.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0", "AUCTION_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0", "PAPER_TOKEN_SECRET": "polling-test",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        auction.clear_caches()
        auction_store._READY.clear()
        paper_trading.clear_caches()
        paper_auth._SECRET_CACHE.clear()
        paper_auth.reset_attempts()
        with presence._TOUCH_LOCK:
            presence._TOUCHED.clear()
        # 종목 목록·실제가는 네트워크 없이 고정한다.
        universe = patch.object(auction, "_universe", lambda: list(UNIVERSE))
        universe.start()
        self.addCleanup(universe.stop)
        price = patch.object(auction, "real_price", lambda ticker: (75_000.0, "naver_realtime"))
        price.start()
        self.addCleanup(price.stop)

    def tearDown(self):
        auction.clear_caches()
        paper_trading.clear_caches()
        with presence._TOUCH_LOCK:
            presence._TOUCHED.clear()


# ---------------------------------------------------------------------------
# 1~4. 경매 스케줄러 — 메모리 사본
# ---------------------------------------------------------------------------


class AuctionTickCacheTests(PollingCase):
    def counts(self):
        counter: dict = {}
        patches = [counter_patch(auction_store, "open_rounds", counter),
                   counter_patch(auction_store, "settings", counter),
                   counter_patch(auction_store, "rounds_on", counter)]
        for patcher, _key in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        return counter

    def test_idle_tick_does_not_touch_the_database(self):
        first = auction.tick(now=kst(9, 30), db_path=self.db_path)
        self.assertEqual(len(first["opened"]), 3)
        self.assertFalse(first["cache_hit"])          # 기동 직후 첫 tick은 DB를 읽는다
        counter = self.counts()
        after_open = dict(counter)

        idle = auction.tick(now=kst(9, 31), db_path=self.db_path)

        self.assertTrue(idle["cache_hit"])
        self.assertEqual(idle["opened"], [])
        self.assertEqual(idle["closed"], [])
        self.assertEqual(counter, after_open, "아무 일도 없는 tick이 DB를 다시 읽었다")

    def test_first_tick_loads_state_once(self):
        counter = self.counts()
        result = auction.tick(now=kst(8, 0), db_path=self.db_path)   # 오픈 전 — 열 것도 닫을 것도 없다
        self.assertEqual(result["opened"], [])
        self.assertEqual(counter["auction_store.open_rounds"], 1)
        self.assertEqual(counter["auction_store.settings"], 1)       # 사본을 채우는 한 번뿐
        self.assertTrue(auction.schedule_cache_status(self.db_path)["ready"])

        counter.clear()
        auction.tick(now=kst(8, 1), db_path=self.db_path)
        self.assertEqual(counter, {}, "두 번째 tick이 DB를 다시 읽었다")

    def test_expired_rounds_are_closed_from_memory(self):
        auction.tick(now=kst(9, 30), db_path=self.db_path)           # 3개 오픈(마감 18:00)
        counter = self.counts()

        result = auction.tick(now=kst(18, 1), db_path=self.db_path)  # 마감 시각이 지났다

        self.assertEqual(len(result["closed"]), 3)
        self.assertEqual(counter.get("auction_store.open_rounds", 0), 0,
                         "마감 점검에 열린 라운드를 다시 조회했다")
        self.assertEqual(auction.schedule_cache_status(self.db_path)["open_rounds"], [])

    def test_open_happens_only_once_per_day_inside_the_window(self):
        self.assertEqual(len(auction.tick(now=kst(9, 30), db_path=self.db_path)["opened"]), 3)
        counter = self.counts()
        for minute in (31, 32, 40, 59):
            self.assertEqual(auction.tick(now=kst(9, minute), db_path=self.db_path)["opened"], [])
        self.assertEqual(auction.tick(now=kst(17, 59), db_path=self.db_path)["opened"], [])
        self.assertEqual(counter, {}, "오픈 뒤의 tick이 DB를 다시 읽었다")

    def test_save_schedule_invalidates_the_copy(self):
        auction.tick(now=kst(9, 30), db_path=self.db_path)
        counter = self.counts()

        auction.save_schedule(open_time="08:00", close_time="20:00", db_path=self.db_path,
                              now=kst(23, 0))
        self.assertGreaterEqual(counter.get("auction_store.settings", 0), 1,
                                "설정 저장은 자기 일로 DB를 봐야 한다")
        self.assertFalse(auction.schedule_cache_status(self.db_path)["ready"])

        counter.clear()
        result = auction.tick(now=kst(23, 1), db_path=self.db_path)   # 새 시간(08:00~20:00) 밖
        self.assertEqual(result["opened"], [])
        self.assertFalse(result["cache_hit"], "무효화 뒤 첫 tick은 DB에서 다시 읽어야 한다")
        self.assertEqual(counter.get("auction_store.settings"), 1)
        # 새 오픈 시각이 반영된 사본 — 다음 tick은 다시 읽지 않는다.
        counter.clear()
        auction.tick(now=kst(23, 2), db_path=self.db_path)
        self.assertEqual(counter, {})

    def test_admin_open_is_remembered_without_a_reload(self):
        auction.tick(now=kst(8, 0), db_path=self.db_path)      # 사본을 채운다(열 것 없음)
        opened = auction.admin_open(self.db_path, now=kst(8, 5), rng=random.Random(11))
        self.assertEqual(len(opened["rounds"]), 3)
        self.assertEqual(sorted(auction.schedule_cache_status(self.db_path)["open_rounds"]),
                         sorted(row["id"] for row in opened["rounds"]))

        counter = self.counts()
        auction.tick(now=kst(8, 6), db_path=self.db_path)
        self.assertEqual(counter, {}, "관리자 오픈 뒤 tick이 DB를 다시 읽었다")

        # 관리자 마감도 사본에서 바로 뺀다 — 다음 tick이 다시 읽지 않는다.
        auction.admin_close(self.db_path, now=kst(8, 7), all_rounds=True)
        self.assertEqual(auction.schedule_cache_status(self.db_path)["open_rounds"], [])
        counter.clear()
        auction.tick(now=kst(8, 8), db_path=self.db_path)
        self.assertEqual(counter, {})

    def test_close_round_forgets_the_round(self):
        auction.tick(now=kst(9, 30), db_path=self.db_path)
        rows = auction_store.open_rounds(self.db_path)
        auction.close_round(rows[0]["id"], reason="admin", db_path=self.db_path, now=kst(10, 0))
        remaining = auction.schedule_cache_status(self.db_path)["open_rounds"]
        self.assertEqual(len(remaining), 2)
        self.assertNotIn(rows[0]["id"], remaining)

    def test_reset_clears_the_copy(self):
        auction.tick(now=kst(9, 30), db_path=self.db_path)
        self.assertTrue(auction.schedule_cache_status(self.db_path)["ready"])
        auction.reset_game(self.db_path)
        self.assertFalse(auction.schedule_cache_status(self.db_path)["ready"])

    def test_restart_recovers_missed_close_then_opens(self):
        # 서버가 꺼진 사이(전날 마감) 라운드 — 새 프로세스의 첫 tick(사본 없음)이 DB로 복구하고
        # 오늘 몫을 새로 연다.
        round_row = auction.open_round(db_path=self.db_path, now=kst(10, 0, day=1),
                                       rng=random.Random(3))
        auction.clear_caches()
        result = auction.tick(now=kst(9, 30, day=2), db_path=self.db_path)
        self.assertEqual([item["round"]["id"] for item in result["closed"]], [round_row["id"]])
        self.assertEqual(len(result["opened"]), 3)
        self.assertEqual({row["trade_date"] for row in result["opened"]}, {"2026-12-02"})


# ---------------------------------------------------------------------------
# 5~7. 모의투자 — 시간창·주기 게이팅
# ---------------------------------------------------------------------------


class PaperPollingTests(PollingCase):
    def test_window_gate_is_pure_time(self):
        self.assertEqual(paper_trading.auto_window_markets(kst(12, 0)), [])
        self.assertEqual(paper_trading.auto_window_markets(kst(6, 30)), ["US"])
        self.assertEqual(paper_trading.auto_window_markets(kst(16, 0)), ["KR"])
        # 허용 지연(기본 120분)을 넘기면 그날 몫은 끝난 것으로 본다.
        self.assertEqual(paper_trading.auto_window_markets(kst(18, 0)), [])

    def test_auto_due_markets_outside_window_reads_no_accounts(self):
        counter: dict = {}
        patcher, key = counter_patch(paper_store, "get_account", counter)
        with patcher:
            self.assertEqual(paper_trading.auto_due_markets(now=kst(12, 0)), [])
        self.assertEqual(counter.get(key, 0), 0, "창 밖인데 계좌 표를 읽었다")

    def test_auto_due_accounts_outside_window_reads_no_tables(self):
        counter: dict = {}
        users, user_key = counter_patch(paper_auth, "list_users", counter)
        accounts, acc_key = counter_patch(paper_store, "ensure_accounts", counter)
        with users, accounts:
            self.assertEqual(paper_trading.auto_due_accounts(now=kst(12, 0)), [])
            self.assertEqual(paper_trading.auto_due_accounts(now=kst(19, 0), include_admin=True), [])
        self.assertEqual(counter.get(user_key, 0), 0, "창 밖인데 유저 표를 읽었다")
        self.assertEqual(counter.get(acc_key, 0), 0, "창 밖인데 계좌 표를 읽었다")

    def test_auto_due_accounts_inside_window_still_works(self):
        user, _ = paper_auth.authenticate("민수", "1234", self.db_path)
        paper_trading.configure(account="KR", auto_enabled=True, user_id=user["id"],
                                db_path=self.db_path)
        due = paper_trading.auto_due_accounts(now=kst(16, 0))
        self.assertIn((user["id"], "KR"), due)
        self.assertNotIn("US", {market for _uid, market in due})   # 그 시각 미국은 창 밖

    def test_manual_snapshot_skips_accounts_when_today_is_done(self):
        today = kst(16, 0).date().isoformat()
        for market in paper_trading.snapshot_markets(kst(16, 0)):
            paper_trading._SNAPSHOT_DONE[market] = today
        counter: dict = {}
        patcher, key = counter_patch(paper_store, "accounts_bulk", counter)
        with patcher:
            self.assertEqual(paper_trading.snapshot_manual_accounts(now=kst(16, 0),
                                                                    db_path=self.db_path), [])
        self.assertEqual(counter.get(key, 0), 0, "오늘 몫을 남긴 시장의 계좌를 다시 읽었다")

    def test_manual_snapshot_still_runs_before_it_is_done(self):
        counter: dict = {}
        patcher, key = counter_patch(paper_store, "accounts_bulk", counter)
        with patcher:
            paper_trading.snapshot_manual_accounts(now=kst(16, 0), db_path=self.db_path)
        self.assertEqual(counter.get(key, 0), 1)

    def test_monthly_grant_check_runs_once_an_hour(self):
        counter: dict = {}
        patcher, key = counter_patch(paper_store, "run_auto_grants", counter)
        with patcher, patch.object(paper_trading, "run", side_effect=lambda **kw: {"ok": True}), \
                patch.object(paper_trading.memory_guard, "headroom", return_value=True), \
                patch.object(paper_trading, "default_candidates", return_value=[]):
            paper_trading._auto_tick(now=kst(16, 0))
            paper_trading._auto_tick(now=kst(16, 5))
            paper_trading._auto_tick(now=kst(16, 10))
        self.assertEqual(counter.get(key, 0), 1, "5분마다 월 시드 계좌 표를 훑었다")

        with patcher:
            paper_trading._GRANT_CHECK["ts"] = 0.0      # 한 시간이 지난 셈
            self.assertTrue(paper_trading._grant_check_due())
        self.assertEqual(counter.get(key, 0), 1)

    def test_grant_check_first_call_always_runs(self):
        with paper_trading._GRANT_LOCK:
            paper_trading._GRANT_CHECK["ts"] = 0.0
        self.assertTrue(paper_trading._grant_check_due())
        self.assertFalse(paper_trading._grant_check_due())
        self.assertTrue(paper_trading._grant_check_due(stamp=time.time() + 3601))


# ---------------------------------------------------------------------------
# 8. 상태 스냅샷 예열 — 최근 앱 요청이 있을 때만
# ---------------------------------------------------------------------------


class StatusWarmGateTests(PollingCase):
    def test_idle_process_skips_warming(self):
        self.assertIsNone(presence.last_activity())
        self.assertFalse(paper_trading._warm_recent_activity())

    def test_recent_heartbeat_resumes_warming(self):
        presence.touch(paper_store.DEFAULT_USER_ID, force=True, at=time.time())
        self.assertTrue(paper_trading._warm_recent_activity())

    def test_old_activity_is_idle_again(self):
        presence.touch(paper_store.DEFAULT_USER_ID, force=True, at=time.time() - 3600)
        self.assertFalse(paper_trading._warm_recent_activity())

    def test_switch_off_keeps_old_behaviour(self):
        with patch.object(paper_trading, "STATUS_WARM_IDLE_SEC", 0):
            self.assertTrue(paper_trading._warm_recent_activity())

    def test_warm_loop_does_not_build_when_idle(self):
        calls = []
        with patch.object(paper_trading, "_warm_once", side_effect=lambda *a, **k: calls.append(1)), \
                patch.object(paper_trading, "STATUS_WARM_DELAY", 0.0), \
                patch.object(paper_trading, "STATUS_WARM_INTERVAL", 3600.0), \
                patch.dict(os.environ, {"PAPER_STATUS_PREWARM": "1", "PAPER_STATUS_CACHE": "1"}):
            self.assertTrue(paper_trading.start_status_warm(delay=0, interval=3600))
            time.sleep(0.3)
        self.assertEqual(calls, [], "앱 요청이 없는데 상태 스냅샷을 만들었다")


if __name__ == "__main__":
    unittest.main()
