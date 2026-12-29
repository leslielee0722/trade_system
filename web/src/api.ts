/* Strongly-typed REST API client for the Quant System FastAPI backend */

export type Market = "A_SHARE" | "US_STOCK" | "COMMODITY" | "BTC";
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
  initial_capital: number | null;
  active_cash: number;
  vault_locked: number;
  policy_switch: PolicyStance;
  policy_mode?: "AUTO" | "MANUAL";
  consecutive_losses: number;
  cooldown_until: string | null;
  loss_bars_left?: number;
  manual_until?: string | null;
  margin_in_positions: number;
  unrealized_pnl: number;
  active_equity: number;
  total_wealth: number;
  total_wealth_cny: number;
  return_pct: number | null;
  open_positions_count: number;
  max_leverage: number;
  allow_short: boolean;
}

export interface EntrySignal {
  confirmed_at?: string;
  breakout_atr?: number | null;
  counterpoints?: string[];
  market: Market;
  symbol: string;
  symbol_name?: string;
  signal_date: string;
  direction: Direction;
  timeframe: string;
  strategy: string;
  setup_type?: string;
  strategy_version?: string;
  supporting_strategies: string[];
  conviction_tier: ConvictionTier;
  conviction_score: number;
  strength_score?: number | null;
  rs60_pct?: number | null;
  turnover_yi?: number | null;
  risk_multiplier?: number;
  risk_budget_pct?: number;
  reserved_portfolio_risk_pct?: number;
  score_breakdown: Record<string, number>;
  entry_price: number;
  stop_price: number;
  stop_distance?: number;
  target_price: number | null;
  signal_bar_low?: number;
  signal_bar_high?: number;
  signal_atr?: number;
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
  resolved?: number;
  resolved_at?: string | null;
}

export interface WebhookConfig {
  enabled: boolean;
  wecom_url: string;
  serverchan_key: string;
  pushplus_token: string;
  scan_interval_minutes: number;
  quiet_routine_noise?: boolean;
}

export interface KillSwitchState {
  active: boolean;
  mode?: "NONE" | "BLOCK_NEW_ORDERS" | "EMERGENCY_FLATTEN";
  reason: string;
  updated_at: string | null;
}

export interface SafeModeState {
  safe_mode: boolean;
  status: string;
  reason: string;
  previous?: Record<string, any> | null;
  current?: Record<string, any> | null;
  triggered_at?: string | null;
  acknowledged_at?: string | null;
}

export interface ExecutionPermission {
  channel_status: "CONNECTED_DEMO" | "CONNECTED_LIVE" | "SYNC_FAILED" | "DISCONNECTED";
  channel_label: string;
  channel_synced_at: string | null;
  channel_last_valid_at: string | null;
  channel_error: string;
  environment: "demo" | "live";
  scan_status: "READY" | "NO_SCAN_YET";
  reconcile_status: "MATCHED" | "MISMATCH" | "UNKNOWN" | "NEVER_RUN" | "STALE" | "SKIPPED_NOT_CONFIGURED";
  reconcile_raw_status: string;
  reconcile_checked_at: string | null;
  reconcile_age_minutes: number | null;
  reconcile_stale: boolean;
  pending_oms_count: number;
  local_ledger_allowed: boolean;
  okx_execution_allowed: boolean;
  execution_allowed: boolean;
  blocking_reasons: string[];
  local_blocking_reasons: string[];
}

export interface FlattenReport {
  executed_at: string;
  saved_at?: string;
  status: "FLATTEN_CONFIRMED" | "FLATTEN_FAILED" | string;
  orders_sent: number;
  close_failures?: number;
  remaining_positions_count?: number | null;
  remaining_positions?: Record<string, any>[];
  reconcile_status?: string;
  message: string;
  actions: Record<string, any>[];
}

export interface RuntimeMeta {
  version: string;
  rule_version: string;
  config_hash: string;
  deployment_commit: string;
  environment: "research" | "paper" | "shadow" | "live" | string;
}

export interface OrderPreviewReq {
  market: Market;
  symbol: string;
  inst_id?: string;
  inst_type?: string;
  direction: Direction;
  desired_base_qty?: number | null;
  desired_contracts?: number | null;
  stop_loss_price: number;
  leverage: number;
  order_type?: string;
  limit_price?: number | null;
  strategy_entry_price?: number | null;
  strategy_stop_price?: number | null;
  strategy_qty?: number | null;
}

export interface OrderPreviewResponse {
  okx_added_risk_pct: number;
  stress_loss_usd: number;
  inst_id: string;
  inst_type: "SWAP" | "SPOT";
  environment: "demo" | "live";
  spec_ok: boolean;
  ct_val: number;
  ct_val_ccy: string;
  lot_sz: number;
  min_sz: number;
  tick_sz: number;
  inst_max_lever: number;
  unit_label: string;
  contracts: number;
  base_qty: number;
  quote_price: number | null;
  quoted_at: string | null;
  entry_ref: number;
  notional_usd: number;
  estimated_margin_usd: number;
  cost_assumption_pct: number;
  estimated_fee_slippage_usd: number;
  scenario_stop_loss_usd: number;
  scenario_stop_loss_cny: number;
  added_risk_pct: number;
  post_order_portfolio_risk_pct: number;
  strategy_diff: string[];
  warnings: string[];
  can_submit: boolean;
  blocking_reasons: string[];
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
  ref_price?: number;
  ct_val?: number;
  leverage: number;
  simulated: number;
  source: string;
  state: string;
  error_msg: string;
  created_at: string;
  updated_at: string;
}

export interface ReconcileReport {
  simulated?: boolean;
  checked_at: string | null;
  status: "MATCHED" | "MISMATCH" | "UNKNOWN" | "STALE" | "SKIPPED_NOT_CONFIGURED" | "NEVER_RUN";
  matched_count: number;
  coverage?: { inst_id: string; direction: string; contracts: number; protected: number | null; verified: boolean }[];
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
  market_slots?: Partial<Record<Market, { held: number; pending: number; reserved: number; limit: number }>>;
  current_open_risk_pct: number;
  reserved_total_risk_pct?: number;
  available_risk_pct?: number;
  max_portfolio_risk_pct: number;
  us_long_risk_pct: number;
  us_short_risk_pct: number;
  max_correlated_us_risk_pct: number;
  current_drawdown_pct: number;
  global_high_water_mark?: number;
  drawdown_halt_pct: number;
  dd_throttle_mult?: number;
  dd_tier?: "NORMAL" | "TIER1_DEFENSE" | "TIER2_DEFENSE" | "HALT";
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
  pullback_ma_period: number;
  bb_period: number;
  bb_std: number;
  bb_width_window: number;
  bb_width_quantile: number;
  bb_min_squeeze_bars: number;
  breakout_lookback: number;
  enable_us_volume_confirm: boolean;
  volume_confirm_mult: number;
  volume_confirm_window: number;
  enable_a_share_benchmark_gate?: boolean;
  enable_a_share_strength_ranking?: boolean;
  enable_conviction_sizing?: boolean;
  high_conviction_score_threshold?: number;
  high_conviction_risk_mult?: number;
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
  market_pyramiding?: Record<string, { max_adds?: number; ratios?: number[] }>;
  pyramid_qty_ratios?: number[];
  pyramid_trigger_r_steps?: number[];
  max_portfolio_risk_pct: number;
  enable_correlated_us_cap: boolean;
  max_correlated_us_risk_pct: number;
  enable_tiered_dd_throttle?: boolean;
  dd_tier1_pct?: number;
  dd_tier1_mult?: number;
  dd_tier2_pct?: number;
  dd_tier2_mult?: number;
  drawdown_halt_pct: number;
  execution_timeframes: Record<string, string>;
}

export interface AShareUniverseStatus {
  enabled: boolean;
  running: boolean;
  phase: string;
  updated_at?: string | null;
  trade_date?: string | null;
  total_raw: number;
  eligible_count: number;
  synced_count: number;
  backfill_total: number;
  backfill_done: number;
  incremental_appended: number;
  qfq_refreshed: number;
  failed_count: number;
  filter_stats?: Record<string, number>;
  rules?: {
    exclude_st: boolean;
    exclude_bse: boolean;
    min_float_mktcap_yi: number;
    min_daily_amount_wan: number;
    history_bars: number;
  };
  error?: string;
}

