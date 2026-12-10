import { useCallback, useEffect, useState } from "react";
import { API_BASE, apiError, authHeaders } from "./session";
import { OnlineDot } from "./OnlineBadge";
import { timeAgo } from "./relativeTime";

// 🛠️ 관리자 전용 페이지 — 모든 유저의 두 계좌를 한 화면에서 보고 시드를 지급·고정한다.
//   일반 유저에게는 탭 자체가 보이지 않고, 서버도 관리자 토큰이 없으면 403을 준다.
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

const kstDateTime = (iso) => {
  if (!iso) return "-";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return String(iso);
  const kst = new Date(date.getTime() + 9 * 60 * 60 * 1000);
  const pad = (value) => String(value).padStart(2, "0");
  return `${pad(kst.getUTCMonth() + 1)}-${pad(kst.getUTCDate())} ${pad(kst.getUTCHours())}:${pad(kst.getUTCMinutes())}`;
};

const MARKETS = [
  { code: "US", label: "🇺🇸 미국" },
  { code: "KR", label: "🇰🇷 한국" },
];

const onlyDigits = (value) => String(value || "").replace(/[^0-9]/g, "");

function MoneyInput({ value, onChange, placeholder = "100000" }) {
  return (
    <div className="admin-money">
      <input
        inputMode="numeric"
        value={value}
        onChange={(event) => onChange(onlyDigits(event.target.value))}
        placeholder={placeholder}
      />
      <span>{won(value || 0)}</span>
    </div>
  );
}

// 월 자동 시드 입력 — 계좌 카드 안에서 금액·지급일을 고치고 [적용]으로 저장한다.
function AutoGrantForm({ account, busy, onSave }) {
  const [amount, setAmount] = useState(
    String(Math.round(Number(account.auto_grant_krw) || 200000))
  );
  const [day, setDay] = useState(String(Number(account.auto_grant_day) || 1));
  const [enabled, setEnabled] = useState(Boolean(account.auto_grant_enabled));
  const savedAmount = Math.round(Number(account.auto_grant_krw) || 0);
  const savedDay = Number(account.auto_grant_day) || 1;
  const dirty =
    enabled !== Boolean(account.auto_grant_enabled) ||
    Number(amount || 0) !== savedAmount ||
    Number(day || 1) !== savedDay;
  return (
    <div className="admin-autogrant">
      <label className="admin-flag">
        <input
          type="checkbox"
          checked={enabled}
          disabled={busy}
          onChange={(event) => setEnabled(event.target.checked)}
        />
        <span>월 자동 시드</span>
      </label>
      <div className="admin-autogrant-fields">
        <input
          inputMode="numeric"
          value={amount}
          disabled={busy}
          onChange={(event) => setAmount(onlyDigits(event.target.value))}
          placeholder="200000"
        />
        <span>원 · 매월</span>
        <select value={day} disabled={busy} onChange={(event) => setDay(event.target.value)}>
          {Array.from({ length: 28 }, (_, index) => index + 1).map((value) => (
            <option key={value} value={String(value)}>
              {value}일
            </option>
          ))}
        </select>
        <button
          type="button"
          className="ghost"
          disabled={busy || !dirty}
          onClick={() =>
            onSave({
              auto_grant_enabled: enabled,
              auto_grant_krw: Number(amount || 0),
              auto_grant_day: Number(day || 1),
            })
          }
        >
          적용
        </button>
      </div>
      <p className="admin-account-sub">
        {account.auto_grant_enabled
          ? `매월 ${day}일 ${won(account.auto_grant_krw)} 자동 지급${
              account.last_auto_grant_ym ? ` · 마지막 ${account.last_auto_grant_ym}` : ""
            }`
          : "꺼짐 — 켜면 매달 정한 날 현금과 기준 시드가 같은 금액만큼 늘어납니다."}
      </p>
    </div>
  );
}

