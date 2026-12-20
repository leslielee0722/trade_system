import type { Market, PortfolioRiskSummary, ReconcileReport, ResearchPayload } from "../api";
import { MARKET_LABELS } from "../utils/format";
import { EquityChart } from "./EquityChart";

export function MarketCapacity({ slots }: { slots: PortfolioRiskSummary["market_slots"] }) {
  if (!slots || !Object.keys(slots).length) return null;
  return (
    <section className="card">
      <div className="card-header">
        <div className="card-title">各市场持仓名额</div>
        <div className="card-subtitle">上次扫描快照 · 同一标的计一次，候选预留随下次扫描更新</div>
      </div>
      <div className="capacity-grid">
        {Object.entries(slots).map(([market, s]) => {
          const used = s.held + s.pending + s.reserved;
          const width = (n: number) => (n / Math.max(1, s.limit, used)) * 100 + "%";
          return (
            <div key={market} className="capacity-item">
              <div className="capacity-line">
                <strong>{MARKET_LABELS[market as Market] || market}</strong>
                <span className={used > s.limit ? "neg" : ""}>{used} / {s.limit} · {used > s.limit ? "超出 " + (used - s.limit) : "剩余 " + (s.limit - used)}</span>
              </div>
              <div className="capacity-bar" aria-hidden>
                <span style={{ width: width(s.held), background: "var(--accent)" }} />
                <span style={{ width: width(s.pending), background: "var(--purple)" }} />
                <span style={{ width: width(s.reserved), background: "var(--amber)" }} />
              </div>
              <div className="capacity-line">
                <span style={{ color: "var(--accent)" }}>持仓 {s.held}</span>
                <span style={{ color: "var(--purple)" }}>待确认 {s.pending}</span>
                <span style={{ color: "var(--amber)" }}>候选预留 {s.reserved}</span>
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}

export function StopCoverage({ rows, stale }: { rows: ReconcileReport["coverage"]; stale: boolean }) {
  if (!rows?.length) return null;
  return (
    <section className="coverage-panel">
      <div className="card-subtitle">交易所止损覆盖 · 有效保护张数 / 持仓张数{stale && " · 历史快照，请重新对账"}</div>
      {rows.map((row, i) => {
        const unknown = stale || row.protected == null || !(row.contracts > 0);
        const gap = Number((row.contracts - (row.protected ?? 0)).toPrecision(10));
        const status = unknown ? "待核验" : row.verified ? "已覆盖" : gap > 0 ? "缺 " + gap + " 张" : "需复核";
        return (
          <div className="coverage-row" key={row.inst_id + i}>
            <strong>{row.inst_id} · {row.direction === "LONG" ? "多" : row.direction === "SHORT" ? "空" : "方向未知"}</strong>
            <span className="mono">{row.protected ?? "—"} / {row.contracts} 张</span>
            <span className={`badge ${unknown ? "badge-warn" : row.verified ? "badge-ok" : "badge-danger"}`}>{status}</span>
          </div>
        );
      })}
    </section>
  );
}

export function ExposureHistory({ research }: { research: ResearchPayload }) {
  const { global_summary: gs, global_equity_curve: data } = research;
  if (!data.length || data.some(p => p.gross_leverage == null || p.net_leverage == null)) return null;
  return (
    <section className="card">
      <div className="card-header">
        <div>
          <div className="card-title">组合杠杆变化</div>
          <div className="card-subtitle">日末名义敞口 ÷ 组合权益 · 总杠杆按绝对值相加，净杠杆保留多空方向</div>
        </div>
        <div className="card-subtitle">总杠杆峰值日 {gs.peak_gross_date ?? "—"} · 净杠杆绝对值峰值 {gs.peak_abs_net ?? "—"}×</div>
      </div>
      <EquityChart data={data} exposure />
    </section>
  );
}
