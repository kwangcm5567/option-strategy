"""期权链数据源选择：Tradier（设置 TRADIER_TOKEN 时）→ Alpaca（设置 ALPACA key 时）→ CBOE。"""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd

from . import alpaca, cboe, tradier
from .greeks import implied_vol


class DataSourceUnavailable(RuntimeError):
    pass


UNAVAILABLE_MSG = "期权数据源暂时不可用（所有标的都取不到期权链），请稍后再试"


def prefetch_quotes(symbols: list[str]) -> None:
    alpaca.prefetch_quotes(symbols)
    tradier.prefetch_quotes(symbols)


def solve_iv(chain: dict, spot: float, dte: int) -> dict:
    """用买卖中间价反推 IV。来源给的 IV 可能缺失或与报价不同步；有双边报价却解不出的记 0（视为无效）。"""
    def solved(df: pd.DataFrame, kind: str) -> pd.DataFrame:
        ivs = [
            (implied_vol((bid + ask) / 2, spot, strike, dte, kind) or 0.0) if 0 < bid <= ask else iv
            for strike, bid, ask, iv in zip(df["strike"], df["bid"], df["ask"], df["impliedVolatility"])
        ]
        return df.assign(impliedVolatility=ivs)

    return {kind: chain[kind] if chain[kind].empty else solved(chain[kind], kind[:-1]) for kind in ("puts", "calls")}


def _with_solved_iv(data: dict, dte_min: int, dte_max: int) -> dict:
    today = datetime.now(ZoneInfo("America/New_York")).date()
    solved = {}
    for exp, chain in data["chains"].items():
        dte = (date.fromisoformat(exp) - today).days
        solved[exp] = solve_iv(chain, data["current_price"], dte) if dte_min <= dte <= dte_max else chain
    return {**data, "chains": solved}


def fetch_keyed(symbol: str, dte_min: int, dte_max: int, max_expirations: int) -> tuple[dict | None, str | None]:
    """只查需要 API key 的来源；都没设置或都失败时返回 (None, None)。"""
    # Tradier 是真实报价（sandbox 延迟 15 分钟）；Alpaca 免费版是改动过的指示性报价，只作备用
    for name, source in (("tradier", tradier), ("alpaca", alpaca)):
        data = source.fetch(symbol, dte_min, dte_max, max_expirations)
        if data:
            return _with_solved_iv(data, dte_min, dte_max), name
    return None, None


def fetch(symbol: str, dte_min: int, dte_max: int, max_expirations: int) -> tuple[dict | None, str | None]:
    data, name = fetch_keyed(symbol, dte_min, dte_max, max_expirations)
    if data:
        return data, name
    data = cboe.fetch(symbol)
    return (_with_solved_iv(data, dte_min, dte_max), "cboe") if data and data.get("current_price") else (None, None)
