"""AI 모의투자(페이퍼 트레이딩) 실행 엔진 — 미국(US)·한국(KR) 두 계좌.

계좌
----
- **시장별로 완전히 분리된 두 계좌**: 미국 계좌(id=1)와 한국 계좌(id=2)가 각각 시드머니·
  현금·보유 종목·체결·일별 수익률을 따로 가진다. 한 번의 실행(`run(market="US"|"KR")`)은
  **그 시장 계좌에만** 매매하고 기록하므로 두 계좌의 수익률을 공정하게 비교할 수 있다.

무엇을 하나
-----------
1. **매도 판단**: 그 계좌의 보유 포지션 현재가(미국은 시간외 포함 실시간, 한국은 네이버)를 받아
   손절(종목별 ATR, 폴백 -5%)·1차 분할 익절(+7%, 절반)·트레일링 스탑(고점 -4%) 규칙과 AI 판단으로
   매도해 현금을 만든다. 하락장 저점매수 포지션(`dip_entry`)은 **+5%에서 전량 익절**한다(v2.34).
2. **매수 판단**: 그 시장의 스크리너 상위 후보(S&P 500 · 코스피 200 + 정량 점수 + Gemini)를
   보고 **남은 현금 한도 안에서만** 종목·금액을 정해 현재가로 체결한다. Gemini가 죽거나
   429면 정량 점수 상위 종목을 균등 배분하는 폴백으로 내려간다(AI 없이도 매매는 돈다).
   **하락장(`regime == "bear"`)이면** 추세 추종 후보 대신 과매도 저점반등 후보(RSI(14) 35 이하·
   현재가가 20일선보다 5% 이상 아래, RSI 낮은 순)만 보고, 그 포지션은 +5%에서 전량 익절한다
   (`dip_entry.py`). 과매도 후보가 없으면 사지 않고 현금을 들고 있는다.
3. **기록**: 체결·포지션·일별 총자산 스냅샷을 `paper_store`에 남긴다(계좌별).

통화·수량 규칙
--------------
- 계좌의 모든 금액(시드머니·현금·총자산·손익)은 **원화(₩)**다. 미국 종목은 달러 가격으로
  체결하고, **체결 시점의 USD/KRW 환율**을 포지션에 저장해 원화 원가를 고정한다.
  평가할 때는 현재 환율을 써서 환율 변동도 수익률에 들어간다(환차손익 포함).
- 미국 주식 수량은 **소수점 4자리**(토스증권 소수점 거래 방식), 한국 주식은 **1주 정수**.
- 현금은 절대 음수가 되지 않는다: 매수 금액을 잔여 현금으로 자르고, 체결 후 잔고를 다시 확인한다.

거래 비용
---------
- 실제 한국 개인투자자 기준이다(`FEE_POLICY` 상수).
  - 한국: 매수 0.015% / 매도 0.015% + 증권거래세 0.18% = **0.195%**
  - 미국: 수수료 0.1% + 환전 스프레드 0.05% = **0.15%** (매수·매도 동일)
- 매수는 `체결원금 + 매수수수료 <= 현금`이 되도록 수량을 정하고, 포지션 원가(`cost_krw`)에
  매수수수료를 넣는다. 매도는 `총매도대금 - (수수료+세금)`만 현금으로 들어오고,
  `순수취액 - 원가`가 실현손익이다. 즉 손익은 언제나 **수수료·세금·환차를 뺀 순액**이다.
- 매도 판단(손절·익절·AI)은 주가 등락률이 아니라 **지금 팔 때의 순수익률**(`net_pnl_pct`)을 기준으로 한다.

자동 실행
--------
`auto_due_markets()`가 KST 시각과 계좌별 `last_run_*_date`를 보고 지금 돌릴 시장을 알려준다.
- 한국 계좌: 15:40 ~ 17:40 KST(한국 정규장 마감 15:30 + 여유) — 한국 종목만
- 미국 계좌: 06:20 ~ 08:20 KST(미국 정규장 마감 16:00 ET = KST 05:00~06:00 + 여유) — 미국 종목만
- **늦은 실행 차단**: 예정 시각에서 `AUTO_MAX_LATE_MIN`(기본 120분)을 넘겨 깨어난 서버는
  그날 몫을 건너뛴다(장이 한참 지난 시세로 뒤늦게 사고파는 일을 막는다)
- **주말·휴장일 제외**: `is_auto_trading_day()`가 그 시장의 요일과 **거래소 휴장일**
  (`market_calendar` — KRX·NYSE/NASDAQ 2026~2027 공휴일·대체공휴일·연말 휴장)을 보고
  자동 실행을 건너뛴다(한국은 KST 월~금, 미국은 **미국 동부시간** 월~금 — 한국 토요일
  06:20은 미국 금요일 장 마감이다). 요일·날짜는 `now`가 아니라 **그날의 자동 실행 시각**
  (한국 15:40·미국 06:20)으로 판정한다 — 미국 계좌가 KST 월요일 오후(ET 월요일 새벽·장
  닫힘)에 밀린 몫을 뒤늦게 사는 일이 없다.
`start_auto()`가 5분 간격으로 이 함수를 확인해 시장별로 하루 한 번씩 실행한다(`PAPER_AUTO=0`으로 끔).
수동 `POST /api/paper/run`은 `force`를 주면 요일과 상관없이 같은 날에도 다시 돈다.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import atr
import broker
import broker_credentials
import dip_entry
import extended_quotes
import fcm
import history_store
import kospi200_scanner
import market_calendar
import market_regime
import memory_guard
import naver_finance
import paper_auth
import paper_dividends
import paper_review
import paper_store
import prob_stats
import realtime_quotes
import scoring
import sector_pe
import sp500_scanner
import stock_ask
import stock_tools

logger = logging.getLogger("paper_trading")

KST = timezone(timedelta(hours=9))

try:  # 미국 동부시간(서머타임 자동). tz 데이터가 없으면 EST 고정으로 물러난다.
    from zoneinfo import ZoneInfo

    US_EASTERN = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - 표준 라이브러리 tz가 없는 극단 환경
    US_EASTERN = timezone(timedelta(hours=-5))

# --- 매매 규칙 ---------------------------------------------------------------
# 손절: 순수익률이 이 값(-5%) 이하이면 전량 매도한다.
# v2.33 — 이 값은 이제 **폴백**이다. 14일 ATR을 구할 수 있는 종목은 종목별 동적 손절선
# (`atr.stop_loss_pct`, -8~-3%)을 쓰고, 일봉이 모자라거나 조회가 실패한 종목만 이 고정
# 값을 그대로 쓴다(예전 동작으로의 안전한 폴백).
STOP_LOSS_PCT = float(os.environ.get("PAPER_STOP_LOSS_PCT", "-5"))
# ATR 기반 동적 손절·비중 조절 스위치(`PAPER_ATR_STOP=0`이면 예전 고정 -5%만 쓴다).
ATR_STOP_LOSS_ENABLED = (os.environ.get("PAPER_ATR_STOP") or "1").strip() not in (
    "0", "false", "False")
# 1차 분할 익절: 순수익률이 이 기준(+7%)을 넘으면 보유의 절반을 먼저 판다(포지션당 1회).
PARTIAL_TAKE_PROFIT_PCT = float(os.environ.get("PAPER_PARTIAL_TAKE_PROFIT_PCT", "7"))
PARTIAL_TAKE_PROFIT_FRACTION = float(os.environ.get("PAPER_PARTIAL_TAKE_PROFIT_FRACTION", "0.5"))
# 트레일링 스탑: 1차 분할 익절 기준(+7%)에 닿은(또는 1차 반익절을 마친) 포지션부터 보유 중 최고
# 순수익률을 DB(`paper_positions.peak_pnl_pct`)에 기록해 두고, 고점에서 이만큼(-4%p) 내려오면
# 남은 물량을 전량 판다. 고점이 계속 오르는 동안에는 팔지 않고 태운다(전량 익절 상한 없음).
TRAILING_STOP_PCT = float(os.environ.get("PAPER_TRAILING_STOP_PCT", "4"))
TRAILING_START_PCT = float(os.environ.get("PAPER_TRAILING_START_PCT", str(PARTIAL_TAKE_PROFIT_PCT)))
# 매도 후 추격 매수 금지: 최근에 판 종목은 직전 매도가보다 이만큼은 내려와야 다시 살 수 있다.
REENTRY_COOLDOWN_DAYS = float(os.environ.get("PAPER_REENTRY_COOLDOWN_DAYS", "5"))
REENTRY_PULLBACK_PCT = float(os.environ.get("PAPER_REENTRY_PULLBACK_PCT", "5"))
# 실측 확률·기대값 필터 — 최근 6개월 같은 자리에서 진입했을 때 10거래일 기대 수익(왕복 비용 0.25%
# 반영)이 마이너스이고 6개월 분포 상위(고점 과열)라면 추격 매수를 거른다. 기대값이 음수인 매수를
# 하지 않는다는 규칙이라 기본값은 켜짐이고, PAPER_PROB_FILTER=0으로 끌 수 있다.
PROB_FILTER_ENABLED = os.environ.get("PAPER_PROB_FILTER", "1") not in ("0", "false", "False")
EV_SKIP_PCT = float(os.environ.get("PAPER_EV_SKIP_PCT", "-1.5"))
EV_SKIP_PERCENTILE = float(os.environ.get("PAPER_EV_SKIP_PERCENTILE", "90"))
MAX_POSITIONS = int(os.environ.get("PAPER_MAX_POSITIONS", "8"))
# 한 종목이 총자산에서 차지할 수 있는 비중 상한(AI가 몰빵하는 것을 막는 안전장치).
MAX_POSITION_WEIGHT = float(os.environ.get("PAPER_MAX_POSITION_WEIGHT", "0.30"))
MIN_ORDER_KRW = float(os.environ.get("PAPER_MIN_ORDER_KRW", "10000"))

# --- 섹터 분산(v2.28) --------------------------------------------------------
# 같은 업종에 몰리면 한 업종 악재에 계좌가 통째로 흔들린다. AI가 고른 종목이 이미 2종목 있는
# 섹터면 건너뛰고, 그 섹터의 평가금액이 총자산의 40%를 넘지 않게 매수 금액을 줄인다.
# 섹터를 모르는 종목(`Unknown`)은 이 제한에서 뺀다 — 정보가 없다고 매수를 막으면 화면에서
# 이유를 설명할 수 없고, 스크리너가 섹터를 못 채운 날 매매가 통째로 멈춘다.
SECTOR_LIMIT_ENABLED = (os.environ.get("PAPER_SECTOR_LIMIT") or "1").strip() not in (
    "0", "false", "False")
SECTOR_MAX_POSITIONS = max(1, int(os.environ.get("PAPER_SECTOR_MAX_POSITIONS", "2")))
SECTOR_MAX_WEIGHT = float(os.environ.get("PAPER_SECTOR_MAX_WEIGHT", "0.40"))
UNKNOWN_SECTOR = "Unknown"
# 이 프로세스가 본 종목의 섹터를 기억한다(스크리너 후보 행에서 채운다). 보유 종목은 후보에
# 없을 수 있어서, 직전 실행에서 본 섹터를 재사용하면 네이버·S&P 표를 다시 부르지 않는다.
_SECTOR_MEMORY: dict[str, str] = {}
_SECTOR_MEMORY_MAX = 2000
# 계정별 소액 1주 보정(`allow_min_one_share`) — 배정액이 1주 값보다 작아도 1주는 살 수 있는 상한 비중.
# 기본 50%: 총자산 20만 원이면 10만 원 이하의 1주는 살 수 있다(그보다 큰 종목은 그대로 건너뛴다).
MIN_ONE_SHARE_WEIGHT = float(os.environ.get("PAPER_MIN_ONE_SHARE_WEIGHT", "0.50"))
CANDIDATES_PER_MARKET = int(os.environ.get("PAPER_CANDIDATES", "10"))

# --- 거래 비용(수수료·증권거래세·환전 스프레드) -------------------------------
# 실제 한국 개인투자자 기준으로 맞춘 값이다. 화면 안내문·프롬프트·회계가 모두 이 표 하나를 쓴다.
# - 한국: 매수 위탁수수료 0.015% / 매도 위탁수수료 0.015% + 증권거래세 0.18% = 0.195%
#   (증권거래세는 매도에만 붙는다. 2026년 코스피 0.18% 기준.)
# - 미국: 위탁수수료 0.1% + 원화↔달러 환전 스프레드 0.05% = 0.15% (매수·매도 동일)
FEE_POLICY = {
    "KR": {
        "label": "한국 주식",
        "currency": "KRW",
        "buy": {"commission_pct": 0.015, "tax_pct": 0.0, "fx_spread_pct": 0.0, "total_pct": 0.015},
        "sell": {"commission_pct": 0.015, "tax_pct": 0.18, "fx_spread_pct": 0.0, "total_pct": 0.195},
    },
    "US": {
        "label": "미국 주식",
        "currency": "USD",
        "buy": {"commission_pct": 0.1, "tax_pct": 0.0, "fx_spread_pct": 0.05, "total_pct": 0.15},
        "sell": {"commission_pct": 0.1, "tax_pct": 0.0, "fx_spread_pct": 0.05, "total_pct": 0.15},
    },
}
# 위 표의 %를 소수 비율로. 계산은 이 두 표만 본다(FEE_POLICY와 어긋나지 않게 함께 고칠 것).
BUY_FEE_RATE = {"KR": 0.000_15, "US": 0.001_5}
SELL_FEE_RATE = {"KR": 0.001_95, "US": 0.001_5}
SELL_TAX_RATE = {"KR": 0.001_8, "US": 0.0}
AI_MAX_BUYS = 3

# 자동 실행 시각(KST, 시:분). 정규장 마감 직후 + 여유.
KR_RUN_AT = (15, 40)
US_RUN_AT = (6, 20)
RUN_AT = {"KR": KR_RUN_AT, "US": US_RUN_AT}
ACCOUNT_NAMES = {"US": "미국", "KR": "한국"}
ACCOUNT_FLAGS = {"US": "🇺🇸", "KR": "🇰🇷"}
ACCOUNT_ORDER = ("KR", "US")   # 같은 시각에 둘 다 밀려 있으면 한국을 먼저 처리한다

# 자동 실행 허용 지연(분) — 예정 시각에서 이만큼 넘게 늦었으면 그날 자동 매매는 건너뛴다.
# 서버가 예정 시각에 내려가 있다가 몇 시간 뒤에 복구되면, 이미 장이 끝난 시세로 뒤늦게
# 매매가 체결되는 일이 있었다(2026-12-12 미국 06:20 몫이 13:28에 돌아 GILD 손절 체결).
# 수동 실행(`trigger="manual"`·`force=True`)과 배당·월 시드 지급은 이 제한을 받지 않는다.
# `PAPER_AUTO_MAX_LATE_MIN` 환경변수로 바꿀 수 있다(0이면 예정 시각 그 분에만 실행).
AUTO_MAX_LATE_MIN = 120
AUTO_INTERVAL_SEC = int(os.environ.get("PAPER_AUTO_INTERVAL", "300"))
AUTO_START_GRACE_SEC = 120
# 월 정기 자동 시드 점검 주기(초) — 지급은 한 달에 한 번이므로 5분마다 계좌 표를 훑을 이유가 없다.
# v2.37 — 5분 주기(하루 288번)에서 1시간 주기(하루 24번)로 줄였다(배당 점검과 같은 간격).
AUTO_GRANT_CHECK_SEC = max(60.0, float(os.environ.get("PAPER_GRANT_CHECK_SEC", "3600")))
_GRANT_CHECK: dict = {"ts": 0.0}         # 마지막 월 시드 점검 시각(epoch 초)
_GRANT_LOCK = threading.Lock()

# 상태 스냅샷 캐시(탭 전환·새로고침) — 계좌 두 개를 한 번에 평가한 결과를 잠시 재사용한다.
_STATUS_CACHE: dict[str, dict] = {}       # 키 -> {"ts": float, "snapshot": dict}
_RANK_CACHE: dict[str, dict] = {}         # db 키 -> {"ts": float, "data": dict}
STATUS_TTL = float(os.environ.get("PAPER_STATUS_TTL", "25"))
STATUS_STALE_SEC = float(os.environ.get("PAPER_STATUS_STALE", "180"))
# 캐시가 이만큼 묵으면 옛 값을 내려주지 않고 이번 요청에서 새로 만든다(기본 15분).
# 3분(STATUS_STALE_SEC)을 넘긴 값도 먼저 주고 백그라운드에서 갱신하지만, 밤새 묵은 값처럼
# 너무 오래된 것은 그대로 보여주지 않는다. 0 이하면 상한 없음.
STATUS_MAX_STALE_SEC = float(os.environ.get("PAPER_STATUS_MAX_STALE", "900"))
RANK_TTL = float(os.environ.get("PAPER_RANK_TTL", "90"))
# v2.27 — 예열 주기 60초 → 180초. Render 0.1 vCPU에서 60초마다 전 유저의 스냅샷을 다시
# 만들면 시세·DB 조회가 앱 첫 진입과 겹쳐 오히려 느려졌다. 3분 주기 + 아래 '최근 접속 유저만'
# 조건이면 첫 진입은 3분 안쪽의 캐시(또는 stale-while-revalidate)를 받고, CPU는 한가할 때 쓴다.
STATUS_WARM_DELAY = float(os.environ.get("PAPER_STATUS_WARM_DELAY", "20"))
STATUS_WARM_INTERVAL = float(os.environ.get("PAPER_STATUS_WARM_INTERVAL", "180"))
# 주기 예열이 한 번에 돌 유저 수 상한(기본 관리자 포함). 유저가 늘어도 한 주기가 길어지지 않게.
STATUS_WARM_USERS = max(1, int(os.environ.get("PAPER_STATUS_WARM_USERS", "4")))
# 예열 대상이 되는 '최근 접속' 창(시간). 이보다 오래 앱을 안 연 계정은 예열하지 않는다 —
# 그 계정은 열 때 한 번 느린 대신, 서버는 지금 쓰는 사람의 요청에 CPU를 쓴다.
STATUS_WARM_ACTIVE_HOURS = max(0.0, float(os.environ.get("PAPER_STATUS_WARM_ACTIVE_HOURS", "72")))
# 이 프로세스에 앱 요청이 이만큼(초) 없었으면 주기 예열을 건너뛴다 — 아무도 안 보는 밤에 3분마다
# DB를 깨우지 않기 위해서다(v2.37). 앱이 열리면 하트비트(45초)·조회 요청으로 바로 다시 돌아간다.
STATUS_WARM_IDLE_SEC = float(os.environ.get("PAPER_STATUS_WARM_IDLE_SEC", "900"))
_STATUS_CACHE: dict[str, dict] = {}       # 키 -> {"ts": float, "snapshot": dict}
_STATUS_LOCK = threading.Lock()
_STATUS_BUILD_LOCK = threading.Lock()
_STATUS_REFRESHING: set[str] = set()
_STATUS_GENERATION = 0                    # 매매·설정으로 캐시를 비울 때마다 +1(진행 중 갱신 무효화)

# --- 환율 -------------------------------------------------------------------
DEFAULT_USD_KRW = float(os.environ.get("PAPER_USDKRW", "1350"))
FX_TTL = 600
_FX: dict = {"ts": 0.0, "rate": None, "source": None}
_FX_LOCK = threading.Lock()

NAVER_FX_URL = "https://api.stock.naver.com/marketindex/exchange/FX_USDKRW"
YAHOO_FX_URL = "https://query1.finance.yahoo.com/v8/finance/chart/KRW=X?range=5d&interval=1d"

# 전략 → 스크리너 조건 문장(정량 점수 공식·세부 조건이 이 문장에서 해석된다).
STRATEGY_CRITERIA = {
    # v2.35 — 자동(장세 맞춤): 실제 후보 조건은 장세에 따라 momentum/oversold 조건으로 바뀐다
    # (`strategy_criteria`). 이 문장은 설명·문서용이며 그대로 스크리너에 넘기지 않는다.
    "auto": "장세에 따라 상승장은 모멘텀·중립장은 신규 매수 대기·하락장은 과매도 저점매수로 자동 전환되는 전략",
    "momentum": "상승 추세(정배열)이면서 매출 성장률과 영업이익률이 탄탄한 모멘텀 종목",
    "value": "PER이 상대적으로 낮고 영업이익률과 부채비율이 안정적인 가치주",
    "oversold": "RSI가 낮아 과매도이고 20일선 아래에서 반등 조짐이 있는 종목",
    "balanced": "재무가 안정적이고 과열되지 않은 균형 잡힌 종목",
}

def _remember_sector(ticker, sector) -> str | None:
    """종목 섹터를 정규화해 기억한다 — 빈 값·플레이스홀더는 None."""
    name = sector_pe.normalize_sector(sector)
    symbol = str(ticker or "").strip().upper()
    if name and symbol:
        if len(_SECTOR_MEMORY) >= _SECTOR_MEMORY_MAX and symbol not in _SECTOR_MEMORY:
            _SECTOR_MEMORY.clear()   # 무한히 쌓이지 않게(값은 다음 실행이 다시 채운다)
        _SECTOR_MEMORY[symbol] = name
    return name


def _sector_of(ticker, row: dict | None = None, lookup: bool = True) -> str:
    """종목 → 섹터명(GICS·KRX 업종 정규화). 모르면 `Unknown`.

    순서: 후보 행의 `sector` → 이 프로세스가 기억한 섹터 → (허용 시) 시장별 출처.
    미국은 S&P 500 표(이미 스크리닝이 받아 둔 캐시)에서, 한국은 네이버 업종(6시간 캐시)에서
    읽는다. `lookup=False`(테스트·주입 경로)면 외부 조회를 하지 않는다.
    """
    symbol = str(ticker or "").strip().upper()
    if not symbol:
        return UNKNOWN_SECTOR
    if isinstance(row, dict):
        name = _remember_sector(symbol, row.get("sector"))
        if name:
            return name
    name = _SECTOR_MEMORY.get(symbol)
    if name:
        return name
    if not lookup:
        return UNKNOWN_SECTOR
    try:
        if market_of(symbol) == "KR":
            data = naver_finance.get_fundamentals(symbol) or {}
            name = _remember_sector(symbol, data.get("sector"))
        else:
            name = _remember_sector(symbol, sector_pe.us_sector(symbol))
    except Exception as exc:   # 섹터 조회 실패가 매매를 막지 않는다
        logger.debug("%s 섹터 조회 실패: %s: %s", symbol, type(exc).__name__, str(exc)[:120])
        return UNKNOWN_SECTOR
    return name or UNKNOWN_SECTOR


def _sector_usage(positions: list[dict], views: dict | None, lookup: bool = True) -> dict:
    """보유 포지션의 섹터별 (종목 수, 평가금액 원화) — `views`가 없으면 금액 0."""
    rows = (views or {}).get("positions") or []
    value_by_ticker = {str(row.get("ticker") or "").upper(): _num(row.get("market_value_krw")) or 0.0
                       for row in rows if isinstance(row, dict)}
    usage: dict[str, dict] = {}
    for position in positions or []:
        symbol = str(position.get("ticker") or "").strip().upper()
        if not symbol:
            continue
        sector = _sector_of(symbol, lookup=lookup)
        if sector == UNKNOWN_SECTOR:
            continue     # 모르는 섹터는 제한에서 뺀다
        bucket = usage.setdefault(sector, {"count": 0, "value_krw": 0.0})
        bucket["count"] += 1
        bucket["value_krw"] = round(bucket["value_krw"] + value_by_ticker.get(symbol, 0.0), 2)
    return usage


AUTO_STATE: dict = {"started": False, "last_check": None, "last_run": None, "last_error": None}
# 같은 순간에 자동 실행과 수동 실행이 겹치면 두 실행이 같은 현금을 보고 각자 매수해
# 시드머니를 넘겨 살 수 있다(실서버에서 확인). 실행은 프로세스 안에서 하나만 돈다.
_RUN_LOCK = threading.Lock()
# 계좌 초기화(configure(reset=True))가 실행 중인 매매를 기다리는 최대 시간(초).
# 실행 한 판이 길어도(스크리닝+AI) 기다린 뒤 리셋하면 "일부만 초기화된" 계좌가 남지 않는다.
_RESET_LOCK_WAIT_SEC = float(os.environ.get("PAPER_RESET_LOCK_WAIT", "120"))
_AUTO_STOP = threading.Event()
_AUTO_THREAD: threading.Thread | None = None
_AUTO_FAILURES: dict[tuple[str, str], int] = {}


# --- 작은 유틸 ---------------------------------------------------------------


def market_of(ticker) -> str:
    """티커 → "KR"(`.KS`/`.KQ`) 또는 "US"."""
    return "KR" if naver_finance.is_korean_ticker(ticker) else "US"


def account_scope(value=None) -> str:
    """`"US"`/`"KR"`/`1`/`2` → 계좌의 시장 코드. 빈 값·`"ALL"`은 미국(기본 계좌).

    모르는 값은 `ValueError("market_invalid")` — 오타가 엉뚱한 계좌를 건드리지 않게 한다.
    """
    if value is None:
        return "US"
    if isinstance(value, bool):
        raise ValueError("market_invalid")
    if isinstance(value, int):
        return paper_store.account_market(value)
    token = str(value).strip().upper()
    if not token:
        return "US"
    if token in ("US", "USA", "ALL"):     # ALL은 더 이상 없다(예전 클라이언트 호환 = 미국)
        return "US"
    if token in ("KR", "KOR"):
        return "KR"
    raise ValueError("market_invalid")


def market_of_account(account_id, db_path: str | None = None) -> str:
    """계좌 id → 그 계좌 행의 시장(`US`/`KR`). 지인 계좌(3·4 …)도 행의 값을 본다."""
    owner = paper_store.account_owner(account_id, db_path) or {}
    return str(owner.get("market_scope") or paper_store.account_market(account_id))


def account_id_of(value=None) -> int:
    """`"US"`/`"KR"`/`1`/`2` → 계좌 id(1=미국, 2=한국)."""
    return paper_store.MARKET_ACCOUNTS[account_scope(value)]


def account_label(value=None) -> str:
    """화면·프롬프트·푸시용 이름 — `"🇺🇸 미국"` / `"🇰🇷 한국"`."""
    scope = account_scope(value)
    return f"{ACCOUNT_FLAGS[scope]} {ACCOUNT_NAMES[scope]}"


def normalize_markets(value) -> list[str]:
    """`"ALL"`/`"US"`/`"KR"`/리스트 → 실제 실행 대상 목록(중복 제거, 순서 유지)."""
    if isinstance(value, (list, tuple, set)):
        raw = [str(item) for item in value]
    else:
        raw = [str(value or "")]
    out: list[str] = []
    for item in raw:
        token = item.strip().upper()
        if token == "ALL":
            return ["KR", "US"]
        if token in ("KR", "US") and token not in out:
            out.append(token)
    return out or ["KR", "US"]


def criteria_for(strategy: str | None) -> str:
    return STRATEGY_CRITERIA.get(str(strategy or ""), STRATEGY_CRITERIA["balanced"])


# --- 자동(장세 맞춤) 전략(v2.35) -------------------------------------------------
# `auto` 는 당일 지수 장세(`market_regime.detect`)로 그날의 동작을 고른다.
#   bull    → momentum : 기존 모멘텀 규칙으로 후보 선정·매수
#   neutral → hold     : 신규 매수 쉼(기존 보유의 매도 판단만 정상 수행)
#   bear    → dip      : 하락장 과매도 저점매수(dip_entry, RSI<=35·20일선 -5% 이하·+5% 빠른 익절)
# 지수 조회 실패 등으로 판정을 못 했으면(`available=False`) market_regime의 원칙대로 매매를
# 멈추지 않고 기존 규칙(모멘텀)으로 진행한다(`fallback`).
AUTO_STRATEGY = "auto"
AUTO_STRATEGY_LABELS = {
    "momentum": "상승장 → 모멘텀",
    "hold": "중립장 → 신규 매수 대기",
    "dip": "하락장 → 과매도 저점매수",
    "fallback": "장세 판정 불가 → 기존 규칙(모멘텀)",
}
AUTO_REASON_TAGS = {
    "momentum": "상승장 모멘텀",
    "dip": "하락장 저점매수",
    "fallback": "판정 불가 모멘텀",
}
AUTO_HOLD_REASON = "장세 중립으로 신규 매수 대기"


def auto_strategy_mode(regime) -> str:
    """자동(장세 맞춤) 전략이 오늘 할 동작.

    - `bull` → `momentum`, `bear` → `dip`, 실제 `neutral` 판정 → `hold`(신규 매수 대기)
    - 지수 추세를 확인하지 못한 fallback 중립(`available=False`) → `fallback`(기존 규칙으로 진행)
    """
    if isinstance(regime, dict):
        name = str(regime.get("regime") or "").strip().lower()
        available = regime.get("available")
    elif isinstance(regime, str):
        name, available = regime.strip().lower(), None
    else:
        name, available = "", None
    if name == "bull":
        return "momentum"
    if name == "bear":
        return "dip"
    if name == "neutral" and available is False:
        return "fallback"
    return "hold"


def strategy_criteria(strategy: str | None, regime=None) -> str:
    """전략 → 이번 실행에서 스크리너에 넘길 조건 문장.

    `auto` 는 장세에 따라 조건도 바꾼다 — 상승장은 momentum 조건, 하락장은 oversold(과매도)
    조건이다. 중립장은 후보를 아예 보지 않으므로 조건 문장이 쓰이지 않는다.
    """
    name = str(strategy or "").strip().lower()
    if name != AUTO_STRATEGY:
        return criteria_for(name)
    mode = auto_strategy_mode(regime)
    if mode == "dip":
        return STRATEGY_CRITERIA["oversold"]
    if mode in ("momentum", "fallback"):
        return STRATEGY_CRITERIA["momentum"]
    return STRATEGY_CRITERIA["balanced"]


def auto_reason_prefix(mode: str | None) -> str:
    """자동(장세 맞춤) 매수 사유 앞에 붙는 표식 — `[자동(장세 맞춤)·상승장 모멘텀]`."""
    label = AUTO_REASON_TAGS.get(str(mode or ""))
    if not label:
        return "[자동(장세 맞춤)] "
    return f"[자동(장세 맞춤)·{label}] "


def _fmt_signed(value) -> str:
    """프롬프트·안내용 부호 있는 백분율 — 값이 없으면 '모름'."""
    number = _num(value)
    if number is None:
        return "모름"
    return f"{number:+.1f}"


def _num(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _guide_prices(price, currency: str) -> tuple[float, float]:
    """추천 기준가의 예약 가이드 상한(+1%)·하한(-1%) — 가격 안내 알림과 같은 호가 단위를 쓴다.

    한국은 가격대별 KRX 호가 단위로, 미국은 센트로 내림해서 그대로 지정가에 넣을 수 있는 숫자다.
    가격이 없으면 (0, 0).
    """
    value = _num(price)
    if value is None or value <= 0:
        return 0.0, 0.0
    high = fcm.reserve_price(value, currency, "BUY")
    low = fcm.reserve_price(value, currency, "SELL")
    return round(float(high or 0.0), 4), round(float(low or 0.0), 4)


def _round_shares(shares: float, currency: str) -> float:
    """미국은 소수점 4자리, 한국은 1주 정수."""
    if currency == "KRW":
        return float(math.floor(shares))
    return math.floor(shares * 10000) / 10000


def _native_amount(shares: float, price: float) -> float:
    return round(float(shares) * float(price), 4)


def fee_rates(market: str | None) -> tuple[float, float]:
    """시장의 (매수 비용률, 매도 비용률). 모르는 시장은 미국 기준으로 본다."""
    code = str(market or "").upper()
    if code not in BUY_FEE_RATE:
        code = "US"
    return BUY_FEE_RATE[code], SELL_FEE_RATE[code]


def paper_rules() -> dict:
    """이 실행에 적용되는 매매 규칙 — 프롬프트·응답·README가 같은 값을 본다."""
    return {
        # v2.33 — `stop_loss_pct`는 ATR을 못 구했을 때의 폴백 값이다. 종목별 실제 손절선은
        # 응답 `positions[].stop_loss_pct`에 들어 있다(`atr_*` 값으로 계산 범위를 알 수 있다).
        "stop_loss_pct": STOP_LOSS_PCT,
        "atr_stop_enabled": ATR_STOP_LOSS_ENABLED,
        **atr.rules(),
        "partial_take_profit_pct": PARTIAL_TAKE_PROFIT_PCT,
        "partial_take_profit_fraction": _partial_fraction(),
        "trailing_start_pct": TRAILING_START_PCT,
        "trailing_stop_pct": TRAILING_STOP_PCT,
        "reentry_cooldown_days": REENTRY_COOLDOWN_DAYS,
        "reentry_pullback_pct": REENTRY_PULLBACK_PCT,
        # v2.34 — 하락장 과매도 저점매수(RSI 35 이하·20일선 -5% 이하)와 그 포지션의 빠른 익절(+5%).
        **dip_entry.rules(),
    }


def _partial_fraction() -> float:
    """분할 익절 비중을 안전 범위(5~95%)로 자른다."""
    return max(0.05, min(0.95, PARTIAL_TAKE_PROFIT_FRACTION))


def fee_policy() -> dict:
    """응답 JSON·화면 안내문에 싣는 수수료·세금 기준(사본)."""
    return json.loads(json.dumps(FEE_POLICY))


# --- 환율 -------------------------------------------------------------------


def _fetch_naver_fx() -> float | None:
    request = urllib.request.Request(NAVER_FX_URL, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Referer": "https://m.stock.naver.com/",
    })
    with urllib.request.urlopen(request, timeout=6) as response:
        payload = json.loads(response.read().decode("utf-8"))
    info = payload.get("exchangeInfo") or {}
    for key in ("closePrice", "calcPrice", "price"):
        rate = _num(str(info.get(key) or "").replace(",", ""))
        if rate and rate > 0:
            return rate
    return None


def _fetch_yahoo_fx() -> float | None:
    request = urllib.request.Request(YAHOO_FX_URL, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    })
    with urllib.request.urlopen(request, timeout=6) as response:
        payload = json.loads(response.read().decode("utf-8"))
    result = ((payload.get("chart") or {}).get("result") or [{}])[0]
    meta = result.get("meta") or {}
    rate = _num(meta.get("regularMarketPrice") or meta.get("previousClose"))
    if rate and rate > 0:
        return rate
    closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    for value in reversed(closes):
        rate = _num(value)
        if rate and rate > 0:
            return rate
    return None


def get_usd_krw(force: bool = False) -> dict:
    """USD/KRW 환율 — `{"rate": 1344.5, "source": "naver_fx"}`. 10분 캐시.

    1순위 네이버 금융(하나은행 고시), 2순위 Yahoo `KRW=X`, 마지막은 고정값(1,350원).
    어느 경로든 실패해도 매매가 멈추지 않도록 고정값을 쓰고 `source="fixed_fallback"`로 남긴다.
    """
    now = time.time()
    with _FX_LOCK:
        cached = dict(_FX)
    if not force and cached.get("rate") and now - float(cached.get("ts") or 0) < FX_TTL:
        return cached

    rate, source = None, None
    for name, fetch in (("naver_fx", _fetch_naver_fx), ("yahoo_fx", _fetch_yahoo_fx)):
        try:
            rate = fetch()
        except Exception as exc:
            logger.warning("USD/KRW %s 실패: %s: %s", name, type(exc).__name__, str(exc)[:160])
            rate = None
        if rate:
            source = name
            break
    if not rate:
        rate, source = DEFAULT_USD_KRW, "fixed_fallback"

    fresh = {"ts": now, "rate": round(float(rate), 2), "source": source}
    with _FX_LOCK:
        _FX.update(fresh)
    return fresh


def reset_fx_cache() -> None:
    with _FX_LOCK:
        _FX.update(ts=0.0, rate=None, source=None)


# --- 시세 -------------------------------------------------------------------


def default_prices(tickers) -> tuple[dict, dict]:
    """현재가 — 실시간(네이버·Finnhub·시간외) 우선, 실패분만 일봉 종가. (가격, 출처)."""
    prices, sources, _ = history_store.resolve_current_prices(list(tickers or []))
    return prices, sources


# --- 후보 -------------------------------------------------------------------


def _metrics_row(ticker: str) -> dict:
    """한 종목 지표 — 종목 하나의 실패가 전체를 막지 않게 흡수한다."""
    try:
        row = stock_tools.get_stock_metrics(ticker)
    except Exception as exc:
        logger.warning("%s: 지표 조회 실패 → %s: %s", ticker, type(exc).__name__, str(exc)[:160])
        return {"ticker": ticker, "error": "주가 데이터를 찾을 수 없습니다."}
    if not isinstance(row, dict):
        return {"ticker": ticker, "error": "주가 데이터를 찾을 수 없습니다."}
    return row


def default_candidates(market: str, criteria: str, top_n: int = CANDIDATES_PER_MARKET) -> list[dict]:
    """스크리너 상위 후보(현재가 오버레이 + 정량 점수) — 매수 후보 목록."""
    scanner = sp500_scanner if market == "US" else kospi200_scanner
    discovery = scanner.select_candidates(criteria, top_n=top_n)
    tickers = [str(t).strip().upper() for t in (discovery.get("tickers") or []) if t]
    return _enrich_candidates(tickers, criteria)


def _enrich_candidates(tickers, criteria: str, metrics_fn=None, quotes_fn=None) -> list[dict]:
    """티커 목록 → 매수 후보 행(지표·섹터·정량 점수·실측 확률·ATR).

    추세 추종(`default_candidates`)과 하락장 저점매수(`dip_candidates`)가 같은 재료를 쓰도록
    뽑아 냈다. `metrics_fn`/`quotes_fn`은 테스트 주입점이고, 지표를 주입한 경로에서는 확률·ATR
    조회(네트워크)를 하지 않는다.
    """
    tickers = [str(t).strip().upper() for t in (tickers or []) if t]
    if not tickers:
        return []
    rows = [(metrics_fn or _metrics_row)(ticker) for ticker in tickers]
    try:
        quotes = (quotes_fn or realtime_quotes.get_prices)(tickers)
    except Exception as exc:  # 시세 계층 장애 → 일봉 종가 유지
        logger.warning("모의투자 시세 오버레이 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        quotes = {}
    rows = stock_tools.apply_realtime_prices(rows, quotes=quotes)
    rows = sector_pe.fill_sector_pe(rows)
    ranked, _ = scoring.rank_stocks(rows, criteria=criteria)
    enriched = metrics_fn is None   # 지표를 주입한 테스트 경로는 확률·ATR을 부르지 않는다
    out: list[dict] = []
    for row in ranked:
        if not isinstance(row, dict) or row.get("error") or not _num(row.get("price")):
            continue
        row = dict(row)
        if enriched:
            # 최근 6개월 실측 확률·기대값 — 지표 조회가 이미 받아 둔 일봉 캐시를 쓰므로 추가 네트워크가 없다.
            # 이 값은 프롬프트(compact_candidate)와 매수 필터(_prob_block_reason)에 함께 쓰인다.
            row["probability"] = prob_stats.analyze_ticker(
                str(row.get("ticker") or ""), price=_num(row.get("price")))
            # 14일 ATR% — 지표 조회가 이미 받아 둔 일봉을 쓰므로 추가 네트워크가 없다(v2.33).
            # 프롬프트가 변동성을 보고 비중을 정하고, 실행 단계가 같은 값으로 금액을 스케일링한다.
            if ATR_STOP_LOSS_ENABLED:
                row["atr_pct"] = atr.pct(str(row.get("ticker") or ""), close=_num(row.get("price")))
        out.append(row)
    return out


def compact_candidate(row: dict) -> dict:
    """프롬프트·응답용 후보 요약(지어낼 수 없는 서버 계산 값만)."""
    keys = ("ticker", "name", "currency", "price", "price_source", "rsi14", "ma20", "trend",
            "trailing_pe", "forward_pe", "revenue_growth", "operating_margins",
            "debt_to_equity", "sector", "industry_pe", "quant_score", "signals",
            "drawdown_from_high_pct", "volume_ratio", "probability", "atr_pct", "candles",
            "dip_entry", "dip_rank", "dip_total", "dip_below_ma20_pct")
    return {key: row[key] for key in keys if key in row}


def dip_candidates(market: str, criteria: str | None = None,
                   top_n: int | None = None, prescan_fn=None,
                   metrics_fn=None, quotes_fn=None) -> list[dict]:
    """하락장 과매도 저점매수 후보 — RSI(14) 35 이하·현재가가 20일선보다 5% 이상 아래(RSI 낮은 순).

    평소(추세 추종)의 `default_candidates` 자리를 하락장에서 대신한다. 유니버스는 그 시장의
    스크리너 스냅샷(S&P 500·코스피 200)이고, 여기서 거른 종목만 지표·섹터·정량 점수를 채운다
    — 500종목의 재무 지표를 다시 받지 않고 스크리너가 이미 계산한 RSI·20일선을 그대로 쓴다.

    반환 행에는 `dip_entry`·`dip_rank`·`dip_total`·`dip_below_ma20_pct`가 붙어 매수 사유와
    포지션 표식(`[하락장 저점반등]`)에 쓰인다. `prescan_fn`·`metrics_fn`·`quotes_fn`은 테스트
    주입점이다(지표를 주입하면 확률·ATR 네트워크 조회를 하지 않는다).
    """
    scanner = sp500_scanner if market == "US" else kospi200_scanner
    try:
        snapshot = (prescan_fn or scanner.prescan)()
    except Exception as exc:   # 스냅샷 조회 실패 → 저점 후보 없음(현금 보유)
        logger.warning("%s 저점매수 스크리닝 실패: %s: %s", market, type(exc).__name__, str(exc)[:160])
        return []
    picks = dip_entry.screen((snapshot or {}).get("rows") or [],
                             limit=top_n or dip_entry.MAX_CANDIDATES)
    if not picks:
        return []
    rows = _enrich_candidates([pick["ticker"] for pick in picks], criteria or "",
                              metrics_fn=metrics_fn, quotes_fn=quotes_fn)
    by_ticker = {str(row.get("ticker") or "").upper(): row for row in rows}
    out: list[dict] = []
    for pick in picks:
        row = by_ticker.get(pick["ticker"])
        if not row:
            continue          # 지표를 못 받은 종목은 빠진다(근거 없이 사지 않는다)
        row = dict(row)
        if _num(row.get("rsi14")) is None:
            row["rsi14"] = pick.get("dip_rsi14")
        if _num(row.get("ma20")) is None:
            row["ma20"] = _num(pick.get("ma20"))
        row["dip_entry"] = True
        row["dip_below_ma20_pct"] = pick.get("dip_below_ma20_pct")
        out.append(row)
    total = len(out)
    for index, row in enumerate(out, 1):
        # 스크리너의 RSI 순서를 지킨다(지표를 못 받은 종목이 빠진 뒤 순위를 다시 매긴다).
        row["dip_rank"] = index
        row["dip_total"] = total
    return out


# --- 최근 일봉 요약(친구의 차트 전략을 AI가 판단할 수 있게) ---------------------

def _closes_of(frame) -> list[dict]:
    """일봉 DataFrame → 숫자로 정리한 행 목록(날짜·시·고·저·종·거래량). 이상한 값은 버린다."""
    if frame is None or getattr(frame, "empty", True):
        return []
    try:
        index = list(getattr(frame, "index", []))
        columns = getattr(frame, "columns", [])
        if "Close" not in columns:
            return []
        opens = frame["Open"] if "Open" in columns else frame["Close"]
        highs = frame["High"] if "High" in columns else frame["Close"]
        lows = frame["Low"] if "Low" in columns else frame["Close"]
        volumes = frame["Volume"] if "Volume" in columns else None
        rows: list[dict] = []
        for position, stamp in enumerate(index):
            try:
                close = float(frame["Close"].iloc[position])
                open_ = float(opens.iloc[position])
                high = float(highs.iloc[position])
                low = float(lows.iloc[position])
                volume = float(volumes.iloc[position]) if volumes is not None else None
            except (TypeError, ValueError, IndexError):
                continue
            if not all(math.isfinite(value) and value > 0 for value in (close, open_, high, low)):
                continue
            day = str(stamp)[:10]
            rows.append({"date": day, "open": open_, "high": high, "low": low,
                         "close": close,
                         "volume": volume if volume is not None and math.isfinite(volume) else None})
        return rows
    except Exception as exc:  # 이상한 프레임 — 요약 없이 진행
        logger.warning("일봉 정리 실패: %s: %s", type(exc).__name__, str(exc)[:120])
        return []


def candle_series(ticker: str, points: int = 60, history_fn=None) -> list[dict]:
    """보유 종목 상세 그래프용 종가 시계열 — `[{"date": "2026-11-28", "close": 71_200.0}, ...]`.

    이미 캐시된 일봉(`stock_tools.get_history`, 30분)을 쓰므로 상세 창을 열 때 추가 다운로드가
    거의 없다. 조회에 실패하면 빈 목록을 돌려준다 — 그래프만 비고 주문·평가는 그대로 동작한다.
    """
    history_fn = history_fn or stock_tools.get_history
    try:
        frame = history_fn(str(ticker or "").strip().upper(), "3mo")
    except Exception as exc:
        logger.warning("%s: 종가 시계열 조회 실패 → %s: %s", ticker, type(exc).__name__, str(exc)[:120])
        return []
    limit = max(1, int(points or 60))
    return [{"date": row["date"], "close": round(float(row["close"]), 4)}
            for row in _closes_of(frame)[-limit:]]


def candle_summary(ticker: str, history_fn=None, days: int = 10) -> dict:
    """최근 10거래일 일봉 요약 — 5일선 추세·갭·개움·캔들 모양·직전 음봉 몸통 돌파·거래량 추세.

    친구가 직접 쓰는 차트 전략(5일선, 거래량 급증, 갭, 양봉/음봉, 직전 음봉 50% 돌파)을 AI가
    실제 수치로 판단할 수 있게 하는 **참고 재료**다. 일봉이 부족하거나 조회가 실패하면 ``{}``를
    돌려주고 매매 자체는 그대로 진행한다(이 요약이 없어도 기존 전략으로 동작).
    """
    history_fn = history_fn or stock_tools.get_history
    try:
        frame = history_fn(str(ticker or "").strip(), "3mo")
    except Exception as exc:
        logger.warning("%s: 일봉 요약 조회 실패: %s: %s", ticker, type(exc).__name__, str(exc)[:120])
        return {}
    rows = _closes_of(frame)
    if len(rows) < 3:
        return {}
    window = rows[-max(days, 6):]
    closes = [row["close"] for row in rows]
    last = rows[-1]
    prev = rows[-2]

    def mean(values: list[float]) -> float | None:
        values = [value for value in values if value is not None]
        return sum(values) / len(values) if values else None

    ma5 = mean(closes[-5:])
    ma5_prev = mean(closes[-10:-5]) if len(closes) >= 10 else None
    out: dict = {"days": len(window)}
    if ma5 is not None:
        out["ma5"] = round(ma5, 4)
        out["above_ma5"] = last["close"] >= ma5
    if ma5 and ma5_prev:
        out["ma5_slope_pct"] = round((ma5 - ma5_prev) / ma5_prev * 100.0, 2)

    if prev["close"]:
        out["gap_pct"] = round((last["open"] - prev["close"]) / prev["close"] * 100.0, 2)
    body = last["close"] - last["open"]
    span = abs(body) / last["open"] * 100.0 if last["open"] else 0.0
    if span <= 0.05:
        out["candle_type"] = "도지"
    elif body > 0:
        out["candle_type"] = "양봉"
    else:
        out["candle_type"] = "음봉"
    out["body_pct"] = round(body / last["open"] * 100.0, 2) if last["open"] else None

    gap = out.get("gap_pct")
    if gap is not None:
        if gap >= 0.2:
            out["gap_direction"] = "상승"
            out["gap_filled"] = last["close"] <= prev["close"]
        elif gap <= -0.2:
            out["gap_direction"] = "하락"
            out["gap_filled"] = last["close"] >= prev["close"]
        else:
            out["gap_direction"] = None
            out["gap_filled"] = None

    prev_body = prev["close"] - prev["open"]
    if prev_body < 0 and body > 0:
        midpoint = (prev["open"] + prev["close"]) / 2.0
        out["prev_bear_midpoint"] = round(midpoint, 4)
        out["body_midpoint_breakout"] = last["close"] > midpoint
    else:
        out["body_midpoint_breakout"] = False

    volumes = [row["volume"] for row in rows[-6:-1] if row["volume"] is not None]
    baseline = mean(volumes)
    if baseline and last["volume"] is not None:
        ratio = last["volume"] / baseline
        out["volume_ratio_5d"] = round(ratio, 2)
        out["vol_trend"] = "급증" if ratio >= 1.5 else "급감" if ratio <= 0.67 else "보통"

    out["recent"] = [
        {"date": row["date"],
         "open": round(row["open"], 4), "close": round(row["close"], 4),
         "change_pct": (round((row["close"] - prior["close"]) / prior["close"] * 100.0, 2)
                        if prior["close"] else None)}
        for row, prior in zip(window, rows[-len(window) - 1:-1])
    ]
    return out


# --- AI ---------------------------------------------------------------------


def build_prompt(account: dict, markets: list[str], cash_krw: float, total_value_krw: float,
                 positions: list[dict], candidates: dict[str, list[dict]], fx: dict,
                 recent_sells: dict | None = None,
                 candles: dict[str, dict] | None = None,
                 allow_buys: bool = True, allow_sells: bool = True,
                 regime: dict | None = None,
                 dip_mode: bool = False) -> str:
    """매매 판단 프롬프트 — 그 계좌에 있는 돈과 그 시장 후보만 주고 JSON 하나만 받는다.

    `allow_buys`/`allow_sells`는 그 계좌의 AI 모드(v2.18)에서 온다. 매수만 하는 계좌에는 매도
    규칙·후보를, 매도만 하는 계좌에는 매수 규칙·후보를 아예 넣지 않아 모델이 하지 않을 판단에
    토큰을 쓰지 않게 한다(실행 단계에서도 그 방향 주문은 한 번 더 막는다).

    계좌 맞춤 규칙은 두 칸이다: `buy_prompt`는 `[계좌 맞춤 매수 규칙]`, `sell_prompt`는
    `[계좌 맞춤 매도 규칙]`으로 따로 전달한다(예전 한 칸짜리 `custom_prompt`는 그대로 지원).

    매수 지침의 톤은 완화형이다 — 기대값이 소폭 마이너스여도 `EV_SKIP_PCT`(-1.5%)보다 위이고 점수·
    추세가 양호하면 완벽한 조건을 기다리지 말고 1~2종목(후보가 여럿이면 2~3종목)에 비중을 나눠 진입하고,
    뚜렷한 하락장이나 후보 전부 부적합(`EV_SKIP_PCT` 이하 고점 과열·추세 악화)일 때만 예외적으로 관망한다.
    고점 추격 차단(`EV_SKIP_PCT`/`EV_SKIP_PERCENTILE`)과 매도 후 재진입 제한은 서버가 그대로 강제한다.
    """
    scope = account_scope(account.get("market_scope") or (markets[0] if markets else None))
    strategy = str(account.get("strategy") or "").strip().lower()
    strategy_label = paper_store.STRATEGY_LABELS.get(strategy, strategy or "-")
    auto_mode = auto_strategy_mode(regime) if strategy == AUTO_STRATEGY else None
    held = [
        {
            "ticker": item["ticker"], "name": item.get("name"), "market": item.get("market"),
            "shares": item["shares"], "avg_price": item.get("avg_price"),
            "currency": item.get("currency"), "current_price": item.get("current_price"),
            "price_pnl_pct": item.get("pnl_pct"), "cost_krw": item.get("cost_krw"),
            "market_value_krw": item.get("market_value_krw"),
            "buy_fx_rate": item.get("buy_fx_rate"), "current_fx_rate": item.get("fx_rate"),
            "fx_change_pct": item.get("fx_change_pct"),
            "sell_fee_krw": item.get("sell_fee_krw"),
            "net_pnl_krw": item.get("net_pnl_krw"), "net_pnl_pct": item.get("net_pnl_pct"),
            # v2.33 — 14일 변동성(%)과 지금 이 포지션에 적용 중인 동적 손절선(%,
            # 마이너스). atr_pct가 null이면 손절선은 고정 폴백값이다.
            "atr_pct": item.get("atr_pct"),
            "stop_loss_pct": item.get("stop_loss_pct"),
            # v2.34 — 하락장 저점매수 포지션(True면 +5%에서 전량 익절한다).
            "dip_entry": bool(item.get("dip_entry")),
            "reason": item.get("reason") or "",
            # 최근 일봉 요약(5일선·갭·캔들·거래량) — 없으면 None(지어내지 않는다).
            "candles": (candles or {}).get(item["ticker"]),
        }
        for item in positions
    ]
    action = ("매수·매도" if allow_buys and allow_sells
              else "매수" if allow_buys else "매도")
    lines = [
        f"너는 {ACCOUNT_FLAGS[scope]} {ACCOUNT_NAMES[scope]} 계좌(원화)만 운용하는 모의투자 AI다.",
        f"이 계좌는 {ACCOUNT_NAMES[scope]} 주식만 매매한다(다른 시장 종목은 사지도 팔지도 마라).",
        f"이번 실행에서 이 계좌는 **{action}만** 한다 — 아래 규칙 중 그 방향만 따르라.",
        "아래 '후보'는 서버가 스크리너(정량 점수 quant_score)로 추린 종목이고, '보유'는 지금 계좌다.",
    ]
    if auto_mode:
        auto_today = {
            "momentum": "상승장이라 모멘텀(추세 추종) 후보로 매수한다.",
            "hold": "중립장이라 신규 매수는 쉬고 기존 보유의 매도 판단만 한다.",
            "dip": "하락장이라 과매도 저점매수(RSI·20일선 조건)로 동작한다.",
            "fallback": "지수 추세를 확인하지 못해 기존 규칙(모멘텀)대로 진행한다.",
        }.get(auto_mode, "")
        lines.append(
            f"이 계좌의 전략은 자동(장세 맞춤)이다 — 오늘은 "
            f"{AUTO_STRATEGY_LABELS.get(auto_mode, auto_mode)}: {auto_today}")
    lines.append("규칙:")
    if allow_buys:
        lines += [
            "- 매수는 **남은 현금 한도 안에서만** 한다. 원화 금액(amount_krw)으로만 말하라.",
            "- amount_krw는 **수수료까지 포함한 그 종목에 쓸 총액**이다(서버가 수수료를 빼고 수량을 정한다).",
            "- 후보 목록에 없는 종목은 절대 사지 마라. 보유 목록에 없는 종목은 팔지 마라.",
            f"- 매수는 최대 {AI_MAX_BUYS}종목, 한 종목은 총자산의 {int(MAX_POSITION_WEIGHT * 100)}% 이하.",
            f"- 종목당 최소 주문 금액은 {int(MIN_ORDER_KRW):,}원이다(그보다 작게 쓰지 마라).",
            (f"- 섹터 분산(서버가 자동으로 막는다): 같은 섹터 최대 {SECTOR_MAX_POSITIONS}종목, "
             f"섹터 비중은 총자산의 {int(SECTOR_MAX_WEIGHT * 100)}% 이하. 후보의 `sector`가 겹치면 "
             "다른 섹터 후보를 골라라."),
        ]
        if isinstance(regime, dict) and regime.get("regime"):
            tag = regime.get("emoji") or ""
            lines.append(
                f"- 시장 상태({regime.get('index') or '지수'}): {tag} {regime.get('label')} — "
                f"{regime.get('note') or ''} "
                f"(20일선 대비 {_fmt_signed(regime.get('above_ma20_pct'))}%, 최근 5일 "
                f"{_fmt_signed(regime.get('ret5_pct'))}%)")
            if market_regime.is_bear(regime):
                limits = market_regime.buy_limits(regime)
                lines.append(
                    f"- **하락장 방어 중**: 이번 실행 매수는 최대 {limits['max_buys']}종목, 금액은 "
                    f"네가 정한 금액의 {int(limits['scale'] * 100)}%만 집행되고, 총자산의 "
                    f"{int(limits['cash_floor_ratio'] * 100)}%는 현금으로 남긴다(서버가 자동으로 "
                    "자른다). 사겠다면 가장 확실한 한 종목만 골라라.")
        if dip_mode:
            lines += [
                f"- **하락장 저점매수 모드**: 이번 후보는 추세 추종 종목이 아니라 **과매도 눌림**이다 "
                f"(RSI(14) {dip_entry.RSI_MAX:.0f} 이하, 현재가가 20일선보다 "
                f"{dip_entry.BELOW_MA20_PCT:.0f}% 이상 아래) — RSI가 낮은 순서(`dip_rank`)로 넘긴다. "
                "후보의 `dip_below_ma20_pct`(20일선 대비 %)·`rsi14`·`candles`(반등 양봉·갭·거래량)를 "
                "보고 **되돌림이 나올 만한 한 종목**을 골라라. 하락장에서 후보가 미끄러지는 중이면 "
                "사지 말고 관망해도 된다 — 지금은 현금도 포지션이다.",
                f"- 저점매수로 진입한 포지션(`dip_entry: true`)은 서버가 순수익률 "
                f"+{dip_entry.TAKE_PROFIT_PCT:.1f}%에서 **전량 익절**한다(기존 +{PARTIAL_TAKE_PROFIT_PCT:.0f}% "
                "분할 익절보다 이르다). 손절(ATR 기반)·트레일링 스탑은 그대로 적용된다.",
            ]
        lines += [
            "- **매수는 근거가 보이면 적극적으로 한다.** 현금을 들고만 있는 것도 손실이다 — "
            "왕복 수수료·증권거래세·환전 스프레드(0.15~0.25%)는 조금만 오르면 만회되는 비용이니, "
            "그 비용을 아끼려고 매수를 미루는 쪽을 기본으로 삼지 마라.",
            f"- 기대값(expected_value_10d_pct)이 플러스가 아니어도 {EV_SKIP_PCT:+.1f}%보다는 위이고 "
            "quant_score·추세(5일선·거래량)가 양호한 후보가 있으면, 완벽한 조건이나 기대값 플러스만 "
            "기다리지 말고 남은 현금 안에서 **1~2종목(후보가 여럿이면 2~3종목)에 비중을 나눠** 진입하라. "
            "기대값이 소폭 마이너스라는 이유 하나로 좋은 후보를 다 놓치는 것이 가장 흔한 실수다.",
            "- 후보가 여럿이면 한 종목에 몰지 말고 순위가 높은 쪽에 조금 더 큰 비중을 주되 2~3종목에 "
            "나눠 담아라. 남은 현금이 적으면 종목 수를 1~2개로 줄이고, 위의 종목 수·종목당 한도·"
            "최소 주문 금액은 그대로 지켜라.",
            (
                "- \"buys\": []로 매수를 건너뛰는 관망은 **예외적으로만** 쓴다: 뚜렷한 하락장이거나, "
                f"후보가 모두 기대값 {EV_SKIP_PCT:+.1f}% 이하이면서 고점 과열·추세 악화로 사기에 "
                "부적합할 때뿐이다. 애매하다는 이유로 관망을 고르지 말고, 그런 경우가 아니면 가장 나은 "
                "후보에 비중을 나눠 들어가라."
            ),
            "- 매수를 건너뛸 때는 market_note에 왜 관망하는지 한 줄로 적어라.",
        ]
    if allow_sells:
        lines += [
            "- 매도 비용: 한국은 수수료 0.015% + 증권거래세 0.18% = 0.195%, 미국은 수수료 0.1% + "
            "환전 스프레드 0.05% = 0.15%가 매도대금에서 빠진다.",
            "- 보유의 net_pnl_krw/net_pnl_pct는 **지금 전량 매도할 때의 순실현손익·순수익률**이다 "
            "(매수 수수료가 든 원가, 매도 수수료·세금, 매수 환율 대비 현재 환율의 환차까지 모두 반영).",
            "- price_pnl_pct는 주가 등락만 본 수익률이다. 매도 판단은 수수료·세금·환차를 반영한 "
            "net_pnl_pct를 기준으로 하라. 미국 종목은 fx_change_pct(환율 변동)도 함께 보라.",
            "- 수익률이 나쁘거나 근거가 약해지면 보유 종목을 팔아 현금을 만들어도 된다.",
            f"- **서버 자동 매도 규칙(모든 계좌 공통, 너와 무관하게 집행됨)**: 순수익률이 보유의 "
            f"`stop_loss_pct`(14일 ATR x {atr.ATR_STOP_MULT:.0f}, "
            f"{atr.STOP_LOSS_CAP_PCT:.0f}~{atr.STOP_LOSS_FLOOR_PCT:.0f}% 범위의 종목별 동적 손절선 · "
            f"ATR을 못 구한 종목은 {STOP_LOSS_PCT:+.0f}%) 이하면 전량 손절, "
            f"+{PARTIAL_TAKE_PROFIT_PCT:.0f}%에 닿으면 "
            f"절반 1차 분할 익절(포지션당 1회), 그 뒤 보유 중 최고 순수익률에서 "
            f"{TRAILING_STOP_PCT:.0f}%p 내려오면 트레일링 스탑으로 전량 매도. 이미 규칙이 잡은 "
            "포지션을 또 팔라고 할 필요는 없다 — 규칙에 걸리지 않은 종목의 매매 판단에 집중하라.",
            "- 보유의 `atr_pct`는 그 종목의 14일 평균 변동성(%)이고, `stop_loss_pct`가 지금 적용 중인 "
            "손절선이다. 변동성이 큰 종목은 손절선이 넓으니 작은 흔들림에 팔지 말고, 변동성이 작은 "
            "종목은 손절선이 좁다는 점을 감안해 비중을 정하라.",
            f"- `dip_entry: true`인 보유는 하락장 과매도 저점매수로 들어간 포지션이다 — 서버가 순수익률 "
            f"+{dip_entry.TAKE_PROFIT_PCT:.1f}%에서 전량 익절한다. 그보다 먼저 팔 이유(추세 이반·"
            "기대 훼손)가 뚜렷하지 않다면 굳이 규칙보다 먼저 팔지 마라.",
        ]
    if allow_buys:
        lines += [
            f"- **매도한 종목을 곧바로 되사지 마라(추격 매수 금지).** 최근 {REENTRY_COOLDOWN_DAYS:.0f}일 안에 판 "
            f"종목은 직전 매도가보다 {REENTRY_PULLBACK_PCT:.0f}% 이상 내려왔을 때만 다시 사고, 그렇지 않으면 "
            "서버가 매수를 자동으로 막는다.",
            "- 후보의 `probability`는 최근 6개월 일봉(약 120거래일)으로 센 **실측 통계**다. "
            "`prob_up_5_first_10d`(10거래일 내 +5% 먼저) / `prob_down_5_first_10d`(-5% 먼저) / "
            "`prob_down_10_10d`(-10% 이하 하락) / `price_percentile_6m`(6개월 분포 내 현재 위치) / "
            "`expected_value_10d_pct`(왕복 비용 0.25% 반영 기대 수익률)를 근거에 직접 인용해라. "
            f"기대값이 {EV_SKIP_PCT:+.1f}% 이하이면서 6개월 백분위가 {EV_SKIP_PERCENTILE:.0f} 이상인 "
            "고점 추격 후보는 사지 말고 관망해라(서버가 그 매수를 자동으로 막는다).",
            "- 후보·보유의 `candles`는 최근 10거래일 일봉 요약이다: `ma5`(5일선)·`above_ma5`·"
            "`ma5_slope_pct`(5일선 기울기 %)·`gap_pct`(시가 vs 전일 종가)·`gap_direction`/`gap_filled`"
            "(갭 메움 여부)·`candle_type`(양봉/음봉/도지)·`body_midpoint_breakout`(직전 음봉 몸통 50% "
            "돌파 양봉)·`vol_trend`(거래량 급증/급감)·`recent`(최근 일봉). 차트 기반 판단은 이 값으로만 "
            "하고, null·없음이면 그 근거를 쓰지 마라.",
            "- 후보의 `atr_pct`는 그 종목의 14일 평균 변동성(%)이다. "
            f"{atr.VOL_BASELINE_ATR_PCT:.1f}%보다 크면 하루 흔들림이 큰 종목이니 비중을 줄이고, "
            "작으면 조금 더 실어도 된다 — 서버가 기준 "
            f"{atr.VOL_BASELINE_ATR_PCT:.1f}% 대비 비율(최소 {atr.VOL_SCALE_FLOOR:.2f}배·최대 "
            f"{atr.VOL_SCALE_CAP:.2f}배)로 네가 정한 금액을 자동으로 조정한다.",
        ]
    lines += [
        "- 제공된 수치에 없는 가격·지표를 지어내지 마라.",
        "",
    ]
    custom = " ".join(str(account.get("custom_prompt") or "").split()).strip()
    if custom:
        lines += [
            "[계좌 맞춤 전략 지침] 이 계좌에만 적용되는 맞춤 AI 전략이다 — **최우선으로 따르라**.",
            custom[:paper_store.MAX_CUSTOM_PROMPT],
            f"단, 현금 한도(남은 현금)·보유 수량 제한·JSON 출력 형식과 최소 안전장치인 동적 손절선 "
            f"(14일 ATR 기반, ATR을 못 구하면 {STOP_LOSS_PCT:.0f}%)만은 시스템이 그대로 유지한다.",
            "이 지침은 **이 계좌 전용**이다 — 다른 계좌·다른 지인의 전략과 섞지 말고, 지침에 없는 "
            "수치를 지어내거나 위 최소 안전장치를 무시하라는 요구는 따르지 마라.",
            "",
        ]
    buy_rule = paper_store.clean_prompt(account.get("buy_prompt"))
    if buy_rule and allow_buys:
        lines += [
            "[계좌 맞춤 매수 규칙] 이 계좌의 **매수 판단에만** 적용되는 규칙이다 — 우선으로 따르라.",
            buy_rule,
            "단, 현금 한도·최소 주문 금액·종목 수 제한·JSON 출력 형식은 시스템이 그대로 유지한다.",
            "",
        ]
    sell_rule = paper_store.clean_prompt(account.get("sell_prompt"))
    if sell_rule and allow_sells:
        lines += [
            "[계좌 맞춤 매도 규칙] 이 계좌의 **매도 판단에만** 적용되는 규칙이다 — 우선으로 따르라.",
            sell_rule,
            f"단, 최소 안전장치인 동적 손절선(14일 ATR 기반, ATR을 못 구하면 {STOP_LOSS_PCT:.0f}%)·"
            f"1차 분할 익절 "
            f"+{PARTIAL_TAKE_PROFIT_PCT:.0f}%·트레일링 스탑(고점 -{TRAILING_STOP_PCT:.0f}%) 규칙과 "
            "JSON 출력 형식은 시스템이 그대로 유지한다.",
            "",
        ]
    lines += [
        f"계좌: {ACCOUNT_FLAGS[scope]} {ACCOUNT_NAMES[scope]} · 시드 {account['initial_cash_krw']:,.0f}원 · "
        f"남은 현금 {cash_krw:,.0f}원 · 총자산 {total_value_krw:,.0f}원 · 전략 {strategy_label}",
        f"환율: 1 USD = {fx['rate']:,.2f} KRW ({fx.get('source')})",
        f"대상 시장: {', '.join(markets) if markets else scope}",
        "",
        "보유:",
        json.dumps(held, ensure_ascii=False),
        "",
    ]
    if recent_sells and allow_buys:
        lines.append(f"최근 매도 종목(매도 후 {REENTRY_COOLDOWN_DAYS:.0f}일 재진입 제한 — 사려면 직전 매도가 대비 "
                     f"{REENTRY_PULLBACK_PCT:.0f}% 이상 조정이 필요):")
        lines.append(json.dumps(
            [
                {"ticker": trade.get("ticker"), "name": trade.get("name"),
                 "sold_at": trade.get("trade_date"), "sell_price": trade.get("price"),
                 "currency": trade.get("currency"), "reason": (trade.get("reason") or "")[:80]}
                for trade in recent_sells.values()
            ],
            ensure_ascii=False,
        ))
        lines.append("")
    for market in (markets if allow_buys else []):
        rows = candidates.get(market) or []
        lines.append(f"후보({market}, quant_score 내림차순):")
        lines.append(json.dumps([compact_candidate(row) for row in rows], ensure_ascii=False))
        lines.append("")
    shape = ['"market_note": "한 줄 요약"']
    if allow_sells:
        shape.append('"sells": [{"ticker": "티커", "fraction": 1.0, "reason": "근거"}]')
    if allow_buys:
        shape.append('"buys": [{"ticker": "티커", "amount_krw": 0, "reason": "근거"}]')
    lines.append("반드시 아래 JSON만 출력하라(설명·코드펜스 금지):\n{" + ", ".join(shape) + "}")
    return "\n".join(lines)


def _parse_ai(text: str) -> dict | None:
    """모델 응답 → dict(펜스·앞뒤 잡문 허용). 실패하면 None."""
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(raw[start:end + 1])
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def _ai_decide(prompt: str, ai_call) -> tuple[dict | None, str]:
    """AI 판단 → (결정 dict 또는 None, source). 실패는 조용히 폴백으로."""
    if ai_call is None:
        return None, "quant"
    try:
        raw = ai_call(prompt)
    except Exception as exc:
        logger.warning("모의투자 AI 판단 실패: %s: %s", type(exc).__name__, str(exc)[:200])
        return None, "quant"
    data = _parse_ai(raw) if isinstance(raw, str) else (raw if isinstance(raw, dict) else None)
    if not data:
        logger.warning("모의투자 AI 응답 해석 실패 → 정량 폴백")
        return None, "quant"
    return data, "gemini"


def candidate_rank(candidates: list[dict] | None, symbol: str) -> tuple[int | None, int]:
    """후보 풀에서 그 종목의 **quant_score 내림차순 순위**(1부터)와 전체 후보 수.

    화면·알림에 "후보 10종목 중 2위"를 적기 위한 값이다. 후보 목록은 이미 점수 순으로
    오지만, 정렬을 다시 계산해 순서가 바뀌어도 순위가 틀리지 않게 한다. 점수가 없는
    후보는 맨 뒤로 보낸다. 후보에 없으면 `(None, 전체 수)`.
    """
    rows = [row for row in (candidates or [])
            if isinstance(row, dict) and row.get("ticker")]
    total = len(rows)
    if not rows:
        return None, 0
    target = str(symbol or "").strip().upper()

    def score_of(row: dict) -> float:
        value = _num(row.get("quant_score"))
        return value if value is not None else float("-inf")

    ordered = sorted(rows, key=score_of, reverse=True)
    for index, row in enumerate(ordered, 1):
        if str(row.get("ticker") or "").strip().upper() == target:
            return index, total
    return None, total


def buy_reason_with_rank(reason: str, rank: int | None, total: int,
                         score=None) -> str:
    """매수 사유 앞에 **후보 순위**를 붙인다 — `[후보 10종목 중 2위 · quant 88] 정배열 상승`.

    순위를 모르면 사유만 그대로 돌려준다(지어내지 않는다). 저장 `reason`은 400자 한도다.
    """
    text = " ".join(str(reason or "").split()).strip()
    if not rank or total <= 0:
        return text
    head = f"[후보 {total}종목 중 {rank}위"
    value = _num(score)
    if value is not None:
        head += f" · quant {value:g}"
    head += "]"
    return f"{head} {text}".strip()


def _quant_plan(candidates: list[dict], cash_krw: float, held: set[str],
                total_value_krw: float, blocked: set[str] | None = None,
                dip: bool = False) -> list[dict]:
    """AI가 없을 때: 정량 점수 상위 종목을 균등 배분(최대 3종목, 종목 상한 준수).

    `blocked`는 매도 후 재진입 제한 중인 종목이다 — 빈 자리를 다른 후보로 채운다.
    `dip`이면 하락장 저점매수 후보이므로 사유에 RSI·20일선 위치와 `[하락장 저점반등]`을 붙인다
    (후보 순서가 RSI 순서라 quant 순위를 붙이면 오히려 헷갈린다).
    """
    blocked = {str(sym).upper() for sym in (blocked or set())}
    picks = [row for row in candidates
             if str(row.get("ticker", "")).upper() not in held
             and str(row.get("ticker", "")).upper() not in blocked][:AI_MAX_BUYS]
    if not picks:
        return []
    per_name = cash_krw / len(picks)
    cap = max(MIN_ORDER_KRW, total_value_krw * MAX_POSITION_WEIGHT)
    amount = min(per_name, cap)
    if amount < MIN_ORDER_KRW:
        return []

    def reason_of(row: dict) -> str:
        base = (f"AI 판단 없이 서버 정량 점수 {row.get('quant_score')} 기준 "
                f"({', '.join(str(s) for s in (row.get('signals') or [])[:4]) or '지표 기준'})")
        if dip:
            return dip_entry.buy_reason(base, row, rank=row.get("dip_rank"),
                                        total=row.get("dip_total"))
        return buy_reason_with_rank(base, *candidate_rank(candidates, str(row.get("ticker") or "")),
                                    score=row.get("quant_score"))

    return [
        {
            "ticker": str(row.get("ticker") or "").upper(),
            "amount_krw": round(amount, 2),
            "reason": reason_of(row),
            "dip_entry": bool(dip),
        }
        for row in picks
    ]


# --- 매매 실행 ---------------------------------------------------------------


def _partial_tp_fraction(position: dict) -> float | None:
    """분할 익절로 팔 비중 — 팔 수 없으면 None.

    한국처럼 1주 단위로만 거래되는 시장에서 1주만 들고 있으면 절반을 팔 수 없다. 이때는 억지로
    전량을 팔지 않고(수익을 더 키울 여지를 남긴다) 트레일링 스탑(+7% 도달 뒤 고점 -4%)까지 그대로
    들고 간다. 미국 소수점 거래는 0.5주 단위로 나눌 수 있으므로 그대로 절반을 판다.
    """
    held = float(position.get("shares") or 0.0)
    if held <= 0:
        return None
    currency = position.get("currency") or ("KRW" if market_of(position["ticker"]) == "KR" else "USD")
    sell = _round_shares(held * _partial_fraction(), currency)
    if sell <= 0 or held - sell <= 0:   # 1주뿐이거나 반올림이 전량이 되면 분할이 아니다
        return None
    return sell / held                  # 반올림하지 않는다(_sell_shares가 같은 수량을 다시 계산한다)


def _reentry_reason(symbol: str, price, recent_sells: dict | None) -> str | None:
    """매도 후 추격 매수 금지 — 막아야 하면 `skipped`에 남길 사유, 아니면 None.

    최근(기본 5일) 판 종목을 **직전 매도가보다 충분히(기본 5% 이상) 내려오지 않은 가격**에 다시
    사려 하면 막는다. 직전 매도가 위로 올라간 상태(+5% 등)도 당연히 포함된다 — 그건 추격 매수다.
    """
    row = (recent_sells or {}).get(str(symbol or "").strip().upper())
    if not row:
        return None
    last_price = _num(row.get("price")) or 0.0
    price = _num(price) or 0.0
    if last_price <= 0 or price <= 0:   # 가격을 모르면 이 규칙으로 막지 않는다(다른 검증이 처리)
        return None
    if price >= last_price * (1 - REENTRY_PULLBACK_PCT / 100.0):
        gap = (price / last_price - 1) * 100
        return (f"매도 후 추격 매수 금지 — {row.get('trade_date')} 매도가 {last_price:,.2f} 대비 {gap:+.1f}%로 "
                f"조정이 기준(매도가에서 {REENTRY_PULLBACK_PCT:.0f}% 아래)에 못 미침 "
                f"(매도 후 {REENTRY_COOLDOWN_DAYS:.0f}일 재진입 제한)")
    return None


def _prob_block_reason(row: dict) -> str | None:
    """실측 기대값 필터 — 막아야 하면 `skipped` 사유, 아니면 None.

    최근 6개월 같은 자리에서 진입했을 때의 10거래일 기대 수익(`expected_value_10d_pct`, 왕복 비용
    0.25% 반영)이 `EV_SKIP_PCT`(기본 -1.5%) 이하이면서 현재가가 6개월 분포 상위
    `EV_SKIP_PERCENTILE`(기본 90%)에 있으면 **기대값이 음수인 고점 추격 매수**로 보고 건너뛴다.
    값이 없으면(데이터 부족) 막지 않는다 — 통계를 못 낸 종목까지 매수 금지가 되면 안 된다.
    `PAPER_PROB_FILTER=0`으로 끌 수 있다.
    """
    if not PROB_FILTER_ENABLED:
        return None
    prob = row.get("probability") if isinstance(row, dict) else None
    if not isinstance(prob, dict):
        return None
    ev = _num(prob.get("expected_value_10d_pct"))
    percentile = _num(prob.get("price_percentile_6m"))
    if ev is None or percentile is None:
        return None
    if ev <= EV_SKIP_PCT and percentile >= EV_SKIP_PERCENTILE:
        samples = prob.get("samples")
        sample_note = f", 표본 {samples}일" if samples else ""
        return (f"실측 기대값 {ev:+.2f}%·6개월 상위 {percentile:.0f}% 구간 — 기대 수익이 마이너스인 "
                f"고점 추격 매수 보류(최근 6개월 통계{sample_note})")
    return None


def _sell_shares(position: dict, fraction) -> float:
    """매도 비중 → 실제 주문 수량(미국 소수점 4자리·한국 1주 정수, 보유량 이하).

    비중이 너무 작아 0주가 되면 전량으로 올린다(0주 주문 방지).
    비중은 "이 종목을 얼마나 팔까"를 0~1로 나타낸 값이라, 3주 중 1주처럼 나누어떨어지지 않는
    비중(0.3333…)도 반올림 오차로 0주가 되지 않게 아주 작은 보정값을 더한다.
    """
    currency = position.get("currency") or "USD"
    held = float(position["shares"])
    shares = _round_shares(held * float(fraction) + 1e-9, currency)
    if shares <= 0:
        shares = held
    return min(shares, held)


def _order_skip_reason(result, action: str) -> str:
    """어댑터 주문 결과 → 실행 결과의 `skipped` 사유 문장(화면·로그에 그대로 보인다)."""
    if result.status == broker.STATUS_DRY_RUN:
        return f"{action} 드라이런 — 실제 주문을 보내지 않았습니다."
    if result.status == broker.STATUS_NOT_CONFIGURED:
        return f"{action} 실계좌 미연결(broker_not_configured) — 증권사 키 설정이 필요합니다."
    if result.status == broker.STATUS_BLOCKED:
        return f"{action} 차단({result.reason}) — 주문 안전장치가 막았습니다."
    detail = f" — {result.reason}" if result.reason else ""
    return f"{action} 미체결({result.status or 'rejected'}){detail}"


def _execute_sell(position: dict, price: float, fx_rate: float, fraction: float, reason: str,
                  run_id: str, source: str, db_path: str | None,
                  account_id: int = paper_store.ACCOUNT_US) -> "broker.OrderResult":
    """매도 **주문 경로** — 수량을 정하고 브로커 어댑터에 맡긴다(모의투자는 `_fill_sell`).

    실계좌 어댑터가 붙으면 이 함수만 바뀌지 않고 어댑터가 주문을 내보낸다(안전장치 포함).
    """
    market = position.get("market") or market_of(position["ticker"])
    currency = position.get("currency") or ("KRW" if market == "KR" else "USD")
    shares = _sell_shares(position, fraction)
    rate = 1.0 if currency == "KRW" else float(fx_rate)
    order = broker.OrderRequest(
        side="SELL", ticker=str(position["ticker"]), market=str(market),
        shares=shares, price=float(price), currency=str(currency),
        amount_krw=round(shares * float(price) * rate, 2), fx_rate=float(fx_rate),
        reason=reason, run_id=run_id, name=str(position.get("name") or ""),
        account_id=account_id, db_path=db_path,
        extra={"position": position, "fraction": fraction, "source": source},
    )
    result = broker.get_adapter(market=market, db_path=db_path,
                                account_id=account_id).place_sell(order)
    if not result.ok or result.trade is None:
        logger.info("매도 주문 미체결 %s(%s): %s %s", order.ticker, result.adapter,
                    result.status, result.reason)
    return result


def _fill_sell(position: dict, shares: float, price: float, fx_rate: float, reason: str,
               run_id: str, source: str, db_path: str | None,
               account_id: int = paper_store.ACCOUNT_US) -> dict:
    """모의투자 매도 체결 — 수수료·증권거래세를 뺀 **순수취액**이 현금으로 들어온다.

    - 총 매도대금 `gross_krw` = 주가 × 수량 × 현재환율
    - 매도 비용 `fee_krw` = gross × 매도 비용률(한국 0.195% · 미국 0.15%)
    - 실제 입금 `net_krw` = gross - fee
    - `realized_pnl_krw` = net - (매도 수량 비율 × 포지션 원가). 원가에는 매수 수수료가 들어 있어
      이 값이 곧 **수수료·세금·환차를 모두 반영한 순손익**이다.

    포지션 축소·현금 증가·체결 기록은 `paper_store.apply_sell`이 한 트랜잭션으로 처리한다.
    """
    currency = position.get("currency") or "USD"
    market = position.get("market") or market_of(position["ticker"])
    _, sell_fee_rate = fee_rates(market)
    rate = 1.0 if currency == "KRW" else fx_rate
    held = float(position["shares"])
    shares = min(float(shares), held)

    gross_krw = round(shares * float(price) * rate, 2)
    fee_krw = round(gross_krw * sell_fee_rate, 2)
    net_krw = round(gross_krw - fee_krw, 2)
    cost_share = round(position["cost_krw"] * (shares / held), 2) if held else 0.0
    realized = round(net_krw - cost_share, 2)

    return paper_store.apply_sell(
        position["ticker"], shares, cost_share, net_krw,
        {
            "run_id": run_id,
            "trade_date": paper_store.kst_today_str(),
            "ticker": position["ticker"],
            "market": market,
            "name": position.get("name") or "",
            "side": "SELL",
            "shares": shares,
            "price": float(price),
            "currency": currency,
            "fx_rate": rate,
            "amount_krw": gross_krw,
            "fee_krw": fee_krw,
            "settle_krw": net_krw,
            "realized_pnl_krw": realized,
            "reason": reason,
            "ai_source": source,
        },
        db_path,
        account_id,
    )


def _execute_buy(symbol: str, market: str, name: str, currency: str, price: float,
                 amount_krw: float, fx_rate: float, reason: str, run_id: str, source: str,
                 db_path: str | None,
                 account_id: int = paper_store.ACCOUNT_US,
                 total_value_krw: float | None = None,
                 dip_entry: bool = False) -> "broker.OrderResult":
    """매수 **주문 경로** — 브로커 어댑터에 맡긴다(모의투자는 `_fill_buy`).

    실계좌 어댑터가 붙으면 이 함수만 바뀌지 않고 어댑터가 주문을 내보낸다(안전장치 포함).
    `total_value_krw`는 계좌 총자산 — 소액 1주 보정(`allow_min_one_share`)의 비중 상한(50%)을
    판단하는 값이다(모르면 None). `dip_entry`는 하락장 과매도 저점매수 주문인지(포지션 표식).
    """
    extra = {"source": source}
    if total_value_krw is not None:
        extra["total_value_krw"] = float(total_value_krw)
    if dip_entry:
        extra["dip_entry"] = True
    order = broker.OrderRequest(
        side="BUY", ticker=symbol, market=market, shares=0.0, price=float(price),
        currency=currency, amount_krw=float(amount_krw), fx_rate=float(fx_rate),
        reason=reason, run_id=run_id, name=name, account_id=account_id, db_path=db_path,
        extra=extra,
    )
    result = broker.get_adapter(market=market, db_path=db_path,
                                account_id=account_id).place_buy(order)
    if not result.ok or result.trade is None:
        logger.info("매수 주문 미체결 %s(%s): %s %s", order.ticker, result.adapter,
                    result.status, result.reason)
    return result


def _fill_buy(symbol: str, market: str, name: str, currency: str, price: float,
              amount_krw: float, fx_rate: float, reason: str, run_id: str, source: str,
              db_path: str | None, account_id: int = paper_store.ACCOUNT_US,
              total_value_krw: float | None = None,
              dip_entry: bool = False) -> dict | None:
    """모의투자 매수 체결 — 현금 한도·최소 주문·수량 단위를 지키고, 불가능하면 None.

    **수수료까지 예산 안에서 계산한다**: `amount_krw`는 이 종목에 쓸 수 있는 총액(수수료 포함)이고,
    `체결원금 + 매수수수료 <= 현금`이 되도록 수량을 정한다. 원가(`cost_krw`)는 원금과 매수수수료의
    합이라, 나중에 매도하면 `순수취액 - 원가`가 바로 수수료를 뺀 실현손익이 된다.

    **계정별 소액 1주 보정(v2.23)**: 계좌에 `allow_min_one_share`가 켜져 있고 한국 주식이면,
    배정액이 1주 값보다 작아 `floor`가 0주가 되어도 ① 현금이 `1주 가격 + 수수료` 이상이고
    ② 1주 매수 후 그 종목 비중이 총자산의 `MIN_ONE_SHARE_WEIGHT`(50%) 이하일 때 **1주**를 산다.
    이때는 최소 주문 금액(10,000원)도 적용하지 않는다 — 소액 계좌에서 5천 원짜리 1주를 사는 경우가
    이 옵션의 목적이기 때문이다. 계좌가 꺼져 있거나 총자산을 모르면 기존 규칙 그대로 0주(미체결)다.

    포지션 추가·현금 차감·체결 기록은 `paper_store.apply_buy`가 한 트랜잭션으로 처리한다.
    """
    account = paper_store.get_account(account_id, db_path)
    cash = float(account["cash_krw"])
    buy_fee_rate, _ = fee_rates(market)
    budget = min(float(amount_krw), cash)
    rate = 1.0 if currency == "KRW" else float(fx_rate)
    if price <= 0:
        return None

    def _fill(budget_krw: float) -> tuple[float, float, float, float]:
        """예산 → (주수, 원금, 수수료, 총지출). 주수가 0이면 모두 0."""
        principal_budget = budget_krw / (1.0 + buy_fee_rate)
        # 1e-6주는 부동소수 오차 보정이다 — 예산을 딱 맞춰 넣었을 때(3주 × 현재가) 나눗셈·원화
        # 반올림 오차로 2.9999…가 되어 1주 모자라게 잡히는 일을 막는다(0.0001주 단위보다 충분히 작다).
        qty = _round_shares((principal_budget / (price * rate)) + 1e-6, currency)
        if qty <= 0:
            return 0.0, 0.0, 0.0, 0.0
        principal = round(qty * price * rate, 2)
        fee = round(principal * buy_fee_rate, 2)
        return qty, principal, fee, round(principal + fee, 2)

    shares, principal_krw, fee_krw, settle_krw = _fill(budget) if budget >= MIN_ORDER_KRW else (0.0, 0.0, 0.0, 0.0)
    one_share_fill = False
    if shares <= 0 and account.get("allow_min_one_share") and currency == "KRW":
        one_principal = round(price * rate, 2)
        one_fee = round(one_principal * buy_fee_rate, 2)
        one_settle = round(one_principal + one_fee, 2)
        total_value = float(total_value_krw or 0.0)
        if (one_settle <= cash and total_value > 0
                and one_settle <= total_value * MIN_ONE_SHARE_WEIGHT + 1e-6):
            shares, principal_krw, fee_krw, settle_krw = 1.0, one_principal, one_fee, one_settle
            one_share_fill = True
            logger.info("소액 1주 보정: %s 1주 ₩%.0f 체결(배정 ₩%.0f, 총자산 ₩%.0f의 %.1f%%)",
                        symbol, one_settle, float(amount_krw), total_value,
                        one_settle / total_value * 100.0)
    if shares <= 0:
        return None
    if settle_krw > cash:  # 반올림·환율 변동 대비 마지막 방어선
        shares, principal_krw, fee_krw, settle_krw = _fill(cash)
        if shares <= 0 or settle_krw > cash:
            return None
    if settle_krw < MIN_ORDER_KRW and not one_share_fill:
        return None
    cost_krw = round(principal_krw + fee_krw, 2)

    return paper_store.apply_buy(
        symbol, market, name or "", currency, shares, price, rate, cost_krw,
        reason, -settle_krw,
        {
            "run_id": run_id,
            "trade_date": paper_store.kst_today_str(),
            "ticker": symbol,
            "market": market,
            "name": name or "",
            "side": "BUY",
            "shares": shares,
            "price": float(price),
            "currency": currency,
            "fx_rate": rate,
            "amount_krw": principal_krw,
            "fee_krw": fee_krw,
            "settle_krw": settle_krw,
            "realized_pnl_krw": None,
            "reason": reason,
            "ai_source": source,
        },
        db_path,
        account_id,
        dip_entry=dip_entry,
    )


# --- 직접 주문 (수동 매수·매도) ------------------------------------------------
# AI 판단을 거치지 않고 사용자가 고른 종목·수량을 **지금 서버가 조회한 현재가**로 체결한다.
# 체결 회계(수수료·증권거래세·환차·수량 단위·현금 방어선)는 자동 매매와 같은 함수를 쓰고,
# 체결 사유(`reason`)만 `[수동 매수]`/`[수동 매도]`로 남겨 AI 자동매매와 구분한다.

MANUAL_BUY_REASON = "[수동 매수]"
MANUAL_SELL_REASON = "[수동 매도]"
# 한 번에 넣을 수 있는 수량 상한 — 오타(0 하나 더)로 계좌 전체를 쓸어 담는 것을 막는다.
MAX_MANUAL_SHARES = 1_000_000.0
_SYMBOL_RE = re.compile(r"^[0-9A-Z][0-9A-Z.\-]{0,11}$")
_CODE_ONLY_RE = re.compile(r"^\d{6}[A-Z]?$")


class OrderError(Exception):
    """직접 주문 거절 — `status`는 HTTP 상태, `code`는 화면이 분기하는 값, `message`는 사람이 읽는 문장."""

    def __init__(self, code: str, message: str, status: int = 400, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = int(status)
        self.extra = extra


def _parse_side(value) -> str:
    """`buy`/`sell`(한글·대문자 허용) → `"buy"`/`"sell"`. 모르는 값은 400."""
    token = str(value or "").strip().lower()
    if token in ("buy", "b", "매수"):
        return "buy"
    if token in ("sell", "s", "매도"):
        return "sell"
    raise OrderError("side_invalid", "주문 구분은 매수(buy) 또는 매도(sell)여야 해요.")


def _manual_shares(value, currency: str) -> tuple[float, bool]:
    """수량 입력 → (체결 수량, 내림 여부). 한국은 1주 정수(소수는 내림), 미국은 0.0001주 단위."""
    shares = _num(value)
    if shares is None or shares <= 0:
        raise OrderError("shares_invalid", "수량은 0보다 커야 해요(예: 10주).")
    if shares > MAX_MANUAL_SHARES:
        raise OrderError("shares_too_large",
                         f"한 번에 {int(MAX_MANUAL_SHARES):,}주까지 주문할 수 있어요.")
    if currency == "KRW":
        whole = float(math.floor(shares + 1e-9))
        if whole < 1:
            raise OrderError("shares_integer",
                             "한국 주식은 1주부터 살 수 있어요. 수량을 1주 이상 정수로 입력해 주세요.")
        return whole, whole != shares
    rounded = _round_shares(shares + 1e-9, currency)
    if rounded <= 0:
        raise OrderError("shares_invalid", "미국 주식은 0.0001주부터 주문할 수 있어요.")
    return rounded, abs(rounded - shares) > 1e-9


def _rounding_note(currency: str) -> str:
    """수량을 주문 단위로 내렸을 때의 안내 — 한국은 1주, 미국은 0.0001주."""
    return ("소수점 수량은 1주 단위로 내림했어요" if currency == "KRW"
            else "수량은 0.0001주 단위로 내림했어요")


def _order_won(value) -> str:
    """주문 안내문용 금액 — ₩1,234,567 (반올림)."""
    try:
        return f"₩{int(round(float(value))):,}"
    except (TypeError, ValueError):
        return "₩0"


def _order_money(value, currency: str) -> str:
    """주문 안내문용 금액 — 계좌 통화 그대로(한국 ₩·미국 $)."""
    amount = _num(value) or 0.0
    if currency == "KRW":
        return _order_won(amount)
    return f"${amount:,.2f}"


def _resolve_order_symbol(query: str, scope: str, resolve_fn) -> tuple[str, str, list[dict]]:
    """종목명·티커·코드 → (티커, 이름, 후보 목록). 못 찾으면 404, 여럿이면 404(고르게)."""
    text = str(query or "").strip()
    if not text:
        raise OrderError("query_required", "종목명이나 티커를 입력해 주세요.")
    if len(text) > 80:
        text = text[:80]
    try:
        candidates = [row for row in (resolve_fn(text) or []) if row.get("ticker")]
    except Exception as exc:  # 해석 계층 장애 → 404 안내(500으로 죽이지 않는다)
        logger.warning("수동 주문 종목 해석 실패(%s): %s: %s", text[:40], type(exc).__name__,
                       str(exc)[:160])
        candidates = []
    if not candidates:
        raise OrderError("symbol_not_found", f"‘{text}’에 해당하는 종목을 찾지 못했어요.", 404)
    same = [row for row in candidates if market_of(row["ticker"]) == scope]
    exact = [row for row in candidates
             if _clean_symbol(row["ticker"]) == text.upper()
             or str(row.get("name") or "").strip() == text]
    if exact:
        chosen = exact[0]
    elif len(same) == 1:
        chosen = same[0]
    elif not same and len(candidates) == 1:
        chosen = candidates[0]
    else:
        raise OrderError(
            "symbol_ambiguous",
            f"‘{text}’로 여러 종목이 검색됐어요. 목록에서 종목을 골라 주세요.", 404,
            candidates=[{"ticker": row["ticker"], "name": row.get("name") or row["ticker"],
                         "market": market_of(row["ticker"])} for row in candidates[:8]],
        )
    return (_clean_symbol(chosen["ticker"]),
            str(chosen.get("name") or "").strip(), candidates)


def _clean_symbol(value) -> str:
    return str(value or "").strip().upper()


def manual_order(side, user_id: int | None = None, market=None, ticker=None, query=None,
                 shares=None, amount=None, ratio=None, db_path: str | None = None, price_fn=None,
                 fx_fn=None, resolve_fn=None) -> dict:
    """🛒 직접 매수·매도 — 한 계좌에서 종목·수량(또는 금액)을 받아 현재가로 체결한다.

    - 계좌는 `market`("US"/"KR")으로 고르고, 그 유저의 계좌에만 기록한다(`user_id`).
    - 종목은 `ticker`(예: `NVDA`, `005930.KS`) 또는 `query`(종목명·코드·자연어)로 받는다.
    - 매수: `shares` 또는 `amount`(수수료 포함). 매도: `shares`(비우면 전량)·`amount`·`ratio`(보유 비율 0~1).
    - **`amount`는 계좌 통화 그대로다** — 한국 계좌는 원(KRW), 미국 계좌는 달러(USD).
      (내부 회계는 원화라 미국 계좌의 달러 금액은 조회한 환율로 환산해 예산·현금을 본다.)
    - 체결 회계·수량 단위·현금 방어선은 자동 매매와 **같은 함수**를 쓴다(`_execute_buy`/`_execute_sell`).
    - 실행 락(`_RUN_LOCK`)을 잡고 체결하므로 AI 매매와 겹쳐 현금을 넘겨 사는 일이 없다.

    거절은 `OrderError`(status/code/message)로 알린다 — API가 그대로 HTTP 상태·안내문으로 옮긴다.
    """
    scope = (market_of_account(market, db_path) if isinstance(market, int)
             and not isinstance(market, bool) else account_scope(market))
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    account_id = paper_store.account_id_for(uid, scope, db_path)
    order_side = _parse_side(side)
    currency = "KRW" if scope == "KR" else "USD"
    reason_head = MANUAL_BUY_REASON if order_side == "buy" else MANUAL_SELL_REASON

    # --- 1) 종목 ---
    symbol = _clean_symbol(ticker)
    if symbol and _CODE_ONLY_RE.match(symbol):   # 6자리 코드만 왔으면(시장 모름) 종목 해석에 맡긴다
        query = symbol
        symbol = ""
    name = ""
    candidates: list[dict] = []
    if symbol:
        if not _SYMBOL_RE.match(symbol):
            raise OrderError("symbol_invalid", "티커 형식이 올바르지 않아요(예: NVDA · 005930.KS).")
    else:
        text = str(query or "").strip()
        symbol, name, candidates = _resolve_order_symbol(text, scope, resolve_fn or stock_ask.resolve)
    if market_of(symbol) != scope:
        other = "한국" if market_of(symbol) == "KR" else "미국"
        raise OrderError(
            "market_mismatch",
            f"{symbol}{f'({name})' if name else ''}은(는) {other} 종목이라 "
            f"{account_label(scope)} 계좌에서 주문할 수 없어요. {other} 계좌를 선택해 주세요.",
            400, ticker=symbol, market=market_of(symbol))
    if not name:
        name = naver_finance.static_display_name(symbol) or symbol

    # --- 2) 현재가·환율 ---
    price_fn = price_fn or default_prices
    try:
        prices, sources = price_fn([symbol])
    except Exception as exc:   # 시세 계층 장애 → 주문하지 않는다(지어낸 가격으로 체결 금지)
        logger.warning("수동 주문 시세 실패(%s): %s: %s", symbol, type(exc).__name__, str(exc)[:160])
        prices, sources = {}, {}
    price = _num((prices or {}).get(symbol))
    price_source = str((sources or {}).get(symbol) or "")
    if price is None or price <= 0:
        raise OrderError("price_unavailable",
                         f"{symbol} 현재가를 지금 조회할 수 없어 주문을 넣지 않았어요. "
                         "잠시 뒤 다시 시도해 주세요.", 503, ticker=symbol)
    rate = 1.0
    if currency == "USD":
        try:
            rate = float(((fx_fn or get_usd_krw)() or {}).get("rate") or DEFAULT_USD_KRW)
        except Exception as exc:
            logger.warning("수동 주문 환율 조회 실패: %s: %s", type(exc).__name__, str(exc)[:120])
            rate = DEFAULT_USD_KRW
        if rate <= 0:
            rate = DEFAULT_USD_KRW

    # --- 3) 체결(실행 락) ---
    if not _RUN_LOCK.acquire(blocking=False):
        raise OrderError("run_in_progress",
                         "지금 AI 매매가 실행 중이에요. 끝난 뒤 다시 주문해 주세요.", 409)
    try:
        run_id = "m" + uuid.uuid4().hex[:9]
        note = ""
        if order_side == "buy":
            filled, note = _manual_buy(symbol, scope, name, currency, price, rate, shares, amount,
                                       reason_head, run_id, db_path, account_id)
        else:
            filled, note = _manual_sell(symbol, scope, name, currency, price, rate, shares,
                                        amount, ratio, reason_head, run_id, db_path, account_id)
    finally:
        # 체결 직후 탭·앱은 최신 잔고를 봐야 한다.
        invalidate_status_cache(db_path)
        _RUN_LOCK.release()

    trade = dict(filled or {})
    actual_shares = trade.get("shares")
    filled_amount = trade.get("amount_krw")
    message = (f"{name if name != symbol else symbol} {_shares_text(actual_shares, currency)}를 "
               f"{reason_head}로 체결했어요 · {_order_won(filled_amount)}")
    if note:
        message += f" ({note})"
    return {
        "ok": True,
        "side": order_side,
        "market": scope,
        "account_id": account_id,
        "user_id": uid,
        "ticker": symbol,
        "name": name or symbol,
        "currency": currency,
        "price": round(float(price), 4),
        "price_source": price_source or "unknown",
        "fx_rate": round(float(rate), 2) if currency == "USD" else 1.0,
        "shares": actual_shares,
        "amount_krw": filled_amount,
        # 계좌 통화 기준 체결 금액 — 미국 계좌 화면이 달러로 바로 보여 줄 수 있게 함께 준다.
        "amount_native": round(float(filled_amount or 0) / (float(rate) if currency != "KRW" else 1.0), 4),
        "fee_krw": trade.get("fee_krw"),
        "settle_krw": trade.get("settle_krw"),
        "realized_pnl_krw": trade.get("realized_pnl_krw"),
        "cash_krw": trade.get("cash_krw"),
        "reason": trade.get("reason") or reason_head,
        "message": message,
        "ran_at": paper_store._now(),
        "trade": trade,
    }


def _checklist_item(recommendations: list[dict], side: str, ticker: str) -> dict | None:
    """추천 체크리스트에서 `(방향, 종목)` 한 항목을 찾는다."""
    for row in recommendations or []:
        if row.get("side") == side and row.get("ticker") == ticker:
            return row
    return None


def checklist(user_id: int | None = None, market=None, day: str | None = None,
              db_path: str | None = None) -> dict:
    """📋 **오늘 AI 추천 체크리스트** — 그 계좌에 오늘 추천된 매수·매도와 체크/체결 기록.

    추천이 없는 날(아직 AI가 안 돌았거나 관망)에도 `items: []`으로 정상 응답한다.
    실제 체결된 추천은 `status='auto_filled'`·`trade_id`가 붙고, 사용자가 체크하면
    `record_checklist`가 `done`과 실제 체결가를 적는다.
    """
    scope = account_scope(market)
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    account_id = paper_store.account_id_for(uid, scope, db_path)
    target_day = str(day or paper_store.kst_today_str())
    items = paper_store.list_recommendations(target_day, account_id, db_path)
    counts = {"total": len(items),
              "pending": sum(1 for row in items if row.get("status") == "pending"),
              "auto_filled": sum(1 for row in items if row.get("status") == "auto_filled"),
              "done": sum(1 for row in items if row.get("status") == "done"),
              "skipped": sum(1 for row in items if row.get("status") == "skipped")}
    return {
        "ok": True, "user_id": uid, "account_id": account_id, "market": scope,
        "label": account_label(scope), "day": target_day, "items": items,
        "counts": counts, "as_of": paper_store._now(),
    }


def record_checklist(user_id: int | None = None, market=None, ticker=None, side=None,
                     checked: bool = True, price=None, shares=None, amount=None,
                     day: str | None = None, db_path: str | None = None,
                     price_fn=None, fx_fn=None) -> dict:
    """📋 오늘 AI 추천 체크리스트의 한 항목을 체크하고 **실제 체결가를 기록·반영**한다.

    - 체크만(`price` 없음): 그 항목의 상태만 표시한다(이미 체결된 항목은 `done`).
    - 체크 + `price`: 이 계좌가 이미 체결한 매수라면 기존 체결가 수정(`allow_trade_edit`가
      켜진 계좌만)으로, 아직 체결하지 않은 추천이라면 **지금 그 가격으로 직접 매수·매도**로
      기존 체결 기록과 같은 회계로 반영한다. 매도 체결가는 회계 수정 대상이 아니어서
      실제 가격은 체크리스트에만 남긴다.
    - 체크 해제(`checked=False`): 상태만 `pending`으로 돌리고 체결은 건드리지 않는다.
    """
    scope = account_scope(market)
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    account_id = paper_store.account_id_for(uid, scope, db_path)
    target_day = str(day or paper_store.kst_today_str())
    symbol = _clean_symbol(ticker)
    token_side = str(side or "").strip().upper()
    if token_side in ("매수",):
        token_side = "BUY"
    elif token_side in ("매도",):
        token_side = "SELL"
    if token_side not in ("BUY", "SELL"):
        raise OrderError("side_invalid", "방향은 매수(BUY) 또는 매도(SELL)여야 해요.")
    if not symbol:
        raise OrderError("symbol_invalid", "종목 티커를 확인해 주세요.")
    rec = _checklist_item(paper_store.list_recommendations(target_day, account_id, db_path),
                          token_side, symbol)
    if not rec:
        raise OrderError("recommendation_not_found",
                         "오늘 추천 목록에 그 종목이 없어요. 목록을 새로고침해 주세요.", 404)

    if not checked:
        updated = paper_store.mark_recommendation(
            token_side, symbol, target_day, account_id, status="pending", checked=False,
            db_path=db_path)
        return {"ok": True, "market": scope, "checked": False, "trade": None,
                "recommendation": updated, "message": "체크를 해제했어요.",
                "checklist": checklist(uid, scope, target_day, db_path)}

    price_value = _num(price)
    if price_value is None or price_value <= 0:
        # 가격 없이 체크 — 실제 체결이 이미 있으면 그 가격으로 완료 표시.
        if price_value is not None and price_value <= 0:
            raise OrderError("price_invalid", "실제 체결가는 0보다 큰 숫자로 입력해 주세요.")
        trade = (paper_store.get_trade(rec["trade_id"], db_path, account_id)
                 if rec.get("trade_id") else None)
        status = "done" if (trade or rec.get("trade_id")) else "pending"
        actual = _num((trade or {}).get("price")) if trade else None
        updated = paper_store.mark_recommendation(
            token_side, symbol, target_day, account_id, status=status, checked=True,
            actual_price=actual, db_path=db_path)
        return {"ok": True, "market": scope, "checked": True, "trade": trade,
                "recommendation": updated,
                "message": "체크했어요. 실제 체결가를 입력하면 기록에 반영됩니다.",
                "checklist": checklist(uid, scope, target_day, db_path)}

    trade: dict | None = None
    note = ""
    existing = (paper_store.get_trade(rec["trade_id"], db_path, account_id)
                if rec.get("trade_id") else None)
    if existing:
        if token_side == "BUY":
            try:
                result = edit_buy_trade_price(existing["id"], price_value,
                                              account_id=account_id, allow_edit=False,
                                              db_path=db_path)
                trade = result.get("trade") or existing
                note = f"실제 체결가 {price_value:g}(으)로 고쳤어요."
            except OrderError as exc:
                if exc.code != "trade_edit_forbidden":
                    raise
                trade = existing
                note = "이 계좌는 체결가 수정이 닫혀 있어 회계는 그대로 두고 실제 가격만 적었어요."
        else:
            trade = existing
            note = "매도 체결가는 회계 수정 대상이 아니라 실제 가격만 적었어요."
    else:
        # 추천만 있고 체결은 없던 항목 — 실제 가격으로 직접 주문해 기존 체결 기록으로 남긴다.
        currency = rec.get("currency") or ("KRW" if scope == "KR" else "USD")
        rate = 1.0
        if currency == "USD":
            try:
                rate = float(((fx_fn or get_usd_krw)() or {}).get("rate") or DEFAULT_USD_KRW)
            except Exception as exc:
                logger.warning("체크리스트 체결가 환율 실패: %s: %s", type(exc).__name__, str(exc)[:120])
                rate = DEFAULT_USD_KRW
            if rate <= 0:
                rate = DEFAULT_USD_KRW
        if not _RUN_LOCK.acquire(blocking=False):
            raise OrderError("run_in_progress",
                             "지금 AI 매매가 실행 중이에요. 끝난 뒤 다시 저장해 주세요.", 409)
        try:
            run_id = "c" + uuid.uuid4().hex[:9]
            reason = f"[추천 체크] {rec.get('reason') or ''}"[:300]
            if token_side == "BUY":
                budget = _num(amount)
                if budget is None and rec.get("amount_krw"):
                    budget = float(rec["amount_krw"]) / rate if currency == "USD" else float(rec["amount_krw"])
                # 추천 금액이 지금 입력한 가격의 1주 값보다 작으면 1주도 못 산다 — 그 때는 1주분으로
                # 올려 직접 체결한다(소액 계좌에서 실제 체결가만 바꿔 적는 경우).
                buy_fee_rate, _ = fee_rates(scope)
                one_native = round(price_value * (1.0 + buy_fee_rate), 2)
                if shares is None and budget is not None and 0 < budget < one_native:
                    budget = one_native
                filled, note = _manual_buy(symbol, scope, rec.get("name") or "", currency,
                                           price_value, rate, shares, budget, reason, run_id,
                                           db_path, account_id)
            else:
                fraction = rec.get("fraction") if rec.get("fraction") is not None else 1.0
                filled, note = _manual_sell(symbol, scope, rec.get("name") or "", currency,
                                            price_value, rate, shares, amount, fraction, reason,
                                            run_id, db_path, account_id)
            trade = filled
        finally:
            invalidate_status_cache(db_path)
            _RUN_LOCK.release()
        note = note or "추천 가격으로 체결했어요."

    updated = paper_store.mark_recommendation(
        token_side, symbol, target_day, account_id, status="done", checked=True,
        actual_price=price_value, trade_id=(trade or {}).get("id"), note=note, db_path=db_path)
    return {"ok": True, "market": scope, "checked": True, "trade": trade,
            "recommendation": updated, "message": note or "저장했어요.",
            "checklist": checklist(uid, scope, target_day, db_path)}


def pending_approvals(user_id: int | None = None, market=None,
                      db_path: str | None = None) -> dict:
    """⚙️ **Top 3 승인 대기 목록** — 그 계좌의 아직 결정하지 않은 후보."""
    scope = account_scope(market)
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    account_id = paper_store.account_id_for(uid, scope, db_path)
    items = paper_store.list_pending_approvals(account_id, db_path)
    return {"ok": True, "user_id": uid, "account_id": account_id, "market": scope,
            "label": account_label(scope), "items": items, "count": len(items),
            "as_of": paper_store._now()}


def _approval_target(approval_id, user_id: int | None, market=None,
                     db_path: str | None = None) -> tuple[dict, int, str]:
    """승인 항목·그 유저의 계좌 id·시장 — 남의 계좌 승인은 건드리지 않는다."""
    item = paper_store.get_pending_approval(approval_id, db_path)
    if not item:
        raise OrderError("approval_not_found", "그 승인 항목을 찾지 못했어요. 목록을 새로고침해 주세요.",
                         404)
    scope = account_scope(market or item.get("market"))
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    account_id = paper_store.account_id_for(uid, scope, db_path)
    if int(item.get("account_id")) != int(account_id) or \
            str(item.get("market") or "") != scope:
        raise OrderError("approval_not_found", "그 승인 항목을 찾지 못했어요.", 404)
    return item, account_id, scope


def approve_pending(approval_id, user_id: int | None = None, market=None,
                    db_path: str | None = None, price_fn=None,
                    fx_fn=None) -> dict:
    """✅ **승인 체결** — 승인을 누른 **지금의 현재가**로 모의 체결하고 대기 목록에서 닫는다.

    매수는 추천된 금액(현금·비중 한도 안에서), 매도는 추천된 비율만큼 지금 보유량 기준으로
    체결한다. 이미 결정된 항목은 다시 체결하지 않는다(`approval_not_pending`).
    """
    item, account_id, scope = _approval_target(approval_id, user_id, market, db_path)
    if item.get("status") != "pending":
        raise OrderError("approval_not_pending", "이미 처리된 항목이에요. 목록을 새로고침해 주세요.", 409)
    symbol = item["ticker"]
    side = item["side"]
    currency = item.get("currency") or ("KRW" if scope == "KR" else "USD")
    try:
        prices, sources = (price_fn or default_prices)([symbol])
    except Exception as exc:
        logger.warning("승인 체결 시세 실패(%s): %s: %s", symbol, type(exc).__name__, str(exc)[:160])
        prices, sources = {}, {}
    price = _num((prices or {}).get(symbol))
    if price is None or price <= 0:
        raise OrderError("price_unavailable",
                         f"{symbol} 현재가를 지금 조회할 수 없어 체결하지 않았어요. 잠시 뒤 다시 눌러 주세요.",
                         503, ticker=symbol)
    rate = 1.0
    if currency == "USD":
        try:
            rate = float(((fx_fn or get_usd_krw)() or {}).get("rate") or DEFAULT_USD_KRW)
        except Exception as exc:
            logger.warning("승인 체결 환율 실패: %s: %s", type(exc).__name__, str(exc)[:120])
            rate = DEFAULT_USD_KRW
        if rate <= 0:
            rate = DEFAULT_USD_KRW

    if not _RUN_LOCK.acquire(blocking=False):
        raise OrderError("run_in_progress", "지금 AI 매매가 실행 중이에요. 끝난 뒤 다시 눌러 주세요.", 409)
    try:
        run_id = "a" + uuid.uuid4().hex[:9]
        reason = f"[Top 3 승인] {item.get('reason') or ''}"[:300]
        if side == "BUY":
            account = paper_store.get_account(account_id, db_path)
            cash_now = float(account["cash_krw"])
            positions_now = paper_store.list_positions(db_path, account_id)
            total_now = cash_now + sum(float(row.get("cost_krw") or 0.0) for row in positions_now)
            amount = _num(item.get("amount_krw"))
            if amount is None or amount <= 0:
                amount = round(total_now * 0.1, 2)
            if len(positions_now) >= MAX_POSITIONS:
                paper_store.decide_pending_approval(approval_id, "skipped", account_id,
                                                    note=f"최대 보유 종목 수({MAX_POSITIONS}) 도달",
                                                    db_path=db_path)
                raise OrderError("max_positions",
                                 f"최대 보유 종목 수({MAX_POSITIONS})에 닿아 매수하지 않았어요.", 400)
            result = _execute_buy(symbol, market_of(symbol), item.get("name") or "", currency,
                                  price, min(amount, cash_now), rate, reason, run_id, "approval",
                                  db_path, account_id, total_value_krw=total_now,
                                  # 저점매수 후보를 승인으로 살아도 표식을 남겨야 +5% 빠른 익절 대상이 된다.
                                  dip_entry=(dip_entry.DIP_TAG in str(reason or "")))
            trade = result.trade
            if not trade:
                paper_store.decide_pending_approval(approval_id, "skipped", account_id,
                                                    note=_order_skip_reason(result, "매수"),
                                                    db_path=db_path)
                raise OrderError("order_rejected", _order_skip_reason(result, "매수"), 400)
        else:
            position = paper_store.get_position(symbol, db_path, account_id)
            if not position:
                paper_store.decide_pending_approval(approval_id, "skipped", account_id,
                                                    note="보유하지 않은 종목", db_path=db_path)
                raise OrderError("no_position",
                                 f"{symbol}을(를) 보유하고 있지 않아 매도하지 못했어요.", 409)
            fraction = _num(item.get("fraction"))
            fraction = 1.0 if fraction is None else max(0.05, min(1.0, fraction))
            result = _execute_sell(position, price, rate, fraction, reason, run_id, "approval",
                                   db_path, account_id)
            trade = result.trade
            if not trade:
                paper_store.decide_pending_approval(approval_id, "skipped", account_id,
                                                    note=_order_skip_reason(result, "매도"),
                                                    db_path=db_path)
                raise OrderError("order_rejected", _order_skip_reason(result, "매도"), 400)
        updated = paper_store.decide_pending_approval(
            approval_id, "approved", account_id, trade_id=trade.get("id"), price=price,
            note=f"현재가 {price:g}로 체결", db_path=db_path)
    finally:
        invalidate_status_cache(db_path)
        _RUN_LOCK.release()

    # 오늘 추천 체크리스트에도 승인 체결을 반영한다(있으면).
    try:
        paper_store.mark_recommendation(
            side, symbol, paper_store.kst_today_str(), account_id, status="done", checked=True,
            actual_price=price, trade_id=(trade or {}).get("id"),
            note="Top 3 승인으로 체결", db_path=db_path)
    except Exception as exc:  # 체크리스트 표시 실패는 체결을 되돌리지 않는다
        logger.warning("승인 체결의 체크리스트 반영 실패: %s: %s", type(exc).__name__, str(exc)[:120])
    name = item.get("name") or symbol
    return {"ok": True, "market": scope, "approval": updated, "trade": trade,
            "price": round(float(price), 4), "price_source": str((sources or {}).get(symbol) or "unknown"),
            "message": (f"{name} {_shares_text((trade or {}).get('shares'), currency)}를 "
                        f"현재가로 승인 체결했어요."),
            "checklist": checklist(user_id, scope, None, db_path),
            "approvals": pending_approvals(user_id, scope, db_path)}


def skip_pending(approval_id, user_id: int | None = None, market=None, note=None,
                 db_path: str | None = None) -> dict:
    """⏭️ **건너뛰기** — 그 후보를 체결하지 않고 닫는다(오늘 추천 체크리스트에도 표시)."""
    item, account_id, scope = _approval_target(approval_id, user_id, market, db_path)
    if item.get("status") != "pending":
        raise OrderError("approval_not_pending", "이미 처리된 항목이에요. 목록을 새로고침해 주세요.", 409)
    updated = paper_store.decide_pending_approval(
        approval_id, "skipped", account_id, note=note or "사용자가 건너뛰기", db_path=db_path)
    try:
        paper_store.mark_recommendation(
            item["side"], item["ticker"], paper_store.kst_today_str(), account_id,
            status="skipped", note="Top 3 승인 건너뛰기", db_path=db_path)
    except Exception as exc:
        logger.warning("건너뛰기의 체크리스트 반영 실패: %s: %s", type(exc).__name__, str(exc)[:120])
    invalidate_status_cache(db_path)
    return {"ok": True, "market": scope, "approval": updated,
            "message": f"{item.get('name') or item['ticker']} 건너뛰었어요.",
            "approvals": pending_approvals(user_id, scope, db_path)}


def position_detail(user_id: int | None = None, market=None, ticker=None,
                    db_path: str | None = None, price_fn=None, fx_fn=None,
                    history_fn=None, points: int = 60) -> dict:
    """📈 보유 종목 상세 — 그 포지션의 평가 행과 최근 종가 시계열(그래프)을 함께 준다.

    보유 종목 카드를 누르면 이 값을 쓴다. 시세를 못 받아도 저장된 평단가로 평가한 행을
    돌려주고(그래프만 빔), 보유하지 않은 종목은 404(`no_position`)로 알린다.
    """
    scope = account_scope(market)
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    account_id = paper_store.account_id_for(uid, scope, db_path)
    symbol = _clean_symbol(ticker)
    if not symbol:
        raise OrderError("symbol_invalid", "종목 티커를 확인해 주세요.")
    if market_of(symbol) != scope:
        other = "한국" if market_of(symbol) == "KR" else "미국"
        raise OrderError("market_mismatch",
                         f"{symbol}은(는) {other} 종목이라 {account_label(scope)} 계좌에서 볼 수 없어요.",
                         400, ticker=symbol, market=market_of(symbol))
    position = paper_store.get_position(symbol, db_path, account_id)
    if not position:
        raise OrderError("no_position", f"{symbol}은(는) 이 계좌에 보유하고 있지 않아요.", 404,
                         ticker=symbol)
    currency = position.get("currency") or ("KRW" if scope == "KR" else "USD")
    try:
        prices, sources = (price_fn or default_prices)([symbol])
    except Exception as exc:   # 상세 창이 시세 계층 장애로 열리지 않으면 안 된다
        logger.warning("%s: 보유 상세 시세 실패 → %s: %s", symbol, type(exc).__name__, str(exc)[:160])
        prices, sources = {}, {}
    rate = 1.0
    if currency != "KRW":
        try:
            rate = float(((fx_fn or get_usd_krw)() or {}).get("rate") or DEFAULT_USD_KRW)
        except Exception as exc:
            logger.warning("보유 상세 환율 실패 → %s: %s", type(exc).__name__, str(exc)[:120])
            rate = DEFAULT_USD_KRW
        if rate <= 0:
            rate = DEFAULT_USD_KRW
    row = (_valuation([position], prices or {}, sources or {}, rate).get("positions") or [{}])[0]
    # v2.33 — 상세 창에도 지금 적용 중인 동적 손절선을 보여 준다. 여기서도 캐시된 값만 쓰고
    # (창이 열리는데 yfinance를 기다리지 않게), 비어 있으면 백그라운드에서 채운다.
    _attach_atr({"positions": [row]},
                _atr_map_for_status([symbol], {symbol: row.get("current_price")},
                                    injected=price_fn is not None))
    history = candle_series(symbol, points=points, history_fn=history_fn)
    return {
        "ticker": symbol,
        "name": row.get("name") or symbol,
        "market": scope,
        "currency": row.get("currency") or currency,
        "price": row.get("current_price"),
        "price_source": row.get("price_source"),
        "fx_rate": round(float(rate), 2) if currency != "KRW" else 1.0,
        "position": row,
        "history": history,
        "history_points": len(history),
    }


def edit_buy_trade_price(trade_id=None, new_price=None, account_id=None,
                         allow_edit: bool = False, db_path: str | None = None) -> dict:
    """✏️ 실제 체결가(매수가) 수정 — 관리자가 연 계정(`allow_trade_edit`)만.

    AI가 기록한 가격과 실제로 체결된 가격이 다를 때, 그 매수 체결 한 건의 단가를 바로잡는다.
    수수료·지출(`amount_krw`·`fee_krw`·`settle_krw`)·계좌 현금·그 종목의 포지션 원가·평단을
    새 단가 기준으로 함께 맞추는 계산은 `paper_store.edit_buy_price`가 한 트랜잭션으로 한다.

    `allow_edit`는 관리자 여부다 — 계좌의 `allow_trade_edit`가 켜져 있으면 일반 유저도 자기
    계좌에서 고칠 수 있다. 둘 다 아니면 `trade_edit_forbidden`(403)이다.
    """
    aid = paper_store.normalize_account_id(account_id)
    account = paper_store.get_account(aid, db_path)
    if not (allow_edit or account.get("allow_trade_edit")):
        raise OrderError("trade_edit_forbidden",
                         "이 계좌는 실제 체결가 수정이 열려 있지 않아요. 관리자가 계좌 설정에서 켜야 합니다.",
                         403)
    scope = account.get("market_scope") or paper_store.account_market(aid)
    buy_fee_rate, _ = fee_rates(scope)
    try:
        result = paper_store.edit_buy_price(trade_id, new_price, buy_fee_rate, db_path, aid)
    except ValueError as exc:
        code = str(exc)
        if code == "trade_not_found":
            raise OrderError(code, "그 체결을 찾지 못했어요. 목록을 새로고침해 주세요.", 404) from exc
        if code == "trade_not_buy":
            raise OrderError(code, "매도·배당 체결은 체결가를 고칠 수 없어요. 매수 체결만 고칩니다.",
                             400) from exc
        if code == "price_invalid":
            raise OrderError(code, "새 체결가는 0보다 큰 숫자로 입력해 주세요.", 400) from exc
        if code == "cash_below_zero":
            raise OrderError(code, "단가를 올리면 계좌 현금이 모자랍니다. 더 낮은 단가로 다시 시도해 주세요.",
                             400) from exc
        raise
    invalidate_status_cache(db_path)
    logger.info("모의투자 체결가 수정(계좌 #%s · 체결 #%s): ₩%.2f 차액",
                aid, result.get("trade", {}).get("id"), float(result.get("delta_krw") or 0.0))
    return {
        **result,
        "account": paper_store.get_account(aid, db_path),
        "settings": {"allow_trade_edit": bool(account.get("allow_trade_edit"))},
    }


def _shares_text(shares, currency: str) -> str:
    value = _num(shares) or 0.0
    if currency == "KRW":
        return f"{int(value):,}주"
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return f"{text}주"


def _manual_buy(symbol: str, scope: str, name: str, currency: str, price: float, rate: float,
                shares, amount, reason: str, run_id: str, db_path: str | None,
                account_id: int) -> tuple[dict, str]:
    """수량(또는 금액)으로 매수 — 현금·최소 주문을 먼저 확인하고 자동 매매와 같은 회계로 체결한다.

    `amount`는 **계좌 통화 금액**(한국 원·미국 달러, 수수료 포함)이다. 내부 회계는 원화이므로
    미국 계좌는 `rate`로 환산한 원화 예산을 현금·최소 주문 기준으로 본다.
    """
    account = paper_store.get_account(account_id, db_path)
    cash = float(account["cash_krw"])
    buy_fee_rate, _ = fee_rates(scope)
    note = ""
    requested_shares = None
    if shares is not None and str(shares).strip() != "":
        requested_shares, rounded_down = _manual_shares(shares, currency)
        if rounded_down:
            note = _rounding_note(currency)
    budget_value = _num(amount)
    budget_native = None
    if requested_shares is None:
        if budget_value is None or budget_value <= 0:
            raise OrderError("shares_required", "매수할 수량(또는 금액)을 입력해 주세요.")
        # 금액은 계좌 통화 그대로 받아 원화 예산으로 환산한다(한국은 그대로, 미국은 환율 적용).
        budget_native = round(float(budget_value), 2)
        budget = round(budget_native * rate, 2)
        needed = round(budget / (1.0 + buy_fee_rate), 2)
    else:
        # 수량을 골랐으면 그 주수의 원금 + 매수 수수료를 **정확히** 예산으로 넣는다(수수료 반영).
        principal = round(requested_shares * float(price) * rate, 2)
        fee = round(principal * buy_fee_rate, 2)
        needed = round(principal + fee, 2)
        budget = needed
    native_total = round(budget / rate, 2) if currency != "KRW" else budget
    if needed < MIN_ORDER_KRW:
        raise OrderError("amount_too_small",
                         f"최소 주문 금액은 {_order_won(MIN_ORDER_KRW)}이에요. "
                         f"지금 주문은 약 {_order_money(native_total, currency)}"
                         f"(수수료 포함 {_order_won(budget)})이라 주문할 수 없어요.")
    if needed > cash + 0.5:
        raise OrderError(
            "insufficient_cash",
            f"현금이 부족해요. 이 주문에 약 {_order_won(budget)}(수수료 포함 · "
            f"{_order_money(native_total, currency)})이 필요하고 "
            f"보유 현금은 {_order_money(cash / rate, currency)}이에요. "
            f"수량을 줄이거나 금액을 낮춰 주세요.",
            400, cash_krw=round(cash, 2), required_krw=round(needed, 2), budget_krw=round(budget, 2),
            required_native=native_total, cash_native=round(cash / rate, 2), currency=currency)
    result = _execute_buy(symbol, scope, name, currency, float(price), budget, float(rate),
                          reason, run_id, "manual", db_path, account_id)
    if not result.ok or not result.trade:
        raise OrderError("order_rejected",
                         f"매수 주문이 체결되지 않았어요. {result.reason or ''}".strip(), 400)
    return result.trade, note


def _manual_sell(symbol: str, scope: str, name: str, currency: str, price: float, rate: float,
                 shares, amount, ratio, reason: str, run_id: str, db_path: str | None,
                 account_id: int) -> tuple[dict, str]:
    """수량·금액·비율로 매도 — 보유 수량을 넘지 않게 자르고 자동 매매와 같은 회계로 체결한다.

    - `shares`: 그 수량(비우면 전량)
    - `amount`: 계좌 통화 금액(한국 원·미국 달러) → 현재가로 나눈 수량을 **내림**(매도 비용은 그 위에 붙는다)
    - `ratio`: 보유 비율(0~1, 1이면 보유 전량)
    """
    position = paper_store.get_position(symbol, db_path, account_id)
    if not position:
        raise OrderError("no_position", f"{symbol}은(는) 이 계좌에 보유하고 있지 않아요.", 400,
                         ticker=symbol)
    held = float(position["shares"])
    note = ""
    amount_value = _num(amount)
    ratio_value = _num(ratio)
    if shares is not None and str(shares).strip() != "":
        sell_shares, rounded_down = _manual_shares(shares, currency)
        if rounded_down:
            note = _rounding_note(currency)
        if sell_shares > held + 1e-9:
            raise OrderError(
                "insufficient_shares",
                f"보유 수량보다 많이 팔 수 없어요. {symbol} 보유 {_shares_text(held, currency)}",
                400, ticker=symbol, held_shares=held)
    elif amount_value is not None and amount_value > 0:
        # 금액 기준 매도 — 그 금액에 해당하는 수량을 현재가로 내림해 판다(비용은 매도대금에서 뺀다).
        sell_shares = _round_shares(amount_value / float(price), currency)
        if sell_shares <= 0:
            raise OrderError(
                "amount_too_small",
                f"금액이 현재가({_order_money(price, currency)})보다 작아 1주도 팔 수 없어요. "
                "금액을 조금 늘리거나 수량·비율로 주문해 주세요.", 400, ticker=symbol)
        if sell_shares > held:
            note = "보유 전량"
    elif ratio_value is not None:
        if not 0 < ratio_value <= 1:
            raise OrderError("ratio_invalid", "매도 비율은 0보다 크고 100% 이하여야 해요.", 400,
                             ticker=symbol)
        if ratio_value >= 1:
            sell_shares = held
        else:
            sell_shares = _round_shares(held * ratio_value, currency)
            if sell_shares <= 0:   # 반올림으로 0주가 되면 최소 단위만큼(보유 이하로) 올린다
                sell_shares = min(held, 1.0 if currency == "KRW" else 0.0001)
            note = f"보유의 {ratio_value * 100:.0f}%"
    else:
        sell_shares = held
    sell_shares = min(sell_shares, held)
    if sell_shares <= 0:
        raise OrderError("shares_invalid", "매도할 수량이 0이에요. 수량을 확인해 주세요.")
    result = _execute_sell(position, float(price), float(rate), sell_shares / held, reason, run_id,
                           "manual", db_path, account_id)
    if not result.ok or not result.trade:
        raise OrderError("order_rejected",
                         f"매도 주문이 체결되지 않았어요. {result.reason or ''}".strip(), 400)
    return result.trade, note


def _valuation(positions: list[dict], prices: dict, sources: dict, fx_rate: float) -> dict:
    """포지션 평가 — 원화 평가액·손익·수익률. 현재가를 못 받으면 원가로 평가한다."""
    rows = []
    stock_value = 0.0
    for position in positions:
        symbol = position["ticker"]
        currency = position.get("currency") or ("KRW" if market_of(symbol) == "KR" else "USD")
        market = position.get("market") or market_of(symbol)
        _, sell_fee_rate = fee_rates(market)
        rate = 1.0 if currency == "KRW" else fx_rate
        price = _num(prices.get(symbol))
        price_source = sources.get(symbol) or ("stored_cost" if price is None else "daily_close")
        if price is None or price <= 0:
            price = _num(position.get("avg_price")) or 0.0
            price_source = "avg_price_fallback"
        cost_krw = round(position["cost_krw"], 2)
        market_value = round(position["shares"] * price * rate, 2)
        # 지금 전량 팔면: 매도 수수료·세금을 뺀 순수취액, 그 원가 대비 순손익.
        sell_fee = round(market_value * sell_fee_rate, 2)
        net_proceeds = round(market_value - sell_fee, 2)
        net_pnl = round(net_proceeds - cost_krw, 2)
        pnl_krw = round(market_value - cost_krw, 2)
        pnl_pct = round(pnl_krw / cost_krw * 100, 2) if cost_krw > 0 else None
        net_pnl_pct = round(net_pnl / cost_krw * 100, 2) if cost_krw > 0 else None
        buy_fx = _num(position.get("fx_rate")) or 1.0
        fx_change_pct = (round((rate / buy_fx - 1.0) * 100, 2)
                         if currency == "USD" and buy_fx > 0 else None)
        stock_value += market_value
        rows.append({
            "ticker": symbol,
            "name": position.get("name") or naver_finance.static_display_name(symbol) or symbol,
            "market": market,
            "currency": currency,
            "shares": round(position["shares"], 4) if currency != "KRW" else int(position["shares"]),
            "avg_price": round(position["avg_price"], 4),
            "current_price": round(price, 4),
            "price_source": price_source,
            "fx_rate": round(rate, 2),
            "buy_fx_rate": round(buy_fx, 2),
            "fx_change_pct": fx_change_pct,
            "avg_price_krw": round(position["avg_price"] * (1.0 if currency == "KRW"
                                                            else position["fx_rate"]), 2),
            "market_value_krw": market_value,
            "cost_krw": cost_krw,
            "pnl_krw": pnl_krw,
            "pnl_pct": pnl_pct,
            "sell_fee_pct": round(sell_fee_rate * 100, 4),
            "sell_fee_krw": sell_fee,
            "net_proceeds_krw": net_proceeds,
            "net_pnl_krw": net_pnl,
            "net_pnl_pct": net_pnl_pct,
            "dip_entry": bool(position.get("dip_entry")),
            "peak_pnl_pct": position.get("peak_pnl_pct"),
            "reason": position.get("reason") or "",
            "opened_at": position.get("opened_at"),
        })
    return {"positions": rows, "stock_value_krw": round(stock_value, 2)}


def _summary(account: dict, cash_krw: float, stock_value_krw: float) -> dict:
    initial = float(account["initial_cash_krw"]) or 0.0
    total = cash_krw + stock_value_krw
    pnl = total - initial
    return {
        "initial_cash_krw": round(initial, 2),
        "cash_krw": round(cash_krw, 2),
        "stock_value_krw": round(stock_value_krw, 2),
        "total_value_krw": round(total, 2),
        "total_pnl_krw": round(pnl, 2),
        "total_return_pct": (round(pnl / initial * 100, 2) if initial > 0 else None),
    }


def _atr_values(tickers, atr_fn=None, history_fn=None, closes: dict | None = None,
                lookup: bool = True, budget_sec: float | None = 2.5) -> dict[str, float]:
    """종목별 14일 `atr_pct` — `{티커: 3.1}` (구할 수 없는 종목은 아예 뺀다).

    v2.33 동적 손절선·변동성 비중의 재료다. `atr.pct_map`은 일봉 캐시(30분)를 쓰므로 보통은
    네트워크 호출이 없고, 실패·일봉 부족 종목은 빠져서 호출부가 고정 손절선(-5%)으로 폴백한다.
    `atr_fn`은 테스트 주입점(티커 → atr_pct), `lookup=False`면 외부 조회를 전혀 하지 않는다
    (시세·후보를 주입한 테스트 경로에서 yfinance를 부르지 않게).
    """
    if not ATR_STOP_LOSS_ENABLED or not lookup:
        return {}
    unique = [str(t or "").strip().upper() for t in (tickers or [])]
    unique = [symbol for symbol in dict.fromkeys(unique) if symbol]
    if not unique:
        return {}
    try:
        if atr_fn is not None:
            out: dict[str, float] = {}
            for symbol in unique:
                value = _num(atr_fn(symbol))
                if value is not None and value > 0:
                    out[symbol] = round(value, 2)
            return out
        return atr.pct_map(unique, history_fn=history_fn, closes=closes, budget_sec=budget_sec)
    except Exception as exc:  # ATR 계산 실패 — 매매·화면은 고정 손절선으로 계속
        logger.warning("ATR 계산 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        return {}


def _attach_atr(views: dict, atr_map: dict | None) -> dict:
    """평가 행에 `atr_pct`·`stop_loss_pct`(적용 손절선)를 붙인다 — 화면·프롬프트 공용.

    ATR을 모르는 종목은 `atr_pct: None` + 고정 -5%가 들어간다(규칙이 그대로 적용되는 값).
    """
    values = atr_map or {}
    for row in views.get("positions") or []:
        value = _num(values.get(str(row.get("ticker") or "").upper()))
        row["atr_pct"] = round(value, 2) if value is not None else None
        row["stop_loss_pct"] = atr.stop_loss_pct(value, fallback=STOP_LOSS_PCT)
    return views


_ATR_WARM_LOCK = threading.Lock()


def _atr_map_for_status(tickers, prices: dict | None = None, injected: bool = False) -> dict[str, float]:
    """상태·상세 응답용 `{티커: atr_pct}` — **캐시된 값만** 쓰고, 빈 종목은 백그라운드로 채운다.

    시세를 주입한 테스트 경로(`injected`)에서는 아무것도 하지 않는다(외부 조회 금지).
    """
    symbols = [str(t or "").strip().upper() for t in (tickers or [])]
    symbols = [symbol for symbol in dict.fromkeys(symbols) if symbol]
    if injected or not ATR_STOP_LOSS_ENABLED or not symbols:
        return {}
    values = atr.cached_map(symbols, closes=prices or {})
    _warm_atr_async([symbol for symbol in symbols if symbol not in values], closes=prices)
    return values


def _warm_atr_async(tickers, closes: dict | None = None) -> None:
    """모자란 ATR을 **백그라운드에서 하나씩** 채운다 — 응답을 기다리게 하지 않는다.

    상태 화면은 캐시된 ATR만 쓰고(`atr.cached_map`), 비어 있는 종목은 이 스레드가 채운다.
    이미 돌고 있으면 새 스레드를 만들지 않는다(동시 다발 yfinance 호출 방지).
    """
    missing = [str(t or "").strip().upper() for t in (tickers or [])]
    missing = [symbol for symbol in dict.fromkeys(missing) if symbol]
    if not missing or not ATR_STOP_LOSS_ENABLED:
        return
    if not _ATR_WARM_LOCK.acquire(blocking=False):
        return

    def _work() -> None:
        try:
            atr.warm(missing, closes=closes)
        except Exception as exc:  # 예열 실패는 다음 주기에 다시
            logger.warning("ATR 예열 생략: %s: %s", type(exc).__name__, str(exc)[:160])
        finally:
            _ATR_WARM_LOCK.release()

    threading.Thread(target=_work, name="paper-atr-warm", daemon=True).start()


def _position_views(positions: list[dict], price_fn, fx_rate: float) -> dict:
    symbols = [position["ticker"] for position in positions]
    prices, sources = ({}, {})
    if symbols:
        try:
            prices, sources = price_fn(symbols)
        except Exception as exc:  # 시세 장애 → 원가 평가로 계속
            logger.warning("모의투자 평가 시세 실패: %s: %s", type(exc).__name__, str(exc)[:160])
    return _valuation(positions, prices or {}, sources or {}, fx_rate)


# --- 실행 -------------------------------------------------------------------


def run(market=None, force: bool = False, trigger: str = "manual", db_path: str | None = None,
        ai_call=None, price_fn=None, candidate_fn=None, fx_fn=None,
        now: datetime | None = None, push_fn=None, user_id: int | None = None,
        history_fn=None, regime_fn=None, atr_fn=None, dip_fn=None) -> dict:
    """지정한 시장 계좌에서 AI 모의투자 1회 실행(매도 → 매수 → 스냅샷). 동시에 두 번 돌지 않는다.

    `market`: "US"(미국 계좌) 또는 "KR"(한국 계좌). 비우면 미국 계좌.
    `user_id`: 어느 닉네임 유저의 계좌인지(기본 관리자 1).
    이미 다른 실행이 돌고 있으면 기다리지 않고 `skipped: "already_running"`을 돌려준다 —
    두 실행이 같은 현금을 보고 각자 매수하면 시드머니를 넘겨 살 수 있기 때문이다.
    """
    scope = account_scope(market)
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    if not _RUN_LOCK.acquire(blocking=False):
        return {
            "ok": True, "skipped": "already_running", "market": scope, "markets": [scope],
            "user_id": uid,
            "message": f"{account_label(scope)} 계좌의 AI 매매가 실행 중입니다. 끝나면 결과가 계좌에 반영됩니다.",
            "ran_at": paper_store._now(),
        }
    try:
        return _run_locked(market=scope, force=force, trigger=trigger, db_path=db_path,
                           ai_call=ai_call, price_fn=price_fn, candidate_fn=candidate_fn,
                           fx_fn=fx_fn, now=now, push_fn=push_fn, user_id=uid,
                           history_fn=history_fn, regime_fn=regime_fn, atr_fn=atr_fn,
                           dip_fn=dip_fn)
    finally:
        # 매매가 끝나면 상태 스냅샷은 반드시 새로 만든다(체결 직후 탭은 최신 값이어야 한다).
        invalidate_status_cache(db_path)
        _RUN_LOCK.release()


def _run_locked(market=None, force: bool = False, trigger: str = "manual",
                db_path: str | None = None, ai_call=None, price_fn=None, candidate_fn=None,
                fx_fn=None, now: datetime | None = None, push_fn=None,
                user_id: int | None = None, history_fn=None, regime_fn=None,
                atr_fn=None, dip_fn=None) -> dict:
    """실제 실행 본체(`run`이 락을 잡고 부른다) — 한 시장 계좌만 건드린다.

    `market`: "US"/"KR". 그 계좌의 현금·보유·설정만 보고, 그 계좌에만 기록한다.
    `force`: False면 오늘 이미 돈 계좌는 건너뛴다(자동 실행 중복 방지).
    `ai_call(prompt) -> str|dict|None`, `price_fn(tickers) -> (prices, sources)`,
    `candidate_fn(market, criteria) -> list[dict]`, `fx_fn() -> {"rate","source"}`,
    `push_fn(sells, buys, db_path) -> dict`는 테스트·대체 경로용 주입점이다.
    `regime_fn(market) -> dict`는 지수 추세 조회 주입점 — 없으면 `market_regime.detect`.
    `dip_fn(market, criteria) -> list[dict]`는 하락장 저점매수 후보 주입점 — 없으면
    `dip_candidates`.
    시세·후보 함수를 주입한 테스트 경로에서는 지수·섹터 외부 조회를 하지 않는다.
    """
    injected = price_fn is not None or candidate_fn is not None
    price_fn = price_fn or default_prices
    candidate_fn = candidate_fn or default_candidates
    dip_fn = dip_fn or dip_candidates
    fx_fn = fx_fn or get_usd_krw

    scope = account_scope(market)
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    account_id = paper_store.account_id_for(uid, scope, db_path)
    # 실계좌 모드에서는 이 실행기가 모의투자 원장을 보고 주문 금액을 정하면 안 된다
    # (가짜 잔고로 실주문을 내는 사고). 실계좌 주문 경로는 어댑터를 붙일 때 따로 연결한다
    # — docs/BROKER_INTEGRATION.md '4. 새 증권사 붙이기 → 3) 실행기 연결'.
    adapter = broker.get_adapter(market=scope, db_path=db_path, account_id=account_id)
    if adapter.is_live:
        return {
            "ok": True, "skipped": "live_broker_not_wired", "market": scope, "markets": [scope],
            "user_id": uid,
            "broker": {"mode": adapter.name, "live": True,
                       "status": "not_configured" if not adapter.configured else "wired_pending"},
            "message": (f"{account_label(scope)} 계좌는 실계좌 모드(BROKER_MODE={adapter.name})입니다. "
                        "모의투자 실행기로는 실주문을 내지 않습니다 — 모의투자는 BROKER_MODE=paper입니다."),
            "ran_at": paper_store._now(),
        }
    account = paper_store.init_store(db_path, account_id, user_id=uid)
    targets = [scope]
    # AI 매수/매도 모드 4분할(v2.18) — off면 아예 돌지 않고, buy_only/sell_only는 한 방향만 한다.
    mode = paper_store.normalize_auto_mode(account.get("auto_mode"), account.get("auto_enabled"))
    allow_buys = mode in ("both", "buy_only")
    allow_sells = mode in ("both", "sell_only")

    today = paper_store.kst_today_str()
    if mode == "off":
        return {
            "ok": True, "skipped": "ai_off", "market": scope, "markets": targets,
            "user_id": uid, "auto_mode": mode,
            "message": (f"{account_label(scope)} 계좌의 AI 자동매매가 꺼져 있어(모드: 끄기) "
                        "이번 실행을 건너뛰었습니다. 전략 설정에서 AI 모드를 바꿀 수 있습니다."),
            "ran_at": paper_store._now(),
        }
    if not force and (account.get(f"last_run_{scope.lower()}_date") or "") == today:
        return {
            "ok": True, "skipped": "already_ran_today", "market": scope, "markets": targets,
            "message": f"오늘은 {account_label(scope)} 계좌의 AI 매매가 이미 실행됐습니다(계좌별 하루 1회).",
            "ran_at": paper_store._now(),
        }

    run_id = uuid.uuid4().hex[:10]
    fx = fx_fn() or {"rate": DEFAULT_USD_KRW, "source": "fixed_fallback"}
    fx_rate = float(fx["rate"])
    strategy = account.get("strategy") or paper_store.DEFAULT_STRATEGY
    auto_strategy = strategy == "auto"

    positions = paper_store.list_positions(db_path, account_id)
    views = _position_views(positions, price_fn, fx_rate)
    view_by_ticker = {row["ticker"]: row for row in views["positions"]}
    cash = float(account["cash_krw"])
    total_value = cash + views["stock_value_krw"]

    sells: list[dict] = []
    buys: list[dict] = []
    skipped: list[dict] = []
    notes: list[str] = []

    # --- 0-1) 하루 최대 손실 한도(v2.30) — 오늘 시작 자산보다 한도 이상 떨어졌으면 신규 매수를 막는다. ---
    # 매도(손절·익절)는 막지 않는다: 손실을 줄이는 방향의 주문까지 막으면 안전장치가 아니라 함정이 된다.
    daily_loss = paper_store.daily_loss_state(account, total_value, today, db_path)
    if daily_loss.get("triggered") and allow_buys:
        allow_buys = False
        notes.append(
            f"🛡️ 하루 최대 손실 한도(-{daily_loss['limit_pct']:.1f}%) 발동 — 오늘 신규 매수를 중단합니다 "
            f"(오늘 시작 ₩{daily_loss['start_value_krw']:,.0f} → 지금 ₩{daily_loss['current_value_krw']:,.0f} "
            f"· {daily_loss['change_pct']:+.2f}%). 매도·손절은 그대로 할 수 있습니다.")

    # Top 3 승인 모드(v2.30) — 자동 시각에 바로 체결하지 않고 후보를 승인 대기로 남긴다.
    approval_mode = paper_store.normalize_execution_mode(account.get("execution_mode")) == "top3_approval"

    # 최근 매도 종목(매도 후 추격 매수 금지) — 판 종목은 직전 매도가 대비 충분히 내려오기 전에는 다시 안 산다.
    try:
        recent_sells = paper_store.recent_sells(REENTRY_COOLDOWN_DAYS, db_path, account_id)
    except Exception as exc:   # 이력 조회가 깨져도 매매 자체는 계속한다
        logger.warning("모의투자 최근 매도 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        recent_sells = {}

    # --- 0) 시장 상태(레짐) — 지수가 하락장이면 매수 금액·건수를 줄이고 현금 바닥을 만든다. ---
    # 지수를 못 받으면 `market_regime`이 중립으로 돌려주므로 매매는 멈추지 않는다.
    if regime_fn is not None:
        regime = regime_fn(scope)
    elif injected:
        regime = market_regime.neutral(scope, reason="injected_path")
    else:
        regime = market_regime.detect(scope)
    if not isinstance(regime, dict):
        regime = market_regime.neutral(scope, reason="invalid")
    buy_limit = market_regime.buy_limits(regime)
    bear_mode = market_regime.is_bear(regime)
    # 하락장에서 지켜야 할 최소 현금(원) — 이 선을 넘는 매수는 금액을 깎거나 건너뛴다.
    cash_floor = round(total_value * float(buy_limit["cash_floor_ratio"]), 2)
    if bear_mode:
        notes.append(
            f"🛡️ {regime.get('label') or '하락장'} — {regime.get('note') or ''}"
            f" (매수 최대 {buy_limit['max_buys']}종목 · 금액 {int(buy_limit['scale'] * 100)}% "
            f"· 현금 {int(float(buy_limit['cash_floor_ratio']) * 100)}% 유지)")

    # --- 0-0) 자동(장세 맞춤) 전략(v2.35) — 장세에 따라 그날의 동작을 고른다. ---
    # bull: momentum(추세 추종 매수), bear: dip_entry(과매도 저점매수),
    # neutral: 신규 매수 쉼(hold) — 보유 종목의 매도(손절·익절·트레일링) 판단만 정상 수행한다.
    auto_mode = auto_strategy_mode(regime) if auto_strategy else None
    auto_hold = bool(auto_strategy and auto_mode == "hold")
    if auto_hold:
        # 중립장 — 후보를 모으지도, 사지도 않는다. AI에는 보유의 매도 판단만 맡긴다(allow_buys=False).
        allow_buys = False
        notes.append(f"⚖️ 자동(장세 맞춤) — {AUTO_HOLD_REASON}"
                     "(신규 매수 쉼 · 기존 보유 매도 판단만 진행).")
    criteria = strategy_criteria(strategy, regime)

    # --- 0-1) 하락장 저점매수 모드(v2.34) — 추세 추종 후보 대신 과매도 눌림 후보만 본다. ---
    # 하락장에서 20일선 위로 올라선 종목을 기다리는 건 기회를 거의 다 놓치는 일이다. 대신 RSI가
    # 바닥권이고 20일선에서 충분히 밀린 종목으로 바꾸고(RSI 낮은 순), 그 포지션은 +5%에서 전량 익절한다.
    # 기존 하락장 안전장치(현금 35% 바닥·금액 50%·매수 1종목·5일 재진입 제한)는 그대로 적용된다.
    dip_mode = bool(bear_mode and allow_buys and dip_entry.enabled())
    if auto_strategy and auto_mode == "fallback":
        notes.append(
            "🤖 자동(장세 맞춤) — 지수 추세를 확인하지 못해 기존 규칙(모멘텀)대로 진행합니다.")
    elif auto_strategy and auto_mode == "momentum":
        notes.append(
            "🤖 자동(장세 맞춤) — 상승장이라 모멘텀(추세 추종)으로 동작합니다.")
    elif auto_strategy and auto_mode == "dip":
        if dip_mode:
            notes.append(
                "🤖 자동(장세 맞춤) — 하락장이라 과매도 저점매수로 동작합니다.")
        elif allow_buys:
            notes.append(
                "🤖 자동(장세 맞춤) — 하락장이지만 저점매수 스위치가 꺼져 기존 규칙으로 진행합니다.")
    if dip_mode:
        notes.append(
            f"🛡️ 하락장 저점매수 모드 — 추세 추종 매수 대신 과매도 눌림만 봅니다 "
            f"(RSI(14) {dip_entry.RSI_MAX:.0f} 이하 · 현재가가 20일선보다 "
            f"{dip_entry.BELOW_MA20_PCT:.0f}% 이상 아래 · RSI 낮은 순). "
            f"이렇게 산 포지션은 순수익률 +{dip_entry.TAKE_PROFIT_PCT:.1f}%에서 전량 익절합니다.")

    # --- 1) 후보 수집(그 계좌의 시장만) — 매도를 하지 않는 계좌(sell_only)는 후보가 필요 없다 ---
    candidates: dict[str, list[dict]] = {}
    candidate_source = dip_fn if dip_mode else candidate_fn
    for market in (targets if allow_buys else []):
        try:
            candidates[market] = candidate_source(market, criteria) or []
        except Exception as exc:
            logger.warning("모의투자 후보 수집 실패(%s): %s: %s", market, type(exc).__name__, str(exc)[:200])
            candidates[market] = []
            notes.append(f"{market} 후보 수집 실패 — 이번 실행에서는 매수 판단을 건너뜁니다.")
    # 하락장 저점매수인데 후보가 하나도 없다 → 매수 없이 현금 보유(관망)라고 분명하게 적어 둔다.
    dip_empty = bool(dip_mode and not any(candidates.get(market) for market in targets))
    if dip_empty:
        notes.append(
            "하락장 저점매수 — RSI·20일선 조건을 만족하는 과매도 종목이 없어 이번 실행은 "
            "매수 없이 현금을 보유합니다.")

    # --- 1-0) 최근 일봉 요약 — 친구의 차트 전략(5일선·거래량·갭·캔들)을 AI가 숫자로 보게 한다 ---
    # 이 요약은 참고 재료일 뿐이다: 실패하거나 일봉이 부족하면 그냥 빠지고 기존 전략대로 돈다.
    history_fn = history_fn or stock_tools.get_history
    candles: dict[str, dict] = {}
    # 후보 행이 이미 알고 있는 섹터는 기억해 둔다(보유 종목의 섹터 분산 판단이 네트워크를 다시
    # 부르지 않게 — v2.28).
    for market_rows in candidates.values():
        for row in market_rows or []:
            _remember_sector(row.get("ticker"), row.get("sector"))
    watch = [row.get("ticker") for market_rows in candidates.values() for row in market_rows]
    watch += [row.get("ticker") for row in views["positions"]]
    for ticker in dict.fromkeys(symbol for symbol in watch if symbol):
        summary = candle_summary(ticker, history_fn=history_fn)
        if summary:
            candles[ticker] = summary
    for market_rows in candidates.values():
        for row in market_rows:
            if row.get("ticker") in candles:
                row["candles"] = candles[row["ticker"]]

    # --- 1-0-1) 14일 ATR(v2.33) — 종목별 동적 손절선·매수 비중의 재료 ---
    # 일봉 요약(1-0)이 이미 받아 둔 프레임(30분 캐시)을 그대로 쓰므로 보통은 추가 네트워크가
    # 없다. 구하지 못한 종목은 여기서 빠지고, 그 종목의 손절선은 예전 고정값(-5%)으로 폴백한다.
    atr_map: dict[str, float] = {}
    for market_rows in candidates.values():
        for row in market_rows or []:
            value = _num(row.get("atr_pct"))
            if value is not None and value > 0 and row.get("ticker"):
                atr_map[str(row["ticker"]).strip().upper()] = round(value, 2)
    atr_map.update(_atr_values(
        [ticker for ticker in watch if ticker not in atr_map],
        atr_fn=atr_fn, history_fn=history_fn,
        closes={ticker: _num((view_by_ticker.get(ticker) or {}).get("current_price"))
                for ticker in watch},
        # 시세·후보를 주입한 테스트 경로에서는 yfinance를 부르지 않는다(주입된 atr_fn만 쓴다).
        lookup=(not injected) or atr_fn is not None,
        budget_sec=6.0))
    _attach_atr(views, atr_map)

    # --- 1-1) 매도 후 재진입 제한: 최근 판 종목 중 직전 매도가 대비 충분히 내려오지 않은 후보는 매수 제외 ---
    reentry_blocks: dict[str, str] = {}
    for market in targets:
        for row in candidates.get(market) or []:
            symbol = str(row.get("ticker") or "").strip().upper()
            why = _reentry_reason(symbol, row.get("price"), recent_sells)
            if symbol and why:
                reentry_blocks[symbol] = why

    # --- 2) 매도 판단: 규칙(손절·트레일링 스탑·분할 익절) 먼저 — 수수료·세금·환차를 반영한 순손익으로 본다 ---
    rule_sells: list[dict] = []
    ai_sells: list[dict] = []
    for position in (positions if allow_sells else []):
        view = view_by_ticker.get(position["ticker"])
        if not view or view["current_price"] <= 0:
            continue
        pnl_pct = view.get("net_pnl_pct")      # 수수료·세금·환차 반영 순수익률
        if pnl_pct is None:
            continue
        symbol = position["ticker"]
        gross_pct = view.get("pnl_pct")
        gross_note = f", 주가 {gross_pct:+.1f}%" if gross_pct is not None else ""
        # 동적 손절선(v2.33) — 14일 ATR로 종목마다 다르다. ATR이 없으면 고정 폴백값.
        atr_pct = _num(view.get("atr_pct"))
        stop_pct = atr.stop_loss_pct(atr_pct, fallback=STOP_LOSS_PCT)
        # 하락장 저점매수 포지션은 되돌림이 짧으므로 +5%에서 전량 익절한다(v2.34).
        dip_position = bool(position.get("dip_entry"))

        # 트레일링 스탑 — 1차 분할 기준(+7%)에 닿았거나 1차 반익절을 마친 포지션부터 고점을 기록한다.
        # (고점은 낮아지지 않게 `update_peak_pnl`이 큰 값만 남긴다.)
        stored_peak = _num(position.get("peak_pnl_pct"))
        armed = (stored_peak is not None or pnl_pct >= TRAILING_START_PCT
                 or bool(position.get("partial_tp_at")))
        peak = -math.inf
        if armed:
            peak = pnl_pct if stored_peak is None else max(stored_peak, pnl_pct)
            if stored_peak is None or peak > stored_peak:
                paper_store.update_peak_pnl(symbol, peak, db_path, account_id)
                position["peak_pnl_pct"] = peak

        if pnl_pct <= stop_pct:
            # v2.33 — 손절선은 그 종목의 14일 변동성(ATR%)에 맞춘 동적 값이다. ATR을 못 구한
            # 종목만 예전 고정값(-5%)이 그대로 쓰이고, 사유 문구로 어느 쪽인지 구분된다.
            if atr_pct is not None:
                reason = (f"변동성 손절({stop_pct:.1f}%, ATR {atr_pct:.1f}%) 도달 — "
                          f"수수료·세금 반영 순손익 {pnl_pct:.1f}%{gross_note}")
            else:
                reason = (f"손절 기준({stop_pct:.0f}%) 도달 — 수수료·세금 반영 "
                          f"순손익 {pnl_pct:.1f}%{gross_note}")
            rule_sells.append({"ticker": symbol, "fraction": 1.0, "reason": reason})
        elif dip_position and pnl_pct >= dip_entry.TAKE_PROFIT_PCT:
            # 저점매수 포지션의 빠른 익절 — 하락장 되돌림은 오래가지 않는다. 절반만 챙기지 않고
            # 순수익률 +5%에서 전량 정리한다(주가 등락이 아니라 수수료·세금을 빼는 순수익률 기준).
            rule_sells.append({"ticker": symbol, "fraction": 1.0, "dip_tp": True,
                               "reason": dip_entry.take_profit_reason(pnl_pct, gross_pct)})
        elif armed and peak >= TRAILING_START_PCT and pnl_pct <= peak - TRAILING_STOP_PCT:
            # 고점에서 -4%p 내려왔다 — 이익을 지키며 남은 물량을 전량 정리한다.
            rule_sells.append({"ticker": symbol, "fraction": 1.0, "trailing_stop": True,
                               "reason": (f"트레일링 스탑 — 고점 {peak:.1f}%에서 "
                                          f"-{TRAILING_STOP_PCT:.0f}%p 내려온 {pnl_pct:.1f}%"
                                          f"{gross_note}, 남은 물량 전량 매도")})
        elif pnl_pct >= PARTIAL_TAKE_PROFIT_PCT and not position.get("partial_tp_at"):
            # 1차 분할 익절: 이익이 났을 때 절반을 먼저 챙긴다(포지션당 1회). 남은 물량은 트레일링 스탑·손절·AI 판단으로.
            fraction = _partial_tp_fraction(position)
            if fraction:
                rule_sells.append({"ticker": symbol, "fraction": fraction,
                                   "partial_tp": True,
                                   "reason": (f"1차 분할 익절 기준(+{PARTIAL_TAKE_PROFIT_PCT:.0f}%) 도달 — "
                                              f"수수료·세금 반영 순수익률 {pnl_pct:.1f}%{gross_note}, "
                                              f"보유의 {fraction * 100:.0f}% 매도(포지션당 1회)")})

    # --- 3) AI 판단(매도·매수) ---
    ai_source = "quant"
    decision = None
    has_candidates = any(candidates.get(market) for market in targets)
    if ai_call is not None and (allow_buys or allow_sells) and (has_candidates or positions):
        prompt = build_prompt(account, targets if allow_buys else [], cash, total_value,
                              list(view_by_ticker.values()), candidates, fx,
                              recent_sells=recent_sells, candles=candles,
                              allow_buys=allow_buys, allow_sells=allow_sells,
                              regime=regime, dip_mode=dip_mode)
        decision, ai_source = _ai_decide(prompt, ai_call)
        if decision:
            notes.append(str(decision.get("market_note") or "")[:300])
            for item in decision.get("sells") or [] if allow_sells else []:
                if isinstance(item, dict) and item.get("ticker"):
                    ai_sells.append(item)

    # --- 4) 매도 체결(규칙 + AI, 같은 종목이면 규칙 우선) ---
    held = {position["ticker"]: position for position in positions}
    sell_plan: dict[str, dict] = {}
    for item, item_source in ([(i, ai_source) for i in ai_sells]
                              + [(i, "rule") for i in rule_sells]):
        symbol = str(item.get("ticker") or "").strip().upper()
        if symbol not in held:
            skipped.append({"ticker": symbol, "reason": "보유하지 않은 종목(매도 무시)"})
            continue
        current = sell_plan.get(symbol)
        if current and float(current.get("fraction") or 1.0) >= float(item.get("fraction") or 1.0):
            continue
        data = dict(item)
        data["ticker"] = symbol
        data["source"] = item_source
        sell_plan[symbol] = data

    for symbol, item in (sell_plan.items() if allow_sells and not approval_mode else []):
        position = held[symbol]
        view = view_by_ticker.get(symbol) or {}
        price = _num(view.get("current_price")) or 0.0
        if price <= 0:
            skipped.append({"ticker": symbol, "reason": "현재가를 받지 못해 매도 보류"})
            continue
        fraction = _num(item.get("fraction"))
        fraction = 1.0 if fraction is None else max(0.05, min(1.0, fraction))
        # v2.27 — 매도 사유를 **누가 왜 팔았는지** 알 수 있게 남긴다: 규칙(손절·분할 익절·
        # 트레일링 스탑)은 규칙 문구에 이미 근거가 들어 있고, AI 판단 매도는 앞에 표식을 붙인다.
        raw_reason = " ".join(str(item.get("reason") or "").split()).strip()
        item_source = item.get("source") or ai_source
        if item_source == "rule":
            reason = (raw_reason or "서버 자동 매도 규칙")[:300]
        elif raw_reason:
            reason = f"AI 매도 판단: {raw_reason}"[:300]
        else:
            reason = "AI 판단 매도"
        result = _execute_sell(position, price, fx_rate, fraction, reason, run_id,
                               item_source, db_path, account_id)
        if not result.trade:
            skipped.append({"ticker": symbol, "reason": _order_skip_reason(result, "매도")})
            continue
        sells.append(result.trade)
        cash = float(paper_store.get_account(account_id, db_path)["cash_krw"])
        # 분할 익절 표시 — 남은 물량이 있고 순수익률이 분할 기준을 넘은 부분 매도라면 이 포지션은 끝났다.
        # (AI가 먼저 절반을 판 경우에도 같은 포지션에서 규칙 분할 익절이 또 돌지 않게 한다.)
        if float(result.trade.get("remaining_shares") or 0.0) > 0 and \
                (_num(view.get("net_pnl_pct")) or 0.0) >= PARTIAL_TAKE_PROFIT_PCT:
            paper_store.mark_partial_tp(symbol, db_path, account_id)

    # --- 5) 매수 판단 ---
    # 같은 실행에서 방금 판 종목은 되사지 않는다 — 정량 폴백이 그 종목을 다시 집어 직전 매도가에
    # 바로 되사는 것을 막는다(추격 매수 금지의 같은 실행 안 판).
    for trade in sells:
        symbol = str(trade.get("ticker") or "").strip().upper()
        if symbol:
            reentry_blocks.setdefault(
                symbol, f"이번 실행에서 매도한 종목 — 같은 실행에서 되사지 않습니다({trade.get('trade_date')})")
    # AI가 정상 응답(dict)을 줬으면 그 판단을 그대로 따른다 — `"buys": []`는 '관망(현금 보유)' 지시이고,
    # 정량 폴백은 AI 미설정·호출 예외·JSON 파싱 실패로 decision이 None일 때만 쓴다.
    # (예전에는 빈 buys가 else로 빠져 정량 상위 종목을 무조건 사 버렸다 — 의도한 관망이 무시됐다.)
    buy_plan: list[dict] = []
    ai_buys = ([item for item in (decision or {}).get("buys") or [] if isinstance(item, dict)]
               if allow_buys else [])
    if not allow_buys:
        pass  # 매도만 하는 계좌 — 매수 판단 자체를 하지 않는다(후보 수집도 생략했다)
    elif decision is not None and not ai_buys:
        # market_note는 3)단계에서 이미 notes에 들어갔으므로 여기서는 스킵 사실만 덧붙인다.
        notes.append("AI가 매수를 건너뛰었습니다(관망·현금 보유) — 정량 폴백으로 사지 않습니다.")
    if ai_buys:
        held_after = {p["ticker"] for p in paper_store.list_positions(db_path, account_id)}
        pool_rows = [row for market in targets for row in candidates.get(market) or []]
        pool = {row["ticker"]: row for row in pool_rows}
        for item in ai_buys:
            symbol = str(item.get("ticker") or "").strip().upper()
            if not symbol:
                continue
            if symbol not in pool:
                skipped.append({"ticker": symbol, "reason": "후보 목록에 없는 종목(매수 무시)"})
                continue
            if symbol in held_after:
                skipped.append({"ticker": symbol, "reason": "이미 보유 중(중복 매수 생략)"})
                continue
            amount = _num(item.get("amount_krw"))
            if amount is None or amount < MIN_ORDER_KRW:
                skipped.append({"ticker": symbol, "reason": "매수 금액이 최소 주문 금액보다 작음"})
                continue
            row = pool[symbol]
            if dip_mode:
                # 하락장 저점매수 — 사유에 RSI·20일선 위치와 표식을 붙인다(UI·FCM에 그대로 보인다).
                reason = dip_entry.buy_reason(item.get("reason") or "AI 판단 매수", row,
                                              rank=row.get("dip_rank"), total=row.get("dip_total"))
            else:
                # v2.27 — AI가 고른 종목이 후보 몇 위였는지까지 사유에 남긴다.
                reason = buy_reason_with_rank(
                    item.get("reason") or "AI 판단 매수",
                    *candidate_rank(pool_rows, symbol),
                    score=row.get("quant_score"))[:300]
            if auto_strategy:
                # 매매 사유·복기·알림에 어느 전략(장세 맞춤 모드)으로 산 것인지 보이게 한다.
                reason = (auto_reason_prefix(auto_mode) + reason)[:400]
            buy_plan.append({"ticker": symbol, "amount_krw": amount,
                             "reason": reason,
                             "row": row, "source": ai_source,
                             # v2.34 — 이 포지션은 +5% 빠른 익절 대상(저점매수 표식).
                             "dip_entry": bool(dip_mode)})
    elif allow_buys and decision is None:
        combined = [row for market in targets for row in candidates.get(market) or []]
        held_now = {p["ticker"] for p in paper_store.list_positions(db_path, account_id)}
        # 재진입 제한으로 뺸 종목은 이유를 남긴다(조용히 사라지면 화면에서 왜 안 샀는지 알 수 없다).
        for row in combined:
            symbol = str(row.get("ticker") or "").strip().upper()
            if symbol in reentry_blocks:
                skipped.append({"ticker": symbol, "reason": reentry_blocks[symbol]})
        for item in _quant_plan(combined, cash, held_now, total_value,
                                blocked=set(reentry_blocks), dip=dip_mode):
            pool = {row["ticker"]: row for market in targets for row in candidates.get(market) or []}
            row = pool.get(item["ticker"])
            if row:
                fallback = dict(item)
                if auto_strategy:
                    fallback["reason"] = (auto_reason_prefix(auto_mode)
                                          + str(fallback.get("reason") or ""))[:400]
                buy_plan.append({**fallback, "row": row, "source": "quant"})

    # --- 6) 매수 체결: 현금·비중·종목 수 한도 ---
    # Top 3 승인 모드에서는 여기서 체결하지 않는다 — 아래 6.3에서 승인 대기로 남긴다.
    for item in ([] if approval_mode else buy_plan):
        row = item["row"]
        symbol = item["ticker"]
        positions_now = paper_store.list_positions(db_path, account_id)
        if len(positions_now) >= MAX_POSITIONS:
            skipped.append({"ticker": symbol, "reason": f"최대 보유 종목 수({MAX_POSITIONS}) 도달"})
            continue
        account_now = paper_store.get_account(account_id, db_path)
        cash_now = float(account_now["cash_krw"])
        if cash_now < MIN_ORDER_KRW:
            skipped.append({"ticker": symbol, "reason": "남은 현금 부족"})
            continue
        currency = row.get("currency") or ("KRW" if market_of(symbol) == "KR" else "USD")
        buy_fee_rate, _ = fee_rates(market_of(symbol))
        price = _num(row.get("price")) or 0.0
        if price <= 0:
            skipped.append({"ticker": symbol, "reason": "현재가 없음"})
            continue
        if reentry_blocks.get(symbol):
            skipped.append({"ticker": symbol, "reason": reentry_blocks[symbol]})
            continue
        prob_block = _prob_block_reason(row)
        if prob_block:
            skipped.append({"ticker": symbol, "reason": prob_block})
            continue
        views_now = _position_views(positions_now, price_fn, fx_rate)
        total_now = cash_now + views_now["stock_value_krw"]
        cap_remaining = total_now * MAX_POSITION_WEIGHT - 0.0
        amount = min(float(item["amount_krw"]), cash_now, cap_remaining)
        # v2.33 — 변동성 역가중: ATR이 기준(2.5%)보다 큰 종목은 배정을 줄이고 안정적인 종목은
        # 조금 늘린다. 계수는 0.55~1.15로 자르고, 아래 안전장치(하락장·현금 바닥·섹터·소액 1주
        # 보정·최소 주문 금액)는 지금까지와 **같은 순서로 그대로** 적용된다.
        vol_scale = atr.volatility_scale(_num(atr_map.get(symbol))) if ATR_STOP_LOSS_ENABLED else 1.0
        if vol_scale != 1.0:
            # 늘어난 금액이 종목당 비중 상한·현금을 넘지 않게 다시 자른다(기존 안전장치 유지).
            amount = round(min(amount * vol_scale, cap_remaining, cash_now), 2)
        # v2.28 — 하락장 방어: 이번 실행 매수 건수 상한을 먼저 보고, 금액을 줄이고,
        # 현금 바닥(기본 총자산의 35%)을 넘는 매수는 하지 않는다.
        if buy_limit["max_buys"] is not None and len(buys) >= int(buy_limit["max_buys"]):
            skipped.append({"ticker": symbol,
                            "reason": ("하락장 방어 — 이번 실행은 최대 "
                                       f"{int(buy_limit['max_buys'])}종목만 매수")})
            continue
        if float(buy_limit["scale"]) < 1.0:
            amount = round(amount * float(buy_limit["scale"]), 2)
        if cash_floor > 0:
            room_cash = round(cash_now - cash_floor, 2)
            if room_cash <= 0:
                skipped.append({"ticker": symbol,
                                "reason": ("하락장 방어 — 현금 "
                                           f"{int(float(buy_limit['cash_floor_ratio']) * 100)}% "
                                           "유지(남은 여유 없음)")})
                continue
            amount = min(amount, room_cash)
        # v2.23 — 계정별 소액 1주 보정: 배정액이 1주 값보다 작아도 1주는 살 수 있게 예산을 올린다.
        # 현금이 1주 값 이상이고 1주 매수 후 비중이 총자산의 50% 이하일 때만이다(그 종목 하나에
        # 계좌 절반을 넘기지는 않는다). 한국 주식만 1주 단위라 이 보정도 한국 계좌에만 적용된다.
        one_share_fill = False
        if currency == "KRW" and account_now.get("allow_min_one_share"):
            one_cost = round(price * (1.0 + buy_fee_rate), 2)
            if (amount < one_cost and one_cost <= cash_now and total_now > 0
                    and one_cost <= total_now * MIN_ONE_SHARE_WEIGHT + 1e-6):
                amount = round(one_cost + 0.01, 2)
                one_share_fill = True
        # v2.28 — 섹터 분산: 같은 섹터 2종목·총자산 40% 상한. 섹터를 모르는 종목은 제한하지
        # 않는다(정보가 없다고 매매를 막으면 이유도 설명할 수 없다).
        if SECTOR_LIMIT_ENABLED:
            sector = _sector_of(symbol, row, lookup=not injected)
            if sector != UNKNOWN_SECTOR:
                usage = _sector_usage(positions_now, views_now, lookup=not injected)
                used = usage.get(sector) or {"count": 0, "value_krw": 0.0}
                if used["count"] >= SECTOR_MAX_POSITIONS:
                    skipped.append({"ticker": symbol,
                                    "reason": (f"섹터 분산 — {sector} {used['count']}종목 보유 중"
                                               f"(최대 {SECTOR_MAX_POSITIONS}종목)")})
                    continue
                room = round(total_now * SECTOR_MAX_WEIGHT - float(used["value_krw"]), 2)
                if room <= 0:
                    skipped.append({"ticker": symbol,
                                    "reason": (f"섹터 분산 — {sector} 비중 상한"
                                               f"(총자산의 {int(SECTOR_MAX_WEIGHT * 100)}%) 도달")})
                    continue
                if amount > room:
                    amount = room
        if amount < MIN_ORDER_KRW and not one_share_fill:
            skipped.append({"ticker": symbol,
                            "reason": ("변동성 축소로 금액이 최소 주문 금액보다 작아짐"
                                       if vol_scale < 1.0 else "종목 비중 상한 때문에 금액이 너무 작음")})
            continue
        result = _execute_buy(symbol, market_of(symbol), str(row.get("name") or ""), currency,
                              price, amount, fx_rate, item.get("reason") or "", run_id,
                              item.get("source") or ai_source, db_path, account_id,
                              total_value_krw=total_now,
                              dip_entry=bool(item.get("dip_entry")))
        if result.trade:
            buys.append(result.trade)
        else:
            skipped.append({"ticker": symbol, "reason": _order_skip_reason(result, "매수")})

    # --- 6.3) Top 3 승인 모드 — 이번 실행의 후보(매도 먼저, 그다음 매수)를 승인 대기로 남긴다. ---
    # 체결은 사용자가 **승인**을 누른 시점의 현재가로 일어난다(승인 API). 알림은 보조 수단이라
    # 실패해도 대기 목록은 그대로 남는다.
    approvals: list[dict] = []
    approval_push: dict | None = None
    if approval_mode:
        pending_items: list[dict] = []
        for symbol, item in (sell_plan.items() if allow_sells else []):
            position = held.get(symbol) or {}
            view = view_by_ticker.get(symbol) or {}
            price = _num(view.get("current_price")) or 0.0
            fraction = _num(item.get("fraction"))
            fraction = 1.0 if fraction is None else max(0.05, min(1.0, fraction))
            currency = position.get("currency") or ("KRW" if market_of(symbol) == "KR" else "USD")
            high, low = _guide_prices(price, currency)
            pending_items.append({
                "side": "SELL", "ticker": symbol, "market": market_of(symbol),
                "name": position.get("name") or "", "currency": currency,
                "base_price": price, "guide_high": high, "guide_low": low,
                "shares": round(float(position.get("shares") or 0.0) * fraction, 4),
                "fraction": fraction, "amount_krw": None,
                "reason": str(item.get("reason") or "AI 매도 판단")[:300],
                "ai_source": item.get("source") or ai_source,
            })
        for item in buy_plan:
            row = item["row"]
            price = _num(row.get("price")) or 0.0
            currency = row.get("currency") or ("KRW" if market_of(item["ticker"]) == "KR" else "USD")
            high, low = _guide_prices(price, currency)
            pending_items.append({
                "side": "BUY", "ticker": item["ticker"], "market": market_of(item["ticker"]),
                "name": row.get("name") or "", "currency": currency,
                "base_price": price, "guide_high": high, "guide_low": low,
                "shares": None, "amount_krw": round(float(item.get("amount_krw") or 0.0), 2),
                "fraction": 1.0,
                "reason": str(item.get("reason") or "AI 매수 판단")[:300],
                "ai_source": item.get("source") or ai_source,
            })
        kept = pending_items[:paper_store.MAX_PENDING_APPROVALS]
        for extra in pending_items[paper_store.MAX_PENDING_APPROVALS:]:
            skipped.append({"ticker": extra.get("ticker"),
                            "reason": (f"Top 3 승인 모드 — 상위 {paper_store.MAX_PENDING_APPROVALS}건 밖"
                                       "(이번 실행에서는 대기시키지 않음)")})
        if kept:
            approvals = paper_store.create_pending_approvals(
                kept, today, account_id, uid, db_path)
            try:
                approval_push = fcm.notify_approvals(kept, scope, db_path, user_id=uid)
            except Exception as exc:  # 알림 실패가 대기 목록을 깨지 않는다
                logger.warning("승인 대기 푸시 생략(%s: %s)", type(exc).__name__, str(exc)[:200])
                approval_push = {"sent": 0, "failed": 0, "error": "push_failed"}
        else:
            notes.append("Top 3 승인 모드 — 이번 실행에서 승인에 올릴 후보가 없습니다.")

    # --- 6.35) 오늘 AI 추천 체크리스트(v2.30) — 실제로 체결된 것이 있으면 그 체결 id·가격을 붙인다. ---
    recommendations: list[dict] = []
    try:
        rec_items: list[dict] = []
        filled_trade = {}
        for trade in list(sells) + list(buys):
            filled_trade[(str(trade.get("side") or "").upper(),
                          str(trade.get("ticker") or "").upper())] = trade
        for symbol, item in (sell_plan.items() if allow_sells else []):
            position = held.get(symbol) or {}
            view = view_by_ticker.get(symbol) or {}
            price = _num(view.get("current_price")) or 0.0
            fraction = _num(item.get("fraction"))
            fraction = 1.0 if fraction is None else max(0.05, min(1.0, fraction))
            currency = position.get("currency") or ("KRW" if market_of(symbol) == "KR" else "USD")
            high, low = _guide_prices(price, currency)
            trade = filled_trade.get(("SELL", symbol))
            rec_items.append({
                "run_id": run_id, "side": "SELL", "ticker": symbol,
                "market": market_of(symbol), "name": position.get("name") or "",
                "currency": currency, "base_price": price, "guide_high": high, "guide_low": low,
                "shares": round(float(position.get("shares") or 0.0) * fraction, 4),
                "reason": str(item.get("reason") or "AI 매도 판단")[:300],
                "ai_source": item.get("source") or ai_source,
                "status": "auto_filled" if trade else "pending",
                "trade_id": (trade or {}).get("id"),
            })
        for item in buy_plan:
            row = item["row"]
            symbol = item["ticker"]
            price = _num(row.get("price")) or 0.0
            currency = row.get("currency") or ("KRW" if market_of(symbol) == "KR" else "USD")
            high, low = _guide_prices(price, currency)
            trade = filled_trade.get(("BUY", symbol))
            rec_items.append({
                "run_id": run_id, "side": "BUY", "ticker": symbol,
                "market": market_of(symbol), "name": row.get("name") or "",
                "currency": currency, "base_price": price, "guide_high": high, "guide_low": low,
                "amount_krw": round(float(item.get("amount_krw") or 0.0), 2),
                "reason": str(item.get("reason") or "AI 매수 판단")[:300],
                "ai_source": item.get("source") or ai_source,
                "status": "auto_filled" if trade else "pending",
                "trade_id": (trade or {}).get("id"),
            })
        if rec_items:
            recommendations = paper_store.record_recommendations(
                rec_items, today, account_id, db_path)
    except Exception as exc:  # 체크리스트는 부가 정보 — 매매 결과를 깨지 않는다
        logger.warning("AI 추천 체크리스트 저장 실패(%s): %s", scope, type(exc).__name__)
        recommendations = []

    # --- 6.4) 매수·매도 가격 안내 알림(v2.23): "삼성전자를 72,000원에 매수하세요" ---
    # 유저가 알림 설정에서 켜 둔 경우에만 보낸다(기본 켜짐, 설정에서 끄면 발송하지 않는다).
    # 실제 체결된 주문의 체결가를 그대로 쓴다 — 알림의 가격이 체결 가격과 어긋나지 않게.
    price_push: dict | None = None
    filled_orders = list(sells) + list(buys)
    if filled_orders:
        try:
            if paper_store.price_alert_enabled(uid, db_path):
                price_push = fcm.notify_price_guide(filled_orders, scope, db_path, user_id=uid)
            else:
                price_push = {"sent": 0, "failed": 0, "skipped": "disabled"}
        except Exception as exc:  # 알림 실패가 매매·기록을 막지 않는다
            logger.warning("가격 안내 푸시 생략(%s: %s)", type(exc).__name__, str(exc)[:200])
            price_push = {"sent": 0, "failed": 0, "error": "push_failed"}

    # --- 6.5) 체결 푸시: 실제 체결이 1건 이상일 때만 등록된 기기로 바로 보낸다 ---
    # 발송은 fcm 안에서 예외·시간 초과를 흡수하므로, 여기서 실패해도 매매·기록은 그대로 끝난다.
    push: dict | None = None
    if sells or buys:
        sender = push_fn or (lambda s, b, p: fcm.notify_fills(s, b, p, user_id=uid))
        try:
            push = sender(sells, buys, db_path)
        except Exception as exc:  # 주입된 발송기까지 막아 둔다
            logger.warning("체결 푸시 생략(%s: %s)", type(exc).__name__, str(exc)[:200])
            push = {"sent": 0, "failed": 0, "error": "push_failed"}

    # --- 6.5-1) 관망 판단 — AI가 정상 응답을 줬는데도 아무것도 사고팔지 않았을 때만 True.
    # (모드가 꺼졌거나·오늘 이미 돌았거나·실계좌 모드처럼 **판단 자체가 없던** 실행은 False다.)
    ai_note = " ".join(str((decision or {}).get("market_note") or "").split()).strip()
    hold = bool(decision is not None and not sells and not buys and not approvals)
    hold_reason = (ai_note or " ".join(next((note for note in notes if str(note).strip()), "").split())
                   ).strip()
    # 하락장 저점매수인데 살 만한 과매도 후보가 없었다면 판단 자체가 없었어도 관망으로 기록한다
    # (자동 실행이 "왜 안 샀는지"를 같은 경로로 알린다).
    if dip_empty and not sells and not buys and not approvals:
        hold = True
        hold_reason = (f"하락장 저점매수 — RSI {dip_entry.RSI_MAX:.0f} 이하·20일선 대비 "
                       f"{dip_entry.BELOW_MA20_PCT:.0f}% 이상 하락한 과매도 종목이 없어 "
                       "현금을 보유합니다.")
    # 자동(장세 맞춤) 중립장 — 새로 산 것도 판 것도 없으면 관망 사유를 남긴다(자동 실행 알림 포함).
    if auto_hold and not sells and not buys and not approvals:
        hold = True
        hold_reason = (f"자동(장세 맞춤) — {AUTO_HOLD_REASON}"
                       + (f" · {ai_note}" if ai_note else "")
                       + " (기존 보유 매도 판단만 진행)").strip()

    # --- 7) 스냅샷·실행 기록(그 계좌만) ---
    final_positions = paper_store.list_positions(db_path, account_id)
    final_views = _position_views(final_positions, price_fn, fx_rate)
    final_account = paper_store.get_account(account_id, db_path)
    summary = _summary(final_account, float(final_account["cash_krw"]),
                       final_views["stock_value_krw"])
    paper_store.record_equity(today, summary["total_value_krw"], float(final_account["cash_krw"]),
                              final_views["stock_value_krw"], summary["total_return_pct"],
                              db_path, account_id)
    fields = {"last_run_date": today}
    for market in targets:
        fields[f"last_run_{market.lower()}_date"] = today
    paper_store.update_account(fields, db_path, account_id)

    result = {
        "ok": True,
        "run_id": run_id,
        "trigger": trigger,
        "market": scope,
        "account": {"id": account_id, "market": scope, "label": account_label(scope)},
        "markets": targets,
        "strategy": strategy,
        "strategy_label": paper_store.STRATEGY_LABELS.get(strategy, strategy),
        "auto_strategy_mode": auto_mode,
        "auto_strategy_mode_label": (AUTO_STRATEGY_LABELS.get(auto_mode) if auto_mode else None),
        "auto_mode": mode,
        "auto_mode_label": paper_store.AUTO_MODE_LABELS.get(mode, mode),
        # v2.30 — 실행 모드·하루 손실 한도·승인 대기·오늘 추천 체크리스트.
        "execution_mode": paper_store.normalize_execution_mode(account.get("execution_mode")),
        "execution_mode_label": paper_store.EXECUTION_MODE_LABELS.get(
            paper_store.normalize_execution_mode(account.get("execution_mode")),
            paper_store.DEFAULT_EXECUTION_MODE),
        "daily_loss": daily_loss,
        "approval_mode": approval_mode,
        "approvals": approvals,
        "approval_push": approval_push,
        "recommendations": recommendations,
        # AI가 실제로 보고도 사고팔지 않은 경우(관망) — 자동 실행이 이 값으로 관망 푸시를 보낸다.
        "ai_note": ai_note,
        "hold": hold,
        "hold_reason": hold_reason,
        "ai_source": ai_source,
        # v2.28 — 이번 실행의 시장 상태(레짐)와 하락장 매수 제한값. 앱·웹이 "왜 현금을 쥐었는지"
        # 이 응답 하나로 설명한다(상태 화면의 `market_regime`과 같은 모양).
        "market_regime": regime,
        "buy_limits": buy_limit,
        "dip_mode": dip_mode,
        "dip_candidates": ({market: len(candidates.get(market) or []) for market in targets}
                           if dip_mode else {}),
        "fx": fx,
        "fee_policy": fee_policy(),
        "rules": paper_rules(),
        "sells": sells,
        "buys": buys,
        "skipped": skipped,
        "notes": [note for note in notes if note],
        "summary": summary,
        "positions_count": len(final_positions),
        "push": push,
        "push_price_alert": price_push,
        "ran_at": paper_store._now(),
    }
    logger.info("모의투자 실행 %s(%s 계좌): 매도 %d · 매수 %d · 총자산 ₩%.0f(%s%%) · AI %s",
                run_id, scope, len(sells), len(buys), summary["total_value_krw"],
                summary["total_return_pct"], ai_source)
    return result


# --- 상태 -------------------------------------------------------------------


def _status_cache_enabled() -> bool:
    """`PAPER_STATUS_CACHE=0`이면 캐시 없이 매번 새로 계산한다(진단·테스트 스위치)."""
    return (os.environ.get("PAPER_STATUS_CACHE") or "1").strip() not in ("0", "false", "False")


def _cache_key(db_path: str | None, user_id: int | None = None) -> str:
    """상태 캐시 키 — 유저마다 계좌가 다르므로 유저를 키에 넣는다."""
    return f"{db_path or 'default'}::u{int(user_id or paper_store.DEFAULT_USER_ID)}"


def _cached_snapshot(db_path: str | None, user_id: int | None = None) -> dict | None:
    with _STATUS_LOCK:
        return _STATUS_CACHE.get(_cache_key(db_path, user_id))


def _store_snapshot(db_path: str | None, snapshot: dict,
                    user_id: int | None = None) -> None:
    with _STATUS_LOCK:
        _STATUS_CACHE[_cache_key(db_path, user_id)] = {"ts": time.time(), "snapshot": snapshot}


def invalidate_status_cache(db_path: str | None = None) -> None:
    """상태·랭킹 캐시를 지운다 — 매매·설정 변경 직후엔 항상 최신 값을 보여야 한다."""
    global _STATUS_GENERATION
    with _STATUS_LOCK:
        _STATUS_GENERATION += 1   # 이전에 시작한 백그라운드 갱신은 결과를 버린다
        if db_path is None:
            _STATUS_CACHE.clear()
            _RANK_CACHE.clear()
        else:
            prefix = f"{db_path}::u"
            for key in [k for k in _STATUS_CACHE if k == db_path or k.startswith(prefix)]:
                _STATUS_CACHE.pop(key, None)
            _RANK_CACHE.pop(str(db_path), None)


def _patch_cached_account(db_path: str | None, user_id: int | None, account: dict) -> bool:
    """설정 변경을 **캐시된 평가**에 바로 반영한다 — 시세·환율을 다시 받지 않고 응답하려고.

    v2.18: `POST /api/paper/configure`가 0.1~0.2초에 끝나야 한다. 설정만 바뀠 경우(초기화 아님)에는
    상태 캐시를 버리지 않고 계좌 값(시드·현금·전략·AI 모드·규칙)만 갈아 끼우고 TTL을 새로 준다.
    캐시가 없으면 False → 호출부가 평소대로 캐시를 비고 다음 조회에서 새로 만든다.
    """
    try:
        aid = int((account or {}).get("id") or 0)
    except (TypeError, ValueError):
        return False
    if not aid:
        return False
    key = _cache_key(db_path, user_id)
    with _STATUS_LOCK:
        item = _STATUS_CACHE.get(key)
        if not item:
            return False
        snapshot = item.get("snapshot") or {}
        accounts = snapshot.get("accounts") or {}
        if aid not in accounts:
            return False
        merged = dict(accounts[aid])
        for field in ("initial_cash_krw", "cash_krw", "strategy", "custom_prompt",
                      "auto_mode", "auto_mode_label", "auto_enabled", "buy_prompt",
                      "sell_prompt", "user_id", "market_scope", "updated_at",
                      "allow_min_one_share", "allow_trade_edit",
                      # v2.33 — 실행 모드·하루 손실 한도도 캐시에 바로 반영한다(설정 직후
                      # `safety`가 예전 값을 보이던 간헐 지연 제거).
                      "execution_mode", "daily_loss_limit_pct",
                      "last_run_date", "last_run_us_date", "last_run_kr_date"):
            if field in account:
                merged[field] = account[field]
        accounts[aid] = merged
        scope = merged.get("market_scope")
        row = (snapshot.get("rows") or {}).get(scope)
        view = (snapshot.get("views") or {}).get(aid) or {}
        if isinstance(row, dict):
            summary = _summary(merged, float(merged.get("cash_krw") or 0.0),
                               float(view.get("stock_value_krw") or 0.0))
            row.update({**summary,
                        "account_id": aid,
                        "market": scope,
                        "label": account_label(scope),
                        "strategy": merged.get("strategy"),
                        "strategy_label": paper_store.STRATEGY_LABELS.get(
                            merged.get("strategy"), merged.get("strategy")),
                        "auto_enabled": merged.get("auto_enabled"),
                        "auto_mode": merged.get("auto_mode"),
                        "auto_mode_label": merged.get("auto_mode_label")})
        item["ts"] = time.time()   # 방금 맞춤 값을 넣었으니 TTL을 새로 준다
        return True


def _timed_call(fn, *args) -> tuple[object, Exception | None, float]:
    """함수 하나를 부르고 (결과, 예외, 소요 ms)를 돌려준다(단계별 소요 측정용)."""
    start = time.perf_counter()
    try:
        return fn(*args), None, (time.perf_counter() - start) * 1000
    except Exception as exc:  # 호출부가 단계별로 흡수한다
        return None, exc, (time.perf_counter() - start) * 1000


def _build_snapshot(db_path: str | None = None, price_fn=None, fx_fn=None,
                    limit_trades: int = 40, limit_equity: int = 180,
                    user_id: int | None = None) -> dict:
    """한 유저의 두 계좌 평가 스냅샷 — DB 1회 · 환율/시세 병렬 · 계좌별 평가.

    단계별 소요(ms)를 `timings`에 남긴다 — 탭 전환이 느릴 때 어느 단계인지 응답만 보고 안다.
    `price_fn`/`fx_fn`은 테스트·대체 경로 주입점이다(없으면 실시간 시세·네이버 환율).
    """
    started = time.perf_counter()
    data = paper_store.snapshot(limit_trades=limit_trades, limit_equity=limit_equity,
                                db_path=db_path, user_id=user_id)
    db_ms = (time.perf_counter() - started) * 1000
    account_ids = list(data["accounts"])

    tickers: list[str] = []
    for aid in account_ids:
        for row in data["positions"][aid]:
            if row["ticker"] not in tickers:
                tickers.append(row["ticker"])

    # 환율과 시세는 서로 상관이 없다 — 같이 부른다(순차 1.5초 → 병렬 1초 안쪽).
    fx: object = None
    fx_error: Exception | None = None
    fx_ms = 0.0
    prices: dict = {}
    sources: dict = {}
    price_error: Exception | None = None
    prices_ms = 0.0
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="paper-status") as pool:
        fx_future = pool.submit(_timed_call, fx_fn or get_usd_krw)
        price_future = (pool.submit(_timed_call, price_fn or default_prices, tickers)
                        if tickers else None)
        fx, fx_error, fx_ms = fx_future.result()
        if price_future is not None:
            got, price_error, prices_ms = price_future.result()
            if isinstance(got, tuple) and len(got) == 2:  # (가격, 출처)
                prices = got[0] or {}
                sources = got[1] or {}

    if fx_error is not None:
        logger.warning("모의투자 환율 조회 실패: %s: %s",
                       type(fx_error).__name__, str(fx_error)[:160])
    if not isinstance(fx, dict) or not _num(fx.get("rate")):
        fx = {"rate": DEFAULT_USD_KRW, "source": "fixed_fallback"}
    if price_error is not None:  # 시세 장애 → 원가 평가로 계속(응답은 정상)
        logger.warning("모의투자 평가 시세 실패: %s: %s",
                       type(price_error).__name__, str(price_error)[:160])

    fx_rate = float(fx["rate"])
    views = {aid: _valuation(data["positions"][aid], prices, sources, fx_rate)
             for aid in account_ids}
    # v2.33 — 보유 종목 카드가 보여 줄 14일 ATR%·적용 손절선. 응답을 기다리게 하지 않도록
    # **이미 계산해 둔 값만** 쓰고(30분 캐시), 비어 있는 종목은 백그라운드 스레드가 채운다
    # (Render 무료 티어에서 상태 조회가 yfinance를 기다리지 않는다).
    atr_map = _atr_map_for_status(tickers, prices,
                                  injected=(price_fn is not None or fx_fn is not None))
    for aid in account_ids:
        _attach_atr(views[aid], atr_map)

    rows: dict[str, dict] = {}
    for aid in account_ids:
        account = data["accounts"][aid]
        mkt = account["market_scope"]
        summary = _summary(account, account["cash_krw"], views[aid]["stock_value_krw"])
        rows[mkt] = {
            **summary,
            "account_id": aid,
            "market": mkt,
            "label": account_label(mkt),
            "positions_count": len(data["positions"][aid]),
            "realized_pnl_krw": data["realized"][aid],
            # 누적 세후 배당금(현금에 이미 들어가 있다) — 화면이 수익률 옆에 같이 보여 준다.
            "dividend_krw": (data.get("dividend") or {}).get(aid, 0.0),
            "strategy": account["strategy"],
            "strategy_label": paper_store.STRATEGY_LABELS.get(account["strategy"],
                                                              account["strategy"]),
            "auto_enabled": account["auto_enabled"],
            "auto_mode": account.get("auto_mode") or paper_store.DEFAULT_AUTO_MODE,
            "last_run_date": account.get(f"last_run_{mkt.lower()}_date"),
        }

    return {
        "rows": rows,
        "views": views,
        "accounts": data["accounts"],
        "positions": data["positions"],
        "trades": data["trades"],
        "equity": data["equity"],
        "fx": fx,
        "fx_rate": fx_rate,
        "today": paper_store.kst_today_str(),
        "storage_backend": data["storage_backend"],
        "as_of": paper_store._now(),
        "timings": {
            "db_ms": round(db_ms, 1),
            "fx_ms": round(fx_ms, 1),
            "prices_ms": round(prices_ms, 1),
            "total_ms": round((time.perf_counter() - started) * 1000, 1),
        },
    }


def _refresh_in_background(key: str, db_path: str | None, price_fn, fx_fn,
                          limit_trades: int, limit_equity: int,
                          user_id: int | None = None) -> None:
    """만료된 스냅샷을 뒤에서 새로 만든다(기다리던 요청은 옛 값을 바로 받는다)."""
    with _STATUS_LOCK:
        if key in _STATUS_REFRESHING:
            return
        _STATUS_REFRESHING.add(key)
        generation = _STATUS_GENERATION

    def _work() -> None:
        try:
            with _STATUS_BUILD_LOCK:
                # 기본 관리자 경로는 예전 호출 모양(5인자)을 그대로 쓴다 — 기존 주입·테스트 호환.
                if int(user_id or paper_store.DEFAULT_USER_ID) == paper_store.DEFAULT_USER_ID:
                    snapshot = _build_snapshot(db_path, price_fn, fx_fn, limit_trades,
                                               limit_equity)
                else:
                    snapshot = _build_snapshot(db_path, price_fn, fx_fn, limit_trades,
                                               limit_equity, user_id=user_id)
                with _STATUS_LOCK:  # 만드는 사이 매매·설정이 있었다면 옛 상태를 덮어쓰지 않는다
                    stale = generation != _STATUS_GENERATION
                if not stale:
                    _store_snapshot(db_path, snapshot, user_id)
        except Exception as exc:  # 백그라운드 실패는 응답을 막지 않는다
            logger.warning("모의투자 상태 백그라운드 갱신 실패: %s: %s",
                           type(exc).__name__, str(exc)[:160])
        finally:
            with _STATUS_LOCK:
                _STATUS_REFRESHING.discard(key)

    threading.Thread(target=_work, name="paper-status-refresh", daemon=True).start()


def _stale_serve_limit() -> float:
    """옛 스냅샷을 그대로 내려줄 수 있는 최대 나이(초). `STATUS_STALE_SEC`가 0 이하면 재사용하지 않는다.

    `STATUS_STALE_SEC`(기본 3분)을 넘기면 백그라운드 갱신과 함께 옛 값을 먼저 주고,
    `STATUS_MAX_STALE_SEC`(기본 15분)를 넘긴 값은 기다리더라도 새로 만든다 — 진짜 오래된
    평가를 화면에 올리지 않기 위해서다.
    """
    if STATUS_STALE_SEC <= 0:
        return -1.0
    if STATUS_MAX_STALE_SEC <= 0:
        return STATUS_STALE_SEC
    return max(STATUS_STALE_SEC, STATUS_MAX_STALE_SEC)


def _snapshot(db_path: str | None = None, price_fn=None, fx_fn=None, limit_trades: int = 40,
              limit_equity: int = 180, use_cache: bool = True,
              user_id: int | None = None) -> tuple[dict, bool, float]:
    """`(스냅샷, 캐시 적중 여부, 캐시 나이 초)` — 유저별로 따로 캐시한다.

    - `STATUS_TTL`(25초) 안이면 그대로 재사용 — 미국↔한국 탭을 오가도 즉시 응답.
    - TTL을 넘겼어도 `STATUS_MAX_STALE_SEC`(15분) 안의 캐시가 있으면 **바로 내려주고**
      백그라운드에서 새로 채운다 — 사용자 요청이 시세·환율을 기다리지 않는다.
    - `STATUS_MAX_STALE_SEC`를 넘긴 값은 이번 요청에서 새로 만든다.
    - 동시에 여러 요청이 들어와도 만드는 일은 한 번(`_STATUS_BUILD_LOCK`).
    """
    key = _cache_key(db_path, user_id)
    stale_limit = _stale_serve_limit()
    if use_cache:
        item = _cached_snapshot(db_path, user_id)
        if item:
            age = max(0.0, time.time() - float(item.get("ts") or 0.0))
            if age < STATUS_TTL:
                return item["snapshot"], True, age
            if age < stale_limit:
                _refresh_in_background(key, db_path, price_fn, fx_fn, limit_trades, limit_equity,
                                       user_id)
                return item["snapshot"], True, age
    seen = _cached_snapshot(db_path, user_id) if use_cache else None  # 락 대기 중 새 결과 구분용
    with _STATUS_LOCK:
        generation = _STATUS_GENERATION
    with _STATUS_BUILD_LOCK:
        if use_cache:
            item = _cached_snapshot(db_path, user_id)
            if item is not None and item is not seen:
                age = max(0.0, time.time() - float(item.get("ts") or 0.0))
                if age < STATUS_TTL:
                    return item["snapshot"], True, age
        if int(user_id or paper_store.DEFAULT_USER_ID) == paper_store.DEFAULT_USER_ID:
            # 기본 관리자 경로는 예전 호출 모양(5인자)을 그대로 쓴다 — 기존 주입·테스트 호환.
            snapshot = _build_snapshot(db_path, price_fn, fx_fn, limit_trades, limit_equity)
        else:
            snapshot = _build_snapshot(db_path, price_fn, fx_fn, limit_trades, limit_equity,
                                       user_id=user_id)
        with _STATUS_LOCK:  # 계산 중 매매·설정이 있었으면 이 결과는 버린다(다음 요청이 새로 만든다)
            stale = generation != _STATUS_GENERATION
        if price_fn is None and fx_fn is None and not stale:
            # 주입된 대체 경로 결과는 캐시에 남기지 않는다
            _store_snapshot(db_path, snapshot, user_id)
        return snapshot, False, 0.0


def warm_status_cache(delay: float | None = None) -> None:
    """상태 스냅샷을 한 번 미리 만들어 둔다(테스트·수동용). 계속 돌리려면 `start_status_warm`."""
    if (os.environ.get("PAPER_STATUS_PREWARM") or "1").strip() in ("0", "false", "False"):
        return
    if not _status_cache_enabled():
        return
    wait = STATUS_WARM_DELAY if delay is None else max(0.0, float(delay))

    def _work() -> None:
        if wait > 0:
            time.sleep(wait)
        _warm_once()

    threading.Thread(target=_work, name="paper-status-warm", daemon=True).start()


def _activity_stamp(value) -> datetime | None:
    """`last_login_at`·`created_at` 문자열 → KST 인식 datetime. 비었거나 이상하면 None."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:   # 시간대 없는 값은 저장 기준(KST)으로 본다
        stamp = stamp.replace(tzinfo=KST)
    return stamp


