"""수동(AI 끄기) 계좌의 일별 자산 스냅샷 — 매매·AI 없이 `record_equity`만 남긴다.

배경: AI 모드를 끈(수동) 계좌는 `_run_locked`가 `ai_off`로 일찍 끝나서 자산 스냅샷도 남기지
않았다. 그래서 수동 계좌의 수익률 차트 선이 중간에 끊겼다. 이제 자동 실행 루프가 장 마감 뒤
하루 한 번 그 계좌의 현재 평가액(현금 + 보유 평가액)만 조용히 기록한다.

다루는 것
1. 기록 시점 — 한국 15:40·미국 06:20 KST 이후, 주말·휴장일 제외. 늦게 깨어나도 그날 기록은 남긴다.
2. 하는 일 — 시세 조회(같은 시장 계좌는 한 번에) → `record_equity` 한 행. 하루 한 번, 두 번째
   호출은 시세도 안 부른다.
3. 하지 않는 일 — 매수·매도 없음, AI 호출 없음, 푸시 없음, `last_run_*_date`·포지션·체결 기록 불변.
4. AI가 도는 계좌는 건드리지 않는다(실행기가 체결 뒤 남긴다).
5. `_auto_tick`이 매매할 계좌가 없어도 수동 계좌 스냅샷은 남긴다.

실행: python -m pytest tests/test_paper_manual_snapshot.py -q
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

KST = timezone(timedelta(hours=9))

# 2026-12 달력: 11일 금 · 12일 토 · 13일 일 · 15일 화 · 25일 성탄절 휴장
FRI, SAT, SUN, TUE, XMAS = 11, 12, 13, 15, 25


def at(day, hour=0, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=KST)


class SnapshotCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
                                          "PAPER_STATUS_PREWARM": "0",
                                          "PAPER_TOKEN_SECRET": "manual-snapshot-test"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_trading._AUTO_FAILURES.clear()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        paper_store.init_store()
        paper_auth.ensure_admin(self.db_path)

    def tearDown(self):
        paper_trading.clear_caches()
        paper_trading._AUTO_FAILURES.clear()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()

    # --- 도우미 -------------------------------------------------------------
    def prices(self, mapping):
        def _fn(tickers):
            found = {sym: mapping[sym] for sym in tickers if sym in mapping}
            return found, {sym: "test" for sym in found}
        return _fn

    def fx(self, rate=1300.0):
        return lambda: {"rate": rate, "source": "test"}

    def set_mode(self, mode, market="KR", user_id=paper_store.DEFAULT_USER_ID):
        return paper_trading.configure(account=market, auto_mode=mode, user_id=user_id,
                                       db_path=self.db_path)

    def clear_equity(self, *aids):
        """`init_store`가 넣는 시드 행을 지우고 '아직 스냅샷 없음' 상태로 시작한다."""
        for aid in aids:
            paper_store.clear_equity(self.db_path, aid)

    def kr_with_position(self, account_id=None):
        """한국 계좌: 현금 9,300,000 + 삼성전자 10주(평단 70,000) → 총 1,000만 원."""
        aid = account_id or paper_trading.account_id_of("KR")
        self.clear_equity(aid)
        paper_store.update_account({"initial_cash_krw": 10_000_000, "cash_krw": 9_300_000},
                                   self.db_path, aid)
        paper_store.add_position("005930", "KR", "KRW", 10.0, 70_000.0, 1.0, 700_000.0,
                                 db_path=self.db_path, account_id=aid)
        return aid

    def equity(self, account_id=None):
        return paper_store.equity_history(30, self.db_path,
                                          account_id or paper_trading.account_id_of("KR"))


# ---------------------------------------------------------------------------
# 1. 기록 시점
# ---------------------------------------------------------------------------


class TimingTests(SnapshotCase):
    def test_kr_records_from_1540(self):
        self.assertNotIn("KR", paper_trading.snapshot_markets(at(TUE, 15, 39)))
        self.assertIn("KR", paper_trading.snapshot_markets(at(TUE, 15, 40)))

    def test_us_records_from_0620(self):
        self.assertEqual(paper_trading.snapshot_markets(at(TUE, 6, 19)), [])
        self.assertEqual(paper_trading.snapshot_markets(at(TUE, 6, 20)), ["US"])

    def test_late_wakeup_still_records_the_day(self):
        """자동 매매는 2시간 늦으면 건너뛰지만, 자산 기록은 그날 남긴다(선이 끊기지 않게)."""
        self.assertIn("KR", paper_trading.snapshot_markets(at(TUE, 19, 30)))
        self.assertEqual(paper_trading.auto_due_markets(at(TUE, 19, 30)), [])

    def test_weekend_and_holiday_are_skipped(self):
        self.assertNotIn("KR", paper_trading.snapshot_markets(at(SAT, 16, 0)))    # 한국 토요일
        self.assertNotIn("KR", paper_trading.snapshot_markets(at(XMAS, 16, 0)))   # 성탄절 휴장
        # 미국은 KST 토요일 06:20이 미국 금요일 장 마감이라 그날 몫이 남는다.
        self.assertIn("US", paper_trading.snapshot_markets(at(SAT, 7, 0)))


# ---------------------------------------------------------------------------
# 2. 무엇을 기록하나 / 하지 않나
# ---------------------------------------------------------------------------


class RecordTests(SnapshotCase):
    def test_manual_account_gets_cash_plus_valuation(self):
        self.kr_with_position()
        self.set_mode("off")
        made = paper_trading.snapshot_manual_accounts(
            now=at(TUE, 15, 40), db_path=self.db_path,
            price_fn=self.prices({"005930": 80_000}), fx_fn=self.fx())
        self.assertEqual(len(made), 1)
        row = made[0]
        self.assertEqual(row["market"], "KR")
        self.assertEqual(row["date"], "2026-12-15")
        self.assertAlmostEqual(row["stock_value_krw"], 800_000.0)
        self.assertAlmostEqual(row["cash_krw"], 9_300_000.0)
        self.assertAlmostEqual(row["total_value_krw"], 10_100_000.0)
        self.assertAlmostEqual(row["return_pct"], 1.0)
        self.assertEqual(row["positions_count"], 1)
        history = self.equity()
        self.assertEqual([item["date"] for item in history], ["2026-12-15"])
        self.assertAlmostEqual(history[0]["total_value_krw"], 10_100_000.0)

    def test_no_order_no_run_mark_no_trade(self):
        aid = self.kr_with_position()
        self.set_mode("off")
        paper_trading.snapshot_manual_accounts(
            now=at(TUE, 15, 40), db_path=self.db_path,
            price_fn=self.prices({"005930": 80_000}), fx_fn=self.fx())
        account = paper_store.get_account(aid, self.db_path)
        self.assertIsNone(account.get("last_run_kr_date"))     # AI 실행 이력을 건드리지 않는다
        self.assertEqual(len(paper_store.list_positions(self.db_path, aid)), 1)
        self.assertEqual(paper_store.recent_trades(10, self.db_path, aid), [])
        self.assertAlmostEqual(float(account["cash_krw"]), 9_300_000.0)

    def test_cash_only_account_records_without_price_call(self):
        self.set_mode("off")
        self.clear_equity(paper_trading.account_id_of("KR"))
        paper_store.update_account({"initial_cash_krw": 10_000_000, "cash_krw": 10_000_000},
                                   self.db_path, paper_trading.account_id_of("KR"))

        def explode(_tickers):
            raise AssertionError("보유 종목이 없으면 시세를 부르지 않는다")

        made = paper_trading.snapshot_manual_accounts(
            now=at(TUE, 15, 40), db_path=self.db_path, price_fn=explode, fx_fn=self.fx())
        self.assertEqual(len(made), 1)
        self.assertAlmostEqual(made[0]["total_value_krw"], 10_000_000.0)
        self.assertAlmostEqual(made[0]["return_pct"], 0.0)

    def test_us_account_uses_fx_for_valuation(self):
        aid = paper_trading.account_id_of("US")
        self.clear_equity(aid)
        paper_store.update_account({"initial_cash_krw": 10_000_000, "cash_krw": 8_700_000},
                                   self.db_path, aid)
        paper_store.add_position("AAPL", "US", "USD", 10.0, 100.0, 1300.0, 1_300_000.0,
                                 db_path=self.db_path, account_id=aid)
        self.set_mode("off", "US")
        made = paper_trading.snapshot_manual_accounts(
            now=at(TUE, 6, 30), db_path=self.db_path,
            price_fn=self.prices({"AAPL": 100}), fx_fn=self.fx(1300.0))
        self.assertEqual(len(made), 1)
        self.assertAlmostEqual(made[0]["stock_value_krw"], 1_300_000.0)
        self.assertAlmostEqual(made[0]["total_value_krw"], 10_000_000.0)

    def test_auto_account_is_left_to_the_runner(self):
        self.kr_with_position()
        self.set_mode("both")
        made = paper_trading.snapshot_manual_accounts(
            now=at(TUE, 15, 40), db_path=self.db_path,
            price_fn=self.prices({"005930": 80_000}), fx_fn=self.fx())
        self.assertEqual(made, [])
        self.assertEqual(self.equity(), [])


# ---------------------------------------------------------------------------
# 3. 하루 한 번
# ---------------------------------------------------------------------------


class OncePerDayTests(SnapshotCase):
    def test_second_call_same_day_skips_price_fetch(self):
        self.kr_with_position()
        self.set_mode("off")
        first = paper_trading.snapshot_manual_accounts(
            now=at(TUE, 15, 40), db_path=self.db_path,
            price_fn=self.prices({"005930": 80_000}), fx_fn=self.fx())
        self.assertEqual(len(first), 1)

        def explode(_tickers):
            raise AssertionError("오늘 행이 이미 있으면 시세를 다시 부르지 않는다")

        second = paper_trading.snapshot_manual_accounts(
            now=at(TUE, 17, 0), db_path=self.db_path, price_fn=explode, fx_fn=self.fx())
        self.assertEqual(second, [])
        self.assertEqual(len(self.equity()), 1)

    def test_existing_row_from_another_process_is_respected(self):
        """재기동으로 메모리 표시가 비어도 DB의 오늘 행을 보면 다시 쓰지 않는다."""
        aid = self.kr_with_position()
        self.set_mode("off")
        paper_store.record_equity("2026-12-15", 10_050_000.0, 9_300_000.0, 750_000.0, 0.5,
                                  self.db_path, aid)
        paper_trading._SNAPSHOTTED.clear()

        def explode(_tickers):
            raise AssertionError("오늘 행이 이미 있으면 시세를 부르지 않는다")

        made = paper_trading.snapshot_manual_accounts(
            now=at(TUE, 16, 0), db_path=self.db_path, price_fn=explode, fx_fn=self.fx())
        self.assertEqual(made, [])
        self.assertEqual(len(self.equity()), 1)

    def test_seed_row_does_not_hide_the_days_real_valuation(self):
        """계좌를 만들 때 넣는 시드 행(현금=총자산)이 오늘 날짜로 있어도 다시 쓴다."""
        aid = self.kr_with_position()
        self.set_mode("off")
        # init_store가 넣는 것과 같은 모양의 시드 행(주식 평가액 0).
        paper_store.record_equity("2026-12-15", 9_300_000.0, 9_300_000.0, 0.0, 0.0,
                                  self.db_path, aid)
        paper_trading._SNAPSHOTTED.clear()
        made = paper_trading.snapshot_manual_accounts(
            now=at(TUE, 16, 0), db_path=self.db_path,
            price_fn=self.prices({"005930": 80_000}), fx_fn=self.fx())
        self.assertEqual(len(made), 1)
        self.assertAlmostEqual(made[0]["total_value_krw"], 10_100_000.0)
        history = self.equity(aid)
        self.assertEqual([item["date"] for item in history], ["2026-12-15"])
        self.assertAlmostEqual(history[0]["total_value_krw"], 10_100_000.0)

    def test_second_call_same_day_skips_the_account_read(self):
        """그날 몫을 다 남기면 다음 주기에는 계좌·보유 조회조차 하지 않는다."""
        self.kr_with_position()
        self.set_mode("off")
        paper_trading.snapshot_manual_accounts(
            now=at(TUE, 15, 40), db_path=self.db_path,
            price_fn=self.prices({"005930": 80_000}), fx_fn=self.fx())
        with patch.object(paper_trading.paper_store, "accounts_bulk",
                          side_effect=AssertionError("오늘 몫을 다 남겼으면 다시 읽지 않는다")):
            self.assertEqual(paper_trading.snapshot_manual_accounts(
                now=at(TUE, 17, 0), db_path=self.db_path), [])

    def test_next_trading_day_records_again(self):
        self.kr_with_position()
        self.set_mode("off")
        paper_trading.snapshot_manual_accounts(
            now=at(TUE, 15, 40), db_path=self.db_path,
            price_fn=self.prices({"005930": 80_000}), fx_fn=self.fx())
        paper_trading.snapshot_manual_accounts(
            now=at(16, 15, 40), db_path=self.db_path,
            price_fn=self.prices({"005930": 82_000}), fx_fn=self.fx())
        self.assertEqual([item["date"] for item in self.equity()],
                         ["2026-12-15", "2026-12-16"])


# ---------------------------------------------------------------------------
# 4. 자동 실행 루프에 얹기
# ---------------------------------------------------------------------------


class AutoTickTests(SnapshotCase):
    def test_auto_tick_snapshots_a_manual_account_without_trading(self):
        aid = self.kr_with_position()
        self.clear_equity(paper_trading.account_id_of("US"))
        self.set_mode("off")                      # 관리자 한국 계좌 = 수동
        self.set_mode("off", "US")                # 미국 계좌도 수동
        calls = []

        def fake_run(market=None, user_id=None, **kwargs):
            calls.append((user_id, market))
            return {"ok": True, "buys": [], "sells": []}

        with patch.object(paper_trading, "run", side_effect=fake_run), \
                patch.object(paper_trading, "default_prices",
                             return_value=({"005930": 80_000}, {"005930": "test"})), \
                patch.object(paper_trading, "get_usd_krw",
                             return_value={"rate": 1300.0, "source": "test"}), \
                patch.object(paper_trading.fcm, "notify_hold") as hold, \
                patch.object(paper_trading.fcm, "notify_fills") as fills:
            paper_trading._auto_tick(now=at(TUE, 16, 0))
        self.assertEqual(calls, [])               # 매매 실행은 한 번도 없다
        self.assertFalse(hold.called)
        self.assertFalse(fills.called)
        history = self.equity(aid)
        self.assertEqual([item["date"] for item in history], ["2026-12-15"])
        self.assertAlmostEqual(history[0]["total_value_krw"], 10_100_000.0)
        state = paper_trading.auto_status().get("last_manual_snapshot") or {}
        self.assertEqual(state.get("count"), 2)   # 한국·미국 수동 계좌 각각 한 건
        # 공개 헬스 응답이므로 닉네임·계좌 id는 남기지 않는다.
        self.assertEqual(set(state["items"][0]), {"market", "date", "total_value_krw",
                                                  "positions_count"})

    def test_friend_manual_account_is_snapshotted(self):
        user, _ = paper_auth.authenticate("민수", "1234", self.db_path)
        friend_kr = paper_store.account_id_for(user["id"], "KR", self.db_path)
        aid = self.kr_with_position(friend_kr)
        paper_store.update_account({"auto_mode": "off"}, self.db_path, aid)
        with patch.object(paper_trading, "run",
                          side_effect=AssertionError("수동 계좌에 매매 실행이 나가면 안 된다")), \
                patch.object(paper_trading, "default_prices",
                             return_value=({}, {})):
            paper_trading._auto_tick(now=at(TUE, 16, 0))
        history = self.equity(aid)
        self.assertEqual(len(history), 1)
        # 시세를 못 받으면 원가 평가로 남긴다(실행기와 같은 폴백).
        self.assertAlmostEqual(history[0]["total_value_krw"], 10_000_000.0)


if __name__ == "__main__":
    unittest.main()
