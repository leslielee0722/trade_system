import { useEffect, useState } from "react";
import {
  Activity,
  Bell,
  BookOpen,
  CandlestickChart,
  ExternalLink,
  FlaskConical,
  Link2,
  LogOut,
  Newspaper,
  RefreshCw,
  ShieldAlert,
  TrendingUp,
  Vault,
  Wallet,
  Zap,
} from "lucide-react";
import {
  api,
  type AssetSpecItem,
  type ChartPayload,
  type ConvictionTier,
  type DailyDigestResponse,
  type DashboardPayload,
  type DataQualityAuditPayload,
  type Direction,
  type EntrySignal,
  type KillSwitchState,
  type Market,
  type OKXAutoConfig,
  type OKXAutoPayload,
  type OKXAutoRunResult,
  type OKXConfigSummary,
  type OKXSyncPayload,
  type OMSOrderItem,
  type PolicyIntelPayload,
  type PolicyStance,
  type PositionMonitor,
  type ReconcileReport,
  type ResearchPayload,
  type SystemLogicPayload,
  type WebhookConfig,
} from "./api";
import { KlineChart } from "./components/KlineChart";
import { EquityChart } from "./components/EquityChart";

type TabId = "overview" | "trade" | "chart" | "okx" | "policy" | "research" | "system";

const MARKET_LABEL: Record<Market, string> = {
  A_SHARE: "A股 (CNY · 1D · 1x多)",
  US_STOCK: "美股 (USD · 1D · 多头 · 最高5x)",
  BTC: "BTC (USDT · 4H · 多空 · 最高10x)",
};

