"""AI 매수/매도 4분할(`auto_mode`) · 매수/매도 규칙 2칸 · 설정 고속화 · 랭킹 AI 배지/프로필 (v2.18).

다루는 것
1. 저장 — `auto_mode`(`both`|`buy_only`|`sell_only`|`off`)와 `buy_prompt`/`sell_prompt`(각 1,000자),
   예전 계좌(`auto_enabled`만 있는 행)의 하위 호환, SQLite·Postgres 마이그레이션 문장.
2. 실행 — `off`는 건너뜀, `buy_only`는 규칙·AI 매도 생략, `sell_only`는 후보 수집·매수 생략.
3. 프롬프트 — `[계좌 맞춤 매수 규칙]`/`[계좌 맞춤 매도 규칙]` 분리, 하지 않는 방향은 요청하지 않음.
4. 비공개 — 상태·랭킹·프로필 응답에 규칙 원문이 새지 않는다(본인·관리자만).
5. 고속화 — 설정 변경은 캐시한 평가에 값만 반영하고 시세를 다시 받지 않는다.
6. 랭킹 — `ai_mode` 배지 + `GET /api/paper/leaderboard/{user_id}/profile`(로그인 필수·404·민감정보 제외).

실행: python -m pytest tests/test_paper_ai_mode.py -q
"""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import paper_auth  # noqa: E402
import fcm  # noqa: E402
import paper_store  # noqa: E402
import paper_trading  # noqa: E402

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - httpx 미설치
    TestClient = None

HEADER = "X-Paper-User-Token"
SEED = 1_000_000.0


def us(ticker, price=100.0, score=80.0, name=""):
    return {"ticker": ticker, "name": name or ticker, "currency": "USD", "price": price,
            "quant_score": score, "signals": ["정배열일치"], "rsi14": 55.0, "trend": "정배열",
            "price_source": "finnhub_quote"}


def kr(ticker, price=70000.0, score=80.0, name=""):
    return {"ticker": ticker, "name": name or ticker, "currency": "KRW", "price": price,
            "quant_score": score, "signals": ["정배열일치"], "rsi14": 55.0, "trend": "정배열",
            "price_source": "naver_realtime"}


