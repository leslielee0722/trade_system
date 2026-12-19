import { useCallback, useEffect, useState } from "react";
import {
  Activity,
  Briefcase,
  CandlestickChart,
  ChevronLeft,
  ChevronRight,
  FlaskConical,
  LogOut,
  Menu,
  RefreshCw,
  Settings,
  ShieldAlert,
  ShieldCheck,
  ShieldOff,
} from "lucide-react";
import { api, type DashboardPayload, type Market } from "./api";
import { OrderDrawer, type OrderDrawerSeed } from "./components/OrderDrawer";
import { PositionsOrdersPage } from "./pages/PositionsOrdersPage";
import { ResearchPage } from "./pages/ResearchPage";
import { RiskReconcilePage } from "./pages/RiskReconcilePage";
import { SettingsPage } from "./pages/SettingsPage";
import { SignalsChartsPage } from "./pages/SignalsChartsPage";
import { type PrimaryPage, WorkbenchPage } from "./pages/WorkbenchPage";
import { fmtTimeShort, RECONCILE_STATUS_META } from "./utils/format";

const NAV_ITEMS: { id: PrimaryPage; label: string; icon: typeof Activity }[] = [
  { id: "workbench", label: "工作台", icon: Activity },
  { id: "signals", label: "信号与图表", icon: CandlestickChart },
  { id: "positions", label: "持仓与订单", icon: Briefcase },
  { id: "risk", label: "风控与对账", icon: ShieldAlert },
  { id: "research", label: "回测与研究", icon: FlaskConical },
  { id: "settings", label: "设置", icon: Settings },
];

