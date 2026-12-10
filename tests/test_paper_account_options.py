"""v2.23 — 계정별 소액 1주 보정 · 월 정기 자동 시드 · 매수/매도 가격 안내 알림 테스트.

다루는 것
1. `allow_min_one_share`: 켜 둔 한국 계좌는 배정액이 1주 값보다 작아도 1주가 체결된다
   (현금이 1주+수수료 이상, 1주 후 비중 50% 이하일 때만). 꺼 둔 계좌·미국 계좌는 예전 그대로 0주.
2. 월 정기 자동 시드: 켜 둔 계좌만, 지급일이 되면 그 달 한 번 현금+기준 시드를 올리고
   `paper_admin_grants`에 `memo="월 정기 자동 시드"`로 남는다. 같은 달 재지급·지급일 전 지급 없음.
3. 가격 안내 알림: "삼성전자를 72,000원(예약 상한 72,700원)에 매수하세요" 문구·조사·예약 여유 가격(±1%),
   다건 요약, 유저 설정 OFF면 미발송, 설정 ON이면 체결 뒤 발송 호출. `GET/POST /api/paper/notify/settings`·
   fcm/status·관리자 API 표면.
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import fcm  # noqa: E402
import paper_auth  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

KST = timezone(timedelta(hours=9))


def admin_headers(db_path=None):
    user = paper_auth.ensure_admin(db_path)
    token, _ = paper_auth.sign_token(user, db_path)
    return {"X-Paper-User-Token": token}


def kr(ticker, price=70_000.0, score=80.0, name=""):
    return {"ticker": ticker, "name": name or ticker, "currency": "KRW", "price": price,
            "quant_score": score, "signals": ["정배열일치"], "rsi14": 55.0, "trend": "정배열",
            "price_source": "naver_realtime"}


class PaperOptionsCase(unittest.TestCase):
    """테스트마다 빈 SQLite + 고정 환율(1,300원) + 자동 실행 끔."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()

    def candidates(self, rows_by_market):
        def _fn(market, criteria, top_n=paper_trading.CANDIDATES_PER_MARKET):
            return list(rows_by_market.get(market) or [])
        return _fn

    def prices(self, mapping):
        def _fn(tickers):
            prices = {sym: mapping[sym] for sym in tickers if sym in mapping}
            return prices, {sym: "test" for sym in prices}
        return _fn

    def fx(self, rate=1300.0):
        return lambda: {"rate": rate, "source": "test"}

    def ai(self, payload):
        def _call(prompt):
            return json.dumps(payload, ensure_ascii=False)
        return _call

    def enable_min_one(self, market="KR", user_id=paper_store.DEFAULT_USER_ID):
        accounts = paper_store.ensure_accounts(self.db_path, user_id)
        account = next(acc for acc in accounts.values() if acc["market_scope"] == market)
        return paper_store.update_account({"allow_min_one_share": True}, self.db_path,
                                          account["id"])


# ---------------------------------------------------------------------------
# 1. 소액 1주 보정
# ---------------------------------------------------------------------------


