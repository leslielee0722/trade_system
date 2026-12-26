import type { LiveChoice, LiveDesk, LiveTicket } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { matchesSwapInstrument, parseOperationalTime, OMS_STATE_META } from "../utils/format";

const words: Record<string, string> = {
  BLOCKED: "确认已拦截",
  VERIFYING: "正在复核",
  SENDING: "正在提交，请勿重复",
  UNKNOWN: "结果待核实",
  REDUCE_SUBMITTED: "平仓已提交，待对账",
  IDEMPOTENT_REPLAY: "重复确认已拦截",
  CLOSED: "仓位已核实关闭",
  CLOSE_VERIFIED: "手工平仓成交已核实",
  CLOSE_UNVERIFIED: "仓位已关闭，手工委托待核对",
  CLOSE_RECEIPT_MISMATCH: "手工平仓回报与仓位历史不符",
  PENDING_RECONCILIATION: "委托待核对",
  UNKNOWN_NEED_CHECK: "委托结果待核对",
  FILLED: "已成交",
  CANCELED: "已撤销",
  REJECTED: "未受理",
  DISPATCH: "已记录提交请求",
  MONITOR: "巡检状态变化",
  LEVERAGE_CONFIRMED: "已核实逐仓 1 倍",
  PREVIEW: "已预检",
  PREVIEW_CANCELED: "预检已作废",
  PREVIEW_UNAVAILABLE: "预检暂时不可用",
  PREVIEW_BLOCKED: "预检未通过",
  PAUSED: "暂停开仓",
  FROZEN: "风险锁已生效",
  RESUMED: "已恢复开仓资格",
  RECONCILED: "手工核对完成",
  MATCHED: "核对一致",
  MISMATCH: "存在差异",
  PENDING_ORDER: "委托未确认终态",
  UNTRACKED_ORDER: "其他在途委托",
  UNTRACKED_ALGO: "条件单未核实",
  LIVE_POSITION_UNSAFE: "杠杆、止损或强平缓冲异常",
  EXCESS_STOP_COVERAGE: "止损数量过多",
  INSUFFICIENT_STOP_COVERAGE: "有效止损不足",
  MISSING_STOP_LOSS: "未找到止损",
  STOP_LOSS_CHECK_UNAVAILABLE: "止损查询失败",
  MISSING_IN_LOCAL: "交易所有未入账持仓",
  MISSING_IN_EXCHANGE: "交易所仓位消失，待补成交证据",
  QTY_OR_DIR_MISMATCH: "持仓数量或方向不同",
  AVG_PRICE_DRIFT: "持仓均价不一致",
  QUERY_UNAVAILABLE: "账户查询失败",
  UNEXPECTED_FORCED_BILL: "账单出现强平或自动减仓，需立即核对",
  CLOSURE_BILLS_UNVERIFIED: "平仓账单缺失或与持仓历史不一致",
  EXCHANGE_LIQUIDATION: "强平",
  EXCHANGE_LIQUIDATION_PENALTY: "已平仓，曾产生强平罚金",
  EXCHANGE_ADL: "自动减仓",
  EXCHANGE_CLOSE: "已平仓",
};
export const status = (key: string) => words[key] || OMS_STATE_META[key]?.label || "待核验";
export const side = (d: string) => (d === "LONG" ? "做多" : d === "SHORT" ? "做空" : "方向待核验");
const number = new Intl.NumberFormat("zh-CN", { maximumSignificantDigits: 14 });
const money = new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 8 });
export const amount = (n?: number | null, cash = false) =>
  n != null && Number.isFinite(n) ? (cash ? money : number).format(n) : "—";
export const timeLabel = (tz: DisplayTimezone) => (stamp: number | string) => {
  const value = typeof stamp === "number" ? new Date(stamp * 1000) : null;
  if (value && !Number.isFinite(value.valueOf())) return "时间待核验";
  return parseOperationalTime(value ? value.toISOString() : String(stamp), { tz }).fullDisplay;
};

const positive = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v) && v > 0;
const validItem = (v: Omit<LiveChoice, "action">) =>
  v &&
  typeof v.symbol === "string" &&
  v.symbol.trim().length > 0 &&
  ["BTC", "US_STOCK", "COMMODITY"].includes(v.market) &&
  ["LONG", "SHORT"].includes(v.direction);
const matches = (a: LiveChoice, b: Omit<LiveChoice, "action">) =>
  a.market === b.market && a.symbol === b.symbol && a.direction === b.direction;

