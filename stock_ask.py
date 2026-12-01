"""🔍 주식 질문 — 종목명·티커·자연어 질문 하나를 실제 수치 + AI 판단 카드로 바꾼다.

기존 `/api/screen`은 S&P 500·코스피 200 안에서 조건에 맞는 종목을 **발굴**하는 화면이고,
`/api/stock/{ticker}`는 이미 아는 티커의 현재가·분기 실적만 보여 준다. 이 모듈은 그 사이의
빈칸을 채운다 — "삼성전자 지금 사도 돼?", "SKHY", "팔란티어 장기 보유 어때?"처럼 **종목이
정해지지 않은 질문**을 받아

1. 어떤 상장 종목인지 찾고(코스피 200 밖 코스닥·미국 중소형주·ETF·ADR 포함),
2. 서버가 직접 조회한 최신 수치(현재가·RSI·MACD·이평선·지지/저항·PER·PBR·영업이익률 등)로
   정량 점수를 매긴 뒤,
3. 그 수치를 Gemini에 넘겨 `매수/매도/관망` + 추천지수 + 근거/리스크를 받아 돌려준다.

설계 원칙
- **지어내지 않는다**: AI에는 서버가 조회한 값만 넘기고, 없는 값은 null로 남긴다.
- **500으로 죽지 않는다**: 티커 해석·시세·재무·AI 어느 단계가 실패해도 정량 점수 기반
  폴백 카드를 200으로 돌려준다(티커를 끝내 못 찾은 경우만 404).
- **비용을 아낀다**: 같은 (티커, 질문, 현재가 구간)의 AI 판단은 `ASK_CACHE_TTL`(기본 4분) 동안 재사용한다.
  캐시 키에 현재가 구간을 넣어 가격이 크게 움직이면 옛 가격 문장을 다시 쓰지 않고,
  정적 이름 목록(코스피 200 내장 + 별칭)으로 먼저 찾아 네이버·Yahoo 호출을 줄인다.
- **후보 칩(티커 지정)은 그 종목만 본다**: 이전 질문 문장(다른 종목 비교 등)을 AI 프롬프트에
  섞지 않고, 선택된 종목명을 질문으로 고정해 판단·캐시가 섞이지 않게 한다.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import threading
import time

import pandas as pd

import naver_finance
import prob_stats
import realtime_quotes
import scoring
import stock_tools

logger = logging.getLogger("stock_ask")

MAX_QUERY_LEN = 300
MAX_CANDIDATES = 5
RESOLVE_SEARCH_TIMEOUT = 6.0

# AI 판단 캐시 — 같은 질문을 다시 눌렀을 때 Gemini를 또 부르지 않는다(수치는 매번 새로 조회).
# 600초(10분)는 화면의 새 현재가와 어긋난 옛 가격 문장을 너무 오래 재사용해 240초(4분)로 줄였다.
ASK_CACHE_TTL = max(0, int(os.environ.get("ASK_CACHE_TTL", "240")))
_ASK_CACHE: dict[tuple, tuple[float, dict, str | None]] = {}
_ASK_LOCK = threading.Lock()

ACTIONS = ("매수", "매도", "관망")

# 한국 투자자가 흔히 쓰는 이름·발음 → 야후 티커. 네이버 자동완성은 한글 공식 종목명만 알고,
# 야후 검색은 "팔란티어" 같은 음차를 거의 못 찾기 때문에 이 표가 실질적인 폴백이 된다.
ALIASES: dict[str, str] = {
    # 미국 대형주
    "테슬라": "TSLA", "애플": "AAPL", "엔비디아": "NVDA", "엔비디아주": "NVDA",
    "마이크로소프트": "MSFT", "마소": "MSFT", "구글": "GOOGL", "알파벳": "GOOGL",
    "아마존": "AMZN", "메타": "META", "페이스북": "META", "넷플릭스": "NFLX",
    "브로드컴": "AVGO", "인텔": "INTC", "퀄컴": "QCOM", "마이크론": "MU",
    "대만반도체": "TSM", "tsmc": "TSM", "버크셔": "BRK-B", "버크셔해서웨이": "BRK-B",
    "코카콜라": "KO", "펩시": "PEP", "맥도날드": "MCD", "디즈니": "DIS", "보잉": "BA",
    "jp모건": "JPM", "제이피모건": "JPM", "비자": "V", "마스터카드": "MA",
    "월마트": "WMT", "코스트코": "COST", "일라이릴리": "LLY", "노보노디스크": "NVO",
    "팔란티어": "PLTR", "스타벅스": "SBUX", "나이키": "NKE", "엑슨모빌": "XOM",
    "셰브론": "CVX", "오라클": "ORCL", "세일즈포스": "CRM", "어도비": "ADBE",
    "우버": "UBER", "에어비앤비": "ABNB", "코인베이스": "COIN", "소파이": "SOFI",
    "아이온큐": "IONQ", "리비안": "RIVN", "루시드": "LCID", "포드": "F", "제너럴모터스": "GM",
    "버라이즌": "VZ", "존슨앤존슨": "JNJ", "화이자": "PFE", "모더나": "MRNA",
    "유나이티드헬스": "UNH", "캐터필러": "CAT", "제너럴일렉트릭": "GE", "3m": "MMM",
    "팔란티어테크놀로지스": "PLTR", "슈퍼마이크로": "SMCI", "아스트라제네카": "AZN",
    "노키아": "NOK", "소니": "SONY", "도요타": "TM", "혼다": "HMC", "알리바바": "BABA",
    "비야디": "BYDDY", "텐센트": "TCEHY", "삼성전자우": "005935",
    # 한국 종목(공식명과 다른 줄임말)
    "삼전": "005930.KS", "하이닉스": "000660.KS", "현차": "005380.KS", "기아차": "000270.KS",
    "네이버": "035420.KS", "엘지에너지솔루션": "373220.KS", "엘지화학": "051910.KS",
    "삼바": "207940.KS", "카뱅": "323410.KS", "kb금융": "105560.KS", "포스코": "005490.KS",
}

# 질문에 흔히 나오는 말 — 이 말이 섞인 문장은 Yahoo에 통째로 검색하지 않고 종목명 후보만 찾는다.
_QUESTION_WORDS = (
    "지금", "사도", "살까", "살려", "팔아", "팔까", "어때", "어떠", "어떤", "됩", "될까", "돼",
    "무슨", "뭐", "전망", "분석", "보유", "매수", "매도", "좋을까", "괜찮", "요즘", "오늘",
    "내일", "장기", "단기", "수익", "리스크", "위험", "비교", "알려", "추천", "하는게", "할까",
)

# 문장에서 티커처럼 보여도 종목이 아닌 흔한 영단어(대문자 티커 오인 방지).
_STOPWORDS = {
    "A", "I", "OK", "THE", "AND", "OR", "BUY", "SELL", "HOLD", "ETF", "PER", "PBR",
    "RSI", "MACD", "AI", "CEO", "USA", "US", "KR", "KOSPI", "KOSDAQ",
}

_KR_TOKEN_RE = re.compile(r"[가-힣][가-힣A-Za-z0-9&·\-]{1,14}")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9.\-]{0,9}")
_US_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9\-]{0,9}$")
_CODE_RE = re.compile(r"^[0-9][0-9A-Z]{5}$")
_KOREAN_RE = re.compile(r"[가-힣]")

_name_index_cache: dict[str, tuple[str, str]] | None = None
_name_index_lock = threading.Lock()


# --- 작은 유틸 ---------------------------------------------------------------

def _now_kst() -> str:
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="seconds")


def _num(value):
    """JSON 친화적 float 또는 None(NaN·inf·불리언 제외)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out or out in (float("inf"), float("-inf")):
        return None
    return out


