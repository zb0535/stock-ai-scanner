"""AI 매매 복기 — 승률·매도 유형·매수 신호별 성과(v2.28).

다루는 것
1. 표본이 0건이어도 깨지지 않는다(`closed: 0`, 비율은 null — 0%와 다르다)
2. 매도 사유 분류(손절·분할 익절·트레일링·AI·수동)
3. 매수 사유의 신호 키워드·quant 구간 추출
4. 매도 건과 직전 매수 사유 짝짓기, 손익률·승률·실현손익 합계
5. 분할 매도 두 건이 같은 매수 사유에 붙는다
6. `run()`으로 실제 매수·매도한 뒤 `review()`가 그 거래를 센다

실행: python -m pytest tests/test_paper_review.py -q
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import paper_review  # noqa: E402
import paper_trading  # noqa: E402


def buy(ticker, reason="정배열 상승", day="2026-12-01", amount=100_000.0):
    return {"side": "BUY", "ticker": ticker, "name": ticker, "market": "US",
            "trade_date": day, "reason": reason, "amount_krw": amount,
            "fee_krw": 150.0, "realized_pnl_krw": None}


def sell(ticker, reason="AI 매도 판단: 차트 이탈", day="2026-12-05",
         amount=110_000.0, fee=165.0, realized=10_000.0):
    return {"side": "SELL", "ticker": ticker, "name": ticker, "market": "US",
            "trade_date": day, "reason": reason, "amount_krw": amount,
            "fee_krw": fee, "realized_pnl_krw": realized}


class EmptyReviewTests(unittest.TestCase):
    def test_empty_is_zero_not_error(self):
        stats = paper_review.build_review([])
        self.assertEqual(stats["overall"]["closed"], 0)
        self.assertIsNone(stats["overall"]["win_rate_pct"])
        self.assertIsNone(stats["overall"]["avg_return_pct"])
        self.assertEqual(stats["overall"]["realized_pnl_krw"], 0.0)
        self.assertIsNone(stats["overall"]["best"])
        self.assertEqual(stats["recent"], [])
        self.assertEqual(stats["unmatched_sells"], 0)
        # 신호 표는 항상 모든 신호를 0건으로 들고 있다 — 화면이 표본 수를 정확히 쓴다.
        self.assertTrue(all(row["count"] == 0 for row in stats["by_signal"]))
        self.assertTrue(any(row["key"] == "quant_high" for row in stats["by_signal"]))

    def test_only_buys_is_empty(self):
        stats = paper_review.build_review([buy("AAPL")])
        self.assertEqual(stats["overall"]["closed"], 0)
        self.assertEqual(stats["counts"]["trades"], 1)


class ClassifyTests(unittest.TestCase):
    def test_sell_kinds(self):
        cases = {
            "손절 기준(-5%) 도달 — 수수료·세금 반영 순손익 -5.2%": "stop_loss",
            "1차 분할 익절 기준(+7%) 도달 — 순수익률 7.1%, 보유의 50% 매도": "partial_tp",
            "트레일링 스탑 — 고점 9.0%에서 -4%p 내려온 5.0%": "trailing",
            "AI 매도 판단: 차트 이탈": "ai",
            "AI 판단 매도": "ai",
            "[수동 매도]": "manual",
            "": "other",
        }
        for reason, expected in cases.items():
            self.assertEqual(paper_review.sell_kind(reason)[0], expected, reason)

    def test_signals_from_reason(self):
        keys = paper_review.signals_of(
            "[후보 10종목 중 2위 · quant 88] 정배열·거래량 급증, RSI 42, 갭 상승")
        for expected in ("ma_align", "volume", "rsi", "gap", "quant_high", "rank_top"):
            self.assertIn(expected, keys)
        self.assertNotIn("percentile", keys)

    def test_quant_bands(self):
        self.assertEqual(paper_review.quant_band("quant 92")[0], "quant_high")
        self.assertEqual(paper_review.quant_band("quant 70")[0], "quant_mid")
        self.assertEqual(paper_review.quant_band("quant 55")[0], "quant_low")
        self.assertIsNone(paper_review.quant_band("정배열"))

    def test_candidate_rank(self):
        self.assertEqual(paper_review.candidate_rank_of("[후보 10종목 중 3위 · quant 80] x"),
                         (3, 10))
        self.assertEqual(paper_review.candidate_rank_of("정배열"), (None, None))


class BuildReviewTests(unittest.TestCase):
    def test_single_winner_is_counted(self):
        trades = [buy("AAPL", "[후보 10종목 중 2위 · quant 88] 정배열 상승"),
                  sell("AAPL", "AI 매도 판단: 차트 이탈")]
        stats = paper_review.build_review(trades)
        overall = stats["overall"]
        self.assertEqual(overall["closed"], 1)
        self.assertEqual(overall["wins"], 1)
        self.assertEqual(overall["win_rate_pct"], 100.0)
        self.assertEqual(overall["realized_pnl_krw"], 10_000.0)
        # 원가 = 110,000 - 165 - 10,000 = 99,835 → 손익률 10.02%
        self.assertAlmostEqual(overall["avg_return_pct"], 10.02, places=2)
        self.assertEqual(stats["recent"][0]["ticker"], "AAPL")
        self.assertIn("정배열", stats["recent"][0]["buy_reason"])
        ai_row = next(row for row in stats["by_sell_reason"] if row["key"] == "ai")
        self.assertEqual(ai_row["count"], 1)
        self.assertEqual(ai_row["win_rate_pct"], 100.0)
        signal = next(row for row in stats["by_signal"] if row["key"] == "ma_align")
        self.assertEqual(signal["count"], 1)
        self.assertEqual(signal["realized_pnl_krw"], 10_000.0)

    def test_loser_and_mixed_win_rate(self):
        trades = [buy("AAPL"), sell("AAPL", "AI 매도 판단: 이탈", realized=10_000.0),
                  buy("MSFT", "거래량 급증"), sell("MSFT", "손절 기준(-5%) 도달",
                                                 realized=-5_000.0)]
        stats = paper_review.build_review(trades)
        overall = stats["overall"]
        self.assertEqual(overall["closed"], 2)
        self.assertEqual(overall["wins"], 1)
        self.assertEqual(overall["win_rate_pct"], 50.0)
        self.assertEqual(overall["realized_pnl_krw"], 5_000.0)
        stop = next(row for row in stats["by_sell_reason"] if row["key"] == "stop_loss")
        self.assertEqual(stop["count"], 1)
        self.assertEqual(stop["wins"], 0)
        self.assertEqual(buy("MSFT")["ticker"], "MSFT")
        vol = next(row for row in stats["by_signal"] if row["key"] == "volume")
        self.assertEqual(vol["count"], 1)
        self.assertEqual(vol["win_rate_pct"], 0.0)

    def test_partial_sells_share_one_buy_reason(self):
        trades = [buy("AAPL", "[후보 10종목 중 1위 · quant 90] 정배열"),
                  sell("AAPL", "1차 분할 익절 기준(+7%) 도달", amount=60_000.0,
                       fee=117.0, realized=6_000.0),
                  sell("AAPL", "트레일링 스탑 — 고점 9%에서 -4%p", day="2026-12-08",
                       amount=60_000.0, fee=117.0, realized=5_000.0)]
        stats = paper_review.build_review(trades)
        self.assertEqual(stats["overall"]["closed"], 2)
        self.assertEqual(stats["unmatched_sells"], 0)
        self.assertTrue(all(row["buy_reason"].endswith("정배열")
                            for row in stats["recent"]), stats["recent"])
        kinds = {row["key"]: row["count"] for row in stats["by_sell_reason"]}
        self.assertEqual(kinds["partial_tp"], 1)
        self.assertEqual(kinds["trailing"], 1)

    def test_sell_without_buy_is_unmatched(self):
        stats = paper_review.build_review([sell("TSLA")])
        self.assertEqual(stats["overall"]["closed"], 1)
        self.assertEqual(stats["unmatched_sells"], 1)
        self.assertEqual(stats["recent"][0]["buy_reason"], "")

    def test_dividend_rows_are_ignored(self):
        trades = [buy("AAPL"), {"side": "DIVIDEND", "ticker": "AAPL", "amount_krw": 500.0,
                                "fee_krw": 75.0, "realized_pnl_krw": None}]
        stats = paper_review.build_review(trades)
        self.assertEqual(stats["overall"]["closed"], 0)


class ReviewServiceTests(unittest.TestCase):
    """`run()`으로 실제 체결한 뒤 `review()`가 그 거래를 세는지."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        self.addCleanup(paper_trading.clear_caches)

    def candidates(self, rows):
        def _fn(market, criteria, top_n=paper_trading.CANDIDATES_PER_MARKET):
            return list(rows)
        return _fn

    def prices(self, mapping):
        def _fn(tickers):
            found = {sym: mapping[sym] for sym in tickers if sym in mapping}
            return found, {sym: "test" for sym in found}
        return _fn

    def test_review_after_real_buy_and_sell(self):
        row = {"ticker": "AAPL", "name": "Apple", "currency": "USD", "price": 100.0,
               "quant_score": 88.0, "signals": ["정배열일치"], "sector": "Information Technology"}
        paper_trading.run(
            market="US", force=True,
            ai_call=lambda prompt: json.dumps({"sells": [], "buys": [
                {"ticker": "AAPL", "amount_krw": 300_000, "reason": "정배열 상승"}]}),
            candidate_fn=self.candidates([row]), price_fn=self.prices({"AAPL": 100}),
            fx_fn=lambda: {"rate": 1300.0, "source": "test"})
        paper_trading.run(
            market="US", force=True,
            ai_call=lambda prompt: json.dumps({"sells": [
                {"ticker": "AAPL", "fraction": 1.0, "reason": "차트 이탈"}], "buys": []}),
            candidate_fn=self.candidates([row]), price_fn=self.prices({"AAPL": 110}),
            fx_fn=lambda: {"rate": 1300.0, "source": "test"})
        report = paper_trading.review(market="US")
        overall = report["review"]["overall"]
        self.assertEqual(report["market"], "US")
        self.assertEqual(overall["closed"], 1)
        self.assertEqual(overall["wins"], 1)
        self.assertEqual(overall["win_rate_pct"], 100.0)
        self.assertGreater(overall["realized_pnl_krw"], 0)
        self.assertEqual(report["review"]["recent"][0]["sell_label"], "AI 매도")
        self.assertIn("정배열", report["review"]["recent"][0]["buy_reason"])
        signal = next(row for row in report["review"]["by_signal"] if row["key"] == "quant_high")
        self.assertEqual(signal["count"], 1)

    def test_review_of_untouched_account_is_empty(self):
        report = paper_trading.review(market="KR")
        self.assertEqual(report["review"]["overall"]["closed"], 0)
        self.assertIsNone(report["review"]["overall"]["win_rate_pct"])


if __name__ == "__main__":
    unittest.main()
