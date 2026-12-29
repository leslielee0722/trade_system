import assert from "node:assert/strict";
import {mkdir,readFile} from "node:fs/promises";
import {fileURLToPath} from "node:url";
import {chromium} from "playwright-core";

const base=new URL("../../交易思路/回测报告/2026-12-30-分钟执行与盈利滚仓/分钟执行与盈利滚仓.html",import.meta.url);
const out=new URL("../../reports/pools731-dashboard/",import.meta.url);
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
  assert.match(await text("#caution"),/31.71%.*42.18%.*49.07%/);
  assert.match(await text("#layers"),/224,752.*103,029/);
  assert.match(await text("#interval"),/1.59%.*-0.32%.*3.79%/);
  const count=await page.evaluate(()=>{
    const node=id=>document.getElementById(id),arc=JSON.parse(node("archive").textContent);
    const send=(id,v)=>{node(id).value=v;node(id).dispatchEvent(new Event("change"));};
    const assert=(ok,k)=>{if(!ok)throw Error(k);};
    let n=0;
    for(const [key,t] of Object.entries(arc.groups)){
      const [a,b,c]=key.split("/");
      send("venue",a);send("start",b);send("cost",c);
      for(const plan of ["IW","IF","JW","JF"])for(const base of ["K2","D2","S0","S1"])for(const block of ["30","90","180"]){
        const id=plan+"S";
        send("plan",plan);send("base",base);send("block",block);
        const band=t.bands[id+"2-"+plan+base+"-"+block];
        assert(node("interval").textContent.includes(band[0].toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2})+"%"),"Interval");
        assert(node("interval").textContent.includes(block+" 日"),"Block length");
        const cards=node("cards").querySelectorAll("dd");
        assert(cards.length===4&&cards[0].textContent===t.rows[id+"2"].net_pct.toFixed(2)+"%",key+id);
        assert(!/NaN|Infinity|undefined/.test(node("readout").textContent+node("chart").innerHTML),id);
        assert(Number(node("scrub").max)===t.days.length && node("chart").querySelectorAll("circle").length===3,id);
        for(const d of [0,1,2]){
          const q=t.rows[id+d];
          assert(node("caution").textContent.includes(q.net_pct.toFixed(2)+"%"),id+d);
          assert(node("readout").textContent.includes(q.series.at(-1).toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:2})),id+d);

        }
        for(const button of document.querySelectorAll("nav button")){
          button.click();
          const v=node(button.dataset.view);
          assert(!v.hidden&&v.querySelector("table"),button.dataset.view);
          assert(!/NaN|Infinity|undefined/.test(v.textContent),button.dataset.view);
        }
        document.querySelector("nav button").click();n++;
      }
    }
    return n;
  });
  assert.equal(count,768);
  await page.reload();
  await page.locator("#plan").selectOption("JF");
  assert.match(await text("#interval"),/2.85%.*0.18%.*6.13%/);
  assert.match(await text("#layers"),/328,600.*149,120/);
  await page.locator("#scrub").press("Home");
  assert.match(await text("#readout"),/起算前.*668,000.00/);
  await page.locator("#scrub").press("ArrowRight");
  assert.match(await text("#readout"),/2023-12-31/);
  await page.locator("#scrub").press("End");
  assert.match(await text("#readout"),/2026-12-25.*1,145,719.54/);
  const [dl]=await Promise.all([page.waitForEvent("download"),page.locator("#csv").click()]);
  assert.equal(dl.suggestedFilename(),"okx-2023-12-25-1x-JFS.csv");
  const lines=(await readFile(await dl.path(),"utf8")).trim().split(/\r?\n/);
  assert.equal(lines.length,38);
  assert.match(lines.at(-1),/2026-12-25,JFS,\d+\.\d+,\d+\.\d+,1145719.540,/);
  for(const width of [1600,1440,1200,1024,945,928,766,700,681,660,480,401,390,360,320]){
    await page.setViewportSize({width,height:1360});
    for(const id of ["layers","capacity","risk","markets","history"]){
      await page.locator('[data-view="'+id+'"]').click();
      assert.equal(await page.locator(".section:visible").count(),1);
      const over=await page.evaluate(()=>[document.documentElement,...document.querySelectorAll("main,section,.cards div,table,td,h2,dd,th,.readout")].filter(n=>n.scrollWidth>n.clientWidth+2).map(e=>e.tagName+"."+e.className).slice(0,6));
      assert.deepEqual(over,[],id+" at "+width+": "+over);
      assert(await page.evaluate(()=>[...document.querySelectorAll("select,button")].every(e=>e.clientHeight>=40 && e.getBoundingClientRect().right<=innerWidth+1)));
      if([1440,390,320].includes(width)&&["capacity","layers","risk"].includes(id))await page.screenshot({path:fileURLToPath(new URL(id+"-"+width+".png",out)),fullPage:true});
    }
  }
  await page.locator('[data-view="risk"]').press("Enter");
  assert.match(await text("#risk"),/2.85%.*0.18%.*6.13%/);
  await page.locator("details summary").first().press("Enter");
  assert.match(await text("details:first-of-type"),/风险预算/);
  assert.deepEqual(errors,[]);
  console.log("Verified",count,"paired settings, five detail views, 15 widths, offline export & keyboard");
}finally{await browser.close();}
