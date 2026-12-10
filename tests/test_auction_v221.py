"""🔨 경매 게임 v2.21 — 하루 3품목(국장·미장 완전 랜덤) · 원화↔달러 환전 · 통화별 예치·반환.

다루는 것
1. 하루 3개 동시 오픈: 서로 다른 종목, 슬롯 1~3, 국장/미장 혼합 가능, 전날 출품 제외.
2. 국장은 KRW·미장은 USD 지갑. 시작가는 실제 가치(주가×수량)의 50~80%(국장 1,000원·미장 $1 단위,
   언제나 실제 가치보다 낮다). 시세를 못 받았을 때만 국장 4만~25만 원·미장 $30~$200.
3. 미장 초고가주(1주 > $300)는 출품에서 건너뛴다.
4. 입찰 예치·반환은 그 라운드 통화 지갑에서만 일어난다(원화↔달러가 섞이지 않는다).
5. 환전: 실시간 환율 + 스프레드 0.05%, 이력(`auction_exchanges`) 기록, 잔액 부족 거절.
6. 낙찰: 미장 보유는 market=US·currency=USD, 매도하면 달러 지갑으로 입금(수수료 0.1%).
7. 랭킹 총자산 = 원화 + 달러×환율 + 보유 평가액(미장은 환율 환산).
8. v2.20 DB(단일 라운드) 마이그레이션: 컬럼 추가 후 기존 라운드는 국장으로 읽힌다.
9. HTTP: `/api/auction/exchange`, `/api/auction/bid`의 `amount`, 관리자 3개 오픈·전체 마감.

실행: python -m pytest tests/test_auction_v221.py -q
"""

import os
import random
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auction  # noqa: E402
import auction_store  # noqa: E402
import paper_auth  # noqa: E402
import paper_store  # noqa: E402

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - httpx 미설치
    TestClient = None

KST = auction.KST
SEED = 1_000_000.0
RATE = 1_300.0

MIXED = [
    {"symbol": "005930.KS", "name": "삼성전자", "market": "KR"},
    {"symbol": "000660.KS", "name": "SK하이닉스", "market": "KR"},
    {"symbol": "035420.KS", "name": "NAVER", "market": "KR"},
    {"symbol": "051910.KS", "name": "LG화학", "market": "KR"},
    {"symbol": "068270.KS", "name": "셀트리온", "market": "KR"},
    {"symbol": "AAPL", "name": "Apple", "market": "US"},
    {"symbol": "MSFT", "name": "Microsoft", "market": "US"},
    {"symbol": "KO", "name": "Coca-Cola", "market": "US"},
    {"symbol": "JNJ", "name": "Johnson & Johnson", "market": "US"},
    {"symbol": "XOM", "name": "Exxon Mobil", "market": "US"},
]
PRICES = {
    "005930.KS": 75_000.0, "000660.KS": 180_000.0, "035420.KS": 210_000.0,
    "051910.KS": 400_000.0, "068270.KS": 180_000.0,
    "AAPL": 230.0, "MSFT": 420.0, "KO": 62.0, "JNJ": 150.0, "XOM": 110.0,
    "BKNG": 5_000.0,
}


def kst(year=2026, month=12, day=2, hour=10, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=KST)


# 테스트는 시계를 고정한다 — `now`를 넘기지 않는 호출(입찰·매도·조회)도
# 고정 기준 시각을 쓰게 해야 날짜가 지나도 결과가 같다.
_REAL_KST_NOW = auction.kst_now


def quotes(tickers, db_path=None):
    return {str(t).upper(): {"price": PRICES.get(str(t).upper()), "source": "test"}
            for t in (tickers or [])}


