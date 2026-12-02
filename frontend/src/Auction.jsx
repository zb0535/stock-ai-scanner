import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { API_BASE, apiError, authHeaders } from "./session";
import OnlineBadge, { OnlineDot } from "./OnlineBadge";

// 🔨 경매 게임 v2.21 — 기존 모의투자(미국/한국 계좌)와 **완전히 별개**인 경매 전용 계좌만 다룬다.
// 하루 3개 출품작(국장 🇰🇷 원화 / 미장 🇺🇸 달러)이 동시에 열리고, 계좌에는 원화·달러 지갑이 따로 있다.
// 서버는 `GET /api/auction/state`로 내 계좌·오늘 라운드 3개·입찰·환전 이력·랭킹·시간표·환율을 한 번에 준다.
const POLL_MS = 10_000;
const FX_SPREAD = 0.0005;   // 서버(auction.FX_SPREAD_RATE)와 같은 값 — 미리보기용

const krw = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  return `₩${Math.round(Number(value)).toLocaleString("ko-KR")}`;
};

const usd = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  const number = Number(value);
  return `$${number.toLocaleString("en-US", {
    minimumFractionDigits: number % 1 ? 2 : 0,
    maximumFractionDigits: 2,
  })}`;
};

const money = (currency, value) => (currency === "USD" ? usd(value) : krw(value));

const pct = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  const number = Number(value);
  return `${number > 0 ? "+" : ""}${number.toFixed(2)}%`;
};

const retClass = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "flat";
  return Number(value) > 0 ? "up" : Number(value) < 0 ? "down" : "flat";
};

const num = (value) => {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : 0;
};

/** 남은 초 → `HH:MM:SS` */
const clock = (seconds) => {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  const hours = String(Math.floor(total / 3600)).padStart(2, "0");
  const minutes = String(Math.floor((total % 3600) / 60)).padStart(2, "0");
  const secs = String(total % 60).padStart(2, "0");
  return `${hours}:${minutes}:${secs}`;
};

/** KST `HH:MM` — 서버가 준 ISO 문자열을 브라우저 시간대와 무관하게 읽는다. */
const hhmm = (iso) => {
  const text = String(iso || "");
  const match = text.match(/T(\d{2}):(\d{2})/);
  return match ? `${match[1]}:${match[2]}` : "—";
};

const timeAgo = (iso) => {
  const stamp = Date.parse(String(iso || ""));
  if (Number.isNaN(stamp)) return "";
  const diff = Math.max(0, Math.round((Date.now() - stamp) / 1000));
  if (diff < 10) return "방금";
  if (diff < 60) return `${diff}초 전`;
  if (diff < 3600) return `${Math.floor(diff / 60)}분 전`;
  return `${Math.floor(diff / 3600)}시간 전`;
};

const MEDALS = ["🥇", "🥈", "🥉"];
const flagOf = (row) => row?.flag || (row?.market === "US" ? "🇺🇸" : "🇰🇷");
const currencyOf = (row) => row?.currency || (row?.market === "US" ? "USD" : "KRW");
const stepOf = (row) => (currencyOf(row) === "USD" ? 1 : 1_000);

/** 👑 최고가 입찰자 배지 — 내가 최고가면 색을 바꿔 바로 알아보게 한다. */
function LeaderBadge({ round }) {
  if (!round) return null;
  if (round.status !== "open") {
    if (round.result === "sold" && round.winner_nickname) {
      return (
        <span className="auction-leader settled">
          👑 낙찰 {round.winner_nickname}
          {round.winner_is_me ? " (나)" : ""}
        </span>
      );
    }
    return <span className="auction-leader empty">{round.result === "unsold" ? "유찰 · 입찰자 없음" : "마감"}</span>;
  }
  if (!round.top_nickname) return <span className="auction-leader empty">아직 입찰 없음 · 시작가로 도전!</span>;
  return (
    <span className={`auction-leader ${round.top_is_me ? "mine" : ""}`}>
      👑 {round.top_nickname}
      {round.top_is_me ? " (나)" : ""}
    </span>
  );
}

/** LIVE 경매중 / 마감 배지 — 진행 중일 때 점이 깜빡인다. */
function StatusBadge({ round }) {
  if (!round) return <span className="auction-status idle">대기 중</span>;
  if (round.status === "open") {
    return (
      <span className="auction-status live">
        <i /> LIVE 경매중
      </span>
    );
  }
  return (
    <span className={`auction-status closed ${round.result === "sold" ? "sold" : ""}`}>
      {round.result === "sold" ? "낙찰 완료" : "유찰"}
    </span>
  );
}

/**
 * 🔨 경매 게임 화면 (v2.21).
 *
 * - 오늘의 출품작 3개(국장 🇰🇷 원화 · 미장 🇺🇸 달러): 카드마다 현재 최고가·👑 최고가 입찰자·남은 시간.
 *   카드를 고르면 아래 입찰 콘솔이 그 품목으로 바뀐다.
 * - 💱 환전 카드: 현재 환율·보유 원화/달러·빠른 금액·예상 수령액 미리보기.
 * - 내 전리품(낙찰 보유): 통화별 실제가 평가 + 원화 환산 손익, 💰 매도.
 * - 경매 랭킹(🥇🥈🥉)과 (관리자만) ⚙️ 설정·3개 열기·즉시 마감·전체 초기화.
 */
