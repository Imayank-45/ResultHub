export function getReportHistoryStorageKey(userId) {
  return userId == null ? null : `resultai_recent_reports:${userId}`;
}

export function isCurrentReportOwner(requestUserId, currentUserId) {
  return requestUserId != null && currentUserId != null && String(requestUserId) === String(currentUserId);
}
