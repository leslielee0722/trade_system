// These tests use the built site, local fixtures and no network access to an exchange.
import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { chromium, webkit } from "playwright-core";
import { base, snapshot, manualDesk, paperOrders, interceptTerminal } from "./terminal-fixtures.mjs";

const browser = process.env.TERMINAL_BROWSER === "webkit"
  ? await webkit.launch()
  : await chromium.launch({ channel: "chrome" });
const output = process.env.TERMINAL_SCREENSHOTS;
if (output) await mkdir(output, { recursive: true });
const errors = [];
const tested = [];
const reads = [];
const modeChecks = [];
const stamp = new Date().toISOString();
const initial = structuredClone(manualDesk);
Object.assign(manualDesk, {
  account: "LIVE-***-78",
  positions: [
    {
      market: "COMMODITY",
      symbol: "XAU/USDT",
      direction: "SHORT",
      position_id: "isolated-lot",
      quantity: 0.15,
      avg_entry_price: 2655.5,
      current_stop_price: 2670.15,
      inst_id: "XAU-USDT-SWAP",
      contracts: 15,
      protection: {
        position_id: "isolated-lot",
        contracts: 15,
        protected: 15,
        verified: true,
        leverage: 1,
        mark_price: 2654.8,
      },
      closing: false,
    },
  ],
  closures: [
    {
      symbol: "BTC/USDT",
      direction: "SHORT",
      exit_time: stamp,
      exit_price: 56300,
      exit_reason: "EXCHANGE_LIQUIDATION_PENALTY",
      realized_pnl: -0.173,
      gross: -0.15,
      fee: -0.011,
      funding: -0.002,
      penalty: -0.01,
      settled: 0,
    },
  ],
  confirmations: [
    {
      inst_id: "NVDA-USDT-SWAP",
      symbol: "NVDA",
      market: "US_STOCK",
      action: "OPEN",
      direction: "LONG",
      confirmed_at: Date.now() / 1000,
      state: "FILLED",
      size: 1,
    },
  ],
  orders: [
    {
      ...paperOrders[0],
      cl_ord_id: "REAL-REC-78",
      simulated: 0,
      inst_id: "NVDA-USDT-SWAP",
      state: "SUBMITTED",
      filled_sz: 0,
      avg_fill_price: null,
      fee_paid: 0,
      symbol: "NVDA",
    },
    { ...paperOrders[1], cl_ord_id: "REAL-REC-99", simulated: 0 },
  ],
  reconcile: {
    status: "MATCHED",
    checked_at: stamp,
    discrepancies: [],
    simulated: false,
  },
});
snapshot.oms_orders = paperOrders;
snapshot.pending_oms = [];
const good = structuredClone(manualDesk);
const mark = (name) => {
  tested.push(name);
  console.log("✓", name);
};

