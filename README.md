# 📈 한국·미국 주식 차트 · 재무 AI 스크리너

yfinance 실시간 주가·재무 데이터와 Gemini AI를 결합한 종목 스크리닝 웹앱입니다.
한국 종목(`.KS`/`.KQ`)은 네이버 금융으로 이름·재무를 보완하고 가격을 원화(₩)로 표시합니다.

## 주요 기능
- S&P 500(500개) · 코스피 200(약 200개) 목록 및 야후 파이낸스 실시간 종목 검색
- **한국 주식 지원**(`naver_finance.py`): `.KS`/`.KQ` 티커에 대해 ① 한국어 이름·6자리 코드를
  야후 티커로 해석(`GET /api/resolve-ticker`) ② Yahoo `t.info`가 비거나 막혀도 PER·추정PER·
  영업이익률·부채비율·매출증가율·PBR을 네이버 금융에서 보완 ③ 한국어 뉴스(구글 뉴스 '{종목명} 주가'를
  먼저, 모자라면 네이버 종목 뉴스로 보충) ④ 응답마다 `currency`(`KRW`/`USD`)와 `name`(예: `삼성전자`)을 담는다.
  - `GET /api/resolve-ticker?q=삼성전자` → `{"ticker":"005930.KS","name":"삼성전자",
    "exchange":"KOSPI","currency":"KRW",...}`. `에코프로` → `086520.KQ`, `000660` → `000660.KS`,
    `NAVER` → `035420.KS`, `AAPL`/`NVDA`는 그대로 통과한다. 네이버가 막히면 내장 코스피 200
    목록으로 주요 이름을 오프라인 해석한다. 찾지 못하면 404 `not_found`.
  - 네이버 재무는 **국내 공시 단위**를 따른다: 영업이익률은 %를 소수(0.1307)로, 부채비율은
    % 그대로, 매출증가율은 **확정 연도끼리**(추정 컨센서스 제외) 계산한다. 한국 종목은 이 값을
    Yahoo보다 우선한다(Yahoo의 한국 재무는 기간이 어긋나 영업이익률이 46%처럼 튀는 경우가 있다).
    `financials_source`가 `naver`면 그 경로로 채운 행이다(한국 종목은 Yahoo `t.info`를 부르지 않는다).
  - 네이버 호출은 캐시한다(해석 24시간 · 재무 6시간 · 구성종목 6시간 · 실패 15분).
  - 기존 키는 그대로라 미국 종목·기존 클라이언트는 수정 없이 동작한다.
- **코스피 200 자동 발굴 모드**(`kospi200_scanner.py`): `POST /api/screen`에
  `"mode": "kospi200"`을 보내면 코스피 200 약 200종목을 S&P 500과 **같은 1차 스캔**(6개월 일봉,
  100종목 청크)으로 훑어 조건에 맞는 상위 15개를 뽑고, 그 15개에만 재무·뉴스·Gemini를 적용한다.
  구성종목은 네이버 `index/KPI200/enrollStocks`(6시간 캐시) → 직전 성공값 → **내장 201종목
  폴백** 순으로 항상 채워진다. 스냅샷은 70분 캐시, 응답은 `mode`·`universe_scanned`를 포함한다.
- 20일·60일 이동평균선, RSI(14), 재무지표(PER·매출성장률·영업이익률·부채비율) 기반 AI 추천
- **고급 기술적 지표**(6개월 일봉으로만 계산, 추가 API 호출 없음): MACD(12,26,9)·볼린저밴드(20,2σ)·
  거래량 배수(20일 평균 대비)·6개월 고점 대비 낙폭·구간 위치. `GET /api/screen`의 종목마다
  `macd`·`macd_signal`·`macd_hist`·`macd_cross`·`macd_state`·`bb_upper`·`bb_lower`·`bb_pct_b`·
  `volume_ratio`·`drawdown_from_high_pct`·`range_position_pct`로 실린다. 데이터가 짧거나 비면 `null`/`"none"`.
- **정량 스코어링**(`scoring.py`): 검색 조건에서 전략 의도(`value`/`oversold`/`momentum`/`balanced`)를
  읽어 종목마다 0~100 `quant_score`와 근거 `signals`(예: `["저PER(14.8)", "볼린저하단", "거래량1.9x"]`)를
  계산하고, 점수 내림차순으로 정렬한 뒤 Gemini에 넘긴다(결정적·재현 가능, 네트워크 호출 없음).
  `POST /api/screen` 응답 최상위에 사용한 `strategy`가 추가되고, `all_stocks`·`top_picks` 각 항목에
  `quant_score`·`signals`가 붙는다(기존 키는 그대로라 웹/안드로이드 클라이언트는 수정 없이 동작).
- **S&P 500 자동 발굴 모드**(`sp500_scanner.py`): `POST /api/screen`에 `"mode": "sp500"`을 보내면
  관심 종목 대신 **S&P 500 약 500종목을 기술적으로 먼저 훑어** 조건(전략)에 맞는 상위 15개를 자동
  발굴한다. 6개월 일봉을 100종목씩 `yf.download`로 배치 수신해 이평선·RSI·MACD·볼린저·거래량·고점
  대비 낙폭만으로 점수를 내고(프리 스캔에서는 `t.info`·SEC·Finnhub·뉴스를 부르지 않는다), 선정된
  15개에만 기존 3단 재무 파이프라인 + 뉴스 + Gemini를 적용한다. 스캔 스냅샷은 메모리에 70분
  캐시(스레드 안전)되어 반복 조회는 즉시 응답한다. 응답은 기존과 같은 `analysis`·`all_stocks`·
  `strategy`에 `mode`(`watchlist`|"sp500")·`universe_scanned`(스캔한 종목 수)가 더해진다.
  기본값은 `"watchlist"`라 기존 클라이언트는 그대로 동작한다.
  - **백그라운드 예열(50분 주기)**: 서버가 뜨면 8초 뒤 첫 스캔을 백그라운드 데몬 스레드로 돌리고
    이후 50분마다 갱신한다(TTL 70분보다 짧아 캐시가 만료된 채 사용자 요청을 맞지 않는다).
    사용자는 보통 2분이 아니라 몇 초 만에 응답을 받는다. 예열은 사용자 스캔과 같은 `_SCAN_LOCK`을
    써서 겹쳐도 500종목을 두 번 받지 않고, 실패하면 경고만 남기고 직전 스냅샷을 그대로 서빙한다.
    `SP500_PREWARM=0`으로 끈다(단위 테스트·로컬 실행). 상태는 `GET /`의 `sp500_cache`
    (`warm`·`fresh`·`tickers`·`age_sec`·`ttl_sec`·`prewarm_enabled`·`prewarm_running`·
    `prewarm_last_ok_sec`)로 확인한다 — 스캔 중에도 즉시 응답한다.
  종목 목록은 Wikipedia(8초 타임아웃) → 실패 시 내장 503종목 폴백으로 항상 채워진다.
- **코스피 200 백그라운드 예열(50분 주기)**: S&P 500과 나란히, 기동 60초 뒤 첫 스캔을 돌리고
  이후 50분마다 갱신한다(S&P 500은 8초 뒤 시작 — 첫 스캔이 겹치지 않게 시차를 둔다). S&P 500
  스캔이 도는 중이면 최대 180초 기다렸다가 시작해 Render 512MB에서 메모리 피크가 겹치지
  않는다. `KOSPI200_PREWARM=0`으로 이 시장만 끄고, `PREWARM_ENABLED=0`은 예열 전체를,
  `SP500_PREWARM=0`(기존 테스트·로컬 스위치)은 한국 예열까지 함께 끈다.
  상태는 `GET /`의 `kospi200_cache`(`warm`·`fresh`·`tickers`·`age_sec`·`ttl_sec`·
  `universe_source`·`prewarm_enabled`·`prewarm_running`·`prewarm_last_ok_sec`)로 확인한다.
  구성종목 목록은 `GET /api/kospi200`(`{"results","source","count"}`)으로도 볼 수 있다.
- **메모리 보호(`memory_guard.py`, Render 무료 512MB)**: 무료 플랜은 인스턴스 메모리가
  512MB를 넘으면 프로세스를 강제로 재시작한다(`503 hibernate-wake-error` / `502`). 2026-11-27
  실측으로 피크의 주범은 **SEC companyfacts 원본**이었다 — 회사당 3~9MB JSON이 파싱되면
  Python 객체로 20~40MB가 되고, 3건 동시 파싱이면 +120MB, 원본 3건을 상주시키면 +60~120MB.
  (참고: `yf.download` 100종목은 +12MB로 작다.) 지금은 ① 원본 캐시를 1건으로 줄이고 추출
  지표만 6시간 보관 ② SEC 동시 파싱을 2건으로 제한 ③ 16MB가 넘는 응답은 받지 않음
  ④ 여유가 없으면 SEC 조회·스캔 청크·재무 예열을 **건너뛰고** 이미 받은 값으로 응답
  ⑤ 프리워밍 단계 락으로 S&P 500·코스피 200의 스캔·재무 예열을 직렬화 ⑥ 무거운 스캔 청크는
  한 번에 하나 ⑦ `_HISTORY_CACHE`·`_METRICS_CACHE`·SEC·네이버·뉴스 캐시에 상한
  ⑧ `gc.collect()` + glibc `malloc_trim`으로 힙을 OS에 반납.
  가드는 컨테이너 한도가 2GB 이하일 때만 켜지고(`MEM_GUARD=auto`), 로컬·큰 머신에서는
  아무것도 막지 않는다. 지금 상태는 `GET /`의 `memory`(`rss_mb`·`peak_rss_mb`·`limit_mb`·
  `soft_mb`·`hard_mb`·`pressure_pct`·`heavy_owner`·`prewarm_phase`·`caches`)로 바로 본다.
- Recharts 인터랙티브 차트 및 최근 뉴스 요약
- **웹 UI**: 모드 토글 📋 내 관심 종목 / 🌐 S&P 500 자동 발굴 / 🇰🇷 코스피 200 발굴.
  종목 검색·선택 모달에도 같은 시장 토글(**🌐 S&P 500** / **🇰🇷 코스피 200**)이 있어
  `/api/sp500`·`/api/kospi200` 목록을 바로 넘겨보며 클릭으로 담는다(빠른 선택: 인기·반도체·빅테크·한국).
  관심 종목 입력창에 `삼성전자`·`카카오`·`005930`처럼 이름·코드로 바로 추가할 수 있고,
  가격은 통화에 따라 `₩65,400` / `$352.45`로 표시되며 한국 종목에는 한국어 이름 배지가 붙는다
  (TOP 카드·상세 모달·비교표·성적표 모두 동일).
