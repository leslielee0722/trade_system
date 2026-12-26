/* Single Pure Priority Exception & Operational Status Engine (README Section 1 & Section 4) */

import type { DashboardPayload, Direction, Market, ReconcileReport } from "../api";
import { displayCode, scanGapLabel, workerReason } from "./labels";
import type { CrossPageContext, DisplayTimezone, PrimaryPage, SnapshotLoadState } from "../types/navigation";
import {
  evaluateFreshness,
  fmtCloseDate,
  fmtTimeShort,
  instIdToMarketSymbol,
  pendingOrders,
  MARKET_CALENDAR_META,
  MARKET_LABELS,
  RECONCILE_STATUS_META,
} from "./format";

export type Tone = "red" | "amber" | "green" | "blue" | "neutral";

export interface OperationalBannerItem {
  id: string;
  tone: "danger" | "warn" | "ok";
  heading: string;
  detail: string;
  historicalNote?: string;
  ctaLabel: string;
  targetPage: PrimaryPage;
  context?: CrossPageContext;
  showRetrySnapshot?: boolean;
}

export interface FiveStatusItem {
  key: string;
  label: string;
  value: string;
  tone: Tone;
  note?: string;
}

export interface ScanCoverageRow {
  market: Market;
  marketLabel: string;
  calendarLabel: string;
  expectedCloseShort: string;
  expectedCloseFull: string;
  lastCompleteShort: string;
  lastCompleteFull: string;
  ratioText: string;
  statusLabel: string;
  tone: Tone;
  hasGap: boolean;
  jobId: string | null;
  detailText: string;
  unfinishedCount: number;
}

export interface PriorityQueueItem {
  id: string;
  title: string;
  subtitle: string;
  chipText: string;
  chipTone: Tone;
  iconKind: "shield" | "warn" | "pulse" | "chart" | "box";
  targetPage: PrimaryPage;
  context: CrossPageContext;
}

type Coverage = NonNullable<ReconcileReport["coverage"]>[number];
type ProtectionEvidence = Coverage & { previousQuantity?: number; missingReport?: boolean; unmatchedPosition?: boolean };

export interface OperationalEventsSummary {
  protectionConflict: boolean;
  banner: OperationalBannerItem;
  /** Whether there is an active abnormal/blocking/lost condition (inner pages only display banner when true) */
  hasActiveAlert: boolean;
  fiveStatuses: FiveStatusItem[];
  scanRows: ScanCoverageRow[];
  scanGapCount: number;
  priorityQueue: PriorityQueueItem[];
  riskBadgeCount: number;
  reconcileFreshness: ReturnType<typeof evaluateFreshness>;
  monitorFreshness: ReturnType<typeof evaluateFreshness>;
  pendingOmsList: ReturnType<typeof pendingOrders>;
  pendingOmsCount: number;
  effectiveOkxAllowed: boolean;
  coverageRows: ProtectionEvidence[];
  effectiveRecStatus: string;
}

const MARKETS_ORDER: Market[] = ["A_SHARE", "US_STOCK", "COMMODITY", "BTC"];