def _round(value, digits: int = 2):
    num = _num(value)
    return None if num is None else round(num, digits)


def _ticker_of(value) -> str:
    return str(value or "").strip().upper()


def _name_index() -> dict[str, tuple[str, str]]:
    """한글 종목명 → (야후 티커, 표시명) 정적 목록.

    네트워크를 타지 않는다 — 코스피 200 내장 목록 + 자주 찾는 코스닥 종목 + 별칭만 쓴다.
    (라이브 코스피 200 표를 부르면 콜드 스타트에서 8초가 더 걸리고, 그 목록은 대부분 위
    내장 목록과 겹친다.)
    """
    global _name_index_cache
    if _name_index_cache is not None:
        return _name_index_cache
    with _name_index_lock:
        if _name_index_cache is not None:
            return _name_index_cache
        index: dict[str, tuple[str, str]] = {}
        for code, name in getattr(naver_finance, "KOSPI200_FALLBACK", ()):
            if name:
                index[name] = (f"{code}.KS", name)
        for name, code in getattr(naver_finance, "EXTRA_NAMES", {}).items():
            index.setdefault(name, (f"{code}.KQ", name))
        for alias, ticker in ALIASES.items():
            index.setdefault(alias, (ticker, alias))
        _name_index_cache = index
        return index


def _candidate(ticker, name=None, exchange="", currency=None, source="") -> dict:
    sym = _ticker_of(ticker)
    return {
        "ticker": sym,
        "name": (name or "").strip() or sym,
        "exchange": (exchange or "").strip(),
        "currency": (currency or naver_finance.currency_for(sym) or
                     ("KRW" if naver_finance.is_korean_ticker(sym) else "USD")),
        "source": source,
    }


def _add_candidate(out: list[dict], seen: set[str], ticker, name=None, exchange="",
                   currency=None, source="") -> None:
    sym = _ticker_of(ticker)
    if not sym or sym in seen:
        return
    seen.add(sym)
    out.append(_candidate(sym, name, exchange, currency, source))


def _mention_candidates(query: str, out: list[dict], seen: set[str]) -> None:
    """문장 안에 들어 있는 한글 종목명·별칭을 긴 이름부터 찾아 후보로 넣는다(네트워크 0회)."""
    index = _name_index()
    lowered = query.lower()
    matched: list[tuple[int, str]] = []
    for name in index:
        if not name:
            continue
        if name.isascii():
            # 영문 별칭(TSMC 등)은 단어 경계로만 — "AMD"가 "AMDEX" 안에서 걸리지 않게.
            if re.search(rf"(?<![A-Za-z]){re.escape(name.lower())}(?![A-Za-z])", lowered):
                matched.append((len(name), name))
        elif name in query:
            matched.append((len(name), name))
    for _, name in sorted(matched, reverse=True)[:3]:
        ticker, label = index[name]
        _add_candidate(out, seen, ticker, label, source="name")


def _looks_like_plain_query(query: str) -> bool:
    """질의 전체가 종목명·코드·티커 하나로 보이는가(공백·문장부호 없이 짧음)."""
    q = query.strip()
    if not q or len(q) > 20 or " " in q:
        return False
    return bool(_KOREAN_RE.search(q) or _US_TICKER_RE.match(q.upper()) or _CODE_RE.match(q.upper()))


