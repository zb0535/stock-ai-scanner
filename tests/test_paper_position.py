"""📈 보유 종목 상세(카드 클릭 → 주가 그래프 + 추가 매수·매도) 테스트.

다루는 것
1. `paper_trading.candle_series` — 종가 시계열 `[{date, close}]`, 개수 제한, 실패 시 빈 목록.
2. `paper_trading.position_detail` — 보유 포지션 평가 행 + 시계열, 미보유 404(`no_position`),
   다른 시장 종목 400(`market_mismatch`), 시세가 없어도 평단가로 평가해 돌려준다.
3. HTTP 표면 `GET /api/paper/position/{ticker}` — 토큰 필수(401), 본인 계좌만(남의 계좌 403).
4. `/api/stock/{ticker}` 응답에 `history`가 붙어도 기존 `levels`·`quarters`는 그대로다.

실행: python -m pytest tests/test_paper_position.py -q
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd

import paper_auth
import paper_store
import paper_trading
import stock_tools

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover - httpx 미설치
    TestClient = None

HEADER = "X-Paper-User-Token"
SEED = 1_000_000.0
FX = 1_380.0


def kr_prices(price):
    return lambda symbols: ({sym: float(price) for sym in symbols}, {sym: "test" for sym in symbols})


def us_prices(price):
    return lambda symbols: ({sym: float(price) for sym in symbols}, {sym: "finnhub_quote" for sym in symbols})


def close_frame(closes):
    """`_closes_of`가 읽는 모양(Close 열 + 날짜 인덱스)의 일봉 프레임."""
    index = pd.date_range("2026-09-01", periods=len(closes), freq="D")
    return pd.DataFrame({"Close": [float(value) for value in closes]}, index=index)


class PositionCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
                                          "PAPER_STATUS_PREWARM": "0",
                                          "PAPER_TOKEN_SECRET": "position-detail-test"})  # nosec B105 - 테스트용 토큰 서명 키
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()

    def tearDown(self):
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()

    def buy(self, ticker="005930.KS", market="KR", shares=3, price=70_000):
        return paper_trading.manual_order(
            side="buy", user_id=paper_store.DEFAULT_USER_ID, market=market, ticker=ticker,
            shares=shares, db_path=self.db_path, price_fn=kr_prices(price),
            fx_fn=lambda: {"rate": FX, "source": "test"})


class CandleSeriesTests(PositionCase):
    def test_returns_dates_and_closes_for_the_requested_window(self):
        frame = close_frame([100, 101, 102, 103, 104])
        rows = paper_trading.candle_series("005930.KS", points=3, history_fn=lambda *a: frame)
        self.assertEqual([row["date"] for row in rows], ["2026-09-03", "2026-09-04", "2026-09-05"])
        self.assertEqual([row["close"] for row in rows], [102.0, 103.0, 104.0])

    def test_empty_frame_and_failures_give_an_empty_list(self):
        self.assertEqual(paper_trading.candle_series("NVDA", history_fn=lambda *a: None), [])
        self.assertEqual(paper_trading.candle_series("NVDA", history_fn=lambda *a: pd.DataFrame()), [])

        def boom(*_args):
            raise RuntimeError("yahoo down")

        self.assertEqual(paper_trading.candle_series("NVDA", history_fn=boom), [])

    def test_default_window_is_sixty_points(self):
        frame = close_frame(range(1, 101))
        rows = paper_trading.candle_series("NVDA", history_fn=lambda *a: frame)
        self.assertEqual(len(rows), 60)
        self.assertEqual(rows[-1]["close"], 100.0)


class PositionDetailTests(PositionCase):
    def detail(self, **kwargs):
        kwargs.setdefault("user_id", paper_store.DEFAULT_USER_ID)
        kwargs.setdefault("db_path", self.db_path)
        kwargs.setdefault("price_fn", kr_prices(80_000))
        kwargs.setdefault("history_fn", lambda *a: close_frame([70_000, 75_000, 80_000]))
        return paper_trading.position_detail(**kwargs)

    def test_returns_the_position_row_and_price_history(self):
        self.buy(shares=3)
        body = self.detail(market="KR", ticker="005930.KS")
        self.assertEqual(body["ticker"], "005930.KS")
        self.assertEqual(body["currency"], "KRW")
        self.assertEqual(body["price"], 80_000.0)
        self.assertEqual(body["position"]["shares"], 3)
        self.assertEqual(body["position"]["current_price"], 80_000.0)
        self.assertAlmostEqual(body["position"]["pnl_krw"], 3 * (80_000 - 70_000) - 31.5, places=2)
        self.assertEqual(body["history_points"], 3)
        self.assertEqual(body["history"][-1], {"date": "2026-09-03", "close": 80_000.0})

    def test_us_position_reports_the_fx_rate_and_dollar_price(self):
        self.buy(ticker="NVDA", market="US", shares=1.5, price=182.35)
        body = self.detail(market="US", ticker="NVDA", price_fn=us_prices(190.0),
                           fx_fn=lambda: {"rate": FX, "source": "test"})
        self.assertEqual(body["currency"], "USD")
        self.assertEqual(body["fx_rate"], FX)
        self.assertEqual(body["price"], 190.0)
        self.assertEqual(body["position"]["shares"], 1.5)

    def test_a_ticker_that_is_not_held_is_404(self):
        self.buy()
        with self.assertRaises(paper_trading.OrderError) as ctx:
            self.detail(market="KR", ticker="000660.KS")
        self.assertEqual(ctx.exception.code, "no_position")
        self.assertEqual(ctx.exception.status, 404)

    def test_a_ticker_of_the_other_market_is_rejected(self):
        self.buy()
        with self.assertRaises(paper_trading.OrderError) as ctx:
            self.detail(market="US", ticker="005930.KS")
        self.assertEqual(ctx.exception.code, "market_mismatch")
        self.assertEqual(ctx.exception.status, 400)

    def test_a_price_lookup_failure_still_opens_with_the_stored_cost(self):
        self.buy(shares=2)

        def boom(_symbols):
            raise RuntimeError("quote layer down")

        body = self.detail(market="KR", ticker="005930.KS", price_fn=boom)
        self.assertEqual(body["price"], 70_000.0)                  # 평단가 폴백
        self.assertEqual(body["position"]["price_source"], "avg_price_fallback")
        self.assertEqual(len(body["history"]), 3)


@unittest.skipIf(TestClient is None, "httpx 미설치")
class PositionApiTests(PositionCase):
    def setUp(self):
        super().setUp()
        import api
        self.client = TestClient(api.app)
        price_patch = patch.object(paper_trading, "default_prices", side_effect=kr_prices(80_000))
        price_patch.start()
        self.addCleanup(price_patch.stop)
        fx_patch = patch.object(paper_trading, "get_usd_krw",
                                return_value={"rate": FX, "source": "test"})
        fx_patch.start()
        self.addCleanup(fx_patch.stop)
        hist_patch = patch.object(stock_tools, "get_history",
                                   return_value=close_frame([70_000, 74_000, 80_000]))
        hist_patch.start()
        self.addCleanup(hist_patch.stop)

    def token(self, nickname="민수", pin="1234"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token

    def test_without_a_token_it_is_401(self):
        response = self.client.get("/api/paper/position/005930.KS?market=KR")
        self.assertEqual(response.status_code, 401)

    def test_own_position_returns_the_chart_and_the_row(self):
        user, token = self.token()
        paper_trading.manual_order(side="buy", user_id=user["id"], market="KR",
                                   ticker="005930.KS", shares=2, db_path=self.db_path,
                                   price_fn=kr_prices(70_000))
        response = self.client.get("/api/paper/position/005930.KS?market=KR",
                                   headers={HEADER: token})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["ticker"], "005930.KS")
        self.assertEqual(body["position"]["shares"], 2)
        self.assertEqual(len(body["history"]), 3)
        self.assertEqual(body["history"][0]["close"], 70_000.0)

    def test_position_of_another_market_is_400(self):
        _, token = self.token()
        response = self.client.get("/api/paper/position/NVDA?market=KR", headers={HEADER: token})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["detail"]["code"], "market_mismatch")

    def test_a_friend_cannot_read_the_admins_position(self):
        admin = paper_auth.ensure_admin(self.db_path)
        paper_trading.manual_order(side="buy", user_id=admin["id"], market="KR",
                                   ticker="005930.KS", shares=1, db_path=self.db_path,
                                   price_fn=kr_prices(70_000))
        _, token = self.token()
        response = self.client.get("/api/paper/position/005930.KS?market=KR",
                                   headers={HEADER: token})
        self.assertEqual(response.status_code, 404, response.text)   # 본인 계좌엔 없다


@unittest.skipIf(TestClient is None, "httpx 미설치")
class StockDetailHistoryTests(unittest.TestCase):
    """`GET /api/stock/{ticker}` — 기존 `levels`는 그대로 두고 `history`(최근 종가)만 더한다."""

    def test_history_is_attached_and_the_existing_fields_stay(self):
        import api
        client = TestClient(api.app)
        frame = pd.DataFrame(
            {"High": [110.0, 112.0], "Low": [98.0, 100.0], "Close": [100.0, 105.0]},
            index=pd.date_range("2026-11-01", periods=2))
        with patch.object(stock_tools, "get_history", return_value=frame), \
                patch.object(api.yf, "Ticker") as ticker_cls, \
                patch.object(api.realtime_quotes, "get_prices", return_value={}), \
                patch.object(api.naver_finance, "currency_for", return_value="USD"):
            ticker_cls.return_value.quarterly_income_stmt = None
            response = client.get("/api/stock/NVDA")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["levels"]["current"], 105.0)
        self.assertEqual(body["levels"]["support_60d"], 98.0)
        self.assertEqual(body["history"], [{"date": "2026-11-01", "close": 100.0},
                                           {"date": "2026-11-02", "close": 105.0}])


if __name__ == "__main__":
    unittest.main()
