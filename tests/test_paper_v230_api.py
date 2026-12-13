"""v2.30 — 새 API 표면(체크리스트·승인 대기·안전 설정)의 HTTP 계약.

로그인 토큰 필수(401), 없는 항목은 404, 결과는 같은 계좌에만 반영되는지 확인한다.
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
except ImportError:  # pragma: no cover
    TestClient = None


def admin_headers(db_path=None):
    user = paper_auth.ensure_admin(db_path)
    token, _ = paper_auth.sign_token(user, db_path)
    return {"X-Paper-User-Token": token}


@unittest.skipIf(TestClient is None, "fastapi TestClient 없음")
class SafetyApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        import api
        self.api = api
        self.client = TestClient(api.app)
        self.client.headers.update(admin_headers(self.db_path))

    def test_checklist_requires_login(self):
        client = TestClient(self.api.app)
        self.assertEqual(client.get("/api/paper/checklist?market=KR").status_code, 401)

    def test_checklist_empty(self):
        response = self.client.get("/api/paper/checklist?market=KR")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["items"], [])
        self.assertEqual(body["market"], "KR")

    def test_checklist_save_unknown_ticker_is_404(self):
        response = self.client.post("/api/paper/checklist", json={
            "market": "KR", "ticker": "000000.KS", "side": "BUY", "price": 10_000})
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["detail"]["code"], "recommendation_not_found")

    def test_configure_saves_execution_mode_and_daily_limit(self):
        response = self.client.post("/api/paper/configure", json={
            "market": "KR", "execution_mode": "top3_approval", "daily_loss_limit_pct": 3})
        self.assertEqual(response.status_code, 200, response.text)
        account = response.json()["account"]
        self.assertEqual(account["execution_mode"], "top3_approval")
        self.assertAlmostEqual(account["daily_loss_limit_pct"], 3.0, places=2)
        status = self.client.get("/api/paper/status?market=KR").json()
        self.assertEqual(status["safety"]["execution_mode"], "top3_approval")
        self.assertAlmostEqual(status["safety"]["daily_loss"]["limit_pct"], 3.0, places=2)

    def test_configure_rejects_bad_execution_mode(self):
        response = self.client.post("/api/paper/configure", json={
            "market": "KR", "execution_mode": "robot"})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"]["code"], "execution_mode_invalid")

    def test_approvals_empty_and_unknown_id(self):
        response = self.client.get("/api/paper/approvals?market=KR")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["items"], [])
        missing = self.client.post("/api/paper/approvals/9999/approve?market=KR")
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["detail"]["code"], "approval_not_found")

    def test_approval_belongs_to_its_account_only(self):
        accounts = paper_store.ensure_accounts(self.db_path, paper_store.DEFAULT_USER_ID)
        kr_account = next(acc for acc in accounts.values() if acc["market_scope"] == "KR")
        created = paper_store.create_pending_approvals([
            {"side": "BUY", "ticker": "005930.KS", "market": "KR", "name": "삼성전자",
             "currency": "KRW", "base_price": 70_000, "amount_krw": 100_000, "reason": "x"}],
            paper_store.kst_today_str(), kr_account["id"],
            paper_store.DEFAULT_USER_ID, self.db_path)
        approval_id = created[0]["id"]
        # 미국 계좌(market=US)로 승인을 시도하면 그 계좌의 항목이 아니므로 404.
        response = self.client.post(f"/api/paper/approvals/{approval_id}/approve?market=US")
        self.assertEqual(response.status_code, 404, response.text)
        # 한국 계좌로는 건너뛰기가 된다.
        skipped = self.client.post(f"/api/paper/approvals/{approval_id}/skip?market=KR")
        self.assertEqual(skipped.status_code, 200, skipped.text)
        self.assertEqual(skipped.json()["approval"]["status"], "skipped")


@unittest.skipIf(TestClient is None, "fastapi TestClient 없음")
class LeaderboardApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        import api
        self.api = api

    def test_leaderboard_includes_history_and_summary_keys(self):
        client = TestClient(self.api.app)
        client.headers.update(admin_headers(self.db_path))
        response = client.get("/api/paper/leaderboard")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIn("weekly_top", body)
        self.assertIn("best_stock", body)
        for row in body["rows"]:
            self.assertIn("history", row)
            self.assertIn("weekly_return_pct", row)


if __name__ == "__main__":
    unittest.main()