- **AI 추천 성적표**(`history_store.py`): 사용자가 **직접 고른 픽만** 추적해 현재가와 비교하는
  적중률·평균 수익률 표다. `/api/screen`은 이제 이력을 남기지 않는다(분석만 돌려도 성적표가
  오염되던 자동 기록 제거).
  - **`POST /api/performance/track`** — 픽 하나를 추적에 추가한다. 본문
    `{"ticker": "NVDA", "entry_price": 150.96, "strategy": "oversold", "mode": "watchlist",
    "quant_score": 92.0, "criteria": "..."}`. `entry_price`는 선택이며, 없거나 0 이하면 서버가
    **실시간 현재가(네이버·Finnhub·Yahoo 시간외)를 먼저** 받아 채우고, 실시간가를 못 받을 때만 최근 일봉 종가로
    폴백한다(둘 다 실패하면 400 `invalid_ticker`). 응답은
    `{"ok": true, "created": bool, "pick": {id, ticker, ...}, "entry_price_source": str|null}`
    (같은 날 같은 티커·전략은 기존 행 반환). `entry_price_source`는 서버가 진입가를 조회했을 때의
    출처(`naver_realtime`/`finnhub_quote`/`naver_prepost`/`yahoo_prepost`/`daily_close`)이고, 클라이언트가 값을 보냈거나 기존 행을
    돌려준 경우 `null`이다(기존 클라이언트는 무시해도 된다).
  - **`DELETE /api/performance/{id}`** — 그 `id` 행 **하나만** 삭제한다.
    **자기 기록**만 지울 수 있고 관리자는 모두 지울 수 있다(로그인 세션 토큰 필요 —
    `X-Paper-User-Token`; 없으면 401 `paper_token_required`, 남의 기록이면 403 `not_owner`).
    응답 `{"ok": true, "deleted_id": id}`, 없으면 404. 저장소 장애는 503.
  - **레이트 리밋**: `/api/screen`(Gemini 비용 경로)·`POST /api/performance/track`(DB 쓰기)처럼
    로그인 없이도 쓰는 화면은 토큰 대신 IP별 분당 한도를 둔다(`SCREEN_RATE_PER_MIN`=30,
    `TRACK_RATE_PER_MIN`=60, 넘기면 429 `rate_limited`). 리버스 프록시 뒤에서는
    `X-Forwarded-For`의 마지막 값으로 센다. 같은 방식으로 `POST /api/paper/run`(`RUN_RATE_PER_MIN`=6 —
    `force=true`가 하루 1회 가드를 건너뛰므로 Gemini 호출 반복을 막는다)과
    `GET /api/stock/{ticker}`(`STOCK_DETAIL_RATE_PER_MIN`=60)에도 한도가 있다.
  - `GET /api/performance`의 `picks` 각 항목은 `id`(정수 PK)를 포함한다 — 웹 성적표의 행별 🗑️가 이 값으로 지운다.
  - 저장: `ticker`·`recommended_date`(KST YYYY-MM-DD)·`recommended_at`(ISO)·`entry_price`·`strategy`·
    `mode`·`quant_score`·`criteria`. 진입가는 Gemini가 적은 값이 아니라 서버가 계산한 현재가
    (**실시간 시세 우선**, 없으면 최근 일봉 종가)를 쓴다.
  - 같은 날 같은 `(date, ticker, strategy)`는 한 행만 남긴다(첫 진입가·첫 시각 유지, 점수·mode·criteria만 갱신).
  - DB 경로: `HISTORY_DB_PATH` 환경변수 > `data/recommendations.db`(부모 폴더 자동 생성) >
    만들 수 없으면 `/tmp/stock_scanner_history.db`. DB 쓰기가 실패해도 `/api/screen`은 정상 응답한다
    (분석과 저장이 분리됐다 — 저장 실패는 `/api/performance/track`의 503으로만 드러난다).
  - **외부 PostgreSQL(선택)**: `DATABASE_URL`(Neon·Supabase·Render Postgres, `postgres://`/`postgresql://`)이
    설정돼 있으면 SQLite 대신 PostgreSQL에 기록한다. 테이블(`recommendations`)과 인덱스는 첫 사용 시
    자동 생성되며, `(recommended_date, ticker, strategy)` 충돌 시 `ON CONFLICT ... DO UPDATE`로
    점수·mode·criteria만 갱신해 최초 진입가·추천 시각을 유지한다. `postgres://`는 `postgresql://`로
    바꾸고, sslmode가 없고 원격 호스트면 `sslmode=require`를 붙인다(로컬 주소는 그대로).
    `DATABASE_URL`이 없으면 기존 SQLite 그대로다. 저장소가 어디인지는 `GET /`와
    `GET /api/performance`의 `storage_backend`(`postgres`|`sqlite`)로 확인한다(자격 증명은 노출하지 않음).
    ⚠️ Render 무료 플랜은 영구 디스크가 없어 재배포 시 SQLite 이력이 초기화되므로,
    오래 쌓으려면 무료 PostgreSQL(Neon 등)을 붙여 `DATABASE_URL`만 넣으면 된다.
  - 현재가·진입가는 **실시간 시세(네이버·Finnhub·Yahoo 시간외)를 먼저** 쓰고, 실시간가를 못 받은 종목만 일봉 종가
    (`yf.download`, 최대 50종목 한 번·5분 캐시)로 채운다 — 장중 새로고침이 Yahoo 왕복을 기다리지
    않는다. 두 경로는 `history_store.resolve_current_prices` 하나로 모아 성적표 현재가와 추적
    진입가가 같은 우선순위를 쓴다(장중에 전일 종가로 진입가가 잡혀 수익률이 어긋나던 문제).
    픽마다 `price_source`가 `naver_realtime`/`finnhub_quote`/`naver_prepost`/`yahoo_prepost`/`naver_quote`/`yahoo_quote`/`daily_close`다.
  - 응답: `{"summary": {total_picks, evaluated_picks, win_count, win_rate_pct, avg_return_pct,
    best_pick, worst_pick}, "picks": [...], "as_of", "limit"}`. 이력이 비면 개수 0·비율 `null`.
    픽별로 `entry_price`·`current_price`·`return_pct`·`is_win`(return > 0)·`days_held`가 붙는다.
  - 웹 UI 상단에 **📊 AI 추천 성적표** 패널(요약 3개 지표 + 추천 이력 표 + 행별 삭제 + 새로고침)이 있다.
    추천 카드(TOP 1~3)와 상세 모달에는 **📌 추적 추가 / ✅ 추적 중** 버튼이 있고, 같은 카드에서
    **+ 관심 종목 / ✓ 관심 중**으로 발굴된 종목을 관심 종목 풀(localStorage)에 바로 담을 수 있다.
    `전체 N개 종목 원본 지표 비교표`의 각 행에도 `+ 관심` 버튼이 있다.
  - ⚠️ Render 무료 플랜은 영구 디스크가 없어 재배포·재시작 시 이력 파일이 초기화된다.
    위 `DATABASE_URL`(Neon 등 무료 PostgreSQL)을 넣으면 재배포에도 이력이 남는다.
    굳이 파일로 유지하려면 Render Persistent Disk를 붙이고 `HISTORY_DB_PATH=/var/data/recommendations.db`처럼 지정한다.