class AuctionCase(unittest.TestCase):
    """공통 준비 — 임시 SQLite DB, 고정 종목 목록·고정 실제가·고정 환율."""

    universe = MIXED

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "auction.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0", "AUCTION_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0", "PAPER_TOKEN_SECRET": "auction-test-secret",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        auction.clear_caches()
        auction.stop_scheduler()
        auction_store._READY.clear()
        auction._LEADER_CACHE.clear()
        paper_auth._SECRET_CACHE.clear()
        paper_auth._ADMIN_CACHE.clear()
        paper_auth.reset_attempts()
        # now를 안 넘기는 호출은 고정 시각(기본 kst())으로 — 날짜가 지나도 같은 결과.
        self.clock_patch = patch.object(
            auction, "kst_now",
            lambda now=None: _REAL_KST_NOW(now) if now is not None else kst())
        self.clock_patch.start()
        self.addCleanup(self.clock_patch.stop)
        # 종목 목록·실제가·환율은 네트워크 없이 고정한다.
        self.universe_patch = patch.object(auction, "_universe", lambda: list(self.universe))
        self.universe_patch.start()
        self.addCleanup(self.universe_patch.stop)
        self.price_patch = patch.object(auction, "prices_for", quotes)
        self.price_patch.start()
        self.addCleanup(self.price_patch.stop)
        self.fx_patch = patch.object(auction.paper_trading, "get_usd_krw",
                                     lambda force=False: {"rate": RATE, "source": "test"})
        self.fx_patch.start()
        self.addCleanup(self.fx_patch.stop)

    def tearDown(self):
        auction.clear_caches()
        auction.stop_scheduler()
        auction._LEADER_CACHE.clear()

    def user(self, nickname="현우", pin="1234", admin=False):
        try:
            user = paper_auth.get_user_by_nickname(nickname, self.db_path)
        except Exception:
            user = None
        if not user:
            user = paper_auth.ensure_admin(self.db_path) if admin else \
                paper_auth.create_user(nickname, pin, self.db_path)
        return {"id": user["id"], "nickname": user["nickname"], "is_admin": bool(user["is_admin"])}

    def open_us(self, now=None, rng=None):
        return auction.open_round(db_path=self.db_path, now=now or kst(),
                                  rng=rng or random.Random(1), market="US")

    def open_kr(self, now=None, rng=None):
        return auction.open_round(db_path=self.db_path, now=now or kst(),
                                  rng=rng or random.Random(2), market="KR")

    def account(self, uid):
        return auction_store.get_account(uid, self.db_path)

    def set_usd(self, uid, value):
        with auction_store._connection(self.db_path, write=True) as (conn, backend):
            auction_store.ensure_account(conn, backend, uid)
            auction_store.set_cash_usd(conn, backend, uid, value)


# ---------------------------------------------------------------------------
# 1. 하루 3품목 · 국장/미장 혼합
# ---------------------------------------------------------------------------


