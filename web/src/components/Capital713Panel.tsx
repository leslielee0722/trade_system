import { ArrowUpRight, ChevronDown } from "lucide-react";
import type { CapitalBook713, CapitalStudy713, Pools74Status } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { fmtNum, fmtPct, fmtSignedNum } from "../utils/format";
import { TimeText } from "./TimeText";

const name = {
  U: "三市场共池", S: "原比例分账", O: "共池暂停美股", B65: "全额仅 BTC", P: "共池投入 1.5 万",
};

function Metric({ label, value, risk = false }: { label: string; value: number; risk?: boolean }) {
  const v = Math.abs(value) < 0.005 ? 0 : value;
  return <div>
    <dt>{label}</dt>
    <dd className={!v ? "" : (risk ? v > 0 : v < 0) ? "red" : "green"}>
      {fmtSignedNum(v)}{risk && " 点"}
    </dd>
  </div>;
}

function Row({ b, days }: { b: CapitalBook713; days: number }) {
  return <article className="cap713-row">
    <strong>{name[b.id]} {b.halted && <span className="chip red">有账户停机</span>}</strong>
    <dl>
      <div><dt>模拟权益</dt><dd>{fmtNum(b.equity)}</dd></div>
      <Metric label="完整已平" value={b.closed} />
      <Metric label="未平整轮" value={b.open_net} />
      <div><dt>日末最大回撤</dt><dd>{days ? fmtPct(b.dd_pct, false) : "待日结"}</dd></div>
      <div><dt>完整周期 / 追加</dt><dd>{b.cycles} / {b.adds}</dd></div>
      <div><dt>排队占用</dt><dd>{fmtNum(b.queued_usdt)}</dd></div>
    </dl>
  </article>;
}

function Results({ study, tz }: { study: CapitalStudy713; tz: DisplayTimezone }) {
  const [u, s, , , p] = study.books;
  const active = study.books.some(b => b.fills);
  return <>
    <p className="muted">从 <TimeText value={study.start} tz={tz} compact={false} /> 开始，已处理至 <TimeText value={study.as_of} tz={tz} compact={false} />。
      每组同额 65,000 USDT，权益不可相加。沪深资金独立。</p>
    {!active ? <p className="muted">共池与分账尚无模拟成交，暂不能判断增收。</p> : <>
      <dl className="cap713-main">
        <Metric label="共池减分账 · 净额" value={study.difference} />
        <Metric label="其中完整已平差" value={study.closed_difference} />
        {study.days ? <Metric label="日末最大回撤差" value={u.dd_pct - s.dd_pct} risk /> :
          <div><dt>日末最大回撤差</dt><dd>待日结</dd></div>}
        <Metric label="小额共池与分账差" value={p.equity - s.equity} />
      </dl>
      {study.books.some(b => b.halted) && <p className="amber">对照中有账户停机，请结合各账风险查看。</p>}
      {(!u.cycles || !s.cycles) && <p className="muted">共池与分账尚未各自完成首轮交易。</p>}
      <details>
        <summary>查看收益来源与五组明细 <ChevronDown size={15} aria-hidden /></summary>
        <p>先让 BTC 使用全部本金，再依次加入商品和美股。每步扣除对应分账净额，三步之和等于共池与分账的差额。顺序会影响各步归因。</p>
        <dl className="cap713-breakdown">
          <Metric label="BTC 可用本金扩大" value={study.btc_scale} />
          <Metric label="商品加入共池" value={study.commodity_step} />
          <Metric label="美股加入共池" value={study.us_step} />
        </dl>
        {study.books.map(b => <Row key={b.id} b={b} days={study.days} />)}
        <p className="muted">分账依次给 BTC、商品和美股 1.5 万、2 万和 3 万。小额共池留 5 万无息现金，交易只用其余 1.5 万。日末最大回撤含初资，未平整轮包含该轮已减仓损益。</p>
      </details>
    </>}
  </>;
}

export function Capital713Panel({ snapshot, failed, tz }: {
  snapshot: Pools74Status | null; failed: boolean; tz: DisplayTimezone;
}) {
  const study = snapshot?.capital_study;
  const stale = study && (snapshot.status === "stale" ||
    (snapshot.as_of && Date.parse(snapshot.as_of) - Date.parse(study.as_of) >= 3_600_000));
  return <section className="cap713" aria-label="7.13 · 共池与分账">
    <div className="between">
      <div className="row">
        <h2>7.13 · 共池与分账</h2>
        <span className="chip blue">只读模拟</span>
      </div>
      <a className="btn btn-sm" href="/api/strategy/pools74/report713" target="_blank" rel="noopener noreferrer">
        7.12–7.13 历史对照 <ArrowUpRight size={16} aria-hidden />
      </a>
    </div>
    {failed || snapshot?.status === "error" ? <p className="red">暂时无法读取资金对照。</p>
      : snapshot?.capital_error === true ? <p className="amber">资金对照本期延后，其他监测独立更新。</p>
      : snapshot?.capitalInvalid ? <p className="amber">资金对照核验未通过，本次差额已隐藏。</p>
      : !study || snapshot.status === "waiting" ? <p className="muted">等待共池与分账同步启动。</p>
      : <>
        {stale ? <p className="amber">资金对照已过期，以下仅为上次记录。</p>
          : snapshot.status === "partial" && <p className="amber">部分行情尚未更新，请核对资金对照截止时间。</p>}
        <Results study={study} tz={tz} />
      </>}
  </section>;
}
