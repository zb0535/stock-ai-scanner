"""정적 분석(2026-11-30)에서 확정한 결함의 수정 회귀 테스트.

다루는 것
- F2: `fx_fn()`이 falsy를 돌려줘도 `DEFAULT_USD_KRW`(오타) NameError 없이 기본 환율로 돈다
- F5: `configure(reset=True)`는 매매 실행 락을 잡고 초기화한다(실행과 겹치지 않는다)
- F1: `ADMIN_PIN` 미설정 상태에서 인터넷 첫 로그인으로 관리자(PIN 없는 user 1)를 선점할 수 없다
- F4: 공개 헬스체크(`GET /`)의 `errors_recent`에 내부 예외 문구·경로가 실리지 않는다
- F3: `/api/screen`·`/api/performance/track`의 IP별 레이트 리밋(429)

실행: python -m pytest tests/test_hardening.py -q
"""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import api  # noqa: E402
import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

SEED = 1_000_000.0


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path,
            "PAPER_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0",
            "ADMIN_PIN": "",              # 이 테스트 묶음은 \"ADMIN_PIN 미설정\" 상황을 본다
            "PAPER_TOKEN_SECRET": "hardening-test-secret",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        paper_auth._ADMIN_CACHE.clear()
        api._RATE_BUCKETS.clear()
        self.addCleanup(paper_trading.clear_caches)
        self.addCleanup(paper_auth.reset_attempts)

    def admin_headers(self):
        user = paper_auth.ensure_admin()
        token, _ = paper_auth.sign_token(user)
        return {"X-Paper-User-Token": token}


# ---------------------------------------------------------------------------
# F2. 환율 폴백 오타(NameError)
# ---------------------------------------------------------------------------


class FxFallbackTests(Base):
    def test_run_uses_default_rate_when_fx_fn_returns_none(self):
        result = paper_trading.run(
            market="US", force=True, ai_call=lambda prompt: json.dumps({"buys": []}),
            price_fn=lambda tickers: ({}, {}), candidate_fn=lambda market, criteria: [],
            fx_fn=lambda: None)
        self.assertTrue(result.get("ok"))
        self.assertNotIn("error", result)
        # 실패한 실행이면 실패 카운터가 남는다 — 정상 완료라 계좌에 하루 1회 기록만 남는다.
        account = paper_store.get_account("US")
        self.assertEqual(account["cash_krw"], SEED)
        self.assertEqual(paper_store.list_positions(account_id=1), [])

    def test_default_fx_constant_name_exists(self):
        self.assertAlmostEqual(paper_trading.DEFAULT_USD_KRW, 1350.0, places=1)


# ---------------------------------------------------------------------------
# F5. 초기화는 매매 실행과 겹치지 않는다
# ---------------------------------------------------------------------------


class ResetLockTests(Base):
    def test_reset_waits_for_a_running_trade(self):
        paper_store.add_position("AAPL", "US", "USD", 1.5, 100.0, 1300.0, 195_000.0, account_id=1)
        acquired = paper_trading._RUN_LOCK.acquire(blocking=False)
        self.assertTrue(acquired)
        box = {}

        def do_reset():
            try:
                box["out"] = paper_trading.configure(account="US", initial_cash_krw=500_000,
                                                     reset=True)
            except Exception as exc:            # pragma: no cover - 실패면 아래서 드러난다
                box["error"] = exc

        worker = threading.Thread(target=do_reset, daemon=True)
        worker.start()
        try:
            time.sleep(0.4)
            # 실행 락을 쥐고 있는 동안에는 초기화가 시작되지 않아야 한다(반쪽 리셋 방지).
            self.assertTrue(worker.is_alive(), "실행 중인데 초기화가 끼어들었다")
            self.assertEqual(len(paper_store.list_positions(account_id=1)), 1)
            self.assertNotEqual(paper_store.get_account("US")["cash_krw"], 500_000)
        finally:
            paper_trading._RUN_LOCK.release()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("error", box)
        self.assertTrue(box["out"]["reset"])
        # 락이 풀린 뒤에는 깨끗하게 초기화돼 있다(포지션·체결 없음, 현금=시드).
        self.assertEqual(paper_store.list_positions(account_id=1), [])
        self.assertEqual(paper_store.get_account("US")["cash_krw"], 500_000)

    def test_reset_reports_run_in_progress_instead_of_waiting_forever(self):
        acquired = paper_trading._RUN_LOCK.acquire(blocking=False)
        self.assertTrue(acquired)
        try:
            with patch.object(paper_trading, "_RESET_LOCK_WAIT_SEC", 0.05), \
                    self.assertRaises(ValueError) as ctx:
                paper_trading.configure(account="US", reset=True, initial_cash_krw=SEED)
        finally:
            paper_trading._RUN_LOCK.release()
        self.assertEqual(str(ctx.exception), "run_in_progress")


# ---------------------------------------------------------------------------
# F1. 관리자 계정 선점 방어
# ---------------------------------------------------------------------------