- **🤖 AI 모의투자(페이퍼 트레이딩)**(`paper_store.py` · `paper_trading.py`): 스크리너 결과로 AI가
  **미국·한국 두 계좌**에서 주식을 가상으로 사고팔아 수익률을 서로 비교한다. 실제 주문은 나가지 않는다.
  - **👥 닉네임 + 4자리 PIN 멀티 유저(v2.11)**: 지인끼리 각자 닉네임과 4자리 PIN으로 들어와
    **자기 미국·한국 계좌(각 100만 원)**를 따로 굴리고, 🏆 지인 수익률 랭킹으로 겨룬다.
    - `POST /api/paper/auth` `{nickname, pin}` → 처음 보는 닉네임이면 `paper_users`에 유저를 만들고
      전용 계좌 두 개를 생성, 기존 닉네임은 PIN 검증(불일치 **401**, 10분에 10번 틀리면 **429**).
      성공 시 HMAC-SHA256 서명 토큰(`token`, 30일) + `{user_id, nickname, is_admin}`. PIN은
      **PBKDF2-HMAC-SHA256(랜덤 salt, 12만 회)** 해시만 저장하고 평문·응답 어디에도 남기지 않는다.
      토큰 서명 키는 `PAPER_TOKEN_SECRET`(없으면 DB `paper_settings`에 1회 생성)로 재배포에도 유지된다.
    - 모의투자 API(`status`·`run`·`configure`·`fcm/*`·`leaderboard`)는 `X-Paper-User-Token` 헤더의
      유저 계좌만 읽고 쓴다. **토큰이 없거나 서명·만료가 틀리면 401** — 2026-11-27 이전의 무토큰
      기본 관리자(`현우`) 폴백은 보안 구멍이라 제거했다. 구버전 앱(v2.10 이하)·토큰 없는 웹은
      로그인하기 전까지 401을 받고, 웹·안드로이드 v2.11은 로그인 뒤 토큰을 모든 요청에 싣는다.
      상태 응답에 `user: {id, nickname, is_admin}`이 실린다.
    - **기본 관리자(user 1, 닉네임 `현우`)**: 기존 계좌(id 1=US, 2=KR)·체결 그대로의 주인이다.
      기동 시 `paper_users`에 관리자 행이 없으면 만들고(계좌는 건드리지 않는다), `ADMIN_PIN`(4자리)
      환경변수가 있으면 그 PIN으로 바로 잠근다. **`ADMIN_PIN`이 없을 때는 로컬(루프백) 로그인만**
      첫 PIN을 설정할 수 있고, 인터넷에서 온 로그인은 403 `admin_pin_required`로 거절한다
      (2026-11-30: 아무나 `{"nickname":"현우","pin":"0000"}` 첫 로그인으로 관리자를 선점하던 구멍 차단).
      나중에 `ADMIN_PIN`을 설정하면 PIN 없는 관리자 행에 다음 확인 때 적용된다.
    - **🏆 `GET /api/paper/leaderboard`**: 로그인한 유저에게 모든 지인의 `nickname`·미국/한국/합산 수익률·총자산·순위를
      합산 수익률 내림차순으로 돌려준다. 시세·환율은 **한 번만** 조회해 전원을 평가하고(`PAPER_RANK_TTL` 기본 90초 캐시, 상태 예열 루프가 60초마다 함께 미리 계산), PIN·토큰·
      실계좌 비밀값은 응답에 절대 넣지 않는다(랭킹 전용 `accounts_bulk` 1회 연결).
    - **🟢 실시간 접속 중인 사람(v2.22)**: `user_presence` 표에 마지막 활동 시각을 남긴다(인증 요청마다 15초 스로틀,
      `POST /api/presence/ping`은 45초 주기 하트비트, `/api/presence/leave`는 탭 닫기·로그아웃 시 즉시 오프라인).
      접속 중 기준은 **최근 120초**. `GET /api/auction/state`에는 `online_users`·`online_count`와 랭킹 행별
      `is_online`, `GET /api/paper/leaderboard`에도 같은 값, `GET /api/paper/admin/users`에는 유저별
      `is_online`·`last_seen_at`이 실린다(랭킹 캐시 밖에서 매번 새로 칠한다).
    - **계정별 옵션(v2.23)**: 관리자 페이지(`🛠️`)에서 계좌마다 두 가지를 켜고 끈다.
      - **소액 1주 보정 `allow_min_one_share`** (한국 계좌): AI 배정액이 1주 값보다 작아 `floor`가 0주가 되어도
        현금이 `1주 가격 + 수수료` 이상이고 1주 매수 후 그 종목 비중이 총자산의 50%(`PAPER_MIN_ONE_SHARE_WEIGHT`) 이하면
        **1주를 체결**한다. 소액 계좌에서 6만 원짜리 우량주를 사려다 0주로 튕기던 문제를 계정 단위로 푼다.
      - **월 정기 자동 시드 `auto_grant_enabled`/`auto_grant_krw`/`auto_grant_day`**: 서버 자동 루프(5분)가 매일 확인해
        지급일(1~28일)이 됐고 `last_auto_grant_ym`(YYYY-MM)이 이번 달이 아니면 현금과 기준 시드를 같이 올리고
        `paper_admin_grants`에 `memo="월 정기 자동 시드"`로 남긴다(지급일이 지난 뒤 첫 확인에서 한 번 보충).
      - API: `POST /api/paper/admin/account-settings` `{user_id, market, allow_min_one_share, auto_grant_enabled,
        auto_grant_krw, auto_grant_day}` (관리자 토큰 필수) — 웹 `Admin.jsx`·안드로이드 `AdminScreen`의 계좌 카드에 토글·금액·지급일이 있다.
      - **실제 체결가 수정 `allow_trade_edit`(v2.25)**: 관리자가 연 계좌만 매수 체결의 실제 체결가를 고칠 수 있다.
        기본은 꺼짐이고 미국·한국 계좌 모두 켤 수 있다(같은 `account-settings` API의 `allow_trade_edit`).
        `POST /api/paper/trade/edit-price` `{trade_id, new_price, market|account_id}` — 계좌가 열려 있지 않고
        관리자도 아니면 **403** `trade_edit_forbidden`, 매도·배당 체결은 400 `trade_not_buy`, 없는 체결 404,
        단가를 올렸을 때 계좌 현금이 모자라면 400 `cash_below_zero`(이때는 아무것도 바뀌지 않는다).
        저장은 `paper_store.edit_buy_price`가 **한 트랜잭션**으로: ① 그 체결의 `price`·`amount_krw`·`fee_krw`를
        새 단가로 다시 계산(`settle_krw`는 `amount + fee`로 조회 때 계산) ② 정산액 차액만큼 계좌 `cash_krw` 보정
        ③ 그 종목을 들고 있으면 포지션 `cost_krw`(매수 원가 합계 − 이미 판 몫의 원가)·`avg_price`(매수 수량 가중 평균)·
        `fx_rate`를 체결 내역에서 다시 계산하고 `peak_pnl_pct`를 지운다. 웹 모의투자 거래 내역의 체결가 옆
        `수정`, 안드로이드 `📜 거래 내역`의 매수 행 `✏️`가 이 경로를 쓴다.
    - **매수·매도 가격 안내 알림(v2.23·v2.25)**: 체결 알림과 별도로 `📢 매수 가격 안내 · 삼성전자` /
      `삼성전자를 72,000원(예약 상한 72,700원)에 매수하세요` 형태의 알림을 보낸다(체결된 주문의 체결가 기준).
      괄호 안은 **예약(지정가) 주문용 여유 가격 ±1%**(`RESERVE_PRICE_PCT`)다 — 매수는 +1% 상한, 매도는 -1%
      하한이고 한국은 그 가격대의 호가 단위(1·5·10·50·100·500·1,000원)로, 미국은 센트로 내림한다
      (72,000원 → 72,700원 · $211.37 → $213.48). 유저별 설정은
      `paper_settings`의 `paper_push_prefs:{user_id}`(JSON)에 두고 `GET/POST /api/paper/notify/settings`
      `{price_alert}`로 바꾼다(기본 켜짐). `GET /api/paper/fcm/status`에도 `price_alert`가 실려
      안드로이드 알림 설정의 `📢 매수·매도 가격 안내` 토글이 서버 값과 맞춰진다.
    - **자동 실행**: 활성 유저 전체의 미국/한국 계좌를 **평일** 한국 15:40~17:40 · 미국 06:20~08:20 KST 창 안에서 하루 1회
      순서대로 돌린다(예정 시각에서 2시간 넘게 늦으면 그날 몫은 건너뛴다 — `PAPER_AUTO_MAX_LATE_MIN`).
      **토·일은 자동 실행 없음** — 한국은 KST 요일, 미국은 미국 동부시간 요일을 본다.
      KST 토요일 06:20은 미국 금요일 장 마감이라 돌고, KST 일·월요일 06:20은 건너뛴다.
      **증시 휴장일도 건너뛴다**(v2.27, `market_calendar.py`) — KRX·NYSE/NASDAQ의 2026~2027년
      공휴일·대체공휴일과 근로자의 날(5/1)·지방선거일(2026-06-03)·연말 휴장(12/31), 미국
      성금요일·관측 공휴일을 표로 고정했다. 공휴일에 직전 종가로 사고파는 일을 막는다.
      같은 `(시장, 전략)`의 스크리너 후보는 한 번만 수집해 모든 유저가 재사용하고,
      계좌 사이마다 `memory_guard.headroom`(32MB)을 확인해 Render 512MB에서 메모리 피크가 겹치지 않게
      하며, 부족하면 남은 계좌는 다음 5분 주기로 미룬다. FCM 기기 토큰은 유저별로 분리되어
      자기 체결 알림만 받는다.
    - **💰 보유 종목 세후 배당금 자동 입금(v2.24)**: `paper_dividends.py`가 보유 종목의 배당 이력
      (배당락일·주당 배당금, `yfinance`)을 읽어 **배당락일 전부터 들고 있던 종목**(포지션 `opened_at` ≤ 배당락일)에
      세후 배당금을 현금에 넣는다. 세율은 국내 **15.4%**(소득세 14 + 지방소득세 1.4) · 미국 **15%**(조세조약)이고
      미국 종목은 현재 환율로 원화 환산한다. 자동 루프(5분)가 **1시간에 한 번** 계좌를 점검하고 종목별 배당 이력은
      **6시간 캐시**(실패는 30분만 기억, 조회는 15초 타임아웃 워커 스레드)라 매매 루프·계좌 조회를 붙잡지 않는다.
      `paper_dividends` 표의 `(account_id, ticker, ex_date)` 유니크 제약이 **같은 배당의 중복 입금을 원천 차단**하고,
      체결 내역에는 `side="DIVIDEND"` 한 줄이 남는다(`amount_krw`=세전, `fee_krw`=원천징수 → `settle_krw`=세후 실입금).
      기준 시드(`initial_cash_krw`)는 그대로라 배당금만큼 수익률이 올라가고, 상태 응답의 `account.dividend_krw`·
      비교 행의 `dividend_krw`에 누적액이 실린다. 헬스 응답(`GET /`)의 `paper_dividends`가 마지막 점검·입금 합계·
      종목 캐시를 보여 준다. 웹은 체결 표·새 매매 팝업에 `배당` 배지와 `세후 입금`, 안드로이드는 `배당` 배지(v2.24).
    - **실제 계좌(브로커) 카드·API는 관리자 전용**: `/api/broker/*`는 **토큰 없으면 401**, 지인
      (비관리자) 토큰에는 **403**, 관리자 토큰만 200이다. 비관리자 `status`의 `broker`는 `null`이라
      화면에서 카드가 사라진다.
    - **웹·안드로이드 v2.11 UI**: 모의투자 맨 위 **닉네임 칩 + `계정 전환/로그인`**(닉네임 + 4자리
      PIN 시트, 토큰은 localStorage/SharedPreferences에 저장해 재접속 유지, 로그아웃 가능), 🏆 랭킹 카드,
      비관리자에게는 실제 계좌 카드 숨김.
  - 계좌: **미국(US, id=1)·한국(KR, id=2)** 두 계좌가 **서로 완전히 분리**되어 있고, 각각 시드머니
    **기본 1,000,000원**(1만~10억, 계좌별 설정/리셋)을 가진다. 현금·보유 종목·체결·일별 수익률이
    `account_id`로 갈라져 한쪽 매매가 다른 쪽 숫자를 건드리지 않는다. 계좌 안의 금액은 모두 `₩`,
    미국 종목은 달러로 체결하고 **체결 시점의 USD/KRW 환율**을 포지션에 저장해 원화 원가를 고정한다.
    평가는 현재 환율로 다시 계산하므로 **환차손익도 수익률에 들어간다**. 환율은 네이버 금융(하나은행 고시)
    → Yahoo `KRW=X` → 고정 1,350원 순으로 폴백하고, 응답의 `fx_source`에 어느 경로였는지 남긴다.
  - 수량: **미국은 소수점 4자리**(토스증권 소수점 거래 방식), **한국은 1주 정수**.
  - **거래 비용(상수 `FEE_POLICY`)**: 실제 한국 개인투자자 기준이다. 한국은 매수 위탁수수료 **0.015%**,
    매도 위탁수수료 0.015% + 증권거래세 **0.18%** = **0.195%**. 미국은 위탁수수료 0.1% + 원화↔달러
    환전 스프레드 0.05% = **0.15%**(매수·매도 동일). 매수는 `체결원금 + 매수수수료 ≤ 현금`이 되도록
    수량을 정하고(예산이 수수료 포함이라 현금이 음수가 되지 않는다) 포지션 원가에 매수수수료를 넣는다.
    매도는 총대금에서 수수료·세금을 뺀 **순수취액만** 현금으로 들어와, `순수취액 - 원가`가 실현손익이 된다.
    응답에는 `fee_policy`와 각 체결의 `fee_krw`·`settle_krw`(매수 지출/매도 입금)가 실린다.
  - 시장: 계좌가 시장을 정한다(미국 계좌는 미국 종목만, 한국 계좌는 한국 종목만). 전략은 계좌별로
    `auto`(자동(장세 맞춤), 신규 계좌 기본)·`balanced`·`momentum`·`value`·`oversold` 중 고른다.
    기존 `balanced`·`momentum`·`value`·`oversold`는 수동 고정용이고, `auto`만 장세에 따라 동작이 바뀐다.
  - 매도: 손절 **종목별 동적**(14일 ATR 기반 -8~-3%, ATR을 못 구하면 -5%) · 1차 분할 익절 **+7%**(절반) · **트레일링 스탑**(고점 -4%p) 규칙과 Gemini 판단(전량/부분 `fraction`)으로 현금을 만든다.
    판정 기준은 주가 등락률이 아니라 **지금 전량 매도할 때의 순수익률**(`net_pnl_pct`)이다 — 매수 수수료가
    든 원가, 매도 수수료·증권거래세, 미국 종목의 **매수 환율 대비 현재 환율(환차)**까지 반영한다
    (보유 행의 `net_pnl_krw`·`net_pnl_pct`·`sell_fee_krw`·`fx_change_pct`). Gemini 프롬프트에도 같은 값과
    시장별 비용률, 이 계좌의 시장만 매매하라는 규칙을 넣는다.
  - **1차 분할 익절(모든 전략 공통)**: 순수익률이 **+7%**(`PAPER_PARTIAL_TAKE_PROFIT_PCT`)에 닿으면 보유의
    **절반**을 먼저 판다(미국 소수점 4자리, 한국은 내림 정수 — 3주면 1주만). 한국에서 **1주만** 들고
    있으면 절반을 팔 수 없으므로 트레일링 스탑까지 그대로 들고 간다. 1차 분할 익절은
    **포지션당 1회**이고(포지션 행 `partial_tp_at`에 표시, AI가 먼저 절반을 판 경우도 포함).
  - **트레일링 스탑(모든 전략 공통)**: 순수익률이 +7%(1차 분할 기준)에 닿았거나 1차 분할 익절을 마친
    포지션부터 **보유 중 최고 순수익률**을 포지션 행 `peak_pnl_pct`에 기록·갱신한다(가격이 흔들려도
    고점은 내려가지 않는다). 현재 순수익률이 **고점에서 -4%p**(`PAPER_TRAILING_STOP_PCT`) 내려오면 남은
    물량을 전량 매도하고 사유에 `트레일링 스탑`을 남긴다. 고점이 계속 오르는 동안에는 팔지 않고
    태우므로 **전량 익절 상한(+25%)은 없어졌다** — 상승분을 지키면서 추세를 끝까지 따라간다.
    추가 매수로 평단가가 바뀌면 고점은 지워진다(비교 기준이 달라지므로).
    예: +7%에 닿아 절반 익절 → +18%까지 올라 고점 기록 → +14%로 내려오면 남은 절반 전량 매도.
  - **매도 후 추격 매수 금지(모든 전략 공통)**: 최근 **5일**(`PAPER_REENTRY_COOLDOWN_DAYS`) 안에 판 종목은
    **직전 매도가보다 5%**(`PAPER_REENTRY_PULLBACK_PCT`) **이상 내려왔을 때만** 다시 산다. 직전 매도가와
    같거나 위(추격 구간)면 Gemini 매수 후보·정량 폴백 매수 **모두** 자동 차단하고 `skipped`에 사유
    (`매도 후 추격 매수 금지 — … 매도가 대비 …%`)를 남긴다. 정량 폴백은 그 종목 대신 다음 후보를 고르고,
    같은 실행에서 방금 판 종목도 되사지 않는다. Gemini 프롬프트에도 최근 매도 종목 목록과 재진입 기준을 넣는다.
  - 두 규칙의 현재 값은 `POST /api/paper/run` result와 `GET /api/paper/status`의 `rules`에 함께 실린다.
  - **체결 사유(v2.27)**: `paper_trades.reason`에 "무엇을 보고 샀/팔았는지"가 남는다.
    매수는 `[후보 10종목 중 2위 · quant 88] <AI 사유>`(정량 폴백은 `… 서버 정량 점수 88 기준 …`),
    매도는 규칙이면 `변동성 손절(-6.2%, ATR 3.1%) …`·`손절 기준(-5%) …`(ATR 폴백)·`1차 분할 익절 기준(+7%) …`·`트레일링 스탑 — 고점 …`,
    AI 판단이면 `AI 매도 판단: <사유>`다. `/api/paper/status`의 `trades`와 FCM 체결 알림 본문
    (`data.reason` 포함), 웹·안드로이드의 🔔 새 매매 내역 팝업·📜 거래 내역이 이 값을 그대로 보여 준다.
  - 매수: 그 계좌의 시장 스크리너 상위 후보(S&P 500 · 코스피 200, 정량 점수·`signals`·재무·뉴스)를 Gemini에
    넘겨 종목·원화 금액을 받는다. **남은 현금을 넘겨 살 수 없고**(요청 금액을 현금으로 자르고 체결 후
    잔고를 다시 검증), 한 종목은 총자산의 **30%**, 최대 **8종목**, 최소 주문 **1만 원**이다.
  - **🧩 섹터 분산(v2.28)**: 같은 섹터는 최대 **2종목**(`PAPER_SECTOR_MAX_POSITIONS`), 섹터 평가금액은
    총자산의 **40%**(`PAPER_SECTOR_MAX_WEIGHT`)까지다. 넘으면 그 매수를 건너뛰거나 남은 여유만큼 금액을
    줄이고 `skipped`에 `섹터 분산 — <섹터> 2종목 보유 중(최대 2종목)` / `… 비중 상한(총자산의 40%) 도달`을
    남긴다. 섹터는 후보 행의 `sector`(S&P 500 GICS · 네이버 업종)에서 먼저 찾고, 보유 종목은 이 프로세스가
    기억한 섹터 → 미국은 S&P 500 표 → 한국은 네이버 업종(6시간 캐시) 순으로 본다. **섹터를 모르는
    종목(`Unknown`)은 제한하지 않는다** — 정보가 없다고 매매를 막지 않는다.
  - **🌡️ 지수 기반 시장 상태(레짐, v2.28)**(`market_regime.py`): 미국은 `^GSPC`(S&P 500), 한국은 `^KS11`
    (코스피) 일봉으로 판정한다. 종가가 20일선보다 **0.5% 넘게 위**이고 최근 5일 수익률이 플러스면
    `bull`, **0.5% 넘게 아래**이고 최근 5일이 마이너스면 `bear`, 그 밖은 `neutral`이다. 하락장에는
    **매수 금액 50%**(`PAPER_BEAR_BUY_SCALE`)·**최대 1종목**(`PAPER_BEAR_MAX_BUYS`)·**현금 35% 유지**
    (`PAPER_BEAR_CASH_TARGET`)를 적용하고, 프롬프트에도 같은 사실을 적는다. 판정은 30분 캐시
    (`PAPER_REGIME_TTL`)이고 **지수 조회 실패·일봉 부족은 중립으로 폴백**해 매매가 멈추지 않는다.
    `/api/paper/status`의 `market_regime`(라벨·20일선 대비·5일 수익률·방어 수치·한 줄 설명)과
    `POST /api/paper/run` 결과의 같은 키로 웹·앱이 "왜 현금을 쥐는지"를 보여 준다.
  - **🧠 AI 매매 복기(v2.28)**: `GET /api/paper/review?market=US|KR`가 `paper_trades`의 **끝난 거래**
    (실현손익이 기록된 매도)만 모아 ① 전체 건수·승률·평균 수익률·총 실현손익 ② 매도 유형별
    (손절·분할 익절·트레일링·AI·수동·기타) ③ **매수 신호별**(정배열·거래량·RSI·기대값·갭·백분위·
    quant 80+/60~79/60미만·후보 1~3위) 표본 수·승률·평균 수익률·실현손익을 돌려준다. 각 매도는 그 종목의
    직전 매수 사유와 짝짓고, 한 거래에 신호가 여럿이면 각 신호에 모두 들어간다. 표본이 0건이면 비율은
    `null`이다(0%와 '표본 없음'을 구분). `paper_review.build_review`는 DB·네트워크를 모르는 순수 함수다.
  - **🏆 랭킹 추이·주간 요약(v2.30)**: `GET /api/paper/leaderboard`의 각 행에 `history`(최근 30일
    일자별 합산 수익률)·`weekly_return_pct`(7일 변화)가 붙고, 응답 최상위에 `weekly_top`(최근 7일 1등)과
    `best_stock`(보유·최근 30일 청산 중 최고 수익 종목-종목명·티커·수익률·닉네임)이 추가된다.
    수익률 스냅샷·최근 매도는 계좌 전체를 **연결 한 번씩**으로 읽는다(`equity_bulk`·`recent_sells_bulk`).
  - **📋 오늘 AI 추천 체크리스트(v2.30)**: 실행이 AI 추천(매수·매도 방향, 추천 기준가, 예약 가이드
    상한 +1%·하한 -1%, 사유, 금액·수량, AI 체결 id)을 `paper_recommendations`에 계좌·날짜·방향·종목 단위로
    남긴다. `GET /api/paper/checklist?market=`, `POST /api/paper/checklist` — 체크/해제, 실제 체결가 기록
    (이미 체결된 매수는 `allow_trade_edit` 계좌에서 체결가 수정, 미체결 추천은 그 가격으로 직접 체결).
  - **🛡️ 실계좌 대비 안전장치(v2.30)**: 계좌 설정 `execution_mode`(`auto`|`top3_approval`)와
    `daily_loss_limit_pct`(0~50, 0=미사용). `top3_approval`이면 자동 실행이 체결 대신 후보 최대 3건을
    `paper_pending_approvals`에 남기고 푸시하며, `POST /api/paper/approvals/{id}/approve|skip`으로
    승인 시점 현재가 체결·건너뛰기를 처리한다. 하루 손실 한도에 닿으면 그날 **신규 매수만** 차단하고
    `/api/paper/status`의 `safety`(daily_loss·blocked·pending_approvals)로 알린다.
    Gemini가 판단한 종목만 산다. **Gemini가 정상 응답하며 `"buys": []`(관망)를 주면 그대로 매수를
    건너뛰고 현금을 보유한다**(뚜렷한 하락장이거나 후보가 모두 부적합할 때). 프롬프트의 매수 지침은
    완화형이라, 기대값이 소폭 마이너스여도 `PAPER_EV_SKIP_PCT`(기본 -1.5%)보다 위이고 점수·추세가 양호하면
    완벽한 조건을 기다리지 말고 1~2종목(후보가 여럿이면 2~3종목)에 비중을 나눠 진입하라고 안내하고,
    관망은 뚜렷한 하락장이나 후보 전부 `EV_SKIP_PCT` 이하 고점 과열·추세 악화일 때만 예외적으로 쓰게 한다
    (고점 추격 차단은 서버가 강제).
    **정량 점수 상위 3종목 균등 배분 폴백**은 Gemini 미설정·호출 예외·해석 실패로 판단 자체를 받지
    못했을 때만 돈다 — 의도한 관망을 폴백 매수로 덮지 않는다. 관망 시 실행 결과 `notes`에 사유가 남는다.
  - 자동 실행: 서버 백그라운드 루프가 **한국 계좌를 15:40 KST**(한국 장 마감 후)·**미국 계좌를 06:20 KST**
    (미국 장 마감 후)에 **계좌별 하루 1회**(`last_run_kr_date`·`last_run_us_date`) 실행한다.
    **늦은 실행 차단**: 예정 시각에서 `AUTO_MAX_LATE_MIN`(기본 120분 = 2시간, `PAPER_AUTO_MAX_LATE_MIN`)을
    넘기면 그날 몫은 건너뛴다 — 한국 15:40~17:40·미국 06:20~08:20 KST 창 안에서만 자동 매매가 돈다.
    서버가 예정 시각에 내려가 있다가 몇 시간 뒤 복구돼도, 장이 한참 지난 시세로 뒤늦게 사고팔지 않는다
    (배당금 입금·월 정기 자동 시드·`trigger="manual"` 수동 실행은 이 제한을 받지 않는다).
    **주말·휴장일에는 자동 실행이 없다**(`paper_trading.is_auto_trading_day` — 한국은 KST 월~금,
    미국은 미국 동부시간 월~금이라 KST 토요일 06:20은 미국 금요일 장 마감으로 정상 실행되고
    KST 일·월요일 06:20은 건너뛴다. **KRX·NYSE/NASDAQ 휴장일**(`market_calendar.py`, 2026~2027)
    도 같은 판정에서 빠져 공휴일엔 자동 매매가 돌지 않는다. 수동 `POST /api/paper/run`은 주말·휴장일에도 돈다). 서버가 그 시각에
    꺼져 있었다면 다시 켜진 뒤 2시간 안에 1회 따라잡고, `PAPER_AUTO=0`으로 끌 수 있으며, `force` 없이 같은 날 다시
    부르면 `skipped: "already_ran_today"`로 건너뛴다. 자동 실행은 `auto_enabled`가 켜진 계좌만 돈다.
  - **📉 14일 ATR 변동성 손절·비중(v2.33)**(`atr.py`): 손절선을 모든 종목 -5% 고정으로 두지 않고,
    종목마다 평소 하루 변동 폭에 맞춘다. 일봉(OHLC)으로 `TR = max(고-저, |고-전일종|, |저-전일종|)`을
    구하고 Wilder 평균으로 **ATR(14)**, 현재가 대비 `atr_pct = ATR / 현재가 x 100`을 낸다.
    **동적 손절선**은 `clamp(-2 x atr_pct, -8.0, -3.0)`(소수 1자리) — ATR 1.5%면 -3.0%, 2.5%면 -5.0%
    (예전 고정값과 같은 지점), 4% 이상이면 -8.0%다. 순수익률(`net_pnl_pct`)이 그 선에 닿으면 전량
    매도하고 `paper_trades.reason`·FCM에 `변동성 손절(-6.2%, ATR 3.1%) 도달 — 수수료·세금 반영 순손익 …`
    로 남긴다. **일봉이 14개 미만이거나 조회가 실패하면 예전 고정 -5%**로 폴백한다(`손절 기준(-5%)` 문구).
    1차 분할 익절(+7%)·트레일링 스탑(고점 -4%p)은 그대로다. **변동성 역가중**은 신규 매수 배정 금액에
    `clamp(2.5 / atr_pct, 0.55, 1.15)`를 곱한다(변동성이 큰 종목은 적게, 안정적인 종목은 조금 더) —
    종목당 30%·최소 주문 10,000원·섹터 2종목/40%·하락장 방어·`민우` 계좌 소액 1주 보정은 같은 순서로
    그대로 지켜진다. 일봉은 `stock_tools.get_history`(30분 캐시, 스크리너 예열과 같은 `6mo`)를 그대로 쓰고 ATR도
    종목별 30분 캐시(`PAPER_ATR_CACHE_TTL`)며, 상태 화면은 **캐시된 값만** 쓰고 빈 종목은 백그라운드 스레드가 하나씩
    채운다(0.1 vCPU에서 상태 조회가 yfinance를 기다리지 않는다). `PAPER_ATR_STOP=0`이면 예전 고정 -5%만.
    `/api/paper/status`·`/api/paper/position/{ticker}`의 각 포지션에 `atr_pct`·`stop_loss_pct`(적용 손절선)가
    실리고, `rules`에 `atr_period`·`atr_stop_mult`·`stop_loss_floor_pct`·`stop_loss_cap_pct`·
    `vol_baseline_atr_pct`·`vol_scale_floor`가 함께 나간다(웹·앱은 `손절선 -6.2% (ATR 3.1%)`로 표시).
  - **🛡️ 하락장 과매도 저점매수 + 빠른 익절(v2.34)**(`dip_entry.py`): 지수가 하락장(`regime == "bear"`)이면
    추세 추종 후보를 **아예 쓰지 않고**, 그 시장 유니버스(S&P 500·코스피 200)의 스크리너 스냅샷에서
    **RSI(14) 35 이하이면서 현재가가 20일선보다 5% 이상 아래**인 종목만 골라 **RSI 낮은 순**으로 넘긴다
    (`PAPER_DIP_RSI_MAX`·`PAPER_DIP_BELOW_MA20_PCT`·`PAPER_DIP_CANDIDATES`). 스크리너가 이미 계산한
    RSI·20일선을 그대로 쓰므로 500종목 재무지표를 다시 받지 않고, 거른 종목만 지표·섹터·정량 점수를 채운다.
    하락장 안전장치는 그대로다(현금 35% 바닥·매수 금액 50%·최대 1종목·5일 재진입 제한). 이런 매수는
    `paper_positions.dip_entry`(1)로 표식되고 사유에 `[하락장 저점반등] 저점 후보 10종목 중 2위 · RSI 26.4 ·
    20일선 -7.2% — …`가 남아 UI·FCM에 그대로 보인다. **저점매수 포지션은 순수익률 +5%에서 전량 익절**한다
    (`PAPER_DIP_TAKE_PROFIT_PCT`, 사유 `빠른 익절 기준(+5.0%) 도달 …` — 복기에서 `저점반등 익절` 유형으로
    따로 센다). ATR 손절선은 그대로 적용되고, +5%가 +7% 분할 익절보다 먼저 걸리므로 분할·트레일링까지
    가지 않는다. **과매도 후보가 하나도 없으면 매수 없이 현금을 보유**하고(`hold: true`, 사유 한 줄)
    실행 `notes`·관망 알림에 이유를 남긴다. `PAPER_DIP_BUY=0`이면 예전처럼 추세 추종 후보를 쓴다.
    자동 실행도 지수 추세를 실제로 본다(`regime_fn=market_regime.detect`) — 후보 함수를 주입했다고
    레짐을 중립으로 두면 하락장 방어·저점매수가 자동 매매에서 통째로 빠졌다.
  - **🤖 자동(장세 맞춤) 전략(v2.35)**: 신규 계좌의 기본 전략(`DEFAULT_STRATEGY`)이 `auto`("자동(장세 맞춤)")다.
    당일 지수 장세(`market_regime.detect`)로 그날의 동작을 고른다 — **상승장(`bull`)은 `momentum`** 조건으로
    후보 선정·매수, **중립장(`neutral`)은 신규 매수 쉼(`hold`)**으로 기존 보유의 매도(손절·익절·트레일링·AI 매도)
    판단만 정상 수행하고 사유 `장세 중립으로 신규 매수 대기`를 남긴다(관망 알림 대상), **하락장(`bear`)은
    `dip_entry` 과매도 저점매수**(RSI≤35·20일선 -5% 이하·+5% 빠른 익절)로 동작한다. 지수 조회 실패 등으로
    판정을 못 한 `available=false` 중립은 market_regime의 원칙대로 매매를 멈추지 않고 기존 규칙(모멘텀)으로
    진행한다(`fallback`). 기존 고정 전략과 기존 계좌의 저장된 전략은 그대로이며 새 계좌·기본값에만 적용된다.
    매수 사유에는 `[자동(장세 맞춤)·상승장 모멘텀]`·`[자동(장세 맞춤)·하락장 저점매수]` 표식이 붙고,
    `/api/paper/status`의 계좌에 `auto_strategy_mode`·`auto_strategy_mode_label`, `/api/paper/review`에
    `strategy`·`strategy_label`, 실행 결과에 `strategy_label`·`auto_strategy_mode`가 실린다. 웹의 AI 전략
    선택에는 `자동(장세 맞춤)`이 맨 앞/기본으로 있고 오늘의 자동 모드를 배너 아래 한 줄로 보여 준다.
  - **📈 수동 계좌 일별 자산 스냅샷(v2.32)**: AI 모드를 끈(수동) 계좌는 `_run_locked`가 `ai_off`로 일찍
    끝나 그동안 일별 수익률 스냅샷이 남지 않았다(차트 선이 끊겼다). 이제 자동 실행 루프가 같은 틱에서
    `snapshot_manual_accounts`로 **그 계좌의 현재 평가액(현금 + 보유 평가액)만** `paper_equity_history`에
    하루 한 번 남긴다. 시점은 그 시장 장 마감 뒤(한국 15:40·미국 06:20 KST)이고 주말·휴장일은 건너뛴다.
    매매 주문·AI 호출·푸시·`last_run_*_date` 갱신은 **전혀 하지 않는다**. 같은 시장의 여러 수동 계좌가
    같은 종목을 들고 있으면 시세는 한 번만 부르고, 이미 오늘 행이 있으면 시세 조회도 하지 않는다
    (계좌를 만들 때 넣는 시드 행 — 현금=총자산·주식 0 — 은 스냅샷으로 치지 않고 다시 쓴다).
    늦은 실행 상한(2시간)은 적용하지 않는다: 주문이 아니라 기록이라 서버가 늦게 깨어나도 그날 기록은 남긴다.
    기록 결과는 헬스 응답 `paper_auto.last_manual_snapshot`(건수·최근 항목)로 확인할 수 있다.
  - API: `GET /api/paper/status?market=US|KR`(그 계좌의 요약·보유 포지션 평가손익·체결 내역·일별 수익률
    추이·자동 실행 일정·`fee_policy` + **두 계좌 비교 요약** `accounts`/`comparison`: 총자산·현금·주식평가액·
    누적손익·수익률%·보유종목수·마지막 실행일),
    `POST /api/paper/configure`(`market`·`initial_cash_krw`·`strategy`·`auto_enabled`·`reset` — 그 계좌에만 적용),
    `POST /api/paper/run`(`market`·`force`, 그 계좌만 매매, 실행 결과 + 갱신된 status). 실행은 한 번에 하나만
    돌고(`_RUN_LOCK`), 자동 실행과 수동 실행이 겹치면 두 번째는 `skipped: "already_running"`을 받는다.
    현금은 `cash_krw + ?`로 원자 증감해 잔고보다 많이 차감하려 하면 체결 전체가 취소된다
    (포지션·체결이 반쪽만 남지 않는다).
  - **status 응답 속도**: 두 계좌의 화면 데이터를 `paper_store.snapshot`으로 **DB 연결 1회**로 읽고,
    환율·보유 종목 시세를 **병렬**로 받아 한 벌의 평가 스냅샷을 만든 뒤 `PAPER_STATUS_TTL`(기본 25초)
    동안 재사용한다. 미국↔한국 탭을 오가면 즉시(캐시 적중 시 1ms 미만) 응답하고, 25초가 지나도
    `PAPER_STATUS_MAX_STALE`(기본 900초) 안의 캐시가 있으면 **바로 내려주고** 뒤에서 새로 채운다
    (`PAPER_STATUS_STALE`(기본 180초)은 진단용 기준값 — 그 안이든 밖이든 만료된 값은 기다리지 않는다.
    0 이하로 두면 옛 값 재사용을 끈다). 밤새 묵은 값처럼 상한을 넘긴 것만 이번 요청에서 다시 만든다.
    `run`·`configure`(초기화 포함)는 캐시를 즉시 버려 매매 직후엔 항상 최신 값이다. 서버 기동 뒤에는
    20초 뒤부터 `PAPER_STATUS_WARM_INTERVAL`(v2.27부터 기본 180초)마다 **최근 72시간 안에 접속한**
    유저의 상태 스냅샷을 백그라운드에서 새로 채워 두므로(최대 `PAPER_STATUS_WARM_USERS`명, 메모리
    hard 한도 안에서) 앱을 언제 열어도 기다리지 않는다(가장 오래된 값도 3분 안쪽, 그보다 묵은 값은
    stale-while-revalidate로 먼저 내려주고 뒤에서 갱신). 12명 전부를 1분마다 다시 데우던 v2.26까지는
    Render 0.1 vCPU에서 예열이 앱 첫 진입과 CPU를 다투었다 — 대상을 최근 접속 유저로 줄이고 주기를
    늘려 그 경합을 없앴다(`PAPER_STATUS_WARM_ACTIVE_HOURS`). 계좌 id도 받은 스냅샷에서 찾아
    status 한 번에 계좌 보장 쓰기(`account_id_for`)를 한 번 더 하지 않는다.
    두 계좌의 계좌·보유·체결·스냅샷은 **한 문장씩** 읽어(윈도 함수로 계좌별 LIMIT) 원격 DB 왕복도
    9번에서 6번으로 줄였다. 응답의 `cache`(적중·나이·TTL)와
    `timings`(DB·환율·시세·전체 ms)로 어느 단계가 느린지 바로 알 수 있다. 예전에는 status 한 번에
    연결을 14번 열어 탭 전환마다 **약 19초**를 기다렸다(렌더→Neon 연결 1회가 1초 안팎).
    설정 저장(`configure`)·계좌 초기화(`reset`)도 계좌 준비·삭제·갱신을 **연결 1회**로 처리해
    예전에 비해 절반 아래로 줄였다.
  - 저장: 기존 `recommendations`(성적표) 테이블은 그대로 두고 `paper_account`·`paper_positions`·
    `paper_trades`·`paper_equity_history` 네 테이블을 새로 만든다(`DATABASE_URL`이 있으면 PostgreSQL,
    없으면 같은 SQLite 파일). 세 테이블 모두 `account_id`를 갖고 유니크는 `(account_id, ticker)`·
    `(account_id, date)`다. 예전 단일 계좌 DB는 기동 시 `account_id`·`market_scope` 컬럼을 더하고
    유니크를 계좌별로 바꾸며, 이미 쌓인 계좌·체결·스냅샷을 **미국 계좌(1)**로 옮긴다(지우지 않는다).
    `paper_trades.fee_krw`도 같은 방식으로 더해 예전 체결은 0으로 읽힌다.
  - 웹 UI 상단에 **🤖 AI 모의투자** 탭: 맨 위 **🇺🇸 미국 vs 🇰🇷 한국 비교 카드**(총자산·수익률·손익·현금)와
    계좌 전환 탭, 그 아래 총 자산·총 수익률·시드머니 카드, **🌡️ 시장 상태 배지**(v2.28 — 상승장·중립·
    하락장과 20일선 대비·최근 5일 수익률, 하락장이면 현금·매수 축소 값), 시드머니/전략/자동 실행 설정과
    계좌 초기화, `▶ 지금 AI 매매 1회 실행`, 보유 종목 표(수량·평단가·현재가·평가손익·**매도 시 순손익**·AI 사유),
    최근 매매 내역(**수수료·세금** 열), 적용 중인 수수료·세금 기준 안내, 수익률 추이 차트(Recharts),
    **🧠 AI 매매 복기** 아코디언(v2.28 — 계좌별 승률·평균 손익·매도 유형별·매수 신호별 표본 수),
    **🏆 랭킹 추이/주간 1등·최고 수익 종목**(v2.30), **📋 오늘 AI 추천 체크리스트**(v2.30 — 체크+실제 체결가),
    **📝 Top 3 승인 대기**(v2.30 — 승인 체결·건너뛰기), 설정 안의 **실행 모드·하루 손실 한도**(v2.30).
  - **체결 푸시 알림(FCM)**(`fcm.py`): 매수·매도가 체결되면 **DB 커밋 직후** 등록된 안드로이드 기기로
    알림이 간다(1초 컷). 알림만 봐도 어느 계좌인지 알 수 있게 제목에 `[미국]`/`[한국]`, 본문 앞에
    `미국 계좌 · `를 붙인다. 단건은 `🤖 [한국] AI 매수 체결 · 현대글로비스` /
    `한국 계좌 · 1주 · ₩201,470 (수수료 ₩30)`, 매도는 `순손익 +₩12,300 (+4.2%)`(수수료·세금·환차 반영
    순손익), 다건은 `🤖 [미국] AI 모의투자 3건 체결` / `미국 계좌 · 엔비디아 외 2건 매수 · 총 ₩…`.
    `data`에 `{"screen":"paper","market":"KR"}`을 넣어 알림을 탭하면 앱이 🤖 AI 모의투자 화면의
    그 계좌로 열린다.
    - 키는 **환경변수 `FIREBASE_SERVICE_ACCOUNT_JSON`**(JSON 문자열 전체 또는 base64) 또는
      `FIREBASE_CREDENTIALS_PATH`(파일 경로)로만 넣는다. 서비스 계정 JSON은 `.gitignore`의
      `*firebase-adminsdk*.json`·`*service-account*.json`으로 커밋을 막아 두었다.
    - 키가 없거나 초기화에 실패해도 서버는 살아 있고, 발송만 `configured:false`로 건너뛴다(매매는 정상).
      발송은 별도 스레드에서 최대 12초만 기다려 FCM이 느려도 실행 락을 붙잡지 않는다.
    - `UnregisteredError`·`InvalidArgumentError`(앱 삭제·재설치·토큰 회전) 토큰은 `paper_fcm_tokens`에서
      자동 삭제한다. 토큰은 계좌 초기화(`reset`)에도 남는다(기기 등록은 계좌와 별개).
    - API: `POST /api/paper/fcm/register`(`{"token":"...","platform":"android"}`, `enabled:false`면 삭제),
      `DELETE /api/paper/fcm/register?token=...`(토큰 생략 시 전체 삭제), `GET /api/paper/fcm/status`,
      `POST /api/paper/fcm/test`(등록 기기로 테스트 푸시 1건, 체결·계좌에는 영향 없음).
      토큰은 `paper_fcm_tokens`(token PRIMARY KEY, platform, updated_at) 테이블에 저장된다.
