"""🔨 경매 게임 — 모의투자와 **완전히 분리된** 경매 전용 계좌·라운드·입찰·보유·체결 저장소.

설계 원칙
- **모의투자와 섞이지 않는다**: 계좌·보유·체결·랭킹이 모두 `auction_*` 테이블에만 있다.
  `paper_account`(미국·한국 계좌)의 현금·보유주식은 경매 입찰로 절대 바뀌지 않고, 그 반대도 같다.
  로그인(`paper_auth` 닉네임 + 4자리 PIN)과 FCM 기기 토큰만 모의투자와 공유한다.
- **경매 계좌는 원화·달러 지갑 두 개**: `cash_krw`(시드 100만 원)와 `cash_usd`(시작 $0)를 따로 둔다.
  국장 출품작은 원화 지갑으로, 미장 출품작은 달러 지갑으로 입찰·정산한다. 유저가 원할 때
  `auction_exchanges`에 이력을 남기며 두 지갑 사이를 환전한다(`auction.exchange`).
- **입찰 경합은 트랜잭션 하나로 처리한다**: 라운드 행을 잠그고(`SELECT … FOR UPDATE`, Postgres)
  현재 최고가·입찰자·가용 현금을 같은 트랜잭션에서 읽어 검증한 뒤 예치·반환·기록을 함께 커밋한다.
  프로세스 안에서는 `paper_store._WRITE_LOCK`(연결 직렬화)까지 겹쳐 두 번 차감되는 일이 없다.
- **저장 백엔드는 모의투자와 같은 규칙**: `DATABASE_URL`(PostgreSQL/Neon)이 있으면 그쪽에,
  없으면 SQLite(`HISTORY_DB_PATH`, 기본 `data/recommendations.db`)에 쓴다. 연결·SQL 방언 변환·
  스키마 헬퍼는 `paper_store`를 그대로 재사용한다.
- **금액 단위**: 각 라운드의 `start_price_krw`·`top_price_krw`·`winning_bid_krw`와 입찰의
  `amount_krw`는 **그 라운드 통화(`currency`) 단위**의 금액이다(국장 KRW, 미장 USD). 컬럼 이름은
  v2.20 스키마를 그대로 쓰되, 새 코드는 `currency`를 함께 읽어 표시를 나눈다. 보유의
  `avg_price_krw`·`cost_krw`도 그 종목 통화 단위다(원화 환산은 화면에서 현재 환율로 계산).

v2.21(2026-12-02) — 하루 3품목(국장·미장 혼합 완전 랜덤) · 원화↔달러 환전 · 통화별 예치·반환.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import paper_store

logger = logging.getLogger("auction_store")

KST = paper_store.KST
_now = paper_store._now
_sql = paper_store._sql
_rows = paper_store._rows
_row = paper_store._row
# 컬럼명(식별자) 검사 — paper_store와 같은 규칙을 쓴다(이름을 SQL 문자열에 직접 넣는 자리).
_assignments = paper_store._assignments
_columns = paper_store._columns

TABLE_ACCOUNTS = "auction_accounts"
TABLE_ROUNDS = "auction_rounds"
TABLE_BIDS = "auction_bids"
TABLE_POSITIONS = "auction_positions"
TABLE_TRADES = "auction_trades"
TABLE_SETTINGS = "auction_settings"
TABLE_EXCHANGES = "auction_exchanges"

# 경매 계좌 시드머니 — 모든 유저가 같은 조건으로 겨루도록 100만 원 고정. 달러 지갑은 $0에서 시작.
DEFAULT_SEED_KRW = 1_000_000.0
DEFAULT_SEED_USD = 0.0
# 최소 호가 단위(입찰 증가분) — 국장 1,000원, 미장 $1.
MIN_BID_STEP_KRW = 1_000.0
MIN_BID_STEP_USD = 1.0
# 하루에 동시에 여는 출품작 수.
DAILY_SLOTS = 3
# 기본 경매 시간(KST) — 매일 09:00 오픈 ~ 18:00 마감.
DEFAULT_OPEN_TIME = "09:00"
DEFAULT_CLOSE_TIME = "18:00"
SETTING_OPEN_TIME = "open_time"
SETTING_CLOSE_TIME = "close_time"

MARKET_KR = "KR"
MARKET_US = "US"
CURRENCY_KRW = "KRW"
CURRENCY_USD = "USD"
MARKET_CURRENCY = {MARKET_KR: CURRENCY_KRW, MARKET_US: CURRENCY_USD}
MARKET_FLAGS = {MARKET_KR: "🇰🇷", MARKET_US: "🇺🇸"}

ROUND_OPEN = "open"
ROUND_CLOSED = "closed"
RESULT_SOLD = "sold"
RESULT_UNSOLD = "unsold"

BID_LEADING = "leading"
BID_OUTBID = "outbid"
BID_WON = "won"
BID_LOST = "lost"

EXCHANGE_KRW_TO_USD = "KRW_TO_USD"
EXCHANGE_USD_TO_KRW = "USD_TO_KRW"

_SQLITE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE_ACCOUNTS} (
    user_id          INTEGER PRIMARY KEY,
    initial_cash_krw REAL    NOT NULL,
    cash_krw         REAL    NOT NULL,
    cash_usd         REAL    NOT NULL DEFAULT 0,
    created_at       TEXT,
    updated_at       TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_ROUNDS} (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_date       TEXT    NOT NULL,
    ticker           TEXT    NOT NULL,
    name             TEXT    NOT NULL DEFAULT '',
    shares           INTEGER NOT NULL DEFAULT 1,
    start_price_krw  REAL    NOT NULL,
    top_price_krw    REAL,
    top_user_id      INTEGER,
    top_nickname     TEXT    NOT NULL DEFAULT '',
    status           TEXT    NOT NULL DEFAULT 'open',
    result           TEXT    NOT NULL DEFAULT '',
    opened_at        TEXT,
    ends_at          TEXT,
    closed_at        TEXT,
    winner_user_id   INTEGER,
    winning_bid_krw  REAL,
    close_reason     TEXT    NOT NULL DEFAULT '',
    created_by       TEXT    NOT NULL DEFAULT 'schedule',
    created_at       TEXT,
    market           TEXT    NOT NULL DEFAULT 'KR',
    currency         TEXT    NOT NULL DEFAULT 'KRW',
    slot_index       INTEGER
);

CREATE TABLE IF NOT EXISTS {TABLE_BIDS} (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    nickname   TEXT    NOT NULL DEFAULT '',
    amount_krw REAL    NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'leading',
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_POSITIONS} (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL,
    ticker        TEXT    NOT NULL,
    name          TEXT    NOT NULL DEFAULT '',
    shares        INTEGER NOT NULL,
    avg_price_krw REAL    NOT NULL,
    cost_krw      REAL    NOT NULL,
    opened_at     TEXT,
    updated_at    TEXT,
    market        TEXT    NOT NULL DEFAULT 'KR',
    currency      TEXT    NOT NULL DEFAULT 'KRW',
    UNIQUE(user_id, ticker)
);

CREATE TABLE IF NOT EXISTS {TABLE_TRADES} (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          INTEGER NOT NULL,
    round_id         INTEGER,
    ticker           TEXT    NOT NULL,
    name             TEXT    NOT NULL DEFAULT '',
    side             TEXT    NOT NULL,
    shares           INTEGER NOT NULL,
    price_krw        REAL    NOT NULL,
    amount_krw       REAL    NOT NULL,
    fee_krw          REAL    NOT NULL DEFAULT 0,
    tax_krw          REAL    NOT NULL DEFAULT 0,
    realized_pnl_krw REAL,
    note             TEXT    NOT NULL DEFAULT '',
    created_at       TEXT,
    currency         TEXT    NOT NULL DEFAULT 'KRW',
    fx_rate          REAL
);

CREATE TABLE IF NOT EXISTS {TABLE_EXCHANGES} (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    direction   TEXT    NOT NULL,
    amount_from REAL    NOT NULL,
    amount_to   REAL    NOT NULL,
    rate        REAL    NOT NULL,
    fee         REAL    NOT NULL DEFAULT 0,
    from_currency TEXT  NOT NULL DEFAULT 'KRW',
    to_currency   TEXT  NOT NULL DEFAULT 'USD',
    created_at  TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_SETTINGS} (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT
);
"""

