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
  assert.equal(await limited.getByRole("link").count(), 1);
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
    const errors77 = await limited.evaluate(el =>
      [...el.querySelectorAll("p, summary, article, dl, dt, dd, div, button, strong")]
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
  await update(demo,"尚无限量对照记录。");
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
  console.log("Verified 7.4 read-only research, isolated balances, signal details, stale/error handling, 7.5 US comparison, 7.6 capacity, 7.7 hourly, funding and holding time comparisons (10, 14 and 18 books), keyboard navigation, four reports and twelve widths.");
} finally {
  await browser.close();
}
