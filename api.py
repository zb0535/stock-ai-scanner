import json
import logging
import math
import os
import re
import threading
import time
import uuid
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import yfinance as yf
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from google import genai
from google.genai import types
import stock_tools
import memory_guard
import scoring
import sp500_scanner
import kospi200_scanner
import naver_finance
import history_store
import realtime_quotes
import extended_quotes
import fcm
import sector_pe
import stock_ask
import paper_auth
import paper_dividends
import paper_store
import presence
import auction_store
import auction
import broker
import broker_credentials
import market_regime
import paper_trading
import single_stock
from finnhub_client import status as finnhub_status

logger = logging.getLogger("api")

MODEL_ID = "gemini-3.5-flash-lite"

# Gemini 호출 상한·예산(밀리초). 모델이 느리거나 503을 받았을 때 재시도로 수십 초를
# 버리지 않도록, 시도당 상한(GEMINI_TIMEOUT_MS)과 AI 단계 전체 예산(GEMINI_TOTAL_BUDGET_MS)을
# 함께 둔다. 예산을 넘긴 뒤의 시도는 아예 보내지 않고 점수 기반 폴백으로 간다.
GEMINI_TIMEOUT_MS = int(os.environ.get("GEMINI_TIMEOUT_MS", "30000"))
GEMINI_FALLBACK_TIMEOUT_MS = int(os.environ.get("GEMINI_FALLBACK_TIMEOUT_MS", "15000"))
GEMINI_TOTAL_BUDGET_MS = int(os.environ.get("GEMINI_TOTAL_BUDGET_MS", "45000"))
# 2순위 모델 — 주 모델이 503(과부하)·타임아웃이면 다른 모델 풀에 한 번 더 물어본다.
# (같은 모델을 반복하면 과부하가 계속되기만 하고, 사용자는 'AI 해설 없음' 카드를 받는다.)
GEMINI_FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip()
GEMINI_MAX_ATTEMPTS = 3
# gemini-3 계열 flash는 기본적으로 '생각(thinking)'을 켜고 답한다. 이 분석은 주어진 수치를
# 정리해 JSON으로 옮기는 작업이라 사고에 10~60초를 쓰고도 결과가 나아지지 않았다.
# 2026-11 실서버에서 15종목 배치가 25초 상한을 넘겨 504(DEADLINE_EXCEEDED)로 폴백된 원인이
# 이것이라, 기본값을 '사고 끔'(0)으로 둔다. 필요하면 GEMINI_THINKING_BUDGET=-1(자동).
GEMINI_THINKING_BUDGET = int(os.environ.get("GEMINI_THINKING_BUDGET", "0"))

# S&P 500 자동 발굴에서 Gemini로 넘길 후보 수.
DISCOVERY_TOP_N = sp500_scanner.TOP_N

# AI 분석(프롬프트)에 뉴스를 넣을 상위 종목 수. 뉴스는 종목당 네트워크 1회라
# 정량 점수 상위 몇 개만 넣고, 나머지는 점수·지표만으로 평가한다(프롬프트 토큰·시간 절약).
NEWS_TOP_N = max(0, int(os.environ.get("NEWS_TOP_N", "5")))

# --- AI 분석 캐시 -------------------------------------------------------------
# Gemini 호출이 응답 시간의 대부분을 차지한다. 같은 (mode·전략·조건·종목) 요청이 10분 안에
# 다시 오면 분석 결과를 재사용하고, **주가는 매번 실시간으로 다시 조회해 덮어쓴다**.
# Gemini 실패로 만든 폴백 분석은 결과가 빈약하니 아주 짧게(60초)만 기억해 다음 호출에서
# 정상 분석을 다시 시도한다.
ANALYSIS_CACHE_TTL = int(os.environ.get("ANALYSIS_CACHE_TTL", "600"))
ANALYSIS_FALLBACK_TTL = int(os.environ.get("ANALYSIS_FALLBACK_TTL", "60"))
_ANALYSIS_MAX_ENTRIES = 64
_ANALYSIS_CACHE: dict[tuple, dict] = {}
_ANALYSIS_LOCK = threading.Lock()

SYSTEM_PROMPT = """너는 한국·미국 주식 차트·재무제표 스크리닝 보조 봇이다.
제공된 데이터에 없는 가격·지표·뉴스를 절대 지어내지 마라.
종목은 서버가 계산한 정량 점수 `quant_score`(0~100, 높을수록 조건 적합) 내림차순이고, 점수 근거는 `signals`다. `strategy`는 사용자 조건의 의도(value=가치, oversold=과매도 반등, momentum=모멘텀, balanced=균형)다.
`required_conditions`는 사용자가 문장에 직접 적은 **필수 조건**이다(예: 상승추세(정배열), 저PER, 재무안정). `quant_score`가 높더라도 필수 조건에 어긋나는 종목은 추천에서 제외하고, 조건을 충족하는 종목 중에서 고르라. 조건 충족 여부는 `signals`(예: `정배열일치` / `역배열(조건밖)` / `정배열미충족`)와 `trend`·이평선 값으로 판단하라. 조건을 충족하는 종목이 3개 미만이면 충족하는 종목을 모두 넣고, 그 다음에야 부족분을 점수 높은 종목으로 채우되 그 이유를 밝혀라.
`industry_pe`는 같은 업종 기준 PER이다. `trailing_pe`/`forward_pe`가 업종 기준보다 낮으면(`업종대비저PER` signal) 절대 수치가 높아도 상대적으로 저평가라고 설명하고, 업종보다 크게 높으면(`업종대비고PER`) 리스크로 짚어라. `industry_pe`가 `null`이면 업종 정보가 없다는 뜻이므로 그 종목은 **업종 비교를 아예 언급하지 마라**(절대 PER만으로 평가하고, 없는 업종 수치·업종 내 위치를 지어내지 마라).
통화는 종목의 `currency`를 따른다(`KRW`→`₩65,400`, `USD`→`$352.45`). 환산·혼용하지 마라. `name`이 있으면 `삼성전자(005930.KS)`처럼 써라.
근거에는 `quant_score`와 `signals`를 수치로 인용하고, 차트 지표(이평선·RSI·MACD·볼린저·거래량 배수·고점 대비 낙폭)와 재무 지표(PER·업종 기준 PER·매출성장률·영업이익률·부채비율), 제공된 뉴스를 엮어라. 부정 신호(고PER·과열 RSI·역배열)는 리스크로 짚어라.
`price_source`가 `naver_realtime`/`finnhub_quote`면 그 가격이 실시간 현재가다.
점수는 참고값이다. 비슷하면 재무·뉴스로 우열을 가려도 되지만, 높은 점수를 이유 없이 빼지 마라.
재무 지표가 `null`이거나 `financials_note`가 붙어도 가격·이평선·RSI는 유효하다 — 있는 수치로 분석하라.
반드시 아래 JSON만 출력하라(다른 키를 추가하지 마라):
{
  "market_note": "후보군 전반 요약 1~2문장",
  "top_picks": [
    {"ticker": "티커", "price": 0.0, "reason": "quant_score·signals·차트+재무+업종 PER 비교+뉴스 근거(수치 포함)", "risk": "주의점 또는 단점"}
  ]
}"""


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """기동/종료 훅 — S&P 500 스냅샷을 백그라운드에서 미리 채워 둔다.

    기동 직후 바로 스캔하지 않고 8초 쉬어 Render 헬스체크(`GET /`)가 먼저 200을 받게 하고,
    이후 50분마다 다시 채워 TTL(70분)이 만료되기 전에 갈아끼운다. 예열은 데몬 스레드라
    실패해도 서버는 계속 동작하고, 직전 스냅샷을 그대로 서빙한다.
    `SP500_PREWARM=0`이면 예열을 끈다(단위 테스트·로컬 실행).
    """
    sp500_scanner.start_prewarm()
    # 코스피 200은 60초 뒤 시작해 S&P 500(8초 뒤) 첫 스캔과 겹치지 않게 한다(메모리 피크 분리).
    kospi200_scanner.start_prewarm()
    # AI 모의투자: 두 계좌(미국·한국) 스키마를 확인하고, 계좌별로 매일 1회
    # (한국 계좌 15:40 · 미국 계좌 06:20 KST) 자동 매매 루프를 건다.
    # DB가 잠시 죽어 있어도 서버는 뜨고, 자동 루프는 5분마다 다시 시도한다(PAPER_AUTO=0으로 끔).
    try:
        paper_store.init_store()
        paper_auth.ensure_admin()   # 닉네임 + PIN 계정의 기본 관리자(기존 계좌 1·2 소유자)
    except Exception as exc:  # 저장소 장애가 기동을 막지 않게
        logger.warning("모의투자 계좌 초기화 실패: %s: %s", type(exc).__name__, str(exc)[:200])
    paper_trading.start_auto(ai_call=_paper_ai_call)
    # 🎯 단일 종목 전용 탭 — 테이블을 확인하고, 한국 15:40 · 미국 06:20 KST에 하루 한 번
    # 등록 종목을 평가해 매수/매도 신호를 푸시한다(SINGLE_AUTO=0으로 끔).
    try:
        single_stock.init_store()
    except Exception as exc:
        logger.warning("단일 종목 저장소 초기화 실패: %s: %s", type(exc).__name__, str(exc)[:200])
    single_stock.start_auto()
    # 🔨 경매 게임 — 스키마·기본 시간(09:00~18:00)을 확인하고, 백그라운드 루프를 건다.
    # 루프의 첫 tick이 놓친 오픈/마감을 DB 상태로 복구하고, 이후 30초마다 확인한다.
    try:
        auction_store.init_store()
    except Exception as exc:
        logger.warning("경매 저장소 초기화 실패: %s: %s", type(exc).__name__, str(exc)[:200])
    auction.start_scheduler()
    # 첫 탭부터 빠르게: 20초 뒤 상태 스냅샷을 만들고, 이후 60초마다 새로 채워 둔다
    # (사용자가 앱을 열면 캐시를 바로 받는다 — 가장 오래된 값도 1분 안쪽).
    paper_trading.start_status_warm()
    # 🌡️ 지수 추세(레짐)도 기동 45초 뒤 한 번 데우고, 30분마다 갱신한다 — 첫 탭이 지수
    # 일봉 조회를 기다리지 않게(실패해도 데몬 스레드라 서버는 그대로 돈다).
    market_regime.warm()
    try:
        yield
    finally:
        paper_trading.stop_auto()
        single_stock.stop_auto()
        auction.stop_scheduler()
        sp500_scanner.stop_prewarm()
        kospi200_scanner.stop_prewarm()


def _json_safe(value):
    """응답·프롬프트로 나가기 직전의 값을 JSON 호환으로 정화합니다.

    NaN·inf는 JSON 표준에 없고, Starlette은 `allow_nan=False`로 직렬화하므로 하나만
    섞여도 응답 전체가 500이 된다. 넘파이 스칼라·pandas Timestamp도 그대로는 직렬화되지
    않으므로 여기서 float·ISO 문자열로 바꿔 준다.

    dict·list는 재귀하여 복사본을 만들고(입력은 바꾸지 않는다), 그 밖의 값은 그대로 둔다.
    """
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    item = getattr(value, "item", None)  # 넘파이 스칼라
    if callable(item):
        try:
            return _json_safe(item())
        except (TypeError, ValueError):
            return None
    isoformat = getattr(value, "isoformat", None)  # Timestamp·date
    if callable(isoformat):
        try:
            return isoformat()
        except (TypeError, ValueError):
            return str(value)
    return value


class SafeJSONResponse(JSONResponse):
    """NaN·inf가 섞여도 500으로 죽지 않는 JSON 응답.

    근본 수정(종가 빈 행 제거)이 실패해도 API가 평문 500으로 무너지지 않게 하는 마지막
    방어선이다. NaN·inf는 `null`로 나가고, 로그는 남기지 않는다(요청마다 시끄러워지지 않게).
    """

    def render(self, content) -> bytes:
        return super().render(_json_safe(content))


app = FastAPI(title="한국·미국 주식 AI 스크리너 API", lifespan=lifespan,
              default_response_class=SafeJSONResponse)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# --- 처리되지 않은 예외 기록 --------------------------------------------------
# 예전에는 500이 나면 Render 로그를 뒤지지 않고는 이유를 알 수 없었다. 이제는
# `error_id`가 로그·응답에 찍히고 최근 오류는 `GET /`(`errors_recent`)에서 바로 보인다.
_ERRORS_LOCK = threading.Lock()
_ERRORS_RECENT: list[dict] = []
_ERRORS_MAX = 10


def _record_error(error_id: str, path: str, exc: Exception, note: str = "") -> None:
    entry = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "error_id": error_id,
        "path": path,
        "type": type(exc).__name__,
        "message": (str(exc) or "")[:300],
    }
    if note:
        entry["note"] = note
    with _ERRORS_LOCK:
        _ERRORS_RECENT.insert(0, entry)
        del _ERRORS_RECENT[_ERRORS_MAX:]


def recent_errors() -> list[dict]:
    """최근 처리되지 않은 예외(최신 순, 최대 ERRORS_MAX개)의 사본 — 서버 로그·진단용."""
    with _ERRORS_LOCK:
        return [dict(item) for item in _ERRORS_RECENT]


def public_errors() -> list[dict]:
    """공개 헬스체크용 — 오류 "건수·종류"만. 내부 예외 문구(message)와 요청 경로는 빼낸다.

    `GET /`는 로그인 없이 누구나 부를 수 있다. 예외 메시지에는 DB 접속 문자열·서버 파일
    경로·외부 API 응답 원문이 섞일 수 있어 공개하면 안 된다. 추적은 `error_id`로 한다
    (같은 id가 서버 로그에 원문과 함께 남는다).
    """
    with _ERRORS_LOCK:
        return [{"at": item.get("at"), "error_id": item.get("error_id"),
                 "type": item.get("type")} for item in _ERRORS_RECENT]


# --- 레이트 리밋(로그인 없이 열린 과금·쓰기 표면) ------------------------------
# `/api/screen`(Gemini 호출)과 `/api/performance/track`(DB 쓰기)은 앱·웹의 스크리너 탭이
# **로그인 전에도** 부르는 기능이라 토큰 인증을 걸면 기존 화면이 깨진다. 그래서 IP별
# 분당 호출 한도만 둔다 — 외부인이 반복 호출로 Gemini 쿼터·Render 인스턴스를 긁어가지
# 못하게 막는 것이 목적이다(`SCREEN_RATE_PER_MIN`·`TRACK_RATE_PER_MIN`으로 조정).
_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, list[float]] = {}
_RATE_WINDOW_SEC = 60.0


def _rate_limit_per_min(env_name: str, default: int) -> int:
    """한도는 호출 시점에 읽는다 — 테스트·운영에서 환경변수만으로 바꿀 수 있게."""
    try:
        return int(os.environ.get(env_name, str(default)))
    except (TypeError, ValueError):
        return default


def _client_key(request: Request) -> str:
    """요청을 보낸 쪽의 IP. Render 같은 리버스 프록시 뒤에서는 X-Forwarded-For의 **마지막**

    값(프록시가 붙인 주소)을 쓴다 — 앞쪽 값은 클라이언트가 임의로 넣을 수 있다.
    """
    forwarded = [part.strip() for part in (request.headers.get("x-forwarded-for") or "").split(",")]
    forwarded = [part for part in forwarded if part]
    if forwarded:
        return forwarded[-1]
    return request.client.host if request.client else "unknown"


def _rate_limited(bucket: str, limit: int) -> bool:
    """같은 버킷에서 최근 60초 동안 `limit`번을 이미 넘겼으면 True(이번 요청은 거절)."""
    if limit <= 0:      # 0 이하 = 한도 끄기(로컬 진단용)
        return False
    now = time.monotonic()
    with _RATE_LOCK:
        stamps = [stamp for stamp in _RATE_BUCKETS.get(bucket, [])
                  if now - stamp < _RATE_WINDOW_SEC]
        blocked = len(stamps) >= limit
        if not blocked:
            stamps.append(now)
        _RATE_BUCKETS[bucket] = stamps
        if len(_RATE_BUCKETS) > 512:      # 오래 쉬고 있는 IP는 버린다(메모리 무한 증가 방지)
            for key in [k for k, v in _RATE_BUCKETS.items() if not v or now - v[-1] > _RATE_WINDOW_SEC]:
                _RATE_BUCKETS.pop(key, None)
    return blocked


def _enforce_rate(request: Request, name: str, limit: int) -> None:
    if _rate_limited(f"{name}:{_client_key(request)}", limit):
        logger.warning("레이트 리밋 초과: %s %s", name, _client_key(request))
        raise HTTPException(status_code=429, detail={
            "code": "rate_limited",
            "message": "요청이 너무 많아요. 잠시 뒤 다시 시도해 주세요.",
        })


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """500을 평문 대신 JSON으로 돌리고 구조화 로그를 남긴다.

    응답: `{"detail": "internal_error", "error_id": "..."}` — 로그의 같은 error_id와
    짝지어 원인을 추적한다(내부 예외 내용은 클라이언트에 노출하지 않는다).
    """
    error_id = uuid.uuid4().hex[:8]
    logger.exception("처리되지 않은 예외 [%s] %s %s → %s: %s", error_id, request.method,
                     request.url.path, type(exc).__name__, str(exc)[:300])
    _record_error(error_id, f"{request.method} {request.url.path}", exc)
    return SafeJSONResponse(status_code=500,
                            content={"detail": "internal_error", "error_id": error_id})


class ScreenRequest(BaseModel):
    """스크리닝 요청.

    `mode`는 추가 필드다(기본 "watchlist").
    - "watchlist": `tickers`(없으면 기본 관심 종목 15개) 안에서 고른다. 기존 동작 그대로.
    - "sp500": S&P 500 약 500종목을 기술적으로 먼저 훑어 조건에 맞는 상위 15개를 자동
      발굴한 뒤, 그 15개에만 기존 3단 재무 파이프라인 + 뉴스 + Gemini를 적용한다.
    - "kospi200": 코스피 200 약 200종목을 같은 방식으로 훑어 상위 15개를 발굴한다.
    """

    criteria: str
    tickers: list[str] | None = None
    mode: str = "watchlist"


class AskStockRequest(BaseModel):
    """🔍 주식 질문 요청(`POST /api/stock/ask`).

    `query`는 종목명·티커·자연어 질문 아무거나 된다("삼성전자 지금 사도 돼?", "SKHY",
    "팔란티어 장기 보유 어때?"). `ticker`를 직접 주면 해석 단계를 건너뛴다(후보 칩 선택용).
    """

    query: str = ""
    ticker: str | None = None


class TrackRequest(BaseModel):
    """수동 추적 요청(`POST /api/performance/track`).

    `entry_price`는 선택이다. 비었거나 0 이하면 서버가 실시간 현재가를 먼저 받아 채우고
    (네이버·Finnhub), 실시간가를 못 받을 때만 최신 일봉 종가로 폴백한다 — 그마저 실패하면
    400(잘못된 티커)이다.
    """

    ticker: str
    entry_price: float | None = None
    strategy: str = ""
    mode: str = "watchlist"
    quant_score: float | None = None
    criteria: str = ""


# 티커 허용 문자([A-Z0-9.-^=], 최대 12자) — 경로·쿼리 삽입을 막는다.
_TICKER_RE = re.compile(r"^[A-Z0-9.\-^=]{1,12}$")


# --- 뉴스 캐시: 종목별 30분 (429/401 방지) -----------------------------------
_NEWS_TTL = 1800
_NEWS_TTL_EMPTY = 60
_NEWS_FETCH_LIMIT = 5
# ticker -> (저장 시각, 유지 시간, 제목 목록)
_NEWS_CACHE: dict[str, tuple[float, float, list[str]]] = {}
# 병렬 스크리닝에서 여러 스레드가 동시에 뉴스를 조회하므로 캐시는 락으로 보호한다.
_NEWS_LOCK = threading.Lock()
# S&P 500·코스피 200 스크리닝이 같은 서버에서 도는 것을 감안한 제한.
_NEWS_MAX_ENTRIES = max(1, int(os.environ.get("NEWS_CACHE_MAX", "200")))


