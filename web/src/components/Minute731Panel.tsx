import { useState } from "react";
import { ArrowUpRight, ChevronDown } from "lucide-react";
import type { MinuteStudy731, Pools74Status } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { fmtNum, fmtPct, fmtSignedNum } from "../utils/format";
import { TimeText } from "./TimeText";

const titles = ["小时基准 · 两级", "单次限价 · 两级", "分次限价 · 不追加", "分次限价 · 一级", "分次限价 · 两级"];
const money = (amount:number) => fmtSignedNum(Math.abs(amount)<0.005 ? 0 : amount);

function Comparison({s,tz}:{s:MinuteStudy731;tz:DisplayTimezone}) {
  const [group,setGroup] = useState("JW");
  const rows = s.books.filter(b=>b.id.startsWith(group));
  const [hour,one,none,first,two] = rows;
  const deltas = [none,first,one,hour];
  const attempted = two.orders > 0;
  const fill = attempted ? Math.min(100,100*two.received/two.registered) : 0;
  const active = rows.some(b=>b.fills);
  return <>
    <div className="ch714-tools">
      <label>信号与首仓预算
        <select value={group} onChange={e=>setGroup(e.target.value)}>
          <option value="JW">JW · 原通道，调整预算</option>
          <option value="IW">IW · 原通道，原预算</option>
          <option value="JF">JF · 均线距离，调整预算</option>
          <option value="IF">IF · 均线距离，原预算</option>
        </select>
      </label>
      <span>截至 <TimeText value={s.as_of} tz={tz} compact={false} /> · 已日结 {s.days} 天</span>
    </div>
    <p className="muted">{group.startsWith("J") ? "BTC 首仓风险预算提高 50%，商品减半。" : "BTC 和商品沿用原预算。"}中长线信号按日生成，整点后回放已结束的分钟。每次最多尝试 5 分钟，盈利后最多追加两级。</p>
    <div aria-live="polite">
      {rows.some(b=>b.halted) && <p className="amber">本组有模拟账户已停机。</p>}
      {rows.some(b=>b.pending_stop) && <p className="amber">保护单尚未全部成交。剩余 BTC 持仓仍承担价格风险。</p>}
      {rows.some(b=>b.waiting) && <p className="amber">美股或商品仍有退出排队，余仓继续计入权益。</p>}
      {attempted && <div className="min731-fill">
        <div>
          <span>两级滚仓 · BTC 数量成交率</span>
          <strong>{fmtPct(fill,false)}</strong>
          <div role="meter" aria-label="BTC 数量成交率" aria-valuemin={0} aria-valuemax={100} aria-valuenow={fill}>
            <div style={{width:fill+"%"}} />
          </div>
        </div>
        <div><span>已成交 / 已登记 BTC</span><strong>{fmtNum(two.received,4)} / {fmtNum(two.registered,4)}</strong></div>
        <div><span>有成交 / 申请次数</span><strong>{two.completed} / {two.orders}</strong></div>
        <div><span>拦截并发开仓</span><strong>{two.conflicts} 笔</strong></div>
      </div>}
      {active ? <>
        <p>两级分次滚仓相对各方案的净利差，单位 USDT</p>
        <dl className="cap713-main" aria-label="两级分次滚仓增益">
          {deltas.map((b,i)=>{
            const delta=two.equity-b.equity;
            return <div key={b.id}>
              <dt>{["对不追加","对只追加一级","对单次限价","对小时基准"][i]}</dt>
              <dd className={Math.abs(delta)<0.005 ? "" : delta>0 ? "green":"red"}>{money(delta)}</dd>
              <small className="muted">已平差 {money(two.closed-b.closed)}</small>
            </div>;
          })}
        </dl>
        {!two.adds && <p className="muted">分次两级账户尚未追加。当前差额不能归因于滚仓。</p>}
      </> : <p>{attempted ? "已有 BTC 申请，尚未确认任何模拟成交。" : "等待首次模拟成交。此时没有可比较的滚仓收益。"}</p>}
    </div>
    <details>
      <summary>查看五种执行方式与资金占用 <ChevronDown size={15} aria-hidden /></summary>
      <p className="muted">开始于 <TimeText value={s.start} tz={tz} compact={false} />。每种模拟各以 65,000 USDT 起算，内部由 BTC、商品和美股共享。各组不可相加。沪深独立核算。</p>
      <p className="muted">名义占用和止损距离风险均占当前权益的百分比，后者未含跳空和滑点。单次限价只尝试 1 分钟。与小时基准的差额还包含保护执行和同小时资金冲突的影响。</p>
      {rows.map((b,i)=><article key={b.id} className="cap713-row">
        <strong>{titles[i]}<small className="muted">{b.id}{b.halted ? " · 已停机" : ""}{b.pending_stop ? " · 保护待成交" : ""}</small></strong>
        <dl>
          <div><dt>权益</dt><dd>{fmtNum(b.equity)}</dd></div>
          <div><dt>完整已平</dt><dd>{money(b.closed)}</dd></div>
          <div><dt>未完周期</dt><dd>{money(b.open_net)}</dd></div>
          <div><dt>日末最大回撤</dt><dd>{s.days ? fmtPct(b.dd_pct,false) : "待日结"}</dd></div>
          <div><dt>名义占用</dt><dd>{fmtPct(b.gross_pct,false)}</dd></div>
          <div><dt>止损距离风险</dt><dd>{fmtPct(b.risk_pct,false)}</dd></div>
          <div><dt>一 / 二级次数</dt><dd>{b.first} / {b.second}</dd></div>
          <div><dt>BTC 成交率</dt><dd>{b.registered ? fmtPct(100*b.received/b.registered,false) : "—"}</dd></div>
          <div><dt>部分 / 未成交</dt><dd>{i ? (b.completed-b.full)+" / "+(b.orders-b.completed) : "—"}</dd></div>
          <div><dt>保护退出次数</dt><dd>{i ? b.protected : "—"}</dd></div>
          <div><dt>交易成本</dt><dd>{fmtNum(b.fees)}</dd></div>
          <div><dt>资金费净支出</dt><dd>{money(b.funding)}</dd></div>
        </dl>
      </article>)}
    </details>
  </>;
}

