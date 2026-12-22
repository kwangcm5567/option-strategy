import { useEffect } from 'react';

const POLL_MS = 10_000;
const MAX_AGE_MS = 30 * 60_000;

/** 后端正在后台重扫时静默轮询直到新结果落地；页面一直开着时，结果满 30 分钟再取一次，由后端重扫。 */
export function useRefreshPolling(data, error, endpoint, refetch) {
  useEffect(() => {
    if (!data?.updatedAt || error) return;
    const untilExpired = Date.parse(data.updatedAt) + MAX_AGE_MS - Date.now();
    const wait = data.refreshing ? POLL_MS : Math.max(60_000, untilExpired + 1000);
    const id = setTimeout(() => refetch(endpoint, { silent: true }), wait);
    return () => clearTimeout(id);
  }, [data, error, endpoint, refetch]);
}
