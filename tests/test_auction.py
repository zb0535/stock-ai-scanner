"""🔨 경매 게임(v2.20) — 모의투자와 분리된 경매 계좌·공개 입찰·예치금 반환·낙찰·실제가 매도·관리자 테스트.

다루는 것
1. 경매 계좌는 모의투자 계좌와 **완전히 별개**(현금·보유·체결이 섞이지 않는다), 시드 100만 원.
2. 라운드: 코스피 200에서 1종목, 수량은 실제 주가 기준 묶음, 시작가는 실제 가격과 무관한 범위.
3. 입찰: 첫 입찰은 시작가 이상, 이후는 +1,000원 이상, 가용 현금(내 예치금 포함) 한도.
4. 예치·반환: 새 최고가가 들어오면 직전 최고가 입찰자의 예치금이 즉시 돌아온다.
5. 동시 입찰 경합: 여러 스레드가 동시에 입찰해도 현금이 두 번 차감되지 않는다.
6. 마감: 최고가 입찰자 낙찰(보유 입고·평단가), 입찰자 0명이면 유찰, 낙찰자에게 FCM 푸시.
7. 매도: 실제 국장 현재가로 매도(수수료 0.015% + 거래세 0.18%), 실현손익·현금 반영.
8. 관리자: 시간 설정 영속화·즉시 오픈·즉시 마감, 비관리자 403, 미인증 401.
9. 스케줄러: 마감 시각이 지난 라운드를 정산하고, 그날 경매가 없으면 연다(재시작 복구 포함).
10. 랭킹: 총자산(현금 + 실제 평가액) 순.

실행: python -m pytest tests/test_auction.py -q
"""

import math
import os
import random
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# 환경변수는 테스트마다 patch.dict로만 바꾼다 — 모듈 임포트 때 setdefault로 남기면
# 뒤에 도는 다른 테스트 파일(예열·자동 실행)의 스위치까지 꺼 버린다.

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
UNIVERSE = [
    {"symbol": "005930.KS", "name": "삼성전자", "market": "KR"},
    {"symbol": "000660.KS", "name": "SK하이닉스", "market": "KR"},
    {"symbol": "035420.KS", "name": "NAVER", "market": "KR"},
    {"symbol": "005380.KS", "name": "현대차", "market": "KR"},
    {"symbol": "035720.KS", "name": "카카오", "market": "KR"},
]


def kst(year=2026, month=12, day=2, hour=10, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=KST)


# 테스트는 시계를 고정한다 — `now`를 넘기지 않는 호출(입찰·매도·조회)도
# 고정 기준 시각을 쓰게 해야 날짜가 지나도 결과가 같다.
_REAL_KST_NOW = auction.kst_now


class AuctionCase(unittest.TestCase):
    """공통 준비 — 임시 SQLite DB, 고정 종목 목록·고정 실제가."""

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
        paper_auth.reset_attempts()
        # now를 안 넘기는 호출은 고정 시각(기본 kst())으로 — 날짜가 지나도 같은 결과.
        self.clock_patch = patch.object(
            auction, "kst_now",
            lambda now=None: _REAL_KST_NOW(now) if now is not None else kst())
        self.clock_patch.start()
        self.addCleanup(self.clock_patch.stop)
        # 종목 목록·실제가는 네트워크 없이 고정한다.
        self.universe_patch = patch.object(auction, "_universe", lambda: list(UNIVERSE))
        self.universe_patch.start()
        self.addCleanup(self.universe_patch.stop)
        self.price_patch = patch.object(auction, "real_price",
                                        lambda ticker: (75_000.0, "naver_realtime"))
        self.price_patch.start()
        self.addCleanup(self.price_patch.stop)

    def tearDown(self):
        auction.clear_caches()
        auction.stop_scheduler()
        auction._LEADER_CACHE.clear()

    # --- 도우미 -------------------------------------------------------------

    def user(self, nickname="현우", pin="1234", admin=False):
        try:
            user = paper_auth.get_user_by_nickname(nickname, self.db_path)
        except Exception:
            user = None
        if not user:
            user = paper_auth.ensure_admin(self.db_path) if admin else \
                paper_auth.create_user(nickname, pin, self.db_path)
        return {"id": user["id"], "nickname": user["nickname"], "is_admin": bool(user["is_admin"])}

    def open_round(self, now=None, rng=None):
        return auction.open_round(db_path=self.db_path, now=now or kst(), rng=rng)

    def cash(self, user_id):
        return auction_store.get_account(user_id, self.db_path)["cash_krw"]


# ---------------------------------------------------------------------------
# 1. 경매 계좌는 모의투자와 별개
# ---------------------------------------------------------------------------


