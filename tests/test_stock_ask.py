"""🔍 주식 질문(`POST /api/stock/ask`) 테스트.

검증 대상
---------
1. 티커 해석 — 정적 이름·별칭(네트워크 0회), 네이버 → Yahoo → Gemini 추정 순서, 6자리 코드
2. 카드 조립 — 현재가·등락률·지지/저항·지표·재무·정량 점수가 실제 지표 행에서 나온다
3. AI 판단 — 정상 JSON, 코드펜스·잡문, 잘못된 action/score 정규화, 실패·쓰레기 응답 → 정량 폴백
4. 캐시 — 같은 (티커, 질문)은 AI를 한 번만 부른다
5. HTTP 표면 — 400(빈 질문)·404(종목 못 찾음)·200(폴백 포함), rate limit 버킷 분리
6. 500 방지 — 시세·AI 예외가 나도 200 폴백 카드

실행: python -m unittest discover -s tests -v  (또는 pytest tests/test_stock_ask.py -q)
"""
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import stock_ask  # noqa: E402

try:  # TestClient는 httpx에 의존한다.
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover - httpx 미설치 환경
    TestClient = None


def metrics_row(**overrides) -> dict:
    """`stock_tools.get_stock_metrics`가 주는 실제 행과 같은 모양(필요한 키만)."""
    row = {
        "ticker": "005930.KS",
        "name": "삼성전자",
        "currency": "KRW",
        "price": 65400.0,
        "ma20": 63000.0,
        "ma60": 66000.0,
        "rsi14": 55.1,
        "trend": "횡보/혼조",
        "macd": 120.5,
        "macd_signal": 100.2,
        "macd_hist": 20.3,
        "macd_cross": "bullish",
        "bb_upper": 68000.0,
        "bb_lower": 60000.0,
        "bb_pct_b": 0.55,
        "volume_ratio": 1.12,
        "drawdown_from_high_pct": -12.4,
        "range_position_pct": 61.0,
        "trailing_pe": 14.8,
        "forward_pe": 11.2,
        "revenue_growth": 0.112,
        "operating_margins": 0.131,
        "debt_to_equity": 29.9,
        "pbr": 2.1,
        "eps": 31809.0,
        "dividend_yield": 3.09,
        "sector": "반도체와반도체장비",
        "industry_pe": 25.5,
        "financials_available": True,
        "price_source": "naver_realtime",
    }
    row.update(overrides)
    return row


GOOD_AI = json.dumps({
    "action": "매수",
    "score": 72,
    "summary": "RSI 55.1의 중립 구간이고 20일선 위에서 버티고 있어 분할 매수 구간입니다.",
    "reasons": ["20일선(63,000) 위 유지", "업종 PER 25.5 대비 14.8로 저평가"],
    "risks": ["60일선(66,000)이 아직 저항"],
}, ensure_ascii=False)


def reset_state():
    """테스트 사이에 새는 캐시를 지운다(모듈 전역)."""
    stock_ask.clear_cache()
    stock_ask._name_index_cache = None


