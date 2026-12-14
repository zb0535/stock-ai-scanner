"""14일 ATR 변동성 — 동적 손절선·변동성 비중(v2.33) 테스트.

다루는 것
1. **ATR 계산**: TR(전일 종가 갭 포함) · Wilder 평균(ATR14) · `atr_pct = ATR / 현재가`
2. **폴백**: 일봉이 15개 미만이거나 조회가 실패하면 ATR 없음 → 고정 손절선 -5%
3. **동적 손절선**: `clamp(-2 x atr_pct, -8.0, -3.0)` 소수 1자리 — 1.2%→-3.0, 2.5%→-5.0,
   3.1%→-6.2, 4.0% 이상→-8.0
4. **손절 판정**: 변동성이 작은 종목은 -5% 전에 팔리고(사유 `변동성 손절(...)`), 변동성이 큰
   종목은 예전 -5% 선을 넘어도 -8%까지 들고 간다
5. **변동성 역가중**: 기준 2.5% 대비 `clamp(2.5/atr_pct, 0.55, 1.15)`로 매수 금액을 조정하되
   종목당 30%·현금 한도는 그대로 지켜진다
6. **표시**: `/api/paper/status`·포지션 상세에 `atr_pct`·`stop_loss_pct`가 실리고 `rules`에
   ATR 규칙 값이 실린다
7. **기존 규칙 유지**: 1차 분할 익절(+7%)·트레일링 스탑(고점 -4%p)은 ATR과 무관하게 그대로
"""

import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import atr  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

SEED = 1_000_000.0


def bars(highs, lows, closes):
    """(고가, 저가, 종가) 목록 → 일봉 행 목록(오래된 순)."""
    return [{"date": f"2026-11-{index + 1:02d}", "high": high, "low": low, "close": close}
            for index, (high, low, close) in enumerate(zip(highs, lows, closes))]


# ---------------------------------------------------------------------------
# 1. ATR 계산
# ---------------------------------------------------------------------------


class AtrMathTests(unittest.TestCase):
    def test_true_range_includes_the_gap_from_the_previous_close(self):
        """TR = max(고-저, |고-전일종|, |저-전일종|) — 갭이 있으면 그 갭이 TR이 된다."""
        rows = bars([10.0, 12.0], [9.0, 11.0], [9.5, 11.5])
        ranges = atr.true_ranges(rows)
        self.assertEqual(len(ranges), 2)
        self.assertAlmostEqual(ranges[0], 1.0)          # 첫날은 고-저
        self.assertAlmostEqual(ranges[1], 2.5)          # 12 - 9.5(전일 종가) = 2.5

    def test_atr_is_the_wilder_average_of_the_true_ranges(self):
        """처음 14개 단순평균을 씨앗으로, 이후 `ATR = (ATR x 13 + TR) / 14`."""
        ranges = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0,
                  11.0, 12.0, 13.0, 14.0, 20.0, 5.0]
        rows = []
        prev_close = 100.0
        for index, tr in enumerate(ranges):
            # 고가-저가 = TR, 종가는 그대로 → 갭 0으로 TR을 직접 만든다.
            rows.append({"date": f"2026-11-{index + 1:02d}", "high": prev_close + tr / 2,
                         "low": prev_close - tr / 2, "close": prev_close})
        expected = sum(ranges[:14]) / 14                     # 7.5
        for tr in ranges[14:]:
            expected = (expected * 13 + tr) / 14             # 8.15
        value = atr.atr_value(rows)
        self.assertIsNotNone(value)
        self.assertAlmostEqual(value, expected, places=6)

    def test_atr_needs_fourteen_true_ranges(self):
        rows = bars([10.0] * 13, [9.0] * 13, [9.5] * 13)     # TR 13개 → ATR 없음
        self.assertIsNone(atr.atr_value(rows))
        rows = bars([10.0] * 14, [9.0] * 14, [9.5] * 14)
        self.assertAlmostEqual(atr.atr_value(rows), 1.0, places=6)

    def test_atr_pct_divides_by_the_given_price_or_the_last_close(self):
        rows = bars([10.0] * 15, [8.0] * 15, [9.0] * 15)     # ATR 2.0
        self.assertAlmostEqual(atr.atr_pct_from_rows(rows), 2.0 / 9.0 * 100, places=6)
        self.assertAlmostEqual(atr.atr_pct_from_rows(rows, close=8.0), 25.0, places=6)

    def test_rows_from_frame_skips_missing_and_zero_values(self):
        import pandas as pd
        self.assertEqual(atr.rows_from_frame(None), [])
        frame = pd.DataFrame({"High": [10.0, float("nan"), 0.0],
                              "Low": [9.0, 9.0, 0.0],
                              "Close": [9.5, 9.5, 0.0]},
                             index=["2026-11-01", "2026-11-02", "2026-11-03"])
        rows = atr.rows_from_frame(frame)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["close"], 9.5)
        self.assertEqual(rows[0]["date"], "2026-11-01")


