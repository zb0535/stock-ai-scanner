"""스크리너 추천 기록·성적표의 **계정별 분리** 테스트.

다루는 것
1. 닉네임+PIN 계정마다 성적표가 따로 쌓인다 — A가 추적한 종목이 B의 성적표에 보이지 않는다.
2. `GET /api/performance`·`POST /api/performance/track`·`DELETE /api/performance/{id}`는 토큰이
   없으면 401이다(성적표는 계정별 데이터).
3. 삭제는 본인 기록만 가능 — 남의 기록을 지정하면 403, 없는 행은 404, 관리자는 모든 기록 가능.
4. 관리자가 계정을 삭제하면 그 계정의 추천·성적표 기록도 함께 정리된다.
5. SQLite 스키마 마이그레이션 — 계정 구분이 없던 옛 테이블에 `user_id`를 붙이고 기존 기록을
   관리자(1)로 귀속한다.

실행: python -m pytest tests/test_performance_multiuser.py -q
"""

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import history_store  # noqa: E402
import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - httpx 미설치
    TestClient = None

HEADER = "X-Paper-User-Token"


class PerfCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "perf.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
                                          "PAPER_STATUS_PREWARM": "0",
                                          "PAPER_TOKEN_SECRET": "perf-multiuser-test",
                                          "DATABASE_URL": ""})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        history_store.clear_price_cache()

    def tearDown(self):
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        history_store.clear_price_cache()

    def user(self, nickname, pin="1234", mode="register"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path, mode=mode)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token


class StoreScopeTests(PerfCase):
    def test_two_users_keep_separate_picks(self):
        a, _ = self.user("민수")
        b, _ = self.user("서연")
        history_store.record_pick("AAPL", entry_price=100.0, strategy="value",
                                  user_id=a["id"], db_path=self.db_path)
        history_store.record_pick("MSFT", entry_price=300.0, strategy="value",
                                  user_id=b["id"], db_path=self.db_path)
        self.assertEqual([r["ticker"] for r in history_store.recent_picks(
            db_path=self.db_path, user_id=a["id"])], ["AAPL"])
        self.assertEqual([r["ticker"] for r in history_store.recent_picks(
            db_path=self.db_path, user_id=b["id"])], ["MSFT"])
        # 전체 조회(내부·관리용)는 둘 다 본다.
        self.assertEqual(len(history_store.recent_picks(db_path=self.db_path)), 2)

    def test_same_day_same_ticker_is_one_row_per_user(self):
        a, _ = self.user("민수")
        b, _ = self.user("서연")
        one = history_store.record_pick("AAPL", entry_price=100.0, strategy="value",
                                        user_id=a["id"], db_path=self.db_path)
        two = history_store.record_pick("AAPL", entry_price=200.0, strategy="value",
                                        user_id=b["id"], db_path=self.db_path)
        self.assertTrue(one["created"] and two["created"])
        self.assertNotEqual(one["pick"]["id"], two["pick"]["id"])
        again = history_store.record_pick("AAPL", entry_price=999.0, strategy="value",
                                          user_id=a["id"], db_path=self.db_path)
        self.assertFalse(again["created"])
        self.assertEqual(again["pick"]["entry_price"], 100.0)

    def test_rows_default_to_the_admin_account(self):
        history_store.record_pick("AAPL", entry_price=100.0, strategy="value",
                                  db_path=self.db_path)
        row = history_store.recent_picks(db_path=self.db_path)[0]
        self.assertEqual(row["user_id"], history_store.DEFAULT_USER_ID)

    def test_performance_is_scoped_per_user(self):
        a, _ = self.user("민수")
        history_store.record_pick("AAPL", entry_price=100.0, strategy="value",
                                  user_id=a["id"], db_path=self.db_path)
        mine = history_store.get_performance(price_fetcher=lambda t: {"AAPL": 110.0},
                                             db_path=self.db_path, user_id=a["id"])
        other = history_store.get_performance(price_fetcher=lambda t: {"AAPL": 110.0},
                                              db_path=self.db_path, user_id=999)
        self.assertEqual(mine["summary"]["total_picks"], 1)
        self.assertEqual(other["summary"]["total_picks"], 0)

    def test_delete_is_scoped_to_the_owner(self):
        a, _ = self.user("민수")
        b, _ = self.user("서연")
        pick = history_store.record_pick("AAPL", entry_price=100.0, strategy="value",
                                         user_id=a["id"], db_path=self.db_path)["pick"]
        self.assertFalse(history_store.delete_pick(pick["id"], self.db_path, user_id=b["id"]))
        self.assertEqual(history_store.pick_owner(pick["id"], self.db_path), a["id"])
        self.assertTrue(history_store.delete_pick(pick["id"], self.db_path, user_id=a["id"]))
        self.assertIsNone(history_store.pick_owner(pick["id"], self.db_path))

    def test_account_cleanup_removes_only_that_users_records(self):
        a, _ = self.user("민수")
        b, _ = self.user("서연")
        history_store.record_pick("AAPL", entry_price=1.0, strategy="value",
                                  user_id=a["id"], db_path=self.db_path)
        history_store.record_pick("MSFT", entry_price=1.0, strategy="value",
                                  user_id=b["id"], db_path=self.db_path)
        self.assertEqual(history_store.delete_user_recommendations(a["id"], self.db_path), 1)
        self.assertEqual(len(history_store.recent_picks(db_path=self.db_path, user_id=a["id"])), 0)
        self.assertEqual(len(history_store.recent_picks(db_path=self.db_path, user_id=b["id"])), 1)


