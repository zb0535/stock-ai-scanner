import { useCallback, useEffect, useMemo, useState } from "react";
import { RealAccountCard, RealAccountModal } from "./RealAccount";
import { API_BASE, apiError, authHeaders } from "./session";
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

const MARKETS = [
  { value: "US", label: "🇺🇸 미국 계좌" },
  { value: "KR", label: "🇰🇷 한국 계좌" },
];

const STRATEGIES = [
  { value: "balanced", label: "균형" },
  { value: "momentum", label: "모멘텀(상승 추세)" },
  { value: "value", label: "가치(저PER)" },
  { value: "oversold", label: "과매도 반등" },
];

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
  const stroke = up ? "#34d399" : "#f87171";
  return (
    <div className="price-chart-wrap">
      <svg className="price-chart" viewBox={`0 0 ${W} ${H}`} role="img"
        aria-label={`최근 ${rows.length}거래일 종가 그래프`}>
        <path d={area} fill={stroke} opacity="0.12" />
        <path d={line} fill="none" stroke={stroke} strokeWidth="2" strokeLinejoin="round" />
        {avg !== null && (
          <line x1={PAD} x2={W - PAD} y1={py(avg)} y2={py(avg)}
            stroke="#fbbf24" strokeWidth="1.4" strokeDasharray="5 4" />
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
        매도 판단(손절/익절)은 주가 등락이 아니라 수수료·세금·환차를 모두 뺀 순수익률 기준입니다.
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

// 🏆 지인 수익률 랭킹 — 순위·닉네임·AI 모드 배지·합산/미장/국장 수익률. PIN·토큰은 서버가 보내지 않는다.
// 행을 누르면 그 친구의 보유 종목 팝업이 열리고, 관리자는 PIN 재설정·계정 삭제 버튼도 본다.
function LeaderboardCard({ rows, me, isAdmin, onOpenProfile, onDelete, onResetPin, onStrategy, busyUserId }) {
  if (!rows?.length) return <div className="list-empty">아직 참가자가 없어요.</div>;
  return (
    <div className="paper-rank">
      {isAdmin && (
        <p className="score-sub paper-rank-hint">
          관리자는 다른 지인의 PIN을 초기화하거나 계정을 삭제할 수 있습니다.
        </p>
      )}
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
              {isAdmin && <th>관리</th>}
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const manageable = isAdmin && row.user_id !== me && !row.is_admin;
              const busy = busyUserId === row.user_id;
              return (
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
                  {isAdmin && (
                    <td
                      className="paper-rank-actions"
                      onClick={(event) => event.stopPropagation()}
                    >
                      {manageable ? (
                        <>
                          <button
                            type="button"
                            className="ghost"
                            onClick={() => onStrategy(row)}
                            disabled={busy}
                            title="이 지인의 계좌별 맞춤 AI 전략을 보고 고칩니다"
                          >
                            전략
                          </button>
                          <button
                            type="button"
                            className="ghost"
                            onClick={() => onResetPin(row)}
                            disabled={busy}
                            title="이 지인의 PIN을 새 4자리로 초기화합니다"
                          >
                            PIN 초기화
                          </button>
                          <button
                            type="button"
                            className="ghost danger"
                            onClick={() => onDelete(row)}
                            disabled={busy}
                            title="이 지인의 모의투자 계정을 삭제합니다"
                          >
                            {busy ? "처리 중..." : "삭제"}
                          </button>
                        </>
                      ) : (
                        <span className="sub">-</span>
                      )}
                    </td>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

// 🔑 PIN 변경/초기화 시트 — 본인은 현재 PIN을 함께, 관리자는 다른 지인 PIN을 바로 재설정.
//   (로그인·회원가입은 진입 게이트(LoginGate)가 맡는다 — 이 화면에는 계정 전환/자동 가입 경로가 없다.)
function PinDialog({ target, needCurrent, busy, error, onSubmit, onClose }) {
  const [currentPin, setCurrentPin] = useState("");
  const [newPin, setNewPin] = useState("");
  const [confirmPin, setConfirmPin] = useState("");
  const [localError, setLocalError] = useState("");

  const onlyDigits = (value) => value.replace(/[^0-9]/g, "").slice(0, 4);

  const submit = (event) => {
    event.preventDefault();
    if (needCurrent && !/^\d{4}$/.test(currentPin)) {
      setLocalError("현재 PIN 4자리를 입력해 주세요.");
      return;
    }
    if (!/^\d{4}$/.test(newPin)) {
      setLocalError("새 PIN은 4자리 숫자입니다.");
      return;
    }
    if (newPin !== confirmPin) {
      setLocalError("새 PIN과 확인 값이 다릅니다.");
      return;
    }
    setLocalError("");
    onSubmit({ currentPin, newPin });
  };

  return (
    <div className="paper-auth-backdrop" role="dialog" aria-modal="true">
      <form className="panel paper-auth-sheet" onSubmit={submit}>
        <div className="score-head">
          <div>
            <h3 className="score-title">🔑 {target ? `${target}님 PIN 초기화` : "내 PIN 변경"}</h3>
            <p className="score-sub">
              {target
                ? `${target}님의 새 4자리 PIN을 정해 주세요. 그 지인은 새 PIN으로 로그인합니다.`
                : "지금 쓰는 PIN을 한 번 더 확인한 뒤 새 4자리 PIN으로 바꿉니다."}
            </p>
          </div>
          <button type="button" className="ghost" onClick={onClose} disabled={busy}>
            닫기
          </button>
        </div>
        <div className="paper-form paper-auth-form">
          {needCurrent && (
            <label>
              현재 PIN
              <input
                type="password"
                inputMode="numeric"
                maxLength={4}
                value={currentPin}
                onChange={(event) => setCurrentPin(onlyDigits(event.target.value))}
                placeholder="0000"
                autoFocus
              />
            </label>
          )}
          <label>
            새 PIN
            <input
              type="password"
              inputMode="numeric"
              maxLength={4}
              value={newPin}
              onChange={(event) => setNewPin(onlyDigits(event.target.value))}
              placeholder="0000"
              autoFocus={!needCurrent}
            />
          </label>
          <label>
            새 PIN 확인
            <input
              type="password"
              inputMode="numeric"
              maxLength={4}
              value={confirmPin}
              onChange={(event) => setConfirmPin(onlyDigits(event.target.value))}
              placeholder="0000"
            />
          </label>
        </div>
        {(localError || error) && <div className="error">⚠️ {localError || error}</div>}
        <div className="paper-form-actions">
          <button type="submit" className="run-btn" disabled={busy}>
            {busy ? "바꾸는 중..." : target ? "PIN 초기화" : "PIN 변경"}
          </button>
        </div>
      </form>
    </div>
  );
}

// 🧠 관리자가 다른 지인의 계좌별 맞춤 전략을 보고 고치는 시트(본인 설정은 아래 패널에서).
function StrategyDialog({ nickname, market, text, busy, error, onMarket, onChange, onSave, onClose }) {
  return (
    <div className="paper-auth-backdrop" role="dialog" aria-modal="true">
      <form
        className="panel paper-auth-sheet"
        onSubmit={(event) => {
          event.preventDefault();
          onSave();
        }}
      >
        <div className="score-head">
          <div>
            <h3 className="score-title">🧠 {nickname}님 맞춤 AI 전략</h3>
            <p className="score-sub">
              이 지인의 계좌에만 적용되는 AI 매매 지침입니다. 다른 지인에게는 보이지 않아요.
            </p>
          </div>
          <button type="button" className="ghost" onClick={onClose} disabled={busy}>
            닫기
          </button>
        </div>
        <div className="seg paper-account-seg">
          {MARKETS.map((item) => (
            <button
              key={item.value}
              type="button"
              className={market === item.value ? "active" : ""}
              onClick={() => !busy && onMarket(item.value)}
            >
              {item.label}
            </button>
          ))}
        </div>
        <div className="paper-form">
          <label>
            맞춤 AI 전략 (선택, 최대 1,500자)
            <textarea
              rows={5}
              maxLength={1500}
              value={text}
              onChange={(event) => onChange(event.target.value)}
              placeholder="반도체·AI 대형주 위주로, 현금 30% 유지"
            />
            <em>{text.length} / 1,500</em>
          </label>
        </div>
        {error && <div className="error">⚠️ {error}</div>}
        <div className="paper-form-actions">
          <button type="submit" className="run-btn" disabled={busy}>
            {busy ? "저장 중..." : "이 계좌에 저장"}
          </button>
        </div>
      </form>
    </div>
  );
}

// 접기(아코디언) 패널 — 기본은 접힌 상태로 두고 제목 줄을 누르면 펼친다(v2.18 깔끔화).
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

export default function PaperTradingView({ session, onLogout, onUnauthorized }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [running, setRunning] = useState(false);
  const [saving, setSaving] = useState(false);
  const [seed, setSeed] = useState("");
  const [market, setMarket] = useState("US");
  const [strategy, setStrategy] = useState("balanced");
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
  // 🔑 PIN 변경/초기화 시트 — null이면 닫혀 있다. `{ mode: "self" }` 또는 `{ mode: "admin", row }`.
  const [pinDialog, setPinDialog] = useState(null);
  const [pinBusy, setPinBusy] = useState(false);
  const [pinError, setPinError] = useState("");
  const [adminBusyId, setAdminBusyId] = useState(0);
  const [notice, setNotice] = useState("");
  // 🧠 맞춤 AI 전략 — 본인 설정 패널은 `customPrompt`, 관리자가 남의 계좌를 고칠 뗀 `strategyDialog`.
  const [customPrompt, setCustomPrompt] = useState("");
  const [strategyDialog, setStrategyDialog] = useState(null);
  const [strategyText, setStrategyText] = useState("");
  const [strategyMarket, setStrategyMarket] = useState("US");
  const [strategyBusy, setStrategyBusy] = useState(false);
  const [strategyError, setStrategyError] = useState("");

  const apply = useCallback((body) => {
    setData(body);
    setSeed(String(Math.round(body?.account?.initial_cash_krw ?? 0)));
    setStrategy(body?.account?.strategy ?? "balanced");
    setAutoMode(aiModeOf(body?.account));
    setBuyPrompt(body?.account?.buy_prompt ?? "");
    setSellPrompt(body?.account?.sell_prompt ?? "");
    setCustomPrompt(body?.account?.custom_prompt ?? "");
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

  useEffect(() => {
    if (session?.token) {
      load(false, market);
      loadRanking();
    } else {
      setLoading(false);
    }
    setRunResult(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [market, session]);

  // 🔑 본인 PIN 변경 / 관리자의 다른 지인 PIN 초기화.
  const submitPin = async ({ currentPin, newPin }) => {
    const target = pinDialog?.mode === "admin" ? pinDialog.row : null;
    setPinBusy(true);
    setPinError("");
    try {
      const payload = target
        ? { user_id: target.user_id, new_pin: newPin }
        : { current_pin: currentPin, new_pin: newPin };
      const res = await fetch(`${API_BASE}/api/paper/password`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders(session) },
        body: JSON.stringify(payload),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "PIN을 바꾸지 못했습니다"));
      setPinDialog(null);
      setNotice(
        target
          ? `${target.nickname}님의 PIN을 새로 정했어요. 그 지인에게 새 PIN을 알려 주세요.`
          : "PIN을 바꿨어요. 다음 로그인부터 새 PIN을 써 주세요."
      );
      setError("");
    } catch (err) {
      setPinError(err.message);
    } finally {
      setPinBusy(false);
    }
  };

  // 🗑️ 관리자의 다른 지인 계정 삭제 — 확인창을 거쳐 서버에서 두 계좌·기록을 통째로 지운다.
  const deleteAccount = async (row) => {
    const accountId = row.us?.account_id ?? row.kr?.account_id;
    if (!accountId) {
      setError("삭제할 계좌를 찾지 못했어요. 랭킹을 새로고침해 주세요.");
      return;
    }
    const ok = window.confirm(
      `${row.nickname}님의 모의투자 계정을 삭제할까요?\n` +
        "미국·한국 계좌와 보유 종목·체결 내역·수익률 기록이 모두 지워지고, 되돌릴 수 없습니다."
    );
    if (!ok) return;
    setAdminBusyId(row.user_id);
    setError("");
    setNotice("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/accounts/${accountId}`, {
        method: "DELETE",
        headers: authHeaders(session),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "계정을 삭제하지 못했습니다"));
      setRanking((prev) =>
        prev
          ? {
              ...prev,
              rows: (prev.rows || []).filter((item) => item.user_id !== row.user_id),
              count: Math.max(0, (prev.count || 1) - 1),
            }
          : prev
      );
      setNotice(`${row.nickname}님의 모의투자 계정을 삭제했어요.`);
      // 지금 보고 있던 계정이 지워졌다면 관리자 계정으로 돌아간다(관리자 본인은 지울 수 없다).
      if (body.deleted_user_id && body.deleted_user_id === session.userId) {
        onLogout?.();
        return;
      }
      loadRanking();
      load(true);
    } catch (err) {
      setError(err.message);
    } finally {
      setAdminBusyId(0);
    }
  };

  const saveSettings = async (reset = false) => {
    const amount = Number(String(seed).replace(/[^0-9.]/g, ""));
    if (!amount) {
      setError("시드머니를 입력해 주세요.");
      return;
    }
    if (reset && !window.confirm(`${won(amount)}으로 ${market === "KR" ? "한국" : "미국"} 계좌를 초기화할까요? 보유 종목·체결 내역이 모두 지워집니다.`)) {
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
          initial_cash_krw: amount,
          strategy,
          auto_enabled: autoMode !== "off",
          auto_mode: autoMode,
          buy_prompt: buyPrompt.slice(0, 1000),
          sell_prompt: sellPrompt.slice(0, 1000),
          custom_prompt: customPrompt.slice(0, 1500),
          reset,
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(
          body.detail === "cash_below_zero"
            ? "보유 현금보다 크게 줄일 수 없습니다. 계좌 초기화를 사용해 주세요."
            : body.detail === "initial_cash_krw_out_of_range"
              ? "시드머니는 10만 원 ~ 10억 원 사이로 설정해 주세요."
              : apiError(body, res.status, `설정 저장 실패 (${res.status})`)
        );
      }
      apply(body.status || data);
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

  // 🤖 AI 모드 4분할 전환 — 설정 응답(고속)의 status로 바로 반영한다.
  const changeAiMode = async (next) => {
    if (modeBusy || next === autoMode) return;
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
      else setAutoMode(next);
      setNotice(
        next === "buy_only"
          ? "AI 모드를 매수만으로 바꿨어요 — 보유 종목은 규칙·AI 매도로 팔지 않습니다."
          : next === "sell_only"
            ? "AI 모드를 매도만으로 바꿨어요 — 새로 사지 않고 파는 것만 합니다."
            : next === "off"
              ? "AI 매매를 껐어요. 직접 주문만 반영됩니다."
              : "AI 모드를 매수·매도 둘 다로 바꿨어요."
      );
      loadRanking();
    } catch (err) {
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
    } catch (err) {
      setError(err.message);
    } finally {
      setRunning(false);
    }
  };

  // 🧠 관리자 — 다른 지인의 그 계좌 맞춤 전략을 읽어 와 시트에 채운다.
  const openStrategy = async (row, scope = "US") => {
    setStrategyDialog(row);
    setStrategyMarket(scope);
    setStrategyText("");
    setStrategyError("");
    setStrategyBusy(true);
    try {
      const res = await fetch(`${API_BASE}/api/paper/status?market=${scope}&user_id=${row.user_id}`, {
        headers: authHeaders(session),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "맞춤 전략을 불러오지 못했습니다"));
      setStrategyText(body?.account?.custom_prompt || "");
    } catch (err) {
      setStrategyError(err.message);
    } finally {
      setStrategyBusy(false);
    }
  };

  const saveStrategy = async () => {
    if (!strategyDialog) return;
    setStrategyBusy(true);
    setStrategyError("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/configure`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders(session) },
        body: JSON.stringify({
          user_id: strategyDialog.user_id,
          market: strategyMarket,
          custom_prompt: strategyText.slice(0, 1500),
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "맞춤 전략을 저장하지 못했습니다"));
      setStrategyDialog(null);
      setNotice(`${strategyDialog.nickname}님의 ${strategyMarket === "KR" ? "한국" : "미국"} 계좌 맞춤 전략을 저장했어요.`);
      if (strategyDialog.user_id === session.userId) load(true);
    } catch (err) {
      setStrategyError(err.message);
    } finally {
      setStrategyBusy(false);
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
                {row.label || row.market} 계좌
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
          </div>
          <div className="metric">
            <span>시드머니(투자 원금)</span>
            <strong>{won(account?.initial_cash_krw)}</strong>
            <em>실현 손익 {won(account?.realized_pnl_krw)}</em>
          </div>
        </div>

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
                    : "매도(손절·분할 익절·익절·AI) 후 남은 현금 안에서 매수"}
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
        title="전략·시드 설정"
        subtitle={`${market === "KR" ? "한국" : "미국"} 계좌 · 시드 · AI 전략 · 매수/매도 규칙`}
        badge={AI_MODE_LABEL[autoMode]}
        open={settingsOpen}
        onToggle={() => setSettingsOpen(!settingsOpen)}
      >
        <p className="score-sub">
          계좌마다 시장이 따로입니다(미국 계좌는 미국 종목만). 시드머니는 언제든 바꿀 수 있고,
          초기화하면 이 계좌만 새 시드로 다시 시작합니다.
        </p>
        <div className="paper-form">
          <label>
            시드머니 (원)
            <input
              inputMode="numeric"
              value={seed}
              onChange={(event) => setSeed(event.target.value.replace(/[^0-9]/g, ""))}
              placeholder="10000000"
            />
            <em>{won(seed)}</em>
          </label>
          <label>
            AI 전략
            <select value={strategy} onChange={(event) => setStrategy(event.target.value)}>
              {STRATEGIES.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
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
            <em>{sellPrompt.length} / 1,000 · 매도 판단에만 적용(손절·익절은 유지)</em>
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
                <CartesianGrid strokeDasharray="3 3" stroke="#ffffff10" />
                <XAxis dataKey="date" tick={{ fill: "#6e7681", fontSize: 10 }} minTickGap={20} />
                <YAxis
                  domain={["auto", "auto"]}
                  tick={{ fill: "#6e7681", fontSize: 10 }}
                  tickFormatter={(value) => `${Math.round(value / 10000).toLocaleString()}만`}
                />
                <Tooltip
                  contentStyle={{ background: "#0f172a", border: "1px solid #334155", borderRadius: "10px" }}
                  formatter={(value) => [won(value), "총 자산"]}
                />
                <ReferenceLine y={account?.initial_cash_krw} stroke="#94a3b8" strokeDasharray="4 4" />
                <Line type="monotone" dataKey="total" stroke="#38bdf8" dot={false} strokeWidth={2.2} />
              </LineChart>
            </ResponsiveContainer>
          </div>
        )}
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
                      <span className={`side ${trade.side === "BUY" ? "buy" : "sell"}`}>{trade.side}</span>
                    </td>
                    <td>
                      <b>{trade.ticker}</b>
                      {trade.name && trade.name !== trade.ticker && (
                        <span className={`mini-tag ${trade.market === "KR" ? "kr" : ""}`}>{trade.name}</span>
                      )}
                    </td>
                    <td>{sharesLabel(trade)}</td>
                    <td>{nativePrice(trade.price, trade.currency)}</td>
                    <td>{won(trade.amount_krw)}</td>
                    <td className={trade.fee_krw ? "" : "sub"}>
                      {won(trade.fee_krw)}
                      <em className="sub">{trade.side === "BUY" ? "지출" : "입금"} {won(trade.settle_krw)}</em>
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
        icon="🏆"
        title="수익률 랭킹"
        subtitle="미국·한국 두 계좌 합산 순위 · 행을 누르면 친구 보유 종목"
        badge={ranking?.count ? `${ranking.count}명` : "아직 없음"}
        open={rankOpen}
        onToggle={() => setRankOpen(!rankOpen)}
      >
        <LeaderboardCard
          rows={ranking?.rows}
          me={session.userId}
          isAdmin={Boolean(session.isAdmin)}
          onOpenProfile={openFriendProfile}
          onDelete={deleteAccount}
          onResetPin={(row) => {
            setPinError("");
            setPinDialog({ mode: "admin", row });
          }}
          onStrategy={(row) => openStrategy(row)}
          busyUserId={adminBusyId}
        />
      </Accordion>

      <p className="paper-disclaimer">
        ※ 모의투자입니다. 실제 주문이 나가지 않으며, 체결은 서버가 조회한 현재가로 기록됩니다. 매수·매도에는
        수수료·증권거래세·환전 스프레드가 붙어 현금과 손익에 그대로 반영됩니다. 과거 수익률이 미래 수익을
        보장하지 않습니다.
      </p>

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

      {strategyDialog && (
        <StrategyDialog
          nickname={strategyDialog.nickname}
          market={strategyMarket}
          text={strategyText}
          busy={strategyBusy}
          error={strategyError}
          onMarket={(next) => openStrategy(strategyDialog, next)}
          onChange={setStrategyText}
          onSave={saveStrategy}
          onClose={() => {
            if (strategyBusy) return;
            setStrategyDialog(null);
            setStrategyError("");
          }}
        />
      )}

      {pinDialog && (
        <PinDialog
          target={pinDialog.mode === "admin" ? pinDialog.row.nickname : null}
          needCurrent={pinDialog.mode !== "admin"}
          busy={pinBusy}
          error={pinError}
          onSubmit={submitPin}
          onClose={() => {
            if (pinBusy) return;
            setPinDialog(null);
            setPinError("");
          }}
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
