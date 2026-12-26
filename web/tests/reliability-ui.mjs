// These checks run against fabricated responses, never a live server. Tests do not place orders.
import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { chromium } from "playwright-core";
import { base, snapshot, research, interceptTerminal, manualDesk } from "./terminal-fixtures.mjs";

const directory = process.env.TERMINAL_SCREENSHOTS;
if (directory) await mkdir(directory, { recursive: true });
const browser = await chromium.launch({ channel: "chrome" });
const checks = [];
const errors = [];
const mark = (name) => {
  checks.push(name);
  console.log("✓", name);
};
const fresh = structuredClone(snapshot);
const now = () => new Date().toISOString();

try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: "block" });
  page.setDefaultTimeout(8000);
  page.on("pageerror", (e) => {
    errors.push(e.message);
    console.error(e.message);
  });
  const button = (name) => page.getByRole("button", { name, exact: true });
  const field = (name) => page.getByLabel(name, { exact: true });
  const go = async (id, visible) => {
    await page.goto(base + (id ? "/?page=" + id : ""));
    await page.locator(visible).first().waitFor();
  };
  const screen = async (name) => {
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), name);
    if (directory) await page.screenshot({ path: directory + "/" + name + ".png", animations: "disabled" });
  };
  const emit = async (type) => page.evaluate((type) => window.dispatchEvent(new Event(type)), type);
  const resume = async () => {
    const request = page.waitForResponse((r) => r.url().includes("/api/snapshot?refresh_okx=false"));
    await emit("online");
    await request;
    await page.evaluate(() => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))));
  };

  const config = {
    exit_mode: "MA20_TRAILING",
    enable_pyramiding: true,
    enable_correlated_us_cap: true,
    enable_us_volume_confirm: true,
    max_entry_gap_atr: 0.5,
  };
  snapshot.framework_config = config;
  let reportError = 0;
  let badChart = false;
  let quoteMode = "current";
  let allowAccountRead = false;
  let accountReads = 0;
  let malformed = false;
  let holdSnapshot = false;
  let notificationMode = "reject";
  let settingsWrites = 0;
  const previews = [];
  let gapWrites = 0;
  let pendingGet;
  await interceptTerminal(page, errors);
  await page.route(base + "/api/**", async (route) => {
    const req = route.request();
    const { pathname, origin, searchParams } = new URL(req.url());
    if (origin !== base) return route.fallback();
    if (req.method() === "GET") {
      if (pathname === "/api/snapshot") {
        if (searchParams.get("refresh_okx") === "true" && allowAccountRead) {
          accountReads++;
          return route.fulfill({ json: snapshot });
        }
        if (malformed) return route.fulfill({ json: { global: { accounts: "invalid" } } });
        if (holdSnapshot) {
          pendingGet = route;
          return;
        }
      }
      if (pathname === "/api/research/latest" && reportError) {
        return route.fulfill({ status: reportError, body: "<html>not a valid batch</html>" });
      }
      if (pathname === "/api/framework/config") return route.fulfill({ json: config });
      if (pathname.startsWith("/api/chart/") && badChart)
        return route.fulfill({ status: 502, body: "bad gateway" });
      if (pathname === "/api/okx/ticker")
        return route.fulfill({
          json: {
            inst_id: searchParams.get("inst_id"),
            last: 147.71,
            quoted_at: now(),
            environment: quoteMode === "mismatch" ? "live" : "demo",
          },
        });
      return route.fallback();
    }
    if (req.method() === "POST" && pathname === "/api/okx/order-preview") {
      const body = req.postDataJSON();
      previews.push(body);
      return route.fulfill({
        json: {
          ...body,
          quote_price: 147.71,
          quoted_at: quoteMode === "expired" ? new Date(Date.now() - 120_000).toISOString() : now(),
          environment: quoteMode === "mismatch" ? "live" : "demo",
          can_submit: true,
          contracts: 2,
          base_qty: 20,
          min_sz: 1,
          lot_sz: 1,
          ct_val_ccy: "NVDA",
          unit_label: "每张 10 股",
          blocking_reasons: [],
          warnings: [],
          strategy_diff: [],
          okx_added_risk_pct: 0.4,
          added_risk_pct: 0.35,
          post_order_portfolio_risk_pct: 3.12,
          cost_assumption_pct: 0.05,
        },
      });
    }
    if (req.method() === "PUT" && pathname === "/api/webhooks" && notificationMode !== "reject") {
      settingsWrites++;
      const body = req.postDataJSON();
      if (notificationMode === "malformed")
        return route.fulfill({
          status: 422,
          json: { detail: [{ loc: ["body", "pushplus_token"], input: body.pushplus_token }] },
        });
      if (notificationMode === "match") snapshot.webhooks = { ...body, pushplus_token: "********" };
      return route.fulfill({ json: snapshot.webhooks });
    }
    if (req.method() === "PUT" && pathname === "/api/framework/config" && notificationMode === "match") {
      gapWrites++;
      Object.assign(config, req.postDataJSON());
      return route.fulfill({ json: config });
    }
    return route.fallback();
  });

  await go("", ".market-board");
  assert.equal(
    await page.evaluate(() => performance.getEntriesByType("resource").some((r) => r.name.includes("/charts-"))),
    false,
  );
  await page.keyboard.press("Control+k");
  const finder = page.getByRole("dialog", { name: "快速查找" });
  const search = finder.getByRole("combobox");
  await search.waitFor();
  assert(await search.evaluate((el) => el === document.activeElement));
  await search.fill("不存在的项目");
  await finder.getByText(/没有匹配/).waitFor();
  await search.fill("美股");
  await screen("finder-1440");
  await search.press("ArrowDown");
  await search.press("Enter");
  await page.getByText("信号复核 · MSFT").waitFor();
  assert(!page.url().includes("MSFT"));
  await button("快速查找").click();
  await search.fill("英伟达");
  await search.press("Enter");
  await page.getByText("信号复核 · NVDA").waitFor();
  const candidates = page.getByRole("group", { name: "快速切换候选标的" });
  await candidates.getByRole("button", { name: /NVDA/ }).press("ArrowDown");
  await page.keyboard.press("Enter");
  await page.getByText("信号复核 · MSFT").waitFor();
  await field("快速筛选标的").fill("微软");
  assert.equal(await candidates.getByRole("button").count(), 1);
  await button("定位详细列表").click();
  assert.equal(await field("筛选候选列表").inputValue(), "微软");
  await field("筛选候选列表").fill("");
  for (const width of [390, 320]) {
    await page.setViewportSize({ width, height: 690 });
    await button("快速查找").click();
    await search.fill("BTC");
    await screen("finder-" + width);
    await search.press("Escape");
    await finder.waitFor({ state: "detached" });
    assert(await button("快速查找").evaluate((el) => document.activeElement === el));
  }
  await page.setViewportSize({ width: 1440, height: 900 });
  mark("快速查找、键盘选择、中文过滤、焦点归还与地址栏隐私");

  await go("", ".market-board");
  await page.getByText("仓位建议与本地登记", { exact: true }).click();
  await button("登记本地成交").click();
  const fill = page.getByRole("dialog", { name: "登记本地成交" });
  const writeFill = button("确认登记本地成交");
  const fillPrice = field("实际成交均价");
  const fillQty = field("成交整手股数");
  assert(await fillPrice.evaluate((el) => document.activeElement === el));
  assert(await writeFill.isEnabled());
  for (const shares of ["", "0", "50", "100.5", "180"]) {
    await fillQty.fill(shares);
    assert(await writeFill.isDisabled());
  }
  await fillQty.fill("200");
  await fillPrice.fill("10");
  await fill.getByText(/超出允许范围/).waitFor();
  assert(await writeFill.isDisabled());
  await fillPrice.fill("4.51");
  await fill.getByText(/902.00/).waitFor();
  await page.setViewportSize({ width: 320, height: 720 });
  await screen("local-fill-320");
  await page.keyboard.press("Escape");
  await fill.waitFor({ state: "detached" });
  await page.setViewportSize({ width: 1440, height: 900 });
  await button("全部记录").click();
  const enablePaper = button("开启所有已配置市场的自动模拟");
  const consent = page.waitForEvent("dialog");
  const clickEnable = enablePaper.click();
  const confirmPaper = await consent;
  assert.match(confirmPaper.message(), /自动模拟/);
  await confirmPaper.dismiss();
  await clickEnable;
  mark("本地成交整手、限价与金额校验，批量开启模拟须确认");

  await go("signals", ".price-canvas canvas");
  const candles = page.getByRole("slider", { name: "NVDA 价格走势与成交量" });
  await button("近 30 根").click();
  await candles.press("Home");
  assert.equal(await candles.inputValue(), "1");
  await candles.press("ArrowRight");
  assert.equal(await candles.inputValue(), "2");
  const plot = page.locator(".price-canvas canvas").first();
  const original = await plot.elementHandle();
  const zoom = button("放大图表 · NVDA · K 线与成交量");
  await zoom.click();
  const enlarged = page.getByRole("dialog", { name: "NVDA · K 线与成交量" });
  await enlarged.waitFor();
  const frames = () =>
    page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  for (const [width, height] of [
    [1440, 900],
    [390, 844],
    [844, 390],
    [320, 690],
  ]) {
    await page.setViewportSize({ width, height });
    await frames();
    const rect = await enlarged.locator(".price-canvas").boundingBox();
    assert(rect.width > width - 45 && rect.height > height * 0.43, JSON.stringify(rect));
    assert.equal(await candles.inputValue(), "2");
    if (width === 390 || width === 1440) await screen("chart-" + width);
  }
  await page.keyboard.press("Control+k");
  assert.equal(await finder.count(), 0);
  await page.keyboard.press("Escape");
  await enlarged.waitFor({ state: "detached" });
  assert(await zoom.evaluate((el) => el === document.activeElement));
  assert(await original.evaluate((el) => el.isConnected));
  await page.setViewportSize({ width: 1440, height: 900 });
  await frames();
  assert.equal(await candles.inputValue(), "2");
  await candles.press("End");
  assert.equal(await candles.inputValue(), "165");
  await button("查报价").click();
  await button("重新查价").waitFor();
  quoteMode = "mismatch";
  await button("重新查价").click();
  await page.getByText(/返回的合约、交易环境或价格异常/).waitFor();
  quoteMode = "current";
  await button("查报价").click();
  await button("重新查价").waitFor();
  badChart = true;
  await candidates.getByText("MSFT").click();
  await button("重新读取图表").waitFor();
  assert.equal(await button("重新查价").count(), 0);
  badChart = false;
  await button("重新读取图表").click();
  await page.getByLabel("MSFT 价格走势与成交量").waitFor();
  mark("K 线键盘读数、跨环境报价拒绝、切换清价与图表单独重试");

  research.market_summaries = [
    { market: "US_STOCK", total_return_pct: null, sharpe_ratio: null, max_drawdown_pct: 0 },
  ];
  research.stress_tests = [
    { scenario: "压力样例", multiplier: 2, return_pct: 0, max_dd_pct: null, wear_pct: null },
  ];
  research.monte_carlo = { iterations: 0, prob_profitable_pct: null };
  research.experiments_history = [
    { run_id: "旧版缺失", total_return_pct: null, max_drawdown_pct: "" },
    { run_id: "零值批次", return_pct: "0", max_dd_pct: 0 },
  ];
  reportError = 503;
  await go("research", ".research-controls");
  await button("重新读取报告").waitFor();
  assert.equal(await page.getByText(/尚未生成研究回测批次/).count(), 0);
  reportError = 0;
  await button("重新读取报告").click();
  const wealth = page.getByRole("slider", { name: "组合净值变化" });
  await wealth.waitFor();
  for (const title of ["组合净值", "组合杠杆变化"]) {
    await button("放大图表 · " + title).click();
    await page.getByRole("dialog", { name: title }).waitFor();
    await button("还原图表 · " + title).click();
  }
  await page.locator(".equity-canvas").locator("..").getByRole("button", { name: "近 30 点" }).click();
  mark("K 线、净值与杠杆图放大，旋转屏幕后保留画布和所选数据点");
  await wealth.press("ArrowLeft");
  assert.equal(await wealth.inputValue(), String(research.global_equity_curve.length - 1));
  await field("回测起始日期").fill("2027-01-01");
  await page.getByText("起始日期不能晚于结束日期。").waitFor();
  assert(await button("按新参数重算批次").isDisabled());
  assert.equal(await page.locator("a[href*='trades.csv']").count(), 0);
  await button("还原为当前批次参数").click();
  await page.getByText(/导出最新缓存/).waitFor();
  const sampleRow = (name) => page.getByRole("row").filter({ hasText: name }).first();
  const resultText = (name, label) =>
    sampleRow(name)
      .locator('[data-label="' + label + '"]')
      .textContent();
  assert.equal(await resultText("美股合约", "累计收益"), "—");
  assert.equal(await resultText("美股合约", "最大回撤"), "0.00%");
  assert.equal(await resultText("美股合约", "夏普 / 成交"), "— · — 笔");
  await page.setViewportSize({ width: 320, height: 740 });
  await button("压力测试（成本·保证金·蒙特卡洛）").click();
  assert.equal(await resultText("压力样例", "夏普 / 磨损"), "— · —");
  assert.equal(await resultText("压力样例", "最大回撤"), "—");
  assert.equal(await resultText("压力样例", "累计收益"), "0.00%");
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.getByRole("button", { name: /稳定性与复现详情/ }).click();
  assert.equal(await resultText("旧版缺失", "收益 / 回撤"), "— / —");
  assert.equal(await resultText("零值批次", "收益 / 回撤"), "0.00% / 0.00%");
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.setViewportSize({ width: 1440, height: 900 });
  mark("不同年份的研究明细、压力测试与历史批次区分缺值和真实零值");
  reportError = 404;
  await go("research", ".research-controls");
  await page.getByText(/尚未生成研究回测批次/).waitFor();
  reportError = 0;
  mark("回测区间、净值逐点读取、旧批次导出标注与 404/503 区分");

  snapshot.position_monitors = [
    {
      position_id: "paper-1",
      market: "A_SHARE",
      symbol: "510300.SH",
      direction: "LONG",
      quantity: 100,
      initial_quantity: 100,
      avg_entry_price: 4.4,
      mark_price: 4.54,
      adds_count: 0,
      current_stop_price: 4.3,
      status_flags: [],
    },
  ];
  await go("positions", "[aria-label='A 股本地账本']");
  const localRead = page.waitForResponse((r) => r.url().includes("/api/snapshot?refresh_okx=false"));
  await button("更新状态").click();
  await localRead;
  assert.equal(accountReads, 0);
  allowAccountRead = true;
  const accountRead = page.waitForResponse((r) => r.url().includes("/api/snapshot?refresh_okx=true"));
  await button("同步 OKX 持仓").click();
  await accountRead;
  allowAccountRead = false;
  assert.equal(accountReads, 1);
  const exit = button("记平仓");
  const closeDialog = page.getByRole("dialog", { name: "登记本地平仓" });
  await exit.click();
  await page.keyboard.press("Control+k");
  assert.equal(await finder.count(), 0);
  await field("平仓成交价").fill("4.52");
  const fraction = page.getByLabel(/平仓比例/);
  const close = button("确认登记本地平仓");
  for (const invalid of ["", "0", "-0.2", "1.01"]) {
    await fraction.fill(invalid);
    assert(await close.isDisabled(), invalid);
  }
  await fraction.fill("0.5");
  await closeDialog.getByText(/部分平仓.*50.00%/).waitFor();
  assert(await close.isEnabled());
  await page.setViewportSize({ width: 320, height: 650 });
  await screen("local-close-320");
  snapshot.position_monitors[0].quantity = 80;
  await resume();
  await closeDialog.waitFor({ state: "detached" });
  await exit.click();
  await emit("offline");
  await closeDialog.waitFor({ state: "detached" });
  assert.equal(await page.locator(".credit-paper").count(), 0);
  assert.equal(await button("快速查找").count(), 0);
  await resume();
  await exit.waitFor();
  assert.equal(await closeDialog.count(), 0);
  await page.setViewportSize({ width: 1440, height: 900 });
  mark("本地平仓比例与价格保护、持仓变化和离线时关闭旧表单");

  snapshot.last_reconcile.coverage = [];
  await go("positions", "[aria-label='持仓与委托总览']");
  await page
    .getByText(/保护张数待核验/)
    .first()
    .waitFor();
  assert.equal(await page.getByText("10 / 10 张", { exact: true }).count(), 0);
  await button("风控与对账").click();
  await page
    .getByText(/保护张数待核验/)
    .first()
    .waitFor();
  assert.equal(await page.getByText(/当前无账户级阻断项/).count(), 0);
  snapshot.last_reconcile.coverage = structuredClone(fresh.last_reconcile.coverage);
  snapshot.global.okx_positions[0].quantity = 12;
  await resume();
  await page.getByText("持仓数量已变化", { exact: true }).waitFor();
  await screen("unverified-1440");
  snapshot.global.okx_positions[0].quantity = 10;
  snapshot.last_reconcile.discrepancies = [{ symbol: "BTC/USDT", type: "MISMATCH", detail: "测试差异" }];
  await go("", " .market-board");
  assert.equal(await page.getByText(/允许 OKX 增仓/).count(), 0);
  snapshot.last_reconcile.discrepancies = [];
  mark("缺少止损记录、仓位张数不符和对账摘要冲突不会显示已核实");

  await go("signals", ".price-canvas canvas");
  await button("预检与下单").click();
  const drawer = page.getByRole("dialog", { name: "统一下单与风控预检" });
  const submit = button("提交 OKX 模拟委托");
  await drawer.locator(".order-summary").waitFor();
  assert(await submit.isEnabled());
  await drawer.getByRole("button", { name: /OKX 交易所/ }).click();
  assert(await submit.isEnabled());
  const instrument = field("OKX 永续合约代码");
  const stop = page.getByLabel("交易所条件止损价（必填）");
  await instrument.fill("OTHER-USDT-SWAP");
  assert(await submit.isDisabled());
  assert.equal(await stop.inputValue(), "");
  await instrument.fill("XNVDA-USDT-SWAP");
  await stop.fill("135.1");
  await drawer.locator(".order-summary").getByText(/XNVDA/).waitFor();
  assert.equal(previews.at(-1).inst_id, "XNVDA-USDT-SWAP");
  quoteMode = "mismatch";
  await stop.fill("135.2");
  await drawer.getByText(/实时报价未匹配/).waitFor();
  assert(await submit.isDisabled());
  quoteMode = "expired";
  await stop.fill("135.3");
  await drawer.getByText(/实时报价未匹配/).waitFor();
  assert(await submit.isDisabled());
  quoteMode = "current";
  await stop.fill("135.4");
  await drawer.locator(".order-summary").waitFor();
  snapshot.entry_signals[0].suggested_qty++;
  await resume();
  await drawer.getByText(/候选信号已更新/).waitFor();
  assert(await submit.isDisabled());
  snapshot.okx_config.simulated = false;
  await resume();
  await drawer
    .getByText(/交易环境已变化/)
    .first()
    .waitFor();
  assert(await button("确认实盘委托").isDisabled());
  snapshot.okx_config.simulated = true;
  snapshot.entry_signals[0].suggested_qty--;
  await emit("offline");
  await drawer.waitFor({ state: "detached" });
  await resume();
  await button("预检与下单").waitFor();
  assert.equal(await drawer.count(), 0);
  mark("预检合约别名、过期报价、快照变化与模拟盘实盘切换防误提交");

  const makeOrder = (id, state, filled) => ({
    inst_id: "NVDA-USDT-SWAP",
    symbol: "NVDA",
    cl_ord_id: id,
    exchange_ord_id: "exchange-" + id,
    simulated: 1,
    market: "US_STOCK",
    direction: "LONG",
    state,
    requested_sz: 10,
    filled_sz: filled,
    avg_fill_price: filled ? 142.2 : null,
    updated_at: now(),
    created_at: now(),
    fee_paid: filled ? 1.5 : null,
  });
  const swap = (ticker) => ({ ...fresh.global.okx_positions[0], inst_id: ticker + "-USDT-SWAP" });
  snapshot.global.okx_positions = [swap("XOM"), swap("XNVDA")];
  const aliasOrder = { ...makeOrder("alias", "FILLED", 10), inst_id: "XNVDA-USDT-SWAP" };
  snapshot.oms_orders = [{ ...aliasOrder, simulated: 0 }];
  await go("positions", "[aria-label='切换定位合约']");
  const choices = page.getByRole("group", { name: "切换定位合约" });
  await choices.getByRole("button", { name: "XOM 多", exact: true }).waitFor();
  await choices.getByRole("button", { name: "XNVDA 多", exact: true }).waitFor();
  snapshot.oms_orders = [aliasOrder];
  await resume();
  await choices.getByRole("button", { name: "NVDA 多", exact: true }).click();
  await page.getByText("XNVDA-USDT-SWAP · 多头", { exact: true }).first().waitFor();
  snapshot.global.okx_positions = structuredClone(fresh.global.okx_positions);
  mark("保留以 X 开头的原始代码，仅按同环境委托识别美股合约别名");
  snapshot.oms_orders = [makeOrder("order1", "FILLED", 10), makeOrder("order2", "PARTIALLY_FILLED_CANCELED", 4)];
  snapshot.pending_oms = [makeOrder("older", "PENDING_RECONCILIATION", 0)];
  await go("positions", "[aria-label='持仓与委托总览']");
  const records = page.locator("#order-records");
  const rows = records.locator("tbody tr");
  await button("未确认委托 1 笔").click();
  await rows.first().waitFor();
  assert.equal(await rows.count(), 1);
  assert.equal(await button("待确认").getAttribute("aria-pressed"),"true");
  assert.match(await rows.first().textContent(), /older/);
  await records.getByRole("button", { name:"全部",exact:true }).click();
  assert.equal(await rows.count(), 3);
  await button("待确认").click();
  await records.getByText("显示 1 / 3 笔 · 待确认优先").waitFor();
  await records.getByRole("button", { name: "有成交" }).click();
  assert.equal(await rows.count(), 2);
  await records.getByRole("button", { name: "撤单或拒单" }).click();
  assert.equal(await rows.count(), 1);
  assert.match(await rows.first().textContent(), /成 4 \/ 委 10 \/ 余 6/);
  await field("搜索委托记录").fill("order1");
  await button("清除筛选").click();
  await field("搜索委托记录").fill("exchange-order2");
  assert.equal(await rows.count(), 1);
  assert(!page.url().includes("order2"));
  await field("搜索委托记录").fill("");
  await page.setViewportSize({ width: 320, height: 780 });
  await records.locator("summary").evaluate((el) => el.scrollIntoView({ block: "start" }));
  await screen("order-filter-320");
  await page.setViewportSize({ width: 1440, height: 900 });
  snapshot.oms_orders.push(makeOrder("older", "SUBMITTED", 0), makeOrder("recent", "SUBMITTED", 0));
  snapshot.execution_permission.pending_oms_count = 3;
  await resume();
  await records.getByText(/待确认明细仅返回 2 笔/).waitFor();
  assert.equal(await rows.count(), 4);
  await button("待确认").click();
  assert.equal(await rows.count(), 2);
  await button("持仓概况").click();
  await button("未确认委托 3 笔").waitFor();
  await button("风控与对账").click();
  await page.getByText(/委托明细不完整，请更新快照/).waitFor();
  delete snapshot.execution_permission.pending_oms_count;
  delete snapshot.oms_orders;
  delete snapshot.pending_oms;
  mark("旧委托补齐、待确认置顶、成交与撤单双向查询和订单号隐私");

  snapshot.alerts = ["qa-a", "qa-b"].map((alert_id) => ({
    alert_id,
    created_at: now(),
    market: "BTC",
    symbol: "BTC/USDT",
    alert_type: "SAMPLE",
    severity: "LOW",
    title: "合成测试记录",
    message: "模拟告警",
    delivered_channels: [],
    acknowledged: 0,
    resolved: 0,
  }));
  let alertsHandled = 0;
  await page.route(base + "/api/alerts/qa-*/ack", (route) => {
    if (route.request().method() !== "POST") return route.fallback();
    alertsHandled++;
    return route.fulfill({ status: route.request().url().includes("qa-a") ? 200 : 503, json: {} });
  });
  await go("risk", "[aria-label='事件与通知']");
  await button("标记已读").click();
  await page.getByText(/共 2 条事件，1 条未确认更新/).waitFor();
  assert.equal(alertsHandled, 2);
  await page.getByText("展开紧急全平确认面板").click();
  const confirmFlatten = page.getByLabel(/确认撤销全部挂单/);
  const flatten = button("执行模拟盘紧急全平");
  assert(await flatten.isDisabled());
  await confirmFlatten.check();
  assert(await flatten.isEnabled());
  snapshot.global.okx_positions[0].quantity++;
  await resume();
  assert(await flatten.isDisabled());
  snapshot.global.okx_positions[0].quantity--;
  snapshot.alerts = [];
  page.once("dialog", (d) => d.dismiss());
  await button("立即禁止新开仓（保留已有持仓）").click();
  mark("告警部分失败提示、仓位变化撤销全平确认、取消禁止开仓");

  await go("", ".market-board");
  await button("设置").click();
  const interval = field("后台定时扫描间隔（分钟）");
  await interval.waitFor();
  assert.equal(await page.locator(".settings-dirty").count(), 0);
  const save = button("保存并回读确认");
  assert(await save.isDisabled());
  await interval.fill("4");
  assert(await save.isDisabled());
  await interval.fill("45");
  await page.locator(".settings-dirty").waitFor();
  await button("今日概览").click();
  await button("继续编辑").click();
  assert.equal(await interval.inputValue(), "45");
  page.once("dialog", (d) => d.dismiss());
  await page.goBack();
  await page.waitForURL("**/?page=settings");
  assert.equal(await interval.inputValue(), "45");
  await button("账户连接").click();
  const secret = "QA_ONLY_SAMPLE_42";
  await field("接口标识（API Key，留空不变）").fill(secret);
  assert.equal(await page.getByText(secret).count(), 0);
  await field("接口标识（API Key，留空不变）").fill("");
  await button("通知与扫描").click();
  await field("PushPlus Token").fill(secret);
  notificationMode = "malformed";
  await save.click();
  await page.getByRole("alert").filter({ hasText: "pushplus_token" }).waitFor();
  assert.equal(await page.getByText(secret).count(), 0);
  assert.equal(await field("PushPlus Token").inputValue(), secret);
  notificationMode = "mismatch";
  await save.click();
  await page.getByRole("alert").filter({ hasText: "回读确认不一致" }).waitFor();
  assert.equal(await interval.inputValue(), "45");
  notificationMode = "match";
  await save.click();
  await page.locator(".settings-dirty").waitFor({ state: "detached" });
  assert.equal(await field("PushPlus Token").inputValue(), "********");
  assert.equal(settingsWrites, 3);
  assert(
    await page.evaluate(
      (secret) =>
        ![
          JSON.stringify(sessionStorage),
          JSON.stringify(localStorage),
          location.href,
          document.body.innerText,
        ].some((v) => v.includes(secret)),
      secret,
    ),
  );
  await button("自动交易").click();
  await page.getByText("高级设置 · 策略参数与持仓限制").click();
  const gap = field("开盘跳空拒单上限 (ATR 倍数)");
  const saveGap = page.locator("details").filter({ has: gap }).getByRole("button", { name: "保存并回读确认" });
  await gap.fill("");
  assert(await saveGap.isDisabled());
  await gap.fill("0");
  page.once("dialog", (d) => d.accept());
  await saveGap.click();
  await page.locator(".settings-dirty").waitFor({ state: "detached" });
  assert.equal(gapWrites, 1);
  assert.equal(config.max_entry_gap_atr, 0);
  assert.equal(await gap.inputValue(), "0");
  page.once("dialog", (d) => d.dismiss());
  await button("执行一轮模拟盘自动交易").click();
  mark("离开确认、分区保留、敏感字段脱敏、回读失败、零值原样保存和模拟执行取消");

  // Only preview responses are fabricated here. Any actual submission is rejected by interceptTerminal.
  let ticketMode = "wrong";
  let late;
  let ticketRequests = 0;
  const previewPath = base + "/api/manual-live/preview";
  await page.route(previewPath, async (route) => {
    assert.equal(route.request().method(), "POST");
    ticketRequests++;
    const choice = route.request().postDataJSON();
    const ticket = {
      ...choice,
      size: choice.size ?? 1,
      inst_id:
        ticketMode === "instrument"
          ? "MSFT-USDT-SWAP"
          : choice.action === "CLOSE"
            ? "BTC-USDT-SWAP"
            : "NVDA-USDT-SWAP",
      action: ticketMode === "wrong" ? "CLOSE" : choice.action,
      signal_date: ticketMode === "date" ? "2026-12-22" : manualDesk.signals[0].signal_date,
      position_id: ticketMode === "position" ? "former" : "current",
      price: choice.action==="CLOSE"?96335:147,
      limit: ticketMode === "limit" ? 145 : 147.5,
      stop: ticketMode === "stop" ? 148 : ticketMode==="stop_change"?138.21:138.11,
      account: ticketMode==="account" ? "其他账户" : manualDesk.account,
      server_time: Date.now()/1000, pos_side: "net", ct: choice.action==="CLOSE"?0.01:1,
      available:ticketMode==="cash"?147.6:1000, risk_equity:ticketMode==="budget"?100:1000,
      risk_fx_usd:ticketMode==="fx"?0.98:1,
      signal_deadline:manualDesk.signals[0].signal_deadline + (ticketMode==="window"?60:0),
      friction:0.3, loss_cap:12, mark:147, min_size: 1, lot:0.01,tick:"0.01",
      max_contracts:ticketMode==="capacity"?0.1:10,fee_rate:0.0005,exposure:ticketMode==="exposure"?200:0,
      depth:ticketMode==="depth"?0.1:5,
      loss: ticketMode==="risk"?15:ticketMode==="understated"?1:ticketMode==="stop_change"?9.59:9.69,
      notional: choice.action==="CLOSE"?963.35:ticketMode==="amount"?14.75:147.5,
      ticket: "temporary-fake-preview-non-secret-" + ticketRequests,
      expires: Date.now() / 1000 + (ticketMode === "expiry" ? 1.8 : 60),
    };
    if (ticketMode === "slow") {
      late = () => route.fulfill({ json: ticket });
      return;
    }
    await route.fulfill({ json: ticket });
  });
  await go("", ".market-board");
  for (const [status, warning] of [
    ["STALE","实盘巡检未通过"],
    ["PENDING_RECONCILIATION","实盘委托待核实"],
    ["SIGNAL_UNAVAILABLE","实盘信号无法核实"],
    ["PROTECTION_PENDING","实盘持仓已变化"],
    ["ORPHANED_BOOK","实盘仍有持仓或未决委托"],
    ["EXCHANGE_LIQUIDATION","实盘发生强平"],
    ["EXCHANGE_LIQUIDATION_PENALTY","实盘出现强平罚金"],
    ["EXCHANGE_ADL","实盘发生自动减仓"],
    ["PAUSED","实盘已禁止新开仓"]
  ]) {
    snapshot.manual_live_monitor={status,candidate_count:3};
    await resume();
    await page.getByText(warning,{exact:false}).first().waitFor();
    assert(await button("查看实盘状态").isVisible());
    assert.equal(await button("查看实盘信号").count(),0);
  }
  snapshot.manual_live_monitor={status:"MATCHED",candidate_count:2};
  await resume();
  await button("查看实盘状态").waitFor({state:"hidden"});
  await page.getByText("OKX 实盘有 2 个候选信号待查看").waitFor();
  await button("查看实盘信号").click();
  await page.getByText(/最迟有效至/).first().waitFor();
  assert.equal(ticketRequests,0);
  await go("", ".market-board");
  snapshot.manual_live_monitor={status:"MATCHED",candidate_count:0};
  await resume();
  await button("查看实盘信号").waitFor({state:"hidden"});
  assert.equal(ticketRequests,0);
  mark("模拟盘首页提示巡检失联、回执待核、强平罚金、自动减仓和暂停，不自动触发预检");
  const liveMode = button("切换到 OKX 实盘");
  const openLive = button("核对开仓").first();
  const precheck = button("预检实盘委托");
  const real = button("确认实盘下单");
  await liveMode.click();
  await openLive.click();
  const size = field("实盘合约张数");
  for (const value of ["0", "-1", "2e", "1..2", "一"]) {
    await size.fill(value);
    assert(await precheck.isDisabled());
  }
  assert.equal(ticketRequests, 0);
  await size.fill("1");
  for (const scenario of ["wrong","instrument","date","limit","stop","account","risk","capacity",
                          "depth","amount","understated","stop_change","exposure","cash","budget","fx","window"]) {
    ticketMode = scenario;
    const pending = page.waitForResponse(previewPath);
    await precheck.click();
    await pending;
    await page.getByText(/预检回执不完整/).waitFor();
    assert.equal(await real.count(), 0, scenario);
  }
  ticketMode = "expiry";
  await precheck.click();
  await real.waitFor();
  assert(await real.isDisabled());
  const consentBox = page.getByRole("checkbox", { name: /使用真实资金/ });
  await consentBox.check();
  assert(await real.isEnabled());
  assert(!page.url().includes("temporary-fake-preview"));
  const expired = button("已过期，重新预检");
  await expired.waitFor();
  assert.equal(await real.count(), 0);
  ticketMode = "valid";
  await expired.click();
  await real.waitFor();
  assert(await real.isDisabled());
  await consentBox.check();
  await page.setViewportSize({ width: 390, height: 844 });
  await screen("live-check-390");
  manualDesk.signals[0].attempt_id = "updated";
  await button("刷新信号").click();
  await page.getByText(/本次预检已失效/).waitFor();
  assert.equal(await real.count(), 0);
  ticketMode = "slow";
  await openLive.click();
  const startSlow = page.waitForRequest(previewPath);
  await precheck.click();
  await startSlow;
  await emit("offline");
  await page.getByText(/状态失联/).waitFor();
  await resume();
  await page.getByText(/状态失联/).waitFor({ state: "detached" });
  await late();
  await openLive.waitFor();
  await page.getByText(/处理中，请勿重复提交/).waitFor({ state: "detached" });
  assert.equal(await real.count(), 0);
  await openLive.click();
  assert.equal(await real.count(), 0);
  await button("取消").click();
  manualDesk.positions = [
    {
      position_id: "current",
      inst_id:"BTC-USDT-SWAP",contracts:1,current_stop_price:95000,
      market: "BTC",
      symbol: "BTC/USDT",
      direction: "LONG",
      closing: false,
      quantity: 0.01,
      avg_entry_price: 96335,
    },
  ];
  await button("刷新信号").click();
  await button("核对平仓").click();
  ticketMode = "position";
  await precheck.click();
  await page.getByText(/预检回执不完整/).waitFor();
  assert.equal(await real.count(), 0);
  ticketMode = "valid";
  await precheck.click();
  await real.waitFor();
  assert(await real.isDisabled());
  manualDesk.positions[0].position_id = "next";
  await button("刷新信号").click();
  await page.getByText(/本次预检已失效/).waitFor();
  assert.equal(await real.count(), 0);
  await button("返回模拟盘").click();
  await liveMode.waitFor();
  await page.setViewportSize({ width: 1440, height: 900 });
  mark("逐笔实盘确认隔离、合约与日期、限价与止损、张数、持仓编号、到期重验与延迟回执");

  await go("", ".market-board");
  malformed = true;
  await button("更新状态").click();
  await page
    .getByText(/快照失联/)
    .first()
    .waitFor();
  assert.equal(await page.locator(".daily-metrics").count(), 0);
  malformed = false;
  await resume();
  await page.locator(".daily-metrics").waitFor();
  mark("无效快照隔离与恢复");

  await page.clock.install({ time: new Date() });
  await go("", ".market-board");
  holdSnapshot = true;
  const started = page.waitForRequest((r) => r.url().includes("/api/snapshot?"));
  await button("更新状态").click();
  await started;
  await page.clock.fastForward(25_100);
  await page
    .getByText(/快照失联/)
    .first()
    .waitFor();
  await page
    .getByText(/读取状态超时/)
    .first()
    .waitFor();
  holdSnapshot = false;
  await pendingGet?.abort().catch(() => {});
  await resume();
  await page.locator(".daily-metrics").waitFor();
  const setVisibility = (hidden) =>
    page.evaluate((hidden) => {
      Object.defineProperty(document, "hidden", { value: hidden, configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
    }, hidden);
  await setVisibility(true);
  pendingGet = undefined;
  holdSnapshot = true;
  await page.clock.fastForward(90_100);
  assert.equal(pendingGet, undefined);
  const resumed = page.waitForRequest((r) => r.url().includes("/api/snapshot?"));
  await setVisibility(false);
  await resumed;
  await page
    .getByText(/已离开页面较久/)
    .first()
    .waitFor();
  assert.equal(await page.locator(".daily-metrics").count(), 0);
  holdSnapshot = false;
  await pendingGet.fulfill({ json: snapshot });
  await page.locator(".daily-metrics").waitFor();
  mark("快照超时、后台暂停轮询、唤醒先核验再显示");

  assert.deepEqual(errors, []);
  if (directory)
    await writeFile(
      directory + "/reliability.json",
      JSON.stringify(
        { synthetic: true, checks, errors, settingsWrites, gapWrites, previews: previews.length },
        null,
        2,
      ) + "\n",
    );
} finally {
  await browser.close();
}
