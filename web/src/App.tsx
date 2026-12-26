import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import {
  ArrowLeft,
  Check,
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
import { LiveConfirmation } from "./components/LiveConfirmation";
import { useManualLive } from "./hooks/useManualLive";
import { DecisionDialog } from "./components/DecisionDialog";
import { LivePositions, LiveRisk, LiveSettings } from "./components/LiveAccountViews";
import { rememberPosition, restorePosition, type PagePosition } from "./utils/history";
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
  type PositionsView,
  type PrimaryPage,
  type ResearchPageState,
  type RiskPageState,
  type SettingsPageState,
  type SignalsPageState,
} from "./types/navigation";
import { deriveOperationalEvents } from "./utils/events";
import { resolveDefaultInstId } from "./utils/format";

const PositionsOrdersPage = lazy(() =>
  import("./pages/PositionsOrdersPage").then((module) => ({ default: module.PositionsOrdersPage })),
);
const ResearchPage = lazy(() =>
  import("./pages/ResearchPage").then((module) => ({ default: module.ResearchPage })),
);
const RiskReconcilePage = lazy(() =>
  import("./pages/RiskReconcilePage").then((module) => ({ default: module.RiskReconcilePage })),
);
const SettingsPage = lazy(() =>
  import("./pages/SettingsPage").then((module) => ({ default: module.SettingsPage })),
);
const SignalsChartsPage = lazy(() =>
  import("./pages/SignalsChartsPage").then((module) => ({ default: module.SignalsChartsPage })),
);
const OrderDrawer = lazy(() =>
  import("./components/OrderDrawer").then((module) => ({ default: module.OrderDrawer })),
);

const LIVE_WARNINGS = new Map([
  ["PAUSED", "实盘已禁止新开仓"],
  ["EXCHANGE_LIQUIDATION", "实盘发生强平，已暂停开仓。请到 OKX 核查持仓历史和止损"],
  ["EXCHANGE_LIQUIDATION_PENALTY", "实盘出现强平罚金，已暂停开仓。请到 OKX 核查完整减仓记录"],
  ["EXCHANGE_ADL", "实盘发生自动减仓，已暂停开仓。请到 OKX 核实成交和剩余仓位"],
  ["PENDING_RECONCILIATION", "实盘委托待核实，请勿重复下单"],
  ["ORPHANED_BOOK", "实盘仍有持仓或未决委托，但凭据已失效"],
  ["PROTECTION_PENDING", "实盘持仓已变化，当前仓位的保护仍待完整核对"],
  ["SIGNAL_UNAVAILABLE", "实盘信号无法核实，暂停新增仓位。仍可核对已有持仓"],
  ["ACCESS_BLOCKED", "请核对实盘账户权限、资金和交易模式"],
]);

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

const isPositionView = (page: PrimaryPage): page is PositionsView =>
  page === "positions" || page === "activity" || page === "orders";
const VALID_PAGES = new Set(Object.keys(PAGE_LABELS));
const MORE_GROUPS = [
  {
    title: "分析与研究",
    links: [
      { page: "watch", icon: Eye, note: "观察池、候选与市场方向" },
      { page: "research", icon: FlaskConical, note: "回测结果、成本和策略对照" },
    ],
  },
  {
    title: "运行与设置",
    links: [
      { page: "budget", icon: Gauge, note: "账户、保护单、风险额度与通知状态" },
      { page: "settings", icon: SlidersHorizontal, note: "时区、通知、账户连接与自动交易" },
      { page: "settings", icon: Shield, note: "配置历史和交易规则", audit: true },
    ],
  },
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
let historyIndex: number = Number.isInteger(window.history.state?.terminalIndex)
  ? window.history.state.terminalIndex
  : 0;
if (window.history.state?.terminalSheet) {
  // A reload must not leave an invisible sheet above the page.
  try {
    window.history.replaceState({ terminalIndex: historyIndex }, "", window.location.href);
  } catch {
    /* Embedded browsers may prohibit history changes. */
  }
}
function writeSafeUrlState(
  page: PrimaryPage,
  marketFilter: "ALL" | Market,
  tz: DisplayTimezone,
  replace = false,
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
    if (replace && same && window.history.state?.terminalIndex === historyIndex) return;
    if (replace) {
      window.history.replaceState(
        {
          page,
          terminalIndex: historyIndex,
          ...(window.history.state?.terminalSheet ? { terminalSheet: true } : {}),
        },
        "",
        nextUrl,
      );
    } else {
      const entry = { page, terminalIndex: historyIndex + 1 };
      if (window.history.state?.terminalSheet) window.history.replaceState(entry, "", nextUrl);
      else window.history.pushState(entry, "", nextUrl);
      historyIndex += 1;
    }
  } catch {
    // Ignore history API restrictions in embedded sandboxes
  }
}

