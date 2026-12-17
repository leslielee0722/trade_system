import { useEffect, useState } from "react";
import {
  Activity,
  Bell,
  CandlestickChart,
  ExternalLink,
  FlaskConical,
  Newspaper,
  RefreshCw,
  ShieldAlert,
  TrendingUp,
  Vault,
  Wallet,
} from "lucide-react";
import {
  api,
  type ChartPayload,
  type ConvictionTier,
  type DashboardPayload,
  type Direction,
  type EntrySignal,
  type Market,
  type PolicyIntelPayload,
  type PolicyStance,
  type PositionMonitor,
  type ResearchPayload,
  type WebhookConfig,
} from "./api";
import { KlineChart } from "./components/KlineChart";
import { EquityChart } from "./components/EquityChart";

type TabId = "overview" | "policy" | "chart" | "positions" | "research" | "alerts";

const MARKET_LABEL: Record<Market, string> = {
  A_SHARE: "A股 (CNY · 1x多)",
  US_STOCK: "美股 (USD · 最高5x)",
  BTC: "BTC (USDT · 最高5x)",
};

export function App() {
  const [tab, setTab] = useState<TabId>("overview");
  const [dashboard, setDashboard] = useState<DashboardPayload | null>(null);
  const [universe, setUniverse] = useState<Record<Market, { symbols: string[]; routed_strategies: string[] }> | null>(null);
  const [closedPositions, setClosedPositions] = useState<any[]>([]);
  const [research, setResearch] = useState<ResearchPayload | null>(null);
  const [policyIntel, setPolicyIntel] = useState<PolicyIntelPayload | null>(null);
  const [policyLoading, setPolicyLoading] = useState(false);
  const [policyMarketFilter, setPolicyMarketFilter] = useState<string>("ALL");
  const [policyPolarityFilter, setPolicyPolarityFilter] = useState<string>("ALL");
  const [loading, setLoading] = useState(false);
  const [researchLoading, setResearchLoading] = useState(false);
  const [toast, setToast] = useState<{ text: string; error?: boolean } | null>(null);

  // Chart state
  const [chartMarket, setChartMarket] = useState<Market>("BTC");
  const [chartSymbol, setChartSymbol] = useState<string>("BTC/USDT");
  const [chartData, setChartData] = useState<ChartPayload | null>(null);
  const [showMA, setShowMA] = useState(true);
  const [showKAMA, setShowKAMA] = useState(true);
  const [showVegas, setShowVegas] = useState(true);
  const [showMarkers, setShowMarkers] = useState(true);

  // Manual trade form state
  const [form, setForm] = useState({
    market: "BTC" as Market,
    symbol: "BTC/USDT",
    direction: "LONG" as Direction,
    entry_price: "",
    quantity: "",
    stop_price: "",
    leverage: "1",
    conviction_tier: "MEDIUM" as ConvictionTier,
    conviction_score: "70",
    strategy_name: "s3_kama_adaptive",
    notes: "",
  });

  // WeChat notification form state
  const [webhooks, setWebhooks] = useState<WebhookConfig>({
    enabled: false,
    wecom_url: "",
    serverchan_key: "",
    pushplus_token: "",
    scan_interval_minutes: 60,
  });

  // Research date range
  const [resStart, setResStart] = useState("2021-01-01");
  const [resEnd, setResEnd] = useState("2026-12-01");

  const showToast = (text: string, error = false) => {
    setToast({ text, error });
    window.setTimeout(() => setToast(null), 4200);
  };

  const loadCore = async (refresh = false) => {
    setLoading(true);
    try {
      const [dash, uni, closed] = await Promise.all([
        api.getDashboard(refresh),
        api.getUniverse(),
        api.listPositions("CLOSED"),
      ]);
      setDashboard(dash);
      setUniverse(uni);
      setClosedPositions(closed);
      setWebhooks(dash.webhooks);
    } catch (e: any) {
      showToast(`加载失败: ${e.message}`, true);
    } finally {
      setLoading(false);
    }
  };

  const loadChart = async (m: Market, sym: string) => {
    try {
      const data = await api.getChart(m, sym, 360);
      setChartData(data);
    } catch (e: any) {
      showToast(`图表加载失败: ${e.message}`, true);
    }
  };

  const loadResearch = async () => {
    if (research) return;
    setResearchLoading(true);
    try {
      const data = await api.getLatestResearch();
      setResearch(data);
    } catch (e: any) {
      showToast(`研究报告加载失败: ${e.message}`, true);
    } finally {
      setResearchLoading(false);
    }
  };

  const loadPolicyIntel = async (refresh = false) => {
    setPolicyLoading(true);
    try {
      const data = refresh ? await api.refreshPolicyIntel(undefined, false) : await api.getPolicyIntel(false);
      setPolicyIntel(data);
      if (refresh) {
        await loadCore(false);
        showToast("已完成全市场网上政策检索与正/中/负性自动判定");
      }
    } catch (e: any) {
      showToast(`政策情报检索失败: ${e.message}`, true);
    } finally {
      setPolicyLoading(false);
    }
  };

  useEffect(() => {
    loadCore(false);
  }, []);

  useEffect(() => {
    if (tab === "chart") loadChart(chartMarket, chartSymbol);
    if (tab === "research") loadResearch();
    if (tab === "policy" && !policyIntel) loadPolicyIntel(false);
  }, [tab, chartMarket, chartSymbol]);

  const handleScanNow = async (refresh: boolean, push: boolean) => {
    setLoading(true);
    try {
      const res = await api.triggerScan(refresh, push);
      await loadCore(false);
      showToast(`扫描完成 (${res.scanned_at})：发现 ${res.signals_found} 条信号，新增 ${res.new_alerts} 条预警`);
    } catch (e: any) {
      showToast(`扫描失败: ${e.message}`, true);
    } finally {
      setLoading(false);
    }
  };

  const handlePolicyChange = async (market: Market, stance: PolicyStance | null, mode: "AUTO" | "MANUAL" = "MANUAL") => {
    try {
      await api.setPolicy(market, stance, mode);
      await loadCore(false);
      if (policyIntel) {
        const latest = await api.getPolicyIntel(false);
        setPolicyIntel(latest);
      }
      showToast(mode === "AUTO" ? `${market} 政策已切换为「自动检索驱动」` : `${market} 政策已手动锁定为 ${stance}`);
    } catch (e: any) {
      showToast(e.message, true);
    }
  };

  const handleVaultSkim = async (market: Market) => {
    const input = window.prompt(`请输入要划转进 ${market} 安全金库 (Profit Vault) 的锁利金额：`, "5000");
    if (!input) return;
    const amt = Number(input);
    if (!amt || amt <= 0) return;
    try {
      await api.skimVault(market, amt);
      await loadCore(false);
      showToast(`已成功划转 ${amt} 至 ${market} 安全金库`);
    } catch (e: any) {
      showToast(e.message, true);
    }
  };

  const prefillFromSignal = (sig: EntrySignal) => {
    setForm({
      market: sig.market,
      symbol: sig.symbol,
      direction: sig.direction,
      entry_price: String(sig.entry_price),
      quantity: String(sig.suggested_qty || 1),
      stop_price: String(sig.stop_price),
      leverage: String(sig.suggested_leverage || 1),
      conviction_tier: sig.conviction_tier,
      conviction_score: String(sig.conviction_score),
      strategy_name: sig.strategy,
      notes: sig.reason,
    });
    setTab("positions");
    showToast(`已从 ${sig.symbol} 信号预填人工录单表单，请核对后提交`);
  };

  const handleOpenManualPosition = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      await api.openPosition({
        ...form,
        entry_price: Number(form.entry_price),
        quantity: Number(form.quantity),
        stop_price: Number(form.stop_price),
        leverage: Number(form.leverage),
        conviction_score: Number(form.conviction_score),
      });
      await loadCore(false);
      showToast(`已录入持仓：${form.symbol} (${form.direction})`);
    } catch (err: any) {
      showToast(`录单被风控宪法拦截：${err.message}`, true);
    }
  };

  const handleBreakevenOrStop = async (p: PositionMonitor, isBe: boolean) => {
    const defPrice = isBe ? p.suggested_breakeven_stop : p.suggested_trailing_stop;
    const val = window.prompt(
      isBe ? `确认将 ${p.symbol} 止损推至保本位？` : `输入 ${p.symbol} 新的动态止损价（只进不退）：`,
      String(defPrice)
    );
    if (!val) return;
    try {
      await api.updateStop(p.position_id, { new_stop_price: Number(val), mark_breakeven: isBe });
      await loadCore(false);
      showToast(`已更新 ${p.symbol} 动态止损至 ${val}`);
    } catch (err: any) {
      showToast(err.message, true);
    }
  };

  const handlePyramidAdd = async (p: PositionMonitor) => {
    const px = window.prompt(`输入 ${p.symbol} 浮盈加码成交价（必须高于均价 ${p.avg_entry_price}，严禁浮亏摊平）：`, String(p.mark_price));
    if (!px) return;
    const qty = window.prompt(`输入加码数量（单次 ≤ 底仓 ${p.initial_quantity}）：`, String((p.initial_quantity * 0.5).toFixed(4)));
    if (!qty) return;
    try {
      await api.pyramidAdd(p.position_id, {
        add_price: Number(px),
        add_quantity: Number(qty),
        new_stop_price: p.suggested_breakeven_stop,
      });
      await loadCore(false);
      showToast(`${p.symbol} 浮盈金字塔加码已记录`);
    } catch (err: any) {
      showToast(`加码被风控拦截：${err.message}`, true);
    }
  };

  const handleClosePosition = async (p: PositionMonitor, ratio: number) => {
    const px = window.prompt(
      ratio < 1 ? `输入 ${p.symbol} 部分止盈 (${ratio * 100}%) 成交价：` : `输入 ${p.symbol} 全部平仓成交价：`,
      String(p.mark_price)
    );
    if (!px) return;
    try {
      await api.closePosition(p.position_id, {
        exit_price: Number(px),
        exit_reason: ratio < 1 ? "CLIMAX_PARTIAL" : "MANUAL_EXIT",
        close_ratio: ratio,
      });
      await loadCore(false);
      showToast(ratio < 1 ? `${p.symbol} 已落袋 ${ratio * 100}% 仓位` : `${p.symbol} 已全部平仓`);
    } catch (err: any) {
      showToast(err.message, true);
    }
  };

  const handleSaveWebhooks = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      const saved = await api.saveWebhooks(webhooks);
      setWebhooks(saved);
      showToast("微信推送与定时扫描配置已保存");
    } catch (err: any) {
      showToast(err.message, true);
    }
  };

  const handleTestWebhooks = async () => {
    try {
      const res = await api.testWebhooks();
      if (res.success) {
        showToast(`微信测试卡片发送成功：${res.delivered_channels.join(", ")}`);
      } else {
        showToast("请先填写至少一种微信推送配置（企业微信 Webhook / Server酱 / PushPlus）", true);
      }
    } catch (err: any) {
      showToast(err.message, true);
    }
  };

  const handleRunResearch = async () => {
    setResearchLoading(true);
    try {
      const data = await api.runResearch(resStart, resEnd, false);
      setResearch(data);
      showToast(`全套研究回测完成 (${resStart} ~ ${resEnd})`);
    } catch (err: any) {
      showToast(err.message, true);
    } finally {
      setResearchLoading(false);
    }
  };

  return (
    <div className="app-shell">
      {/* Top Navigation */}
      <header className="topbar">
        <div className="brand">
          <div className="brand-badge">QT</div>
          <div>
            <h1>多市场自适应趋势量化看板</h1>
            <span>A股 · 美股 · BTC ｜ 只做趋势不做震荡 · 亏小钱赚大钱</span>
          </div>
        </div>

        <nav className="nav-tabs">
          <button className={`nav-tab ${tab === "overview" ? "active" : ""}`} onClick={() => setTab("overview")}>
            <TrendingUp size={14} /> 总览与信号
          </button>
          <button className={`nav-tab ${tab === "policy" ? "active" : ""}`} onClick={() => setTab("policy")}>
            <Newspaper size={14} /> 政策情报
          </button>
          <button className={`nav-tab ${tab === "chart" ? "active" : ""}`} onClick={() => setTab("chart")}>
            <CandlestickChart size={14} /> K线与标注
          </button>
          <button className={`nav-tab ${tab === "positions" ? "active" : ""}`} onClick={() => setTab("positions")}>
            <Wallet size={14} /> 持仓与录单
          </button>
          <button className={`nav-tab ${tab === "research" ? "active" : ""}`} onClick={() => setTab("research")}>
            <FlaskConical size={14} /> 回测与消融
          </button>
          <button className={`nav-tab ${tab === "alerts" ? "active" : ""}`} onClick={() => setTab("alerts")}>
            <Bell size={14} /> 预警与推送
          </button>
        </nav>

        <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
          <span style={{ fontSize: 11, color: "#94a3b8" }}>
            {dashboard ? `更新: ${dashboard.scanned_at}` : "加载中..."}
          </span>
          <button className="btn btn-primary" disabled={loading} onClick={() => handleScanNow(false, false)}>
            <RefreshCw size={13} /> 立即扫描
          </button>
          <button className="btn" disabled={loading} onClick={() => handleScanNow(true, true)}>
            拉新行情并推送
          </button>
        </div>
      </header>

      <main className="main-content">
        {/* ================= TAB 1: OVERVIEW & SIGNALS ================= */}
        {tab === "overview" && dashboard && (
          <>
            <section className="grid-4">
              <div className="card">
                <div className="kpi-label">全局折算总财富 ({dashboard.global.base_currency})</div>
                <div className="kpi-value">¥ {dashboard.global.total_wealth_cny.toLocaleString()}</div>
                <div className={`kpi-sub ${dashboard.global.total_return_pct >= 0 ? "pos" : "neg"}`}>
                  累计收益 {dashboard.global.total_return_pct >= 0 ? "+" : ""}
                  {dashboard.global.total_return_pct}%（初始 ¥{dashboard.global.initial_capital_cny.toLocaleString()}）
                </div>
              </div>
              <div className="card">
                <div className="kpi-label">活跃交易净值</div>
                <div className="kpi-value">¥ {dashboard.global.active_equity_cny.toLocaleString()}</div>
                <div className="kpi-sub">跨三市场独立保证金与现金</div>
              </div>
              <div className="card">
                <div className="kpi-label">安全金库锁利 (Profit Vault)</div>
                <div className="kpi-value warn">¥ {dashboard.global.vault_locked_cny.toLocaleString()}</div>
                <div className="kpi-sub">Tony 提半留半 · 严禁用于高风险开仓</div>
              </div>
              <div className="card">
                <div className="kpi-label">实时持仓 / 最新信号</div>
                <div className="kpi-value info">
                  {dashboard.position_monitors.length} 持仓 / {dashboard.entry_signals.filter((s) => s.approved).length} 可执行
                </div>
                <div className="kpi-sub">
                  评分门槛：低 &lt;{dashboard.scoring_tiers.low_max} · 中 {dashboard.scoring_tiers.low_max}-{dashboard.scoring_tiers.medium_max} · 高 ≥{dashboard.scoring_tiers.medium_max}
                </div>
              </div>
            </section>

            {/* Three-Market Adaptive Regime Cards */}
            <section className="grid-3">
              {(["A_SHARE", "US_STOCK", "BTC"] as Market[]).map((m) => {
                const reg = dashboard.regimes[m];
                const acct = dashboard.global.accounts.find((a) => a.market === m);
                if (!reg || !acct) return null;
                const badgeCls =
                  reg.regime === "BULL" ? "badge-bull" : reg.regime === "BEAR" ? "badge-bear" : "badge-chop";
                return (
                  <div className="card" key={m}>
                    <div className="card-header">
                      <div>
                        <div className="card-title">{MARKET_LABEL[m]}</div>
                        <div className="card-subtitle">
                          基准 {reg.benchmark}: {reg.benchmark_close} ({reg.as_of})
                        </div>
                      </div>
                      <span className={`badge ${badgeCls}`}>{reg.regime}</span>
                    </div>

                    <div className="metric-row">
                      <span>周线 MA20 / 道氏结构</span>
                      <strong>
                        {reg.weekly_above_ma20 ? "站上 MA20 (多)" : "跌破 MA20 (空)"} · {reg.dow_trend}
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>Kaufman ER / ADX</span>
                      <strong>
                        ER {reg.efficiency_ratio.toFixed(3)} · ADX {reg.adx.toFixed(1)}
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>200日线乖离 / 宏观流动性</span>
                      <strong>
                        {reg.deviation_200d_pct >= 0 ? "+" : ""}
                        {reg.deviation_200d_pct}% · Macro {reg.macro_score >= 0 ? "+" : ""}
                        {reg.macro_score}
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>子账户总财富 / 金库</span>
                      <strong>
                        {acct.total_wealth.toLocaleString()} {acct.currency} (金库 {acct.vault_locked.toLocaleString()})
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>政策极性 ({reg.policy_mode === "MANUAL" ? "人工覆盖" : "自动检索"})</span>
                      <span
                        className={`badge ${
                          acct.policy_switch === "TAILWIND"
                            ? "badge-bull"
                            : acct.policy_switch === "HEADWIND"
                              ? "badge-bear"
                              : "badge-low"
                        }`}
                      >
                        {acct.policy_switch === "TAILWIND" ? "正面顺风" : acct.policy_switch === "HEADWIND" ? "负面逆风" : "中性"}
                        {reg.policy_score !== undefined ? ` (${reg.policy_score >= 0 ? "+" : ""}${reg.policy_score.toFixed(2)})` : ""}
                      </span>
                    </div>
                    <div className="metric-row">
                      <span>路由策略</span>
                      <span style={{ color: "#38bdf8", fontSize: 11 }}>{reg.routed_strategies.join(" + ")}</span>
                    </div>

                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: 12, gap: 6, flexWrap: "wrap" }}>
                      <div className="pill-group" title="默认由网上政策检索自动判定，可随时人工覆盖">
                        <button
                          className={`pill-btn ${acct.policy_mode !== "MANUAL" ? "active" : ""}`}
                          onClick={() => handlePolicyChange(m, null, "AUTO")}
                        >
                          自动
                        </button>
                        {(["TAILWIND", "NEUTRAL", "HEADWIND"] as PolicyStance[]).map((st) => (
                          <button
                            key={st}
                            className={`pill-btn ${
                              acct.policy_mode === "MANUAL" && acct.policy_switch === st
                                ? st === "TAILWIND"
                                  ? "active-tailwind"
                                  : st === "HEADWIND"
                                    ? "active-headwind"
                                    : "active"
                                : ""
                            }`}
                            onClick={() => handlePolicyChange(m, st, "MANUAL")}
                          >
                            {st === "TAILWIND" ? "正面" : st === "NEUTRAL" ? "中性" : "负面"}
                          </button>
                        ))}
                      </div>
                      <div style={{ display: "flex", gap: 6 }}>
                        <button className="btn btn-sm" onClick={() => handleVaultSkim(m)}>
                          <Vault size={12} /> 锁利金库
                        </button>
                        {!acct.cooldown_until && (
                          <button
                            className="btn btn-sm"
                            title="老恶魔纪律：震荡市或心态波动时主动锁定冷静期（期间只允许平仓、禁止开新仓）"
                            onClick={async () => {
                              const d = window.prompt(`为 ${m} 开启主动冷静期天数（如 7 或 14 天，期间只平不开）：`, "14");
                              if (!d) return;
                              try {
                                await api.lockCooldown(m, Number(d));
                                await loadCore(false);
                                showToast(`${m} 已锁定 ${d} 天主动冷静期（只允许平仓）`);
                              } catch (err: any) {
                                showToast(err.message, true);
                              }
                            }}
                          >
                            冷静锁
                          </button>
                        )}
                      </div>
                    </div>
                    {acct.cooldown_until && (
                      <div style={{ marginTop: 8, fontSize: 11, color: "#ef4444", display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                        <span>⚠ 连亏 3 次冷静期已激活 ({acct.cooldown_until})</span>
                        <button
                          className="btn btn-sm"
                          onClick={async () => {
                            await api.resetCooldown(m);
                            await loadCore(false);
                          }}
                        >
                          解除冷静
                        </button>
                      </div>
                    )}
                  </div>
                );
              })}
            </section>

            {/* Latest Actionable Entry Signals */}
            <section className="card">
              <div className="card-header">
                <div>
                  <div className="card-title">
                    <Activity size={16} color="#38bdf8" /> 近 3 个交易日扫描信号（按三档确定性评分排序）
                  </div>
                  <div className="card-subtitle">系统严格执行大势过滤与低档 C 级过滤；仅高档 A 级开放浮盈金字塔加码</div>
                </div>
              </div>
              {dashboard.entry_signals.length === 0 ? (
                <div className="empty-state">当前市场处于震荡空仓期或暂无新触发信号 —— “钱是坐着等出来的，宁可错过不做错”。</div>
              ) : (
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>市场 / 标的</th>
                        <th>方向</th>
                        <th>等级 / 总分</th>
                        <th>触发策略</th>
                        <th>参考入场 / 初始止损</th>
                        <th>盈亏比</th>
                        <th>建议数量 / 杠杆</th>
                        <th>状态</th>
                        <th>操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {dashboard.entry_signals.map((sig) => (
                        <tr key={`${sig.market}-${sig.symbol}-${sig.signal_date}`}>
                          <td>
                            <strong>{sig.symbol}</strong>
                            <div style={{ fontSize: 11, color: "#94a3b8" }}>
                              {sig.market} · {sig.signal_date}
                            </div>
                          </td>
                          <td>
                            <span className={`badge ${sig.direction === "LONG" ? "badge-long" : "badge-short"}`}>
                              {sig.direction}
                            </span>
                          </td>
                          <td>
                            <span
                              className={`badge ${
                                sig.conviction_tier === "HIGH"
                                  ? "badge-high"
                                  : sig.conviction_tier === "MEDIUM"
                                    ? "badge-medium"
                                    : "badge-low"
                              }`}
                            >
                              {sig.conviction_tier} · {sig.conviction_score}
                            </span>
                          </td>
                          <td>{sig.supporting_strategies.join(" + ")}</td>
                          <td>
                            {sig.entry_price} / <span className="warn">{sig.stop_price}</span>
                          </td>
                          <td>{sig.expected_rr}:1</td>
                          <td>
                            {sig.suggested_qty} ({sig.suggested_leverage}x)
                          </td>
                          <td>
                            {sig.approved ? (
                              <span className="pos">建议执行</span>
                            ) : (
                              <span className="warn">{sig.block_reason || "过滤"}</span>
                            )}
                          </td>
                          <td style={{ display: "flex", gap: 6 }}>
                            <button
                              className="btn btn-sm"
                              onClick={() => {
                                setChartMarket(sig.market);
                                setChartSymbol(sig.symbol);
                                setTab("chart");
                              }}
                            >
                              K线
                            </button>
                            {sig.approved && (
                              <button className="btn btn-sm btn-success" onClick={() => prefillFromSignal(sig)}>
                                一键录单
                              </button>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          </>
        )}

        {/* ================= TAB 1.5: ONLINE POLICY INTELLIGENCE ================= */}
        {tab === "policy" && (
          <>
            <section className="card">
              <div className="card-header">
                <div>
                  <div className="card-title">
                    <Newspaper size={16} color="#38bdf8" /> 网上政策情报检索与「正面 / 中性 / 负面」自动判定中心
                  </div>
                  <div className="card-subtitle">
                    自动聚合央行/证监会/财联社/新浪电报、美联储官方公告、Google News & Cointelegraph，结合加权金融词典、否定词反转与72小时时效衰减自动打分
                  </div>
                </div>
                <button className="btn btn-primary" disabled={policyLoading} onClick={() => loadPolicyIntel(true)}>
                  <RefreshCw size={13} /> {policyLoading ? "正在检索全网政策..." : "重新检索全网政策"}
                </button>
              </div>

              {policyIntel ? (
                <div className="grid-3">
                  {(["A_SHARE", "US_STOCK", "BTC"] as Market[]).map((m) => {
                    const ass = policyIntel.assessments[m];
                    const mode = policyIntel.modes[m] || "AUTO";
                    const activeStance = policyIntel.active_stances[m] || "NEUTRAL";
                    if (!ass) return null;
                    const badgeCls =
                      ass.polarity === "POSITIVE" ? "badge-bull" : ass.polarity === "NEGATIVE" ? "badge-bear" : "badge-low";
                    return (
                      <div className="card" key={m} style={{ background: "#0b1120" }}>
                        <div className="card-header">
                          <div>
                            <div className="card-title">{MARKET_LABEL[m]}</div>
                            <div className="card-subtitle">
                              模式: <strong>{mode === "AUTO" ? "自动检索驱动" : `人工锁定 (${activeStance})`}</strong>
                            </div>
                          </div>
                          <span className={`badge ${badgeCls}`}>
                            {ass.polarity_zh} ({ass.score >= 0 ? "+" : ""}
                            {ass.score.toFixed(2)})
                          </span>
                        </div>

                        <div className="metric-row">
                          <span>条目分布（正 / 中 / 负）</span>
                          <strong>
                            <span className="pos">{ass.positive_count} 正</span> / {ass.neutral_count} 中 /{" "}
                            <span className="neg">{ass.negative_count} 负</span>（共 {ass.total_items} 条）
                          </strong>
                        </div>
                        <div className="metric-row">
                          <span>模型判定置信度</span>
                          <strong>{(ass.confidence * 100).toFixed(0)}%</strong>
                        </div>
                        <div className="metric-row">
                          <span>数据来源</span>
                          <span style={{ fontSize: 11, color: "#38bdf8" }}>{ass.sources_used.join(" · ") || "-"}</span>
                        </div>
                        <div style={{ marginTop: 10, fontSize: 12, color: "#cbd5e1", lineHeight: 1.55 }}>
                          {ass.summary_reason}
                        </div>
                        <div style={{ marginTop: 10, display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                          <span style={{ fontSize: 11, color: "#64748b" }}>检索: {ass.fetched_at.slice(0, 19).replace("T", " ")} UTC</span>
                          <div className="pill-group">
                            <button
                              className={`pill-btn ${mode === "AUTO" ? "active" : ""}`}
                              onClick={() => handlePolicyChange(m, null, "AUTO")}
                            >
                              自动
                            </button>
                            <button
                              className={`pill-btn ${mode === "MANUAL" && activeStance === "TAILWIND" ? "active-tailwind" : ""}`}
                              onClick={() => handlePolicyChange(m, "TAILWIND", "MANUAL")}
                            >
                              正面
                            </button>
                            <button
                              className={`pill-btn ${mode === "MANUAL" && activeStance === "NEUTRAL" ? "active" : ""}`}
                              onClick={() => handlePolicyChange(m, "NEUTRAL", "MANUAL")}
                            >
                              中性
                            </button>
                            <button
                              className={`pill-btn ${mode === "MANUAL" && activeStance === "HEADWIND" ? "active-headwind" : ""}`}
                              onClick={() => handlePolicyChange(m, "HEADWIND", "MANUAL")}
                            >
                              负面
                            </button>
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>
              ) : (
                <div className="empty-state">{policyLoading ? "正在联网抓取三市场最新政策资讯并计算正/中/负性..." : "暂无政策情报，请点击右上角检索"}</div>
              )}
            </section>

            {policyIntel && (
              <section className="card">
                <div className="card-header">
                  <div className="card-title">实时检索到的政策新闻明细与自动定性依据</div>
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                    <div className="pill-group">
                      {["ALL", "A_SHARE", "US_STOCK", "BTC"].map((mk) => (
                        <button
                          key={mk}
                          className={`pill-btn ${policyMarketFilter === mk ? "active" : ""}`}
                          onClick={() => setPolicyMarketFilter(mk)}
                        >
                          {mk === "ALL" ? "全部市场" : mk}
                        </button>
                      ))}
                    </div>
                    <div className="pill-group">
                      {[
                        ["ALL", "全部极性"],
                        ["POSITIVE", "正面"],
                        ["NEUTRAL", "中性"],
                        ["NEGATIVE", "负面"],
                      ].map(([val, lbl]) => (
                        <button
                          key={val}
                          className={`pill-btn ${policyPolarityFilter === val ? "active" : ""}`}
                          onClick={() => setPolicyPolarityFilter(val)}
                        >
                          {lbl}
                        </button>
                      ))}
                    </div>
                  </div>
                </div>

                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>市场</th>
                        <th>自动定性 / 得分</th>
                        <th>政策资讯标题</th>
                        <th>来源 / 时间</th>
                        <th>定性依据（命中因子）</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(["A_SHARE", "US_STOCK", "BTC"] as Market[])
                        .flatMap((m) => policyIntel.assessments[m]?.items || [])
                        .filter((it) => policyMarketFilter === "ALL" || it.market === policyMarketFilter)
                        .filter((it) => policyPolarityFilter === "ALL" || it.polarity === policyPolarityFilter)
                        .map((it) => (
                          <tr key={`${it.market}-${it.item_id}`}>
                            <td>
                              <strong>{it.market}</strong>
                            </td>
                            <td>
                              <span
                                className={`badge ${
                                  it.polarity === "POSITIVE"
                                    ? "badge-bull"
                                    : it.polarity === "NEGATIVE"
                                      ? "badge-bear"
                                      : "badge-low"
                                }`}
                              >
                                {it.polarity === "POSITIVE" ? "正面" : it.polarity === "NEGATIVE" ? "负面" : "中性"} ·{" "}
                                {it.score >= 0 ? "+" : ""}
                                {it.score.toFixed(2)}
                              </span>
                            </td>
                            <td style={{ whiteSpace: "normal", maxWidth: 420 }}>
                              {it.url ? (
                                <a
                                  href={it.url}
                                  target="_blank"
                                  rel="noreferrer"
                                  style={{ color: "#f8fafc", textDecoration: "none", display: "inline-flex", alignItems: "center", gap: 4 }}
                                >
                                  {it.title} <ExternalLink size={11} color="#38bdf8" />
                                </a>
                              ) : (
                                it.title
                              )}
                            </td>
                            <td>
                              <div>{it.source}</div>
                              <div style={{ fontSize: 11, color: "#64748b" }}>{it.published_at.slice(0, 16).replace("T", " ")}</div>
                            </td>
                            <td style={{ whiteSpace: "normal", maxWidth: 320, fontSize: 11.5, color: "#94a3b8" }}>{it.rationale}</td>
                          </tr>
                        ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}
          </>
        )}

        {/* ================= TAB 2: PROFESSIONAL K-LINE CHART ================= */}
        {tab === "chart" && (
          <section className="card">
            <div className="card-header">
              <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
                <div className="pill-group">
                  {(["A_SHARE", "US_STOCK", "BTC"] as Market[]).map((m) => (
                    <button
                      key={m}
                      className={`pill-btn ${chartMarket === m ? "active" : ""}`}
                      onClick={() => {
                        setChartMarket(m);
                        const firstSym = universe?.[m]?.symbols[0] || (m === "BTC" ? "BTC/USDT" : m === "US_STOCK" ? "SPY" : "000300.SH");
                        setChartSymbol(firstSym);
                      }}
                    >
                      {m}
                    </button>
                  ))}
                </div>

                <select
                  value={chartSymbol}
                  onChange={(e) => setChartSymbol(e.target.value)}
                  style={{
                    background: "#090d16",
                    border: "1px solid #25324a",
                    color: "#f8fafc",
                    padding: "5px 10px",
                    borderRadius: 6,
                    fontSize: 13,
                  }}
                >
                  {(universe?.[chartMarket]?.symbols || [chartSymbol]).map((s) => (
                    <option key={s} value={s}>
                      {s}
                    </option>
                  ))}
                </select>
              </div>

              <div style={{ display: "flex", gap: 10, fontSize: 12, flexWrap: "wrap" }}>
                <label style={{ display: "flex", alignItems: "center", gap: 4, cursor: "pointer" }}>
                  <input type="checkbox" checked={showMA} onChange={(e) => setShowMA(e.target.checked)} /> MA20/60
                </label>
                <label style={{ display: "flex", alignItems: "center", gap: 4, cursor: "pointer" }}>
                  <input type="checkbox" checked={showKAMA} onChange={(e) => setShowKAMA(e.target.checked)} /> Kaufman KAMA
                </label>
                <label style={{ display: "flex", alignItems: "center", gap: 4, cursor: "pointer" }}>
                  <input type="checkbox" checked={showVegas} onChange={(e) => setShowVegas(e.target.checked)} /> Vegas (144/169)
                </label>
                <label style={{ display: "flex", alignItems: "center", gap: 4, cursor: "pointer" }}>
                  <input type="checkbox" checked={showMarkers} onChange={(e) => setShowMarkers(e.target.checked)} /> 买卖点标注
                </label>
              </div>
            </div>

            {chartData ? (
              <>
                <KlineChart
                  data={chartData}
                  showMA={showMA}
                  showKAMA={showKAMA}
                  showVegas={showVegas}
                  showMarkers={showMarkers}
                />
                <div style={{ display: "flex", gap: 20, marginTop: 12, fontSize: 12, color: "#94a3b8", flexWrap: "wrap" }}>
                  <span>路由策略：{chartData.routed_strategies.join(" + ")}</span>
                  <span>
                    最新 Kaufman ER：
                    <strong style={{ color: "#38bdf8" }}>
                      {chartData.indicators[chartData.indicators.length - 1]?.er?.toFixed(3) ?? "-"}
                    </strong>
                  </span>
                  <span>
                    最新 ATR(14)：
                    <strong style={{ color: "#f59e0b" }}>
                      {chartData.indicators[chartData.indicators.length - 1]?.atr?.toFixed(4) ?? "-"}
                    </strong>
                  </span>
                  <span>历史信号标注数：{chartData.markers.length} 个</span>
                </div>
              </>
            ) : (
              <div className="empty-state">正在加载 K 线与指标数据...</div>
            )}
          </section>
        )}

        {/* ================= TAB 3: MANUAL LEDGER & POSITION RISK LIFECYCLE ================= */}
        {tab === "positions" && dashboard && (
          <>
            <section className="card">
              <div className="card-header">
                <div className="card-title">人工确认下单录单面板（受底层风控宪法实时校验）</div>
                <div className="card-subtitle">A股严禁做空且限1x · 美股/BTC 最高5x · 强制初始止损</div>
              </div>
              <form className="form-grid" onSubmit={handleOpenManualPosition}>
                <div className="field">
                  <label>市场</label>
                  <select
                    value={form.market}
                    onChange={(e) => {
                      const m = e.target.value as Market;
                      setForm({
                        ...form,
                        market: m,
                        symbol: universe?.[m]?.symbols[1] || universe?.[m]?.symbols[0] || "",
                        direction: m === "A_SHARE" ? "LONG" : form.direction,
                        leverage: m === "A_SHARE" ? "1" : form.leverage,
                      });
                    }}
                  >
                    <option value="A_SHARE">A_SHARE</option>
                    <option value="US_STOCK">US_STOCK</option>
                    <option value="BTC">BTC</option>
                  </select>
                </div>
                <div className="field">
                  <label>标的</label>
                  <input value={form.symbol} onChange={(e) => setForm({ ...form, symbol: e.target.value })} required />
                </div>
                <div className="field">
                  <label>方向</label>
                  <select value={form.direction} onChange={(e) => setForm({ ...form, direction: e.target.value as Direction })}>
                    <option value="LONG">LONG 做多</option>
                    <option value="SHORT" disabled={form.market === "A_SHARE"}>
                      SHORT 做空
                    </option>
                  </select>
                </div>
                <div className="field">
                  <label>评级</label>
                  <select
                    value={form.conviction_tier}
                    onChange={(e) => setForm({ ...form, conviction_tier: e.target.value as ConvictionTier })}
                  >
                    <option value="HIGH">HIGH (A级·可浮盈加码)</option>
                    <option value="MEDIUM">MEDIUM (B级·单仓位)</option>
                  </select>
                </div>
                <div className="field">
                  <label>成交价</label>
                  <input type="number" step="any" value={form.entry_price} onChange={(e) => setForm({ ...form, entry_price: e.target.value })} required />
                </div>
                <div className="field">
                  <label>数量</label>
                  <input type="number" step="any" value={form.quantity} onChange={(e) => setForm({ ...form, quantity: e.target.value })} required />
                </div>
                <div className="field">
                  <label>初始硬止损价</label>
                  <input type="number" step="any" value={form.stop_price} onChange={(e) => setForm({ ...form, stop_price: e.target.value })} required />
                </div>
                <div className="field">
                  <label>杠杆 (1~5x)</label>
                  <input
                    type="number"
                    step="0.1"
                    min="1"
                    max={form.market === "A_SHARE" ? "1" : "5"}
                    value={form.leverage}
                    onChange={(e) => setForm({ ...form, leverage: e.target.value })}
                    required
                  />
                </div>
                <div className="field">
                  <button className="btn btn-primary" type="submit" style={{ justifyContent: "center" }}>
                    录入持仓
                  </button>
                </div>
              </form>
            </section>

            <section className="card">
              <div className="card-header">
                <div className="card-title">
                  <ShieldAlert size={16} color="#f59e0b" /> 在途持仓与动态止损/保本/加码实时监控 ({dashboard.position_monitors.length})
                </div>
              </div>
              {dashboard.position_monitors.length === 0 ? (
                <div className="empty-state">当前空仓 —— 可在上方表单或「总览与信号」页一键录单。</div>
              ) : (
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>标的 / 阶段</th>
                        <th>方向 / 评级</th>
                        <th>均价 → 最新价</th>
                        <th>数量 / 杠杆</th>
                        <th>浮盈亏 (R / ATR)</th>
                        <th>当前止损 / 建议跟踪</th>
                        <th>强平参考 / 持仓天</th>
                        <th>风控状态</th>
                        <th>纪律操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {dashboard.position_monitors.map((p) => (
                        <tr key={p.position_id}>
                          <td>
                            <strong>{p.symbol}</strong>
                            <div style={{ fontSize: 11, color: "#94a3b8" }}>
                              {p.market} · {p.stage} (加仓{p.adds_count}次)
                            </div>
                          </td>
                          <td>
                            <span className={`badge ${p.direction === "LONG" ? "badge-long" : "badge-short"}`}>{p.direction}</span>{" "}
                            <span className={`badge ${p.conviction_tier === "HIGH" ? "badge-high" : "badge-medium"}`}>
                              {p.conviction_tier}
                            </span>
                          </td>
                          <td>
                            {p.avg_entry_price} → <strong>{p.mark_price}</strong>
                          </td>
                          <td>
                            {p.quantity} ({p.leverage.toFixed(2)}x)
                          </td>
                          <td className={p.unrealized_pnl >= 0 ? "pos" : "neg"}>
                            {p.unrealized_pnl >= 0 ? "+" : ""}
                            {p.unrealized_pnl} ({p.unrealized_r >= 0 ? "+" : ""}
                            {p.unrealized_r}R / {p.unrealized_atr}ATR)
                          </td>
                          <td>
                            <span className="warn">{p.current_stop_price}</span> / {p.suggested_trailing_stop}
                          </td>
                          <td>
                            {p.liquidation_price ?? "无强平"} · {p.days_held}d
                          </td>
                          <td>
                            {p.status_flags.length === 0 ? (
                              <span className="badge badge-neutral">正常持有</span>
                            ) : (
                              p.status_flags.map((f) => (
                                <span
                                  key={f}
                                  className={`badge ${f === "STOP_BREACH" ? "badge-critical" : "badge-warn"}`}
                                  style={{ marginRight: 4 }}
                                >
                                  {f}
                                </span>
                              ))
                            )}
                          </td>
                          <td style={{ display: "flex", gap: 5 }}>
                            <button className="btn btn-sm" onClick={() => handleBreakevenOrStop(p, true)}>
                              推保本
                            </button>
                            <button className="btn btn-sm" onClick={() => handleBreakevenOrStop(p, false)}>
                              改止损
                            </button>
                            {p.conviction_tier === "HIGH" && (
                              <button className="btn btn-sm btn-success" onClick={() => handlePyramidAdd(p)}>
                                浮盈加码
                              </button>
                            )}
                            <button className="btn btn-sm" onClick={() => handleClosePosition(p, 0.4)}>
                              止盈40%
                            </button>
                            <button className="btn btn-sm btn-danger" onClick={() => handleClosePosition(p, 1.0)}>
                              平仓
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            <section className="card">
              <div className="card-header">
                <div className="card-title">历史已平仓手工账本 ({closedPositions.length})</div>
              </div>
              {closedPositions.length === 0 ? (
                <div className="empty-state">暂无已平仓记录</div>
              ) : (
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>标的</th>
                        <th>方向 / 评级</th>
                        <th>开仓价 → 平仓价</th>
                        <th>杠杆 / 加码</th>
                        <th>实现盈亏</th>
                        <th>平仓原因</th>
                      </tr>
                    </thead>
                    <tbody>
                      {closedPositions.map((c) => (
                        <tr key={c.position_id}>
                          <td>
                            <strong>{c.symbol}</strong> ({c.market})
                          </td>
                          <td>
                            {c.direction} · {c.conviction_tier}
                          </td>
                          <td>
                            {c.avg_entry_price} → {c.exit_price}
                          </td>
                          <td>
                            {Number(c.leverage).toFixed(2)}x · {c.adds_count}次
                          </td>
                          <td className={c.realized_pnl >= 0 ? "pos" : "neg"}>
                            {c.realized_pnl >= 0 ? "+" : ""}
                            {Number(c.realized_pnl).toFixed(2)}
                          </td>
                          <td>{c.exit_reason}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          </>
        )}

        {/* ================= TAB 4: BACKTEST & KAUFMAN ABLATION LAB ================= */}
        {tab === "research" && (
          <>
            <section className="card">
              <div className="card-header">
                <div>
                  <div className="card-title">Kaufman 科学回测与「先加法、后减法」消融实验室</div>
                  <div className="card-subtitle">
                    基于本地缓存三市场真实历史数据运行：单策略榜单 + 三档评分校验 + 10组消融实验 + Walk-Forward 样本外验证
                  </div>
                </div>
                <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                  <input
                    type="date"
                    value={resStart}
                    onChange={(e) => setResStart(e.target.value)}
                    style={{ background: "#090d16", border: "1px solid #25324a", color: "#f8fafc", padding: "5px 8px", borderRadius: 6 }}
                  />
                  <span>至</span>
                  <input
                    type="date"
                    value={resEnd}
                    onChange={(e) => setResEnd(e.target.value)}
                    style={{ background: "#090d16", border: "1px solid #25324a", color: "#f8fafc", padding: "5px 8px", borderRadius: 6 }}
                  />
                  <button className="btn btn-primary" disabled={researchLoading} onClick={handleRunResearch}>
                    {researchLoading ? "回测运行中..." : "重跑全套研究"}
                  </button>
                </div>
              </div>

              {research ? (
                <>
                  <div className="grid-4" style={{ marginBottom: 16 }}>
                    <div className="card" style={{ background: "#0b1120" }}>
                      <div className="kpi-label">全局总收益 / CAGR</div>
                      <div className="kpi-value pos">+{research.global_summary.total_return_pct}%</div>
                      <div className="kpi-sub">年化 {research.global_summary.cagr_pct}%</div>
                    </div>
                    <div className="card" style={{ background: "#0b1120" }}>
                      <div className="kpi-label">全局最大回撤 / Calmar</div>
                      <div className="kpi-value warn">{research.global_summary.max_drawdown_pct}%</div>
                      <div className="kpi-sub">
                        夏普 {research.global_summary.sharpe_ratio} · Calmar {research.global_summary.calmar_ratio}
                      </div>
                    </div>
                    <div className="card" style={{ background: "#0b1120" }}>
                      <div className="kpi-label">胜率 / 盈亏比 PF / 期望</div>
                      <div className="kpi-value info">{research.global_summary.win_rate_pct}%</div>
                      <div className="kpi-sub">
                        PF {research.global_summary.profit_factor} · 期望 +{research.global_summary.expectancy_r}R ({research.global_summary.trade_count}笔)
                      </div>
                    </div>
                    <div className="card" style={{ background: "#0b1120" }}>
                      <div className="kpi-label">安全金库锁利 / 累计交易磨损</div>
                      <div className="kpi-value warn">¥ {Number(research.global_summary.vault_locked).toLocaleString()}</div>
                      <div className="kpi-sub">
                        期末总财富 ¥{Number(research.global_summary.final_total_wealth).toLocaleString()} · 磨损{" "}
                        {research.global_summary.wear_pct_of_initial ?? 0}%
                      </div>
                    </div>
                  </div>
                  <EquityChart data={research.global_equity_curve} />
                </>
              ) : (
                <div className="empty-state">{researchLoading ? "正在运行全套三市场回测与消融研究（约 25 秒）..." : "点击重跑研究"}</div>
              )}
            </section>

            {research && (
              <>
                <div className="grid-2">
                  <section className="card">
                    <div className="card-header">
                      <div className="card-title">单策略榜单 vs 分市场路由组合</div>
                    </div>
                    <div className="table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>策略组合</th>
                            <th>总收益%</th>
                            <th>最大回撤%</th>
                            <th>夏普</th>
                            <th>PF</th>
                            <th>期望R</th>
                            <th>A股%</th>
                            <th>美股%</th>
                            <th>BTC%</th>
                          </tr>
                        </thead>
                        <tbody>
                          {research.strategy_leaderboard.map((r) => (
                            <tr key={r.strategy}>
                              <td>
                                <strong>{r.strategy}</strong>
                              </td>
                              <td className={r.global_return_pct >= 0 ? "pos" : "neg"}>{r.global_return_pct}%</td>
                              <td className="warn">{r.max_dd_pct}%</td>
                              <td>{r.sharpe}</td>
                              <td>{r.profit_factor}</td>
                              <td>{r.expectancy_r}</td>
                              <td>{r["A_SHARE_ret%"]}%</td>
                              <td>{r["US_STOCK_ret%"]}%</td>
                              <td>{r["BTC_ret%"]}%</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </section>

                  <section className="card">
                    <div className="card-header">
                      <div className="card-title">三档确定性评分有效性校验（低 / 中 / 高）</div>
                    </div>
                    <div className="table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>范围</th>
                            <th>评级</th>
                            <th>笔数</th>
                            <th>胜率%</th>
                            <th>平均R</th>
                            <th>盈亏比 PF</th>
                            <th>净盈亏</th>
                          </tr>
                        </thead>
                        <tbody>
                          {research.tier_validation
                            .filter((t) => t.count > 0)
                            .map((t, idx) => (
                              <tr key={idx}>
                                <td>{t.scope}</td>
                                <td>
                                  <span className={`badge ${t.tier === "HIGH" ? "badge-high" : "badge-medium"}`}>{t.tier}</span>
                                </td>
                                <td>{t.count}</td>
                                <td>{t.win_rate_pct}%</td>
                                <td className={t.avg_r >= 0 ? "pos" : "neg"}>{t.avg_r}R</td>
                                <td>{t.profit_factor}</td>
                                <td className={t.net_pnl >= 0 ? "pos" : "neg"}>{t.net_pnl}</td>
                              </tr>
                            ))}
                        </tbody>
                      </table>
                    </div>
                  </section>
                </div>

                <div className="grid-2">
                  <section className="card">
                    <div className="card-header">
                      <div className="card-title">逐模块消融实验（Kaufman 科学“做减法”铁证）</div>
                    </div>
                    <div className="table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>消融实验</th>
                            <th>总收益%</th>
                            <th>最大回撤%</th>
                            <th>夏普</th>
                            <th>Calmar</th>
                            <th>交易数</th>
                            <th>PF</th>
                          </tr>
                        </thead>
                        <tbody>
                          {research.ablation_table.map((a) => (
                            <tr key={a.experiment}>
                              <td>
                                <strong>{a.experiment}</strong>
                              </td>
                              <td className={a.return_pct >= 0 ? "pos" : "neg"}>{a.return_pct}%</td>
                              <td className="warn">{a.max_dd_pct}%</td>
                              <td>{a.sharpe}</td>
                              <td>{a.calmar}</td>
                              <td>{a.trades}</td>
                              <td>{a.profit_factor}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </section>

                  <section className="card">
                    <div className="card-header">
                      <div className="card-title">Walk-Forward 样本外滚动验证 & 经典复盘快照</div>
                    </div>
                    <div className="table-wrap" style={{ marginBottom: 16 }}>
                      <table>
                        <thead>
                          <tr>
                            <th>样本外分段</th>
                            <th>起止区间</th>
                            <th>OOS收益%</th>
                            <th>OOS最大回撤%</th>
                            <th>交易笔数</th>
                            <th>胜率%</th>
                          </tr>
                        </thead>
                        <tbody>
                          {research.walk_forward.map((w) => (
                            <tr key={w.fold}>
                              <td>
                                <strong>{w.fold}</strong>
                              </td>
                              <td>
                                {w.start} ~ {w.end}
                              </td>
                              <td className={w.oos_return_pct >= 0 ? "pos" : "neg"}>{w.oos_return_pct}%</td>
                              <td className="warn">{w.oos_max_dd_pct}%</td>
                              <td>{w.oos_trades}</td>
                              <td>{w.oos_win_rate_pct}%</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>

                    <div className="card-subtitle" style={{ marginBottom: 8 }}>
                      典型大盈亏复盘快照（比特皇复盘心法 · Top 8）
                    </div>
                    <div className="table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>标的</th>
                            <th>策略 / 评级</th>
                            <th>R 倍数</th>
                            <th>净盈亏</th>
                            <th>退出原因</th>
                          </tr>
                        </thead>
                        <tbody>
                          {research.reviews.slice(0, 8).map((rv) => (
                            <tr key={rv.trade_id}>
                              <td>
                                <strong>{rv.symbol}</strong> ({rv.market})
                              </td>
                              <td>
                                {rv.strategy_name} · {rv.conviction_tier}
                              </td>
                              <td className={rv.r_multiple >= 0 ? "pos" : "neg"}>{rv.r_multiple}R</td>
                              <td className={rv.net_pnl >= 0 ? "pos" : "neg"}>{rv.net_pnl}</td>
                              <td>{rv.exit_reason}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </section>
                </div>
              </>
            )}
          </>
        )}

        {/* ================= TAB 5: ALERTS & WECHAT NOTIFICATION SETTINGS ================= */}
        {tab === "alerts" && dashboard && (
          <div className="grid-2">
            <section className="card">
              <div className="card-header">
                <div className="card-title">微信专属推送配置（三选一即可在手机微信秒收）</div>
                <div className="card-subtitle">仅在触发有效建仓、浮盈加码、止损、保本、加速见顶或政策极性突变时精准推送，其余时间静默</div>
              </div>
              <form style={{ display: "flex", flexDirection: "column", gap: 12 }} onSubmit={handleSaveWebhooks}>
                <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13 }}>
                  <input
                    type="checkbox"
                    checked={webhooks.enabled}
                    onChange={(e) => setWebhooks({ ...webhooks, enabled: e.target.checked })}
                  />
                  启用后台定时扫描自动微信推送
                </label>

                <div className="field">
                  <label>方式一 · 企业微信群机器人 Webhook URL（推荐：绑定「微信插件」可在个人微信直收，零第三方）</label>
                  <input
                    placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..."
                    value={webhooks.wecom_url}
                    onChange={(e) => setWebhooks({ ...webhooks, wecom_url: e.target.value })}
                  />
                </div>
                <div className="field">
                  <label>方式二 · 个人微信直推：Server酱 Turbo SendKey（免装企业微信，直接弹个人微信消息）</label>
                  <input
                    type="password"
                    placeholder="SCT..."
                    value={webhooks.serverchan_key}
                    onChange={(e) => setWebhooks({ ...webhooks, serverchan_key: e.target.value })}
                  />
                </div>
                <div className="field">
                  <label>方式三 · 个人微信直推：PushPlus Token（微信公众号直推，选填）</label>
                  <input
                    type="password"
                    placeholder="输入 PushPlus Token..."
                    value={webhooks.pushplus_token}
                    onChange={(e) => setWebhooks({ ...webhooks, pushplus_token: e.target.value })}
                  />
                </div>
                <div className="field">
                  <label>后台自动定时扫描间隔（分钟）</label>
                  <input
                    type="number"
                    min={5}
                    max={1440}
                    value={webhooks.scan_interval_minutes}
                    onChange={(e) => setWebhooks({ ...webhooks, scan_interval_minutes: Number(e.target.value) })}
                  />
                </div>
                <div style={{ display: "flex", gap: 10 }}>
                  <button className="btn btn-primary" type="submit">
                    保存微信推送配置
                  </button>
                  <button className="btn" type="button" onClick={handleTestWebhooks}>
                    发送微信测试消息
                  </button>
                </div>
              </form>
            </section>

            <section className="card">
              <div className="card-header">
                <div className="card-title">实时预警记录 ({dashboard.alerts.length})</div>
              </div>
              {dashboard.alerts.length === 0 ? (
                <div className="empty-state">暂无历史预警记录。点击右上角「立即扫描」或录单后触发风控预警将自动归档于此。</div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", gap: 10, maxHeight: 540, overflowY: "auto" }}>
                  {dashboard.alerts.map((al) => (
                    <div
                      key={al.alert_id}
                      style={{
                        padding: 12,
                        borderRadius: 8,
                        background: "#0b1120",
                        border: "1px solid #25324a",
                        opacity: al.acknowledged ? 0.6 : 1,
                      }}
                    >
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 6 }}>
                        <strong style={{ fontSize: 13 }}>{al.title}</strong>
                        <span className={`badge ${al.severity === "CRITICAL" ? "badge-critical" : al.severity === "HIGH" ? "badge-high" : "badge-accent"}`}>
                          {al.severity}
                        </span>
                      </div>
                      <div style={{ fontSize: 12, color: "#cbd5e1", whiteSpace: "pre-line", marginBottom: 8 }}>{al.message}</div>
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: 11, color: "#94a3b8" }}>
                        <span>
                          {al.created_at} · 已推: {al.delivered_channels.length ? al.delivered_channels.join(", ") : "仅看板"}
                        </span>
                        {!al.acknowledged && (
                          <button
                            className="btn btn-sm"
                            onClick={async () => {
                              await api.ackAlert(al.alert_id);
                              await loadCore(false);
                            }}
                          >
                            标记已读
                          </button>
                        )}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </section>
          </div>
        )}
      </main>

      {toast && <div className={`toast ${toast.error ? "error" : ""}`}>{toast.text}</div>}
    </div>
  );
}

export default App;
