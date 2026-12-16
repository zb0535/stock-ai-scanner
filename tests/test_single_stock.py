"""🎯 단일 종목 전용 탭 — 백테스트·판단·실행 어댑터·저장소 테스트 (v2.35).

다루는 것
1. **지표 순수 함수**: 이동평균·RSI·ATR%·장세 판정·ADR 프리미엄·동적 손절선
2. **백테스트 4종**: 장세 자동·추세 트레일링·저점 스윙·단순 보유 — 합성 일봉으로 진입·청산 확인
3. **ADR 프리미엄 스윙**: 본주·환율로 프리미엄을 계산해 싸면 사고 비싸면 판다
4. **1년/5년 캐시**: 같은 (티커·기간·본주)는 다시 계산하지 않는다(1시간 LRU, 최대 20건)
5. **판단 계산**: 총 배정 자산·보유 수량·평단가로 추천 수량·금액을 낸다(수수료 포함)
6. **실행 어댑터 3종**: signal_only / webhook(JSON POST) / kis_real(키 없으면 안전 스킵)
7. **CRUD**: 등록·수정·삭제, 입력 검증(예산·전략·ADR 비율·웹훅 주소)
8. **API**: 토큰 인증·저장·목록·삭제·즉시 판단(네트워크는 패치)

실행: python -m pytest tests/test_single_stock.py -q
"""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import single_stock  # noqa: E402

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - httpx 미설치
    TestClient = None

HEADER = "X-Paper-User-Token"


