"""하락장 과매도 저점매수 + 빠른 익절(+5%) — v2.34 테스트.

다루는 것
1. **거르기(`dip_entry.screen`)**: RSI(14) 35 이하 · 현재가가 20일선보다 5% 이상 아래만,
   RSI 낮은 순 정렬, 같은 종목 중복 제거, 값이 없는 종목 제외
2. **후보 만들기(`paper_trading.dip_candidates`)**: 스크리너 스냅샷에서 거른 종목만 지표를 채우고
   `dip_entry`·`dip_rank`·`dip_total`·`dip_below_ma20_pct`를 붙인다
3. **실행(`run`)**: 하락장이면 추세 추종 후보 대신 저점 후보로 매수하고 사유에 `[하락장 저점반등]`을
   남기며, 포지션에 저점매수 표식이 붙는다. 후보가 없으면 매수 없이 현금 보유(관망)
4. **빠른 익절**: 저점매수 포지션은 순수익률 +5%에서 **전량** 익절하고, 일반 포지션의 +7% 분할
   익절·ATR 손절 규칙은 그대로다
5. **기존 동작 불변**: 중립·상승장은 추세 추종 후보·일반 매수 그대로(저점 후보를 부르지 않는다)
6. **저장·호환**: `paper_positions.dip_entry` 컬럼(구버전 DB에는 ALTER로 추가), 추가 매수 시 표식 유지

실행: python -m pytest tests/test_paper_bear_dip.py -q
"""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dip_entry  # noqa: E402
import market_regime  # noqa: E402
import paper_review  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

SEED = 1_000_000.0
FX = 1300.0

BEAR = {"market": "US", "index": "S&P 500", "symbol": "^GSPC", "regime": "bear",
        "emoji": "🛡️", "label": "하락장 · 현금 방어", "available": True, "reason": "ok",
        "note": "지수가 20일선 3.0% 아래, 최근 5일 -2.0% — 현금 35% 유지·매수 금액 50%로 줄입니다.",
        "close": 6000.0, "ma20": 6200.0, "above_ma20_pct": -3.2, "ret5_pct": -2.0,
        "ret20_pct": -4.0}
NEUTRAL = market_regime.neutral("US", reason="test")
BULL = {"market": "US", "index": "S&P 500", "symbol": "^GSPC", "regime": "bull",
        "emoji": "📈", "label": "상승장", "available": True, "reason": "ok",
        "note": "지수가 20일선 2.0% 위, 최근 5일 +1.5% — 기존 규칙대로 매수합니다.",
        "close": 6400.0, "ma20": 6274.0, "above_ma20_pct": 2.01, "ret5_pct": 1.5,
        "ret20_pct": 4.0}


def scr(ticker, price, ma20, rsi):
    """스크리너 스냅샷 행 — `sp500_scanner._row_from_frame`과 같은 키만 쓴다."""
    return {"ticker": ticker, "price": price, "ma20": ma20, "ma60": ma20, "rsi14": rsi,
            "trend": "하락 추세(역배열: 현재가<20일선<60일선)"}


def metrics(ticker, price, ma20, rsi, name=None):
    """`stock_tools.get_stock_metrics` 대역 — 지표 조회를 흉내낸다."""
    return {"ticker": ticker, "name": name or ticker, "currency": "USD", "price": price,
            "ma20": ma20, "ma60": ma20, "rsi14": rsi, "trend": "하락 추세",
            "sector": "Information Technology", "financials_available": True}


def candidate_row(ticker, price=100.0, rsi=55.0, score=80.0):
    """일반(추세 추종) 후보 행."""
    return {"ticker": ticker, "name": ticker, "currency": "USD", "price": price,
            "quant_score": score, "signals": ["정배열일치"], "rsi14": rsi, "ma20": price,
            "trend": "정배열", "price_source": "test", "sector": None}


