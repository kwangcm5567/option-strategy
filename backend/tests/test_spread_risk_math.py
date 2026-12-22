"""用逐腿独立计算核对扫描和风险台显示的数字。无网络依赖。"""
import math
import random
from datetime import date, datetime, timedelta
from statistics import NormalDist
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi import HTTPException

from routers import risk as risk_route
from services import cboe, chains, history, position_quotes, risk, spreads, vol
from services.greeks import calc_black_scholes
from services.payoff import _bs_price, compute

SPOT = 100.0
DTE = 35


def expiry(days: int) -> str:
    return (datetime.now(ZoneInfo("America/New_York")).date() + timedelta(days=days)).isoformat()


def side(kind: str, dte: int = DTE, base_iv: float = 0.28, skew: float = 0.12) -> pd.DataFrame:
    rows = []
    for k in range(80, 121, 2):
        iv = base_iv + abs(k - SPOT) / SPOT * skew
        p = _bs_price(SPOT, k, dte, iv, kind)
        rows.append({"strike": float(k), "lastPrice": p, "bid": p - 0.02, "ask": p + 0.02,
                     "impliedVolatility": iv, "volume": 500, "openInterest": 1000})
    return pd.DataFrame(rows)


def chain_data(dtes: tuple[int, ...] = (DTE,), **kw) -> dict:
    return {"current_price": SPOT, "iv30": None,
            "chains": {expiry(d): {"puts": side("put", d, **kw), "calls": side("call", d, **kw)} for d in dtes}}


def daily(vol_pct: float = 0.28, last: float = SPOT, beta: float = 1.0, noise: float = 0.0,
          seed: int = 1) -> pd.DataFrame:
    market = random.Random(seed)
    own = random.Random(seed + 99)
    price, closes = 1.0, []
    for _ in range(260):
        price *= 1 + beta * market.gauss(0, vol_pct / math.sqrt(252)) + own.gauss(0, noise)
        closes.append(price)
    idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=260)
    return pd.DataFrame({"Close": [c * last / closes[-1] for c in closes]}, index=idx)


# ═══ 价差 ═════════════════════════════════════════════════════════════════════

@pytest.fixture
def build(monkeypatch):
    def _build(strategy: str, realized: float = 0.28, **kw) -> list[dict]:
        monkeypatch.setattr(chains, "fetch", lambda *a, **k: (chain_data(**kw), "test"))
        monkeypatch.setattr(spreads, "_realized_vol", lambda _: realized)
        return spreads._build_for_ticker("TEST", strategy, 20, 55)
    return _build


def leg_sum(s: dict, key: str) -> float:
    return sum((1 if leg["action"] == "buy" else -1)
               * calc_black_scholes(SPOT, leg["strike"], s["dte"], leg["iv"], leg["type"])[key]
               for leg in s["legs"])


@pytest.mark.parametrize("strategy", ["bull_put", "bear_call", "bull_call", "bear_put", "iron_condor"])
def test_displayed_numbers_match_leg_by_leg_payoff(build, strategy):
    rows = build(strategy)
    assert rows
    for s in rows:
        assert s["strategy"] == strategy and s["dte"] == DTE
        truth = compute(s["legs"], SPOT, s["dte"], price_range_pct=0.5, points=2001)
        # 每条腿的权利金四舍五入到 $0.01，最多差几美元
        assert s["maxProfit"] == pytest.approx(truth["maxProfit"], abs=2.1)
        assert s["maxLoss"] == pytest.approx(-truth["maxLoss"], abs=2.1)
        shown = [s["lowerBreakEven"], s["upperBreakEven"]] if strategy == "iron_condor" else [s["breakEven"]]
        assert shown == pytest.approx(truth["breakEvens"], abs=0.03)
        assert s["netDelta"] == pytest.approx(leg_sum(s, "delta"), abs=0.003)
        assert s["netTheta"] == pytest.approx(leg_sum(s, "theta_day") * 100, abs=0.03)
        assert s["netVega"] == pytest.approx(leg_sum(s, "vega_1pct") * 100, abs=0.03)


