"""AI 모의투자(페이퍼 트레이딩) — 계좌·보유 포지션·체결·수익률 스냅샷 저장소.

설계 원칙
- **시장별로 완전히 분리된 두 계좌**: 미국(US) 계좌(`id=1`, `market_scope='US'`)와
  한국(KR) 계좌(`id=2`, `market_scope='KR'`). 현금·보유 종목·체결 내역·일별 수익률이
  `account_id`로 갈라져 **한쪽 매매가 다른 쪽 숫자를 절대 건드리지 않는다**. 두 계좌의
  수익률을 나란히 비교하는 것이 이 구조의 목적이다.
- **통화는 원화(KRW) 하나로 통일한다**: 각 계좌의 시드머니·현금·총 자산·수익률은 모두 `₩`다.
  미국 종목의 `avg_price`·`price`는 달러로 남기고(`currency="USD"`), 매수 시점의 USD/KRW
  환율(`fx_rate`)을 포지션에 함께 저장해 원화 원가(`cost_krw`)를 고정한다. 평가는 **현재
  환율**로 다시 계산한다 — 환율 변동도 수익률에 들어간다.
- **기존 성적표와 분리**: `history_store`의 `recommendations` 테이블은 그대로 두고,
  `paper_*` 테이블 네 개를 새로 만든다(`performance` 화면은 건드리지 않는다).
- **저장 백엔드는 성적표와 같은 규칙**: `DATABASE_URL`(PostgreSQL/Neon)이 있으면 그쪽에,
  없으면 SQLite(`HISTORY_DB_PATH`, 기본 `data/recommendations.db`)에 쓴다. 연결·정규화
  유틸은 `history_store`를 그대로 재사용해 두 저장소가 같은 DB 파일·같은 SSL 규칙을 쓴다.
- **현금은 절대 음수가 되지 않는다**: 매수 금액은 호출부(`paper_trading`)가 잔여 현금으로
  검증해 넘기지만, 저장 단계에서도 음수 현금을 막는다(`_guard_cash`).
- **기존 DB는 그대로 살린다**: 예전 단일 계좌 테이블에는 `account_id`가 없다. 기동 시
  `account_id`·`market_scope` 컬럼을 더하고, 이미 쌓인 계좌·체결·스냅샷은 **미국 계좌(1)**로
  옮긴다(지우지 않는다). 유니크 제약도 `(account_id, ticker)`·`(account_id, date)`로 바꾼다.
- 금액은 float(원, 소수점 반올림)로 저장한다. 화면 표시는 정수 원 단위로 반올림한다.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import history_store

logger = logging.getLogger("paper_store")

KST = timezone(timedelta(hours=9))

TABLE_ACCOUNT = "paper_account"
TABLE_POSITIONS = "paper_positions"
TABLE_TRADES = "paper_trades"
TABLE_EQUITY = "paper_equity_history"
TABLE_FCM_TOKENS = "paper_fcm_tokens"
TABLE_ASK_USAGE = "ask_daily_usage"   # 주식 질문 일일 사용량(일반 사용자 하루 1회)
TABLE_USERS = "paper_users"          # 닉네임 + PIN 사용자(paper_auth가 만든다)
TABLE_SETTINGS = "paper_settings"    # 서버 비밀값·알림 설정 보관(토큰 서명 키 등)
TABLE_GRANTS = "paper_admin_grants"  # 관리자가 지급한 시드 보너스 기록(누가·언제·얼마·메모)
TABLE_DIVIDENDS = "paper_dividends"  # 보유 종목 배당금 입금 기록 — (계좌, 종목, 배당락일)이 중복 방지 키
TABLE_RECS = "paper_recommendations"        # 오늘 AI 추천 체크리스트 — (계좌, 날짜, 방향, 종목) 단위
TABLE_APPROVALS = "paper_pending_approvals"  # Top 3 승인 대기 — 승인/건너뛰기 전까지 남는 후보
# 관리자가 계정을 지운 뒤, 새 유저 id가 지운 id를 다시 쓰지 않도록 남기는 표시.
DELETED_USER_SETTING = "paper_deleted_user_id"

# 시장별 계좌 — id가 곧 계좌이고, market_scope가 그 계좌의 시장이다.
# 기본 관리자 유저(user_id=1)의 계좌만 예전 id(1=US, 2=KR)를 그대로 쓴다.
# 지인 계정은 새 계좌 id(3, 4, …)를 받고 market_scope로 시장을 구분한다.
ACCOUNT_US = 1
ACCOUNT_KR = 2
DEFAULT_USER_ID = 1
DEFAULT_ADMIN_NICKNAME = "현우"
ACCOUNTS = (ACCOUNT_US, ACCOUNT_KR)
ACCOUNT_MARKETS = {ACCOUNT_US: "US", ACCOUNT_KR: "KR"}
MARKET_ACCOUNTS = {"US": ACCOUNT_US, "KR": ACCOUNT_KR}
ACCOUNT_LABELS = {"US": "🇺🇸 미국", "KR": "🇰🇷 한국"}
# 하위 호환: 계좌를 지정하지 않는 호출은 미국 계좌를 본다.
ACCOUNT_ID = ACCOUNT_US

# 기본 시드머니 — 계좌마다 원화 100만 원(미국·한국 각각 따로).
DEFAULT_INITIAL_CASH_KRW = 1_000_000.0
MIN_INITIAL_CASH_KRW = 10_000.0           # 1만 원 (2026-12-12 하향, 이전 10만 원)
MAX_INITIAL_CASH_KRW = 1_000_000_000.0    # 10억 원
# v2.19 — 모든 유저가 같은 조건에서 겨루도록 신규·일반 계좌의 시드는 **100만 원으로 고정**한다.
# 일반 유저는 `initial_cash_krw`를 바꿀 수 없고(403 `admin_only_seed`), 초기화도 관리자가 정해 둔
# 이 값으로만 돌아간다. 관리자만 계좌별로 올리거나 내릴 수 있다(관리자 페이지).
FIXED_SEED_KRW = DEFAULT_INITIAL_CASH_KRW
# 관리자 보너스 지급 한도 — 1천 원 ~ 10억 원(한 번에).
MIN_GRANT_KRW = 1_000.0
MAX_GRANT_KRW = MAX_INITIAL_CASH_KRW
# 월 정기 자동 시드 — 관리자가 계좌별로 켜 두면 서버가 매달 지급일부터 한 번 지급한다.
# 지급일은 달마다 있는 날로 제한한다(29~31일은 2월에 없으므로 28일까지).
MIN_AUTO_GRANT_DAY = 1
MAX_AUTO_GRANT_DAY = 28
AUTO_GRANT_MEMO = "월 정기 자동 시드"
# --- 실행 모드 · 안전장치 (v2.30) --------------------------------------------
# `auto`(기본, 기존과 같은 자동 체결) vs `top3_approval`(Top 3 추천 승인 뒤 체결).
EXECUTION_MODES = ("auto", "top3_approval")
DEFAULT_EXECUTION_MODE = "auto"
EXECUTION_MODE_LABELS = {
    "auto": "완전 자동",
    "top3_approval": "Top 3 추천 승인",
}
# 승인 모드에서 한 번에 대기시키는 최대 후보 수 — 'Top 3 추천'.
MAX_PENDING_APPROVALS = 3
# 추천 체크리스트·승인 대기에 남는 항목 상태.
RECOMMENDATION_STATUSES = ("pending", "auto_filled", "done", "skipped")
APPROVAL_STATUSES = ("pending", "approved", "skipped", "expired")
# 하루 최대 손실 한도(%) — 0이면 미사용, 50%를 넘는 값은 받지 않는다.
MAX_DAILY_LOSS_LIMIT_PCT = 50.0

# 알림 설정(유저별) — `paper_settings`에 JSON으로 보관한다.
PUSH_PREFS_SETTING = "paper_push_prefs"
# 매수·매도 가격 안내("~를 ~ 가격에 매수/매도하세요") 알림 기본값 — 사용자가 끄기 전까지 보낸다.
DEFAULT_PRICE_ALERT = True

MARKETS = ("ALL", "US", "KR")
DEFAULT_MARKETS = "US"

STRATEGIES = ("auto", "momentum", "value", "oversold", "balanced")
# v2.35 — 신규 계좌 기본 전략은 장세에 맞춰 자동으로 바뀌는 `auto`(자동(장세 맞춤))다.
# 기존 `balanced`·`momentum`·`value`·`oversold` 는 수동 고정용으로 그대로 남긴다.
DEFAULT_STRATEGY = "auto"
# AI 매수/매도 모드 4분할(v2.18) — 둘 다 / 매수만 / 매도만 / 끄기.
# `auto_mode == "off"`는 예전 `auto_enabled == False`와 같은 뜻이고, 나머지 셋은 자동 실행이 켜진 상태다.
AUTO_MODES = ("both", "buy_only", "sell_only", "off")
DEFAULT_AUTO_MODE = "both"
AUTO_MODE_LABELS = {
    "both": "AI 전체(매수·매도)",
    "buy_only": "매수만",
    "sell_only": "매도만",
    "off": "끄기",
}
# 계좌별 맞춤 AI 전략(custom_prompt) 최대 길이 — 차트 전략을 길게 적을 수 있게 1,500자.
MAX_CUSTOM_PROMPT = int(os.environ.get("PAPER_MAX_CUSTOM_PROMPT", "1500"))
# 매수 규칙·매도 규칙(buy_prompt·sell_prompt)은 한 칸씩 짧게 쓴다 — 각 1,000자.
MAX_AI_RULE_PROMPT = int(os.environ.get("PAPER_MAX_AI_RULE_PROMPT", "1000"))
STRATEGY_LABELS = {
    "auto": "자동(장세 맞춤)",
    "momentum": "모멘텀(상승 추세)",
    "value": "가치(저PER)",
    "oversold": "과매도 반등",
    "balanced": "균형",
}

_SQLITE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE_ACCOUNT} (
    id               INTEGER PRIMARY KEY,
    user_id          INTEGER NOT NULL DEFAULT 1,
    market_scope     TEXT    NOT NULL DEFAULT 'US',
    initial_cash_krw REAL    NOT NULL,
    cash_krw         REAL    NOT NULL,
    markets          TEXT    NOT NULL DEFAULT 'US',
    strategy         TEXT    NOT NULL DEFAULT 'auto',
    custom_prompt    TEXT    NOT NULL DEFAULT '',
    auto_mode        TEXT    NOT NULL DEFAULT 'both',
    buy_prompt       TEXT    NOT NULL DEFAULT '',
    sell_prompt      TEXT    NOT NULL DEFAULT '',
    auto_enabled     INTEGER NOT NULL DEFAULT 1,
    last_run_date    TEXT,
    last_run_us_date TEXT,
    last_run_kr_date TEXT,
    allow_min_one_share INTEGER NOT NULL DEFAULT 0,
    allow_trade_edit    INTEGER NOT NULL DEFAULT 0,
    auto_grant_enabled  INTEGER NOT NULL DEFAULT 0,
    auto_grant_krw      REAL    NOT NULL DEFAULT 0,
    auto_grant_day      INTEGER NOT NULL DEFAULT 1,
    last_auto_grant_ym  TEXT,
    execution_mode      TEXT    NOT NULL DEFAULT 'auto',
    daily_loss_limit_pct REAL   NOT NULL DEFAULT 0,
    created_at       TEXT,
    updated_at       TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_POSITIONS} (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL DEFAULT 1,
    ticker     TEXT    NOT NULL,
    market     TEXT    NOT NULL,
    name       TEXT    NOT NULL DEFAULT '',
    currency   TEXT    NOT NULL DEFAULT 'USD',
    shares     REAL    NOT NULL,
    avg_price  REAL    NOT NULL,
    fx_rate    REAL    NOT NULL DEFAULT 1,
    cost_krw   REAL    NOT NULL,
    reason     TEXT    NOT NULL DEFAULT '',
    opened_at  TEXT,
    partial_tp_at TEXT,
    peak_pnl_pct REAL,
    dip_entry  INTEGER NOT NULL DEFAULT 0,
    UNIQUE(account_id, ticker)
);

CREATE TABLE IF NOT EXISTS {TABLE_TRADES} (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id        INTEGER NOT NULL DEFAULT 1,
    run_id            TEXT,
    trade_date        TEXT    NOT NULL,
    traded_at         TEXT    NOT NULL,
    ticker            TEXT    NOT NULL,
    market            TEXT    NOT NULL,
    name              TEXT    NOT NULL DEFAULT '',
    side              TEXT    NOT NULL,
    shares            REAL    NOT NULL,
    price             REAL    NOT NULL,
    currency          TEXT    NOT NULL DEFAULT 'USD',
    fx_rate           REAL    NOT NULL DEFAULT 1,
    amount_krw        REAL    NOT NULL,
    fee_krw           REAL    NOT NULL DEFAULT 0,
    realized_pnl_krw  REAL,
    reason            TEXT    NOT NULL DEFAULT '',
    ai_source         TEXT    NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS {TABLE_EQUITY} (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id      INTEGER NOT NULL DEFAULT 1,
    date            TEXT    NOT NULL,
    total_value_krw REAL    NOT NULL,
    cash_krw        REAL    NOT NULL,
    stock_value_krw REAL    NOT NULL,
    return_pct      REAL,
    recorded_at     TEXT,
    UNIQUE(account_id, date)
);

CREATE TABLE IF NOT EXISTS {TABLE_FCM_TOKENS} (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL DEFAULT 1,
    platform   TEXT NOT NULL DEFAULT '',
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_ASK_USAGE} (
    day        TEXT    NOT NULL,
    usage_key  TEXT    NOT NULL,
    count      INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT,
    PRIMARY KEY (day, usage_key)
);

CREATE TABLE IF NOT EXISTS {TABLE_GRANTS} (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          INTEGER NOT NULL,
    account_id       INTEGER NOT NULL,
    market           TEXT    NOT NULL DEFAULT 'US',
    amount_krw       REAL    NOT NULL,
    cash_krw         REAL    NOT NULL,
    initial_cash_krw REAL    NOT NULL,
    memo             TEXT    NOT NULL DEFAULT '',
    admin_id         INTEGER,
    created_at       TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_DIVIDENDS} (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id       INTEGER NOT NULL DEFAULT 1,
    ticker           TEXT    NOT NULL,
    market           TEXT    NOT NULL DEFAULT 'US',
    name             TEXT    NOT NULL DEFAULT '',
    ex_date          TEXT    NOT NULL,
    currency         TEXT    NOT NULL DEFAULT 'USD',
    shares           REAL    NOT NULL,
    gross_per_share  REAL    NOT NULL,
    gross_krw        REAL    NOT NULL,
    tax_pct          REAL    NOT NULL DEFAULT 0,
    tax_krw          REAL    NOT NULL DEFAULT 0,
    net_krw          REAL    NOT NULL,
    fx_rate          REAL    NOT NULL DEFAULT 1,
    trade_id         INTEGER,
    paid_at          TEXT,
    UNIQUE(account_id, ticker, ex_date)
);

CREATE TABLE IF NOT EXISTS {TABLE_RECS} (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id   INTEGER NOT NULL DEFAULT 1,
    day          TEXT    NOT NULL,
    run_id       TEXT    NOT NULL DEFAULT '',
    side         TEXT    NOT NULL,
    ticker       TEXT    NOT NULL,
    market       TEXT    NOT NULL DEFAULT 'US',
    name         TEXT    NOT NULL DEFAULT '',
    currency     TEXT    NOT NULL DEFAULT 'USD',
    base_price   REAL    NOT NULL DEFAULT 0,
    guide_high   REAL    NOT NULL DEFAULT 0,
    guide_low    REAL    NOT NULL DEFAULT 0,
    reason       TEXT    NOT NULL DEFAULT '',
    ai_source    TEXT    NOT NULL DEFAULT '',
    amount_krw   REAL,
    shares       REAL,
    status       TEXT    NOT NULL DEFAULT 'pending',
    checked      INTEGER NOT NULL DEFAULT 0,
    actual_price REAL,
    trade_id     INTEGER,
    note         TEXT    NOT NULL DEFAULT '',
    created_at   TEXT,
    updated_at   TEXT,
    UNIQUE(account_id, day, side, ticker)
);

CREATE TABLE IF NOT EXISTS {TABLE_APPROVALS} (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id  INTEGER NOT NULL DEFAULT 1,
    user_id     INTEGER NOT NULL DEFAULT 1,
    day         TEXT    NOT NULL,
    run_id      TEXT    NOT NULL DEFAULT '',
    side        TEXT    NOT NULL,
    ticker      TEXT    NOT NULL,
    market      TEXT    NOT NULL DEFAULT 'US',
    name        TEXT    NOT NULL DEFAULT '',
    currency    TEXT    NOT NULL DEFAULT 'USD',
    base_price  REAL    NOT NULL DEFAULT 0,
    shares      REAL,
    amount_krw  REAL,
    fraction    REAL    NOT NULL DEFAULT 1,
    reason      TEXT    NOT NULL DEFAULT '',
    ai_source   TEXT    NOT NULL DEFAULT '',
    status      TEXT    NOT NULL DEFAULT 'pending',
    trade_id    INTEGER,
    decided_at  TEXT,
    created_at  TEXT,
    updated_at  TEXT
);
CREATE INDEX IF NOT EXISTS paper_pending_approvals_account
    ON {TABLE_APPROVALS} (account_id, status);
"""

# PostgreSQL: AUTOINCREMENT 대신 SERIAL, REAL 대신 DOUBLE PRECISION.
_PG_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE_ACCOUNT} (
    id               INTEGER PRIMARY KEY,
    user_id          INTEGER NOT NULL DEFAULT 1,
    market_scope     TEXT    NOT NULL DEFAULT 'US',
    initial_cash_krw DOUBLE PRECISION NOT NULL,
    cash_krw         DOUBLE PRECISION NOT NULL,
    markets          TEXT    NOT NULL DEFAULT 'US',
    strategy         TEXT    NOT NULL DEFAULT 'auto',
    custom_prompt    TEXT    NOT NULL DEFAULT '',
    auto_mode        TEXT    NOT NULL DEFAULT 'both',
    buy_prompt       TEXT    NOT NULL DEFAULT '',
    sell_prompt      TEXT    NOT NULL DEFAULT '',
    auto_enabled     INTEGER NOT NULL DEFAULT 1,
    last_run_date    TEXT,
    last_run_us_date TEXT,
    last_run_kr_date TEXT,
    allow_min_one_share INTEGER NOT NULL DEFAULT 0,
    allow_trade_edit    INTEGER NOT NULL DEFAULT 0,
    auto_grant_enabled  INTEGER NOT NULL DEFAULT 0,
    auto_grant_krw      REAL    NOT NULL DEFAULT 0,
    auto_grant_day      INTEGER NOT NULL DEFAULT 1,
    last_auto_grant_ym  TEXT,
    execution_mode      TEXT    NOT NULL DEFAULT 'auto',
    daily_loss_limit_pct DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at       TEXT,
    updated_at       TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_POSITIONS} (
    id         SERIAL PRIMARY KEY,
    account_id INTEGER NOT NULL DEFAULT 1,
    ticker     TEXT    NOT NULL,
    market     TEXT    NOT NULL,
    name       TEXT    NOT NULL DEFAULT '',
    currency   TEXT    NOT NULL DEFAULT 'USD',
    shares     DOUBLE PRECISION NOT NULL,
    avg_price  DOUBLE PRECISION NOT NULL,
    fx_rate    DOUBLE PRECISION NOT NULL DEFAULT 1,
    cost_krw   DOUBLE PRECISION NOT NULL,
    reason     TEXT    NOT NULL DEFAULT '',
    opened_at  TEXT,
    partial_tp_at TEXT,
    peak_pnl_pct DOUBLE PRECISION,
    dip_entry  INTEGER NOT NULL DEFAULT 0,
    UNIQUE(account_id, ticker)
);

