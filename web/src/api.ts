/* Strongly-typed REST API client for the Quant System FastAPI backend */

export type Market = "A_SHARE" | "US_STOCK" | "BTC";
export type Direction = "LONG" | "SHORT";
export type PolicyStance = "TAILWIND" | "NEUTRAL" | "HEADWIND";
export type ConvictionTier = "LOW" | "MEDIUM" | "HIGH";

export interface RegimeInfo {
  market: Market;
  benchmark: string;
  as_of: string;
  benchmark_close: number;
  regime: "BULL" | "BEAR" | "CHOP";
  weekly_above_ma20: boolean;
  dow_trend: string;
  efficiency_ratio: number;
  adx: number;
  deviation_200d_pct: number;
  valuation_size_mult: number;
  macro_score: number;
  policy_stance: PolicyStance;
  policy_mode?: "AUTO" | "MANUAL";
  policy_polarity_zh?: string;
  policy_score?: number;
  policy_confidence?: number;
  policy_summary?: string;
  notes: string;
  routed_strategies: string[];
}

export interface MarketAccount {
  market: Market;
  currency: string;
  initial_capital: number;
  active_cash: number;
  vault_locked: number;
  policy_switch: PolicyStance;
  policy_mode?: "AUTO" | "MANUAL";
  consecutive_losses: number;
  cooldown_until: string | null;
  margin_in_positions: number;
  unrealized_pnl: number;
  active_equity: number;
  total_wealth: number;
  total_wealth_cny: number;
  return_pct: number;
  open_positions_count: number;
  max_leverage: number;
  allow_short: boolean;
}

export interface EntrySignal {
  market: Market;
  symbol: string;
  signal_date: string;
  direction: Direction;
  timeframe: string;
  strategy: string;
  supporting_strategies: string[];
  conviction_tier: ConvictionTier;
  conviction_score: number;
  score_breakdown: Record<string, number>;
  entry_price: number;
  stop_price: number;
  target_price: number | null;
  expected_rr: number;
  suggested_qty: number;
  suggested_margin: number;
  suggested_leverage: number;
  approved: boolean;
  block_reason: string;
  reason: string;
}

export interface PositionMonitor {
  position_id: string;
  market: Market;
  symbol: string;
  direction: Direction;
  timeframe: string;
  strategy_name: string;
  conviction_tier: ConvictionTier;
  conviction_score: number;
  stage: string;
  entry_time: string;
  avg_entry_price: number;
  quantity: number;
  initial_quantity: number;
  margin_used: number;
  leverage: number;
  initial_stop_price: number;
  current_stop_price: number;
  adds_count: number;
  breakeven_activated: number;
  climax_trimmed: number;
  status: string;
  realized_pnl: number;
  notes: string;
  mark_price: number;
  unrealized_pnl: number;
  unrealized_r: number;
  unrealized_atr: number;
  days_held: number;
  liquidation_price: number | null;
  suggested_breakeven_stop: number;
  suggested_trailing_stop: number;
  status_flags: string[];
}

export interface AlertItem {
  alert_id: string;
  created_at: string;
  market: string;
  symbol: string;
  alert_type: string;
  severity: string;
  title: string;
  message: string;
  delivered_channels: string[];
  acknowledged: number;
}

export interface WebhookConfig {
  enabled: boolean;
  wecom_url: string;
  serverchan_key: string;
  pushplus_token: string;
  scan_interval_minutes: number;
}

export interface DashboardPayload {
  scanned_at: string;
  global: {
    base_currency: string;
    initial_capital_cny: number;
    active_equity_cny: number;
    vault_locked_cny: number;
    total_wealth_cny: number;
    total_return_pct: number;
    accounts: MarketAccount[];
  };
  regimes: Record<string, RegimeInfo>;
  entry_signals: EntrySignal[];
  position_monitors: PositionMonitor[];
  alerts: AlertItem[];
  webhooks: WebhookConfig;
  scoring_tiers: { low_max: number; medium_max: number };
}

export interface ChartPayload {
  market: Market;
  symbol: string;
  routed_strategies: string[];
  candles: { time: string; open: number; high: number; low: number; close: number; volume: number }[];
  indicators: {
    time: string;
    ma20: number | null;
    ma60: number | null;
    kama: number | null;
    vegas_fast: number | null;
    vegas_slow: number | null;
    er: number | null;
    atr: number | null;
  }[];
  markers: {
    time: string;
    position: "belowBar" | "aboveBar";
    color: string;
    shape: "arrowUp" | "arrowDown";
    text: string;
    strategy: string;
    price: number;
    stop: number;
    reason: string;
  }[];
  price_lines: { price: number; color: string; title: string }[];
}

export interface PolicyNewsItem {
  item_id: string;
  market: Market;
  title: string;
  summary: string;
  source: string;
  published_at: string;
  url: string;
  polarity: "POSITIVE" | "NEUTRAL" | "NEGATIVE";
  score: number;
  relevance: number;
  matched_positive: string[];
  matched_negative: string[];
  rationale: string;
}

