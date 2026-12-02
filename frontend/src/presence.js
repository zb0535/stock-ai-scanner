import { API_BASE, authHeaders } from "./session";

// 🟢 접속 중인 사람 — 서버(`/api/presence/*`)에 마지막 활동 시각을 남긴다.
//
// 웹은 화면이 보이는 동안 45초마다 하트비트를 보내고(탭을 닫으면 'pagehide'에서 leave),
// 로그아웃할 때도 leave를 보내 즉시 접속자 목록에서 빠진다. 실패는 조용히 넘긴다 —
// 접속 표시는 부가 정보라서 나머지 화면을 막지 않는다.
export const PRESENCE_HEARTBEAT_MS = 45_000;

const post = (path, session, keepalive = false) =>
  fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: authHeaders(session),
    keepalive,
  }).catch(() => null);

export const pingPresence = (session) => {
  if (!session?.token) return Promise.resolve(null);
  return post("/api/presence/ping", session, true);
};

export const leavePresence = (session) => {
  if (!session?.token) return Promise.resolve(null);
  // 탭이 닫히는 중에도 요청이 나가도록 keepalive를 쓴다.
  return post("/api/presence/leave", session, true);
};