- Yahoo Finance `t.info`가 서버 IP에서 막히면(429/401) **SEC EDGAR 공시(XBRL)** 에서
  PER·매출성장률·영업이익률·부채비율을 계산해 채운다(API 키 불필요).
- SEC 공시에도 값이 없으면(예: us-gaap 태그가 없는 외국 ADR `TSM`) **Finnhub**
  `stock/metric`에서 마지막으로 보완한다(`FINNHUB_API_KEY`, `FINN_API_KEY` 중 하나 필요).
  우선순위는 **Yahoo → SEC EDGAR → Finnhub**이며, 앞 단계가 이미 채운 지표는
  다시 조회하지 않는다. Finnhub 응답은 6시간 캐시(실패 15분)로 무료 쿼터를 아낀다.
  응답의 `financials_source`가 `sec_edgar`, `finnhub`, `sec_edgar+finnhub` 등이면
  그 경로로 보완된 행이다.
  `SEC_EDGAR_FALLBACK=0`, `FINNHUB_FALLBACK=0` 환경변수로 각각 끌 수 있다.
- **응답 지연 방어(2026-11 최적화)**: `/api/screen`이 30~108초 걸리던 원인은 ① Render 같은
  데이터센터 IP에서 Yahoo `t.info`가 429/401로 막히는데도 종목마다 30초씩 기다린 것, ② 이미
  받아 둔 6개월 일봉을 15종목이 다시 받은 것이었다. 지금은 이렇게 막는다.
  - **한국 종목은 Yahoo `t.info`를 아예 부르지 않는다**(`.KS`/`.KQ` → 네이버 금융 직행).
  - **전역 회로 차단기**: `t.info`가 429/401/crumb/타임아웃으로 **2회 연속** 실패하면 종목과
    무관하게 **30분 동안 전역으로** `t.info`를 건너뛰고 곧바로 SEC EDGAR → Finnhub로 간다
    (빈 응답은 그 종목 문제일 수 있어 3회까지 본다). 뉴스도 같은 규칙으로 우회한다.
  - **벽시계 타임아웃**: `t.info` 6초 · 뉴스 5초 · 6개월 일봉 8초. yfinance는 요청마다만
    타임아웃이 있어 한 호출이 수십 초를 잡아먹을 수 있었다.
  - **프리 스캔 일봉 재사용**: `yf.download`로 500/201종목을 받을 때 그 일봉을 히스토리 캐시에
    넣어 두고(`prime_history`, 스냅샷 수명 70분), 발굴된 15종목의 지표·차트가 **재다운로드 0회**로
    끝난다. 종목 병렬도는 6 → 8(`MAX_FETCH_WORKERS`).
  - **Gemini**: `gemini-3.5-flash-lite`(빠른 lite 모델) 그대로, 시도당 25초 상한
    (`GEMINI_TIMEOUT_MS`, 기본 30000ms) + 최대 3회(503 과부하만 짧게 재시도). 사고(thinking)는 꺼 둔다(`GEMINI_THINKING_BUDGET=0`) —
    켜져 있으면 15종목 배치가 25초를 넘겨 504로 폴백되던 것을 확인했다. 타임아웃은 재시도하지
    않고 바로 정량 점수 폴백으로 간다(대기가 두 배가 되지 않게).
  - 응답의 `analysis_model`에 실제로 해설을 만든 모델이 담긴다(폴백이면 null).
  - 응답의 `timings`(ms)에 단계별 소요 시간이 담긴다 — `discovery_ms`(발굴·프리 스캔) ·
    `rows_ms`(지표+실시간 병렬) · `realtime_ms`(실시간 시세 구간) · `overlay_ms`(가격 적용) ·
    `news_ms`(상위 뉴스) · `gemini_ms` · `charts_ms` · `total_ms`.
  - **실시간 현재가**(`realtime_quotes.py`): 지표·재무는 30분 캐시 그대로 두고 `price`만 덮어쓴다.
    한국 종목은 네이버 금융 `polling.finance.naver.com`(여러 코드를 한 요청으로), 미국 종목은
    **정규장이면 Finnhub `/quote`**(병렬 8·분당 50회 자체 상한)를 쓰고, **프리·애프터마켓·주말에는
    네이버 해외주식 `overMarketPriceInfo.overPrice` → Yahoo v8 chart 메타의 시간외 마지막 체결가**
    (`extended_quotes.py`)를 우선한다 — Finnhub는 정규장 종가만 주므로 한국 낮에는 토스증권 같은
    시간외 시세와 어긋났다(예: SKHY 103.57 vs 106.30, MNST 43.69 vs 43.27). 두 소스는 동시에
    조회하고, 각 소스 장애는 그 소스만 비우며 소스별로 3회 연속 실패 시 10분 쉰다.
    최종 15종목·성적표·상세 화면에서만 호출하며 프리 스캔(500/201종목)에는 쓰지 않는다.
    캐시는 10~30초 — 같은 요청의 중복 호출만 막고 새 조회에는 최신 체결가가 반영된다.
    실패는 조용히 일봉 종가로 폴백하고 응답에 `price_source`
    (`naver_realtime` | `finnhub_quote` | `naver_prepost` | `yahoo_prepost` | `naver_quote` | `yahoo_quote` | `daily_close`)를 남긴다.
    `REALTIME_PRICE=0`(전체)·`EXTENDED_QUOTES=0`(시간외 계층만)으로 끌 수 있다.
    시간외 계층은 소스별로 3회 연속 실패하면 10분 쉬고, 헬스 `extended_quotes`에 그 상태가 나온다.
  - **AI 분석 10분 캐시**: 같은 `(mode, 전략, 조건, 종목 묶음)` 요청이 10분 안에 다시 오면
    Gemini를 부르지 않고 분석(`market_note`·`top_picks` 이유)을 재사용한다(`analysis_cached: true`,
    `timings.gemini_ms = 0`). 재사용해도 `price`·`price_source`는 **매번 새로 조회**해 덮어쓰므로
    화면의 현재가는 항상 최신이다. Gemini 실패 폴백은 60초만 캐시해 다음 호출에서 정상 분석을
    다시 시도한다(`ANALYSIS_CACHE_TTL`·`ANALYSIS_FALLBACK_TTL`).
  - **뉴스는 상위 5종목만**: 정량 점수 상위 `NEWS_TOP_N`(기본 5) 종목만 뉴스를 조회해 프롬프트에
    넣고 나머지는 `news: []`로 둔다. 프롬프트도 필요한 지표 필드만 담도록 간결화했다(출력 JSON
    스키마는 그대로).
  - `GET /`의 `yahoo_guard`에 `t.info`/뉴스 우회 상태(`blocked`·`remaining_sec`·`fail_streak`)와
    프리 적재된 일봉 캐시 개수가 나온다(병목이 다시 생기면 여기서 바로 보인다).
