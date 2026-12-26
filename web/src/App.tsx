import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import {
  ArrowLeft,
  ArrowLeftRight,
  Briefcase,
  CandlestickChart,
  ChevronRight,
  Eye,
  FlaskConical,
  Gauge,
  LayoutGrid,
  LogOut,
  MoreHorizontal,
  RefreshCw,
  Search,
  Shield,
  ShieldOff,
  SlidersHorizontal,
} from "lucide-react";
import { api, type Market } from "./api";
import { OperationalBanner } from "./components/OperationalBanner";
import type { OrderDrawerSeed } from "./components/OrderDrawer";
import { LoadBoundary, LoadingPanel } from "./components/LoadBoundary";
import { QuickFinder } from "./components/QuickFinder";
import { useSnapshot } from "./hooks/useSnapshot";
import { TimeText } from "./components/TimeText";
import { WorkbenchPage } from "./pages/WorkbenchPage";
import {
  type CrossPageContext,
  type DisplayTimezone,
  PAGE_LABELS,
  selectMarket,
  type PositionsPageState,
  type PrimaryPage,
  type ResearchPageState,
  type RiskPageState,
  type SettingsPageState,
  type SignalsPageState,
} from "./types/navigation";
import { deriveOperationalEvents } from "./utils/events";
import { resolveDefaultInstId } from "./utils/format";

const ManualLivePage = lazy(() => import("./pages/ManualLivePage").then(module => ({ default: module.ManualLivePage })));
const PositionsOrdersPage = lazy(() => import("./pages/PositionsOrdersPage").then(module => ({ default: module.PositionsOrdersPage })));
const ResearchPage = lazy(() => import("./pages/ResearchPage").then(module => ({ default: module.ResearchPage })));
const RiskReconcilePage = lazy(() => import("./pages/RiskReconcilePage").then(module => ({ default: module.RiskReconcilePage })));
const SettingsPage = lazy(() => import("./pages/SettingsPage").then(module => ({ default: module.SettingsPage })));
const SignalsChartsPage = lazy(() => import("./pages/SignalsChartsPage").then(module => ({ default: module.SignalsChartsPage })));
const OrderDrawer = lazy(() => import("./components/OrderDrawer").then(module => ({ default: module.OrderDrawer })));

const NAV_ITEMS: { id: PrimaryPage; icon: typeof LayoutGrid }[] = [
  { id: "workbench", icon: LayoutGrid },
  { id: "signals", icon: CandlestickChart },
  { id: "positions", icon: Briefcase },
  { id: "risk", icon: Shield },
  { id: "research", icon: FlaskConical },
  { id: "settings", icon: SlidersHorizontal },
  { id: "more", icon: MoreHorizontal },
];

const compactNav = window.matchMedia("(max-width: 760px)");
function subscribeNav(onChange: () => void) {
  compactNav.addEventListener("change", onChange);
  return () => compactNav.removeEventListener("change", onChange);
}

const VALID_PAGES = new Set(Object.keys(PAGE_LABELS));
const MORE_GROUPS = [
  { title: "分析与研究", links: [
    { page: "watch", icon: Eye, note: "观察池、候选与市场方向" },
    { page: "research", icon: FlaskConical, note: "回测结果、成本和策略对照" },
  ] },
  { title: "运行与设置", links: [
    { page: "budget", icon: Gauge, note: "账户、保护单、风险额度与通知状态" },
    { page: "settings", icon: SlidersHorizontal, note: "时区、通知、账户连接与自动交易" },
    { page: "settings", icon: Shield, note: "配置历史和交易规则", audit: true },
  ] },
] as const;
const VALID_MARKETS = new Set<Market>(["A_SHARE", "US_STOCK", "COMMODITY", "BTC"]);

function readSafeUrlState(): {
  page: PrimaryPage;
  marketFilter: "ALL" | Market;
  tz: DisplayTimezone;
} {
  if (typeof window === "undefined") {
    return { page: "workbench", marketFilter: "ALL", tz: "Asia/Shanghai" };
  }
  try {
    const params = new URLSearchParams(window.location.search);
    const pRaw = params.get("page") as PrimaryPage | null;
    const mRaw = params.get("market") as Market | null;
    const tzRaw = params.get("tz");
    return {
      page: pRaw && VALID_PAGES.has(pRaw) ? pRaw : "workbench",
      marketFilter: mRaw && VALID_MARKETS.has(mRaw) ? mRaw : "ALL",
      tz: tzRaw === "utc" ? "UTC" : "Asia/Shanghai",
    };
  } catch {
    return { page: "workbench", marketFilter: "ALL", tz: "Asia/Shanghai" };
  }
}