class DailyThreeTests(AuctionCase):
    def test_three_rounds_are_opened_with_mixed_markets(self):
        opened = auction.open_daily(now=kst(hour=9, minute=5), db_path=self.db_path,
                                    rng=random.Random(11))
        self.assertEqual(len(opened), 3)
        rounds = auction_store.rounds_on("2026-12-02", self.db_path)
        self.assertEqual(len(rounds), 3)
        self.assertEqual(sorted(row["slot_index"] for row in rounds), [1, 2, 3])
        self.assertEqual(len({row["ticker"] for row in rounds}), 3)   # 중복 없음
        for row in rounds:
            total = PRICES[row["ticker"]] * row["shares"]
            self.assertLess(row["start_price_krw"], total)      # 시작가는 실지 가치보다 싸다
            if row["market"] == "US":
                self.assertEqual(row["currency"], "USD")
                self.assertEqual(row["start_price_krw"] % 1, 0)
                self.assertGreaterEqual(row["start_price_krw"], total * 0.50 - 1)
                self.assertLessEqual(row["start_price_krw"], total * 0.80)
                self.assertGreaterEqual(row["shares"], 1)
                self.assertLessEqual(row["shares"], auction.BUNDLE_MAX_SHARES_US)
            else:
                self.assertEqual(row["market"], "KR")
                self.assertEqual(row["currency"], "KRW")
                self.assertEqual(row["start_price_krw"] % 1_000, 0)
                self.assertGreaterEqual(row["start_price_krw"], total * 0.50 - 1_000)
                self.assertLessEqual(row["start_price_krw"], total * 0.80)
            self.assertEqual(row["status"], "open")
        # 미장 묶음은 실제 주가 기준 $110 안팎.
        for row in rounds:
            if row["ticker"] == "KO":
                self.assertEqual(row["shares"], 2)     # 62 * 2 = 124
            if row["ticker"] == "AAPL":
                self.assertEqual(row["shares"], 1)     # 230 * 1

    def test_start_price_is_50_to_80_percent_for_both_markets(self):
        """실제 주가가 알려진 종목은 국장·미장 모두 시작가 < 주가×수량, 50~80% 구간."""
        for market, step, seed in (("KR", 1_000, 31), ("US", 1, 32)):
            for day in range(1, 6):
                auction_store.reset_all(self.db_path)
                row = auction.open_round(db_path=self.db_path, now=kst(day=day),
                                         rng=random.Random(day + seed), market=market)
                total = PRICES[row["ticker"]] * row["shares"]
                self.assertEqual(row["market"], market)
                self.assertEqual(row["start_price_krw"] % step, 0)
                self.assertLess(row["start_price_krw"], total)
                self.assertGreaterEqual(row["start_price_krw"], total * 0.50 - step)
                self.assertLessEqual(row["start_price_krw"], total * 0.80)

    def test_market_is_random_across_days(self):
        """국장만/미장만/혼합이 모두 나올 수 있다(시드만 바꿔도 조합이 달라진다)."""
        combos = set()
        for day in range(2, 12):
            auction_store.reset_all(self.db_path)
            auction.open_daily(now=kst(day=day, hour=9, minute=5), db_path=self.db_path,
                               rng=random.Random(day))
            rounds = auction_store.rounds_on(f"2026-12-{day:02d}", self.db_path)
            combos.add(tuple(row["market"] for row in rounds))
        self.assertGreater(len(combos), 1)
        self.assertTrue(any("US" in combo for combo in combos))

    def test_previous_day_tickers_are_excluded(self):
        auction.open_daily(now=kst(day=1, hour=9, minute=5), db_path=self.db_path,
                           rng=random.Random(3))
        day1 = {row["ticker"] for row in auction_store.rounds_on("2026-12-01", self.db_path)}
        auction.open_daily(now=kst(day=2, hour=9, minute=5), db_path=self.db_path,
                           rng=random.Random(4))
        day2 = {row["ticker"] for row in auction_store.rounds_on("2026-12-02", self.db_path)}
        self.assertEqual(len(day1), 3)
        self.assertEqual(len(day2), 3)
        self.assertFalse(day1 & day2)

    def test_expensive_us_stock_is_skipped(self):
        universe = [{"symbol": "BKNG", "name": "Booking", "market": "US"},
                    {"symbol": "AAPL", "name": "Apple", "market": "US"},
                    {"symbol": "005930.KS", "name": "삼성전자", "market": "KR"}]
        with patch.object(auction, "_universe", lambda: list(universe)):
            picked = set()
            for seed in range(20):
                auction_store.reset_all(self.db_path)
                row = auction.open_round(db_path=self.db_path, now=kst(),
                                         rng=random.Random(seed), market="US")
                picked.add(row["ticker"])
        self.assertNotIn("BKNG", picked)       # 1주 $5,000 — 시드로 겨룰 수 없다
        self.assertTrue(picked)

    def test_fourth_round_same_day_is_refused(self):
        auction.open_daily(now=kst(), db_path=self.db_path, rng=random.Random(5))
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.open_round(db_path=self.db_path, now=kst())
        self.assertEqual(ctx.exception.code, "round_limit")


# ---------------------------------------------------------------------------
# 2. 통화별 입찰·예치·반환
# ---------------------------------------------------------------------------


