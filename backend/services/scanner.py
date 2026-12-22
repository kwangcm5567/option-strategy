"""
期权扫描核心逻辑：支持 sell_put / buy_call / sell_call / buy_put 四种策略。
"""
import logging
import math
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

from . import cboe, chains, finnhub
from .greeks import calc_black_scholes, calc_iv_rank, calc_expected_move, calc_p50, prob_above, trading_days
from .simple import SIMPLE_TICKERS, evaluate_put
from .vol import _atm_iv

logger = logging.getLogger(__name__)

FMP_API_KEY = os.environ.get("FMP_API_KEY", "")

TICKERS = [
    # Mega-cap tech & growth（高流动性，IV 充足）
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "CRM", "NFLX",
    "AVGO", "AMD", "ORCL", "ADBE", "CSCO", "INTC", "QCOM", "NOW", "UBER",
    # 大型 ETF（必加：OI 百万级，任何 IV 环境都能出结果）
    "SPY", "QQQ", "IWM", "GLD",
    # 高 IV 单股（加密/数据中心相关，低 VIX 时也能通过年化收益过滤）
    "COIN", "MSTR", "SMCI",
    # Financials
    "JPM", "V", "BAC", "GS", "MS", "WFC", "BLK", "SCHW",
    # Healthcare（保留 IV 较高的，删除低 IV 的 JNJ PFE MRK）
    "UNH", "LLY", "ABBV", "TMO",
    # Consumer（保留 IV 较高的，删除低 IV 防御股 KO PG WMT MCD）
    "COST", "HD", "NKE", "SBUX", "TGT", "DIS",
    # Energy
    "XOM", "CVX", "SLB",
    # Industrials & materials
    "BA", "CAT", "GE", "LIN",
    # Other large-cap
    "BX", "PLTR",
]

# ETF 没有财报，跳过财报日历查询（否则 yfinance 返回一堆 404 噪音）
ETFS = {"SPY", "QQQ", "IWM", "GLD"}
WIDE_SPREAD_PCT = 10   # 买卖价差超过权利金的这个比例就排到后面（与简单模式的上限一致）


# ─── 过滤门槛（三档，调参只改这里）──────────────────────────────────────────

@dataclass(frozen=True)
class FilterThresholds:
    dist_min: float        # 卖方：行权价距现价最小 %
    dist_max: float        # 卖方：距离最大 %
    buy_dist_max: float    # 买方：距离最大 %（不要太深 OTM）
    ann_min_sp: float      # sell_put 年化收益下限 %
    ann_min_sc: float      # sell_call 年化收益下限 %
    ann_max: float         # 年化收益上限 %（过高=风险异常）
    std_min: float         # σ-距离下限
    roc_max: float         # ROC 上限
    delta_min: float       # 卖方 |Delta| 下限
    delta_max: float       # 卖方 |Delta| 上限
    delta_buy_min: float   # 买方 |Delta| 下限
    pop_min: float         # 经验胜率下限 %
    vol_min: int           # 当日成交量下限
    oi_min: int            # 未平仓量下限


FILTER_PROFILES = {
    # 机构级默认门槛
    "strict": FilterThresholds(
        dist_min=2.0, dist_max=20.0, buy_dist_max=15.0,
        ann_min_sp=8, ann_min_sc=3, ann_max=80,
        std_min=1.0, roc_max=40,
        delta_min=0.10, delta_max=0.40, delta_buy_min=0.30,
        pop_min=70, vol_min=3, oi_min=10,
    ),
    # 放宽模式：市场平静 / 熊市时放松机构级门槛，让用户至少看到候选
    "relaxed": FilterThresholds(
        dist_min=1.0, dist_max=30.0, buy_dist_max=25.0,
        ann_min_sp=3, ann_min_sc=1.5, ann_max=120,
        std_min=0.7, roc_max=60,
        delta_min=0.05, delta_max=0.50, delta_buy_min=0.20,
        pop_min=55, vol_min=3, oi_min=10,
    ),
    # best_effort：质量门槛全开，只保留结构性约束，保证总能给出候选（仅供参考）
    "best_effort": FilterThresholds(
        dist_min=0.0, dist_max=999.0, buy_dist_max=999.0,
        ann_min_sp=-999, ann_min_sc=-999, ann_max=999999,
        std_min=0.0, roc_max=999999,
        delta_min=0.0, delta_max=1.0, delta_buy_min=0.0,
        pop_min=0, vol_min=0, oi_min=0,
    ),
}

# ─── 批量拉取财报日期（Finnhub 优先，FMP / yfinance 补缺）──────────────────

_EARNINGS_TTL = 3600
_earnings_lock = threading.Lock()   # 同时开始的扫描共用一次查询，避免超出来源的频率限制
_earnings_cache: tuple[float, dict[str, date]] = (0.0, {})