export interface AShareUniverseItem {
  symbol: string;
  code: string;
  name: string;
  close: number;
  change_pct: number;
  float_mktcap_yi: number;
  amount: number;
  turnover_pct: number;
  pe: number;
  pb: number;
}

export interface ScanCoverageMarket {
  market: string;
  expected_close_date?: string | null;
  last_successful_close_date?: string | null;
  last_successful_at?: string | null;
  missing_or_incomplete_expected: boolean;
  latest_job?: {
    job_id: string;
    status: string;
    trigger_type: string;
    target_close_date: string;
    universe_known: boolean;
    universe_count: number | null;
    classified_total: number;
    is_complete_coverage: boolean;
    attempt_count: number;
    end_reason: string;
    status_counts: Record<string, number>;
  } | null;
  unfinished_jobs: { job_id: string; target_close_date: string; status: string; end_reason: string }[];
}

export interface ScanCoveragePayload {
  drain: { active: boolean; reason: string; updated_at: string | null };
  auto_recovery: { enabled: boolean; reason: string; updated_at: string | null };
  markets: Record<string, ScanCoverageMarket>;
}

export interface WorkerHealthSummary {
  present: boolean;
  healthy: boolean;
  health_grade?: string;
  health_reason?: string;
  age_seconds?: number;
  axes?: {
    process_running: boolean;
    scan_jobs_healthy: boolean;
    protection_effective: boolean;
    protection_reason?: string;
    external_alert_delivered: string;
  };
  axis_sources?: Record<string, string>;
  failed_critical_jobs?: string[];
  degraded_critical_jobs?: string[];
  timed_out_lease_jobs?: string[];
  deferred_lease_jobs?: string[];
  scan_gap_markets?: string[];
  ws_monitor?: {
    enabled?: boolean;
    connected?: boolean;
    authenticated?: boolean;
    auth_state?: string;
    simulated?: boolean;
    last_notice?: string | null;
    last_error?: string | null;
  };
}

export interface DashboardPayload {
  scan_coverage?: ScanCoveragePayload;
  worker_health?: WorkerHealthSummary;
  manual_live_monitor?: {status: string; candidate_count?: number};
  operations?: {
    monitor: { state: string; checked_at?: string; drawdown_pct?: number };
    scan: { state: string; completed_at?: string; gaps?: number };
    notifications: boolean;
    research_running: boolean;
  };
  pending_exits?: Array<{position_id: string; symbol: string; market: Market; pending_exit: string}>;
  watchlist?: Array<{ market: Market; symbol: string; symbol_name?: string; timeframe: string; side: string; kind: string;
    level: number; distance_atr: number; stage: "WATCH" | "READY"; waiting_for: string; invalidation: string }>;
  data_gaps?: string[];
  has_scan?: boolean;
  a_share_universe?: AShareUniverseStatus;
  a_share_scan_stats?: {
    dynamic_enabled: boolean;
    scanned_symbols: number;
    total_signals_found: number;
    benchmark_gate_enabled?: boolean;
    benchmark_gate_open?: boolean;
    benchmark_direction_state?: string;
    strength_ranking_enabled?: boolean;
  } | null;
  scanned_at: string;
  global: {
    base_currency: string;
    funds_source?: string;
    okx_status?: "CONNECTED_DEMO" | "CONNECTED_LIVE" | "SYNC_FAILED" | "DISCONNECTED";
    okx_synced_at?: string | null;
    okx_last_valid_at?: string | null;
    okx_demo_connected?: boolean;
    okx_demo_total_eq_usd?: number;
    okx_demo_avail_usd?: number;
    okx_demo_margin_used_usd?: number;
    okx_demo_unrealized_pnl_usd?: number;
    okx_demo_error?: string;
    okx_positions?: OKXSyncPayload["positions"];
    initial_capital_cny: number | null;
    active_equity_cny: number;
    vault_locked_cny: number;
    total_wealth_cny: number;
    total_return_pct: number | null;
    unrealized_return_pct?: number | null;
    accounts: MarketAccount[];
  };
  regimes: Record<string, RegimeInfo>;
  entry_signals: EntrySignal[];
  position_monitors: PositionMonitor[];
  alerts: AlertItem[];
  webhooks: WebhookConfig;
  kill_switch?: KillSwitchState;
  safe_mode?: SafeModeState;
  last_reconcile?: ReconcileReport | null;
  last_flatten?: FlattenReport | null;
  execution_permission?: ExecutionPermission;
  portfolio_risk?: PortfolioRiskSummary;
  framework_config?: FrameworkConfig;
  okx_config?: OKXConfigSummary;
  okx_auto?: OKXAutoConfig;
  oms_orders?: OMSOrderItem[];
  pending_oms?: OMSOrderItem[];
  runtime_meta?: RuntimeMeta;
  scoring_tiers: { low_max: number; medium_max: number };
}

export interface ChartPayload {
  market: Market;
  symbol: string;
  timeframe?: string;
  trail_ma_period?: number;
  timezone?: string;
  last_bar_time?: string;
  bar_count?: number;
  direction_state?: string;
  routed_strategies: string[];
  candles: { time: string | number; open: number; high: number; low: number; close: number; volume: number }[];
  indicators: {
    time: string | number;
    ma20: number | null;
    ma60: number | null;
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
  price_lines: { price: number; color: string; title: string; style?: "solid" | "dashed"; kind?: "confirmed" | "planned" }[];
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
    status: "ACTIVE" | "TOGGLED_OFF";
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

export type Venue = "okx" | "demo" | "stock";
export interface ResearchPayload {
  config_hash?: string;
  deployment_commit?: string;
  inputs?: {
    venue: Venue; scope: string; listings_as_of: string;
    data_hash?: string;
    series?: Record<string, { bars: number; last: string; sha256: string; sources: Record<string,number> }>;
  };
  margin_stress?: Array<{
    mode: "cross" | "isolated"; leverage: number | null; samples: number; gap: number;
    before_stop: number; failed_stop: number; incomplete: number; minimum_buffer_pct: number | null;
    worst: null | { market: string; symbols: string[]; time: string; phase: string; buffer: number; currency: string };
  }>;
  big_winners?: Array<{ threshold: number; count: number; sample: number; profit_share_pct: number | null }>;
  start: string;
  end: string;
  rule_version?: string;
  exit_mode?: string;
  insufficient_data?: boolean;
  last_trade_exit_time?: string | null;
  longest_flat_days?: number;
  risk_halt_time?: string | null;
  global_summary: Record<string, any>;
  market_summaries: Record<string, any>[];
  global_equity_curve: { time: string; total_wealth: number; active_equity: number; vault_balance: number; gross_leverage?: number; net_leverage?: number }[];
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

export class RequestError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message);
  }
}

function requestError(status: number, raw: string): string {
  const fallback: Record<number, string> = {
    403: "当前账户没有操作权限", 404: "未找到对应记录", 409: "记录已变化，请刷新后重新核对",
    422: "输入内容不符合要求，请检查后重试", 429: "请求过于频繁，请稍后重试",
    500: "服务端处理失败", 502: "后台服务暂时不可用", 503: "服务暂时不可用", 504: "服务响应超时",
  };
  const generic = fallback[status] ?? "请求未完成";
  try {
    const error = JSON.parse(raw);
    const detail = error?.detail ?? error?.message;
    if (typeof detail === "string" && detail.trim()) return detail;
    if (typeof detail?.message === "string") return detail.message;
    if (Array.isArray(detail)) {
      // Validation errors can carry a copy of the input, including credentials. Only report field names.
      const fields = detail.map(item => item?.loc?.slice(1).join(".")).filter(Boolean);
      if (fields.length) return generic + "（" + fields.join("、") + "）";
    }
  } catch {
    if (raw.trim() && !raw.trim().startsWith("<") && raw.length < 260 && /[一-龥]/.test(raw)) return raw;
  }
  return generic + "（" + status + "）";
}