export default function App() {
  const [page, setPage] = useState<PrimaryPage>("workbench");
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);

  const [data, setData] = useState<DashboardPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [scanning, setScanning] = useState(false);
  const [pushOnScan, setPushOnScan] = useState(false);
  const [authInfo, setAuthInfo] = useState<{ auth_enabled: boolean; username: string | null }>({
    auth_enabled: false,
    username: null,
  });

  const [focusSymbol, setFocusSymbol] = useState<{ market: Market; symbol: string } | null>(null);
  const [orderSeed, setOrderSeed] = useState<OrderDrawerSeed | null>(null);
  const [toast, setToast] = useState<{ msg: string; isError?: boolean } | null>(null);

  const showToast = useCallback((msg: string, isError = false) => {
    setToast({ msg, isError });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(null), 4500);
    return () => window.clearTimeout(t);
  }, [toast]);

  // Read-only snapshot loader (NEVER triggers a scan or pushes webhooks!)
  const loadSnapshot = useCallback(async (refreshOkx = false) => {
    try {
      const snap = await api.getSnapshot(refreshOkx);
      setData(snap);
      return snap;
    } catch (e: any) {
      showToast(e?.message || "加载只读状态快照失败", true);
      return null;
    } finally {
      setLoading(false);
    }
  }, [showToast]);

  // Initial mount: read-only snapshot first for instant render; if server has zero scan cache yet, run a silent local-cache scan (push_webhooks=false)
  useEffect(() => {
    api.getAuthStatus().then((a) => setAuthInfo({ auth_enabled: a.auth_enabled, username: a.username })).catch(() => {});
    void loadSnapshot(false).then((snap) => {
      if (snap && !snap.has_scan) {
        api.getDashboard(false, true).then(setData).catch(() => {});
      }
    });
  }, [loadSnapshot]);

  // Periodic background polling uses STRICTLY read-only /api/snapshot (never runs scan!)
  useEffect(() => {
    const id = window.setInterval(() => {
      void loadSnapshot(false);
    }, 30_000);
    return () => window.clearInterval(id);
  }, [loadSnapshot]);

  // Explicit user-initiated market refresh & scan; push_webhooks ONLY when explicitly opted in!
  const handleRefreshAndScan = async () => {
    setScanning(true);
    try {
      const res = await api.triggerScan(true, pushOnScan);
      const snap = await loadSnapshot(true);
      if (snap) {
        showToast(
          `已完成行情刷新与扫描：命中 ${res.signals_found} 条信号（${pushOnScan ? "已同步推送新预警" : "未触发外部推送"}）`
        );
      }
    } catch (e: any) {
      showToast(e?.message || "刷新行情并扫描失败", true);
    } finally {
      setScanning(false);
    }
  };

  // Topbar explicit "禁止新开仓（不平已有仓）" button — distinct from Emergency Flatten!
  const handleQuickBlockNewOrders = async () => {
    if (data?.kill_switch?.active) {
      setPage("risk");
      showToast("当前已处于禁止新开仓状态，请在「风控与对账」页核对阻断原因后解除");
      return;
    }
    if (!window.confirm("确认激活「禁止新开仓」？\n\n注意：此操作仅阻止自动与手工新开仓委托并关闭自动交易，不会平掉交易所已有仓位。")) {
      return;
    }
    try {
      await api.setKillSwitch(true, "顶部栏手动点击「禁止新开仓」（不平已有仓）", "BLOCK_NEW_ORDERS");
      showToast("已激活「禁止新开仓」（已有仓位未平，自动交易已暂停）");
      await loadSnapshot(false);
    } catch (e: any) {
      showToast(e?.message || "操作失败", true);
    }
  };

  const handleNavigate = (nextPage: PrimaryPage, sym?: { market: Market; symbol: string }) => {
    if (sym) setFocusSymbol(sym);
    setPage(nextPage);
    setMobileMenuOpen(false);
  };

  const perm = data?.execution_permission;
  const isDemo = data?.okx_config?.simulated ?? true;
  const recStatus = perm?.reconcile_status || data?.last_reconcile?.status || "NEVER_RUN";
  const recMeta = RECONCILE_STATUS_META[recStatus] || RECONCILE_STATUS_META.NEVER_RUN;
  const ksActive = Boolean(data?.kill_switch?.active);
  const safeModeActive = Boolean(data?.safe_mode?.safe_mode);
  const flattenFailed = data?.last_flatten?.status === "FLATTEN_FAILED";

  // Count unresolved risk/blocking items for sidebar badge
  const riskIssueCount =
    (flattenFailed ? 1 : 0) +
    (safeModeActive ? 1 : 0) +
    (ksActive ? 1 : 0) +
    (["MISMATCH", "UNKNOWN", "STALE"].includes(recStatus) ? 1 : 0) +
    (perm?.pending_oms_count ?? 0);

  // Conditional alert banner: ONLY shown when there is an active event requiring operator attention
  let banner: { urgent: boolean; text: string; target: PrimaryPage; cta: string } | null = null;
  if (flattenFailed) {
    banner = {
      urgent: true,
      text: `紧急强平未清零 (FLATTEN_FAILED)：交易所仍残留 ${data?.last_flatten?.remaining_positions_count} 笔仓位，系统持续冻结！`,
      target: "risk",
      cta: "立即处置",
    };
  } else if (safeModeActive) {
    banner = {
      urgent: true,
      text: `安全模式锁定 (${data?.safe_mode?.status})：检测到策略或配置版本变更，自动交易已暂停，请对账确认后解锁。`,
      target: "risk",
      cta: "前往核对解锁",
    };
  } else if (ksActive) {
    banner = {
      urgent: true,
      text: `已激活禁止新开仓 (${data?.kill_switch?.mode || "BLOCK_NEW_ORDERS"})：${data?.kill_switch?.reason || "所有新开仓已被阻断（已有仓位不受影响）"}`,
      target: "risk",
      cta: "查看与解除",
    };
  } else if (recStatus === "MISMATCH" || recStatus === "UNKNOWN") {
    banner = {
      urgent: true,
      text: `对账状态异常 (${recStatus})：${data?.last_reconcile?.summary || recMeta.description}，已禁止向 OKX 账户增仓。`,
      target: "risk",
      cta: "前往处理对账",
    };
  } else if (recStatus === "STALE") {
    banner = {
      urgent: false,
      text: `最近一次 OKX 对账已超过 6 小时（${fmtTimeShort(data?.last_reconcile?.checked_at)}），请重新对账后再提交新委托。`,
      target: "risk",
      cta: "立即对账",
    };
  }

  return (
    <div className="layout-shell">
      {/* Mobile Backdrop */}
      <div
        className={`sidebar-backdrop ${mobileMenuOpen ? "open" : ""}`}
        onClick={() => setMobileMenuOpen(false)}
      />

      {/* Collapsible Left Navigation Sidebar */}
      <aside className={`sidebar ${sidebarCollapsed ? "collapsed" : ""} ${mobileMenuOpen ? "mobile-open" : ""}`}>
        <div className="sidebar-brand">
          <div className="brand-left">
            <div className="brand-badge">YC</div>
            <div className="brand-text">
              <div className="brand-title">YC_Trading</div>
              <div className="brand-sub">{data?.runtime_meta?.rule_version || "v2.3-exec-safety"}</div>
            </div>
          </div>
          <button
            className="btn btn-icon"
            onClick={() => setSidebarCollapsed((v) => !v)}
            aria-label={sidebarCollapsed ? "展开导航栏" : "收起导航栏"}
            title={sidebarCollapsed ? "展开导航栏" : "收起导航栏"}
          >
            {sidebarCollapsed ? <ChevronRight size={14} /> : <ChevronLeft size={14} />}
          </button>
        </div>

        <nav className="sidebar-nav" aria-label="主导航">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const isActive = page === item.id;
            const badgeNum =
              item.id === "risk"
                ? riskIssueCount
                : item.id === "signals"
                ? (data?.entry_signals || []).filter((s) => s.approved).length
                : item.id === "positions"
                ? (data?.position_monitors || []).length
                : 0;
            return (
              <button
                key={item.id}
                className={`nav-item ${isActive ? "active" : ""}`}
                onClick={() => handleNavigate(item.id)}
                title={item.label}
              >
                <span className="nav-item-main">
                  <Icon size={16} style={{ flexShrink: 0 }} />
                  <span className="nav-label">{item.label}</span>
                </span>
                {!sidebarCollapsed && badgeNum > 0 && (
                  <span className={`tab-count ${item.id === "risk" ? "danger" : ""}`}>{badgeNum}</span>
                )}
              </button>
            );
          })}
        </nav>

        <div className="sidebar-footer">
          <div className="sidebar-footer-meta">
            <div>Commit: <span className="mono">{data?.runtime_meta?.deployment_commit || "—"}</span></div>
            <div>Hash: <span className="mono">{data?.runtime_meta?.config_hash || "—"}</span></div>
            <div>Env: <span className="mono">{data?.runtime_meta?.environment || "paper"}</span></div>
          </div>
          {authInfo.auth_enabled && (
            <button
              className="btn btn-sm"
              onClick={async () => {
                await api.logout();
                window.location.replace("/login");
              }}
            >
              <LogOut size={12} /> <span className="nav-label">退出 ({authInfo.username})</span>
            </button>
          )}
        </div>
      </aside>

      {/* Main Column: Slim Topbar + Conditional Alert Banner + Active Page */}
      <div className="content-column">
        <header className="topbar">
          <div className="topbar-group">
            <button
              className="btn btn-icon mobile-menu-btn"
              onClick={() => setMobileMenuOpen(true)}
              aria-label="打开菜单"
            >
              <Menu size={16} />
            </button>

            {/* Fixed Operational Context: Account, Demo/Live, Automation, Reconcile Time */}
            <span className={`badge ${data?.okx_config?.configured ? (isDemo ? "badge-accent" : "badge-danger") : "badge-neutral"}`}>
              {data?.okx_config?.configured ? (isDemo ? "OKX 模拟盘" : "OKX 实盘") : "仅本地账本"}
            </span>
            <span className={`badge ${data?.okx_auto?.enabled ? "badge-ok" : "badge-neutral"}`}>
              自动交易: {data?.okx_auto?.enabled ? "开" : "关"}
            </span>
            <button
              className={`badge ${recMeta.badgeClass}`}
              style={{ cursor: "pointer" }}
              onClick={() => setPage("risk")}
              title="点击进入风控与对账页"
            >
              {recStatus === "MATCHED" ? <ShieldCheck size={11} /> : <ShieldAlert size={11} />}
              对账: {recStatus} · {data?.last_reconcile?.checked_at ? fmtTimeShort(data.last_reconcile.checked_at) : "未核验"}
            </button>
          </div>

          <div className="topbar-group">
            {/* Separated Refresh+Scan vs Explicit Opt-In Push */}
            <label
              style={{ display: "inline-flex", alignItems: "center", gap: 4, fontSize: 11.5, color: "var(--text-2)", cursor: "pointer" }}
              title="默认不勾选：普通查看与刷新绝不触发微信推送"
            >
              <input
                type="checkbox"
                checked={pushOnScan}
                onChange={(e) => setPushOnScan(e.target.checked)}
              />
              同时推送新预警
            </label>
            <button className="btn btn-primary btn-sm" onClick={() => void handleRefreshAndScan()} disabled={scanning}>
              <RefreshCw size={12} /> {scanning ? "扫描中..." : "刷新行情并扫描"}
            </button>
            <button
              className={`btn btn-sm ${ksActive ? "btn-danger-solid" : "btn-danger"}`}
              onClick={() => void handleQuickBlockNewOrders()}
              title="仅禁止新开仓并暂停自动交易，不平已有持仓"
            >
              <ShieldOff size={12} /> {ksActive ? "已禁止新开仓" : "禁止新开仓"}
            </button>
          </div>
        </header>

        {/* Conditional Alert Banner (ONLY shown when pending critical/blocking events exist) */}
        {banner && (
          <div className={`alert-banner ${banner.urgent ? "" : "warn-only"}`} role="alert">
            <span>{banner.text}</span>
            <button className="btn btn-sm" onClick={() => setPage(banner!.target)}>
              {banner.cta}
            </button>
          </div>
        )}

        <main className="main-content">
          {loading || !data ? (
            <div className="card">
              <div className="empty-state">正在加载 YC_Trading 只读状态快照...</div>
            </div>
          ) : (
            <>
              {page === "workbench" && (
                <WorkbenchPage
                  data={data}
                  onNavigate={handleNavigate}
                  onOpenOrder={setOrderSeed}
                  onRunScan={() => void handleRefreshAndScan()}
                  scanning={scanning}
                />
              )}
              {page === "signals" && (
                <SignalsChartsPage
                  data={data}
                  focusSymbol={focusSymbol}
                  onOpenOrder={setOrderSeed}
                  onRunScan={() => void handleRefreshAndScan()}
                  scanning={scanning}
                />
              )}
              {page === "positions" && (
                <PositionsOrdersPage
                  data={data}
                  onOpenOrder={setOrderSeed}
                  onRefresh={() => void loadSnapshot(true)}
                  onToast={showToast}
                />
              )}
              {page === "risk" && (
                <RiskReconcilePage
                  data={data}
                  onRefresh={() => void loadSnapshot(true)}
                  onToast={showToast}
                />
              )}
              {page === "research" && <ResearchPage data={data} onToast={showToast} />}
              {page === "settings" && (
                <SettingsPage
                  data={data}
                  onRefresh={() => void loadSnapshot(true)}
                  onToast={showToast}
                />
              )}
            </>
          )}
        </main>
      </div>

      {/* Unified Safety-Checked Order Drawer */}
      {data && (
        <OrderDrawer
          seed={orderSeed}
          snapshot={data}
          onClose={() => setOrderSeed(null)}
          onSubmitted={(msg) => {
            showToast(msg);
            void loadSnapshot(true);
          }}
          onError={(msg) => showToast(msg, true)}
        />
      )}

      {/* Ephemeral non-critical feedback toast (Critical alerts are ALWAYS pinned in banner & Risk page!) */}
      {toast && <div className={`toast ${toast.isError ? "error" : ""}`}>{toast.msg}</div>}
    </div>
  );
}