export function validDesk(d: LiveDesk) {
  return (
    d &&
    positive(d.server_time) &&
    Number.isFinite(new Date(d.server_time * 1000).getTime()) &&
    (!d.monitor?.at || (positive(d.monitor.at) && Number.isFinite(new Date(d.monitor.at * 1000).getTime()))) &&
    (!d.reconcile ||
      (Array.isArray(d.reconcile.discrepancies) &&
        d.reconcile.discrepancies.every((i) => i && typeof i.type === "string"))) &&
    typeof d.configured === "boolean" &&
    typeof d.operator === "boolean" &&
    d.monitor_required === true &&
    [d.signals, d.positions, d.confirmations, d.orders, d.closures, d.events, d.blockers].every(Array.isArray) &&
    d.events.every((e) => e && typeof e.name === "string" && positive(e.recorded_at)) &&
    d.blockers.every((s) => typeof s === "string") &&
    d.signals.every((s) => validItem(s) && !!s.attempt_id && !!s.signal_date && positive(s.stop_price)
      && positive(s.signal_deadline) && Number.isFinite(new Date(s.signal_deadline * 1000).valueOf())
      && (s.restriction == null || typeof s.restriction === "string")) &&
    d.positions.every(
      (p) =>
        validItem(p) &&
        !!p.position_id &&
        positive(p.quantity) &&
        positive(p.avg_entry_price) &&
        typeof p.closing === "boolean",
    ) &&
    d.orders.every((o) => o.simulated === 0 && !!o.cl_ord_id && !!o.inst_id && typeof o.state === "string") &&
    ((d.operator && d.configured) ||
      (!d.positions.length &&
        !d.closures.length &&
        !d.confirmations.length &&
        !d.orders.length &&
        !d.events.length)) &&
    (!d.reconcile || !("simulated" in d.reconcile) || d.reconcile.simulated === false) &&
    d.confirmations.every((r) => validItem(r) && ["OPEN", "CLOSE"].includes(r.action) &&
      [r.client_id, r.exchange_ord_id, r.inst_id].every((id) => id == null || typeof id === "string")) &&
    d.closures.every((r) => r && Number.isFinite(r.realized_pnl) &&
      (r.entry_order_id == null || typeof r.entry_order_id === "string") &&
      [r.entry_trade_ids, r.exit_order_ids, r.exit_trade_ids].every(
        (ids) => ids == null || (Array.isArray(ids) && ids.every((id) => typeof id === "string" && !!id)),
      ) && (r.bill_count == null || (Number.isSafeInteger(r.bill_count) && r.bill_count >= 0))) &&
    (!d.operator ||
      !d.configured ||
      (typeof d.account === "string" &&
        !!d.account.trim() &&
        typeof d.blocked === "boolean" &&
        (!d.limits ||
          [
            d.limits.max_daily_drawdown_pct,
            d.limits.max_daily_entries,
            d.limits.max_loss_usdt,
            d.limits.max_notional_usdt,
            d.limits.max_total_usdt,
          ].every(positive)) &&
        typeof d.lock?.active === "boolean" &&
        typeof d.monitor_fresh === "boolean" &&
        !!d.reconcile))
  );
}

export function sourceKey(d: LiveDesk, choice: LiveChoice) {
  if (!d.account) return;
  if (choice.action === "OPEN") {
    const selected = d.signals.filter((s) => matches(choice, s) && choice.attempt_id === s.attempt_id);
    if (selected.length !== 1) return;
    const [signal] = selected;
    if (signal.restriction || signal.signal_deadline <= d.server_time) return;
    return JSON.stringify([
      d.account,
      signal.attempt_id,
      signal.signal_date,
      signal.stop_price,
      signal.entry_price,
      signal.confirmed_at,
      signal.signal_deadline,
      d.limits,
    ]);
  }
  const selected = d.positions.filter((p) => matches(choice, p));
  if (selected.length !== 1) return;
  const [p] = selected;
  if (!p.closing && p.inst_id && positive(p.contracts))
    return JSON.stringify([d.account, p.position_id, p.quantity, p.avg_entry_price, p.contracts, p.inst_id]);
}

export function stillAvailable(d: LiveDesk, choice: LiveChoice, ticket?: LiveTicket) {
  if (!sourceKey(d, choice) || (ticket && ticket.account !== d.account)) return false;
  if (choice.action === "OPEN")
    return d.signals.some((s) => matches(choice, s) && s.attempt_id === choice.attempt_id);
  return d.positions.some(
    (p) =>
      matches(choice, p) &&
      !p.closing &&
      (!ticket ||
        (p.position_id === ticket.position_id && p.contracts === ticket.size && p.inst_id === ticket.inst_id)),
  );
}

