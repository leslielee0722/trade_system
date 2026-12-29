import assert from "node:assert/strict";
import { readFile, mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const file = new URL("../../交易思路/回测报告/2026-12-29-首仓与商品前向对照/双池联合对照.html", import.meta.url);
const output = new URL("../../reports/pools78-dashboard/", import.meta.url);
await mkdir(output,{recursive:true});
const errors=[];
const browser=await chromium.launch({channel:"chrome"});
try {
  const page=await browser.newPage({offline:true,acceptDownloads:true});
  page.on("pageerror",e=>errors.push(e.message));
  page.on("request",r=>{if(!/^(file|blob):/.test(r.url()))errors.push(r.url())});
  await page.goto(file.href);
  await page.waitForSelector("#chart polyline",{timeout:5000});
  assert.deepEqual(await page.locator("#table tr td:first-of-type").allTextContents(),["+42.54%","+44.24%","+45.47%","+47.20%"]);
  assert.match(await page.textContent("#compare"),/−0\.07 个百分点/);
  for(const width of [320,375,390,620,621,768,801,920,976,1136,1200,1440]){
    await page.setViewportSize({width,height:950});
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    const overflow=await page.evaluate(()=>[document.documentElement,...document.querySelectorAll("section,td,th,button,select,.box")].filter(e=>!(e.closest("thead")&&getComputedStyle(e.closest("thead")).position==="absolute")&&e.scrollWidth>e.clientWidth+2).map(e=>[e.tagName,e.id,e.innerText.slice(0,25),e.scrollWidth-e.clientWidth]));
    assert.deepEqual(overflow,[],String(width)+" overflow "+JSON.stringify(overflow));
    if([320,390,801,1440].includes(width))await page.screenshot({fullPage:true,path:fileURLToPath(new URL("comparison-"+width+".png",output))});
  }
  await page.locator("[data-id=OC]").click();
  assert.equal(await page.locator("#table .selected").getAttribute("data-code"),"OC");
  await page.locator("[data-id=OM]").focus();
  await page.keyboard.press("Enter");
  assert.equal(await page.locator("#table .selected").getAttribute("data-code"),"OM");
  await page.locator("#month").focus();
  await page.keyboard.press("Home");
  assert.match(await page.textContent("#cursor"),/起始.*0\.00%/);
  await page.keyboard.press("End");
  assert.match(await page.textContent("#cursor"),/2026-12-25.*47\.20%/);
  await page.selectOption("#btc","F");
  await page.selectOption("#cost","2");
  assert.deepEqual(await page.locator("#table tr td:first-of-type").allTextContents(),["+37.33%","+38.37%"]);
  const [download]=await Promise.all([page.waitForEvent("download"),page.locator("#export").click()]);
  const csv=(await readFile(await download.path(),"utf8")).trim().split(/\r?\n/);
  assert.equal(csv.length,3);
  assert.equal(csv[2].split(",").slice(0,9).join(","),"okx,2023-12-25,F,2,normal,BCU,mix,fixed,OM");
  assert.equal(Number(csv[2].split(",")[csv[0].split(",").indexOf("net_pct")]).toFixed(2),"38.37");
  const result=await page.evaluate(()=>{
    let count=0,months=0,yrs=0;
    for(const [k,g] of Object.entries(archive.data)){
      k.split("/").forEach((v,j)=>$(keys[j]).value=v);
      if(groupKey()!==k)throw Error(k);
      $("source").dispatchEvent(new Event("change"));
      const w=$("btc").value==="W",hour=w&&$("mode").value==="normal";
      if(codes.length!==(w?4:2)||$("hourbox").hidden===hour||Boolean($("stress").children.length)!==w||$("yearcols").cells.length!==codes.length+4)throw Error(k);
      for(const [j,c] of codes.entries()){
        const t=g[c];
        const cells=$("table").rows[j].cells;
        if (cells[1].textContent!==pct(t.net_pct)||cells[3].textContent!==money(t.dd_pct)+"%"||
          cells[5].textContent!==signs(t.off_closed)||cells[6].textContent!==signs(t.off_open)||
          $("annual").rows.length!==t.years.length||+$("month").max!==t.months.length||
          $("chart").querySelectorAll("polyline")[j].points.length!==t.months.length+1||
          !$("cursor").textContent.includes(pct(t.net_pct))) throw Error(k+" "+c);
        count++;months+=t.months.length;yrs+=t.years.length;
      }
    }
    return [count,months,yrs];
  });
  assert.deepEqual(result,[1536,87168,7680]);
  await page.locator("#reset").click();
  assert.equal(await page.evaluate(()=>groupKey()),"okx/2023-12-25/W/1/normal/BCU/mix/fixed");
  assert.equal(await page.locator("#table .selected").getAttribute("data-code"),"HM");
  assert.match(await page.textContent("#decomp"),/\+4\.66 点/);
  assert.match(await page.textContent("#hour"),/15\.03% → 14\.80%/);
  assert.match(await page.textContent("#stress"),/1,745\.91/);
  assert.deepEqual(errors,[]);
  console.log("Offline report 7.8: 12 widths, 512 groups, 1536 paths, 87168 month ends, 7680 years, keyboard and CSV checked");
} finally {await browser.close()}
