// Fabricated scenario. All routes are fulfilled locally. Anything outside the test origin fails.
import { fileURLToPath } from "node:url";

const checked = new Date().toISOString();
const markets = ["A_SHARE", "US_STOCK", "COMMODITY", "BTC"];
const signals = [
  ["US_STOCK", "NVDA", "英伟达", 146.92],
  ["US_STOCK", "MSFT", "微软", 425.6],
  ["A_SHARE", "510300.SH", "沪深 300", 4.53],
].map(([market, symbol, symbol_name, entry_price], i) => ({
  market,
  symbol,
  symbol_name,
  entry_price,
  signal_date: "2026-12-24",
  direction: "LONG",
  approved: true,
  stop_price: entry_price * 0.94,
  suggested_qty: market === "A_SHARE" ? 100 : 20,
  conviction_tier: "HIGH",
  conviction_score: 92 - i * 3,
  strategy: "TREND_BREAKOUT",
  reason: "界面测试用模拟信号",
  confirmed_at: checked,
  suggested_leverage: market === "A_SHARE" ? 1 : 2,
  risk_budget_pct: 0.5,
}));
const snapshot = {
  global: {
    accounts: [],
    okx_status: "CONNECTED_DEMO",
    okx_demo_connected: true,
    okx_demo_total_eq_usd: 128460.25,
    okx_demo_avail_usd: 90200,
    okx_demo_margin_used_usd: 37616,
    okx_demo_unrealized_pnl_usd: 644.25,
    okx_positions: [{ inst_id: "BTC-USDT-SWAP", direction: "LONG", quantity: 10, avg_price: 90400, leverage: 2 }],
  },
  okx_config: { configured: true, simulated: true },
  okx_auto: { enabled: false },
  last_reconcile: {
    status: "MATCHED",
    checked_at: checked,
    discrepancies: [],
    coverage: [{ inst_id: "BTC-USDT-SWAP", direction: "LONG", contracts: 10, protected: 10, verified: true }],
  },
  execution_permission: {
    reconcile_status: "MATCHED",
    reconcile_checked_at: checked,
    okx_execution_allowed: true,
    local_ledger_allowed: true,
    blocking_reasons: [],
    local_blocking_reasons: [],
  },
  portfolio_risk: {
    current_open_risk_pct: 2.7,
    available_risk_pct: 3.8,
    reserved_total_risk_pct: 4.2,
    max_portfolio_risk_pct: 8,
    current_drawdown_pct: 2.18,
    dd_tier: "NORMAL",
  },
  has_scan: true,
  scanned_at: checked,
  entry_signals: signals,
  position_monitors: [],
  alerts: [],
  webhooks: { enabled: false, scan_interval_minutes: 30 },
  operations: {
    monitor: { checked_at: checked, state: "MATCHED" },
    scan: { state: "OK", gaps: 0 },
    notifications: false,
  },
  runtime_meta: { rule_version: "v3.2-okx-rolling", deployment_commit: "sample", config_hash: "sample" },
  regimes: Object.fromEntries(
    markets.map((market, i) => [
      market,
      {
        market,
        as_of: "2026-12-24",
        benchmark: ["000300.SH", "SPY", "XAU/USDT", "BTC/USDT"][i],
        benchmark_close: [4117.64, 601.08, 2641.08, 96842][i],
        daily_ma60: [4000, 590.18, 2760, 88000][i],
        direction_state: i === 2 ? "SHORT_ONLY" : "LONG_ONLY",
      },
    ]),
  ),
  scan_coverage: {
    markets: Object.fromEntries(
      markets.map((market, i) => [
        market,
        {
          market,
          expected_close_date: "2026-12-24",
          last_successful_close_date: "2026-12-24",
          unfinished_jobs: [],
          latest_job: {
            job_id: "scan-" + market,
            status: "COMPLETED",
            trigger_type: "SCHEDULED",
            universe_known: true,
            universe_count: [520, 32, 8, 1][i],
            classified_total: [520, 32, 8, 1][i],
            is_complete_coverage: true,
            target_close_date: "2026-12-24",
            status_counts: {},
          },
        },
      ]),
    ),
  },
};
const usJob = snapshot.scan_coverage.markets.US_STOCK.latest_job;
const previousJob = {
  ...usJob,
  job_id: "previous-US",
  target_close_date: "2026-12-23",
  status: "DEGRADED",
  is_complete_coverage: false,
  universe_count: 25,
  classified_total: 25,
  end_reason: "CONTRACT_CLOCK_UNALIGNED:NON_TRADING_DAY_DIVERGENCE_XNYS_VS_24X7_SWAP",
};
const playbook = {
  must_exit: [],
  move_to_breakeven: [],
  pyramid_addons: [],
  top_new_candidates: signals.slice(0, 3).map((s, i) => ({
    ...s,
    rank_index: i + 1,
    name: s.symbol_name,
    industry: ["半导体", "软件", "指数基金"][i],
    planned_entry_price: s.entry_price,
    initial_stop_price: s.stop_price,
    max_chase_open_price: s.entry_price * 1.02,
    is_manual_broker_market: i === 2,
    lot_unit_label: i === 2 ? "100股整手" : "张",
    suggested_lot_qty: s.suggested_qty,
    estimated_notional_ccy: s.entry_price * s.suggested_qty,
    currency: i === 2 ? "CNY" : "USD",
  })),
  counts: { must_exit: 0, move_to_breakeven: 0, pyramid_addons: 0, top_new_candidates: 3 },
};
function chart(market, symbol) {
  const price = signals.find((s) => s.symbol === symbol)?.entry_price ?? 100;
  const move = (i) => i / 900 + 0.024 * Math.sin(i / 7) + 0.011 * Math.cos(i * 1.9) + 0.008 * Math.cos(i / 2);
  const candles = Array.from({ length: 165 }, (_, i) => {
    const close = price * (1 + (market === "COMMODITY" ? -1 : 1) * (move(i) - move(164)));
    return {
      time: new Date(Date.UTC(2026, 11, 24 - 164 + i)).toISOString().slice(0, 10),
      open: close * (1 + 0.012 * Math.sin(i)),
      high: close * 1.016,
      low: close * 0.984,
      close,
      volume: 120200 + Math.round(22000 * Math.cos(i / 5) + 70000 * Math.sin(i)),
    };
  });
  const mean = (i, n) =>
    i < n - 1 ? null : candles.slice(i + 1 - n, i + 1).reduce((sum, c) => sum + c.close / n, 0);
  return {
    market,
    symbol,
    candles,
    timeframe: "1D",
    last_bar_time: "2026-12-24",
    direction_state: market === "COMMODITY" ? "SHORT_ONLY" : "LONG_ONLY",
    indicators: candles.map(({ time }, i) => ({ time, ma20: mean(i, 30), ma60: mean(i, 60) })),
    markers: [],
    price_lines: [],
  };
}
const research = {
  start: "2026-07-14",
  end: "2026-12-24",
  exit_mode: "MA20_TRAILING",
  rule_version: "v3.2-okx-rolling",
  global_summary: {
    max_single_leg_leverage: 0.78,
    max_effective_leverage: 1.4,
    total_return_pct: 18.94,
    max_drawdown_pct: 5.12,
    trade_count: 26,
    win_rate_pct: 54.2,
  },
  experiment_record: { run_id: "sample-1224" },
  inputs: { venue: "demo", series: {} },
  global_equity_curve: chart("US_STOCK", "NVDA").candles.map((c) => ({
    time: c.time,
    total_wealth: c.close * 8000,
    active_equity: c.close * 7700,
    gross_leverage: c.close / 118,
    net_leverage: c.close / 230,
  })),
  market_summaries: [],
  reviews: [],
  variant_comparison: [],
};
const base = "http://terminal.test";
export const paperOrders = [
  {
    inst_id: "BTC-USDT-SWAP",
    symbol: "BTC/USDT",
    cl_ord_id: "sampleBTC2026122401",
    direction: "LONG",
    state: "FILLED",
    requested_sz: 10,
    filled_sz: 10,
    avg_fill_price: 90400,
    fee_paid: 4.52,
    simulated: 1,
    updated_at: "2026-12-24T02:00:02Z",
    created_at: "2026-12-24T02:00:00Z",
  },
  {
    inst_id: "XAU-USDT-SWAP",
    symbol: "XAU/USDT",
    cl_ord_id: "sampleXAU2026122301",
    direction: "SHORT",
    state: "CANCELED",
    requested_sz: 2,
    filled_sz: 0,
    avg_fill_price: null,
    fee_paid: 0,
    simulated: 1,
    updated_at: "2026-12-23T07:31:00Z",
    created_at: "2026-12-23T07:30:00Z",
  },
];
const paperRecords = [
  {
    venue: "OKX",
    event_key: "okx-stop",
    symbol: "BTC-USDT-SWAP",
    action: "AUTO_MOVE_BREAKEVEN",
    status: "UPDATED",
    created_at: "2026-12-25T00:16:28Z",
    reason: "保本止损已更新",
    detail: {},
  },
  {
    venue: "AS01",
    event_key: "etf",
    symbol: "510300.SH",
    action: "buy",
    status: "filled",
    created_at: "2026-12-24T02:34:16Z",
    reason: "",
    detail: { order: { qty: 1000, price: 4.49 } },
  },
  {
    venue: "OKX",
    event_key: "okx-buy",
    symbol: "BTC-USDT-SWAP",
    action: "AUTO_ENTRY_OCO",
    status: "FILLED",
    created_at: "2026-12-24T02:00:02Z",
    reason: "",
    detail: { size: 10, cl_ord_id: paperOrders[0].cl_ord_id },
  },
];
export const manualDesk = {
  operator: true,
  configured: true,
  blocked: false,
  account: "演示账户",
  server_time: Date.now()/1000,
  monitor_required: true, monitor_fresh: true, monitor: {at: Date.now()/1000,status:"MATCHED"},
  lock: {active:false}, blockers:[], events:[],
  reconcile: {status:"MATCHED",checked_at:checked,discrepancies:[]},
  limits: {max_notional_usdt:200,max_loss_usdt:12,max_total_usdt:250,max_daily_entries:3,max_daily_drawdown_pct:3},
  signals: signals
    .slice(0, 2)
    .map((s, i) => ({ ...s, signal_deadline: Date.now()/1000+3600, attempt_id: "demo-" + i, reason: "仅供界面测试的模拟数据" })),
  positions: [],
  orders: [],
  closures: [],
  confirmations: [],
};