async function request<T>(url: string, options?: RequestInit): Promise<T> {
  let res: Response;
  // Limit background reads only. An in-flight write may have reached the server.
  const readOnly = !options?.method || options.method === "GET";
  const signal = options?.signal ?? (readOnly ? AbortSignal.timeout?.(60_000) : undefined);
  try {
    res = await fetch(url, {
      credentials: "same-origin",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      ...options,
      signal,
    });
  } catch (error) {
    if (options?.signal?.aborted) throw error;
    if (signal?.aborted) throw new RequestError(0, "读取超时，请重试。");
    throw new RequestError(0, options?.method && options.method !== "GET"
      ? "未收到操作回执，请先核对实际状态，避免重复提交。"
      : "无法连接后台服务，请检查网络。");
  }
  if (res.status === 401 && window.location.pathname !== "/login") {
    window.location.replace("/login");
    throw new RequestError(401, "登录已失效，正在跳转登录页…");
  }
  if (!res.ok) throw new RequestError(res.status, requestError(res.status, await res.text()));
  try {
    return (await res.json()) as T;
  } catch {
    throw new RequestError(res.status, "无法读取服务端回执，请核对状态后再操作。");
  }
}

// Bound reads, including a stalled response body, before the next 30 s poll.
// Never retry or cancel a trading instruction on a timer.
async function readStatus<T>(url: string, controller = new AbortController()): Promise<T> {
  const timer = window.setTimeout(() => controller.abort(), 15_000);
  try {
    return await request<T>(url, { signal: controller.signal, cache: "no-store" });
  } catch (error) {
    if (controller.signal.aborted) throw new Error("读取状态超时，请重试核对");
    throw error;
  } finally {
    window.clearTimeout(timer);
  }
}

async function getSnapshot(refresh_okx = false, signal?: AbortSignal) {
  const data = await request<DashboardPayload>(`/api/snapshot?refresh_okx=${refresh_okx}`, {signal});
  const rows = (value: unknown) => Array.isArray(value) &&
    value.every(row => row && typeof row === "object" && !Array.isArray(row));
  if (!rows(data?.global?.accounts) || !rows(data.entry_signals) ||
      !rows(data.position_monitors) || !rows(data.alerts) ||
      typeof data.okx_config?.simulated !== "boolean" || typeof data.okx_config.configured !== "boolean" ||
      [data.watchlist, data.oms_orders, data.pending_oms, data.global.okx_positions, data.last_reconcile?.coverage,
        data.last_reconcile?.discrepancies].some(list => list !== undefined && !rows(list))) {
    throw new Error("快照数据不完整，请重新核对账户和委托状态");
  }
  return data;
}

export interface PaperAutomation {
  enabled: boolean;
  has_more: boolean;
  records: {
    event_key: string;
    venue: string;
    created_at: string;
    symbol: string;
    action: string;
    status: string;
    reason: string;
    detail: {
      order?: { price: number; qty: number; order_id?: string };
      order_id?: string;
      signal_date?: string;
      direction?: string;
      strategy?: string;
      signal?: { signal_date?: string };
      size?: number;
      avg_fill_price?: number;
      cl_ord_id?: string;
      exit_reason?: string;
    };
  }[];
}
async function paperRecords(
  venue: "ALL" | "OKX" | "AS01" = "ALL", term = "", market?: Market, controller?: AbortController,
) {
  const params = new URLSearchParams();
  if (venue !== "ALL") params.set("venue", venue);
  if (term) params.set("q", term);
  if (market) params.set("market", market);
  const url = "/api/credit-paper/automation" + (params.size ? "?" + params : "");
  const value = await readStatus<PaperAutomation>(url, controller);
  if (typeof value?.enabled !== "boolean" || typeof value.has_more !== "boolean" ||
      !Array.isArray(value.records) || !value.records.every(r => r?.event_key && r.detail &&
        typeof r.detail === "object" && (venue === "ALL" || venue === r.venue) &&
        typeof r.venue === "string" && typeof r.reason === "string" && typeof r.symbol === "string" &&
        typeof r.status === "string" && typeof r.action === "string")) {
    throw new Error("模拟执行记录不完整，请刷新核对");
  }
  return value;
}
export type PaperSide = "buy" | "sell" | "margin_buy" | "short_sell" | "buy_to_cover" | "repay_margin";
export type CreditPaper = { initialized: false; cash: number } | {
  initialized: true; revision: string; trade_date: string; blocked: boolean;
  net_assets: number; available_cash: number; total_pnl: number; financing_debt: number;
  short_market_value: number; interest_accrued: number; margin_available: number;
  maintenance_ratio: number | null; margin_call: boolean; forced_liquidation: boolean;
  positions: {code: string; name: string; long_qty: number; long_available: number; short_qty: number; last_price: number}[];
  orders: {order_id: string; trade_date: string; code: string; side: PaperSide; price: number; qty: number; status: string; reason: string}[];
};

export type LiveChoice = {
  market: Exclude<Market, "A_SHARE">; symbol: string; direction: Direction;
  action: "OPEN" | "CLOSE"; attempt_id?: string; size?: number;
};
export type LiveTicket = LiveChoice & {
  ticket: string; expires: number; server_time: number; account: string;
  size: number; inst_id: string; price: number; pos_side:string; ct: number; notional: number;
  stop?: number; limit?: number; loss?: number; mark?: number; friction?: number; loss_cap?: number; risk_fx_usd?: number;
  available?: number; risk_equity?: number; signal_deadline?: number;
  min_size?: number; lot?: number; tick?:string; fee_rate?:number; max_contracts?:number; exposure?: number; depth?: number; position_id?: string; signal_date?:string;
};
export type LiveLimits = {
  max_notional_usdt:number; max_loss_usdt:number; max_total_usdt:number;
  max_daily_entries:number; max_daily_drawdown_pct:number;
};
type LiveProof = {
  mark_price:number; liquidation_price?:number | null; protected?:number | null;
  contracts:number; verified:boolean; leverage:number; position_id:string;
};
export type LiveDesk = {
  server_time:number; configured:boolean; operator:boolean; blocked?:boolean; account?:string;
  monitor_required:boolean; monitor_fresh?:boolean; monitor?:{at?:number;status?:string;issues?:string[]};
  lock?:{active:boolean; reason:string; lock_id?:string};
  blockers:string[]; limits?:LiveLimits;
  daily?:{day:string;equity?:number;peak?:number;entries:number;drawdown_pct?:number;checked_at?:number};
  events:{name:string;recorded_at:number;client_id?:string}[];
  signals:(Omit<LiveChoice,"action"> & {signal_date:string;stop_price:number;entry_price:number;confirmed_at?:string;strategy?:string;reason:string;signal_deadline:number;restriction?:string})[];
  positions:(Omit<LiveChoice,"action"> & {position_id:string;quantity:number;avg_entry_price:number;
    closing:boolean;inst_id?:string;contracts?:number;current_stop_price:number;protection?:LiveProof})[];
  confirmations:(LiveChoice & {inst_id:string;state:string;confirmed_at?:number;client_id?:string;
    exchange_ord_id?:string;filled_sz?:number;avg_fill_price?:number;fee_paid?:number;limit?:number;stop?:number})[];
  closures:{symbol:string;direction:Direction;exit_time:string;exit_price:number;exit_reason:string;
    realized_pnl:number;fee?:number;funding?:number;penalty?:number;gross?:number;settled?:number;entry_order_id?:string;entry_trade_ids?:string[];
    exit_order_ids?:string[];exit_trade_ids?:string[];bill_count?:number|null}[];
  orders:Pick<OMSOrderItem, "cl_ord_id" | "exchange_ord_id" | "state" | "inst_id" | "filled_sz" | "requested_sz" |
    "avg_fill_price" | "fee_paid" | "created_at" | "simulated">[];
  reconcile?:{checked_at?:string;status?:string;matched_count?:number;discrepancies:{type:string;symbol?:string}[]};
};

export interface Pool74Book {
  id: "cn" | "wait" | "once" | "reference";
  notice?: string;
  label: string;
  currency: "CNY" | "USDT";
  initial: number;
  equity: number | null;
  drawdown_pct: number | null;
  gross_pct: number | null;
  positions: number | null;
  halted: boolean;
  as_of: string | null;
  signals: { market: Market; symbol: string; action: string; side: Direction; reason: string }[];
}

