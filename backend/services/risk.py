"""
专业组合风险台：Beta 加权 Delta（SPY 等价敞口）、相关性/行业集中度、
历史模拟 VaR、情景压力测试（2008/COVID 等大盘涨跌）。

价格、Beta 和波动率（近 21 日实际波动）来自日线历史；持仓来自 SQLite。
取不到行情的标的不计入任何数字，在 missingSymbols 里列出。
"""
import logging
import math
from datetime import datetime

import pandas as pd

from database import get_conn
from . import history
from .chains import DataSourceUnavailable
from .greeks import calc_black_scholes

logger = logging.getLogger(__name__)

# 简化行业映射（用于集中度分析）
SECTOR_MAP = {
    "AAPL": "科技", "MSFT": "科技", "NVDA": "科技", "AMZN": "消费", "GOOGL": "科技",
    "META": "科技", "TSLA": "消费", "CRM": "科技", "NFLX": "科技", "AVGO": "科技",
    "AMD": "科技", "ORCL": "科技", "ADBE": "科技", "CSCO": "科技", "INTC": "科技",
    "QCOM": "科技", "NOW": "科技", "UBER": "科技", "PLTR": "科技", "SMCI": "科技",
    "SPY": "指数ETF", "QQQ": "指数ETF", "IWM": "指数ETF", "GLD": "商品",
    "COIN": "加密", "MSTR": "加密",
    "JPM": "金融", "V": "金融", "BAC": "金融", "GS": "金融", "MS": "金融",
    "WFC": "金融", "BLK": "金融", "SCHW": "金融", "BX": "金融",
    "UNH": "医疗", "LLY": "医疗", "ABBV": "医疗", "TMO": "医疗",
    "COST": "消费", "HD": "消费", "NKE": "消费", "SBUX": "消费", "TGT": "消费",
    "DIS": "消费", "XOM": "能源", "CVX": "能源", "SLB": "能源",
    "BA": "工业", "CAT": "工业", "GE": "工业", "LIN": "材料",
}

# 历史压力情景（大盘涨跌幅，个股按 Beta 放大 + IV 冲击的绝对波动点数）
STRESS_SCENARIOS = {
    "2008金融危机": {"priceShock": -0.40, "ivShock": 0.40},
    "2020疫情暴跌": {"priceShock": -0.30, "ivShock": 0.50},
    "2018Q4回调": {"priceShock": -0.15, "ivShock": 0.15},
    "闪崩-10%": {"priceShock": -0.10, "ivShock": 0.10},
    "温和上涨+5%": {"priceShock": 0.05, "ivShock": -0.05},
    "强势上涨+10%": {"priceShock": 0.10, "ivShock": -0.08},
}


_MAX_DROP = -0.95   # 高 Beta 放大后的单只标的跌幅下限，股价不能归零或变负


def _returns(symbol: str) -> pd.Series | None:
    hist = history.daily(symbol)
    if hist.empty or len(hist) < 30:
        return None
    return hist["Close"].pct_change().dropna()


def _beta(stock_ret: pd.Series, spy_ret: pd.Series) -> float | None:
    aligned = pd.concat([stock_ret, spy_ret], axis=1, join="inner").dropna()
    if len(aligned) < 30:
        return None
    s, m = aligned.iloc[:, 0], aligned.iloc[:, 1]
    var_m = m.var()
    if var_m <= 0:
        return None
    return round(float(s.cov(m) / var_m), 2)


def _load_open_positions() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM positions WHERE status='open' OR status IS NULL"
        ).fetchall()
    return [dict(r) for r in rows]


def _load_stock_holdings() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM stock_holdings").fetchall()
    return [dict(r) for r in rows]


def _latest_account_snapshot() -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM account_snapshots ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def _beta_or_market(beta_map: dict, symbol: str) -> float:
    """算不出 Beta 时按 1 处理；0 是有效值（如黄金），不能当成缺失。"""
    beta = beta_map.get(symbol)
    return 1.0 if beta is None else beta


