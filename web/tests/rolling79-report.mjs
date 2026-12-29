import assert from "node:assert/strict";
import { readFile, mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const file = new URL("../../交易思路/回测报告/2026-12-29-滚仓与资金效率/双池滚仓归因.html", import.meta.url);
const output = new URL("../../reports/pools79-dashboard/", import.meta.url);
await mkdir(output,{recursive:true});
const errors=[];
const browser=await chromium.launch({channel:"chrome"});
try {
  const page=await browser.newPage({offline:true,acceptDownloads:true});
  page.on("pageerror",e=>errors.push(e.message));
  page.on("request",r=>{if(!/^(file|blob):/.test(r.url()))errors.push(r.url())});
  await page.goto(file.href);
  await page.waitForSelector("#chart polyline",{timeout:5000});
  assert.deepEqual(await page.locator("#table tr td:first-of-type").allTextContents(),["+22.09%","+39.22%","+42.54%"]);
  assert.match(await page.textContent("#compare"),/\+22,163\.75 元/);
  assert.match(await page.textContent("#compare"),/\+0\.33 个百分点/);
  assert.match(await page.textContent("#incr"),/\+5,097\.36.*\+3,078\.30/);
  assert.match(await page.textContent("#attr-note"),/−2,019\.07/);
  assert.match(await page.textContent("#risk"),/−3,098\.93/);
  assert.match(await page.textContent("#stress"),/\+2,294\.67 → −302\.84/);
  for(const width of [320,375,390,620,621,768,801,920,976,1136,1200,1440]){
    await page.setViewportSize({width,height:950});
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    const overflow=await page.evaluate(()=>[document.documentElement,...document.querySelectorAll("section,td,th,button,select,.box")].filter(e=>!(e.closest("thead")&&getComputedStyle(e.closest("thead")).position==="absolute")&&e.scrollWidth>e.clientWidth+2).map(e=>[e.tagName,e.id,e.innerText.slice(0,25),e.scrollWidth-e.clientWidth]));
    assert.deepEqual(overflow,[],String(width)+" overflow "+JSON.stringify(overflow));
    if([320,390,801,1440].includes(width))await page.screenshot({fullPage:true,path:fileURLToPath(new URL("rolling-"+width+".png",output))});
  }
  await page.locator("[data-id=Z]").click();
  assert.equal(await page.locator("#table .selected").getAttribute("data-code"),"Z");
  await page.locator("[data-id=L]").focus();
  await page.keyboard.press("Enter");
  assert.equal(await page.locator("#table .selected").getAttribute("data-code"),"L");
  await page.locator("#month").focus();
  await page.keyboard.press("Home");
  assert.match(await page.textContent("#cursor"),/起始.*0\.00%/);
  await page.keyboard.press("End");
  assert.match(await page.textContent("#cursor"),/2026-12-25.*42\.54%/);
  assert.match(await page.textContent("#compare"),/\+114,437\.46 元/);
  await page.selectOption("#baseline","zero");
  await page.locator("[data-id=W]").click();
  assert.match(await page.textContent("#compare"),/\+136,601\.21 元/);
  async function exportRows(){
    const [dl]=await Promise.all([page.waitForEvent("download"),page.locator("#export").click()]);
    return (await readFile(await dl.path(),"utf8")).trim().split(/\r?\n/).map(r=>r.split(","));
  }
  let csv=await exportRows();
  assert.equal(csv.length,6);
  assert.equal(csv[5].slice(0,8).join(","),"okx,2023-12-25,1,BCU,OC,mix,fixed,V2");
  assert.equal(csv[4][csv[0].indexOf("initial")],"");
  assert.equal(csv[3][csv[0].indexOf("firsts")],"11");
  await page.selectOption("#plan","HM");
  await page.selectOption("#cost","2");
  assert.deepEqual(await page.locator("#table tr td:first-of-type").allTextContents(),["+19.54%","+32.50%","+37.29%"]);
  csv=await exportRows();
  assert.equal(csv.length,4);
  assert.equal(csv[3].slice(0,8).join(","),"okx,2023-12-25,2,BCU,HM,mix,fixed,W");
  assert.equal(Number(csv[3][csv[0].indexOf("net_pct")]).toFixed(2),"37.29");
  const result=await page.evaluate(()=>{
    let count=0,months=0,yrs=0;
    for(const [k,g] of Object.entries(archive.data)){
      k.split("/").forEach((v,j)=>$(keys[j]).value=v);
      if(groupKey()!==k)throw Error(k);
      $("source").dispatchEvent(new Event("change"));
      const original=$("plan").value==="OC", bcu=$("arm").value==="BCU";
      if(codes.length!==3||$("hourbox").hidden===original||$("matched").hidden===original||$("omit").hidden===bcu||$("yearcols").cells.length!==7)throw Error(k);
      if(original&&!$("risk").textContent.includes(signs(g.V2.ending-g.V1.ending)))throw Error(k+" reserves");
      if(bcu&&!$("stress").textContent.includes(signs(archive.concentration[k.split("/").slice(0,3).join("/")].august.remaining)))throw Error(k+" deletion");
      for(const [j,c] of codes.entries()){
        const t=g[c];
        const cells=$("table").rows[j].cells;
        if (cells[1].textContent!==pct(t.net_pct)||cells[3].textContent!==money(t.dd_pct)+"%"||
          cells[5].textContent!==signs(t.off_closed)||cells[6].textContent!==signs(t.off_open)||
          $("annual").rows.length!==t.years.length||+$("month").max!==t.months.length||
          $("chart").querySelectorAll("polyline")[j].points.length!==t.months.length+1||
          !$("cursor").textContent.includes(pct(t.net_pct))) throw Error(k+" "+c);
        for(const b of ["prev","zero"]){
          selected=c;
          $("baseline").value=b;
          draw(false);
          const o=g[c==="W"&&b==="prev"?"L":"Z"];
          if(!$("decomp").textContent.includes(signs(t.BTC01))||c!=="Z"&&(
            !$("incr").textContent.includes(signs(t.off_ending-o.off_ending))||
            !$("compare").textContent.includes(signs(t.ending-o.ending))))throw Error(k+" attribution "+b+" "+c);
          if(/NaN|undefined|Infinity/.test(document.querySelector("main").textContent))throw Error(k);
        }
      }
      for(const t of Object.values(g)){count++;months+=t.months.length;yrs+=t.years.length}
    }
    return [count,months,yrs];
  });
  assert.deepEqual(result,[2688,152544,13440]);
  await page.locator("#reset").click();
  assert.equal(await page.evaluate(()=>groupKey()),"okx/2023-12-25/1/BCU/OC/mix/fixed");
  assert.equal(await page.locator("#table .selected").getAttribute("data-code"),"W");
  assert.equal(await page.locator("#baseline").inputValue(),"prev");
  assert.match(await page.textContent("#hour"),/14\.76% → 14\.82%/);
  assert.deepEqual(errors,[]);
  console.log("Offline report 7.9: 12 widths, 768 groups, 2688 paths, 152544 month ends, 13440 years, keyboard and CSV checked");
} finally {await browser.close()}