def _prune_news_locked(now: float) -> int:
    """만료된 뉴스 캐시를 지우고, 상한을 넘으면 가장 오래된 것부터 버린다(`_NEWS_LOCK` 안에서)."""
    removed = 0
    for key in [k for k, e in _NEWS_CACHE.items() if now - e[0] >= e[1]]:
        _NEWS_CACHE.pop(key, None)
        removed += 1
    extra = len(_NEWS_CACHE) - _NEWS_MAX_ENTRIES
    if extra > 0:
        oldest = sorted(_NEWS_CACHE.items(), key=lambda kv: kv[1][0])[:extra]
        for key, _entry in oldest:
            _NEWS_CACHE.pop(key, None)
            removed += 1
    return removed


def _trim_news_cache(now: float | None = None) -> int:
    stamp = time.time() if now is None else float(now)
    with _NEWS_LOCK:
        return _prune_news_locked(stamp)


def _news_cache_sizes() -> dict:
    with _NEWS_LOCK:
        return {"entries": len(_NEWS_CACHE), "max": _NEWS_MAX_ENTRIES}


memory_guard.register_cache("api_news", _trim_news_cache, _news_cache_sizes)


def _get_recent_news(ticker: str, limit: int = 3) -> list[str]:
    sym = (ticker or "").strip().upper()
    if not sym:
        return []
    now = time.time()
    with _NEWS_LOCK:
        cached = _NEWS_CACHE.get(sym)
    if cached and now - cached[0] < cached[1]:
        return list(cached[2][:limit])

    titles: list[str] = []
    if naver_finance.is_korean_ticker(sym):
        # 한국 종목: yfinance 뉴스는 영문 위주라 네이버 종목 뉴스(한국어)를 먼저 쓴다.
        try:
            titles = naver_finance.get_korean_news(sym, limit=_NEWS_FETCH_LIMIT)
        except Exception:
            titles = []
    if not titles:
        # Yahoo 뉴스는 벽시계 타임아웃(5초)+전역 회로 차단기를 거친다 — 막힌 서버에서는
        # 두 번 실패 뒤 30분 동안 아예 호출하지 않아 뉴스가 배치를 느리게 만들지 않는다.
        titles = stock_tools.fetch_yahoo_news(sym, limit=_NEWS_FETCH_LIMIT)

    with _NEWS_LOCK:
        _NEWS_CACHE[sym] = (now, _NEWS_TTL if titles else _NEWS_TTL_EMPTY, titles)
        _prune_news_locked(now)
    return list(titles[:limit])


def _yahoo_guard() -> dict:
    """`GET /`용 Yahoo 호출 가드 상태 — t.info·뉴스 전역 우회와 프리 적재된 일봉 캐시."""
    return {"info": stock_tools.info_breaker_status(),
            "news": stock_tools.news_breaker_status(),
            "history_cache": stock_tools.history_cache_status()}


def _attach_news(row: dict) -> dict:
    """한 행에 최근 뉴스(2건)를 붙인다 — 실패해도 행은 그대로 둔다."""
    try:
        row["news"] = _get_recent_news(row.get("ticker"), limit=2)
    except Exception as exc:
        logger.warning("%s: 뉴스 조회 실패 → %s: %s", row.get("ticker"), type(exc).__name__, str(exc)[:120])
        row["news"] = []
    return row


def _attach_news_top(rows: list[dict], top_n: int = NEWS_TOP_N) -> list[dict]:
    """정량 점수 상위 N개(입력 순서 = 점수 내림차순)에만 뉴스를 병렬로 붙인다.

    예전에는 15종목 모두 뉴스를 조회했지만, 프롬프트에 들어가는 것은 상위 후보뿐이라
    나머지는 뉴스 빈 배열(`[]`)로 두어 네트워크·토큰을 아낀다(점수·지표는 그대로 유지).
    """
    if top_n <= 0:
        for row in rows or []:
            if isinstance(row, dict):
                row["news"] = []
        return rows
    targets = [row for row in (rows or [])
               if isinstance(row, dict) and row.get("ticker") and not row.get("error")][:top_n]
    if targets:
        stock_tools.bounded_map(_attach_news, targets)
    return rows


# 프롬프트에 넣는 종목 필드(서버가 계산한 값만). 내부 진단 필드·빈 뉴스는 빼서
# 입력 토큰을 줄인다 — 생성 시간은 프롬프트 길이에 비례해 늘어난다.
_PROMPT_ROW_FIELDS = (
    "ticker", "name", "currency", "price", "price_source", "ma20", "ma60", "rsi14", "trend",
    "macd", "macd_signal", "macd_hist", "macd_cross", "macd_state",
    "bb_upper", "bb_lower", "bb_pct_b", "volume_ratio", "drawdown_from_high_pct",
    "range_position_pct", "trailing_pe", "forward_pe", "sector", "industry_pe",
    "revenue_growth", "operating_margins",
    "debt_to_equity", "quant_score", "signals", "news", "financials_note",
)


def _compact_rows(rows: list[dict]) -> list[dict]:
    """프롬프트용 종목 요약 — 필요한 필드만 남기고 빈 뉴스는 생략한다."""
    out = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if row.get("error"):
            out.append({"ticker": row.get("ticker"), "error": row.get("error")})
            continue
        compact = {key: row[key] for key in _PROMPT_ROW_FIELDS if key in row}
        if not compact.get("news"):
            compact.pop("news", None)
        out.append(compact)
    return out


def _analysis_key(mode: str, strategy: str, criteria: str, tickers: list[str]) -> tuple:
    """AI 분석 캐시 키 — 같은 조건·같은 종목 묶음일 때만 재사용한다.

    종목 순서가 달라도 같은 묶음이면 같은 키가 되도록 정렬하고, 공백만 다른 조건도
    같은 요청으로 본다. `criteria`를 키에 넣는 이유: 전략이 같아도 조건 문장이 다르면
    사용자가 기대하는 해설도 달라진다.
    """
    normalized = re.sub(r"\s+", " ", str(criteria or "")).strip()
    return (mode, strategy, normalized, tuple(sorted({str(t).strip().upper() for t in tickers or []})))


def _analysis_cache_get(key: tuple) -> dict | None:
    """캐시 히트면 `{data, source, model, age_sec}` 사본, 아니면 None."""
    now = time.time()
    with _ANALYSIS_LOCK:
        entry = _ANALYSIS_CACHE.get(key)
        if not entry:
            return None
        if now - entry["at"] >= entry["ttl"]:
            _ANALYSIS_CACHE.pop(key, None)
            return None
        return {"data": json.loads(json.dumps(entry["data"], ensure_ascii=False)),
                "source": entry["source"], "model": entry["model"],
                "age_sec": round(now - entry["at"], 1)}


def _analysis_cache_put(key: tuple, data: dict, source: str, model: str | None) -> None:
    """분석 결과를 기억한다 — Gemini 결과만 길게(기본 600초), 폴백은 짧게(60초)."""
    ttl = ANALYSIS_CACHE_TTL if source == "gemini" else ANALYSIS_FALLBACK_TTL
    if ttl <= 0:
        return
    try:
        snapshot = json.loads(json.dumps(data, ensure_ascii=False))
    except (TypeError, ValueError):  # 직렬화 불가한 값이 섞였으면 캐시하지 않는다
        return
    with _ANALYSIS_LOCK:
        _ANALYSIS_CACHE[key] = {"at": time.time(), "ttl": ttl, "data": snapshot,
                                "source": source, "model": model}
        if len(_ANALYSIS_CACHE) > _ANALYSIS_MAX_ENTRIES:
            oldest = sorted(_ANALYSIS_CACHE.items(), key=lambda kv: kv[1]["at"])[:len(_ANALYSIS_CACHE) - _ANALYSIS_MAX_ENTRIES]
            for old_key, _ in oldest:
                _ANALYSIS_CACHE.pop(old_key, None)


def clear_analysis_cache() -> None:
    """테스트·수동 초기화용."""
    with _ANALYSIS_LOCK:
        _ANALYSIS_CACHE.clear()


def analysis_cache_status() -> dict:
    """`GET /` 진단용 — 캐시 개수·TTL(내용·키는 노출하지 않는다)."""
    now = time.time()
    with _ANALYSIS_LOCK:
        alive = sum(1 for e in _ANALYSIS_CACHE.values() if now - e["at"] < e["ttl"])
        total = len(_ANALYSIS_CACHE)
    return {"entries": alive, "stale_entries": total - alive,
            "ttl_sec": ANALYSIS_CACHE_TTL, "fallback_ttl_sec": ANALYSIS_FALLBACK_TTL}


def _health_broker() -> dict:
    """`GET /`용 브로커 요약 — 모드·킬 스위치만. 어댑터별 설정·주문 원장 경로는 공개하지 않는다."""
    try:
        summary = broker.broker_summary()
    except Exception as exc:  # 헬스 체크는 어떤 경우에도 200으로 돌아와야 한다
        logger.warning("헬스 브로커 요약 실패: %s: %s", type(exc).__name__, str(exc)[:120])
        return {"mode": "paper", "live": False, "real_trading_enabled": False, "dry_run": True}
    return {"mode": summary.get("mode"), "live": bool(summary.get("live")),
            "real_trading_enabled": bool(summary.get("real_trading_enabled")),
            "dry_run": bool(summary.get("dry_run"))}


def _health_broker_credentials() -> dict:
    """`GET /`용 증권사 키 등록 요약 — 등록 건수만(암호화 방식·키 출처·잠금 방식은 공개 금지)."""
    snapshot = broker_credentials.summary_for_health()
    return {"registered_count": int(snapshot.get("registered_count") or 0),
            "error": snapshot.get("error") or ""}


def _health_fcm() -> dict:
    """`GET /`용 푸시 요약 — 설정 여부와 등록 기기 수만(프로젝트·채널·자격 증명 출처는 비공개)."""
    snapshot = fcm.status()
    return {"configured": bool(snapshot.get("configured")),
            "tokens": snapshot.get("tokens")}


@app.api_route("/", methods=["GET", "HEAD"])
def health():
    """헬스 체크. UptimeRobot 무료 모니터는 HEAD로 찔러오므로 HEAD에도 200을 준다.

    `build`는 Render가 주는 배포 커밋(RENDER_GIT_COMMIT) 앞 7자다. 어느 커밋이
    실제로 떠 있는지 바로 확인할 수 있어 배포 검증에 쓴다(로컬 실행 시 "local").
    `finnhub`은 키 설정 여부·마지막 실패 사유만 노출한다(키 본문은 응답에 없다).
    `sp500_cache`는 S&P 500 프리 스캔 스냅샷 상태(예열 여부·종목 수·나이)이고,
    `kospi200_cache`는 코스피 200 스냅샷 상태다. `yahoo_guard`는 Yahoo t.info·뉴스의
    전역 우회 상태와 프리 스캔이 미리 적재한 일봉 캐시 개수다. 이 응답은 스캔 중에도 즉시
    돌아온다 — 락은 dict 복사 순간만 잡는다.
    `paper_auto`는 AI 모의투자 자동 실행 상태, `broker`는 지금 주문이 어느 브로커
    어댑터로 나가는지(모드·킬 스위치)만 요약한다. 이 응답은 로그인 없이 누구나 볼 수 있으므로
    증권사 키·계좌·자격 증명·서버 내부 경로는 담지 않는다(`broker_credentials`는 등록 건수,
    `fcm`은 설정 여부·기기 수만).
    """
    return {"status": "ok", "build": (os.environ.get("RENDER_GIT_COMMIT") or "")[:7] or "local",
            "finnhub": finnhub_status(),
            "storage_backend": history_store.storage_backend(),
            "memory": memory_guard.status(),
            "sp500_cache": sp500_scanner.cache_status(),
            "sp500_fund_prewarm": sp500_scanner.fundamental_prewarm_status(),
            "kospi200_cache": kospi200_scanner.cache_status(),
            "kospi200_fund_prewarm": kospi200_scanner.fundamental_prewarm_status(),
            "analysis_cache": analysis_cache_status(),
            "sector_pe_samples": sector_pe.sample_status(),
            "realtime": {"enabled": realtime_quotes.is_enabled(),
                         "ttl_sec": realtime_quotes.REALTIME_TTL},
            "extended_quotes": extended_quotes.status(),
            "paper_auto": paper_trading.auto_status(),
            "single_stock_auto": single_stock.auto_status(),
            # 💰 보유 종목 배당금 자동 입금 — 공개 응답이므로 티커 없이 숫자만(마지막 점검·입금 합계).
            "paper_dividends": paper_dividends.public_status(),
            "auction_scheduler": auction.scheduler_status(),
            "broker": _health_broker(),
            "broker_credentials": _health_broker_credentials(),
            "fcm": _health_fcm(),
            "yahoo_guard": _yahoo_guard(),
            "errors_recent": public_errors()}


@app.api_route("/api/watchlist", methods=["GET", "HEAD"])
def get_watchlist():
    return {"tickers": stock_tools.get_watchlist()}

@app.get("/api/sp500")
def get_sp500():
    """S&P 500 목록(웹 종목 선택 모달용).

    목록 로딩은 `sp500_scanner`가 맡는다 — Wikipedia 조회에 8초 타임아웃을 걸고, 실패하면
    내장 폴백 목록(503개)을 쓰므로 이 엔드포인트가 빈 목록으로 떨어지지 않는다.
    응답 형태(`{"results": [{symbol, name, exchange}]}`)는 기존과 같다.
    """
    return {"results": sp500_scanner.get_sp500_table()["rows"]}


@app.get("/api/kospi200")
def get_kospi200():
    """코스피 200 구성종목 목록 — 네이버 라이브(6시간 캐시) → 내장 201종목 폴백.

    응답: `{"results": [{symbol, name, exchange}], "source": "naver"|"fallback"|"cache", "count": n}`
    """
    table = naver_finance.get_kospi200_table()
    return {"results": table["rows"], "source": table["source"], "count": len(table["rows"])}


@app.get("/api/resolve-ticker")
def resolve_ticker(q: str = ""):
    """이름·코드·티커를 야후 티커로 해석한다(관심 종목 입력용).

    - `삼성전자` → `005930.KS`, `에코프로` → `086520.KQ`, `000660` → `000660.KS`
    - `NAVER`(한국 종목명) → `035420.KS`, `AAPL`/`NVDA`(미국) → 그대로 통과
    응답: `{"query", "ticker", "name", "exchange", "currency", "source", "candidates"}`
    찾지 못하면 404 `not_found`.
    """
    query = (q or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="query_required")
    resolved = naver_finance.resolve_ticker(query)
    if not resolved:
        raise HTTPException(status_code=404, detail="not_found")
    return {"query": query, **resolved}


@app.get("/api/search")
def search_stocks(q: str = "", market: str = "", limit: int = 8):
    """종목 검색(이름·코드·티커) — `/api/search?q=에코프로&market=KR`.

    S&P 500·코스피 200 밖(코스닥·미국 중소형주·ETF·ADR)도 나온다: 내장 이름·별칭 → 네이버
    자동완성 → Yahoo 검색 순서로 찾고, 실시간 현재가를 함께 준다.
    `market`이 `KR`/`US`면 그 시장 종목만 돌려준다 — 수동 주문 화면이 지금 계좌의 시장을 건다.
    응답: `{"results": [{symbol, ticker, name, exchange, market, currency, price, price_source}]}`
    """
    query = (q or "").strip()
    if not query:
        return {"results": [], "query": "", "market": (market or "").strip().upper()}
    try:
        rows = stock_ask.search(query, market=market,
                                limit=max(1, min(int(limit or 8), 20)))
    except Exception as exc:   # 검색 실패로 화면이 죽지 않게(빈 목록으로 돌려준다)
        logger.warning("종목 검색 실패(%s): %s: %s", query[:40], type(exc).__name__, str(exc)[:160])
        rows = []
    return {"results": rows, "query": query, "market": (market or "").strip().upper()}


def _screen_row(ticker: str) -> dict:
    """한 종목의 차트·재무 지표와 최근 뉴스를 묶어 한 행으로 만듭니다.

    티커 하나의 사고가 전체 스크리닝을 500으로 만들지 않도록, 지표·뉴스
    조회의 예외는 이 행에서 흡수하고 `error` 행으로 돌려준다(나머지 종목은 그대로 본다).
    """
    try:
        metrics = stock_tools.get_stock_metrics(ticker)
    except Exception as exc:
        logger.warning("%s: 지표 조회 실패 → %s: %s", ticker, type(exc).__name__, str(exc)[:200])
        metrics = {"ticker": ticker, "error": "주가 데이터를 찾을 수 없습니다."}
    if not isinstance(metrics, dict):  # 계약을 어기는 응답도 한 행만 망가지게
        metrics = {"ticker": ticker, "error": "주가 데이터를 찾을 수 없습니다."}
    # 뉴스는 여기서 부르지 않는다 — 정량 점수를 매긴 뒤 상위 몇 개에만 붙인다(`_attach_news_top`).
    metrics.setdefault("news", [])
    return _json_safe(metrics)


def _attach_chart(pick: dict) -> dict:
    """추천 종목 하나에 6개월 차트(가격·20일·60일선)와 뉴스를 붙입니다."""
    try:
        hist = stock_tools.get_history(pick["ticker"], "6mo")
    except Exception as exc:  # 차트 하나 때문에 전체 응답이 죽지 않게
        logger.warning("%s: 차트 조회 실패 → %s: %s", pick.get("ticker"), type(exc).__name__, str(exc)[:120])
        hist = None
    close = pd.Series(dtype=float) if hist is None or hist.empty else hist["Close"]
    ma20 = close.rolling(20).mean()
    ma60 = close.rolling(60).mean()
    recent = pd.DataFrame({"price": close, "ma20": ma20, "ma60": ma60}).tail(60)
    pick["chart"] = [
        {
            "date": idx.strftime("%m/%d"),
            "price": None if pd.isna(r["price"]) else round(float(r["price"]), 2),
            "ma20": None if pd.isna(r["ma20"]) else round(float(r["ma20"]), 2),
            "ma60": None if pd.isna(r["ma60"]) else round(float(r["ma60"]), 2),
        }
        for idx, r in recent.iterrows()
    ]
    try:
        pick["news"] = _get_recent_news(pick["ticker"], limit=3)
    except Exception:
        pick["news"] = []
    return pick


def _parse_analysis(text: str) -> dict:
    """Gemini 응답 텍스트를 JSON dict로 해석한다(펜스·앞뒤 잡문 허용)."""
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    if not raw:
        raise ValueError("빈 응답")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # 모델이 설명을 붙여 보낸 경우 첫 JSON 객체만 뽑아 다시 시도한다.
        match = re.search(r"\{.*\}", raw, re.S)
        if not match:
            raise
        data = json.loads(match.group(0))
    if not isinstance(data, dict):
        raise ValueError(f"JSON 객체가 아님: {type(data).__name__}")
    return data


def _fallback_analysis(rows: list[dict], note: str, intents=None) -> dict:
    """Gemini를 쓸 수 없을 때 서버 정량 점수만으로 만드는 분석(200 유지).

    점수·점수 근거(signals)는 모두 서버가 계산한 값이라 지어낸 내용이 없다.
    세부 조건(`intents`)이 추세를 요구하면 그 조건을 충족하는 종목을 먼저 채운다 — AI 없이도
    `"상승추세"`를 요구한 요청이 역배열 종목을 1순위로 내놓지 않게. 충족 종목이 하나도 없으면
    점수 순서로 채우되 그 사실을 `market_note`에 밝힌다(지어내지 않는다).
    """
    usable = [row for row in rows or []
              if isinstance(row, dict) and not row.get("error") and row.get("price") is not None]
    direction = scoring.requires_trend(intents)
    ordered = usable
    missing_note = ""
    if direction:
        matched = [row for row in usable if scoring.trend_state(row) == direction]
        if matched:
            ordered = matched + [row for row in usable if row not in matched]
        else:
            label = scoring.INTENT_LABELS.get("uptrend" if direction == "up" else "downtrend", direction)
            missing_note = f" 조건({label})을 충족하는 종목이 후보에 없어 점수 순위대로 제시합니다."

    picks = []
    for row in ordered:
        if len(picks) >= 3:
            break
        signals = row.get("signals") or []
        picks.append({
            "ticker": row.get("ticker"),
            "price": row.get("price"),
            "reason": (f"서버 정량 점수 quant_score {row.get('quant_score')} — "
                       + (", ".join(str(s) for s in signals[:5]) if signals else "제공된 지표 기준")),
            "risk": "AI 해설 미제공(모델 호출 실패) — 서버가 계산한 점수·신호만 반영",
        })
    return {"market_note": (note or "") + missing_note, "top_picks": picks}