export function App() {
  const [tab, setTab] = useState<TabId>("overview");
  const [orderFormMode, setOrderFormMode] = useState<"okx" | "manual">("okx");
  const [historySubTab, setHistorySubTab] = useState<"oms" | "closed">("oms");
  const [systemSubTab, setSystemSubTab] = useState<"alerts" | "logic">("alerts");
  const [okxLivePrice, setOkxLivePrice] = useState<{ inst_id: string; last: number } | null>(null);
  const [authState, setAuthState] = useState<{ checked: boolean; auth_enabled: boolean; authenticated: boolean; username: string | null }>({
    checked: false,
    auth_enabled: false,
    authenticated: false,
    username: null,
  });
  const [dashboard, setDashboard] = useState<DashboardPayload | null>(null);
  const [universe, setUniverse] = useState<Record<Market, { symbols: string[]; routed_strategies: string[] }> | null>(null);
  const [closedPositions, setClosedPositions] = useState<any[]>([]);
  const [research, setResearch] = useState<ResearchPayload | null>(null);
  const [systemLogic, setSystemLogic] = useState<SystemLogicPayload | null>(null);
  const [killSwitch, setKillSwitch] = useState<KillSwitchState>({ active: false, reason: "", updated_at: null });
  const [assetMaster, setAssetMaster] = useState<AssetSpecItem[]>([]);
  const [dataQuality, setDataQuality] = useState<DataQualityAuditPayload | null>(null);
  const [dqLoading, setDqLoading] = useState(false);
  const [omsOrders, setOmsOrders] = useState<OMSOrderItem[]>([]);
  const [reconcileReport, setReconcileReport] = useState<ReconcileReport | null>(null);
  const [reconcileBusy, setReconcileBusy] = useState(false);
  const [digestPreview, setDigestPreview] = useState<DailyDigestResponse | null>(null);
  const [digestBusy, setDigestBusy] = useState(false);
  const [policyIntel, setPolicyIntel] = useState<PolicyIntelPayload | null>(null);
  const [policyLoading, setPolicyLoading] = useState(false);
  const [policyMarketFilter, setPolicyMarketFilter] = useState<string>("ALL");
  const [policyPolarityFilter, setPolicyPolarityFilter] = useState<string>("ALL");
  const [okxCfg, setOkxCfg] = useState<OKXConfigSummary | null>(null);
  const [okxForm, setOkxForm] = useState({
    api_key: "",
    api_secret: "",
    passphrase: "",
    simulated: true,
    proxy_url: "",
    td_mode: "cross" as "cross" | "isolated",
  });
  const [okxSync, setOkxSync] = useState<OKXSyncPayload | null>(null);
  const [okxAuto, setOkxAuto] = useState<OKXAutoPayload | null>(null);
  const [okxAutoForm, setOkxAutoForm] = useState<Omit<OKXAutoConfig, "last_run_at" | "last_summary">>({
    enabled: false,
    min_tier: "MEDIUM",
    max_positions: 4,
    max_daily_orders: 4,
    max_leverage: 10,
    risk_per_trade_pct: 0.008,
    auto_pyramiding: true,
    allowed_markets: ["BTC", "US_STOCK"],
  });
  const [okxMaxLevInput, setOkxMaxLevInput] = useState("10");
  const [okxRiskPctInput, setOkxRiskPctInput] = useState("0.8");
  const [okxAutoResult, setOkxAutoResult] = useState<OKXAutoRunResult | null>(null);
  const [okxBusy, setOkxBusy] = useState(false);
  const [okxOrder, setOkxOrder] = useState({
    market: "BTC" as Market,
    symbol: "BTC/USDT",
    inst_id: "BTC-USDT-SWAP",
    inst_type: "SWAP",
    direction: "LONG" as Direction,
    size: "0.01",
    stop_loss_price: "",
    take_profit_price: "",
    leverage: "2",
    order_type: "market",
    limit_price: "",
  });
  const [loading, setLoading] = useState(false);
  const [researchLoading, setResearchLoading] = useState(false);
  const [toast, setToast] = useState<{ text: string; error?: boolean } | null>(null);

  // Chart state
  const [chartMarket, setChartMarket] = useState<Market>("BTC");
  const [chartSymbol, setChartSymbol] = useState<string>("BTC/USDT");
  const [chartData, setChartData] = useState<ChartPayload | null>(null);
  const [showMA, setShowMA] = useState(true);
  const [showKAMA, setShowKAMA] = useState(false);
  const [showVegas, setShowVegas] = useState(false);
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

  // Research date range & Framework v1.0 variant toggles
  const [resStart, setResStart] = useState("2021-01-01");
  const [resEnd, setResEnd] = useState("2026-12-01");
  const [resExitMode, setResExitMode] = useState<"FIXED_2R" | "MA20_TRAILING">("MA20_TRAILING");
  const [resModuleB, setResModuleB] = useState(true);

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
      if (dash.kill_switch) setKillSwitch(dash.kill_switch);
      if (dash.last_reconcile) setReconcileReport(dash.last_reconcile);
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

  const loadOKXTicker = async (instId: string) => {
    const clean = instId.trim().toUpperCase();
    if (!clean) return;
    try {
      const tk = await api.getOKXTicker(clean);
      setOkxLivePrice(tk);
    } catch {
      // keep previous ticker or silent fail if custom/offline instId
    }
  };

  const loadOKXConfig = async (autoSync = true) => {
    try {
      const [cfg, autoData, orders, rec] = await Promise.all([
        api.getOKXConfig(),
        api.getOKXAuto(),
        api.listOMSOrders(30),
        api.getLastReconcile(),
      ]);
      setOkxCfg(cfg);
      setOkxForm((prev) => ({
        ...prev,
        simulated: cfg.simulated,
        proxy_url: cfg.proxy_url,
        td_mode: cfg.td_mode,
      }));
      setOkxAuto(autoData);
      setOmsOrders(orders);
      setReconcileReport(rec);
      const loadedMaxLev = Math.min(10, Math.max(1, autoData.config.max_leverage));
      const loadedRiskPct = Math.min(0.025, Math.max(0.001, autoData.config.risk_per_trade_pct));
      setOkxAutoForm({
        enabled: autoData.config.enabled,
        min_tier: autoData.config.min_tier,
        max_positions: autoData.config.max_positions,
        max_daily_orders: autoData.config.max_daily_orders,
        max_leverage: loadedMaxLev,
        risk_per_trade_pct: loadedRiskPct,
        auto_pyramiding: autoData.config.auto_pyramiding,
        allowed_markets: autoData.config.allowed_markets,
      });
      setOkxMaxLevInput(String(loadedMaxLev));
      setOkxRiskPctInput(String(Number((loadedRiskPct * 100).toFixed(2))));
      if (autoSync && cfg.configured) {
        api
          .syncOKX()
          .then((syncData) => setOkxSync(syncData))
          .catch(() => {
            // silent background sync
          });
      }
    } catch (e: any) {
      showToast(`读取 OKX 配置失败: ${e.message}`, true);
    }
  };

  const loadSystemLogic = async () => {
    setDqLoading(true);
    try {
      const [logicData, assetData, dqData] = await Promise.all([
        api.getSystemLogic(),
        api.getAssetMaster(),
        api.getDataQuality(),
      ]);
      setSystemLogic(logicData);
      setAssetMaster(assetData.assets);
      setDataQuality(dqData);
    } catch (e: any) {
      showToast(`加载系统逻辑/数据健康失败: ${e.message}`, true);
    } finally {
      setDqLoading(false);
    }
  };

  const handleToggleKillSwitch = async () => {
    if (!killSwitch.active) {
      const reason = window.prompt("触发【全局紧急停机开关】将立即阻断所有新开仓与自动交易！请输入停机原因：", "人工紧急避险");
      if (reason === null) return;
      try {
        const res = await api.setKillSwitch(true, reason || "人工紧急避险");
        setKillSwitch(res);
        await loadCore(false);
        showToast("全局紧急停机开关已激活：所有新开仓与自动交易已拦截", true);
      } catch (e: any) {
        showToast(e.message, true);
      }
    } else {
      if (!window.confirm("确认解除【全局紧急停机开关】并恢复正常下单通道？")) return;
      try {
        const res = await api.setKillSwitch(false, "人工确认恢复");
        setKillSwitch(res);
        await loadCore(false);
        showToast("全局紧急停机开关已解除，系统恢复正常运行");
      } catch (e: any) {
        showToast(e.message, true);
      }
    }
  };

  const handleRefreshDataQuality = async () => {
    setDqLoading(true);
    try {
      const dq = await api.getDataQuality();
      setDataQuality(dq);
      showToast(`数据质量巡检完成：${dq.overall_status}（健康 ${dq.healthy_count}/${dq.total_symbols}）`);
    } catch (e: any) {
      showToast(e.message, true);
    } finally {
      setDqLoading(false);
    }
  };

  const handleRunReconcile = async () => {
    setReconcileBusy(true);
    try {
      const [rec, orders] = await Promise.all([api.runReconcile(), api.listOMSOrders(30)]);
      setReconcileReport(rec);
      setOmsOrders(orders);
      showToast(rec.summary, rec.status === "MISMATCH");
    } catch (e: any) {
      showToast(e.message, true);
    } finally {
      setReconcileBusy(false);
    }
  };

  const handleSendDigest = async () => {
    setDigestBusy(true);
    try {
      const res = await api.sendDailyDigest(true);
      setDigestPreview(res);
      await loadCore(false);
      showToast(
        res.delivered_channels.length > 0
          ? `每日复盘日报已推送至微信 (${res.delivered_channels.join(", ")})`
          : "每日复盘日报已生成并归档（未配置微信渠道，可在下方预览）"
      );
    } catch (e: any) {
      showToast(e.message, true);
    } finally {
      setDigestBusy(false);
    }
  };

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const st = await api.getAuthStatus();
        if (!active) return;
        if (st.auth_enabled && !st.authenticated) {
          window.location.replace("/login");
          return;
        }
        setAuthState({ checked: true, ...st });
        await loadCore(false);
      } catch {
        window.location.replace("/login");
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  const handleLogout = async () => {
    try {
      await api.logout();
    } finally {
      window.location.replace("/login");
    }
  };

  useEffect(() => {
    if (tab === "chart") loadChart(chartMarket, chartSymbol);
    if (tab === "research") loadResearch();
    if (tab === "policy" && !policyIntel) loadPolicyIntel(false);
    if ((tab === "trade" || tab === "okx") && !okxCfg) loadOKXConfig(true);
    if (tab === "trade" && okxCfg?.configured && !okxSync) {
      api.syncOKX().then(setOkxSync).catch(() => {});
    }
    if (tab === "system" && systemSubTab === "logic" && !systemLogic) loadSystemLogic();
  }, [tab, chartMarket, chartSymbol, systemSubTab]);

  useEffect(() => {
    if (tab === "trade" && orderFormMode === "okx") {
      loadOKXTicker(okxOrder.inst_id);
    }
  }, [tab, orderFormMode, okxOrder.inst_id]);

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
    setOrderFormMode("manual");
    setTab("trade");
    showToast(`已从 ${sig.symbol} 信号预填手工录单表单，请核对后提交`);
  };

  const prefillOKXFromSignal = (sig: EntrySignal) => {
    const inst = sig.market === "BTC" ? "BTC-USDT-SWAP" : `${sig.symbol}-USDT-SWAP`;
    setOkxOrder({
      market: sig.market,
      symbol: sig.symbol,
      inst_id: inst,
      inst_type: "SWAP",
      direction: sig.direction,
      size: String(sig.suggested_qty || 0.01),
      stop_loss_price: String(sig.stop_price),
      take_profit_price: sig.target_price ? String(sig.target_price) : "",
      leverage: String(Math.min(10, sig.suggested_leverage || 1)),
      order_type: "market",
      limit_price: "",
    });
    setOrderFormMode("okx");
    setTab("trade");
    showToast(`已从 ${sig.symbol} 信号预填 OKX 下单表单，请核对止损后下单`);
  };

  const handleSaveOKXAuto = async (e: React.FormEvent) => {
    e.preventDefault();
    const parsedLev = Number(okxMaxLevInput);
    const parsedRiskPct = Number(okxRiskPctInput);
    if (!Number.isFinite(parsedLev) || parsedLev < 1 || parsedLev > 10) {
      showToast("自动最大杠杆需在 1 ~ 10 倍之间", true);
      return;
    }
    if (!Number.isFinite(parsedRiskPct) || parsedRiskPct < 0.1 || parsedRiskPct > 2.5) {
      showToast("首仓风险预算需在 0.1% ~ 2.5% 之间（推荐默认 0.80%）", true);
      return;
    }
    const payload = {
      ...okxAutoForm,
      max_leverage: Number(parsedLev.toFixed(2)),
      risk_per_trade_pct: Number((parsedRiskPct / 100).toFixed(4)),
    };
    setOkxBusy(true);
    try {
      const saved = await api.saveOKXAuto(payload);
      setOkxAuto((prev) => ({ ...saved, recent_logs: prev?.recent_logs || [] }));
      setOkxAutoForm((prev) => ({
        ...prev,
        max_leverage: saved.config.max_leverage,
        risk_per_trade_pct: saved.config.risk_per_trade_pct,
      }));
      setOkxMaxLevInput(String(saved.config.max_leverage));
      setOkxRiskPctInput(String(Number((saved.config.risk_per_trade_pct * 100).toFixed(2))));
      showToast(
        saved.config.enabled
          ? `OKX 虚拟盘自动交易已保存并开启（上限 ${saved.config.max_leverage}x · 首仓风险 ${(saved.config.risk_per_trade_pct * 100).toFixed(2)}%）`
          : `OKX 虚拟盘自动交易配置已保存（当前暂停 · 上限 ${saved.config.max_leverage}x）`
      );
    } catch (err: any) {
      showToast(err.message, true);
    } finally {
      setOkxBusy(false);
    }
  };

  const handleRunOKXAuto = async () => {
    setOkxBusy(true);
    try {
      const res = await api.runOKXAuto(false);
      setOkxAutoResult(res);
      const [latestAuto, latestOrders] = await Promise.all([api.getOKXAuto(), api.listOMSOrders(30)]);
      setOkxAuto(latestAuto);
      setOmsOrders(latestOrders);
      await loadCore(false);
      showToast(res.message, res.status !== "EXECUTED_OK");
    } catch (err: any) {
      showToast(err.message, true);
    } finally {
      setOkxBusy(false);
    }
  };

  const handleSaveOKX = async (e: React.FormEvent) => {
    e.preventDefault();
    setOkxBusy(true);
    try {
      const saved = await api.saveOKXConfig(okxForm);
      setOkxCfg(saved);
      setOkxForm((prev) => ({ ...prev, api_key: "", api_secret: "", passphrase: "" }));
      const latestAuto = await api.getOKXAuto();
      setOkxAuto(latestAuto);
      setOkxAutoForm((prev) => ({ ...prev, enabled: latestAuto.config.enabled }));
      await loadCore(false);
      showToast(
        `OKX 配置已保存至服务器 .env (${saved.simulated ? "模拟盘 Demo" : "实盘 Live"} · ${saved.configured ? `密钥 ${saved.api_key_masked}` : "密钥未填写完整"})`,
        !saved.configured
      );
    } catch (err: any) {
      showToast(err.message, true);
    } finally {
      setOkxBusy(false);
    }
  };

  const handleTestOKX = async () => {
    setOkxBusy(true);
    try {
      // 防呆：如果用户在输入框填了新的密钥或代理但忘了先点保存，自动先保存再测试
      if (okxForm.api_key.trim() || okxForm.api_secret.trim() || okxForm.passphrase.trim()) {
        const saved = await api.saveOKXConfig(okxForm);
        setOkxCfg(saved);
        setOkxForm((prev) => ({ ...prev, api_key: "", api_secret: "", passphrase: "" }));
        await loadCore(false);
      }
      const res = await api.testOKX();
      showToast(
        `OKX 测试结果：${res.auth_message}${res.total_eq_usd !== null ? ` · 总权益 $${res.total_eq_usd}` : ""}`,
        !res.auth_ok
      );
      if (res.auth_ok) {
        api.syncOKX().then(setOkxSync).catch(() => {});
      }
    } catch (err: any) {
      showToast(err.message, true);
    } finally {
      setOkxBusy(false);
    }
  };

  const handleSyncOKX = async () => {
    setOkxBusy(true);
    try {
      const data = await api.syncOKX();
      setOkxSync(data);
      await loadCore(false);
      showToast(
        data.configured
          ? `OKX 同步成功 (${data.simulated ? "模拟盘" : "实盘"})：已获取最新余额、持仓与美股/BTC 合约映射`
          : "已拉取公共合约映射，但尚未配置 OKX API 密钥，无法获取虚拟盘余额与持仓",
        !data.configured
      );
    } catch (err: any) {
      showToast(err.message, true);
    } finally {
      setOkxBusy(false);
    }
  };

  const handleSubmitOKXOrder = async (e: React.FormEvent) => {
    e.preventDefault();
    // 虚拟盘直接下单免二次确认；实盘严格保留二次确认防误操作
    if (okxCfg?.simulated === false) {
      const confirmed = window.confirm(
        `确认发送以下订单到 【⚠️ OKX 真实资金实盘】？\n\n` +
          `合约代码: ${okxOrder.inst_id}\n` +
          `方向: ${okxOrder.direction}  |  杠杆: ${okxOrder.leverage}x\n` +
          `数量: ${okxOrder.size}  |  订单类型: ${okxOrder.order_type}\n` +
          `附带交易所硬止损价: ${okxOrder.stop_loss_price}`
      );
      if (!confirmed) return;
    }
    setOkxBusy(true);
    try {
      const res = await api.placeOKXOrder({
        market: okxOrder.market,
        symbol: okxOrder.symbol,
        inst_id: okxOrder.inst_id,
        inst_type: okxOrder.inst_type,
        direction: okxOrder.direction,
        size: Number(okxOrder.size),
        stop_loss_price: Number(okxOrder.stop_loss_price),
        take_profit_price: okxOrder.take_profit_price ? Number(okxOrder.take_profit_price) : undefined,
        leverage: Number(okxOrder.leverage),
        order_type: okxOrder.order_type,
        limit_price: okxOrder.limit_price ? Number(okxOrder.limit_price) : undefined,
      });
      showToast(`${res.message} (订单号: ${res.order_id})`);
      await handleSyncOKX();
    } catch (err: any) {
      showToast(`OKX 下单失败: ${err.message}`, true);
    } finally {
      try {
        setOmsOrders(await api.listOMSOrders(30));
      } catch {
        // ignore secondary refresh error
      }
      setOkxBusy(false);
    }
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
      const data = await api.runResearch(resStart, resEnd, false, resExitMode, resModuleB);
      setResearch(data);
      showToast(`Framework v1.0 全套研究完成 (${resStart} ~ ${resEnd} · ${resExitMode})`);
    } catch (err: any) {
      showToast(err.message, true);
    } finally {
      setResearchLoading(false);
    }
  };

  const handleToggleFrameworkLive = async (patch: { enable_module_b?: boolean; exit_mode?: "FIXED_2R" | "MA20_TRAILING" }) => {
    const cur = dashboard?.framework_config;
    if (!cur) return;
    try {
      await api.updateFrameworkConfig({
        enable_module_a: cur.enable_module_a,
        enable_module_b: patch.enable_module_b ?? cur.enable_module_b,
        exit_mode: patch.exit_mode ?? cur.exit_mode,
        enable_pyramiding: cur.enable_pyramiding,
        enable_correlated_us_cap: cur.enable_correlated_us_cap,
        enable_us_volume_confirm: cur.enable_us_volume_confirm,
        max_entry_gap_atr: cur.max_entry_gap_atr,
      });
      await loadCore(false);
      if (systemLogic) await loadSystemLogic();
      showToast("Framework v1.0 实时运行配置已更新");
    } catch (err: any) {
      showToast(err.message, true);
    }
  };

  if (!authState.checked || (authState.auth_enabled && !authState.authenticated)) {
    return (
      <div
        style={{
          minHeight: "100vh",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          background: "#060911",
          color: "#94a3b8",
          fontSize: 13,
        }}
      >
        正在校验安全访问会话...
      </div>
    );
  }

  return (
    <div className="app-shell">
      {/* Top Navigation */}
      <header className="topbar">
        <div className="brand">
          <div className="brand-badge">YC</div>
          <div>
            <h1>YC_Trading</h1>
            <span>A股(1D) · 美股(1D) · BTC(4H) ｜ 纯日线MA60 + 蓄势突破 + MA20跟踪 · 0.80%/5%/15% 硬约束</span>
          </div>
        </div>

        <nav className="nav-tabs">
          <button className={`nav-tab ${tab === "overview" ? "active" : ""}`} onClick={() => setTab("overview")}>
            <TrendingUp size={14} /> 总览与信号
          </button>
          <button className={`nav-tab ${tab === "trade" ? "active" : ""}`} onClick={() => setTab("trade")}>
            <Zap size={14} /> 交易中心
            {(okxSync?.positions.length || dashboard?.position_monitors.length || 0) > 0 && (
              <span className="tab-count">{okxSync?.positions.length || dashboard?.position_monitors.length}</span>
            )}
          </button>
          <button className={`nav-tab ${tab === "chart" ? "active" : ""}`} onClick={() => setTab("chart")}>
            <CandlestickChart size={14} /> K线与标注
          </button>
          <button className={`nav-tab ${tab === "okx" ? "active" : ""}`} onClick={() => setTab("okx")}>
            <Link2 size={14} /> OKX 对接
          </button>
          <button className={`nav-tab ${tab === "policy" ? "active" : ""}`} onClick={() => setTab("policy")}>
            <Newspaper size={14} /> 政策情报
          </button>
          <button className={`nav-tab ${tab === "research" ? "active" : ""}`} onClick={() => setTab("research")}>
            <FlaskConical size={14} /> 回测与研究
          </button>
          <button className={`nav-tab ${tab === "system" ? "active" : ""}`} onClick={() => setTab("system")}>
            <Bell size={14} /> 系统与预警
            {(dashboard?.alerts.filter((a) => !a.acknowledged).length ?? 0) > 0 && (
              <span className="tab-count warn">{dashboard?.alerts.filter((a) => !a.acknowledged).length}</span>
            )}
          </button>
        </nav>

        <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
          <button
            className={`btn ${killSwitch.active ? "btn-danger" : ""}`}
            style={
              killSwitch.active
                ? { background: "#dc2626", color: "#fff", borderColor: "#ef4444", fontWeight: 700 }
                : { borderColor: "#7f1d1d", color: "#fca5a5" }
            }
            onClick={handleToggleKillSwitch}
            title={killSwitch.active ? `急停原因: ${killSwitch.reason}` : "全局急停开关：一键阻断所有新开仓与自动交易"}
          >
            <ShieldAlert size={13} /> {killSwitch.active ? "急停中 · 点击恢复" : "全局急停"}
          </button>
          <span style={{ fontSize: 11, color: "#94a3b8" }}>
            {dashboard ? `更新: ${dashboard.scanned_at}` : "加载中..."}
          </span>
          <button className="btn btn-primary" disabled={loading} onClick={() => handleScanNow(false, false)}>
            <RefreshCw size={13} /> 刷新信号
          </button>
          <button className="btn" disabled={loading} onClick={() => handleScanNow(true, true)}>
            拉新行情
          </button>
          {authState.auth_enabled && (
            <button className="btn" onClick={handleLogout} title={`退出当前登录 (${authState.username || "admin"})`}>
              <LogOut size={13} /> 退出登录
            </button>
          )}
        </div>
      </header>

      <main className="main-content">
        {/* ================= TAB 1: OVERVIEW & SIGNALS ================= */}
        {tab === "overview" && dashboard && (
          <>
            <section className="grid-4">
              <div className="card">
                <div className="kpi-label">
                  OKX 模拟盘总权益 ({dashboard.global.okx_demo_connected ? "实时同步" : "未接入 · 归零"})
                </div>
                <div className="kpi-value">
                  $ {(dashboard.global.okx_demo_total_eq_usd ?? 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                </div>
                <div className={`kpi-sub ${(dashboard.global.okx_demo_unrealized_pnl_usd ?? 0) >= 0 ? "pos" : "neg"}`}>
                  {dashboard.global.okx_demo_connected
                    ? `折合 ¥${dashboard.global.total_wealth_cny.toLocaleString()} · 持仓浮盈亏 ${(dashboard.global.okx_demo_unrealized_pnl_usd ?? 0) >= 0 ? "+" : ""}$${(dashboard.global.okx_demo_unrealized_pnl_usd ?? 0).toLocaleString()}`
                    : "折合 ¥0 · 请前往「OKX 对接」填入模拟盘密钥自动同步"}
                </div>
              </div>
              <div className="card">
                <div className="kpi-label">OKX 模拟盘可用余额 / 保证金</div>
                <div className="kpi-value">
                  $ {(dashboard.global.okx_demo_avail_usd ?? 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                </div>
                <div className="kpi-sub">
                  已占保证金 $ {(dashboard.global.okx_demo_margin_used_usd ?? 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} · 无模拟盘资金时统一显示 0
                </div>
              </div>
              <div className="card">
                <div className="kpi-label">组合实时风险 / 15% 回撤警戒</div>
                <div className="kpi-value info">
                  {(dashboard.portfolio_risk?.current_open_risk_pct ?? 0).toFixed(2)}% / {(dashboard.portfolio_risk?.max_portfolio_risk_pct ?? 3.0).toFixed(1)}%
                </div>
                <div className="kpi-sub">
                  当前回撤 -{(dashboard.portfolio_risk?.current_drawdown_pct ?? 0).toFixed(2)}%（15%强平）· 美股同向{" "}
                  {(dashboard.portfolio_risk?.us_long_risk_pct ?? 0).toFixed(2)}%/1.5%
                </div>
              </div>
              <div className="card">
                <div className="kpi-label">Framework v1.0 实时开关</div>
                <div className="kpi-value" style={{ fontSize: 16 }}>
                  {dashboard.framework_config?.exit_mode === "MA20_TRAILING" ? "v2 · MA20 跟踪" : "v1 · 固定 2R OCO"}
                </div>
                <div style={{ display: "flex", gap: 6, marginTop: 6, flexWrap: "wrap" }}>
                  <button
                    className={`btn btn-sm ${dashboard.framework_config?.enable_module_b ? "btn-primary" : ""}`}
                    onClick={() => handleToggleFrameworkLive({ enable_module_b: !dashboard.framework_config?.enable_module_b })}
                  >
                    模块B收敛突破: {dashboard.framework_config?.enable_module_b ? "开" : "关"}
                  </button>
                  <button
                    className="btn btn-sm"
                    onClick={() =>
                      handleToggleFrameworkLive({
                        exit_mode: dashboard.framework_config?.exit_mode === "FIXED_2R" ? "MA20_TRAILING" : "FIXED_2R",
                      })
                    }
                  >
                    切换离场版
                  </button>
                </div>
              </div>
            </section>

            {/* Three-Market Pure Daily MA60 Direction Filter Cards */}
            <section className="grid-3">
              {(["A_SHARE", "US_STOCK", "BTC"] as Market[]).map((m) => {
                const reg = dashboard.regimes[m];
                const acct = dashboard.global.accounts.find((a) => a.market === m);
                if (!reg || !acct) return null;
                const dirState = reg.direction_state || "NO_TRADE";
                const badgeCls =
                  dirState === "LONG_ONLY" ? "badge-bull" : dirState === "SHORT_ONLY" ? "badge-bear" : "badge-chop";
                return (
                  <div className="card" key={m}>
                    <div className="card-header">
                      <div>
                        <div className="card-title">{MARKET_LABEL[m]}</div>
                        <div className="card-subtitle">
                          基准 {reg.benchmark}: {reg.benchmark_close} ({reg.as_of})
                        </div>
                      </div>
                      <span className={`badge ${badgeCls}`}>{dirState}</span>
                    </div>

                    <div className="metric-row">
                      <span>日线 MA60 方向过滤</span>
                      <strong>
                        MA60 {reg.daily_ma60 ?? "-"} · 近20日穿越 {reg.cross_count_20 ?? 0} 次
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>执行周期 / 波动率状态</span>
                      <strong>
                        {reg.execution_timeframe ?? "1D"} 收盘确认 · {reg.volatility_regime ?? "LOW_VOL"}
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>风险预算 / 杠杆上限</span>
                      <strong>
                        首仓 {((dashboard.framework_config?.initial_risk_pct ?? 0.008) * 100).toFixed(2)}% + 加仓 {((dashboard.framework_config?.addon_risk_pct ?? 0.004) * 100).toFixed(2)}% · 上限 {acct.max_leverage}x
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>{m === "A_SHARE" ? "A股实盘/模拟资金" : "OKX 模拟盘资金（共享）"}</span>
                      <strong>
                        {acct.total_wealth.toLocaleString()} {acct.currency}
                        {m !== "A_SHARE" && dashboard.global.okx_demo_connected
                          ? ` (占用 ${acct.margin_in_positions.toLocaleString()})`
                          : ""}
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
                              sig.market !== "A_SHARE" ? (
                                <button className="btn btn-sm btn-primary" onClick={() => prefillOKXFromSignal(sig)}>
                                  去 OKX 下单
                                </button>
                              ) : (
                                <button className="btn btn-sm btn-success" onClick={() => prefillFromSignal(sig)}>
                                  去手工录单
                                </button>
                              )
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

        {/* ================= TAB 7: SYSTEM & ALERTS SUB-NAV ================= */}
        {tab === "system" && (
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 10 }}>
            <div className="subtabs">
              <button
                className={`subtab ${systemSubTab === "alerts" ? "active" : ""}`}
                onClick={() => setSystemSubTab("alerts")}
              >
                <Bell size={13} style={{ verticalAlign: "-2px", marginRight: 5 }} />
                微信预警与每日日报
                {(dashboard?.alerts.filter((a) => !a.acknowledged).length ?? 0) > 0 && (
                  <span className="tab-count warn" style={{ marginLeft: 6 }}>
                    {dashboard?.alerts.filter((a) => !a.acknowledged).length}
                  </span>
                )}
              </button>
              <button
                className={`subtab ${systemSubTab === "logic" ? "active" : ""}`}
                onClick={() => setSystemSubTab("logic")}
              >
                <BookOpen size={13} style={{ verticalAlign: "-2px", marginRight: 5 }} />
                系统逻辑、资产主数据与数据体检
              </button>
            </div>
            <span style={{ fontSize: 12, color: "#94a3b8" }}>低频运维、风控规则书与通知中心</span>
          </div>
        )}

        {/* ================= TAB 7B: TRADING SYSTEM LOGIC & RULEBOOK ================= */}
        {tab === "system" && systemSubTab === "logic" && (
          <>
            {!systemLogic ? (
              <div className="card empty-state">正在加载实时系统逻辑汇总...</div>
            ) : (
              <>
                <section
                  className="card"
                  style={{
                    background: "linear-gradient(135deg, rgba(2,132,199,0.16), rgba(16,185,129,0.10))",
                    borderColor: "rgba(56,189,248,0.45)",
                  }}
                >
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
                    <div>
                      <div style={{ fontSize: 12, color: "#38bdf8", fontWeight: 600, marginBottom: 4 }}>
                        TRADING SYSTEM ARCHITECTURE · 实时同步当前生效配置 (config/default.yaml)
                      </div>
                      <h2 style={{ fontSize: 20, fontWeight: 800, color: "#f8fafc" }}>{systemLogic.philosophy.core_motto}</h2>
                    </div>
                    <button className="btn" onClick={loadSystemLogic}>
                      <RefreshCw size={12} /> 同步最新配置
                    </button>
                  </div>
                </section>

                {/* 6-Layer Decision Pipeline */}
                <section className="card">
                  <div className="card-header">
                    <div className="card-title">
                      <BookOpen size={16} color="#38bdf8" /> 一、6 层决策流水线全景（每根 K 线严格无未来函数推进）
                    </div>
                  </div>
                  <div className="grid-3">
                    {systemLogic.pipeline_layers.map((ly) => (
                      <div key={ly.layer} className="card" style={{ background: "#0b1120" }}>
                        <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 8 }}>
                          <span className="badge badge-accent">{ly.layer}</span>
                          <strong style={{ fontSize: 13.5 }}>{ly.name}</strong>
                        </div>
                        <p style={{ fontSize: 12, color: "#cbd5e1", lineHeight: 1.6 }}>{ly.summary}</p>
                      </div>
                    ))}
                  </div>
                </section>

                {/* Core Constitution */}
                <section className="card">
                  <div className="card-header">
                    <div className="card-title">
                      <ShieldAlert size={16} color="#f59e0b" /> 二、核心底层宪法（Framework v1.0 必须无条件服从的 6 条硬约束）
                    </div>
                  </div>
                  <div className="grid-3">
                    {systemLogic.philosophy.constitution.map((item) => (
                      <div key={item.title} className="card" style={{ background: "#0b1120" }}>
                        <div style={{ fontSize: 13, fontWeight: 700, color: "#f8fafc", marginBottom: 6 }}>{item.title}</div>
                        <p style={{ fontSize: 12, color: "#94a3b8", lineHeight: 1.6 }}>{item.detail}</p>
                      </div>
                    ))}
                  </div>
                </section>

                {/* Sec 3.1 Single-Role Indicator Allocation */}
                {systemLogic.indicator_roles && systemLogic.indicator_roles.length > 0 && (
                  <section className="card">
                    <div className="card-header">
                      <div className="card-title">二·附、指标职责分配表（一指标一职责 · 避免同源重复计票）</div>
                      <div className="card-subtitle">严格对应 docs/trading_system_framework.md 第 3.1 节；RSI/MACD 不纳入主引擎</div>
                    </div>
                    <div className="table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>指标或数据</th>
                            <th>唯一职责</th>
                          </tr>
                        </thead>
                        <tbody>
                          {systemLogic.indicator_roles.map((ir) => (
                            <tr key={ir.indicator}>
                              <td>
                                <strong>{ir.indicator}</strong>
                              </td>
                              <td>{ir.role}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </section>
                )}

                {/* Markets Matrix */}
                <section className="card">
                  <div className="card-header">
                    <div className="card-title">三、三市场独立子账户与差异化规则对照表</div>
                    <div className="card-subtitle">资金与风控物理隔离，汇总层按汇率统一折算全局净值与回撤</div>
                  </div>
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>市场</th>
                          <th>币种 / 初始本金</th>
                          <th>大势基准</th>
                          <th>多空方向</th>
                          <th>常态 / 最高杠杆</th>
                          <th>做空评级门槛</th>
                          <th>特殊撮合 / 维持保证金</th>
                          <th>当前路由策略</th>
                        </tr>
                      </thead>
                      <tbody>
                        {systemLogic.markets_matrix.map((m) => (
                          <tr key={m.market}>
                            <td>
                              <strong>{m.market}</strong>
                            </td>
                            <td>
                              {m.currency} · {m.initial_capital.toLocaleString()}
                            </td>
                            <td>{m.benchmark}</td>
                            <td>
                              <span className={`badge ${m.allow_short ? "badge-accent" : "badge-bull"}`}>
                                {m.allow_short ? "多空双向" : "严格只做多"}
                              </span>
                            </td>
                            <td>
                              {m.normal_leverage_cap}x / <strong className="warn">{m.max_leverage}x</strong>
                            </td>
                            <td>{m.short_min_tier}</td>
                            <td>
                              {m.t_plus_one ? `T+1 · 涨跌停±${(m.price_limit_pct || 0.1) * 100}%` : `T+0 · 维持保证金 ${(m.maintenance_margin_rate * 100).toFixed(0)}%`}
                            </td>
                            <td style={{ color: "#38bdf8" }}>{m.routed_strategies.join(" + ")}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </section>

                {/* Strategies Catalog + Addon Triggers */}
                <section className="card">
                  <div className="card-header">
                    <div className="card-title">四、可插拔策略库（S1–S6 全景）与浮盈滚仓触发器</div>
                    <div className="card-subtitle">体现「先做加法，再做减法」：有效策略精准路由上阵，噪声策略保留源码随时可回归消融</div>
                  </div>
                  <div className="table-wrap" style={{ marginBottom: 16 }}>
                    <table>
                      <thead>
                        <tr>
                          <th>策略模块</th>
                          <th>理念出处</th>
                          <th>状态 / 上阵市场</th>
                          <th>核心量化入场逻辑</th>
                          <th>初始止损结构</th>
                        </tr>
                      </thead>
                      <tbody>
                        {systemLogic.strategies_catalog.map((s) => (
                          <tr key={s.id}>
                            <td>
                              <strong>{s.title}</strong>
                            </td>
                            <td>{s.origin}</td>
                            <td>
                              {s.status === "ACTIVE" ? (
                                <span className="badge badge-bull">启用 · {s.active_markets.join("/")}</span>
                              ) : (
                                <span className="badge badge-low">已减法归档</span>
                              )}
                            </td>
                            <td style={{ whiteSpace: "normal", maxWidth: 420 }}>{s.logic}</td>
                            <td style={{ whiteSpace: "normal", maxWidth: 220 }}>{s.stop_rule}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>

                  <div className="card-subtitle" style={{ marginBottom: 8 }}>
                    高档（A 级）浮盈滚仓三大结构确认器（必须浮盈 ≥ {systemLogic.risk_params.pyramiding_min_profit_atr} ATR 才触发）：
                  </div>
                  <div className="grid-3">
                    {systemLogic.addon_triggers.map((tr) => (
                      <div key={tr.name} className="card" style={{ background: "#0b1120", padding: "12px 14px" }}>
                        <strong style={{ fontSize: 12.5, color: "#10b981" }}>{tr.name}</strong>
                        <div style={{ fontSize: 12, color: "#94a3b8", marginTop: 4 }}>{tr.rule}</div>
                      </div>
                    ))}
                  </div>
                </section>

                {/* Scoring Model & Risk / Rolling Parameters */}
                <div className="grid-2">
                  <section className="card">
                    <div className="card-header">
                      <div className="card-title">五、五维三档确定性评分模型（总分 100 分）</div>
                    </div>
                    <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 14 }}>
                      <span className="badge badge-accent">大势与ER共振 {systemLogic.scoring.weights.regime_alignment}分</span>
                      <span className="badge badge-accent">形态蓄势质量 {systemLogic.scoring.weights.pattern_quality}分</span>
                      <span className="badge badge-accent">宏观与政策 {systemLogic.scoring.weights.macro_and_policy}分</span>
                      <span className="badge badge-accent">相对强度/多策略共振 {systemLogic.scoring.weights.relative_strength}分</span>
                      <span className="badge badge-accent">止损与盈亏比 {systemLogic.scoring.weights.risk_reward}分</span>
                    </div>
                    <div className="table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>评级</th>
                            <th>分数段</th>
                            <th>是否交易</th>
                            <th>首仓试探</th>
                            <th>目标保证金</th>
                            <th>杠杆上限</th>
                            <th>单笔风险</th>
                            <th>滚仓</th>
                          </tr>
                        </thead>
                        <tbody>
                          {systemLogic.scoring.tiers.map((t) => (
                            <tr key={t.tier}>
                              <td>
                                <span className={`badge ${t.tier === "HIGH" ? "badge-high" : t.tier === "MEDIUM" ? "badge-medium" : "badge-low"}`}>
                                  {t.tier}
                                </span>
                              </td>
                              <td>{t.score_range}</td>
                              <td>{t.trade_enabled ? <span className="pos">执行</span> : <span className="warn">放弃过滤</span>}</td>
                              <td>{t.probe_fraction_pct}%</td>
                              <td>{t.target_position_pct}%</td>
                              <td>{t.max_leverage}x</td>
                              <td>{t.risk_per_trade_pct}%</td>
                              <td>{t.allow_pyramiding ? <span className="pos">允许</span> : "单仓位"}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </section>

                  <section className="card">
                    <div className="card-header">
                      <div className="card-title">六、持仓生命周期、滚仓护栏与复利降杠杆阶梯</div>
                    </div>
                    <div className="metric-row">
                      <span>Tony 保本推损触发 / 主趋势动态止损</span>
                      <strong>
                        浮盈 ≥ {systemLogic.risk_params.breakeven_trigger_atr} ATR → 保本 · {systemLogic.risk_params.trailing_atr_mult} ATR ({systemLogic.risk_params.trailing_stop_mode})
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>浮盈滚仓规则（严禁浮亏摊平）</span>
                      <strong>
                        浮盈 ≥ {systemLogic.risk_params.pyramiding_min_profit_atr} ATR · 最多 {systemLogic.risk_params.pyramiding_max_adds} 次 · 单次 ≤ {systemLogic.risk_params.pyramiding_max_add_ratio}x 底仓
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>见顶加速分级保护 (Climax Exit)</span>
                      <strong>
                        先落袋 {systemLogic.risk_params.climax_trim_ratio_pct}% + 剩余止损收紧至 {systemLogic.risk_params.climax_tight_atr_mult} ATR
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>老恶魔高波动自动降杠杆</span>
                      <strong>
                        BTC振幅 ≥{systemLogic.risk_params.high_amplitude_threshold_crypto_pct}% / 股票 ≥{systemLogic.risk_params.high_amplitude_threshold_equity_pct}% → 杠杆 ×{systemLogic.risk_params.high_amplitude_leverage_mult}
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>连亏熔断冷静期 / 日线 3 天强平</span>
                      <strong>
                        连亏 {systemLogic.risk_params.max_consecutive_losses} 次停手 {systemLogic.risk_params.cooldown_bars} 日 · 日线3天强平:{" "}
                        {systemLogic.risk_params.enable_three_day_rule ? "开" : "关(已消融优化)"}
                      </strong>
                    </div>
                    <div className="metric-row">
                      <span>Profit Vault「提半留半」锁利</span>
                      <strong>
                        盈利创新高 +{systemLogic.risk_params.vault_trigger_gain_pct}% → 划出 {systemLogic.risk_params.vault_skim_ratio_pct}% 锁入安全金库
                      </strong>
                    </div>
                    <div style={{ marginTop: 12 }}>
                      <div className="card-subtitle" style={{ marginBottom: 6 }}>比特皇复利阶梯降杠杆（账户越大越保守）：</div>
                      <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                        {systemLogic.risk_params.equity_leverage_tiers.map((tier) => (
                          <span key={tier.min_multiple} className="badge badge-warn">
                            净值 ≥ {tier.min_multiple}x 本金 → 封顶 {tier.leverage_cap}x
                          </span>
                        ))}
                      </div>
                    </div>
                  </section>
                </div>

                {/* Evolution History */}
                <section className="card">
                  <div className="card-header">
                    <div className="card-title">七、「先做加法，再做减法」三轮真实历史实证演进（2021–2026）</div>
                    <div className="card-subtitle">每一次留存或裁剪都由 Kaufman 消融实验与样本外验证数据背书</div>
                  </div>
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>迭代轮次</th>
                          <th>核心变更</th>
                          <th>全局收益</th>
                          <th>最大回撤</th>
                          <th>夏普</th>
                          <th>盈亏比 PF</th>
                          <th>关键实证结论</th>
                        </tr>
                      </thead>
                      <tbody>
                        {systemLogic.evolution_history.map((ev) => (
                          <tr key={ev.round}>
                            <td>
                              <strong>{ev.round}</strong>
                            </td>
                            <td style={{ whiteSpace: "normal", maxWidth: 320 }}>{ev.change}</td>
                            <td className={ev.global_return.startsWith("+") ? "pos" : "neg"}>
                              <strong>{ev.global_return}</strong>
                            </td>
                            <td className="warn">{ev.max_dd}</td>
                            <td>{ev.sharpe}</td>
                            <td>{ev.pf}</td>
                            <td style={{ whiteSpace: "normal", maxWidth: 340, color: "#94a3b8" }}>{ev.takeaway}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </section>

                {/* P1: AssetMaster & Data Quality Health Audit */}
                <div className="grid-2">
                  <section className="card">
                    <div className="card-header">
                      <div>
                        <div className="card-title">八、统一资产主数据表 (AssetMaster · {assetMaster.length})</div>
                        <div className="card-subtitle">唯一 asset_id、交易所映射、最小申报手数（A股100股）与交易规则</div>
                      </div>
                    </div>
                    <div className="table-wrap" style={{ maxHeight: 360, overflowY: "auto" }}>
                      <table>
                        <thead>
                          <tr>
                            <th>Asset ID</th>
                            <th>类型 / 币种</th>
                            <th>OKX 合约</th>
                            <th>最小手数 / Tick</th>
                            <th>交易时段</th>
                          </tr>
                        </thead>
                        <tbody>
                          {assetMaster.map((a) => (
                            <tr key={a.asset_id}>
                              <td>
                                <strong>{a.asset_id}</strong>
                              </td>
                              <td>
                                {a.asset_type} · {a.currency}
                              </td>
                              <td style={{ color: "#94a3b8" }}>{a.okx_swap_id || "-"}</td>
                              <td>
                                {a.lot_size} / {a.tick_size}
                              </td>
                              <td style={{ fontSize: 11, color: "#94a3b8" }}>{a.trading_hours}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </section>

                  <section className="card">
                    <div className="card-header">
                      <div>
                        <div className="card-title">九、数据质量巡检与血缘健康 (DataQuality)</div>
                        <div className="card-subtitle">
                          {dataQuality
                            ? `最近巡检: ${dataQuality.checked_at} · 健康 ${dataQuality.healthy_count}/${dataQuality.total_symbols} · 警告 ${dataQuality.warning_count} · 严重 ${dataQuality.critical_count}`
                            : "正在检测 Parquet 缓存数据完整性..."}
                        </div>
                      </div>
                      <button className="btn btn-sm btn-primary" disabled={dqLoading} onClick={handleRefreshDataQuality}>
                        <RefreshCw size={12} /> 重新巡检
                      </button>
                    </div>
                    {dataQuality && (
                      <>
                        <div style={{ display: "flex", gap: 8, marginBottom: 10 }}>
                          <span
                            className={`badge ${
                              dataQuality.overall_status === "HEALTHY"
                                ? "badge-long"
                                : dataQuality.overall_status === "WARNING"
                                ? "badge-warn"
                                : "badge-critical"
                            }`}
                          >
                            全局数据状态: {dataQuality.overall_status}
                          </span>
                          <span className="badge badge-accent">血缘追踪标的: {dataQuality.lineage.length}</span>
                        </div>
                        <div className="table-wrap" style={{ maxHeight: 310, overflowY: "auto" }}>
                          <table>
                            <thead>
                              <tr>
                                <th>市场 / 标的</th>
                                <th>K线数</th>
                                <th>最新日期</th>
                                <th>滞后天数</th>
                                <th>异常/跳变</th>
                                <th>状态</th>
                              </tr>
                            </thead>
                            <tbody>
                              {dataQuality.reports.map((r) => (
                                <tr key={`${r.market}:${r.symbol}`}>
                                  <td>
                                    <strong>{r.symbol}</strong> <span style={{ color: "#64748b", fontSize: 11 }}>{r.market}</span>
                                  </td>
                                  <td>{r.bars_count}</td>
                                  <td>{r.end_date || "-"}</td>
                                  <td>{r.stale_days >= 0 ? `${r.stale_days}d` : "-"}</td>
                                  <td>
                                    {r.invalid_ohlc_bars}/{r.extreme_jump_bars}
                                  </td>
                                  <td>
                                    <span
                                      className={`badge ${
                                        r.status === "HEALTHY" ? "badge-long" : r.status === "WARNING" ? "badge-warn" : "badge-critical"
                                      }`}
                                    >
                                      {r.status}
                                    </span>
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </>
                    )}
                  </section>
                </div>
              </>
            )}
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

        {/* ================= TAB 2: TRADE CENTER (AUTO TRIGGER + ORDERS + POSITIONS + OMS) ================= */}
        {tab === "trade" && dashboard && (
          <>
            {/* Top Live Trading Strip */}
            <section className="grid-4">
              <div className="card">
                <div className="kpi-label">OKX 账户通道 / 模式</div>
                <div className="kpi-value" style={{ fontSize: 18 }}>
                  {okxCfg?.configured
                    ? okxCfg.simulated !== false
                      ? "模拟盘 Demo · 已就绪"
                      : "⚠ 实盘 Live · 已就绪"
                    : "未配置 OKX 密钥"}
                </div>
                <div className="kpi-sub" style={{ display: "flex", gap: 6, alignItems: "center", marginTop: 6 }}>
                  {okxCfg?.configured ? (
                    <span className="pos">密钥 {okxCfg.api_key_masked}</span>
                  ) : (
                    <button className="btn btn-sm btn-primary" onClick={() => setTab("okx")}>
                      前往「OKX 对接」配置密钥
                    </button>
                  )}
                </div>
              </div>

              <div className="card">
                <div className="kpi-label">OKX 实时总权益 / 可用余额</div>
                <div className="kpi-value">
                  $ {(okxSync?.balance?.total_eq_usd ?? dashboard.global.okx_demo_total_eq_usd ?? 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                </div>
                <div className="kpi-sub">
                  可用 $ {(dashboard.global.okx_demo_avail_usd ?? 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} · 保证金占用 $ {(okxSync?.balance?.imr_usd ?? dashboard.global.okx_demo_margin_used_usd ?? 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
                </div>
              </div>

              <div className="card">
                <div className="kpi-label">在途持仓 / OMS 委托数</div>
                <div className="kpi-value info">
                  {okxSync?.positions.length ?? 0} 笔 OKX · {dashboard.position_monitors.length} 笔账本
                </div>
                <div className="kpi-sub">OMS 历史委托 {omsOrders.length} 笔 · 历史已平仓 {closedPositions.length} 笔</div>
              </div>

              <div className="card">
                <div className="kpi-label">快速同步与风控</div>
                <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 4 }}>
                  <button className="btn btn-sm btn-success" disabled={okxBusy} onClick={handleSyncOKX}>
                    <RefreshCw size={12} /> 同步 OKX 持仓/余额
                  </button>
                  <button className="btn btn-sm" onClick={() => setTab("okx")}>
                    <Link2 size={12} /> OKX 对接设置
                  </button>
                </div>
                <div className="kpi-sub">
                  组合在途风险 {(dashboard.portfolio_risk?.current_open_risk_pct ?? 0).toFixed(2)}% / {(dashboard.portfolio_risk?.max_portfolio_risk_pct ?? 3.0).toFixed(1)}%
                </div>
              </div>
            </section>

            {/* Section 1: OKX Demo Auto-Trading Trigger Desk */}
            <section className="card" style={{ borderColor: okxCfg?.simulated !== false ? "#10b981" : "#ef4444" }}>
              <div className="card-header">
                <div>
                  <div className="card-title">
                    <Activity size={16} color={okxCfg?.simulated !== false ? "#10b981" : "#ef4444"} /> 触发交易 · OKX 模拟盘全自动交易引擎（实盘物理隔离）
                  </div>
                  <div className="card-subtitle">
                    仅在 OKX 虚拟盘（`simulated=true`）允许定时自动建仓（强制附带 OCO 止损止盈）、单次浮盈加仓与依据消失平仓；切回实盘时代码层自动锁定禁用
                  </div>
                </div>
                <span className={`badge ${okxCfg?.simulated !== false ? (okxAutoForm.enabled ? "badge-bull" : "badge-accent") : "badge-critical"}`}>
                  {okxCfg?.simulated === false
                    ? "实盘已物理锁定 · 禁止自动交易"
                    : okxAutoForm.enabled
                      ? "OKX 虚拟盘全自动运行中"
                      : "OKX 虚拟盘自动 · 待开启"}
                </span>
              </div>

              <form onSubmit={handleSaveOKXAuto}>
                <div className="form-grid" style={{ marginBottom: 12 }}>
                  <div className="field">
                    <label>定时全自动开关（仅限 OKX 虚拟盘）</label>
                    <select
                      disabled={okxCfg?.simulated === false}
                      value={okxAutoForm.enabled ? "ON" : "OFF"}
                      onChange={(e) => setOkxAutoForm({ ...okxAutoForm, enabled: e.target.value === "ON" })}
                    >
                      <option value="OFF">关闭（仅手动触发）</option>
                      <option value="ON">开启（随定时扫描自动执行）</option>
                    </select>
                  </div>
                  <div className="field">
                    <label>最大同时持仓数</label>
                    <input
                      type="number"
                      min={1}
                      max={10}
                      value={okxAutoForm.max_positions}
                      onChange={(e) => setOkxAutoForm({ ...okxAutoForm, max_positions: Number(e.target.value) })}
                    />
                  </div>
                  <div className="field">
                    <label>单日最大自动单数</label>
                    <input
                      type="number"
                      min={1}
                      max={20}
                      value={okxAutoForm.max_daily_orders}
                      onChange={(e) => setOkxAutoForm({ ...okxAutoForm, max_daily_orders: Number(e.target.value) })}
                    />
                  </div>
                  <div className="field">
                    <label>自动最大杠杆 (≤10x)</label>
                    <input
                      type="number"
                      step="0.5"
                      min={1}
                      max={10}
                      value={okxMaxLevInput}
                      onChange={(e) => setOkxMaxLevInput(e.target.value)}
                    />
                  </div>
                  <div className="field">
                    <label>首仓风险预算 % (推荐 0.80%)</label>
                    <input
                      type="number"
                      step="0.05"
                      min={0.1}
                      max={2.5}
                      value={okxRiskPctInput}
                      onChange={(e) => setOkxRiskPctInput(e.target.value)}
                    />
                  </div>
                  <div className="field">
                    <label>单次浮盈加仓 (+1R保本后 0.40%)</label>
                    <select
                      value={okxAutoForm.auto_pyramiding ? "YES" : "NO"}
                      onChange={(e) => setOkxAutoForm({ ...okxAutoForm, auto_pyramiding: e.target.value === "YES" })}
                    >
                      <option value="YES">开启（+1R保本后再触发）</option>
                      <option value="NO">关闭（仅首仓）</option>
                    </select>
                  </div>
                </div>

                <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                  <button className="btn btn-primary" type="submit" disabled={okxBusy || okxCfg?.simulated === false}>
                    保存自动交易配置
                  </button>
                  <button className="btn btn-success" type="button" disabled={okxBusy || okxCfg?.simulated === false} onClick={handleRunOKXAuto}>
                    立即执行一轮 OKX 虚拟盘自动交易
                  </button>
                  {okxAuto?.config.last_run_at && (
                    <span style={{ fontSize: 11.5, color: "#94a3b8", marginLeft: 6 }}>
                      上次运行: {okxAuto.config.last_run_at.slice(0, 19).replace("T", " ")} UTC · {okxAuto.config.last_summary}
                    </span>
                  )}
                </div>
              </form>

              {okxAutoResult && okxAutoResult.actions.length > 0 && (
                <div className="table-wrap" style={{ marginTop: 14 }}>
                  <table>
                    <thead>
                      <tr>
                        <th>动作</th>
                        <th>合约 / 标的</th>
                        <th>方向 / 杠杆</th>
                        <th>数量 / 止损</th>
                        <th>状态</th>
                        <th>说明</th>
                      </tr>
                    </thead>
                    <tbody>
                      {okxAutoResult.actions.map((a, idx) => (
                        <tr key={idx}>
                          <td>
                            <strong>{a.action}</strong>
                          </td>
                          <td>{a.inst_id || a.symbol}</td>
                          <td>{a.direction ? `${a.direction} ${a.leverage ?? 1}x` : "-"}</td>
                          <td>{a.size ? `${a.size} / 损 ${a.stop_loss}` : "-"}</td>
                          <td>
                            <span
                              className={`badge ${
                                a.status === "EXECUTED" || a.status === "FILLED"
                                  ? "badge-bull"
                                  : a.status === "ERROR"
                                    ? "badge-critical"
                                    : "badge-low"
                              }`}
                            >
                              {a.status}
                            </span>
                          </td>
                          <td>
                            {a.reason}
                            {a.error && <div style={{ color: "#f87171", fontSize: 11.5, marginTop: 2 }}>{a.error}</div>}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            {/* Section 2: Unified Order Ticket (OKX Direct Order vs Manual Ledger Entry) */}
            <section className="card">
              <div className="card-header">
                <div>
                  <div className="card-title">
                    <Zap size={16} color="#38bdf8" /> 交易下单台
                  </div>
                  <div className="card-subtitle">
                    {orderFormMode === "okx"
                      ? "直连 OKX 委托（强制附带交易所止损单；虚拟盘免弹窗直接下单，实盘保留二次确认）"
                      : "用于 A 股或场外人工成交后的本地风控账本补录（不向 OKX 发单）"}
                  </div>
                </div>
                <div className="subtabs">
                  <button
                    type="button"
                    className={`subtab ${orderFormMode === "okx" ? "active" : ""}`}
                    onClick={() => setOrderFormMode("okx")}
                  >
                    OKX 直连下单 (BTC / 美股)
                  </button>
                  <button
                    type="button"
                    className={`subtab ${orderFormMode === "manual" ? "active" : ""}`}
                    onClick={() => setOrderFormMode("manual")}
                  >
                    手工记账录单 (A股 / 离线补录)
                  </button>
                </div>
              </div>

              {orderFormMode === "okx" ? (
                <>
                  {/* Live Ticker & One-Click Stop-Loss Helper */}
                  <div
                    style={{
                      display: "flex",
                      justifyContent: "space-between",
                      alignItems: "center",
                      flexWrap: "wrap",
                      gap: 8,
                      padding: "8px 12px",
                      borderRadius: 8,
                      background: "#0b1120",
                      border: "1px solid #25324a",
                      marginBottom: 12,
                      fontSize: 12,
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
                      <span style={{ color: "#94a3b8" }}>当前合约实时参考价：</span>
                      <strong className="info" style={{ fontSize: 14 }}>
                        {okxLivePrice && okxLivePrice.inst_id === okxOrder.inst_id.trim().toUpperCase()
                          ? `${okxLivePrice.inst_id} = $${okxLivePrice.last.toLocaleString()}`
                          : "获取中..."}
                      </strong>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => loadOKXTicker(okxOrder.inst_id)}
                      >
                        <RefreshCw size={11} /> 刷新盘口
                      </button>
                    </div>
                    {okxLivePrice && okxLivePrice.last > 0 && (
                      <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
                        <span style={{ color: "#94a3b8" }}>快捷填止损/2R止盈：</span>
                        {[0.02, 0.05].map((pct) => {
                          const isLong = okxOrder.direction === "LONG";
                          const sl = Number((okxLivePrice.last * (isLong ? 1 - pct : 1 + pct)).toFixed(2));
                          const tp = Number((okxLivePrice.last * (isLong ? 1 + pct * 2 : 1 - pct * 2)).toFixed(2));
                          return (
                            <button
                              key={pct}
                              type="button"
                              className="btn btn-sm"
                              onClick={() =>
                                setOkxOrder({
                                  ...okxOrder,
                                  stop_loss_price: String(sl),
                                  take_profit_price: String(tp),
                                })
                              }
                            >
                              {isLong ? `-${pct * 100}%` : `+${pct * 100}%`} 止损 ({sl}) + 2R止盈
                            </button>
                          );
                        })}
                      </div>
                    )}
                  </div>

                  <form className="form-grid" onSubmit={handleSubmitOKXOrder}>
                    <div className="field">
                      <label>市场</label>
                      <select
                        value={okxOrder.market}
                        onChange={(e) => {
                          const m = e.target.value as Market;
                          const nextInst = m === "BTC" ? "BTC-USDT-SWAP" : "NVDA-USDT-SWAP";
                          setOkxOrder({
                            ...okxOrder,
                            market: m,
                            symbol: m === "BTC" ? "BTC/USDT" : "NVDA",
                            inst_id: nextInst,
                            stop_loss_price: "",
                            take_profit_price: "",
                          });
                        }}
                      >
                        <option value="BTC">BTC</option>
                        <option value="US_STOCK">US_STOCK (OKX美股)</option>
                      </select>
                    </div>
                    <div className="field">
                      <label>OKX 合约/现货 instId</label>
                      <input
                        value={okxOrder.inst_id}
                        onChange={(e) => setOkxOrder({ ...okxOrder, inst_id: e.target.value })}
                        placeholder="如 BTC-USDT-SWAP / NVDA-USDT-SWAP"
                        required
                      />
                    </div>
                    <div className="field">
                      <label>方向</label>
                      <select
                        value={okxOrder.direction}
                        onChange={(e) => setOkxOrder({ ...okxOrder, direction: e.target.value as Direction })}
                      >
                        <option value="LONG">LONG 买入/做多</option>
                        <option value="SHORT">SHORT 卖出/做空</option>
                      </select>
                    </div>
                    <div className="field">
                      <label>数量 (张/币)</label>
                      <input
                        type="number"
                        step="any"
                        value={okxOrder.size}
                        onChange={(e) => setOkxOrder({ ...okxOrder, size: e.target.value })}
                        required
                      />
                    </div>
                    <div className="field">
                      <label>杠杆 (硬上限 10x，美股交易所上限 5x)</label>
                      <input
                        type="number"
                        step="0.5"
                        min="1"
                        max="10"
                        value={okxOrder.leverage}
                        onChange={(e) => setOkxOrder({ ...okxOrder, leverage: e.target.value })}
                        required
                      />
                    </div>
                    <div className="field">
                      <label>交易所条件止损价 (必填)</label>
                      <input
                        type="number"
                        step="any"
                        value={okxOrder.stop_loss_price}
                        onChange={(e) => setOkxOrder({ ...okxOrder, stop_loss_price: e.target.value })}
                        placeholder="可点上方快捷按钮填入"
                        required
                      />
                    </div>
                    <div className="field">
                      <label>止盈价 (选填)</label>
                      <input
                        type="number"
                        step="any"
                        value={okxOrder.take_profit_price}
                        onChange={(e) => setOkxOrder({ ...okxOrder, take_profit_price: e.target.value })}
                      />
                    </div>
                    <div className="field">
                      <label>订单类型</label>
                      <select
                        value={okxOrder.order_type}
                        onChange={(e) => setOkxOrder({ ...okxOrder, order_type: e.target.value })}
                      >
                        <option value="market">市价单 (market)</option>
                        <option value="limit">限价单 (limit)</option>
                      </select>
                    </div>
                    {okxOrder.order_type === "limit" && (
                      <div className="field">
                        <label>限价委托价</label>
                        <input
                          type="number"
                          step="any"
                          value={okxOrder.limit_price}
                          onChange={(e) => setOkxOrder({ ...okxOrder, limit_price: e.target.value })}
                          required
                        />
                      </div>
                    )}
                    <div className="field">
                      <button className="btn btn-primary" type="submit" disabled={okxBusy} style={{ justifyContent: "center" }}>
                        {okxCfg?.simulated === false ? "二次确认发往 OKX 实盘" : "直接下单到 OKX 虚拟盘"}
                      </button>
                    </div>
                  </form>
                </>
              ) : (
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
                      <option value="A_SHARE">A_SHARE (A股)</option>
                      <option value="US_STOCK">US_STOCK (美股)</option>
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
                    <label>杠杆 (A股限1x · 其余最高10x)</label>
                    <input
                      type="number"
                      step="0.1"
                      min="1"
                      max={form.market === "A_SHARE" ? "1" : "10"}
                      value={form.leverage}
                      onChange={(e) => setForm({ ...form, leverage: e.target.value })}
                      required
                    />
                  </div>
                  <div className="field">
                    <button className="btn btn-primary" type="submit" style={{ justifyContent: "center" }}>
                      录入本地持仓账本
                    </button>
                  </div>
                </form>
              )}
            </section>

            {/* Section 3: Live OKX Open Positions + Local Risk Monitor */}
            <section className="card">
              <div className="card-header">
                <div>
                  <div className="card-title">
                    <Wallet size={16} color="#10b981" /> OKX 实时在途持仓 ({okxSync?.positions.length ?? 0})
                  </div>
                  <div className="card-subtitle">实时同步自 OKX 账户，虚拟盘点击「市价平仓」直接执行</div>
                </div>
                <button className="btn btn-sm" disabled={okxBusy} onClick={handleSyncOKX}>
                  <RefreshCw size={12} /> 刷新持仓
                </button>
              </div>
              {!okxCfg?.configured ? (
                <div className="empty-state">尚未配置 OKX API 密钥，请先前往「OKX 对接」完成绑定。</div>
              ) : !okxSync || okxSync.positions.length === 0 ? (
                <div className="empty-state">当前 OKX 账户无在途合约持仓</div>
              ) : (
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>合约</th>
                        <th>方向 / 杠杆</th>
                        <th>数量</th>
                        <th>均价 → 标记价</th>
                        <th>强平价</th>
                        <th>浮盈亏</th>
                        <th>操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {okxSync.positions.map((p, idx) => (
                        <tr key={`${p.inst_id}-${idx}`}>
                          <td>
                            <strong>{p.inst_id}</strong>
                          </td>
                          <td>
                            <span className={`badge ${p.direction === "LONG" ? "badge-long" : "badge-short"}`}>
                              {p.direction} {p.leverage}x
                            </span>
                          </td>
                          <td>{p.quantity}</td>
                          <td>
                            {p.avg_price} → {p.mark_price}
                          </td>
                          <td className="warn">{p.liquidation_price ?? "-"}</td>
                          <td className={p.unrealized_pnl >= 0 ? "pos" : "neg"}>
                            {p.unrealized_pnl >= 0 ? "+" : ""}
                            {p.unrealized_pnl} ({p.unrealized_pnl_ratio_pct}%)
                          </td>
                          <td>
                            <button
                              className="btn btn-sm btn-danger"
                              onClick={async () => {
                                if (!okxSync.simulated && !window.confirm(`确认市价平掉 OKX 实盘持仓 ${p.inst_id}？`)) return;
                                try {
                                  await api.closeOKXPosition({
                                    inst_id: p.inst_id,
                                    mgn_mode: p.mgn_mode,
                                    pos_side: p.pos_side,
                                  });
                                  showToast(`已发送 ${p.inst_id} 平仓指令`);
                                  await handleSyncOKX();
                                } catch (err: any) {
                                  showToast(err.message, true);
                                }
                              }}
                            >
                              市价平仓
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
                <div className="card-title">
                  <ShieldAlert size={16} color="#f59e0b" /> 本地风控账本在途监控 ({dashboard.position_monitors.length})
                </div>
                <div className="card-subtitle">跟踪止损、保本位、金字塔加码与 3 日未盈利纪律</div>
              </div>
              {dashboard.position_monitors.length === 0 ? (
                <div className="empty-state">当前本地风控账本空仓 —— 通过上方下单台或自动交易成交后将自动同步于此。</div>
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

            {/* Section 4: Orders & Closed History (Sub-tabs) */}
            <section className="card">
              <div className="card-header">
                <div className="subtabs">
                  <button
                    type="button"
                    className={`subtab ${historySubTab === "oms" ? "active" : ""}`}
                    onClick={() => setHistorySubTab("oms")}
                  >
                    OMS 委托订单流水 ({omsOrders.length})
                  </button>
                  <button
                    type="button"
                    className={`subtab ${historySubTab === "closed" ? "active" : ""}`}
                    onClick={() => setHistorySubTab("closed")}
                  >
                    历史已平仓账本 ({closedPositions.length})
                  </button>
                </div>
                {historySubTab === "oms" && (
                  <button
                    className="btn btn-sm"
                    onClick={async () => {
                      setOmsOrders(await api.listOMSOrders(30));
                    }}
                  >
                    <RefreshCw size={12} /> 刷新订单
                  </button>
                )}
              </div>

              {historySubTab === "oms" ? (
                omsOrders.length === 0 ? (
                  <div className="empty-state">暂无 OMS 订单记录。通过手动 OKX 下单或模拟盘自动交易生成的订单将在此完整留痕。</div>
                ) : (
                  <div className="table-wrap" style={{ maxHeight: 320, overflowY: "auto" }}>
                    <table>
                      <thead>
                        <tr>
                          <th>时间 (UTC)</th>
                          <th>clOrdId</th>
                          <th>合约 / 方向</th>
                          <th>请求→成交</th>
                          <th>均价 / 手续费</th>
                          <th>状态 / 原因</th>
                          <th>来源</th>
                        </tr>
                      </thead>
                      <tbody>
                        {omsOrders.map((o) => (
                          <tr key={o.cl_ord_id}>
                            <td style={{ fontSize: 11, color: "#94a3b8" }}>{o.created_at.slice(0, 19).replace("T", " ")}</td>
                            <td style={{ fontFamily: "monospace", fontSize: 11 }}>{o.cl_ord_id}</td>
                            <td>
                              <strong>{o.inst_id}</strong> {o.direction} {o.leverage}x
                            </td>
                            <td>
                              {o.requested_sz} → {o.filled_sz}
                            </td>
                            <td>
                              {o.avg_fill_price} / {o.fee_paid}
                            </td>
                            <td>
                              <span
                                className={`badge ${
                                  o.state === "FILLED" ? "badge-long" : o.state === "REJECTED" ? "badge-critical" : "badge-warn"
                                }`}
                              >
                                {o.state}
                              </span>
                              {o.error_msg && (
                                <div style={{ fontSize: 11, color: "#fca5a5", marginTop: 3, maxWidth: 320, whiteSpace: "normal", lineHeight: 1.35 }}>
                                  {o.error_msg}
                                </div>
                              )}
                            </td>
                            <td style={{ fontSize: 11, color: "#94a3b8" }}>{o.source}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )
              ) : closedPositions.length === 0 ? (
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

        {/* ================= TAB 4: OKX EXCHANGE CONNECTION & RECONCILIATION ================= */}
        {tab === "okx" && (
          <>
            {okxSync && (
              <section className="grid-4">
                <div className="card">
                  <div className="kpi-label">OKX 账户模式 / 总权益</div>
                  <div className="kpi-value">
                    {okxSync.balance ? `$ ${okxSync.balance.total_eq_usd.toLocaleString()}` : "仅公共行情"}
                  </div>
                  <div className="kpi-sub">{okxSync.simulated ? "OKX 模拟盘 Demo" : "OKX 实盘 Live"}</div>
                </div>
                <div className="card">
                  <div className="kpi-label">BTC 永续实时资金费率 (8h)</div>
                  <div className="kpi-value info">{(okxSync.funding.funding_rate * 100).toFixed(4)}%</div>
                  <div className="kpi-sub">合约: {okxSync.funding.inst_id}</div>
                </div>
                <div className="card">
                  <div className="kpi-label">OKX 当前在途持仓</div>
                  <div className="kpi-value warn">{okxSync.positions.length} 个</div>
                  <div className="kpi-sub">保证金占用 ${okxSync.balance?.imr_usd.toLocaleString() ?? 0}</div>
                </div>
                <div className="card">
                  <div className="kpi-label">OKX 已发现现货 / 永续总数</div>
                  <div className="kpi-value">
                    {okxSync.instruments.spot_count} / {okxSync.instruments.swap_count}
                  </div>
                  <div className="kpi-sub">已自动匹配观察池 BTC + 美股 instId</div>
                </div>
              </section>
            )}

            <div className="grid-2">
              <section className="card">
                <div className="card-header">
                  <div>
                    <div className="card-title">
                      <Link2 size={16} color="#38bdf8" /> OKX v5 API 与代理安全配置（BTC + 美股）
                    </div>
                    <div className="card-subtitle">
                      密钥仅保存在服务器 `.env`（权限 600，绝不提交 Git）；申请 Key 时绝对不要勾选「提现」权限
                    </div>
                  </div>
                  <div style={{ display: "flex", gap: 6, flexWrap: "wrap", justifyContent: "flex-end" }}>
                    <span className={`badge ${okxCfg?.simulated !== false ? "badge-bull" : "badge-critical"}`}>
                      {okxCfg?.simulated !== false ? "模拟盘 Demo" : "⚠ 真实实盘 Live"}
                    </span>
                    <span className={`badge ${okxCfg?.configured ? "badge-bull" : "badge-warn"}`}>
                      {okxCfg?.configured ? `已配置 ${okxCfg.api_key_masked}` : "未配置 API 密钥"}
                    </span>
                  </div>
                </div>

                <form style={{ display: "flex", flexDirection: "column", gap: 10 }} onSubmit={handleSaveOKX}>
                  <div style={{ display: "flex", gap: 16, alignItems: "center", fontSize: 13 }}>
                    <label style={{ display: "flex", alignItems: "center", gap: 6, cursor: "pointer" }}>
                      <input
                        type="checkbox"
                        checked={okxForm.simulated}
                        onChange={(e) => setOkxForm({ ...okxForm, simulated: e.target.checked })}
                      />
                      使用 OKX 官方模拟盘（`x-simulated-trading: 1`，强烈建议先用模拟盘验收）
                    </label>
                  </div>

                  <div className="field">
                    <label>OKX API Key {okxCfg?.configured ? `(已配置: ${okxCfg.api_key_masked}，留空保持不变)` : ""}</label>
                    <input
                      placeholder="输入 OKX API Key"
                      value={okxForm.api_key}
                      onChange={(e) => setOkxForm({ ...okxForm, api_key: e.target.value })}
                    />
                  </div>
                  <div className="field">
                    <label>OKX Secret Key {okxCfg?.has_secret ? "(已保存，留空保持不变)" : ""}</label>
                    <input
                      type="password"
                      placeholder="输入 OKX Secret Key"
                      value={okxForm.api_secret}
                      onChange={(e) => setOkxForm({ ...okxForm, api_secret: e.target.value })}
                    />
                  </div>
                  <div className="field">
                    <label>OKX Passphrase {okxCfg?.has_passphrase ? "(已保存，留空保持不变)" : ""}</label>
                    <input
                      type="password"
                      placeholder="输入创建 API 时设置的 Passphrase"
                      value={okxForm.passphrase}
                      onChange={(e) => setOkxForm({ ...okxForm, passphrase: e.target.value })}
                    />
                  </div>
                  <div className="form-grid">
                    <div className="field">
                      <label>网络代理地址（国内网络必填，海外服务器可留空）</label>
                      <input
                        placeholder="例如 http://127.0.0.1:7890"
                        value={okxForm.proxy_url}
                        onChange={(e) => setOkxForm({ ...okxForm, proxy_url: e.target.value })}
                      />
                    </div>
                    <div className="field">
                      <label>合约保证金模式</label>
                      <select
                        value={okxForm.td_mode}
                        onChange={(e) => setOkxForm({ ...okxForm, td_mode: e.target.value as "cross" | "isolated" })}
                      >
                        <option value="cross">全仓 (cross)</option>
                        <option value="isolated">逐仓 (isolated)</option>
                      </select>
                    </div>
                  </div>

                  <div style={{ display: "flex", gap: 8, marginTop: 4, flexWrap: "wrap" }}>
                    <button className="btn btn-primary" type="submit" disabled={okxBusy}>
                      保存配置至服务器 .env
                    </button>
                    <button className="btn" type="button" disabled={okxBusy} onClick={handleTestOKX}>
                      测试连通与鉴权
                    </button>
                    <button className="btn btn-success" type="button" disabled={okxBusy} onClick={handleSyncOKX}>
                      <RefreshCw size={12} /> 同步合约与余额
                    </button>
                    {okxCfg?.configured && (
                      <button className="btn" type="button" onClick={() => setTab("trade")}>
                        <Zap size={12} /> 前往交易中心
                      </button>
                    )}
                  </div>
                </form>
              </section>

              <section className="card">
                <div className="card-header">
                  <div>
                    <div className="card-title">本地账本 vs OKX 持仓对账 (PositionReconciler)</div>
                    <div className="card-subtitle">发现任何持仓差异将自动冻结模拟盘自动交易并推送微信红警</div>
                  </div>
                  <button className="btn btn-sm btn-primary" disabled={reconcileBusy} onClick={handleRunReconcile}>
                    <RefreshCw size={12} /> {reconcileBusy ? "对账中..." : "立即对账"}
                  </button>
                </div>
                {reconcileReport ? (
                  <>
                    <div style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 10 }}>
                      <span
                        className={`badge ${
                          reconcileReport.status === "MATCHED"
                            ? "badge-long"
                            : reconcileReport.status === "MISMATCH"
                              ? "badge-critical"
                              : "badge-warn"
                        }`}
                      >
                        {reconcileReport.status}
                      </span>
                      <span style={{ fontSize: 12, color: "#94a3b8" }}>
                        {reconcileReport.checked_at ? `时间: ${reconcileReport.checked_at}` : "尚未执行"}
                      </span>
                    </div>
                    <div style={{ fontSize: 13, marginBottom: 10 }}>{reconcileReport.summary}</div>
                    {reconcileReport.discrepancies.length > 0 && (
                      <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
                        {reconcileReport.discrepancies.map((d, idx) => (
                          <div
                            key={idx}
                            style={{ padding: "8px 10px", borderRadius: 6, background: "#2a1215", border: "1px solid #7f1d1d", fontSize: 12 }}
                          >
                            <strong>
                              [{d.type}] {d.symbol}
                            </strong>
                            : {d.detail}
                          </div>
                        ))}
                      </div>
                    )}
                  </>
                ) : (
                  <div className="empty-state">点击右上角「立即对账」核对本地 SQLite 与 OKX 持仓一致性</div>
                )}
              </section>
            </div>

            {okxSync && (
              <section className="card">
                <div className="card-header">
                  <div>
                    <div className="card-title">观察池 BTC & 美股 → OKX 精确 instId 合约映射</div>
                    <div className="card-subtitle">点击任意可交易标的右侧「去交易」，自动带入合约代码跳转至「交易中心」下单</div>
                  </div>
                </div>
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>系统标的</th>
                        <th>市场</th>
                        <th>OKX 永续 (SWAP)</th>
                        <th>OKX 现货 (SPOT)</th>
                        <th>状态</th>
                        <th>操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {okxSync.instruments.mapped_watchlist.map((item) => (
                        <tr key={item.symbol}>
                          <td>
                            <strong>{item.symbol}</strong>
                          </td>
                          <td>{item.market}</td>
                          <td>{item.swap_inst_id ?? "-"}</td>
                          <td>{item.spot_inst_id ?? "-"}</td>
                          <td>
                            {item.tradable_on_okx ? (
                              <span className="pos">可交易</span>
                            ) : (
                              <span className="warn">当前区域未上线</span>
                            )}
                          </td>
                          <td>
                            {item.tradable_on_okx && (
                              <button
                                className="btn btn-sm btn-primary"
                                onClick={() => {
                                  const chosenInst = item.swap_inst_id || item.spot_inst_id || "";
                                  setOkxOrder((prev) => ({
                                    ...prev,
                                    market: item.market as Market,
                                    symbol: item.symbol,
                                    inst_id: chosenInst,
                                    inst_type: chosenInst.endsWith("-SWAP") ? "SWAP" : "SPOT",
                                    stop_loss_price: "",
                                    take_profit_price: "",
                                  }));
                                  setOrderFormMode("okx");
                                  setTab("trade");
                                }}
                              >
                                去交易
                              </button>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </section>
            )}
          </>
        )}

        {/* ================= TAB 4: FRAMEWORK v1.0 BACKTEST & VALIDATION LAB ================= */}
        {tab === "research" && (
          <>
            <section className="card">
              <div className="card-header">
                <div>
                  <div className="card-title">Framework v1.0 科学回测与防过拟合验证实验室（A股/美股 1D + BTC 4H）</div>
                  <div className="card-subtitle">
                    纯日线 MA60 方向 + 蓄势收敛突破 + 0.80%/0.40%/5%/15% 风控：分组统计 + 2R vs MA20 对比 + Sec.15 参数平台扫描 + 30 字段标准日志
                  </div>
                </div>
                <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                  <select
                    value={resExitMode}
                    onChange={(e) => setResExitMode(e.target.value as "FIXED_2R" | "MA20_TRAILING")}
                    style={{ background: "#090d16", border: "1px solid #25324a", color: "#f8fafc", padding: "5px 8px", borderRadius: 6 }}
                  >
                    <option value="FIXED_2R">离场: 固定 2R 止盈 (v1)</option>
                    <option value="MA20_TRAILING">离场: MA20 破位跟踪 (v2)</option>
                  </select>
                  <label style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 12 }}>
                    <input type="checkbox" checked={resModuleB} onChange={(e) => setResModuleB(e.target.checked)} />
                    启用模块B收敛突破
                  </label>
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
                  <a className="btn" href="/api/research/trades.csv" download="framework_trades_30fields.csv">
                    导出 30 字段 CSV
                  </a>
                </div>
              </div>

              {research ? (
                <>
                  <div className="grid-4" style={{ marginBottom: 16 }}>
                    <div className="card" style={{ background: "#0b1120" }}>
                      <div className="kpi-label">全局总收益 / CAGR ({research.exit_mode ?? "FIXED_2R"})</div>
                      <div className={`kpi-value ${research.global_summary.total_return_pct >= 0 ? "pos" : "neg"}`}>
                        {research.global_summary.total_return_pct >= 0 ? "+" : ""}
                        {research.global_summary.total_return_pct}%
                      </div>
                      <div className="kpi-sub">年化 {research.global_summary.cagr_pct}% · 跳空拒单 {research.global_summary.rejected_gap_entries ?? 0} 次</div>
                    </div>
                    <div className="card" style={{ background: "#0b1120" }}>
                      <div className="kpi-label">全局最大回撤 / 15% 红线</div>
                      <div className="kpi-value warn">{research.global_summary.max_drawdown_pct}%</div>
                      <div className="kpi-sub">
                        夏普 {research.global_summary.sharpe_ratio} · Calmar {research.global_summary.calmar_ratio} · 强平{" "}
                        {research.global_summary.risk_halt_triggered ? "已触发" : "未触发"}
                      </div>
                    </div>
                    <div className="card" style={{ background: "#0b1120" }}>
                      <div className="kpi-label">胜率 / 盈亏比 / 期望 R</div>
                      <div className="kpi-value info">{research.global_summary.win_rate_pct}%</div>
                      <div className="kpi-sub">
                        PF {research.global_summary.profit_factor} · 赔率 {research.global_summary.payoff_ratio ?? "-"} · 期望{" "}
                        {research.global_summary.expectancy_r >= 0 ? "+" : ""}
                        {research.global_summary.expectancy_r}R ({research.global_summary.trade_count}笔)
                      </div>
                    </div>
                    <div className="card" style={{ background: "#0b1120" }}>
                      <div className="kpi-label">期末净值 / 累计交易费用</div>
                      <div className="kpi-value">¥ {Number(research.global_summary.final_total_wealth ?? research.global_summary.final_equity ?? 0).toLocaleString()}</div>
                      <div className="kpi-sub">
                        连亏上限 {research.global_summary.max_consecutive_losses ?? 0} 次 · 均持 {research.global_summary.avg_holding_days ?? 0} 天 · 磨损{" "}
                        {research.global_summary.wear_pct_of_initial ?? 0}%
                      </div>
                    </div>
                  </div>
                  <EquityChart data={research.global_equity_curve} />

                  {/* Sec. 14.5 Pass/Fail Verification Checklist */}
                  {research.pass_checklist && research.pass_checklist.length > 0 && (
                    <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(240px, 1fr))", gap: 10, marginTop: 14 }}>
                      {research.pass_checklist.map((item) => (
                        <div
                          key={item.criterion}
                          style={{
                            padding: "10px 12px",
                            borderRadius: 8,
                            background: item.passed ? "rgba(16,185,129,0.08)" : "rgba(239,68,68,0.08)",
                            border: `1px solid ${item.passed ? "#065f46" : "#7f1d1d"}`,
                          }}
                        >
                          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 6 }}>
                            <strong style={{ fontSize: 12 }}>{item.criterion}</strong>
                            <span className={`badge ${item.passed ? "badge-long" : "badge-critical"}`}>
                              {item.passed ? "PASS" : "FAIL"}
                            </span>
                          </div>
                          <div style={{ fontSize: 11.5, color: "#94a3b8", marginTop: 4 }}>{item.detail}</div>
                        </div>
                      ))}
                    </div>
                  )}
                </>
              ) : (
                <div className="empty-state">{researchLoading ? "正在运行 2021–2026 Framework v1.0 全量回测与参数平台扫描..." : "点击重跑研究"}</div>
              )}
            </section>

            {research && (
              <>
                <div className="grid-2">
                  <section className="card">
                    <div className="card-header">
                      <div className="card-title">核心变体与模块对比（固定 2R vs MA20 跟踪 · 模块 A / B / A+B · 消融）</div>
                    </div>
                    <div className="table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>测试方案</th>
                            <th>总收益%</th>
                            <th>最大回撤%</th>
                            <th>夏普</th>
                            <th>PF</th>
                            <th>期望R</th>
                            <th>A股%</th>
                            <th>美股%</th>
                            <th>BTC(4H)%</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(research.variant_comparison || []).map((r) => (
                            <tr key={r.variant}>
                              <td>
                                <strong>{r.variant}</strong>
                              </td>
                              <td className={r.return_pct >= 0 ? "pos" : "neg"}>{r.return_pct}%</td>
                              <td className="warn">{r.max_dd_pct}%</td>
                              <td>{r.sharpe}</td>
                              <td>{r.profit_factor}</td>
                              <td className={r.expectancy_r >= 0 ? "pos" : "neg"}>{r.expectancy_r}R</td>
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
                      <div className="card-title">第 14.3 节必选分组统计（多空 / 市场 / 模块 / 阶段 / 波动率）</div>
                    </div>
                    <div className="table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>分组维度</th>
                            <th>笔数</th>
                            <th>胜率%</th>
                            <th>平均R</th>
                            <th>赔率</th>
                            <th>PF</th>
                            <th>净盈亏 (CNY)</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(research.grouped_stats || [])
                            .filter((g) => g.trades > 0)
                            .map((g) => (
                              <tr key={g.group}>
                                <td>
                                  <strong>{g.group}</strong>
                                </td>
                                <td>{g.trades}</td>
                                <td>{g.win_rate_pct}%</td>
                                <td className={g.avg_r >= 0 ? "pos" : "neg"}>{g.avg_r}R</td>
                                <td>{g.payoff_ratio}</td>
                                <td>{g.profit_factor}</td>
                                <td className={g.net_pnl_cny >= 0 ? "pos" : "neg"}>{g.net_pnl_cny.toLocaleString()}</td>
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
                      <div className="card-title">第 15 节参数平台防过拟合扫描（粗粒度邻域稳健性）</div>
                    </div>
                    <div className="table-wrap" style={{ maxHeight: 390, overflowY: "auto" }}>
                      <table>
                        <thead>
                          <tr>
                            <th>参数</th>
                            <th>取值</th>
                            <th>总收益%</th>
                            <th>最大回撤%</th>
                            <th>夏普</th>
                            <th>PF</th>
                            <th>期望R</th>
                          </tr>
                        </thead>
                        <tbody>
                          {(research.parameter_plateau || []).map((p, idx) => (
                            <tr key={`${p.field}-${idx}`} style={p.is_default ? { background: "rgba(56,189,248,0.08)" } : undefined}>
                              <td>{p.parameter}</td>
                              <td>
                                <strong>{p.value}</strong> {p.is_default && <span className="badge badge-accent">默认</span>}
                              </td>
                              <td className={p.return_pct >= 0 ? "pos" : "neg"}>{p.return_pct}%</td>
                              <td className="warn">{p.max_dd_pct}%</td>
                              <td>{p.sharpe}</td>
                              <td>{p.profit_factor}</td>
                              <td className={p.expectancy_r >= 0 ? "pos" : "neg"}>{p.expectancy_r}R</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </section>

                  <section className="card">
                    <div className="card-header">
                      <div className="card-title">Walk-Forward 样本外滚动验证 & 30 字段标准交易日志快照</div>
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
                            <th>期望R</th>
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
                              <td className={(w.oos_expectancy_r ?? 0) >= 0 ? "pos" : "neg"}>{w.oos_expectancy_r ?? 0}R</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>

                    <div className="card-subtitle" style={{ marginBottom: 8 }}>
                      典型交易复盘快照（7 种规范退出枚举 · 共 {research.trades_count ?? research.reviews.length} 笔，完整 30 字段可点右上角导出 CSV）
                    </div>
                    <div className="table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>标的</th>
                            <th>模块 / 阶段</th>
                            <th>R 倍数</th>
                            <th>净盈亏</th>
                            <th>退出原因 (Enum)</th>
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
                              <td>
                                <span className="badge badge-accent">{rv.exit_reason}</span>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </section>
                </div>

                {/* P2: Friction Stress Tests (1x/2x/3x), 1,000-Iter Monte Carlo & Experiment Log */}
                <div className="grid-2">
                  <section className="card">
                    <div className="card-header">
                      <div>
                        <div className="card-title">交易成本与滑点压力测试（1x / 2x / 3x）</div>
                        <div className="card-subtitle">检验极端高摩擦与恶劣滑点下系统是否仍维持正收益</div>
                      </div>
                    </div>
                    {research.stress_tests && research.stress_tests.length > 0 ? (
                      <div className="table-wrap">
                        <table>
                          <thead>
                            <tr>
                              <th>压力情景</th>
                              <th>总收益%</th>
                              <th>CAGR%</th>
                              <th>最大回撤%</th>
                              <th>夏普</th>
                              <th>PF</th>
                              <th>磨损%</th>
                            </tr>
                          </thead>
                          <tbody>
                            {research.stress_tests.map((s) => (
                              <tr key={s.scenario}>
                                <td>
                                  <strong>{s.scenario}</strong>
                                </td>
                                <td className={s.return_pct >= 0 ? "pos" : "neg"}>{s.return_pct}%</td>
                                <td>{s.cagr_pct}%</td>
                                <td className="warn">{s.max_dd_pct}%</td>
                                <td>{s.sharpe}</td>
                                <td>{s.profit_factor}</td>
                                <td>{s.wear_pct}%</td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    ) : (
                      <div className="empty-state">点击上方「重跑全套研究」生成 1x/2x/3x 成本压力测试</div>
                    )}
                  </section>

                  <section className="card">
                    <div className="card-header">
                      <div>
                        <div className="card-title">1,000 次蒙特卡洛尾部风险分布 (Bootstrap)</div>
                        <div className="card-subtitle">重排并有放回抽样历史交易序列，测试极端连亏聚集下的尾部回撤</div>
                      </div>
                    </div>
                    {research.monte_carlo && research.monte_carlo.iterations ? (
                      <div className="grid-2" style={{ gap: 10 }}>
                        <div className="card" style={{ background: "#0b1120", padding: "12px 14px" }}>
                          <div className="kpi-label">盈利概率 ({research.monte_carlo.iterations} 次)</div>
                          <div className="kpi-value pos">{research.monte_carlo.prob_profitable_pct}%</div>
                          <div className="kpi-sub">样本交易 {research.monte_carlo.sample_trades} 笔</div>
                        </div>
                        <div className="card" style={{ background: "#0b1120", padding: "12px 14px" }}>
                          <div className="kpi-label">收益中位数 (P05 ~ P95)</div>
                          <div className="kpi-value info">+{research.monte_carlo.median_return_pct}%</div>
                          <div className="kpi-sub">
                            P05 {research.monte_carlo.p05_return_pct}% ~ P95 +{research.monte_carlo.p95_return_pct}%
                          </div>
                        </div>
                        <div className="card" style={{ background: "#0b1120", padding: "12px 14px" }}>
                          <div className="kpi-label">95% 置信最坏回撤 (P95)</div>
                          <div className="kpi-value warn">{research.monte_carlo.p95_worst_dd_pct}%</div>
                          <div className="kpi-sub">回撤中位数 {research.monte_carlo.median_max_dd_pct}%</div>
                        </div>
                        <div className="card" style={{ background: "#0b1120", padding: "12px 14px" }}>
                          <div className="kpi-label">99% 极端黑天鹅回撤 (P99)</div>
                          <div className="kpi-value neg">{research.monte_carlo.p99_worst_dd_pct}%</div>
                          <div className="kpi-sub">用于核定最大杠杆安全底线</div>
                        </div>
                      </div>
                    ) : (
                      <div className="empty-state">点击上方「重跑全套研究」生成 1,000 次蒙特卡洛尾部风险分布</div>
                    )}
                  </section>
                </div>

                {research.experiments_history && research.experiments_history.length > 0 && (
                  <section className="card">
                    <div className="card-header">
                      <div>
                        <div className="card-title">可复现研究实验台账 (experiments_log · {research.experiments_history.length})</div>
                        <div className="card-subtitle">每次研究自动记录 Git Commit、配置哈希、收益、回撤、2x 成本韧性与 MC P95 回撤</div>
                      </div>
                    </div>
                    <div className="table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>Run ID</th>
                            <th>Git</th>
                            <th>Config Hash</th>
                            <th>回测区间</th>
                            <th>收益%</th>
                            <th>最大回撤%</th>
                            <th>2x成本收益%</th>
                            <th>MC P95回撤%</th>
                            <th>盈利概率%</th>
                          </tr>
                        </thead>
                        <tbody>
                          {research.experiments_history.slice(0, 10).map((ex) => (
                            <tr key={ex.run_id}>
                              <td style={{ fontFamily: "monospace", fontSize: 12 }}>{ex.run_id}</td>
                              <td style={{ fontFamily: "monospace" }}>{ex.git_commit}</td>
                              <td style={{ fontFamily: "monospace", color: "#94a3b8" }}>{ex.config_hash}</td>
                              <td>{ex.window}</td>
                              <td className={ex.return_pct >= 0 ? "pos" : "neg"}>{ex.return_pct}%</td>
                              <td className="warn">{ex.max_dd_pct}%</td>
                              <td>{ex.stress_2x_return_pct ?? "-"}%</td>
                              <td className="warn">{ex.mc_p95_worst_dd_pct ?? "-"}%</td>
                              <td className="pos">{ex.mc_prob_profit_pct ?? "-"}%</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </section>
                )}
              </>
            )}
          </>
        )}

        {/* ================= TAB 7A: ALERTS & WECHAT NOTIFICATION SETTINGS ================= */}
        {tab === "system" && systemSubTab === "alerts" && dashboard && (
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
                <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
                  <button className="btn btn-primary" type="submit">
                    保存微信推送配置
                  </button>
                  <button className="btn" type="button" onClick={handleTestWebhooks}>
                    发送微信测试消息
                  </button>
                  <button className="btn" type="button" disabled={digestBusy} onClick={handleSendDigest}>
                    {digestBusy ? "生成中..." : "立即推送每日复盘日报"}
                  </button>
                </div>
                <div style={{ fontSize: 12, color: "#94a3b8", marginTop: 4 }}>
                  系统每日 15:30 (Asia/Shanghai) 自动汇总全局总财富、三市场大势/政策、持仓对账与数据质量健康并推送微信日报。
                </div>
                {digestPreview && (
                  <div
                    style={{
                      marginTop: 8,
                      padding: 12,
                      borderRadius: 8,
                      background: "#0b1120",
                      border: "1px solid #25324a",
                      fontSize: 12,
                      whiteSpace: "pre-line",
                    }}
                  >
                    <strong style={{ color: "#38bdf8" }}>{digestPreview.title}</strong>
                    {"\n"}
                    {digestPreview.body}
                  </div>
                )}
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