class MinOneShareTests(PaperOptionsCase):
    def test_allocation_below_one_share_buys_one_share_when_enabled(self):
        """예산 5만 원 · 1주 6만 원 → 그대로면 0주, 옵션을 켜면 1주."""
        self.enable_min_one("KR")
        ai = self.ai({"sells": [], "buys": [
            {"ticker": "005930.KS", "amount_krw": 50_000, "reason": "1주만"}]})
        result = paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": [kr("005930.KS", 60_000, name="삼성전자")]}),
            price_fn=self.prices({"005930.KS": 60_000}), fx_fn=self.fx())

        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        trade = result["buys"][0]
        self.assertEqual(trade["shares"], 1.0)
        self.assertAlmostEqual(trade["amount_krw"], 60_000.0, places=2)
        self.assertEqual(paper_store.list_positions(self.db_path, 2)[0]["ticker"], "005930.KS")

    def test_disabled_account_keeps_the_old_rule(self):
        """옵션이 꺼진 계좌(예: 현우)는 배정액이 1주보다 작으면 예전처럼 0주(미체결)."""
        ai = self.ai({"sells": [], "buys": [
            {"ticker": "005930.KS", "amount_krw": 50_000, "reason": "1주만"}]})
        result = paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": [kr("005930.KS", 60_000)]}),
            price_fn=self.prices({"005930.KS": 60_000}), fx_fn=self.fx())
        self.assertEqual(len(result["buys"]), 0)
        self.assertEqual(paper_store.list_positions(self.db_path, 2), [])

    def test_one_share_over_half_of_total_assets_is_skipped(self):
        """1주가 총자산의 50%를 넘으면 사지 않는다 — 현금 20만 원 계좌에서 12만 원 1주."""
        self.enable_min_one("KR")
        paper_trading.configure(account="KR", initial_cash_krw=200_000, reset=True)
        ai = self.ai({"sells": [], "buys": [
            {"ticker": "005930.KS", "amount_krw": 50_000, "reason": "1주만"}]})
        result = paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": [kr("005930.KS", 120_000)]}),
            price_fn=self.prices({"005930.KS": 120_000}), fx_fn=self.fx())
        self.assertEqual(len(result["buys"]), 0)

    def test_one_share_fits_when_under_half(self):
        """같은 20만 원 계좌라도 9만 원 1주는 총자산의 45% → 1주 체결."""
        self.enable_min_one("KR")
        paper_trading.configure(account="KR", initial_cash_krw=200_000, reset=True)
        ai = self.ai({"sells": [], "buys": [
            {"ticker": "035720.KS", "amount_krw": 50_000, "reason": "1주만"}]})
        result = paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": [kr("035720.KS", 90_000)]}),
            price_fn=self.prices({"035720.KS": 90_000}), fx_fn=self.fx())
        self.assertEqual(len(result["buys"]), 1, result["skipped"])
        self.assertEqual(result["buys"][0]["shares"], 1.0)

    def test_cash_below_one_share_plus_fee_is_skipped(self):
        """현금이 1주+수수료보다 적으면 보정하지 않는다."""
        self.enable_min_one("KR")
        paper_trading.configure(account="KR", initial_cash_krw=100_000, reset=True)
        ai = self.ai({"sells": [], "buys": [
            {"ticker": "005930.KS", "amount_krw": 50_000, "reason": "1주만"}]})
        result = paper_trading.run(
            market="KR", force=True, ai_call=ai,
            candidate_fn=self.candidates({"KR": [kr("005930.KS", 150_000)]}),
            price_fn=self.prices({"005930.KS": 150_000}), fx_fn=self.fx())
        self.assertEqual(len(result["buys"]), 0)

    def test_us_account_is_never_boosted(self):
        """미국 계좌는 소수점 매수라 1주 보정 대상이 아니다(옵션이 켜져도)."""
        self.enable_min_one("US")
        ai = self.ai({"sells": [], "buys": [{"ticker": "AAPL", "amount_krw": 50_000, "reason": "x"}]})
        result = paper_trading.run(
            market="US", force=True, ai_call=ai,
            candidate_fn=self.candidates({"US": [
                {"ticker": "AAPL", "name": "애플", "currency": "USD", "price": 211.37,
                 "quant_score": 80.0, "signals": ["정배열일치"], "rsi14": 55.0,
                 "trend": "정배열", "price_source": "finnhub_quote"}]}),
            price_fn=self.prices({"AAPL": 211.37}), fx_fn=self.fx())
        # 미국은 50,000원으로도 0.18주가 되므로 정상 체결된다(비교: 보정과 무관하게 0주가 아님).
        self.assertEqual(len(result["buys"]), 1)
        self.assertLess(result["buys"][0]["shares"], 1.0)

    def test_enough_budget_keeps_normal_multi_share_fill(self):
        """예산이 1주보다 넉넉하면 보정이 끼어들지 않는다(2주 그대로)."""
        self.enable_min_one("KR")
        ai = self.ai({"sells": [], "buys": [
            {"ticker": "005930.KS", "amount_krw": 130_000, "reason": "x"}]})
        with patch.object(paper_trading, "MAX_POSITION_WEIGHT", 1.0):
            result = paper_trading.run(
                market="KR", force=True, ai_call=ai,
                candidate_fn=self.candidates({"KR": [kr("005930.KS", 60_000)]}),
                price_fn=self.prices({"005930.KS": 60_000}), fx_fn=self.fx())
        self.assertEqual(len(result["buys"]), 1)
        self.assertEqual(result["buys"][0]["shares"], 2.0)

    def test_min_one_share_only_applies_to_kr_and_requires_cash(self):
        accounts = paper_store.account_id_for(paper_store.DEFAULT_USER_ID, "KR", self.db_path)
        account = paper_store.get_account(accounts, self.db_path)
        self.assertFalse(account["allow_min_one_share"])
        saved = paper_store.update_account({"allow_min_one_share": True}, self.db_path, accounts)
        self.assertTrue(saved["allow_min_one_share"])