export interface UsStudy75 {
  start: string;
  as_of: string;
  initial: 65000;
  currency: "USDT";
  pairs: {
    plan: "wait" | "once";
    with_us: number;
    without_us: number;
    net: number;
    closed: number;
    us_direct: number;
    btc_change: number;
    commodity_change: number;
    us_opens: number;
    us_closed: number;
    halted: boolean;
  }[];
}

function stamp(s: string | null) {
  return typeof s === "string" && /T.*(Z|[+-]\d\d:\d\d)$/.test(s) ? Date.parse(s) : NaN;
}

function validUsStudy(study: UsStudy75, updated: string | null) {
  const start = stamp(study.start), end = stamp(study.as_of), now = stamp(updated);
  // At activation the last completed hour can predate the common start.
  if (!(start <= now && end <= now && start - end < 3_600_000) ||
      study.initial !== 65000 || study.currency !== "USDT" ||
      !Array.isArray(study.pairs) || study.pairs.length !== 2) return false;
  const zero = (n: number) => Math.abs(n) <= 1e-6;
  return study.pairs.every(p => {
    if (!p || !["wait", "once"].includes(p.plan) || typeof p.halted !== "boolean" ||
        !Number.isSafeInteger(p.us_opens) || !Number.isSafeInteger(p.us_closed) ||
        p.us_closed < 0 || p.us_closed > p.us_opens) return false;
    const differences = [p.net, p.closed, p.us_direct, p.btc_change, p.commodity_change];
    return [p.with_us, p.without_us, ...differences].every(Number.isFinite) &&
      p.with_us > 0 && p.without_us > 0 &&
      zero(p.with_us - p.without_us - p.net) &&
      zero(p.us_direct + p.btc_change + p.commodity_change - p.net) &&
      (p.us_opens > 0 || differences.every(zero));
  }) && study.pairs[0].plan !== study.pairs[1].plan;
}

export interface LiquidityBook76 {
  id: "wait" | "once" | "reference" | "WU" | "WO" | "FU" | "FO";
  fills: number;
  hours: number;
  missing: number;
  above_one_pct: number;
  exceeds_hour: number;
  worst?: {
    market: Exclude<Market, "A_SHARE">;
    symbol: string;
    at: string;
    notional: number;
    turnover: number;
    share_pct: number;
  } | null;
}

interface Liquidity76 {
  version: "7.6";
  as_of: string;
  books: LiquidityBook76[];
}

function validCapacity(book: LiquidityBook76, cutoff: number, start: number) {
  const { fills, hours, missing, above_one_pct, exceeds_hour, worst } = book;
  if (![fills, hours, missing, above_one_pct, exceeds_hour].every(n => Number.isSafeInteger(n) && n >= 0) ||
      hours > fills || (hours === 0) !== (fills === 0) ||
      above_one_pct > hours - missing || exceeds_hour > above_one_pct) return false;
  if (hours === missing) return worst == null;
  if (!worst || !["BTC", "US_STOCK", "COMMODITY"].includes(worst.market) ||
      typeof worst.symbol !== "string" || !worst.symbol.trim()) return false;
  const at = stamp(worst.at);
  if (at % 3_600_000 !== 0 || at < start || at >= cutoff) return false;
  const { notional, turnover, share_pct } = worst;
  return [notional, turnover, share_pct].every(n => Number.isFinite(n) && n > 0) &&
    Math.abs(share_pct - notional / turnover * 100) <= share_pct * 1e-8 &&
    // Match the simulation's floating-point tolerance at both boundaries.
    (share_pct > 1 + 1e-10) === (above_one_pct > 0) && (share_pct > 100 + 1e-10) === (exceeds_hour > 0);
}

const baseDepthIds = ["WU", "WO", "FU", "FO", "WB", "FB", "W1U", "W1O", "W0U", "W0O"] as const;

const feeDepthIds = ["NU", "NO", "DU", "DO"] as const;
const timeDepthIds = ["AU", "AO", "TU", "TO"] as const;
const depthIds = [...baseDepthIds, ...feeDepthIds, ...timeDepthIds] as const;

export interface DepthBook77 {
  id: typeof depthIds[number];
  equity: number;
  closed: number;
  dd_pct: number;
  fees: number;
  funding: number;
  adds: number;
  fills: number;
  waiting: number;
  queued_usdt: number;
  longest_hours: number;
  partial_fills: number;
  fee_signals?: number;
  time_signals?: number;
  halted: boolean;
}

export interface DepthStudy77 {
  version: "7.7";
  start: string;
  as_of: string;
  initial: 65000;
  currency: "USDT";
  limit_pct: 1;
  books: DepthBook77[];
}

const comboIds = ["OCU", "HCU", "OMU", "HMU", "OCO", "HCO", "OMO", "HMO"] as const;

export interface ComboBook78 extends Omit<DepthBook77, "id" | "fee_signals" | "time_signals"> {
  id: typeof comboIds[number];
  probe_cuts: number;
  cm_opens: number;
}

export interface ComboStudy78 extends Omit<DepthStudy77, "version" | "books"> {
  version: "7.8";
  books: ComboBook78[];
}

function validDepthBook(book: DepthBook77 | ComboBook78, beforeStart: boolean) {
  const { id, fills, adds, partial_fills, waiting, longest_hours, equity, closed, dd_pct, fees, funding, queued_usdt } = book;
  const timed = "time_signals" in book ? book.time_signals : undefined;
  if (timed !== undefined && (!timeDepthIds.some(code => code === id) ||
      !Number.isSafeInteger(timed) || timed < 0 || timed > fills)) return false;
  const triggers = "fee_signals" in book ? book.fee_signals : undefined;
  if (triggers !== undefined && (!feeDepthIds.some(code => code === id) ||
      !Number.isSafeInteger(triggers) || triggers < 0 || triggers > fills)) return false;
  if (![equity, closed, dd_pct, fees, funding, queued_usdt].every(Number.isFinite) ||
      equity <= 0 || dd_pct < 0 || dd_pct >= 100 || fees < 0 || queued_usdt < 0 ||
      typeof book.halted !== "boolean" ||
      ![fills, adds, partial_fills, waiting, longest_hours].every(n => Number.isSafeInteger(n) && n >= 0) ||
      adds + partial_fills > fills || waiting > fills || (id.startsWith("W0") && adds !== 0) ||
      (id.endsWith("B") && (partial_fills || waiting || longest_hours)) ||
      (waiting === 0) !== (queued_usdt === 0) || (beforeStart && fills !== 0)) return false;
  return fills > 0 || (equity === 65000 && closed === 0 && fees === 0 && funding === 0 &&
    dd_pct === 0 && !waiting && !longest_hours);
}

// A rejected book disables only its own comparisons. A duplicate ID is ambiguous.
function depthData(data: Pools74Status) {
  const study = data.depth_study;
  if (data.depth_error === true) return { depth_study: undefined };
  const invalid = { depth_study: undefined, depthInvalid: true };
  if (data.depth_error !== undefined && data.depth_error !== false) return invalid;
  if (study == null) return { depth_study: undefined };
  const start = stamp(study.start), cutoff = stamp(study.as_of), now = stamp(data.as_of);
  if (study.version !== "7.7" || study.initial !== 65000 || study.currency !== "USDT" ||
      study.limit_pct !== 1 || cutoff % 3_600_000 !== 0 ||
      !(start <= now && cutoff <= now && start - cutoff < 3_600_000) ||
      !Array.isArray(study.books)) return invalid;
  const books = depthIds.flatMap(id => {
    const matches = study.books.filter(b => b?.id === id);
    return matches.length === 1 && validDepthBook(matches[0], cutoff <= start) ? matches : [];
  });
  if (!books.length) return invalid;
  const withFees = study.books.some(book => feeDepthIds.some(code => code === book?.id));
  const withTime = study.books.some(book => timeDepthIds.some(code => code === book?.id));
  const expected = baseDepthIds.length + (withFees ? feeDepthIds.length : 0) + (withTime ? timeDepthIds.length : 0);
  return {
    depth_study: { ...study, books },
    depthInvalid: books.length !== expected || books.length !== study.books.length,
  };
}

