"""用独立方法（模拟、逐步递推、标准库正态分布）核对扫描结果里的数字和排序。无网络依赖。"""
import math
import threading
import time
from datetime import date, datetime, timedelta
from statistics import NormalDist
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from services import chains, finnhub, greeks, history, scanner, spreads

N = NormalDist().cdf
R = 0.05
SPOT = 100.0
TODAY = datetime(2026, 12, 21, 12)


def price(strike: float, dte: float, iv: float, kind: str, spot=SPOT) -> tuple:
    """独立实现：返回 (价格, Delta)。put 用平价关系从 call 推出。"""
    t = dte / 365
    d1 = (np.log(spot / strike) + (R + iv * iv / 2) * t) / (iv * math.sqrt(t))
    cdf = np.vectorize(N)
    call = spot * cdf(d1) - strike * math.exp(-R * t) * cdf(d1 - iv * math.sqrt(t))
    if kind == "call":
        return call, cdf(d1)
    return call - spot + strike * math.exp(-R * t), cdf(d1) - 1


def bars(vol: float = 0.28, n: int = 260, seed: int = 1) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = np.exp(np.cumsum(rng.normal(0, vol / math.sqrt(252), n)))
    close *= SPOT / close[-1]
    return pd.DataFrame({"Close": close, "High": close * 1.006, "Low": close * 0.994},
                        index=pd.bdate_range(end=TODAY.date(), periods=n))


HIST = bars()
HV = float(HIST["Close"].pct_change().std() * math.sqrt(252))
UP = {"rsi": 58.0, "macd_info": {"bullish": True, "accelerating": True, "histogram": 1.0}, "sma50": 95.0, "sma200": 90.0}
DOWN = {"rsi": 42.0, "macd_info": {"bullish": False, "accelerating": False, "histogram": -1.0}, "sma50": 105.0, "sma200": 110.0}


def quote(strike: float, dte: int, iv: float, kind: str, half_spread: float = 0.01, source_iv=None) -> pd.Series:
    p = float(price(strike, dte, iv, kind)[0])
    return pd.Series({"strike": strike, "bid": p * (1 - half_spread), "ask": p * (1 + half_spread), "lastPrice": p,
                      "impliedVolatility": iv if source_iv is None else source_iv, "volume": 500, "openInterest": 3000})


def scan_row(strike: float, dte: int, iv: float, strategy: str, row=None, trend=UP, symbol="TEST", **kw) -> dict | None:
    kind = strategy.split("_")[1]
    args = {"best_effort": True, **trend, **kw}
    return scanner._process_row(
        quote(strike, dte, iv, kind) if row is None else row, symbol, SPOT, HIST, HV, 90.0, args.pop("sma50"),
        strategy, (TODAY.date() + timedelta(days=dte)).isoformat(), TODAY,
        down_windows=scanner._precompute_windows(HIST, dte), up_windows=scanner._precompute_up_windows(HIST, dte), **args)


CASES = [("sell_put", 92), ("sell_call", 108), ("buy_call", 103), ("buy_put", 97)]


# ═══ IV 反推 ═════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("kind", ["put", "call"])
@pytest.mark.parametrize("iv", [0.12, 0.45, 1.8])
@pytest.mark.parametrize("strike,dte", [(90, 7), (100, 30), (112, 60)])
def test_implied_vol_recovers_the_volatility_behind_a_price(kind, iv, strike, dte):
    p = float(price(strike, dte, iv, kind)[0])
    if p < 0.005:
        pytest.skip("价格低于最小报价单位")
    assert greeks.implied_vol(p, SPOT, strike, dte, kind) == pytest.approx(iv, abs=1e-4)


def test_implied_vol_rejects_prices_below_intrinsic():
    assert greeks.implied_vol(9.0, SPOT, 110, 30, "put") is None
    assert greeks.implied_vol(0.0, SPOT, 90, 30, "put") is None


