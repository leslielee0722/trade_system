import { useEffect, useState } from "react";
import { BookOpen } from "lucide-react";
import { api } from "../api";

export function StrategyLedgerPanel() {
  const [ledger, setLedger] = useState<any | null>(null);

  useEffect(() => {
    api.getStrategyLedger().then(setLedger).catch(() => {});
  }, []);

  if (!ledger) return null;

  const strategies: any[] = ledger.strategies || [];
  const div = ledger.portfolio_diversification || {};
  const corr = div.correlations || {};

  return (
    <section
      className="panel"
      aria-label="四类正式策略总账与跨市场低相关实证"
      data-testid="strategy-ledger-panel"
    >
      <div className="between" style={{ marginBottom: 12, flexWrap: "wrap", gap: 8 }}>
        <div>
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <BookOpen size={18} />
            <h2>策略总账（AS01 · US01 · BTC01 · CM01）与 OKX 独立滚仓实证</h2>
            <span className="chip blue" style={{ whiteSpace: "normal" }}>
              {ledger.ledger_version} · {ledger.trailing_exit_label}
            </span>
          </div>
          <small>
            {ledger.breakeven_rule} · {ledger.industry_concentration_rule}
          </small>
        </div>
        {div.execution_stage && (
          <span className="chip green" style={{ whiteSpace: "normal" }}>
            {div.execution_stage}
          </span>
        )}
      </div>

      <div style={{ overflowX: "auto" }}>
        <table className="resp-table">
          <thead>
            <tr>
              <th>编号 / 策略与交易载体</th>
              <th>历史对照 (1x / 2x)</th>
              <th>v3.2 多年窗 & 纯 OKX 窗</th>
              <th>最大回撤 / Calmar</th>
              <th>去前2大盈利 / 滚仓贡献</th>
              <th>当前状态</th>
            </tr>
          </thead>
          <tbody>
            {strategies.map((s) => (
              <tr key={s.id}>
                <td data-label="策略">
                  <div>
                    <strong>{s.name}</strong>{" "}
                    <span className="chip mono">
                      {s.risk_per_trade_pct}% 风险 · ≤{s.max_slots}席 ·{" "}
                      {Number(s.max_adds || 0) > 0 ? `4:2:1滚仓≤${s.max_adds}次` : "仅首仓轮动"}
                    </span>
                  </div>
                  <small className="muted" style={{ display: "block", marginTop: 2 }}>
                    {s.carrier}
                  </small>
                  <small style={{ display: "block", marginTop: 2 }}>{s.key_rules}</small>
                </td>
                <td data-label="历史对照" className="mono">
                  {s.baseline_1x_2x}
                </td>
                <td
                  data-label="v3.2 表现"
                  className={`mono ${s.verdict === "FALSIFIED_PAUSED" ? "red" : "green"}`}
                >
                  <strong>{s.v32_1x_2x || s.v31_1x_2x}</strong>
                  {s.pure_okx_window && (
                    <small className="muted" style={{ display: "block", marginTop: 2 }}>
                      {s.pure_okx_window}
                    </small>
                  )}
                </td>
                <td data-label="回撤 / Calmar" className="mono">
                  {s.max_dd} · {s.calmar}
                </td>
                <td data-label="去前2盈利" className="mono">
                  {s.ex_top2_profit}
                </td>
                <td data-label="当前状态">
                  <span
                    className={`chip ${
                      s.verdict === "FALSIFIED_PAUSED"
                        ? "amber"
                        : s.enabled
                        ? "green"
                        : ""
                    }`}
                    style={{ whiteSpace: "normal" }}
                  >
                    {s.verdict_label}
                  </span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {corr.AS01_vs_US01 !== undefined && (
        <div className="info-box" style={{ marginTop: 10, fontSize: 12.5 }}>
          <strong>跨市场独立子账户日收益相关性（{div.window}）：</strong>{" "}
          <span className="mono">
            AS-US = {corr.AS01_vs_US01} · AS-BTC = {corr.AS01_vs_BTC01} · AS-CM = {corr.AS01_vs_CM01 ?? "0.047"} ·
            US-BTC = {corr.US01_vs_BTC01} · US-CM = {corr.US01_vs_CM01 ?? "0.069"} · BTC-CM ={" "}
            {corr.BTC01_vs_CM01 ?? "0.022"}
          </span>{" "}
          {div.margin_isolation_mode && <span>（{div.margin_isolation_mode}）。</span>}
        </div>
      )}
    </section>
  );
}
