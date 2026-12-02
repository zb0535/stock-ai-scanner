import { useState } from "react";

// 🟢 접속 중 N명 — 누르면 지금 접속 중인 닉네임 칩 목록이 펼쳐진다.
// 기준은 서버가 정한다(최근 2분 안에 활동한 사람). 관리자는 🛠️ 표시를 붙인다.
export default function OnlineBadge({ count = 0, users = [], hint = "" }) {
  const [open, setOpen] = useState(false);
  const list = users || [];
  const total = Number(count ?? list.length) || 0;
  return (
    <div className={`online-badge ${open ? "open" : ""}`}>
      <button
        type="button"
        className={`online-pill ${total ? "" : "empty"}`}
        onClick={() => setOpen((prev) => !prev)}
        aria-expanded={open}
        title={hint || "지금 접속 중인 사람 보기"}
      >
        <span aria-hidden="true">🟢</span> 접속 중 <b>{total}</b>명
        <span className="online-caret" aria-hidden="true">{open ? "▴" : "▾"}</span>
      </button>
      {open && (
        <div className="online-pop">
          {list.length ? (
            <div className="online-chips">
              {list.map((user) => (
                <span key={user.user_id} className={`online-chip ${user.is_admin ? "admin" : ""}`}>
                  {user.nickname}
                  {user.is_admin ? " 🛠️" : ""}
                </span>
              ))}
            </div>
          ) : (
            <em className="online-empty">지금은 아무도 접속 중이 아니에요.</em>
          )}
          <span className="online-note">최근 2분 안에 접속한 사람</span>
        </div>
      )}
    </div>
  );
}

/** 닉네임 옆에 붙이는 초록 점 — 접속 중일 때만 그린다. */
export function OnlineDot({ online, title = "지금 접속 중" }) {
  if (!online) return null;
  return (
    <span className="online-dot" title={title} aria-label={title}>
      🟢
    </span>
  );
}
