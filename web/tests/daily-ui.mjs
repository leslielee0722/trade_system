// Run after npm run build. Chrome only reads the local bundle and mocked responses.
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const browser = await chromium.launch({ channel: "chrome" });
try {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  page.setDefaultTimeout(8000);
  const errors = [];
  const writes = [];
  let corruptBackup = false;
  page.on("pageerror", error => { errors.push(error.message); console.error(error.message); });
  const snapshot = {
    global: { accounts: [], okx_status: "DISCONNECTED" },
    okx_config: { simulated: true, configured: false },
    okx_auto: { enabled: false }, webhooks: { enabled: false }, operations: {},
    scan_coverage: { markets: {} }, has_scan: true, entry_signals: [],
    position_monitors: [], alerts: [], data_gaps: [], portfolio_risk: {},
    runtime_meta: { rule_version: "v3.2-okx-rolling" },
  };
  let tasks = {
    must_exit: [], pyramid_addons: [], move_to_breakeven: [], top_new_candidates: [],
    counts: { must_exit: 0, pyramid_addons: 0, move_to_breakeven: 0, top_new_candidates: 0 },
  };
  let failTasks = false;
  let lost = false;
  await page.route("**/*", route => {
    const req = route.request();
    const { pathname, origin } = new URL(req.url());
    if (origin !== "http://dashboard.test") return route.abort();
    if (pathname === "/" || pathname === "/yc.svg" || pathname.startsWith("/assets/")) {
      const asset = pathname === "/" ? "/index.html" : pathname;
      return route.fulfill({ path: fileURLToPath(new URL("../dist" + asset, import.meta.url)) });
    }
    if (req.method() !== "GET") writes.push([req.method(), pathname]);
    if (pathname === "/api/credit-paper/automation") return route.fulfill({ json: {
      enabled: false, records: [], has_more: false,
    } });
    if (pathname === "/api/ops/backup-status") return route.fulfill({ json: {
      encryption_configured: true, last_job_status: corruptBackup ? "COMPLETED" : "FAILED",
      checksum_ok: !corruptBackup,
      encrypted_file_present: true, fresh: true,
    } });
    if (pathname === "/api/credit-paper") return route.fulfill({ json: {
      initialized: true, revision: ":0", trade_date: "", positions: [], orders: [],
      net_assets: 200000, available_cash: 200000, total_pnl: 0, financing_debt: 0,
      short_market_value: 0, interest_accrued: 0, margin_available: 200000, maintenance_ratio: null,
    } });
    if (pathname === "/api/snapshot") return route.fulfill({ status: lost ? 503 : 200, json: snapshot });
    if (pathname === "/api/playbook/today") return route.fulfill({ status: failTasks ? 503 : 200, json: tasks });
    if (pathname.startsWith("/api/chart/")) {
      const [, , , market, symbol] = pathname.split("/");
      return route.fulfill({ json: { market, symbol: decodeURIComponent(symbol), candles: [] } });
    }
    if (pathname === "/api/research/latest") return route.fulfill({ status: 404, json: {} });
    return route.fulfill({ json: {} });
  });

  const nav = page.getByRole("navigation");
  const tab = name => nav.getByRole("button", { name, exact: true }).click();
  const visible = text => page.getByText(text, { exact: false }).first().waitFor();
  const home = () => page.goto("http://dashboard.test/");
  await home();
  await visible("暂无待办或新候选");
  assert.equal(await nav.getByRole("button").count(), 5);
  for (const [width, height] of [[320, 720], [390, 844], [1440, 900]]) {
    await page.setViewportSize({ width, height });
    const y = await page.locator(".market-summary").evaluate(el => el.getBoundingClientRect().top);
    console.log(width, "market summary y", Math.round(y));
    assert(await page.evaluate(() => document.body.scrollWidth <= innerWidth));
    if (width >= 390) assert(y < height - 60);
    assert(await nav.evaluate(el => {
      const bounds = el.getBoundingClientRect();
      return document.elementFromPoint(bounds.x + 20, bounds.y + 20)?.closest("nav") === el;
    }));

  }
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByText("核查扫描", { exact: true }).click();
  await page.getByRole("heading", { name: "信号与图表" }).waitFor();
  await page.goBack();
  await visible("暂无待办或新候选");
  failTasks = true;
  await page.reload();
  await visible("待办数量未知");
  assert.equal(await page.getByText("暂无待办或新候选").count(), 0);
  failTasks = false;
  const btc = { market: "BTC", symbol: "BTC/USDT", direction: "SHORT", approved: true,
    signal_date: "2026-12-23", entry_price: 100, stop_price: 105, suggested_qty: 1 };
  const stock = { ...btc, market: "A_SHARE", symbol: "510300.SH", direction: "LONG", stop_price: 95 };
  snapshot.entry_signals = [btc, stock, { ...stock, approved: false, symbol: "600519.SH" }];
  tasks.top_new_candidates = [btc, stock].map(s => ({ ...s, max_chase_open_price: 101 }));
  tasks.move_to_breakeven = [{ position_id: "demo", symbol: "BTC/USDT", recommended_stop: 99 }];
  tasks.counts.top_new_candidates = 2;
  tasks.counts.move_to_breakeven = 1;
  await page.getByText("重试读取").click();
  await visible("做空最低价");
  await visible("做多最高价");
  page.once("dialog", dialog => dialog.accept());
  await page.getByText("仅记本地止损").click();
  await visible("未修改交易所保护单");
  assert.deepEqual(writes, [["PATCH", "/api/positions/demo/stop"]]);
  await page.reload();
  await tab("信号与图表");
  const filter = page.getByRole("group", { name: "市场筛选" });
  await visible("信号复核 · BTC/USDT");
  await filter.getByRole("button", { name: "A 股", exact: true }).click();
  await visible("信号复核 · 510300.SH");
  assert.equal(await page.getByLabel("选择图表市场").inputValue(), "A_SHARE");
  assert.equal(await page.getByLabel("选择标的代码").inputValue(), "510300.SH");
  assert.equal(await page.getByText("包含被拒信号").locator("input").isChecked(), false);
  assert.equal(await page.getByText("600519.SH").filter({ visible: true }).count(), 0);
  await filter.getByRole("button", { name: "大宗商品合约", exact: true }).click();
  await visible("暂无选中的候选");
  assert.equal(await page.getByText("预检与下单", { exact: true }).count(), 0);
  await tab("持仓与订单");
  await visible("持仓与保护");
  await page.locator(".credit-paper summary").click();
  await page.locator(".credit-paper").getByText("510300.SH", {exact: false}).click();
  assert.equal(await page.getByLabel("模拟证券代码").inputValue(), "510300");
  assert.equal(await page.getByLabel("模拟交易方向").inputValue(), "buy");
  assert.equal(await page.locator(".credit-paper").getByText("600519.SH", {exact:false}).count(), 0);
  page.once("dialog", dialog => dialog.dismiss());
  await page.getByRole("button", {name:"按快照价模拟"}).click();
  assert.equal(writes.length, 1);
  assert(await page.evaluate(() => document.body.scrollWidth <= innerWidth));
  await page.goBack();
  await visible("暂无选中的候选");
  assert.equal(await page.getByLabel("选择图表市场").inputValue(), "COMMODITY");
  await tab("风控与对账");
  await visible("当前限制与处理方法");
  await tab("更多");
  await page.getByText("设置", { exact: true }).click();
  await visible("通知与扫描");
  await visible("最近一次定时备份失败");
  corruptBackup = true;
  await tab("风控与对账");
  await visible("当前限制与处理方法");
  await tab("更多");
  await page.getByText("设置", { exact: true }).click();
  await visible("备份文件校验失败");
  await tab("更多");
  await page.getByText("回测与研究", { exact: true }).click();
  await visible("回测参数");
  await tab("今日概览");
  await visible("仅记本地止损");
  snapshot.global = {
    accounts: [], okx_status: "CONNECTED_DEMO",
    okx_demo_total_eq_usd: 10000, okx_demo_unrealized_pnl_usd: -60,
    okx_positions: [{ inst_id: "BTC-USDT-SWAP", direction: "LONG", quantity: 10, avg_price: 100 }],
  };
  snapshot.okx_config.configured = true;
  snapshot.last_reconcile = {
    checked_at: new Date().toISOString(), status: "MISMATCH", discrepancies: [],
    coverage: [{ inst_id: "BTC-USDT-SWAP", direction: "LONG", contracts: 10, protected: 8, verified: false }],
  };
  await page.reload();
  await visible("止损保护缺 2 张");
  await page.getByText("核查保护缺口", { exact: true }).click();
  await visible("缺 2 张");
  await tab("持仓与订单");
  await visible("有效止损保护覆盖");
  await tab("今日概览");
  await visible("仅记本地止损");
  lost = true;
  await page.getByText("更新状态", { exact: true }).click();
  await visible("快照失联");
  assert.equal(await page.locator(".daily-metrics").count(), 0);
  assert.equal(await page.getByText("仅记本地止损").count(), 0);
  assert.equal(writes.length, 1);
  assert.deepEqual(errors, []);
  console.log("Dashboard checks passed");
} finally {
  await browser.close();
}
