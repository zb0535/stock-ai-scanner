// 로그인 세션 한 곳에서 관리 — 웹 전체(주식 질문·AI 스크리너·AI 모의투자·성적표)가 같은 토큰을 쓴다.
//
// 2026-12-01부터 앱·웹은 **들어가기 전에 로그인부터** 한다. 토큰은 localStorage에만 두고,
// 모든 요청에 `X-Paper-User-Token`(그리고 스크리너·성적표 API에는 `Authorization: Bearer`)로 붙는다.

export const API_BASE = (import.meta.env.VITE_API_URL || "http://localhost:8000").replace(/\/+$/, "");

export const SESSION_KEY = "paper:session:v1";

export const readSession = () => {
  try {
    const raw = window.localStorage.getItem(SESSION_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed?.token) return null;
    return parsed;
  } catch {
    return null;
  }
};

export const saveSession = (session) => {
  try {
    window.localStorage.setItem(SESSION_KEY, JSON.stringify(session));
  } catch {
    // 저장 공간이 막혀 있어도 이번 화면은 그대로 쓴다(새로고침하면 다시 로그인).
  }
  return session;
};

export const clearSession = () => {
  try {
    window.localStorage.removeItem(SESSION_KEY);
  } catch {
    // 무시
  }
};

/** 모든 요청에 붙는 세션 헤더 — 토큰이 없으면 빈 객체. */
export const authHeaders = (session) => {
  const token = session?.token;
  if (!token) return {};
  return { "X-Paper-User-Token": token, Authorization: `Bearer ${token}` };
};

/** 서버 오류 본문(`{detail: {code, message}}` 또는 문자열)을 사람이 읽는 문장으로. */
export const apiError = (body, status, fallback) => {
  const detail = body?.detail;
  if (detail?.message) return detail.message;
  if (typeof detail === "string") {
    return {
      cash_below_zero: "보유 현금보다 크게 줄일 수 없습니다. 계좌 초기화를 사용해 주세요.",
      initial_cash_krw_out_of_range: "시드머니는 10만 원 ~ 10억 원 사이로 설정해 주세요.",
      account_not_found: "등록되지 않은 닉네임이에요. 회원가입을 먼저 해 주세요.",
      nickname_taken: "이미 사용 중인 닉네임이에요. 다른 닉네임으로 가입하거나 로그인해 주세요.",
      pin_mismatch: "PIN이 맞지 않습니다.",
      user_not_found: "그 계정을 찾지 못했어요. 새로고침해 주세요.",
      pick_not_found: "그 기록을 찾지 못했어요. 새로고침해 주세요.",
      not_owner: "내 성적표 기록만 지울 수 있어요.",
      storage_unavailable: "저장소에 연결하지 못했어요. 잠시 뒤 다시 시도해 주세요.",
    }[detail] || detail;
  }
  if (status === 401) return "로그인이 만료됐어요. 닉네임과 PIN으로 다시 로그인해 주세요.";
  if (status === 403) return "이 계정에서는 할 수 없어요.";
  return `${fallback} (${status})`;
};