class ResolveTests(unittest.TestCase):
    """티커 해석은 외부 호출 없이 되는 경로를 먼저 쓴다."""

    def setUp(self):
        reset_state()

    def test_korean_sentence_uses_static_name_without_network(self):
        with patch.object(stock_ask.naver_finance, "resolve_ticker",
                          side_effect=AssertionError("네이버를 부르면 안 된다")), \
                patch.object(stock_ask, "_yahoo_search",
                             side_effect=AssertionError("Yahoo를 부르면 안 된다")):
            rows = stock_ask.resolve("삼성전자 지금 사도 돼?")
        self.assertEqual(rows[0]["ticker"], "005930.KS")
        self.assertEqual(rows[0]["source"], "name")
        self.assertEqual(rows[0]["currency"], "KRW")

    def test_korean_transliteration_alias(self):
        rows = stock_ask.resolve("팔란티어 장기 보유 어때?")
        self.assertEqual(rows[0]["ticker"], "PLTR")

    def test_bare_us_ticker_passes_through_first(self):
        with patch.object(stock_ask, "_yahoo_search", return_value=[]):
            rows = stock_ask.resolve("SKHY")
        self.assertEqual(rows[0]["ticker"], "SKHY")
        self.assertEqual(rows[0]["source"], "ticker")

    def test_six_digit_code_tries_both_markets(self):
        with patch.object(stock_ask, "_yahoo_search", return_value=[]):
            rows = stock_ask.resolve("277810")
        self.assertEqual([row["ticker"] for row in rows[:2]], ["277810.KS", "277810.KQ"])

    def test_naver_resolution_for_unknown_korean_name(self):
        fake = {"ticker": "277810.KQ", "name": "레인보우로보틱스", "exchange": "KOSDAQ",
                "currency": "KRW", "source": "naver", "candidates": []}
        with patch.object(stock_ask.naver_finance, "resolve_ticker", return_value=fake), \
                patch.object(stock_ask, "_yahoo_search", return_value=[]):
            rows = stock_ask.resolve("레인보우로보틱스 어때?")
        self.assertEqual(rows[0]["ticker"], "277810.KQ")
        self.assertEqual(rows[0]["source"], "naver")

    def test_yahoo_search_used_when_noon_knows_the_name(self):
        found = [stock_ask._candidate("PLTR", "Palantir Technologies", "NYSE", "USD", "yahoo_search")]
        with patch.object(stock_ask.naver_finance, "resolve_ticker", return_value=None), \
                patch.object(stock_ask, "_yahoo_search", return_value=found) as search:
            rows = stock_ask.resolve("Palantir long term?")
        self.assertEqual(rows[0]["ticker"], "PLTR")
        self.assertTrue(search.called)

    def test_gemini_guess_when_rules_find_nothing(self):
        ai = lambda prompt: '{"ticker": "NVO", "name": "Novo Nordisk", "currency": "USD"}'
        with patch.object(stock_ask.naver_finance, "resolve_ticker", return_value=None), \
                patch.object(stock_ask, "_yahoo_search", return_value=[]):
            rows = stock_ask.resolve("비만약 대장주 있어?", ai_call=ai)
        self.assertEqual(rows[0]["ticker"], "NVO")
        self.assertEqual(rows[0]["source"], "gemini")

    def test_gemini_guess_rejects_non_ticker(self):
        ai = lambda prompt: '{"ticker": "없음"}'
        with patch.object(stock_ask.naver_finance, "resolve_ticker", return_value=None), \
                patch.object(stock_ask, "_yahoo_search", return_value=[]):
            rows = stock_ask.resolve("그냥 아무거나", ai_call=ai)
        self.assertEqual(rows, [])

    def test_empty_query_returns_nothing(self):
        self.assertEqual(stock_ask.resolve("   "), [])


