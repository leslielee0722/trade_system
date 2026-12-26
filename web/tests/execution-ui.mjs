// Local compiled bundle only. The feed contains synthetic records, including a legacy cycle result.
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const browser = await chromium.launch({ channel: "chrome" });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(6000);
  const errors = [], writes = [];
  page.on("pageerror", e => errors.push(e.message));
  const signal = { market: "US_STOCK", symbol: "CYPH", direction: "LONG", approved: true,
    signal_date: "2026-12-24", entry_price: 13.6, stop_price: 12.05, suggested_qty: 10,
    conviction_tier: "HIGH", conviction_score: 88, strategy: "突破做多", reason: "突破前期高点" };
  const order = { cl_ord_id: "demo-test-client-185", inst_id: "BTC-USDT-SWAP", symbol: "BTC/USDT",
    direction: "LONG", requested_sz: 5, filled_sz: 2, avg_fill_price: 93800, simulated: 1,
    state: "PARTIALLY_FILLED_CANCELED", updated_at: "2026-12-25T03:48:00Z" };
  const markets = {};
  for (const [key, count] of Object.entries({ A_SHARE: 2789, US_STOCK: 69, COMMODITY: 7, BTC: 1 })) {
    markets[key] = { expected_close_date: "2026-12-25", last_successful_close_date: "2026-12-25",
      latest_job: { job_id: key + "-job", target_close_date: "2026-12-25", status: "COMPLETED",
        universe_known: true, universe_count: count, classified_total: count, is_complete_coverage: true } };
  }
  const snapshot = {
    global: { accounts: [], okx_status: "CONNECTED_DEMO", okx_demo_total_eq_usd: 25293.89,
      okx_demo_unrealized_pnl_usd: -38.2, okx_positions: [{ inst_id: "BTC-USDT-SWAP", direction: "LONG",
        quantity: 2, avg_price: 93800 }] },
    okx_config: { simulated: true, configured: true }, okx_auto: { enabled: true },
    last_reconcile: { checked_at: new Date().toISOString(), status: "MATCHED", discrepancies: [],
      coverage: [{ inst_id: "BTC-USDT-SWAP", direction: "LONG", contracts: 2, protected: 2, verified: true }] },
    execution_permission: { okx_execution_allowed: true, reconcile_status: "MATCHED" },
    webhooks: { enabled: false }, operations: {}, scan_coverage: { markets }, has_scan: true,
    entry_signals: [signal], position_monitors: [], alerts: [], data_gaps: [], oms_orders: [order],
    portfolio_risk: { current_drawdown_pct: 2.37, current_open_risk_pct: 1.35,
      reserved_total_risk_pct: 1.8, max_portfolio_risk_pct: 5, available_risk_pct: 3.2 },
    runtime_meta: { rule_version: "v3.2-okx-rolling" },
  };
  const tasks = { must_exit: [], pyramid_addons: [], move_to_breakeven: [],
    top_new_candidates: [{ ...signal, rank_index: 1, max_chase_open_price: 13.87, planned_entry_price: 13.6,
      initial_stop_price: 12.05, suggested_lot_qty: 10, estimated_notional_ccy: 136, lot_unit_label: "张",
      currency: "USD", industry: "科技" }],
    counts: { must_exit: 0, pyramid_addons: 0, move_to_breakeven: 0, top_new_candidates: 1 } };
  const skipped = { venue: "OKX", action: "DEMO_VENUE_UNLISTED", status: "EXECUTED_OK",
    symbol: "CYPH-USDT-SWAP", reason: "当前 OKX 模拟盘未上架该永续合约，已自动隔离跳过", detail: {} };
  const feed = { enabled: false, has_more: false, records: [
    { ...skipped, event_key: "a", created_at: "2026-12-25T08:43:28Z" },
    { ...skipped, event_key: "b", created_at: "2026-12-25T07:43:35Z", status: "skipped" },
    { venue: "AS01", event_key: "c", symbol: "510300.SH", action: "buy", status: "filled",
      created_at: "2026-12-25T01:31:10Z", reason: "", detail: { order: { qty: 100, price: 4.01 } } },
    { venue: "OKX", event_key: "d", symbol: "BTC-USDT-SWAP", action: "AUTO_ENTRY_OCO", status: "SUBMITTED",
      created_at: "2026-12-24T23:59:22Z", reason: "", detail: { size: 5, cl_ord_id: order.cl_ord_id } },
  ] };
  const previous = { ...markets.US_STOCK.latest_job, job_id: "earlier-run", status: "INTERRUPTED",
    is_complete_coverage: false, classified_total: 12, target_close_date: "2026-12-24" };
  let failFeed = false, lost = false, malformed = false, holdSnapshot = false;
  let allowPreview = false, previewOverride = {};
  let releaseSnapshot, releaseFilter;
  await page.route("**/*", async route => {
    const req = route.request();
    const { pathname, origin, searchParams } = new URL(req.url());
    if (origin !== "http://dashboard.test") return route.abort();
    if (allowPreview && req.method() === "POST" && pathname === "/api/okx/order-preview") {
      const { inst_id } = req.postDataJSON();
      return route.fulfill({ json: { inst_id, inst_type: "SWAP", environment: "demo",
        quoted_at: await page.evaluate(() => new Date().toISOString()), quote_price: 13.6,
        can_submit: true, contracts: 1, unit_label: "合约", ct_val_ccy: "CYPH", base_qty: 10,
        min_sz: 1, lot_sz: 1, added_risk_pct: 0.2, okx_added_risk_pct: 0.2,
        post_order_portfolio_risk_pct: 0.4, warnings: [], strategy_diff: [], blocking_reasons: [],
        ...previewOverride } });
    }
    if (req.method() !== "GET") { writes.push(pathname); return route.abort(); }
    if (pathname === "/" || pathname === "/yc.svg" || pathname.startsWith("/assets/")) {
      const asset = pathname === "/" ? "/index.html" : pathname;
      return route.fulfill({ path: fileURLToPath(new URL("../dist" + asset, import.meta.url)) });
    }
    if (pathname === "/api/snapshot") {
      if (holdSnapshot) await new Promise(done => { releaseSnapshot = done; });
      return route.fulfill({ status: lost ? 503 : 200, json: malformed ? { global: {} } : snapshot });
    }
    if (pathname === "/api/playbook/today") return route.fulfill({ json: tasks });
    if (pathname === "/api/credit-paper/automation") {
      const venue = searchParams.get("venue");
      const term = searchParams.get("q") ?? "";
      if (term === "CY") await new Promise(done => { releaseFilter = done; });
      const records = feed.records.filter(r => (!venue || r.venue === venue) && r.symbol.includes(term));
      return route.fulfill({ status: failFeed ? 503 : 200, json: { ...feed, records } });
    }
    if (pathname === "/api/scan/jobs") return route.fulfill({ json: { jobs: [previous] } });
    if (pathname === "/api/scan/jobs/earlier-run") return route.fulfill({ json: previous });
    if (pathname.startsWith("/api/chart/")) return route.fulfill({ json: {
      ...signal, indicators: [], markers: [], price_lines: [], timeframe: "1D", last_bar_time: signal.signal_date,
      candles: Array.from({ length: 24 }, (_, i) => {
        const open = 11 + i / 10 + Math.sin(i) / 3;
        return { time: "2026-12-" + String(i + 1).padStart(2, "0"), open,
          high: open + 0.35, low: open - 0.22, close: open + (i % 3 ? 0.22 : -0.16), volume: 200 + i * 10 };
      }),
    } });
    return route.fulfill({ json: {} });
  });
  const visible = txt => page.getByText(txt, { exact: false }).first().waitFor();
  const button = name => page.getByRole("button", {name, exact: true});
  const nav = name => page.getByRole("navigation").getByRole("button", { name, exact: true }).click();
  const checkWidths = async name => {
    for (const width of [320, 390, 768, 1024, 1440]) {
      await page.setViewportSize({ width, height: width < 768 ? 844 : 900 });
      await page.evaluate(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))));
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), name + " overflow " + width);
      assert(await page.getByRole("navigation").evaluate(nav => {
        const rect = nav.getBoundingClientRect();
        return document.elementFromPoint(rect.left + 20, rect.top + 20)?.closest("nav") === nav;
      }), name + " hidden navigation " + width);
      if (process.env.UI_CAPTURE && [390, 1440].includes(width)) {
        await page.screenshot({path: process.env.UI_CAPTURE + "/" + name + "-" + width + ".png", fullPage: false});
      }
    }
  };
  await page.goto("http://dashboard.test/");
  await visible("做多最高价");
  await visible("已跳过 × 2");
  assert.equal(await page.locator("header.top-header").count(), 1);
  assert.equal(await page.getByRole("navigation").getByRole("button").count(), 6);
  assert.equal(await page.getByText("观察池与策略详情").count(), 0);
  const activity = page.getByRole("region", { name: "模拟执行记录" });
  assert.match(await activity.innerText(), /A 股\s*关闭/);
  assert.match(await activity.innerText(), /OKX\s*开启/);
  assert.match(await activity.innerText(), /12-25 16:43:28 北京时间/);
  assert.doesNotMatch(await activity.innerText(), /EXECUTED_OK/);
  await checkWidths("overview");
  await page.setViewportSize({width:390, height:844});
  const reason = activity.getByText(/未上架/).first();
  assert(await reason.evaluate(el => el.getBoundingClientRect().bottom < innerHeight - 60));
  await button("全部记录").click();
  const rows = activity.locator("details.activity-item");
  await rows.nth(3).waitFor();
  assert.equal(await rows.count(), 4);
  assert.equal(await activity.getByText("已跳过", {exact:true}).count(), 2);
  assert.equal(await activity.getByText("已成交", {exact:true}).count(), 1);
  assert.match(await rows.nth(2).innerText(), /100 股 · 成交价 ¥4.01/);
  assert.match(await rows.nth(3).innerText(), /已成 2 \/ 5 张/);
  await checkWidths("activity");
  await rows.first().locator("summary").click();
  await visible("DEMO_VENUE_UNLISTED · EXECUTED_OK");
  await button("A 股").click();
  await rows.first().getByText("510300.SH").waitFor();
  assert.equal(await rows.count(), 1);
  await button("OKX").click();
  await rows.nth(2).waitFor();
  assert.equal(await rows.count(), 3);
  const query = page.getByLabel("搜索模拟标的");
  const pendingQuery = page.waitForRequest(req => new URL(req.url()).searchParams.get("q") === "CY");
  await query.fill("cy");
  await pendingQuery;
  await visible("正在读取执行记录");
  assert.equal(await rows.count(), 0);
  await query.fill("btc");
  await rows.first().getByText("BTC-USDT-SWAP").waitFor();
  releaseFilter();
  assert.equal(await rows.count(), 1);
  await rows.first().locator("summary").click();
  await button("查看对应委托").click();
  assert(!page.url().includes("demo-test-client"));
  await page.locator(".order-list .row-target-highlight").waitFor();
  await visible("成 2 / 委 5 / 余 3");
  await checkWidths("orders");
  await button("返回模拟执行记录").click();
  await rows.first().waitFor();
  assert.equal(await query.inputValue(), "btc");
  assert.equal(await rows.count(), 1);
  await button("清除筛选").click();
  await rows.nth(3).waitFor();
  assert.equal(await rows.count(), 4);
  await button("持仓概况").click();
  await visible("持仓与保护");
  assert.equal(await button("OKX 预览下单").isVisible(), false);
  await page.getByText("手工下单与本地录单", {exact:true}).click();
  await button("OKX 预览下单").waitFor();
  await page.getByText("手工下单与本地录单", {exact:true}).click();
  await checkWidths("positions");
  await nav("信号与图表");
  await visible("信号复核 · CYPH");
  assert.equal(await button("刷新行情并扫描").count(), 0);
  await page.locator("canvas").first().waitFor();
  await checkWidths("signals");
  feed.records[0].detail = { signal_date: signal.signal_date, direction: "LONG" };
  feed.records.push({ ...skipped, event_key: "previous", created_at: "2026-12-23T03:12:00Z",
    detail: { signal_date: "2026-12-23", direction: "SHORT" } });
  const scoped = page.waitForRequest(req => {
    const p = new URL(req.url()).searchParams;
    return p.get("market") === "US_STOCK" && p.get("venue") === "OKX" && p.get("q") === "CYPH";
  });
  await button("查看同标的模拟记录").click();
  await scoped;
  await rows.first().waitFor();
  assert.equal(await query.inputValue(), "CYPH");
  assert.equal(await rows.count(), 3);
  await button("OKX").click();
  await visible("同一信号日 · 做多");
  await visible("信号日未记录");
  await visible("其他信号日 2026-12-23 · 做空");
  await checkWidths("signal-history");
  assert(!page.url().includes("CYPH"));
  await button("返回信号与图表").click();
  await button("扫描任务").click();
  await visible("US_STOCK-job");
  await button("刷新行情并扫描").waitFor();
  assert(!await page.getByLabel("扫描时推送新预警").isChecked());
  await checkWidths("scan");
  const job = page.getByRole("region", {name: "扫描任务批次详情"});
  await job.getByText("历史与未完结批次记录", {exact:false}).click();
  await button("earlier-run").click();
  await visible("历史待核查");
  const currentCoverage = job.locator(".queue-list strong.mono");
  await currentCoverage.filter({hasText: /^12 \/ 69$/}).waitFor();
  await button("返回最新批次").click();
  await currentCoverage.filter({hasText: /^69 \/ 69$/}).waitFor();
  await page.setViewportSize({width:390,height:844});
  await nav("更多");
  await checkWidths("more");
  await page.getByText("运行状态与风险预算", {exact:true}).click();
  await visible("剩余 3.20%");
  await checkWidths("budget");
  await page.setViewportSize({width:390,height:844});
  await button("返回更多").click();
  await page.getByText("观察池与策略详情", {exact:true}).click();
  await visible("等待中的机会");
  await checkWidths("watch");
  await nav("今日概览");
  await visible("已跳过");
  assert.equal(await activity.getByText(/已跳过 ×/).count(), 0);
  feed.records[0].detail = {};
  await button("更新状态").click();
  await visible("已跳过 × 2");
  failFeed = true;
  await button("更新状态").click();
  await visible("执行记录未能读取");
  assert(!await activity.getByText("暂无自动模拟执行记录").count());
  assert(!await activity.getByText(/未上架/).count());
  failFeed = false;
  feed.records = [];
  await button("重试记录").click();
  await visible("暂无自动模拟执行记录");
  feed.records = [
    { ...skipped, action: "buy", venue: "AS01", status: "rejected", reason: "资金不足", symbol: "510300.SH", event_key: "e" },
    { ...skipped, action: "AUTO_ENTRY_OCO", status: "SUBMITTED", symbol: order.inst_id, reason: "",
      detail: { cl_ord_id: order.cl_ord_id }, event_key: "f" },
    { ...skipped, action: "buy", status: "SUBMITTING", symbol: "510300.SH", venue: "AS01", reason: "待核对", event_key: "g" },
  ];
  order.simulated = 0; // A live order with the same identifier cannot confirm a simulated fill.
  await button("更新状态").click();
  await visible("已拒单");
  await visible("提交待核对");
  assert(!await activity.getByText(/已成 2/).count());
  await button("全部记录").click();
  await visible("资金不足");
  lost = true;
  await button("更新状态").click();
  await visible("快照失联");
  assert(!await activity.count());
  await button("持仓概况").click();
  assert(!await page.locator(".credit-paper").count());
  lost = false;
  await button("重试只读快照").click();
  await visible("手工下单与本地录单");
  // Total says MATCHED, but the specific protection evidence is absent or contradicts it.
  const good = snapshot.last_reconcile.coverage[0];
  for (const coverage of [[], [{ ...good, contracts: 1 }], [{ ...good, direction: "SHORT" }],
                          [{ ...good, protected: null }], [{ ...good, protected: "2" }], [good]]) {
    // Last case uses a valid-looking row from a different account environment.
    snapshot.last_reconcile.simulated = coverage[0] !== good;
    snapshot.last_reconcile.coverage = coverage;
    await page.goto("http://dashboard.test/");
    await visible("止损保护张数待核验");
    assert.equal(await page.getByText(/保护核对一致 · 允许/).count(), 0);
    await button("核查保护缺口").click();
    await visible("保护张数待核验");
    assert.equal(await page.getByText("无缺口", { exact: true }).count(), 0);
    await nav("持仓与订单");
    await visible("保护张数待核验");
    assert.equal(await page.locator(".order-timeline").getByText(order.cl_ord_id).count(), 0);
    assert.equal(await page.getByText("无缺口", { exact: true }).count(), 0);
  }
  await checkWidths("unknown-coverage");
  snapshot.last_reconcile.simulated = true;
  snapshot.last_reconcile.coverage = [good];
  await page.goto("http://dashboard.test/");
  await visible("保护核对一致 · 允许 OKX 增仓");
  snapshot.kill_switch = { active: true, reason: "测试冻结" };
  await button("更新状态").click();
  await visible("测试冻结");
  await nav("信号与图表");
  await visible("信号复核 · CYPH");
  await visible("已限制");
  assert.equal(await page.getByText("账户级许可已通过", {exact: false}).count(), 0);
  delete snapshot.kill_switch;
  malformed = true;
  await page.goto("http://dashboard.test/");
  await visible("首次获取只读状态快照失败");
  await visible("快照数据不完整");
  assert(!await activity.count());
  malformed = false;
  await button("重试只读快照").click();
  await visible("资金不足");
  malformed = true;
  await button("更新状态").click();
  await visible("快照失联");
  assert(!await activity.count());
  malformed = false;
  await button("重试只读快照").click();
  await visible("资金不足");
  holdSnapshot = true;
  await button("更新状态").click();
  await page.getByText(/读取状态超时/).first().waitFor({timeout: 19000});
  assert(!await activity.count());
  holdSnapshot = false;
  releaseSnapshot();
  await button("重试只读快照").click();
  await visible("资金不足");
  snapshot.pending_oms = [{ ...order, simulated: 1, state: "SUBMITTED", filled_sz: 0, cl_ord_id: "older-pending" }];
  await nav("今日概览");
  await button("更新状态").click();
  await button("核查未确认委托").click();
  await page.locator(".order-list .row-target-highlight").getByText("older-pending").waitFor();
  assert.equal(await page.locator(".order-list tbody tr").count(), 1);
  await page.locator(".order-list .row-target-highlight").getByText("模拟盘", {exact:true}).waitFor();
  await visible("已隔离与当前账户环境不符的委托");
  assert.equal(await page.locator(".order-list tbody tr").filter({hasText:order.cl_ord_id}).count(),0);
  assert(!page.url().includes("older-pending"));
  // Only the mock preview is allowed. Any actual submit attempt fails this test.
  allowPreview = true;
  delete snapshot.pending_oms;
  await page.clock.install();
  await page.goto("http://dashboard.test/");
  await nav("信号与图表");
  await visible("信号复核 · CYPH");
  const submit = button("提交 OKX 模拟委托");
  const preview = async () => {
    await button("预检与下单").click();
    await visible("预检报价");
  };
  await preview();
  assert(await submit.isEnabled());
  snapshot.last_reconcile.coverage = [];
  await page.clock.fastForward(30001);
  await visible("账户增仓许可未通过");
  await visible("预检报价");
  assert(await submit.isDisabled());
  snapshot.last_reconcile.coverage = [good];
  await page.clock.fastForward(30001);
  await page.getByText(/账户增仓许可未通过/).waitFor({ state: "hidden" });
  await visible("预检报价");
  assert(await submit.isEnabled());
  await button("关闭下单抽屉").click();
  previewOverride = { blocking_reasons: ["预检返回阻断原因"] };
  await preview();
  await visible("预检返回阻断原因");
  assert(await submit.isDisabled());
  await button("关闭下单抽屉").click();
  previewOverride = { contracts: null };
  await button("预检与下单").click();
  await visible("预检数据不完整");
  assert(await submit.isDisabled());
  assert.deepEqual(errors, []);
  assert.deepEqual(writes, []);
  console.log("PASS | simulation, OMS, filters, signal dates, protection gaps, freeze, stalled/malformed reads and recovery | 5 widths | zero writes");
} finally {
  await browser.close();
}
