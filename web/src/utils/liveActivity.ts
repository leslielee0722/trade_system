import type { LiveDesk } from "../api";
import type { ActivityFilter } from "../types/navigation";
import { matchesSwapInstrument } from "./format";
import { status } from "./manualLiveState";

type Execution = LiveDesk["confirmations"][number];
type Closure = LiveDesk["closures"][number];
type Results = {
  records: Execution[];
  closures: Closure[];
  close?: boolean;
  canCheck?: boolean;
  message?: string;
};

export function orderForExecution(desk: LiveDesk, record: Execution) {
  if (record.action !== "OPEN" || !record.client_id) return;
  return desk.orders.find(
    (o) =>
      o.simulated === 0 &&
      o.cl_ord_id === record.client_id &&
      o.inst_id === record.inst_id &&
      (!record.exchange_ord_id || o.exchange_ord_id === record.exchange_ord_id),
  );
}

// A protective stop can close the same position before a manual request. Only
// associate P&L once the server verified the manual fill and the exit ID is unique.
function verifiedClose(record: Execution) {
  return record.action === "CLOSE" && ["CLOSED", "CLOSE_VERIFIED"].includes(record.state);
}

function closeForExecution(desk: LiveDesk, record: Execution) {
  const id = record.exchange_ord_id;
  if (
    !verifiedClose(record) ||
    !id?.trim() ||
    !matchesSwapInstrument(record.market, record.symbol, record.inst_id)
  )
    return;
  const sameExit = desk.confirmations.filter(
    (r) =>
      verifiedClose(r) &&
      r.inst_id === record.inst_id &&
      r.direction === record.direction &&
      r.exchange_ord_id === id,
  );
  if (sameExit.length !== 1) return;
  const matches = desk.closures.filter((p) => p.exit_order_ids?.includes(id));
  const [p] = matches;
  if (
    matches.length !== 1 ||
    p.symbol !== record.symbol ||
    p.direction !== record.direction ||
    p.exit_order_ids?.length !== 1 ||
    !p.exit_trade_ids?.length ||
    p.exit_reason !== "EXCHANGE_CLOSE"
  )
    return;
  return p;
}

export function liveActivityRows(desk?: LiveDesk, filter?: ActivityFilter): Results {
  if (!desk) return { records: [], closures: [] };
  const ref = filter?.receipt;
  if (ref) {
    const records =
      desk.account === ref.account
        ? desk.confirmations.filter((r) => r.client_id === ref.clOrdId && r.inst_id === ref.instId)
        : [];
    if (records.length !== 1) {
      return { records: [], closures: [], message: "当前账户未找到唯一匹配的回执，请核对单号或清除筛选。" };
    }
    const [record] = records;
    if (record.action !== "CLOSE") return { records, closures: [] };
    const closure = closeForExecution(desk, record);
    return {
      records,
      closures: closure ? [closure] : [],
      close: true,
      canCheck: [
        "REDUCE_SUBMITTED",
        "PENDING_RECONCILIATION",
        "UNKNOWN",
        "UNKNOWN_NEED_CHECK",
        "CLOSE_UNVERIFIED",
      ].includes(record.state),
      message:
        !closure && verifiedClose(record)
          ? "仓位已关闭，未找到与本笔成交唯一匹配的损益明细。请在 OKX 核对平仓单号。"
          : undefined,
    };
  }

  const query = filter?.query.trim().toUpperCase();
  if (!query) return { records: desk.confirmations, closures: desk.closures };
  const matches = (...values: unknown[]) =>
    values.some((v) => typeof v === "string" && v.toUpperCase().includes(query));
  const records = desk.confirmations.filter((r) =>
    matches(
      r.symbol,
      r.inst_id,
      r.client_id,
      r.exchange_ord_id,
      orderForExecution(desk, r)?.exchange_ord_id,
      status(r.state),
    ),
  );
  const byClient = records.filter((r) => r.client_id?.toUpperCase() === query);
  const linked = byClient.length === 1 ? closeForExecution(desk, byClient[0]) : undefined;
  const closures = desk.closures.filter(
    (p) =>
      p === linked ||
      matches(
        p.symbol,
        p.entry_order_id,
        ...(p.entry_trade_ids ?? []),
        ...(p.exit_order_ids ?? []),
        ...(p.exit_trade_ids ?? []),
      ),
  );
  return { records, closures };
}