def make_bars(closes, highs=None, lows=None, start="2026-01-01", volume=None):
    """종가 목록 → 일봉 dict(`date`/`high`/`low`/`close`) — 하루씩 이어진 날짜를 붙인다."""
    base = datetime.strptime(start, "%Y-%m-%d")
    dates = [(base + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(len(closes))]
    highs = highs or [c * 1.01 for c in closes]
    lows = lows or [c * 0.99 for c in closes]
    return {"date": dates, "high": list(highs), "low": list(lows), "close": list(closes)}


def flat_then(start, days, step=0.0):
    """`start`에서 `step`씩 움직이는 종가 `days`개."""
    return [start + step * i for i in range(days)]


def loader_for(**frames):
    """`{티커: bars}` 로더 — 백테스트/판단의 `history_fn`·`bars_fn` 주입용."""
    def load(ticker, period="1y"):
        return frames.get(single_stock.normalize_ticker(ticker), {})
    return load


# ---------------------------------------------------------------------------
# 1. 지표 순수 함수
# ---------------------------------------------------------------------------


class IndicatorTests(unittest.TestCase):
    def test_sma_needs_a_full_window(self):
        series = single_stock.sma_series([1, 2, 3, 4, 5], 3)
        self.assertEqual(series[:2], [None, None])
        self.assertAlmostEqual(series[2], 2.0)
        self.assertAlmostEqual(series[4], 4.0)

    def test_rsi_is_100_when_price_only_rises(self):
        rsi = single_stock.rsi_series(flat_then(100, 30, 1.0), 14)
        self.assertIsNone(rsi[5])            # 아직 14개가 안 쌓였다
        self.assertAlmostEqual(rsi[-1], 100.0)

    def test_atr_pct_uses_the_gap_from_the_previous_close(self):
        bars = make_bars([100.0, 100.0], highs=[101.0, 108.0], lows=[99.0, 99.0])
        series = single_stock.atr_pct_series(bars["high"], bars["low"], bars["close"], 14)
        self.assertEqual(len(series), 2)
        self.assertIsNone(series[-1])        # 14개가 안 차면 ATR 없음

    def test_regime_series_marks_an_uptrend_as_bull_and_a_downtrend_as_bear(self):
        up = single_stock.regime_series(flat_then(100, 40, 1.0))
        down = single_stock.regime_series(flat_then(200, 40, -1.0))
        self.assertEqual(up[-1], "bull")
        self.assertEqual(down[-1], "bear")
        self.assertEqual(single_stock.regime_series([100.0] * 10)[-1], "neutral")

    def test_stop_loss_is_clamped_between_minus_3_and_minus_8(self):
        self.assertAlmostEqual(single_stock.stop_loss_pct(1.0), -3.0)
        self.assertAlmostEqual(single_stock.stop_loss_pct(2.5), -5.0)
        self.assertAlmostEqual(single_stock.stop_loss_pct(6.0), -8.0)
        self.assertAlmostEqual(single_stock.stop_loss_pct(None), -5.0)

    def test_adr_premium_matches_the_measured_skhy_case(self):
        # 2026-12-14 11:07 현우님 SKHY: 본주 1,199,000원 · 환율 1,320.38 · ADR $127.97(0.1주)
        self.assertAlmostEqual(
            single_stock.adr_premium_pct(127.97, 1_199_000, 1_320.38, 0.1), 40.92)
        self.assertAlmostEqual(
            single_stock.fair_adr_price_usd(1_199_000, 1_320.38, 0.1), 90.81)
        self.assertIsNone(single_stock.adr_premium_pct(None, 1_000_000, 1_300, 0.1))

    def test_ticker_and_market_normalization(self):
        self.assertEqual(single_stock.normalize_ticker("000660"), "000660.KS")
        self.assertEqual(single_stock.normalize_ticker(" skhy "), "SKHY")
        self.assertEqual(single_stock.infer_market("005930.KS"), "KR")
        self.assertEqual(single_stock.infer_market("SKHY"), "US")
        self.assertEqual(single_stock.infer_market("AAPL", "KR"), "KR")


# ---------------------------------------------------------------------------
# 2~3. 백테스트
# ---------------------------------------------------------------------------


class BacktestTests(unittest.TestCase):
    def setUp(self):
        single_stock.clear_cache()          # 백테스트 캐시는 프로세스 전역 — 테스트끼리 새로 계산
        self.addCleanup(single_stock.clear_cache)

    def test_buy_and_hold_doubles_with_no_drawdown(self):
        bars = make_bars(flat_then(100, 60, 2.0))
        stats = single_stock.simulate("buy_hold", bars)
        self.assertTrue(stats["available"])
        self.assertAlmostEqual(stats["total_return_pct"], 118.0, places=1)
        self.assertAlmostEqual(stats["mdd_pct"], 0.0)

    def test_dip_swing_buys_the_oversold_dip_and_takes_five_percent(self):
        # 30일 횡보 → 5일 급락(과매도) → 반등 → 다시 눌림
        closes = [100.0] * 30 + [80.0] * 5 + [84.0, 86.0, 88.0] + [88.0] * 10
        bars = make_bars(closes)
        stats = single_stock.simulate("dip_swing", bars)
        self.assertTrue(stats["available"])
        self.assertGreaterEqual(stats["trades"], 1)
        self.assertGreater(stats["total_return_pct"], 0.0)

    def test_trend_trailing_exits_when_price_gives_back_four_percent_from_peak(self):
        # 상승(정배열) → 고점 +10% → 5% 밀림 → 청산
        closes = flat_then(100, 30, 0.0)
        closes += [100.0, 103.0, 106.0, 110.0, 109.0, 107.0, 104.0] + [104.0] * 5
        bars = make_bars(closes)
        stats = single_stock.simulate("trend_trailing", bars)
        self.assertEqual(stats["trades"], 1)
        self.assertGreater(stats["total_return_pct"], 0.0)

    def test_auto_regime_only_buys_in_bull_or_bear_dips(self):
        closes = flat_then(100, 60, 1.0)
        bars = make_bars(closes)
        # 전 구간 중립이면 신규 매수가 없어 수익률 0
        neutral = single_stock.simulate("auto_regime", bars, ["neutral"] * len(closes))
        self.assertEqual(neutral["trades"], 0)
        self.assertAlmostEqual(neutral["total_return_pct"], 0.0)
        # 전 구간 상승장이면 정배열 진입으로 수익이 난다
        bull = single_stock.simulate("auto_regime", bars, ["bull"] * len(closes))
        self.assertGreater(bull["trades"], 0)
        self.assertGreater(bull["total_return_pct"], 0.0)

    def test_adr_premium_swing_buys_cheap_and_sells_rich(self):
        # ADR 100달러 고정, 본주(0.1주) 가격이 오르면 프리미엄이 내려간다.
        # 앞 15일: 본주 150만 원 → 적정 $115.4 → ADR $100은 프리미엄 -13%(싸다 → 매수)
        # 뒤 15일: 본주 80만 원 → 적정 $61.5 → 프리미엄 +62%(비싸다 → 매도)
        adr = make_bars([100.0] * 30)
        base = make_bars([1_500_000.0] * 15 + [800_000.0] * 15)
        fx = [1300.0] * 30
        stats = single_stock.simulate_adr(adr, base, fx, 0.1, buy_premium=25, sell_premium=45)
        self.assertTrue(stats["available"])
        self.assertGreaterEqual(stats["trades"], 1)
        self.assertIsNotNone(stats["premium_now_pct"])

    def test_backtest_compares_four_rules_and_five_with_a_base_ticker(self):
        frames = {
            "AAPL": make_bars(flat_then(100, 80, 1.0)),
            "^GSPC": make_bars(flat_then(4000, 80, 10.0)),
            "000660.KS": make_bars(flat_then(200_000, 80, 100.0)),
            "KRW=X": make_bars([1300.0] * 80),
        }
        single_stock.clear_cache()
        plain = single_stock.backtest("AAPL", "1y", history_fn=loader_for(**frames))
        self.assertEqual([row["strategy"] for row in plain["results"]],
                         ["auto_regime", "trend_trailing", "dip_swing", "buy_hold"])
        self.assertIn(plain["best"], single_stock.STRATEGIES)
        adr = single_stock.backtest("AAPL", "1y", base_ticker="000660.KS",
                                    history_fn=loader_for(**frames))
        self.assertEqual(adr["results"][-1]["strategy"], "adr_premium")

    def test_backtest_caches_per_ticker_period_and_host(self):
        calls = []

        def loader(ticker, period):
            calls.append((ticker, period))
            return make_bars(flat_then(100, 80, 1.0))

        single_stock.clear_cache()
        single_stock.backtest("AAPL", "1y", history_fn=loader)
        first = len(calls)
        again = single_stock.backtest("AAPL", "1y", history_fn=loader)
        self.assertTrue(again["cached"])
        self.assertEqual(len(calls), first)          # 다시 받지 않는다
        single_stock.backtest("AAPL", "5y", history_fn=loader)
        self.assertGreater(len(calls), first)        # 기간이 다르면 새로 계산

    def test_backtest_rejects_unknown_period_and_empty_history(self):
        with self.assertRaises(ValueError) as ctx:
            single_stock.backtest("AAPL", "3y", history_fn=loader_for())
        self.assertEqual(str(ctx.exception), "period_invalid")
        with self.assertRaises(ValueError) as ctx:
            single_stock.backtest("AAPL", "1y", history_fn=loader_for())
        self.assertEqual(str(ctx.exception), "history_unavailable")

    def test_not_enough_bars_is_reported_not_crashed(self):
        stats = single_stock.simulate("dip_swing", make_bars([100.0, 101.0]))
        self.assertFalse(stats["available"])
        self.assertEqual(stats["reason"], "not_enough_bars")


# ---------------------------------------------------------------------------
# 5. 오늘의 판단
# ---------------------------------------------------------------------------


class EvaluateTests(unittest.TestCase):
    def config(self, **overrides):
        payload = {
            "ticker": "005930.KS", "market": "KR", "total_budget_krw": 1_000_000.0,
            "holding_qty": 0.0, "avg_price": 0.0, "strategy": "dip_swing",
        }
        payload.update(overrides)
        config = single_stock.build_config(payload)
        config["user_id"] = 1
        config["id"] = None
        return config

    def bars(self, closes):
        return make_bars(closes)

    def test_buy_uses_the_remaining_cash_and_subtracts_fees(self):
        bars = self.bars([100.0] * 30 + [80.0] * 5)
        config = self.config()
        signal = single_stock.evaluate(
            config, price_fn=lambda t: 80.0, bars_fn=lambda t, p: bars,
            regime_fn=lambda m: {"regime": "bear", "label": "하락장"}, persist=False)
        self.assertEqual(signal["action"], "BUY")
        # 1,000,000원 ÷ (80 x 1.00015) = 12,498.1 → 12,498주(한국은 정수 주)
        self.assertEqual(signal["recommended_qty"], 12_498)
        self.assertLessEqual(signal["recommended_amount_krw"], 1_000_000.0)
        self.assertIn("과매도", signal["reason"])

    def test_too_little_cash_keeps_the_signal_at_hold(self):
        # 과매도 신호는 나지만 총 배정 자산 1만 원으로는 2만 원짜리 1주도 못 산다
        bars = self.bars([25_000.0] * 30 + [20_000.0] * 5)
        config = self.config(total_budget_krw=10_000.0)
        signal = single_stock.evaluate(
            config, price_fn=lambda t: 20_000.0, bars_fn=lambda t, p: bars,
            regime_fn=lambda m: {"regime": "bear"}, persist=False)
        self.assertEqual(signal["action"], "HOLD")
        self.assertIn("살 수 없", signal["reason"])

    def test_dip_position_sells_at_five_percent_profit(self):
        bars = self.bars(flat_then(200, 40, -1.0))
        config = self.config(holding_qty=10, avg_price=100.0, total_budget_krw=2_000_000.0)
        signal = single_stock.evaluate(
            config, price_fn=lambda t: 105.0, bars_fn=lambda t, p: bars,
            regime_fn=lambda m: {"regime": "neutral"}, persist=False)
        self.assertEqual(signal["action"], "SELL")
        self.assertEqual(signal["recommended_qty"], 10)
        self.assertAlmostEqual(signal["recommended_amount_krw"], 1050.0)

    def test_atr_stop_loss_triggers_a_sell(self):
        bars = self.bars(flat_then(200, 40, -1.0))
        config = self.config(holding_qty=10, avg_price=100.0, total_budget_krw=2_000_000.0,
                             strategy="trend_trailing")
        signal = single_stock.evaluate(
            config, price_fn=lambda t: 88.0, bars_fn=lambda t, p: bars,
            regime_fn=lambda m: {"regime": "bear"}, persist=False)
        self.assertEqual(signal["action"], "SELL")
        self.assertIn("손절", signal["reason"])

    def test_auto_regime_holds_in_a_neutral_market(self):
        bars = self.bars(flat_then(100, 60, 0.5))
        config = self.config(strategy="auto_regime")
        signal = single_stock.evaluate(
            config, price_fn=lambda t: 130.0, bars_fn=lambda t, p: bars,
            regime_fn=lambda m: {"regime": "neutral", "label": "중립"}, persist=False)
        self.assertEqual(signal["action"], "HOLD")
        self.assertIn("중립", signal["reason"])

    def test_adr_strategy_compares_base_price_and_fx(self):
        adr_bars = make_bars([100.0] * 60)
        base_bars = make_bars([1_000_000.0] * 60)      # 0.1주 x 1,000,000 ÷ 1,300 = $76.9
        frames = {"SKHY": adr_bars, "000660.KS": base_bars}
        config = single_stock.build_config({
            "ticker": "SKHY", "market": "US", "strategy": "adr_premium",
            "base_ticker": "000660.KS", "total_budget_krw": 1_000_000.0,
        })
        config["user_id"] = 1
        config["id"] = None
        signal = single_stock.evaluate(
            config, price_fn=lambda t: 100.0, fx_fn=lambda: 1300.0,
            bars_fn=loader_for(**frames), regime_fn=lambda m: {"regime": "bear"},
            persist=False)
        # 프리미엄 +30% → 매수 기준(+25%)을 넘어 기다린다
        self.assertEqual(signal["adr"]["premium_pct"], 30.0)
        self.assertEqual(signal["action"], "HOLD")
        self.assertIn("프리미엄", signal["reason"])

    def test_position_view_reports_weight_and_cash(self):
        config = self.config(holding_qty=50, avg_price=10_000.0, total_budget_krw=1_000_000.0)
        view = single_stock.position_view(config, 12_000.0, 1.0)
        self.assertEqual(view["invested_krw"], 500_000.0)
        self.assertEqual(view["eval_amount_krw"], 600_000.0)
        self.assertEqual(view["pnl_krw"], 100_000.0)
        self.assertAlmostEqual(view["pnl_pct"], 20.0)
        self.assertEqual(view["cash_krw"], 500_000.0)
        self.assertAlmostEqual(view["weight_pct"], 60.0)


# ---------------------------------------------------------------------------
# 6. 실행 어댑터
# ---------------------------------------------------------------------------


class ExecutionTests(unittest.TestCase):
    signal = {"action": "BUY", "ticker": "SKHY", "market": "US", "price": 100.0,
              "currency": "USD", "recommended_qty": 3, "recommended_amount_krw": 396_000.0,
              "strategy": "adr_premium", "reason": "쌀 때 매수", "checked_at": "2026-12-16T20:00:00",
              "id": 7, "fx_rate": 1320.0}

    def test_signal_only_never_calls_out(self):
        result = single_stock.execute_signal({"execution_mode": "signal_only"}, self.signal)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "signal_only")

    def test_hold_is_not_executed(self):
        result = single_stock.execute_signal({"execution_mode": "webhook"},
                                             dict(self.signal, action="HOLD"))
        self.assertEqual(result["status"], "no_signal")

    def test_webhook_posts_json(self):
        sent = {}

        class Response:
            status = 204

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=0):
            sent["url"] = request.full_url
            sent["body"] = json.loads(request.data.decode("utf-8"))
            sent["content_type"] = request.get_header("Content-type")
            return Response()

        config = {"execution_mode": "webhook", "webhook_url": "https://example.com/hook"}
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = single_stock.execute_signal(config, self.signal)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "webhook_204")
        self.assertEqual(sent["body"]["action"], "BUY")
        self.assertEqual(sent["body"]["ticker"], "SKHY")
        self.assertIn("application/json", sent["content_type"])

    def test_webhook_refuses_private_addresses(self):
        config = {"execution_mode": "webhook", "webhook_url": "http://127.0.0.1:8080/hook"}
        result = single_stock.execute_signal(config, self.signal)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "webhook_blocked")

    def test_webhook_without_url_is_skipped(self):
        result = single_stock.execute_signal({"execution_mode": "webhook"}, self.signal)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "webhook_missing")

    def test_kis_real_is_skipped_safely_without_keys(self):
        env = {"KIS_APP_KEY": "", "KIS_APP_SECRET": "", "KIS_ACCOUNT_NO": ""}
        with patch.dict(os.environ, env):
            result = single_stock.execute_signal({"execution_mode": "kis_real"}, self.signal)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "kis_not_configured")
        self.assertIn("실주문을 보내지 않았", result["message"])

    def test_push_message_names_the_action_and_amount(self):
        message = single_stock.build_push_message(self.signal)
        self.assertIn("SKHY", message["title"])
        self.assertIn("매수", message["title"])
        self.assertIn("396,000", message["body"])
        self.assertEqual(message["data"]["screen"], "single")


