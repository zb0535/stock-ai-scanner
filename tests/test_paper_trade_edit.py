"""v2.25 — 관리자가 지정한 계정의 실제 체결가(매수가) 수정.

다루는 것
1. `allow_trade_edit` 계좌 컬럼 — 기본 꺼짐(False), `POST /api/paper/admin/account-settings`로
   계좌별 ON/OFF, `GET /api/paper/admin/users`·`status`의 `account`에 그대로 실린다.
2. `POST /api/paper/trade/edit-price` — 켜진 계좌(또는 관리자)만. 열려 있지 않으면 403,
   매도·배당 체결 400, 없는 체결 404, 현금이 모자라는 상향 400(`cash_below_zero`).
3. 단가를 올리면/내리면 `price`·`amount_krw`·`fee_krw`·`settle_krw`가 새 단가로 다시 계산되고
   계좌 현금이 정산액 차액만큼 움직인다. 그 종목을 들고 있으면 포지션 원가·평단도 다시 계산된다
   (매수 원가 합계 − 이미 판 몫의 원가, 평단은 매수 수량 가중 평균).

실행: python -m pytest tests/test_paper_trade_edit.py -q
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

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - httpx 미설치
    TestClient = None

HEADER = "X-Paper-User-Token"
SEED = 1_000_000.0
FX = 1_380.0


def kr_prices(price):
    return lambda symbols: ({sym: float(price) for sym in symbols},
                            {sym: "test" for sym in symbols})


def us_prices(price):
    return lambda symbols: ({sym: float(price) for sym in symbols},
                            {sym: "test" for sym in symbols})


class TradeEditCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
                                          "PAPER_STATUS_PREWARM": "0",
                                          "PAPER_TOKEN_SECRET": "trade-edit-test"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()

    def tearDown(self):
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()

    # --- 도우미 ---------------------------------------------------------------
    def order(self, **kwargs):
        kwargs.setdefault("user_id", paper_store.DEFAULT_USER_ID)
        kwargs.setdefault("db_path", self.db_path)
        kwargs.setdefault("price_fn", kr_prices(70_000))
        kwargs.setdefault("fx_fn", lambda: {"rate": FX, "source": "test"})
        return paper_trading.manual_order(**kwargs)

    def account(self, market="KR", user_id=paper_store.DEFAULT_USER_ID):
        aid = paper_store.account_id_for(user_id, market, self.db_path)
        return paper_store.get_account(aid, self.db_path)

    def position(self, ticker="005930.KS", market="KR"):
        aid = paper_store.account_id_for(paper_store.DEFAULT_USER_ID, market, self.db_path)
        return paper_store.get_position(ticker, self.db_path, aid)

    def edit(self, trade_id, new_price, **kwargs):
        kwargs.setdefault("account_id", self.account()["id"])
        kwargs.setdefault("db_path", self.db_path)
        return paper_trading.edit_buy_trade_price(trade_id=trade_id, new_price=new_price, **kwargs)

    def enable_edit(self, market="KR"):
        return paper_trading.admin_account_settings(
            paper_store.DEFAULT_USER_ID, market=market, allow_trade_edit=True,
            db_path=self.db_path)


# ---------------------------------------------------------------------------
# 1. 계좌 컬럼 · 관리자 설정
# ---------------------------------------------------------------------------


class AccountFlagTests(TradeEditCase):
    def test_default_is_off(self):
        self.assertFalse(self.account()["allow_trade_edit"])
        self.assertFalse(self.account("US")["allow_trade_edit"])

    def test_admin_settings_turn_the_flag_on_and_off(self):
        result = self.enable_edit("KR")
        self.assertTrue(result["settings"]["allow_trade_edit"])
        self.assertTrue(result["account"]["allow_trade_edit"])
        self.assertTrue(self.account("KR")["allow_trade_edit"])
        self.assertFalse(self.account("US")["allow_trade_edit"])   # 다른 계좌는 그대로

        off = paper_trading.admin_account_settings(
            paper_store.DEFAULT_USER_ID, market="KR", allow_trade_edit=False,
            db_path=self.db_path)
        self.assertFalse(off["settings"]["allow_trade_edit"])
        self.assertFalse(self.account("KR")["allow_trade_edit"])

    def test_us_account_can_also_be_opened(self):
        result = self.enable_edit("US")
        self.assertTrue(result["settings"]["allow_trade_edit"])
        self.assertTrue(self.account("US")["allow_trade_edit"])

    def test_setting_other_options_keeps_the_flag(self):
        self.enable_edit("KR")
        paper_trading.admin_account_settings(
            paper_store.DEFAULT_USER_ID, market="KR", allow_min_one_share=True,
            db_path=self.db_path)
        self.assertTrue(self.account("KR")["allow_trade_edit"])

    def test_admin_users_list_carries_the_flag(self):
        paper_auth.ensure_admin(self.db_path)
        self.enable_edit("KR")
        body = paper_trading.admin_users(db_path=self.db_path, price_fn=kr_prices(70_000),
                                         fx_fn=lambda: {"rate": FX, "source": "test"})
        row = next(item for item in body["users"]
                   if item["user_id"] == paper_store.DEFAULT_USER_ID)
        self.assertTrue(row["kr"]["allow_trade_edit"])
        self.assertFalse(row["us"]["allow_trade_edit"])


# ---------------------------------------------------------------------------
# 2. 체결가 수정 — 권한 · 계산
# ---------------------------------------------------------------------------


class TradeEditTests(TradeEditCase):
    def test_closed_account_is_forbidden(self):
        order = self.order(side="buy", market="KR", ticker="005930.KS", shares=3)
        with self.assertRaises(paper_trading.OrderError) as ctx:
            self.edit(order["trade"]["id"], 72_000)
        self.assertEqual(ctx.exception.code, "trade_edit_forbidden")
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(self.order_trade(order["trade"]["id"])["price"], 70_000)

    def test_admin_can_edit_without_the_flag(self):
        order = self.order(side="buy", market="KR", ticker="005930.KS", shares=3)
        result = self.edit(order["trade"]["id"], 72_000, allow_edit=True)
        self.assertEqual(result["trade"]["price"], 72_000)

    def test_higher_price_recomputes_amount_fee_and_cash(self):
        self.enable_edit("KR")
        order = self.order(side="buy", market="KR", ticker="005930.KS", shares=3)
        self.assertAlmostEqual(self.account()["cash_krw"], SEED - 210_031.5, places=2)

        result = self.edit(order["trade"]["id"], 72_000)

        trade = result["trade"]
        self.assertEqual(trade["price"], 72_000)
        self.assertEqual(trade["amount_krw"], 216_000.0)         # 3주 × 72,000원
        self.assertEqual(trade["fee_krw"], 32.4)                 # 매수 0.015%
        self.assertEqual(trade["settle_krw"], 216_032.4)         # 지출 = 금액 + 수수료
        self.assertAlmostEqual(result["delta_krw"], 6_000.9, places=2)
        self.assertAlmostEqual(result["cash_krw"], SEED - 216_032.4, places=2)
        self.assertAlmostEqual(self.account()["cash_krw"], SEED - 216_032.4, places=2)

        position = self.position()
        self.assertAlmostEqual(position["cost_krw"], 216_032.4, places=2)
        self.assertAlmostEqual(position["avg_price"], 72_000.0, places=2)

    def test_lower_price_returns_cash_and_lowers_the_average(self):
        self.enable_edit("KR")
        order = self.order(side="buy", market="KR", ticker="005930.KS", shares=3)
        result = self.edit(order["trade"]["id"], 68_000)

        self.assertLess(result["delta_krw"], 0)
        self.assertAlmostEqual(result["cash_krw"], SEED - 204_030.6, places=2)  # 204,000 + 30.6
        self.assertAlmostEqual(self.position()["cost_krw"], 204_030.6, places=2)
        self.assertAlmostEqual(self.position()["avg_price"], 68_000.0, places=2)

    def test_insufficient_cash_is_rejected_and_nothing_changes(self):
        self.enable_edit("KR")
        order = self.order(side="buy", market="KR", ticker="005930.KS", amount=990_000)
        cash_before = self.account()["cash_krw"]
        with self.assertRaises(paper_trading.OrderError) as ctx:
            self.edit(order["trade"]["id"], 80_000)
        self.assertEqual(ctx.exception.code, "cash_below_zero")
        self.assertEqual(ctx.exception.status, 400)
        self.assertAlmostEqual(self.account()["cash_krw"], cash_before, places=2)
        self.assertEqual(self.order_trade(order["trade"]["id"])["price"], 70_000)

    def test_sell_trade_is_rejected(self):
        self.enable_edit("KR")
        self.order(side="buy", market="KR", ticker="005930.KS", shares=3)
        sold = self.order(side="sell", market="KR", ticker="005930.KS", shares=1)
        with self.assertRaises(paper_trading.OrderError) as ctx:
            self.edit(sold["trade"]["id"], 75_000)
        self.assertEqual(ctx.exception.code, "trade_not_buy")

    def test_unknown_trade_is_404(self):
        self.enable_edit("KR")
        with self.assertRaises(paper_trading.OrderError) as ctx:
            self.edit(9_999, 70_000)
        self.assertEqual(ctx.exception.code, "trade_not_found")
        self.assertEqual(ctx.exception.status, 404)

    def test_zero_or_negative_price_is_rejected(self):
        self.enable_edit("KR")
        order = self.order(side="buy", market="KR", ticker="005930.KS", shares=1)
        for bad in (0, -1, "abc"):
            with self.assertRaises(paper_trading.OrderError) as ctx:
                self.edit(order["trade"]["id"], bad)
            self.assertEqual(ctx.exception.code, "price_invalid")
        self.assertEqual(self.order_trade(order["trade"]["id"])["price"], 70_000)

    def test_other_accounts_trade_is_not_found(self):
        """다른 계좌(미국)의 체결 id로 한국 계좌를 고치려 하면 찾지 못한다."""
        self.enable_edit("KR")
        us_order = self.order(side="buy", market="US", ticker="NVDA", shares=1.5,
                              price_fn=us_prices(180.0))
        with self.assertRaises(paper_trading.OrderError) as ctx:
            self.edit(us_order["trade"]["id"], 200.0)
        self.assertEqual(ctx.exception.code, "trade_not_found")

    def test_us_trade_keeps_the_fx_rate(self):
        self.enable_edit("US")
        order = self.order(side="buy", market="US", ticker="NVDA", shares=2,
                           price_fn=us_prices(180.0))
        result = self.edit(order["trade"]["id"], 200.0, account_id=self.account("US")["id"])
        trade = result["trade"]
        self.assertEqual(trade["fx_rate"], FX)
        self.assertAlmostEqual(trade["amount_krw"], round(2 * 200.0 * FX, 2), places=2)
        self.assertAlmostEqual(trade["settle_krw"],
                               round(2 * 200.0 * FX * (1 + paper_trading.BUY_FEE_RATE["US"]), 2),
                               places=2)

    def test_position_cost_uses_the_whole_buy_history_minus_sold_cost(self):
        """첫 매수를 고치면 그 종목 매수 원가 합계에서 이미 판 몫의 원가를 뺀 값이 남는다."""
        self.enable_edit("KR")
        first = self.order(side="buy", market="KR", ticker="005930.KS", shares=2)
        self.order(side="buy", market="KR", ticker="005930.KS", shares=3)
        self.order(side="sell", market="KR", ticker="005930.KS", shares=2)
        self.assertAlmostEqual(self.position()["cost_krw"], 210_031.5, places=2)

        self.edit(first["trade"]["id"], 60_000)

        position = self.position()
        # 매수 원가 (2×60,000+18) + (3×70,000+31.5) = 330,049.5, 판 몫 원가 140,021
        self.assertAlmostEqual(position["cost_krw"], 190_028.5, places=2)
        self.assertAlmostEqual(position["avg_price"], (2 * 60_000 + 3 * 70_000) / 5, places=4)
        self.assertEqual(position["shares"], 3.0)
        self.assertIsNone(position["peak_pnl_pct"])   # 평단이 바뀌면 고점 지표는 지운다

    def test_editing_after_full_sale_leaves_no_position(self):
        self.enable_edit("KR")
        order = self.order(side="buy", market="KR", ticker="005930.KS", shares=2)
        self.order(side="sell", market="KR", ticker="005930.KS")
        self.assertIsNone(self.position())
        result = self.edit(order["trade"]["id"], 71_000)
        self.assertIsNone(result["position"])
        self.assertIsNone(self.position())

    # --- 내부 도우미 -----------------------------------------------------------
    def order_trade(self, trade_id):
        return paper_store.get_trade(trade_id, self.db_path, self.account()["id"])


# ---------------------------------------------------------------------------
# 3. HTTP 표면 — POST /api/paper/trade/edit-price
# ---------------------------------------------------------------------------


@unittest.skipIf(TestClient is None, "fastapi TestClient 없음")
class TradeEditApiTests(TradeEditCase):
    def setUp(self):
        super().setUp()
        import api
        self.client = TestClient(api.app)
        price_patch = patch.object(paper_trading, "default_prices",
                                   side_effect=kr_prices(70_000))
        price_patch.start()
        self.addCleanup(price_patch.stop)
        fx_patch = patch.object(paper_trading, "get_usd_krw",
                                return_value={"rate": FX, "source": "test"})
        fx_patch.start()
        self.addCleanup(fx_patch.stop)

    def token(self, nickname, pin="1234"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token

    def post(self, body, token=None, path="/api/paper/trade/edit-price"):
        headers = {HEADER: token} if token else {}
        return self.client.post(path, headers=headers, json=body)

    def buy(self, token, shares=3, market="KR", ticker="005930.KS"):
        response = self.post({"market": market, "side": "buy", "ticker": ticker,
                              "shares": shares}, token, path="/api/paper/order")
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["order"]["trade"]["id"]

    def test_without_token_is_401(self):
        response = self.post({"market": "KR", "trade_id": 1, "new_price": 71_000})
        self.assertEqual(response.status_code, 401)

    def test_closed_account_is_403(self):
        user, token = self.token("민수")
        trade_id = self.buy(token)
        response = self.post({"market": "KR", "trade_id": trade_id, "new_price": 71_000}, token)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()["detail"]["code"], "trade_edit_forbidden")

    def test_open_account_edits_and_returns_refreshed_status(self):
        user, token = self.token("민수")
        trade_id = self.buy(token)
        paper_trading.admin_account_settings(user["id"], market="KR", allow_trade_edit=True,
                                             db_path=self.db_path)

        response = self.post({"market": "KR", "trade_id": trade_id, "new_price": 72_000}, token)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["trade"]["price"], 72_000)
        self.assertEqual(body["trade"]["settle_krw"], 216_032.4)
        self.assertTrue(body["settings"]["allow_trade_edit"])
        self.assertTrue(body["status"]["account"]["allow_trade_edit"])
        self.assertAlmostEqual(body["status"]["account"]["cash_krw"], SEED - 216_032.4, places=2)
        self.assertAlmostEqual(body["status"]["positions"][0]["cost_krw"], 216_032.4, places=2)

    def test_another_persons_account_needs_admin(self):
        owner, owner_token = self.token("민수")
        trade_id = self.buy(owner_token)
        paper_trading.admin_account_settings(owner["id"], market="KR", allow_trade_edit=True,
                                             db_path=self.db_path)
        _, other_token = self.token("철수")
        aid = paper_store.account_id_for(owner["id"], "KR", self.db_path)
        response = self.post({"account_id": aid, "trade_id": trade_id, "new_price": 71_000},
                             other_token)
        self.assertEqual(response.status_code, 403, response.text)

    def test_cash_below_zero_is_400(self):
        user, token = self.token("민수")
        trade_id = self.buy(token, shares=14)
        paper_trading.admin_account_settings(user["id"], market="KR", allow_trade_edit=True,
                                             db_path=self.db_path)
        response = self.post({"market": "KR", "trade_id": trade_id, "new_price": 90_000}, token)
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"]["code"], "cash_below_zero")

    def test_admin_account_settings_accepts_the_flag(self):
        _, token = self.token("관리자아님")
        admin = paper_auth.ensure_admin(self.db_path)
        admin_token, _ = paper_auth.sign_token(admin, self.db_path)
        response = self.post({"user_id": admin["id"], "market": "KR", "allow_trade_edit": True},
                             admin_token, path="/api/paper/admin/account-settings")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["settings"]["allow_trade_edit"])
        # 비관리자는 그 경로를 쓸 수 없다.
        denied = self.post({"user_id": admin["id"], "market": "KR", "allow_trade_edit": False},
                           token, path="/api/paper/admin/account-settings")
        self.assertEqual(denied.status_code, 403)


if __name__ == "__main__":
    unittest.main()
