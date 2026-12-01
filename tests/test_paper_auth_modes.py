"""로그인 / 회원가입 분리 — `POST /api/paper/auth`의 `mode`.

왜 필요한가
-----------
`mode`가 없던 시절(2026-11 말까지)에는 처음 보는 닉네임이면 서버가 **자동으로 계좌를 만들었다**.
그래서 로그인 화면에서 닉네임을 한 글자 잘못 치면 엉뚱한 계좌가 새로 생기고, 그 계좌가 랭킹에
섞였다. 이제 웹·앱의 로그인 탭은 `mode="login"`(없으면 404), 회원가입 탭은 `mode="register"`
(있으면 409)를 보낸다. `mode`를 안 보내는 구버전 앱은 예전 동작(auto)을 그대로 쓴다.

실행: python -m pytest tests/test_paper_auth_modes.py -q
"""

import os
import sys
import tempfile
import unittest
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


class AuthModeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
                                          "PAPER_STATUS_PREWARM": "0",
                                          "PAPER_TOKEN_SECRET": "auth-mode-test"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()

    def tearDown(self):
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()


class LibraryModeTests(AuthModeCase):
    def test_login_does_not_create_a_missing_nickname(self):
        with self.assertRaises(paper_auth.AuthError) as ctx:
            paper_auth.authenticate("없는사람", "1234", self.db_path, mode="login")
        self.assertEqual(ctx.exception.code, "account_not_found")
        self.assertEqual(ctx.exception.status, 404)
        self.assertIn("회원가입", ctx.exception.message)
        self.assertIsNone(paper_auth.get_user_by_nickname("없는사람", self.db_path))
        self.assertNotIn("없는사람", [u["nickname"] for u in paper_auth.list_users(self.db_path)])

    def test_login_with_wrong_pin_is_401_and_does_not_touch_the_account(self):
        paper_auth.authenticate("민수", "1234", self.db_path, mode="register")
        with self.assertRaises(paper_auth.AuthError) as ctx:
            paper_auth.authenticate("민수", "9999", self.db_path, mode="login")
        self.assertEqual(ctx.exception.code, "pin_mismatch")
        self.assertEqual(ctx.exception.status, 401)

    def test_register_creates_the_two_accounts(self):
        user, created = paper_auth.authenticate("새친구", "1234", self.db_path, mode="register")
        self.assertTrue(created)
        accounts = paper_store.accounts_for_user(self.db_path, user["id"])
        self.assertEqual(sorted(accounts), ["KR", "US"])
        self.assertEqual({a["initial_cash_krw"] for a in accounts.values()}, {1_000_000.0})

    def test_registering_an_existing_nickname_is_409(self):
        paper_auth.authenticate("민수", "1234", self.db_path, mode="register")
        with self.assertRaises(paper_auth.AuthError) as ctx:
            paper_auth.authenticate("민수", "5678", self.db_path, mode="register")
        self.assertEqual(ctx.exception.code, "nickname_taken")
        self.assertEqual(ctx.exception.status, 409)
        # 남의 PIN을 이 경로로 덮어쓰지 않는다.
        self.assertFalse(paper_auth.verify_pin(
            "5678", paper_auth.get_user_by_nickname("민수", self.db_path)["_pin_hash"]))

    def test_register_then_login_works_with_the_same_pin(self):
        paper_auth.authenticate("민수", "1234", self.db_path, mode="register")
        user, created = paper_auth.authenticate("민수", "1234", self.db_path, mode="login")
        self.assertFalse(created)
        self.assertEqual(user["nickname"], "민수")

    def test_auto_mode_keeps_the_old_behaviour_for_old_apps(self):
        user, created = paper_auth.authenticate("옛앱", "1234", self.db_path)
        self.assertTrue(created)
        again, created_again = paper_auth.authenticate("옛앱", "1234", self.db_path)
        self.assertFalse(created_again)
        self.assertEqual(again["id"], user["id"])

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(paper_auth.AuthError) as ctx:
            paper_auth.authenticate("민수", "1234", self.db_path, mode="signup")
        self.assertEqual(ctx.exception.code, "mode_invalid")


@unittest.skipIf(TestClient is None, "httpx 미설치")
class ApiModeTests(AuthModeCase):
    def setUp(self):
        super().setUp()
        import api
        self.client = TestClient(api.app)

    def post(self, body):
        return self.client.post("/api/paper/auth", json=body)

    def test_login_mode_with_unknown_nickname_is_404(self):
        response = self.post({"nickname": "오타맨", "pin": "1234", "mode": "login"})
        self.assertEqual(response.status_code, 404, response.text)
        detail = response.json()["detail"]
        self.assertEqual(detail["code"], "account_not_found")
        self.assertIn("회원가입", detail["message"])
        self.assertIsNone(paper_auth.get_user_by_nickname("오타맨", self.db_path))

    def test_register_mode_returns_a_session_and_marks_created(self):
        response = self.post({"nickname": "새친구", "pin": "1234", "mode": "register"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["created"])
        self.assertTrue(body["token"])
        self.assertEqual(body["mode"], "register")
        # 그 토큰으로 바로 계좌를 볼 수 있다.
        status = self.client.get("/api/paper/status",
                                 headers={"X-Paper-User-Token": body["token"]})
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.json()["user"]["nickname"], "새친구")

    def test_register_mode_with_taken_nickname_is_409(self):
        self.post({"nickname": "민수", "pin": "1234", "mode": "register"})
        response = self.post({"nickname": "민수", "pin": "1234", "mode": "register"})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "nickname_taken")

    def test_login_mode_after_register_succeeds(self):
        self.post({"nickname": "민수", "pin": "1234", "mode": "register"})
        response = self.post({"nickname": "민수", "pin": "1234", "mode": "login"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["created"])
        self.assertTrue(response.json()["token"])

    def test_login_mode_with_wrong_pin_is_401(self):
        self.post({"nickname": "민수", "pin": "1234", "mode": "register"})
        response = self.post({"nickname": "민수", "pin": "0000", "mode": "login"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"]["code"], "pin_mismatch")

    def test_mode_is_optional_for_old_clients(self):
        response = self.post({"nickname": "옛앱", "pin": "1234"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["created"])
        self.assertEqual(response.json()["mode"], "auto")

    def test_bad_mode_is_400(self):
        response = self.post({"nickname": "민수", "pin": "1234", "mode": "signup"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "mode_invalid")


if __name__ == "__main__":
    unittest.main()