@pytest.mark.parametrize("strategy,direction", [
    ("bull_put", 1), ("bull_call", 1), ("bear_call", -1), ("bear_put", -1),
])
def test_vertical_delta_points_the_right_way(build, strategy, direction):
    assert all(s["netDelta"] * direction > 0 for s in build(strategy))


def test_iron_condor_with_unequal_wings_uses_the_wider_one():
    def row(k: float, price: float) -> pd.Series:
        return pd.Series({"strike": k, "bid": price, "ask": price, "impliedVolatility": 0.3})
    bp = spreads._vertical(row(95, 2.0), row(90, 1.0), 100, 30, "bull_put", "2099-01-01")
    bc = spreads._vertical(row(105, 1.8), row(115, 0.6), 100, 30, "bear_call", "2099-01-01")
    ic = spreads._iron_condor(bp, bc, 100, "2099-01-01", 30)
    truth = compute(ic["legs"], 100, 30, price_range_pct=0.5, points=2001)
    assert ic["maxLoss"] == pytest.approx(-truth["maxLoss"]) == 780.0


@pytest.mark.parametrize("strategy", ["long_straddle", "long_strangle"])
def test_move_edge_is_only_the_half_spread_when_implied_equals_realized(build, strategy):
    fair = build(strategy, realized=0.30, base_iv=0.30, skew=0.0)[0]
    cheap = build(strategy, realized=0.45, base_iv=0.30, skew=0.0)[0]
    rich = build(strategy, realized=0.20, base_iv=0.30, skew=0.0)[0]
    # 两条腿都按 Ask 买，每腿比公允价多付 0.02
    assert fair["moveEdge"] == pytest.approx(-0.04 / fair["netDebit"] * 100, abs=0.2)
    assert cheap["moveEdge"] > 20 and rich["moveEdge"] < -20
    assert cheap["score"] > fair["score"] > rich["score"]


def test_move_edge_is_absent_without_history(monkeypatch):
    monkeypatch.setattr(chains, "fetch", lambda *a, **k: (chain_data(), "test"))
    monkeypatch.setattr(history, "daily", lambda _: pd.DataFrame())
    s = spreads._build_for_ticker("TEST", "long_straddle", 20, 55)[0]
    assert s["moveEdge"] is None and s["score"] == 0.5


# ═══ 风险台 ═══════════════════════════════════════════════════════════════════

HIST = {
    "SPY": daily(0.17, last=680.0),
    "NVDA": daily(0.17, last=105.0, beta=2.0, noise=0.008),
    "AAPL": daily(0.17, last=250.0, beta=1.1, noise=0.006, seed=1),
}


def put_position(symbol: str = "NVDA", strike: float = 100.0, strategy: str = "sell_put") -> dict:
    return {"id": 1, "symbol": symbol, "strategy": strategy, "strike": strike, "premium": 2.0,
            "quantity": 1, "expiration_date": (date.today() + timedelta(days=DTE)).isoformat()}


@pytest.fixture
def book(monkeypatch):
    def _book(positions=(), stocks=(), hist=HIST) -> dict:
        monkeypatch.setattr(risk, "_load_open_positions", lambda: list(positions))
        monkeypatch.setattr(risk, "_load_stock_holdings", lambda: list(stocks))
        monkeypatch.setattr(risk, "_latest_account_snapshot", lambda: None)
        monkeypatch.setattr(history, "daily", lambda s: hist.get(s, pd.DataFrame()))
        return risk.analyze_portfolio()
    return _book


def test_beta_weighted_delta_uses_real_spy_price(book):
    out = book(stocks=[{"symbol": "AAPL", "quantity": 100}])
    beta = out["positions"][0]["beta"]
    assert out["greeks"]["betaWeightedDelta"] == pytest.approx(100 * 250 * beta / 680, abs=0.01)