class SQLiteMigrationTests(unittest.TestCase):
    """계정 구분이 없던 예전 recommendations 테이블에 user_id를 붙인다."""

    def test_old_table_gets_user_id_and_keeps_rows_as_admin(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "old.db")
        conn = sqlite3.connect(path)
        conn.executescript("""
        CREATE TABLE recommendations (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker           TEXT    NOT NULL,
            recommended_date TEXT    NOT NULL,
            recommended_at   TEXT    NOT NULL,
            entry_price      REAL,
            strategy         TEXT    NOT NULL DEFAULT '',
            mode             TEXT    NOT NULL DEFAULT '',
            quant_score      REAL,
            criteria         TEXT    NOT NULL DEFAULT ''
        );
        CREATE UNIQUE INDEX ux_recommendations_date_ticker_strategy
            ON recommendations (recommended_date, ticker, strategy);
        INSERT INTO recommendations (ticker, recommended_date, recommended_at, entry_price,
                                     strategy, mode, quant_score, criteria)
        VALUES ('AAPL', '2026-11-01', '2026-11-01T09:00:00+09:00', 100.0,
                'value', 'watchlist', 80.0, '옛 기록');
        """)
        conn.commit()
        conn.close()

        env = patch.dict(os.environ, {"HISTORY_DB_PATH": path, "DATABASE_URL": ""})
        env.start()
        self.addCleanup(env.stop)
        rows = history_store.recent_picks(limit=10, db_path=path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ticker"], "AAPL")
        self.assertEqual(rows[0]["user_id"], history_store.DEFAULT_USER_ID)

        # 컬럼이 실제로 붙었고, 옛 단일 유니크 인덱스는 (계정, 날짜, 티커, 전략)으로 바뀌었다.
        conn = sqlite3.connect(path)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(recommendations)")}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(recommendations)")}
        conn.close()
        self.assertIn("user_id", columns)
        self.assertNotIn("ux_recommendations_date_ticker_strategy", indexes)
        self.assertIn("ux_recommendations_user_date_ticker_strategy", indexes)

        # 이제 다른 계정이 같은 날 같은 종목을 추적해도 새 행이 생긴다.
        out = history_store.record_pick("AAPL", entry_price=200.0, strategy="value",
                                        user_id=7, db_path=path)
        self.assertTrue(out["created"])


