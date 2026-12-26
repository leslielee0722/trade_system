import { displayCode } from "../utils/labels";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertOctagon,
  ArrowLeft,
  ArrowRight,
  CheckCheck,
  CheckCircle2,
  ChevronRight,
  Database,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Unlock,
} from "lucide-react";
import {
  api,
  type DashboardPayload,
  type DataQualityAuditPayload,
  type Direction,
} from "../api";
import { OperationalBanner } from "../components/OperationalBanner";
import { TimeText } from "../components/TimeText";
import type {
  CrossPageContext,
  DisplayTimezone,
  PrimaryPage,
  RiskPageState,
  SnapshotLoadState,
} from "../types/navigation";
import type { OperationalEventsSummary } from "../utils/events";
import {
  DD_TIER_META,
  FLATTEN_STATUS_META,
  fmtPct,
  instIdToMarketSymbol,
  MARKET_LABELS,
  mergeAlertsByEvent,
  orderEnvironment,
  RECONCILE_STATUS_META,
} from "../utils/format";

interface Props {
  data: DashboardPayload;
  events: OperationalEventsSummary;
  snapshotState: SnapshotLoadState;
  lastSuccessAt: string | null;
  tz: DisplayTimezone;
  state: RiskPageState;
  setState: React.Dispatch<React.SetStateAction<RiskPageState>>;
  navContext: CrossPageContext | null;
  onClearContext: () => void;
  onReturnOrigin: () => void;
  onNavigate: (page: PrimaryPage, ctx?: CrossPageContext) => void;
  onRefresh: () => void;
  onRetrySnapshot: () => void;
  onToast: (msg: string, isError?: boolean) => void;
}

function inferUnlockCondition(reason: string): string {
  if (reason.includes("安全模式") || reason.includes("SAFE_MODE")) {
    return "核实待退出持仓与未确认委托为 0 且对账通过后，在本页点击「解除安全模式」。";
  }
  if (reason.includes("急停") || reason.includes("BLOCK_NEW_ORDERS") || reason.includes("EMERGENCY_FLATTEN")) {
    return "人工确认风险排除后，在本页点击「人工确认解除禁止新开仓」（解除后自动交易仍保持关闭）。";
  }
  if (reason.includes("待处理的退出")) {
    return "核实交易所与本地账本对应持仓已平仓清零，并重新对账。";
  }
  if (reason.includes("待确认委托") || reason.includes("PENDING_RECONCILIATION")) {
    return "前往「持仓与订单」核实委托最终回报并执行一次重新对账。";
  }
  if (reason.includes("差异") || reason.includes("MISMATCH") || reason.includes("过期") || reason.includes("未执行") || reason.includes("UNKNOWN")) {
    return "补齐或修正交易所条件止损单与仓位数量，点击「立即重新对账」直至状态为核对一致且未超 5 分钟。";
  }
  if (reason.includes("未配置") || reason.includes("同步失败")) {
    return "在「设置」页检查 OKX 密钥、代理连通性并通过连通测试，再重新对账。";
  }
  return "消除对应风控触发条件并刷新对账后由服务端自动重算许可。";
}

