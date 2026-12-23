import { ResearchAudit } from "../components/ResearchAudit";
import { ExposureHistory } from "../components/RiskMetrics";
import { useEffect, useState } from "react";
import { AlertTriangle, Download, FlaskConical, Play } from "lucide-react";
import { api, type DashboardPayload, type ResearchPayload, type Venue } from "../api";
import { EquityChart } from "../components/EquityChart";
import { fmtNum, fmtPct, MARKET_LABELS } from "../utils/format";

interface Props {
  data: DashboardPayload;
  onToast: (msg: string, isError?: boolean) => void;
}

export function ResearchPage({ data, onToast }: Props) {
  const [research, setResearch] = useState<ResearchPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [running, setRunning] = useState(false);
  const [venue, setVenue] = useState<Venue>("demo");
  const venues = {demo: "模拟合约上市后", okx: "正式合约上市后", stock: "股票全历史"};
  const [start, setStart] = useState("2022-01-01");
  const [end, setEnd] = useState("2026-12-10");
  const [exitMode, setExitMode] = useState<"MA20_TRAILING" | "FIXED_2R">("MA20_TRAILING");
  const [subTab, setSubTab] = useState<"overview" | "stress" | "experiments">("overview");

  useEffect(() => {
    setLoading(true);
    api
      .getLatestResearch()
      .then((res) => {
        setResearch(res);
        setStart(res.start);
        setEnd(res.end);
        if (res.inputs) setVenue(res.inputs.venue);
        if (res.exit_mode === "FIXED_2R") setExitMode(res.exit_mode);
      })
      .catch(() => setResearch(null))
      .finally(() => setLoading(false));
  }, []);

  const handleRun = async () => {
    setRunning(true);
    try {
      const res = await api.runResearch(start, end, false, exitMode, venue);
      setResearch(res);
      onToast(`研究回测完成：${res.start} ~ ${res.end}（成交 ${res.trades_count ?? 0} 笔）`);
    } catch (e: any) {
      onToast(e?.message || "运行研究回测失败", true);
    } finally {
      setRunning(false);
    }
  };

  const gs = research?.global_summary || {};
  const noAdd = research?.variant_comparison?.find(v => v.variant?.includes("仅首仓"));
  const hasExposure = gs.max_single_leg_leverage != null && gs.max_effective_leverage != null;
  const tradesCount = research?.trades_count ?? Number(gs.trade_count || 0);
  const insufficient = Boolean(research?.insufficient_data || tradesCount === 0);
  const liveVersion = data.runtime_meta?.rule_version || data.framework_config?.rule_version;
  const runId = research?.experiment_record?.replay ? research.experiment_record.run_id : null;
  const comparable = Boolean(hasExposure && research && liveVersion && research.rule_version === liveVersion &&
    research.start === start && research.end === end && research.exit_mode === exitMode &&
    research.inputs?.venue === venue && research.config_hash === data.runtime_meta?.config_hash &&
    research.deployment_commit === data.runtime_meta?.deployment_commit);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      {/* Run Control Header */}
      <div className="card">
        <div className="card-header">
          <div>
            <div className="card-title"><FlaskConical size={16} /> 历史回测与研究实验室</div>
            <div className="card-subtitle">优先校验数据完整性、版本可比性与停机/空仓期，再审阅收益与回撤</div>
          </div>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
            <input
              type="date"
              value={start}
              onChange={(e) => setStart(e.target.value)}
              style={{ background: "var(--bg-0)", color: "var(--text-0)", border: "1px solid var(--border)", borderRadius: 6, padding: "5px 8px", fontSize: 12 }}
            />
            <span className="muted">至</span>
            <input
              type="date"
              value={end}
              onChange={(e) => setEnd(e.target.value)}
              style={{ background: "var(--bg-0)", color: "var(--text-0)", border: "1px solid var(--border)", borderRadius: 6, padding: "5px 8px", fontSize: 12 }}
            />
            <select aria-label="美股历史范围" value={venue} onChange={e => setVenue(e.target.value as Venue)}>
              {Object.entries(venues).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
            </select>
            <select
              value={exitMode}
              onChange={(e) => setExitMode(e.target.value as "MA20_TRAILING" | "FIXED_2R")}
              style={{ background: "var(--bg-0)", color: "var(--text-0)", border: "1px solid var(--border)", borderRadius: 6, padding: "5px 8px", fontSize: 12 }}
            >
              <option value="MA20_TRAILING">MA{data.framework_config?.pullback_ma_period ?? 30} 跟踪（主方案）</option>
              <option value="FIXED_2R">固定 2R 对照组</option>
            </select>
            <button className="btn btn-primary" disabled={loading || running || data.operations?.research_running} onClick={() => void handleRun()}>
              <Play size={13} /> {running || data.operations?.research_running ? "回测运行中..." : "运行研究回测"}
            </button>
            {research && <a className="btn" href={runId ? `/api/research/trades.csv?run_id=${runId}` : "/api/research/trades.csv"}>
              <Download size={13} /> 导出本次成交
            </a>}
          </div>
        </div>
        <div className="card-subtitle">美股按所选上市日限制开仓，价格仍取股票行情。A 股使用静态研究池。收益曲线未计入假设强平及真实成交深度，不能直接推算实盘收益。</div>
      </div>

      {loading ? (
        <div className="card"><div className="empty-state">正在加载最近研究回测缓存...</div></div>
      ) : !research ? (
        <div className="card">
          <div className="empty-state">
            尚未生成研究回测缓存。请点击上方「运行研究回测」生成最新对照报告。
          </div>
        </div>
      ) : (
        <>
          {/* 1. First-Screen Auditability Banner: Data Completeness, Comparability, Last Trade, Longest Flat/Halt */}
          <div className={`card ${insufficient ? "card-danger" : !comparable ? "card-warn" : ""}`}>
            <div className="card-header" style={{ marginBottom: 10 }}>
              <div className="card-title">
                数据完整性、版本可比性与停机审计
                {insufficient ? (
                  <span className="badge badge-danger"><AlertTriangle size={11} /> 数据不足 / 零样本</span>
                ) : comparable ? (
                  <span className="badge badge-ok">代码、配置与所选范围一致</span>
                ) : (
                  <span className="badge badge-warn">版本、配置或范围有差异，请重新运行</span>
                )}
              </div>
              <span className="mono card-subtitle">
                已缓存 · {research.inputs ? venues[research.inputs.venue] : "旧版范围未记录"} · 区间 {research.start} ~ {research.end} · 回测版本 {research.rule_version || "—"} · 离场 {research.exit_mode}
              </span>
            </div>
            {gs.closed_net_pnl != null && <div className="card-subtitle" style={{marginBottom: 12}}>
              已平仓净损益 ¥{fmtNum(Number(gs.closed_net_pnl))} · 期末持仓净损益 ¥{fmtNum(Number(gs.open_net_pnl))}（{gs.open_legs} 笔，已扣入场费和持有成本） · 期末权益 ¥{fmtNum(Number(gs.final_equity))}
            </div>}
            <div className="grid-4">
              <div>
                <div className="kpi-label"><span>有效成交分腿数</span></div>
                <div className="kpi-value mono">{insufficient ? "数据不足 (0)" : `${tradesCount} 笔`}</div>
                <div className="kpi-sub">绝不将零样本渲染为 0.00% 收益</div>
              </div>
              <div>
                <div className="kpi-label"><span>最近一次成交离场</span></div>
                <div className="kpi-value mono" style={{ fontSize: 16 }}>{research.last_trade_exit_time || "无成交"}</div>
                <div className="kpi-sub">用于核查是否存在长期停机死锁</div>
              </div>
              <div>
                <div className="kpi-label"><span>末次离场后空仓/停机天数</span></div>
                <div className={`kpi-value mono ${(research.longest_flat_days ?? 0) > 180 ? "warn" : ""}`}>
                  {research.longest_flat_days ?? 0} 天
                </div>
                <div className="kpi-sub">风险硬熔断时刻：{research.risk_halt_time || "全程未触发"}</div>
              </div>
              <div>
                <div className="kpi-label"><span>本次回测加仓次数上限</span></div>
                <div className="kpi-value mono" style={{ fontSize: 16 }}>
                  {gs.max_adds_by_market ? ["A_SHARE", "US_STOCK", "BTC"].map(m => gs.max_adds_by_market[m] ?? "—").join(" / ") : "需重新回测"}
                </div>
                <div className="kpi-sub">A 股 / 美股 / BTC · 0 表示关闭</div>
              </div>
            </div>
          </div>

          {/* 2. Headline Return & Risk KPIs (Explicitly Masked if Insufficient Data!) */}
          <div className="grid-4">
            <div className="card">
              <div className="kpi-label"><span>组合累计收益（含浮盈亏）</span></div>
              <div className={`kpi-value mono ${!insufficient && Number(gs.total_return_pct) >= 0 ? "pos" : "muted"}`}>
                {insufficient ? "数据不足" : fmtPct(Number(gs.total_return_pct))}
              </div>
              <div className="kpi-sub">年化 CAGR：{insufficient ? "—" : fmtPct(Number(gs.cagr_pct))}</div>
            </div>
            <div className="card">
              <div className="kpi-label"><span>最大回撤 / 卡玛比率</span></div>
              <div className="kpi-value mono neg">
                {insufficient ? "数据不足" : `${Number(gs.max_drawdown_pct || 0).toFixed(2)}%`}
              </div>
              <div className="kpi-sub">Calmar：{insufficient ? "—" : fmtNum(Number(gs.calmar_ratio))}</div>
            </div>
            <div className="card">
              <div className="kpi-label"><span>Sharpe / 盈亏比 (PF)</span></div>
              <div className="kpi-value mono">
                {insufficient ? "数据不足" : `${fmtNum(Number(gs.sharpe_ratio))} / ${fmtNum(Number(gs.profit_factor))}`}
              </div>
              <div className="kpi-sub">胜率：{insufficient ? "—" : `${Number(gs.win_rate_pct || 0).toFixed(1)}%`}</div>
            </div>
            <div className="card">
              <div className="kpi-label"><span>平均 R 倍数 / 总摩擦磨损</span></div>
              <div className="kpi-value mono">
                {insufficient ? "数据不足" : `${Number(gs.expectancy_r || 0).toFixed(2)}R`}
              </div>
              <div className="kpi-sub">摩擦占初始资金：{insufficient ? "—" : `${Number(gs.wear_pct_of_initial || 0).toFixed(2)}%`}</div>
            </div>
          </div>

          <ResearchAudit key={runId || "legacy"} report={research} />

          {/* 2b. Sec. 7.2 Tony + BitFatty 6-Category Trend Diagnostics */}
          {!insufficient && (
            <div className="grid-4">
              <div className="card">
                <div className="kpi-label"><span>去前 5 大单收益 (肥尾检验)</span></div>
                <div className={`kpi-value mono ${Number(gs.ex_top5_return_pct) >= 0 ? "pos" : "neg"}`}>
                  {gs.ex_top5_return_pct == null ? "—" : fmtPct(Number(gs.ex_top5_return_pct))}
                </div>
                <div className="kpi-sub">
                  ≥3R / 5R / 10R：{gs.r3_plus_count ?? 0} / {gs.r5_plus_count ?? 0} / {gs.r10_plus_count ?? 0} 笔
                </div>
              </div>
              <div className="card">
                <div className="kpi-label"><span>加仓分腿已实现损益</span></div>
                <div className={`kpi-value mono ${Number(gs.addon_net_pnl || 0) >= 0 ? "pos" : "neg"}`}>
                  ¥{Number(gs.addon_net_pnl || 0).toLocaleString("zh-CN", { maximumFractionDigits: 0 })}
                </div>
                <div className="kpi-sub">{gs.addon_trade_count ?? 0} 笔
                  {noAdd?.return_pct != null && gs.total_return_pct != null &&
                    <> · 组合收益较仅首仓 {Number(gs.total_return_pct - noAdd.return_pct).toFixed(2)} 个百分点</>}</div>
              </div>
              <div className="card">
                <div className="kpi-label"><span>试错成本 / 最大连亏</span></div>
                <div className="kpi-value mono">
                  {Number(gs.avg_loss_r || 0).toFixed(2)}R / {gs.max_consecutive_losses ?? 0} 连亏
                </div>
                <div className="kpi-sub">平均持仓：{Number(gs.avg_holding_days || 0).toFixed(1)} 天</div>
              </div>
              <div className="card">
                <div className="kpi-label"><span>组合总杠杆峰值（日末）</span></div>
                <div className="kpi-value mono">{hasExposure ? Number(gs.max_effective_leverage).toFixed(2) + "×" : "需重新回测"}</div>
                <div className="kpi-sub">
                  {hasExposure && <>单笔峰值 {Number(gs.max_single_leg_leverage).toFixed(2)}× · </>}
                  {research.margin_stress?.length ? "另见保证金压力测试" : "未进行保证金压力测试"}
                </div>
              </div>
            </div>
          )}

          {/* Sub-navigation inside Research */}
          <div className="pill-group">
            <button className={`pill-btn ${subTab === "overview" ? "active" : ""}`} onClick={() => setSubTab("overview")}>
              资金曲线、分市场归因与基线对照
            </button>
            <button className={`pill-btn ${subTab === "stress" ? "active" : ""}`} onClick={() => setSubTab("stress")}>
              成本压力、时间分段与蒙特卡洛
            </button>
            <button className={`pill-btn ${subTab === "experiments" ? "active" : ""}`} onClick={() => setSubTab("experiments")}>
              参数邻域与实验台账 ({research.experiments_history?.length ?? 0})
            </button>
          </div>

          {subTab === "overview" && (
            <>
              {!insufficient && hasExposure && <ExposureHistory research={research} />}
              {!!research.big_winners?.length && (
                <div className="card">
                  <div className="card-header">
                    <div className="card-title">大盈利交易的贡献</div>
                    <div className="card-subtitle">仅计算首仓，按基准货币汇总 · 各档累计，不能相加</div>
                  </div>
                  <div className="grid-3">
                    {research.big_winners.map(row => <div key={row.threshold} className="info-box">
                      <strong>≥ {row.threshold}R　{row.count} / {row.sample} 笔</strong>
                      <div>占首仓盈利总额 {row.profit_share_pct == null ? "—" : row.profit_share_pct + "%"}</div>
                    </div>)}
                  </div>
                </div>
              )}
              {!insufficient && research.global_equity_curve.length > 0 && (
                <div className="card">
                  <div className="card-header">
                    <div className="card-title">跨市场组合净值曲线（人民币口径）</div>
                  </div>
                  <EquityChart data={research.global_equity_curve} />
                </div>
              )}

              <div className="grid-2">
                <div className="card">
                  <div className="card-header">
                    <div className="card-title">分市场收益归因与成交分腿</div>
                  </div>
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>市场</th>
                          <th className="num">累计收益</th>
                          <th className="num">最大回撤</th>
                          <th className="num">Sharpe</th>
                          <th className="num">持仓峰值 / 上限</th>
                          <th className="num">成交数</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(research.market_summaries || []).map((m: any) => (
                          <tr key={m.market || m.scope}>
                            <td><strong>{MARKET_LABELS[(m.market || m.scope) as keyof typeof MARKET_LABELS] || m.market || m.scope}</strong></td>
                            <td className={`num ${Number(m.total_return_pct) >= 0 ? "pos" : "neg"}`}>{fmtPct(Number(m.total_return_pct))}</td>
                            <td className="num neg">{Number(m.max_drawdown_pct || 0).toFixed(2)}%</td>
                            <td className="num">{fmtNum(Number(m.sharpe_ratio))}</td>
                            <td className={`num ${m.peak_open_symbols > m.max_open_positions ? "neg" : ""}`}>{m.peak_open_symbols ?? "—"} / {m.max_open_positions ?? "—"}</td>
                            <td className="num">{m.trade_count ?? 0}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>

                <div className="card">
                  <div className="card-header">
                    <div className="card-title">固定基线 vs 消融候选对照</div>
                  </div>
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>对照方案</th>
                          <th className="num">收益</th>
                          <th className="num">回撤</th>
                          <th className="num">Sharpe</th>
                          <th className="num">成交</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(research.variant_comparison || []).map((v: any, idx: number) => (
                          <tr key={idx}>
                            <td><strong>{v.variant || v.name}</strong></td>
                            <td className={`num ${Number(v.total_return_pct ?? v.return_pct) >= 0 ? "pos" : "neg"}`}>
                              {fmtPct(Number(v.total_return_pct ?? v.return_pct))}
                            </td>
                            <td className="num neg">{Number(v.max_drawdown_pct ?? v.max_dd_pct ?? 0).toFixed(2)}%</td>
                            <td className="num">{fmtNum(Number(v.sharpe ?? v.sharpe_ratio))}</td>
                            <td className="num">{v.trades ?? v.trade_count ?? "—"}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              </div>
            </>
          )}

          {subTab === "stress" && (
            <div className="grid-2">
              <div className="card">
                <div className="card-header"><div className="card-title">交易成本与滑点压力测试</div></div>
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>情景</th>
                        <th className="num">收益</th>
                        <th className="num">最大回撤</th>
                        <th className="num">Sharpe</th>
                        <th className="num">摩擦磨损</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(research.stress_tests || []).map((s) => (
                        <tr key={s.scenario}>
                          <td><strong>{s.scenario}</strong> ({s.multiplier}x)</td>
                          <td className={`num ${s.return_pct >= 0 ? "pos" : "neg"}`}>{fmtPct(s.return_pct)}</td>
                          <td className="num neg">{s.max_dd_pct.toFixed(2)}%</td>
                          <td className="num">{fmtNum(s.sharpe)}</td>
                          <td className="num">{s.wear_pct.toFixed(2)}%</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>

              <div className="card">
                <div className="card-header"><div className="card-title">路径依赖蒙特卡洛与通过核对清单</div></div>
                {research.monte_carlo && (
                  <div className="info-box" style={{ marginBottom: 10 }}>
                    <div className="metric-row"><span>模拟次数 / 样本笔数</span><span className="mono">{research.monte_carlo.iterations} / {research.monte_carlo.sample_trades}</span></div>
                    <div className="metric-row"><span>收益中位数 (P05 ~ P95)</span><span className="mono">{fmtPct(research.monte_carlo.median_return_pct)} ({fmtPct(research.monte_carlo.p05_return_pct)} ~ {fmtPct(research.monte_carlo.p95_return_pct)})</span></div>
                    <div className="metric-row"><span>95% / 99% 极端回撤</span><span className="mono neg">{research.monte_carlo.p95_worst_dd_pct.toFixed(2)}% / {research.monte_carlo.p99_worst_dd_pct.toFixed(2)}%</span></div>
                    <div className="metric-row"><span>正收益概率</span><strong className="mono pos">{research.monte_carlo.prob_profitable_pct.toFixed(1)}%</strong></div>
                  </div>
                )}
                {(research.pass_checklist || []).map((c, i) => (
                  <div key={i} className="metric-row">
                    <span>{c.criterion}</span>
                    <span className={`badge ${c.passed ? "badge-ok" : "badge-danger"}`}>{c.passed ? "通过" : "未通过"}</span>
                  </div>
                ))}
              </div>
            </div>
          )}

          {subTab === "experiments" && (
            <div className="grid-2">
              <div className="card">
                <div className="card-header"><div className="card-title">参数高原稳定性扫描</div></div>
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>参数</th>
                        <th className="num">取值</th>
                        <th className="num">收益</th>
                        <th className="num">回撤</th>
                        <th className="num">Sharpe</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(research.parameter_plateau || []).map((p, i) => (
                        <tr key={i} className={p.is_default ? "row-selected" : ""}>
                          <td>{p.parameter} {p.is_default && <span className="badge badge-accent">默认</span>}</td>
                          <td className="num">{p.value}</td>
                          <td className={`num ${p.return_pct >= 0 ? "pos" : "neg"}`}>{fmtPct(p.return_pct)}</td>
                          <td className="num neg">{p.max_dd_pct.toFixed(2)}%</td>
                          <td className="num">{fmtNum(p.sharpe)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>

              <div className="card">
                <div className="card-header"><div className="card-title">历史实验台账</div></div>
                {(research.experiments_history || []).length === 0 ? (
                  <div className="empty-state">暂无历史实验台账。</div>
                ) : (
                  <div className="table-wrap">
                    <table>
                      <thead>
                        <tr>
                          <th>时间 / 版本</th>
                          <th>区间与行情批次</th>
                          <th className="num">收益</th>
                          <th className="num">回撤</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(research.experiments_history || []).slice(0, 15).map((e: any, i: number) => (
                          <tr key={i}>
                            <td style={{ fontSize: 11.5 }}>{e.rule_version || "—"}<div className="muted">{e.timestamp_utc || e.recorded_at || e.timestamp || ""}</div></td>
                            <td className="mono" style={{ fontSize: 11 }}>{e.window || [e.start, e.end].filter(Boolean).join(" ~ ")}
                            {e.replay && <div><a href={`/api/research/replay.zip?run_id=${e.run_id}`}>{e.venue} · {e.data_hash?.slice(0,12)} · 下载复现包</a></div>}</td>
                            <td className="num">{fmtPct(Number(e.total_return_pct ?? e.return_pct ?? 0))}</td>
                            <td className="num neg">{Number(e.max_drawdown_pct ?? e.max_dd_pct ?? 0).toFixed(2)}%</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}