- `GET /` 헬스 응답에 배포 커밋(`build`)과 Finnhub 키 설정·마지막 오류(`finnhub`),
  저장소 종류(`storage_backend`), 실시간 시세 스위치(`realtime`), AI 분석 캐시 상태
  (`analysis_cache`: 개수·TTL)를 노출한다. 키 본문은 나오지 않고 설정 여부·이름·길이만 보인다.
  `errors_recent`에는 최근 처리되지 않은 예외 10건이 `{at, error_id, type}`으로만 남는다
  (2026-11-30: 예외 문구·요청 경로는 공개하지 않는다 — 원문은 서버 로그에 같은 `error_id`로 있다).
- **NaN 안전(2026-11 사고 수정)**: 야후가 한국 종목 일봉의 마지막 행을 OHLC 전부 NaN인
  자리표시자 행으로 내려줄 때가 있다. 그대로 쓰면 현재가·이평선·RSI가 NaN이 되고, JSON은
  NaN을 표현하지 못해 `/api/screen`이 평문 500이 됐다. 지금은 ① `get_history`가 종가 없는
  행을 걸러 내고 ② 응답 경계(`SafeJSONResponse`)가 NaN/inf를 `null`로 정화하며 ③ 처리되지
  않은 예외는 `{"detail":"internal_error","error_id":"..."}` JSON 500으로 돌려준다.