class CurrencyBidTests(AuctionCase):
    def test_us_bid_deposits_and_refunds_usd_only(self):
        me = self.user("현우")
        friend = self.user("민수")
        round_row = self.open_us(rng=random.Random(7))
        self.assertEqual(round_row["currency"], "USD")
        self.set_usd(me["id"], 500.0)
        self.set_usd(friend["id"], 500.0)
        start = round_row["start_price_krw"]
        auction.place_bid(me, round_row["id"], start, self.db_path)
        self.assertAlmostEqual(self.account(me["id"])["cash_usd"], 500.0 - start, places=2)
        self.assertEqual(self.account(me["id"])["cash_krw"], SEED)      # 원화는 그대로
        auction.place_bid(friend, round_row["id"], start + 1, self.db_path)
        self.assertAlmostEqual(self.account(me["id"])["cash_usd"], 500.0, places=2)  # 즉시 반환
        self.assertAlmostEqual(self.account(friend["id"])["cash_usd"], 499.0 - start, places=2)

    def test_us_bid_without_dollars_is_refused_with_hint(self):
        me = self.user("현우")
        round_row = self.open_us(rng=random.Random(8))
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.place_bid(me, round_row["id"], round_row["start_price_krw"], self.db_path)
        self.assertEqual(ctx.exception.code, "insufficient_cash")
        self.assertEqual(ctx.exception.extra["currency"], "USD")
        self.assertIn("환전", ctx.exception.message)

    def test_us_bid_step_is_one_dollar(self):
        me = self.user("현우")
        round_row = self.open_us(rng=random.Random(9))
        start = round_row["start_price_krw"]
        self.set_usd(me["id"], 500.0)
        auction.place_bid(me, round_row["id"], start, self.db_path)
        self.assertEqual(auction.bid_price_floor(
            auction_store.get_round(round_row["id"], self.db_path)), start + 1)

    def test_us_bid_rejects_fractional_dollars(self):
        me = self.user("현우")
        round_row = self.open_us(rng=random.Random(10))
        self.set_usd(me["id"], 500.0)
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.place_bid(me, round_row["id"], round_row["start_price_krw"] + 0.5,
                              self.db_path)
        self.assertEqual(ctx.exception.code, "bid_invalid")

    def test_kr_bid_does_not_touch_usd_wallet(self):
        me = self.user("현우")
        round_row = self.open_kr(rng=random.Random(12))
        self.set_usd(me["id"], 100.0)
        auction.place_bid(me, round_row["id"], round_row["start_price_krw"], self.db_path)
        self.assertEqual(self.account(me["id"])["cash_usd"], 100.0)
        self.assertLess(self.account(me["id"])["cash_krw"], SEED)


# ---------------------------------------------------------------------------
# 3. 원화 ↔ 달러 환전
# ---------------------------------------------------------------------------


class ExchangeTests(AuctionCase):
    def test_krw_to_usd_applies_spread_and_records_history(self):
        me = self.user("현우")
        result = auction.exchange(me["id"], "KRW_TO_USD", 130_000, self.db_path)
        fee = round(130_000 * 0.0005, 2)                  # 65원
        expected = int((130_000 - fee) / RATE * 100) / 100
        self.assertAlmostEqual(result["amount_to"], expected, places=2)
        self.assertAlmostEqual(result["fee"], fee, places=2)
        self.assertEqual(result["rate"], RATE)
        self.assertAlmostEqual(result["cash_krw"], SEED - 130_000, places=2)
        self.assertAlmostEqual(result["cash_usd"], expected, places=2)
        history = auction_store.list_exchanges(me["id"], 5, self.db_path)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["direction"], "KRW_TO_USD")
        self.assertGreater(history[0]["amount_to"], 0)

    def test_usd_to_krw_moves_dollars_back(self):
        me = self.user("현우")
        auction.exchange(me["id"], "KRW_TO_USD", 500_000, self.db_path)
        usd = self.account(me["id"])["cash_usd"]
        result = auction.exchange(me["id"], "USD_TO_KRW", usd, self.db_path)
        self.assertGreater(result["amount_to"], 0)
        self.assertEqual(result["cash_usd"], 0.0)
        self.assertGreater(result["cash_krw"], 0)
        # 왕복하면 스프레드(0.05% × 2)만큼 줄어든다 — 원금보다 많아지지 않는다.
        self.assertLess(result["cash_krw"], SEED)

    def test_exchange_rejects_bad_amount_and_balance(self):
        me = self.user("현우")
        for direction, amount in (("KRW_TO_USD", 0), ("KRW_TO_USD", 500),
                                  ("USD_TO_KRW", 0.5), ("SOMETHING", 10_000)):
            with self.assertRaises(auction.AuctionError) as ctx:
                auction.exchange(me["id"], direction, amount, self.db_path)
            self.assertEqual(ctx.exception.code, "exchange_invalid")
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.exchange(me["id"], "USD_TO_KRW", 10, self.db_path)
        self.assertEqual(ctx.exception.code, "insufficient_balance")
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.exchange(me["id"], "KRW_TO_USD", SEED + 10_000, self.db_path)
        self.assertEqual(ctx.exception.code, "insufficient_balance")

    def test_exchange_does_not_touch_paper_accounts(self):
        me = self.user("현우")
        before = paper_store.accounts_for_user(self.db_path, me["id"])
        auction.exchange(me["id"], "KRW_TO_USD", 200_000, self.db_path)
        after = paper_store.accounts_for_user(self.db_path, me["id"])
        self.assertEqual(before["KR"]["cash_krw"], after["KR"]["cash_krw"])


