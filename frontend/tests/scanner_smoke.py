"""Run against a local Vite server; all API traffic is mocked."""
import json
import re
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright


def main() -> None:
    candidate = {
        "symbol": "SPY", "strike": 93, "currentPrice": 100, "dte": 35,
        "expirationDate": "2026-11-24", "netCredit": 96.70, "netReturnPct": 1.04,
        "capitalRequired": 9300, "netBreakEven": 92.03, "netMaxLoss": 9203.30,
        "estimatedRoundTripCosts": 3.30, "bid": 1, "ask": 1.05,
        "bidAskSpreadPct": 4.88, "delta": -.19, "openInterest": 1000,
        "closeTarget": .50, "targetNetProfit": 46.70, "source": "cboe",
    }
    market_row = {
        "symbol": "NVDA", "strategy": "sell_put", "strike": 165, "currentPrice": 180, "dte": 32,
        "expirationDate": "2026-11-21", "premium": 2.4, "bid": 2.4, "ask": 2.5, "score": .72,
        "distancePct": 8.3, "breakEven": 162.6, "supportLevel": 160, "annualizedReturn": 16.6,
        "returnPct": 1.45, "maxProfit": 240, "maxLoss": 16260, "capitalRequired": 16500,
        "delta": -.22, "thetaPerDay": -6.1, "vegaPerPct": 15.2, "impliedVolatility": 42,
        "histVolatility": 38, "ivRank": 45, "ivHvRatio": 1.1, "bidAskSpread": .1,
        "bidAskSpreadPct": 4.1, "popTheoretical": 78, "popEmpirical": 82, "p50": 88,
        "expectedMoveUpper": 202, "expectedMoveLower": 158, "expectedMovePct": 12.2,
        "volume": 900, "openInterest": 4000, "liquidityScore": 8, "earningsRisk": False,
        "dividendRisk": False, "gapRiskCount": 1, "stdDistance": 1.1, "roc": 16.6, "source": "alpaca",
        "earningsKnown": True, "popProfit": 80.1, "ivPremium": 10.0, "wideSpread": False,
    }
    # IV 两项比较互相矛盾 + 价差过大
    conflict_row = {**market_row, "symbol": "SMCI", "ivRank": 86.9, "ivHvRatio": .85, "ivPremium": -15.0,
                    "bidAskSpreadPct": 53.3, "wideSpread": True}
    rich_row = {**market_row, "symbol": "NFLX", "ivRank": 90.8, "ivHvRatio": 1.35, "ivPremium": 35.0}
    unknown_earnings_row = {**market_row, "symbol": "AMD", "earningsKnown": False}
    # 价外 Call，跌势：行权价在波动区间外，买 Put 应视为顺势
    call_row = {**market_row, "symbol": "KO", "strategy": "sell_call", "strike": 210}
    buy_put_row = {**market_row, "symbol": "BA", "strategy": "buy_put", "strike": 175, "distancePct": 2.8,
                   "annualizedReturn": None, "returnPct": None, "p50": None, "popProfit": 29.5, "rsi": 42,
                   "macdBullish": False, "macdAccel": False, "aboveSma50": False, "aboveSma200": False}
    market_rows = [market_row, unknown_earnings_row, call_row, buy_put_row, conflict_row, rich_row]
    requests = []
    failures = []
    state = {"fail": False}

    def respond(route) -> None:
        url = urlparse(route.request.url)
        if url.path != "/api/scan":
            route.fulfill(json={"status": "ok"})
            return
        params = parse_qs(url.query)
        requests.append(params)
        if state["fail"]:
            route.fulfill(status=503, json={"detail": "测试服务暂不可用"})
            return
        simple = params.get("profile") == ["simple"]
        affordable = float(params.get("max_capital", ["0"])[0]) in (0, 10000)
        rows = ([candidate] if affordable else []) if simple else market_rows
        route.fulfill(json={"data": rows, "cached": False, "profile": "simple" if simple else "advanced",
                            "relaxed": False, "noTrade": not rows, "source": rows[0]["source"] if rows else None, "refreshing": False,
                            "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds")})

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on("pageerror", lambda error: failures.append(str(error)))
        page.route("**/api/**", respond)
        page.clock.install()
        page.goto("http://127.0.0.1:5173")
        page.wait_for_load_state("networkidle")
        expect(page.get_by_text("找到 6 个符合条件的期权", exact=False)).to_be_visible()
        expect(page.locator(".dashboard-grid")).to_contain_text("NVDA")
        assert requests and all("profile" not in r for r in requests), requests
        expect(page.locator(".simple-scanner")).to_have_count(0)
        expect(page.get_by_text("Alpaca（指示性报价，不是真实成交价，下单前以券商为准）", exact=False)).to_be_visible()

        def card(symbol: str):
            return page.locator(".option-card").filter(has=page.get_by_text(symbol, exact=True))
        expect(card("NVDA")).to_contain_text(re.compile(r"到期盈利概率（模型）\W*80\.1%"))
        expect(card("NVDA")).not_to_contain_text("财报日期未知")
        expect(card("AMD")).to_contain_text("财报日期未知")
        expect(card("KO")).to_contain_text("行权价 在波动区间外 ✅")
        expect(card("KO")).to_contain_text("高于此价开始亏损")
        expect(card("BA")).not_to_contain_text("年化回报率")
        expect(card("BA")).to_contain_text("低于 SMA50 & SMA200，空头格局确认")
        expect(card("SMCI")).to_contain_text(re.compile(r"期权贵不贵\W*适中"))
        expect(card("SMCI")).to_contain_text("买卖价差过大（权利金的 53.3%）")
        expect(card("NFLX")).to_contain_text(re.compile(r"期权贵不贵\W*偏贵 · 对卖方有利"))
        expect(card("NFLX")).not_to_contain_text("买卖价差过大")
        for symbol in ("SMCI", "NVDA"):
            expect(card(symbol)).not_to_contain_text(re.compile("偏贵|便宜|买方占优|卖方优势"))
        expect(page.get_by_text(re.compile(r"扫描时间：\d+[/月]\d+.*\d\d:\d\d"))).to_be_visible()

        seen = len(requests)
        page.clock.fast_forward("29:00")
        page.wait_for_timeout(300)
        assert len(requests) == seen, "不到 30 分钟不该重新取"
        page.clock.fast_forward("01:30")
        page.wait_for_timeout(300)
        assert len(requests) == seen + 1, "满 30 分钟应自动重新取一次"

        page.get_by_role("button", name="简单模式 · ETF 现金担保 Put", exact=True).click()
        expect(page.get_by_role("heading", name="先看现金，再看权利金。")).to_be_visible()
        expect(page.locator(".simple-candidate")).to_have_count(1)
        expect(page.locator(".simple-credit strong")).to_have_text("$96.70")
        page.get_by_text("报价与退出参考", exact=True).click()
        expect(page.get_by_text("若买回价降至", exact=False)).to_be_visible()
        page.screenshot(path="/tmp/option-strategy-desktop.png", full_page=True)

        page.get_by_label("单笔可用现金上限", exact=True).fill("1000")
        page.get_by_role("button", name="应用条件").click()
        expect(page.get_by_role("heading", name="没有符合条件的合约")).to_be_visible()
        expect(page.locator(".simple-candidate")).to_have_count(0)

        page.get_by_label("单笔可用现金上限", exact=True).fill("10000")
        page.get_by_label("每张单边费用", exact=True).fill("1.25")
        page.get_by_role("button", name="应用条件").click()
        expect(page.locator(".simple-candidate")).to_have_count(1)
        assert requests[-1]["fee_per_contract"] == ["1.25"]
        assert requests[-1]["max_capital"] == ["10000"]

        state["fail"] = True
        page.get_by_role("button", name="刷新报价").click()
        expect(page.get_by_role("alert")).to_contain_text("测试服务暂不可用")
        expect(page.locator(".simple-candidate")).to_have_count(0)
        state["fail"] = False
        page.get_by_role("button", name="刷新报价").click()
        expect(page.locator(".simple-candidate")).to_have_count(1)
        assert requests[-1]["force_refresh"] == ["true"]

        page.get_by_role("button", name="全市场扫描", exact=True).click()
        expect(page.locator(".dashboard-grid")).to_contain_text("NVDA")
        page.get_by_role("button", name="简单模式 · ETF 现金担保 Put", exact=True).click()
        expect(page.locator(".simple-candidate")).to_have_count(1)
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path="/tmp/option-strategy-mobile.png", full_page=True)
        assert page.locator(".simple-scanner").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        assert not failures, failures
        browser.close()
    print(json.dumps({"browser_checks": "passed", "scan_requests": len(requests)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