// 한 계좌 카드 — 총자산·현금·기준 시드·AI 모드와 [지급]·[시드 고정] 버튼 + v2.23 설정.
function AccountCard({ account, label, market, onGrant, onSeed, onSettings, busy }) {
  if (!account) {
    return <div className="admin-account empty">{label} 계좌 없음</div>;
  }
  return (
    <div className="admin-account">
      <div className="admin-account-head">
        <b>{label}</b>
        <span className="mini-tag">{account.auto_mode_label || account.auto_mode || "-"}</span>
      </div>
      <dl>
        <div>
          <dt>총자산</dt>
          <dd>{won(account.total_value_krw)}</dd>
        </div>
        <div>
          <dt>수익률</dt>
          <dd className={retClass(account.total_return_pct)}>{pct(account.total_return_pct)}</dd>
        </div>
        <div>
          <dt>현금</dt>
          <dd>{won(account.cash_krw)}</dd>
        </div>
        <div>
          <dt>기준 시드</dt>
          <dd>{won(account.initial_cash_krw)}</dd>
        </div>
      </dl>
      <p className="admin-account-sub">
        {account.strategy_label || account.strategy || "-"} · 보유 {account.positions_count ?? 0}종목
        {account.has_custom_prompt && " · 맞춤 전략"}
        {(account.has_buy_prompt || account.has_sell_prompt) && " · 규칙"}
        {account.last_run_date ? ` · 마지막 실행 ${account.last_run_date}` : ""}
      </p>
      <div className="admin-account-actions">
        <button type="button" className="ghost" onClick={() => onGrant(account)} disabled={busy}>
          + 시드 지급
        </button>
        <button type="button" className="ghost" onClick={() => onSeed(account)} disabled={busy}>
          시드 고정
        </button>
      </div>
      {market === "KR" && (
        <label className="admin-flag admin-flag-wide">
          <input
            type="checkbox"
            checked={Boolean(account.allow_min_one_share)}
            disabled={busy}
            onChange={(event) => onSettings({ allow_min_one_share: event.target.checked })}
          />
          <span>
            소액 1주 보정
            <em>
              배정액이 1주 값보다 작아도 현금이 충분하고 1주가 총자산의 50% 이하면 1주를 삽니다.
            </em>
          </span>
        </label>
      )}
      <label className="admin-flag admin-flag-wide">
        <input
          type="checkbox"
          checked={Boolean(account.allow_trade_edit)}
          disabled={busy}
          onChange={(event) => onSettings({ allow_trade_edit: event.target.checked })}
        />
        <span>
          실제 체결가 수정 허용
          <em>
            켜면 이 계좌의 매수 체결 단가를 모의투자 화면에서 고칠 수 있습니다(현금·평단도 함께 다시
            계산).
          </em>
        </span>
      </label>
      <AutoGrantForm
        key={`autogrant-${account.account_id}-${account.auto_grant_krw}-${account.auto_grant_day}-${account.auto_grant_enabled}`}
        account={account}
        busy={busy}
        onSave={onSettings}
      />
    </div>
  );
}

