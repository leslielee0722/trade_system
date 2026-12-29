import { useState } from "react";
import { ArrowUpRight, ChevronDown } from "lucide-react";
import type { BudgetBook718, BudgetStudy718, Pools74Status } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { fmtNum, fmtPct, fmtSignedNum } from "../utils/format";
import { TimeText } from "./TimeText";

const names = ["原预算", "只调整 BTC", "只调整商品", "联合调整"];
const options = ["两级滚仓", "一级滚仓", "不追加"];

function Change({title, row, base}: { title: string; row: BudgetBook718; base: BudgetBook718 }) {
  const diff = row.equity - base.equity;
  const status = Math.abs(diff) < 0.005 ? "" : diff > 0 ? "green" : "red";
  return <div>
    <dt>{title}</dt>
    <dd className={status}>{fmtSignedNum(diff)}</dd>
    <small className="muted">已平差 {fmtSignedNum(row.closed - base.closed)}</small>
  </div>;
}

function Comparison({s,tz}:{s:BudgetStudy718; tz:DisplayTimezone}) {
  const [level,setLevel] = useState(0);
  const rows = s.books.slice(4*level,4*level+4);
  const [base,btc,metal,joint] = rows;
  const active = rows.some(b => b.fills);
  return <>
    <div className="ch714-tools">
      <label>BTC 盈利追加
        <select value={level} onChange={e => setLevel(Number(e.target.value))}>
          {options.map((o,i) => <option key={o} value={i}>{o}</option>)}
        </select>
      </label>
      <span>截至 <TimeText value={s.as_of} tz={tz} compact={false} /> · 已日结 {s.days} 天</span>
    </div>
    <p className="muted">从 <TimeText value={s.start} tz={tz} compact={false} /> 分别模拟同一笔 65,000 USDT。只改 BTC 首仓风险至原来的 1.5 倍、商品至一半，或同时调整。美股原档，共池上限不变。沪深资金独立。</p>
    <div aria-live="polite">
      {!active ? <p>当前层级尚无模拟成交，等待首次入场。</p> :
        <>
          <p>与原预算相比的净利变化，单位 USDT</p>
          <dl className="cap713-main" aria-label="调整首仓前后">
            <Change title="只调整 BTC" row={btc} base={base} />
            <Change title="只调整商品" row={metal} base={base} />
            <Change title="联合调整" row={joint} base={base} />
            <div>
              <dt>联合调整回撤差</dt>
              <dd className={s.days && joint.dd_pct - base.dd_pct > 0.005 ? "red" : ""}>
                {s.days ? fmtSignedNum(joint.dd_pct - base.dd_pct) + " 个百分点" : "待日结"}
              </dd>
              <small className="muted">正值表示回撤加深</small>
            </div>
          </dl>
          {rows.some(b => b.halted) && <p className="amber">此层级有模拟账已停机，请核对各自回撤。</p>}
          {rows.some(b => b.waiting) && <p className="amber">部分退出仍在排队，余仓继续盯市。</p>}
        </>}
    </div>
    <details>
      <summary>查看四种预算的持仓结果 <ChevronDown size={15} aria-hidden /></summary>
      {rows.map((r,i) => <article key={r.id} className="cap713-row">
        <strong>{names[i]} {r.halted && <span className="chip red">停机</span>}</strong>
        <dl>
          <div><dt>模拟权益</dt><dd>{fmtNum(r.equity)}</dd></div>
          <div><dt>完整已平</dt><dd>{fmtSignedNum(r.closed)}</dd></div>
          <div><dt>未完周期</dt><dd>{fmtSignedNum(r.equity - 65000 - r.closed)}</dd></div>
          <div><dt>日末最大回撤</dt><dd>{s.days ? fmtPct(r.dd_pct,false) : "待日结"}</dd></div>
          <div><dt>首级 / 二级追加</dt><dd>{r.first} / {r.second}</dd></div>
          <div><dt>完整周期</dt><dd>{r.cycles}</dd></div>
        </dl>
      </article>)}
      <p className="muted">每个账户独立计算费用和持仓。各组金额不可相加，未完周期包含已减仓部分。全部为模拟，不触发交易。</p>
    </details>
  </>;
}

export function Budget718Panel({snapshot,failed,tz}:{
  snapshot:Pools74Status|null; failed:boolean; tz:DisplayTimezone;
}) {
  const s = snapshot?.budget_study;
  const delayed = s && (snapshot.status === "stale" ||
    (snapshot.as_of && Date.parse(snapshot.as_of) - Date.parse(s.as_of) >= 3_600_000));
  return <section className="cap713 ch714 bud718" aria-label="首仓预算与滚仓">
    <div className="between">
      <div className="row">
        <h2>首仓预算与滚仓</h2><span className="chip blue">只读模拟</span>
      </div>
      <a className="btn btn-sm" href="/api/strategy/pools74/report718" target="_blank" rel="noopener noreferrer">
        7.16–7.18 历史对照 <ArrowUpRight size={16} aria-hidden />
      </a>
    </div>
    {failed || snapshot?.status === "error" ? <p className="red">暂时无法读取预算对照。</p>
      : snapshot?.budget_error === true ? <p className="amber">预算对照本次延后，其他模拟独立更新。</p>
      : snapshot?.budgetInvalid ? <p className="amber">预算对照未通过核验，已隐藏本次差额。</p>
      : !s || snapshot.status === "waiting" ? <p className="muted">等待四种预算与三档追加同时起算。</p>
      : <>
        {delayed ? <p className="amber">预算数据已过期，以下仅为上次记录。</p>
          : snapshot.status === "partial" && <p className="amber">部分行情尚未更新，请核对预算对照截止时间。</p>}
        <Comparison s={s} tz={tz} />
      </>}
  </section>;
}
