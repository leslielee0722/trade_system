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
            <h2>策略总账（AS01 · US01 · BTC01 · CM01）与分市场独立实证</h2>
            <span className="chip blue" style={{ whiteSpace: "normal" }}>
              {ledger.ledger_version} · {ledger.trailing_exit_label}
            </span>
          </div>
          <small>
            {ledger.breakeven_rule} · {ledger.industry_concentration_rule} · 负期望品种诚实证伪停用
          </small>
        </div>
        {div.equal_weight_return && (
          <span className="chip green" style={{ whiteSpace: "normal" }}>
            三有效市场等权汇总 {div.equal_weight_return} · 最大回撤 {div.equal_weight_max_dd} · Calmar{" "}
            {div.equal_weight_calmar}
          </span>
        )}
      </div>

      <div style={{ overflowX: "auto" }}>
        <table className="resp-table">
          <thead>
            <tr>
              <th>编号 / 策略与交易载体</th>
              <th>原基线 (1x / 2x)</th>
              <th>v3.1 更新后 (1x / 2x)</th>
              <th>最大回撤 / Calmar</th>
              <th>去前2大盈利</th>
              <th>当前裁决</th>
            </tr>
          </thead>
          <tbody>
            {strategies.map((s) => (
              <tr key={s.id}>
                <td data-label="策略">
                  <div>
                    <strong>{s.name}</strong>{" "}
                    <span className="chip mono">{s.risk_per_trade_pct}% 风险 · ≤{s.max_slots}席</span>
                  </div>
                  <small className="muted" style={{ display: "block", marginTop: 2 }}>
                    {s.carrier}
                  </small>
                  <small style={{ display: "block", marginTop: 2 }}>{s.key_rules}</small>
                </td>
                <td data-label="原基线" className="mono">
                  {s.baseline_1x_2x}
                </td>
                <td
                  data-label="v3.1 (1x/2x)"
                  className={`mono ${s.verdict === "FALSIFIED_PAUSED" ? "red" : "green"}`}
                >
                  <strong>{s.v31_1x_2x}</strong>
                </td>
                <td data-label="回撤 / Calmar" className="mono">
                  {s.max_dd} · {s.calmar}
                </td>
                <td data-label="去前2盈利" className="mono">
                  {s.ex_top2_profit}
                </td>
                <td data-label="当前裁决">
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
            AS01 vs US01 = {corr.AS01_vs_US01} · AS01 vs BTC01 = {corr.AS01_vs_BTC01} · US01 vs BTC01 ={" "}
            {corr.US01_vs_BTC01}
          </span>{" "}
          （近乎零相关，按配置本金加权累计 {div.capital_weighted_return}，最大回撤收敛至{" "}
          {div.capital_weighted_max_dd}，Calmar {div.capital_weighted_calmar}）。
        </div>
      )}
    </section>
  );
}
