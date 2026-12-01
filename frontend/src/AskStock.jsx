import { useCallback, useEffect, useRef, useState } from "react";

const API_BASE = (import.meta.env.VITE_API_URL || "http://localhost:8000").replace(/\/+$/, "");

// 빠른 예시 — 종목명(한글)·ADR 티커·미국 티커·음차 이름을 한 번씩 보여 준다.
const EXAMPLES = ["삼성전자", "SKHY", "NVDA", "테슬라"];

const fmtNumber = (value, digits = 2) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  return Number(value).toLocaleString(undefined, { maximumFractionDigits: digits });
};

const fmtPrice = (value, currency) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  if (currency === "KRW") return `₩${Math.round(Number(value)).toLocaleString("ko-KR")}`;
  return `$${Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 })}`;
};

const fmtPct = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  const n = Number(value);
  return `${n > 0 ? "+" : ""}${n.toFixed(2)}%`;
};

const fmtRatio = (value, digits = 2) => (value === null || value === undefined ? "-" : `${fmtNumber(value, digits)}`);

const fmtMargin = (value) => {
  if (value === null || value === undefined) return "-";
  const n = Number(value);
  // 서버는 소수(0.131)로 주지만 100을 넘는 값은 이미 %로 해석한다.
  return `${(Math.abs(n) > 1 ? n : n * 100).toFixed(1)}%`;
};

const ACTION_CLASS = { 매수: "buy", 매도: "sell", 관망: "hold" };
const ACTION_ICON = { 매수: "▲", 매도: "▼", 관망: "■" };

// 질문 하나의 상한 — 서버가 10초 안쪽에 답하고, 무료 서버가 잠들어 있었어도 이 안에 깨어난다.
const ASK_TIMEOUT_MS = 90_000;

// 모의투자 로그인 세션(localStorage) — 있으면 관리자는 하루 제한 없이, 일반 사용자는 그 계정 기준으로 센다.
const PAPER_SESSION_KEY = "paper:session:v1";

const paperToken = () => {
  try {
    const raw = window.localStorage.getItem(PAPER_SESSION_KEY);
    const parsed = raw ? JSON.parse(raw) : null;
    return String(parsed?.token || "");
  } catch {
    return "";
  }
};

/** 서버 오류 본문(`{detail:{code,message}}` 또는 `{detail:"문장"}`)에서 사람이 읽을 문장을 뽑는다. */
const errorMessage = (status, detail) => {
  if (detail?.message) return detail.message;
  if (typeof detail === "string" && detail.trim()) return detail.trim();
  if (status === 400) return "종목 이름이나 질문을 입력해 주세요.";
  if (status === 404) return "질문에서 종목을 찾지 못했어요. 종목 이름이나 티커를 함께 적어 주세요.";
  if (status === 429) return "질문이 너무 잦아요. 잠시 뒤 다시 시도해 주세요.";
  if (status === 503) return "지금은 분석하지 못했어요. 잠시 뒤 다시 시도해 주세요.";
  return `분석에 실패했어요 (${status})`;
};

function ProbabilityBlock({ probabilities }) {
  const prob = probabilities || {};
  const pct = (v) => (v === null || v === undefined || Number.isNaN(Number(v)) ? "-" : `${Number(v).toFixed(1)}%`);
  const ev = prob.expected_value_10d_pct;
  const evValue = ev === null || ev === undefined || Number.isNaN(Number(ev)) ? null : Number(ev);
  const evLabel = evValue === null ? "-" : `${evValue > 0 ? "+" : ""}${evValue.toFixed(2)}%`;
  const percentile = prob.price_percentile_6m;
  const percentileWidth = percentile === null || percentile === undefined ? 0 : Math.max(0, Math.min(100, Number(percentile)));
  const samples = prob.samples;

  return (
    <div className="ask-prob">
      <div className="ask-prob-head">
        <strong>실측 확률 · 최근 6개월</strong>
        <span>{samples ? `표본 ${samples}일 · 10거래일 기준` : "표본 부족으로 계산 불가"}</span>
      </div>
      <div className="ask-prob-grid">
        <div className="ask-prob-cell">
          <span>6개월 위치</span>
          <strong>{pct(percentile)}</strong>
          <div className="ask-prob-bar">
            <i style={{ width: `${percentileWidth}%` }} />
          </div>
        </div>
        <div className="ask-prob-cell up">
          <span>10일 +5% 먼저</span>
          <strong>{pct(prob.prob_up_5_first_10d)}</strong>
        </div>
        <div className="ask-prob-cell down">
          <span>10일 -5% 먼저</span>
          <strong>{pct(prob.prob_down_5_first_10d)}</strong>
        </div>
        <div className="ask-prob-cell down">
          <span>-10% 이하 하락</span>
          <strong>{pct(prob.prob_down_10_10d)}</strong>
        </div>
        <div className={`ask-prob-cell ev ${evValue !== null && evValue < 0 ? "down" : "up"}`}>
          <span>10일 기대값 (EV)</span>
          <strong>{evLabel}</strong>
          <em>왕복 비용 0.25% 반영</em>
        </div>
      </div>
    </div>
  );
}

