import assert from "node:assert/strict";
import { mkdir, readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const base=new URL("../../交易思路/回测报告/2026-12-29-风险预算与滚仓归因/风险预算与滚仓归因.html",import.meta.url);
const out=new URL("../../reports/pools718-dashboard/",import.meta.url);
await mkdir(out,{recursive:true});
const browser=await chromium.launch({channel:"chrome"});
const errors=[];
try{
  const p=await browser.newPage({offline:true,acceptDownloads:true});
  p.setDefaultTimeout(4800);
  p.on("pageerror",e=>errors.push(e.message));
  p.on("request",r=>{if(!/^(file|blob):/.test(r.url()))errors.push(r.url())});
  await p.goto(base.href);
  const text=async s=>(await p.locator(s).innerText()).replaceAll(/\s+/g," ");
  assert.deepEqual(errors,[]);
  assert.equal(await p.locator("#plot polyline").count(),2);
  assert.match(await text("#tiles"),/50\.83%.*42\.56%.*55,283\.22.*10\.71%/);
  assert.match(await text("#body"),/8,619\.51.*941\.28/);
  assert.match(await text("#source"),/−0\.24/);
  const view=async name=>{
    for(const width of [320,360,390,520,700,701,760,800,970,971,1000,1200,1440]){
      await p.setViewportSize({width,height:1012});
      await p.evaluate(()=>new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r))));
      const bad=await p.evaluate(()=>[document.documentElement,...document.querySelectorAll("body,main,section,.tile,.card,.filters,button,dt,dd,.split>div,.trend,.row")].filter(e=>e.scrollWidth>e.clientWidth+2).map(e=>[e.tagName,e.id,e.innerText.slice(0,18),e.scrollWidth-e.clientWidth]));
      assert.deepEqual(bad,[],name+" "+width+" "+JSON.stringify(bad));
      if([320,390,1440].includes(width))await p.screenshot({path:fileURLToPath(new URL(name+"-"+width+".png",out)),fullPage:true});
    }
  };
  await view("overview");
  await p.locator("#inspect").press("Home");
  assert.match(await text("#hover"),/起点.*0\.00%.*0\.00 元/);
  await p.locator("#inspect").press("ArrowRight");
  assert.match(await text("#hover"),/2023-12-31/);
  await p.locator("#inspect").press("End");
  assert.match(await text("#hover"),/2026-12-25.*55,283\.22 元/);
  const download=p.waitForEvent("download");
  await p.locator("#export").press("Enter");
  const f=await download;
  const csv=await readFile(await f.path(),"utf-8");
  assert.equal(csv.trim().split(/\r?\n/).length,39);
  assert.match(csv,/日期,J2权益元,W2权益元,净差元/);
  assert.doesNotMatch(csv,/NaN|undefined|Infinity/);
  await f.delete();
  const tab=i=>p.locator("#tabs button").nth(i).press("Enter");
  await tab(1);
  assert.match(await text("#body"),/884\.40.*3,680\.45/);
  await view("risk");
  await tab(2);
  assert.equal(await p.locator(".trend button").count(),44);
  await p.locator(".trend button").last().press("Enter");
  assert.match(await text("#monthLine"),/2023-12-01 至 2026-11-30/);
  await view("offsets");
  await p.locator("#cost").selectOption("2");
  await p.locator("#start").selectOption("2017-01-01");
  await p.locator("#venue").selectOption("binance");
  await tab(3);
  assert.match(await text("#tiles"),/140\.53%.*108\.24%/);
  await view("earlier");
  const visited=await p.evaluate(()=>{
    let n=0;
    const fields=["venue","start","cost","pair"].map(id=>document.getElementById(id));
    function each(k){
      if(k<fields.length){
        const e=fields[k];
        for(const o of e.options){e.value=o.value;each(k+1)}
        return;
      }
      fields[3].dispatchEvent(new Event("change"));
      if(!document.getElementById("range").innerText.includes(fields[1].value))throw Error("Stale start");
      for(const b of document.querySelectorAll("#tabs button")){
        b.click();
        if(b.getAttribute("aria-pressed")!=="true")throw Error("Tab state");
        const content=document.querySelector("main").innerText;
        if(/undefined|NaN|Infinity|null/.test(content))throw Error("Non-finite output");
        n++;
      }
    }
    each(0);return n;
  });
  assert.equal(visited,512);
  assert.deepEqual(errors,[]);
  console.log("7.18 offline charts, 13 widths, 512 selections, monthly readout and CSV download passed");
}finally{await browser.close()}
