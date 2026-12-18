"""🔨 경매 게임 — 하루 3품목(국장·미장 완전 랜덤)을 프로그램이 임의 가격으로 올리고,
공개 경쟁 입찰로 낙찰한다. 경매 계좌는 원화·달러 지갑을 따로 두고 유저가 환전한다.

규칙(사용자 확정 · v2.21)
1. **모의투자와 완전 별개**: 경매 전용 계좌(`auction_accounts`, 원화 시드 100만 원 + 달러 $0)만
   쓴다. 기존 모의투자 계좌의 현금·보유주식·랭킹과 절대 섞이지 않는다. 로그인(PIN 세션)은 그대로.
2. **하루 3품목 동시 오픈 · 국장/미장 완전 랜덤**: 코스피 200과 S&P 500을 합친 전체 풀에서
   서로 다른 3종목을 뽑는다(국장만·미장만·혼합 모두 가능, 전날 출품 종목 제외).
   - 국장: 통화 KRW, 실제 주가 기준 15만 원 안팎 묶음. 시작가는 실제 가치(주가×수량)의
     **50~80%**에서 1,000원 단위로 뽑아 언제나 실제 가치보다 싸다. 원화 지갑(`cash_krw`)으로
     입찰(호가 1,000원). 시세를 못 받은 날만 4만~25만 원에서 임의로 뽑는다.
   - 미장: 통화 USD, 실제 주가 기준 $110 안팎 묶음(1~5주). 시작가는 실제 가치의 **50~80%**에서
     $1 단위로 뽑는다. 1주가 $300을 넘는 초고가주는 시드로 겨루기 어려워 출품 풀에서 건너뛴다.
     달러 지갑(`cash_usd`)으로 입찰(호가 $1). 시세를 못 받은 날만 $30~$200에서 임의로 뽑는다.
   경매 중에는 실제 시세를 보여 주지 않는다(낙찰 뒤 보유 주식에서 실제 현재가를 본다).
3. **공개 경쟁 입찰**: 첫 입찰은 시작가 이상, 이후는 현재 최고가 + 호가 단위 이상. 입찰가는 즉시
   **예치(해당 통화 지갑에서 차감)** 되고, 더 높은 입찰이 들어오면 직전 최고가 입찰자에게 **즉시
   반환**된다. 마감 시 최고가 입찰자 낙찰(입찰자 0명이면 유찰).
4. **낙찰 후 실제가 평가·매도**: 보유의 평가손익은 실제 현재가 기준이고, 미장 보유는 현재 환율로
   원화 환산해 랭킹에 넣는다. 매도하면 국장은 원화, 미장은 달러 지갑으로 들어간다
   (국장 수수료 0.015% + 거래세 0.18%, 미장 수수료 0.1%).
5. **원화 ↔ 달러 환전**: 실시간 USD/KRW(모의투자와 같은 소스)에 스프레드 0.05%(모의투자 미국
   계좌 정책과 동일)를 적용해 언제든 즉시 환전한다. 이력은 `auction_exchanges`에 남긴다.
6. **경매 시간**: 기본 매일 09:00~18:00 KST. 백그라운드 루프가 오픈·마감을 처리하고, 서버가
   재시작되면 DB 상태를 보고 놓친 마감·오픈을 복구한다. 관리자는 시간 설정·즉시 오픈·즉시 마감.
   v2.37 — 루프는 30초마다 돌지만 **DB는 꼭 필요할 때만** 읽는다(오늘의 오픈·마감 시각, 열린
   라운드의 마감 시각, '오늘 몫을 이미 열었는지'를 프로세스 메모리에 두고, 마감이 지난 라운드가
   있거나 오픈 창에 처음 들어왔을 때만 조회). 무료 DB가 30초마다 깨어 100 CU-hrs를 다 쓰던 문제의 수정.
7. **낙찰 알림**: 낙찰 확정 시 `fcm.notify_auction_win`으로 낙찰자 기기에 푸시.
"""

from __future__ import annotations

import logging
import math
import os
import random
import threading
import time
from datetime import datetime, timedelta
from datetime import time as dtime

import auction_store
import fcm
import naver_finance
import paper_store
import paper_trading
import sp500_scanner

logger = logging.getLogger("auction")

KST = auction_store.KST

SEED_KRW = auction_store.DEFAULT_SEED_KRW
MIN_BID_STEP_KRW = auction_store.MIN_BID_STEP_KRW
MIN_BID_STEP_USD = auction_store.MIN_BID_STEP_USD
DAILY_SLOTS = auction_store.DAILY_SLOTS
# 시작가 fallback 범위 — 실제 시세를 못 받았을 때만 이 범위에서 임의로 정한다(국장 1,000원
# 단위, 미장 $1 단위). 시세를 받으면 시작가는 실제 가치(주가×수량)의 50~80%가 된다.
START_PRICE_MIN_KRW = 40_000
START_PRICE_MAX_KRW = 250_000
START_PRICE_MIN_USD = 30
START_PRICE_MAX_USD = 200
# 수량(묶음) 목표 — 실제 주가 기준 국장 15만 원·미장 $110 안팎이 되도록 맞춘다.
BUNDLE_TARGET_KRW = 150_000.0
BUNDLE_TARGET_USD = 110.0
BUNDLE_MAX_SHARES = 200
BUNDLE_MAX_SHARES_US = 5
# 미장 출품에서 1주가 이 값보다 비싼 종목은 건너뛴다($300 ≈ 40만 원 — 시드로 겨룰 수 있는 한도).
US_MAX_SHARE_PRICE = 300.0
# 관리자가 마감 시각이 지난 뒤 '지금 열기'를 눌렀을 때 줄 기본 진행 시간(시간).
ADMIN_OPEN_HOURS = 3
# 보유 주식 평가액·랭킹을 다시 계산하는 최소 간격(초) — 화면 폴링이 시세를 두들기지 않게.
PRICE_CACHE_TTL = 8.0
PRICE_MISS_TTL = 30.0
# 경매 오픈·마감을 확인하는 주기(초).
TICK_SEC = float(os.environ.get("AUCTION_TICK_SEC", "30"))


def auto_enabled() -> bool:
    """백그라운드 스케줄러 사용 여부 — 환경변수를 호출 때마다 읽는다(테스트가 쉽게 끈다)."""
    return os.environ.get("AUCTION_AUTO", "1") not in ("0", "false", "False", "no", "off")

# 매도 비용 — 국장은 모의투자 한국 계좌와 같은 정책(위탁수수료 0.015% + 증권거래세 0.18%).
SELL_COMMISSION_RATE = paper_trading.SELL_FEE_RATE["KR"] - paper_trading.SELL_TAX_RATE["KR"]
SELL_TAX_RATE = paper_trading.SELL_TAX_RATE["KR"]
# 미장은 달러 지갑으로 바로 입금되므로 환전 스프레드를 떼지 않는다(환전할 때 0.05%).
US_SELL_COMMISSION_RATE = 0.001
# 원화↔달러 환전 스프레드 — 모의투자 미국 계좌의 fx_spread_pct(0.05%)와 같은 값.
FX_SPREAD_RATE = 0.0005
MIN_EXCHANGE_KRW = 1_000.0
MIN_EXCHANGE_USD = 1.0


class AuctionError(Exception):
    """경매 규칙 위반 — `code`를 HTTP 상태와 함께 화면에 그대로 보여 준다."""

    STATUS = {
        "round_not_found": 404,
        "round_closed": 409,
        "round_already_open": 409,
        "round_limit": 409,
        "bid_too_low": 400,
        "bid_invalid": 400,
        "insufficient_cash": 400,
        "insufficient_balance": 400,
        "exchange_invalid": 400,
        "position_not_found": 404,
        "shares_invalid": 400,
        "price_unavailable": 503,
        "time_invalid": 400,
        "time_range_invalid": 400,
        "admin_only": 403,
        "user_not_found": 404,
        "storage_unavailable": 503,
    }

    def __init__(self, code: str, message: str | None = None, extra: dict | None = None):
        self.code = code
        self.message = message or {
            "round_not_found": "그 경매를 찾지 못했어요. 새로고침해 주세요.",
            "round_closed": "이미 마감된 경매예요. 다음 경매를 기다려 주세요.",
            "round_already_open": "이미 진행 중인 경매가 3개예요. 먼저 마감한 뒤 새로 열어 주세요.",
            "round_limit": "오늘 경매 3개를 이미 다 열었어요. 내일 새 출품작이 올라옵니다.",
            "bid_too_low": "현재 최고가보다 높은 금액으로만 입찰할 수 있어요.",
            "bid_invalid": "입찰 금액을 호가 단위(정수)로 입력해 주세요.",
            "insufficient_cash": "경매 계좌의 가용 현금보다 큰 금액이에요.",
            "insufficient_balance": "경매 계좌의 잔액이 부족해요.",
            "exchange_invalid": "환전 금액과 방향을 확인해 주세요.",
            "position_not_found": "경매로 낙찰받은 보유 주식이 없어요.",
            "shares_invalid": "보유 수량 안에서 매도 수량을 정해 주세요.",
            "price_unavailable": "지금은 실제 현재가를 받지 못했어요. 잠시 뒤 다시 시도해 주세요.",
            "time_invalid": "시간은 24시간 형식(HH:MM)으로 입력해 주세요.",
            "time_range_invalid": "마감 시각은 오픈 시각보다 늦어야 해요.",
            "user_not_found": "그 유저를 찾지 못했어요.",
            "storage_unavailable": "경매 저장소에 연결하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
        }.get(code, "경매를 처리하지 못했어요.")
        self.extra = dict(extra or {})
        super().__init__(self.message)

    @property
    def status(self) -> int:
        return self.STATUS.get(self.code, 400)