- **AI 폴백**: Gemini 호출·응답 파싱이 2회 모두 실패해도 500이 아니라 200으로,
  서버 정량 점수(`quant_score`·`signals`)만으로 만든 요약을 돌려준다. 이때 응답의
  `analysis_source`가 `fallback`, `analysis_note`에 사유가 담긴다(정상은 `gemini`·빈 문자열).

## 🎯 단일 종목 전용 (v2.36)

모의투자는 AI가 여러 종목을 가상 계좌로 사고팔고, 성적표는 추천이 맞았는지만 본다. 실제로 한 종목
(SK하이닉스 `000660.KS`, 그 ADR `SKHY`, 삼성전자 등)을 들고 있는 사람이 알고 싶은 것은 "이 종목을
**어떤 규칙으로** 사고팔아야 하고 **오늘 얼마치** 사거나 팔아야 하나"다. `single_stock.py`와
**🎯 단일 종목** 탭이 그 한 종목만 떼어 낸다. **AI(LLM)는 쓰지 않는다** — 가격·이동평균·RSI·ATR·
ADR 프리미엄 공식만 쓰므로 토큰 비용 0원이고 판단이 날마다 말을 바꾸지 않는다.

### 규칙 4종(+ADR 프리미엄 스윙)

| 키 | 화면 이름 | 동작 |
| --- | --- | --- |
| `auto_regime` | 장세 자동 | 상승장=정배열 모멘텀(+7% 1차 익절 뒤 트레일링) / 중립=신규 매수 쉼 / 하락장=과매도 저점(RSI≤35 & 20일선 -5% 이하, +5% 분할 익절) |
| `trend_trailing` | 추세 트레일링 | 정배열 진입, **익절 상한 없이** +5% 이후 고점 대비 -4%면 전량, ATR 손절 |
| `dip_swing` | 저점 스윙 | 장세 무관 과매도 진입, +5%에서 1/3씩 분할 익절(+15%부터 절반), ATR 손절 |
| `buy_hold` | 단순 보유 | 사고팔지 않음 — 스윙이 안 맞는 종목의 기준선 |
| `adr_premium` | ADR 프리미엄 스윙 | 본주가 있을 때만: `프리미엄% = ADR ÷ (본주 × 비율 ÷ 환율) − 1`, 저프리미엄(기본 +25% 이하) 분할 매수 / 고프리미엄(기본 +45% 이상) 1/3 매도, +60%부터 절반 |

ATR 손절선은 모의투자와 같은 `clamp(-2 × ATR%, -8%, -3%)`이고, 수수료·세금도 같은 표를 쓴다
(한국 매수 0.015%·매도 0.195%, 미국 0.15%). `SKHY`는 원주 1주를 DR 10주로 쪼갠 ADR이라 비율이
`0.1`이다 — 2026-12-14 기준 본주 1,199,000원 · 환율 1,320.38원이면 적정가 `$90.81`, `$127.97`은
프리미엄 `+40.9%`다.

### 백테스트

`POST /api/single-stock/backtest` `{ticker, period:"1y"|"5y", base_ticker?, adr_ratio?, ...}` →
규칙별 `total_return_pct`·`mdd_pct`·`win_rate_pct`·`trades`와 `best`(수익률 − |MDD| × 0.5가 가장 큰
규칙). 장세는 그 시장 지수(`^GSPC`·`^KS11`)의 20일선·5일 수익률로 매일 다시 판정하고, ADR은 본주
일봉과 `KRW=X` 환율을 날짜에 맞춰(직전 값) 붙여 프리미엄 시계열을 만든다.
**메모리**: 종목 1~2개의 일봉만 받아 계산하고 곧바로 `del` + `gc.collect()`로 놓아 주며,
`(티커, 기간, 본주, 비율, 기준)`당 1시간 LRU(최대 20건)로 1년↔5년을 오가도 다시 받지 않는다.

### 오늘의 판단 · 자동 분할 주수

`POST /api/single-stock/evaluate` `{id}`(또는 파라미터 직접) → `action`(`BUY`/`SELL`/`HOLD`),
`recommended_qty`·`recommended_amount_krw`·`recommended_pct`, `order_kind`, `reason`, `metrics`(5·20·
60일선·RSI14·ATR%·손절선·60일 고점 대비), `regime`, `adr`(프리미엄·적정가·존·`base_price_source`), `position`(평가액·
평가손익·비중·남은 현금). **매수·매도 비율을 사람이 넣지 않아도 시스템이 몇 주를 사고팔지 정한다.**
ADR 프리미엄의 본주 가격은 실시간 시세(네이버)를 먼저 쓰고, 실패할 때만 일봉 마지막 종가로
폴백한다 — 09:10 재점검이 한국 본장에 반영된 값을 쓰도록 하기 위해서다.

| 상황 | 종류 | 주수 |
| --- | --- | --- |
| 손절선(ATR) 이탈 · 트레일링 이탈 | `stop` · `trailing` | **전량** |
| 강한 과열 — 수익 ≥ +15% 또는 ADR 프리미엄 ≥ 매도 기준 +15%p | `strong` | **절반**(1주면 전량) |
| 일반 익절 — +5%/+7% 목표, ADR 프리미엄 ≥ 매도 기준 | `trim` | **1/3**(최소 1주 · 4주면 1주=25%) |
| 강한 저점 — RSI ≤ 30 또는 20일선 -10% 이하, ADR 프리미엄 ≤ 매수 기준 -10%p | `fresh_strong`(보유 0주) · `strong`(보유 중) | 남은 현금의 **절반** |
| 일반 매수 신호 — 정배열·과매도·프리미엄 기준 이하 | `normal` | 남은 현금의 **1/3**(최소 주문 1만 원) |
| 평단보다 0.5% 이상 더 빠진 강한 저점(보유 중) | `strong` 추가 매수 | 남은 현금의 절반 |

한국은 정수 주(내림), 미국은 소수 4자리까지 매수하고 매도는 정수 주로 내린다. 보유 0주 + 강한
신호의 비율은 **50%**다 — 1년·5년 실측(000660.KS·SKHY·005930.KS·AAPL, 규칙 3종)에서 위험 대비
합산 점수가 50% 251.0 vs 100% 164.2였고(000660 1년 장세자동 +36.9%/-20.7% vs +17.8%/-37.6%),
낙폭이 절반 안팎으로 줄었다. 트레일링 기준 고점(`peak_price`)은 점검할 때마다 갱신한다.

같은 규칙(`exit_kind`·`entry_kind`·`split_sell_qty`·`split_buy_qty`)을 **백테스트가 그대로 쓰므로**
화면에 보이는 "1주 분할 매도"와 표의 성적이 어긋나지 않는다. 백테스트 결과에는 `final_shares_ratio`
(초기 전액 매수 대비 주수 배율)와 `final_cash_pct`가 더해진다.

### 알림 — 종목별 ON/OFF · 푸시 내용

`notify_enabled`(기본 `true`)는 종목별 **푸시 알림 스위치**다. `enabled`(자동 점검 자체)와 별개라
점검은 계속 돌면서 알림만 끌 수 있다. `false`면 `check_config`·`run_check`가 FCM을 보내지 않는다.
푸시 제목·본문에는 이번에 계산한 **주수·비율·금액·핵심 사유**가 들어간다.

```
[단일종목] SKHY 1주 매도 추천 (25%)
현재가 $132.50 · 프리미엄 +46.2% → 1주 분할 매도 권장 (≈₩166,000)
```


### 자동 점검 · 푸시 · 실행 어댑터

- `single_stock.start_auto()`가 5분마다 시장별로 하루 한 번(**한국 15:40 · 미국 06:20 KST**,
  휴장일 제외, 2시간 늦으면 건너뜀) 등록 종목(`enabled=1`)을 평가하고 `BUY`/`SELL`이면
  `fcm.py`로 그 주인의 기기에 푸시한다(`screen: "single"`). 같은 날 같은 신호는 다시 알리지 않는다.
  `SINGLE_AUTO=0`으로 끈다.