// 시드 지급/고정 다이얼로그 — 지급은 현금과 기준 원금을 함께 올리고, 고정은 초기화 여부를 고른다.
function SeedDialog({ target, mode, busy, error, onSubmitGrant, onSubmitSeed, onClose }) {
  const [amount, setAmount] = useState(
    mode === "seed" ? String(Math.round(target?.initial_cash_krw ?? 1_000_000)) : "100000"
  );
  const [memo, setMemo] = useState("");
  const [reset, setReset] = useState(false);
  const isSeed = mode === "seed";
  return (
    <div className="paper-modal-backdrop" role="presentation" onClick={busy ? undefined : onClose}>
      <form
        className="paper-modal admin-modal"
        role="dialog"
        aria-modal="true"
        onClick={(event) => event.stopPropagation()}
        onSubmit={(event) => {
          event.preventDefault();
          const value = Number(amount || 0);
          if (!value) return;
          if (isSeed) onSubmitSeed({ seedKrw: value, reset });
          else onSubmitGrant({ amountKrw: value, memo });
        }}
      >
        <div className="paper-modal-head">
          <div>
            <h3>
              {isSeed ? "🎯 시드 고정" : "💰 시드 지급"} · {target.label}
            </h3>
            <p>
              {target.nickname}님의 {target.label} 계좌 · 지금 기준 시드 {won(target.initial_cash_krw)}
            </p>
          </div>
          <button type="button" className="ghost" onClick={onClose} disabled={busy}>
            닫기
          </button>
        </div>
        <div className="paper-form">
          <label className="admin-field-wide">
            {isSeed ? "새 시작 시드 (원)" : "지급할 금액 (원)"}
            <MoneyInput value={amount} onChange={setAmount} />
            <em>
              {isSeed
                ? "이 금액이 이 계좌의 기준 원금이 됩니다. 10만 원 ~ 10억 원."
                : "현금과 기준 원금을 함께 올려 수익률이 부풀지 않습니다. 1천 원 ~ 10억 원."}
            </em>
          </label>
          {!isSeed && (
            <label>
              메모 (선택)
              <input
                value={memo}
                maxLength={200}
                onChange={(event) => setMemo(event.target.value)}
                placeholder="예: 11월 이벤트 보너스"
              />
            </label>
          )}
          {isSeed && (
            <label className="admin-check">
              <input
                type="checkbox"
                checked={reset}
                onChange={(event) => setReset(event.target.checked)}
              />
              이 계좌를 초기화하고 새 시드로 다시 시작 (보유·체결 삭제)
            </label>
          )}
        </div>
        {error && <div className="error">⚠️ {error}</div>}
        <div className="paper-form-actions">
          <button type="submit" className="run-btn" disabled={busy || !Number(amount || 0)}>
            {busy ? "적용 중..." : isSeed ? "시드 고정" : "지급"}
          </button>
        </div>
      </form>
    </div>
  );
}

// PIN 초기화 — 관리자가 새 4자리를 정하면 그 지인은 그 PIN으로 로그인한다.
function AdminPinDialog({ target, busy, error, onSubmit, onClose }) {
  const [newPin, setNewPin] = useState("");
  const [confirmPin, setConfirmPin] = useState("");
  const [localError, setLocalError] = useState("");
  return (
    <div className="paper-modal-backdrop" role="presentation" onClick={busy ? undefined : onClose}>
      <form
        className="paper-modal admin-modal"
        role="dialog"
        aria-modal="true"
        onClick={(event) => event.stopPropagation()}
        onSubmit={(event) => {
          event.preventDefault();
          if (!/^\d{4}$/.test(newPin)) {
            setLocalError("새 PIN은 4자리 숫자입니다.");
            return;
          }
          if (newPin !== confirmPin) {
            setLocalError("새 PIN과 확인 값이 다릅니다.");
            return;
          }
          setLocalError("");
          onSubmit(newPin);
        }}
      >
        <div className="paper-modal-head">
          <div>
            <h3>🔑 PIN 초기화 · {target.nickname}</h3>
            <p>새 4자리 PIN을 정하면 그 지인에게 알려 주세요.</p>
          </div>
          <button type="button" className="ghost" onClick={onClose} disabled={busy}>
            닫기
          </button>
        </div>
        <div className="paper-form paper-auth-form">
          <label>
            새 PIN
            <input
              type="password"
              inputMode="numeric"
              maxLength={4}
              value={newPin}
              onChange={(event) => setNewPin(onlyDigits(event.target.value).slice(0, 4))}
              placeholder="0000"
              autoFocus
            />
          </label>
          <label>
            새 PIN 확인
            <input
              type="password"
              inputMode="numeric"
              maxLength={4}
              value={confirmPin}
              onChange={(event) => setConfirmPin(onlyDigits(event.target.value).slice(0, 4))}
              placeholder="0000"
            />
          </label>
        </div>
        {(localError || error) && <div className="error">⚠️ {localError || error}</div>}
        <div className="paper-form-actions">
          <button type="submit" className="run-btn" disabled={busy}>
            {busy ? "바꾸는 중..." : "PIN 초기화"}
          </button>
        </div>
      </form>
    </div>
  );
}

