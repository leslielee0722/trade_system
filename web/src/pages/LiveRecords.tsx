import { ChevronDown, ShieldCheck, ShieldAlert } from "lucide-react";
import type { LiveDesk } from "../api";
import { amount, timeLabel, side, status } from "./manualLiveState";

import type { DisplayTimezone } from "../types/navigation";

export function LiveLimitsSummary({ desk, tz }: { desk: LiveDesk; tz: DisplayTimezone }) {
  const displayTime = timeLabel(tz);
  const { limits, daily } = desk;
  if (!limits) return null;
  return (
    <details className="panel live-limits">
      <summary>
        <span>开仓限额</span>
        <span>
          每笔 ≤ {amount(limits.max_notional_usdt)} USDT · 预计损失 ≤ {amount(limits.max_loss_usdt)} USDT
        </span>
        <ChevronDown size={15} />
      </summary>
      <dl className="live-stats">
        <div>
          <dt>总名义敞口上限</dt>
          <dd>{amount(limits.max_total_usdt)} USDT</dd>
        </div>
        <div>
          <dt>今日开仓 / 上限</dt>
          <dd>
            {amount(daily?.entries)} / {limits.max_daily_entries} 笔
          </dd>
        </div>
        <div>
          <dt>日内回撤 / 上限</dt>
          <dd>
            {daily?.drawdown_pct != null ? amount(daily.drawdown_pct) + "%" : "—"} /{" "}
            {limits.max_daily_drawdown_pct}%
          </dd>
        </div>
        <div>
          <dt>上次核实权益</dt>
          <dd>{amount(daily?.equity, true)} USD</dd>
        </div>
      </dl>
      <small>每日北京时间 08:00 重计。预计损失含费用与滑点估算，跳空、资金费和流动性变化会影响实际损益。</small>
      {daily?.checked_at && <small>权益记录于 {displayTime(daily.checked_at)}</small>}
    </details>
  );
}

export function LiveHolding({
  position: p,
  current,
  disabled,
  onClose,
}: {
  position: LiveDesk["positions"][number];
  current: boolean;
  disabled: boolean;
  onClose: () => void;
}) {
  const proof = p.protection;
  const safe =
    current &&
    proof?.verified === true &&
    proof.contracts === p.contracts &&
    proof.position_id === p.position_id &&
    proof.protected === p.contracts &&
    proof.leverage === 1;
  return (
    <article className="live-holding">
      <div className="between">
        <strong>
          {p.symbol} · {side(p.direction)} · {amount(p.contracts)} 张
        </strong>
        {safe ? (
          <span className="live-safe">
            <ShieldCheck size={15} />
            止损已覆盖
          </span>
        ) : (
          <span className="live-risk">
            <ShieldAlert size={15} />
            止损待核实
          </span>
        )}
      </div>
      <dl className="live-stats">
        <div>
          <dt>持仓均价</dt>
          <dd>{amount(p.avg_entry_price)}</dd>
        </div>
        <div>
          <dt>上次标记价</dt>
          <dd>{amount(proof?.mark_price)}</dd>
        </div>
        <div>
          <dt>计划止损价</dt>
          <dd>{amount(p.current_stop_price)}</dd>
        </div>
        <div>
          <dt>预估强平价</dt>
          <dd>{amount(proof?.liquidation_price || null)}</dd>
        </div>
      </dl>
      <div className="between">
        <small>
          {p.inst_id} · 上次核实止损 {amount(proof?.protected)} / {amount(p.contracts)} 张
        </small>
        <button className="btn btn-sm" disabled={disabled || p.closing || !p.contracts} onClick={onClose}>
          {p.closing ? "平仓待核对" : "核对平仓"}
        </button>
      </div>
    </article>
  );
}

export function LiveRecords({ desk, tz }: { desk: LiveDesk; tz: DisplayTimezone }) {
  const displayTime = timeLabel(tz);
  const { closures, confirmations, orders, events } = desk;
  return (
    <section className="panel live-records" aria-label="实盘记录">
      <h2>实盘记录</h2>
      {!closures.length && !orders.length && !confirmations.length && <p className="muted">暂无实盘委托</p>}
      {closures.map((p, i) => (
        <article key={p.exit_time + i}>
          <div className="between">
            <strong className={p.exit_reason === "EXCHANGE_CLOSE" ? "" : "red"}>
              {p.symbol} · {side(p.direction)} · {status(p.exit_reason)}
            </strong>
            <small>{displayTime(p.exit_time)}</small>
          </div>
          <p>
            平仓均价 {amount(p.exit_price)} · 净损益 {amount(p.realized_pnl, true)} USDT
          </p>
          <small>
            手续费 {amount(p.fee)} · 资金费 {amount(p.funding)} · 强平费用 {amount(p.penalty)} USDT
          </small>
          {p.gross != null && (
            <details>
              <summary>查看损益明细</summary>
              <p>
                毛损益 {amount(p.gross)} · 结算损益 {amount(p.settled)} USDT
              </p>
              <p>费用按现金流列示，负数为支出，正数为收入。</p>
              {p.entry_order_id && (
                <p>
                  开仓订单号 <code>{p.entry_order_id}</code>
                </p>
              )}
              {!!p.entry_trade_ids?.length && (
                <p>
                  开仓成交编号 <code>{p.entry_trade_ids.join("、")}</code>
                </p>
              )}
            </details>
          )}
        </article>
      ))}
      {confirmations.map((r, i) => {
        const order = orders.find((o) => o.cl_ord_id === r.client_id);
        const receipt = order || r;
        return (
          <article key={r.client_id || i}>
            <div className="between">
              <strong>
                {r.inst_id} · {r.action === "CLOSE" ? "平仓" : side(r.direction)} {amount(r.size)} 张
              </strong>
              <span
                className={
                  ["UNKNOWN", "UNKNOWN_NEED_CHECK", "REJECTED", "BLOCKED", "CLOSE_UNVERIFIED"].includes(r.state)
                    ? "red"
                    : ""
                }
              >
                {status(r.state)}
              </span>
            </div>
            {r.confirmed_at && <small>确认于 {displayTime(r.confirmed_at)}</small>}
            {r.client_id && (
              <small>
                客户单号 <code>{r.client_id}</code>
              </small>
            )}
            {receipt.exchange_ord_id && (
              <small>
                交易所单号 <code>{receipt.exchange_ord_id}</code>
              </small>
            )}
            {!!receipt.filled_sz && (
              <small>
                已成交 {amount(receipt.filled_sz)} 张 · 均价 {amount(receipt.avg_fill_price)} ·{" "}
                {(receipt.fee_paid ?? 0) < 0 ? "返佣" : "手续费"}{" "}
                {amount(receipt.fee_paid == null ? null : Math.abs(receipt.fee_paid))} USDT
              </small>
            )}
          </article>
        );
      })}
      {!!orders.length && (
        <details>
          <summary>查看开仓回报</summary>
          {orders.map((o) => (
            <p key={o.cl_ord_id}>
              {o.inst_id} · {status(o.state)} · 成交 {amount(o.filled_sz)} / {amount(o.requested_sz)} 张
              <small>
                {displayTime(o.created_at)} · <code>{o.cl_ord_id}</code>
              </small>
            </p>
          ))}
        </details>
      )}
      {!!events.length && (
        <details>
          <summary>近期操作记录</summary>
          {events.map((e, i) => (
            <p className="between" key={i}>
              {e.name === "CLOSED" ? "平仓证据已入账" : status(e.name)}
              <small>{displayTime(e.recorded_at)}</small>
            </p>
          ))}
        </details>
      )}
    </section>
  );
}
