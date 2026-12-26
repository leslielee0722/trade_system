// Called by the isolated AS01 round trip. Serve all pages and data through FastAPI.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { chromium } from "playwright-core";

const port = Number(process.argv[2]);
assert(Number.isInteger(port) && port > 0 && port <= 65535);
const origin = "http://127.0.0.1:" + port;
const password = readFileSync(0, "utf8");
assert(password.length > 0);
const browser = await chromium.launch({ channel: "chrome" });
try {
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin !== origin) return route.abort();
    if (req.method() !== "GET" && url.pathname !== "/api/auth/login") {
      errors.push("Unexpected write " + url.pathname);
      return route.abort();
    }
    return route.continue();
  });
  await page.goto(origin + "/");
  await page.getByLabel("用户名").fill("paper-test");
  await page.getByLabel("密码").fill(password);
  await page.getByRole("button", { name: "验证并登录" }).click();
  await page.getByRole("navigation").getByRole("button", { name: "持仓与订单", exact: true }).click();

  const panel = page.locator("details.credit-paper");
  const account = page.waitForResponse(origin + "/api/credit-paper");
  const automation = page.waitForResponse(origin + "/api/credit-paper/automation?venue=AS01");
  await panel.locator(":scope > summary").click();
  const { orders, positions } = await (await account).json();
  const { records } = await (await automation).json();
  assert.equal(positions.length, 0);
  assert.deepEqual(orders.map(order => order.side), ["sell", "buy"]);
  const history = panel.locator("details");
  await history.locator("summary").click();
  await panel.getByText("模拟持仓 · 0", { exact: true }).waitFor();
  const filled = records.filter(row => row.venue === "AS01" && row.status === "filled");
  assert.equal(filled.length, 2);
  for (const order of orders) {
    const record = filled.find(row => row.detail.order.order_id === order.order_id);
    assert.equal(record.action, order.side);
    assert.equal(order.status, "filled");
    const side = order.side === "buy" ? "普通买入" : "普通卖出";
    const line = history.locator("p").filter({ hasText: record.symbol }).filter({ hasText: side })
      .filter({ hasText: "成交" });
    await line.waitFor();
    assert((await line.innerText()).includes(order.qty + " 股 @ " + order.price));
    await panel.locator("h3 ~ p").filter({ hasText: order.trade_date }).filter({ hasText: order.code })
      .filter({ hasText: side + " " + order.qty + " 股" }).filter({ hasText: "成交 ¥" + order.price }).waitFor();
  }
  await page.getByRole("button", { name: "模拟执行", exact: true }).click();
  const activity = page.getByRole("region", { name: "模拟执行记录" });
  await activity.getByText("仅显示符合条件的最近 60 条自动记录。").waitFor();
  assert.equal(await activity.locator("details").count(), 60);
  assert.equal(await activity.getByText("已成交").count(), 0);
  await activity.getByLabel("搜索模拟标的").fill("600036");
  await activity.getByText("已成交").first().waitFor();
  assert.equal(await activity.getByText("已成交").count(), 2);
  assert(!page.url().includes("600036"));
  await activity.getByRole("button", { name: "清除筛选" }).click();
  await activity.getByRole("button", { name: "A 股", exact: true }).click();
  for (const order of orders) {
    const side = order.side === "buy" ? "买入" : "卖出";
    const row = activity.locator("details").filter({ hasText: side }).filter({ hasText: order.order_id });
    const summary = row.locator("summary");
    await summary.waitFor();
    assert((await summary.innerText()).includes(order.qty + " 股 · 成交价 ¥" + order.price));
    await summary.click();
    await row.getByText("委托号　" + order.order_id, { exact: true }).waitFor();
    assert(!page.url().includes(order.order_id));
  }
  assert.deepEqual(errors, []);
  console.log("Chrome verified login, AS01 closed position, both orders and automatic records behind 65 OKX checks");
} finally {
  await browser.close();
}
