import type { Direction, Market, Venue } from "../api";

export type PrimaryPage = "workbench" | "signals" | "positions" | "risk" | "research" | "settings";

export type DisplayTimezone = "Asia/Shanghai" | "UTC";

export type SnapshotLoadState = "LOADING" | "READY" | "INITIAL_ERROR" | "STALE_LOST";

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
}

export interface PositionsPageState {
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
  workbench: { full: "工作台", short: "首页" },
  signals: { full: "信号与图表", short: "信号" },
  positions: { full: "持仓与订单", short: "持仓" },
  risk: { full: "风控与对账", short: "风控" },
  research: { full: "回测与研究", short: "研究" },
  settings: { full: "设置", short: "设置" },
};
