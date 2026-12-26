import { LiveLimitsSummary } from "./LiveRecords";
import type { LiveAccount } from "../hooks/useManualLive";
import { LiveActivity, LiveCandidates, LiveHoldings, LiveMetrics, LiveRisk } from "../components/LiveAccountViews";
import { displayCode } from "../utils/labels";
import {
  Activity,
  AlertTriangle,
  Briefcase,
  CandlestickChart,
  ChevronRight,
  Eye,
  Gauge,
  Shield,
  ShieldCheck,
  TrendingDown,
  TrendingUp,
  Wallet,
} from "lucide-react";
import type { DashboardPayload, EntrySignal, Market } from "../api";
import { ActionPlaybookPanel } from "../components/ActionPlaybookPanel";
import { WatchPool } from "../components/Discipline";
import { OperationalBanner } from "../components/OperationalBanner";
import type { OrderDrawerSeed } from "../components/OrderDrawer";
import { PaperActivity } from "../components/PaperActivity";
import { MarketCapacity } from "../components/RiskMetrics";
import { ScanCoveragePanel } from "../components/ScanCoveragePanel";
import { TimeText } from "../components/TimeText";
import type {
  CrossPageContext,
  DisplayTimezone,
  PrimaryPage,
  SnapshotLoadState,
} from "../types/navigation";
import type { OperationalEventsSummary, PriorityQueueItem } from "../utils/events";
import {
  DD_TIER_META,
  FLATTEN_STATUS_META,
  fmtNum,
  fmtPct,
  fmtPrice,
  fmtRRDisplay,
  fmtSignedNum,
  MARKET_LABELS,
  RECONCILE_STATUS_META,
} from "../utils/format";

export type { PrimaryPage };

interface Props {
  live?:LiveAccount;
  scanDates:boolean;
  onScanDates:(active:boolean)=>void;
  view: "workbench" | "budget" | "watch";
  data: DashboardPayload;
  events: OperationalEventsSummary;
  snapshotState: SnapshotLoadState;
  tz: DisplayTimezone;
  onNavigate: (page: PrimaryPage, ctx?: CrossPageContext) => void;
  onOpenOrder: (seed: OrderDrawerSeed) => void;
  onRetrySnapshot: () => void;
  retryingSnapshot?: boolean;
  onRefresh?: () => void;
  onToast?: (msg: string, isError?: boolean) => void;
}

function renderQueueIcon(kind: PriorityQueueItem["iconKind"]) {
  switch (kind) {
    case "shield":
      return <Shield size={18} />;
    case "warn":
      return <AlertTriangle size={18} />;
    case "pulse":
      return <Activity size={18} />;
    case "box":
      return <Briefcase size={18} />;
    case "chart":
    default:
      return <CandlestickChart size={18} />;
  }
}

