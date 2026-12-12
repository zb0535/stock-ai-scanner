"""시드 100만 원 고정 · 관리자 시드 지급/설정 테스트 (v2.19).

다루는 것
1. 신규·일반 유저의 두 계좌는 **100만 원으로 시작**하고, 일반 유저는 `initial_cash_krw`를
   바꿀 수 없다(403 `admin_only_seed`). 지금 값과 같은 값을 보내는 구버전 앱은 그대로 통과한다.
2. 일반 유저의 계좌 초기화는 **관리자가 정해 둔 시드**로만 돌아간다(따로 시드를 실으면 403).
3. 관리자 전용 `POST /api/paper/admin/grant-cash` — 현금과 기준 원금을 **함께** 올려 수익률이
   거짓으로 부풀지 않고, 지급 기록(금액·메모·관리자)이 남는다. 비관리자 403 · 미인증 401.
4. 관리자 전용 `POST /api/paper/admin/set-seed` — 시드 변경/초기화, 일반 유저는 403.
5. 관리자 전용 `GET /api/paper/admin/users` — 유저별 두 계좌 현금·기준 시드·총자산 + 지급 기록.

실행: python -m pytest tests/test_paper_admin_seed.py -q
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

HEADER = "X-Paper-User-Token"
SEED = 1_000_000.0


@unittest.skipIf(TestClient is None, "httpx 미설치")
class AdminSeedCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path,
            "PAPER_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0",
            "PAPER_TOKEN_SECRET": "admin-seed-test-secret",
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
        for item in (
            patch.object(paper_trading, "get_usd_krw",
                         lambda *a, **k: {"rate": 1300.0, "source": "test"}),
            patch.object(paper_trading, "default_prices", lambda tickers: ({}, {})),
        ):
            item.start()
            self.addCleanup(item.stop)
        import api
        self.api = api
        self.client = TestClient(api.app)

    # --- 준비 -----------------------------------------------------------------
    def admin_user(self) -> dict:
        return paper_auth.ensure_admin(self.db_path)

    def admin_token(self) -> str:
        token, _ = paper_auth.sign_token(self.admin_user(), self.db_path)
        return token

    def friend(self, nickname: str = "민수", pin: str = "1234"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        accounts = paper_store.accounts_for_user(self.db_path, user["id"])
        return user, token, accounts

    def account(self, user_id: int, market: str = "US") -> dict:
        return paper_store.get_account(
            paper_store.account_id_for(user_id, market, self.db_path), self.db_path)

    def call(self, method: str, path: str, body=None, token: str | None = None):
        headers = {HEADER: token} if token else {}
        kwargs = {"headers": headers}
        if body is not None:
            kwargs["json"] = body
        return self.client.request(method, path, **kwargs)

    # --- 1. 기본 시드 고정 -------------------------------------------------------
    def test_new_friend_starts_with_one_million_in_both_accounts(self):
        _, _, accounts = self.friend()
        self.assertEqual({acc["market_scope"]: acc["cash_krw"] for acc in accounts.values()},
                         {"US": SEED, "KR": SEED})
        self.assertEqual({acc["initial_cash_krw"] for acc in accounts.values()}, {SEED})

    def test_friend_cannot_raise_their_seed(self):
        user, token, _ = self.friend()
        response = self.call("POST", "/api/paper/configure",
                             {"market": "US", "initial_cash_krw": 5_000_000}, token=token)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual((response.json().get("detail") or {}).get("code"), "admin_only_seed")
        account = self.account(user["id"], "US")
        self.assertEqual(account["cash_krw"], SEED)
        self.assertEqual(account["initial_cash_krw"], SEED)

    def test_friend_sending_the_same_seed_still_saves_other_settings(self):
        """구버전 앱은 저장할 때마다 지금 시드를 함께 보낸다 — 같으면 그대로 통과해야 한다."""
        user, token, _ = self.friend()
        response = self.call("POST", "/api/paper/configure",
                             {"market": "US", "initial_cash_krw": SEED,
                              "strategy": "momentum", "auto_mode": "buy_only"}, token=token)
        self.assertEqual(response.status_code, 200, response.text)
        account = self.account(user["id"], "US")
        self.assertEqual(account["cash_krw"], SEED)
        self.assertEqual(account["strategy"], "momentum")
        self.assertEqual(account["auto_mode"], "buy_only")

    def test_friend_reset_returns_to_the_same_seed(self):
        user, token, accounts = self.friend()
        paper_store.add_position("AAPL", "US", "USD", 1.0, 100.0, 1300.0, 130_000.0,
                                 account_id=accounts["US"]["id"])
        response = self.call("POST", "/api/paper/configure",
                             {"market": "US", "reset": True}, token=token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"]["positions"], [])
        account = self.account(user["id"], "US")
        self.assertEqual(account["cash_krw"], SEED)
        self.assertEqual(account["initial_cash_krw"], SEED)

    def test_friend_reset_with_a_new_seed_is_rejected(self):
        user, token, accounts = self.friend()
        paper_store.add_position("AAPL", "US", "USD", 1.0, 100.0, 1300.0, 130_000.0,
                                 account_id=accounts["US"]["id"])
        response = self.call("POST", "/api/paper/configure",
                             {"market": "US", "reset": True, "initial_cash_krw": 3_000_000},
                             token=token)
        self.assertEqual(response.status_code, 403, response.text)
        # 초기화가 반쯤 진행되지 않았다 — 보유가 그대로다.
        self.assertEqual(len(paper_store.list_positions(self.db_path,
                                                        account_id=accounts["US"]["id"])), 1)

    # --- 2. 관리자 시드 지급 ------------------------------------------------------
    def test_admin_grant_raises_cash_and_initial_together(self):
        user, _, _ = self.friend()
        response = self.call("POST", "/api/paper/admin/grant-cash",
                             {"user_id": user["id"], "market": "US", "amount_krw": 500_000,
                              "memo": "보너스"}, token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["amount_krw"], 500_000)
        self.assertEqual(body["cash_krw"], 1_500_000)
        self.assertEqual(body["initial_cash_krw"], 1_500_000)
        account = self.account(user["id"], "US")
        self.assertEqual(account["cash_krw"], 1_500_000)
        self.assertEqual(account["initial_cash_krw"], 1_500_000)
        # 지급 기록 — 금액·메모·관리자 id.
        grant = body["grant"]
        self.assertEqual(grant["amount_krw"], 500_000)
        self.assertEqual(grant["memo"], "보너스")
        self.assertEqual(grant["admin_id"], self.admin_user()["id"])
        self.assertEqual(grant["market"], "US")

    def test_grant_does_not_inflate_the_return_rate(self):
        user, token, _ = self.friend()
        self.call("POST", "/api/paper/admin/grant-cash",
                  {"user_id": user["id"], "market": "US", "amount_krw": 1_000_000},
                  token=self.admin_token())
        status = self.call("GET", f"/api/paper/status?market=US&user_id={user['id']}",
                           token=self.admin_token())
        self.assertEqual(status.status_code, 200, status.text)
        account = status.json()["account"]
        self.assertEqual(account["cash_krw"], 2_000_000)
        self.assertEqual(account["initial_cash_krw"], 2_000_000)
        self.assertEqual(account["total_return_pct"], 0.0)
        # 본인 화면에서도 같은 숫자고, 시드는 여전히 못 바꾼다.
        own = self.call("GET", "/api/paper/status?market=US", token=token).json()["account"]
        self.assertEqual(own["initial_cash_krw"], 2_000_000)
        blocked = self.call("POST", "/api/paper/configure",
                            {"market": "US", "initial_cash_krw": 5_000_000}, token=token)
        self.assertEqual(blocked.status_code, 403)

    def test_grant_requires_admin(self):
        user, token, _ = self.friend()
        payload = {"user_id": user["id"], "market": "US", "amount_krw": 100_000}
        self.assertEqual(self.call("POST", "/api/paper/admin/grant-cash", payload)
                         .status_code, 401)
        response = self.call("POST", "/api/paper/admin/grant-cash", payload, token=token)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual((response.json().get("detail") or {}).get("code"), "admin_only")
        self.assertEqual(self.account(user["id"], "US")["cash_krw"], SEED)

    def test_grant_rejects_bad_amounts_and_unknown_users(self):
        user, _, _ = self.friend()
        for amount in (0, -1_000, 10, 5_000_000_000):
            with self.subTest(amount=amount):
                response = self.call("POST", "/api/paper/admin/grant-cash",
                                     {"user_id": user["id"], "market": "US",
                                      "amount_krw": amount}, token=self.admin_token())
                self.assertEqual(response.status_code, 400, response.text)
        response = self.call("POST", "/api/paper/admin/grant-cash",
                             {"user_id": 999, "market": "US", "amount_krw": 100_000},
                             token=self.admin_token())
        self.assertEqual(response.status_code, 404, response.text)
        response = self.call("POST", "/api/paper/admin/grant-cash",
                             {"user_id": user["id"], "market": "JP", "amount_krw": 100_000},
                             token=self.admin_token())
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(self.account(user["id"], "US")["cash_krw"], SEED)

    # --- 3. 관리자 시드 설정 ------------------------------------------------------
    def test_admin_sets_seed_and_friend_reset_uses_it(self):
        user, token, _ = self.friend()
        response = self.call("POST", "/api/paper/admin/set-seed",
                             {"user_id": user["id"], "market": "KR", "seed_krw": 2_000_000},
                             token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        kr = self.account(user["id"], "KR")
        self.assertEqual(kr["initial_cash_krw"], 2_000_000)
        self.assertEqual(kr["cash_krw"], 2_000_000)
        # 친구가 초기화해도 관리자가 정한 시드 그대로다.
        reset = self.call("POST", "/api/paper/configure", {"market": "KR", "reset": True},
                          token=token)
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertEqual(self.account(user["id"], "KR")["cash_krw"], 2_000_000)

    def test_admin_set_seed_back_to_fixed_million(self):
        user, _, _ = self.friend()
        self.call("POST", "/api/paper/admin/grant-cash",
                  {"user_id": user["id"], "market": "US", "amount_krw": 500_000},
                  token=self.admin_token())
        response = self.call("POST", "/api/paper/admin/set-seed",
                             {"user_id": user["id"], "market": "US",
                              "seed_krw": SEED, "reset": True}, token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        account = self.account(user["id"], "US")
        self.assertEqual(account["initial_cash_krw"], SEED)
        self.assertEqual(account["cash_krw"], SEED)

    def test_admin_can_set_ten_thousand_won_seed(self):
        """시드 최소 한도 하향(1만 원) — 관리자 페이지에서 1만 원 시드가 통과하고 9,999원은 400."""
        user, _, _ = self.friend()
        response = self.call("POST", "/api/paper/admin/set-seed",
                             {"user_id": user["id"], "market": "US",
                              "seed_krw": 9_999, "reset": True}, token=self.admin_token())
        self.assertEqual(response.status_code, 400, response.text)
        response = self.call("POST", "/api/paper/admin/set-seed",
                             {"user_id": user["id"], "market": "US",
                              "seed_krw": 10_000, "reset": True}, token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        account = self.account(user["id"], "US")
        self.assertEqual(account["initial_cash_krw"], 10_000)
        self.assertEqual(account["cash_krw"], 10_000)

    def test_set_seed_requires_admin(self):
        user, token, _ = self.friend()
        response = self.call("POST", "/api/paper/admin/set-seed",
                             {"user_id": user["id"], "market": "US", "seed_krw": 2_000_000},
                             token=token)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.account(user["id"], "US")["cash_krw"], SEED)

    # --- 4. 관리자 유저 목록 ------------------------------------------------------
    def test_admin_users_list_shows_accounts_and_seeds(self):
        friend, _, _ = self.friend()
        self.call("POST", "/api/paper/admin/grant-cash",
                  {"user_id": friend["id"], "market": "US", "amount_krw": 200_000,
                   "memo": "첫 지급"}, token=self.admin_token())
        response = self.call("GET", "/api/paper/admin/users", token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["fixed_seed_krw"], SEED)
        rows = {row["nickname"]: row for row in body["users"]}
        self.assertIn(paper_store.DEFAULT_ADMIN_NICKNAME, rows)
        self.assertIn("민수", rows)
        row = rows["민수"]
        self.assertFalse(row["is_admin"])
        self.assertEqual(row["user_id"], friend["id"])
        self.assertEqual(row["us"]["cash_krw"], SEED + 200_000)
        self.assertEqual(row["us"]["initial_cash_krw"], SEED + 200_000)
        self.assertEqual(row["kr"]["initial_cash_krw"], SEED)
        self.assertIn("account_id", row["us"])
        self.assertIn("ai_mode", row["us"])
        self.assertEqual(body["grants"][0]["memo"], "첫 지급")
        # 맞춤 전략·규칙 원문은 목록에 담지 않는다.
        self.assertNotIn('"custom_prompt"', response.text)
        self.assertNotIn('"buy_prompt"', response.text)

    def test_admin_users_list_requires_admin(self):
        _, token, _ = self.friend()
        self.assertEqual(self.call("GET", "/api/paper/admin/users").status_code, 401)
        response = self.call("GET", "/api/paper/admin/users", token=token)
        self.assertEqual(response.status_code, 403, response.text)
        response = self.call("GET", "/api/paper/admin/grants", token=token)
        self.assertEqual(response.status_code, 403)

    def test_grants_endpoint_lists_history(self):
        user, _, _ = self.friend()
        for amount, memo in ((100_000, "1차"), (300_000, "2차")):
            self.call("POST", "/api/paper/admin/grant-cash",
                      {"user_id": user["id"], "market": "KR", "amount_krw": amount,
                       "memo": memo}, token=self.admin_token())
        response = self.call("GET", f"/api/paper/admin/grants?user_id={user['id']}",
                             token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        grants = response.json()["grants"]
        self.assertEqual([row["memo"] for row in grants], ["2차", "1차"])
        self.assertEqual(grants[0]["cash_krw"], SEED + 400_000)

    def test_deleting_a_friend_removes_their_grants(self):
        user, _, accounts = self.friend()
        self.call("POST", "/api/paper/admin/grant-cash",
                  {"user_id": user["id"], "market": "US", "amount_krw": 100_000},
                  token=self.admin_token())
        self.assertEqual(len(paper_store.list_grants(self.db_path, user_id=user["id"])), 1)
        response = self.call("DELETE", f"/api/paper/accounts/{accounts['US']['id']}",
                             token=self.admin_token())
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(paper_store.list_grants(self.db_path, user_id=user["id"]), [])


if __name__ == "__main__":
    unittest.main()