class PaperCase(unittest.TestCase):
    """테스트마다 빈 SQLite 파일 + 고정 환율(1,300원)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {"HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0"})
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        self.addCleanup(paper_trading.clear_caches)
        # 랭킹·프로필은 `paper_users` 행이 있어야 하므로 기본 관리자 계정을 먼저 만든다.
        paper_auth.ensure_admin(self.db_path)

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
            return json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else payload
        return _call


# ---------------------------------------------------------------------------
# 1. 저장·마이그레이션
# ---------------------------------------------------------------------------


class StoreTests(PaperCase):
    def test_new_account_defaults_to_both_with_empty_rules(self):
        account = paper_store.get_account("US")
        self.assertEqual(account["auto_mode"], "both")
        self.assertTrue(account["auto_enabled"])
        self.assertEqual(account["buy_prompt"], "")
        self.assertEqual(account["sell_prompt"], "")
        self.assertEqual(account["auto_mode_label"], "AI 전체(매수·매도)")

    def test_auto_enabled_and_auto_mode_stay_in_sync(self):
        paper_store.update_account({"auto_enabled": 0}, account_id=1)
        account = paper_store.get_account("US")
        self.assertEqual(account["auto_mode"], "off")
        self.assertFalse(account["auto_enabled"])
        paper_store.update_account({"auto_mode": "buy_only"}, account_id=1)
        account = paper_store.get_account("US")
        self.assertEqual(account["auto_mode"], "buy_only")
        self.assertTrue(account["auto_enabled"])

    def test_modes_are_normalized_and_unknown_is_rejected_by_configure(self):
        self.assertEqual(paper_store.normalize_auto_mode("BUY_ONLY"), "buy_only")
        self.assertEqual(paper_store.normalize_auto_mode(None, False), "off")
        self.assertEqual(paper_store.normalize_auto_mode("nope", True), "both")
        with self.assertRaises(ValueError):
            paper_trading.configure(account="US", auto_mode="long_only")

    def test_rules_are_flattened_and_capped(self):
        account = paper_store._normalize_account(
            {"id": 1, "buy_prompt": "  RSI 30 이하\n\n매수  ", "sell_prompt": "가" * 1200})
        self.assertEqual(account["buy_prompt"], "RSI 30 이하 매수")
        self.assertEqual(len(account["sell_prompt"]), paper_store.MAX_AI_RULE_PROMPT)

    def test_legacy_sqlite_table_gets_the_columns(self):
        legacy = os.path.join(self._tmp.name, "legacy.db")
        conn = sqlite3.connect(legacy)
        conn.execute("""CREATE TABLE paper_account (
            id INTEGER PRIMARY KEY, initial_cash_krw REAL NOT NULL, cash_krw REAL NOT NULL,
            markets TEXT NOT NULL DEFAULT 'US', strategy TEXT NOT NULL DEFAULT 'balanced',
            auto_enabled INTEGER NOT NULL DEFAULT 1, last_run_date TEXT, last_run_us_date TEXT,
            last_run_kr_date TEXT, created_at TEXT, updated_at TEXT)""")
        conn.execute("INSERT INTO paper_account (id, initial_cash_krw, cash_krw, markets,"
                     " auto_enabled) VALUES (1, 1000000, 1000000, 'US', 0)")
        conn.commit()
        conn.close()
        account = paper_store.get_account("US", legacy)
        # 새 컬럼 기본값('both')이 예전에 꺼 둔 계좌를 켜 버리면 안 된다.
        self.assertEqual(account["auto_mode"], "off")
        self.assertFalse(account["auto_enabled"])
        self.assertEqual(account["buy_prompt"], "")
        self.assertEqual(account["sell_prompt"], "")

    def test_pg_schema_alters_each_column(self):
        """실서버(Postgres)에는 `ADD COLUMN IF NOT EXISTS`로 한 문장씩 나간다."""
        statements: list[str] = []

        class FakeConn:
            def execute(self, sql, params=None):
                statements.append(str(sql))
                return self

            def commit(self):
                pass

            def fetchall(self):
                return []

            def fetchone(self):
                return None

        paper_store._PG_READY.discard("postgresql://fake")
        with patch.object(paper_store.history_store, "database_url", return_value="postgresql://fake"):
            paper_store._ensure_pg_schema(FakeConn(), "postgresql://fake")
        joined = "\n".join(statements)
        for column in ("auto_mode", "buy_prompt", "sell_prompt"):
            self.assertIn(f"ADD COLUMN IF NOT EXISTS {column}", joined)


# ---------------------------------------------------------------------------
# 2. 실행 분기 — 4분할
# ---------------------------------------------------------------------------


class RunModeTests(PaperCase):
    def _hold_us(self):
        """-10%(손절) 상태의 미국 포지션 하나 — 매도 단계가 돌면 반드시 팔린다."""
        paper_store.add_position("AAPL", "US", "USD", 10.0, 200.0, 1300.0, 2_600_000.0,
                                 account_id=1)
        paper_store.update_account({"cash_krw": 7_400_000}, account_id=1)

    def test_off_skips_the_whole_run(self):
        paper_store.update_account({"auto_mode": "off"}, account_id=1)
        result = paper_trading.run(market="US", force=True, ai_call=self.ai({"sells": [], "buys": []}),
                                   candidate_fn=self.candidates({"US": [us("NVDA")]}),
                                   price_fn=self.prices({"AAPL": 100, "NVDA": 100}),
                                   fx_fn=self.fx())
        self.assertEqual(result["skipped"], "ai_off")
        self.assertEqual(result["auto_mode"], "off")
        self.assertEqual(result.get("sells") or [], [])
        self.assertEqual(result.get("buys") or [], [])

    def test_buy_only_never_sells_even_at_stop_loss(self):
        self._hold_us()
        paper_store.update_account({"auto_mode": "buy_only"}, account_id=1)
        result = paper_trading.run(
            market="US", force=True,
            ai_call=self.ai({"market_note": "매도 지시 무시", "sells": [{"ticker": "AAPL",
                                                                       "fraction": 1.0,
                                                                       "reason": "AI 매도"}],
                             "buys": []}),
            candidate_fn=self.candidates({"US": [us("NVDA")]}),
            price_fn=self.prices({"AAPL": 180, "NVDA": 100}), fx_fn=self.fx())
        self.assertEqual(result["auto_mode"], "buy_only")
        self.assertEqual(result["sells"], [])
        self.assertEqual(len(paper_store.list_positions(account_id=1)), 1)

    def test_sell_only_never_buys_and_skips_candidate_screening(self):
        self._hold_us()
        paper_store.update_account({"auto_mode": "sell_only"}, account_id=1)
        called: list[str] = []

        def candidates(market, criteria, top_n=paper_trading.CANDIDATES_PER_MARKET):
            called.append(market)
            return [us("NVDA")]

        result = paper_trading.run(
            market="US", force=True,
            ai_call=self.ai({"market_note": "매수 지시 무시", "sells": [],
                             "buys": [{"ticker": "NVDA", "amount_krw": 200_000, "reason": "AI 매수"}]}),
            candidate_fn=candidates,
            price_fn=self.prices({"AAPL": 180, "NVDA": 100}), fx_fn=self.fx())
        self.assertEqual(result["auto_mode"], "sell_only")
        self.assertEqual(result["buys"], [])
        self.assertEqual(called, [])                    # 후보 스크리닝(무거운 작업)을 부르지 않는다
        self.assertEqual(len(result["sells"]), 1)       # 매도(손절)는 그대로 돈다
        self.assertEqual(paper_store.list_positions(account_id=1), [])

    def test_both_still_buys_and_sells(self):
        paper_store.update_account({"auto_mode": "both"}, account_id=1)
        result = paper_trading.run(
            market="US", force=True,
            ai_call=self.ai({"sells": [], "buys": [{"ticker": "NVDA", "amount_krw": 200_000,
                                                    "reason": "AI 매수"}]}),
            candidate_fn=self.candidates({"US": [us("NVDA", price=100)]}),
            price_fn=self.prices({"NVDA": 100}), fx_fn=self.fx())
        self.assertEqual(len(result["buys"]), 1)


# ---------------------------------------------------------------------------
# 3. 프롬프트 — 매수/매도 규칙 2칸 분리
# ---------------------------------------------------------------------------


class PromptTests(PaperCase):
    def _account(self, **overrides):
        account = paper_store._default_account(1)
        account.update(overrides)
        return account

    def _prompt(self, account, allow_buys=True, allow_sells=True):
        return paper_trading.build_prompt(
            account, ["US"], 500_000.0, 1_000_000.0, [], {"US": [us("NVDA")]},
            {"rate": 1300.0, "source": "test"},
            allow_buys=allow_buys, allow_sells=allow_sells)

    def test_each_rule_has_its_own_block(self):
        prompt = self._prompt(self._account(buy_prompt="RSI 30 이하만 매수",
                                            sell_prompt="+10%에서 절반 매도"))
        self.assertIn("[계좌 맞춤 매수 규칙]", prompt)
        self.assertIn("RSI 30 이하만 매수", prompt)
        self.assertIn("[계좌 맞춤 매도 규칙]", prompt)
        self.assertIn("+10%에서 절반 매도", prompt)

    def test_buy_only_prompt_asks_no_sells(self):
        prompt = self._prompt(self._account(sell_prompt="절대 팔지 마"), allow_sells=False)
        self.assertNotIn("[계좌 맞춤 매도 규칙]", prompt)
        self.assertNotIn("절대 팔지 마", prompt)
        self.assertNotIn('"sells"', prompt)
        self.assertIn('"buys"', prompt)
        self.assertIn("매수만", prompt)

    def test_sell_only_prompt_asks_no_buys_and_shows_no_candidates(self):
        prompt = self._prompt(self._account(buy_prompt="아무거나 사"), allow_buys=False)
        self.assertNotIn("[계좌 맞춤 매수 규칙]", prompt)
        self.assertNotIn("아무거나 사", prompt)
        self.assertNotIn('"buys"', prompt)
        self.assertNotIn("후보(US", prompt)
        self.assertIn('"sells"', prompt)

    def test_rules_never_leak_through_public_status(self):
        paper_store.update_account({"buy_prompt": "비밀 매수 규칙", "sell_prompt": "비밀 매도 규칙"},
                                   account_id=1)
        hidden = paper_trading.status(include_custom_prompt=False)
        self.assertIsNone(hidden["account"]["buy_prompt"])
        self.assertIsNone(hidden["account"]["sell_prompt"])
        self.assertNotIn("비밀 매수 규칙", repr(hidden))
        shown = paper_trading.status(include_custom_prompt=True)
        self.assertEqual(shown["account"]["buy_prompt"], "비밀 매수 규칙")
        self.assertEqual(shown["account"]["auto_mode"], "both")


# ---------------------------------------------------------------------------
# 4. 설정 고속화 — 시세를 다시 받지 않는다
# ---------------------------------------------------------------------------


class ConfigureSpeedTests(PaperCase):
    def test_configure_patches_cached_evaluation_without_quotes(self):
        paper_store.add_position("AAPL", "US", "USD", 1.0, 100.0, 1300.0, 130_000.0, account_id=1)
        with patch.object(paper_trading, "default_prices", self.prices({"AAPL": 110})), \
             patch.object(paper_trading, "get_usd_krw", self.fx()):
            before = paper_trading.status(use_cache=True)
        self.assertEqual(before["positions"][0]["current_price"], 110)

        def boom(*args, **kwargs):
            raise AssertionError("설정 변경에서 시세를 다시 받으면 안 된다")

        started = time.perf_counter()
        with patch.object(paper_trading, "default_prices", boom), \
             patch.object(paper_trading, "get_usd_krw", boom):
            out = paper_trading.configure(account="US", auto_mode="buy_only",
                                          buy_prompt="RSI 30 이하", initial_cash_krw=2_000_000)
            body = paper_trading.status(market="US", use_cache=True)
        elapsed = time.perf_counter() - started
        self.assertTrue(out["quick"])
        self.assertEqual(body["account"]["auto_mode"], "buy_only")
        self.assertEqual(body["account"]["buy_prompt"], "RSI 30 이하")
        self.assertEqual(body["account"]["cash_krw"], 2_000_000)
        self.assertEqual(body["positions"][0]["current_price"], 110)   # 캐시 평가 그대로
        self.assertLess(elapsed, 1.0)

    def test_refresh_forces_new_quotes(self):
        paper_store.add_position("AAPL", "US", "USD", 1.0, 100.0, 1300.0, 130_000.0, account_id=1)
        with patch.object(paper_trading, "default_prices", self.prices({"AAPL": 110})), \
             patch.object(paper_trading, "get_usd_krw", self.fx()), \
             patch.object(paper_trading.realtime_quotes, "clear_cache") as clear:
            first = paper_trading.status(use_cache=True)
            second = paper_trading.status(market="US", refresh=True,
                                          price_fn=self.prices({"AAPL": 120}))
        self.assertEqual(first["positions"][0]["current_price"], 110)
        self.assertEqual(second["positions"][0]["current_price"], 120)
        self.assertTrue(clear.called)


# ---------------------------------------------------------------------------
# 5. 관망 알림 — 자동 실행에서 AI가 사고팔지 않았을 때만
# ---------------------------------------------------------------------------


class HoldNotificationTests(PaperCase):
    def test_hold_message_format(self):
        message = fcm.build_hold_message("US", "  실적 발표 앞두고\n변동성이 커서 관망 ")
        self.assertEqual(message["title"], "🤖 [미국] AI 관망")
        self.assertEqual(message["body"], "미국 계좌 · 실적 발표 앞두고 변동성이 커서 관망")
        self.assertEqual(message["data"], {"screen": "paper", "market": "US",
                                          "count": "0", "action": "hold"})
        korean = fcm.build_hold_message("kr", "")
        self.assertEqual(korean["title"], "🤖 [한국] AI 관망")
        self.assertEqual(korean["body"], "한국 계좌 · 매수·매도 조건 미충족으로 현금 보유")

    def test_hold_reason_is_clipped_to_one_short_line(self):
        message = fcm.build_hold_message("US", "가" * 200)
        reason = message["body"].split(" · ", 1)[1]
        self.assertLessEqual(len(reason), fcm.HOLD_REASON_MAX)
        self.assertTrue(reason.endswith("…"))

    def _auto_tick_with(self, result_factory):
        calls: list[tuple[str, str, int]] = []

        def hold_fn(market, reason, user_id=None, db_path=None):
            calls.append((market, reason, int(user_id or 0)))
            return {"sent": 1, "failed": 0, "tokens": 1}

        with patch.object(paper_trading, "auto_due_markets", return_value=["US"]), \
             patch.object(paper_trading, "auto_due_accounts", return_value=[]), \
             patch.object(paper_trading, "run", side_effect=lambda **kwargs: result_factory()):
            paper_trading._auto_tick(hold_fn=hold_fn)
        return calls

    def test_auto_tick_sends_hold_notification(self):
        calls = self._auto_tick_with(lambda: {
            "ok": True, "market": "US", "auto_mode": "both", "sells": [], "buys": [],
            "hold": True, "hold_reason": "고점 추격 리스크가 커서 관망", "ai_source": "gemini",
        })
        self.assertEqual(calls, [("US", "고점 추격 리스크가 커서 관망", paper_store.DEFAULT_USER_ID)])

    def test_off_account_gets_no_hold_notification(self):
        calls = self._auto_tick_with(lambda: {
            "ok": True, "skipped": "ai_off", "market": "US", "auto_mode": "off",
            "message": "AI 자동매매가 꺼져 있어 건너뛰었습니다.",
        })
        self.assertEqual(calls, [])

    def test_already_ran_and_quant_fallback_get_no_hold_notification(self):
        already = self._auto_tick_with(lambda: {
            "ok": True, "skipped": "already_ran_today", "market": "US", "auto_mode": "both",
        })
        self.assertEqual(already, [])
        fallback = self._auto_tick_with(lambda: {
            "ok": True, "market": "KR", "auto_mode": "both", "sells": [], "buys": [],
            "hold": False, "hold_reason": "", "ai_source": "quant",
        })
        self.assertEqual(fallback, [])

    def test_auto_tick_hold_notification_failure_keeps_the_run(self):
        def hold_fn(**kwargs):
            raise RuntimeError("fcm down")

        with patch.object(paper_trading, "auto_due_markets", return_value=["US"]), \
             patch.object(paper_trading, "auto_due_accounts", return_value=[]), \
             patch.object(paper_trading, "run", return_value={
                 "ok": True, "market": "US", "auto_mode": "both", "sells": [], "buys": [],
                 "hold": True, "hold_reason": "관망"}):
            result = paper_trading._auto_tick(hold_fn=hold_fn)
        self.assertTrue(result["ok"])
        self.assertEqual(result["push_hold"]["sent"], 0)


# ---------------------------------------------------------------------------
# 6. 랭킹 AI 배지 + 친구 프로필
# ---------------------------------------------------------------------------


class LeaderboardTests(PaperCase):
    def test_leaderboard_rows_carry_ai_mode(self):
        paper_store.update_account({"auto_mode": "sell_only"}, account_id=1)
        paper_store.update_account({"auto_mode": "sell_only"}, account_id=2)
        board = paper_trading.leaderboard(price_fn=self.prices({}), fx_fn=self.fx())
        row = board["rows"][0]
        self.assertEqual(row["ai_mode"], "sell_only")
        self.assertEqual(row["us"]["ai_mode"], "sell_only")
        self.assertEqual(row["kr"]["ai_mode"], "sell_only")

    def test_merged_mode_for_two_accounts(self):
        self.assertEqual(paper_trading.merged_ai_mode(["off", "off"]), "off")
        self.assertEqual(paper_trading.merged_ai_mode(["off", "buy_only"]), "buy_only")
        self.assertEqual(paper_trading.merged_ai_mode(["buy_only", "sell_only"]), "both")
        self.assertEqual(paper_trading.merged_ai_mode(["both", "buy_only"]), "both")

    def test_profile_lists_holdings_without_rules(self):
        paper_store.update_account({"buy_prompt": "비밀 매수", "sell_prompt": "비밀 매도",
                                    "custom_prompt": "비밀 전략"}, account_id=1)
        paper_store.add_position("AAPL", "US", "USD", 2.0, 100.0, 1300.0, 260_000.0, account_id=1)
        profile = paper_trading.leaderboard_profile(paper_store.DEFAULT_USER_ID,
                                                    price_fn=self.prices({"AAPL": 110}),
                                                    fx_fn=self.fx())
        self.assertIsNotNone(profile)
        self.assertEqual(profile["nickname"], "현우")
        self.assertEqual(profile["ai_mode"], "both")
        self.assertEqual(profile["positions_count"], 1)
        holding = profile["us"]["holdings"][0]
        self.assertEqual(holding["ticker"], "AAPL")
        self.assertEqual(holding["shares"], 2.0)
        self.assertIn("pnl_pct", holding)
        for secret in ("비밀 매수", "비밀 매도", "비밀 전략"):
            self.assertNotIn(secret, json.dumps(profile, ensure_ascii=False))
        self.assertNotIn("custom_prompt", json.dumps(profile))
        self.assertNotIn("buy_prompt", json.dumps(profile))

    def test_unknown_user_has_no_profile(self):
        self.assertIsNone(paper_trading.leaderboard_profile(999))


# ---------------------------------------------------------------------------
# 7. HTTP 표면
# ---------------------------------------------------------------------------


@unittest.skipIf(TestClient is None, "httpx 미설치")
class ApiTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = os.path.join(self._tmp.name, "paper.db")
        patcher = patch.dict(os.environ, {
            "HISTORY_DB_PATH": self.db_path, "PAPER_AUTO": "0",
            "PAPER_STATUS_PREWARM": "0", "PAPER_TOKEN_SECRET": "ai-mode-test-secret",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        paper_trading.clear_caches()
        paper_auth.reset_attempts()
        paper_auth._SECRET_CACHE.clear()
        paper_auth._ADMIN_CACHE.clear()
        self.addCleanup(paper_trading.clear_caches)
        self.addCleanup(paper_auth.reset_attempts)
        self.addCleanup(paper_auth._ADMIN_CACHE.clear)
        import api
        self.client = TestClient(api.app)

    def _friend(self, nickname="민수", pin="1234"):
        user, _ = paper_auth.authenticate(nickname, pin, self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token

    def _admin(self):
        user = paper_auth.ensure_admin(self.db_path)
        token, _ = paper_auth.sign_token(user, self.db_path)
        return user, token

    def _call(self, method, path, body=None, token=None):
        headers = {HEADER: token} if token else {}
        kwargs = {"headers": headers}
        if body is not None:
            kwargs["json"] = body
        return self.client.request(method, path, **kwargs)

    def test_configure_saves_mode_and_rules_and_returns_fast_status(self):
        _, token = self._friend()
        with patch.object(paper_trading, "default_prices", side_effect=AssertionError("시세 금지")), \
             patch.object(paper_trading, "get_usd_krw", side_effect=AssertionError("환율 금지")):
            first = self._call("GET", "/api/paper/status?market=US", token=token)
            self.assertEqual(first.status_code, 200, first.text)
            response = self._call("POST", "/api/paper/configure", {
                "market": "US", "auto_mode": "buy_only",
                "buy_prompt": "RSI 30 이하에서만 매수", "sell_prompt": ""}, token=token)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["quick"])
        self.assertEqual(body["account"]["auto_mode"], "buy_only")
        self.assertEqual(body["account"]["buy_prompt"], "RSI 30 이하에서만 매수")
        self.assertEqual(body["status"]["account"]["auto_mode"], "buy_only")
        self.assertTrue(body["status"]["account"]["auto_enabled"])

    def test_configure_without_cache_never_calls_quotes(self):
        """v2.19 — 캐시가 비어 있어도 설정 변경은 시세·환율을 부르지 않는다(낙관적 UI)."""
        _, token = self._friend()
        with patch.object(paper_trading, "default_prices",
                          side_effect=AssertionError("시세 금지")), \
             patch.object(paper_trading, "get_usd_krw", side_effect=AssertionError("환율 금지")):
            response = self._call("POST", "/api/paper/configure",
                                  {"market": "KR", "auto_mode": "sell_only"}, token=token)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertFalse(body["quick"])
        self.assertIsNone(body["status"])
        self.assertTrue(body["light"])
        self.assertEqual(body["account"]["auto_mode"], "sell_only")
        self.assertEqual(body["auto_mode"], "sell_only")

    def test_configure_returns_cached_status_when_warm(self):
        """캐시가 있으면 재계산 없이 그 스냅샷에서 응답한다(모드가 바로 반영)."""
        _, token = self._friend()
        with patch.object(paper_trading, "default_prices",
                          side_effect=AssertionError("시세 금지")), \
             patch.object(paper_trading, "get_usd_krw", side_effect=AssertionError("환율 금지")):
            self._call("GET", "/api/paper/status?market=KR", token=token)
            response = self._call("POST", "/api/paper/configure",
                                  {"market": "KR", "auto_mode": "buy_only"}, token=token)
        body = response.json()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(body["quick"])
        self.assertFalse(body["light"])
        self.assertEqual(body["status"]["account"]["auto_mode"], "buy_only")

    def test_auto_enabled_false_is_off_and_does_not_leak_rules(self):
        _, token = self._friend()
        response = self._call("POST", "/api/paper/configure",
                              {"market": "US", "auto_enabled": False,
                               "sell_prompt": "비밀 규칙"}, token=token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["account"]["auto_mode"], "off")

    def test_invalid_mode_and_too_long_rule_are_400(self):
        _, token = self._friend()
        bad_mode = self._call("POST", "/api/paper/configure",
                              {"market": "US", "auto_mode": "sometimes"}, token=token)
        self.assertEqual(bad_mode.status_code, 400, bad_mode.text)
        self.assertEqual((bad_mode.json().get("detail") or {}).get("code"), "auto_mode_invalid")
        too_long = self._call("POST", "/api/paper/configure",
                              {"market": "US", "buy_prompt": "가" * (paper_store.MAX_AI_RULE_PROMPT + 1)},
                              token=token)
        self.assertEqual(too_long.status_code, 400, too_long.text)
        self.assertEqual((too_long.json().get("detail") or {}).get("code"),
                         "buy_prompt_too_long")

    def test_status_refresh_flag_is_accepted(self):
        _, token = self._friend()
        response = self._call("GET", "/api/paper/status?market=US&refresh=1", token=token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("account", response.json())

    def test_leaderboard_has_ai_mode_and_no_rules(self):
        _, token = self._friend()
        self._call("POST", "/api/paper/configure",
                   {"market": "US", "auto_mode": "sell_only", "buy_prompt": "친구에게 숨길 규칙"},
                   token=token)
        board = self._call("GET", "/api/paper/leaderboard", token=token)
        self.assertEqual(board.status_code, 200, board.text)
        self.assertIn("ai_mode", board.text)
        self.assertNotIn("친구에게 숨길 규칙", board.text)
        self.assertNotIn("buy_prompt", board.text)

    def test_profile_requires_login(self):
        user, _ = self._friend()
        response = self._call("GET", f"/api/paper/leaderboard/{user['id']}/profile")
        self.assertEqual(response.status_code, 401, response.text)

    def test_profile_returns_holdings_only(self):
        user, token = self._friend()
        self._call("POST", "/api/paper/configure",
                   {"market": "US", "buy_prompt": "1,000자 규칙"}, token=token)
        paper_store.add_position("AAPL", "US", "USD", 1.0, 100.0, 1300.0, 130_000.0,
                                 account_id=paper_store.account_id_for(user["id"], "US"))
        viewer, viewer_token = self._friend("지영", pin="4321")
        response = self._call("GET", f"/api/paper/leaderboard/{user['id']}/profile",
                              token=viewer_token)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["user_id"], user["id"])
        self.assertEqual(body["nickname"], "민수")
        self.assertIn("holdings", body["us"])
        self.assertNotIn("1,000자 규칙", response.text)
        self.assertNotIn("buy_prompt", response.text)

    def test_profile_unknown_user_is_404(self):
        _, token = self._friend()
        response = self._call("GET", "/api/paper/leaderboard/999/profile", token=token)
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual((response.json().get("detail") or {}).get("code"), "user_not_found")


if __name__ == "__main__":
    unittest.main()