// 맞춤 전략·규칙 편집 — 그 계좌의 AI에게만 전달되는 지침(본인·관리자만 볼 수 있다).
function AdminStrategyDialog({ target, busy, error, onLoad, onSave, onClose }) {
  const [market, setMarket] = useState(target.market || "US");
  const [custom, setCustom] = useState("");
  const [buy, setBuy] = useState("");
  const [sell, setSell] = useState("");
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let alive = true;
    onLoad(market, (account, loadError) => {
      if (!alive) return;
      if (account) {
        setCustom(account.custom_prompt || "");
        setBuy(account.buy_prompt || "");
        setSell(account.sell_prompt || "");
      }
      setLoading(false);
      if (loadError) setCustom("");
    });
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [market]);

  return (
    <div className="paper-modal-backdrop" role="presentation" onClick={busy ? undefined : onClose}>
      <form
        className="paper-modal admin-modal"
        role="dialog"
        aria-modal="true"
        onClick={(event) => event.stopPropagation()}
        onSubmit={(event) => {
          event.preventDefault();
          onSave({ market, customPrompt: custom, buyPrompt: buy, sellPrompt: sell });
        }}
      >
        <div className="paper-modal-head">
          <div>
            <h3>🧠 맞춤 전략 · {target.nickname}</h3>
            <p>이 계좌의 AI에게만 전달됩니다(다른 지인에게는 보이지 않음).</p>
          </div>
          <button type="button" className="ghost" onClick={onClose} disabled={busy}>
            닫기
          </button>
        </div>
        <div className="admin-market-switch" role="group" aria-label="계좌 선택">
          {MARKETS.map((item) => (
            <button
              key={item.code}
              type="button"
              className={`ghost ${market === item.code ? "active" : ""}`}
              onClick={() => setMarket(item.code)}
              disabled={busy}
            >
              {item.label}
            </button>
          ))}
        </div>
        {loading ? (
          <div className="list-empty">전략을 불러오는 중...</div>
        ) : (
          <div className="paper-form">
            <label>
              맞춤 AI 전략 (최대 1,500자)
              <textarea
                rows={4}
                maxLength={1500}
                value={custom}
                onChange={(event) => setCustom(event.target.value)}
                placeholder="예: 반도체·AI 대형주 위주로, 현금 30% 유지"
              />
              <em>{custom.length} / 1,500</em>
            </label>
            <label>
              매수 규칙 (최대 1,000자)
              <textarea
                rows={2}
                maxLength={1000}
                value={buy}
                onChange={(event) => setBuy(event.target.value)}
                placeholder="예: RSI 35 이하에서만"
              />
              <em>{buy.length} / 1,000</em>
            </label>
            <label>
              매도 규칙 (최대 1,000자)
              <textarea
                rows={2}
                maxLength={1000}
                value={sell}
                onChange={(event) => setSell(event.target.value)}
                placeholder="예: +10%에서 절반 익절"
              />
              <em>{sell.length} / 1,000</em>
            </label>
          </div>
        )}
        {error && <div className="error">⚠️ {error}</div>}
        <div className="paper-form-actions">
          <button type="submit" className="run-btn" disabled={busy || loading}>
            {busy ? "저장 중..." : "전략 저장"}
          </button>
        </div>
      </form>
    </div>
  );
}