# ---------------------------------------------------------------------------
# 7. 저장소(CRUD) · 검증
# ---------------------------------------------------------------------------


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "single.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path,
                                          "SINGLE_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        single_stock.init_store(self.db_path)

    def test_save_list_update_delete(self):
        item = single_stock.save_config(1, {
            "ticker": "SKHY", "total_budget_krw": 2_000_000, "holding_qty": 4,
            "avg_price": 168.0, "strategy": "adr_premium", "base_ticker": "000660.KS"})
        self.assertTrue(item["id"] > 0)
        self.assertEqual(item["adr_ratio"], 0.1)          # 본주가 있으면 기본 비율
        self.assertEqual(item["adr_buy_premium"], 25.0)
        self.assertEqual(item["adr_sell_premium"], 45.0)
        listed = single_stock.list_configs(1)
        self.assertEqual([row["ticker"] for row in listed], ["SKHY"])

        updated = single_stock.save_config(1, {"id": item["id"], "strategy": "dip_swing",
                                               "base_ticker": ""})
        self.assertEqual(updated["strategy"], "dip_swing")
        self.assertEqual(updated["base_ticker"], "")
        self.assertEqual(updated["holding_qty"], 4)       # 지정하지 않은 값은 그대로

        self.assertTrue(single_stock.delete_config(item["id"], 1))
        self.assertEqual(single_stock.list_configs(1), [])
        self.assertFalse(single_stock.delete_config(item["id"], 1))

    def test_same_ticker_twice_updates_one_row(self):
        first = single_stock.save_config(1, {"ticker": "AAPL", "total_budget_krw": 100_000})
        second = single_stock.save_config(1, {"ticker": "AAPL", "total_budget_krw": 300_000})
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(second["total_budget_krw"], 300_000)
        self.assertEqual(len(single_stock.list_configs(1)), 1)

    def test_other_user_cannot_read_or_delete(self):
        mine = single_stock.save_config(1, {"ticker": "AAPL"})
        self.assertIsNone(single_stock.get_config(mine["id"], 2))
        self.assertFalse(single_stock.delete_config(mine["id"], 2))
        self.assertEqual(single_stock.list_configs(2), [])

    def test_validation_errors(self):
        cases = {
            "ticker_required": {"ticker": "  "},
            "total_budget_invalid": {"ticker": "AAPL", "total_budget_krw": 100},
            "strategy_invalid": {"ticker": "AAPL", "strategy": "yolo"},
            "base_ticker_required": {"ticker": "SKHY", "strategy": "adr_premium"},
            "adr_ratio_invalid": {"ticker": "SKHY", "base_ticker": "000660.KS",
                                  "adr_ratio": 2},
            "adr_premium_invalid": {"ticker": "SKHY", "base_ticker": "000660.KS",
                                    "adr_buy_premium": 50, "adr_sell_premium": 40},
            "execution_mode_invalid": {"ticker": "AAPL", "execution_mode": "auto_magic"},
            "webhook_url_invalid": {"ticker": "AAPL", "execution_mode": "webhook",
                                    "webhook_url": "ftp://example.com"},
        }
        for code, payload in cases.items():
            with self.subTest(code=code):
                with self.assertRaises(ValueError) as ctx:
                    single_stock.save_config(1, payload)
                self.assertEqual(str(ctx.exception), code)

    def test_record_signal_is_visible_in_list_payload(self):
        item = single_stock.save_config(1, {"ticker": "AAPL", "total_budget_krw": 1_000_000,
                                            "holding_qty": 2, "avg_price": 100.0})
        single_stock.record_signal(item["id"], {
            "action": "BUY", "reason": "정배열", "checked_at": "2026-12-16T20:00:00",
            "price": 120.0, "metrics": {"close": 120.0}}, peak_price=121.0)
        with patch.object(single_stock, "price_map",
                          return_value={"AAPL": {"price": 120.0, "source": "test"}}), \
                patch.object(single_stock, "_default_fx", return_value=1350.0):
            payload = single_stock.list_payload(1)
        row = payload["items"][0]
        self.assertEqual(row["price"], 120.0)
        self.assertEqual(row["last_action"], "BUY")
        self.assertEqual(row["last_signal"]["reason"], "정배열")
        # 2주 x $120 x 1,350원 = 324,000원 / 1,000,000원 = 32.4%
        self.assertAlmostEqual(row["position"]["weight_pct"], 32.4)