class AccountIsolationTests(AuctionCase):
    def test_seed_is_one_million_and_paper_account_untouched(self):
        user = self.user(admin=True)
        paper_accounts = paper_store.accounts_for_user(self.db_path, user["id"])
        paper_cash = paper_accounts["KR"]["cash_krw"]
        account = auction_store.get_account(user["id"], self.db_path)
        self.assertEqual(account["initial_cash_krw"], SEED)
        self.assertEqual(account["cash_krw"], SEED)

        round_row = self.open_round()
        auction.place_bid(user, round_row["id"], round_row["start_price_krw"], self.db_path)
        self.assertLess(self.cash(user["id"]), SEED)
        # 모의투자 계좌(미국·한국)는 그대로다.
        again = paper_store.accounts_for_user(self.db_path, user["id"])
        self.assertEqual(again["KR"]["cash_krw"], paper_cash)
        self.assertEqual(paper_store.list_positions(self.db_path, again["KR"]["id"]), [])
        self.assertEqual(paper_store.recent_trades(10, self.db_path, again["KR"]["id"]), [])

    def test_auction_win_does_not_move_paper_leaderboard(self):
        """낙찰로 경매 보유가 생겨도 모의투자 랭킹(지인 수익률)은 그대로다."""
        import paper_trading

        me = self.user("현우")
        paper_trading.clear_caches()
        before = paper_trading.leaderboard(
            self.db_path, price_fn=lambda tickers: ({}, {}),
            fx_fn=lambda force=False: {"rate": 1350.0, "source": "test"})
        my_before = next(row for row in before["rows"] if row["user_id"] == me["id"])
        round_row = self.open_round()
        auction.place_bid(me, round_row["id"], round_row["start_price_krw"], self.db_path)
        auction.close_round(round_row["id"], "admin", self.db_path, now=kst(hour=12))
        self.assertEqual(len(auction_store.list_positions(me["id"], self.db_path)), 1)

        paper_trading.clear_caches()
        after = paper_trading.leaderboard(
            self.db_path, price_fn=lambda tickers: ({}, {}),
            fx_fn=lambda force=False: {"rate": 1350.0, "source": "test"})
        my_after = next(row for row in after["rows"] if row["user_id"] == me["id"])
        self.assertEqual(my_after["total_value_krw"], my_before["total_value_krw"])
        self.assertEqual(my_after["positions_count"], 0)
        self.assertEqual(my_after["kr"]["positions_count"], 0)
        self.assertEqual(paper_store.list_positions(self.db_path, my_after["kr"]["account_id"]), [])
        # 경매 랭킹과 모의투자 랭킹은 서로 다른 계산이다(경매는 낙찰 주식을, 모의투자는 아무것도 안 본다).
        auction_rows = auction.leaderboard(self.db_path, force=True)
        self.assertEqual(len(auction_rows), 1)
        self.assertGreater(auction_rows[0]["held_count"], 0)

    def test_auction_tables_are_separate_rows(self):
        user = self.user()
        auction_store.get_account(user["id"], self.db_path)
        with auction_store._connection(self.db_path) as (conn, backend):
            names = {str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        self.assertTrue({"auction_accounts", "auction_rounds", "auction_bids",
                         "auction_positions", "auction_trades",
                         "auction_settings"}.issubset(names))


# ---------------------------------------------------------------------------
# 2. 라운드 열기(종목·수량·시작가)
# ---------------------------------------------------------------------------


class OpenRoundTests(AuctionCase):
    def test_round_uses_kospi200_stock_and_start_price_below_value(self):
        user = self.user()
        with patch.object(auction, "prices_for",
                          lambda tickers, db_path=None: {
                              str(t).upper(): {"price": 75_000.0, "source": "test"}
                              for t in tickers}):
            round_row = self.open_round(rng=random.Random(7))
        self.assertIn(round_row["ticker"], {row["symbol"] for row in UNIVERSE})
        self.assertIn(round_row["name"], {row["name"] for row in UNIVERSE})
        self.assertGreaterEqual(round_row["shares"], 1)
        total = 75_000.0 * round_row["shares"]          # 고정 실제가 7.5만 원
        self.assertEqual(round_row["start_price_krw"] % 1_000, 0)
        self.assertLess(round_row["start_price_krw"], total)
        self.assertGreaterEqual(round_row["start_price_krw"], total * 0.50 - 1_000)
        self.assertLessEqual(round_row["start_price_krw"], total * 0.80)
        self.assertEqual(round_row["status"], "open")
        self.assertEqual(round_row["ends_at"], kst(hour=18).isoformat(timespec="seconds"))
        self.assertIsNotNone(user)

    def test_start_price_follows_real_value(self):
        """실제가가 다르면 시작가 구간도 따라 움직인다 — 예전처럼 고정 범위가 아니다."""
        cheap = auction._lot_numbers({"symbol": "005930.KS", "market": "KR"},
                                     1_000.0, random.Random(2))
        dear = auction._lot_numbers({"symbol": "005930.KS", "market": "KR"},
                                    500_000.0, random.Random(2))
        self.assertLess(cheap["start_price"], dear["start_price"])

    def test_start_price_is_50_to_80_percent_of_real_value(self):
        """국장·미장 모두 시작가 < 실제 가치(주가×수량), 50~80% 구간."""
        kr_prices = (300.0, 1_000.0, 3_500.0, 12_000.0, 75_000.0, 400_000.0, 1_234_567.0)
        for price in kr_prices:
            for seed in range(8):
                lot = auction._lot_numbers({"symbol": "005930.KS", "market": "KR"},
                                           price, random.Random(seed))
                total = price * lot["shares"]
                self.assertEqual(lot["start_price"] % 1_000, 0)
                self.assertLess(lot["start_price"], total)
                self.assertGreaterEqual(lot["start_price"], total * 0.50 - 1_000)
                self.assertLessEqual(lot["start_price"], total * 0.80)

        us_prices = (1.0, 5.5, 48.5, 62.0, 230.0, 299.0)
        for price in us_prices:
            for seed in range(8):
                lot = auction._lot_numbers({"symbol": "MKC", "market": "US"},
                                           price, random.Random(seed))
                total = price * lot["shares"]
                self.assertEqual(lot["start_price"] % 1, 0)
                self.assertLess(lot["start_price"], total)
                self.assertGreaterEqual(lot["start_price"], total * 0.50 - 1)
                self.assertLessEqual(lot["start_price"], total * 0.80)

    def test_start_price_falls_back_to_random_range_without_price(self):
        """시세를 못 받았을 때만 예전 범위(국장 4만~25만 원·미장 $30~$200)를 쓴다."""
        for price in (None, 0.0, -5.0):
            lot = auction._lot_numbers({"symbol": "005930.KS", "market": "KR"},
                                       price, random.Random(1))
            self.assertGreaterEqual(lot["start_price"], auction.START_PRICE_MIN_KRW)
            self.assertLessEqual(lot["start_price"], auction.START_PRICE_MAX_KRW)
            us_lot = auction._lot_numbers({"symbol": "MKC", "market": "US"},
                                          price, random.Random(1))
            self.assertGreaterEqual(us_lot["start_price"], auction.START_PRICE_MIN_USD)
            self.assertLessEqual(us_lot["start_price"], auction.START_PRICE_MAX_USD)

    def test_bundle_shares_follow_real_price(self):
        self.assertEqual(auction.bundle_shares(75_000.0), 2)       # 15만 원 / 7.5만 원
        self.assertEqual(auction.bundle_shares(5_000.0), 30)       # 15만 원 / 5천 원
        self.assertEqual(auction.bundle_shares(2_000_000.0), 1)    # 1주만
        self.assertLessEqual(auction.bundle_shares(1.0), auction.BUNDLE_MAX_SHARES)

    def test_three_rounds_per_day_and_fourth_is_refused(self):
        """v2.21 — 하루 3개까지 연다. 네 번째는 `round_limit`."""
        for _ in range(3):
            self.open_round()
        with self.assertRaises(auction.AuctionError) as ctx:
            self.open_round()
        self.assertEqual(ctx.exception.code, "round_limit")


# ---------------------------------------------------------------------------
# 3. 입찰 규칙·예치·반환
# ---------------------------------------------------------------------------


class BidTests(AuctionCase):
    def setUp(self):
        super().setUp()
        self.me = self.user("현우")
        self.friend = self.user("민수")
        self.round = self.open_round(rng=random.Random(3))

    def test_first_bid_must_meet_start_price(self):
        start = self.round["start_price_krw"]
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.place_bid(self.me, self.round["id"], start - 1_000, self.db_path)
        self.assertEqual(ctx.exception.code, "bid_too_low")
        result = auction.place_bid(self.me, self.round["id"], start, self.db_path)
        self.assertEqual(result["round"]["top_price_krw"], start)
        self.assertEqual(result["round"]["top_nickname"], "현우")
        self.assertEqual(self.cash(self.me["id"]), SEED - start)
        self.assertEqual(result["cash_krw"], SEED - start)

    def test_next_bid_needs_thousand_won_step(self):
        start = self.round["start_price_krw"]
        auction.place_bid(self.me, self.round["id"], start, self.db_path)
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.place_bid(self.friend, self.round["id"], start, self.db_path)
        self.assertEqual(ctx.exception.code, "bid_too_low")
        with self.assertRaises(auction.AuctionError):
            auction.place_bid(self.friend, self.round["id"], start + 500, self.db_path)
        auction.place_bid(self.friend, self.round["id"], start + 1_000, self.db_path)
        self.assertEqual(self.cash(self.friend["id"]), SEED - start - 1_000)

    def test_outbid_refunds_previous_deposit(self):
        start = self.round["start_price_krw"]
        auction.place_bid(self.me, self.round["id"], start, self.db_path)
        self.assertEqual(self.cash(self.me["id"]), SEED - start)
        auction.place_bid(self.friend, self.round["id"], start + 5_000, self.db_path)
        self.assertEqual(self.cash(self.me["id"]), SEED)          # 즉시 반환
        self.assertEqual(self.cash(self.friend["id"]), SEED - start - 5_000)
        bids = auction_store.list_bids(self.round["id"], 5, self.db_path)
        statuses = {row["nickname"]: row["status"] for row in bids}
        self.assertEqual(statuses["민수"], "leading")
        self.assertEqual(statuses["현우"], "outbid")

    def test_own_rebid_counts_existing_deposit(self):
        start = self.round["start_price_krw"]
        auction.place_bid(self.me, self.round["id"], start, self.db_path)
        # 같은 사람이 올릴 때: 가용 = 남은 현금 + 내 예치금 = 100만 원.
        auction.place_bid(self.me, self.round["id"], SEED, self.db_path)
        self.assertEqual(self.cash(self.me["id"]), 0.0)
        bids = auction_store.list_bids(self.round["id"], 5, self.db_path)
        leading = [row for row in bids if row["status"] == "leading"]
        self.assertEqual(len(leading), 1)
        self.assertEqual(leading[0]["amount_krw"], SEED)

    def test_bid_cannot_exceed_available_cash(self):
        auction.place_bid(self.me, self.round["id"], self.round["start_price_krw"],
                          self.db_path)
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.place_bid(self.friend, self.round["id"], 1_000_001, self.db_path)
        self.assertEqual(ctx.exception.code, "insufficient_cash")
        self.assertEqual(ctx.exception.extra["available_krw"], SEED)

    def test_amount_must_be_whole_won(self):
        for bad in ("abc", None, 0, -1_000, 1_500.5, float("nan")):
            with self.assertRaises(auction.AuctionError) as ctx:
                auction.place_bid(self.me, self.round["id"], bad, self.db_path)
            self.assertEqual(ctx.exception.code, "bid_invalid")

    def test_bid_after_deadline_is_rejected(self):
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.place_bid(self.me, self.round["id"], self.round["start_price_krw"],
                              self.db_path, now=kst(hour=18, minute=1))
        self.assertEqual(ctx.exception.code, "round_closed")


class ConcurrentBidTests(AuctionCase):
    def test_parallel_bids_never_double_spend(self):
        me = self.user("현우")
        friends = [self.user(f"친구{i}") for i in range(5)]
        round_row = self.open_round(rng=random.Random(11))
        start = int(round_row["start_price_krw"])
        amounts = [start + step * 1_000 for step in range(1, 26)]
        errors: list[Exception] = []

        def worker(user, amount):
            try:
                auction.place_bid(user, round_row["id"], amount, self.db_path)
            except auction.AuctionError as exc:   # 이미 밀린 금액이면 정상 실패
                errors.append(exc)
            except Exception as exc:              # 그 밖의 오류는 실패로 기록
                errors.append(exc)

        threads = []
        users = [me] + friends
        for index, amount in enumerate(amounts):
            threads.append(threading.Thread(target=worker, args=(users[index % len(users)],
                                                                  amount)))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        round_row = auction_store.get_round(round_row["id"], self.db_path)
        leading = auction_store.list_bids(round_row["id"], 100, self.db_path)
        leading = [row for row in leading if row["status"] == "leading"]
        self.assertEqual(len(leading), 1)
        winner = leading[0]
        self.assertEqual(round_row["top_price_krw"], winner["amount_krw"])
        self.assertEqual(self.cash(winner["user_id"]), SEED - winner["amount_krw"])
        # 예치되지 않은 사람은 100만 원 그대로 — 두 번 차감된 계좌가 없다.
        for user in users:
            if user["id"] == winner["user_id"]:
                continue
            self.assertEqual(self.cash(user["id"]), SEED)
        # 실패는 모두 규칙 위반(입찰가 부족)이어야 한다 — 내부 오류·음수 현금이 없어야 한다.
        self.assertTrue(all(isinstance(exc, auction.AuctionError) for exc in errors))


# ---------------------------------------------------------------------------
# 4. 마감·낙찰·유찰·푸시
# ---------------------------------------------------------------------------


class CloseTests(AuctionCase):
    def test_winner_gets_position_and_trade(self):
        me = self.user("현우")
        friend = self.user("민수")
        round_row = self.open_round(rng=random.Random(5))
        start = round_row["start_price_krw"]
        auction.place_bid(me, round_row["id"], start, self.db_path)
        auction.place_bid(friend, round_row["id"], start + 4_000, self.db_path)
        with patch.object(auction.fcm, "notify_auction_win",
                          return_value={"sent": 1}) as push:
            result = auction.close_round(round_row["id"], "auto", self.db_path, now=kst(hour=18))
        self.assertTrue(result["closed"])
        self.assertEqual(result["round"]["status"], "closed")
        self.assertEqual(result["round"]["result"], "sold")
        self.assertEqual(result["round"]["winner_user_id"], friend["id"])
        self.assertEqual(result["round"]["winning_bid_krw"], start + 4_000)
        push.assert_called_once()
        positions = auction_store.list_positions(friend["id"], self.db_path)
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["ticker"], round_row["ticker"])
        self.assertEqual(positions[0]["shares"], round_row["shares"])
        self.assertAlmostEqual(positions[0]["avg_price_krw"],
                               (start + 4_000) / round_row["shares"], places=2)
        # 낙찰 시점에 추가 차감은 없다(입찰 때 이미 예치).
        self.assertEqual(self.cash(friend["id"]), SEED - start - 4_000)
        self.assertEqual(self.cash(me["id"]), SEED)
        trades = auction_store.list_trades(friend["id"], 5, self.db_path)
        self.assertEqual(trades[0]["side"], "buy")
        self.assertEqual(trades[0]["amount_krw"], start + 4_000)

    def test_no_bids_means_unsold(self):
        user = self.user("현우")
        round_row = self.open_round()
        result = auction.close_round(round_row["id"], "auto", self.db_path, now=kst(hour=18))
        self.assertTrue(result["closed"])
        self.assertEqual(result["round"]["result"], "unsold")
        self.assertIsNone(result["winner"])
        self.assertEqual(auction_store.list_positions(user["id"], self.db_path), [])

    def test_closing_twice_is_idempotent(self):
        me = self.user("현우")
        round_row = self.open_round()
        auction.place_bid(me, round_row["id"], round_row["start_price_krw"], self.db_path)
        auction.close_round(round_row["id"], "auto", self.db_path, now=kst(hour=18))
        again = auction.close_round(round_row["id"], "auto", self.db_path, now=kst(hour=19))
        self.assertFalse(again["closed"])
        self.assertEqual(len(auction_store.list_positions(me["id"], self.db_path)), 1)

    def test_push_message_text(self):
        message = auction.fcm.build_auction_win_message(
            {"name": "삼성전자", "ticker": "005930.KS", "shares": 3,
             "winning_bid_krw": 120_000, "round_id": 9})
        self.assertEqual(message["title"], "🔨 경매 낙찰!")
        self.assertEqual(message["body"], "삼성전자 3주 — ₩120,000원")
        self.assertEqual(message["data"]["screen"], "auction")


