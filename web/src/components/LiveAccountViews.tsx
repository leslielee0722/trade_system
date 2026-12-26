import { useEffect, useRef, type Dispatch, type SetStateAction } from "react";
import { ArrowRight, ChevronRight, ClipboardList, History, ShieldCheck, ShieldAlert } from "lucide-react";
import type { DashboardPayload, LiveDesk } from "../api";
import type { LiveAccount } from "../hooks/useManualLive";
import type {
  ActivityFilter,
  CrossPageContext,
  DisplayTimezone,
  PositionsPageState,
  PositionsView,
  PrimaryPage,
  SettingsPageState,
} from "../types/navigation";
import { amount, liveStatus, openChoice, side, validCoverage, liveProtection } from "../utils/account";
import { liveActivityRows } from "../utils/liveActivity";
import {
  MARKET_LABELS,
  matchesSwapInstrument,
  RECONCILE_STATUS_META,
  resolveDefaultInstId,
} from "../utils/format";
import { LiveLimitsSummary, LiveRecords } from "../pages/LiveRecords";
import { DisplayPreferences, SettingsTabs, PositionsTabs } from "./AccountNavigation";
import { lazy, Suspense } from "react";
import { OrderRecords } from "./OrderRecords";
import { TimeText } from "./TimeText";

const RuleHistory = lazy(() => import("./RuleHistory").then((module) => ({ default: module.RuleHistory })));
interface Context {
  live: LiveAccount;
  onNavigate: (page: PrimaryPage, ctx?: CrossPageContext) => void;
  tz: DisplayTimezone;
}

function Protection({ live }: { live: LiveAccount }) {
  const state = liveProtection(live.desk, live.evidenceCurrent);
  const meta = RECONCILE_STATUS_META[state];
  if (!meta || state === "UNKNOWN" || state === "NEVER_RUN") return <span className="chip amber">保护待核验</span>;
  return <span className={"badge " + meta.badgeClass}>{meta.label}</span>;
}

export function LiveMetrics({ live, onNavigate }: Context) {
  const { desk, readable, pending } = live;
  return (
    <>
      <div>
        <small>上次核实权益 · 美元</small>
        <strong>{readable ? amount(desk?.daily?.equity, true) : "—"}</strong>
      </div>
      <button className="daily-link" onClick={() => onNavigate("signals", { section: "signals" })}>
        <small>策略候选 ›</small>
        <strong>{desk ? live.signals.length + " 条" : "—"}</strong>
      </button>
      <button className="daily-link" onClick={() => onNavigate("positions")}>
        <small>OKX 持仓 ›</small>
        <strong>{readable && desk ? desk.positions.length + " 笔" : "—"}</strong>
      </button>
      <button
        className="daily-link"
        onClick={() => onNavigate("orders", { section: "oms", pendingOnly: pending.length > 0 })}
      >
        <small>近期未确认委托 ›</small>
        <strong className={pending.length ? "amber" : ""}>{readable ? pending.length + " 笔" : "—"}</strong>
      </button>
      <button className="daily-link overview-budget" onClick={() => onNavigate("risk", { section: "reconcile" })}>
        <small>持仓与保护 ›</small>
        <strong>
          <Protection live={live} />
        </strong>
      </button>
    </>
  );
}