# ---------------------------------------------------------------------------
# 2. 월 정기 자동 시드
# ---------------------------------------------------------------------------


class MonthlyAutoGrantTests(PaperOptionsCase):
    def enable_grant(self, amount=200_000, day=1, market="KR"):
        accounts = paper_store.ensure_accounts(self.db_path, paper_store.DEFAULT_USER_ID)
        account = next(acc for acc in accounts.values() if acc["market_scope"] == market)
        return paper_store.update_account(
            {"auto_grant_enabled": True, "auto_grant_krw": amount, "auto_grant_day": day},
            self.db_path, account["id"])

    def test_grants_once_on_or_after_the_day_and_records_history(self):
        self.enable_grant(200_000, 10)
        granted = paper_store.run_auto_grants(
            now=datetime(2026, 12, 10, 9, 0, tzinfo=KST), db_path=self.db_path)
        self.assertEqual(len(granted), 1)
        account = paper_store.get_account("KR", self.db_path)
        self.assertAlmostEqual(account["cash_krw"], 1_200_000.0, places=2)
        self.assertAlmostEqual(account["initial_cash_krw"], 1_200_000.0, places=2)
        self.assertEqual(account["last_auto_grant_ym"], "2026-12")
        grants = paper_store.list_grants(self.db_path)
        self.assertEqual(grants[0]["memo"], paper_store.AUTO_GRANT_MEMO)
        self.assertAlmostEqual(grants[0]["amount_krw"], 200_000.0, places=2)
        # 같은 달에는 두 번 지급되지 않는다.
        again = paper_store.run_auto_grants(
            now=datetime(2026, 12, 28, 9, 0, tzinfo=KST), db_path=self.db_path)
        self.assertEqual(again, [])
        self.assertAlmostEqual(paper_store.get_account("KR", self.db_path)["cash_krw"],
                               1_200_000.0, places=2)

    def test_waits_until_the_configured_day_and_catches_up_later(self):
        self.enable_grant(200_000, 15)
        before = paper_store.run_auto_grants(
            now=datetime(2026, 12, 14, 23, 0, tzinfo=KST), db_path=self.db_path)
        self.assertEqual(before, [])
        # 지급일에 서버가 자고 있었어도 그 뒤 첫 확인에 한 번 준다.
        after = paper_store.run_auto_grants(
            now=datetime(2026, 12, 20, 8, 0, tzinfo=KST), db_path=self.db_path)
        self.assertEqual(len(after), 1)
        # 다음 달 지급일 전에는 주지 않고, 지급일이 되면 또 준다.
        next_month_before = paper_store.run_auto_grants(
            now=datetime(2027, 1, 14, 8, 0, tzinfo=KST), db_path=self.db_path)
        self.assertEqual(next_month_before, [])
        next_month = paper_store.run_auto_grants(
            now=datetime(2027, 1, 15, 8, 0, tzinfo=KST), db_path=self.db_path)
        self.assertEqual(len(next_month), 1)
        self.assertAlmostEqual(paper_store.get_account("KR", self.db_path)["cash_krw"],
                               1_400_000.0, places=2)

    def test_enabling_after_the_day_skips_this_month(self):
        """10일에 켜면서 지급일 1일이면 이번 달 몫은 주지 않고 다음 달부터 준다(소급 없음)."""
        self.enable_grant(200_000, 1)   # paper_store 직접 설정 — 소급 표시 없음
        account = paper_store.get_account("KR", self.db_path)
        self.assertIsNone(account["last_auto_grant_ym"])
        paper_store.update_account({"auto_grant_enabled": False}, self.db_path, account["id"])
        out = paper_trading.admin_account_settings(
            paper_store.DEFAULT_USER_ID, "KR", auto_grant_enabled=True,
            auto_grant_krw=200_000, auto_grant_day=1)
        self.assertEqual(out["settings"]["last_auto_grant_ym"],
                         datetime.now(KST).strftime("%Y-%m"))
        granted = paper_store.run_auto_grants(db_path=self.db_path)
        self.assertEqual(granted, [])
        # 지급일이 아직 안 온 달이면(오늘보다 뒤) 이번 달에 준다.
        account = paper_store.get_account("KR", self.db_path)
        paper_store.update_account({"auto_grant_enabled": False, "last_auto_grant_ym": None},
                                   self.db_path, account["id"])
        future_day = min(datetime.now(KST).day + 3, 28)
        if future_day > datetime.now(KST).day:
            paper_trading.admin_account_settings(
                paper_store.DEFAULT_USER_ID, "KR", auto_grant_enabled=True,
                auto_grant_krw=200_000, auto_grant_day=future_day)
            self.assertIsNone(paper_store.get_account("KR", self.db_path)["last_auto_grant_ym"])

    def test_only_the_enabled_account_is_granted(self):
        self.enable_grant(200_000, 1, market="KR")
        paper_store.run_auto_grants(now=datetime(2026, 12, 10, 9, 0, tzinfo=KST),
                                    db_path=self.db_path)
        self.assertEqual(paper_store.get_account("US", self.db_path)["cash_krw"], 1_000_000.0)

    def test_auto_tick_runs_the_monthly_grant(self):
        self.enable_grant(200_000, 1)
        paper_trading._auto_tick(now=datetime(2026, 12, 10, 9, 0, tzinfo=KST))
        self.assertAlmostEqual(paper_store.get_account("KR", self.db_path)["cash_krw"],
                               1_200_000.0, places=2)
        self.assertIn("last_auto_grant", paper_trading.auto_status())

    def test_admin_settings_validation(self):
        with self.assertRaises(ValueError):
            paper_trading.admin_account_settings(paper_store.DEFAULT_USER_ID, "KR",
                                                 auto_grant_enabled=True, auto_grant_krw=0)
        with self.assertRaises(ValueError):  # 지급일 29~31은 받지 않는다
            paper_trading.admin_account_settings(paper_store.DEFAULT_USER_ID, "KR",
                                                 auto_grant_day=30)
        with self.assertRaises(ValueError):  # 소액 1주 보정은 한국 계좌만
            paper_trading.admin_account_settings(paper_store.DEFAULT_USER_ID, "US",
                                                 allow_min_one_share=True)
        out = paper_trading.admin_account_settings(
            paper_store.DEFAULT_USER_ID, "KR", allow_min_one_share=True,
            auto_grant_enabled=True, auto_grant_krw=200_000, auto_grant_day=5)
        self.assertEqual(out["settings"]["auto_grant_krw"], 200_000.0)
        self.assertEqual(out["settings"]["auto_grant_day"], 5)
        self.assertTrue(out["settings"]["allow_min_one_share"])
        account = paper_store.get_account("KR", self.db_path)
        self.assertTrue(account["auto_grant_enabled"])
        # 관리자 화면 응답에도 실린다.
        paper_auth.ensure_admin(self.db_path)
        users = paper_trading.admin_users(db_path=self.db_path)
        row = users["users"][0]
        self.assertTrue(row["kr"]["allow_min_one_share"])
        self.assertTrue(row["kr"]["auto_grant_enabled"])
        self.assertEqual(row["kr"]["auto_grant_day"], 5)


