"""지수 기반 시장 상태(레짐) — 판정·폴백·하락장 매수 제한(v2.28).

다루는 것
1. `classify`: 상승장/중립/하락장 경계(20일선 ±0.5%, 최근 5일 수익률)와 일봉 부족 처리
2. `detect`: 주입한 일봉으로 판정하고 `REGIME_TTL` 동안 캐시를 재사용한다
3. `buy_limits`: 하락장에서만 매수 금액 50%·최대 1종목·현금 35% 바닥
4. `run(regime_fn=...)`: 하락장이면 두 번째 매수 차단·금액 축소·현금 바닥 준수, 결과에 `market_regime`
5. 중립장은 기존 규칙 그대로(매수 2건)
6. `/api/paper/status` 응답에 `market_regime`이 실린다(주입 경로)

실행: python -m pytest tests/test_paper_market_regime.py -q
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

import market_regime  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402


def frame_from(closes):
    """종가 목록 → 야후 일봉과 같은 모양의 DataFrame(Close만 쓴다)."""
    index = pd.date_range("2026-01-01", periods=len(closes), freq="D")
    return pd.DataFrame({"Close": closes}, index=index)


def us(ticker, price=100.0, score=80.0, sector=None):
    row = {"ticker": ticker, "name": ticker, "currency": "USD", "price": price,
           "quant_score": score, "signals": ["정배열일치"], "rsi14": 55.0,
           "trend": "정배열", "price_source": "test"}
    if sector:
        row["sector"] = sector
    return row


NEUTRAL = market_regime.neutral("US", reason="test")
BEAR = {"market": "US", "index": "S&P 500", "symbol": "^GSPC", "regime": "bear",
        "emoji": "🛡️", "label": "하락장 · 현금 방어", "available": True, "reason": "ok",
        "note": "지수가 20일선 3.0% 아래, 최근 5일 -2.0% — 현금 35% 유지·매수 금액 50%로 줄입니다.",
        "close": 6000.0, "ma20": 6200.0, "above_ma20_pct": -3.2, "ret5_pct": -2.0,
        "ret20_pct": -4.0}
BULL = {"market": "US", "index": "S&P 500", "symbol": "^GSPC", "regime": "bull",
        "emoji": "📈", "label": "상승장", "available": True, "reason": "ok",
        "note": "지수가 20일선 2.0% 위, 최근 5일 +1.5% — 기존 규칙대로 매수합니다.",
        "close": 6400.0, "ma20": 6274.0, "above_ma20_pct": 2.01, "ret5_pct": 1.5,
        "ret20_pct": 4.0}


def trade_settle(result: dict) -> float:
    """첫 매수 체결의 총지출(수수료 포함, 원) — 하락장 금액 축소 검증용."""
    return float(result["buys"][0].get("settle_krw") or 0.0)


class ClassifyTests(unittest.TestCase):
    def setUp(self):
        market_regime.clear_cache()

    def test_bull_when_above_band_and_5day_up(self):
        closes = [100 + i * 0.5 for i in range(30)]     # 꾸준한 상승
        judged = market_regime.classify(closes)
        self.assertEqual(judged["regime"], "bull")
        self.assertTrue(judged["available"])
        self.assertGreater(judged["above_ma_pct"], 0.5)
        self.assertGreater(judged["ret5_pct"], 0)

    def test_bear_when_below_band_and_5day_down(self):
        closes = [130 - i * 0.8 for i in range(30)]     # 꾸준한 하락
        judged = market_regime.classify(closes)
        self.assertEqual(judged["regime"], "bear")
        self.assertLess(judged["above_ma_pct"], -0.5)
        self.assertLess(judged["ret5_pct"], 0)

    def test_neutral_inside_band(self):
        closes = [100.0] * 30                            # 20일선과 같다 → 경계 안쪽
        judged = market_regime.classify(closes)
        self.assertEqual(judged["regime"], "neutral")
        self.assertTrue(judged["available"])

    def test_not_enough_history_falls_back_to_neutral(self):
        judged = market_regime.classify([100.0] * 10)
        self.assertEqual(judged["regime"], "neutral")
        self.assertFalse(judged["available"])
        self.assertEqual(judged["reason"], "not_enough_history")
        self.assertIsNone(judged["above_ma_pct"])

    def test_empty_is_neutral(self):
        judged = market_regime.classify([])
        self.assertEqual(judged["regime"], "neutral")
        self.assertFalse(judged["available"])

    def test_buy_limits_only_for_bear(self):
        bear = market_regime.buy_limits("bear")
        self.assertEqual(bear["scale"], market_regime.BEAR_BUY_SCALE)
        self.assertEqual(bear["max_buys"], market_regime.BEAR_MAX_BUYS)
        self.assertEqual(bear["cash_floor_ratio"], market_regime.BEAR_CASH_TARGET)
        for other in (BULL, NEUTRAL, "neutral", None):
            limits = market_regime.buy_limits(other)
            self.assertEqual(limits["scale"], 1.0)
            self.assertIsNone(limits["max_buys"])
            self.assertEqual(limits["cash_floor_ratio"], 0.0)


class DetectTests(unittest.TestCase):
    def setUp(self):
        market_regime.clear_cache()
        self.addCleanup(market_regime.clear_cache)

    def test_detect_uses_injected_history_and_caches(self):
        calls = []

        def fake_history(symbol, period):
            calls.append((symbol, period))
            return frame_from([130 - i * 0.8 for i in range(30)])

        first = market_regime.detect("US", history_fn=fake_history)
        second = market_regime.detect("US", history_fn=fake_history)
        self.assertEqual(len(calls), 1)              # 캐시 재사용 — 두 번째는 조회 안 함
        self.assertEqual(first["symbol"], "^GSPC")
        self.assertEqual(first["regime"], "bear")
        self.assertEqual(first["label"], "하락장 · 현금 방어")
        self.assertEqual(first["buy_scale_pct"], 50)
        self.assertEqual(first["cash_target_pct"], 35)
        self.assertEqual(second["regime"], first["regime"])

    def test_detect_failure_is_neutral_and_short_cached(self):
        def boom(symbol, period):
            raise RuntimeError("yahoo down")

        data = market_regime.detect("KR", history_fn=boom)
        self.assertEqual(data["regime"], "neutral")
        self.assertFalse(data["available"])
        self.assertEqual(data["symbol"], "^KS11")
        self.assertIn("기존 규칙", data["note"])

    def test_korean_index_symbol(self):
        calls = []

        def fake_history(symbol, period):
            calls.append(symbol)
            return frame_from([100 + i * 0.6 for i in range(30)])

        market_regime.detect("KR", history_fn=fake_history)
        self.assertEqual(calls, ["^KS11"])


class RunWithRegimeTests(unittest.TestCase):
    """실제 `run()`에 레짐을 주입해 매수 제한이 체결에 반영되는지 본다."""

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

    def candidates(self, rows_by_market):
        def _fn(market, criteria, top_n=-1, **kwargs):
            return list(rows_by_market.get(market) or [])
        return _fn

    def prices(self, mapping):
        def _fn(tickers):
            found = {sym: mapping[sym] for sym in tickers if sym in mapping}
            return found, {sym: "test" for sym in found}
        return _fn

    def ai(self, payload):
        return lambda prompt: json.dumps(payload, ensure_ascii=False)

    def two_buys(self):
        return self.ai({"sells": [], "buys": [
            {"ticker": "AAPL", "amount_krw": 300_000, "reason": "정배열 상승"},
            {"ticker": "MSFT", "amount_krw": 300_000, "reason": "거래량 급증"},
        ]})

    def test_bear_limits_to_one_buy_and_halves_amount(self):
        # 하락장에서는 후보 풀이 저점매수(`dip_fn`)로 바뀌므로 그 자리에도 같은 후보를 준다.
        rows = [us("AAPL", 100), us("MSFT", 200)]
        result = paper_trading.run(
            market="US", force=True, ai_call=self.two_buys(),
            candidate_fn=self.candidates({"US": rows}),
            dip_fn=self.candidates({"US": rows}),
            price_fn=self.prices({"AAPL": 100, "MSFT": 200}),
            fx_fn=lambda: {"rate": 1300.0, "source": "test"},
            regime_fn=lambda scope: dict(BEAR))
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertTrue(result["dip_mode"])
        # 30만 원의 50% = 15만 원(수수료 포함). 주수 내림이라 조금 작다.
        self.assertLessEqual(trade_settle(result), 150_000.0 + 1)
        self.assertGreater(trade_settle(result), 140_000.0)
        reasons = [row["reason"] for row in result["skipped"]]
        self.assertTrue(any("하락장 방어" in reason for reason in reasons), reasons)
        self.assertEqual(result["market_regime"]["regime"], "bear")
        self.assertEqual(result["buy_limits"]["max_buys"], 1)
        self.assertTrue(any("하락장" in note for note in result["notes"]))

    def test_bear_respects_cash_floor(self):
        # 현금 30만 원 + 보유 65만 원(총자산 95만 원) — 하락장 현금 바닥은 총자산의 35%인
        # 33.25만 원이라 지금 현금으로는 여유가 없다. 매수를 건너뛰고 현금을 지켜야 한다.
        paper_store.add_position("TSLA", "US", "USD", 5.0, 100.0, 1300.0, 650_000.0,
                                 account_id=1)
        paper_store.update_account({"cash_krw": 300_000}, account_id=1)
        rows = [us("AAPL", 100), us("MSFT", 200)]
        result = paper_trading.run(
            market="US", force=True, ai_call=self.two_buys(),
            candidate_fn=self.candidates({"US": rows}),
            dip_fn=self.candidates({"US": rows}),
            price_fn=self.prices({"AAPL": 100, "MSFT": 200, "TSLA": 100}),
            fx_fn=lambda: {"rate": 1300.0, "source": "test"},
            regime_fn=lambda scope: dict(BEAR))
        self.assertEqual(len(result["buys"]), 0, result["buys"])
        reasons = [row["reason"] for row in result["skipped"]]
        self.assertTrue(any("하락장 방어" in reason and "유지" in reason for reason in reasons),
                        reasons)
        self.assertGreaterEqual(paper_store.get_account(1)["cash_krw"], 300_000.0)

    def test_neutral_keeps_both_buys(self):
        result = paper_trading.run(
            market="US", force=True, ai_call=self.two_buys(),
            candidate_fn=self.candidates({"US": [us("AAPL", 100), us("MSFT", 200)]}),
            price_fn=self.prices({"AAPL": 100, "MSFT": 200}),
            fx_fn=lambda: {"rate": 1300.0, "source": "test"},
            regime_fn=lambda scope: dict(NEUTRAL))
        self.assertEqual(len(result["buys"]), 2, result["skipped"])
        self.assertEqual(result["market_regime"]["regime"], "neutral")
        self.assertTrue(all("하락장" not in row["reason"] for row in result["skipped"]))

    def test_bull_keeps_both_buys(self):
        result = paper_trading.run(
            market="US", force=True, ai_call=self.two_buys(),
            candidate_fn=self.candidates({"US": [us("AAPL", 100), us("MSFT", 200)]}),
            price_fn=self.prices({"AAPL": 100, "MSFT": 200}),
            fx_fn=lambda: {"rate": 1300.0, "source": "test"},
            regime_fn=lambda scope: dict(BULL))
        self.assertEqual(len(result["buys"]), 2, result["skipped"])
        self.assertEqual(result["market_regime"]["regime"], "bull")

    def test_prompt_carries_regime_and_sector_rules(self):
        captured = {}

        def ai_call(prompt):
            captured["prompt"] = prompt
            return json.dumps({"sells": [], "buys": []}, ensure_ascii=False)

        rows = [us("AAPL", 100, sector="Information Technology")]
        paper_trading.run(
            market="US", force=True, ai_call=ai_call,
            candidate_fn=self.candidates({"US": rows}),
            dip_fn=self.candidates({"US": rows}),
            price_fn=self.prices({"AAPL": 100}),
            fx_fn=lambda: {"rate": 1300.0, "source": "test"},
            regime_fn=lambda scope: dict(BEAR))
        prompt = captured["prompt"]
        self.assertIn("시장 상태(S&P 500)", prompt)
        self.assertIn("하락장 방어 중", prompt)
        self.assertIn("하락장 저점매수 모드", prompt)
        self.assertIn("섹터 분산", prompt)

    def test_status_includes_market_regime(self):
        status = paper_trading.status(market="US", use_cache=False,
                                      regime_fn=lambda scope: dict(BEAR))
        self.assertEqual(status["market_regime"]["regime"], "bear")
        self.assertEqual(status["market_regime"]["index"], "S&P 500")


if __name__ == "__main__":
    unittest.main()
