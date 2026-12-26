import type { EntrySignal, Direction, Market, Venue } from "../api";

export type PositionsView = "positions" | "activity" | "orders";
export type PrimaryPage = PositionsView | "workbench" | "signals" | "risk" | "research" | "settings" | "more" | "budget" | "watch";

export type DisplayTimezone = "Asia/Shanghai" | "UTC";

export type SnapshotLoadState = "LOADING" | "READY" | "INITIAL_ERROR" | "STALE_LOST";

// This reference lives only in this window. It is never a submit token or part of a URL.
export type LiveReceiptRef = { account: string; instId: string; clOrdId: string };

export interface CrossPageContext {
  originPage?: PrimaryPage;
  originLabel?: string;
  market?: Market;
  symbol?: string;
  instId?: string;
  direction?: Direction;
  signalDate?: string;
  jobId?: string;
  closeDate?: string;
  clOrdId?: string;
  receipt?: LiveReceiptRef;
  pendingOnly?: boolean;
  section?:
    | "scan_job"
    | "signals"
    | "reconcile"
    | "flatten"
    | "safe_mode"
    | "kill_switch"
    | "pending_exits"
    | "oms"
    | "protection"
    | "legacy"
    | "worker_health";
  /** Expected record identifier at click time; if missing/mutated on arrival, show "原记录已变化" */
  expectedRecordKey?: string;
  navigatedAt?: number;
}

export interface SignalsPageState {
  marketFilter: "ALL" | Market;
  showBlocked: boolean;
  selectedMarket: Market;
  selectedSymbol: string;
  selectedDirection?: Direction;
  selectedSignalDate?: string;
  viewMode: "signals" | "scan_job";
  inspectMarket: Market;
  inspectJobId: string | null;
  showMA: boolean;
  showMarkers: boolean;
  policyOpen: boolean;
  listScrollTop: number;
  listSearch?: string;
}

export interface ActivityFilter {
  venue: "ALL" | "AS01" | "OKX";
  query: string;
  receipt?: LiveReceiptRef;
  signalMarket?: Market;
  signalDate?: string;
}

export interface OrderFilter {
  term: string;
  filter: "all" | "pending" | "filled" | "canceled";
}

export interface PositionsPageState {
  orderFilter: OrderFilter;
  activityFilter: ActivityFilter;
  marketFilter: "ALL" | "OKX" | "A_SHARE";
  expandedKey: string | null;
  focusInstId: string | null;
  focusDirection: Direction | null;
  focusClOrdId: string | null;
  showClosed: boolean;
}

export interface RiskPageState {
  focusSection: string | null;
  focusSymbol: string | null;
  focusDirection: Direction | null;
  showResolved: boolean;
}

export interface ResearchPageState {
  parametersEdited?: boolean;
  start: string;
  end: string;
  venue: Venue;
  exitMode: "MA20_TRAILING" | "FIXED_2R";
  subTab: "attribution" | "stress" | "repro";
}

export interface SettingsPageState {
  subTab: "connection" | "automation" | "notifications" | "audit_rules";
}

export const PAGE_LABELS: Record<PrimaryPage, { full: string; short: string }> = {
  workbench: { full: "今日概览", short: "今日" },
  more: { full: "更多", short: "更多" },
  signals: { full: "信号与图表", short: "信号" },
  positions: { full: "持仓与订单", short: "持仓" },
  activity: { full: "模拟执行记录", short: "模拟执行" },
  orders: { full: "OKX 委托记录", short: "OKX 委托" },
  budget: { full: "运行状态与风险预算", short: "风险预算" },
  watch: { full: "观察池与策略详情", short: "观察池" },
  risk: { full: "风控与对账", short: "风控" },
  research: { full: "回测与研究", short: "研究" },
  settings: { full: "设置", short: "设置" },
};

// A filter change must also change the review target, including an empty market.
export function selectMarket(
  state: SignalsPageState,
  market: SignalsPageState["marketFilter"],
  signals: readonly Pick<EntrySignal, "market" | "symbol" | "direction" | "signal_date" | "approved">[],
): SignalsPageState {
  const match = (s: typeof signals[number]) => market === "ALL" || s.market === market;
  const first = signals.find((s) => match(s) && s.approved)
    ?? (state.showBlocked ? signals.find(match) : undefined);
  return {
    ...state,
    marketFilter: market,
    selectedMarket: first?.market ?? (market === "ALL" ? state.selectedMarket : market),
    selectedSymbol: first?.symbol ?? "",
    selectedDirection: first?.direction,
    selectedSignalDate: first?.signal_date,
    listScrollTop: 0,
    listSearch: "",
  };
}
