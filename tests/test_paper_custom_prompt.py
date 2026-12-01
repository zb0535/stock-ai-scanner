"""계좌별 맞춤 AI 전략(`custom_prompt`) 테스트 (v2.15).

다루는 것
1. 저장·조회 — `POST /api/paper/configure`의 `custom_prompt`가 계좌에 저장되고 1,500자로 제한된다.
2. 권한 — 본인 계좌는 본인이, 관리자는 다른 지인 계좌도 수정/조회. 비관리자가 타인 계좌를
   수정하거나 상태를 조회하면 403.
3. 비공개 — 리더보드·공개 응답에는 원문이 절대 없고, `/api/paper/status`도 본인·관리자에게만 준다.
4. AI 프롬프트 — `build_prompt()`가 `[계좌 맞춤 전략 지침]` 블록을 넣되 시스템 규칙 우선을 명시한다.
5. 마이그레이션 — 기존 SQLite 계좌 표에 컬럼이 더해지고, Postgres는 `ADD COLUMN IF NOT EXISTS`로 나간다.

실행: python -m pytest tests/test_paper_custom_prompt.py -q
"""

import os
import sqlite3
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
PROMPT = "  반도체·AI 대형주 위주로,\n현금 30% 유지  "


def prompt_account(**overrides) -> dict:
    account = paper_store._default_account(1)
    account.update(overrides)
    return account


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_is_empty(self):
        account = paper_store.get_account("US", self.db_path)
        self.assertEqual(account["custom_prompt"], "")

    def test_update_account_stores_and_trims(self):
        paper_store.get_account("US", self.db_path)
        updated = paper_store.update_account({"custom_prompt": " RSI 30 이하만 매수 "},
                                             self.db_path, "US")
        self.assertEqual(updated["custom_prompt"], " RSI 30 이하만 매수 ")
        self.assertEqual(paper_store.get_account("US", self.db_path)["custom_prompt"],
                         " RSI 30 이하만 매수 ")

    def test_normalize_caps_the_length(self):
        long_text = "가" * (paper_store.MAX_CUSTOM_PROMPT + 200)
        account = paper_store._normalize_account({"id": 1, "custom_prompt": long_text})
        self.assertEqual(len(account["custom_prompt"]), paper_store.MAX_CUSTOM_PROMPT)

    def test_legacy_sqlite_table_gets_the_column(self):
        """예전 계좌 표(컬럼 없음)를 열어도 `custom_prompt`가 더해지고 기존 값은 남는다."""
        paper_store._SQLITE_READY.discard(paper_store.database_label(self.db_path))
        conn = sqlite3.connect(self.db_path)
        conn.execute("""CREATE TABLE paper_account (
            id INTEGER PRIMARY KEY, initial_cash_krw REAL NOT NULL, cash_krw REAL NOT NULL,
            markets TEXT NOT NULL DEFAULT 'US', strategy TEXT NOT NULL DEFAULT 'balanced',
            auto_enabled INTEGER NOT NULL DEFAULT 1, last_run_date TEXT, last_run_us_date TEXT,
            last_run_kr_date TEXT, created_at TEXT, updated_at TEXT)""")
        conn.execute("INSERT INTO paper_account (id, initial_cash_krw, cash_krw, markets)"
                     " VALUES (1, 1000000, 900000, 'US')")
        conn.commit()
        conn.close()
        account = paper_store.get_account("US", self.db_path)
        self.assertEqual(account["cash_krw"], 900_000.0)
        self.assertEqual(account["custom_prompt"], "")
        with sqlite3.connect(self.db_path) as check:
            columns = {row[1] for row in check.execute("PRAGMA table_info(paper_account)")}
        self.assertIn("custom_prompt", columns)

    def test_pg_schema_adds_the_column(self):
        class _Cursor:
            rowcount = 0

            def fetchone(self):
                return None

            def fetchall(self):
                return []

        class _Conn:
            def __init__(self):
                self.queries = []

            def execute(self, query, params=None):
                self.queries.append((query, params))
                return _Cursor()

            def commit(self):
                pass

        key = "pg-custom-prompt-test"
        paper_store._PG_READY.discard(key)
        self.addCleanup(paper_store._PG_READY.discard, key)
        conn = _Conn()
        paper_store._ensure_pg_schema(conn, key)
        joined = "\n".join(query for query, _ in conn.queries)
        self.assertIn("ADD COLUMN IF NOT EXISTS custom_prompt", joined)
        self.assertNotIn("?", joined)