_PG_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE_ACCOUNTS} (
    user_id          INTEGER PRIMARY KEY,
    initial_cash_krw DOUBLE PRECISION NOT NULL,
    cash_krw         DOUBLE PRECISION NOT NULL,
    cash_usd         DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at       TEXT,
    updated_at       TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_ROUNDS} (
    id               SERIAL PRIMARY KEY,
    trade_date       TEXT    NOT NULL,
    ticker           TEXT    NOT NULL,
    name             TEXT    NOT NULL DEFAULT '',
    shares           INTEGER NOT NULL DEFAULT 1,
    start_price_krw  DOUBLE PRECISION NOT NULL,
    top_price_krw    DOUBLE PRECISION,
    top_user_id      INTEGER,
    top_nickname     TEXT    NOT NULL DEFAULT '',
    status           TEXT    NOT NULL DEFAULT 'open',
    result           TEXT    NOT NULL DEFAULT '',
    opened_at        TEXT,
    ends_at          TEXT,
    closed_at        TEXT,
    winner_user_id   INTEGER,
    winning_bid_krw  DOUBLE PRECISION,
    close_reason     TEXT    NOT NULL DEFAULT '',
    created_by       TEXT    NOT NULL DEFAULT 'schedule',
    created_at       TEXT,
    market           TEXT    NOT NULL DEFAULT 'KR',
    currency         TEXT    NOT NULL DEFAULT 'KRW',
    slot_index       INTEGER
);

CREATE TABLE IF NOT EXISTS {TABLE_BIDS} (
    id         SERIAL PRIMARY KEY,
    round_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    nickname   TEXT    NOT NULL DEFAULT '',
    amount_krw DOUBLE PRECISION NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'leading',
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_POSITIONS} (
    id            SERIAL PRIMARY KEY,
    user_id       INTEGER NOT NULL,
    ticker        TEXT    NOT NULL,
    name          TEXT    NOT NULL DEFAULT '',
    shares        INTEGER NOT NULL,
    avg_price_krw DOUBLE PRECISION NOT NULL,
    cost_krw      DOUBLE PRECISION NOT NULL,
    opened_at     TEXT,
    updated_at    TEXT,
    market        TEXT    NOT NULL DEFAULT 'KR',
    currency      TEXT    NOT NULL DEFAULT 'KRW',
    UNIQUE(user_id, ticker)
);

CREATE TABLE IF NOT EXISTS {TABLE_TRADES} (
    id               SERIAL PRIMARY KEY,
    user_id          INTEGER NOT NULL,
    round_id         INTEGER,
    ticker           TEXT    NOT NULL,
    name             TEXT    NOT NULL DEFAULT '',
    side             TEXT    NOT NULL,
    shares           INTEGER NOT NULL,
    price_krw        DOUBLE PRECISION NOT NULL,
    amount_krw       DOUBLE PRECISION NOT NULL,
    fee_krw          DOUBLE PRECISION NOT NULL DEFAULT 0,
    tax_krw          DOUBLE PRECISION NOT NULL DEFAULT 0,
    realized_pnl_krw DOUBLE PRECISION,
    note             TEXT    NOT NULL DEFAULT '',
    created_at       TEXT,
    currency         TEXT    NOT NULL DEFAULT 'KRW',
    fx_rate          REAL
);

