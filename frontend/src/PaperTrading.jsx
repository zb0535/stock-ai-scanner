import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { RealAccountCard, RealAccountModal } from "./RealAccount";
import { API_BASE, apiError, authHeaders } from "./session";
import OnlineBadge, { OnlineDot } from "./OnlineBadge";
import {
  ResponsiveContainer,
  LineChart,
  Line,
  XAxis,
  YAxis,
  CartesianGrid,
  Tooltip,
  ReferenceLine,
} from "recharts";

const STRATEGIES = [
  { value: "auto", label: "자동(장세 맞춤)" },
  { value: "balanced", label: "균형" },
  { value: "momentum", label: "모멘텀(상승 추세)" },
  { value: "value", label: "가치(저PER)" },
  { value: "oversold", label: "과매도 반등" },
];

// 자동(장세 맞춤) — 시장 상태(레짐)에 따라 당일 동작이 바뀐다(서버 market_regime 판정).
const AUTO_STRATEGY_NOTE =
  "상승장은 모멘텀, 중립장은 신규 매수 대기, 하락장은 과매도 저점매수로 자동 전환됩니다.";

const won = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  const n = Math.round(Number(value));
  return `${n < 0 ? "-" : ""}₩${Math.abs(n).toLocaleString("ko-KR")}`;
};

const pct = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  const n = Number(value);
  return `${n > 0 ? "+" : ""}${n.toFixed(2)}%`;
};

const retClass = (value) => {
  if (value === null || value === undefined) return "flat";
  return Number(value) > 0 ? "up" : Number(value) < 0 ? "down" : "flat";
};

const nativePrice = (value, currency) => {
  if (value === null || value === undefined) return "-";
  if (currency === "KRW") return `₩${Math.round(Number(value)).toLocaleString("ko-KR")}`;
  return `$${Number(value).toLocaleString(undefined, { maximumFractionDigits: 4 })}`;
};

// 주문 입력 파싱 — 쉼표(1,000)·소수 쉼표(1,5) 모두 받는다.
const parseOrderNumber = (text) => {
  const cleaned = String(text ?? "").replace(/,/g, "").replace(/\s/g, "");
  const value = Number(cleaned);
  return Number.isFinite(value) ? value : 0;
};

// 수량 내림 — 한국은 1주 정수, 미국은 0.0001주 단위(서버와 같은 규칙).
const floorShares = (value, currency) =>
  currency === "KRW" ? Math.floor(value + 1e-9) : Math.floor((value + 1e-9) * 10000) / 10000;

const sharesLabel = (row) =>
  row.currency === "KRW"
    ? `${Number(row.shares).toLocaleString("ko-KR")}주`
    : `${Number(row.shares).toLocaleString(undefined, { maximumFractionDigits: 4 })}주`;

// v2.33 — 지금 이 포지션에 적용 중인 동적 손절선. 서버가 14일 ATR로 종목마다 정해 준다.
// `손절선 -6.2% (ATR 3.1%)` / ATR을 못 구한 종목(atr_pct: null)은 `손절선 -5.0% (고정)`.
// null을 Number()로 감싸면 0이 되어 'ATR 0.0%'로 보이므로 타입을 먼저 확인한다.
const stopLossLine = (row) => {
  const stop = row?.stop_loss_pct;
  if (typeof stop !== "number" || !Number.isFinite(stop)) return null;
  const atrPct = row?.atr_pct;
  const hasAtr = typeof atrPct === "number" && Number.isFinite(atrPct) && atrPct > 0;
  return hasAtr
    ? `손절선 ${stop.toFixed(1)}% (ATR ${atrPct.toFixed(1)}%)`
    : `손절선 ${stop.toFixed(1)}% (고정)`;
};

// 서버가 주는 수수료·세금 기준(`fee_policy`)을 사람이 읽는 문장으로.
const feeRow = (policy, market, side) => {
  const row = policy?.[market]?.[side];
  if (!row) return null;
  const parts = [`수수료 ${row.commission_pct}%`];
  if (Number(row.tax_pct) > 0) parts.push(`증권거래세 ${row.tax_pct}%`);
  if (Number(row.fx_spread_pct) > 0) parts.push(`환전 스프레드 ${row.fx_spread_pct}%`);
  return { total: row.total_pct, detail: parts.join(" + ") };
};

// 📈 보유 종목 카드 클릭 — 미니 주가 그래프 + 추가 매수·매도 시트.
// 서버(`GET /api/paper/position/{ticker}`)가 주는 최근 종가(최대 60개)를 SVG 라인으로 그리고
// 내 평단가를 점선으로 겹쳐서 고른다. 주문은 직접 주문(`/api/paper/order`)과 같은 규칙을 쓴다.
function MiniPriceChart({ history, avgPrice, currency }) {
  const rows = (history || []).filter((row) => Number.isFinite(Number(row?.close)));
  if (rows.length < 2) {
    return <div className="list-empty">가격 이력을 불러오지 못했어요(주문은 그대로 넣을 수 있어요).</div>;
  }
  const W = 600;
  const H = 180;
  const PAD = 12;
  const closes = rows.map((row) => Number(row.close));
  const avg = Number(avgPrice) > 0 ? Number(avgPrice) : null;
  const values = avg === null ? closes : [...closes, avg];
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || Math.max(Math.abs(max) * 0.01, 1);
  const px = (index) => PAD + (index / Math.max(closes.length - 1, 1)) * (W - PAD * 2);
  const py = (value) => H - PAD - ((value - min) / span) * (H - PAD * 2);
  const line = closes
    .map((value, index) => `${index === 0 ? "M" : "L"}${px(index).toFixed(1)},${py(value).toFixed(1)}`)
    .join(" ");
  const area = `${line} L${px(closes.length - 1).toFixed(1)},${H - PAD} L${px(0).toFixed(1)},${H - PAD} Z`;
  const last = closes[closes.length - 1];
  const high = Math.max(...closes);
  const low = Math.min(...closes);
  const up = last >= closes[0];
  const stroke = up ? "#059669" : "#dc2626";
  return (
    <div className="price-chart-wrap">
      <svg className="price-chart" viewBox={`0 0 ${W} ${H}`} role="img"
        aria-label={`최근 ${rows.length}거래일 종가 그래프`}>
        <path d={area} fill={stroke} opacity="0.12" />
        <path d={line} fill="none" stroke={stroke} strokeWidth="2" strokeLinejoin="round" />
        {avg !== null && (
          <line x1={PAD} x2={W - PAD} y1={py(avg)} y2={py(avg)}
            stroke="#d97706" strokeWidth="1.4" strokeDasharray="5 4" />
        )}
        <circle cx={px(closes.length - 1)} cy={py(last)} r="3.4" fill={stroke} />
      </svg>
      <div className="price-chart-legend">
        <span>{rows[0]?.date} ~ {rows[rows.length - 1]?.date}</span>
        <span>최고 {nativePrice(high, currency)}</span>
        <span>최저 {nativePrice(low, currency)}</span>
        {avg !== null && <span className="avg">평단 {nativePrice(avg, currency)}</span>}
        <span>현재 {nativePrice(last, currency)}</span>
      </div>
    </div>
  );
}

