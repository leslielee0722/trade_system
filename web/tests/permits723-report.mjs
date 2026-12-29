import assert from "node:assert/strict";
import {mkdir,readFile} from "node:fs/promises";
import {fileURLToPath} from "node:url";
import {chromium} from "playwright-core";

const base=new URL("../../交易思路/回测报告/2026-12-29-趋势启动和确认/趋势启动和确认.html",import.meta.url);
const out=new URL("../../reports/pools723-dashboard/",import.meta.url);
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
  assert.match(await text("#cards"),/75.95%.*20.70%.*9.24%/);
  assert.match(await text("#caution"),/30,985.*4,732.*43.88%.*38.78%/);
  assert.match(await text("#why"),/13,576.*13,374/);
  const count=await page.evaluate(()=>{
    const node=id=>document.getElementById(id),arc=JSON.parse(node("archive").textContent);
    const send=(id,v)=>{node(id).value=v;node(id).dispatchEvent(new Event("change"));};
    const assert=(ok,k)=>{if(!ok)throw Error(k);};
    let n=0;
    for(const [key,t] of Object.entries(arc.groups)){
      const [a,b,c]=key.split("/");
      send("venue",a);send("start",b);send("cost",c);
      const list=Object.keys(t.plans);
      for(const [index,id] of list.entries()){
        const ref=list[(index+13)%list.length];
        send("base",ref);send("plan",id);
        const q=t.plans[id];
        const cards=node("cards").querySelectorAll("dd");
        assert(cards.length===4 && cards[0].textContent===q.net_pct.toFixed(2)+"%",key+id);
        assert(!/NaN|Infinity|undefined/.test(node("why").textContent+node("readout").textContent+node("chart").innerHTML),id);
        assert(Number(node("scrub").max)===t.dates.length && node("readout").textContent.includes(ref),ref);
        assert(node("chart").querySelectorAll("circle").length===2,id);
        n++;
      }
      for(const b of document.querySelectorAll("nav button")){
        b.click();
        const v=node(b.dataset.view);
        assert(!v.hidden&&v.querySelector("table"),b.dataset.view);
        assert(!/NaN|Infinity|undefined/.test(v.textContent),b.dataset.view);
      }
      document.querySelector("nav button").click();
    }
    return n;
  });
  assert.equal(count,384);
  await page.reload();
  await page.locator("#scrub").press("Home");
  assert.match(await text("#readout"),/起算前.*668,000.00/);
  await page.locator("#scrub").press("ArrowRight");
  assert.match(await text("#readout"),/2023-12-31/);
  await page.locator("#scrub").press("End");
  assert.match(await text("#readout"),/2026-12-25.*1,175,364.71/);
  const [dl]=await Promise.all([page.waitForEvent("download"),page.locator("#csv").click()]);
  assert.equal(dl.suggestedFilename(),"okx-2023-12-25-1x-JF2-IW2.csv");
  const lines=(await readFile(await dl.path(),"utf8")).trim().split(/\r?\n/);
  assert.equal(lines.length,38);
  assert.match(lines.at(-1),/2026-12-25,JF2,1175364.713,IW2,/);
  for(const width of [1600,1440,1200,1024,945,928,766,700,681,660,480,401,390,360,320]){
    await page.setViewportSize({width,height:1360});
    for(const id of ["why","minute","guard","past"]){
      await page.locator('[data-view="'+id+'"]').click();
      assert.equal(await page.locator(".section:visible").count(),1);
      const over=await page.evaluate(()=>[document.documentElement,...document.querySelectorAll("main,section,.cards div,table,td,h2,dd,th,.readout")].filter(n=>n.scrollWidth>n.clientWidth+2).map(e=>e.tagName+"."+e.className).slice(0,6));
      assert.deepEqual(over,[],id+" at "+width+": "+over);
      assert(await page.evaluate(()=>[...document.querySelectorAll("select,button")].every(e=>e.clientHeight>=40 && e.getBoundingClientRect().right<=innerWidth+1)));
      if([1440,390,320].includes(width)&&["minute","why"].includes(id))await page.screenshot({path:fileURLToPath(new URL(id+"-"+width+".png",out)),fullPage:true});
    }
  }
  await page.locator('[data-view="guard"]').press("Enter");
  assert.match(await text("#guard"),/训练选择 JW/);
  await page.locator("details summary").press("Enter");
  assert.match(await text("details"),/方向许可/);
  assert.deepEqual(errors,[]);
  console.log("Verified 384 groups, 15 viewport widths, 4 views, keyboard, CSV, offline policy.");
} finally {await browser.close();}
