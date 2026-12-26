// Only the temporary authenticated FastAPI server backed by the Python exchange fixture.
import assert from "node:assert/strict";
import { chromium } from "playwright-core";
import { readFileSync } from "node:fs";
const port = Number(process.argv[2]);
assert(Number.isInteger(port) && port > 0 && port < 65536);
const origin = "http://127.0.0.1:" + port;
const browser = await chromium.launch({ channel: "chrome" });
try {
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  page.setDefaultTimeout(7000);
  const errors = [],
    sends = [],
    cancels = [];
  page.on("pageerror", (e) => {
    errors.push(e.message);
    console.error(e.message);
  });
  await page.route("**/*", (route) => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== origin) return route.abort();
    if (request.method() !== "GET") {
      if (
        ![
          "/api/auth/login",
          "/api/manual-live/preview",
          "/api/manual-live/cancel",
          "/api/manual-live/confirm",
          "/api/manual-live/reconcile",
          "/api/manual-live/pause",
          "/api/manual-live/resume",
        ].includes(url.pathname)
      ) {
        errors.push(url.pathname);
        return route.abort();
      }
      if (url.pathname.endsWith("/confirm")) sends.push(url.pathname);
      if (url.pathname.endsWith("/cancel")) cancels.push(url.pathname);
    }
    return route.continue();
  });
  const button = (name) => page.getByRole("button", { name, exact: true });
  const click = (name) => button(name).click();
  const checkWidths = async (name) => {
    for (const width of [320, 390, 768, 1024, 1440]) {
      await page.setViewportSize({ width, height: 960 });
      await page.evaluate(async () => {
        window.scrollTo({ top: 0, behavior: "instant" });
        await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
      });
      assert(
        await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
        name + " overflow " + width,
      );
      assert.equal(await page.locator(".live-desk header").count(), 1);
      if (process.env.UI_CAPTURE && [390, 1440].includes(width))
        await page.screenshot({
          path: process.env.UI_CAPTURE + "/" + name + "-" + width + ".png",
          fullPage: true,
        });
    }
  };
  await page.goto(origin);
  await page.getByLabel("用户名").fill("operator");
  await page.getByLabel("密码").fill(readFileSync(0, "utf8"));
  await click("验证并登录");
  await click("切换到 OKX 实盘");
  await button("核对开仓").waitFor();
  await checkWidths("live-candidate");
  assert.equal(sends.length, 0);
  await page.getByText("开仓限额", { exact: true }).click();
  await page.getByText("总名义敞口上限", { exact: true }).waitFor();
  await page.getByText("开仓限额", { exact: true }).click();
  await click("核对开仓");
  const size = page.getByLabel("实盘合约张数");
  await size.fill("0");
  assert(await button("预检实盘委托").isDisabled());
  await size.fill("1e12");
  assert(await button("预检实盘委托").isDisabled());
  await size.fill("0.01");
  await click("预检实盘委托");
  await button("确认实盘下单").waitFor();
  await click("暂停开仓");
  await button("开仓已暂停").waitFor();
  assert(await button("核对开仓").isDisabled());
  assert.equal(await button("确认实盘下单").count(), 0);
  await click("核对并恢复");
  await click("保留暂停");
  await click("核对并恢复");
  await checkWidths("live-paused");
  await click("恢复实盘开仓");
  await button("暂停开仓").waitFor();
  assert.equal(sends.length, 0);
  await click("核对开仓");
  await click("预检实盘委托");
  const confirm = button("确认实盘下单");
  await confirm.waitFor();
  assert(await confirm.isDisabled());
  await page.getByRole("checkbox").check();
  assert(await confirm.isEnabled());
  await click("取消");
  assert.equal(sends.length, 0);
  await click("返回模拟盘");
  assert.equal(cancels.length, 1);
  await click("切换到 OKX 实盘");
  await click("核对开仓");
  await click("预检实盘委托");
  await confirm.waitFor();
  await click("返回模拟盘");
  await button("切换到 OKX 实盘").waitFor();
  assert.equal(cancels.length, 2);
  assert.equal(sends.length, 0);
  await click("切换到 OKX 实盘");
  await click("核对开仓");
  await click("预检实盘委托");
  await confirm.waitFor();
  assert(await confirm.isDisabled());
  await page.getByText("标记价触发止损", { exact: true }).waitFor();
  await page.getByText("止损预计损失", { exact: true }).waitFor();
  await checkWidths("live-preview");
  await page.getByRole("checkbox").check();
  await confirm.evaluate((b) => {
    b.click();
    b.click();
  });
  await page.getByText(/止损保护已核验/).waitFor();
  assert.equal(sends.length, 1);
  await button("查看持仓与止损").waitFor();
  await checkWidths("live-receipt");
  await click("查看持仓与止损");
  await page.locator('[aria-label="持仓与委托总览"] .row-target-highlight').waitFor();
  assert.equal(await button("关闭操作结果").count(), 0);
  await page.goBack();
  await page.locator('main[data-page="workbench"]').waitFor();
  assert.equal(await button("确认实盘下单").count(), 0);
  assert.equal(sends.length, 1);
  await click("核对实盘与保护单");
  await page.getByText("实盘持仓与止损核对一致", { exact: true }).waitFor();
  assert.equal(await button("核对开仓").count(), 0);
  await page.getByText("止损已覆盖", { exact: true }).waitFor();
  await checkWidths("live-covered");
  await click("暂停开仓");
  await button("开仓已暂停").waitFor();
  await click("核对平仓");
  await click("预检实盘委托");
  await confirm.waitFor();
  assert(await confirm.isDisabled());
  await page.getByText(/市价全部平仓 · 只减仓/).waitFor();
  await page.getByRole("checkbox").check();
  await confirm.click();
  await page
    .getByRole("status")
    .getByText(/平仓已提交/)
    .or(page.getByRole("status").filter({ hasText: "平仓已提交" }))
    .first()
    .waitFor();
  assert.equal(sends.length, 2);
  await click("查看平仓进度");
  const closeKey = await page.getByLabel("搜索实盘标的").inputValue();
  assert(closeKey && !page.url().includes(closeKey));
  const closeRows = page.locator(".live-records article");
  assert.equal(await closeRows.count(), 1);
  assert((await closeRows.first().innerText()).includes(closeKey));
  assert.equal(await button("关闭操作结果").count(), 0);
  assert.equal(await page.getByText("查看损益明细", { exact: true }).count(), 0);
  await button("核对实盘与保护单").waitFor();
  await checkWidths("live-close-progress");
  await page.goBack();
  await page.locator('main[data-page="workbench"]').waitFor();
  assert.equal(await button("确认实盘下单").count(), 0);
  await page.goForward();
  await button("核对实盘与保护单").waitFor();
  assert.equal(await page.getByLabel("搜索实盘标的").inputValue(), closeKey);
  await click("核对实盘与保护单");
  await page.getByText(/仓位已核实关闭/).waitFor();
  const linked = page.getByText("查看损益明细", { exact: true });
  await linked.waitFor();
  assert.equal(await closeRows.count(), 2);
  assert.equal(await page.getByLabel("搜索实盘标的").inputValue(), closeKey);
  assert.equal(await button("核对实盘与保护单").count(), 0);
  await linked.click();
  await page.getByText("EXIT-1", { exact: true }).waitFor();
  await page.getByText("已核对 3 条 OKX 账单", { exact: true }).waitFor();
  await checkWidths("live-close-matched");
  await click("返回模拟盘");
  assert(!((await page.locator("main").innerText()).includes(closeKey)));
  await click("切换到 OKX 实盘");
  await page.getByLabel("搜索实盘标的").waitFor();
  assert.equal(await page.getByLabel("搜索实盘标的").inputValue(), "");
  await page.goBack();
  await page.locator('main[data-page="workbench"]').waitFor();
  await page.getByText(/仓位已核实关闭/).waitFor();
  await page.getByText(/平仓均价.+净损益 -?\d+\.\d{2,8} USDT/).waitFor();
  await page.getByText(/上次对账.+北京时间/).waitFor();
  assert.equal(await button("核对平仓").count(), 0);
  assert.equal(await button("核对开仓").count(), 0);
  const visibleIds = page.locator(".live-records article code:visible");
  assert.equal(await visibleIds.filter({ hasText: /^DEMO-CLOSE-2$/ }).count(), 1);
  assert.equal(await visibleIds.filter({ hasText: /^DEMO-1$/ }).count(), 1);
  await checkWidths("live-closed");
  await page.getByText("查看损益明细", { exact: true }).click();
  await page.getByText("OPEN-1", { exact: true }).waitFor();
  await page.getByText("EXIT-1", { exact: true }).waitFor();
  await page.getByText("已核对 3 条 OKX 账单", { exact: true }).waitFor();
  await checkWidths("live-bills");
  await page.getByText(/负数为支出/).waitFor();
  assert(!page.url().includes("ticket"));
  assert.deepEqual(errors, []);
  assert.equal(sends.length, 2);
  console.log(
    "Chrome verified live manual confirmation, cancel, repeated click, protection, close and isolation on fake gateway",
  );
} finally {
  await browser.close();
}
