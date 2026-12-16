"""2026-12-16 전수 점검에서 고친 것의 회귀 테스트.

다루는 것
- A: 주식 질문 일일 한도의 IP 키가 **실제 클라이언트 IP**(X-Forwarded-For 마지막 값)를 쓴다 —
  예전에는 `request.client.host`(리버스 프록시 주소)라 모든 사용자가 한 키로 묶여, 한 사람이
  오늘 1회를 쓰면 다른 사람이 전부 429가 됐다.
- B: `POST /api/paper/run`(Gemini 비용 경로)에 IP별 분당 한도가 있다 — 미인증은 여전히 401.
- C: `GET /api/stock/{ticker}`는 티커 형식을 검사하고(야후 조회 전에 400) IP별 한도를 건다.
- D: SQL 컬럼명(식별자) 검사 — 내부 dict 키가 아닌 이름이 SQL 문자열에 들어가지 않는다.

실행: python -m pytest tests/test_audit_2026_12_16.py -q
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
import stock_ask  # noqa: E402
import stock_tools  # noqa: E402

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover - httpx 미설치
    TestClient = None

FOUND = {
    "found": True, "ticker": "005930.KS", "name": "삼성전자", "currency": "KRW",
    "price": 65400.0, "action": "관망", "score": 55, "summary": "요약",
    "reasons": ["r1"], "risks": ["k1"], "quant_score": 55.0,
    "indicators": {}, "financials": {}, "analysis_source": "fallback",
    "candidates": [], "as_of": "2026-12-16T14:00:00+09:00", "query": "삼성전자",
}


@unittest.skipIf(TestClient is None, "httpx 미설치")
class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path,
            "PAPER_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0",
            "ADMIN_PIN": "1234",
            "PAPER_TOKEN_SECRET": "audit-1216-secret",
            "ASK_RATE_PER_MIN": "10000",
            "RUN_RATE_PER_MIN": "10000",
            "STOCK_DETAIL_RATE_PER_MIN": "10000",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        import api
        self.api = api
        api._RATE_BUCKETS.clear()
        # 상태 캐시는 `db_path=None`이면 키가 "default::uN"이라 테스트끼리 섞인다 — 앞뒤로 비운다.
        paper_trading.clear_caches()
        self.addCleanup(paper_trading.clear_caches)
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        paper_auth._ADMIN_CACHE.clear()
        self.addCleanup(api._RATE_BUCKETS.clear)
        self.addCleanup(paper_auth.reset_attempts)
        self.client = TestClient(api.app)

    def friend(self, nickname, pin="1234"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token

    def ask(self, token=None, ip=None, query="삼성전자 지금 사도 돼?"):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if ip:
            headers["x-forwarded-for"] = ip
        return self.client.post("/api/stock/ask", json={"query": query}, headers=headers)

    def usage(self, key):
        return paper_store.daily_usage(paper_store.kst_today_str(), key, self.db_path)


# ---------------------------------------------------------------------------
# A. 주식 질문 일일 한도 — IP 키는 실제 클라이언트 IP
# ---------------------------------------------------------------------------


class AskQuotaIpTests(Base):
    def setUp(self):
        super().setUp()
        for patcher in (patch.object(self.api, "ASK_DAILY_LIMIT", 1),
                        patch.object(stock_ask, "answer", return_value=dict(FOUND))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_two_friends_on_different_ips_each_get_their_own_ask(self):
        _, token_a = self.friend("민수")
        _, token_b = self.friend("지영")
        first = self.ask(token_a, ip="203.0.113.7")
        self.assertEqual(first.status_code, 200, first.text)
        # 예전에는 ip:testclient(프록시 주소)가 공유돼 이 요청이 429였다.
        second = self.ask(token_b, ip="198.51.100.4")
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(self.usage("ip:203.0.113.7"), 1)
        self.assertEqual(self.usage("ip:198.51.100.4"), 1)

    def test_same_ip_second_ask_is_still_blocked(self):
        _, token_a = self.friend("민수")
        _, token_b = self.friend("지영")
        self.assertEqual(self.ask(token_a, ip="203.0.113.7").status_code, 200)
        blocked = self.ask(token_b, ip="203.0.113.7")   # 같은 IP에서 다른 계정
        self.assertEqual(blocked.status_code, 429, blocked.text)
        self.assertEqual(blocked.json()["detail"]["code"], "ask_daily_limit")

    def test_forwarded_chain_uses_the_last_hop(self):
        # 클라이언트가 앞자리를 임의로 넣어도 프록시가 붙인 마지막 값이 기준이다.
        response = self.ask(ip="1.1.1.1, 203.0.113.9")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.usage("ip:203.0.113.9"), 1)
        self.assertEqual(self.usage("ip:1.1.1.1"), 0)


# ---------------------------------------------------------------------------
# B. POST /api/paper/run — 비용 경로 레이트 리밋
# ---------------------------------------------------------------------------


class PaperRunRateLimitTests(Base):
    def test_run_endpoint_returns_429_over_the_limit(self):
        user = paper_auth.ensure_admin(self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        headers = {"X-Paper-User-Token": token}
        with patch.dict(os.environ, {"RUN_RATE_PER_MIN": "1"}):
            self.api._RATE_BUCKETS.clear()
            first = self.client.post("/api/paper/run", json={"market": "US", "force": True},
                                     headers=headers)
            self.assertNotEqual(first.status_code, 429, first.text)
            second = self.client.post("/api/paper/run", json={"market": "US", "force": True},
                                      headers=headers)
            self.assertEqual(second.status_code, 429, second.text)
            self.assertEqual(second.json()["detail"]["code"], "rate_limited")

    def test_run_without_token_is_401_not_429(self):
        with patch.dict(os.environ, {"RUN_RATE_PER_MIN": "1"}):
            self.api._RATE_BUCKETS.clear()
            for _ in range(3):
                response = self.client.post("/api/paper/run", json={"market": "US"})
                self.assertEqual(response.status_code, 401, response.text)


# ---------------------------------------------------------------------------
# C. GET /api/stock/{ticker} — 입력 검증·레이트 리밋
# ---------------------------------------------------------------------------


class StockDetailGuardTests(Base):
    def test_invalid_ticker_is_rejected_before_any_network_call(self):
        def boom(*_args, **_kwargs):   # 야후를 부르면 실패하게 만든다
            raise AssertionError("ticker 형식이 틀렸는데 야후를 조회했다")

        with patch.object(stock_tools, "get_history", side_effect=boom):
            for bad in ("a b", "$NVDA", "x" * 40):
                with self.subTest(ticker=bad):
                    response = self.client.get(f"/api/stock/{bad}")
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertEqual(response.json()["detail"]["code"], "invalid_ticker")
        # 경로 구분자가 섞인 요청은 라우터가 경로를 정리해 404로 끝난다(핸들러까지 오지 않는다).
        self.assertEqual(self.client.get("/api/stock/..%2f..%2fetc").status_code, 404)

    def test_valid_ticker_shape_still_passes(self):
        with patch.object(stock_tools, "get_history", return_value=None):
            response = self.client.get("/api/stock/005930.KS")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["ticker"], "005930.KS")

    def test_detail_endpoint_returns_429_over_the_limit(self):
        with patch.dict(os.environ, {"STOCK_DETAIL_RATE_PER_MIN": "1"}), \
                patch.object(stock_tools, "get_history", return_value=None):
            self.api._RATE_BUCKETS.clear()
            self.assertEqual(self.client.get("/api/stock/NVDA").status_code, 200)
            blocked = self.client.get("/api/stock/NVDA")
        self.assertEqual(blocked.status_code, 429, blocked.text)
        self.assertEqual(blocked.json()["detail"]["code"], "rate_limited")


# ---------------------------------------------------------------------------
# D. SQL 식별자(컬럼명) 검사
# ---------------------------------------------------------------------------


class SqlIdentifierTests(Base):
    def test_column_names_are_accepted(self):
        self.assertEqual(paper_store._columns({"a": 1, "b_2": 2}), "a, b_2")
        self.assertEqual(paper_store._assignments({"a": 1}), "a = ?")

    def test_suspicious_column_name_is_rejected(self):
        for bad in ("a; DROP TABLE paper_trades", "a = 1 --", "1bad", "", "a,b"):
            with self.subTest(name=bad):
                with self.assertRaises(ValueError):
                    paper_store._columns({bad: 1})
                with self.assertRaises(ValueError):
                    paper_store._assignments({bad: 1})

    def test_update_account_ignores_unknown_keys(self):
        before = paper_store.get_account("US")["cash_krw"]
        paper_store.update_account({"cash_krw = 1, initial_cash_krw": 0.0})
        self.assertEqual(paper_store.get_account("US")["cash_krw"], before)

    def test_insert_trade_rejects_injected_column_name(self):
        with paper_store._connection(self.db_path, write=True) as (conn, backend):
            with self.assertRaises(ValueError):
                paper_store._insert_trade(conn, backend,
                                          {"id": 1, "ticker; DROP TABLE paper_trades": 2})

    def test_trade_payload_path_still_works(self):
        trade = paper_store.record_trade({
            "account_id": 1, "ticker": "AAPL", "side": "BUY", "shares": 1.0,
            "price": 100.0, "amount_krw": 130_000.0, "fee_krw": 130.0,
            "market": "US", "currency": "USD", "name": "애플", "reason": "테스트",
            "fx_rate": 1300.0,
        }, db_path=self.db_path)
        self.assertIsNotNone(trade.get("id"))


if __name__ == "__main__":
    unittest.main()
