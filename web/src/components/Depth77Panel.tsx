import { useState } from "react";
import { ArrowUpRight, ChevronDown } from "lucide-react";
import type { DepthBook77, DepthStudy77, Pools74Status } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { fmtNum, fmtPct, fmtSignedNum } from "../utils/format";
import { TimeText } from "./TimeText";

type Id = DepthBook77["id"];
type Pair = [label: string, left: Id, right: Id, context?: string];

function amount(n: number) {
  const rounded = Math.abs(n) < 0.005 ? 0 : n;
  return <span className={rounded > 0 ? "green" : rounded < 0 ? "red" : ""}>{fmtSignedNum(rounded)}</span>;
}

function Comparison({ pair: [label, left, right, context], books, trigger }: {
  pair: Pair; books: Map<Id, DepthBook77>; trigger?: "fee_signals" | "time_signals";
}) {
  const a = books.get(left), b = books.get(right);
  const count = trigger ? a?.[trigger] : undefined;
  const note = !a || !b ? "缺少可核数据"
    : trigger && count === undefined ? "未提供触发次数，暂不比较"
    : trigger && !count ? "尚未触发，暂无可判断样本"
    : !a.fills && !b.fills ? "尚无成交" : "";
  return (
    <article className="depth77-pair" aria-label={label}>
      <div>
        <strong>{label}{count !== undefined && ` · 触发 ${count} 次`}</strong>
        <small>{left} − {right}</small>
      </div>
      {context && <small>{context}</small>}
      {a && b && !note ? <dl>
        <div><dt>权益差</dt><dd>{amount(a.equity - b.equity)}</dd></div>
        <div><dt>完整周期差</dt><dd>{amount(a.closed - b.closed)}</dd></div>
      </dl> : <span className="muted">{note}</span>}
    </article>
  );
}

function Risk({ books }: { books: DepthBook77[] }) {
  const peak = (key: "dd_pct" | "longest_hours") =>
    books.reduce((a, b) => a[key] >= b[key] ? a : b);
  const drawdown = peak("dd_pct"), longest = peak("longest_hours");
  const queue = books.filter(b => b.waiting > 0).sort((a, b) => b.queued_usdt - a.queued_usdt);
  const halted = books.filter(b => b.halted);
  return (
    <>
      <div className="depth77-risk">
        <span>最大日末回撤 <strong className={drawdown.dd_pct ? "red" : ""}>
          {drawdown.dd_pct > 0 && drawdown.id + " · "}{fmtPct(drawdown.dd_pct, false)}
        </strong></span>
        <span>商品和美股待退出 <strong className={queue.length ? "amber" : ""}>
          {queue.length ? `${queue.length} 组排队` : "无排队"}
        </strong></span>
        {queue.length > 0 && <span>排队金额最高 <strong className="amber">
          {queue[0].id} · {queue[0].waiting} 笔 · {fmtNum(queue[0].queued_usdt)} USDT
        </strong></span>}
        <span>商品和美股最长等待 <strong className={longest.longest_hours ? "amber" : ""}>
          {longest.longest_hours > 0 && longest.id + " · "}{longest.longest_hours} 小时
        </strong></span>
      </div>
      {halted.length > 0 && <p className="red">已停机 · {halted.map(b => b.id).join("、")}</p>}
    </>
  );
}

function Ledger({ book: b }: { book: DepthBook77 }) {
  return (
    <article className="depth77-book" aria-label={b.id}>
      <strong>{b.id}{b.halted && <span className="red"> · 已停机</span>}
        {b.fee_signals !== undefined && <small>资金费触发 {b.fee_signals} 次</small>}
        {b.time_signals !== undefined && <small>计时触发 {b.time_signals} 次</small>}
      </strong>
      <dl>
        <div><dt>权益</dt><dd>{fmtNum(b.equity)}</dd></div>
        <div><dt>完整周期</dt><dd>{amount(b.closed)}</dd></div>
        <div><dt>最大回撤</dt><dd className={b.dd_pct ? "red" : ""}>{fmtPct(b.dd_pct, false)}</dd></div>
        <div><dt>排队金额</dt><dd className={b.waiting ? "amber" : ""}>{fmtNum(b.queued_usdt)}</dd></div>
        <div><dt>待退笔数</dt><dd>{b.waiting}</dd></div>
        <div><dt>最长等待</dt><dd>{b.longest_hours} 小时</dd></div>
        <div><dt>部分退出</dt><dd>{b.partial_fills}</dd></div>
        <div><dt>成交笔数</dt><dd>{b.fills}</dd></div>
        <div><dt>BTC 追加</dt><dd>{b.adds}</dd></div>
        <div><dt>手续费</dt><dd>{fmtNum(b.fees)}</dd></div>
        <div><dt>资金费净支出</dt><dd>{fmtSignedNum(b.funding)}</dd></div>
      </dl>
    </article>
  );
}