def _option_legs(positions: list[dict], price_map: dict, ret_map: dict, today) -> list[dict]:
    """把期权持仓整理成估值参数；没有现价的跳过。"""
    legs = []
    for pos in positions:
        sym = pos["symbol"]
        spot = price_map.get(sym)
        if not spot:
            continue
        exp = datetime.strptime(pos["expiration_date"], "%Y-%m-%d").date()
        r = ret_map.get(sym)
        legs.append({
            "id": pos["id"], "symbol": sym, "strategy": pos["strategy"],
            "spot": spot, "strike": pos["strike"], "dte": max(1, (exp - today).days),
            "sigma": float(r.tail(21).std() * math.sqrt(252)) if r is not None and len(r) >= 21 else 0.3,
            "type": "put" if "put" in pos["strategy"] else "call",
            "mult": pos["quantity"] * 100 * (-1 if pos["strategy"].startswith("sell_") else 1),
        })
    return legs


def _leg_pnl(leg: dict, price_change: float, iv_change: float = 0.0, days: int = 0) -> float:
    """标的涨跌 price_change、IV 变动 iv_change、过去 days 天后，这条腿的盈亏（完整重估）。"""
    base = _reval_price(leg["spot"], leg["strike"], leg["dte"], leg["sigma"], leg["type"])
    new = _reval_price(leg["spot"] * (1 + price_change), leg["strike"], leg["dte"] - days,
                       max(min(0.05, leg["sigma"]), leg["sigma"] + iv_change), leg["type"])
    return (new - base) * leg["mult"]


def _stock_exposure(holdings: list[dict], price_map: dict, beta_map: dict, spy_price: float | None) -> dict:
    """正股在 delta / beta加权delta / 行业与个股集中度 上的贡献（delta=1/股，多头持仓）。"""
    total_delta = 0.0
    beta_weighted_delta = 0.0
    by_sector: dict[str, float] = {}
    by_symbol_exposure: dict[str, float] = {}
    details = []

    for h in holdings:
        sym = h["symbol"]
        S = price_map.get(sym)
        if not S:
            continue
        qty = h["quantity"]
        total_delta += qty

        beta = _beta_or_market(beta_map, sym)
        bwd = qty * S * beta / spy_price if spy_price else None
        beta_weighted_delta += bwd or 0.0

        notional = abs(qty) * S
        sector = SECTOR_MAP.get(sym, "其他")
        by_sector[sector] = by_sector.get(sector, 0) + notional
        by_symbol_exposure[sym] = by_symbol_exposure.get(sym, 0) + notional

        details.append({
            "symbol": sym, "quantity": qty, "beta": beta,
            "delta": round(float(qty), 1),
            "betaWeightedDelta": round(bwd, 2) if bwd is not None else None,
        })

    return {
        "totalDelta": total_delta,
        "betaWeightedDelta": beta_weighted_delta,
        "bySector": by_sector,
        "bySymbolExposure": by_symbol_exposure,
        "details": details,
    }