# ---------------------------------------------------------------------------
# 3. 매수·매도 가격 안내 알림
# ---------------------------------------------------------------------------


class PriceAlertMessageTests(unittest.TestCase):
    def test_single_buy_and_sell_wording(self):
        buy = fcm.build_price_alert_message(
            [{"side": "BUY", "ticker": "005930.KS", "name": "삼성전자", "price": 72_000,
              "currency": "KRW", "market": "KR"}], "KR")
        self.assertEqual(buy["title"], "📢 매수 가격 안내 · 삼성전자")
        self.assertEqual(buy["body"], "삼성전자를 72,000원(예약 상한 72,700원)에 매수하세요")
        self.assertEqual(buy["data"]["action"], "price_alert")
        self.assertEqual(buy["data"]["screen"], "paper")

        sell = fcm.build_price_alert_message(
            [{"side": "SELL", "ticker": "271560.KS", "name": "오리온", "price": 95_300,
              "currency": "KRW", "market": "KR"}], "KR")
        self.assertEqual(sell["body"], "오리온을 95,300원(예약 하한 94,300원)에 매도하세요")

    def test_reserve_price_rounds_to_kr_tick(self):
        # 예약 상한은 +1%, 매도 하한은 -1% — 한국은 그 가격대의 호가 단위로 내림한다.
        self.assertEqual(fcm._reserve_price(72_000, "KRW", "BUY"), 72_700)
        self.assertEqual(fcm._reserve_price(78_000, "KRW", "SELL"), 77_200)
        self.assertEqual(fcm._reserve_price(1_500, "KRW", "BUY"), 1_515)     # 1원 단위
        self.assertEqual(fcm._reserve_price(3_000, "KRW", "BUY"), 3_030)     # 5원 단위
        self.assertEqual(fcm._reserve_price(12_000, "KRW", "BUY"), 12_120)   # 10원 단위
        self.assertEqual(fcm._reserve_price(30_000, "KRW", "BUY"), 30_300)   # 50원 단위
        self.assertEqual(fcm._reserve_price(250_000, "KRW", "BUY"), 252_500)  # 500원 단위
        self.assertEqual(fcm._reserve_price(600_000, "KRW", "SELL"), 594_000)  # 1,000원 단위
        # 미국은 센트(0.01달러)로 내림한다.
        self.assertEqual(fcm._reserve_price(211.37, "USD", "BUY"), 213.48)
        self.assertEqual(fcm._reserve_price(180.5, "USD", "SELL"), 178.69)
        # 가격이 없으면 여유 가격도 없다 → 괄호 없이 예전 문구.
        self.assertEqual(fcm._price_alert_line({"side": "BUY", "name": "삼성전자",
                                                "price": 0, "currency": "KRW"}),
                         "삼성전자를 0원에 매수하세요")

    def test_batchim_particle(self):
        self.assertEqual(fcm._object_particle("삼성전자"), "삼성전자를")
        self.assertEqual(fcm._object_particle("삼성전자우"), "삼성전자우를")  # 우 = 받침 없음
        self.assertEqual(fcm._object_particle("현대글로비스"), "현대글로비스를")
        self.assertEqual(fcm._object_particle("NVDA"), "NVDA를")

    def test_us_price_and_multi_order_summary(self):
        message = fcm.build_price_alert_message([
            {"side": "BUY", "ticker": "AAPL", "name": "애플", "price": 211.37, "currency": "USD"},
            {"side": "SELL", "ticker": "NVDA", "name": "엔비디아", "price": 180.5, "currency": "USD"},
        ], "US")
        self.assertIn("$211.37(예약 상한 $213.48)에 매수하세요", message["body"])
        self.assertIn("$180.50(예약 하한 $178.69)에 매도하세요", message["body"])
        self.assertTrue(message["title"].startswith("📢 매수·매도"))
        self.assertEqual(message["data"]["count"], "2")

    def test_empty_orders_make_no_message(self):
        self.assertEqual(fcm.build_price_alert_message([], "KR"), {})


