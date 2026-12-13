"""섹터 분산 제한 — 같은 업종 2종목·총자산 40% 상한(v2.28).

다루는 것
1. `_sector_of`: 후보 행 → 기억 → (조회 허용 시) 출처, 모르면 `Unknown`
2. `_sector_usage`: 보유 포지션의 섹터별 종목 수·평가금액
3. `run()`: 같은 섹터 2종목이 있으면 세 번째 매수를 건너뛴다
4. `run()`: 섹터 비중 40% 상한에 걸리면 매수 금액을 남은 여유로 줄인다
5. `run()`: 섹터를 모르는 종목(`Unknown`)은 제한하지 않는다
6. `run()`: 소액 1주 보정(`allow_min_one_share`) 계좌도 섹터 판정에 끼어도 그대로 동작한다

실행: python -m pytest tests/test_paper_sector_limit.py -q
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


def us(ticker, price=100.0, score=80.0, sector=None):
    row = {"ticker": ticker, "name": ticker, "currency": "USD", "price": price,
           "quant_score": score, "signals": ["정배열일치"], "rsi14": 55.0,
           "trend": "정배열", "price_source": "test"}
    if sector:
        row["sector"] = sector
    return row


def kr(ticker, price=70000.0, score=80.0, sector=None):
    row = {"ticker": ticker, "name": ticker, "currency": "KRW", "price": price,
           "quant_score": score, "signals": ["정배열일치"], "rsi14": 55.0,
           "trend": "정배열", "price_source": "test"}
    if sector:
        row["sector"] = sector
    return row


class SectorHelperTests(unittest.TestCase):
    def setUp(self):
        paper_trading._SECTOR_MEMORY.clear()
        self.addCleanup(paper_trading._SECTOR_MEMORY.clear)

    def test_row_sector_wins_and_is_remembered(self):
        self.assertEqual(paper_trading._sector_of("AAPL", {"sector": "Technology"}),
                         "Information Technology")   # GICS 표기로 통일
        self.assertEqual(paper_trading._SECTOR_MEMORY.get("AAPL"), "Information Technology")
        self.assertEqual(paper_trading._sector_of("AAPL"), "Information Technology")

    def test_unknown_when_nothing_and_lookup_off(self):
        self.assertEqual(paper_trading._sector_of("ZZZZ", {"sector": "N/A"}, lookup=False),
                         paper_trading.UNKNOWN_SECTOR)

    def test_usage_counts_positions_and_values(self):
        positions = [{"ticker": "AAPL"}, {"ticker": "MSFT"}, {"ticker": "JPM"}]
        paper_trading._SECTOR_MEMORY.update({"AAPL": "Information Technology",
                                             "MSFT": "Information Technology",
                                             "JPM": "Financials"})
        views = {"positions": [
            {"ticker": "AAPL", "market_value_krw": 100_000.0},
            {"ticker": "MSFT", "market_value_krw": 50_000.0},
            {"ticker": "JPM", "market_value_krw": 70_000.0},
        ]}
        usage = paper_trading._sector_usage(positions, views, lookup=False)
        self.assertEqual(usage["Information Technology"]["count"], 2)
        self.assertEqual(usage["Information Technology"]["value_krw"], 150_000.0)
        self.assertEqual(usage["Financials"]["count"], 1)

    def test_unknown_positions_are_not_counted(self):
        usage = paper_trading._sector_usage([{"ticker": "ZZZZ"}], None, lookup=False)
        self.assertEqual(usage, {})


class SectorRunTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_trading._SECTOR_MEMORY.clear()
        self.addCleanup(paper_trading.clear_caches)
        self.addCleanup(paper_trading._SECTOR_MEMORY.clear)

    def candidates(self, rows):
        def _fn(market, criteria, top_n=paper_trading.CANDIDATES_PER_MARKET):
            return list(rows)
        return _fn

    def prices(self, mapping):
        def _fn(tickers):
            found = {sym: mapping[sym] for sym in tickers if sym in mapping}
            return found, {sym: "test" for sym in found}
        return _fn

    def ai(self, payload):
        return lambda prompt: json.dumps(payload, ensure_ascii=False)

    def run_us(self, rows, buys, prices, market="US", **kwargs):
        return paper_trading.run(
            market=market, force=True,
            ai_call=self.ai({"sells": [], "buys": buys}),
            candidate_fn=self.candidates(rows), price_fn=self.prices(prices),
            fx_fn=lambda: {"rate": 1300.0, "source": "test"},
            regime_fn=lambda scope: __import__("market_regime").neutral(scope, reason="test"),
            **kwargs)

    def test_third_stock_in_same_sector_is_skipped(self):
        paper_store.add_position("AAPL", "US", "USD", 5.0, 100.0, 1300.0, 650_000.0,
                                 account_id=1)
        paper_store.add_position("MSFT", "US", "USD", 5.0, 100.0, 1300.0, 650_000.0,
                                 account_id=1)
        paper_store.update_account({"cash_krw": 700_000}, account_id=1)
        rows = [us("AAPL", 100, sector="Information Technology"),
                us("MSFT", 100, sector="Information Technology"),
                us("NVDA", 100, sector="Information Technology"),
                us("JPM", 100, sector="Financials")]
        result = self.run_us(rows, [{"ticker": "NVDA", "amount_krw": 100_000,
                                     "reason": "정배열 상승"},
                                    {"ticker": "JPM", "amount_krw": 100_000,
                                     "reason": "저평가"}],
                             {"AAPL": 100, "MSFT": 100, "NVDA": 100, "JPM": 100})
        tickers = [trade["ticker"] for trade in result["buys"]]
        self.assertIn("JPM", tickers)
        self.assertNotIn("NVDA", tickers)
        reasons = {row["ticker"]: row["reason"] for row in result["skipped"]}
        self.assertIn("섹터 분산", reasons.get("NVDA", ""))
        self.assertIn("Information Technology", reasons.get("NVDA", ""))

    def test_sector_weight_cap_shrinks_amount(self):
        # 총자산 100만 원 중 IT 35만 원 → 남은 섹터 여유 5만 원.
        paper_store.add_position("AAPL", "US", "USD", 350_000.0 / (100.0 * 1300.0),
                                 100.0, 1300.0, 350_000.0, account_id=1)
        paper_store.update_account({"cash_krw": 650_000}, account_id=1)
        rows = [us("AAPL", 100, sector="Information Technology"),
                us("NVDA", 100, sector="Information Technology")]
        result = self.run_us(rows, [{"ticker": "NVDA", "amount_krw": 200_000,
                                     "reason": "정배열 상승"}],
                             {"AAPL": 100, "NVDA": 100})
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertLessEqual(result["buys"][0]["settle_krw"], 50_000.0 + 1)

    def test_unknown_sector_is_not_blocked(self):
        rows = [us("AAA", 100), us("BBB", 100), us("CCC", 100)]
        result = self.run_us(rows, [{"ticker": "AAA", "amount_krw": 100_000, "reason": "a"},
                                    {"ticker": "BBB", "amount_krw": 100_000, "reason": "b"},
                                    {"ticker": "CCC", "amount_krw": 100_000, "reason": "c"}],
                             {"AAA": 100, "BBB": 100, "CCC": 100})
        self.assertEqual(len(result["buys"]), 3, result["skipped"])
        self.assertFalse(any("섹터 분산" in row["reason"] for row in result["skipped"]))

    def test_min_one_share_account_still_buys_one_share(self):
        paper_trading.admin_set_seed(user_id=1, market="KR", seed_krw=200_000, reset=True)
        paper_trading.admin_account_settings(user_id=1, market="KR", allow_min_one_share=True)
        rows = [kr("005930.KS", 60_000, sector="전기전자"),
                kr("000660.KS", 130_000, sector="전기전자")]
        result = self.run_us(rows, [{"ticker": "005930.KS", "amount_krw": 20_000,
                                     "reason": "정배열 상승"}],
                             {"005930.KS": 60_000}, market="KR")
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertEqual(result["buys"][0]["shares"], 1.0)


if __name__ == "__main__":
    unittest.main()
