"""🛒 직접 매수·매도(수동 주문)와 종목 검색 테스트.

다루는 것
1. `paper_trading.manual_order` — 수량·금액 매수, 부분·전량 매도, 한국 1주 정수·미국 소수점,
   수수료·거래세·환차가 자동 매매와 **같은 회계**로 붙는다.
2. 거절 사유 — 시장 불일치(400)·현금 부족(400)·보유 수량 부족(400)·현재가 없음(503)·
   종목 못 찾음(404)·모호함(404)·AI 매매 진행 중(409)·잘못된 구분/티커(400).
3. 체결 사유가 `[수동 매수]`/`[수동 매도]`로 남아 AI 자동매매와 구분된다(`ai_source="manual"`).
4. HTTP 표면 `POST /api/paper/order` — 토큰 필수, 본인 계좌만(남의 계좌는 관리자 403),
   응답에 갱신된 계좌(`status`)가 함께 온다.
5. 종목 검색 `GET /api/search` — 코스피 200·S&P 500 밖(코스닥·미국 중소형주)도 나오고,
   `market=KR|US` 필터와 현재가가 붙는다(수동 주문 화면의 후보 목록).

실행: python -m pytest tests/test_paper_manual_order.py -q
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402
import stock_ask  # noqa: E402

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - httpx 미설치
    TestClient = None

HEADER = "X-Paper-User-Token"
SEED = 1_000_000.0
FX = 1_380.0


def kr_prices(price):
    return lambda symbols: ({sym: float(price) for sym in symbols}, {sym: "test" for sym in symbols})


def us_prices(price):
    return lambda symbols: ({sym: float(price) for sym in symbols}, {sym: "finnhub_quote" for sym in symbols})


def fake_resolve(rows):
    """`stock_ask.resolve` 대체 — `[(티커, 이름), ...]`를 후보 dict로."""
    def _resolve(query):
        return [{"ticker": ticker, "name": name or ticker, "exchange": "", "currency": "",
                 "source": "test"} for ticker, name in rows]
    return _resolve


class ManualOrderCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
                                          "PAPER_STATUS_PREWARM": "0",
                                          "PAPER_TOKEN_SECRET": "manual-order-test"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()

    def tearDown(self):
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()

    def order(self, **kwargs):
        kwargs.setdefault("user_id", paper_store.DEFAULT_USER_ID)
        kwargs.setdefault("db_path", self.db_path)
        kwargs.setdefault("price_fn", kr_prices(70_000))
        kwargs.setdefault("fx_fn", lambda: {"rate": FX, "source": "test"})
        return paper_trading.manual_order(**kwargs)

    def cash(self, market="KR", user_id=paper_store.DEFAULT_USER_ID):
        aid = paper_store.account_id_for(user_id, market, self.db_path)
        return paper_store.get_account(aid, self.db_path)["cash_krw"]

    def positions(self, market="KR", user_id=paper_store.DEFAULT_USER_ID):
        aid = paper_store.account_id_for(user_id, market, self.db_path)
        return paper_store.list_positions(self.db_path, aid)


# ---------------------------------------------------------------------------
# 1. 체결 — 매수·매도
# ---------------------------------------------------------------------------


class FillTests(ManualOrderCase):
    def test_buy_by_shares_uses_the_same_fee_accounting_as_ai(self):
        result = self.order(side="buy", market="KR", ticker="005930.KS", shares=3)
        self.assertEqual(result["side"], "buy")
        self.assertEqual(result["shares"], 3.0)
        self.assertEqual(result["amount_krw"], 210_000.0)          # 3주 × 70,000원
        self.assertEqual(result["fee_krw"], 31.5)                  # 매수 0.015%
        self.assertAlmostEqual(result["cash_krw"], SEED - 210_031.5, places=2)
        self.assertEqual(result["reason"], paper_trading.MANUAL_BUY_REASON)
        self.assertEqual(result["trade"]["ai_source"], "manual")
        self.assertEqual(result["price_source"], "test")
        self.assertIn("삼성전자", result["message"])
        positions = self.positions()
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["ticker"], "005930.KS")
        self.assertAlmostEqual(positions[0]["cost_krw"], 210_031.5, places=2)

    def test_buy_by_amount_keeps_the_total_inside_the_requested_budget(self):
        result = self.order(side="buy", market="KR", ticker="005930.KS", amount=100_000)
        self.assertLessEqual(result["amount_krw"] + result["fee_krw"], 100_000)
        self.assertEqual(result["shares"], 1.0)                    # 100,000원 → 1주(70,000원)
        self.assertAlmostEqual(result["cash_krw"], SEED - 70_010.5, places=2)

    def test_us_buy_supports_fractional_shares_and_the_fx_rate(self):
        result = self.order(side="buy", market="US", ticker="NVDA", shares=1.25,
                            price_fn=us_prices(182.35))
        self.assertEqual(result["shares"], 1.25)
        self.assertEqual(result["fx_rate"], FX)
        self.assertAlmostEqual(result["amount_krw"], round(1.25 * 182.35 * FX, 2), places=2)
        self.assertGreater(result["fee_krw"], 0)
        self.assertAlmostEqual(result["cash_krw"], SEED - result["amount_krw"] - result["fee_krw"],
                               places=2)

    # --- 금액 기준 매수 — 금액은 **계좌 통화**다(한국 원·미국 달러) -------------------

    def test_us_buy_by_amount_reads_the_number_as_dollars(self):
        """미국 계좌에서 100 = $100. 환율로 원화 예산을 잡고 수수료까지 그 안에서 산다."""
        result = self.order(side="buy", market="US", ticker="NVDA", amount=100,
                            price_fn=us_prices(182.35))
        self.assertEqual(result["currency"], "USD")
        self.assertEqual(result["shares"], 0.5475)                 # 100 / (182.35 × 1.0015) 내림
        self.assertAlmostEqual(result["amount_krw"], round(0.5475 * 182.35 * FX, 2), places=2)
        self.assertAlmostEqual(result["amount_native"], round(0.5475 * 182.35, 4), places=4)
        self.assertLessEqual(result["amount_krw"] + result["fee_krw"], 100 * FX + 0.01)
        self.assertAlmostEqual(result["cash_krw"], SEED - result["amount_krw"] - result["fee_krw"],
                               places=2)

    def test_us_amount_of_ten_is_ten_dollars_not_ten_won(self):
        """예전처럼 원화로 읽으면 10원 < 최소 주문(10,000원)에 걸렸을 금액이다."""
        result = self.order(side="buy", market="US", ticker="NVDA", amount=10,
                            price_fn=us_prices(182.35))
        self.assertGreater(result["shares"], 0)
        self.assertAlmostEqual(result["amount_krw"], round(result["shares"] * 182.35 * FX, 2),
                               places=2)
        self.assertLess(result["amount_krw"], 10 * FX + 1)

    def test_korean_amount_below_the_minimum_is_rejected_with_the_amount(self):
        with self.assertRaises(paper_trading.OrderError) as ctx:
            self.order(side="buy", market="KR", ticker="005930.KS", amount=5_000)
        self.assertEqual(ctx.exception.code, "amount_too_small")
        self.assertIn("최소 주문 금액", ctx.exception.message)

    def test_korean_fractional_shares_are_floored_with_a_note(self):
        result = self.order(side="buy", market="KR", ticker="005930.KS", shares=3.7)
        self.assertEqual(result["shares"], 3.0)
        self.assertIn("1주 단위로 내림", result["message"])

    def test_us_shares_are_floored_to_four_decimals(self):
        result = self.order(side="buy", market="US", ticker="NVDA", shares=1.23456,
                            price_fn=lambda symbols: ({sym: 100.0 for sym in symbols},
                                                      {sym: "test" for sym in symbols}))
        self.assertEqual(result["shares"], 1.2345)
        self.assertIn("0.0001주 단위로 내림", result["message"])

    def test_partial_sell_keeps_the_rest_and_books_the_net_pnl(self):
        self.order(side="buy", market="KR", ticker="005930.KS", shares=4)
        result = self.order(side="sell", market="KR", ticker="005930.KS", shares=1,
                            price_fn=kr_prices(80_000))
        self.assertEqual(result["shares"], 1.0)
        self.assertEqual(result["reason"], paper_trading.MANUAL_SELL_REASON)
        # 80,000 - 매도 비용 0.195%(156원) - 원가 70,010.5원 = 순손익
        self.assertAlmostEqual(result["realized_pnl_krw"], 80_000 - 156 - 70_010.5, places=2)
        remaining = self.positions()
        self.assertEqual(len(remaining), 1)
        self.assertAlmostEqual(remaining[0]["shares"], 3.0, places=6)

    def test_sell_without_shares_closes_the_position(self):
        self.order(side="buy", market="KR", ticker="005930.KS", shares=2)
        result = self.order(side="sell", market="KR", ticker="005930.KS",
                            price_fn=kr_prices(70_000))
        self.assertEqual(result["shares"], 2.0)
        self.assertEqual(self.positions(), [])

    # --- 금액·비율 기준 매도 ------------------------------------------------------

    def test_sell_by_amount_sells_matching_whole_shares(self):
        self.order(side="buy", market="KR", ticker="005930.KS", shares=4)
        result = self.order(side="sell", market="KR", ticker="005930.KS", amount=150_000)
        self.assertEqual(result["shares"], 2.0)                    # 150,000 / 70,000 = 2.14 → 2주
        self.assertAlmostEqual(self.positions()[0]["shares"], 2.0, places=6)

    def test_sell_by_amount_below_one_share_is_rejected(self):
        self.order(side="buy", market="KR", ticker="005930.KS", shares=1)
        with self.assertRaises(paper_trading.OrderError) as ctx:
            self.order(side="sell", market="KR", ticker="005930.KS", amount=1_000)
        self.assertEqual(ctx.exception.code, "amount_too_small")
        self.assertIn("1주도 팔 수 없어요", ctx.exception.message)
        self.assertEqual(len(self.positions()), 1)

    def test_sell_by_amount_over_the_holdings_sells_everything_with_a_note(self):
        self.order(side="buy", market="US", ticker="NVDA", shares=1.25, price_fn=us_prices(182.35))
        result = self.order(side="sell", market="US", ticker="NVDA", amount=10_000,
                            price_fn=us_prices(182.35))
        self.assertEqual(result["shares"], 1.25)
        self.assertIn("보유 전량", result["message"])
        self.assertEqual(self.positions("US"), [])

    def test_sell_by_ratio_sells_a_part_and_keeps_the_rest(self):
        self.order(side="buy", market="KR", ticker="005930.KS", shares=4)
        result = self.order(side="sell", market="KR", ticker="005930.KS", ratio=0.5)
        self.assertEqual(result["shares"], 2.0)
        self.assertIn("보유의 50%", result["message"])
        self.assertAlmostEqual(self.positions()[0]["shares"], 2.0, places=6)

    def test_sell_by_ratio_one_closes_the_position_exactly(self):
        self.order(side="buy", market="US", ticker="NVDA", shares=1.2345, price_fn=us_prices(182.35))
        result = self.order(side="sell", market="US", ticker="NVDA", ratio=1,
                            price_fn=us_prices(182.35))
        self.assertEqual(result["shares"], 1.2345)                 # 반올림 오차로 남기지 않는다
        self.assertEqual(self.positions("US"), [])

    def test_sell_by_ratio_keeps_fractional_units_on_a_us_position(self):
        self.order(side="buy", market="US", ticker="NVDA", shares=2.0, price_fn=us_prices(182.35))
        result = self.order(side="sell", market="US", ticker="NVDA", ratio=0.25,
                            price_fn=us_prices(182.35))
        self.assertEqual(result["shares"], 0.5)
        self.assertAlmostEqual(self.positions("US")[0]["shares"], 1.5, places=6)

    def test_order_records_are_visible_in_recent_trades(self):
        self.order(side="buy", market="KR", ticker="005930.KS", shares=1)
        self.order(side="sell", market="KR", ticker="005930.KS", shares=1)
        aid = paper_store.account_id_for(paper_store.DEFAULT_USER_ID, "KR", self.db_path)
        trades = paper_store.recent_trades(10, self.db_path, aid)
        self.assertEqual([row["side"] for row in trades], ["SELL", "BUY"])
        self.assertTrue(all(row["reason"].startswith("[수동") for row in trades))

    def test_ticker_given_as_six_digit_code_is_resolved_by_the_search_path(self):
        result = self.order(side="buy", market="KR", ticker="005930", shares=1,
                            resolve_fn=fake_resolve([("005930.KS", "삼성전자")]))
        self.assertEqual(result["ticker"], "005930.KS")
        self.assertEqual(result["name"], "삼성전자")

    def test_query_picks_the_candidate_that_matches_the_account_market(self):
        result = self.order(side="buy", market="US", query="테슬라", shares=1,
                            resolve_fn=fake_resolve([("005930.KS", "삼성전자"), ("TSLA", "테슬라")]),
                            price_fn=lambda symbols: ({sym: 300.0 for sym in symbols},
                                                      {sym: "test" for sym in symbols}))
        self.assertEqual(result["ticker"], "TSLA")

    def test_exact_name_match_wins_over_other_candidates(self):
        result = self.order(side="buy", market="KR", query="삼성전자", shares=1,
                            resolve_fn=fake_resolve([("005930.KS", "삼성전자"),
                                                     ("005935.KS", "삼성전자우")]))
        self.assertEqual(result["ticker"], "005930.KS")


# ---------------------------------------------------------------------------
# 2. 거절
# ---------------------------------------------------------------------------


class RejectionTests(ManualOrderCase):
    def assertRejected(self, code, status, **kwargs):
        with self.assertRaises(paper_trading.OrderError) as ctx:
            self.order(**kwargs)
        self.assertEqual(ctx.exception.code, code, ctx.exception.message)
        self.assertEqual(ctx.exception.status, status, ctx.exception.message)
        return ctx.exception

    def test_market_mismatch_explains_which_account_to_use(self):
        error = self.assertRejected("market_mismatch", 400, side="buy", market="US",
                                    ticker="005930.KS", shares=1)
        self.assertIn("한국 계좌", error.message)
        self.assertEqual(self.positions("US"), [])

    def test_insufficient_cash_does_not_shrink_the_order_silently(self):
        error = self.assertRejected("insufficient_cash", 400, side="buy", market="KR",
                                    ticker="005930.KS", shares=100)
        self.assertIn("현금이 부족", error.message)
        self.assertEqual(error.extra["required_krw"], 7_001_050.0)   # 100 × 70,000 × 1.00015
        self.assertEqual(self.positions(), [])
        self.assertAlmostEqual(self.cash(), SEED, places=2)

    def test_amount_below_the_minimum_order_is_rejected(self):
        self.assertRejected("amount_too_small", 400, side="buy", market="KR",
                            ticker="005930.KS", amount=5_000)

    def test_us_amount_below_the_minimum_is_rejected_in_dollars(self):
        error = self.assertRejected("amount_too_small", 400, side="buy", market="US",
                                    ticker="NVDA", amount=1, price_fn=us_prices(182.35))
        self.assertIn("₩10,000", error.message)
        self.assertIn("$1.00", error.message)
        self.assertEqual(self.positions("US"), [])

    def test_us_amount_over_cash_states_the_dollar_amount(self):
        error = self.assertRejected("insufficient_cash", 400, side="buy", market="US",
                                    ticker="NVDA", amount=10_000, price_fn=us_prices(182.35))
        self.assertEqual(error.extra["currency"], "USD")
        self.assertAlmostEqual(error.extra["required_native"], 10_000, places=2)
        self.assertIn("$", error.message)
        self.assertAlmostEqual(self.cash("US"), SEED, places=2)
        self.assertEqual(self.positions("US"), [])

    def test_ratio_out_of_range_is_rejected(self):
        self.order(side="buy", market="KR", ticker="005930.KS", shares=2)
        for bad in (0, -0.5, 1.5):
            with self.subTest(ratio=bad):
                self.assertRejected("ratio_invalid", 400, side="sell", market="KR",
                                    ticker="005930.KS", ratio=bad)
        self.assertAlmostEqual(self.positions()[0]["shares"], 2.0, places=6)

    def test_korean_shares_below_one_are_rejected(self):
        self.assertRejected("shares_integer", 400, side="buy", market="KR",
                            ticker="005930.KS", shares=0.4)

    def test_selling_more_than_held_is_rejected(self):
        self.order(side="buy", market="KR", ticker="005930.KS", shares=1)
        error = self.assertRejected("insufficient_shares", 400, side="sell", market="KR",
                                    ticker="005930.KS", shares=5)
        self.assertEqual(error.extra["held_shares"], 1.0)
        self.assertEqual(len(self.positions()), 1)

    def test_selling_a_ticker_that_is_not_held_is_rejected(self):
        self.assertRejected("no_position", 400, side="sell", market="KR", ticker="000660.KS")

    def test_price_lookup_failure_blocks_the_order(self):
        error = self.assertRejected(
            "price_unavailable", 503, side="buy", market="KR", ticker="005930.KS", shares=1,
            price_fn=lambda symbols: ({}, {}))
        self.assertIn("현재가", error.message)
        self.assertEqual(self.positions(), [])

    def test_unknown_symbol_is_404(self):
        self.assertRejected("symbol_not_found", 404, side="buy", market="KR", query="없는종목",
                            resolve_fn=lambda query: [])

    def test_ambiguous_query_lists_the_candidates(self):
        error = self.assertRejected("symbol_ambiguous", 404, side="buy", market="KR",
                                    query="삼성",
                                    resolve_fn=fake_resolve([("005930.KS", "삼성전자"),
                                                             ("005935.KS", "삼성전자우")]))
        self.assertEqual(len(error.extra["candidates"]), 2)

    def test_missing_shares_and_amount_is_rejected(self):
        self.assertRejected("shares_required", 400, side="buy", market="KR",
                            ticker="005930.KS")

    def test_bad_side_and_bad_ticker_are_rejected(self):
        self.assertRejected("side_invalid", 400, side="hold", market="KR",
                            ticker="005930.KS", shares=1)
        self.assertRejected("symbol_invalid", 400, side="buy", market="KR",
                            ticker="0059 30!", shares=1)

    def test_order_waits_when_ai_run_is_in_progress(self):
        paper_trading._RUN_LOCK.acquire()
        try:
            self.assertRejected("run_in_progress", 409, side="buy", market="KR",
                                ticker="005930.KS", shares=1)
        finally:
            paper_trading._RUN_LOCK.release()

    def test_order_on_a_missing_account_is_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self.order(side="buy", market="XX", ticker="005930.KS", shares=1)
        self.assertEqual(str(ctx.exception), "market_invalid")


# ---------------------------------------------------------------------------
# 3. HTTP 표면
# ---------------------------------------------------------------------------


@unittest.skipIf(TestClient is None, "httpx 미설치")
class ApiOrderTests(ManualOrderCase):
    def setUp(self):
        super().setUp()
        import api
        self.client = TestClient(api.app)
        self.price_patch = patch.object(paper_trading, "default_prices",
                                        side_effect=kr_prices(70_000))
        self.price_patch.start()
        self.addCleanup(self.price_patch.stop)
        fx_patch = patch.object(paper_trading, "get_usd_krw",
                                return_value={"rate": FX, "source": "test"})
        fx_patch.start()
        self.addCleanup(fx_patch.stop)

    def token(self, nickname, pin="1234"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token

    def post(self, body, token=None):
        headers = {HEADER: token} if token else {}
        return self.client.post("/api/paper/order", headers=headers, json=body)

    def test_order_without_token_is_401(self):
        response = self.post({"market": "KR", "side": "buy", "ticker": "005930.KS", "shares": 1})
        self.assertEqual(response.status_code, 401)

    def test_buy_returns_the_trade_and_the_refreshed_account(self):
        user, token = self.token("민수")
        response = self.post({"market": "KR", "side": "buy", "ticker": "005930.KS", "shares": 2},
                             token)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["order"]["shares"], 2.0)
        self.assertEqual(body["order"]["reason"], paper_trading.MANUAL_BUY_REASON)
        status = body["status"]
        self.assertEqual(status["account"]["id"], paper_store.account_id_for(user["id"], "KR",
                                                                            self.db_path))
        self.assertEqual(len(status["positions"]), 1)
        self.assertEqual(status["trades"][0]["reason"], paper_trading.MANUAL_BUY_REASON)
        self.assertAlmostEqual(status["account"]["cash_krw"], SEED - 140_021.0, places=2)

    def test_sell_by_account_id_matches_the_market(self):
        user, token = self.token("민수")
        aid = paper_store.account_id_for(user["id"], "KR", self.db_path)
        self.post({"market": "KR", "side": "buy", "ticker": "005930.KS", "shares": 1}, token)
        response = self.post({"account_id": aid, "side": "sell", "ticker": "005930.KS"}, token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["order"]["side"], "sell")
        self.assertEqual(response.json()["status"]["positions"], [])

    def test_buy_by_amount_on_a_us_account_takes_dollars(self):
        _, token = self.token("민수")
        with patch.object(paper_trading, "default_prices", side_effect=us_prices(182.35)):
            response = self.post({"market": "US", "side": "buy", "ticker": "NVDA",
                                  "amount": 100}, token)
        self.assertEqual(response.status_code, 200, response.text)
        order = response.json()["order"]
        self.assertEqual(order["currency"], "USD")
        self.assertEqual(order["shares"], 0.5475)
        self.assertAlmostEqual(order["amount_native"], round(0.5475 * 182.35, 4), places=4)
        self.assertLessEqual(order["amount_krw"] + order["fee_krw"], 100 * FX + 0.01)

    def test_sell_by_ratio_is_forwarded_and_filled(self):
        _, token = self.token("민수")
        self.post({"market": "KR", "side": "buy", "ticker": "005930.KS", "shares": 4}, token)
        response = self.post({"market": "KR", "side": "sell", "ticker": "005930.KS",
                              "ratio": 0.5}, token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["order"]["shares"], 2.0)
        self.assertEqual(len(response.json()["status"]["positions"]), 1)

    def test_friend_cannot_order_on_the_admins_account(self):
        admin = paper_auth.ensure_admin(self.db_path)
        _, token = self.token("민수")
        admin_kr = paper_store.account_id_for(admin["id"], "KR", self.db_path)
        response = self.post({"account_id": admin_kr, "side": "buy", "ticker": "005930.KS",
                              "shares": 1}, token)
        self.assertEqual(response.status_code, 403, response.text)

    def test_admin_can_order_on_a_friends_account(self):
        admin = paper_auth.ensure_admin(self.db_path)
        admin_token, _ = paper_auth.sign_token(admin, self.db_path)
        friend, _ = paper_auth.authenticate("민수", "1234", self.db_path)
        friend_kr = paper_store.account_id_for(friend["id"], "KR", self.db_path)
        response = self.post({"account_id": friend_kr, "side": "buy", "ticker": "005930.KS",
                              "shares": 1}, admin_token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(paper_store.list_positions(self.db_path, friend_kr)), 1)
        self.assertEqual(paper_store.list_positions(
            self.db_path, paper_store.account_id_for(admin["id"], "KR", self.db_path)), [])

    def test_rejections_carry_a_code_and_a_readable_message(self):
        _, token = self.token("민수")
        cases = [
            ({"market": "US", "side": "buy", "ticker": "005930.KS", "shares": 1},
             400, "market_mismatch"),
            ({"market": "KR", "side": "buy", "ticker": "005930.KS", "shares": 100},
             400, "insufficient_cash"),
            ({"market": "KR", "side": "sell", "ticker": "005930.KS"},
             400, "no_position"),
            ({"market": "KR", "side": "buy", "query": "없는종목", "shares": 1},
             404, "symbol_not_found"),
            ({"market": "KR", "side": "buy", "ticker": "0059 30!", "shares": 1},
             400, "symbol_invalid"),
        ]
        for body, status, code in cases:
            with self.subTest(code=code):
                response = self.post(body, token)
                self.assertEqual(response.status_code, status, response.text)
                detail = response.json()["detail"]
                self.assertEqual(detail["code"], code)
                self.assertTrue(detail["message"])

    def test_ambiguous_query_returns_the_candidate_list(self):
        _, token = self.token("민수")
        with patch.object(stock_ask, "resolve",
                          side_effect=fake_resolve([("005930.KS", "삼성전자"),
                                                    ("005935.KS", "삼성전자우")])):
            response = self.post({"market": "KR", "side": "buy", "query": "삼성", "shares": 1},
                                 token)
        self.assertEqual(response.status_code, 404, response.text)
        detail = response.json()["detail"]
        self.assertEqual(detail["code"], "symbol_ambiguous")
        self.assertEqual([row["ticker"] for row in detail["candidates"]],
                         ["005930.KS", "005935.KS"])


# ---------------------------------------------------------------------------
# 4. 종목 검색 (수동 주문 화면의 후보 목록)
# ---------------------------------------------------------------------------


class SearchTests(unittest.TestCase):
    def search(self, query, market="", rows=None, yahoo=None, quotes=None):
        with patch.object(stock_ask.naver_finance, "resolve_ticker", return_value=rows), \
                patch.object(stock_ask, "_yahoo_search", return_value=yahoo or []), \
                patch.object(stock_ask.realtime_quotes, "get_prices", return_value=quotes or {}):
            return stock_ask.search(query, market=market)

    def test_korean_partial_name_lists_every_candidate_from_naver(self):
        rows = {"ticker": "005930.KS", "name": "삼성전자", "exchange": "KOSPI", "currency": "KRW",
                "candidates": [
                    {"ticker": "005930.KS", "name": "삼성전자", "exchange": "KOSPI",
                     "currency": "KRW"},
                    {"ticker": "005935.KS", "name": "삼성전자우", "exchange": "KOSPI",
                     "currency": "KRW"},
                    {"ticker": "006400.KS", "name": "삼성SDI", "exchange": "KOSPI",
                     "currency": "KRW"},
                ]}
        results = self.search("삼성", market="KR", rows=rows)
        self.assertEqual([row["ticker"] for row in results],
                         ["005930.KS", "005935.KS", "006400.KS"])
        self.assertTrue(all(row["market"] == "KR" for row in results))
        self.assertTrue(all(row["symbol"] == row["ticker"] for row in results))

    def test_kosdaq_and_us_small_caps_are_not_limited_to_the_indexes(self):
        kosdaq = {"ticker": "086520.KQ", "name": "에코프로", "exchange": "KOSDAQ",
                  "currency": "KRW",
                  "candidates": [{"ticker": "086520.KQ", "name": "에코프로", "exchange": "KOSDAQ",
                                  "currency": "KRW"}]}
        self.assertEqual([row["ticker"] for row in self.search("에코프로", market="KR",
                                                               rows=kosdaq)], ["086520.KQ"])
        yahoo = [{"ticker": "IONQ", "name": "IonQ, Inc.", "exchange": "NYSE", "currency": "USD",
                  "source": "yahoo_search"},
                 {"ticker": "005930.KS", "name": "삼성전자", "exchange": "KOSPI",
                  "currency": "KRW", "source": "yahoo_search"}]
        us = self.search("ionq", market="US", yahoo=yahoo)
        self.assertEqual([row["ticker"] for row in us], ["IONQ"])

    def test_builtin_names_resolve_without_network(self):
        with patch.object(stock_ask.naver_finance, "resolve_ticker") as naver, \
                patch.object(stock_ask, "_yahoo_search", return_value=[]), \
                patch.object(stock_ask.realtime_quotes, "get_prices", return_value={}):
            results = stock_ask.search("삼성전자", market="KR")
        self.assertEqual(results[0]["ticker"], "005930.KS")
        naver.assert_not_called()

    def test_live_prices_are_attached_when_available(self):
        rows = {"ticker": "005930.KS", "name": "삼성전자", "exchange": "KOSPI", "currency": "KRW",
                "candidates": [{"ticker": "005930.KS", "name": "삼성전자", "exchange": "KOSPI",
                                "currency": "KRW"}]}
        results = self.search("삼성전자", market="KR", rows=rows,
                              quotes={"005930.KS": {"price": 71_200.0, "source": "naver"}})
        self.assertEqual(results[0]["price"], 71_200.0)
        self.assertEqual(results[0]["price_source"], "naver")

    def test_price_is_null_when_the_quote_layer_has_nothing(self):
        results = self.search("삼성전자", market="KR")
        self.assertIsNone(results[0]["price"])
        self.assertIsNone(results[0]["price_source"])

    def test_market_filter_can_hide_every_candidate(self):
        rows = {"ticker": "005930.KS", "name": "삼성전자", "exchange": "KOSPI", "currency": "KRW",
                "candidates": [{"ticker": "005930.KS", "name": "삼성전자", "exchange": "KOSPI",
                                "currency": "KRW"}]}
        self.assertEqual(self.search("삼성전자", market="US", rows=rows), [])

    def test_empty_query_is_empty(self):
        self.assertEqual(stock_ask.search("   "), [])


@unittest.skipIf(TestClient is None, "httpx 미설치")
class SearchEndpointTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": os.path.join(self._tmp.name, "paper.db"),
            "PAPER_AUTO": "0", "PAPER_STATUS_PREWARM": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()

    def test_endpoint_passes_the_market_filter_and_returns_price_fields(self):
        import api
        client = TestClient(api.app)
        rows = [{"ticker": "086520.KQ", "symbol": "086520.KQ", "name": "에코프로",
                 "exchange": "KOSDAQ", "currency": "KRW", "market": "KR",
                 "price": 91_500.0, "price_source": "naver_realtime", "source": "naver"}]
        with patch.object(stock_ask, "search", return_value=rows) as search:
            response = client.get("/api/search?q=에코프로&market=KR")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"], rows)
        self.assertEqual(response.json()["market"], "KR")
        search.assert_called_once()
        self.assertEqual(search.call_args.kwargs["market"], "KR")

    def test_endpoint_survives_a_search_failure(self):
        import api
        client = TestClient(api.app)
        with patch.object(stock_ask, "search", side_effect=RuntimeError("boom")):
            response = client.get("/api/search?q=삼성")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"], [])

    def test_endpoint_needs_a_query(self):
        import api
        client = TestClient(api.app)
        self.assertEqual(client.get("/api/search").json()["results"], [])


if __name__ == "__main__":
    unittest.main()
