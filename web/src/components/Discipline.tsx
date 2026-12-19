import { useState } from "react";
import { api, type DashboardPayload, type Market } from "../api";
import { fmtNum, fmtPrice, MARKET_LABELS } from "../utils/format";

export function WatchPool({ data, inspect }: {
  data: DashboardPayload;
  inspect: (item: { market: Market; symbol: string }) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const items = data.watchlist ?? [];
  const gaps = data.data_gaps ?? [];
  const cooling = data.global.accounts.filter((a) => a.cooldown_until);
  return (
    <section className="card">
      <div className="card-header">
        <div className="card-title">等待中的机会 · {items.length}</div>
        <div className="card-subtitle">按距关键位的 ATR 倍数排序 · 仅观察，不占用风险预算</div>
      </div>
      {cooling.map(a => <div className="warn-box" key={a.market}>
        {MARKET_LABELS[a.market]} 暂停开仓和加仓 · {a.cooldown_until}
        {a.manual_until && !!a.loss_bars_left && <> · 连亏冷静期还剩 {a.loss_bars_left} 根</>}
      </div>)}
      {gaps.length > 0 && <details className="warn-box">
        <summary>有 {gaps.length} 项行情不完整，本次扫描覆盖有限</summary>
        {gaps.map(g => <div key={g}>{g}</div>)}
      </details>}
      {!items.length ? <div className="empty-state">
        {!data.has_scan ? "扫描行情后显示等待条件" : "暂无接近关键位的候选，等待下一根执行 K 线收盘。"}
      </div> : <>
        <div className="table-wrap">
          <table>
            <thead><tr>
              <th>标的 / 周期</th><th>形态</th><th className="num">关键位 / 距离</th>
              <th>等待条件</th><th>移出条件</th><th>复查</th>
            </tr></thead>
            <tbody>{items.slice(0, expanded ? items.length : 5).map(w =>
              <tr key={[w.market, w.symbol, w.kind].join("-")}>
                <td><strong>{w.symbol}</strong> · {w.side} · {w.timeframe}</td>
                <td><span className={w.stage === "READY" ? "badge badge-warn" : "badge badge-neutral"}>
                  {w.stage === "READY" ? "临近" : "观察"}</span> {w.kind}</td>
                <td className="num mono">{fmtPrice(w.level)} / {w.distance_atr.toFixed(2)} ATR</td>
                <td>{w.waiting_for}</td><td>{w.invalidation}</td>
                <td><button className="btn btn-sm" onClick={() => inspect({market:w.market, symbol:w.symbol})}>看图</button></td>
              </tr>
            )}</tbody>
          </table>
        </div>
        {items.length > 5 && <button className="btn btn-sm" onClick={() => setExpanded(!expanded)}>
          {expanded ? "收起" : "查看全部 " + items.length + " 项"}
        </button>}
      </>}
    </section>
  );
}

interface ClosedTrade {
  position_id: string;
  symbol: string;
  plan?: { reason?: string; invalidation?: string; exit_rule?: string; override_reason?: string;
    initial_entry: number; initial_stop: number; risk_amount: number; version: string };
  initial_stop_price: number;
  current_stop_price: number;
  exit_price: number;
  exit_reason: string;
  realized_pnl: number;
  review?: { label: string; lesson: string };
}

export function TradeReview({ trade, onClose, onSaved }: {
  trade: ClosedTrade;
  onClose: () => void;
  onSaved: (review: { label: string; lesson: string }) => void;
}) {
  const [label, setLabel] = useState(trade.review?.label ?? "待核实");
  const [lesson, setLesson] = useState(trade.review?.lesson ?? "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const plan = trade.plan;
  const save = async () => {
    setSaving(true);
    try {
      onSaved(await api.reviewPosition(trade.position_id, label, lesson.trim()));
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  };
  return <div className="drawer-overlay">
    <div className="card" role="dialog" aria-label="平仓复盘" style={{width:"min(530px,94vw)", margin:"auto", maxHeight:"90vh", overflowY:"auto", overflowWrap:"anywhere"}}>
      <div className="card-header">
        <strong>{trade.symbol} · 平仓复盘</strong>
        <button className="btn btn-sm" onClick={onClose} disabled={saving}>关闭</button>
      </div>
      <div className="info-box">
        <strong>入场依据</strong>　{plan?.reason || "未记录"}<br/>
        <strong>失效条件</strong>　{plan?.invalidation || "未记录"}<br/>
        <strong>退出计划</strong>　{plan?.exit_rule || "未记录"}
        {plan?.override_reason && <div>偏离原因　{plan.override_reason}</div>}
      </div>
      {plan?.initial_entry && <div className="metric-row"><span>首仓价 / 规则版本</span>{fmtPrice(plan.initial_entry)} · {plan.version}</div>}
      <div className="metric-row"><span>初始 / 最后止损</span>{fmtPrice(trade.initial_stop_price)} / {fmtPrice(trade.current_stop_price)}</div>
      <div className="metric-row"><span>最终平仓价 / 原因</span>{fmtPrice(trade.exit_price)} · {trade.exit_reason}</div>
      <div className="metric-row"><span>首仓 1R / 全部已实现盈亏</span>{plan?.risk_amount ? fmtNum(plan.risk_amount) : "—"} / {fmtNum(trade.realized_pnl)}</div>
      <div className="field">
        <label htmlFor="review-label">执行评价（盈亏另计）</label>
        <select id="review-label" value={label} onChange={e => setLabel(e.target.value)}>
          {["按计划执行","计划内损失","执行偏差","规则违规","待核实"].map(v => <option key={v}>{v}</option>)}
        </select>
      </div>
      <div className="field">
        <label htmlFor="lesson">是否执行止损？下次如何处理？</label>
        <textarea id="lesson" rows={4} maxLength={1000} value={lesson} onChange={e=>setLesson(e.target.value)}/>
      </div>
      {error && <div className="warn-box">{error}</div>}
      <button className="btn btn-primary" disabled={saving || !lesson.trim()} onClick={() => void save()}>保存复盘</button>
    </div>
  </div>;
}