export function Minute731Panel({snapshot,failed,tz}:{
  snapshot:Pools74Status|null;failed:boolean;tz:DisplayTimezone;
}) {
  const s=snapshot?.minute_study;
  const delayed=s && (snapshot.status==="stale" ||
    (snapshot.as_of && Date.parse(snapshot.as_of)-Date.parse(s.as_of)>=3_600_000));
  return <section className="cap713 ch714 bud718 min731" aria-label="分钟成交与滚仓">
    <div className="between">
      <div className="row">
        <h2>分钟成交与滚仓</h2><span className="chip blue">只读模拟</span>
      </div>
      <a className="btn btn-sm" href="/api/strategy/pools74/report731" target="_blank" rel="noopener noreferrer">
        7.28–7.31 资金占用与执行 <ArrowUpRight size={16} aria-hidden />
      </a>
    </div>
    {failed || snapshot?.status==="error" ? <p className="red">暂时无法读取分钟对照。</p>
      : snapshot?.minute_error===true ? <p className="amber">分钟对照延后，其他模拟独立更新。</p>
      : snapshot?.minuteInvalid ? <p className="amber">分钟成交记录未通过核验，已隐藏本次差额。</p>
      : !s || snapshot.status==="waiting" ? <p className="muted">等待分钟对照开始记录。</p>
      : <>
        {delayed ? <p className="amber">分钟对照已过期，以下仅为上次记录。</p>
          : snapshot.status==="partial" && <p className="amber">部分行情尚未更新，请核对分钟对照截止时间。</p>}
        <Comparison s={s} tz={tz} />
      </>}
  </section>;
}