export function deriveOperationalEvents(
  data: DashboardPayload | null,
  snapshotState: SnapshotLoadState,
  lastSuccessAt: string | null,
  lastError: string,
  tz: DisplayTimezone = "Asia/Shanghai",
  nowMs = Date.now()
): OperationalEventsSummary {
  const isLost = snapshotState === "STALE_LOST";
  const lastSuccessLabel = lastSuccessAt ? fmtTimeShort(lastSuccessAt, tz) : "尚无记录";

  const okxConfigured = Boolean(data?.okx_config?.configured);
  const isDemo = data?.okx_config?.simulated ?? true;
  const autoEnabled = Boolean(data?.okx_auto?.enabled);
  const perm = data?.execution_permission;
  const rec = data?.last_reconcile;
  const monitor = data?.operations?.monitor;

  // 1. Independent freshness checks (> 5 min = STALE; missing/invalid = UNVERIFIED)
  const recTimestamp = perm?.reconcile_checked_at || rec?.checked_at || null;
  const reconcileFreshness = evaluateFreshness(recTimestamp, 300_000, nowMs);
  const monitorFreshness = monitor?.checked_at
    ? evaluateFreshness(monitor.checked_at, 300_000, nowMs)
    : { status: "UNVERIFIED" as const, stale: true, unverified: true, ageMinutes: null, ageSeconds: null };

  const rawRecStatus = perm?.reconcile_raw_status || perm?.reconcile_status || rec?.status || "NEVER_RUN";
  const recIsStale =
    Boolean(perm?.reconcile_stale) ||
    (okxConfigured && rawRecStatus === "MATCHED" && reconcileFreshness.stale);
  const monitorIsStale = Boolean(monitor && okxConfigured && monitorFreshness.stale);

  const reportedStatus = !okxConfigured
    ? "SKIPPED_NOT_CONFIGURED"
    : rawRecStatus === "MATCHED" && (recIsStale || reconcileFreshness.unverified)
    ? reconcileFreshness.unverified
      ? "UNKNOWN"
      : "STALE"
    : perm?.reconcile_status || rawRecStatus;

  const recCheckedLabel = recTimestamp
    ? fmtTimeShort(recTimestamp, tz, { emptyLabel: "待核验" })
    : "待核验";

  // 2. Analyze stop-loss protection coverage (NEVER treat protected == null as 0!)
  const expectedChannel = isDemo ? "CONNECTED_DEMO" : "CONNECTED_LIVE";
  const channelMatches = data?.global.okx_status === expectedChannel &&
    (!perm?.channel_status || perm.channel_status === expectedChannel) &&
    (!perm?.environment || perm.environment === (isDemo ? "demo" : "live")) &&
    (rec?.simulated == null || rec.simulated === isDemo);
  const positions = data?.global.okx_positions;
  // The exchange snapshot and the stop audit may have been taken at different times.
  // A missing/mismatched audit has no known protected quantity, even with a MATCHED headline.
  const coverageRows: ProtectionEvidence[] = (rec?.coverage ?? []).map(row => {
    const match = positions?.find(p => p.inst_id === row.inst_id && p.direction === row.direction);
    if (!channelMatches || !match || match.quantity !== row.contracts ||
        !Number.isFinite(row.protected) || (row.protected ?? 0) < 0) {
      return { ...row, contracts: match?.quantity ?? row.contracts, protected: null, verified: false,
        unmatchedPosition: !match,
        previousQuantity: match && match.quantity !== row.contracts ? row.contracts : undefined };
    }
    return { ...row, verified: row.verified === true };
  });
  for (const p of positions ?? []) {
    if (p.quantity > 0 && !coverageRows.some(r => r.inst_id === p.inst_id && r.direction === p.direction)) {
      coverageRows.push({ inst_id: p.inst_id, direction: p.direction, contracts: p.quantity,
        protected: null, verified: false, missingReport:true });
    }
  }
  const gapCovRow = coverageRows.find((r) => {
    if (r.previousQuantity != null) return true;
    if (!(r.contracts > 0)) return false;
    if (r.protected === null || r.protected === undefined) return true;
    return !r.verified || r.protected < r.contracts;
  });

  const firstDiscrepancy = rec?.discrepancies?.[0] || null;
  const effectiveRecStatus = reportedStatus === "MATCHED" && (
    !channelMatches || !positions || !rec || rec.status !== "MATCHED" || gapCovRow || firstDiscrepancy
  ) ? "UNKNOWN" : reportedStatus;
  // Keep every unresolved order in the safety count, but never link to another account's order.
  const allPending = data ? pendingOrders(data) : [];
  const current=Number(data?.okx_config?.simulated);
  const pendingOmsList = data ? pendingOrders({
    pending_oms:data.pending_oms?.filter(o=>o.simulated===current),
    oms_orders:data.oms_orders?.filter(o=>o.simulated===current)
  }) : [];
  const pendingOmsCount = Math.max(perm?.pending_oms_count ?? 0, allPending.length, pendingOmsList.length);

  const protectionConflict = Boolean(gapCovRow || firstDiscrepancy ||
    (rec?.status && rec.status !== "MATCHED" && effectiveRecStatus === "MATCHED"));
  const okxChannelRaw = perm?.channel_status || data?.global.okx_status ||
    (data?.global.okx_demo_connected ? "CONNECTED_DEMO" : "DISCONNECTED");

  // Effective OKX execution permission: NEVER green/allowed when lost, stale, or unverified!
  const effectiveOkxAllowed = Boolean(
    !isLost &&
      okxConfigured &&
      perm?.okx_execution_allowed === true &&
      !perm.blocking_reasons?.length && !pendingOmsCount && !data?.pending_exits?.length &&
      !data?.kill_switch?.active && !data?.safe_mode?.safe_mode && !data?.portfolio_risk?.risk_halt_triggered &&
      effectiveRecStatus === "MATCHED" &&
      !recIsStale &&
      (!monitor || (monitor.state === "MATCHED" && !monitorIsStale))
  );

  // 3. Evaluate four-market Scan Coverage (NEVER mark unknown denominator or missing record as complete!)
  const scanRows: ScanCoverageRow[] = MARKETS_ORDER.map((m) => {
    const cov = data?.scan_coverage?.markets?.[m];
    const job = cov?.latest_job || null;
    const cal = MARKET_CALENDAR_META[m];
    const expectedCloseShort = isLost ? "—" : fmtCloseDate(cov?.expected_close_date, true, "—");
    const expectedCloseFull = cov?.expected_close_date || "—";
    const lastCompleteShort = isLost ? "—" : fmtCloseDate(cov?.last_successful_close_date, true, "尚未完成");
    const lastCompleteFull = cov?.last_successful_close_date || "尚未完成";
    const unfinishedCount = cov?.unfinished_jobs?.length ?? 0;

    if (isLost) {
      return {
        market: m,
        marketLabel: MARKET_LABELS[m],
        calendarLabel: cal.tzName,
        expectedCloseShort: "—",
        expectedCloseFull,
        lastCompleteShort: "—",
        lastCompleteFull,
        ratioText: "—",
        statusLabel: "待核验",
        tone: "amber",
        hasGap: true,
        jobId: job?.job_id || null,
        detailText: "快照失联，无法核实最新扫描任务记录。",
        unfinishedCount,
      };
    }

    if (!cov || !job) {
      const needRun = Boolean(cov?.missing_or_incomplete_expected);
      return {
        market: m,
        marketLabel: MARKET_LABELS[m],
        calendarLabel: cal.tzName,
        expectedCloseShort,
        expectedCloseFull,
        lastCompleteShort,
        lastCompleteFull,
        ratioText: "尚无记录",
        statusLabel: needRun ? "待补扫" : "尚无记录",
        tone: "amber",
        hasGap: true,
        jobId: null,
        detailText: `${cal.tzName} · 应跑收盘日 ${expectedCloseFull}，当前尚无已完成任务记录。`,
        unfinishedCount,
      };
    }

    if (!job.universe_known || job.universe_count === null || job.universe_count === undefined) {
      return {
        market: m,
        marketLabel: MARKET_LABELS[m],
        calendarLabel: cal.tzName,
        expectedCloseShort,
        expectedCloseFull,
        lastCompleteShort,
        lastCompleteFull,
        ratioText: "分母未知",
        statusLabel: "分母未知",
        tone: "amber",
        hasGap: true,
        jobId: job.job_id,
        detailText: `任务 ${job.job_id}（${job.target_close_date}）已分类 ${job.classified_total} 个标的，但标的池总分母未知，不能视为完整覆盖。`,
        unfinishedCount,
      };
    }

    const ratioText = `${job.classified_total} / ${job.universe_count}`;
    const missingCount = Math.max(0, job.universe_count - job.classified_total);
    const warmupCount = job.status_counts?.WARMUP_INSUFFICIENT || 0;
    const isComplete =
      job.status === "COMPLETED" &&
      Boolean(job.is_complete_coverage) &&
      !cov.missing_or_incomplete_expected &&
      missingCount === 0;

    if (job.status === "RUNNING") {
      return {
        market: m,
        marketLabel: MARKET_LABELS[m],
        calendarLabel: cal.tzName,
        expectedCloseShort,
        expectedCloseFull,
        lastCompleteShort,
        lastCompleteFull,
        ratioText,
        statusLabel: "扫描中",
        tone: "blue",
        hasGap: true,
        jobId: job.job_id,
        detailText: `任务 ${job.job_id} 正在运行（已分类 ${ratioText}）。`,
        unfinishedCount,
      };
    }

    if (isComplete) {
      return {
        market: m,
        marketLabel: MARKET_LABELS[m],
        calendarLabel: cal.tzName,
        expectedCloseShort,
        expectedCloseFull,
        lastCompleteShort,
        lastCompleteFull,
        ratioText,
        statusLabel: "完整",
        tone: "green",
        hasGap: false,
        jobId: job.job_id,
        detailText: `${cal.tzName} · 任务 ${job.job_id} 已完成 ${expectedCloseFull} 收盘日完整分类（${ratioText}）${warmupCount > 0 ? `，其中预热不足 ${warmupCount}` : ""}。`,
        unfinishedCount,
      };
    }

    const gapReason =
      missingCount > 0
        ? `仍有 ${missingCount} 个标的未分类`
        : cov.missing_or_incomplete_expected
        ? `应跑收盘日 ${expectedCloseFull} 尚未完整覆盖`
        : displayCode(job.end_reason, `状态 ${displayCode(job.status)}`);
    return {
      market: m,
      marketLabel: MARKET_LABELS[m],
      calendarLabel: cal.tzName,
      expectedCloseShort,
      expectedCloseFull,
      lastCompleteShort,
      lastCompleteFull,
      ratioText,
      statusLabel: "待补扫",
      tone: "amber",
      hasGap: true,
      jobId: job.job_id,
      detailText: `任务 ${job.job_id} · ${gapReason}，最近完整收盘日为 ${lastCompleteFull}。`,
      unfinishedCount,
    };
  });

  const scanGapMarkets = scanRows.filter((r) => r.hasGap);
  const opsGaps = data?.operations?.scan?.gaps ?? 0;
  const dataGapsCount = data?.data_gaps?.length ?? 0;
  const scanGapCount = Math.max(scanGapMarkets.length, opsGaps > 0 ? opsGaps : 0);

  // 4. Build Ordered Exception List (Single Source of Truth!)
  // Order: Flatten Failed -> Safe Mode -> Kill Switch -> Reconcile/Protection Anomaly -> Pending OMS -> Pending Exits
  const blockingEvents: OperationalBannerItem[] = [];

  if (data?.last_flatten?.status === "FLATTEN_FAILED") {
    blockingEvents.push({
      id: "FLATTEN_FAILED",
      tone: "danger",
      heading: "紧急全平未确认 · 交易所仍可能存在残留仓位或挂单",
      detail: `${data.last_flatten.message || "紧急平仓请求存在失败项"} · 执行时间 ${fmtTimeShort(data.last_flatten.executed_at, tz)} · 剩余仓位 ${data.last_flatten.remaining_positions_count ?? "未核实"}。`,
      ctaLabel: "复查全平结果",
      targetPage: "risk",
      context: { section: "flatten", expectedRecordKey: `flatten:${data.last_flatten.executed_at}` },
    });
  }

  if (data?.safe_mode?.safe_mode) {
    blockingEvents.push({
      id: "SAFE_MODE",
      tone: "danger",
      heading: "安全模式已锁定 · 自动交易已暂停",
      detail: `${data.safe_mode.reason || "检测到策略或配置版本变更"}。请先核实待退出持仓、在途委托与保护单后再人工解锁。`,
      ctaLabel: "核对版本并解锁",
      targetPage: "risk",
      context: { section: "safe_mode", expectedRecordKey: "safe_mode:active" },
    });
  }

  if (data?.kill_switch?.active) {
    blockingEvents.push({
      id: "KILL_SWITCH",
      tone: "danger",
      heading: "已禁止新开仓 · 保留已有持仓",
      detail: `${data.kill_switch.reason || "所有自动与手工新开仓委托已被阻断"} · 更新于 ${fmtTimeShort(data.kill_switch.updated_at, tz)}。`,
      ctaLabel: "查看阻断与解除条件",
      targetPage: "risk",
      context: { section: "kill_switch", expectedRecordKey: "kill_switch:active" },
    });
  }

  if (okxConfigured) {
    if (gapCovRow) {
      const parsedSym = instIdToMarketSymbol(gapCovRow.inst_id, data);
      const dir = (gapCovRow.direction === "SHORT" ? "SHORT" : "LONG") as Direction;
      const isUnknownProt = gapCovRow.protected === null || gapCovRow.protected === undefined;
      const gapNum = isUnknownProt
        ? null
        : Number(Math.max(0, gapCovRow.contracts - (gapCovRow.protected ?? 0)).toPrecision(10));
      const heading = gapCovRow.previousQuantity != null
        ? `${gapCovRow.inst_id} 持仓张数已变化 · 止损保护张数待核验`
        : isUnknownProt
        ? `${gapCovRow.inst_id} 止损保护张数待核验 · 已限制 OKX 增仓`
        : gapNum && gapNum > 0
        ? `${gapCovRow.inst_id} 止损保护缺 ${gapNum} 张 · 已限制 OKX 增仓`
        : `${gapCovRow.inst_id} 止损保护核对有差异 · 已限制 OKX 增仓`;
      const protDesc = gapCovRow.previousQuantity != null
        ? `上次对账 ${gapCovRow.previousQuantity} 张，保护覆盖待核验`
        : isUnknownProt
        ? "有效保护张数未知"
        : `已核实保护 ${gapCovRow.protected} 张`;
      blockingEvents.push({
        id: "RECONCILE_PROTECTION_GAP",
        tone: "danger",
        heading,
        detail: `${gapCovRow.unmatchedPosition ? "对账持仓" : "当前持仓"} ${gapCovRow.contracts} 张，${protDesc}。最近对账 ${recCheckedLabel}，自动交易已${autoEnabled ? "开启" : "关闭"}。`,
        ctaLabel: "核查保护缺口",
        targetPage: "risk",
        context: {
          section: "reconcile",
          market: parsedSym.market,
          symbol: parsedSym.symbol,
          instId: gapCovRow.inst_id,
          direction: dir,
          expectedRecordKey: `cov:${gapCovRow.inst_id}:${dir}`,
        },
      });
    } else if (
      protectionConflict || effectiveRecStatus === "MISMATCH" ||
      effectiveRecStatus === "UNKNOWN" ||
      effectiveRecStatus === "NEVER_RUN" ||
      monitor?.state === "MISMATCH" ||
      monitor?.state === "UNKNOWN" ||
      monitor?.state === "RISK_BLOCK"
    ) {
      const recMeta = RECONCILE_STATUS_META[protectionConflict ? "MISMATCH" : effectiveRecStatus] || RECONCILE_STATUS_META.UNKNOWN;
      const symTarget = firstDiscrepancy ? instIdToMarketSymbol(firstDiscrepancy.symbol, data) : undefined;
      blockingEvents.push({
        id: "RECONCILE_ANOMALY",
        tone: protectionConflict || effectiveRecStatus === "MISMATCH" || monitor?.state === "MISMATCH" || monitor?.state === "RISK_BLOCK" ? "danger" : "warn",
        heading:
          monitor?.state === "RISK_BLOCK"
            ? "触发账户回撤保护上限 · 已限制 OKX 增仓"
            : `${recMeta.label} · 已限制 OKX 增仓`,
        detail: `${protectionConflict ? recMeta.description : rec?.summary || recMeta.description}。最近核对 ${recCheckedLabel}，自动交易已${autoEnabled ? "开启" : "关闭"}。`,
        ctaLabel: "前往核查对账",
        targetPage: "risk",
        context: {
          section: "reconcile",
          market: symTarget?.market,
          symbol: firstDiscrepancy?.symbol,
          expectedRecordKey: firstDiscrepancy ? `disc:${firstDiscrepancy.symbol}` : undefined,
        },
      });
    } else if (effectiveRecStatus === "STALE" || monitorIsStale) {
      const ageNote = reconcileFreshness.ageMinutes !== null ? `已过 ${reconcileFreshness.ageMinutes} 分钟` : "已超过 5 分钟";
      blockingEvents.push({
        id: "RECONCILE_STALE",
        tone: "warn",
        heading: `持仓与保护单核对已过期（${ageNote}）· 已限制 OKX 增仓`,
        detail: `最近对账 ${recCheckedLabel}。即使刚收到状态快照，超过 5 分钟的对账结果也需重新核实后才允许新委托。`,
        ctaLabel: "立即重新对账",
        targetPage: "risk",
        context: { section: "reconcile" },
      });
    }
  }

  if (pendingOmsCount > 0) {
    const firstOms = pendingOmsList[0];
    const parsedOms = firstOms ? instIdToMarketSymbol(firstOms.inst_id || firstOms.symbol, data) : undefined;
    blockingEvents.push({
      id: "PENDING_OMS",
      tone: "danger",
      heading: `存在 ${pendingOmsCount} 笔未确认回报委托 · 同标的已防重锁定`,
      detail: firstOms
        ? `首笔待确认单 ${firstOms.cl_ord_id}（${firstOms.inst_id} ${displayCode(firstOms.direction)}，已成 ${firstOms.filled_sz}/${firstOms.requested_sz}），请核实成交后再操作。`
        : "存在状态未知或部分成交待对账委托，禁止同标的重复发单。",
      ctaLabel: "核查未确认委托",
      targetPage: "positions",
      context: {
        section: "oms",
        market: parsedOms?.market,
        symbol: parsedOms?.symbol,
        instId: firstOms?.inst_id,
        direction: (firstOms?.direction as Direction) || undefined,
        clOrdId: firstOms?.cl_ord_id,
        expectedRecordKey: firstOms ? `oms:${firstOms.cl_ord_id}` : undefined,
      },
    });
  }

  const pendingExits = data?.pending_exits || [];
  if (pendingExits.length > 0) {
    const firstEx = pendingExits[0];
    blockingEvents.push({
      id: "PENDING_EXITS",
      tone: "danger",
      heading: `${pendingExits.length} 笔持仓已触发退出条件但本地仍未清零`,
      detail: `${MARKET_LABELS[firstEx.market] || firstEx.market} · ${firstEx.symbol}：${firstEx.pending_exit}。请立即核对实际成交与剩余保护单。`,
      ctaLabel: "核查待退出持仓",
      targetPage: "risk",
      context: {
        section: "pending_exits",
        market: firstEx.market,
        symbol: firstEx.symbol,
        expectedRecordKey: `exit:${firstEx.position_id}`,
      },
    });
  }

  // F32: Dedicated Worker critical job / 4-axis degradation must be marked RED consistently with Docker HEALTHCHECK!
  const workerHb = data?.worker_health;
  if (workerHb?.present && !workerHb.healthy) {
    const wAxes = workerHb.axes;
    const gap = workerHb.scan_gap_markets?.[0];
    const issues = wAxes ? [
      !wAxes.process_running && "后台进程异常",
      !wAxes.scan_jobs_healthy && (gap ? "扫描不完整 · " + scanGapLabel(gap) : "扫描不完整"),
      !wAxes.protection_effective && "持仓保护待核验",
    ].filter(Boolean).join(" · ") : "";
    blockingEvents.push({
      id: "WORKER_HEALTH_DEGRADED",
      tone: "danger",
      heading: "后台任务异常，请核查",
      detail: issues || workerReason(workerHb.health_reason || "存在未解决的任务异常"),
      ctaLabel: "查看运行详情",
      targetPage: "settings",
      context: { section: "worker_health" },
    });
  }

  // 5. Primary Banner Construction
  let banner: OperationalBannerItem;
  let hasActiveAlert = false;

  if (isLost) {
    hasActiveAlert = true;
    const prevTop = blockingEvents[0];
    banner = {
      id: "SNAPSHOT_LOST",
      tone: "warn",
      heading: "快照失联 · 当前执行许可与仓位状态待核验",
      detail: `最近成功接收快照于 ${lastSuccessLabel}${lastError ? `（错误：${lastError}）` : ""}。当前资金、持仓与保护单状态未知，已隐藏实时资金值。`,
      historicalNote: prevTop ? `断连前未解除高危事件（历史时间 ${lastSuccessLabel}）：${prevTop.heading}` : undefined,
      ctaLabel: "查看核验信息",
      targetPage: "risk",
      context: { section: "reconcile" },
      showRetrySnapshot: true,
    };
  } else if (blockingEvents.length > 0) {
    hasActiveAlert = true;
    banner = blockingEvents[0];
  } else {
    hasActiveAlert = false;
    const approvedCount = (data?.entry_signals || []).filter((s) => s.approved).length;
    if ((!okxConfigured || effectiveOkxAllowed) && (scanGapCount || dataGapsCount)) {
      hasActiveAlert = true;
      const firstGap = scanGapMarkets[0];
      banner = {
        id: "SCAN_INCOMPLETE",
        tone: "warn",
        heading: "扫描未完成，候选可能不全",
        detail: firstGap
          ? scanGapMarkets.map((r) => r.marketLabel + " " + r.statusLabel).join(" · ")
          : "本轮存在行情缺口，请核对扫描记录。",
        ctaLabel: "核查扫描",
        targetPage: "signals",
        context: firstGap
          ? { section: "scan_job", market: firstGap.market, jobId: firstGap.jobId ?? undefined }
          : { section: "signals" },
      };
    } else if (okxConfigured && effectiveOkxAllowed) {
      banner = {
        id: "READY_OK",
        tone: "ok",
        heading: "持仓保护核对一致 · 允许 OKX 增仓",
        detail: `最近对账 ${recCheckedLabel}，账户级许可已通过（自动交易${autoEnabled ? "开启" : "关闭"}）。单笔委托仍需独立预检与计划确认。`,
        ctaLabel: approvedCount > 0 ? `审阅候选信号 (${approvedCount})` : "审阅信号与图表",
        targetPage: "signals",
        context: { section: "signals" },
      };
    } else if (!okxConfigured) {
      banner = {
        id: "LOCAL_READY",
        tone: "ok",
        heading: "本地跨市场账本就绪 · 未接入 OKX 交易密钥",
        detail: `A 股与本地手工录单可用${data?.has_scan ? `，当前共有 ${approvedCount} 条候选信号` : "，当前仅加载只读快照"}。`,
        ctaLabel: "审阅候选信号",
        targetPage: "signals",
        context: { section: "signals" },
      };
    } else {
      hasActiveAlert = true;
      banner = {
        id: "OKX_RESTRICTED",
        tone: "warn",
        heading: "OKX 增仓许可受限 · 请核对账户通道与对账状态",
        detail: perm?.blocking_reasons?.[0] || "存在未满足的执行前置条件，当前仅允许只读查看与预检。",
        ctaLabel: "查看阻断详情",
        targetPage: "risk",
        context: { section: "reconcile" },
      };
    }
  }

  // 6. Five-Item Operational Status Bar (Channel connected & Account restricted CAN both be true simultaneously!)
  const channelItem: FiveStatusItem = isLost
    ? { key: "channel", label: "交易所通道", value: "待核验", tone: "amber" }
    : okxChannelRaw === "CONNECTED_DEMO"
    ? { key: "channel", label: "交易所通道", value: "模拟盘已连接", tone: "green" }
    : okxChannelRaw === "CONNECTED_LIVE"
    ? { key: "channel", label: "交易所通道", value: "实盘已连接", tone: "green" }
    : okxChannelRaw === "SYNC_FAILED"
    ? { key: "channel", label: "交易所通道", value: "同步失败", tone: "red" }
    : { key: "channel", label: "交易所通道", value: "未连接 (仅本地)", tone: "neutral" };

  const protectionItem: FiveStatusItem = isLost
    ? { key: "protection", label: "持仓与保护单", value: "待核验", tone: "amber" }
    : !okxConfigured
    ? { key: "protection", label: "持仓与保护单", value: "仅本地账本", tone: "neutral" }
    : protectionConflict || effectiveRecStatus === "MISMATCH" || monitor?.state === "MISMATCH"
    ? { key: "protection", label: "持仓与保护单", value: "核对有差异", tone: "red" }
    : effectiveRecStatus === "STALE" || monitorIsStale
    ? { key: "protection", label: "持仓与保护单", value: "核对已过期", tone: "amber" }
    : effectiveRecStatus === "MATCHED"
    ? { key: "protection", label: "持仓与保护单", value: "核对一致", tone: "green" }
    : { key: "protection", label: "持仓与保护单", value: "待对账核验", tone: "amber" };

  const hasUnknownDenom = scanRows.some((r) => r.statusLabel === "分母未知");
  const scanItem: FiveStatusItem = isLost
    ? { key: "scan", label: "行情扫描", value: "待核验", tone: "amber" }
    : hasUnknownDenom
    ? { key: "scan", label: "行情扫描", value: "分母未知", tone: "amber" }
    : scanGapMarkets.length > 0
    ? {
        key: "scan",
        label: "行情扫描",
        value: `${scanGapCount} 项缺口`,
        tone: "amber",
      }
    : dataGapsCount > 0
    ? { key: "scan", label: "行情扫描", value: `${dataGapsCount} 项数据缺口`, tone: "amber" }
    : { key: "scan", label: "行情扫描", value: "四市场完整", tone: "green" };

  const permissionItem: FiveStatusItem = isLost
    ? { key: "permission", label: "OKX 增仓许可", value: "待核验", tone: "amber" }
    : !okxConfigured
    ? { key: "permission", label: "OKX 增仓许可", value: "未配置", tone: "neutral" }
    : effectiveOkxAllowed
    ? { key: "permission", label: "OKX 增仓许可", value: "允许", tone: "green" }
    : { key: "permission", label: "OKX 增仓许可", value: "已限制", tone: "red" };

  const notifEnabled = Boolean(data?.operations?.notifications ?? data?.webhooks?.enabled);
  const notifyItem: FiveStatusItem = isLost
    ? { key: "notify", label: "外部通知", value: "待核验", tone: "amber" }
    : notifEnabled
    ? { key: "notify", label: "外部通知", value: "已启用", tone: "green" }
    : { key: "notify", label: "外部通知", value: "关闭", tone: "neutral" };

  const fiveStatuses = [channelItem, protectionItem, scanItem, permissionItem, notifyItem];

  // 7. Priority Inspection Queue ("优先核查": deduplicated, preserves secondary blockers, positions, scan gaps & candidates)
  const priorityQueue: PriorityQueueItem[] = [];

  if (isLost) {
    priorityQueue.push({
      id: "q-lost-verify",
      title: "持仓与保护状态未知",
      subtitle: `上次成功快照 ${lastSuccessLabel}，请先恢复只读快照并核对最新对账时间。`,
      chipText: "失联待核验",
      chipTone: "amber",
      iconKind: "warn",
      targetPage: "risk",
      context: { section: "reconcile" },
    });
    for (const ev of blockingEvents.slice(0, 3)) {
      priorityQueue.push({
        id: `q-hist-${ev.id}`,
        title: ev.heading,
        subtitle: `断连前历史记录（${lastSuccessLabel}）· 恢复连接后请重新核实`,
        chipText: "历史未解除",
        chipTone: ev.tone === "danger" ? "red" : "amber",
        iconKind: "shield",
        targetPage: ev.targetPage,
        context: ev.context || {},
      });
    }
  } else {
    // Include any additional blocking events not already shown as the top banner (preserve all blockers!)
    for (const ev of blockingEvents.slice(1)) {
      priorityQueue.push({
        id: `q-block-${ev.id}`,
        title: ev.heading,
        subtitle: ev.detail,
        chipText: ev.tone === "danger" ? "阻断项" : "待核验",
        chipTone: ev.tone === "danger" ? "red" : "amber",
        iconKind: ev.targetPage === "positions" ? "box" : "warn",
        targetPage: ev.targetPage,
        context: ev.context || {},
      });
    }

    // Coverage / Open Position item -> directly drills into Positions & Orders for contract comparison
    if (coverageRows.length > 0) {
      for (const cov of coverageRows.slice(0, 2)) {
        const symInfo = instIdToMarketSymbol(cov.inst_id, data);
        const dir = (cov.direction === "SHORT" ? "SHORT" : "LONG") as Direction;
        const dirZh = dir === "LONG" ? "多头" : "空头";
        const unknown = recIsStale || reconcileFreshness.unverified || cov.protected == null;
        const hasGap = unknown || !cov.verified || (cov.protected ?? 0) < cov.contracts;
        priorityQueue.push({
          id: `q-cov-${cov.inst_id}-${dir}`,
          title: `${symInfo.symbol} (${cov.inst_id})`,
          subtitle: unknown
            ? `${dirZh} · 止损保护待核验（对账 ${recCheckedLabel}）`
            : hasGap
            ? `${dirZh} · 止损保护不足，点击比对仓位、成交与委托时间线`
            : `${dirZh} · 已核实全部止损保护`,
          chipText: cov.protected == null ? `待核验 / ${cov.contracts} 张` : `${cov.protected} / ${cov.contracts} 张`,
          chipTone: unknown ? "amber" : hasGap ? "red" : "green",
          iconKind: "shield",
          targetPage: "positions",
          context: {
            section: "protection",
            market: symInfo.market,
            symbol: symInfo.symbol,
            instId: cov.inst_id,
            direction: dir,
            expectedRecordKey: `pos:${cov.inst_id}:${dir}`,
          },
        });
      }
    } else if ((data?.position_monitors?.length ?? 0) > 0) {
      const topPos = data!.position_monitors[0];
      priorityQueue.push({
        id: `q-pos-${topPos.position_id}`,
        title: `${topPos.symbol} · ${MARKET_LABELS[topPos.market]}`,
        subtitle: `${topPos.direction === "LONG" ? "多头" : "空头"} · 数量 ${topPos.quantity} · 止损 ${topPos.current_stop_price}`,
        chipText: `${topPos.unrealized_r >= 0 ? "+" : "−"}${Math.abs(topPos.unrealized_r).toFixed(2)}R`,
        chipTone: (topPos.status_flags?.length ?? 0) > 0 ? "amber" : "blue",
        iconKind: "box",
        targetPage: "positions",
        context: {
          section: "protection",
          market: topPos.market,
          symbol: topPos.symbol,
          direction: topPos.direction,
          expectedRecordKey: `localpos:${topPos.position_id}`,
        },
      });
    }

    // Market scan coverage items (prioritize markets with gaps; if all complete, show primary market scan summary)
    const scanTargets = scanGapMarkets.length > 0 ? scanGapMarkets : scanRows.slice(0, 1);
    for (const sr of scanTargets) {
      const cov = data?.scan_coverage?.markets?.[sr.market];
      const job = cov?.latest_job;
      const unclass =
        job && job.universe_known && job.universe_count != null
          ? Math.max(0, job.universe_count - job.classified_total)
          : null;
      priorityQueue.push({
        id: `q-scan-${sr.market}`,
        title: `${sr.marketLabel}日线扫描`,
        subtitle:
          sr.statusLabel === "分母未知"
            ? `${sr.expectedCloseFull} · 标的池总分母未知，需核查扫描任务`
            : sr.hasGap
            ? `${sr.expectedCloseFull} · ${unclass && unclass > 0 ? `${unclass} 个标的未分类` : displayCode(job?.end_reason, "尚未完成应跑收盘日覆盖")}`
            : `${sr.expectedCloseFull} · 已完成完整分类 (${sr.ratioText})`,
        chipText: sr.hasGap ? sr.statusLabel : "已完成",
        chipTone: sr.tone,
        iconKind: "pulse",
        targetPage: "signals",
        context: {
          section: "scan_job",
          market: sr.market,
          jobId: sr.jobId || undefined,
          closeDate: cov?.expected_close_date || undefined,
          expectedRecordKey: sr.jobId ? `job:${sr.jobId}` : undefined,
        },
      });
    }

    // Candidate signals summary item
    const approvedSignals = [...(data?.entry_signals || [])].filter((s) => s.approved);
    const topSig = approvedSignals[0];
    priorityQueue.push({
      id: "q-candidates",
      title: "待审候选信号",
      subtitle: !data?.has_scan
        ? "当前仅加载只读快照，点击查看信号页或手动触发扫描"
        : topSig
        ? `${MARKET_LABELS[topSig.market]} · 首选 ${topSig.symbol} （${displayCode(topSig.direction)}） 等共 ${approvedSignals.length} 个候选`
        : "最近一次扫描无新触发入场候选，可查看被拒信号与观察池",
      chipText: !data?.has_scan ? "未扫描" : `${approvedSignals.length} 个候选`,
      chipTone: approvedSignals.length > 0 ? "blue" : "neutral",
      iconKind: "chart",
      targetPage: "signals",
      context: topSig
        ? {
            section: "signals",
            market: topSig.market,
            symbol: topSig.symbol,
            direction: topSig.direction,
            signalDate: topSig.signal_date,
            expectedRecordKey: `sig:${topSig.market}:${topSig.symbol}:${topSig.direction}:${topSig.signal_date}`,
          }
        : { section: "signals" },
    });
  }

  const riskBadgeCount = isLost ? Math.max(1, blockingEvents.length) : blockingEvents.length;

  return {
    banner,
    hasActiveAlert,
    fiveStatuses,
    scanRows,
    scanGapCount,
    priorityQueue,
    riskBadgeCount,
    reconcileFreshness,
    monitorFreshness,
    effectiveOkxAllowed,
    pendingOmsList,
    pendingOmsCount,
    coverageRows,
    effectiveRecStatus,
    protectionConflict,
  };
}