# ---------------------------------------------------------------------------
# 2. 동적 손절선·비중 계수
# ---------------------------------------------------------------------------


class AtrRuleTests(unittest.TestCase):
    def test_stop_loss_is_twice_the_atr_clamped_between_three_and_eight(self):
        self.assertEqual(atr.stop_loss_pct(1.2), -3.0)     # -2.4 → 하한 -3.0
        self.assertEqual(atr.stop_loss_pct(1.5), -3.0)
        self.assertEqual(atr.stop_loss_pct(2.5), -5.0)     # 예전 고정값과 같아지는 지점
        self.assertEqual(atr.stop_loss_pct(3.1), -6.2)
        self.assertEqual(atr.stop_loss_pct(4.0), -8.0)     # -8.0 → 상한
        self.assertEqual(atr.stop_loss_pct(9.9), -8.0)

    def test_stop_loss_falls_back_to_minus_five_percent(self):
        self.assertEqual(atr.stop_loss_pct(None), -5.0)
        self.assertEqual(atr.stop_loss_pct(0), -5.0)
        self.assertEqual(atr.stop_loss_pct(float("nan")), -5.0)
        self.assertEqual(atr.stop_loss_pct(None, fallback=-7.0), -7.0)

    def test_volatility_scale_shrinks_volatile_and_caps_calm_stocks(self):
        self.assertAlmostEqual(atr.volatility_scale(2.5), 1.0, places=3)
        self.assertAlmostEqual(atr.volatility_scale(5.0), 0.55, places=3)   # 0.5 → 하한
        self.assertAlmostEqual(atr.volatility_scale(3.0), 0.833, places=3)
        self.assertAlmostEqual(atr.volatility_scale(1.0), 1.15, places=3)   # 2.5 → 상한
        self.assertEqual(atr.volatility_scale(None), 1.0)

    def test_label_shows_both_the_stop_line_and_the_atr(self):
        self.assertEqual(atr.stop_loss_label(3.1), "손절선 -6.2% (ATR 3.1%)")
        self.assertEqual(atr.stop_loss_label(None), "손절선 -5.0% (고정)")

    def test_pct_map_skips_symbols_without_history(self):
        def fake_history(ticker, period="3mo"):
            if ticker == "AAA":
                return _frame(bars([10.0] * 15, [8.0] * 15, [9.0] * 15))
            return None

        atr.clear_cache()
        values = atr.pct_map(["AAA", "BBB", "AAA"], history_fn=fake_history)
        self.assertEqual(list(values), ["AAA"])
        self.assertAlmostEqual(values["AAA"], 2.0 / 9.0 * 100, places=2)

    def test_pct_uses_the_current_price_when_given(self):
        def fake_history(ticker, period="3mo"):
            return _frame(bars([10.0] * 15, [8.0] * 15, [9.0] * 15))

        atr.clear_cache()
        self.assertAlmostEqual(atr.pct("AAA", close=10.0, history_fn=fake_history), 20.0, places=2)

    def test_cached_pct_never_calls_the_history_function(self):
        """상태 화면은 캐시된 값만 쓴다 — 없는 종목은 네트워크도 계산도 없이 None."""
        calls = []

        def fake_history(ticker, period="3mo"):
            calls.append(ticker)
            return _frame(bars([10.0] * 15, [8.0] * 15, [9.0] * 15))

        atr.clear_cache()
        self.assertIsNone(atr.cached_pct("AAA"))
        self.assertEqual(calls, [])
        self.assertEqual(atr.cached_map(["AAA", "BBB"]), {})
        self.assertEqual(calls, [])

        atr.warm(["AAA"], history_fn=fake_history)      # 예열이 캐시를 채운다
        self.assertEqual(calls, ["AAA"])
        self.assertAlmostEqual(atr.cached_pct("AAA"), 2.0 / 9.0 * 100, places=2)


def _frame(rows):
    """테스트용 최소 DataFrame 대역 — `_closes_of`/`rows_from_frame`이 쓰는 열만 흉내낸다."""
    import pandas as pd
    index = [row["date"] for row in rows]
    return pd.DataFrame({"High": [row["high"] for row in rows],
                         "Low": [row["low"] for row in rows],
                         "Close": [row["close"] for row in rows]}, index=index)