export function LiveCandidates({ live, onNavigate, tz }: Context) {
  const { signals, desk, busy, noOpen } = live;
  return (
    <section
      className={"panel account-rows playbook" + (signals.length ? " has-candidates" : "")}
      aria-label="策略候选"
    >
      <div className="between">
        <h2 className="row">
          <ClipboardList size={17} />
          策略候选{desk ? " · " + signals.length : ""}
        </h2>
        <button className="link-btn" onClick={() => onNavigate("signals", { section: "signals" })}>
          全部信号与图表 <ChevronRight size={14} />
        </button>
      </div>
      {!desk ? (
        <p className="muted">等待实盘信号</p>
      ) : !signals.length ? (
        <p className="muted">暂无符合条件的实盘候选</p>
      ) : (
        signals.slice(0, 4).map((s) => (
          <article className="between" key={[s.attempt_id, s.symbol, s.direction].join("/")}>
            <div>
              <button
                className="link-btn instrument-link"
                onClick={() =>
                  onNavigate("signals", {
                    section: "signals",
                    symbol: s.symbol,
                    market: s.market,
                    direction: s.direction,
                    signalDate: s.signal_date,
                  })
                }
              >
                <strong>
                  {s.symbol} {s.symbol_name}
                </strong>
                <span className={s.direction === "LONG" ? "green" : "red"}>{side(s.direction)}</span>
                <ChevronRight size={14} />
              </button>
              <small>
                {MARKET_LABELS[s.market]} · {s.signal_date}
              </small>
              {s.restriction ? <small className="amber">{s.restriction}</small> :
                <small>最迟有效至 <TimeText value={new Date(s.signal_deadline * 1000).toISOString()} tz={tz} compact={false} /></small>}
              <div className="candidate-prices">
                <span>参考 {amount(s.entry_price)}</span>
                <span>止损 {amount(s.stop_price)}</span>
              </div>
            </div>
            <button
              type="button"
              className="btn btn-sm"
              aria-haspopup="dialog"
              disabled={noOpen || busy || !!s.restriction}
              onClick={() => live.choose(openChoice(s))}
            >
              核对开仓
            </button>
          </article>
        ))
      )}
      <div className="between">
        <small>OKX 永续合约 · A 股仅模拟</small>
        <button className="link-btn" disabled={live.reading || busy} onClick={live.refresh}>
          刷新信号
        </button>
      </div>
    </section>
  );
}

function HoldingsDetail({ live, p, onNavigate, tz }: Context & { p: LiveDesk["positions"][number] }) {
  const row = p.protection;
  const verified = live.evidenceCurrent && validCoverage(p);
  const history = live.orders.filter(
    (order) => order.direction === p.direction && matchesSwapInstrument(p.market, p.symbol, order.inst_id),
  );
  return (
    <div className="workbench-grid live-evidence">
      <div className="record-card">
        <div className="between">
          <strong>
            {p.inst_id || p.symbol} · {side(p.direction)}
          </strong>
          <span className={"chip " + (verified ? "green" : "amber")}>
            {verified ? "止损已核验" : "止损待核验"}
          </span>
        </div>
        <div className="queue-list">
          <div className="queue-item">
            <div className="queue-item-main">
              <b>持仓数量</b>
              <small>交易所按合约张数，账本按标的数量</small>
            </div>
            <div className="holding-quantities">
              <strong>交易所 {p.contracts ? amount(p.contracts) + " 张" : "待核验"}</strong>
              <small>账本 {amount(p.quantity)}</small>
            </div>
          </div>
          <div className="queue-item">
            <div className="queue-item-main">
              <b>有效止损保护覆盖</b>
              <small>{verified ? "止损保护覆盖本次核验的持仓" : "请核对持仓与保护单"}</small>
            </div>
            <strong>
              {row?.protected != null && Number.isFinite(row.protected)
                ? amount(row.protected) + " / " + amount(row.contracts) + " 张"
                : "待核验"}
            </strong>
          </div>
          <div className="queue-item">
            <div className="queue-item-main">
              <b>持仓均价 / 账本止损</b>
              <small>以交易所核对结果为准</small>
            </div>
            <strong>
              {amount(p.avg_entry_price)} / {amount(p.current_stop_price)}
            </strong>
          </div>
        </div>
      </div>
      <div className="record-card">
        <div className="metric-row">
          上次标记价 <b>{amount(row?.mark_price)}</b>
        </div>
        <div className="metric-row">
          预估强平价 <b>{amount(row?.liquidation_price || null)}</b>
        </div>
        <div className="metric-row">
          杠杆 <b>{row?.leverage ? amount(row.leverage) + " 倍" : "待核验"}</b>
        </div>
      </div>
      <details className="record-card order-timeline">
        <summary>委托时间线 · {p.symbol}</summary>
        <small>仅展示本账户近期可核实的同合约、同方向委托，按提交时间排序。</small>
        {!history.length && <p className="muted">未找到对应委托记录。</p>}
        {[...history]
          .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at))
          .map((order) => (
            <div className="metric-row" key={order.cl_ord_id}>
              <div>
                <strong>{liveStatus(order.state)}</strong> · 成交 {amount(order.filled_sz)} /{" "}
                {amount(order.requested_sz)} 张
                <small>
                  <TimeText value={order.created_at} tz={tz} />
                </small>
              </div>
              <button
                type="button"
                className="link-btn"
                onClick={() =>
                  onNavigate("orders", {
                    section: "oms",
                    clOrdId: order.cl_ord_id,
                    instId: order.inst_id,
                    expectedRecordKey: "oms:" + order.cl_ord_id,
                  })
                }
              >
                查看对应委托 <ArrowRight size={14} />
              </button>
            </div>
          ))}
      </details>
    </div>
  );
}