def price_for(net_pct, shares, cost_price, fx=FX, buy_fee=0.0015, sell_fee=0.0015):
    """목표 순수익률(%)이 되는 현재가 — 수수료·환차를 넣은 `net_pnl_pct` 기준으로 역산한다."""
    cost = shares * cost_price * fx * (1 + buy_fee)
    market_value = cost * (1 + net_pct / 100.0) / (1 - sell_fee)
    return round(market_value / (shares * fx), 6)


# ---------------------------------------------------------------------------
# 1. 거르기 — 순수 함수
# ---------------------------------------------------------------------------


class DipScreenTests(unittest.TestCase):
    def test_oversold_needs_low_rsi_and_deep_pullback(self):
        self.assertTrue(dip_entry.oversold(scr("AAA", 94.0, 100.0, 30.0)))
        self.assertFalse(dip_entry.oversold(scr("AAA", 94.0, 100.0, 36.0)))    # RSI가 높다
        self.assertFalse(dip_entry.oversold(scr("AAA", 96.0, 100.0, 30.0)))    # 4%만 빠졌다
        self.assertFalse(dip_entry.oversold(scr("AAA", 102.0, 100.0, 20.0)))   # 오히려 위
        self.assertFalse(dip_entry.oversold(scr("AAA", None, 100.0, 20.0)))    # 값 없음
        self.assertFalse(dip_entry.oversold(scr("AAA", 90.0, None, 20.0)))
        self.assertFalse(dip_entry.oversold(scr("AAA", 90.0, 0.0, 20.0)))
        self.assertFalse(dip_entry.oversold(None))

    def test_boundaries_are_inclusive(self):
        """RSI 35.0·20일선 -5.0%는 조건 '이하'라서 들어간다."""
        self.assertTrue(dip_entry.oversold(scr("AAA", 95.0, 100.0, 35.0)))
        self.assertFalse(dip_entry.oversold(scr("AAA", 95.01, 100.0, 35.0)))

    def test_below_ma20_pct_is_signed(self):
        self.assertAlmostEqual(dip_entry.below_ma20_pct(scr("AAA", 90.0, 100.0, 20.0)), -10.0)
        self.assertAlmostEqual(dip_entry.below_ma20_pct(scr("AAA", 105.0, 100.0, 20.0)), 5.0)
        self.assertIsNone(dip_entry.below_ma20_pct(scr("AAA", 90.0, None, 20.0)))

    def test_screen_sorts_by_lowest_rsi_and_keeps_input_untouched(self):
        rows = [scr("AAA", 90.0, 100.0, 30.0), scr("BBB", 80.0, 100.0, 22.0),
                scr("CCC", 99.0, 100.0, 25.0),                       # 너무 얕은 눌림
                scr("DDD", 70.0, 100.0, 18.0)]
        picked = dip_entry.screen(rows)
        self.assertEqual([row["ticker"] for row in picked], ["DDD", "BBB", "AAA"])
        self.assertAlmostEqual(picked[0]["dip_rsi14"], 18.0)
        self.assertAlmostEqual(picked[0]["dip_below_ma20_pct"], -30.0)
        # 원본 스냅샷 행은 건드리지 않는다.
        self.assertNotIn("dip_rsi14", rows[0])

    def test_screen_dedupes_and_limits(self):
        rows = [scr("AAA", 90.0, 100.0, 30.0), scr("AAA", 90.0, 100.0, 30.0),
                scr("BBB", 90.0, 100.0, 20.0), scr("CCC", 90.0, 100.0, 25.0)]
        picked = dip_entry.screen(rows, limit=2)
        self.assertEqual([row["ticker"] for row in picked], ["BBB", "CCC"])
        self.assertEqual(len(dip_entry.screen(rows)), 3)

    def test_screen_of_empty_rows(self):
        self.assertEqual(dip_entry.screen([]), [])
        self.assertEqual(dip_entry.screen(None), [])

    def test_switch_and_rules(self):
        self.assertTrue(dip_entry.enabled())
        with patch.dict(os.environ, {dip_entry.ENV_ENABLED: "0"}):
            self.assertFalse(dip_entry.enabled())
            self.assertFalse(dip_entry.rules()["dip_buy_enabled"])
        rules = dip_entry.rules()
        self.assertEqual(rules["dip_rsi_max"], dip_entry.RSI_MAX)
        self.assertEqual(rules["dip_below_ma20_pct"], dip_entry.BELOW_MA20_PCT)
        self.assertEqual(rules["dip_take_profit_pct"], dip_entry.TAKE_PROFIT_PCT)
        self.assertEqual(paper_trading.paper_rules()["dip_take_profit_pct"],
                         dip_entry.TAKE_PROFIT_PCT)

    def test_reason_strings(self):
        row = scr("AAA", 90.0, 100.0, 26.4)
        row["dip_below_ma20_pct"] = -10.0
        text = dip_entry.buy_reason("되돌림 반등 기대", row, rank=2, total=10)
        self.assertTrue(text.startswith(dip_entry.DIP_TAG))
        self.assertIn("저점 후보 10종목 중 2위", text)
        self.assertIn("RSI 26.4", text)
        self.assertIn("20일선 -10.0%", text)
        self.assertIn("되돌림 반등 기대", text)
        self.assertEqual(dip_entry.buy_reason("근거"), dip_entry.DIP_TAG + " — 근거")
        self.assertIn("빠른 익절", dip_entry.take_profit_reason(5.2, 5.4))