# ---------------------------------------------------------------------------
# 3. 실행 — 손절 판정·변동성 비중·표시
# ---------------------------------------------------------------------------


class PaperAtrCase(unittest.TestCase):
    """테스트마다 빈 SQLite + 고정 환율(1,300원) + ATR 캐시 초기화."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        atr.clear_cache()
        paper_trading.clear_caches()

    # --- 도구 ---------------------------------------------------------------
    def prices(self, mapping):
        def _fn(tickers):
            found = {symbol: mapping[symbol] for symbol in tickers if symbol in mapping}
            return found, {symbol: "test" for symbol in found}
        return _fn

    def fx(self, rate=1300.0):
        return lambda: {"rate": rate, "source": "test"}

    def ai(self, payload):
        return lambda prompt: json.dumps(payload, ensure_ascii=False)

    def candidates(self, rows_by_market):
        def _fn(market, criteria, top_n=paper_trading.CANDIDATES_PER_MARKET):
            return list(rows_by_market.get(market) or [])
        return _fn

    def hold(self, ticker="AAPL", shares=10.0, price=100.0, account_id=1,
             currency="USD", market="US", fx_rate=1300.0):
        paper_store.add_position(ticker, market, currency, shares, price, fx_rate,
                                 shares * price * (fx_rate if currency == "USD" else 1.0),
                                 account_id=account_id)
        paper_store.update_account({"cash_krw": 5_000_000}, account_id=account_id)

    def run_us(self, price_map, atr_values=None, ai_payload=None):
        return paper_trading.run(
            market="US", force=True,
            ai_call=self.ai(ai_payload or {"sells": [], "buys": []}),
            candidate_fn=self.candidates({"US": []}),
            price_fn=self.prices(price_map),
            fx_fn=self.fx(),
            atr_fn=(lambda symbol: atr_values.get(symbol)) if atr_values else None)

    # --- 동적 손절 ----------------------------------------------------------
    def test_calm_stock_is_sold_before_the_old_five_percent_line(self):
        """ATR 1.2% → 손절선 -3.0%. 순수익률 -3.6%는 예전 -5%보다 위지만 지금은 팔린다."""
        self.hold()
        result = self.run_us({"AAPL": 96.5}, atr_values={"AAPL": 1.2})
        self.assertEqual(len(result["sells"]), 1, result["sells"])
        reason = result["sells"][0]["reason"]
        self.assertIn("변동성 손절(-3.0%, ATR 1.2%)", reason)
        self.assertEqual(paper_store.list_positions(account_id=1), [])

    def test_volatile_stock_survives_the_old_five_percent_line(self):
        """ATR 5.0% → 손절선 -8.0%. 순수익률 -5.7%는 예전 규칙이면 팔렸지만 지금은 들고 간다."""
        self.hold()
        result = self.run_us({"AAPL": 94.5}, atr_values={"AAPL": 5.0})
        self.assertEqual(result["sells"], [])
        self.assertEqual(len(paper_store.list_positions(account_id=1)), 1)

    def test_volatile_stock_still_stops_out_at_its_own_wider_line(self):
        self.hold()
        result = self.run_us({"AAPL": 90.0}, atr_values={"AAPL": 5.0})   # 순수익률 ~-10%
        self.assertEqual(len(result["sells"]), 1)
        self.assertIn("변동성 손절(-8.0%, ATR 5.0%)", result["sells"][0]["reason"])

    def test_missing_atr_falls_back_to_the_fixed_five_percent(self):
        """ATR을 못 구하면 예전 문구·예전 손절선(-5%) 그대로다."""
        self.hold()
        result = self.run_us({"AAPL": 94.0}, atr_values={"AAPL": None})
        self.assertEqual(len(result["sells"]), 1)
        self.assertIn("손절 기준(-5%)", result["sells"][0]["reason"])

    def test_partial_take_profit_and_trailing_stay_the_same(self):
        """ATR이 있어도 +7% 1차 분할 익절은 예전과 같다."""
        self.hold()
        result = self.run_us({"AAPL": 110.0}, atr_values={"AAPL": 3.1})   # +9.8%
        self.assertEqual(len(result["sells"]), 1)
        self.assertIn("1차 분할 익절", result["sells"][0]["reason"])
        self.assertAlmostEqual(result["sells"][0]["shares"], 5.0, places=4)

    # --- 변동성 비중 --------------------------------------------------------
    def _buy_case(self, atr_pct, amount_krw=300_000.0):
        row = {"ticker": "MSFT", "name": "Microsoft", "currency": "USD", "price": 100.0,
               "quant_score": 80.0, "signals": ["정배열일치"], "rsi14": 55.0, "trend": "정배열",
               "price_source": "finnhub_quote"}
        result = paper_trading.run(
            market="US", force=True,
            ai_call=self.ai({"sells": [], "buys": [
                {"ticker": "MSFT", "amount_krw": amount_krw, "reason": "테스트"}]}),
            candidate_fn=self.candidates({"US": [row]}),
            price_fn=self.prices({"MSFT": 100.0}),
            fx_fn=self.fx(),
            atr_fn=(lambda symbol: atr_pct))
        return result

    def test_volatile_candidate_gets_a_smaller_allocation(self):
        result = self._buy_case(5.0)                  # 2.5/5.0 = 0.5 → 하한 0.55
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertAlmostEqual(result["buys"][0]["amount_krw"], 300_000 * 0.55, delta=500)

    def test_calm_candidate_is_not_scaled_past_the_position_cap(self):
        """상한 30%(30만 원)에 이미 붙은 금액은 1.15배를 곱해도 30만 원을 넘지 않는다."""
        result = self._buy_case(1.0)
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertLessEqual(result["buys"][0]["amount_krw"], SEED * paper_trading.MAX_POSITION_WEIGHT + 1)

    def test_baseline_volatility_keeps_the_ai_amount(self):
        result = self._buy_case(2.5)
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertAlmostEqual(result["buys"][0]["amount_krw"], 300_000, delta=500)

    def test_tiny_scaled_amount_is_skipped_with_a_clear_reason(self):
        """변동성 축소로 1만 원 밑으로 줄면 이유를 남기고 건너뛴다."""
        result = self._buy_case(9.0, amount_krw=15_000.0)   # 15,000 x 0.55 = 8,250
        self.assertEqual(result["buys"], [])
        reasons = " ".join(item.get("reason") or "" for item in result["skipped"])
        self.assertIn("변동성 축소", reasons)

    # --- 표시 ---------------------------------------------------------------
    def test_status_positions_carry_the_stop_line_and_atr(self):
        self.hold()
        with patch.object(paper_trading, "_atr_map_for_status", return_value={"AAPL": 3.1}):
            status = paper_trading.status(market="US", price_fn=self.prices({"AAPL": 100.0}),
                                          fx_fn=self.fx(), use_cache=False)
        row = status["positions"][0]
        self.assertAlmostEqual(row["atr_pct"], 3.1, places=2)
        self.assertAlmostEqual(row["stop_loss_pct"], -6.2, places=2)
        self.assertAlmostEqual(status["rules"]["atr_stop_mult"], 2.0, places=2)
        self.assertTrue(status["rules"]["atr_stop_enabled"])
        self.assertAlmostEqual(status["rules"]["stop_loss_cap_pct"], -8.0, places=2)

    def test_status_without_atr_shows_the_fixed_fallback(self):
        self.hold()
        status = paper_trading.status(market="US", price_fn=self.prices({"AAPL": 100.0}),
                                      fx_fn=self.fx(), use_cache=False)
        row = status["positions"][0]
        self.assertIsNone(row["atr_pct"])
        self.assertAlmostEqual(row["stop_loss_pct"], -5.0, places=2)

    def test_status_atr_lookup_is_skipped_on_injected_price_paths(self):
        """시세를 주입한 경로(테스트·대체 시세)에서는 ATR 외부 조회를 하지 않는다."""
        self.hold()
        with patch.object(atr, "cached_map") as cached_map:
            paper_trading.status(market="US", price_fn=self.prices({"AAPL": 100.0}),
                                 fx_fn=self.fx(), use_cache=False)
        cached_map.assert_not_called()

    def test_position_detail_carries_the_stop_line(self):
        self.hold()
        with patch.object(paper_trading, "_atr_map_for_status", return_value={"AAPL": 2.16}):
            detail = paper_trading.position_detail(
                user_id=1, market="US", ticker="AAPL", price_fn=self.prices({"AAPL": 100.0}),
                fx_fn=self.fx(), history_fn=lambda ticker, period="3mo": None, points=10)
        self.assertAlmostEqual(detail["position"]["atr_pct"], 2.16, places=2)
        self.assertAlmostEqual(detail["position"]["stop_loss_pct"], -4.3, places=2)

    def test_review_classifies_volatility_stop_as_a_stop_loss(self):
        import paper_review
        key, label = paper_review.sell_kind("변동성 손절(-6.2%, ATR 3.1%) 도달 — 순손익 -6.4%")
        self.assertEqual(key, "stop_loss")
        self.assertEqual(label, "손절")


if __name__ == "__main__":
    unittest.main()
