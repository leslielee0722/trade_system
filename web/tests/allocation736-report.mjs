import assert from "node:assert/strict";
import {mkdir,readFile} from "node:fs/promises";
import {fileURLToPath} from "node:url";
import {chromium} from "playwright-core";

const base=new URL("../../交易思路/回测报告/2026-12-30-被动超限与新仓准入/被动超限与新仓准入.html",import.meta.url);
const out=new URL("../../reports/pools736-dashboard/",import.meta.url);
await mkdir(out,{recursive:true});
const browser=await chromium.launch({channel:"chrome"});
try {
  const page=await browser.newPage({offline:true,acceptDownloads:true});
  const errors=[];
  page.setDefaultTimeout(5000);
  page.on("pageerror",e=>errors.push(e.message));
  page.on("request",r=>{if(!/^(file|blob):/.test(r.url()))errors.push(r.url());});
  page.on("console",c=>{if(c.type()==="error")errors.push(c.text());});
  await page.goto(base.href);
  const text=async s=>(await page.locator(s).innerText()).replaceAll(/\s+/g," ");
  assert.deepEqual(errors,[]);

  assert.match(await text("#cards"),/49.07%.*14.22%.*10.74%.*18.93%/);
  assert.match(await text("#compare"),/224,752.*103,029/);
  const count=await page.evaluate(()=>{
    const node=id=>document.getElementById(id),arc=JSON.parse(node("archive").textContent);
    const send=(id,v)=>{node(id).value=v;node(id).dispatchEvent(new Event("change"));};
    const assert=(ok,k)=>{if(!ok)throw Error(k);};
    let n=0;
    for(const [key,t] of Object.entries(arc.groups)){
      const [a,b,c]=key.split("/");
      send("venue",a);send("start",b);send("cost",c);
      for(const plan of ["IW","IF","JW","JF"])for(const v of ["O","H"])for(const pair of ["BCU-BC","BCU-BU","BU-B","BC-B"]){
        send("plan",plan);send("pair",pair);send("volume",v);
        const [x,y]=pair.split("-").map(s=>t.rows["B"+v+plan+"_"+s]);
        const fmt=(a,d=2)=>a.toLocaleString("zh-CN",{minimumFractionDigits:d,maximumFractionDigits:d});
        const cards=node("cards").querySelectorAll("dd");
        assert(cards.length===4 && cards[0].textContent===fmt(x.net_pct)+"%",key+plan);
        assert(cards[3].textContent.includes(fmt(x.ending-y.ending,0)),key+pair);
        assert(Number(node("scrub").max)===t.days.length && node("chart").querySelectorAll("circle").length===2,key);
        for(const id of ["nav","gap"]){
          document.querySelector('[data-chart="'+id+'"]').click();
          for(const r of [x,y])assert(node("readout").textContent.includes(fmt(r.series.at(-1))),key+pair);
          assert(node("readout").textContent.includes(fmt(x.series.at(-1)-y.series.at(-1))),key+pair);
          assert(!/NaN|Infinity|undefined/.test(node("chart").innerHTML+node("readout").textContent),key+pair);
        }
        for(const tab of document.querySelectorAll("nav button")){
          tab.click();
          const block=node(tab.dataset.view);
          assert(!block.hidden&&block.querySelector("tbody tr"),tab.dataset.view);
          assert(!/NaN|Infinity|undefined/.test(block.textContent),tab.dataset.view+key);
        }
        document.querySelector("nav button").click();n++;
      }
    }
    return n;
  });
  assert.equal(count,512);
  await page.reload();
  await page.locator("#plan").selectOption("JF");
  assert.match(await text("#cards"),/71.51%.*8.98%.*-13,451/);
  assert.match(await text("#compare"),/73.53%.*20.14%.*339,502/);
  await page.locator('[data-view="time"]').click();
  assert.match(await text("#time"),/2017-01-01.*9.14%.*7.82%.*20.14%.*16.86%/);
  await page.locator('[data-chart="gap"]').press("Enter");
  assert.match(await text("#legend"),/三市 减 BTC＋商品/);
  await page.locator("#scrub").press("Home");
  assert.match(await text("#readout"),/起算前.*668,000.00/);
  await page.locator("#scrub").press("ArrowRight");
  assert.match(await text("#readout"),/2023-12-31/);
  await page.locator("#scrub").press("End");
  assert.match(await text("#readout"),/2026-12-25.*1,145,719.54/);
  const [dl]=await Promise.all([page.waitForEvent("download"),page.locator("#csv").click()]);
  assert.equal(dl.suggestedFilename(),"okx-2023-12-25-1x-JF-O-BCU-BC.csv");
  const lines=(await readFile(await dl.path(),"utf8")).trim().split(/\r?\n/);
  assert.equal(lines.length,38);
  assert.match(lines.at(-1),/2026-12-25,JF-O,BCU,BC,1145719.540,1159170.2/);
  for(const width of [1600,1440,1200,1024,945,928,766,700,681,660,480,401,390,360,320]){
    await page.setViewportSize({width,height:1360});
    for(const id of ["compare","time","limits","cash","past"]){
      await page.locator('[data-view="'+id+'"]').click();
      assert.equal(await page.locator(".section:visible").count(),1);
      const over=await page.evaluate(()=>[document.documentElement,...document.querySelectorAll("main,section,.cards div,table,td,h2,dd,th,.readout")].filter(n=>n.scrollWidth>n.clientWidth+2).map(e=>e.tagName+"."+e.className).slice(0,6));
      assert.deepEqual(over,[],id+" at "+width+": "+over);
      assert(await page.evaluate(()=>[...document.querySelectorAll("select,button")].every(e=>e.clientHeight>=40 && e.getBoundingClientRect().right<=innerWidth+1)));
      if([1440,390,320].includes(width)&&["compare","time","limits"].includes(id))await page.screenshot({path:fileURLToPath(new URL(id+"-"+width+".png",out)),fullPage:true});
    }
  }
  await page.locator('[data-view="limits"]').press("Enter");
  assert.match(await text("#limits"),/1,474.*265/);
  assert.deepEqual(errors,[]);
  console.log("Verified",count,"paired settings, five detail views, 15 widths, offline export & keyboard");
}finally{await browser.close();}