export function validTicket(d: LiveDesk, choice: LiveChoice, t: LiveTicket) {
  if (
    !t ||
    !validItem(t) ||
    !matches(choice, t) ||
    choice.action !== t.action ||
    !stillAvailable(d, choice, t) ||
    !/^[A-Za-z0-9_-]{32,96}$/.test(t.ticket) ||
    !positive(t.server_time) ||
    !positive(t.expires) ||
    t.expires <= t.server_time ||
    t.expires - t.server_time > 61 ||
    typeof t.inst_id !== "string" ||
    !matchesSwapInstrument(choice.market, choice.symbol, t.inst_id) ||
    ![t.size, t.price, t.ct, t.notional].every(positive) ||
    !["net", choice.direction.toLowerCase()].includes(t.pos_side) ||
    (choice.size !== undefined && t.size !== choice.size)
  )
    return false;
  // Reject an unrelated or internally inconsistent quote before it reaches the consent control.
  const same = (a: number, b: number) =>
    Number.isFinite(a) && Number.isFinite(b) && Math.abs(a - b) <= Math.max(1e-10, Math.abs(b) * 1e-10);
  const roundedUp = (value: number, exact: number) => value + 1e-9 >= exact && value - exact <= 0.00000101;
  const aligned = (value: number, step: number) => Math.abs(value / step - Math.round(value / step)) < 1e-6;
  if (choice.action === "CLOSE") {
    const held = d.positions.find((p) => p.position_id === t.position_id);
    return !!held && same(t.size * t.ct, held.quantity) && same(t.notional, t.size * t.ct * t.price);
  }
  const tick = Number(t.tick);
  if (
    !positive(tick) ||
    !positive(t.min_size) ||
    !positive(t.lot) ||
    !positive(t.depth) ||
    !positive(t.max_contracts) ||
    !positive(t.fee_rate) ||
    typeof t.exposure !== "number" ||
    !Number.isFinite(t.exposure) ||
    t.exposure < 0 ||
    !positive(t.stop) ||
    !positive(t.limit) ||
    !positive(t.mark) ||
    !positive(t.friction) ||
    !positive(t.loss) ||
    !positive(t.loss_cap) ||
    !positive(t.available) ||
    !positive(t.risk_equity) ||
    !positive(t.risk_fx_usd) ||
    t.risk_fx_usd < 1 ||
    !positive(t.signal_deadline) ||
    t.expires > t.signal_deadline ||
    !d.limits ||
    t.size < t.min_size ||
    t.size > t.depth ||
    t.size > t.max_contracts ||
    (choice.size === undefined && t.size !== t.min_size) ||
    !aligned(t.size, t.lot) ||
    !aligned(t.limit, tick) ||
    !aligned(t.stop, tick)
  )
    return false;
  const notional = t.ct * t.size * Math.max(t.price, t.mark, t.limit, t.stop);
  const loss = Math.abs(t.limit - t.stop) * t.ct * t.size + t.friction;
  if (
    !roundedUp(t.notional, notional) ||
    !roundedUp(t.loss, loss) ||
    notional + t.friction > t.available + 1e-9 ||
    t.loss_cap > (t.risk_equity * 0.015) / t.risk_fx_usd + 1e-9 ||
    t.loss_cap > d.limits.max_loss_usdt + 1e-9 ||
    t.notional + t.exposure > d.limits.max_total_usdt + 1e-6 ||
    t.friction + 1e-9 < 2 * notional * t.fee_rate
  )
    return false;
  const signal = d.signals.find((s) => matches(choice, s) && choice.attempt_id === s.attempt_id);
  if (!signal) return false;
  const correction = (t.stop - signal.stop_price) * (choice.direction === "LONG" ? 1 : -1);
  if (correction < -1e-9 || correction >= tick + 1e-9) return false;
  return (
    t.signal_date === signal.signal_date &&
    t.signal_deadline === signal.signal_deadline &&
    t.attempt_id === choice.attempt_id &&
    positive(t.stop) &&
    positive(t.limit) &&
    positive(t.mark) &&
    positive(t.loss) &&
    positive(t.loss_cap) &&
    t.loss <= t.loss_cap + 0.000001 &&
    positive(t.friction) &&
    !!d.limits &&
    t.notional <= d.limits.max_notional_usdt + 0.000001 &&
    (choice.direction === "LONG"
      ? t.limit >= t.price && t.stop < Math.min(t.mark, t.price)
      : t.limit <= t.price && t.stop > Math.max(t.mark, t.price))
  );
}

// Estimate elapsed time conservatively. A local clock adjustment must never extend authorization.
export const clockSample = () => ({ mono: performance.now(), wall: Date.now() });
export const elapsed = (sample: ReturnType<typeof clockSample>) =>
  Math.max(0, performance.now() - sample.mono, Date.now() - sample.wall) / 1000;
export type Review = { ticket: LiveTicket; start: ReturnType<typeof clockSample> };
export const remaining = (review: Review) =>
  Math.max(0, Math.floor(review.ticket.expires - review.ticket.server_time - elapsed(review.start)));