function IndicatorRow({ label, value, hint }) {
  return (
    <div className="ask-cell">
      <span>{label}</span>
      <strong>{value}</strong>
      {hint ? <em>{hint}</em> : null}
    </div>
  );
}

function AskResult({ data, onPickCandidate }) {
  const score = Number(data.score ?? data.quant_score ?? 0);
  const action = data.action || "관망";
  const actionClass = ACTION_CLASS[action] || "hold";
  const change = Number(data.change_pct);
  const ind = data.indicators || {};
  const fin = data.financials || {};
  const candidates = (data.candidates || []).filter(
    (row) => row?.ticker && row.ticker !== data.ticker
  );

  return (
    <div className="ask-result">
      <div className="ask-result-head">
        <div>
          <div className="ask-name">
            {data.name || data.ticker}
            <span className="ask-ticker">{data.ticker}</span>
            {data.exchange ? <span className="ask-exchange">{data.exchange}</span> : null}
          </div>
          <div className="ask-price">
            {fmtPrice(data.price, data.currency)}
            <span className={change > 0 ? "up" : change < 0 ? "down" : "flat"}>
              {fmtPct(data.change_pct)}
            </span>
          </div>
        </div>
        <div className="ask-verdict">
          <span className={`ask-action ${actionClass}`}>
            {ACTION_ICON[action]} {action}
          </span>
          <div className="ask-score">
            <strong>{Math.round(score)}</strong>
            <span>추천지수 / 100</span>
          </div>
        </div>
      </div>

      <div className="ask-scorebar" role="img" aria-label={`추천지수 ${Math.round(score)}점`}>
        <div className={`ask-scorebar-fill ${actionClass}`} style={{ width: `${Math.max(2, Math.min(100, score))}%` }} />
      </div>

      {data.summary ? <p className="ask-summary">{data.summary}</p> : null}

      <ProbabilityBlock probabilities={data.probabilities} />

      <div className="ask-columns">
        <div className="ask-block good">
          <strong>근거</strong>
          <ul>
            {(data.reasons || []).map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        </div>
        <div className="ask-block warn">
          <strong>리스크</strong>
          <ul>
            {(data.risks || []).map((risk) => (
              <li key={risk}>{risk}</li>
            ))}
          </ul>
        </div>
      </div>

      <div className="ask-tables">
        <div className="ask-table">
          <strong>기술적 지표</strong>
          <div className="ask-grid">
            <IndicatorRow label="현재가" value={fmtPrice(data.price, data.currency)} hint={data.price_source} />
            <IndicatorRow label="RSI (14)" value={fmtRatio(ind.rsi14)} hint={(ind.rsi14 ?? 0) >= 70 ? "과열" : (ind.rsi14 ?? 100) <= 30 ? "과매도" : "중립"} />
            <IndicatorRow label="MACD" value={fmtRatio(ind.macd, 3)} hint={ind.macd_cross === "bullish" ? "골든크로스" : ind.macd_cross === "bearish" ? "데드크로스" : "교차 없음"} />
            <IndicatorRow label="20일선" value={fmtPrice(ind.ma20, data.currency)} hint={ind.trend || ""} />
            <IndicatorRow label="60일선" value={fmtPrice(ind.ma60, data.currency)} />
            <IndicatorRow label="20일 지지" value={fmtPrice(ind.support20, data.currency)} />
            <IndicatorRow label="20일 저항" value={fmtPrice(ind.resistance20, data.currency)} />
            <IndicatorRow label="60일 지지" value={fmtPrice(ind.support60, data.currency)} />
            <IndicatorRow label="60일 저항" value={fmtPrice(ind.resistance60, data.currency)} />
            <IndicatorRow label="볼린저 상단" value={fmtPrice(ind.bb_upper, data.currency)} />
            <IndicatorRow label="볼린저 하단" value={fmtPrice(ind.bb_lower, data.currency)} />
            <IndicatorRow label="거래량 배수" value={ind.volume_ratio === null || ind.volume_ratio === undefined ? "-" : `${fmtNumber(ind.volume_ratio, 2)}배`} hint="20일 평균 대비" />
            <IndicatorRow label="고점 대비" value={fmtPct(ind.drawdown_from_high_pct)} hint="6개월 최고가 기준" />
            <IndicatorRow label="구간 위치" value={ind.range_position_pct === null || ind.range_position_pct === undefined ? "-" : `${fmtNumber(ind.range_position_pct, 1)}%`} hint="6개월 저~고점" />
          </div>
        </div>

        <div className="ask-table">
          <strong>재무 지표</strong>
          <div className="ask-grid">
            <IndicatorRow label="PER" value={fmtRatio(fin.trailing_pe)} />
            <IndicatorRow label="추정 PER" value={fmtRatio(fin.forward_pe)} />
            <IndicatorRow label="PBR" value={fmtRatio(fin.pbr)} />
            <IndicatorRow label="EPS" value={fmtPrice(fin.eps, data.currency)} />
            <IndicatorRow label="영업이익률" value={fmtMargin(fin.operating_margins)} />
            <IndicatorRow label="매출 성장률" value={fmtMargin(fin.revenue_growth)} />
            <IndicatorRow label="부채비율" value={fin.debt_to_equity === null || fin.debt_to_equity === undefined ? "-" : `${fmtNumber(fin.debt_to_equity, 1)}%`} />
            <IndicatorRow label="배당수익률" value={fin.dividend_yield === null || fin.dividend_yield === undefined ? "-" : `${fmtNumber(fin.dividend_yield, 2)}%`} />
            <IndicatorRow label="업종" value={fin.sector || "-"} />
            <IndicatorRow label="업종 PER" value={fmtRatio(fin.industry_pe)} hint="동종업계 중앙값" />
          </div>
          {fin.note ? <p className="ask-note">{fin.note}</p> : null}
        </div>
      </div>

      {(data.signals || []).length > 0 ? (
        <div className="ask-signals">
          {data.signals.map((signal) => (
            <span key={signal} className="ask-chip muted">
              {signal}
            </span>
          ))}
        </div>
      ) : null}

      {candidates.length > 0 ? (
        <div className="ask-candidates">
          <strong>다른 후보</strong>
          <div>
            {candidates.slice(0, 4).map((row) => (
              <button
                key={row.ticker}
                type="button"
                className="ask-chip"
                onClick={() => onPickCandidate(row)}
                title={row.source ? `${row.source}에서 찾음` : undefined}
              >
                {row.ticker}
                {row.name && row.name !== row.ticker ? ` · ${row.name}` : ""}
              </button>
            ))}
          </div>
        </div>
      ) : null}

      <p className="ask-foot">
        {data.analysis_source === "gemini" ? "AI 판단" : "정량 점수 기반 (AI 해설 미제공)"}
        {data.analysis_cached ? " · 방금 같은 질문 재사용" : ""}
        {data.as_of ? ` · ${data.as_of.replace("T", " ").slice(0, 16)} 기준` : ""}
        {" · "}투자 판단과 책임은 본인에게 있습니다.
      </p>
    </div>
  );
}

export default function AskStockView() {
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [data, setData] = useState(null);
  // 404(종목을 못 찾음) 응답의 후보 — 사용자가 칩으로 골라 바로 조회한다.
  const [candidates, setCandidates] = useState([]);
  const [elapsed, setElapsed] = useState(0);
  const inputRef = useRef(null);
  const timerRef = useRef(null);
  // 같은 틱에 두 번 제출해도 요청은 하나만 나가게(loading state는 같은 렌더 안에서 낡는다).
  const busyRef = useRef(false);
  const abortRef = useRef(null);

  useEffect(() => () => {
    clearInterval(timerRef.current);
    abortRef.current?.abort();
  }, []);

  const ask = useCallback(async (payload) => {
    if (busyRef.current) return;
    busyRef.current = true;
    setError("");
    setCandidates([]);
    setLoading(true);
    setElapsed(0);
    clearInterval(timerRef.current);
    timerRef.current = setInterval(() => setElapsed((n) => n + 1), 1000);
    const controller = new AbortController();
    abortRef.current = controller;
    let timedOut = false;
    const timeout = setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, ASK_TIMEOUT_MS);
    try {
      const token = paperToken();
      const response = await fetch(`${API_BASE}/api/stock/ask`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });
      // 본문은 한 번만 읽는다 — response.json()을 두 번 부르면 body stream already read로 실패한다.
      const raw = await response.text();
      let body = null;
      try {
        body = raw ? JSON.parse(raw) : null;
      } catch {
        body = null;
      }
      if (!response.ok) {
        const rows = response.status === 404 ? body?.detail?.candidates || [] : [];
        if (rows.length > 0) setCandidates(rows);
        throw new Error(errorMessage(response.status, body?.detail ?? null));
      }
      if (!body) throw new Error("서버가 빈 응답을 보냈어요. 잠시 뒤 다시 시도해 주세요.");
      setData(body);
    } catch (err) {
      setData(null);
      if (err?.name === "AbortError" || timedOut) {
        setError("응답이 너무 늦어요. 잠시 뒤 다시 시도해 주세요.");
        return;
      }
      const message = String(err?.message || "");
      // fetch 자체가 실패하면(네트워크·서버 재기동 중 연결 끊김) 브라우저는 "Failed to fetch"만 준다.
      const networkFailure = err instanceof TypeError || /failed to fetch|networkerror|load failed/i.test(message);
      setError(networkFailure
        ? "서버에 연결하지 못했어요. 인터넷 연결을 확인하고 잠시 뒤 다시 시도해 주세요."
        : message || "분석하지 못했어요. 잠시 뒤 다시 시도해 주세요.");
    } finally {
      clearTimeout(timeout);
      clearInterval(timerRef.current);
      busyRef.current = false;
      setLoading(false);
    }
  }, []);

  const submit = (event) => {
    event?.preventDefault();
    const text = query.trim();
    if (!text) {
      setError("종목 이름·티커, 또는 질문을 입력해 주세요.");
      inputRef.current?.focus();
      return;
    }
    ask({ query: text });
  };

  const pick = (value) => {
    setQuery(value);
    ask({ query: value });
  };

  // 후보 칩 — 이전 질문(다른 종목 비교 등)을 그대로 보내지 않고 그 종목만 조회한다.
  const pickCandidate = (row) => {
    if (!row?.ticker) return;
    const label = String(row.name || "").trim() || row.ticker;
    setQuery(label);
    ask({ query: label, ticker: row.ticker });
  };

  return (
    <section className="ask-view">
      <header className="ask-header">
        <div className="badge">🔍 STOCK Q&amp;A</div>
        <h2>종목 이름이나 궁금한 점을 그대로 물어보세요</h2>
        <p>
          S&amp;P 500·코스피 200에 없는 코스닥·미국 중소형주·ETF·ADR도 찾습니다. 실제 최신 시세·차트·재무로
          계산한 지표를 AI가 판단해 <b>매수 / 매도 / 관망</b>과 근거·리스크를 정리합니다.
        </p>
      </header>

      <form className="ask-form" onSubmit={submit}>
        <input
          ref={inputRef}
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="예: 삼성전자 지금 사도 돼? / SKHY / 팔란티어 장기 보유 어때?"
          maxLength={300}
          aria-label="종목 이름·티커 또는 질문"
        />
        <button type="submit" disabled={loading}>
          {loading ? "분석 중…" : "질문하기"}
        </button>
      </form>

      <div className="ask-examples">
        {EXAMPLES.map((example) => (
          <button key={example} type="button" className="ask-chip" onClick={() => pick(example)} disabled={loading}>
            {example}
          </button>
        ))}
      </div>

      {error ? (
        <div className="error">
          {error}
          {candidates.length > 0 ? (
            <div className="ask-candidates">
              <strong>이 중 하나인가요?</strong>
              <div>
                {candidates.slice(0, 5).map((row) => (
                  <button
                    key={row.ticker}
                    type="button"
                    className="ask-chip"
                    onClick={() => pickCandidate(row)}
                  >
                    {row.ticker}
                    {row.name && row.name !== row.ticker ? ` · ${row.name}` : ""}
                  </button>
                ))}
              </div>
            </div>
          ) : null}
        </div>
      ) : null}

      {loading ? (
        <div className="ask-loading">
          <div className="ask-spinner" aria-hidden="true" />
          <div>
            <strong>실제 수치를 조회하고 AI가 판단 중이에요</strong>
            <span>{elapsed}초 · 보통 3~10초, 무료 서버가 잠들어 있었다면 조금 더 걸려요</span>
          </div>
        </div>
      ) : null}

      {!loading && data ? <AskResult data={data} onPickCandidate={pickCandidate} /> : null}

      {!loading && !data && !error ? (
        <div className="ask-empty">
          <p>종목 이름만 쳐도 되고, “지금 사도 돼?”처럼 물어도 됩니다.</p>
          <p>예: 삼성전자 · SKHY · NVDA · 테슬라 · 팔란티어 장기 보유 어때?</p>
        </div>
      ) : null}
    </section>
  );
}
