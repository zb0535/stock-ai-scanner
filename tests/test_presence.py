"""🟢 실시간 접속 중인 사람(v2.22) — 마지막 활동 시각·접속자 목록·2분 만료·오프라인 처리를 고정한다.

다루는 것
1. `POST /api/presence/ping`은 로그인(토큰) 필수 — 없으면 401, 있으면 `last_seen_at`·접속 수를 준다.
2. 핑을 보낸 사람은 `GET /api/auction/state`·`GET /api/paper/leaderboard`의
   `online_users`·`online_count`에 들어오고, 랭킹 행에 `is_online`이 붙는다.
3. `GET /api/paper/admin/users`는 유저마다 `is_online`·`last_seen_at`(없으면 null)을 준다.
4. `POST /api/presence/leave`는 즉시 오프라인(탭 닫기·로그아웃).
5. 최근 120초가 지난 기록은 접속 중이 아니다(2분 만료) — 관리자 화면에는 마지막 접속 시각만 남는다.
6. 인증된 요청(예: 랭킹 조회)도 마지막 활동을 갱신하고, 같은 유저의 중복 쓰기는 15초 안에서 건너뛴다.
7. 응답에 PIN·토큰·계좌 값이 새지 않는다.

실행: python -m pytest tests/test_presence.py -q
"""

import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auction  # noqa: E402
import auction_store  # noqa: E402
import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402
import presence  # noqa: E402

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - httpx 미설치
    TestClient = None

HEADER = "X-Paper-User-Token"


