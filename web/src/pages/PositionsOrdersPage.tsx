import { OrderRecords } from "../components/OrderRecords";
import { Dialog } from "../components/Dialog";
import { isPositive, isFraction } from "../utils/inputs";
import { PaperActivity } from "../components/PaperActivity";
import { displayCode } from "../utils/labels";
import { CreditPaperPanel } from "../components/CreditPaperPanel";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  ArrowRight,
  ChevronDown,
  ChevronRight,
  Plus,
  RefreshCw,
} from "lucide-react";
import {
  api,
  type DashboardPayload,
  type Direction,
  type Market,
  type OMSOrderItem,
  type PositionMonitor,
} from "../api";
import { TradeReview } from "../components/Discipline";
import { OperationalBanner } from "../components/OperationalBanner";
import type { OrderDrawerSeed } from "../components/OrderDrawer";
import { TimeText } from "../components/TimeText";
import type {
  CrossPageContext,
  DisplayTimezone,
  PositionsPageState,
  PositionsView,
  PrimaryPage,
  SnapshotLoadState,
} from "../types/navigation";
import type { OperationalEventsSummary } from "../utils/events";
import {
  fmtNum,
  fmtPrice,
  fmtSignedNum,
  getPyramidingProgressText,
  instIdToMarketSymbol,
  MARKET_LABELS,
  OMS_STATE_META,
  resolveDefaultInstId,
  snapshotOrders,
} from "../utils/format";

interface Props {
  view: PositionsView;
  data: DashboardPayload;
  events: OperationalEventsSummary;
  snapshotState: SnapshotLoadState;
  tz: DisplayTimezone;
  state: PositionsPageState;
  setState: React.Dispatch<React.SetStateAction<PositionsPageState>>;
  navContext: CrossPageContext | null;
  onClearContext: () => void;
  onReturnOrigin: () => void;
  onNavigate: (page: PrimaryPage, ctx?: CrossPageContext) => void;
  onOpenOrder: (seed: OrderDrawerSeed) => void;
  onRefresh: () => void;
  updating: boolean;
  onRetrySnapshot: () => void;
  onToast: (msg: string, isError?: boolean) => void;
}

interface UnifiedRow {
  key: string;
  market: Market;
  symbol: string;
  instId: string;
  direction: Direction;
  isExchangeHosted: boolean;
  localPos: PositionMonitor | null;
  exPos: NonNullable<DashboardPayload["global"]["okx_positions"]>[number] | null;
  covRow: NonNullable<NonNullable<DashboardPayload["last_reconcile"]>["coverage"]>[number] | null;
}