def analyze_portfolio() -> dict:
    positions = _load_open_positions()
    stock_holdings = _load_stock_holdings()
    if not positions and not stock_holdings:
        return {"empty": True}

    symbols = sorted({p["symbol"] for p in positions} | {h["symbol"] for h in stock_holdings})
    today = datetime.now().date()

    spy_ret = _returns("SPY")
    ret_map = {sym: _returns(sym) for sym in symbols}
    beta_map = {
        sym: (_beta(r, spy_ret) if (r is not None and spy_ret is not None) else None)
        for sym, r in ret_map.items()
    }

    # 现价：各标的日线最后一根收盘
    price_map = {}
    for sym in {*symbols, "SPY"}:
        hist = history.daily(sym)
        price_map[sym] = float(hist["Close"].iloc[-1]) if not hist.empty else None
    missing = [sym for sym in symbols if not price_map[sym]]
    if len(missing) == len(symbols):
        raise DataSourceUnavailable("行情数据源暂时不可用（所有持仓标的都取不到日线），请稍后再试")

    total_delta = total_theta = total_vega = 0.0
    beta_weighted_delta = 0.0
    spy_price = price_map["SPY"]
    by_sector: dict[str, float] = {}
    by_symbol_exposure: dict[str, float] = {}
    position_details = []

    for leg in _option_legs(positions, price_map, ret_map, today):
        sym, S = leg["symbol"], leg["spot"]
        bs = calc_black_scholes(S, leg["strike"], leg["dte"], leg["sigma"], leg["type"])
        if not bs:
            continue
        pos_delta = bs["delta"] * leg["mult"]

        total_delta += pos_delta
        total_theta += bs["theta_day"] * leg["mult"]
        total_vega += bs["vega_1pct"] * leg["mult"]

        beta = _beta_or_market(beta_map, sym)
        # Beta 加权 Delta：折算成 SPY 等价 delta（$ 敞口/SPY价）
        bwd = pos_delta * S * beta / spy_price if spy_price else None
        beta_weighted_delta += bwd or 0.0

        notional = abs(pos_delta) * S
        by_sector[SECTOR_MAP.get(sym, "其他")] = by_sector.get(SECTOR_MAP.get(sym, "其他"), 0) + notional
        by_symbol_exposure[sym] = by_symbol_exposure.get(sym, 0) + notional

        position_details.append({
            "id": leg["id"], "symbol": sym, "strategy": leg["strategy"],
            "beta": beta, "delta": round(pos_delta, 1),
            "betaWeightedDelta": round(bwd, 2) if bwd is not None else None,
        })

    stock_stats = _stock_exposure(stock_holdings, price_map, beta_map, spy_price)
    total_delta += stock_stats["totalDelta"]
    beta_weighted_delta += stock_stats["betaWeightedDelta"]
    for sector, notional in stock_stats["bySector"].items():
        by_sector[sector] = by_sector.get(sector, 0) + notional
    for sym, notional in stock_stats["bySymbolExposure"].items():
        by_symbol_exposure[sym] = by_symbol_exposure.get(sym, 0) + notional
    position_details.extend(stock_stats["details"])

    # ── 集中度：Herfindahl 指数 + top 占比 ──
    total_notional = sum(by_symbol_exposure.values()) or 1
    hhi = sum((v / total_notional) ** 2 for v in by_symbol_exposure.values())
    sector_pct = {k: round(v / total_notional * 100, 1) for k, v in sorted(by_sector.items(), key=lambda x: -x[1])}
    top_symbol = max(by_symbol_exposure.items(), key=lambda x: x[1]) if by_symbol_exposure else (None, 0)

    # ── 相关性矩阵（标的日收益）──
    corr = _correlation_matrix(ret_map)

    # ── 历史模拟 VaR（按各标的日收益完整重估）──
    var_metrics = _historical_var(positions, price_map, ret_map, today, stock_holdings=stock_holdings)

    # ── 情景压力测试 ──
    stress = _stress_test(positions, price_map, ret_map, today, stock_holdings=stock_holdings, beta_map=beta_map)
    margin_buffer = _margin_buffer(_latest_account_snapshot())

    return {
        "empty": False,
        "missingSymbols": missing,
        "greeks": {
            "totalDelta": round(total_delta, 1),
            "totalTheta": round(total_theta, 2),
            "totalVega": round(total_vega, 2),
            "betaWeightedDelta": round(beta_weighted_delta, 2) if spy_price else None,
            "spyEquivalent": round(beta_weighted_delta * spy_price, 0) if spy_price else None,
        },
        "concentration": {
            "hhi": round(hhi, 3),
            "hhiLabel": "高度集中" if hhi > 0.25 else "中度集中" if hhi > 0.15 else "分散",
            "topSymbol": top_symbol[0],
            "topSymbolPct": round(top_symbol[1] / total_notional * 100, 1),
            "bySector": sector_pct,
        },
        "correlation": corr,
        "var": var_metrics,
        "stress": stress,
        "marginBuffer": margin_buffer,
        "positions": position_details,
    }


def _correlation_matrix(ret_map: dict) -> dict:
    valid = {s: r for s, r in ret_map.items() if r is not None}
    if len(valid) < 2:
        return {"symbols": [], "matrix": []}
    df = pd.concat(valid.values(), axis=1, join="inner")
    df.columns = list(valid.keys())
    c = df.corr()
    syms = list(c.columns)
    matrix = [[round(float(c.iloc[i, j]), 2) for j in range(len(syms))] for i in range(len(syms))]
    return {"symbols": syms, "matrix": matrix}


