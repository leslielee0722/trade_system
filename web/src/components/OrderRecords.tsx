import { useEffect, useRef } from "react";
import type { LiveDesk, OMSOrderItem } from "../api";
import type { DisplayTimezone, OrderFilter } from "../types/navigation";
import { fmtNum, fmtPrice, OMS_STATE_META, orderEnvironment } from "../utils/format";
import { displayCode } from "../utils/labels";
import { TimeText } from "./TimeText";

// Never borrow a direction or timestamp from the other account.
type OrderRow = LiveDesk["orders"][number] &
  Partial<Pick<OMSOrderItem, "direction" | "symbol" | "updated_at" | "error_msg">>;
interface Props {
  orders: OrderRow[];
  pending: OrderRow[];
  pendingCount: number;
  tz: DisplayTimezone;
  focusId: string | null;
  value: OrderFilter;
  onChange: (value: OrderFilter) => void;
  live?: boolean;
}

const filters = { all: "全部", pending: "待确认", filled: "有成交", canceled: "撤单或拒单" } as const;
type Filter = keyof typeof filters;

export function OrderRecords({ orders, pending, pendingCount, tz, focusId, value, onChange, live }: Props) {
  const panel = useRef<HTMLDetailsElement>(null);
  const { term, filter } = value;
  const query = term.trim().toUpperCase();
  const pendingIds = new Set(pending.map((order) => order.cl_ord_id));
  const visible = orders.filter((o) => {
    if (filter === "pending" && !pendingIds.has(o.cl_ord_id)) return false;
    if (filter === "filled" && !(o.filled_sz > 0)) return false;
    if (filter === "canceled" && !["REJECTED", "CANCELED", "PARTIALLY_FILLED_CANCELED"].includes(o.state))
      return false;
    return (
      !query ||
      [o.symbol, o.inst_id, o.cl_ord_id, o.exchange_ord_id, OMS_STATE_META[o.state]?.label, o.state].some(
        (value) =>
          String(value ?? "")
            .toUpperCase()
            .includes(query),
      )
    );
  });

  useEffect(() => {
    if (!panel.current || !focusId) return;
    panel.current.open = true;
    const frame = window.requestAnimationFrame(() => {
      const target =
        panel.current?.querySelector<HTMLElement>(".row-target-highlight") ??
        panel.current?.querySelector("summary");
      target?.scrollIntoView({ block: "start" });
      target?.focus({ preventScroll: true });
    });
    return () => window.cancelAnimationFrame(frame);
    // A background poll must not move the user's focus or reset their search.
  }, [focusId]);

  return (
    <details
      className="panel order-list order-records"
      aria-label="OMS 委托列表"
      id="order-records"
      ref={panel}
      open
    >
      <summary>
        委托记录 ({orders.length}) · 未确认 {pendingCount} 笔
      </summary>
      {pendingCount > pending.length && (
        <p role="alert" className="warn-box">
          待确认明细仅返回 {pending.length} 笔，请更新快照并核对交易所回报。
        </p>
      )}
      {orders.length > 0 && (
        <>
          <div className="between order-tools">
            <div className="segment" role="group" aria-label="委托状态筛选">
              {(Object.keys(filters) as Filter[]).map((key) => (
                <button
                  type="button"
                  key={key}
                  aria-pressed={filter === key}
                  onClick={() => onChange({ term, filter: key })}
                >
                  {filters[key]}
                </button>
              ))}
            </div>
            <input
              type="search"
              className="control-input"
              placeholder="搜索合约、单号或状态"
              aria-label="搜索委托记录"
              value={term}
              onChange={(e) => onChange({ filter, term: e.target.value })}
              autoComplete="off"
            />
          </div>
          <div className="between">
            <small role="status">
              显示 {visible.length} / {orders.length} 笔 · 待确认优先
            </small>
            <small>
              {live ? "仅显示本账户最近的实盘委托。" : "最近 40 笔及更早的未确认委托。"}
              部分成交后撤单同时计入两类。
            </small>
          </div>
        </>
      )}
      {!visible.length ? (
        <div className="empty-state">
          {orders.length ? (
            <>
              没有匹配的委托。
              <button type="button" className="link-btn" onClick={() => onChange({ term: "", filter: "all" })}>
                清除筛选
              </button>
            </>
          ) : pendingCount ? (
            "未收到委托明细。"
          ) : (
            "暂无委托记录。"
          )}
        </div>
      ) : (
        <table className="resp-table">
          <thead>
            <tr>
              <th>合约 / 客户端单号</th>
              <th>成交 / 委托 / 余量（张）</th>
              <th>成交均价 / 费用</th>
              <th>{live ? "提交时间" : "更新时间"}</th>
              <th>状态</th>
            </tr>
          </thead>
          <tbody>
            {visible.map((o) => {
              const state = OMS_STATE_META[o.state] ?? { label: o.state, badgeClass: "badge-neutral" };
              const remaining =
                Number.isFinite(o.requested_sz) && Number.isFinite(o.filled_sz) && o.requested_sz >= o.filled_sz
                  ? Number(Math.max(0, o.requested_sz - o.filled_sz).toPrecision(10))
                  : "—";
              const target = focusId === o.cl_ord_id;
              return (
                <tr
                  key={o.cl_ord_id}
                  className={target ? "row-target-highlight" : ""}
                  tabIndex={target ? -1 : undefined}
                >
                  <td>
                    <strong>{o.inst_id}</strong>{" "}
                    <span className={"chip " + (o.simulated === 0 ? "red" : o.simulated === 1 ? "blue" : "amber")}>
                      {orderEnvironment(o.simulated)}
                    </span>{" "}
                    {o.direction && (
                      <span className={`chip ${o.direction === "LONG" ? "green" : "red"}`}>
                        {displayCode(o.direction)}
                      </span>
                    )}
                    <div className="mono muted order-id">{o.cl_ord_id}</div>
                    {o.exchange_ord_id && <small>交易所单号 {o.exchange_ord_id}</small>}
                  </td>
                  <td data-label="成交 / 委托 / 余量（张）" className="mono">
                    成 {o.filled_sz ?? "—"} / 委 {o.requested_sz ?? "—"} / 余 {remaining}
                  </td>
                  <td data-label="均价 / 费用" className="mono">
                    {o.filled_sz > 0 && o.avg_fill_price > 0 ? fmtPrice(o.avg_fill_price) : "—"} ·{" "}
                    {o.fee_paid != null && o.fee_paid !== 0 ? fmtNum(o.fee_paid, 4) : "费用待核验"}
                  </td>
                  <td data-label="更新时间">
                    <TimeText value={live ? o.created_at : o.updated_at} tz={tz} />
                  </td>
                  <td data-label="状态">
                    <span className={`badge ${state.badgeClass}`} title={o.state}>
                      {state.label}
                    </span>
                    {o.error_msg && <div className="red order-id">{o.error_msg}</div>}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </details>
  );
}
