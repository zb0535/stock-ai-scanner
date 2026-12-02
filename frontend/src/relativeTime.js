// 상대 시각 표기 — 서버가 주는 ISO 시각을 "방금 전 / 3분 전 / 2시간 전 / 3일 전"으로.
// 🟢 접속 표시(관리자 페이지의 마지막 접속)에서 쓴다.
export const timeAgo = (iso) => {
  if (!iso) return "기록 없음";
  const stamp = new Date(iso).getTime();
  if (!Number.isFinite(stamp)) return String(iso);
  const minutes = Math.floor(Math.max(0, Date.now() - stamp) / 60000);
  if (minutes < 1) return "방금 전";
  if (minutes < 60) return `${minutes}분 전`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}시간 전`;
  return `${Math.floor(hours / 24)}일 전`;
};