export default function AdminView({ session, onUnauthorized }) {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busyId, setBusyId] = useState(0);
  const [seedDialog, setSeedDialog] = useState(null);
  const [dialogError, setDialogError] = useState("");
  const [pinDialog, setPinDialog] = useState(null);
  const [strategyDialog, setStrategyDialog] = useState(null);

  const load = useCallback(
    async (fresh = false) => {
      if (!session?.token) return;
      if (fresh) setRefreshing(true);
      else setLoading(true);
      try {
        const res = await fetch(`${API_BASE}/api/paper/admin/users${fresh ? "?fresh=1" : ""}`, {
          headers: authHeaders(session),
        });
        if (res.status === 401) {
          onUnauthorized?.();
          return;
        }
        const body = await res.json().catch(() => ({}));
        if (res.status === 403) {
          throw new Error("관리자 계정에서만 열 수 있는 페이지입니다.");
        }
        if (!res.ok) throw new Error(apiError(body, res.status, "유저 목록을 불러오지 못했습니다"));
        setData(body);
        setError("");
      } catch (err) {
        setError(err.message);
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [session, onUnauthorized]
  );

  useEffect(() => {
    load(false);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session?.token]);

  const users = data?.users || [];
  const grants = data?.grants || [];
  const accountCount = users.reduce(
    (sum, row) => sum + [row.us, row.kr].filter(Boolean).length,
    0
  );
  const grantedTotal = grants.reduce((sum, row) => sum + Number(row.amount_krw || 0), 0);

  const post = async (path, payload) => {
    const res = await fetch(`${API_BASE}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authHeaders(session) },
      body: JSON.stringify(payload),
    });
    const body = await res.json().catch(() => ({}));
    if (res.status === 401) onUnauthorized?.();
    if (!res.ok) throw new Error(apiError(body, res.status, "요청을 처리하지 못했습니다"));
    return body;
  };

  const submitGrant = async ({ amountKrw, memo }) => {
    setBusyId(seedDialog.user_id);
    setDialogError("");
    try {
      const body = await post("/api/paper/admin/grant-cash", {
        user_id: seedDialog.user_id,
        market: seedDialog.market,
        amount_krw: amountKrw,
        memo,
      });
      setSeedDialog(null);
      setNotice(
        `${seedDialog.nickname}님 ${seedDialog.label} 계좌에 ${won(amountKrw)}을 지급했어요 · 기준 시드 ${won(
          body.initial_cash_krw
        )}`
      );
      await load(false);
    } catch (err) {
      setDialogError(err.message);
    } finally {
      setBusyId(0);
    }
  };

  const submitSeed = async ({ seedKrw, reset }) => {
    setBusyId(seedDialog.user_id);
    setDialogError("");
    try {
      await post("/api/paper/admin/set-seed", {
        user_id: seedDialog.user_id,
        market: seedDialog.market,
        seed_krw: seedKrw,
        reset,
      });
      setSeedDialog(null);
      setNotice(
        `${seedDialog.nickname}님 ${seedDialog.label} 계좌 시드를 ${won(seedKrw)}으로 고정했어요${
          reset ? " (초기화 완료)" : ""
        }`
      );
      await load(false);
    } catch (err) {
      setDialogError(err.message);
    } finally {
      setBusyId(0);
    }
  };

  // 계좌별 v2.23 설정 — 소액 1주 보정·월 자동 시드. 바꾼 항목만 보낸다.
  const submitAccountSettings = async (target, patch) => {
    setBusyId(target.user_id);
    setError("");
    try {
      await post("/api/paper/admin/account-settings", {
        user_id: target.user_id,
        market: target.market,
        ...patch,
      });
      setNotice(`${target.nickname}님 ${target.label} 계좌 설정을 저장했어요.`);
      await load(false);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId(0);
    }
  };

  const submitPin = async (newPin) => {
    setBusyId(pinDialog.user_id);
    setDialogError("");
    try {
      await post("/api/paper/password", { user_id: pinDialog.user_id, new_pin: newPin });
      setPinDialog(null);
      setNotice(`${pinDialog.nickname}님의 PIN을 새로 정했어요. 새 PIN을 알려 주세요.`);
    } catch (err) {
      setDialogError(err.message);
    } finally {
      setBusyId(0);
    }
  };

  const deleteAccount = async (row) => {
    const accountId = row.us?.account_id ?? row.kr?.account_id;
    if (!accountId) {
      setError("삭제할 계좌를 찾지 못했어요. 새로고침해 주세요.");
      return;
    }
    const ok = window.confirm(
      `${row.nickname}님의 모의투자 계정을 삭제할까요?\n` +
        "미국·한국 계좌와 보유 종목·체결 내역·수익률 기록이 모두 지워지고, 되돌릴 수 없습니다."
    );
    if (!ok) return;
    setBusyId(row.user_id);
    setError("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/accounts/${accountId}`, {
        method: "DELETE",
        headers: authHeaders(session),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "계정을 삭제하지 못했습니다"));
      setNotice(`${row.nickname}님의 모의투자 계정을 삭제했어요.`);
      await load(false);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusyId(0);
    }
  };

  const loadStrategy = (market, done) => {
    const target = strategyDialog;
    (async () => {
      try {
        const res = await fetch(
          `${API_BASE}/api/paper/status?market=${market}&user_id=${target.user_id}`,
          { headers: authHeaders(session) }
        );
        const body = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(apiError(body, res.status, "전략을 불러오지 못했습니다"));
        done(body.account || null, "");
      } catch (err) {
        done(null, err.message);
      }
    })();
  };

  const saveStrategy = async ({ market, customPrompt, buyPrompt, sellPrompt }) => {
    setBusyId(strategyDialog.user_id);
    setDialogError("");
    try {
      await post("/api/paper/configure", {
        user_id: strategyDialog.user_id,
        market,
        custom_prompt: customPrompt.slice(0, 1500),
        buy_prompt: buyPrompt.slice(0, 1000),
        sell_prompt: sellPrompt.slice(0, 1000),
      });
      setStrategyDialog(null);
      setNotice(`${strategyDialog.nickname}님의 맞춤 전략을 저장했어요.`);
      await load(false);
    } catch (err) {
      setDialogError(err.message);
    } finally {
      setBusyId(0);
    }
  };

  if (!session?.isAdmin) {
    return <div className="list-empty">🛠️ 관리자 계정에서만 열 수 있는 페이지입니다.</div>;
  }

  return (
    <div className="admin">
      <section className="panel admin-hero">
        <div className="score-head">
          <div>
            <h2 className="score-title">🛠️ 관리자</h2>
            <p className="score-sub">
              모든 유저는 <b>{won(data?.fixed_seed_krw ?? 1_000_000)}</b>으로 시작합니다. 여기서만 시드를 더
              주거나 고정할 수 있어요.
            </p>
          </div>
          <div className="admin-hero-actions">
            <button type="button" className="ghost" onClick={() => load(true)} disabled={refreshing}>
              {refreshing ? "새로 받는 중..." : "🔄 새로고침"}
            </button>
          </div>
        </div>
        <div className="score-metrics admin-metrics">
          <div className="metric">
            <span>참가자</span>
            <strong>{users.length}명</strong>
            <em>계좌 {accountCount}개</em>
          </div>
          <div className="metric">
            <span>접속 중</span>
            <strong>🟢 {data?.online_count ?? 0}명</strong>
            <em>최근 2분 안에 접속</em>
          </div>
          <div className="metric">
            <span>최근 지급</span>
            <strong>{won(grantedTotal)}</strong>
            <em>최근 {grants.length}건 합계</em>
          </div>
          <div className="metric">
            <span>환율</span>
            <strong>{won(data?.fx_rate)}</strong>
            <em>{data?.fx_source || "-"}</em>
          </div>
        </div>
      </section>

      {notice && (
        <p className="paper-note">
          {notice}{" "}
          <button type="button" className="ghost" onClick={() => setNotice("")}>
            닫기
          </button>
        </p>
      )}
      {error && <div className="error">⚠️ {error}</div>}

      {loading && !data ? (
        <div className="list-empty">👥 유저 목록을 불러오는 중...</div>
      ) : (
        <section className="admin-users">
          {users.map((row) => (
            <article key={row.user_id} className="panel admin-user">
              <header className="admin-user-head">
                <div>
                  <h3>
                    {row.nickname}
                    {row.is_admin && <span className="mini-tag">관리자</span>}
                    {row.user_id === session.userId && <span className="mini-tag">나</span>}
                  </h3>
                  <p className="score-sub">
                    합산 {won(row.total_value_krw)} ·{" "}
                    <span className={retClass(row.total_return_pct)}>{pct(row.total_return_pct)}</span> ·{" "}
                    {row.ai_mode_label || "-"} · 가입 {kstDateTime(row.created_at)}
                  </p>
                  <p className={`admin-online ${row.is_online ? "is-online" : ""}`}>
                    <OnlineDot online={row.is_online} />
                    {row.is_online ? "지금 접속 중" : `마지막 접속 ${timeAgo(row.last_seen_at)}`}
                  </p>
                </div>
                <div className="admin-user-actions">
                  {row.user_id !== session.userId && (
                    <>
                      <button
                        type="button"
                        className="ghost"
                        onClick={() => {
                          setDialogError("");
                          setPinDialog(row);
                        }}
                        disabled={busyId === row.user_id}
                      >
                        PIN 초기화
                      </button>
                      <button
                        type="button"
                        className="ghost danger"
                        onClick={() => deleteAccount(row)}
                        disabled={busyId === row.user_id}
                      >
                        {busyId === row.user_id ? "처리 중..." : "삭제"}
                      </button>
                    </>
                  )}
                </div>
              </header>
              <div className="admin-accounts">
                {MARKETS.map((item) => {
                  const account = item.code === "US" ? row.us : row.kr;
                  return (
                    <div key={item.code} className="admin-account-wrap">
                      <AccountCard
                        account={account}
                        label={item.label}
                        market={item.code}
                        busy={busyId === row.user_id}
                        onSettings={(patch) =>
                          submitAccountSettings(
                            {
                              user_id: row.user_id,
                              nickname: row.nickname,
                              market: item.code,
                              label: item.label,
                            },
                            patch
                          )
                        }
                        onGrant={(acc) => {
                          setDialogError("");
                          setSeedDialog({
                            user_id: row.user_id,
                            nickname: row.nickname,
                            market: item.code,
                            label: item.label,
                            initial_cash_krw: acc.initial_cash_krw,
                            mode: "grant",
                          });
                        }}
                        onSeed={(acc) => {
                          setDialogError("");
                          setSeedDialog({
                            user_id: row.user_id,
                            nickname: row.nickname,
                            market: item.code,
                            label: item.label,
                            initial_cash_krw: acc.initial_cash_krw,
                            mode: "seed",
                          });
                        }}
                      />
                      <div className="admin-account-links">
                        <button
                          type="button"
                          className="link-btn"
                          onClick={() => {
                            setDialogError("");
                            setStrategyDialog({
                              user_id: row.user_id,
                              nickname: row.nickname,
                              market: item.code,
                            });
                          }}
                          disabled={!account || busyId === row.user_id}
                        >
                          🧠 맞춤 전략
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            </article>
          ))}
        </section>
      )}

      <section className="panel admin-grants">
        <div className="score-head">
          <div>
            <h3 className="score-title">💰 최근 시드 지급</h3>
            <p className="score-sub">관리자가 준 보너스는 현금과 기준 원금에 함께 더해집니다.</p>
          </div>
        </div>
        {grants.length === 0 ? (
          <div className="list-empty">아직 지급 기록이 없습니다.</div>
        ) : (
          <div className="table-scroll">
            <table className="paper-table">
              <thead>
                <tr>
                  <th>시각</th>
                  <th>닉네임</th>
                  <th>계좌</th>
                  <th>금액</th>
                  <th>지급 후 기준 시드</th>
                  <th>메모</th>
                </tr>
              </thead>
              <tbody>
                {grants.map((grant) => {
                  const owner = users.find((row) => row.user_id === grant.user_id);
                  return (
                    <tr key={grant.id}>
                      <td>{kstDateTime(grant.created_at)}</td>
                      <td>{owner?.nickname || `#${grant.user_id}`}</td>
                      <td>{grant.market === "KR" ? "🇰🇷 한국" : "🇺🇸 미국"}</td>
                      <td className="up">+{won(grant.amount_krw)}</td>
                      <td>{won(grant.initial_cash_krw)}</td>
                      <td className="reason">{grant.memo || "-"}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {seedDialog && (
        <SeedDialog
          target={seedDialog}
          mode={seedDialog.mode}
          busy={busyId === seedDialog.user_id}
          error={dialogError}
          onSubmitGrant={submitGrant}
          onSubmitSeed={submitSeed}
          onClose={() => {
            if (busyId) return;
            setSeedDialog(null);
            setDialogError("");
          }}
        />
      )}

      {pinDialog && (
        <AdminPinDialog
          target={pinDialog}
          busy={busyId === pinDialog.user_id}
          error={dialogError}
          onSubmit={submitPin}
          onClose={() => {
            if (busyId) return;
            setPinDialog(null);
            setDialogError("");
          }}
        />
      )}

      {strategyDialog && (
        <AdminStrategyDialog
          target={strategyDialog}
          busy={busyId === strategyDialog.user_id}
          error={dialogError}
          onLoad={loadStrategy}
          onSave={saveStrategy}
          onClose={() => {
            if (busyId) return;
            setStrategyDialog(null);
            setDialogError("");
          }}
        />
      )}
    </div>
  );
}