export function LiveHoldings({
  live,
  onNavigate,
  tz,
  compact = false,
  state,
}: Context & {
  compact?: boolean;
  state?: PositionsPageState;
}) {
  const target = useRef<HTMLElement>(null);
  const { desk, busy, blocked, readable, pending } = live;
  const rows = readable ? (desk?.positions ?? []) : [];
  const active =
    state?.focusInstId &&
    rows.find(
      (p) =>
        (p.inst_id === state.focusInstId || resolveDefaultInstId(p.market, p.symbol) === state.focusInstId) &&
        (!state.focusDirection || state.focusDirection === p.direction),
    );
  const focusKey = active ? active.position_id : "";
  useEffect(() => {
    if (!focusKey || !target.current) return;
    target.current.scrollIntoView({ block: "center" });
    target.current.focus({ preventScroll: true });
  }, [focusKey]);

  return (
    <section className="panel account-rows" aria-label="持仓与委托总览">
      <div className="between">
        <div className="row">
          <h2>持仓与保护</h2>
          <Protection live={live} />
        </div>
        {compact ? (
          <button className="link-btn" onClick={() => onNavigate("positions")}>
            查看持仓 <ChevronRight size={14} />
          </button>
        ) : (
          <button
            className={"chip jump-orders " + (pending.length ? "amber" : "")}
            disabled={!readable}
            onClick={() => onNavigate("orders", { section: "oms", pendingOnly: pending.length > 0 })}
          >
            未确认委托 {readable ? pending.length : "—"} 笔 <ChevronRight size={13} />
          </button>
        )}
      </div>
      {readable && state?.focusInstId && !active && <p className="warn-box">原持仓已变化，请核对当前记录。</p>}
      {!readable ? (
        <p className="muted">账户待核验，暂不显示仓位。</p>
      ) : !rows.length ? (
        <p className="muted">账本暂无持仓记录</p>
      ) : (
        rows.slice(0, compact ? 3 : undefined).map((p) => (
          <article
            key={p.position_id}
            className={"between " + (p === active ? "row-target-highlight" : "")}
            ref={p === active ? target : undefined}
            tabIndex={p === active ? -1 : undefined}
          >
            <div>
              <button
                className="link-btn instrument-link"
                onClick={() =>
                  onNavigate("signals", {
                    section: "signals",
                    market: p.market,
                    symbol: p.symbol,
                    direction: p.direction,
                  })
                }
              >
                <strong>{p.symbol}</strong>{" "}
                <span className={p.direction === "LONG" ? "green" : "red"}>{side(p.direction)}</span>
                <ChevronRight size={14} />
              </button>
              {compact ? (
                <small>
                  {amount(p.contracts)} 张 · 均价 {amount(p.avg_entry_price)} · 止损 {amount(p.current_stop_price)}
                  <span className={live.evidenceCurrent && validCoverage(p) ? "green" : "amber"}>
                    {live.evidenceCurrent && validCoverage(p) ? "止损已覆盖" : "止损待核实"}
                  </span>
                </small>
              ) : (
                <small>
                  {MARKET_LABELS[p.market]} · {p.closing ? "平仓待核对" : "实盘持仓"}
                </small>
              )}
            </div>
            <button
              className="btn btn-sm"
              disabled={busy || blocked || p.closing || !p.contracts || !p.inst_id}
              aria-haspopup="dialog"
              onClick={() =>
                live.choose({
                  action: "CLOSE",
                  market: p.market,
                  symbol: p.symbol,
                  direction: p.direction,
                })
              }
            >
              {p.closing ? "平仓待核对" : "核对平仓"}
            </button>
            {!compact && <HoldingsDetail p={p} live={live} onNavigate={onNavigate} tz={tz} />}
          </article>
        ))
      )}
      <div className="between account-reconcile">
        <small>
          {desk?.reconcile?.checked_at ? (
            <>
              上次对账 <TimeText value={desk.reconcile.checked_at} tz={tz} compact={false} />
            </>
          ) : (
            "尚未对账"
          )}
        </small>
        <button type="button" className="btn btn-sm" disabled={busy || blocked} onClick={live.reconcile}>
          核对实盘与保护单
        </button>
      </div>
    </section>
  );
}

