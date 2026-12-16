import { useCallback, useEffect, useMemo, useState } from "react";
import { API_BASE, apiError, authHeaders } from "./session";

// 🎯 단일 종목 전용 탭 — 한 종목만 등록해 ① 1년/5년 백테스트로 규칙을 고르고 ② 고른 규칙으로
// 오늘의 매수/매도 판단(수량·금액 포함)을 확인한다. 판단은 서버의 순수 정량 계산이라 AI 토큰을
// 쓰지 않고, 장 마감(한국 15:40 · 미국 06:20 KST)에 서버가 알아서 평가해 푸시로도 알려 준다.

const won = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  return `₩${Math.round(Number(value)).toLocaleString("ko-KR")}`;
};

const pct = (value, digits = 2) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  const num = Number(value);
  return `${num > 0 ? "+" : ""}${num.toFixed(digits)}%`;
};

const retClass = (value) => {
  if (value === null || value === undefined) return "flat";
  return Number(value) > 0 ? "up" : Number(value) < 0 ? "down" : "flat";
};

const priceText = (value, currency = "USD") => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  if (currency === "KRW") return `₩${Math.round(Number(value)).toLocaleString("ko-KR")}`;
  return `$${Number(value).toLocaleString(undefined, { maximumFractionDigits: 2 })}`;
};

// 주수 표기 — 4는 "4", 1.32는 "1.32"(소수 2자리까지만).
const qtyText = (value) => {
  const num = Number(value);
  if (!Number.isFinite(num)) return "0";
  return Number.isInteger(num) ? String(num) : num.toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
};

const ACTION_STYLE = {
  BUY: { emoji: "🟢", label: "매수", className: "single-action buy" },
  SELL: { emoji: "🔴", label: "매도", className: "single-action sell" },
  HOLD: { emoji: "⚪", label: "관망", className: "single-action hold" },
};

const EMPTY_FORM = {
  id: null,
  ticker: "",
  total_budget_krw: "",
  holding_qty: "",
  avg_price: "",
  strategy: "auto_regime",
  base_ticker: "",
  adr_ratio: "0.1",
  adr_buy_premium: "25",
  adr_sell_premium: "45",
  execution_mode: "signal_only",
  webhook_url: "",
  enabled: true,
  notify_enabled: true,
};

const toNumber = (value, fallback = null) => {
  const num = Number(String(value).replace(/[,\s]/g, ""));
  return Number.isFinite(num) ? num : fallback;
};

// 서버 응답(등록 종목)을 폼 값으로 — 수정 버튼이 그 종목 설정을 그대로 채운다.
const formOf = (item) => ({
  id: item.id,
  ticker: item.ticker,
  total_budget_krw: String(Math.round(item.total_budget_krw || 0)),
  holding_qty: String(item.holding_qty || 0),
  avg_price: String(item.avg_price || 0),
  strategy: item.strategy || "auto_regime",
  base_ticker: item.base_ticker || "",
  adr_ratio: String(item.adr_ratio ?? 0.1),
  adr_buy_premium: String(item.adr_buy_premium ?? 25),
  adr_sell_premium: String(item.adr_sell_premium ?? 45),
  execution_mode: item.execution_mode || "signal_only",
  webhook_url: item.webhook_url || "",
  enabled: item.enabled !== false,
  notify_enabled: item.notify_enabled !== false,
});

