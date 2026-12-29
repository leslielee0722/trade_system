import assert from "node:assert/strict";
import { readFile, mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const file = new URL("../../交易思路/回测报告/2026-12-29-滚仓与首仓敏感性/滚仓与首仓敏感性.html", import.meta.url);
const output = new URL("../../reports/pools715-dashboard/", import.meta.url);
await mkdir(output,{recursive:true});
const errors=[];
const browser=await chromium.launch({channel:"chrome"});
try{
  const p=await browser.newPage({offline:true,acceptDownloads:true});
  p.on("pageerror",e=>errors.push(e.message));
  p.on("request",r=>{if(!/^(file|blob):/.test(r.url()))errors.push(r.url())});
  p.setDefaultTimeout(7000);
  await p.goto(file.href);
  await p.waitForSelector("#chart polyline");
  const view=async(mode)=>{
    for(const width of [320,360,390,520,620,768,800,801,920,1001,1200,1440]){
      await p.setViewportSize({width,height:1000});
      await p.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
      const bad=await p.evaluate(()=>[document.documentElement,...document.querySelectorAll("main,section,button,select,.metric,.card,#focus,.sort,.rank,.table,.hit,dl,dt,dd")].filter(e=>e.scrollWidth>e.clientWidth+2).map(e=>[e.tagName,e.id,e.innerText.slice(0,14),e.scrollWidth-e.clientWidth]));
      assert.deepEqual(bad,[],mode+" "+width+" "+JSON.stringify(bad.slice(0,4)));
      if([320,390,801,1440].includes(width))await p.screenshot({fullPage:true,path:fileURLToPath(new URL(mode+"-"+width+".png",output))});
    }
  };
  const exportData=async(n,pattern)=>{
    const ready=p.waitForEvent("download");
    await p.locator("#export").press("Enter");
    const download=await ready;
    const text=await readFile(await download.path(),"utf-8");
    const csv=text.trim().split(/\r?\n/);
    assert.match(csv[0],pattern);
    assert.equal(csv.length,n+1);
    for(const line of csv.slice(1))assert.equal(line.split(",").length,csv[0].split(",").length);
    assert.doesNotMatch(text,/undefined|NaN|Infinity/);
    await download.delete();
  };
  assert.match(await p.textContent("#stats"),/−1,800.64.*−1,307.72.*1 \/ 18/);
  await view("gap");
  await exportData(18,/首仓日.*回撤差/);
  await p.locator("#probe").press("Home");
  assert.match(await p.textContent("#cursor"),/起始.*0.00%/);
  await p.locator("#probe").press("ArrowRight");
  assert.match(await p.textContent("#cursor"),/2025-05-01/);
  await p.locator("#relative").press("Enter");
  assert.equal(await p.locator("#chart polyline").count(),1);
  await p.locator("#probe").press("End");
  assert.match(await p.textContent("#cursor"),/−1,800.64 USDT/);
  await p.locator("#absolute").click();
  await p.locator("#sort").selectOption("high");
  assert.match(await p.textContent("#focus"),/2026-06-02.*681.94/);
  await p.locator('[data-day="2026-08-20"]').press("Enter");
  assert.match(await p.textContent("#focus"),/−3,363.12/);
  await p.selectOption("#sort","low");
  await p.selectOption("#pair","L-Z");
  assert.match(await p.textContent("#stats"),/8,484.79.*18 \/ 18/);
  await p.selectOption("#cost","2");
  assert.match(await p.textContent("#stats"),/5,735.80/);
  await p.selectOption("#venue","bingx");
  assert.equal(await p.locator("#start option").count(),2);
  assert.equal(await p.inputValue("#arm"),"B");
  assert.equal(await p.locator("#arm").isDisabled(),true);
  await p.locator('[data-mode="p15"]').press("Enter");
  assert.equal(await p.inputValue("#pair"),"VN-VC");
  await view("p15");
  await exportData(37,/月末.*当|月末.*全期/);
  await p.selectOption("#pair","VC-OC");
  assert.match(await p.textContent("#stats"),/95.84/);
  await p.locator('[data-mode="p14"]').press("Enter");
  assert.match(await p.textContent("#stats"),/48,79/);
  assert.match(await p.textContent("#table"),/49.85%.*42.54%/);
  await view("p14");
  await p.selectOption("#pair","CM_K_Q-CM_D_Q");
  await p.selectOption("#start","2017-01-01");
  await p.selectOption("#venue","binance");
  await p.selectOption("#cost","2");
  await exportData(120,/月末/);
  const totals=await p.evaluate(()=>{
    const counts={};
    for(const m of ["gap","p15","p14"]){
      mode=m;
      const total=[0,0,0,0];
      for(const [k,g] of Object.entries(arc[m])){
        total[0]++;total[1]+=Object.keys(g.rows).length;
        for(const [c,s] of Object.entries(g.pairs)){
          total[2]++;
          if(m==="gap")total[3]+=s.hits.length;
          else total[3]+=g.dates.length;
          pref[m]=[...k.split("/"),c];
          load();
          if(state.key!==k||state.code!==c||$("hits").children.length!==(m==="gap"?s.n:g.dates.length)||$("pair").value!==c||!$("stats").innerText.includes(sig(s.profit))||/undefined|NaN|Infinity/.test($("stats").innerText+$("focus").innerText+$("legend").innerText+$("rule").innerText+$("chart").innerHTML))throw new Error([k,c].join("/"));
        }
      }
      counts[m]=total;
    }
    return counts;
  });
  assert.deepEqual(totals.gap,[46,184,230,5150]);
  assert.deepEqual(totals.p14.slice(0,3),[16,752,1168]);
  assert.deepEqual(totals.p15.slice(0,3),[32,608,1088]);
  assert.deepEqual(errors,[]);
  console.log("7.15 offline UI verified",JSON.stringify(totals),"12 widths across 3 tabs, CSV, keyboard, all comparisons");
}finally{await browser.close()}