try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, serviceWorkers: "block" });
  page.setDefaultTimeout(6500);
  page.on("pageerror", (e) => {
    console.error(e);
    errors.push(e.message);
  });
  page.on("request", (r) => {
    if (r.url().includes("/api/")) reads.push(new URL(r.url()).pathname);
  });
  const waitFrames = () =>
    page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const screen = async (name) => {
    if (output) await page.screenshot({ path: output + "/" + name + ".png", animations: "disabled" });
  };
  const button = (name, root = page) => root.getByRole("button", { name, exact: true });
  const nav = (label) => button(label, page.getByRole("navigation")).click();
  const ready = page.locator('[data-account="live"] .snapshot-time time');
  const liveMode = async () => {
    await button("切换到 OKX 实盘").click();
    await ready.waitFor();
    await waitFrames();
  };
  const paperMode = async () => {
    await button("返回模拟盘").click();
    await page.locator('[data-account="paper"]').waitFor();
    await waitFrames();
  };
  const view = () => page.locator("main").getAttribute("data-page");
  const go = async (id, sel) => {
    await page.goto(base + (id === "workbench" ? "/" : "/?page=" + id));
    await page.locator(sel).first().waitFor();
    await button("切换到 OKX 实盘").waitFor();
  };
  const menu = () =>
    page
      .locator(".primary-nav button")
      .evaluateAll((nodes) => nodes.map((b) => [b.getAttribute("aria-label"), b.getAttribute("aria-current")]));
  const geometry = async (width, mode, id) => {
    await waitFrames();
    const result = await page.evaluate(() => {
      const tab = [...document.querySelectorAll(".mode-switch button")];
      const active = tab.find((t) => t.getAttribute("aria-pressed") === "true");
      return {
        overflow: document.documentElement.scrollWidth - innerWidth,
        nav: document.querySelectorAll(".primary-nav button").length,
        selected: active?.textContent.trim(),
        touch: tab.every((t) => t.getBoundingClientRect().width >= 44 && t.getBoundingClientRect().height >= 44),
        clipped: tab.some((t) => t.scrollWidth > t.clientWidth + 1),
        seam: tab[1].getBoundingClientRect().left,
        heading: document.querySelector("h1").textContent.trim(),
        failed: !!document.querySelector(".load-failure"),
      };
    });
    const info = JSON.stringify({ width, mode, id, result });
    assert(!result.failed && !result.clipped && result.overflow <= 1, info);
    assert.equal(result.nav, width > 760 ? 6 : 5, info);
    assert.equal(result.selected, mode === "live" ? "实盘" : "模拟盘", info);
    if (width <= 760) assert(result.touch, info);
    modeChecks.push({ id, width, mode, ...result });
    return result;
  };
  await interceptTerminal(page, errors);
  const pages = {
    workbench: [".market-board", ".daily-metrics"],
    signals: [".price-canvas canvas", ".price-canvas canvas"],
    positions: [".view-tabs", "[aria-label='持仓与委托总览']"],
    activity: [".activity", ".activity"],
    orders: ["#order-records tbody tr", "#order-records tbody tr"],
    risk: ["[aria-label='核查步骤与全部阻断原因']", "[aria-label='当前限制与处理方法']"],
    research: [".equity-canvas canvas", ".equity-canvas canvas"],
    settings: [".settings-tabs", ".settings-tabs"],
    more: [".tool-menu", ".tool-menu"],
    watch: [".grid-2 .card", ".grid-2 .card"],
    budget: [".status-strip", "[aria-label='当前限制与处理方法']"],
  };
  for (const [id, [before, after]] of Object.entries(pages)) {
    await go(id, before);
    const url = page.url();
    const index = await page.evaluate(() => window.history.length);
    const locations = {};
    const navigation = {};
    for (const width of [1440, 1024, 768, 390, 320]) {
      await page.setViewportSize({ width, height: width > 760 ? 900 : 844 });
      locations[width] = await geometry(width, "paper", id);
      navigation[width] = await menu();
      if ([320, 390, 1440].includes(width)) await screen("paper-" + id + "-" + width);
    }
    await liveMode();
    await page.locator(after).first().waitFor();
    assert.equal(await view(), id);
    assert.equal(page.url(), url);
    assert.equal(await page.evaluate(() => window.history.length), index);
    assert(
      !/128,460\.25|sampleXAU|本地账本录单|登记本地成交|开启所有已配置市场的自动模拟|提交 OKX 模拟委托/.test(
        await page.locator("main").innerText(),
      ),
      "paper content on " + id,
    );
    for (const width of [320, 390, 768, 1024, 1440]) {
      await page.setViewportSize({ width, height: width > 760 ? 900 : 844 });
      const result = await geometry(width, "live", id);
      assert.deepEqual(await menu(), navigation[width], "navigation changed on " + id);
      assert(Math.abs(result.seam - locations[width].seam) < 1, "selector moved on " + id + " at " + width);
      if (id !== "activity") assert.equal(result.heading, locations[width].heading);
      else {
        await page.getByText(/已平仓，曾产生强平罚金/).first().waitFor();
        assert.match(await page.locator("main").innerText(), /强平费用 -0\.01 USDT/);
      }
      if ([320, 390, 1440].includes(width)) await screen("account-" + id + "-" + width);
    }
    await paperMode();
    await page.locator(before).first().waitFor();
    assert.equal(page.url(), url);
    assert.equal(await view(), id);
    assert(
      !/REAL-REC-|LIVE-\*\*\*-78|逐笔人工确认|曾产生强平罚金/.test(await page.locator("main").innerText()),
      "live content on " + id,
    );
  }
  mark("11 个页面 × 5 种宽度，切盘保持原页、导航、网址和切换位置");
  // A closed position can be the venue's stop rather than the user's request.
  // A receipt must never acquire the P&L of a different exit for the same symbol.
  const activityBefore = structuredClone(manualDesk);
  const verified = {
    ...manualDesk.confirmations[0], action: "CLOSE", state: "CLOSED",
    client_id: "CLIENT-412", exchange_ord_id: "VENUE-57",
  };
  const closed = {
    ...manualDesk.closures[0], symbol: "NVDA", direction: "LONG", exit_reason: "EXCHANGE_CLOSE",
    entry_order_id: "ENTRY-55", entry_trade_ids: ["BUY-554"], exit_order_ids: ["VENUE-57"],
    exit_trade_ids: ["FILL-991"], bill_count: 3, realized_pnl: 12.34, penalty: 0,
  };
  manualDesk.confirmations = [
    verified,
    { ...verified, state: "CLOSE_UNVERIFIED", client_id: "MISMATCH-1" },
    { ...verified, direction: "SHORT", client_id: "SHORT-1" },
    { ...verified, client_id: "OTHER-EXIT", exchange_ord_id: "VENUE-5" },
    { ...verified, client_id: "OTHER-STOP", exchange_ord_id: "VENUE-99" },
    { ...verified, client_id: "DUPLICATE", exchange_ord_id: "VENUE-88" },
    { ...verified, client_id: "AMBIGUOUS-A", exchange_ord_id: "VENUE-570" },
    { ...verified, client_id: "AMBIGUOUS-B", exchange_ord_id: "VENUE-570" },
  ];
  manualDesk.closures = [
    closed,
    { ...closed, exit_order_ids: ["VENUE-570"], exit_trade_ids: ["FILL-992"], realized_pnl: 45 },
    { ...closed, exit_order_ids: ["VENUE-88"], exit_trade_ids: ["FILL-993"] },
    { ...closed, exit_order_ids: ["VENUE-88"], exit_trade_ids: ["FILL-994"] },
    { ...closed, exit_order_ids: ["VENUE-99"], exit_trade_ids: ["FILL-995"], exit_reason: "EXCHANGE_LIQUIDATION" },
  ];
  await go("activity", ".activity");
  await liveMode();
  const recordQuery = page.getByLabel("搜索实盘标的");
  const pnl = page.getByText("查看损益明细", { exact: true });
  for (const id of ["client-412", "FILL-991"]) {
    await recordQuery.fill(id);
    assert.equal(await pnl.count(), 1, id);
    assert.match(await page.locator(".live-records").innerText(), /净损益 12\.34/);
    assert(!page.url().includes(id));
  }
  for (const id of ["MISMATCH-1", "OTHER-EXIT", "OTHER-STOP", "SHORT-1", "DUPLICATE", "AMBIGUOUS-A"]) {
    await recordQuery.fill(id);
    assert.equal(await page.locator(".live-records article").count(), 1);
    assert.equal(await pnl.count(), 0, id);
  }
  await recordQuery.fill("FILL-992");
  assert.match(await page.locator(".live-records").innerText(), /净损益 45\.00/);
  await paperMode();
  assert(!/FILL-99|CLIENT-412/.test(await page.locator("main").innerText()));
  Object.assign(manualDesk, activityBefore);
  mark("客户单号关联已核实的唯一平仓，按成交编号查损益，排除相似单号、其他方向和非手工退出");
  await go("workbench", ".market-board");
  await liveMode();
  assert(await button("核对开仓").first().isDisabled());
  await button("查看未确认委托").click();
  await page.locator("#order-records tbody tr").first().waitFor();
  assert.equal(await view(), "orders");
  assert.equal(await page.locator("#order-records tbody tr").count(), 1);
  assert.equal(await button("查看未确认委托").count(), 0);
  await page.goBack();
  await button("查看未确认委托").waitFor();
  assert.equal((await page.getByText("核对一致", { exact: true }).count()) > 0, true);
  manualDesk.positions[0].protection = undefined;
  await button("刷新信号").click();
  await page.getByText("保护待核验", { exact: true }).first().waitFor();
  assert.equal(await page.getByText("核对一致", { exact: true }).count(), 0);
  manualDesk.positions[0].protection = good.positions[0].protection;
  manualDesk.orders[0].state = "FILLED";
  mark("未决委托明确限制新开仓，缺失实盘保护明细时不显示核对一致");
  await go("signals", ".price-canvas canvas");
  const candidates = page.getByRole("group", { name: "快速切换候选标的" });
  await candidates.getByText("MSFT").click();
  const slider = page.getByRole("slider", { name: "MSFT 价格走势与成交量" });
  await slider.waitFor();
  await button("近 30 根").click();
  await page.locator('.chart-range button[aria-pressed="true"]').filter({ hasText: "近 30 根" }).waitFor();
  await slider.press("Home");
  await slider.press("ArrowRight");
  const original = await page.locator(".price-canvas canvas").first().elementHandle();
  await liveMode();
  await button("查看同标的实盘记录").waitFor();
  assert(await original.evaluate((el) => el.isConnected), "changing account reset the chart");
  assert.equal(await slider.inputValue(), "2");
  assert.equal(await button("查看同标的模拟记录").count(), 0);
  assert.equal(await button("确认实盘下单").count(), 0);
  const positionBefore = await page.evaluate(() => scrollY);
  await button("预检与下单").click();
  const review = page.getByRole("dialog", { name: "实盘委托确认" });
  await review.waitFor();
  assert.match(await review.innerText(), /MSFT/);
  assert.match(await review.innerText(), /LIVE-\*\*\*-78/);
  await review.getByLabel("实盘合约张数").fill("3");
  await page.goBack();
  await review.waitFor({ state: "detached" });
  assert.equal(await view(), "signals");
  assert.equal(await slider.inputValue(), "2");
  assert(Math.abs((await page.evaluate(() => scrollY)) - positionBefore) < 2);
  const reviewTrigger = button("预检与下单");
  await reviewTrigger.press("Enter");
  const quantity = review.getByLabel("实盘合约张数");
  assert.equal(await quantity.inputValue(), "");
  const expectFocus = async (target) =>
    assert(await target.evaluate((el) => el === document.activeElement), `Expected focus on ${target}`);
  // WebKit can skip buttons between text inputs and leave the dialog even before its last control.
  await quantity.press("Shift+Tab");
  await expectFocus(button("取消", review));
  await page.keyboard.press("Tab");
  await expectFocus(quantity);
  await page.keyboard.press("Tab");
  await expectFocus(button("刷新信号", review));
  await button("预检实盘委托", review).press("Tab");
  await expectFocus(button("暂停开仓", review));
  await page.keyboard.press("Shift+Tab");
  await expectFocus(button("预检实盘委托", review));
  await page.keyboard.press("Escape");
  await review.waitFor({ state: "detached" });
  await expectFocus(reviewTrigger);
  assert.equal(await page.locator(".mode-switch [aria-pressed=true]").textContent(), "实盘");
  await button("查看同标的实盘记录").click();
  const activitySearch = page.getByLabel("搜索实盘标的");
  await activitySearch.waitFor();
  assert.equal(await activitySearch.inputValue(), "MSFT");
  await button("返回信号与图表").click();
  await page.getByText("信号复核 · MSFT").waitFor();
  await slider.waitFor();
  await waitFrames();
  assert.equal(await slider.inputValue(), "2");
  await page.goForward();
  await activitySearch.waitFor();
  assert.equal(await activitySearch.inputValue(), "MSFT");
  await page.goBack();
  await page.getByText("信号复核 · MSFT").waitFor();
  await paperMode();
  await button("查看同标的模拟记录").waitFor();
  assert.equal(await view(), "signals");
  mark("K 线缩放和读数不重置，返回先关闭确认面板，前进不恢复委托草稿");
  await page.setViewportSize({ width: 390, height: 844 });
  const previousDesk = structuredClone(manualDesk);
  const previousNVDA = structuredClone(manualDesk.signals[0]);
  await go("signals", ".price-canvas canvas");
  manualDesk.signals[0].direction = "SHORT";
  manualDesk.signals[0].stop_price = 150;
  await liveMode();
  await button("查看当前信号").waitFor();
  assert.equal(await button("预检与下单").count(), 0);
  await button("查看当前信号").click();
  await button("预检与下单").waitFor();
  assert.equal(await page.getByRole("dialog").count(), 0);
  await paperMode();
  await button("查看当前信号").waitFor();
  assert(await button("预检与下单").isDisabled());
  await button("查看当前信号").click();
  await button("查看同标的模拟记录").waitFor();

  manualDesk.signals = manualDesk.signals.slice(1);
  manualDesk.orders[0].state = "SUBMITTED";
  manualDesk.confirmations[0].client_id = "DIFFERENT-ID";
  await liveMode();
  await page.getByText("当前标的没有可开仓的实盘候选。").waitFor();
  assert.equal(await button("核对这笔实盘委托").count(), 0);
  manualDesk.confirmations[0].client_id = manualDesk.orders[0].cl_ord_id;
  await button("更新状态").click();
  await button("核对这笔实盘委托").click();
  const exactOrder = page.locator("#order-records tbody .row-target-highlight");
  await exactOrder.first().waitFor();
  assert.match(await exactOrder.first().innerText(), /REAL-REC-78/);
  assert(!page.url().includes("REAL-REC-78"));
  await page.goBack();
  await button("核对这笔实盘委托").waitFor();

  manualDesk.orders[0].state = "FILLED";
  manualDesk.positions.push({
    market: previousNVDA.market, symbol: previousNVDA.symbol, direction: previousNVDA.direction,
    position_id: "local-test-2", inst_id: "NVDA-USDT-SWAP", contracts: 2, quantity: 2,
    avg_entry_price: 147, current_stop_price: 138.11, closing: false,
  });
  await button("更新状态").click();
  await button("查看当前持仓").waitFor();
  assert.equal(await button("预检与下单").count(), 0);
  assert.equal(await page.getByText(/原信号已变化/).count(), 0);
  await button("查看当前持仓").click();
  const held = page.locator('[aria-label="持仓与委托总览"] .row-target-highlight');
  await held.waitFor();
  assert.match(await held.innerText(), /NVDA/);
  await page.goBack();
  await button("查看当前持仓").waitFor();
  manualDesk.positions.pop();
  await button("更新状态").click();
  await button("查看同标的实盘记录").click();
  await activitySearch.waitFor();
  assert.equal(await activitySearch.inputValue(), "NVDA");
  Object.assign(manualDesk, previousDesk);
  await go("signals", ".price-canvas canvas");
  await liveMode();
  await button("预检与下单 · MSFT · 做多").click();
  await review.waitFor();
  assert.match(await review.innerText(), /MSFT/);
  await button("取消", review).click();
  await review.waitFor({ state: "detached" });
  await page.getByText("信号复核 · MSFT").waitFor();
  await slider.waitFor();
  await paperMode();
  await slider.waitFor();
  mark("换盘不默认采用反向信号，委托、持仓和历史只定位当前账户的对应记录");
  await button("筛选标的").click();
  const field = page.getByLabel("快速筛选标的", { exact: true });
  await field.fill("英伟达");
  await field.press("Enter");
  await page.getByText("信号复核 · NVDA").waitFor();
  await liveMode();
  assert.equal(await field.inputValue(), "英伟达");
  assert.equal(await candidates.getByRole("button").count(), 1);
  await screen("compact-candidate-search");
  await button("取消", page.locator(".candidates")).click();
  assert.equal(await candidates.getByRole("button").count(), 2);
  await paperMode();
  await button("A 股").click();
  await page.getByText("信号复核 · 510300.SH").waitFor();
  await liveMode();
  await page.getByText(/A 股仅支持模拟交易/).waitFor();
  assert.equal(await button("预检与下单").count(), 0);
  await button("快速查找").click();
  const search = page.getByRole("combobox");
  await search.fill("BTC-USDT-SWAP");
  await page.getByText("没有匹配的页面、持仓、候选或观察标的").waitFor();
  await search.fill("XAU");
  await search.press("Enter");
  await page.locator(".row-target-highlight").first().waitFor();
  assert.equal(await view(), "positions");
  assert.equal(await button("本地账本录单").count(), 0);
  manualDesk.orders[0].state = "SUBMITTED";
  await button("更新状态").click();
  await button("未确认委托 1 笔").click();
  const orderInput = page.getByRole("searchbox", { name: "搜索委托记录" });
  const rows = page.locator("#order-records tbody tr");
  await rows.first().waitFor();
  assert.equal(await rows.count(), 1);
  assert.match(await rows.first().innerText(), /REAL-REC-78/);
  await button("全部", page.getByRole("group", { name: "委托状态筛选" })).click();
  await orderInput.fill("REAL-REC-99");
  assert.equal(await rows.count(), 1);
  await button("持仓概况").click();
  await page.goBack();
  await orderInput.waitFor();
  assert.equal(await orderInput.inputValue(), "REAL-REC-99");
  assert(!page.url().includes("REAL-REC"));
  await paperMode();
  await orderInput.waitFor();
  assert.equal(await orderInput.inputValue(), "");
  assert.equal(await rows.count(), 2);
  await page.goBack();
  await page.locator('[data-account="paper"] .view-tabs').waitFor();
  assert(!/REAL-REC-/.test(await page.locator("main").innerText()));
  mark("A 股查看边界、查找结果、未确认委托和返回筛选按账户隔离");
  await page.setViewportSize({ width: 1440, height: 900 });
  await go("workbench", ".market-board");
  await button("扫描进度").click();
  await page.getByRole("button", { name: /美股合约扫描任务/ }).click();
  await page.locator('[aria-label="扫描任务批次详情"]').waitFor();
  await liveMode();
  await button("返回今日概览").click();
  await page.locator('[aria-label="各市场扫描进度"]').waitFor();
  assert.equal(await view(), "workbench");
  assert.equal(await ready.count(), 1);
  await page.goForward();
  await page.locator('[aria-label="扫描任务批次详情"]').waitFor();
  assert.equal(await ready.count(), 1);
  await nav("持仓与订单");
  await button("实盘执行").click();
  await page.getByLabel("搜索实盘标的").fill("NVDA");
  await nav("今日概览");
  await nav("持仓与订单");
  await page.getByLabel("搜索实盘标的").waitFor();
  assert.equal(await page.getByLabel("搜索实盘标的").inputValue(), "NVDA");
  await nav("持仓与订单");
  await button("核对平仓").first().waitFor();
  mark("跨账户返回不更换账户，切换主导航保留子页，再点当前标签回到概况");
  await go("settings", ".settings-tabs");
  const minutes = page.getByLabel("后台定时扫描间隔（分钟）", { exact: true });
  const savedInterval = await minutes.inputValue();
  await minutes.fill("46");
  await page.locator(".settings-dirty").waitFor();
  await button("切换到 OKX 实盘").click();
  const discard = page.getByRole("dialog", { name: "要放弃未保存的设置吗？" });
  await discard.waitFor();
  assert(await button("继续编辑").evaluate((b) => b === document.activeElement));
  await screen("discard-settings");
  await button("继续编辑").click();
  assert.equal(await minutes.inputValue(), "46");
  await button("切换到 OKX 实盘").click();
  await page.goBack();
  await discard.waitFor({ state: "detached" });
  assert.equal(await view(), "settings");
  assert.equal(await minutes.inputValue(), "46");
  await button("切换到 OKX 实盘").click();
  await button("放弃并切换").click();
  await ready.waitFor();
  assert.equal(await minutes.count(), 0);
  await button("变更记录").click();
  await page.getByText("交易规则与历史版本", { exact: true }).waitFor();
  await paperMode();
  await page.getByText("交易规则与历史版本", { exact: true }).waitFor();
  await button("通知与扫描").click();
  assert.equal(await minutes.inputValue(), savedInterval);
  await button("禁止新开仓").click();
  const pause = page.getByRole("dialog", { name: "禁止新开仓？" });
  await pause.waitFor();
  assert(await button("取消").evaluate((b) => b === document.activeElement));
  await page.keyboard.press("Escape");
  await pause.waitFor({ state: "detached" });
  assert.equal(await view(), "settings");
  mark("设置切盘保护、继续编辑、明确放弃、共用规则审计和风险操作取消");
  await go("workbench", ".market-board");
  let finish,
    waitRead = true;
  await page.route(base + "/api/manual-live", (route) => {
    if (waitRead) {
      waitRead = false;
      finish = () => route.fulfill({ json: good }).catch(() => {});
      return;
    }
    return route.fallback();
  });
  const delayed = page.waitForRequest(base + "/api/manual-live");
  await button("切换到 OKX 实盘").click();
  await delayed;
  await page.getByText("正在读取实盘记录…").waitFor();
  assert(!/128,460\.25/.test(await page.locator("main").innerText()));
  await paperMode();
  assert(finish);
  await finish();
  await waitFrames();
  assert(!/LIVE-\*\*\*-78/.test(await page.locator("main").innerText()));
  Object.assign(manualDesk, { ...initial, operator: false, configured: false });
  await liveMode();
  await page.getByText(/请以操作员身份登录/).waitFor();
  assert(await button("核对开仓").first().isDisabled());
  await nav("持仓与订单");
  await button("OKX 委托").click();
  await page.getByText("账户核验后显示实盘委托。").waitFor();
  assert.equal(await rows.count(), 0);
  await nav("今日概览");
  await paperMode();
  Object.assign(manualDesk, { ...good, orders: paperOrders });
  await button("切换到 OKX 实盘").click();
  await page.getByText(/状态失联/).waitFor();
  assert.equal(await button("核对开仓").count(), 0);
  Object.assign(manualDesk, good);
  await button("重试读取").click();
  await ready.waitFor();
  await button("核对开仓").first().waitFor();
  const from = reads.length;
  await nav("信号与图表");
  await button("预检与下单").waitFor();
  await nav("持仓与订单");
  await button("实盘执行").click();
  await page.locator(".activity").waitFor();
  await nav("风控与对账");
  await page.locator("[aria-label='当前限制与处理方法']").waitFor();
  await nav("设置");
  await button("自动交易").click();
  await page.getByText("实盘执行方式").waitFor();
  await button("账户连接").click();
  await button("更新连接状态").click();
  await ready.waitFor();
  assert.equal(
    reads
      .slice(from)
      .filter((route) => /credit-paper|playbook|okx\/ticker|^\/api\/oms|^\/api\/positions/.test(route)).length,
    0,
  );
  assert(
    !/REAL-REC|LIVE-\*\*\*-78|isolated-lot/.test(
      await page.evaluate(() => JSON.stringify([history.state, sessionStorage, localStorage, location.href])),
    ),
  );
  await page.reload();
  await button("切换到 OKX 实盘").waitFor();
  assert.equal(await view(), "settings");
  assert.equal(await ready.count(), 0);
  mark("迟到的回执、权限缺失、混合账本与刷新后重置均不会串盘");
  snapshot.manual_live_monitor = { status: "PENDING_RECONCILIATION" };
  Object.assign(manualDesk, structuredClone(good), { orders: [], monitor_fresh: false });
  await go("signals", ".price-canvas canvas");
  await button("查看实盘状态").click();
  await ready.waitFor();
  await page.locator('[aria-label="当前限制与处理方法"]').waitFor();
  assert.equal(await view(), "risk");
  await page
    .getByText(/巡检未通过或已过期/)
    .first()
    .waitFor();
  await page.goBack();
  await page.locator(".price-canvas canvas").first().waitFor();
  assert.equal(await view(), "signals");
  assert.equal(await ready.count(), 1);
  assert(await button("预检与下单").isDisabled());
  snapshot.manual_live_monitor = { status: "MATCHED" };
  mark("模拟盘告警直达实盘风控，返回后仍为实盘，巡检过期不能预检");
  // Network boundary is still closed. Only local preview and cancellation are accepted.
  await go("workbench", ".market-board");
  Object.assign(manualDesk, structuredClone(good), { orders: [] });
  manualDesk.limits = { ...manualDesk.limits, max_loss_usdt: 50, max_notional_usdt: 500, max_total_usdt: 600 };
  let prechecks = 0;
  const invalidated = [];
  let cancelResponse = "CANCELED";
  await page.route(base + "/api/manual-live/preview", async (route) => {
    const seed = route.request().postDataJSON();
    assert.equal(seed.attempt_id, manualDesk.signals[0].attempt_id);
    assert.equal(seed.symbol, manualDesk.signals[0].symbol);
    const token = "review-only-fictitious-session-id-" + ++prechecks;
    await route.fulfill({
      json: {
        ...seed,
        ticket: token,
        expires: Date.now() / 1000 + 55,
        signal_date: manualDesk.signals[0].signal_date,
        inst_id: "NVDA-USDT-SWAP",
        size: seed.size ?? 1,
        price: 147,
        account: manualDesk.account,
        stop: 138.11,
        server_time: Date.now() / 1000,
        pos_side: "net",
        ct: 1,
        friction: 0.3 * (seed.size ?? 1),
        loss_cap: 50,
        available: 4000,
        risk_equity: 4000,
        risk_fx_usd: 1,
        signal_deadline: manualDesk.signals[0].signal_deadline,
        mark: 147,
        min_size: 1,
        lot: 0.01,
        tick: "0.01",
        depth: 9,
        max_contracts: 10,
        fee_rate: 0.0005,
        exposure: 0,
        limit: 147.5,
        notional: 147.5 * (seed.size ?? 1),
        loss: 9.69 * (seed.size ?? 1),
      },
    });
  });
  await page.route(base + "/api/manual-live/cancel", async (route) => {
    const { ticket } = route.request().postDataJSON();
    invalidated.push(ticket);
    await route.fulfill({
      status: cancelResponse === "timeout" ? 503 : 200,
      json: cancelResponse === "timeout" ? { detail: "模拟取消超时" } : { status: cancelResponse },
    });
  });
  await liveMode();
  await button("核对开仓").first().click();
  const contracts = page.getByLabel("实盘合约张数", { exact: true });
  await contracts.fill("2");
  await button("预检实盘委托").click();
  const consent = page.getByRole("checkbox", { name: /使用真实资金/ });
  await consent.waitFor();
  await waitFrames();
  const submitLive = button("确认实盘下单", review);
  assert(await submitLive.isDisabled());
  await consent.press("Tab");
  await expectFocus(button("暂停开仓", review));
  await page.keyboard.press("Shift+Tab");
  await expectFocus(consent);
  await page.keyboard.press("Space");
  assert(await submitLive.isEnabled());
  await page.keyboard.press("Tab");
  await expectFocus(submitLive);
  await page.keyboard.press("Shift+Tab");
  await expectFocus(consent);
  mark("键盘在确认面板内逐项往返，跳过禁用的提交，取消后回到原按钮");
  const visibility = async (hidden) =>
    page.evaluate((hidden) => {
      Object.defineProperty(document, "hidden", { value: hidden, configurable: true });
      document.dispatchEvent(new Event("visibilitychange"));
    }, hidden);
  await visibility(true);
  await waitFrames();
  assert(!(await consent.isChecked()));
  await visibility(false);
  await waitFrames();
  assert(await button("确认实盘下单").isDisabled());
  await consent.check();
  await button("修改张数").click();
  await contracts.waitFor();
  assert.equal(await contracts.inputValue(), "2");
  await contracts.fill("3");
  await button("预检实盘委托").click();
  await consent.waitFor();
  assert(!(await consent.isChecked()));
  assert(await button("确认实盘下单").isDisabled());
  assert.match(await review.innerText(), /3 张/);
  assert.deepEqual(invalidated, ["review-only-fictitious-session-id-1"]);
  await consent.check();
  const canceled = page.waitForResponse(base + "/api/manual-live/cancel");
  await page.goBack();
  await canceled;
  await review.waitFor({ state: "detached" });
  await page.goForward();
  await waitFrames();
  assert.equal(await review.count(), 0);
  assert.deepEqual(invalidated, ["review-only-fictitious-session-id-1", "review-only-fictitious-session-id-2"]);
  await button("核对开仓").first().click();
  await button("预检实盘委托").click();
  await consent.waitFor();
  cancelResponse = "timeout";
  await button("返回模拟盘").click();
  await page.getByText(/无法确认预检是否作废/).waitFor();
  assert.equal(await ready.count(), 1);
  assert.equal(await button("确认实盘下单").count(), 0);
  assert.deepEqual(invalidated, [
    "review-only-fictitious-session-id-1",
    "review-only-fictitious-session-id-2",
    "review-only-fictitious-session-id-3",
  ]);
  await button("关闭操作结果").click();
  cancelResponse = "PENDING";
  await button("核对开仓").first().click();
  await button("预检实盘委托").click();
  await consent.waitFor();
  await button("返回模拟盘").click();
  const warning = page.getByText(/无法确认预检是否作废/);
  await warning.waitFor();
  await waitFrames();
  assert.equal(await ready.count(), 1);
  assert(
    await warning.evaluate(
      (el) => el.getBoundingClientRect().top > 0 && el.getBoundingClientRect().bottom <= innerHeight,
    ),
  );
  assert.deepEqual(invalidated, [
    "review-only-fictitious-session-id-1",
    "review-only-fictitious-session-id-2",
    "review-only-fictitious-session-id-3",
    "review-only-fictitious-session-id-4",
  ]);
  assert(
    !/review-only-/.test(
      await page.evaluate(() => JSON.stringify([history.state, sessionStorage, localStorage, location.href])),
    ),
  );
  mark("改量重验、离开窗口清空勾选、系统返回作废、前进不重放和取消失败反馈");
  assert.deepEqual(errors, []);
  if (output)
    await writeFile(output + "/account-review.json", JSON.stringify({ tested, modeChecks, errors }, null, 2));
} finally {
  await browser.close();
}