# ---------------------------------------------------------------------------
# 2. 후보 만들기
# ---------------------------------------------------------------------------


class DipCandidatesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": os.path.join(self._tmp.name, "h.db")})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        self.addCleanup(paper_trading.clear_caches)

    def build(self, snapshot_rows, metrics_rows, **kwargs):
        asked = []

        def prescan_fn():
            return {"rows": list(snapshot_rows), "universe": len(snapshot_rows)}

        def metrics_fn(ticker):
            asked.append(ticker)
            return metrics_rows.get(ticker) or {"ticker": ticker, "error": "no data"}

        out = paper_trading.dip_candidates("US", "oversold", prescan_fn=prescan_fn,
                                           metrics_fn=metrics_fn,
                                           quotes_fn=lambda tickers: {},
                                           **kwargs)
        return out, asked

    def test_only_oversold_rows_are_enriched_and_ranked_by_rsi(self):
        snapshot = [scr("AAA", 90.0, 100.0, 30.0), scr("BBB", 80.0, 100.0, 21.0),
                    scr("CCC", 99.0, 100.0, 50.0)]              # CAGR? 아니, 평범한 종목
        metrics_rows = {"AAA": metrics("AAA", 90.0, 100.0, 30.0),
                        "BBB": metrics("BBB", 80.0, 100.0, 21.0),
                        "CCC": metrics("CCC", 99.0, 100.0, 50.0)}
        out, asked = self.build(snapshot, metrics_rows)
        self.assertEqual([row["ticker"] for row in out], ["BBB", "AAA"])
        self.assertEqual(asked, ["BBB", "AAA"])            # 과매도 종목만 지표를 조회한다
        self.assertTrue(all(row["dip_entry"] for row in out))
        self.assertEqual([row["dip_rank"] for row in out], [1, 2])
        self.assertEqual([row["dip_total"] for row in out], [2, 2])
        self.assertAlmostEqual(out[0]["dip_below_ma20_pct"], -20.0)
        self.assertAlmostEqual(out[0]["rsi14"], 21.0)

    def test_no_oversold_rows_returns_nothing_and_asks_nothing(self):
        out, asked = self.build([scr("AAA", 99.0, 100.0, 55.0)], {})
        self.assertEqual(out, [])
        self.assertEqual(asked, [])

    def test_screener_failure_is_an_empty_pool(self):
        def boom():
            raise RuntimeError("scanner down")

        self.assertEqual(paper_trading.dip_candidates("US", prescan_fn=boom), [])

    def test_rows_without_metrics_are_dropped(self):
        snapshot = [scr("AAA", 90.0, 100.0, 30.0), scr("BBB", 80.0, 100.0, 21.0)]
        out, _ = self.build(snapshot, {"AAA": metrics("AAA", 90.0, 100.0, 30.0)})
        self.assertEqual([row["ticker"] for row in out], ["AAA"])
        self.assertEqual(out[0]["dip_rank"], 1)
        self.assertEqual(out[0]["dip_total"], 1)

    def test_limit_caps_the_pool(self):
        snapshot = [scr(f"T{index}", 90.0, 100.0, 20.0 + index) for index in range(6)]
        metrics_rows = {f"T{index}": metrics(f"T{index}", 90.0, 100.0, 20.0 + index)
                        for index in range(6)}
        out, _ = self.build(snapshot, metrics_rows, top_n=3)
        self.assertEqual(len(out), 3)
        self.assertEqual([row["dip_rank"] for row in out], [1, 2, 3])


