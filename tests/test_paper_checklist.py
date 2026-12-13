"""v2.30 — 📋 오늘 AI 추천 체크리스트.

다루는 것
1. AI 실행이 오늘 추천(매수·매도)을 계좌별로 남긴다 — 기준가·±1% 가이드가·사유·체결 id.
2. 추천이 없는 날도 빈 목록으로 정상 응답한다(신규·관망 계좌).
3. 체크만 하면 상태만 바뀌고, 실제 체결가를 넣으면 기존 수동 체결 로직으로 바로 반영된다.
4. 이미 체결된 매수는 `allow_trade_edit`가 켜진 계좌에서만 체결가를 고친다.
5. 체크 해제는 체결을 건드리지 않고 상태만 되돌린다.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import paper_store  # noqa: E402
import paper_trading  # noqa: E402


def kr(ticker, price=70_000.0, score=80.0, name=""):
    return {"ticker": ticker, "name": name or ticker, "currency": "KRW", "price": price,
            "quant_score": score, "signals": ["정배열일치"], "rsi14": 55.0, "trend": "정배열",
            "price_source": "naver_realtime"}


class ChecklistCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()

    def candidates(self, rows_by_market):
        def _fn(market, criteria, top_n=paper_trading.CANDIDATES_PER_MARKET):
            return list(rows_by_market.get(market) or [])
        return _fn

    def prices(self, mapping):
        def _fn(tickers):
            prices = {sym: mapping[sym] for sym in tickers if sym in mapping}
            return prices, {sym: "test" for sym in prices}
        return _fn

    def fx(self, rate=1300.0):
        return lambda: {"rate": rate, "source": "test"}

    def ai(self, payload):
        def _call(prompt):
            return json.dumps(payload, ensure_ascii=False)
        return _call

    def account(self, market="KR", user_id=paper_store.DEFAULT_USER_ID):
        accounts = paper_store.ensure_accounts(self.db_path, user_id)
        return next(acc for acc in accounts.values() if acc["market_scope"] == market)

    def buy_one(self):
        ai = self.ai({"sells": [], "buys": [
            {"ticker": "005930.KS", "amount_krw": 200_000, "reason": "정배열·거래량"}]})
        return paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": [kr("005930.KS", 70_000, name="삼성전자")]}),
            price_fn=self.prices({"005930.KS": 70_000}), fx_fn=self.fx())


class RecommendationRecordTests(ChecklistCase):
    def test_run_records_buy_with_guide_prices(self):
        result = self.buy_one()
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        body = paper_trading.checklist(market="KR")
        self.assertEqual(body["counts"]["total"], 1)
        item = body["items"][0]
        self.assertEqual(item["side"], "BUY")
        self.assertEqual(item["ticker"], "005930.KS")
        self.assertEqual(item["name"], "삼성전자")
        self.assertAlmostEqual(item["base_price"], 70_000.0, places=2)
        # KRX 호가 단위(7만 원대=100원)로 내림한 +1%·-1%.
        self.assertEqual(item["guide_high"], 70_700.0)
        self.assertEqual(item["guide_low"], 69_300.0)
        self.assertEqual(item["status"], "auto_filled")
        self.assertEqual(item["trade_id"], result["buys"][0]["id"])
        self.assertIn("정배열", item["reason"])

    def test_empty_day_returns_empty_list(self):
        body = paper_trading.checklist(market="US")
        self.assertEqual(body["items"], [])
        self.assertEqual(body["counts"]["total"], 0)

    def test_sell_recommendation_is_listed_first(self):
        # 먼저 삼성전자를 사고, 다음 실행에서 AI가 매도 추천.
        self.buy_one()
        ai = self.ai({"sells": [{"ticker": "005930.KS", "fraction": 0.5,
                                 "reason": "차익 실현"}], "buys": []})
        result = paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": [kr("005930.KS", 72_000)]}),
            price_fn=self.prices({"005930.KS": 72_000}), fx_fn=self.fx())
        self.assertEqual(len(result["sells"]), 1, result["skipped"])
        body = paper_trading.checklist(market="KR")
        self.assertEqual(body["items"][0]["side"], "SELL")
        self.assertEqual(body["items"][0]["ticker"], "005930.KS")
        self.assertAlmostEqual(body["items"][0]["shares"], result["sells"][0]["shares"], places=4)
        self.assertEqual(body["items"][1]["side"], "BUY")


class RecordChecklistTests(ChecklistCase):
    def test_check_only_marks_done_for_filled_recommendation(self):
        self.buy_one()
        body = paper_trading.record_checklist(market="KR", ticker="005930.KS", side="BUY")
        self.assertTrue(body["checked"])
        self.assertEqual(body["recommendation"]["status"], "done")
        self.assertTrue(body["recommendation"]["checked"])
        self.assertAlmostEqual(body["recommendation"]["actual_price"], 70_000.0, places=2)

    def test_check_with_price_edits_fill_when_allowed(self):
        self.buy_one()
        account = self.account("KR")
        paper_store.update_account({"allow_trade_edit": True}, self.db_path, account["id"])
        body = paper_trading.record_checklist(market="KR", ticker="005930.KS", side="BUY",
                                              price=69_850)
        self.assertEqual(body["recommendation"]["status"], "done")
        self.assertAlmostEqual(body["recommendation"]["actual_price"], 69_850.0, places=2)
        trade = body["trade"]
        self.assertIsNotNone(trade)
        self.assertAlmostEqual(trade["price"], 69_850.0, places=2)
        # 실제 체결 내역에도 새 단가가 반영된다(현금·평단 재계산).
        stored = paper_store.get_trade(trade["id"], self.db_path, account["id"])
        self.assertAlmostEqual(stored["price"], 69_850.0, places=2)

    def test_check_with_price_on_closed_edit_keeps_accounting(self):
        self.buy_one()
        body = paper_trading.record_checklist(market="KR", ticker="005930.KS", side="BUY",
                                              price=69_850)
        self.assertEqual(body["recommendation"]["status"], "done")
        self.assertAlmostEqual(body["recommendation"]["actual_price"], 69_850.0, places=2)
        trade = body["trade"]
        self.assertAlmostEqual(trade["price"], 70_000.0, places=2)  # 회계는 그대로
        self.assertIn("체결가 수정이 닫혀", body["message"])

    def test_unchecked_records_buy_at_actual_price(self):
        """AI가 사지 못한 추천(금액 부족)도 실제 체결가를 넣으면 직접 체결로 남는다."""
        account = self.account("KR")
        paper_store.update_account({"allow_min_one_share": True}, self.db_path, account["id"])
        ai = self.ai({"sells": [], "buys": [
            {"ticker": "005930.KS", "amount_krw": 50_000, "reason": "1주만"}]})
        # 1주 6만 원 → AI 실행은 보정으로 1주가 이미 체결되므로, '체결 없음' 상황을 만들기 위해
        # 추천만 기록하고 포지션·체결은 지운다.
        result = paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": [kr("005930.KS", 60_000, name="삼성전자")]}),
            price_fn=self.prices({"005930.KS": 60_000}), fx_fn=self.fx())
        self.assertEqual(len(result["buys"]), 1)
        paper_store.clear_positions(self.db_path, account["id"])
        paper_store.clear_trades(self.db_path, account["id"])
        rec = paper_trading.checklist(market="KR")["items"][0]
        paper_store.mark_recommendation("BUY", "005930.KS", rec["day"], account["id"],
                                        status="pending", trade_id=None, db_path=self.db_path)
        # trade_id를 지울 수는 없으므로 새 추천 날짜로 다시 기록한다.
        paper_store.record_recommendations([{
            "run_id": "x", "side": "BUY", "ticker": "005930.KS", "market": "KR",
            "name": "삼성전자", "currency": "KRW", "base_price": 60_000,
            "guide_high": 60_600, "guide_low": 59_400, "amount_krw": 60_000,
            "reason": "따라 사기", "status": "pending"}], "2026-01-02", account["id"], self.db_path)
        body = paper_trading.record_checklist(market="KR", ticker="005930.KS", side="BUY",
                                              price=61_000, day="2026-01-02")
        self.assertEqual(body["recommendation"]["status"], "done")
        self.assertAlmostEqual(body["recommendation"]["actual_price"], 61_000.0, places=2)
        self.assertIsNotNone(body["recommendation"]["trade_id"])
        positions = paper_store.list_positions(self.db_path, account["id"])
        self.assertEqual([row["ticker"] for row in positions], ["005930.KS"])

    def test_check_off_only_resets_status(self):
        self.buy_one()
        paper_trading.record_checklist(market="KR", ticker="005930.KS", side="BUY")
        body = paper_trading.record_checklist(market="KR", ticker="005930.KS", side="BUY",
                                              checked=False)
        self.assertFalse(body["checked"])
        self.assertEqual(body["recommendation"]["status"], "pending")
        self.assertEqual(len(paper_store.list_positions(self.db_path, 2)), 1)

    def test_unknown_ticker_is_404_shape(self):
        with self.assertRaises(paper_trading.OrderError) as ctx:
            paper_trading.record_checklist(market="KR", ticker="000000.KS", side="BUY")
        self.assertEqual(ctx.exception.code, "recommendation_not_found")
        self.assertEqual(ctx.exception.status, 404)

    def test_invalid_price_is_rejected(self):
        self.buy_one()
        with self.assertRaises(paper_trading.OrderError) as ctx:
            paper_trading.record_checklist(market="KR", ticker="005930.KS", side="BUY",
                                           price=-1)
        self.assertEqual(ctx.exception.code, "price_invalid")


if __name__ == "__main__":
    unittest.main()
