import { useState } from "react";
import { ArrowUpRight, ChevronDown } from "lucide-react";
import type { ChannelBook714, ChannelStudy714, Pools74Status } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { fmtNum, fmtPct, fmtSignedNum } from "../utils/format";
import { TimeText } from "./TimeText";

const arms = ["BTC、商品及美股", "BTC 和商品", "仅 BTC"];
const plans = ["无追加", "一级滚仓", "两级滚仓", "收盘突破 · 两级"];
const labels = ["直接空头", "空头试仓", "无突破", "多头试仓", "直接多头"];

function Delta({ title, x, y, active }: { title: string; x: ChannelBook714; y: ChannelBook714; active: boolean }) {
  const net = x.equity - y.equity;
  const tone = !active || Math.abs(net) < 0.005 ? "" : net > 0 ? "green" : "red";
  return <div>
    <dt>{title}</dt>
    <dd className={tone}>{active ? fmtSignedNum(net) : "待触发"}</dd>
    {active && <small className="muted">已平差 {fmtSignedNum(x.closed - y.closed)}</small>}
  </div>;
}

function Results({ study: s, tz }: { study: ChannelStudy714; tz: DisplayTimezone }) {
  const [index, setIndex] = useState(0);
  const rows = s.books.slice(index * 4, index * 4 + 4);
  const [zero, one, two, alt] = rows;
  const active = rows.some(b => b.fills);
  // The initial cached signal can still produce a fill before day one is complete.
  const changed = !!s.disagreements || two.fills !== alt.fills || Math.abs(two.equity - alt.equity) > 1e-6;
  return <>
    <p className="muted">从 <TimeText value={s.start} tz={tz} compact={false} /> 同时起算。每组 65,000 USDT，沪深资金单列。比较截至 <TimeText value={s.as_of} tz={tz} compact={false} /> 的完整小时。</p>
    <div className="ch714-tools">
      <label>市场范围
        <select value={index} onChange={e => setIndex(Number(e.target.value))}>
          {arms.map((label, i) => <option key={label} value={i}>{label}</option>)}
        </select>
      </label>
      <span>{s.days ? `已日结 ${s.days} 天，其中 ${s.disagreements} 天突破判断不同` : "等待首次日结"}</span>
    </div>
    <p className="muted">按 {s.signal_day}（UTC）的收盘判断，原通道为{labels[s.original+2]}，收盘通道为{labels[s.alternative+2]}。两者只改变 BTC 入场与确认依据。</p>
    {!active ? <p>此范围暂无模拟成交，暂不能判断滚仓效果。</p> : <>
      <dl className="cap713-main" aria-label="滚仓增量，单位 USDT" aria-live="polite">
        <Delta title="一级减无追加" x={one} y={zero} active={!!one.first} />
        <Delta title="两级减一级" x={two} y={one} active={!!two.second} />
        <Delta title="收盘减原通道 · 同为两级" x={alt} y={two} active={changed} />
        <div><dt>两级相对一级 · BTC 自身</dt>
          <dd>{two.second ? fmtSignedNum(two.btc - one.btc) : "待触发"}</dd>
          {!!two.second && <small className="muted">其他市场 {fmtSignedNum(two.us + two.commodity - one.us - one.commodity)}</small>}
        </div>
      </dl>
      {rows.some(b => b.halted) && <p className="amber">有账户已停机，比较时请检查风险。</p>}
      <details>
        <summary>查看四组模拟账和未平损益 <ChevronDown size={15} aria-hidden /></summary>
        {rows.map((b,i) => <article key={b.id} className="cap713-row">
          <strong>{plans[i]} {b.halted && <span className="chip red">停机</span>}</strong>
          <dl>
            <div><dt>模拟权益</dt><dd>{fmtNum(b.equity)}</dd></div>
            <div><dt>完整已平</dt><dd>{fmtSignedNum(b.closed)}</dd></div>
            <div><dt>未平整轮</dt><dd>{fmtSignedNum(b.equity - 65000 - b.closed)}</dd></div>
            <div><dt>日末最大回撤</dt><dd>{s.days ? fmtPct(b.dd_pct, false) : "待日结"}</dd></div>
            <div><dt>首级 / 二级追加</dt><dd>{b.first} / {b.second}</dd></div>
            <div><dt>完整周期</dt><dd>{b.cycles}</dd></div>
          </dl>
        </article>)}
        <p className="muted">前三组沿用历史高低价判断突破，第四组改用历史收盘价。差额含其他市场随可用资金变化的损益。未平整轮包含已经减仓的盈亏。各组资金不可相加。</p>
      </details>
    </>}
  </>;
}

export function Channel714Panel({ snapshot, failed, tz }: {
  snapshot: Pools74Status | null; failed: boolean; tz: DisplayTimezone;
}) {
  const s = snapshot?.channel_study;
  const stale = s && (snapshot.status === "stale" ||
    (snapshot.as_of && Date.parse(snapshot.as_of) - Date.parse(s.as_of) >= 3_600_000));
  return <section className="cap713 ch714" aria-label="滚仓与首仓敏感性">
    <div className="between">
      <div className="row">
        <h2>滚仓与首仓敏感性</h2>
        <span className="chip blue">只读模拟</span>
      </div>
      <a className="btn btn-sm" href="/api/strategy/pools74/report715" target="_blank" rel="noopener noreferrer">
        7.14–7.15 历史对照 <ArrowUpRight size={16} aria-hidden />
      </a>
    </div>
    {failed || snapshot?.status === "error" ? <p className="red">暂时无法读取滚仓对照。</p>
      : snapshot?.channel_error === true ? <p className="amber">滚仓对照延后，其他模拟独立更新。</p>
      : snapshot?.channelInvalid ? <p className="amber">滚仓对照未通过核验，已隐藏本次差额。</p>
      : !s || snapshot.status === "waiting" ? <p className="muted">等待滚仓与突破对照同步启动。</p>
      : <>
        {stale ? <p className="amber">滚仓对照已过期，以下仅为上次记录。</p>
          : snapshot.status === "partial" && <p className="amber">部分行情尚未更新，请核对滚仓对照截止时间。</p>}
        <Results study={s} tz={tz} />
      </>}
  </section>;
}
