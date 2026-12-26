import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import {
  ArrowLeft,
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
  Shield,
  ShieldOff,
  SlidersHorizontal,
} from "lucide-react";
import { api, type DashboardPayload, type Market } from "./api";
import { OperationalBanner } from "./components/OperationalBanner";
import { OrderDrawer, type OrderDrawerSeed } from "./components/OrderDrawer";
import { TimeText } from "./components/TimeText";
import { PositionsOrdersPage } from "./pages/PositionsOrdersPage";
import { ManualLivePage } from "./pages/ManualLivePage";
import { ResearchPage } from "./pages/ResearchPage";
import { RiskReconcilePage } from "./pages/RiskReconcilePage";
import { SettingsPage } from "./pages/SettingsPage";
import { SignalsChartsPage } from "./pages/SignalsChartsPage";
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
  type SnapshotLoadState,
} from "./types/navigation";
import { deriveOperationalEvents } from "./utils/events";
import { resolveDefaultInstId } from "./utils/format";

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
    if (nextUrl === `${window.location.pathname}${window.location.search}`) return;
    if (replace) {
      window.history.replaceState({ page }, "", nextUrl);
    } else {
      window.history.pushState({ page }, "", nextUrl);
    }
  } catch {
    // Ignore history API restrictions in embedded sandboxes
  }
}