# ---------------------------------------------------------------------------
# 5. 실제 현재가 평가·매도
# ---------------------------------------------------------------------------


class SellTests(AuctionCase):
    def _win(self, price=75_000.0, bid=100_000.0):
        me = self.user("현우")
        round_row = self.open_round(rng=random.Random(2))
        auction.place_bid(me, round_row["id"], max(bid, round_row["start_price_krw"]),
                          self.db_path)
        auction.close_round(round_row["id"], "admin", self.db_path, now=kst(hour=12))
        return me, round_row

    def test_sell_all_uses_real_price_and_fees(self):
        me, round_row = self._win()
        with patch.object(auction, "real_price", lambda ticker: (80_000.0, "naver_realtime")):
            result = auction.sell(me["id"], round_row["ticker"], None, self.db_path)
        shares = round_row["shares"]
        gross = 80_000.0 * shares
        fee = round(gross * 0.000_15, 2)
        tax = round(gross * 0.001_8, 2)
        proceeds = round(gross - fee - tax, 2)
        self.assertEqual(result["proceeds_krw"], proceeds)
        self.assertEqual(result["fee_krw"], fee)
        self.assertEqual(result["tax_krw"], tax)
        self.assertEqual(auction_store.list_positions(me["id"], self.db_path), [])
        cash_after_bid = SEED - max(100_000.0, round_row["start_price_krw"])
        self.assertAlmostEqual(result["cash_krw"], cash_after_bid + proceeds, places=2)
        trade = auction_store.list_trades(me["id"], 5, self.db_path)[0]
        self.assertEqual(trade["side"], "sell")
        self.assertIsNotNone(trade["realized_pnl_krw"])

    def test_partial_sell_keeps_rest(self):
        me, round_row = self._win()
        shares = round_row["shares"]
        if shares < 2:
            self.skipTest("1주 묶음은 부분 매도할 수 없다")
        result = auction.sell(me["id"], round_row["ticker"], 1, self.db_path)
        left = auction_store.list_positions(me["id"], self.db_path)
        self.assertEqual(left[0]["shares"], shares - 1)
        self.assertAlmostEqual(result["trade"]["shares"], 1)

    def test_cannot_sell_more_than_held(self):
        me, round_row = self._win()
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.sell(me["id"], round_row["ticker"], 9_999, self.db_path)
        self.assertEqual(ctx.exception.code, "shares_invalid")

    def test_sell_unknown_position(self):
        me = self.user("현우")
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.sell(me["id"], "005930.KS", 1, self.db_path)
        self.assertEqual(ctx.exception.code, "position_not_found")

    def test_sell_without_price_is_refused(self):
        me, round_row = self._win()
        with patch.object(auction, "real_price", lambda ticker: (None, "unavailable")):
            with self.assertRaises(auction.AuctionError) as ctx:
                auction.sell(me["id"], round_row["ticker"], None, self.db_path)
        self.assertEqual(ctx.exception.code, "price_unavailable")

    def test_state_reports_real_price_pnl_for_positions(self):
        me, round_row = self._win(bid=60_000.0)
        with patch.object(auction, "prices_for",
                          lambda tickers, db_path=None: {
                              str(t).upper(): {"price": 90_000.0, "source": "naver_realtime"}
                              for t in tickers}):
            body = auction.state(me, self.db_path, now=kst(hour=12))
        position = body["positions"][0]
        self.assertEqual(position["price_krw"], 90_000.0)
        expected = 90_000.0 * round_row["shares"] - position["cost_krw"]
        self.assertAlmostEqual(position["pnl_krw"], expected, places=2)
        self.assertGreater(body["account"]["total_value_krw"], 0)