export function LiveActivity({
  live,
  onNavigate,
  tz,
  compact = false,
  filter,
  onFilter,
}: Context & {
  compact?: boolean;
  filter?: ActivityFilter;
  onFilter?: (value: ActivityFilter) => void;
}) {
  const { desk, readable } = live;
  const query = filter?.query.trim();
  const { records, closures, close, canCheck, message } = liveActivityRows(readable ? desk : undefined, filter);
  return (
    <section
      className={"panel activity account-rows live-records " + (compact ? "compact" : "")}
      aria-label="实盘执行记录"
    >
      <div className="between">
        <h2 className="row">
          <History size={17} />
          {compact ? "最近实盘执行" : close ? "平仓进度" : "实盘记录"}
        </h2>
        {canCheck ? (
          <button className="btn btn-sm" disabled={live.busy || live.reading} onClick={live.reconcile}>
            核对实盘与保护单
          </button>
        ) : !filter?.receipt && (
          <button className="link-btn" onClick={() => onNavigate(compact ? "activity" : "orders")}>
            {compact ? "全部记录" : "查看委托回报"} <ArrowRight size={14} />
          </button>
        )}
      </div>
      <div className="automation-states">
        <span>执行方式</span>
        <b>逐笔人工确认</b>
        <span>OKX 实盘</span>
      </div>
      {filter && onFilter && (
        <div className="between activity-filter">
          <input
            type="search"
            placeholder="代码、合约、单号或成交编号"
            aria-label="搜索实盘标的"
            value={filter.receipt && filter.receipt.account !== desk?.account ? "" : filter.query}
            maxLength={64}
            onChange={(e) => onFilter({ venue: "OKX", query: e.target.value })}
          />
          {query && (
            <button className="link-btn" onClick={() => onFilter({ venue: "ALL", query: "" })}>
              清除筛选
            </button>
          )}
          {filter.signalDate && <small>信号日 {filter.signalDate} · 请核对方向与单号</small>}
        </div>
      )}
      {!readable ? (
        <p className="muted">账户核验后显示记录。</p>
      ) : message ? (
        <p className="warn-box" role="status">{message}</p>
      ) : (
        !records.length &&
        !closures.length && <p className="muted">{query ? "没有匹配的实盘记录" : "暂无实盘记录"}</p>
      )}
      {readable && desk && (
        <LiveRecords
          desk={{
            ...desk,
            closures: closures.slice(0, compact ? 1 : undefined),
            confirmations: records.slice(0, compact ? 3 : undefined),
          }}
          tz={tz}
          compact={compact}
          filtered={!!query}
        />
      )}
    </section>
  );
}