def _gemini_client(timeout_ms: int | None = None):
    """Gemini 클라이언트 — 요청당 타임아웃을 고정한다(느린 모델 하나가 배치를 잡아먹지 않게).

    google-genai가 `http_options`를 모르는 예전 버전이면 그냥 기본 클라이언트를 쓴다
    (해설이 조금 느려질 뿐, 스크리닝은 그대로 돈다).
    """
    timeout = GEMINI_TIMEOUT_MS if timeout_ms is None else int(timeout_ms)
    try:
        return genai.Client(http_options=types.HttpOptions(
            timeout=timeout,
            retry_options=types.HttpRetryOptions(attempts=1),  # 재시도는 우리 루프가 맡는다
        ))
    except TypeError:  # 구버전 google-genai
        return genai.Client()


def _gemini_model_plan() -> list[tuple[str, int]]:
    """시도할 (모델, 시도당 상한 ms) 목록.

    주 모델은 한 번만, 넉넉하게(30초) 부른다 — 과부하 상황에서 정상 호출이 20~25초 걸리는
    것을 실서버에서 확인했고, 같은 모델을 두 번 부르면 늦은 호출에 값을 두 번 치른다.
    주 모델이 503·타임아웃이면 다른 모델 풀(2순위)에 짧게(15초) 한 번 더 물어본다.
    """
    plan = [(MODEL_ID, GEMINI_TIMEOUT_MS)]
    if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != MODEL_ID:
        plan.append((GEMINI_FALLBACK_MODEL, GEMINI_FALLBACK_TIMEOUT_MS))
    return plan[:max(1, GEMINI_MAX_ATTEMPTS)]


def _gemini_config(thinking_budget: int | None) -> types.GenerateContentConfig:
    """분석 호출 설정 — 사고 토큰 예산으로 응답 지연을 통제한다."""
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        temperature=0,
    )
    if thinking_budget is not None:
        try:
            config.thinking_config = types.ThinkingConfig(thinking_budget=thinking_budget)
        except Exception:  # 사고 설정을 모르는 구버전 SDK — 기본값으로 둔다
            pass
    return config


def _retryable_gemini_error(exc: Exception) -> bool:
    """다시 시도해 나아질 수 있는 실패인지 — 타임아웃(504)은 재시도해도 같다.

    DEADLINE_EXCEEDED는 그 프롬프트로 제한 시간을 넘긴 것이라 다시 보내면 같은 시간이
    걸리거나 더 걸린다. 그 경우는 바로 점수 기반 폴백으로 간다(대기가 두 배가 되지 않게).
    """
    text = f"{type(exc).__name__} {exc}".lower()
    return ("deadline" not in text and "timeout" not in text
            and "timed out" not in text and "504" not in text)


def _thinking_rejected(exc: Exception) -> bool:
    """사고 예산을 거부하는 모델·버전인지(400 INVALID_ARGUMENT) — 그러면 사고 설정을 뺀다."""
    text = f"{type(exc).__name__} {exc}".lower()
    return "thinking" in text or "invalid_argument" in text or " 400" in text


def _run_analysis(prompt: str, rows: list[dict], intents=None) -> tuple[dict, str, str, str | None]:
    """Gemini 분석을 모델 순서대로 시도하고, 끝내 실패하면 서버 점수 기반 폴백을 돌려준다.

    `intents`(세부 조건)는 폴백 경로에만 쓰인다 — 모델이 없을 때도 조건에 맞는 종목이 앞에 온다.

    반환: (analysis dict, analysis_source, analysis_note, model)
    - `analysis_source`: "gemini"(정상) | "fallback"(모델 호출 실패 → 서버 정량 요약)
    - 타임아웃(DEADLINE_EXCEEDED)·503은 다음 모델로 넘어간다 — 같은 모델을 다시 부르면
      같은 지연을 또 기다리거나 같은 과부하를 만난다.
    """
    data = None
    analysis_source = "gemini"
    analysis_note = ""
    thinking_budget = GEMINI_THINKING_BUDGET
    queue = list(_gemini_model_plan())
    deadline = time.time() + GEMINI_TOTAL_BUDGET_MS / 1000.0
    last_error = None
    analysis_model = None
    attempt = 0
    while queue:
        model, budget_ms = queue.pop(0)
        attempt += 1
        remaining_ms = int((deadline - time.time()) * 1000)
        if remaining_ms < 3000:  # 남은 예산으로는 의미 있는 응답을 못 받는다
            analysis_note = "AI 분석 호출이 실패해 서버 정량 점수 기반 요약을 대신 제공합니다."
            break
        try:
            client = _gemini_client(min(budget_ms, remaining_ms))
            res = client.models.generate_content(
                model=model,
                contents=prompt,
                config=_gemini_config(thinking_budget),
            )
            data = _parse_analysis(res.text)
            analysis_model = model
            break
        except Exception as exc:
            logger.warning("Gemini 분석 실패(시도 %d, %s) → %s: %s", attempt, model,
                           type(exc).__name__, str(exc)[:200])
            last_error = exc
            if _thinking_rejected(exc) and thinking_budget is not None:
                # 400 INVALID_ARGUMENT: 이 모델은 사고 예산을 받지 않는다 → 같은 모델을
                # 사고 설정 없이 다시 보낸다(바로 다른 모델로 넘기면 원인을 못 벗는다).
                thinking_budget = None
                queue.insert(0, (model, budget_ms))
                continue
            if _retryable_gemini_error(exc):
                time.sleep(0.3)   # 빨리 돌아온 과부하만 짧게 쉰다
    if data is None:
        if analysis_note == "":
            analysis_note = "AI 분석 호출이 실패해 서버 정량 점수 기반 요약을 대신 제공합니다."
            _record_error(uuid.uuid4().hex[:8], "POST /api/screen (gemini)",
                          last_error if last_error else Exception("gemini_budget_exhausted"),
                          note="폴백 분석으로 응답")
        data = _fallback_analysis(rows, analysis_note, intents=intents)
        analysis_source = "fallback"
    return data, analysis_source, analysis_note, analysis_model


@app.post("/api/screen")
def screen_stocks(req: ScreenRequest, request: Request):
    """조건으로 종목을 스크리닝하고 AI 해설을 붙인다.

    스크리닝 결과는 계정별로 저장하지 않는다 — 성적표에 쌓이는 건 사용자가 "추적 추가"를 누른
    종목뿐이고, 그 저장(`/api/performance/track`)은 로그인 계정의 `user_id`로 분리된다.
    Gemini를 부르는 비용 경로이므로 IP별 분당 한도(`SCREEN_RATE_PER_MIN`, 기본 30)를 건다.

    속도를 위해 세 가지를 함께 쓴다.
    1. 지표·재무(30분 캐시)·일봉(프리 스캔 적재분)은 다시 받지 않고, **현재가만** 실시간으로
       덮어쓴다(`price`, `price_source`).
    2. 뉴스는 정량 점수 상위 `NEWS_TOP_N`종목만 조회한다.
    3. 같은 (mode·전략·조건·종목) 요청은 10분 동안 AI 분석을 재사용한다(`analysis_cached`).
       재사용해도 주가는 매번 새로 조회하므로 화면의 현재가는 항상 최신이다.
    """
    _enforce_rate(request, "screen", _rate_limit_per_min("SCREEN_RATE_PER_MIN", 30))
    mode = (req.mode or "watchlist").strip().lower()
    if mode not in ("watchlist", "sp500", "kospi200"):
        mode = "watchlist"  # 모르는 값은 기존 동작으로 되돌린다(클라이언트 호환)

    # 단계별 소요 시간(ms). 응답의 `timings`와 로그에 남겨 어느 단계가 느린지 바로 보이게 한다.
    timings: dict[str, int] = {}
    _t0 = time.perf_counter()

    def _mark(name: str, since: float) -> None:
        timings[name] = int((time.perf_counter() - since) * 1000)

    universe_scanned = None
    if mode in ("sp500", "kospi200"):
        started = time.time()
        scanner = sp500_scanner if mode == "sp500" else kospi200_scanner
        universe_label = "S&P 500" if mode == "sp500" else "코스피 200"
        discovery = scanner.select_candidates(req.criteria, top_n=DISCOVERY_TOP_N)
        tickers = discovery["tickers"]
        universe_scanned = discovery["universe_scanned"]
        _mark("discovery_ms", _t0)
        logger.info(
            "%s 발굴: 전략=%s 유니버스=%d 산출=%d 상위=%d 캐시=%s %.1fs %s",
            universe_label, discovery["strategy"], discovery["universe_scanned"],
            discovery["scanned"], len(tickers), discovery["cached"],
            time.time() - started, ",".join(tickers),
        )
        if not tickers:
            # 프리 스캔이 잠깐 비었을 때(모든 다운로드 실패)는 관심 종목으로 안전하게 되돌린다.
            logger.warning("%s 발굴 결과 없음 → 관심 종목으로 대체", universe_label)
            tickers = [t.strip().upper() for t in (req.tickers or stock_tools.get_watchlist())
                       if t.strip()]
            universe_scanned = 0
    else:
        tickers = [t.strip().upper() for t in (req.tickers or stock_tools.get_watchlist()) if t.strip()]

    # 15개 종목을 최대 8개씩 병렬로 당긴다. bounded_map이 입력 순서를 유지해 주므로
    # 점수가 같은 종목의 정렬도 흔들리지 않는다. 뉴스는 여기서 부르지 않는다.
    # 실시간 시세는 **지표 조회와 동시에** 별도 스레드로 받아 둔다 — 서로 기다리지 않아
    # 첫 호출의 합산 지연이 줄어든다(특히 지표 캐시가 비은 재배포 직후).
    _t = time.perf_counter()
    quote_box: dict = {}

    def _load_quotes() -> None:
        started = time.perf_counter()
        try:
            quote_box["quotes"] = realtime_quotes.get_prices(tickers)
        except Exception as exc:  # 실시간 계층 장애 → 일봉 종가 유지
            logger.warning("실시간 시세 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
            quote_box["quotes"] = {}
        finally:
            _mark("realtime_ms", started)

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="screen") as pool:
        rows_future = pool.submit(stock_tools.bounded_map, _screen_row, tickers,
                                  stock_tools.screen_workers_for(tickers))
        quotes_future = pool.submit(_load_quotes)
        rows = rows_future.result()
        quotes_future.result()
    _mark("rows_ms", _t)
    rows = [_json_safe(row) for row in rows]  # NaN·inf가 프롬프트·응답으로 나가지 않게

    # 실시간 현재가 적용: 한국 네이버·미국 Finnhub 값을 price에 덮어쓴다(위에서 이미 받아 둔 것).
    _t = time.perf_counter()
    rows = stock_tools.apply_realtime_prices(rows, quotes=quote_box.get("quotes") or {})
    _mark("overlay_ms", _t)

    # 동종업계 비교: `sector`가 비었으면 S&P 500 표에서, `industry_pe`가 비었으면 같은 섹터
    # 표본 중앙값으로 채운다(네트워크 호출 없음). 한국 종목은 네이버 업종 PER이 이미 붙어 있다.
    _t = time.perf_counter()
    rows = sector_pe.fill_sector_pe(rows)
    _mark("sector_ms", _t)

    # 정량 스코어링: 조건에서 전략·세부 조건을 읽고 quant_score·signals를 붙여 내림차순 정렬한다.
    # 네트워크 호출은 없다(이미 받은 지표만 사용). 동점은 입력 순서를 유지한다.
    rows, strategy = scoring.rank_stocks(rows, criteria=req.criteria)
    conditions = scoring.detect_intents(req.criteria)

    # 뉴스는 프롬프트에 들어가는 상위 N종목만 — 나머지는 []로 두어 네트워크·토큰을 아낀다.
    _t = time.perf_counter()
    rows = _attach_news_top(rows, NEWS_TOP_N)
    _mark("news_ms", _t)

    universe_note = ""
    if mode == "sp500":
        universe_note = (f"발굴 유니버스: S&P 500 {universe_scanned}종목 중 기술적 사전 스캔 상위 "
                         f"{len(tickers)}종목(관심 종목 목록이 아니다)\n")
    elif mode == "kospi200":
        universe_note = (f"발굴 유니버스: 코스피 200 {universe_scanned}종목 중 기술적 사전 스캔 상위 "
                         f"{len(tickers)}종목(관심 종목 목록이 아니다). 가격은 원화(₩)다.\n")

    # --- AI 분석: 10분 캐시 먼저 확인 ---
    cache_key = _analysis_key(mode, strategy, req.criteria, tickers)
    cached = _analysis_cache_get(cache_key)
    analysis_cached = cached is not None
    analysis_note = ""
    if cached:
        data = cached["data"]
        analysis_source = cached["source"]
        analysis_model = cached["model"]
        timings["gemini_ms"] = 0
        if analysis_source == "fallback":
            analysis_note = "AI 분석 호출이 실패해 서버 정량 점수 기반 요약을 대신 제공합니다."
        logger.info("AI 분석 캐시 히트(%.0f초 전, %s) mode=%s 종목=%d",
                    cached["age_sec"], analysis_source, mode, len(tickers))
    else:
        condition_note = ""
        if conditions:
            labels = [scoring.INTENT_LABELS.get(name, name) for name in conditions]
            condition_note = (
                f"필수 조건(사용자 문장에서 읽음): {', '.join(labels)}\n"
                "이 조건에 어긋나는 종목은 quant_score가 높아도 top_picks에서 제외하라. "
                "`signals`의 '…일치' / '…(조건밖)' / '…미충족' 표시로 충족 여부를 확인할 수 있다.\n"
            )
        prompt = (
            universe_note
            + condition_note
            + f"조건: {req.criteria}\n"
            f"strategy: {strategy} ({scoring.STRATEGY_LABELS.get(strategy, strategy)})\n"
            f"required_conditions: {json.dumps([scoring.INTENT_LABELS.get(n, n) for n in conditions], ensure_ascii=False)}\n\n"
            f"종목 데이터(quant_score 내림차순):\n"
            f"{json.dumps(_compact_rows(rows), ensure_ascii=False, default=str)}"
        )
        _t = time.perf_counter()
        data, analysis_source, analysis_note, analysis_model = _run_analysis(prompt, rows,
                                                                           intents=conditions)
        _mark("gemini_ms", _t)
        # Gemini 결과만 길게 기억한다(폴백은 60초 — 다음 호출에서 정상 분석을 다시 시도).
        _analysis_cache_put(cache_key, data, analysis_source, analysis_model)

    # 추천 종목에도 같은 quant_score·signals를 붙인다(기존 키는 그대로, 추가만).
    score_by_ticker = {
        (row.get("ticker") or "").strip().upper(): row
        for row in rows if isinstance(row, dict) and row.get("ticker")
    }
    picks = [p for p in (data.get("top_picks") or []) if isinstance(p, dict) and p.get("ticker")]
    data["top_picks"] = picks
    for pick in picks:
        row = score_by_ticker.get(str(pick.get("ticker") or "").strip().upper())
        if not row:
            continue  # 모델이 후보에 없는 티커를 냈다 → 지어낸 점수를 붙이지 않는다
        pick.setdefault("quant_score", row.get("quant_score"))
        pick.setdefault("signals", row.get("signals"))
        # 통화·한국어 종목명도 서버 값으로 붙인다(Gemini가 임의로 만들지 않게).
        for field in ("currency", "name"):
            if row.get(field) is not None:
                pick.setdefault(field, row[field])
        # 가격은 서버가 방금 받은 실시간 값으로 덮어쓴다(캐시된 분석·모델이 적은 옛 가격 모두).
        if row.get("price") is not None:
            pick["price"] = row["price"]
        if row.get("price_source"):
            pick["price_source"] = row["price_source"]

    # 추천 종목의 차트·뉴스도 선택된 개수만큼 병렬로 채운다(보통 3개).
    # 발굴(sp500/kospi200) 모드에서는 6개월 일봉이 프리 스캔으로 이미 캐시에 있어 네트워크가 없다.
    _t = time.perf_counter()
    stock_tools.bounded_map(_attach_chart, picks)
    _mark("charts_ms", _t)
    timings["total_ms"] = int((time.perf_counter() - _t0) * 1000)

    # ⚠️ 여기서는 이력을 남기지 않는다(2026-11 변경). 자동 기록은 사용자가 분석만 돌려도
    # 성적표를 오염시켰으므로, 클라이언트가 카드의 "📌 추적 추가"로 고른 픽만
    # `POST /api/performance/track`에서 기록한다. 응답 모양은 그대로다.

    # strategy·mode·universe_scanned·conditions·analysis_source·analysis_cached·timings는 추가 필드다
    # (기존 클라이언트는 무시해도 동작한다).
    # conditions: 사용자 문장에서 읽은 세부 조건 키 (예: ["uptrend", "low_pe"])
    # analysis_source: "gemini"(정상) | "fallback"(모델 호출 실패 → 서버 점수 기반 요약)
    # analysis_cached: true면 10분 안의 같은 요청 → Gemini를 부르지 않고 분석만 재사용(주가는 최신)
    # timings: 단계별 소요 시간(ms) — discovery_ms·rows_ms(지표+실시간 병렬)·realtime_ms·overlay_ms·
    #          sector_ms·news_ms·gemini_ms·charts_ms·total_ms
    logger.info("스크리닝 완료 mode=%s 종목=%d 상위=%d 캐시=%s %s", mode, len(tickers),
                len(picks), analysis_cached, timings)
    return _json_safe({"analysis": data, "all_stocks": rows, "strategy": strategy,
                       "conditions": conditions,
                       "mode": mode, "universe_scanned": universe_scanned,
                       "analysis_source": analysis_source, "analysis_note": analysis_note,
                       "analysis_model": analysis_model, "analysis_cached": analysis_cached,
                       "timings": timings})


@app.get("/api/performance")
def get_performance(request: Request, limit: int = history_store.DEFAULT_LIMIT):
    """AI 추천 성적표 — **로그인한 계정의** 기록을 현재가와 비교해 적중률·평균 수익률을 돌려준다.

    `X-Paper-User-Token`(또는 `Authorization: Bearer`)이 없으면 401이다 — 성적표는 계정별로
    따로 쌓이므로 남의 기록이 섞이지 않는다.

    응답: `{"summary": {...}, "picks": [...], "as_of": ISO, "limit": n, "storage_backend": str}`
    - `storage_backend`: 이력이 실제로 저장된 곳 — "postgres"(DATABASE_URL 설정) / "sqlite"(로컬 폴백)
    - `summary`: total_picks, evaluated_picks, win_count, win_rate_pct, avg_return_pct,
      best_pick, worst_pick (이력이 없으면 개수 0, 비율 null)
    - `picks`: 최신 추천부터 `id`(개별 삭제용 정수 PK)·ticker·entry_price·current_price·
      return_pct·is_win·days_held 등
    현재가는 장중이면 실시간 시세(네이버·Finnhub)를 쓰고, 실패한 종목만 최근 종가(5분 캐시)로
    대신한다 — 각 행의 `price_source`(`naver_realtime`/`finnhub_quote`/`daily_close`)로 확인한다.
    """
    user = _paper_user(request)
    try:
        body = history_store.get_performance(limit=limit, user_id=user["id"])
    except Exception as exc:
        logger.warning("성적표 계산 실패: %s: %s", type(exc).__name__, str(exc)[:200])
        body = history_store.empty_performance(error="performance_unavailable")
        body["user_id"] = user["id"]
        return body
    body["user_id"] = user["id"]
    return body