- **ADR 프리미엄 오전 재점검(09:10 KST)**: `adr_premium` 종목만 **한국 거래일** 평일 09:10 KST에
  한 번 더 평가한다 — 06:20에는 본주가 전날 종가로 멈춰 프리미엄이 부풀려 보이므로, 한국 본장이
  열린 뒤의 본주 실시간 시세와 ADR 시간외 시세(Yahoo `includePrePost`·네이버 해외주식)로 프리미엄을
  다시 계산해 `BUY`/`SELL`이면 푸시한다. 이 슬롯은 같은 날 06:20 푸시와 별개로 **슬롯 하루 한 번**만
  알린다(`last_push_slot`에 `ADR_AM:날짜` 기록). `auto_status()`의 `adr_am_run_at`이 `09:10`이다.
- `execute_signal(config, signal)` — `signal_only`(기본, 신호만) / `kis_real`(기존 `broker.py` 한투
  어댑터 훅 — 키·연동 코드가 없으면 **주문을 보내지 않고 사유만 기록**) / `webhook`(JSON POST,
  사설망 주소는 SSRF 방어로 거절). 실주문은 `broker.OrderGuard`(킬 스위치·1회/1일 한도·중복 차단·
  드라이런)를 그대로 지난다.

### 저장 · API

`single_stock_configs` 테이블(유니크 `(user_id, ticker)`, `DATABASE_URL`이 있으면 PostgreSQL ·
없으면 같은 SQLite 파일)과 아래 API. 인증은 모의투자와 같은 `X-Paper-User-Token`(닉네임 + PIN)이고
토큰이 없으면 401이다.

- `GET /api/single-stock/list` — 등록 종목 + 실시간 현재가·평가액·수익률·비중·남은 현금·최근 판단
- `GET /api/single-stock/rules` — 규칙 숫자·라벨(앱 셀렉트용)
- `POST /api/single-stock/save` — 등록·수정(지정한 필드만 바뀜)
- `DELETE /api/single-stock/{id}` — 삭제
- `POST /api/single-stock/backtest` · `POST /api/single-stock/evaluate` · `POST /api/single-stock/check`

웹은 상단 **🎯 단일 종목** 탭(`frontend/src/SingleStock.jsx`), 안드로이드는 드로어 **🎯 단일 종목**
(`SingleStockScreen.kt`)에서 같은 기능을 쓴다. 테스트는 `tests/test_single_stock.py`(지표·백테스트
4종+ADR·분할 주수·캐시·판단 수량 계산·푸시 문구·알림 ON/OFF·실행 어댑터 3종·CRUD·API).

## 🔨 경매 게임 (v2.21)
- **모의투자와 완전히 분리된 별도 계좌**다. 경매 계좌(`auction_accounts`)는 유저마다 **원화 시드 100만 원 +
  달러 \$0**으로 시작하고, 현금·보유주식·거래내역·랭킹이 `paper_account`(미국·한국 계좌)와 절대 섞이지
  않는다. 로그인(닉네임 + 4자리 PIN)과 FCM 기기 토큰만 모의투자와 공유한다.
- **하루 3품목 동시 오픈 · 국장/미장 완전 랜덤**: 코스피 200과 S&P 500을 합친 전체 풀에서 서로 다른
  3종목을 뽑는다(국장만·미장만·혼합 모두 가능, 전날 출품 종목 제외). 슬롯은 1~3.
  - 국장 🇰🇷: 통화 KRW, 실제 주가 기준 15만 원 안팎 묶음, **원화 지갑(`cash_krw`)으로 입찰**(호가
    1,000원). 시작가는 실제 가치(주가×수량)의 **50~80%**에서 1,000원 단위로 뽑아 언제나 실제
    가치보다 싸다. 시세를 못 받은 날만 4만~25만 원에서 임의로 뽑는다.
  - 미장 🇺🇸: 통화 USD, 실제 주가 기준 \$110 안팎 묶음(1~5주), **달러 지갑(`cash_usd`)으로
    입찰**(호가 \$1). 시작가는 실제 가치의 **50~80%**에서 \$1 단위로 뽑는다. 시세를 못 받은 날만
    \$30~\$200에서 임의로 뽑는다. 1주가 \$300을 넘는 초고가주는 시드로 겨루기 어려워 출품에서
    건너뛴다.
  경매 중에는 실제 시세를 보내지 않고, 낙찰 뒤 보유 주식에서 실제 현재가를 본다.
- **공개 경쟁 입찰**: 첫 입찰은 시작가 이상, 이후는 현재 최고가 + 호가 단위 이상. 입찰가는 즉시
  **그 통화 지갑에서 예치(차감)** 되고 더 높은 입찰이 들어오면 직전 최고가 입찰자에게 **즉시 반환**된다.
  가용 = 그 지갑 잔액 + (내가 최고가라면 예치해 둔 금액). 마감 시 최고가 입찰자 낙찰(0명이면 유찰).
  예치·반환·기록은 **한 트랜잭션**(Postgres 행 잠금 + 프로세스 쓰기 직렬화)으로 처리한다.
- **원화 ↔ 달러 환전**: `POST /api/auction/exchange`가 실시간 USD/KRW(모의투자와 같은 소스)에 스프레드
  **0.05%**(모의투자 미국 계좌와 동일)를 적용해 즉시 환전한다. 이력은 `auction_exchanges`에 남고,
  응답에 적용 환율·수수료·받은 금액·새 잔액이 들어간다.
- **낙찰 후 실제가 평가·매도**: 국장은 원화(수수료 0.015% + 거래세 0.18%), 미장은 달러(수수료 0.1%)로
  지갑에 입금한다. 미장 보유는 실제 달러 현재가 × 현재 환율로 원화 환산 손익을 계산한다.
  경매 랭킹 총자산 = 원화 + 달러×환율 + 보유 평가액(미장 환산).
- **자동 스케줄**: 기본 매일 **09:00 ~ 18:00 KST**. 백그라운드 루프(`AUCTION_TICK_SEC`, 기본 30초)가
  마감 시각이 지난 라운드를 정산하고 그날 3개가 없으면 채우며, 서버가 재시작되면 DB 상태로 놓친
  오픈·마감을 복구한다(`GET /`의 `auction_scheduler`).
  루프는 30초마다 돌지만 **DB는 꼭 필요할 때만 읽는다**(v2.37, 아래 🪫 DB 절전) — 오늘의 오픈·마감
  시각과 열린 라운드의 마감 시각을 메모리에 두고, 마감이 지난 라운드가 있거나 오픈 창에 처음
  들어왔을 때만 조회한다. `/`의 `auction_scheduler.cache`가 그 사본 상태다.
- **관리자(`is_admin`)**: 오픈·마감 시각 저장, `🔨 지금 경매 3개 열기`(부족분 채움), `⏱️ 진행 중 전체/개별
  즉시 마감`, `🗑️ 경매 게임 전체 초기화`(`POST /api/auction/admin/reset` — 모든 경매 계좌를 시드로 되돌리고
  라운드·입찰·보유·체결·환전만 삭제, 오픈·마감 시각과 모의투자 계좌·계정·성적표는 유지).
- **낙찰 알림(FCM)**: 국장 `{종목명} {수량}주 — ₩{낙찰가}원`, 미장 `{종목명} {수량}주 — ${낙찰가}`.
- API: `GET /api/auction/state` · `POST /api/auction/bid`(`amount` 또는 `amount_krw`) ·
  `POST /api/auction/exchange` · `POST /api/auction/sell` ·
  `POST /api/auction/admin/{settings,open,close,reset}`(관리자 403) ·
  `POST /api/presence/{ping,leave}`(🟢 접속 표시).

## 🪫 DB 절전 — 백그라운드 스케줄러 폴링 최소화 (v2.37)
- **무슨 일이 있었나**: 백그라운드 루프들이 각자 다른 주기(30초·5분·3분)로 DB를 깨우는 바람에
  무료 PostgreSQL(Neon `100 CU-hrs/월`)이 한 번도 잠들지 못하고 18일 만에 소진됐다(DB 잠금).
  지급·알림은 그대로면서 **"아무 일도 없는 시간"에 DB를 안 읽는 것**이 목표다.
- **경매 스케줄러(`auction.py`)**: 30초마다 열린 라운드·시간 설정을 다시 읽지 않는다. 메모리 사본
  (`settings`·열린 라운드의 `ends_at`·오늘 몫을 열었는지)으로 판단하고, **마감이 지난 라운드가 있거나
  오늘 몫을 아직 안 열었는데 오픈 창에 들어왔을 때만** DB를 본다. 기동 직후 첫 tick, 관리자
  시간 저장·수동 오픈·수동 마감·전체 초기화 직후에만 사본을 다시 읽거나 그 자리에서 맞춘다
  (`GET /`의 `auction_scheduler.cache` = `{ready, open_rounds, opened_date, loaded_at}`).
- **모의투자 자동 실행(`paper_trading.py`)**: `auto_window_markets()`가 시각만으로 실행 창(한국
  15:40~17:40 · 미국 06:20~08:20 KST, 휴장일 제외)을 먼저 계산한다. 창 밖이면 유저 표·계좌 표를
  아예 읽지 않는다(전에는 유저마다 `ensure_accounts`를 부른 뒤에 시각을 봤다).
  월 정기 자동 시드는 5분마다가 아니라 `PAPER_GRANT_CHECK_SEC`(기본 1시간)에 한 번 계좌를 본다.
  수동 계좌 자산 스냅샷도 오늘 몫을 이미 남긴 시장은 `accounts_bulk` 전에 빠진다.
- **상태 스냅샷 예열(`paper_trading._warm_recent_activity`)**: 이 프로세스에 최근
  `PAPER_STATUS_WARM_IDLE_SEC`(기본 900초) 동안 앱 요청(하트비트 포함)이 없으면 예열을 건너뛴다
  — 아무도 안 보는 밤에 3분마다 스냅샷을 다시 만들지 않는다. 앱을 열면 바로 다시 돈다.
  판단은 `presence.last_activity()`(프로세스 메모리)만 보므로 확인 자체도 DB를 쓰지 않는다.
- **배당·단일 종목**: 배당 점검은 원래 `PAPER_DIVIDEND_PROCESS_TTL`(1시간)에 한 번, 단일 종목 자동
  점검은 슬롯 시각(15:40·06:20·09:10)에만 DB를 읽는다 — 바꿀 것이 없었다.
- **결과**: 거래 창 밖에서 백그라운드가 DB를 깨우는 간격이 수 분 → 1시간(배당·시드 점검)으로 늘고,
  경매는 아무 일도 없는 tick에 0회. 무료 DB가 유휴 상태에서 잠들 수 있다.

## 브로커 구조 (모의투자 → 실계좌)
- **주문은 전부 `broker.py`의 어댑터를 지난다.** 전략·후보·현금 한도 같은 판단은
  `paper_trading`에 그대로 두고, 체결만 `BrokerAdapter`(`place_buy`·`place_sell`·`get_balance`·
  `health`) 뒤로 뺐다. 기본값 `BROKER_MODE=paper`는 기존 AI 모의투자와 **100% 동일**하게 돈다
  (수수료·증권거래세·환차·수량 단위·현금 방어선은 예전 체결 엔진이 그대로 계산).
- **실계좌 자리**: 한국투자증권(`kis`)·토스증권(`toss`)·미래에셋증권(`mirae`) 어댑터를 미리
  두었다. 키가 없거나 구현 전이면 어떤 주문도 나가지 않고 `broker_not_configured`를 돌려준다.
- **실주문 안전장치 `OrderGuard`**: 킬 스위치(`REAL_TRADING_ENABLED`, 기본 꺼짐) · 1회/1일
  **매수** 상한(`REAL_ORDER_MAX_KRW` 10만원 / `REAL_DAILY_MAX_KRW` 100만원) · 중복 주문 차단
  (`run_id`·시장·방향·종목) · 드라이런(`REAL_DRY_RUN`, 기본 켜짐). 1일 누적·중복 키는
  `broker_guard.json`에 남아 서버가 재기동돼도 유지된다.
- **실계좌 모드에서는 모의투자 실행기를 돌리지 않는다**(`skipped: live_broker_not_wired`) —
  가짜 시드머니로 실주문을 내는 사고를 막고, 오늘 몫도 소모하지 않는다.
- `GET /`의 `broker` 블록에 모드·실계좌 여부·킬 스위치·한도·어댑터별 키 설정 여부가 나온다
  (키 본문은 없음). 붙이는 방법과 전환 체크리스트는 [`docs/BROKER_INTEGRATION.md`](docs/BROKER_INTEGRATION.md).

## 실행 방법
1. 백엔드: `pip install -r requirements.txt` 후 `GEMINI_API_KEY` 설정 → `python -m uvicorn api:app --reload --port 8000`
2. 프론트: `cd frontend && npm install && npm run dev`
3. 테스트: `python -m unittest discover -s tests` (지표·스코어링·캐시/폴백·추천 성적표·저장 백엔드·API 계약·한국 주식/코스피 200·NaN 안전/폴백·지연 가드·AI 모의투자(두 계좌 분리·수수료·세금·환차·마이그레이션)·FCM 체결 푸시·메모리 가드(RSS/한도·슬롯 직렬화·프리워밍 단계 락·캐시 상한)·브로커 어댑터/실주문 안전장치(킬 스위치·1회/1일 한도·중복 주문·드라이런·재기동 영속)·닉네임+PIN 멀티 유저(PIN 해시·토큰·계좌 분리·랭킹·관리자 전용 브로커)·자동 실행 멀티 유저 검증·스케줄러 DB 폴링 최소화(경매 메모리 사본·시간창 게이팅·월 시드 주기·예열 유휴 게이트), 1,579개)