def test_chain_iv_comes_from_quotes_not_from_the_source():
    puts = pd.DataFrame([
        {**quote(92, 35, 0.45, "put", source_iv=0.0)},    # 来源没给
        {**quote(95, 35, 0.45, "put", source_iv=0.20)},   # 来源给错
        {**quote(90, 35, 0.45, "put", source_iv=0.33), "bid": 0.0},   # 没有双边报价，保留来源值
        {**quote(110, 35, 0.45, "put"), "bid": 8.0, "ask": 8.1},      # 低于内在价值，无解
    ])
    solved = chains.solve_iv({"puts": puts, "calls": pd.DataFrame()}, SPOT, 35)
    assert list(solved["puts"]["impliedVolatility"]) == pytest.approx([0.45, 0.45, 0.33, 0.0], abs=1e-3)
    assert solved["calls"].empty


@pytest.mark.parametrize("true_iv", [0.30, 0.45, 0.60])
def test_delta_is_right_when_the_source_has_no_iv(monkeypatch, true_iv):
    today = datetime.now(ZoneInfo("America/New_York")).date()
    exp = (today + timedelta(days=35)).isoformat()
    puts = pd.DataFrame([quote(k, 35, true_iv, "put", source_iv=0.0) for k in (90, 100)])
    monkeypatch.setattr(chains.tradier, "fetch", lambda *a: {
        "current_price": SPOT, "change_pct": 0, "chains": {exp: {"puts": puts, "calls": pd.DataFrame()}}})
    monkeypatch.setattr(scanner.cboe, "fetch_history", lambda _: HIST)
    rows = scanner._process_ticker("TEST", ["sell_put"], datetime.combine(today, TODAY.time()),
                                   7, 60, {}, {}, True, False, best_effort=True)
    row = next(r for r in rows if r["strike"] == 90)
    assert row["impliedVolatility"] == pytest.approx(true_iv * 100, abs=0.1)
    assert row["delta"] == pytest.approx(float(price(90, 35, true_iv, "put")[1]), abs=0.002)
    assert row["source"] == "tradier"


def test_live_quote_without_solvable_iv_is_dropped_not_guessed():
    assert scan_row(92, 35, 0.3, "sell_put", row=quote(92, 35, 0.3, "put", source_iv=0.0)) is None
    closed = quote(92, 35, 0.3, "put", source_iv=0.5)
    closed["bid"] = closed["ask"] = 0.0
    stale = scan_row(92, 35, 0.3, "sell_put", row=closed, atm_iv=0.5)
    assert stale["stale"] and stale["impliedVolatility"] == round(HV * 100, 1) and stale["ivPremium"] == 0


def test_far_strikes_do_not_look_richer_just_because_of_skew():
    premiums = [scan_row(k, 35, HV * (1 + (100 - k) / 100 * 1.2), "sell_put", atm_iv=HV)["ivPremium"] for k in (97, 94, 90)]
    assert premiums == [0, 0, 0]
    assert scan_row(94, 35, HV * 1.3, "sell_put", atm_iv=HV * 1.2)["ivPremium"] == pytest.approx(20, abs=0.1)


# ═══ 概率 ════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("strategy,strike", CASES)
def test_profit_probability_matches_simulated_expiry_pnl(strategy, strike):
    row = scan_row(strike, 35, 0.30, strategy)
    z = np.random.default_rng(7).standard_normal(400_000)
    end = SPOT * np.exp((R - 0.045) * 35 / 365 + 0.30 * math.sqrt(35 / 365) * z)
    payoff = np.maximum(strike - end, 0) if "put" in strategy else np.maximum(end - strike, 0)
    pnl = row["premium"] - payoff if strategy.startswith("sell") else payoff - row["premium"]
    assert row["popProfit"] == pytest.approx((pnl > 0).mean() * 100, abs=0.5)


