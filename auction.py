"""🔨 경매 게임 — 매일 1종목(국내 상장주)을 프로그램이 임의 가격으로 올리고, 공개 경쟁 입찰로 낙찰한다.

규칙(사용자 확정)
1. **모의투자와 완전 별개**: 경매 전용 계좌(`auction_accounts`, 시드 100만 원)만 쓴다. 기존
   모의투자 계좌의 현금·보유주식·랭킹과 절대 섞이지 않는다. 로그인(PIN 세션)은 그대로 쓴다.
2. **하루 1종목, 국장만, 가격은 프로그램이 임의 결정**: 코스피 200 구성종목 중 하루 1종목을
   무작위로 고르고, 실제 주가와 **무관한** 시작가(4만~25만 원, 1,000원 단위)를 붙인다.
   수량(묶음)은 실제 주가 기준 15만 원 안팎이 되도록 정해 100만 원 시드로 여러 번 겨룰 수 있게 한다.
   경매 중에는 실제 시세를 보여 주지 않는다(낙찰 뒤 보유 주식에서 실제 현재가를 본다).
3. **공개 경쟁 입찰**: 첫 입찰은 시작가 이상, 이후는 현재 최고가 + 최소 1,000원 이상만.
   입찰가는 즉시 **예치(현금 차감)** 되고, 더 높은 입찰이 들어오면 직전 최고가 입찰자에게
   **즉시 반환**된다. 마감 시 최고가 입찰자 낙찰(입찰자 0명이면 유찰).
4. **낙찰 후 실제 국장 현재가로 평가·매도**: 보유 목록의 평가손익은 실시간 국장 현재가 기준이고,
   유저는 원할 때 시장가로 팔아 현금화한다(매도 수수료 0.015% + 거래세 0.18%).
5. **경매 시간**: 기본 매일 09:00~18:00 KST. 백그라운드 루프가 오픈·마감을 처리하고, 서버가
   재시작되면 DB 상태를 보고 놓친 마감·오픈을 복구한다. 관리자는 시간 설정·즉시 오픈·즉시 마감.
6. **낙찰 알림**: 낙찰 확정 시 `fcm.notify_auction_win`으로 낙찰자 기기에 푸시.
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

logger = logging.getLogger("auction")

KST = auction_store.KST

SEED_KRW = auction_store.DEFAULT_SEED_KRW
MIN_BID_STEP_KRW = auction_store.MIN_BID_STEP_KRW
# 시작가 범위(원) — 실제 주가와 무관하게 프로그램이 이 범위에서 임의로 정한다(1,000원 단위).
START_PRICE_MIN_KRW = 40_000
START_PRICE_MAX_KRW = 250_000
# 수량(묶음) 목표 — 실제 주가 기준 15만 원 안팎이 되도록 맞춘다(5만~30만 원 사이로 떨어짐).
BUNDLE_TARGET_KRW = 150_000.0
BUNDLE_MAX_SHARES = 200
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

# 매도 비용 — 모의투자 한국 계좌와 같은 정책(위탁수수료 0.015% + 증권거래세 0.18%).
SELL_COMMISSION_RATE = paper_trading.SELL_FEE_RATE["KR"] - paper_trading.SELL_TAX_RATE["KR"]
SELL_TAX_RATE = paper_trading.SELL_TAX_RATE["KR"]


class AuctionError(Exception):
    """경매 규칙 위반 — `code`를 HTTP 상태와 함께 화면에 그대로 보여 준다."""

    STATUS = {
        "round_not_found": 404,
        "round_closed": 409,
        "round_already_open": 409,
        "bid_too_low": 400,
        "bid_invalid": 400,
        "insufficient_cash": 400,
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
            "round_already_open": "이미 진행 중인 경매가 있어요. 먼저 마감한 뒤 새로 열어 주세요.",
            "bid_too_low": "현재 최고가보다 높은 금액으로만 입찰할 수 있어요.",
            "bid_invalid": "입찰 금액을 1,000원 단위로 입력해 주세요.",
            "insufficient_cash": "경매 계좌의 가용 현금보다 큰 금액이에요.",
            "position_not_found": "경매로 낙찰받은 보유 주식이 없어요.",
            "shares_invalid": "보유 수량 안에서 매도 수량을 정해 주세요.",
            "price_unavailable": "지금은 실제 국장 현재가를 받지 못했어요. 잠시 뒤 다시 시도해 주세요.",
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


def _universe() -> list[dict]:
    """코스피 200 구성종목 `[{symbol, name}]` — 네이버 라이브 → 내장 폴백(이름 포함)."""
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
        out.append({"symbol": symbol, "name": name})
    if not out:
        out = [{"symbol": f"{code}.KS", "name": name}
               for code, name in naver_finance.KOSPI200_FALLBACK]
    return out


def pick_stock(rng: random.Random | None = None,
               exclude: str | None = None) -> dict:
    """오늘의 경매 종목 1개 — 어제 종목은 되도록 피한다."""
    chooser = rng or random.Random()
    universe = _universe()
    if exclude:
        filtered = [row for row in universe if row["symbol"] != str(exclude).upper()]
        if filtered:
            universe = filtered
    return chooser.choice(universe)


def bundle_shares(price_krw: float | None,
                  rng: random.Random | None = None) -> int:
    """실제 주가 기준 15만 원 안팎이 되는 묶음 수량(최소 1주, 최대 200주)."""
    price = float(price_krw or 0.0)
    if price <= 0 or not math.isfinite(price):
        return 1
    shares = int(round(BUNDLE_TARGET_KRW / price))
    return max(1, min(BUNDLE_MAX_SHARES, shares))


def random_start_price(rng: random.Random | None = None) -> float:
    """실제 주가와 무관한 시작가 — 4만~25만 원, 1,000원 단위."""
    chooser = rng or random.Random()
    return float(chooser.randrange(START_PRICE_MIN_KRW, START_PRICE_MAX_KRW + 1, 1_000))


def real_price(ticker: str) -> tuple[float | None, str]:
    """실제 국장 현재가 — 실시간(네이버) 우선, 실패하면 최근 일봉 종가. `(가격, 출처)`."""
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
    """평가·랭킹 캐시를 버린다(테스트·매매·마감 직후)."""
    with _PRICE_LOCK:
        _PRICE_CACHE.clear()
    with _LEADER_LOCK:
        _LEADER_CACHE.clear()


# --- 라운드 열기/마감 ---------------------------------------------------------


def open_round(user_id: int | None = None, db_path: str | None = None,
               now: datetime | None = None, rng: random.Random | None = None,
               created_by: str = "schedule") -> dict:
    """새 경매를 연다 — 종목·수량·시작가를 프로그램이 정한다(관리자 세션은 호출부가 확인)."""
    current = kst_now(now)
    settings = auction_store.settings(db_path)
    open_at, close_at = _window(current, settings)
    ends_at = close_at
    if ends_at <= current:
        # 마감 시각이 이미 지난 뒤 관리자가 '지금 열기'를 누른 경우 — 기본 진행 시간을 준다.
        ends_at = current + timedelta(hours=ADMIN_OPEN_HOURS)
    existing = auction_store.open_rounds(db_path)
    if existing:
        raise AuctionError("round_already_open")
    previous = auction_store.latest_round(db_path)
    stock = pick_stock(rng, exclude=(previous or {}).get("ticker"))
    price, _source = real_price(stock["symbol"])
    shares = bundle_shares(price, rng)
    start_price = random_start_price(rng)
    with auction_store._connection(db_path, write=True) as (conn, backend):
        round_row = auction_store.insert_round(
            conn, backend,
            trade_date=current.date().isoformat(),
            ticker=stock["symbol"],
            name=stock["name"],
            shares=shares,
            start_price_krw=start_price,
            opened_at=current.isoformat(timespec="seconds"),
            ends_at=ends_at.isoformat(timespec="seconds"),
            created_by=created_by,
        )
    logger.info("🔨 경매 오픈: #%d %s(%s) %d주 · 시작가 ₩%.0f · 마감 %s (%s)",
                round_row.get("id"), round_row.get("name"), round_row.get("ticker"),
                shares, start_price, ends_at.isoformat(timespec="minutes"), created_by)
    return round_row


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
            return {"closed": False, "round": round_row, "winner": None, "push": None}
        bid = auction_store.leading_bid(conn, backend, target_id)
        if bid:
            won_amount = float(bid["amount_krw"])
            shares = int(round_row["shares"])
            auction_store.add_position(conn, backend, bid["user_id"], round_row["ticker"],
                                       round_row.get("name") or "", shares, won_amount)
            auction_store.insert_trade(
                conn, backend, user_id=bid["user_id"], round_id=target_id,
                ticker=round_row["ticker"], name=round_row.get("name") or "", side="buy",
                shares=shares, price_krw=won_amount / max(1, shares), amount_krw=won_amount,
                note="경매 낙찰")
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
                      "ticker": round_row["ticker"], "name": round_row.get("name") or ""}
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
                 "round_id": target_id},
                db_path=db_path, user_id=winner["user_id"])
        except Exception as exc:  # 알림은 부가 기능
            logger.warning("낙찰 푸시 실패(round %s): %s: %s", target_id,
                           type(exc).__name__, str(exc)[:160])
            push = {"error": "push_failed"}
    logger.info("🔨 경매 마감 #%s · %s (%s)", target_id,
                f"낙찰 {winner['nickname']} ₩{winner['amount_krw']:.0f}" if winner else "유찰",
                reason)
    return {"closed": True, "round": updated, "winner": winner, "push": push}


# --- 입찰 ---------------------------------------------------------------------


def bid_price_floor(round_row: dict) -> float:
    """이번 라운드에서 입찰 가능한 최소 금액 — 시작가 또는 현재 최고가 + 1,000원."""
    top = round_row.get("top_price_krw")
    if top:
        return float(top) + MIN_BID_STEP_KRW
    return float(round_row.get("start_price_krw") or 0.0)


def place_bid(user: dict, round_id: int, amount_krw, db_path: str | None = None,
              now: datetime | None = None) -> dict:
    """공개 경쟁 입찰 1건 — 예치·반환·기록을 한 트랜잭션으로 처리한다.

    - 첫 입찰은 시작가 이상, 이후는 현재 최고가 + 1,000원 이상.
    - 가용 현금 = 내 현금 + (내가 지금 최고가 입찰자라면 예치해 둔 금액).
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

        account = auction_store.ensure_account(conn, backend, uid, SEED_KRW)
        top_user = round_row.get("top_user_id")
        top_price = float(round_row.get("top_price_krw") or 0.0)
        floor = bid_price_floor(round_row)
        if amount < floor:
            raise AuctionError("bid_too_low",
                               f"최소 ₩{int(floor):,}원 이상으로 입찰해 주세요.",
                               {"min_amount_krw": round(floor, 2)})
        own_deposit = top_price if top_user == uid else 0.0
        available = float(account["cash_krw"]) + own_deposit
        if amount > available + 0.5:
            raise AuctionError(
                "insufficient_cash",
                f"가용 현금은 ₩{int(available):,}원이에요.",
                {"available_krw": round(available, 2)})

        # 1) 직전 최고가 입찰자(다른 사람)의 예치금 즉시 반환.
        if top_user and top_user != uid and top_price > 0:
            previous_account = auction_store.ensure_account(conn, backend, int(top_user))
            auction_store.set_cash(conn, backend, int(top_user),
                                   float(previous_account["cash_krw"]) + top_price)
        # 2) 내 예치금 정산 — 내 기존 예치금은 이미 현금에서 빠져 있으므로 함께 계산한다.
        auction_store.set_cash(conn, backend, uid, available - amount)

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
        cash_after = float((auction_store._read_account(conn, backend, uid) or {}).get(
            "cash_krw") or 0.0)

    logger.info("🔨 입찰: #%s %s → #%s ₩%.0f", uid, nickname, round_id, amount)
    return {"round": updated, "bid": bid_row, "cash_krw": round(cash_after, 2),
            "min_next_bid_krw": round(bid_price_floor(updated), 2)}


