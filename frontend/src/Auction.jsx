import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { API_BASE, apiError, authHeaders } from "./session";

// 🔨 경매 게임 — 기존 모의투자(미국/한국 계좌)와 **완전히 별개**인 경매 전용 계좌(시드 100만 원)만 다룬다.
// 서버는 `GET /api/auction/state`로 내 계좌·현재 라운드·입찰 내역·경매 랭킹·시간표를 한 번에 준다.
const POLL_MS = 10_000;

const won = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  return `₩${Math.round(Number(value)).toLocaleString("ko-KR")}`;
};

const pct = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  const number = Number(value);
  return `${number > 0 ? "+" : ""}${number.toFixed(2)}%`;
};

const retClass = (value) => {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "flat";
  return Number(value) > 0 ? "up" : Number(value) < 0 ? "down" : "flat";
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
 * 🔨 경매 게임 화면.
 *
 * - 라이브 무대 카드: 출품작(종목·수량·시작가)과 현재 최고가, 👑 최고가 입찰자, 마감 카운트다운
 * - 입찰 콘솔: 가용 현금, 빠른 호가(+1,000 ~ +50,000), 🔨 입찰하기, 최근 입찰 타임라인
 * - 내 전리품(경매 보유주식): 실제 국장 현재가 대비 수익률 배지 + 💰 매도
 * - 경매 랭킹(🥇🥈🥉)과 (관리자만) ⚙️ 경매 관리자 설정
 */
export default function AuctionView({ session, onUnauthorized }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [amount, setAmount] = useState("");
  const [bidBusy, setBidBusy] = useState(false);
  const [sellBusy, setSellBusy] = useState("");
  const [adminBusy, setAdminBusy] = useState("");
  const [times, setTimes] = useState({ open_time: "", close_time: "" });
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

  const round = data?.round || null;
  const account = data?.account || null;
  const schedule = data?.schedule || null;
  const positions = data?.positions || [];
  const ranking = data?.leaderboard?.rows || [];
  const myRank = ranking.find((row) => row.is_me) || null;

  // 서버의 `seconds_left`를 받은 시점부터 로컬에서 줄여 그린다(클라이언트·서버 시계 차이 보정).
  const secondsLeft = round?.status === "open"
    ? Math.max(0, Number(round.seconds_left || 0) - Math.round((now - fetchedAt.current) / 1000))
    : 0;

  // 예치 중인 내 금액 — 내가 최고가면 그만큼은 이미 빠져 있으니 '가용 현금'에 되살려 보여 준다.
  const myDeposit = round?.top_is_me && round?.status === "open" ? Number(round.top_price_krw || 0) : 0;
  const available = Number(account?.cash_krw || 0) + myDeposit;
  const floor = round?.status === "open"
    ? Number(round.min_next_bid_krw || round.start_price_krw || 0)
    : 0;
  const step = Number(schedule?.min_bid_step_krw || 1_000);

  useEffect(() => {
    // 입찰 입력칸은 항상 '지금 넣으면 통하는 최소 금액'에서 시작한다(이미 더 높게 적었으면 그대로).
    if (!round) return;
    const input = Number(amount.replace(/[^0-9]/g, "")) || 0;
    if (!input || input < floor) setAmount(String(floor || ""));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [round?.id, round?.min_next_bid_krw, round?.start_price_krw, round?.status]);

  const flash = (message) => {
    setNotice(message);
    setError("");
  };

  const placeBid = async (value) => {
    if (!round || round.status !== "open" || bidBusy) return;
    const parsed = Number(String(value).replace(/[^0-9]/g, ""));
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
        body: JSON.stringify({ round_id: round.id, amount_krw: parsed }),
      });
      if (res.status === 401) {
        onUnauthorized?.();
        return;
      }
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "입찰하지 못했어요"));
      flash(`🔨 ${won(parsed)}으로 입찰했어요! 지금 내가 최고가예요.`);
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
    if (!window.confirm(`${label} ${position.shares}주를 지금 실제 국장 현재가로 매도할까요?`)) return;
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
      flash(`💰 ${label} ${body.trade?.shares || position.shares}주를 ${won(body.proceeds_krw)}에 팔았어요`);
      await load({ silent: true, fresh: true });
    } catch (err) {
      setError(err.message || "매도하지 못했어요");
    } finally {
      setSellBusy("");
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
      flash(successText);
      await load({ silent: true, fresh: true });
    } catch (err) {
      setError(err.message || "처리하지 못했어요");
    } finally {
      setAdminBusy("");
    }
  };

  const openTime = schedule?.open_time || data?.admin?.open_time || "09:00";
  const closeTime = schedule?.close_time || data?.admin?.close_time || "18:00";
  const minutesLeft = Math.floor(secondsLeft / 60);

  // 첫 응답 전에는 빈 화면 대신 '불러오는 중'을 보여 준다 — '대기 중/—'로 오해하지 않게.
  if (!data) {
    return (
      <div className="auction-view">
        <section className="auction-hero is-booting">
          <div className="auction-kicker">🔨 KOSPI AUCTION HOUSE</div>
          <h2>경매장을 불러오는 중…</h2>
          <p>
            오늘의 출품작과 내 경매 계좌를 가져오고 있어요. 서버가 잠들어 있었다면 10초 안팎
            걸릴 수 있어요.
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
      <section className={`auction-hero ${round?.status === "open" ? "is-live" : ""}`}>
        <div className="auction-hero-top">
          <div>
            <div className="auction-kicker">🔨 KOSPI AUCTION HOUSE · 모의투자와 별개 계좌</div>
            <h2>오늘의 경매장</h2>
            <p>
              매일 국장 1종목을 프로그램이 임의 가격으로 올려요. 경매가는 실제 주가와 상관없고,
              낙찰 뒤 보유 주식에서 실제 국장 현재가를 확인합니다.
            </p>
          </div>
          <div className="auction-hero-right">
            <StatusBadge round={round} />
            {round?.status === "open" ? (
              <div className="auction-countdown">
                <span>마감까지</span>
                <strong>{clock(secondsLeft)}</strong>
                <em>{minutesLeft >= 60 ? `${Math.floor(minutesLeft / 60)}시간 ${minutesLeft % 60}분 남음` : `${minutesLeft}분 남음`}</em>
              </div>
            ) : (
              <div className="auction-countdown idle">
                <span>다음 경매</span>
                <strong>{schedule ? hhmm(schedule.next_open_at) : "—"}</strong>
                <em>{openTime} ~ {closeTime} KST</em>
              </div>
            )}
          </div>
        </div>

        <div className="auction-stage">
          <div className="auction-lot">
            <div className="auction-lot-head">
              <span className="auction-tag">오늘의 출품작</span>
              <span className="auction-lot-meta">{round ? round.trade_date : "—"}</span>
            </div>
            {round ? (
              <>
                <div className="auction-lot-name">
                  {round.name}
                  <small>{round.ticker}</small>
                </div>
                <div className="auction-lot-chips">
                  <span className="chip">📦 {round.shares}주 묶음</span>
                  <span className="chip">🏁 시작가 {won(round.start_price_krw)}</span>
                  <span className="chip">🔔 입찰 {round.bid_count}건</span>
                </div>
                <div className="auction-progress" title="경매 진행률">
                  <i style={{ width: `${Math.min(100, Math.max(0, Number(round.elapsed_pct || 0)))}%` }} />
                </div>
                <p className="auction-lot-note">
                  {round.status === "open"
                    ? `다음 입찰 최소 금액 ${won(round.min_next_bid_krw)} · 1,000원 단위`
                    : round.result === "sold"
                      ? `낙찰가 ${won(round.winning_bid_krw)} · ${round.winner_nickname || "낙찰자"}`
                      : "입찰자가 없어 유찰됐어요."}
                </p>
              </>
            ) : (
              <div className="auction-lot-empty">
                <strong>아직 열린 경매가 없어요</strong>
                <span>오늘 {openTime}에 새 출품작이 올라옵니다. {closeTime}에 마감해요.</span>
              </div>
            )}
          </div>

          <div className="auction-top">
            <span className="auction-tag amber">현재 최고가</span>
            <strong className={`auction-top-price ${round?.top_price_krw ? "" : "empty"}`}>
              {round?.top_price_krw ? won(round.top_price_krw) : round ? won(round.start_price_krw) : "—"}
            </strong>
            <LeaderBadge round={round} />
            {round?.my_bid_krw ? (
              <span className="auction-my-bid">
                내 입찰 {won(round.my_bid_krw)}
                <em className={round.my_bid_status === "leading" ? "up" : "flat"}>
                  {round.my_bid_status === "leading" ? "최고가" : round.my_bid_status === "won" ? "낙찰" : "밀림"}
                </em>
              </span>
            ) : null}
          </div>
        </div>
      </section>

      {error && <div className="auction-banner error">⚠️ {error}</div>}
      {notice && <div className="auction-banner ok">{notice}</div>}

      {/* ---------- 내 계좌 요약 ---------- */}
      <section className="auction-stats">
        <div className="auction-stat">
          <span>경매 계좌 총자산</span>
          <strong>{won(account?.total_value_krw)}</strong>
          <em className={retClass(account?.return_pct)}>{pct(account?.return_pct)}</em>
        </div>
        <div className="auction-stat">
          <span>가용 현금</span>
          <strong>{won(available)}</strong>
          <em>{myDeposit ? `예치 중 ${won(myDeposit)} 포함` : `시드 ${won(account?.initial_cash_krw)}`}</em>
        </div>
        <div className="auction-stat">
          <span>낙찰 주식 평가액</span>
          <strong>{won(account?.stock_value_krw)}</strong>
          <em>{positions.length ? `${positions.length}종목 보유` : "아직 전리품이 없어요"}</em>
        </div>
        <div className="auction-stat">
          <span>내 경매 순위</span>
          <strong>{myRank ? `${MEDALS[myRank.rank - 1] || ""} ${myRank.rank}위` : "—"}</strong>
          <em>{ranking.length ? `참가 ${ranking.length}명` : "첫 참가자가 되어 보세요"}</em>
        </div>
      </section>

      <div className="auction-grid">
        {/* ---------- 입찰 콘솔 ---------- */}
        <section className="auction-console">
          <div className="auction-card-head">
            <h3>🔨 입찰하기</h3>
            <span className="auction-card-sub">{round?.status === "open" ? "지금 바로 참전" : "경매가 열리면 입찰할 수 있어요"}</span>
          </div>
          <label className="auction-amount">
            <span>내 입찰가 (원)</span>
            <input
              type="text"
              inputMode="numeric"
              value={amount}
              disabled={round?.status !== "open"}
              onChange={(event) => setAmount(event.target.value.replace(/[^0-9]/g, ""))}
              placeholder={floor ? String(floor) : "0"}
            />
            <em>
              최소 {won(floor)} · 가용 {won(available)}
            </em>
          </label>

          <div className="auction-quick">
            {[1_000, 5_000, 10_000, 50_000].map((delta) => (
              <button
                key={delta}
                type="button"
                disabled={round?.status !== "open"}
                onClick={() => setAmount(String(Math.floor(floor / step) * step + delta))}
              >
                +{delta.toLocaleString("ko-KR")}
              </button>
            ))}
            <button type="button" disabled={round?.status !== "open"} onClick={() => setAmount(String(floor))}>
              최소가
            </button>
            <button
              type="button"
              disabled={round?.status !== "open" || available <= 0}
              onClick={() => setAmount(String(Math.floor(available)))}
            >
              전액
            </button>
          </div>

          <button
            type="button"
            className="auction-bid-btn"
            disabled={round?.status !== "open" || bidBusy}
            onClick={() => placeBid(amount)}
          >
            {bidBusy ? "입찰 중…" : "🔨 입찰하기"}
          </button>
          <p className="auction-fine">
            입찰하면 그 금액이 바로 예치되고, 더 높은 입찰이 들어오면 즉시 돌려받아요.
            {round?.top_is_me ? " 지금 최고가는 나예요 — 더 올릴 때는 내 예치금까지 합쳐 계산해요." : ""}
          </p>

          <div className="auction-timeline-wrap">
            <div className="auction-card-head">
              <h3>📜 입찰 타임라인</h3>
              <span className="auction-card-sub">최근 {round?.bids?.length || 0}건</span>
            </div>
            {round?.bids?.length ? (
              <ol className="auction-timeline">
                {round.bids.map((bid, index) => (
                  <li key={`${bid.nickname}-${bid.created_at}-${index}`} className={bid.is_me ? "me" : ""}>
                    <span className="who">
                      {bid.status === "leading" || bid.status === "won" ? "👑 " : ""}
                      {bid.nickname}
                      {bid.is_me ? <em>나</em> : null}
                    </span>
                    <span className="how">{won(bid.amount_krw)}</span>
                    <span className="when">{timeAgo(bid.created_at)}</span>
                  </li>
                ))}
              </ol>
            ) : (
              <p className="auction-empty-line">아직 입찰이 없어요. 시작가로 첫 입찰을 노려 보세요!</p>
            )}
          </div>
        </section>

        {/* ---------- 오른쪽 칸: 전리품 + 랭킹 ---------- */}
        <div className="auction-side">
        <section className="auction-loot-wrap">
          <div className="auction-card-head">
            <h3>🎒 내 전리품</h3>
            <span className="auction-card-sub">실제 국장 현재가 기준 수익률</span>
          </div>
          {positions.length ? (
            <div className="auction-loot">
              {positions.map((position) => (
                <article key={position.ticker} className="auction-loot-card">
                  <div className="loot-top">
                    <div>
                      <strong>{position.name || position.ticker}</strong>
                      <span>
                        {position.ticker} · {position.shares}주
                      </span>
                    </div>
                    <span className={`ret ${retClass(position.pnl_pct)}`}>{pct(position.pnl_pct)}</span>
                  </div>
                  <div className="loot-rows">
                    <span>평단 {won(position.avg_price_krw)}</span>
                    <span>현재가 {won(position.price_krw)}</span>
                  </div>
                  <div className="loot-value">
                    <strong>{won(position.market_value_krw)}</strong>
                    <em className={retClass(position.pnl_krw)}>{won(position.pnl_krw)}</em>
                  </div>
                  <button
                    type="button"
                    className="auction-sell-btn"
                    disabled={sellBusy === position.ticker}
                    onClick={() => sell(position)}
                  >
                    {sellBusy === position.ticker ? "매도 중…" : "💰 매도"}
                  </button>
                </article>
              ))}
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
                        <td>{won(trade.price_krw)}</td>
                        <td>{won(trade.amount_krw)}</td>
                        <td className={retClass(trade.realized_pnl_krw)}>
                          {trade.realized_pnl_krw === null || trade.realized_pnl_krw === undefined
                            ? "—"
                            : won(trade.realized_pnl_krw)}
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
          <span className="auction-card-sub">총자산 = 현금 + 낙찰 주식 실제 평가액</span>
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
                  <th>현금</th>
                  <th>보유</th>
                </tr>
              </thead>
              <tbody>
                {ranking.map((row) => (
                  <tr key={row.user_id} className={row.is_me ? "me" : ""}>
                    <td className="rank-cell">{MEDALS[row.rank - 1] || `${row.rank}위`}</td>
                    <td>
                      {row.nickname}
                      {row.is_me ? <span className="mini-tag">나</span> : null}
                    </td>
                    <td>{won(row.total_value_krw)}</td>
                    <td className={retClass(row.return_pct)}>{pct(row.return_pct)}</td>
                    <td>{won(row.cash_krw)}</td>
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
            <span className="auction-card-sub">관리자 계정에만 보여요</span>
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
              onClick={() => adminAction("/api/auction/admin/open", {}, "🔨 새 경매를 열었어요")}
            >
              {adminBusy === "/api/auction/admin/open" ? "여는 중…" : "🔨 지금 새 경매 열기"}
            </button>
            <button
              type="button"
              className="ghost danger"
              disabled={Boolean(adminBusy) || round?.status !== "open"}
              onClick={() => {
                if (!window.confirm("지금 경매를 마감하고 최고가 입찰자를 낙찰 처리할까요?")) return;
                adminAction("/api/auction/admin/close", {}, "🔔 경매를 마감하고 낙찰 처리했어요");
              }}
            >
              {adminBusy === "/api/auction/admin/close" ? "마감 중…" : "⏱️ 현재 경매 즉시 마감"}
            </button>
            <button
              type="button"
              className="ghost"
              disabled={loading}
              onClick={() => load({ fresh: true, silent: true })}
            >
              🔄 새로고침
            </button>
          </div>
          <p className="auction-fine">
            시간을 바꾸면 진행 중인 경매의 마감 시각도 함께 바뀝니다. 서버가 매일 {openTime}에 자동으로
            열고 {closeTime}에 자동으로 마감해요(서버가 재시작돼도 놓친 오픈·마감을 복구합니다).
          </p>
        </section>
      ) : null}

      <p className="auction-disclaimer">
        경매 게임은 모의투자(미국·한국 계좌)와 완전히 분리된 별도 계좌(시드 100만 원)로 돌아갑니다.
        현금·보유주식·거래내역·랭킹이 서로 섞이지 않고, 실제 돈도 오가지 않습니다. 낙찰 주식의 평가는
        실제 국장 현재가를 따르지만 경매 시작가·낙찰가는 프로그램이 정한 가상 가격입니다.
      </p>
    </div>
  );
}