@pytest.mark.parametrize("spread_pct", [0, 10, 53, 120])
@pytest.mark.parametrize("strategy,strike,dte,iv", [
    ("sell_put", 92, 35, 0.30), ("sell_call", 108, 35, 0.30), ("sell_put", 96, 9, 0.25), ("sell_put", 80, 58, 0.55),
])
def test_p50_matches_simulated_early_exit(strategy, strike, dte, iv, spread_pct):
    kind = strategy.split("_")[1]
    mid = float(price(strike, dte, iv, kind)[0])
    half = mid * spread_pct / (200 + spread_pct)
    credit = mid - half
    days = round(dte * 252 / 365)
    dt = dte / 365 / days
    z = np.random.default_rng(11).standard_normal((20_000, days))
    paths = SPOT * np.exp(np.cumsum((R - iv * iv / 2) * dt + iv * math.sqrt(dt) * z, axis=1))
    hit = np.zeros(len(z), bool)
    for day in range(days):
        spot = paths[:, day]
        left = dte * (days - 1 - day) / days
        if left > 0:
            grid = np.linspace(spot.min(), spot.max(), 800)
            value = np.interp(spot, grid, price(strike, left, iv, kind, grid)[0]) + half
        else:
            value = np.maximum(strike - spot, 0) if kind == "put" else np.maximum(spot - strike, 0)
        hit |= value <= credit / 2
    assert greeks.calc_p50(SPOT, strike, credit, dte, iv, strategy, half) == pytest.approx(hit.mean() * 100, abs=1.2)


def test_buyers_have_no_annualized_return_or_p50():
    for strategy, strike in CASES:
        row = scan_row(strike, 35, 0.30, strategy)
        assert (row["annualizedReturn"] is None) == strategy.startswith("buy")
    assert greeks.calc_p50(SPOT, 103, 2.0, 35, 0.3, "buy_call") is None


# ═══ 历史统计与指标 ══════════════════════════════════════════════════════════

@pytest.mark.parametrize("dte", [7, 9, 11, 14, 18, 30, 45, 60])
def test_trading_days_are_the_closest_whole_number(dte):
    starts = [date(2026, 1, 1) + timedelta(days=i) for i in range(365)]
    average = np.mean([np.busday_count(s, s + timedelta(days=dte)) for s in starts]) * 252 / 261
    assert abs(greeks.trading_days(dte) - average) <= 0.52


@pytest.mark.parametrize("seed", range(5))
def test_rsi_matches_wilder_recursion(seed):
    closes = bars(seed=seed)["Close"]
    moves = np.diff(closes)
    gain = np.maximum(moves[:14], 0).mean()
    loss = np.maximum(-moves[:14], 0).mean()
    for m in moves[14:]:
        gain = (gain * 13 + max(m, 0)) / 14
        loss = (loss * 13 + max(-m, 0)) / 14
    assert scanner._calc_rsi(closes) == pytest.approx(100 - 100 / (1 + gain / loss), abs=0.06)


# ═══ 评分与排序 ══════════════════════════════════════════════════════════════

def test_buyers_score_higher_when_the_trend_agrees():
    call_up, call_down = (scan_row(103, 35, 0.3, "buy_call", trend=t)["score"] for t in (UP, DOWN))
    put_up, put_down = (scan_row(97, 35, 0.3, "buy_put", trend=t)["score"] for t in (UP, DOWN))
    assert call_up > call_down + 0.1 and put_down > put_up + 0.1


def test_opposite_trends_are_scored_symmetrically():
    base = scan_row(97, 35, 0.3, "buy_put")
    for up, down in [({"rsi": r}, {"rsi": 100 - r}) for r in (30, 40, 55, 68, 80)] + [
        ({"macdBullish": True, "macdAccel": a}, {"macdBullish": False, "macdAccel": not a}) for a in (True, False)
    ] + [({"aboveSma50": s, "aboveSma200": l}, {"aboveSma50": not s, "aboveSma200": not l}) for s in (True, False) for l in (True, False)]:
        neutral = {**base, "rsi": 50.0, "macdBullish": None, "macdAccel": None, "aboveSma50": None, "aboveSma200": None}
        assert scanner._score({**neutral, **up, "strategy": "buy_call"}) == pytest.approx(
            scanner._score({**neutral, **down, "strategy": "buy_put"}))