# --- 매도 ---------------------------------------------------------------------


def sell(user_id: int, ticker: str, shares: int | None = None,
         db_path: str | None = None) -> dict:
    """낙찰받은 보유 주식을 **실제 국장 현재가**로 시장가 매도해 현금화한다."""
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

    gross = float(price) * quantity
    commission = round(gross * SELL_COMMISSION_RATE, 2)
    tax = round(gross * SELL_TAX_RATE, 2)
    proceeds = round(gross - commission - tax, 2)
    cost_sold = round(float(position["cost_krw"]) * quantity / held, 2)
    realized = round(proceeds - cost_sold, 2)

    with auction_store._connection(db_path, write=True) as (conn, backend):
        fresh = auction_store.get_position(conn, backend, uid, symbol)
        if not fresh:
            raise AuctionError("position_not_found")
        if quantity > int(fresh["shares"]):
            raise AuctionError("shares_invalid",
                               f"보유 {int(fresh['shares'])}주 안에서 매도 수량을 정해 주세요.")
        cost_sold = round(float(fresh["cost_krw"]) * quantity / int(fresh["shares"]), 2)
        realized = round(proceeds - cost_sold, 2)
        left = auction_store.reduce_position(conn, backend, uid, symbol, quantity)
        account = auction_store.ensure_account(conn, backend, uid, SEED_KRW)
        auction_store.set_cash(conn, backend, uid, float(account["cash_krw"]) + proceeds)
        trade = auction_store.insert_trade(
            conn, backend, user_id=uid, round_id=None, ticker=symbol,
            name=fresh.get("name") or "", side="sell", shares=quantity, price_krw=price,
            amount_krw=gross, fee_krw=commission, tax_krw=tax,
            realized_pnl_krw=realized, note=f"경매 보유 매도 · {source or '현재가'}")
        cash_row = auction_store._read_account(conn, backend, uid) or account
    logger.info("🔨 경매 매도: #%s %s %d주 @₩%.0f (실현 ₩%.0f)", uid, symbol, quantity,
                price, realized)
    return {"trade": trade, "position": left, "cash_krw": float(cash_row["cash_krw"]),
            "price_krw": float(price), "price_source": source,
            "proceeds_krw": proceeds, "fee_krw": commission, "tax_krw": tax,
            "realized_pnl_krw": realized}