function PositionSheet({
  position,
  side: initialSide,
  market,
  session,
  feePolicy,
  cashKrw,
  onClose,
  onOrdered,
  onUnauthorized,
}) {
  const ticker = position?.ticker || "";
  const [detail, setDetail] = useState(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [side, setSide] = useState(initialSide === "sell" ? "sell" : "buy");
  const [mode, setMode] = useState("shares");
  const [shares, setShares] = useState("");
  const [amount, setAmount] = useState("");
  const [ratio, setRatio] = useState(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const [error, setError] = useState("");
  const [reload, setReload] = useState(0);

  useEffect(() => {
    if (!ticker) return undefined;
    let alive = true;
    (async () => {
      setLoading(true);
      setLoadError("");
      try {
        const res = await fetch(
          `${API_BASE}/api/paper/position/${encodeURIComponent(ticker)}?market=${market}`,
          { headers: authHeaders(session) }
        );
        if (res.status === 401) {
          onUnauthorized?.();
          throw new Error("로그인이 만료됐어요. 다시 로그인해 주세요.");
        }
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(apiError(body, res.status, "보유 종목 정보를 불러오지 못했어요"));
        if (alive) setDetail(body);
      } catch (err) {
        if (alive) setLoadError(err.message);
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => { alive = false; };
  }, [ticker, market, session, onUnauthorized, reload]);

  const row = detail?.position || position || {};
  const currency = detail?.currency || row.currency || (market === "KR" ? "KRW" : "USD");
  const price = Number(detail?.price || row.current_price) || null;
  const fxRate = currency === "KRW" ? 1 : Number(detail?.fx_rate) || 1;
  const held = Number(row.shares) || 0;
  const avgPrice = Number(row.avg_price) || null;
  const feePct = Number(feePolicy?.[market]?.[side]?.total_pct ?? 0);
  const cashNative = Number(cashKrw || 0) / fxRate;
  const holdValueNative = held * (price || 0);
  const amountValue = parseOrderNumber(amount);
  const sharesValue = parseOrderNumber(shares);
  const previewShares = (() => {
    if (mode !== "amount") return sharesValue > 0 ? sharesValue : null;
    if (side === "sell" && ratio !== null) {
      return ratio >= 1 ? held : floorShares(held * ratio, currency);
    }
    if (!(amountValue > 0) || !price) return null;
    const raw = side === "buy" ? amountValue / (price * (1 + feePct / 100)) : amountValue / price;
    return floorShares(raw, currency);
  })();
  const previewKrw = previewShares && price ? previewShares * price * fxRate : null;
  const estimate = previewKrw === null
    ? null
    : side === "buy" ? previewKrw * (1 + feePct / 100) : previewKrw * (1 - feePct / 100);

  const applyQuick = (fraction) => {
    setError("");
    if (side === "buy") {
      const base = cashNative * fraction;
      setRatio(null);
      setMode("amount");
      setAmount(String(currency === "KRW" ? Math.floor(base) : Math.floor(base * 100) / 100));
      return;
    }
    const base = holdValueNative * fraction;
    setMode("amount");
    setRatio(fraction);
    setAmount(String(currency === "KRW" ? Math.floor(base) : Math.floor(base * 100) / 100));
  };

  const submit = async () => {
    if (busy || !ticker) return;
    const body = { market, side, ticker };
    if (mode === "amount") {
      if (side === "sell" && ratio !== null) {
        body.ratio = ratio;
      } else if (amountValue > 0) {
        body.amount = amountValue;
      } else {
        setError("금액을 입력해 주세요.");
        return;
      }
    } else if (sharesValue > 0) {
      body.shares = sharesValue;
    } else {
      setError("수량을 입력해 주세요.");
      return;
    }
    setBusy(true);
    setError("");
    setNote("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/order`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders(session) },
        body: JSON.stringify(body),
      });
      if (res.status === 401) {
        onUnauthorized?.();
        throw new Error("로그인이 만료됐어요. 다시 로그인해 주세요.");
      }
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(payload, res.status, "주문을 넣지 못했습니다"));
      setNote(payload.order?.message || "주문이 체결됐어요.");
      if (payload.status) onOrdered?.(payload.status);
      setShares("");
      setAmount("");
      setRatio(null);
      setReload((value) => value + 1);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="position-sheet-backdrop" role="presentation" onClick={onClose}>
      <div
        className="position-sheet"
        role="dialog"
        aria-modal="true"
        aria-label={`${row.name || ticker} 보유 상세`}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="position-sheet-head">
          <div>
            <b>{row.name || ticker}</b>
            <span className={`mini-tag ${market === "KR" ? "kr" : ""}`}>{ticker}</span>
            <em className="sub">
              {sharesLabel({ shares: held, currency })} · 평단 {nativePrice(avgPrice, currency)}
            </em>
            {stopLossLine(row) && (
              <em className="sub stop-line">
                {stopLossLine(row)} — 이 선에 닿으면 전량 손절
              </em>
            )}
          </div>
          <button type="button" className="ghost" onClick={onClose}>닫기</button>
        </div>

        {loading && !detail ? (
          <div className="list-empty">가격 그래프 불러오는 중...</div>
        ) : (
          <MiniPriceChart history={detail?.history} avgPrice={avgPrice} currency={currency} />
        )}
        {loadError && <p className="paper-note">⚠️ {loadError}</p>}

        <div className="position-sheet-stats">
          <span>현재가 <b>{nativePrice(price, currency)}</b></span>
          <span>평가 <b>{won(row.market_value_krw)}</b></span>
          <span className={retClass(row.pnl_pct)}>
            평가손익 {pct(row.pnl_pct)} <em>{won(row.pnl_krw)}</em>
          </span>
          <span>보유 현금 <b>{nativePrice(cashNative, currency)}</b></span>
        </div>

        <div className="seg paper-order-side position-sheet-side">
          <button type="button" className={side === "buy" ? "active" : ""}
            onClick={() => { setSide("buy"); setError(""); setNote(""); setRatio(null); }}>
            추가 매수
          </button>
          <button type="button" className={side === "sell" ? "active" : ""}
            onClick={() => { setSide("sell"); setError(""); setNote(""); setRatio(null); }}>
            매도
          </button>
        </div>

        <div className="seg paper-order-mode">
          <button type="button" className={mode === "shares" ? "active" : ""}
            onClick={() => setMode("shares")}>수량</button>
          <button type="button" className={mode === "amount" ? "active" : ""}
            onClick={() => setMode("amount")}>금액</button>
        </div>

        {mode === "shares" ? (
          <label className="position-sheet-input">
            수량 ({currency === "KRW" ? "1주 단위" : "0.0001주 단위"})
            <input inputMode="decimal" value={shares}
              onChange={(event) => setShares(event.target.value.replace(/[^0-9.]/g, "").slice(0, 12))}
              placeholder={currency === "KRW" ? "1" : "0.5"} />
            <em>{side === "sell" ? `보유 ${sharesLabel({ shares: held, currency })}` : `최소 주문 ${won(10000)}`}</em>
          </label>
        ) : (
          <label className="position-sheet-input">
            금액 ({currency === "KRW" ? "원" : "달러"} · 수수료 포함)
            <input inputMode="decimal" value={amount}
              onChange={(event) => {
                setAmount(event.target.value.replace(/[^0-9.,]/g, "").slice(0, 15));
                setRatio(null);
              }}
              placeholder={currency === "KRW" ? "100000" : "50"} />
            <em>
              {side === "buy"
                ? `쓸 수 있는 현금 ${nativePrice(cashNative, currency)}`
                : `보유 평가 ${nativePrice(holdValueNative, currency)}`}
            </em>
          </label>
        )}

        <div className="paper-order-quick">
          <button type="button" className="ghost" onClick={() => applyQuick(0.25)}>25%</button>
          <button type="button" className="ghost" onClick={() => applyQuick(0.5)}>50%</button>
          <button type="button" className="ghost" onClick={() => applyQuick(1)}>
            {side === "buy" ? "최대" : "전량"}
          </button>
          {estimate !== null && (
            <em className="sub">
              예상 {side === "buy" ? "지출" : "입금"} {won(estimate)}
              {previewShares > 0 ? ` · 약 ${currency === "KRW"
                ? `${Math.round(previewShares).toLocaleString("ko-KR")}주`
                : `${previewShares.toLocaleString(undefined, { maximumFractionDigits: 4 })}주`}` : ""}
            </em>
          )}
        </div>

        <button type="button" className={`run-btn ${side === "sell" ? "sell" : ""}`}
          onClick={submit} disabled={busy || loading && !detail}>
          {busy ? "주문 중..." : `${side === "buy" ? "🛒 추가 매수" : "💸 매도"} 주문 실행`}
        </button>

        {note && <p className="paper-note">✅ {note}</p>}
        {error && <p className="paper-note error">⚠️ {error}</p>}
      </div>
    </div>
  );
}

function FeePolicyNote({ policy }) {
  if (!policy?.KR || !policy?.US) return null;
  const krBuy = feeRow(policy, "KR", "buy");
  const krSell = feeRow(policy, "KR", "sell");
  const usBuy = feeRow(policy, "US", "buy");
  const usSell = feeRow(policy, "US", "sell");
  return (
    <div className="paper-fee-note">
      <strong>거래 비용 반영</strong>
      {krBuy && (
        <span>
          🇰🇷 매수 <b>{krBuy.total}%</b> · 매도 <b>{krSell?.total}%</b>
          <em> ({krSell?.detail})</em>
        </span>
      )}
      {usBuy && (
        <span>
          🇺🇸 매수 <b>{usBuy.total}%</b> · 매도 <b>{usSell?.total}%</b>
          <em> ({usBuy.detail})</em>
        </span>
      )}
      <em className="paper-fee-rule">
        매도 판단(손절/익절/트레일링 스탑)은 주가 등락이 아니라 수수료·세금·환차를 모두 뺀 순수익률 기준입니다.
      </em>
    </div>
  );
}

// 서버 시각(ISO)을 KST "11-24 18:57"로 — 브라우저 시간대와 무관하게 같은 표기를 쓴다.
const kstDateTime = (iso) => {
  if (!iso) return "-";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return String(iso);
  const kst = new Date(date.getTime() + 9 * 60 * 60 * 1000);
  const pad = (value) => String(value).padStart(2, "0");
  return `${pad(kst.getUTCMonth() + 1)}-${pad(kst.getUTCDate())} ${pad(kst.getUTCHours())}:${pad(kst.getUTCMinutes())}`;
};

// 🔔 매매 내역 팝업의 "지난번 확인" 기준 — 브라우저(localStorage)에 계정·시장별로 저장한다.
//   seen: 마지막으로 본 체결 id(이보다 큰 id만 새 거래로 본다)
//   hide: "오늘 하루 그만보기"를 누른 KST 날짜(YYYY-MM-DD)
const kstToday = () => new Date(Date.now() + 9 * 60 * 60 * 1000).toISOString().slice(0, 10);
const TRADE_SEEN_KEY = (userId, market) =>
  `stockai.paperTrades.seen.v1:${userId ?? "me"}:${market || "US"}`;
const TRADE_HIDE_KEY = (userId, market) =>
  `stockai.paperTrades.hide.v1:${userId ?? "me"}:${market || "US"}`;
const storageGet = (key) => {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null; // 사생활 보호 모드 등 저장소를 못 쓰는 브라우저
  }
};
const storageSet = (key, value) => {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // 저장에 실패하면 다음 접속에 또 뜰 뿐 — 매매 화면은 그대로 쓴다.
  }
};

// 매도 체결의 수익률 — `settle_krw - realized_pnl_krw`가 그 매도분의 원가다(수수료·세금 반영 순액).
const tradeReturnPct = (trade) => {
  if (trade?.realized_pnl_krw === null || trade?.realized_pnl_krw === undefined) return null;
  const cost = Number(trade.settle_krw) - Number(trade.realized_pnl_krw);
  if (!(cost > 0)) return null;
  return (Number(trade.realized_pnl_krw) / cost) * 100;
};

// 🔔 AI 모의투자 탭에 들어올 때 — 지난번 확인 이후 **새로 체결된** 매수·매도만 보여 주는 팝업.
//   처음 방문(저장된 기준 없음)에는 최근 내역을 보여 주고, 닫을 때 그 시점까지를 "확인함"으로 저장한다.
function TradeHistoryModal({ items, firstRun, market, onClose, onHideToday }) {
  const label = market === "KR" ? "한국" : "미국";
  return (
    <div className="paper-modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="paper-modal paper-trades-modal"
        role="dialog"
        aria-modal="true"
        aria-label="새 매매 내역"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="paper-modal-head">
          <div>
            <h3>🔔 {firstRun ? "최근 매매 내역" : "새 매매 내역"}</h3>
            <p>
              {label} 계좌 · {items.length}건 ·{" "}
              {firstRun
                ? "처음 확인이라 최근 체결을 보여 드려요. 닫으면 다음부터는 그 뒤에 생긴 것만 알려 드립니다."
                : "지난번 확인 이후 체결된 내역입니다."}
            </p>
          </div>
          <button type="button" className="ghost" onClick={onClose}>닫기</button>
        </div>
        <div className="trades-modal-list">
          {items.map((trade) => {
            const side = String(trade.side || "").toUpperCase();
            const sell = side === "SELL";
            const dividend = side === "DIVIDEND";
            const returnPct = sell ? tradeReturnPct(trade) : null;
            return (
              <div className={`trades-modal-row ${dividend ? "dividend" : sell ? "sell" : "buy"}`} key={trade.id}>
                <div className="trades-modal-line">
                  <span className={`side ${dividend ? "dividend" : sell ? "sell" : "buy"}`}>
                    {dividend ? "배당" : sell ? "매도" : "매수"}
                  </span>
                  <b>{trade.name && trade.name !== trade.ticker ? trade.name : trade.ticker}</b>
                  {trade.name && trade.name !== trade.ticker && (
                    <span className={`mini-tag ${trade.market === "KR" ? "kr" : ""}`}>{trade.ticker}</span>
                  )}
                  <em className="sub">{kstDateTime(trade.traded_at)}</em>
                </div>
                <div className="trades-modal-line">
                  <span>{sharesLabel(trade)}</span>
                  <span className="sub">{nativePrice(trade.price, trade.currency)}</span>
                  <span>{won(trade.amount_krw)}</span>
                  {sell ? (
                    trade.realized_pnl_krw === null || trade.realized_pnl_krw === undefined ? null : (
                      <span className={`ret ${retClass(trade.realized_pnl_krw)}`}>
                        {won(trade.realized_pnl_krw)}
                        {returnPct === null ? "" : ` (${pct(returnPct)})`}
                      </span>
                    )
                  ) : (
                    <span className="sub">{dividend ? "세후 입금" : "지출"} {won(trade.settle_krw)}</span>
                  )}
                </div>
                {trade.reason && <p className="trades-modal-reason">{trade.reason}</p>}
              </div>
            );
          })}
        </div>
        <div className="trades-modal-actions">
          <button type="button" className="run-btn" onClick={onClose}>확인</button>
          <button type="button" className="ghost" onClick={onHideToday}>오늘 하루 그만보기</button>
        </div>
        <p className="paper-modal-foot">
          새 거래가 없으면 팝업은 뜨지 않아요. 지난 매매는 아래 📜 거래 내역에서 언제든 볼 수 있습니다.
        </p>
      </div>
    </div>
  );
}

// ✏️ 실제 체결가 수정 — 관리자가 연 계좌(`allow_trade_edit`)에서 AI가 기록한 매수가와 실제
//   체결가가 다를 때 그 매수 체결의 단가를 바로잡는다. 저장하면 서버가 수수료·지출·현금·평단을
//   새 단가로 다시 계산해 계좌 전체를 새로 그린다(매도·배당 체결은 고칠 수 없다).
function TradePriceDialog({ trade, busy, error, onSubmit, onClose }) {
  const [price, setPrice] = useState(
    trade ? String(Math.round(Number(trade.price) * 100) / 100) : ""
  );
  const value = parseOrderNumber(price);
  return (
    <div className="paper-modal-backdrop" role="presentation" onClick={busy ? undefined : onClose}>
      <form
        className="paper-modal"
        role="dialog"
        aria-modal="true"
        aria-label="실제 체결가 수정"
        onClick={(event) => event.stopPropagation()}
        onSubmit={(event) => {
          event.preventDefault();
          if (!(value > 0)) return;
          onSubmit(value);
        }}
      >
        <div className="paper-modal-head">
          <div>
            <h3>✏️ 실제 체결가 수정</h3>
            <p>
              {trade?.name && trade.name !== trade.ticker ? trade.name : trade?.ticker} ·{" "}
              {sharesLabel(trade || {})} · {kstDateTime(trade?.traded_at)}
            </p>
          </div>
          <button type="button" className="ghost" onClick={onClose} disabled={busy}>
            닫기
          </button>
        </div>
        <div className="paper-form">
          <label>
            지금 기록된 체결가
            <em className="sub">
              {nativePrice(trade?.price, trade?.currency)} · 지출 {won(trade?.settle_krw)}
            </em>
          </label>
          <label>
            새 체결가 ({trade?.currency === "KRW" ? "원" : "달러"})
            <input
              inputMode="decimal"
              value={price}
              onChange={(event) => setPrice(event.target.value.replace(/[^0-9.,]/g, ""))}
              placeholder={trade?.currency === "KRW" ? "72000" : "211.37"}
              autoFocus
            />
            <em>
              단가를 바꾸면 금액·수수료·정산액과 계좌 현금, 그 종목 평단·원가가 함께 다시 계산됩니다.
            </em>
          </label>
        </div>
        {error && <div className="error">⚠️ {error}</div>}
        <div className="paper-form-actions">
          <button type="submit" className="run-btn" disabled={busy || !(value > 0)}>
            {busy ? "저장 중..." : "체결가 저장"}
          </button>
        </div>
      </form>
    </div>
  );
}

// 🏆 v2.30 — 주간 1등·최고 수익 종목 요약 + 수익률 추이 겹쳐 보기.
const TREND_COLORS = ["#4f46e5", "#0ea5e9", "#059669", "#d97706", "#7c3aed", "#dc2626",
  "#0891b2", "#65a30d"];

function RankTrendCard({ rows, me, weeklyTop: weeklyTopProp, bestStock: bestStockProp }) {
  const ranked = useMemo(
    () => (rows || []).filter((row) => Array.isArray(row.history) && row.history.length),
    [rows]
  );
  const weeklyTop = useMemo(() => {
    if (weeklyTopProp) return weeklyTopProp;
    const list = (rows || []).filter((row) => row.weekly_return_pct !== null && row.weekly_return_pct !== undefined);
    if (!list.length) return null;
    return list.reduce((best, row) =>
      Number(row.weekly_return_pct) > Number(best.weekly_return_pct) ? row : best
    );
  }, [rows, weeklyTopProp]);
  const bestStock = useMemo(() => {
    if (bestStockProp) return bestStockProp;
    const list = (rows || []).filter((row) => row.best_stock).map((row) => row.best_stock);
    if (!list.length) return null;
    return list.reduce((best, row) => (Number(row.pnl_pct) > Number(best.pnl_pct) ? row : best));
  }, [rows, bestStockProp]);
  // 기본은 소수 참여자(6명 이하)면 전부, 많으면 나 + 상위 3명만 켜 두고 칩으로 더하고 끈다.
  // v2.31 — 칩 클릭 후 Set이 들어와 activeIds.includes에서 화면이 크래시하던 버그를 Set으로 통일해 고침.
  const defaultIds = useMemo(() => {
    const ids = new Set();
    if (!ranked.length) return ids;
    if (ranked.length <= 6) {
      ranked.forEach((row) => ids.add(String(row.user_id)));
      return ids;
    }
    ranked.slice(0, 3).forEach((row) => ids.add(String(row.user_id)));
    if (me !== undefined && me !== null) ids.add(String(me));
    return ids;
  }, [ranked, me]);
  const [picked, setPicked] = useState(null);
  const activeIds = picked ?? defaultIds;
  const toggle = (id) => {
    const next = new Set(activeIds);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setPicked(next);
  };
  const visible = ranked.filter((row) => activeIds.has(String(row.user_id)));
  const chart = useMemo(() => {
    const byDate = new Map();
    visible.forEach((row) => {
      row.history.forEach((point) => {
        const key = point.date;
        if (!byDate.has(key)) byDate.set(key, { date: key });
        byDate.get(key)[`u${row.user_id}`] = point.return_pct;
      });
    });
    return [...byDate.values()].sort((a, b) => (a.date < b.date ? -1 : a.date > b.date ? 1 : 0));
  }, [visible]);
  const nicknameOf = (row) => row.nickname || `#${row.user_id}`;

  if (!ranked.length) {
    return (
      <div className="list-empty trend-empty">
        아직 수익률 기록이 하루치뿐입니다. AI 매매가 하루 더 돌면 참여자별 추이 선이 그려집니다.
      </div>
    );
  }

  return (
    <div className="trend-card">
      <div className="trend-summary">
        <div className="trend-summary-item">
          <span>🏆 주간 1등 · 최근 7일</span>
          {weeklyTop ? (
            <>
              <b>{nicknameOf(weeklyTop)}</b>
              <em className={retClass(weeklyTop.weekly_return_pct)}>
                {pct(weeklyTop.weekly_return_pct)} 변화
              </em>
            </>
          ) : (
            <b className="sub">아직 7일 기록이 없음</b>
          )}
        </div>
        <div className="trend-summary-item">
          <span>💎 최고 수익 종목</span>
          {bestStock ? (
            <>
              <b>
                {bestStock.name || bestStock.ticker}
                <em className="sub"> {bestStock.ticker}</em>
              </b>
              <em className={retClass(bestStock.pnl_pct)}>
                {pct(bestStock.pnl_pct)} · {bestStock.nickname || "보유 중"}
                {bestStock.source === "closed" ? " · 청산" : ""}
              </em>
            </>
          ) : (
            <b className="sub">아직 보유·청산 기록이 없음</b>
          )}
        </div>
      </div>

      <div className="trend-chips" role="group" aria-label="수익률 추이 참여자">
        {ranked.map((row, index) => {
          const on = activeIds.has(String(row.user_id));
          return (
            <button
              key={row.user_id}
              type="button"
              className={`trend-chip ${on ? "on" : ""}`}
              style={on ? { borderColor: TREND_COLORS[index % TREND_COLORS.length], color: TREND_COLORS[index % TREND_COLORS.length] } : undefined}
              onClick={() => toggle(String(row.user_id))}
              aria-pressed={on}
            >
              {String(row.user_id) === String(me) ? "나" : nicknameOf(row)}
            </button>
          );
        })}
      </div>

      {visible.length === 0 ? (
        <div className="list-empty">참여자를 한 명 이상 골라 주세요.</div>
      ) : (
        <div className="chart-wrap trend-chart">
          <ResponsiveContainer width="100%" height={230}>
            <LineChart data={chart} margin={{ top: 10, right: 12, left: 0, bottom: 0 }}>
              <CartesianGrid strokeDasharray="3 3" stroke="#e3e9f2" />
              <XAxis dataKey="date" tick={{ fill: "#94a3b8", fontSize: 11 }} minTickGap={24} />
              <YAxis tick={{ fill: "#94a3b8", fontSize: 11 }} tickFormatter={(value) => `${Number(value).toFixed(1)}%`} />
              <Tooltip
                contentStyle={{ background: "#ffffff", border: "1px solid #e3e9f2", borderRadius: "12px", color: "#0f172a", boxShadow: "0 10px 26px -14px rgba(15, 23, 42, 0.3)" }}
                formatter={(value, key) => {
                  const row = visible.find((item) => `u${item.user_id}` === key);
                  return [pct(value), row ? nicknameOf(row) : key];
                }}
              />
              <ReferenceLine y={0} stroke="#94a3b8" strokeDasharray="4 4" />
              {visible.map((row, index) => (
                <Line
                  key={row.user_id}
                  type="monotone"
                  dataKey={`u${row.user_id}`}
                  name={nicknameOf(row)}
                  stroke={TREND_COLORS[index % TREND_COLORS.length]}
                  // 하루치 기록뿐인 참여자(예: 새로 온 ㅊ민우)는 점이 없으면 선도 안 보이므로 점을 찍는다.
                  dot={chart.length <= 2 || row.history.length < 2
                    ? { r: 3, strokeWidth: 0, fill: TREND_COLORS[index % TREND_COLORS.length] }
                    : false}
                  activeDot={{ r: 4 }}
                  strokeWidth={2.2}
                  connectNulls
                />
              ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}
      <p className="paper-caption">
        두 계좌(미국·한국)의 그날 총자산을 시드 대비 수익률로 그린 선입니다. 기록이 없는 날은 선이 끊깁니다.
      </p>
    </div>
  );
}

// 📋 오늘 AI 추천 체크리스트 — 추천 목록과 체크·실제 체결가 입력.
function ChecklistRow({ item, busy, onSave, onToggle }) {
  const [price, setPrice] = useState(
    item.actual_price !== null && item.actual_price !== undefined ? String(item.actual_price) : ""
  );
  const guide =
    item.guide_low || item.guide_high
      ? `${nativePrice(item.guide_low, item.currency)} ~ ${nativePrice(item.guide_high, item.currency)}`
      : "-";
  return (
    <div className={`check-row ${item.checked ? "done" : ""}`}>
      <label className="check-head">
        <input
          type="checkbox"
          checked={Boolean(item.checked)}
          disabled={busy}
          onChange={(event) => onToggle(item, event.target.checked)}
        />
        <span className={`side ${item.side === "BUY" ? "buy" : "sell"}`}>{SIDE_LABEL[item.side] || item.side}</span>
        <b>{item.name || item.ticker}</b>
        <span className={`mini-tag ${item.market === "KR" ? "kr" : ""}`}>{item.ticker}</span>
        <span className={`check-status ${item.status}`}>{REC_STATUS_LABEL[item.status] || item.status}</span>
      </label>
      <div className="check-meta">
        기준가 <b>{nativePrice(item.base_price, item.currency)}</b>
        <span className="sub"> · 가이드(±1%) {guide}</span>
      </div>
      {item.reason && <p className="check-reason">{item.reason}</p>}
      <div className="check-fill">
        <input
          type="number"
          inputMode="decimal"
          step="any"
          min="0"
          value={price}
          placeholder={`실제 체결가 (${nativePrice(item.actual_price ?? item.base_price, item.currency)})`}
          onChange={(event) => setPrice(event.target.value)}
          disabled={busy}
          aria-label={`${item.name || item.ticker} 실제 체결가`}
        />
        <button
          type="button"
          className="ghost check-save"
          disabled={busy || !Number(price)}
          onClick={() => onSave(item, Number(price))}
        >
          실제 체결가 저장
        </button>
      </div>
    </div>
  );
}

function TodayChecklistCard({ checklist, busy, onSave, onToggle }) {
  const items = checklist?.items || [];
  if (!items.length) {
    return (
      <div className="list-empty">
        오늘 추천이 아직 없습니다. AI 매매가 한 번 돌면 오늘의 매수·매도 후보와 ±1% 가이드가가 여기에 쌓입니다.
      </div>
    );
  }
  return (
    <>
      <p className="paper-caption">
        AI가 오늘 뽑은 후보입니다. 체크하면 기록되고, 실제 체결가를 넣으면 기존 체결 기록·현금·수익률에 바로 반영됩니다.
        가이드는 예약 주문용 여유 가격(매수 +1% · 매도 -1%)입니다.
      </p>
      <div className="check-list">
        {items.map((item) => (
          <ChecklistRow
            key={`${item.side}:${item.ticker}:${item.actual_price ?? ""}`}
            item={item}
            busy={busy}
            onSave={onSave}
            onToggle={onToggle}
          />
        ))}
      </div>
    </>
  );
}

// 📝 Top 3 승인 대기 — 승인 체결 / 건너뛰기.
function ApprovalCard({ approvals, busy, onApprove, onSkip }) {
  const items = approvals?.items || [];
  if (!items.length) {
    return (
      <div className="list-empty">
        승인 대기 중인 추천이 없습니다. 실행 모드가 ‘Top 3 추천 승인’이면 자동 실행 시각에 후보가 최대 3건까지 여기에 남습니다.
      </div>
    );
  }
  return (
    <div className="approval-list">
      {items.map((item) => (
        <div key={item.id} className="approval-row">
          <div className="approval-head">
            <span className={`side ${item.side === "BUY" ? "buy" : "sell"}`}>{SIDE_LABEL[item.side] || item.side}</span>
            <b>{item.name || item.ticker}</b>
            <span className={`mini-tag ${item.market === "KR" ? "kr" : ""}`}>{item.ticker}</span>
          </div>
          <div className="approval-meta">
            기준가 <b>{nativePrice(item.base_price, item.currency)}</b>
            {item.amount_krw ? <span className="sub"> · 금액 {won(item.amount_krw)}</span> : null}
            {item.side === "SELL" && item.fraction < 1 ? (
              <span className="sub"> · 보유 {Math.round(item.fraction * 100)}%</span>
            ) : null}
          </div>
          {item.reason && <p className="check-reason">{item.reason}</p>}
          <div className="approval-actions">
            <button type="button" className="run-btn" disabled={busy} onClick={() => onApprove(item)}>
              ✅ 승인 체결
            </button>
            <button type="button" className="ghost" disabled={busy} onClick={() => onSkip(item)}>
              ⏭️ 건너뛰기
            </button>
          </div>
        </div>
      ))}
    </div>
  );
}

// 🏆 지인 수익률 랭킹 — 순위·닉네임·AI 모드 배지·합산/미장/국장 수익률. PIN·토큰은 서버가 보내지 않는다.
// 행을 누르면 그 친구의 보유 종목 팝업이 열리고, 관리자는 PIN 재설정·계정 삭제 버튼도 본다.
// 🏆 지인 수익률 랭킹 — 순위·닉네임·AI 모드 배지·합산/미장/국장 수익률.
//   PIN·토큰·전략은 서버가 보내지 않는다. 관리자용 조작(시드·PIN·삭제)은 🛠️ 관리자 페이지로 옮겼다.
//   v2.22 — 접속 중인 사람은 닉네임 앞 초록 점(🟢)으로 표시한다.
function LeaderboardCard({ rows, me, onlineCount = 0, onlineUsers = [], onOpenProfile }) {
  if (!rows?.length) return <div className="list-empty">아직 참가자가 없어요.</div>;
  return (
    <div className="paper-rank">
      <div className="paper-rank-online">
        <OnlineBadge count={onlineCount} users={onlineUsers} hint="지금 접속 중인 지인 보기" />
      </div>
      <div className="table-scroll">
        <table className="paper-table paper-rank-table">
          <thead>
            <tr>
              <th>순위</th>
              <th>닉네임</th>
              <th>AI</th>
              <th>합산</th>
              <th>🇺🇸 미국</th>
              <th>🇰🇷 한국</th>
              <th>총자산</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr
                key={row.user_id}
                className={`${row.user_id === me ? "me" : ""} rank-clickable`}
                onClick={() => onOpenProfile?.(row)}
                title={`${row.nickname}님 보유 종목 보기`}
              >
                <td className="rank-cell">
                  {row.rank === 1 ? "🥇" : row.rank === 2 ? "🥈" : row.rank === 3 ? "🥉" : row.rank}
                </td>
                <td>
                  <OnlineDot online={row.is_online} />
                  <b>{row.nickname}</b>
                  {row.is_admin && <span className="mini-tag">관리자</span>}
                  {row.user_id === me && <span className="mini-tag">나</span>}
                </td>
                <td><AiBadge mode={row} /></td>
                <td>
                  <span className={`ret ${retClass(row.total_return_pct)}`}>
                    {pct(row.total_return_pct)}
                  </span>
                </td>
                <td>
                  <span className={`ret ${retClass(row.us?.total_return_pct)}`}>
                    {pct(row.us?.total_return_pct)}
                  </span>
                </td>
                <td>
                  <span className={`ret ${retClass(row.kr?.total_return_pct)}`}>
                    {pct(row.kr?.total_return_pct)}
                  </span>
                </td>
                <td>{won(row.total_value_krw)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function Accordion({ icon, title, subtitle, badge, open, onToggle, children, className = "" }) {
  return (
    <section className={`panel paper-accordion ${open ? "open" : ""} ${className}`}>
      <button
        type="button"
        className="paper-accordion-head"
        onClick={onToggle}
        aria-expanded={open}
      >
        <span className="paper-accordion-icon" aria-hidden="true">{icon}</span>
        <span className="paper-accordion-text">
          <strong>{title}</strong>
          {subtitle && <em>{subtitle}</em>}
        </span>
        {badge && <span className="paper-accordion-badge">{badge}</span>}
        <span className={`paper-accordion-arrow ${open ? "up" : ""}`} aria-hidden="true">▾</span>
      </button>
      {open && <div className="paper-accordion-body">{children}</div>}
    </section>
  );
}

// 🤖 AI 모드 4분할 칩 — 둘 다 / 매수만 / 매도만 / 끄기.
const AI_MODES = [
  { value: "both", label: "AI 전체", hint: "매수·매도" },
  { value: "buy_only", label: "매수만", hint: "매도 생략" },
  { value: "sell_only", label: "매도만", hint: "매수 생략" },
  { value: "off", label: "끄기", hint: "수동만" },
];

const aiModeOf = (account) => {
  const code = String(account?.auto_mode || "").trim().toLowerCase();
  if (AI_MODES.some((item) => item.value === code)) return code;
  return account?.auto_enabled === false ? "off" : "both";
};

const AI_MODE_LABEL = {
  both: "AI 전체",
  buy_only: "매수만",
  sell_only: "매도만",
  off: "수동",
};

// v2.30 — 실행 모드(완전 자동 / Top 3 추천 승인)와 안전장치 기본값.
const EXECUTION_MODES = [
  { value: "auto", label: "완전 자동", hint: "지금처럼 바로 체결" },
  { value: "top3_approval", label: "Top 3 추천 승인", hint: "승인 뒤 체결" },
];

const executionModeOf = (account) =>
  String(account?.execution_mode || "").trim() === "top3_approval" ? "top3_approval" : "auto";

const SIDE_LABEL = { BUY: "매수", SELL: "매도" };
const REC_STATUS_LABEL = {
  pending: "추천만",
  auto_filled: "AI 체결",
  done: "체크 완료",
  skipped: "건너뜀",
};

/** 두 계좌를 합친 AI 모드 — 랭킹 행 배지 하나로 줄인다(문자열 모드도 그대로 받는다). */
const mergedAiMode = (row) => {
  if (typeof row === "string") {
    const code = row.trim().toLowerCase();
    return AI_MODES.some((item) => item.value === code) ? code : "both";
  }
  const modes = [row?.ai_mode, row?.us?.ai_mode, row?.kr?.ai_mode]
    .map((value) => String(value || "").trim().toLowerCase())
    .filter((value) => AI_MODES.some((item) => item.value === value));
  if (!modes.length) return String(row?.ai_mode || "both").toLowerCase();
  const active = modes.filter((mode) => mode !== "off");
  if (!active.length) return "off";
  if (active.every((mode) => mode === "buy_only")) return "buy_only";
  if (active.every((mode) => mode === "sell_only")) return "sell_only";
  return "both";
};

function AiBadge({ mode }) {
  const code = mergedAiMode(mode) || "both";
  return (
    <span className={`ai-badge ${code}`} title={`AI 모드: ${AI_MODE_LABEL[code]}`}>
      {code === "off" ? "👤" : "🤖"} {AI_MODE_LABEL[code]}
    </span>
  );
}

// 🏆 친구 계좌 관전 팝업 — 계좌 요약과 **보유 종목**만 보여 준다(규칙·전략·PIN은 서버가 안 보낸다).
function FriendProfileModal({ profile, busy, error, onClose }) {
  const accounts = [profile?.us, profile?.kr].filter(Boolean);
  return (
    <div className="paper-modal-backdrop" role="presentation" onClick={onClose}>
      <div
        className="paper-modal paper-profile-modal"
        role="dialog"
        aria-modal="true"
        aria-label={`${profile?.nickname || "친구"} 계좌 보유 종목`}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="paper-modal-head">
          <div>
            <h3>🏆 {profile?.nickname || "친구"}님 계좌</h3>
            <p>
              두 계좌 합산 {won(profile?.total_value_krw)} ·{" "}
              <span className={retClass(profile?.total_return_pct)}>{pct(profile?.total_return_pct)}</span> ·{" "}
              보유 {profile?.positions_count ?? 0}종목
            </p>
          </div>
          <button type="button" className="ghost" onClick={onClose}>닫기</button>
        </div>
        {busy && <div className="list-empty">친구 계좌 불러오는 중...</div>}
        {error && <div className="error">⚠️ {error}</div>}
        {!busy && !error && accounts.map((account) => (
          <div className="profile-account" key={account.account_id || account.market}>
            <div className="profile-account-head">
              <b>{account.label || account.market}</b>
              <AiBadge mode={account.ai_mode} />
              <span className={`ret ${retClass(account.total_return_pct)}`}>
                {pct(account.total_return_pct)}
              </span>
            </div>
            <p className="sub">
              총 {won(account.total_value_krw)} · 현금 {won(account.cash_krw)} · 보유 {account.positions_count ?? 0}종목
            </p>
            {(account.holdings || []).length === 0 ? (
              <div className="list-empty">보유 종목이 없어요.</div>
            ) : (
              <div className="table-scroll">
                <table className="paper-table paper-profile-table">
                  <thead>
                    <tr>
                      <th>종목</th>
                      <th>수량</th>
                      <th>평가액</th>
                      <th>수익률</th>
                      <th>순수익률</th>
                    </tr>
                  </thead>
                  <tbody>
                    {account.holdings.map((holding) => (
                      <tr key={`${account.market}-${holding.ticker}`}>
                        <td>
                          <b>{holding.name || holding.ticker}</b>
                          <span className={`mini-tag ${holding.market === "KR" ? "kr" : ""}`}>
                            {holding.ticker}
                          </span>
                        </td>
                        <td>
                          {holding.currency === "KRW"
                            ? `${Math.round(Number(holding.shares) || 0).toLocaleString("ko-KR")}주`
                            : `${Number(holding.shares || 0).toLocaleString(undefined, { maximumFractionDigits: 4 })}주`}
                        </td>
                        <td>{won(holding.market_value_krw)}</td>
                        <td>
                          <span className={`ret ${retClass(holding.pnl_pct)}`}>{pct(holding.pnl_pct)}</span>
                        </td>
                        <td>
                          <span className={`ret ${retClass(holding.net_pnl_pct)}`}>{pct(holding.net_pnl_pct)}</span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        ))}
        <p className="paper-modal-foot">
          공개 범위만 보입니다 — 매수·매도 규칙과 맞춤 전략은 본인만 볼 수 있어요.
        </p>
      </div>
    </div>
  );
}

// 🌡️ 시장 상태(레짐) 배너(v2.28) — 지금 지수가 상승장·중립·하락장인지와, 하락장이면 무엇을
// 줄이고 있는지 한 줄로 보여 준다. 서버가 `/api/paper/status`의 `market_regime`으로 내려준다.
function RegimeBanner({ regime, market }) {
  if (!regime) return null;
  const code = ["bull", "neutral", "bear"].includes(regime.regime) ? regime.regime : "neutral";
  const index = regime.index || (market === "KR" ? "코스피" : "S&P 500");
  const above = regime.above_ma20_pct;
  const ret5 = regime.ret5_pct;
  return (
    <div className={`paper-regime ${code}`}>
      <div className="paper-regime-head">
        <span className="paper-regime-badge">
          {regime.emoji || "⚖️"} {regime.label || "중립"}
        </span>
        <span className="paper-regime-index">{index}</span>
        {above !== null && above !== undefined && (
          <span className={`ret ${retClass(above)}`}>20일선 대비 {pct(above)}</span>
        )}
        {ret5 !== null && ret5 !== undefined && (
          <span className={`ret ${retClass(ret5)}`}>최근 5일 {pct(ret5)}</span>
        )}
        {code === "bear" && (
          <span className="paper-regime-guard">
            현금 {regime.cash_target_pct ?? 35}% 유지 · 매수 금액 {regime.buy_scale_pct ?? 50}%
            {regime.max_buys ? ` · 최대 ${regime.max_buys}종목` : ""}
          </span>
        )}
        {regime.available === false && <span className="sub">지수 조회 실패 — 중립으로 진행</span>}
      </div>
      {regime.note && <p className="paper-regime-note">{regime.note}</p>}
    </div>
  );
}

// 🧠 AI 매매 복기(v2.28) — 끝난 거래의 승률·매도 유형·매수 신호별 성과.
// 비율이 null이면 '표본 없음'이다(0%로 보이지 않게 —로 비운다).
function ReviewSection({ review, loading, error, onRetry }) {
  if (loading) return <div className="list-empty">복기 통계를 계산하는 중...</div>;
  if (error) {
    return (
      <div className="list-empty">
        {error}{" "}
        <button type="button" className="ghost" onClick={onRetry}>다시 시도</button>
      </div>
    );
  }
  if (!review) return <div className="list-empty">복기 통계가 아직 없습니다.</div>;
  const overall = review.overall || {};
  const closed = Number(overall.closed || 0);
  if (!closed) {
    return (
      <div className="list-empty">
        아직 끝난 거래가 없습니다. 매도가 체결되면 승률·매도 유형·매수 신호별 성과가 여기에 쌓입니다.
      </div>
    );
  }
  const rate = (value) =>
    value === null || value === undefined ? "표본 없음" : `${Number(value).toFixed(1)}%`;
  const empty = (row) => !row || !row.count;
  return (
    <div className="paper-review">
      <div className="score-metrics paper-review-metrics">
        <div className="metric">
          <span>끝난 거래</span>
          <strong>{closed}건</strong>
          <em>이긴 거래 {overall.wins ?? 0} · 진 거래 {overall.losses ?? 0}</em>
        </div>
        <div className="metric">
          <span>승률</span>
          <strong>{rate(overall.win_rate_pct)}</strong>
          <em>수수료·세금·환차 뺀 순액 기준</em>
        </div>
        <div className="metric">
          <span>평균 수익률</span>
          <strong className={retClass(overall.avg_return_pct)}>{pct(overall.avg_return_pct)}</strong>
          <em>거래 1건당 평균 {won(overall.avg_pnl_krw)}</em>
        </div>
        <div className="metric">
          <span>총 실현 손익</span>
          <strong className={retClass(overall.realized_pnl_krw)}>{won(overall.realized_pnl_krw)}</strong>
          <em>세후 배당금은 제외</em>
        </div>
      </div>

      <h4 className="paper-review-title">매도 유형별</h4>
      <div className="table-scroll">
        <table className="paper-table paper-review-table">
          <thead>
            <tr>
              <th>유형</th>
              <th>건수</th>
              <th>승률</th>
              <th>평균 수익률</th>
              <th>실현 손익</th>
            </tr>
          </thead>
          <tbody>
            {(review.by_sell_reason || []).map((row) => (
              <tr key={row.key} className={empty(row) ? "muted" : ""}>
                <td>{row.label}</td>
                <td>{row.count}건</td>
                <td>{rate(row.win_rate_pct)}</td>
                <td className={retClass(row.avg_return_pct)}>{pct(row.avg_return_pct)}</td>
                <td className={retClass(row.realized_pnl_krw)}>{won(row.realized_pnl_krw)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <h4 className="paper-review-title">매수 신호별</h4>
      <p className="paper-caption">
        매수 사유에 적힌 신호로 나눈 성과입니다. 한 거래에 신호가 여럿이면 각 신호에 모두 들어갑니다.
      </p>
      <div className="table-scroll">
        <table className="paper-table paper-review-table">
          <thead>
            <tr>
              <th>신호</th>
              <th>표본</th>
              <th>승률</th>
              <th>평균 수익률</th>
              <th>실현 손익</th>
            </tr>
          </thead>
          <tbody>
            {(review.by_signal || []).map((row) => (
              <tr key={row.key} className={empty(row) ? "muted" : ""}>
                <td>{row.label}</td>
                <td>{row.count}건</td>
                <td>{rate(row.win_rate_pct)}</td>
                <td className={retClass(row.avg_return_pct)}>{pct(row.avg_return_pct)}</td>
                <td className={retClass(row.realized_pnl_krw)}>{won(row.realized_pnl_krw)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {(review.recent || []).length > 0 && (
        <>
          <h4 className="paper-review-title">최근 끝난 거래</h4>
          <ul className="paper-review-recent">
            {review.recent.map((row, index) => (
              <li key={`${row.ticker}-${row.sell_date}-${index}`}>
                <b>{row.ticker}</b>
                <span className="sub">{row.sell_date} · {row.sell_label}</span>
                <span className={`ret ${retClass(row.return_pct)}`}>{pct(row.return_pct)}</span>
                <span className={`ret ${retClass(row.pnl_krw)}`}>{won(row.pnl_krw)}</span>
              </li>
            ))}
          </ul>
        </>
      )}
      {(review.unmatched_sells || 0) > 0 && (
        <p className="paper-caption">
          매수 기록 없이 팔린 {review.unmatched_sells}건은 신호별 집계에서 빠졌습니다(직전 매수 사유가 없음).
        </p>
      )}
    </div>
  );
}

export default function PaperTradingView({ session, onUnauthorized }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [running, setRunning] = useState(false);
  const [saving, setSaving] = useState(false);
  const [market, setMarket] = useState("US");
  const [strategy, setStrategy] = useState("auto");
  // 🤖 AI 모드 4분할 + 매수/매도 규칙 2칸 (v2.18).
  const [autoMode, setAutoMode] = useState("both");
  const [buyPrompt, setBuyPrompt] = useState("");
  const [sellPrompt, setSellPrompt] = useState("");
  const [modeBusy, setModeBusy] = useState(false);
  // 접기/팝업 상태 — 기본은 모두 접힘.
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [tradesOpen, setTradesOpen] = useState(false);
  const [rankOpen, setRankOpen] = useState(false);
  const [chartOpen, setChartOpen] = useState(false);
  // 🧠 AI 매매 복기(v2.28) — 펼 때 한 번 불러오고, 매매·계좌가 바뀌면 다시 부른다.
  const [reviewOpen, setReviewOpen] = useState(false);
  const [review, setReview] = useState(null);
  const [reviewLoading, setReviewLoading] = useState(false);
  const [reviewError, setReviewError] = useState("");
  const [orderOpen, setOrderOpen] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  // 🏆 친구 계좌 관전 팝업 — 랭킹 행을 누르면 연다.
  const [profile, setProfile] = useState(null);
  const [profileBusy, setProfileBusy] = useState(false);
  const [profileError, setProfileError] = useState("");
  const [runResult, setRunResult] = useState(null);
  const [realOpen, setRealOpen] = useState(false);
  const [broker, setBroker] = useState(null);
  // 🛒 직접 매수·매도 — 종목 검색 결과·선택 종목·수량, 마지막 주문 결과.
  const [orderSide, setOrderSide] = useState("buy");
  const [orderTerm, setOrderTerm] = useState("");
  const [orderResults, setOrderResults] = useState([]);
  const [orderSearching, setOrderSearching] = useState(false);
  const [orderPick, setOrderPick] = useState(null);
  const [orderShares, setOrderShares] = useState("");
  // 수량/금액 입력 모드 — 금액은 계좌 통화(한국 원·미국 달러) 그대로 넣는다.
  const [orderMode, setOrderMode] = useState("shares");
  const [orderAmount, setOrderAmount] = useState("");
  // 매도 빠른 버튼(25%·50%·전량)을 누른 비율 — 직접 금액을 고치면 null로 돌아간다.
  const [orderRatio, setOrderRatio] = useState(null);
  const [orderBusy, setOrderBusy] = useState(false);
  const [orderNote, setOrderNote] = useState("");
  const [orderError, setOrderError] = useState("");
  // 📈 보유 종목 클릭 시트 — `{ row, side }`. 닫으면 null.
  const [positionSheet, setPositionSheet] = useState(null);
  const [ranking, setRanking] = useState(null);
  const [notice, setNotice] = useState("");
  // 🔔 매매 내역 팝업 — 지난번 확인 이후 새로 체결된 매수·매도만 보여 준다.
  //   `{ items, firstRun, latestId }`이고, 이번 탭 진입에서 한 번만 판단한다(`tradePopupChecked`).
  const [tradePopup, setTradePopup] = useState(null);
  const tradePopupChecked = useRef("");
  // 🧠 맞춤 AI 전략 — 이 계좌의 AI에게만 전달되는 지침(본인 설정 패널).
  const [customPrompt, setCustomPrompt] = useState("");
  // ✏️ 실제 체결가 수정 — 관리자가 연 계좌에서 매수 체결의 단가를 바로잡는다.
  const [editTrade, setEditTrade] = useState(null);
  const [editBusy, setEditBusy] = useState(false);
  const [editError, setEditError] = useState("");
  // v2.30 — 실행 모드·하루 손실 한도 설정값.
  const [execMode, setExecMode] = useState("auto");
  const [dailyLimit, setDailyLimit] = useState("0");
  // 📋 오늘 AI 추천 체크리스트 · 📝 Top 3 승인 대기.
  const [checklistOpen, setChecklistOpen] = useState(false);
  const [checklist, setChecklist] = useState(null);
  const [checklistBusy, setChecklistBusy] = useState(false);
  const [approvalsOpen, setApprovalsOpen] = useState(false);
  const [approvals, setApprovals] = useState(null);
  const [approvalBusy, setApprovalBusy] = useState(false);

  const apply = useCallback((body) => {
    setData(body);
    setStrategy(body?.account?.strategy ?? "auto");
    setAutoMode(aiModeOf(body?.account));
    setBuyPrompt(body?.account?.buy_prompt ?? "");
    setSellPrompt(body?.account?.sell_prompt ?? "");
    setCustomPrompt(body?.account?.custom_prompt ?? "");
    setExecMode(executionModeOf(body?.account));
    setDailyLimit(String(body?.account?.daily_loss_limit_pct ?? 0));
    if (body?.broker) setBroker(body.broker);
  }, []);

  const load = useCallback(
    async (silent = false, scope = market, active = session, refresh = false) => {
      if (!active?.token) return;
      if (!silent) setLoading(true);
      try {
        const res = await fetch(
          `${API_BASE}/api/paper/status?market=${scope}${refresh ? "&refresh=1" : ""}`,
          { headers: authHeaders(active) }
        );
        if (res.status === 401) {
          setData(null);
          onUnauthorized?.();
          throw new Error("로그인이 만료됐어요. 다시 로그인해 주세요.");
        }
        if (!res.ok) throw new Error(`계좌를 불러오지 못했습니다 (${res.status})`);
        apply(await res.json());
        setError("");
      } catch (err) {
        setError(err.message);
      } finally {
        setLoading(false);
      }
    },
    [apply, market, session, onUnauthorized]
  );

  // 설정 응답의 `account`(DB 값)만 지금 화면에 합친다 — status 재조회 없이 바로 반영(v2.19).
  const applyAccountPatch = useCallback((account) => {
    if (!account) return;
    setData((prev) => {
      if (!prev) return prev;
      const scope = account.market_scope || prev.account?.market_scope;
      const accounts = prev.accounts && scope
        ? { ...prev.accounts, [scope]: { ...(prev.accounts[scope] || {}), ...account } }
        : prev.accounts;
      const comparison = (prev.comparison || []).map((row) =>
        row.market === scope ? { ...row, ...account } : row
      );
      return { ...prev, account: { ...prev.account, ...account }, accounts, comparison };
    });
  }, []);

  const loadReview = useCallback(
    async (scope = market, active = session) => {
      if (!active?.token) return;
      setReviewLoading(true);
      try {
        const res = await fetch(`${API_BASE}/api/paper/review?market=${scope}`, {
          headers: authHeaders(active),
        });
        if (!res.ok) throw new Error(`복기 통계를 불러오지 못했습니다 (${res.status})`);
        const body = await res.json();
        setReview(body?.review || null);
        setReviewError("");
      } catch (err) {
        setReviewError(err.message);
      } finally {
        setReviewLoading(false);
      }
    },
    [market, session]
  );

  // 복기 아코디언을 펼 때만 부른다(계좌·시장이 바뀌면 새로).
  useEffect(() => {
    if (reviewOpen && session?.token) loadReview(market);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reviewOpen, market, session?.token]);

  const loadRanking = useCallback(async (active = session) => {
    try {
      const res = await fetch(`${API_BASE}/api/paper/leaderboard`, {
        headers: authHeaders(active),
      });
      if (!res.ok) return;
      setRanking(await res.json());
    } catch {
      // 랭킹은 부가 정보 — 실패해도 계좌 화면은 그대로 보여 준다.
    }
  }, [session]);

  // 📋 오늘 AI 추천 체크리스트 · 📝 Top 3 승인 대기 — 부가 정보라 실패해도 화면을 깨지 않는다.
  const loadChecklist = useCallback(async (scope = market, active = session) => {
    if (!active?.token) return;
    try {
      const res = await fetch(`${API_BASE}/api/paper/checklist?market=${scope}`, {
        headers: authHeaders(active),
      });
      if (res.ok) setChecklist(await res.json());
    } catch {
      /* 체크리스트는 부가 정보 */
    }
  }, [market, session]);

  const loadApprovals = useCallback(async (scope = market, active = session) => {
    if (!active?.token) return;
    try {
      const res = await fetch(`${API_BASE}/api/paper/approvals?market=${scope}`, {
        headers: authHeaders(active),
      });
      if (res.ok) setApprovals(await res.json());
    } catch {
      /* 승인 대기도 부가 정보 */
    }
  }, [market, session]);

  // 체크박스 — 가격 없이 체크/해제만 한다.
  const toggleChecklist = async (item, checked) => {
    setChecklistBusy(true);
    setError("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/checklist`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders(session) },
        body: JSON.stringify({ market, ticker: item.ticker, side: item.side, checked }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "체크를 저장하지 못했어요"));
      setChecklist(body.checklist);
      setNotice(body.message || "");
    } catch (err) {
      setError(err.message);
    } finally {
      setChecklistBusy(false);
    }
  };

  // 실제 체결가 저장 — 입력한 가격으로 기존 체결가를 고치거나 직접 체결한다.
  const saveChecklistPrice = async (item, price) => {
    setChecklistBusy(true);
    setError("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/checklist`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders(session) },
        body: JSON.stringify({ market, ticker: item.ticker, side: item.side, checked: true, price }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "체결가를 저장하지 못했어요"));
      setChecklist(body.checklist);
      setNotice(body.message || "저장했어요.");
      if (body.trade) {
        load(false, market, session, false);
        loadRanking();
        if (reviewOpen) loadReview(market);
      }
    } catch (err) {
      setError(err.message);
    } finally {
      setChecklistBusy(false);
    }
  };

  const approveItem = async (item) => {
    setApprovalBusy(true);
    setError("");
    try {
      const res = await fetch(
        `${API_BASE}/api/paper/approvals/${item.id}/approve?market=${market}`,
        { method: "POST", headers: authHeaders(session) }
      );
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "승인 체결에 실패했어요"));
      setApprovals(body.approvals);
      setChecklist(body.checklist);
      setNotice(body.message || "");
      if (body.status) apply(body.status);
      loadRanking();
      if (reviewOpen) loadReview(market);
    } catch (err) {
      setError(err.message);
      loadApprovals();
    } finally {
      setApprovalBusy(false);
    }
  };

  const skipItem = async (item) => {
    setApprovalBusy(true);
    setError("");
    try {
      const res = await fetch(
        `${API_BASE}/api/paper/approvals/${item.id}/skip?market=${market}`,
        { method: "POST", headers: authHeaders(session) }
      );
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "건너뛰기를 저장하지 못했어요"));
      setApprovals(body.approvals);
      setNotice(body.message || "");
      loadChecklist();
    } catch (err) {
      setError(err.message);
    } finally {
      setApprovalBusy(false);
    }
  };

  useEffect(() => {
    if (session?.token) {
      load(false, market);
      loadRanking();
      loadChecklist(market, session);
      loadApprovals(market, session);
    } else {
      setLoading(false);
    }
    setRunResult(null);
    setReview(null);
    setReviewError("");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [market, session]);

  // 🔔 모의투자 탭에 들어왔을 때 — 지난번 확인(localStorage) 이후 새 체결이 있으면 매매 내역 팝업을 띄운다.
  //   · 저장된 기준이 없으면(처음) 최근 내역을 보여 주고, 닫을 때 그 시점을 저장해 다음부터는 변경점만.
  //   · "오늘 하루 그만보기"를 누른 날에는 새 거래가 있어도 띄우지 않는다.
  //   · 이번 진입에서는 한 번만 판단한다(`tradePopupChecked`) — 화면이 갱신돼도 다시 뜨지 않는다.
  useEffect(() => {
    if (!session?.token || !data?.trades) return;
    if (data.market !== market) return;                   // 다른 시장의 옛 응답으로 판단하지 않는다
    const key = `${session.userId ?? "me"}:${market}`;
    if (tradePopupChecked.current === key) return;
    tradePopupChecked.current = key;
    if (storageGet(TRADE_HIDE_KEY(session.userId, market)) === kstToday()) return;
    const trades = (data.trades || []).filter((trade) => Number.isFinite(Number(trade.id)));
    if (trades.length === 0) return;                     // 체결이 없으면 팝업도 없다
    const lastSeen = Number(storageGet(TRADE_SEEN_KEY(session.userId, market)));
    const hasSeen = Number.isFinite(lastSeen) && lastSeen > 0;
    const items = hasSeen
      ? trades.filter((trade) => Number(trade.id) > lastSeen)
      : trades.slice(0, 12);
    if (items.length === 0) return;                      // 새 거래 0건 → 팝업 생략
    setTradePopup({
      items,
      firstRun: !hasSeen,
      latestId: Math.max(...trades.map((trade) => Number(trade.id))),
    });
  }, [data, market, session]);

  // 팝업을 닫으면 "여기까지 봤다"를 저장한다(오늘 하루 그만보기는 날짜도 함께).
  const closeTradePopup = useCallback(
    (hideToday = false) => {
      if (tradePopup) {
        storageSet(TRADE_SEEN_KEY(session?.userId, market), String(tradePopup.latestId));
        if (hideToday) storageSet(TRADE_HIDE_KEY(session?.userId, market), kstToday());
      }
      setTradePopup(null);
    },
    [tradePopup, session, market]
  );

  // 랭킹을 펼쳐 둔 동안에는 60초마다 다시 받아 접속 중 표시를 새로 칠한다.
  useEffect(() => {
    if (!rankOpen || !session?.token) return undefined;
    const timer = setInterval(() => loadRanking(), 60_000);
    return () => clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rankOpen, session?.token]);

  const saveSettings = async (reset = false) => {
    if (reset && !window.confirm(`${market === "KR" ? "한국" : "미국"} 계좌를 초기화할까요? 보유 종목·체결 내역이 모두 지워지고 같은 시드로 다시 시작합니다.`)) {
      return;
    }
    setSaving(true);
    setError("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/configure`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders(session) },
        body: JSON.stringify({
          market,
          strategy,
          auto_enabled: autoMode !== "off",
          auto_mode: autoMode,
          buy_prompt: buyPrompt.slice(0, 1000),
          sell_prompt: sellPrompt.slice(0, 1000),
          custom_prompt: customPrompt.slice(0, 1500),
          execution_mode: execMode,
          daily_loss_limit_pct: Number(dailyLimit) || 0,
          reset,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(apiError(body, res.status, `설정 저장 실패 (${res.status})`));
      }
      if (body.status) apply(body.status);
      else applyAccountPatch(body.account);
      setRunResult(null);
      setNotice(reset ? "계좌를 초기화했어요." : "설정을 저장했어요.");
      loadRanking();
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  };

  // 🔄 현재가 새로고침 — 실시간 시세 캐시까지 비우고 다시 평가한다.
  const refreshQuotes = async () => {
    if (refreshing) return;
    setRefreshing(true);
    setError("");
    try {
      await load(true, market, session, true);
      loadRanking();
      setNotice("현재가·평가손익을 새로 받았어요");
    } finally {
      setRefreshing(false);
    }
  };

  // 🤖 AI 모드 4분할 전환 — **누르는 순간** 화면부터 바꾸고(낙관적) 서버엔 조용히 저장한다.
  //   실패하면 이전 모드로 되돌리고 이유를 알린다. 저장 중 전체 로딩 스피너는 없다.
  const changeAiMode = async (next) => {
    if (modeBusy || next === autoMode) return;
    const previous = autoMode;
    const patch = (code) => ({
      auto_mode: code,
      auto_mode_label: AI_MODE_LABEL[code] || code,
      auto_enabled: code !== "off",
    });
    // 0ms — 칩·배지·계좌 요약이 한 번에 바뀐다.
    setAutoMode(next);
    setData((prev) =>
      prev
        ? {
            ...prev,
            account: { ...prev.account, ...patch(next) },
            accounts: prev.accounts
              ? {
                  ...prev.accounts,
                  [market]: { ...(prev.accounts[market] || {}), ...patch(next) },
                }
              : prev.accounts,
            comparison: (prev.comparison || []).map((row) =>
              row.market === market ? { ...row, ...patch(next) } : row
            ),
          }
        : prev
    );
    setModeBusy(true);
    setError("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/configure`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders(session) },
        body: JSON.stringify({ market, auto_mode: next }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "AI 모드를 바꾸지 못했습니다"));
      if (body.status) apply(body.status);
      else if (body.account) applyAccountPatch(body.account);
      setNotice(
        next === "buy_only"
          ? "AI 모드를 매수만으로 바꿨어요 — 보유 종목은 규칙·AI 매도로 팔지 않습니다."
          : next === "sell_only"
            ? "AI 모드를 매도만으로 바꿨어요 — 새로 사지 않고 파는 것만 합니다."
            : next === "off"
              ? "AI 매매를 껐어요. 직접 주문만 반영됩니다."
              : "AI 모드를 매수·매도 둘 다로 바꿨어요."
      );
    } catch (err) {
      // 서버가 거절했으면 화면을 되돌린다.
      setAutoMode(previous);
      setData((prev) =>
        prev
          ? {
              ...prev,
              account: { ...prev.account, ...patch(previous) },
              accounts: prev.accounts
                ? {
                    ...prev.accounts,
                    [market]: { ...(prev.accounts[market] || {}), ...patch(previous) },
                  }
                : prev.accounts,
              comparison: (prev.comparison || []).map((row) =>
                row.market === market ? { ...row, ...patch(previous) } : row
              ),
            }
          : prev
      );
      setError(err.message);
    } finally {
      setModeBusy(false);
    }
  };

  // 🏆 랭킹 행 클릭 — 친구 계좌의 공개 프로필(요약 + 보유 종목)을 연다.
  const openFriendProfile = async (row) => {
    if (!row?.user_id) return;
    setProfile({ user_id: row.user_id, nickname: row.nickname });
    setProfileError("");
    setProfileBusy(true);
    try {
      const res = await fetch(`${API_BASE}/api/paper/leaderboard/${row.user_id}/profile`, {
        headers: authHeaders(session),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "프로필을 불러오지 못했습니다"));
      setProfile(body);
    } catch (err) {
      setProfileError(err.message);
    } finally {
      setProfileBusy(false);
    }
  };

  const runNow = async () => {
    setRunning(true);
    setError("");
    setRunResult(null);
    try {
      const res = await fetch(`${API_BASE}/api/paper/run`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders(session) },
        body: JSON.stringify({ market, force: true }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(`AI 매매 실행 실패 (${res.status})`);
      setRunResult(body.result);
      apply(body.status);
      loadRanking();
      loadChecklist(market, session);
      loadApprovals(market, session);
      if (reviewOpen) loadReview(market);
    } catch (err) {
      setError(err.message);
    } finally {
      setRunning(false);
    }
  };

  // 🛒 직접 매수·매도 — 종목 검색(디바운스) → 후보 목록에서 고르기 → 수량·금액 입력 → 주문.
  useEffect(() => {
    const term = orderTerm.trim();
    if (!term) {
      setOrderResults([]);
      setOrderSearching(false);
      return;
    }
    let alive = true;
    setOrderSearching(true);
    const timer = setTimeout(async () => {
      try {
        const res = await fetch(
          `${API_BASE}/api/search?q=${encodeURIComponent(term)}&market=${market}`,
          { headers: authHeaders(session) }
        );
        if (res.status === 401) {
          onUnauthorized?.();
          return;
        }
        const body = await res.json().catch(() => ({}));
        if (alive) setOrderResults(Array.isArray(body.results) ? body.results : []);
      } catch {
        if (alive) setOrderResults([]);
      } finally {
        if (alive) setOrderSearching(false);
      }
    }, 300);
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [orderTerm, market, session, onUnauthorized]);

  // 계좌(시장)를 바꾸면 다른 시장 종목이 남지 않게 검색·선택을 비운다.
  useEffect(() => {
    setOrderResults([]);
    setOrderPick(null);
    setOrderError("");
    setOrderNote("");
    setOrderAmount("");
    setOrderRatio(null);
  }, [market]);

  const pickOrderStock = (row) => {
    setOrderPick(row);
    setOrderTerm("");
    setOrderResults([]);
    setOrderError("");
    setOrderNote("");
  };

  // 📈 보유 종목 행을 누르면 그 종목의 주가 그래프 + 추가 매수·매도 시트를 연다.
  const openPositionSheet = (row, side = "buy") => {
    setPositionSheet({ row, side });
  };

  const submitOrder = async () => {
    if (orderBusy) return;
    if (!orderPick?.ticker) {
      setOrderError("종목을 먼저 검색해서 골라 주세요.");
      return;
    }
    const body = { market, side: orderSide, ticker: orderPick.ticker };
    if (orderMode === "amount") {
      const amountValue = parseOrderNumber(orderAmount);
      if (orderSide === "sell" && orderRatio !== null) {
        body.ratio = orderRatio;                   // 빠른 버튼은 보유 비율로 정확히 판다(전량 포함)
      } else if (amountValue > 0) {
        body.amount = amountValue;                 // 계좌 통화 그대로(한국 원·미국 달러)
      } else {
        setOrderError("금액을 입력해 주세요.");
        return;
      }
    } else {
      const sharesValue = parseOrderNumber(orderShares);
      if (!(sharesValue > 0)) {
        setOrderError("수량을 입력해 주세요.");
        return;
      }
      body.shares = sharesValue;
    }
    setOrderBusy(true);
    setOrderError("");
    setOrderNote("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/order`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders(session) },
        body: JSON.stringify(body),
      });
      const payload = await res.json().catch(() => ({}));
      if (res.status === 401) {
        onUnauthorized?.();
        throw new Error("로그인이 만료됐어요. 다시 로그인해 주세요.");
      }
      if (!res.ok) throw new Error(apiError(payload, res.status, "주문을 넣지 못했습니다"));
      setOrderNote(payload.order?.message || "주문이 체결됐어요.");
      if (payload.status) apply(payload.status);
      setOrderShares("");
      setOrderAmount("");
      setOrderRatio(null);
      loadRanking();
    } catch (err) {
      setOrderError(err.message);
    } finally {
      setOrderBusy(false);
    }
  };

  // ✏️ 실제 체결가 수정 — 서버가 수수료·지출·현금·평단을 다시 계산하고 새 계좌를 돌려준다.
  const submitTradePrice = async (newPrice) => {
    if (!editTrade || editBusy) return;
    setEditBusy(true);
    setEditError("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/trade/edit-price`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders(session) },
        body: JSON.stringify({ market, trade_id: editTrade.id, new_price: newPrice }),
      });
      const payload = await res.json().catch(() => ({}));
      if (res.status === 401) {
        onUnauthorized?.();
        throw new Error("로그인이 만료됐어요. 다시 로그인해 주세요.");
      }
      if (!res.ok) throw new Error(apiError(payload, res.status, "체결가를 고치지 못했습니다"));
      if (payload.status) apply(payload.status);
      setNotice(
        `${nativePrice(editTrade.price, editTrade.currency)} → ${nativePrice(
          newPrice,
          editTrade.currency
        )}로 체결가를 고쳤어요. 현금·평단도 함께 맞췄습니다.`
      );
      setEditTrade(null);
      loadRanking();
    } catch (err) {
      setEditError(err.message);
    } finally {
      setEditBusy(false);
    }
  };

  const account = data?.account;
  const positions = data?.positions || [];
  const trades = data?.trades || [];
  const schedule = data?.auto_schedule || [];
  const feePolicy = data?.fee_policy || null;
  const comparison = data?.comparison || [];

  // 🛒 주문 예상 금액 — 지금 고른 종목의 현재가 × 수량 (+예상 비용). 미국 종목은 환율로 원화 환산.
  const orderPrice = Number(orderPick?.price) || null;
  const orderCurrency = orderPick?.currency || (market === "KR" ? "KRW" : "USD");
  const orderFx = orderCurrency === "KRW" ? 1 : Number(account?.fx_rate) || 1;
  const orderFeePct = Number(feePolicy?.[market]?.[orderSide]?.total_pct ?? 0);
  const orderAmountValue = parseOrderNumber(orderAmount);
  const orderHeld = Number((positions.find((row) => row.ticker === orderPick?.ticker) || {}).shares) || 0;
  const orderCashNative = Number(account?.cash_krw || 0) / orderFx;
  const orderHoldValueNative = orderHeld * (orderPrice || 0);
  // 금액·비율 모드에서 지금 입력으로 체결될 수량 미리보기(서버와 같은 내림 규칙).
  const previewShares = (() => {
    if (orderMode !== "amount") return null;
    if (orderSide === "sell" && orderRatio !== null) {
      return orderRatio >= 1 ? orderHeld : floorShares(orderHeld * orderRatio, orderCurrency);
    }
    if (!(orderAmountValue > 0) || !orderPrice) return null;
    const raw = orderSide === "buy"
      ? orderAmountValue / (orderPrice * (1 + orderFeePct / 100))
      : orderAmountValue / orderPrice;
    return floorShares(raw, orderCurrency);
  })();
  const orderNativeValue = previewShares && orderPrice ? previewShares * orderPrice : null;
  const orderKrw = orderNativeValue === null ? null : orderNativeValue * orderFx;
  const orderEstimate = orderKrw === null
    ? null
    : orderSide === "buy"
      ? orderKrw * (1 + orderFeePct / 100)
      : orderKrw * (1 - orderFeePct / 100);
  const previewSharesText = previewShares === null || previewShares <= 0
    ? null
    : orderCurrency === "KRW"
      ? `${Math.round(previewShares).toLocaleString("ko-KR")}주`
      : `${previewShares.toLocaleString(undefined, { maximumFractionDigits: 4 })}주`;

  // 25%·50%·최대 버튼 — 매수는 보유 현금 기준, 매도는 보유 평가액 기준(전량은 비율로 정확히).
  const applyOrderQuick = (fraction) => {
    setOrderError("");
    if (orderSide === "buy") {
      const base = orderCashNative * fraction;
      const value = orderCurrency === "KRW" ? Math.floor(base) : Math.floor(base * 100) / 100;
      setOrderRatio(null);
      setOrderAmount(value > 0 ? String(value) : "");
      return;
    }
    const base = orderHoldValueNative * fraction;
    const value = orderCurrency === "KRW" ? Math.floor(base) : Math.floor(base * 100) / 100;
    setOrderRatio(fraction);
    setOrderAmount(value > 0 ? String(value) : "");
  };

  const chart = useMemo(
    () =>
      (data?.equity_history || []).map((row) => ({
        date: String(row.date || "").slice(5),
        total: Math.round(row.total_value_krw || 0),
        ret: row.return_pct,
      })),
    [data]
  );

  if (loading && !data) {
    return <div className="list-empty">🤖 AI 모의투자 계좌 불러오는 중...</div>;
  }

  return (
    <div className="paper">
      {notice && (
        <p className="paper-note">
          {notice}{" "}
          <button type="button" className="ghost" onClick={() => setNotice("")}>
            닫기
          </button>
        </p>
      )}

      <section className={`paper-compare ${session.isAdmin ? "paper-compare-three" : ""}`}>
        {comparison.map((row) => (
            <button
              key={row.market}
              type="button"
              className={`paper-compare-card ${row.market === market ? "active" : ""}`}
              onClick={() => setMarket(row.market)}
            >
              <span className="paper-compare-label">
                {String(row.label || row.market).toUpperCase()} 계좌
                {row.auto_enabled === false && <em className="sub">자동 꺼짐</em>}
              </span>
              <strong>{won(row.total_value_krw)}</strong>
              <span className={`ret ${retClass(row.total_return_pct)}`}>
                {pct(row.total_return_pct)}
              </span>
              <em className={`sub ${retClass(row.total_pnl_krw)}`}>
                손익 {won(row.total_pnl_krw)}
              </em>
              <em className="sub">
                현금 {won(row.cash_krw)} · 보유 {row.positions_count ?? 0}종목
              </em>
            </button>
          ))}
        {session.isAdmin && (
          <RealAccountCard broker={broker} onOpen={() => setRealOpen(true)} />
        )}
      </section>



      <section className="panel paper-hero">
        <div className="score-head paper-hero-head">
          <div>
            <h2 className="score-title">🤖 AI 모의투자 · {market === "KR" ? "🇰🇷 한국" : "🇺🇸 미국"} 계좌</h2>
            <p className="score-sub">
              시드 {won(account?.initial_cash_krw)} · {account?.strategy_label || "-"} · 1 USD = {won(account?.fx_rate)}{" "}
              <span className="mini-tag">{account?.fx_source || "-"}</span>
            </p>
          </div>
          <div className="paper-hero-badge">
            <AiBadge mode={autoMode} />
            <span className="sub">
              {autoMode === "off" ? "직접 주문만" : "매일 장 마감 뒤 1회"}
            </span>
          </div>
        </div>

        <div className="score-metrics paper-metrics">
          <div className="metric">
            <span>총 자산</span>
            <strong>{won(account?.total_value_krw)}</strong>
            <em>현금 {won(account?.cash_krw)} + 주식 {won(account?.stock_value_krw)}</em>
          </div>
          <div className="metric">
            <span>총 수익률</span>
            <strong className={retClass(account?.total_return_pct)}>
              {pct(account?.total_return_pct)}
            </strong>
            <em className={retClass(account?.total_pnl_krw)}>
              평가손익 {won(account?.total_pnl_krw)}
            </em>
            {(account?.dividend_krw || 0) > 0 && (
              <em className="sub">💰 세후 배당금 {won(account.dividend_krw)}</em>
            )}
          </div>
          <div className="metric">
            <span>시드머니(투자 원금)</span>
            <strong>{won(account?.initial_cash_krw)}</strong>
            <em>실현 손익 {won(account?.realized_pnl_krw)}</em>
          </div>
        </div>

        <RegimeBanner regime={data?.market_regime} market={market} />
        {account?.strategy === "auto" && account?.auto_strategy_mode_label && (
          <p className="paper-caption">
            🤖 자동(장세 맞춤) — 오늘은 {account.auto_strategy_mode_label}
          </p>
        )}

        {data?.safety?.blocked && (
          <div className="paper-safety-banner danger">
            🛡️ 하루 최대 손실 한도(-{Number(data.safety.daily_loss?.limit_pct || 0).toFixed(1)}%) 발동 — 오늘 신규 매수를 멈췄습니다.
            <em>
              오늘 시작 {won(data.safety.daily_loss?.start_value_krw)} → 지금 {won(data.safety.daily_loss?.current_value_krw)}{" "}
              ({pct(data.safety.daily_loss?.change_pct)}) · 매도·손절은 그대로 가능
            </em>
          </div>
        )}
        {(data?.safety?.pending_approvals || 0) > 0 && (
          <button
            type="button"
            className="paper-safety-banner approval"
            onClick={() => {
              setApprovalsOpen(true);
              document.getElementById("paper-approvals")?.scrollIntoView({ behavior: "smooth", block: "center" });
            }}
          >
            📝 Top 3 승인 대기 {data.safety.pending_approvals}건 — 눌러서 승인·건너뛰기
          </button>
        )}

        <div className="paper-ai-mode">
          <div className="paper-ai-mode-head">
            <span>AI 모드</span>
            <em>
              {autoMode === "buy_only"
                ? "매수만 — 보유 종목은 규칙·AI 매도로 팔지 않습니다"
                : autoMode === "sell_only"
                  ? "매도만 — 후보 스크리닝·신규 매수를 하지 않습니다"
                  : autoMode === "off"
                    ? "끄기 — 직접 주문만 반영됩니다"
                    : "매도(손절·분할 익절·트레일링 스탑·AI) 후 남은 현금 안에서 매수"}
            </em>
          </div>
          <div className="paper-ai-chips" role="group" aria-label="AI 매매 모드">
            {AI_MODES.map((item) => (
              <button
                key={item.value}
                type="button"
                className={`ai-chip ${autoMode === item.value ? "active" : ""} ${item.value}`}
                onClick={() => changeAiMode(item.value)}
                disabled={modeBusy}
                aria-pressed={autoMode === item.value}
                title={item.hint}
              >
                <b>{item.label}</b>
                <small>{item.hint}</small>
              </button>
            ))}
          </div>
        </div>

        <div className="paper-hero-actions">
          <button
            type="button"
            className="refresh-btn"
            onClick={refreshQuotes}
            disabled={refreshing}
            title="실시간 시세를 새로 받아 평가손익을 다시 계산합니다"
          >
            {refreshing ? "새로 받는 중..." : "🔄 현재가 새로고침"}
          </button>
          <button type="button" className="run-btn order-cta" onClick={() => setOrderOpen(true)}>
            🛒 매수·매도
          </button>
          <button type="button" className="run-btn run-ai" onClick={runNow} disabled={running}>
            {running ? "AI 판단 중... (최대 1분)" : "▶ AI 매매 1회"}
          </button>
        </div>

        <div className="paper-schedule">
          {schedule.map((item) => (
            <span key={item.market} className={`sched ${item.enabled ? "" : "off"}`}>
              {item.market === "KR" ? "🇰🇷 한국" : "🇺🇸 미국"} {item.at} 이후 1회 ·{" "}
              {item.done_today ? "오늘 완료 ✅" : "오늘 대기"}
            </span>
          ))}
          <span className={`sched ${account?.auto_enabled ? "on" : "off"}`}>
            자동 실행 {account?.auto_enabled ? "켜짐" : "꺼짐"}
          </span>
          {data?.next_auto?.label && <span className="sched">다음: {data.next_auto.label}</span>}
        </div>

        <FeePolicyNote policy={feePolicy} />
      </section>

      {orderOpen && (
        <div className="paper-modal-backdrop" role="presentation" onClick={() => setOrderOpen(false)}>
          <div
            className="paper-modal paper-order-modal"
            role="dialog"
            aria-modal="true"
            aria-label="직접 매수·매도"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="paper-modal-head">
              <div>
                <h3>🛒 매수·매도 · {market === "KR" ? "🇰🇷 한국" : "🇺🇸 미국"} 계좌</h3>
                <p>검색으로 종목을 고르면 지금 현재가로 바로 체결합니다.</p>
              </div>
              <button type="button" className="ghost" onClick={() => setOrderOpen(false)}>닫기</button>
            </div>
      <section className="panel paper-order" id="paper-order-panel">
        <div className="score-head">
          <div>
            <h3 className="score-title">
              🛒 직접 매수·매도 · {market === "KR" ? "🇰🇷 한국" : "🇺🇸 미국"} 계좌
            </h3>
            <p className="score-sub">
              검색으로 종목을 고르면 지금 조회한 현재가로 바로 체결합니다(
              {market === "KR" ? "한국 주식 1주 단위" : "미국 주식 0.0001주 단위"}). 수량으로도, 금액(
              {market === "KR" ? "원" : "$"})으로도 주문할 수 있고 25%·50%·최대 버튼은 보유 현금·보유 수량 기준입니다.
              수수료·증권거래세·환차는 AI 매매와 같은 기준으로 붙고, 체결 사유는 [수동 매수]/[수동 매도]로 남습니다.
            </p>
          </div>
          <div className="seg paper-order-side">
            <button
              type="button"
              className={orderSide === "buy" ? "active" : ""}
              onClick={() => { setOrderSide("buy"); setOrderError(""); setOrderNote(""); }}
            >
              매수
            </button>
            <button
              type="button"
              className={orderSide === "sell" ? "active" : ""}
              onClick={() => { setOrderSide("sell"); setOrderError(""); setOrderNote(""); }}
            >
              매도
            </button>
          </div>
        </div>

        <div className="paper-form paper-order-form">
          <label className="paper-order-search">
            종목 검색 (이름 · 코드 · 티커)
            <input
              value={orderTerm}
              onChange={(event) => { setOrderTerm(event.target.value.slice(0, 40)); setOrderPick(null); setOrderNote(""); }}
              placeholder={market === "KR" ? "삼성전자 · 에코프로 · 005930" : "NVDA · 팔란티어 · PLTR"}
            />
            <em>
              {orderSearching
                ? "찾는 중..."
                : market === "KR"
                  ? "한국 종목(코스피·코스닥)만 나옵니다"
                  : "미국 종목(S&P 500 밖 중소형주·ETF 포함)만 나옵니다"}
            </em>
          </label>
          <div className="paper-order-qty">
            <div className="seg paper-order-mode">
              <button
                type="button"
                className={orderMode === "shares" ? "active" : ""}
                onClick={() => { setOrderMode("shares"); setOrderError(""); }}
              >
                수량
              </button>
              <button
                type="button"
                className={orderMode === "amount" ? "active" : ""}
                onClick={() => { setOrderMode("amount"); setOrderError(""); }}
              >
                금액
              </button>
            </div>

            {orderMode === "shares" ? (
              <label>
                수량 ({market === "KR" ? "1주 단위" : "0.0001주 단위"})
                <input
                  inputMode="decimal"
                  value={orderShares}
                  onChange={(event) => setOrderShares(event.target.value.replace(/[^0-9.]/g, "").slice(0, 12))}
                  placeholder={market === "KR" ? "3" : "1.5"}
                />
                <em>{orderSide === "sell" ? "비우면 전량 매도" : `최소 주문 ${won(10000)}`}</em>
              </label>
            ) : (
              <label>
                금액 ({orderCurrency === "KRW" ? "원" : "달러"} · 수수료 포함)
                <input
                  inputMode="decimal"
                  value={orderAmount}
                  onChange={(event) => {
                    setOrderAmount(event.target.value.replace(/[^0-9.,]/g, "").slice(0, 15));
                    setOrderRatio(null);
                  }}
                  placeholder={orderCurrency === "KRW" ? "100000" : "100"}
                />
                <em>
                  {orderSide === "buy"
                    ? `쓸 수 있는 현금 ${nativePrice(orderCashNative, orderCurrency)}`
                    : orderHeld > 0
                      ? `보유 ${sharesLabel({ shares: orderHeld, currency: orderCurrency })} · 평가 ${nativePrice(orderHoldValueNative, orderCurrency)}`
                      : "이 종목은 보유하고 있지 않아요"}
                </em>
              </label>
            )}

            {orderMode === "amount" && (
              <div className="paper-order-quick">
                <button type="button" className="ghost" onClick={() => applyOrderQuick(0.25)}>25%</button>
                <button type="button" className="ghost" onClick={() => applyOrderQuick(0.5)}>50%</button>
                <button type="button" className="ghost" onClick={() => applyOrderQuick(1)}>
                  {orderSide === "buy" ? "최대" : "전량"}
                </button>
                {orderSide === "sell" && orderRatio !== null && (
                  <em className="sub">{orderRatio >= 1 ? "보유 전량" : `보유의 ${Math.round(orderRatio * 100)}%`}</em>
                )}
              </div>
            )}
          </div>
        </div>

        {orderResults.length > 0 && (
          <div className="order-results">
            {orderResults.map((row) => (
              <button
                key={row.ticker}
                type="button"
                className="order-result"
                onClick={() => pickOrderStock(row)}
              >
                <b>{row.name || row.ticker}</b>
                <span className={`mini-tag ${row.market === "KR" ? "kr" : ""}`}>{row.ticker}</span>
                {row.exchange && <span className="sub">{row.exchange}</span>}
                <em className="sub">
                  {row.price ? nativePrice(row.price, row.currency) : "현재가 조회 안 됨"}
                </em>
              </button>
            ))}
          </div>
        )}

        {orderPick && (
          <div className="order-picked">
            <span className="mini-tag">선택</span>
            <b>{orderPick.name || orderPick.ticker}</b>
            <span className={`mini-tag ${orderPick.market === "KR" ? "kr" : ""}`}>{orderPick.ticker}</span>
            {orderPrice ? <em>{nativePrice(orderPrice, orderCurrency)}</em> : null}
            <button type="button" className="ghost" onClick={() => setOrderPick(null)}>
              다시 고르기
            </button>
          </div>
        )}

        {orderEstimate !== null && (
          <p className="paper-note">
            예상 {orderSide === "buy" ? "지출" : "입금"} {won(orderEstimate)}
            {previewSharesText ? ` · 약 ${previewSharesText}` : ""}
            {orderCurrency === "KRW" ? "" : ` (${nativePrice(orderNativeValue, orderCurrency)} 기준 · 환율 ${Math.round(orderFx).toLocaleString("ko-KR")}원)`}
            {" "}· 비용 {orderFeePct}% 반영
          </p>
        )}

        <div className="paper-form-actions">
          <button
            type="button"
            className={`run-btn ${orderSide === "sell" ? "sell" : ""}`}
            onClick={submitOrder}
            disabled={orderBusy || !orderPick}
          >
            {orderBusy
              ? "주문 중..."
              : `${orderSide === "buy" ? "🛒 매수" : "💸 매도"} 주문 실행`}
          </button>
        </div>

        {orderNote && <p className="paper-note">✅ {orderNote}</p>}
        {orderError && <div className="error">⚠️ {orderError}</div>}
      </section>
          </div>
        </div>
      )}

      {error && <div className="error">⚠️ {error}</div>}

      {runResult && (
        <section className="panel paper-run-result">
          <div className="score-head">
            <div>
              <h3 className="score-title">
                {runResult.skipped === "already_ran_today"
                  ? "이미 오늘 실행됨"
                  : runResult.skipped === "ai_off"
                    ? "AI 매매 꺼짐"
                    : runResult.hold
                      ? "관망 — 사고팔지 않았어요"
                      : "매매 실행 결과"}
              </h3>
              <p className="score-sub">
                {runResult.ai_source === "gemini" ? "Gemini AI 판단" : "정량 점수 폴백(AI 미응답)"} ·{" "}
                {(runResult.markets || []).join("+")} · {kstDateTime(runResult.ran_at)}
              </p>
            </div>
            <button type="button" className="ghost" onClick={() => setRunResult(null)}>
              닫기
            </button>
          </div>
          {runResult.message && <p className="score-sub">{runResult.message}</p>}
          {runResult.hold && (
            <p className="paper-note hold">
              🤖 {runResult.hold_reason || runResult.ai_note || "매수·매도 조건 미충족으로 현금 보유"}
            </p>
          )}
          {(runResult.notes || []).filter(Boolean).map((note, index) => (
            <p className="paper-note" key={index}>
              💬 {note}
            </p>
          ))}
          <div className="paper-run-grid">
            <div>
              <strong>매수 {runResult.buys?.length || 0}건</strong>
              {(runResult.buys || []).map((trade) => (
                <div className="paper-run-row" key={`b-${trade.id}-${trade.ticker}`}>
                  <span className="side buy">BUY</span>
                  <b>{trade.ticker}</b>
                  <span>{sharesLabel(trade)}</span>
                  <span>{nativePrice(trade.price, trade.currency)}</span>
                  <span>{won(trade.amount_krw)}</span>
                  <em className="sub">수수료 {won(trade.fee_krw)}</em>
                </div>
              ))}
            </div>
            <div>
              <strong>매도 {runResult.sells?.length || 0}건</strong>
              {(runResult.sells || []).map((trade) => (
                <div className="paper-run-row" key={`s-${trade.id}-${trade.ticker}`}>
                  <span className="side sell">SELL</span>
                  <b>{trade.ticker}</b>
                  <span>{sharesLabel(trade)}</span>
                  <span>{nativePrice(trade.price, trade.currency)}</span>
                  <span className={retClass(trade.realized_pnl_krw)}>
                    {won(trade.realized_pnl_krw)}
                  </span>
                  <em className="sub">수수료 {won(trade.fee_krw)}</em>
                </div>
              ))}
            </div>
          </div>
          {(runResult.skipped || []).length > 0 && (
            <details className="paper-skipped">
              <summary>건너뛴 요청 {runResult.skipped.length}건</summary>
              <ul>
                {runResult.skipped.map((item, index) => (
                  <li key={index}>
                    {item.ticker || "-"} · {item.reason}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </section>
      )}

      <section className="panel scoreboard">
        <div className="score-head">
          <div>
            <h3 className="score-title">📦 보유 종목 ({positions.length})</h3>
            <p className="score-sub">
              평가액·손익은 현재 환율로 원화 환산한 값입니다(환차 포함). ‘매도 시 순손익’은 지금 전량 매도할 때
              수수료·세금을 뺀 실제 손익입니다. 종목을 누르면 주가 그래프와 추가 매수·매도 창이 열립니다.
            </p>
          </div>
        </div>
        {positions.length === 0 ? (
          <div className="list-empty">보유 종목이 없습니다. 위의 ‘🛒 매수·매도’ 또는 ‘▶ AI 매매 1회’를 눌러 보세요.</div>
        ) : (
          <div className="table-scroll">
            <table className="paper-table">
              <thead>
                <tr>
                  <th>종목</th>
                  <th>수량</th>
                  <th>평단가</th>
                  <th>현재가</th>
                  <th>평가액</th>
                  <th>평가손익</th>
                  <th>매도 시 순손익</th>
                  <th>AI 매수 사유</th>
                </tr>
              </thead>
              <tbody>
                {positions.map((row) => (
                  <tr
                    key={row.ticker}
                    className="paper-row"
                    onClick={() => openPositionSheet(row, "buy")}
                    title={`${row.name || row.ticker} 그래프·주문`}
                  >
                    <td>
                      <b>{row.ticker}</b>
                      {row.name && row.name !== row.ticker && (
                        <span className={`mini-tag ${row.market === "KR" ? "kr" : ""}`}>{row.name}</span>
                      )}
                      <button
                        type="button"
                        className="ghost order-quick"
                        onClick={(event) => { event.stopPropagation(); openPositionSheet(row, "sell"); }}
                      >
                        매도
                      </button>
                    </td>
                    <td>{sharesLabel(row)}</td>
                    <td>
                      {nativePrice(row.avg_price, row.currency)}
                      {row.currency === "USD" && (
                        <em className="sub"> ({won(row.avg_price_krw)})</em>
                      )}
                    </td>
                    <td>
                      {nativePrice(row.current_price, row.currency)}
                      <em className="sub"> {row.price_source}</em>
                    </td>
                    <td>{won(row.market_value_krw)}</td>
                    <td>
                      <span className={`ret ${retClass(row.pnl_pct)}`}>{pct(row.pnl_pct)}</span>
                      <em className={`sub ${retClass(row.pnl_krw)}`}>{won(row.pnl_krw)}</em>
                      {row.currency === "USD" && row.fx_change_pct !== null && row.fx_change_pct !== undefined && (
                        <em className={`sub ${retClass(row.fx_change_pct)}`}>
                          환율 {pct(row.fx_change_pct)}
                        </em>
                      )}
                    </td>
                    <td>
                      <span className={`ret ${retClass(row.net_pnl_pct)}`}>{pct(row.net_pnl_pct)}</span>
                      <em className={`sub ${retClass(row.net_pnl_krw)}`}>{won(row.net_pnl_krw)}</em>
                      <em className="sub">수수료 {won(row.sell_fee_krw)}</em>
                      {stopLossLine(row) && (
                        <em className="sub stop-line" title="14일 ATR로 정한 종목별 동적 손절선입니다">
                          {stopLossLine(row)}
                        </em>
                      )}
                    </td>
                    <td className="reason" title={row.reason}>
                      {row.reason || "-"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <Accordion
        icon="⚙️"
        title="전략·규칙 설정"
        subtitle={`${market === "KR" ? "한국" : "미국"} 계좌 · AI 전략 · 매수/매도 규칙`}
        badge={AI_MODE_LABEL[autoMode]}
        open={settingsOpen}
        onToggle={() => setSettingsOpen(!settingsOpen)}
      >
        <p className="score-sub">
          계좌마다 시장이 따로입니다(미국 계좌는 미국 종목만). 초기화하면 이 계좌만 같은 시드로 다시 시작합니다.
        </p>
        <div className="paper-seed-fixed">
          <span>시작 시드</span>
          <b>{won(account?.initial_cash_krw)}</b>
          <em>모든 계좌가 같은 시드로 시작합니다 · 변경은 관리자만</em>
        </div>
        <div className="paper-form">
          <label>
            AI 전략
            <select value={strategy} onChange={(event) => setStrategy(event.target.value)}>
              {STRATEGIES.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
            {strategy === "auto" && <em>{AUTO_STRATEGY_NOTE}</em>}
          </label>
          <label className="paper-rule-field">
            매수 규칙 (선택 · 최대 1,000자)
            <textarea
              rows={3}
              maxLength={1000}
              value={buyPrompt}
              onChange={(event) => setBuyPrompt(event.target.value)}
              placeholder="예: RSI 35 이하에서만, 한 종목 20% 이하"
            />
            <em>{buyPrompt.length} / 1,000 · 매수 판단에만 적용</em>
          </label>
          <label className="paper-rule-field">
            매도 규칙 (선택 · 최대 1,000자)
            <textarea
              rows={3}
              maxLength={1000}
              value={sellPrompt}
              onChange={(event) => setSellPrompt(event.target.value)}
              placeholder="예: +10%에서 절반 익절, 5일선 이탈 시 매도"
            />
            <em>{sellPrompt.length} / 1,000 · 매도 판단에만 적용(손절·분할 익절·트레일링 스탑은 유지)</em>
          </label>
          <label className="paper-custom-prompt">
            맞춤 AI 전략 (선택, 최대 1,500자)
            <textarea
              rows={4}
              maxLength={1500}
              value={customPrompt}
              onChange={(event) => setCustomPrompt(event.target.value)}
              placeholder="반도체·AI 대형주 위주로, 현금 30% 유지"
            />
            <em>
              {customPrompt.length} / 1,500 · 이 계좌의 AI에게만 전달되며 다른 지인에게는 보이지 않습니다.
            </em>
          </label>
        </div>
        <p className="paper-caption">
          AI 모드 · 매일 1회 자동 실행 (한국 15:40 · 미국 06:20 KST)
        </p>
        <div className="paper-ai-chips compact" role="group" aria-label="AI 매매 모드(설정)">
          {AI_MODES.map((item) => (
            <button
              key={item.value}
              type="button"
              className={`ai-chip ${autoMode === item.value ? "active" : ""} ${item.value}`}
              onClick={() => changeAiMode(item.value)}
              disabled={modeBusy}
              aria-pressed={autoMode === item.value}
            >
              <b>{item.label}</b>
            </button>
          ))}
        </div>
        <div className="paper-form-actions">
          <button type="button" className="run-btn" onClick={() => saveSettings(false)} disabled={saving}>
            {saving ? "저장 중..." : "설정 저장"}
          </button>
          <button type="button" className="ghost danger" onClick={() => saveSettings(true)} disabled={saving}>
            ♻️ 계좌 초기화
          </button>
        </div>

        <div className="paper-safety-settings">
          <p className="paper-caption">🛡️ 실계좌 대비 안전 설정</p>
          <div className="paper-ai-chips compact" role="group" aria-label="실행 모드">
            {EXECUTION_MODES.map((item) => (
              <button
                key={item.value}
                type="button"
                className={`ai-chip ${execMode === item.value ? "active" : ""} ${item.value === "top3_approval" ? "approval" : ""}`}
                onClick={() => setExecMode(item.value)}
                aria-pressed={execMode === item.value}
                title={item.hint}
              >
                <b>{item.label}</b>
                <small>{item.hint}</small>
              </button>
            ))}
          </div>
          <label className="paper-loss-field">
            하루 최대 손실 한도 (%)
            <input
              type="number"
              inputMode="decimal"
              min="0"
              max="50"
              step="0.5"
              value={dailyLimit}
              onChange={(event) => setDailyLimit(event.target.value)}
            />
            <em>
              0이면 미사용입니다. 3을 넣으면 오늘 시작 자산보다 -3% 이하로 내려갈 때 그날 신규 매수만
              자동으로 멈춥니다(매도·손절은 계속).
            </em>
          </label>
          <p className="paper-safety-note">
            실행 모드 <b>{execMode === "top3_approval" ? "Top 3 추천 승인" : "완전 자동"}</b> ·
            {execMode === "top3_approval"
              ? " 자동 실행 시각에는 체결하지 않고 추천 최대 3건을 승인 대기에 남깁니다."
              : " 지금처럼 자동 실행 시각에 바로 모의 체결합니다."}
          </p>
        </div>
      </Accordion>

      <Accordion
        icon="📈"
        title="수익률 추이"
        subtitle="매매가 실행된 날의 총 자산 — 점선은 시드머니"
        badge={`${chart.length}일`}
        open={chartOpen}
        onToggle={() => setChartOpen(!chartOpen)}
      >
        {chart.length < 2 ? (
          <div className="list-empty">아직 기록이 하루치뿐입니다. AI 매매가 하루 더 돌면 선이 그려집니다.</div>
        ) : (
          <div className="chart-wrap">
            <ResponsiveContainer width="100%" height={240}>
              <LineChart data={chart} margin={{ top: 10, right: 12, left: 0, bottom: 0 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="#e3e9f2" />
                <XAxis dataKey="date" tick={{ fill: "#94a3b8", fontSize: 11 }} minTickGap={20} />
                <YAxis
                  domain={["auto", "auto"]}
                  tick={{ fill: "#94a3b8", fontSize: 11 }}
                  tickFormatter={(value) => `${Math.round(value / 10000).toLocaleString()}만`}
                />
                <Tooltip
                  contentStyle={{ background: "#ffffff", border: "1px solid #e3e9f2", borderRadius: "12px", color: "#0f172a", boxShadow: "0 10px 26px -14px rgba(15, 23, 42, 0.3)" }}
                  formatter={(value) => [won(value), "총 자산"]}
                />
                <ReferenceLine y={account?.initial_cash_krw} stroke="#94a3b8" strokeDasharray="4 4" />
                <Line type="monotone" dataKey="total" stroke="#4f46e5" dot={false} strokeWidth={2.2} />
              </LineChart>
            </ResponsiveContainer>
          </div>
        )}
      </Accordion>


      <Accordion
        icon="📋"
        title="오늘 AI 추천 체크리스트"
        subtitle="AI가 뽑은 오늘의 매수·매도 · 체크하고 실제 체결가를 바로 기록"
        badge={
          checklist?.counts?.total
            ? `${checklist.counts.done}/${checklist.counts.total} 완료`
            : "오늘 없음"
        }
        open={checklistOpen}
        onToggle={() => setChecklistOpen(!checklistOpen)}
      >
        <TodayChecklistCard
          checklist={checklist}
          busy={checklistBusy}
          onSave={saveChecklistPrice}
          onToggle={toggleChecklist}
        />
      </Accordion>

      <Accordion
        icon="📝"
        title="Top 3 승인 대기"
        subtitle="실행 모드가 ‘Top 3 추천 승인’일 때 후보를 여기서 승인·건너뛰기"
        badge={
          approvals?.items?.length
            ? `${approvals.items.length}건 대기`
            : execMode === "top3_approval"
              ? "대기 없음"
              : "완전 자동 모드"
        }
        open={approvalsOpen}
        onToggle={() => setApprovalsOpen(!approvalsOpen)}
        className="paper-approvals"
      >
        <div id="paper-approvals" />
        <p className="paper-caption">
          승인을 누르면 그 시점의 현재가로 모의 체결하고 대기 목록에서 닫습니다. 추천 금액(현금·비중 한도 안)과
          매도 비율만큼 체결하며, 이미 처리된 항목은 다시 체결되지 않습니다.
        </p>
        <ApprovalCard
          approvals={approvals}
          busy={approvalBusy}
          onApprove={approveItem}
          onSkip={skipItem}
        />
      </Accordion>


      <Accordion
        icon="📜"
        title="거래 내역"
        subtitle="최근 40건 · 체결가·수수료·실현손익"
        badge={trades.length ? `${trades.length}건` : "없음"}
        open={tradesOpen}
        onToggle={() => setTradesOpen(!tradesOpen)}
      >
        {trades.length === 0 ? (
          <div className="list-empty">아직 체결 내역이 없습니다.</div>
        ) : (
          <div className="table-scroll">
            <table className="paper-table">
              <thead>
                <tr>
                  <th>시각</th>
                  <th>구분</th>
                  <th>종목</th>
                  <th>수량</th>
                  <th>체결가</th>
                  <th>금액</th>
                  <th>수수료·세금</th>
                  <th>실현 손익</th>
                  <th>근거</th>
                </tr>
              </thead>
              <tbody>
                {trades.map((trade) => (
                  <tr key={trade.id}>
                    <td>{kstDateTime(trade.traded_at)}</td>
                    <td>
                      <span className={`side ${trade.side === "BUY" ? "buy" : trade.side === "DIVIDEND" ? "dividend" : "sell"}`}>
                        {trade.side === "DIVIDEND" ? "배당" : trade.side}
                      </span>
                    </td>
                    <td>
                      <b>{trade.ticker}</b>
                      {trade.name && trade.name !== trade.ticker && (
                        <span className={`mini-tag ${trade.market === "KR" ? "kr" : ""}`}>{trade.name}</span>
                      )}
                    </td>
                    <td>{sharesLabel(trade)}</td>
                    <td>
                      {nativePrice(trade.price, trade.currency)}
                      {account?.allow_trade_edit && trade.side === "BUY" && (
                        <button
                          type="button"
                          className="link-btn"
                          onClick={() => {
                            setEditError("");
                            setEditTrade(trade);
                          }}
                        >
                          수정
                        </button>
                      )}
                    </td>
                    <td>{won(trade.amount_krw)}</td>
                    <td className={trade.fee_krw ? "" : "sub"}>
                      {won(trade.fee_krw)}
                      <em className="sub">
                        {trade.side === "BUY" ? "지출" : trade.side === "DIVIDEND" ? "세후 입금" : "입금"}{" "}
                        {won(trade.settle_krw)}
                      </em>
                    </td>
                    <td>
                      {trade.realized_pnl_krw === null || trade.realized_pnl_krw === undefined ? (
                        "-"
                      ) : (
                        <span className={`ret ${retClass(trade.realized_pnl_krw)}`}>
                          {won(trade.realized_pnl_krw)}
                        </span>
                      )}
                    </td>
                    <td className="reason" title={trade.reason}>
                      {trade.reason || "-"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Accordion>

      <Accordion
        icon="🧠"
        title="AI 매매 복기"
        subtitle={`끝난 거래의 승률·매도 유형·매수 신호별 성과${review?.strategy_label ? ` · 전략 ${review.strategy_label}` : ""}`}
        badge={
          review?.overall?.closed
            ? `${review.overall.closed}건 · 승률 ${review.overall.win_rate_pct ?? "-"}%`
            : "아직 없음"
        }
        open={reviewOpen}
        onToggle={() => setReviewOpen(!reviewOpen)}
      >
        <ReviewSection
          review={review}
          loading={reviewLoading}
          error={reviewError}
          onRetry={() => loadReview(market)}
        />
      </Accordion>

      <Accordion
        icon="🏆"
        title="수익률 랭킹"
        subtitle="미국·한국 두 계좌 합산 순위 · 행을 누르면 친구 보유 종목"
        badge={ranking?.count
          ? `${ranking.count}명${ranking.online_count ? ` · 🟢${ranking.online_count}` : ""}`
          : "아직 없음"}
        open={rankOpen}
        onToggle={() => setRankOpen(!rankOpen)}
      >
        <RankTrendCard
          rows={ranking?.rows}
          me={session.userId}
          weeklyTop={ranking?.weekly_top}
          bestStock={ranking?.best_stock}
        />
        <LeaderboardCard
          rows={ranking?.rows}
          me={session.userId}
          onlineCount={ranking?.online_count || 0}
          onlineUsers={ranking?.online_users || []}
          onOpenProfile={openFriendProfile}
        />
      </Accordion>

      <p className="paper-disclaimer">
        ※ 모의투자입니다. 실제 주문이 나가지 않으며, 체결은 서버가 조회한 현재가로 기록됩니다. 매수·매도에는
        수수료·증권거래세·환전 스프레드가 붙어 현금과 손익에 그대로 반영됩니다. 과거 수익률이 미래 수익을
        보장하지 않습니다.
      </p>

      {editTrade && (
        <TradePriceDialog
          key={editTrade.id}
          trade={editTrade}
          busy={editBusy}
          error={editError}
          onSubmit={submitTradePrice}
          onClose={() => {
            if (editBusy) return;
            setEditTrade(null);
            setEditError("");
          }}
        />
      )}

      {tradePopup && (
        <TradeHistoryModal
          items={tradePopup.items}
          firstRun={tradePopup.firstRun}
          market={market}
          onClose={() => closeTradePopup(false)}
          onHideToday={() => closeTradePopup(true)}
        />
      )}

      {profile && (
        <FriendProfileModal
          profile={profile}
          busy={profileBusy}
          error={profileError}
          onClose={() => {
            setProfile(null);
            setProfileError("");
            setProfileBusy(false);
          }}
        />
      )}

      {realOpen && session.isAdmin && (
        <RealAccountModal
          status={broker}
          onClose={() => setRealOpen(false)}
          onChanged={(next) => setBroker(next)}
        />
      )}

      {positionSheet && (
        <PositionSheet
          position={positionSheet.row}
          side={positionSheet.side}
          market={market}
          session={session}
          feePolicy={feePolicy}
          cashKrw={account?.cash_krw}
          onClose={() => setPositionSheet(null)}
          onUnauthorized={onUnauthorized}
          onOrdered={(status) => {
            apply(status);
            loadRanking();
          }}
        />
      )}

    </div>
  );
}
