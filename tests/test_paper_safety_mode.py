"""v2.30 — ⚙️ 실계좌 대비 안전장치: 실행 모드(Top 3 승인) · 하루 최대 손실 한도.

다루는 것
1. 계좌 설정(`execution_mode`·`daily_loss_limit_pct`) 저장·검증, `/status`의 `safety`.
2. `top3_approval` 모드에서 자동 실행은 **체결하지 않고** 최대 3건을 승인 대기로 남긴다.
3. 승인은 그 시점의 현재가로 모의 체결하고 대기 목록에서 닫는다(중복 승인 차단).
4. 건너뛰기는 체결 없이 닫고 오늘 추천 체크리스트에도 표시한다.
5. 하루 최대 손실 한도에 닿으면 그날 신규 매수만 차단하고 매도는 막지 않는다.
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import paper_store  # noqa: E402
import paper_trading  # noqa: E402


def kr(ticker, price=70_000.0, score=80.0, name=""):
    return {"ticker": ticker, "name": name or ticker, "currency": "KRW", "price": price,
            "quant_score": score, "signals": ["정배열일치"], "rsi14": 55.0, "trend": "정배열",
            "price_source": "naver_realtime"}


class SafetyCase(unittest.TestCase):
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
        def _table(tickers):
            prices = {sym: mapping[sym] for sym in tickers if sym in mapping}
            return prices, {sym: "test" for sym in prices}
        return _table

    def fx(self, rate=1300.0):
        return lambda: {"rate": rate, "source": "test"}

    def ai(self, payload):
        def _call(prompt):
            return json.dumps(payload, ensure_ascii=False)
        return _call

    def account(self, market="KR"):
        accounts = paper_store.ensure_accounts(self.db_path, paper_store.DEFAULT_USER_ID)
        return next(acc for acc in accounts.values() if acc["market_scope"] == market)


class ConfigureTests(SafetyCase):
    def test_execution_mode_and_daily_limit_are_saved(self):
        paper_trading.configure(account="KR", execution_mode="top3_approval",
                                daily_loss_limit_pct=3.0)
        account = self.account("KR")
        self.assertEqual(account["execution_mode"], "top3_approval")
        self.assertEqual(account["execution_mode_label"], "Top 3 추천 승인")
        self.assertAlmostEqual(account["daily_loss_limit_pct"], 3.0, places=2)

    def test_auto_is_default(self):
        account = self.account("US")
        self.assertEqual(account["execution_mode"], "auto")
        self.assertEqual(account["daily_loss_limit_pct"], 0.0)

    def test_invalid_execution_mode_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            paper_trading.configure(account="KR", execution_mode="robot")
        self.assertEqual(str(ctx.exception), "execution_mode_invalid")

    def test_daily_limit_range_is_enforced(self):
        for value in (-1, 51, "abc"):
            with self.assertRaises(ValueError) as ctx:
                paper_trading.configure(account="KR", daily_loss_limit_pct=value)
            self.assertEqual(str(ctx.exception), "daily_loss_limit_invalid")

    def test_status_exposes_safety_block(self):
        paper_trading.configure(account="KR", execution_mode="top3_approval",
                                daily_loss_limit_pct=2.5)
        status = paper_trading.status(market="KR", use_cache=False,
                                      price_fn=self.prices({}), fx_fn=self.fx())
        self.assertEqual(status["account"]["execution_mode"], "top3_approval")
        safety = status["safety"]
        self.assertEqual(safety["execution_mode"], "top3_approval")
        self.assertAlmostEqual(safety["daily_loss"]["limit_pct"], 2.5, places=2)
        self.assertFalse(safety["blocked"])
        self.assertEqual(safety["pending_approvals"], 0)


class ApprovalModeTests(SafetyCase):
    def _run_approval(self, ai_payload, candidates_rows, price_map):
        paper_trading.configure(account="KR", execution_mode="top3_approval")
        return paper_trading.run(
            market="KR", force=True, ai_call=self.ai(ai_payload),
            candidate_fn=self.candidates({"KR": candidates_rows}),
            price_fn=self.prices(price_map), fx_fn=self.fx())

    def test_run_saves_pending_instead_of_filling(self):
        result = self._run_approval(
            {"sells": [], "buys": [
                {"ticker": "005930.KS", "amount_krw": 200_000, "reason": "정배열"},
                {"ticker": "000660.KS", "amount_krw": 150_000, "reason": "거래량"}]},
            [kr("005930.KS", 70_000, name="삼성전자"), kr("000660.KS", 150_000, name="SK하이닉스")],
            {"005930.KS": 70_000, "000660.KS": 150_000})
        self.assertTrue(result["approval_mode"])
        self.assertEqual(result["buys"], [])
        self.assertEqual(paper_store.list_positions(self.db_path, 2), [])
        approvals = paper_store.list_pending_approvals(2, self.db_path)
        self.assertEqual(len(approvals), 2)
        first = approvals[0]
        self.assertEqual(first["side"], "BUY")
        self.assertEqual(first["ticker"], "005930.KS")
        self.assertAlmostEqual(first["base_price"], 70_000.0, places=2)
        self.assertAlmostEqual(first["amount_krw"], 200_000.0, places=2)
        self.assertIn("정배열", first["reason"])
        # 오늘 추천 체크리스트에도 pending으로 남는다.
        checklist = paper_trading.checklist(market="KR")
        self.assertEqual(checklist["counts"]["pending"], 2)
        # 상태의 승인 대기 수도 맞는다.
        status = paper_trading.status(market="KR", use_cache=False,
                                      price_fn=self.prices({"005930.KS": 70_000}),
                                      fx_fn=self.fx())
        self.assertEqual(status["safety"]["pending_approvals"], 2)

    def test_approval_caps_at_three_candidates(self):
        rows = [kr(f"00000{i}.KS", 50_000) for i in range(1, 5)]
        ai = {"sells": [], "buys": [{"ticker": row["ticker"], "amount_krw": 100_000,
                                     "reason": "상위"} for row in rows]}
        result = self._run_approval(ai, rows, {row["ticker"]: 50_000 for row in rows})
        self.assertEqual(len(result["approvals"]), 3)
        self.assertEqual(len(paper_store.list_pending_approvals(2, self.db_path)), 3)
        skipped = [row["reason"] for row in result["skipped"]]
        self.assertTrue(any("Top 3" in reason for reason in skipped), skipped)

    def test_approve_executes_at_current_price(self):
        self._run_approval(
            {"sells": [], "buys": [{"ticker": "005930.KS", "amount_krw": 200_000,
                                    "reason": "정배열"}]},
            [kr("005930.KS", 70_000, name="삼성전자")], {"005930.KS": 70_000})
        approval = paper_store.list_pending_approvals(2, self.db_path)[0]
        result = paper_trading.approve_pending(
            approval["id"], market="KR", price_fn=self.prices({"005930.KS": 68_500}),
            fx_fn=self.fx())
        self.assertEqual(result["approval"]["status"], "approved")
        self.assertIsNotNone(result["approval"]["trade_id"])
        self.assertAlmostEqual(result["trade"]["price"], 68_500.0, places=2)
        positions = paper_store.list_positions(self.db_path, 2)
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["ticker"], "005930.KS")
        self.assertEqual(paper_store.list_pending_approvals(2, self.db_path), [])
        # 오늘 추천 체크리스트에도 체결로 반영된다.
        item = paper_trading.checklist(market="KR")["items"][0]
        self.assertEqual(item["status"], "done")
        self.assertAlmostEqual(item["actual_price"], 68_500.0, places=2)

    def test_approve_twice_is_rejected(self):
        self._run_approval(
            {"sells": [], "buys": [{"ticker": "005930.KS", "amount_krw": 200_000,
                                    "reason": "정배열"}]},
            [kr("005930.KS", 70_000)], {"005930.KS": 70_000})
        approval = paper_store.list_pending_approvals(2, self.db_path)[0]
        paper_trading.approve_pending(approval["id"], market="KR",
                                      price_fn=self.prices({"005930.KS": 70_000}),
                                      fx_fn=self.fx())
        with self.assertRaises(paper_trading.OrderError) as ctx:
            paper_trading.approve_pending(approval["id"], market="KR",
                                          price_fn=self.prices({"005930.KS": 70_000}),
                                          fx_fn=self.fx())
        self.assertEqual(ctx.exception.code, "approval_not_pending")

    def test_skip_closes_without_filling(self):
        self._run_approval(
            {"sells": [], "buys": [{"ticker": "005930.KS", "amount_krw": 200_000,
                                    "reason": "정배열"}]},
            [kr("005930.KS", 70_000)], {"005930.KS": 70_000})
        approval = paper_store.list_pending_approvals(2, self.db_path)[0]
        result = paper_trading.skip_pending(approval["id"], market="KR")
        self.assertEqual(result["approval"]["status"], "skipped")
        self.assertEqual(paper_store.list_positions(self.db_path, 2), [])
        self.assertEqual(paper_trading.checklist(market="KR")["items"][0]["status"], "skipped")

    def test_auto_mode_still_fills_immediately(self):
        ai = self.ai({"sells": [], "buys": [{"ticker": "005930.KS", "amount_krw": 200_000,
                                             "reason": "정배열"}]})
        result = paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": [kr("005930.KS", 70_000)]}),
            price_fn=self.prices({"005930.KS": 70_000}), fx_fn=self.fx())
        self.assertFalse(result["approval_mode"])
        self.assertEqual(len(result["buys"]), 1)
        self.assertEqual(paper_store.list_pending_approvals(2, self.db_path), [])


class DailyLossLimitTests(SafetyCase):
    def _seed_yesterday(self, value=1_000_000.0):
        yesterday = (paper_store.history_store.kst_today() - timedelta(days=1)).isoformat()
        paper_store.record_equity(yesterday, value, 0.0, value, 0.0, self.db_path, 2)

    def test_limit_blocks_new_buys(self):
        account = self.account("KR")
        self._seed_yesterday(1_000_000.0)
        # 현금 950,000 → 오늘 시작 대비 -5% (한도 3% 초과).
        paper_store.update_account({"daily_loss_limit_pct": 3.0, "cash_krw": 950_000.0},
                                   self.db_path, account["id"])
        ai = self.ai({"sells": [], "buys": [{"ticker": "005930.KS", "amount_krw": 200_000,
                                             "reason": "정배열"}]})
        result = paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": [kr("005930.KS", 70_000)]}),
            price_fn=self.prices({"005930.KS": 70_000}), fx_fn=self.fx())
        self.assertTrue(result["daily_loss"]["triggered"])
        self.assertEqual(result["daily_loss"]["reason"], "daily_loss_triggered")
        self.assertEqual(result["buys"], [])
        self.assertTrue(any("손실 한도" in note for note in result["notes"]), result["notes"])

    def test_no_limit_keeps_trading(self):
        account = self.account("KR")
        self._seed_yesterday(1_000_000.0)
        paper_store.update_account({"cash_krw": 950_000.0}, self.db_path, account["id"])
        ai = self.ai({"sells": [], "buys": [{"ticker": "005930.KS", "amount_krw": 200_000,
                                             "reason": "정배열"}]})
        result = paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": [kr("005930.KS", 70_000)]}),
            price_fn=self.prices({"005930.KS": 70_000}), fx_fn=self.fx())
        self.assertFalse(result["daily_loss"]["enabled"])
        self.assertEqual(len(result["buys"]), 1)

    def test_limit_does_not_block_sells(self):
        account = self.account("KR")
        paper_store.add_position("005930.KS", "KR", "KRW", 3.0, 70_000.0, 1.0, 210_000.0,
                                 name="삼성전자", db_path=self.db_path, account_id=account["id"])
        self._seed_yesterday(1_000_000.0)
        paper_store.update_account({"daily_loss_limit_pct": 3.0,
                                    "cash_krw": 700_000.0}, self.db_path, account["id"])
        ai = self.ai({"sells": [{"ticker": "005930.KS", "fraction": 1.0,
                                 "reason": "손절"}], "buys": []})
        result = paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": []}),
            price_fn=self.prices({"005930.KS": 60_000}), fx_fn=self.fx())
        self.assertTrue(result["daily_loss"]["triggered"])
        self.assertEqual(len(result["sells"]), 1, result["skipped"])

    def test_status_reports_blocked(self):
        account = self.account("KR")
        self._seed_yesterday(1_000_000.0)
        paper_store.update_account({"daily_loss_limit_pct": 3.0, "cash_krw": 900_000.0},
                                   self.db_path, account["id"])
        status = paper_trading.status(market="KR", use_cache=False,
                                      price_fn=self.prices({}), fx_fn=self.fx())
        safety = status["safety"]
        self.assertTrue(safety["blocked"])
        self.assertEqual(safety["blocked_reason"], "daily_loss_triggered")
        self.assertAlmostEqual(safety["daily_loss"]["change_pct"], -10.0, places=2)


if __name__ == "__main__":
    unittest.main()