# ---------------------------------------------------------------------------
# 4. 미장 낙찰·매도·평가
# ---------------------------------------------------------------------------


class UsPositionTests(AuctionCase):
    def _win_us(self, price=250.0, bid=None):
        me = self.user("현우")
        round_row = self.open_us(rng=random.Random(21))
        self.set_usd(me["id"], 800.0)
        amount = bid or round_row["start_price_krw"]
        auction.place_bid(me, round_row["id"], amount, self.db_path)
        with patch.object(auction.fcm, "notify_auction_win", lambda payload, **kwargs: {"sent": 1}):
            result = auction.close_round(round_row["id"], "auto", self.db_path, now=kst(hour=18))
        return me, round_row, result

    def test_us_win_creates_usd_position(self):
        me, round_row, result = self._win_us()
        self.assertEqual(result["winner"]["currency"], "USD")
        positions = auction_store.list_positions(me["id"], self.db_path)
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["market"], "US")
        self.assertEqual(positions[0]["currency"], "USD")
        self.assertAlmostEqual(positions[0]["cost_krw"], result["winner"]["amount_krw"], places=2)
        trades = auction_store.list_trades(me["id"], 5, self.db_path)
        self.assertEqual(trades[0]["currency"], "USD")

    def test_us_sell_credits_usd_with_commission_only(self):
        me, round_row, _ = self._win_us()
        shares = round_row["shares"]
        with patch.object(auction, "real_price", lambda ticker: (300.0, "test")):
            result = auction.sell(me["id"], round_row["ticker"], None, self.db_path)
        gross = 300.0 * shares
        fee = round(gross * 0.001, 2)
        self.assertEqual(result["currency"], "USD")
        self.assertAlmostEqual(result["proceeds"], round(gross - fee, 2), places=2)
        self.assertEqual(result["tax"], 0.0)
        self.assertAlmostEqual(result["cash_usd"],
                               round(800.0 - round_row["start_price_krw"] + gross - fee, 2),
                               places=2)
        self.assertEqual(auction_store.list_positions(me["id"], self.db_path), [])

    def test_us_position_value_is_converted_with_fx(self):
        me, round_row, _ = self._win_us()
        body = auction.state(me, self.db_path, now=kst(hour=12))
        position = body["positions"][0]
        price = PRICES[round_row["ticker"]]
        self.assertEqual(position["currency"], "USD")
        self.assertAlmostEqual(position["price"], price, places=2)
        self.assertAlmostEqual(position["market_value"] * RATE,
                               position["market_value_krw"], places=2)
        self.assertAlmostEqual(position["pnl_krw"],
                               (price * round_row["shares"] - position["cost"]) * RATE, places=2)

    def test_ranking_counts_usd_cash_and_us_positions(self):
        me = self.user("현우")
        friend = self.user("민수")
        round_row = self.open_us(rng=random.Random(22))
        self.set_usd(friend["id"], 100.0)
        auction.place_bid(friend, round_row["id"], round_row["start_price_krw"], self.db_path)
        auction.close_round(round_row["id"], "admin", self.db_path, now=kst(hour=12))
        auction_store.get_account(me["id"], self.db_path)   # 내 계좌도 랭킹에 들어간다
        auction.clear_caches()
        rows = {row["nickname"]: row for row in auction.leaderboard(self.db_path, force=True)}
        friend_row = rows["민수"]
        self.assertAlmostEqual(friend_row["cash_usd"],
                               round(100.0 - round_row["start_price_krw"], 2), places=2)
        self.assertAlmostEqual(friend_row["cash_usd_krw"], friend_row["cash_usd"] * RATE, places=2)
        expected_total = (friend_row["cash_krw"] + friend_row["cash_usd_krw"]
                          + friend_row["stock_value_krw"])
        self.assertAlmostEqual(friend_row["total_value_krw"], round(expected_total, 2), places=2)
        self.assertEqual(rows["현우"]["total_value_krw"], SEED)


# ---------------------------------------------------------------------------
# 5. 상태·푸시·마이그레이션
# ---------------------------------------------------------------------------