def test_beta_weighted_delta_is_blank_without_spy(book):
    hist = {k: v for k, v in HIST.items() if k != "SPY"}
    out = book(stocks=[{"symbol": "AAPL", "quantity": 100}], hist=hist)
    assert out["greeks"]["betaWeightedDelta"] is None
    assert out["greeks"]["totalDelta"] == 100


def test_symbols_without_prices_are_reported_not_guessed(book):
    hist = {k: v for k, v in HIST.items() if k != "NVDA"}
    out = book([put_position("NVDA")], [{"symbol": "AAPL", "quantity": 100}], hist)
    assert out["missingSymbols"] == ["NVDA"]
    assert out["greeks"]["totalDelta"] == 100
    assert [p["symbol"] for p in out["positions"]] == ["AAPL"]


def test_no_prices_at_all_is_an_error(book):
    with pytest.raises(chains.DataSourceUnavailable):
        book([put_position()], hist={})


def test_route_reports_outage_and_does_not_cache_partial_results(monkeypatch):
    stored = []
    monkeypatch.setattr(risk_route, "_positions_fingerprint", lambda: "test")
    monkeypatch.setattr(risk_route.cache_svc, "get", lambda *a, **k: None)
    monkeypatch.setattr(risk_route.cache_svc, "set", lambda k, v: stored.append(v))

    monkeypatch.setattr(risk, "analyze_portfolio", lambda: {"missingSymbols": ["NVDA"]})
    risk_route.portfolio_risk()
    assert stored == []
    monkeypatch.setattr(risk, "analyze_portfolio", lambda: {"missingSymbols": []})
    risk_route.portfolio_risk()
    assert len(stored) == 1

    def outage():
        raise chains.DataSourceUnavailable("取不到行情")
    monkeypatch.setattr(risk, "analyze_portfolio", outage)
    with pytest.raises(HTTPException) as e:
        risk_route.portfolio_risk()
    assert e.value.status_code == 502


def test_zero_beta_is_not_treated_as_missing():
    assert risk._beta_or_market({"GLD": 0.0}, "GLD") == 0.0
    assert risk._beta_or_market({"GLD": None}, "GLD") == 1.0


def test_var_reprices_short_put_instead_of_using_delta(book):
    out = book([put_position()])
    rets = HIST["NVDA"]["Close"].pct_change().dropna()
    sigma = float(rets.tail(21).std() * math.sqrt(252))
    base = _bs_price(105.0, 100.0, DTE, sigma, "put")
    pnl = pd.Series([(base - _bs_price(105.0 * (1 + r), 100.0, DTE - 1, sigma, "put")) * 100 for r in rets])
    cut = pnl.quantile(0.05)
    assert out["var"]["oneDayVar95"] == pytest.approx(-cut, abs=0.01)
    assert out["var"]["expectedShortfall"] == pytest.approx(-pnl[pnl <= cut].mean(), abs=0.01)
    delta = calc_black_scholes(105.0, 100.0, DTE, sigma, "put")["delta"]
    assert out["var"]["expectedShortfall"] > 1.1 * abs(delta) * 100 * 105.0 * -rets[rets <= rets.quantile(0.05)].mean()


def test_stress_scales_market_move_by_beta():
    stocks = [{"symbol": "NVDA", "quantity": 10}]
    out = {o["scenario"]: o["pnl"] for o in risk._stress_test(
        [], {"NVDA": 100.0}, {}, date.today(), stock_holdings=stocks, beta_map={"NVDA": 2.0})}
    assert out["闪崩-10%"] == -200.0
    crash = {o["scenario"]: o["pnl"] for o in risk._stress_test(
        [], {"NVDA": 100.0}, {}, date.today(), stock_holdings=stocks, beta_map={"NVDA": 4.0})}
    assert crash["2008金融危机"] == -950.0   # 跌幅封顶 95%


# ═══ 数据源 ═══════════════════════════════════════════════════════════════════