CREATE TABLE IF NOT EXISTS {TABLE_EXCHANGES} (
    id          SERIAL PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    direction   TEXT    NOT NULL,
    amount_from DOUBLE PRECISION NOT NULL,
    amount_to   DOUBLE PRECISION NOT NULL,
    rate        DOUBLE PRECISION NOT NULL,
    fee         DOUBLE PRECISION NOT NULL DEFAULT 0,
    from_currency TEXT  NOT NULL DEFAULT 'KRW',
    to_currency   TEXT  NOT NULL DEFAULT 'USD',
    created_at  TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_SETTINGS} (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at TEXT
);
"""

# v2.20 DB에는 없는 새 컬럼 — 기존 테이블에 안전하게 덧붙인다(ALTER TABLE ADD COLUMN).
_ADDED_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    TABLE_ACCOUNTS: (("cash_usd", "REAL NOT NULL DEFAULT 0"),),
    TABLE_ROUNDS: (("market", "TEXT NOT NULL DEFAULT 'KR'"),
                   ("currency", "TEXT NOT NULL DEFAULT 'KRW'"),
                   ("slot_index", "INTEGER")),
    TABLE_POSITIONS: (("market", "TEXT NOT NULL DEFAULT 'KR'"),
                      ("currency", "TEXT NOT NULL DEFAULT 'KRW'")),
    TABLE_TRADES: (("currency", "TEXT NOT NULL DEFAULT 'KRW'"),
                   ("fx_rate", "REAL")),
}

_READY: set[str] = set()
_READY_LOCK = threading.Lock()


def _existing_columns(conn, backend: str, table: str) -> set[str]:
    """테이블의 현재 컬럼 이름 — SQLite는 PRAGMA, Postgres는 information_schema."""
    if backend == "postgres":
        rows = _rows(conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = %s",
            (table,)))
        return {str(row.get("column_name") or "") for row in rows}
    return set(paper_store._sqlite_columns(conn, table))


def _ensure_columns(conn, backend: str) -> None:
    """기존(v2.20) 테이블에 v2.21 컬럼을 덧붙인다. 이미 있으면 건너뛴다."""
    for table, columns in _ADDED_COLUMNS.items():
        try:
            present = _existing_columns(conn, backend, table)
        except Exception as exc:  # 테이블이 아직 없으면 위 CREATE가 만들었으므로 문제 없다
            logger.warning("경매 %s 컬럼 확인 실패: %s: %s", table,
                           type(exc).__name__, str(exc)[:120])
            continue
        for name, ddl in columns:
            if name in present:
                continue
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
            logger.info("경매 DB 마이그레이션: %s.%s 추가", table, name)


def _ensure_schema(conn, backend: str, key: str) -> None:
    """테이블·인덱스를 한 번만 만든다(SQLite·Postgres 공통 문장으로)."""
    if key in _READY:
        return
    with _READY_LOCK:
        if key in _READY:
            return
        schema = _PG_SCHEMA if backend == "postgres" else _SQLITE_SCHEMA
        for statement in paper_store._split_statements(schema):
            conn.execute(statement)
        _ensure_columns(conn, backend)
        conn.execute(f"CREATE INDEX IF NOT EXISTS auction_bids_round_idx"
                     f" ON {TABLE_BIDS} (round_id, id)")
        conn.execute(f"CREATE INDEX IF NOT EXISTS auction_rounds_date_idx"
                     f" ON {TABLE_ROUNDS} (trade_date, id)")
        conn.execute(f"CREATE INDEX IF NOT EXISTS auction_trades_user_idx"
                     f" ON {TABLE_TRADES} (user_id, id)")
        conn.execute(f"CREATE INDEX IF NOT EXISTS auction_exchanges_user_idx"
                     f" ON {TABLE_EXCHANGES} (user_id, id)")
        conn.commit()
        _READY.add(key)


def _connection(db_path: str | None = None, write: bool = False):
    """`paper_store`와 같은 연결 규칙 + 경매 스키마 보장(컨텍스트 매니저)."""
    return _AuctionConnection(db_path, write)


class _AuctionConnection:
    """`paper_store._connection`을 감싸 스키마를 먼저 보장하는 얇은 래퍼."""

    def __init__(self, db_path: str | None, write: bool):
        self._db_path = db_path
        self._write = write
        self._ctx = None

    def __enter__(self):
        self._ctx = paper_store._connection(self._db_path, write=self._write)
        conn, backend = self._ctx.__enter__()
        _ensure_schema(conn, backend, paper_store.database_label(self._db_path))
        return conn, backend

    def __exit__(self, *exc):
        return self._ctx.__exit__(*exc)


def init_store(db_path: str | None = None) -> dict:
    """기동 시 스키마·기본 설정을 확인한다(실패해도 서버는 뜬다 — 호출부가 경고만 남긴다)."""
    with _connection(db_path, write=True) as (conn, backend):
        for key, value in ((SETTING_OPEN_TIME, DEFAULT_OPEN_TIME),
                           (SETTING_CLOSE_TIME, DEFAULT_CLOSE_TIME)):
            conn.execute(_sql(
                f"INSERT INTO {TABLE_SETTINGS} (key, value, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT (key) DO NOTHING", backend), (key, value, _now()))
    return {"ok": True, **settings(db_path)}


# --- 설정 ---------------------------------------------------------------------

def get_setting(key: str, db_path: str | None = None) -> str:
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT value FROM {TABLE_SETTINGS} WHERE key = ?", backend), (key,)))
    return str((row or {}).get("value") or "")


def settings(db_path: str | None = None) -> dict:
    """경매 시간 설정 — 저장된 값이 없으면 기본(09:00·18:00)으로 채운다."""
    values: dict[str, str] = {}
    try:
        with _connection(db_path) as (conn, backend):
            for row in _rows(conn.execute(_sql(
                    f"SELECT key, value FROM {TABLE_SETTINGS}", backend))):
                values[str(row.get("key") or "")] = str(row.get("value") or "")
    except Exception as exc:  # 테이블이 아직 없거나 DB 장애 — 기본값으로 동작
        logger.warning("경매 설정 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
    return {
        "open_time": values.get(SETTING_OPEN_TIME) or DEFAULT_OPEN_TIME,
        "close_time": values.get(SETTING_CLOSE_TIME) or DEFAULT_CLOSE_TIME,
    }


def save_settings(open_time: str | None = None, close_time: str | None = None,
                  db_path: str | None = None) -> dict:
    """오픈·마감 시각 저장(둘 중 온 값만). `"HH:MM"` 형식 검증은 호출부(auction.py) 책임."""
    payload: dict[str, str] = {}
    if open_time is not None:
        payload[SETTING_OPEN_TIME] = open_time
    if close_time is not None:
        payload[SETTING_CLOSE_TIME] = close_time
    if payload:
        with _connection(db_path, write=True) as (conn, backend):
            for key, value in payload.items():
                conn.execute(_sql(
                    f"INSERT INTO {TABLE_SETTINGS} (key, value, updated_at) VALUES (?, ?, ?)"
                    " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value,"
                    " updated_at = EXCLUDED.updated_at", backend), (key, value, _now()))
    return settings(db_path)


# --- 계좌 ---------------------------------------------------------------------

def _normalize_account(row: dict) -> dict:
    out = dict(row or {})
    out["user_id"] = int(out.get("user_id") or 0)
    out["initial_cash_krw"] = float(out.get("initial_cash_krw") or DEFAULT_SEED_KRW)
    out["cash_krw"] = float(out.get("cash_krw") or 0.0)
    out["cash_usd"] = float(out.get("cash_usd") or 0.0)
    return out


def _read_account(conn, backend: str, user_id: int) -> dict | None:
    row = _row(conn.execute(_sql(
        f"SELECT * FROM {TABLE_ACCOUNTS} WHERE user_id = ?", backend), (int(user_id),)))
    return _normalize_account(row) if row else None


def ensure_account(conn, backend: str, user_id: int,
                   seed_krw: float | None = None) -> dict:
    """유저의 경매 계좌 행을 확보한다(없으면 100만 원 · $0으로 만든다) — 트랜잭션 안에서 부른다."""
    uid = int(user_id)
    existing = _read_account(conn, backend, uid)
    if existing:
        return existing
    seed = float(DEFAULT_SEED_KRW if seed_krw is None else seed_krw)
    stamp = _now()
    conn.execute(_sql(
        f"INSERT INTO {TABLE_ACCOUNTS} (user_id, initial_cash_krw, cash_krw, cash_usd,"
        " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (user_id) DO NOTHING",
        backend), (uid, seed, seed, DEFAULT_SEED_USD, stamp, stamp))
    return _read_account(conn, backend, uid) or {
        "user_id": uid, "initial_cash_krw": seed, "cash_krw": seed,
        "cash_usd": DEFAULT_SEED_USD, "created_at": stamp, "updated_at": stamp}


def get_account(user_id: int, db_path: str | None = None) -> dict:
    """경매 계좌(없으면 100만 원으로 만들어 돌려준다)."""
    uid = int(user_id)
    with _connection(db_path) as (conn, backend):
        account = _read_account(conn, backend, uid)
    if account:
        return account
    with _connection(db_path, write=True) as (conn, backend):
        account = ensure_account(conn, backend, uid)
    return account


def cash_column(currency: str | None) -> str:
    """통화 → 계좌의 현금 컬럼 이름."""
    return "cash_usd" if str(currency or "").strip().upper() == CURRENCY_USD else "cash_krw"


def set_cash(conn, backend: str, user_id: int, cash_krw: float) -> None:
    """트랜잭션 안에서 원화 지갑을 덮어쓴다(0원 미만은 막는다)."""
    value = max(0.0, round(float(cash_krw), 2))
    conn.execute(_sql(
        f"UPDATE {TABLE_ACCOUNTS} SET cash_krw = ?, updated_at = ? WHERE user_id = ?", backend),
        (value, _now(), int(user_id)))


def set_cash_usd(conn, backend: str, user_id: int, cash_usd: float) -> None:
    """트랜잭션 안에서 달러 지갑을 덮어쓴다($0 미만은 막는다)."""
    value = max(0.0, round(float(cash_usd), 2))
    conn.execute(_sql(
        f"UPDATE {TABLE_ACCOUNTS} SET cash_usd = ?, updated_at = ? WHERE user_id = ?", backend),
        (value, _now(), int(user_id)))


def set_wallet(conn, backend: str, user_id: int, currency: str, value: float) -> None:
    """통화에 맞는 지갑을 덮어쓴다."""
    if str(currency or "").strip().upper() == CURRENCY_USD:
        set_cash_usd(conn, backend, user_id, value)
    else:
        set_cash(conn, backend, user_id, value)


def all_accounts(db_path: str | None = None) -> list[dict]:
    """모든 경매 계좌 + 닉네임(관리자 여부) — 랭킹용. `paper_users`와 LEFT JOIN."""
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT a.user_id, a.initial_cash_krw, a.cash_krw, a.cash_usd,"
            f" u.nickname AS nickname, u.is_admin AS is_admin"
            f" FROM {TABLE_ACCOUNTS} a LEFT JOIN {paper_store.TABLE_USERS} u"
            " ON u.id = a.user_id ORDER BY a.user_id", backend)))
    out = []
    for row in rows:
        item = _normalize_account(row)
        item["nickname"] = str(row.get("nickname") or f"유저 {item['user_id']}")
        item["is_admin"] = bool(row.get("is_admin"))
        out.append(item)
    return out


# --- 라운드 -------------------------------------------------------------------

def _normalize_round(row: dict) -> dict:
    out = dict(row or {})
    out["id"] = int(out.get("id") or 0)
    out["shares"] = int(out.get("shares") or 0)
    out["start_price_krw"] = float(out.get("start_price_krw") or 0.0)
    out["top_price_krw"] = (float(out["top_price_krw"])
                            if out.get("top_price_krw") is not None else None)
    out["top_user_id"] = int(out["top_user_id"]) if out.get("top_user_id") else None
    out["winner_user_id"] = int(out["winner_user_id"]) if out.get("winner_user_id") else None
    out["winning_bid_krw"] = (float(out["winning_bid_krw"])
                              if out.get("winning_bid_krw") is not None else None)
    out["status"] = str(out.get("status") or ROUND_OPEN)
    out["market"] = str(out.get("market") or MARKET_KR).upper()
    out["currency"] = str(out.get("currency") or MARKET_CURRENCY.get(out["market"], CURRENCY_KRW)).upper()
    out["slot_index"] = int(out["slot_index"]) if out.get("slot_index") else None
    return out


def get_round(round_id: int, db_path: str | None = None) -> dict | None:
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT * FROM {TABLE_ROUNDS} WHERE id = ?", backend), (int(round_id),)))
    return _normalize_round(row) if row else None


def lock_round(conn, backend: str, round_id: int) -> dict | None:
    """트랜잭션 안에서 라운드 행을 잠그고 읽는다(Postgres는 행 잠금)."""
    query = f"SELECT * FROM {TABLE_ROUNDS} WHERE id = ?"
    if backend == "postgres":
        query += " FOR UPDATE"
    row = _row(conn.execute(_sql(query, backend), (int(round_id),)))
    return _normalize_round(row) if row else None


def latest_round(db_path: str | None = None) -> dict | None:
    """가장 최근 라운드(진행 중이면 그것). 화면의 '현재 경매' 카드가 쓴다."""
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT * FROM {TABLE_ROUNDS} ORDER BY id DESC LIMIT 1", backend)))
    return _normalize_round(row) if row else None


def open_rounds(db_path: str | None = None) -> list[dict]:
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_ROUNDS} WHERE status = ? ORDER BY id", backend),
            (ROUND_OPEN,)))
    return [_normalize_round(row) for row in rows]


def rounds_on(date_str: str, db_path: str | None = None) -> list[dict]:
    """그날 연 라운드 전체(마감 포함) — 슬롯 순서(1~3)로 돌려준다."""
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_ROUNDS} WHERE trade_date = ?"
            " ORDER BY COALESCE(slot_index, 99), id", backend),
            (str(date_str),)))
    return [_normalize_round(row) for row in rows]


def previous_rounds(date_str: str, db_path: str | None = None) -> list[dict]:
    """그날보다 앞선 가장 최근 거래일의 라운드 — '전날 출품 종목 제외'에 쓴다."""
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT trade_date FROM {TABLE_ROUNDS} WHERE trade_date < ?"
            " ORDER BY trade_date DESC LIMIT 1", backend), (str(date_str),)))
        if not row:
            return []
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_ROUNDS} WHERE trade_date = ? ORDER BY id", backend),
            (str(row.get("trade_date") or ""),)))
    return [_normalize_round(item) for item in rows]


def insert_round(conn, backend: str, *, trade_date: str, ticker: str, name: str,
                 shares: int, start_price_krw: float, opened_at: str, ends_at: str,
                 created_by: str, market: str = MARKET_KR,
                 currency: str = CURRENCY_KRW, slot_index: int | None = None) -> dict:
    """새 라운드 1건(경매 오픈) — 트랜잭션 안에서 부른다."""
    conn.execute(_sql(
        f"INSERT INTO {TABLE_ROUNDS} (trade_date, ticker, name, shares, start_price_krw,"
        " status, result, opened_at, ends_at, created_by, created_at, market, currency,"
        " slot_index) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", backend),
        (trade_date, ticker, name, int(shares), float(start_price_krw), ROUND_OPEN, "",
         opened_at, ends_at, created_by, _now(),
         str(market or MARKET_KR).upper(), str(currency or CURRENCY_KRW).upper(),
         int(slot_index) if slot_index else None))
    row = _row(conn.execute(_sql(
        f"SELECT * FROM {TABLE_ROUNDS} WHERE trade_date = ? ORDER BY id DESC LIMIT 1", backend),
        (trade_date,)))
    return _normalize_round(row or {})


def update_round(conn, backend: str, round_id: int, fields: dict) -> None:
    """라운드의 지정 필드만 갱신(정산·입찰 갱신용)."""
    payload = {k: v for k, v in (fields or {}).items()}
    if not payload:
        return
    assignments = _assignments(payload)
    conn.execute(_sql(f"UPDATE {TABLE_ROUNDS} SET {assignments} WHERE id = ?", backend),
                 (*payload.values(), int(round_id)))


# --- 입찰 ---------------------------------------------------------------------

def insert_bid(conn, backend: str, round_id: int, user_id: int, nickname: str,
               amount_krw: float) -> dict:
    conn.execute(_sql(
        f"INSERT INTO {TABLE_BIDS} (round_id, user_id, nickname, amount_krw, status, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)", backend),
        (int(round_id), int(user_id), nickname or "", float(amount_krw), BID_LEADING, _now()))
    row = _row(conn.execute(_sql(
        f"SELECT * FROM {TABLE_BIDS} WHERE round_id = ? ORDER BY id DESC LIMIT 1", backend),
        (int(round_id),)))
    return _normalize_bid(row or {})


def _normalize_bid(row: dict) -> dict:
    out = dict(row or {})
    out["id"] = int(out.get("id") or 0)
    out["round_id"] = int(out.get("round_id") or 0)
    out["user_id"] = int(out.get("user_id") or 0)
    out["amount_krw"] = float(out.get("amount_krw") or 0.0)
    return out


def leading_bid(conn, backend: str, round_id: int) -> dict | None:
    row = _row(conn.execute(_sql(
        f"SELECT * FROM {TABLE_BIDS} WHERE round_id = ? AND status = ?"
        " ORDER BY amount_krw DESC, id DESC LIMIT 1", backend), (int(round_id), BID_LEADING)))
    return _normalize_bid(row) if row else None


def latest_bid_of(conn, backend: str, round_id: int, user_id: int) -> dict | None:
    row = _row(conn.execute(_sql(
        f"SELECT * FROM {TABLE_BIDS} WHERE round_id = ? AND user_id = ?"
        " ORDER BY id DESC LIMIT 1", backend), (int(round_id), int(user_id))))
    return _normalize_bid(row) if row else None


def mark_bids_outbid(conn, backend: str, round_id: int, keep_bid_id: int) -> None:
    conn.execute(_sql(
        f"UPDATE {TABLE_BIDS} SET status = ? WHERE round_id = ? AND status = ? AND id <> ?",
        backend), (BID_OUTBID, int(round_id), BID_LEADING, int(keep_bid_id)))


def set_bid_status(conn, backend: str, bid_id: int, status: str) -> None:
    conn.execute(_sql(f"UPDATE {TABLE_BIDS} SET status = ? WHERE id = ?", backend),
                 (status, int(bid_id)))


def list_bids(round_id: int, limit: int = 12, db_path: str | None = None) -> list[dict]:
    """최근 입찰 내역(최신 순) — 화면의 '입찰 히스토리'."""
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_BIDS} WHERE round_id = ? ORDER BY id DESC LIMIT ?", backend),
            (int(round_id), int(limit))))
    return [_normalize_bid(row) for row in rows]


def round_bid_stats_for(round_id: int, db_path: str | None = None) -> dict:
    """라운드의 전체 입찰 건수·참가자 수 — 화면에 보이는 최근 12건과 별개로 정확한 값."""
    with _connection(db_path) as (conn, backend):
        return round_bid_stats(conn, backend, round_id)


def round_bid_stats(conn, backend: str, round_id: int) -> dict:
    row = _row(conn.execute(_sql(
        f"SELECT COUNT(*) AS n, COUNT(DISTINCT user_id) AS people FROM {TABLE_BIDS}"
        " WHERE round_id = ?", backend), (int(round_id),)))
    data = row or {}
    return {"bid_count": int(data.get("n") or 0), "bidders": int(data.get("people") or 0)}


# --- 보유 주식 ----------------------------------------------------------------

def _normalize_position(row: dict) -> dict:
    out = dict(row or {})
    out["user_id"] = int(out.get("user_id") or 0)
    out["shares"] = int(out.get("shares") or 0)
    out["avg_price_krw"] = float(out.get("avg_price_krw") or 0.0)
    out["cost_krw"] = float(out.get("cost_krw") or 0.0)
    out["market"] = str(out.get("market") or MARKET_KR).upper()
    out["currency"] = str(out.get("currency")
                          or MARKET_CURRENCY.get(out["market"], CURRENCY_KRW)).upper()
    return out


def list_positions(user_id: int, db_path: str | None = None) -> list[dict]:
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_POSITIONS} WHERE user_id = ? ORDER BY id", backend),
            (int(user_id),)))
    return [_normalize_position(row) for row in rows]


def all_positions(db_path: str | None = None) -> list[dict]:
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_POSITIONS} ORDER BY user_id, id", backend)))
    return [_normalize_position(row) for row in rows]


def get_position(conn, backend: str, user_id: int, ticker: str) -> dict | None:
    row = _row(conn.execute(_sql(
        f"SELECT * FROM {TABLE_POSITIONS} WHERE user_id = ? AND ticker = ?", backend),
        (int(user_id), str(ticker).upper())))
    return _normalize_position(row) if row else None


def add_position(conn, backend: str, user_id: int, ticker: str, name: str,
                 shares: int, cost_krw: float, market: str = MARKET_KR,
                 currency: str = CURRENCY_KRW) -> dict:
    """낙찰분을 보유 목록에 더한다(이미 있으면 수량·원가를 합치고 평단가를 다시 계산).

    `cost_krw`는 그 종목 통화(국장 원, 미장 달러) 단위의 매입 금액이다.
    """
    uid = int(user_id)
    sym = str(ticker).upper()
    shares = int(shares)
    cost_krw = float(cost_krw)
    market = str(market or MARKET_KR).upper()
    currency = str(currency or MARKET_CURRENCY.get(market, CURRENCY_KRW)).upper()
    if shares <= 0 or cost_krw <= 0:
        raise ValueError("invalid_position")
    existing = get_position(conn, backend, uid, sym)
    stamp = _now()
    if existing:
        total_shares = existing["shares"] + shares
        total_cost = existing["cost_krw"] + cost_krw
        avg = total_cost / total_shares if total_shares else 0.0
        conn.execute(_sql(
            f"UPDATE {TABLE_POSITIONS} SET shares = ?, avg_price_krw = ?, cost_krw = ?,"
            " name = ?, market = ?, currency = ?, updated_at = ?"
            " WHERE user_id = ? AND ticker = ?", backend),
            (total_shares, avg, total_cost, name or existing.get("name") or "",
             market or existing.get("market") or MARKET_KR,
             currency or existing.get("currency") or CURRENCY_KRW, stamp, uid, sym))
    else:
        conn.execute(_sql(
            f"INSERT INTO {TABLE_POSITIONS} (user_id, ticker, name, shares, avg_price_krw,"
            " cost_krw, opened_at, updated_at, market, currency)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", backend),
            (uid, sym, name or "", shares, cost_krw / shares, cost_krw, stamp, stamp,
             market, currency))
    return get_position(conn, backend, uid, sym) or {}


def reduce_position(conn, backend: str, user_id: int, ticker: str,
                    shares: int) -> dict | None:
    """보유 수량을 줄인다(0이면 행 삭제). 남은 포지션을 돌려준다(전량 매도면 None)."""
    uid = int(user_id)
    sym = str(ticker).upper()
    existing = get_position(conn, backend, uid, sym)
    if not existing:
        return None
    remaining = existing["shares"] - int(shares)
    if remaining <= 0:
        conn.execute(_sql(
            f"DELETE FROM {TABLE_POSITIONS} WHERE user_id = ? AND ticker = ?", backend),
            (uid, sym))
        return None
    cost_left = round(existing["cost_krw"] * remaining / existing["shares"], 2)
    conn.execute(_sql(
        f"UPDATE {TABLE_POSITIONS} SET shares = ?, cost_krw = ?, updated_at = ?"
        " WHERE user_id = ? AND ticker = ?", backend),
        (remaining, cost_left, _now(), uid, sym))
    return get_position(conn, backend, uid, sym)


# --- 체결(거래 내역) ----------------------------------------------------------

def _normalize_trade(row: dict) -> dict:
    out = dict(row or {})
    out["user_id"] = int(out.get("user_id") or 0)
    out["round_id"] = int(out["round_id"]) if out.get("round_id") else None
    out["shares"] = int(out.get("shares") or 0)
    out["price_krw"] = float(out.get("price_krw") or 0.0)
    out["amount_krw"] = float(out.get("amount_krw") or 0.0)
    out["fee_krw"] = float(out.get("fee_krw") or 0.0)
    out["tax_krw"] = float(out.get("tax_krw") or 0.0)
    out["realized_pnl_krw"] = (float(out["realized_pnl_krw"])
                               if out.get("realized_pnl_krw") is not None else None)
    out["currency"] = str(out.get("currency") or CURRENCY_KRW).upper()
    out["fx_rate"] = float(out["fx_rate"]) if out.get("fx_rate") else None
    return out


def insert_trade(conn, backend: str, *, user_id: int, round_id: int | None, ticker: str,
                 name: str, side: str, shares: int, price_krw: float, amount_krw: float,
                 fee_krw: float = 0.0, tax_krw: float = 0.0,
                 realized_pnl_krw: float | None = None, note: str = "",
                 currency: str = CURRENCY_KRW, fx_rate: float | None = None) -> dict:
    conn.execute(_sql(
        f"INSERT INTO {TABLE_TRADES} (user_id, round_id, ticker, name, side, shares, price_krw,"
        " amount_krw, fee_krw, tax_krw, realized_pnl_krw, note, created_at, currency, fx_rate)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", backend),
        (int(user_id), round_id, str(ticker).upper(), name or "", side, int(shares),
         float(price_krw), float(amount_krw), float(fee_krw), float(tax_krw),
         realized_pnl_krw, note or "", _now(),
         str(currency or CURRENCY_KRW).upper(), fx_rate))
    row = _row(conn.execute(_sql(
        f"SELECT * FROM {TABLE_TRADES} WHERE user_id = ? ORDER BY id DESC LIMIT 1", backend),
        (int(user_id),)))
    return _normalize_trade(row or {})


def list_trades(user_id: int, limit: int = 30, db_path: str | None = None) -> list[dict]:
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_TRADES} WHERE user_id = ? ORDER BY id DESC LIMIT ?", backend),
            (int(user_id), int(limit))))
    return [_normalize_trade(row) for row in rows]


# --- 환전 이력 -----------------------------------------------------------------

def _normalize_exchange(row: dict) -> dict:
    out = dict(row or {})
    out["id"] = int(out.get("id") or 0)
    out["user_id"] = int(out.get("user_id") or 0)
    out["amount_from"] = float(out.get("amount_from") or 0.0)
    out["amount_to"] = float(out.get("amount_to") or 0.0)
    out["rate"] = float(out.get("rate") or 0.0)
    out["fee"] = float(out.get("fee") or 0.0)
    out["direction"] = str(out.get("direction") or "")
    out["from_currency"] = str(out.get("from_currency") or CURRENCY_KRW).upper()
    out["to_currency"] = str(out.get("to_currency") or CURRENCY_USD).upper()
    return out


def insert_exchange(conn, backend: str, *, user_id: int, direction: str,
                    amount_from: float, amount_to: float, rate: float, fee: float,
                    from_currency: str, to_currency: str) -> dict:
    conn.execute(_sql(
        f"INSERT INTO {TABLE_EXCHANGES} (user_id, direction, amount_from, amount_to, rate,"
        " fee, from_currency, to_currency, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", backend),
        (int(user_id), direction, float(amount_from), float(amount_to), float(rate),
         float(fee), str(from_currency).upper(), str(to_currency).upper(), _now()))
    row = _row(conn.execute(_sql(
        f"SELECT * FROM {TABLE_EXCHANGES} WHERE user_id = ? ORDER BY id DESC LIMIT 1", backend),
        (int(user_id),)))
    return _normalize_exchange(row or {})


def list_exchanges(user_id: int, limit: int = 20, db_path: str | None = None) -> list[dict]:
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_EXCHANGES} WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            backend), (int(user_id), int(limit))))
    return [_normalize_exchange(row) for row in rows]


# --- 초기화 -------------------------------------------------------------------

def reset_user(user_id: int, db_path: str | None = None) -> dict:
    """(관리자용) 한 유저의 경매 기록을 지우고 100만 원 · $0으로 다시 시작한다.

    보유·체결·입찰·환전을 지운다. 진행 중인 라운드에서 그 유저가 최고가 입찰자였다면
    라운드의 최고가도 비운다(예치금은 계좌를 새로 만들면서 사라진다).
    """
    uid = int(user_id)
    with _connection(db_path, write=True) as (conn, backend):
        conn.execute(_sql(f"DELETE FROM {TABLE_POSITIONS} WHERE user_id = ?", backend), (uid,))
        conn.execute(_sql(f"DELETE FROM {TABLE_TRADES} WHERE user_id = ?", backend), (uid,))
        conn.execute(_sql(f"DELETE FROM {TABLE_BIDS} WHERE user_id = ?", backend), (uid,))
        conn.execute(_sql(f"DELETE FROM {TABLE_EXCHANGES} WHERE user_id = ?", backend), (uid,))
        conn.execute(_sql(f"DELETE FROM {TABLE_ACCOUNTS} WHERE user_id = ?", backend), (uid,))
        stamp = _now()
        conn.execute(_sql(
            f"INSERT INTO {TABLE_ACCOUNTS} (user_id, initial_cash_krw, cash_krw, cash_usd,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)", backend),
            (uid, DEFAULT_SEED_KRW, DEFAULT_SEED_KRW, DEFAULT_SEED_USD, stamp, stamp))
        conn.execute(_sql(
            f"UPDATE {TABLE_ROUNDS} SET top_price_krw = NULL, top_user_id = NULL,"
            " top_nickname = '' WHERE status = ? AND top_user_id = ?", backend),
            (ROUND_OPEN, uid))
    return get_account(uid, db_path)


def delete_user(user_id: int, db_path: str | None = None) -> dict:
    """(계정 삭제 시) 한 유저의 경매 기록을 모두 지운다 — 모의투자 계정 삭제와 함께 부른다.

    지운 유저가 진행 중인 라운드의 최고가 입찰자였다면 라운드의 최고가를 비운다(예치금은 계좌와
    함께 사라지므로, 남은 사람들이 다시 그 금액부터 입찰할 수 있게 한다).
    """
    uid = int(user_id)
    with _connection(db_path, write=True) as (conn, backend):
        conn.execute(_sql(f"DELETE FROM {TABLE_BIDS} WHERE user_id = ?", backend), (uid,))
        conn.execute(_sql(f"DELETE FROM {TABLE_TRADES} WHERE user_id = ?", backend), (uid,))
        conn.execute(_sql(f"DELETE FROM {TABLE_POSITIONS} WHERE user_id = ?", backend), (uid,))
        conn.execute(_sql(f"DELETE FROM {TABLE_EXCHANGES} WHERE user_id = ?", backend), (uid,))
        conn.execute(_sql(f"DELETE FROM {TABLE_ACCOUNTS} WHERE user_id = ?", backend), (uid,))
        conn.execute(_sql(
            f"UPDATE {TABLE_ROUNDS} SET top_price_krw = NULL, top_user_id = NULL,"
            " top_nickname = '' WHERE status = ? AND top_user_id = ?", backend),
            (ROUND_OPEN, uid))
    return {"ok": True, "user_id": uid}


def reset_all(db_path: str | None = None) -> dict:
    """(테스트용) 경매 테이블을 모두 비운다 — 모의투자 데이터는 건드리지 않는다."""
    with _connection(db_path, write=True) as (conn, backend):
        for table in (TABLE_BIDS, TABLE_TRADES, TABLE_POSITIONS, TABLE_EXCHANGES,
                      TABLE_ROUNDS, TABLE_ACCOUNTS):
            conn.execute(f"DELETE FROM {table}")
    return {"ok": True}


def reset_game(db_path: str | None = None) -> dict:
    """(관리자) **경매 게임 데이터만** 처음 상태로 되돌린다.

    - 모든 유저의 경매 계좌를 시드(원화 100만 원 · 달러 $0)로 되돌린다.
    - 라운드·입찰·보유·체결·환전 이력을 지운다.
    - `auction_settings`(오픈·마감 시각)는 그대로 둔다.
    - 모의투자 계좌(`paper_*`)·유저 계정·성적표는 절대 건드리지 않는다.
    """
    deleted: dict[str, int] = {}
    with _connection(db_path, write=True) as (conn, backend):
        for table in (TABLE_BIDS, TABLE_TRADES, TABLE_POSITIONS, TABLE_EXCHANGES,
                      TABLE_ROUNDS):
            row = _row(conn.execute(f"SELECT COUNT(*) AS n FROM {table}"))
            deleted[table] = int((row or {}).get("n") or 0)
            conn.execute(f"DELETE FROM {table}")
        account_row = _row(conn.execute(f"SELECT COUNT(*) AS n FROM {TABLE_ACCOUNTS}"))
        accounts = int((account_row or {}).get("n") or 0)
        stamp = _now()
        conn.execute(_sql(
            f"UPDATE {TABLE_ACCOUNTS} SET initial_cash_krw = ?, cash_krw = ?, cash_usd = ?,"
            " updated_at = ?", backend), (DEFAULT_SEED_KRW, DEFAULT_SEED_KRW,
                                         DEFAULT_SEED_USD, stamp))
    logger.info("경매 게임 전체 초기화: 계좌 %d개 시드 복원, 삭제 %s", accounts, deleted)
    return {"ok": True, "accounts": accounts, "deleted": deleted,
            "seed_krw": DEFAULT_SEED_KRW, "seed_usd": DEFAULT_SEED_USD,
            "settings": settings(db_path)}


def snapshot(user_id: int, db_path: str | None = None) -> dict:
    """경매 화면이 한 번에 쓰는 읽기 묶음 — **연결 한 번**으로 계좌·보유·체결·라운드(오늘 3개)·
    입찰·설정·랭킹 원본(모든 계좌·보유)·환전 이력을 읽는다.

    원격 PostgreSQL(Neon)에서는 연결 하나가 1~2초라, 화면 하나에 연결을 열 개 열면 10초가
    넘게 걸렸다. 상태 조회는 이 함수 하나로 끝내고, 시세 계산·순위는 호출부(`auction.state`)가 한다.
    """
    uid = int(user_id)
    with _connection(db_path) as (conn, backend):
        account = _read_account(conn, backend, uid)
        positions = [_normalize_position(row) for row in _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_POSITIONS} WHERE user_id = ? ORDER BY id", backend), (uid,)))]
        trades = [_normalize_trade(row) for row in _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_TRADES} WHERE user_id = ? ORDER BY id DESC LIMIT ?", backend),
            (uid, 24)))]
        exchanges = [_normalize_exchange(row) for row in _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_EXCHANGES} WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            backend), (uid, 10)))]
        date_row = _row(conn.execute(_sql(
            f"SELECT MAX(trade_date) AS d FROM {TABLE_ROUNDS}", backend)))
        trade_date = str((date_row or {}).get("d") or "")
        rounds: list[dict] = []
        if trade_date:
            for round_row in _rows(conn.execute(_sql(
                    f"SELECT * FROM {TABLE_ROUNDS} WHERE trade_date = ?"
                    " ORDER BY COALESCE(slot_index, 99), id", backend), (trade_date,))):
                item = _normalize_round(round_row)
                item["bids"] = [_normalize_bid(row) for row in _rows(conn.execute(_sql(
                    f"SELECT * FROM {TABLE_BIDS} WHERE round_id = ? ORDER BY id DESC LIMIT ?",
                    backend), (item["id"], 8)))]
                item["bid_stats"] = round_bid_stats(conn, backend, item["id"])
                rounds.append(item)
        values: dict[str, str] = {}
        for item in _rows(conn.execute(_sql(f"SELECT key, value FROM {TABLE_SETTINGS}", backend))):
            values[str(item.get("key") or "")] = str(item.get("value") or "")
        account_rows = _rows(conn.execute(_sql(
            f"SELECT a.user_id, a.initial_cash_krw, a.cash_krw, a.cash_usd,"
            f" u.nickname AS nickname, u.is_admin AS is_admin"
            f" FROM {TABLE_ACCOUNTS} a LEFT JOIN {paper_store.TABLE_USERS} u"
            " ON u.id = a.user_id ORDER BY a.user_id", backend)))
        position_rows = [_normalize_position(item) for item in _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_POSITIONS} ORDER BY user_id, id", backend)))]
    accounts: list[dict] = []
    for item in account_rows:
        account_row = _normalize_account(item)
        account_row["nickname"] = str(item.get("nickname") or f"유저 {account_row['user_id']}")
        account_row["is_admin"] = bool(item.get("is_admin"))
        accounts.append(account_row)
    return {
        "account": account,
        "positions": positions,
        "trades": trades,
        "exchanges": exchanges,
        "trade_date": trade_date,
        "rounds": rounds,
        "settings": {
            "open_time": values.get(SETTING_OPEN_TIME) or DEFAULT_OPEN_TIME,
            "close_time": values.get(SETTING_CLOSE_TIME) or DEFAULT_CLOSE_TIME,
        },
        "accounts": accounts,
        "all_positions": position_rows,
    }


def normalize_user_id(value: Any) -> int:
    """경매 API의 `user_id` 인자 정규화 — 1 이상의 정수만."""
    try:
        uid = int(value)
    except (TypeError, ValueError):
        raise ValueError("user_invalid") from None
    if uid <= 0:
        raise ValueError("user_invalid")
    return uid