# ---------------------------------------------------------------------------
# 6. 관리자 설정·즉시 오픈·즉시 마감
# ---------------------------------------------------------------------------


class AdminTests(AuctionCase):
    def test_settings_are_persisted(self):
        saved = auction.save_schedule("10:30", "20:00", self.db_path)
        self.assertEqual(saved["open_time"], "10:30")
        self.assertEqual(saved["close_time"], "20:00")
        self.assertEqual(auction_store.settings(self.db_path),
                         {"open_time": "10:30", "close_time": "20:00"})

    def test_bad_times_are_rejected(self):
        for bad in ("9", "09:60", "25:00", "aa:bb", ""):
            with self.assertRaises(auction.AuctionError) as ctx:
                auction.save_schedule(bad, None, self.db_path)
            self.assertEqual(ctx.exception.code, "time_invalid")
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.save_schedule("18:00", "09:00", self.db_path)
        self.assertEqual(ctx.exception.code, "time_range_invalid")

    def test_setting_close_time_updates_open_round(self):
        round_row = self.open_round(now=kst(hour=10))
        auction.save_schedule(None, "15:00", self.db_path, now=kst(hour=10))
        fresh = auction_store.get_round(round_row["id"], self.db_path)
        self.assertEqual(fresh["ends_at"], kst(hour=15).isoformat(timespec="seconds"))

    def test_admin_open_now(self):
        opened = auction.admin_open(self.db_path, now=kst(hour=20), rng=random.Random(4))
        rounds = opened["rounds"]
        self.assertEqual(len(rounds), 3)          # v2.21 — 부족분을 3개까지 채운다
        self.assertEqual(opened["round"]["id"], rounds[0]["id"])
        for round_row in rounds:
            self.assertEqual(round_row["status"], "open")
            self.assertEqual(round_row["created_by"], "admin")
            # 마감 시각이 지난 뒤 열면 기본 진행 시간(3시간)을 준다.
            self.assertGreater(auction.parse_dt(round_row["ends_at"]), kst(hour=20))

    def test_admin_open_fills_to_three_and_then_refuses(self):
        me = self.user("현우")
        first = self.open_round(now=kst(hour=10))
        opened = auction.admin_open(self.db_path, now=kst(hour=11), rng=random.Random(6))
        self.assertEqual(len(opened["rounds"]), 2)       # 1개 + 부족분 2개 = 3개
        self.assertEqual(len(auction_store.open_rounds(self.db_path)), 3)
        auction.place_bid(me, first["id"], first["start_price_krw"], self.db_path)
        with self.assertRaises(auction.AuctionError) as ctx:
            auction.admin_open(self.db_path, now=kst(hour=12))
        self.assertEqual(ctx.exception.code, "round_already_open")

    def test_admin_close_settles_immediately(self):
        me = self.user("현우")
        round_row = self.open_round(now=kst(hour=10))
        auction.place_bid(me, round_row["id"], round_row["start_price_krw"], self.db_path)
        result = auction.admin_close(self.db_path, now=kst(hour=11))
        self.assertTrue(result["closed"])
        self.assertEqual(result["round"]["status"], "closed")
        self.assertEqual(result["winner"]["user_id"], me["id"])
        self.assertEqual(result["round"]["close_reason"], "admin")


