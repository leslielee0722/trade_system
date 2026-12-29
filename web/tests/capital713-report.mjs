import assert from "node:assert/strict";
import { readFile, mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const file = new URL("../../交易思路/回测报告/2026-12-29-共池与分账对照/双池收益对照.html", import.meta.url);
const output = new URL("../../reports/pools713-dashboard/", import.meta.url);
await mkdir(output,{recursive:true});
const errors=[];
const browser=await chromium.launch({channel:"chrome"});
try {
  const page=await browser.newPage({offline:true,acceptDownloads:true});
  page.on("pageerror",e=>errors.push(e.message));
  page.on("request",r=>{if(!/^(file|blob):/.test(r.url()))errors.push(r.url())});
  await page.goto(file.href);
  await page.waitForSelector("#chart polyline",{timeout:5000});
  page.setDefaultTimeout(6500);
  assert.deepEqual(await page.locator("#table tr td:first-of-type").allTextContents(),["+16.80%","+44.61%","+14.16%","+45.85%"]);
  assert.match(await page.textContent("#delta"),/\+185,802\.14 元/);
  assert.match(await page.textContent("#bridge"),/\+25,948\.70.*\+2,943\.28.*−636\.41.*\+28,255\.57/);
  assert.match(await page.textContent("#risk"),/\+11\.20.*−119\.38/);
  assert.match(await page.textContent("#btc"),/75\.29%.*51\.87%/);
  const sizes=[320,375,390,620,621,768,801,920,976,1136,1200,1440];
  for(const width of sizes){
    await page.setViewportSize({width,height:950});
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    const overflow=await page.evaluate(()=>[document.documentElement,...document.querySelectorAll("section,td,th,button,select,.box,dl,dt,dd")].filter(e=>!(e.closest("thead")&&getComputedStyle(e.closest("thead")).position==="absolute")&&e.scrollWidth>e.clientWidth+2).map(e=>[e.tagName,e.id,e.innerText.slice(0,25),e.scrollWidth-e.clientWidth]));
    assert.deepEqual(overflow,[],String(width)+" overflow "+JSON.stringify(overflow));
    if([320,390,801,1440].includes(width))await page.screenshot({fullPage:width<900,path:fileURLToPath(new URL("capital-"+width+".png",output))});
  }
  await page.locator("#month").press("Home");
  assert.match(await page.textContent("#cursor"),/起始.*0.00%/);
  await page.locator("#month").press("ArrowRight");
  assert.match(await page.textContent("#cursor"),/2023-12-18/);
  await page.locator("#frequency").press("Enter");
  assert.equal(await page.locator("#month").getAttribute("max"),"37");
  await page.locator("#relative").press("Enter");
  assert.match(await page.textContent("#cursor"),/2026-12-18.*\+27.81 点/);
  await page.locator('[data-id="S"]').press("Enter");
  assert.match(await page.textContent("#kpi"),/14.16%/);
  await page.selectOption("#baseline","U");
  assert.match(await page.textContent("#delta"),/−203,440.11 元/);
  await page.selectOption("#view","old");
  assert.match(await page.textContent("#table"),/63.67%.*16.80%.*15.89%/);
  await page.selectOption("#view","add");
  assert.equal(await page.locator("#start").inputValue(),"2023-12-25");
  assert.match(await page.textContent("#kpi"),/44.59%/);
  assert(!await page.locator("#frequency").isVisible());
  await page.selectOption("#cost","2");
  assert.match(await page.textContent("#kpi"),/34.13%/);
  await page.selectOption("#source","binance");
  await page.selectOption("#view","risk");
  assert(!await page.locator("#btcpanel").isVisible());
  const [download]=await Promise.all([page.waitForEvent("download"),page.locator("#export").click()]);
  const csv=(await readFile(await download.path(),"utf8")).trim().split(/\r?\n/);
  assert.equal(csv.length,6);
  assert.equal(download.suggestedFilename(),"capital713-risk-binance-2023-12-25-2.csv");
  assert(csv.every(x=>x.split(",").length===csv[0].split(",").length));
  assert.match(csv[2],/binance,2023-12-25,2026-12-25,2,P,投入 1.5 万,S,1,/);
  await page.selectOption("#view","return");
  assert.equal(await page.locator("#source").inputValue(),"okx");
  assert.equal(await page.locator("#start").inputValue(),"2023-12-18");
  const result=await page.evaluate(()=>{
    let count=0,checks=0,paths=0,daycount=0;
    const e=window.Event;
    for(const [k,g] of Object.entries(archive.data)){
      count++;
      const [src,day,cost]=k.split("/");
      const seen=new Set();
      for(const [mode,options] of Object.entries(views)) {
        if(options.some(v=>!g[v]))continue;
        $("source").value=src;$("start").value=day;$("cost").value=cost;$("view").value=mode;
        configure("reset");
        if(groupKey()!==k)throw Error(k+" testing wrong group "+mode);
        for(const c of codes){
          seen.add(c);
          $("table").querySelector('[data-id="'+c+'"]').click();
          if($("month").max!=path(c).length || $("years").children.length!==g[c].years.length)throw Error(k+" count");
          if(!$("kpi").textContent.includes(pct(g[c].net_pct)))throw Error(k+" kpi");
          if(!byDay&&path(c).length!==g[c].months.length)throw Error(k+" monthly");
          for(const b of codes){
            $("baseline").value=b;
            $("baseline").dispatchEvent(new e("change"));checks++;
            if($("delta").textContent!==signs(g[c].ending-g[b].ending)+" 元")throw Error(k+" difference");
            if(/NaN|undefined|Infinity/.test(document.querySelector("main").textContent))throw Error(k+" bad field");
          }
        }
      }
      if(seen.size!==Object.keys(g).length)throw Error(k+" hidden plan");
      paths+=seen.size;daycount+=Object.values(g).reduce((s,v)=>s+(v.daily?.length??0),0);
    }
    return {count,checks,paths,daycount};
  });
  assert.equal(result.count,18);
  assert.equal(result.paths,312);
  assert.equal(result.daycount,40*1097);
  await page.locator("#reset").click();
  assert.equal(await page.evaluate(()=>groupKey()),"okx/2023-12-18/1");
  assert.equal(await page.locator("#table .selected").getAttribute("data-code"),"U");
  assert.equal(await page.locator("#baseline").inputValue(),"VER");
  assert.equal(await page.locator("#relative").getAttribute("aria-pressed"),"false");
  assert.deepEqual(errors,[]);
  console.log("Offline 7.13, 12 viewports, keyboard, CSV and all comparisons verified",result);
} finally {await browser.close()}
