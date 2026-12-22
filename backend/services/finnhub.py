"""财报日期（Finnhub 免费版；设置环境变量 FINNHUB_API_KEY 启用）。"""
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import requests

logger = logging.getLogger("scanner")

_URL = "https://finnhub.io/api/v1/calendar/earnings"
_LOOKAHEAD_DAYS = 100   # 公司每季公布一次，覆盖一整季


def next_earnings(symbols: list[str], today: date) -> dict[str, date]:
    """返回 {symbol: 下一次财报日期}；未启用、请求失败或查不到的标的不在结果里。"""
    token = os.environ.get("FINNHUB_API_KEY")
    if not token:
        return {}

    def lookup(symbol: str) -> date | None:
        try:
            resp = requests.get(
                _URL,
                params={"symbol": symbol, "from": today.isoformat(),
                        "to": (today + timedelta(days=_LOOKAHEAD_DAYS)).isoformat()},
                headers={"X-Finnhub-Token": token},
                timeout=15,
            )
            if resp.status_code != 200:
                logger.warning("[finnhub] %s → HTTP %s", symbol, resp.status_code)
                return None
            dates = [date.fromisoformat(e["date"]) for e in resp.json().get("earningsCalendar") or []
                     if e.get("symbol") == symbol and e.get("date")]
        except (requests.RequestException, ValueError) as e:
            logger.warning("[finnhub] %s 查询失败: %s", symbol, type(e).__name__)
            return None
        return min((d for d in dates if d >= today), default=None)

    # 逐个标的查，不会被整段日历的条数上限截断；免费版每分钟 60 次，够扫描名单用
    with ThreadPoolExecutor(max_workers=4) as pool:
        return {sym: d for sym, d in zip(symbols, pool.map(lookup, symbols)) if d}
