// All API and report responses are fabricated. Never connect to the trading server.
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { chromium } from "playwright-core";
import { base, interceptTerminal } from "./terminal-fixtures.mjs";

const api = base + "/api/strategy/pools74";
const at = "2026-12-28T22:00:00Z";
const wait = {
  plan:"wait", with_us:67500.75, without_us:66300, net:1200.75, closed:-13.25,
  us_direct:1500.5, btc_change:-350, commodity_change:50.25, us_opens:5, us_closed:2, halted:false,
};
const once = {
  plan:"once", with_us:58000, without_us:59000, net:-1000, closed:0,
  us_direct:-1200, btc_change:200, commodity_change:0, us_opens:2, us_closed:0, halted:true,
};
const empty = {
  plan:"wait", with_us:65000, without_us:65000, net:0, closed:0,
  us_direct:0, btc_change:0, commodity_change:0, us_opens:0, us_closed:0, halted:false,
};
const study = {
  start:"2026-12-12T09:30:26.380001+00:00", as_of:at, initial:65000, currency:"USDT",
  pairs:[once,wait], // deliberate reverse order
};
const demo = {
  us_study:study,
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
  // Allow a separate release preview without writing over this checkout's dist.
  if (process.env.POOLS_UI_DIST) {
    await page.route(url => url.origin === base && /^\/(assets\/[\w.-]+|yc\.svg)?$/.test(url.pathname), route => {
      const { pathname } = new URL(route.request().url());
      return route.fulfill({path: process.env.POOLS_UI_DIST + (pathname === "/" ? "/index.html" : pathname)});
    });
  }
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
  await page.context().route(api + "/report79", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.9 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.9 report</h1>"});
  });
  await page.context().route(api + "/report710", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.10 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.10 report</h1>"});
  });
  await page.context().route(api + "/report736", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.36 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.36 report</h1>"});
  });
  await page.context().route(api + "/report731", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.31 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.31 report</h1>"});
  });
  await page.context().route(api + "/report727", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.27 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.27 report</h1>"});
  });
  await page.context().route(api + "/report723", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.23 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.23 report</h1>"});
  });
  await page.context().route(api + "/report718", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.18 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.18 report</h1>"});
  });
  await page.context().route(api + "/report715", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.15 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.15 report</h1>"});
  });
  await page.context().route(api + "/report713", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.13 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.13 report</h1>"});
  });
  await page.context().route(api + "/report711", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.11 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.11 report</h1>"});
  });
  await page.context().route(api + "/report78", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.8 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.8 report</h1>"});
  });
  await page.context().route(api + "/report77", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.7 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.7 report</h1>"});
  });
  await page.context().route(api + "/report76", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.6 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.6 report</h1>"});
  });
  await page.context().route(api + "/report75", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.5 report operation");
    return route.fulfill({contentType:"text/html",body:"<h1>Mock 7.5 report</h1>"});
  });
  await page.context().route(api + "/archive752", route => {
    if (route.request().method() !== "GET") errors.push("Unexpected 7.52 archive operation");
    return route.fulfill({contentType:"text/plain; charset=utf-8",body:"# 7.52 单因素收益研究与停机归因"});
  });
  const panel = page.getByRole("region", {name:"双池前向模拟 7.4"});
  const rows = panel.locator("details");
  const refresh = panel.getByRole("button", {name:"刷新模拟"});
  const report = panel.getByRole("link", {name:"历史回测看板"});
  const checkReports = async () => {
    const links = panel.getByRole("link");
    const paths = await links.evaluateAll(nodes => nodes.map(link => link.href).sort());
    assert.deepEqual(paths, ["","710","711","713","715","718","723","727","731","736","75","76","77","78","79"].map(id => api + "/report" + id).concat(api + "/archive752").sort());
  };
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
  const section = panel.getByRole("region",{name:"7.5 · 美股增量"});
  const comparisons = section.getByRole("article");
  const report75 = section.getByRole("link",{name:"7.5 历史看板"});
  assert.equal(await comparisons.count(), 2);
  assert.match(await section.textContent(), /仅作观察.*65,000 USDT.*不可相加.*2026-12-12 17:30:26 北京时间/);
  assert.match(await comparisons.first().textContent(), /10 日.*美股开仓 5 次 · 已平 2 次/);
  assert.match(await comparisons.last().textContent(), /追加一次.*有方案停机.*已平 0 次/);
  assert.deepEqual(await comparisons.first().locator("dd").allTextContents(),
    ["67,500.75","66,300.00","+1,200.75","−13.25","+1,500.50","−350.00","+50.25"]);
  assert.deepEqual(await comparisons.last().locator("dd").allTextContents(),
    ["58,000.00","59,000.00","−1,000.00","0.00","−1,200.00","+200.00","0.00"]);
  const screens = process.env.TERMINAL_SCREENSHOTS;
  if (screens) await mkdir(screens, {recursive:true});
  for (const w of [1440, 1280, 1024, 961, 768, 720, 621, 450, 390, 320]) {
    await page.setViewportSize({width:w,height:930});
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert(await panel.evaluate(el => document.documentElement.scrollWidth <= innerWidth &&
      [...el.querySelectorAll("summary, summary > span, .btn, article, dl, dt, dd")].every(n => n.scrollWidth <= n.clientWidth + 1)),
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
  const capacity = panel.getByRole("region", {name:"7.6 · 成交容量核查"});
  const report76 = capacity.getByRole("link",{name:"7.6 历史看板"});
  const [depth] = await Promise.all([page.waitForEvent("popup"), report76.click()]);
  await depth.getByRole("heading", {name:"Mock 7.6 report"}).waitFor();
  assert.equal(depth.url(), api + "/report76");
  assert(await depth.evaluate(() => window.opener === null));
  await depth.close();
  const toggle = capacity.locator("summary");
  const audits = capacity.getByRole("article");
  await capacity.getByText("暂无成交容量核查记录。").waitFor(); // older backend
  const idle = {id:"FO", fills:0, hours:0, missing:0, above_one_pct:0, exceeds_hour:0, worst:null};
  const worst = {market:"BTC",symbol:"BTC-USDT-SWAP",at:"2026-12-28T21:00:00+00:00",
    notional:0.01234567,turnover:0.00000001,share_pct:123456700};
  const breach = {id:"wait", fills:9, hours:5, missing:2, above_one_pct:2, exceeds_hour:1, worst};
  const warning = {...breach,id:"once",exceeds_hour:0,worst:{...worst,notional:500,turnover:500,share_pct:100}};
  const threshold = {...warning,id:"reference",missing:0,above_one_pct:0,
    worst:{...worst,notional:500,turnover:50000,share_pct:1}};
  const unknown = {...idle,id:"WU",fills:1,hours:1,missing:1};
  const audit = (...books) => ({...demo,liquidity:{version:"7.6",as_of:at,books}});
  const complete = audit(idle,unknown,{...idle,id:"WO"},{...idle,id:"FU"},warning,threshold,breach);
  await update(complete,"模拟数量失真");
  assert.match(await capacity.innerText(), /123,456,700.00%.*BTC-USDT-SWAP.*7.4 · 10 日/);
  assert.match(await capacity.innerText(), /不能视为可兑现收益/);
  assert.match(await capacity.innerText(), /缺少可靠成交额.*未计入占比/);
  assert.match(await capacity.innerText(), /1% 仅作提醒.*不可相加/);
  assert.equal(await audits.count(), 0);
  await toggle.press("Enter");
  await audits.first().waitFor();
  assert.equal(await audits.count(), 7);
  assert.deepEqual(await audits.first().locator("dd").allTextContents(), ["5","2","2","1"]);
  assert.match(await audits.first().textContent(), /9 笔.*模拟 0.01234567 \/ OKX 0.00000001 USDT.*2026-12-29 05:00:00 北京时间/);
  assert.match(await audits.nth(1).textContent(), /最高 100.00%/);
  assert.match(await audits.nth(2).textContent(), /最高 1.00%/);
  assert.match(await audits.nth(3).textContent(), /10 日试仓 · 含美股.*无法核查占比/);
  assert.match(await audits.last().textContent(), /追加一次 · 暂停美股.*尚无模拟成交/);
  for (const w of [1440, 1024, 961, 768, 621, 390, 320]) {
    await page.setViewportSize({width:w,height:930});
    assert(await capacity.evaluate(el => document.documentElement.scrollWidth <= innerWidth &&
      [...el.querySelectorAll("p, summary, article, dl, dt, dd, div")].every(n => n.scrollWidth <= n.clientWidth + 1)),
      "Capacity overflow at " + w);
    if (screens && [1440,390,320].includes(w)) {
      // Fit the full expansion between the fixed mobile header and bottom navigation.
      await page.setViewportSize({width:w, height:Math.ceil((await capacity.boundingBox()).height) + 360});
      await capacity.evaluate(el => el.scrollIntoView({block:"center"}));
      await capacity.screenshot({path:screens+"/pools76-"+w+".png", animations:"disabled"});
    }
  }
  await page.setViewportSize({width:320,height:930});
  await toggle.press("Space");
  assert.equal(await audits.count(), 0);
  await update(audit(warning),"占比超 1%");
  assert.doesNotMatch(await capacity.innerText(), /模拟数量失真|可兑现收益/);
  await update(audit(threshold),"1.00%");
  assert.doesNotMatch(await capacity.innerText(), /占比超 1%|模拟数量失真|安全/);
  if (screens) {
    await page.setViewportSize({width:1440,height:900});
    await toggle.click();
    await capacity.evaluate(el => el.scrollIntoView({block:"center"}));
    await capacity.screenshot({path:screens+"/pools76-normal.png", animations:"disabled"});
    await toggle.click();
    await page.setViewportSize({width:320,height:930});
  }
  const near = {...warning, worst:{...warning.worst,notional:5.00001,share_pct:1.000002}};
  await update(audit(near),"> 1%");
  await update(audit({...breach,worst:{...warning.worst,notional:500.00001,share_pct:100.000002}}),"> 100%");
  assert.match(await capacity.innerText(), /模拟数量失真/);
  await toggle.press("Enter");
  assert.match(await audits.first().textContent(), /模拟 500.00001 \/ OKX 500.00 USDT/);
  await toggle.press("Space");
  await update(audit({...threshold,worst:{...threshold.worst,share_pct:1.0000000000000002}}),"1.00%");
  assert.doesNotMatch(await capacity.innerText(), /占比超 1%|模拟数量失真/);
  await update(audit(unknown),"缺少可靠成交额，暂时无法核查占比。");
  assert.doesNotMatch(await capacity.innerText(), /最高可核占比|安全/);
  await update(audit(idle),"尚无模拟成交，无法判断成交容量。");
  assert.doesNotMatch(await capacity.innerText(), /最高可核占比|安全/);
  await update(audit(),"暂无成交容量核查记录。");
  assert.equal(await toggle.count(), 0);
  await update({...complete,us_study:{...study,pairs:[wait]}},"已隐藏未通过核验的容量数据。");
  assert.equal(await comparisons.count(), 0);
  await toggle.press("Enter");
  assert.equal(await audits.count(), 3);
  assert.doesNotMatch(await capacity.textContent(), /7.5 ·/);
  await update({...complete,status:"partial",us_study:undefined},"本次没有可核验的美股对照数据。");
  assert.equal(await audits.count(), 3);
  await update({...complete,status:"stale"},"容量核查已过期，以下仅为上次记录。");
  assert.equal(await audits.count(), 7);
  const invalidRows = [
    {...breach,missing:6}, {...breach,exceeds_hour:0}, {...breach,fills:"9"},
    {...breach,id:"cn"}, {...breach,worst:null},
    ...[{at}, {turnover:0}, {notional:null}, {share_pct:1}, {at:"2026-12-28T21:00:00"}]
      .map(fields => ({...breach,worst:{...worst,...fields}})),
  ];
  for (const bad of [audit(breach,breach), ...invalidRows.map(row => audit(row)),
    {...demo,liquidity:{...complete.liquidity,version:"7.4"}}]) {
    await update(bad,"已隐藏未通过核验的容量数据。");
    assert.equal(await toggle.count(), 0);
    assert.equal(await comparisons.count(), 2);
    assert.equal(await rows.count(), 4);
    await update(demo,"暂无成交容量核查记录。");
  }
  const limited = panel.getByRole("region",{name:"7.7 · 小时限量对照"});
  await limited.getByText("尚无限量对照记录。").waitFor();
  const report77 = limited.getByRole("link",{name:"7.7 历史看板"});
  const [exits] = await Promise.all([page.waitForEvent("popup"), report77.click()]);
  await exits.getByRole("heading", {name:"Mock 7.7 report"}).waitFor();
  assert.equal(exits.url(), api + "/report77");
  assert(await exits.evaluate(() => window.opener === null));
  await exits.close();
  await checkReports();
  const report79 = limited.getByRole("link",{name:"7.9 滚仓归因",exact:true});
  assert.equal(await page.locator('a[href="/api/strategy/pools74/report79"]').count(),1);
  assert.equal(await report79.getAttribute("aria-describedby"),"pools79-history");
  assert.equal(await limited.locator("#pools79-history").innerText(),"历史模拟");
  assert.equal(await report79.getAttribute("rel"),"noopener noreferrer");
  await report77.focus();
  await page.keyboard.press("Tab");
  assert(await report79.evaluate(link => document.activeElement === link));
  const [history79] = await Promise.all([page.waitForEvent("popup"), page.keyboard.press("Enter")]);
  await history79.getByRole("heading", {name:"Mock 7.9 report"}).waitFor();
  assert.equal(history79.url(), api + "/report79");
  assert(await history79.evaluate(() => window.opener === null));
  await history79.close();
  const report710 = limited.getByRole("link",{name:"7.10 首级预算",exact:true});
  assert.equal(await page.locator('a[href="/api/strategy/pools74/report710"]').count(),1);
  assert.equal(await report710.getAttribute("aria-describedby"),"pools710-history");
  assert.equal(await limited.locator("#pools710-history").innerText(),"历史模拟");
  assert.equal(await report710.getAttribute("rel"),"noopener noreferrer");
  await report79.focus();
  await page.keyboard.press("Tab");
  assert(await report710.evaluate(link => document.activeElement === link));
  const [history710] = await Promise.all([page.waitForEvent("popup"), page.keyboard.press("Enter")]);
  await history710.getByRole("heading", {name:"Mock 7.10 report"}).waitFor();
  assert.equal(history710.url(), api + "/report710");
  assert(await history710.evaluate(() => window.opener === null));
  await history710.close();
  const report711 = limited.getByRole("link",{name:"7.11 成交时点",exact:true});
  assert.equal(await page.locator('a[href="/api/strategy/pools74/report711"]').count(),1);
  assert.equal(await report711.getAttribute("aria-describedby"),"pools711-history");
  assert.equal(await limited.locator("#pools711-history").innerText(),"历史模拟");
  assert.equal(await report711.getAttribute("rel"),"noopener noreferrer");
  await report710.focus();
  await page.keyboard.press("Tab");
  assert(await report711.evaluate(link => document.activeElement === link));
  const [history711] = await Promise.all([page.waitForEvent("popup"), page.keyboard.press("Enter")]);
  await history711.getByRole("heading", {name:"Mock 7.11 report"}).waitFor();
  assert.equal(history711.url(), api + "/report711");
  assert(await history711.evaluate(() => window.opener === null));
  await history711.close();
  const unfilled = {equity:65000,closed:0,dd_pct:0,fees:0,funding:0,adds:0,fills:0,
    waiting:0,queued_usdt:0,longest_hours:0,partial_fills:0,halted:false};
  const book77 = (id, equity, closed, extra={}) => ({...unfilled,id,equity,closed,fills:6,fees:3.5,
    funding:-1.25,dd_pct:2.1,adds:id.startsWith("W0") ? 0 : 1,...extra});
  const limitedStudy = {
    version:"7.7",start:study.start,as_of:at,initial:65000,currency:"USDT",limit_pct:1,
    books:[
      book77("FB",64800,-300),book77("W1U",65800,500),book77("WO",66100,100,{longest_hours:32}),
      book77("W0O",65700,0),book77("FO",64200,-500,{halted:true,dd_pct:14.25}),
      book77("WB",66400,-100),book77("W0U",66000,200),book77("FU",65000,-200),
      book77("W1O",65950,-10),book77("WU",67000.75,350,{adds:2,waiting:2,queued_usdt:1700.25,longest_hours:7,partial_fills:3}),
    ],
  };
  const limitedData = {...complete,depth_study:limitedStudy};
  const idleStudy = {...limitedStudy, books:limitedStudy.books.map(({id}) => ({id,...unfilled}))};
  const ledgers = limited.locator(".depth77-book");
  const diagnostics = limited.locator("summary");
  const primary = limited.locator(".depth77-primary");
  const extended = limited.locator(".depth77-more");
  const compare = (a, label) => a.getByRole("article",{name:label,exact:true});
  const range = limited.getByRole("group",{name:"BTC 方案对照范围"});
  const include = range.getByRole("button",{name:"含美股"});
  const exclude = range.getByRole("button",{name:"暂停美股"});
  await update(limitedData, "试仓组净差 · USDT");
  assert.match(await limited.innerText(), /商品和美股.*1%.*BTC 不受此限.*65,000 USDT.*不可相加/);
  assert.match(await limited.innerText(), /2026-12-12 17:30:26 北京时间/);
  assert.match(await limited.textContent(), /最大日末回撤.*FO · 14.25%.*1 组排队.*WU · 2 笔 · 1,700.25 USDT.*WO · 32 小时/);
  assert.match(await limited.innerText(), /已停机 · FO/);
  assert.equal(await limited.getByRole("link").count(), 4);
  await checkReports();
  assert.equal(await report77.getAttribute("href"), "/api/strategy/pools74/report77");
  assert.equal(await include.getAttribute("aria-pressed"),"true");
  assert.match(await compare(primary,"BTC 滚仓").textContent(),/WU − W0U.*权益差.*\+1,000.75.*完整周期差.*\+150.00/);
  assert.match(await compare(primary,"加入商品").textContent(),/WO − WB.*−300.00.*\+200.00/);
  assert.match(await compare(primary,"加入美股").textContent(),/WU − WO.*\+900.75.*\+250.00/);
  await include.focus();
  await page.keyboard.press("Tab");
  assert(await exclude.evaluate(el => document.activeElement === el));
  await page.keyboard.press("Space");
  assert.equal(await exclude.getAttribute("aria-pressed"),"true");
  assert.equal(await include.getAttribute("aria-pressed"),"false");
  assert.match(await compare(primary,"BTC 滚仓").textContent(),/WO − W0O.*\+400.00.*\+100.00/);
  await page.keyboard.press("Tab");
  assert(await diagnostics.evaluate(el => document.activeElement === el));
  await page.keyboard.press("Enter");
  await extended.waitFor();
  assert.equal(await ledgers.count(),10);
  assert.deepEqual(await ledgers.first().locator("dd").allTextContents(),
    ["67,000.75","+350.00","2.10%","1,700.25","2","7 小时","3","6","2","3.50","−1.25"]);
  assert.match(await compare(extended,"试仓与突破").textContent(),/WO − FO.*\+1,900.00.*\+600.00/);
  assert.match(await compare(extended,"第二级追加").textContent(),/WO − W1O.*\+150.00.*\+110.00/);
  assert.match(await compare(extended,"第一级追加").textContent(),/W1O − W0O.*\+250.00.*−10.00/);
  assert.match(await compare(extended,"突破组加入商品").textContent(),/FO − FB.*−600.00.*−200.00/);
  assert.match(await compare(extended,"突破组加入美股").textContent(),/FU − FO.*\+800.00.*\+300.00/);
  await include.press("Enter");
  assert.match(await compare(extended,"试仓与突破").textContent(),/WU − FU.*\+2,000.75.*\+550.00/);
  assert.match(await compare(extended,"第二级追加").textContent(),/WU − W1U.*\+1,200.75.*−150.00/);
  assert.match(await compare(extended,"第一级追加").textContent(),/W1U − W0U.*−200.00.*\+300.00/);
  const feeRegion = limited.getByRole("region",{name:"亏损且高资金费退出"});
  assert.equal(await feeRegion.count(),0); // Ten-book preview remains readable.
  const premium = [
    book77("DO",64100,-400,{fee_signals:1}),
    book77("DU",65000,-200,{fee_signals:0}),
    book77("NO",66200,210,{fee_signals:2}),
    book77("NU",66750.75,610,{fee_signals:3}),
  ];
  const withFees = books => ({...complete,depth_study:{...limitedStudy,books:[...books,...limitedStudy.books]}});
  await update(withFees(premium),"方案拆分与各账明细（14）");
  assert.equal(await ledgers.count(),14);
  assert.match(await feeRegion.innerText(),/待验证/);
  assert.match(await feeRegion.innerText(),/净付资金费超过.*0.22%（22 基点）.*不高于零.*01:00 UTC.*盈利仓保留/);
  const trial=compare(feeRegion,"试仓组"), breakout=compare(feeRegion,"突破组");
  assert.match(await trial.textContent(), /触发 3 次.*NU − WU.*−250.00.*\+260.00/);
  assert.match(await breakout.textContent(), /触发 0 次.*DU − FU.*尚未触发，暂无可判断样本/);
  assert.equal(await breakout.locator("dd").count(),0);
  await exclude.press("Space");
  assert.match(await trial.textContent(), /触发 2 次.*NO − WO.*\+100.00.*\+110.00/);
  assert.match(await breakout.textContent(), /触发 1 次.*DO − FO.*−100.00.*\+100.00/);
  await include.press("Enter");
  assert.match(await ledgers.nth(10).textContent(),/NU.*触发 3 次/);
  const timed = [
    book77("TO",66300,210,{time_signals:2}),
    book77("TU",65100,210,{time_signals:1}),
    book77("AO",66200,210,{time_signals:0}),
    book77("AU",67750.75,610,{time_signals:3}),
  ];
  await update(withFees([...premium,...timed]),"方案拆分与各账明细（18）");
  assert.equal(await ledgers.count(),18);
  const timeRegion=limited.getByRole("region",{name:"持仓满八天未盈利退出"});
  assert.match(await timeRegion.innerText(), /首仓日.*8 天.*不高于零.*01:00 UTC.*追加不重置天数/);
  const timer=compare(timeRegion,"试仓组");
  assert.match(await timer.textContent(),/触发 3 次.*AU − WU.*\+750.00.*\+260.00/);
  await exclude.press("Enter");
  assert.match(await timer.textContent(),/触发 0 次.*AO − WO.*尚未触发/);
  assert.equal(await timer.locator("dd").count(),0);
  assert.match(await compare(timeRegion,"突破组").textContent(), /TO − FO/);
  await include.press("Space");
  for (const w of [1440,1280,1024,961,870,768,621,540,450,390,360,320]) {
    await page.setViewportSize({width:w,height:930});
    assert(await report79.isVisible());
    assert(await limited.locator("#pools79-history").isVisible());
    const rect79 = await report79.boundingBox();
    assert(rect79.x >= 0 && rect79.x + rect79.width <= w && rect79.height >= (w <= 450 ? 44 : 32));
    assert(await report710.isVisible());
    assert(await limited.locator("#pools710-history").isVisible());
    const rect710 = await report710.boundingBox();
    assert(rect710.x >= 0 && rect710.x + rect710.width <= w && rect710.height >= (w <= 450 ? 44 : 32));
    assert(await report711.isVisible());
    assert(await limited.locator("#pools711-history").isVisible());
    const rect711 = await report711.boundingBox();
    assert(rect711.x >= 0 && rect711.x + rect711.width <= w && rect711.height >= (w <= 450 ? 44 : 32));
    const errors77 = await limited.evaluate(el =>
      [...el.querySelectorAll("p, summary, article, dl, dt, dd, div, button, strong, a")]
        .filter(n => n.scrollWidth > n.clientWidth + 1)
        .map(n => n.outerHTML.slice(0,100)));
    assert.deepEqual(errors77,[], "Depth overflow at " + w + JSON.stringify(errors77));
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    if (screens && [1440,768,390,320].includes(w)) {
      if (w === 1440) {
        await page.setViewportSize({width:w,height:Math.ceil((await limited.boundingBox()).height)+360});
        await limited.evaluate(el => el.scrollIntoView({block:"center"}));
        await limited.screenshot({path:screens+"/pools77-details.png", animations:"disabled"});
      }
      await diagnostics.press("Space");
      assert.equal(await limited.getByRole("article").count(),7);
      await page.setViewportSize({width:w,height:Math.ceil((await limited.boundingBox()).height)+360});
      await limited.evaluate(el => el.scrollIntoView({block:"center"}));
      await limited.screenshot({path:screens+"/pools77-"+w+".png", animations:"disabled"});
      await diagnostics.press("Enter");
    }
  }
  await diagnostics.press("Space");
  await update(withFees([...premium,...timed.slice(0,3),{...timed[3],time_signals:-1}]),
    "部分限量账缺失或未通过核验，以下仅统计有效账。");
  assert.match(await timer.textContent(),/缺少可核数据/);
  assert.match(await trial.textContent(),/触发 3 次/);
  await update(withFees(premium),"方案拆分与各账明细（14）");
  for (const fee_signals of [-1,1.2,7,"1",null]) {
    await update(withFees([...premium.slice(0,3),{...premium[3],fee_signals}]),
      "部分限量账缺失或未通过核验，以下仅统计有效账。");
    assert.match(await trial.textContent(),/缺少可核数据/);
    assert.match(await compare(primary,"BTC 滚仓").textContent(),/\+1,000.75/);
    await update(withFees(premium),"方案拆分与各账明细（14）");
  }
  await update(withFees([...premium.slice(0,3),{...premium[3],fee_signals:undefined}]),"未提供触发次数，暂不比较");
  assert.equal(await trial.locator("dd").count(),0);
  await update({...limitedData,depth_study:{...idleStudy,books:[...idleStudy.books,
    ...premium.map(({id}) => ({...unfilled,id,fee_signals:0}))]}},"尚未触发，暂无可判断样本。");
  assert.equal(await primary.count(),0);
  await update({...limitedData,depth_error:true},"限量对照本期延后，其他监测独立更新。");
  assert.equal(await limited.getByRole("article").count(),0);
  assert.match(await capacity.innerText(),/模拟数量失真/);
  await update({...limitedData,depth_study:idleStudy},"限量对照尚无模拟成交，暂不能判断增收。");
  assert.equal(await limited.getByRole("button").count(),0);
  assert.doesNotMatch(await limited.innerText(),/权益差|正值表示|增加收益/);
  await update({...limitedData,as_of:"2026-12-28T22:30:00Z",depth_study:{...idleStudy,start:"2026-12-28T22:21:22Z"}},
    "限量对照启动后首个小时尚未收盘。");
  await update({...limitedData,status:"stale"},"限量对照已过期，以下仅为上次记录。");
  await update({...limitedData,status:"partial"},"部分数据未更新，请核对限量对照的截止时间。");
  for (const fields of [{version:"7.8"},{currency:"CNY"},{limit_pct:2},{initial:64000},{start:"bad"},
    {as_of:"2026-12-28T22:01:00Z"},{as_of:"2026-12-28T23:00:00Z"},{books:[]},{books:null}]) {
    await update({...limitedData,depth_study:{...limitedStudy,...fields}},"限量对照数据未通过核验，已隐藏本次差额。");
    assert.equal(await primary.count(),0);
    assert.equal(await comparisons.count(),2);
    assert.match(await capacity.innerText(),/模拟数量失真/);
    await update(limitedData,"试仓组净差 · USDT");
  }
  const good = limitedStudy.books.slice(0,-1);
  const target = limitedStudy.books.at(-1);
  for (const invalid of [[], [target,target], [null], ...[{funding:null},{id:"bad"},{fills:0},{dd_pct:-1},{waiting:-1},
    {queued_usdt:-1},{longest_hours:1.5},{equity:"1"},{fees:-1},{partial_fills:7},{adds:7},{halted:0}]
    .map(fields => [{...target,...fields}])]) {
    await update({...limitedData,depth_study:{...limitedStudy,books:[...good,...invalid]}},
      "部分限量账缺失或未通过核验，以下仅统计有效账。");
    assert.match(await compare(primary,"加入美股").innerText(),/缺少可核数据/);
    assert.match(await compare(primary,"加入商品").textContent(),/−300.00/);
    assert.match(await capacity.innerText(),/模拟数量失真/);
    await update(limitedData,"方案拆分与各账明细（10）");
  }
  const combo = panel.getByRole("region",{name:"7.8 · 试仓减半与商品月选"});
  await combo.getByText("尚无组合对照记录。").waitFor();
  const report78 = combo.getByRole("link",{name:"7.8 历史看板"});
  const [history78] = await Promise.all([page.waitForEvent("popup"), report78.click()]);
  await history78.getByRole("heading", {name:"Mock 7.8 report"}).waitFor();
  assert.equal(history78.url(), api + "/report78");
  assert(await history78.evaluate(() => window.opener === null));
  await history78.close();
  const book78 = (id, equity, closed, probe_cuts, cm_opens, dd_pct) =>
    book77(id,equity,closed,{fills:12,probe_cuts,cm_opens,dd_pct});
  const combos = [
    book78("HMO",65000,0,0,0,1),book78("OMO",65000,0,0,0,1),
    book78("HCO",64800,-50,1,0,2),book78("OCO",65000,0,0,0,1),
    book78("HMU",67750.75,-80,1,2,4.55),book78("OMU",67300,120,0,1,5.85),
    book78("HCU",66900,300,2,3,4.5),book78("OCU",67000,100,0,3,5.5),
  ];
  const withCombo = (books, fields={}) => ({...withFees([...premium,...timed]),
    combo_study:{...limitedStudy,version:"7.8",books,...fields}});
  const summary78 = combo.locator("summary");
  const group78 = combo.getByRole("group",{name:"组合对照范围"});
  const withUs = group78.getByRole("button",{name:"含美股",exact:true});
  const noUs = group78.getByRole("button",{name:"暂停美股",exact:true});
  const hm = compare(combo,"两项同时改"), hc = compare(combo,"仅试仓减半"), om = compare(combo,"仅商品月选");
  const rows78 = combo.locator(".combo78-book");
  const label78 = "规则与本组明细（4）";
  await update(withCombo(combos),label78);
  assert.match(await limited.innerText(), /商品和美股待退出.*1 组排队/s);
  assert.match(await combo.textContent(), /只读模拟.*北京时间.*USDT.*65,000 USDT.*不可相加/);
  assert.equal(await combo.getByRole("button").count(),2);
  assert.equal(await withUs.getAttribute("aria-pressed"),"true");
  assert.match(await hm.textContent(),/HMU − OCU.*减半 1 笔.*商品首仓 2 \/ 3 笔/);
  assert.deepEqual(await hm.locator("dd").allTextContents(),["+750.75","−180.00","−0.95"]);
  assert.equal(await hm.locator("dd").last().getAttribute("class"),"green");
  assert.deepEqual(await hc.locator("dd").allTextContents(),["−100.00","+200.00","−1.00"]);
  assert.deepEqual(await om.locator("dd").allTextContents(),["+300.00","+20.00","+0.35"]);
  assert.equal(await om.locator("dd").last().getAttribute("class"),"red");
  await withUs.focus();
  await page.keyboard.press("Tab");
  assert(await noUs.evaluate(el => document.activeElement === el));
  await page.keyboard.press("Space");
  assert.equal(await noUs.getAttribute("aria-pressed"),"true");
  assert.match(await hm.innerText(),/两项均无样本/);
  assert.match(await om.innerText(),/双方尚无商品首仓/);
  assert.equal(await hm.locator("dd").count(),0);
  assert.match(await hc.textContent(),/HCO − OCO.*−200.00.*−50.00.*\+1.00/);
  assert.equal(await include.getAttribute("aria-pressed"),"true");
  await page.keyboard.press("Tab");
  assert(await summary78.evaluate(el => document.activeElement === el));
  await page.keyboard.press("Enter");
  assert.equal(await rows78.count(),4);
  assert.match(await rows78.first().innerText(),/OCO/);
  await withUs.press("Enter");
  assert.match(await rows78.first().innerText(),/OCU/);
  assert.match(await rows78.last().textContent(),/HMU.*67,750.75.*−80.00.*4.55%.*净支出−1.25/);
  for (const w of [1440,1280,1024,961,870,768,621,540,450,390,360,320]) {
    await page.setViewportSize({width:w,height:930});
    const overflow = await combo.evaluate(el =>
      [...el.querySelectorAll("p, summary, article, dl, dt, dd, div, button, strong")]
        .filter(n => n.scrollWidth > n.clientWidth + 1)
        .map(n => n.outerHTML.slice(0,100)));
    assert.deepEqual(overflow, [], "Combo overflow at " + w + JSON.stringify(overflow));
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    if (screens && [1440,768,390,320].includes(w)) {
      if (w === 1440 || w === 390) {
        await page.setViewportSize({width:w,height:Math.ceil((await combo.boundingBox()).height)+360});
        await combo.evaluate(el => el.scrollIntoView({block:"center"}));
        await combo.screenshot({path:screens+"/pools78-details-"+w+".png", animations:"disabled"});
      }
      await summary78.press("Space");
      await page.setViewportSize({width:w,height:Math.ceil((await combo.boundingBox()).height)+360});
      await combo.evaluate(el => el.scrollIntoView({block:"center"}));
      await combo.screenshot({path:screens+"/pools78-"+w+".png", animations:"disabled"});
      await summary78.press("Enter");
    }
  }
  await summary78.press("Space");
  const partial78 = "部分组合账缺失或未通过核验，仅显示可核数据。";
  for (const fields of [{cm_opens:-1},{cm_opens:1.2},{probe_cuts:"1"},{probe_cuts:null},{probe_cuts:5},
    {cm_opens:undefined},{equity:0},{fees:-1},{halted:0},{dd_pct:101},{waiting:2}]) {
    await update(withCombo(combos.map(b => b.id==="HMU" ? {...b,...fields} : b)),partial78);
    assert.match(await hm.textContent(),/缺少可核数据/);
    assert.equal(await om.locator("dd").count(),3);
    await update(withCombo(combos),label78);
  }
  for (const bad of [combos.slice(0,-1),[...combos,combos[7]],
    combos.map(b => b.id==="OCU" ? {...b,probe_cuts:1} : b)]) {
    await update(withCombo(bad),"缺少原方案数据，暂停比较。");
    assert.equal(await hm.count(),0);
    await update(withCombo(combos),"两项同时改");
  }
  await update(withCombo(combos.map(b => b.id==="HCU" ? {...b,probe_cuts:0} : b)),"尚无试仓减半成交");
  assert.equal(await hc.locator("dd").count(),0);
  await update({...withCombo(combos),combo_error:true},"组合对照本期延后，其他监测独立更新。");
  assert.equal(await hm.count(),0);
  assert.equal(await ledgers.count(),18);
  await update({...withCombo(combos),depth_error:true},"限量对照本期延后，其他监测独立更新。");
  assert.equal(await hm.locator("dd").count(),3);
  for (const fields of [{version:"7.7"},{currency:"CNY"},{limit_pct:0.01},{initial:200000},{books:null},
    {start:"2026-12-28T23:00:00Z"},{as_of:"2026-12-28T22:00:00"},{as_of:"2026-12-28T21:55:00Z"}]) {
    await update(withCombo(combos,fields),"组合对照数据未通过核验，已隐藏本次差额。");
    assert.equal(await hm.count(),0);
    assert.equal(await ledgers.count(),18);
    await update(withCombo(combos),label78);
  }
  const capital = panel.getByRole("region",{name:"7.13 · 共池与分账"});
  const report713 = capital.getByRole("link",{name:"7.12–7.13 历史对照", exact:true});
  assert.equal(await report713.getAttribute("rel"),"noopener noreferrer");
  const [history713] = await Promise.all([page.waitForEvent("popup"), report713.press("Enter")]);
  await history713.getByRole("heading",{name:"Mock 7.13 report"}).waitFor();
  assert.equal(history713.url(),api+"/report713");
  assert(await history713.evaluate(() => window.opener === null));
  await history713.close();
  const seat = (id, btc, commodity, us, closed, dd_pct) => ({
    ...unfilled, id, btc, commodity, us, closed, open_net:btc+commodity+us-closed,
    equity:65000+btc+commodity+us, fees:2, funding:0.5, idle:id==="P"?50000:0,
    cycles:1, fills:7, adds:1, dd_pct,
  });
  const controls = [seat("O",800,200,0,350,6),seat("S",140,100,-15,300,3.5),
    seat("P",180,115,-15,140,4),seat("U",790,170,-25,240,5.75),seat("B65",780,0,0,640,7)];
  const cap = {version:"7.13",currency:"USDT",limit_pct:1,initial:65000,start:study.start,as_of:at,
    days:16,difference:710, closed_difference:-60, btc_scale:640, commodity_step:120,us_step:-50,
    books:controls};
  const funded = (extra={}) => ({...limitedData,capital_study:{...cap,...extra}});
  const capOK = "共池减分账 · 净额";
  const main713=capital.locator(".cap713-main");
  const caprows=capital.locator(".cap713-row");
  await update(funded(),capOK);
  assert.match(await main713.innerText(),/\+710\.00/);
  assert.match(await main713.innerText(),/−60\.00/);
  assert.match(await main713.innerText(),/\+2\.25 点/);
  assert.match(await main713.innerText(),/\+55\.00/);
  await capital.locator("summary").press("Space");
  assert.equal(await caprows.count(),5);
  assert.match(await caprows.first().innerText(),/三市场共池/);
  assert.match(await caprows.last().innerText(),/共池投入 1.5 万/);
  assert.match(await capital.locator(".cap713-breakdown").innerText(),/\+640\.00/);
  for (const width of [1440,1200,1024,960,768,650,470,390,350,320]) {
    await page.setViewportSize({width,height:1380});
    assert(await capital.evaluate(el => document.documentElement.scrollWidth <= innerWidth &&
      [...el.querySelectorAll("summary,a,p,dt,dd,dl,article,div")].every(n => n.scrollWidth <= n.clientWidth + 1)),
      "Capital panel overflow at "+width);
    const rect=await report713.boundingBox();
    assert(rect.x>=0 && rect.x+rect.width<=width && rect.height>=(width<450?44:32));
    if (screens && [1440,390,320].includes(width)) {
      await page.setViewportSize({width,height:Math.ceil((await capital.boundingBox()).height)+450});
      await capital.evaluate(el=>el.scrollIntoView({block:"center"}));
      await capital.screenshot({path:screens+"/pools713-"+width+".png",animations:"disabled"});
    }
  }
  await capital.locator("summary").press("Enter");
  assert(!await caprows.first().isVisible());
  for(const bad of [{version:"7.7"},{currency:"CNY"},{days:17},{limit_pct:2},{initial:15000},
    {start:at},{as_of:"2026-12-28T23:00:00Z"},{books:[]},{books:null},{difference:709},
    {btc_scale:500,commodity_step:260},{closed_difference:-61},{books:controls.slice(1)},
    {books:[...controls.slice(1),controls[1]]}, ...[{fees:-1},{cycles:5},{closed:1},{equity:null},
      {dd_pct:121},{idle:0},{btc:40},{fills:false}].map(fields=>({books:controls.map(b=>b.id==="P"?{...b,...fields}:b)}))]){
    await update(funded(bad),"资金对照核验未通过，本次差额已隐藏。");
    assert.equal(await main713.count(),0);
    assert.equal(await ledgers.count(),limitedStudy.books.length);
    await update(funded(),capOK);
  }
  await update({...funded(),capital_error:true},"资金对照本期延后，其他监测独立更新。");
  assert.equal(await main713.count(),0);
  await update({...funded(),status:"stale"},"资金对照已过期，以下仅为上次记录。");
  await update({...funded(),status:"waiting"},"等待共池与分账同步启动。");
  const absent=controls.map(b=>({...seat(b.id,0,0,0,0,0),...unfilled,cycles:0}));
  await update(funded({books:absent, difference:0,closed_difference:0,btc_scale:0,commodity_step:0,us_step:0}),
    "共池与分账尚无模拟成交，暂不能判断增收。");
  assert.equal(await main713.count(),0);
  const channel=panel.getByRole("region",{name:"滚仓与首仓敏感性",exact:true});
  const report715=channel.getByRole("link",{name:"7.14–7.15 历史对照"});
  assert.equal(await report715.getAttribute("rel"),"noopener noreferrer");
  const [old715]=await Promise.all([page.waitForEvent("popup"),report715.press("Enter")]);
  await old715.getByRole("heading",{name:"Mock 7.15 report"}).waitFor();
  assert.equal(old715.url(),api+"/report715");
  assert(await old715.evaluate(()=>window.opener===null));
  await old715.close();
  const all714=["U","O","B"].flatMap((m,i)=>["Z","L","W","TF"].map((p,j)=>{
    const b=seat(p+m,[100,300,220,410][j], i===2?0:20*j, i===0?10*j:0, 40*j,7);
    return {...b,first:Number(j>0),second:Number(j>1),adds:Math.min(2,j)};
  })).reverse();
  const chPayload={version:"7.14",currency:"USDT",limit_pct:1,initial:65000,start:study.start,as_of:at,
    days:16,disagreements:3,signal_day:"2026-12-27",original:0,alternative:-2,books:all714};
  const comparison=(x={})=>({...funded(),channel_study:{...chPayload,...x}});
  const control=channel.getByRole("combobox",{name:"市场范围"});
  const paired=channel.locator(".cap713-main");
  const channelOK="一级减无追加";
  await update(comparison(),channelOK);
  assert.match(await channel.innerText(),/其中 3 天突破判断不同/);
  assert.match(await channel.innerText(),/无突破.*直接空头/);
  assert.deepEqual(await paired.locator("dd").allTextContents(),["+230.00","−50.00","+220.00","−80.00"]);
  await control.selectOption("1");
  assert.match(await paired.innerText(),/−60\.00/);
  await control.selectOption("2");
  assert.deepEqual(await paired.locator("dd").allTextContents(),["+200.00","−80.00","+190.00","−80.00"]);
  await control.selectOption("0");
  await channel.locator("summary").press("Space");
  assert.equal(await channel.locator(".cap713-row").count(),4);
  for (const width of [1440,1200,1024,960,768,760,650,470,390,375,350,320]) {
    await page.setViewportSize({width,height:1780});
    assert(await channel.evaluate(el=>document.documentElement.scrollWidth<=innerWidth &&
      [...el.querySelectorAll("summary,a,p,dt,dd,dl,article,div,select")].every(n=>n.scrollWidth<=n.clientWidth+1)),
      "Channel comparison overflow "+width);
    for(const el of [control,report715]){
      const box=await el.boundingBox();
      assert(box.x>=0 && box.x+box.width<=width && box.height>=(width<=760?44:32));
    }
    if(screens && [1440,390,320].includes(width)){
      await page.setViewportSize({width,height:Math.ceil((await channel.boundingBox()).height)+480});
      await channel.evaluate(el=>el.scrollIntoView({block:"center"}));
      await channel.screenshot({path:screens+"/pools714-"+width+".png",animations:"disabled"});
    }
  }
  await channel.locator("summary").press("Enter");
  assert(!await channel.locator(".cap713-row").first().isVisible());
  for(const bad of [{version:"7.5"},{signal_day:"2026-12-28"},{alternative:3},{original:1},{disagreements:0},
    {days:-1},{days:42},{books:null},{books:all714.slice(1)},{books:[...all714.slice(1),all714[1]]},
    ...[{btc:2},{us:5},{commodity:1},{fee:5,fees:-1},{second:2},{adds:8},{first:0},{cycles:12},{equity:"100"}].map(
      f=>({books:all714.map(b=>b.id==="TFB"?{...b,...f}:b)}))]){
    await update(comparison(bad),"滚仓对照未通过核验，已隐藏本次差额。");
    assert.equal(await paired.count(),0);
    assert.equal(await main713.count(),1);
    await update(comparison(),channelOK);
  }
  await update({...comparison(),channel_error:true},"滚仓对照延后，其他模拟独立更新。");
  await update({...comparison(),status:"stale"},"滚仓对照已过期，以下仅为上次记录。");
  const idle714=all714.map(b=>({...b,...unfilled,cycles:0,first:0,second:0,btc:0,us:0,commodity:0}));
  await update(comparison({books:idle714}),"此范围暂无模拟成交，暂不能判断滚仓效果。");
  assert.equal(await paired.count(),0);
  const budget = panel.getByRole("region",{name:"首仓预算与滚仓",exact:true});
  const open718 = budget.getByRole("link",{name:"7.16–7.18 历史对照"});
  assert.equal(await open718.getAttribute("rel"),"noopener noreferrer");
  const [newReport]=await Promise.all([page.waitForEvent("popup"),open718.press("Enter")]);
  await newReport.getByRole("heading",{name:"Mock 7.18 report"}).waitFor();
  assert.equal(newReport.url(),api+"/report718");
  assert(await newReport.evaluate(()=>window.opener===null));
  await newReport.close();
  const books718=[2,1,0].flatMap(n=>["W","B","N","J"].map((k,j)=>({
    ...seat(k+n, [10,45,12,55][j]*(n+1),[30,28,12,11][j],-7,80+j,6+j),
    first:Number(n>0),second:Number(n>1),adds:n
  }))).reverse();
  const budgetPayload={version:"7.18",currency:"USDT",limit_pct:1,initial:65000,start:study.start,as_of:at,
    days:16,signal_day:"2026-12-27",books:books718};
  const sampled=(changes={})=>({...comparison(),budget_study:{...budgetPayload,...changes}});
  const sizeOK="与原预算相比的净利变化，单位 USDT";
  const cards718=budget.locator(".cap713-main dd");
  await update(sampled(),sizeOK);
  assert.deepEqual(await cards718.allTextContents(),["+103.00","−12.00","+116.00","+3.00 个百分点"]);
  const mode718=budget.getByRole("combobox",{name:"BTC 盈利追加"});
  await mode718.selectOption("1");
  assert.equal(await cards718.nth(2).innerText(),"+71.00");
  await mode718.selectOption("2");
  assert.equal(await cards718.nth(2).innerText(),"+26.00");
  await mode718.selectOption("0");
  await budget.locator("summary").press("Enter");
  assert.equal(await budget.locator(".cap713-row").count(),4);
  for (const width of [1440,1200,1024,960,768,760,650,470,390,375,350,320]) {
    await page.setViewportSize({width,height:1780});
    assert(await budget.evaluate(el=>document.documentElement.scrollWidth<=innerWidth+1 && [el,...el.querySelectorAll("dt,dd,dl,.cap713-row")].every(n=>n.scrollWidth<=n.clientWidth+2)),"Budget comparison overflow "+width);
    for(const el of [mode718,open718]){
      const box=await el.boundingBox();
      assert(box.x>=0 && box.x+box.width<=width && box.height>=(width<=760?44:32));
    }
    if(screens && [1440,390,320].includes(width))await budget.screenshot({path:screens+"/pools718-"+width+".png",animations:"disabled"});
  }
  await budget.locator("summary").press("Enter");
  for (const bad of [{version:"7.14"},{signal_day:"2026-12-28"},{days:5},{currency:"CNY"},{limit_pct:2},{initial:5},
    {books:[...books718.slice(1),books718[1]]},{books:null},{books:[]},{as_of:"2026-12-28T22:05:00Z"},
    ...[{equity:3},{closed:null},{adds:3},{halted:1},{first:-1},{fees:-1},{adds:1,first:1},{waiting:1}].map(fields=>({
      books:books718.map(b=>b.id==="J0"?{...b,...fields}:b)
    }))]){
    await update(sampled(bad),"预算对照未通过核验，已隐藏本次差额。");
    assert.equal(await cards718.count(),0);
    assert.equal(await paired.count(),1);
    await update(sampled(),sizeOK);
  }
  await update({...sampled(),budget_error:true},"预算对照本次延后，其他模拟独立更新。");
  await update({...sampled(),status:"stale"},"预算数据已过期，以下仅为上次记录。");
  const vacant=books718.map(b=>({...b,...unfilled,cycles:0,first:0,second:0,btc:0,us:0,commodity:0}));
  await update(sampled({books:vacant}),"当前层级尚无模拟成交，等待首次入场。");
  assert.equal(await cards718.count(),0);
  const permit = panel.getByRole("region",{name:"趋势启动和确认",exact:true});
  const open723 = permit.getByRole("link",{name:"7.19–7.23 历史对照"});
  assert.equal(await open723.getAttribute("rel"),"noopener noreferrer");
  const [tab723]=await Promise.all([page.waitForEvent("popup"),open723.press("Enter")]);
  await tab723.getByRole("heading",{name:"Mock 7.23 report"}).waitFor();
  assert.equal(tab723.url(),api+"/report723");
  assert(await tab723.evaluate(()=>window.opener===null));
  await tab723.close();
  const open727 = permit.getByRole("link",{name:"7.24–7.27 成交与滚仓"});
  assert.equal(await open727.getAttribute("rel"),"noopener noreferrer");
  const [tab727]=await Promise.all([page.waitForEvent("popup"),open727.press("Enter")]);
  await tab727.getByRole("heading",{name:"Mock 7.27 report"}).waitFor();
  assert.equal(tab727.url(),api+"/report727");
  assert(await tab727.evaluate(()=>window.opener===null));
  await tab727.close();
  const seats723 = ["I","J"].flatMap((group,g) => ["W","A","B","F"].map((k,j)=>({
    ...seat(group+k,[10,45,12,55][j]*(g+1),[30,28,12,11][j],-7,80+j,6+j),
    first:1,second:1,adds:2
  }))).reverse();
  const permits=(changes={})=>({...sampled(),permit_study:{...budgetPayload,books:seats723,version:"7.23",
    original:0,alternative:-2,changed:true,disagreements:8,...changes}});
  const signalOK="原通道净利及其余三组相对增量，单位 USDT";
  const metrics723=permit.locator(".cap713-main dd");
  await update(permits(),signalOK);
  assert.deepEqual(await metrics723.allTextContents(),["+33.00","+33.00","−16.00","+26.00"]);
  assert.match(await permit.innerText(),/空头确认/);
  const group723 = permit.getByRole("combobox",{name:"首仓风险预算"});
  await group723.selectOption("J");
  assert.equal(await metrics723.nth(3).innerText(),"+71.00");
  await permit.locator("summary").press("Enter");
  assert.equal(await permit.locator(".cap713-row").count(),4);
  for (const width of [1440,1200,1024,960,768,760,650,470,390,375,350,320]) {
    await page.setViewportSize({width,height:1780});
    assert(await permit.evaluate(el=>document.documentElement.scrollWidth<=innerWidth+1 && [el,...el.querySelectorAll("dt,dd,dl,.cap713-row,.permit723-signal")].every(n=>n.scrollWidth<=n.clientWidth+2)),"Permit overflow "+width);
    for(const el of [group723,open723,open727]){
      const box=await el.boundingBox();
      assert(box.x>=0 && box.x+box.width<=width && box.height>=(width<=760?44:32));
    }
    if(screens && [1440,390,320].includes(width))await permit.screenshot({path:screens+"/pools723-"+width+".png",animations:"disabled"});
  }
  await permit.locator("summary").press("Enter");
  for(const changes of [{version:"7.18"},{changed:1},{original:1},{alternative:-3},{original:null},{disagreements:17},
      {disagreements:0},{alternative:0,disagreements:16},{signal_day:"2026-12-28"},{books:seats723.slice(1)},
      {books:seats723.map(x=>x.id==="JB"?{...x,id:"IA"}:x)}, {initial:1},{as_of:"2026-12-28T22:05:00Z"},
      ...[{equity:null},{equity:4},{first:0},{waiting:1},{dd_pct:-3},{halted:1}].map(f=>({
        books:seats723.map(x=>x.id==="JA"?{...x,...f}:x)
      }))]){
    await update(permits(changes),"趋势对照未通过核验，已隐藏本次差额。");
    assert.equal(await metrics723.count(),0);
    assert.equal(await cards718.count(),4);
    await update(permits(),signalOK);
  }
  await update({...permits(),permit_error:true},"趋势对照本次延后，其他模拟独立更新。");
  await update(permits({as_of:"2026-12-28T21:00:00Z"}),"趋势数据已过期，以下仅为上次记录。");
  await update(permits({books:seats723.map(b=>({...b,...vacant[0],id:b.id}))}),"本组尚无模拟成交，等待首笔入场。");
  assert.equal(await metrics723.count(),0);
  const minute=panel.getByRole("region",{name:"分钟成交与滚仓",exact:true});
  const open731=minute.getByRole("link",{name:"7.28–7.31 资金占用与执行"});
  assert.equal(await open731.getAttribute("rel"),"noopener noreferrer");
  const [tab731]=await Promise.all([page.waitForEvent("popup"),open731.press("Enter")]);
  await tab731.getByRole("heading",{name:"Mock 7.31 report"}).waitFor();
  assert.equal(tab731.url(),api+"/report731");
  assert(await tab731.evaluate(()=>window.opener===null));
  await tab731.close();
  const rows731=["IW","IF","JW","JF"].flatMap((g,j)=>["D2","K2","S0","S1","S2"].map((k,i)=>{
    const adds=Number(k[1]);
    return {
      ...seat(g+k,[25,10,20,40,60][i]*(j+1),15,-5,20+i,5+j),adds,first:Number(adds>0),second:Number(adds>1),
      orders:i?5:0,completed:i?4:0,full:i?2:0,children:i?i===1?5:8:0,
      conflicts:i===4?1:0,registered:i?8:0,received:i?6:0,gross_pct:48,risk_pct:4.7,protected:i?1:0,pending_stop:i===4
    };
  })).reverse();
  const withMinute=(changes={})=>({...permits(),minute_study:{...budgetPayload,books:rows731,version:"7.31",
    original:0,alternative:-2,changed:true,disagreements:8,...changes}});
  const minutesOK="两级分次滚仓相对各方案的净利差，单位 USDT";
  const metrics731=minute.locator(".cap713-main dd");
  await update(withMinute(),minutesOK);
  assert.deepEqual(await metrics731.allTextContents(),["+120.00","+60.00","+150.00","+105.00"]);
  assert.equal(await minute.getByRole("meter").getAttribute("aria-valuenow"),"75");
  assert.match(await minute.innerText(),/剩余 BTC 持仓/);
  const select731=minute.getByRole("combobox",{name:"信号与首仓预算"});
  for(const [n,label] of ["IW","IF","JW","JF"].entries()){
    await select731.selectOption(label);
    assert.equal(await metrics731.nth(0).innerText(),"+"+(n+1)*40+".00");
  }
  await minute.locator("summary").press("Enter");
  assert.equal(await minute.locator(".cap713-row").count(),5);
  for(const width of [1440,1200,1024,960,768,761,760,650,470,420,390,375,360,350,320]){
    await page.setViewportSize({width,height:1950});
    assert(await minute.evaluate(el=>document.documentElement.scrollWidth<=innerWidth+1 &&
      [el,...el.querySelectorAll("dt,dd,dl,.cap713-row,.min731-fill,select")].every(n=>n.scrollWidth<=n.clientWidth+2)),"Minute overflow "+width);
    for(const el of [select731,open731]){
      const box=await el.boundingBox();
      assert(box.x>=0 && box.x+box.width<=width+1 && box.height>=(width<=760?44:32));
    }
    if(screens && [1440,390,320].includes(width))await minute.screenshot({path:screens+"/pools731-"+width+".png",animations:"disabled"});
  }
  await minute.locator("summary").press("Enter");
  for(const changes of [{version:"7.23"},{changed:1},{original:2},{disagreements:17},{disagreements:0},
      {books:rows731.slice(1)},{initial:10},{start:"2027-12-25T00:00:00Z"},{signal_day:"2001-12-28"},
      ...[{gross_pct:-1},{risk_pct:null},{open_net:10},{children:26},{orders:-1},{orders:0},{registered:0},
        {received:9},{completed:6},{full:5},{conflicts:-1},{protected:2},{pending_stop:0},{dd_pct:-3},{second:2}].map(f=>({
          books:rows731.map(x=>x.id==="JFS2"?{...x,...f}:x)
      }))]){
    await update(withMinute(changes),"分钟成交记录未通过核验，已隐藏本次差额。");
    assert.equal(await metrics731.count(),0);
    assert.equal(await metrics723.count(),4);
    await update(withMinute(),minutesOK);
  }
  await update({...withMinute(),minute_error:true},"分钟对照延后，其他模拟独立更新。");
  await update({...withMinute(),status:"stale"},"分钟对照已过期，以下仅为上次记录。");
  const fresh731=rows731.map(b=>({...vacant[0],id:b.id,open_net:0,risk_pct:0,gross_pct:0,pending_stop:false,
    registered:0,received:0,children:0,completed:0,orders:0,full:0,protected:0,conflicts:0}));
  await update(withMinute({books:fresh731}),"等待首次模拟成交。此时没有可比较的滚仓收益。");
  assert.equal(await minute.getByRole("meter").count(),0);
  await update(withMinute({books:fresh731.map(b=>b.id.endsWith("S2")?{...b,orders:1,registered:.01}:b)}),
    "已有 BTC 申请，尚未确认任何模拟成交。");
  assert.equal(await minute.getByRole("meter").getAttribute("aria-valuenow"),"0");
  assert.equal(await metrics731.count(),0);
  const alloc=panel.getByRole("region",{name:"三市资金对照",exact:true});
  const open736=alloc.getByRole("link",{name:"7.32–7.36 资金与收益"});
  const [tab736]=await Promise.all([page.waitForEvent("popup"),open736.press("Enter")]);
  await tab736.getByRole("heading",{name:"Mock 7.36 report"}).waitFor();
  assert.equal(tab736.url(),api+"/report736");
  assert(await tab736.evaluate(()=>window.opener===null));
  await tab736.close();
  const open752=alloc.getByRole("link",{name:"7.52 最新研究"});
  const [tab752]=await Promise.all([page.waitForEvent("popup"),open752.press("Enter")]);
  await tab752.waitForURL("**/archive752");
  await tab752.getByText(/7\.52 单因素收益研究与停机归因/).waitFor();
  assert(await tab752.evaluate(()=>window.opener===null));
  await tab752.close();
  const fundRows = ["IW","IF","JW","JF"].flatMap((g,j)=>["BCU","BC","BU","B"].map((arm,k)=>{
    const btc=(j+1)*[150,170,140,165][k],coin=k===3;
    return {...seat(g+"S2_"+arm,btc,[75,80,0,0][k],[-45,0,-30,0][k],100+20*k,5+j),
      first:1,second:0,orders:3,completed:2,full:1,children:7,conflicts:coin?0:1,registered:4,received:3,
      gross_pct:coin?45:73,btc_pct:45,risk_pct:4,protected:0,pending_stop:false,
      proposals:coin?0:11,opened:coin?0:2,blocked_new:coin?0:3,blocked_fees:coin?0:1,
      blocked_existing:coin?0:2,last_block:coin?null:"2026-12-20"};
  })).reverse();
  const fundData=(changes={})=>({...withMinute(),allocation_study:{...withMinute().minute_study,
    version:"7.36",books:fundRows,...changes}});
  const ok736="整账净利差含未平仓，等于美股自身净利加其他品类变化。完整已平差只看已结束的周期。";
  await update(fundData(),ok736);
  const diff736=alloc.locator(".cap713-main dd");
  const risk736=alloc.getByRole("combobox",{name:"BTC 方向与预算"});
  const pair736=alloc.getByRole("combobox",{name:"资金对照"});
  assert.deepEqual(await diff736.allTextContents(),["−110.00","−45.00","−65.00","−20.00"]);
  for(const [j,regime] of ["IW","IF","JW","JF"].entries()){
    await risk736.selectOption(regime);
    for(const [k,[i,b,field]] of [[0,1,"us"],[0,2,"commodity"],[2,3,"us"],[1,3,"commodity"]].entries()){
      await pair736.selectOption(String(k));
      const accounts=fundRows.filter(b=>b.id.startsWith(regime)).reverse();
      const gap=accounts[i].equity-accounts[b].equity;
      const num=x=>x>0?"+"+x.toFixed(2):x.toFixed(2).replace("-", "−");
      assert.deepEqual(await diff736.allTextContents(),[gap,accounts[i][field],gap-accounts[i][field],accounts[i].closed-accounts[b].closed].map(num),"pair "+j+" / "+k);
    }
  }
  await pair736.selectOption("0");
  await alloc.locator("summary").press("Enter");
  assert.equal(await alloc.locator(".cap713-row").count(),4);
  for(const width of [1440,1200,1024,960,768,761,760,650,470,420,390,375,360,350,320]){
    await page.setViewportSize({width,height:1950});
    assert(await alloc.evaluate(el=>document.documentElement.scrollWidth<=innerWidth+1 &&
      [el,...el.querySelectorAll("dt,dd,dl,.cap713-row,.permit723-signal,select")].every(n=>n.scrollWidth<=n.clientWidth+2)),"Allocation overflow "+width);
    for(const el of [risk736,pair736,open736]){
      const box=await el.boundingBox();
      assert(box.x>=0 && box.x+box.width<=width+1 && box.height>=(width<=760?44:32));
    }
    if(screens && [1440,390,320].includes(width))await alloc.screenshot({path:screens+"/pools736-"+width+".png",animations:"disabled"});
  }
  await alloc.locator("summary").press("Enter");
  const change736=patch=>fundRows.map(b=>b.id==="JFS2_BCU"?{...b,...patch}:b);
  for(const changes of [{version:"7.31"},{books:fundRows.slice(1)},{books:change736({blocked_existing:4})},
      {books:change736({blocked_fees:3})},{books:change736({proposals:2})},{books:change736({btc_pct:90})},
      {books:change736({last_block:"2026-12-10"})},{books:change736({last_block:"2026-12-31"})},
      {books:fundRows.map(b=>b.id==="JFS2_B"?{...b,us:2,btc:b.btc-2}:b)}]){
    await update(fundData(changes),"三市资金对照未通过核验，已隐藏差额。");
    assert.equal(await diff736.count(),0);
    assert.equal(await metrics731.count(),4);
    await update(fundData(),ok736);
  }
  await update({...fundData(),allocation_error:true},"资金对照已延后，保留先前账户记录。");
  await update({...fundData(),status:"stale"},"三市资金对照已过期，以下仅为上次记录。");
  await risk736.selectOption("JF");
  await update(fundData({books:change736({gross_pct:99,btc_pct:91})}),"持仓变动后已超过新增额度。减仓和保护仍生效，下一次申请将重新核算。");
  const fresh736=fundRows.map(b=>({...fresh731[0],id:b.id,proposals:0,opened:0,blocked_new:0,blocked_fees:0,blocked_existing:0,btc_pct:0,last_block:null}));
  await update(fundData({books:fresh736}),"两组均无模拟成交，等待首个可比较的交易机会。");
  assert.equal(await diff736.count(),0);
  const idle78 = combos.map(({id}) => ({id,...unfilled,cm_opens:0,probe_cuts:0}));
  await update(withCombo(idle78),"此范围尚无模拟成交，暂不能判断增收。");
  assert.equal(await hm.count(),0);
  await update({...withCombo(idle78,{start:"2026-12-28T22:15:00Z"}),as_of:"2026-12-28T22:25:00Z"},
    "组合对照启动后首个小时尚未收盘。");
  await update({...withCombo(combos),status:"stale"},"组合对照已过期，以下仅为上次记录。");
  await update({...withCombo(combos),status:"waiting"},"等待组合对照启动。");
  await update({...withCombo(combos),status:"error"},"当前无法读取组合对照。");
  await update(demo,"尚无限量对照记录。");
  assert.match(await combo.innerText(),/尚无组合对照记录/);
  await page.setViewportSize({width:320,height:930});
  await update({...demo,us_study:undefined},"等待首份美股对照记录。");
  assert.equal(await comparisons.count(), 0);
  assert.equal(await rows.count(), 4);
  await update({...demo,as_of:"2026-12-28T22:43:05Z",us_study:{...study,start:"2026-12-28T22:39:05Z",
    pairs:[empty,{...empty,plan:"once"}]}},"启动后首个小时尚未收盘。");
  assert.equal(await section.getByText("美股尚未成交").count(), 2);
  assert.equal(await comparisons.count(), 2);
  assert.equal(await comparisons.first().locator("dd").nth(2).textContent(), "0.00");
  for (const bad of [
    {...study,initial:15000}, {...study,currency:"CNY"}, {...study,start:"2026-12-28T23:19:00Z"},
    {...study,as_of:"2026-12-28T22:00:00"}, {...study,pairs:[once]}, {...study,pairs:[wait,wait]},
    ...[{with_us:65000},{us_direct:1200},{commodity_change:null},{closed:"20"},{us_closed:6},
      {us_opens:1.5},{halted:1},{plan:"reference"},{us_closed:0,us_opens:0}].map(fields =>
      ({...study,pairs:[once,{...wait,...fields}]})),
  ]) {
    await update({...demo,us_study:bad},"美股对照数据未通过核验，已隐藏本次差额。");
    assert.equal(await comparisons.count(), 0);
    assert.equal(await rows.count(), 4);
    await update(demo,"美股开仓 5 次 · 已平 2 次");
  }
  await update({...demo,as_of:"2026-12-28T23:20:05Z"},"美股对照已过期，以下仅为上次记录。");
  assert.equal(await comparisons.count(), 2);
  await update({...demo,status:"partial",us_study:undefined,message:"美股对照更新未通过"},"本次没有可核验的美股对照数据。");
  assert.equal(await rows.count(), 4);
  assert.equal(await comparisons.count(), 0);
  await update({...demo,status:"partial",books:demo.books.slice(1,2),message:"缺少沪深行情"}, "缺少沪深行情");
  await panel.getByText("数据不全",{exact:true}).waitFor();
  assert.equal(await rows.count(), 1);
  assert.match(await panel.textContent(), /缺少沪深行情/);
  assert.match(await section.textContent(), /部分数据未更新/);
  await update({...demo,status:"stale",message:"保留上次记录"}, "数据已过期");
  assert.equal(await rows.count(), 4);
  assert.match(await section.textContent(), /美股对照已过期/);
  await update({...demo,status:"error",message:"无法完成本次核算"}, "模拟异常");
  assert.equal(await rows.count(), 0);
  assert.match(await section.textContent(), /模拟异常/);
  assert.equal(await comparisons.count(), 0);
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
  await checkReports();
  assert(await report79.isVisible());
  const [tab] = await Promise.all([page.waitForEvent("popup"), report.click()]);
  await tab.getByRole("heading", {name:"Mock historical report"}).waitFor();
  assert.equal(tab.url(), api + "/report");
  assert(await tab.evaluate(() => window.opener === null));
  await tab.close();
  assert.equal(await comparisons.count(), 0);
  assert.equal(await panel.getByRole("link",{name:"7.6 历史看板"}).count(),1);
  const [other] = await Promise.all([page.waitForEvent("popup"), report75.click()]);
  await other.getByRole("heading", {name:"Mock 7.5 report"}).waitFor();
  assert.equal(other.url(), api + "/report75");
  assert(await other.evaluate(() => window.opener === null));
  await other.close();
  assert.deepEqual(errors, []);
  console.log("Verified 7.23 permit comparisons, 7.4 read-only research, isolated balances, signal details, stale/error handling, 7.5 US comparison, 7.6 capacity, 7.7 hourly, funding and holding time comparisons (10, 14 and 18 books), 7.8 probe and commodity comparisons (8 books), 7.9 historical attribution, 7.10 budget, 7.11 timing, 7.13 capital attribution, 7.14 breakout and paired additions, keyboard navigation, ten reports and twelve widths.");
} finally {
  await browser.close();
}