@unittest.skipIf(TestClient is None, "httpx 미설치")
class PresenceCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "presence.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0", "AUCTION_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0", "PAPER_TOKEN_SECRET": "presence-test-secret",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        auction.clear_caches()
        auction.stop_scheduler()
        auction._LEADER_CACHE.clear()
        presence._READY.clear()
        with presence._TOUCH_LOCK:
            presence._TOUCHED.clear()
        self.addCleanup(paper_trading.clear_caches)
        self.addCleanup(auction.stop_scheduler)
        self.addCleanup(auction.clear_caches)
        # 시세·환율은 네트워크 없이 고정한다(랭킹·경매 상태가 같은 값을 쓴다).
        for target, name, value in (
            (paper_trading, "default_prices", lambda tickers: ({}, {})),
            (paper_trading, "get_usd_krw", lambda force=False: {"rate": 1350.0, "source": "test"}),
            (auction, "prices_for", lambda tickers, db_path=None: {}),
            (auction, "usd_krw", lambda force=False: {"rate": 1350.0, "source": "test",
                                                      "spread_pct": 0.05}),
            (auction, "_universe", lambda: [{"symbol": "005930.KS", "name": "삼성전자",
                                             "market": "KR"}]),
            (auction, "real_price", lambda ticker: (75_000.0, "naver_realtime")),
        ):
            item = patch.object(target, name, value)
            item.start()
            self.addCleanup(item.stop)
        import api
        self.api = api
        self.client = TestClient(api.app)
        # 첫 계정(id 1)은 언제나 관리자 현우 — login("현우")가 그 계정을 이어받는다.
        paper_auth.ensure_admin(self.db_path)

    # --- 도우미 -------------------------------------------------------------
    def login(self, nickname="민수", pin="1234"):
        """유저 + 세션 토큰. 현우(관리자)는 첫 계정이다."""
        if nickname == "현우":
            user = paper_auth.ensure_admin(self.db_path)
        else:
            user = paper_auth.get_user_by_nickname(nickname, self.db_path) or \
                paper_auth.create_user(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, {HEADER: token}

    def ping(self, headers):
        return self.client.post("/api/presence/ping", headers=headers)

    def auction_state(self, headers):
        response = self.client.get("/api/auction/state", headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def leaderboard(self, headers):
        response = self.client.get("/api/paper/leaderboard", headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def stored_seen(self, user_id):
        with sqlite3.connect(self.db_path) as conn:
            exists = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'"
                                  " AND name = 'user_presence'").fetchone()
            if not exists:
                return None
            row = conn.execute("SELECT last_seen_at FROM user_presence WHERE user_id = ?",
                               (int(user_id),)).fetchone()
        return float(row[0]) if row else None

    # --- 1. 토큰 필수 --------------------------------------------------------
    def test_ping_and_leave_require_token(self):
        for path in ("/api/presence/ping", "/api/presence/leave"):
            with self.subTest(path=path):
                response = self.client.post(path)
                self.assertEqual(response.status_code, 401)
                self.assertEqual((response.json().get("detail") or {}).get("code"),
                                 "paper_token_required")
        self.assertIsNone(self.stored_seen(1))

    # --- 2. 핑 → 접속자 목록 -------------------------------------------------
    def test_ping_marks_online_everywhere(self):
        user, headers = self.login()
        auction_store.get_account(user["id"], self.db_path)   # 경매 랭킹에 줄을 세운다
        response = self.ping(headers)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["user_id"], user["id"])
        self.assertEqual(body["online_count"], 1)
        self.assertEqual(body["window_sec"], 120)
        self.assertTrue(body["last_seen_at"])

        state = self.auction_state(headers)
        self.assertEqual(state["online_count"], 1)
        self.assertEqual([row["nickname"] for row in state["online_users"]], [user["nickname"]])
        self.assertFalse(state["online_users"][0]["is_admin"])
        mine = next(row for row in state["leaderboard"]["rows"] if row["user_id"] == user["id"])
        self.assertTrue(mine["is_online"])
        # 랭킹 캐시 안쪽에도 접속 수가 들어간다(캐시 밖에서 매번 다시 칠한다).
        self.assertIn("online_count", state["leaderboard"])

        board = self.leaderboard(headers)
        self.assertEqual(board["online_count"], 1)
        self.assertEqual(board["online_users"][0]["user_id"], user["id"])
        row = next(item for item in board["rows"] if item["user_id"] == user["id"])
        self.assertTrue(row["is_online"])

    # --- 3. 관리자 화면 ------------------------------------------------------
    def test_admin_users_show_is_online_and_last_seen(self):
        admin, admin_headers = self.login("현우")
        friend, friend_headers = self.login("민수")
        quiet = paper_auth.create_user("지수", "1234", self.db_path)   # 한 번도 접속 안 함
        self.ping(friend_headers)

        response = self.client.get("/api/paper/admin/users", headers=admin_headers)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        rows = {row["user_id"]: row for row in body["users"]}
        self.assertTrue(rows[friend["id"]]["is_online"])
        self.assertTrue(rows[friend["id"]]["last_seen_at"])
        # 관리자도 방금 이 요청을 보냈으니 접속 중이다.
        self.assertTrue(rows[admin["id"]]["is_online"])
        # 한 번도 접속하지 않은 유저는 오프라인이고 마지막 접속은 null이다.
        self.assertFalse(rows[quiet["id"]]["is_online"])
        self.assertIsNone(rows[quiet["id"]]["last_seen_at"])
        self.assertGreaterEqual(body["online_count"], 2)

    # --- 4. 오프라인 처리 ----------------------------------------------------
    def test_leave_removes_from_online_list(self):
        user, headers = self.login()
        self.ping(headers)
        self.assertTrue(self.stored_seen(user["id"]))
        response = self.client.post("/api/presence/leave", headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["online_count"], 0)
        self.assertIsNone(self.stored_seen(user["id"]))
        # 이후 요청을 보내지 않으면(탭을 닫은 상태) 오프라인 그대로다.
        self.assertEqual(presence.snapshot(self.db_path)["count"], 0)

    # --- 5. 2분 만료 ---------------------------------------------------------
    def test_two_minute_window_expires(self):
        user, headers = self.login()
        auction_store.get_account(user["id"], self.db_path)   # 경매 랭킹에 줄을 세운다
        now = time.time()
        presence.touch(user["id"], self.db_path, force=True, at=now - 121)
        state = self.auction_state(headers)   # 이 요청 자체가 마지막 활동을 갱신한다
        mine = next(row for row in state["leaderboard"]["rows"] if row["user_id"] == user["id"])
        self.assertTrue(mine["is_online"])    # 요청이 갱신했으므로 접속 중

        # 화면 요청 없이 121초 전 기록만 남으면 오프라인 — 관리자 화면에는 시각만 남는다.
        presence.leave(user["id"], self.db_path)
        presence.touch(user["id"], self.db_path, force=True, at=now - 121)
        snap = presence.snapshot(self.db_path, now=now)
        self.assertEqual(snap["count"], 0)
        self.assertFalse(snap["last_seen"][user["id"]]["is_online"])
        self.assertGreaterEqual(snap["last_seen"][user["id"]]["seconds_ago"], 120)
        # 다른 사람(관리자)이 관리자 페이지를 열어도 그 유저는 오프라인 + 마지막 접속 시각만 보인다.
        admin, admin_headers = self.login("현우")
        body = self.client.get("/api/paper/admin/users", headers=admin_headers).json()
        target = next(row for row in body["users"] if row["user_id"] == user["id"])
        self.assertFalse(target["is_online"])
        self.assertTrue(target["last_seen_at"])

    def test_boundary_120_seconds_is_still_online(self):
        user, _ = self.login()
        now = time.time()
        presence.touch(user["id"], self.db_path, force=True, at=now - 120)
        snap = presence.snapshot(self.db_path, now=now)
        self.assertEqual(snap["count"], 1)
        self.assertTrue(snap["last_seen"][user["id"]]["is_online"])
        presence.touch(user["id"], self.db_path, force=True, at=now - 121)
        snap = presence.snapshot(self.db_path, now=now)
        self.assertEqual(snap["count"], 0)

    # --- 6. 인증 요청도 갱신·15초 스로틀 ---------------------------------------
    def test_authenticated_request_touches_and_throttles(self):
        user, headers = self.login()
        self.leaderboard(headers)
        first = self.stored_seen(user["id"])
        self.assertTrue(first)                       # 랭킹 조회만으로 접속 기록이 생긴다
        time.sleep(0.05)
        self.leaderboard(headers)
        # 15초 안의 두 번째 요청은 쓰지 않는다(같은 값 그대로).
        self.assertEqual(self.stored_seen(user["id"]), first)
        # 핑은 스로틀을 무시하고 항상 새 시각으로 쓴다.
        self.ping(headers)
        self.assertGreater(self.stored_seen(user["id"]), first)

    # --- 7. 응답에 비밀값이 없다 ----------------------------------------------
    def test_presence_payload_has_no_secrets(self):
        user, headers = self.login()
        self.ping(headers)
        state = self.auction_state(headers)
        texts = [str(state["online_users"]), str(state["leaderboard"]["online_count"])
                 if "online_count" in state["leaderboard"] else ""]
        for text in texts:
            self.assertNotIn(str(user.get("_pin_hash") or "pbkdf2"), text)
            self.assertNotIn(headers[HEADER], text)
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT * FROM user_presence WHERE user_id = ?",
                               (user["id"],)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(len(row), 3)   # user_id · last_seen_at · updated_at 뿐


if __name__ == "__main__":   # pragma: no cover
    unittest.main()