export { base, snapshot, playbook, chart, research, previousJob };

export async function interceptTerminal(page, errors, unavailable = () => false) {
  await page.route("**/*", (route) => {
    const req = route.request();
    const { origin, pathname, searchParams } = new URL(req.url());
    if (origin !== base || req.method() !== "GET" || searchParams.get("refresh_okx") === "true") {
      errors.push(req.method() + " " + req.url());
      return route.abort();
    }
    if (pathname === "/" || pathname.startsWith("/assets/") || pathname === "/yc.svg") {
      return route.fulfill({
        path: fileURLToPath(new URL("../dist" + (pathname === "/" ? "/index.html" : pathname), import.meta.url)),
      });
    }
    if (pathname.startsWith("/api/chart/")) {
      const [market, symbol] = pathname.slice("/api/chart/".length).split("/");
      return route.fulfill({ json: chart(market, decodeURIComponent(symbol)) });
    }
    if (pathname === "/api/snapshot" && unavailable())
      return route.fulfill({ status: 503, json: { detail: "模拟失联" } });
    const fixtures = {
      "/api/snapshot": snapshot,
      "/api/manual-live": {...manualDesk,server_time:Date.now()/1000,monitor:{...manualDesk.monitor,at:Date.now()/1000}},
      "/api/credit-paper/automation": {
        enabled: true,
        has_more: false,
        records: paperRecords.filter(
          (row) =>
            (!searchParams.get("venue") || searchParams.get("venue") === row.venue) &&
            row.symbol.includes(searchParams.get("q") ?? ""),
        ),
      },
      "/api/playbook/today": playbook,
      "/api/research/latest": research,
      "/api/positions": [],
      "/api/oms/orders": [],
      "/api/ops/backup-status": {
        encryption_configured: true,
        encrypted_file_present: true,
        checksum_ok: true,
        fresh: true,
        last_job_status: "COMPLETED",
      },
      "/api/scan/jobs": { jobs: searchParams.get("market") === "US_STOCK" ? [usJob, previousJob] : [] },
      "/api/scan/jobs/scan-US_STOCK": usJob,
      "/api/scan/jobs/previous-US": previousJob,
      "/api/config/audit":{changes:[],config_hash:"sample-config"},
      "/api/system-logic": {
        philosophy: { core_motto: "演示数据", constitution: [] },
        addon_triggers: [],
        evolution_history: [],
      },
    };
    return route.fulfill({ json: fixtures[pathname] ?? {} });
  });
}