def test_zero_touch_rate_scores_below_a_low_one():
    base = scan_row(97, 35, 0.3, "buy_put")
    scores = [scanner._score({**base, "popEmpirical": v}) for v in (0, 10, 40)]
    assert scores == sorted(scores) and scores[0] < scores[1] < scores[2]
    assert scanner._score({**base, "popEmpirical": None}) == scores[2]


def test_sigma_score_has_no_jumps_and_falls_beyond_its_peak():
    base = scan_row(92, 35, 0.3, "sell_put")
    scores = [scanner._score({**base, "stdDistance": s / 100}) for s in range(120, 320)]
    steps = np.diff(scores)
    assert (steps <= 1e-12).all() and np.abs(steps).max() < 0.005


# ═══ 财报 ════════════════════════════════════════════════════════════════════

@pytest.fixture
def calendar(monkeypatch):
    """按 {symbol: 距今天数或异常} 模拟 yfinance 财报日历。"""
    today = datetime.now(ZoneInfo("America/New_York")).date()
    known = {}

    class Ticker:
        def __init__(self, symbol: str):
            self.symbol = symbol

        @property
        def calendar(self):
            days = known.get(self.symbol)
            if days is None:
                raise RuntimeError("no data")
            return {"Earnings Date": [today + timedelta(days=d) for d in days]}

    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    monkeypatch.setattr(scanner, "FMP_API_KEY", "")
    monkeypatch.setattr(scanner.yf, "Ticker", Ticker)
    monkeypatch.setattr(scanner, "_earnings_cache", (0.0, {}))
    return known


def test_earnings_days_count_whole_calendar_days(calendar):
    calendar.update({"AAPL": [0], "MSFT": [1], "NVDA": [-60], "META": [-1, 3]})
    assert scanner._fetch_earnings_map() == {"AAPL": 0, "MSFT": 1, "META": 3}


def test_fmp_earnings_use_the_nearest_upcoming_date(calendar, monkeypatch):
    today = datetime.now(ZoneInfo("America/New_York")).date()
    items = [{"symbol": "AAPL", "date": (today + timedelta(days=d)).isoformat()} for d in (95, 0, -3)]
    monkeypatch.setattr(scanner, "FMP_API_KEY", "test")
    monkeypatch.setattr(scanner.requests, "get", lambda *a, **k: Mock(status_code=200, json=lambda: items))
    assert scanner._fetch_earnings_map() == {"AAPL": 0}


@pytest.fixture
def finnhub_api(monkeypatch):
    """按 {symbol: 距今天数列表 / HTTP 状态码 / 异常} 模拟 Finnhub；记录每次请求。"""
    today = datetime.now(ZoneInfo("America/New_York")).date()
    known, calls = {}, []

    def get(url, params, headers, timeout):
        calls.append((url, params, headers))
        answer = known.get(params["symbol"], [])
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return Mock(status_code=answer)
        events = [{"symbol": params["symbol"], "date": (today + timedelta(days=d)).isoformat()} for d in answer]
        return Mock(status_code=200, json=lambda: {"earningsCalendar": events + [{"symbol": "OTHER", "date": today.isoformat()}]})
    monkeypatch.setenv("FINNHUB_API_KEY", "secret")
    monkeypatch.setattr(finnhub.requests, "get", get)
    return known, calls


def test_finnhub_dates_win_and_gaps_fall_back(calendar, finnhub_api):
    known, _ = finnhub_api
    known.update({"NFLX": [92, 30, -5], "NVDA": [0], "AAPL": [], "MSFT": 429,
                  "META": finnhub.requests.ConnectionError("down")})
    calendar.update({"NFLX": [70], "MSFT": [12], "META": [20]})
    assert scanner._fetch_earnings_map() == {"NFLX": 30, "NVDA": 0, "MSFT": 12, "META": 20}


