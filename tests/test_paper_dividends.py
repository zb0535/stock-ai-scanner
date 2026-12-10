"""모의투자 보유 종목 세후 배당금 자동 입금 테스트.

다루는 것
1. 세율: 국내(`KR`) 15.4%(소득세 14 + 지방소득세 1.4) · 미국(`US`) 15%(조세조약)
2. 세후 계산: 수량 × 주당 배당금 − 원천징수, 미국 종목은 현재 환율(`fx_rate`)로 원화 환산
3. 자격: 배당락일 **뒤에** 산 종목은 그 배당을 받지 않는다(포지션 진입일 ≤ 배당락일)
4. 중복 방지: 같은 `(계좌, 종목, 배당락일)`은 두 번 입금되지 않는다(현금·체결 1건)
5. 입금 결과: 현금만 늘고 `initial_cash_krw`(기준 시드)는 그대로 → 수익률에 플러스 반영
6. 내역: `paper_trades`에 `side="DIVIDEND"`가 남고 `settle_krw`가 **세후 실입금액**이다
7. 격리: 배당 조회가 실패·시간 초과여도 입금·계좌 조회·자동 매매 루프가 깨지지 않는다
8. 캐시: 종목 배당 이력은 TTL 동안 재사용하고, 계좌 점검은 1시간에 한 번만 돈다
9. 초기화·삭제: 계좌 초기화와 계정 삭제가 배당 기록도 함께 지운다

실행: python -m pytest tests/test_paper_dividends.py -q
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import paper_auth  # noqa: E402
import paper_dividends  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

KST = timezone(timedelta(hours=9))
TODAY = datetime.now(KST).date()
YESTERDAY = TODAY - timedelta(days=1)


def buy(db_path, account_id, ticker, market, currency, shares, price, fx_rate=1.0,
        trade_date=None):
    """테스트용 매수 체결 — 포지션·현금·체결을 한 번에 남긴다."""
    day = trade_date or TODAY.isoformat()
    native = round(shares * price, 4)
    amount_krw = round(native * (1.0 if currency == "KRW" else fx_rate), 2)
    return paper_store.apply_buy(
        ticker=ticker, market=market, name=ticker, currency=currency, shares=shares,
        price=price, fx_rate=fx_rate, cost_krw=amount_krw, reason="[테스트 매수]",
        cash_delta=-amount_krw,
        trade={"trade_date": day, "traded_at": f"{day}T09:00:00+09:00", "ticker": ticker,
               "market": market, "name": ticker, "side": "BUY", "shares": shares,
               "price": price, "currency": currency, "fx_rate": fx_rate,
               "amount_krw": amount_krw, "fee_krw": 0.0, "reason": "[테스트 매수]",
               "ai_source": "test"},
        db_path=db_path, account_id=account_id)


def set_entry_day(db_path, account_id, ticker, day):
    """포지션 진입일(`opened_at`)을 과거로 옮긴다 — 배당락일 전부터 들고 있던 상황을 만든다."""
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE paper_positions SET opened_at = ? WHERE account_id = ?"
                     " AND ticker = ?", (f"{day}T09:00:00+09:00", account_id, ticker))


class DividendCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
                                          "PAPER_DIVIDEND_TTL": "21600",
                                          "PAPER_TOKEN_SECRET": "dividend-test"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_dividends.clear_cache()
        paper_dividends.STATE.clear()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        self.us = paper_store.account_id_for(paper_store.DEFAULT_USER_ID, "US", self.db_path)
        self.kr = paper_store.account_id_for(paper_store.DEFAULT_USER_ID, "KR", self.db_path)

    def tearDown(self):
        paper_trading.clear_caches()
        paper_dividends.clear_cache()

    def cash(self, account_id):
        return float(paper_store.get_account(account_id, self.db_path)["cash_krw"])


class TaxRateTest(unittest.TestCase):
    def test_korea_withholds_15_4_percent(self):
        self.assertAlmostEqual(paper_dividends.tax_pct_for("KR"), 15.4)
        out = paper_dividends.dividend_krw(1000, 4601.0, paper_dividends.tax_pct_for("KR"))
        self.assertEqual(out["gross_krw"], 4_601_000.0)
        self.assertEqual(out["tax_krw"], 708_554.0)          # 4,601,000 × 15.4%
        self.assertEqual(out["net_krw"], 3_892_446.0)        # 세후 실입금

    def test_us_withholds_15_percent_and_converts_fx(self):
        self.assertAlmostEqual(paper_dividends.tax_pct_for("US"), 15.0)
        self.assertAlmostEqual(paper_dividends.tax_pct_for(None), 15.0)
        out = paper_dividends.dividend_krw(5.0, 0.27, 15.0, fx_rate=1350.0)
        self.assertEqual(out["gross_krw"], 1822.5)           # 5 × 0.27 × 1350
        self.assertEqual(out["tax_krw"], 273.38)             # 15%
        self.assertEqual(out["net_krw"], 1549.12)            # 1822.5 - 273.38


class EligibilityTest(DividendCase):
    def test_bought_before_ex_date_gets_paid(self):
        buy(self.db_path, self.kr, "005930.KS", "KR", "KRW", 10, 70_000.0,
            trade_date=(TODAY - timedelta(days=10)).isoformat())
        set_entry_day(self.db_path, self.kr, "005930.KS", TODAY - timedelta(days=10))
        before = self.cash(self.kr)
        result = paper_dividends.process_account(
            self.kr, db_path=self.db_path, today=TODAY.isoformat(),
            fetch_fn=lambda ticker: [{"ex_date": YESTERDAY.isoformat(), "amount": 361.0}])
        self.assertEqual(len(result["paid"]), 1)
        paid = result["paid"][0]
        self.assertEqual(paid["status"], "paid")
        # 10주 × 361원 = 3,610원 세전 → 15.4% 떼고 3,054.06원
        self.assertEqual(paid["gross_krw"], 3_610.0)
        self.assertEqual(paid["tax_krw"], 555.94)
        self.assertEqual(paid["net_krw"], 3_054.06)
        self.assertAlmostEqual(self.cash(self.kr), before + 3_054.06, places=2)

    def test_bought_after_ex_date_is_not_paid(self):
        # 오늘 산 종목 — 어제 배당락일이면 그 배당을 받을 수 없다.
        buy(self.db_path, self.kr, "005930.KS", "KR", "KRW", 10, 70_000.0)
        result = paper_dividends.process_account(
            self.kr, db_path=self.db_path, today=TODAY.isoformat(),
            fetch_fn=lambda ticker: [{"ex_date": YESTERDAY.isoformat(), "amount": 361.0}])
        self.assertEqual(result["paid"], [])
        self.assertEqual(result["checked"], 0)
        self.assertEqual(paper_store.list_dividends(10, self.db_path, self.kr), [])

    def test_future_ex_date_is_not_paid(self):
        buy(self.db_path, self.kr, "005930.KS", "KR", "KRW", 10, 70_000.0,
            trade_date=(TODAY - timedelta(days=5)).isoformat())
        result = paper_dividends.process_account(
            self.kr, db_path=self.db_path, today=TODAY.isoformat(),
            fetch_fn=lambda ticker: [{"ex_date": (TODAY + timedelta(days=3)).isoformat(),
                                      "amount": 361.0}])
        self.assertEqual(result["paid"], [])

    def test_due_events_needs_entry_date(self):
        # opened_at이 없으면(아주 오래된 행) 자격을 판단할 수 없어 건너뛴다 — 잘못 지급하지 않는다.
        position = {"ticker": "AAPL", "shares": 1, "opened_at": None}
        self.assertEqual(paper_dividends.due_events(
            position, [{"ex_date": TODAY.isoformat(), "amount": 0.27}], TODAY.isoformat()), [])


class DuplicateTest(DividendCase):
    def test_same_ex_date_is_paid_once(self):
        buy(self.db_path, self.us, "AAPL", "US", "USD", 3, 200.0, fx_rate=1300.0)
        set_entry_day(self.db_path, self.us, "AAPL", TODAY - timedelta(days=10))
        before = self.cash(self.us)
        events = [{"ex_date": YESTERDAY.isoformat(), "amount": 0.27}]
        fetch = lambda ticker: events  # noqa: E731
        first = paper_dividends.process_account(self.us, db_path=self.db_path,
                                               today=TODAY.isoformat(), fetch_fn=fetch,
                                               fx_rate=1300.0)
        second = paper_dividends.process_account(self.us, db_path=self.db_path,
                                                today=TODAY.isoformat(), fetch_fn=fetch,
                                                fx_rate=1300.0)
        self.assertEqual(len(first["paid"]), 1)
        self.assertEqual(second["paid"], [])       # 두 번째는 이미 입금한 배당락일
        # 3주 × 0.27달러 × 1300 = 1,053원 세전 → 15% 떼고 895.05원
        self.assertAlmostEqual(self.cash(self.us), before + 895.05, places=2)
        dividends = paper_store.list_dividends(10, self.db_path, self.us)
        self.assertEqual(len(dividends), 1)
        self.assertEqual(dividends[0]["ex_date"], YESTERDAY.isoformat())

    def test_store_level_guard_blocks_second_payment(self):
        # 확인과 입금 사이에 두 번 도는 경우에도 유니크 제약이 현금을 두 번 넣지 않는다.
        buy(self.db_path, self.kr, "005930.KS", "KR", "KRW", 10, 70_000.0)
        before = self.cash(self.kr)
        payload = dict(ticker="005930.KS", market="KR", name="삼성전자", currency="KRW",
                       shares=10.0, gross_per_share=361.0, ex_date=YESTERDAY.isoformat(),
                       tax_pct=15.4, fx_rate=1.0, reason="배당금", db_path=self.db_path,
                       account_id=self.kr)
        first = paper_store.apply_dividend(**payload)
        second = paper_store.apply_dividend(**payload)
        self.assertEqual(first["status"], "paid")
        self.assertEqual(second["status"], "duplicate")
        self.assertAlmostEqual(self.cash(self.kr), before + first["net_krw"], places=2)
        self.assertEqual(len(paper_store.list_dividends(10, self.db_path, self.kr)), 1)


class RecordingTest(DividendCase):
    def test_dividend_trade_row_shows_net_settle(self):
        buy(self.db_path, self.us, "MSFT", "US", "USD", 3, 200.0, fx_rate=1350.0)
        result = paper_dividends.process_account(
            self.us, db_path=self.db_path, today=TODAY.isoformat(), fx_rate=1350.0,
            fetch_fn=lambda ticker: [{"ex_date": TODAY.isoformat(), "amount": 0.8}])
        trade = result["paid"][0]["trade"]
        self.assertEqual(trade["side"], "DIVIDEND")
        self.assertEqual(trade["amount_krw"], 3_240.0)     # 3 × 0.8 × 1350 (세전)
        self.assertEqual(trade["fee_krw"], 486.0)          # 원천징수 15%
        self.assertEqual(trade["settle_krw"], 2_754.0)     # 세후 실입금
        self.assertIn("배당락일", trade["reason"])
        trade_id = trade["id"]
        self.assertIsNotNone(trade_id)
        # 최근 체결 목록에도 배당이 한 건 들어간다(화면이 '배당'으로 그린다).
        rows = paper_store.recent_trades(10, self.db_path, self.us)
        self.assertEqual([row["side"] for row in rows], ["DIVIDEND", "BUY"])
        self.assertEqual(rows[0]["settle_krw"], 2_754.0)

    def test_base_seed_is_not_touched_so_return_rises(self):
        buy(self.db_path, self.kr, "005930.KS", "KR", "KRW", 10, 70_000.0)
        initial = float(paper_store.get_account(self.kr, self.db_path)["initial_cash_krw"])
        paper_dividends.process_account(
            self.kr, db_path=self.db_path, today=TODAY.isoformat(),
            fetch_fn=lambda ticker: [{"ex_date": TODAY.isoformat(), "amount": 361.0}])
        account = paper_store.get_account(self.kr, self.db_path)
        self.assertAlmostEqual(float(account["initial_cash_krw"]), initial, places=2)

    def test_snapshot_and_status_expose_dividend_total(self):
        buy(self.db_path, self.kr, "005930.KS", "KR", "KRW", 10, 70_000.0)
        paper_dividends.process_account(
            self.kr, db_path=self.db_path, today=TODAY.isoformat(),
            fetch_fn=lambda ticker: [{"ex_date": TODAY.isoformat(), "amount": 361.0}])
        data = paper_store.snapshot(db_path=self.db_path, user_id=paper_store.DEFAULT_USER_ID)
        self.assertAlmostEqual(data["dividend"][self.kr], 3_054.06, places=2)
        status = paper_trading.status(db_path=self.db_path, market="KR",
                                      price_fn=lambda tickers: ({"005930.KS": 70_000.0},
                                                                {"005930.KS": "test"}),
                                      fx_fn=lambda: {"rate": 1300.0, "source": "test"})
        self.assertAlmostEqual(status["account"]["dividend_krw"], 3_054.06, places=2)


class IsolationTest(DividendCase):
    def test_fetch_failure_pays_nothing_and_does_not_raise(self):
        buy(self.db_path, self.us, "AAPL", "US", "USD", 3, 200.0, fx_rate=1300.0)
        before = self.cash(self.us)

        def boom(ticker):
            raise RuntimeError("yahoo down")

        result = paper_dividends.process_account(self.us, db_path=self.db_path,
                                                 today=TODAY.isoformat(), fetch_fn=boom,
                                                 fx_rate=1300.0)
        self.assertEqual(result["paid"], [])
        self.assertAlmostEqual(self.cash(self.us), before, places=2)

    def test_timeout_is_bounded(self):
        import time as _time

        def slow(ticker):
            _time.sleep(1.0)
            return [{"ex_date": TODAY.isoformat(), "amount": 1.0}]

        with patch.object(paper_dividends, "FETCH_TIMEOUT", 0.2):
            started = _time.monotonic()
            events = paper_dividends.events_for("SLOW", fetch_fn=slow)
            elapsed = _time.monotonic() - started
        self.assertEqual(events, [])
        self.assertLess(elapsed, 0.9)

    def test_process_all_is_isolated_from_trading_loop(self):
        buy(self.db_path, self.us, "AAPL", "US", "USD", 3, 200.0, fx_rate=1300.0)

        def boom(ticker):
            raise RuntimeError("no network")

        result = paper_dividends.process_all(now=datetime.now(KST), fetch_fn=boom, force=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["paid"], [])

    def test_auto_tick_reaches_dividends_even_without_due_accounts(self):
        calls = []

        def fake_process_all(*args, **kwargs):
            calls.append(kwargs)
            return {"ok": True, "paid": [], "accounts": 0}

        with patch.object(paper_dividends, "process_all", fake_process_all), \
                patch.object(paper_trading, "auto_due_markets", lambda now=None: []), \
                patch.object(paper_trading, "auto_due_accounts", lambda now=None: []):
            self.assertIsNone(paper_trading._auto_tick(now=datetime.now(KST)))
        self.assertEqual(len(calls), 1)


class CacheTest(DividendCase):
    def test_events_are_cached_within_ttl(self):
        calls = []

        def fetch(ticker):
            calls.append(ticker)
            return [{"ex_date": YESTERDAY.isoformat(), "amount": 1.0}]

        self.assertEqual(len(paper_dividends.events_for("AAPL", fetch_fn=fetch)), 1)
        self.assertEqual(len(paper_dividends.events_for("AAPL", fetch_fn=fetch)), 1)
        self.assertEqual(calls, ["AAPL"])           # 두 번째는 캐시
        paper_dividends.clear_cache()
        paper_dividends.events_for("AAPL", fetch_fn=fetch)
        self.assertEqual(calls, ["AAPL", "AAPL"])

    def test_account_pass_runs_once_per_ttl(self):
        buy(self.db_path, self.us, "AAPL", "US", "USD", 3, 200.0, fx_rate=1300.0)
        first = paper_dividends.process_all(now=datetime.now(KST),
                                           fetch_fn=lambda ticker: [], force=True)
        second = paper_dividends.process_all(now=datetime.now(KST),
                                            fetch_fn=lambda ticker: [])
        self.assertTrue(first["ok"])
        self.assertEqual(second["skipped"], "cached")

    def test_event_list_skips_nan_and_negative(self):
        class Series:
            def items(self):
                stamp = datetime(TODAY.year, TODAY.month, TODAY.day, 9, 30, tzinfo=KST)
                return [(stamp, 0.27), (stamp, float("nan")), (stamp, -1.0), (stamp, 0.0)]

        events = paper_dividends._event_list(Series())
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["ex_date"], TODAY.isoformat())


class ResetTest(DividendCase):
    def test_reset_and_delete_clear_dividend_rows(self):
        buy(self.db_path, self.kr, "005930.KS", "KR", "KRW", 10, 70_000.0)
        paper_dividends.process_account(
            self.kr, db_path=self.db_path, today=TODAY.isoformat(),
            fetch_fn=lambda ticker: [{"ex_date": TODAY.isoformat(), "amount": 361.0}])
        self.assertEqual(len(paper_store.list_dividends(10, self.db_path, self.kr)), 1)
        paper_store.reset(self.db_path, account_id=self.kr)
        self.assertEqual(paper_store.list_dividends(10, self.db_path, self.kr), [])
        self.assertEqual(paper_store.dividend_total(self.db_path, self.kr), 0.0)

    def test_delete_user_removes_dividends(self):
        buy(self.db_path, self.kr, "005930.KS", "KR", "KRW", 10, 70_000.0)
        paper_dividends.process_account(
            self.kr, db_path=self.db_path, today=TODAY.isoformat(),
            fetch_fn=lambda ticker: [{"ex_date": TODAY.isoformat(), "amount": 361.0}])
        result = paper_store.delete_user_accounts(paper_store.DEFAULT_USER_ID, self.db_path)
        self.assertEqual(result["deleted"]["dividends"], 1)


class PostgresPathTest(unittest.TestCase):
    """PostgreSQL 분기 — `INSERT … ON CONFLICT DO NOTHING RETURNING id`와 SQL 치환을 확인한다.

    실서버(Neon)는 이 분기를 쓰므로, 로컬 SQLite 테스트만으로는 중복 방지 SQL이 검증되지 않는다.
    연결을 흉내 내는 가짜 커서로 문장과 반환 처리를 확인한다.
    """

    class _Cursor:
        def __init__(self, row):
            self.row = row
            self.sql = None
            self.params = None
            self.rowcount = 0 if row is None else 1

        def fetchone(self):
            return self.row

    class _Conn:
        def __init__(self, row):
            self.cursor = PostgresPathTest._Cursor(row)

        def execute(self, sql, params=None):
            self.cursor.sql = sql
            self.cursor.params = params
            return self.cursor

    def test_insert_uses_on_conflict_and_returns_row(self):
        payload = {"account_id": 2, "ticker": "005930.KS", "ex_date": "2026-09-29"}
        conn = self._Conn({"id": 41})
        stored = paper_store._insert_dividend(conn, "postgres", payload)
        self.assertIsNotNone(stored)
        self.assertEqual(stored["id"], 41)
        self.assertIn("ON CONFLICT (account_id, ticker, ex_date) DO NOTHING", conn.cursor.sql)
        self.assertIn("RETURNING id", conn.cursor.sql)
        self.assertNotIn("?", conn.cursor.sql)          # PostgreSQL은 %s 자리표시자
        self.assertIn("%s", conn.cursor.sql)

    def test_conflict_returns_none(self):
        payload = {"account_id": 2, "ticker": "005930.KS", "ex_date": "2026-09-29"}
        conn = self._Conn(None)                          # ON CONFLICT로 아무 행도 안 돌아온다
        self.assertIsNone(paper_store._insert_dividend(conn, "postgres", payload))


class PublicStatusTest(unittest.TestCase):
    """`GET /`는 로그인 없이 누구나 본다 — 배당 상태도 **티커 없이 숫자만** 나가야 한다."""

    def tearDown(self):
        paper_dividends.clear_cache()
        paper_dividends.STATE.clear()

    def test_public_status_hides_tickers(self):
        paper_dividends.clear_cache()
        paper_dividends.events_for(
            "AAPL", fetch_fn=lambda ticker: [{"ex_date": "2026-12-01", "amount": 0.27}])
        paper_dividends.STATE["last_summary"] = {"at": "2026-12-10T19:05:00+09:00",
                                                 "accounts": 2, "positions": 5, "due": 1,
                                                 "paid": 0, "errors": 0}
        paper_dividends.STATE["last_error"] = {"account_id": 7, "type": "OperationalError",
                                               "message": "boom"}
        public = paper_dividends.public_status()
        text = json.dumps(public, ensure_ascii=False)
        self.assertNotIn("AAPL", text)                      # 보유 종목이 공개되면 안 된다
        self.assertNotIn("items", public)
        self.assertEqual(public["tickers"], 1)
        self.assertEqual(public["last_summary"]["positions"], 5)
        self.assertEqual(public["last_error"], {"at": public["last_summary"]["at"],
                                                "type": "OperationalError"})
        # 내부 점검용(cache_status)에는 종목별 내역이 있다.
        internal = paper_dividends.cache_status()
        self.assertIn("AAPL", internal["items"])


class SchemaTest(unittest.TestCase):
    def test_sqlite_table_and_unique_index_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "paper.db")
            with patch.dict(os.environ, {"HISTORY_DB_PATH": db_path, "PAPER_AUTO": "0"}):
                paper_store.init_store(db_path)
                with sqlite3.connect(db_path) as conn:
                    names = {row[0] for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'")}
                    self.assertIn("paper_dividends", names)
                    columns = {row[1] for row in conn.execute(
                        "PRAGMA table_info(paper_dividends)")}
                    for column in ("account_id", "ticker", "ex_date", "tax_pct", "tax_krw",
                                   "net_krw", "trade_id", "paid_at"):
                        self.assertIn(column, columns)


if __name__ == "__main__":
    unittest.main()
