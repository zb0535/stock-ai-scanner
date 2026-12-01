import { useState } from "react";
import { API_BASE, apiError, authHeaders } from "./session";

// 상단 계정 바 — 지금 로그인한 닉네임 · 관리자 배지 · PIN 변경 · 로그아웃.
// 웹 전체(주식 질문·스크리너·모의투자)가 이 한 세션을 쓴다.
export default function SessionBar({ session, onLogout, onSessionChange }) {
  const [pinOpen, setPinOpen] = useState(false);
  const [currentPin, setCurrentPin] = useState("");
  const [newPin, setNewPin] = useState("");
  const [confirmPin, setConfirmPin] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState("");

  const onlyDigits = (value) => value.replace(/[^0-9]/g, "").slice(0, 4);

  const open = () => {
    setPinOpen(true);
    setCurrentPin("");
    setNewPin("");
    setConfirmPin("");
    setError("");
    setDone("");
  };

  const submit = async (event) => {
    event?.preventDefault?.();
    if (!/^\d{4}$/.test(currentPin)) {
      setError("현재 PIN 4자리를 입력해 주세요.");
      return;
    }
    if (!/^\d{4}$/.test(newPin)) {
      setError("새 PIN은 4자리 숫자입니다.");
      return;
    }
    if (newPin !== confirmPin) {
      setError("새 PIN과 확인 값이 다릅니다.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const res = await fetch(`${API_BASE}/api/paper/password`, {
        method: "POST",
        headers: { "Content-Type": "application/json", ...authHeaders(session) },
        body: JSON.stringify({ current_pin: currentPin, new_pin: newPin }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(apiError(body, res.status, "PIN을 바꾸지 못했습니다"));
      setPinOpen(false);
      setDone("PIN을 바꿨어요. 다음 로그인부터 새 PIN을 쓰세요.");
      onSessionChange?.({ ...session });
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="session-bar">
      <span className="paper-user-chip">
        👤 <b>{session?.nickname || "게스트"}</b>
        {session?.isAdmin && <em>관리자</em>}
      </span>
      {done && <span className="session-done">{done}</span>}
      <div className="session-actions">
        <button type="button" className="ghost" onClick={open}>
          🔑 PIN 변경
        </button>
        <button type="button" className="ghost" onClick={onLogout}>
          로그아웃
        </button>
      </div>

      {pinOpen && (
        <div className="paper-auth-backdrop" role="dialog" aria-modal="true">
          <form className="panel paper-auth-sheet" onSubmit={submit}>
            <div className="score-head">
              <div>
                <h3 className="score-title">🔑 내 PIN 변경</h3>
                <p className="score-sub">지금 쓰는 PIN을 확인한 뒤 새 4자리 PIN으로 바꿉니다.</p>
              </div>
              <button type="button" className="ghost" onClick={() => setPinOpen(false)} disabled={busy}>
                닫기
              </button>
            </div>
            <div className="paper-form paper-auth-form">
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
              <label>
                새 PIN
                <input
                  type="password"
                  inputMode="numeric"
                  maxLength={4}
                  value={newPin}
                  onChange={(event) => setNewPin(onlyDigits(event.target.value))}
                  placeholder="0000"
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
            {error && <div className="error">⚠️ {error}</div>}
            <div className="paper-form-actions">
              <button type="submit" className="run-btn" disabled={busy}>
                {busy ? "바꾸는 중..." : "PIN 변경"}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