export interface MarketPolicyAssessment {
  market: Market;
  polarity: "POSITIVE" | "NEUTRAL" | "NEGATIVE";
  polarity_zh: string;
  stance: PolicyStance;
  score: number;
  confidence: number;
  positive_count: number;
  neutral_count: number;
  negative_count: number;
  total_items: number;
  summary_reason: string;
  fetched_at: string;
  sources_used: string[];
  items: PolicyNewsItem[];
}

export interface PolicyIntelPayload {
  assessments: Record<string, MarketPolicyAssessment>;
  modes: Record<string, "AUTO" | "MANUAL">;
  active_stances: Record<string, PolicyStance>;
}

export interface ResearchPayload {
  start: string;
  end: string;
  global_summary: Record<string, any>;
  market_summaries: Record<string, any>[];
  global_equity_curve: { time: string; total_wealth: number; active_equity: number; vault_balance: number }[];
  market_curves: Record<string, { time: string; total_wealth: number; regime: string }[]>;
  strategy_leaderboard: Record<string, any>[];
  tier_validation: Record<string, any>[];
  ablation_table: Record<string, any>[];
  walk_forward: Record<string, any>[];
  correlation_matrix: Record<string, any>[];
  reviews: Record<string, any>[];
}

async function request<T>(url: string, options?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const err = await res.json();
      msg = err.detail || JSON.stringify(err);
    } catch {
      msg = await res.text();
    }
    throw new Error(msg);
  }
  return res.json() as Promise<T>;
}

export const api = {
  getDashboard: (refresh = false) => request<DashboardPayload>(`/api/dashboard?refresh=${refresh}`),
  getUniverse: () => request<Record<Market, { benchmark: string; currency: string; allow_short: boolean; max_leverage: number; routed_strategies: string[]; symbols: string[] }>>("/api/universe"),
  triggerScan: (refresh = false, push_webhooks = false) =>
    request<{ scanned_at: string; signals_found: number; new_alerts: number }>("/api/scan", {
      method: "POST",
      body: JSON.stringify({ refresh, push_webhooks }),
    }),
  getChart: (market: Market, symbol: string, bars = 360) =>
    request<ChartPayload>(`/api/chart/${market}/${encodeURIComponent(symbol)}?bars=${bars}`),
  listPositions: (status?: string) => request<any[]>(`/api/positions${status ? `?status=${status}` : ""}`),
  openPosition: (body: any) => request<any>("/api/positions", { method: "POST", body: JSON.stringify(body) }),
  pyramidAdd: (id: string, body: { add_price: number; add_quantity: number; new_stop_price?: number }) =>
    request<any>(`/api/positions/${id}/add`, { method: "POST", body: JSON.stringify(body) }),
  updateStop: (id: string, body: { new_stop_price: number; mark_breakeven?: boolean }) =>
    request<any>(`/api/positions/${id}/stop`, { method: "PATCH", body: JSON.stringify(body) }),
  closePosition: (id: string, body: { exit_price: number; exit_reason?: string; close_ratio?: number }) =>
    request<any>(`/api/positions/${id}/close`, { method: "POST", body: JSON.stringify(body) }),
  setPolicy: (market: Market, policy_switch: PolicyStance | null, policy_mode: "AUTO" | "MANUAL" = "MANUAL") =>
    request<any>(`/api/accounts/${market}/policy`, {
      method: "POST",
      body: JSON.stringify({ policy_switch, policy_mode }),
    }),
  getPolicyIntel: (refresh = false) => request<PolicyIntelPayload>(`/api/policy?refresh=${refresh}`),
  refreshPolicyIntel: (market?: Market, push_webhooks = false) =>
    request<PolicyIntelPayload>("/api/policy/refresh", {
      method: "POST",
      body: JSON.stringify({ market: market ?? null, push_webhooks }),
    }),
  skimVault: (market: Market, amount: number) =>
    request<any>(`/api/accounts/${market}/vault-skim`, { method: "POST", body: JSON.stringify({ amount }) }),
  lockCooldown: (market: Market, days = 14) =>
    request<any>(`/api/accounts/${market}/cooldown`, { method: "POST", body: JSON.stringify({ days }) }),
  resetCooldown: (market: Market) => request<any>(`/api/accounts/${market}/reset-cooldown`, { method: "POST" }),
  ackAlert: (id: string) => request<any>(`/api/alerts/${id}/ack`, { method: "POST" }),
  saveWebhooks: (body: WebhookConfig) => request<WebhookConfig>("/api/webhooks", { method: "PUT", body: JSON.stringify(body) }),
  testWebhooks: () => request<{ delivered_channels: string[]; success: boolean }>("/api/webhooks/test", { method: "POST" }),
  getLatestResearch: () => request<ResearchPayload>("/api/research/latest"),
  runResearch: (start: string, end: string, refresh = false) =>
    request<ResearchPayload>("/api/research/run", { method: "POST", body: JSON.stringify({ start, end, refresh }) }),
};
