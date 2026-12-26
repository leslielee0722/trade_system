import type { ReconcileReport, ChartPayload, DashboardPayload, EntrySignal, LiveDesk, LiveChoice } from "../api";
import { evaluateFreshness, matchesSwapInstrument, OMS_STATE_META } from "./format";

export type LiveSignal = LiveDesk["signals"][number] & {
  approved: true;
  source: "manual-live";
  symbol_name?: string;
  conviction_score?: never;
  conviction_tier?: never;
  block_reason?: never;
  strength_score?: never;
};
export type ReviewSignal = EntrySignal | LiveSignal;

export const isLiveSignal = (item: ReviewSignal): item is LiveSignal =>
  "source" in item && item.source === "manual-live";

export function liveCandidates(desk?: LiveDesk, labels?: DashboardPayload | null): LiveSignal[] {
  // These are display rows, never use a paper recommendation as an order template.
  const names = new Map<string, string>();
  for (const item of [...(labels?.entry_signals ?? []), ...(labels?.watchlist ?? [])]) {
    if (item.symbol_name) names.set(item.market + "/" + item.symbol, item.symbol_name);
  }
  return (desk?.signals ?? []).map((s) => ({
    symbol_name: names.get(s.market + "/" + s.symbol),
    source: "manual-live",
    approved: true,
    market: s.market,
    symbol: s.symbol,
    direction: s.direction,
    attempt_id: s.attempt_id,
    signal_date: s.signal_date,
    confirmed_at: s.confirmed_at,
    entry_price: s.entry_price,
    stop_price: s.stop_price,
    reason: s.reason,
    strategy: s.strategy,
  }));
}

export function openChoice(s: LiveSignal): LiveChoice {
  return { action: "OPEN", market: s.market, symbol: s.symbol, direction: s.direction, attempt_id: s.attempt_id };
}

export function liveChart(chart: ChartPayload, desk?: LiveDesk): ChartPayload {
  // The public candle series includes the paper ledger's price lines. Replace them even
  // for unavailable accounts. Historical markers are strategy events, not executions.
  const lines: ChartPayload["price_lines"] = [];
  const add = (price: number | undefined, title: string, color: string, planned = false) => {
    if (price != null && Number.isFinite(price) && price > 0)
      lines.push({
        price,
        title,
        color,
        kind: planned ? "planned" : "confirmed",
        style: planned ? "dashed" : "solid",
      });
  };
  const matches = (item: Pick<LiveChoice, "market" | "symbol">) =>
    item.market === chart.market && item.symbol === chart.symbol;
  for (const p of (desk?.positions ?? []).filter(matches)) {
    add(p.avg_entry_price, "实盘账本均价 · " + side(p.direction), "#0071d1");
    add(p.current_stop_price, "实盘账本止损", "#b35c08");
  }
  for (const s of (desk?.signals ?? []).filter(matches)) {
    add(s.entry_price, "信号参考价", "#637183", true);
    add(s.stop_price, "计划止损", "#b35c08", true);
  }
  return { ...chart, price_lines: lines };
}

export const side = (d: string) => (d === "LONG" ? "做多" : d === "SHORT" ? "做空" : "方向待核验");
const states: Record<string, string> = {
  BLOCKED: "已阻断",
  SENDING: "正在提交，请勿重复",
  UNKNOWN: "结果待核实",
  REDUCE_SUBMITTED: "平仓已提交，待对账",
  IDEMPOTENT_REPLAY: "重复确认已拦截",
  CLOSED: "仓位已核实关闭",
  CANCELED: "已取消",
  EXPIRED: "已过期",
};
export const liveStatus = (value: string) => states[value] || OMS_STATE_META[value]?.label || "待核验";
const price = new Intl.NumberFormat("zh-CN", { maximumSignificantDigits: 14 });
export const amount = (n?: number) => (n != null && Number.isFinite(n) ? price.format(n) : "待核验");

export function liveCoverage(desk: LiveDesk | undefined, p: LiveDesk["positions"][number]) {
  const report = desk?.reconcile;
  if (!report || report.simulated !== false || evaluateFreshness(report.checked_at).stale) return;
  const matches = report.coverage?.filter(
    (row) => row.direction === p.direction && matchesSwapInstrument(p.market, p.symbol, row.inst_id),
  );
  if (matches?.length !== 1) return;
  return matches[0];
}

export function validCoverage(row: NonNullable<ReconcileReport["coverage"]>[number]) {
  return (
    row?.verified === true &&
    Number.isFinite(row.contracts) &&
    row.contracts > 0 &&
    row.protected != null &&
    Number.isFinite(row.protected) &&
    row.protected >= row.contracts
  );
}

// Exchange contracts and position quantities have different units. Only the
// account's reconcile report can attest to actual exchange stop coverage.
export function liveProtection(desk?: LiveDesk) {
  const report = desk?.reconcile;
  if (!desk || !report || report.simulated !== false) return "UNKNOWN";
  if (report.status !== "MATCHED") return report.status;
  if (evaluateFreshness(report.checked_at).stale) return "STALE";
  if (report.discrepancies?.length) return "MISMATCH";
  if (
    !report.coverage ||
    report.coverage.length !== desk.positions.length ||
    desk.positions.some((p) => {
      const row = liveCoverage(desk, p);
      return !row || !validCoverage(row);
    })
  )
    return "UNKNOWN";
  return "MATCHED";
}
