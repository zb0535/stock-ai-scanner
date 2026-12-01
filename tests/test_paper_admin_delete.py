"""관리자의 모의투자 계정 삭제 · PIN 변경 테스트 (v2.15).

다루는 것
1. `DELETE /api/paper/accounts/{account_id}` — 관리자만(미인증 401 · 비관리자 403),
   없는 계좌 404, 관리자 계정(본인·다른 관리자) 400 `cannot_delete_admin`.
2. 삭제는 그 주인의 계정 **전체**를 한 번에 지운다 — 두 계좌·포지션·체결·수익률 스냅샷·
   FCM 기기 토큰·`paper_users` 행. 지운 뒤 리더보드에 다시 나타나지 않고, 토큰만 남은
   기기는 401(`paper_token_invalid`)이며, 같은 닉네임으로 다시 가입하면 **새 계좌**가 만들어진다.
3. `POST /api/paper/password` — 본인 PIN 변경(현재 PIN 필요, 틀리면 401, 새 PIN으로 로그인되고
   옛 PIN은 401), 관리자의 타 계정 PIN 재설정(비관리자 403 · 없는 대상 404).
4. Postgres 분기 — 삭제 SQL이 `?`가 아니라 `%s` 자리표시자로 나간다.

실행: python -m pytest tests/test_paper_admin_delete.py -q
"""

import os
import sys
import tempfile
import unittest
from contextlib import contextmanager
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
SEED = 1_000_000.0