def _warm_user_ids(db_path: str | None = None) -> list[int]:
    """예열할 모의투자 유저 — 기본 관리자를 맨 앞에, 그다음 **최근 접속한 유저**만
    최근 순으로 `STATUS_WARM_USERS`명까지.

    v2.27 — 가입 유저 전부(12명)를 3분마다 다시 데우면 Render 0.1 vCPU에서 시세·DB 조회가
    앱 첫 진입과 겹쳤다. 이제 `STATUS_WARM_ACTIVE_HOURS`(기본 72시간) 안에 앱을 열었거나
    계정을 만든 유저만 대상으로 한다(마지막 로그인이 없으면 가입 시각으로 본다). 그 밖의
    계정은 앱을 열 때 첫 요청에서 한 번 만들어질 뿐, 서버가 미리 돌려 주지 않는다.
    `STATUS_WARM_ACTIVE_HOURS=0`이면 예전처럼 창을 두지 않는다.
    """
    admin = paper_store.DEFAULT_USER_ID
    try:
        users = paper_auth.list_users(db_path)
    except Exception as exc:  # 사용자 조회 실패는 관리자 예열만 하고 넘어간다
        logger.warning("예열 대상 유저 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        return [admin]
    cutoff = (datetime.now(KST) - timedelta(hours=STATUS_WARM_ACTIVE_HOURS)
              if STATUS_WARM_ACTIVE_HOURS > 0 else None)
    others: list[tuple[float, int]] = []
    for row in users or []:
        try:
            uid = int((row or {}).get("id") or 0)
        except (TypeError, ValueError):
            continue
        if uid <= 0 or uid == admin:
            continue
        seen = _activity_stamp((row or {}).get("last_login_at")) or \
            _activity_stamp((row or {}).get("created_at"))
        if cutoff is not None and (seen is None or seen < cutoff):
            continue   # 오래 안 뜬 계정 — 지금 쓰는 사람의 CPU를 뺏지 않는다
        others.append((seen.timestamp() if seen else 0.0, uid))
    others.sort(reverse=True)          # 최근에 앱을 뜨던 유저를 먼저
    ordered = [admin] + [uid for _, uid in others]
    return ordered[:STATUS_WARM_USERS]


def _warm_memory_ok() -> bool:
    """추가 유저까지 예열해도 될 만큼 메모리 여유가 있는지(관리자 예열은 항상 한다).

    기준은 hard 한도 — soft를 넘었다고 지금 뜨는 유저를 안 데우면 원래 문제가 그대로다.
    """
    try:
        rss = memory_guard.rss_mb()
        hard = memory_guard.hard_limit_mb()
    except Exception:  # 가드 조회 자체가 실패하면 막지 않는다
        return True
    return rss is None or hard is None or rss + 8.0 <= hard


def _warm_user_once(db_path: str | None, user_id: int) -> bool:
    """한 유저의 캐시가 비었거나 `STATUS_TTL`이 지났으면 새 스냅샷을 만들어 둔다."""
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    item = _cached_snapshot(db_path, uid)
    age = time.time() - float(item.get("ts") or 0.0) if item else None
    if age is not None and age < STATUS_TTL:
        return False
    with _STATUS_BUILD_LOCK:
        item = _cached_snapshot(db_path, uid)   # 기다리는 사이 다른 요청이 채웠을 수 있다
        age = time.time() - float(item.get("ts") or 0.0) if item else None
        if age is not None and age < STATUS_TTL:
            return False
        with _STATUS_LOCK:
            generation = _STATUS_GENERATION
        if uid == paper_store.DEFAULT_USER_ID:
            snapshot = _build_snapshot(db_path)   # 예전 호출 모양(5인자) 유지 — 주입·테스트 호환
        else:
            snapshot = _build_snapshot(db_path, user_id=uid)
        with _STATUS_LOCK:  # 만드는 사이 매매·설정이 있었다면 옛 상태를 덮어쓰지 않는다
            stale = generation != _STATUS_GENERATION
        if not stale:
            _store_snapshot(db_path, snapshot, uid)
        return True


def _warm_once(db_path: str | None = None) -> bool:
    """캐시가 비었거나 TTL이 지난 스냅샷을 **최근 접속 유저만** 새로 만들어 둔다. 실패는 삼킨다.

    v2.23: 기본 관리자(1번)만이 아니라 실제로 계좌를 쓰는 유저도 예열한다 — 예전엔 1번만
    데워져 지인 계정은 앱을 열 때마다 Neon 조회·시세·환율을 기다렸다.
    v2.27: 그 대상을 **최근 `STATUS_WARM_ACTIVE_HOURS`(72시간) 안에 접속한 유저**로 줄이고
    주기를 3분으로 늘렸다. 12명 전부를 1분마다 다시 데우면 0.1 vCPU에서 앱 첫 진입과
    CPU가 겹쳐 오히려 느려졌기 때문이다. 같은 종목 시세·환율은 캐시를 타므로 유저가 몇 명
    더 늘어도 한 주기가 크게 길어지지 않고, 남은 유저는 첫 요청에서 한 번만 만들어진다.

    같은 주기로 지인 랭킹도 미리 계산해 둔다 — 사용자가 랭킹 카드를 열 때 시세·DB를
    기다리지 않고 `PAPER_RANK_TTL`(90초) 안의 결과를 바로 받는다.
    """
    try:
        rebuilt = False
        memory_ok: bool | None = None
        for uid in _warm_user_ids(db_path):
            if uid != paper_store.DEFAULT_USER_ID:
                if memory_ok is None:
                    memory_ok = _warm_memory_ok()   # 유저 목록을 도는 동안 한 번만 확인
                if not memory_ok:
                    break
            try:
                if _warm_user_once(db_path, uid):
                    rebuilt = True
            except Exception as exc:  # 한 유저 실패가 다른 유저·랭킹을 막지 않는다
                logger.warning("모의투자 상태 예열 실패(user %s): %s: %s",
                               uid, type(exc).__name__, str(exc)[:160])
        rank = _RANK_CACHE.get("default")
        rank_age = time.time() - float(rank.get("ts") or 0.0) if rank else None
        if rank_age is None or rank_age >= RANK_TTL:
            try:
                leaderboard()
            except Exception as exc:  # 랭킹 예열 실패는 다음 주기에 다시 시도한다
                logger.warning("지인 랭킹 예열 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        return rebuilt
    except Exception as exc:  # 예열 실패는 다음 요청·다음 주기가 다시 시도한다
        logger.warning("모의투자 상태 예열 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        return False


def _warm_recent_activity() -> bool:
    """이 프로세스에 최근(`STATUS_WARM_IDLE_SEC`) 앱 요청이 있었나 — **DB를 보지 않는다**.

    접속 하트비트·인증 요청은 `presence`가 프로세스 메모리(`_TOUCHED`)에 적어 둔다. 그 시각만
    보면 되므로 확인 자체는 DB도 네트워크도 쓰지 않는다. 아무도 앱을 안 보고 있는 동안
    3분마다 상태 스냅샷을 다시 만들면 무료 DB가 잠들 틈이 없다(v2.37) — 그때만 예열을 쉬다가,
    앱이 열려 하트비트가 들어오면 다음 주기부터 다시 돌아간다(앱은 열 때 어차피 한 번 만든다).
    """
    if STATUS_WARM_IDLE_SEC <= 0:
        return True
    try:
        import presence   # 순환 임포트를 피하려고 여기서 읽는다
        last = presence.last_activity()
    except Exception:   # 접속 기록을 못 보면 예전처럼 계속 예열한다
        return True
    return last is not None and (time.time() - float(last)) <= STATUS_WARM_IDLE_SEC


def start_status_warm(delay: float | None = None, interval: float | None = None) -> bool:
    """기동 뒤 상태 스냅샷을 **주기적으로** 미리 채운다 — 앱을 열 때 기다리지 않게.

    기본은 20초 뒤 시작해 `PAPER_STATUS_WARM_INTERVAL`(v2.27부터 180초)마다 한 번. 백그라운드에서
    만들어 두므로 사용자 요청은 캐시를 바로 받는다(가장 오래된 값도 3분 안쪽).
    `PAPER_STATUS_PREWARM=0`이면 시작하지 않는다 — 단위 테스트·로컬 실행용.
    """
    if (os.environ.get("PAPER_STATUS_PREWARM") or "1").strip() in ("0", "false", "False"):
        return False
    if not _status_cache_enabled():
        return False
    wait = STATUS_WARM_DELAY if delay is None else max(0.0, float(delay))
    period = max(5.0, STATUS_WARM_INTERVAL if interval is None else float(interval))

    def _loop() -> None:
        if wait > 0:
            time.sleep(wait)
        while True:
            if _warm_recent_activity():   # 아무도 앱을 안 보는 시간에는 DB를 깨우지 않는다
                _warm_once()
            time.sleep(period)

    threading.Thread(target=_loop, name="paper-status-warm", daemon=True).start()
    return True


def status(db_path: str | None = None, price_fn=None, fx_fn=None,
           limit_trades: int = 40, limit_equity: int = 180, market: str | None = None,
           use_cache: bool | None = None, user_id: int | None = None,
           include_broker: bool | None = None, include_custom_prompt: bool = True,
           refresh: bool = False, _snapshot_override: dict | None = None,
           _account_id: int | None = None, _user: dict | None = None,
           regime_fn=None) -> dict:
    """한 계좌의 상세(보유·체결·수익률) + **그 유저의 두 계좌를 나란히 비교하는 요약**.

    반환: `market`이 지정한 계좌(기본 미국)의 `account`·`positions`·`trades`·`equity_history`와
    함께, `accounts`(US·KR 각각의 총자산·수익률·현금·보유 수·마지막 실행일)와 앱이
    순서대로 그리기 쉬운 `comparison` 목록을 담는다.

    두 계좌의 평가를 **한 번에** 만들어 `STATUS_TTL`(기본 25초) 동안 재사용한다 — 앱이
    미국↔한국 탭을 오갈 때마다 시세·DB를 다시 부르지 않는다. `use_cache=False`면 새로
    계산한다(매매·설정 직후 응답). `cache`·`timings`가 어느 단계가 얼마나 걸렸는지 알려준다.

    `_snapshot_override`는 캐시된 평가를 그대로 응답 모양으로 바꿀 때만 쓴다(`cached_status`) —
    외부 시세·환율을 한 번도 부르지 않는다.
    """
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    scope = account_scope(market)
    user = _user or paper_auth.get_user(uid, db_path) or {
        "id": uid, "nickname": "", "is_admin": uid == paper_store.DEFAULT_USER_ID}
    account_id = int(_account_id) if _account_id is not None else None
    if refresh:
        # 🔄 현재가 새로고침 — 실시간 시세 캐시(12초)까지 비우고 이번 요청에서 새로 받는다.
        try:
            realtime_quotes.clear_cache()
        except Exception as exc:  # 시세 계층 정리 실패는 치명적이지 않다
            logger.warning("현재가 새로고침용 시세 캐시 정리 실패: %s: %s",
                           type(exc).__name__, str(exc)[:120])
        use_cache = False
    if _snapshot_override is not None:
        snapshot, cache_hit, cache_age = _snapshot_override, True, 0.0
    else:
        if use_cache is None:
            use_cache = _status_cache_enabled() and price_fn is None and fx_fn is None
        snapshot, cache_hit, cache_age = _snapshot(
            db_path, price_fn, fx_fn, limit_trades, limit_equity, use_cache=bool(use_cache),
            user_id=uid)

    accounts = snapshot["accounts"]
    rows = snapshot["rows"]
    views = snapshot["views"]
    today = snapshot["today"]
    if account_id is None:
        # 계좌 id는 이미 받은 스냅샷에서 찾는다 — 요청마다 `account_id_for`(계좌 보장 쓰기)를
        # 한 번 더 부르면 원격 DB에서 왕복이 하나 늘어난다(스냅샷이 계좌를 보장한다).
        account_id = next((aid for aid, acc in accounts.items()
                           if acc.get("market_scope") == scope), None)
        if account_id is None:   # 스냅샷에 그 시장이 없으면 예전 경로로
            account_id = paper_store.account_id_for(uid, scope, db_path)
    account = accounts[account_id]
    summary = _summary(account, account["cash_krw"], views[account_id]["stock_value_krw"])
    schedule = [
        {"market": acc["market_scope"], "account_id": aid,
         "label": f"{ACCOUNT_NAMES[acc['market_scope']]} 장 마감 후",
         "at": f"{RUN_AT[acc['market_scope']][0]:02d}:{RUN_AT[acc['market_scope']][1]:02d}",
         "enabled": acc["auto_enabled"],
         "done_today": (acc.get(f"last_run_{acc['market_scope'].lower()}_date") or "") == today}
        for aid, acc in sorted(accounts.items(), key=lambda item: item[1]["market_scope"] != "KR")
    ]
    is_admin = bool(user.get("is_admin"))
    show_broker = is_admin if include_broker is None else bool(include_broker and is_admin)
    # v2.28 — 지금 시장 상태(레짐). 실제 경로에서는 30분 캐시된 지수 판정을 쓰고(없으면 이번에
    # 조회), 시세·환율을 주입한 테스트 경로에서는 캐시만 읽는다(외부 조회 금지).
    if regime_fn is not None:
        regime = regime_fn(scope)
    elif price_fn is None and fx_fn is None:
        regime = market_regime.detect(scope)
    else:
        regime = market_regime.summary(scope)
    auto_today = (auto_strategy_mode(regime)
                  if str(account.get("strategy") or "") == "auto" else None)
    # v2.30 — 실계좌 대비 안전장치: 실행 모드·하루 손실 한도 발동 여부·승인 대기 수.
    # 총자산은 방금 평가한 값(캐시 포함)을 써서 시세를 다시 부르지 않는다.
    try:
        safety_state = paper_store.safety_snapshot(account, summary["total_value_krw"], today,
                                                   account_id, db_path)
        loss_state = safety_state["daily_loss"]
        approval_count = safety_state["pending_approvals"]
    except Exception as exc:  # 안전장치 조회 실패가 상태 화면을 막지 않는다
        logger.warning("안전장치 상태 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        loss_state = {"enabled": False, "limit_pct": 0.0, "triggered": False,
                      "reason": None}
        approval_count = 0
    safety = {
        "execution_mode": paper_store.normalize_execution_mode(account.get("execution_mode")),
        "execution_mode_label": paper_store.EXECUTION_MODE_LABELS.get(
            paper_store.normalize_execution_mode(account.get("execution_mode")),
            paper_store.DEFAULT_EXECUTION_MODE),
        "daily_loss": loss_state,
        "pending_approvals": approval_count,
        "blocked": bool(loss_state.get("triggered")),
        "blocked_reason": loss_state.get("reason"),
    }
    return {
        "market": scope,
        "user": paper_auth.public_user(user),
        "account": {
            **summary,
            "id": account_id,
            "market_scope": scope,
            "markets": scope,
            "label": account_label(scope),
            "strategy": account["strategy"],
            "strategy_label": paper_store.STRATEGY_LABELS.get(account["strategy"],
                                                              account["strategy"]),
            # v2.35 — 자동(장세 맞춤)이면 지금 장세로 오늘 할 동작(모멘텀·대기·저점매수).
            "auto_strategy_mode": auto_today,
            "auto_strategy_mode_label": (AUTO_STRATEGY_LABELS.get(auto_today)
                                         if auto_today else None),
            # 맞춤 AI 전략은 본인(또는 관리자가 보는 대상)에게만 — 공개 응답에는 넣지 않는다.
            "custom_prompt": (account.get("custom_prompt") or "") if include_custom_prompt else None,
            # AI 매수/매도 모드 4분할 + 매수·매도 규칙 2칸(v2.18). 규칙 원문도 본인·관리자에게만.
            "auto_mode": account.get("auto_mode") or paper_store.DEFAULT_AUTO_MODE,
            "auto_mode_label": paper_store.AUTO_MODE_LABELS.get(
                account.get("auto_mode") or paper_store.DEFAULT_AUTO_MODE,
                account.get("auto_mode") or paper_store.DEFAULT_AUTO_MODE),
            "buy_prompt": (account.get("buy_prompt") or "") if include_custom_prompt else None,
            "sell_prompt": (account.get("sell_prompt") or "") if include_custom_prompt else None,
            "auto_enabled": account["auto_enabled"],
            "last_run_date": account.get("last_run_date"),
            "last_run_us_date": account.get("last_run_us_date"),
            "last_run_kr_date": account.get("last_run_kr_date"),
            "realized_pnl_krw": rows[scope]["realized_pnl_krw"],
            "dividend_krw": rows[scope].get("dividend_krw", 0.0),
            # v2.25 — 이 계좌의 매수 체결 실제 체결가 수정 허용 여부(화면이 수정 버튼을 그린다).
            "allow_trade_edit": bool(account.get("allow_trade_edit")),
            # v2.30 — 실행 모드·하루 손실 한도(설정 화면 스위치·입력값).
            "execution_mode": paper_store.normalize_execution_mode(account.get("execution_mode")),
            "execution_mode_label": paper_store.EXECUTION_MODE_LABELS.get(
                paper_store.normalize_execution_mode(account.get("execution_mode")),
                paper_store.DEFAULT_EXECUTION_MODE),
            "daily_loss_limit_pct": paper_store.normalize_daily_loss_limit(
                account.get("daily_loss_limit_pct")),
            "fx_rate": round(snapshot["fx_rate"], 2),
            "fx_source": snapshot["fx"].get("source"),
            "created_at": account.get("created_at"),
            "updated_at": account.get("updated_at"),
        },
        "positions": views[account_id]["positions"],
        "trades": snapshot["trades"][account_id],
        "equity_history": snapshot["equity"][account_id],
        "accounts": rows,
        "comparison": [rows["US"], rows["KR"]],
        # v2.28 — 시장 상태(상승장·중립·하락장)와 하락장 매수 제한값. 웹·앱의 레짐 배지와
        # "왜 현금을 쥐고 있는지" 설명이 이 값 하나로 그려진다.
        "market_regime": regime,
        "safety": safety,
        "auto_schedule": schedule,
        "next_auto": next_auto_info(account),
        "fee_policy": fee_policy(),
        "rules": paper_rules(),
        # 실제 계좌(테스트) 카드 — 어댑터 모드·킬 스위치·한도·키 등록 여부(마스킹).
        # 키 원문은 없다. 캐시된 스냅샷과 별개로 매번 만들지만 조회는 20초 캐시를 탄다.
        "broker": broker_credentials.full_status(db_path) if show_broker else None,
        "as_of": snapshot["as_of"],
        "storage_backend": snapshot["storage_backend"],
        "cache": {"hit": cache_hit, "age_sec": round(cache_age, 1), "ttl_sec": STATUS_TTL},
        "timings": snapshot["timings"],
    }


def cached_status(db_path: str | None = None, market: str | None = None,
                  user_id: int | None = None, include_broker: bool | None = None,
                  include_custom_prompt: bool = True) -> dict | None:
    """**캐시된 평가만으로** 상태 payload를 만든다 — 캐시가 없으면 `None`.

    v2.19: AI 모드·전략만 바꾼 설정 요청(`reset=False`)은 실시간 시세·환율을 다시 부르면
    안 된다(서버 재시작 직후 첫 호출이 수 초 걸리던 원인). 캐시가 있으면 그 스냅샷을 그대로
    응답 모양으로 바꾸고, 없으면 호출부가 `status: null`로 응답해 화면이 낙관적으로 그린다.
    DB 조회(유저·계좌 id)도 스냅샷에 들어 있지 않아 최소한만 한다.
    """
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    scope = account_scope(market)
    with _STATUS_LOCK:
        item = _STATUS_CACHE.get(_cache_key(db_path, uid))
    if not item:
        return None
    snapshot = item.get("snapshot") or {}
    accounts = snapshot.get("accounts") or {}
    account_id = next((aid for aid, acc in accounts.items()
                       if acc.get("market_scope") == scope), None)
    if account_id is None:
        return None
    try:
        return status(db_path=db_path, market=scope, user_id=uid,
                      include_broker=include_broker,
                      include_custom_prompt=include_custom_prompt,
                      _snapshot_override=snapshot, _account_id=account_id,
                      # 설정 저장 같은 '빠른 응답' 경로 — 레짐은 캐시만 읽고 지수 조회를 기다리지 않는다.
                      regime_fn=market_regime.summary)
    except Exception as exc:  # 캐시 모양이 깨졌으면 평소 조회로 돌아간다
        logger.warning("캐시 상태 응답 실패: %s: %s", type(exc).__name__, str(exc)[:120])
        return None


def review(market=None, user_id: int | None = None, db_path: str | None = None,
           limit: int = 500) -> dict:
    """**AI 매매 복기** — 한 계좌의 끝난 거래로 승률·매도 유형·매수 신호별 성과를 센다.

    체결 내역(`paper_trades`)을 최근 `limit`건(기본 500, 최대 2000) 읽어 오래된 것부터
    `paper_review.build_review`에 넘긴다. 표본이 0건이어도 빈 상태를 정상 모양으로 돌려준다.
    """
    scope = account_scope(market)
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    account_id = paper_store.account_id_for(uid, scope, db_path)
    count = max(1, min(int(limit or 500), 2000))
    trades = paper_store.recent_trades(limit=count, db_path=db_path, account_id=account_id)
    trades.reverse()   # recent_trades는 최신이 앞 — 복기는 시간순(오래된 것부터)으로 짝짓는다
    stats = paper_review.build_review(trades)
    account = paper_store.get_account(account_id, db_path)
    return {
        "ok": True,
        "market": scope,
        "label": account_label(scope),
        "user_id": uid,
        "account_id": account_id,
        "strategy": account.get("strategy"),
        "strategy_label": paper_store.STRATEGY_LABELS.get(account.get("strategy"),
                                                          account.get("strategy")),
        "review": stats,
        "as_of": paper_store._now(),
    }


def next_auto_info(account: dict, now: datetime | None = None) -> dict:
    """계좌 하나의 다음 자동 실행 예정(오늘 남은 것 또는 내일 것) — 화면 안내용."""
    if not account.get("auto_enabled"):
        return {"enabled": False, "label": "자동 실행 꺼짐"}
    scope = account_scope(account.get("market_scope") or account.get("markets") or account.get("id"))
    label = ACCOUNT_NAMES[scope]
    current = now or datetime.now(KST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=KST)
    current = current.astimezone(KST)
    hour, minute = RUN_AT[scope]
    today = current.date().isoformat()
    slot = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    start_minutes = hour * 60 + minute
    minutes = current.hour * 60 + current.minute
    # 지금 시각이 이미 지난 실행 시각이고 오늘 아직 안 돌았으면, 다음 일정이 아니라 '곧 실행'이다
    # (서버가 그 시각에 꺼져 있었다가 켜지면 자동 루프가 따라잡아 실행한다).
    # 단 주말(미국은 동부시간 요일)에는 그날 몫이 없고, 허용 지연(`AUTO_MAX_LATE_MIN`)을
    # 넘겼으면 오늘 몫은 건너뛰므로 둘 다 '곧 실행'이 아니다.
    if current >= slot and minutes <= start_minutes + auto_max_late_min() and \
            is_auto_trading_day(scope, slot) and \
            (account.get(f"last_run_{scope.lower()}_date") or "") != today and \
            _AUTO_FAILURES.get((scope, today), 0) < 3:
        return {"enabled": True, "market": scope,
                "at": current.isoformat(timespec="minutes"),
                "label": f"{label} 계좌 · 곧 자동 실행(오늘 몫 따라잡기)"}
    target = slot
    done = (account.get(f"last_run_{scope.lower()}_date") or "") == target.date().isoformat()
    if target <= current or done:
        target += timedelta(days=1)
    # 주말에는 자동 실행이 없으니 안내도 다음 거래일로 넘긴다(최대 한 주).
    for _ in range(7):
        if is_auto_trading_day(scope, target):
            break
        target += timedelta(days=1)
    return {"enabled": True, "market": scope,
            "at": target.isoformat(timespec="minutes"),
            "label": f"{label} 계좌 · {target.strftime('%m/%d %H:%M')} KST"}


# --- 설정 -------------------------------------------------------------------


def configure(account: str | None = None, initial_cash_krw=None, markets=None, strategy=None,
              auto_enabled=None, reset: bool = False, db_path: str | None = None,
              user_id: int | None = None, custom_prompt=None,
              auto_mode=None, buy_prompt=None, sell_prompt=None,
              execution_mode=None, daily_loss_limit_pct=None,
              allow_seed_change: bool = True) -> dict:
    """한 계좌(미국/한국)의 시드머니·전략·AI 모드·매수/매도 규칙 설정. `reset=True`면 그 계좌만 초기화한다.

    v2.19 — `allow_seed_change=False`(일반 유저)면 **시드머니는 못 바꾼다**: 요청한 값이 지금
    시드와 다르면 `ValueError("admin_only_seed")`고, 같은 값이면(구버전 앱이 늘 보내는 값)
    아무것도 바꾸지 않고 넘어간다. 초기화도 그 계좌에 정해진 시드(기본 100만 원, 관리자가
    바꿨으면 그 금액)로만 돌아간다 — 친구끼리 같은 조건으로 겨루게 하려는 규칙이다.

    검증: 시드머니 1만~10억 원, 전략 4종, AI 모드 4분할, 맞춤 전략 1,500자·매수/매도 규칙 각 1,000자.
    `reset=False`에서 시드머니를 줄이면 현금에서 차감한다. 보유 종목에 이미 들어간 돈은
    건드리지 않으므로, 현금보다 큰 폭으로 줄이면 400(`cash_below_zero`)으로 거절한다.
    `custom_prompt`는 그 계좌의 AI 매매 지침(친구끼리 전략 대결)이고, `buy_prompt`/`sell_prompt`는
    그중 **매수 판단·매도 판단에만** 붙는 규칙 두 칸이다 — 비우면 끄고, 원문은 본인·관리자만 본다.

    `auto_mode`는 `both`(매수·매도) | `buy_only` | `sell_only` | `off`이고, `auto_enabled`는
    예전 클라이언트용 하위 호환이다(True→`both`, False→`off`).

    `market`: 설정할 계좌(`US`/`KR`). `markets`는 예전 클라이언트가 보내는 값을 받아만 두고
    무시한다 — 계좌의 시장은 계좌가 정한다(미국 계좌는 미국 종목만 산다).
    """
    scope = account_scope(account)
    uid = int(user_id or paper_store.DEFAULT_USER_ID)
    # 계좌 행을 **연결 1회**로 읽어 id와 현재 설정을 같이 받는다(예전엔 두 번 열었다).
    accounts = paper_store.ensure_accounts(db_path, uid)
    if not accounts:
        raise ValueError("user_not_found")
    current = next((acc for acc in accounts.values() if acc["market_scope"] == scope), None)
    if current is None:
        raise ValueError("market_invalid")
    account_id = int(current["id"])

    seed = None
    if initial_cash_krw is not None:
        seed = _num(initial_cash_krw)
        if seed is None:
            raise ValueError("initial_cash_krw_invalid")
        if seed < paper_store.MIN_INITIAL_CASH_KRW or seed > paper_store.MAX_INITIAL_CASH_KRW:
            raise ValueError("initial_cash_krw_out_of_range")
        if not allow_seed_change:
            # 일반 유저는 시드를 바꿀 수 없다. 지금 값과 같으면(구버전 앱이 늘 싣는 값) 무시한다.
            if abs(seed - float(current["initial_cash_krw"])) > 0.5:
                raise ValueError("admin_only_seed")
            seed = None

    strategy_value = None
    if strategy is not None:
        strategy_value = str(strategy).strip().lower()
        if strategy_value not in paper_store.STRATEGIES:
            raise ValueError("strategy_invalid")

    custom_value = None
    if custom_prompt is not None:
        custom_value = " ".join(str(custom_prompt).split()).strip()
        if len(custom_value) > paper_store.MAX_CUSTOM_PROMPT:
            raise ValueError("custom_prompt_too_long")

    # AI 모드 4분할 — 지정하지 않으면 예전 `auto_enabled`(True→both, False→off)를 따른다.
    mode_value = None
    if auto_mode is not None:
        token = str(auto_mode).strip().lower()
        if token not in paper_store.AUTO_MODES:
            raise ValueError("auto_mode_invalid")
        mode_value = token
    elif auto_enabled is not None:
        mode_value = "both" if auto_enabled else "off"

    # 매수·매도 규칙 두 칸(각 1,000자) — 빈 문자열은 '규칙 없음'(끄기).
    rules: dict[str, str] = {}
    for field, value in (("buy_prompt", buy_prompt), ("sell_prompt", sell_prompt)):
        if value is None:
            continue
        cleaned = " ".join(str(value).split()).strip()
        if len(cleaned) > paper_store.MAX_AI_RULE_PROMPT:
            raise ValueError(f"{field}_too_long")
        rules[field] = cleaned

    # 실행 모드(완전 자동 / Top 3 추천 승인) · 하루 최대 손실 한도(%).
    exec_value = None
    if execution_mode is not None:
        token = str(execution_mode).strip().lower().replace("-", "_")
        aliases = {"auto": "auto", "자동": "auto", "완전자동": "auto",
                   "top3_approval": "top3_approval", "top3": "top3_approval",
                   "approval": "top3_approval", "승인": "top3_approval"}
        if token not in aliases:
            raise ValueError("execution_mode_invalid")
        exec_value = aliases[token]
    loss_value = None
    if daily_loss_limit_pct is not None:
        limit = _num(daily_loss_limit_pct)
        if limit is None or limit < 0 or limit > paper_store.MAX_DAILY_LOSS_LIMIT_PCT:
            raise ValueError("daily_loss_limit_invalid")
        loss_value = round(limit, 2)

    if reset:
        # 초기화는 매매 실행과 겹치면 안 된다. 겹치면 리셋이 끼어든 뒤 진행 중이던 실행이
        # 포지션·체결·스냅샷을 다시 써서 "현금만 초기값인" 반쪽 계좌가 남는다(F5).
        # 실행 락을 잡고(끝날 때까지 대기) 초기화한 뒤 놓는다.
        if not _RUN_LOCK.acquire(timeout=_RESET_LOCK_WAIT_SEC):
            raise ValueError("run_in_progress")
        try:
            updated = paper_store.reset(db_path, initial_cash_krw=seed, account_id=account_id)
            patch: dict = {}
            if strategy_value:
                patch["strategy"] = strategy_value
            if mode_value:
                patch["auto_mode"] = mode_value
                patch["auto_enabled"] = 0 if mode_value == "off" else 1
            elif auto_enabled is not None:
                patch["auto_enabled"] = 1 if auto_enabled else 0
            if custom_value is not None:
                patch["custom_prompt"] = custom_value
            if exec_value is not None:
                patch["execution_mode"] = exec_value
            if loss_value is not None:
                patch["daily_loss_limit_pct"] = loss_value
            patch.update(rules)
            if patch:
                updated = paper_store.update_account(patch, db_path, account_id)
            invalidate_status_cache(db_path)  # 초기화 직후 탭은 초기 상태를 보여야 한다
        finally:
            _RUN_LOCK.release()
        return {"ok": True, "reset": True, "market": scope, "account": updated}

    patch = {}
    if seed is not None and abs(seed - current["initial_cash_krw"]) > 0.5:
        delta = seed - current["initial_cash_krw"]
        new_cash = float(current["cash_krw"]) + delta
        if new_cash < 0:
            raise ValueError("cash_below_zero")
        patch["initial_cash_krw"] = seed
        patch["cash_krw"] = round(new_cash, 2)
    if strategy_value:
        patch["strategy"] = strategy_value
    if mode_value:
        patch["auto_mode"] = mode_value
        patch["auto_enabled"] = 0 if mode_value == "off" else 1
    elif auto_enabled is not None:
        patch["auto_enabled"] = 1 if auto_enabled else 0
    if custom_value is not None:
        patch["custom_prompt"] = custom_value
    if exec_value is not None:
        patch["execution_mode"] = exec_value
    if loss_value is not None:
        patch["daily_loss_limit_pct"] = loss_value
    patch.update(rules)
    updated = paper_store.update_account(patch, db_path, account_id) if patch else current
    # 단순 설정 변경은 **캐시된 평가를 그대로 쓰고 계좌 값만 갈아 끼운다** — 실시간 시세 재조회·
    # 랭킹 재계산 없이 0.1초 안에 응답한다(v2.19). 캐시가 없으면 **다른 캐시까지 버리지 않는다**:
    # 다음 status 조회가 새로 만들면 되고, 이 응답은 DB 값(account)만으로 화면을 맞춘다.
    quick = _patch_cached_account(db_path, uid, updated)
    return {"ok": True, "reset": False, "market": scope, "account": updated,
            "quick": quick, "auto_mode": updated.get("auto_mode")}


# --- 관리자 시드 관리 (v2.19) -------------------------------------------------


def admin_set_seed(user_id: int, market: str = "US", seed_krw=None, reset: bool = False,
                   db_path: str | None = None) -> dict:
    """🛠️ 관리자 — 한 지인 계좌의 시작 시드(기준 원금)를 정한다.

    `reset=False`(기본)면 보유 종목은 그대로 두고 기준 원금과 현금을 차액만큼 맞춘다
    (현금이 모자라면 `cash_below_zero`). `reset=True`면 그 계좌의 보유·체결을 지우고
    새 시드로 다시 시작한다. 일반 유저의 설정 API(`configure`)와 같은 검증·기록을 쓴다.
    """
    scope = account_scope(market)
    if seed_krw is None:
        raise ValueError("initial_cash_krw_invalid")
    out = configure(account=scope, initial_cash_krw=seed_krw, reset=bool(reset),
                    db_path=db_path, user_id=int(user_id), allow_seed_change=True)
    out["user_id"] = int(user_id)
    out["seed_krw"] = round(float(out["account"]["initial_cash_krw"]), 2)
    out["cash_krw"] = round(float(out["account"]["cash_krw"]), 2)
    logger.info("모의투자 시드 설정(관리자): #%s %s ₩%.0f (초기화=%s)",
                user_id, scope, out["seed_krw"], bool(reset))
    return out


def admin_account_settings(user_id: int, market: str = "KR", allow_min_one_share=None,
                           allow_trade_edit=None,
                           auto_grant_enabled=None, auto_grant_krw=None, auto_grant_day=None,
                           db_path: str | None = None) -> dict:
    """🛠️ 관리자 — 한 계좌의 v2.23·v2.25 설정(소액 1주 보정 · 월 정기 자동 시드 · 체결가 수정)을 바꾼다.

    - `allow_min_one_share`: 배정액이 1주 값보다 작아도(현금 충분·비중 50% 이하) 1주를 사는 옵션.
      한국 계좌에서만 켤 수 있다(미국은 소수점 매수라 1주 보정이 필요 없다 → `min_one_share_kr_only`).
    - `allow_trade_edit`: 그 계좌의 매수 체결 **실제 체결가 수정**(`POST /api/paper/trade/edit-price`)을
      허용한다. 기본은 꺼짐이고 미국·한국 계좌 모두 켤 수 있다.
    - `auto_grant_enabled` / `auto_grant_krw` / `auto_grant_day`: 월 정기 자동 시드. 켜려면 금액이
      `MIN_GRANT_KRW` 이상이어야 하고, 지급일은 1~28일이다(달력에 없는 29~31일은 받지 않는다).
    바꾼 값만 갱신하고, 갱신된 계좌를 돌려준다. 검증 실패는 `ValueError`(API가 400으로 옮긴다).
    """
    scope = account_scope(market)
    uid = int(user_id)
    accounts = paper_store.ensure_accounts(db_path, uid)
    if not accounts:
        raise ValueError("user_not_found")
    current = next((acc for acc in accounts.values() if acc["market_scope"] == scope), None)
    if current is None:
        raise ValueError("market_invalid")

    patch: dict = {}
    if allow_min_one_share is not None:
        enabled = bool(allow_min_one_share)
        if enabled and scope != "KR":
            raise ValueError("min_one_share_kr_only")
        patch["allow_min_one_share"] = enabled
    if allow_trade_edit is not None:
        patch["allow_trade_edit"] = bool(allow_trade_edit)

    amount = float(current.get("auto_grant_krw") or 0.0)
    if auto_grant_krw is not None:
        value = _num(auto_grant_krw)
        if value is None or value < paper_store.MIN_GRANT_KRW or value > paper_store.MAX_GRANT_KRW:
            raise ValueError("auto_grant_amount_out_of_range")
        amount = round(value, 2)
        patch["auto_grant_krw"] = amount
    if auto_grant_day is not None:
        day = _num(auto_grant_day)
        if day is None or int(day) != day or not (paper_store.MIN_AUTO_GRANT_DAY
                                                  <= int(day) <= paper_store.MAX_AUTO_GRANT_DAY):
            raise ValueError("auto_grant_day_out_of_range")
        patch["auto_grant_day"] = int(day)
    if auto_grant_enabled is not None:
        enabled = bool(auto_grant_enabled)
        if enabled and amount < paper_store.MIN_GRANT_KRW:
            raise ValueError("auto_grant_amount_invalid")
        patch["auto_grant_enabled"] = enabled
        # 이번 달 지급일이 **이미 지났는데** 지금 켰다면, 이번 달 몫은 주지 않고 다음 달부터 준다
        # (설정을 켜기 전 날짜의 지급을 소급하지 않는다). 지급일이 아직 안 왔으면 이번 달에 준다.
        if enabled and not current.get("auto_grant_enabled"):
            today = history_store.kst_now().astimezone(KST)
            grant_day = paper_store.normalize_auto_grant_day(patch.get("auto_grant_day",
                                                                      current.get("auto_grant_day")))
            if today.day >= grant_day:
                patch["last_auto_grant_ym"] = today.strftime("%Y-%m")

    updated = paper_store.update_account(patch, db_path, int(current["id"])) if patch else current
    if patch:
        invalidate_status_cache(db_path)
    logger.info("모의투자 계좌 설정 변경(관리자): #%s %s %s", uid, scope, patch)
    return {"ok": True, "user_id": uid, "market": scope, "account": updated,
            "settings": {
                "allow_min_one_share": bool(updated.get("allow_min_one_share")),
                "allow_trade_edit": bool(updated.get("allow_trade_edit")),
                "auto_grant_enabled": bool(updated.get("auto_grant_enabled")),
                "auto_grant_krw": float(updated.get("auto_grant_krw") or 0.0),
                "auto_grant_day": int(updated.get("auto_grant_day") or 1),
                "last_auto_grant_ym": updated.get("last_auto_grant_ym"),
            }}


def admin_users(db_path: str | None = None, fresh: bool = False,
                price_fn=None, fx_fn=None) -> dict:
    """🛠️ 관리자 페이지 — 가입한 모든 유저와 두 계좌의 현금·기준 시드·총자산·AI 모드.

    숫자는 🏆 랭킹과 **같은 평가**( 같은 시세·환율, 90초 캐시)를 써서 두 화면이 어긋나지 않는다.
    거기에 관리자용 설정(전략·AI 모드·맞춤 규칙 길이·마지막 자동 실행 날짜)을 계좌별로 덧붙인다.
    맞춤 전략·규칙 **원문은 여기에 담지 않는다** — 필요하면 관리자가 그 계좌의 status를 열어 본다.
    """
    board = leaderboard(db_path=db_path, fresh=fresh, price_fn=price_fn, fx_fn=fx_fn)
    bulk = paper_store.accounts_bulk(db_path, include_users=True)
    users = bulk.get("users") or paper_auth.list_users(db_path)
    meta = {int(user["id"]): user for user in users if user.get("id") is not None}
    accounts: dict[int, dict] = {}
    for per_user in (bulk.get("accounts") or {}).values():
        accounts.update(per_user)
    rows: list[dict] = []
    for row in board.get("rows") or []:
        uid = int(row["user_id"])
        user = meta.get(uid) or {}
        per: dict[str, dict] = {}
        for scope in ACCOUNT_ORDER:
            item = row.get(scope.lower())
            if not item:
                continue
            account = accounts.get(item.get("account_id")) or {}
            mode = account.get("auto_mode") or paper_store.DEFAULT_AUTO_MODE
            per[scope] = {
                **item,
                "auto_mode": mode,
                "auto_mode_label": paper_store.AUTO_MODE_LABELS.get(mode, mode),
                "strategy": account.get("strategy"),
                "strategy_label": paper_store.STRATEGY_LABELS.get(account.get("strategy")),
                "has_custom_prompt": bool((account.get("custom_prompt") or "").strip()),
                "custom_prompt_len": len(account.get("custom_prompt") or ""),
                "has_buy_prompt": bool((account.get("buy_prompt") or "").strip()),
                "has_sell_prompt": bool((account.get("sell_prompt") or "").strip()),
                "last_run_date": account.get("last_run_date"),
                "created_at": account.get("created_at"),
                # v2.23 — 계정별 소액 1주 보정 · 월 정기 자동 시드 설정(관리자 화면 토글).
                "allow_min_one_share": bool(account.get("allow_min_one_share")),
                # v2.25 — 그 계좌의 매수 체결가 수정 허용(관리자 화면 토글).
                "allow_trade_edit": bool(account.get("allow_trade_edit")),
                "auto_grant_enabled": bool(account.get("auto_grant_enabled")),
                "auto_grant_krw": float(account.get("auto_grant_krw") or 0.0),
                "auto_grant_day": int(account.get("auto_grant_day") or 1),
                "last_auto_grant_ym": account.get("last_auto_grant_ym"),
            }
        rows.append({
            "user_id": uid,
            "nickname": row.get("nickname") or user.get("nickname") or "",
            "is_admin": bool(row.get("is_admin")),
            "created_at": user.get("created_at"),
            "last_login_at": user.get("last_login_at"),
            "ai_mode": row.get("ai_mode"),
            "ai_mode_label": row.get("ai_mode_label"),
            "total_value_krw": row.get("total_value_krw"),
            "total_pnl_krw": row.get("total_pnl_krw"),
            "total_return_pct": row.get("total_return_pct"),
            "positions_count": row.get("positions_count"),
            "us": per.get("US"),
            "kr": per.get("KR"),
        })
    return {
        "ok": True,
        "users": rows,
        "count": len(rows),
        "fixed_seed_krw": paper_store.FIXED_SEED_KRW,
        "fx_rate": board.get("fx_rate"),
        "fx_source": board.get("fx_source"),
        "as_of": board.get("as_of") or paper_store._now(),
        "storage_backend": board.get("storage_backend"),
        "cache": board.get("cache"),
    }


# --- 자동 실행 ---------------------------------------------------------------


def auto_max_late_min() -> int:
    """자동 실행 허용 지연(분) — `PAPER_AUTO_MAX_LATE_MIN`이 있으면 그 값, 없으면 기본 120분."""
    raw = (os.environ.get("PAPER_AUTO_MAX_LATE_MIN") or "").strip()
    if raw:
        try:
            value = int(float(raw))
        except ValueError:
            return AUTO_MAX_LATE_MIN
        if value >= 0:
            return value
    return AUTO_MAX_LATE_MIN


def is_auto_trading_day(market: str, now: datetime | None = None) -> bool:
    """그 시장의 자동 매매를 오늘 돌릴 날인가 — 주말·증시 휴장일에는 자동 스케줄러를 건너뛴다.

    - `KR`: KST 기준 월~금이면서 **한국거래소 휴장일이 아닌 날**. 휴장일은 공휴일·대체공휴일
      뿐 아니라 근로자의 날(5/1)·전국동시지방선거(2026-06-03)·연말 휴장(12/31)처럼 증시만
      쉬는 날을 포함한다(`market_calendar`).
    - `US`: **미국 동부시간** 기준 월~금이면서 **NYSE/NASDAQ 휴장일이 아닌 날**(성금요일 포함).
      KST와 요일이 어긋나므로 KST 토요일 06:20은 미국 금요일 장 마감(ET 금 16:20)이라
      실행하고(`True`), KST 일요일 06:20(ET 토요일)·KST 월요일 06:20(ET 일요일)은 건너뛴다.
      ET 금요일이 휴장(추수감사절 다음 날이 아닌 성금요일 등)이면 그 KST 토요일 몫도 건너뛴다.

    수동 실행(`trigger="manual"`·`force=True`)은 이 함수를 보지 않고 언제나 돈다 —
    여기서는 자동 스케줄러(`auto_due_markets`·`auto_due_accounts`)만 막는다.

    스케줄러는 `now`가 아니라 **그날의 자동 실행 시각**(예: 미국 06:20)을 넣어 부른다.
    그래야 KST 월요일 낮(ET 월요일 새벽·장 닫힘)처럼, 전날 밀린 미국 몫을 장이
    닫힌 시각에 뒤늦게 사는 일이 없다 — 그날 몫은 그날 실행 시각의 요일·날짜로 정한다.
    모르는 시장 값은 기존 동작을 지키려고 막지 않는다(`True`).
    """
    current = now or datetime.now(KST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=KST)
    scope = str(market or "").strip().upper()
    if scope == "KR":
        day = current.astimezone(KST).date()
        return day.weekday() < 5 and not market_calendar.is_market_holiday("KR", day)
    if scope == "US":
        day = current.astimezone(US_EASTERN).date()
        return day.weekday() < 5 and not market_calendar.is_market_holiday("US", day)
    return True


def auto_window_markets(now: datetime | None = None) -> list[str]:
    """지금 자동 실행 시간창(예정 시각 ~ +허용 지연) 안에 있는 시장 — **DB를 보지 않는** 시간 계산.

    v2.37 — 무료 DB를 5분마다 깨우지 않기 위해 만든 가드의 기준이다. 이 함수가 빈 목록이면
    오늘 그 시장 몫은 이미 지났거나 아직 오지 않은 것이라, 계좌·유저 표를 읽을 이유가 없다.
    거래일 판정(`is_auto_trading_day`)도 메모리 달력만 본다.
    """
    current = now or datetime.now(KST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=KST)
    current = current.astimezone(KST)
    minutes = current.hour * 60 + current.minute
    out: list[str] = []
    for market in ACCOUNT_ORDER:
        hour, minute = RUN_AT[market]
        start_minutes = hour * 60 + minute
        if minutes < start_minutes:          # 아직 실행 시각 전
            continue
        if minutes > start_minutes + auto_max_late_min():   # 너무 늦게 깨어남
            continue
        # 그날의 자동 실행 시각이 주말·휴장일이면 그날은 건너뛴다(미국은 동부시간 요일로 본다).
        if not is_auto_trading_day(market, current.replace(hour=hour, minute=minute,
                                                          second=0, microsecond=0)):
            continue
        out.append(market)
    return out


def auto_due_markets(now: datetime | None = None) -> list[str]:
    """지금 자동 실행해야 할 시장 계좌 목록(계좌별 설정·시각·오늘 실행 여부).

    계좌별로 따로 본다: 미국 계좌가 오늘 돌았어도 한국 계좌가 아직이면 `KR`은 여기에 들어온다.
    시각·거래일 판정은 `auto_window_markets`(DB 없음)가 먼저 하고, 창 안일 때만 계좌를 읽는다.
    """
    current = now or datetime.now(KST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=KST)
    current = current.astimezone(KST)
    today = current.date().isoformat()
    due: list[str] = []
    for market in auto_window_markets(current):
        if _AUTO_FAILURES.get((market, today), 0) >= 3:
            continue
        try:
            account = paper_store.get_account(account_id_of(market))
        except Exception as exc:  # 저장소 장애 — 루프는 계속 돈다
            logger.warning("모의투자 자동 실행 판단 실패(%s): %s", market, type(exc).__name__)
            continue
        if not account.get("auto_enabled"):
            continue
        if (account.get(f"last_run_{market.lower()}_date") or "") == today:
            continue
        due.append(market)
    return due


def auto_due_accounts(now: datetime | None = None,
                      include_admin: bool = False) -> list[tuple[int, str]]:
    """지금 자동 실행해야 할 `(user_id, 시장)` 목록 — 가입한 모든 유저의 계좌를 순서대로.

    `include_admin=False`면 기본 관리자(user 1)는 빼고 본다(`_auto_tick`이 기존
    `auto_due_markets()` 결과와 합친다 — 기존 동작·테스트를 그대로 두기 위해서다).

    v2.37 — 시간창(`auto_window_markets`)에 걸린 시장이 없으면 **유저 목록도 계좌도 읽지 않고**
    빈 목록을 돌려준다. 전에는 유저마다 `ensure_accounts`를 먼저 부르고 나서 시각을 봤기 때문에,
    하루 20시간(장 시간창 밖)에도 5분마다 유저·계좌 표를 깨웠다.
    """
    current = now or datetime.now(KST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=KST)
    current = current.astimezone(KST)
    today = current.date().isoformat()
    windows = auto_window_markets(current)
    if not windows:
        return []          # 오늘 몫이 지났거나 아직 안 왔다 — DB를 깨울 이유가 없다
    due: list[tuple[int, str]] = []
    try:
        users = paper_auth.list_users()
    except Exception as exc:  # 사용자 테이블 장애 — 관리자 계좌만 돈다
        logger.warning("모의투자 유저 목록 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        users = []
    user_ids = [int(user["id"]) for user in users]
    if include_admin and paper_store.DEFAULT_USER_ID not in user_ids:
        user_ids.insert(0, paper_store.DEFAULT_USER_ID)
    for uid in user_ids:
        if not include_admin and uid == paper_store.DEFAULT_USER_ID:
            continue
        try:
            accounts = paper_store.ensure_accounts(user_id=uid)
        except Exception as exc:  # 저장소 장애 — 다음 유저로
            logger.warning("모의투자 자동 실행 계좌 조회 실패(user %s): %s: %s",
                           uid, type(exc).__name__, str(exc)[:160])
            continue
        by_market = {acc["market_scope"]: acc for acc in accounts.values()}
        for market in windows:          # 창에 걸린 시장만 본다(나머지는 어차피 건너뛰다)
            if _AUTO_FAILURES.get(_failure_key(uid, market, today), 0) >= 3:
                continue
            account = by_market.get(market)
            if not account or not account.get("auto_enabled"):
                continue
            if (account.get(f"last_run_{market.lower()}_date") or "") == today:
                continue
            due.append((uid, market))
    return due


def _failure_key(user_id: int, market: str, today: str | None = None) -> tuple:
    """자동 실행 실패 카운터 키 — 관리자는 예전 키(`(시장, 날짜)`)를 그대로 쓴다."""
    day = today or paper_store.kst_today_str()
    if int(user_id) == paper_store.DEFAULT_USER_ID:
        return (market, day)
    return (f"u{int(user_id)}", market, day)


def _is_hold_run(result: dict | None) -> bool:
    """자동 실행 결과가 **진짜 관망 판단**인가 — 아니면 관망 푸시를 보내지 않는다.

    - `off`·오늘 이미 실행·실계좌 모드처럼 `skipped`로 끝난 실행은 판단이 없었다 → False
    - AI 응답이 없어 정량 폴백이 아무것도 못 산 경우도 `hold`가 False다(그건 판단이 아니라 실패)
    """
    if not isinstance(result, dict) or not result.get("ok"):
        return False
    if result.get("skipped"):
        return False
    if str(result.get("auto_mode") or "").strip().lower() == "off":
        return False
    if result.get("sells") or result.get("buys"):
        return False
    return bool(result.get("hold"))


# --- 수동 계좌 자산 스냅샷 ----------------------------------------------------

# 수동(AI 끄기) 계좌의 하루 한 번 스냅샷 — 같은 프로세스에서 이미 남긴 `(계좌 id, 날짜)`는
# DB를 다시 보지 않고 건너뛴다. 재기동하면 비지만, 그때는 DB의 오늘 행을 보고 판단한다.
_SNAPSHOTTED: set[tuple[int, str]] = set()
# 시장별 "오늘 몫 끝" 표시 — 한 번 다 돌면 그날은 `accounts_bulk` 조회 자체를 건너뛰다.
# 하나라도 실패하면 표시하지 않아 다음 주기(5분)에 다시 시도한다.
_SNAPSHOT_DONE: dict[str, str] = {}
_SNAPSHOT_LOCK = threading.Lock()


def snapshot_markets(now: datetime | None = None) -> list[str]:
    """지금 수동 계좌 자산 스냅샷을 남길 시장 — 그 시장 장 마감 시각이 지났고 오늘 장이 열린 날.

    `auto_due_markets`와 달리 **늦은 실행 상한(2시간)을 두지 않는다**. 스냅샷은 주문이 아니고
    장 마감 뒤에는 그날 종가가 그대로 남아 있어서, 서버가 늦게 깨어났다고 그날 자산 기록까지
    빠지면 차트 선이 끊긴다. 휴장일·주말은 자동 실행과 같은 기준(`is_auto_trading_day`)으로 건너뛴다.
    """
    current = now or datetime.now(KST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=KST)
    current = current.astimezone(KST)
    minutes = current.hour * 60 + current.minute
    out: list[str] = []
    for market in ACCOUNT_ORDER:
        hour, minute = RUN_AT[market]
        if minutes < hour * 60 + minute:
            continue
        if not is_auto_trading_day(market, current.replace(hour=hour, minute=minute,
                                                          second=0, microsecond=0)):
            continue
        out.append(market)
    return out


def _snapshot_exists(account_id: int, day: str, db_path: str | None = None,
                     positions: list[dict] | None = None) -> bool:
    """그 계좌에 `day` 자산 스냅샷이 이미 있나 — '진짜 스냅샷'만 인정한다.

    계좌를 만들 때 `init_store`·상태 스냅샷이 **시드 시점 행**(현금=총자산·주식 0)을 오늘
    날짜로 하나 넣어 둔다. 그 행을 스냅샷으로 오인하면 오늘 보유 종목 평가액이 빠진 채로
    하루가 끝나므로, 보유 종목이 있는데 주식 평가액이 0인 행은 시드 행으로 보고 다시 쓴다.
    조회 실패는 '없음'으로 보고 남긴다.
    """
    try:
        rows = paper_store.equity_history(2, db_path, account_id)
    except Exception as exc:
        logger.warning("수동 계좌 스냅샷 확인 실패(계좌 %s): %s: %s", account_id,
                       type(exc).__name__, str(exc)[:160])
        return False
    for row in rows:
        if str(row.get("date") or "")[:10] != day:
            continue
        seeded = bool(positions) and abs(float(row.get("stock_value_krw") or 0.0)) < 0.01
        return not seeded       # 시드 행이면 '아직 없음'으로 본다(다시 기록)
    return False


def snapshot_manual_accounts(now: datetime | None = None, db_path: str | None = None,
                             price_fn=None, fx_fn=None) -> list[dict]:
    """AI를 끈(수동) 계좌도 장 마감 뒤 하루 한 번 자산 기록을 남긴다 — `record_equity`만.

    매수·매도 주문, AI 호출, 푸시, `last_run_*_date` 갱신은 **하지 않는다**. 수동 계좌가
    AI 실행 이력·관망 알림에 끼어들면 "오늘 AI가 돌았다"는 표시가 잘못 남기 때문이다.
    하는 일은 세 가지뿐이다: 보유 종목 현재가 한 번 조회(같은 시장 계좌는 한 번에 묶어서),
    현금 + 평가액 계산, `record_equity` 쓰기. 같은 날짜 행은 `record_equity`가 덮어쓰므로
    하루 한 번만 쓰고, 이미 오늘 행이 있으면 시세 조회도 하지 않는다.

    반환은 남긴 기록 목록(관측·테스트용). 계좌 하나가 실패해도 나머지는 그대로 남긴다.
    """
    current = now or datetime.now(KST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=KST)
    current = current.astimezone(KST)
    today = current.date().isoformat()
    # 오늘 몫을 이미 남긴 시장은 계좌·보유 종목을 읽기 전에 뺀다 — 예전에는 `accounts_bulk`를
    # 먼저 부르고 나서 `_SNAPSHOT_DONE`을 봐서, 06:20~24:00 사이 5분마다(하루 200번 넘게)
    # 이미 끝난 날의 계좌 표를 다시 읽었다(v2.37).
    markets = [market for market in snapshot_markets(current)
               if _SNAPSHOT_DONE.get(market) != today]
    if not markets:
        return []
    if not _SNAPSHOT_LOCK.acquire(blocking=False):
        return []          # 다른 스레드가 이미 남기는 중 — 다음 주기(5분)에 하면 된다
    try:
        price_fn = price_fn or default_prices
        fx_fn = fx_fn or get_usd_krw
        try:
            # 계좌·보유 종목을 **연결 1회**로 읽는다 — 원격 DB 왕복도, 계좌를 새로 만드는 쓰기도 없다.
            book = paper_store.accounts_bulk(db_path)
        except Exception as exc:  # 저장소 장애 — 이번 주기는 건너뛴다
            logger.warning("수동 계좌 스냅샷 계좌 조회 실패: %s: %s", type(exc).__name__,
                           str(exc)[:160])
            return []
        accounts_by_user = book.get("accounts") or {}
        positions_by_account = book.get("positions") or {}
        created: list[dict] = []
        for market in markets:
            if _SNAPSHOT_DONE.get(market) == today:   # 오늘 이 시장은 다 확인했다
                continue
            pending: list[tuple[int, dict, list[dict]]] = []
            failed = False
            for uid, user_accounts in accounts_by_user.items():
                account = next((acc for acc in user_accounts.values()
                                if acc.get("market_scope") == market), None)
                if not account:
                    continue
                # AI가 도는 계좌는 실행기(_run_locked)가 체결 뒤 스냅샷을 남긴다 — 여기서 또 쓰지 않는다.
                if paper_store.normalize_auto_mode(account.get("auto_mode"),
                                                   account.get("auto_enabled")) != "off":
                    continue
                aid = int(account["id"])
                if (aid, today) in _SNAPSHOTTED:
                    continue
                positions = positions_by_account.get(aid) or []
                if _snapshot_exists(aid, today, db_path, positions):
                    _SNAPSHOTTED.add((aid, today))
                    continue
                pending.append((int(uid), account, positions))
            if not pending:
                _SNAPSHOT_DONE[market] = today
                continue
            # 같은 시장의 여러 수동 계좌가 같은 종목을 들고 있어도 시세는 한 번만 부른다.
            symbols = sorted({position["ticker"] for _, _, rows in pending for position in rows})
            prices: dict = {}
            sources: dict = {}
            if symbols:
                try:
                    prices, sources = price_fn(symbols)
                except Exception as exc:  # 시세 장애 → 원가 평가(실행기와 같은 폴백)
                    logger.warning("수동 계좌 스냅샷 시세 실패(%s): %s: %s", market,
                                   type(exc).__name__, str(exc)[:160])
                    prices, sources = {}, {}
            fx = {"rate": DEFAULT_USD_KRW, "source": "fixed_fallback"}
            if market == "US":
                try:
                    fx = fx_fn() or fx
                except Exception as exc:
                    logger.warning("수동 계좌 스냅샷 환율 실패: %s: %s", type(exc).__name__,
                                   str(exc)[:160])
            fx_rate = float(fx.get("rate") or DEFAULT_USD_KRW)
            if len(_SNAPSHOTTED) > 512:   # 날짜가 바뀌며 쌓인 예전 키 정리
                _SNAPSHOTTED.clear()
            for uid, account, positions in pending:
                aid = int(account["id"])
                try:
                    views = _valuation(positions, prices or {}, sources or {}, fx_rate)
                    cash = float(account["cash_krw"])
                    summary = _summary(account, cash, views["stock_value_krw"])
                    row = paper_store.record_equity(today, summary["total_value_krw"], cash,
                                                    views["stock_value_krw"],
                                                    summary["total_return_pct"], db_path, aid)
                except Exception as exc:  # 계좌 하나 실패가 나머지를 막지 않는다
                    logger.warning("수동 계좌 자산 스냅샷 실패(user %s, %s): %s: %s", uid, market,
                                   type(exc).__name__, str(exc)[:160])
                    failed = True
                    continue
                _SNAPSHOTTED.add((aid, today))
                created.append({"user_id": uid, "account_id": aid, "market": market,
                                "date": today, "total_value_krw": row["total_value_krw"],
                                "cash_krw": row["cash_krw"],
                                "stock_value_krw": row["stock_value_krw"],
                                "return_pct": row["return_pct"],
                                "positions_count": len(positions)})
            if not failed:
                _SNAPSHOT_DONE[market] = today   # 다음 주기부터는 이 시장을 다시 보지 않는다
        if created:
            invalidate_status_cache(db_path)   # 수익률 차트(equity_history)가 든 상태 캐시
        return created
    finally:
        _SNAPSHOT_LOCK.release()


def _grant_check_due(stamp: float | None = None) -> bool:
    """월 정기 자동 시드 점검을 지금 해도 되나 — `AUTO_GRANT_CHECK_SEC`(기본 1시간)에 한 번.

    지급 자체는 계좌별로 그 달 한 번뿐(`last_auto_grant_ym`)이라, 5분마다 전 계좌를 훑는 것은
    무료 DB에 `하루 288번` 쓸데없는 SELECT를 던지는 일이었다(v2.37). 첫 호출은 언제나 통과하므로
    서버가 막 깨어나도 망설이지 않고 한 번 본다.
    """
    now_ts = time.time() if stamp is None else float(stamp)
    with _GRANT_LOCK:
        last = float(_GRANT_CHECK.get("ts") or 0.0)
        if last and now_ts - last < AUTO_GRANT_CHECK_SEC:
            return False
        _GRANT_CHECK["ts"] = now_ts
    return True


def _auto_tick(ai_call=None, now: datetime | None = None, hold_fn=None) -> dict | None:
    """하루 1회씩 밀린 계좌를 **순서대로** 실행한다.

    같은 실행 안에서 같은 `(시장, 전략)`의 스크리너 후보는 한 번만 수집해 모든 유저가 나눠 쓴다
    (`default_candidates`는 S&P 500·코스피 200을 훑는 무거운 작업이라 유저마다 다시 돌리면
    시간·메모리가 배로 든다). 계좌 사이마다 메모리 여유를 확인하고, 부족하면 남은 계좌는
    다음 주기(5분 뒤)로 미룬다.
    """
    current = now or datetime.now(KST)
    if current.tzinfo is None:
        current = current.replace(tzinfo=KST)
    current = current.astimezone(KST)
    # 💰 보유 종목 세후 배당금 자동 입금 — 계좌 점검은 시간당 한 번, 종목 조회는 6시간 캐시다.
    # 오늘 매매할 계좌가 없어도(=due가 비어도) 배당은 들어가야 하므로 틱 맨 앞에서 확인한다.
    # 조회·입금 실패는 이번 주기 매매를 막지 않는다.
    try:
        dividend = paper_dividends.process_all(now=current)
        if dividend.get("paid"):
            AUTO_STATE["last_dividend"] = {"at": paper_store._now(),
                                          "count": len(dividend["paid"]),
                                          "net_krw": dividend.get("net_krw"),
                                          "items": dividend["paid"][:10]}
            invalidate_status_cache()
    except Exception:  # 배당 점검 실패는 매매 루프를 죽이지 않는다
        logger.exception("배당금 자동 입금 확인 실패")

    # 💰 월 정기 자동 시드 — 지급은 한 달에 한 번이므로 `AUTO_GRANT_CHECK_SEC`(기본 1시간)에 한 번만
    # 계좌 표를 본다. 5분마다 전 계좌를 SELECT하던 것을 줄인 것이고, 서버가 지급일을 놓치고 있어도
    # 장시간 돌아오면 첫 tick(`ts=0`) 또는 다음 한 시간 안에 보충한다.
    if _grant_check_due():
        try:
            granted = paper_store.run_auto_grants(now=current)
            if granted:
                AUTO_STATE["last_auto_grant"] = {"at": paper_store._now(), "grants": granted}
                invalidate_status_cache()
        except Exception:  # 지급 실패가 이번 주기 자동 매매를 막지 않는다
            logger.exception("월 정기 자동 시드 지급 실패")

    # 📈 수동(AI 끄기) 계좌도 장 마감 뒤 하루 한 번 자산 기록 — 매매·AI·알림 없이 스냅샷만.
    # 오늘 매매할 계좌가 없어도(=due가 비어도) 남아야 하므로 틱 앞에서 확인한다.
    try:
        snapshots = snapshot_manual_accounts(now=current)
        if snapshots:
            # 헬스 응답은 누구나 볼 수 있으므로 닉네임·계좌 id 없이 숫자만 남긴다.
            AUTO_STATE["last_manual_snapshot"] = {
                "at": paper_store._now(),
                "count": len(snapshots),
                "items": [{"market": item["market"], "date": item["date"],
                           "total_value_krw": item["total_value_krw"],
                           "positions_count": item["positions_count"]}
                          for item in snapshots[:5]]}
            logger.info("수동 계좌 자산 스냅샷 %d건 기록", len(snapshots))
    except Exception:  # 스냅샷 실패가 자동 매매 루프를 막지 않는다
        logger.exception("수동 계좌 자산 스냅샷 실패")

    legacy_due = [(paper_store.DEFAULT_USER_ID, market) for market in auto_due_markets(now=current)]
    due = legacy_due + [pair for pair in auto_due_accounts(now=current) if pair not in legacy_due]
    AUTO_STATE["last_check"] = paper_store._now()
    if not due:
        return None

    candidate_cache: dict[tuple[str, str], list[dict]] = {}

    def memo_candidates(market: str, criteria: str) -> list[dict]:
        key = (str(market), str(criteria))
        if key not in candidate_cache:
            candidate_cache[key] = default_candidates(market, criteria) or []
        return candidate_cache[key]

    def memo_dip_candidates(market: str, criteria: str) -> list[dict]:
        """하락장 저점매수 후보도 한 주기 안에서 한 번만 거른다(스크리너 스냅샷 공유)."""
        key = ("dip", str(market), str(criteria))
        if key not in candidate_cache:
            candidate_cache[key] = dip_candidates(market, criteria) or []
        return candidate_cache[key]

    results: list[dict] = []
    for index, (uid, market) in enumerate(due):
        if index and not memory_guard.headroom(need_mb=32, wait=5.0):
            AUTO_STATE["last_error"] = {"user_id": uid, "market": market,
                                        "at": paper_store._now(), "type": "MemoryGuard",
                                        "message": "메모리 여유 부족 — 남은 계좌는 다음 주기로 미룸"}
            logger.warning("모의투자 자동 실행: 메모리 여유 부족 — 남은 %d개 계좌를 다음 주기로 미룸",
                           len(due) - index)
            break
        try:
            result = run(market=market, force=False, trigger="auto", ai_call=ai_call,
                         candidate_fn=memo_candidates, dip_fn=memo_dip_candidates,
                         user_id=uid,
                         # 자동 실행도 지수 추세를 실제로 본다 — 후보 함수를 주입했다고 레짐을
                         # 중립으로 두면 하락장 방어·저점매수가 자동 매매에서 통째로 빠진다.
                         regime_fn=market_regime.detect)
            results.append(result)
            # 🤖 관망 알림 — AI가 시장을 보고도 사고팔지 않았을 때만, 짧은 사유와 함께 1건 보낸다.
            if _is_hold_run(result):
                notify = hold_fn or fcm.notify_hold
                try:
                    result["push_hold"] = notify(
                        market=result.get("market") or market,
                        reason=result.get("hold_reason") or "", user_id=uid)
                except Exception as exc:  # 알림 실패가 매매·기록을 막지 않는다
                    logger.warning("관망 푸시 생략(%s: %s)", type(exc).__name__, str(exc)[:200])
                    result["push_hold"] = {"sent": 0, "failed": 0, "error": "push_failed"}
            AUTO_STATE["last_run"] = {"user_id": uid, "market": market,
                                      "label": account_label(market),
                                      "at": paper_store._now(),
                                      "summary": result.get("summary"),
                                      "buys": len(result.get("buys") or []),
                                      "sells": len(result.get("sells") or [])}
            AUTO_STATE["last_error"] = None
        except Exception as exc:
            today = paper_store.kst_today_str()
            key = _failure_key(uid, market, today)
            _AUTO_FAILURES[key] = _AUTO_FAILURES.get(key, 0) + 1
            AUTO_STATE["last_error"] = {"user_id": uid, "market": market,
                                        "at": paper_store._now(), "type": type(exc).__name__,
                                        "message": str(exc)[:300]}
            logger.exception("모의투자 자동 실행 실패(user %s, %s, %d/3)", uid, market,
                             _AUTO_FAILURES[key])
    if len(results) <= 1:
        return results[0] if results else None
    return {"ok": True, "runs": results, "ran_at": paper_store._now()}


def _auto_loop(ai_call=None) -> None:
    if _AUTO_STOP.wait(AUTO_START_GRACE_SEC):
        return
    while not _AUTO_STOP.is_set():
        try:
            _auto_tick(ai_call)
        except Exception:  # 루프는 절대 죽지 않는다
            logger.exception("모의투자 자동 루프 오류")
        if _AUTO_STOP.wait(AUTO_INTERVAL_SEC):
            return


def start_auto(ai_call=None) -> bool:
    """자동 실행 루프 시작(이미 돌고 있으면 아무 것도 하지 않는다). `PAPER_AUTO=0`이면 끔."""
    global _AUTO_THREAD
    if (os.environ.get("PAPER_AUTO") or "1").strip() in ("0", "false", "False"):
        return False
    with _FX_LOCK:  # 다른 락 하나로 스레드 생성만 직렬화(단순화)
        if _AUTO_THREAD and _AUTO_THREAD.is_alive():
            return False
        _AUTO_STOP.clear()
        _AUTO_THREAD = threading.Thread(target=_auto_loop, args=(ai_call,), name="paper-auto",
                                        daemon=True)
        _AUTO_THREAD.start()
        AUTO_STATE["started"] = True
        logger.info("모의투자 자동 실행 루프 시작(한국 %02d:%02d · 미국 %02d:%02d KST)",
                    *KR_RUN_AT, *US_RUN_AT)
        return True


def stop_auto() -> None:
    _AUTO_STOP.set()
    AUTO_STATE["started"] = False


def auto_status() -> dict:
    return {
        "enabled": (os.environ.get("PAPER_AUTO") or "1").strip() not in ("0", "false", "False"),
        "running": bool(_AUTO_THREAD and _AUTO_THREAD.is_alive()),
        "kr_run_at": f"{KR_RUN_AT[0]:02d}:{KR_RUN_AT[1]:02d}",
        "us_run_at": f"{US_RUN_AT[0]:02d}:{US_RUN_AT[1]:02d}",
        "max_late_min": auto_max_late_min(),
        **{key: AUTO_STATE.get(key) for key in
           ("last_check", "last_run", "last_error", "last_auto_grant", "last_dividend",
            "last_manual_snapshot")},
    }


def merged_ai_mode(modes) -> str:
    """두 계좌의 AI 모드를 랭킹 배지 하나로 줄인다(`both`/`buy_only`/`sell_only`/`off`).

    둘 다 끄면 `off`, 남은 계좌가 모두 같은 한 방향이면 그 방향, 섞여 있으면 `both`(매수·매도 둘 다).
    """
    values = [str(mode or "").strip().lower() for mode in modes or []
              if str(mode or "").strip().lower() in paper_store.AUTO_MODES]
    if not values:
        return paper_store.DEFAULT_AUTO_MODE
    active = [mode for mode in values if mode != "off"]
    if not active:
        return "off"
    if all(mode == "buy_only" for mode in active):
        return "buy_only"
    if all(mode == "sell_only" for mode in active):
        return "sell_only"
    return "both"


def _weekly_top(rows: list[dict]) -> dict | None:
    """이번 주(최근 7일) 수익률 변화가 가장 큰 유저 한 명 — 없으면 None."""
    candidates = [row for row in rows or [] if row.get("weekly_return_pct") is not None]
    if not candidates:
        return None
    top = max(candidates, key=lambda row: float(row["weekly_return_pct"]))
    return {"user_id": top["user_id"], "nickname": top.get("nickname") or "",
            "weekly_return_pct": top["weekly_return_pct"],
            "total_return_pct": top.get("total_return_pct")}


def leaderboard(db_path: str | None = None, price_fn=None, fx_fn=None,
                fresh: bool = False) -> dict:
    """지인 수익률 랭킹 — 모든 유저의 미국·한국 계좌를 한 번에 평가해 합산 수익률 순으로 돌려준다.

    시세·환율은 **한 번만** 조회해 모든 유저의 보유 종목을 한꺼번에 평가한다(유저마다 부르면
    지인 5명이면 시세를 5번 받는다). 응답에는 닉네임·수익률·총자산만 넣고 PIN·토큰·계좌
    비밀값은 절대 넣지 않는다. `PAPER_RANK_TTL`(기본 30초) 동안 결과를 재사용한다.
    """
    cache_key = str(db_path or "default")
    if fresh:
        # 🔄 현재가 새로고침 — 랭킹 캐시와 실시간 시세 캐시를 비우고 지금 다시 평가한다.
        _RANK_CACHE.pop(cache_key, None)
        try:
            realtime_quotes.clear_cache()
        except Exception as exc:
            logger.warning("랭킬 새로고침용 시세 캐시 정리 실패: %s: %s",
                           type(exc).__name__, str(exc)[:120])
    if price_fn is None and fx_fn is None:
        cached = _RANK_CACHE.get(cache_key)
        if cached and time.time() - float(cached.get("ts") or 0.0) < RANK_TTL:
            return {**cached["data"], "cache": {"hit": True,
                                                "age_sec": round(time.time() - cached["ts"], 1)}}
    started = time.perf_counter()
    bulk = paper_store.accounts_bulk(db_path, include_users=True)
    users = bulk.get("users") or paper_auth.list_users(db_path)
    accounts = bulk["accounts"]
    positions = bulk["positions"]

    # v2.30 — 수익률 추이(겹쳐 보기)·주간 1등·최고 수익 종목을 위한 일괄 조회(연결 1회씩).
    all_account_ids = [aid for per_user in accounts.values() for aid in per_user]
    try:
        equity_map = paper_store.equity_bulk(all_account_ids, 30, db_path)
    except Exception as exc:
        logger.warning("랭킹 수익률 추이 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        equity_map = {}
    try:
        sells_map = paper_store.recent_sells_bulk(all_account_ids, 30, db_path)
    except Exception as exc:
        logger.warning("랭킹 최근 매도 조회 실패: %s: %s", type(exc).__name__, str(exc)[:160])
        sells_map = {}
    today = paper_store.kst_today_str()
    week_cutoff = (datetime.now(KST) - timedelta(days=7)).date().isoformat()

    tickers: list[str] = []
    for rows in positions.values():
        for row in rows:
            if row["ticker"] not in tickers:
                tickers.append(row["ticker"])

    fx: object = None
    prices: dict = {}
    sources: dict = {}
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="paper-rank") as pool:
        fx_future = pool.submit(_timed_call, fx_fn or get_usd_krw)
        price_future = (pool.submit(_timed_call, price_fn or default_prices, tickers)
                        if tickers else None)
        fx, fx_error, _ = fx_future.result()
        if fx_error is not None:
            logger.warning("랭킹 환율 조회 실패: %s: %s", type(fx_error).__name__, str(fx_error)[:160])
        if price_future is not None:
            got, price_error, _ = price_future.result()
            if isinstance(got, tuple) and len(got) == 2:
                prices, sources = got[0] or {}, got[1] or {}
            if price_error is not None:
                logger.warning("랭킹 시세 조회 실패: %s: %s",
                               type(price_error).__name__, str(price_error)[:160])
    if not isinstance(fx, dict) or not _num(fx.get("rate")):
        fx = {"rate": DEFAULT_USD_KRW, "source": "fixed_fallback"}
    fx_rate = float(fx["rate"])

    rows: list[dict] = []
    best_stock: dict | None = None
    def _consider_best(candidate: dict | None) -> None:
        nonlocal best_stock
        if not candidate or candidate.get("pnl_pct") is None:
            return
        if best_stock is None or float(candidate["pnl_pct"]) > float(best_stock["pnl_pct"]):
            best_stock = candidate

    for user in users:
        uid = int(user["id"])
        per: dict[str, dict] = {}
        total_value = 0.0
        total_initial = 0.0
        positions_count = 0
        modes: list[str] = []
        # 날짜별 (그 날 기록이 있는 계좌만 합산) → 겹쳐 보기용 수익률 추이.
        series: dict[str, dict] = {}
        for aid, account in (accounts.get(uid) or {}).items():
            mkt = account["market_scope"]
            view = _valuation(positions.get(aid, []), prices, sources, fx_rate)
            summary = _summary(account, account["cash_krw"], view["stock_value_krw"])
            per[mkt] = {**summary, "account_id": aid,
                        "label": account_label(mkt),
                        "positions_count": len(positions.get(aid, [])),
                        "auto_enabled": account["auto_enabled"],
                        "ai_mode": account.get("auto_mode") or paper_store.DEFAULT_AUTO_MODE}
            total_value += summary["total_value_krw"]
            total_initial += summary["initial_cash_krw"]
            positions_count += len(positions.get(aid, []))
            modes.append(account.get("auto_mode") or paper_store.DEFAULT_AUTO_MODE)
            nickname = user.get("nickname") or ""
            for row in view["positions"]:
                _consider_best({"ticker": row["ticker"], "name": row.get("name") or row["ticker"],
                                "market": mkt, "currency": row.get("currency"),
                                "pnl_pct": row.get("pnl_pct"), "source": "holding",
                                "user_id": uid, "nickname": nickname})
            for trade in sells_map.get(aid, []):
                settled = _num(trade.get("settle_krw")) or 0.0
                realized = _num(trade.get("realized_pnl_krw"))
                cost = settled - (realized or 0.0)
                if realized is None or cost <= 0:
                    continue
                _consider_best({"ticker": trade["ticker"], "name": trade.get("name") or trade["ticker"],
                                "market": mkt, "currency": trade.get("currency"),
                                "pnl_pct": round(realized / cost * 100, 2), "source": "closed",
                                "user_id": uid, "nickname": nickname,
                                "closed_at": trade.get("traded_at")})
            for row in equity_map.get(aid, []):
                point = series.setdefault(str(row.get("date") or ""), {"total": 0.0, "initial": 0.0})
                point["total"] += float(row.get("total_value_krw") or 0.0)
                point["initial"] += float(summary["initial_cash_krw"] or 0.0)
        history = []
        for date_value in sorted(series):
            point = series[date_value]
            if point["initial"] <= 0:
                continue
            history.append({"date": date_value,
                            "return_pct": round((point["total"] - point["initial"])
                                                / point["initial"] * 100, 2)})
        weekly = None
        if len(history) >= 2:
            base_point = next((p for p in reversed(history) if p["date"] <= week_cutoff),
                              history[0])
            weekly = round(history[-1]["return_pct"] - base_point["return_pct"], 2)
        pnl = total_value - total_initial
        rows.append({
            "user_id": uid,
            "nickname": user.get("nickname") or "",
            "is_admin": bool(user.get("is_admin")),
            # AI 모드 배지(v2.18) — 행에서는 두 계좌를 합쳐 한 값으로 보여 준다.
            "ai_mode": merged_ai_mode(modes),
            "ai_mode_label": paper_store.AUTO_MODE_LABELS.get(merged_ai_mode(modes)),
            "total_value_krw": round(total_value, 2),
            "total_pnl_krw": round(pnl, 2),
            "total_return_pct": (round(pnl / total_initial * 100, 2)
                                 if total_initial > 0 else None),
            "positions_count": positions_count,
            # v2.30 — 최근 30일 일자별 수익률(겹쳐 보기)·최근 7일 수익률 변화.
            "history": history,
            "weekly_return_pct": weekly,
            "us": per.get("US"),
            "kr": per.get("KR"),
        })
    rows.sort(key=lambda row: (row["total_return_pct"] is None,
                               -(row["total_return_pct"] or 0.0)))
    previous: float | None = None
    rank = 0
    for index, row in enumerate(rows, start=1):
        value = row["total_return_pct"]
        if value is None or value != previous:
            rank = index
            previous = value
        row["rank"] = rank
    body = {"ok": True, "rows": rows, "count": len(rows), "fx_rate": round(fx_rate, 2),
            "fx_source": fx.get("source"), "as_of": paper_store._now(),
            "storage_backend": bulk.get("storage_backend"),
            "took_ms": round((time.perf_counter() - started) * 1000, 1),
            # v2.30 — 7일 수익률 1등 한 명과 최고 수익 종목 한 건(없으면 null).
            "weekly_top": _weekly_top(rows),
            "best_stock": best_stock,
            "history_days": 30,
            "cache": {"hit": False}}
    if price_fn is None and fx_fn is None:
        _RANK_CACHE[cache_key] = {"ts": time.time(), "data": body}
    return body


def leaderboard_profile(user_id: int, db_path: str | None = None, price_fn=None,
                        fx_fn=None) -> dict | None:
    """🏆 친구 계좌 관전 팝업 — 그 유저의 두 계좌 요약과 **보유 종목**만 공개한다.

    공개 범위: 총자산·현금·수익률·AI 모드 + 보유 종목(종목명·티커·수량·수익률).
    절대 넣지 않는 것: `buy_prompt`·`sell_prompt`·`custom_prompt` 원문, PIN·해시·세션 토큰.
    없는 유저면 None(호출부가 404). 시세·환율은 한 번만 받아 두 계좌를 함께 평가한다.
    """
    uid = int(user_id)
    user = paper_auth.get_user(uid, db_path)
    if not user:
        return None
    try:
        data = paper_store.snapshot(limit_trades=1, limit_equity=1, db_path=db_path, user_id=uid)
    except ValueError:      # 계정이 지워졌거나 계좌를 만들 수 없는 상태
        return None
    accounts = data.get("accounts") or {}
    if not accounts:
        return None

    tickers: list[str] = []
    for aid in accounts:
        for row in data["positions"][aid]:
            if row["ticker"] not in tickers:
                tickers.append(row["ticker"])

    fx: object = None
    prices: dict = {}
    sources: dict = {}
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="paper-profile") as pool:
        fx_future = pool.submit(_timed_call, fx_fn or get_usd_krw)
        price_future = (pool.submit(_timed_call, price_fn or default_prices, tickers)
                        if tickers else None)
        fx, fx_error, _ = fx_future.result()
        if fx_error is not None:
            logger.warning("팔로우 프로필 환율 조회 실패: %s: %s",
                           type(fx_error).__name__, str(fx_error)[:160])
        if price_future is not None:
            got, price_error, _ = price_future.result()
            if isinstance(got, tuple) and len(got) == 2:
                prices, sources = got[0] or {}, got[1] or {}
            if price_error is not None:
                logger.warning("팔로우 프로필 시세 조회 실패: %s: %s",
                               type(price_error).__name__, str(price_error)[:160])
    if not isinstance(fx, dict) or not _num(fx.get("rate")):
        fx = {"rate": DEFAULT_USD_KRW, "source": "fixed_fallback"}
    fx_rate = float(fx["rate"])

    per: dict[str, dict] = {}
    modes: list[str] = []
    total_value = 0.0
    total_initial = 0.0
    holdings_count = 0
    for aid, account in accounts.items():
        mkt = account["market_scope"]
        view = _valuation(data["positions"][aid], prices, sources, fx_rate)
        summary = _summary(account, account["cash_krw"], view["stock_value_krw"])
        holdings = [
            {"ticker": row["ticker"], "name": row["name"], "market": row["market"],
             "currency": row["currency"], "shares": row["shares"],
             "avg_price": row["avg_price"], "current_price": row["current_price"],
             "market_value_krw": row["market_value_krw"], "pnl_krw": row["pnl_krw"],
             "pnl_pct": row["pnl_pct"], "net_pnl_pct": row["net_pnl_pct"]}
            for row in view["positions"]
        ]
        mode = account.get("auto_mode") or paper_store.DEFAULT_AUTO_MODE
        per[mkt] = {
            **summary,
            "account_id": aid,
            "market": mkt,
            "label": account_label(mkt),
            "positions_count": len(holdings),
            "ai_mode": mode,
            "ai_mode_label": paper_store.AUTO_MODE_LABELS.get(mode, mode),
            "holdings": holdings,
        }
        modes.append(mode)
        total_value += summary["total_value_krw"]
        total_initial += summary["initial_cash_krw"]
        holdings_count += len(holdings)
    merged = merged_ai_mode(modes)
    pnl = total_value - total_initial
    return {
        "ok": True,
        "user_id": uid,
        "nickname": str(user.get("nickname") or ""),
        "ai_mode": merged,
        "ai_mode_label": paper_store.AUTO_MODE_LABELS.get(merged, merged),
        "total_value_krw": round(total_value, 2),
        "total_pnl_krw": round(pnl, 2),
        "total_return_pct": (round(pnl / total_initial * 100, 2) if total_initial > 0 else None),
        "positions_count": holdings_count,
        "us": per.get("US"),
        "kr": per.get("KR"),
        "fx_rate": round(fx_rate, 2),
        "fx_source": fx.get("source"),
        "as_of": paper_store._now(),
    }


def invalidate_rank_cache() -> None:
    """🏆 랭킹·관리자 목록의 90초 캐시만 버린다 — 시드 지급·삭제 직후 숫자가 바로 맞게."""
    _RANK_CACHE.clear()


def clear_caches() -> None:
    """테스트용 캐시 초기화."""
    reset_fx_cache()
    atr.clear_cache()
    _RANK_CACHE.clear()
    invalidate_status_cache()
    broker.clear_cache()
    _AUTO_FAILURES.clear()
    _SNAPSHOTTED.clear()
    _SNAPSHOT_DONE.clear()
    with _GRANT_LOCK:
        _GRANT_CHECK["ts"] = 0.0
    if extended_quotes and hasattr(extended_quotes, "clear_cache"):
        try:
            extended_quotes.clear_cache()
        except Exception:
            pass
    try:
        realtime_quotes.clear_cache()
    except Exception:
        pass