# ---------------------------------------------------------------------------
# 3. 실행 — 하락장 저점매수
# ---------------------------------------------------------------------------


class PaperDipCase(unittest.TestCase):
    """테스트마다 빈 SQLite + 고정 환율(1,300원)."""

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

    def prices(self, mapping):
        def _fn(tickers):
            found = {symbol: mapping[symbol] for symbol in tickers if symbol in mapping}
            return found, {symbol: "test" for symbol in found}
        return _fn

    def fx(self, rate=FX):
        return lambda: {"rate": rate, "source": "test"}

    def ai(self, payload):
        return lambda prompt: json.dumps(payload, ensure_ascii=False)

    def pool(self, rows_by_market):
        def _fn(market, criteria, top_n=paper_trading.CANDIDATES_PER_MARKET):
            return list(rows_by_market.get(market) or [])
        return _fn

    def dip_pool(self, rows):
        return self.pool({"US": rows})


class BearDipRunTests(PaperDipCase):
    def run_bear(self, ai_payload, dip_rows, price_map=None, candidate_rows=None,
                 regime=None):
        called = {"normal": 0}

        def normal_fn(market, criteria, top_n=paper_trading.CANDIDATES_PER_MARKET):
            called["normal"] += 1
            return list(candidate_rows or [])

        result = paper_trading.run(
            market="US", force=True, ai_call=self.ai(ai_payload),
            candidate_fn=normal_fn, dip_fn=self.dip_pool(dip_rows),
            price_fn=self.prices(price_map or {}),
            fx_fn=self.fx(), regime_fn=lambda scope: dict(regime or BEAR))
        return result, called

    def test_bear_buys_the_oversold_candidate_and_tags_it(self):
        dip_row = {"ticker": "AAA", "name": "AAA", "currency": "USD", "price": 90.0,
                   "quant_score": 55.0, "signals": ["RSI 26.4 과매도"], "rsi14": 26.4,
                   "ma20": 100.0, "dip_entry": True, "dip_rank": 1, "dip_total": 3,
                   "dip_below_ma20_pct": -10.0, "price_source": "test"}
        result, called = self.run_bear(
            {"sells": [], "buys": [{"ticker": "AAA", "amount_krw": 300_000,
                                    "reason": "20일선 이탈 뒤 거래량 감소"}]},
            [dip_row], price_map={"AAA": 90.0},
            candidate_rows=[candidate_row("MSFT", 200.0)])
        self.assertEqual(called["normal"], 0, "하락장에서는 추세 추종 후보를 부르지 않는다")
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertTrue(result["dip_mode"])
        self.assertEqual(result["dip_candidates"], {"US": 1})
        trade = result["buys"][0]
        self.assertIn(dip_entry.DIP_TAG, trade["reason"])
        self.assertIn("RSI 26.4", trade["reason"])
        self.assertIn("20일선 -10.0%", trade["reason"])
        self.assertIn("저점 후보 3종목 중 1위", trade["reason"])
        position = paper_store.get_position("AAA", account_id=1)
        self.assertTrue(position["dip_entry"])
        self.assertIn(dip_entry.DIP_TAG, position["reason"])
        self.assertTrue(any("저점매수 모드" in note for note in result["notes"]))

    def test_bear_without_oversold_candidate_holds_cash(self):
        result, _ = self.run_bear({"sells": [], "buys": []}, [], price_map={})
        self.assertEqual(result["buys"], [])
        self.assertEqual(result["sells"], [])
        self.assertTrue(result["hold"])
        self.assertIn("과매도", result["hold_reason"])
        self.assertEqual(paper_store.get_account(1)["cash_krw"], SEED)
        self.assertTrue(any("현금을 보유" in note for note in result["notes"]))

    def test_bear_keeps_the_one_buy_and_half_amount_guard(self):
        rows = [{"ticker": "AAA", "currency": "USD", "price": 90.0, "rsi14": 26.0,
                 "dip_rank": 1, "dip_total": 2},
                {"ticker": "BBB", "currency": "USD", "price": 80.0, "rsi14": 22.0,
                 "dip_rank": 2, "dip_total": 2}]
        result, _ = self.run_bear(
            {"sells": [], "buys": [
                {"ticker": "AAA", "amount_krw": 300_000, "reason": "반등"},
                {"ticker": "BBB", "amount_krw": 300_000, "reason": "반등"}]},
            rows, price_map={"AAA": 90.0, "BBB": 80.0})
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertLessEqual(result["buys"][0]["settle_krw"], 150_000 + 1)   # 금액 50%
        self.assertTrue(any("하락장 방어" in row["reason"] for row in result["skipped"]))

    def test_non_pool_symbol_is_rejected_in_dip_mode(self):
        rows = [{"ticker": "AAA", "currency": "USD", "price": 90.0, "rsi14": 26.0,
                 "dip_rank": 1, "dip_total": 1}]
        result, _ = self.run_bear(
            {"sells": [], "buys": [{"ticker": "MSFT", "amount_krw": 300_000, "reason": "추세"}]},
            rows, price_map={"AAA": 90.0, "MSFT": 200.0})
        self.assertEqual(result["buys"], [])
        self.assertTrue(any("후보 목록에 없는 종목" in row["reason"] for row in result["skipped"]),
                        result["skipped"])

    def test_quant_fallback_also_tags_the_dip_buy(self):
        rows = [{"ticker": "AAA", "name": "AAA", "currency": "USD", "price": 90.0,
                 "quant_score": 55.0, "signals": ["RSI 26.4 과매도"], "rsi14": 26.4,
                 "ma20": 100.0, "dip_entry": True, "dip_rank": 1, "dip_total": 1,
                 "dip_below_ma20_pct": -10.0}]
        result = paper_trading.run(
            market="US", force=True,
            ai_call=lambda prompt: (_ for _ in ()).throw(RuntimeError("gemini down")),
            candidate_fn=self.pool({"US": []}), dip_fn=self.dip_pool(rows),
            price_fn=self.prices({"AAA": 90.0}), fx_fn=self.fx(),
            regime_fn=lambda scope: dict(BEAR))
        self.assertEqual(result["ai_source"], "quant")
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertIn(dip_entry.DIP_TAG, result["buys"][0]["reason"])
        self.assertTrue(paper_store.get_position("AAA", account_id=1)["dip_entry"])

    def test_neutral_and_bull_still_use_trend_candidates(self):
        for regime in (NEUTRAL, BULL):
            for ticker in list(paper_store.list_positions(account_id=1)):
                paper_store.reduce_position(ticker["ticker"], ticker["shares"], account_id=1)
            result, called = self.run_bear(
                {"sells": [], "buys": [{"ticker": "MSFT", "amount_krw": 300_000,
                                        "reason": "정배열 상승"}]},
                [{"ticker": "AAA", "currency": "USD", "price": 90.0, "rsi14": 20.0,
                  "dip_rank": 1, "dip_total": 1}],
                price_map={"MSFT": 200.0, "AAA": 90.0},
                candidate_rows=[candidate_row("MSFT", 200.0)], regime=regime)
            self.assertEqual(called["normal"], 1, regime["regime"])
            self.assertFalse(result["dip_mode"])
            self.assertEqual(len(result["buys"]), 1, result["skipped"])
            self.assertNotIn(dip_entry.DIP_TAG, result["buys"][0]["reason"])
            self.assertFalse(paper_store.get_position("MSFT", account_id=1)["dip_entry"])

    def test_dip_switch_off_keeps_trend_candidates_in_bear(self):
        with patch.dict(os.environ, {dip_entry.ENV_ENABLED: "0"}):
            result, called = self.run_bear(
                {"sells": [], "buys": []}, [], price_map={},
                candidate_rows=[candidate_row("MSFT", 200.0)])
        self.assertEqual(called["normal"], 1)
        self.assertFalse(result["dip_mode"])
        self.assertFalse(any("저점매수 모드" in note for note in result["notes"]))

    def test_prompt_explains_the_dip_screen(self):
        captured = {}

        def ai_call(prompt):
            captured["prompt"] = prompt
            return json.dumps({"sells": [], "buys": []}, ensure_ascii=False)

        paper_trading.run(
            market="US", force=True, ai_call=ai_call,
            candidate_fn=self.pool({"US": []}),
            dip_fn=self.dip_pool([{"ticker": "AAA", "currency": "USD", "price": 90.0,
                                   "rsi14": 24.0, "ma20": 100.0, "dip_rank": 1,
                                   "dip_total": 1, "dip_below_ma20_pct": -10.0,
                                   "dip_entry": True}]),
            price_fn=self.prices({"AAA": 90.0}), fx_fn=self.fx(),
            regime_fn=lambda scope: dict(BEAR))
        prompt = captured["prompt"]
        self.assertIn("하락장 저점매수 모드", prompt)
        self.assertIn(f"RSI(14) {dip_entry.RSI_MAX:.0f} 이하", prompt)
        self.assertIn("dip_entry", prompt)
        self.assertIn(f"+{dip_entry.TAKE_PROFIT_PCT:.1f}%", prompt)


