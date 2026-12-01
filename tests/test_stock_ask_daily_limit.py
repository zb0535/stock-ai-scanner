"""주식 질문(`POST /api/stock/ask`) 일일 1회 제한 테스트 (v2.15).

- 관리자(role == admin) 토큰은 하루 제한 면제(연속 2회 200).
- 일반 사용자 토큰·비로그인은 KST 날짜 기준 하루 1회 → 2번째는 429 `ask_daily_limit`.
- 종목을 못 찾은 404·입력 오류 400은 오늘 횟수를 쓰지 않는다.
- 카운트는 DB(`ask_daily_usage`)에 남아 서버가 재시작해도 유지된다.

실행: python -m pytest tests/test_stock_ask_daily_limit.py -q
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
import stock_ask  # noqa: E402

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - httpx 미설치
    TestClient = None

FOUND = {
    "found": True, "ticker": "005930.KS", "name": "삼성전자", "currency": "KRW",
    "price": 65400.0, "action": "관망", "score": 55, "summary": "요약",
    "reasons": ["r1", "r2"], "risks": ["k1"], "quant_score": 55.0,
    "indicators": {}, "financials": {}, "analysis_source": "fallback",
    "candidates": [], "as_of": "2026-12-01T14:00:00+09:00", "query": "삼성전자",
}


@unittest.skipIf(TestClient is None, "httpx 미설치")
class DailyLimitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path,
            "PAPER_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0",
            "PAPER_TOKEN_SECRET": "ask-daily-limit-secret",
            "ASK_RATE_PER_MIN": "1000",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        paper_auth._ADMIN_CACHE.clear()
        self.addCleanup(paper_auth.reset_attempts)
        self.addCleanup(paper_auth._ADMIN_CACHE.clear)
        import api
        self.api = api
        self.client = TestClient(api.app)
        limit_patch = patch.object(api, "ASK_DAILY_LIMIT", 1)
        limit_patch.start()
        self.addCleanup(limit_patch.stop)
        self.answer_patch = patch.object(stock_ask, "answer", return_value=dict(FOUND))
        self.answer_patch.start()
        self.addCleanup(self.answer_patch.stop)

    # --- 토큰 -----------------------------------------------------------------
    def admin_token(self) -> str:
        user = paper_auth.ensure_admin(self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return token

    def friend(self, nickname="민수", pin="1234"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token

    def ask(self, token=None, query="삼성전자 지금 사도 돼?"):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.client.post("/api/stock/ask", json={"query": query}, headers=headers)

    # --- 1. 관리자 --------------------------------------------------------------
    def test_admin_is_exempt(self):
        token = self.admin_token()
        for attempt in (1, 2, 3):
            with self.subTest(attempt=attempt):
                response = self.ask(token)
                self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(paper_store.daily_usage(paper_store.kst_today_str(),
                                                 f"user:{paper_store.DEFAULT_USER_ID}",
                                                 self.db_path), 0)

    # --- 2. 일반 사용자 ----------------------------------------------------------
    def test_friend_gets_one_ask_per_day(self):
        user, token = self.friend()
        first = self.ask(token)
        self.assertEqual(first.status_code, 200, first.text)
        second = self.ask(token)
        self.assertEqual(second.status_code, 429, second.text)
        detail = second.json()["detail"]
        self.assertEqual(detail["code"], "ask_daily_limit")
        self.assertIn("하루 1회", detail["message"])
        self.assertEqual(paper_store.daily_usage(paper_store.kst_today_str(),
                                                 f"user:{user['id']}", self.db_path), 1)

    def test_not_found_does_not_spend_the_daily_ask(self):
        _, token = self.friend()
        with patch.object(stock_ask, "answer",
                          return_value={"found": False, "query": "???",
                                        "reason": "ticker_not_found", "candidates": []}):
            missing = self.ask(token, "없는종목")
        self.assertEqual(missing.status_code, 404, missing.text)
        ok = self.ask(token)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.answer_patch.stop()
        self.answer_patch.start()

    def test_bad_input_does_not_spend_the_daily_ask(self):
        _, token = self.friend()
        empty = self.ask(token, "   ")
        self.assertEqual(empty.status_code, 400, empty.text)
        self.assertEqual(self.ask(token).status_code, 200)

    def test_failure_does_not_spend_the_daily_ask(self):
        _, token = self.friend()
        with patch.object(stock_ask, "answer", side_effect=RuntimeError("boom")):
            failed = self.ask(token)
        self.assertEqual(failed.status_code, 503, failed.text)
        self.assertEqual(self.ask(token).status_code, 200)

    def test_anonymous_gets_one_ask_per_day(self):
        first = self.ask()
        self.assertEqual(first.status_code, 200, first.text)
        second = self.ask()
        self.assertEqual(second.status_code, 429, second.text)
        self.assertEqual(second.json()["detail"]["code"], "ask_daily_limit")
        self.assertEqual(paper_store.daily_usage(paper_store.kst_today_str(),
                                                 "ip:testclient", self.db_path), 1)

    def test_invalid_token_is_treated_as_anonymous(self):
        response = self.ask("not-a-real-token")
        self.assertEqual(response.status_code, 200, response.text)
        second = self.ask()   # 같은 IP → 이미 오늘 1회 씀
        self.assertEqual(second.status_code, 429)

    def test_limit_is_persisted_in_the_database(self):
        """서버가 재시작(새 TestClient)해도 오늘 사용 횟수가 남는다."""
        _, token = self.friend()
        self.assertEqual(self.ask(token).status_code, 200)
        fresh = TestClient(self.api.app)
        response = fresh.post("/api/stock/ask", json={"query": "삼성전자"},
                              headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(response.status_code, 429, response.text)

    def test_different_day_is_allowed_again(self):
        _, token = self.friend()
        self.assertEqual(self.ask(token).status_code, 200)
        with patch.object(paper_store, "kst_today_str", return_value="2099-01-02"):
            self.assertEqual(self.ask(token).status_code, 200)


class UsageStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_claim_blocks_second_time_and_release_restores(self):
        day = "2026-12-01"
        keys = ["user:7", "ip:1.2.3.4"]
        allowed, blocked = paper_store.claim_daily_usage(day, keys, 1, self.db_path)
        self.assertTrue(allowed)
        self.assertIsNone(blocked)
        self.assertEqual(paper_store.daily_usage(day, "user:7", self.db_path), 1)
        self.assertEqual(paper_store.daily_usage(day, "ip:1.2.3.4", self.db_path), 1)
        allowed, blocked = paper_store.claim_daily_usage(day, keys, 1, self.db_path)
        self.assertFalse(allowed)
        self.assertIn(blocked, keys)
        paper_store.release_daily_usage(day, keys, self.db_path)
        self.assertEqual(paper_store.daily_usage(day, "user:7", self.db_path), 0)
        allowed, _ = paper_store.claim_daily_usage(day, keys, 1, self.db_path)
        self.assertTrue(allowed)

    def test_release_never_goes_negative(self):
        day = "2026-12-01"
        paper_store.release_daily_usage(day, ["ip:9.9.9.9"], self.db_path)
        self.assertEqual(paper_store.daily_usage(day, "ip:9.9.9.9", self.db_path), 0)

    def test_days_are_separate(self):
        self.assertTrue(paper_store.claim_daily_usage("2026-12-01", ["ip:x"], 1, self.db_path)[0])
        self.assertTrue(paper_store.claim_daily_usage("2026-12-02", ["ip:x"], 1, self.db_path)[0])


if __name__ == "__main__":
    unittest.main()