CREATE TABLE IF NOT EXISTS {TABLE_TRADES} (
    id               SERIAL PRIMARY KEY,
    account_id       INTEGER NOT NULL DEFAULT 1,
    run_id           TEXT,
    trade_date       TEXT    NOT NULL,
    traded_at        TEXT    NOT NULL,
    ticker           TEXT    NOT NULL,
    market           TEXT    NOT NULL,
    name             TEXT    NOT NULL DEFAULT '',
    side             TEXT    NOT NULL,
    shares           DOUBLE PRECISION NOT NULL,
    price            DOUBLE PRECISION NOT NULL,
    currency         TEXT    NOT NULL DEFAULT 'USD',
    fx_rate          DOUBLE PRECISION NOT NULL DEFAULT 1,
    amount_krw       DOUBLE PRECISION NOT NULL,
    fee_krw          DOUBLE PRECISION NOT NULL DEFAULT 0,
    realized_pnl_krw DOUBLE PRECISION,
    reason           TEXT    NOT NULL DEFAULT '',
    ai_source        TEXT    NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS {TABLE_EQUITY} (
    id              SERIAL PRIMARY KEY,
    account_id      INTEGER NOT NULL DEFAULT 1,
    date            TEXT    NOT NULL,
    total_value_krw DOUBLE PRECISION NOT NULL,
    cash_krw        DOUBLE PRECISION NOT NULL,
    stock_value_krw DOUBLE PRECISION NOT NULL,
    return_pct      DOUBLE PRECISION,
    recorded_at     TEXT,
    UNIQUE(account_id, date)
);

CREATE TABLE IF NOT EXISTS {TABLE_FCM_TOKENS} (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL DEFAULT 1,
    platform   TEXT NOT NULL DEFAULT '',
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_ASK_USAGE} (
    day        TEXT    NOT NULL,
    usage_key  TEXT    NOT NULL,
    count      INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT,
    PRIMARY KEY (day, usage_key)
);

CREATE TABLE IF NOT EXISTS {TABLE_GRANTS} (
    id               SERIAL PRIMARY KEY,
    user_id          INTEGER NOT NULL,
    account_id       INTEGER NOT NULL,
    market           TEXT    NOT NULL DEFAULT 'US',
    amount_krw       DOUBLE PRECISION NOT NULL,
    cash_krw         DOUBLE PRECISION NOT NULL,
    initial_cash_krw DOUBLE PRECISION NOT NULL,
    memo             TEXT    NOT NULL DEFAULT '',
    admin_id         INTEGER,
    created_at       TEXT
);

CREATE TABLE IF NOT EXISTS {TABLE_DIVIDENDS} (
    id               SERIAL PRIMARY KEY,
    account_id       INTEGER NOT NULL DEFAULT 1,
    ticker           TEXT    NOT NULL,
    market           TEXT    NOT NULL DEFAULT 'US',
    name             TEXT    NOT NULL DEFAULT '',
    ex_date          TEXT    NOT NULL,
    currency         TEXT    NOT NULL DEFAULT 'USD',
    shares           DOUBLE PRECISION NOT NULL,
    gross_per_share  DOUBLE PRECISION NOT NULL,
    gross_krw        DOUBLE PRECISION NOT NULL,
    tax_pct          DOUBLE PRECISION NOT NULL DEFAULT 0,
    tax_krw          DOUBLE PRECISION NOT NULL DEFAULT 0,
    net_krw          DOUBLE PRECISION NOT NULL,
    fx_rate          DOUBLE PRECISION NOT NULL DEFAULT 1,
    trade_id         INTEGER,
    paid_at          TEXT,
    UNIQUE(account_id, ticker, ex_date)
);

CREATE TABLE IF NOT EXISTS {TABLE_RECS} (
    id           SERIAL PRIMARY KEY,
    account_id   INTEGER NOT NULL DEFAULT 1,
    day          TEXT    NOT NULL,
    run_id       TEXT    NOT NULL DEFAULT '',
    side         TEXT    NOT NULL,
    ticker       TEXT    NOT NULL,
    market       TEXT    NOT NULL DEFAULT 'US',
    name         TEXT    NOT NULL DEFAULT '',
    currency     TEXT    NOT NULL DEFAULT 'USD',
    base_price   DOUBLE PRECISION NOT NULL DEFAULT 0,
    guide_high   DOUBLE PRECISION NOT NULL DEFAULT 0,
    guide_low    DOUBLE PRECISION NOT NULL DEFAULT 0,
    reason       TEXT    NOT NULL DEFAULT '',
    ai_source    TEXT    NOT NULL DEFAULT '',
    amount_krw   DOUBLE PRECISION,
    shares       DOUBLE PRECISION,
    status       TEXT    NOT NULL DEFAULT 'pending',
    checked      INTEGER NOT NULL DEFAULT 0,
    actual_price DOUBLE PRECISION,
    trade_id     INTEGER,
    note         TEXT    NOT NULL DEFAULT '',
    created_at   TEXT,
    updated_at   TEXT,
    UNIQUE(account_id, day, side, ticker)
);

CREATE TABLE IF NOT EXISTS {TABLE_APPROVALS} (
    id          SERIAL PRIMARY KEY,
    account_id  INTEGER NOT NULL DEFAULT 1,
    user_id     INTEGER NOT NULL DEFAULT 1,
    day         TEXT    NOT NULL,
    run_id      TEXT    NOT NULL DEFAULT '',
    side        TEXT    NOT NULL,
    ticker      TEXT    NOT NULL,
    market      TEXT    NOT NULL DEFAULT 'US',
    name        TEXT    NOT NULL DEFAULT '',
    currency    TEXT    NOT NULL DEFAULT 'USD',
    base_price  DOUBLE PRECISION NOT NULL DEFAULT 0,
    shares      DOUBLE PRECISION,
    amount_krw  DOUBLE PRECISION,
    fraction    DOUBLE PRECISION NOT NULL DEFAULT 1,
    reason      TEXT    NOT NULL DEFAULT '',
    ai_source   TEXT    NOT NULL DEFAULT '',
    status      TEXT    NOT NULL DEFAULT 'pending',
    trade_id    INTEGER,
    decided_at  TEXT,
    created_at  TEXT,
    updated_at  TEXT
);
CREATE INDEX IF NOT EXISTS paper_pending_approvals_account
    ON {TABLE_APPROVALS} (account_id, status);
"""

_WRITE_LOCK = threading.Lock()
_PG_READY: set[str] = set()
_PG_LOCK = threading.Lock()
_SQLITE_READY: set[str] = set()
_SQLITE_LOCK = threading.Lock()


# --- 계좌 식별 ----------------------------------------------------------------


def normalize_account_id(value: Any = None) -> int:
    """`"US"`/`"KR"`/`"1"`/`1` → 계좌 id. 빈 값은 미국 계좌(1). 모르는 값은 `ValueError`.

    계좌 id는 이제 유저마다 다르다(기본 관리자 1·2, 지인 3·4 …). 1 이상의 정수는 그대로 쓴다.
    """
    if value is None or value == "":
        return ACCOUNT_US
    if isinstance(value, bool):
        raise ValueError("account_invalid")
    if isinstance(value, int):
        if value in ACCOUNT_MARKETS or value > 0:
            return value
        raise ValueError("account_invalid")
    token = str(value).strip().upper()
    if token in ("", "US", "1", "USA"):
        return ACCOUNT_US
    if token in ("KR", "2", "KOR"):
        return ACCOUNT_KR
    if token.isdigit() and int(token) > 0:
        return int(token)
    raise ValueError("account_invalid")


def account_market(account_id: Any = None) -> str:
    """계좌 id → 시장 코드(`"US"`/`"KR"`). 알 수 없는 id는 미국으로 본다(행의 market_scope가 우선)."""
    aid = normalize_account_id(account_id)
    return ACCOUNT_MARKETS.get(aid, "US")


def account_label(account_id: Any = None) -> str:
    """화면·푸시용 이름 — `"🇺🇸 미국"` / `"🇰🇷 한국"`."""
    return ACCOUNT_LABELS[account_market(account_id)]


# --- 연결 ---------------------------------------------------------------------


def storage_backend(db_path: str | None = None) -> str:
    """이번 호출이 쓰는 저장소: "postgres" 또는 "sqlite"(성적표와 같은 규칙)."""
    return history_store.storage_backend(db_path)


def database_label(db_path: str | None = None) -> str:
    """응답·로그에 남길 저장소 이름(자격 증명은 지운다)."""
    if storage_backend(db_path) == "postgres":
        return history_store.redact_database_url()
    return db_path or history_store.get_db_path()


def _ensure_pg_schema(conn, key: str) -> None:
    if key in _PG_READY:
        return
    with _PG_LOCK:
        if key in _PG_READY:
            return
        for statement in _split_statements(_PG_SCHEMA):
            conn.execute(statement)
        # 이미 돌고 있는 실서버 테이블에는 `CREATE TABLE IF NOT EXISTS`가 컬럼을 더하지 않는다.
        # 기존 계좌·체결은 지우지 않고 컬럼만 덧붙인다(예전 행은 0 = 수수료 미기록, 계좌는 미국).
        for table in (TABLE_POSITIONS, TABLE_TRADES, TABLE_EQUITY):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS account_id "
                         "INTEGER NOT NULL DEFAULT 1")
        conn.execute(f"ALTER TABLE {TABLE_TRADES} ADD COLUMN IF NOT EXISTS fee_krw "
                     "DOUBLE PRECISION NOT NULL DEFAULT 0")
        # 분할 익절을 한 포지션 표시(없던 시절 행은 NULL = 아직 안 함).
        conn.execute(f"ALTER TABLE {TABLE_POSITIONS} ADD COLUMN IF NOT EXISTS partial_tp_at TEXT")
        # 트레일링 스탑용 보유 중 최고 순수익률(없던 시절 행은 NULL = 아직 고점 기록 전).
        conn.execute(f"ALTER TABLE {TABLE_POSITIONS} ADD COLUMN IF NOT EXISTS peak_pnl_pct "
                     "DOUBLE PRECISION")
        # v2.34 — 하락장 과매도 저점매수로 들어온 포지션 표시(빠른 익절 +5% 대상).
        # 예전 행은 0(일반 매수)으로 남아 기존 +7% 분할 익절 규칙을 그대로 따른다.
        conn.execute(f"ALTER TABLE {TABLE_POSITIONS} ADD COLUMN IF NOT EXISTS dip_entry "
                     "INTEGER NOT NULL DEFAULT 0")
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS market_scope TEXT")
        # 계좌별 맞춤 AI 전략(친구끼리 전략 대결) — 기존 계좌는 빈 문자열.
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS custom_prompt "
                     "TEXT NOT NULL DEFAULT ''")
        # AI 매수/매도 모드 4분할 + 매수·매도 규칙 2칸(v2.18) — 기존 계좌는 'both'·빈 규칙.
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS auto_mode "
                     "TEXT NOT NULL DEFAULT 'both'")
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS buy_prompt "
                     "TEXT NOT NULL DEFAULT ''")
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS sell_prompt "
                     "TEXT NOT NULL DEFAULT ''")
        # v2.23 — 계정별 소액 1주 보정(allow_min_one_share) · 월 정기 자동 시드 4컬럼.
        # 기존 계좌는 모두 꺼진 상태(0·0)로 시작한다.
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS allow_min_one_share "
                     "INTEGER NOT NULL DEFAULT 0")
        # v2.25 — 관리자가 지정한 계정의 실제 체결가(매수가) 수정 허용. 기본은 꺼짐이다.
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS allow_trade_edit "
                     "INTEGER NOT NULL DEFAULT 0")
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS auto_grant_enabled "
                     "INTEGER NOT NULL DEFAULT 0")
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS auto_grant_krw "
                     "DOUBLE PRECISION NOT NULL DEFAULT 0")
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS auto_grant_day "
                     "INTEGER NOT NULL DEFAULT 1")
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS last_auto_grant_ym TEXT")
        # v2.30 — 실행 모드(완전 자동 / Top 3 추천 승인) · 하루 최대 손실 한도(%).
        # 기존 계좌는 모두 'auto'(기존과 같은 자동 체결) · 0(미사용)으로 시작한다.
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS execution_mode "
                     "TEXT NOT NULL DEFAULT 'auto'")
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS daily_loss_limit_pct "
                     "DOUBLE PRECISION NOT NULL DEFAULT 0")
        # 알림 설정(유저별) 표 — paper_auth가 만드는 표와 같은 모양(없으면 만들어 둔다).
        conn.execute(f"CREATE TABLE IF NOT EXISTS {TABLE_SETTINGS} ("
                     " key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
        # 예전에 자동 실행을 꺼 둔 계좌(auto_enabled=0)는 새 컬럼 기본값('both')이 아니라 'off'다.
        conn.execute(f"UPDATE {TABLE_ACCOUNT} SET auto_mode = 'off'"
                     " WHERE auto_enabled = 0 AND auto_mode = 'both'")
        conn.execute(f"UPDATE {TABLE_ACCOUNT} SET auto_enabled = 0 WHERE auto_mode = 'off'")
        conn.execute(f"UPDATE {TABLE_ACCOUNT} SET auto_enabled = 1"
                     " WHERE auto_mode IN ('both', 'buy_only', 'sell_only') AND auto_enabled = 0")
        # 닉네임·PIN 멀티 유저 — 기존 계좌·기기 토큰은 모두 기본 관리자(user 1) 소유로 둔다.
        conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN IF NOT EXISTS user_id "
                     "INTEGER NOT NULL DEFAULT 1")
        conn.execute(f"ALTER TABLE {TABLE_FCM_TOKENS} ADD COLUMN IF NOT EXISTS user_id "
                     "INTEGER NOT NULL DEFAULT 1")
        _pg_scope_accounts(conn)
        # 예전 단일 계좌 시절의 전역 유니크(ticker / date)를 계좌별 유니크로 바꾼다.
        _pg_drop_global_unique(conn, TABLE_POSITIONS, ("account_id", "ticker"))
        _pg_drop_global_unique(conn, TABLE_EQUITY, ("account_id", "date"))
        conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS paper_positions_account_ticker_key"
                     f" ON {TABLE_POSITIONS} (account_id, ticker)")
        conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS paper_equity_history_account_date_key"
                     f" ON {TABLE_EQUITY} (account_id, date)")
        conn.commit()
        _PG_READY.add(key)


def _pg_scope_accounts(conn) -> None:
    """계좌 행의 market_scope를 id로 채운다(1=US, 2=KR). `markets`도 그 계좌의 시장으로 맞춘다."""
    conn.execute(f"UPDATE {TABLE_ACCOUNT} SET market_scope = CASE WHEN id = 2 THEN 'KR' ELSE 'US' END"
                 " WHERE market_scope IS NULL OR market_scope = ''")
    conn.execute(f"UPDATE {TABLE_ACCOUNT} SET markets = market_scope"
                 " WHERE markets IS NULL OR markets = '' OR markets = 'ALL' OR markets <> market_scope")


def _pg_drop_global_unique(conn, table: str, keep: tuple[str, ...]) -> None:
    """`keep` 컬럼 조합이 아닌 UNIQUE 제약을 지운다(계좌가 섞이지 않게)."""
    try:
        rows = conn.execute(
            "SELECT conname, pg_get_constraintdef(oid) AS definition FROM pg_constraint"
            " WHERE conrelid = %s::regclass AND contype = 'u'", (table,)).fetchall() or []
    except Exception as exc:  # 권한·구버전 — 기본 이름으로만 시도한다
        logger.warning("유니크 제약 조회 실패(%s): %s", table, type(exc).__name__)
        rows = []
    for row in rows:
        try:
            data = dict(row)
        except (TypeError, ValueError):
            continue
        name = data.get("conname")
        definition = str(data.get("definition") or "")
        if not name or all(column in definition for column in keep):
            continue
        conn.execute(f'ALTER TABLE {table} DROP CONSTRAINT IF EXISTS "{name}"')
    # 기본 이름(구 스키마)도 확실히 지운다.
    fallback = f"{table}_ticker_key" if table == TABLE_POSITIONS else f"{table}_date_key"
    conn.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {fallback}")


def _ensure_sqlite_schema(conn, key: str) -> None:
    """SQLite 스키마 + 기존 파일용 컬럼/계좌 마이그레이션."""
    if key in _SQLITE_READY:
        return
    with _SQLITE_LOCK:
        if key in _SQLITE_READY:
            return
        conn.executescript(_SQLITE_SCHEMA)
        # 1) 수수료 컬럼(이미 있으면 그대로) — 계좌 테이블 재구성 전에 확인한다.
        columns = _sqlite_columns(conn, TABLE_TRADES)
        if "fee_krw" not in columns:
            conn.execute(f"ALTER TABLE {TABLE_TRADES} ADD COLUMN fee_krw REAL NOT NULL DEFAULT 0")
            conn.commit()
        # 2) 계좌 분리 마이그레이션 — 예전 행은 미국 계좌(1)로 옮긴다.
        if "account_id" not in _sqlite_columns(conn, TABLE_POSITIONS):
            _sqlite_split_accounts(conn)
            conn.commit()
        # 2-1) 분할 익절 표시 컬럼(계좌 분리 재구성 뒤에 확인한다).
        if "partial_tp_at" not in _sqlite_columns(conn, TABLE_POSITIONS):
            conn.execute(f"ALTER TABLE {TABLE_POSITIONS} ADD COLUMN partial_tp_at TEXT")
        # 2-2) 트레일링 스탑용 보유 중 최고 순수익률.
        if "peak_pnl_pct" not in _sqlite_columns(conn, TABLE_POSITIONS):
            conn.execute(f"ALTER TABLE {TABLE_POSITIONS} ADD COLUMN peak_pnl_pct REAL")
        # 2-3) v2.34 — 하락장 저점매수 포지션 표시(빠른 익절 +5% 대상). 기존 행은 0.
        if "dip_entry" not in _sqlite_columns(conn, TABLE_POSITIONS):
            conn.execute(f"ALTER TABLE {TABLE_POSITIONS}"
                         " ADD COLUMN dip_entry INTEGER NOT NULL DEFAULT 0")
        # 3) 계좌 테이블의 market_scope.
        account_columns = _sqlite_columns(conn, TABLE_ACCOUNT)
        if "market_scope" not in account_columns:
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN market_scope TEXT")
        # 4) 멀티 유저 — 기존 계좌·기기 토큰은 기본 관리자(user 1) 소유.
        if "user_id" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")
        if "user_id" not in _sqlite_columns(conn, TABLE_FCM_TOKENS):
            conn.execute(f"ALTER TABLE {TABLE_FCM_TOKENS} ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")
        # 5) 계좌별 맞춤 AI 전략 — 기존 계좌는 빈 문자열(기본 동작 그대로).
        if "custom_prompt" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN custom_prompt TEXT NOT NULL DEFAULT ''")
        # 6) AI 매수/매도 모드 4분할 + 매수·매도 규칙 2칸(v2.18).
        if "auto_mode" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN auto_mode TEXT NOT NULL DEFAULT 'both'")
            # 새 컬럼 기본값('both')이 예전에 꺼 둔 계좌를 켜 버리지 않게 auto_enabled를 따라간다.
            conn.execute(f"UPDATE {TABLE_ACCOUNT} SET auto_mode = 'off' WHERE auto_enabled = 0")
        if "buy_prompt" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN buy_prompt TEXT NOT NULL DEFAULT ''")
        if "sell_prompt" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN sell_prompt TEXT NOT NULL DEFAULT ''")
        # 7) v2.23 — 계정별 소액 1주 보정 · 월 정기 자동 시드(기존 계좌는 꺼진 상태).
        if "allow_min_one_share" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT}"
                         " ADD COLUMN allow_min_one_share INTEGER NOT NULL DEFAULT 0")
        # 7-1) v2.25 — 실제 체결가(매수가) 수정 허용(기존 계좌는 꺼진 상태).
        if "allow_trade_edit" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT}"
                         " ADD COLUMN allow_trade_edit INTEGER NOT NULL DEFAULT 0")
        if "auto_grant_enabled" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT}"
                         " ADD COLUMN auto_grant_enabled INTEGER NOT NULL DEFAULT 0")
        if "auto_grant_krw" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN auto_grant_krw REAL NOT NULL DEFAULT 0")
        if "auto_grant_day" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN auto_grant_day INTEGER NOT NULL DEFAULT 1")
        if "last_auto_grant_ym" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT} ADD COLUMN last_auto_grant_ym TEXT")
        # v2.30 — 실행 모드 · 하루 최대 손실 한도(%).
        if "execution_mode" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT}"
                         " ADD COLUMN execution_mode TEXT NOT NULL DEFAULT 'auto'")
        if "daily_loss_limit_pct" not in _sqlite_columns(conn, TABLE_ACCOUNT):
            conn.execute(f"ALTER TABLE {TABLE_ACCOUNT}"
                         " ADD COLUMN daily_loss_limit_pct REAL NOT NULL DEFAULT 0")
        conn.execute(f"CREATE TABLE IF NOT EXISTS {TABLE_SETTINGS}"
                     " (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)")
        conn.execute(f"UPDATE {TABLE_ACCOUNT} SET auto_mode = 'off'"
                     " WHERE auto_enabled = 0 AND auto_mode = 'both'")
        conn.execute(f"UPDATE {TABLE_ACCOUNT}"
                     " SET market_scope = CASE WHEN id = 2 THEN 'KR' ELSE 'US' END"
                     " WHERE market_scope IS NULL OR market_scope = ''")
        conn.execute(f"UPDATE {TABLE_ACCOUNT} SET markets = market_scope"
                     " WHERE markets IS NULL OR markets = '' OR markets = 'ALL'"
                     " OR markets <> market_scope")
        conn.commit()
        _SQLITE_READY.add(key)


def _sqlite_columns(conn, table: str) -> set[str]:
    columns: set[str] = set()
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall() or []
    except Exception:
        return columns
    for row in rows:
        try:
            columns.add(str(row[1]))
        except (IndexError, KeyError, TypeError):
            try:
                columns.add(str(dict(row).get("name")))
            except (TypeError, ValueError):
                pass
    return columns


# 계좌별 유니크로 다시 만드는 테이블(예전 스키마에는 account_id도, 계좌별 유니크도 없다).
_SQLITE_REBUILDS = {
    TABLE_POSITIONS: (
        """CREATE TABLE {tmp} (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL DEFAULT 1,
            ticker     TEXT    NOT NULL,
            market     TEXT    NOT NULL,
            name       TEXT    NOT NULL DEFAULT '',
            currency   TEXT    NOT NULL DEFAULT 'USD',
            shares     REAL    NOT NULL,
            avg_price  REAL    NOT NULL,
            fx_rate    REAL    NOT NULL DEFAULT 1,
            cost_krw   REAL    NOT NULL,
            reason     TEXT    NOT NULL DEFAULT '',
            opened_at  TEXT,
            partial_tp_at TEXT,
            peak_pnl_pct REAL,
            dip_entry  INTEGER NOT NULL DEFAULT 0,
            UNIQUE(account_id, ticker)
        )""",
        "id, ticker, market, name, currency, shares, avg_price, fx_rate, cost_krw, reason, opened_at",
    ),
    TABLE_TRADES: (
        """CREATE TABLE {tmp} (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id        INTEGER NOT NULL DEFAULT 1,
            run_id            TEXT,
            trade_date        TEXT    NOT NULL,
            traded_at         TEXT    NOT NULL,
            ticker            TEXT    NOT NULL,
            market            TEXT    NOT NULL,
            name              TEXT    NOT NULL DEFAULT '',
            side              TEXT    NOT NULL,
            shares            REAL    NOT NULL,
            price             REAL    NOT NULL,
            currency          TEXT    NOT NULL DEFAULT 'USD',
            fx_rate           REAL    NOT NULL DEFAULT 1,
            amount_krw        REAL    NOT NULL,
            fee_krw           REAL    NOT NULL DEFAULT 0,
            realized_pnl_krw  REAL,
            reason            TEXT    NOT NULL DEFAULT '',
            ai_source         TEXT    NOT NULL DEFAULT ''
        )""",
        "id, run_id, trade_date, traded_at, ticker, market, name, side, shares, price, currency,"
        " fx_rate, amount_krw, fee_krw, realized_pnl_krw, reason, ai_source",
    ),
    TABLE_EQUITY: (
        """CREATE TABLE {tmp} (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id      INTEGER NOT NULL DEFAULT 1,
            date            TEXT    NOT NULL,
            total_value_krw REAL    NOT NULL,
            cash_krw        REAL    NOT NULL,
            stock_value_krw REAL    NOT NULL,
            return_pct      REAL,
            recorded_at     TEXT,
            UNIQUE(account_id, date)
        )""",
        "id, date, total_value_krw, cash_krw, stock_value_krw, return_pct, recorded_at",
    ),
}


def _sqlite_split_accounts(conn) -> None:
    """`account_id`가 없던 테이블을 계좌별 유니크 스키마로 다시 만들고 기존 행은 계좌 1로."""
    for table, (create_sql, columns) in _SQLITE_REBUILDS.items():
        tmp = f"{table}_account_migration"
        conn.execute(f"DROP TABLE IF EXISTS {tmp}")
        conn.execute(create_sql.format(tmp=tmp))
        conn.execute(f"INSERT INTO {tmp} (account_id, {columns})"
                     f" SELECT 1, {columns} FROM {table}")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {tmp} RENAME TO {table}")
    logger.info("모의투자 DB를 시장별 계좌(US=1 · KR=2) 구조로 마이그레이션했습니다.")


def _split_statements(sql: str) -> list[str]:
    return [part.strip() for part in sql.split(";") if part.strip()]


@contextmanager
def _connection(db_path: str | None = None, write: bool = False):
    """(연결, 백엔드)을 내주는 짧은 연결. 쓰기는 프로세스 락으로 직렬화한다.

    `?"` 자리표시자를 PostgreSQL용 `%s`로 바꿔 쓰므로 호출부는 한 가지 SQL만 알면 된다.
    """
    if storage_backend(db_path) == "postgres":
        lock = _WRITE_LOCK if write else _NullLock()
        with lock:
            conn = history_store._pg_connect()
            try:
                _ensure_pg_schema(conn, history_store.database_url())
                yield conn, "postgres"
                if write:
                    conn.commit()
            except BaseException:
                if write:
                    try:
                        conn.rollback()
                    except Exception:  # 이미 끊긴 연결
                        pass
                raise
            finally:
                conn.close()
        return

    lock = _WRITE_LOCK if write else _NullLock()
    with lock:
        conn = history_store._connect(db_path)
        try:
            _ensure_sqlite_schema(conn, db_path or history_store.get_db_path())
            yield conn, "sqlite"
            if write:
                conn.commit()
        except BaseException:
            if write:
                try:
                    conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            conn.close()


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _sql(query: str, backend: str) -> str:
    return query.replace("?", "%s") if backend == "postgres" else query


# 컬럼명(식별자)은 값처럼 `?`로 바인딩할 수 없어 SQL 문자열에 그대로 들어간다. 지금은 모두
# 이 모듈이 만든 고정 dict의 키지만, 호출부가 늘거나 외부 dict가 섞이면 그 순간 SQL 주입이
# 된다. 값이 아닌 **이름**을 넣는 자리마다 형식을 검사해 그 문을 닫아 둔다.
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def _ident(name) -> str:
    """SQL 식별자(컬럼명) 하나를 검사해 돌려준다. 형식이 아니면 `ValueError`."""
    text = str(name)
    if not _IDENT_RE.match(text):
        raise ValueError(f"invalid_column:{text[:40]}")
    return text


def _columns(payload) -> str:
    """dict 키 → `col1, col2, ...`(각 이름을 `_ident`로 검사한다)."""
    return ", ".join(_ident(name) for name in payload)


def _assignments(payload) -> str:
    """dict 키 → `col1 = ?, col2 = ?`(각 이름을 `_ident`로 검사한다)."""
    return ", ".join(f"{_ident(name)} = ?" for name in payload)


def _rows(cursor) -> list[dict]:
    out = getattr(cursor, "fetchall", lambda: [])()
    return [dict(row) for row in out or []]


def _row(cursor) -> dict | None:
    getter = getattr(cursor, "fetchone", lambda: None)
    item = getter()
    return dict(item) if item else None


def _now() -> str:
    return history_store.kst_now().isoformat(timespec="seconds")


def kst_today_str() -> str:
    return history_store.kst_today().isoformat()


# --- 계좌 ---------------------------------------------------------------------


def _default_account(account_id: int = ACCOUNT_US, seed: float | None = None,
                     market: str | None = None, user_id: int = DEFAULT_USER_ID) -> dict:
    stamp = _now()
    aid = normalize_account_id(account_id)
    scope = (str(market or "").strip().upper()
             or ACCOUNT_MARKETS.get(aid) or "US")
    if scope not in ACCOUNT_MARKETS.values():
        scope = "US"
    cash = float(DEFAULT_INITIAL_CASH_KRW if seed is None else seed)
    return {
        "id": aid,
        "user_id": int(user_id or DEFAULT_USER_ID),
        "market_scope": scope,
        "initial_cash_krw": cash,
        "cash_krw": cash,
        "markets": scope,
        "strategy": DEFAULT_STRATEGY,
        "custom_prompt": "",
        "auto_mode": DEFAULT_AUTO_MODE,
        "buy_prompt": "",
        "sell_prompt": "",
        "auto_enabled": 1,
        "last_run_date": None,
        "last_run_us_date": None,
        "last_run_kr_date": None,
        "allow_min_one_share": 0,
        "allow_trade_edit": 0,
        "auto_grant_enabled": 0,
        "auto_grant_krw": 0.0,
        "auto_grant_day": 1,
        "last_auto_grant_ym": None,
        "execution_mode": DEFAULT_EXECUTION_MODE,
        "daily_loss_limit_pct": 0.0,
        "created_at": stamp,
        "updated_at": stamp,
    }


def get_account(account_id: Any = ACCOUNT_US, db_path: str | None = None,
                user_id: int | None = None, market: str | None = None) -> dict:
    """계좌 한 행(KST 기준). 없으면 그 계좌의 기본값(₩100만)으로 만들어 돌려준다."""
    aid = normalize_account_id(account_id)
    with _connection(db_path) as (conn, backend):
        cur = conn.execute(_sql(f"SELECT * FROM {TABLE_ACCOUNT} WHERE id = ?", backend), (aid,))
        account = _row(cur)
    if account:
        return _normalize_account(account)

    account = _default_account(aid, market=market, user_id=user_id or DEFAULT_USER_ID)
    with _connection(db_path, write=True) as (conn, backend):
        cur = conn.execute(_sql(f"SELECT id FROM {TABLE_ACCOUNT} WHERE id = ?", backend), (aid,))
        if _row(cur) is None:
            conn.execute(
                _sql(f"INSERT INTO {TABLE_ACCOUNT} (id, user_id, market_scope, initial_cash_krw,"
                     " cash_krw, markets, strategy, custom_prompt, auto_mode, buy_prompt,"
                     " sell_prompt, auto_enabled, last_run_date, last_run_us_date,"
                     " last_run_kr_date, allow_min_one_share, allow_trade_edit, auto_grant_enabled,"
                     " auto_grant_krw, auto_grant_day, last_auto_grant_ym,"
                     " created_at, updated_at)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     backend),
                (aid, account["user_id"], account["market_scope"], account["initial_cash_krw"],
                 account["cash_krw"], account["markets"], account["strategy"],
                 account.get("custom_prompt") or "", account.get("auto_mode") or DEFAULT_AUTO_MODE,
                 account.get("buy_prompt") or "", account.get("sell_prompt") or "",
                 account["auto_enabled"], None, None, None,
                 int(account.get("allow_min_one_share") or 0),
                 int(account.get("allow_trade_edit") or 0),
                 int(account.get("auto_grant_enabled") or 0),
                 float(account.get("auto_grant_krw") or 0.0),
                 int(account.get("auto_grant_day") or 1), None,
                 account["created_at"], account["updated_at"]),
            )
        cur = conn.execute(_sql(f"SELECT * FROM {TABLE_ACCOUNT} WHERE id = ?", backend), (aid,))
        stored = _row(cur)
    logger.info("모의투자 계좌 생성: %s · 시드 ₩%.0f", account["market_scope"],
                account["initial_cash_krw"])
    return _normalize_account(stored or account)


def _normalize_account(row: dict) -> dict:
    out = dict(row)
    aid = normalize_account_id(out.get("id"))
    scope = str(out.get("market_scope") or out.get("markets") or "").strip().upper()
    if scope not in ACCOUNT_MARKETS.values():
        scope = ACCOUNT_MARKETS.get(aid, "US")
    out["id"] = aid
    out["user_id"] = int(out.get("user_id") or DEFAULT_USER_ID)
    out["market_scope"] = scope
    out["markets"] = scope          # 계좌의 시장은 계좌가 정한다(설정으로 바뀌지 않는다).
    out["initial_cash_krw"] = float(out.get("initial_cash_krw") or DEFAULT_INITIAL_CASH_KRW)
    out["cash_krw"] = float(out.get("cash_krw") or 0.0)
    out["strategy"] = str(out.get("strategy") or DEFAULT_STRATEGY)
    if out["strategy"] not in STRATEGIES:
        out["strategy"] = DEFAULT_STRATEGY
    out["custom_prompt"] = str(out.get("custom_prompt") or "")[:MAX_CUSTOM_PROMPT]
    # AI 매수/매도 모드 — auto_mode가 진실이고, auto_enabled는 하위 호환이 된다('off' ↔ False).
    mode = normalize_auto_mode(out.get("auto_mode"), out.get("auto_enabled"))
    out["auto_mode"] = mode
    out["auto_mode_label"] = AUTO_MODE_LABELS[mode]
    out["auto_enabled"] = mode != "off"
    out["buy_prompt"] = clean_prompt(out.get("buy_prompt"))
    out["sell_prompt"] = clean_prompt(out.get("sell_prompt"))
    # v2.23 — 계정별 소액 1주 보정 · 월 정기 자동 시드.
    out["allow_min_one_share"] = bool(out.get("allow_min_one_share"))
    # v2.25 — 관리자가 켜 준 계정만 실제 체결가(매수가)를 고칠 수 있다.
    out["allow_trade_edit"] = bool(out.get("allow_trade_edit"))
    out["auto_grant_enabled"] = bool(out.get("auto_grant_enabled"))
    out["auto_grant_krw"] = float(out.get("auto_grant_krw") or 0.0)
    out["auto_grant_day"] = normalize_auto_grant_day(out.get("auto_grant_day"))
    out["last_auto_grant_ym"] = (str(out.get("last_auto_grant_ym") or "").strip()[:7] or None)
    # v2.30 — 실행 모드·하루 최대 손실 한도. 모르는 값은 안전한 기본값(auto·미사용)으로.
    mode = normalize_execution_mode(out.get("execution_mode"))
    out["execution_mode"] = mode
    out["execution_mode_label"] = EXECUTION_MODE_LABELS[mode]
    out["daily_loss_limit_pct"] = normalize_daily_loss_limit(out.get("daily_loss_limit_pct"))
    return out


def normalize_execution_mode(value: Any = None) -> str:
    """`auto` | `top3_approval` 정규화 — 모르는 값은 `auto`(기존과 같은 자동 체결)."""
    token = str(value or "").strip().lower().replace("-", "_")
    if token in ("top3_approval", "top3", "approval", "approve", "top_3_approval"):
        return "top3_approval"
    return DEFAULT_EXECUTION_MODE


def normalize_daily_loss_limit(value: Any = None) -> float:
    """하루 최대 손실 한도(%) — 0(미사용)~50%, 소수 둘째 자리. 이상한 값은 0."""
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(pct) or pct <= 0:
        return 0.0
    return round(min(pct, MAX_DAILY_LOSS_LIMIT_PCT), 2)


def normalize_auto_grant_day(value: Any = None) -> int:
    """월 지급일을 1~28로 자른다(달력에 없는 29~31일은 28일로 당긴다). 빈 값은 1일."""
    try:
        day = int(float(value))
    except (TypeError, ValueError):
        return MIN_AUTO_GRANT_DAY
    return max(MIN_AUTO_GRANT_DAY, min(MAX_AUTO_GRANT_DAY, day))


def normalize_auto_mode(value: Any = None, auto_enabled: Any = None) -> str:
    """AI 모드 4분할 정규화 — 모르는 값은 `auto_enabled`(있으면) 또는 'both'로 돌아간다.

    v2.17 이하 계좌(`auto_mode` 컬럼이 없거나 비었던 행)는 `auto_enabled`만 보고 정해진다:
    켜져 있었으면 'both'(예전과 같은 매수·매도 둘 다), 꺼져 있었으면 'off'.
    """
    token = str(value or "").strip().lower()
    if token in AUTO_MODES:
        return token
    if auto_enabled is not None:
        return "both" if bool(auto_enabled) else "off"
    return DEFAULT_AUTO_MODE


def clean_prompt(value: Any, limit: int | None = None) -> str:
    """매수·매도 규칙 한 칸 — 줄바꿈·연속 공백을 정리해 한 줄로 만들고 길이를 제한한다."""
    text = " ".join(str(value or "").split()).strip()
    return text[:int(limit or MAX_AI_RULE_PROMPT)]


def update_account(fields: dict, db_path: str | None = None,
                   account_id: Any = ACCOUNT_US) -> dict:
    """계좌의 지정 필드만 갱신하고 갱신된 행을 돌려준다(계좌가 없으면 먼저 만든다)."""
    aid = normalize_account_id(account_id)
    get_account(aid, db_path)  # 행이 없으면 기본값으로 만들어 둔다(UPDATE 0건 방지)
    allowed = {"initial_cash_krw", "cash_krw", "markets", "strategy", "custom_prompt",
               "auto_mode", "buy_prompt", "sell_prompt",
               "auto_enabled", "last_run_date", "last_run_us_date", "last_run_kr_date",
               "allow_min_one_share", "allow_trade_edit", "auto_grant_enabled", "auto_grant_krw",
               "auto_grant_day", "last_auto_grant_ym", "execution_mode", "daily_loss_limit_pct"}
    payload = {k: v for k, v in (fields or {}).items() if k in allowed}
    if not payload:
        return get_account(aid, db_path)
    payload.pop("markets", None)  # 계좌의 시장은 계좌 id가 정한다
    # AI 모드는 `auto_mode`가 진실이다 — 한쪽만 온 쓰기를 서로 맞춘다(하위 호환).
    if "auto_mode" in payload:
        mode = normalize_auto_mode(payload["auto_mode"])
        payload["auto_mode"] = mode
        payload["auto_enabled"] = 0 if mode == "off" else 1
    elif "auto_enabled" in payload:
        payload["auto_mode"] = "both" if bool(payload["auto_enabled"]) else "off"
        payload["auto_enabled"] = 1 if bool(payload["auto_enabled"]) else 0
    for field in ("buy_prompt", "sell_prompt"):
        if field in payload:
            payload[field] = clean_prompt(payload[field])
    for field in ("allow_min_one_share", "allow_trade_edit", "auto_grant_enabled"):
        if field in payload:
            payload[field] = 1 if bool(payload[field]) else 0
    if "auto_grant_krw" in payload:
        payload["auto_grant_krw"] = round(float(payload["auto_grant_krw"] or 0.0), 2)
    if "auto_grant_day" in payload:
        payload["auto_grant_day"] = normalize_auto_grant_day(payload["auto_grant_day"])
    if "execution_mode" in payload:
        payload["execution_mode"] = normalize_execution_mode(payload["execution_mode"])
    if "daily_loss_limit_pct" in payload:
        payload["daily_loss_limit_pct"] = normalize_daily_loss_limit(payload["daily_loss_limit_pct"])
    payload["updated_at"] = _now()
    assignments = _assignments(payload)
    with _connection(db_path, write=True) as (conn, backend):
        conn.execute(_sql(f"UPDATE {TABLE_ACCOUNT} SET {assignments} WHERE id = ?", backend),
                     (*payload.values(), aid))
        cur = conn.execute(_sql(f"SELECT * FROM {TABLE_ACCOUNT} WHERE id = ?", backend), (aid,))
        stored = _row(cur)
    return _normalize_account(stored or get_account(aid, db_path))


# --- 포지션 -------------------------------------------------------------------


def list_positions(db_path: str | None = None, account_id: Any = ACCOUNT_US) -> list[dict]:
    aid = normalize_account_id(account_id)
    with _connection(db_path) as (conn, backend):
        cur = conn.execute(_sql(f"SELECT * FROM {TABLE_POSITIONS} WHERE account_id = ?"
                                " ORDER BY id", backend), (aid,))
        rows = _rows(cur)
    return [_normalize_position(row) for row in rows]


def _normalize_position(row: dict) -> dict:
    out = dict(row)
    out["shares"] = float(out.get("shares") or 0.0)
    out["avg_price"] = float(out.get("avg_price") or 0.0)
    out["fx_rate"] = float(out.get("fx_rate") or 1.0)
    out["cost_krw"] = float(out.get("cost_krw") or 0.0)
    # 트레일링 스탑용 고점 — 아직 기록 전(고점 미달·구버전 행)이면 None.
    out["peak_pnl_pct"] = (None if out.get("peak_pnl_pct") is None
                           else float(out["peak_pnl_pct"]))
    # 하락장 저점매수로 들어온 포지션인지(빠른 익절 +5% 대상) — 구버전 행은 False.
    out["dip_entry"] = bool(out.get("dip_entry") or 0)
    return out


def get_position(ticker: str, db_path: str | None = None,
                 account_id: Any = ACCOUNT_US) -> dict | None:
    aid = normalize_account_id(account_id)
    sym = str(ticker or "").strip().upper()
    if not sym:
        return None
    with _connection(db_path) as (conn, backend):
        cur = conn.execute(_sql(f"SELECT * FROM {TABLE_POSITIONS} WHERE account_id = ?"
                                " AND ticker = ?", backend), (aid, sym))
        row = _row(cur)
    return _normalize_position(row) if row else None


def add_position(ticker: str, market: str, currency: str, shares: float, price: float,
                 fx_rate: float, cost_krw: float, name: str = "", reason: str = "",
                 db_path: str | None = None, account_id: Any = ACCOUNT_US,
                 dip_entry: bool = False) -> dict:
    """포지션을 더한다. 이미 있으면 평단가·원가를 가중평균으로 합친다(추가 매수).

    `dip_entry`는 하락장 과매도 저점매수로 들어온 포지션 표시다. 이미 저점매수 포지션을
    갖고 있다면 추가 매수가 일반 매수여도 표시는 유지된다(빠른 익절 대상이 중간에 풀리지 않게).
    """
    aid = normalize_account_id(account_id)
    sym = str(ticker or "").strip().upper()
    shares = float(shares)
    price = float(price)
    cost_krw = float(cost_krw)
    if not sym or shares <= 0 or price <= 0 or cost_krw <= 0:
        raise ValueError("invalid_position")

    existing = get_position(sym, db_path, aid)
    stamp = _now()
    dip_flag = 1 if (dip_entry or (existing or {}).get("dip_entry")) else 0
    with _connection(db_path, write=True) as (conn, backend):
        if existing:
            total_shares = existing["shares"] + shares
            total_cost = existing["cost_krw"] + cost_krw
            avg_price = (existing["avg_price"] * existing["shares"] + price * shares) / total_shares
            fx = (existing["fx_rate"] * existing["cost_krw"] + float(fx_rate) * cost_krw) / total_cost
            # 추가 매수로 평단가·원가가 바뀌면 고점 순수익률은 비교 기준이 달라지므로 지운다.
            conn.execute(
                _sql(f"UPDATE {TABLE_POSITIONS} SET shares = ?, avg_price = ?, fx_rate = ?,"
                     " cost_krw = ?, reason = ?, dip_entry = ?, peak_pnl_pct = NULL"
                     " WHERE account_id = ? AND ticker = ?", backend),
                (total_shares, avg_price, fx, total_cost,
                 (reason or existing.get("reason") or "")[:400], dip_flag, aid, sym),
            )
        else:
            conn.execute(
                _sql(f"INSERT INTO {TABLE_POSITIONS} (account_id, ticker, market, name, currency,"
                     " shares, avg_price, fx_rate, cost_krw, reason, dip_entry, opened_at)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", backend),
                (aid, sym, market, name or "", currency, shares, price, float(fx_rate), cost_krw,
                 (reason or "")[:400], dip_flag, stamp),
            )
        cur = conn.execute(_sql(f"SELECT * FROM {TABLE_POSITIONS} WHERE account_id = ?"
                                " AND ticker = ?", backend), (aid, sym))
        stored = _row(cur)
    return _normalize_position(stored or {})


def reduce_position(ticker: str, shares: float, db_path: str | None = None,
                    account_id: Any = ACCOUNT_US) -> dict | None:
    """보유 수량을 줄인다. 0 이하가 되면 행을 지운다(전량 매도).

    반환은 남은 포지션(전량 매도면 None). 원가는 수량 비율로 줄어 평단가·매수환율이 유지된다.
    """
    aid = normalize_account_id(account_id)
    sym = str(ticker or "").strip().upper()
    shares = float(shares)
    position = get_position(sym, db_path, aid)
    if not position:
        return None
    remaining = round(position["shares"] - shares, 8)
    with _connection(db_path, write=True) as (conn, backend):
        if remaining <= 0.0000001:
            conn.execute(_sql(f"DELETE FROM {TABLE_POSITIONS} WHERE account_id = ? AND ticker = ?",
                              backend), (aid, sym))
            return None
        ratio = remaining / position["shares"]
        conn.execute(
            _sql(f"UPDATE {TABLE_POSITIONS} SET shares = ?, cost_krw = ?"
                 " WHERE account_id = ? AND ticker = ?", backend),
            (remaining, round(position["cost_krw"] * ratio, 2), aid, sym),
        )
        cur = conn.execute(_sql(f"SELECT * FROM {TABLE_POSITIONS} WHERE account_id = ?"
                                " AND ticker = ?", backend), (aid, sym))
        stored = _row(cur)
    return _normalize_position(stored or {})


def update_peak_pnl(ticker: str, peak_pnl_pct: float, db_path: str | None = None,
                    account_id: Any = ACCOUNT_US) -> bool:
    """트레일링 스탑용 **보유 중 최고 순수익률**을 기록한다(낮아지지 않게 올리기만).

    `peak_pnl_pct`는 수수료·세금·환차를 반영한 `net_pnl_pct` 기준이다. 이미 기록된 고점보다
    낮은 값을 줘도 DB에서는 큰 값이 남는다(`GREATEST`/`MAX`) — 실행 중 가격이 흔들려도 고점은
    내려가지 않는다. 포지션이 없으면 False.
    """
    aid = normalize_account_id(account_id)
    sym = str(ticker or "").strip().upper()
    if not sym or peak_pnl_pct is None:
        return False
    value = round(float(peak_pnl_pct), 4)
    with _connection(db_path, write=True) as (conn, backend):
        if backend == "postgres":
            cur = conn.execute(
                _sql(f"UPDATE {TABLE_POSITIONS} SET peak_pnl_pct ="
                     " GREATEST(COALESCE(peak_pnl_pct, ?), ?)"
                     " WHERE account_id = ? AND ticker = ?", backend),
                (value, value, aid, sym))
        else:
            cur = conn.execute(
                f"UPDATE {TABLE_POSITIONS} SET peak_pnl_pct ="
                " MAX(COALESCE(peak_pnl_pct, ?), ?)"
                " WHERE account_id = ? AND ticker = ?",
                (value, value, aid, sym))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def mark_partial_tp(ticker: str, db_path: str | None = None,
                    account_id: Any = ACCOUNT_US) -> bool:
    """이 포지션은 분할 익절을 이미 했다고 표시한다(같은 포지션에서 두 번 하지 않게).

    표시는 포지션 행에 붙으므로, 남은 물량까지 팔아 행이 지워지거나 전량 리셋되면 함께 사라진다.
    """
    aid = normalize_account_id(account_id)
    sym = str(ticker or "").strip().upper()
    if not sym:
        return False
    with _connection(db_path, write=True) as (conn, backend):
        cur = conn.execute(
            _sql(f"UPDATE {TABLE_POSITIONS} SET partial_tp_at = ?"
                 " WHERE account_id = ? AND ticker = ?", backend),
            (_now(), aid, sym))
        return int(getattr(cur, "rowcount", 0) or 0) > 0


def clear_positions(db_path: str | None = None, account_id: Any = ACCOUNT_US) -> int:
    aid = normalize_account_id(account_id)
    with _connection(db_path, write=True) as (conn, backend):
        cur = conn.execute(_sql(f"DELETE FROM {TABLE_POSITIONS} WHERE account_id = ?", backend),
                           (aid,))
        return int(getattr(cur, "rowcount", 0) or 0)


# --- 체결 ---------------------------------------------------------------------


def _trade_payload(trade: dict, account_id: Any = ACCOUNT_US) -> dict:
    """체결 dict → DB 컬럼 순서가 고정된 payload."""
    return {
        "account_id": normalize_account_id(account_id),
        "run_id": trade.get("run_id") or "",
        "trade_date": trade.get("trade_date") or kst_today_str(),
        "traded_at": trade.get("traded_at") or _now(),
        "ticker": str(trade.get("ticker") or "").strip().upper(),
        "market": str(trade.get("market") or "").upper(),
        "name": trade.get("name") or "",
        "side": str(trade.get("side") or "").upper(),
        "shares": float(trade.get("shares") or 0.0),
        "price": float(trade.get("price") or 0.0),
        "currency": str(trade.get("currency") or "USD").upper(),
        "fx_rate": float(trade.get("fx_rate") or 1.0),
        "amount_krw": abs(float(trade.get("amount_krw") or 0.0)),
        "fee_krw": abs(float(trade.get("fee_krw") or 0.0)),
        "realized_pnl_krw": (None if trade.get("realized_pnl_krw") is None
                             else float(trade.get("realized_pnl_krw"))),
        "reason": (trade.get("reason") or "")[:400],
        "ai_source": trade.get("ai_source") or "",
    }


def _insert_trade(conn, backend: str, payload: dict) -> int | None:
    """이미 열린 연결(트랜잭션) 안에서 체결 한 행을 넣고 id를 돌려준다."""
    columns = _columns(payload)
    marks = ", ".join("?" for _ in payload)
    values = tuple(payload.values())
    if backend == "postgres":
        row = conn.execute(
            _sql(f"INSERT INTO {TABLE_TRADES} ({columns}) VALUES ({marks}) RETURNING id", backend),
            values).fetchone()
        return (row or {}).get("id") if isinstance(row, dict) else None
    cur = conn.execute(f"INSERT INTO {TABLE_TRADES} ({columns}) VALUES ({marks})", values)
    return getattr(cur, "lastrowid", None)


def record_trade(trade: dict, db_path: str | None = None,
                 account_id: Any = ACCOUNT_US) -> dict:
    """체결 한 건을 남긴다(BUY/SELL). `amount_krw`는 원화 환산 금액(양수)."""
    payload = _trade_payload(trade, account_id)
    with _connection(db_path, write=True) as (conn, backend):
        payload["id"] = _insert_trade(conn, backend, payload)
    return payload


def _apply_cash_delta(conn, backend: str, delta: float, stamp: str,
                      account_id: Any = ACCOUNT_US) -> float | None:
    """현금을 **원자적으로** 더한다(음수면 잔고 부족 시 실패). 새 잔고 또는 None.

    절대값을 덮어쓰지 않고 `cash_krw + delta`로 계산하므로, 자동 실행과 수동 실행이 겹쳐도
    한쪽의 차감이 다른 쪽에 의해 지워지지 않는다(현금 초과 매수 방지).
    """
    aid = normalize_account_id(account_id)
    amount = round(float(delta), 2)
    if amount < 0:
        cur = conn.execute(
            _sql(f"UPDATE {TABLE_ACCOUNT} SET cash_krw = cash_krw + ?, updated_at = ?"
                 " WHERE id = ? AND cash_krw + ? >= 0", backend),
            (amount, stamp, aid, amount))
    else:
        cur = conn.execute(
            _sql(f"UPDATE {TABLE_ACCOUNT} SET cash_krw = cash_krw + ?, updated_at = ? WHERE id = ?",
                 backend),
            (amount, stamp, aid))
    if int(getattr(cur, "rowcount", 0) or 0) == 0:
        return None
    row = _row(conn.execute(
        _sql(f"SELECT cash_krw FROM {TABLE_ACCOUNT} WHERE id = ?", backend), (aid,)))
    return round(float((row or {}).get("cash_krw") or 0.0), 2)


def _upsert_position(conn, backend: str, aid: int, sym: str, market: str, name: str,
                     currency: str, shares: float, price: float, fx_rate: float,
                     cost_krw: float, reason: str, stamp: str,
                     dip_entry: bool = False) -> None:
    cur = conn.execute(_sql(f"SELECT * FROM {TABLE_POSITIONS} WHERE account_id = ?"
                            " AND ticker = ?", backend), (aid, sym))
    existing = _row(cur)
    if existing:
        total_shares = float(existing["shares"]) + shares
        total_cost = float(existing["cost_krw"]) + cost_krw
        avg_price = (float(existing["avg_price"]) * float(existing["shares"]) + price * shares) / total_shares
        fx = (float(existing["fx_rate"]) * float(existing["cost_krw"]) + float(fx_rate) * cost_krw) / total_cost
        # 이미 저점매수 포지션이면 추가 매수가 일반 매수여도 표시를 유지한다.
        dip_flag = 1 if (dip_entry or existing.get("dip_entry")) else 0
        # 추가 매수로 평단가·원가가 바뀌면 고점 순수익률은 비교 기준이 달라지므로 지운다.
        conn.execute(
            _sql(f"UPDATE {TABLE_POSITIONS} SET shares = ?, avg_price = ?, fx_rate = ?,"
                 " cost_krw = ?, reason = ?, dip_entry = ?, peak_pnl_pct = NULL"
                 " WHERE account_id = ? AND ticker = ?", backend),
            (total_shares, avg_price, fx, total_cost,
             (reason or existing.get("reason") or "")[:400], dip_flag, aid, sym),
        )
        return
    conn.execute(
        _sql(f"INSERT INTO {TABLE_POSITIONS} (account_id, ticker, market, name, currency, shares,"
             " avg_price, fx_rate, cost_krw, reason, dip_entry, opened_at)"
             " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", backend),
        (aid, sym, market, name or "", currency, shares, price, float(fx_rate), cost_krw,
         (reason or "")[:400], 1 if dip_entry else 0, stamp),
    )


def apply_buy(ticker: str, market: str, name: str, currency: str, shares: float, price: float,
              fx_rate: float, cost_krw: float, reason: str, cash_delta: float,
              trade: dict, db_path: str | None = None,
              account_id: Any = ACCOUNT_US, dip_entry: bool = False) -> dict:
    """매수 체결을 **한 트랜잭션으로** 반영한다(포지션 + 계좌 현금 + 체결 기록).

    `cash_delta`는 보통 `-cost_krw`다. 잔고보다 많이 차감하려 하면 `cash_below_zero`로
    실패하고 포지션도 남기지 않는다. `dip_entry`는 하락장 저점매수 포지션 표시다.
    """
    aid = normalize_account_id(account_id)
    sym = str(ticker or "").strip().upper()
    shares = float(shares)
    price = float(price)
    cost_krw = float(cost_krw)
    if not sym or shares <= 0 or price <= 0 or cost_krw <= 0:
        raise ValueError("invalid_position")
    get_account(aid, db_path)  # 계좌 행이 없으면 먼저 만든다(현금 UPDATE가 0건이 되지 않게)

    payload = _trade_payload(trade, aid)
    stamp = _now()
    with _connection(db_path, write=True) as (conn, backend):
        _upsert_position(conn, backend, aid, sym, market, name, currency, shares, price,
                         fx_rate, cost_krw, reason, stamp, dip_entry=dip_entry)
        cash = _apply_cash_delta(conn, backend, cash_delta, stamp, aid)
        if cash is None:  # 잔고 부족 → 트랜잭션 전체 취소(포지션도 남지 않는다)
            raise ValueError("cash_below_zero")
        payload["id"] = _insert_trade(conn, backend, payload)
        payload["cash_krw"] = cash
        payload["settle_krw"] = round(abs(float(cash_delta)), 2)
    return payload


def apply_sell(ticker: str, shares: float, cost_krw_sold: float, cash_delta: float,
               trade: dict, db_path: str | None = None,
               account_id: Any = ACCOUNT_US) -> dict:
    """매도 체결을 한 트랜잭션으로 반영한다(포지션 축소/삭제 + 현금 증가 + 체결 기록)."""
    aid = normalize_account_id(account_id)
    sym = str(ticker or "").strip().upper()
    shares = float(shares)
    if not sym or shares <= 0:
        raise ValueError("invalid_position")
    get_account(aid, db_path)

    payload = _trade_payload(trade, aid)
    stamp = _now()
    with _connection(db_path, write=True) as (conn, backend):
        cur = conn.execute(_sql(f"SELECT * FROM {TABLE_POSITIONS} WHERE account_id = ?"
                                " AND ticker = ?", backend), (aid, sym))
        position = _row(cur)
        if not position:
            raise ValueError("position_not_found")
        remaining = round(float(position["shares"]) - shares, 8)
        if remaining <= 0.0000001:
            conn.execute(_sql(f"DELETE FROM {TABLE_POSITIONS} WHERE account_id = ? AND ticker = ?",
                              backend), (aid, sym))
        else:
            kept_cost = max(0.0, round(float(position["cost_krw"]) - float(cost_krw_sold), 2))
            conn.execute(
                _sql(f"UPDATE {TABLE_POSITIONS} SET shares = ?, cost_krw = ?"
                     " WHERE account_id = ? AND ticker = ?", backend),
                (remaining, kept_cost, aid, sym),
            )
        cash = _apply_cash_delta(conn, backend, cash_delta, stamp, aid)
        if cash is None:  # 계좌 행이 없을 수 없다 — 있으면 실패로 본다
            raise ValueError("cash_update_failed")
        payload["id"] = _insert_trade(conn, backend, payload)
        payload["cash_krw"] = cash
        payload["settle_krw"] = round(float(cash_delta), 2)
        payload["remaining_shares"] = 0.0 if remaining <= 0.0000001 else remaining
    return payload


def get_trade(trade_id: Any, db_path: str | None = None,
              account_id: Any = ACCOUNT_US) -> dict | None:
    """체결 한 건 — 그 계좌의 것이 아니면 None(남의 계좌 체결을 고치지 못하게)."""
    aid = normalize_account_id(account_id)
    try:
        tid = int(trade_id)
    except (TypeError, ValueError):
        return None
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT * FROM {TABLE_TRADES} WHERE id = ? AND account_id = ?", backend),
            (tid, aid)))
    return _normalize_trade(row) if row else None


def edit_buy_price(trade_id: Any, new_price: float, buy_fee_rate: float,
                   db_path: str | None = None,
                   account_id: Any = ACCOUNT_US) -> dict:
    """매수 체결 한 건의 **실제 체결 단가를 고친다**(관리자가 연 계정만 — 권한은 호출부).

    한 트랜잭션으로 세 가지를 맞춘다:
      1. 그 체결의 `price`·`amount_krw`·`fee_krw`를 새 단가 기준으로 다시 계산한다
         (`settle_krw`는 `amount + fee`로 조회 때 계산되므로 따로 저장하지 않는다).
      2. `settle_krw` 차액만큼 계좌 `cash_krw`를 되돌린다(단가를 올렸는데 현금이 모자라면
         `cash_below_zero`로 실패하고 아무것도 바뀌지 않는다).
      3. 그 종목을 아직 들고 있으면 포지션 원가(`cost_krw`)·평단(`avg_price`)·환율을 그 종목
         체결 내역 전체에서 다시 계산한다 — 매수 원가 합계에서 이미 판 몫의 원가를 뺀 값이다.
         평단이 바뀌면 고점 대비 지표(`peak_pnl_pct`)는 비교 기준이 달라지므로 지운다.

    반환: `{trade, cash_krw, position, delta_krw}`. 실패는 `ValueError`
    (`trade_not_found`·`trade_not_buy`·`price_invalid`·`cash_below_zero`).
    """
    aid = normalize_account_id(account_id)
    try:
        tid = int(trade_id)
    except (TypeError, ValueError):
        raise ValueError("trade_not_found") from None
    try:
        price = float(new_price)
    except (TypeError, ValueError):
        raise ValueError("price_invalid") from None
    if price <= 0 or price != price or price > 1e9:  # 0·음수·NaN·터무니없는 값 거절
        raise ValueError("price_invalid")
    get_account(aid, db_path)  # 계좌 행이 없으면 먼저 만든다(현금 UPDATE가 0건이 되지 않게)
    stamp = _now()
    with _connection(db_path, write=True) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT * FROM {TABLE_TRADES} WHERE id = ? AND account_id = ?", backend),
            (tid, aid)))
        if not row:
            raise ValueError("trade_not_found")
        if str(row.get("side") or "").strip().upper() != "BUY":
            raise ValueError("trade_not_buy")
        sym = str(row.get("ticker") or "").strip().upper()
        shares = float(row.get("shares") or 0.0)
        rate = 1.0 if str(row.get("currency") or "").upper() == "KRW" else float(
            row.get("fx_rate") or 1.0)
        if shares <= 0:
            raise ValueError("trade_not_found")
        old_amount = float(row.get("amount_krw") or 0.0)
        old_fee = float(row.get("fee_krw") or 0.0)
        amount = round(shares * price * rate, 2)
        fee = round(amount * float(buy_fee_rate or 0.0), 2)
        delta = round((amount + fee) - (old_amount + old_fee), 2)
        conn.execute(_sql(f"UPDATE {TABLE_TRADES} SET price = ?, amount_krw = ?, fee_krw = ?"
                          " WHERE id = ? AND account_id = ?", backend),
                     (price, amount, fee, tid, aid))
        cash = _apply_cash_delta(conn, backend, -delta, stamp, aid)
        if cash is None:  # 현금이 모자란다 → 트랜잭션 전체 취소(체결 단가도 그대로)
            raise ValueError("cash_below_zero")
        position = _recompute_position_after_edit(conn, backend, aid, sym)
        row.update({"price": price, "amount_krw": amount, "fee_krw": fee})
    trade = _normalize_trade(row)
    logger.info("모의투자 체결가 수정: 계좌 #%s %s %s %s → %s (정산 차액 ₩%.2f)",
                aid, sym, tid, old_amount, amount, delta)
    return {"trade": trade, "cash_krw": cash, "position": position, "delta_krw": delta}


def _recompute_position_after_edit(conn, backend: str, aid: int, sym: str) -> dict | None:
    """체결가를 고친 뒤 그 종목 포지션의 원가·평단을 체결 내역에서 다시 계산한다(없으면 None).

    - 원가 = 매수 체결의 `amount_krw + fee_krw` 합계 − 이미 판 몫의 원가
      (매도 행의 `(amount - fee) - realized_pnl_krw` = 그때 팔린 주식의 원가).
    - 평단 = 매수 체결의 `수량 × 단가` 가중 평균(매도는 평단을 바꾸지 않는 기존 규칙 그대로).
    - 환율 = 매수 `amount_krw` 합계 ÷ 매수 `수랑 × 단가` 합계(한국은 1.0).
    """
    current = _row(conn.execute(_sql(f"SELECT * FROM {TABLE_POSITIONS} WHERE account_id = ?"
                                     " AND ticker = ?", backend), (aid, sym)))
    if not current:
        return None
    rows = _rows(conn.execute(_sql(
        f"SELECT side, shares, price, amount_krw, fee_krw, realized_pnl_krw FROM {TABLE_TRADES}"
        " WHERE account_id = ? AND ticker = ? AND side IN ('BUY', 'SELL') ORDER BY id",
        backend), (aid, sym)))
    cost = 0.0
    buy_shares = 0.0
    buy_notional = 0.0
    buy_krw = 0.0
    for item in rows:
        try:
            side = str(item.get("side") or "").strip().upper()
            shares = float(item.get("shares") or 0.0)
            price = float(item.get("price") or 0.0)
            amount = float(item.get("amount_krw") or 0.0)
            fee = float(item.get("fee_krw") or 0.0)
        except (TypeError, ValueError):
            continue
        if side == "BUY":
            cost += amount + fee
            buy_shares += shares
            buy_notional += shares * price
            buy_krw += amount
        else:
            realized = item.get("realized_pnl_krw")
            if realized is None:
                continue
            cost -= (amount - fee) - float(realized)
    cost = max(0.0, round(cost, 2))
    patch = {"cost_krw": cost, "peak_pnl_pct": None}
    if buy_shares > 0:
        patch["avg_price"] = round(buy_notional / buy_shares, 6)
    if buy_notional > 0:
        patch["fx_rate"] = round(buy_krw / buy_notional, 6)
    assignments = _assignments(patch)
    conn.execute(_sql(f"UPDATE {TABLE_POSITIONS} SET {assignments}"
                      " WHERE account_id = ? AND ticker = ?", backend),
                 (*patch.values(), aid, sym))
    updated = _row(conn.execute(_sql(f"SELECT * FROM {TABLE_POSITIONS} WHERE account_id = ?"
                                     " AND ticker = ?", backend), (aid, sym)))
    return _normalize_position(updated) if updated else None


def _normalize_trade(row: dict) -> dict:
    """체결 한 행 — 수량·금액을 float로, 정산 금액(`settle_krw`)을 계산해 붙인다.

    `settle_krw`는 **현금이 실제로 움직인 금액**이다. 매수는 `금액 + 수수료`(지출), 매도는
    `금액 - 수수료`(입금), 배당(`side="DIVIDEND"`)은 `금액(세전) - 원천징수`(입금)다 —
    부호 규칙 하나로 세 경우가 모두 맞는다.
    """
    out = dict(row)
    out["shares"] = float(out.get("shares") or 0.0)
    out["price"] = float(out.get("price") or 0.0)
    out["fx_rate"] = float(out.get("fx_rate") or 1.0)
    out["amount_krw"] = float(out.get("amount_krw") or 0.0)
    # 수수료 컬럼이 없던 시절 체결은 0이다(마이그레이션 기본값).
    out["fee_krw"] = float(out.get("fee_krw") or 0.0)
    sign = 1.0 if str(out.get("side") or "").upper() == "BUY" else -1.0
    out["settle_krw"] = round(out["amount_krw"] + sign * out["fee_krw"], 2)
    if out.get("realized_pnl_krw") is not None:
        out["realized_pnl_krw"] = float(out["realized_pnl_krw"])
    return out


# --- 배당금 입금 ---------------------------------------------------------------


def _insert_dividend(conn, backend: str, payload: dict) -> dict | None:
    """배당 기록 한 행을 **중복이면 넣지 않고** 시도한다. 넣었으면 그 행, 중복이면 None.

    `(account_id, ticker, ex_date)` 유니크 제약이 중복 입금을 원천 차단한다 — 같은 배당을
    두 번 계산해도 두 번째 INSERT가 0건이 되어 현금이 두 번 들어가지 않는다.
    """
    columns = _columns(payload)
    marks = ", ".join("?" for _ in payload)
    values = tuple(payload.values())
    if backend == "postgres":
        cur = conn.execute(
            _sql(f"INSERT INTO {TABLE_DIVIDENDS} ({columns}) VALUES ({marks})"
                 " ON CONFLICT (account_id, ticker, ex_date) DO NOTHING RETURNING id", backend),
            values)
        row = _row(cur)
        if not row:
            return None
        payload["id"] = row.get("id")
        return payload
    cur = conn.execute(
        f"INSERT OR IGNORE INTO {TABLE_DIVIDENDS} ({columns}) VALUES ({marks})", values)
    if int(getattr(cur, "rowcount", 0) or 0) == 0:
        return None
    payload["id"] = getattr(cur, "lastrowid", None)
    return payload


def apply_dividend(ticker: str, market: str, name: str, currency: str, shares: float,
                   gross_per_share: float, ex_date: str, tax_pct: float, fx_rate: float,
                   reason: str, db_path: str | None = None,
                   account_id: Any = ACCOUNT_US) -> dict:
    """배당금을 **한 트랜잭션으로** 입금한다(중복 방지 + 현금 + 체결 기록).

    - `gross_per_share`는 배당락일의 **주당 세전 배당금**(종목 통화), `tax_pct`는 원천징수율(%)
      (국내 15.4 · 미국 15.0). 미국 종목은 `fx_rate`로 원화 환산한다.
    - 세전 원화(`gross_krw`) - 원천징수(`tax_krw`) = `net_krw`가 `cash_krw`에 더해진다.
      `initial_cash_krw`(기준 시드)는 건드리지 않으므로 배당금은 수익률에 그대로 플러스다.
    - `paper_trades`에는 `side="DIVIDEND"` 체결로 남는다 — `amount_krw`=세전,
      `fee_krw`=원천징수라서 `settle_krw`가 **세후 실입금액**과 같다.
    - 이미 입금한 `(계좌, 종목, 배당락일)`이면 `status="duplicate"`로 아무것도 하지 않는다.

    반환: `status`(`paid`/`duplicate`/`invalid`)·`net_krw`·`gross_krw`·`tax_krw`·`cash_krw`·`trade`
    """
    aid = normalize_account_id(account_id)
    sym = str(ticker or "").strip().upper()
    day = str(ex_date or "").strip()[:10]
    shares = float(shares or 0.0)
    per_share = float(gross_per_share or 0.0)
    rate = 1.0 if str(currency or "").upper() == "KRW" else float(fx_rate or 1.0)
    if not sym or not day or shares <= 0 or per_share <= 0 or rate <= 0:
        return {"status": "invalid", "ticker": sym, "ex_date": day}
    tax = max(0.0, min(100.0, float(tax_pct or 0.0)))
    gross_krw = round(shares * per_share * rate, 2)
    tax_krw = round(gross_krw * tax / 100.0, 2)
    net_krw = round(gross_krw - tax_krw, 2)
    if net_krw <= 0:
        return {"status": "invalid", "ticker": sym, "ex_date": day, "net_krw": net_krw}
    get_account(aid, db_path)  # 계좌 행이 없으면 먼저 만든다(현금 UPDATE가 0건이 되지 않게)
    stamp = _now()
    payload = {
        "account_id": aid,
        "ticker": sym,
        "market": str(market or "").upper() or account_market(aid),
        "name": str(name or ""),
        "ex_date": day,
        "currency": str(currency or "").upper() or "USD",
        "shares": shares,
        "gross_per_share": per_share,
        "gross_krw": gross_krw,
        "tax_pct": tax,
        "tax_krw": tax_krw,
        "net_krw": net_krw,
        "fx_rate": rate,
        "trade_id": None,
        "paid_at": stamp,
    }
    with _connection(db_path, write=True) as (conn, backend):
        stored = _insert_dividend(conn, backend, payload)
        if stored is None:  # 이미 이 배당은 입금됐다
            return {"status": "duplicate", "ticker": sym, "ex_date": day,
                    "account_id": aid}
        cash = _apply_cash_delta(conn, backend, net_krw, stamp, aid)
        if cash is None:
            raise ValueError("cash_update_failed")
        trade = _trade_payload({
            "trade_date": kst_today_str(),
            "traded_at": stamp,
            "ticker": sym,
            "market": payload["market"],
            "name": payload["name"],
            "side": "DIVIDEND",
            "shares": shares,
            "price": per_share,
            "currency": payload["currency"],
            "fx_rate": rate,
            "amount_krw": gross_krw,
            "fee_krw": tax_krw,
            "realized_pnl_krw": None,
            "reason": (reason or "")[:400],
            "ai_source": "dividend",
        }, aid)
        trade_id = _insert_trade(conn, backend, trade)
        trade["id"] = trade_id
        conn.execute(
            _sql(f"UPDATE {TABLE_DIVIDENDS} SET trade_id = ? WHERE account_id = ?"
                 " AND ticker = ? AND ex_date = ?", backend),
            (trade_id, aid, sym, day))
    logger.info("모의투자 배당금 입금: %s %s %s주 × %s → 세전 ₩%.0f · 원천징수 %.1f%% ₩%.0f"
                " → 세후 ₩%.0f (계좌 #%s)", aid, sym, shares, per_share, gross_krw, tax,
                tax_krw, net_krw, aid)
    trade["settle_krw"] = net_krw
    return {
        "status": "paid",
        "account_id": aid,
        "ticker": sym,
        "name": payload["name"],
        "market": payload["market"],
        "ex_date": day,
        "shares": shares,
        "gross_per_share": per_share,
        "gross_krw": gross_krw,
        "tax_pct": tax,
        "tax_krw": tax_krw,
        "net_krw": net_krw,
        "fx_rate": rate,
        "cash_krw": cash,
        "trade": trade,
        "paid_at": stamp,
    }


def _normalize_dividend(row: dict) -> dict:
    """`paper_dividends` 한 행 → 화면용 dict(숫자는 float)."""
    out = dict(row)
    out["account_id"] = normalize_account_id(out.get("account_id"))
    for key in ("shares", "gross_per_share", "gross_krw", "tax_pct", "tax_krw", "net_krw",
                "fx_rate"):
        out[key] = round(float(out.get(key) or 0.0), 4 if key == "shares" else 2)
    return out


def list_dividends(limit: int = 40, db_path: str | None = None,
                   account_id: Any = ACCOUNT_US) -> list[dict]:
    """최근 배당금 입금 내역(최신이 앞) — 화면·중복 점검용."""
    aid = normalize_account_id(account_id)
    count = max(1, min(int(limit or 40), 500))
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_DIVIDENDS} WHERE account_id = ?"
            " ORDER BY id DESC LIMIT ?", backend), (aid, count)))
    return [_normalize_dividend(row) for row in rows]


def paid_dividend_dates(db_path: str | None = None,
                        account_id: Any = ACCOUNT_US) -> dict[str, set[str]]:
    """이미 입금한 배당락일 — `{티커: {배당락일, …}}`. 조회 한 번으로 전부 가져온다."""
    aid = normalize_account_id(account_id)
    out: dict[str, set[str]] = {}
    with _connection(db_path) as (conn, backend):
        for row in _rows(conn.execute(_sql(
                f"SELECT ticker, ex_date FROM {TABLE_DIVIDENDS} WHERE account_id = ?",
                backend), (aid,))):
            out.setdefault(str(row.get("ticker") or "").upper(), set()).add(
                str(row.get("ex_date") or "")[:10])
    return out


def dividend_total(db_path: str | None = None, account_id: Any = ACCOUNT_US) -> float:
    """한 계좌의 **누적 세후 배당금**(원)."""
    aid = normalize_account_id(account_id)
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT COALESCE(SUM(net_krw), 0) AS total FROM {TABLE_DIVIDENDS}"
            " WHERE account_id = ?", backend), (aid,)))
    return round(float((row or {}).get("total") or 0.0), 2)


def _normalize_equity_row(row: dict) -> dict:
    """수익률 스냅샷 한 행 — 금액을 float로."""
    out = dict(row)
    out["total_value_krw"] = float(out.get("total_value_krw") or 0.0)
    out["cash_krw"] = float(out.get("cash_krw") or 0.0)
    out["stock_value_krw"] = float(out.get("stock_value_krw") or 0.0)
    if out.get("return_pct") is not None:
        out["return_pct"] = float(out["return_pct"])
    return out


def recent_trades(limit: int = 40, db_path: str | None = None,
                  account_id: Any = ACCOUNT_US) -> list[dict]:
    aid = normalize_account_id(account_id)
    n = max(1, min(int(limit or 40), 500))
    with _connection(db_path) as (conn, backend):
        cur = conn.execute(_sql(f"SELECT * FROM {TABLE_TRADES} WHERE account_id = ?"
                                " ORDER BY id DESC LIMIT ?", backend), (aid, n))
        rows = _rows(cur)
    return [_normalize_trade(row) for row in rows]


def recent_sells(days: float, db_path: str | None = None, account_id: Any = ACCOUNT_US,
                 now: datetime | None = None) -> dict[str, dict]:
    """최근 `days`일 안에 판 종목 → 종목별 **마지막** 매도 체결(추격 매수 금지 판단용).

    키는 티커다. 같은 종목을 여러 번 팔았으면 가장 최근 것만 남긴다 — 재진입 기준은 직전 매도가다.
    """
    aid = normalize_account_id(account_id)
    base = now or history_store.kst_now()
    if base.tzinfo is None:  # 시간대 없는 값은 KST로 본다(저장된 traded_at과 같은 기준)
        base = base.replace(tzinfo=KST)
    cutoff = (base - timedelta(days=max(0.0, float(days)))).isoformat(timespec="seconds")
    with _connection(db_path) as (conn, backend):
        cur = conn.execute(
            _sql(f"SELECT * FROM {TABLE_TRADES} WHERE account_id = ? AND side = 'SELL'"
                 " AND traded_at >= ? ORDER BY traded_at ASC, id ASC", backend),
            (aid, cutoff))
        rows = _rows(cur)
    out: dict[str, dict] = {}
    for row in rows:  # 오래된 것부터 덮어써 종목별 마지막 매도만 남긴다
        trade = _normalize_trade(row)
        out[trade["ticker"]] = trade
    return out


def realized_pnl(db_path: str | None = None, account_id: Any = ACCOUNT_US) -> float:
    """계좌의 누적 실현손익(매도 체결의 `realized_pnl_krw` 합)."""
    aid = normalize_account_id(account_id)
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT COALESCE(SUM(realized_pnl_krw), 0) AS total FROM {TABLE_TRADES}"
            " WHERE account_id = ? AND side = 'SELL'", backend), (aid,)))
    return round(float((row or {}).get("total") or 0.0), 2)


def trade_count(db_path: str | None = None, account_id: Any = ACCOUNT_US) -> int:
    aid = normalize_account_id(account_id)
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(f"SELECT COUNT(*) AS n FROM {TABLE_TRADES}"
                                     " WHERE account_id = ?", backend), (aid,)))
    return int((row or {}).get("n") or 0)


def clear_trades(db_path: str | None = None, account_id: Any = ACCOUNT_US) -> int:
    aid = normalize_account_id(account_id)
    with _connection(db_path, write=True) as (conn, backend):
        cur = conn.execute(_sql(f"DELETE FROM {TABLE_TRADES} WHERE account_id = ?", backend),
                           (aid,))
        return int(getattr(cur, "rowcount", 0) or 0)


# --- 수익률 스냅샷 ------------------------------------------------------------


def record_equity(day: str, total_value_krw: float, cash_krw: float, stock_value_krw: float,
                  return_pct: float | None, db_path: str | None = None,
                  account_id: Any = ACCOUNT_US) -> dict:
    """계좌별 하루 한 행(KST 날짜 UNIQUE). 같은 날 다시 실행하면 최신 값으로 덮어쓴다."""
    aid = normalize_account_id(account_id)
    payload = {
        "account_id": aid,
        "date": day or kst_today_str(),
        "total_value_krw": round(float(total_value_krw), 2),
        "cash_krw": round(float(cash_krw), 2),
        "stock_value_krw": round(float(stock_value_krw), 2),
        "return_pct": None if return_pct is None else round(float(return_pct), 4),
        "recorded_at": _now(),
    }
    with _connection(db_path, write=True) as (conn, backend):
        conn.execute(
            _sql(f"INSERT INTO {TABLE_EQUITY} (account_id, date, total_value_krw, cash_krw,"
                 " stock_value_krw, return_pct, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                 " ON CONFLICT (account_id, date) DO UPDATE SET"
                 " total_value_krw = excluded.total_value_krw, cash_krw = excluded.cash_krw,"
                 " stock_value_krw = excluded.stock_value_krw, return_pct = excluded.return_pct,"
                 " recorded_at = excluded.recorded_at", backend),
            tuple(payload.values()),
        )
    return payload


def equity_history(limit: int = 180, db_path: str | None = None,
                   account_id: Any = ACCOUNT_US) -> list[dict]:
    aid = normalize_account_id(account_id)
    n = max(1, min(int(limit or 180), 1000))
    with _connection(db_path) as (conn, backend):
        cur = conn.execute(_sql(
            f"SELECT * FROM {TABLE_EQUITY} WHERE account_id = ? ORDER BY date DESC LIMIT ?",
            backend), (aid, n))
        rows = _rows(cur)
    rows.reverse()  # 오래된 날짜부터(차트 x축)
    return [_normalize_equity_row(row) for row in rows]


def clear_equity(db_path: str | None = None, account_id: Any = ACCOUNT_US) -> int:
    aid = normalize_account_id(account_id)
    with _connection(db_path, write=True) as (conn, backend):
        cur = conn.execute(_sql(f"DELETE FROM {TABLE_EQUITY} WHERE account_id = ?", backend),
                           (aid,))
        return int(getattr(cur, "rowcount", 0) or 0)


def equity_bulk(account_ids: list[int], days: int = 30, db_path: str | None = None,
                now: datetime | None = None) -> dict[int, list[dict]]:
    """계좌 여러 개의 최근 `days`일 수익률 스냅샷을 **연결 1회**로 읽는다(랭킹 추이용).

    반환은 `{account_id: [행(날짜 오름차순)]}`. 계좌가 많아도 왕복은 한 번이고, 행이 없는
    계좌는 빈 목록이다(신규 유저도 오류 없이 빈 배열).
    """
    ids = [normalize_account_id(aid) for aid in account_ids or []]
    if not ids:
        return {}
    base = now or history_store.kst_now()
    if base.tzinfo is None:
        base = base.replace(tzinfo=KST)
    span = max(1, min(int(days or 30), 365))
    cutoff = (base - timedelta(days=span)).date().isoformat()
    placeholders = ", ".join("?" for _ in ids)
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_EQUITY} WHERE account_id IN ({placeholders}) AND date >= ?"
            " ORDER BY date, account_id", backend), (*ids, cutoff)))
    out: dict[int, list[dict]] = {aid: [] for aid in ids}
    for row in rows:
        aid = normalize_account_id(row.get("account_id"))
        out.setdefault(aid, []).append(_normalize_equity_row(row))
    return out


def recent_sells_bulk(account_ids: list[int], days: float = 30,
                      db_path: str | None = None,
                      now: datetime | None = None) -> dict[int, list[dict]]:
    """계좌 여러 개의 최근 `days`일 매도 체결을 **연결 1회**로 읽는다(최고 수익 종목용)."""
    ids = [normalize_account_id(aid) for aid in account_ids or []]
    if not ids:
        return {}
    base = now or history_store.kst_now()
    if base.tzinfo is None:
        base = base.replace(tzinfo=KST)
    cutoff = (base - timedelta(days=max(1.0, float(days or 30)))).isoformat(timespec="seconds")
    placeholders = ", ".join("?" for _ in ids)
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_TRADES} WHERE side = 'SELL' AND account_id IN"
            f" ({placeholders}) AND traded_at >= ? ORDER BY traded_at ASC, id ASC", backend),
            (*ids, cutoff)))
    out: dict[int, list[dict]] = {aid: [] for aid in ids}
    for row in rows:
        aid = normalize_account_id(row.get("account_id"))
        out.setdefault(aid, []).append(_normalize_trade(row))
    return out


def day_start_value(account: dict, day: str | None = None,
                    db_path: str | None = None) -> dict:
    """하루 손실 한도의 기준값 — **오늘 이전 마지막 수익률 스냅샷**의 총자산.

    스냅샷이 하나도 없으면 계좌의 초기 시드(기준 원금)를 쓴다. 반환은
    `{value_krw, date}` — `date`가 None이면 시드 기준이다.
    """
    aid = normalize_account_id(account.get("id"))
    today = str(day or kst_today_str())
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT date, total_value_krw FROM {TABLE_EQUITY}"
            " WHERE account_id = ? AND date < ? ORDER BY date DESC LIMIT 1", backend),
            (aid, today)))
    if row and float(row.get("total_value_krw") or 0.0) > 0:
        return {"value_krw": round(float(row["total_value_krw"]), 2),
                "date": str(row.get("date") or "") or None}
    seed = float(account.get("initial_cash_krw") or 0.0)
    return {"value_krw": round(seed, 2), "date": None}


def daily_loss_state(account: dict, current_value_krw: float, day: str | None = None,
                    db_path: str | None = None) -> dict:
    """하루 최대 손실 한도 발동 여부 — 지금 총자산을 **오늘 시작 자산**과 비교한다.

    `daily_loss_limit_pct`가 0이면 `enabled=False`(미사용). 3.0이면 오늘 시작 자산보다
    `-3.0%` 이하로 내려갔을 때 `triggered=True`이고, 실행기는 그날 신규 매수를 막는다.
    기준은 전일 마지막 스냅샷(없으면 시드)이다 — 당일 평가손익을 그대로 보려는 의도다.
    """
    limit = normalize_daily_loss_limit(account.get("daily_loss_limit_pct"))
    start = day_start_value(account, day, db_path)
    baseline = float(start["value_krw"] or 0.0)
    current = float(current_value_krw or 0.0)
    change_pct = (round((current - baseline) / baseline * 100, 2)
                  if baseline > 0 else None)
    triggered = bool(limit > 0 and change_pct is not None and change_pct <= -limit)
    return {
        "enabled": bool(limit > 0),
        "limit_pct": limit,
        "start_value_krw": round(baseline, 2),
        "start_date": start["date"],
        "current_value_krw": round(current, 2),
        "change_pct": change_pct,
        "loss_limit_pct": (-limit if limit > 0 else 0.0),
        "triggered": triggered,
        "reason": "daily_loss_triggered" if triggered else None,
    }


def safety_snapshot(account: dict, current_value_krw: float, day: str | None = None,
                    account_id: Any = None, db_path: str | None = None) -> dict:
    """`/api/paper/status`용 안전장치 한 번에 — 하루 손실 한도 + 승인 대기 수를 연결 1회로 읽는다.

    상태 화면은 25초마다(캐시 만료 시) 불리므로, 두 표를 따로 열면 원격 DB 왕복이 늘어난다.
    반환은 `{"daily_loss": daily_loss_state() 모양, "pending_approvals": n}`.
    """
    aid = normalize_account_id(account_id if account_id is not None else account.get("id"))
    today = str(day or kst_today_str())
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT date, total_value_krw FROM {TABLE_EQUITY}"
            " WHERE account_id = ? AND date < ? ORDER BY date DESC LIMIT 1", backend),
            (aid, today)))
        count_row = _row(conn.execute(_sql(
            f"SELECT COUNT(*) AS n FROM {TABLE_APPROVALS}"
            " WHERE account_id = ? AND status = 'pending'", backend), (aid,)))
    if row and float(row.get("total_value_krw") or 0.0) > 0:
        baseline = round(float(row["total_value_krw"]), 2)
        start_date = str(row.get("date") or "") or None
    else:
        baseline = round(float(account.get("initial_cash_krw") or 0.0), 2)
        start_date = None
    limit = normalize_daily_loss_limit(account.get("daily_loss_limit_pct"))
    current = float(current_value_krw or 0.0)
    change_pct = (round((current - baseline) / baseline * 100, 2) if baseline > 0 else None)
    triggered = bool(limit > 0 and change_pct is not None and change_pct <= -limit)
    return {
        "daily_loss": {
            "enabled": bool(limit > 0),
            "limit_pct": limit,
            "start_value_krw": round(baseline, 2),
            "start_date": start_date,
            "current_value_krw": round(current, 2),
            "change_pct": change_pct,
            "loss_limit_pct": (-limit if limit > 0 else 0.0),
            "triggered": triggered,
            "reason": "daily_loss_triggered" if triggered else None,
        },
        "pending_approvals": int((count_row or {}).get("n") or 0),
    }


# --- 오늘 AI 추천 체크리스트 ----------------------------------------------------


def _normalize_recommendation(row: dict) -> dict:
    out = dict(row)
    out["account_id"] = normalize_account_id(out.get("account_id"))
    out["side"] = str(out.get("side") or "").upper()
    out["ticker"] = str(out.get("ticker") or "").upper()
    for field in ("base_price", "guide_high", "guide_low", "actual_price"):
        out[field] = None if out.get(field) is None else float(out[field])
    for field in ("amount_krw", "shares"):
        out[field] = None if out.get(field) is None else float(out[field])
    out["checked"] = bool(out.get("checked"))
    out["status"] = str(out.get("status") or "pending")
    if out["status"] not in RECOMMENDATION_STATUSES:
        out["status"] = "pending"
    out["trade_id"] = None if out.get("trade_id") is None else int(out["trade_id"])
    return out


def record_recommendations(items: list[dict], day: str | None = None,
                           account_id: Any = ACCOUNT_US,
                           db_path: str | None = None) -> list[dict]:
    """오늘 AI가 뽁은 추천을 체크리스트에 저장한다 — `(계좌, 날짜, 방향, 종목)` 단위 upsert.

    같은 날 다시 실행하면 추천 내용(기준가·가이드가·사유)만 새로 쓰고, 사용자가 이미 체크한
    항목(`done`·`skipped`)의 상태·실제 체결가는 보존한다. 체결된 추천은 `trade_id`도 남긴다.
    반환은 그 날짜·계좌의 전체 체크리스트(매도 먼저, 그다음 매수).
    """
    aid = normalize_account_id(account_id)
    target_day = str(day or kst_today_str())
    stamp = _now()
    rows = [item for item in (items or []) if isinstance(item, dict)]
    with _connection(db_path, write=True) as (conn, backend):
        for item in rows:
            side = str(item.get("side") or "").strip().upper()
            ticker = str(item.get("ticker") or "").strip().upper()
            if side not in ("BUY", "SELL") or not ticker:
                continue
            status = str(item.get("status") or "pending")
            if status not in RECOMMENDATION_STATUSES:
                status = "pending"
            values = {
                "run_id": str(item.get("run_id") or "")[:32],
                "market": str(item.get("market") or account_market(aid))[:8],
                "name": str(item.get("name") or "")[:120],
                "currency": str(item.get("currency") or "USD")[:8],
                "base_price": round(float(item.get("base_price") or 0.0), 4),
                "guide_high": round(float(item.get("guide_high") or 0.0), 4),
                "guide_low": round(float(item.get("guide_low") or 0.0), 4),
                "reason": str(item.get("reason") or "")[:400],
                "ai_source": str(item.get("ai_source") or "")[:32],
                "amount_krw": (None if item.get("amount_krw") is None
                               else round(float(item["amount_krw"]), 2)),
                "shares": (None if item.get("shares") is None
                           else round(float(item["shares"]), 4)),
                "status": status,
                "trade_id": (None if item.get("trade_id") is None
                             else int(item["trade_id"])),
                "updated_at": stamp,
            }
            existing = _row(conn.execute(_sql(
                f"SELECT * FROM {TABLE_RECS} WHERE account_id = ? AND day = ?"
                " AND side = ? AND ticker = ?", backend), (aid, target_day, side, ticker)))
            if existing:
                if str(existing.get("status") or "") in ("done", "skipped"):
                    values["status"] = str(existing["status"])
                    values["trade_id"] = (existing.get("trade_id")
                                         if existing.get("trade_id") is not None
                                         else values["trade_id"])
                assignments = _assignments(values)
                conn.execute(_sql(
                    f"UPDATE {TABLE_RECS} SET {assignments}"
                    " WHERE account_id = ? AND day = ? AND side = ? AND ticker = ?", backend),
                    (*values.values(), aid, target_day, side, ticker))
            else:
                payload = {"account_id": aid, "day": target_day, "side": side,
                           "ticker": ticker, **values, "checked": 0,
                           "actual_price": None, "note": "", "created_at": stamp}
                columns = _columns(payload)
                marks = ", ".join("?" for _ in payload)
                conn.execute(_sql(f"INSERT INTO {TABLE_RECS} ({columns}) VALUES ({marks})",
                                  backend), tuple(payload.values()))
    return list_recommendations(target_day, aid, db_path)


def list_recommendations(day: str | None = None, account_id: Any = ACCOUNT_US,
                         db_path: str | None = None) -> list[dict]:
    """그 날짜·계좌의 AI 추천 체크리스트 — 매도(위험 관리) 먼저, 그다음 매수."""
    aid = normalize_account_id(account_id)
    target_day = str(day or kst_today_str())
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_RECS} WHERE account_id = ? AND day = ?"
            " ORDER BY CASE side WHEN 'SELL' THEN 0 ELSE 1 END, id", backend),
            (aid, target_day)))
    return [_normalize_recommendation(row) for row in rows]


def mark_recommendation(side: Any, ticker: Any, day: str | None = None,
                        account_id: Any = ACCOUNT_US, status: str | None = None,
                        actual_price: Any = None, trade_id: Any = None,
                        note: str | None = None, checked: bool | None = None,
                        db_path: str | None = None) -> dict | None:
    """체크리스트 한 항목의 상태·실제 체결가를 표시한다. 없는 항목이면 None."""
    aid = normalize_account_id(account_id)
    target_day = str(day or kst_today_str())
    token_side = str(side or "").strip().upper()
    sym = str(ticker or "").strip().upper()
    patch: dict = {}
    if status is not None:
        token = str(status or "").strip().lower()
        if token not in RECOMMENDATION_STATUSES:
            raise ValueError("status_invalid")
        patch["status"] = token
    if actual_price is not None:
        price = float(actual_price)
        if price <= 0:
            raise ValueError("price_invalid")
        patch["actual_price"] = round(price, 4)
    if trade_id is not None:
        patch["trade_id"] = int(trade_id)
    if note is not None:
        patch["note"] = str(note)[:300]
    if checked is not None:
        patch["checked"] = 1 if checked else 0
    if not patch:
        return None
    patch["updated_at"] = _now()
    assignments = _assignments(patch)
    with _connection(db_path, write=True) as (conn, backend):
        conn.execute(_sql(
            f"UPDATE {TABLE_RECS} SET {assignments}"
            " WHERE account_id = ? AND day = ? AND side = ? AND ticker = ?", backend),
            (*patch.values(), aid, target_day, token_side, sym))
        row = _row(conn.execute(_sql(
            f"SELECT * FROM {TABLE_RECS} WHERE account_id = ? AND day = ?"
            " AND side = ? AND ticker = ?", backend), (aid, target_day, token_side, sym)))
    return _normalize_recommendation(row) if row else None


# --- Top 3 승인 대기 -------------------------------------------------------


def _normalize_approval(row: dict) -> dict:
    out = dict(row)
    out["account_id"] = normalize_account_id(out.get("account_id"))
    out["user_id"] = int(out.get("user_id") or DEFAULT_USER_ID)
    out["side"] = str(out.get("side") or "").upper()
    out["ticker"] = str(out.get("ticker") or "").upper()
    for field in ("base_price", "fraction"):
        out[field] = float(out.get(field) or 0.0)
    for field in ("amount_krw", "shares"):
        out[field] = None if out.get(field) is None else float(out[field])
    out["trade_id"] = None if out.get("trade_id") is None else int(out["trade_id"])
    out["status"] = str(out.get("status") or "pending")
    if out["status"] not in APPROVAL_STATUSES:
        out["status"] = "pending"
    return out


def create_pending_approvals(items: list[dict], day: str | None = None,
                             account_id: Any = ACCOUNT_US, user_id: int | None = None,
                             db_path: str | None = None,
                             limit: int | None = None) -> list[dict]:
    """Top 3 승인 모드 — 이번 실행의 후보를 `pending`으로 저장한다.

    같은 계좌의 **이전 pending**은 `expired`로 닫는다(새 추천이 그 자리를 대신한다).
    저장하는 후보는 최대 `limit`(기본 3)건이다. 반환은 지금 남은 pending 목록(오래된 순).
    """
    aid = normalize_account_id(account_id)
    uid = int(user_id or DEFAULT_USER_ID)
    target_day = str(day or kst_today_str())
    cap = max(1, min(int(limit or MAX_PENDING_APPROVALS), MAX_PENDING_APPROVALS))
    stamp = _now()
    rows = [item for item in (items or []) if isinstance(item, dict)][:cap]
    with _connection(db_path, write=True) as (conn, backend):
        conn.execute(_sql(
            f"UPDATE {TABLE_APPROVALS} SET status = 'expired', decided_at = ?, updated_at = ?"
            " WHERE account_id = ? AND status = 'pending'", backend),(stamp, stamp, aid))
        for item in rows:
            side = str(item.get("side") or "").strip().upper()
            ticker = str(item.get("ticker") or "").strip().upper()
            if side not in ("BUY", "SELL") or not ticker:
                continue
            payload = {
                "account_id": aid, "user_id": uid, "day": target_day,
                "run_id": str(item.get("run_id") or "")[:32], "side": side,
                "ticker": ticker,
                "market": str(item.get("market") or account_market(aid))[:8],
                "name": str(item.get("name") or "")[:120],
                "currency": str(item.get("currency") or "USD")[:8],
                "base_price": round(float(item.get("base_price") or 0.0), 4),
                "shares": (None if item.get("shares") is None
                           else round(float(item["shares"]), 4)),
                "amount_krw": (None if item.get("amount_krw") is None
                               else round(float(item["amount_krw"]), 2)),
                "fraction": round(float(item.get("fraction") or 1.0), 4),
                "reason": str(item.get("reason") or "")[:400],
                "ai_source": str(item.get("ai_source") or "")[:32],
                "status": "pending", "created_at": stamp, "updated_at": stamp,
            }
            columns = _columns(payload)
            marks = ", ".join("?" for _ in payload)
            conn.execute(_sql(f"INSERT INTO {TABLE_APPROVALS} ({columns}) VALUES ({marks})",
                              backend), tuple(payload.values()))
    return list_pending_approvals(aid, db_path)


def list_pending_approvals(account_id: Any = ACCOUNT_US, db_path: str | None = None,
                           include_decided: bool = False, limit: int = 20) -> list[dict]:
    """그 계좌의 승인 대기 목록 — 기본은 아직 결정하지 않은 `pending`만(오래된 순)."""
    aid = normalize_account_id(account_id)
    n = max(1, min(int(limit or 20), 100))
    where = "" if include_decided else " AND status = 'pending'"
    with _connection(db_path) as (conn, backend):
        rows = _rows(conn.execute(_sql(
            f"SELECT * FROM {TABLE_APPROVALS} WHERE account_id = ?{where}"
            " ORDER BY id DESC LIMIT ?", backend), (aid, n)))
    return [_normalize_approval(row) for row in reversed(rows)]


def pending_approval_count(account_id: Any = ACCOUNT_US, db_path: str | None = None) -> int:
    aid = normalize_account_id(account_id)
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT COUNT(*) AS n FROM {TABLE_APPROVALS}"
            " WHERE account_id = ? AND status = 'pending'", backend), (aid,)))
    return int((row or {}).get("n") or 0)


def get_pending_approval(approval_id: Any, db_path: str | None = None) -> dict | None:
    """승인 항목 하나 — 계좌 확인은 호출부가 한다(남의 승인을 건드리지 않게)."""
    try:
        ident = int(approval_id)
    except (TypeError, ValueError):
        return None
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(f"SELECT * FROM {TABLE_APPROVALS} WHERE id = ?", backend),
                                (ident,)))
    return _normalize_approval(row) if row else None


def decide_pending_approval(approval_id: Any, status: str, account_id: Any = None,
                            trade_id: Any = None, price: Any = None,
                            note: str | None = None,
                            db_path: str | None = None) -> dict | None:
    """승인/건너뛰기 결과를 적는다 — `pending`인 항목만 바꿀 수 있다(중복 체결 방지).

    반환은 갱신된 항목. 항목이 없으면 None, 이미 결정된 항목이면 `ValueError('approval_not_pending')`.
    """
    try:
        ident = int(approval_id)
    except (TypeError, ValueError):
        return None
    token = str(status or "").strip().lower()
    if token not in ("approved", "skipped"):
        raise ValueError("status_invalid")
    stamp = _now()
    with _connection(db_path, write=True) as (conn, backend):
        current = _row(conn.execute(_sql(f"SELECT * FROM {TABLE_APPROVALS} WHERE id = ?",
                                         backend), (ident,)))
        if not current:
            return None
        if account_id is not None and normalize_account_id(current.get("account_id")) \
                != normalize_account_id(account_id):
            return None
        if str(current.get("status") or "") != "pending":
            raise ValueError("approval_not_pending")
        patch = {"status": token, "decided_at": stamp, "updated_at": stamp}
        if trade_id is not None:
            patch["trade_id"] = int(trade_id)
        if price is not None and float(price) > 0:
            patch["base_price"] = round(float(price), 4)
        if note:
            patch["reason"] = (str(current.get("reason") or "") + f" · {str(note)[:120]}")[:400]
        assignments = _assignments(patch)
        conn.execute(_sql(f"UPDATE {TABLE_APPROVALS} SET {assignments} WHERE id = ?", backend),
                     (*patch.values(), ident))
        row = _row(conn.execute(_sql(f"SELECT * FROM {TABLE_APPROVALS} WHERE id = ?", backend),
                                (ident,)))
    return _normalize_approval(row) if row else None


# --- FCM 토큰(체결 푸시 알림 기기) ---------------------------------------------


def register_fcm_token(token: str, platform: str = "android",
                       db_path: str | None = None, user_id: int | None = None) -> dict:
    """앱이 받은 FCM 토큰을 저장하거나 갱신한다(토큰 하나 = 기기 하나, 그 유저 소유).

    같은 토큰이 다시 오면 `updated_at`·`user_id`만 새로 쓴다(재설치·앱 실행마다 동기화해도 행이
    늘지 않음). 다른 닉네임으로 로그인한 기기는 그 유저의 알림을 받도록 소유자가 바뀐다.
    """
    clean = str(token or "").strip()
    if not clean:
        raise ValueError("empty_token")
    if len(clean) > 4096:
        raise ValueError("token_too_long")
    uid = int(user_id or DEFAULT_USER_ID)
    stamp = _now()
    payload = {"token": clean, "platform": str(platform or "").strip()[:32],
               "user_id": uid, "updated_at": stamp}
    with _connection(db_path, write=True) as (conn, backend):
        conn.execute(
            _sql(f"INSERT INTO {TABLE_FCM_TOKENS} (token, user_id, platform, updated_at)"
                 " VALUES (?, ?, ?, ?)"
                 " ON CONFLICT (token) DO UPDATE SET user_id = excluded.user_id,"
                 " platform = excluded.platform, updated_at = excluded.updated_at", backend),
            (payload["token"], payload["user_id"], payload["platform"], payload["updated_at"]),
        )
    return payload


def remove_fcm_token(token: str, db_path: str | None = None,
                     user_id: int | None = None) -> int:
    """토큰 하나를 지운다(알림 끄기·만료 정리). 지운 행 수를 돌려준다.

    `user_id`를 주면 그 유저 소유의 행만 지운다 — 로그인한 유저가 남의 기기 알림을
    꺼 버리지 못하게 하는 방어다. 정리 루프는 `user_id=None`으로 소유자와 무관하게 지운다.
    """
    clean = str(token or "").strip()
    if not clean:
        return 0
    with _connection(db_path, write=True) as (conn, backend):
        if user_id is None:
            cur = conn.execute(_sql(f"DELETE FROM {TABLE_FCM_TOKENS} WHERE token = ?", backend),
                               (clean,))
        else:
            cur = conn.execute(_sql(
                f"DELETE FROM {TABLE_FCM_TOKENS} WHERE token = ? AND user_id = ?", backend),
                (clean, int(user_id)))
        return int(getattr(cur, "rowcount", 0) or 0)


def remove_fcm_tokens(tokens: list[str], db_path: str | None = None) -> int:
    """여러 토큰을 한 번에 지운다(만료 토큰 일괄 정리)."""
    removed = 0
    for token in list(dict.fromkeys(str(t or "").strip() for t in tokens or [])):
        if token:
            removed += remove_fcm_token(token, db_path)
    return removed


def list_fcm_tokens(db_path: str | None = None, user_id: int | None = None) -> list[dict]:
    """등록된 기기 토큰(최신 순). `user_id`를 주면 그 유저의 기기만."""
    with _connection(db_path) as (conn, backend):
        if user_id is None:
            cur = conn.execute(_sql(
                f"SELECT token, user_id, platform, updated_at FROM {TABLE_FCM_TOKENS}"
                " ORDER BY updated_at DESC", backend))
        else:
            cur = conn.execute(_sql(
                f"SELECT token, user_id, platform, updated_at FROM {TABLE_FCM_TOKENS}"
                " WHERE user_id = ? ORDER BY updated_at DESC", backend), (int(user_id),))
        rows = _rows(cur)
    return [{"token": str(row.get("token") or ""),
             "user_id": int(row.get("user_id") or DEFAULT_USER_ID),
             "platform": str(row.get("platform") or ""),
             "updated_at": row.get("updated_at")} for row in rows]


def count_fcm_tokens(db_path: str | None = None, user_id: int | None = None) -> int:
    with _connection(db_path) as (conn, backend):
        if user_id is None:
            row = _row(conn.execute(_sql(f"SELECT COUNT(*) AS n FROM {TABLE_FCM_TOKENS}", backend)))
        else:
            row = _row(conn.execute(_sql(
                f"SELECT COUNT(*) AS n FROM {TABLE_FCM_TOKENS} WHERE user_id = ?", backend),
                (int(user_id),)))
    return int((row or {}).get("n") or 0)


# --- 초기화 -------------------------------------------------------------------


def reset(db_path: str | None = None, initial_cash_krw: float | None = None,
          keep_settings: bool = True, account_id: Any = ACCOUNT_US) -> dict:
    """한 계좌의 포지션·체결·스냅샷을 지우고 새 시드머니로 다시 시작한다.

    다른 계좌는 손대지 않는다. 설정(전략·자동 실행)은 기본으로 유지하고,
    `initial_cash_krw`를 주면 그 값으로 시드머니를 바꾼다. `last_run_*` 날짜는 지워
    오늘 자동 실행이 다시 가능하게 한다.
    """
    aid = normalize_account_id(account_id)
    stamp = _now()
    # 지우기·계좌 갱신·시드 스냅샷을 **연결 1회**로 처리한다(예전엔 연결을 8번 열었다).
    with _connection(db_path, write=True) as (conn, backend):
        _ensure_accounts(conn, backend)
        account = _normalize_account(
            _row(conn.execute(_sql(f"SELECT * FROM {TABLE_ACCOUNT} WHERE id = ?", backend),
                              (aid,))) or _default_account(aid))
        seed = (float(initial_cash_krw) if initial_cash_krw is not None
                else account["initial_cash_krw"])
        for table in (TABLE_POSITIONS, TABLE_TRADES, TABLE_EQUITY, TABLE_DIVIDENDS,
                      TABLE_RECS, TABLE_APPROVALS):
            conn.execute(_sql(f"DELETE FROM {table} WHERE account_id = ?", backend), (aid,))
        conn.execute(
            _sql(f"UPDATE {TABLE_ACCOUNT} SET initial_cash_krw = ?, cash_krw = ?,"
                 " last_run_date = NULL, last_run_us_date = NULL, last_run_kr_date = NULL,"
                 " updated_at = ? WHERE id = ?", backend),
            (seed, seed, stamp, aid),
        )
        conn.execute(
            _sql(f"INSERT INTO {TABLE_EQUITY} (account_id, date, total_value_krw, cash_krw,"
                 " stock_value_krw, return_pct, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                 " ON CONFLICT (account_id, date) DO UPDATE SET"
                 " total_value_krw = excluded.total_value_krw, cash_krw = excluded.cash_krw,"
                 " stock_value_krw = excluded.stock_value_krw, return_pct = excluded.return_pct,"
                 " recorded_at = excluded.recorded_at", backend),
            (aid, kst_today_str(), seed, seed, 0.0, 0.0, stamp),
        )
        stored = _row(conn.execute(_sql(f"SELECT * FROM {TABLE_ACCOUNT} WHERE id = ?", backend),
                                   (aid,)))
    logger.info("모의투자 %s 계좌 초기화: 시드 ₩%.0f", account["market_scope"], seed)
    return _normalize_account(stored or account)


def init_store(db_path: str | None = None, account_id: Any = None,
               user_id: int | None = None) -> dict:
    """유저의 두 계좌를 준비하고(스키마·시드 스냅샷), 지정 계좌(기본 미국)를 돌려준다."""
    uid = int(user_id or DEFAULT_USER_ID)
    with _connection(db_path, write=True) as (conn, backend):
        accounts = _ensure_accounts(conn, backend, uid)
        for aid, account in accounts.items():
            has_equity = _row(conn.execute(_sql(
                f"SELECT id FROM {TABLE_EQUITY} WHERE account_id = ? LIMIT 1", backend), (aid,)))
            if not has_equity:
                conn.execute(
                    _sql(f"INSERT INTO {TABLE_EQUITY} (account_id, date, total_value_krw, cash_krw,"
                         " stock_value_krw, return_pct, recorded_at)"
                         " VALUES (?, ?, ?, ?, ?, ?, ?)"
                         " ON CONFLICT (account_id, date) DO NOTHING", backend),
                    (aid, kst_today_str(), account["cash_krw"], account["cash_krw"], 0.0, 0.0,
                     _now()),
                )
    if not accounts:
        # 계정이 삭제된 유저(토큰만 남은 기기) — 계좌를 되살리지 않고 알린다.
        raise ValueError("user_not_found")
    target = normalize_account_id(account_id) if account_id is not None else None
    if target is None or target not in accounts:
        target = next((aid for aid, acc in accounts.items()
                       if acc["market_scope"] == "US"), next(iter(accounts)))
    return accounts[target]


def _user_exists(conn, backend: str, user_id: int) -> bool:
    """`paper_users`에 그 유저 행이 있는지 — 아주 오래된 스키마(사용자 표 없음)면 True."""
    try:
        row = _row(conn.execute(_sql(
            f"SELECT id FROM {TABLE_USERS} WHERE id = ?", backend), (int(user_id),)))
    except Exception as exc:  # 사용자 표가 없는 저장소 — 예전처럼 계좌를 만든다
        logger.warning("사용자 행 확인 실패(계좌 생성은 그대로): %s: %s",
                       type(exc).__name__, str(exc)[:120])
        return True
    return bool(row)


def _next_account_id(conn, backend: str) -> int:
    """새 계좌 행에 쓸 id — id는 AUTOINCREMENT가 아니라 직접 정한다(SQLite·Postgres 공통)."""
    row = _row(conn.execute(_sql(f"SELECT COALESCE(MAX(id), 0) AS m FROM {TABLE_ACCOUNT}", backend)))
    return int((row or {}).get("m") or 0) + 1


def _ensure_accounts(conn, backend: str, user_id: int | None = None) -> dict[int, dict]:
    """한 유저의 미국·한국 계좌 행을 보장하고 `{account_id: 계좌}`를 돌려준다(연결 안에서 한 번만).

    기본 관리자(user 1)는 예전 그대로 id 1(US)·2(KR)를 쓴다. 다른 유저는 비어 있는 다음 id를
    받아 두 계좌를 새로 만든다(기존 행은 절대 건드리지 않는다).
    """
    uid = int(user_id or DEFAULT_USER_ID)
    columns = ("id", "user_id", "market_scope", "initial_cash_krw", "cash_krw", "markets",
               "strategy", "custom_prompt", "auto_mode", "buy_prompt", "sell_prompt",
               "auto_enabled", "last_run_date", "last_run_us_date",
               "last_run_kr_date", "allow_min_one_share", "allow_trade_edit", "auto_grant_enabled",
               "auto_grant_krw", "auto_grant_day", "last_auto_grant_ym",
               "created_at", "updated_at")
    if uid == DEFAULT_USER_ID:
        # 하위 호환: 예전 계좌 두 행을 그대로(user 1 소유로) 보장한다.
        defaults = [_default_account(aid) for aid in ACCOUNTS]
        row_sql = "(" + ", ".join("?" for _ in columns) + ")"
        conn.execute(
            _sql(f"INSERT INTO {TABLE_ACCOUNT} ({', '.join(columns)})"
                 f" VALUES {', '.join(row_sql for _ in defaults)}"
                 " ON CONFLICT (id) DO NOTHING", backend),
            tuple(default[column] for default in defaults for column in columns),
        )
        conn.execute(_sql(f"UPDATE {TABLE_ACCOUNT} SET user_id = ? WHERE id IN (?, ?)"
                          " AND (user_id IS NULL OR user_id = 0)", backend),
                     (DEFAULT_USER_ID, ACCOUNT_US, ACCOUNT_KR))

    rows = _rows(conn.execute(_sql(
        f"SELECT * FROM {TABLE_ACCOUNT} WHERE user_id = ? ORDER BY id", backend), (uid,)))
    if not rows and uid != DEFAULT_USER_ID and not _user_exists(conn, backend, uid):
        # 관리자가 지운 계정 — 계좌를 다시 만들지 않는다(삭제가 되살아나지 않게).
        logger.info("삭제된 모의투자 유저의 계좌 요청: #%s → 재생성하지 않음", uid)
        return {}
    found = [_normalize_account(row) for row in rows]
    by_market = {acc["market_scope"]: acc for acc in found}
    for scope in ("US", "KR"):
        if scope in by_market:
            continue
        aid = _next_account_id(conn, backend)
        account = _default_account(aid, market=scope, user_id=uid)
        conn.execute(
            _sql(f"INSERT INTO {TABLE_ACCOUNT} ({', '.join(columns)})"
                 f" VALUES ({', '.join('?' for _ in columns)})", backend),
            tuple(account[column] for column in columns),
        )
        by_market[scope] = account
    ordered = {by_market["US"]["id"]: by_market["US"], by_market["KR"]["id"]: by_market["KR"]}
    return ordered


def ensure_accounts(db_path: str | None = None,
                    user_id: int | None = None) -> dict[int, dict]:
    """유저의 두 계좌 행을 **연결 1회**로 준비해 돌려준다(`init_store`의 계좌 조회를 대신).

    `/api/paper/configure`처럼 계좌 한 행만 필요한 호출이 예전 `init_store`(연결 5번)를
    거치면 원격 PostgreSQL에서 10초 넘게 걸렸다. 행만 필요하면 이 함수를 쓴다.
    """
    with _connection(db_path, write=True) as (conn, backend):
        return _ensure_accounts(conn, backend, user_id)


def account_id_for(user_id: int, market: str, db_path: str | None = None) -> int:
    """유저 + 시장(`"US"`/`"KR"`) → 계좌 id(그 유저의 계좌가 없으면 만든다)."""
    scope = str(market or "").strip().upper()
    if scope not in ACCOUNT_MARKETS.values():
        raise ValueError("market_invalid")
    accounts = ensure_accounts(db_path, user_id)
    for aid, account in accounts.items():
        if account["market_scope"] == scope:
            return aid
    if not accounts:
        raise ValueError("user_not_found")
    raise ValueError("market_invalid")


def accounts_for_user(db_path: str | None = None, user_id: int | None = None) -> dict[str, dict]:
    """유저의 계좌 두 개를 `{"US": 계좌, "KR": 계좌}`로 돌려준다."""
    return {acc["market_scope"]: acc for acc in ensure_accounts(db_path, user_id).values()}


def accounts_bulk(db_path: str | None = None, include_users: bool = False) -> dict:
    """모든 유저의 계좌·보유 종목을 **연결 1회**로 읽는다(랭킹용).

    반환: `{"accounts": {user_id: {account_id: 계좌}}, "positions": {account_id: [포지션]}}`.
    사용자 행(닉네임)은 `paper_auth.list_users`가 따로 주지만, `include_users=True`면 같은
    연결에서 읽어 `users`에 넣는다(원격 DB 왕복을 한 번 줄인다).
    """
    with _connection(db_path) as (conn, backend):
        users = None
        if include_users:
            try:
                users = _rows(conn.execute(_sql(
                    f"SELECT id, nickname, is_admin, created_at, last_login_at"
                    f" FROM {TABLE_USERS} ORDER BY is_admin DESC, id", backend)))
            except Exception as exc:  # 사용자 테이블이 아직 없으면 호출부가 따로 읽는다
                logger.warning("랭킹용 사용자 조회 실패: %s: %s",
                               type(exc).__name__, str(exc)[:120])
                users = None
        rows = _rows(conn.execute(_sql(f"SELECT * FROM {TABLE_ACCOUNT} ORDER BY user_id, id",
                                      backend)))
        accounts: dict[int, dict[int, dict]] = {}
        for row in rows:
            account = _normalize_account(row)
            accounts.setdefault(account["user_id"], {})[account["id"]] = account
        positions: dict[int, list[dict]] = {}
        for row in _rows(conn.execute(_sql(
                f"SELECT * FROM {TABLE_POSITIONS} ORDER BY account_id, id", backend))):
            aid = normalize_account_id(row.get("account_id"))
            positions.setdefault(aid, []).append(_normalize_position(row))
    return {"accounts": accounts, "positions": positions, "storage_backend": backend,
            "users": users, "queried_at": _now()}


# --- 주식 질문 일일 사용량 -------------------------------------------------------


def daily_usage(day: str, usage_key: str, db_path: str | None = None) -> int:
    """그 날짜·키의 오늘 사용 횟수(없으면 0)."""
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(
            f"SELECT count FROM {TABLE_ASK_USAGE} WHERE day = ? AND usage_key = ?", backend),
            (str(day), str(usage_key))))
    return int((row or {}).get("count") or 0)


def claim_daily_usage(day: str, keys: list[str], limit: int = 1,
                      db_path: str | None = None) -> tuple[bool, str | None]:
    """키들 중 하나라도 그날 한도를 찼으면 `(False, 찬 키)`, 아니면 모두 +1 하고 `(True, None)`.

    주식 질문의 '일반 사용자 하루 1회' 제한에 쓴다. 자기 전에 같은 날 자정이 지난 옛 행은
    지워 표가 무한히 커지지 않게 한다(KST 날짜 기준·기본 7일 보관).
    """
    keys = [str(key) for key in keys if str(key or "").strip()]
    if not keys:
        return True, None
    with _connection(db_path, write=True) as (conn, backend):
        counts: dict[str, int] = {}
        for key in keys:
            row = _row(conn.execute(_sql(
                f"SELECT count FROM {TABLE_ASK_USAGE} WHERE day = ? AND usage_key = ?",
                backend), (str(day), key)))
            counts[key] = int((row or {}).get("count") or 0)
            if counts[key] >= int(limit):
                return False, key
        stamp = _now()
        for key in keys:
            conn.execute(_sql(
                f"INSERT INTO {TABLE_ASK_USAGE} (day, usage_key, count, updated_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT (day, usage_key) DO UPDATE SET count = excluded.count,"
                " updated_at = excluded.updated_at", backend),
                (str(day), key, counts[key] + 1, stamp))
        try:  # 오래된 날짜 정리(실패해도 카운트는 이미 반영됐다)
            cutoff = (datetime.fromisoformat(str(day)) - timedelta(days=7)).date().isoformat()
            conn.execute(_sql(f"DELETE FROM {TABLE_ASK_USAGE} WHERE day < ?", backend), (cutoff,))
        except Exception as exc:
            logger.warning("주식 질문 사용량 정리 실패: %s: %s", type(exc).__name__, str(exc)[:120])
    return True, None


def release_daily_usage(day: str, keys: list[str], db_path: str | None = None) -> None:
    """차감한 사용 횟수를 되돌린다 — 종목을 못 찾은(404) 요청은 횟수를 쓰지 않게."""
    keys = [str(key) for key in keys if str(key or "").strip()]
    if not keys:
        return
    try:
        with _connection(db_path, write=True) as (conn, backend):
            for key in keys:
                conn.execute(_sql(
                    f"UPDATE {TABLE_ASK_USAGE} SET count = CASE WHEN count > 0 THEN count - 1 ELSE 0 END"
                    " WHERE day = ? AND usage_key = ?", backend), (str(day), key))
    except Exception as exc:
        logger.warning("주식 질문 사용량 되돌리기 실패: %s: %s", type(exc).__name__, str(exc)[:120])


# --- 계정 삭제 ----------------------------------------------------------------


def _affected(cursor) -> int:
    """DELETE/UPDATE가 건드린 행 수(SQLite·Postgres 공통, 모르면 0)."""
    return int(getattr(cursor, "rowcount", 0) or 0)


def account_owner(account_id: Any, db_path: str | None = None) -> dict | None:
    """계좌 id → 그 계좌의 주인 — `{account_id, market_scope, user_id, nickname, is_admin}`.

    계좌가 없으면 None. 관리자 판단은 `paper_users.is_admin`과 기본 관리자(1)를 함께 본다
    (사용자 행이 없어도 기본 관리자 계좌는 관리자 계좌다).
    """
    try:
        aid = normalize_account_id(account_id)
    except ValueError:
        return None
    with _connection(db_path) as (conn, backend):
        row = _row(conn.execute(_sql(f"SELECT * FROM {TABLE_ACCOUNT} WHERE id = ?", backend),
                                (aid,)))
        if not row:
            return None
        account = _normalize_account(row)
        uid = int(account.get("user_id") or DEFAULT_USER_ID)
        user = None
        try:
            user = _row(conn.execute(_sql(
                f"SELECT id, nickname, is_admin FROM {TABLE_USERS} WHERE id = ?", backend), (uid,)))
        except Exception as exc:  # 사용자 표가 아직 없으면 계좌 정보만으로 판단한다
            logger.warning("계좌 주인 조회 실패: %s: %s", type(exc).__name__, str(exc)[:120])
            user = None
    return {
        "account_id": int(account["id"]),
        "market_scope": account["market_scope"],
        "user_id": uid,
        "nickname": str((user or {}).get("nickname") or ""),
        "is_admin": bool((user or {}).get("is_admin")) or uid == DEFAULT_USER_ID,
        "has_user_row": bool(user),
    }


def deleted_user_floor(db_path: str | None = None) -> int:
    """지워진 유저 id의 최고값(`paper_settings.paper_deleted_user_id`) — 새 유저 id는 이보다 크다."""
    try:
        with _connection(db_path) as (conn, backend):
            row = _row(conn.execute(_sql(
                f"SELECT value FROM {TABLE_SETTINGS} WHERE key = ?", backend),
                (DELETED_USER_SETTING,)))
    except Exception:  # 설정 표가 아직 없으면 0
        return 0
    try:
        return int(str((row or {}).get("value") or 0))
    except (TypeError, ValueError):
        return 0


def _bump_deleted_user_floor(conn, backend: str, user_id: int) -> None:
    try:
        row = _row(conn.execute(_sql(
            f"SELECT value FROM {TABLE_SETTINGS} WHERE key = ?", backend),
            (DELETED_USER_SETTING,)))
        current = int(str((row or {}).get("value") or 0) or 0)
        if current >= int(user_id):
            return
        conn.execute(_sql(
            f"INSERT INTO {TABLE_SETTINGS} (key, value, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value,"
            " updated_at = excluded.updated_at", backend),
            (DELETED_USER_SETTING, str(int(user_id)), _now()))
    except Exception as exc:  # 설정 표가 없으면 그냥 넘긴다(id 재사용 가능성만 남는다)
        logger.warning("삭제 유저 id 기록 실패: %s: %s", type(exc).__name__, str(exc)[:120])


def delete_user_accounts(user_id: int, db_path: str | None = None) -> dict:
    """한 유저의 모의투자 계정을 **통째로** 지운다(연결 1회 트랜잭션).

    카지막 계정 행뿐 아니라 그 계좌들에 붙은 보유·체결·수익률 스냅샷·FCM 기기 토큰과
    `paper_users` 행까지 같은 트랜잭션에서 지운다. 사용자 행을 지우므로 리더보드·자동
    매매 목록에서 다시 나타나지 않고, `_ensure_accounts`도 삭제된 유저의 계좌를 다시
    만들지 않는다(토큰만 남은 기기는 401 - `user_not_found`).
    중간에 하나라도 실패하면 전부 롤백된다.
    """
    uid = int(user_id)
    with _connection(db_path, write=True) as (conn, backend):
        account_ids = [int(row["id"]) for row in _rows(conn.execute(_sql(
            f"SELECT id FROM {TABLE_ACCOUNT} WHERE user_id = ? ORDER BY id", backend), (uid,)))]
        deleted = {"accounts": 0, "positions": 0, "trades": 0, "equity": 0,
                   "fcm_tokens": 0, "users": 0, "grants": 0, "dividends": 0,
                   "recommendations": 0, "approvals": 0}
        if account_ids:
            placeholders = ", ".join("?" for _ in account_ids)
            for table, key in ((TABLE_POSITIONS, "positions"), (TABLE_TRADES, "trades"),
                               (TABLE_EQUITY, "equity"), (TABLE_DIVIDENDS, "dividends"),
                               (TABLE_RECS, "recommendations"),
                               (TABLE_APPROVALS, "approvals")):
                deleted[key] = _affected(conn.execute(_sql(
                    f"DELETE FROM {table} WHERE account_id IN ({placeholders})", backend),
                    tuple(account_ids)))
            deleted["accounts"] = _affected(conn.execute(
                _sql(f"DELETE FROM {TABLE_ACCOUNT} WHERE user_id = ?", backend), (uid,)))
        deleted["fcm_tokens"] = _affected(conn.execute(
            _sql(f"DELETE FROM {TABLE_FCM_TOKENS} WHERE user_id = ?", backend), (uid,)))
        try:  # 관리자가 지급한 시드 기록도 그 계정의 것만 지운다
            deleted["grants"] = _affected(conn.execute(
                _sql(f"DELETE FROM {TABLE_GRANTS} WHERE user_id = ?", backend), (uid,)))
        except Exception as exc:  # 지급 표가 없는 아주 오래된 저장소
            logger.warning("시드 지급 기록 삭제 실패: %s: %s", type(exc).__name__, str(exc)[:120])
        try:
            deleted["users"] = _affected(conn.execute(
                _sql(f"DELETE FROM {TABLE_USERS} WHERE id = ?", backend), (uid,)))
        except Exception as exc:  # 사용자 표가 없는 아주 오래된 저장소 — 계좌만 지운다
            logger.warning("사용자 행 삭제 실패: %s: %s", type(exc).__name__, str(exc)[:120])
        if deleted["users"]:
            # 지운 유저 id를 다시 쓰지 않는다 — 남은 옛 토큰이 새 사람의 계정을 가리키지 않게.
            _bump_deleted_user_floor(conn, backend, uid)
    logger.info("모의투자 계정 삭제: #%s 계좌=%s 삭제=%s", uid, account_ids, deleted)
    return {"user_id": uid, "account_ids": account_ids, "deleted": deleted}


# --- 관리자 시드 지급 ---------------------------------------------------------


def _grant_row(row: dict | None) -> dict | None:
    """`paper_admin_grants` 한 행 → 화면용 dict(숫자는 float/정수로 정리)."""
    if not row:
        return None
    data = dict(row)
    return {
        "id": int(data.get("id") or 0),
        "user_id": int(data.get("user_id") or 0),
        "account_id": normalize_account_id(data.get("account_id")),
        "market": str(data.get("market") or "US").strip().upper(),
        "amount_krw": round(float(data.get("amount_krw") or 0.0), 2),
        "cash_krw": round(float(data.get("cash_krw") or 0.0), 2),
        "initial_cash_krw": round(float(data.get("initial_cash_krw") or 0.0), 2),
        "memo": str(data.get("memo") or ""),
        "admin_id": int(data["admin_id"]) if data.get("admin_id") is not None else None,
        "created_at": data.get("created_at"),
    }


def grant_cash(user_id: int, market: str = "US", amount_krw: float = 0.0,
               memo: str | None = None, admin_id: int | None = None,
               db_path: str | None = None) -> dict:
    """관리자가 한 계좌에 **현금 보너스**를 준다 — 현금과 기준 원금을 함께 올린다.

    `initial_cash_krw`(수익률의 기준 원금)도 같은 금액만큼 올려야, 보너스를 받은 계좌의
    수익률이 거짓 `+100%`로 부풀지 않는다. 지급 내역은 `paper_admin_grants`에 남긴다.
    검증: 금액은 1천 원 ~ 10억 원, 시장은 US/KR, 없는 유저·계좌는 `ValueError`.
    """
    uid = int(user_id)
    scope = str(market or "").strip().upper()
    if scope not in ACCOUNT_MARKETS.values():
        raise ValueError("market_invalid")
    try:
        amount = float(amount_krw)
    except (TypeError, ValueError):
        raise ValueError("grant_amount_invalid") from None
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("grant_amount_invalid")
    if amount < MIN_GRANT_KRW or amount > MAX_GRANT_KRW:
        raise ValueError("grant_amount_out_of_range")
    amount = round(amount, 2)
    accounts = ensure_accounts(db_path, uid)
    if not accounts:
        raise ValueError("user_not_found")
    account = next((acc for acc in accounts.values() if acc["market_scope"] == scope), None)
    if account is None:
        raise ValueError("market_invalid")
    aid = int(account["id"])
    stamp = _now()
    note = " ".join(str(memo or "").split())[:200]
    with _connection(db_path, write=True) as (conn, backend):
        current = _normalize_account(
            _row(conn.execute(_sql(f"SELECT * FROM {TABLE_ACCOUNT} WHERE id = ?", backend),
                              (aid,))) or account)
        cash = round(float(current["cash_krw"]) + amount, 2)
        initial = round(float(current["initial_cash_krw"]) + amount, 2)
        conn.execute(
            _sql(f"UPDATE {TABLE_ACCOUNT} SET cash_krw = ?, initial_cash_krw = ?, updated_at = ?"
                 " WHERE id = ?", backend),
            (cash, initial, stamp, aid),
        )
        conn.execute(
            _sql(f"INSERT INTO {TABLE_GRANTS} (user_id, account_id, market, amount_krw, cash_krw,"
                 " initial_cash_krw, memo, admin_id, created_at)"
                 " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", backend),
            (uid, aid, scope, amount, cash, initial, note,
             int(admin_id) if admin_id is not None else None, stamp),
        )
        grant = _grant_row(_row(conn.execute(_sql(
            f"SELECT * FROM {TABLE_GRANTS} WHERE account_id = ? ORDER BY id DESC LIMIT 1",
            backend), (aid,))))
    logger.info("모의투자 시드 지급: #%s %s +₩%.0f → 현금 ₩%.0f (관리자 #%s)",
                uid, scope, amount, cash, admin_id)
    return {
        "user_id": uid, "account_id": aid, "market": scope, "amount_krw": amount,
        "cash_krw": cash, "initial_cash_krw": initial, "memo": note,
        "grant": grant, "created_at": stamp,
    }


def list_grants(db_path: str | None = None, limit: int = 20,
                user_id: int | None = None) -> list[dict]:
    """최근 시드 지급 내역(최신이 앞) — 관리자 페이지의 '지급 기록'."""
    count = max(1, min(int(limit or 20), 200))
    sql = f"SELECT * FROM {TABLE_GRANTS}"
    params: tuple = ()
    if user_id is not None:
        sql += " WHERE user_id = ?"
        params = (int(user_id),)
    sql += " ORDER BY id DESC LIMIT ?"
    with _connection(db_path) as (conn, backend):
        try:
            rows = _rows(conn.execute(_sql(sql, backend), (*params, count)))
        except Exception as exc:  # 아주 오래된 저장소에 표가 없으면 빈 목록
            logger.warning("시드 지급 내역 조회 실패: %s: %s", type(exc).__name__, str(exc)[:120])
            return []
    return [item for item in (_grant_row(row) for row in rows) if item]


# --- 월 정기 자동 시드 (v2.23) -------------------------------------------------


def auto_grant_ym(value: datetime | None = None) -> str:
    """지급 중복 판정용 기준 월(`YYYY-MM`, KST)."""
    now = value or history_store.kst_now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now.astimezone(KST).strftime("%Y-%m")


def auto_grant_due(account: dict, now: datetime | None = None) -> bool:
    """이 계좌에 지금 자동 시드를 지급해야 하나 — 켜져 있고, 지급일이 됐고, 이번 달에 아직 안 줬으면 True.

    지급일이 지난 뒤에 서버가 잠들었다 깨어나도(또는 하루 걸러 돌아도) 그 달 몫을 한 번은 준다.
    지급일은 1~28일이라 2월에도 빠지지 않는다. 금액이 0이거나 범위를 벗어나면 지급하지 않는다.
    """
    if not account or not account.get("auto_grant_enabled"):
        return False
    amount = float(account.get("auto_grant_krw") or 0.0)
    if amount < MIN_GRANT_KRW or amount > MAX_GRANT_KRW:
        return False
    base = now or history_store.kst_now()
    if base.tzinfo is None:
        base = base.replace(tzinfo=KST)
    base = base.astimezone(KST)
    day = normalize_auto_grant_day(account.get("auto_grant_day"))
    if base.day < day:
        return False
    last = str(account.get("last_auto_grant_ym") or "").strip()[:7]
    return last != base.strftime("%Y-%m")


def run_auto_grants(now: datetime | None = None, db_path: str | None = None) -> list[dict]:
    """월 정기 자동 시드를 지급할 차례인 계좌에 **한 번씩** 지급한다(연결 1회).

    - 현금과 기준 원금(`initial_cash_krw`)을 같은 금액만큼 올린다 — 관리자 보너스와 같은 규칙이라
      수익률이 거짓으로 부풀지 않는다.
    - `last_auto_grant_ym`(YYYY-MM)을 함께 써서 같은 달에 두 번 지급되지 않는다(재기동·동시 실행 포함:
      쓰기 연결이 직렬화되고, 안에서 행을 다시 읽어 한 번 더 확인한다).
    - 지급 내역은 `paper_admin_grants`에 `memo="월 정기 자동 시드"`, `admin_id=None`으로 남는다.
    반환은 이번에 지급한 계좌별 결과 목록(없으면 빈 목록).
    """
    stamp_now = now or history_store.kst_now()
    if stamp_now.tzinfo is None:
        stamp_now = stamp_now.replace(tzinfo=KST)
    ym = auto_grant_ym(stamp_now)
    granted: list[dict] = []
    with _connection(db_path, write=True) as (conn, backend):
        rows = _rows(conn.execute(_sql(f"SELECT * FROM {TABLE_ACCOUNT}", backend)))
        stamp = _now()
        for row in rows:
            account = _normalize_account(row)
            # 연결 안에서 최신 행을 다시 보고 판단한다(다른 프로세스가 방금 지급했을 수 있다).
            fresh = _row(conn.execute(_sql(f"SELECT * FROM {TABLE_ACCOUNT} WHERE id = ?", backend),
                                      (int(account["id"]),)))
            account = _normalize_account(fresh) if fresh else account
            if not auto_grant_due(account, stamp_now):
                continue
            amount = round(float(account["auto_grant_krw"]), 2)
            cash = round(float(account["cash_krw"]) + amount, 2)
            initial = round(float(account["initial_cash_krw"]) + amount, 2)
            conn.execute(
                _sql(f"UPDATE {TABLE_ACCOUNT} SET cash_krw = ?, initial_cash_krw = ?,"
                     " last_auto_grant_ym = ?, updated_at = ? WHERE id = ?", backend),
                (cash, initial, ym, stamp, int(account["id"])),
            )
            conn.execute(
                _sql(f"INSERT INTO {TABLE_GRANTS} (user_id, account_id, market, amount_krw,"
                     " cash_krw, initial_cash_krw, memo, admin_id, created_at)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", backend),
                (int(account["user_id"]), int(account["id"]), account["market_scope"], amount,
                 cash, initial, AUTO_GRANT_MEMO, None, stamp),
            )
            granted.append({
                "user_id": int(account["user_id"]), "account_id": int(account["id"]),
                "market": account["market_scope"], "amount_krw": amount, "cash_krw": cash,
                "initial_cash_krw": initial, "ym": ym, "memo": AUTO_GRANT_MEMO,
            })
            logger.info("월 정기 자동 시드 지급: user #%s %s +₩%.0f (%s) → 현금 ₩%.0f",
                        account["user_id"], account["market_scope"], amount, ym, cash)
    return granted


# --- 알림 설정(유저별) ---------------------------------------------------------


def _push_prefs_key(user_id: Any = None) -> str:
    return f"{PUSH_PREFS_SETTING}:{int(user_id or DEFAULT_USER_ID)}"


def push_prefs(user_id: Any = None, db_path: str | None = None) -> dict:
    """유저의 알림 설정 — `{"price_alert": True}`. 저장된 값이 없거나 깨졌으면 기본값."""
    prefs = {"price_alert": bool(DEFAULT_PRICE_ALERT)}
    try:
        with _connection(db_path) as (conn, backend):
            row = _row(conn.execute(_sql(f"SELECT value FROM {TABLE_SETTINGS} WHERE key = ?",
                                         backend), (_push_prefs_key(user_id),)))
    except Exception as exc:  # 설정 표가 아직 없으면 기본값
        logger.warning("알림 설정 조회 실패: %s: %s", type(exc).__name__, str(exc)[:120])
        return prefs
    raw = str((row or {}).get("value") or "").strip()
    if not raw:
        return prefs
    try:
        stored = json.loads(raw)
    except (TypeError, ValueError):
        return prefs
    if isinstance(stored, dict) and "price_alert" in stored:
        prefs["price_alert"] = bool(stored["price_alert"])
    return prefs


def set_push_prefs(user_id: Any = None, price_alert: Any = None,
                  db_path: str | None = None) -> dict:
    """알림 설정 저장 — 지금 값에 바꾼 항목만 덮어쓴다(다른 설정은 유지)."""
    prefs = push_prefs(user_id, db_path)
    if price_alert is not None:
        prefs["price_alert"] = bool(price_alert)
    payload = json.dumps(prefs, ensure_ascii=False)
    with _connection(db_path, write=True) as (conn, backend):
        conn.execute(
            _sql(f"INSERT INTO {TABLE_SETTINGS} (key, value, updated_at) VALUES (?, ?, ?)"
                 " ON CONFLICT (key) DO UPDATE SET value = excluded.value,"
                 " updated_at = excluded.updated_at", backend),
            (_push_prefs_key(user_id), payload, _now()),
        )
    return prefs


def price_alert_enabled(user_id: Any = None, db_path: str | None = None) -> bool:
    """이 유저가 매수·매도 가격 안내 알림을 켜 두었나."""
    return bool(push_prefs(user_id, db_path).get("price_alert"))


def _recent_per_account(conn, backend: str, table: str, order_column: str, limit: int,
                        normalize=None, account_ids: list[int] | None = None) -> dict[int, list[dict]]:
    """지정 계좌들의 최근 N행 — 윈도 함수 한 번으로 계좌별 LIMIT을 맞춘다.

    계좌마다 따로 읽으면 원격 PostgreSQL 왕복이 두 배(0.5초×2)가 되므로 한 번에 읽는다.
    반환은 `account_id` → 행 목록(최신이 앞). 윈도 함수가 없는 아주 오래된 SQLite에서는
    계좌별 조회로 물러난다(결과는 같다).
    """
    ids = [int(aid) for aid in (account_ids or ACCOUNTS)]
    sql = (f"SELECT * FROM (SELECT {table}.*, ROW_NUMBER() OVER"
           f" (PARTITION BY account_id ORDER BY {order_column} DESC) AS rn"
           f" FROM {table}) AS t WHERE rn <= ? ORDER BY account_id, rn")
    try:
        rows = _rows(conn.execute(_sql(sql, backend), (limit,)))
    except Exception as exc:  # pragma: no cover - 표준 sqlite3는 윈도 함수를 지원
        logger.warning("%s 최근 행 조회 실패 → 계좌별 조회로 대체: %s: %s",
                       table, type(exc).__name__, str(exc)[:120])
        rows = []
        for aid in ids:
            rows.extend(_rows(conn.execute(_sql(
                f"SELECT * FROM {table} WHERE account_id = ?"
                f" ORDER BY {order_column} DESC LIMIT ?", backend), (aid, limit))))
    out: dict[int, list[dict]] = {aid: [] for aid in ids}
    for row in rows:
        data = dict(row)
        data.pop("rn", None)  # 윈도 함수가 붙인 순번은 응답에 넣지 않는다
        aid = normalize_account_id(data.get("account_id"))
        if aid not in out:
            continue
        out.setdefault(aid, []).append(normalize(data) if normalize else data)
    return out


def snapshot(limit_trades: int = 40, limit_equity: int = 180,
             db_path: str | None = None, user_id: int | None = None) -> dict:
    """두 계좌의 화면 데이터를 **DB 연결 1회**로 모아 온다(`/api/paper/status`용).

    왜 필요한가
    -----------
    상태 화면 하나가 계좌별 조회 함수(`get_account`·`list_positions`·`realized_pnl`·
    `recent_trades`·`equity_history`)를 5번씩 부르고 `init_store`까지 거치면 연결을
    **14번** 열었다. 렌더 무료 인스턴스에서 Neon PostgreSQL까지 연결 한 번이 1초 안팎이라
    탭을 누를 때마다 **약 19초**를 기다렸다. 화면이 한 번에 그리는 것을 같은 연결·같은
    시점에서 읽어 연결을 1번으로 줄인다.

    반환: `accounts`·`positions`·`realized`·`trades`·`equity`를 `account_id` 키로 나눈 dict와
    `storage_backend`·`queried_at`. 값의 모양은 개별 조회 함수와 같다(정규화 동일).
    계좌 행·시드 스냅샷이 없으면 이 연결 안에서 만들어 둔다(기존 `init_store`와 같은 결과).
    `user_id`를 주면 **그 유저의 두 계좌만** 읽는다(기본 관리자 1).
    """
    trades_n = max(1, min(int(limit_trades or 40), 500))
    equity_n = max(1, min(int(limit_equity or 180), 1000))
    with _connection(db_path, write=True) as (conn, backend):
        # 1) 그 유저의 두 계좌 행을 보장한다 — 한 문장으로 넣어 왕복을 한 번만 쓴다.
        accounts = _ensure_accounts(conn, backend, user_id)
        if not accounts:
            raise ValueError("user_not_found")
        account_ids = list(accounts)

        # 2) 보유 종목 — 그 유저의 두 계좌만(account_id로 나뉜다).
        positions: dict[int, list[dict]] = {aid: [] for aid in account_ids}
        placeholders = ", ".join("?" for _ in account_ids)
        for row in _rows(conn.execute(_sql(
                f"SELECT * FROM {TABLE_POSITIONS} WHERE account_id IN ({placeholders})"
                " ORDER BY account_id, id", backend), tuple(account_ids))):
            aid = normalize_account_id(row.get("account_id"))
            positions.setdefault(aid, []).append(_normalize_position(row))

        # 3) 계좌별 실현손익 합계 — 한 요청으로 묶는다.
        realized: dict[int, float] = {aid: 0.0 for aid in account_ids}
        for row in _rows(conn.execute(_sql(
                f"SELECT account_id, COALESCE(SUM(realized_pnl_krw), 0) AS total"
                f" FROM {TABLE_TRADES} WHERE side = 'SELL' AND account_id IN ({placeholders})"
                " GROUP BY account_id", backend), tuple(account_ids))):
            aid = normalize_account_id(row.get("account_id"))
            realized[aid] = round(float(row.get("total") or 0.0), 2)

        # 4-1) 계좌별 누적 세후 배당금 — 배당 표가 없는 옛 저장소는 0으로 본다.
        dividend: dict[int, float] = {aid: 0.0 for aid in account_ids}
        try:
            for row in _rows(conn.execute(_sql(
                    f"SELECT account_id, COALESCE(SUM(net_krw), 0) AS total"
                    f" FROM {TABLE_DIVIDENDS} WHERE account_id IN ({placeholders})"
                    " GROUP BY account_id", backend), tuple(account_ids))):
                aid = normalize_account_id(row.get("account_id"))
                dividend[aid] = round(float(row.get("total") or 0.0), 2)
        except Exception as exc:  # 표가 없거나 권한이 없는 저장소
            logger.warning("배당 합계 조회 실패: %s: %s", type(exc).__name__, str(exc)[:120])

        # 4) 최근 체결·수익률 스냅샷 — 계좌별 LIMIT을 윈도 함수 한 번으로 맞춘다.
        #    (계좌마다 따로 읽으면 원격 DB 왕복이 두 배가 된다)
        trades = _recent_per_account(conn, backend, TABLE_TRADES, "id", trades_n,
                                     _normalize_trade, account_ids)
        equity = _recent_per_account(conn, backend, TABLE_EQUITY, "date", equity_n,
                                     _normalize_equity_row, account_ids)
        for aid in account_ids:
            equity.setdefault(aid, []).reverse()  # 오래된 날짜부터(차트 x축)
            trades.setdefault(aid, [])
        for aid in account_ids:
            if equity[aid]:
                continue
            # 스냅샷이 하나도 없는 계좌는 시드 시점을 남긴다(기존 init_store 동작).
            account = accounts[aid]
            conn.execute(
                _sql(f"INSERT INTO {TABLE_EQUITY} (account_id, date, total_value_krw, cash_krw,"
                     " stock_value_krw, return_pct, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                     " ON CONFLICT (account_id, date) DO UPDATE SET"
                     " total_value_krw = excluded.total_value_krw, cash_krw = excluded.cash_krw,"
                     " stock_value_krw = excluded.stock_value_krw, return_pct = excluded.return_pct,"
                     " recorded_at = excluded.recorded_at", backend),
                (aid, kst_today_str(), account["cash_krw"], account["cash_krw"], 0.0, 0.0,
                 _now()),
            )
            seeded = _rows(conn.execute(_sql(
                f"SELECT * FROM {TABLE_EQUITY} WHERE account_id = ?"
                " ORDER BY date DESC LIMIT ?", backend), (aid, equity_n)))
            seeded.reverse()
            equity[aid] = [_normalize_equity_row(row) for row in seeded]

    return {
        "accounts": accounts,
        "positions": {aid: positions.get(aid, []) for aid in account_ids},
        "realized": {aid: realized.get(aid, 0.0) for aid in account_ids},
        "dividend": {aid: dividend.get(aid, 0.0) for aid in account_ids},
        "trades": {aid: trades.get(aid, []) for aid in account_ids},
        "equity": {aid: equity.get(aid, []) for aid in account_ids},
        "storage_backend": backend,
        "queried_at": _now(),
    }


def as_int_krw(value: Any) -> int:
    """원화 금액을 화면용 정수로(반올림)."""
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return 0


def as_time(value: Any) -> datetime | None:
    """저장된 ISO 문자열 → datetime(KST). 해석 불가면 None."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=history_store.KST)
    return parsed


def env_flag(name: str, default: bool = True) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")