def _yahoo_search(query: str, limit: int = 6) -> list[dict]:
    """Yahoo 종목 검색(벽시계 타임아웃). 실패하면 빈 목록 — 티커 해석은 다른 경로로 계속된다."""
    try:
        import yfinance as yf
    except Exception:  # pragma: no cover - yfinance 미설치 환경
        return []
    q = (query or "").strip()
    if not q:
        return []
    try:
        quotes = stock_tools.call_with_timeout(
            lambda: yf.Search(q, max_results=max(1, limit)).quotes or [],
            RESOLVE_SEARCH_TIMEOUT,
        ) or []
    except stock_tools.CallTimeout:
        logger.warning("Yahoo 종목 검색 시간 초과: %s", q[:40])
        return []
    except Exception as exc:
        logger.warning("Yahoo 종목 검색 실패(%s): %s: %s", q[:40], type(exc).__name__, str(exc)[:120])
        return []
    rows: list[dict] = []
    for item in quotes:
        if not isinstance(item, dict):
            continue
        sym = _ticker_of(item.get("symbol"))
        if not sym:
            continue
        if item.get("quoteType") not in (None, "EQUITY", "ETF"):
            continue
        rows.append(_candidate(
            sym,
            item.get("shortname") or item.get("longname") or sym,
            item.get("exchDisp") or item.get("exchange") or "",
            None,
            "yahoo_search",
        ))
    return rows


def _extract_tokens(query: str) -> tuple[list[str], list[str]]:
    """문장에서 (한글 토큰, ASCII 토큰)을 뽑는다. 길이·중복·불용어를 걸러 낸다."""
    korean: list[str] = []
    for token in _KR_TOKEN_RE.findall(query):
        token = token.strip("·-")
        if len(token) >= 2 and token not in korean:
            korean.append(token)
    ascii_tokens: list[str] = []
    for token in _ASCII_TOKEN_RE.findall(query):
        upper = token.upper().rstrip(".")
        if len(upper) < 2 or upper in _STOPWORDS or upper in ascii_tokens:
            continue
        if _US_TICKER_RE.match(upper):
            ascii_tokens.append(upper)
    return korean, ascii_tokens


def _gemini_ticker(query: str, ai_call) -> dict | None:
    """규칙으로 못 찾았을 때 Gemini에게 상장 티커 하나를 물어본다(실패하면 None)."""
    if ai_call is None:
        return None
    prompt = (
        "다음 문장에서 사용자가 분석하려는 **상장 주식 한 종목**을 골라라.\n"
        f"문장: \"{query[:200]}\"\n"
        "규칙: 실제 상장 종목만. 한국 종목이면 티커에 .KS(코스피) 또는 .KQ(코스닥)를 붙여라"
        "(예: 삼성전자 → 005930.KS). 미국 종목은 그대로(예: 팔란티어 → PLTR). "
        "확실하지 않으면 ticker를 null로 둬라.\n"
        "아래 JSON만 출력해라: {\"ticker\": \"PLTR\", \"name\": \"Palantir\", \"currency\": \"USD\"}"
    )
    try:
        text = ai_call(prompt)
    except Exception as exc:  # AI 없이도 카드를 만들어야 한다
        logger.warning("티커 추정 AI 실패: %s: %s", type(exc).__name__, str(exc)[:120])
        return None
    data = parse_json_object(text)
    if not isinstance(data, dict):
        return None
    sym = _ticker_of(data.get("ticker"))
    if not sym or not (_US_TICKER_RE.match(sym) or naver_finance.is_korean_ticker(sym)
                       or _CODE_RE.match(sym)):
        return None
    return _candidate(sym, data.get("name"), "", data.get("currency"), "gemini")


def resolve(query: str, ai_call=None) -> list[dict]:
    """종목명·티커·자연어 질문 → 후보 티커 목록(최유력 순, 최대 MAX_CANDIDATES개).

    네트워크 호출은 필요한 만큼만 한다: 정적 이름 목록·별칭 → (모자라면) 네이버 해석 →
    (모자라면) Yahoo 검색 → (그래도 없으면) Gemini 추정.
    """
    q = (query or "").strip()
    if not q:
        return []
    out: list[dict] = []
    seen: set[str] = set()

    # 1) 정적 이름·별칭(네트워크 0회) — 공식명·줄임말·음차가 맞으면 여기서 끝낸다.
    #    (네이버·Yahoo를 한 번 더 부르면 콜드 스타트에서 8~16초가 그대로 늘어난다.)
    _mention_candidates(q, out, seen)
    if out:
        return out[:MAX_CANDIDATES]

    upper = q.upper()
    plain = _looks_like_plain_query(q)
    if plain and _CODE_RE.match(upper) and not _KOREAN_RE.search(q):
        # 6자리 코드 — 시장 접미사를 모르므로 코스피·코스닥을 모두 후보로 둔다.
        _add_candidate(out, seen, f"{upper}.KS", source="code")
        _add_candidate(out, seen, f"{upper}.KQ", source="code")
    elif plain and _US_TICKER_RE.match(upper) and not _KOREAN_RE.search(q):
        _add_candidate(out, seen, upper, source="ticker")

    # 2) 네이버 해석 — 한글 공식 종목명·코드 (질의 전체 또는 문장 속 한글 토큰 하나)
    naver_targets: list[str] = []
    if plain and _KOREAN_RE.search(q):
        naver_targets.append(q)
    else:
        korean_tokens, _ = _extract_tokens(q)
        if korean_tokens:
            naver_targets.append(max(korean_tokens, key=len))
    for target in naver_targets[:2]:
        try:
            resolved = naver_finance.resolve_ticker(target)
        except Exception as exc:
            logger.warning("네이버 해석 실패(%s): %s: %s", target[:30], type(exc).__name__, str(exc)[:120])
            resolved = None
        if isinstance(resolved, dict) and resolved.get("ticker"):
            _add_candidate(out, seen, resolved["ticker"], resolved.get("name"),
                           resolved.get("exchange"), resolved.get("currency"), "naver")

    # 3) Yahoo 검색 — 질의 원문(종목명처럼 짧을 때) + 문장 속 한글·영문 토큰(최대 2회)
    searches: list[str] = []
    tokens_lower = [w for w in re.split(r"[^0-9A-Za-z가-힣]+", q.lower()) if w]
    word_count = len(tokens_lower)
    if word_count <= 3 and not any(word in q for word in _QUESTION_WORDS):
        searches.append(q)
    korean_tokens, ascii_tokens = _extract_tokens(q)
    searches.extend(sorted(korean_tokens, key=len, reverse=True)[:1])
    searches.extend([t for t in sorted(ascii_tokens, key=len, reverse=True) if len(t) >= 3][:1])
    for term in searches[:2]:
        for row in _yahoo_search(term):
            _add_candidate(out, seen, row["ticker"], row["name"], row["exchange"],
                           row["currency"], "yahoo_search")

    # 4) 그래도 후보가 없으면 Gemini에게 티커를 묻는다
    if not out:
        guess = _gemini_ticker(q, ai_call)
        if guess:
            _add_candidate(out, seen, guess["ticker"], guess["name"], "", guess["currency"], "gemini")

    return out[:MAX_CANDIDATES]