function Diagnostics({ study, tz }: { study: DepthStudy77; tz: DisplayTimezone }) {
  const [us, setUs] = useState(true);
  const [w, f, first, zero] = us ? ["WU", "FU", "W1U", "W0U"] as const : ["WO", "FO", "W1O", "W0O"] as const;
  const books = new Map(study.books.map(book => [book.id, book]));
  const primary: Pair[] = [
    ["BTC 滚仓", w, zero, "最多追加两级与不追加相比"],
    ["加入商品", "WO", "WB", "以仅交易 BTC 为基准"],
    ["加入美股", "WU", "WO", "以交易 BTC 和商品为基准"],
  ];
  const more: Pair[] = [
    ["试仓与突破", w, f], ["第二级追加", w, first], ["第一级追加", first, zero],
    ["突破组加入商品", "FO", "FB"], ["突破组加入美股", "FU", "FO"],
  ];
  const feePairs: Pair[] = [
    ["试仓组", us ? "NU" : "NO", w],
    ["突破组", us ? "DU" : "DO", f],
  ];
  const timedPairs: Pair[] = [
    ["试仓组", us ? "AU" : "AO", w],
    ["突破组", us ? "TU" : "TO", f],
  ];
  const withTime = study.books.some(b => b.id.startsWith("A") || b.id.startsWith("T"));
  const withFees = study.books.some(b => b.id.startsWith("N") || b.id.startsWith("D"));
  const filled = study.books.some(b => b.fills);
  return (
    <>
      <div className="between depth77-dates muted">
        <span>共同起点 <TimeText value={study.start} tz={tz} compact={false} /></span>
        <span>小时收盘截至 <TimeText value={study.as_of} tz={tz} compact={false} /></span>
      </div>
      <p>商品和美股的模拟成交额不超过同一合约前一小时和本小时成交额各自的 1%，BTC 不受此限。每账独立起算 {fmtNum(study.initial, 0)} USDT，不可相加。</p>
      {!filled ? <p className="muted">{Date.parse(study.as_of) <= Date.parse(study.start)
        ? "限量对照启动后首个小时尚未收盘。" : "限量对照尚无模拟成交，暂不能判断增收。"}</p>
      : <>
        <div className="between depth77-controls">
          <strong>试仓组净差 · USDT</strong>
          <div className="row">
            <span>BTC 方案对照</span>
            <div role="group" aria-label="BTC 方案对照范围" className="segment">
              <button type="button" aria-pressed={us} onClick={() => setUs(true)}>含美股</button>
              <button type="button" aria-pressed={!us} onClick={() => setUs(false)}>暂停美股</button>
            </div>
          </div>
        </div>
        <div className="depth77-primary" aria-live="polite">
          {primary.map(pair => <Comparison key={pair[0]} pair={pair} books={books} />)}
        </div>
      </>}
      <Risk books={study.books} />
      {filled && <p className="muted">左账减右账，正值表示左账较高。权益含浮盈亏，完整周期只计已结束交易。加入市场的差额包含共池资金重新分配的影响。</p>}
      {withTime && <section className="depth77-fees" aria-label="持仓满八天未盈利退出">
        <h3>持仓满 8 天仍未盈利 <span className="chip amber">待验证</span></h3>
        <p>从 BTC 首仓日算起，UTC 日期相差至少 8 天后，若日末整轮净损益不高于零，计划次日 01:00 UTC 退出。追加不重置天数，保护单仍优先。</p>
        {filled ? <div className="depth77-more" aria-live="polite">
          {timedPairs.map(pair => <Comparison key={pair[0]} pair={pair} books={books} trigger="time_signals" />)}
        </div> : <p className="muted">尚无计时退出样本。</p>}
      </section>}
      {withFees && <section className="depth77-fees" aria-label="亏损且高资金费退出">
        <h3>亏损且高资金费退出 <span className="chip amber">待验证</span></h3>
        <p>BTC 本轮实际净付资金费超过建仓与追加累计名义金额的 0.22%（22 基点），且日末净损益不高于零时，计划次日 01:00 UTC 退出。盈利仓保留。</p>
        {filled ? <div className="depth77-more" aria-live="polite">
          {feePairs.map(pair => <Comparison key={pair[0]} pair={pair} books={books} trigger="fee_signals" />)}
        </div> : <p className="muted">尚未触发，暂无可判断样本。</p>}
      </section>}
      <details>
        <summary className="row">方案拆分与各账明细（{study.books.length}）<ChevronDown aria-hidden size={15} /></summary>
        <p>W 为 10 日试仓、40 日确认，最多追加两级。W1 只追加一级，W0 不追加。F 为 40 日突破，最多追加一级。</p>
        {withTime && <p>A 与 T 分别对 W、F 单独试验 8 天计时退出。与资金费退出分开比较，不会同时生效。</p>}
        {withFees && <p>N 与 D 分别在 W、F 的基础上加入亏损且高资金费退出条件。触发次数按信号累计，退出成交可能更晚。</p>}
        <p>U 含 BTC、商品和美股，O 暂停美股，B 只交易 BTC。金额单位为 USDT。</p>
        {filled && <div className="depth77-more">
          {more.map(pair => <Comparison key={pair[0]} pair={pair} books={books} />)}
        </div>}
        <p className="muted">排队金额、待退笔数和最长等待仅计商品和美股。最长等待含历史与当前队列。部分退出只计有成交且仍未退完的次数。资金费净支出为负表示净收取。</p>
        {study.books.map(book => <Ledger key={book.id} book={book} />)}
      </details>
    </>
  );
}