export function WorkbenchPage({
  live,scanDates,onScanDates,
  view,
  data,
  events,
  snapshotState,
  tz,
  onNavigate,
  onOpenOrder,
  onRetrySnapshot,
  retryingSnapshot = false,
  onRefresh,
  onToast,
}: Props) {
  const account = live && {live,onNavigate,tz};
  const isLost = snapshotState === "STALE_LOST";
  const pr = data.portfolio_risk;
  const fw = data.framework_config;
  const okxStatus =
    data.global.okx_status || (data.global.okx_demo_connected ? "CONNECTED_DEMO" : "DISCONNECTED");
  const isDemo = data.okx_config?.simulated ?? true;
  const recStatus = events.effectiveRecStatus;
  const recMeta = RECONCILE_STATUS_META[recStatus] || RECONCILE_STATUS_META.NEVER_RUN;
  const ddTier = pr?.dd_tier;
  const ddMeta = ddTier ? DD_TIER_META[ddTier] : undefined;

  // Risk budget math: current_open_risk_pct ALREADY includes pending OMS orders (no double-counting!)
  const reportedCap = pr?.max_portfolio_risk_pct ??
    (fw?.max_portfolio_risk_pct != null ? fw.max_portfolio_risk_pct * 100 : undefined);
  const hasRisk = pr?.current_open_risk_pct != null && Number.isFinite(reportedCap);
  const committedPct = pr?.current_open_risk_pct ?? 0;
  const reservedTotalPct = pr?.reserved_total_risk_pct ?? committedPct;
  const scanNewReservedPct = Math.max(0, reservedTotalPct - committedPct);
  const maxBaseCapPct = reportedCap ?? 0;
  const availablePct = pr?.available_risk_pct ?? Math.max(0, maxBaseCapPct - reservedTotalPct);

  const approvedSignals = (data.entry_signals || []).filter((s) => s.approved);
  const connected = okxStatus.startsWith("CONNECTED");
  const localOnly = !data.okx_config?.configured && okxStatus === "DISCONNECTED";
  const fundsFallback = "待核验";
  // Scan issues have their own market buttons. Keep other unresolved items visible.
  const urgent = events.priorityQueue.filter((item) =>
    item.id !== "q-lost-verify" &&
    !item.id.startsWith("q-scan-") &&
    !(events.banner.id === "RECONCILE_PROTECTION_GAP" && item.id.startsWith("q-cov-") &&
      item.context.instId === events.banner.context?.instId && item.context.direction === events.banner.context?.direction) &&
    (item.chipTone === "red" || item.chipTone === "amber")
  );
  const marketRows: Market[] = ["A_SHARE", "US_STOCK", "COMMODITY", "BTC"];
  const monitorDd = data.operations?.monitor?.drawdown_pct;

  const openSignalDrawer = (sig: EntrySignal) => {
    onOpenOrder({
      channel: sig.market === "A_SHARE" ? "LOCAL" : "OKX",
      market: sig.market,
      symbol: sig.symbol,
      direction: sig.direction,
      entryPrice: sig.entry_price,
      stopPrice: sig.stop_price,
      suggestedBaseQty: sig.suggested_qty,
      leverage: sig.suggested_leverage,
      strategyName: sig.strategy,
      signal: sig,
    });
  };

  return (
    <div className="stack">
      {!live && events.hasActiveAlert && (
        <OperationalBanner
          banner={events.banner}
          currentPage={view}
          onNavigate={onNavigate}
          onRetrySnapshot={onRetrySnapshot}
          retrying={retryingSnapshot}
        />
      )}

      {view === "workbench" && <>
      {!live && urgent.length > 0 && (
        <section className="panel" aria-label="优先核查">
          <div className="between" style={{ marginBottom: 10 }}>
            <h2>优先核查</h2>
            <small>{isLost ? "待恢复快照" : `${urgent.length} 项`}</small>
          </div>
          <div className="queue-list">
            {urgent.map((q) => (
              <button
                key={q.id}
                type="button"
                className="queue-item"
                onClick={() => onNavigate(q.targetPage, q.context)}
              >
                <span className="tile" aria-hidden="true">
                  {renderQueueIcon(q.iconKind)}
                </span>
                <div className="queue-item-main">
                  <b>{q.title}</b>
                  <small>{q.subtitle}</small>
                </div>
                <span className={`chip ${q.chipTone === "neutral" ? "" : q.chipTone}`}>
                  {q.chipText}
                </span>
                <ChevronRight size={15} className="muted" aria-hidden="true" />
              </button>
            ))}
          </div>
        </section>
      )}

      {!isLost && (
        <section aria-label="账户概况" className="panel overview-account">
          <div className="between account-health">
            {live ? <span className="row red"><ShieldCheck size={17}/>
              {live.readable ? "OKX 实盘 · "+live.desk?.account : "实盘账户待核验"}</span> : !events.hasActiveAlert && (
              <span className="row green" role="status"><ShieldCheck size={17} />
                {events.banner.id === "LOCAL_READY" ? "本地账本就绪" : "保护核对一致 · 允许 OKX 增仓"}
              </span>
            )}
            <div className="row">
              <button className="link-btn" onClick={() => onNavigate("watch", {})}>
                观察池 <ChevronRight size={14} />
              </button>
              <button className="link-btn" onClick={() => onNavigate("budget", {})}>
                风险预算 <ChevronRight size={14} />
              </button>
            </div>
          </div>
          <div className="daily-metrics">
          {account ? <LiveMetrics {...account}/> : <>
          {localOnly ? (
            <>
              <button className="daily-link" onClick={() => onNavigate("positions")}>
                <small>本地持仓 ›</small>
                <strong>{data.position_monitors?.length ?? "—"} 笔</strong>
              </button>
              <button className="daily-link" onClick={() => onNavigate("signals", { section: "signals" })}>
                <small>已发现候选 ›</small>
                <strong>{data.has_scan ? approvedSignals.length + " 条" : "待扫描"}</strong>
              </button>
              <div>
                <small>OKX 交易通道</small>
                <strong>未接入</strong>
              </div>
            </>
          ) : (
            <>
          <div>
            <small>OKX 账户权益 · 美元</small>
            <strong>{connected && data.global.okx_demo_total_eq_usd != null
              ? fmtNum(data.global.okx_demo_total_eq_usd) : fundsFallback}</strong>
          </div>
          <div>
            <small>浮动盈亏 · 美元</small>
            <strong className={!connected || !data.global.okx_demo_unrealized_pnl_usd ? "" :
              data.global.okx_demo_unrealized_pnl_usd > 0 ? "green" : "red"}>{connected && data.global.okx_demo_unrealized_pnl_usd != null
              ? fmtSignedNum(data.global.okx_demo_unrealized_pnl_usd) : fundsFallback}</strong>
          </div>
          <button className="daily-link" onClick={() => onNavigate("positions")}>
            <small>OKX 持仓 ›</small>
            <strong>{connected && data.global.okx_positions
              ? data.global.okx_positions.length + " 笔" : fundsFallback}</strong>
          </button>
            </>
          )}
          <div>
            <small>本地组合回撤</small>
            <strong className={ddTier === "NORMAL" ? "" : "amber"}>
              {pr?.current_drawdown_pct == null ? "待核算" : fmtPct(-Math.abs(pr.current_drawdown_pct))}
            </strong>
          </div>
          <div className="overview-budget">
            <small>风险占用 / 基础上限</small>
            <strong>{hasRisk ? reservedTotalPct.toFixed(2) + "%" : "待核算"}
              {hasRisk && <small> / {maxBaseCapPct.toFixed(2)}%</small>}
            </strong>
            {hasRisk && <div className="track" aria-hidden="true">
              <i style={{ width: Math.min(100, reservedTotalPct / Math.max(0.01, maxBaseCapPct) * 100) + "%" }} />
            </div>}
          </div>
          </>}
          </div>
        </section>
      )}

      <div className="daily-grid">
        <ScanCoveragePanel
          snapshot={data}
          scanDates={scanDates} onScanDates={onScanDates}
          accountSignals={live ? live.desk ? live.signals : null : undefined}
          rows={events.scanRows}
          scanCoverage={data.scan_coverage}
          dataGaps={data.data_gaps}
          isLost={isLost}
          currentPage="workbench"
          onNavigate={onNavigate}
        />
        {!isLost && (
          <div className="daily-side">
            {account ? <>
              <LiveActivity {...account} compact/>
              <LiveCandidates {...account}/>
              {live?.readable && live.desk && <LiveLimitsSummary desk={live.desk} tz={tz}/>}
              {live?.readable && <LiveHoldings {...account} compact/>}
            </> : <>
            <PaperActivity compact data={data} tz={tz} onNavigate={onNavigate} />
            <ActionPlaybookPanel
              isLost={isLost}
              refreshTrigger={JSON.stringify([data.scanned_at, data.position_monitors?.map((p) => [p.position_id, p.current_stop_price, p.quantity])])}
              onNavigate={onNavigate}
              onRefresh={onRefresh}
              onToast={onToast}
            />
            </>}
          </div>
        )}
      </div>
      </>}

      {view === "budget" && account && <LiveRisk {...account} budget/>}
      {view === "budget" && !account && <>
      <section className="panel status-strip" aria-label="五项运行状态">
        {events.fiveStatuses.map((st) => (
          <div key={st.key}>
            <small>{st.label}</small>
            <strong className={st.tone === "neutral" ? "" : st.tone}>
              <i className="dot" aria-hidden="true" />
              {st.value}
            </strong>
          </div>
        ))}
      </section>

      {/* 4. Funds, Portfolio Drawdown & Risk Budget (Hidden during snapshot loss to prevent stale balance illusion!) */}
      {!isLost && (
        <div className="metrics">
          {/* Card A: OKX Account Equity (USD, shared BTC + US_STOCK pool counted once) */}
          <section className="panel" aria-label="OKX 账户权益">
            <div className="between">
              <span className="label">
                <Wallet size={17} /> OKX 账户权益
              </span>
              <span
                className={`chip ${
                  okxStatus.startsWith("CONNECTED")
                    ? isDemo
                      ? "blue"
                      : "red"
                    : okxStatus === "SYNC_FAILED"
                    ? "red"
                    : ""
                }`}
              >
                {okxStatus === "DISCONNECTED"
                  ? "未连接"
                  : okxStatus === "SYNC_FAILED"
                  ? "同步失败"
                  : isDemo
                  ? "模拟盘"
                  : "实盘"}
              </span>
            </div>

            {okxStatus === "DISCONNECTED" ? (
              <>
                <div className="value muted">
                  未接入 <span>USD</span>
                </div>
                <small>大宗商品、美股与 BTC 永续合约共用 OKX 资金池，单独核算，与人民币账本分开展示。</small>
              </>
            ) : okxStatus === "SYNC_FAILED" ? (
              <>
                <div className="value red">
                  同步失败 <span>待核验</span>
                </div>
                <small>
                  {data.global.okx_demo_error || "网络或鉴权异常"} · 上次有效{" "}
                  <TimeText value={data.global.okx_last_valid_at} tz={tz} />
                </small>
              </>
            ) : (
              <>
                <div className="value">
                  {fmtNum(data.global.okx_demo_total_eq_usd)} <span>USD</span>
                </div>
                <small>
                  可用 <span className="mono">{fmtNum(data.global.okx_demo_avail_usd)} USD</span> · 保证金{" "}
                  <span className="mono">{fmtNum(data.global.okx_demo_margin_used_usd)} USD</span> · 未实现盈亏{" "}
                  <span
                    className={`mono ${
                      (data.global.okx_demo_unrealized_pnl_usd ?? 0) >= 0 ? "green" : "red"
                    }`}
                  >
                    {fmtSignedNum(data.global.okx_demo_unrealized_pnl_usd)} USD
                  </span>
                </small>
              </>
            )}
          </section>

          {/* Card B: Portfolio Drawdown (Local CNY Ledger + Separate Monitor Account Drawdown) */}
          <section className="panel" aria-label="组合回撤">
            <div className="between">
              <span className="label">
                <TrendingDown size={17} /> 组合回撤
              </span>
              <span className={`badge ${ddMeta?.badgeClass ?? "badge-warn"}`}>{ddMeta?.shortLabel ?? "待核验"}</span>
            </div>
            <div className="value">
              {pr?.current_drawdown_pct != null ? (
                <>
                  {fmtPct(-Math.abs(pr.current_drawdown_pct))}
                </>
              ) : (
                <>
                  待核算 <span>CNY 账本</span>
                </>
              )}
            </div>
            <small>
              本地账本 · 历史峰值{" "}
              <span className="mono">
                {pr?.global_high_water_mark != null ? `${fmtNum(pr.global_high_water_mark, 0)} CNY` : "—"}
              </span>{" "}
              · 停机线 <span className="mono">{pr?.drawdown_halt_pct == null ? "—" : fmtPct(-Math.abs(pr.drawdown_halt_pct))}</span>
              {monitorDd != null && (
                <>
                  {" "}
                  · 监控账户回撤{" "}
                  <span className="mono">
                    {monitorDd > 0 ? `−${monitorDd.toFixed(2)}%` : `${monitorDd.toFixed(2)}%`}
                  </span>
                </>
              )}
            </small>
          </section>

          {/* Card C: Nominal Risk Budget (Committed includes pending OMS; non-negative new reserve) */}
          <section className="panel" aria-label="名义风险预算">
            <div className="between">
              <span className="label">
                <Gauge size={17} /> 名义风险预算
              </span>
              <span className="chip">剩余 {hasRisk ? `${availablePct.toFixed(2)}%` : "—"}</span>
            </div>
            {!hasRisk ? (
              <>
                <div className="value muted">
                  待核算 <span>/ {fmtPct(reportedCap, false)}</span>
                </div>
                <small>运行扫描后核算在途持仓、待确认委托与候选预留。预算不代表可下单金额。</small>
              </>
            ) : (
              <>
                <div className="value">
                  {reservedTotalPct.toFixed(2)}% <span>/ {maxBaseCapPct.toFixed(2)}%</span>
                </div>
                <div className="track" aria-hidden="true">
                  <i
                    style={{
                      width: `${Math.min(100, (committedPct / Math.max(maxBaseCapPct, 0.01)) * 100)}%`,
                      background: "var(--green)",
                    }}
                  />
                  <i
                    style={{
                      width: `${Math.min(100, (scanNewReservedPct / Math.max(maxBaseCapPct, 0.01)) * 100)}%`,
                      background: "var(--blue)",
                    }}
                  />
                </div>
                <small>
                  <span className="green" style={{ marginRight: 10 }}>
                    已承诺（含待确认） {committedPct.toFixed(2)}%
                  </span>
                  <span className="blue">新增预留 {scanNewReservedPct.toFixed(2)}%</span> · 预算不代表可下单金额
                </small>
              </>
            )}
          </section>
        </div>
      )}

      </>}

      {view === "watch" && !isLost && (
          <div className="stack" style={{ marginTop: 4 }}>
            {/* Quick Candidate Signals & Open Positions */}
            <div className="grid-2">
              {account ? <LiveCandidates {...account}/> : <div className="card" style={{ background: "var(--bg-inset)" }}>
                <div className="card-header">
                  <div className="card-title">今日策略候选信号 ({approvedSignals.length})</div>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => onNavigate("signals", { section: "signals" })}
                  >
                    全部信号与图表
                  </button>
                </div>
                {!data.has_scan ? (
                  <div className="empty-state">
                    尚未运行本轮扫描。
                    <div style={{ marginTop: 8 }}>
                      <button className="btn btn-sm" onClick={() => onNavigate("signals", { section: "signals" })}>
                        前往信号页扫描
                      </button>
                    </div>
                  </div>
                ) : approvedSignals.length === 0 ? (
                  <div className="empty-state">近 3 根执行周期 K 线无新触发候选信号。</div>
                ) : (
                  <div style={{ display: "grid", gap: 8 }}>
                    {approvedSignals.slice(0, 4).map((sig) => {
                      const blockedByAccount = sig.market !== "A_SHARE" && !events.effectiveOkxAllowed;
                      return (
                        <div key={`${sig.market}-${sig.symbol}-${sig.signal_date}`} className="record-card">
                          <div className="between">
                            <div className="row" style={{ gap: 6 }}>
                              <strong>{sig.symbol}</strong>
                              {sig.symbol_name && <small>{sig.symbol_name}</small>}
                              <span className={`chip ${sig.direction === "LONG" ? "green" : "red"}`}>
                                {displayCode(sig.direction)}
                              </span>
                              {blockedByAccount && <span className="chip red">账户限制增仓</span>}
                            </div>
                            <div className="row" style={{ gap: 6 }}>
                              <button
                                type="button"
                                className="btn btn-sm"
                                onClick={() =>
                                  onNavigate("signals", {
                                    section: "signals",
                                    market: sig.market,
                                    symbol: sig.symbol,
                                    direction: sig.direction,
                                    signalDate: sig.signal_date,
                                    expectedRecordKey: `sig:${sig.market}:${sig.symbol}:${sig.direction}:${sig.signal_date}`,
                                  })
                                }
                              >
                                <Eye size={12} /> 看图
                              </button>
                              <button aria-haspopup="dialog"
                                type="button"
                                className="btn btn-primary btn-sm"
                                onClick={() => openSignalDrawer(sig)}
                              >
                                预览下单
                              </button>
                            </div>
                          </div>
                          <small className="mono">
                            参考价 {fmtPrice(sig.entry_price)} · 止损 {fmtPrice(sig.stop_price)} ·{" "}
                            {fmtRRDisplay(sig, fw?.exit_mode, fw?.pullback_ma_period)} · {sig.signal_date}
                          </small>
                        </div>
                      );
                    })}
                  </div>
                )}
              </div>}

              {/* Direction Filter & Latest Execution Summary */}
              <div className="card" style={{ background: "var(--bg-inset)" }}>
                <div className="card-header">
                  <div className="card-title">
                    <TrendingUp size={15} /> 方向指标与执行摘要
                  </div>
                  <button type="button" className="btn btn-sm" onClick={() => onNavigate("risk")}>
                    进入风控页
                  </button>
                </div>
                <table className="resp-table">
                  <thead>
                    <tr>
                      <th>市场</th>
                      <th>方向过滤 (MA60)</th>
                      <th>基准 / MA60</th>
                      <th style={{ textAlign: "right" }}>穿越</th>
                    </tr>
                  </thead>
                  <tbody>
                    {marketRows.map((m) => {
                      const reg = data.regimes?.[m];
                      if (!reg) {
                        return (
                          <tr key={m}>
                            <td>{MARKET_LABELS[m]}</td>
                            <td data-label="方向过滤" className="muted">
                              待扫描
                            </td>
                            <td data-label="基准 / MA60" className="mono">
                              —
                            </td>
                            <td>—</td>
                          </tr>
                        );
                      }
                      const tone =
                        reg.direction_state === "LONG_ONLY"
                          ? "green"
                          : reg.direction_state === "SHORT_ONLY"
                          ? "red"
                          : "amber";
                      return (
                        <tr key={m}>
                          <td>
                            {MARKET_LABELS[m]} <small>({reg.benchmark})</small>
                          </td>
                          <td data-label="方向过滤">
                            <span className={`chip ${tone}`} title={reg.direction_state || reg.regime}>{displayCode(reg.direction_state || reg.regime)}</span>
                          </td>
                          <td data-label="基准 / MA60" className="mono">
                            {fmtPrice(reg.benchmark_close)} / {fmtPrice(reg.daily_ma60)}
                          </td>
                          <td className="mono">{reg.cross_count_20 ?? 0} 次</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>

                {live ? <div className="metric-row"><span>最近实盘对账</span>
                    <TimeText value={live.desk?.reconcile?.checked_at} tz={tz} emptyLabel="尚未对账"/></div>
                  : <div style={{ marginTop: 12, paddingTop: 10, borderTop: "1px solid var(--line)" }}>
                  <div className="metric-row">
                    <span>最近对账状态</span>
                    <span className={`badge ${recMeta.badgeClass}`}>{recMeta.label}</span>
                  </div>
                  <div className="metric-row">
                    <span>最近对账时间</span>
                    <TimeText value={data.last_reconcile?.checked_at} tz={tz} showRawToggle />
                  </div>
                  {data.okx_auto?.last_summary && (
                    <div className="metric-row">
                      <span>最近自动执行摘要</span>
                      <span style={{ textAlign: "right", fontSize: 12 }}>{data.okx_auto.last_summary}</span>
                    </div>
                  )}
                  {data.last_flatten && (
                    <div className="metric-row">
                      <span>最近紧急全平记录</span>
                      <span
                        className={`badge ${
                          (FLATTEN_STATUS_META[data.last_flatten.status] || FLATTEN_STATUS_META.FLATTEN_FAILED)
                            .badgeClass
                        }`}
                      >
                        {displayCode(data.last_flatten.status)}（剩余 {data.last_flatten.remaining_positions_count ?? "未核实"}）
                      </span>
                    </div>
                  )}
                  <small style={{ display: "block", marginTop: 6 }}>
                    策略版本 <span className="mono">{data.runtime_meta?.rule_version || fw?.rule_version || "—"}</span> ·
                    配置哈希 <span className="mono">{data.runtime_meta?.config_hash || "—"}</span> · 组合回撤{" "}
                    <span className="mono">{pr?.current_drawdown_pct == null ? "待核算" : fmtPct(-Math.abs(pr.current_drawdown_pct))}</span>
                  </small>
                </div>}
              </div>
            </div>

            {!live && <MarketCapacity slots={pr?.market_slots} />}

            <WatchPool
              marketOnly={!!live}
              data={data}
              inspect={(item) =>
                onNavigate("signals", {
                  section: "signals",
                  market: item.market,
                  symbol: item.symbol,
                })
              }
            />
          </div>
      )}
    </div>
  );
}