export default function App() {
  const mobile = useSyncExternalStore(subscribeNav, () => compactNav.matches);
  const initialUrl = useMemo(() => readSafeUrlState(), []);

  const [page, setPage] = useState<PrimaryPage>(initialUrl.page);
  const [tz, setTz] = useState<DisplayTimezone>(initialUrl.tz);
  const [navContext, setNavContext] = useState<CrossPageContext | null>(null);

  useEffect(() => {
    document.title = PAGE_LABELS[page].full + " · YC 量化终端";
  }, [page]);

  // 4-State Snapshot Machine: LOADING | READY | INITIAL_ERROR | STALE_LOST
  const [data, setData] = useState<DashboardPayload | null>(null);
  const [snapshotState, setSnapshotState] = useState<SnapshotLoadState>("LOADING");
  const [snapshotError, setSnapshotError] = useState("");
  const [lastSuccessAt, setLastSuccessAt] = useState<string | null>(null);
  const [retryingSnapshot, setRetryingSnapshot] = useState(false);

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
  const [liveView, setLiveView] = useState(false);
  const [toast, setToast] = useState<{ msg: string; isError?: boolean } | null>(null);

  const snapshotReqSeqRef = useRef(0);
  const hasLoadedDataRef = useRef(false);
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

  // Strictly read-only snapshot loader with monotonic request sequence guard (discards late out-of-order responses!)
  const loadSnapshot = useCallback(async (refreshOkx = false, isManualRetry = false) => {
    const seq = ++snapshotReqSeqRef.current;
    if (isManualRetry) setRetryingSnapshot(true);
    try {
      const snap = await api.getSnapshot(refreshOkx);
      if (seq !== snapshotReqSeqRef.current) return null;
      const receivedIso = new Date().toISOString();
      hasLoadedDataRef.current = true;
      setData(snap);
      setLastSuccessAt(receivedIso);
      setSnapshotError("");
      setSnapshotState("READY");
      setClockNow(Date.now());
      return snap;
    } catch (e: any) {
      if (seq !== snapshotReqSeqRef.current) return null;
      const errMsg = e?.message || "无法获取只读状态快照";
      setSnapshotError(errMsg);
      setOrderSeed(null);
      if (!hasLoadedDataRef.current) {
        setSnapshotState("INITIAL_ERROR");
      } else {
        setSnapshotState("STALE_LOST");
      }
      return null;
    } finally {
      if (seq === snapshotReqSeqRef.current) {
        setRetryingSnapshot(false);
      }
    }
  }, []);

  // Initial mount: read-only auth check + read-only snapshot (NEVER starts a scan!)
  useEffect(() => {
    api
      .getAuthStatus()
      .then((a) => setAuthInfo({ auth_enabled: a.auth_enabled, username: a.username }))
      .catch(() => {});
    void loadSnapshot(false, false);
  }, [loadSnapshot]);

  // Periodic 30s strictly read-only polling
  useEffect(() => {
    const id = window.setInterval(() => {
      void loadSnapshot(false, false);
    }, 30_000);
    return () => window.clearInterval(id);
  }, [loadSnapshot]);

  // Sync non-sensitive URL parameters when page / signals marketFilter / tz changes
  useEffect(() => {
    writeSafeUrlState(page, signalsState.marketFilter, tz, true);
  }, [page, signalsState.marketFilter, tz]);

  // Browser Back / Forward restoration
  useEffect(() => {
    const onPopState = () => {
      const next = readSafeUrlState();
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
  }, [data]);

  // Unified Navigate with Cross-Page Context, Scroll Memory & Focus Move
  const handleNavigate = useCallback(
    (nextPage: PrimaryPage, ctx?: CrossPageContext) => {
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
        pageTitleRef.current?.focus({ preventScroll: true });
      });
    },
    [page, signalsState.marketFilter, tz, data]
  );

  // Return to origin page and restore exact scroll position + trigger button focus!
  const handleReturnOrigin = useCallback(() => {
    const origin = navContext?.originPage || "workbench";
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
  }, [navContext?.originPage, signalsState.marketFilter, tz]);

  // Explicit user-initiated market refresh & scan; push_webhooks ONLY when opted in
  const handleRefreshAndScan = async () => {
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
      setScanning(false);
    }
  };

  // Fixed-reachable "禁止新开仓（保留已有持仓）" control — strictly distinct from Emergency Flatten!
  const handleQuickBlockNewOrders = async () => {
    if (data?.kill_switch?.active) {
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
    try {
      await api.setKillSwitch(true, "顶部栏手动激活「禁止新开仓」（保留已有持仓）", "BLOCK_NEW_ORDERS");
      showToast("已激活「禁止新开仓」（保留已有持仓，自动交易已暂停）");
      await loadSnapshot(false, false);
    } catch (e: any) {
      showToast(e?.message || "激活禁止新开仓失败", true);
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

  if (liveView && data) return <>
    <ManualLivePage snapshot={data} stale={isLost} onExit={() => {
      setLiveView(false);
      void loadSnapshot(false);
    }} onFreeze={() => void handleQuickBlockNewOrders()} />
    {toast && <div className={`toast ${toast.isError ? "error" : ""}`} role="status">{toast.msg}</div>}
  </>;

  return (
    <div className="app-shell">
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
            <button className="btn btn-sm mode-switch" type="button" aria-label="切换到 OKX 实盘"
              disabled={!data || isLost || !isDemo} onClick={() => {
                setOrderSeed(null);
                setLiveView(true);
                window.scrollTo(0, 0);
              }}>
              {!data || isLost ? "环境待核验" : isDemo ? "模拟盘 ⇄ 实盘" : "请核对环境"}
            </button>

            <button
              type="button"
              className={`btn btn-sm ${ksActive ? "btn-danger-solid" : "btn-danger"}`}
              disabled={!data || snapshotState === "INITIAL_ERROR"}
              onClick={() => void handleQuickBlockNewOrders()}
              title="暂停自动交易并阻止新开仓，保留已有持仓（紧急全平仅在风控页独立确认）"
            >
              <ShieldOff size={13} />
              <span>{ksActive ? "已禁止新开仓" : "禁止新开仓"}</span>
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

          {(page === "workbench" || page === "activity" || page === "orders") && snapshotState === "READY" && (
            <button className="btn btn-sm" disabled={retryingSnapshot} onClick={() => void loadSnapshot(false, true)}>
              <RefreshCw size={14} /> {retryingSnapshot ? "更新中…" : "更新状态"}
            </button>
          )}
        </div>

        {/* 4-State Snapshot Rendering Branch */}
        {snapshotState === "LOADING" && !data ? (
          <section className="panel" role="status">
            <div className="empty-state">正在读取账户快照…</div>
          </section>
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
          <>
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
                setState={setSettingsState}
                onNavigate={handleNavigate}
                onRefresh={() => void loadSnapshot(true, true)}
                onRetrySnapshot={() => void loadSnapshot(false, true)}
                onToast={showToast}
              />
            )}
          </>
        ) : null}

        <footer className="app-footer">
          <span>
            YC 量化终端 · {data?.runtime_meta?.rule_version || "版本待核验"} · 禁止新开仓保留已有持仓，紧急全平仅在风控页单独确认
          </span>
          <span>每 30 秒只读更新</span>
          {authInfo.auth_enabled && (
            <button className="btn btn-sm" onClick={async () => {
              await api.logout();
              window.location.replace("/login");
            }}>
              <LogOut size={12} /> 退出 ({authInfo.username})
            </button>
          )}
        </footer>
      </main>

      {/* Shared Safety-Checked Order Drawer */}
      {data && snapshotState === "READY" && (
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
      )}

      {toast && (
        <div className={`toast ${toast.isError ? "error" : ""}`} role="status">
          {toast.msg}
        </div>
      )}
    </div>
  );
}
