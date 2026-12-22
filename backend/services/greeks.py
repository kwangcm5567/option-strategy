"""
Black-Scholes Greeks 计算模块
所有函数都基于标准 Black-Scholes 公式。
"""
import math

import numpy as np
import pandas as pd

_RISK_FREE_RATE = 0.05  # 无风险利率近似值（美国国债收益率）


def _norm_cdf(x: float) -> float:
    """标准正态分布累积分布函数"""
    return (1.0 + math.erf(x / math.sqrt(2.0))) / 2.0


def _norm_pdf(x: float) -> float:
    """标准正态分布概率密度函数"""
    return math.exp(-0.5 * x ** 2) / math.sqrt(2 * math.pi)


def trading_days(dte: int) -> int:
    """日历天数换算成交易日数。"""
    return max(1, round(dte * 252 / 365))


def bs_price(spot: float, strike: float, dte: float, iv: float, opt_type: str,
             r: float = _RISK_FREE_RATE) -> float:
    """Black-Scholes 期权理论价（per share）。"""
    T = dte / 365.0
    if T <= 0:
        # 到期日：内在价值
        return max(0.0, (spot - strike) if opt_type == "call" else (strike - spot))
    if iv <= 0 or spot <= 0 or strike <= 0:
        return 0.0
    d1 = (math.log(spot / strike) + (r + 0.5 * iv ** 2) * T) / (iv * math.sqrt(T))
    d2 = d1 - iv * math.sqrt(T)
    if opt_type == "call":
        return spot * _norm_cdf(d1) - strike * math.exp(-r * T) * _norm_cdf(d2)
    return strike * math.exp(-r * T) * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def implied_vol(price: float, spot: float, strike: float, dte: int, opt_type: str) -> float | None:
    """由期权价格反推 IV（小数）；价格低于内在价值等无解时返回 None。"""
    lo, hi = 0.01, 5.0
    if dte <= 0 or not bs_price(spot, strike, dte, lo, opt_type) < price < bs_price(spot, strike, dte, hi, opt_type):
        return None
    for _ in range(25):
        mid = (lo + hi) / 2
        if bs_price(spot, strike, dte, mid, opt_type) < price:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def calc_black_scholes(
    current_price: float,
    strike: float,
    dte: int,
    iv: float,           # 隐含波动率，小数形式（如 0.28 = 28%）
    option_type: str,    # 'put' or 'call'
    r: float = _RISK_FREE_RATE,
) -> dict | None:
    """
    计算 Black-Scholes Greeks 和理论获利概率。

    返回值（均为 per-share）：
      delta         - 股价变动 $1 时期权价格变动量
      gamma         - delta 的变化速度
      theta_day     - 每天时间衰减（期权买方视角为负数）
      vega_1pct     - IV 每变动 1% 时期权价格变动量（per share）
      pop           - 理论获利概率（%），short put/call = 到期 OTM 的概率
    """
    T = dte / 365.0
    if T <= 0 or iv <= 0 or current_price <= 0 or strike <= 0:
        return None
    try:
        d1 = (math.log(current_price / strike) + (r + 0.5 * iv ** 2) * T) / (iv * math.sqrt(T))
        d2 = d1 - iv * math.sqrt(T)

        gamma = _norm_pdf(d1) / (current_price * iv * math.sqrt(T))
        # vega per share per 1% IV change
        vega_1pct = current_price * _norm_pdf(d1) * math.sqrt(T) * 0.01

        if option_type == "put":
            delta = _norm_cdf(d1) - 1.0                            # 负数（OTM put）
            theta_day = (
                -(current_price * _norm_pdf(d1) * iv) / (2 * math.sqrt(T))
                + r * strike * math.exp(-r * T) * _norm_cdf(-d2)
            ) / 365
            pop = _norm_cdf(d2) * 100       # P(S_T > K)，卖 put 的获利概率
        else:  # call
            delta = _norm_cdf(d1)                                   # 正数
            theta_day = (
                -(current_price * _norm_pdf(d1) * iv) / (2 * math.sqrt(T))
                - r * strike * math.exp(-r * T) * _norm_cdf(d2)
            ) / 365
            pop = _norm_cdf(d2) * 100       # P(S_T > K)，买 call 的获利概率

        return {
            "delta": round(delta, 3),
            "gamma": round(gamma, 5),
            "theta_day": round(theta_day, 4),   # per share per day（买方视角负数）
            "vega_1pct": round(vega_1pct, 4),   # per share per 1% IV
            "pop": round(pop, 1),
        }
    except Exception:
        return None


