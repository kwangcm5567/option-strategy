"""
后台预热：进程存活期间定期把默认扫描结果灌进缓存，用户进来直接吃缓存（秒回），
不必等 ~165s 冷扫描。配合 keep-warm ping（保活不休眠），缓存就能持续保持新鲜。
"""
import logging
import threading
import time

logger = logging.getLogger("scanner")

# 与简单模式 / 高级扫描（ScannerTab：sell_put / 7 / 60 / 0 / 非宽松）的前端默认参数一致。
_DEFAULTS = dict(strategies="sell_put", dte_min=30, dte_max=45, min_iv_rank=0,
                 relaxed=False, profile="simple", fee_per_contract=0.65,
                 slippage_per_share=0.01, max_capital=0)
_ADVANCED_DEFAULTS = {**_DEFAULTS, "dte_min": 7, "dte_max": 60, "profile": "advanced"}
# SpreadsTab 默认策略 bull_put，路由默认 DTE 20–55；spreads 缓存 TTL 30min
_SPREADS_DEFAULTS = dict(strategy="bull_put", dte_min=20, dte_max=55)
_REFRESH_INTERVAL = 25 * 60  # < spreads 缓存 30min TTL，保持两类缓存都新鲜
_INITIAL_DELAY = 5           # 让 app 先绑定端口、健康检查通过，再开扫
_started = False
_lock = threading.Lock()


def _warm_once():
    from routers.scanner import run_scan
    for params in (_ADVANCED_DEFAULTS, _DEFAULTS):   # 主页是全市场扫描，先预热
        t = time.time()
        run_scan(force_refresh=True, **params)
        logger.info("[warmup] %s 默认扫描预热完成，耗时 %.1fs", params["profile"], time.time() - t)


def _warm_spreads():
    from services import cache as cache_svc
    from services import spreads

    d = _SPREADS_DEFAULTS
    cache_key = f"spreads:{d['strategy']}:{d['dte_min']}:{d['dte_max']}"
    t = time.time()
    results = spreads.scan_spreads(d["strategy"], d["dte_min"], d["dte_max"])
    cache_svc.set(cache_key, results)
    logger.info("[warmup] 价差扫描预热完成（%d 个组合），耗时 %.1fs", len(results), time.time() - t)


def _loop():
    time.sleep(_INITIAL_DELAY)
    while True:
        try:
            _warm_once()
        except Exception as e:
            logger.warning("[warmup] 预热失败: %s", e)
        try:
            _warm_spreads()
        except Exception as e:
            logger.warning("[warmup] 价差预热失败: %s", e)
        time.sleep(_REFRESH_INTERVAL)


def start():
    """启动后台预热线程（幂等）。"""
    global _started
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, daemon=True).start()