@app.post("/api/performance/track")
def track_performance(req: TrackRequest, request: Request):
    """종목 하나를 **로그인한 계정의** 추적 목록에 넣는다(추천 카드의 "📌 추적 추가").

    세션 토큰이 없으면 401이다(계정별로 성적표가 따로 쌓인다). DB 쓰기 경로이므로 IP별 분당
    한도(`TRACK_RATE_PER_MIN`, 기본 60)를 넘기면 429다.

    - `entry_price`가 없거나 0 이하면 **실시간 현재가(네이버·Finnhub)를 먼저** 받아 채운다.
      실시간가를 못 받을 때만 최근 일봉 종가로 폴백하고, 둘 다 실패하면 400(잘못된 티커).
    - 요청으로 온 `entry_price`는 그대로 쓴다(실시간 조회를 하지 않는다 — 기존 동작 유지).
    - 같은 날 같은 `(티커, 전략)`을 다시 넣으면 새 행을 만들지 않고 기존 행을 돌려준다.
    - 응답: `{"ok": true, "created": bool, "pick": {id, ticker, ..., criteria}}`
      + `entry_price_source`: 이 요청이 서버에서 진입가를 조회했을 때 그 출처
      (`naver_realtime`/`finnhub_quote`/`daily_close`, 클라이언트가 값을 보냈거나 기존 행을
      돌려준 경우 null) — 기존 클라이언트는 무시해도 된다.
    """
    user = _paper_user(request)
    _enforce_rate(request, "track", _rate_limit_per_min("TRACK_RATE_PER_MIN", 60))
    ticker = (req.ticker or "").strip().upper()
    if not ticker:
        raise HTTPException(status_code=400, detail="ticker_required")
    if not _TICKER_RE.match(ticker):
        raise HTTPException(status_code=400, detail="invalid_ticker")

    entry = req.entry_price
    if entry is not None and (not math.isfinite(entry) or entry <= 0):
        entry = None  # NaN·inf·0·음수는 "값 없음"으로 보고 서버가 채운다
    entry_source = None
    if entry is None:
        # 성적표 현재가와 같은 우선순위: 실시간 시세 → (실패 종목만) 일봉 종가.
        try:
            prices, sources, _ = history_store.resolve_current_prices([ticker])
            price = prices.get(ticker)
            entry_source = sources.get(ticker)
        except Exception as exc:  # 가격 조회가 죽어도 400으로 깔끔하게 끝낸다
            logger.warning("추적 진입가 조회 실패 %s: %s", ticker, type(exc).__name__)
            price = None
            entry_source = None
        if not price or price <= 0:
            raise HTTPException(status_code=400, detail="invalid_ticker")
        entry = float(price)
        logger.info("추적 진입가 %s=%.4f (source=%s)", ticker, entry, entry_source)

    try:
        out = history_store.record_pick(
            ticker=ticker,
            entry_price=entry,
            strategy=req.strategy or "",
            mode=req.mode or "watchlist",
            criteria=req.criteria or "",
            quant_score=req.quant_score,
            user_id=user["id"],
        )
    except Exception as exc:
        logger.warning("추적 저장 실패 %s(user %s): %s: %s", ticker, user["id"],
                       type(exc).__name__, str(exc)[:200])
        raise HTTPException(status_code=503, detail="storage_unavailable")

    if not out.get("pick"):
        # 저장은 됐는데 행을 못 읽은 경우(경합 등) — 클라이언트가 id를 못 받으므로 재시도를 유도한다.
        raise HTTPException(status_code=503, detail="track_unavailable")
    # 진입가 출처는 "이 요청이 실제로 저장한 값"에만 붙인다(중복이면 기존 행의 진입가가 남는다).
    return {"ok": True, "created": out["created"], "pick": out["pick"],
            "backend": out.get("backend"),
            "entry_price_source": entry_source if out["created"] else None}


@app.delete("/api/performance/{pick_id}")
def delete_performance_pick(pick_id: int, request: Request):
    """성적표 행 **하나만** 지운다. 없으면 404.

    **자기 기록**만 지울 수 있고, 관리자는 모든 기록을 지울 수 있다. 남의 기록을 지정하면 403,
    없는 행이면 404다(토큰이 없으면 401). 되돌릴 수 없는 동작이다.
    응답: `{"ok": true, "deleted_id": pick_id}`
    """
    user = _paper_user(request)
    try:
        owner = history_store.pick_owner(pick_id)
    except Exception as exc:
        logger.warning("추적 소유자 조회 실패 id=%s: %s: %s", pick_id, type(exc).__name__,
                       str(exc)[:200])
        raise HTTPException(status_code=503, detail="storage_unavailable")
    if owner is None:
        raise HTTPException(status_code=404, detail="pick_not_found")
    is_admin = bool(user.get("is_admin"))
    if owner != int(user["id"]) and not is_admin:
        raise HTTPException(status_code=403, detail={
            "code": "not_owner", "message": "내 성적표 기록만 지울 수 있어요."})
    try:
        deleted = history_store.delete_pick(pick_id, user_id=None if is_admin else user["id"])
    except Exception as exc:
        logger.warning("추적 삭제 실패 id=%s: %s: %s", pick_id, type(exc).__name__, str(exc)[:200])
        raise HTTPException(status_code=503, detail="storage_unavailable")
    if not deleted:
        raise HTTPException(status_code=404, detail="pick_not_found")
    return {"ok": True, "deleted_id": pick_id}


@app.get("/api/stock/{ticker}")
def get_stock_detail(ticker: str, request: Request):
    """종목 상세 — 현재가·지지/저항·분기 실적·최근 종가.

    `ticker`는 앱·웹이 이미 검증한 값이지만, 이 경로는 **로그인 없이** 열려 있고 받은 문자열을
    그대로 야후 조회(`yf.Ticker`, 일봉·분기실적)에 넣는다. 그래서 티커 형식을 강제하고 IP별
    분당 한도(`STOCK_DETAIL_RATE_PER_MIN`, 기본 60)를 걸어, 외부인이 이상한 문자열·반복 호출로
    업스트림 쿼터와 인스턴스를 긁지 못하게 막는다.
    """
    sym = (ticker or "").strip().upper()
    if not _TICKER_RE.match(sym):
        raise HTTPException(status_code=400, detail={
            "code": "invalid_ticker",
            "message": "티커 형식이 올바르지 않아요(예: NVDA · 005930.KS).",
        })
    _enforce_rate(request, "stock_detail",
                  _rate_limit_per_min("STOCK_DETAIL_RATE_PER_MIN", 60))
    tk = yf.Ticker(sym)
    hist = stock_tools.get_history(sym, "3mo")
    close = hist["Close"] if hist is not None and not hist.empty else pd.Series(dtype=float)

    levels = {}
    history = []
    if not close.empty:
        tail = close.tail(60)
        history = [{"date": str(stamp)[:10], "close": round(float(value), 4)}
                   for stamp, value in tail.items() if not pd.isna(value)]
    if not close.empty:
        levels = {
            "current": round(float(close.iloc[-1]), 2),
            "resistance_60d": round(float(hist["High"].max()), 2),
            "support_60d": round(float(hist["Low"].min()), 2),
            "ma20": round(float(close.tail(20).mean()), 2),
        }

    quarters = []
    try:
        q = tk.quarterly_income_stmt
        if q is not None and not q.empty:
            for col in list(q.columns)[:4]:
                rev = q.loc["Total Revenue", col] if "Total Revenue" in q.index else None
                op = q.loc["Operating Income", col] if "Operating Income" in q.index else None
                net = q.loc["Net Income", col] if "Net Income" in q.index else None
                quarters.append({
                    "quarter": col.strftime("%Y-%m"),
                    "revenue_m": None if pd.isna(rev) else round(float(rev) / 1e6, 1),
                    "operating_m": None if pd.isna(op) else round(float(op) / 1e6, 1),
                    "net_m": None if pd.isna(net) else round(float(net) / 1e6, 1),
                })
    except Exception:
        quarters = []

    currency = naver_finance.currency_for(sym)
    # 장중이면 상세 화면의 현재가도 실시간 시세로 맞춘다(실패하면 일봉 종가 유지).
    price_source = "daily_close"
    try:
        quote = realtime_quotes.get_prices([sym]).get(sym) or {}
        live = quote.get("price")
        if live is not None and float(live) > 0 and levels:
            levels["current"] = round(float(live), 2)
            price_source = realtime_quotes.source_of(quote)
    except Exception as exc:  # 상세 화면이 실시간 시세 때문에 500이 되지 않게
        logger.warning("%s: 상세 실시간 시세 실패 → %s: %s", sym, type(exc).__name__, str(exc)[:120])
    name = None
    if currency == "KRW":
        try:
            name = naver_finance.display_name(sym)  # 내장 목록 우선(없으면 네이버 1회 조회)
        except Exception:
            name = None

    return _json_safe({"ticker": sym, "name": name, "currency": currency,
                       "levels": levels, "quarters": quarters, "price_source": price_source,
                       # 보유 종목 카드의 미니 그래프용 최근 종가(최대 60개) — 기존 필드는 그대로 둔다
                       "history": history})


# --- AI 모의투자(페이퍼 트레이딩) ------------------------------------------------
# 계좌·포지션·체결·수익률 스냅샷은 paper_store(성적표와 같은 DB, 별도 테이블)에,
# 매매 로직(환율·후보·매도/매수 판단·현금 한도)은 paper_trading에 있다. 여기서는
# Gemini 호출을 paper_trading에 넘겨 주고(ai_call), HTTP 표면만 만든다.


def _gemini_text(prompt: str) -> str | None:
    """모의투자 판단용 Gemini 호출 — 모델·타임아웃·예산 규칙은 스크리닝 분석과 같은 것을 쓴다.

    실패하면 None을 돌려주고, 호출부(paper_trading)는 정량 점수 폴백으로 내려간다.
    """
    queue = list(_gemini_model_plan())
    deadline = time.time() + GEMINI_TOTAL_BUDGET_MS / 1000.0
    thinking_budget = GEMINI_THINKING_BUDGET
    while queue:
        model, budget_ms = queue.pop(0)
        remaining_ms = int((deadline - time.time()) * 1000)
        if remaining_ms < 3000:
            break
        try:
            client = _gemini_client(min(budget_ms, remaining_ms))
            config = types.GenerateContentConfig(temperature=0)
            if thinking_budget is not None:
                try:
                    config.thinking_config = types.ThinkingConfig(thinking_budget=thinking_budget)
                except Exception:  # 사고 설정을 모르는 SDK — 기본값으로 둔다
                    pass
            res = client.models.generate_content(model=model, contents=prompt, config=config)
            text = (getattr(res, "text", "") or "").strip()
            if text:
                return text
        except Exception as exc:
            logger.warning("모의투자 Gemini 실패(%s) → %s: %s", model, type(exc).__name__, str(exc)[:200])
            if _thinking_rejected(exc) and thinking_budget is not None:
                thinking_budget = None
                queue.insert(0, (model, budget_ms))
                continue
            if not _retryable_gemini_error(exc):
                break
            time.sleep(0.3)
    return None


def _paper_ai_call(prompt: str) -> str | None:
    """paper_trading에 넘기는 AI 판단 함수(자동 루프에서도 같은 함수를 쓴다)."""
    return _gemini_text(prompt)


# 주식 질문은 관리자만 하루 제한을 면제하고, 그 밖에는 하루 ASK_DAILY_LIMIT회(기본 1회)다.
ASK_DAILY_LIMIT = max(1, int(os.environ.get("ASK_DAILY_LIMIT", "1")))
ASK_DAILY_MESSAGE = "일반 사용자는 하루 1회만 주식 질문을 이용할 수 있어요. 내일 다시 이용해 주세요."


def _ask_caller(request: Request) -> dict | None:
    """`Authorization: Bearer <모의투자 세션 토큰>` → 유저(관리자 여부 포함). 없거나 틀리면 None.

    로그인 화면이 없는 주식 질문도 **관리자만** 하루 1회 제한에서 빼 주기 위해 세션을 읽는다.
    서명이 틀리거나 만료된 토큰은 로그인하지 않은 손님으로 본다(401로 막지 않는다).
    """
    raw = (request.headers.get("authorization") or "").strip()
    token = raw[7:].strip() if raw.lower().startswith("bearer ") else ""
    if not token:
        token = (request.headers.get(paper_auth.HEADER_NAME) or "").strip()
    if not token:
        return None
    payload = paper_auth.verify_token(token)
    if not payload:
        return None
    caller = {"id": int(payload["user_id"]), "nickname": payload.get("nickname") or "",
              "is_admin": bool(payload.get("is_admin"))}
    presence.touch(caller["id"])   # 🟢 주식 질문도 접속 활동이다(스로틀됨).
    return caller


def _ask_usage_keys(request: Request, caller: dict | None) -> list[str]:
    """일일 사용량 키 — 로그인 유저 키 + IP 키를 함께 본다(기기 변경·같은 IP 연타 모두 차단).

    IP는 레이트 리밋과 같은 `_client_key`(X-Forwarded-For의 마지막 값)를 쓴다. 예전에는
    `request.client.host`를 썼는데, Render 같은 리버스 프록시 뒤에서 그 값은 **프록시 주소**라
    모든 사용자가 `ip:` 키 하나로 묶였다 — 한 사람이 오늘 1회를 쓰면 다른 사람이 전부 429가
    되는(지인 계정이면 첫 질문부터 막히는) 버그였다(2026-12-16 수정).
    """
    keys: list[str] = []
    if caller:
        keys.append(f"user:{int(caller['id'])}")
    keys.append(f"ip:{_client_key(request)}")
    return keys


def _claim_ask_quota(request: Request, caller: dict | None) -> tuple[list[str] | None, str]:
    """오늘 사용 횟수를 차감한다. 관리자는 면제(None). 한도 초과면 429.

    DB 장애 등으로 카운트를 못 쓰면 **막지 않고 통과**시킨다(질문 기능이 저장소 때문에 죽지 않게).
    반환: (되돌릴 때 쓸 키 목록 또는 None(면제), 오늘 날짜)
    """
    today = paper_store.kst_today_str()
    if caller and caller.get("is_admin"):
        return None, today
    keys = _ask_usage_keys(request, caller)
    try:
        allowed, blocked_key = paper_store.claim_daily_usage(today, keys, ASK_DAILY_LIMIT)
    except Exception as exc:
        logger.warning("주식 질문 사용량 확인 실패(제한 없이 통과): %s: %s",
                       type(exc).__name__, str(exc)[:160])
        return None, today
    if not allowed:
        logger.info("주식 질문 일일 제한: %s (key=%s)", caller.get("nickname") if caller else "비로그인",
                    blocked_key)
        raise HTTPException(status_code=429, detail={
            "code": "ask_daily_limit",
            "message": ASK_DAILY_MESSAGE,
            "limit": ASK_DAILY_LIMIT,
        })
    return keys, today


def _release_ask_quota(keys: list[str] | None, today: str) -> None:
    """차감한 횟수를 되돌린다(404·실패한 요청은 오늘 횟수를 쓰지 않는다)."""
    if keys:
        paper_store.release_daily_usage(today, keys)


@app.post("/api/stock/ask")
def ask_stock(req: AskStockRequest, request: Request):
    """🔍 주식 질문 — 종목명·티커·자연어 질문 하나로 실제 수치 + AI 판단 카드를 만든다.

    S&P 500·코스피 200 목록에 없는 종목(코스닥·미국 중소형주·ETF·ADR)도 대상이다.
    흐름: 티커 해석(정적 이름·별칭 → 네이버 → Yahoo → Gemini 추정) → 최신 지표·재무 조회
    → 정량 점수 → Gemini 판단(`매수`/`매도`/`관망`·추천지수·근거·리스크).

    Gemini를 부르는 비용 경로라 IP별 분당 한도(`ASK_RATE_PER_MIN`, 기본 20)를 넘기면 429다.
    AI가 실패해도 정량 점수 폴백 카드를 200으로 돌려주고, 종목을 못 찾았을 때만 404다.
    """
    _enforce_rate(request, "ask", _rate_limit_per_min("ASK_RATE_PER_MIN", 20))
    query = (req.query or "").strip()
    ticker = (req.ticker or "").strip()
    if not query and not ticker:
        raise HTTPException(status_code=400, detail={
            "code": "query_required",
            "message": "종목 이름이나 티커, 또는 질문을 입력해 주세요.",
        })
    # 관리자는 무제한, 일반 사용자·비로그인은 하루 ASK_DAILY_LIMIT회(KST 날짜 기준, DB 영속).
    # 입력 오류(400)나 종목 미발견(404)·실패(503)는 횟수를 쓰지 않는다(아래에서 되돌린다).
    caller = _ask_caller(request)
    quota_keys, today = _claim_ask_quota(request, caller)
    try:
        result = stock_ask.answer(query, ai_call=_gemini_text, ticker=ticker or None)
    except Exception as exc:  # 새 기능 하나가 500으로 죽지 않게 — 정량 폴백과 같은 안내를 준다
        _release_ask_quota(quota_keys, today)
        logger.exception("주식 질문 처리 실패: %s", exc)
        _record_error(uuid.uuid4().hex[:8], "POST /api/stock/ask", exc)
        raise HTTPException(status_code=503, detail={
            "code": "ask_unavailable",
            "message": "지금은 분석하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        })
    if not result.get("found"):
        _release_ask_quota(quota_keys, today)
        raise HTTPException(status_code=404, detail={
            "code": "ticker_not_found",
            "message": "질문에서 종목을 찾지 못했어요. 종목 이름이나 티커를 함께 적어 주세요.",
            "candidates": result.get("candidates") or [],
        })
    return _json_safe(result)


# --- 닉네임 + 4자리 PIN 인증 --------------------------------------------------
# 모든 모의투자·브로커 API는 `X-Paper-User-Token`(닉네임 + PIN 로그인이 발급한 서명 토큰)으로만
# 통과한다. 토큰이 없는 요청은 **401**이다 — 2026-11-27 이전에는 헤더가 없으면 기본 관리자
# (user 1 = 현우님 계좌)로 폴백했는데, 그 구멍으로 누구나 현우님 계좌를 읽고 매매·리셋·키 등록을
# 할 수 있었다. 구버전 앱(v2.10 이하)·토큰 없는 웹은 이제 로그인 화면을 거쳐야 한다.

def _session_token(request: Request) -> str:
    """요청의 세션 토큰 — `X-Paper-User-Token` 또는 `Authorization: Bearer <token>`.

    앱·웹은 예전부터 `X-Paper-User-Token`을 쓰고, 스크리너·성적표 API는 관례대로
    `Authorization: Bearer`도 받는다(둘 다 같은 서명 토큰이다).
    """
    token = (request.headers.get(paper_auth.HEADER_NAME)
             or request.headers.get("x-paper-user-token") or "").strip()
    if token:
        return token
    raw = (request.headers.get("authorization") or "").strip()
    parts = raw.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def _paper_user(request: Request) -> dict:
    """요청 헤더의 세션 토큰 → 유저. 토큰이 없거나 서명·만료가 틀리면 **401**."""
    token = _session_token(request)
    if not token:
        raise HTTPException(status_code=401, detail={
            "code": "paper_token_required",
            "message": "닉네임과 PIN으로 로그인해 주세요.",
        })
    payload = paper_auth.verify_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail={
            "code": "paper_token_invalid",
            "message": "로그인이 만료됐어요. 닉네임과 PIN으로 다시 로그인해 주세요.",
        })
    # 서명이 확인된 토큰의 값만 쓴다 — 요청마다 DB를 열지 않아 status가 빨라진다.
    user = {"id": payload["user_id"], "nickname": payload["nickname"],
            "is_admin": payload["is_admin"]}
    # 🟢 접속 중 표시 — 인증된 요청이면 마지막 활동 시각을 남긴다(15초 스로틀, 실패해도 무시).
    presence.touch(user["id"])
    return user


def _paper_value_error(exc: ValueError) -> HTTPException:
    """모의투자 ValueError → HTTP 오류. 지워진 계정의 토큰은 401로 돌려보낸다."""
    if str(exc) == "user_not_found":
        return HTTPException(status_code=401, detail={
            "code": "paper_token_invalid",
            "message": "이 계정은 삭제됐어요. 닉네임과 PIN으로 다시 로그인해 주세요.",
        })
    return HTTPException(status_code=400, detail=str(exc))


def _paper_target(me: dict, *, user_id: int | None = None,
                  account_id: int | None = None) -> tuple[int, bool]:
    """설정·조회 대상 유저 id와 본인 여부.

    대상을 지정하지 않으면 본인이다. 다른 유저(또는 다른 유저의 계좌)를 지정하면 관리자만
    허용하고 비관리자면 403이다. 없는 계좌를 지정하면 404다.
    """
    target = int(me["id"])
    if account_id is not None:
        owner = paper_store.account_owner(account_id)
        if not owner:
            raise HTTPException(status_code=404, detail={
                "code": "account_not_found", "message": "그 계좌를 찾지 못했어요."})
        target = int(owner["user_id"])
    elif user_id is not None:
        target = int(user_id)
    is_self = target == int(me["id"])
    if not is_self and not me.get("is_admin"):
        raise HTTPException(status_code=403, detail={
            "code": "admin_only", "message": "다른 계정은 관리자만 볼 수 있어요."})
    return target, is_self


def _paper_admin(request: Request, message: str | None = None) -> dict:
    """관리자 전용 — 토큰이 없으면 401, 지인(비관리자) 토큰이면 403."""
    user = _paper_user(request)
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail={
            "code": "admin_only",
            "message": message or "실제 계좌 연동은 관리자 계정에서만 할 수 있어요.",
        })
    return user


