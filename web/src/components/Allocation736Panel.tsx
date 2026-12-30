import { useState } from "react";
import { ArrowUpRight, ChevronDown } from "lucide-react";
import type { AllocationStudy736, Pools74Status } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { fmtNum, fmtPct, fmtSignedNum } from "../utils/format";
import { TimeText } from "./TimeText";

const baskets = ["BTC、商品、美股", "BTC、商品", "BTC、美股", "仅 BTC"];
const choices = [
  ["美股加入 BTC 和商品",0,1,"us"],
  ["商品加入 BTC 和美股",0,2,"commodity"],
  ["美股加入 BTC",2,3,"us"],
  ["商品加入 BTC",1,3,"commodity"],
] as const;
const money = (x:number) => fmtSignedNum(Math.abs(x)<0.005 ? 0 : x);

function Allocation({s,tz}:{s:AllocationStudy736;tz:DisplayTimezone}) {
  const [group,setGroup]=useState("JW");
  const [pair,setPair]=useState(0);
  const rows=s.books.filter(b=>b.id.startsWith(group));
  const [,i,j,field]=choices[pair];
  const a=rows[i], b=rows[j];
  const label=field==="us" ? "美股" : "商品";
  const gap=a.equity-b.equity;
  const delta=[gap,a[field],gap-a[field],a.closed-b.closed];
  const active=!!(a.fills || b.fills);
  const risk=[a,b].some(x=>x.btc_pct>90 || x.gross_pct>98 || x.risk_pct>8);
  return <>
    <div className="ch714-tools">
      <label>资金对照
        <select value={pair} onChange={e=>setPair(Number(e.target.value))}>
          {choices.map(([name],k)=><option key={name} value={k}>{name}</option>)}
        </select>
      </label>
      <label>BTC 方向与预算
        <select value={group} onChange={e=>setGroup(e.target.value)}>
          <option value="JW">JW · 原通道，调整预算</option>
          <option value="IW">IW · 原通道，原预算</option>
          <option value="JF">JF · 均线距离，调整预算</option>
          <option value="IF">IF · 均线距离，原预算</option>
        </select>
      </label>
    </div>
    <div aria-live="polite">
      <p className="muted">{baskets[i]} 减去 {baskets[j]} · 各从 65,000 USDT 起算 · 截至 <TimeText value={s.as_of} tz={tz} compact={false} /></p>
      {active ? <>
        <dl className="cap713-main" aria-label="品类增量分解">
          {delta.map((x,k)=><div key={k}>
            <dt>{["整账净利差",label+"自身净利","其他品类变化","完整已平差"][k]}</dt>
            <dd className={Math.abs(x)<0.005 ? "" : x>0 ? "green":"red"}>{money(x)}</dd>
          </div>)}
        </dl>
        <p className="muted">整账净利差含未平仓，等于{label}自身净利加其他品类变化。完整已平差只看已结束的周期。</p>
      </> : <p>两组均无模拟成交，等待首个可比较的交易机会。</p>}
      {risk && <p className="amber">持仓变动后已超过新增额度。减仓和保护仍生效，下一次申请将重新核算。</p>}
      {[a,b].some(x=>x.halted) && <p className="amber">所选账户中有已停机的模拟。</p>}
      {[a,b].some(x=>x.pending_stop || x.waiting) && <p className="amber">尚有退出未完成，剩余持仓仍占用额度。</p>}
      <div className="permit723-signal">
        <span>加入{label}的账户</span>
        <span>商品与美股候选 <strong>{a.proposals}</strong></span>
        <span>额度拦截 <strong>{a.blocked_new}</strong></span>
        <span>滚仓优先 <strong>{a.conflicts}</strong></span>
        <span>模拟开仓 <strong>{a.opened}</strong></span>
      </div>
    </div>
    <details>
      <summary>核对四个账户的额度与成交 <ChevronDown size={15} aria-hidden /></summary>
      <p className="muted">开始于 <TimeText value={s.start} tz={tz} compact={false} />，已日结 {s.days} 天。资金独立模拟，四个结果不可相加，沪深另计。{group[0]==="J" ? "BTC 首仓风险提高一半，商品减半。" : "使用原风险预算。"} 只在盈利后追加，最多两级。</p>
      <p className="muted">按申请时可见的价格、已有仓位和本批交易费，核对 BTC 90%、总名义 98% 与到保护线的回吐距离 8%。这些是新增额度，持有期间可能越线。候选只计商品与美股新增，退出优先，滚仓已锁定的申请不重复计为额度拦截。获准后仍有量价约束。</p>
      {rows.map((x,k)=><article className="cap713-row" key={x.id}>
        <strong>{baskets[k]}<small className="muted">{x.id}{x.halted ? " · 已停机" : ""}{x.pending_stop ? " · 保护待成交" : ""}</small></strong>
        <dl>
          <div><dt>权益</dt><dd>{fmtNum(x.equity)}</dd></div>
          <div><dt>完整已平</dt><dd>{money(x.closed)}</dd></div>
          <div><dt>未完周期</dt><dd>{money(x.open_net)}</dd></div>
          <div><dt>最大回撤</dt><dd>{s.days ? fmtPct(x.dd_pct,false) : "待日结"}</dd></div>
          <div><dt>名义占用</dt><dd>{fmtPct(x.gross_pct,false)}</dd></div>
          <div><dt>BTC 占用</dt><dd>{fmtPct(x.btc_pct,false)}</dd></div>
          <div><dt>到保护线</dt><dd>{fmtPct(x.risk_pct,false)}</dd></div>
          <div><dt>一 / 二级追加</dt><dd>{x.first} / {x.second}</dd></div>
          <div><dt>额度拦截</dt><dd>{x.blocked_new}</dd></div>
          <div><dt>其中 BTC 超限</dt><dd>{x.blocked_existing}</dd></div>
          <div><dt>其中计费后超限</dt><dd>{x.blocked_fees}</dd></div>
          <div><dt>最近拦截日 · UTC</dt><dd>{x.last_block ?? "—"}</dd></div>
        </dl>
      </article>)}
    </details>
  </>;
}