function comboData(data: Pools74Status) {
  const study = data.combo_study;
  const empty = { combo_study: undefined, comboInvalid: false };
  const invalid = { combo_study: undefined, comboInvalid: true };
  if (data.combo_error === true) return empty;
  if (data.combo_error !== undefined && data.combo_error !== false) return invalid;
  if (study == null) return empty;
  const start = stamp(study.start), cutoff = stamp(study.as_of), now = stamp(data.as_of);
  if (study.version !== "7.8" || study.initial !== 65000 || study.currency !== "USDT" ||
      study.limit_pct !== 1 || cutoff % 3_600_000 !== 0 ||
      !(start <= now && cutoff <= now && start - cutoff < 3_600_000) ||
      !Array.isArray(study.books)) return invalid;
  const books = comboIds.flatMap(id => {
    const matches = study.books.filter(b => b?.id === id);
    if (matches.length !== 1 || !validDepthBook(matches[0], cutoff <= start)) return [];
    const { cm_opens, probe_cuts, adds, fills, partial_fills, halted } = matches[0];
    if (![cm_opens, probe_cuts].every(n => Number.isSafeInteger(n) && n >= 0) ||
        (id.startsWith("O") && probe_cuts !== 0) || (!fills && halted) ||
        // A probe cut needs its own prior BTC opening and cannot repeat in that cycle.
        cm_opens + 2 * probe_cuts + adds + partial_fills > fills) return [];
    return matches;
  });
  if (!books.length) return invalid;
  return {
    combo_study: { ...study, books },
    comboInvalid: books.length !== comboIds.length || books.length !== study.books.length,
  };
}

const capitalIds = ["U", "S", "O", "B65", "P"] as const;

export interface CapitalBook713 {
  id: typeof capitalIds[number];
  equity: number;
  closed: number;
  open_net: number;
  dd_pct: number;
  fees: number;
  funding: number;
  adds: number;
  fills: number;
  cycles: number;
  waiting: number;
  queued_usdt: number;
  halted: boolean;
  btc: number;
  commodity: number;
  us: number;
  idle: number;
}

export interface CapitalStudy713 {
  version: "7.13";
  start: string;
  as_of: string;
  initial: 65000;
  limit_pct: 1;
  currency: "USDT";
  days: number;
  difference: number;
  closed_difference: number;
  btc_scale: number;
  commodity_step: number;
  us_step: number;
  books: CapitalBook713[];
}

function capitalData(data: Pools74Status) {
  const s = data.capital_study;
  const empty = { capital_study: undefined, capitalInvalid: false };
  const invalid = { capital_study: undefined, capitalInvalid: true };
  if (data.capital_error === true) return empty;
  if (data.capital_error !== undefined && data.capital_error !== false) return invalid;
  if (s == null) return empty;
  const from = stamp(s.start), at = stamp(s.as_of), now = stamp(data.as_of);
  const day = (ms: number) => Math.floor(ms / 86_400_000);
  const same = (x: number, y: number) => Math.abs(x - y) < 1e-6;
  if (s.version !== "7.13" || s.currency !== "USDT" || s.initial !== 65000 || s.limit_pct !== 1 ||
      at % 3_600_000 !== 0 || !(from <= now && at <= now && from - at < 3_600_000) ||
      s.days !== day(at) - day(from) || !Array.isArray(s.books) || s.books.length !== capitalIds.length ||
      ![s.difference, s.closed_difference, s.btc_scale, s.commodity_step, s.us_step].every(Number.isFinite)) return invalid;
  const books = capitalIds.map(id => s.books.find(b => b?.id === id)!);
  for (const b of books) {
    if (!b || typeof b.halted !== "boolean" || b.idle !== (b.id === "P" ? 50000 : 0) ||
        ![b.equity,b.closed,b.open_net,b.fees,b.funding,b.dd_pct,b.queued_usdt,b.btc,b.commodity,b.us].every(Number.isFinite) ||
        b.equity <= b.idle || b.fees < 0 || b.dd_pct < 0 || b.dd_pct >= 100 || (!s.days && b.dd_pct) ||
        ![b.cycles,b.fills,b.adds,b.waiting].every(n => Number.isSafeInteger(n) && n >= 0) ||
        b.fills < b.cycles * 2 + b.adds + b.waiting || b.queued_usdt < 0 ||
        (b.waiting === 0) !== (b.queued_usdt === 0) || (!b.cycles && b.closed !== 0) ||
        (b.id === "B65" && (b.waiting || b.us || b.commodity)) || (b.id === "O" && b.us) ||
        !same(b.equity - 65000, b.closed + b.open_net) || !same(b.equity - 65000, b.btc + b.commodity + b.us) ||
        (at <= from && b.fills) || (!b.fills && (b.halted || b.equity !== 65000 ||
          [b.btc,b.commodity,b.us,b.dd_pct,b.fees,b.funding].some(x => x !== 0)))) return invalid;
  }
  const [u, split, o, btc] = books;
  if (!same(s.difference, u.equity - split.equity) ||
      !same(s.closed_difference, u.closed - split.closed) ||
      !same(s.btc_scale, btc.btc - split.btc) ||
      !same(s.commodity_step, o.equity - btc.equity - split.commodity) ||
      !same(s.us_step, u.equity - o.equity - split.us) ||
      !same(s.difference, s.btc_scale + s.commodity_step + s.us_step)) return invalid;
  return { capital_study: { ...s, books }, capitalInvalid: false };
}

const channelIds = ["ZU","LU","WU","TFU","ZO","LO","WO","TFO","ZB","LB","WB","TFB"] as const;

export interface ChannelBook714 extends Omit<CapitalBook713, "id" | "idle" | "open_net"> {
  id: typeof channelIds[number];
  first: number;
  second: number;
}

export interface ChannelStudy714 {
  version: "7.14";
  start: string;
  as_of: string;
  initial: 65000;
  limit_pct: 1;
  currency: "USDT";
  days: number;
  disagreements: number;
  signal_day: string;
  original: number;
  alternative: number;
  books: ChannelBook714[];
}

function channelData(data: Pools74Status) {
  const s = data.channel_study;
  const empty = { channel_study: undefined, channelInvalid: false };
  const invalid = { channel_study: undefined, channelInvalid: true };
  if (data.channel_error === true) return empty;
  if (data.channel_error !== undefined && data.channel_error !== false) return invalid;
  if (s == null) return empty;
  const from = stamp(s.start), at = stamp(s.as_of), now = stamp(data.as_of);
  const day = (ms: number) => Math.floor(ms / 86_400_000);
  const same = (x: number, y: number) => Math.abs(x - y) < 1e-6;
  const count = (n: number) => Number.isSafeInteger(n) && n >= 0;
  if (s.version !== "7.14" || s.currency !== "USDT" || s.initial !== 65000 || s.limit_pct !== 1 ||
      !Number.isFinite(at) || at % 3_600_000 !== 0 || !(from <= now && at <= now && from - at < 3_600_000) ||
      s.days !== day(at) - day(from) || !count(s.days) || !count(s.disagreements) || s.disagreements > s.days ||
      s.signal_day !== new Date(at - 86_400_000).toISOString().slice(0,10) ||
      ![s.original, s.alternative].every(n => Number.isInteger(n) && Math.abs(n) <= 2) ||
      s.original * s.alternative < 0 || Math.abs(s.original) > Math.abs(s.alternative) ||
      (s.days > 0 && s.original !== s.alternative && !s.disagreements) ||
      !Array.isArray(s.books) || s.books.length !== channelIds.length) return invalid;

  const books = channelIds.map(id => s.books.find(b => b?.id === id)!);
  for (const b of books) {
    if (!b || typeof b.halted !== "boolean" ||
        ![b.equity,b.closed,b.fees,b.funding,b.dd_pct,b.queued_usdt,b.btc,b.commodity,b.us].every(Number.isFinite) ||
        b.equity <= 0 || b.fees < 0 || b.dd_pct < 0 || b.dd_pct >= 100 || (!s.days && b.dd_pct) ||
        ![b.cycles,b.fills,b.adds,b.first,b.second,b.waiting].every(count) || b.second > b.first ||
        b.adds !== b.first + b.second || (b.id.startsWith("Z") && b.adds) || (b.id.startsWith("L") && b.second) ||
        b.fills < b.cycles * 2 + b.adds + b.waiting || b.queued_usdt < 0 ||
        (b.waiting === 0) !== (b.queued_usdt === 0) || (!b.cycles && !same(b.closed,0)) ||
        (b.id.endsWith("B") && (b.waiting || b.us || b.commodity)) || (b.id.endsWith("O") && b.us) ||
        !same(b.equity - 65000, b.btc + b.commodity + b.us) ||
        (at <= from && b.fills) || (!b.fills && (b.halted || b.equity !== 65000 ||
          [b.btc,b.commodity,b.us,b.dd_pct,b.fees,b.funding].some(x => x !== 0)))) return invalid;
  }
  return { channel_study: { ...s, books }, channelInvalid: false };
}