def search(query: str, market: str | None = None, limit: int = 8) -> list[dict]:
    """종목 검색 — 이름·코드·티커 → **여러 후보**(시장 필터 + 현재가)를 돌려준다.

    수동 주문 화면(웹·앱)과 `/api/search`가 쓴다. `resolve()`와 같은 소스(내장 이름·별칭 →
    네이버 자동완성 → Yahoo 검색)를 순서대로 보되 결과를 **하나로 줄이지 않고** 목록으로 준다.
    Gemini 추정은 부르지 않는다 — 검색은 빠르고 값싸야 한다(타이핑 중에 여러 번 부른다).

    `market`: `"KR"`/`"US"`면 그 시장 종목만, 비우면 둘 다.
    반환 행: `{ticker, symbol, name, exchange, currency, market, price, price_source, source}`
    """
    q = (query or "").strip()[:80]
    if not q:
        return []
    scope = str(market or "").strip().upper()
    scope = {"USA": "US", "KOR": "KR"}.get(scope, scope)
    if scope not in ("KR", "US"):
        scope = ""

    out: list[dict] = []
    seen: set[str] = set()
    upper = q.upper()
    plain = _looks_like_plain_query(q)
    korean = bool(_KOREAN_RE.search(q))

    # 1) 내장 이름·별칭(네트워크 0회) — "삼성전자"·"테슬라"·"삼전"처럼 바로 아는 이름
    _mention_candidates(q, out, seen)

    # 1-1) 이미 정확히 맞는 이름·티커가 있으면 네이버를 부르지 않는다(네트워크 0회).
    exact_hit = any(row["ticker"] == upper or row.get("name") == q for row in out)

    # 2) 네이버 자동완성 — 한글 부분 이름·6자리 코드·한국 종목의 영문명("SK"·"NAVER")
    if scope != "US" and not exact_hit and (korean or _CODE_RE.match(upper) or plain):
        try:
            resolved = naver_finance.resolve_ticker(q)
        except Exception as exc:
            logger.warning("검색 네이버 해석 실패(%s): %s: %s", q[:30], type(exc).__name__,
                           str(exc)[:120])
            resolved = None
        for row in (resolved or {}).get("candidates") or []:
            _add_candidate(out, seen, row.get("ticker"), row.get("name"), row.get("exchange"),
                           row.get("currency"), "naver")

    # 3) 티커·코드를 그대로 입력한 경우(정적 목록에 없는 종목 포함)
    if plain and _CODE_RE.match(upper) and not korean:
        _add_candidate(out, seen, f"{upper}.KS", source="code")
        _add_candidate(out, seen, f"{upper}.KQ", source="code")
    elif plain and _US_TICKER_RE.match(upper) and not korean:
        _add_candidate(out, seen, upper, source="ticker")

    # 4) Yahoo 검색 — S&P 500·코스피 200 밖(코스닥·미국 중소형주·ETF)까지 넓힌다
    if len(out) < max(1, limit):
        for row in _yahoo_search(q, limit=max(limit, 6)):
            _add_candidate(out, seen, row["ticker"], row["name"], row["exchange"],
                           row["currency"], "yahoo_search")

    rows: list[dict] = []
    for row in out:
        row_market = "KR" if naver_finance.is_korean_ticker(row["ticker"]) else "US"
        if scope and row_market != scope:
            continue
        row["market"] = row_market
        row["symbol"] = row["ticker"]          # 기존 `/api/search` 응답 키와 맞춘다
        rows.append(row)
    rows = rows[:limit]

    # 5) 현재가 — 실시간 시세 한 번(한국은 네이버 1회·미국은 Finnhub/시간외). 실패해도 목록은 준다.
    symbols = [row["ticker"] for row in rows]
    quotes: dict[str, dict] = {}
    if symbols:
        try:
            quotes = realtime_quotes.get_prices(symbols)
        except Exception as exc:
            logger.warning("검색 시세 조회 실패: %s: %s", type(exc).__name__, str(exc)[:120])
            quotes = {}
    for row in rows:
        quote = quotes.get(row["ticker"]) or {}
        try:
            row["price"] = round(float(quote["price"]), 4) if quote.get("price") else None
        except (TypeError, ValueError):
            row["price"] = None
        row["price_source"] = realtime_quotes.source_of(quote) if row["price"] else None
    return rows