export function LivePositions({
  view,
  state,
  setState,
  ...context
}: Context & {
  view: PositionsView;
  state: PositionsPageState;
  setState: Dispatch<SetStateAction<PositionsPageState>>;
}) {
  const { live, tz, onNavigate } = context;
  const { pending, readable, desk } = live;
  const ids = new Set(pending.map((o) => o.cl_ord_id));
  const orders =
    readable && desk
      ? [...live.orders].sort((a, b) => Number(ids.has(b.cl_ord_id)) - Number(ids.has(a.cl_ord_id)))
      : [];
  return (
    <div className="stack">
      <PositionsTabs live view={view} pending={pending.length} onNavigate={onNavigate} />
      {view === "positions" && (
        <>
          <LiveHoldings {...context} state={state} />
          <LiveActivity {...context} compact />
        </>
      )}
      {view === "orders" &&
        readable &&
        state.focusClOrdId &&
        !orders.some((order) => order.cl_ord_id === state.focusClOrdId) && (
          <p className="warn-box" role="status">
            未找到原委托，请核对下方最近记录。
          </p>
        )}
      {view === "orders" &&
        (readable ? (
          <OrderRecords
            live
            orders={orders}
            pending={pending}
            pendingCount={pending.length}
            tz={tz}
            focusId={state.focusClOrdId}
            value={state.orderFilter}
            onChange={(orderFilter) => setState((prev) => ({ ...prev, orderFilter, focusClOrdId: null }))}
          />
        ) : (
          <section className="panel empty-state">账户核验后显示实盘委托。</section>
        ))}
      {view === "activity" && (
        <LiveActivity
          {...context}
          filter={state.activityFilter}
          onFilter={(activityFilter) => setState((prev) => ({ ...prev, activityFilter }))}
        />
      )}
    </div>
  );
}

export function LiveRisk({ budget = false, ...context }: Context & { budget?: boolean }) {
  const { live, onNavigate } = context;
  const { desk, readable, pending, noOpen } = live;
  const Icon = noOpen ? ShieldAlert : ShieldCheck;
  return (
    <div className="stack">
      <section className="panel account-rows" aria-label="当前限制与处理方法">
        <div className="between">
          <div className="row">
            <Icon size={18} className={noOpen ? "amber" : "blue"} />
            <h2>{budget ? "实盘风险预算" : "当前限制与处理方法"}</h2>
          </div>
          <span className="chip">{!readable ? "待核验" : noOpen ? "已暂停开仓" : "逐笔预检"}</span>
        </div>
        <div className="metric-row">
          实盘账户<b>{readable ? desk?.account : "待核验"}</b>
        </div>
        <div className="metric-row">
          近期未确认委托
          <button
            className="link-btn"
            disabled={!readable}
            onClick={() => onNavigate("orders", { section: "oms", pendingOnly: pending.length > 0 })}
          >
            {readable ? pending.length : "—"} 笔 <ChevronRight size={14} />
          </button>
        </div>
        <div className="metric-row">
          保护核对 <Protection live={live} />
        </div>
        <small>
          {budget
            ? "实盘风险按每笔委托预检。账户未回传的权益和额度不参与展示。"
            : "先核对当前持仓、未确认委托与保护单。存在差异时请在 OKX 核对回报，避免重复提交。"}
        </small>
        {readable && desk && (
          <div className="metric-row">
            后台巡检
            <b className={live.watched ? "green" : "amber"}>{live.watched ? "巡检已核对" : "待核验或已过期"}</b>
          </div>
        )}
        {readable && desk?.monitor?.at && (
          <small>
            上次巡检{" "}
            <TimeText value={new Date(desk.monitor.at * 1000).toISOString()} tz={context.tz} compact={false} />
          </small>
        )}
        {readable &&
          live.warnings.map((w) => (
            <p className="warn-box" key={w}>
              {w}
            </p>
          ))}
        {readable &&
          desk?.positions.map((p) => (
            <div className="metric-row" key={p.position_id}>
              {p.inst_id || p.symbol} · {side(p.direction)}
              <b className={live.evidenceCurrent && validCoverage(p) ? "green" : "amber"}>
                {live.evidenceCurrent && validCoverage(p) ? "已核验" : "待核验"} · 保护{" "}
                {amount(p.protection?.protected)} / {amount(p.contracts)} 张
              </b>
            </div>
          ))}
      </section>
      {readable && desk && <LiveLimitsSummary desk={desk} tz={context.tz} />}
      <LiveHoldings {...context} />
      <LiveActivity {...context} compact />
    </div>
  );
}

