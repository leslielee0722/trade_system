import assert from "node:assert/strict";
import { readFile, mkdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright-core";

const file = new URL("../../交易思路/回测报告/2026-12-29-成交时点与资金占用/双池成交时点.html", import.meta.url);
const output = new URL("../../reports/pools711-dashboard/", import.meta.url);
await mkdir(output,{recursive:true});
const errors=[];
const browser=await chromium.launch({channel:"chrome"});
try {
  const page=await browser.newPage({offline:true,acceptDownloads:true});
  page.on("pageerror",e=>errors.push(e.message));
  page.on("request",r=>{if(!/^(file|blob):/.test(r.url()))errors.push(r.url())});
  await page.goto(file.href);
  await page.waitForSelector("#chart polyline",{timeout:5000});
  assert.deepEqual(await page.locator("#table tr td:first-of-type").allTextContents(),["+42.54%","+43.73%","+43.65%","+41.34%"]);
  assert.match(await page.textContent("#compare"),/\+7,961\.98 元/);
  assert.match(await page.textContent("#decomp"),/\+119\.30.*\+412\.81.*\+573\.71/);
  assert.match(await page.textContent("#cn-impact"),/−100\.87 元/);
  assert.match(await page.textContent("#incr"),/−784\.75/);
  for(const width of [320,375,390,620,621,768,801,920,976,1136,1200,1440]){
    await page.setViewportSize({width,height:950});
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    const overflow=await page.evaluate(()=>[document.documentElement,...document.querySelectorAll("section,td,th,button,select,.box")].filter(e=>!(e.closest("thead")&&getComputedStyle(e.closest("thead")).position==="absolute")&&e.scrollWidth>e.clientWidth+2).map(e=>[e.tagName,e.id,e.innerText.slice(0,25),e.scrollWidth-e.clientWidth]));
    assert.deepEqual(overflow,[],String(width)+" overflow "+JSON.stringify(overflow));
    if([320,390,801,1440].includes(width))await page.screenshot({fullPage:true,path:fileURLToPath(new URL("timing-"+width+".png",output))});
  }
  await page.locator("#relative").click();
  assert.match(await page.textContent("#cursor"),/暂停美股 \+1\.19 点/);
  await page.selectOption("#baseline","O");
  assert.match(await page.textContent("#cursor"),/原美股 −1\.19 点/);
  await page.selectOption("#baseline","U");
  await page.locator("#relative").click();
  await page.locator("[data-id=U]").click();
  assert.match(await page.textContent("#compare"),/基准收益率/);
  await page.locator("[data-id=F]").focus();
  await page.keyboard.press("Enter");
  assert.equal(await page.locator("#table .selected").getAttribute("data-code"),"F");
  await page.locator("#month").focus();
  await page.keyboard.press("Home");
  assert.match(await page.textContent("#cursor"),/起始.*0\.00%/);
  await page.keyboard.press("End");
  assert.match(await page.textContent("#cursor"),/2026-12-25.*42\.54%/);
  await page.selectOption("#baseline","O");
  assert.match(await page.textContent("#compare"),/−557\.64 元/);
  async function exportRows(){
    const [dl]=await Promise.all([page.waitForEvent("download"),page.locator("#export").click()]);
    return (await readFile(await dl.path(),"utf8")).trim().split(/\r?\n/).map(r=>r.split(","));
  }
  let csv=await exportRows();
  assert.equal(csv.length,5);
  assert.equal(csv[3].slice(0,8).join(","),"okx,2023-12-25,1,O,fixed,F,O,1");
  assert.equal(csv[3][csv[0].indexOf("id")],await page.evaluate(()=>String(group.F.id)));
  await page.selectOption("#view","min");
  csv=await exportRows();
  assert.equal(csv.length,3);
  assert.equal(csv[2].slice(0,8).join(","),"okx,2023-12-25,1,O,fixed,M,U,1");
  assert.match(await page.textContent("#compare"),/−1,573\.86 元/);
  await page.selectOption("#start","2017-01-01");
  assert.equal(await page.locator("#view").inputValue(),"us");
  assert.equal(await page.locator("#view option:disabled").count(),8);
  assert.match(await page.textContent("#parts"),/2020-05-08/);
  await page.selectOption("#start","2022-03-01");
  assert.match(await page.textContent("#parts"),/2022-05-10/);
  await page.selectOption("#source","binance");
  assert.equal(await page.locator("#view option:disabled").count(),0);
  await page.selectOption("#cn","D");
  assert.match(await page.textContent("#disclaimer"),/延后/);
  const result=await page.evaluate(()=>{
    let count=0,months=0,yrs=0,checks=0;
    for(const [k,g] of Object.entries(archive.data)){
      k.split("/").forEach((v,i)=>{$(keys[i]).value=v});
      const seen=new Set();
      for(const view of Object.keys(views)){
        if(views[view].some(c=>!(c in g))) continue;
        $("view").value=view;choose();
        if(groupKey()!==k || $("table").rows.length!==codes.length||$("baseline").options.length!==codes.length)throw Error(k+" selector "+view);
        for(const [j,c] of codes.entries()){
          seen.add(c);
          const t=g[c];
          const cells=$("table").rows[j].cells;
          if(cells[1].textContent!==pct(t.net_pct)||cells[3].textContent!==money(t.dd_pct)+"%"||
            cells[5].textContent!==signs(t.off_closed)||cells[6].textContent!==signs(t.off_open)||
            $("annual").rows.length!==t.years.length||+$("month").max!==t.months.length||
            $("chart").querySelectorAll("polyline")[j].points.length!==t.months.length+1||
            !$("cursor").textContent.includes(pct(t.net_pct)))throw Error(k+" "+c);
          for(const b of codes){
            selected=c;$("baseline").value=b;draw(false);checks++;
            const o=g[b];
            if(!$("foreign").textContent.includes(signs(t.BTC01))||c!==b&&(
              !$("compare").textContent.includes(signs(t.off_closed-o.off_closed))||
              !$("compare").textContent.includes(signs(t.ending-o.ending))))throw Error(k+" difference "+b+" "+c);
            if(/NaN|undefined|Infinity/.test(document.querySelector("main").textContent))throw Error(k);
          }
        }
      }
      if(seen.size!==Object.keys(g).length)throw Error(k+" Hidden scenario "+Object.keys(g).filter(c=>!seen.has(c)));
      for(const t of Object.values(g)){count++;months+=t.months.length;yrs+=t.years.length}
    }
    return [count,months,yrs,checks];
  });
  assert.deepEqual(result,[1472,77344,6880,6464]);
  await page.locator("#reset").click();
  assert.equal(await page.evaluate(()=>groupKey()),"okx/2023-12-25/1/O/fixed");
  assert.equal(await page.locator("#table .selected").getAttribute("data-code"),"O");
  assert.equal(await page.locator("#baseline").inputValue(),"U");
  assert.equal(await page.locator("#view").inputValue(),"us");
  assert.deepEqual(errors,[]);
  console.log("Offline report 7.11 verified with 12 widths, 64 groups, 1472 paths, 6464 comparisons, 77344 month ends, 6880 years, keyboard and CSV");
} finally {await browser.close()}