# ---------------------------------------------------------------------------
# 4. 빠른 익절(+5%)
# ---------------------------------------------------------------------------


class FastTakeProfitTests(PaperDipCase):
    def hold(self, ticker="AAA", shares=10.0, price=100.0, dip=True, currency="USD",
             market="US", fx_rate=FX, account_id=1):
        paper_store.add_position(ticker, market, currency, shares, price, fx_rate,
                                 shares * price * (fx_rate if currency == "USD" else 1.0),
                                 reason="[수동 매수]", account_id=account_id, dip_entry=dip)
        paper_store.update_account({"cash_krw": 5_000_000}, account_id=account_id)

    def run_us(self, price_map, ai_payload=None):
        return paper_trading.run(
            market="US", force=True,
            ai_call=self.ai(ai_payload or {"sells": [], "buys": []}),
            candidate_fn=self.pool({"US": []}), dip_fn=self.dip_pool([]),
            price_fn=self.prices(price_map), fx_fn=self.fx(),
            regime_fn=lambda scope: dict(NEUTRAL))

    def test_dip_position_takes_profit_in_full_at_five_percent(self):
        self.hold(dip=True)
        result = self.run_us({"AAA": price_for(5.2, 10.0, 100.0)})
        self.assertEqual(len(result["sells"]), 1, result["sells"])
        trade = result["sells"][0]
        self.assertIn("빠른 익절", trade["reason"])
        self.assertIn(dip_entry.DIP_TAG, trade["reason"])
        self.assertAlmostEqual(float(trade["shares"]), 10.0, places=4)   # 절반이 아니라 전량
        self.assertEqual(paper_store.list_positions(account_id=1), [])
        self.assertEqual(paper_review.sell_kind(trade["reason"])[0], "dip_tp")

    def test_same_gain_on_a_normal_position_is_not_sold(self):
        """일반 포지션의 +5.2%는 분할 익절 기준(+7%)에도 못 미친다 — 기존 규칙 그대로 보유."""
        self.hold(dip=False)
        result = self.run_us({"AAA": price_for(5.2, 10.0, 100.0)})
        self.assertEqual(result["sells"], [])
        self.assertEqual(len(paper_store.list_positions(account_id=1)), 1)

    def test_dip_position_below_five_percent_is_kept(self):
        self.hold(dip=True)
        result = self.run_us({"AAA": price_for(4.6, 10.0, 100.0)})
        self.assertEqual(result["sells"], [])
        self.assertEqual(len(paper_store.list_positions(account_id=1)), 1)

    def test_normal_position_still_splits_at_seven_percent(self):
        self.hold(dip=False)
        result = self.run_us({"AAA": price_for(8.0, 10.0, 100.0)})
        self.assertEqual(len(result["sells"]), 1, result["sells"])
        self.assertIn("1차 분할 익절", result["sells"][0]["reason"])
        self.assertAlmostEqual(float(result["sells"][0]["shares"]), 5.0, places=4)

    def test_dip_position_also_splits_nothing_when_above_seven(self):
        self.hold(dip=True)
        result = self.run_us({"AAA": price_for(8.0, 10.0, 100.0)})
        self.assertEqual(len(result["sells"]), 1)
        self.assertIn("빠른 익절", result["sells"][0]["reason"])
        self.assertAlmostEqual(float(result["sells"][0]["shares"]), 10.0, places=4)

    def test_dip_position_still_stops_out(self):
        self.hold(dip=True)
        result = self.run_us({"AAA": price_for(-6.0, 10.0, 100.0)})
        self.assertEqual(len(result["sells"]), 1, result["sells"])
        self.assertIn("손절", result["sells"][0]["reason"])
        self.assertNotIn("빠른 익절", result["sells"][0]["reason"])

    def test_fast_take_profit_takes_precedence_over_partial_and_trailing(self):
        """+5% 전량 익절이 먼저 걸리므로 +7% 분할·트레일링까지 갈 일이 없다."""
        self.hold(dip=True)
        paper_store.mark_partial_tp("AAA", account_id=1)       # 이미 1차 익절을 한 포지션
        first = self.run_us({"AAA": price_for(9.0, 10.0, 100.0)})
        self.assertEqual(len(first["sells"]), 1)
        self.assertIn("빠른 익절", first["sells"][0]["reason"])
        self.assertAlmostEqual(float(first["sells"][0]["shares"]), 10.0, places=4)

    def test_approved_dip_candidate_keeps_the_flag(self):
        """Top 3 승인 모드로 저점 후보를 사도 표식이 남아 +5% 빠른 익절 대상이 된다."""
        created = paper_store.create_pending_approvals([{
            "side": "BUY", "ticker": "AAA", "market": "US", "name": "AAA",
            "currency": "USD", "base_price": 90.0, "amount_krw": 300_000, "fraction": 1.0,
            "reason": f"{dip_entry.DIP_TAG} 저점 후보 1종목 중 1위 · RSI 26.0 — 반등 기대",
            "ai_source": "gemini",
        }], account_id=1, user_id=1)
        approval = created[0]
        result = paper_trading.approve_pending(
            approval["id"], user_id=1, market="US",
            price_fn=self.prices({"AAA": 90.0}), fx_fn=self.fx())
        self.assertEqual(result["trade"]["side"], "BUY")
        self.assertTrue(paper_store.get_position("AAA", account_id=1)["dip_entry"])

    def test_end_to_end_dip_buy_then_fast_take_profit(self):
        """하락장에서 저점매수로 산 포지션이 다음 실행에서 +5%에 전량 익절된다."""
        dip_row = {"ticker": "AAA", "name": "AAA", "currency": "USD", "price": 100.0,
                   "quant_score": 55.0, "signals": ["RSI 26.0 과매도"], "rsi14": 26.0,
                   "ma20": 110.0, "dip_entry": True, "dip_rank": 1, "dip_total": 1,
                   "dip_below_ma20_pct": -9.09}
        bought = paper_trading.run(
            market="US", force=True,
            ai_call=self.ai({"sells": [], "buys": [{"ticker": "AAA", "amount_krw": 300_000,
                                                    "reason": "반등"}]}),
            candidate_fn=self.pool({"US": []}), dip_fn=self.dip_pool([dip_row]),
            price_fn=self.prices({"AAA": 100.0}), fx_fn=self.fx(),
            regime_fn=lambda scope: dict(BEAR))
        self.assertEqual(len(bought["buys"]), 1, bought["skipped"])
        position = paper_store.get_position("AAA", account_id=1)
        self.assertTrue(position["dip_entry"])
        shares = float(position["shares"])
        # 다음 실행 — 지수가 회복돼 중립이어도 저점매수 표식은 그대로라 +5%에서 전량 익절된다.
        result = self.run_us({"AAA": price_for(5.3, shares, 100.0)})
        self.assertEqual(len(result["sells"]), 1, result["sells"])
        self.assertIn("빠른 익절", result["sells"][0]["reason"])
        self.assertEqual(paper_store.list_positions(account_id=1), [])


