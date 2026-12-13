"""매수 순위·매수/매도 사유가 거래 내역·알림에 남는지(v2.27).

다루는 것
1. `candidate_rank`: quant_score 내림차순 순위(1부터)·전체 후보 수
2. `buy_reason_with_rank`: `[후보 10종목 중 2위 · quant 88] …` 꼴
3. AI 매수 체결의 `reason`에 순위 + AI 사유가 함께 저장된다
4. 정량 폴백 매수의 `reason`에도 순위가 붙고 "정량 점수" 문구는 유지된다
5. AI 매도 `reason`은 `AI 매도 판단: …`, 규칙 매도는 규칙 문구(손절·분할 익절·트레일링)
6. FCM 체결 알림 본문·data에 사유가 붙는다(사유가 없으면 기존 문구 그대로)
7. 가격 안내 알림(단건)에도 사유가 붙는다

실행: python -m pytest tests/test_paper_trade_reasons.py -q
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import fcm  # noqa: E402
import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402


def us(ticker, price=100.0, score=80.0, name=""):
    return {"ticker": ticker, "name": name or ticker, "currency": "USD", "price": price,
            "quant_score": score, "signals": ["정배열일치"], "rsi14": 55.0, "trend": "정배열",
            "price_source": "finnhub_quote"}


def kr(ticker, price=70000.0, score=80.0, name=""):
    return {"ticker": ticker, "name": name or ticker, "currency": "KRW", "price": price,
            "quant_score": score, "signals": ["정배열일치"], "rsi14": 55.0, "trend": "정배열",
            "price_source": "naver_realtime"}


class RankHelperTests(unittest.TestCase):
    def test_rank_follows_quant_score_not_list_order(self):
        rows = [us("AAA", 100, 70), us("BBB", 100, 95), us("CCC", 100, 80)]
        self.assertEqual(paper_trading.candidate_rank(rows, "BBB"), (1, 3))
        self.assertEqual(paper_trading.candidate_rank(rows, "CCC"), (2, 3))
        self.assertEqual(paper_trading.candidate_rank(rows, "AAA"), (3, 3))

    def test_missing_ticker_or_empty_pool(self):
        self.assertEqual(paper_trading.candidate_rank([us("AAA")], "ZZZ"), (None, 1))
        self.assertEqual(paper_trading.candidate_rank([], "AAA"), (None, 0))

    def test_reason_text_has_rank_and_score(self):
        text = paper_trading.buy_reason_with_rank("정배열 상승", 2, 10, 88.4)
        self.assertTrue(text.startswith("[후보 10종목 중 2위 · quant 88.4]"), text)
        self.assertTrue(text.endswith("정배열 상승"))

    def test_reason_without_rank_is_unchanged(self):
        self.assertEqual(paper_trading.buy_reason_with_rank("정배열 상승", None, 0), "정배열 상승")


class TradeReasonTests(unittest.TestCase):
    """실제 `run()`을 돌려 체결 `reason`이 저장·응답에 남는지 본다."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()

    def tearDown(self):
        paper_trading.clear_caches()

    def candidates(self, rows_by_market):
        def _fn(market, criteria, top_n=paper_trading.CANDIDATES_PER_MARKET):
            return list(rows_by_market.get(market) or [])
        return _fn

    def prices(self, mapping):
        def _fn(tickers):
            found = {sym: mapping[sym] for sym in tickers if sym in mapping}
            return found, {sym: "test" for sym in found}
        return _fn

    def fx(self, rate=1300.0):
        return lambda: {"rate": rate, "source": "test"}

    def ai(self, payload):
        return lambda prompt: json.dumps(payload, ensure_ascii=False)

    def test_ai_buy_reason_carries_candidate_rank(self):
        result = paper_trading.run(
            market="US", force=True,
            ai_call=self.ai({"sells": [], "buys": [
                {"ticker": "MSFT", "amount_krw": 300_000, "reason": "실적 성장·거래량 급증"}]}),
            candidate_fn=self.candidates({"US": [us("AAPL", 100, 92), us("MSFT", 200, 88)]}),
            price_fn=self.prices({"AAPL": 100, "MSFT": 200}), fx_fn=self.fx())
        self.assertEqual(len(result["buys"]), 1)
        reason = result["buys"][0]["reason"]
        self.assertIn("[후보 2종목 중 2위", reason)
        self.assertIn("실적 성장·거래량 급증", reason)
        self.assertEqual(paper_store.recent_trades(account_id=1)[0]["reason"], reason)

    def test_quant_fallback_reason_keeps_wording_and_rank(self):
        result = paper_trading.run(
            market="US", force=True, ai_call=self.ai("not json at all"),
            candidate_fn=self.candidates({"US": [us("NVDA", 500, 91), us("AAPL", 200, 88)]}),
            price_fn=self.prices({"NVDA": 500, "AAPL": 200}), fx_fn=self.fx())
        self.assertEqual(result["ai_source"], "quant")
        reasons = [row["reason"] for row in result["buys"]]
        self.assertTrue(any("정량 점수" in reason for reason in reasons), reasons)
        self.assertTrue(all("[후보 2종목 중" in reason for reason in reasons), reasons)

    def test_ai_sell_reason_is_labelled(self):
        paper_store.add_position("AAPL", "US", "USD", 10.0, 100.0, 1300.0, 1_300_000.0,
                                 account_id=1)
        paper_store.update_account({"cash_krw": 8_700_000}, account_id=1)
        result = paper_trading.run(
            market="US", force=True,
            ai_call=self.ai({"sells": [{"ticker": "AAPL", "fraction": 0.5,
                                        "reason": "차트 이탈·비중 축소"}], "buys": []}),
            candidate_fn=self.candidates({"US": []}),
            price_fn=self.prices({"AAPL": 110}), fx_fn=self.fx())
        reason = result["sells"][0]["reason"]
        self.assertTrue(reason.startswith("AI 매도 판단: "), reason)
        self.assertIn("차트 이탈·비중 축소", reason)

    def test_rule_sell_keeps_its_own_reason(self):
        paper_store.add_position("AAPL", "US", "USD", 10.0, 100.0, 1300.0, 1_300_000.0,
                                 account_id=1)
        paper_store.update_account({"cash_krw": 8_700_000}, account_id=1)
        result = paper_trading.run(
            market="US", force=True, ai_call=self.ai({"sells": [], "buys": []}),
            candidate_fn=self.candidates({"US": []}),
            price_fn=self.prices({"AAPL": 90}), fx_fn=self.fx())
        reason = result["sells"][0]["reason"]
        self.assertIn("손절 기준", reason)
        self.assertFalse(reason.startswith("AI 매도 판단"))


