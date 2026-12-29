import { useState } from "react";
import { ChevronDown } from "lucide-react";
import type { ComboBook78, ComboStudy78, Pools74Status } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { fmtNum, fmtPct, fmtSignedNum } from "../utils/format";
import { TimeText } from "./TimeText";

const variants = [
  ["HM", "两项同时改"],
  ["HC", "仅试仓减半"],
  ["OM", "仅商品月选"],
] as const;

function delta(value: number, risk = false) {
  const n = Math.abs(value) < 0.005 ? 0 : value;
  const change = risk ? -n : n;
  return <dd className={change > 0 ? "green" : change < 0 ? "red" : ""}>{fmtSignedNum(n)}</dd>;
}

function Pair({ code, label, left, base }: {
  code: typeof variants[number][0]; label: string; left?: ComboBook78; base?: ComboBook78;
}) {
  const cut = left?.probe_cuts ?? 0;
  const opened = (left?.cm_opens ?? 0) + (base?.cm_opens ?? 0);
  const missing = !left || !base ? "缺少可核数据"
    : !left.fills && !base.fills ? "双方尚无成交"
    : code === "HC" && !cut ? "尚无试仓减半成交"
    : code === "OM" && !opened ? "双方尚无商品首仓"
    : code === "HM" && !cut && !opened ? "两项均无样本" : "";
  return (
    <article className="combo78-pair" aria-label={label}>
      <div>
        <strong>{label}</strong>
        {left && base && <small>{left.id} − {base.id}</small>}
      </div>
      {left && base && !missing ? <>
        <div className="combo78-samples">
          {code !== "OM" && <span>{cut ? `减半 ${cut} 笔` : "尚无减半成交"}</span>}
          {code !== "HC" && <span>{opened ? `商品首仓 ${left.cm_opens} / ${base.cm_opens} 笔` : "双方尚无商品首仓"}</span>}
        </div>
        <dl>
          <div><dt>权益差</dt>{delta(left.equity - base.equity)}</div>
          <div><dt>已平差</dt>{delta(left.closed - base.closed)}</div>
          <div><dt>回撤差（百分点）</dt>{delta(left.dd_pct - base.dd_pct, true)}</div>
        </dl>
      </> : <span className="muted">{missing}</span>}
    </article>
  );
}