# ---------------------------------------------------------------------------
# 5. 저장·호환
# ---------------------------------------------------------------------------


class DipStorageTests(PaperDipCase):
    def test_buy_records_the_flag_on_the_position(self):
        paper_store.add_position("AAA", "US", "USD", 1.0, 100.0, FX, 130_000.0,
                                 account_id=1, dip_entry=True)
        self.assertTrue(paper_store.get_position("AAA", account_id=1)["dip_entry"])
        paper_store.add_position("BBB", "US", "USD", 1.0, 100.0, FX, 130_000.0, account_id=1)
        self.assertFalse(paper_store.get_position("BBB", account_id=1)["dip_entry"])

    def test_flag_survives_an_additional_normal_buy(self):
        paper_store.add_position("AAA", "US", "USD", 1.0, 100.0, FX, 130_000.0,
                                 account_id=1, dip_entry=True)
        paper_store.add_position("AAA", "US", "USD", 1.0, 100.0, FX, 130_000.0, account_id=1)
        position = paper_store.get_position("AAA", account_id=1)
        self.assertTrue(position["dip_entry"])
        self.assertAlmostEqual(position["shares"], 2.0)

    def test_schema_has_the_column_for_both_backends(self):
        self.assertIn("dip_entry", paper_store._SQLITE_SCHEMA)
        self.assertIn("dip_entry", paper_store._PG_SCHEMA)

    def test_old_database_gains_the_column_without_losing_rows(self):
        """구버전 SQLite 파일(dip_entry 없는 positions)을 열면 컬럼만 더해지고 보유는 남는다."""
        legacy = os.path.join(self._tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.executescript(paper_store._SQLITE_SCHEMA)      # 현재 스키마로 만든 뒤
        conn.execute("INSERT INTO paper_account (id, user_id, market_scope, initial_cash_krw,"
                     " cash_krw) VALUES (1, 1, 'US', 1000000, 900000)")
        conn.execute("INSERT INTO paper_positions (account_id, ticker, market, currency, shares,"
                     " avg_price, fx_rate, cost_krw) VALUES (1, 'AAA', 'US', 'USD', 1, 100, 1300, 130000)")
        conn.execute("ALTER TABLE paper_positions DROP COLUMN dip_entry")   # v2.33까지의 모양
        conn.commit()
        conn.close()

        positions = paper_store.list_positions(legacy, account_id=1)
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["ticker"], "AAA")
        self.assertFalse(positions[0]["dip_entry"])
        conn = sqlite3.connect(legacy)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(paper_positions)")}
        conn.close()
        self.assertIn("dip_entry", columns)

    def test_status_positions_carry_the_flag(self):
        paper_store.add_position("AAA", "US", "USD", 1.0, 100.0, FX, 130_000.0,
                                 account_id=1, dip_entry=True)
        status = paper_trading.status(market="US", price_fn=self.prices({"AAA": 100.0}),
                                      fx_fn=self.fx(), use_cache=False)
        self.assertTrue(status["positions"][0]["dip_entry"])
        self.assertEqual(status["rules"]["dip_take_profit_pct"], dip_entry.TAKE_PROFIT_PCT)


if __name__ == "__main__":
    unittest.main()