const budgetIds = ["W2","B2","N2","J2","W1","B1","N1","J1","W0","B0","N0","J0"] as const;

export interface BudgetBook718 extends Omit<ChannelBook714,"id"> {
  id: typeof budgetIds[number];
}
export interface BudgetStudy718 extends Pick<ChannelStudy714,
  "start" | "as_of" | "initial" | "limit_pct" | "currency" | "days" | "signal_day"> {
  version: "7.18";
  books: BudgetBook718[];
}

function budgetData(data: Pools74Status) {
  const s = data.budget_study;
  const empty = { budget_study: undefined, budgetInvalid: false };
  const invalid = { budget_study: undefined, budgetInvalid: true };
  if (data.budget_error === true) return empty;
  if (data.budget_error !== undefined && data.budget_error !== false) return invalid;
  if (s == null) return empty;
  const books = s.version === "7.18" && validPooledBooks(s, data.as_of, budgetIds);
  if (!books) return invalid;
  return {budget_study: {...s, books}, budgetInvalid: false};
}

const permitIds = ["IW","IA","IB","IF","JW","JA","JB","JF"] as const;
export interface PermitBook723 extends Omit<ChannelBook714,"id"> {
  id: typeof permitIds[number];
}
export interface PermitStudy723 extends Omit<ChannelStudy714, "version" | "books"> {
  version: "7.23";
  changed: boolean;
  books: PermitBook723[];
}

function permitData(data: Pools74Status) {
  const s = data.permit_study;
  const empty = { permit_study: undefined, permitInvalid: false };
  const invalid = { permit_study: undefined, permitInvalid: true };
  if (data.permit_error === true) return empty;
  if (data.permit_error !== undefined && data.permit_error !== false) return invalid;
  if (s == null) return empty;
  const books = s.version === "7.23" && validPooledBooks(s, data.as_of, permitIds);
  if (!books || !validTransition(s)) return invalid;
  return {permit_study: {...s, books}, permitInvalid: false};
}

export const minuteRegimes = ["IW","IF","JW","JF"] as const;
export const minuteClocks = ["D2","K2","S0","S1","S2"] as const;
type MinuteId = `${typeof minuteRegimes[number]}${typeof minuteClocks[number]}`;
const minuteIds = minuteRegimes.flatMap(g => minuteClocks.map(clock => (g+clock) as MinuteId));
export interface MinuteBook731 extends Omit<ChannelBook714, "id"> {
  id: MinuteId;
  open_net: number;
  gross_pct: number;
  risk_pct: number;
  orders: number;
  children: number;
  completed: number;
  full: number;
  registered: number;
  received: number;
  protected: number;
  pending_stop: boolean;
  conflicts: number;
}
export interface MinuteStudy731 extends Omit<PermitStudy723,"books"|"version"> {
  version: "7.31";
  books: MinuteBook731[];
}

function minuteData(data: Pools74Status) {
  const s = data.minute_study;
  const empty = {minute_study: undefined, minuteInvalid: false};
  const invalid = {minute_study: undefined, minuteInvalid: true};
  if (data.minute_error === true) return empty;
  if (data.minute_error !== undefined && data.minute_error !== false) return invalid;
  if (s == null) return empty;
  const books = s.version === "7.31" && validPooledBooks(s, data.as_of, minuteIds);
  if (!books || !validTransition(s)) return invalid;
  if (!validExecution(s, books)) return invalid;
  return {minute_study:{...s, books}, minuteInvalid:false};
}

export const allocationArms = ["BCU","BC","BU","B"] as const;
type AllocationId = `${typeof minuteRegimes[number]}S2_${typeof allocationArms[number]}`;
const allocationIds = minuteRegimes.flatMap(g => allocationArms.map(arm => (g+"S2_"+arm) as AllocationId));

export interface AllocationBook736 extends Omit<MinuteBook731,"id"> {
  id: AllocationId;
  proposals: number;
  opened: number;
  blocked_new: number;
  blocked_fees: number;
  blocked_existing: number;
  last_block: string | null;
  btc_pct: number;
}
export interface AllocationStudy736 extends Omit<MinuteStudy731, "books" | "version"> {
  version: "7.36";
  books: AllocationBook736[];
}

function validExecution(s: MinuteStudy731 | AllocationStudy736, books: (MinuteBook731|AllocationBook736)[]) {
  for (const b of books) {
    const hourly = b.id.endsWith("D2");
    const tries = b.id.endsWith("K2") ? 1 : 5;
    if (typeof b.pending_stop !== "boolean" || !Number.isFinite(b.open_net) ||
        Math.abs(b.equity - 65000 - b.closed - b.open_net) > 1e-6 ||
        ![b.gross_pct,b.risk_pct,b.registered,b.received].every(x=>Number.isFinite(x) && x>=0) ||
        ![b.orders,b.children,b.completed,b.full,b.protected,b.conflicts].every(x=>Number.isSafeInteger(x) && x>=0) ||
        (hourly && (b.orders || b.registered || b.conflicts || b.protected || b.pending_stop)) ||
        (!hourly && (b.completed < b.adds || b.protected > b.cycles)) ||
        b.completed > b.fills || b.completed > b.children || b.children > tries*b.orders ||
        b.full > b.completed || b.completed > b.orders || b.orders > s.days+1 ||
        b.received > b.registered+1e-8 || (!!b.registered !== !!b.orders) ||
        (!!b.received !== !!b.completed) || (b.pending_stop && !(b.gross_pct>0)) ||
        (!b.fills && (b.gross_pct || b.risk_pct)) || (!b.orders && b.conflicts) ||
        (b.id.endsWith("0") && b.conflicts) || (stamp(s.as_of)<=stamp(s.start) && b.orders)) return false;
  }
  return true;
}

function allocationData(data: Pools74Status) {
  const s = data.allocation_study;
  const empty = {allocation_study: undefined, allocationInvalid: false};
  const invalid = {allocation_study: undefined, allocationInvalid: true};
  if (data.allocation_error === true) return empty;
  if (data.allocation_error !== undefined && data.allocation_error !== false) return invalid;
  if (s == null) return empty;
  const books = s.version === "7.36" && validPooledBooks(s, data.as_of, allocationIds);
  if (!books || !validTransition(s) || !validExecution(s, books)) return invalid;
  for (const b of books) {
    const arm = b.id.slice(5);
    if (![b.proposals,b.opened,b.blocked_new,b.blocked_existing,b.blocked_fees].every(x=>Number.isSafeInteger(x) && x>=0) ||
        b.opened+b.blocked_new+b.conflicts > b.proposals || b.opened+b.completed>b.fills ||
        b.blocked_fees+b.blocked_existing > b.blocked_new ||
        (stamp(s.as_of)<=stamp(s.start) && b.proposals) || (!b.opened && (b.us || b.commodity || b.waiting)) ||
        !Number.isFinite(b.btc_pct) || b.btc_pct < 0 || b.btc_pct > b.gross_pct+1e-6 ||
        (b.pending_stop && b.btc_pct===0) || (!arm.includes("U") && b.us!==0) ||
        (!arm.includes("C") && b.commodity!==0) ||
        (arm==="B" && (b.proposals || Math.abs(b.gross_pct-b.btc_pct)>1e-6))) return invalid;
    if (b.blocked_new) {
      if (typeof b.last_block!=="string" || !/^\d{4}-\d{2}-\d{2}$/.test(b.last_block)) return invalid;
      const event=stamp(b.last_block+"T01:00:00Z");
      if (!(event>=stamp(s.start) && event<stamp(s.as_of)) ||
          new Date(event).toISOString().slice(0,10)!==b.last_block) return invalid;
    } else if (b.last_block!==null) return invalid;
  }
  return {allocation_study:{...s,books}, allocationInvalid:false};
}

