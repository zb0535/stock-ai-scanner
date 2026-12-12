"""계좌별 AI 자동매매 ON/OFF — 꺼진 계좌는 자동 실행에서 완전히 빠진다.

다루는 것
1. `POST /api/paper/configure`의 `auto_enabled`가 본인 계좌에 그대로 저장된다
   (지인 계정도 자기 계좌는 켜고 끌 수 있고, 남의 계좌는 관리자만).
2. `auto_due_markets`·`auto_due_accounts`가 `auto_enabled=False` 계좌를 **후보에서 뺀다**
   (시각·미실행 여부와 상관없이).
3. `_auto_tick`이 그 계좌에는 매매를 **한 번도 실행하지 않는다**(매수·매도 0건) — 켜면 다시 돈다.
4. 다시 켜면 같은 날에도 다음 주기에 자동 실행 대상이 된다.

실행: python -m pytest tests/test_paper_auto_toggle.py -q
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - httpx 미설치
    TestClient = None

HEADER = "X-Paper-User-Token"
# 한국장 마감(15:40) 이후 — 한국 자동 실행 창(15:40~17:40) 안
AFTER_KR_CLOSE = datetime(2026, 12, 1, 16, 0, tzinfo=paper_trading.KST)
# 미국장 마감(06:20) 이후 — 미국 자동 실행 창(06:20~08:20) 안
AFTER_US_CLOSE = datetime(2026, 12, 1, 6, 30, tzinfo=paper_trading.KST)


class AutoToggleCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
                                          "PAPER_STATUS_PREWARM": "0",
                                          "PAPER_TOKEN_SECRET": "auto-toggle-test"})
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

    def set_auto(self, enabled, market="KR", user_id=paper_store.DEFAULT_USER_ID):
        return paper_trading.configure(account=market, auto_enabled=enabled,
                                       user_id=user_id, db_path=self.db_path)

    def due(self, user_id, market, now=AFTER_KR_CLOSE):
        if user_id == paper_store.DEFAULT_USER_ID:
            return market in paper_trading.auto_due_markets(now=now)
        return (user_id, market) in paper_trading.auto_due_accounts(now=now)


class DueTests(AutoToggleCase):
    def test_admin_account_is_due_while_auto_is_on(self):
        self.set_auto(True)
        self.assertTrue(self.due(paper_store.DEFAULT_USER_ID, "KR"))

    def test_disabled_account_is_not_due(self):
        self.set_auto(False)
        self.assertFalse(self.due(paper_store.DEFAULT_USER_ID, "KR"))
        # 다른 계좌(미국)는 그대로 둔다 — 계좌별 설정이다.
        self.assertTrue(self.due(paper_store.DEFAULT_USER_ID, "US", now=AFTER_US_CLOSE))

    def test_friend_account_respects_its_own_switch(self):
        user, _ = paper_auth.authenticate("민수", "1234", self.db_path)
        self.assertTrue(self.due(user["id"], "KR"))
        self.set_auto(False, user_id=user["id"])
        self.assertFalse(self.due(user["id"], "KR"))
        self.assertTrue(self.due(user["id"], "US", now=AFTER_US_CLOSE))

    def test_switch_is_stored_per_account(self):
        self.set_auto(False, "KR")
        kr = paper_store.get_account(paper_trading.account_id_of("KR"), self.db_path)
        us = paper_store.get_account(paper_trading.account_id_of("US"), self.db_path)
        self.assertFalse(kr["auto_enabled"])
        self.assertTrue(us["auto_enabled"])

    def test_turning_it_back_on_makes_the_account_due_again(self):
        self.set_auto(False)
        self.assertFalse(self.due(paper_store.DEFAULT_USER_ID, "KR"))
        self.set_auto(True)
        self.assertTrue(self.due(paper_store.DEFAULT_USER_ID, "KR"))


class TickTests(AutoToggleCase):
    def test_auto_tick_runs_nothing_for_a_disabled_account(self):
        self.set_auto(False)
        self.set_auto(False, "US")
        calls = []

        def fake_run(market=None, user_id=None, **kwargs):
            calls.append((user_id, market))
            return {"ok": True, "buys": [], "sells": []}

        with patch.object(paper_trading, "run", side_effect=fake_run), \
                patch.object(paper_trading.memory_guard, "headroom", return_value=True):
            result = paper_trading._auto_tick(now=AFTER_KR_CLOSE)
        self.assertIsNone(result)
        self.assertEqual(calls, [])
        # 매수·매도·체결 기록 모두 0건
        aid = paper_trading.account_id_of("KR")
        self.assertEqual(paper_store.list_positions(self.db_path, aid), [])
        self.assertEqual(paper_store.recent_trades(10, self.db_path, aid), [])

    def test_auto_tick_runs_only_the_enabled_account(self):
        self.set_auto(False, "KR")
        self.set_auto(True, "US")
        calls = []

        def fake_run(market=None, user_id=None, **kwargs):
            calls.append((user_id, market))
            return {"ok": True, "buys": [], "sells": []}

        with patch.object(paper_trading, "run", side_effect=fake_run), \
                patch.object(paper_trading.memory_guard, "headroom", return_value=True), \
                patch.object(paper_trading, "default_candidates", return_value=[]):
            paper_trading._auto_tick(now=AFTER_US_CLOSE)
        self.assertEqual(calls, [(paper_store.DEFAULT_USER_ID, "US")])

    def test_disabled_friend_account_is_skipped_while_admin_runs(self):
        user, _ = paper_auth.authenticate("민수", "1234", self.db_path)
        self.set_auto(False, "KR", user_id=user["id"])
        self.set_auto(False, "US", user_id=user["id"])
        calls = []

        def fake_run(market=None, user_id=None, **kwargs):
            calls.append((user_id, market))
            return {"ok": True, "buys": [], "sells": []}

        with patch.object(paper_trading, "run", side_effect=fake_run), \
                patch.object(paper_trading.memory_guard, "headroom", return_value=True), \
                patch.object(paper_trading, "default_candidates", return_value=[]):
            paper_trading._auto_tick(now=AFTER_KR_CLOSE)
            paper_trading._auto_tick(now=AFTER_US_CLOSE)
        self.assertIn((paper_store.DEFAULT_USER_ID, "KR"), calls)
        self.assertIn((paper_store.DEFAULT_USER_ID, "US"), calls)
        self.assertNotIn((user["id"], "KR"), calls)
        self.assertNotIn((user["id"], "US"), calls)


@unittest.skipIf(TestClient is None, "httpx 미설치")
class ApiToggleTests(AutoToggleCase):
    def setUp(self):
        super().setUp()
        import api
        self.client = TestClient(api.app)

    def token(self, nickname, pin="1234"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token

    def toggle(self, token, body):
        return self.client.post("/api/paper/configure", headers={HEADER: token}, json=body)

    def test_friend_can_turn_their_own_ai_off_and_on(self):
        user, token = self.token("민수")
        off = self.toggle(token, {"market": "KR", "auto_enabled": False})
        self.assertEqual(off.status_code, 200, off.text)
        self.assertFalse(off.json()["account"]["auto_enabled"])
        # v2.19 — 설정 변경은 시세를 다시 부르지 않는다. 캐시가 없으면 status는 null이다.
        self.assertIsNone(off.json()["status"])
        kr = paper_store.get_account(paper_store.account_id_for(user["id"], "KR",
                                                                self.db_path), self.db_path)
        self.assertFalse(kr["auto_enabled"])
        on = self.toggle(token, {"market": "KR", "auto_enabled": True})
        self.assertTrue(on.json()["account"]["auto_enabled"])

    def test_toggle_does_not_touch_seed_or_strategy(self):
        _, token = self.token("민수")
        before = paper_store.get_account(paper_store.account_id_for(
            paper_auth.get_user_by_nickname("민수", self.db_path)["id"], "KR", self.db_path),
            self.db_path)
        self.toggle(token, {"market": "KR", "auto_enabled": False})
        after = paper_store.get_account(before["id"], self.db_path)
        self.assertEqual(after["initial_cash_krw"], before["initial_cash_krw"])
        self.assertEqual(after["cash_krw"], before["cash_krw"])
        self.assertEqual(after["strategy"], before["strategy"])

    def test_friend_cannot_toggle_another_users_account(self):
        admin = paper_auth.ensure_admin(self.db_path)
        _, token = self.token("민수")
        response = self.toggle(token, {"market": "KR", "auto_enabled": False,
                                       "user_id": admin["id"]})
        self.assertEqual(response.status_code, 403, response.text)
        admin_kr = paper_store.get_account(paper_store.account_id_for(admin["id"], "KR",
                                                                      self.db_path), self.db_path)
        self.assertTrue(admin_kr["auto_enabled"])

    def test_admin_can_toggle_a_friends_account(self):
        admin = paper_auth.ensure_admin(self.db_path)
        admin_token, _ = paper_auth.sign_token(admin, self.db_path)
        friend, _ = paper_auth.authenticate("민수", "1234", self.db_path)
        response = self.toggle(admin_token, {"market": "US", "auto_enabled": False,
                                             "user_id": friend["id"]})
        self.assertEqual(response.status_code, 200, response.text)
        us = paper_store.get_account(paper_store.account_id_for(friend["id"], "US",
                                                                self.db_path), self.db_path)
        self.assertFalse(us["auto_enabled"])

    def test_toggle_without_a_token_is_401(self):
        response = self.client.post("/api/paper/configure",
                                    json={"market": "KR", "auto_enabled": False})
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