/**
 * Writes ONLY page & non-sensitive filters (market, tz) to browser history.
 * NEVER writes account identifiers, order IDs, intent IDs, credentials, or drafts into the URL!
 */
let historyIndex: number = Number.isInteger(window.history.state?.terminalIndex) ? window.history.state.terminalIndex : 0;
function writeSafeUrlState(
  page: PrimaryPage,
  marketFilter: "ALL" | Market,
  tz: DisplayTimezone,
  replace = false
): void {
  if (typeof window === "undefined") return;
  try {
    const params = new URLSearchParams();
    if (page !== "workbench") params.set("page", page);
    if (page === "signals" && marketFilter !== "ALL") params.set("market", marketFilter);
    if (tz === "UTC") params.set("tz", "utc");
    const qs = params.toString();
    const nextUrl = `${window.location.pathname}${qs ? `?${qs}` : ""}`;
    const same = nextUrl === `${window.location.pathname}${window.location.search}`;
    if (same && window.history.state?.terminalIndex === historyIndex) return;
    if (replace || same) {
      window.history.replaceState({ page, terminalIndex: historyIndex }, "", nextUrl);
    } else {
      window.history.pushState({ page, terminalIndex: historyIndex + 1 }, "", nextUrl);
      historyIndex += 1;
    }
  } catch {
    // Ignore history API restrictions in embedded sandboxes
  }
}