function validTransition(s: PermitStudy723 | MinuteStudy731 | AllocationStudy736) {
  return typeof s.changed === "boolean" &&
    [s.original,s.alternative].every(n => Number.isInteger(n) && Math.abs(n)<=2) &&
    s.original*s.alternative >= 0 && Number.isSafeInteger(s.disagreements) &&
    s.disagreements >= 0 && s.disagreements <= s.days &&
    !(s.days > 0 && s.original !== s.alternative && !s.disagreements) &&
    !(s.days > 0 && s.original === s.alternative && s.disagreements === s.days);
}

function validPooledBooks<T extends PermitBook723 | BudgetBook718 | MinuteBook731 | AllocationBook736>(
  s: Omit<BudgetStudy718, "version" | "books"> & {books: T[]},
  parent: string | null, ids: readonly T["id"][],
): T[] | null {
  const at = stamp(s.as_of), from = stamp(s.start), now = stamp(parent);
  const count = (x: number) => Number.isSafeInteger(x) && x >= 0;
  if (s.currency !== "USDT" || s.limit_pct !== 1 || s.initial !== 65000 ||
      ![at,from,now].every(Number.isFinite) || at % 3_600_000 !== 0 || at > now || from > now || from - at >= 3_600_000 ||
      !count(s.days) || s.days !== Math.floor(at / 86400000) - Math.floor(from / 86400000) ||
      s.signal_day !== new Date(at - 86_400_000).toISOString().slice(0,10) ||
      !Array.isArray(s.books) || s.books.length !== ids.length) return null;
  const books = ids.map(id => s.books.find(b => b?.id === id)!);
  for (const b of books) {
    if (!b || typeof b.halted !== "boolean" ||
        ![b.equity,b.closed,b.fees,b.funding,b.dd_pct,b.queued_usdt,b.btc,b.commodity,b.us].every(Number.isFinite) ||
        b.equity <= 0 || b.fees < 0 || b.dd_pct < 0 || b.dd_pct >= 100 || (!s.days && b.dd_pct) ||
        ![b.cycles,b.fills,b.adds,b.first,b.second,b.waiting].every(count) ||
        b.adds !== b.first + b.second || b.second > b.first ||
        (b.id.endsWith("0") && b.adds) || (b.id.endsWith("1") && b.second) ||
        b.fills < b.cycles * 2 + b.adds + b.waiting || b.queued_usdt < 0 ||
        (b.waiting === 0) !== (b.queued_usdt === 0) || (!b.cycles && Math.abs(b.closed) > 1e-6) ||
        Math.abs((b.equity - 65000) - (b.btc + b.commodity + b.us)) > 1e-6 ||
        (at <= from && b.fills) || (!b.fills && (b.halted || b.equity !== 65000 ||
        [b.btc,b.commodity,b.us,b.dd_pct,b.fees,b.funding].some(x => x !== 0)))) return null;
  }
  return books;
}

export interface Pools74Status {
  version: "7.4";
  mode: "shadow";
  execution_version: string;
  as_of: string | null;
  status: "ready" | "waiting" | "partial" | "error" | "stale";
  message: string;
  books: Pool74Book[];
  us_study?: UsStudy75;
  usStudyInvalid?: boolean;
  liquidity?: Liquidity76;
  liquidityInvalid?: boolean;
  depth_study?: DepthStudy77;
  depth_error?: boolean;
  depthInvalid?: boolean;
  combo_study?: ComboStudy78;
  combo_error?: boolean;
  comboInvalid?: boolean;
  capital_study?: CapitalStudy713;
  capital_error?: boolean;
  capitalInvalid?: boolean;
  channel_study?: ChannelStudy714;
  channel_error?: boolean;
  channelInvalid?: boolean;
  budget_study?: BudgetStudy718;
  budget_error?: boolean;
  budgetInvalid?: boolean;
  permit_study?: PermitStudy723;
  permit_error?: boolean;
  permitInvalid?: boolean;
  minute_study?: MinuteStudy731;
  minute_error?: boolean;
  minuteInvalid?: boolean;
  allocation_study?: AllocationStudy736;
  allocation_error?: boolean;
  allocationInvalid?: boolean;
}

async function getPools74(controller: AbortController): Promise<Pools74Status> {
  const data = await readStatus<Pools74Status>("/api/strategy/pools74", controller);
  const text = (x: unknown) => typeof x === "string";
  const nullable = (x: unknown) => x == null || Number.isFinite(x);
  // Do not present a different environment or mixed currency books as forward simulation.
  if (data?.mode !== "shadow" || data.version !== "7.4" ||
      !["ready", "waiting", "partial", "error", "stale"].includes(data.status) ||
      !text(data.message) || !text(data.execution_version) || !(data.as_of == null || text(data.as_of)) ||
      !Array.isArray(data.books) || data.books.some(b =>
        !b || !["cn", "wait", "once", "reference"].includes(b.id) ||
        b.currency !== (b.id === "cn" ? "CNY" : "USDT") ||
        !Number.isFinite(b.initial) || b.initial <= 0 || !text(b.label) || (b.notice != null && !text(b.notice)) ||
        typeof b.halted !== "boolean" || !(b.as_of == null || text(b.as_of)) ||
        ![b.equity, b.drawdown_pct, b.gross_pct].every(nullable) ||
        !(b.positions == null || (Number.isInteger(b.positions) && b.positions >= 0)) ||
        !Array.isArray(b.signals) || b.signals.some(s =>
          !s || !(b.id === "cn" ? s.market === "A_SHARE" : ["US_STOCK", "COMMODITY", "BTC"].includes(s.market)) ||
          !["LONG", "SHORT"].includes(s.side) || ![s.symbol, s.action, s.reason].every(text))) ||
      new Set(data.books.map(b => b.id)).size !== data.books.length) {
    throw new Error("双池模拟数据与 7.4 版本不符");
  }
  // A bad optional comparison must not hide the independently validated 7.4 books.
  const invalid = data.us_study != null && !validUsStudy(data.us_study, data.as_of);
  const us_study = invalid ? undefined : data.us_study;
  const result = { ...data, ...depthData(data), ...comboData(data), ...capitalData(data), ...channelData(data), ...budgetData(data), ...permitData(data), ...minuteData(data), ...allocationData(data), usStudyInvalid: invalid, us_study, liquidityInvalid: false };
  const audit = data.liquidity;
  if (audit == null) return result;
  const cutoff = stamp(audit.as_of);
  if (audit.version !== "7.6" || cutoff % 3_600_000 !== 0 ||
      !(cutoff <= stamp(data.as_of)) || !Array.isArray(audit.books)) {
    return { ...result, liquidity: undefined, liquidityInvalid: true };
  }
  // Never mix a rejected comparison into the 7.4 capacity check.
  const primary = ["wait", "once", "reference"].filter(id => data.books.some(b => b.id === id));
  const paired = us_study && stamp(us_study.as_of) === cutoff ? ["WU", "WO", "FU", "FO"] : [];
  const books = [...primary, ...paired].flatMap(id => {
    const matches = audit.books.filter(b => b?.id === id);
    const start = paired.includes(id) && us_study ? stamp(us_study.start) : 0;
    return matches.length === 1 && validCapacity(matches[0], cutoff, start) ? matches : [];
  });
  return { ...result, liquidity: { ...audit, books }, liquidityInvalid: books.length !== audit.books.length };
}

