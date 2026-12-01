"""최근 6개월 실측 확률·기댓값 엔진(`prob_stats`) + 모의투자 매수 필터 테스트.

다루는 것
1. 계산 — 상승/하락/횡보 합성 일봉의 prob_up·prob_down·-10% 꼬리·기대값·6개월 백분위
2. 경계 — 20거래일 미만·빈 데이터·High/Low 없음 → None(예외 없음)
3. 같은 날 +5%/-5%를 모두 건드리면 손절(하락) 먼저로 보수적으로 센다
4. `stock_tools.get_history` 재사용(analyze_ticker) — 조회 실패에도 안전
5. 모의투자 — 기대값 마이너스 + 6개월 상위 90% 후보는 매수 건너뜀(skipped 사유), 그 밖은 매수
6. 프롬프트·후보 요약에 실측 확률이 실제로 실린다

실행: python -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import paper_store  # noqa: E402
import paper_trading  # noqa: E402
import prob_stats  # noqa: E402
import stock_ask  # noqa: E402


def frame(closes, highs=None, lows=None):
    index = pd.bdate_range(end="2026-12-01", periods=len(closes))
    return pd.DataFrame({
        "Close": closes,
        "High": highs if highs is not None else [c * 1.005 for c in closes],
        "Low": lows if lows is not None else [c * 0.995 for c in closes],
    }, index=index)


def rising(days: int = 130, start: float = 100.0, step: float = 0.01):
    return [start * (1 + step) ** i for i in range(days)]


def falling(days: int = 130, start: float = 100.0, step: float = 0.01):
    return [start * (1 - step) ** i for i in range(days)]


class ProbabilityMathTests(unittest.TestCase):
    def test_rising_market_is_all_up(self):
        result = prob_stats.analyze(frame(rising()))
        self.assertEqual(result["prob_up_5_first_10d"], 100.0)
        self.assertEqual(result["prob_down_5_first_10d"], 0.0)
        self.assertEqual(result["prob_down_10_10d"], 0.0)
        self.assertEqual(result["expected_value_10d_pct"], round(prob_stats.UP_WIN_PCT, 2))
        self.assertEqual(result["price_percentile_6m"], 100.0)
        self.assertGreater(result["samples"], 100)

    def test_falling_market_is_all_down(self):
        result = prob_stats.analyze(frame(falling()))
        self.assertEqual(result["prob_up_5_first_10d"], 0.0)
        self.assertEqual(result["prob_down_5_first_10d"], 100.0)
        self.assertEqual(result["prob_down_10_10d"], 100.0)
        self.assertEqual(result["expected_value_10d_pct"], -round(prob_stats.DOWN_LOSS_PCT, 2))
        self.assertLess(result["price_percentile_6m"], 2.0)   # 6개월 최저가 부근

    def test_expected_value_uses_round_trip_fee(self):
        # p_up 50% / p_down 50% 가정한 합성: 값 자체는 (p_up×4.75 − p_down×5.25) 공식이어야 한다.
        result = prob_stats.analyze(frame(rising()))
        expected = (result["prob_up_5_first_10d"] / 100 * prob_stats.UP_WIN_PCT
                    - result["prob_down_5_first_10d"] / 100 * prob_stats.DOWN_LOSS_PCT)
        self.assertAlmostEqual(result["expected_value_10d_pct"], round(expected, 2), places=2)
        self.assertEqual(prob_stats.UP_WIN_PCT, 4.75)
        self.assertEqual(prob_stats.DOWN_LOSS_PCT, 5.25)

    def test_flat_market_has_no_signal(self):
        result = prob_stats.analyze(frame([100.0] * 60))
        self.assertEqual(result["prob_up_5_first_10d"], 0.0)
        self.assertEqual(result["prob_down_5_first_10d"], 0.0)
        self.assertEqual(result["expected_value_10d_pct"], 0.0)
        self.assertEqual(result["price_percentile_6m"], 100.0)   # 모든 종가가 현재가와 같다

    def test_same_day_both_targets_counts_as_down_first(self):
        closes = [100.0] * 30
        highs = [100.5] * 30
        lows = [99.5] * 30
        highs[5] = 106.0       # 같은 날 +5%와 -5%를 모두 건드린다
        lows[5] = 94.0
        result = prob_stats.analyze(frame(closes, highs, lows))
        self.assertGreater(result["prob_down_5_first_10d"], 0.0)
        self.assertEqual(result["prob_up_5_first_10d"], 0.0)

    def test_tail_drop_counts_even_without_both_targets(self):
        closes = [100.0] * 40
        lows = [99.0] * 40
        lows[3] = 89.0         # -11% (5% 목표보다 훨씬 아래)
        highs = [101.0] * 40
        result = prob_stats.analyze(frame(closes, highs, lows))
        self.assertGreater(result["prob_down_10_10d"], 0.0)

    def test_price_argument_drives_percentile(self):
        hist = frame(rising())
        high = prob_stats.analyze(hist)
        low = prob_stats.analyze(hist, price=hist["Close"].min())
        self.assertGreater(high["price_percentile_6m"], low["price_percentile_6m"])

    def test_insufficient_data_returns_nones(self):
        result = prob_stats.analyze(frame([100.0] * 19))
        for key in prob_stats.KEYS:
            self.assertIsNone(result[key], key)
        self.assertEqual(result["samples"], 0)

    def test_empty_and_none_are_safe(self):
        for hist in (None, pd.DataFrame()):
            result = prob_stats.analyze(hist)
            for key in prob_stats.KEYS:
                self.assertIsNone(result[key], key)

    def test_missing_high_low_falls_back_to_close(self):
        closes = rising(30)
        hist = pd.DataFrame({"Close": closes})
        result = prob_stats.analyze(hist)
        self.assertEqual(result["prob_up_5_first_10d"], 100.0)

    def test_analyze_ticker_reuses_cached_history(self):
        with patch.object(prob_stats.stock_tools, "get_history", return_value=frame(rising())) as get:
            result = prob_stats.analyze_ticker("nvda", price=120.0)
        self.assertEqual(get.call_args[0][0], "NVDA")
        self.assertEqual(result["prob_up_5_first_10d"], 100.0)

    def test_analyze_ticker_survives_lookup_failure(self):
        with patch.object(prob_stats.stock_tools, "get_history", side_effect=RuntimeError("down")):
            result = prob_stats.analyze_ticker("NVDA")
        self.assertIsNone(result["expected_value_10d_pct"])


class StockAskProbabilityTests(unittest.TestCase):
    """🔍 주식 질문 응답·프롬프트에 실측 확률이 실린다."""

    def setUp(self):
        stock_ask.clear_cache()

    def _payload(self, probability):
        row = {"ticker": "005930.KS", "name": "삼성전자", "currency": "KRW", "price": 65400.0,
               "rsi14": 55.1, "trend": "횡보/혼조", "trailing_pe": 14.8}
        with patch.object(stock_ask, "load_metrics", return_value=row), \
                patch.object(stock_ask, "_levels_and_change",
                             return_value={"support20": 1.0, "resistance20": 2.0,
                                           "support60": 1.0, "resistance60": 2.0,
                                           "change_pct": 1.0, "probabilities": probability}), \
                patch.object(stock_ask.naver_finance, "get_fundamentals", return_value={}):
            return stock_ask.answer("삼성전자 지금 사도 돼?",
                                    ai_call=lambda prompt: '{"action":"관망","score":50,"summary":"s",'
                                                           '"reasons":["r1","r2"],"risks":["k"]}')

    def test_probabilities_reach_the_card(self):
        prob = {"price_percentile_6m": 93.5, "prob_up_5_first_10d": 30.0,
                "prob_down_5_first_10d": 45.0, "prob_down_10_10d": 12.5,
                "expected_value_10d_pct": -0.94, "samples": 110}
        result = self._payload(prob)
        self.assertEqual(result["probabilities"]["expected_value_10d_pct"], -0.94)
        self.assertEqual(result["probabilities"]["price_percentile_6m"], 93.5)

    def test_prompt_carries_probabilities_and_rule(self):
        prob = {"price_percentile_6m": 93.5, "prob_up_5_first_10d": 30.0,
                "prob_down_5_first_10d": 45.0, "prob_down_10_10d": 12.5,
                "expected_value_10d_pct": -0.94, "samples": 110}
        payload = stock_ask.build_payload(
            "삼성전자 지금 사도 돼?",
            stock_ask._candidate("005930.KS", "삼성전자", currency="KRW"),
            {"ticker": "005930.KS", "name": "삼성전자", "currency": "KRW", "price": 65400.0},
            "balanced", [], probabilities=prob)
        prompt = stock_ask.build_prompt(payload)
        self.assertIn('"probabilities_6m"', prompt)
        self.assertIn("-0.94", prompt)
        self.assertIn("기대값", prompt)

    def test_fallback_judgment_quotes_expected_value(self):
        payload = {"ticker": "X", "name": "X", "quant_score": 55.0, "signals": ["정배열"],
                   "indicators": {}, "probabilities": {"expected_value_10d_pct": -2.5,
                                                       "prob_up_5_first_10d": 20.0,
                                                       "prob_down_5_first_10d": 60.0}}
        judgment = stock_ask.fallback_judgment(payload)
        self.assertIn("-2.50%", judgment["reasons"][0])


def us_row(ticker="AAPL", price=200.0, score=80.0, probability=None):
    row = {"ticker": ticker, "name": ticker, "currency": "USD", "price": price,
           "quant_score": score, "signals": ["정배열일치"], "rsi14": 55.0, "trend": "정배열",
           "price_source": "finnhub_quote"}
    if probability is not None:
        row["probability"] = probability
    return row


class PaperProbabilityFilterTests(unittest.TestCase):
    """모의투자: 기대값이 음수인 고점 추격 매수를 실제로 거른다."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()

    def _run(self, probability, filter_enabled=True):
        ai = lambda prompt: json.dumps(
            {"sells": [], "buys": [{"ticker": "AAPL", "amount_krw": 300_000, "reason": "x"}]},
            ensure_ascii=False)
        with patch.object(paper_trading, "PROB_FILTER_ENABLED", filter_enabled):
            return paper_trading.run(
                market="US", force=True, ai_call=ai,
                candidate_fn=lambda market, criteria, top_n=15: [us_row(probability=probability)],
                price_fn=lambda tickers: ({"AAPL": 200.0}, {"AAPL": "test"}),
                fx_fn=lambda: {"rate": 1300.0, "source": "test"})

    def test_negative_ev_at_the_top_is_skipped(self):
        result = self._run({"price_percentile_6m": 96.0, "prob_up_5_first_10d": 22.0,
                            "prob_down_5_first_10d": 58.0, "prob_down_10_10d": 20.0,
                            "expected_value_10d_pct": -2.0, "samples": 110})
        self.assertEqual(result["buys"], [])
        reasons = [item["reason"] for item in result["skipped"]]
        self.assertTrue(any("실측 기대값" in reason for reason in reasons), reasons)
        self.assertEqual(paper_store.list_positions(account_id=1), [])

    def test_positive_ev_at_the_top_still_buys(self):
        result = self._run({"price_percentile_6m": 96.0, "prob_up_5_first_10d": 60.0,
                            "prob_down_5_first_10d": 20.0, "prob_down_10_10d": 5.0,
                            "expected_value_10d_pct": 1.8, "samples": 110})
        self.assertEqual(len(result["buys"]), 1)

    def test_negative_ev_low_in_range_still_buys(self):
        result = self._run({"price_percentile_6m": 40.0, "prob_up_5_first_10d": 30.0,
                            "prob_down_5_first_10d": 45.0, "prob_down_10_10d": 20.0,
                            "expected_value_10d_pct": -1.8, "samples": 110})
        self.assertEqual(len(result["buys"]), 1)

    def test_missing_probability_never_blocks(self):
        result = self._run(None)
        self.assertEqual(len(result["buys"]), 1)

    def test_filter_can_be_turned_off(self):
        result = self._run({"price_percentile_6m": 99.0, "expected_value_10d_pct": -5.0,
                            "samples": 110}, filter_enabled=False)
        self.assertEqual(len(result["buys"]), 1)

    def test_prob_block_reason_unit(self):
        row = {"probability": {"expected_value_10d_pct": -2.0, "price_percentile_6m": 95.0,
                               "samples": 110}}
        reason = paper_trading._prob_block_reason(row)
        self.assertIsNotNone(reason)
        self.assertIn("실측 기대값", reason)
        self.assertIn("95%", reason)
        self.assertIsNone(paper_trading._prob_block_reason({"probability": None}))
        self.assertIsNone(paper_trading._prob_block_reason({}))
        boundary = {"probability": {"expected_value_10d_pct": -1.5, "price_percentile_6m": 90.0}}
        self.assertIsNotNone(paper_trading._prob_block_reason(boundary))

    def test_compact_candidate_carries_probability(self):
        row = us_row(probability={"expected_value_10d_pct": -2.0, "price_percentile_6m": 95.0})
        compact = paper_trading.compact_candidate(row)
        self.assertEqual(compact["probability"]["expected_value_10d_pct"], -2.0)

    def test_prompt_includes_probability_rule_and_candidate_values(self):
        account = paper_store.get_account("US")
        prompt = paper_trading.build_prompt(
            account, ["US"], 1_000_000.0, 1_000_000.0, [],
            {"US": [us_row(probability={"expected_value_10d_pct": -2.0,
                                        "price_percentile_6m": 95.0})]},
            {"rate": 1300.0, "source": "test"})
        self.assertIn("expected_value_10d_pct", prompt)
        self.assertIn("실측 통계", prompt)
        self.assertIn("-2.0", prompt)

    def test_default_candidates_attach_probability(self):
        metrics = {"ticker": "AAPL", "name": "AAPL", "currency": "USD", "price": 200.0,
                   "quant_score": 80.0, "signals": ["정배열일치"], "trend": "정배열"}
        prob = {"expected_value_10d_pct": 1.5, "price_percentile_6m": 70.0, "samples": 110}
        with patch.object(paper_trading.sp500_scanner, "select_candidates",
                          return_value={"tickers": ["AAPL"]}), \
                patch.object(paper_trading, "_metrics_row", return_value=dict(metrics)), \
                patch.object(paper_trading.realtime_quotes, "get_prices", return_value={}), \
                patch.object(paper_trading.stock_tools, "apply_realtime_prices",
                             side_effect=lambda rows, quotes=None: rows), \
                patch.object(paper_trading.sector_pe, "fill_sector_pe", side_effect=lambda rows: rows), \
                patch.object(paper_trading.prob_stats, "analyze_ticker", return_value=prob) as analyze:
            rows = paper_trading.default_candidates("US", "balanced")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["probability"]["expected_value_10d_pct"], 1.5)
        analyze.assert_called_once()


if __name__ == "__main__":
    unittest.main()