def _admin_pin_claim_allowed(request: Request) -> bool:
    """PIN 없는 관리자 계정의 "첫 PIN 설정"을 이 요청에 허용해도 되는가(F1).

    로컬(루프백)에서 직접 부를 때만 허용한다. 운영 서버는 리버스 프록시를 거치므로
    요청 클라이언트가 루프백일 수 없다 → 인터넷 너구리가 `{"nickname":"현우","pin":"0000"}`
    한 번으로 관리자를 선점할 수 없다. 운영에서는 `ADMIN_PIN` 환경변수로 잠근다.
    """
    host = (request.client.host if request.client else "") or ""
    return host in {"127.0.0.1", "::1", "localhost"}


class PaperAuthRequest(BaseModel):
    """`POST /api/paper/auth` — 닉네임 + 4자리 PIN, `mode`로 로그인과 회원가입을 나눈다.

    - `mode="login"`(웹·앱 로그인 탭): 모르는 닉네임이면 **가입하지 않고** 404(`account_not_found`).
    - `mode="register"`(회원가입 탭): 이미 있는 닉네임이면 409(`nickname_taken`).
    - `mode`를 안 보내면(구버전 앱) 예전처럼 모르는 닉네임이면 새 계정·계좌(미국·한국 각 100만 원)를 만든다.
    """

    nickname: str | None = None
    pin: str | None = None
    mode: str | None = None


@app.post("/api/paper/auth")
def paper_auth_login(req: PaperAuthRequest, request: Request):
    """닉네임 + 4자리 PIN → `token`(서명된 세션) + `{user_id, nickname, is_admin}`.

    `mode=login`은 없는 닉네임을 가입시키지 않고(404), `mode=register`는 있는 닉네임을 거절한다(409).
    "mode"가 비었으면 구버전 앱과 같은 동작(모르는 닉네임이면 가입)이다.
    """
    try:
        user, created = paper_auth.authenticate(
            req.nickname, req.pin, admin_bootstrap=_admin_pin_claim_allowed(request),
            mode=req.mode)
    except paper_auth.AuthError as exc:
        raise _paper_auth_error(exc) from exc
    except Exception as exc:
        logger.exception("모의투자 로그인 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "auth_storage_unavailable",
            "message": "로그인 저장소에 연결하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        })
    token, exp = paper_auth.sign_token(user)
    logger.info("모의투자 %s: #%s %s (신규=%s)", "회원가입" if created else "로그인",
                user.get("id"), user.get("nickname"), created)
    return {"ok": True, "token": token, "expires_in": max(0, exp - int(time.time())),
            "user": paper_auth.public_user(user), "created": created,
            "mode": str(req.mode or "auto").strip().lower() or "auto"}


def _paper_auth_error(exc: paper_auth.AuthError) -> HTTPException:
    """`AuthError` → HTTP 응답(상태·`code`·사람이 읽는 문장). PIN 원문은 담지 않는다."""
    return HTTPException(status_code=exc.status,
                         detail={"code": exc.code, "message": exc.message})


class PaperPasswordRequest(BaseModel):
    """`POST /api/paper/password` — 본인 PIN 변경 또는 (관리자만) 다른 계정 PIN 재설정.

    - 본인: `current_pin` + `new_pin`. 현재 PIN이 틀리면 401이다.
    - 관리자: `user_id`(또는 `account_id`·`nickname`)로 대상을 지정하고 `new_pin`만 보낸다.
    """

    current_pin: str | None = None
    new_pin: str | None = None
    user_id: int | None = None
    account_id: int | None = None
    nickname: str | None = None


@app.post("/api/paper/password")
def paper_password(req: PaperPasswordRequest, request: Request):
    """PIN 변경(본인) / PIN 재설정(관리자가 다른 계정).

    대상 계정을 지정하지 않으면 **자기 PIN**을 바꾸는 것이다(현재 PIN 필수). 다른 계정을
    지정하려면 관리자 세션이 필요하다(미인증 401 · 비관리자 403). 관리자 본인 계정은
    본인 변경 경로로만 바꿀 수 있다.
    """
    me = _paper_user(request)
    target_id = int(me["id"])
    target_nick: str | None = None
    if req.account_id is not None:
        owner = paper_store.account_owner(req.account_id)
        if not owner:
            raise HTTPException(status_code=404, detail={
                "code": "account_not_found", "message": "그 계좌를 찾지 못했어요."})
        target_id, target_nick = int(owner["user_id"]), owner["nickname"] or None
    elif req.user_id is not None:
        target_id = int(req.user_id)
    elif (req.nickname or "").strip():
        found = paper_auth.get_user_by_nickname(req.nickname)
        if not found:
            raise HTTPException(status_code=404, detail={
                "code": "user_not_found", "message": "그 닉네임을 찾지 못했어요."})
        target_id, target_nick = int(found["id"]), found.get("nickname")

    is_self = target_id == int(me["id"])
    if not is_self and not me.get("is_admin"):
        raise HTTPException(status_code=403, detail={
            "code": "admin_only", "message": "다른 계정의 PIN은 관리자만 바꿀 수 있어요."})
    try:
        if is_self:
            user = paper_auth.change_pin(target_id, req.current_pin, req.new_pin or "")
        else:
            user = paper_auth.reset_user_pin(target_id, req.new_pin or "")
    except paper_auth.AuthError as exc:
        raise _paper_auth_error(exc) from exc
    except Exception as exc:
        logger.exception("PIN 변경 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "auth_storage_unavailable",
            "message": "PIN을 바꾸지 못했어요. 잠시 뒤 다시 시도해 주세요."})
    logger.info("모의투자 PIN %s: #%s (요청자 #%s)", "변경" if is_self else "재설정(관리자)",
                target_id, me["id"])
    return {"ok": True, "changed": True, "self": is_self,
            "user": paper_auth.public_user(user),
            "target": {"user_id": target_id,
                       "nickname": (user or {}).get("nickname") or target_nick}}