export const api = {
  getPools74,
  enableAllPaper: () => request<{credit:boolean;okx:boolean;configured:boolean}>("/api/paper/enable-all", {method:"POST"}),
  liveDesk: (controller?:AbortController) => readStatus<LiveDesk>("/api/manual-live",controller),
  livePreview: (choice: LiveChoice) => request<LiveTicket>("/api/manual-live/preview", {
    method: "POST", body: JSON.stringify(choice),
  }),
  cancelLivePreview: (ticket: string) => request<{status:string}>("/api/manual-live/cancel", {
    method: "POST", body: JSON.stringify({ticket}),
  }),
  pauseLive: () => request<{status:string}>("/api/manual-live/pause", {method:"POST"}),
  resumeLive: (lock_id:string) => request<{status:string}>("/api/manual-live/resume", {
    method:"POST", body: JSON.stringify({lock_id,confirmation:"恢复实盘开仓"}),
  }),
  liveConfirm: (ticket: string) => request<{status:string;cl_ord_id:string;protection?:{state:string}}>("/api/manual-live/confirm", {
    method: "POST", body: JSON.stringify({ticket,confirmation:"确认实盘下单"}),
  }),
  reconcileLive: () => request<{status:string}>("/api/manual-live/reconcile", {method:"POST"}),
  paperRecords,
  setPaperAutomation: (enabled: boolean) => request<PaperAutomation>("/api/credit-paper/automation",
    { method: "PUT", body: JSON.stringify({ enabled }) }),
  creditPaper: () => readStatus<CreditPaper>("/api/credit-paper"),
  paperAction: (action: "init" | "order" | "settle", body: {revision?: string; code?: string; side?: PaperSide; qty?: number}) =>
    request<CreditPaper>(`/api/credit-paper/${action}`, {method: "POST", body: JSON.stringify(body)}),
  getAuthStatus: () => request<{ auth_enabled: boolean; authenticated: boolean; username: string | null }>("/api/auth/status"),
  logout: () => request<{ status: string }>("/api/auth/logout", { method: "POST" }),
  logoutAll: () => request<{ status: string }>("/api/auth/logout-all", { method: "POST" }),
  getSnapshot,
  getDashboard: (refresh = false, scan = true) => request<DashboardPayload>(`/api/dashboard?refresh=${refresh}&scan=${scan}`),
  getSystemLogic: () => request<SystemLogicPayload>("/api/system-logic"),
  getUniverse: () => request<Record<Market, { benchmark: string; currency: string; allow_short: boolean; max_leverage: number; routed_strategies: string[]; symbols: string[]; dynamic_full_market?: boolean }>>("/api/universe"),
  getAShareUniverse: (q = "", limit = 40) =>
    request<AShareUniverseStatus & { items: AShareUniverseItem[] }>(
      `/api/a-share/universe?q=${encodeURIComponent(q)}&limit=${limit}`
    ),
  syncAShareUniverse: (force_full_history = false) =>
    request<AShareUniverseStatus & { status: string }>(
      `/api/a-share/sync?force_full_history=${force_full_history}`,
      { method: "POST" }
    ),
  triggerScan: (refresh = false, push_webhooks = false) =>
    request<{ scanned_at: string; signals_found: number; new_alerts: number }>("/api/scan", {
      method: "POST",
      body: JSON.stringify({ refresh, push_webhooks }),
    }),
  getChart: (market: Market, symbol: string, bars = 360) =>
    request<ChartPayload>(`/api/chart/${market}/${encodeURIComponent(symbol)}?bars=${bars}`),
  reviewPosition: (id: string, label: string, lesson: string) =>
    request<{ label: string; lesson: string; updated_at: string }>(`/api/positions/${encodeURIComponent(id)}/review`, {
      method: "PUT", body: JSON.stringify({ label, lesson }),
    }),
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
  resolveAlert: (id: string) => request<any>(`/api/alerts/${id}/resolve`, { method: "POST" }),
  saveWebhooks: (body: WebhookConfig) => request<WebhookConfig>("/api/webhooks", { method: "PUT", body: JSON.stringify(body) }),
  testWebhooks: () => request<{ delivered_channels: string[]; success: boolean }>("/api/webhooks/test", { method: "POST" }),
  checkInputs: (id: string) => request<{ data_hash: string; checked: number; changed: {key: string; reason: string}[] }>(
    `/api/research/check-inputs?run_id=${encodeURIComponent(id)}`),
  getLatestResearch: () => request<ResearchPayload>("/api/research/latest"),
  runResearch: (start: string, end: string, refresh = false, exit_mode?: string, venue: Venue = "okx") =>
    request<ResearchPayload>("/api/research/run", {
      method: "POST",
      body: JSON.stringify({ start, end, refresh, exit_mode, venue }),
    }),
  getFrameworkConfig: () => request<FrameworkConfig>("/api/framework/config"),
  updateFrameworkConfig: (body: {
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
    request<{ inst_id: string; last: number; quoted_at?: string; environment?: "demo" | "live" }>(
      `/api/okx/ticker?inst_id=${encodeURIComponent(inst_id)}`
    ),
  previewOKXOrder: (body: OrderPreviewReq) =>
    request<OrderPreviewResponse>("/api/okx/order-preview", { method: "POST", body: JSON.stringify(body) }),
  updateOKXExchangeStop: (body: {
    simulated: boolean;
    inst_id: string;
    direction: Direction;
    size: number;
    new_stop_price: number;
    mgn_mode?: string;
    pos_side?: string;
  }) => request<any>("/api/okx/positions/stop", { method: "POST", body: JSON.stringify(body) }),
  triggerEmergencyFlatten: (reason: string, push_webhooks = false) =>
    request<FlattenReport>("/api/okx/emergency-flatten", {
      method: "POST",
      body: JSON.stringify({ reason, push_webhooks }),
    }),
  syncOKX: () => request<OKXSyncPayload>("/api/okx/sync"),
  placeOKXOrder: (body: { simulated: boolean;
    plan: { reason: string; invalidation: string; exit_rule: string; override_reason: string; signal_date: string };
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
    intent_id?: string;
    request_id?: string;
  }) => request<{ order_id: string; status: string; inst_id: string; simulated: boolean; message: string; intent_id?: string; cl_ord_id?: string }>("/api/okx/order", { method: "POST", body: JSON.stringify(body) }),
  closeOKXPosition: (body: { simulated: boolean; inst_id: string; mgn_mode: string; pos_side?: string }) =>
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
  setKillSwitch: (active: boolean, reason: string, mode?: "NONE" | "BLOCK_NEW_ORDERS" | "EMERGENCY_FLATTEN") =>
    request<KillSwitchState>("/api/kill-switch", {
      method: "POST",
      body: JSON.stringify({ active, reason, mode }),
    }),
  getSafeMode: () => request<SafeModeState>("/api/safe-mode"),
  ackSafeMode: () => request<SafeModeState>("/api/safe-mode/ack", { method: "POST" }),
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
  getScanJobs: (market?: string, limit = 30) =>
    request<{ jobs: any[]; coverage: ScanCoveragePayload }>(
      `/api/scan/jobs?limit=${limit}${market ? `&market=${encodeURIComponent(market)}` : ""}`
    ),
  getScanJobDetail: (jobId: string, includeSymbols = false) =>
    request<any>(`/api/scan/jobs/${encodeURIComponent(jobId)}?include_symbols=${includeSymbols}`),
  getScanCoverage: () => request<ScanCoveragePayload>("/api/scan/coverage"),
  getLegacyAudit: () => request<any>("/api/audit/legacy-positions"),
  getExecutionCycles: () => request<any>("/api/execution/cycles"),
  getWatchdog: () => request<any>("/api/ops/watchdog"),
  getConfigAudit: (limit = 30) => request<any>(`/api/config/audit?limit=${limit}`),
  getShadowReport: () => request<any>("/api/shadow/report"),
  getReadinessReport: () => request<any>("/api/readiness/report"),
  getTodayPlaybook: (maxCandidates = 10) =>
    request<any>(`/api/playbook/today?max_candidates=${maxCandidates}`),
  recordPlaybookFill: (body: {
    market: Market;
    symbol: string;
    direction: Direction;
    actual_fill_price: number;
    planned_entry_price: number;
    max_chase_open_price?: number;
    quantity: number;
    stop_price: number;
    conviction_tier?: ConvictionTier;
    conviction_score?: number;
    strategy_name?: string;
    reason?: string;
    allow_chase_override?: boolean;
  }) => request<any>("/api/playbook/record-fill", { method: "POST", body: JSON.stringify(body) }),
  getPositionsAttribution: (includeClosed = true) =>
    request<any>(`/api/positions/attribution?include_closed=${includeClosed}`),
  getStrategyLedger: () => request<any>("/api/strategy-ledger"),
  getWorkerStatus: () => request<any>("/api/ops/worker-status"),
  getFundingStatus: () => request<any>("/api/ops/funding-status"),
  getFXStatus: () => request<any>("/api/ops/fx-status"),
  getBackupStatus: () => request<any>("/api/ops/backup-status"),
  getUSCashBrokerStatus: () => request<any>("/api/brokers/us-cash/status"),
};