class PromptTests(unittest.TestCase):
    def _prompt(self, custom: str) -> str:
        account = prompt_account(custom_prompt=custom)
        return paper_trading.build_prompt(
            account, ["US"], 1_000_000.0, 1_000_000.0, [], {"US": []},
            {"rate": 1300.0, "source": "test"}, recent_sells=None)

    def test_custom_strategy_block_is_included(self):
        prompt = self._prompt("[계좌 맞춤 전략] 반도체 위주, 현금 30%")
        self.assertIn("[계좌 맞춤 전략 지침]", prompt)
        self.assertIn("반도체 위주, 현금 30%", prompt)
        self.assertIn("최우선", prompt)
        self.assertIn("시스템이 그대로 유지", prompt)
        # 기존 안전 규칙도 그대로 남는다.
        self.assertIn("추격 매수 금지", prompt)
        self.assertIn("반드시 아래 JSON만 출력하라", prompt)

    def test_empty_strategy_adds_no_block(self):
        prompt = self._prompt("   ")
        self.assertNotIn("[계좌 맞춤 전략 지침]", prompt)

    def test_strategy_is_flattened_and_capped(self):
        prompt = self._prompt("첫 줄\n둘째 줄\n" + "가" * 900)
        block = prompt.split("[계좌 맞춤 전략 지침]")[1]
        self.assertNotIn("첫 줄\n둘째 줄", block)
        self.assertLessEqual(block.count("가"), paper_store.MAX_CUSTOM_PROMPT)


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        self.addCleanup(paper_trading.clear_caches)

    def _user(self, nickname="민수", pin="1234"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        return user

    def test_leaderboard_never_carries_the_strategy(self):
        user = self._user()
        paper_trading.configure("US", user_id=user["id"], db_path=self.db_path,
                                custom_prompt="비밀 전략: 반도체만")
        board = paper_trading.leaderboard(
            self.db_path, price_fn=lambda symbols: ({}, {}),
            fx_fn=lambda *a, **k: {"rate": 1300.0, "source": "test"})
        self.assertNotIn("비밀 전략", repr(board))
        row = next(item for item in board["rows"] if item["user_id"] == user["id"])
        self.assertNotIn("custom_prompt", row)
        self.assertNotIn("custom_prompt", row["us"])

    def test_status_can_hide_the_strategy(self):
        user = self._user()
        paper_trading.configure("US", user_id=user["id"], db_path=self.db_path,
                                custom_prompt="비밀 전략: 반도체만")
        shown = paper_trading.status(db_path=self.db_path, user_id=user["id"],
                                     price_fn=lambda symbols: ({}, {}),
                                     fx_fn=lambda: {"rate": 1300.0, "source": "test"},
                                     use_cache=False)
        self.assertEqual(shown["account"]["custom_prompt"], "비밀 전략: 반도체만")
        hidden = paper_trading.status(db_path=self.db_path, user_id=user["id"],
                                      price_fn=lambda symbols: ({}, {}),
                                      fx_fn=lambda: {"rate": 1300.0, "source": "test"},
                                      use_cache=False, include_custom_prompt=False)
        self.assertIsNone(hidden["account"]["custom_prompt"])
        self.assertNotIn("비밀 전략", repr(hidden))


@unittest.skipIf(TestClient is None, "httpx 미설치")
class ApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0", "PAPER_TOKEN_SECRET": "custom-prompt-test-secret",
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
        self.client = TestClient(api.app)

    def _friend(self, nickname="민수", pin="1234"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token

    def _admin(self):
        user = paper_auth.ensure_admin(self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token

    def _call(self, method, path, body=None, token=None):
        headers = {HEADER: token} if token else {}
        kwargs = {"headers": headers}
        if body is not None:
            kwargs["json"] = body
        return self.client.request(method, path, **kwargs)

    def test_owner_saves_and_reads_own_strategy(self):
        _, token = self._friend()
        response = self._call("POST", "/api/paper/configure",
                              {"market": "US", "custom_prompt": PROMPT}, token=token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["account"]["custom_prompt"],
                         "반도체·AI 대형주 위주로, 현금 30% 유지")
        status = self._call("GET", "/api/paper/status?market=US", token=token)
        self.assertEqual(status.status_code, 200, status.text)
        self.assertEqual(status.json()["account"]["custom_prompt"],
                         "반도체·AI 대형주 위주로, 현금 30% 유지")

    def test_turning_it_off(self):
        _, token = self._friend()
        self._call("POST", "/api/paper/configure",
                   {"market": "US", "custom_prompt": "반도체만"}, token=token)
        response = self._call("POST", "/api/paper/configure",
                              {"market": "US", "custom_prompt": ""}, token=token)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["account"]["custom_prompt"], "")

    def test_too_long_is_400(self):
        _, token = self._friend()
        response = self._call("POST", "/api/paper/configure",
                              {"market": "US", "custom_prompt": "가" * 1501}, token=token)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual((response.json().get("detail") or {}).get("code"),
                         "custom_prompt_too_long")

    def test_full_1500_is_accepted(self):
        _, token = self._friend()
        response = self._call("POST", "/api/paper/configure",
                              {"market": "US", "custom_prompt": "가" * 1500}, token=token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()["account"]["custom_prompt"]), 1500)
        self.assertEqual(paper_store.MAX_CUSTOM_PROMPT, 1500)

    def test_friend_cannot_touch_another_account(self):
        _, token = self._friend()
        other, _ = self._friend("지영", pin="4321")
        response = self._call("POST", "/api/paper/configure",
                              {"market": "US", "user_id": other["id"],
                               "custom_prompt": "남의 계좌"}, token=token)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual((response.json().get("detail") or {}).get("code"), "admin_only")
        status = self._call("GET", f"/api/paper/status?market=US&user_id={other['id']}",
                            token=token)
        self.assertEqual(status.status_code, 403)
        self.assertEqual(paper_auth.get_user(other["id"], self.db_path)["nickname"], "지영")

    def test_admin_sets_and_views_another_strategy(self):
        other, _ = self._friend()
        admin, admin_token = self._admin()
        response = self._call("POST", "/api/paper/configure",
                              {"market": "KR", "user_id": other["id"],
                               "custom_prompt": "관리자가 지정한 전략"}, token=admin_token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["account"]["custom_prompt"], "관리자가 지정한 전략")
        view = self._call("GET", f"/api/paper/status?market=KR&user_id={other['id']}",
                          token=admin_token)
        self.assertEqual(view.status_code, 200, view.text)
        self.assertEqual(view.json()["account"]["custom_prompt"], "관리자가 지정한 전략")
        # 본인도 자기 계좌에서 그 전략을 본다.
        friend_token = paper_auth.sign_token(paper_auth.get_user(other["id"], self.db_path),
                                             self.db_path)[0]
        own = self._call("GET", "/api/paper/status?market=KR", token=friend_token)
        self.assertEqual(own.json()["account"]["custom_prompt"], "관리자가 지정한 전략")
        self.assertEqual(admin["id"], paper_store.DEFAULT_USER_ID)

    def test_unknown_target_is_404(self):
        _, admin_token = self._admin()
        response = self._call("POST", "/api/paper/configure",
                              {"market": "US", "user_id": 999, "custom_prompt": "x"},
                              token=admin_token)
        self.assertEqual(response.status_code, 401, response.text)
        response = self._call("POST", "/api/paper/configure",
                              {"market": "US", "account_id": 999, "custom_prompt": "x"},
                              token=admin_token)
        self.assertEqual(response.status_code, 404, response.text)

    def test_leaderboard_response_has_no_strategy(self):
        _, token = self._friend()
        self._call("POST", "/api/paper/configure",
                   {"market": "US", "custom_prompt": "친구들에게 숨길 전략"}, token=token)
        board = self._call("GET", "/api/paper/leaderboard", token=token)
        self.assertEqual(board.status_code, 200, board.text)
        self.assertNotIn("친구들에게 숨길 전략", board.text)
        self.assertNotIn("custom_prompt", board.text)


if __name__ == "__main__":
    unittest.main()