class FcmReasonTests(unittest.TestCase):
    def test_single_buy_body_includes_reason(self):
        trade = {"ticker": "AAPL", "name": "애플", "side": "BUY", "market": "US", "shares": 1.0,
                 "amount_krw": 200_000.0, "fee_krw": 300.0, "realized_pnl_krw": None,
                 "reason": "[후보 10종목 중 2위 · quant 88] 실적 성장"}
        message = fcm.build_fill_message([], [trade])
        self.assertTrue(message["body"].endswith("\n[후보 10종목 중 2위 · quant 88] 실적 성장"))
        self.assertEqual(message["data"]["reason"], "[후보 10종목 중 2위 · quant 88] 실적 성장")

    def test_single_sell_body_includes_reason(self):
        trade = {"ticker": "AAPL", "name": "애플", "side": "SELL", "market": "US", "shares": 1.0,
                 "amount_krw": 300_000.0, "fee_krw": 450.0, "realized_pnl_krw": 10_000.0,
                 "reason": "손절 기준(-5%) 도달 — 수수료·세금 반영 순손익 -5.1%"}
        message = fcm.build_fill_message([trade], [])
        self.assertIn("순손익 +₩10,000", message["body"])
        self.assertIn("손절 기준(-5%)", message["body"])

    def test_bodies_without_reason_are_unchanged(self):
        trade = {"ticker": "086280.KS", "name": "현대글로비스", "side": "BUY", "market": "KR",
                 "shares": 1.0, "amount_krw": 201_470.0, "fee_krw": 30.0,
                 "realized_pnl_krw": None}
        message = fcm.build_fill_message([], [trade])
        self.assertEqual(message["body"], "한국 계좌 · 1주 · ₩201,470 (수수료 ₩30)")
        self.assertNotIn("reason", message["data"])

    def test_multi_trade_body_lists_reasons(self):
        buys = [
            {"ticker": "AAPL", "name": "애플", "side": "BUY", "market": "US", "shares": 1.0,
             "amount_krw": 200_000.0, "fee_krw": 300.0, "realized_pnl_krw": None,
             "reason": "[후보 10종목 중 1위] 정배열"},
            {"ticker": "MSFT", "name": "마이크로소프트", "side": "BUY", "market": "US",
             "shares": 1.0, "amount_krw": 100_000.0, "fee_krw": 150.0, "realized_pnl_krw": None,
             "reason": "[후보 10종목 중 3위] 저평가"},
        ]
        message = fcm.build_fill_message([], buys)
        self.assertIn("· 애플 매수 — [후보 10종목 중 1위] 정배열", message["body"])
        self.assertIn("· 마이크로소프트 매수 — [후보 10종목 중 3위] 저평가", message["body"])

    def test_price_alert_single_order_shows_reason(self):
        order = {"ticker": "005930.KS", "name": "삼성전자", "side": "BUY", "market": "KR",
                 "currency": "KRW", "price": 72_000.0,
                 "reason": "[후보 10종목 중 4위] 반도체 업황 회복"}
        message = fcm.build_price_alert_message([order], "KR")
        self.assertIn("삼성전자를 72,000원", message["body"])
        self.assertIn("[후보 10종목 중 4위]", message["body"])


if __name__ == "__main__":
    unittest.main()