class AnswerTests(unittest.TestCase):
    """카드 조립 + AI 판단 + 폴백."""

    def setUp(self):
        reset_state()

    def _answer(self, query="삼성전자 지금 사도 돼?", row=None, ai=GOOD_AI, ticker=None):
        row = row if row is not None else metrics_row()
        with patch.object(stock_ask, "load_metrics", return_value=row), \
                patch.object(stock_ask, "_levels_and_change",
                             return_value={"support20": 61000.0, "resistance20": 68000.0,
                                           "support60": 58000.0, "resistance60": 71000.0,
                                           "change_pct": 1.2}), \
                patch.object(stock_ask.naver_finance, "get_fundamentals", return_value={}):
            return stock_ask.answer(query, ai_call=(lambda p: ai) if ai else None, ticker=ticker)

    def test_card_carries_real_numbers(self):
        result = self._answer()
        self.assertTrue(result["found"])
        self.assertEqual(result["ticker"], "005930.KS")
        self.assertEqual(result["currency"], "KRW")
        self.assertEqual(result["price"], 65400.0)
        self.assertEqual(result["change_pct"], 1.2)
        self.assertEqual(result["action"], "매수")
        self.assertEqual(result["score"], 72)
        self.assertEqual(len(result["reasons"]), 2)
        self.assertEqual(len(result["risks"]), 1)
        self.assertEqual(result["analysis_source"], "gemini")
        self.assertAlmostEqual(result["indicators"]["rsi14"], 55.1)
        self.assertEqual(result["indicators"]["support60"], 58000.0)
        self.assertEqual(result["financials"]["trailing_pe"], 14.8)
        self.assertEqual(result["financials"]["sector"], "반도체와반도체장비")
        self.assertIn("as_of", result)
        self.assertGreaterEqual(result["quant_score"], 0)
        self.assertLessEqual(result["quant_score"], 100)

    def test_fenced_json_from_model_is_accepted(self):
        fenced = "```json\n" + GOOD_AI + "\n```"
        self.assertEqual(self._answer(ai=fenced)["action"], "매수")

    def test_chatty_model_text_is_salvaged(self):
        chatty = "네, 분석입니다.\n" + GOOD_AI + "\n이상입니다."
        self.assertEqual(self._answer(ai=chatty)["score"], 72)

    def test_bad_action_and_score_are_normalized(self):
        ai = json.dumps({"action": "strong buy", "score": 155, "summary": "", "reasons": [],
                         "risks": []}, ensure_ascii=False)
        result = self._answer(ai=ai)
        self.assertEqual(result["action"], "매수")
        self.assertEqual(result["score"], 100)
        self.assertTrue(result["summary"])
        self.assertGreaterEqual(len(result["reasons"]), 2)
        self.assertGreaterEqual(len(result["risks"]), 1)

    def test_garbage_ai_response_falls_back_to_quant_score(self):
        result = self._answer(ai="모르겠어요")
        self.assertEqual(result["analysis_source"], "fallback")
        self.assertEqual(result["score"], result["quant_score"])
        self.assertIn(result["action"], stock_ask.ACTIONS)
        self.assertGreaterEqual(len(result["reasons"]), 2)
        self.assertTrue(result["risks"])

    def test_ai_exception_falls_back_instead_of_500(self):
        def boom(prompt):
            raise RuntimeError("gemini down")
        with patch.object(stock_ask, "load_metrics", return_value=metrics_row()), \
                patch.object(stock_ask, "_levels_and_change",
                             return_value={"support20": None, "resistance20": None,
                                           "support60": None, "resistance60": None,
                                           "change_pct": None}), \
                patch.object(stock_ask.naver_finance, "get_fundamentals", return_value={}):
            result = stock_ask.answer("NVDA 어때?", ai_call=boom)
        self.assertTrue(result["found"])
        self.assertEqual(result["analysis_source"], "fallback")

    def test_metrics_error_tries_next_candidate(self):
        rows = [stock_ask._candidate("BADTICK", source="ticker"),
                stock_ask._candidate("NVDA", "NVIDIA", source="yahoo_search")]

        def fake_load(ticker):
            return None if ticker == "BADTICK" else metrics_row(ticker="NVDA", name="NVIDIA",
                                                                currency="USD", price=152.0)
        with patch.object(stock_ask, "resolve", return_value=rows), \
                patch.object(stock_ask, "load_metrics", side_effect=fake_load), \
                patch.object(stock_ask, "_levels_and_change",
                             return_value={"support20": 1, "resistance20": 2, "support60": 1,
                                           "resistance60": 2, "change_pct": 0.5}), \
                patch.object(stock_ask.naver_finance, "get_fundamentals", return_value={}):
            result = stock_ask.answer("NVDA", ai_call=lambda p: GOOD_AI)
        self.assertEqual(result["ticker"], "NVDA")
        self.assertEqual(result["currency"], "USD")

    def test_not_found_returns_found_false(self):
        with patch.object(stock_ask, "resolve", return_value=[]):
            result = stock_ask.answer("???")
        self.assertFalse(result["found"])
        self.assertEqual(result["reason"], "ticker_not_found")

    def test_explicit_ticker_skips_resolution(self):
        with patch.object(stock_ask, "resolve",
                          side_effect=AssertionError("해석을 부르면 안 된다")):
            result = self._answer("", ticker="005930.KS")
        self.assertTrue(result["found"])

    def test_same_question_reuses_ai_judgment(self):
        calls = []

        def ai(prompt):
            calls.append(prompt)
            return GOOD_AI
        with patch.object(stock_ask, "load_metrics", return_value=metrics_row()), \
                patch.object(stock_ask, "_levels_and_change",
                             return_value={"support20": None, "resistance20": None,
                                           "support60": None, "resistance60": None,
                                           "change_pct": None}), \
                patch.object(stock_ask.naver_finance, "get_fundamentals", return_value={}):
            first = stock_ask.answer("삼성전자 지금 사도 돼?", ai_call=ai)
            second = stock_ask.answer("삼성전자  지금  사도 돼?", ai_call=ai)
        self.assertEqual(len(calls), 1)
        self.assertFalse(first["analysis_cached"])
        self.assertTrue(second["analysis_cached"])

    def test_long_query_is_truncated(self):
        result = self._answer("삼성전자 " + "가" * 400)
        self.assertTrue(result["found"])
        self.assertLessEqual(len(result["query"]), stock_ask.MAX_QUERY_LEN)