export default function App() {
  const mobile = useSyncExternalStore(subscribeNav, () => compactNav.matches);
  const initialUrl = useMemo(() => readSafeUrlState(), []);

  const [liveView, setLiveView] = useState(false);
  const [page, setPage] = useState<PrimaryPage>(initialUrl.page);
  const [tz, setTz] = useState<DisplayTimezone>(initialUrl.tz);
  const [navContext, setNavContext] = useState<CrossPageContext | null>(null);

  useEffect(() => {
    document.title = (liveView ? "OKX 实盘待确认" : PAGE_LABELS[page].full) + " · YC 量化终端";
  }, [page, liveView]);

  const [scanning, setScanning] = useState(false);
  const [pushOnScan, setPushOnScan] = useState(false);
  const [clockNow, setClockNow] = useState(() => Date.now());
  const [authInfo, setAuthInfo] = useState<{ auth_enabled: boolean; username: string | null }>({
    auth_enabled: false,
    username: null,
  });

  // Per-page in-memory persistent state (survives page switching!)
  const [signalsState, setSignalsState] = useState<SignalsPageState>({
    marketFilter: initialUrl.marketFilter,
    showBlocked: false,
    selectedMarket: initialUrl.marketFilter !== "ALL" ? initialUrl.marketFilter : "BTC",
    selectedSymbol: "",
    viewMode: "signals",
    inspectMarket: "A_SHARE",
    inspectJobId: null,
    showMA: true,
    showMarkers: true,
    policyOpen: false,
    listScrollTop: 0,
  });

  const [positionsState, setPositionsState] = useState<PositionsPageState>({
    marketFilter: "ALL",
    expandedKey: null,
    focusInstId: null,
    focusDirection: null,
    focusClOrdId: null,
    activityFilter: { venue: "ALL", query: "" },
    showClosed: false,
  });

  const [riskState, setRiskState] = useState<RiskPageState>({
    focusSection: null,
    focusSymbol: null,
    focusDirection: null,
    showResolved: false,
  });

  const [researchState, setResearchState] = useState<ResearchPageState>({
    start: "2022-01-01",
    end: "2026-12-10",
    venue: "demo",
    exitMode: "MA20_TRAILING",
    subTab: "attribution",
  });

  const [settingsState, setSettingsState] = useState<SettingsPageState>({
    subTab: "notifications",
  });

  const [orderSeed, setOrderSeed] = useState<OrderDrawerSeed | null>(null);
  const [toast, setToast] = useState<{ msg: string; isError?: boolean } | null>(null);

  const [finding, setFinding] = useState(false);
  const dismissOrder = useCallback(() => setOrderSeed(null), []);
  const dismissSensitive = useCallback(() => {
    setFinding(false);
    setOrderSeed(null);
  }, []);
  const { data, snapshotState, lastSuccessAt, snapshotError, retryingSnapshot, loadSnapshot } = useSnapshot(dismissSensitive);

  useEffect(() => {
    const openFinder = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.altKey || event.shiftKey ||
          !(event.metaKey || event.ctrlKey) || event.key.toLowerCase() !== "k" ||
          snapshotState !== "READY" || liveView || orderSeed || document.querySelector('[aria-modal="true"]')) return;
      event.preventDefault();
      setFinding(true);
    };
    window.addEventListener("keydown", openFinder);
    return () => window.removeEventListener("keydown", openFinder);
  }, [snapshotState, orderSeed, liveView]);
  const quickBlockLock = useRef(false);
  const [blockingNew, setBlockingNew] = useState(false);
  const scanLock = useRef(false);
  const pageTitleRef = useRef<HTMLHeadingElement | null>(null);
  const scrollAndFocusMemRef = useRef<
    Partial<Record<PrimaryPage, { scrollY: number; triggerEl: HTMLElement | null }>>
  >({});

  const showToast = useCallback((msg: string, isError = false) => {
    setToast({ msg, isError });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(null), 4500);
    return () => window.clearTimeout(t);
  }, [toast]);

  // 15-second local clock tick so >5m reconcile staleness updates independently even between polls
  useEffect(() => {
    const t = window.setInterval(() => setClockNow(Date.now()), 15_000);
    return () => window.clearInterval(t);
  }, []);

  useEffect(() => {
    api.getAuthStatus().then(a => setAuthInfo({ auth_enabled: a.auth_enabled, username: a.username })).catch(() => {});
  }, []);

  useEffect(() => { setClockNow(Date.now()); }, [lastSuccessAt]);

  // Sync non-sensitive URL parameters when page / signals marketFilter / tz changes
  useEffect(() => {
    writeSafeUrlState(page, signalsState.marketFilter, tz, true);
  }, [page, signalsState.marketFilter, tz]);

  // Draft contents (including credentials) never leave the local form.
  const settingsDirty = useRef(false);
  const setSettingsDirty = useCallback((changed: boolean) => { settingsDirty.current = changed; }, []);
  const canLeaveSettings = useCallback((target?: PrimaryPage) => {
    if (target === "settings" || !settingsDirty.current) return true;
    if (!window.confirm("设置中有尚未保存的修改。离开将丢弃这些修改，确定离开吗？")) return false;
    return true;
  }, []);

  // Browser Back / Forward restoration
  useEffect(() => {
    const onPopState = (event: PopStateEvent) => {
      const next = readSafeUrlState();
      const step = event.state?.terminalIndex;
      if (!canLeaveSettings(next.page)) {
        if (Number.isInteger(step) && step !== historyIndex) window.history.go(historyIndex - step);
        else writeSafeUrlState(page, signalsState.marketFilter, tz);
        return;
      }
      if (Number.isInteger(step)) historyIndex = step;
      setFinding(false);
      setPage(next.page);
      setTz(next.tz);
      setNavContext(null);
      setOrderSeed(null);
      if (next.page === "signals") {
        setSignalsState((prev) => prev.marketFilter === next.marketFilter ? prev :
          selectMarket(prev, next.marketFilter, data?.entry_signals ?? []));
      }
      const saved = scrollAndFocusMemRef.current[next.page];
      window.requestAnimationFrame(() => {
        window.scrollTo(0, saved?.scrollY ?? 0);
      });
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [data, page, signalsState.marketFilter, tz, canLeaveSettings]);

  // Unified Navigate with Cross-Page Context, Scroll Memory & Focus Move
  const handleNavigate = useCallback(
    (nextPage: PrimaryPage, ctx?: CrossPageContext) => {
      if (!canLeaveSettings(nextPage)) return;
      if (nextPage === "positions" && ctx?.section === "oms") nextPage = "orders";
      scrollAndFocusMemRef.current[page] = {
        scrollY: typeof window !== "undefined" ? window.scrollY : 0,
        triggerEl:
          typeof document !== "undefined" ? (document.activeElement as HTMLElement | null) : null,
      };

      const enrichedCtx: CrossPageContext | null = ctx
        ? {
            ...ctx,
            originPage: ctx.originPage || (nextPage !== page ? page : undefined),
            originLabel:
              ctx.originLabel || (nextPage !== page ? PAGE_LABELS[page].full : undefined),
            navigatedAt: Date.now(),
          }
        : null;

      setNavContext(enrichedCtx);

      // Apply target context into destination page's persistent memory state
      if (nextPage === "signals" && ctx) {
        if (ctx.section === "scan_job") {
          setSignalsState((prev) => ({
            ...prev,
            viewMode: "scan_job",
            inspectMarket: ctx.market || prev.inspectMarket,
            inspectJobId: ctx.jobId || null,
          }));
        } else {
          setSignalsState((prev) => {
            const next = { ...prev, viewMode: "signals" as const };
            if (!ctx.symbol || !ctx.market) {
              return selectMarket(next, ctx.market ?? "ALL", data?.entry_signals ?? []);
            }
            return {
              ...next,
              marketFilter: ctx.market,
              selectedMarket: ctx.market,
              selectedSymbol: ctx.symbol,
              listSearch: "",
              listScrollTop: 0,
              selectedDirection: ctx.direction,
              selectedSignalDate: ctx.signalDate,
            };
          });
        }
      } else if (nextPage === "activity") {
        setPositionsState(prev => ({
          ...prev,
          activityFilter: {
            venue: ctx?.market ? (ctx.market === "A_SHARE" ? "AS01" : "OKX") : "ALL",
            query: ctx?.symbol ?? "",
            signalMarket: ctx?.market,
            signalDate: ctx?.signalDate,
          },
        }));
      } else if (nextPage === "positions" || nextPage === "orders") {
        setPositionsState((prev) => ({
          ...prev,
          focusInstId: ctx?.instId || (ctx?.market && ctx.market !== "A_SHARE" && ctx.symbol
            ? resolveDefaultInstId(ctx.market, ctx.symbol) : null),
          focusDirection: ctx?.direction || null,
          focusClOrdId: ctx?.clOrdId || null,
        }));
      } else if (nextPage === "risk" && ctx) {
        setRiskState((prev) => ({
          ...prev,
          focusSection: ctx.section || null,
          focusSymbol: ctx.instId || ctx.symbol || null,
          focusDirection: ctx.direction || null,
        }));
      }

      setPage(nextPage);
      writeSafeUrlState(nextPage, signalsState.marketFilter, tz, false);

      window.requestAnimationFrame(() => {
        if (ctx || nextPage !== page) {
          window.scrollTo(0, 0);
        }
        // A fast keyboard user may already be interacting with the destination.
        if (!document.querySelector("main")?.contains(document.activeElement) ||
            document.activeElement === scrollAndFocusMemRef.current[page]?.triggerEl) {
          pageTitleRef.current?.focus({ preventScroll: true });
        }
      });
    },
    [page, signalsState.marketFilter, tz, data, canLeaveSettings]
  );

  // Return to origin page and restore exact scroll position + trigger button focus!
  const handleReturnOrigin = useCallback(() => {
    const origin = navContext?.originPage || "workbench";
    if (!canLeaveSettings(origin)) return;
    const saved = scrollAndFocusMemRef.current[origin];
    setNavContext(null);
    setPage(origin);
    writeSafeUrlState(origin, signalsState.marketFilter, tz, false);
    window.requestAnimationFrame(() => {
      window.scrollTo(0, saved?.scrollY ?? 0);
      if (saved?.triggerEl && document.contains(saved.triggerEl)) {
        saved.triggerEl.focus({ preventScroll: true });
      } else {
        pageTitleRef.current?.focus({ preventScroll: true });
      }
    });
  }, [navContext?.originPage, signalsState.marketFilter, tz, canLeaveSettings]);

  // Explicit user-initiated market refresh & scan; push_webhooks ONLY when opted in
  const handleRefreshAndScan = async () => {
    if (scanLock.current || snapshotState !== "READY") return;
    scanLock.current = true;
    setScanning(true);
    try {
      const res = await api.triggerScan(true, pushOnScan);
      const snap = await loadSnapshot(true, false);
      if (snap) {
        showToast(
          `已完成行情刷新与扫描：命中 ${res.signals_found} 条信号（${
            pushOnScan ? "已同步推送新预警" : "未触发外部推送"
          }）`
        );
      }
    } catch (e: any) {
      showToast(e?.message || "刷新行情并扫描失败", true);
    } finally {
      scanLock.current = false;
      setScanning(false);
    }
  };

  // Fixed-reachable "禁止新开仓（保留已有持仓）" control — strictly distinct from Emergency Flatten!
  const handleQuickBlockNewOrders = async () => {
    if (quickBlockLock.current || !data) return;
    if (data.kill_switch?.active && snapshotState === "READY") {
      handleNavigate("risk", { section: "kill_switch" });
      showToast("当前已激活禁止新开仓（保留已有持仓），请在风控页核查后人工解除");
      return;
    }
    if (
      !window.confirm(
        "确认激活「禁止新开仓」？\n\n操作范围：暂停自动交易并阻止所有自动与手工新开仓委托，保留已有持仓（不会执行紧急全平）。"
      )
    ) {
      return;
    }
    quickBlockLock.current = true;
    setBlockingNew(true);
    try {
      await api.setKillSwitch(true, "顶部栏手动激活「禁止新开仓」（保留已有持仓）", "BLOCK_NEW_ORDERS");
      showToast("已激活「禁止新开仓」（保留已有持仓，自动交易已暂停）");
      await loadSnapshot(false, false);
    } catch (e: any) {
      showToast(e?.message || "激活禁止新开仓失败", true);
    } finally {
      quickBlockLock.current = false;
      setBlockingNew(false);
    }
  };

  // Single Pure Exception & Status Derivation
  const events = useMemo(
    () =>
      deriveOperationalEvents(
        data,
        snapshotState,
        lastSuccessAt,
        snapshotError,
        tz,
        clockNow
      ),
    [data, snapshotState, lastSuccessAt, snapshotError, tz, clockNow]
  );

  // Seed a newly populated market without replacing a symbol the user is reviewing.
  useEffect(() => {
    if (!data?.entry_signals?.length) return;
    setSignalsState((prev) => prev.selectedSymbol ? prev :
      selectMarket(prev, prev.marketFilter, data.entry_signals));
  }, [data]);

  const isLost = snapshotState === "STALE_LOST" || snapshotState === "INITIAL_ERROR";
  const isDemo = data?.okx_config?.simulated ?? true;
  const inPositions = page === "positions" || page === "activity" || page === "orders";
  const currentNav = inPositions ? "positions" :
    page === "watch" || page === "budget" ? (mobile ? "more" : "workbench") :
    mobile && (page === "research" || page === "settings") ? "more" : page;
  const ksActive = Boolean(data?.kill_switch?.active);
  const approvedSignalsCount = !isLost
    ? (data?.entry_signals || []).filter((s) => s.approved).length
    : 0;

  const enterLive = () => {
    if (!canLeaveSettings()) return;
    setOrderSeed(null);
    setLiveView(true);
    window.scrollTo(0, 0);
  };
  const supervision = data?.manual_live_monitor?.status;
  const issue = supervision && !["MATCHED", "NOT_CONFIGURED"].includes(supervision);
  const exitLive = () => {
    setLiveView(false);
    void loadSnapshot(false);
    window.requestAnimationFrame(() => {
      window.scrollTo(0, 0);
      document.querySelector<HTMLButtonElement>(".mode-switch")?.focus({ preventScroll: true });
    });
  };
  if (liveView && data) return <>
    <LoadBoundary label="实盘确认页" dismiss={exitLive}>
      <Suspense fallback={<LoadingPanel message="正在加载实盘确认页…" />}>
        <ManualLivePage snapshot={data} tz={tz} stale={isLost} onExit={exitLive}
          onRetry={() => void loadSnapshot(false, true)} />
      </Suspense>
    </LoadBoundary>
    {toast && <div className={`toast ${toast.isError ? "error" : ""}`} role="status">{toast.msg}</div>}
  </>;

  return (
    <div className="app-shell" onClickCapture={event => {
      // WebKit does not focus clicked buttons. Remember the opener before the dialog mounts.
      if (event.target instanceof Element) {
        event.target.closest<HTMLButtonElement>('button[aria-haspopup="dialog"]')?.focus({preventScroll: true});
      }
    }}>
      <a className="skip-link" href="#page-title">跳至当前页面</a>
      <header className="top-header">
        <div className="wrap top-header-inner">
          <button
            type="button"
            className="brand"
            onClick={() => handleNavigate("workbench")}
            aria-label="YC 量化终端，返回今日概览"
          >
            <img src="/yc.svg" width="31" height="31" alt="" />
            <span>量化终端</span>
          </button>

          <nav className="primary-nav" aria-label="主导航">
            {NAV_ITEMS.map((item) => {
              if (mobile ? (item.id === "settings" || item.id === "research") : item.id === "more") return null;
              const Icon = item.icon;
              const active = currentNav === item.id;
              const labels = PAGE_LABELS[item.id];
              const badgeCount =
                item.id === "risk" && data
                  ? events.riskBadgeCount
                  : item.id === "signals" && data
                  ? approvedSignalsCount
                  : 0;

              return (
                <button
                  key={item.id}
                  type="button"
                  className="nav-tab"
                  aria-current={active ? "page" : undefined}
                  aria-label={labels.full}
                  aria-description={badgeCount > 0 ? badgeCount + (item.id === "risk" ? " 项待核查" : " 个候选信号") : undefined}
                  onClick={() => handleNavigate(item.id)}
                >
                  <Icon size={16} className="nav-icon" aria-hidden="true" />
                  <span className="nav-full">{labels.full}</span>
                  <span className="nav-short">{labels.short}</span>
                  {badgeCount > 0 && (
                    <span className={`tab-count ${item.id === "risk" ? "danger" : ""}`}
                      data-count={badgeCount} aria-hidden="true" />
                  )}
                </button>
              );
            })}
          </nav>

          <div className="header-ops">
            <span className={"chip current-mode " + (!data || isLost ? "amber" : isDemo ? "blue" : "red")}>
              {!data || isLost ? "环境待核验" : isDemo ? "模拟盘" : "实盘 · 请核对环境"}
            </span>
            {data && !isLost && isDemo && <button className="btn btn-sm mode-switch" type="button"
              aria-label="切换到 OKX 实盘" title="进入实盘逐笔确认页，后台模拟继续运行" onClick={enterLive}>
              <ArrowLeftRight size={14} aria-hidden="true"/> OKX 实盘
            </button>}

            <button
              type="button"
              className={`btn btn-sm ${ksActive && !isLost ? "btn-danger-solid" : "btn-danger"}`}
              disabled={!data || blockingNew}
              onClick={() => void handleQuickBlockNewOrders()}
              title="暂停自动交易并阻止新开仓，保留已有持仓（紧急全平仅在风控页独立确认）"
            >
              <ShieldOff size={13} />
              <span>{blockingNew ? "正在处理…" : ksActive && !isLost ? "已禁止新开仓" : "禁止新开仓"}</span>
            </button>
          </div>
        </div>
      </header>

      {/* Main Content Container */}
      <main className="wrap main-wrap" data-page={page}>
        {/* Page Heading + Timestamp + Return Context + Explicit Read/Scan Controls */}
        <div className="page-heading">
          <div className="page-heading-left">
            <h1 id="page-title" ref={pageTitleRef} tabIndex={-1} style={{ outline: "none" }}>
              {PAGE_LABELS[page].full}
            </h1>
            <span className="snapshot-time">
              {lastSuccessAt ? (
                <>
                  {snapshotState === "STALE_LOST" ? "上次更新 " : "更新于 "}
                  <TimeText value={lastSuccessAt} tz={tz} />
                </>
              ) : (
                "尚未接收快照"
              )}
            </span>
            {navContext?.originPage && navContext.originPage !== page && (
              <button type="button" className="link-btn" onClick={handleReturnOrigin}>
                <ArrowLeft size={14} /> 返回{navContext.originLabel || PAGE_LABELS[navContext.originPage].full}
              </button>
            )}
          </div>

          {snapshotState === "READY" && (
            <div className="page-heading-actions terminal-actions">
              <button type="button" className="btn btn-sm open-finder" aria-label="快速查找" aria-haspopup="dialog"
                aria-keyshortcuts="Control+k Meta+k" title="快速查找标的或页面" onClick={() => setFinding(true)}>
                <Search size={15} /><span>快速查找</span>
                <kbd aria-hidden="true" data-hotkey={/Mac|iPhone|iPad/.test(navigator.platform) ? "⌘ K" : "Ctrl K"} />
              </button>
              {(page === "workbench" || page === "activity" || page === "orders") && (
                <button className="btn btn-sm update-snapshot" disabled={retryingSnapshot} onClick={() => void loadSnapshot(false, true)}>
                  <RefreshCw size={14} className={retryingSnapshot ? "spin" : ""} /> {retryingSnapshot ? "更新中…" : "更新状态"}
                </button>
              )}
            </div>
          )}
        </div>

        {issue && !isLost && isDemo && (
          <section role="alert" className="alert-card">
            <div className="alert-card-body red">
              <strong>{supervision==="PAUSED" ? "实盘已禁止新开仓" :
                supervision==="PENDING_RECONCILIATION" ? "实盘委托待核实，请勿重复下单" :
                supervision==="ORPHANED_BOOK" ? "实盘仍有持仓或未决委托，但凭据已失效" :
                supervision==="ACCESS_BLOCKED" ? "实盘账户权限或模式需要核对" :
                "实盘巡检未通过，请到 OKX 核对持仓和止损"}</strong>
            </div>
            <div className="alert-card-actions">
              <button className="btn btn-sm" type="button" onClick={enterLive}>查看实盘状态</button>
            </div>
          </section>
        )}

        {/* 4-State Snapshot Rendering Branch */}
        {snapshotState === "LOADING" && !data ? (
          <LoadingPanel message="正在读取账户快照…" />
        ) : snapshotState === "INITIAL_ERROR" && !data ? (
          <section className="alert-card" role="alert">
            <div className="alert-card-body red">
              <div>
                <h2>首次获取只读状态快照失败 · 当前无法确认账户与保护单状态</h2>
                <p>
                  失败原因：{snapshotError || "网络或服务端未响应"}。在成功获取只读快照前，已禁用交易写入入口。重试仅请求只读快照，不会触发扫描、推送或委托。
                </p>
              </div>
            </div>
            <div className="alert-card-actions">
              <button
                type="button"
                className="btn btn-danger"
                disabled={retryingSnapshot}
                onClick={() => void loadSnapshot(false, true)}
              >
                <RefreshCw size={13} /> {retryingSnapshot ? "正在重试..." : "重试只读快照"}
              </button>
            </div>
          </section>
        ) : data ? (
          <LoadBoundary key={page} label={PAGE_LABELS[page].full}>
          <Suspense fallback={<LoadingPanel message={"正在加载" + PAGE_LABELS[page].full + "…"} />}>
            {(page === "more" || page === "research") && events.hasActiveAlert && (
              <div style={{ marginBottom: 16 }}>
                <OperationalBanner banner={events.banner} currentPage={page} onNavigate={handleNavigate}
                  onRetrySnapshot={() => void loadSnapshot(false, true)} retrying={retryingSnapshot} />
              </div>
            )}
            {page === "more" && (
              <div className="grid-2 tool-menu">
                {MORE_GROUPS.map(group => (
                  <section className="panel" key={group.title}>
                    <h2>{group.title}</h2>
                    {group.links.map(link => {
                      const audit = "audit" in link;
                      const Icon = link.icon;
                      const label = audit ? "变更记录与规则" : PAGE_LABELS[link.page].full;
                      return (
                        <button className="queue-item" key={label} onClick={() => {
                          if (link.page === "settings") setSettingsState({ subTab: audit ? "audit_rules" : "notifications" });
                          handleNavigate(link.page, {});
                        }}>
                          <span className="tile"><Icon size={18} /></span>
                          <span className="queue-item-main"><b>{label}</b><small>{link.note}</small></span>
                          <ChevronRight size={16} className="muted" />
                        </button>
                      );
                    })}
                  </section>
                ))}
              </div>
            )}
            {(page === "workbench" || page === "budget" || page === "watch") && (
              <WorkbenchPage
                view={page}
                data={data}
                events={events}
                snapshotState={snapshotState}
                tz={tz}
                onNavigate={handleNavigate}
                onOpenOrder={setOrderSeed}
                onRetrySnapshot={() => void loadSnapshot(false, true)}
                retryingSnapshot={retryingSnapshot}
                onRefresh={() => void loadSnapshot(false, false)}
                onToast={showToast}
              />
            )}

            {page === "signals" && (
              <SignalsChartsPage
                data={data}
                events={events}
                snapshotState={snapshotState}
                tz={tz}
                state={signalsState}
                setState={setSignalsState}
                navContext={navContext}
                onClearContext={() => setNavContext(null)}
                onReturnOrigin={handleReturnOrigin}
                onNavigate={handleNavigate}
                onOpenOrder={setOrderSeed}
                onRetrySnapshot={() => void loadSnapshot(false, true)}
                pushOnScan={pushOnScan}
                onChangePushOnScan={setPushOnScan}
                onRunScan={() => void handleRefreshAndScan()}
                scanning={scanning}
              />
            )}

            {inPositions && (
              <PositionsOrdersPage
                view={page}
                updating={retryingSnapshot}
                data={data}
                events={events}
                snapshotState={snapshotState}
                tz={tz}
                state={positionsState}
                setState={setPositionsState}
                navContext={navContext}
                onClearContext={() => setNavContext(null)}
                onReturnOrigin={handleReturnOrigin}
                onNavigate={handleNavigate}
                onOpenOrder={setOrderSeed}
                onRefresh={() => void loadSnapshot(true, true)}
                onRetrySnapshot={() => void loadSnapshot(false, true)}
                onToast={showToast}
              />
            )}

            {page === "risk" && (
              <RiskReconcilePage
                data={data}
                events={events}
                snapshotState={snapshotState}
                lastSuccessAt={lastSuccessAt}
                tz={tz}
                state={riskState}
                setState={setRiskState}
                navContext={navContext}
                onClearContext={() => setNavContext(null)}
                onReturnOrigin={handleReturnOrigin}
                onNavigate={handleNavigate}
                onRefresh={() => void loadSnapshot(true, true)}
                onRetrySnapshot={() => void loadSnapshot(false, true)}
                onToast={showToast}
              />
            )}

            {page === "research" && (
              <ResearchPage
                data={data}
                ready={snapshotState === "READY"}
                tz={tz}
                state={researchState}
                setState={setResearchState}
                onToast={showToast}
              />
            )}

            {page === "settings" && (
              <SettingsPage
                data={data}
                events={events}
                snapshotState={snapshotState}
                tz={tz}
                onChangeTz={setTz}
                pushOnScan={pushOnScan}
                onChangePushOnScan={setPushOnScan}
                authInfo={authInfo}
                state={settingsState}
                onDirtyChange={setSettingsDirty}
                setState={setSettingsState}
                onNavigate={handleNavigate}
                onRefresh={(refreshOkx = false) => void loadSnapshot(refreshOkx, true)}
                onRetrySnapshot={() => void loadSnapshot(false, true)}
                onToast={showToast}
              />
            )}
          </Suspense>
          </LoadBoundary>
        ) : null}

        <footer className="app-footer">
          <span>
            YC 量化终端 · {data?.runtime_meta?.rule_version || "版本待核验"} · 禁止新开仓保留已有持仓，紧急全平仅在风控页单独确认
          </span>
          <span>页面可见时每 30 秒只读更新</span>
          {authInfo.auth_enabled && (
            <button className="btn btn-sm" onClick={async () => {
              try {
                await api.logout();
                window.location.replace("/login");
              } catch {
                showToast("未能确认退出登录，请检查网络后重试。", true);
              }
            }}>
              <LogOut size={12} /> 退出 ({authInfo.username})
            </button>
          )}
        </footer>
      </main>

      {data && finding && snapshotState === "READY" && (
        <QuickFinder data={data} onClose={() => setFinding(false)} onNavigate={handleNavigate} />
      )}

      {/* Shared Safety-Checked Order Drawer */}
      {data && orderSeed && snapshotState === "READY" && (
        <LoadBoundary label="下单预检" dismiss={dismissOrder}>
        <Suspense fallback={<div role="status" className="toast">正在加载下单预检…</div>}>
        <OrderDrawer
          seed={orderSeed}
          snapshot={data}
          okxAllowed={events.effectiveOkxAllowed}
          tz={tz}
          onClose={() => setOrderSeed(null)}
          onSubmitted={(msg) => {
            showToast(msg);
            void loadSnapshot(true, false);
          }}
          onError={(msg) => showToast(msg, true)}
        />
        </Suspense>
        </LoadBoundary>
      )}

      {toast && (
        <div className={`toast ${toast.isError ? "error" : ""}`} role="status">
          {toast.msg}
        </div>
      )}
    </div>
  );
}