## 환경변수
| 이름 | 설명 |
| --- | --- |
| `GEMINI_API_KEY` | Gemini 호출 키(필수) |
| `DATABASE_URL` | 외부 PostgreSQL 접속 문자열(선택). 없으면 SQLite(`data/recommendations.db`) |
| `HISTORY_DB_PATH` | SQLite 파일 경로(선택, `DATABASE_URL`이 없을 때만) |
| `FINNHUB_API_KEY` / `FINN_API_KEY` | Finnhub 재무 보완(선택) |
| `SP500_PREWARM` | S&P 500 스냅샷 백그라운드 예열(기본 켜짐). `0`이면 끔(단위 테스트·로컬 실행). 켜져 있지 않으면 코스피 200 예열도 함께 꺼진다 |
| `KOSPI200_PREWARM` | 코스피 200 스냅샷 백그라운드 예열(기본 켜짐). `0`이면 이 시장만 끔 |
| `AUCTION_AUTO` | 경매 게임 자동 오픈·마감 루프(기본 켜짐). `0`이면 끔(단위 테스트·로컬 실행) |
| `AUCTION_TICK_SEC` | 경매 오픈·마감 확인 주기(초, 기본 30) |
| `PREWARM_ENABLED` | 백그라운드 예열 전체 스위치(기본 켜짐). `0`이면 S&P 500·코스피 200 모두 예열하지 않음 |
| `GEMINI_TIMEOUT_MS` | 주 모델 호출 상한(기본 30000ms) |
| `GEMINI_FALLBACK_TIMEOUT_MS` | 2순위 모델 호출 상한(기본 15000ms) |
| `GEMINI_TOTAL_BUDGET_MS` | AI 분석 단계 전체 예산(기본 45000ms). 넘으면 정량 점수 폴백으로 응답 |
| `GEMINI_FALLBACK_MODEL` | 주 모델이 과부하·타임아웃일 때 2순위로 부를 모델(기본 `gemini-3.8-flash`) |
| `GEMINI_THINKING_BUDGET` | Gemini 사고 토큰 예산(기본 `0`=끔, 빠름). `-1`이면 모델 자동 |
| `PAPER_AUTO` | AI 모의투자 자동 실행(기본 켜짐). `0`이면 끔 |
| `PAPER_TOKEN_SECRET` | 닉네임+PIN 세션 토큰 서명 키(없으면 DB `paper_settings`에 1회 생성해 재배포에도 유지) |
| `PAPER_ADMIN_NICKNAME` | 기본 관리자 닉네임(기본 `현우`) — 기존 계좌 1·2의 주인 |
| `ADMIN_PIN` | 관리자 계정을 처음부터 잠글 4자리 PIN(없으면 로컬 로그인에서만 첫 PIN 설정 가능 — 외부 첫 로그인 선점 차단) |
| `PAPER_AUTO_INTERVAL` | 자동 실행 확인 주기(초, 기본 300) |
| `PAPER_GRANT_CHECK_SEC` | 월 정기 자동 시드 점검 주기(초, 기본 3600) — 지급은 달마다 한 번이라 5분마다 계좌 표를 훑지 않는다(v2.37) |
| `PAPER_AUTO_MAX_LATE_MIN` | 자동 실행 허용 지연(분, 기본 120). 예정 시각(한국 15:40·미국 06:20 KST)에서 이만큼 넘게 늦으면 그날 자동 매매는 건너뛴다 |
| `PAPER_STOP_LOSS_PCT` | 모의투자 손절 기준 순수익률(기본 -5). v2.33부터는 **ATR을 못 구한 종목의 폴백**이다 |
| `PAPER_ATR_STOP` / `PAPER_ATR_PERIOD` / `PAPER_ATR_STOP_MULT` | ATR 동적 손절 스위치(기본 켜짐, `0`이면 고정 -5%만) · ATR 기간(기본 14) · 배수(기본 2.0) |
| `PAPER_ATR_STOP_FLOOR` / `PAPER_ATR_STOP_CAP` | 동적 손절선 범위(기본 -3.0 = 가장 좁음, -8.0 = 가장 넓음) |
| `PAPER_ATR_VOL_BASELINE` / `PAPER_ATR_VOL_SCALE_FLOOR` / `PAPER_ATR_VOL_SCALE_CAP` | 변동성 역가중 기준 ATR%(기본 2.5) · 금액 계수 하한·상한(기본 0.55·1.15) |
| `PAPER_DIP_BUY` | 하락장 과매도 저점매수 스위치(기본 켜짐). `0`이면 하락장에서도 추세 추종 후보를 쓴다 |
| `PAPER_DIP_RSI_MAX` / `PAPER_DIP_BELOW_MA20_PCT` / `PAPER_DIP_CANDIDATES` | 저점 후보 조건 — RSI(14) 상한(기본 35) · 20일선 대비 하락 폭(기본 5%) · 한 번에 넘길 후보 수(기본 10) |
| `PAPER_DIP_TAKE_PROFIT_PCT` | 저점매수 포지션의 빠른 익절 기준 순수익률(기본 5, 전량) |
| `PAPER_ATR_CACHE_TTL` / `PAPER_ATR_MISS_TTL` | 종목별 ATR 캐시(초, 기본 1800=30분) · 조회 실패를 기억하는 시간(기본 180=3분) |
| `PAPER_ATR_HISTORY_PERIOD` | ATR에 쓰는 일봉 구간(기본 `6mo` — 스크리너 예열 캐시를 그대로 재사용해 네트워크 0회) |
| `PAPER_PARTIAL_TAKE_PROFIT_PCT` / `PAPER_PARTIAL_TAKE_PROFIT_FRACTION` | 1차 분할 익절 기준 순수익률(기본 7) · 그때 파는 비중(기본 0.5 = 절반, 포지션당 1회) |
| `PAPER_TRAILING_STOP_PCT` / `PAPER_TRAILING_START_PCT` | 트레일링 스탑 — 고점에서 내려오는 폭(기본 4%p) · 고점 기록을 시작하는 순수익률(기본 7, 분할 익절 기준) |
| `PAPER_REENTRY_COOLDOWN_DAYS` / `PAPER_REENTRY_PULLBACK_PCT` | 매도 후 재진입 제한 기간(기본 5일) · 다시 사려면 직전 매도가에서 내려와야 하는 폭(기본 5%) |
| `PAPER_MAX_POSITION_WEIGHT` / `PAPER_MAX_POSITIONS` | 한 종목 비중 상한(기본 0.30) · 최대 보유 종목 수(기본 8) |
| `PAPER_MIN_ORDER_KRW` | 모의투자 최소 주문 금액(기본 10000원) |
| `PAPER_CANDIDATES` | 시장별 매수 후보 수(기본 10종목) |
| `PAPER_STATUS_TTL` | 모의투자 상태 스냅샷 캐시 유효 시간(초, 기본 25). `0`이면 매번 새로 계산 |
| `PAPER_STATUS_STALE` | 상태 스냅샷 만료 판단 기준(초, 기본 180). `0` 이하면 옛 값을 재사용하지 않는다 |
| `PAPER_STATUS_MAX_STALE` | 만료된 스냅샷을 그대로 내주는 최대 나이(초, 기본 900). 이 안이면 즉시 응답하고 백그라운드에서 새로 채운다. `0` 이하면 상한 없음 |
| `PAPER_STATUS_CACHE` | 상태 스냅샷 캐시 스위치(기본 켜짐). `0`이면 캐시 없이 매번 계산 |
| `PAPER_RANK_TTL` | 지인 랭킹 응답 캐시 유효 시간(초, 기본 90 — 상태 예열이 60초마다 미리 계산). 매매·설정 직후엔 즉시 버린다 |
| `PAPER_STATUS_PREWARM` / `PAPER_STATUS_WARM_DELAY` / `PAPER_STATUS_WARM_INTERVAL` | 기동 후 상태 스냅샷 예열(기본 켜짐) · 예열 시작까지 지연(초, 기본 20) · 다시 채우는 주기(초, 기본 180 — v2.27) |
| `PAPER_STATUS_WARM_USERS` / `PAPER_STATUS_WARM_ACTIVE_HOURS` | 한 주기에 예열할 유저 수 상한(기본 4, 관리자 포함 — 최근 접속 순) · 예열 대상이 되는 최근 접속 창(시간, 기본 72, `0`이면 창 없음) |
| `PAPER_STATUS_WARM_IDLE_SEC` | 이 프로세스에 앱 요청이 이만큼(초) 없으면 상태 예열을 건너뛴다(기본 900, `0`이면 항상 예열 — v2.37) |
| `PAPER_USDKRW` | 환율 조회가 모두 실패할 때 쓰는 고정 USD/KRW(기본 1350) |
| `PAPER_DIVIDEND_TTL` / `PAPER_DIVIDEND_FAIL_TTL` | 종목별 배당 이력 캐시(초, 기본 21600=6시간) · 조회 실패를 기억하는 시간(기본 1800=30분) |
| `PAPER_DIVIDEND_PROCESS_TTL` / `PAPER_DIVIDEND_TIMEOUT` | 보유 종목 배당 점검 주기(초, 기본 3600=1시간 — 자동 루프는 5분마다 불러도 이 간격에 한 번만 돈다) · 배당 이력 조회 한 건의 시간 상한(초, 기본 15) |
| `BROKER_MODE` | 주문을 내보낼 브로커(기본 `paper`). `kis`·`toss`·`mirae`는 자리만 있고 키가 없으면 `broker_not_configured` |
| `REAL_TRADING_ENABLED` | **실주문 킬 스위치**(기본 꺼짐). `1`이 아니면 실계좌 주문은 전부 차단 |
| `REAL_DRY_RUN` | 실주문 드라이런(기본 켜짐). 켜져 있으면 주문을 보내지 않고 결과만 돌려줌 |
| `REAL_ORDER_MAX_KRW` / `REAL_DAILY_MAX_KRW` | 실계좌 1회/1일 **매수** 주문 상한(기본 10만원 / 100만원) |
| `BROKER_GUARD_STATE` | 가드 상태(1일 누적·중복 주문 키) JSON 경로. 기본은 SQLite 파일 옆 `broker_guard.json`, 빈 값이면 메모리만 |
| `FIREBASE_SERVICE_ACCOUNT_JSON` | 체결 푸시(FCM) 서비스 계정 JSON 문자열 전체 또는 base64(선택). 없으면 푸시만 건너뜀 |
| `FIREBASE_CREDENTIALS_PATH` | `FIREBASE_SERVICE_ACCOUNT_JSON` 대신 쓸 서비스 계정 JSON 파일 경로(선택) |
| `SEC_EDGAR_FALLBACK` / `FINNHUB_FALLBACK` | Yahoo `t.info` 대체 경로 스위치(기본 켜짐). `0`이면 끔 |
| `MEM_GUARD` | 메모리 보호 모드. `auto`(기본 — 컨테이너 한도가 2GB 이하일 때만 켬) / `1`(강제) / `0`(끔) |
| `MEM_LIMIT_MB` · `MEM_SOFT_LIMIT_MB` · `MEM_HARD_LIMIT_MB` | 컨테이너 한도 수동 지정(cgroup을 못 읽을 때) · 캐시 정리 선(기본 한도의 75%) · 새 작업 거부 선(기본 88%) |
| `SEC_FACTS_CACHE_MAX` / `SEC_METRICS_CACHE_MAX` | SEC companyfacts **원본** 캐시 개수(기본 1) · 추출 지표 캐시(기본 400). 원본을 버려도 지표는 6시간 남아 재다운로드가 없다 |
| `SEC_MAX_CONCURRENCY` / `SEC_MAX_FACTS_MB` | SEC 원본 동시 파싱 수(기본 2) · 응답 크기 상한(기본 16MB) |
| `HISTORY_CACHE_MAX` / `METRICS_CACHE_MAX` | 일봉 캐시 상한(기본 720 = S&P 500 503 + 코스피 200 201 + 여유) · 지표 캐시 상한(기본 240) |
| `NAVER_CACHE_MAX` / `NEWS_CACHE_MAX` | 네이버 금융 캐시 상한(기본 900) · 뉴스 캐시 상한(기본 200) |
| `SP500_SCAN_NEED_MB` / `SP500_FUND_NEED_MB` / `KOSPI_FUND_NEED_MB` / `SEC_PARSE_NEED_MB` | 스캔 청크·S&P 500 재무 예열 종목·코스피 재무 예열 종목·SEC 원본 1건에 요구하는 여유(MB) |