# --- 수치 조립 ---------------------------------------------------------------

def load_metrics(ticker: str) -> dict | None:
    """한 종목의 지표·재무 행을 가져온다(실패하면 None). 실시간 현재가를 덮어쓴다."""
    sym = _ticker_of(ticker)
    if not sym:
        return None
    try:
        row = stock_tools.get_stock_metrics(sym)
    except Exception as exc:
        logger.warning("%s: 지표 조회 실패 → %s: %s", sym, type(exc).__name__, str(exc)[:160])
        return None
    if not isinstance(row, dict) or row.get("error"):
        return None
    if _num(row.get("price")) in (None, 0):
        return None
    try:
        stock_tools.apply_realtime_prices([row])
    except Exception as exc:  # 실시간 시세 실패 → 일봉 종가 유지
        logger.warning("%s: 실시간 시세 오버레이 실패 → %s: %s", sym, type(exc).__name__, str(exc)[:120])
        row.setdefault("price_source", realtime_quotes.SOURCE_DAILY)
    return row


def _levels_and_change(ticker: str, price: float | None) -> dict:
    """20·60일 지지/저항과 전일 대비 등락률 — 지표 조회가 이미 받아 둔 6개월 일봉을 재사용한다.

    일봉에 문자열·빈 값·NaN이 섞여도 예외를 올리지 않는다(지표는 있는 것만 쓰고 나머지는 None).
    이 함수가 예외를 올리면 카드 전체가 503이 되므로, 모듈 원칙(500·503으로 죽지 않는다)을 지킨다.
    """
    out = {"support20": None, "resistance20": None, "support60": None, "resistance60": None,
           "change_pct": None, "probabilities": prob_stats.empty()}
    try:
        hist = stock_tools.get_history(_ticker_of(ticker), "6mo")
    except Exception:
        hist = None
    if hist is None or getattr(hist, "empty", True) or "Close" not in getattr(hist, "columns", []):
        return out
    # 최근 6개월 실측 확률·기대값 — 같은 일봉(이미 지표 조회가 받아 둔 캐시)으로 계산한다(추가 네트워크 0회).
    try:
        out["probabilities"] = prob_stats.analyze(hist, price=price)
    except Exception as exc:  # 비정상 일봉 — 확률만 비우고 지지/저항은 계속
        logger.warning("%s: 실측 확률 계산 실패 → %s: %s", ticker, type(exc).__name__, str(exc)[:120])
        out["probabilities"] = prob_stats.empty()
    close = _numeric_series(hist["Close"])
    if close is None or len(close) < 2:
        return out
    highs = _numeric_series(hist["High"]) if "High" in hist.columns else None
    lows = _numeric_series(hist["Low"]) if "Low" in hist.columns else None
    highs = close if highs is None else highs
    lows = close if lows is None else lows
    for window, key in ((20, "20"), (60, "60")):
        if len(close) >= window:
            if len(lows):
                out[f"support{key}"] = _round(lows.tail(window).min())
            if len(highs):
                out[f"resistance{key}"] = _round(highs.tail(window).max())
    last = _num(price) or _num(close.iloc[-1])
    prev = _num(close.iloc[-2])
    if last and prev:
        out["change_pct"] = _round((last - prev) / prev * 100.0)
    return out


def _numeric_series(values):
    """일봉 한 열 → 숫자 Series(문자열·NaN은 버림). 다 숫자가 아니면 None. 예외를 올리지 않는다."""
    try:
        series = pd.to_numeric(values, errors="coerce").dropna()
    except Exception as exc:  # DataFrame이 아닌 이상한 값이 들어온 경우
        logger.warning("일봉 숫자 변환 실패: %s: %s", type(exc).__name__, str(exc)[:120])
        return None
    try:
        if series.empty:
            return None
    except Exception:
        return None
    return series


def _supplement_financials(sym: str, financials: dict) -> None:
    """지표 행이 비운 PBR·EPS·배당수익률을 한국 종목이면 네이버 금융(6시간 캐시)에서 채운다.

    `stock_tools`의 재무 파이프라인은 PER·성장률·이익률·부채비율만 옮기므로, 한국 종목은
    네이버 통합 시세가 이미 갖고 있는 PBR·EPS·배당을 여기서 보탠다(추가 네트워크는 캐시 미스 때 1회).
    미국 종목은 Yahoo t.info가 데이터센터 IP에서 막히는 경우가 많아 비워 둔다(null = 자료 없음).
    """
    if not naver_finance.is_korean_ticker(sym):
        return
    if all(financials.get(key) is not None
           for key in ("pbr", "eps", "dividend_yield")):
        return
    try:
        fund = naver_finance.get_fundamentals(sym) or {}
    except Exception as exc:
        logger.warning("%s: 네이버 재무 보충 실패 → %s: %s", sym, type(exc).__name__, str(exc)[:120])
        return
    for key in ("pbr", "eps", "dividend_yield", "trailing_pe", "forward_pe",
                "revenue_growth", "operating_margins", "debt_to_equity"):
        if financials.get(key) is None and fund.get(key) is not None:
            financials[key] = _round(fund[key], 4)


def _display_name(candidate: dict, row: dict) -> str:
    """카드에 보일 종목명 — 후보 이름이 티커와 같으면 지표 행의 실제 이름을 쓴다."""
    sym = str(candidate.get("ticker") or "").strip()
    for value in (candidate.get("name"), row.get("name")):
        text = str(value or "").strip()
        if text and text.upper() != sym.upper():
            return text
    return sym