# --- 상태(화면) ---------------------------------------------------------------


# DB(저장소)별 랭킹 캐시 — 테스트·로컬·운영 저장소가 서로 섞이지 않게 키를 나눈다.
_LEADER_CACHE: dict = {}
_LEADER_LOCK = threading.Lock()


def _valuation(tickers) -> dict[str, dict]:
    return prices_for(tickers)


def _rank_rows(accounts: list[dict], all_positions: list[dict],
               quotes: dict[str, dict]) -> list[dict]:
    """계좌·보유·시세 → 순위 목록(총자산 내림차순). DB·네트워크를 부르지 않는다."""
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
            stock_value += float(price) * int(position["shares"])
        cash = float(account["cash_krw"])
        total = cash + stock_value
        seed = float(account["initial_cash_krw"]) or SEED_KRW
        rows.append({
            "user_id": uid,
            "nickname": account["nickname"],
            "is_admin": bool(account.get("is_admin")),
            "cash_krw": round(cash, 2),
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
                snapshot: dict | None = None) -> list[dict]:
    """경매 랭킹 — 총자산(현금 + 보유 주식 실제 평가액) 내림차순.

    `snapshot`([auction_store.snapshot])을 주면 DB를 다시 읽지 않고 그 값으로 계산한다(상태 한 번에).
    8초 캐시는 화면 폴링이 시세를 두들기지 않게 한다.
    """
    now = time.time()
    key = paper_store.database_label(db_path)
    with _LEADER_LOCK:
        cached = dict(_LEADER_CACHE.get(key) or {})
    if not force and cached.get("rows") and now - float(cached.get("ts") or 0) < PRICE_CACHE_TTL:
        return [dict(row) for row in cached["rows"]]
    if snapshot is not None:
        accounts = snapshot["accounts"]
        all_positions = snapshot["all_positions"]
    else:
        accounts = auction_store.all_accounts(db_path)
        all_positions = auction_store.all_positions(db_path)
    tickers = {row["ticker"] for row in all_positions}
    quotes = _valuation(tickers)
    rows = _rank_rows(accounts, all_positions, quotes)
    with _LEADER_LOCK:
        _LEADER_CACHE[key] = {"ts": now, "rows": rows}
    return [dict(row) for row in rows]


def _position_payload(position: dict, quote: dict | None) -> dict:
    price = (quote or {}).get("price")
    source = (quote or {}).get("source") or ""
    fallback = not price
    if fallback:
        price = float(position["avg_price_krw"])
    shares = int(position["shares"])
    cost = float(position["cost_krw"])
    market_value = float(price) * shares
    pnl = market_value - cost
    return {
        "ticker": position["ticker"],
        "name": position.get("name") or "",
        "shares": shares,
        "avg_price_krw": round(float(position["avg_price_krw"]), 2),
        "cost_krw": round(cost, 2),
        "price_krw": round(float(price), 2),
        "price_source": "avg_fallback" if fallback else source,
        "market_value_krw": round(market_value, 2),
        "pnl_krw": round(pnl, 2),
        "pnl_pct": round((market_value / cost - 1) * 100, 2) if cost else 0.0,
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
    return {
        "id": round_row["id"],
        "trade_date": round_row.get("trade_date"),
        "ticker": round_row.get("ticker"),
        "name": round_row.get("name") or "",
        "shares": int(round_row.get("shares") or 0),
        "start_price_krw": round(start_price, 2),
        "top_price_krw": round(float(top_price), 2) if top_price else None,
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
        "winning_bid_krw": (round(float(round_row["winning_bid_krw"]), 2)
                            if round_row.get("winning_bid_krw") else None),
        "winner_is_me": bool(round_row.get("winner_user_id") == user_id),
        "close_reason": round_row.get("close_reason") or "",
        "closed_age_sec": int((now - closed_at).total_seconds()) if closed_at else None,
        "min_next_bid_krw": round(bid_price_floor(round_row), 2)
        if round_row["status"] == auction_store.ROUND_OPEN else None,
        "bid_count": int((stats or {}).get("bid_count") or len(bids)),
        "bidders": int((stats or {}).get("bidders") or 0),
        "my_bid_krw": round(float(my_bid["amount_krw"]), 2) if my_bid else None,
        "my_bid_status": (my_bid or {}).get("status") or "",
        "bids": [{
            "nickname": row.get("nickname") or "",
            "amount_krw": round(float(row["amount_krw"]), 2),
            "status": row.get("status") or "",
            "created_at": row.get("created_at"),
            "is_me": row["user_id"] == user_id,
        } for row in bids],
    }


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
        "market": "KR",
        "seed_krw": SEED_KRW,
        "min_bid_step_krw": MIN_BID_STEP_KRW,
        "sell_fee_pct": round((SELL_COMMISSION_RATE + SELL_TAX_RATE) * 100, 3),
    }


def state(user: dict, db_path: str | None = None, now: datetime | None = None,
          include_admin: bool | None = None) -> dict:
    """경매 화면 전체 — 내 계좌·보유(실제가 평가)·거래, 현재/최근 라운드, 랭킹, 시간표."""
    current = kst_now(now)
    uid = int(user["id"])
    is_admin = bool(user.get("is_admin")) if include_admin is None else bool(include_admin)
    # 연결 한 번으로 화면에 필요한 모든 읽기를 끝낸다(원격 PostgreSQL 연결 비용이 크다).
    snapshot = auction_store.snapshot(uid, db_path)
    account = snapshot["account"]
    if account is None:   # 첫 방문 — 그때만 계좌를 만든다(시드 100만 원).
        account = auction_store.get_account(uid, db_path)
    positions = snapshot["positions"]
    trades = snapshot["trades"]
    round_row = snapshot["round"]
    bids = snapshot["bids"]
    stats = snapshot["bid_stats"]
    settings = snapshot["settings"]

    held_tickers = {row["ticker"] for row in positions}
    ranked_tickers = held_tickers | {row["ticker"] for row in snapshot["all_positions"]}
    quotes = prices_for(ranked_tickers, db_path)
    position_rows = [_position_payload(row, quotes.get(row["ticker"])) for row in positions]
    stock_value = sum(row["market_value_krw"] for row in position_rows)
    cash = float(account["cash_krw"])
    seed = float(account["initial_cash_krw"]) or SEED_KRW
    total = cash + stock_value
    ranking = leaderboard(db_path, snapshot=snapshot)
    for row in ranking:
        row["is_me"] = row["user_id"] == uid

    return {
        "ok": True,
        "user": {"id": uid, "nickname": user.get("nickname") or "", "is_admin": is_admin},
        "account": {
            "initial_cash_krw": round(seed, 2),
            "cash_krw": round(cash, 2),
            "stock_value_krw": round(stock_value, 2),
            "total_value_krw": round(total, 2),
            "pnl_krw": round(total - seed, 2),
            "return_pct": round((total / seed - 1) * 100, 2) if seed else 0.0,
        },
        "positions": position_rows,
        "trades": [{
            "id": row["id"], "ticker": row["ticker"], "name": row.get("name") or "",
            "side": row.get("side"), "shares": row["shares"], "price_krw": row["price_krw"],
            "amount_krw": row["amount_krw"], "fee_krw": row["fee_krw"],
            "tax_krw": row["tax_krw"], "realized_pnl_krw": row.get("realized_pnl_krw"),
            "note": row.get("note") or "", "created_at": row.get("created_at"),
        } for row in trades],
        "round": _round_payload(round_row, bids, uid, current, stats),
        "schedule": _schedule_payload(current, settings),
        "leaderboard": {
            "rows": ranking,
            "as_of": current.isoformat(timespec="seconds"),
            "universe": "KOSPI200",
        },
        "admin": ({"open_time": settings.get("open_time"),
                   "close_time": settings.get("close_time")} if is_admin else None),
        "server_now": current.isoformat(timespec="seconds"),
    }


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
    return {**saved, "rounds_updated": updated_rounds}


def admin_open(db_path: str | None = None, now: datetime | None = None,
               rng: random.Random | None = None) -> dict:
    """관리자 — 지금 바로 새 경매를 연다.

    진행 중인 경매가 **입찰 없이** 남아 있으면 유찰로 정리하고 새로 연다. 입찰이 걸린
    경매는 함부로 지우지 않는다(먼저 '즉시 마감'으로 정산해야 한다 — 409).
    """
    for round_row in auction_store.open_rounds(db_path):
        bids = auction_store.list_bids(round_row["id"], 1, db_path)
        if bids:
            raise AuctionError("round_already_open")
        close_round(round_row["id"], reason="replaced", db_path=db_path, now=now)
    return open_round(None, db_path, now=now, rng=rng, created_by="admin")


def admin_close(db_path: str | None = None, now: datetime | None = None) -> dict:
    """관리자 — 현재 경매를 즉시 마감하고 낙찰(또는 유찰) 처리한다."""
    return close_round(None, reason="admin", db_path=db_path, now=now)


# --- 스케줄러 -----------------------------------------------------------------


def tick(now: datetime | None = None, db_path: str | None = None) -> dict:
    """한 번 점검 — 마감 시각이 지난 라운드를 정산하고, 오늘 경매가 없으면 연다.

    서버 재시작 뒤에도 이 함수가 DB 상태를 보고 놓친 마감·오픈을 복구한다.
    """
    current = kst_now(now)
    out: dict = {"now": current.isoformat(timespec="seconds"), "closed": [], "opened": None,
                 "error": None}
    try:
        for round_row in auction_store.open_rounds(db_path):
            ends_at = parse_dt(round_row.get("ends_at"))
            if ends_at and current >= ends_at:
                out["closed"].append(close_round(round_row["id"], reason="auto",
                                                 db_path=db_path, now=current))
        settings = auction_store.settings(db_path)
        open_at, close_at = _window(current, settings)
        if open_at <= current < close_at:
            if not auction_store.rounds_on(current.date().isoformat(), db_path):
                out["opened"] = open_round(None, db_path, now=current, created_by="schedule")
    except Exception as exc:  # 스케줄러는 절대 죽지 않는다 — 다음 tick이 다시 시도한다
        logger.warning("경매 스케줄러 점검 실패: %s: %s", type(exc).__name__, str(exc)[:200])
        out["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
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
        }