export default function SingleStockView({ session, onUnauthorized }) {
  const [data, setData] = useState(null);
  const [rules, setRules] = useState(null);
  const [form, setForm] = useState(EMPTY_FORM);
  const [showForm, setShowForm] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [period, setPeriod] = useState("1y");
  const [backtest, setBacktest] = useState(null);
  const [backtestBusy, setBacktestBusy] = useState(false);
  const [signalOf, setSignalOf] = useState({});   // id → 즉시 판단 결과
  const [checkingId, setCheckingId] = useState(null);

  const call = useCallback(
    async (path, options = {}) => {
      const res = await fetch(`${API_BASE}${path}`, {
        ...options,
        headers: {
          "Content-Type": "application/json",
          ...authHeaders(session),
          ...(options.headers || {}),
        },
      });
      const body = await res.json().catch(() => ({}));
      if (res.status === 401) {
        onUnauthorized?.();
        throw new Error("로그인이 만료됐어요. 다시 로그인해 주세요.");
      }
      if (!res.ok) throw new Error(apiError(body, res.status, "요청을 처리하지 못했어요"));
      return body;
    },
    [onUnauthorized, session]
  );

  const load = useCallback(async () => {
    try {
      const body = await call("/api/single-stock/list");
      setData(body);
      setRules(body.rules || null);
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }, [call]);

  useEffect(() => {
    load();
  }, [load]);

  const items = data?.items || [];
  const strategies = rules?.strategy_labels || {};
  const strategyHints = rules?.strategy_hints || {};
  const executionLabels = rules?.execution_labels || {};
  const needsAdr = form.strategy === "adr_premium" || Boolean(form.base_ticker);

  const setField = (key) => (event) => {
    const value = event.target.type === "checkbox" ? event.target.checked : event.target.value;
    setForm((prev) => ({ ...prev, [key]: value }));
    setNotice("");
  };

  const openCreate = () => {
    setForm(EMPTY_FORM);
    setBacktest(null);
    setNotice("");
    setError("");
    setShowForm(true);
  };

  const openEdit = (item) => {
    setForm(formOf(item));
    setBacktest(null);
    setNotice("");
    setError("");
    setShowForm(true);
  };

  const save = async (event) => {
    event?.preventDefault?.();
    if (!form.ticker.trim()) {
      setError("종목 티커를 입력해 주세요. (예: SKHY, 000660.KS, AAPL)");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    const payload = {
      ticker: form.ticker.trim(),
      total_budget_krw: toNumber(form.total_budget_krw, 0),
      holding_qty: toNumber(form.holding_qty, 0),
      avg_price: toNumber(form.avg_price, 0),
      strategy: form.strategy,
      base_ticker: form.base_ticker.trim(),
      execution_mode: form.execution_mode,
      webhook_url: form.webhook_url.trim(),
      enabled: Boolean(form.enabled),
      notify_enabled: Boolean(form.notify_enabled),
    };
    if (needsAdr) {
      payload.adr_ratio = toNumber(form.adr_ratio, 0.1);
      payload.adr_buy_premium = toNumber(form.adr_buy_premium, 25);
      payload.adr_sell_premium = toNumber(form.adr_sell_premium, 45);
    }
    if (form.id) payload.id = form.id;
    try {
      const body = await call("/api/single-stock/save", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      setNotice(`${body.item?.ticker || form.ticker} 저장했어요.`);
      setForm(formOf(body.item));
      await load();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const remove = async (item) => {
    if (!window.confirm(`${item.ticker} 등록을 지울까요?`)) return;
    setBusy(true);
    try {
      await call(`/api/single-stock/${item.id}`, { method: "DELETE" });
      if (form.id === item.id) {
        setForm(EMPTY_FORM);
        setShowForm(false);
      }
      setNotice(`${item.ticker} 등록을 지웠어요.`);
      await load();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const runBacktest = async (nextPeriod = period) => {
    const ticker = form.ticker.trim() || items[0]?.ticker || "";
    if (!ticker) {
      setError("먼저 종목 티커를 입력해 주세요.");
      return;
    }
    setPeriod(nextPeriod);
    setBacktestBusy(true);
    setError("");
    try {
      const body = await call("/api/single-stock/backtest", {
        method: "POST",
        body: JSON.stringify({
          ticker,
          period: nextPeriod,
          base_ticker: needsAdr ? form.base_ticker.trim() : "",
          adr_ratio: toNumber(form.adr_ratio, 0.1),
          adr_buy_premium: toNumber(form.adr_buy_premium, 25),
          adr_sell_premium: toNumber(form.adr_sell_premium, 45),
        }),
      });
      setBacktest(body);
      setNotice(
        `${body.period_label} 백테스트 완료 — 위험 대비 1등은 「${
          strategies[body.best] || body.best || "-"
        }」`
      );
    } catch (err) {
      setError(err.message);
      setBacktest(null);
    } finally {
      setBacktestBusy(false);
    }
  };

  // 백테스트 표의 "이 규칙 적용" — 폼과(등록돼 있으면) 서버 설정을 함께 바꾼다.
  const applyStrategy = async (strategy) => {
    setForm((prev) => ({ ...prev, strategy }));
    if (!form.id) {
      setNotice("규칙을 골랐어요. 아래 저장을 누르면 등록에 반영됩니다.");
      return;
    }
    setBusy(true);
    try {
      await call("/api/single-stock/save", {
        method: "POST",
        body: JSON.stringify({ id: form.id, ticker: form.ticker.trim(), strategy }),
      });
      setNotice(`「${strategies[strategy] || strategy}」 규칙으로 저장했어요.`);
      await load();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  // 카드의 알림 스위치 — 종목 단위로 푸시만 끄고 켠다(자동 점검 자체와 별개).
  const toggleNotify = async (item) => {
    setBusy(true);
    setError("");
    try {
      await call("/api/single-stock/save", {
        method: "POST",
        body: JSON.stringify({
          id: item.id,
          ticker: item.ticker,
          notify_enabled: !item.notify_enabled,
        }),
      });
      setNotice(`${item.ticker} 푸시 알림을 ${item.notify_enabled ? "껐어요" : "켰어요"}.`);
      await load();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const checkNow = async (item) => {
    setCheckingId(item.id);
    setError("");
    try {
      const body = await call("/api/single-stock/evaluate", {
        method: "POST",
        body: JSON.stringify({ id: item.id }),
      });
      setSignalOf((prev) => ({ ...prev, [item.id]: body }));
      await load();
    } catch (err) {
      setError(err.message);
    } finally {
      setCheckingId(null);
    }
  };

  const bestRow = useMemo(
    () => (backtest?.results || []).find((row) => row.strategy === backtest?.best) || null,
    [backtest]
  );

  const totalValue = items.reduce(
    (sum, item) => sum + (item.position?.eval_amount_krw || 0),
    0
  );
  const totalBudget = items.reduce((sum, item) => sum + (item.total_budget_krw || 0), 0);

  return (
    <div className="single-stock">
      <section className="panel">
        <div className="panel-head">
          <span>🎯 단일 종목 전용 — 백테스트로 규칙을 고르고 오늘 살지 팔지 판단</span>
          <button type="button" className="picker-btn" onClick={openCreate}>
            ＋ 종목 등록
          </button>
        </div>
        <div className="mode-note">
          AI를 쓰지 않고 가격·이동평균·RSI·ATR·ADR 프리미엄만으로 계산해요. 등록해 두면 장 마감(한국
          15:40 · 미국 06:20 KST)에 서버가 하루 한 번 평가해서 매수/매도 신호를 푸시로 보내 줍니다.
          {data?.fx_rate ? ` (지금 환율 ${data.fx_rate.toLocaleString("ko-KR")}원/$)` : ""}
          <br />
          <b>몇 주를 사고팔지도 시스템이 정해요.</b> 손절·트레일링 이탈은 전량, 강한 과열(수익 +15%
          이상·ADR 프리미엄이 매도 기준 +15%p 위)은 절반, 일반 익절은 1/3(최소 1주)만 팔고 —
          매수는 강한 저점에 남은 현금의 절반, 일반 신호에 1/3을 씁니다.
        </div>

        {items.length > 0 && (
          <div className="single-summary">
            <div>
              <em>등록 종목</em>
              <strong>{items.length}개</strong>
            </div>
            <div>
              <em>총 배정 자산</em>
              <strong>{won(totalBudget)}</strong>
            </div>
            <div>
              <em>지금 평가액</em>
              <strong>{won(totalValue)}</strong>
            </div>
            <div>
              <em>비중</em>
              <strong>{totalBudget ? pct((totalValue / totalBudget) * 100, 1) : "-"}</strong>
            </div>
          </div>
        )}

        {error && <div className="paper-note error">⚠️ {error}</div>}
        {notice && <div className="paper-note">{notice}</div>}

        {items.length === 0 ? (
          <div className="list-empty">
            아직 등록한 종목이 없어요. <b>＋ 종목 등록</b>으로 SKHY·000660.KS 같은 한 종목을 넣고
            1년/5년 백테스트부터 돌려 보세요.
          </div>
        ) : (
          <div className="single-cards">
            {items.map((item) => {
              const live = signalOf[item.id];
              const action = live?.action || item.last_action || "HOLD";
              const style = ACTION_STYLE[action] || ACTION_STYLE.HOLD;
              const reason = live?.reason || item.last_reason || "아직 판단 기록이 없어요.";
              const adr = live?.adr || item.last_signal?.adr;
              const position = item.position || {};
              const last = live || item.last_signal || null;
              const orderQty = Number(last?.recommended_qty || 0);
              const orderPct = Number(last?.recommended_pct || 0);
              const orderKind = last?.order_kind;
              const whole = orderPct >= 100 || orderKind === "stop" || orderKind === "trailing";
              return (
                <article key={item.id} className="single-card">
                  <div className="single-card-head">
                    <div>
                      <strong className="ticker">{item.ticker}</strong>
                      <span className="single-market">{item.market === "KR" ? "🇰🇷 한국" : "🇺🇸 미국"}</span>
                      <span className="single-strategy">{item.strategy_label}</span>
                      {!item.enabled && <span className="single-off">자동 점검 꺼짐</span>}
                      {!item.notify_enabled && <span className="single-off">🔕 푸시 꺼짐</span>}
                    </div>
                    <div className="single-card-actions">
                      <button
                        type="button"
                        className="ghost"
                        onClick={() => openEdit(item)}
                        disabled={busy}
                      >
                        수정
                      </button>
                      <button
                        type="button"
                        className="ghost danger"
                        onClick={() => remove(item)}
                        disabled={busy}
                      >
                        삭제
                      </button>
                    </div>
                  </div>

                  <div className="single-price-row">
                    <div>
                      <em>현재가</em>
                      <strong>
                        {priceText(live?.price ?? item.price, item.currency)}
                      </strong>
                      {item.price_source === "daily_close" && <em className="sub">전일 종가</em>}
                    </div>
                    <div>
                      <em>평가손익</em>
                      <strong className={retClass(position.pnl_pct)}>
                        {won(position.pnl_krw)} ({pct(position.pnl_pct)})
                      </strong>
                    </div>
                    <div>
                      <em>비중 · 남은 현금</em>
                      <strong>
                        {pct(position.weight_pct, 1)} · {won(position.cash_krw)}
                      </strong>
                    </div>
                    <div>
                      <em>평단 / 보유</em>
                      <strong>
                        {priceText(position.avg_price, item.currency)} ·{" "}
                        {Number(position.holding_qty || 0).toLocaleString("ko-KR")}주
                      </strong>
                    </div>
                  </div>

                  <div className={`${style.className}`}>
                    <span className="single-action-label">
                      {style.emoji} 오늘 판단: {style.label}
                    </span>
                    <p>{reason}</p>
                    {(action === "BUY" || action === "SELL") && orderQty > 0 && (
                      <div className="single-order">
                        <strong>
                          {qtyText(orderQty)}주 {action === "BUY" ? "매수" : "매도"}
                          {orderPct ? <em> {orderPct}%</em> : null}
                        </strong>
                        <span>
                          {whole ? "전량" : "분할"} · ≈{won(last?.recommended_amount_krw)}
                        </span>
                      </div>
                    )}
                    {adr?.premium_pct !== null && adr?.premium_pct !== undefined && (
                      <em className="sub">
                        ADR 프리미엄 {pct(adr.premium_pct, 1)} (본주 {adr.base_ticker} · 적정가 $
                        {adr.fair_price_usd ?? "-"} · 매수 ≤{adr.buy_premium}% / 매도 ≥
                        {adr.sell_premium}%)
                      </em>
                    )}
                    {live?.regime?.label && (
                      <em className="sub">
                        {live.regime.emoji} 장세 {live.regime.label}
                        {live.metrics?.rsi14 !== undefined && live.metrics?.rsi14 !== null
                          ? ` · RSI ${live.metrics.rsi14}`
                          : ""}
                        {live.metrics?.stop_loss_pct !== undefined
                          ? ` · ATR 손절 ${live.metrics.stop_loss_pct}%`
                          : ""}
                      </em>
                    )}
                  </div>

                  <div className="single-card-foot">
                    <button
                      type="button"
                      className="run-btn"
                      onClick={() => checkNow(item)}
                      disabled={checkingId === item.id}
                    >
                      {checkingId === item.id ? "계산 중…" : "지금 판단 확인"}
                    </button>
                    <button
                      type="button"
                      className={`ghost notify-toggle ${item.notify_enabled ? "on" : "off"}`}
                      onClick={() => toggleNotify(item)}
                      disabled={busy}
                      aria-pressed={Boolean(item.notify_enabled)}
                    >
                      {item.notify_enabled ? "🔔 푸시 알림 ON" : "🔕 푸시 알림 OFF"}
                    </button>
                    <em className="sub">
                      {item.last_checked_at
                        ? `마지막 점검 ${String(item.last_checked_at).slice(5, 16).replace("T", " ")}`
                        : "아직 점검 전"}
                      {" · "}
                      {executionLabels[item.execution_mode] || item.execution_mode}
                    </em>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </section>

      {showForm && (
        <section className="panel">
          <div className="panel-head">
            <span>{form.id ? `✏️ ${form.ticker} 설정` : "＋ 종목 등록"}</span>
            <button type="button" className="picker-btn" onClick={() => setShowForm(false)}>
              닫기
            </button>
          </div>

          <form className="paper-form" onSubmit={save}>
            <label>
              종목 티커
              <input
                value={form.ticker}
                onChange={setField("ticker")}
                placeholder="SKHY · 000660.KS · AAPL"
                aria-label="종목 티커"
              />
              <em>한국 6자리 숫자는 .KS를 자동으로 붙여요.</em>
            </label>
            <label>
              총 배정 자산 (원)
              <input
                value={form.total_budget_krw}
                onChange={setField("total_budget_krw")}
                inputMode="numeric"
                placeholder="2000000"
                aria-label="총 배정 자산"
              />
              <em>이 종목에만 쓸 돈 — 남은 현금으로 몇 주 살지 계산해요.</em>
            </label>
            <label>
              보유 수량 (주)
              <input
                value={form.holding_qty}
                onChange={setField("holding_qty")}
                inputMode="decimal"
                placeholder="4"
                aria-label="보유 수량"
              />
              <em>0이면 신규 매수만 판단해요.</em>
            </label>
            <label>
              평단가 ({form.ticker.trim().toUpperCase().endsWith(".KS") ? "원" : "달러"})
              <input
                value={form.avg_price}
                onChange={setField("avg_price")}
                inputMode="decimal"
                placeholder="168"
                aria-label="평단가"
              />
              <em>수익률·손절·익절 판단의 기준이 돼요.</em>
            </label>
            <label>
              규칙
              <select value={form.strategy} onChange={setField("strategy")} aria-label="규칙">
                {(rules?.strategies || Object.keys(strategies)).map((key) => (
                  <option key={key} value={key}>
                    {strategies[key] || key}
                  </option>
                ))}
              </select>
              <em>{strategyHints[form.strategy] || ""}</em>
            </label>
            <label>
              실행 모드
              <select
                value={form.execution_mode}
                onChange={setField("execution_mode")}
                aria-label="실행 모드"
              >
                {(rules?.execution_modes || Object.keys(executionLabels)).map((key) => (
                  <option key={key} value={key}>
                    {executionLabels[key] || key}
                  </option>
                ))}
              </select>
              <em>기본은 신호만 — 실주문은 증권사 키·킬 스위치가 있어야 나가요.</em>
            </label>

            <label>
              본주 티커 (ADR일 때)
              <input
                value={form.base_ticker}
                onChange={setField("base_ticker")}
                placeholder="000660.KS"
                aria-label="본주 티커"
              />
              <em>SKHY라면 000660.KS — 프리미엄 스윙·표시에 함께 써요.</em>
            </label>
            {needsAdr && (
              <>
                <label>
                  ADR 비율 (1 ADR = 본주 몇 주)
                  <input
                    value={form.adr_ratio}
                    onChange={setField("adr_ratio")}
                    inputMode="decimal"
                    aria-label="ADR 비율"
                  />
                  <em>SKHY는 원주 1주를 10주로 쪼갠 ADR이라 0.1이에요.</em>
                </label>
                <label>
                  매수 프리미엄 기준 (% 이하)
                  <input
                    value={form.adr_buy_premium}
                    onChange={setField("adr_buy_premium")}
                    inputMode="decimal"
                    aria-label="매수 프리미엄"
                  />
                </label>
                <label>
                  매도 프리미엄 기준 (% 이상)
                  <input
                    value={form.adr_sell_premium}
                    onChange={setField("adr_sell_premium")}
                    inputMode="decimal"
                    aria-label="매도 프리미엄"
                  />
                </label>
              </>
            )}
            {form.execution_mode === "webhook" && (
              <label>
                웹훅 주소 (JSON POST)
                <input
                  value={form.webhook_url}
                  onChange={setField("webhook_url")}
                  placeholder="https://example.com/hook"
                  aria-label="웹훅 주소"
                />
                <em>매수/매도 신호가 날 때만 {`{action, ticker, price, qty, …}`}를 보내요.</em>
              </label>
            )}
            <label className="inline">
              <input
                type="checkbox"
                checked={form.enabled}
                onChange={setField("enabled")}
                aria-label="자동 점검 켜기"
              />
              장 마감 자동 점검 받기
            </label>
            <label className="inline">
              <input
                type="checkbox"
                checked={form.notify_enabled}
                onChange={setField("notify_enabled")}
                aria-label="푸시 알림 받기"
              />
              🔔 이 종목 푸시 알림 받기 (매수·매도 신호만)
            </label>
          </form>

          <div className="paper-form-actions">
            <button type="button" className="run-btn" onClick={save} disabled={busy}>
              {form.id ? "설정 저장" : "등록"}
            </button>
            <button type="button" className="ghost" onClick={openCreate} disabled={busy}>
              새 종목으로
            </button>
          </div>

          <div className="single-backtest">
            <div className="panel-head">
              <span>📊 백테스트 — 어떤 규칙이 이 종목에 맞는지</span>
              <div className="seg single-period">
                <button
                  type="button"
                  className={period === "1y" ? "active" : ""}
                  onClick={() => runBacktest("1y")}
                  disabled={backtestBusy}
                >
                  1년
                </button>
                <button
                  type="button"
                  className={period === "5y" ? "active" : ""}
                  onClick={() => runBacktest("5y")}
                  disabled={backtestBusy}
                >
                  5년
                </button>
              </div>
            </div>
            <div className="mode-note">
              같은 일봉으로 규칙 4종(본주가 있으면 ADR 프리미엄까지 5종)을 돌려 수익률·최대낙폭(MDD)·
              승률·거래 횟수를 비교해요. 1등은 <b>수익률 − |MDD| × 0.5</b>로 고르고, 규칙이 마음에
              들면 표에서 바로 적용할 수 있어요.
            </div>
            {backtestBusy && <div className="list-empty">계산 중…</div>}
            {backtest && !backtestBusy && (
              <div className="table-box">
                <div className="table-scroll">
                  <table className="paper-table single-table">
                    <thead>
                      <tr>
                        <th>규칙</th>
                        <th>수익률</th>
                        <th>MDD</th>
                        <th>승률</th>
                        <th>거래</th>
                        <th>주수 배율</th>
                        <th>적용</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(backtest.results || []).map((row) => (
                        <tr
                          key={row.strategy}
                          className={row.strategy === backtest.best ? "best" : ""}
                        >
                          <td>
                            {row.strategy === backtest.best ? "🏆 " : ""}
                            {row.label}
                            {row.strategy === form.strategy ? " · 사용 중" : ""}
                          </td>
                          <td className={retClass(row.total_return_pct)}>
                            {row.available ? pct(row.total_return_pct, 1) : "계산 불가"}
                          </td>
                          <td className={retClass(row.mdd_pct)}>
                            {row.mdd_pct === null || row.mdd_pct === undefined
                              ? "-"
                              : pct(row.mdd_pct, 1)}
                          </td>
                          <td>
                            {row.win_rate_pct === null || row.win_rate_pct === undefined
                              ? "-"
                              : `${row.win_rate_pct}%`}
                          </td>
                          <td>{row.trades ?? "-"}</td>
                          <td>
                            {row.final_shares_ratio === null || row.final_shares_ratio === undefined
                              ? "-"
                              : `${Number(row.final_shares_ratio).toFixed(2)}배`}
                          </td>
                          <td>
                            <button
                              type="button"
                              className="ghost"
                              onClick={() => applyStrategy(row.strategy)}
                              disabled={busy || !row.available}
                            >
                              이 규칙 적용
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                <div className="single-backtest-meta">
                  {backtest.ticker} · {backtest.period_label} · {backtest.start} ~ {backtest.end} (
                  {backtest.bars}거래일)
                  {bestRow?.trades ? ` · 1등 거래 ${bestRow.trades}건` : ""}
                  {backtest.regime_now
                    ? ` · 지금 장세 ${backtest.regime_now}`
                    : ""}
                  {backtest.cached ? " · 저장된 계산" : ""}
                </div>
              </div>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