export function Allocation736Panel({snapshot,failed,tz}:{
  snapshot:Pools74Status|null;failed:boolean;tz:DisplayTimezone;
}) {
  const s=snapshot?.allocation_study;
  const delayed=s && (snapshot.status==="stale" ||
    (snapshot.as_of && Date.parse(snapshot.as_of)-Date.parse(s.as_of)>=3_600_000));
  return <section className="cap713 ch714 bud718 min731 alloc736" aria-label="三市资金对照">
    <div className="between">
      <div className="row"><h2>三市资金对照</h2><span className="chip blue">只读模拟</span></div>
      <a className="btn btn-sm" href="/api/strategy/pools74/report736" target="_blank" rel="noopener noreferrer">
        7.32–7.36 资金与收益 <ArrowUpRight size={16} aria-hidden />
      </a>
      <a className="btn btn-sm" href="/api/strategy/pools74/archive752" target="_blank" rel="noopener noreferrer">
        7.52 最新研究 <ArrowUpRight size={16} aria-hidden />
      </a>
    </div>
    {failed || snapshot?.status==="error" ? <p className="red">暂时无法读取三市资金对照。</p>
      : snapshot?.allocation_error===true ? <p className="amber">资金对照已延后，保留先前账户记录。</p>
      : snapshot?.allocationInvalid ? <p className="amber">三市资金对照未通过核验，已隐藏差额。</p>
      : !s || snapshot.status==="waiting" ? <p className="muted">等待首份三市资金对照记录。</p>
      : <>
        {delayed ? <p className="amber">三市资金对照已过期，以下仅为上次记录。</p>
          : snapshot.status==="partial" && <p className="amber">部分数据尚未更新，请核对资金对照时间。</p>}
        <Allocation s={s} tz={tz} />
      </>}
  </section>;
}