export function Depth77Panel({ snapshot, failed, tz }: {
  snapshot: Pools74Status | null; failed: boolean; tz: DisplayTimezone;
}) {
  const study = snapshot?.depth_study;
  const stale = study && (snapshot.status === "stale" ||
    (snapshot.as_of && Date.parse(snapshot.as_of) - Date.parse(study.as_of) >= 3_600_000));
  return (
    <section className="depth77" aria-label="7.7 · 小时限量对照">
      <div className="row">
        <h2>7.7 · 小时限量对照</h2>
        <span className="chip blue">只读模拟</span>
        <a className="btn btn-sm" href="/api/strategy/pools74/report77" target="_blank" rel="noopener noreferrer">
          7.7 历史看板
        </a>
      </div>
      <nav aria-label="资金与成交研究" className="depth77-archive">
        {[
          ["79", "/api/strategy/pools74/report79", "7.9 滚仓归因", "每级追加多赚多少"],
          ["710", "/api/strategy/pools74/report710", "7.10 首级预算", "放大仓位与回撤"],
          ["711", "/api/strategy/pools74/report711", "7.11 成交时点", "共池占用与逐分成交"],
        ].map(([id, href, title, topic]) => (
          <div key={id} className="row">
            <a className="btn btn-sm" href={href} target="_blank"
              rel="noopener noreferrer" aria-describedby={`pools${id}-history`}>
              {title} <ArrowUpRight size={16} aria-hidden />
            </a>
            <span className="muted" id={`pools${id}-history`}>历史模拟</span>
            <span className="depth77-topic">{topic}</span>
          </div>
        ))}
      </nav>
      {failed || snapshot?.status === "error" ? <p className="red">当前无法读取限量对照。</p>
        : snapshot?.depth_error === true ? <p className="amber">限量对照本期延后，其他监测独立更新。</p>
        : snapshot?.depthInvalid && !study ? <p className="amber">限量对照数据未通过核验，已隐藏本次差额。</p>
        : !snapshot ? <p className="muted">正在读取限量对照。</p>
        : !study || snapshot.status === "waiting" ? <p className="muted">尚无限量对照记录。</p>
        : <>
          {stale ? <p className="amber">限量对照已过期，以下仅为上次记录。</p>
            : snapshot.status === "partial" && <p className="amber">部分数据未更新，请核对限量对照的截止时间。</p>}
          {snapshot.depthInvalid && <p className="amber">部分限量账缺失或未通过核验，以下仅统计有效账。</p>}
          <Diagnostics study={study} tz={tz} />
        </>}
    </section>
  );
}
