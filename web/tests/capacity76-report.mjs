import assert from "node:assert/strict";
import { readFile, mkdir } from "node:fs/promises";
import { chromium } from "playwright-core";
const file = new URL("../../交易思路/回测报告/2026-12-29-成交容量核查/双池成交容量.html", import.meta.url);
const output = new URL("../../reports/pools76/", import.meta.url);
await mkdir(output,{recursive:true});
const errors = [];
const browser=await chromium.launch({channel:"chrome"});
try {
  const page=await browser.newPage({offline:true,acceptDownloads:true});
  page.on("pageerror",e=>errors.push(e.message));
  page.on("request",r=>{if(!/^(file|blob):/.test(r.url())) errors.push(r.url());});
  await page.goto(file.href);
  await page.waitForSelector("#graph #pt0");
  assert.equal(await page.textContent("#pnl"),"+42.54%");
  assert.equal(await page.textContent("#drawdown"),"−7.60%");
  assert.equal(await page.textContent("#ending"),"期末 ¥952,174.33");
  for(const width of [320,375,390,620,621,768,801,920,1011,1200,1440]){
    await page.setViewportSize({width,height:900});
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    const bad=await page.evaluate(()=>[document.documentElement,...document.querySelectorAll(".controls,.box,.markets td,.results>div,.checks dd")]
      .filter(el=>el.clientWidth && el.scrollWidth>el.clientWidth+1).map(el=>[el.tagName,el.className,el.scrollWidth-el.clientWidth]));
    assert.deepEqual(bad,[],String(width)+" "+JSON.stringify(bad));
    if([320,1440].includes(width))await page.screenshot({path:decodeURIComponent(new URL("report-"+width+".png",output).pathname),fullPage:true});
  }
  await page.locator('button[data-arm="BC"]').click();
  assert.equal(await page.textContent("#pnl"),"+43.73%");
  await page.keyboard.press("Enter");
  assert.equal(await page.evaluate(()=>document.activeElement.dataset.arm),"BC");
  await page.locator("#month").press("Home");
  assert.match(await page.textContent("#cursor"),/^2023-12-25　0\.00%/);
  await page.locator("#month").press("ArrowRight");
  assert.match(await page.textContent("#cursor"),/^2023-12-31/);
  await page.locator("#graph").click({position:{x:130,y:30}});
  assert.ok(Number(await page.inputValue("#month"))>1);
  await page.selectOption("#cost","2");
  await page.selectOption("#fx","daily");
  const [download] = await Promise.all([page.waitForEvent("download"),page.click("#export")]);
  const csv=(await readFile(await download.path(),"utf-8")).trim().split(/\r?\n/);
  assert.equal(csv.length,5);
  assert.ok(csv.slice(1).every(s=>s.startsWith("okx,2023-12-25,W,2,normal,mix,daily,")));
  assert.equal(csv[0].split(",").length,csv[4].split(",").length);
  await page.locator("#reset").click();
  assert.equal(await page.textContent("#pnl"),"+42.54%");
  const rows=await page.evaluate(()=>{
    const vals=JSON.parse(document.querySelector("#values").textContent);
    const fields=[...document.querySelectorAll(".controls select")];
    const num=id=>Number(document.querySelector(id).textContent.replace("−","-").replace("%","").replace(",",""));
    for(const [key,r] of Object.entries(vals)) {
      const parts=key.split("|");
      fields.forEach((e,i)=>e.value=parts[i]);
      document.querySelector('button[data-arm="'+parts[7]+'"]').click();
      const control=(a)=>vals[parts.slice(0,7).concat(a).join("|")];
      const delta=control("BCU").net_pct-control("BC").net_pct;
      for(const [id,v] of [["#pnl",r.net_pct],["#drawdown",-r.dd_pct],["#cagr",r.annual_pct],["#impact",delta]]) {
        if(!(Math.abs(num(id)-v)<.005001)) throw Error([key,id,v,num(id)]);
      }
      if(document.querySelector("tr.selected button").dataset.arm!==parts[7] ||
         document.querySelectorAll(".pick[aria-pressed=true]").length!==1 ||
         !document.querySelector("#cursor").textContent.startsWith("2026-12-25") ||
         document.querySelector("#month").value!==String(r.months.length) ||
         /NaN|undefined|Infinity/.test(document.querySelector("main").textContent)) throw Error(key);
    }
    return Object.keys(vals).length;
  });
  assert.equal(rows,1536);
  assert.deepEqual(errors,[]);
  console.log("Verified offline capacity report across",rows,"scenarios, eleven widths, keyboard, chart and CSV export.");
} finally {
  await browser.close();
}