export default function AuctionView({ session, onUnauthorized }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [selectedId, setSelectedId] = useState(null);
  const [amount, setAmount] = useState("");
  const [bidBusy, setBidBusy] = useState(false);
  const [sellBusy, setSellBusy] = useState("");
  const [adminBusy, setAdminBusy] = useState("");
  const [times, setTimes] = useState({ open_time: "", close_time: "" });
  const [fxDirection, setFxDirection] = useState("KRW_TO_USD");
  const [fxAmount, setFxAmount] = useState("");
  const [fxBusy, setFxBusy] = useState(false);
  const [now, setNow] = useState(() => Date.now());
  const fetchedAt = useRef(Date.now());
  const inFlight = useRef(false);

  const headers = useMemo(() => ({ "Content-Type": "application/json", ...authHeaders(session) }), [session]);

  const load = useCallback(
    async (options = {}) => {
      if (inFlight.current) return;
      inFlight.current = true;
      if (!options.silent) setLoading(true);
      try {
        const res = await fetch(`${API_BASE}/api/auction/state${options.fresh ? "?fresh=1" : ""}`, {
          headers: authHeaders(session),
        });
        if (res.status === 401) {
          onUnauthorized?.();
          return;
        }
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(apiError(body, res.status, "경매장을 불러오지 못했어요"));
        setData(body);
        setError("");
        fetchedAt.current = Date.now();
        if (body.admin) {
          setTimes((prev) => ({
            open_time: prev.open_time || body.admin.open_time || "09:00",
            close_time: prev.close_time || body.admin.close_time || "18:00",
          }));
        }
      } catch (err) {
        if (!options.silent) setError(err.message || "경매장을 불러오지 못했어요");
      } finally {
        setLoading(false);
        inFlight.current = false;
      }
    },
    [onUnauthorized, session]
  );

  useEffect(() => {
    load();
    const poll = setInterval(() => load({ silent: true }), POLL_MS);
    const ticker = setInterval(() => setNow(Date.now()), 1000);
    return () => {
      clearInterval(poll);
      clearInterval(ticker);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session?.token]);

  const rounds = data?.rounds || [];
  const account = data?.account || null;
  const schedule = data?.schedule || null;
  const fx = data?.fx || null;
  const positions = data?.positions || [];
  const ranking = data?.leaderboard?.rows || [];
  const myRank = ranking.find((row) => row.is_me) || null;
  const rate = num(fx?.rate) || 1_350;

  // 고른 품목 — 처음엔 진행 중인 첫 라운드(없으면 첫 카드).
  const selected =
    rounds.find((row) => row.id === selectedId) ||
    rounds.find((row) => row.status === "open") ||
    rounds[0] ||
    null;
  const selectedOpen = selected?.status === "open";
  const currency = currencyOf(selected);
  const step = stepOf(selected);
  const walletKey = currency === "USD" ? "cash_usd" : "cash_krw";
  const otherWallet = currency === "USD" ? num(account?.cash_krw) : num(account?.cash_usd);

  // 서버의 `seconds_left`를 받은 시점부터 로컬에서 줄여 그린다(클라이언트·서버 시계 차이 보정).
  const secondsLeftOf = (round) => {
    if (!round || round.status !== "open") return 0;
    return Math.max(0, num(round.seconds_left) - Math.round((now - fetchedAt.current) / 1000));
  };
  const secondsLeft = secondsLeftOf(selected);
  const liveRounds = rounds.filter((row) => row.status === "open");

  // 예치 중인 내 금액 — 내가 그 품목 최고가면 그만큼은 이미 빠져 있으니 '가용'에 되살려 보여 준다.
  const myDeposit = selectedOpen && selected?.top_is_me ? num(selected?.top_price) : 0;
  const available = num(account?.[walletKey]) + myDeposit;
  const floor = selectedOpen ? num(selected?.min_next_bid || selected?.start_price) : 0;

  useEffect(() => {
    // 입찰 입력칸은 항상 '지금 넣으면 통하는 최소 금액'에서 시작한다(이미 더 높게 적었으면 그대로).
    if (!selected) return;
    const input = num(String(amount).replace(/[^0-9.]/g, ""));
    if (!input || input < floor) setAmount(String(floor || ""));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected?.id, selected?.min_next_bid, selected?.start_price, selected?.status]);

  const flash = (message) => {
    setNotice(message);
    setError("");
  };

  const placeBid = async () => {
    if (!selected || !selectedOpen || bidBusy) return;
    const parsed = num(String(amount).replace(/[^0-9.]/g, ""));
    if (!parsed) {
      setError("입찰 금액을 입력해 주세요.");
      return;
    }
    setBidBusy(true);
    setError("");
    try {
      const res = await fetch(`${API_BASE}/api/auction/bid`, {
        method: "POST",
        headers,
        body: JSON.stringify({ round_id: selected.id, amount: parsed }),
      });
      if (res.status === 401) {
        onUnauthorized?.();
        return;
      }
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "입찰하지 못했어요"));
      flash(`🔨 ${flagOf(selected)} ${selected.name}에 ${money(currency, parsed)}으로 입찰했어요! 지금 내가 최고가예요.`);
      await load({ silent: true, fresh: true });
    } catch (err) {
      setError(err.message || "입찰하지 못했어요");
    } finally {
      setBidBusy(false);
    }
  };

  const sell = async (position) => {
    if (sellBusy) return;
    const label = position.name || position.ticker;
    if (!window.confirm(`${label} ${position.shares}주를 지금 실제 현재가로 매도할까요?`)) return;
    setSellBusy(position.ticker);
    setError("");
    try {
      const res = await fetch(`${API_BASE}/api/auction/sell`, {
        method: "POST",
        headers,
        body: JSON.stringify({ ticker: position.ticker }),
      });
      if (res.status === 401) {
        onUnauthorized?.();
        return;
      }
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "매도하지 못했어요"));
      flash(`💰 ${label} ${body.trade?.shares || position.shares}주를 ${money(currencyOf(position), body.proceeds)}에 팔았어요`);
      await load({ silent: true, fresh: true });
    } catch (err) {
      setError(err.message || "매도하지 못했어요");
    } finally {
      setSellBusy("");
    }
  };

  const exchange = async () => {
    if (fxBusy) return;
    const parsed = num(String(fxAmount).replace(/[^0-9.]/g, ""));
    if (!parsed) {
      setError("환전 금액을 입력해 주세요.");
      return;
    }
    setFxBusy(true);
    setError("");
    try {
      const res = await fetch(`${API_BASE}/api/auction/exchange`, {
        method: "POST",
        headers,
        body: JSON.stringify({ direction: fxDirection, amount: parsed }),
      });
      if (res.status === 401) {
        onUnauthorized?.();
        return;
      }
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "환전하지 못했어요"));
      const from = body.from_currency === "USD" ? usd(body.amount_from) : krw(body.amount_from);
      const to = body.to_currency === "USD" ? usd(body.amount_to) : krw(body.amount_to);
      flash(`💱 ${from} → ${to} 환전 완료 · 적용 환율 ₩${Math.round(body.rate).toLocaleString("ko-KR")}/$`);
      setFxAmount("");
      await load({ silent: true, fresh: true });
    } catch (err) {
      setError(err.message || "환전하지 못했어요");
    } finally {
      setFxBusy(false);
    }
  };

  const adminAction = async (path, body, successText) => {
    if (adminBusy) return;
    setAdminBusy(path);
    setError("");
    try {
      const res = await fetch(`${API_BASE}${path}`, {
        method: "POST",
        headers,
        body: JSON.stringify(body || {}),
      });
      if (res.status === 401) {
        onUnauthorized?.();
        return;
      }
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(payload, res.status, "처리하지 못했어요"));
      flash(typeof successText === "function" ? successText(payload) : successText);
      await load({ silent: true, fresh: true });
    } catch (err) {
      setError(err.message || "처리하지 못했어요");
    } finally {
      setAdminBusy("");
    }
  };

  const resetGame = () => {
    if (!window.confirm("경매 게임을 전체 초기화할까요?\n\n모든 유저의 경매 계좌가 시드(100만 원 · $0)로 돌아가고, 출품작·입찰·보유·거래·환전 기록이 모두 사라집니다.\n모의투자 계좌와 계정은 그대로예요. 되돌릴 수 없습니다.")) return;
    const typed = window.prompt("정말 초기화하려면 '초기화'를 입력해 주세요.");
    if (typed === null) return;
    if (typed.trim() !== "초기화") {
      setError("초기화 문구가 달라 취소했어요.");
      return;
    }
    adminAction("/api/auction/admin/reset", {}, "🗑️ 경매 게임을 전체 초기화했어요");
  };

  const openTime = schedule?.open_time || data?.admin?.open_time || "09:00";
  const closeTime = schedule?.close_time || data?.admin?.close_time || "18:00";

  // 환전 미리보기 — 서버와 같은 규칙(스프레드 0.05%, 받는 금액은 내림).
  const fxInput = num(String(fxAmount).replace(/[^0-9.]/g, ""));
  const fxFee = Math.round(fxInput * FX_SPREAD * 100) / 100;
  const fxReceive = fxDirection === "KRW_TO_USD"
    ? Math.floor((fxInput - fxFee) / rate * 100) / 100
    : Math.floor((fxInput - fxFee) * rate);
  const fxFromLabel = fxDirection === "KRW_TO_USD" ? krw(num(account?.cash_krw)) : usd(num(account?.cash_usd));
  const fxToLabel = fxDirection === "KRW_TO_USD" ? usd(num(account?.cash_usd)) : krw(num(account?.cash_krw));

  // 첫 응답 전에는 빈 화면 대신 '불러오는 중'을 보여 준다 — '대기 중/—'로 오해하지 않게.
  if (!data) {
    return (
      <div className="auction-view">
        <section className="auction-hero is-booting">
          <div className="auction-kicker">🔨 MIXED AUCTION HOUSE</div>
          <h2>경매장을 불러오는 중…</h2>
          <p>
            오늘의 출품작 3개와 내 경매 계좌(원화·달러)를 가져오고 있어요. 서버가 잠들어 있었다면
            10초 안팎 걸릴 수 있어요.
          </p>
          {error ? <div className="auction-banner error">⚠️ {error}</div> : null}
          <button type="button" className="ghost auction-retry" onClick={() => load({ fresh: true })}>
            다시 시도
          </button>
        </section>
      </div>
    );
  }

  return (
    <div className="auction-view">
      {/* ---------- 라이브 무대 ---------- */}
      <section className={`auction-hero ${liveRounds.length ? "is-live" : ""}`}>
        <div className="auction-hero-top">
          <div>
            <div className="auction-kicker">🔨 MIXED AUCTION HOUSE · 모의투자와 별개 계좌</div>
            <h2>오늘의 경매장</h2>
            <p>
              하루 3종목을 국장(코스피200)·미장(S&amp;P500)에서 무작위로 올려요. 경매가는 실제 주가와
              상관없고, 낙찰 뒤 보유 주식에서 실제 현재가를 확인합니다. 국장은 원화, 미장은 달러
              지갑으로 입찰해요.
            </p>
            <OnlineBadge count={data.online_count} users={data.online_users} />
          </div>
          <div className="auction-hero-right">
            {liveRounds.length ? (
              <>
                <StatusBadge round={selected?.status === "open" ? selected : liveRounds[0]} />
                <div className="auction-countdown">
                  <span>{selected?.status === "open" ? "이 품목 마감까지" : "가장 먼저 마감"}</span>
                  <strong>{clock(selected?.status === "open" ? secondsLeft : secondsLeftOf(liveRounds[0]))}</strong>
                  <em>{liveRounds.length}개 품목 진행 중 · {openTime} ~ {closeTime} KST</em>
                </div>
              </>
            ) : (
              <>
                <StatusBadge round={rounds[0] || null} />
                <div className="auction-countdown idle">
                  <span>다음 경매</span>
                  <strong>{schedule ? hhmm(schedule.next_open_at) : "—"}</strong>
                  <em>{openTime} ~ {closeTime} KST</em>
                </div>
              </>
            )}
          </div>
        </div>

        <div className="auction-lots">
          {(rounds.length ? rounds : [null]).map((round, index) => {
            const isSelected = selected && round && selected.id === round.id;
            const roundCurrency = currencyOf(round);
            return (
              <button
                key={round ? round.id : `empty-${index}`}
                type="button"
                className={`auction-lot-card ${isSelected ? "selected" : ""} ${round?.status === "open" ? "live" : ""}`}
                onClick={() => round && setSelectedId(round.id)}
              >
                {round ? (
                  <>
                    <div className="auction-lot-head">
                      <span className={`auction-flag ${roundCurrency === "USD" ? "us" : "kr"}`}>
                        {flagOf(round)} {roundCurrency}
                      </span>
                      <span className="auction-lot-meta">품목 {round.slot_index || index + 1} · {round.trade_date}</span>
                    </div>
                    <div className="auction-lot-name">
                      {round.name}
                      <small>{round.ticker}</small>
                    </div>
                    <div className="auction-lot-chips">
                      <span className="chip">📦 {round.shares}주</span>
                      <span className="chip">🏁 {money(roundCurrency, round.start_price)}</span>
                      <span className="chip">🔔 {round.bid_count}건</span>
                    </div>
                    <div className="auction-lot-top">
                      <span className="lot-top-label">현재 최고가</span>
                      <strong className={round.top_price ? "" : "empty"}>
                        {money(roundCurrency, round.top_price || round.start_price)}
                      </strong>
                    </div>
                    <LeaderBadge round={round} />
                    <div className="auction-lot-foot">
                      {round.status === "open" ? (
                        <span className="live-clock">⏳ {clock(secondsLeftOf(round))}</span>
                      ) : (
                        <span className="closed-label">
                          {round.result === "sold" ? `낙찰 ${money(roundCurrency, round.winning_bid)}` : "유찰"}
                        </span>
                      )}
                      <span className="pick-label">{isSelected ? "입찰 중" : round.status === "open" ? "골라서 입찰 →" : "결과"}</span>
                    </div>
                    {round.status === "open" ? (
                      <div className="auction-progress" title="경매 진행률">
                        <i style={{ width: `${Math.min(100, Math.max(0, num(round.elapsed_pct)))}%` }} />
                      </div>
                    ) : null}
                  </>
                ) : (
                  <div className="auction-lot-empty">
                    <strong>아직 열린 경매가 없어요</strong>
                    <span>오늘 {openTime}에 새 출품작 3개가 올라옵니다. {closeTime}에 마감해요.</span>
                  </div>
                )}
              </button>
            );
          })}
        </div>
      </section>

      {error && <div className="auction-banner error">⚠️ {error}</div>}
      {notice && <div className="auction-banner ok">{notice}</div>}

      {/* ---------- 내 계좌 요약 ---------- */}
      <section className="auction-stats">
        <div className="auction-stat">
          <span>경매 계좌 총자산</span>
          <strong>{krw(account?.total_value_krw)}</strong>
          <em className={retClass(account?.return_pct)}>{pct(account?.return_pct)}</em>
        </div>
        <div className="auction-stat">
          <span>원화 지갑</span>
          <strong>{krw(account?.cash_krw)}</strong>
          <em>{selectedOpen && currency === "KRW" && myDeposit ? `예치 중 ${krw(myDeposit)} 포함` : `시드 ${krw(account?.initial_cash_krw)}`}</em>
        </div>
        <div className="auction-stat">
          <span>달러 지갑</span>
          <strong>{usd(account?.cash_usd)}</strong>
          <em>≈ {krw(account?.cash_usd_krw)} · {fx ? `₩${Math.round(rate).toLocaleString("ko-KR")}/$` : "환율 확인 중"}</em>
        </div>
        <div className="auction-stat">
          <span>낙찰 주식 평가액</span>
          <strong>{krw(account?.stock_value_krw)}</strong>
          <em>{positions.length ? `${positions.length}종목 보유` : "아직 전리품이 없어요"}</em>
        </div>
        <div className="auction-stat">
          <span>내 경매 순위</span>
          <strong>{myRank ? `${MEDALS[myRank.rank - 1] || ""} ${myRank.rank}위` : "—"}</strong>
          <em>
            {ranking.length ? `참가 ${ranking.length}명` : "첫 참가자가 되어 보세요"}
            {data.online_count ? ` · 🟢 접속 ${data.online_count}명` : ""}
          </em>
        </div>
      </section>

      <div className="auction-grid">
        {/* ---------- 입찰 콘솔 ---------- */}
        <section className="auction-console">
          <div className="auction-card-head">
            <h3>🔨 입찰하기</h3>
            <span className="auction-card-sub">
              {selected ? `${flagOf(selected)} ${selected.name} · ${currency}` : "경매가 열리면 입찰할 수 있어요"}
            </span>
          </div>

          <div className="auction-picked">
            {selected ? (
              <>
                <span className={`auction-flag ${currency === "USD" ? "us" : "kr"}`}>
                  {flagOf(selected)} {currency === "USD" ? "미장" : "국장"}
                </span>
                <strong>{selected.name}</strong>
                <em>
                  {selected.shares}주 · 시작가 {money(currency, selected.start_price)} ·{" "}
                  {selectedOpen ? `최소 ${money(currency, floor)}` : selected.result === "sold" ? "낙찰 완료" : "마감"}
                </em>
              </>
            ) : (
              <strong>오늘 열린 품목이 없어요</strong>
            )}
          </div>

          <label className="auction-amount">
            <span>내 입찰가 ({currency === "USD" ? "달러" : "원"})</span>
            <input
              type="text"
              inputMode="decimal"
              value={amount}
              disabled={!selectedOpen}
              onChange={(event) => {
                const cleaned = event.target.value.replace(/[^0-9.]/g, "");
                setAmount(currency === "USD" ? cleaned.replace(/(\..*)\./g, "$1") : cleaned.replace(/\./g, ""));
              }}
              placeholder={floor ? String(floor) : "0"}
            />
            <em>
              최소 {money(currency, floor)} · 가용 {money(currency, available)}
              {selectedOpen && myDeposit ? ` (예치 ${money(currency, myDeposit)} 포함)` : ""}
            </em>
          </label>

          <div className="auction-quick">
            {(currency === "USD" ? [1, 5, 10, 20] : [1_000, 5_000, 10_000, 50_000]).map((delta) => (
              <button
                key={delta}
                type="button"
                disabled={!selectedOpen}
                onClick={() => setAmount(String(Math.floor(floor / step) * step + delta))}
              >
                +{currency === "USD" ? `$${delta}` : delta.toLocaleString("ko-KR")}
              </button>
            ))}
            <button type="button" disabled={!selectedOpen} onClick={() => setAmount(String(floor))}>
              최소가
            </button>
            <button
              type="button"
              disabled={!selectedOpen || available <= 0}
              onClick={() => setAmount(String(currency === "USD" ? Math.floor(available) : Math.floor(available)))}
            >
              전액
            </button>
          </div>

          <button
            type="button"
            className="auction-bid-btn"
            disabled={!selectedOpen || bidBusy}
            onClick={placeBid}
          >
            {bidBusy ? "입찰 중…" : `🔨 ${selected ? `${flagOf(selected)} ${selected.name}` : ""} 입찰하기`}
          </button>

          {selectedOpen && currency === "USD" && num(account?.cash_usd) < floor ? (
            <p className="auction-fine warn">
              달러가 모자라요 — 아래 💱 환전 카드에서 원화를 달러로 바꾸면 바로 입찰할 수 있어요.
            </p>
          ) : null}

          <p className="auction-fine">
            입찰하면 그 금액이 바로 예치되고, 더 높은 입찰이 들어오면 즉시 돌려받아요.
            {selected?.top_is_me ? " 지금 최고가는 나예요 — 더 올릴 때는 내 예치금까지 합쳐 계산해요." : ""}
          </p>

          <div className="auction-timeline-wrap">
            <div className="auction-card-head">
              <h3>📜 입찰 타임라인</h3>
              <span className="auction-card-sub">
                {selected ? `${flagOf(selected)} ${selected.name} · 최근 ${selected.bids?.length || 0}건` : "—"}
              </span>
            </div>
            {selected?.bids?.length ? (
              <ol className="auction-timeline">
                {selected.bids.map((bid, index) => (
                  <li key={`${bid.nickname}-${bid.created_at}-${index}`} className={bid.is_me ? "me" : ""}>
                    <span className="who">
                      {bid.status === "leading" || bid.status === "won" ? "👑 " : ""}
                      {bid.nickname}
                      {bid.is_me ? <em>나</em> : null}
                    </span>
                    <span className="how">{money(currency, bid.amount)}</span>
                    <span className="when">{timeAgo(bid.created_at)}</span>
                  </li>
                ))}
              </ol>
            ) : (
              <p className="auction-empty-line">아직 입찰이 없어요. 시작가로 첫 입찰을 노려 보세요!</p>
            )}
          </div>
        </section>

        {/* ---------- 오른쪽 칸: 환전 + 전리품 + 랭킹 ---------- */}
        <div className="auction-side">
          <section className="auction-fx">
            <div className="auction-card-head">
              <h3>💱 원화 ↔ 달러 환전</h3>
              <span className="auction-card-sub">
                {fx ? `1 USD = ₩${num(fx.rate).toLocaleString("ko-KR", { maximumFractionDigits: 2 })} · 스프레드 ${num(fx.spread_pct).toFixed(2)}%` : "환율 확인 중"}
              </span>
            </div>

            <div className="auction-fx-toggle">
              <button
                type="button"
                className={fxDirection === "KRW_TO_USD" ? "active" : ""}
                onClick={() => {
                  setFxDirection("KRW_TO_USD");
                  setFxAmount("");
                }}
              >
                🇰🇷 원화 → 🇺🇸 달러
              </button>
              <button
                type="button"
                className={fxDirection === "USD_TO_KRW" ? "active" : ""}
                onClick={() => {
                  setFxDirection("USD_TO_KRW");
                  setFxAmount("");
                }}
              >
                🇺🇸 달러 → 🇰🇷 원화
              </button>
            </div>

            <div className="auction-fx-balances">
              <span>보낼 수 있는 금액 <strong>{fxFromLabel}</strong></span>
              <span>받은 뒤 <strong>{fxToLabel}</strong></span>
            </div>

            <label className="auction-amount">
              <span>환전 금액 ({fxDirection === "KRW_TO_USD" ? "원" : "달러"})</span>
              <input
                type="text"
                inputMode="decimal"
                value={fxAmount}
                onChange={(event) => {
                  const cleaned = event.target.value.replace(/[^0-9.]/g, "");
                  setFxAmount(fxDirection === "KRW_TO_USD" ? cleaned.replace(/\./g, "") : cleaned.replace(/(\..*)\./g, "$1"));
                }}
                placeholder={fxDirection === "KRW_TO_USD" ? "100000" : "100"}
              />
            </label>

            <div className="auction-quick">
              {(fxDirection === "KRW_TO_USD" ? [100_000, 500_000, 1_000_000] : [10, 50, 100]).map((delta) => (
                <button key={delta} type="button" onClick={() => setFxAmount(String(delta))}>
                  {fxDirection === "KRW_TO_USD" ? krw(delta) : usd(delta)}
                </button>
              ))}
              <button
                type="button"
                onClick={() => setFxAmount(String(Math.floor(fxDirection === "KRW_TO_USD"
                  ? num(account?.cash_krw) / 1_000 * 1_000
                  : num(account?.cash_usd) * 100) / 100))}
              >
                전액
              </button>
            </div>

            <div className="auction-fx-preview">
              <span>적용 환율 <strong>₩{Math.round(rate).toLocaleString("ko-KR")}/$</strong></span>
              <span>수수료(0.05%) <strong>{fxDirection === "KRW_TO_USD" ? krw(fxFee) : usd(fxFee)}</strong></span>
              <span>
                예상 수령 <strong className="receive">{fxDirection === "KRW_TO_USD" ? usd(fxReceive) : krw(fxReceive)}</strong>
              </span>
            </div>

            <button type="button" className="auction-fx-btn" disabled={fxBusy} onClick={exchange}>
              {fxBusy ? "환전 중…" : "💱 환전하기"}
            </button>
            <p className="auction-fine">
              원화↔달러 환전은 모의투자 미국 계좌와 같은 스프레드(0.05%)를 써요. 환전한 달러는 미장
              품목 입찰에, 원화는 국장 품목 입찰에 바로 쓸 수 있어요.
            </p>

            {data?.exchanges?.length ? (
              <ul className="auction-fx-history">
                {data.exchanges.slice(0, 4).map((row) => (
                  <li key={row.id}>
                    <span>{row.from_currency === "USD" ? usd(row.amount_from) : krw(row.amount_from)}</span>
                    <em>→</em>
                    <strong>{row.to_currency === "USD" ? usd(row.amount_to) : krw(row.amount_to)}</strong>
                    <small>{timeAgo(row.created_at)}</small>
                  </li>
                ))}
              </ul>
            ) : null}
          </section>

          <section className="auction-loot-wrap">
            <div className="auction-card-head">
              <h3>🎒 내 전리품</h3>
              <span className="auction-card-sub">실제 현재가 기준 · 미장은 환율 환산</span>
            </div>
            {positions.length ? (
              <div className="auction-loot">
                {positions.map((position) => {
                  const posCurrency = currencyOf(position);
                  return (
                    <article key={position.ticker} className="auction-loot-card">
                      <div className="loot-top">
                        <div>
                          <strong>
                            <span className={`auction-flag small ${posCurrency === "USD" ? "us" : "kr"}`}>{flagOf(position)}</span>
                            {position.name || position.ticker}
                          </strong>
                          <span>
                            {position.ticker} · {position.shares}주 · {posCurrency}
                          </span>
                        </div>
                        <span className={`ret ${retClass(position.pnl_pct)}`}>{pct(position.pnl_pct)}</span>
                      </div>
                      <div className="loot-rows">
                        <span>평단 {money(posCurrency, position.avg_price)}</span>
                        <span>현재가 {money(posCurrency, position.price)}</span>
                      </div>
                      <div className="loot-value">
                        <strong>{posCurrency === "USD" ? usd(position.market_value) : krw(position.market_value)}</strong>
                        <em className={retClass(position.pnl)}>{money(posCurrency, position.pnl)}</em>
                      </div>
                      {posCurrency === "USD" ? (
                        <div className="loot-rows krw-equivalent">
                          <span>원화 환산 {krw(position.market_value_krw)}</span>
                          <span className={retClass(position.pnl_krw)}>{krw(position.pnl_krw)}</span>
                        </div>
                      ) : null}
                      <button
                        type="button"
                        className="auction-sell-btn"
                        disabled={sellBusy === position.ticker}
                        onClick={() => sell(position)}
                      >
                        {sellBusy === position.ticker ? "매도 중…" : `💰 매도 (${posCurrency === "USD" ? "달러로 입금" : "원화로 입금"})`}
                      </button>
                    </article>
                  );
                })}
              </div>
            ) : (
              <p className="auction-empty-line">
                아직 낙찰받은 주식이 없어요. 경매에서 이기면 이곳에 전리품이 쌓입니다.
              </p>
            )}

            {data?.trades?.length ? (
              <div className="auction-trades">
                <div className="auction-card-head">
                  <h3>🧾 경매 거래 기록</h3>
                  <span className="auction-card-sub">낙찰·매도</span>
                </div>
                <div className="table-scroll">
                  <table className="score-table auction-trade-table">
                    <thead>
                      <tr>
                        <th>구분</th>
                        <th>종목</th>
                        <th>수량</th>
                        <th>단가</th>
                        <th>금액</th>
                        <th>실현손익</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.trades.slice(0, 10).map((trade) => (
                        <tr key={trade.id}>
                          <td>{trade.side === "buy" ? "🔨 낙찰" : "💰 매도"}</td>
                          <td>{trade.name || trade.ticker}</td>
                          <td>{trade.shares}주</td>
                          <td>{money(currencyOf(trade), trade.price)}</td>
                          <td>{money(currencyOf(trade), trade.amount)}</td>
                          <td className={retClass(trade.realized_pnl)}>
                            {trade.realized_pnl === null || trade.realized_pnl === undefined
                              ? "—"
                              : money(currencyOf(trade), trade.realized_pnl)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            ) : null}
          </section>

          {/* ---------- 랭킹 ---------- */}
          <section className="auction-rank">
            <div className="auction-card-head">
              <h3>🏆 경매 랭킹</h3>
              <span className="auction-card-sub">총자산 = 원화 + 달러×환율 + 보유 실제 평가액</span>
            </div>
            {ranking.length ? (
              <div className="table-scroll">
                <table className="score-table auction-rank-table">
                  <thead>
                    <tr>
                      <th>순위</th>
                      <th>닉네임</th>
                      <th>총자산</th>
                      <th>수익률</th>
                      <th>원화</th>
                      <th>달러</th>
                      <th>보유</th>
                    </tr>
                  </thead>
                  <tbody>
                    {ranking.map((row) => (
                      <tr key={row.user_id} className={row.is_me ? "me" : ""}>
                        <td className="rank-cell">{MEDALS[row.rank - 1] || `${row.rank}위`}</td>
                        <td>
                          <OnlineDot online={row.is_online} />
                          {row.nickname}
                          {row.is_me ? <span className="mini-tag">나</span> : null}
                        </td>
                        <td>{krw(row.total_value_krw)}</td>
                        <td className={retClass(row.return_pct)}>{pct(row.return_pct)}</td>
                        <td>{krw(row.cash_krw)}</td>
                        <td>{usd(row.cash_usd)}</td>
                        <td>{row.held_count ? `${row.held_count}종목` : "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="auction-empty-line">랭킹은 경매장에 들어온 사람부터 차례로 쌓여요.</p>
            )}
          </section>
        </div>
      </div>

      {/* ---------- 관리자 설정 ---------- */}
      {data?.admin ? (
        <section className="auction-admin">
          <div className="auction-card-head">
            <h3>⚙️ 경매 관리자 설정</h3>
            <span className="auction-card-sub">관리자 계정에만 보여요 · 진행 중 {data.admin.open_rounds ?? liveRounds.length}/{data.admin.daily_slots || 3}</span>
          </div>
          <div className="auction-admin-grid">
            <label>
              <span>오픈 시각 (KST)</span>
              <input
                type="time"
                value={times.open_time}
                onChange={(event) => setTimes({ ...times, open_time: event.target.value })}
              />
            </label>
            <label>
              <span>마감 시각 (KST)</span>
              <input
                type="time"
                value={times.close_time}
                onChange={(event) => setTimes({ ...times, close_time: event.target.value })}
              />
            </label>
            <button
              type="button"
              className="ghost"
              disabled={Boolean(adminBusy)}
              onClick={() =>
                adminAction(
                  "/api/auction/admin/settings",
                  times,
                  `⚙️ 경매 시간을 ${times.open_time} ~ ${times.close_time}로 저장했어요`
                )
              }
            >
              {adminBusy === "/api/auction/admin/settings" ? "저장 중…" : "저장"}
            </button>
          </div>
          <div className="auction-admin-actions">
            <button
              type="button"
              className="run-btn"
              disabled={Boolean(adminBusy)}
              onClick={() =>
                adminAction(
                  "/api/auction/admin/open",
                  {},
                  (payload) => `🔨 ${payload?.rounds?.length ?? 3}개 경매를 열었어요`
                )
              }
            >
              {adminBusy === "/api/auction/admin/open" ? "여는 중…" : "🔨 지금 경매 3개 열기"}
            </button>
            <button
              type="button"
              className="ghost danger"
              disabled={Boolean(adminBusy) || !liveRounds.length}
              onClick={() => {
                if (!window.confirm("진행 중인 경매를 전부 마감하고 최고가 입찰자를 낙찰 처리할까요?")) return;
                adminAction(
                  "/api/auction/admin/close",
                  { all: true },
                  (payload) => `🔔 ${payload?.results?.length ?? 1}개 경매를 마감했어요`
                );
              }}
            >
              {adminBusy === "/api/auction/admin/close" ? "마감 중…" : "⏱️ 진행 중 전체 즉시 마감"}
            </button>
            <button
              type="button"
              className="ghost"
              disabled={loading}
              onClick={() => load({ fresh: true, silent: true })}
            >
              🔄 새로고침
            </button>
            <button
              type="button"
              className="ghost danger reset"
              disabled={Boolean(adminBusy)}
              onClick={resetGame}
            >
              {adminBusy === "/api/auction/admin/reset" ? "초기화 중…" : "🗑️ 경매 게임 전체 초기화"}
            </button>
          </div>
          {liveRounds.length ? (
            <div className="auction-admin-rounds">
              <span>개별 마감</span>
              {liveRounds.map((round) => (
                <button
                  key={round.id}
                  type="button"
                  className="ghost"
                  disabled={Boolean(adminBusy)}
                  onClick={() => {
                    if (!window.confirm(`${round.name}(${flagOf(round)}) 경매를 지금 마감할까요?`)) return;
                    adminAction(
                      "/api/auction/admin/close",
                      { round_id: round.id },
                      `⏱️ ${round.name} 경매를 마감했어요`
                    );
                  }}
                >
                  {flagOf(round)} {round.name} 마감
                </button>
              ))}
            </div>
          ) : null}
          <p className="auction-fine">
            시간을 바꾸면 진행 중인 경매의 마감 시각도 함께 바뀝니다. 서버가 매일 {openTime}에 3개를
            자동으로 열고 {closeTime}에 자동으로 마감해요(재시작돼도 놓친 오픈·마감을 복구합니다).
            전체 초기화는 경매 계좌·출품·입찰·보유·거래·환전만 지우고 모의투자 계좌와 계정, 오픈·마감
            시각 설정은 그대로 둡니다.
          </p>
        </section>
      ) : null}

      <p className="auction-disclaimer">
        경매 게임은 모의투자(미국·한국 계좌)와 완전히 분리된 별도 계좌(원화 시드 100만 원 · 달러 $0)로
        돌아갑니다. 현금·보유주식·거래내역·랭킹이 서로 섞이지 않고, 실제 돈도 오가지 않습니다. 낙찰
        주식의 평가는 실제 현재가를 따르지만, 경매 시작가·낙찰가는 프로그램이 정한 가상 가격입니다.
      </p>
    </div>
  );
}