def build_payload(query: str, candidate: dict, row: dict, strategy: str,
                  intents: list[str], probabilities: dict | None = None,
                  explicit_ticker: bool = False) -> dict:
    """지표 행 + 정량 점수 → AI에 넘기고 화면에 그릴 카드 dict.

    `probabilities`를 주면 그 값을 쓰고, 없으면 지지/저항 계산이 같은 일봉으로 방금 센 값을 쓴다.
    `explicit_ticker`는 후보 칩처럼 티커가 직접 지정된 요청 — 프롬프트가 그 종목만 보게 한다.
    """
    sym = candidate["ticker"]
    price = _round(row.get("price"))
    try:
        levels = _levels_and_change(sym, price)
    except Exception as exc:  # 일봉이 비정상이어도 카드는 만든다(503 대신 지지/저항 없이)
        logger.warning("%s: 지지·저항 계산 실패 → 기본값: %s: %s",
                       sym, type(exc).__name__, str(exc)[:160])
        levels = {"support20": None, "resistance20": None, "support60": None,
                  "resistance60": None, "change_pct": None, "probabilities": prob_stats.empty()}
    if probabilities is None:
        probabilities = levels.get("probabilities") or prob_stats.empty()
    quant_score, signals = scoring.score_stock(row, strategy, intents=intents)
    indicators = {
        "rsi14": _round(row.get("rsi14")),
        "macd": _round(row.get("macd"), 4),
        "macd_signal": _round(row.get("macd_signal"), 4),
        "macd_hist": _round(row.get("macd_hist"), 4),
        "macd_cross": row.get("macd_cross") or "none",
        "ma20": _round(row.get("ma20")),
        "ma60": _round(row.get("ma60")),
        "trend": row.get("trend"),
        "support20": levels["support20"],
        "resistance20": levels["resistance20"],
        "support60": levels["support60"],
        "resistance60": levels["resistance60"],
        "bb_upper": _round(row.get("bb_upper")),
        "bb_lower": _round(row.get("bb_lower")),
        "bb_pct_b": _round(row.get("bb_pct_b")),
        "volume_ratio": _round(row.get("volume_ratio")),
        "drawdown_from_high_pct": _round(row.get("drawdown_from_high_pct")),
        "range_position_pct": _round(row.get("range_position_pct")),
    }
    financial_keys = ("trailing_pe", "forward_pe", "pbr", "eps", "operating_margins",
                      "revenue_growth", "debt_to_equity", "dividend_yield")
    financials = {key: _round(row.get(key), 4) for key in financial_keys}
    _supplement_financials(sym, financials)
    financials["sector"] = row.get("sector")
    financials["industry_pe"] = _round(row.get("industry_pe"))
    if row.get("financials_note"):
        financials["note"] = row.get("financials_note")
    if row.get("financials_source"):
        financials["source"] = row.get("financials_source")
    return {
        "query": query,
        "ticker": sym,
        "explicit_ticker": bool(explicit_ticker),
        "name": _display_name(candidate, row),
        "exchange": candidate.get("exchange") or "",
        # 응답의 currency는 지표 행이 준 시장 통화를 최우선으로 신뢰한다(미국 ETF 오분류 방지).
        "currency": (row.get("currency") or candidate.get("currency") or "USD"),
        "price": price,
        "price_source": row.get("price_source") or realtime_quotes.SOURCE_DAILY,
        "market_status": row.get("market_status"),
        "change_pct": levels["change_pct"],
        "currency_note": row.get("financials_note"),
        "quant_score": quant_score,
        "signals": signals,
        "strategy": strategy,
        "indicators": indicators,
        "financials": financials,
        "probabilities": probabilities,
    }


# --- Gemini 판단 -------------------------------------------------------------

def build_prompt(payload: dict) -> str:
    """실제 수치 + 사용자 질문 → Gemini 판단 프롬프트(JSON만 출력)."""
    data = {
        "ticker": payload["ticker"],
        "name": payload["name"],
        "currency": payload["currency"],
        "price": payload["price"],
        "change_pct": payload["change_pct"],
        "quant_score": payload["quant_score"],
        "signals": payload["signals"],
        "indicators": payload["indicators"],
        "financials": payload["financials"],
        "probabilities_6m": payload.get("probabilities"),
    }
    return (
        "너는 개인 투자자의 주식 질문에 답하는 분석 보조다. 아래 [실제 데이터]는 서버가 방금 "
        "조회한 최신 값이다. 여기에 없는 수치·뉴스·목표주가를 절대 지어내지 마라. null이면 "
        "'자료 없음'으로 취급해라.\n"
        f"[사용자 질문] {payload['query'][:300]}\n"
        f"{_focus_line(payload)}"
        f"[실제 데이터] {json.dumps(data, ensure_ascii=False)}\n"
        "[지침]\n"
        "- action은 \"매수\"·\"매도\"·\"관망\" 중 하나. 질문이 단기/장기 중 무엇을 묻는지 보고 판단해라.\n"
        "- score는 0~100 추천지수(높을수록 지금 매수 매력이 큼). quant_score(서버 기술적·재무 점수)를 참고하되 "
        "과열(RSI 70↑)·역배열·고평가 리스크는 낮춰라.\n"
        "- summary는 1~2문장 결론(핵심 수치 포함). reasons 2~4개, risks 1~2개, 각 항목 한 문장.\n"
        "- 통화 표기는 currency를 따른다(KRW → ₩65,400 / USD → $352.45). 환산하지 마라.\n"
        "- probabilities_6m은 서버가 최근 6개월 일봉(약 120거래일)을 되감아 센 **실측 통계**다. "
        "prob_up_5_first_10d / prob_down_5_first_10d(10거래일 내 +5% 먼저 vs -5% 먼저), "
        "expected_value_10d_pct(왕복 비용 0.25% 반영 기대 수익률)를 판단에 직접 인용해라. "
        "기대값이 마이너스면 매수 근거를 약화시키고, price_percentile_6m이 90 이상인데 기대값도 "
        "마이너스면 '고점 추격 매수' 리스크로 명시해라. 표본(samples)이 작으면 단정하지 마라.\n"
        "- 확정적 수익 약속·과장은 금지. 투자 판단의 책임은 사용자에게 있다는 전제로 써라.\n"
        "반드시 아래 JSON만 출력해라:\n"
        "{\"action\": \"관망\", \"score\": 60, \"summary\": \"...\", \"reasons\": [\"...\", \"...\"], "
        "\"risks\": [\"...\"]}"
    )