def test_finnhub_key_stays_out_of_urls_and_etfs_are_skipped(calendar, finnhub_api):
    _, calls = finnhub_api
    scanner._fetch_earnings_map()
    assert len(calls) == len([s for s in scanner.TICKERS if s not in scanner.ETFS]) <= 60
    assert not {c[1]["symbol"] for c in calls} & scanner.ETFS
    assert all("secret" not in f"{url}{params}" and headers["X-Finnhub-Token"] == "secret" for url, params, headers in calls)


def test_no_finnhub_request_without_a_key(monkeypatch):
    monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
    monkeypatch.setattr(finnhub.requests, "get", Mock(side_effect=AssertionError("no request")))
    assert finnhub.next_earnings(["AAPL"], date(2026, 12, 22)) == {}


def test_simultaneous_scans_share_one_earnings_lookup(monkeypatch):
    loads = []

    def load(_):
        loads.append(1)
        time.sleep(0.1)
        return {"AAPL": 5}
    monkeypatch.setattr(scanner, "_earnings_cache", (0.0, {}))
    monkeypatch.setattr(scanner, "_load_earnings_days", load)
    threads = [threading.Thread(target=scanner._fetch_earnings_map) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(loads) == 1


def test_failed_refresh_keeps_known_earnings_dates(calendar, monkeypatch):
    calendar["AAPL"] = [5]
    assert scanner._fetch_earnings_map() == {"AAPL": 5}
    calendar.clear()
    monkeypatch.setattr(scanner, "_earnings_cache", (0.0, scanner._earnings_cache[1]))
    assert scanner._fetch_earnings_map() == {"AAPL": 5}


@pytest.mark.parametrize("days,risk", [(0, True), (1, True), (35, True), (36, False)])
def test_contract_is_flagged_when_earnings_fall_before_expiry(days, risk):
    row = scan_row(92, 35, 0.3, "sell_put", days_to_earnings=days, earnings_date_str="2026-12-31")
    assert row["earningsRisk"] is risk and row["earningsKnown"]


def test_missing_earnings_date_is_reported_as_unknown():
    assert scan_row(92, 35, 0.3, "sell_put")["earningsKnown"] is False
    assert scan_row(92, 35, 0.3, "sell_put", symbol="SPY")["earningsKnown"] is True


def test_wide_quotes_are_flagged_from_what_the_trader_pays():
    def flagged(bid: float, ask: float) -> bool:
        row = {**quote(92, 35, 0.3, "put"), "bid": bid, "ask": ask}
        return scan_row(92, 35, 0.3, "sell_put", row=pd.Series(row))["wideSpread"]
    assert flagged(0.15, 0.23) and flagged(0.67, 0.78)
    assert not flagged(1.00, 1.10) and not flagged(0.0, 0.0)


def test_wide_quotes_then_earnings_rank_behind_even_with_higher_scores(monkeypatch):
    safe = scan_row(92, 35, 0.30, "sell_put")
    wide = {**scan_row(92, 35, 0.36, "sell_put"), "wideSpread": True}
    risky = {**scan_row(92, 35, 0.42, "sell_put"), "earningsRisk": True}
    chosen = {"AAPL": [risky], "MSFT": [safe], "NVDA": [risky, wide, safe], "META": [wide]}
    monkeypatch.setattr(scanner, "_process_ticker",
                        lambda symbol, *_: [{**r, "symbol": symbol} for r in chosen.get(symbol, [])])
    monkeypatch.setattr(scanner, "_fetch_earnings_map", dict)
    monkeypatch.setattr(scanner, "_fetch_dividend_map", dict)
    top = scanner.scan_options()
    assert {r["symbol"] for r in top[:2]} == {"MSFT", "NVDA"} and top[0]["score"] == top[1]["score"] == safe["score"]
    assert [r["symbol"] for r in top[2:]] == ["META", "AAPL"]
    assert top[0]["score"] < top[2]["score"] < top[3]["score"]
    assert all(r["p50"] > 50 for r in top)


def test_scan_p50_pays_the_quoted_spread(monkeypatch):
    row = scan_row(92, 35, 0.30, "sell_put", row=quote(92, 35, 0.30, "put", half_spread=0.2))
    monkeypatch.setattr(scanner, "_process_ticker", lambda symbol, *_: [row] if symbol == "AAPL" else [])
    monkeypatch.setattr(scanner, "_fetch_earnings_map", dict)
    monkeypatch.setattr(scanner, "_fetch_dividend_map", dict)
    args = (SPOT, 92, row["premium"], 35, 0.30, "sell_put")
    shown = scanner.scan_options()[0]["p50"]
    assert shown == pytest.approx(greeks.calc_p50(*args, half_spread=(row["ask"] - row["bid"]) / 2), abs=0.2)
    assert shown < greeks.calc_p50(*args) - 3


# ═══ 价差 ════════════════════════════════════════════════════════════════════

@pytest.fixture
def build(monkeypatch, calendar):
    def _build(strategy: str, half_spread: float = 0.03) -> list[dict]:
        exp = (datetime.now(ZoneInfo("America/New_York")).date() + timedelta(days=35)).isoformat()
        chain = {f"{kind}s": pd.DataFrame([quote(k, 35, 0.30, kind, half_spread) for k in range(80, 121, 2)])
                 for kind in ("put", "call")}
        monkeypatch.setattr(chains, "fetch", lambda *a: ({"current_price": SPOT, "chains": {exp: chain}}, "tradier"))
        monkeypatch.setattr(history, "daily", lambda _: HIST)
        return spreads._build_for_ticker("TEST", strategy, 20, 55)
    return _build


ALL_SPREADS = ["bull_put", "bear_call", "bull_call", "bear_put", "iron_condor", "long_straddle", "long_strangle"]


@pytest.mark.parametrize("strategy", ALL_SPREADS)
def test_spread_prices_are_executable_and_pop_matches_simulation(build, strategy):
    z = np.random.default_rng(5).standard_normal(200_000)
    end = SPOT * np.exp((R - 0.045) * 35 / 365 + 0.30 * math.sqrt(35 / 365) * z)
    rows = build(strategy)
    assert rows
    for s in rows:
        cash, value = 0.0, np.zeros_like(end)
        for leg in s["legs"]:
            fair = float(price(leg["strike"], 35, 0.30, leg["type"])[0])
            side = 1 if leg["action"] == "buy" else -1
            cash -= side * fair * (1 + side * 0.03)
            value += side * np.maximum((end - leg["strike"]) * (1 if leg["type"] == "call" else -1), 0)
        shown = s["netCredit"] if s.get("netCredit") is not None else -s["netDebit"]
        assert shown == pytest.approx(cash, abs=0.011)
        assert s["pop"] == pytest.approx((value + cash > 0).mean() * 100, abs=0.7)


@pytest.mark.parametrize("strategy,last", [("bull_put", "AAPL"), ("long_straddle", "MSFT")])
def test_only_credit_spreads_are_ranked_last_over_earnings(monkeypatch, build, calendar, strategy, last):
    calendar.update({"AAPL": [10], "MSFT": [90]})
    template = build(strategy)[0]
    scores = {"AAPL": 0.9, "MSFT": 0.4, "SPY": 0.5}
    monkeypatch.setattr(spreads, "_build_for_ticker",
                        lambda sym, *a: [{**template, "symbol": sym, "score": scores[sym]}] if sym in scores else [])
    top = spreads.scan_spreads(strategy)
    flags = {r["symbol"]: (r["earningsKnown"], r["earningsRisk"]) for r in top}
    assert flags == {"AAPL": (True, True), "MSFT": (True, False), "SPY": (True, False)}
    assert top[-1]["symbol"] == last