class StateAndPushTests(AuctionCase):
    def test_state_lists_three_rounds_with_currency_and_fx(self):
        me = self.user("현우")
        auction.open_daily(now=kst(hour=9, minute=5), db_path=self.db_path,
                           rng=random.Random(31))
        body = auction.state(me, self.db_path, now=kst(hour=10))
        self.assertEqual(len(body["rounds"]), 3)
        self.assertEqual(body["fx"]["rate"], RATE)
        self.assertEqual(body["account"]["cash_usd"], 0.0)
        self.assertIsNotNone(body["round"])            # 옛 화면 호환 대표 라운드
        for row in body["rounds"]:
            self.assertIn(row["currency"], ("KRW", "USD"))
            self.assertIn(row["market"], ("KR", "US"))
            self.assertIn(row["flag"], ("🇰🇷", "🇺🇸"))
            self.assertIsNotNone(row["start_price"])
            self.assertNotIn("price", row)             # 경매 중에는 실제가를 숨긴다
        self.assertEqual(body["schedule"]["daily_slots"], 3)
        self.assertEqual(body["schedule"]["min_bid_step_usd"], 1.0)
        self.assertEqual(body["schedule"]["fx_spread_pct"], 0.05)

    def test_push_message_uses_dollar_sign_for_us(self):
        message = auction.fcm.build_auction_win_message(
            {"name": "Apple", "ticker": "AAPL", "shares": 2, "winning_bid_krw": 120,
             "round_id": 7, "currency": "USD", "market": "US"})
        self.assertEqual(message["title"], "🔨 경매 낙찰!")
        self.assertEqual(message["body"], "Apple 2주 — $120")
        self.assertEqual(message["data"]["currency"], "USD")
        self.assertEqual(message["data"]["market"], "US")
        kr = auction.fcm.build_auction_win_message(
            {"name": "삼성전자", "ticker": "005930.KS", "shares": 3,
             "winning_bid_krw": 120_000, "round_id": 9, "currency": "KRW"})
        self.assertEqual(kr["body"], "삼성전자 3주 — ₩120,000원")

    def test_legacy_v220_database_is_migrated(self):
        """v2.20 DB(단일 라운드, market/currency/cash_usd 없음)를 그대로 열 수 있다."""
        legacy = os.path.join(self._tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.executescript("""
        CREATE TABLE auction_accounts (
            user_id INTEGER PRIMARY KEY, initial_cash_krw REAL NOT NULL,
            cash_krw REAL NOT NULL, created_at TEXT, updated_at TEXT);
        CREATE TABLE auction_rounds (
            id INTEGER PRIMARY KEY AUTOINCREMENT, trade_date TEXT NOT NULL,
            ticker TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
            shares INTEGER NOT NULL DEFAULT 1, start_price_krw REAL NOT NULL,
            top_price_krw REAL, top_user_id INTEGER, top_nickname TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open', result TEXT NOT NULL DEFAULT '',
            opened_at TEXT, ends_at TEXT, closed_at TEXT, winner_user_id INTEGER,
            winning_bid_krw REAL, close_reason TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL DEFAULT 'schedule', created_at TEXT);
        CREATE TABLE auction_bids (
            id INTEGER PRIMARY KEY AUTOINCREMENT, round_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, nickname TEXT NOT NULL DEFAULT '',
            amount_krw REAL NOT NULL, status TEXT NOT NULL DEFAULT 'leading', created_at TEXT);
        CREATE TABLE auction_positions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
            ticker TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', shares INTEGER NOT NULL,
            avg_price_krw REAL NOT NULL, cost_krw REAL NOT NULL, opened_at TEXT,
            updated_at TEXT, UNIQUE(user_id, ticker));
        CREATE TABLE auction_trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, round_id INTEGER,
            ticker TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', side TEXT NOT NULL,
            shares INTEGER NOT NULL, price_krw REAL NOT NULL, amount_krw REAL NOT NULL,
            fee_krw REAL NOT NULL DEFAULT 0, tax_krw REAL NOT NULL DEFAULT 0,
            realized_pnl_krw REAL, note TEXT NOT NULL DEFAULT '', created_at TEXT);
        CREATE TABLE auction_settings (
            key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
        INSERT INTO auction_rounds (trade_date, ticker, name, shares, start_price_krw,
            status, result, opened_at, ends_at, created_by)
        VALUES ('2026-12-02', '259960.KS', '크래프톤', 1, 94000, 'open', '',
                '2026-12-02T09:00:00+09:00', '2026-12-02T18:00:00+09:00', 'schedule');
        """)
        conn.commit()
        conn.close()

        auction_store._READY.clear()
        try:
            round_row = auction_store.get_round(1, legacy)
            self.assertEqual(round_row["market"], "KR")
            self.assertEqual(round_row["currency"], "KRW")
            self.assertIsNone(round_row["slot_index"])
            account = auction_store.get_account(1, legacy)
            self.assertEqual(account["cash_usd"], 0.0)
            # 이미 1개 열려 있는 날 — 부족한 2개만 더 열어 3개를 채운다.
            opened = auction.open_daily(now=kst(hour=10), db_path=legacy, rng=random.Random(41))
            self.assertEqual(len(opened), 2)
            rounds = auction_store.rounds_on("2026-12-02", legacy)
            self.assertEqual(len(rounds), 3)
            self.assertNotIn("259960.KS", {row["ticker"] for row in opened})
            # 기존 라운드에도 그대로 입찰할 수 있다.
            user = {"id": 1, "nickname": "현우", "is_admin": True}
            auction.place_bid(user, 1, 94_000, legacy, now=kst(hour=11))
            self.assertEqual(auction_store.get_round(1, legacy)["top_price_krw"], 94_000.0)
        finally:
            auction_store._READY.clear()


# ---------------------------------------------------------------------------
# 6. 관리자 전체 초기화
# ---------------------------------------------------------------------------


class AdminResetTests(AuctionCase):
    def test_reset_restores_seeds_and_clears_auction_only(self):
        me = self.user("현우")
        friend = self.user("민수")
        round_row = self.open_us(rng=random.Random(61))
        self.set_usd(me["id"], 800.0)
        auction.place_bid(me, round_row["id"], round_row["start_price_krw"], self.db_path)
        auction.close_round(round_row["id"], "admin", self.db_path, now=kst(hour=12))
        auction.exchange(friend["id"], "KRW_TO_USD", 200_000, self.db_path)
        self.assertTrue(auction_store.list_positions(me["id"], self.db_path))

        paper_before = paper_store.accounts_for_user(self.db_path, me["id"])
        paper_cash_before = paper_before["KR"]["cash_krw"]
        settings_before = auction_store.settings(self.db_path)

        result = auction.reset_game(self.db_path)
        self.assertTrue(result["ok"])
        self.assertGreaterEqual(result["accounts"], 2)

        for uid in (me["id"], friend["id"]):
            account = self.account(uid)
            self.assertEqual(account["cash_krw"], SEED)
            self.assertEqual(account["cash_usd"], 0.0)
        self.assertEqual(auction_store.all_positions(self.db_path), [])
        self.assertEqual(auction_store.list_trades(me["id"], 10, self.db_path), [])
        self.assertEqual(auction_store.list_exchanges(friend["id"], 10, self.db_path), [])
        self.assertEqual(auction_store.rounds_on("2026-12-02", self.db_path), [])
        # 오픈·마감 시각 설정은 유지된다.
        self.assertEqual(auction_store.settings(self.db_path), settings_before)
        # 모의투자 계좌·성적표는 그대로다.
        paper_after = paper_store.accounts_for_user(self.db_path, me["id"])
        self.assertEqual(paper_after["KR"]["cash_krw"], paper_cash_before)

    def test_reset_keeps_accounts_and_settings(self):
        me = self.user("현우")
        auction.save_schedule("10:00", "19:00", self.db_path)
        auction.reset_game(self.db_path)
        account = self.account(me["id"])
        self.assertEqual(account["initial_cash_krw"], SEED)
        self.assertEqual(auction_store.settings(self.db_path),
                         {"open_time": "10:00", "close_time": "19:00"})


# ---------------------------------------------------------------------------
# 7. HTTP API
# ---------------------------------------------------------------------------


@unittest.skipIf(TestClient is None, "httpx/fastapi TestClient 미설치")
class ApiTests(AuctionCase):
    def setUp(self):
        super().setUp()
        import api  # noqa: WPS433
        self.client = TestClient(api.app)
        self.admin = self.user(admin=True)      # 기본 관리자(id 1)를 먼저 만든다
        self.me = self.user("민수")
        self.token, _ = paper_auth.sign_token(self.me, self.db_path)
        self.admin_token, _ = paper_auth.sign_token(self.admin, self.db_path)

    def headers(self, token):
        return {"X-Paper-User-Token": token}

    def test_exchange_endpoint(self):
        response = self.client.post("/api/auction/exchange", headers=self.headers(self.token),
                                    json={"direction": "KRW_TO_USD", "amount": 200_000})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertGreater(body["cash_usd"], 0)
        self.assertLess(body["cash_krw"], SEED)
        state = self.client.get("/api/auction/state", headers=self.headers(self.token)).json()
        self.assertGreater(state["account"]["cash_usd"], 0)
        self.assertEqual(len(state["exchanges"]), 1)

    def test_bid_endpoint_accepts_generic_amount_for_us_round(self):
        round_row = self.open_us(rng=random.Random(51))
        self.set_usd(self.me["id"], 500.0)
        response = self.client.post("/api/auction/bid", headers=self.headers(self.token),
                                    json={"round_id": round_row["id"],
                                          "amount": round_row["start_price_krw"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["currency"], "USD")
        self.assertGreater(response.json()["cash_usd"], 0)
        state = self.client.get("/api/auction/state", headers=self.headers(self.token)).json()
        self.assertEqual(len(state["rounds"]), 1)
        self.assertEqual(state["rounds"][0]["my_bid"], round_row["start_price_krw"])

    def test_admin_opens_three_and_closes_all(self):
        opened = self.client.post("/api/auction/admin/open", headers=self.headers(self.admin_token))
        self.assertEqual(opened.status_code, 200, opened.text)
        self.assertEqual(len(opened.json()["rounds"]), 3)
        state = self.client.get("/api/auction/state", headers=self.headers(self.admin_token)).json()
        self.assertEqual(len(state["rounds"]), 3)
        self.assertEqual(state["admin"]["open_rounds"], 3)
        closed = self.client.post("/api/auction/admin/close",
                                  headers=self.headers(self.admin_token),
                                  json={"all": True})
        self.assertEqual(closed.status_code, 200, closed.text)
        body = closed.json()
        self.assertTrue(body["closed"])
        self.assertEqual(len(body["results"]), 3)
        state = self.client.get("/api/auction/state", headers=self.headers(self.admin_token)).json()
        self.assertTrue(all(row["status"] == "closed" for row in state["rounds"]))

    def test_admin_close_single_round(self):
        round_row = self.open_kr(rng=random.Random(52))
        closed = self.client.post("/api/auction/admin/close",
                                  headers=self.headers(self.admin_token),
                                  json={"round_id": round_row["id"]})
        self.assertEqual(closed.status_code, 200, closed.text)
        self.assertEqual(auction_store.get_round(round_row["id"], self.db_path)["status"], "closed")

    def test_exchange_requires_login(self):
        response = self.client.post("/api/auction/exchange",
                                    json={"direction": "KRW_TO_USD", "amount": 10_000})
        self.assertEqual(response.status_code, 401)

    def test_admin_reset_endpoint_resets_only_auction(self):
        round_row = self.open_kr(rng=random.Random(71))
        auction.place_bid(self.me, round_row["id"], round_row["start_price_krw"], self.db_path)
        paper_before = paper_store.accounts_for_user(self.db_path, self.me["id"])["KR"]["cash_krw"]
        response = self.client.post("/api/auction/admin/reset",
                                    headers=self.headers(self.admin_token))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["settings"]["open_time"], "09:00")
        state = self.client.get("/api/auction/state", headers=self.headers(self.token)).json()
        self.assertEqual(state["rounds"], [])
        self.assertEqual(state["account"]["cash_krw"], SEED)
        self.assertEqual(state["account"]["cash_usd"], 0.0)
        self.assertEqual(state["positions"], [])
        paper_after = paper_store.accounts_for_user(self.db_path, self.me["id"])["KR"]["cash_krw"]
        self.assertEqual(paper_before, paper_after)

    def test_admin_reset_rejects_non_admin_and_anonymous(self):
        denied = self.client.post("/api/auction/admin/reset", headers=self.headers(self.token))
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.json()["detail"]["code"], "admin_only")
        anonymous = self.client.post("/api/auction/admin/reset")
        self.assertEqual(anonymous.status_code, 401)


if __name__ == "__main__":
    unittest.main()