def _historical_var(positions, price_map, ret_map, today, stock_holdings=None, confidence=0.95) -> dict:
    """一日历史模拟 VaR：把过去 1 年每天的涨跌套到当前持仓上，期权完整重估（IV 假设不变）。"""
    legs = [leg for leg in _option_legs(positions, price_map, ret_map, today)
            if ret_map.get(leg["symbol"]) is not None]
    stock_value: dict[str, float] = {}
    for h in (stock_holdings or []):
        sym = h["symbol"]
        if price_map.get(sym) and ret_map.get(sym) is not None:
            stock_value[sym] = stock_value.get(sym, 0) + h["quantity"] * price_map[sym]

    syms = sorted({leg["symbol"] for leg in legs} | set(stock_value))
    if not syms:
        return {"oneDayVar95": None, "expectedShortfall": None}

    df = pd.concat([ret_map[s] for s in syms], axis=1, join="inner").dropna()
    df.columns = syms
    if df.empty:
        return {"oneDayVar95": None, "expectedShortfall": None}

    pnl = pd.Series([
        sum(value * day[sym] for sym, value in stock_value.items())
        + sum(_leg_pnl(leg, day[leg["symbol"]], days=1) for leg in legs)
        for day in df.to_dict("records")
    ])
    var = float(pnl.quantile(1 - confidence))
    es = float(pnl[pnl <= var].mean())
    return {
        "oneDayVar95": round(-var, 2),
        "expectedShortfall": round(-es, 2),
        "sampleDays": len(pnl),
    }


def _stress_test(positions, price_map, ret_map, today, stock_holdings=None, beta_map=None) -> list[dict]:
    """各历史情景下的组合 P&L：大盘冲击按 Beta 放大到个股，期权完整重估。"""
    beta_map = beta_map or {}
    legs = _option_legs(positions, price_map, ret_map, today)
    out = []
    for name, sc in STRESS_SCENARIOS.items():
        def move(sym: str) -> float:
            return max(_MAX_DROP, sc["priceShock"] * _beta_or_market(beta_map, sym))

        total_pnl = sum(_leg_pnl(leg, move(leg["symbol"]), sc["ivShock"]) for leg in legs)
        for h in (stock_holdings or []):
            S = price_map.get(h["symbol"])
            if S:
                total_pnl += h["quantity"] * S * move(h["symbol"])
        out.append({"scenario": name, "pnl": round(total_pnl, 2), **sc})
    return out


def _margin_buffer(snapshot: dict | None) -> dict | None:
    """基于最新账户快照估算距保证金追缴的缓冲空间（线性近似：假设组合按现有比例整体涨跌，
    保证金要求随市值等比例变化）。没有快照时返回 None，风险台其余部分不受影响。"""
    if snapshot is None:
        return None

    nav = snapshot["net_asset_value"]
    total_margin_req = snapshot["total_margin_requirement"]
    total_mv = snapshot["total_market_value"]
    excess = nav - total_margin_req

    avg_margin_rate = total_margin_req / total_mv if total_mv > 0 else None
    buffer_pct = None
    if avg_margin_rate is not None and avg_margin_rate < 1:
        buffer_pct = round(excess / (total_mv * (1 - avg_margin_rate)) * 100, 1)

    imported_at = datetime.strptime(snapshot["imported_at"], "%Y-%m-%d %H:%M:%S")
    stale = (datetime.utcnow() - imported_at).total_seconds() > 24 * 3600

    return {
        "netAssetValue": round(nav, 2),
        "excessLiquidityEstimate": round(excess, 2),
        "bufferPctToMarginCall": buffer_pct,
        "asOf": snapshot["imported_at"],
        "stale": stale,
    }


def _reval_price(S, K, dte, sigma, opt_type) -> float:
    T = dte / 365.0
    if T <= 0 or sigma <= 0 or S <= 0:
        return max(0.0, (S - K) if opt_type == "call" else (K - S))
    d1 = (math.log(S / K) + (0.05 + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    nc = lambda x: (1.0 + math.erf(x / math.sqrt(2.0))) / 2.0
    if opt_type == "call":
        return S * nc(d1) - K * math.exp(-0.05 * T) * nc(d2)
    return K * math.exp(-0.05 * T) * nc(-d2) - S * nc(-d1)