def calc_iv_rank(history_df: pd.DataFrame, current_iv_decimal: float) -> float:
    """
    用过去一年的滚动21日实现波动率（HV）作为 IV 历史分布的代理，
    计算当前 IV 在过去一年中处于多高的百分位（0–100）。

    yfinance 不提供历史 IV 数据，用 HV 作为近似替代。
    """
    if history_df is None or history_df.empty or len(history_df) < 30:
        return 50.0
    try:
        daily_ret = history_df["Close"].pct_change().dropna()
        rolling_hv = daily_ret.rolling(window=21).std() * math.sqrt(252)
        rolling_hv = rolling_hv.dropna()

        if rolling_hv.empty:
            return 50.0

        # IV Percentile: fraction of historical HV days below current IV
        # More robust than min-max (immune to spike outliers like Apr 2025)
        rank = float((rolling_hv < current_iv_decimal).mean() * 100)
        return round(min(max(rank, 0.0), 100.0), 1)
    except Exception:
        return 50.0


def prob_above(current_price: float, level: float, dte: int, iv: float, r: float = _RISK_FREE_RATE) -> float:
    """到期价高于 level 的模型概率（0–1）。"""
    if level <= 0:
        return 1.0
    T = max(dte, 1) / 365
    d2 = (math.log(current_price / level) + (r - 0.5 * iv ** 2) * T) / (iv * math.sqrt(T))
    return _norm_cdf(d2)


def calc_p50(
    current_price: float,
    strike: float,
    premium: float,
    dte: int,
    iv: float,
    strategy: str,
    half_spread: float = 0.0,
    r: float = _RISK_FREE_RATE,
) -> float | None:
    """
    P50：到期前任一收盘时，能以权利金一半以下买回的概率（%）。买回价 = 理论价 + 半个买卖价差；
    最后一天按到期价值算，作废时不用付价差。假设 IV 和价差不变。做法：每个交易日求出对应的股价门槛，再让股价分布逐日推进，
    越过门槛的部分记为已止盈。
    """
    if strategy not in ("sell_put", "sell_call") or dte <= 0 or iv <= 0 or current_price <= 0 or premium <= 0:
        return None
    kind = "put" if strategy == "sell_put" else "call"
    # 换成「朝获利方向为正」的对数价格，两种策略共用一套推进逻辑
    side = 1 if kind == "put" else -1
    days = trading_days(dte)
    dt = dte / 365 / days
    sd = iv * math.sqrt(dt)
    drift = side * (r - 0.5 * iv ** 2) * dt

    half = 5 * iv * math.sqrt(dte / 365)
    x, step = np.linspace(-half, half, 201, retstep=True)
    move = (x[:, None] - x[None, :] - drift) / sd
    transition = np.exp(-0.5 * move ** 2) / (sd * math.sqrt(2 * math.pi)) * step

    # 第一天从单点出发，之后逐日推进尚未止盈的分布
    alive = np.exp(-0.5 * ((x - drift) / sd) ** 2) / (sd * math.sqrt(2 * math.pi)) * step
    for day in range(1, days + 1):
        if day > 1:
            alive = transition @ alive
        left = dte * (days - day) / days
        target = premium / 2 - (half_spread if left > 0 else 0)
        lo, hi = -half - step, half + step
        for _ in range(20):
            mid = (lo + hi) / 2
            if bs_price(current_price * math.exp(side * mid), strike, left, iv, kind, r) <= target:
                hi = mid
            else:
                lo = mid
        alive = alive * np.clip((hi - (x - step / 2)) / step, 0, 1)
    return round(min(100.0, max(0.0, (1 - float(alive.sum())) * 100)), 1)


def calc_expected_move(current_price: float, iv_decimal: float, dte: int) -> dict:
    """
    计算基于 IV 的到期前 ±1σ 预期波动区间（约 68% 概率股价在此范围内）。
    """
    dte = max(dte, 1)
    move = current_price * iv_decimal * math.sqrt(dte / 365)
    return {
        "upper": round(current_price + move, 2),
        "lower": round(current_price - move, 2),
        "move_pct": round((move / current_price) * 100, 1),
    }