def test_history_falls_back_to_yfinance_with_matching_dates(monkeypatch):
    aware = daily().tz_localize("America/New_York")
    calls = []

    class Ticker:
        def __init__(self, symbol):
            calls.append(symbol)

        def history(self, period):
            return aware.copy()

    monkeypatch.setattr(cboe, "fetch_history", lambda s: pd.DataFrame())
    monkeypatch.setattr(history.yf, "Ticker", Ticker)
    monkeypatch.setattr(history, "_cache", {})
    df = history.daily("AAPL")
    assert df.index.equals(daily().index)   # 能和 CBOE 的日期对齐
    history.daily("AAPL")
    assert calls == ["AAPL"]


def test_failed_cboe_history_is_retried_soon(monkeypatch):
    results = [pd.DataFrame(), daily()]
    clock = [1000.0]
    monkeypatch.setattr(cboe, "_hist_cache", {})
    monkeypatch.setattr(cboe, "_build_history", lambda *a: results.pop(0))
    monkeypatch.setattr(cboe.time, "time", lambda: clock[0])
    assert cboe.fetch_history("AAPL").empty
    clock[0] += 300
    assert len(cboe.fetch_history("AAPL")) == 260


def iv_at_quarter_delta(kind: str, dte: int) -> float:
    def gap(row) -> float:
        t, iv, k = dte / 365, row.impliedVolatility, row.strike
        d1 = (math.log(SPOT / k) + (0.05 + iv * iv / 2) * t) / (iv * math.sqrt(t))
        cdf = NormalDist().cdf(d1)
        return abs((cdf if kind == "call" else 1 - cdf) - 0.25)
    rows = side(kind, dte, base_iv=0.30, skew=0.4).itertuples()
    return min(rows, key=gap).impliedVolatility * 100


def test_vol_page_uses_shared_sources_and_computes_iv30(monkeypatch):
    asked = []

    def fetch(symbol, lo, hi, n):
        asked.append((lo, hi))
        return chain_data((20, 40, 90) if hi > 100 else (40,), base_iv=0.30, skew=0.4), "alpaca"

    saved = []
    monkeypatch.setattr(vol.chains, "fetch", fetch)
    monkeypatch.setattr(cboe, "fetch", lambda *a, **k: pytest.fail("不应直接访问 CBOE"))
    monkeypatch.setattr(vol, "snapshot_iv", lambda s, iv: saved.append(iv))
    monkeypatch.setattr(vol, "real_iv_rank", lambda *a: None)
    out = vol.analyze("AAPL")
    assert [t["dte"] for t in out["termStructure"]] == [20, 40, 90]
    assert out["iv30"] == 30.0 and saved == [30.0]
    put_iv, call_iv = iv_at_quarter_delta("put", 40), iv_at_quarter_delta("call", 40)
    assert out["skew"]["riskReversal25d"] == pytest.approx(call_iv - put_iv, abs=0.11)


def test_iv30_interpolates_total_variance():
    term = [{"dte": 20, "atmIv": 40.0}, {"dte": 40, "atmIv": 30.0}]
    v30 = (40 ** 2 * 20 + 30 ** 2 * 40) / 2
    assert vol._iv30(term) == round(math.sqrt(v30 / 30), 1)
    assert vol._iv30([{"dte": 200, "atmIv": 30.0}]) is None


def test_positions_are_quoted_from_keyed_source_before_cboe(monkeypatch):
    pos = put_position("QQQ", 98.0)
    exp = pos["expiration_date"]
    asked = []

    def keyed(symbol, lo, hi, n):
        asked.append((lo, hi))
        return {"current_price": SPOT, "quote_as_of": None, "chains": {exp: {"puts": side("put"), "calls": side("call")}}}, "alpaca"

    monkeypatch.setattr(chains, "fetch_keyed", keyed)
    monkeypatch.setattr(cboe, "fetch", lambda *a, **k: pytest.fail("已有报价，不应再查 CBOE"))
    quote = position_quotes._load_symbol("QQQ", [pos, {**pos, "id": 2}], False)
    assert quote[1]["source"] == quote[2]["source"] == "alpaca"
    assert quote[1]["spot"] == SPOT and quote[1]["bid"] > 0
    assert len(asked) == 1 and asked[0][0] == asked[0][1]
