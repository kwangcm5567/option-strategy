import { useState, useEffect, useRef } from 'react';
import { RefreshCw, Filter, FileDown } from 'lucide-react';
import { useApi } from '../../hooks/useApi';
import { useRefreshPolling } from '../../hooks/useRefreshPolling';
import { ErrorBox } from '../../components/ui/LoadingSpinner';
import Tooltip from '../../components/ui/Tooltip';
import OptionCard from './OptionCard';
import DetailModal from './DetailModal';
import QuickAddModal from './QuickAddModal';
import { TIPS } from '../../constants/tooltips';
import { SOURCE_LABELS } from '../../constants/dataSources';
import SimpleScanner from './SimpleScanner';
import { generateReport } from './generateReport';

// ── 首次扫描专用 Loading（仅在没有任何数据时显示）────────────────────────────
const SCAN_STEPS = [
  '正在连接期权数据源…',
  '正在获取 AAPL / MSFT / NVDA / AMZN 期权链…',
  '正在获取 TSLA / META / GOOGL / COIN 期权链…',
  '正在获取 MSTR / SMCI / AMD / NVDA 期权链…',
  '正在获取 JPM / GS / BAC / V 期权链…',
  '正在获取 ABBV / UNH / LLY / TMO 期权链…',
  '正在获取 HD / COST / NKE / DIS 期权链…',
  '正在运行历史回测（2 年滚动窗口）…',
  '正在用 Black-Scholes 计算 Greeks…',
  '正在计算 IV 百分位 / 预期波动区间…',
  '正在过滤和排序结果，快好了…',
];

function ScannerLoading() {
  const [elapsed, setElapsed] = useState(0);
  const [step, setStep] = useState(0);

  useEffect(() => {
    const t1 = setInterval(() => setElapsed(s => s + 1), 1000);
    const t2 = setInterval(() => setStep(s => (s + 1) % SCAN_STEPS.length), 6000);
    return () => { clearInterval(t1); clearInterval(t2); };
  }, []);

  const pct = Math.min(Math.round((elapsed / 150) * 100), 95);
  const mins = Math.floor(elapsed / 60);
  const secs = elapsed % 60;
  const timeStr = mins > 0 ? `${mins} 分 ${secs} 秒` : `${secs} 秒`;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', minHeight: '55vh', gap: '1.5rem' }}>
      <div style={{ width: 64, height: 64 }}>
        <div className="spinner" style={{ width: 64, height: 64, borderWidth: 5 }} />
      </div>
      <div style={{ textAlign: 'center' }}>
        <p style={{ fontSize: '1.05rem', fontWeight: 700, color: 'var(--text-primary)', marginBottom: '0.3rem' }}>
          正在扫描全市场期权…
        </p>
        <p style={{ fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
          首次扫描约需 <strong style={{ color: '#f59e0b' }}>1–3 分钟</strong>，之后 30 分钟内直接读缓存（秒开）
        </p>
      </div>
      <div style={{ width: '100%', maxWidth: 420 }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: '0.78rem', color: 'var(--text-secondary)', marginBottom: '6px' }}>
          <span>扫描进度</span>
          <span style={{ color: '#60a5fa', fontWeight: 600 }}>{pct}%</span>
        </div>
        <div style={{ height: 8, background: 'rgba(255,255,255,0.08)', borderRadius: 4, overflow: 'hidden' }}>
          <div style={{ height: '100%', width: `${pct}%`, background: 'linear-gradient(to right, #3b82f6, #8b5cf6)', borderRadius: 4, transition: 'width 1s ease' }} />
        </div>
      </div>
      <div style={{ padding: '0.6rem 1.2rem', background: 'rgba(59,130,246,0.1)', border: '1px solid rgba(96,165,250,0.2)', borderRadius: 8, fontSize: '0.82rem', color: '#93c5fd', maxWidth: 420, textAlign: 'center', minHeight: 36 }}>
        {SCAN_STEPS[step]}
      </div>
      <p style={{ fontSize: '0.78rem', color: 'rgba(148,163,184,0.5)' }}>
        已等待 {timeStr} · 请耐心等候，窗口正在工作中
      </p>
    </div>
  );
}

