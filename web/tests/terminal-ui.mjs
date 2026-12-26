// Exercise the production bundle against fabricated data. No trading server is contacted.
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { mkdir, writeFile } from "node:fs/promises";
import { chromium } from "playwright-core";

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
    lot_unit_label: i === 2 ? "股" : "张",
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
  global_summary: { total_return_pct: 18.94, max_drawdown_pct: 5.12, trade_count: 26, win_rate_pct: 54.2 },
  experiment_record: { run_id: "sample-1224" },
  inputs: { venue: "demo", series: {} },
  global_equity_curve: chart("US_STOCK", "NVDA").candles.map((c) => ({
    time: c.time,
    total_wealth: c.close * 8000,
    active_equity: c.close * 7700,
  })),
  market_summaries: [],
  reviews: [],
  variant_comparison: [],
};
const base = "http://terminal.test";
const browser = await chromium.launch({ channel: "chrome" });
const directory = process.env.TERMINAL_SCREENSHOTS;
const errors = [];
let unavailable = false;
const evidence = [];
if (directory) await mkdir(directory, { recursive: true });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(7000);
  page.on("pageerror", (e) => {
    console.error(e);
    errors.push(e.message);
  });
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
    if (pathname === "/api/snapshot" && unavailable)
      return route.fulfill({ status: 503, json: { detail: "模拟失联" } });
    const fixtures = {
      "/api/snapshot": snapshot,
      "/api/playbook/today": playbook,
      "/api/credit-paper/automation": { enabled: true, records: [], has_more: false },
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
      "/api/system-logic": {
        philosophy: { core_motto: "演示数据", constitution: [] },
        addon_triggers: [],
        evolution_history: [],
      },
    };
    return route.fulfill({ json: fixtures[pathname] ?? {} });
  });
  const screenshot = async (name) => {
    if (directory) await page.screenshot({ path: directory + "/" + name + ".png", animations: "disabled" });
  };
  const ready = {
    workbench: ".market-board",
    signals: ".price-canvas canvas",
    positions: "[aria-label='持仓与委托总览']",
    risk: "h1",
    research: ".equity-canvas canvas",
    settings: "[aria-label='持久配置分区']",
  };
  for (const [name, selector] of Object.entries(ready)) {
    await page.goto(base + "/?page=" + name);
    await page.locator(selector).first().waitFor();
    if (name === "risk") await page.getByText("当前限制与处理方法", { exact: false }).first().waitFor();
    if (name === "workbench") await page.getByText("策略候选", { exact: true }).waitFor();
    for (const width of [1440, 1024, 768, 390, 320]) {
      await page.setViewportSize({ width, height: width > 760 ? 900 : 844 });
      await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(() => r()))));
      const result = await page.evaluate(() => ({
        background: getComputedStyle(document.body).backgroundColor,
        overflow: document.documentElement.scrollWidth - innerWidth,
        nav: document.querySelectorAll(".primary-nav button").length,
      }));
      if (result.overflow > 0) errors.push({ name, width, overflow: result.overflow });
      assert.equal(result.background, "rgb(255, 255, 255)");
      assert.equal(result.nav, width > 760 ? 6 : 5);
      if (name === "signals" || name === "research") {
        const plot = page.locator(name === "signals" ? ".price-canvas" : ".equity-canvas").first();
        const bounds = await plot.boundingBox();
        assert(bounds && bounds.width > 200 && bounds.height > 180);
        const widthDifference = await plot.evaluate((el) =>
          Math.abs(el.clientWidth - el.firstElementChild.clientWidth),
        );
        assert(widthDifference < 3, "Chart must fit the panel after a viewport change");
        if (name === "signals" && width === 390)
          assert(bounds.y < 680, "Show part of the chart on the first screen");
      }
      evidence.push({
        page: name,
        width,
        height: page.viewportSize().height,
        ...result,
        file: name + "-" + width + ".png",
      });
      await screenshot(name + "-" + width);
    }
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(base);
  await page.getByRole("button", { name: "扫描进度", exact: true }).click();
  await page.getByText("520 / 520", { exact: true }).first().waitFor();
  await page.getByRole("button", { name: "行情概览", exact: true }).click();
  await page.getByRole("button", { name: "美股合约候选信号" }).click();
  await page.getByText("信号复核 · NVDA").waitFor();
  await page.getByRole("button", { name: "近 30 根" }).click();
  await page.getByText("切换标的与图表设置", { exact: true }).click();
  const overlay = page.getByRole("checkbox", { name: "均线 30/60" });
  const canvas = await page.locator(".price-canvas canvas").first().elementHandle();
  await overlay.uncheck();
  assert(await canvas.evaluate((el) => el.isConnected), "Toggling an overlay must preserve chart zoom");
  await overlay.check();
  await page.getByRole("group", { name: "快速切换候选标的" }).getByText("MSFT").click();
  await page.getByText("信号复核 · MSFT").waitFor();
  await page.getByLabel("MSFT 价格走势与成交量").waitFor();
  assert.equal(await page.getByLabel("选择标的代码").inputValue(), "MSFT");
  const search = page.getByRole("searchbox", { name: "筛选候选列表" });
  await search.fill("英伟达");
  const list = page.getByRole("region", { name: "候选与被拒信号列表" });
  assert.equal(await list.locator(".signal-name").count(), 1);
  assert.equal(await list.locator(".signal-name").textContent(), "NVDA");
  await search.fill("不存在的标的");
  await list.getByText("列表中没有匹配的标的", { exact: false }).waitFor();
  await search.fill("nvda");
  await list.locator(".signal-name").press("Enter");
  await page.getByText("信号复核 · NVDA").waitFor();
  await page.getByLabel("NVDA 价格走势与成交量").waitFor();

  // A historical task may have a different denominator or an incomplete clock, even at 100% classification.
  await page.goto(base);
  await page.getByRole("button", { name: "美股合约扫描任务" }).click();
  const batch = page.getByRole("region", { name: "扫描任务批次详情" });
  // The history table can include the current job before the initial paint.
  const currentCoverage = batch.locator(".queue-list strong.mono");
  await currentCoverage.filter({ hasText: /^32 \/ 32$/ }).waitFor();
  await batch.getByText("历史与未完结批次记录", { exact: false }).click();
  await batch.getByRole("button", { name: "previous-US", exact: true }).click();
  await batch.getByText("美股休市日与全天交易的永续合约交易日不一致", { exact: false }).waitFor();
  await currentCoverage.filter({ hasText: /^25 \/ 25$/ }).waitFor();
  assert.equal(await batch.getByText("尚有 0 个", { exact: false }).count(), 0);
  await batch.getByText("查看原始原因", { exact: true }).click();
  await batch.getByText(previousJob.end_reason, { exact: true }).waitFor();

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(base + "/?page=positions");
  const trigger = page.getByRole("button", { name: "本地账本录单" });
  await page.getByText("手工下单与本地录单", { exact: true }).click();
  await trigger.click();
  const drawer = page.getByRole("dialog", { name: "统一下单与风控预检" });
  await drawer.locator("[tabindex='-1']:focus").waitFor();
  assert.equal(await drawer.getByLabel("内部标的").inputValue(), "600519.SH");
  assert(await drawer.getByRole("button", { name: "仅写本地账本", exact: true }).isDisabled());
  assert(await page.evaluate(() => document.body.style.overflow === "hidden"));
  await page.keyboard.press("Shift+Tab");
  assert(
    await drawer
      .getByRole("button", { name: "取消", exact: true })
      .evaluate((el) => el === document.activeElement),
  );
  await page.keyboard.press("Tab");
  assert(
    await drawer.getByRole("button", { name: "关闭下单抽屉" }).evaluate((el) => el === document.activeElement),
  );
  await page.keyboard.press("Escape");
  await drawer.waitFor({ state: "detached" });
  await page.waitForFunction(() => document.activeElement?.textContent.includes("本地账本录单"));
  assert(await page.evaluate(() => document.body.style.overflow !== "hidden"));
  await page.goto(base + "/?page=settings");
  for (const label of ["账户连接", "自动交易", "变更记录", "通知与扫描"]) {
    const button = page.getByRole("button", { name: label, exact: true });
    await button.click();
    assert.equal(await button.getAttribute("aria-pressed"), "true");
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  }
  unavailable = true;
  await page.goto(base);
  await page.getByRole("heading", { name: /首次获取只读状态快照失败/ }).waitFor();
  assert.equal(await page.locator(".daily-metrics").count(), 0);
  await screenshot("unavailable-390");
  unavailable = false;
  snapshot.worker_health = {
    present: true,
    healthy: false,
    health_grade: "DEGRADED",
    health_reason: "JOB_DEGRADED:live_scan; SCAN_COVERAGE_GAPS:US_STOCK:2026-12-23:" + previousJob.end_reason,
    scan_gap_markets: ["US_STOCK:2026-12-23:" + previousJob.end_reason],
    axes: {
      process_running: true,
      scan_jobs_healthy: false,
      protection_effective: true,
      external_alert_delivered: "DISABLED",
    },
    axis_sources: { scan_jobs_healthy: "worker_job_runs" },
  };
  await page.getByRole("button", { name: "重试只读快照" }).click();
  await page.locator(".daily-metrics").waitFor();
  await page
    .getByText(/扫描不完整 · 美股合约 · 2026-12-23 · 收盘时间未对齐/)
    .first()
    .waitFor();
  await screenshot("worker-390");
  await page.getByRole("button", { name: "查看运行详情" }).first().click();
  await page.getByText("后台健康检查", { exact: true }).waitFor();
  await page.getByText("查看原始状态与核查依据").click();
  await page.getByText(snapshot.worker_health.health_reason, { exact: false }).waitFor();
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  assert.deepEqual(errors, []);
  if (directory)
    await writeFile(
      directory + "/browser_results.json",
      JSON.stringify(
        {
          synthetic: true,
          browser: browser.version(),
          evidence,
          errors,
          scenarios: [
            "市场与候选联动",
            "历史批次覆盖",
            "表单校验与键盘操作",
            "首次加载失败与恢复",
            "后台扫描缺口",
            "设置分区",
          ],
        },
        null,
        2,
      ) + "\n",
    );
  console.log(
    "White terminal: 6 pages × 5 widths, chart linkage, keyboard, settings and read-only requests passed",
  );
} finally {
  await browser.close();
}
