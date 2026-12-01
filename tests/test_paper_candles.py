"""최근 10거래일 일봉 요약(`candle_summary`) 테스트 (v2.15).

친구가 직접 쓰는 차트 전략(5일선 추세, 거래량 급증/급감, 갭·갭 메움, 양봉/음봉/도지,
직전 음봉 몸통 50% 돌파 양봉)을 AI가 숫자로 판단할 수 있도록 만든 요약을 검증한다.

1. 요약 필드 — ma5·above_ma5·ma5_slope_pct·gap_pct·gap_filled·candle_type·
   body_midpoint_breakout·vol_trend·recent
2. 데이터가 부족하거나 일봉이 깨졌으면 예외 없이 `{}`
3. 매매 실행에서 후보·보유에 요약이 붙고 프롬프트에 들어가는지
4. 맞춤 전략(custom_prompt)이 있는 계좌만 그 지침이 프롬프트에 들어가는지(계좌 격리)

실행: python -m pytest tests/test_paper_candles.py -q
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

import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

SEED = 1_000_000.0


def frame(rows: list[dict]) -> pd.DataFrame:
    """`{date, open, high, low, close, volume}` 목록 → Yahoo 모양의 일봉 DataFrame."""
    index = pd.to_datetime([row["date"] for row in rows])
    return pd.DataFrame(
        {
            "Open": [row["open"] for row in rows],
            "High": [row["high"] for row in rows],
            "Low": [row["low"] for row in rows],
            "Close": [row["close"] for row in rows],
            "Volume": [row["volume"] for row in rows],
        },
        index=index,
    )


def flat_days(count: int, price: float = 100.0, volume: float = 1000.0) -> list[dict]:
    return [
        {"date": f"2026-11-{day:02d}", "open": price, "high": price * 1.01,
         "low": price * 0.99, "close": price, "volume": volume}
        for day in range(1, count + 1)
    ]


class SummaryTests(unittest.TestCase):
    def test_uptrend_above_ma5(self):
        rows = flat_days(10)
        rows.append({"date": "2026-11-11", "open": 101, "high": 106, "low": 100.5,
                     "close": 105, "volume": 3000})
        summary = paper_trading.candle_summary("AAPL", history_fn=lambda t, p: frame(rows))
        self.assertEqual(summary["days"], 10)
        self.assertAlmostEqual(summary["ma5"], 101.0, places=2)
        self.assertTrue(summary["above_ma5"])
        self.assertGreater(summary["ma5_slope_pct"], 0)
        self.assertEqual(summary["candle_type"], "양봉")
        self.assertEqual(summary["vol_trend"], "급증")
        self.assertGreaterEqual(summary["volume_ratio_5d"], 1.5)
        self.assertEqual(len(summary["recent"]), 10)
        self.assertEqual(summary["recent"][-1]["date"], "2026-11-11")

    def test_volume_drop_is_detected(self):
        rows = flat_days(10, volume=5000)
        rows.append({"date": "2026-11-11", "open": 100, "high": 100.5, "low": 99.5,
                     "close": 100, "volume": 1000})
        summary = paper_trading.candle_summary("AAPL", history_fn=lambda t, p: frame(rows))
        self.assertEqual(summary["vol_trend"], "급감")
        self.assertLessEqual(summary["volume_ratio_5d"], 0.67)

    def test_gap_up_is_filled_by_a_bearish_candle(self):
        rows = flat_days(10)
        rows.append({"date": "2026-11-11", "open": 104, "high": 104.5, "low": 99,
                     "close": 99, "volume": 2000})
        summary = paper_trading.candle_summary("AAPL", history_fn=lambda t, p: frame(rows))
        self.assertAlmostEqual(summary["gap_pct"], 4.0, places=2)
        self.assertEqual(summary["gap_direction"], "상승")
        self.assertTrue(summary["gap_filled"])
        self.assertEqual(summary["candle_type"], "음봉")

    def test_gap_down_is_filled_by_a_bullish_candle(self):
        rows = flat_days(10)
        rows.append({"date": "2026-11-11", "open": 96, "high": 101, "low": 95.5,
                     "close": 100.5, "volume": 2000})
        summary = paper_trading.candle_summary("AAPL", history_fn=lambda t, p: frame(rows))
        self.assertAlmostEqual(summary["gap_pct"], -4.0, places=2)
        self.assertEqual(summary["gap_direction"], "하락")
        self.assertTrue(summary["gap_filled"])

    def test_prev_bearish_midpoint_breakout(self):
        rows = flat_days(9)
        # 직전 음봉: 시가 105 → 종가 100 (몸통 50% = 102.5)
        rows.append({"date": "2026-11-10", "open": 105, "high": 105.5, "low": 99.5,
                     "close": 100, "volume": 1000})
        # 당일 양봉: 시가 101 → 종가 104 (직전 몸통 50% 돌파)
        rows.append({"date": "2026-11-11", "open": 101, "high": 104.5, "low": 100.8,
                     "close": 104, "volume": 1000})
        summary = paper_trading.candle_summary("AAPL", history_fn=lambda t, p: frame(rows))
        self.assertAlmostEqual(summary["prev_bear_midpoint"], 102.5, places=2)
        self.assertTrue(summary["body_midpoint_breakout"])

    def test_bearish_candle_does_not_break_out(self):
        rows = flat_days(9)
        rows.append({"date": "2026-11-10", "open": 105, "high": 105.5, "low": 99.5,
                     "close": 100, "volume": 1000})
        rows.append({"date": "2026-11-11", "open": 101, "high": 102, "low": 100,
                     "close": 101.5, "volume": 1000})
        summary = paper_trading.candle_summary("AAPL", history_fn=lambda t, p: frame(rows))
        self.assertFalse(summary["body_midpoint_breakout"])

    def test_doji_is_recognized(self):
        rows = flat_days(10)
        rows.append({"date": "2026-11-11", "open": 100, "high": 101, "low": 99,
                     "close": 100.01, "volume": 1000})
        summary = paper_trading.candle_summary("AAPL", history_fn=lambda t, p: frame(rows))
        self.assertEqual(summary["candle_type"], "도지")

    def test_short_history_returns_empty(self):
        rows = flat_days(2)
        self.assertEqual(paper_trading.candle_summary("AAPL", history_fn=lambda t, p: frame(rows)), {})

    def test_broken_history_returns_empty(self):
        def boom(ticker, period):
            raise RuntimeError("yahoo down")
        self.assertEqual(paper_trading.candle_summary("AAPL", history_fn=boom), {})

    def test_garbage_columns_are_skipped(self):
        broken = pd.DataFrame({"Close": ["nope", None], "Open": [1, 2], "High": [1, 2],
                               "Low": [1, 2], "Volume": [1, 2]})
        self.assertEqual(paper_trading.candle_summary("X", history_fn=lambda t, p: broken), {})

    def test_empty_frame_is_safe(self):
        self.assertEqual(paper_trading.candle_summary("X", history_fn=lambda t, p: pd.DataFrame()), {})

    def test_compact_candidate_carries_candles(self):
        row = {"ticker": "AAPL", "price": 100.0, "candles": {"ma5": 99.0, "vol_trend": "급증"}}
        compact = paper_trading.compact_candidate(row)
        self.assertEqual(compact["candles"]["vol_trend"], "급증")


class PromptTests(unittest.TestCase):
    def _account(self, custom=""):
        account = paper_store._default_account(1)
        account["custom_prompt"] = custom
        return account

    def _prompt(self, custom="", candles=None):
        return paper_trading.build_prompt(
            self._account(custom), ["US"], SEED, SEED,
            [{"ticker": "AAPL", "shares": 1.0, "avg_price": 100.0, "current_price": 110.0}],
            {"US": [{"ticker": "NVDA", "price": 100.0, "candles": {"vol_trend": "급증"}}]},
            {"rate": 1300.0, "source": "test"}, recent_sells=None, candles=candles)

    def test_candle_fields_are_described(self):
        prompt = self._prompt(candles={"AAPL": {"ma5": 99.5, "vol_trend": "급감"}})
        for field in ("ma5", "above_ma5", "gap_pct", "gap_filled", "candle_type",
                      "body_midpoint_breakout", "vol_trend", "recent"):
            self.assertIn(field, prompt)
        self.assertIn("\"vol_trend\": \"급감\"", prompt)   # 보유 종목 요약에 붙는다
        self.assertIn("\"vol_trend\": \"급증\"", prompt)   # 후보에도 붙는다

    def test_held_without_candles_has_none(self):
        prompt = self._prompt()
        self.assertIn("\"candles\": null", prompt)

    def test_custom_strategy_is_priority_but_keeps_safety(self):
        prompt = self._prompt(custom="5일선 위에서 거래량 급증하는 종목만 산다")
        self.assertIn("[계좌 맞춤 전략 지침]", prompt)
        self.assertIn("최우선", prompt)
        self.assertIn("5일선 위에서 거래량 급증하는 종목만 산다", prompt)
        self.assertIn("손절", prompt)
        self.assertIn("이 계좌 전용", prompt)

    def test_no_custom_strategy_keeps_default_behaviour(self):
        prompt = self._prompt()
        self.assertNotIn("[계좌 맞춤 전략 지침]", prompt)


class RunIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        self.addCleanup(paper_trading.clear_caches)
        paper_auth.reset_attempts()
        self.addCleanup(paper_auth.reset_attempts)

    def _run(self, custom: str, prompts: list[str]):
        rows = flat_days(10)
        rows.append({"date": "2026-11-11", "open": 101, "high": 106, "low": 100.5,
                     "close": 105, "volume": 3000})

        def ai(prompt):
            prompts.append(prompt)
            return json.dumps({"market_note": "관망", "sells": [], "buys": []},
                              ensure_ascii=False)

        admin = paper_auth.ensure_admin(self.db_path)
        if custom:
            paper_trading.configure("US", user_id=admin["id"], db_path=self.db_path,
                                    custom_prompt=custom)
        return paper_trading.run(
            market="US", force=True, ai_call=ai, db_path=self.db_path,
            candidate_fn=lambda market, criteria, top_n=None: [
                {"ticker": "AAPL", "name": "Apple", "price": 105.0, "quant_score": 70.0}],
            price_fn=lambda tickers: ({sym: 105.0 for sym in tickers}, {"AAPL": "test"}),
            fx_fn=lambda: {"rate": 1300.0, "source": "test"},
            history_fn=lambda ticker, period: frame(rows))

    def test_run_attaches_candles_and_uses_custom_prompt(self):
        prompts: list[str] = []
        result = self._run("거래량 급증 + 5일선 위에서만 매수", prompts)
        self.assertEqual(len(prompts), 1)
        prompt = prompts[0]
        self.assertIn("[계좌 맞춤 전략 지침]", prompt)
        self.assertIn("거래량 급증 + 5일선 위에서만 매수", prompt)
        self.assertIn("\"vol_trend\": \"급증\"", prompt)
        self.assertIn("\"above_ma5\": true", prompt)
        self.assertTrue(result.get("ok"))

    def test_account_without_custom_prompt_keeps_default(self):
        prompts: list[str] = []
        self._run("", prompts)
        self.assertNotIn("[계좌 맞춤 전략 지침]", prompts[0])


if __name__ == "__main__":
    unittest.main()
