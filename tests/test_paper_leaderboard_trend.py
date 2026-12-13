"""v2.30 — 🏆 랭킹 확장: 수익률 추이 겹쳐 보기 · 주간 1등 · 최고 수익 종목.

다루는 것
1. 참여 유저별 최근 30일 일자별 수익률 시계열(`history`)이 내려온다.
2. 최근 7일 수익률 변화(`weekly_return_pct`)와 그 1등(`weekly_top`)이 계산된다.
3. 보유·최근 청산 기준 최고 수익 종목(`best_stock`)이 종목·수익률·닉네임과 함께 온다.
4. 데이터가 없는 신규 유저도 빈 배열/None으로 오류 없이 응답한다.
"""
import os
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402


class LeaderboardTrendTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_auth.ensure_admin(self.db_path)
        self.second = paper_auth.create_user("서연", "1234", self.db_path)

    def prices(self, mapping):
        def _table(tickers):
            prices = {sym: mapping[sym] for sym in tickers if sym in mapping}
            return prices, {sym: "test" for sym in prices}
        return _table

    def fx(self, rate=1300.0):
        return lambda: {"rate": rate, "source": "test"}

    def accounts(self, user_id):
        data = paper_store.ensure_accounts(self.db_path, user_id)
        return {acc["market_scope"]: acc for acc in data.values()}

    def add_equity(self, account_id, offsets_values):
        today = paper_store.history_store.kst_today()
        for offsets, value in offsets_values:
            day = (today - timedelta(days=offsets)).isoformat()
            paper_store.record_equity(day, value, value, 0.0, 0.0, self.db_path, account_id)

    def test_history_weekly_top_and_best_stock(self):
        me = self.accounts(paper_store.DEFAULT_USER_ID)
        other = self.accounts(int(self.second["id"]))
        # 나: 8일 전 1,000,000 → 7일 전 +3% → 오늘 +5% → 이번 주 +2%p.
        self.add_equity(me["KR"]["id"], [(8, 1_000_000.0), (7, 1_030_000.0), (0, 1_050_000.0)])
        # 서연: 8일 전 1,000,000 → 7일 전 +2% → 오늘 +12% → 이번 주 +10%p.
        self.add_equity(other["KR"]["id"],
                        [(8, 1_000_000.0), (7, 1_020_000.0), (0, 1_120_000.0)])
        # 두 사람 다 보유 종목을 하나씩 — 더 높은 수익률 종목이 best_stock이 된다.
        paper_store.add_position("005930.KS", "KR", "KRW", 1.0, 60_000.0, 1.0, 60_000.0,
                                 name="삼성전자", db_path=self.db_path,
                                 account_id=me["KR"]["id"])
        paper_store.add_position("000660.KS", "KR", "KRW", 1.0, 100_000.0, 1.0, 100_000.0,
                                 name="SK하이닉스", db_path=self.db_path,
                                 account_id=other["KR"]["id"])
        body = paper_trading.leaderboard(
            db_path=self.db_path,
            price_fn=self.prices({"005930.KS": 66_000.0, "000660.KS": 120_000.0}),
            fx_fn=self.fx())
        rows = {row["user_id"]: row for row in body["rows"]}
        mine = rows[paper_store.DEFAULT_USER_ID]
        self.assertEqual(len(mine["history"]), 3)
        self.assertEqual([point["date"] for point in mine["history"]],
                         sorted(point["date"] for point in mine["history"]))
        self.assertAlmostEqual(mine["history"][-1]["return_pct"], 5.0, places=2)
        self.assertAlmostEqual(mine["weekly_return_pct"].__float__(), 2.0, places=2)
        # 주간 1등은 서연(+10%p).
        self.assertEqual(body["weekly_top"]["user_id"], int(self.second["id"]))
        self.assertAlmostEqual(body["weekly_top"]["weekly_return_pct"], 10.0, places=2)
        # 최고 수익 종목은 SK하이닉스(+20%) · 서연.
        self.assertEqual(body["best_stock"]["ticker"], "000660.KS")
        self.assertEqual(body["best_stock"]["nickname"], "서연")
        self.assertAlmostEqual(body["best_stock"]["pnl_pct"], 20.0, places=2)

    def test_closed_trade_can_be_best_stock(self):
        me = self.accounts(paper_store.DEFAULT_USER_ID)
        paper_store.add_position("005930.KS", "KR", "KRW", 1.0, 50_000.0, 1.0, 50_000.0,
                                 name="삼성전자", db_path=self.db_path,
                                 account_id=me["KR"]["id"])
        paper_store.apply_sell("005930.KS", 1.0, 50_000.0, 80_000.0,
                               {"run_id": "t", "trade_date": paper_store.kst_today_str(),
                                "ticker": "005930.KS", "market": "KR", "name": "삼성전자",
                                "side": "SELL", "shares": 1.0, "price": 80_000.0,
                                "currency": "KRW", "fx_rate": 1.0, "amount_krw": 80_000.0,
                                "fee_krw": 0.0, "settle_krw": 80_000.0,
                                "realized_pnl_krw": 30_000.0, "reason": "익절",
                                "ai_source": "test"}, self.db_path, me["KR"]["id"])
        body = paper_trading.leaderboard(db_path=self.db_path, price_fn=self.prices({}),
                                         fx_fn=self.fx())
        self.assertEqual(body["best_stock"]["ticker"], "005930.KS")
        self.assertEqual(body["best_stock"]["source"], "closed")
        self.assertAlmostEqual(body["best_stock"]["pnl_pct"], 60.0, places=2)

    def test_new_user_without_history_is_safe(self):
        body = paper_trading.leaderboard(db_path=self.db_path, price_fn=self.prices({}),
                                         fx_fn=self.fx())
        for row in body["rows"]:
            self.assertIsInstance(row["history"], list)
            self.assertIsNone(row["weekly_return_pct"])
        self.assertIsNone(body["weekly_top"])
        self.assertIsNone(body["best_stock"])


if __name__ == "__main__":
    unittest.main()