@unittest.skipIf(TestClient is None, "httpx 미설치")
class ApiScopeTests(PerfCase):
    def setUp(self):
        super().setUp()
        import api
        self.client = TestClient(api.app)
        price = patch.object(history_store, "resolve_current_prices",
                             return_value=({"AAPL": 110.0, "MSFT": 300.0}, {}, True))
        price.start()
        self.addCleanup(price.stop)

    def track(self, token, ticker, entry=100.0):
        return self.client.post("/api/performance/track",
                                headers={HEADER: token},
                                json={"ticker": ticker, "entry_price": entry,
                                      "strategy": "value"})

    def performance(self, token):
        return self.client.get("/api/performance", headers={HEADER: token}).json()

    def test_endpoints_require_a_session(self):
        self.assertEqual(self.client.get("/api/performance").status_code, 401)
        self.assertEqual(self.client.post("/api/performance/track",
                                          json={"ticker": "AAPL", "entry_price": 1.0}
                                          ).status_code, 401)
        self.assertEqual(self.client.delete("/api/performance/1").status_code, 401)

    def test_friend_token_also_works_as_bearer(self):
        _, token = self.user("민수")
        response = self.client.get("/api/performance",
                                   headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(response.status_code, 200, response.text)

    def test_each_account_sees_only_its_own_scoreboard(self):
        _, a_token = self.user("민수")
        _, b_token = self.user("서연")
        self.assertEqual(self.track(a_token, "AAPL").status_code, 200)
        self.assertEqual(self.track(b_token, "MSFT").status_code, 200)

        a = self.performance(a_token)
        b = self.performance(b_token)
        self.assertEqual([p["ticker"] for p in a["picks"]], ["AAPL"])
        self.assertEqual([p["ticker"] for p in b["picks"]], ["MSFT"])
        self.assertEqual(a["summary"]["total_picks"], 1)
        self.assertEqual(b["summary"]["total_picks"], 1)

    def test_delete_of_someone_elses_pick_is_403_and_keeps_it(self):
        a, a_token = self.user("민수")
        _, b_token = self.user("서연")
        pick_id = self.track(a_token, "AAPL").json()["pick"]["id"]
        response = self.client.delete(f"/api/performance/{pick_id}", headers={HEADER: b_token})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()["detail"]["code"], "not_owner")
        self.assertEqual(len(self.performance(a_token)["picks"]), 1)

    def test_owner_can_delete_their_own_pick(self):
        _, a_token = self.user("민수")
        pick_id = self.track(a_token, "AAPL").json()["pick"]["id"]
        response = self.client.delete(f"/api/performance/{pick_id}", headers={HEADER: a_token})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.performance(a_token)["picks"], [])

    def test_admin_can_delete_a_friends_pick(self):
        admin = paper_auth.ensure_admin(self.db_path)
        admin_token, _ = paper_auth.sign_token(admin, self.db_path)
        _, friend_token = self.user("민수")
        pick_id = self.track(friend_token, "AAPL").json()["pick"]["id"]
        response = self.client.delete(f"/api/performance/{pick_id}",
                                      headers={HEADER: admin_token})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.performance(friend_token)["picks"], [])

    def test_missing_pick_is_404(self):
        _, token = self.user("민수")
        response = self.client.delete("/api/performance/999999", headers={HEADER: token})
        self.assertEqual(response.status_code, 404)

    def test_deleting_the_account_removes_its_scoreboard(self):
        admin = paper_auth.ensure_admin(self.db_path)
        admin_token, _ = paper_auth.sign_token(admin, self.db_path)
        friend, friend_token = self.user("민수")
        self.track(friend_token, "AAPL")
        kr_id = paper_store.account_id_for(friend["id"], "KR", self.db_path)
        response = self.client.delete(f"/api/paper/accounts/{kr_id}",
                                      headers={HEADER: admin_token})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertGreaterEqual(response.json().get("recommendations_removed", 0), 1)
        self.assertEqual(history_store.recent_picks(db_path=self.db_path,
                                                    user_id=friend["id"]), [])


if __name__ == "__main__":
    unittest.main()
