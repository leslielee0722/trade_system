import { useEffect, useState } from "react";
import { ArrowRight, History } from "lucide-react";
import { api, type DashboardPayload, type OMSOrderItem, type PaperAutomation } from "../api";
import type { ActivityFilter, CrossPageContext, DisplayTimezone, PrimaryPage } from "../types/navigation";
import { fmtPrice, OMS_STATE_META, snapshotOrders } from "../utils/format";
import { TimeText } from "./TimeText";

type Decision = PaperAutomation["records"][number];
type Props = {
  data: DashboardPayload;
  tz: DisplayTimezone;
  compact?: boolean;
  filter?: ActivityFilter;
  onFilter?: (filter: ActivityFilter) => void;
  onRefresh?: () => void;
  onNavigate: (page: PrimaryPage, ctx?: CrossPageContext) => void;
};

const actions: Record<string, string> = {
  buy: "买入", sell: "卖出", MOVE_STOP: "调整止损", AUTO_MOVE_BREAKEVEN: "移动保本止损",
  AUTO_ENTRY_OCO: "开仓", AUTO_CLOSE: "平仓", AUTO_PYRAMID: "加仓", SKIP_ADD: "加仓",
  CHECK: "检查", PAUSE_ENTRY: "暂停开仓", PAUSED_CALENDAR: "交易日历检查", STALE: "行情检查",
  EMERGENCY_FLATTEN: "紧急全平", EMERGENCY_FLATTEN_MARKET: "市场全平",
  SL_REPLACE_FAIL_FREEZE: "止损替换失败", POST_FILL_PROTECTION_GAP_HALT: "成交后保护不足",
};

const labels: Record<string, string> = {
  SKIPPED: "已跳过", FILLED: "已成交", REJECTED: "已拒单", SUBMITTING: "提交待核对",
  UPDATED: "已更新", PROTECTED_OK: "保护已核实", ERROR: "执行异常", FAILED: "执行失败",
  HALTED: "已暂停", EXECUTED_OK: "已检查", EXECUTED: "已执行", IDEMPOTENT_REPLAY: "重复请求",
};

function signalDay({ detail }: Decision) {
  return detail.signal_date || detail.signal?.signal_date;
}

function outcome(record: Decision, orders: OMSOrderItem[]) {
  const { status, action, detail } = record;
  // Older OKX rows inherited EXECUTED_OK from the cycle, including skipped entries.
  const skipped = action === "DEMO_VENUE_UNLISTED" || action.startsWith("SKIP_") ||
    action.startsWith("PAUSE") || status === "skipped";
  const order = !skipped && record.venue === "OKX" && detail.cl_ord_id
    ? orders.find(o => o.cl_ord_id === detail.cl_ord_id && o.inst_id === record.symbol && o.simulated === 1)
    : undefined;
  const state = skipped ? "SKIPPED" : (order?.state || status).toUpperCase();
  const label = labels[state] ?? OMS_STATE_META[state]?.label ?? "待核验";
  const tone = ["FILLED", "PROTECTED_OK", "UPDATED"].includes(state) ? "green"
    : ["REJECTED", "ERROR", "FAILED", "HALTED"].includes(state) ? "red" : "amber";
  const note = record.venue === "AS01" && state === "FILLED" && detail.order
    ? detail.order.qty + " 股 · 成交价 ¥" + detail.order.price
    : order && order.filled_sz > 0
    ? "已成 " + order.filled_sz + " / " + order.requested_sz + " 张" +
      (order.avg_fill_price > 0 ? " · 均价 " + fmtPrice(order.avg_fill_price) : "")
    : order?.error_msg || (record.venue === "OKX" && ["ERROR", "FAILED"].includes(state)
      ? "执行异常，请先核对委托与持仓，避免重复提交" : "") || detail.exit_reason || record.reason ||
      (action === "DEMO_VENUE_UNLISTED" ? "模拟盘未上架该合约" : "");
  return { label, tone, note, order, skipped, actionLabel: actions[action] ?? (skipped ? "开仓检查" : "执行检查") };
}

