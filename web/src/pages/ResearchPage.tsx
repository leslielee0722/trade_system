import { displayCode } from "../utils/labels";
import { useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, Download, FlaskConical, Play } from "lucide-react";
import { api, type DashboardPayload, type Market, type ResearchPayload, type Venue } from "../api";
import { EquityChart } from "../components/EquityChart";
import { ResearchAudit } from "../components/ResearchAudit";
import { ExposureHistory } from "../components/RiskMetrics";
import { StrategyLedgerPanel } from "../components/StrategyLedgerPanel";
import { TimeText } from "../components/TimeText";
import type { DisplayTimezone, ResearchPageState } from "../types/navigation";
import { fmtCloseDate, fmtNum, fmtPct, fmtSignedNum, MARKET_LABELS } from "../utils/format";

interface Props {
  data: DashboardPayload | null;
  tz: DisplayTimezone;
  state: ResearchPageState;
  setState: React.Dispatch<React.SetStateAction<ResearchPageState>>;
  onToast: (msg: string, isError?: boolean) => void;
}

const VENUE_LABELS: Record<Venue, string> = {
  demo: "按 OKX 模拟盘已上架合约上市日截断",
  okx: "按 OKX 正式永续合约上市日截断（1Dutc 合约口径）",
  stock: "全历史长周期序列（离线现金/期货对照口径）",
};

const STRESS_PHASES: Record<string, string> = {
  gap: "开盘跳空",
  before_stop: "止损前/成交时",
  failed_stop: "止损失效",
};