def parse_json_object(text) -> dict | None:
    """모델 응답 텍스트 → dict(코드펜스·앞뒤 잡문 허용). 실패하면 None."""
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(text or "").strip())
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.S)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def _clean_action(value) -> str | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text in ("매수", "buy", "strong buy", "적극매수"):
        return "매수"
    if text in ("매도", "sell", "reduce", "비중축소"):
        return "매도"
    if text in ("관망", "hold", "대기", "중립", "보유"):
        return "관망"
    return None


def _action_from_score(score: int) -> str:
    if score >= 70:
        return "매수"
    if score <= 40:
        return "매도"
    return "관망"


def _string_list(value, limit: int) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text[:300])
        if len(out) >= limit:
            break
    return out


def _focus_line(payload: dict) -> str:
    """후보 칩으로 티커가 지정된 요청 — 이 종목 하나만 보라고 프롬프트에 못박는다(M1).

    질문 문장에 다른 종목이 남아 있어도(예: \"테슬라 애플 비교\"에서 애플 칩) AI가 두 회사를
    함께 다루거나 비교하지 않게 한다.
    """
    if not payload.get("explicit_ticker"):
        return ""
    return (f"[분석 대상] {payload['ticker']} {payload.get('name') or ''} **단일 종목**만 분석해라. "
            "질문 문장에 다른 종목이 있어도 무시하고 이 종목의 수치만 근거로 써라.\n")


def clean_judgment(data, payload: dict) -> dict | None:
    """모델 JSON을 화면 계약(action·score·summary·reasons·risks)으로 정규화한다."""
    if not isinstance(data, dict):
        return None
    quant = _quant_of(payload)
    score_num = _num(data.get("score"))
    score = int(round(score_num)) if score_num is not None else quant
    score = max(0, min(100, score))
    action = _clean_action(data.get("action")) or _action_from_score(score)
    summary = str(data.get("summary") or "").strip()[:600]
    reasons = _string_list(data.get("reasons"), 4)
    risks = _string_list(data.get("risks"), 2)
    if not summary:
        summary = f"{payload.get('name') or payload['ticker']} 추천지수 {score}점 — {action} 의견입니다."
    if len(reasons) < 2:
        fillers = [str(s) for s in (payload.get("signals") or [])]
        for item in fillers:
            if item not in reasons:
                reasons.append(item)
            if len(reasons) >= 2:
                break
    if not reasons:
        reasons = [f"서버 정량 점수 {quant}점 — 제공된 지표 기준"]
    if not risks:
        risks = ["AI가 제시하지 않은 리스크는 별도 확인이 필요합니다."]
    return {"action": action, "score": score, "summary": summary,
            "reasons": reasons[:4], "risks": risks[:2]}


def fallback_judgment(payload: dict) -> dict:
    """Gemini를 못 썼을 때 — 서버가 계산한 점수·신호만으로 만드는 카드(지어낸 내용 없음)."""
    quant = _quant_of(payload)
    action = _action_from_score(quant)
    indicators = payload.get("indicators") or {}
    bits = []
    if indicators.get("rsi14") is not None:
        bits.append(f"RSI {indicators['rsi14']}")
    if indicators.get("trend"):
        bits.append(str(indicators["trend"]))
    if indicators.get("ma20") is not None:
        bits.append(f"20일선 {indicators['ma20']}")
    summary = (f"서버 정량 점수 {quant}점 기준 {action} 의견입니다"
               + (f" — {', '.join(bits)}." if bits else "."))
    reasons = [str(s) for s in (payload.get("signals") or [])][:4]
    prob = payload.get("probabilities") or {}
    ev = _num(prob.get("expected_value_10d_pct"))
    prob_up = _num(prob.get("prob_up_5_first_10d"))
    prob_down = _num(prob.get("prob_down_5_first_10d"))
    if ev is not None and prob_up is not None and prob_down is not None:
        reasons.insert(0, f"최근 6개월 같은 자리 진입 시 10거래일 기대값 {ev:+.2f}% "
                          f"(상승 먼저 {prob_up:.0f}% / 하락 먼저 {prob_down:.0f}%)")
    if len(reasons) < 2:
        reasons.append(f"추세: {indicators.get('trend') or '판단불가'}")
    risks = []
    rsi = indicators.get("rsi14")
    if rsi is not None and rsi >= 70:
        risks.append(f"RSI {rsi}로 과열 구간 — 단기 조정 가능성")
    if indicators.get("drawdown_from_high_pct") is not None and indicators["drawdown_from_high_pct"] <= -25:
        risks.append(f"6개월 고점 대비 {indicators['drawdown_from_high_pct']}% 하락 — 추세 훼손 가능성")
    risks.append("AI 해설 미제공(모델 호출 실패) — 서버가 계산한 수치·점수만 반영")
    return {"action": action, "score": quant, "summary": summary,
            "reasons": reasons[:4], "risks": risks[:2]}