class PromptTests(unittest.TestCase):
    def test_prompt_carries_question_and_numbers_and_asks_for_json(self):
        payload = stock_ask.build_payload("삼성전자 지금 사도 돼?",
                                          stock_ask._candidate("005930.KS", "삼성전자", currency="KRW"),
                                          metrics_row(), "balanced", [])
        prompt = stock_ask.build_prompt(payload)
        self.assertIn("삼성전자 지금 사도 돼?", prompt)
        self.assertIn("65400", prompt.replace(",", ""))
        self.assertIn("매수", prompt)
        self.assertIn("지어내지", prompt)

    def test_parse_json_object_tolerates_fences_and_noise(self):
        self.assertEqual(stock_ask.parse_json_object('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(stock_ask.parse_json_object('설명 {"a": 2} 끝'), {"a": 2})
        self.assertIsNone(stock_ask.parse_json_object("JSON 없음"))
        self.assertIsNone(stock_ask.parse_json_object(""))
        self.assertIsNone(stock_ask.parse_json_object(None))


@unittest.skipIf(TestClient is None, "httpx(TestClient) 미설치")
class EndpointTests(unittest.TestCase):
    """HTTP 표면 — 상태 코드와 응답 키."""

    @classmethod
    def setUpClass(cls):
        import api  # 지연 임포트: api는 무거운 모듈을 끌어온다
        cls.api = api
        cls.client = TestClient(api.app)

    def setUp(self):
        reset_state()
        # 이 클래스는 HTTP 표면(상태 코드·응답 키)을 본다 — 일일 1회 제한은
        # tests/test_stock_ask_daily_limit.py가 따로 검증하므로 여기서는 넉넉히 둔다.
        limit = patch.object(self.api, "ASK_DAILY_LIMIT", 10_000)
        limit.start()
        self.addCleanup(limit.stop)

    def test_empty_body_is_400(self):
        response = self.client.post("/api/stock/ask", json={"query": "  "})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"]["code"], "query_required")

    def test_missing_body_field_is_400(self):
        response = self.client.post("/api/stock/ask", json={})
        self.assertEqual(response.status_code, 400)

    def test_not_found_is_404_with_candidates(self):
        with patch.object(stock_ask, "resolve",
                          return_value=[stock_ask._candidate("XXXX", source="ticker")]):
            response = self.client.post("/api/stock/ask", json={"query": "없는종목"})
        self.assertEqual(response.status_code, 404)
        detail = response.json()["detail"]
        self.assertEqual(detail["code"], "ticker_not_found")
        self.assertEqual(detail["candidates"][0]["ticker"], "XXXX")

    def test_success_payload_shape(self):
        payload = {"found": True, "ticker": "005930.KS", "name": "삼성전자", "currency": "KRW",
                   "price": 65400.0, "action": "매수", "score": 72, "summary": "요약",
                   "reasons": ["r1", "r2"], "risks": ["k1"], "quant_score": 68.0,
                   "indicators": {"rsi14": 55.1}, "financials": {"trailing_pe": 14.8},
                   "analysis_source": "gemini", "candidates": [], "as_of": "2026-12-01T13:00:00+09:00"}
        with patch.object(stock_ask, "answer", return_value=payload):
            response = self.client.post("/api/stock/ask", json={"query": "삼성전자 지금 사도 돼?"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["ticker"], "005930.KS")
        self.assertEqual(body["action"], "매수")
        self.assertEqual(body["score"], 72)

    def test_unexpected_failure_is_503_not_500(self):
        with patch.object(stock_ask, "answer", side_effect=RuntimeError("boom")):
            response = self.client.post("/api/stock/ask", json={"query": "삼성전자"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"]["code"], "ask_unavailable")


class RateLimitBucketTests(unittest.TestCase):
    """주식 질문은 스크리닝과 별도 버킷을 쓴다(화면 하나가 다른 화면을 막지 않게)."""

    def test_rate_limit_reads_its_own_env(self):
        import api
        with patch.dict("os.environ", {"ASK_RATE_PER_MIN": "7"}):
            self.assertEqual(api._rate_limit_per_min("ASK_RATE_PER_MIN", 20), 7)


class ProviderParsingTests(unittest.TestCase):
    """AI가 준 숫자·문자열을 그대로 신뢰하지 않는다."""

    def test_clean_judgment_handles_missing_and_wrong_types(self):
        payload = {"ticker": "NVDA", "name": "NVIDIA", "quant_score": 64.0,
                   "signals": ["매출성장103%", "역배열"]}
        judgment = stock_ask.clean_judgment({"action": 3, "score": "높음",
                                             "reasons": "한 줄", "risks": None}, payload)
        self.assertEqual(judgment["score"], 64)
        self.assertIn(judgment["action"], stock_ask.ACTIONS)
        self.assertEqual(judgment["reasons"][0], "한 줄")
        self.assertGreaterEqual(len(judgment["reasons"]), 2)
        self.assertEqual(len(judgment["risks"]), 1)

    def test_clean_judgment_rejects_non_dict(self):
        self.assertIsNone(stock_ask.clean_judgment(["매수"], {"quant_score": 50}))

    def test_fallback_action_follows_quant_score(self):
        low = stock_ask.fallback_judgment({"ticker": "X", "name": "X", "quant_score": 20,
                                           "indicators": {"rsi14": 80, "trend": "하락 추세",
                                                          "drawdown_from_high_pct": -40},
                                           "signals": ["역배열"]})
        self.assertEqual(low["action"], "매도")
        high = stock_ask.fallback_judgment({"ticker": "X", "name": "X", "quant_score": 85,
                                            "indicators": {}, "signals": ["정배열일치"]})
        self.assertEqual(high["action"], "매수")

    def test_ask_cache_clears(self):
        stock_ask._store_judgment(("T", "q"), {"action": "관망"}, None)
        stock_ask.clear_cache()
        self.assertIsNone(stock_ask._cached_judgment(("T", "q")))


class CandidateChipTests(unittest.TestCase):
    """후보 칩(티커 지정) — 이전 질문 문장이 AI·캐시에 섮지 않는다(M1)."""

    def setUp(self):
        reset_state()

    def _run(self, query, ticker, row=None, ai=GOOD_AI, prompts=None):
        row = row if row is not None else metrics_row(
            ticker="AAPL", name="Apple", currency="USD", price=195.5)

        def call(prompt):
            if prompts is not None:
                prompts.append(prompt)
            return ai(prompt)
        with patch.object(stock_ask, "load_metrics", return_value=row), \
                patch.object(stock_ask, "_levels_and_change",
                             return_value={"support20": 180.0, "resistance20": 200.0,
                                           "support60": 170.0, "resistance60": 210.0,
                                           "change_pct": 0.8}), \
                patch.object(stock_ask.naver_finance, "get_fundamentals", return_value={}):
            return stock_ask.answer(query, ai_call=call, ticker=ticker)

    def test_previous_comparison_question_is_not_passed_to_ai(self):
        prompts = []
        result = self._run("테슬라 애플 비교", "AAPL", prompts=prompts)
        self.assertTrue(result["found"])
        self.assertEqual(len(prompts), 1)
        prompt = prompts[0]
        self.assertNotIn("테슬라", prompt)
        self.assertNotIn("비교", prompt)
        self.assertIn("단일 종목", prompt)
        self.assertIn("AAPL", prompt)
        # 응답의 질문도 선택한 종목으로 바뀌어 화면에 남은 다른 종목 이름이 사라진다.
        self.assertEqual(result["query"], "Apple")

    def test_chip_cache_key_does_not_mix_with_previous_question(self):
        calls = []

        def ai(prompt):
            calls.append(prompt)
            return GOOD_AI
        with patch.object(stock_ask, "load_metrics",
                          return_value=metrics_row(ticker="AAPL", name="Apple",
                                                   currency="USD", price=195.5)), \
                patch.object(stock_ask, "_levels_and_change",
                             return_value={"support20": None, "resistance20": None,
                                           "support60": None, "resistance60": None,
                                           "change_pct": None}), \
                patch.object(stock_ask.naver_finance, "get_fundamentals", return_value={}):
            self._run("테슬라 애플 비교", "AAPL", ai=ai)
            second = self._run("NVDA 어때", "AAPL", ai=ai)
        self.assertEqual(len(calls), 1, "같은 종목·같은 가격대면 질문이 달라도 한 번만 부른다")
        self.assertTrue(second["analysis_cached"])

    def test_plain_question_is_focused_on_the_chosen_symbol(self):
        prompts = []
        result = self._run("애플 지금 사도 돼?", "AAPL", prompts=prompts)
        # 칩 경로는 질문을 선택 종목으로 고정한다(전략·의도는 점수 계산에만 쓰인다).
        self.assertEqual(result["query"], "Apple")
        self.assertIn("[분석 대상] AAPL Apple", prompts[0])


class NumericGuardTests(unittest.TestCase):
    """비정상 일봉·0점이 결함이 되지 않는다(M4·S1)."""

    def setUp(self):
        reset_state()

    def test_levels_survive_garbage_close_column(self):
        pd = stock_ask.pd
        frame = pd.DataFrame({
            "Close": ["아마존", None, float("nan"), "100", 101.5, 103.0],
            "High": ["x", None, float("nan"), 105.0, 106.0, 107.0],
            "Low": [None, "y", float("nan"), 98.0, 99.0, 100.0],
        })
        with patch.object(stock_ask.stock_tools, "get_history", return_value=frame):
            levels = stock_ask._levels_and_change("005930.KS", 103.0)
        self.assertIsInstance(levels, dict)
        self.assertIsNone(levels["support20"])  # 20일치가 안 되면 비워 둔다
        self.assertIn("probabilities", levels)

    def test_levels_survive_an_unusable_frame(self):
        pd = stock_ask.pd
        frame = pd.DataFrame({"Close": ["abc", "def"], "High": ["x", "y"], "Low": ["p", "q"]})
        with patch.object(stock_ask.stock_tools, "get_history", return_value=frame):
            levels = stock_ask._levels_and_change("X", None)
        self.assertIsNone(levels["change_pct"])
        self.assertIsInstance(levels["probabilities"], dict)

    def test_garbage_history_does_not_turn_the_card_into_503(self):
        pd = stock_ask.pd
        frame = pd.DataFrame({"Close": ["나", "쓰"]})
        with patch.object(stock_ask, "load_metrics", return_value=metrics_row()), \
                patch.object(stock_ask.stock_tools, "get_history", return_value=frame), \
                patch.object(stock_ask.naver_finance, "get_fundamentals", return_value={}):
            result = stock_ask.answer("삼성전자 어때?", ai_call=lambda p: GOOD_AI)
        self.assertTrue(result["found"])
        self.assertIn(result["action"], stock_ask.ACTIONS)

    def test_zero_quant_score_stays_zero(self):
        payload = {"ticker": "X", "name": "X", "quant_score": 0.0, "signals": [],
                   "indicators": {}, "probabilities": {}}
        judgment = stock_ask.fallback_judgment(payload)
        self.assertEqual(judgment["score"], 0)
        self.assertEqual(judgment["action"], "매도")
        self.assertIn("0점", judgment["summary"])
        cleaned = stock_ask.clean_judgment({"summary": "요약"}, payload)
        self.assertEqual(cleaned["score"], 0)

    def test_cache_ttl_is_short_enough(self):
        self.assertGreater(stock_ask.ASK_CACHE_TTL, 0)
        self.assertLessEqual(stock_ask.ASK_CACHE_TTL, 300)

    def test_price_bucket_splits_a_moved_price(self):
        self.assertNotEqual(stock_ask._price_bucket(100.0), stock_ask._price_bucket(120.0))
        self.assertEqual(stock_ask._price_bucket(100.01), stock_ask._price_bucket(100.02))
        self.assertIsNone(stock_ask._price_bucket(None))


if __name__ == "__main__":
    unittest.main()
