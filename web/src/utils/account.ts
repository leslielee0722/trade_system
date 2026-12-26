import type { ChartPayload, DashboardPayload, EntrySignal, LiveDesk, LiveChoice } from "../api";
import { matchesSwapInstrument } from "./format";
import { amount, side, status as liveStatus } from "./manualLiveState";
export { amount, side, liveStatus };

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
    signal_deadline: s.signal_deadline,
    restriction: s.restriction,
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

type Holding = LiveDesk["positions"][number];

export function validCoverage(p: Holding) {
  const proof = p.protection;
  return (
    proof?.verified === true &&
    proof.position_id === p.position_id &&
    typeof p.contracts === "number" &&
    Number.isFinite(p.contracts) &&
    p.contracts > 0 &&
    typeof p.inst_id === "string" &&
    matchesSwapInstrument(p.market, p.symbol, p.inst_id) &&
    proof.contracts === p.contracts &&
    proof.protected === p.contracts &&
    proof.leverage === 1
  );
}

export function liveProtection(desk: LiveDesk | undefined, current: boolean) {
  const report = desk?.reconcile;
  if (!desk || !report || !report.status) return "UNKNOWN";
  if (report.status !== "MATCHED") return report.status;
  if (!current) return "STALE";
  if (report.discrepancies.length) return "MISMATCH";
  return desk.positions.every(validCoverage) ? "MATCHED" : "UNKNOWN";
}

export function liveOrders(desk?: LiveDesk) {
  // An order can arrive independently of the confirmation. Join by client ID
  // and instrument on this account only. Never guess the direction.
  return (desk?.orders ?? []).map((o) => {
    const source = desk?.confirmations.find((c) => c.client_id === o.cl_ord_id && c.inst_id === o.inst_id);
    return { ...o, direction: source?.direction, symbol: source?.symbol };
  });
}
