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
  direction_state?: "LONG_ONLY" | "SHORT_ONLY" | "NO_TRADE";
  daily_ma60?: number | null;
  cross_count_20?: number;
  execution_timeframe?: string;
  volatility_regime?: string;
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

export interface KillSwitchState {
  active: boolean;
  reason: string;
  updated_at: string | null;
}

export interface AssetSpecItem {
  asset_id: string;
  market: Market;
  asset_type: string;
  data_symbol: string;
  okx_swap_id: string | null;
  okx_spot_id: string | null;
  currency: string;
  lot_size: number;
  tick_size: number;
  price_limit_pct: number | null;
  trading_hours: string;
  timezone: string;
}

export interface DataQualityAuditPayload {
  overall_status: "HEALTHY" | "WARNING" | "CRITICAL";
  total_symbols: number;
  healthy_count: number;
  warning_count: number;
  critical_count: number;
  checked_at: string;
  reports: {
    market: string;
    symbol: string;
    bars_count: number;
    start_date: string;
    end_date: string;
    stale_days: number;
    missing_gap_count: number;
    duplicate_timestamps: number;
    invalid_ohlc_bars: number;
    extreme_jump_bars: number;
    zero_volume_bars: number;
    status: "HEALTHY" | "WARNING" | "CRITICAL";
    issues: string[];
  }[];
  lineage: {
    market: string;
    symbol: string;
    provider: string;
    fetched_at_utc: string;
    bars: number;
    start_date: string;
    end_date: string;
    sha256_short: string;
  }[];
}

export interface OMSOrderItem {
  cl_ord_id: string;
  exchange_ord_id: string;
  market: string;
  symbol: string;
  inst_id: string;
  direction: string;
  order_type: string;
  requested_sz: number;
  filled_sz: number;
  avg_fill_price: number;
  fee_paid: number;
  stop_loss_price: number;
  leverage: number;
  simulated: number;
  source: string;
  state: string;
  error_msg: string;
  created_at: string;
  updated_at: string;
}

export interface ReconcileReport {
  checked_at: string | null;
  status: "MATCHED" | "MISMATCH" | "SKIPPED_NOT_CONFIGURED" | "NEVER_RUN";
  matched_count: number;
  discrepancies: {
    symbol: string;
    type: string;
    detail: string;
  }[];
  auto_trading_paused: boolean;
  summary: string;
}

export interface DailyDigestResponse {
  title: string;
  body: string;
  delivered_channels: string[];
  alert_id: string;
}

export interface PortfolioRiskSummary {
  rule_version: string;
  exit_mode: "FIXED_2R" | "MA20_TRAILING";
  current_open_risk_pct: number;
  max_portfolio_risk_pct: number;
  us_long_risk_pct: number;
  us_short_risk_pct: number;
  max_correlated_us_risk_pct: number;
  current_drawdown_pct: number;
  drawdown_halt_pct: number;
  risk_halt_triggered: boolean;
  initial_risk_pct: number;
  addon_risk_pct: number;
  idea_max_risk_pct: number;
}

export interface FrameworkConfig {
  rule_version: string;
  direction_ma_period: number;
  direction_confirm_bars: number;
  direction_cross_lookback: number;
  direction_max_crosses: number;
  enable_module_a: boolean;
  pullback_ma_period: number;
  enable_module_b: boolean;
  bb_period: number;
  bb_std: number;
  bb_width_window: number;
  bb_width_quantile: number;
  bb_min_squeeze_bars: number;
  breakout_lookback: number;
  enable_us_volume_confirm: boolean;
  volume_confirm_mult: number;
  volume_confirm_window: number;
  atr_period: number;
  initial_stop_atr_mult: number;
  exit_mode: "FIXED_2R" | "MA20_TRAILING";
  fixed_tp_r_mult: number;
  breakeven_trigger_r: number;
  time_stop_bars: number;
  max_entry_gap_atr: number;
  idea_max_risk_pct: number;
  initial_risk_pct: number;
  addon_risk_pct: number;
  enable_pyramiding: boolean;
  max_adds: number;
  max_portfolio_risk_pct: number;
  enable_correlated_us_cap: boolean;
  max_correlated_us_risk_pct: number;
  drawdown_halt_pct: number;
  execution_timeframes: Record<string, string>;
}