export function PositionsOrdersPage({
  view,
  data,
  events,
  snapshotState,
  tz,
  state,
  setState,
  navContext,
  onClearContext,
  onReturnOrigin,
  onNavigate,
  onOpenOrder,
  onRefresh,
  onRetrySnapshot,
  updating,
  onToast,
}: Props) {
  const isLost = snapshotState === "STALE_LOST";
  const [reviewId, setReviewId] = useState("");
  const [closedPositions, setClosedPositions] = useState<any[]>([]);
  const [execSummary, setExecSummary] = useState<any | null>(null);
  const [posAttr, setPosAttr] = useState<any | null>(null);
  const reviewing = closedPositions.find((p) => p.position_id === reviewId);

  // Strictly partitioned action modals (Local ledger vs OKX exchange)
  const [localStopModal, setLocalStopModal] = useState<{
    pos: PositionMonitor;
    price: string;
    markBe: boolean;
  } | null>(null);
  const [exStopModal, setExStopModal] = useState<{
    simulated: boolean;
    instId: string;
    direction: Direction;
    size: number;
    price: string;
    mgnMode: string;
    posSide?: string;
  } | null>(null);
  const [addModal, setAddModal] = useState<{
    pos: PositionMonitor;
    price: string;
    qty: string;
    newStop: string;
  } | null>(null);
  const [closeModal, setCloseModal] = useState<{
    pos: PositionMonitor;
    price: string;
    ratio: string;
    reason: string;
  } | null>(null);
  const [busy, setBusy] = useState(false);
  const actionLock = useRef(false);
  const editingLocal = localStopModal?.pos ?? addModal?.pos ?? closeModal?.pos;
  const localChanged = Boolean(editingLocal && !data.position_monitors?.some(pos =>
    pos.position_id === editingLocal.position_id && pos.direction === editingLocal.direction &&
    pos.symbol === editingLocal.symbol && pos.quantity === editingLocal.quantity &&
    pos.current_stop_price === editingLocal.current_stop_price && pos.adds_count === editingLocal.adds_count
  ));
  const exChanged = Boolean(exStopModal && (
    data.okx_config?.simulated !== exStopModal.simulated ||
    !data.global.okx_positions?.some(pos => pos.inst_id === exStopModal.instId &&
      pos.direction === exStopModal.direction && pos.quantity === exStopModal.size &&
      (pos.mgn_mode || "cross") === exStopModal.mgnMode && (pos.pos_side || undefined) === exStopModal.posSide)
  ));
  const validStop = Boolean(localStopModal && isPositive(localStopModal.price));
  const validExchangeStop = Boolean(exStopModal && isPositive(exStopModal.price) && !exChanged);
  const validAdd = Boolean(addModal && isPositive(addModal.price) && isPositive(addModal.qty) &&
    (!addModal.newStop || isPositive(addModal.newStop)));
  const validClose = Boolean(closeModal && isPositive(closeModal.price) && isFraction(closeModal.ratio));

  // A stale form must never be revived by a later successful poll.
  useEffect(() => {
    if (view === "positions" && !isLost && !localChanged && !exChanged) return;
    setLocalStopModal(null);
    setExStopModal(null);
    setAddModal(null);
    setCloseModal(null);
    setReviewId("");
    if (view === "positions" && !isLost && !busy) onToast("仓位或账户已变化，请重新选择持仓并核对数量。", true);
  }, [view, isLost, localChanged, exChanged, busy, onToast]);


  const [executionError, setExecutionError] = useState(false);
  const [positionError, setPositionError] = useState(false);
  const [closedState, setClosedState] = useState<"loading" | "ready" | "error">("loading");
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let current = true;
    if (isLost || view !== "positions") {
      setExecSummary(null);
      setPosAttr(null);
      return;
    }
    api.getExecutionCycles().then(result => {
      if (current) { setExecSummary(result); setExecutionError(false); }
    }).catch(() => {
      if (current) { setExecSummary(null); setExecutionError(true); }
    });
    api.getPositionsAttribution(true).then(result => {
      if (current) { setPosAttr(result); setPositionError(false); }
    }).catch(() => {
      if (current) { setPosAttr(null); setPositionError(true); }
    });
    return () => { current = false; };
  }, [view, isLost, data.last_reconcile?.checked_at, data.position_monitors?.length, retry]);

  useEffect(() => {
    if (view !== "positions" || !state.showClosed || isLost) return;
    let current = true;
    setClosedState("loading");
    api.listPositions("CLOSED").then(rows => {
      if (current) { setClosedPositions(rows); setClosedState("ready"); }
    }).catch(() => {
      if (current) { setClosedPositions([]); setClosedState("error"); }
    });
    return () => { current = false; };
  }, [view, state.showClosed, isLost, retry]);

  const okxStatus =
    data.global.okx_status || (data.global.okx_demo_connected ? "CONNECTED_DEMO" : "DISCONNECTED");
  const okxConnected = !isLost && okxStatus.startsWith("CONNECTED");
  const fw = data.framework_config;
  const discrepancies = data.last_reconcile?.discrepancies || [];
  const coverageList = events.coverageRows;
  const lastVerifiedAt = data.last_reconcile?.checked_at;
  const reconcileStaleOrUnverified =
    isLost ||
    Boolean(data.execution_permission?.reconcile_stale) ||
    events.reconcileFreshness.stale ||
    events.reconcileFreshness.unverified;

  // Build side-by-side rows combining local positions, exchange positions, AND coverage rows (never logical-OR merging quantities!)
  const allRows = useMemo(() => {
    const map = new Map<string, UnifiedRow>();
    const localPositions = data.position_monitors || [];
    const exchangePositions = okxConnected ? data.global.okx_positions || [] : [];

    const exchangeCodes = new Set([...exchangePositions, ...coverageList].map(p => p.inst_id));
    const localCodes = new Set(localPositions.map(p => resolveDefaultInstId(p.market, p.symbol)));
    for (const lp of localPositions) {
      const direct = resolveDefaultInstId(lp.market, lp.symbol);
      const alias = "X" + direct;
      const useAlias = lp.market === "US_STOCK" && !exchangeCodes.has(direct) &&
        !localCodes.has(alias) && exchangeCodes.has(alias) &&
        instIdToMarketSymbol(alias, data).symbol === direct.split("-")[0];
      const instId = useAlias ? alias : direct;
      const key = `${lp.market}|${instId}|${lp.direction}`;
      map.set(key, {
        key,
        market: lp.market,
        symbol: lp.symbol,
        instId,
        direction: lp.direction,
        isExchangeHosted: lp.market !== "A_SHARE",
        localPos: lp,
        exPos: null,
        covRow: null,
      });
    }

    for (const ep of exchangePositions) {
      const inst = String(ep.inst_id).toUpperCase();
      const parsed = instIdToMarketSymbol(inst, data);
      const dir = ep.direction;
      const key = `${parsed.market}|${inst}|${dir}`;
      const existing = map.get(key);
      if (existing) {
        existing.exPos = ep;
      } else {
        map.set(key, {
          key,
          market: parsed.market,
          symbol: parsed.symbol,
          instId: inst,
          direction: dir,
          isExchangeHosted: true,
          localPos: null,
          exPos: ep,
          covRow: null,
        });
      }
    }

    for (const cov of coverageList) {
      const inst = String(cov.inst_id).toUpperCase();
      const parsed = instIdToMarketSymbol(inst, data);
      const dir = (cov.direction === "SHORT" ? "SHORT" : "LONG") as Direction;
      const key = `${parsed.market}|${inst}|${dir}`;
      const existing = map.get(key);
      if (existing) {
        existing.covRow = cov;
      } else {
        map.set(key, {
          key,
          market: parsed.market,
          symbol: parsed.symbol,
          instId: inst,
          direction: dir,
          isExchangeHosted: true,
          localPos: null,
          exPos: null,
          covRow: cov,
        });
      }
    }

    return Array.from(map.values());
  }, [data, coverageList, okxConnected]);

  const okxRows = useMemo(() => allRows.filter((r) => r.isExchangeHosted), [allRows]);
  const ashareRows = useMemo(() => allRows.filter((r) => !r.isExchangeHosted), [allRows]);
  const omsOrders = useMemo(() => snapshotOrders(data), [data]);
  const { pendingOmsList: pendingOms, pendingOmsCount } = events;

  const pendingIds = new Set(pendingOms.map(o => o.cl_ord_id));
  const priority = (o: OMSOrderItem) => o.cl_ord_id === state.focusClOrdId ? 0 : pendingIds.has(o.cl_ord_id) ? 1 : 2;

  // Determine focused contract row for detail comparison & chronological order timeline
  const activeContractRow = useMemo(() => {
    if (state.focusInstId) {
      const byInstAndDir = okxRows.find(
        (r) =>
          r.instId.toUpperCase() === state.focusInstId!.toUpperCase() &&
          (!state.focusDirection || r.direction === state.focusDirection)
      );
      if (byInstAndDir) return byInstAndDir;
      if (/^(cov|pos):/.test(navContext?.expectedRecordKey ?? "")) return null;
    }
    const withGap = okxRows.find(
      (r) =>
        r.covRow &&
        (r.covRow.protected == null || !r.covRow.verified || r.covRow.protected < r.covRow.contracts)
    );
    return withGap || okxRows[0] || null;
  }, [okxRows, state.focusInstId, state.focusDirection, navContext?.expectedRecordKey]);

  // Detect if target record disappeared since navigation ("原记录已变化")
  const recordChangedNotice = useMemo(() => {
    const exp = navContext?.expectedRecordKey;
    if (!exp || isLost) return null;
    if (exp.startsWith("pos:")) {
      const [, inst, dir] = exp.split(":");
      const exists = okxRows.some(
        (r) => r.instId.toUpperCase() === inst.toUpperCase() && (!dir || r.direction === dir)
      );
      if (!exists) {
        return `原记录已变化：合约 ${inst} (${dir}) 已不在当前持仓或保护核对快照中，未自动切换至其他合约。`;
      }
    } else if (exp.startsWith("localpos:")) {
      const pid = exp.slice("localpos:".length);
      const exists = (data.position_monitors || []).some((p) => p.position_id === pid);
      if (!exists) {
        return `原记录已变化：本地持仓 (${pid}) 状态已更新或已平仓。`;
      }
    } else if (exp.startsWith("oms:")) {
      const cid = exp.slice(4);
      const exists = omsOrders.some((o) => o.cl_ord_id === cid);
      if (!exists) {
        return `原记录已变化：委托单 (${cid}) 已不在当前最近委托快照中。`;
      }
    }
    return null;
  }, [navContext?.expectedRecordKey, isLost, okxRows, data.position_monitors, omsOrders]);

  const protectionUnknown = !okxConnected || reconcileStaleOrUnverified || events.effectiveRecStatus !== "MATCHED" ||
    data.last_reconcile?.status !== "MATCHED" || discrepancies.length > 0 ||
    okxRows.some((row) => !row.covRow || (row.exPos && row.exPos.quantity !== row.covRow.contracts));

  const protectionGapCount = useMemo(
    () =>
      okxRows.filter((r) => {
        if (r.covRow) {
          return (
            reconcileStaleOrUnverified ||
            r.covRow.protected == null ||
            !r.covRow.verified ||
            r.covRow.protected < r.covRow.contracts
          );
        }
        return discrepancies.some((d) => d.symbol === r.symbol || d.symbol === r.instId);
      }).length,
    [okxRows, reconcileStaleOrUnverified, discrepancies]
  );

  // Filter OMS orders matching the focused contract (or show latest orders if no specific contract)
  const timelineOrders = useMemo(() => {
    const targetInst = activeContractRow?.instId || state.focusInstId;
    const current = omsOrders.filter(o => o.simulated === Number(data.okx_config?.simulated));
    if (!targetInst) return current.slice(0, 6);
    const matched = current.filter(
      (o) =>
        String(o.inst_id).toUpperCase() === targetInst.toUpperCase() &&
        (!activeContractRow?.direction || !o.direction || o.direction === activeContractRow.direction)
    );
    return matched.length > 0 ? matched.slice(0, 8) : [];
  }, [omsOrders, state.focusInstId, activeContractRow, data.okx_config?.simulated]);

  const findDiscrepancy = (row: UnifiedRow) =>
    discrepancies.filter((d) => d.symbol === row.symbol || d.symbol === row.instId);

  const renderExchangeQtyText = (row: UnifiedRow): { text: string; tone: "red" | "amber" | "green" | "" } => {
    if (!row.isExchangeHosted) return { text: "本地账本（不入 OKX）", tone: "" };
    if (isLost) return { text: "待核验", tone: "amber" };
    if (okxStatus === "DISCONNECTED") return { text: "通道未连接（不可假定为 0）", tone: "" };
    if (okxStatus === "SYNC_FAILED") return { text: "同步失败·待核验", tone: "red" };
    if (row.exPos) return { text: `${row.exPos.quantity} 张`, tone: "" };
    if (row.covRow && row.covRow.contracts > 0) return { text: `${row.covRow.contracts} 张（对账快照）`, tone: "amber" };
    // Empty position ONLY confirmed when OKX channel connected AND fresh reconcile exists!
    if (!reconcileStaleOrUnverified && events.effectiveRecStatus === "MATCHED" && !row.localPos) {
      return { text: "0 张（已核对空仓）", tone: "" };
    }
    return { text: "张数待对账确认", tone: "amber" };
  };

  const renderProtectionSummary = (row: UnifiedRow) => {
    const cov = row.covRow;
    const diffs = findDiscrepancy(row);
    if (isLost) {
      return { qtyText: "—", chipText: "待核验", tone: "amber" as const, note: "快照失联，无法核实保护单" };
    }
    if (cov) {
      // NEVER treat protected == null as 0!
      if (cov.protected === null || cov.protected === undefined) {
        return {
          qtyText: `待核验 / ${cov.contracts} 张`,
          chipText: "保护张数待核验",
          tone: "amber" as const,
          note: "服务端未返回有效保护张数（不作 0 处理）",
        };
      }
      const gap = Number(Math.max(0, cov.contracts - cov.protected).toPrecision(10));
      if (reconcileStaleOrUnverified) {
        return {
          qtyText: `${cov.protected} / ${cov.contracts} 张`,
          chipText: gap > 0 ? `缺 ${gap} 张·已过期` : "核对已过期",
          tone: gap > 0 ? ("red" as const) : ("amber" as const),
          note: "对账记录超过 5 分钟或时间待核验",
        };
      }
      if (diffs.length || !cov.verified || gap > 0 || !okxConnected || (row.exPos && row.exPos.quantity !== cov.contracts)) {
        return {
          qtyText: `${cov.protected} / ${cov.contracts} 张`,
          chipText: gap > 0 ? `缺 ${gap} 张` : "保护待复核",
          tone: "red" as const,
          note: "请立即核查交易所条件止损单与最近成交",
        };
      }
      return {
        qtyText: `${cov.protected} / ${cov.contracts} 张`,
        chipText: "无缺口",
        tone: "green" as const,
        note: "交易所持仓与保护单张数核对一致",
      };
    }
    if (diffs.length > 0) {
      return {
        qtyText: "存在对账差异",
        chipText: displayCode(diffs[0].type),
        tone: "red" as const,
        note: diffs[0].detail,
      };
    }
    return {
      qtyText: "未记录",
      chipText: "待对账核验",
      tone: "amber" as const,
      note: "请前往风控页执行对账获取保护覆盖张数",
    };
  };

  // Submit handlers (strictly separated Local vs OKX!)
  const submitLocalStop = async () => {
    if (!localStopModal || !validStop || localChanged || isLost || actionLock.current) return;
    actionLock.current = true;
    setBusy(true);
    try {
      await api.updateStop(localStopModal.pos.position_id, {
        new_stop_price: Number(localStopModal.price),
        mark_breakeven: localStopModal.markBe,
      });
      onToast("已更新本地账本止损（注意：未修改 OKX 交易所保护单）");
      setLocalStopModal(null);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "更新本地止损失败", true);
    } finally {
      actionLock.current = false;
      setBusy(false);
    }
  };

  const submitExchangeStop = async () => {
    if (!exStopModal || !validExchangeStop || localChanged || isLost || actionLock.current) return;
    actionLock.current = true;
    setBusy(true);
    try {
      const updated = await api.updateOKXExchangeStop({
        simulated: exStopModal.simulated,
        inst_id: exStopModal.instId,
        direction: exStopModal.direction,
        size: exStopModal.size,
        new_stop_price: Number(exStopModal.price),
        mgn_mode: exStopModal.mgnMode,
        posSide: exStopModal.posSide,
      } as any);
      onToast(`${exStopModal.instId} 交易所保护止损已调整至 ${updated.new_stop_price}，请重新对账确认`);
      setExStopModal(null);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "修改交易所保护止损失败", true);
      onRefresh();
    } finally {
      actionLock.current = false;
      setBusy(false);
    }
  };

  const submitPyramidAdd = async () => {
    if (!addModal || !validAdd || localChanged || isLost || actionLock.current) return;
    actionLock.current = true;
    setBusy(true);
    try {
      await api.pyramidAdd(addModal.pos.position_id, {
        add_price: Number(addModal.price),
        add_quantity: Number(addModal.qty),
        new_stop_price: addModal.newStop ? Number(addModal.newStop) : undefined,
      });
      onToast(`已完成本地正金字塔加仓记录：${addModal.pos.symbol}`);
      setAddModal(null);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "加仓被护栏拦截", true);
    } finally {
      actionLock.current = false;
      setBusy(false);
    }
  };

  const submitLocalClose = async () => {
    if (!closeModal || !validClose || localChanged || isLost || actionLock.current) return;
    actionLock.current = true;
    setBusy(true);
    try {
      await api.closePosition(closeModal.pos.position_id, {
        exit_price: Number(closeModal.price),
        close_ratio: Number(closeModal.ratio),
        exit_reason: closeModal.reason.trim() || "MANUAL_EXIT",
      });
      onToast(`已登记本地平仓：${closeModal.pos.symbol}`);
      setCloseModal(null);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "登记平仓失败", true);
    } finally {
      actionLock.current = false;
      setBusy(false);
    }
  };

  const handleCloseExchangePos = async (exPos: NonNullable<UnifiedRow["exPos"]>) => {
    if (isLost || actionLock.current) return;
    if (!window.confirm(`确认向 OKX ${data.okx_config?.simulated === false ? "实盘（真实资金）" : "模拟盘"}提交市价平仓 ${exPos.inst_id} (${displayCode(exPos.direction)} ${exPos.quantity} 张)？`))
      return;
    actionLock.current = true;
    setBusy(true);
    try {
      await api.closeOKXPosition({
        simulated: data.okx_config?.simulated ?? true,
        inst_id: exPos.inst_id,
        mgn_mode: exPos.mgn_mode || "cross",
        pos_side: exPos.pos_side || undefined,
      });
      onToast(`已提交 OKX 平仓指令：${exPos.inst_id}，请执行对账确认清零`);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "OKX 平仓失败", true);
    } finally {
      actionLock.current = false;
      setBusy(false);
    }
  };

  return (
    <div className="stack">
      {/* 1. Active Alert / Lost Banner */}
      {(events.hasActiveAlert || isLost) && (
        <OperationalBanner
          banner={events.banner}
          currentPage={view}
          onNavigate={onNavigate}
          onRetrySnapshot={onRetrySnapshot}
          retrying={updating}
        />
      )}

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

      <div className="segment view-tabs" role="group" aria-label="持仓与订单分区">
        {([["positions", "持仓概况"], ["activity", "模拟执行"], ["orders", "OKX 委托"]] as const)
          .map(([id, label]) => (
            <button key={id} aria-pressed={view === id} onClick={() => { if (view !== id) onNavigate(id); }}>
              {label}{id === "orders" && !isLost && pendingOmsCount > 0 && " (" + pendingOmsCount + ")"}
            </button>
          ))}
      </div>

      {view === "activity" && !isLost && (
        <PaperActivity data={data} tz={tz} filter={state.activityFilter} onNavigate={onNavigate} onRefresh={onRefresh}
          onFilter={activityFilter => setState(prev => ({ ...prev, activityFilter }))} />
      )}

      {view === "positions" && <>
      {/* 2. First-Screen Summary Strip & Partitioned Entry Controls (Local Ledger vs OKX Operations Strictly Partitioned) */}
      {!isLost && (executionError || positionError) && (
        <div className="warn-box between" role="alert">
          <span>{[executionError && "成交时间线", positionError && "损益明细"].filter(Boolean).join("、")}读取失败，数据待核验。</span>
          <button type="button" className="btn btn-sm" onClick={() => setRetry(n => n + 1)}>重试读取</button>
        </div>
      )}
      <section className="panel" aria-label="持仓与委托总览">
        <div className="between" style={{ marginBottom: 14 }}>
          <div className="row" style={{ gap: 10 }}>
            <h2>持仓与保护</h2>
            <span className={`chip ${protectionGapCount > 0 ? "red" : protectionUnknown ? "amber" : "green"}`}>
              {isLost ? "保护待核验" : protectionGapCount > 0 ? `${protectionGapCount} 项保护缺口/差异` : protectionUnknown ? "保护待核验" : "保护核对正常"}
            </span>
            <button className={`chip jump-orders ${pendingOmsCount > 0 ? "amber" : ""}`}
              type="button" disabled={isLost} onClick={() => onNavigate("orders", {section:"oms"})}>
              未确认委托 {isLost ? "—" : pendingOmsCount} 笔 <ChevronDown size={13} aria-hidden="true" />
            </button>
          </div>

          <div className="row" style={{ gap: 8 }}>
            <button type="button" className="btn btn-sm" disabled={updating} onClick={onRetrySnapshot}>
              <RefreshCw size={12} className={updating ? "spin" : ""} /> {updating ? "正在更新…" : "刷新只读快照"}
            </button>
            {!isLost && data.okx_config?.configured && (
              <button type="button" className="btn btn-sm" disabled={updating} onClick={onRefresh}
                title="直接读取 OKX 余额和持仓，不执行扫描或下单">
                同步 OKX 持仓
              </button>
            )}
          </div>
        </div>
        {!isLost && <details className="manual-entry">
          <summary>手工下单与本地录单</summary>
          <div className="row">
            <button aria-haspopup="dialog"
              type="button"
              className="btn btn-primary btn-sm"
              disabled={isLost}
              onClick={() =>
                onOpenOrder({
                  channel: "OKX",
                  market: "BTC",
                  symbol: "BTC/USDT",
                  instId: "BTC-USDT-SWAP",
                  direction: "LONG",
                  leverage: 2,
                })
              }
            >
              <Plus size={13} /> OKX 预览下单
            </button>
            <button aria-haspopup="dialog"
              type="button"
              className="btn btn-sm"
              disabled={isLost}
              onClick={() =>
                onOpenOrder({
                  channel: "LOCAL",
                  market: "A_SHARE",
                  symbol: "600519.SH",
                  direction: "LONG",
                  leverage: 1,
                })
              }
            >
              <Plus size={13} /> 本地账本录单
            </button>
          </div>
        </details>}

        {/* Focused Contract Comparison + Chronological Order Timeline Side by Side */}
        {!isLost && <div className="workbench-grid">
          {/* Left: Contract Position & Protection Verification Card */}
          <div className="record-card" style={{ padding: "14px 16px" }}>
            <div className="between">
              <div>
                <strong style={{ fontSize: 15 }}>
                  {activeContractRow
                    ? `${activeContractRow.instId} · ${activeContractRow.direction === "LONG" ? "多头" : "空头"}`
                    : "OKX 合约持仓与保护核对"}
                </strong>
                <div className="muted" style={{ fontSize: 12.5 }}>
                  最近对账：<TimeText value={lastVerifiedAt} tz={tz} />
                </div>
              </div>
              {(okxRows.length > 1 || (!activeContractRow && okxRows.length > 0)) && (
                <div className="segment" role="group" aria-label="切换定位合约">
                  {okxRows.map((r) => (
                    <button
                      key={r.key}
                      type="button"
                      aria-pressed={activeContractRow?.key === r.key}
                      onClick={() => {
                        onClearContext();
                        setState((p) => ({ ...p, focusInstId: r.instId, focusDirection: r.direction }));
                      }}
                    >
                      {r.symbol} {r.direction === "LONG" ? "多" : "空"}
                    </button>
                  ))}
                </div>
              )}
            </div>

            {activeContractRow ? (
              (() => {
                const exQty = renderExchangeQtyText(activeContractRow);
                const prot = renderProtectionSummary(activeContractRow);
                const lp = activeContractRow.localPos;
                const pendingExit = data.pending_exits?.find(
                  (pe) => pe.symbol === activeContractRow.symbol && pe.market === activeContractRow.market
                );
                return (
                  <div className="queue-list" style={{ marginTop: 6 }}>
                    <div className="queue-item">
                      <div className="queue-item-main">
                        <b>持仓数量</b>
                        <small>
                          OKX {data.okx_config?.simulated ? "模拟盘" : "实盘"}按合约张数显示
                        </small>
                      </div>
                      <div style={{ textAlign: "right" }}>
                        <strong className={`mono ${exQty.tone}`}>交易所：{exQty.text}</strong>
                        <div className="mono muted" style={{ fontSize: 12 }}>
                          本地：{isLost ? "—" : lp ? `${lp.quantity}（均价 ${fmtPrice(lp.avg_entry_price)}）` : "未记录"}
                        </div>
                      </div>
                    </div>

                    <div className="queue-item">
                      <div className="queue-item-main">
                        <b>有效止损保护覆盖</b>
                        <small>{prot.note}</small>
                      </div>
                      <strong className="mono">{prot.qtyText}</strong>
                    </div>

                    <div className="queue-item">
                      <div className="queue-item-main">
                        <b>保护缺口与退出状态</b>
                        <small>
                          {pendingExit
                            ? `已触发退出待核实：${pendingExit.pending_exit}`
                            : lp
                            ? `本地止损 ${fmtPrice(lp.current_stop_price)} · 已持有 ${lp.days_held} 天`
                            : "请在下方分区选择 OKX 操作或本地补录"}
                        </small>
                      </div>
                      <span className={`chip ${prot.tone}`}>{prot.chipText}</span>
                    </div>
                  </div>
                );
              })()
            ) : (
              <div className="empty-state">
                {isLost
                  ? "快照失联，无法核实当前 OKX 持仓与保护单。"
                  : okxStatus === "DISCONNECTED"
                  ? "OKX 未连接，本地暂无合约持仓。"
                  : okxStatus === "SYNC_FAILED"
                  ? "OKX 同步失败（不可假定为空仓），请前往风控页重试核对。"
                  : protectionUnknown
                  ? "当前未见持仓，等待对账确认。"
                  : "当前暂无合约持仓。"}
              </div>
            )}
          </div>

          {/* Right: Chronological Contract Order & Lifecycle Timeline (Shows "未记录" for unrecorded events!) */}
          <details className="record-card order-timeline" open={pendingOmsCount > 0 || protectionGapCount > 0}>
            <summary>委托时间线{activeContractRow ? " · " + activeContractRow.instId : ""}</summary>
            <div className="between">
              <div>
                <div className="muted" style={{ fontSize: 12.5 }}>
                  按时间展示保护核对、委托受理、成交、撤余、费用与退出；无证据环节显示未记录
                </div>
              </div>
              {execSummary && (
                <span className="chip" title="事件账本统计">
                  事件账本: 成交 {execSummary.fills_count ?? 0} / 费用 {execSummary.fee_events_count ?? 0}
                </span>
              )}
            </div>

            {isLost ? (
              <div className="empty-state">当前委托状态未知，请先恢复只读快照，切勿重复提交委托。</div>
            ) : (
              <div className="queue-list" style={{ marginTop: 6 }}>
                {/* Latest Reconcile Check Event */}
                <div className="queue-item">
                  <div className="queue-item-main">
                    <b>
                      <TimeText value={lastVerifiedAt} tz={tz} emptyLabel="对账时间未记录" /> · 核对保护单
                    </b>
                    <small>{data.last_reconcile?.summary || "尚未记录交易所对账结果"}</small>
                  </div>
                  {activeContractRow ? (
                    <span className={`chip ${renderProtectionSummary(activeContractRow).tone}`}>
                      {renderProtectionSummary(activeContractRow).chipText}
                    </span>
                  ) : (
                    <span className="chip">{displayCode(data.last_reconcile?.status, "未记录")}</span>
                  )}
                </div>

                {/* Per-Order Lifecycle Events */}
                {timelineOrders.length === 0 ? (
                  <div className="queue-item">
                    <div className="queue-item-main">
                      <b>委托受理 / 成交 / 撤余 / 费用</b>
                      <small>本环境近期委托中无对应记录</small>
                    </div>
                    <span className="chip">未记录</span>
                  </div>
                ) : (
                  timelineOrders.slice(0, 3).map((ord: OMSOrderItem) => {
                    const st = OMS_STATE_META[ord.state] || { label: ord.state, badgeClass: "badge-neutral" };
                    const rem = Math.max(0, Number(ord.requested_sz || 0) - Number(ord.filled_sz || 0));
                    const isCanceledRem =
                      ord.state === "PARTIALLY_FILLED_CANCELED" || ord.state === "CANCELED";
                    return (
                      <div key={ord.cl_ord_id} style={{ borderTop: "1px solid var(--line)", padding: "10px 4px" }}>
                        <div className="between">
                          <b style={{ fontSize: 13.5 }}>
                            <TimeText value={ord.updated_at} tz={tz} />
                          </b>
                          <span className={`badge ${st.badgeClass}`} title={ord.state}>{st.label}</span>
                        </div>
                        <div style={{ display: "grid", gap: 3, marginTop: 5, fontSize: 12.5, color: "var(--muted)" }}>
                          <div>
                            • <strong style={{ color: "var(--text-1)" }}>受理：</strong>
                            <TimeText value={ord.created_at} tz={tz} emptyLabel="未记录" /> · 单号{" "}
                            <span className="mono">{ord.cl_ord_id}</span> · 请求{" "}
                            <span className="mono">{ord.requested_sz}</span> 张
                          </div>
                          <div>
                            • <strong style={{ color: "var(--text-1)" }}>成交：</strong>
                            累计 <span className="mono">{ord.filled_sz} / {ord.requested_sz}</span> 张 · 均价{" "}
                            <span className="mono">
                              {ord.avg_fill_price > 0 ? fmtPrice(ord.avg_fill_price) : "未记录"}
                            </span>{" "}
                            · 分笔成交明细：未记录（仅保存汇总）
                          </div>
                          <div>
                            • <strong style={{ color: "var(--text-1)" }}>撤余：</strong>
                            {isCanceledRem
                              ? `已撤余量 ${rem} 张${ord.error_msg ? `（${ord.error_msg}）` : ""}`
                              : rem > 0
                              ? `未成交/待确认余量 ${rem} 张`
                              : "无撤余 (0 张)"}
                          </div>
                          <div>
                            • <strong style={{ color: "var(--text-1)" }}>费用：</strong>
                            {ord.fee_paid != null && Number(ord.fee_paid) !== 0
                              ? `${fmtNum(ord.fee_paid, 4)} USD`
                              : "未记录"}
                          </div>
                        </div>
                      </div>
                    );
                  })
                )}

                {/* Exit Event Checkpoint */}
                <div className="queue-item">
                  <div className="queue-item-main">
                    <b>退出环节</b>
                    <small>
                      {activeContractRow
                        ? data.pending_exits?.some((pe) => pe.symbol === activeContractRow.symbol)
                          ? "已触发退出信号，但本地持仓尚未核实清零"
                          : "当前为在途持仓，尚无退出成交记录（历史退出见下方已平仓复盘）"
                        : "当前无选定在途合约退出记录"}
                    </small>
                  </div>
                  <span
                    className={`chip ${
                      activeContractRow &&
                      data.pending_exits?.some((pe) => pe.symbol === activeContractRow.symbol)
                        ? "red"
                        : ""
                    }`}
                  >
                    {activeContractRow
                      ? data.pending_exits?.some((pe) => pe.symbol === activeContractRow.symbol)
                        ? "退出待核实"
                        : "在途未退出"
                      : "未记录"}
                  </span>
                </div>
              </div>
            )}
          </details>
        </div>}
      </section>

      {/* 2.5 Position Cost / Accrued Funding / Slippage / MA Safety Cushion Attribution */}
      {!isLost && posAttr && (
        <details
          className="panel"
          aria-label="持仓三元净损益、累计资金费与滑点安全垫归因"
          data-testid="positions-cost-funding-attribution"
        >
          <summary>损益和费用明细 · 在途 {posAttr.open_positions?.length ?? 0} 笔</summary>
          <div className="between" style={{ marginBottom: 10, flexWrap: "wrap", gap: 8 }}>
            <div>
              <h2>持仓损益（价差、税费、资金费）与 {posAttr.trailing_ma_label || "MA30"} 安全垫</h2>
              <small>透明拆解每一笔在途/已平仓交易的价格损益、摩擦成本、OKX 8h 资金费侵蚀与理论入场滑点偏差</small>
            </div>
            <span className="chip blue">
              在途 {posAttr.open_positions?.length ?? 0} 笔 · 历史 {posAttr.closed_positions?.length ?? 0} 笔
            </span>
          </div>

          {(posAttr.open_positions?.length ?? 0) === 0 && (posAttr.closed_positions?.length ?? 0) === 0 ? (
            <small className="muted">当前暂无在途或历史持仓记录；建仓后此处自动拆解价差损益、手续费、资金费与 {posAttr.trailing_ma_label || "MA30"} 安全垫。</small>
          ) : (
            <div style={{ overflowX: "auto" }}>
              <table className="resp-table">
                <thead>
                  <tr>
                    <th>标的 / 状态</th>
                    <th>价差毛损益</th>
                    <th>佣金与印花税</th>
                    <th>累计资金费</th>
                    <th>全成本后净损益</th>
                    <th>执行滑点偏差</th>
                    <th>距 {posAttr.trailing_ma_label || "MA30"} 安全垫</th>
                  </tr>
                </thead>
                <tbody>
                  {[...(posAttr.open_positions || []), ...(state.showClosed ? posAttr.closed_positions || [] : (posAttr.closed_positions || []).slice(0, 5))].map(
                    (row: any) => {
                      const at = row.attribution || {};
                      return (
                        <tr key={row.position_id}>
                          <td data-label="标的">
                            <strong>{row.symbol}</strong> {row.name}{" "}
                            <span className={`chip ${row.status === "OPEN" ? "blue" : ""}`} title={row.status}>{displayCode(row.status)}</span>
                            <div className="muted" style={{ fontSize: 11.5 }}>
                              {row.industry} · {row.recommended_action}
                            </div>
                          </td>
                          <td
                            data-label="价差毛损益"
                            className={`mono ${Number(at.gross_price_pnl_ccy) >= 0 ? "green" : "red"}`}
                          >
                            {fmtSignedNum(Number(at.gross_price_pnl_ccy), 2)} {row.currency}
                          </td>
                          <td data-label="佣金税费" className="mono muted">
                            −{fmtNum(Number(at.fees_and_tax_ccy), 2)} {row.currency}
                          </td>
                          <td
                            data-label="累计资金费"
                            className={`mono ${Number(at.accrued_funding_ccy) > 0 ? "amber" : Number(at.accrued_funding_ccy) < 0 ? "green" : "muted"}`}
                          >
                            {at.funding_source === "NOT_APPLICABLE"
                              ? "0（现金无资金费）"
                              : `${Number(at.accrued_funding_ccy) > 0 ? "−" : "+"}${fmtNum(Math.abs(Number(at.accrued_funding_ccy)), 2)} ${row.currency}`}
                          </td>
                          <td
                            data-label="全成本净损益"
                            className={`mono ${Number(at.net_after_all_costs_ccy) >= 0 ? "green" : "red"}`}
                          >
                            <strong>
                              {fmtSignedNum(Number(at.net_after_all_costs_ccy), 2)} {row.currency}
                            </strong>
                          </td>
                          <td data-label="执行滑点" className="mono">
                            {fmtSignedNum(Number(at.implementation_shortfall_bps), 1)} bps (
                            {fmtSignedNum(Number(at.implementation_shortfall_r), 2)}R)
                          </td>
                          <td
                            data-label="离场线安全垫"
                            className={`mono ${
                              row.ma_safety_cushion_pct == null
                                ? "muted"
                                : Number(row.ma_safety_cushion_pct) >= 0
                                ? "green"
                                : "red"
                            }`}
                          >
                            {row.ma_safety_cushion_pct == null
                              ? "—"
                              : `${fmtSignedNum(Number(row.ma_safety_cushion_pct), 2)}%`}
                          </td>
                        </tr>
                      );
                    }
                  )}
                </tbody>
              </table>
            </div>
          )}
        </details>
      )}

      {/* 3. Full OKX Hosted Side-by-Side Table with Partitioned Actions */}
      {!isLost && okxRows.length > 0 && (
        <section className="panel" aria-label="OKX 托管持仓并列核对表">
          <div className="between" style={{ marginBottom: 12 }}>
            <div>
              <h2>OKX 持仓 ({okxRows.length})</h2>
              <small>按合约与方向逐行定位；严格分区「OKX 交易所操作」与「本地账本记录」</small>
            </div>
            <button
              type="button"
              className="link-btn"
              onClick={() => onNavigate("risk", { section: "reconcile" })}
            >
              前往风控与对账 <ArrowRight size={14} />
            </button>
          </div>

          <div className="table-wrap desktop-table">
            <table>
              <thead>
                <tr>
                  <th>合约 / 方向</th>
                  <th className="num">本地账本数量</th>
                  <th className="num">交易所数量</th>
                  <th>止损保护覆盖</th>
                  <th className="num">1R / 浮盈亏</th>
                  <th>OKX 交易所操作区</th>
                  <th>本地账本记录区</th>
                </tr>
              </thead>
              <tbody>
                {okxRows.map((row) => {
                  const lp = row.localPos;
                  const ep = row.exPos;
                  const exQty = renderExchangeQtyText(row);
                  const prot = renderProtectionSummary(row);
                  const pyr = lp ? getPyramidingProgressText(row.market, lp.adds_count, fw) : null;
                  const initR = lp ? Math.abs(lp.avg_entry_price - lp.initial_stop_price) : 0;
                  const isFocused = activeContractRow?.key === row.key;
                  const isExpanded = state.expandedKey === row.key;

                  return (
                    <>
                      <tr
                        key={row.key}
                        className={isFocused ? "row-target-highlight" : ""}
                        onClick={() =>
                          setState((p) => ({ ...p, focusInstId: row.instId, focusDirection: row.direction }))
                        }
                        style={{ cursor: "pointer" }}
                      >
                        <td>
                          <div className="row" style={{ gap: 6 }}>
                            <button
                              type="button"
                              className="btn btn-sm btn-icon"
                              onClick={(e) => {
                                e.stopPropagation();
                                setState((p) => ({
                                  ...p,
                                  expandedKey: isExpanded ? null : row.key,
                                }));
                              }}
                              aria-label="展开生命周期详情"
                            >
                              {isExpanded ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                            </button>
                            <div>
                              <strong>{row.instId}</strong>{" "}
                              <span className={`chip ${row.direction === "LONG" ? "green" : "red"}`}>
                                {displayCode(row.direction)}
                              </span>
                              <div className="muted" style={{ fontSize: 11.5 }}>
                                {row.symbol} · {MARKET_LABELS[row.market]}
                              </div>
                            </div>
                          </div>
                        </td>

                        <td className="num">
                          {lp ? (
                            <>
                              <div>{lp.quantity}</div>
                              <small>均价 {fmtPrice(lp.avg_entry_price)}</small>
                            </>
                          ) : (
                            <span className="red">本地无记录</span>
                          )}
                        </td>

                        <td className="num">
                          <div className={exQty.tone}>{exQty.text}</div>
                          {ep && (
                            <small>
                              均价 {fmtPrice(ep.avg_price)} · {ep.leverage}x
                            </small>
                          )}
                        </td>

                        <td>
                          <div style={{ display: "grid", gap: 4 }}>
                            <div className="row" style={{ gap: 6 }}>
                              <span className={`chip ${prot.tone}`}>{prot.chipText}</span>
                              <span className="mono" style={{ fontSize: 12 }}>
                                {prot.qtyText}
                              </span>
                            </div>
                            {lp && (
                              <small className="mono">本地止损 {fmtPrice(lp.current_stop_price)}</small>
                            )}
                          </div>
                        </td>

                        <td className="num">
                          {lp ? (
                            <>
                              <div className={lp.unrealized_r >= 0 ? "green" : "red"} style={{ fontWeight: 650 }}>
                                {fmtSignedNum(lp.unrealized_r, 2)}R
                              </div>
                              <small>1R={fmtPrice(initR)}</small>
                            </>
                          ) : ep ? (
                            <div className={ep.unrealized_pnl >= 0 ? "green" : "red"}>
                              {fmtSignedNum(ep.unrealized_pnl)} USD
                            </div>
                          ) : (
                            "—"
                          )}
                        </td>

                        {/* Partition 1: OKX Exchange Operations */}
                        <td onClick={(e) => e.stopPropagation()}>
                          {ep ? (
                            <div className="row" style={{ gap: 6 }}>
                              <button aria-haspopup="dialog"
                                type="button"
                                className="btn btn-warn btn-sm"
                                onClick={() =>
                                  setExStopModal({
                                    simulated: data.okx_config?.simulated ?? true,
                                    instId: ep.inst_id,
                                    direction: ep.direction,
                                    size: ep.quantity,
                                    price: String(lp?.current_stop_price || ep.avg_price),
                                    mgnMode: ep.mgn_mode || "cross",
                                    posSide: ep.pos_side || undefined,
                                  })
                                }
                              >
                                改交易所保护单
                              </button>
                              <button
                                type="button"
                                className="btn btn-danger btn-sm"
                                disabled={busy}
                                onClick={() => void handleCloseExchangePos(ep)}
                              >
                                OKX 平仓
                              </button>
                            </div>
                          ) : (
                            <small>无实时持仓</small>
                          )}
                        </td>

                        {/* Partition 2: Local Ledger Operations */}
                        <td onClick={(e) => e.stopPropagation()}>
                          {lp ? (
                            <div className="row" style={{ gap: 5 }}>
                              <button aria-haspopup="dialog"
                                type="button"
                                className="btn btn-sm"
                                onClick={() =>
                                  setLocalStopModal({
                                    pos: lp,
                                    price: String(lp.current_stop_price),
                                    markBe: Boolean(lp.breakeven_activated),
                                  })
                                }
                              >
                                记本地止损
                              </button>
                              <button aria-haspopup="dialog"
                                type="button"
                                className="btn btn-sm"
                                disabled={pyr?.reachedCap}
                                onClick={() =>
                                  setAddModal({
                                    pos: lp,
                                    price: String(lp.mark_price || lp.avg_entry_price),
                                    qty: String(Number((lp.initial_quantity * (pyr?.nextRatio ?? 0.5)).toFixed(4))),
                                    newStop: String(lp.suggested_breakeven_stop || lp.current_stop_price),
                                  })
                                }
                              >
                                记加仓
                              </button>
                              <button aria-haspopup="dialog"
                                type="button"
                                className="btn btn-sm"
                                onClick={() =>
                                  setCloseModal({
                                    pos: lp,
                                    price: String(lp.mark_price || lp.avg_entry_price),
                                    ratio: "1",
                                    reason: "",
                                  })
                                }
                              >
                                记平仓
                              </button>
                            </div>
                          ) : (
                            <small>本地未建仓</small>
                          )}
                        </td>
                      </tr>

                      {isExpanded && (
                        <tr key={`${row.key}-detail`}>
                          <td colSpan={7} style={{ background: "var(--bg-inset)", padding: 14 }}>
                            {lp ? (
                              <div className="grid-3" style={{ fontSize: 12.5 }}>
                                <div>
                                  <strong>① 首仓锚点（固定 1R）</strong>
                                  <div className="muted">
                                    入场：<TimeText value={lp.entry_time} tz={tz} /> · 首仓 {lp.initial_quantity}
                                  </div>
                                  <div className="muted">
                                    均价 {fmtPrice(lp.avg_entry_price)} · 初始止损 {fmtPrice(lp.initial_stop_price)}
                                  </div>
                                </div>
                                <div>
                                  <strong>② 分市场滚仓进度</strong>
                                  <div className="muted">{pyr?.text}</div>
                                  <div className="muted">
                                    保本状态：{lp.breakeven_activated ? "已触发保本" : "尚未保本"} · 持有 {lp.days_held} 天
                                  </div>
                                </div>
                                <div>
                                  <strong>③ 对账与保护结论</strong>
                                  <div className={prot.tone === "red" ? "red" : "muted"}>{prot.note}</div>
                                </div>
                              </div>
                            ) : (
                              <div className="warn-box">
                                该合约存在于 OKX 或对账快照中，但本地账本无在途记录，请对照右侧委托时间线核查。
                              </div>
                            )}
                          </td>
                        </tr>
                      )}
                    </>
                  );
                })}
              </tbody>
            </table>
          </div>

          {/* Mobile Labeled Record Cards (<=760px) */}
          <div className="mobile-cards">
            {okxRows.map((row) => {
              const lp = row.localPos;
              const ep = row.exPos;
              const exQty = renderExchangeQtyText(row);
              const prot = renderProtectionSummary(row);
              const pyr = lp ? getPyramidingProgressText(row.market, lp.adds_count, fw) : null;
              return (
                <div
                  key={row.key}
                  className={`record-card ${activeContractRow?.key === row.key ? "active" : ""}`}
                  onClick={() =>
                    setState((p) => ({ ...p, focusInstId: row.instId, focusDirection: row.direction }))
                  }
                >
                  <div className="between">
                    <strong>
                      {row.instId}（{displayCode(row.direction)}）
                    </strong>
                    <span className={`chip ${prot.tone}`}>{prot.chipText}</span>
                  </div>
                  <div className="metric-row">
                    <span>本地数量</span>
                    <span className="mono">{lp ? lp.quantity : "未记录"}</span>
                  </div>
                  <div className="metric-row">
                    <span>交易所数量</span>
                    <span className={`mono ${exQty.tone}`}>{exQty.text}</span>
                  </div>
                  <div className="metric-row">
                    <span>有效止损保护</span>
                    <span className="mono">{prot.qtyText}</span>
                  </div>
                  {lp && <div className="metric-row">
                    <span>本地止损记录</span><span>{fmtPrice(lp.current_stop_price)}</span>
                  </div>}
                  {pyr && (
                    <div className="metric-row">
                      <span>加仓进度</span>
                      <span>{pyr.text}</span>
                    </div>
                  )}
                  {ep && (
                    <div className="row" style={{ gap: 6, paddingTop: 4 }}>
                      <small style={{ width: "100%" }}>OKX 交易所操作：</small>
                      <button aria-haspopup="dialog"
                        type="button"
                        className="btn btn-warn btn-sm"
                        onClick={(e) => {
                          e.stopPropagation();
                          setExStopModal({
                            simulated: data.okx_config?.simulated ?? true,
                            instId: ep.inst_id,
                            direction: ep.direction,
                            size: ep.quantity,
                            price: String(lp?.current_stop_price || ep.avg_price),
                            mgnMode: ep.mgn_mode || "cross",
                            posSide: ep.pos_side || undefined,
                          });
                        }}
                      >
                        改交易所保护单
                      </button>
                      <button
                        type="button"
                        className="btn btn-danger btn-sm"
                        disabled={busy}
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleCloseExchangePos(ep);
                        }}
                      >
                        OKX 平仓
                      </button>
                    </div>
                  )}
                  {lp && (
                    <div className="row" style={{ gap: 6, paddingTop: 4 }}>
                      <small style={{ width: "100%" }}>本地账本记录：</small>
                      <button aria-haspopup="dialog"
                        type="button"
                        className="btn btn-sm"
                        onClick={(e) => {
                          e.stopPropagation();
                          setLocalStopModal({
                            pos: lp,
                            price: String(lp.current_stop_price),
                            markBe: Boolean(lp.breakeven_activated),
                          });
                        }}
                      >
                        记本地止损
                      </button>
                      <button aria-haspopup="dialog"
                        type="button"
                        className="btn btn-sm"
                        onClick={(e) => {
                          e.stopPropagation();
                          setCloseModal({
                            pos: lp,
                            price: String(lp.mark_price || lp.avg_entry_price),
                            ratio: "1",
                            reason: "",
                          });
                        }}
                      >
                        记本地平仓
                      </button>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </section>
      )}

      {!isLost && <CreditPaperPanel signals={data.entry_signals || []} tz={tz} />}
      {/* 4. A-Share Local Ledger Partition (Strictly separated from OKX account!) */}
      <section className="panel" aria-label="A 股本地账本">
        <div className="between" style={{ marginBottom: ashareRows.length > 0 ? 12 : 4 }}>
          <div>
            <h2>A 股本地账本 ({isLost ? "—" : ashareRows.length})</h2>
            <small>
              {isLost
                ? "当前状态未知。"
                : "含 AS01 成交镜像与手工记录。策略托管仓位自动管理，不要重复记账。"}
            </small>
          </div>
          <button
            type="button"
            className="link-btn"
            onClick={() => onNavigate("risk", { section: "reconcile" })}
          >
            前往对账 <ArrowRight size={14} />
          </button>
        </div>

        {!isLost && ashareRows.length > 0 && (
          <table className="resp-table">
            <thead>
              <tr>
                <th>标的</th>
                <th>数量（股）</th>
                <th>均价 / 现价 / 止损</th>
                <th>加仓进度</th>
                <th style={{ textAlign: "right" }}>本地操作</th>
              </tr>
            </thead>
            <tbody>
              {ashareRows.map((row) => {
                const lp = row.localPos!;
                const pyr = getPyramidingProgressText("A_SHARE", lp.adds_count, fw);
                return (
                  <tr key={row.key}>
                    <td>
                      <strong>{lp.symbol}</strong> <span className="chip green">多头</span>
                    </td>
                    <td data-label="数量（股）" className="mono">
                      {lp.quantity}
                    </td>
                    <td data-label="均价 / 现价 / 止损" className="mono">
                      {fmtPrice(lp.avg_entry_price)} / {fmtPrice(lp.mark_price)} / 止损{" "}
                      {fmtPrice(lp.current_stop_price)}
                    </td>
                    <td data-label="加仓进度">
                      <span className="chip">{pyr.text}</span>
                    </td>
                    <td>
                      <div className="row" style={{ gap: 5, justifyContent: "flex-end" }}>
                        <button aria-haspopup="dialog"
                          type="button"
                          className="btn btn-sm"
                          onClick={() =>
                            setLocalStopModal({
                              pos: lp,
                              price: String(lp.current_stop_price),
                              markBe: Boolean(lp.breakeven_activated),
                            })
                          }
                        >
                          记止损
                        </button>
                        <button aria-haspopup="dialog"
                          type="button"
                          className="btn btn-sm"
                          disabled={pyr.reachedCap}
                          onClick={() =>
                            setAddModal({
                              pos: lp,
                              price: String(lp.mark_price),
                              qty: String(Math.floor(lp.initial_quantity * 0.5)),
                              newStop: String(lp.suggested_breakeven_stop),
                            })
                          }
                        >
                          记加仓
                        </button>
                        <button aria-haspopup="dialog"
                          type="button"
                          className="btn btn-sm"
                          onClick={() =>
                            setCloseModal({
                              pos: lp,
                              price: String(lp.mark_price),
                              ratio: "1",
                              reason: "",
                            })
                          }
                        >
                          记平仓
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </section>

      {/* 6. Historical Closed Trades Review */}
      {!isLost && (
        <section className="panel">
          <div className="between" style={{ marginBottom: state.showClosed ? 12 : 0 }}>
            <h2>已平仓复盘</h2>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => setState((p) => ({ ...p, showClosed: !p.showClosed }))}
            >
              {state.showClosed ? "收起历史平仓" : "展开历史平仓记录"}
            </button>
          </div>
          {state.showClosed &&
            (closedState === "loading" ? <div role="status" className="empty-state">正在读取历史平仓记录…</div>
            : closedState === "error" ? <div role="alert" className="warn-box between">
              <span>历史记录读取失败，请重试。</span>
              <button type="button" className="btn btn-sm" onClick={() => setRetry(n => n + 1)}>重新读取记录</button>
            </div>
            : closedPositions.length === 0 ? (
              <div className="empty-state">暂无历史已平仓记录。</div>
            ) : (
              <table className="resp-table">
                <thead>
                  <tr>
                    <th>市场 / 标的</th>
                    <th>均价 / 数量</th>
                    <th>已实现损益</th>
                    <th>退出时间</th>
                    <th style={{ textAlign: "right" }}>执行复盘</th>
                  </tr>
                </thead>
                <tbody>
                  {closedPositions.map((c) => (
                    <tr key={c.position_id}>
                      <td>
                        {MARKET_LABELS[c.market as Market] || c.market} · <strong>{c.symbol}</strong>{" "}
                        <span className={`chip ${c.direction === "LONG" ? "green" : "red"}`}>
                          {displayCode(c.direction)}
                        </span>
                      </td>
                      <td data-label="均价 / 数量" className="mono">
                        {fmtPrice(c.avg_entry_price)} × {c.initial_quantity}
                      </td>
                      <td
                        data-label="已实现损益"
                        className={`mono ${Number(c.realized_pnl) >= 0 ? "green" : "red"}`}
                      >
                        {fmtSignedNum(Number(c.realized_pnl))}
                      </td>
                      <td data-label="退出时间">
                        <TimeText value={c.exit_time} tz={tz} emptyLabel="未记录" />
                      </td>
                      <td>
                        <button aria-haspopup="dialog"
                          type="button"
                          className="btn btn-sm"
                          onClick={() => setReviewId(c.position_id)}
                        >
                          {c.review?.label || "待复盘"}
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ))}
        </section>
      )}

      </>}

      {view === "orders" && !isLost && (
        <OrderRecords orders={[...omsOrders].sort((a, b) => priority(a) - priority(b))}
          pending={pendingOms} pendingCount={pendingOmsCount} tz={tz} focusId={state.focusClOrdId} />
      )}

      {view === "positions" && !isLost && reviewing && (
        <TradeReview
          key={reviewId}
          trade={reviewing}
          onClose={() => setReviewId("")}
          onSaved={(review) => {
            setClosedPositions((rows) =>
              rows.map((row) => (row.position_id === reviewId ? { ...row, review } : row))
            );
            setReviewId("");
          }}
        />
      )}

      {/* Strictly Partitioned Action Modals */}
      {view === "positions" && !isLost && !localChanged && !exChanged && localStopModal && (
        <Dialog label="记录本地账本止损" busy={busy} onDismiss={() => setLocalStopModal(null)}>
            <div className="card-header">
              <div className="card-title">记录本地止损（仅写本地账本）</div>
            </div>
            <div className="warn-box" style={{ marginBottom: 10 }}>
              注意：此操作仅更新本地账本记录，<strong>不会</strong>向 OKX 发送或修改交易所保护单！
            </div>
            <div className="field">
              <label htmlFor="position-local-stop">
                新本地止损价（{localStopModal.pos.symbol} {displayCode(localStopModal.pos.direction)}）
              </label>
              <input id="position-local-stop"
                type="number"
                step="any"
                value={localStopModal.price}
                onChange={(e) => setLocalStopModal({ ...localStopModal, price: e.target.value })}
              />
            </div>
            <label style={{ display: "flex", gap: 6, alignItems: "center", marginTop: 10, fontSize: 12.5 }}>
              <input
                type="checkbox"
                checked={localStopModal.markBe}
                onChange={(e) => setLocalStopModal({ ...localStopModal, markBe: e.target.checked })}
              />
              标记已触发保本
            </label>
            <div className="row" style={{ justifyContent: "flex-end", gap: 8, marginTop: 14 }}>
              <button type="button" className="btn" disabled={busy} onClick={() => setLocalStopModal(null)}>
                取消
              </button>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy || !validStop}
                onClick={() => void submitLocalStop()}
              >
                仅保存本地止损
              </button>
            </div>
        </Dialog>
      )}

      {view === "positions" && !isLost && !localChanged && !exChanged && exStopModal && (
        <Dialog label="修改 OKX 交易所保护止损单" busy={busy} onDismiss={() => setExStopModal(null)}>
            <div className="card-header">
              <div className="card-title">修改 OKX 交易所保护止损单</div>
            </div>
            <div className="info-box" style={{ marginBottom: 10 }}>
              <strong className={exStopModal.simulated ? "" : "red"}>
                {exStopModal.simulated ? "模拟盘" : "实盘"} · {exStopModal.instId} · {exStopModal.size} 张
              </strong>
              <div>核实新止损覆盖全仓后，再撤销系统管理的旧止损单。本地账本止损保持独立。</div>
            </div>
            <div className="field">
              <label htmlFor="position-okx-stop">新交易所止损触发价（{displayCode(exStopModal.direction)}）</label>
              <input id="position-okx-stop"
                type="number"
                step="any"
                value={exStopModal.price}
                onChange={(e) => setExStopModal({ ...exStopModal, price: e.target.value })}
              />
            </div>
            <div className="row" style={{ justifyContent: "flex-end", gap: 8, marginTop: 14 }}>
              <button type="button" className="btn" disabled={busy} onClick={() => setExStopModal(null)}>
                取消
              </button>
              <button
                type="button"
                className="btn btn-warn"
                disabled={busy || !validExchangeStop}
                onClick={() => void submitExchangeStop()}
              >
                提交修改交易所保护单
              </button>
            </div>
        </Dialog>
      )}

      {view === "positions" && !isLost && !localChanged && !exChanged && addModal && (
        <Dialog label="记录正金字塔加仓" busy={busy} onDismiss={() => setAddModal(null)}>
            <div className="card-header">
              <div className="card-title">
                记录本地正金字塔加仓（{addModal.pos.symbol} {displayCode(addModal.pos.direction)}）
              </div>
            </div>
            <div className="info-box" style={{ marginBottom: 10 }}>
              {getPyramidingProgressText(addModal.pos.market, addModal.pos.adds_count, fw).text} ·
              严禁浮亏摊平，加仓须同步{addModal.pos.direction === "LONG" ? "上移" : "下移"}止损。
            </div>
            <div className="form-grid">
              <div className="field">
                <label htmlFor="position-add-price">加仓成交价</label>
                <input id="position-add-price"
                  type="number"
                  step="any"
                  value={addModal.price}
                  onChange={(e) => setAddModal({ ...addModal, price: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="position-add-quantity">加仓数量</label>
                <input id="position-add-quantity"
                  type="number"
                  step="any"
                  value={addModal.qty}
                  onChange={(e) => setAddModal({ ...addModal, qty: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="position-add-stop">同步移动后的全仓止损价</label>
                <input id="position-add-stop"
                  type="number"
                  step="any"
                  value={addModal.newStop}
                  onChange={(e) => setAddModal({ ...addModal, newStop: e.target.value })}
                />
              </div>
            </div>
            <div className="row" style={{ justifyContent: "flex-end", gap: 8, marginTop: 14 }}>
              <button type="button" className="btn" disabled={busy} onClick={() => setAddModal(null)}>
                取消
              </button>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy || !validAdd}
                onClick={() => void submitPyramidAdd()}
              >
                确认记录加仓
              </button>
            </div>
        </Dialog>
      )}

      {view === "positions" && !isLost && !localChanged && !exChanged && closeModal && (
        <Dialog label="登记本地平仓" busy={busy} onDismiss={() => setCloseModal(null)}>
            <div className="card-header">
              <div className="card-title">登记本地平仓（{closeModal.pos.symbol}）</div>
            </div>
            <div className="form-grid">
              <div className="field">
                <label htmlFor="position-close-price">平仓成交价</label>
                <input id="position-close-price"
                  type="number"
                  step="any"
                  value={closeModal.price}
                  onChange={(e) => setCloseModal({ ...closeModal, price: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="position-close-fraction">平仓比例（大于 0，最多 1）</label>
                <input id="position-close-fraction"
                  type="number"
                  step="any"
                  min={0}
                  max={1}
                  aria-invalid={!isFraction(closeModal.ratio)}
                  aria-describedby="close-estimate"
                  value={closeModal.ratio}
                  onChange={(e) => setCloseModal({ ...closeModal, ratio: e.target.value })}
                />
              </div>
              <div className="field">
                <label htmlFor="position-close-reason">平仓原因</label>
                <input id="position-close-reason"
                  value={closeModal.reason} placeholder="手动平仓（选填）"
                  onChange={(e) => setCloseModal({ ...closeModal, reason: e.target.value })}
                />
              </div>
            </div>
            <div id="close-estimate" role="status" className={validClose ? "info-box dialog-help" : "warn-box dialog-help"}>
              {!isPositive(closeModal.price) ? "请输入大于 0 的成交价。"
                : !isFraction(closeModal.ratio) ? "比例须大于 0 且不超过 1。输入 0.5 表示一半，1 表示全部。"
                : `本地登记${Number(closeModal.ratio) === 1 ? "全部平仓" : "部分平仓"} · 原仓位 ${closeModal.pos.quantity} · 比例 ${fmtNum(Number(closeModal.ratio) * 100, 2)}%。不会向交易所发单。`}
            </div>
            <div className="row" style={{ justifyContent: "flex-end", gap: 8, marginTop: 14 }}>
              <button type="button" className="btn" disabled={busy} onClick={() => setCloseModal(null)}>
                取消
              </button>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy || !validClose}
                onClick={() => void submitLocalClose()}
              >
                确认登记本地平仓
              </button>
            </div>
        </Dialog>
      )}
    </div>
  );
}