def _fetch_earnings_map() -> dict[str, int]:
    """返回 {symbol: 距下一次财报的天数}；查不到日期的不在结果里，调用方须标为未知。"""
    global _earnings_cache
    today = datetime.now(ZoneInfo("America/New_York")).replace(tzinfo=None)
    with _earnings_lock:
        saved_at, dates = _earnings_cache
        if not dates or time.time() - saved_at > _EARNINGS_TTL:
            # 这次没查到的沿用上次查到的日期
            dates = {**dates, **{sym: today.date() + timedelta(days=d) for sym, d in _load_earnings_days(today).items()}}
            _earnings_cache = (time.time(), dates)
    return {sym: (d - today.date()).days for sym, d in dates.items() if d >= today.date()}


def _load_earnings_days(today: datetime) -> dict[str, int]:
    """Finnhub 的日期优先；没有的用 FMP，再没有的逐个查 yfinance。"""
    result: dict[str, int] = {}

    if FMP_API_KEY:
        try:
            end = today + timedelta(days=180)
            resp = requests.get(
                "https://financialmodelingprep.com/api/v3/earning_calendar",
                params={
                    "from": today.strftime("%Y-%m-%d"),
                    "to": end.strftime("%Y-%m-%d"),
                    "apikey": FMP_API_KEY,
                },
                timeout=15,
            )
            if resp.status_code == 200:
                for item in resp.json():
                    sym = item.get("symbol", "").upper()
                    date_str = item.get("date", "")
                    if sym in TICKERS and date_str:
                        days = (date.fromisoformat(date_str) - today.date()).days
                        if days >= 0:
                            result[sym] = min(days, result.get(sym, days))
        except Exception:
            pass

    symbols = [s for s in TICKERS if s not in ETFS]
    result.update({sym: (d - today.date()).days for sym, d in finnhub.next_earnings(symbols, today.date()).items()})

    def lookup(sym: str) -> int | None:
        try:
            return _earnings_days_from_calendar(yf.Ticker(sym).calendar, today)
        except Exception:
            return None

    missing = [s for s in symbols if s not in result]
    with ThreadPoolExecutor(max_workers=8) as pool:
        result.update({sym: days for sym, days in zip(missing, pool.map(lookup, missing)) if days is not None})
    return result


def _earnings_days_from_calendar(cal, today: datetime) -> int | None:
    """从 yfinance Ticker.calendar 返回值中解析下一次财报日期，返回距今天数；只有过去的日期时返回 None。
    yfinance 返回的日期是 date 对象（无 tzinfo），跟 datetime 类型的 today 直接相减
    会因类型不匹配抛 TypeError；这里统一转成 date 再相减。"""
    raw = []
    if isinstance(cal, dict):
        raw = cal.get("Earnings Date") or cal.get("earningsDate") or []
    elif hasattr(cal, "iloc") and "Earnings Date" in cal.index:
        raw = [cal.loc["Earnings Date"].iloc[0]]

    dates = [
        date.fromisoformat(d[:10]) if isinstance(d, str) else d.date() if isinstance(d, datetime) else d
        for d in raw
    ]
    return min(((d - today.date()).days for d in dates if d >= today.date()), default=None)


# ─── 批量拉取除息日（FMP 优先）────────────────────────────────────────────

def _fetch_dividend_map() -> dict[str, str]:
    """返回 {symbol: ex_div_date_str}，未来 90 天内最近一次除息日。"""
    if not FMP_API_KEY:
        return {}
    try:
        today = datetime.now()
        end = today + timedelta(days=90)
        resp = requests.get(
            "https://financialmodelingprep.com/api/v3/stock_dividend_calendar",
            params={
                "from": today.strftime("%Y-%m-%d"),
                "to": end.strftime("%Y-%m-%d"),
                "apikey": FMP_API_KEY,
            },
            timeout=15,
        )
        if resp.status_code != 200:
            return {}
        result: dict[str, str] = {}
        for item in resp.json():
            sym = item.get("symbol", "").upper()
            date_str = item.get("date", "")
            if sym in TICKERS and date_str:
                result[sym] = min(date_str, result.get(sym, date_str))
        return result
    except Exception:
        return {}


# ─── 流动性综合评分（1–10）────────────────────────────────────────────────