export interface DashboardPayload {
  scanned_at: string;
  global: {
    base_currency: string;
    funds_source?: string;
    okx_demo_connected?: boolean;
    okx_demo_total_eq_usd?: number;
    okx_demo_avail_usd?: number;
    okx_demo_margin_used_usd?: number;
    okx_demo_unrealized_pnl_usd?: number;
    okx_demo_error?: string;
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
  kill_switch?: KillSwitchState;
  last_reconcile?: ReconcileReport | null;
  portfolio_risk?: PortfolioRiskSummary;
  framework_config?: FrameworkConfig;
  scoring_tiers: { low_max: number; medium_max: number };
}

export interface ChartPayload {
  market: Market;
  symbol: string;
  timeframe?: string;
  direction_state?: string;
  routed_strategies: string[];
  candles: { time: string | number; open: number; high: number; low: number; close: number; volume: number }[];
  indicators: {
    time: string | number;
    ma20: number | null;
    ma60: number | null;
    kama: number | null;
    vegas_fast: number | null;
    vegas_slow: number | null;
    er: number | null;
    atr: number | null;
  }[];
  markers: {
    time: string | number;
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

export interface OKXConfigSummary {
  configured: boolean;
  api_key_masked: string;
  has_secret: boolean;
  has_passphrase: boolean;
  simulated: boolean;
  proxy_url: string;
  td_mode: "cross" | "isolated";
  max_leverage: number;
}

export interface OKXSyncPayload {
  simulated: boolean;
  configured: boolean;
  balance: {
    total_eq_usd: number;
    adj_eq_usd: number;
    imr_usd: number;
    mmr_usd: number;
    details: { ccy: string; eq: number; avail_bal: number; eq_usd: number; upl: number }[];
  } | null;
  positions: {
    inst_id: string;
    inst_type: string;
    direction: Direction;
    pos_side: string;
    quantity: number;
    avg_price: number;
    mark_price: number;
    liquidation_price: number | null;
    leverage: number;
    margin_usd: number;
    unrealized_pnl: number;
    unrealized_pnl_ratio_pct: number;
    mgn_mode: string;
  }[];
  funding: { inst_id: string; funding_rate: number; next_funding_rate: number; funding_time: string };
  instruments: {
    spot_count: number;
    swap_count: number;
    mapped_watchlist: {
      symbol: string;
      market: string;
      swap_inst_id: string | null;
      spot_inst_id: string | null;
      tradable_on_okx: boolean;
    }[];
  };
}

export interface OKXAutoConfig {
  enabled: boolean;
  min_tier: "MEDIUM" | "HIGH";
  max_positions: number;
  max_daily_orders: number;
  max_leverage: number;
  risk_per_trade_pct: number;
  auto_pyramiding: boolean;
  allowed_markets: string[];
  last_run_at: string | null;
  last_summary: string;
}

export interface OKXAutoPayload {
  simulated_allowed: boolean;
  okx_configured: boolean;
  config: OKXAutoConfig;
  recent_logs: AlertItem[];
}

export interface OKXAutoRunResult {
  executed_at: string;
  status: string;
  okx_demo_equity_usd?: number;
  orders_sent: number;
  planned_or_executed?: number;
  message: string;
  actions: Record<string, any>[];
}

export interface SystemLogicPayload {
  framework_config?: FrameworkConfig;
  indicator_roles?: { indicator: string; role: string }[];
  philosophy: {
    core_motto: string;
    constitution: { title: string; detail: string }[];
  };
  pipeline_layers: { layer: string; name: string; summary: string }[];
  markets_matrix: {
    market: Market;
    currency: string;
    initial_capital: number;
    benchmark: string;
    allow_short: boolean;
    normal_leverage_cap: number;
    max_leverage: number;
    short_min_tier: string;
    t_plus_one: boolean;
    price_limit_pct: number | null;
    maintenance_margin_rate: number;
    routed_strategies: string[];
  }[];
  strategies_catalog: {
    id: string;
    title: string;
    origin: string;
    logic: string;
    stop_rule: string;
    active_markets: string[];
    status: "ACTIVE" | "PRUNED_ARCHIVED";
  }[];
  addon_triggers: { name: string; rule: string }[];
  scoring: {
    weights: Record<string, number>;
    tiers: {
      tier: string;
      score_range: string;
      trade_enabled: boolean;
      probe_fraction_pct: number;
      target_position_pct: number;
      max_leverage: number;
      risk_per_trade_pct: number;
      allow_pyramiding: boolean;
    }[];
  };
  risk_params: {
    breakeven_trigger_atr: number;
    trailing_atr_mult: number;
    trailing_stop_mode: string;
    pyramiding_min_profit_atr: number;
    pyramiding_max_adds: number;
    pyramiding_max_add_ratio: number;
    pyramiding_cap_at_initial_leverage: boolean;
    climax_trim_ratio_pct: number;
    climax_tight_atr_mult: number;
    high_amplitude_threshold_crypto_pct: number;
    high_amplitude_threshold_equity_pct: number;
    high_amplitude_leverage_mult: number;
    max_consecutive_losses: number;
    cooldown_bars: number;
    vault_trigger_gain_pct: number;
    vault_skim_ratio_pct: number;
    enable_three_day_rule: boolean;
    equity_leverage_tiers: { min_multiple: number; leverage_cap: number }[];
  };
  evolution_history: {
    round: string;
    change: string;
    global_return: string;
    max_dd: string;
    sharpe: string;
    pf: string;
    takeaway: string;
  }[];
}

export interface ResearchPayload {
  start: string;
  end: string;
  rule_version?: string;
  exit_mode?: string;
  global_summary: Record<string, any>;
  market_summaries: Record<string, any>[];
  global_equity_curve: { time: string; total_wealth: number; active_equity: number; vault_balance: number }[];
  market_curves: Record<string, { time: string; total_wealth: number; regime?: string }[]>;
  grouped_stats?: {
    group: string;
    trades: number;
    win_rate_pct: number;
    avg_r: number;
    payoff_ratio: number;
    profit_factor: number;
    net_pnl_cny: number;
    avg_hold_days: number;
  }[];
  variant_comparison?: Record<string, any>[];
  parameter_plateau?: {
    parameter: string;
    field: string;
    value: number;
    is_default: boolean;
    return_pct: number;
    max_dd_pct: number;
    sharpe: number;
    profit_factor: number;
    expectancy_r: number;
    trades: number;
  }[];
  pass_checklist?: { criterion: string; passed: boolean; detail: string }[];
  strategy_leaderboard: Record<string, any>[];
  tier_validation: Record<string, any>[];
  ablation_table: Record<string, any>[];
  walk_forward: Record<string, any>[];
  stress_tests?: {
    scenario: string;
    multiplier: number;
    return_pct: number;
    cagr_pct: number;
    max_dd_pct: number;
    sharpe: number;
    profit_factor: number;
    wear_pct: number;
  }[];
  monte_carlo?: {
    iterations: number;
    sample_trades: number;
    median_return_pct: number;
    p05_return_pct: number;
    p95_return_pct: number;
    median_max_dd_pct: number;
    p95_worst_dd_pct: number;
    p99_worst_dd_pct: number;
    prob_profitable_pct: number;
  };
  experiment_record?: Record<string, any>;
  experiments_history?: Record<string, any>[];
  correlation_matrix: Record<string, any>[];
  reviews: Record<string, any>[];
  trades_count?: number;
  trades_sample?: Record<string, any>[];
}

async function request<T>(url: string, options?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (res.status === 401 && typeof window !== "undefined" && window.location.pathname !== "/login") {
    window.location.replace("/login");
    throw new Error("未登录或会话已失效，正在跳转登录页...");
  }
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
  getAuthStatus: () => request<{ auth_enabled: boolean; authenticated: boolean; username: string | null }>("/api/auth/status"),
  logout: () => request<{ status: string }>("/api/auth/logout", { method: "POST" }),
  logoutAll: () => request<{ status: string }>("/api/auth/logout-all", { method: "POST" }),
  getDashboard: (refresh = false) => request<DashboardPayload>(`/api/dashboard?refresh=${refresh}`),
  getSystemLogic: () => request<SystemLogicPayload>("/api/system-logic"),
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
  runResearch: (start: string, end: string, refresh = false, exit_mode?: string, enable_module_b?: boolean) =>
    request<ResearchPayload>("/api/research/run", {
      method: "POST",
      body: JSON.stringify({ start, end, refresh, exit_mode, enable_module_b }),
    }),
  getFrameworkConfig: () => request<FrameworkConfig>("/api/framework/config"),
  updateFrameworkConfig: (body: {
    enable_module_a: boolean;
    enable_module_b: boolean;
    exit_mode: "FIXED_2R" | "MA20_TRAILING";
    enable_pyramiding: boolean;
    enable_correlated_us_cap: boolean;
    enable_us_volume_confirm: boolean;
    max_entry_gap_atr: number;
  }) => request<FrameworkConfig>("/api/framework/config", { method: "PUT", body: JSON.stringify(body) }),
  getOKXConfig: () => request<OKXConfigSummary>("/api/okx/config"),
  saveOKXConfig: (body: {
    api_key?: string;
    api_secret?: string;
    passphrase?: string;
    simulated: boolean;
    proxy_url: string;
    td_mode: "cross" | "isolated";
  }) => request<OKXConfigSummary>("/api/okx/config", { method: "PUT", body: JSON.stringify(body) }),
  testOKX: () =>
    request<{ reachable: boolean; server_ts: string; simulated: boolean; auth_ok: boolean; auth_message: string; total_eq_usd: number | null }>(
      "/api/okx/test",
      { method: "POST" }
    ),
  getOKXTicker: (inst_id: string) =>
    request<{ inst_id: string; last: number }>(`/api/okx/ticker?inst_id=${encodeURIComponent(inst_id)}`),
  syncOKX: () => request<OKXSyncPayload>("/api/okx/sync"),
  placeOKXOrder: (body: {
    market: Market;
    symbol: string;
    inst_id?: string;
    inst_type?: string;
    direction: Direction;
    size: number;
    stop_loss_price: number;
    take_profit_price?: number;
    leverage: number;
    order_type?: string;
    limit_price?: number;
  }) => request<{ order_id: string; status: string; inst_id: string; simulated: boolean; message: string }>("/api/okx/order", { method: "POST", body: JSON.stringify(body) }),
  closeOKXPosition: (body: { inst_id: string; mgn_mode: string; pos_side?: string }) =>
    request<any>("/api/okx/close", { method: "POST", body: JSON.stringify(body) }),
  getOKXAuto: () => request<OKXAutoPayload>("/api/okx/auto"),
  saveOKXAuto: (body: Omit<OKXAutoConfig, "last_run_at" | "last_summary">) =>
    request<OKXAutoPayload>("/api/okx/auto", { method: "PUT", body: JSON.stringify(body) }),
  runOKXAuto: (refresh = false) =>
    request<OKXAutoRunResult>("/api/okx/auto/run", {
      method: "POST",
      body: JSON.stringify({ refresh, push_webhooks: true }),
    }),
  getKillSwitch: () => request<KillSwitchState>("/api/kill-switch"),
  setKillSwitch: (active: boolean, reason: string) =>
    request<KillSwitchState>("/api/kill-switch", {
      method: "POST",
      body: JSON.stringify({ active, reason }),
    }),
  getAssetMaster: () => request<{ total: number; assets: AssetSpecItem[] }>("/api/assets"),
  getDataQuality: () => request<DataQualityAuditPayload>("/api/data-quality"),
  listOMSOrders: (limit = 40) => request<OMSOrderItem[]>(`/api/oms/orders?limit=${limit}`),
  getLastReconcile: () => request<ReconcileReport>("/api/okx/reconcile"),
  runReconcile: () => request<ReconcileReport>("/api/okx/reconcile", { method: "POST" }),
  sendDailyDigest: (force = true) =>
    request<DailyDigestResponse>("/api/digest/send", {
      method: "POST",
      body: JSON.stringify({ force }),
    }),
};