@unittest.skipIf(TestClient is None, "httpx 미설치")
class AdminDeleteCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path,
            "PAPER_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0",
            "PAPER_TOKEN_SECRET": "admin-delete-test-secret",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        paper_auth._ADMIN_CACHE.clear()
        self.addCleanup(paper_trading.clear_caches)
        self.addCleanup(paper_auth.reset_attempts)
        self.addCleanup(paper_auth._ADMIN_CACHE.clear)
        import api
        self.api = api
        self.client = TestClient(api.app)

    # --- 준비 -----------------------------------------------------------------
    def admin_user(self) -> dict:
        return paper_auth.ensure_admin(self.db_path)

    def admin_token(self) -> str:
        token, _ = paper_auth.sign_token(self.admin_user(), self.db_path)
        return token

    def friend(self, nickname: str = "민수", pin: str = "1234") -> tuple[dict, str, dict]:
        """지인 계정 + 토큰 + 그 유저의 두 계좌(`{"US": 계좌, "KR": 계좌}`)."""
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        accounts = paper_store.accounts_for_user(self.db_path, user["id"])
        return user, token, accounts

    def seed_activity(self, accounts: dict, user_id: int) -> None:
        """포지션·체결·스냅샷·FCM 토큰을 하나씩 남긴다(삭제가 전부 지우는지 보려고)."""
        us = accounts["US"]["id"]
        paper_store.apply_buy(
            ticker="AAPL", market="US", name="Apple", currency="USD", shares=2.0,
            price=100.0, fx_rate=1300.0, cost_krw=260_000.0, reason="테스트 매수",
            cash_delta=-260_000.0,
            trade={"ticker": "AAPL", "market": "US", "side": "BUY", "shares": 2.0,
                   "price": 100.0, "currency": "USD", "fx_rate": 1300.0,
                   "amount_krw": 260_000.0, "reason": "테스트 매수"},
            db_path=self.db_path, account_id=us)
        paper_store.record_equity("2026-11-30", SEED - 260_000.0, SEED - 260_000.0, 0.0, 0.0,
                                  db_path=self.db_path, account_id=us)
        paper_store.register_fcm_token("device-friend", user_id=user_id, db_path=self.db_path)

    def count(self, sql: str, params: tuple = ()) -> int:
        with paper_store._connection(self.db_path) as (conn, backend):
            row = paper_store._row(conn.execute(paper_store._sql(sql, backend), params))
        return int((row or {}).get("n") or 0)

    def call(self, method: str, path: str, body=None, token: str | None = None):
        headers = {HEADER: token} if token else {}
        kwargs = {"headers": headers}
        if body is not None:
            kwargs["json"] = body
        return self.client.request(method, path, **kwargs)

    # --- 1. 권한·오류 -----------------------------------------------------------
    def test_delete_requires_admin(self):
        _, friend_token, accounts = self.friend()
        self.assertEqual(self.call("DELETE", f"/api/paper/accounts/{accounts['US']['id']}")
                         .status_code, 401)
        response = self.call("DELETE", f"/api/paper/accounts/{accounts['US']['id']}",
                             token=friend_token)
        self.assertEqual(response.status_code, 403)
        self.assertEqual((response.json().get("detail") or {}).get("code"), "admin_only")
        # 지운 것이 없어야 한다.
        self.assertEqual(len(paper_auth.list_users(self.db_path)), 2)

    def test_missing_account_is_404(self):
        response = self.call("DELETE", "/api/paper/accounts/999", token=self.admin_token())
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual((response.json().get("detail") or {}).get("code"), "account_not_found")
        response = self.call("DELETE", "/api/paper/accounts/not-a-number",
                             token=self.admin_token())
        self.assertEqual(response.status_code, 404)

    def test_admin_account_cannot_be_deleted(self):
        admin = self.admin_user()
        paper_store.ensure_accounts(self.db_path, admin["id"])
        for account_id in (paper_store.ACCOUNT_US, paper_store.ACCOUNT_KR):
            with self.subTest(account_id=account_id):
                response = self.call("DELETE", f"/api/paper/accounts/{account_id}",
                                     token=self.admin_token())
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual((response.json().get("detail") or {}).get("code"),
                                 "cannot_delete_admin")
        other_admin = paper_auth.create_user("부관리자", "5555", db_path=self.db_path,
                                             is_admin=True)
        accounts = paper_store.accounts_for_user(self.db_path, other_admin["id"])
        response = self.call("DELETE", f"/api/paper/accounts/{accounts['US']['id']}",
                             token=self.admin_token())
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(paper_store.accounts_for_user(self.db_path, other_admin["id"])), 2)

    # --- 2. 삭제의 실제 효과 ------------------------------------------------------
    def test_delete_removes_every_related_row_and_the_user(self):
        user, friend_token, accounts = self.friend()
        self.seed_activity(accounts, user["id"])
        us_id, kr_id = accounts["US"]["id"], accounts["KR"]["id"]
        self.assertGreater(self.count("SELECT COUNT(*) AS n FROM paper_positions"
                                      " WHERE account_id = ?", (us_id,)), 0)
        self.assertGreater(self.count("SELECT COUNT(*) AS n FROM paper_trades"
                                      " WHERE account_id = ?", (us_id,)), 0)
        self.assertGreater(self.count("SELECT COUNT(*) AS n FROM paper_equity_history"
                                      " WHERE account_id = ?", (us_id,)), 0)
        self.assertEqual(paper_store.count_fcm_tokens(self.db_path, user_id=user["id"]), 1)

        response = self.call("DELETE", f"/api/paper/accounts/{us_id}", token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["deleted_user_id"], user["id"])
        self.assertEqual(body["nickname"], "민수")
        self.assertEqual(sorted(body["account_ids"]), sorted([us_id, kr_id]))
        self.assertEqual(body["deleted"]["users"], 1)

        # 계좌·보유·체결·스냅샷·기기 토큰·사용자 행 전부 사라졌다.
        for table in ("paper_account", "paper_positions", "paper_trades",
                      "paper_equity_history"):
            with self.subTest(table=table):
                column = "id" if table == "paper_account" else "account_id"
                values = (us_id, kr_id) if column == "account_id" else (us_id, kr_id)
                placeholders = ", ".join("?" for _ in values)
                self.assertEqual(self.count(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE {column} IN ({placeholders})",
                    values), 0)
        self.assertIsNone(paper_auth.get_user(user["id"], self.db_path))
        self.assertEqual(paper_store.count_fcm_tokens(self.db_path, user_id=user["id"]), 0)

        # 리더보드에 다시 나타나지 않는다.
        board = self.call("GET", "/api/paper/leaderboard", token=self.admin_token()).json()
        self.assertNotIn("민수", [row["nickname"] for row in board["rows"]])

        # 토큰만 남은 기기는 401 — 삭제된 계정이 되살아나지 않는다.
        status = self.call("GET", "/api/paper/status", token=friend_token)
        self.assertEqual(status.status_code, 401, status.text)
        self.assertEqual((status.json().get("detail") or {}).get("code"),
                         "paper_token_invalid")
        self.assertEqual(self.count("SELECT COUNT(*) AS n FROM paper_account"
                                    " WHERE user_id = ?", (user["id"],)), 0)

        # 같은 닉네임으로 다시 가입하면 **새 유저**로 만들어진다(옛 유저 id를 재사용하지 않는다).
        again, _ = paper_auth.authenticate("민수", "1234", self.db_path)
        self.assertNotEqual(again["id"], user["id"])
        fresh = paper_store.accounts_for_user(self.db_path, again["id"])
        self.assertEqual(len(fresh), 2)
        for account in fresh.values():
            self.assertEqual(account["user_id"], again["id"])
            self.assertEqual(paper_store.list_positions(self.db_path, account_id=account["id"]),
                             [])
        self.assertAlmostEqual(fresh["US"]["cash_krw"], SEED, places=2)

    def test_delete_keeps_other_users(self):
        """한 지인을 지워도 다른 지인의 계좌·체결은 그대로다."""
        first, _, first_accounts = self.friend("민수")
        second, _, second_accounts = self.friend("지영", pin="4321")
        self.seed_activity(second_accounts, second["id"])
        response = self.call("DELETE", f"/api/paper/accounts/{first_accounts['US']['id']}",
                             token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        kept = paper_store.accounts_for_user(self.db_path, second["id"])
        self.assertEqual(len(kept), 2)
        self.assertEqual(len(paper_store.list_positions(self.db_path,
                                                        account_id=kept["US"]["id"])), 1)
        self.assertEqual(paper_store.count_fcm_tokens(self.db_path, user_id=second["id"]), 1)
        # 지운 유저는 없고, 관리자 + 지영 둘만 남는다.
        self.assertEqual(sorted(u["nickname"] for u in paper_store_table_users(self.db_path)
                                if u.get("nickname")),
                         ["지영", paper_store.DEFAULT_ADMIN_NICKNAME])

    # --- 4. Postgres SQL ---------------------------------------------------------
    def test_delete_sql_uses_percent_placeholders_on_postgres(self):
        class _Cursor:
            rowcount = 0

            def fetchone(self):
                return None

            def fetchall(self):
                return [{"id": 3}, {"id": 4}]

        class _Conn:
            def __init__(self):
                self.queries = []

            def execute(self, query, params=None):
                self.queries.append((query, params))
                return _Cursor()

        conn = _Conn()

        @contextmanager
        def fake_connection(db_path=None, write=False):
            yield conn, "postgres"

        with patch.object(paper_store, "_connection", fake_connection):
            paper_store.delete_user_accounts(7)
        joined = "\n".join(query for query, _ in conn.queries)
        for query, _ in conn.queries:
            self.assertNotIn("?", query, query)
        self.assertIn("paper_account", joined)
        self.assertIn("paper_positions", joined)
        self.assertIn("paper_trades", joined)
        self.assertIn("paper_equity_history", joined)
        self.assertIn("paper_fcm_tokens", joined)
        self.assertIn("paper_users", joined)


def paper_store_table_users(db_path):
    """`paper_users` 행을 그대로(닉네임 확인용)."""
    with paper_store._connection(db_path) as (conn, backend):
        rows = paper_store._rows(conn.execute(paper_store._sql(
            f"SELECT * FROM {paper_store.TABLE_USERS} ORDER BY id", backend)))
    return rows


@unittest.skipIf(TestClient is None, "httpx 미설치")
class PasswordChangeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path,
            "PAPER_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0",
            "PAPER_TOKEN_SECRET": "password-change-test-secret",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        paper_auth._ADMIN_CACHE.clear()
        self.addCleanup(paper_trading.clear_caches)
        self.addCleanup(paper_auth.reset_attempts)
        self.addCleanup(paper_auth._ADMIN_CACHE.clear)
        import api
        self.api = api
        self.client = TestClient(api.app)

    def admin_token(self) -> str:
        token, _ = paper_auth.sign_token(paper_auth.ensure_admin(self.db_path), self.db_path)
        return token

    def friend(self, nickname: str = "민수", pin: str = "1234"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token

    def call(self, method: str, path: str, body=None, token: str | None = None):
        headers = {HEADER: token} if token else {}
        kwargs = {"headers": headers}
        if body is not None:
            kwargs["json"] = body
        return self.client.request(method, path, **kwargs)

    def login(self, nickname: str, pin: str):
        return self.client.post("/api/paper/auth", json={"nickname": nickname, "pin": pin})

    # --- 본인 변경 --------------------------------------------------------------
    def test_change_own_pin_then_login_with_new_pin(self):
        user, token = self.friend()
        response = self.call("POST", "/api/paper/password",
                             {"current_pin": "1234", "new_pin": "9876"}, token=token)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["changed"])
        self.assertTrue(body["self"])
        self.assertEqual(body["user"]["id"], user["id"])
        self.assertNotIn("pin", response.text.lower().replace("current_pin", ""))

        self.assertEqual(self.login("민수", "9876").status_code, 200)
        self.assertEqual(self.login("민수", "1234").status_code, 401)

    def test_wrong_current_pin_is_401_and_keeps_old_pin(self):
        _, token = self.friend()
        response = self.call("POST", "/api/paper/password",
                             {"current_pin": "0000", "new_pin": "9876"}, token=token)
        self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual((response.json().get("detail") or {}).get("code"), "pin_mismatch")
        self.assertEqual(self.login("민수", "1234").status_code, 200)

    def test_missing_current_pin_is_400(self):
        _, token = self.friend()
        response = self.call("POST", "/api/paper/password", {"new_pin": "9876"}, token=token)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual((response.json().get("detail") or {}).get("code"),
                         "current_pin_required")

    def test_invalid_new_pin_is_400(self):
        _, token = self.friend()
        for value in ("12", "abcd", "", "12345"):
            with self.subTest(new_pin=value):
                response = self.call("POST", "/api/paper/password",
                                     {"current_pin": "1234", "new_pin": value}, token=token)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual((response.json().get("detail") or {}).get("code"),
                                 "pin_invalid")

    def test_change_requires_login(self):
        self.assertEqual(self.call("POST", "/api/paper/password",
                                   {"current_pin": "1234", "new_pin": "9876"}).status_code, 401)

    # --- 관리자의 타 계정 PIN 재설정 ------------------------------------------------
    def test_admin_resets_another_pin_by_user_id(self):
        friend, _ = self.friend()
        response = self.call("POST", "/api/paper/password",
                             {"user_id": friend["id"], "new_pin": "7777"},
                             token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertFalse(body["self"])
        self.assertEqual(self.login("민수", "7777").status_code, 200)
        self.assertEqual(self.login("민수", "1234").status_code, 401)

    def test_admin_resets_by_nickname(self):
        self.friend()
        response = self.call("POST", "/api/paper/password",
                             {"nickname": "민수", "new_pin": "7777"},
                             token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.login("민수", "7777").status_code, 200)

    def test_friend_cannot_reset_another_pin(self):
        friend, token = self.friend()
        other, _ = self.friend("지영", pin="4321")
        response = self.call("POST", "/api/paper/password",
                             {"user_id": other["id"], "new_pin": "7777"}, token=token)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual((response.json().get("detail") or {}).get("code"), "admin_only")
        # 대상 계정도 그대로다.
        self.assertEqual(self.login("지영", "4321").status_code, 200)

    def test_unknown_target_is_404(self):
        response = self.call("POST", "/api/paper/password",
                             {"user_id": 999, "new_pin": "7777"}, token=self.admin_token())
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual((response.json().get("detail") or {}).get("code"), "user_not_found")
        response = self.call("POST", "/api/paper/password",
                             {"nickname": "없는사람", "new_pin": "7777"},
                             token=self.admin_token())
        self.assertEqual(response.status_code, 404)

    def test_admin_targeting_self_still_needs_current_pin(self):
        """관리자가 자기 계정을 지정하면 본인 변경 경로 — 현재 PIN 없이는 바뀌지 않는다."""
        admin = paper_auth.ensure_admin(self.db_path)
        paper_auth.set_user_pin(admin["id"], "1111", self.db_path)
        response = self.call("POST", "/api/paper/password",
                             {"user_id": admin["id"], "new_pin": "2222"},
                             token=self.admin_token())
        self.assertEqual(response.status_code, 400, response.text)
        response = self.call("POST", "/api/paper/password",
                             {"user_id": admin["id"], "current_pin": "1111", "new_pin": "2222"},
                             token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.login(paper_store.DEFAULT_ADMIN_NICKNAME, "2222").status_code, 200)


if __name__ == "__main__":
    unittest.main()
