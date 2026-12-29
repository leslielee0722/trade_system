// All API and report responses are fabricated. Never connect to the trading server.
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { chromium } from "playwright-core";
import { base, interceptTerminal } from "./terminal-fixtures.mjs";

const api = base + "/api/strategy/pools74";
const at = "2026-12-28T22:00:00Z";
const demo = {
  version: "7.4", mode: "shadow", execution_version: "v3.2-okx-rolling",
  as_of: at, status: "ready", message: "",
  books: ["reference", "wait", "once", "cn"].map(id => ({
    id, label: id, currency: id === "cn" ? "CNY" : "USDT", initial: id === "cn" ? 200000 : 65000,
    equity: {wait: 68250, cn: 170000, once: 65000, reference: null}[id],
    drawdown_pct: {wait: 1.75, cn: 25, once: 0, reference: null}[id],
    gross_pct: {wait: 88.23, cn: 0, once: 0, reference: null}[id],
    positions: {wait: 2, cn: 0, once: 0, reference: null}[id],
    notice: id === "cn" ? "已跳过启动前的开盘机会" : undefined,
    halted: id === "cn", as_of: id === "cn" ? "2026-12-28" : at,
    signals: id === "wait" ? [
      {market:"BTC", symbol:"BTC-USDT-SWAP", action:"ADD", side:"SHORT", reason:"盈利达到 1R，追加一级"},
      {market:"US_STOCK", symbol:"SAMPLE-USDT-SWAP", action:"EXIT", side:"LONG", reason:"合成退出记录"},
    ] : [],
  })),
};

const browser = await chromium.launch({ channel: "chrome" });
try {
  const page = await browser.newPage({ viewport: {width:1440,height:900} });
  page.setDefaultTimeout(6_000);
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  await interceptTerminal(page, errors);
  let payload = demo;
  await page.route("**/api/research/latest", route => route.fulfill({status: 404, json:{}}));
  await page.route(api, route => {
    if (route.request().method() !== "GET") errors.push("Unexpected forward operation");
    return payload ? route.fulfill({json: payload}) : route.fulfill({status:503, json:{}});
  });
  await page.context().route(api + "/report", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock historical report</h1>"});
  });
  const panel = page.getByRole("region", {name:"双池前向模拟 7.4"});
  const rows = panel.locator("details");
  const refresh = panel.getByRole("button", {name:"刷新模拟"});
  const report = panel.getByRole("link", {name:"历史回测看板"});
  await page.goto(base + "/?page=research");
  await panel.getByText("已更新", {exact:true}).waitFor();
  await page.getByText(/尚未生成研究回测批次/).waitFor();
  assert.equal(await panel.getByRole("button").count(), 1);
  assert.equal(await rows.count(), 4);
  const text = n => rows.nth(n).locator("summary").textContent();
  assert.match(await text(0), /已停机.*CNY.*170,000.00.*−15.00%.*−25.00%/);
  assert.match(await text(1), /10 日.*40 日.*USDT.*68,250.00.*\+5.00%.*−1.75%.*88.23%/);
  assert.match(await text(2), /追加一次.*0.00%.*0.00%/);
  assert.match(await text(3), /追加两次.*—.*—/);
  assert.match(await panel.textContent(), /2026-12-29 06:00:00 北京时间/);
  const selection = rows.nth(1).locator("summary");
  await selection.press("Enter");
  await rows.nth(1).getByText("空头 · 追加").waitFor();
  assert.match(await rows.nth(1).textContent(), /65,000 USDT.*BTC-USDT-SWAP.*1R.*SAMPLE-USDT-SWAP/);
  await rows.nth(0).locator("summary").press("Space");
  await rows.nth(0).getByText("本次记录中没有模拟信号。").waitFor();
  await rows.nth(0).getByText("已跳过启动前的开盘机会").waitFor();
  assert.equal(await rows.nth(0).locator("time").textContent(), "2026-12-28");
  const screens = process.env.TERMINAL_SCREENSHOTS;
  if (screens) await mkdir(screens, {recursive:true});
  for (const w of [1440, 1024, 961, 768, 621, 390, 320]) {
    await page.setViewportSize({width:w,height:930});
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert(await panel.evaluate(el => document.documentElement.scrollWidth <= innerWidth &&
      [...el.querySelectorAll("summary, summary > span, .btn")].every(n => n.scrollWidth <= n.clientWidth + 1)),
      "Overflow at " + w);
    if (screens && [1440,390,320].includes(w)) {
      await panel.screenshot({path:screens+"/pools74-"+w+".png", animations:"disabled"});
    }
  }

  async function update(value,label) {
    payload = value;
    await refresh.click();
    await panel.getByText(label,{exact:true}).waitFor();
  }
  await update({...demo,status:"partial",books:demo.books.slice(1,2),message:"缺少沪深行情"}, "数据不全");
  assert.equal(await rows.count(), 1);
  assert.match(await panel.textContent(), /缺少沪深行情/);
  await update({...demo,status:"stale",message:"保留上次记录"}, "数据已过期");
  assert.equal(await rows.count(), 4);
  await update({...demo,status:"error",message:"无法完成本次核算"}, "模拟异常");
  assert.equal(await rows.count(), 0);
  await update({...demo,status:"waiting",as_of:null,books:[]}, "等待数据");
  assert.equal(await panel.locator("time").count(), 0);
  assert.equal(await rows.count(), 0);
  for (const invalid of [{...demo,mode:"live"},{...demo,books:[demo.books[0],demo.books[0]]},
    {...demo,books:[{...demo.books[0],currency:"CNY"}]},null]) {
    await update(invalid,"读取失败");
    assert.equal(await rows.count(), 0);
    await update(demo,"已更新");
  }
  await update(null,"读取失败");
  const [tab] = await Promise.all([page.waitForEvent("popup"), report.click()]);
  await tab.getByRole("heading", {name:"Mock historical report"}).waitFor();
  assert.equal(tab.url(), api + "/report");
  assert(await tab.evaluate(() => window.opener === null));
  await tab.close();
  assert.deepEqual(errors, []);
  console.log("Verified 7.4 read-only research, isolated balances, signal details, stale/error handling, report and seven widths.");
} finally {
  await browser.close();
}