export function LiveSettings({
  live,
  tz,
  onNavigate,
  data,
  state,
  setState,
  onChangeTz,
}: Context & {
  data: DashboardPayload;
  state: SettingsPageState;
  setState: (state: SettingsPageState) => void;
  onChangeTz: (tz: DisplayTimezone) => void;
}) {
  const { desk, readable } = live;
  return (
    <div className="stack">
      <details className="panel-disclosure">
        <summary>账户与运行状态 · 逐笔人工确认</summary>
        <div className="metric-row">
          实盘账户<b>{readable ? desk?.account : "待核验"}</b>
        </div>
        <div className="metric-row">
          执行权限<b>{!readable ? "待核验" : live.noOpen ? "已暂停开仓" : "逐笔预检"}</b>
        </div>
        <div className="metric-row">
          策略版本<b>{data.runtime_meta?.rule_version || "待核验"}</b>
        </div>
        <button className="link-btn" onClick={() => onNavigate("risk")}>
          查看风控与对账 <ChevronRight size={14} />
        </button>
      </details>
      <DisplayPreferences tz={tz} onChangeTz={onChangeTz} />
      <SettingsTabs state={state} setState={setState} />
      {state.subTab === "audit_rules" ? (
        <Suspense fallback={<p role="status">读取变更记录…</p>}>
          <RuleHistory tz={tz} isLost={live.stale} />
        </Suspense>
      ) : (
        <section className="panel account-rows">
          {state.subTab === "connection" && (
            <>
              <div className="between">
                <h2>OKX 实盘账户</h2>
                <button className="btn btn-sm" disabled={live.reading} onClick={live.refresh}>
                  更新连接状态
                </button>
              </div>
              <div className="metric-row">
                实盘密钥标识<b>{readable ? desk?.account : desk && !desk.configured ? "未配置" : "待核验"}</b>
              </div>
              <div className="metric-row">
                当前权限<b>{!desk ? "待核验" : desk.operator ? "操作员" : "仅查看"}</b>
              </div>
              <small>实盘使用服务端独立配置的密钥。切换账户不会更改连接或开关。</small>
            </>
          )}
          {state.subTab === "automation" && (
            <>
              <h2>实盘执行方式</h2>
              <div className="metric-row">
                自动执行<b>关闭 · 需逐笔人工确认</b>
              </div>
              <p>策略生成候选后，在信号页核对开仓。在持仓页核对平仓。每笔新委托都需要独立预检。</p>
              <button className="link-btn" onClick={() => onNavigate("signals", { section: "signals" })}>
                查看策略候选 <ChevronRight size={14} />
              </button>
            </>
          )}
          {state.subTab === "notifications" && (
            <>
              <h2>通知与扫描</h2>
              <div className="metric-row">
                共享行情扫描
                <b>
                  {data.webhooks?.scan_interval_minutes != null
                    ? "每 " + data.webhooks.scan_interval_minutes + " 分钟"
                    : "待核验"}
                </b>
              </div>
              <div className="metric-row">
                系统通知开关
                <b>{data.webhooks?.enabled == null ? "待核验" : data.webhooks.enabled ? "已启用" : "已关闭"}</b>
              </div>
              <small>两盘共享行情。系统通知开关不代表委托成交。切换账户不会扫描或推送。</small>
              <button className="link-btn" onClick={() => onNavigate("signals", { section: "scan_job" })}>
                查看扫描任务 <ChevronRight size={14} />
              </button>
            </>
          )}
        </section>
      )}
    </div>
  );
}
