// Exercise the production bundle against fabricated data. No trading server is contacted.
import assert from "node:assert/strict";
import { base, snapshot, previousJob, interceptTerminal, paperOrders } from "./terminal-fixtures.mjs";
import { mkdir, writeFile } from "node:fs/promises";
import { chromium } from "playwright-core";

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
  await interceptTerminal(page, errors, () => unavailable);
  const screenshot = async (name) => {
    if (directory) await page.screenshot({ path: directory + "/" + name + ".png", animations: "disabled" });
  };
  snapshot.oms_orders = paperOrders;
  const ready = {
    workbench: ".market-board",
    signals: ".price-canvas canvas",
    positions: "[aria-label='持仓与委托总览']",
    budget: "[aria-label='名义风险预算']",
    watch: ".grid-2 .card",
    orders: "#order-records tbody tr",
    activity: ".activity details.activity-item",
    more: ".tool-menu",
    live: ".live-desk article",
    risk: "h1",
    research: ".equity-canvas canvas",
    settings: "[aria-label='持久配置分区']",
  };
  for (const [name, selector] of Object.entries(ready)) {
    await page.goto(base + (name === "live" ? "/" : "/?page=" + name));
    if (name === "live") await page.getByRole("button", { name: "切换到 OKX 实盘" }).click();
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
      assert.equal(result.nav, name === "live" ? 0 : width > 760 ? 6 : 5);
      if (name === "workbench" && width === 1440) {
        const box = await page.locator(".playbook").boundingBox();
        assert(
          box && box.x > width / 2 && box.y < 775,
          "Keep candidates or outstanding tasks beside the market board",
        );
      }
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
  assert(await trigger.evaluate((el) => el === document.activeElement));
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
    "White terminal: 12 pages × 5 widths, chart linkage, keyboard, settings and read-only requests passed",
  );
} finally {
  await browser.close();
}