# --- 시간 ---------------------------------------------------------------------

def kst_now(now: datetime | None = None) -> datetime:
    """KST 기준 현재 시각(테스트는 인자로 고정 시각을 넣는다)."""
    if now is None:
        return datetime.now(KST)
    if now.tzinfo is None:
        return now.replace(tzinfo=KST)
    return now.astimezone(KST)


def parse_dt(value) -> datetime | None:
    """저장된 ISO 문자열 → KST aware datetime(비었거나 깨졌으면 None)."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST)


def parse_hhmm(value) -> dtime:
    """`"9:00"`·`"09:00"` → `time(9, 0)`. 형식이 틀리면 `AuctionError("time_invalid")`."""
    text = str(value or "").strip()
    parts = text.split(":")
    if len(parts) != 2:
        raise AuctionError("time_invalid")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        raise AuctionError("time_invalid") from None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise AuctionError("time_invalid")
    return dtime(hour, minute)


def hhmm(value: dtime) -> str:
    return f"{value.hour:02d}:{value.minute:02d}"


def _window(now: datetime, settings: dict) -> tuple[datetime, datetime]:
    """그날의 오픈·마감 시각(KST). 마감이 오픈보다 이르면 다음 날로 넘긴다."""
    open_at = datetime.combine(now.date(), parse_hhmm(settings.get("open_time")), tzinfo=KST)
    close_at = datetime.combine(now.date(), parse_hhmm(settings.get("close_time")), tzinfo=KST)
    if close_at <= open_at:
        close_at += timedelta(days=1)
    return open_at, close_at


# --- 종목·가격 ----------------------------------------------------------------

def _kr_universe() -> list[dict]:
    """코스피 200 구성종목 `[{symbol, name, market:"KR"}]` — 네이버 라이브 → 내장 폴백."""
    try:
        rows = naver_finance.get_kospi200_table().get("rows") or []
    except Exception as exc:  # 네트워크 장애 → 내장 목록
        logger.warning("경매 종목 목록 조회 실패 → 내장 코스피 200: %s: %s",
                       type(exc).__name__, str(exc)[:160])
        rows = []
    out: list[dict] = []
    for row in rows:
        symbol = str((row or {}).get("symbol") or "").strip().upper()
        if not symbol or not naver_finance.is_korean_ticker(symbol):
            continue
        name = str((row or {}).get("name") or "").strip() or symbol.split(".")[0]
        out.append({"symbol": symbol, "name": name, "market": auction_store.MARKET_KR})
    if not out:
        out = [{"symbol": f"{code}.KS", "name": name, "market": auction_store.MARKET_KR}
               for code, name in naver_finance.KOSPI200_FALLBACK]
    return out


def _us_universe() -> list[dict]:
    """S&P 500 구성종목 `[{symbol, name, market:"US"}]` — 위키 표 → 내장 폴백."""
    try:
        rows = sp500_scanner.get_sp500_table().get("rows") or []
    except Exception as exc:
        logger.warning("경매 미장 종목 목록 조회 실패 → 내장 S&P 500: %s: %s",
                       type(exc).__name__, str(exc)[:160])
        rows = []
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        symbol = str((row or {}).get("symbol") or "").strip().upper()
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        name = str((row or {}).get("name") or "").strip() or symbol
        out.append({"symbol": symbol, "name": name, "market": auction_store.MARKET_US})
    if not out:
        out = [{"symbol": sym, "name": sym, "market": auction_store.MARKET_US}
               for sym in sp500_scanner.FALLBACK_TICKERS]
    return out


def _universe() -> list[dict]:
    """국장(코스피 200) + 미장(S&P 500)을 합친 출품 풀."""
    return _kr_universe() + _us_universe()


def pick_stocks(count: int = 1, rng: random.Random | None = None,
                exclude=None) -> list[dict]:
    """합친 풀에서 서로 다른 종목 `count`개 — 제외 목록(오늘·전날 출품)은 빼고 뽑는다."""
    chooser = rng or random.Random()
    blocked = {str(symbol).upper() for symbol in (exclude or ())}
    pool = [row for row in _universe() if row["symbol"] not in blocked]
    if not pool:
        pool = list(_universe())
    chooser.shuffle(pool)
    return pool[:max(0, int(count))]


def pick_stock(rng: random.Random | None = None, exclude: str | None = None) -> dict:
    """출품 1개(옛 호출 호환) — 어제 종목은 되도록 피한다."""
    return pick_stocks(1, rng, exclude=[exclude] if exclude else None)[0]


def bundle_shares(price_krw: float | None,
                  rng: random.Random | None = None) -> int:
    """국장 묶음 수량 — 실제 주가 기준 15만 원 안팎(최소 1주, 최대 200주)."""
    price = float(price_krw or 0.0)
    if price <= 0 or not math.isfinite(price):
        return 1
    shares = int(round(BUNDLE_TARGET_KRW / price))
    return max(1, min(BUNDLE_MAX_SHARES, shares))


def bundle_shares_usd(price_usd: float | None) -> int:
    """미장 묶음 수량 — 실제 주가 기준 $110 안팎(최소 1주, 최대 5주)."""
    price = float(price_usd or 0.0)
    if price <= 0 or not math.isfinite(price):
        return 1
    shares = int(round(BUNDLE_TARGET_USD / price))
    return max(1, min(BUNDLE_MAX_SHARES_US, shares))


def random_start_price(rng: random.Random | None = None) -> float:
    """국장 시작가 — 실제 주가와 무관한 4만~25만 원, 1,000원 단위."""
    chooser = rng or random.Random()
    return float(chooser.randrange(START_PRICE_MIN_KRW, START_PRICE_MAX_KRW + 1, 1_000))


def random_start_price_usd(rng: random.Random | None = None) -> float:
    """미장 시작가 — 실제 주가와 무관한 $30~$200, $1 단위."""
    chooser = rng or random.Random()
    return float(chooser.randrange(START_PRICE_MIN_USD, START_PRICE_MAX_USD + 1, 1))


def start_price_for_value(total_value: float, step: int, floor: float,
                          rng: random.Random | None = None) -> float | None:
    """실제 가치(주가×수량)의 50~80%에서 시작가를 뽑는다 — 언제나 실제 가치보다 낮다.

    `step` 단위로 맞춘다(국장 1,000원·미장 $1). 가치가 너무 작아 50~80% 구간에 값이 하나도
    없으면 `None`을 돌려주고, 호출부가 시세 없음과 같은 fallback을 쓴다.
    """
    if total_value <= 0 or not math.isfinite(total_value):
        return None
    low = max(floor, int(total_value * 0.50) // step * step)
    high = max(low, int(total_value * 0.80) // step * step)
    if high >= total_value:            # 시작가가 실제 가치를 넘지 않도록 한 칸 내린다
        high = int(total_value - step) // step * step
    if high < low:
        return None
    chooser = rng or random.Random()
    return float(chooser.randrange(int(low), int(high) + step, step))


def real_price(ticker: str) -> tuple[float | None, str]:
    """실제 현재가(국장 원·미장 달러) — 실시간 우선, 실패하면 최근 일봉 종가. `(가격, 출처)`."""
    try:
        prices, sources = paper_trading.default_prices([ticker])
    except Exception as exc:
        logger.warning("%s: 경매 시세 조회 실패: %s: %s", ticker, type(exc).__name__,
                       str(exc)[:160])
        return None, "unavailable"
    price = prices.get(str(ticker).upper())
    return (float(price) if price else None), str(sources.get(str(ticker).upper()) or "")


_PRICE_CACHE: dict[str, dict] = {}
_PRICE_LOCK = threading.Lock()


def prices_for(tickers, db_path: str | None = None) -> dict[str, dict]:
    """여러 종목의 실제 현재가를 짧게 캐시해 돌려준다 — `{ticker: {price, source}}`."""
    now = time.time()
    wanted = sorted({str(t).upper() for t in (tickers or []) if str(t).strip()})
    out: dict[str, dict] = {}
    missing: list[str] = []
    with _PRICE_LOCK:
        for ticker in wanted:
            entry = _PRICE_CACHE.get(ticker)
            ttl = PRICE_CACHE_TTL if (entry or {}).get("price") else PRICE_MISS_TTL
            if entry and now - float(entry.get("ts") or 0) < ttl:
                out[ticker] = {"price": entry.get("price"), "source": entry.get("source") or ""}
            else:
                missing.append(ticker)
    if missing:
        try:
            prices, sources = paper_trading.default_prices(missing)
        except Exception as exc:
            logger.warning("경매 시세 일괄 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
            prices, sources = {}, {}
        with _PRICE_LOCK:
            for ticker in missing:
                price = prices.get(ticker)
                entry = {"ts": now, "price": float(price) if price else None,
                         "source": str(sources.get(ticker) or ("unavailable" if not price else ""))}
                _PRICE_CACHE[ticker] = entry
                out[ticker] = {"price": entry["price"], "source": entry["source"]}
    return out


def clear_caches() -> None:
    """평가·랭킹 캐시와 스케줄러 메모리 사본을 버린다(테스트·매매·마감 직후)."""
    with _PRICE_LOCK:
        _PRICE_CACHE.clear()
    with _LEADER_LOCK:
        _LEADER_CACHE.clear()
    with _SCHED_LOCK:
        _SCHED_CACHE.clear()


# --- 라운드 열기/마감 ---------------------------------------------------------

def _row_market(row: dict) -> str:
    """출품 행의 시장 — 없으면 티커 모양으로 판단한다(`.KS`/`.KQ` → 국장)."""
    market = str((row or {}).get("market") or "").strip().upper()
    if market in (auction_store.MARKET_KR, auction_store.MARKET_US):
        return market
    symbol = str((row or {}).get("symbol") or "")
    return auction_store.MARKET_KR if naver_finance.is_korean_ticker(symbol) \
        else auction_store.MARKET_US


def _pick_lot(rng: random.Random | None, exclude: set[str],
              market: str | None = None) -> tuple[dict, float | None, str]:
    """출품 1개 — 미장 초고가주(1주 > $300)는 건너뛰고 다시 뽑는다."""
    chooser = rng or random.Random()
    blocked = set(exclude)
    wanted = str(market or "").strip().upper() or None
    pool = [row for row in _universe() if wanted is None or _row_market(row) == wanted]
    if not pool:
        pool = _universe()
    for _ in range(14):
        candidates = [row for row in pool if row["symbol"] not in blocked]
        if not candidates:
            break
        row = chooser.choice(candidates)
        quote = prices_for([row["symbol"]]).get(row["symbol"]) or {}
        price = quote.get("price")
        source = quote.get("source") or ""
        if _row_market(row) == auction_store.MARKET_US and price and price > US_MAX_SHARE_PRICE:
            blocked.add(row["symbol"])
            continue
        return row, (float(price) if price else None), source
    # 남은 후보가 모두 초고가주였다 → 국장에서 제외 목록 밖 종목을 고른다(원화 시드로 겨룰 수 있다).
    ks = [row for row in _kr_universe() if row["symbol"] not in blocked]
    if ks:
        row = chooser.choice(ks)
        quote = prices_for([row["symbol"]]).get(row["symbol"]) or {}
        return row, (float(quote["price"]) if quote.get("price") else None), str(quote.get("source") or "")
    # 그래도 없으면(출품 풀이 아주 작은 테스트 등) 제외를 풀고 하나 — 중복보다는 낫다.
    logger.warning("경매 출품 후보가 부족해 제외 목록을 풀고 뽑습니다(제외 %d개)", len(blocked))
    row = chooser.choice(_universe())
    quote = prices_for([row["symbol"]]).get(row["symbol"]) or {}
    return row, (float(quote["price"]) if quote.get("price") else None), str(quote.get("source") or "")


def _lot_numbers(row: dict, price: float | None, rng: random.Random | None) -> dict:
    """시장별 수량·시작가·통화 — 시작가는 실제 가치(주가×수량)의 50~80%.

    시세를 못 받았을 때(`price`가 없거나 0 이하)만 예전처럼 범위에서 임의로 뽑는다.
    """
    market = _row_market(row)
    known = price is not None and float(price) > 0
    if market == auction_store.MARKET_US:
        shares = bundle_shares_usd(price)
        start = start_price_for_value(float(price) * shares, 1, 1, rng) if known else None
        return {"market": market, "currency": auction_store.CURRENCY_USD,
                "shares": shares,
                "start_price": start if start is not None else random_start_price_usd(rng)}
    shares = bundle_shares(price, rng)
    start = start_price_for_value(float(price) * shares, 1_000, 1_000, rng) if known else None
    return {"market": auction_store.MARKET_KR, "currency": auction_store.CURRENCY_KRW,
            "shares": shares,
            "start_price": start if start is not None else random_start_price(rng)}


def open_round(user_id: int | None = None, db_path: str | None = None,
               now: datetime | None = None, rng: random.Random | None = None,
               created_by: str = "schedule", market: str | None = None,
               slot_index: int | None = None, exclude=None,
               force: bool = False) -> dict:
    """새 경매 1개를 연다 — 종목·수량·시작가를 프로그램이 정한다(관리자 세션은 호출부가 확인).

    `force=True`(관리자 '지금 열기')면 오늘 이미 3개를 열었어도 다시 연다.
    """
    current = kst_now(now)
    settings = auction_store.settings(db_path)
    _open_at, close_at = _window(current, settings)
    ends_at = close_at
    if ends_at <= current:
        # 마감 시각이 이미 지난 뒤 관리자가 '지금 열기'를 누른 경우 — 기본 진행 시간을 준다.
        ends_at = current + timedelta(hours=ADMIN_OPEN_HOURS)
    today = current.date().isoformat()
    existing = auction_store.rounds_on(today, db_path)
    open_rows = [row for row in existing if row["status"] == auction_store.ROUND_OPEN]
    if not force and len(existing) >= DAILY_SLOTS:
        raise AuctionError("round_limit")
    if len(open_rows) >= DAILY_SLOTS:
        raise AuctionError("round_already_open")
    used_slots = {row["slot_index"] for row in open_rows if row.get("slot_index")}
    slot = int(slot_index) if slot_index else next(
        (index for index in range(1, DAILY_SLOTS + 1) if index not in used_slots), None)
    blocked = {row["ticker"] for row in existing}
    blocked |= {row["ticker"] for row in auction_store.previous_rounds(today, db_path)}
    blocked |= {str(symbol).upper() for symbol in (exclude or ())}
    stock, price, _source = _pick_lot(rng, blocked, market=market)
    numbers = _lot_numbers(stock, price, rng)
    with auction_store._connection(db_path, write=True) as (conn, backend):
        round_row = auction_store.insert_round(
            conn, backend,
            trade_date=today,
            ticker=stock["symbol"],
            name=stock["name"],
            shares=numbers["shares"],
            start_price_krw=numbers["start_price"],
            opened_at=current.isoformat(timespec="seconds"),
            ends_at=ends_at.isoformat(timespec="seconds"),
            created_by=created_by,
            market=numbers["market"],
            currency=numbers["currency"],
            slot_index=slot,
        )
    logger.info("🔨 경매 오픈: #%d [%s/%s] %s(%s) %d주 · 시작가 %s · 마감 %s (%s)",
                round_row.get("id"), numbers["market"], numbers["currency"],
                round_row.get("name"), round_row.get("ticker"), numbers["shares"],
                money_label(numbers["currency"], numbers["start_price"]),
                ends_at.isoformat(timespec="minutes"), created_by)
    _remember_round(round_row, db_path)   # 스케줄러 메모리 사본에도 바로 넣는다
    return round_row


def open_daily(now: datetime | None = None, db_path: str | None = None,
               rng: random.Random | None = None, created_by: str = "schedule") -> list[dict]:
    """그날 예정된 3개 중 아직 열지 않은 출품작을 연다(서버 재시작 뒤 놓친 오픈 복구)."""
    current = kst_now(now)
    today = current.date().isoformat()
    existing = auction_store.rounds_on(today, db_path)
    need = max(0, DAILY_SLOTS - len(existing))
    opened: list[dict] = []
    for _ in range(need):
        opened.append(open_round(db_path=db_path, now=current, rng=rng, created_by=created_by))
    return opened


def close_round(round_id: int | None = None, reason: str = "auto",
                db_path: str | None = None, now: datetime | None = None) -> dict:
    """경매를 마감하고 최고가 입찰자를 낙찰 처리한다(입찰자 0명이면 유찰).

    예치금은 입찰 때 이미 차감돼 있으므로, 낙찰자는 그 금액이 그대로 매입 대금이 된다.
    낙찰이 확정되면 낙찰자 기기로 FCM 푸시를 보낸다(푸시 실패는 마감 결과를 깨지 않는다).
    """
    current = kst_now(now)
    target_id = int(round_id) if round_id is not None else None
    if target_id is None:
        open_rows = auction_store.open_rounds(db_path)
        if not open_rows:
            return {"closed": False, "round": None, "winner": None, "push": None}
        target_id = int(open_rows[-1]["id"])

    winner: dict | None = None
    with auction_store._connection(db_path, write=True) as (conn, backend):
        round_row = auction_store.lock_round(conn, backend, target_id)
        if not round_row:
            raise AuctionError("round_not_found")
        if round_row["status"] != auction_store.ROUND_OPEN:
            _forget_round(target_id, db_path)
            return {"closed": False, "round": round_row, "winner": None, "push": None}
        market = round_row.get("market") or auction_store.MARKET_KR
        currency = round_row.get("currency") or auction_store.CURRENCY_KRW
        bid = auction_store.leading_bid(conn, backend, target_id)
        if bid:
            won_amount = float(bid["amount_krw"])
            shares = int(round_row["shares"])
            auction_store.add_position(conn, backend, bid["user_id"], round_row["ticker"],
                                       round_row.get("name") or "", shares, won_amount,
                                       market=market, currency=currency)
            auction_store.insert_trade(
                conn, backend, user_id=bid["user_id"], round_id=target_id,
                ticker=round_row["ticker"], name=round_row.get("name") or "", side="buy",
                shares=shares, price_krw=won_amount / max(1, shares), amount_krw=won_amount,
                note="경매 낙찰", currency=currency)
            auction_store.set_bid_status(conn, backend, bid["id"], auction_store.BID_WON)
            auction_store.update_round(conn, backend, target_id, {
                "status": auction_store.ROUND_CLOSED,
                "result": auction_store.RESULT_SOLD,
                "winner_user_id": int(bid["user_id"]),
                "winning_bid_krw": won_amount,
                "closed_at": current.isoformat(timespec="seconds"),
                "close_reason": reason,
            })
            winner = {"user_id": int(bid["user_id"]), "nickname": bid.get("nickname") or "",
                      "amount_krw": won_amount, "shares": shares,
                      "ticker": round_row["ticker"], "name": round_row.get("name") or "",
                      "market": market, "currency": currency}
        else:
            auction_store.update_round(conn, backend, target_id, {
                "status": auction_store.ROUND_CLOSED,
                "result": auction_store.RESULT_UNSOLD,
                "closed_at": current.isoformat(timespec="seconds"),
                "close_reason": reason,
            })
        row = auction_store._row(conn.execute(auction_store._sql(
            f"SELECT * FROM {auction_store.TABLE_ROUNDS} WHERE id = ?", backend), (target_id,)))
        updated = auction_store._normalize_round(row or {})

    push = None
    if winner:
        try:
            push = fcm.notify_auction_win(
                {"name": winner["name"], "ticker": winner["ticker"],
                 "shares": winner["shares"], "winning_bid_krw": winner["amount_krw"],
                 "round_id": target_id, "currency": winner["currency"],
                 "market": winner["market"]},
                db_path=db_path, user_id=winner["user_id"])
        except Exception as exc:  # 알림은 부가 기능
            logger.warning("낙찰 푸시 실패(round %s): %s: %s", target_id,
                           type(exc).__name__, str(exc)[:160])
            push = {"error": "push_failed"}
    logger.info("🔨 경매 마감 #%s · %s (%s)", target_id,
                f"낙찰 {winner['nickname']} {money_label(winner['currency'], winner['amount_krw'])}"
                if winner else "유찰", reason)
    _forget_round(target_id, db_path)   # 스케줄러 메모리 사본에서도 뺀다
    return {"closed": True, "round": updated, "winner": winner, "push": push}


# --- 입찰 ---------------------------------------------------------------------

def bid_step(round_row: dict) -> float:
    """그 라운드의 최소 호가 단위 — 국장 1,000원, 미장 $1."""
    currency = (round_row or {}).get("currency") or auction_store.CURRENCY_KRW
    return MIN_BID_STEP_USD if currency == auction_store.CURRENCY_USD else MIN_BID_STEP_KRW


def money_label(currency: str | None, value) -> str:
    """통화 표시 — `₩12,000원` / `$120`."""
    amount = float(value or 0.0)
    if str(currency or "").strip().upper() == auction_store.CURRENCY_USD:
        return f"${amount:,.2f}".rstrip("0").rstrip(".") if amount % 1 else f"${amount:,.0f}"
    return f"₩{int(round(amount)):,}원"


def bid_price_floor(round_row: dict) -> float:
    """이번 라운드에서 입찰 가능한 최소 금액 — 시작가 또는 현재 최고가 + 호가 단위."""
    top = round_row.get("top_price_krw")
    if top:
        return float(top) + bid_step(round_row)
    return float(round_row.get("start_price_krw") or 0.0)


def place_bid(user: dict, round_id: int, amount_krw, db_path: str | None = None,
              now: datetime | None = None) -> dict:
    """공개 경쟁 입찰 1건 — 예치·반환·기록을 한 트랜잭션으로 처리한다.

    - 첫 입찰은 시작가 이상, 이후는 현재 최고가 + 호가 단위 이상.
    - 가용 현금 = 그 통화 지갑의 잔액 + (내가 지금 최고가 입찰자라면 예치해 둔 금액).
    - 새 최고가가 들어오면 직전 최고가 입찰자의 예치금을 즉시 돌려준다.
    """
    uid = int(user["id"])
    nickname = str(user.get("nickname") or "")
    current = kst_now(now)
    try:
        amount = float(amount_krw)
    except (TypeError, ValueError):
        raise AuctionError("bid_invalid") from None
    if not math.isfinite(amount) or amount <= 0 or abs(amount - round(amount)) > 1e-9:
        raise AuctionError("bid_invalid")
    amount = float(round(amount))

    with auction_store._connection(db_path, write=True) as (conn, backend):
        round_row = auction_store.lock_round(conn, backend, int(round_id))
        if not round_row:
            raise AuctionError("round_not_found")
        if round_row["status"] != auction_store.ROUND_OPEN:
            raise AuctionError("round_closed")
        ends_at = parse_dt(round_row.get("ends_at"))
        if ends_at and current >= ends_at:
            raise AuctionError("round_closed")

        currency = round_row.get("currency") or auction_store.CURRENCY_KRW
        cash_column = auction_store.cash_column(currency)
        account = auction_store.ensure_account(conn, backend, uid, SEED_KRW)
        top_user = round_row.get("top_user_id")
        top_price = float(round_row.get("top_price_krw") or 0.0)
        floor = bid_price_floor(round_row)
        if amount < floor:
            raise AuctionError(
                "bid_too_low",
                f"최소 {money_label(currency, floor)} 이상으로 입찰해 주세요.",
                {"min_amount": round(floor, 2), "currency": currency,
                 "min_amount_krw": round(floor, 2) if currency == auction_store.CURRENCY_KRW else None})
        own_deposit = top_price if top_user == uid else 0.0
        available = float(account[cash_column]) + own_deposit
        if amount > available + 0.5:
            raise AuctionError(
                "insufficient_cash",
                f"가용 {'달러' if currency == auction_store.CURRENCY_USD else '현금'}은 "
                f"{money_label(currency, available)}이에요."
                + (" 달러가 모자라면 💱 환전으로 원화를 바꿔 보세요."
                   if currency == auction_store.CURRENCY_USD else ""),
                {"available": round(available, 2), "currency": currency,
                 "available_krw": round(available, 2)
                 if currency == auction_store.CURRENCY_KRW else None})

        # 1) 직전 최고가 입찰자(다른 사람)의 예치금 즉시 반환 — 같은 통화 지갑으로.
        if top_user and top_user != uid and top_price > 0:
            previous_account = auction_store.ensure_account(conn, backend, int(top_user))
            auction_store.set_wallet(conn, backend, int(top_user), currency,
                                     float(previous_account[cash_column]) + top_price)
        # 2) 내 예치금 정산 — 내 기존 예치금은 이미 지갑에서 빠져 있으므로 함께 계산한다.
        auction_store.set_wallet(conn, backend, uid, currency, available - amount)

        bid_row = auction_store.insert_bid(conn, backend, int(round_id), uid, nickname, amount)
        auction_store.mark_bids_outbid(conn, backend, int(round_id), int(bid_row["id"]))
        auction_store.update_round(conn, backend, int(round_id), {
            "top_price_krw": amount,
            "top_user_id": uid,
            "top_nickname": nickname,
        })
        row = auction_store._row(conn.execute(auction_store._sql(
            f"SELECT * FROM {auction_store.TABLE_ROUNDS} WHERE id = ?", backend),
            (int(round_id),)))
        updated = auction_store._normalize_round(row or {})
        fresh = auction_store._read_account(conn, backend, uid) or {}
        cash_after = float(fresh.get(cash_column) or 0.0)

    logger.info("🔨 입찰: #%s %s → #%s %s", uid, nickname, round_id,
                money_label(currency, amount))
    return {"round": updated, "bid": bid_row, "currency": currency,
            "cash_krw": round(float((fresh or {}).get("cash_krw") or 0.0), 2),
            "cash_usd": round(float((fresh or {}).get("cash_usd") or 0.0), 2),
            "wallet": round(cash_after, 2),
            "min_next_bid": round(bid_price_floor(updated), 2),
            "min_next_bid_krw": round(bid_price_floor(updated), 2)
            if currency == auction_store.CURRENCY_KRW else None}


# --- 매도 ---------------------------------------------------------------------

def sell(user_id: int, ticker: str, shares: int | None = None,
         db_path: str | None = None) -> dict:
    """낙찰받은 보유 주식을 **실제 현재가**로 시장가 매도해 현금화한다.

    국장은 원화 지갑(수수료 0.015% + 거래세 0.18%), 미장은 달러 지갑(수수료 0.1%)으로 입금한다.
    """
    uid = int(user_id)
    symbol = str(ticker or "").strip().upper()
    positions = {row["ticker"]: row for row in auction_store.list_positions(uid, db_path)}
    position = positions.get(symbol)
    if not position:
        raise AuctionError("position_not_found")
    held = int(position["shares"])
    quantity = held if shares in (None, "", 0) else int(shares)
    if quantity <= 0 or quantity > held:
        raise AuctionError("shares_invalid",
                           f"보유 {held}주 안에서 매도 수량을 정해 주세요.")
    price, source = real_price(symbol)
    if not price or price <= 0:
        raise AuctionError("price_unavailable")

    currency = position.get("currency") or auction_store.CURRENCY_KRW
    is_usd = currency == auction_store.CURRENCY_USD
    gross = float(price) * quantity
    if is_usd:
        commission = round(gross * US_SELL_COMMISSION_RATE, 2)
        tax = 0.0
    else:
        commission = round(gross * SELL_COMMISSION_RATE, 2)
        tax = round(gross * SELL_TAX_RATE, 2)
    proceeds = round(gross - commission - tax, 2)
    fx_rate = 1.0
    if is_usd:
        try:
            fx_rate = float(paper_trading.get_usd_krw().get("rate") or paper_trading.DEFAULT_USD_KRW)
        except Exception:
            fx_rate = paper_trading.DEFAULT_USD_KRW

    with auction_store._connection(db_path, write=True) as (conn, backend):
        fresh = auction_store.get_position(conn, backend, uid, symbol)
        if not fresh:
            raise AuctionError("position_not_found")
        if quantity > int(fresh["shares"]):
            raise AuctionError("shares_invalid",
                               f"보유 {int(fresh['shares'])}주 안에서 매도 수량을 정해 주세요.")
        currency = fresh.get("currency") or currency
        is_usd = currency == auction_store.CURRENCY_USD
        cost_sold = round(float(fresh["cost_krw"]) * quantity / int(fresh["shares"]), 2)
        realized = round(proceeds - cost_sold, 2)
        left = auction_store.reduce_position(conn, backend, uid, symbol, quantity)
        account = auction_store.ensure_account(conn, backend, uid, SEED_KRW)
        cash_column = auction_store.cash_column(currency)
        auction_store.set_wallet(conn, backend, uid, currency,
                                 float(account[cash_column]) + proceeds)
        trade = auction_store.insert_trade(
            conn, backend, user_id=uid, round_id=None, ticker=symbol,
            name=fresh.get("name") or "", side="sell", shares=quantity, price_krw=price,
            amount_krw=gross, fee_krw=commission, tax_krw=tax,
            realized_pnl_krw=realized, note=f"경매 보유 매도 · {source or '현재가'}",
            currency=currency, fx_rate=fx_rate if is_usd else None)
        cash_row = auction_store._read_account(conn, backend, uid) or account
    logger.info("🔨 경매 매도: #%s %s %d주 @%s (실현 %s)", uid, symbol, quantity,
                money_label(currency, price), money_label(currency, realized))
    return {"trade": trade, "position": left, "currency": currency,
            "cash_krw": round(float(cash_row["cash_krw"]), 2),
            "cash_usd": round(float((cash_row or {}).get("cash_usd") or 0.0), 2),
            "price": float(price), "price_krw": float(price),
            "price_source": source, "proceeds": proceeds, "proceeds_krw": proceeds,
            "proceeds_usd": proceeds if is_usd else None,
            "fee": commission, "fee_krw": commission, "tax": tax, "tax_krw": tax,
            "realized_pnl": realized, "realized_pnl_krw": realized,
            "fx_rate": fx_rate if is_usd else 1.0}


# --- 환전 ---------------------------------------------------------------------

def usd_krw(force: bool = False) -> dict:
    """USD/KRW 환율(모의투자와 같은 소스·캐시) — 실패해도 고정값으로 돌려준다."""
    try:
        fx = paper_trading.get_usd_krw(force=force) or {}
        rate = float(fx.get("rate") or paper_trading.DEFAULT_USD_KRW)
    except Exception as exc:
        logger.warning("경매 환율 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        fx, rate = {}, paper_trading.DEFAULT_USD_KRW
    return {"rate": rate, "source": str((fx or {}).get("source") or "fixed_fallback"),
            "spread_pct": round(FX_SPREAD_RATE * 100, 3)}


def exchange(user_id: int, direction: str, amount, db_path: str | None = None,
             now: datetime | None = None) -> dict:
    """경매 계좌의 원화 ↔ 달러 즉시 환전 — 스프레드 0.05%를 뺀 금액이 반대 지갑으로 들어간다."""
    uid = int(user_id)
    token = str(direction or "").strip().upper().replace("-", "_")
    if token in ("KRW2USD", "KRWTOUSD"):
        token = auction_store.EXCHANGE_KRW_TO_USD
    if token in ("USD2KRW", "USDTOKRW"):
        token = auction_store.EXCHANGE_USD_TO_KRW
    if token not in (auction_store.EXCHANGE_KRW_TO_USD, auction_store.EXCHANGE_USD_TO_KRW):
        raise AuctionError("exchange_invalid", "환전 방향은 KRW_TO_USD 또는 USD_TO_KRW예요.")
    try:
        value = float(amount)
    except (TypeError, ValueError):
        raise AuctionError("exchange_invalid") from None
    if not math.isfinite(value) or value <= 0:
        raise AuctionError("exchange_invalid", "환전 금액을 0보다 크게 입력해 주세요.")
    to_usd = token == auction_store.EXCHANGE_KRW_TO_USD
    if to_usd:
        # 원화는 1,000원 단위로 넣는다(잔돈이 지갑에 쌓이지 않게).
        value = float(round(value / 1_000.0) * 1_000)
        if value < MIN_EXCHANGE_KRW:
            raise AuctionError("exchange_invalid",
                               f"환전은 {money_label(auction_store.CURRENCY_KRW, MIN_EXCHANGE_KRW)}"
                               " 이상부터 할 수 있어요.")
    else:
        value = float(round(value, 2))
        if value < MIN_EXCHANGE_USD:
            raise AuctionError("exchange_invalid", "환전은 $1 이상부터 할 수 있어요.")

    fx = usd_krw()
    rate = float(fx["rate"])
    fee = round(value * FX_SPREAD_RATE, 2)
    net = round(value - fee, 2)
    if to_usd:
        received = math.floor(net / rate * 100) / 100 if rate > 0 else 0.0
    else:
        received = float(math.floor(net * rate))
    if received <= 0:
        raise AuctionError("exchange_invalid", "환전 금액이 너무 작아요.")

    with auction_store._connection(db_path, write=True) as (conn, backend):
        account = auction_store.ensure_account(conn, backend, uid, SEED_KRW)
        if to_usd:
            if value > float(account["cash_krw"]) + 1e-6:
                raise AuctionError(
                    "insufficient_balance",
                    f"원화 지갑에 {money_label(auction_store.CURRENCY_KRW, account['cash_krw'])}"
                    " 있어요.")
            new_krw = float(account["cash_krw"]) - value
            new_usd = float(account["cash_usd"]) + received
            cash_column = "cash_usd"
        else:
            if value > float(account["cash_usd"]) + 1e-6:
                raise AuctionError(
                    "insufficient_balance",
                    f"달러 지갑에 {money_label(auction_store.CURRENCY_USD, account['cash_usd'])}"
                    " 있어요.")
            new_usd = float(account["cash_usd"]) - value
            new_krw = float(account["cash_krw"]) + received
            cash_column = "cash_krw"
        auction_store.set_cash(conn, backend, uid, new_krw)
        auction_store.set_cash_usd(conn, backend, uid, new_usd)
        history = auction_store.insert_exchange(
            conn, backend, user_id=uid, direction=token,
            amount_from=value, amount_to=received, rate=rate, fee=fee,
            from_currency=auction_store.CURRENCY_KRW if to_usd else auction_store.CURRENCY_USD,
            to_currency=auction_store.CURRENCY_USD if to_usd else auction_store.CURRENCY_KRW)
        fresh = auction_store._read_account(conn, backend, uid) or {}
    logger.info("💱 경매 환전: #%s %s %s → %s (환율 %.2f)", uid, token,
                money_label(auction_store.CURRENCY_KRW if to_usd else auction_store.CURRENCY_USD,
                            value),
                money_label(auction_store.CURRENCY_USD if to_usd else auction_store.CURRENCY_KRW,
                            received), rate)
    return {"direction": token, "rate": rate, "spread_pct": fx["spread_pct"],
            "source": fx["source"], "fee": fee,
            "amount_from": value, "amount_to": received,
            "from_currency": history["from_currency"],
            "to_currency": history["to_currency"],
            "effective_rate": round((value / received) if to_usd and received else
                                    (received / value if value else rate), 4),
            "cash_krw": round(float(fresh.get("cash_krw") or 0.0), 2),
            "cash_usd": round(float(fresh.get("cash_usd") or 0.0), 2),
            "exchange": history}


# --- 상태(화면) ---------------------------------------------------------------

# DB(저장소)별 랭킹 캐시 — 테스트·로컬·운영 저장소가 서로 섞이지 않게 키를 나눈다.
_LEADER_CACHE: dict = {}
_LEADER_LOCK = threading.Lock()


def _valuation(tickers) -> dict[str, dict]:
    return prices_for(tickers)


def _to_krw(amount: float, currency: str | None, rate: float) -> float:
    """그 통화 금액 → 원화(미장만 환율을 곱한다)."""
    if str(currency or "").strip().upper() == auction_store.CURRENCY_USD:
        return float(amount) * float(rate)
    return float(amount)


def _rank_rows(accounts: list[dict], all_positions: list[dict],
               quotes: dict[str, dict], rate: float = paper_trading.DEFAULT_USD_KRW) -> list[dict]:
    """계좌·보유·시세·환율 → 순위 목록(총자산 내림차순). DB·네트워크를 부르지 않는다."""
    positions: dict[int, list[dict]] = {}
    for row in all_positions:
        positions.setdefault(row["user_id"], []).append(row)
    rows: list[dict] = []
    for account in accounts:
        uid = account["user_id"]
        stock_value = 0.0
        for position in positions.get(uid, []):
            quote = quotes.get(position["ticker"]) or {}
            price = quote.get("price") or float(position["avg_price_krw"])
            currency = position.get("currency") or auction_store.CURRENCY_KRW
            stock_value += _to_krw(float(price) * int(position["shares"]), currency, rate)
        cash_krw = float(account["cash_krw"])
        cash_usd = float(account.get("cash_usd") or 0.0)
        total = cash_krw + cash_usd * rate + stock_value
        seed = float(account["initial_cash_krw"]) or SEED_KRW
        rows.append({
            "user_id": uid,
            "nickname": account["nickname"],
            "is_admin": bool(account.get("is_admin")),
            "cash_krw": round(cash_krw, 2),
            "cash_usd": round(cash_usd, 2),
            "cash_usd_krw": round(cash_usd * rate, 2),
            "stock_value_krw": round(stock_value, 2),
            "total_value_krw": round(total, 2),
            "return_pct": round((total / seed - 1) * 100, 2) if seed else 0.0,
            "held_count": len(positions.get(uid, [])),
        })
    rows.sort(key=lambda row: (-row["total_value_krw"], row["user_id"]))
    for index, row in enumerate(rows, start=1):
        row["rank"] = index
    return rows


def leaderboard(db_path: str | None = None, force: bool = False,
                snapshot: dict | None = None, rate: float | None = None) -> list[dict]:
    """경매 랭킹 — 총자산(현금 + 보유 실제 평가액, 미장은 현재 환율로 환산) 내림차순.

    `snapshot`([auction_store.snapshot])을 주면 DB를 다시 읽지 않고 그 값으로 계산한다(상태 한 번에).
    8초 캐시는 화면 폴링이 시세를 두들기지 않게 한다.
    """
    now = time.time()
    key = paper_store.database_label(db_path)
    with _LEADER_LOCK:
        cached = dict(_LEADER_CACHE.get(key) or {})
    if not force and cached.get("rows") and now - float(cached.get("ts") or 0) < PRICE_CACHE_TTL:
        return [dict(row) for row in cached["rows"]]
    if rate is None:
        rate = usd_krw()["rate"]
    if snapshot is not None:
        accounts = snapshot["accounts"]
        all_positions = snapshot["all_positions"]
    else:
        accounts = auction_store.all_accounts(db_path)
        all_positions = auction_store.all_positions(db_path)
    tickers = {row["ticker"] for row in all_positions}
    quotes = _valuation(tickers)
    rows = _rank_rows(accounts, all_positions, quotes, rate)
    with _LEADER_LOCK:
        _LEADER_CACHE[key] = {"ts": now, "rows": rows}
    return [dict(row) for row in rows]


def _position_payload(position: dict, quote: dict | None, rate: float) -> dict:
    currency = position.get("currency") or auction_store.CURRENCY_KRW
    market = position.get("market") or auction_store.MARKET_KR
    price = (quote or {}).get("price")
    source = (quote or {}).get("source") or ""
    fallback = not price
    if fallback:
        price = float(position["avg_price_krw"])
    shares = int(position["shares"])
    cost = float(position["cost_krw"])
    market_value = float(price) * shares
    pnl = market_value - cost
    market_value_krw = _to_krw(market_value, currency, rate)
    pnl_krw = _to_krw(pnl, currency, rate)
    return {
        "ticker": position["ticker"],
        "name": position.get("name") or "",
        "market": market,
        "currency": currency,
        "flag": auction_store.MARKET_FLAGS.get(market, ""),
        "shares": shares,
        "avg_price": round(float(position["avg_price_krw"]), 2),
        "cost": round(cost, 2),
        "price": round(float(price), 2),
        "price_source": "avg_fallback" if fallback else source,
        "market_value": round(market_value, 2),
        "pnl": round(pnl, 2),
        "pnl_pct": round((market_value / cost - 1) * 100, 2) if cost else 0.0,
        "fx_rate": round(rate, 2) if currency == auction_store.CURRENCY_USD else 1.0,
        "market_value_krw": round(market_value_krw, 2),
        "pnl_krw": round(pnl_krw, 2),
        # 옛(v2.20) 화면 호환 — 원화 환산 값.
        "avg_price_krw": round(_to_krw(float(position["avg_price_krw"]), currency, rate), 2),
        "cost_krw": round(_to_krw(cost, currency, rate), 2),
        "price_krw": round(_to_krw(float(price), currency, rate), 2),
        "opened_at": position.get("opened_at"),
        "is_mine": True,
    }


def _round_payload(round_row: dict | None, bids: list[dict], user_id: int,
                   now: datetime, stats: dict | None = None) -> dict | None:
    if not round_row:
        return None
    ends_at = parse_dt(round_row.get("ends_at"))
    opened_at = parse_dt(round_row.get("opened_at"))
    closed_at = parse_dt(round_row.get("closed_at"))
    seconds_left = 0
    if round_row["status"] == auction_store.ROUND_OPEN and ends_at:
        seconds_left = max(0, int((ends_at - now).total_seconds()))
    mine = [row for row in bids if row["user_id"] == user_id]
    my_bid = mine[0] if mine else None
    start_price = float(round_row.get("start_price_krw") or 0.0)
    top_price = round_row.get("top_price_krw")
    currency = round_row.get("currency") or auction_store.CURRENCY_KRW
    market = round_row.get("market") or auction_store.MARKET_KR
    step = bid_step(round_row)
    is_krw = currency == auction_store.CURRENCY_KRW
    payload = {
        "id": round_row["id"],
        "trade_date": round_row.get("trade_date"),
        "ticker": round_row.get("ticker"),
        "name": round_row.get("name") or "",
        "market": market,
        "currency": currency,
        "flag": auction_store.MARKET_FLAGS.get(market, ""),
        "slot_index": round_row.get("slot_index"),
        "shares": int(round_row.get("shares") or 0),
        "start_price": round(start_price, 2),
        "top_price": round(float(top_price), 2) if top_price else None,
        "top_nickname": round_row.get("top_nickname") or "",
        "top_is_me": bool(round_row.get("top_user_id") == user_id),
        "status": round_row["status"],
        "result": round_row.get("result") or "",
        "opened_at": round_row.get("opened_at"),
        "ends_at": round_row.get("ends_at"),
        "closed_at": round_row.get("closed_at"),
        "seconds_left": seconds_left,
        "elapsed_pct": (
            round(min(100.0, max(0.0, (now - opened_at).total_seconds()
                                 / max(1.0, (ends_at - opened_at).total_seconds()) * 100)), 1)
            if opened_at and ends_at and round_row["status"] == auction_store.ROUND_OPEN else
            (100.0 if round_row["status"] != auction_store.ROUND_OPEN else 0.0)),
        "winner_nickname": next((row["nickname"] for row in bids
                                 if row["status"] == auction_store.BID_WON), "")
        if round_row["status"] == auction_store.ROUND_CLOSED else "",
        "winning_bid": (round(float(round_row["winning_bid_krw"]), 2)
                        if round_row.get("winning_bid_krw") else None),
        "winner_is_me": bool(round_row.get("winner_user_id") == user_id),
        "close_reason": round_row.get("close_reason") or "",
        "closed_age_sec": int((now - closed_at).total_seconds()) if closed_at else None,
        "min_next_bid": round(bid_price_floor(round_row), 2)
        if round_row["status"] == auction_store.ROUND_OPEN else None,
        "bid_step": step,
        "bid_count": int((stats or {}).get("bid_count") or len(bids)),
        "bidders": int((stats or {}).get("bidders") or 0),
        "my_bid": round(float(my_bid["amount_krw"]), 2) if my_bid else None,
        "my_bid_status": (my_bid or {}).get("status") or "",
        "bids": [{
            "nickname": row.get("nickname") or "",
            "amount": round(float(row["amount_krw"]), 2),
            "amount_krw": round(float(row["amount_krw"]), 2),
            "currency": currency,
            "status": row.get("status") or "",
            "created_at": row.get("created_at"),
            "is_me": row["user_id"] == user_id,
        } for row in bids],
    }
    # 옛(v2.20) 필드 — 국장일 때만 채운다(미장 금액을 원화로 오해하지 않게).
    payload.update({
        "start_price_krw": round(start_price, 2) if is_krw else None,
        "top_price_krw": round(float(top_price), 2) if (top_price and is_krw) else None,
        "min_next_bid_krw": payload["min_next_bid"] if is_krw else None,
        "winning_bid_krw": payload["winning_bid"] if is_krw else None,
        "my_bid_krw": payload["my_bid"] if is_krw else None,
        "money": money_label(currency, top_price or start_price),
    })
    return payload


def _schedule_payload(now: datetime, settings: dict) -> dict:
    open_at, close_at = _window(now, settings)
    next_open = open_at
    if now >= open_at:
        if now < close_at:
            next_open = open_at
        else:
            next_open = open_at + timedelta(days=1)
    return {
        "open_time": settings.get("open_time"),
        "close_time": settings.get("close_time"),
        "open_at": open_at.isoformat(timespec="seconds"),
        "close_at": close_at.isoformat(timespec="seconds"),
        "next_open_at": next_open.isoformat(timespec="seconds"),
        "is_open_window": bool(open_at <= now < close_at),
        "market": "ALL",
        "markets": ["KR", "US"],
        "daily_slots": DAILY_SLOTS,
        "seed_krw": SEED_KRW,
        "seed_usd": auction_store.DEFAULT_SEED_USD,
        "min_bid_step_krw": MIN_BID_STEP_KRW,
        "min_bid_step_usd": MIN_BID_STEP_USD,
        "sell_fee_pct": round((SELL_COMMISSION_RATE + SELL_TAX_RATE) * 100, 3),
        "us_sell_fee_pct": round(US_SELL_COMMISSION_RATE * 100, 3),
        "fx_spread_pct": round(FX_SPREAD_RATE * 100, 3),
    }


def _primary_round(rounds: list[dict]) -> dict | None:
    """옛 화면(v2.20)이 쓰는 대표 라운드 — 진행 중인 국장 → 진행 중 → 첫 번째."""
    opened = [row for row in rounds if row["status"] == auction_store.ROUND_OPEN]
    for row in opened:
        if row.get("currency") == auction_store.CURRENCY_KRW:
            return row
    if opened:
        return opened[0]
    return rounds[0] if rounds else None


def state(user: dict, db_path: str | None = None, now: datetime | None = None,
          include_admin: bool | None = None) -> dict:
    """경매 화면 전체 — 내 계좌(원화·달러)·보유(실제가 평가)·거래·환전, 오늘의 라운드 3개,
    랭킹, 시간표."""
    current = kst_now(now)
    uid = int(user["id"])
    is_admin = bool(user.get("is_admin")) if include_admin is None else bool(include_admin)
    # 연결 한 번으로 화면에 필요한 모든 읽기를 끝낸다(원격 PostgreSQL 연결 비용이 크다).
    snapshot = auction_store.snapshot(uid, db_path)
    account = snapshot["account"]
    if account is None:   # 첫 방문 — 그때만 계좌를 만든다(시드 100만 원 · $0).
        account = auction_store.get_account(uid, db_path)
    positions = snapshot["positions"]
    trades = snapshot["trades"]
    settings = snapshot["settings"]
    fx = usd_krw()
    rate = float(fx["rate"])

    held_tickers = {row["ticker"] for row in positions}
    ranked_tickers = held_tickers | {row["ticker"] for row in snapshot["all_positions"]}
    quotes = prices_for(ranked_tickers, db_path)
    position_rows = [_position_payload(row, quotes.get(row["ticker"]), rate)
                     for row in positions]
    stock_value = sum(row["market_value_krw"] for row in position_rows)
    cash = float(account["cash_krw"])
    cash_usd = float(account.get("cash_usd") or 0.0)
    seed = float(account["initial_cash_krw"]) or SEED_KRW
    total = cash + cash_usd * rate + stock_value
    ranking = leaderboard(db_path, snapshot=snapshot, rate=rate)
    for row in ranking:
        row["is_me"] = row["user_id"] == uid

    round_rows = snapshot["rounds"]
    rounds = [_round_payload(row, row.get("bids") or [], uid, current, row.get("bid_stats"))
              for row in round_rows]
    primary = _primary_round(round_rows)

    return {
        "ok": True,
        "user": {"id": uid, "nickname": user.get("nickname") or "", "is_admin": is_admin},
        "account": {
            "initial_cash_krw": round(seed, 2),
            "cash_krw": round(cash, 2),
            "cash_usd": round(cash_usd, 2),
            "cash_usd_krw": round(cash_usd * rate, 2),
            "stock_value_krw": round(stock_value, 2),
            "total_value_krw": round(total, 2),
            "pnl_krw": round(total - seed, 2),
            "return_pct": round((total / seed - 1) * 100, 2) if seed else 0.0,
        },
        "fx": {"rate": round(rate, 2), "source": fx["source"],
               "spread_pct": fx["spread_pct"],
               "usd_krw_rate": round(rate, 2)},
        "positions": position_rows,
        "trades": [{
            "id": row["id"], "ticker": row["ticker"], "name": row.get("name") or "",
            "side": row.get("side"), "shares": row["shares"], "price": row["price_krw"],
            "amount": row["amount_krw"], "fee": row["fee_krw"], "tax": row["tax_krw"],
            "realized_pnl": row.get("realized_pnl_krw"),
            "currency": row.get("currency") or auction_store.CURRENCY_KRW,
            "fx_rate": row.get("fx_rate"),
            "note": row.get("note") or "", "created_at": row.get("created_at"),
            # 옛 화면 호환
            "price_krw": row["price_krw"], "amount_krw": row["amount_krw"],
            "fee_krw": row["fee_krw"], "tax_krw": row["tax_krw"],
            "realized_pnl_krw": row.get("realized_pnl_krw"),
        } for row in trades],
        "exchanges": [{
            "id": row["id"], "direction": row["direction"],
            "amount_from": row["amount_from"], "amount_to": row["amount_to"],
            "rate": row["rate"], "fee": row["fee"],
            "from_currency": row["from_currency"], "to_currency": row["to_currency"],
            "created_at": row.get("created_at"),
        } for row in snapshot.get("exchanges") or []],
        "rounds": rounds,
        "round": _round_payload(primary, snapshot_round_bids(round_rows, primary),
                                uid, current, snapshot_round_stats(round_rows, primary))
        if primary else None,
        "trade_date": snapshot.get("trade_date") or "",
        "schedule": _schedule_payload(current, settings),
        "leaderboard": {
            "rows": ranking,
            "as_of": current.isoformat(timespec="seconds"),
            "universe": "KOSPI200+SP500",
        },
        "admin": ({"open_time": settings.get("open_time"),
                   "close_time": settings.get("close_time"),
                   "open_rounds": sum(1 for row in round_rows
                                      if row["status"] == auction_store.ROUND_OPEN),
                   "daily_slots": DAILY_SLOTS} if is_admin else None),
        "server_now": current.isoformat(timespec="seconds"),
    }


def snapshot_round_bids(round_rows: list[dict], target: dict | None) -> list[dict]:
    if not target:
        return []
    for row in round_rows:
        if row["id"] == target["id"]:
            return row.get("bids") or []
    return []


def snapshot_round_stats(round_rows: list[dict], target: dict | None) -> dict:
    if not target:
        return {}
    for row in round_rows:
        if row["id"] == target["id"]:
            return row.get("bid_stats") or {}
    return {}


# --- 관리자 -------------------------------------------------------------------

def save_schedule(open_time=None, close_time=None, db_path: str | None = None,
                  now: datetime | None = None) -> dict:
    """관리자 — 오픈·마감 시각 저장. 진행 중인 라운드의 마감 시각도 새 값으로 맞춘다."""
    current = kst_now(now)
    before = auction_store.settings(db_path)
    new_open = hhmm(parse_hhmm(open_time)) if open_time is not None else before["open_time"]
    new_close = hhmm(parse_hhmm(close_time)) if close_time is not None else before["close_time"]
    if parse_hhmm(new_close) <= parse_hhmm(new_open):
        raise AuctionError("time_range_invalid")
    saved = auction_store.save_settings(new_open, new_close, db_path)
    _, close_at = _window(current, saved)
    updated_rounds = 0
    for round_row in auction_store.open_rounds(db_path):
        with auction_store._connection(db_path, write=True) as (conn, backend):
            auction_store.update_round(conn, backend, round_row["id"],
                                       {"ends_at": close_at.isoformat(timespec="seconds")})
        updated_rounds += 1
    logger.info("🔨 경매 시간 설정: %s ~ %s (진행 중 라운드 %d개 마감 시각 갱신)",
                saved["open_time"], saved["close_time"], updated_rounds)
    invalidate_schedule_cache(db_path)   # 오는 시각·라운드 마감 시각이 바뀌었다 — 다음 tick이 다시 읽는다
    return {**saved, "rounds_updated": updated_rounds}


def admin_open(db_path: str | None = None, now: datetime | None = None,
               rng: random.Random | None = None, market: str | None = None) -> dict:
    """관리자 — 지금 경매를 3개까지 채운다(부족분만 새로 연다).

    이미 3개가 진행 중이면 409(`round_already_open`). 진행 중인 경매는 함부로 지우지 않는다
    (먼저 '즉시 마감'으로 정산해야 한다).
    """
    current = kst_now(now)
    open_rows = auction_store.open_rounds(db_path)
    if len(open_rows) >= DAILY_SLOTS:
        raise AuctionError("round_already_open")
    opened: list[dict] = []
    for _ in range(DAILY_SLOTS - len(open_rows)):
        opened.append(open_round(None, db_path, now=current, rng=rng, created_by="admin",
                                 market=market, force=True))
    return {"rounds": opened, "round": opened[0] if opened else None}


def admin_close(db_path: str | None = None, now: datetime | None = None,
                round_id: int | None = None, all_rounds: bool = False) -> dict:
    """관리자 — 경매를 즉시 마감하고 낙찰(또는 유찰) 처리한다.

    `round_id`를 주면 그 라운드만, `all_rounds=True`면 진행 중인 경매 전부를 마감한다.
    """
    if round_id is not None:
        return close_round(int(round_id), reason="admin", db_path=db_path, now=now)
    open_rows = auction_store.open_rounds(db_path)
    if not open_rows:
        return {"closed": False, "round": None, "winner": None, "push": None,
                "results": []}
    targets = open_rows if all_rounds else [open_rows[-1]]
    results = [close_round(row["id"], reason="admin", db_path=db_path, now=now)
               for row in targets]
    last = results[-1] if results else {"round": None, "winner": None, "push": None}
    return {"closed": any(item.get("closed") for item in results),
            "round": last.get("round"), "winner": last.get("winner"),
            "push": last.get("push"), "results": results}


def reset_game(db_path: str | None = None) -> dict:
    """관리자 — **경매 게임만** 처음 상태로 되돌린다(계좌 시드 복원, 라운드·입찰·보유·체결·환전 삭제).

    `auction_settings`(오픈·마감 시각)와 모의투자 계좌·유저 계정은 건드리지 않는다.
    """
    result = auction_store.reset_game(db_path)
    clear_caches()
    return result


# --- 스케줄러 메모리 사본(DB 폴링 최소화) --------------------------------------
#
# 무료 PostgreSQL(Neon 100 CU-hrs)이 30초마다 깨어 18일 만에 소진된 뒤(v2.37) 만든 사본이다.
# 여기 담는 것은 세 가지뿐이다 — 오늘의 오픈·마감 시각(`settings`), 아직 열려 있는 라운드의
# id·마감 시각(`open_rounds`), 그리고 '오늘 몫(3개)을 이미 열었는지'(`opened_date`).
# 이 사본이 있으면 tick()은 아무 일도 없는 30초에 DB를 한 번도 열지 않는다.
# 사본이 틀어질 수 있는 순간(관리자 설정·오픈·마감·초기화)에는 그 자리에서 갱신하거나 버린다.

_SCHED_LOCK = threading.RLock()
_SCHED_CACHE: dict[str, dict] = {}


def _sched_key(db_path: str | None = None) -> str:
    """메모리 사본의 키 — 저장소마다 따로 센다(테스트·로컬 DB가 섞이지 않게)."""
    try:
        return paper_store.database_label(db_path)
    except Exception:  # 저장소 이름을 못 만들어도 키는 필요하다
        return str(db_path or "")


def _sched_state(db_path: str | None = None) -> dict:
    """그 저장소의 메모리 사본(없으면 빈 사본). `ready=False`면 다음 tick이 DB를 한 번 읽는다."""
    key = _sched_key(db_path)
    with _SCHED_LOCK:
        state = _SCHED_CACHE.get(key)
        if state is None:
            state = {"ready": False, "settings": None, "open_rounds": [],
                     "opened_date": None, "loaded_at": None}
            _SCHED_CACHE[key] = state
        return state


def invalidate_schedule_cache(db_path: str | None = None) -> None:
    """메모리 사본을 버린다 — 다음 tick이 DB를 한 번 읽어 상태를 다시 맞춘다."""
    state = _sched_state(db_path)
    with _SCHED_LOCK:
        state.update(ready=False, settings=None, open_rounds=[], opened_date=None, loaded_at=None)


def schedule_cache_status(db_path: str | None = None) -> dict:
    """메모리 사본 상태(진단용) — DB는 읽지 않는다. `GET /`의 `auction_scheduler`에 실린다."""
    state = _sched_state(db_path)
    with _SCHED_LOCK:
        return {"ready": bool(state.get("ready")),
                "open_rounds": [int(row.get("id") or 0) for row in state.get("open_rounds") or []],
                "opened_date": state.get("opened_date"),
                "loaded_at": state.get("loaded_at")}


def _load_schedule_state(current: datetime, db_path: str | None = None) -> dict:
    """DB를 **한 번** 읽어 메모리 사본을 채운다 — 기동 직후 첫 tick·사본을 버린 직후에만.

    여기서 `opened_date`는 비워 둔다(오늘 몫을 이미 열었는지는 DB로 세어 봐야 안다). 비어 있으면
    tick이 오픈 창에서 `open_daily`를 한 번 부르고, 그 함수가 부족분만 열어 준다.
    """
    settings = auction_store.settings(db_path)
    rows = [{"id": int(row["id"]), "ends_at": row.get("ends_at"), "ticker": row.get("ticker")}
            for row in auction_store.open_rounds(db_path)]
    state = _sched_state(db_path)
    with _SCHED_LOCK:
        state.update(ready=True, settings=dict(settings or {}), open_rounds=rows,
                     loaded_at=current.isoformat(timespec="seconds"))
    return state


def _remember_round(round_row: dict | None, db_path: str | None = None) -> None:
    """방금 연 라운드를 메모리 사본에 넣는다(사본이 없으면 다음 tick이 DB에서 읽는다)."""
    if not round_row or round_row.get("id") is None:
        return
    state = _sched_state(db_path)
    with _SCHED_LOCK:
        if not state.get("ready"):
            return
        target = int(round_row.get("id"))
        rows = [row for row in state.get("open_rounds") or [] if int(row.get("id") or 0) != target]
        if str(round_row.get("status") or auction_store.ROUND_OPEN) == auction_store.ROUND_OPEN:
            rows.append({"id": target, "ends_at": round_row.get("ends_at"),
                         "ticker": round_row.get("ticker")})
        state["open_rounds"] = rows


def _forget_round(round_id, db_path: str | None = None) -> None:
    """마감된 라운드를 메모리 사본에서 뺀다(이미 없으면 그대로)."""
    try:
        target = int(round_id or 0)
    except (TypeError, ValueError):
        return
    state = _sched_state(db_path)
    with _SCHED_LOCK:
        if not state.get("ready"):
            return
        state["open_rounds"] = [row for row in state.get("open_rounds") or []
                                if int(row.get("id") or 0) != target]


# --- 스케줄러 -----------------------------------------------------------------

def tick(now: datetime | None = None, db_path: str | None = None) -> dict:
    """한 번 점검 — 마감 시각이 지난 라운드를 정산하고, 오늘 경매 3개가 없으면 연다.

    서버 재시작 뒤에도 이 함수가 DB 상태를 보고 놓친 마감·오픈을 복구한다.

    v2.37 — 30초마다 DB를 깨우지 않는다. 오늘의 오픈·마감 시각과 열린 라운드의 마감 시각은
    프로세스 메모리(`_SCHED_CACHE`)에 두고, **마감 시각이 지난 라운드가 있거나** 아직 오늘
    경매를 열지 않았는데 **오픈 창(`open_at <= now < close_at`)에 들어왔을 때만** DB를 읽는다.
    아무 일도 없는 주기는 `auction_store`를 한 번도 부르지 않는다(`cache_hit=True`).
    """
    current = kst_now(now)
    out: dict = {"now": current.isoformat(timespec="seconds"), "closed": [], "opened": [],
                 "error": None, "cache_hit": False}
    try:
        state = _sched_state(db_path)
        with _SCHED_LOCK:
            ready = bool(state.get("ready")) and bool(state.get("settings"))
        if ready:
            out["cache_hit"] = True          # 메모리 사본으로 판단한다 — DB 조회 없음
        else:
            state = _load_schedule_state(current, db_path)   # 기동 직후·무효화 직후 1회
        with _SCHED_LOCK:
            open_rows = list(state.get("open_rounds") or [])
            settings = dict(state.get("settings") or {})
            opened_date = state.get("opened_date")
        for round_row in open_rows:
            ends_at = parse_dt(round_row.get("ends_at"))
            if not (ends_at and current >= ends_at):
                continue
            try:
                out["closed"].append(close_round(round_row["id"], reason="auto",
                                                 db_path=db_path, now=current))
            except AuctionError as exc:
                if str(getattr(exc, "code", "")) != "round_not_found":
                    raise
                _forget_round(round_row["id"], db_path)   # DB에 없는 라운드 — 사본에서도 지운다
        if opened_date != current.date().isoformat():
            open_at, close_at = _window(current, settings)
            if open_at <= current < close_at:
                out["opened"] = open_daily(current, db_path, created_by="schedule")
                with _SCHED_LOCK:
                    state["opened_date"] = current.date().isoformat()
    except Exception as exc:  # 스케줄러는 절대 죽지 않는다 — 다음 tick이 다시 시도한다
        logger.warning("경매 스케줄러 점검 실패: %s: %s", type(exc).__name__, str(exc)[:200])
        out["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        invalidate_schedule_cache(db_path)   # 상태를 못 믿게 됐다 — 다음 tick이 DB에서 다시 읽는다
    return out


_STATE: dict = {"thread": None, "stop": None, "last": None, "last_result": None}
_STATE_LOCK = threading.Lock()


def _loop(stop_event: threading.Event, interval: float) -> None:
    while not stop_event.wait(max(5.0, interval)):
        result = tick()
        with _STATE_LOCK:
            _STATE["last"] = time.time()
            _STATE["last_result"] = result


def start_scheduler(interval: float | None = None) -> bool:
    """경매 오픈·마감 백그라운드 루프를 켠다(이미 돌고 있으면 그대로). `AUCTION_AUTO=0`이면 끔."""
    if not auto_enabled():
        logger.info("경매 스케줄러 꺼짐(AUCTION_AUTO=0)")
        return False
    with _STATE_LOCK:
        if _STATE["thread"] and _STATE["thread"].is_alive():
            return True
        stop_event = threading.Event()
        thread = threading.Thread(target=_loop, name="auction-scheduler", daemon=True,
                                  args=(stop_event, float(interval or TICK_SEC)))
        thread.start()
        _STATE.update(thread=thread, stop=stop_event)
    logger.info("경매 스케줄러 시작(%.0f초 주기)", float(interval or TICK_SEC))
    return True


def stop_scheduler(timeout: float = 2.0) -> bool:
    with _STATE_LOCK:
        stop_event = _STATE.get("stop")
        thread = _STATE.get("thread")
        _STATE.update(thread=None, stop=None)
    if stop_event:
        stop_event.set()
    if thread and thread.is_alive():
        thread.join(timeout)
    return True


def scheduler_status() -> dict:
    with _STATE_LOCK:
        thread = _STATE.get("thread")
        return {
            "enabled": auto_enabled(),
            "running": bool(thread and thread.is_alive()),
            "interval_sec": TICK_SEC,
            "last_tick_sec": (round(time.time() - float(_STATE["last"]), 1)
                              if _STATE.get("last") else None),
            "last_result": _STATE.get("last_result"),
            # 메모리 사본 상태 — DB를 읽지 않고 답한다(수리 뒤 Render `/`에서 폴링이 멈췄는지 확인).
            "cache": schedule_cache_status(),
        }