export function RiskReconcilePage({
  data,
  events,
  snapshotState,
  lastSuccessAt,
  tz,
  state,
  setState,
  navContext,
  onClearContext,
  onReturnOrigin,
  onNavigate,
  onRefresh,
  onRetrySnapshot,
  onToast,
}: Props) {
  const isLost = snapshotState === "STALE_LOST";
  const scope = useRef<HTMLDivElement>(null);
  const actionLock = useRef(false);
  const [busy, setBusy] = useState(false);
  const [flattenOpen, setFlattenOpen] = useState(false);
  const [verifiedScope, setVerifiedScope] = useState("");
  const [flattenNotice, setFlattenNotice] = useState(false);
  const [flattenReason, setFlattenReason] = useState("人工触发紧急撤单全平");
  const [quality, setQuality] = useState<DataQualityAuditPayload | null>(null);
  const [qualityLoading, setQualityLoading] = useState(false);
  const [shadowRep, setShadowRep] = useState<any | null>(null);
  const [readinessRep, setReadinessRep] = useState<any | null>(null);
  const [legacyAudit, setLegacyAudit] = useState<any | null>(null);

  useEffect(() => {
    if (isLost) return;
    let active = true;
    Promise.all([
      api.getShadowReport().catch(() => null),
      api.getReadinessReport().catch(() => null),
      api.getLegacyAudit().catch(() => null),
    ]).then(([sh, rd, leg]) => {
      if (!active) return;
      if (sh) setShadowRep(sh);
      if (rd) setReadinessRep(rd);
      if (leg) setLegacyAudit(leg);
    });
    return () => {
      active = false;
    };
  }, [isLost, data.last_reconcile?.checked_at, data.operations?.scan?.completed_at]);

  const perm = data.execution_permission;
  const rec = data.last_reconcile;
  const recStatus = events.effectiveRecStatus;
  const recMeta = RECONCILE_STATUS_META[recStatus] || RECONCILE_STATUS_META.NEVER_RUN;
  const ks = data.kill_switch;
  const sm = data.safe_mode;
  const pr = data.portfolio_risk;
  const ddMeta = !isLost && pr?.dd_tier ? DD_TIER_META[pr.dd_tier] : null;
  const flatten = data.last_flatten;
  const flattenMeta = flatten
    ? FLATTEN_STATUS_META[flatten.status] || FLATTEN_STATUS_META.FLATTEN_FAILED
    : null;

  const canFlatten = Boolean(!isLost && data.okx_config?.configured && data.okx_config.simulated);
  const flattenScope = JSON.stringify([
    (data.global.okx_positions ?? []).map(pos => [pos.inst_id, pos.direction, pos.quantity]),
    events.pendingOmsCount, events.pendingOmsList.map(order => [order.cl_ord_id, order.state, order.filled_sz]),
    flattenReason,
  ]);
  const flattenConfirm = canFlatten && verifiedScope === flattenScope;
  useEffect(() => {
    if (verifiedScope && !flattenConfirm) {
      setVerifiedScope("");
      setFlattenNotice(true);
    }
  }, [verifiedScope, flattenConfirm]);
  useEffect(() => {
    if (flatten?.status === "FLATTEN_FAILED") setFlattenOpen(true);
  }, [flatten?.status]);

  const { pendingOmsList: pendingOms, pendingOmsCount } = events;

  const coverageRows = events.coverageRows;
  const staleOrUnverified =
    isLost ||
    Boolean(perm?.reconcile_stale) ||
    events.reconcileFreshness.stale ||
    events.reconcileFreshness.unverified;

  // Check if cross-page target record changed ("原记录已变化")
  const recordChangedNotice = useMemo(() => {
    const exp = navContext?.expectedRecordKey;
    if (!exp || isLost) return null;
    if (exp.startsWith("cov:")) {
      const [, inst, dir] = exp.split(":");
      const found = coverageRows.some(
        (c) => c.inst_id.toUpperCase() === inst.toUpperCase() && (!dir || c.direction === dir)
      );
      if (!found) {
        return `原记录已变化：定位的保护核对行 (${inst} ${dir}) 已不在最新对账快照中。`;
      }
    } else if (exp.startsWith("disc:")) {
      const sym = exp.slice(5);
      const found = (rec?.discrepancies || []).some((d) => d.symbol === sym);
      if (!found) {
        return `原记录已变化：对账差异 (${sym}) 已消除或已变更。`;
      }
    } else if (exp === "safe_mode:active" && !sm?.safe_mode) {
      return "原记录已变化：安全模式已处于解除状态。";
    } else if (exp === "kill_switch:active" && !ks?.active) {
      return "原记录已变化：禁止新开仓状态已解除。";
    }
    return null;
  }, [navContext?.expectedRecordKey, isLost, coverageRows, rec?.discrepancies, sm?.safe_mode, ks?.active]);

  // Consolidated Blocking Reasons + Unlock Conditions
  const allBlockingReasons = useMemo(() => {
    const set = new Set<string>();
    for (const r of perm?.blocking_reasons || []) set.add(r);
    for (const r of perm?.local_blocking_reasons || []) set.add(r);
    if (
      data.okx_config?.configured &&
      (events.reconcileFreshness.stale || events.reconcileFreshness.unverified) &&
      !Array.from(set).some((s) => s.includes("过期") || s.includes("对账"))
    ) {
      set.add(
        events.reconcileFreshness.unverified
          ? "对账时间缺失或待核验，已限制 OKX 增仓"
          : `最近一次对账已超过 5 分钟（${events.reconcileFreshness.ageMinutes ?? "?"} 分钟前），已限制 OKX 增仓`
      );
    }
    if (events.protectionConflict && !set.size) set.add("持仓数量或止损保护覆盖待核验，请重新对账");
    if (!set.size && data.okx_config?.configured && !events.effectiveOkxAllowed) {
      set.add("账户执行许可受限，请核对通道、监控状态与对账结果");
    }
    return Array.from(set);
  }, [events.protectionConflict, events.effectiveOkxAllowed, perm?.blocking_reasons, perm?.local_blocking_reasons, data.okx_config?.configured, events.reconcileFreshness]);

  const mergedAlerts = mergeAlertsByEvent(data.alerts || []);
  const visibleAlerts = state.showResolved
    ? mergedAlerts
    : mergedAlerts.filter((g) => g.unresolvedCount > 0);
  const pinnedCritical = mergedAlerts.filter(
    (g) => g.unresolvedCount > 0 && ["CRITICAL", "HIGH"].includes(g.latest.severity)
  );

  // Target contract for step-02 jump ("比对仓位、成交和止损单")
  const primaryCoverageRow = useMemo(() => {
    if (state.focusSymbol) {
      return coverageRows.find(c => (!state.focusDirection || state.focusDirection === c.direction) &&
        (c.inst_id.toUpperCase() === state.focusSymbol!.toUpperCase() ||
          instIdToMarketSymbol(c.inst_id, data).symbol === state.focusSymbol)) ?? null;
    }
    return (
      coverageRows.find((c) => c.protected == null || !c.verified || c.protected < c.contracts) ||
      coverageRows[0] ||
      null
    );
  }, [data, coverageRows, state.focusSymbol, state.focusDirection]);

  useEffect(() => {
    if (isLost || !navContext?.section || recordChangedNotice) return;
    const frame = window.requestAnimationFrame(() => {
      const target = scope.current?.querySelector<HTMLElement>(".card-focus-ring .record-card.active") ??
        scope.current?.querySelector<HTMLElement>(".card-focus-ring");
      if (target) {
        target.tabIndex = -1;
        target.focus({ preventScroll:true });
        target.scrollIntoView({ block:"start" });
      }
    });
    return () => window.cancelAnimationFrame(frame);
  }, [isLost, navContext?.navigatedAt, navContext?.section, recordChangedNotice]);

  const jumpToContractComparison = (instId?: string, direction?: string) => {
    const targetInst = instId || primaryCoverageRow?.inst_id;
    const targetDir = (direction || primaryCoverageRow?.direction || "LONG") as Direction;
    if (targetInst) {
      const parsed = instIdToMarketSymbol(targetInst, data);
      onNavigate("positions", {
        section: "protection",
        market: parsed.market,
        symbol: parsed.symbol,
        instId: targetInst,
        direction: targetDir,
        expectedRecordKey: `pos:${targetInst}:${targetDir}`,
      });
    } else {
      onNavigate("positions", { section: "protection" });
    }
  };

  const runReconcile = async () => {
    if (actionLock.current || isLost) return;
    actionLock.current = true;
    setBusy(true);
    try {
      const r = await api.runReconcile();
      onToast(`对账完成：${displayCode(r.status)} · ${r.summary}`, r.status !== "MATCHED");
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "对账请求失败", true);
    } finally {
      actionLock.current = false;
      setBusy(false);
    }
  };

  const toggleBlockNewOrders = async (active: boolean) => {
    if (actionLock.current || isLost) return;
    if (!window.confirm(active ? "确认禁止新开仓并暂停自动交易？已有持仓将保留。"
      : "确认解除禁止新开仓？解除后可按账户权限手工开仓，自动交易仍保持关闭。")) return;
    actionLock.current = true;
    setBusy(true);
    try {
      await api.setKillSwitch(
        active,
        active
          ? "操作员手动激活禁止新开仓（保留已有持仓）"
          : "操作员在风控页核查后解除禁止新开仓（自动交易仍保持关闭）",
        active ? "BLOCK_NEW_ORDERS" : "NONE"
      );
      onToast(
        active
          ? "已激活「禁止新开仓」（保留已有持仓，自动交易已暂停）"
          : "已解除禁止新开仓；自动交易仍保持关闭，如需开启请前往设置页"
      );
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "更新禁止新开仓状态失败", true);
    } finally {
      actionLock.current = false;
      setBusy(false);
    }
  };

  const handleEmergencyFlatten = async () => {
    if (actionLock.current || !canFlatten || !flattenConfirm || !flattenReason.trim()) return;
    actionLock.current = true;
    setVerifiedScope("");
    setBusy(true);
    try {
      const res = await api.triggerEmergencyFlatten(flattenReason.trim(), false);
      onToast(res.message, res.status !== "FLATTEN_CONFIRMED");
      setVerifiedScope("");
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "紧急平仓结果未确认，请先核对持仓和委托", true);
      onRetrySnapshot();
    } finally {
      actionLock.current = false;
      setBusy(false);
    }
  };

  const handleAckSafeMode = async () => {
    if (actionLock.current || isLost ||
      !window.confirm("确认已核对版本、持仓和保护状态，并解除版本安全模式？自动交易仍需单独开启。")) return;
    actionLock.current = true;
    setBusy(true);
    try {
      await api.ackSafeMode();
      onToast("已确认版本对齐并解除安全模式（自动交易仍需单独手动开启）");
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "解除安全模式失败", true);
    } finally {
      actionLock.current = false;
      setBusy(false);
    }
  };

  const runDataQuality = async () => {
    setQualityLoading(true);
    try {
      const res = await api.getDataQuality();
      setQuality(res);
    } catch (e: any) {
      onToast(e?.message || "数据质量巡检失败", true);
    } finally {
      setQualityLoading(false);
    }
  };

  const updateEvents = async (ids: string[], action: "read" | "resolve") => {
    if (isLost || actionLock.current) return;
    actionLock.current = true;
    setBusy(true);
    try {
      const update = action === "read" ? api.ackAlert : api.resolveAlert;
      const results = await Promise.allSettled(ids.map(id => update(id)));
      const failed = results.filter(r => r.status === "rejected").length;
      if (failed) onToast(`共 ${ids.length} 条事件，${failed} 条未确认更新，请核对最新状态。`, true);
      else onToast(action === "read" ? "已标记已读" : "已标记事件已解决");
      onRetrySnapshot();
    } finally {
      actionLock.current = false;
      setBusy(false);
    }
  };

  return (
    <div className="stack" ref={scope}>
      {/* 1. Primary Unified Event Banner */}
      <OperationalBanner
        banner={events.banner}
        currentPage="risk"
        onNavigate={onNavigate}
        onRetrySnapshot={onRetrySnapshot}
      />

      {/* Target Record Changed Guard */}
      {recordChangedNotice && (
        <div className="warn-box between" role="status">
          <span>{recordChangedNotice}</span>
          <div className="row" style={{ gap: 8 }}>
            {navContext?.originPage && (
              <button type="button" className="btn btn-sm btn-warn" onClick={onReturnOrigin}>
                <ArrowLeft size={13} /> 返回上一页
              </button>
            )}
            <button type="button" className="btn btn-sm" onClick={onClearContext}>
              知道了
            </button>
          </div>
        </div>
      )}

      {/* 2. Unverified Exits (Highest-priority safety check!) */}
      {Boolean(data.pending_exits?.length) && (
        <section
          className={`panel panel-danger ${state.focusSection === "pending_exits" ? "card-focus-ring" : ""}`}
          aria-label="未核实退出持仓"
        >
          <div className="between" style={{ marginBottom: 8 }}>
            <h2>未核实退出 · 本地账本仍保留持仓 ({data.pending_exits!.length})</h2>
            <span className="chip red">增仓已锁定</span>
          </div>
          <p className="muted" style={{ marginBottom: 10 }}>
            以下标的已触发退出条件但尚未确认平仓清零。仅标记告警已读不会解除增仓限制。
          </p>
          {data.pending_exits!.map((p) => (
            <div className="metric-row" key={p.position_id}>
              <strong>
                {MARKET_LABELS[p.market] || p.market} · {p.symbol}
              </strong>
              <div className="row" style={{ gap: 8 }}>
                <span>{p.pending_exit}</span>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() =>
                    onNavigate("positions", {
                      section: "protection",
                      market: p.market,
                      symbol: p.symbol,
                    })
                  }
                >
                  去持仓页核对 <ArrowRight size={12} />
                </button>
              </div>
            </div>
          ))}
        </section>
      )}

      {/* 3. Emergency Flatten Result (Shown prominently at top whenever present) */}
      {flatten && (
        <section
          className={`panel ${flatten.status === "FLATTEN_FAILED" ? "panel-danger" : "panel-warn"} ${
            state.focusSection === "flatten" ? "card-focus-ring" : ""
          }`}
          aria-label="最近紧急全平结果"
        >
          <div className="between" style={{ marginBottom: 8 }}>
            <div className="row" style={{ gap: 8 }}>
              <h2>紧急全平执行结果</h2>
              <span className={`badge ${flattenMeta?.badgeClass || "badge-danger"}`}>
                {flattenMeta?.label || flatten.status}
              </span>
            </div>
            <TimeText value={flatten.executed_at} tz={tz} showRawToggle />
          </div>
          <p style={{ marginBottom: 8 }}>{flatten.message}</p>
          <div className="row" style={{ gap: 10, fontSize: 12.5 }}>
            <span className="chip">发出平仓指令：{flatten.orders_sent}</span>
            <span className={`chip ${(flatten.remaining_positions_count ?? 1) > 0 ? "red" : "green"}`}>
              交易所剩余仓位：{flatten.remaining_positions_count ?? "未核实"}
            </span>
            <span className="chip">复查对账：{flatten.reconcile_status || "未执行"}</span>
          </div>
          {flatten.actions
            ?.filter((a) => a.status === "FAILED")
            .map((a, i) => (
              <div key={i} className="red" style={{ marginTop: 6, fontSize: 12.5 }}>
                • 失败项：{a.inst_id || a.action} — {a.error || "操作未确认"}
              </div>
            ))}
        </section>
      )}

      {/* 4. Core Two-Column Grid: Reconcile & Actual Protection Gaps + All Blockers / Verification Steps */}
      <div className="workbench-grid">
        {/* Left: Reconcile & Actual Stop-Loss Protection Coverage */}
        <section
          className={`panel ${
            !isLost && recStatus === "MISMATCH"
              ? "panel-danger"
              : staleOrUnverified || recStatus !== "MATCHED"
              ? "panel-warn"
              : ""
          } ${state.focusSection === "reconcile" ? "card-focus-ring" : ""}`}
          aria-label="对账与实际保护缺口"
        >
          <div className="between" style={{ marginBottom: 12 }}>
            <div>
              <div className="row" style={{ gap: 8 }}>
                {!staleOrUnverified && recStatus === "MATCHED" ? (
                  <ShieldCheck size={18} className="green" />
                ) : (
                  <ShieldAlert size={18} className={recStatus === "MISMATCH" ? "red" : "amber"} />
                )}
                <h2>对账与实际止损保护缺口</h2>
                <span className={`chip ${isLost ? "amber" : recStatus === "MATCHED" && !staleOrUnverified ? "green" : recStatus === "MISMATCH" ? "red" : "amber"}`}>
                  {isLost ? "快照失联·待核验" : staleOrUnverified && recStatus === "MATCHED" ? "核对已超 5 分钟" : recMeta.label}
                </span>
              </div>
              <small>
                最近对账时间：<TimeText value={rec?.checked_at} tz={tz} showRawToggle />
                {data.operations?.monitor?.checked_at && (
                  <>
                    {" "}
                    · 监控巡检：<TimeText value={data.operations.monitor.checked_at} tz={tz} />
                  </>
                )}
              </small>
            </div>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={busy || isLost}
              onClick={() => void runReconcile()}
            >
              <RefreshCw size={12} /> 立即重新对账
            </button>
          </div>

          {/* Interactive Contract Protection Coverage Rows */}
          {coverageRows.length > 0 ? (
            <div className="queue-list">
              {coverageRows.map((row, idx) => {
                const unknown = isLost || staleOrUnverified || row.protected == null || !(row.contracts > 0);
                const gap =
                  row.protected == null
                    ? null
                    : Number(Math.max(0, row.contracts - row.protected).toPrecision(10));
                const hasGap = unknown || !row.verified || (gap !== null && gap > 0);
                const isTarget =
                  Boolean(state.focusSymbol) && (!state.focusDirection || state.focusDirection === row.direction) &&
                  (row.inst_id.toUpperCase() === state.focusSymbol!.toUpperCase() ||
                    instIdToMarketSymbol(row.inst_id, data).symbol === state.focusSymbol);
                return (
                  <div
                    key={`${row.inst_id}-${row.direction}-${idx}`}
                    className={`record-card ${isTarget ? "active" : ""}`}
                    style={{ marginBottom: 8 }}
                  >
                    <div className="between">
                      <div>
                        <strong>
                          {row.inst_id} · {row.direction === "LONG" ? "多头" : row.direction === "SHORT" ? "空头" : row.direction}
                        </strong>
                        <div className="muted" style={{ fontSize: 12.5 }}>
                          {row.missingReport || row.previousQuantity != null ? "交易所持仓" : "对账持仓"} <span className="mono">{isLost ? "—" : `${row.contracts} 张`}</span>
                          {!isLost && row.previousQuantity != null && <span className="red"> · 上次对账 {row.previousQuantity} 张</span>}
                          {" · "}有效保护{" "}
                          <span className="mono">
                            {isLost
                              ? "—"
                              : row.protected == null
                              ? "未知"
                              : `${row.protected} 张`}
                          </span>
                        </div>
                      </div>
                      <span className={`chip ${unknown ? "amber" : hasGap ? "red" : "green"}`}>
                        {isLost
                          ? "待核验"
                          : row.previousQuantity != null
                          ? "持仓数量已变化"
                          : row.protected == null
                          ? "保护张数待核验"
                          : staleOrUnverified
                          ? gap && gap > 0
                            ? `缺 ${gap} 张·已过期`
                            : "核对已过期"
                          : !row.verified || (gap && gap > 0)
                          ? gap && gap > 0
                            ? `缺 ${gap} 张`
                            : "需复核"
                          : "无缺口"}
                      </span>
                    </div>
                    <div className="between" style={{ paddingTop: 4 }}>
                      <small>
                        {hasGap ? "核查交易所条件止损单、持仓数量及最近成交明细" : "持仓张数与有效止损保护张数一致"}
                      </small>
                      <button
                        type="button"
                        className="link-btn"
                        onClick={() => jumpToContractComparison(row.inst_id, row.direction)}
                      >
                        比对仓位、成交和止损单 <ArrowRight size={14} />
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          ) : (
            <div className="info-box" style={{ marginBottom: 10 }}>
              {isLost
                ? "快照失联，无法核实当前持仓与保护单覆盖。"
                : rec?.summary || recMeta.description}
            </div>
          )}

          {/* Discrepancy Breakdown Table */}
          {!isLost && (rec?.discrepancies || []).length > 0 && (
            <table className="resp-table" style={{ marginTop: 8 }}>
              <thead>
                <tr>
                  <th>标的 / 合约</th>
                  <th>差异类型</th>
                  <th style={{ textAlign: "right" }}>详情与定位</th>
                </tr>
              </thead>
              <tbody>
                {rec!.discrepancies.map((d, idx) => {
                  const isTarget = state.focusSymbol === d.symbol;
                  return (
                    <tr key={`${d.symbol}-${d.type}-${idx}`} className={isTarget ? "row-target-highlight" : ""}>
                      <td>
                        <strong>{d.symbol}</strong>
                      </td>
                      <td data-label="差异类型">
                        <span className="chip red" title={d.type}>{displayCode(d.type)}</span>
                      </td>
                      <td data-label="详情">
                        <div>{d.detail}</div>
                        <button
                          type="button"
                          className="link-btn"
                          onClick={() => jumpToContractComparison(d.symbol)}
                        >
                          查看仓位与委托 <ArrowRight size={13} />
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}

          {/* Pending OMS Orders */}
          {!isLost && pendingOmsCount > 0 && (
            <div className="warn-box" style={{ marginTop: 10 }}>
              <strong>存在 {pendingOmsCount} 笔未确认委托：</strong>
              {pendingOmsCount > pendingOms.length && <p>委托明细不完整，请更新快照后核对。</p>}
              {pendingOms.map((o) => (
                <div key={o.cl_ord_id} className="between" style={{ marginTop: 4, fontSize: 12 }}>
                  <span className="mono">
                    {orderEnvironment(o.simulated)} · {o.cl_ord_id} · {o.inst_id} {displayCode(o.direction)} ({o.filled_sz}/{o.requested_sz})
                  </span>
                  <button
                    type="button"
                    className="link-btn"
                    onClick={() =>
                      onNavigate("positions", {
                        section: "oms",
                        instId: o.inst_id,
                        direction: o.direction as Direction,
                        clOrdId: o.cl_ord_id,
                        expectedRecordKey: `oms:${o.cl_ord_id}`,
                      })
                    }
                  >
                    定位委托 <ArrowRight size={12} />
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>

        {/* Right: Verification Steps + Complete Blocking Reasons & Unlock Conditions */}
        <section className="panel" aria-label="核查步骤与全部阻断原因">
          <h2 style={{ marginBottom: 10 }}>当前限制与处理方法</h2>

          {/* Complete Blocking Reasons & Unlock Conditions */}
          <div style={{ marginTop: 14 }}>
            <strong style={{ fontSize: 13.5 }}>
              当前全部阻断原因与解除条件 ({isLost ? "待核验" : allBlockingReasons.length})
            </strong>
            {isLost ? (
              <div className="warn-box" style={{ marginTop: 8 }}>
                快照失联期间无法确认最新阻断列表；恢复只读快照后展示服务端实时计算的阻断原因。
              </div>
            ) : allBlockingReasons.length === 0 ? (
              <div className="ok-box" style={{ marginTop: 8 }}>
                当前无账户级阻断项。单笔下单仍需通过实时报价、张数步长与必填计划预检。
              </div>
            ) : (
              <div style={{ display: "grid", gap: 8, marginTop: 8 }}>
                {allBlockingReasons.map((reason, idx) => (
                  <div key={idx} className="blocker-box">
                    <div style={{ fontWeight: 600 }}>• 阻断原因：{reason}</div>
                    <div style={{ fontSize: 12, color: "var(--muted)", marginTop: 3 }}>
                      解除条件：{inferUnlockCondition(reason)}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          <details open={isLost || staleOrUnverified || allBlockingReasons.length > 0}>
            <summary>如何核对持仓和恢复交易许可</summary>
          <div className="queue-list">
            <div className="queue-item">
              <div className="queue-item-main">
                <b>01　核实快照与对账时间</b>
                <small>
                  {isLost ? (
                    <>
                      快照已失联（上次成功 <TimeText value={lastSuccessAt} tz={tz} />），请先点击上方「重试只读快照」。
                    </>
                  ) : (
                    <>
                      最近对账 <TimeText value={rec?.checked_at} tz={tz} />
                      {staleOrUnverified ? "（已超 5 分钟或待核验，需重新对账）" : "（5 分钟有效期内）"}
                    </>
                  )}
                </small>
              </div>
              <span className={`chip ${staleOrUnverified ? "amber" : "green"}`}>
                {staleOrUnverified ? "待刷新" : "有效"}
              </span>
            </div>

            <button
              type="button"
              className="queue-item"
              onClick={() => jumpToContractComparison()}
            >
              <div className="queue-item-main">
                <b>02　比对仓位、成交和止损单</b>
                <small>
                  {primaryCoverageRow
                    ? `进入 ${primaryCoverageRow.inst_id} （${displayCode(primaryCoverageRow.direction)}） 持仓核对与委托时间线`
                    : "比对本地账本、OKX 持仓和委托记录"}
                </small>
              </div>
              <ChevronRight size={16} className="muted" />
            </button>

            <div className="queue-item">
              <div className="queue-item-main">
                <b>03　确认最新执行许可</b>
                <small>以重新对账后服务端返回的全部阻断项清零为准；页面绝不乐观放行。</small>
              </div>
              <span className={`chip ${events.effectiveOkxAllowed ? "green" : isLost ? "amber" : "red"}`}>
                {isLost ? "待核验" : events.effectiveOkxAllowed ? "允许" : "已限制"}
              </span>
            </div>
          </div>

          </details>
        </section>
      </div>

      {/* 5. Partitioned Operational Scope Controls: Block New Orders vs Emergency Flatten vs Safe Mode */}
      <div className="grid-3">
        {/* Control 1: Block New Orders (Keeps existing positions!) */}
        <section
          className={`panel ${ks?.active ? "panel-danger" : ""} ${
            state.focusSection === "kill_switch" ? "card-focus-ring" : ""
          }`}
        >
          <div className="between" style={{ marginBottom: 8 }}>
            <h2>① 禁止新开仓</h2>
            <span className={`chip ${isLost ? "amber" : ks?.active ? "red" : "green"}`}>
              {isLost ? "待核验" : ks?.active ? displayCode(ks.mode, "已激活") : "未限制"}
            </span>
          </div>
          <small style={{ display: "block", marginBottom: 10 }}>
            暂停自动交易并阻止自动与手工新开仓，<strong>保留已有持仓</strong>。解除后自动交易仍保持关闭。
          </small>
          {ks?.active && (
            <div className="blocker-box" style={{ marginBottom: 10 }}>
              <div>原因：{ks.reason || "已激活禁止新开仓"}</div>
              <small>更新于：<TimeText value={ks.updated_at} tz={tz} /></small>
            </div>
          )}
          {!ks?.active ? (
            <button
              type="button"
              className="btn btn-danger"
              disabled={busy || isLost}
              onClick={() => void toggleBlockNewOrders(true)}
            >
              立即禁止新开仓（保留已有持仓）
            </button>
          ) : (
            <button
              type="button"
              className="btn btn-success"
              disabled={busy || isLost}
              onClick={() => void toggleBlockNewOrders(false)}
            >
              <Unlock size={13} /> 人工确认解除禁止新开仓
            </button>
          )}
        </section>

        {/* Control 2: Safe Mode & Drawdown Tier */}
        <section
          className={`panel ${sm?.safe_mode ? "panel-warn" : ""} ${
            state.focusSection === "safe_mode" ? "card-focus-ring" : ""
          }`}
        >
          <div className="between" style={{ marginBottom: 8 }}>
            <h2>② 版本安全模式与回撤档位</h2>
            <span className={`chip ${isLost || !sm || sm.safe_mode ? "amber" : "green"}`}>
              {isLost || !sm ? "待核验" : sm.safe_mode ? sm.status : "版本一致"}
            </span>
          </div>
          <div className="metric-row">
            <span>组合回撤档位</span>
            <span className={`badge ${ddMeta?.badgeClass ?? "amber"}`}>{ddMeta?.label ?? "待核验"}</span>
          </div>
          <div className="metric-row">
            <span>当前回撤 / 停机线</span>
            <span className="mono">
              {isLost || pr?.current_drawdown_pct == null ? "—" : fmtPct(-Math.abs(pr.current_drawdown_pct))} / {" "}
              {isLost || pr?.drawdown_halt_pct == null ? "—" : fmtPct(-Math.abs(pr.drawdown_halt_pct))}
            </span>
          </div>
          <div className="metric-row">
            <span>生效版本 / 提交号</span>
            <span className="mono">
              {data.runtime_meta?.rule_version || "—"} · {data.runtime_meta?.deployment_commit || "—"}
            </span>
          </div>
          {sm?.safe_mode && (
            <>
              <div className="warn-box" style={{ marginTop: 8, marginBottom: 8 }}>
                {sm.reason}
              </div>
              <button
                type="button"
                className="btn btn-warn"
                disabled={busy || isLost}
                onClick={() => void handleAckSafeMode()}
              >
                <CheckCircle2 size={13} /> 已核实仓位与对账，解除安全模式
              </button>
            </>
          )}
        </section>

        {/* Control 3: Demo Emergency Flatten (Separate confirmation ONLY on Risk page!) */}
        <section className={`panel ${flatten?.status === "FLATTEN_FAILED" ? "panel-danger" : ""}`}>
          <div className="between" style={{ marginBottom: 8 }}>
            <h2>③ 模拟盘紧急全平</h2>
            <span className="chip amber">高风险独立确认</span>
          </div>
          <small style={{ display: "block", marginBottom: 10 }}>
            仅限已配置的 OKX 模拟盘。撤销全部挂单并市价清零模拟盘持仓，提交后仍须复核剩余仓位与对账。
          </small>
          <details open={flattenOpen} onToggle={e => {
            setFlattenOpen(e.currentTarget.open);
            if (!e.currentTarget.open) {
              setVerifiedScope("");
              setFlattenNotice(false);
            }
          }}>
            <summary>展开紧急全平确认面板</summary>
            <div style={{ display: "grid", gap: 8, marginTop: 8 }}>
              {!canFlatten && (
                <div className="warn-box">当前环境不可用（仅限已连接且未失联的 OKX 模拟盘）。</div>
              )}
              {flattenNotice && <div className="warn-box" role="status">
                账户、持仓、委托或原因已变化，请核对最新信息并重新确认。
              </div>}
              <div className="field">
                <label htmlFor="risk-flatten-reason">紧急全平原因（写入审计日志）</label>
                <input id="risk-flatten-reason"
                  disabled={!canFlatten || busy}
                  value={flattenReason}
                  onChange={(e) => setFlattenReason(e.target.value)}
                />
              </div>
              <label
                style={{
                  display: "flex",
                  gap: 6,
                  alignItems: "center",
                  fontSize: 12.5,
                  color: "var(--amber)",
                }}
              >
                <input
                  type="checkbox"
                  disabled={!canFlatten || busy}
                  checked={flattenConfirm}
                  onChange={(e) => {
                    setVerifiedScope(e.target.checked ? flattenScope : "");
                    setFlattenNotice(false);
                  }}
                />
                确认撤销全部挂单并市价平掉 OKX 模拟盘全部持仓
              </label>
              <button
                type="button"
                className="btn btn-danger-solid"
                disabled={!canFlatten || !flattenConfirm || !flattenReason.trim() || busy}
                onClick={() => void handleEmergencyFlatten()}
              >
                执行模拟盘紧急全平
              </button>
            </div>
          </details>
        </section>
      </div>

      {/* 6. Pinned Critical & Merged Event Timeline */}
      {!isLost && (
        <section className="panel" aria-label="事件与通知">
          <div className="between" style={{ marginBottom: 12 }}>
            <div>
              <div className="row" style={{ gap: 8 }}>
                {pinnedCritical.length > 0 && <AlertOctagon size={16} className="red" />}
                <h2>事件与通知 ({visibleAlerts.length})</h2>
              </div>
              <small>同市场、标的与事件自动合并计数；严格区分「已读」与「已解决」</small>
            </div>
            <label style={{ display: "inline-flex", gap: 6, alignItems: "center", fontSize: 12.5, color: "var(--muted)" }}>
              <input
                type="checkbox"
                checked={state.showResolved}
                onChange={(e) => setState((p) => ({ ...p, showResolved: e.target.checked }))}
              />
              显示已解决事件
            </label>
          </div>

          {visibleAlerts.length === 0 ? (
            <div className="empty-state">当前无待解决告警事件记录。</div>
          ) : (
            <div style={{ display: "grid", gap: 8 }}>
              {visibleAlerts.slice(0, 20).map((g) => (
                <div
                  key={g.key}
                  className="record-card"
                  style={{
                    borderColor:
                      g.unresolvedCount > 0 && ["CRITICAL", "HIGH"].includes(g.latest.severity)
                        ? "var(--red-line)"
                        : undefined,
                  }}
                >
                  <div className="between">
                    <div className="row" style={{ gap: 6 }}>
                      <span
                        className={`chip ${
                          g.latest.severity === "CRITICAL"
                            ? "red"
                            : g.latest.severity === "HIGH"
                            ? "amber"
                            : ""
                        }`}
                      >
                        {displayCode(g.latest.severity)}
                      </span>
                      <strong>{g.latest.title}</strong>
                      {g.count > 1 && <span className="chip blue">合并 ×{g.count}</span>}
                      <span className={`chip ${g.unresolvedCount === 0 ? "green" : "amber"}`}>
                        {g.unresolvedCount === 0
                          ? "已解决"
                          : g.unreadCount === 0
                          ? "已读·未解决"
                          : "未读·未解决"}
                      </span>
                    </div>
                    <div className="row" style={{ gap: 6 }}>
                      {g.unreadCount > 0 && (
                        <button
                          type="button"
                          className="btn btn-sm"
                          disabled={busy}
                          onClick={() => void updateEvents(g.allIds, "read")}
                        >
                          标记已读
                        </button>
                      )}
                      {g.unresolvedCount > 0 && (
                        <button
                          type="button"
                          className="btn btn-success btn-sm"
                          disabled={busy}
                          onClick={() => void updateEvents(g.allIds, "resolve")}
                        >
                          <CheckCheck size={12} /> 标记已解决
                        </button>
                      )}
                    </div>
                  </div>
                  <div style={{ fontSize: 12.5, color: "var(--text-1)", whiteSpace: "pre-line" }}>
                    {g.latest.message}
                  </div>
                  <small>
                    {displayCode(g.latest.market)} · {g.latest.symbol} · <TimeText value={g.latest.created_at} tz={tz} />
                  </small>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* 7. Preserved Evidence: G1/G2 Shadow & Readiness Gates, Historical Frozen Legacy Audit & Data Quality */}
      {!isLost && (
        <details
          className="panel-disclosure"
          open={
            state.focusSection === "legacy" ||
            Boolean(shadowRep && (!shadowRep.shadow_acceptance_met || shadowRep.controlled_g1_evidence?.status !== "OK"))
          }
        >
          <summary>
            展开 G1/G2 准入证据、历史冻结遗留疑点与行情数据质量巡检
          </summary>

          <div className="stack" style={{ marginTop: 6 }}>
            {/* G1 / G2 Formal Shadow & Readiness Gate */}
            {(shadowRep || readinessRep) && (
              <div className="record-card">
                <div className="between">
                  <strong>正式影子观察与准入门禁（G1 / G2）</strong>
                  <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                    {shadowRep && (
                      <span className={`chip ${shadowRep.batch_kind === "FORMAL_SHADOW" ? "blue" : "amber"}`}>
                        {shadowRep.batch_kind === "FORMAL_SHADOW" ? "正式批次" : "仅诊断采集"}
                      </span>
                    )}
                    {shadowRep?.controlled_g1_evidence && (
                      <span
                        className={`chip ${
                          shadowRep.controlled_g1_evidence.status === "OK" ? "green" : "red"
                        }`}
                      >
                        受控 G1 证据：{shadowRep.controlled_g1_evidence.status}
                      </span>
                    )}
                    {readinessRep?.overall_recommendation && (
                      <span className="chip">{readinessRep.overall_recommendation}</span>
                    )}
                  </div>
                </div>

                {shadowRep &&
                  (shadowRep.batch_kind !== "FORMAL_SHADOW" ||
                    shadowRep.controlled_g1_evidence?.status !== "OK") && (
                    <div className="warn-box" role="status" data-testid="g1-readonly-diagnostic-notice">
                      <strong>只读诊断提示（G1 准入证据不足）：</strong>
                      <div style={{ marginTop: 4 }}>
                        当前配置仅作只读诊断采集。即便部分单市场已完成诊断回放（零差异），亦不代表四市场整体覆盖完整；在补齐覆盖全部启用市场的新受控 G1 证据并正式立项前，系统保持只读提示、不累计 30 天正式观察资格且禁止开启自动交易。
                        {shadowRep.controlled_g1_evidence?.reason ? `（当前状态：${shadowRep.controlled_g1_evidence.reason}）` : ""}
                      </div>
                    </div>
                  )}

                {shadowRep && (
                  <div style={{ display: "grid", gap: 6, fontSize: 12.5 }}>
                    <div className="muted">
                      批次：<span className="mono">{shadowRep.batch_id}</span>
                      {shadowRep.batch_metadata?.g1_approved_at_utc && (
                        <>
                          {" "}
                          · G1 获准：<TimeText value={shadowRep.batch_metadata.g1_approved_at_utc} tz={tz} assumeUtc />
                        </>
                      )}
                      {shadowRep.batch_metadata?.g1_evidence_expires_at_utc && (
                        <>
                          {" "}
                          · 证据有效期至：
                          <TimeText value={shadowRep.batch_metadata.g1_evidence_expires_at_utc} tz={tz} assumeUtc />（剩余{" "}
                          {shadowRep.batch_metadata.g1_evidence_days_remaining ?? "?"} 天）
                        </>
                      )}
                    </div>
                    <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                      <span className="chip">
                        自然日：{shadowRep.observation_progress?.natural_calendar_span_days ?? shadowRep.observation_progress?.calendar_span_days ?? 0} /{" "}
                        {shadowRep.observation_progress?.required_calendar_days ?? 30}
                      </span>
                      <span className="chip">
                        A 股交易日：{shadowRep.observation_progress?.a_share_trading_days ?? 0} /{" "}
                        {shadowRep.observation_progress?.required_a_share_days ?? 20}
                      </span>
                      <span className="chip">
                        美股交易日：{shadowRep.observation_progress?.us_trading_days ?? 0} /{" "}
                        {shadowRep.observation_progress?.required_us_days ?? 20}
                      </span>
                      <span className="chip">
                        大宗商品窗口：{shadowRep.observation_progress?.commodity_daily_windows ?? 0} /{" "}
                        {shadowRep.observation_progress?.required_commodity_days ?? 30}
                      </span>
                      <span className="chip">
                        BTC 日窗口：{shadowRep.observation_progress?.btc_daily_windows ?? 0} /{" "}
                        {shadowRep.observation_progress?.required_btc_days ?? 30}
                      </span>
                      {shadowRep.markets && (
                        <span
                          className="chip amber"
                          data-testid="partial-market-replay-summary"
                          style={{ whiteSpace: "normal", maxWidth: "100%", height: "auto", lineHeight: 1.4 }}
                        >
                          单市场回放：
                          {
                            Object.values(shadowRep.markets as Record<string, any>).filter(
                              (m: any) =>
                                m &&
                                m.status !== "NOT_APPLICABLE" &&
                                Number(m.expected_windows ?? 0) > 0 &&
                                Number(m.still_missing ?? 1) === 0 &&
                                Number(m.unverified_windows ?? 0) === 0
                            ).length
                          }{" "}
                          /{" "}
                          {
                            Object.values(shadowRep.markets as Record<string, any>).filter(
                              (m: any) => m && m.status !== "NOT_APPLICABLE"
                            ).length
                          }{" "}
                          已核验（部分≠全覆盖）
                        </span>
                      )}
                      <span className={`chip ${shadowRep.shadow_acceptance_met ? "green" : "amber"}`}>
                        T44 验收：{shadowRep.shadow_acceptance_met ? "通过" : "未通过"}
                      </span>
                    </div>
                    {Array.isArray(shadowRep.acceptance_blocking_reasons) &&
                      shadowRep.acceptance_blocking_reasons.length > 0 && (
                        <div className="warn-box">
                          <strong>T44 / G2 阻断原因：</strong>
                          <ul style={{ marginLeft: 18, marginTop: 4 }}>
                            {shadowRep.acceptance_blocking_reasons.map((r: string, i: number) => (
                              <li key={i}>{r}</li>
                            ))}
                          </ul>
                        </div>
                      )}
                  </div>
                )}

                {Array.isArray(readinessRep?.gates) && readinessRep.gates.length > 0 && (
                  <table className="resp-table">
                    <thead>
                      <tr>
                        <th>门禁阶段</th>
                        <th>状态</th>
                        <th style={{ textAlign: "right" }}>阻断或缺失说明</th>
                      </tr>
                    </thead>
                    <tbody>
                      {readinessRep.gates.map((g: any) => (
                        <tr key={g.gate}>
                          <td className="mono">{g.gate}</td>
                          <td data-label="状态">
                            <span
                              className={`chip ${
                                g.status === "PASSED" ? "green" : g.status === "FAILED" ? "red" : "amber"
                              }`}
                            >
                              {displayCode(g.status)}
                            </span>
                          </td>
                          <td data-label="说明">{g.failure_reason || "无"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            )}

            {/* Historical Frozen Doubts / Legacy Position Audit (T03 / F05) */}
            {legacyAudit && (
              <div className="record-card">
                <div className="between">
                  <strong>历史遗留仓位与冻结疑点核查 (T03)</strong>
                  <span className={`chip ${legacyAudit.blocks_release ? "red" : "green"}`}>
                    {legacyAudit.blocks_release ? "存在阻断发布疑点" : "已归档只读审计"}
                  </span>
                </div>
                <small>
                  审计时间：<TimeText value={legacyAudit.audited_at_utc} tz={tz} assumeUtc /> · 历史仓位{" "}
                  {legacyAudit.positions?.length ?? 0} 笔 · 账本调整记录 {legacyAudit.adjustments?.length ?? 0} 条
                </small>
                {Array.isArray(legacyAudit.positions) &&
                  legacyAudit.positions.map((lp: any, idx: number) => (
                    <div key={lp.position_id || idx} className="metric-row">
                      <span>
                        <strong>{lp.symbol || lp.position_id}</strong> · {lp.verdict || lp.status || "已审计"}
                      </span>
                      <span className="muted">{lp.summary || lp.notes || "只读保留原始账本记录"}</span>
                    </div>
                  ))}
              </div>
            )}

            {/* Data Quality & Lineage Audit */}
            <div className="record-card">
              <div className="between">
                <div className="row" style={{ gap: 8 }}>
                  <Database size={15} />
                  <strong>行情数据质量与血缘巡检</strong>
                </div>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={qualityLoading}
                  onClick={() => void runDataQuality()}
                >
                  <RefreshCw size={12} /> {qualityLoading ? "巡检中..." : "执行数据质量检查"}
                </button>
              </div>

              {quality && (
                <div>
                  <div className="row" style={{ gap: 8, margin: "8px 0" }}>
                    <span
                      className={`chip ${
                        quality.overall_status === "HEALTHY"
                          ? "green"
                          : quality.overall_status === "WARNING"
                          ? "amber"
                          : "red"
                      }`}
                    >
                      总体：{quality.overall_status}
                    </span>
                    <span className="chip green">健康 {quality.healthy_count}</span>
                    <span className="chip amber">警告 {quality.warning_count}</span>
                    <span className="chip red">异常 {quality.critical_count}</span>
                    <small>
                      检查时间：<TimeText value={quality.checked_at} tz={tz} />
                    </small>
                  </div>
                  <table className="resp-table">
                    <thead>
                      <tr>
                        <th>市场 / 标的</th>
                        <th>K线数 / 范围</th>
                        <th>陈旧天数</th>
                        <th style={{ textAlign: "right" }}>状态与问题</th>
                      </tr>
                    </thead>
                    <tbody>
                      {quality.reports.slice(0, 15).map((r) => (
                        <tr key={`${r.market}-${r.symbol}`}>
                          <td>
                            {displayCode(r.market)} · <strong>{r.symbol}</strong>
                          </td>
                          <td data-label="K线 / 范围" className="mono">
                            {r.bars_count} 根 ({r.start_date} ~ {r.end_date})
                          </td>
                          <td data-label="陈旧天数" className="mono">
                            {r.stale_days} 天
                          </td>
                          <td data-label="状态">
                            <span
                              className={`chip ${
                                r.status === "HEALTHY" ? "green" : r.status === "WARNING" ? "amber" : "red"
                              }`}
                            >
                              {displayCode(r.status)}
                            </span>
                            {r.issues.length > 0 && (
                              <div className="muted" style={{ fontSize: 11.5 }}>
                                {r.issues.join("；")}
                              </div>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </div>
        </details>
      )}
    </div>
  );
}