function recentRows(records: Decision[], compact: boolean, orders: OMSOrderItem[]) {
  const rows: Array<ReturnType<typeof outcome> & { record: Decision; count: number }> = [];
  for (const record of records) {
    const result = outcome(record, orders);
    const last = rows[rows.length - 1];
    // Only merge adjacent identical skips in the overview. Never group orders or fills.
    if (compact && last?.skipped && result.skipped && last.record.venue === record.venue &&
        last.record.symbol === record.symbol && last.record.action === record.action && last.note === result.note &&
        signalDay(last.record) === signalDay(record) &&
        last.record.detail.direction === record.detail.direction && last.record.detail.strategy === record.detail.strategy) {
      last.count++;
    } else {
      if (compact && rows.length === 3) break;
      rows.push({ ...result, record, count: 1 });
    }
  }
  return rows;
}

function switchLabel(enabled?: boolean) {
  return enabled === true ? "开启" : enabled === false ? "关闭" : "待核验";
}

export function PaperActivity({ data, tz, compact = false, filter, onFilter, onNavigate, onRefresh }: Props) {
  const [result, setResult] = useState<{ key: string; value: PaperAutomation | null }>();
  const [retry, setRetry] = useState(0);
  const [arming, setArming] = useState(false);
  const [feedback, setFeedback] = useState("");
  const { venue, query, signalMarket } = filter ?? { venue: "ALL", query: "" };
  const term = query.trim().toUpperCase();
  const key = JSON.stringify([venue, term, signalMarket, retry]);
  const feed = result?.key === key ? result.value : undefined;
  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    const timer = window.setTimeout(async () => {
      try {
        const value = await api.paperRecords(venue, term, signalMarket, controller);
        if (active) setResult({ key, value });
      } catch {
        if (active) setResult({ key, value: null });
      }
    }, term && !signalMarket ? 200 : 0);
    return () => {
      active = false;
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [data, key, venue, term, signalMarket]);

  const rows = recentRows(feed?.records ?? [], compact, snapshotOrders(data));

  return (
    <section className={compact ? "panel activity compact" : "panel activity"} aria-label="模拟执行记录">
      <div className="between">
        <h2 className="row"><History size={17} />{compact ? "最近模拟执行" : "自动执行流水"}</h2>
        {compact && <button className="link-btn" onClick={() => onNavigate("activity", {})}>
          全部记录 <ArrowRight size={14} />
        </button>}
      </div>
      <div className="automation-states">
        <span>自动交易开关</span>
        <span>A 股 <b>{switchLabel(feed?.enabled)}</b></span>
        <span>OKX <b>{switchLabel(data.okx_auto?.enabled)}</b></span>
      </div>
      {!compact && feed && <div>
        <small>A 股走本地模拟，BTC、美股和商品走 OKX 模拟。按策略自动执行。</small>
        {!data.okx_config?.configured && <p className="amber">OKX 模拟盘未连接，请在设置中配置模拟密钥。</p>}
        {(!feed.enabled || !data.okx_auto?.enabled ||
          ["BTC","US_STOCK","COMMODITY"].some(m=>!data.okx_auto?.allowed_markets?.includes(m))) &&
          <button type="button" className="btn btn-sm paper-enable" disabled={arming || !!data.kill_switch?.active ||
            !!data.safe_mode?.safe_mode || (!data.okx_config?.configured && feed.enabled)} onClick={async ()=>{
            const markets = data.okx_config?.configured ? "A 股及已配置的 OKX 模拟市场" : "A 股模拟市场";
            if (!window.confirm("确认开启" + markets + "的自动模拟？此后符合条件的模拟委托无需逐笔确认。")) return;
            setArming(true);
            try {
              const result = await api.enableAllPaper();
              setFeedback(result.configured ? "已启动已配置市场的自动模拟，正在更新状态。" : "已启动 A 股模拟，OKX 待连接。");
              setRetry(n=>n+1);
              onRefresh?.();
            } catch(e) { setFeedback(e instanceof Error ? e.message : "开启失败，请检查风险锁"); }
            finally { setArming(false); }
          }}>{arming ? "正在开启…" : "开启所有已配置市场的自动模拟"}</button>}
        {feedback && <p role="status">{feedback}</p>}
      </div>}
      {!compact && <>
        <div className="between activity-filter">
          <div className="segment" role="group" aria-label="模拟账户筛选">
            {([["ALL", "全部"], ["AS01", "A 股"], ["OKX", "OKX"]] as const).map(([key, label]) =>
              <button key={key} aria-pressed={venue === key} onClick={() => {
                if (key !== venue) onFilter?.({ venue: key, query });
              }}>{label}</button>)}
          </div>
          <input type="search" aria-label="搜索模拟标的" placeholder="搜索代码或合约" maxLength={64} value={query}
            onChange={e => onFilter?.({ venue, query: e.target.value })} />
          {(term || venue !== "ALL") && <button className="link-btn" onClick={() => {
            onFilter?.({ query: "", venue: "ALL" });
          }}>清除筛选</button>}
        </div>
        {feed?.has_more && <small>仅显示符合条件的最近 60 条自动记录。</small>}
        {signalMarket && filter?.signalDate && <small>信号日 {filter.signalDate} · 请核对方向与单号</small>}
      </>}
      {feed === undefined ? <p role="status">正在读取执行记录…</p> : feed === null ? (
        <p className="amber" role="alert">执行记录未能读取，结果待核验。
          <button className="link-btn" onClick={() => setRetry(r => r + 1)}>重试记录</button>
        </p>
      ) : !rows.length ? (
        <p className="muted">{term || venue !== "ALL" ? "未找到匹配的自动记录，请核对筛选范围。" : "暂无自动模拟执行记录"}</p>
      ) : rows.map(({ record, label, tone, note, order, actionLabel, count }) => {
        const { event_key, created_at, symbol, detail, action, status } = record;
        const signalDate = signalDay(record);
        const summary = <>
          <span className="activity-line">
            <strong>{symbol}</strong>
            <span className="muted">{record.venue === "AS01" ? "A 股" : record.venue} · {actionLabel}</span>
            <span className={"chip " + tone}>{label}{count > 1 && " × " + count}</span>
          </span>
          {note && <span className="activity-note">{note}</span>}
          {filter?.signalDate && <small className={signalDate === filter.signalDate ? "signal-day" : "signal-day amber"}>
            {!signalDate ? "信号日未记录" : signalDate === filter.signalDate ? "同一信号日" : "其他信号日 " + signalDate}
            {detail.direction === "LONG" ? " · 做多" : detail.direction === "SHORT" ? " · 做空" : ""}
          </small>}
          <TimeText value={created_at} tz={tz} />
        </>;
        if (compact) return <div key={event_key} className="activity-item">{summary}</div>;
        return <details className="activity-item" key={event_key}>
          <summary>{summary}</summary>
          <div className="activity-detail">
            <span>原始记录　{action} · {status}</span>
            {signalDate && <span>信号日　{signalDate}</span>}
            {detail.strategy && <span>策略　{detail.strategy}</span>}
            {order && <span>委托更新　<TimeText value={order.updated_at} tz={tz} /></span>}
            {detail.size != null && <span>委托数量　{detail.size} 张</span>}
            {!order && detail.avg_fill_price != null && detail.avg_fill_price > 0 &&
              <span>记录均价　{fmtPrice(detail.avg_fill_price)}</span>}
            {detail.cl_ord_id && <span>客户端单号　{detail.cl_ord_id}</span>}
            {(detail.order_id || detail.order?.order_id) && <span>委托号　{detail.order_id || detail.order?.order_id}</span>}
            {record.reason && note !== record.reason && <span>记录说明　{record.reason}</span>}
            {order && <button className="link-btn" onClick={() => onNavigate("orders", {
              section: "oms", clOrdId: order.cl_ord_id, instId: order.inst_id, expectedRecordKey: "oms:" + order.cl_ord_id,
            })}>查看对应委托 <ArrowRight size={14} /></button>}
          </div>
        </details>;
      })}
    </section>
  );
}