def _liquidity_score(volume: int, oi: int, spread_pct: float) -> int:
    v = min(4, volume // 100)
    o = min(3, oi // 200)
    s = max(0, 3 - int(spread_pct / 5))
    return min(10, v + o + s)


# ─── 历史窗口预计算（下行 + 上行）────────────────────────────────────────

def _precompute_windows(history_df: pd.DataFrame, dte: int) -> list[tuple]:
    """预计算每个下行窗口 (start_date, start_price, window_min, drop_pct)。"""
    if history_df.empty:
        return []
    trading_dte = trading_days(dte)
    windows = []
    for i in range(len(history_df) - trading_dte):
        window = history_df.iloc[i + 1: i + trading_dte + 1]
        start_price = float(history_df["Close"].iloc[i])
        if start_price <= 0:
            continue
        window_min = float(window["Low"].min())
        drop_pct = (start_price - window_min) / start_price
        windows.append((history_df.index[i], start_price, window_min, drop_pct))
    return windows


def _precompute_up_windows(history_df: pd.DataFrame, dte: int) -> list[tuple]:
    """预计算每个上行窗口 (start_date, start_price, window_max, gain_pct)。"""
    if history_df.empty:
        return []
    trading_dte = trading_days(dte)
    windows = []
    for i in range(len(history_df) - trading_dte):
        window = history_df.iloc[i + 1: i + trading_dte + 1]
        start_price = float(history_df["Close"].iloc[i])
        if start_price <= 0:
            continue
        window_max = float(window["High"].max())
        gain_pct = (window_max - start_price) / start_price
        windows.append((history_df.index[i], start_price, window_max, gain_pct))
    return windows


def _independent_sample_count(windows: list[tuple], trading_dte: int) -> int:
    """按 trading_dte 步长跳跃取样，返回互不重叠窗口数（用于暴露真实统计独立性）。"""
    if not windows:
        return 0
    step = max(1, trading_dte)
    return len(windows[::step])


def _calc_empirical_win_rate(history_df: pd.DataFrame, dte: int, current_price: float, strike: float,
                              _windows: list[tuple] | None = None) -> dict:
    """sell_put 经验胜率：股价从未跌破行权价的窗口比例。

    返回 dict：win_rate（重叠窗口胜率）、total_windows（重叠窗口总数）、
    safe_windows、independent_windows（按 DTE 步长跳跃取样的独立样本数，
    用于让调用方判断胜率的统计可信度）、triggered_events。
    """
    empty_result = {"win_rate": None, "total_windows": 0, "safe_windows": 0,
                     "independent_windows": 0, "triggered_events": []}
    if history_df.empty or current_price <= 0:
        return empty_result

    required_drop_pct = (current_price - strike) / current_price
    if required_drop_pct <= 0:
        return {**empty_result, "win_rate": 0.0}

    if _windows is None:
        _windows = _precompute_windows(history_df, dte)

    total_windows = len(_windows)
    safe_windows = 0
    triggered_events: list[dict] = []
    trading_dte = trading_days(dte)

    for start_date, start_price, window_min, drop_pct in _windows:
        if drop_pct < required_drop_pct:
            safe_windows += 1
        else:
            if not triggered_events or (
                start_date - datetime.strptime(triggered_events[-1]["date"], "%Y-%m-%d")
                .replace(tzinfo=start_date.tzinfo)
            ).days > trading_dte:
                triggered_events.append({
                    "date": start_date.strftime("%Y-%m-%d"),
                    "start_price": round(start_price, 2),
                    "min_price": round(window_min, 2),
                    "drawdown_pct": round(drop_pct * 100, 2),
                })
            else:
                last = triggered_events[-1]
                if drop_pct * 100 > last["drawdown_pct"]:
                    last["min_price"] = round(window_min, 2)
                    last["drawdown_pct"] = round(drop_pct * 100, 2)

    if total_windows == 0:
        return empty_result

    return {
        "win_rate": safe_windows / total_windows,
        "total_windows": total_windows,
        "safe_windows": safe_windows,
        "independent_windows": _independent_sample_count(_windows, trading_dte),
        "triggered_events": triggered_events,
    }


def _empirical_win_call(up_windows: list[tuple], distance_pct: float) -> float | None:
    """buy_call / sell_call 经验胜率：基于上行窗口。"""
    if not up_windows:
        return None
    target = distance_pct / 100
    # buy_call: wins if stock DID gain >= target
    wins = sum(1 for _, _, _, gain in up_windows if gain >= target)
    return round(wins / len(up_windows) * 100, 1)


def _empirical_win_put_buy(down_windows: list[tuple], distance_pct: float) -> float | None:
    """buy_put 经验胜率：基于下行窗口。"""
    if not down_windows:
        return None
    target = distance_pct / 100
    wins = sum(1 for _, _, _, drop in down_windows if drop >= target)
    return round(wins / len(down_windows) * 100, 1)


# ─── 技术指标辅助（Buy Call timing）────────────────────────────────────────────

def _calc_rsi(closes: pd.Series, period: int = 14) -> float:
    """RSI-14（Wilder 平滑，与行情软件一致）。数据不足时返回中性值 50.0。"""
    if len(closes) < period + 1:
        return 50.0
    delta = closes.diff()
    gain  = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss  = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    last_loss = float(loss.iloc[-1])
    rs  = float(gain.iloc[-1]) / last_loss if last_loss > 0 else 100.0
    rsi = 100.0 - 100.0 / (1.0 + rs)
    return round(rsi, 1) if not math.isnan(rsi) else 50.0


def _calc_macd(closes: pd.Series) -> dict:
    """MACD 12-26-9。返回 histogram、bullish、accelerating。"""
    ema12  = closes.ewm(span=12, adjust=False).mean()
    ema26  = closes.ewm(span=26, adjust=False).mean()
    macd   = ema12 - ema26
    signal = macd.ewm(span=9, adjust=False).mean()
    hist   = macd - signal
    h_last = float(hist.iloc[-1])
    h_prev = float(hist.iloc[-2]) if len(hist) >= 2 else h_last
    return {
        "histogram":    round(h_last, 4),
        "bullish":      h_last > 0,
        "accelerating": h_last > h_prev,
    }


# ─── 综合评分算法 ─────────────────────────────────────────────────────────────

def _score(opt: dict) -> float:
    """
    机构级评分：卖方策略以 ROC / IV溢价 / σ-距离甜点 为核心权重；
    买方策略以 技术时机（RSI/MACD/趋势）/ IV 便宜度 / Delta 甜点 为核心权重。
    """
    strategy = opt.get("strategy", "sell_put")
    liq = opt.get("liquidityScore", 5) / 10

    if strategy in ("sell_put", "sell_call"):
        # ROC 甜点：12-25%（过低无意义，过高风险大）
        roc_val = opt.get("roc") or opt.get("annualizedReturn") or 0
        if roc_val < 12:
            roc_score = max(0.0, roc_val / 12) * 0.4
        elif roc_val <= 25:
            roc_score = 0.4 + (roc_val - 12) / 13 * 0.6
        else:
            roc_score = max(0.3, 1.0 - (roc_val - 25) / 30 * 0.7)

        # IV 溢价（IV 相对 HV 的超额）：越高越好（卖方时机判断核心指标）
        iv_prem = opt.get("ivPremium") or 0
        if iv_prem <= 0:
            iv_prem_score = max(0.0, 0.3 + iv_prem / 100 * 0.3)
        elif iv_prem <= 50:
            iv_prem_score = 0.3 + iv_prem / 50 * 0.7
        else:
            iv_prem_score = max(0.7, 1.0 - (iv_prem - 50) / 100 * 0.3)

        # Delta 甜点：0.15-0.30
        delta_abs = abs(opt.get("delta") or 0.20)
        if 0.15 <= delta_abs <= 0.30:
            delta_score = 1.0
        elif delta_abs < 0.15:
            delta_score = max(0.2, delta_abs / 0.15)
        else:
            delta_score = max(0.2, 1.0 - (delta_abs - 0.30) / 0.25)

        # σ-距离甜点：1.0-1.5σ，峰值 1.2σ
        std_dist = opt.get("stdDistance") or 0
        if std_dist <= 0:
            std_dist_score = 0.0
        elif std_dist < 1.0:
            std_dist_score = std_dist / 1.0 * 0.4
        elif std_dist <= 1.2:
            std_dist_score = 0.4 + (std_dist - 1.0) / 0.2 * 0.6
        elif std_dist <= 1.5:
            std_dist_score = max(0.7, 1.0 - (std_dist - 1.2) / 0.3 * 0.3)
        else:
            std_dist_score = max(0.3, 0.7 - (std_dist - 1.5) / 1.5 * 0.4)

        return (
            roc_score * 0.30
            + iv_prem_score * 0.25
            + delta_score * 0.20
            + std_dist_score * 0.15
            + liq * 0.10
        )

    # ── 买方策略：技术时机主导，IV 便宜度次之 ──
    # 技术时机（RSI + MACD + 双均线）；买 Put 看跌，所有方向性信号取反
    bullish = strategy == "buy_call"
    rsi_val = opt.get("rsi") or 50.0
    if not bullish:
        rsi_val = 100 - rsi_val
    rsi_s = (
        1.0 if 45 <= rsi_val <= 65 else
        0.6 if (35 <= rsi_val < 45 or 65 < rsi_val <= 70) else
        0.2 if rsi_val > 70 else 0.1
    )

    def agrees(field: str) -> bool:
        value = opt.get(field)
        return value is not None and bool(value) == bullish

    macd_s = (
        1.0 if agrees("macdBullish") and agrees("macdAccel") else
        0.7 if agrees("macdBullish") else 0.3
    )
    trend_s = (
        1.0 if agrees("aboveSma50") and agrees("aboveSma200") else
        0.65 if agrees("aboveSma50") else 0.2
    )
    tech_score = rsi_s * 0.40 + macd_s * 0.35 + trend_s * 0.25

    # IV 便宜度（买方要低 IV Rank — 期权便宜才买）
    iv_cheap = 1.0 - min(opt.get("ivRank", 50) / 100.0, 1.0)

    # Delta 甜点（0.35-0.55：足够方向性但不过度高 gamma）
    delta_abs = abs(opt.get("delta") or 0.40)
    delta_s = (
        1.0 if 0.35 <= delta_abs <= 0.55 else
        0.75 if 0.30 <= delta_abs <= 0.65 else 0.35
    )

    touched = opt.get("popEmpirical")
    pop_e = (40 if touched is None else touched) / 100

    return (
        tech_score * 0.35
        + iv_cheap  * 0.25
        + delta_s   * 0.25
        + pop_e     * 0.10
        + liq       * 0.05
    )


# ─── 单条期权行处理 ───────────────────────────────────────────────────────────

def _process_row(
    row,
    symbol: str,
    current_price: float,
    history_1y: pd.DataFrame,
    hist_vol: float,
    support_level: float,
    sma50: float,
    strategy: str,
    date_str: str,
    today: datetime,
    down_windows: list[tuple] | None = None,
    up_windows: list[tuple] | None = None,
    earnings_date_str: str | None = None,
    days_to_earnings: int = 999,
    gap_risk_count: int = 0,
    ex_div_date: str | None = None,
    days_to_div: int = 999,
    rsi: float = 50.0,
    macd_info: dict | None = None,
    sma200: float | None = None,
    relaxed: bool = False,
    best_effort: bool = False,
    underlying_change_pct: float | None = None,
    source: str | None = None,
    atm_iv: float | None = None,
) -> dict | None:
    dte = (datetime.strptime(date_str, "%Y-%m-%d").date() - today.date()).days
    if dte <= 0:
        return None

    th = FILTER_PROFILES["best_effort" if best_effort else "relaxed" if relaxed else "strict"]

    strike = float(row["strike"])
    last_price = float(row["lastPrice"]) if not pd.isna(row["lastPrice"]) else 0.0
    bid = float(row["bid"]) if not pd.isna(row.get("bid", float("nan"))) else 0.0
    ask = float(row["ask"]) if not pd.isna(row.get("ask", float("nan"))) else 0.0
    iv = float(row["impliedVolatility"]) if not pd.isna(row["impliedVolatility"]) else 0.0
    volume = int(row["volume"]) if not pd.isna(row.get("volume", float("nan"))) else 0
    oi = int(row["openInterest"]) if not pd.isna(row.get("openInterest", float("nan"))) else 0

    quotes_live = all(math.isfinite(v) for v in (bid, ask)) and 0 < bid <= ask
    if not quotes_live and not best_effort:
        return None
    premium = (bid if strategy.startswith("sell_") else ask) if quotes_live else last_price
    if not all(math.isfinite(v) for v in (strike, premium, current_price, iv)):
        return None
    if premium < 0.05:
        return None

    if quotes_live:
        # 报价反推不出 IV，Delta 和概率都没有依据，不能拿历史波动率冒充
        if iv < 0.005:
            return None
    else:
        # 盘前/休市时 bid=ask=0，来源的 IV 是垃圾值，用历史波动率重估（结果标为 stale）
        iv = hist_vol

    if volume < th.vol_min or oi < th.oi_min:
        return None

    bid_ask_spread = round(ask - bid, 2)
    bid_ask_spread_pct = round((bid_ask_spread / premium * 100) if premium > 0 else 100, 1)

    is_put = strategy in ("sell_put", "buy_put")
    bs_type = "put" if is_put else "call"

    if is_put:
        if strike >= current_price:
            return None
        distance_pct = round((current_price - strike) / current_price * 100, 1)
        break_even = round(strike - premium, 2)
        if strategy == "sell_put":
            max_profit = round(premium * 100, 2)
            max_loss = round((strike - premium) * 100, 2)
        else:
            max_profit = round((strike - premium) * 100, 2)
            max_loss = round(premium * 100, 2)
    else:
        if strike <= current_price:
            return None
        distance_pct = round((strike - current_price) / current_price * 100, 1)
        break_even = round(strike + premium, 2)
        if strategy == "sell_call":
            max_profit = round(premium * 100, 2)
            max_loss = None
        else:
            max_profit = None
            max_loss = round(premium * 100, 2)

    if strategy in ("sell_put", "sell_call"):
        if not (7 <= dte <= 60):
            return None
    else:
        if not (14 <= dte <= 180):
            return None

    return_pct = round(premium / strike * 100, 2)
    annualized_return = round(return_pct * (365 / max(dte, 1)), 1)

    # 距离过滤（避免深 OTM 垃圾期权）
    if strategy in ("sell_put", "sell_call"):
        if not (th.dist_min <= distance_pct <= th.dist_max):
            return None
        if strategy == "sell_put" and (annualized_return < th.ann_min_sp or annualized_return > th.ann_max):
            return None
        if strategy == "sell_call" and (annualized_return < th.ann_min_sc or annualized_return > th.ann_max):
            return None
    else:
        if distance_pct > th.buy_dist_max:  # 买方不要太深 OTM
            return None

    if strategy == "buy_call" and current_price < sma50 and not best_effort:
        return None

    # ── 机构标准：σ-标准化距离（1.2σ 为甜点，≥ 1.0σ 为最低准入）──
    exp_move_pct_raw = iv * math.sqrt(dte / 365) * 100
    std_distance = round(distance_pct / exp_move_pct_raw, 2) if exp_move_pct_raw > 0 else None
    if strategy in ("sell_put", "sell_call") and std_distance is not None and std_distance < th.std_min:
        return None

    # ── 机构标准：ROC（权利金/最大亏损 年化）──
    if strategy == "sell_put" and (strike - premium) > 0:
        roc = round(premium / (strike - premium) * (365 / dte) * 100, 1)
    elif strategy == "sell_call":
        roc = round(premium / strike * (365 / dte) * 100, 1)
    else:
        roc = None
    if strategy in ("sell_put", "sell_call") and roc is not None and roc > th.roc_max:
        return None

    # 期权贵不贵用同到期日的平值 IV 判断；行权价自身的 IV 含 skew，越价外越虚高
    level_iv = atm_iv if atm_iv and quotes_live else iv
    iv_premium = round((level_iv - hist_vol) / hist_vol * 100, 1) if hist_vol > 0 else None

    iv_hv_ratio = round(level_iv / hist_vol, 2) if hist_vol > 0 else None
    iv_rank = calc_iv_rank(history_1y, level_iv)
    greeks = calc_black_scholes(current_price, strike, dte, iv, bs_type)
    exp_move = calc_expected_move(current_price, iv, dte)

    # Delta 过滤（核心质量门槛）
    if greeks:
        d_abs = abs(greeks["delta"])
        if strategy in ("sell_put", "sell_call"):
            # 卖方甜点：Delta 0.10-0.40（太低=深OTM低回报，太高=高风险）
            if not (th.delta_min <= d_abs <= th.delta_max):
                return None
        elif strategy == "buy_call":
            # 买方需要足够方向性敞口
            if d_abs < th.delta_buy_min:
                return None
        elif strategy == "buy_put":
            if d_abs < th.delta_buy_min:
                return None

    # ── 四种策略的经验胜率 ──
    pop_sample_size = None
    pop_independent_sample_size = None
    if strategy == "sell_put":
        win_stats = _calc_empirical_win_rate(history_1y, dte, current_price, strike, down_windows)
        pop_empirical = round(win_stats["win_rate"] * 100, 1) if win_stats["win_rate"] is not None else None
        pop_sample_size = win_stats["total_windows"]
        pop_independent_sample_size = win_stats["independent_windows"]
        if (pop_empirical is None or pop_empirical < th.pop_min) and not best_effort:
            return None
    elif strategy == "buy_put":
        pop_empirical = _empirical_win_put_buy(down_windows, distance_pct)
    elif strategy == "buy_call":
        pop_empirical = _empirical_win_call(up_windows, distance_pct)
    elif strategy == "sell_call":
        # sell_call: win if stock did NOT rise above strike
        if up_windows:
            wins = sum(1 for _, _, _, gain in up_windows if gain < distance_pct / 100)
            pop_empirical = round(wins / len(up_windows) * 100, 1)
        else:
            pop_empirical = greeks["pop"] if greeks else None
    else:
        pop_empirical = greeks["pop"] if greeks else None

    # 到期时越过盈亏平衡点的模型概率
    above = prob_above(current_price, break_even, dte, iv)
    pop_profit = round((above if strategy in ("sell_put", "buy_call") else 1 - above) * 100, 1)

    theta_per_contract = None
    vega_per_contract = None
    if greeks:
        theta_per_contract = round(greeks["theta_day"] * 100, 2)
        vega_per_contract = round(greeks["vega_1pct"] * 100, 2)

    liquidity_score = _liquidity_score(volume, oi, bid_ask_spread_pct)
    dividend_risk = bool(ex_div_date and 0 <= days_to_div <= dte)

    # 每合约所需资金
    if strategy == "sell_put":
        capital_required = round(strike * 100, 0)
    elif strategy in ("buy_call", "buy_put"):
        capital_required = round(premium * 100, 0)
    else:
        capital_required = None   # sell_call 需要保证金，各券商不同

    result = {
        "symbol": symbol,
        "strategy": strategy,
        "currentPrice": round(current_price, 2),
        "strike": strike,
        "premium": round(premium, 2),
        "bid": round(bid, 2),
        "ask": round(ask, 2),
        "expirationDate": date_str,
        "dte": dte,
        "distancePct": distance_pct,
        "breakEven": break_even,
        "expectedMoveUpper": exp_move["upper"],
        "expectedMoveLower": exp_move["lower"],
        "expectedMovePct": exp_move["move_pct"],
        "maxProfit": max_profit,
        "maxLoss": max_loss,
        # 买方付出权利金，「权利金 / 行权价」不是收益
        "annualizedReturn": annualized_return if strategy.startswith("sell_") else None,
        "returnPct": return_pct if strategy.startswith("sell_") else None,
        "delta": greeks["delta"] if greeks else None,
        "gamma": greeks["gamma"] if greeks else None,
        "thetaPerDay": theta_per_contract,
        "vegaPerPct": vega_per_contract,
        "impliedVolatility": round(iv * 100, 1),
        "atmIv": round(level_iv * 100, 1),
        "histVolatility": round(hist_vol * 100, 1),
        "ivHvRatio": iv_hv_ratio,
        "ivRank": iv_rank,
        "bidAskSpread": bid_ask_spread,
        "bidAskSpreadPct": bid_ask_spread_pct,
        "wideSpread": bid_ask_spread_pct > WIDE_SPREAD_PCT,
        "popTheoretical": (round(100 - greeks["pop"], 1)
                           if strategy in ("sell_call", "buy_put") else greeks["pop"]) if greeks else None,
        "popEmpirical": pop_empirical,
        "popEmpiricalSampleSize": pop_sample_size,
        "popEmpiricalIndependentSampleSize": pop_independent_sample_size,
        "popProfit": pop_profit,
        "p50": None,   # 计算较重，只在选出最终结果后填
        "volume": volume,
        "openInterest": oi,
        "liquidityScore": liquidity_score,
        "supportLevel": round(support_level, 2),
        "riskScore": round(strike / support_level, 2) if support_level > 0 else 1.0,
        "capitalRequired": capital_required,
        "aboveSma50": current_price >= sma50,
        "earningsDate": earnings_date_str,
        "earningsKnown": earnings_date_str is not None or symbol in ETFS,
        "earningsRisk": bool(0 <= days_to_earnings <= dte),
        "exDivDate": ex_div_date,
        "dividendRisk": dividend_risk,
        "gapRiskCount": gap_risk_count,
        "gapRisk": gap_risk_count >= 3,
        "stdDistance": std_distance,
        "roc": roc,
        "ivPremium": iv_premium,
        "rsi": rsi,
        "macdBullish":   macd_info.get("bullish")      if macd_info else None,
        "macdAccel":     macd_info.get("accelerating") if macd_info else None,
        "macdHistogram": macd_info.get("histogram")    if macd_info else None,
        "aboveSma200":   (current_price >= sma200)     if sma200 is not None else None,
        "relaxed": relaxed,
        "stale": not quotes_live,
        "bestEffort": best_effort,
        "underlyingChangePct": underlying_change_pct,
        "source": source,
    }
    result["score"] = round(_score(result), 4)
    return result


# ─── 单只 ticker 处理（供并发调用）──────────────────────────────────────────

def _process_ticker(
    symbol: str,
    strategies: list[str],
    today: datetime,
    dte_min: int,
    dte_max: int,
    earnings_map: dict,
    dividend_map: dict,
    needs_down: bool,
    needs_up: bool,
    relaxed: bool = False,
    best_effort: bool = False,
    profile: str = "advanced",
    fee_per_contract: float = 0.65,
    slippage_per_share: float = 0.01,
) -> list[dict] | None:
    """返回 None 表示该标的取不到数据（区别于有数据但无合约通过筛选）。"""
    try:
        ticker = yf.Ticker(symbol)
        # 历史日线优先 CBOE（不封机房 IP、无配额），yfinance 仅兜底
        history = cboe.fetch_history(symbol)
        if history.empty:
            history = ticker.history(period="1y")
        if history.empty:
            return None

        current_price = float(history["Close"].iloc[-1])
        daily_ret = history["Close"].pct_change().dropna()
        hist_vol = float(daily_ret.std() * math.sqrt(252))
        sma50 = float(history["Close"].tail(50).mean())
        support_level = float(history["Close"].tail(126).quantile(0.20))
        rsi       = _calc_rsi(history["Close"])
        macd_info = _calc_macd(history["Close"])
        sma200    = float(history["Close"].tail(200).mean()) if len(history) >= 200 else None

        days_to_earnings = earnings_map.get(symbol, 999)
        earnings_date_str = (
            (today + timedelta(days=days_to_earnings)).strftime("%Y-%m-%d")
            if days_to_earnings < 999 else None
        )

        ex_div_date = dividend_map.get(symbol)
        days_to_div = 999
        if ex_div_date:
            try:
                days_to_div = (date.fromisoformat(ex_div_date) - today.date()).days
            except ValueError:
                ex_div_date = None

        gap_risk_count = int((daily_ret < -0.05).sum())

        # 期权链数据源见 chains.fetch，都取不到时用 yfinance 兜底
        src_data, source = chains.fetch(symbol, dte_min, dte_max, 4)
        source = source or "yfinance"

        underlying_change_pct = src_data["change_pct"] if src_data else None
        if src_data and src_data.get("current_price"):
            current_price = src_data["current_price"]

        exp_dates = sorted(src_data["chains"].keys()) if src_data else ticker.options
        if not exp_dates:
            return None

        valid_dates = []
        for date_str in exp_dates:
            dte_check = (datetime.strptime(date_str, "%Y-%m-%d").date() - today.date()).days
            if dte_min <= dte_check <= dte_max:
                valid_dates.append((date_str, dte_check))
        if not valid_dates:
            return []

        if len(valid_dates) > 4:
            indices = [0, len(valid_dates) // 3, len(valid_dates) * 2 // 3, len(valid_dates) - 1]
            valid_dates = [valid_dates[i] for i in sorted(set(indices))]

        results = []
        for date_str, dte_val in valid_dates:
            down_win = _precompute_windows(history, dte_val) if needs_down else None
            up_win = _precompute_up_windows(history, dte_val) if needs_up else None
            if src_data:
                cc = src_data["chains"].get(date_str)
                if cc is None:
                    continue
                puts_df, calls_df = cc["puts"], cc["calls"]
            else:
                try:
                    chain = ticker.option_chain(date_str)
                except Exception as e:
                    logger.warning("[scanner] %s %s option_chain 失败: %s", symbol, date_str, e)
                    continue
                solved = chains.solve_iv({"puts": chain.puts, "calls": chain.calls}, current_price, dte_val)
                puts_df, calls_df = solved["puts"], solved["calls"]
            atm_ivs = [v for v in (_atm_iv(puts_df, current_price), _atm_iv(calls_df, current_price)) if v]
            atm_iv = sum(atm_ivs) / len(atm_ivs) if atm_ivs else None

            for strategy in strategies:
                rows = puts_df if strategy in ("sell_put", "buy_put") else calls_df
                for _, row in rows.iterrows():
                    if profile == "simple":
                        item = evaluate_put(row, symbol, current_price, date_str, dte_val,
                                            fee_per_contract, slippage_per_share)
                        if item:
                            item["source"] = source
                            results.append(item)
                        continue
                    item = _process_row(
                        row, symbol, current_price, history,
                        hist_vol, support_level, sma50,
                        strategy, date_str, today,
                        down_windows=down_win,
                        up_windows=up_win,
                        earnings_date_str=earnings_date_str,
                        days_to_earnings=days_to_earnings,
                        gap_risk_count=gap_risk_count,
                        ex_div_date=ex_div_date,
                        days_to_div=days_to_div,
                        rsi=rsi,
                        macd_info=macd_info,
                        sma200=sma200,
                        relaxed=relaxed,
                        best_effort=best_effort,
                        underlying_change_pct=underlying_change_pct,
                        source=source,
                        atm_iv=atm_iv,
                    )
                    if item:
                        results.append(item)

        return results

    except Exception as e:
        logger.warning("[scanner] %s 错误: %s", symbol, e)
        return None


# ─── 主扫描函数 ───────────────────────────────────────────────────────────────

def scan_options(
    strategies: list[str] | None = None,
    dte_min: int = 7,
    dte_max: int = 60,
    min_iv_rank: float = 0,
    relaxed: bool = False,
    best_effort: bool = False,
    profile: str = "advanced",
    fee_per_contract: float = 0.65,
    slippage_per_share: float = 0.01,
    max_capital: float = 0,
) -> list[dict]:
    if strategies is None:
        strategies = ["sell_put"]

    simple = profile == "simple"
    if simple:
        strategies = ["sell_put"]
        dte_min, dte_max = max(30, dte_min), min(45, dte_max)
    today = datetime.now(ZoneInfo("America/New_York")).replace(tzinfo=None)
    earnings_map = {} if simple else _fetch_earnings_map()
    dividend_map = {} if simple else _fetch_dividend_map()

    needs_down = not simple and any(s in strategies for s in ("sell_put", "buy_put"))
    needs_up = not simple and any(s in strategies for s in ("buy_call", "sell_call"))

    tickers = SIMPLE_TICKERS if simple else TICKERS
    chains.prefetch_quotes(list(tickers))
    results: list[dict] = []
    tickers_with_data = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {
            pool.submit(
                _process_ticker,
                sym, strategies, today, dte_min, dte_max,
                earnings_map, dividend_map, needs_down, needs_up, relaxed, best_effort,
                profile, fee_per_contract, slippage_per_share,
            ): sym
            for sym in tickers
        }
        for fut in as_completed(futures):
            rows = fut.result()
            if rows is not None:
                tickers_with_data += 1
                results.extend(rows)
    if tickers_with_data == 0:
        raise chains.DataSourceUnavailable(chains.UNAVAILABLE_MSG)

    if min_iv_rank > 0:
        results = [r for r in results if (r.get("ivRank") or 0) >= min_iv_rank]

    if simple:
        if max_capital > 0:
            results = [r for r in results if r["capitalRequired"] <= max_capital]
        results.sort(key=lambda r: (abs(abs(r["delta"]) - 0.20), r["bidAskSpreadPct"],
                                    -r["netReturnPct"], r["symbol"], r["expirationDate"], r["strike"]))
    else:
        # 跨财报的 IV 虚高会抬高评分，价差过大的成交时要多付一截，都排在正常合约后面
        results.sort(key=lambda x: (x["earningsRisk"], x["wideSpread"], -x["score"]))

    seen: set[tuple] = set()
    top: list[dict] = []
    for r in results:
        key = (r["symbol"], r["strategy"])
        if key not in seen:
            top.append(r)
            seen.add(key)
        if len(top) >= 50:
            break

    if not simple:
        for r in top:
            r["p50"] = calc_p50(r["currentPrice"], r["strike"], r["premium"], r["dte"],
                                r["impliedVolatility"] / 100, r["strategy"],
                                half_spread=(r["ask"] - r["bid"]) / 2)
    return top