class AdminClaimTests(Base):
    def test_authenticate_without_bootstrap_refuses_to_claim_pinless_admin(self):
        paper_auth.ensure_admin()      # PIN 없는 관리자 행
        with self.assertRaises(paper_auth.AuthError) as ctx:
            paper_auth.authenticate("현우", "0000", admin_bootstrap=False)
        self.assertEqual(ctx.exception.code, "admin_pin_required")
        # 그 계정에 PIN이 심기지 않았다(공격자가 PIN을 정하지 못한다).
        self.assertFalse(paper_auth.get_user(1)["has_pin"])

    def test_ensure_admin_applies_admin_pin_to_existing_pinless_row(self):
        paper_auth.ensure_admin()
        self.assertFalse(paper_auth.get_user(1)["has_pin"])
        paper_auth._ADMIN_CACHE.clear()
        with patch.dict(os.environ, {"ADMIN_PIN": "2468"}):
            admin = paper_auth.ensure_admin()
        self.assertTrue(admin["has_pin"])
        user, _ = paper_auth.authenticate("현우", "2468")
        self.assertEqual(user["id"], 1)
        with self.assertRaises(paper_auth.AuthError):
            paper_auth.authenticate("현우", "0000")

    @unittest.skipIf(TestClient is None, "httpx 미설치")
    def test_http_login_cannot_claim_pinless_admin_from_outside(self):
        client = TestClient(api.app)          # 기본 클라이언트 host = "testclient"(외부와 동일 취급)
        response = client.post("/api/paper/auth", json={"nickname": "현우", "pin": "0000"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()["detail"]["code"], "admin_pin_required")
        self.assertFalse(paper_auth.get_user(1)["has_pin"])
        # 다시 시도해도 마찬가지 — 첫 로그인 선점 경로가 없다.
        again = client.post("/api/paper/auth", json={"nickname": "현우", "pin": "1234"})
        self.assertEqual(again.status_code, 403)

    @unittest.skipIf(TestClient is None, "httpx 미설치")
    def test_http_login_still_creates_friend_accounts(self):
        client = TestClient(api.app)
        response = client.post("/api/paper/auth", json={"nickname": "민수", "pin": "1234"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["created"])
        self.assertFalse(body["user"]["is_admin"])

    @unittest.skipIf(TestClient is None, "httpx 미설치")
    def test_admin_login_works_when_admin_pin_is_configured(self):
        with patch.dict(os.environ, {"ADMIN_PIN": "2468"}):
            paper_auth._ADMIN_CACHE.clear()
            paper_auth.ensure_admin()
            client = TestClient(api.app)
            good = client.post("/api/paper/auth", json={"nickname": "현우", "pin": "2468"})
            bad = client.post("/api/paper/auth", json={"nickname": "현우", "pin": "1111"})
        self.assertEqual(good.status_code, 200, good.text)
        self.assertTrue(good.json()["user"]["is_admin"])
        self.assertEqual(bad.status_code, 401)


# ---------------------------------------------------------------------------
# F4. 공개 헬스체크의 오류 노출
# ---------------------------------------------------------------------------


class HealthErrorTests(Base):
    @unittest.skipIf(TestClient is None, "httpx 미설치")
    def test_public_health_does_not_leak_error_messages_or_paths(self):
        api._record_error("abcd1234", "GET /api/secret",
                          RuntimeError("postgresql://user:pw@db.internal:5432/prod 실패"))
        body = TestClient(api.app).get("/").json()
        self.assertIsInstance(body["errors_recent"], list)
        entry = body["errors_recent"][0]
        self.assertEqual(entry["error_id"], "abcd1234")
        self.assertEqual(entry["type"], "RuntimeError")
        self.assertNotIn("message", entry)
        self.assertNotIn("path", entry)
        text = json.dumps(body, ensure_ascii=False)
        self.assertNotIn("postgresql://", text)
        self.assertNotIn("db.internal", text)
        # 서버 내부(로그·진단)에는 원문이 남아 있어야 한다 — 공개만 막는 것이다.
        self.assertIn("postgresql://", api.recent_errors()[0]["message"])
        api._ERRORS_RECENT.clear()


# ---------------------------------------------------------------------------
# F3. 레이트 리밋
# ---------------------------------------------------------------------------


class RateLimitTests(Base):
    def test_limiter_blocks_after_the_limit_within_a_minute(self):
        self.assertFalse(api._rate_limited("test:1.2.3.4", 2))
        self.assertFalse(api._rate_limited("test:1.2.3.4", 2))
        self.assertTrue(api._rate_limited("test:1.2.3.4", 2))
        # 다른 IP는 따로 센다.
        self.assertFalse(api._rate_limited("test:5.6.7.8", 2))
        # 한도 0 이하는 끄기(진단용).
        self.assertFalse(api._rate_limited("test:1.2.3.4", 0))

    def test_client_key_prefers_last_forwarded_address(self):
        class FakeClient:
            host = "10.0.0.1"

        class FakeRequest:
            client = FakeClient()
            headers: dict = {"x-forwarded-for": "1.1.1.1, 203.0.113.9"}

        self.assertEqual(api._client_key(FakeRequest()), "203.0.113.9")
        FakeRequest.headers = {}
        self.assertEqual(api._client_key(FakeRequest()), "10.0.0.1")

    @unittest.skipIf(TestClient is None, "httpx 미설치")
    def test_track_endpoint_returns_429_over_the_limit(self):
        # 추적은 로그인 세션이 필요하다(2026-12-01) — 관리자 토큰을 붙여 한도만 본다.
        env = patch.dict(os.environ, {"PAPER_TOKEN_SECRET": "hardening-rate-secret"})
        env.start()
        self.addCleanup(env.stop)
        token, _ = paper_auth.sign_token({"id": 1, "nickname": "현우", "is_admin": True})
        client = TestClient(api.app, headers={"X-Paper-User-Token": token})
        with patch.dict(os.environ, {"TRACK_RATE_PER_MIN": "2"}):
            api._RATE_BUCKETS.clear()
            statuses = [client.post("/api/performance/track",
                                    json={"ticker": "AAPL", "entry_price": 100.0}).status_code
                        for _ in range(3)]
            self.assertEqual(statuses[:2], [200, 200], statuses)
            self.assertEqual(statuses[2], 429)
            response = client.post("/api/performance/track",
                                   json={"ticker": "MSFT", "entry_price": 100.0})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["detail"]["code"], "rate_limited")


if __name__ == "__main__":
    unittest.main()
