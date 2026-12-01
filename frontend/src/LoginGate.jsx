import { useState } from "react";
import { API_BASE, apiError, saveSession } from "./session";

// 진입 게이트 — 로그인과 회원가입을 **탭으로 분리**한다.
//   · 로그인: 모르는 닉네임이면 서버가 account_not_found(404)로 돌려준다(오타로 계좌가 생기지 않는다).
//   · 회원가입: PIN을 두 번 받아 확인하고, 이미 있는 닉네임이면 nickname_taken(409).
export default function LoginGate({ onDone }) {
  const [mode, setMode] = useState("login");
  const [nickname, setNickname] = useState("");
  const [pin, setPin] = useState("");
  const [pinConfirm, setPinConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const onlyDigits = (value) => value.replace(/[^0-9]/g, "").slice(0, 4);

  const switchMode = (next) => {
    setMode(next);
    setError("");
    setNotice("");
    setPin("");
    setPinConfirm("");
  };

  const submit = async (event) => {
    event?.preventDefault?.();
    const nick = nickname.trim();
    if (!nick) {
      setError("닉네임을 입력해 주세요.");
      return;
    }
    if (!/^\d{4}$/.test(pin)) {
      setError("4자리 PIN을 입력해 주세요.");
      return;
    }
    if (mode === "register" && pin !== pinConfirm) {
      setError("PIN 확인이 일치하지 않아요. 같은 4자리를 다시 입력해 주세요.");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/auth`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ nickname: nick, pin, mode }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(apiError(body, res.status, mode === "login" ? "로그인하지 못했습니다" : "회원가입하지 못했습니다"));
      }
      if (!body.token) throw new Error("서버가 세션을 주지 않았어요. 잠시 뒤 다시 시도해 주세요.");
      const next = saveSession({
        token: body.token,
        userId: body.user?.id ?? 0,
        nickname: body.user?.nickname || nick,
        isAdmin: Boolean(body.user?.is_admin),
        at: Date.now(),
      });
      setPin("");
      setPinConfirm("");
      onDone?.(next);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="shell gate">
      <div className="page gate-page">
        <section className="panel gate-card">
          <div className="gate-brand">
            <span className="gate-logo">📈</span>
            <div>
              <strong>한국·미국 주식 AI</strong>
              <em>퀀트 스크리너 · AI 모의투자</em>
            </div>
          </div>

          <div className="seg gate-seg" role="tablist" aria-label="로그인 또는 회원가입">
            <button
              type="button"
              role="tab"
              aria-selected={mode === "login"}
              className={mode === "login" ? "active" : ""}
              onClick={() => switchMode("login")}
            >
              로그인
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "register"}
              className={mode === "register" ? "active" : ""}
              onClick={() => switchMode("register")}
            >
              회원가입
            </button>
          </div>

          <p className="score-sub gate-help">
            {mode === "login"
              ? "닉네임과 4자리 PIN으로 들어오세요. 등록되지 않은 닉네임은 회원가입 탭에서 만들어요."
              : "닉네임과 4자리 PIN을 정하면 미국·한국 모의투자 계좌(각 100만 원)가 함께 만들어집니다."}
          </p>

          <form className="paper-form gate-form" onSubmit={submit}>
            <label>
              닉네임
              <input
                value={nickname}
                onChange={(event) => setNickname(event.target.value.slice(0, 20))}
                placeholder="예: 민수"
                autoFocus
                autoComplete="username"
              />
            </label>
            <label>
              4자리 PIN
              <input
                type="password"
                inputMode="numeric"
                maxLength={4}
                value={pin}
                onChange={(event) => setPin(onlyDigits(event.target.value))}
                placeholder="0000"
                autoComplete={mode === "login" ? "current-password" : "new-password"}
              />
            </label>
            {mode === "register" && (
              <label>
                PIN 확인
                <input
                  type="password"
                  inputMode="numeric"
                  maxLength={4}
                  value={pinConfirm}
                  onChange={(event) => setPinConfirm(onlyDigits(event.target.value))}
                  placeholder="0000"
                  autoComplete="new-password"
                />
                <em>{pin && pinConfirm && pin !== pinConfirm ? "PIN이 서로 달라요." : "오타를 막기 위해 한 번 더 입력해 주세요."}</em>
              </label>
            )}
          </form>

          {error && <div className="error">⚠️ {error}</div>}
          {notice && <p className="paper-note">{notice}</p>}

          <div className="paper-form-actions">
            <button type="button" className="run-btn gate-submit" onClick={submit} disabled={busy}>
              {busy ? "확인 중..." : mode === "login" ? "로그인" : "회원가입"}
            </button>
          </div>

          <p className="paper-disclaimer">
            닉네임과 PIN은 지인끼리만 정해 쓰세요. PIN은 서버에 해시로만 저장되고, 잊었다면 관리자에게
            초기화를 요청하면 됩니다. 모의투자이며 실제 주문은 나가지 않습니다.
          </p>
        </section>
      </div>
    </div>
  );
}
