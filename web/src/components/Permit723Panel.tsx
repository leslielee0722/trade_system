import { useState } from "react";
import { ArrowUpRight, ChevronDown } from "lucide-react";
import type { PermitStudy723, Pools74Status } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { fmtNum, fmtPct, fmtSignedNum } from "../utils/format";
import { TimeText } from "./TimeText";

const labels = ["原通道", "只换试仓", "只换直接与确认", "两步都换"];
function eventName(code: number) {
  if (!code) return "无触发";
  return (code > 0 ? "多头" : "空头") + (Math.abs(code) === 2 ? "确认" : "试仓");
}

function Comparison({s,tz}:{s:PermitStudy723; tz:DisplayTimezone}) {
  const [group,setGroup] = useState("I");
  const rows = s.books.filter(b => b.id.startsWith(group));
  const base = rows[0];
  const active = rows.some(b => b.fills);
  return <>
    <div className="ch714-tools">
      <label>首仓风险预算
        <select value={group} onChange={e => setGroup(e.target.value)}>
          <option value="I">I · 原预算</option>
          <option value="J">J · BTC ×1.5，商品减半</option>
        </select>
      </label>
      <span>截至 <TimeText value={s.as_of} tz={tz} compact={false} /> · 已日结 {s.days} 天</span>
    </div>
    <div className="permit723-signal">
      <span>{s.signal_day} UTC · BTC {s.changed ? "方向许可变化" : "方向许可未变"}</span>
      <span>原通道 <strong>{eventName(s.original)}</strong></span>
      <span>距离触发 <strong>{eventName(s.alternative)}</strong></span>
      <span>{s.days ? "触发分歧 " + s.disagreements + " 天" : "等待首次日结"}</span>
    </div>
    <p className="muted">以 120 日均线判断方向。在同一预算内，分别改用离 40 日均线的距离判断试仓和确认。触发只用于模拟，持仓还需满足资金和成交条件。</p>
    <div aria-live="polite">
      {!active ? <p>本组尚无模拟成交，等待首笔入场。</p> :
        <>
          <p>原通道净利及其余三组相对增量，单位 USDT</p>
          <dl className="cap713-main" aria-label="启动与确认差额">
            {rows.map((b,i) => {
              const net = b.equity - (i ? base.equity : 65000);
              return <div key={b.id}>
                <dt>{i ? labels[i] + "增量" : "原通道净利"}</dt>
                <dd className={Math.abs(net)<0.005 ? "" : net>0 ? "green" : "red"}>{fmtSignedNum(net)}</dd>
                <small className="muted">{i ? "已平差 " : "已平 "}{fmtSignedNum(b.closed - (i ? base.closed : 0))}</small>
              </div>;
            })}
          </dl>
          {rows.some(b => b.halted) && <p className="amber">本组有模拟账户已停机。</p>}
          {rows.some(b => b.waiting) && <p className="amber">部分退出仍在排队，余仓继续计入权益。</p>}
        </>}
    </div>
    <details>
      <summary>查看四种信号的账户明细 <ChevronDown size={15} aria-hidden /></summary>
      <p className="muted">从 <TimeText value={s.start} tz={tz} compact={false} /> 开始，各模拟账户独立使用 65,000 USDT。每户内 BTC、美股和商品共享资金，BTC 盈利后最多追加两级。沪深资金独立。账户之间不可加总。</p>
      {rows.map((r,i) => <article key={r.id} className="cap713-row">
        <strong>{r.id} · {labels[i]} {r.halted && <span className="chip red">停机</span>}</strong>
        <dl>
          <div><dt>模拟权益</dt><dd>{fmtNum(r.equity)}</dd></div>
          <div><dt>完整已平</dt><dd>{fmtSignedNum(r.closed)}</dd></div>
          <div><dt>未完周期</dt><dd>{fmtSignedNum(r.equity - 65000 - r.closed)}</dd></div>
          <div><dt>日末最大回撤</dt><dd>{s.days ? fmtPct(r.dd_pct,false) : "待日结"}</dd></div>
          <div><dt>两级追加次数</dt><dd>{r.first} / {r.second}</dd></div>
          <div><dt>待退出名义额</dt><dd>{fmtNum(r.queued_usdt)}</dd></div>
        </dl>
      </article>)}
    </details>
  </>;
}

export function Permit723Panel({snapshot,failed,tz}:{
  snapshot:Pools74Status|null; failed:boolean; tz:DisplayTimezone;
}) {
  const s = snapshot?.permit_study;
  const delayed = s && (snapshot.status === "stale" ||
    (snapshot.as_of && Date.parse(snapshot.as_of) - Date.parse(s.as_of) >= 3_600_000));
  return <section className="cap713 ch714 bud718" aria-label="趋势启动和确认">
    <div className="between">
      <div className="row">
        <h2>趋势启动和确认</h2><span className="chip blue">只读模拟</span>
      </div>
      <div className="row permit723-links">
        <a className="btn btn-sm" href="/api/strategy/pools74/report723" target="_blank" rel="noopener noreferrer">
          7.19–7.23 历史对照 <ArrowUpRight size={16} aria-hidden />
        </a>
        <a className="btn btn-sm" href="/api/strategy/pools74/report727" target="_blank" rel="noopener noreferrer">
          7.24–7.27 成交与滚仓 <ArrowUpRight size={16} aria-hidden />
        </a>
      </div>
    </div>
    {failed || snapshot?.status === "error" ? <p className="red">暂时无法读取趋势对照。</p>
      : snapshot?.permit_error === true ? <p className="amber">趋势对照本次延后，其他模拟独立更新。</p>
      : snapshot?.permitInvalid ? <p className="amber">趋势对照未通过核验，已隐藏本次差额。</p>
      : !s || snapshot.status === "waiting" ? <p className="muted">等待八个趋势账户同时起算。</p>
      : <>
        {delayed ? <p className="amber">趋势数据已过期，以下仅为上次记录。</p>
          : snapshot.status === "partial" && <p className="amber">部分行情尚未更新，请核对趋势对照截止时间。</p>}
        <Comparison s={s} tz={tz} />
      </>}
  </section>;
}