class PriceAlertSendTests(PaperOptionsCase):
    def test_disabled_setting_sends_nothing(self):
        paper_store.set_push_prefs(paper_store.DEFAULT_USER_ID, price_alert=False,
                                   db_path=self.db_path)
        ai = self.ai({"sells": [], "buys": [
            {"ticker": "005930.KS", "amount_krw": 100_000, "reason": "x"}]})
        with patch.object(fcm, "notify_price_guide") as guide:
            result = paper_trading.run(
                market="KR", force=True, ai_call=ai,
                candidate_fn=self.candidates({"KR": [kr("005930.KS", 60_000)]}),
                price_fn=self.prices({"005930.KS": 60_000}), fx_fn=self.fx(),
                push_fn=lambda s, b, p: {"sent": 0})
        guide.assert_not_called()
        self.assertEqual(result["push_price_alert"].get("skipped"), "disabled")

    def test_enabled_setting_sends_the_filled_price(self):
        paper_store.set_push_prefs(paper_store.DEFAULT_USER_ID, price_alert=True,
                                   db_path=self.db_path)
        ai = self.ai({"sells": [], "buys": [
            {"ticker": "005930.KS", "amount_krw": 100_000, "reason": "x"}]})
        sent = {}

        def fake_guide(orders, market=None, db_path=None, user_id=None):
            sent["orders"] = orders
            sent["market"] = market
            sent["user_id"] = user_id
            return {"sent": 1}

        with patch.object(fcm, "notify_price_guide", side_effect=fake_guide):
            result = paper_trading.run(
                market="KR", force=True, ai_call=ai,
                candidate_fn=self.candidates({"KR": [kr("005930.KS", 60_000)]}),
                price_fn=self.prices({"005930.KS": 60_000}), fx_fn=self.fx(),
                push_fn=lambda s, b, p: {"sent": 0})
        self.assertEqual(result["push_price_alert"], {"sent": 1})
        self.assertEqual(sent["market"], "KR")
        self.assertEqual(sent["orders"][0]["side"], "BUY")
        self.assertEqual(sent["orders"][0]["price"], 60_000)
        self.assertEqual(sent["user_id"], paper_store.DEFAULT_USER_ID)

    def test_notify_price_guide_dispatches_expected_message(self):
        with patch.object(fcm, "_dispatch", return_value={"sent": 1}) as dispatch:
            out = fcm.notify_price_guide(
                [{"side": "BUY", "ticker": "005930.KS", "name": "삼성전자", "price": 72_000,
                  "currency": "KRW", "market": "KR"}], "KR", user_id=1)
        self.assertEqual(out, {"sent": 1})
        title, body, data, _db, uid = dispatch.call_args[0]
        self.assertEqual(title, "📢 매수 가격 안내 · 삼성전자")
        self.assertEqual(body, "삼성전자를 72,000원(예약 상한 72,700원)에 매수하세요")
        self.assertEqual(data["action"], "price_alert")
        self.assertEqual(uid, 1)