# ---------------------------------------------------------------------------
# 7. 스케줄러(자동 오픈·자동 마감·재시작 복구)
# ---------------------------------------------------------------------------


class SchedulerTests(AuctionCase):
    def test_tick_opens_today_rounds_inside_window(self):
        result = auction.tick(now=kst(hour=9, minute=30), db_path=self.db_path)
        self.assertEqual(len(result["opened"]), 3)      # v2.21 — 하루 3개 동시 오픈
        self.assertEqual({row["trade_date"] for row in result["opened"]}, {"2026-12-02"})
        self.assertEqual(len(auction_store.rounds_on("2026-12-02", self.db_path)), 3)
        again = auction.tick(now=kst(hour=10), db_path=self.db_path)
        self.assertEqual(again["opened"], [])           # 하루 3개로 끝

    def test_tick_does_nothing_before_open(self):
        result = auction.tick(now=kst(hour=8), db_path=self.db_path)
        self.assertEqual(result["opened"], [])
        self.assertIsNone(auction_store.latest_round(self.db_path))

    def test_tick_closes_expired_round_and_notifies(self):
        me = self.user("현우")
        round_row = self.open_round(now=kst(hour=10))
        auction.place_bid(me, round_row["id"], round_row["start_price_krw"], self.db_path)
        with patch.object(auction.fcm, "notify_auction_win",
                          lambda payload, **kwargs: {"sent": 1}):
            result = auction.tick(now=kst(hour=18, minute=1), db_path=self.db_path)
        self.assertEqual(len(result["closed"]), 1)
        self.assertEqual(result["closed"][0]["round"]["status"], "closed")
        self.assertIsNotNone(result["closed"][0]["winner"])
        self.assertEqual(len(auction_store.list_positions(me["id"], self.db_path)), 1)

    def test_restart_recovers_missed_close_and_then_opens_today(self):
        """서버가 꺼진 사이 마감 시각이 지난 라운드 → 먼저 정산하고 그날 경매를 연다."""
        me = self.user("현우")
        yesterday = kst(day=1, hour=10)
        old = self.open_round(now=yesterday)
        auction.place_bid(me, old["id"], old["start_price_krw"], self.db_path,
                          now=kst(day=1, hour=11))
        with patch.object(auction.fcm, "notify_auction_win",
                          lambda payload, **kwargs: {"sent": 1}):
            result = auction.tick(now=kst(day=2, hour=9, minute=5), db_path=self.db_path)
        self.assertEqual(len(result["closed"]), 1)
        self.assertEqual(result["closed"][0]["round"]["id"], old["id"])
        self.assertEqual(len(result["opened"]), 3)
        self.assertEqual({row["trade_date"] for row in result["opened"]}, {"2026-12-02"})

    def test_scheduler_can_be_started_and_stopped(self):
        with patch.dict(os.environ, {"AUCTION_AUTO": "1"}):
            self.assertTrue(auction.start_scheduler(interval=3600))
            self.assertTrue(auction.scheduler_status()["running"])
            auction.stop_scheduler()
        with patch.dict(os.environ, {"AUCTION_AUTO": "0"}):
            self.assertFalse(auction.start_scheduler())