@app.delete("/api/paper/accounts/{account_id}")
def paper_delete_account(account_id: str, request: Request):
    """관리자가 다른 지인의 모의투자 계정을 **통째로** 삭제한다(되돌릴 수 없음).

    `account_id`는 미국·한국 어느 쪽 계좌든 된다 — 그 주인의 계정 전체(두 계좌·보유·체결·
    수익률 스냅샷·FCM 기기 토큰·사용자 행)를 한 트랜잭션으로 지운다. 관리자 계정(본인 포함)은
    지울 수 없다. 미인증 401 · 비관리자 403 · 없는 계좌 404 · 관리자 계정 400(`cannot_delete_admin`).
    """
    admin = _paper_admin(request, "계정 삭제는 관리자 계정에서만 할 수 있어요.")
    owner = paper_store.account_owner(account_id)
    if not owner:
        raise HTTPException(status_code=404, detail={
            "code": "account_not_found", "message": "그 계좌를 찾지 못했어요."})
    if owner.get("is_admin") or int(owner["user_id"]) == int(admin["id"]):
        raise HTTPException(status_code=400, detail={
            "code": "cannot_delete_admin", "message": "관리자 계정은 삭제할 수 없어요."})
    try:
        result = paper_store.delete_user_accounts(owner["user_id"])
        try:  # 그 계정의 경매 게임 계좌·입찰·보유도 함께 정리한다(모의투자와 별도 테이블)
            result["auction"] = auction_store.delete_user(owner["user_id"])
            auction.clear_caches()
        except Exception as exc:
            logger.warning("경매 계정 정리 실패(user %s): %s: %s", owner["user_id"],
                           type(exc).__name__, str(exc)[:160])
        try:  # 그 계정의 스크리너 추천·성적표 기록도 함께 정리한다
            result["recommendations_removed"] = history_store.delete_user_recommendations(
                owner["user_id"])
        except Exception as exc:
            logger.warning("계정 추천 기록 정리 실패(user %s): %s: %s", owner["user_id"],
                           type(exc).__name__, str(exc)[:160])
    except Exception as exc:
        logger.exception("모의투자 계정 삭제 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "계정을 삭제하지 못했어요. 잠시 뒤 다시 시도해 주세요."})
    paper_trading.clear_caches()   # 랭킹·상태 캐시에서 지운 계정을 바로 빼낸다
    logger.info("모의투자 계정 삭제: #%s %s (관리자 #%s)",
                owner["user_id"], owner.get("nickname") or "", admin["id"])
    return {"ok": True, "deleted_user_id": int(owner["user_id"]),
            "nickname": owner.get("nickname") or "",
            "account_ids": result.get("account_ids") or [],
            "recommendations_removed": int(result.get("recommendations_removed") or 0),
            "deleted": result.get("deleted") or {}}


class PaperAdminGrantRequest(BaseModel):
    """`POST /api/paper/admin/grant-cash` — 관리자의 시드 보너스 지급(관리자 토큰 필수).

    `user_id`: 받는 지인, `market`: "US"|"KR", `amount_krw`: 1천 원~10억 원, `memo`: 선택 메모.
    """

    user_id: int
    market: str | None = None
    amount_krw: float
    memo: str | None = None


class PaperAdminSeedRequest(BaseModel):
    """`POST /api/paper/admin/set-seed` — 관리자가 계좌의 시작 시드(기준 원금)를 정한다.

    `reset=false`면 보유 종목은 두고 현금을 차액만큼 맞추고, `reset=true`면 그 계좌를 지우고
    새 시드로 다시 시작한다.
    """

    user_id: int
    market: str | None = None
    seed_krw: float
    reset: bool = False


class PaperAdminAccountSettingsRequest(BaseModel):
    """`POST /api/paper/admin/account-settings` — 계좌별 v2.23·v2.25 설정(관리자 토큰 필수).

    - `allow_min_one_share`: 배정액이 1주 값보다 작아도 1주를 사는 옵션(한국 계좌만).
    - `allow_trade_edit`: 그 계좌의 매수 체결 **실제 체결가 수정** 허용(기본 꺼짐).
    - `auto_grant_enabled` / `auto_grant_krw` / `auto_grant_day`: 월 정기 자동 시드(ON/OFF·금액·지급일 1~28).
    보낸 값만 바꾼다(생략한 항목은 그대로).
    """

    user_id: int
    market: str | None = None
    allow_min_one_share: bool | None = None
    allow_trade_edit: bool | None = None
    auto_grant_enabled: bool | None = None
    auto_grant_krw: float | None = None
    auto_grant_day: int | None = None


def _paper_admin_value_error(exc: ValueError) -> HTTPException:
    """관리자 시드 API의 `ValueError` → HTTP 오류(사람이 읽는 문장)."""
    code = str(exc)
    if code == "user_not_found":
        return HTTPException(status_code=404, detail={
            "code": "user_not_found", "message": "그 지인의 계좌를 찾지 못했어요."})
    if code == "market_invalid":
        return HTTPException(status_code=400, detail={
            "code": "market_invalid", "message": "시장은 US 또는 KR이어야 합니다."})
    if code in ("grant_amount_invalid", "initial_cash_krw_invalid"):
        return HTTPException(status_code=400, detail={
            "code": code, "message": "금액을 숫자로 입력해 주세요."})
    if code == "grant_amount_out_of_range":
        return HTTPException(status_code=400, detail={
            "code": code,
            "message": "한 번에 1천 원~10억 원 사이로 넣어 주세요.",
        })
    if code == "initial_cash_krw_out_of_range":
        return HTTPException(status_code=400, detail={
            "code": code,
            "message": "시드머니는 1만 원~10억 원 사이로 설정해 주세요.",
        })
    if code == "cash_below_zero":
        return HTTPException(status_code=400, detail={
            "code": "cash_below_zero",
            "message": "보유 현금보다 크게 줄일 수 없어요. 초기화를 함께 켜 주세요.",
        })
    if code == "run_in_progress":
        return HTTPException(status_code=409, detail={
            "code": "run_in_progress", "message": "AI 매매가 실행 중입니다. 끝난 뒤 다시 시도해 주세요."})
    if code == "min_one_share_kr_only":
        return HTTPException(status_code=400, detail={
            "code": code, "message": "소액 1주 보정은 한국 계좌에서만 켤 수 있어요."})
    if code in ("auto_grant_amount_out_of_range", "auto_grant_amount_invalid"):
        return HTTPException(status_code=400, detail={
            "code": code, "message": "월 자동 시드는 1,000원 ~ 10억 원 사이로 정해 주세요."})
    if code == "auto_grant_day_out_of_range":
        return HTTPException(status_code=400, detail={
            "code": code, "message": "지급일은 1일 ~ 28일 사이로 정해 주세요."})
    return HTTPException(status_code=400, detail={"code": code, "message": code})


@app.get("/api/paper/admin/users")
def paper_admin_users(request: Request, fresh: bool = False):
    """🛠️ 관리자 — 가입한 모든 유저와 두 계좌의 현금·기준 시드·총자산·AI 모드 + 최근 지급 기록.

    관리자 토큰 필수(미인증 401 · 비관리자 403). 숫자는 🏆 랭킹과 같은 평가(90초 캐시)이고,
    `fresh=true`면 시세를 새로 받아 다시 계산한다. 맞춤 전략·규칙 **원문**은 담지 않는다.
    """
    _paper_admin(request, "관리자 페이지는 관리자 계정에서만 열 수 있어요.")
    try:
        body = paper_trading.admin_users(fresh=bool(fresh))
        body["grants"] = paper_store.list_grants(limit=20)
        presence.decorate_admin_users(body)
    except Exception as exc:
        logger.exception("관리자 유저 목록 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "유저 목록을 불러오지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    return body


@app.get("/api/paper/admin/grants")
def paper_admin_grants(request: Request, limit: int = 20, user_id: int | None = None):
    """🛠️ 관리자 — 시드 지급 기록(최신순). `user_id`로 한 지인 것만 볼 수 있다."""
    _paper_admin(request, "지급 기록은 관리자만 볼 수 있어요.")
    try:
        rows = paper_store.list_grants(limit=limit, user_id=user_id)
    except Exception as exc:
        logger.exception("시드 지급 기록 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "지급 기록을 불러오지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    return {"ok": True, "grants": rows, "count": len(rows)}


@app.post("/api/paper/admin/grant-cash")
def paper_admin_grant_cash(req: PaperAdminGrantRequest, request: Request):
    """🛠️ 관리자 — 한 지인 계좌에 **현금 보너스**를 준다(현금 + 기준 원금을 함께 증액).

    기준 원금도 같이 올리므로 그 계좌의 수익률이 거짓으로 부풀지 않는다. 지급은
    `paper_admin_grants`에 기록된다(누가·언제·얼마·메모). 미인증 401 · 비관리자 403.
    """
    admin = _paper_admin(request, "시드 지급은 관리자 계정에서만 할 수 있어요.")
    try:
        result = paper_store.grant_cash(
            req.user_id, market=req.market or "US", amount_krw=req.amount_krw,
            memo=req.memo, admin_id=admin["id"])
    except ValueError as exc:
        raise _paper_admin_value_error(exc) from exc
    except Exception as exc:
        logger.exception("시드 지급 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "시드를 지급하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    # 그 계좌의 상태 캐시와 랭킹 캐시를 버려 지급 금액이 바로 보이게 한다.
    paper_trading.invalidate_status_cache()
    paper_trading.invalidate_rank_cache()
    logger.info("모의투자 시드 지급 API: #%s %s +₩%.0f (관리자 #%s)",
                req.user_id, result.get("market"), float(req.amount_krw), admin["id"])
    return {"ok": True, **result, "grants": paper_store.list_grants(limit=10)}


@app.post("/api/paper/admin/set-seed")
def paper_admin_set_seed(req: PaperAdminSeedRequest, request: Request):
    """🛠️ 관리자 — 한 지인 계좌의 시작 시드를 정하거나 **100만 원으로 고정**한다.

    `reset=false`면 보유 종목은 두고 기준 원금·현금을 차액만큼 맞추며,
    `reset=true`면 그 계좌의 보유·체결을 지우고 새 시드로 다시 시작한다(실행 중이면 409).
    일반 유저는 이 경로를 쓸 수 없다(미인증 401 · 비관리자 403).
    """
    admin = _paper_admin(request, "시드 설정은 관리자 계정에서만 할 수 있어요.")
    try:
        result = paper_trading.admin_set_seed(
            req.user_id, market=req.market or "US", seed_krw=req.seed_krw, reset=bool(req.reset))
    except ValueError as exc:
        raise _paper_admin_value_error(exc) from exc
    except Exception as exc:
        logger.exception("관리자 시드 설정 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "시드를 바꾸지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    paper_trading.invalidate_status_cache()
    paper_trading.invalidate_rank_cache()
    logger.info("모의투자 시드 설정 API: #%s %s ₩%.0f (관리자 #%s, 초기화=%s)",
                req.user_id, result.get("market"), float(req.seed_krw), admin["id"],
                bool(req.reset))
    return {"ok": True, **result,
            "status": paper_trading.status(market=result.get("market") or "US",
                                           use_cache=False, user_id=int(req.user_id),
                                           include_broker=True)}


@app.post("/api/paper/admin/account-settings")
def paper_admin_account_settings(req: PaperAdminAccountSettingsRequest, request: Request):
    """🛠️ 관리자 — 계좌별 소액 1주 보정 · 월 정기 자동 시드 · 체결가 수정 설정(v2.23·v2.25).

    예: 민우 계정의 한국 계좌만 `allow_min_one_share=true`, `auto_grant_enabled=true`,
    `auto_grant_krw=200000`, `auto_grant_day=1`로 두면 그 계좌만 매달 20만 원이 들어오고
    1주 값이 배정액보다 커도 1주는 체결된다. `allow_trade_edit=true`면 그 계좌의 매수 체결
    실제 체결가를 모의투자 화면에서 고칠 수 있다. 관리자 토큰 필수(401/403).
    """
    admin = _paper_admin(request, "계좌 설정은 관리자 계정에서만 바꿀 수 있어요.")
    try:
        result = paper_trading.admin_account_settings(
            req.user_id, market=req.market or "KR",
            allow_min_one_share=req.allow_min_one_share,
            allow_trade_edit=req.allow_trade_edit,
            auto_grant_enabled=req.auto_grant_enabled,
            auto_grant_krw=req.auto_grant_krw,
            auto_grant_day=req.auto_grant_day,
        )
    except ValueError as exc:
        raise _paper_admin_value_error(exc) from exc
    except Exception as exc:
        logger.exception("계좌 설정 변경 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "계좌 설정을 바꾸지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    paper_trading.invalidate_rank_cache()
    logger.info("모의투자 계좌 설정 API: #%s %s %s (관리자 #%s)", req.user_id,
                result.get("market"), result.get("settings"), admin["id"])
    return result


@app.get("/api/paper/leaderboard")
def paper_leaderboard(request: Request, fresh: bool = False):
    """🏆 지인 수익률 랭킹 — 닉네임·미장/국장/합산 수익률 순위(PIN·토큰은 절대 포함하지 않는다).

    지인의 닉네임·수익률 목록이라 **로그인한 유저에게만** 준다(토큰 없으면 401). 웹·안드로이드
    v2.11 모두 로그인 뒤에만 부르므로 화면은 그대로다.
    """
    user = _paper_user(request)
    try:
        body = paper_trading.leaderboard(fresh=bool(fresh))
    except Exception as exc:
        logger.exception("모의투자 랭킹 계산 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_storage_unavailable")
    body["me"] = user["id"]
    # 🟢 접속 중 — 랭킹은 30초 캐시지만 접속 표시는 캐시 밖에서 매번 새로 칠한다.
    presence.decorate_body(body)
    return body


@app.get("/api/paper/leaderboard/{user_id}/profile")
def paper_leaderboard_profile(user_id: int, request: Request):
    """🏆 랭킹 행 클릭 — 그 지인의 두 계좌 요약 + **보유 종목**만 공개한다.

    공개: 총자산·현금·수익률·AI 모드 + 보유 종목(종목명·티커·수량·수익률).
    비공개: `buy_prompt`·`sell_prompt`·`custom_prompt` 원문, PIN·세션 토큰 — 응답에 아예 없다.
    로그인 토큰 필수(401), 없는 유저는 404(`user_not_found`).
    """
    _paper_user(request)   # 로그인 확인용 — 응답에 요청자 정보는 넣지 않는다
    try:
        body = paper_trading.leaderboard_profile(user_id)
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("모의투자 랭킹 프로필 실패(user %s): %s", user_id, exc)
        raise HTTPException(status_code=503, detail="paper_storage_unavailable") from exc
    if not body:
        raise HTTPException(status_code=404, detail={
            "code": "user_not_found", "message": "그 지인의 계좌를 찾지 못했어요."})
    return body


# --- 🟢 접속 중인 사람 ---------------------------------------------------------


@app.post("/api/presence/ping")
def presence_ping(request: Request):
    """🟢 하트비트 — 로그인한 사람의 마지막 활동 시각을 지금으로 남긴다.

    웹·앱은 화면이 보이는 동안 45초마다 부른다. 기준은 최근 `WINDOW_SEC`(120초)이고,
    응답에는 내 접속 시각과 지금 접속 중인 수만 넣는다(토큰 없으면 401).
    """
    user = _paper_user(request)
    return presence.ping_payload(user)


@app.post("/api/presence/leave")
def presence_leave(request: Request):
    """🟢 오프라인 처리 — 탭을 닫거나 로그아웃할 때 즉시 접속자 목록에서 뺀다.

    실패해도 200(`ok`)으로 답한다 — 남은 시각은 2분 창이 지나면 저절로 사라진다.
    """
    user = _paper_user(request)
    presence.leave(user["id"])
    snap = presence.snapshot()
    return {"ok": True, "user_id": int(user["id"]), "online_count": int(snap.get("count") or 0)}


class PaperConfigureRequest(BaseModel):
    """`POST /api/paper/configure` — 한 계좌의 시드머니·전략·자동 실행 설정/리셋.

    - `market`: "US"(미국 계좌) | "KR"(한국 계좌). 비우면 미국 계좌.
    - `initial_cash_krw`: 원화 시드머니(1만~10억). `reset` 없이 바꾸면 현금에서 차감/추가된다.
    - `strategy`: auto(자동(장세 맞춤), 신규 계좌 기본) | momentum | value | oversold | balanced.
      `auto`는 장세에 따라 상승장=momentum·중립장=신규 매수 대기·하락장=과매도 저점매수로 바뀐다.
    - `auto_enabled`: 매일 1회 자동 매매(한국 계좌 15:40 · 미국 계좌 06:20 KST).
    - `auto_mode`: AI 모드 4분할 — `both`(매수·매도) | `buy_only` | `sell_only` | `off`.
    - `buy_prompt` / `sell_prompt`: 매수·매도 판단에만 붙는 규칙(각 1,000자, 비우면 끄기).
    - `reset`: true면 그 계좌의 보유·체결·스냅샷을 지우고 새 시드머니로 다시 시작.
    - `markets`: 예전 클라이언트가 보내는 값 — 받아만 두고 무시한다(계좌는 시장이 고정).
    """

    market: str | None = None
    initial_cash_krw: float | None = None
    markets: str | None = None
    strategy: str | None = None
    auto_enabled: bool | None = None
    # AI 매수/매도 모드 4분할(v2.18) — "both" | "buy_only" | "sell_only" | "off". None이면 건드리지 않는다.
    auto_mode: str | None = None
    reset: bool = False
    # 계좌별 맞춤 AI 전략(공백 정리 후 1,500자). 빈 문자열이면 끈다. None이면 건드리지 않는다.
    custom_prompt: str | None = None
    # 매수·매도 규칙 2칸(각 1,000자) — 그 방향 판단에만 붙는다. 빈 문자열이면 끈다.
    buy_prompt: str | None = None
    sell_prompt: str | None = None
    # v2.30 — 실행 모드(완전 자동 / Top 3 추천 승인) · 하루 최대 손실 한도(%, 0이면 미사용).
    execution_mode: str | None = None
    daily_loss_limit_pct: float | None = None
    # 관리자만 — 다른 지인의 계좌를 설정/조회할 때 그 유저 id(또는 account_id).
    user_id: int | None = None
    account_id: int | None = None


class PaperRunRequest(BaseModel):
    """`POST /api/paper/run` — 한 계좌에서 AI 매매 1회 실행.

    `market`: "US"(미국 계좌) | "KR"(한국 계좌) — 생략하면 미국 계좌.
    `force=false`(기본)면 오늘 이미 돈 계좌는 건너뛴다. 사용자가 버튼으로 직접 돌릴 때는
    클라이언트가 `force=true`를 보낸다.
    """

    market: str | None = None
    force: bool = False
    markets: str | None = None


@app.get("/api/paper/status")
def paper_status(request: Request, trades: int = 40, history: int = 180, market: str = "US",
                 fresh: bool = False, refresh: bool = False, user_id: int | None = None):
    """한 계좌의 요약·보유·체결·수익률 + 미국·한국 두 계좌 비교 요약(`accounts`).

    `X-Paper-User-Token`의 그 유저 두 계좌만 본다(토큰이 없으면 401).
    두 계좌 평가를 한 벌로 계산해 `PAPER_STATUS_TTL`(기본 25초) 동안 재사용한다 — 앱이
    미국↔한국 탭을 오가도 시세·DB를 다시 부르지 않아 바로 응답한다. `fresh=true`면 캐시를
    건너뛰고 새로 계산한다(진단용). `refresh=1`은 🔄 **현재가 새로고침** — 실시간 시세 캐시
    (12초)까지 비우고 이번 요청에서 새 현재가를 받아 평가손익·랭킹을 다시 계산한다.
    매매·설정 직후엔 캐시가 자동으로 버려진다(설정 변경은 캐시한 평가에 값만 바로 반영).
    """
    user = _paper_user(request)
    # 다른 지인의 계좌를 지정하면 관리자만(본인·관리자일 때만 맞춤 전략 원문을 함께 준다).
    target, is_self = _paper_target(user, user_id=user_id)
    try:
        return paper_trading.status(limit_trades=trades, limit_equity=history, market=market,
                                    use_cache=False if fresh else None, user_id=target,
                                    include_broker=bool(user.get("is_admin")),
                                    include_custom_prompt=bool(is_self or user.get("is_admin")),
                                    refresh=bool(refresh),
                                    # 본인 조회는 토큰에서 꺼낸 유저를 그대로 넘긴다 — 요청마다
                                    # DB에서 유저를 다시 읽지 않게(status가 한 왕복 준다).
                                    _user=user if is_self else None)
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("모의투자 상태 조회 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_storage_unavailable")


@app.get("/api/paper/review")
def paper_review_get(request: Request, market: str = "US", limit: int = 500,
                    user_id: int | None = None):
    """🧠 **AI 매매 복기** — 한 계좌의 승률·평균 손익·매도 유형·매수 신호별 성과(v2.28).

    `paper_trades`의 **끝난 거래**(실현손익이 기록된 매도)만 세고, 각 매도는 그 종목의 직전
    매수 사유와 이어 붙인다. 표본이 0건이면 `overall.closed: 0`과 `null` 비율로 정상 응답한다
    (0%와 '표본 없음'을 화면이 구분할 수 있게). `X-Paper-User-Token`의 그 유저 계좌만 본다.
    """
    user = _paper_user(request)
    target, _is_self = _paper_target(user, user_id=user_id)
    try:
        return paper_trading.review(market=market, user_id=target, limit=limit)
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("모의투자 복기 조회 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_storage_unavailable") from exc


@app.post("/api/paper/configure")
def paper_configure(req: PaperConfigureRequest, request: Request):
    """시드머니 설정·계좌 리셋·전략·AI 모드·매수/매도 규칙 설정(지정한 시장 계좌만).

    기본 대상은 본인 계좌다. `user_id`/`account_id`로 다른 지인의 계좌를 지정하면 **관리자만**
    허용된다(비관리자 403). `custom_prompt`(최대 1,500자)는 그 계좌의 AI 매매 지침이고,
    `buy_prompt`/`sell_prompt`(각 1,000자)는 매수·매도 판단에만 붙는 규칙이다.
    `auto_mode`는 `both`|`buy_only`|`sell_only`|`off`이며 `auto_enabled`는 하위 호환이다.

    단순 설정 변경(초기화 아님)은 실시간 시세·랭킹을 **절대 다시 계산하지 않는다**(v2.19):
    캐시가 있으면 그 평가에 값만 갈아 끼운 `status`를 주고, 캐시가 없으면(서버 재시작 직후 등)
    `status: null` + 갱신된 `account`만 준다 — 화면은 자기가 가진 값을 그대로 두고 AI 모드·
    전략만 바꿔 그린다(낙관적 UI). 초기화(`reset=true`)만 새 상태를 만든다.
    """
    user = _paper_user(request)
    target, is_self = _paper_target(user, user_id=req.user_id, account_id=req.account_id)
    market = req.market or req.markets or "US"
    try:
        result = paper_trading.configure(
            account=market,
            initial_cash_krw=req.initial_cash_krw,
            markets=req.markets,
            strategy=req.strategy,
            auto_enabled=req.auto_enabled,
            auto_mode=req.auto_mode,
            reset=req.reset,
            user_id=target,
            custom_prompt=req.custom_prompt,
            buy_prompt=req.buy_prompt,
            sell_prompt=req.sell_prompt,
            execution_mode=req.execution_mode,
            daily_loss_limit_pct=req.daily_loss_limit_pct,
            # v2.19 — 시드머니는 관리자만 바꾼다(일반 유저 403 `admin_only_seed`).
            allow_seed_change=bool(user.get("is_admin")),
        )
    except ValueError as exc:
        if str(exc) == "user_not_found":
            raise _paper_value_error(exc) from exc
        if str(exc) == "admin_only_seed":
            raise HTTPException(status_code=403, detail={
                "code": "admin_only_seed",
                "message": "시드머니는 관리자만 바꿀 수 있어요. 모든 계좌가 같은 시드로 시작합니다.",
            }) from exc
        if str(exc) == "custom_prompt_too_long":
            raise HTTPException(status_code=400, detail={
                "code": "custom_prompt_too_long",
                "message": f"맞춤 전략은 {paper_store.MAX_CUSTOM_PROMPT}자까지 쓸 수 있어요.",
            }) from exc
        if str(exc) in ("buy_prompt_too_long", "sell_prompt_too_long"):
            raise HTTPException(status_code=400, detail={
                "code": str(exc),
                "message": f"매수·매도 규칙은 각각 {paper_store.MAX_AI_RULE_PROMPT}자까지 쓸 수 있어요.",
            }) from exc
        if str(exc) == "auto_mode_invalid":
            raise HTTPException(status_code=400, detail={
                "code": "auto_mode_invalid",
                "message": "AI 모드는 both · buy_only · sell_only · off 중 하나예요.",
            }) from exc
        if str(exc) == "execution_mode_invalid":
            raise HTTPException(status_code=400, detail={
                "code": "execution_mode_invalid",
                "message": "실행 모드는 auto(완전 자동) · top3_approval(Top 3 추천 승인) 중 하나예요.",
            }) from exc
        if str(exc) == "daily_loss_limit_invalid":
            raise HTTPException(status_code=400, detail={
                "code": "daily_loss_limit_invalid",
                "message": "하루 최대 손실 한도는 0~50% 사이 숫자로 정해 주세요(0이면 미사용).",
            }) from exc
        raise HTTPException(status_code=409 if str(exc) == "run_in_progress" else 400,
                            detail=str(exc))
    except Exception as exc:
        logger.exception("모의투자 설정 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_storage_unavailable")
    # 초기화는 캐시를 버렸으니 새로 그린다. 단순 설정 변경은 캐시된 평가가 있을 때만 돌려주고,
    # 없으면 **캐시를 새로 만들지 않는다**(외부 시세·환율 호출 금지 — 첫 탭은 다음 조회가 채운다).
    quick = bool(result.get("quick")) and not result.get("reset")
    status = None
    if quick:
        status = paper_trading.cached_status(
            market=market, user_id=target,
            include_broker=bool(user.get("is_admin")),
            include_custom_prompt=bool(is_self or user.get("is_admin")))
    elif result.get("reset"):
        status = paper_trading.status(
            market=market, use_cache=False, user_id=target,
            include_broker=bool(user.get("is_admin")),
            include_custom_prompt=bool(is_self or user.get("is_admin")))
    return {"ok": True, **result, "status": status, "light": status is None}


@app.post("/api/paper/run")
def paper_run(request: Request, req: PaperRunRequest | None = None):
    """AI 일일 매매 1회 실행(한 계좌) — 매도(손절·1차 분할 익절·트레일링 스탑·AI) → 매수(현금 한도·재진입 제한) → 스냅샷.

    응답에는 실행 결과(`result`: 매수/매도 체결·건너뛴 이유·요약·`push` 발송 결과)와 갱신된
    `status`가 함께 온다. 체결이 있으면 등록된 기기로 FCM 푸시가 바로 나간다.

    `force=true`는 하루 1회 가드를 건너뛰므로, 가입이 열린 이상 누구나 이 경로로 Gemini 호출을
    반복시킬 수 있다. IP별 분당 한도(`RUN_RATE_PER_MIN`, 기본 6)로 그 비용 경로를 막는다
    (미인증은 지금처럼 401 — 한도 검사는 인증 뒤에 한다).
    """
    user = _paper_user(request)
    _enforce_rate(request, "paper_run", _rate_limit_per_min("RUN_RATE_PER_MIN", 6))
    payload = req or PaperRunRequest()
    market = payload.market or payload.markets or "US"
    try:
        result = paper_trading.run(market=market, force=payload.force,
                                   trigger="manual", ai_call=_paper_ai_call, user_id=user["id"])
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("모의투자 실행 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_run_failed")
    return {"ok": True, "result": result,
            "status": paper_trading.status(market=market, use_cache=False, user_id=user["id"],
                                           include_broker=bool(user.get("is_admin")))}


class PaperOrderRequest(BaseModel):
    """`POST /api/paper/order` — 🛒 직접 매수·매도(수동 주문).

    - `market`("US"/"KR") 또는 `account_id`(그 계좌의 시장) 중 하나.
    - `side`: `"buy"` | `"sell"`.
    - 종목: `ticker`(예: `NVDA` · `005930.KS`) 또는 `query`(종목명·코드·자연어).
      종목명이 여러 종목에 걸치면 404(`symbol_ambiguous`)로 후보 목록을 돌려준다.
    - `shares`: 수량(한국은 1주 정수·미국은 소수점 4자리). 매도에서 비우면 전량.
    - `amount`: 금액(수수료 포함) — **계좌 통화 그대로**다(한국 계좌 원·미국 계좌 달러).
      매수에서는 `shares` 대신 쓸 수 있고, 매도에서는 그 금액만픔의 수량을 현재가로 내림해 판다.
    - `ratio`: 매도 보유 비율(0~1) — 25%·50%·전량(`1`) 버튼용.
    """

    market: str | None = None
    account_id: int | None = None
    side: str | None = None
    ticker: str | None = None
    query: str | None = None
    shares: float | None = None
    amount: float | None = None
    ratio: float | None = None


@app.post("/api/paper/order")
def paper_order(req: PaperOrderRequest, request: Request):
    """🛒 직접 매수/매도 1건 — 지금 서버가 조회한 현재가로 체결하고 계좌·체결 이력에 남긴다.

    본인 계좌만 주문한다(`user_id`/`account_id`로 남의 계좌를 지정하면 **관리자만** 허용, 나머지 403).
    체결 사유는 `[수동 매수]`/`[수동 매도]`로 남아 AI 자동매매와 구분된다. 응답에는 체결 내역
    (`order`)과 갱신된 계좌 전체(`status`)가 함께 온다 — 화면이 잔고·보유·거래내역을 바로 새로 그린다.
    """
    user = _paper_user(request)
    if req.account_id is not None:
        target, _ = _paper_target(user, account_id=req.account_id)
        owner = paper_store.account_owner(req.account_id) or {}
        market = str(owner.get("market_scope") or paper_store.account_market(req.account_id))
    else:
        target = int(user["id"])
        market = req.market or "US"
    try:
        order = paper_trading.manual_order(
            side=req.side, user_id=target, market=market, ticker=req.ticker, query=req.query,
            shares=req.shares, amount=req.amount, ratio=req.ratio)
    except paper_trading.OrderError as exc:
        detail = {"code": exc.code, "message": exc.message}
        if exc.extra:
            detail.update(exc.extra)
        raise HTTPException(status_code=exc.status, detail=detail) from exc
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("수동 주문 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_order_failed")
    return {"ok": True, "order": order,
            "status": paper_trading.status(
                market=order.get("market") or market, use_cache=False, user_id=target,
                include_broker=bool(user.get("is_admin")),
                include_custom_prompt=bool(target == int(user["id"]) or user.get("is_admin")))}


class PaperTradeEditRequest(BaseModel):
    """`POST /api/paper/trade/edit-price` — 매수 체결의 실제 체결가 수정.

    - `trade_id`: 고칠 매수 체결 id(그 계좌의 체결이어야 한다).
    - `new_price`: 새 체결 단가 — 계좌 통화 그대로다(한국 원·미국 달러).
    - `market`("US"/"KR") 또는 `account_id` 중 하나로 대상 계좌를 정한다.
    """

    trade_id: int
    new_price: float
    market: str | None = None
    account_id: int | None = None


@app.post("/api/paper/trade/edit-price")
def paper_trade_edit_price(req: PaperTradeEditRequest, request: Request):
    """✏️ 매수 체결의 실제 체결가 수정 — `allow_trade_edit`가 켜진 계좌(또는 관리자)만.

    단가를 바꾸면 `amount_krw`·`fee_krw`·정산액을 다시 계산해 계좌 현금을 차액만큼 되돌리고,
    그 종목을 들고 있으면 포지션 원가·평단도 다시 맞춘다(모두 한 트랜잭션).
    계좌 설정이 꺼져 있고 관리자도 아니면 **403** `trade_edit_forbidden`, 매수 체결이 아니면
    400, 단가를 올렸을 때 현금이 모자라면 400 `cash_below_zero`다.
    """
    user = _paper_user(request)
    if req.account_id is not None:
        target, _ = _paper_target(user, account_id=req.account_id)
        owner = paper_store.account_owner(req.account_id) or {}
        account_id = int(req.account_id)
        market = str(owner.get("market_scope") or paper_store.account_market(account_id))
    else:
        target = int(user["id"])
        market = req.market or "US"
        account_id = paper_store.account_id_for(target, market)
    try:
        result = paper_trading.edit_buy_trade_price(
            trade_id=req.trade_id, new_price=req.new_price, account_id=account_id,
            allow_edit=bool(user.get("is_admin")))
    except paper_trading.OrderError as exc:
        raise HTTPException(status_code=exc.status,
                            detail={"code": exc.code, "message": exc.message}) from exc
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("체결가 수정 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "체결가를 고치지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    paper_trading.invalidate_rank_cache()
    logger.info("모의투자 체결가 수정 API: 유저 #%s 계좌 #%s 체결 #%s → %s (요청자 #%s)",
                target, account_id, req.trade_id, req.new_price, user["id"])
    return {"ok": True, **result,
            "status": paper_trading.status(
                market=market, use_cache=False, user_id=target,
                include_broker=bool(user.get("is_admin")),
                include_custom_prompt=bool(target == int(user["id"]) or user.get("is_admin")))}


class PaperChecklistRequest(BaseModel):
    """`POST /api/paper/checklist` — 오늘 AI 추천 한 항목 체크 + 실제 체결가 기록.

    - `market`: "US" | "KR". `ticker`·`side`로 오늘 추천 목록의 항목을 고른다.
    - `checked`: true(체크)/false(체크 해제).
    - `price`: 실제 체결가 — 비우면 체크만 하고, 있으면 기존 체결가 수정 또는 직접 체결로 반영한다.
    - `shares`/`amount`: 직접 체결할 때의 수량·금액(계좌 통화). 비우면 추천 값(금액·비중)을 쓴다.
    """

    market: str | None = None
    ticker: str
    side: str
    checked: bool = True
    price: float | None = None
    shares: float | None = None
    amount: float | None = None
    user_id: int | None = None


@app.get("/api/paper/checklist")
def paper_checklist(request: Request, market: str = "US", user_id: int | None = None):
    """📋 오늘 AI 추천 체크리스트 — 추천(방향·기준가·±1% 가이드·사유)과 체크·체결 기록.

    추천이 없는 날에도 `items: []`으로 정상 응답한다. 다른 지인 계좌 지정은 관리자만.
    """
    user = _paper_user(request)
    target, _is_self = _paper_target(user, user_id=user_id)
    try:
        return paper_trading.checklist(user_id=target, market=market)
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("추천 체크리스트 조회 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "체크리스트를 불러오지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc


@app.post("/api/paper/checklist")
def paper_checklist_save(req: PaperChecklistRequest, request: Request):
    """📋 오늘 추천 체크 + 실제 체결가 저장 — 체결 기록·현금·수익률에 바로 반영한다.

    이미 AI가 체결한 매수라면 `allow_trade_edit`가 켜진 계좌에서만 체결가를 고치고, 아직
    체결하지 않은 추천이면 입력한 가격으로 직접 매수·매도한다(기존 수동 주문과 같은 회계).
    """
    user = _paper_user(request)
    target, is_self = _paper_target(user, user_id=req.user_id)
    market = req.market or "US"
    try:
        result = paper_trading.record_checklist(
            user_id=target, market=market, ticker=req.ticker, side=req.side,
            checked=req.checked, price=req.price, shares=req.shares, amount=req.amount)
    except paper_trading.OrderError as exc:
        detail = {"code": exc.code, "message": exc.message}
        if exc.extra:
            detail.update(exc.extra)
        raise HTTPException(status_code=exc.status, detail=detail) from exc
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("추천 체크리스트 저장 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "체크리스트에 저장하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    paper_trading.invalidate_rank_cache()
    paper_trading.invalidate_status_cache()
    return {"ok": True, **result}


@app.get("/api/paper/approvals")
def paper_approvals(request: Request, market: str = "US"):
    """⚙️ Top 3 승인 대기 목록 — 실행 모드가 `top3_approval`일 때 자동 실행이 남긴 후보."""
    user = _paper_user(request)
    try:
        return paper_trading.pending_approvals(user_id=user["id"], market=market)
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("승인 대기 조회 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "승인 대기 목록을 불러오지 못했어요.",
        }) from exc


@app.post("/api/paper/approvals/{approval_id}/approve")
def paper_approval_approve(approval_id: int, request: Request, market: str = "US"):
    """✅ 승인 체결 — 승인 시점의 현재가로 모의 체결하고 대기 목록에서 닫는다."""
    user = _paper_user(request)
    try:
        result = paper_trading.approve_pending(approval_id, user_id=user["id"], market=market)
    except paper_trading.OrderError as exc:
        detail = {"code": exc.code, "message": exc.message}
        if exc.extra:
            detail.update(exc.extra)
        raise HTTPException(status_code=exc.status, detail=detail) from exc
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("승인 체결 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "승인 체결에 실패했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    paper_trading.invalidate_rank_cache()
    paper_trading.invalidate_status_cache()
    logger.info("모의투자 승인 체결: 유저 #%s 승인 #%s", user["id"], approval_id)
    return {"ok": True, **result,
            "status": paper_trading.status(market=market, use_cache=False, user_id=user["id"],
                                           include_broker=bool(user.get("is_admin")))}


@app.post("/api/paper/approvals/{approval_id}/skip")
def paper_approval_skip(approval_id: int, request: Request, market: str = "US"):
    """⏭️ 건너뛰기 — 체결하지 않고 대기 목록에서 닫는다."""
    user = _paper_user(request)
    try:
        result = paper_trading.skip_pending(approval_id, user_id=user["id"], market=market)
    except paper_trading.OrderError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code,
                                                            "message": exc.message}) from exc
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("승인 건너뛰기 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "paper_storage_unavailable",
            "message": "건너뛰기를 저장하지 못했어요.",
        }) from exc
    paper_trading.invalidate_status_cache()
    return {"ok": True, **result}


@app.get("/api/paper/position/{ticker}")
def paper_position(ticker: str, request: Request, market: str = "US", points: int = 60):
    """📈 보유 종목 상세 — 평가 행 + 최근 종가 시계열(그래프).

    보유 종목 카드를 누를 때 부른다(본인 계좌만). 보유하지 않은 종목은 404(`no_position`).
    `history`는 `[{"date": "2026-11-28", "close": 71_200.0}, ...]`(기본 최근 60개)로,
    이미 캐시된 일별 종가를 쓰기 때문에 그래프 한 번에 추가 다운로드가 거의 없다.
    """
    user = _paper_user(request)
    try:
        return paper_trading.position_detail(
            user_id=user["id"], market=market, ticker=ticker,
            points=max(10, min(120, int(points or 60))))
    except paper_trading.OrderError as exc:
        detail = {"code": exc.code, "message": exc.message}
        if exc.extra:
            detail.update(exc.extra)
        raise HTTPException(status_code=exc.status, detail=detail) from exc
    except ValueError as exc:
        raise _paper_value_error(exc) from exc
    except Exception as exc:
        logger.exception("보유 종목 상세 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_position_failed") from exc


# --- 체결 푸시 알림(FCM) ------------------------------------------------------


class PaperNotifySettingsRequest(BaseModel):
    """`POST /api/paper/notify/settings` — 알림 설정(유저별).

    `price_alert`: "삼성전자를 72,000원에 매수하세요"처럼 AI가 사고팔 가격을 알려 주는
    **가격 안내 알림**을 받을지. 보내지 않은 항목은 그대로 둔다.
    """

    price_alert: bool | None = None


@app.get("/api/paper/notify/settings")
def paper_notify_settings_get(request: Request):
    """알림 설정 조회 — `{price_alert: true}`. 토큰 없으면 401."""
    user = _paper_user(request)
    try:
        prefs = paper_store.push_prefs(user["id"])
    except Exception as exc:
        logger.exception("알림 설정 조회 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_storage_unavailable") from exc
    return {"ok": True, "user_id": int(user["id"]), **prefs}


@app.post("/api/paper/notify/settings")
def paper_notify_settings_save(req: PaperNotifySettingsRequest, request: Request):
    """알림 설정 저장 — 지금은 `price_alert`(가격 안내 알림) 하나. 서버가 발송을 제어한다."""
    user = _paper_user(request)
    try:
        prefs = paper_store.set_push_prefs(user["id"], price_alert=req.price_alert)
    except Exception as exc:
        logger.exception("알림 설정 저장 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_storage_unavailable") from exc
    logger.info("알림 설정 변경: user #%s price_alert=%s", user["id"], prefs.get("price_alert"))
    return {"ok": True, "user_id": int(user["id"]), **prefs}


class FcmRegisterRequest(BaseModel):
    """`POST /api/paper/fcm/register` — 앱이 받은 FCM 토큰 저장/갱신(알림 켜기).

    `enabled=false`를 같이 보내면 같은 요청으로 토큰을 지운다(알림 끄기).
    """

    token: str | None = None
    platform: str | None = None
    enabled: bool | None = None


@app.post("/api/paper/fcm/register")
def paper_fcm_register(req: FcmRegisterRequest, request: Request):
    """기기 토큰을 이 유저 소유로 저장한다 — 그 유저의 체결이 나면 이 기기로 푸시가 간다."""
    user = _paper_user(request)
    uid = user["id"]
    token = (req.token or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="empty_token")
    platform = (req.platform or "android").strip() or "android"
    try:
        if req.enabled is False:
            paper_store.remove_fcm_token(token, user_id=uid)
            return {"ok": True, "registered": False,
                    "tokens": paper_store.count_fcm_tokens(user_id=uid)}
        paper_store.register_fcm_token(token, platform, user_id=uid)
        count = paper_store.count_fcm_tokens(user_id=uid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.exception("FCM 토큰 저장 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_storage_unavailable")
    logger.info("FCM 토큰 등록(%s) — 등록 기기 %d대", platform, count)
    return {"ok": True, "registered": True, "tokens": count,
            "push_configured": fcm.is_configured()}


@app.delete("/api/paper/fcm/register")
def paper_fcm_unregister(request: Request, token: str | None = None):
    """토큰을 지운다(알림 끄기). `token`을 비우면 이 유저의 등록 기기를 모두 지운다."""
    user = _paper_user(request)
    uid = user["id"]
    try:
        if token and token.strip():
            removed = paper_store.remove_fcm_token(token.strip(), user_id=uid)
        else:
            removed = paper_store.remove_fcm_tokens(
                [row["token"] for row in paper_store.list_fcm_tokens(user_id=uid)])
        count = paper_store.count_fcm_tokens(user_id=uid)
    except Exception as exc:
        logger.exception("FCM 토큰 삭제 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_storage_unavailable")
    return {"ok": True, "removed": removed, "tokens": count}


@app.get("/api/paper/fcm/status")
def paper_fcm_status(request: Request):
    """푸시 설정 여부와 등록 기기 수 — 앱 설정 항목·배포 점검용(키 본문은 노출하지 않는다)."""
    user = _paper_user(request)
    try:
        body = {"ok": True, **fcm.status()}
        body["tokens"] = paper_store.count_fcm_tokens(user_id=user["id"])
        # 매수·매도 가격 안내 알림 설정 — 앱 알림 설정 화면이 이 값으로 토글을 맞춘다.
        body["price_alert"] = paper_store.price_alert_enabled(user["id"])
        return body
    except Exception as exc:
        logger.exception("FCM 상태 조회 실패: %s", exc)
        raise HTTPException(status_code=503, detail="paper_storage_unavailable")


# --- 실제 계좌(증권사 키) 등록 ---------------------------------------------------
#
# 앱·웹에서 비밀값을 받되, **서버에서 암호화해 보관만** 한다. 어떤 응답에도 키 원문은 없다:
#   GET    /api/broker/status            등록 여부·마스킹 힌트·안전장치·등록 안내
#   POST   /api/broker/credentials       등록(덮어쓰기) — confirm_risk=true 필요
#   DELETE /api/broker/credentials/{a}   연동 해제(삭제)
# 실제 주문은 여전히 킬 스위치(REAL_TRADING_ENABLED)·드라이런·어댑터 구현을 모두 통과해야 난다.


class BrokerCredentialsRequest(BaseModel):
    """`POST /api/broker/credentials` — 화면에서 받은 증권사 키.

    `confirm_risk`가 true여야 저장한다(경고를 읽고 동의했다는 표시). 값은 응답·로그로 돌아가지 않는다.
    """

    adapter: str
    app_key: str | None = None
    app_secret: str | None = None
    account_no: str | None = None
    confirm_risk: bool = False


def _broker_error(exc: broker_credentials.CredentialsError) -> HTTPException:
    """키 오류 코드 → HTTP 상태. 메시지는 `CredentialsError.message`(원문 없음)만 쓴다."""
    status = 400
    if exc.code == "broker_token_required":
        status = 401
    elif exc.code in ("credentials_key_unavailable", "credentials_storage_unavailable"):
        status = 503
    elif exc.code == "credentials_decrypt_failed":
        status = 409
    return HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message})


@app.get("/api/broker/status")
def broker_status(request: Request):
    """실제 계좌 연동 상태 — 모드·킬 스위치·한도·어댑터별 키 등록 여부(마스킹)·등록 안내.

    키 원문은 어디에도 없다. `credentials.adapters[kis].hint_label`이 화면에 보여 줄 마스킹이다.
    지인 계정(비관리자) 토큰에는 403 — 실제 계좌 카드는 관리자 전용이다.
    """
    _paper_admin(request)
    try:
        return broker_credentials.full_status()
    except Exception as exc:
        logger.exception("브로커 상태 조회 실패: %s", exc)
        raise HTTPException(status_code=503, detail="broker_status_unavailable")


@app.post("/api/broker/credentials")
def broker_credentials_save(req: BrokerCredentialsRequest, request: Request):
    """증권사 API 키 등록(암호화 저장). 화면은 보낸 뒤 입력값을 즉시 비운다.

    `BROKER_CRED_TOKEN`이 설정된 서버에서는 `X-Broker-Token` 헤더가 필요하다. 응답은 마스킹 힌트와
    갱신된 상태뿐이고, 요청으로 받은 값은 그대로 돌려주지 않는다.
    """
    if not req.confirm_risk:
        raise HTTPException(status_code=400, detail={
            "code": "confirm_risk_required",
            "message": "실제 계좌 경고를 확인했다는 표시(confirm_risk)가 필요합니다.",
        })
    _paper_admin(request)
    values = {"app_key": req.app_key, "app_secret": req.app_secret,
              "account_no": req.account_no}
    try:
        broker_credentials.check_write_token(request.headers.get("x-broker-token"))
        saved = broker_credentials.save(req.adapter, values)
    except broker_credentials.CredentialsError as exc:
        logger.warning("증권사 키 등록 거부(adapter=%s, code=%s)", req.adapter, exc.code)
        raise _broker_error(exc)
    except Exception as exc:
        logger.exception("증권사 키 등록 실패(adapter=%s): %s", req.adapter, type(exc).__name__)
        raise HTTPException(status_code=503, detail={
            "code": "credentials_storage_unavailable",
            "message": "키를 저장하지 못했습니다. 잠시 뒤 다시 시도해 주세요.",
        })
    return {"ok": True, **saved, "broker": broker_credentials.full_status()}


@app.delete("/api/broker/credentials/{adapter}")
def broker_credentials_delete(adapter: str, request: Request):
    """등록된 키 삭제(연동 해제). 지운 행 수와 갱신된 상태를 돌려준다."""
    _paper_admin(request)
    try:
        broker_credentials.check_write_token(request.headers.get("x-broker-token"))
        removed = broker_credentials.delete(adapter)
    except broker_credentials.CredentialsError as exc:
        raise _broker_error(exc)
    except Exception as exc:
        logger.exception("증권사 키 삭제 실패(adapter=%s): %s", adapter, type(exc).__name__)
        raise HTTPException(status_code=503, detail={
            "code": "credentials_storage_unavailable",
            "message": "키를 삭제하지 못했습니다. 잠시 뒤 다시 시도해 주세요.",
        })
    return {"ok": True, "adapter": adapter.lower(), "removed": removed,
            "broker": broker_credentials.full_status()}


@app.post("/api/paper/fcm/test")
def paper_fcm_test(request: Request):
    """등록된 기기로 테스트 푸시 1건(체결·계좌에는 영향 없음)."""
    user = _paper_user(request)
    try:
        result = fcm.send_test(user_id=user["id"])
    except Exception as exc:
        logger.exception("테스트 푸시 실패: %s", exc)
        raise HTTPException(status_code=503, detail="push_failed")
    return {"ok": result.get("sent", 0) > 0 or not result.get("configured", False), **result}


# --- 🎯 단일 종목 전용 탭 --------------------------------------------------------
#
# 한 종목만 떼어 ① 1년·5년 백테스트로 규칙을 고르고 ② 고른 규칙으로 오늘의 매수/매도
# 판단(수량·금액 포함)을 받고 ③ 장 마감에 자동 점검·푸시·API 실행까지 하는 화면의 서버 쪽이다.
#   GET    /api/single-stock/list      내 등록 종목 + 실시간 평가액·수익률·비중·최근 판단
#   GET    /api/single-stock/rules     규칙 숫자·라벨(앱이 셀렉트를 그릴 때 쓴다)
#   POST   /api/single-stock/save      등록·수정(같은 티커는 그 행을 고친다)
#   DELETE /api/single-stock/{id}      삭제
#   POST   /api/single-stock/backtest  1년/5년 규칙 비교(순수 정량, AI 없음)
#   POST   /api/single-stock/evaluate  지금 판단 확인(필요하면 실행 모드로 넘김)
#   POST   /api/single-stock/check     등록 종목 전체 즉시 점검(force)
# 인증은 모의투자와 같은 `X-Paper-User-Token`(닉네임 + PIN)이다 — 토큰이 없으면 401.


class SingleStockSaveRequest(BaseModel):
    """단일 종목 등록·수정 요청 — 지정한 필드만 바뀐다(나머지는 현재 값 유지)."""

    id: int | None = None
    ticker: str
    market: str | None = None
    total_budget_krw: float | None = None
    holding_qty: float | None = None
    avg_price: float | None = None
    strategy: str | None = None
    base_ticker: str | None = None
    adr_ratio: float | None = None
    adr_buy_premium: float | None = None
    adr_sell_premium: float | None = None
    execution_mode: str | None = None
    webhook_url: str | None = None
    enabled: bool | None = None
    notify_enabled: bool | None = None      # 종목별 푸시 알림 ON/OFF(자동 점검 자체와 별개)


class SingleStockBacktestRequest(BaseModel):
    """백테스트 요청 — `period`는 `1y`(기본) 또는 `5y`."""

    ticker: str
    period: str = "1y"
    market: str | None = None
    base_ticker: str | None = None
    adr_ratio: float | None = None
    adr_buy_premium: float | None = None
    adr_sell_premium: float | None = None


class SingleStockEvaluateRequest(BaseModel):
    """즉시 판단 요청 — `id`로 등록 종목을 쓰거나, 필드를 직접 줘서 등록 없이 계산한다.

    `execute=True`면 실행 모드(signal_only·kis_real·webhook)로 넘기고,
    `notify=True`면 매수/매도 신호일 때 푸시를 보낸다(둘 다 기본 False — 화면 확인용).
    """

    id: int | None = None
    ticker: str | None = None
    market: str | None = None
    total_budget_krw: float | None = None
    holding_qty: float | None = None
    avg_price: float | None = None
    strategy: str | None = None
    base_ticker: str | None = None
    adr_ratio: float | None = None
    adr_buy_premium: float | None = None
    adr_sell_premium: float | None = None
    execution_mode: str | None = None
    webhook_url: str | None = None
    execute: bool = False
    notify: bool = False


_SINGLE_ERROR_MESSAGES = {
    "ticker_required": "종목 티커를 입력해 주세요.",
    "ticker_invalid": "티커가 너무 길어요(20자 이하).",
    "config_not_found": "등록된 종목을 찾지 못했어요. 새로고침해 주세요.",
    "period_invalid": "기간은 1년(1y) 또는 5년(5y)만 고를 수 있어요.",
    "total_budget_invalid": "총 배정 자산은 1만 원 ~ 10억 원 사이로 입력해 주세요.",
    "holding_qty_invalid": "보유 수량이 올바르지 않아요.",
    "avg_price_invalid": "평단가가 올바르지 않아요.",
    "strategy_invalid": "규칙을 다시 골라 주세요.",
    "base_ticker_required": "ADR 프리미엄 스윙은 본주 티커(예: 000660.KS)가 필요해요.",
    "adr_ratio_invalid": "ADR 비율은 0보다 크고 1 이하여야 해요(SKHY=0.1).",
    "adr_premium_invalid": "프리미엄 기준은 -50% ~ 300% 사이이고, 매도 기준이 매수 기준보다 높아야 해요.",
    "execution_mode_invalid": "실행 모드를 다시 골라 주세요.",
    "webhook_url_invalid": "웹훅 주소는 http(s)://로 시작해야 해요.",
    "history_unavailable": "그 종목의 일봉을 받지 못했어요. 티커를 확인하거나 잠시 뒤 다시 시도해 주세요.",
    "price_unavailable": "현재가를 확인하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
}


def _single_error(exc: ValueError) -> HTTPException:
    """`single_stock`의 ValueError → 한국어 안내가 담긴 HTTP 오류."""
    code = str(exc)
    message = _SINGLE_ERROR_MESSAGES.get(code)
    if not message:
        logger.warning("단일 종목 요청 거부(알 수 없는 사유): %s", code[:80])
        message = "요청을 처리하지 못했어요. 입력값을 확인해 주세요."
    status = 404 if code == "config_not_found" else (
        503 if code in ("history_unavailable", "price_unavailable") else 400)
    return HTTPException(status_code=status, detail={"code": code, "message": message})


@app.get("/api/single-stock/rules")
def single_stock_rules(request: Request):
    """🎯 단일 종목 규칙 숫자·라벨 — 앱이 전략 셀렉트와 안내 문구를 그릴 때 쓴다."""
    _paper_user(request)
    return {"ok": True, **single_stock.rules_payload(), "auto": single_stock.auto_status(),
            "as_of": single_stock.now_iso()}


@app.get("/api/single-stock/list")
def single_stock_list(request: Request):
    """내 단일 종목 목록 — 종목마다 실시간 현재가·평가액·수익률·남은 현금 비중·최근 판단.

    지표를 다시 계산하지 않고 최근 판단(저장된 신호)을 그대로 보여 주므로 종목이 늘어도 빠르다.
    """
    user = _paper_user(request)
    try:
        return _json_safe(single_stock.list_payload(user["id"]))
    except Exception as exc:
        logger.exception("단일 종목 목록 실패: %s", exc)
        raise HTTPException(status_code=_single_status(exc), detail={
            "code": "single_stock_unavailable",
            "message": "목록을 불러오지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc


@app.post("/api/single-stock/save")
def single_stock_save(req: SingleStockSaveRequest, request: Request):
    """종목 등록·수정 — 티커·총 배정 자산·보유 수량·평단가·규칙·ADR 설정·실행 모드."""
    user = _paper_user(request)
    payload = req.model_dump(exclude_unset=True)
    try:
        item = single_stock.save_config(user["id"], payload)
    except ValueError as exc:
        raise _single_error(exc) from exc
    except Exception as exc:
        logger.exception("단일 종목 저장 실패: %s", exc)
        raise HTTPException(status_code=_single_status(exc), detail={
            "code": "single_stock_storage_unavailable",
            "message": "저장하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    return {"ok": True, "item": _json_safe(item), "rules": single_stock.rules_payload()}


@app.delete("/api/single-stock/{config_id}")
def single_stock_delete(config_id: int, request: Request):
    """등록 종목 삭제 — 내 것만 지울 수 있다(남의 id면 404)."""
    user = _paper_user(request)
    try:
        removed = single_stock.delete_config(config_id, user["id"])
    except Exception as exc:
        logger.exception("단일 종목 삭제 실패: %s", exc)
        raise HTTPException(status_code=_single_status(exc), detail={
            "code": "single_stock_storage_unavailable",
            "message": "삭제하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    if not removed:
        raise _single_error(ValueError("config_not_found"))
    return {"ok": True, "removed": True, "id": config_id}


@app.post("/api/single-stock/backtest")
def single_stock_backtest(req: SingleStockBacktestRequest, request: Request):
    """1년·5년 규칙 비교 — 장세 자동·추세 트레일링·저점 스윙·단순 보유(+ADR 프리미엄 스윙).

    AI(LLM) 없이 가격·이동평균·RSI·ATR 공식만 쓴다. 같은 (티커·기간·본주)는 1시간 캐시라
    1년↔5년을 오가도 다시 계산하지 않는다.
    """
    _paper_user(request)
    _enforce_rate(request, "single_backtest",
                  _rate_limit_per_min("SINGLE_BACKTEST_RATE_PER_MIN", 20))
    try:
        result = single_stock.backtest(
            ticker=req.ticker, period=req.period, base_ticker=req.base_ticker or "",
            adr_ratio=req.adr_ratio if req.adr_ratio is not None else single_stock.DEFAULT_ADR_RATIO,
            adr_buy_premium=(req.adr_buy_premium if req.adr_buy_premium is not None
                             else single_stock.DEFAULT_ADR_BUY_PREMIUM),
            adr_sell_premium=(req.adr_sell_premium if req.adr_sell_premium is not None
                              else single_stock.DEFAULT_ADR_SELL_PREMIUM),
            market=req.market)
    except ValueError as exc:
        raise _single_error(exc) from exc
    except Exception as exc:
        logger.exception("단일 종목 백테스트 실패(%s): %s", req.ticker, exc)
        raise HTTPException(status_code=503, detail={
            "code": "backtest_failed",
            "message": "백테스트를 끝내지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    return _json_safe(result)


@app.post("/api/single-stock/evaluate")
def single_stock_evaluate(req: SingleStockEvaluateRequest, request: Request):
    """지금 판단 확인 — `action`(BUY/SELL/HOLD)·추천 수량·금액·이유·지표.

    `id`를 주면 등록 종목의 설정으로 계산하고, 없으면 요청 필드로 그 자리에서 계산한다.
    `execute=true`면 실행 모드대로 넘기고(실주문은 브로커 가드를 지난다), `notify=true`면 푸시한다.
    """
    user = _paper_user(request)
    _enforce_rate(request, "single_evaluate",
                  _rate_limit_per_min("SINGLE_EVALUATE_RATE_PER_MIN", 40))
    config = None
    if req.id:
        try:
            config = single_stock.get_config(int(req.id), user["id"])
        except Exception as exc:
            logger.exception("단일 종목 조회 실패: %s", exc)
            config = None
        if not config:
            raise _single_error(ValueError("config_not_found"))
    else:
        payload = req.model_dump()
        payload.pop("id", None)
        payload.pop("execute", None)
        payload.pop("notify", None)
        try:
            config = single_stock.build_config({k: v for k, v in payload.items() if v is not None})
        except ValueError as exc:
            raise _single_error(exc) from exc
        config["user_id"] = user["id"]
        config["id"] = None
    try:
        signal = single_stock.evaluate(config, persist=bool(config.get("id")))
        if req.execute or req.notify:
            if req.execute:
                signal["execution"] = single_stock.execute_signal(config, signal)
            if req.notify and signal.get("action") in ("BUY", "SELL") and \
                    config.get("notify_enabled", True) is not False:
                signal["push"] = single_stock.notify_signal(config, signal)
    except ValueError as exc:
        raise _single_error(exc) from exc
    except Exception as exc:
        logger.exception("단일 종목 판단 실패(%s): %s", config.get("ticker"), exc)
        raise HTTPException(status_code=503, detail={
            "code": "evaluate_failed",
            "message": "판단을 계산하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    return _json_safe(signal)


@app.post("/api/single-stock/check")
def single_stock_check(request: Request, market: str | None = None, force: bool = True):
    """등록 종목 전체 즉시 점검 — 장 마감 자동 점검과 같은 경로(평가 → 실행 → 푸시)."""
    user = _paper_user(request)
    _enforce_rate(request, "single_check",
                  _rate_limit_per_min("SINGLE_CHECK_RATE_PER_MIN", 12))
    try:
        result = single_stock.run_check(user_id=user["id"], market=market, force=force)
    except Exception as exc:
        logger.exception("단일 종목 일괄 점검 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "check_failed",
            "message": "점검을 끝내지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }) from exc
    return _json_safe(result)


def _single_status(exc: Exception) -> int:
    """저장소·네트워크 예외 → HTTP 상태(저장소 문제는 503, 그 밖은 500)."""
    name = type(exc).__name__
    return 503 if name in ("OperationalError", "InterfaceError", "RuntimeError") else 500


# --- 🔨 경매 게임 -------------------------------------------------------------
#
# 모의투자와 **완전히 분리된** 경매 전용 계좌(원화 시드 100만 원 + 달러 $0)·입찰·보유 주식.
# 로그인(PIN 세션)만 같이 쓴다. 하루 3종목(코스피 200 + S&P 500 완전 랜덤)을 프로그램이 임의
# 시작가로 올리고, 공개 경쟁 입찰로 낙찰한다(국장 원화 · 미장 달러 지갑, 필요하면 환전).
#   GET  /api/auction/state           내 계좌(원화·달러)·보유(실제가 평가)·오늘 라운드 3개·랭킹·환율
#   POST /api/auction/bid             공개 경쟁 입찰(통화별 예치·반환은 한 트랜잭션)
#   POST /api/auction/exchange        경매 계좌 원화 ↔ 달러 즉시 환전(스프레드 0.05%)
#   POST /api/auction/sell            낙찰 보유 주식 실제 현재가 매도(국장 원화 · 미장 달러)
#   POST /api/auction/admin/settings  (관리자) 경매 오픈·마감 시각 저장
#   POST /api/auction/admin/open      (관리자) 지금 경매 3개 채우기
#   POST /api/auction/admin/close     (관리자) 진행 중 경매 즉시 마감(개별 또는 전체)
#   POST /api/auction/admin/reset     (관리자) 경매 게임 전체 초기화(계좌 시드 복원, 모의투자 무영향)


def _auction_error(exc: auction.AuctionError) -> HTTPException:
    """`AuctionError` → HTTP 응답(상태·code·사람이 읽는 문장)."""
    detail = {"code": exc.code, "message": exc.message}
    if exc.extra:
        detail.update(exc.extra)
    return HTTPException(status_code=exc.status, detail=detail)


@app.get("/api/auction/state")
def auction_state(request: Request, fresh: bool = False):
    """🔨 경매 화면 전체 — 내 경매 계좌(원화·달러)·보유(실제 현재가 평가)·거래·환전 이력,
    오늘의 라운드 3개(종목·수량·시작가·현재 최고가·최고가 입찰자·입찰 내역), 경매 랭킹,
    오픈/마감 시간표, USD/KRW 환율.

    `fresh=1`이면 시세·랭킹 캐시(8초)를 버리고 새로 계산한다.
    토큰이 없거나 만료면 401이다.
    """
    user = _paper_user(request)
    try:
        if fresh:
            auction.clear_caches()
            auction.leaderboard(force=True)
        body = auction.state(user)
        # 🟢 접속 중 — 경매 랭킹(8초 캐시)은 그대로 두고 접속 표시만 새로 칠한다.
        snap = presence.snapshot()
        presence.decorate_body(body.setdefault("leaderboard", {}), snap)
        body["online_users"] = snap["users"]
        body["online_count"] = snap["count"]
        body["online_window_sec"] = snap["window_sec"]
        if isinstance(body.get("user"), dict):
            body["user"]["is_online"] = presence.is_online(snap, user["id"])
        return body
    except auction.AuctionError as exc:
        raise _auction_error(exc) from exc
    except Exception as exc:
        logger.exception("경매 상태 조회 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "storage_unavailable", "message": "경매 상태를 불러오지 못했어요."})


class AuctionBidRequest(BaseModel):
    """`POST /api/auction/bid` — 대상 라운드와 입찰 금액(그 라운드 통화).

    `amount`(권장) 또는 옛 이름 `amount_krw`를 받는다. 미장 라운드는 달러 금액이다.
    """

    round_id: int | None = None
    amount: float | None = None
    amount_krw: float | None = None


@app.post("/api/auction/bid")
def auction_bid(req: AuctionBidRequest, request: Request):
    """공개 경쟁 입찰 1건 — 첫 입찰은 시작가 이상, 이후는 현재 최고가 + 호가 단위 이상.

    입찰 금액은 내 경매 계좌의 **그 통화 지갑**에서 즉시 예치(차감)되고, 더 높은 입찰이
    들어오면 직전 최고가 입찰자에게 즉시 반환한다. 잔액이 모자라면 400(`insufficient_cash`).
    """
    user = _paper_user(request)
    if not req.round_id:
        latest = auction_store.latest_round()
        if not latest:
            raise HTTPException(status_code=404, detail={
                "code": "round_not_found", "message": "지금 열린 경매가 없어요."})
        round_id = int(latest["id"])
    else:
        round_id = int(req.round_id)
    amount = req.amount if req.amount is not None else req.amount_krw
    try:
        result = auction.place_bid(user, round_id, amount)
    except auction.AuctionError as exc:
        raise _auction_error(exc) from exc
    except Exception as exc:
        logger.exception("경매 입찰 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "storage_unavailable", "message": "입찰을 처리하지 못했어요."})
    return {"ok": True, "round_id": round_id, **result}


class AuctionExchangeRequest(BaseModel):
    """`POST /api/auction/exchange` — 방향(`KRW_TO_USD`/`USD_TO_KRW`)과 보낼 금액."""

    direction: str | None = None
    amount: float | None = None


@app.post("/api/auction/exchange")
def auction_exchange(req: AuctionExchangeRequest, request: Request):
    """경매 계좌 원화 ↔ 달러 즉시 환전 — 실시간 USD/KRW에 스프레드 0.05%를 적용한다.

    `amount`는 보내는 통화의 금액(KRW_TO_USD면 원, USD_TO_KRW면 달러)이다. 이력은
    `auction_exchanges`에 남고, 응답에 적용 환율·수수료·받은 금액·새 잔액이 들어간다.
    """
    user = _paper_user(request)
    try:
        result = auction.exchange(user["id"], req.direction or "", req.amount)
    except auction.AuctionError as exc:
        raise _auction_error(exc) from exc
    except Exception as exc:
        logger.exception("경매 환전 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "storage_unavailable", "message": "환전을 처리하지 못했어요."})
    return {"ok": True, **result}


class AuctionSellRequest(BaseModel):
    """`POST /api/auction/sell` — 낙찰 보유 주식 매도(수량을 비우면 전량)."""

    ticker: str | None = None
    shares: int | None = None


@app.post("/api/auction/sell")
def auction_sell(req: AuctionSellRequest, request: Request):
    """낙찰받은 경매 보유 주식을 **실제 현재가**로 시장가 매도해 현금화한다.

    국장은 원화 지갑(수수료 0.015% + 증권거래세 0.18%), 미장은 달러 지갑(수수료 0.1%)으로
    들어간다. 달러를 원화로 바꾸고 싶으면 `POST /api/auction/exchange`를 쓴다.
    """
    user = _paper_user(request)
    if not (req.ticker or "").strip():
        raise HTTPException(status_code=400, detail={
            "code": "position_not_found", "message": "매도할 종목을 지정해 주세요."})
    try:
        result = auction.sell(user["id"], req.ticker, req.shares)
    except auction.AuctionError as exc:
        raise _auction_error(exc) from exc
    except Exception as exc:
        logger.exception("경매 매도 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "storage_unavailable", "message": "매도를 처리하지 못했어요."})
    auction.clear_caches()
    return {"ok": True, **result}


class AuctionSettingsRequest(BaseModel):
    """`POST /api/auction/admin/settings` — 경매 오픈·마감 시각(`"HH:MM"`, KST)."""

    open_time: str | None = None
    close_time: str | None = None


@app.post("/api/auction/admin/settings")
def auction_admin_settings(req: AuctionSettingsRequest, request: Request):
    """관리자 — 경매 오픈·마감 시각 저장(DB 영속화). 진행 중인 라운드의 마감도 새 시각으로 맞춘다.

    미인증 401 · 비관리자 403(`admin_only`) · 잘못된 시간 400(`time_invalid`·`time_range_invalid`).
    """
    _paper_admin(request, "경매 설정은 관리자 계정에서만 바꿀 수 있어요.")
    if req.open_time is None and req.close_time is None:
        raise HTTPException(status_code=400, detail={
            "code": "time_invalid", "message": "오픈·마감 시각 중 하나는 보내 주세요."})
    try:
        saved = auction.save_schedule(req.open_time, req.close_time)
    except auction.AuctionError as exc:
        raise _auction_error(exc) from exc
    except Exception as exc:
        logger.exception("경매 설정 저장 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "storage_unavailable", "message": "경매 설정을 저장하지 못했어요."})
    return {"ok": True, **saved}


@app.post("/api/auction/admin/open")
def auction_admin_open(request: Request):
    """관리자 — 지금 경매를 3개까지 채운다(부족분만 임의 국장·미장 종목, 임의 시작가).

    이미 3개가 진행 중이면 409(`round_already_open`) — 먼저 '즉시 마감'으로 정산해야 한다.
    """
    _paper_admin(request, "경매 오픈은 관리자 계정에서만 할 수 있어요.")
    try:
        opened = auction.admin_open()
    except auction.AuctionError as exc:
        raise _auction_error(exc) from exc
    except Exception as exc:
        logger.exception("경매 즉시 오픈 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "storage_unavailable", "message": "새 경매를 열지 못했어요."})
    auction.clear_caches()
    return {"ok": True, **opened}


class AuctionCloseRequest(BaseModel):
    """`POST /api/auction/admin/close` — `round_id` 하나 또는 `all=true` 전체."""

    round_id: int | None = None
    all: bool | None = False


@app.post("/api/auction/admin/close")
def auction_admin_close(request: Request, req: AuctionCloseRequest | None = None):
    """관리자 — 경매를 즉시 마감하고 낙찰(또는 유찰) 처리한다(`round_id` 없으면 가장 최근 1개).

    `all=true`면 진행 중인 경매 전부를 마감한다. 낙찰자에게는 푸시가 간다.
    """
    _paper_admin(request, "경매 마감은 관리자 계정에서만 할 수 있어요.")
    payload = req or AuctionCloseRequest()
    try:
        result = auction.admin_close(round_id=payload.round_id,
                                     all_rounds=bool(payload.all))
    except auction.AuctionError as exc:
        raise _auction_error(exc) from exc
    except Exception as exc:
        logger.exception("경매 즉시 마감 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "storage_unavailable", "message": "경매를 마감하지 못했어요."})
    auction.clear_caches()
    auction.leaderboard(force=True)
    return {"ok": True, **result}


@app.post("/api/auction/admin/reset")
def auction_admin_reset(request: Request):
    """관리자 — 경매 게임 **전체 초기화**: 모든 경매 계좌를 시드(100만 원 · $0)로 되돌리고
    라운드·입찰·보유·체결·환전 이력을 지운다. 오픈·마감 시각 설정과 모의투자 계좌·유저 계정·
    성적표는 그대로 둔다. 비관리자 403(`admin_only`)·미인증 401.
    """
    _paper_admin(request, "경매 초기화는 관리자 계정에서만 할 수 있어요.")
    try:
        result = auction.reset_game()
    except auction.AuctionError as exc:
        raise _auction_error(exc) from exc
    except Exception as exc:
        logger.exception("경매 전체 초기화 실패: %s", exc)
        raise HTTPException(status_code=503, detail={
            "code": "storage_unavailable", "message": "경매를 초기화하지 못했어요."})
    auction.leaderboard(force=True)
    return {"ok": True, **result}