export function ResearchPage({ data, tz, state, setState, onToast }: Props) {
  const [research, setResearch] = useState<ResearchPayload | null>(null);
  const [universeCount, setUniverseCount] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [running, setRunning] = useState(false);
  const initializedRef = useRef(false);
  const runSeqRef = useRef(0);

  useEffect(() => {
    api
      .getUniverse()
      .then((u) => {
        const syms = new Set<string>();
        (["A_SHARE", "US_STOCK", "COMMODITY", "BTC"] as Market[]).forEach((m) => {
          const entry = u[m];
          if (!entry) return;
          if (entry.benchmark) syms.add(`${m}:${entry.benchmark}`);
          (entry.symbols || []).forEach((s) => syms.add(`${m}:${s}`));
        });
        setUniverseCount(syms.size);
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    setLoading(true);
    const seq = ++runSeqRef.current;
    api
      .getLatestResearch()
      .then((res) => {
        if (seq !== runSeqRef.current) return;
        setResearch(res);
        if (!initializedRef.current) {
          initializedRef.current = true;
          setState((prev) => ({
            ...prev,
            start: res.start || prev.start,
            end: res.end || prev.end,
            venue: res.inputs?.venue || prev.venue,
            exitMode: res.exit_mode === "FIXED_2R" ? "FIXED_2R" : "MA20_TRAILING",
          }));
        }
      })
      .catch(() => {
        if (seq === runSeqRef.current) setResearch(null);
      })
      .finally(() => {
        if (seq === runSeqRef.current) setLoading(false);
      });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Recompute strictly clears stale in-flight assumptions and binds result to new batch!
  const handleRun = async () => {
    const seq = ++runSeqRef.current;
    setRunning(true);
    try {
      const res = await api.runResearch(state.start, state.end, false, state.exitMode, state.venue);
      if (seq !== runSeqRef.current) return;
      setResearch(res);
      onToast(
        `研究批次已重算完成：${res.experiment_record?.run_id || "最新批次"} · ${res.start} ~ ${res.end}（已平仓成交 ${res.trades_count ?? 0} 笔）`
      );
    } catch (e: any) {
      if (seq !== runSeqRef.current) return;
      onToast(e?.message || "运行研究回测失败（当前仍保留上一有效批次，未覆盖）", true);
    } finally {
      if (seq === runSeqRef.current) setRunning(false);
    }
  };

  const gs = research?.global_summary || {};
  const runId: string | null = research?.experiment_record?.run_id || null;
  const hasReplay = Boolean(research?.experiment_record?.replay && runId);
  const batchKey = `${runId || "legacy"}:${research?.inputs?.data_hash || ""}:${research?.start || ""}:${research?.end || ""}`;

  // Detect whether form parameters differ from the currently loaded batch!
  const formDiffersFromBatch = Boolean(
    research &&
      (research.start !== state.start ||
        research.end !== state.end ||
        (research.inputs?.venue && research.inputs.venue !== state.venue) ||
        (research.exit_mode && research.exit_mode !== state.exitMode))
  );

  // Requested vs Loaded Symbol Series count
  const seriesStats = useMemo(() => {
    const seriesObj = research?.inputs?.series;
    if (!seriesObj) {
      return { loadedSymbols: null, loadedSeries: null, unknownSourceSeries: 0 };
    }
    const keys = Object.keys(seriesObj);
    const uniqueSymbols = new Set(
      keys.map((k) => {
        const parts = k.split(":");
        return parts.length >= 2 ? `${parts[0]}:${parts[1]}` : k;
      })
    );
    const unknownSourceSeries = Object.values(seriesObj).filter((s) => s.sources?.unknown).length;
    return {
      loadedSymbols: uniqueSymbols.size,
      loadedSeries: keys.length,
      unknownSourceSeries,
    };
  }, [research?.inputs?.series]);

  const tradesCount = research?.trades_count ?? Number(gs.trade_count || 0);
  const insufficient = Boolean(research?.insufficient_data || tradesCount === 0);
  const hasExposure = gs.max_single_leg_leverage != null && gs.max_effective_leverage != null;
  const liveVersion = data?.runtime_meta?.rule_version || data?.framework_config?.rule_version;
  const comparableToLive = Boolean(
    hasExposure &&
      research &&
      liveVersion &&
      research.rule_version === liveVersion &&
      !formDiffersFromBatch &&
      research.config_hash === data?.runtime_meta?.config_hash &&
      research.deployment_commit === data?.runtime_meta?.deployment_commit
  );

  const isBusy = loading || running || Boolean(data?.operations?.research_running);

  return (
    <div className="stack">
      {/* 0. Formal 4-Market Strategy Ledger (AS01 / US01 / BTC01 / CM01) & Correlation Matrix */}
      {research && !isBusy && !formDiffersFromBatch && (
        <section className="panel" aria-label="回测摘要">
          <div className="between">
            <h2>回测摘要 · {research.start} 至 {research.end}</h2>
            <span className="chip amber">{insufficient ? "样本不足" : "历史回测 · 仅供研究"}</span>
          </div>
          <div className="daily-metrics" style={{ marginTop: 12 }}>
            <div><small>累计净收益率</small><strong>{insufficient || gs.total_return_pct == null ? "—" : fmtPct(Number(gs.total_return_pct))}</strong></div>
            <div><small>最大回撤</small><strong>{insufficient || gs.max_drawdown_pct == null ? "—" : fmtPct(-Math.abs(Number(gs.max_drawdown_pct)))}</strong></div>
            <div><small>已平仓交易</small><strong>{tradesCount} 笔</strong></div>
            <div><small>与当前版本比较</small><strong>{comparableToLive ? "版本一致" : "需核对"}</strong></div>
          </div>
          <small>本批结果不能代替独立样本外验证。A 股使用静态研究池。</small>
        </section>
      )}
      <details className="panel-disclosure">
        <summary>四市场策略结论与历史对照</summary>
        <StrategyLedgerPanel />
      </details>

      {/* 1. First-Screen Batch Control & Parameter Binding Header */}
      <section className="panel" aria-label="回测批次与重算控制">
        <div className="between" style={{ marginBottom: 12 }}>
          <div>
            <div className="row" style={{ gap: 8 }}>
              <FlaskConical size={18} />
              <h2>回测参数</h2>
              {research && (
                <span className="chip blue mono">
                  当前批次：{runId || "缓存批次（无编号）"}
                </span>
              )}
            </div>
            <small>研究数据独立于账户快照。更改参数后请重新计算。</small>
          </div>

          <div className="row research-controls">
            <input
              type="date"
              aria-label="回测起始日期"
              className="control-input"
              style={{ width: "auto" }}
              value={state.start}
              onChange={(e) => setState((p) => ({ ...p, start: e.target.value }))}
            />
            <span className="muted">至</span>
            <input
              type="date"
              aria-label="回测结束日期"
              className="control-input"
              style={{ width: "auto" }}
              value={state.end}
              onChange={(e) => setState((p) => ({ ...p, end: e.target.value }))}
            />
            <select
              aria-label="美股价格代理范围"
              className="control-input"
              style={{ width: "auto" }}
              value={state.venue}
              onChange={(e) => setState((p) => ({ ...p, venue: e.target.value as Venue }))}
            >
              <option value="demo">模拟合约上市后</option>
              <option value="okx">正式合约上市后</option>
              <option value="stock">股票全历史</option>
            </select>
            <select
              aria-label="离场规则模式"
              className="control-input"
              style={{ width: "auto" }}
              value={state.exitMode}
              onChange={(e) =>
                setState((p) => ({ ...p, exitMode: e.target.value as "MA20_TRAILING" | "FIXED_2R" }))
              }
            >
              <option value="MA20_TRAILING">
                均线 {data?.framework_config?.pullback_ma_period ?? 30} 跟踪
              </option>
              <option value="FIXED_2R">固定 2R 对照</option>
            </select>

            <button
              type="button"
              className="btn btn-primary"
              disabled={isBusy}
              onClick={() => void handleRun()}
            >
              <Play size={13} /> {isBusy ? "重算中..." : formDiffersFromBatch ? "按新参数重算批次" : "重算研究批次"}
            </button>

            {research && !isBusy && !formDiffersFromBatch && (
              <a
                className="btn"
                href={
                  hasReplay && runId
                    ? `/api/research/trades.csv?run_id=${encodeURIComponent(runId)}`
                    : "/api/research/trades.csv"
                }
              >
                <Download size={13} /> 导出本批成交 ({runId ? runId.slice(0, 8) : "当前缓存"})
              </a>
            )}
          </div>
        </div>

        {/* Strict Batch Mismatch Guard: Disables misleading exports when form inputs changed without recomputing! */}
        {formDiffersFromBatch && research && (
          <div className="warn-box between" role="status" style={{ marginBottom: 12 }}>
            <span>
              <strong>参数已切换但尚未重算：</strong>上方输入已改为{" "}
              <span className="mono">
                {state.start} ~ {state.end} · {displayCode(state.venue)} · {displayCode(state.exitMode)}
              </span>
              ，下方展示的仍是已载入批次{" "}
              <span className="mono">
                {runId || "旧缓存"} ({research.start} ~ {research.end})
              </span>
              。为防止串批次，已暂停导出按钮，请点击「按新参数重算批次」或还原参数。
            </span>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() =>
                setState((p) => ({
                  ...p,
                  start: research.start,
                  end: research.end,
                  venue: research.inputs?.venue || p.venue,
                  exitMode: research.exit_mode === "FIXED_2R" ? "FIXED_2R" : "MA20_TRAILING",
                }))
              }
            >
              还原为当前批次参数
            </button>
          </div>
        )}

        <details>
          <summary>版本、样本范围与交易成本</summary>
        {/* First-Screen Metadata Strip: Batch, Time Range, Requested vs Loaded, Rule, Price Proxy & Cost */}
        {research && (
          <div className="grid-3">
            <div className="record-card">
              <div className="between">
                <small>批次与时间范围</small>
                <span className={`chip ${insufficient ? "red" : comparableToLive ? "green" : "amber"}`}>
                  {insufficient
                    ? "零样本/数据不足"
                    : comparableToLive
                    ? "与线上代码一致"
                    : "与线上配置有差异"}
                </span>
              </div>
              <strong className="mono">
                {fmtCloseDate(research.start)} ~ {fmtCloseDate(research.end)}
              </strong>
              <small className="mono">
                批次 {runId || "未记录"} · 规则 {research.rule_version || "—"} · 离场 {displayCode(research.exit_mode)}
              </small>
            </div>

            <div className="record-card">
              <div className="between">
                <small>请求与载入行情数</small>
                <span
                  className={`chip ${
                    seriesStats.loadedSymbols === null
                      ? "amber"
                      : universeCount !== null && seriesStats.loadedSymbols < universeCount
                      ? "amber"
                      : "green"
                  }`}
                >
                  {seriesStats.loadedSymbols === null
                    ? "旧缓存未记录"
                    : universeCount !== null && seriesStats.loadedSymbols < universeCount
                    ? `缺 ${universeCount - seriesStats.loadedSymbols} 个标的`
                    : "已载入校验"}
                </span>
              </div>
              <strong className="mono">
                {seriesStats.loadedSymbols !== null
                  ? universeCount !== null
                    ? `已载入 ${seriesStats.loadedSymbols} / 请求池 ${universeCount} 标的`
                    : `已载入 ${seriesStats.loadedSymbols} 个标的`
                  : "未记录行情清单"}
              </strong>
              <small>
                {seriesStats.loadedSeries !== null
                  ? `共 ${seriesStats.loadedSeries} 组时间序列${
                      seriesStats.unknownSourceSeries > 0
                        ? `（${seriesStats.unknownSourceSeries} 组来源未记录）`
                        : ""
                    }`
                  : "重新运行回测后生成完整输入清单"}
              </small>
            </div>

            <div className="record-card">
              <div className="between">
                <small>美股价格代理与摩擦成本</small>
                <span className="chip">
                  磨损 {insufficient ? "—" : `${Number(gs.wear_pct_of_initial || 0).toFixed(2)}%`}
                </span>
              </div>
              <strong style={{ fontSize: 13.5 }}>
                {research.inputs?.venue ? VENUE_LABELS[research.inputs.venue] : "价格代理范围未记录"}
              </strong>
              <small>
                含手续费与滑点总成本{" "}
                <span className="mono">
                  {gs.total_costs != null ? `${fmtNum(Number(gs.total_costs))} CNY` : "已计入净损益"}
                </span>{" "}
                · A 股使用静态研究池
              </small>
            </div>
          </div>
        )}
        </details>
      </section>

      {loading ? (
        <section className="panel">
          <div className="empty-state">正在加载研究批次报告...</div>
        </section>
      ) : running ? (
        <section className="panel">
          <div className="empty-state">
            正在按参数（{state.start} ~ {state.end} · {displayCode(state.venue)} · {displayCode(state.exitMode)}）重新计算研究批次，请稍候...
          </div>
        </section>
      ) : !research ? (
        <section className="panel">
          <div className="empty-state">
            尚未生成研究回测批次。请点击上方「重算研究批次」生成报告。
          </div>
        </section>
      ) : (
        <>
          {/* 2. Side-by-Side Equity Curve & Complete Trade Cycles ("净值与完整交易周期并列") */}
          <div className="workbench-grid">
            {/* Left: Portfolio Equity Curve + Headline Return/Risk Metrics */}
            <section className="panel" aria-label="组合净值与收益指标">
              <div className="between" style={{ marginBottom: 12 }}>
                <div>
                  <h2>组合净值曲线（人民币 CNY 口径）</h2>
                  <small>
                    {gs.closed_net_pnl != null
                      ? `已平仓净损益 ${fmtSignedNum(Number(gs.closed_net_pnl))} CNY · 期末未平仓浮盈亏 ${fmtSignedNum(Number(gs.open_net_pnl))} CNY（${gs.open_legs ?? 0} 笔）`
                      : "净值曲线未计入假设强平与盘口深度，不可直接外推实盘收益"}
                  </small>
                </div>
                {insufficient && (
                  <span className="chip red">
                    <AlertTriangle size={12} /> 数据不足
                  </span>
                )}
              </div>

              {!insufficient && research.global_equity_curve.length > 0 ? (
                <EquityChart data={research.global_equity_curve} />
              ) : (
                <div className="empty-state">零样本或数据不足，不绘制误导性的 0.00% 平直线。</div>
              )}

              <div className="grid-4" style={{ marginTop: 14 }}>
                <div className="record-card">
                  <small>累计收益 / 年化</small>
                  <strong className={`mono ${!insufficient && Number(gs.total_return_pct) >= 0 ? "green" : "red"}`}>
                    {insufficient ? "数据不足" : fmtPct(Number(gs.total_return_pct))}
                  </strong>
                  <small className="mono">
                    CAGR {insufficient ? "—" : fmtPct(Number(gs.cagr_pct))}
                  </small>
                </div>
                <div className="record-card">
                  <small>最大回撤 / Calmar</small>
                  <strong className="mono red">
                    {insufficient ? "数据不足" : `−${Math.abs(Number(gs.max_drawdown_pct || 0)).toFixed(2)}%`}
                  </strong>
                  <small className="mono">
                    Calmar {insufficient ? "—" : fmtNum(Number(gs.calmar_ratio))}
                  </small>
                </div>
                <div className="record-card">
                  <small>Sharpe / 盈亏比</small>
                  <strong className="mono">
                    {insufficient
                      ? "数据不足"
                      : `${fmtNum(Number(gs.sharpe_ratio))} / ${fmtNum(Number(gs.profit_factor))}`}
                  </strong>
                  <small className="mono">
                    胜率 {insufficient ? "—" : `${Number(gs.win_rate_pct || 0).toFixed(1)}%`}
                  </small>
                </div>
                <div className="record-card">
                  <small>期望 R / 杠杆峰值</small>
                  <strong className="mono">
                    {insufficient ? "数据不足" : `${fmtSignedNum(Number(gs.expectancy_r || 0), 2)}R`}
                  </strong>
                  <small className="mono">
                    峰值杠杆 {hasExposure ? `${Number(gs.max_effective_leverage).toFixed(2)}×` : "未记录"}
                  </small>
                </div>
              </div>
            </section>

            {/* Right: Complete Trade Cycles & Representative Cycle Table */}
            <section className="panel" aria-label="完整交易周期与成交样本">
              <div className="between" style={{ marginBottom: 10 }}>
                <div>
                  <h2>完整交易周期与肥尾分布 ({insufficient ? 0 : tradesCount} 笔)</h2>
                  <small>历史成交表仅统计已平仓完整周期；期末在途持仓单独列示</small>
                </div>
              </div>

              <div className="queue-list">
                <div className="queue-item">
                  <div className="queue-item-main">
                    <b>最近离场时间与最长空仓天数</b>
                    <small>用于排查策略停机死锁；风险熔断时刻：{research.risk_halt_time || "全程未触发"}</small>
                  </div>
                  <div style={{ textAlign: "right" }}>
                    <strong className="mono">{research.last_trade_exit_time || "无成交"}</strong>
                    <div
                      className={`mono ${(research.longest_flat_days ?? 0) > 180 ? "amber" : "muted"}`}
                      style={{ fontSize: 12 }}
                    >
                      末次后空仓 {research.longest_flat_days ?? 0} 天
                    </div>
                  </div>
                </div>

                {!insufficient && (
                  <>
                    <div className="queue-item">
                      <div className="queue-item-main">
                        <b>大盈利周期贡献（去前 5 大单后收益）</b>
                        <small>
                          ≥3R / 5R / 10R：{gs.r3_plus_count ?? 0} / {gs.r5_plus_count ?? 0} /{" "}
                          {gs.r10_plus_count ?? 0} 笔
                        </small>
                      </div>
                      <strong
                        className={`mono ${Number(gs.ex_top5_return_pct ?? 0) >= 0 ? "green" : "red"}`}
                      >
                        {gs.ex_top5_return_pct == null ? "—" : fmtPct(Number(gs.ex_top5_return_pct))}
                      </strong>
                    </div>

                    <div className="queue-item">
                      <div className="queue-item-main">
                        <b>正金字塔加仓分腿贡献</b>
                        <small>
                          加仓成交 {gs.addon_trade_count ?? 0} 笔 · 平均持仓{" "}
                          {Number(gs.avg_holding_days || 0).toFixed(1)} 天 · 最大连亏{" "}
                          {gs.max_consecutive_losses ?? 0} 次
                        </small>
                      </div>
                      <strong className={`mono ${Number(gs.addon_net_pnl || 0) >= 0 ? "green" : "red"}`}>
                        {fmtSignedNum(Number(gs.addon_net_pnl || 0), 0)} CNY
                      </strong>
                    </div>
                  </>
                )}
              </div>

              {/* Representative Closed Trade Cycles Sample */}
              {Array.isArray(research.reviews) && research.reviews.length > 0 && (
                <div style={{ marginTop: 10, maxHeight: 235, overflowY: "auto" }}>
                  <table className="resp-table">
                    <thead>
                      <tr>
                        <th>标的 / 阶段</th>
                        <th>入场 ~ 离场</th>
                        <th>R 倍数</th>
                        <th style={{ textAlign: "right" }}>净损益</th>
                      </tr>
                    </thead>
                    <tbody>
                      {research.reviews.slice(0, 12).map((tr: any, idx: number) => (
                        <tr key={tr.trade_id || idx}>
                          <td>
                            <strong>{tr.symbol}</strong>{" "}
                            <span className={`chip ${tr.direction === "LONG" ? "green" : "red"}`}>
                              {displayCode(tr.direction)}
                            </span>{" "}
                            <small>{displayCode(tr.conviction_tier)}</small>
                          </td>
                          <td data-label="周期" className="mono" style={{ fontSize: 11.5 }}>
                            {String(tr.entry_time || "").slice(0, 10)} ~{" "}
                            {String(tr.exit_time || "").slice(0, 10)}
                          </td>
                          <td
                            data-label="R 倍数"
                            className={`mono ${Number(tr.r_multiple) >= 0 ? "green" : "red"}`}
                          >
                            {fmtSignedNum(Number(tr.r_multiple), 2)}R
                          </td>
                          <td
                            data-label="净损益"
                            className={`mono ${Number(tr.net_pnl) >= 0 ? "green" : "red"}`}
                          >
                            {fmtSignedNum(Number(tr.net_pnl), 0)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>
          </div>

          {/* 3. Grouped Sections: Attribution & Exposure / Stress Tests / Stability & Reproducibility */}
          <div className="segment" role="group" aria-label="研究分析分组">
            <button
              type="button"
              aria-pressed={state.subTab === "attribution"}
              onClick={() => setState((p) => ({ ...p, subTab: "attribution" }))}
            >
              分市场归因与基线对照
            </button>
            <button
              type="button"
              aria-pressed={state.subTab === "stress"}
              onClick={() => setState((p) => ({ ...p, subTab: "stress" }))}
            >
              压力测试（成本·保证金·蒙特卡洛）
            </button>
            <button
              type="button"
              aria-pressed={state.subTab === "repro"}
              onClick={() => setState((p) => ({ ...p, subTab: "repro" }))}
            >
              稳定性与复现详情 ({research.experiments_history?.length ?? 0})
            </button>
          </div>

          {state.subTab === "attribution" && (
            <div className="stack">
              <div className="grid-2">
                <section className="panel">
                  <h2 style={{ marginBottom: 12 }}>分市场收益归因与持仓峰值</h2>
                  <table className="resp-table">
                    <thead>
                      <tr>
                        <th>市场</th>
                        <th>累计收益</th>
                        <th>最大回撤</th>
                        <th>持仓峰值 / 上限</th>
                        <th style={{ textAlign: "right" }}>Sharpe / 成交</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(research.market_summaries || []).map((m: any) => (
                        <tr key={m.market || m.scope}>
                          <td>
                            <strong>
                              {MARKET_LABELS[(m.market || m.scope) as Market] || m.market || m.scope}
                            </strong>
                          </td>
                          <td
                            data-label="累计收益"
                            className={`mono ${Number(m.total_return_pct) >= 0 ? "green" : "red"}`}
                          >
                            {fmtPct(Number(m.total_return_pct))}
                          </td>
                          <td data-label="最大回撤" className="mono red">
                            −{Math.abs(Number(m.max_drawdown_pct || 0)).toFixed(2)}%
                          </td>
                          <td
                            data-label="峰值 / 上限"
                            className={`mono ${m.peak_open_symbols > m.max_open_positions ? "red" : ""}`}
                          >
                            {m.peak_open_symbols ?? "—"} / {m.max_open_positions ?? "—"}
                          </td>
                          <td className="mono">
                            {fmtNum(Number(m.sharpe_ratio))} · {m.trade_count ?? 0} 笔
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </section>

                <section className="panel">
                  <h2 style={{ marginBottom: 12 }}>固定基线 vs 消融方案对照</h2>
                  <table className="resp-table">
                    <thead>
                      <tr>
                        <th>对照方案</th>
                        <th>收益</th>
                        <th>最大回撤</th>
                        <th style={{ textAlign: "right" }}>Sharpe / 成交</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(research.variant_comparison || []).map((v: any, idx: number) => (
                        <tr key={idx}>
                          <td>
                            <strong>{v.variant || v.name}</strong>
                          </td>
                          <td
                            data-label="收益"
                            className={`mono ${
                              Number(v.total_return_pct ?? v.return_pct) >= 0 ? "green" : "red"
                            }`}
                          >
                            {fmtPct(Number(v.total_return_pct ?? v.return_pct))}
                          </td>
                          <td data-label="最大回撤" className="mono red">
                            −{Math.abs(Number(v.max_drawdown_pct ?? v.max_dd_pct ?? 0)).toFixed(2)}%
                          </td>
                          <td className="mono">
                            {fmtNum(Number(v.sharpe ?? v.sharpe_ratio))} ·{" "}
                            {v.trades ?? v.trade_count ?? "—"} 笔
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </section>
              </div>

              {!insufficient && hasExposure && <ExposureHistory research={research} />}
            </div>
          )}

          {state.subTab === "stress" && (
            <div className="stack">
              <div className="grid-2">
                <section className="panel">
                  <h2 style={{ marginBottom: 12 }}>交易成本与滑点倍增压力测试</h2>
                  <table className="resp-table">
                    <thead>
                      <tr>
                        <th>成本情景</th>
                        <th>累计收益</th>
                        <th>最大回撤</th>
                        <th style={{ textAlign: "right" }}>Sharpe / 磨损</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(research.stress_tests || []).map((s) => (
                        <tr key={s.scenario}>
                          <td>
                            <strong>{s.scenario}</strong> ({s.multiplier}×)
                          </td>
                          <td
                            data-label="累计收益"
                            className={`mono ${s.return_pct >= 0 ? "green" : "red"}`}
                          >
                            {fmtPct(s.return_pct)}
                          </td>
                          <td data-label="最大回撤" className="mono red">
                            −{Math.abs(s.max_dd_pct).toFixed(2)}%
                          </td>
                          <td className="mono">
                            {fmtNum(s.sharpe)} · 磨损 {s.wear_pct.toFixed(2)}%
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </section>

                <section className="panel">
                  <h2 style={{ marginBottom: 12 }}>路径依赖蒙特卡洛与准入核对清单</h2>
                  {research.monte_carlo && (
                    <div className="info-box" style={{ marginBottom: 10 }}>
                      <div className="metric-row">
                        <span>模拟轮次 / 抽样笔数</span>
                        <span className="mono">
                          {research.monte_carlo.iterations} / {research.monte_carlo.sample_trades}
                        </span>
                      </div>
                      <div className="metric-row">
                        <span>收益中位数 (P05 ~ P95)</span>
                        <span className="mono">
                          {fmtPct(research.monte_carlo.median_return_pct)} (
                          {fmtPct(research.monte_carlo.p05_return_pct)} ~{" "}
                          {fmtPct(research.monte_carlo.p95_return_pct)})
                        </span>
                      </div>
                      <div className="metric-row">
                        <span>95% / 99% 尾部最大回撤</span>
                        <span className="mono red">
                          −{Math.abs(research.monte_carlo.p95_worst_dd_pct).toFixed(2)}% / −
                          {Math.abs(research.monte_carlo.p99_worst_dd_pct).toFixed(2)}%
                        </span>
                      </div>
                      <div className="metric-row">
                        <span>正收益概率</span>
                        <strong className="mono green">
                          {research.monte_carlo.prob_profitable_pct.toFixed(1)}%
                        </strong>
                      </div>
                    </div>
                  )}
                  {(research.pass_checklist || []).map((c, i) => (
                    <div key={i} className="metric-row">
                      <span>{c.criterion}</span>
                      <span className={`chip ${c.passed ? "green" : "red"}`}>
                        {c.passed ? "通过" : "未通过"}
                      </span>
                    </div>
                  ))}
                </section>
              </div>

              {Boolean(research.margin_stress?.length) && (
                <section className="panel">
                  <div style={{ marginBottom: 10 }}>
                    <h2>保证金维持线压力测试</h2>
                    <small>
                      统计触及维持保证金线的检查点（同一持仓可多次触线，不等同实际强平笔数；压力结果不回写净值曲线）
                    </small>
                  </div>
                  <table className="resp-table">
                    <thead>
                      <tr>
                        <th>保证金假设</th>
                        <th>检查点</th>
                        <th>开盘 / 止损前 / 止损失效触线</th>
                        <th>最低余量</th>
                        <th style={{ textAlign: "right" }}>最不利时点</th>
                      </tr>
                    </thead>
                    <tbody>
                      {research.margin_stress!.map((s) => (
                        <tr key={`${s.mode}-${String(s.leverage)}`}>
                          <td>
                            <strong>
                              {s.mode === "cross"
                                ? "分市场全仓"
                                : s.leverage
                                ? `逐仓 ${s.leverage}×`
                                : "逐仓 · 原分配"}
                            </strong>
                          </td>
                          <td data-label="检查点" className="mono">
                            {s.samples}
                            {s.incomplete > 0 && <span className="red"> (缺 {s.incomplete})</span>}
                          </td>
                          <td data-label="触线次数" className="mono">
                            {s.samples ? `${s.gap} / ${s.before_stop} / ${s.failed_stop}` : "—"}
                          </td>
                          <td
                            data-label="最低余量"
                            className={`mono ${(s.minimum_buffer_pct ?? 1) <= 0 ? "red" : ""}`}
                          >
                            {s.minimum_buffer_pct == null ? "—" : `${s.minimum_buffer_pct.toFixed(2)}%`}
                          </td>
                          <td data-label="最不利时点">
                            {s.worst
                              ? `${s.worst.time.slice(0, 16)} · ${s.worst.symbols.join("/")} (${
                                  STRESS_PHASES[s.worst.phase] || s.worst.phase
                                })`
                              : "无样本"}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </section>
              )}
            </div>
          )}

          {state.subTab === "repro" && (
            <div className="stack">
              {/* Keyed by batchKey so cache check state NEVER leaks across batches! */}
              <ResearchAudit key={batchKey} report={research} disabled={formDiffersFromBatch} />

              <div className="grid-2">
                <section className="panel">
                  <h2 style={{ marginBottom: 12 }}>参数高原邻域稳定性扫描</h2>
                  <table className="resp-table">
                    <thead>
                      <tr>
                        <th>参数</th>
                        <th>取值</th>
                        <th>收益</th>
                        <th style={{ textAlign: "right" }}>回撤 / Sharpe</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(research.parameter_plateau || []).map((p, i) => (
                        <tr key={i} className={p.is_default ? "row-selected" : ""}>
                          <td>
                            {p.parameter} {p.is_default && <span className="chip blue">当前默认</span>}
                          </td>
                          <td data-label="取值" className="mono">
                            {p.value}
                          </td>
                          <td
                            data-label="收益"
                            className={`mono ${p.return_pct >= 0 ? "green" : "red"}`}
                          >
                            {fmtPct(p.return_pct)}
                          </td>
                          <td className="mono">
                            −{Math.abs(p.max_dd_pct).toFixed(2)}% · {fmtNum(p.sharpe)}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </section>

                <section className="panel">
                  <h2 style={{ marginBottom: 12 }}>历史实验批次台账（各自独立绑定复现包）</h2>
                  {(research.experiments_history || []).length === 0 ? (
                    <div className="empty-state">暂无历史实验台账记录。</div>
                  ) : (
                    <table className="resp-table">
                      <thead>
                        <tr>
                          <th>批次 / 版本</th>
                          <th>区间与价格代理</th>
                          <th>收益 / 回撤</th>
                          <th style={{ textAlign: "right" }}>绑定下载</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(research.experiments_history || []).slice(0, 15).map((e: any, i: number) => {
                          const eRunId = e.run_id;
                          const isCurrent = Boolean(runId && eRunId === runId);
                          return (
                            <tr key={eRunId || i} className={isCurrent ? "row-selected" : ""}>
                              <td>
                                <strong className="mono">{eRunId || e.rule_version || "历史记录"}</strong>
                                {isCurrent && <span className="chip blue" style={{ marginLeft: 6 }}>当前批次</span>}
                                <div className="muted" style={{ fontSize: 11.5 }}>
                                  <TimeText
                                    value={e.timestamp_utc || e.recorded_at || e.timestamp}
                                    tz={tz}
                                    assumeUtc={Boolean(e.timestamp_utc)}
                                    emptyLabel="时间未记录"
                                  />
                                </div>
                              </td>
                              <td data-label="区间" className="mono" style={{ fontSize: 12 }}>
                                {e.window || [e.start, e.end].filter(Boolean).join(" ~ ")}
                                {e.venue && <div className="muted">{displayCode(e.venue)}</div>}
                              </td>
                              <td data-label="收益 / 回撤" className="mono">
                                <span className={Number(e.total_return_pct ?? e.return_pct ?? 0) >= 0 ? "green" : "red"}>
                                  {fmtPct(Number(e.total_return_pct ?? e.return_pct ?? 0))}
                                </span>{" "}
                                /{" "}
                                <span className="red">
                                  −{Math.abs(Number(e.max_drawdown_pct ?? e.max_dd_pct ?? 0)).toFixed(2)}%
                                </span>
                              </td>
                              <td>
                                {e.replay && eRunId ? (
                                  <a
                                    className="link-btn"
                                    href={`/api/research/replay.zip?run_id=${encodeURIComponent(eRunId)}`}
                                  >
                                    下载 {String(eRunId).slice(0, 8)}
                                  </a>
                                ) : (
                                  <small>无复现包</small>
                                )}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  )}
                </section>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}