// ── 刷新中横幅（有数据时显示，不遮盖卡片）────────────────────────────────────
function RefreshingBanner() {
  return (
    <div style={{
      display: 'flex', alignItems: 'center', gap: '0.75rem',
      padding: '0.6rem 1rem', marginBottom: '1rem',
      background: 'rgba(59,130,246,0.1)', border: '1px solid rgba(96,165,250,0.2)',
      borderRadius: 8, fontSize: '0.82rem', color: '#93c5fd',
    }}>
      <div className="spinner" style={{ width: 16, height: 16, borderWidth: 2, flexShrink: 0 }} />
      正在后台重新扫描，完成后自动更新，请稍候…
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────

const STRATEGY_OPTIONS = [
  { value: 'sell_put',  label: '卖出 Put',  tip: TIPS.strategies.sell_put  },
  { value: 'buy_call',  label: '买入 Call', tip: TIPS.strategies.buy_call  },
  { value: 'sell_call', label: '卖出 Call', tip: TIPS.strategies.sell_call },
  { value: 'buy_put',   label: '买入 Put',  tip: TIPS.strategies.buy_put   },
];

function buildEndpoint(strategies, dteMin, dteMax, ivRank, relaxed) {
  const s = strategies.join(',') || 'sell_put';
  return `/api/scan?strategies=${encodeURIComponent(s)}&dte_min=${dteMin}&dte_max=${dteMax}&min_iv_rank=${ivRank}${relaxed ? '&relaxed=true' : ''}`;
}

const LS_ACCOUNT_KEY = 'alpha_account_size';
const LS_DAILY_SCAN = 'alpha_daily_scan_v2';

const todayKey = () => new Date().toISOString().slice(0, 10);

/** 当天、同一组筛选条件下保存在浏览器里的扫描结果；没有则返回 null。 */
function loadTodayScan(endpoint) {
  try {
    const saved = JSON.parse(localStorage.getItem(LS_DAILY_SCAN));
    return saved?.date === todayKey() && saved.endpoint === endpoint && saved.options?.length ? saved : null;
  } catch {
    return null;
  }
}

const formatScanTime = (iso) => new Date(iso).toLocaleString('zh-CN', {
  month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
});

export default function ScannerTab() {
  const [etfOnly, setEtfOnly] = useState(false);
  return (
    <>
      <div className="scanner-mode-switch" aria-label="扫描模式">
        <button aria-pressed={!etfOnly} onClick={() => setEtfOnly(false)}>全市场扫描</button>
        <button aria-pressed={etfOnly} onClick={() => setEtfOnly(true)}>简单模式 · ETF 现金担保 Put</button>
      </div>
      {etfOnly ? <SimpleScanner /> : <MarketScanner />}
    </>
  );
}

function MarketScanner() {
  const [selectedStrategies, setSelectedStrategies] = useState(['sell_put']);
  const [dteMin, setDteMin] = useState(7);
  const [dteMax, setDteMax] = useState(60);
  const [minIvRank, setMinIvRank] = useState(0);
  const [relaxed, setRelaxed] = useState(false);
  const [hideEarningsRisk, setHideEarningsRisk] = useState(false);
  const [showStandards, setShowStandards] = useState(false);
  const [selectedOption, setSelectedOption] = useState(null);
  const [quickAddOption, setQuickAddOption] = useState(null);
  const [accountSize, setAccountSize] = useState(() => parseFloat(localStorage.getItem(LS_ACCOUNT_KEY) || '0'));

  const saveAccountSize = (v) => {
    setAccountSize(v);
    localStorage.setItem(LS_ACCOUNT_KEY, String(v));
  };

  const endpoint = buildEndpoint(selectedStrategies, dteMin, dteMax, minIvRank, relaxed);
  const [localScan] = useState(() => loadTodayScan(endpoint));
  const [lastGoodOptions, setLastGoodOptions] = useState(localScan?.options ?? []);
  const { data, loading, error, refetch } = useApi(endpoint, { timeout: 300_000 });
  useRefreshPolling(data, error, endpoint, refetch);
  const handledData = useRef(null);

  useEffect(() => {
    // 切换条件后 data 仍是旧条件的结果，每份只处理一次，避免存到新条件名下
    if (!data?.data || handledData.current === data) return;
    handledData.current = data;
    if (data.refreshing && data.data.length === 0) return;
    setLastGoodOptions(data.data);
    if (data.data.length === 0) return;
    const time = new Date().toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
    try {
      localStorage.setItem(LS_DAILY_SCAN, JSON.stringify({ date: todayKey(), time, endpoint, options: data.data }));
    } catch { /* 浏览器存储已满或被禁用时不保存 */ }
  }, [data, endpoint]);

  const toggleStrategy = (val) => {
    setSelectedStrategies(prev =>
      prev.includes(val) ? prev.filter(s => s !== val) : [...prev, val]
    );
    setLastGoodOptions([]);
  };

  const handleRefresh = () => {
    refetch(endpoint + '&force_refresh=true');
  };

  const handleDteMin = (v) => { setDteMin(v); setLastGoodOptions([]); };
  const handleDteMax = (v) => { setDteMax(v); setLastGoodOptions([]); };

  const scanBusy = loading || (!!data?.refreshing && !error);
  const isInitialLoad = scanBusy && lastGoodOptions.length === 0;
  const isRefreshing  = scanBusy && lastGoodOptions.length > 0;
  const rawOptions = data?.data && !(data.refreshing && data.data.length === 0) ? data.data : lastGoodOptions;
  const showingLocalScan = localScan !== null && rawOptions === localScan.options;
  const displayOptions = hideEarningsRisk
    ? rawOptions.filter(o => !o.earningsRisk)
    : rawOptions;
  const hiddenEarningsCount = hideEarningsRisk
    ? rawOptions.filter(o => o.earningsRisk).length
    : 0;

  const handleExportReport = () => {
    const html = generateReport(displayOptions, {
      scanTime: loadTodayScan(endpoint)?.time,
      filters: { strategies: selectedStrategies, dteMin, dteMax, minIvRank },
    });
    const url = URL.createObjectURL(new Blob([html], { type: 'text/html;charset=utf-8' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = `alpha-options-${todayKey()}.html`;
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div style={{ animation: 'fadeInUp 0.4s ease-out' }}>

      {/* ── 筛选控制栏 ── */}
      <div className="glass-panel scanner-filter-bar" style={{ padding: '1rem 1.25rem', marginBottom: '1.5rem', display: 'flex', flexWrap: 'wrap', gap: '1.25rem', alignItems: 'center' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', color: 'var(--text-secondary)', fontSize: '0.85rem' }}>
          <Filter size={15} /> 筛选
        </div>

        <div className="scanner-strategy-buttons" style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
          {STRATEGY_OPTIONS.map(({ value, label, tip }) => (
            <Tooltip key={value} text={tip} width={280}>
              <button
                onClick={() => toggleStrategy(value)}
                style={{
                  padding: '0.35rem 0.9rem', borderRadius: '999px', cursor: 'pointer', fontSize: '0.8rem', whiteSpace: 'nowrap',
                  fontWeight: selectedStrategies.includes(value) ? 700 : 400,
                  border: `1px solid ${selectedStrategies.includes(value) ? 'rgba(96,165,250,0.6)' : 'rgba(255,255,255,0.1)'}`,
                  background: selectedStrategies.includes(value) ? 'rgba(59,130,246,0.2)' : 'transparent',
                  color: selectedStrategies.includes(value) ? '#60a5fa' : 'var(--text-secondary)',
                  transition: 'all 0.2s',
                }}
              >
                {label}
              </button>
            </Tooltip>
          ))}
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
          <span>到期天数</span>
          <input type="number" min={1} max={dteMax - 1} value={dteMin}
            onChange={e => handleDteMin(+e.target.value)}
            style={{ width: '48px', background: 'rgba(255,255,255,0.06)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '6px', color: 'var(--text-primary)', padding: '0.2rem 0.4rem', textAlign: 'center', fontSize: '0.82rem' }}
          />
          <span>–</span>
          <input type="number" min={dteMin + 1} max={365} value={dteMax}
            onChange={e => handleDteMax(+e.target.value)}
            style={{ width: '48px', background: 'rgba(255,255,255,0.06)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '6px', color: 'var(--text-primary)', padding: '0.2rem 0.4rem', textAlign: 'center', fontSize: '0.82rem' }}
          />
          <span>天</span>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
          <Tooltip text={TIPS.ivRank}><span>最低 IV Rank</span></Tooltip>
          <input type="number" min={0} max={100} value={minIvRank}
            onChange={e => setMinIvRank(+e.target.value)}
            style={{ width: '52px', background: 'rgba(255,255,255,0.06)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '6px', color: 'var(--text-primary)', padding: '0.2rem 0.4rem', textAlign: 'center', fontSize: '0.82rem' }}
          />
          <span>%</span>
        </div>

        {/* ── 财报高危开关 ── */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: '2px' }}>
          <button
            onClick={() => setHideEarningsRisk(v => !v)}
            style={{
              display: 'flex', alignItems: 'center', gap: '0.4rem',
              padding: '0.35rem 0.75rem', borderRadius: '8px', cursor: 'pointer',
              fontSize: '0.78rem', transition: 'all 0.2s',
              border: hideEarningsRisk
                ? '1px solid rgba(239,68,68,0.5)'
                : '1px solid rgba(255,255,255,0.15)',
              background: hideEarningsRisk
                ? 'rgba(239,68,68,0.12)'
                : 'rgba(16,185,129,0.08)',
              color: hideEarningsRisk ? '#fca5a5' : '#6ee7b7',
            }}
          >
            {hideEarningsRisk ? '⛔ 隐藏财报高危期权（已开启）' : '✅ 显示所有期权（含财报高危）'}
          </button>
          <span style={{ fontSize: '0.65rem', color: 'var(--text-secondary)', paddingLeft: '4px' }}>
            点击切换：财报前期权风险较高
          </span>
        </div>

        {/* ── 宽松模式开关 ── */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: '2px' }}>
          <button
            onClick={() => { setRelaxed(v => !v); setLastGoodOptions([]); }}
            style={{
              display: 'flex', alignItems: 'center', gap: '0.4rem',
              padding: '0.35rem 0.75rem', borderRadius: '8px', cursor: 'pointer',
              fontSize: '0.78rem', transition: 'all 0.2s',
              border: relaxed ? '1px solid rgba(251,191,36,0.5)' : '1px solid rgba(255,255,255,0.15)',
              background: relaxed ? 'rgba(251,191,36,0.12)' : 'transparent',
              color: relaxed ? '#fcd34d' : 'var(--text-secondary)',
            }}
          >
            {relaxed ? '🔓 宽松模式（已开启）' : '🔒 机构严格模式'}
          </button>
          <span style={{ fontSize: '0.65rem', color: 'var(--text-secondary)', paddingLeft: '4px' }}>
            市场平静时放宽门槛，候选更多
          </span>
        </div>

        {/* 账户规模（仓位建议基准） */}
        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', fontSize: '0.82rem', color: 'var(--text-secondary)' }}>
          <Tooltip text="设置账户规模后，每张期权卡片将显示建议合约数（单笔风险 ≤ 账户 2%）。">
            <span>账户规模</span>
          </Tooltip>
          <span>$</span>
          <input type="number" min={0} step={1000} value={accountSize || ''}
            placeholder="50000"
            onChange={e => saveAccountSize(+e.target.value)}
            style={{ width: '80px', background: 'rgba(255,255,255,0.06)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '6px', color: 'var(--text-primary)', padding: '0.2rem 0.4rem', textAlign: 'right', fontSize: '0.82rem' }}
          />
        </div>

        <button
          onClick={handleExportReport}
          disabled={scanBusy || displayOptions.length === 0}
          title={scanBusy || displayOptions.length === 0 ? '扫描完成且有结果后才能导出' : '下载今日交易计划 HTML 报告'}
          style={{
            marginLeft: 'auto', display: 'flex', alignItems: 'center', gap: '0.4rem',
            background: 'rgba(16,185,129,0.1)', border: '1px solid rgba(16,185,129,0.3)', color: '#6ee7b7',
            padding: '0.4rem 1rem', borderRadius: '8px', fontSize: '0.82rem',
            opacity: scanBusy || displayOptions.length === 0 ? 0.4 : 1,
            cursor: scanBusy || displayOptions.length === 0 ? 'not-allowed' : 'pointer',
          }}
        >
          <FileDown size={14} /> 导出报告
        </button>

        <button
          onClick={handleRefresh}
          disabled={scanBusy}
          style={{
            display: 'flex', alignItems: 'center', gap: '0.4rem',
            background: 'rgba(255,255,255,0.06)', border: '1px solid rgba(255,255,255,0.1)',
            color: 'var(--text-primary)', padding: '0.4rem 1rem', borderRadius: '8px',
            cursor: scanBusy ? 'not-allowed' : 'pointer', fontSize: '0.82rem', transition: 'all 0.2s',
          }}
        >
          <RefreshCw size={14} style={{ animation: scanBusy ? 'spin 1s linear infinite' : 'none' }} />
          {scanBusy ? '扫描中…' : '刷新数据'}
        </button>
      </div>

      {/* ── 机构筛选标准说明（可折叠）── */}
      <div className="glass-panel" style={{ padding: '0.7rem 1.25rem', marginBottom: '1rem' }}>
        <button
          onClick={() => setShowStandards(v => !v)}
          style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', background: 'none', border: 'none', color: 'var(--text-primary)', cursor: 'pointer', width: '100%', padding: 0, textAlign: 'left' }}
        >
          <span style={{ fontSize: '0.85rem', fontWeight: 600 }}>📐 机构筛选标准</span>
          <span style={{ fontSize: '0.7rem', color: '#60a5fa', background: 'rgba(59,130,246,0.12)', padding: '0.1rem 0.5rem', borderRadius: '999px', border: '1px solid rgba(96,165,250,0.25)' }}>已激活</span>
          <span style={{ marginLeft: 'auto', fontSize: '0.75rem', color: 'var(--text-secondary)' }}>{showStandards ? '▲ 收起' : '▼ 展开'}</span>
        </button>
        {showStandards && (() => {
          const hasSell = selectedStrategies.some(s => s.startsWith('sell_'));
          const hasBuy  = selectedStrategies.includes('buy_call') || selectedStrategies.includes('buy_put');
          const sellStds = [
            { label: 'σ-距离 ≥ 1.0σ', desc: '行权价须在到期预期波动幅度之外；模型估计到期越过它的概率约 16% 或更低', color: '#10b981' },
            { label: '|Δ| 0.10 – 0.40', desc: '与 1.0σ 同时生效时，卖 Put 实际只会选出 |Δ| 约 0.10–0.14 的保守合约', color: '#60a5fa' },
            { label: '卖 Put 历史未触及率 ≥ 70%', desc: '过去 1 年同样天数、同样跌幅距离，股价没有碰到行权价的比例；不是盈利回测', color: '#f59e0b' },
            { label: 'ROC ≤ 40%', desc: '年化资本回报率上限，过高意味着隐含风险过大', color: '#a78bfa' },
            { label: '年化回报 8–80%', desc: '卖 Call 下限为 3%；筛除过低回报与极端高风险期权', color: '#fb7185' },
          ];
          const buyStds = [
            { label: '门槛：|Δ| ≥ 0.30，距离 ≤ 15%', desc: '不达到就不显示；到期天数还须 ≥ 14 天', color: '#fb7185' },
            { label: '门槛：买 Call 须高于 SMA50', desc: '买 Put 没有均线门槛，但逆势会扣分', color: '#f59e0b' },
            { label: '评分：趋势与动量 35%', desc: 'RSI、MACD、均线与方向一致得分高：买 Call 看上涨，买 Put 看下跌', color: '#10b981' },
            { label: '评分：期权便宜 25%', desc: 'IV 百分位越低得分越高，不设硬性上限', color: '#8b5cf6' },
            { label: '评分：|Δ| 0.35–0.55 占 25%', desc: '其余 15% 看历史触及率与流动性', color: '#60a5fa' },
          ];
          const StdGrid = ({ items, title, titleColor }) => (
            <div>
              {title && <div style={{ fontSize: '0.72rem', fontWeight: 700, color: titleColor, marginBottom: '0.4rem', marginTop: '0.5rem' }}>{title}</div>}
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(185px, 1fr))', gap: '0.6rem' }}>
                {items.map(item => (
                  <div key={item.label} style={{ padding: '0.5rem 0.65rem', background: 'rgba(255,255,255,0.03)', borderRadius: '7px', borderLeft: `3px solid ${item.color}55` }}>
                    <div style={{ fontSize: '0.8rem', fontWeight: 700, color: item.color, marginBottom: '0.2rem' }}>{item.label}</div>
                    <div style={{ fontSize: '0.71rem', color: 'var(--text-secondary)', lineHeight: 1.45 }}>{item.desc}</div>
                  </div>
                ))}
              </div>
            </div>
          );
          return (
            <div style={{ marginTop: '0.75rem' }}>
              {hasSell && <StdGrid items={sellStds} title={hasBuy ? '📐 卖出策略标准（Sell Put / Sell Call）' : null} titleColor="#10b981" />}
              {hasBuy  && <StdGrid items={buyStds}  title={hasSell ? '📈 买入策略标准（Buy Call / Buy Put）' : null}            titleColor="#8b5cf6" />}
            </div>
          );
        })()}
      </div>

      {/* ── 内容区 ── */}

      {/* 首次加载：全屏 loading 动画 */}
      {isInitialLoad && <ScannerLoading />}

      {/* 刷新中：小横幅，卡片保持可见 */}
      {isRefreshing && <RefreshingBanner />}

      {showingLocalScan && (
        <p style={{ fontSize: '0.78rem', color: '#fbbf24', marginBottom: '1rem' }}>
          ⚡ 当前显示今日 {localScan.time} 保存在浏览器里的结果，报价可能已变化
        </p>
      )}

      {/* 错误提示（非首次也显示） */}
      {!loading && error && <ErrorBox message={error} />}

      {/* 收盘快照提示（美股未开盘 / 休市）*/}
      {!loading && !error && data?.stale && (
        <div style={{
          display: 'flex', alignItems: 'center', gap: '0.6rem',
          padding: '0.6rem 1rem', marginBottom: '1rem',
          background: 'rgba(96,165,250,0.1)', border: '1px solid rgba(96,165,250,0.3)',
          borderRadius: 8, fontSize: '0.82rem', color: '#93c5fd',
        }}>
          🕒 美股当前未开盘，以下为最近收盘快照（盘前无实时报价，IV 用历史波动率估算）—— 开盘后会自动更新为实时数据。
        </div>
      )}

      {/* 兜底提示（所有质量门槛全开，仅供参考）*/}
      {!loading && !error && data?.bestEffort && rawOptions.length > 0 && (
        <div style={{
          display: 'flex', alignItems: 'center', gap: '0.6rem',
          padding: '0.6rem 1rem', marginBottom: '1rem',
          background: 'rgba(239,68,68,0.1)', border: '1px solid rgba(239,68,68,0.35)',
          borderRadius: 8, fontSize: '0.82rem', color: '#fca5a5',
        }}>
          ⛔ 严格与宽松标准下都无结果 —— 以下是放开所有质量门槛后按分数排出的最接近候选，<b>均未达标，仅供参考</b>，请务必自行评估风险。
        </div>
      )}

      {/* 数据源标注 */}
      {!loading && !error && data?.source && rawOptions.length > 0 && (
        <p style={{ fontSize: '0.72rem', color: 'var(--text-secondary)', marginBottom: '0.5rem' }}>
          数据源：{SOURCE_LABELS[data.source] || data.source} · 扫描时间：{formatScanTime(data.updatedAt)}
        </p>
      )}

      {/* 缓存提示 */}
      {!loading && !error && data?.cached && !data.refreshing && (
        <p style={{ fontSize: '0.78rem', color: 'var(--text-secondary)', marginBottom: '1rem' }}>
          📦 数据来自缓存 · 超过 30 分钟会自动重新扫描，也可以点「刷新数据」
        </p>
      )}

      {/* 放宽筛选提示（自动放宽或手动宽松模式）*/}
      {!isInitialLoad && data?.relaxed && rawOptions.length > 0 && (
        <div style={{
          display: 'flex', alignItems: 'center', gap: '0.6rem',
          padding: '0.6rem 1rem', marginBottom: '1rem',
          background: 'rgba(251,191,36,0.1)', border: '1px solid rgba(251,191,36,0.3)',
          borderRadius: 8, fontSize: '0.82rem', color: '#fcd34d',
        }}>
          🔓 {relaxed ? '已开启宽松模式' : '机构标准下无结果，已自动放宽筛选门槛'}
          —— 以下候选未达机构级严格标准，请自行评估风险。
        </div>
      )}

      {/* 卡片列表（始终保留，刷新时不消失） */}
      {!isInitialLoad && (
        displayOptions.length === 0 && !scanBusy && !error ? (
          <div className="glass-panel" style={{ padding: '3rem', textAlign: 'center' }}>
            <h3>暂无符合条件的期权</h3>
            {hideEarningsRisk && hiddenEarningsCount > 0 ? (
              <div style={{ marginTop: '0.75rem' }}>
                <p style={{ color: '#fca5a5', fontSize: '0.9rem' }}>
                  ⛔ 所有 {hiddenEarningsCount} 个期权因财报风险被隐藏（当前处于财报季）
                </p>
                <button
                  onClick={() => setHideEarningsRisk(false)}
                  style={{ marginTop: '0.75rem', padding: '0.45rem 1.2rem', borderRadius: '8px', border: '1px solid rgba(96,165,250,0.4)', background: 'rgba(59,130,246,0.15)', color: '#60a5fa', cursor: 'pointer', fontSize: '0.85rem', fontWeight: 600 }}
                >
                  显示全部（含财报高危）
                </button>
              </div>
            ) : (
              <div style={{ marginTop: '0.75rem' }}>
                <p style={{ color: 'var(--text-secondary)', fontSize: '0.9rem', marginBottom: '0.75rem' }}>
                  当前过滤条件下无结果，以下原因可能导致此问题：
                </p>
                <ul style={{ listStyle: 'none', padding: 0, margin: 0, display: 'flex', flexDirection: 'column', gap: '0.45rem' }}>
                  {dteMax - dteMin < 14 && (
                    <li style={{ color: '#fbbf24', fontSize: '0.85rem' }}>
                      ⚠ DTE 范围过窄（{dteMin}–{dteMax} 天），建议至少保留 14 天跨度
                    </li>
                  )}
                  {minIvRank > 30 && (
                    <li style={{ color: '#fbbf24', fontSize: '0.85rem' }}>
                      ⚠ 最低 IV Rank 设为 {minIvRank}%，过滤掉了大量低波动期权，可尝试降至 0
                    </li>
                  )}
                  {selectedStrategies.some(s => s.startsWith('buy_')) && (
                    <li style={{ color: '#a78bfa', fontSize: '0.85rem' }}>
                      ℹ 买入策略要求 |Δ| ≥ 0.30、距离 ≤ 15%、到期 ≥ 14 天；买 Call 还要求股价高于 50 日均线
                    </li>
                  )}
                  <li style={{ color: 'var(--text-secondary)', fontSize: '0.82rem' }}>
                    ℹ 期权扫描需符合σ距离、年化收益率、Delta 等机构级筛选标准；市场平静期结果会减少
                  </li>
                </ul>
              </div>
            )}
          </div>
        ) : (
          <>
            {displayOptions.length > 0 && (
              <div style={{ display: 'flex', alignItems: 'center', gap: '1rem', marginBottom: '1rem', flexWrap: 'wrap' }}>
                <p style={{ fontSize: '0.8rem', color: 'var(--text-secondary)', margin: 0 }}>
                  找到 {displayOptions.length} 个符合条件的期权，按综合评分排列；买卖价差过大的排后面，到期前有财报的排最后
                </p>
                {hiddenEarningsCount > 0 && (
                  <span style={{ fontSize: '0.75rem', color: '#fca5a5', background: 'rgba(239,68,68,0.1)', border: '1px solid rgba(239,68,68,0.25)', padding: '0.15rem 0.5rem', borderRadius: '999px' }}>
                    ⛔ 已隐藏 {hiddenEarningsCount} 条财报高危期权
                  </span>
                )}
              </div>
            )}
            <div className="dashboard-grid">
              {displayOptions.map((opt, i) => (
                <OptionCard
                  key={`${opt.symbol}-${opt.strategy}-${i}`}
                  option={opt}
                  onClick={() => setSelectedOption(opt)}
                  onQuickAdd={(o) => setQuickAddOption(o)}
                  accountSize={accountSize}
                />
              ))}
            </div>
          </>
        )
      )}

      {selectedOption && (
        <DetailModal option={selectedOption} onClose={() => setSelectedOption(null)} />
      )}

      {quickAddOption && (
        <QuickAddModal option={quickAddOption} onClose={() => setQuickAddOption(null)} />
      )}
    </div>
  );
}