# ---------------------------------------------------------------------------
# 8. 랭킹·상태 응답
# ---------------------------------------------------------------------------


class StateTests(AuctionCase):
    def test_leaderboard_ranks_by_total_assets(self):
        me = self.user("현우")
        friend = self.user("민수")
        with patch.object(auction, "prices_for",
                          lambda tickers, db_path=None: {
                              str(t).upper(): {"price": 75_000.0, "source": "test"}
                              for t in tickers}):
            round_row = self.open_round(rng=random.Random(8))
        auction.place_bid(friend, round_row["id"], round_row["start_price_krw"], self.db_path)
        auction.close_round(round_row["id"], "admin", self.db_path, now=kst(hour=12))
        auction_store.get_account(me["id"], self.db_path)   # 내 계좌도 랭킹에 들어간다
        with patch.object(auction, "prices_for",
                          lambda tickers, db_path=None: {
                              str(t).upper(): {"price": 200_000.0, "source": "naver_realtime"}
                              for t in tickers}):
            rows = auction.leaderboard(self.db_path, force=True)
        self.assertEqual({row["nickname"] for row in rows}, {"현우", "민수"})
        self.assertEqual(rows[0]["nickname"], "민수")       # 낙찰 주식 평가액이 크다
        self.assertEqual(rows[0]["rank"], 1)
        self.assertGreater(rows[0]["return_pct"], 0)

    def test_state_without_round_shows_schedule(self):
        me = self.user("현우")
        body = auction.state(me, self.db_path, now=kst(hour=8))
        self.assertIsNone(body["round"])
        self.assertEqual(body["schedule"]["open_time"], "09:00")
        self.assertEqual(body["schedule"]["close_time"], "18:00")
        self.assertFalse(body["schedule"]["is_open_window"])
        self.assertEqual(body["account"]["cash_krw"], SEED)
        self.assertIsNone(body["admin"])

    def test_state_round_payload_for_open_round(self):
        me = self.user("현우")
        friend = self.user("민수")
        round_row = self.open_round(now=kst(hour=10))
        auction.place_bid(me, round_row["id"], round_row["start_price_krw"], self.db_path,
                          now=kst(hour=10, minute=5))
        auction.place_bid(friend, round_row["id"], round_row["start_price_krw"] + 2_000,
                          self.db_path, now=kst(hour=10, minute=6))
        body = auction.state(me, self.db_path, now=kst(hour=10, minute=7))
        round_body = body["round"]
        self.assertEqual(round_body["status"], "open")
        self.assertEqual(round_body["top_nickname"], "민수")
        self.assertFalse(round_body["top_is_me"])
        self.assertEqual(round_body["my_bid_status"], "outbid")
        self.assertEqual(round_body["bid_count"], 2)
        self.assertEqual(round_body["min_next_bid_krw"],
                         round_row["start_price_krw"] + 3_000)
        self.assertGreater(round_body["seconds_left"], 0)
        self.assertEqual(len(round_body["bids"]), 2)
        self.assertEqual(body["round"]["name"], round_row["name"])
        # 경매 중에는 실제 현재가를 노출하지 않는다(보유 주식에서만 보인다).
        self.assertNotIn("price_krw", round_body)

    def test_admin_state_includes_settings(self):
        admin = self.user(admin=True)
        body = auction.state(admin, self.db_path, now=kst(hour=10))
        self.assertEqual(body["admin"]["open_time"], "09:00")
        self.assertEqual(body["admin"]["close_time"], "18:00")
        self.assertEqual(body["admin"]["daily_slots"], 3)
        plain = auction.state(self.user("민수"), self.db_path, now=kst(hour=10))
        self.assertIsNone(plain["admin"])