def _quant_of(payload: dict) -> int:
    """정량 점수(0~100) — **0점은 0점**이다. `or 50`으로 0을 50으로 바꾸지 않는다(S1)."""
    value = _num(payload.get("quant_score"))
    return 50 if value is None else int(round(value))


def _cached_judgment(key: tuple) -> tuple[dict, str | None] | None:
    if ASK_CACHE_TTL <= 0:
        return None
    now = time.time()
    with _ASK_LOCK:
        entry = _ASK_CACHE.get(key)
        if not entry:
            return None
        stamp, judgment, model = entry
        if now - stamp > ASK_CACHE_TTL:
            _ASK_CACHE.pop(key, None)
            return None
        return dict(judgment), model


def _store_judgment(key: tuple, judgment: dict, model: str | None) -> None:
    if ASK_CACHE_TTL <= 0:
        return
    with _ASK_LOCK:
        if len(_ASK_CACHE) > 256:
            oldest = sorted(_ASK_CACHE.items(), key=lambda item: item[1][0])[:64]
            for old_key, _ in oldest:
                _ASK_CACHE.pop(old_key, None)
        _ASK_CACHE[key] = (time.time(), dict(judgment), model)


def _price_bucket(price) -> int | None:
    """AI 판단 캐시 키에 붙이는 현재가 구간 — 같은 가격대에서만 옛 문장을 재사용한다(M3)."""
    value = _num(price)
    if not value or value <= 0:
        return None
    digits = 2 if value < 10 else 1 if value < 100 else 0
    return int(round(value, digits) * (10 ** digits))


def judge(payload: dict, ai_call) -> tuple[dict, str, bool]:
    """AI 판단(캐시 우선). 반환: (judgment, analysis_source, cached)."""
    question = re.sub(r"\s+", " ", str(payload.get("query") or "")).strip().lower()[:200]
    key = (payload["ticker"], question, _price_bucket(payload.get("price")))
    cached = _cached_judgment(key)
    if cached:
        return cached[0], "gemini", True

    text = None
    if ai_call is not None:
        try:
            text = ai_call(build_prompt(payload))
        except Exception as exc:
            logger.warning("주식 질문 AI 판단 실패: %s: %s", type(exc).__name__, str(exc)[:160])
            text = None
    judgment = clean_judgment(parse_json_object(text), payload) if text else None
    if judgment:
        _store_judgment(key, judgment, None)
        return judgment, "gemini", False
    return fallback_judgment(payload), "fallback", False


# --- 전체 흐름 ---------------------------------------------------------------

def answer(query: str, ai_call=None, ticker: str | None = None) -> dict:
    """질문 하나 → 분석 카드 dict. 종목을 못 찾으면 `{"found": False, ...}`.

    `ticker`를 직접 주면 해석 단계를 건너뛴다(웹·앱의 후보 선택 칩이 쓰는 경로).
    이때는 **그 종목만** 본다: 이전 질문 문장은 프롬프트·캐시 키에서 뺀다(다른 종목 비교
    문장이 섞여 AI가 엉뚱한 회사를 근거로 쓰는 것을 막는다).
    """
    raw = str(query or "").strip()
    explicit = str(ticker or "").strip()
    if not raw and not explicit:
        return {"found": False, "query": raw, "reason": "query_required", "candidates": []}
    if len(raw) > MAX_QUERY_LEN:
        raw = raw[:MAX_QUERY_LEN]
    if not raw:  # 티커만 온 경우(후보 칩) — 질문 자리에 티커를 넣는다
        raw = _ticker_of(explicit)

    if explicit:
        candidates = [_candidate(explicit, source="explicit")]
    else:
        try:
            candidates = resolve(raw, ai_call=ai_call)
        except Exception as exc:  # 해석 단계 장애가 500이 되지 않게
            logger.warning("티커 해석 실패(%s): %s: %s", raw[:40], type(exc).__name__, str(exc)[:160])
            candidates = []

    tried: list[dict] = []
    chosen = None
    row = None
    for candidate in candidates:
        tried.append(candidate)
        loaded = load_metrics(candidate["ticker"])
        if loaded:
            chosen = candidate
            row = loaded
            break

    if chosen is None or row is None:
        return {"found": False, "query": raw, "reason": "ticker_not_found",
                "candidates": candidates}

    parsed = scoring.parse_criteria(raw)
    strategy = parsed.get("strategy") or "balanced"
    intents = parsed.get("intents") or []
    focus_query = raw
    if explicit:
        # 칩으로 고른 종목 — 이전 질문 대신 선택한 종목명을 질문으로 고정한다.
        # (전략·의도는 위에서 원래 문장으로 이미 계산했다 — 점수에는 반영되고 프롬프트에는 안 섞인다)
        focus_query = _display_name(chosen, row)
    payload = build_payload(focus_query, chosen, row, strategy, intents,
                            explicit_ticker=bool(explicit))
    judgment, analysis_source, cached = judge(payload, ai_call)
    payload.update(judgment)
    payload.update({
        "found": True,
        "analysis_source": analysis_source,
        "analysis_cached": cached,
        "candidates": candidates,
        "as_of": _now_kst(),
    })
    return payload


def clear_cache() -> None:
    with _ASK_LOCK:
        _ASK_CACHE.clear()
