"""자동(장세 맞춤) 전략 — v2.35 테스트.

다루는 것
1. 기본값·라벨: 신규 계좌 기본 전략이 `auto`(자동(장세 맞춤)), 기존 고정 전략은 그대로 유지
2. 장세 판별 → 당일 동작: bull=모멘텀 · neutral=신규 매수 대기(보유 매도만) · bear=과매도 저점매수
3. 실행(`run`): 후보 수집 경로·매수 사유 표식·관망 사유·자동 실행 관망 알림 자격
4. 저장·응답: `status`·`review`·프롬프트에 전략 라벨과 오늘의 자동 모드가 실린다
5. 지수 판정 불가(`available=False`)면 기존 원칙대로 모멘텀 규칙으로 진행(fallback)

실행: python -m pytest tests/test_paper_auto_strategy.py -q
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dip_entry  # noqa: E402
import market_regime  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

SEED = 1_000_000.0
FX = 1300.0

BULL = {"market": "US", "index": "S&P 500", "symbol": "^GSPC", "regime": "bull",
        "emoji": "📈", "label": "상승장", "available": True, "reason": "ok",
        "note": "지수가 20일선 2.0% 위, 최근 5일 +1.5% — 기존 규칙대로 매수합니다.",
        "close": 6400.0, "ma20": 6274.0, "above_ma20_pct": 2.01, "ret5_pct": 1.5,
        "ret20_pct": 4.0}
# 실제 중립 판정(지수 일봉은 받았는데 방향이 뚜렷하지 않은 경우) — available=True
NEUTRAL = {"market": "US", "index": "S&P 500", "symbol": "^GSPC", "regime": "neutral",
           "emoji": "⚖️", "label": "중립", "available": True, "reason": "ok",
           "note": "지수가 20일선에서 0.5% 안쪽(+0.1%), 최근 5일 +0.2% — 방향이 뚜렷하지 않습니다.",
           "close": 6200.0, "ma20": 6194.0, "above_ma20_pct": 0.1, "ret5_pct": 0.2,
           "ret20_pct": 1.0}
BEAR = {"market": "US", "index": "S&P 500", "symbol": "^GSPC", "regime": "bear",
        "emoji": "🛡️", "label": "하락장 · 현금 방어", "available": True, "reason": "ok",
        "note": "지수가 20일선 3.0% 아래, 최근 5일 -2.0% — 현금 35% 유지·매수 금액 50%로 줄입니다.",
        "close": 6000.0, "ma20": 6200.0, "above_ma20_pct": -3.2, "ret5_pct": -2.0,
        "ret20_pct": -4.0}
UNAVAILABLE = market_regime.neutral("US", reason="injected_path")   # available=False


def candidate_row(ticker, price=100.0, rsi=55.0, score=80.0):
    return {"ticker": ticker, "name": ticker, "currency": "USD", "price": price,
            "quant_score": score, "signals": ["정배열일치"], "rsi14": rsi, "ma20": price,
            "trend": "정배열", "price_source": "test", "sector": None}


def dip_row(ticker="AAA", price=90.0, rsi=26.4, rank=1, total=3):
    return {"ticker": ticker, "name": ticker, "currency": "USD", "price": price,
            "quant_score": 55.0, "signals": ["RSI 26.4 과매도"], "rsi14": rsi,
            "ma20": 100.0, "dip_entry": True, "dip_rank": rank, "dip_total": total,
            "dip_below_ma20_pct": -10.0, "price_source": "test"}


def price_for(net_pct, shares, cost_price, fx=FX, buy_fee=0.0015, sell_fee=0.0015):
    """목표 순수익률(%)이 되는 현재가 — 수수료·환차를 넣은 `net_pnl_pct` 기준으로 역산한다."""
    cost = shares * cost_price * fx * (1 + buy_fee)
    market_value = cost * (1 + net_pct / 100.0) / (1 - sell_fee)
    return round(market_value / (shares * fx), 6)


# ---------------------------------------------------------------------------
# 1. 기본값·라벨·헬퍼
# ---------------------------------------------------------------------------


class DefaultsTests(unittest.TestCase):
    def test_auto_is_the_new_default_strategy(self):
        self.assertEqual(paper_store.DEFAULT_STRATEGY, "auto")
        self.assertIn("auto", paper_store.STRATEGIES)
        self.assertEqual(paper_store.STRATEGY_LABELS["auto"], "자동(장세 맞춤)")
        # 기존 고정 전략은 그대로 남아 있다(수동 고정용).
        for name in ("balanced", "momentum", "value", "oversold"):
            self.assertIn(name, paper_store.STRATEGIES)
            self.assertIn(name, paper_store.STRATEGY_LABELS)

    def test_schema_defaults_for_new_databases_are_auto(self):
        """새 DB의 계좌 테이블 기본값만 auto — 기존 DB 테이블은 CREATE IF NOT EXISTS라 그대로다."""
        self.assertIn("strategy         TEXT    NOT NULL DEFAULT 'auto'", paper_store._SQLITE_SCHEMA)
        self.assertIn("strategy         TEXT    NOT NULL DEFAULT 'auto'", paper_store._PG_SCHEMA)

    def test_strategy_criteria_description_exists(self):
        text = paper_trading.STRATEGY_CRITERIA["auto"]
        self.assertIn("자동", text)
        self.assertEqual(paper_trading.criteria_for("auto"), text)
        self.assertIn("모멘텀", text)

    def test_auto_modes_follow_the_market_regime(self):
        self.assertEqual(paper_trading.auto_strategy_mode(BULL), "momentum")
        self.assertEqual(paper_trading.auto_strategy_mode(NEUTRAL), "hold")
        self.assertEqual(paper_trading.auto_strategy_mode(BEAR), "dip")
        # 지수 판정 불가(available=False)는 기존 원칙대로 기존 규칙(모멘텀)으로 진행한다.
        self.assertEqual(paper_trading.auto_strategy_mode(UNAVAILABLE), "fallback")
        # 문자열로도 받는다 — 명시적인 neutral 문자열은 대기.
        self.assertEqual(paper_trading.auto_strategy_mode("bull"), "momentum")
        self.assertEqual(paper_trading.auto_strategy_mode("bear"), "dip")
        self.assertEqual(paper_trading.auto_strategy_mode("neutral"), "hold")
        self.assertEqual(paper_trading.auto_strategy_mode(None), "hold")
        for mode in ("momentum", "hold", "dip", "fallback"):
            self.assertIn(mode, paper_trading.AUTO_STRATEGY_LABELS)

    def test_auto_resolves_screener_criteria_by_regime(self):
        self.assertEqual(paper_trading.strategy_criteria("auto", BULL),
                         paper_trading.STRATEGY_CRITERIA["momentum"])
        self.assertEqual(paper_trading.strategy_criteria("auto", BEAR),
                         paper_trading.STRATEGY_CRITERIA["oversold"])
        self.assertEqual(paper_trading.strategy_criteria("auto", UNAVAILABLE),
                         paper_trading.STRATEGY_CRITERIA["momentum"])
        # 고정 전략은 장세와 상관없이 기존 조건 그대로다.
        for name in ("balanced", "momentum", "value", "oversold"):
            for regime in (BULL, NEUTRAL, BEAR):
                self.assertEqual(paper_trading.strategy_criteria(name, regime),
                                 paper_trading.STRATEGY_CRITERIA[name])

    def test_reason_prefix_names_the_auto_strategy(self):
        self.assertIn("자동(장세 맞춤)", paper_trading.auto_reason_prefix("momentum"))
        self.assertIn("상승장 모멘텀", paper_trading.auto_reason_prefix("momentum"))
        self.assertIn("하락장 저점매수", paper_trading.auto_reason_prefix("dip"))
        self.assertIn("자동(장세 맞춤)", paper_trading.auto_reason_prefix(None))


class AutoCase(unittest.TestCase):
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

    def pool(self, rows, calls=None, criteria_seen=None):
        def _fn(market, criteria, top_n=paper_trading.CANDIDATES_PER_MARKET):
            if calls is not None:
                calls.append({"market": market, "criteria": criteria})
            if criteria_seen is not None:
                criteria_seen.append(criteria)
            return list(rows or [])
        return _fn


# ---------------------------------------------------------------------------
# 2. 실행 — 상승장=모멘텀 / 중립장=신규 매수 대기·매도만 / 하락장=저점매수
# ---------------------------------------------------------------------------


class AutoBullTests(AutoCase):
    def run_bull(self, ai_payload=None, rows=None, regime=None, ai_call=None):
        normal_calls, dip_calls = [], []
        result = paper_trading.run(
            market="US", force=True,
            ai_call=ai_call or self.ai(ai_payload or {
                "sells": [], "buys": [{"ticker": "MSFT", "amount_krw": 300_000,
                                       "reason": "정배열 상승 추세"}]}),
            candidate_fn=self.pool(rows if rows is not None else [candidate_row("MSFT", 200.0)],
                                   calls=normal_calls),
            dip_fn=self.pool([], calls=dip_calls),
            price_fn=self.prices({"MSFT": 200.0, "AAA": 90.0}), fx_fn=self.fx(),
            regime_fn=lambda scope: dict(regime or BULL))
        return result, normal_calls, dip_calls

    def test_bull_uses_momentum_criteria_and_buys(self):
        result, normal_calls, dip_calls = self.run_bull()
        self.assertEqual(result["strategy"], "auto")
        self.assertEqual(result["strategy_label"], "자동(장세 맞춤)")
        self.assertEqual(result["auto_strategy_mode"], "momentum")
        self.assertEqual(len(normal_calls), 1, "상승장에서는 모멘텀 후보를 부른다")
        self.assertEqual(normal_calls[0]["criteria"],
                         paper_trading.STRATEGY_CRITERIA["momentum"])
        self.assertEqual(dip_calls, [], "상승장에서는 저점매수 후보를 부르지 않는다")
        self.assertFalse(result["dip_mode"])
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        trade = result["buys"][0]
        self.assertIn("자동(장세 맞춤)", trade["reason"])
        self.assertIn("상승장 모멘텀", trade["reason"])
        self.assertNotIn(dip_entry.DIP_TAG, trade["reason"])
        self.assertFalse(paper_store.get_position("MSFT", account_id=1)["dip_entry"])
        self.assertTrue(any("상승장이라 모멘텀" in note for note in result["notes"]))

    def test_bull_quant_fallback_reason_is_tagged(self):
        result, _, _ = self.run_bull(
            ai_call=lambda prompt: (_ for _ in ()).throw(RuntimeError("gemini down")))
        self.assertEqual(result["ai_source"], "quant")
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertIn("[자동(장세 맞춤)·상승장 모멘텀]", result["buys"][0]["reason"])
        self.assertIn("후보 1종목 중 1위", result["buys"][0]["reason"])

    def test_bull_prompt_describes_auto_momentum_mode(self):
        captured = {}

        def ai_call(prompt):
            captured["prompt"] = prompt
            return json.dumps({"sells": [], "buys": []}, ensure_ascii=False)

        self.run_bull(ai_call=ai_call)
        prompt = captured["prompt"]
        self.assertIn("자동(장세 맞춤)", prompt)
        self.assertIn("전략 자동(장세 맞춤)", prompt)
        self.assertIn("상승장 → 모멘텀", prompt)


class AutoNeutralTests(AutoCase):
    def run_neutral(self, ai_payload=None, rows=None, price_map=None, regime=None,
                    ai_call=None):
        normal_calls, dip_calls = [], []
        result = paper_trading.run(
            market="US", force=True,
            ai_call=ai_call or self.ai(ai_payload or {
                "sells": [], "buys": [{"ticker": "MSFT", "amount_krw": 300_000,
                                       "reason": "싸 보인다"}],
                "market_note": "신규 매수는 대기"}),
            candidate_fn=self.pool(rows if rows is not None else [candidate_row("MSFT", 200.0)],
                                   calls=normal_calls),
            dip_fn=self.pool([], calls=dip_calls),
            price_fn=self.prices(price_map or {"MSFT": 200.0}), fx_fn=self.fx(),
            regime_fn=lambda scope: dict(regime or NEUTRAL))
        return result, normal_calls, dip_calls

    def hold_position(self, ticker="AAA", shares=10.0, price=100.0, dip=False):
        paper_store.add_position(ticker, "US", "USD", shares, price, FX, shares * price * FX,
                                 reason="[수동 매수]", account_id=1, dip_entry=dip)
        paper_store.update_account({"cash_krw": 5_000_000}, account_id=1)

    def test_neutral_skips_new_buys_and_records_hold_reason(self):
        result, normal_calls, dip_calls = self.run_neutral()
        self.assertEqual(result["auto_strategy_mode"], "hold")
        self.assertEqual(normal_calls, [], "중립장에서는 신규 매수 후보를 모으지 않는다")
        self.assertEqual(dip_calls, [])
        self.assertEqual(result["buys"], [])
        self.assertEqual(result["sells"], [])
        self.assertTrue(result["hold"])
        self.assertIn("장세 중립으로 신규 매수 대기", result["hold_reason"])
        self.assertTrue(any("장세 중립으로 신규 매수 대기" in note for note in result["notes"]))
        self.assertTrue(any("자동(장세 맞춤)" in note for note in result["notes"]))
        # AI가 사겠다고 해도(후보가 없으니 호출되지 않지만) 현금은 그대로다.
        self.assertEqual(paper_store.get_account(1)["cash_krw"], SEED)
        self.assertTrue(paper_trading._is_hold_run(result),
                        "자동 실행이 중립장 대기를 관망 알림 대상으로 본다")

    def test_neutral_still_runs_stop_loss_on_existing_positions(self):
        self.hold_position(dip=False)
        result, normal_calls, _ = self.run_neutral(
            price_map={"AAA": price_for(-6.0, 10.0, 100.0)})
        self.assertEqual(normal_calls, [])
        self.assertEqual(len(result["sells"]), 1, result["sells"])
        self.assertIn("손절", result["sells"][0]["reason"])
        self.assertFalse(result["hold"], "매도가 체결됐으면 관망이 아니다")
        self.assertTrue(paper_store.list_positions(account_id=1) == [])

    def test_neutral_still_runs_fast_take_profit_on_dip_positions(self):
        self.hold_position(dip=True)
        result, _, _ = self.run_neutral(price_map={"AAA": price_for(5.2, 10.0, 100.0)})
        self.assertEqual(len(result["sells"]), 1, result["sells"])
        self.assertIn("빠른 익절", result["sells"][0]["reason"])
        self.assertIn(dip_entry.DIP_TAG, result["sells"][0]["reason"])

    def test_neutral_asks_ai_for_sells_only_and_ignores_buy_proposals(self):
        self.hold_position(dip=False)
        captured = {}

        def ai_call(prompt):
            captured["prompt"] = prompt
            return json.dumps({"sells": [], "buys": [{"ticker": "MSFT", "amount_krw": 300_000,
                                                      "reason": "매수하고 싶다"}],
                               "market_note": "보유 유지"}, ensure_ascii=False)

        result, _, _ = self.run_neutral(price_map={"AAA": 100.0, "MSFT": 200.0}, ai_call=ai_call)
        prompt = captured["prompt"]
        self.assertIn("이번 실행에서 이 계좌는 **매도만** 한다", prompt)
        self.assertIn("자동(장세 맞춤)", prompt)
        self.assertIn("중립장 → 신규 매수 대기", prompt)
        self.assertNotIn("1~2종목(후보가 여럿이면 2~3종목)", prompt)
        self.assertEqual(result["buys"], [])
        self.assertTrue(result["hold"])
        self.assertIn("장세 중립으로 신규 매수 대기", result["hold_reason"])
        self.assertEqual(len(paper_store.list_positions(account_id=1)), 1)

    def test_neutral_ai_sell_decision_is_executed(self):
        self.hold_position(dip=False)
        result, _, _ = self.run_neutral(
            price_map={"AAA": 101.0},
            ai_payload={"sells": [{"ticker": "AAA", "fraction": 1.0, "reason": "추세 이탈"}],
                        "buys": [{"ticker": "MSFT", "amount_krw": 300_000, "reason": "매수"}]})
        self.assertEqual(len(result["sells"]), 1, result["sells"])
        self.assertIn("AI 매도 판단: 추세 이탈", result["sells"][0]["reason"])
        self.assertEqual(result["buys"], [])
        self.assertFalse(result["hold"])

    def test_neutral_with_only_buy_mode_skips_ai_prompt_entirely(self):
        """매수만 하는 계좌가 중립장이면 할 수 있는 판단이 없다 — AI 호출 없이 대기한다."""
        paper_store.update_account({"auto_mode": "buy_only"}, account_id=1)
        called = {"ai": 0}

        def ai_call(prompt):
            called["ai"] += 1
            return json.dumps({"sells": [], "buys": []}, ensure_ascii=False)

        result, _, _ = self.run_neutral(ai_call=ai_call)
        self.assertEqual(called["ai"], 0)
        self.assertTrue(result["hold"])
        self.assertIn("장세 중립으로 신규 매수 대기", result["hold_reason"])


class AutoBearTests(AutoCase):
    def run_bear(self, ai_payload, rows, price_map=None, candidate_rows=None):
        normal_calls, dip_calls = [], []
        result = paper_trading.run(
            market="US", force=True, ai_call=self.ai(ai_payload),
            candidate_fn=self.pool(candidate_rows or [], calls=normal_calls),
            dip_fn=self.pool(rows, calls=dip_calls),
            price_fn=self.prices(price_map or {}), fx_fn=self.fx(),
            regime_fn=lambda scope: dict(BEAR))
        return result, normal_calls, dip_calls

    def test_bear_uses_dip_entry_mode_and_tags_reason(self):
        result, normal_calls, dip_calls = self.run_bear(
            {"sells": [], "buys": [{"ticker": "AAA", "amount_krw": 300_000,
                                    "reason": "20일선 이탈 뒤 거래량 감소"}]},
            [dip_row()], price_map={"AAA": 90.0},
            candidate_rows=[candidate_row("MSFT", 200.0)])
        self.assertEqual(result["auto_strategy_mode"], "dip")
        self.assertEqual(normal_calls, [], "하락장에서는 추세 추종 후보를 부르지 않는다")
        self.assertEqual(len(dip_calls), 1)
        self.assertEqual(dip_calls[0]["criteria"], paper_trading.STRATEGY_CRITERIA["oversold"])
        self.assertTrue(result["dip_mode"])
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        trade = result["buys"][0]
        self.assertTrue(trade["reason"].startswith("[자동(장세 맞춤)·하락장 저점매수]"))
        self.assertIn(dip_entry.DIP_TAG, trade["reason"])
        self.assertIn("RSI 26.4", trade["reason"])
        self.assertTrue(paper_store.get_position("AAA", account_id=1)["dip_entry"])
        self.assertTrue(any("과매도 저점매수" in note for note in result["notes"]))

    def test_bear_without_oversold_candidate_holds_cash(self):
        result, _, _ = self.run_bear({"sells": [], "buys": []}, [], price_map={})
        self.assertEqual(result["buys"], [])
        self.assertTrue(result["hold"])
        self.assertIn("과매도", result["hold_reason"])
        self.assertEqual(paper_store.get_account(1)["cash_krw"], SEED)

    def test_bear_prompt_explains_dip_mode_and_auto_strategy(self):
        captured = {}

        def ai_call(prompt):
            captured["prompt"] = prompt
            return json.dumps({"sells": [], "buys": []}, ensure_ascii=False)

        paper_trading.run(
            market="US", force=True, ai_call=ai_call,
            candidate_fn=self.pool([]), dip_fn=self.pool([dip_row()]),
            price_fn=self.prices({"AAA": 90.0}), fx_fn=self.fx(),
            regime_fn=lambda scope: dict(BEAR))
        prompt = captured["prompt"]
        self.assertIn("자동(장세 맞춤)", prompt)
        self.assertIn("하락장 → 과매도 저점매수", prompt)
        self.assertIn("하락장 저점매수 모드", prompt)


class AutoFallbackAndFixedTests(AutoCase):
    def test_unavailable_regime_falls_back_to_momentum_rules(self):
        normal_calls = []
        result = paper_trading.run(
            market="US", force=True,
            ai_call=self.ai({"sells": [], "buys": [{"ticker": "MSFT", "amount_krw": 300_000,
                                                    "reason": "추세 양호"}]}),
            candidate_fn=self.pool([candidate_row("MSFT", 200.0)], calls=normal_calls),
            dip_fn=self.pool([]),
            price_fn=self.prices({"MSFT": 200.0}), fx_fn=self.fx(),
            regime_fn=lambda scope: dict(UNAVAILABLE))
        self.assertEqual(result["auto_strategy_mode"], "fallback")
        self.assertEqual(len(normal_calls), 1)
        self.assertEqual(normal_calls[0]["criteria"],
                         paper_trading.STRATEGY_CRITERIA["momentum"])
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertIn("[자동(장세 맞춤)·판정 불가 모멘텀]", result["buys"][0]["reason"])
        self.assertTrue(any("지수 추세를 확인하지 못해" in note for note in result["notes"]))

    def test_fixed_strategy_keeps_old_rules_in_neutral_market(self):
        """balanced 등 기존 고정 전략은 중립장에서도 예전처럼 매수한다(자동 전략만 다르다)."""
        paper_store.update_account({"strategy": "balanced"}, account_id=1)
        result = paper_trading.run(
            market="US", force=True,
            ai_call=self.ai({"sells": [], "buys": [{"ticker": "MSFT", "amount_krw": 300_000,
                                                    "reason": "균형 잡힌 후보"}]}),
            candidate_fn=self.pool([candidate_row("MSFT", 200.0)]), dip_fn=self.pool([]),
            price_fn=self.prices({"MSFT": 200.0}), fx_fn=self.fx(),
            regime_fn=lambda scope: dict(NEUTRAL))
        self.assertEqual(result["strategy"], "balanced")
        self.assertIsNone(result["auto_strategy_mode"])
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertNotIn("자동(장세 맞춤)", result["buys"][0]["reason"])
        self.assertNotIn("장세 중립으로 신규 매수 대기", result["hold_reason"])

    def test_configure_accepts_auto_and_existing_accounts_are_not_overwritten(self):
        paper_store.update_account({"strategy": "balanced"}, account_id=2)
        paper_trading.configure(account="US", strategy="auto")
        self.assertEqual(paper_store.get_account("US")["strategy"], "auto")
        self.assertEqual(paper_store.get_account("KR")["strategy"], "balanced",
                         "다른 계좌의 기존 전략을 덮어쓰지 않는다")
        with self.assertRaises(ValueError):
            paper_trading.configure(account="US", strategy="nope")
        # 저장된 값이 알 수 없는 값이면 기본값(auto)으로 정규화된다.
        normalized = paper_store._normalize_account({"id": 1, "strategy": "legacy-unknown"})
        self.assertEqual(normalized["strategy"], "auto")


# ---------------------------------------------------------------------------
# 3. 응답·프롬프트·복기
# ---------------------------------------------------------------------------


class AutoStatusTests(AutoCase):
    def test_status_reports_auto_label_and_todays_mode(self):
        status = paper_trading.status(
            market="US", price_fn=self.prices({}), fx_fn=self.fx(), use_cache=False,
            regime_fn=lambda scope: dict(NEUTRAL))
        account = status["account"]
        self.assertEqual(account["strategy"], "auto")
        self.assertEqual(account["strategy_label"], "자동(장세 맞춤)")
        self.assertEqual(account["auto_strategy_mode"], "hold")
        self.assertEqual(account["auto_strategy_mode_label"], "중립장 → 신규 매수 대기")
        status_bull = paper_trading.status(
            market="US", price_fn=self.prices({}), fx_fn=self.fx(), use_cache=False,
            regime_fn=lambda scope: dict(BULL))
        self.assertEqual(status_bull["account"]["auto_strategy_mode"], "momentum")
        self.assertEqual(status_bull["account"]["auto_strategy_mode_label"], "상승장 → 모멘텀")

    def test_status_fixed_strategy_has_no_auto_mode(self):
        paper_store.update_account({"strategy": "value"}, account_id=1)
        status = paper_trading.status(
            market="US", price_fn=self.prices({}), fx_fn=self.fx(), use_cache=False,
            regime_fn=lambda scope: dict(BULL))
        self.assertEqual(status["account"]["strategy_label"], "가치(저PER)")
        self.assertIsNone(status["account"]["auto_strategy_mode"])

    def test_review_response_carries_strategy_label(self):
        out = paper_trading.review(market="US")
        self.assertEqual(out["strategy"], "auto")
        self.assertEqual(out["strategy_label"], "자동(장세 맞춤)")

    def test_prompt_for_auto_neutral_names_the_wait_mode(self):
        prompt = paper_trading.build_prompt(
            paper_store.get_account("US"), [], SEED, SEED, [], {"US": []},
            {"rate": FX, "source": "test"}, allow_buys=False, regime=NEUTRAL)
        self.assertIn("자동(장세 맞춤)", prompt)
        self.assertIn("중립장 → 신규 매수 대기", prompt)
        self.assertIn("신규 매수는 쉬고 기존 보유의 매도 판단만", prompt)


if __name__ == "__main__":
    unittest.main()