class AccountDeleteTests(AuctionCase):
    def test_deleting_user_clears_auction_side(self):
        me = self.user("민수")
        round_row = self.open_round(now=kst(hour=10))
        auction.place_bid(me, round_row["id"], round_row["start_price_krw"], self.db_path)
        self.assertEqual(len(auction.leaderboard(self.db_path, force=True)), 1)

        auction_store.delete_user(me["id"], self.db_path)
        self.assertEqual(auction_store.list_positions(me["id"], self.db_path), [])
        self.assertEqual(auction_store.list_trades(me["id"], 5, self.db_path), [])
        auction.clear_caches()
        self.assertEqual(auction.leaderboard(self.db_path, force=True), [])
        fresh = auction_store.get_round(round_row["id"], self.db_path)
        self.assertIsNone(fresh["top_price_krw"])       # 지운 유저의 최고가도 비운다
        self.assertEqual(fresh["top_nickname"], "")
        # 남은 사람이 같은 시작가로 다시 입찰할 수 있다.
        other = self.user("지현")
        auction.place_bid(other, round_row["id"], round_row["start_price_krw"], self.db_path)


# ---------------------------------------------------------------------------
# 9. HTTP API (인증·권한·응답)
# ---------------------------------------------------------------------------


@unittest.skipIf(TestClient is None, "httpx/fastapi TestClient 미설치")
class ApiTests(AuctionCase):
    def setUp(self):
        super().setUp()
        import api  # noqa: WPS433 - 환경변수를 먼저 세팅한 뒤 임포트
        self.api = api
        self.client = TestClient(api.app)
        admin = self.user(admin=True)
        other = self.user("민수")
        self.admin_token, _ = paper_auth.sign_token(admin, self.db_path)
        self.user_token, _ = paper_auth.sign_token(other, self.db_path)
        self.admin_user = admin
        self.other_user = other

    def headers(self, token):
        return {"X-Paper-User-Token": token}

    def test_state_requires_login(self):
        self.assertEqual(self.client.get("/api/auction/state").status_code, 401)
        response = self.client.get("/api/auction/state", headers=self.headers(self.user_token))
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["account"]["cash_krw"], SEED)
        self.assertIn("leaderboard", body)

    def test_bid_and_sell_endpoints(self):
        round_row = self.open_round(now=kst(hour=10))
        response = self.client.post("/api/auction/bid", headers=self.headers(self.user_token),
                                    json={"round_id": round_row["id"],
                                          "amount_krw": round_row["start_price_krw"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["round"]["top_nickname"].lower(), "민수".lower())
        low = self.client.post("/api/auction/bid", headers=self.headers(self.user_token),
                               json={"round_id": round_row["id"],
                                     "amount_krw": round_row["start_price_krw"]})
        self.assertEqual(low.status_code, 400)
        self.assertEqual(low.json()["detail"]["code"], "bid_too_low")

        closing = self.client.post("/api/auction/admin/close",
                                   headers=self.headers(self.admin_token))
        self.assertEqual(closing.status_code, 200, closing.text)
        ticker = round_row["ticker"]
        with patch.object(auction, "real_price", lambda tick: (90_000.0, "naver_realtime")):
            sold = self.client.post("/api/auction/sell",
                                    headers=self.headers(self.user_token),
                                    json={"ticker": ticker})
        self.assertEqual(sold.status_code, 200, sold.text)
        self.assertGreater(sold.json()["proceeds_krw"], 0)

    def test_admin_endpoints_reject_non_admin(self):
        for path, payload in (("/api/auction/admin/settings",
                               {"open_time": "10:00", "close_time": "19:00"}),
                              ("/api/auction/admin/open", {}),
                              ("/api/auction/admin/close", {})):
            response = self.client.post(path, headers=self.headers(self.user_token),
                                        json=payload)
            self.assertEqual(response.status_code, 403, path)
            self.assertEqual(response.json()["detail"]["code"], "admin_only")
            self.assertEqual(self.client.post(path, json=payload).status_code, 401, path)

    def test_admin_settings_and_open(self):
        saved = self.client.post("/api/auction/admin/settings",
                                 headers=self.headers(self.admin_token),
                                 json={"open_time": "09:30", "close_time": "17:30"})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["open_time"], "09:30")
        opened = self.client.post("/api/auction/admin/open",
                                  headers=self.headers(self.admin_token))
        self.assertEqual(opened.status_code, 200, opened.text)
        self.assertEqual(opened.json()["round"]["status"], "open")
        self.assertEqual(auction_store.settings(self.db_path)["close_time"], "17:30")

    def test_health_reports_auction_scheduler(self):
        body = self.client.get("/").json()
        self.assertIn("auction_scheduler", body)