# ---------------------------------------------------------------------------
# 8. API
# ---------------------------------------------------------------------------


@unittest.skipIf(TestClient is None, "httpx 미설치")
class ApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "api.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0", "SINGLE_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0", "PAPER_TOKEN_SECRET": "single-stock-test-secret",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        import paper_auth
        import paper_trading
        paper_trading.clear_caches()
        paper_auth._SECRET_CACHE.clear()
        self.addCleanup(paper_trading.clear_caches)
        import api
        self.api = api
        self.client = TestClient(api.app)
        user = paper_auth.ensure_admin(self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        self.headers = {HEADER: token}

    def test_endpoints_require_a_token(self):
        for method, path, body in (
            ("GET", "/api/single-stock/list", None),
            ("GET", "/api/single-stock/rules", None),
            ("POST", "/api/single-stock/save", {"ticker": "AAPL"}),
            ("DELETE", "/api/single-stock/1", None),
            ("POST", "/api/single-stock/backtest", {"ticker": "AAPL", "period": "1y"}),
            ("POST", "/api/single-stock/evaluate", {"ticker": "AAPL"}),
            ("POST", "/api/single-stock/check", None),
        ):
            with self.subTest(path=path):
                kwargs = {"json": body} if body is not None else {}
                response = self.client.request(method, path, **kwargs)
                self.assertEqual(response.status_code, 401, response.text)

    def test_save_list_delete_round_trip(self):
        saved = self.client.post("/api/single-stock/save", headers=self.headers, json={
            "ticker": "005930.KS", "total_budget_krw": 1_000_000, "holding_qty": 10,
            "avg_price": 70_000, "strategy": "auto_regime"})
        self.assertEqual(saved.status_code, 200, saved.text)
        item = saved.json()["item"]
        self.assertEqual(item["market"], "KR")

        listed = self.client.get("/api/single-stock/list", headers=self.headers)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json()["count"], 1)
        self.assertEqual(listed.json()["items"][0]["ticker"], "005930.KS")

        removed = self.client.delete(f"/api/single-stock/{item['id']}", headers=self.headers)
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(self.client.get("/api/single-stock/list",
                                         headers=self.headers).json()["count"], 0)

    def test_save_validation_returns_a_korean_message(self):
        response = self.client.post("/api/single-stock/save", headers=self.headers,
                                    json={"ticker": "AAPL", "total_budget_krw": 1})
        self.assertEqual(response.status_code, 400)
        detail = response.json()["detail"]
        self.assertEqual(detail["code"], "total_budget_invalid")
        self.assertIn("1만 원", detail["message"])

    def test_delete_unknown_id_is_404(self):
        response = self.client.delete("/api/single-stock/999", headers=self.headers)
        self.assertEqual(response.status_code, 404)

    def test_evaluate_uses_the_saved_config(self):
        item = self.client.post("/api/single-stock/save", headers=self.headers, json={
            "ticker": "SKHY", "total_budget_krw": 2_000_000, "holding_qty": 4,
            "avg_price": 168, "strategy": "adr_premium",
            "base_ticker": "000660.KS"}).json()["item"]
        fake = {"ok": True, "action": "HOLD", "reason": "프리미엄 40.9%", "id": item["id"]}
        with patch.object(self.api.single_stock, "evaluate", return_value=fake):
            response = self.client.post("/api/single-stock/evaluate", headers=self.headers,
                                        json={"id": item["id"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["action"], "HOLD")

    def test_backtest_returns_rule_comparison(self):
        frames = {"AAPL": make_bars(flat_then(100, 80, 1.0)),
                  "^GSPC": make_bars(flat_then(4000, 80, 10.0))}
        single_stock.clear_cache()
        with patch.object(self.api.single_stock, "load_bars",
                          side_effect=lambda ticker, period="1y": frames.get(ticker, {})):
            response = self.client.post("/api/single-stock/backtest", headers=self.headers,
                                        json={"ticker": "AAPL", "period": "1y"})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(len(body["results"]), 4)
        self.assertEqual(body["ticker"], "AAPL")

    def test_rules_endpoint_exposes_strategy_labels(self):
        response = self.client.get("/api/single-stock/rules", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIn("auto_regime", body["strategy_labels"])
        self.assertEqual(body["strategy_labels"]["buy_hold"], "단순 보유")


if __name__ == "__main__":
    unittest.main()