type DecisionRequest =
  | { type: "switch"; reviewRisk: boolean }
  | { type: "leave"; to: PrimaryPage; context?: CrossPageContext; tab: boolean }
  | { type: "pause" };

interface Visit {
  page: PrimaryPage;
  position: PagePosition;
  context: CrossPageContext | null;
  signals: SignalsPageState;
  positions: PositionsPageState;
  settings: SettingsPageState;
  risk: RiskPageState;
  scanDates: boolean;
}

export default function App() {
  const mobile = useSyncExternalStore(subscribeNav, () => compactNav.matches);
  const initialUrl = useMemo(() => readSafeUrlState(), []);

  const [liveView, setLiveView] = useState(false);
  const [page, setPage] = useState<PrimaryPage>(initialUrl.page);
  const [tz, setTz] = useState<DisplayTimezone>(initialUrl.tz);
  const [scanDates, setScanDates] = useState(false);
  const lastPositionsView = useRef<PositionsView>("positions");
  useEffect(() => {
    if (isPositionView(page)) lastPositionsView.current = page;
  }, [page]);
  const [navContext, setNavContext] = useState<CrossPageContext | null>(null);

  const pageLabel = (id: PrimaryPage) => (id === "activity" && liveView ? "实盘执行记录" : PAGE_LABELS[id].full);
  const currentTitle = pageLabel(page);
  useEffect(() => {
    document.title = currentTitle + (liveView ? " · 实盘 · 真实资金" : " · 模拟盘") + " · YC 量化终端";
  }, [currentTitle, liveView]);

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
    orderFilter: { term: "", filter: "all" },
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
  const [decision, setDecision] = useState<DecisionRequest | null>(null);
  const dismissOrder = useCallback(() => setOrderSeed(null), []);
  const dismissSensitive = useCallback(() => {
    setDecision(null);
    setFinding(false);
    setOrderSeed(null);
  }, []);
  const { data, snapshotState, lastSuccessAt, snapshotError, retryingSnapshot, loadSnapshot } =
    useSnapshot(dismissSensitive);

  useEffect(() => {
    const openFinder = (event: KeyboardEvent) => {
      if (
        event.defaultPrevented ||
        event.isComposing ||
        event.altKey ||
        event.shiftKey ||
        !(event.metaKey || event.ctrlKey) ||
        event.key.toLowerCase() !== "k" ||
        snapshotState !== "READY" ||
        orderSeed ||
        document.querySelector('[aria-modal="true"]')
      )
        return;
      event.preventDefault();
      setFinding(true);
    };
    window.addEventListener("keydown", openFinder);
    return () => window.removeEventListener("keydown", openFinder);
  }, [snapshotState, orderSeed]);
  const quickBlockLock = useRef(false);
  const [blockingNew, setBlockingNew] = useState(false);
  const scanLock = useRef(false);
  const pageTitleRef = useRef<HTMLHeadingElement | null>(null);
  // Only display state lives here. Never retain a password, ticket or order form in history.
  const visits = useRef(new Map<number, Visit>());
  const tabPositions = useRef(new Map<PrimaryPage, PagePosition>());
  const stopRestoring = useRef<() => void>();
  const restore = useCallback((position?: PagePosition) => {
    stopRestoring.current?.();
    stopRestoring.current = restorePosition(position);
  }, []);
  useEffect(() => {
    const before = window.history.scrollRestoration;
    window.history.scrollRestoration = "manual";
    return () => {
      window.history.scrollRestoration = before;
      stopRestoring.current?.();
    };
  }, []);
  const saveVisit = useCallback(() => {
    const position = rememberPosition();
    visits.current.set(historyIndex, {
      page,
      position,
      context: navContext,
      signals: signalsState,
      positions: positionsState,
      settings: settingsState,
      risk: riskState,
      scanDates,
    });
    tabPositions.current.set(page, position);
    if (visits.current.size > 80) visits.current.delete(visits.current.keys().next().value!);
  }, [page, navContext, signalsState, positionsState, settingsState, riskState, scanDates]);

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
    api
      .getAuthStatus()
      .then((a) => setAuthInfo({ auth_enabled: a.auth_enabled, username: a.username }))
      .catch(() => {});
  }, []);

  useEffect(() => {
    setClockNow(Date.now());
  }, [lastSuccessAt]);

  // Sync non-sensitive URL parameters when page / signals marketFilter / tz changes
  useEffect(() => {
    writeSafeUrlState(page, signalsState.marketFilter, tz, true);
  }, [page, signalsState.marketFilter, tz]);

  // Draft contents (including credentials) never leave the local form.
  const settingsDirty = useRef(false);
  const [savingSettings, setSavingSettings] = useState(false);
  const setSettingsDirty = useCallback((changed: boolean, saving = false) => {
    settingsDirty.current = changed;
    setSavingSettings(saving);
  }, []);
  const canLeaveSettings = useCallback(
    (target?: PrimaryPage, ctx?: CrossPageContext, tab = false, browser = false, reviewRisk = false) => {
      if (target === "settings") return true;
      if (savingSettings) {
        showToast("正在保存设置，请等待核对完成。");
        return false;
      }
      if (!settingsDirty.current) return true;
      // Popstate has already changed the URL. A synchronous decision keeps the browser's position intact.
      if (browser) return window.confirm("设置尚未保存。离开会放弃修改，确定离开吗？");
      setDecision(target ? { type: "leave", to: target, context: ctx, tab } : { type: "switch", reviewRisk });
      return false;
    },
    [savingSettings, showToast],
  );

  const isLost = snapshotState === "STALE_LOST" || snapshotState === "INITIAL_ERROR";
  const isDemo = data?.okx_config?.simulated === true;
  const switchAccount = (toLive: boolean, reviewRisk = false) => {
    if (
      toLive === liveView ||
      (toLive && (snapshotState !== "READY" || !isDemo)) ||
      !canLeaveSettings(undefined, undefined, false, false, reviewRisk)
    )
      return;
    // Only the supervision alert links to Risk. The selector changes the
    // displayed account in place and never changes engine settings.
    if (reviewRisk && page !== "risk") {
      saveVisit();
      for (const id of visits.current.keys()) if (id > historyIndex) visits.current.delete(id);
    }
    dismissSensitive();
    setToast(null);
    stopRestoring.current?.();
    const clearSignals = (prev: SignalsPageState): SignalsPageState => ({
      ...prev,
      showBlocked: false,
      listScrollTop: 0,
    });
    const cleanPositions: PositionsPageState = {
      activityFilter: { venue: "ALL", query: "" },
      orderFilter: { term: "", filter: "all" },
      focusInstId: null,
      focusDirection: null,
      focusClOrdId: null,
      expandedKey: null,
      showClosed: false,
      marketFilter: "ALL",
    };
    const cleanRisk: RiskPageState = {
      focusSection: null,
      focusSymbol: null,
      focusDirection: null,
      showResolved: false,
    };
    const cleanContext = (ctx: CrossPageContext | null) =>
      ctx?.originPage ? { originPage: ctx.originPage } : null;
    setPositionsState(cleanPositions);
    setRiskState(cleanRisk);
    setNavContext(cleanContext);
    setSignalsState(clearSignals);
    // Keep only the route and market selection from previous screens. Back and Forward
    // can follow the same path, but never restore another account's orders or focus.
    for (const [key, item] of visits.current) {
      visits.current.set(key, {
        ...item,
        signals: clearSignals(item.signals),
        positions: cleanPositions,
        risk: cleanRisk,
        context: cleanContext(item.context),
        position: { y: 0, expanded: [] },
      });
    }
    tabPositions.current.clear();
    setLiveView(toLive);
    if (reviewRisk) {
      if (page !== "risk") {
        setNavContext({ originPage: page, originLabel: pageLabel(page) });
        setPage("risk");
        writeSafeUrlState("risk", signalsState.marketFilter, tz);
      }
      restore();
      return;
    }
    if (!toLive) void loadSnapshot(false);
    window.requestAnimationFrame(() => {
      document
        .querySelector<HTMLButtonElement>('.mode-switch [aria-pressed="true"]')
        ?.focus({ preventScroll: true });
    });
  };
  const live = useManualLive({
    enabled: liveView,
    snapshot: data,
    stale: isLost,
    onExit: () => switchAccount(false),
    onRetry: () => void loadSnapshot(false, true),
  });
  const candidates = live ? live.signals : data?.entry_signals;

  // Back and Forward restore the visited screen. They never change which account is active.
  useEffect(() => {
    const onPopState = (event: PopStateEvent) => {
      const next = readSafeUrlState();
      const step = event.state?.terminalIndex;
      if (step === historyIndex && next.page === page) return; // closing a sheet
      if (!canLeaveSettings(next.page, undefined, false, true)) {
        if (Number.isInteger(step) && step !== historyIndex) window.history.go(historyIndex - step);
        else writeSafeUrlState(page, signalsState.marketFilter, tz, true);
        return;
      }
      saveVisit();
      if (Number.isInteger(step)) historyIndex = step;
      const saved = visits.current.get(historyIndex);
      const visit = saved?.page === next.page ? saved : undefined;
      setFinding(false);
      setOrderSeed(null);
      setPage(next.page);
      setNavContext(visit?.context ?? null);
      if (next.page === "signals") {
        setSignalsState(
          (prev) =>
            visit?.signals ??
            (prev.marketFilter === next.marketFilter
              ? prev
              : selectMarket(prev, next.marketFilter, candidates ?? [])),
        );
      }
      if (visit && isPositionView(next.page)) setPositionsState(visit.positions);
      if (visit && next.page === "workbench") setScanDates(visit.scanDates);
      if (visit && next.page === "risk") setRiskState(visit.risk);
      if (visit && next.page === "settings") setSettingsState(visit.settings);
      restore(visit?.position);
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, [canLeaveSettings, saveVisit, page, signalsState.marketFilter, tz, candidates, restore]);

  const handleNavigate = useCallback(
    (nextPage: PrimaryPage, ctx?: CrossPageContext, tab = false) => {
      if (nextPage === "positions" && ctx?.section === "oms") nextPage = "orders";
      if (!canLeaveSettings(nextPage, ctx, tab)) return;
      const changed = nextPage !== page;
      if (!ctx && !changed) {
        if (tab) restore();
        return;
      }
      saveVisit();
      for (const id of visits.current.keys()) if (id > historyIndex) visits.current.delete(id);
      const changingSegment = !ctx && !tab && isPositionView(page) && isPositionView(nextPage);
      const previousOrigin = navContext?.originPage;
      const origin =
        ctx?.originPage ??
        (changingSegment
          ? previousOrigin && !isPositionView(previousOrigin)
            ? previousOrigin
            : undefined
          : changed && !tab
            ? page
            : undefined);
      setNavContext(
        ctx || origin
          ? {
              ...ctx,
              originPage: origin,
              originLabel: ctx?.originLabel ?? (origin ? pageLabel(origin) : undefined),
              navigatedAt: Date.now(),
            }
          : null,
      );

      if (nextPage === "signals" && ctx) {
        setSignalsState((prev) => {
          if (ctx.section === "scan_job")
            return {
              ...prev,
              viewMode: "scan_job",
              inspectMarket: ctx.market ?? prev.inspectMarket,
              inspectJobId: ctx.jobId ?? null,
            };
          const next = { ...prev, viewMode: "signals" as const };
          if (!ctx.symbol || !ctx.market) return selectMarket(next, ctx.market ?? "ALL", candidates ?? []);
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
      } else if (nextPage === "activity" && ctx) {
        setPositionsState((prev) => ({
          ...prev,
          activityFilter: {
            venue: ctx.market ? (ctx.market === "A_SHARE" ? "AS01" : "OKX") : "ALL",
            query: ctx.receipt?.clOrdId ?? ctx.clOrdId ?? ctx.symbol ?? "",
            receipt: ctx.receipt,
            signalMarket: ctx.market,
            signalDate: ctx.signalDate,
          },
        }));
      } else if (nextPage === "positions" || nextPage === "orders") {
        setPositionsState((prev) => ({
          ...prev,
          focusInstId:
            ctx?.instId ||
            (ctx?.market && ctx.market !== "A_SHARE" && ctx.symbol
              ? resolveDefaultInstId(ctx.market, ctx.symbol)
              : null),
          focusDirection: ctx?.direction ?? null,
          focusClOrdId: ctx?.clOrdId ?? null,
          orderFilter: ctx?.clOrdId
            ? { term: "", filter: "all" }
            : ctx?.pendingOnly
              ? { term: "", filter: "pending" }
              : ctx?.pendingOnly === false
                ? { term: "", filter: "all" }
                : prev.orderFilter,
        }));
      } else if (nextPage === "risk") {
        setRiskState((prev) => ({
          ...prev,
          focusSection: ctx?.section ?? null,
          focusSymbol: ctx?.instId || ctx?.symbol || null,
          focusDirection: ctx?.direction ?? null,
        }));
      }
      setPage(nextPage);
      if (changed) writeSafeUrlState(nextPage, signalsState.marketFilter, tz);
      restore(tab && !ctx ? tabPositions.current.get(nextPage) : undefined);
    },
    [
      page,
      canLeaveSettings,
      saveVisit,
      signalsState.marketFilter,
      candidates,
      tz,
      restore,
      liveView,
      navContext?.originPage,
    ],
  );

  const handleReturnOrigin = useCallback(() => {
    const origin = navContext?.originPage ?? "workbench";
    // Returning from a drill-down can cross a few segmented views in one step.
    for (let id = historyIndex - 1; id >= 0; id--) {
      const previous = visits.current.get(id);
      if (!previous) break;
      if (previous.page === origin) {
        window.history.go(id - historyIndex);
        return;
      }
      if (!isPositionView(previous.page)) break;
    }
    handleNavigate(origin, undefined, true);
  }, [navContext, handleNavigate]);

  // Changing an in-page filter clears the linked record, but keeps the way back.
  const clearTarget = useCallback(
    () =>
      setNavContext((prev) =>
        prev?.originPage ? { originPage: prev.originPage, originLabel: prev.originLabel } : null,
      ),
    [],
  );

  // Explicit user-initiated market refresh & scan; push_webhooks ONLY when opted in
  const handleRefreshAndScan = async () => {
    if (liveView || scanLock.current || snapshotState !== "READY") return;
    scanLock.current = true;
    setScanning(true);
    try {
      const res = await api.triggerScan(true, pushOnScan);
      const snap = await loadSnapshot(true, false);
      if (snap) {
        showToast(
          `已完成行情刷新与扫描：命中 ${res.signals_found} 条信号（${
            pushOnScan ? "已同步推送新预警" : "未触发外部推送"
          }）`,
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
    () => deriveOperationalEvents(data, snapshotState, lastSuccessAt, snapshotError, tz, clockNow),
    [data, snapshotState, lastSuccessAt, snapshotError, tz, clockNow],
  );

  // Keep the user's chart when changing account. A new account can only supply its own candidates.
  useEffect(() => {
    if (!candidates?.length) return;
    setSignalsState((prev) => (prev.selectedSymbol ? prev : selectMarket(prev, prev.marketFilter, candidates)));
  }, [candidates]);

  const inPositions = isPositionView(page);
  const currentNav = inPositions
    ? "positions"
    : page === "watch" || page === "budget"
      ? mobile
        ? "more"
        : "workbench"
      : mobile && (page === "research" || page === "settings")
        ? "more"
        : page;
  const ksActive = Boolean(data?.kill_switch?.active);
  const approvedSignalsCount = isLost ? 0 : (candidates ?? []).filter((s) => s.approved).length;
  const accountUpdated = live ? live.updatedAt : lastSuccessAt;
  const updating = retryingSnapshot || !!live?.reading;
  const refreshAccount = () => void loadSnapshot(false, true);
  const updateDisabled = updating || live?.busy;
  const supervision = data?.manual_live_monitor?.status;
  const promptCount = data?.manual_live_monitor?.candidate_count;
  const remind =
    supervision === "MATCHED" && isDemo && !isLost && !ksActive && !data?.safe_mode?.safe_mode &&
    typeof promptCount === "number" && Number.isSafeInteger(promptCount) && promptCount > 0;
  const issue = supervision && !["MATCHED", "NOT_CONFIGURED"].includes(supervision);
  const liveContext = live && { live, onNavigate: handleNavigate, tz };

  return (
    <div
      className={live ? "app-shell live-desk" : "app-shell"}
      data-account={live ? "live" : isDemo ? "paper" : "unknown"}
      onClickCapture={(event) => {
        // WebKit does not focus clicked buttons. Remember the opener before the dialog mounts.
        if (event.target instanceof Element) {
          event.target
            .closest<HTMLButtonElement>('button[aria-haspopup="dialog"]')
            ?.focus({ preventScroll: true });
        }
      }}
    >
      <a className="skip-link" href="#page-title">
        跳至当前页面
      </a>
      <header className="top-header">
        <div className="wrap top-header-inner">
          <button
            type="button"
            className="brand"
            onClick={() => handleNavigate("workbench", undefined, true)}
            aria-label="YC 量化终端，返回今日概览"
          >
            <img src="/yc.svg" width="31" height="31" alt="" />
            <span>量化终端</span>
          </button>

          <nav className="primary-nav" aria-label="主导航">
            {NAV_ITEMS.map((item) => {
              if (mobile ? item.id === "settings" || item.id === "research" : item.id === "more") return null;
              const Icon = item.icon;
              const active = currentNav === item.id;
              const labels = PAGE_LABELS[item.id];
              const badgeCount =
                item.id === "risk" && data
                  ? live
                    ? Math.max(
                        live.pending.length + (live.desk?.reconcile?.discrepancies?.length ?? 0),
                        Number(live.readable && live.noOpen),
                      )
                    : events.riskBadgeCount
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
                  aria-description={
                    badgeCount > 0 ? badgeCount + (item.id === "risk" ? " 项待核查" : " 个候选信号") : undefined
                  }
                  onClick={() =>
                    handleNavigate(
                      item.id === "positions" && !inPositions ? lastPositionsView.current : item.id,
                      undefined,
                      true,
                    )
                  }
                >
                  <Icon size={16} className="nav-icon" aria-hidden="true" />
                  <span className="nav-full">{labels.full}</span>
                  <span className="nav-short">{labels.short}</span>
                  {badgeCount > 0 && (
                    <span
                      className={`tab-count ${item.id === "risk" ? "danger" : ""}`}
                      data-count={badgeCount}
                      aria-hidden="true"
                    />
                  )}
                </button>
              );
            })}
          </nav>

          <div className="header-ops">
            {live || isDemo ? (
              <div className="mode-switch" role="group" aria-label="交易账户">
                <button
                  type="button"
                  aria-pressed={!live}
                  aria-label={live ? "返回模拟盘" : "模拟盘"}
                  title="查看模拟账户"
                  disabled={live?.busy || blockingNew}
                  onClick={() => {
                    if (live) void live.discard(true);
                  }}
                >
                  {!live && <Check size={13} aria-hidden="true" />}模拟盘
                </button>
                <button
                  type="button"
                  aria-pressed={!!live}
                  aria-label={live ? "OKX 实盘" : "切换到 OKX 实盘"}
                  disabled={!live && (isLost || blockingNew || scanning || savingSettings)}
                  aria-haspopup={!live && page === "settings" && settingsDirty.current ? "dialog" : undefined}
                  title="查看 OKX 实盘，委托需逐笔确认，后台模拟继续运行"
                  onClick={() => switchAccount(true)}
                >
                  {live && <Check size={13} aria-hidden="true" />}实盘
                </button>
              </div>
            ) : (
              <span className="chip amber">{data ? "账户环境已变化" : "环境待核验"}</span>
            )}

            {live ? (
              live.pauseButton
            ) : (
              <button
                type="button"
                className={`btn btn-sm ${ksActive && !isLost ? "btn-danger-solid" : "btn-danger"}`}
                disabled={!data || blockingNew}
                aria-haspopup={ksActive && !isLost ? undefined : "dialog"}
                onClick={() => {
                  if (ksActive && !isLost) void handleQuickBlockNewOrders();
                  else setDecision({ type: "pause" });
                }}
                title="暂停自动交易并阻止新开仓，保留已有持仓（紧急全平仅在风控页独立确认）"
              >
                <ShieldOff size={13} />
                <span>{blockingNew ? "正在处理…" : ksActive && !isLost ? "已禁止新开仓" : "禁止新开仓"}</span>
              </button>
            )}
          </div>
        </div>
      </header>

      {/* Main Content Container */}
      <main className="wrap main-wrap" data-page={page}>
        {/* Page Heading + Timestamp + Return Context + Explicit Read/Scan Controls */}
        <div className="page-heading">
          <div className="page-heading-left">
            {navContext?.originPage && navContext.originPage !== page && (
              <button type="button" className="link-btn back-link" onClick={handleReturnOrigin}>
                <ArrowLeft size={14} /> 返回{navContext.originLabel || pageLabel(navContext.originPage)}
              </button>
            )}
            <div className="title-and-account">
              <h1 id="page-title" ref={pageTitleRef} tabIndex={-1} style={{ outline: "none" }}>
                {currentTitle}
              </h1>
              {live && (
                <span className="live-note" role="status">
                  真实资金<span> · 逐笔确认</span>
                </span>
              )}
            </div>
            <span className="snapshot-time">
              {accountUpdated ? (
                <>
                  {snapshotState === "STALE_LOST" ? "上次更新 " : "更新于 "}
                  <TimeText value={accountUpdated} tz={tz} />
                </>
              ) : live ? (
                live.reading ? (
                  "读取实盘中…"
                ) : (
                  "实盘待核验"
                )
              ) : (
                "尚未接收快照"
              )}
            </span>
          </div>

          {snapshotState === "READY" && (
            <div className="page-heading-actions terminal-actions">
              <button
                type="button"
                className="btn btn-sm open-finder"
                aria-label="快速查找"
                aria-haspopup="dialog"
                aria-keyshortcuts="Control+k Meta+k"
                title="快速查找标的或页面"
                onClick={() => setFinding(true)}
              >
                <Search size={15} />
                <span>快速查找</span>
                <kbd
                  aria-hidden="true"
                  data-hotkey={/Mac|iPhone|iPad/.test(navigator.platform) ? "⌘ K" : "Ctrl K"}
                />
              </button>
              {(page === "workbench" || page === "signals" || inPositions || page === "risk") && (
                <button
                  className="btn btn-sm update-snapshot"
                  title="只读更新当前账户和行情"
                  aria-label={updating ? "更新中…" : "更新状态"}
                  disabled={updateDisabled}
                  onClick={refreshAccount}
                >
                  <RefreshCw size={14} className={updating ? "spin" : ""} />
                  <span>{updating ? "更新中…" : "更新状态"}</span>
                </button>
              )}
            </div>
          )}
        </div>

        {!live && page === "workbench" && remind && (
          <section role="status" className="alert-card live-candidate-note">
            <div className="alert-card-body">
              <strong>OKX 实盘有 {promptCount} 个候选信号待查看</strong>
            </div>
            <div className="alert-card-actions">
              <button
                className="btn btn-sm"
                type="button"
                disabled={blockingNew || snapshotState !== "READY"}
                onClick={() => switchAccount(true)}
              >
                查看实盘信号
              </button>
            </div>
          </section>
        )}

        {!live && issue && !isLost && isDemo && (
          <section role="alert" className="alert-card">
            <div className="alert-card-body red">
              <strong>
                {LIVE_WARNINGS.get(supervision) ?? "实盘巡检未通过，请到 OKX 核对持仓和止损"}
              </strong>
            </div>
            <div className="alert-card-actions">
              <button
                className="btn btn-sm"
                type="button"
                disabled={blockingNew || savingSettings || scanning}
                onClick={() => switchAccount(true, true)}
              >
                查看实盘状态
              </button>
            </div>
          </section>
        )}

        {live?.feedback(
          page === "orders" && positionsState.orderFilter.filter === "pending" && !positionsState.orderFilter.term
            ? undefined
            : () => handleNavigate("orders", { section: "oms", pendingOnly: true }),
          page === "risk" ? undefined : () => handleNavigate("risk", { section: "reconcile" }),
          handleNavigate,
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
                  失败原因：{snapshotError || "网络或服务端未响应"}
                  。在成功获取只读快照前，已禁用交易写入入口。重试仅请求只读快照，不会触发扫描、推送或委托。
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
        ) : data && !live && !isDemo ? (
          <section className="panel account-rows" role="alert">
            <h2>账户环境已变化</h2>
            <p>未能核验独立模拟环境，已停止显示账户与下单入口。请核对连接后再读取状态。</p>
            <button className="btn" disabled={retryingSnapshot} onClick={refreshAccount}>
              重新核验环境
            </button>
          </section>
        ) : data ? (
          <LoadBoundary key={page} label={currentTitle}>
            <Suspense fallback={<LoadingPanel message={"正在加载" + currentTitle + "…"} />}>
              {!live && (page === "more" || page === "research") && events.hasActiveAlert && (
                <div style={{ marginBottom: 16 }}>
                  <OperationalBanner
                    banner={events.banner}
                    currentPage={page}
                    onNavigate={handleNavigate}
                    onRetrySnapshot={() => void loadSnapshot(false, true)}
                    retrying={retryingSnapshot}
                  />
                </div>
              )}
              {page === "more" && (
                <div className="grid-2 tool-menu">
                  {MORE_GROUPS.map((group) => (
                    <section className="panel" key={group.title}>
                      <h2>{group.title}</h2>
                      {group.links.map((link) => {
                        const audit = "audit" in link;
                        const Icon = link.icon;
                        const label = audit ? "变更记录与规则" : PAGE_LABELS[link.page].full;
                        return (
                          <button
                            className="queue-item"
                            key={label}
                            onClick={() => {
                              if (link.page === "settings")
                                setSettingsState({ subTab: audit ? "audit_rules" : "notifications" });
                              handleNavigate(link.page, {});
                            }}
                          >
                            <span className="tile">
                              <Icon size={18} />
                            </span>
                            <span className="queue-item-main">
                              <b>{label}</b>
                              <small>{link.note}</small>
                            </span>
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
                  live={live}
                  scanDates={scanDates}
                  onScanDates={setScanDates}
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
                  live={live}
                  data={data}
                  events={events}
                  snapshotState={snapshotState}
                  tz={tz}
                  state={signalsState}
                  setState={setSignalsState}
                  navContext={navContext}
                  onClearContext={clearTarget}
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

              {inPositions && liveContext && (
                <LivePositions {...liveContext} view={page} state={positionsState} setState={setPositionsState} />
              )}
              {inPositions && !live && (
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
                  onClearContext={clearTarget}
                  onReturnOrigin={handleReturnOrigin}
                  onNavigate={handleNavigate}
                  onOpenOrder={setOrderSeed}
                  onRefresh={() => void loadSnapshot(true, true)}
                  onRetrySnapshot={() => void loadSnapshot(false, true)}
                  onToast={showToast}
                />
              )}

              {page === "risk" && liveContext && <LiveRisk {...liveContext} />}
              {page === "risk" && !live && (
                <RiskReconcilePage
                  data={data}
                  events={events}
                  snapshotState={snapshotState}
                  lastSuccessAt={lastSuccessAt}
                  tz={tz}
                  state={riskState}
                  setState={setRiskState}
                  navContext={navContext}
                  onClearContext={clearTarget}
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

              {page === "settings" && liveContext && (
                <LiveSettings
                  {...liveContext}
                  data={data}
                  state={settingsState}
                  setState={setSettingsState}
                  onChangeTz={setTz}
                />
              )}
              {page === "settings" && !live && (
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
            YC 量化终端 · {data?.runtime_meta?.rule_version || "版本待核验"} ·{" "}
            {live
              ? "切换账户不影响后台模拟。每笔实盘委托都需人工确认。"
              : "禁止新开仓保留已有持仓，紧急全平仅在风控页单独确认"}
          </span>
          <span>{live ? "页面可见时每 10 秒核对实盘状态" : "页面可见时每 30 秒只读更新"}</span>
          {authInfo.auth_enabled && (
            <button
              className="btn btn-sm"
              onClick={async () => {
                try {
                  await api.logout();
                  window.location.replace("/login");
                } catch {
                  showToast("未能确认退出登录，请检查网络后重试。", true);
                }
              }}
            >
              <LogOut size={12} /> 退出 ({authInfo.username})
            </button>
          )}
        </footer>
      </main>

      {data && finding && snapshotState === "READY" && !decision && (
        <QuickFinder live={live} data={data} onClose={() => setFinding(false)} onNavigate={handleNavigate} />
      )}

      {/* Shared Safety-Checked Order Drawer */}
      {decision && (
        <DecisionDialog
          onClose={() => setDecision(null)}
          decision={
            decision.type === "pause"
              ? {
                  title: "禁止新开仓？",
                  detail: "将暂停模拟自动交易，并限制模拟盘和实盘新开仓。已有持仓会保留，不会执行平仓。",
                  action: "禁止新开仓",
                  approve: () => void handleQuickBlockNewOrders(),
                }
              : {
                  title: "要放弃未保存的设置吗？",
                  detail:
                    decision.type === "switch"
                      ? "切换到实盘会清空本页草稿，已保存的设置不变。"
                      : "离开设置会清空本页草稿。可以先返回编辑并保存。",
                  cancel: "继续编辑",
                  action: decision.type === "switch" ? "放弃并切换" : "放弃并离开",
                  approve: () => {
                    if (savingSettings) return;
                    settingsDirty.current = false;
                    if (decision.type === "switch") switchAccount(true, decision.reviewRisk);
                    else handleNavigate(decision.to, decision.context, decision.tab);
                  },
                }
          }
        />
      )}
      {live?.confirmation && <LiveConfirmation {...live.confirmation} />}
      {!live && data && orderSeed && snapshotState === "READY" && (
        <LoadBoundary label="下单预检" dismiss={dismissOrder}>
          <Suspense
            fallback={
              <div role="status" className="toast">
                正在加载下单预检…
              </div>
            }
          >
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