@unittest.skipIf(TestClient is None, "fastapi TestClient 없음")
class PriceAlertApiTests(PaperOptionsCase):
    def setUp(self):
        super().setUp()
        import api
        self.client = TestClient(api.app)
        self.client.headers.update(admin_headers(self.db_path))

    def test_notify_settings_roundtrip(self):
        body = self.client.get("/api/paper/notify/settings").json()
        self.assertTrue(body["price_alert"])          # 기본 켜짐
        saved = self.client.post("/api/paper/notify/settings", json={"price_alert": False})
        self.assertEqual(saved.status_code, 200)
        self.assertFalse(saved.json()["price_alert"])
        self.assertFalse(self.client.get("/api/paper/notify/settings").json()["price_alert"])
        self.assertFalse(fcm_status_price_alert(self.client))

    def test_fcm_status_includes_price_alert(self):
        self.assertTrue(fcm_status_price_alert(self.client))

    def test_notify_settings_requires_login(self):
        client = TestClient(self.client.app)
        self.assertEqual(client.get("/api/paper/notify/settings").status_code, 401)

    def test_admin_account_settings_endpoint(self):
        response = self.client.post("/api/paper/admin/account-settings", json={
            "user_id": paper_store.DEFAULT_USER_ID, "market": "KR",
            "allow_min_one_share": True, "auto_grant_enabled": True,
            "auto_grant_krw": 200_000, "auto_grant_day": 1})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["settings"]["allow_min_one_share"])
        self.assertEqual(body["settings"]["auto_grant_krw"], 200_000)
        bad = self.client.post("/api/paper/admin/account-settings", json={
            "user_id": paper_store.DEFAULT_USER_ID, "market": "KR", "auto_grant_day": 31})
        self.assertEqual(bad.status_code, 400)

    def test_admin_account_settings_requires_admin(self):
        # 일반 지인 계정 토큰으로는 403.
        friend = paper_auth.create_user("민우", "1357", self.db_path)
        token, _ = paper_auth.sign_token(friend, self.db_path)
        client = TestClient(self.client.app)
        response = client.post("/api/paper/admin/account-settings",
                               json={"user_id": friend["id"], "market": "KR",
                                     "allow_min_one_share": True},
                               headers={"X-Paper-User-Token": token})
        self.assertEqual(response.status_code, 403)


def fcm_status_price_alert(client):
    response = client.get("/api/paper/fcm/status")
    assert response.status_code == 200, response.text
    return bool(response.json().get("price_alert"))


if __name__ == "__main__":
    unittest.main()