function Results({ study, tz }: { study: ComboStudy78; tz: DisplayTimezone }) {
  const [us, setUs] = useState(true);
  const suffix = us ? "U" : "O";
  const current = study.books.filter(b => b.id.endsWith(suffix));
  const byId = new Map(current.map(b => [b.id, b]));
  const base = byId.get(`OC${suffix}`);
  const halted = current.filter(b => b.halted);
  const active = current.some(b => b.fills);
  return (
    <>
      <div className="between depth77-dates muted">
        <span>共同起点 <TimeText value={study.start} tz={tz} compact={false} /></span>
        <span>小时收盘截至 <TimeText value={study.as_of} tz={tz} compact={false} /></span>
      </div>
      <div className="between depth77-controls">
        <strong>相对原方案 OC · USDT</strong>
        <div role="group" aria-label="组合对照范围" className="segment">
          <button type="button" aria-pressed={us} onClick={() => setUs(true)}>含美股</button>
          <button type="button" aria-pressed={!us} onClick={() => setUs(false)}>暂停美股</button>
        </div>
      </div>
      <div aria-live="polite">
        {halted.length > 0 && <p className="red">已停机 · {halted.map(b => b.id).join("、")}</p>}
        {!current.length ? <p className="amber">此范围没有可核数据。</p>
          : !active ? <p className="muted">{Date.parse(study.as_of) <= Date.parse(study.start)
            ? "组合对照启动后首个小时尚未收盘。" : "此范围尚无模拟成交，暂不能判断增收。"}</p>
          : !base ? <p className="amber">缺少原方案数据，暂停比较。</p>
          : <>
            <div className="combo78-grid">
              {variants.map(([code, label]) =>
                <Pair key={code} code={code} label={label} base={base} left={byId.get(`${code}${suffix}`)} />)}
            </div>
            <p className="muted">左账减右账，商品首仓按左 / 右列出。权益含浮盈亏，已平只计完整周期。回撤取最大日末回撤，差值为负表示回撤较低。</p>
          </>}
      </div>
      <details>
        <summary className="row"><ChevronDown size={15} aria-hidden />规则与本组明细（{current.length}）</summary>
        <p>每账从 65,000 USDT 独立起算，权益不可相加。U 含美股，O 结尾暂停美股。商品和美股受前一小时及本小时各 1% 成交额上限约束，排队仅计这两类。</p>
        <p>BTC 均按 10 日试仓、40 日确认，最多追加两级。首字母 O 沿用原版，H 在试仓未确认、跌回原信号的 10 日区间且相对开仓亏损时，次日减半一次。</p>
        <p>商品 C 用 30 日突破，M 在每月首个周三按近 90 次收盘涨跌次数差和同向 90 日均线筛选，沿用原保护与退出规则。各差额都包含共池资金重新分配的影响。</p>
        {current.map(b => <article className="combo78-book" key={b.id} aria-label={b.id}>
          <strong>{b.id}{b.halted && <span className="red"> · 已停机</span>}</strong>
          <dl>
            <div><dt>权益</dt><dd>{fmtNum(b.equity)}</dd></div>
            <div><dt>已平</dt><dd>{fmtSignedNum(b.closed)}</dd></div>
            <div><dt>最大回撤</dt><dd>{fmtPct(b.dd_pct, false)}</dd></div>
            <div><dt>试仓减半</dt><dd>{b.probe_cuts}</dd></div>
            <div><dt>商品首仓</dt><dd>{b.cm_opens}</dd></div>
            <div><dt>BTC 追加</dt><dd>{b.adds}</dd></div>
            <div><dt>成交笔数</dt><dd>{b.fills}</dd></div>
            <div><dt>手续费</dt><dd>{fmtNum(b.fees)}</dd></div>
            <div><dt>资金费净支出</dt><dd>{fmtSignedNum(b.funding)}</dd></div>
            <div><dt>排队金额</dt><dd>{fmtNum(b.queued_usdt)}</dd></div>
            <div><dt>待退笔数</dt><dd>{b.waiting}</dd></div>
            <div><dt>最长等待</dt><dd>{b.longest_hours} 小时</dd></div>
            <div><dt>部分退出</dt><dd>{b.partial_fills}</dd></div>
          </dl>
        </article>)}
      </details>
    </>
  );
}

export function Combine78Panel({ snapshot, failed, tz }: {
  snapshot: Pools74Status | null; failed: boolean; tz: DisplayTimezone;
}) {
  const study = snapshot?.combo_study;
  const stale = study && (snapshot.status === "stale" ||
    (snapshot.as_of && Date.parse(snapshot.as_of) - Date.parse(study.as_of) >= 3_600_000));
  return (
    <section className="combo78" aria-label="7.8 · 试仓减半与商品月选">
      <div className="row">
        <h2>7.8 · 试仓减半与商品月选</h2>
        <span className="chip blue">只读模拟</span>
        <a className="btn btn-sm" href="/api/strategy/pools74/report78" target="_blank" rel="noopener noreferrer">
          7.8 历史看板
        </a>
      </div>
      {failed || snapshot?.status === "error" ? <p className="red">当前无法读取组合对照。</p>
        : snapshot?.combo_error === true ? <p className="amber">组合对照本期延后，其他监测独立更新。</p>
        : !snapshot ? <p className="muted">正在读取组合对照。</p>
        : snapshot.status === "waiting" ? <p className="muted">等待组合对照启动。</p>
        : snapshot.comboInvalid && !study ? <p className="amber">组合对照数据未通过核验，已隐藏本次差额。</p>
        : !study ? <p className="muted">尚无组合对照记录。</p>
        : <>
          {stale ? <p className="amber">组合对照已过期，以下仅为上次记录。</p>
            : snapshot.status === "partial" && <p className="amber">部分数据未更新，请核对组合对照的截止时间。</p>}
          {snapshot.comboInvalid && <p className="amber">部分组合账缺失或未通过核验，仅显示可核数据。</p>}
          <Results study={study} tz={tz} />
        </>}
    </section>
  );
}
