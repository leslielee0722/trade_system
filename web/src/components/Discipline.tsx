import { displayCode } from "../utils/labels";
import { useState } from "react";
import { api, type DashboardPayload, type Market } from "../api";
import { fmtNum, fmtPrice, MARKET_LABELS } from "../utils/format";

export function WatchPool({
  data,
  inspect,
}: {
  data: DashboardPayload;
  inspect: (item: { market: Market; symbol: string }) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const items = data.watchlist ?? [];
  const gaps = data.data_gaps ?? [];
  const cooling = data.global.accounts.filter((a) => a.cooldown_until);
  return (
    <section className="card" style={{ background: "var(--bg-inset)" }}>
      <div className="card-header">
        <div className="card-title">等待中的机会 · {items.length}</div>
        <div className="card-subtitle">按距关键位的 ATR 倍数排序 · 仅观察，不占用风险预算</div>
      </div>
      {cooling.map((a) => (
        <div className="warn-box" key={a.market} style={{ marginBottom: 8 }}>
          {MARKET_LABELS[a.market]} 暂停开仓和加仓 · {a.cooldown_until}
          {a.manual_until && Boolean(a.loss_bars_left) && (
            <> · 连亏冷静期还剩 {a.loss_bars_left} 根</>
          )}
        </div>
      ))}
      {gaps.length > 0 && (
        <details className="warn-box" style={{ marginBottom: 8 }}>
          <summary>有 {gaps.length} 项行情不完整，本次扫描覆盖有限</summary>
          {gaps.map((g) => (
            <div key={g} className="mono" style={{ fontSize: 12 }}>
              {g}
            </div>
          ))}
        </details>
      )}
      {!items.length ? (
        <div className="empty-state">
          {!data.has_scan
            ? "扫描行情后显示等待条件"
            : "暂无接近关键位的候选，等待下一根执行 K 线收盘。"}
        </div>
      ) : (
        <>
          <div className="table-wrap">
            <table className="resp-table">
              <thead>
                <tr>
                  <th>标的 / 周期</th>
                  <th>形态</th>
                  <th>关键位 / 距离</th>
                  <th>等待与失效条件</th>
                  <th style={{ textAlign: "right" }}>复查</th>
                </tr>
              </thead>
              <tbody>
                {items.slice(0, expanded ? items.length : 5).map((w) => (
                  <tr key={[w.market, w.symbol, w.kind].join("-")}>
                    <td>
                      <strong>{w.symbol}</strong> · {displayCode(w.side)} · {displayCode(w.timeframe)}
                    </td>
                    <td data-label="形态">
                      <span className={w.stage === "READY" ? "chip amber" : "chip"}>
                        {w.stage === "READY" ? "临近" : "观察"}
                      </span>{" "}
                      {w.kind}
                    </td>
                    <td data-label="关键位 / 距离" className="mono">
                      {fmtPrice(w.level)} / {w.distance_atr.toFixed(2)} ATR
                    </td>
                    <td data-label="条件">
                      <div>等待：{w.waiting_for}</div>
                      <small>移出：{w.invalidation}</small>
                    </td>
                    <td>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => inspect({ market: w.market, symbol: w.symbol })}
                      >
                        看图
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {items.length > 5 && (
            <button
              type="button"
              className="btn btn-sm"
              style={{ marginTop: 8 }}
              onClick={() => setExpanded(!expanded)}
            >
              {expanded ? "收起" : `查看全部 ${items.length} 项`}
            </button>
          )}
        </>
      )}
    </section>
  );
}

interface ClosedTrade {
  position_id: string;
  symbol: string;
  plan?: {
    reason?: string;
    invalidation?: string;
    exit_rule?: string;
    override_reason?: string;
    initial_entry: number;
    initial_stop: number;
    risk_amount: number;
    version: string;
  };
  initial_stop_price: number;
  current_stop_price: number;
  exit_price: number;
  exit_reason: string;
  realized_pnl: number;
  review?: { label: string; lesson: string };
}

export function TradeReview({
  trade,
  onClose,
  onSaved,
}: {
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
  return (
    <div className="drawer-overlay">
      <div
        className="card"
        role="dialog"
        aria-modal="true"
        aria-label="平仓复盘"
        style={{
          width: "min(530px, 94vw)",
          margin: "auto",
          maxHeight: "90vh",
          overflowY: "auto",
          overflowWrap: "anywhere",
        }}
      >
        <div className="card-header">
          <strong>{trade.symbol} · 平仓复盘</strong>
          <button type="button" className="btn btn-sm" onClick={onClose} disabled={saving}>
            关闭
          </button>
        </div>
        <div className="info-box" style={{ marginBottom: 8 }}>
          <strong>入场依据</strong>　{plan?.reason || "未记录"}
          <br />
          <strong>失效条件</strong>　{plan?.invalidation || "未记录"}
          <br />
          <strong>退出计划</strong>　{plan?.exit_rule || "未记录"}
          {plan?.override_reason && <div>偏离原因　{plan.override_reason}</div>}
        </div>
        {plan?.initial_entry && (
          <div className="metric-row">
            <span>首仓价 / 规则版本</span>
            <span className="mono">
              {fmtPrice(plan.initial_entry)} · {plan.version}
            </span>
          </div>
        )}
        <div className="metric-row">
          <span>初始 / 最后止损</span>
          <span className="mono">
            {fmtPrice(trade.initial_stop_price)} / {fmtPrice(trade.current_stop_price)}
          </span>
        </div>
        <div className="metric-row">
          <span>最终平仓价 / 原因</span>
          <span className="mono">
            {fmtPrice(trade.exit_price)} · {displayCode(trade.exit_reason)}
          </span>
        </div>
        <div className="metric-row">
          <span>首仓 1R / 全部已实现盈亏</span>
          <span className="mono">
            {plan?.risk_amount ? fmtNum(plan.risk_amount) : "—"} / {fmtNum(trade.realized_pnl)}
          </span>
        </div>
        <div className="field" style={{ marginTop: 8 }}>
          <label htmlFor="review-label">执行评价（盈亏另计）</label>
          <select id="review-label" value={label} onChange={(e) => setLabel(e.target.value)}>
            {["按计划执行", "计划内损失", "执行偏差", "规则违规", "待核实"].map((v) => (
              <option key={v}>{v}</option>
            ))}
          </select>
        </div>
        <div className="field" style={{ marginTop: 8 }}>
          <label htmlFor="lesson">是否执行止损？下次如何处理？</label>
          <textarea
            id="lesson"
            rows={4}
            maxLength={1000}
            value={lesson}
            onChange={(e) => setLesson(e.target.value)}
          />
        </div>
        {error && <div className="warn-box" style={{ marginTop: 8 }}>{error}</div>}
        <button
          type="button"
          className="btn btn-primary"
          style={{ marginTop: 12 }}
          disabled={saving || !lesson.trim()}
          onClick={() => void save()}
        >
          保存复盘
        </button>
      </div>
    </div>
  );
}
