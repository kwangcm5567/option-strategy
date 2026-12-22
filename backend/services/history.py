"""标的日线：CBOE 优先，被拦截或失败时改用 yfinance。"""
import logging
import threading
import time

import pandas as pd
import yfinance as yf

from . import cboe

logger = logging.getLogger(__name__)

_TTL = 6 * 3600
_cache: dict[str, tuple[float, pd.DataFrame]] = {}
_lock = threading.Lock()


def daily(symbol: str) -> pd.DataFrame:
    """约 1 年日线，索引为不带时区的日期；两个来源都取不到时返回空表。"""
    df = cboe.fetch_history(symbol)
    if not df.empty:
        return df
    with _lock:
        hit = _cache.get(symbol)
    if hit and time.time() - hit[0] < _TTL:
        return hit[1]
    try:
        df = yf.Ticker(symbol).history(period="1y")
    except Exception as e:
        logger.warning("[history] %s yfinance 失败: %s", symbol, e)
        return pd.DataFrame()
    if df.empty:
        return df
    # yfinance 索引带交易所时区，CBOE 不带；统一后才能按日期对齐
    df.index = df.index.tz_localize(None).normalize()
    with _lock:
        _cache[symbol] = (time.time(), df)
    return df
