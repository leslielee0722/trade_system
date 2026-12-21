import { useEffect, useState } from "react";
import { Newspaper, RefreshCw, ShieldAlert } from "lucide-react";
import {
  api,
  type ChartPayload,
  type DashboardPayload,
  type EntrySignal,
  type Market,
  type PolicyIntelPayload,
} from "../api";
import { KlineChart } from "../components/KlineChart";
import type { OrderDrawerSeed } from "../components/OrderDrawer";
import { fmtPrice, fmtRRDisplay, fmtTimeShort, MARKET_LABELS, MARKET_TF_LABELS } from "../utils/format";

interface Props {
  data: DashboardPayload;
  focusSymbol: { market: Market; symbol: string } | null;
  onOpenOrder: (seed: OrderDrawerSeed) => void;
  onRunScan: () => void;
  scanning: boolean;
}

export function SignalsChartsPage({ data, focusSymbol, onOpenOrder, onRunScan, scanning }: Props) {
  const [marketFilter, setMarketFilter] = useState<"ALL" | Market>("ALL");
  const [showBlocked, setShowBlocked] = useState(true);
  const [selected, setSelected] = useState<{ market: Market; symbol: string }>({
    market: focusSymbol?.market || "BTC",
    symbol: focusSymbol?.symbol || "BTC/USDT",
  });
  const [selectedSignal, setSelectedSignal] = useState<EntrySignal | null>(null);
  const [chart, setChart] = useState<ChartPayload | null>(null);
  const [chartLoading, setChartLoading] = useState(false);
  const [chartErr, setChartErr] = useState("");
  const [showMA, setShowMA] = useState(true);
  const [showMarkers, setShowMarkers] = useState(true);
  const [universe, setUniverse] = useState<Record<string, { symbols: string[] }>>({});
  const [aShareQuery, setAShareQuery] = useState("");
  const [aShareMatches, setAShareMatches] = useState<{ symbol: string; name: string; float_mktcap_yi: number }[]>([]);
  const [aShareSyncing, setAShareSyncing] = useState(false);
  const [aShareSyncMsg, setAShareSyncMsg] = useState("");
  const [policyIntel, setPolicyIntel] = useState<PolicyIntelPayload | null>(null);
  const [policyOpen, setPolicyOpen] = useState(false);
  const [policyLoading, setPolicyLoading] = useState(false);

  useEffect(() => {
    if (focusSymbol) {
      setSelected(focusSymbol);
      setSelectedSignal(null);
    }
  }, [focusSymbol]);

  useEffect(() => {
    api.getUniverse().then((u) => setUniverse(u)).catch(() => {});
  }, []);

  useEffect(() => {
    const term = aShareQuery.trim();
    if (selected.market !== "A_SHARE" || !term) {
      setAShareMatches([]);
      return;
    }
    let active = true;
    const t = window.setTimeout(() => {
      api
        .getAShareUniverse(term, 15)
        .then((res) => {
          if (active) setAShareMatches(res.items || []);
        })
        .catch(() => {
          if (active) setAShareMatches([]);
        });
    }, 200);
    return () => {
      active = false;
      window.clearTimeout(t);
    };
  }, [selected.market, aShareQuery]);

  const handleSyncAShare = async () => {
    setAShareSyncing(true);
    setAShareSyncMsg("");
    try {
      const res = await api.syncAShareUniverse(false);
      setAShareSyncMsg(
        res.status === "ALREADY_RUNNING"
          ? `后台同步进行中：${res.synced_count}/${res.eligible_count}`
          : "已启动全市场 A 股后台增量/拉取任务（不阻塞看盘）"
      );
    } catch (e: any) {
      setAShareSyncMsg(e?.message || "启动同步失败");
    } finally {
      setAShareSyncing(false);
    }
  };

  useEffect(() => {
    let active = true;
    setChartLoading(true);
    setChartErr("");
    api
      .getChart(selected.market, selected.symbol, 360)
      .then((res) => {
        if (active) setChart(res);
      })
      .catch((e: any) => {
        if (active) {
          setChart(null);
          setChartErr(e?.message || "暂无本地行情数据，请先拉取行情");
        }
      })
      .finally(() => {
        if (active) setChartLoading(false);
      });
    return () => {
      active = false;
    };
  }, [selected.market, selected.symbol]);

  const loadPolicy = async (refresh = false) => {
    setPolicyLoading(true);
    try {
      const p = refresh ? await api.refreshPolicyIntel(undefined, false) : await api.getPolicyIntel(false);
      setPolicyIntel(p);
    } finally {
      setPolicyLoading(false);
    }
  };

  useEffect(() => {
    if (policyOpen && !policyIntel) {
      void loadPolicy(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [policyOpen]);

  const perm = data.execution_permission;
  const fw = data.framework_config;
  const filteredSignals = (data.entry_signals || []).filter((s) => {
    if (marketFilter !== "ALL" && s.market !== marketFilter) return false;
    if (!showBlocked && !s.approved) return false;
    return true;
  });

  const handleSelectSignal = (sig: EntrySignal) => {
    setSelectedSignal(sig);
    setSelected({ market: sig.market, symbol: sig.symbol });
  };

  const openOrderFor = (sig: EntrySignal) => {
    onOpenOrder({
      channel: sig.market === "A_SHARE" ? "LOCAL" : "OKX",
      market: sig.market,
      symbol: sig.symbol,
      direction: sig.direction,
      entryPrice: sig.entry_price,
      stopPrice: sig.stop_price,
      suggestedBaseQty: sig.suggested_qty,
      leverage: sig.suggested_leverage,
      strategyName: sig.strategy,
      signal: sig,
    });
  };

  const symbolsInMarket = Array.from(
    new Set([...(universe[selected.market]?.symbols || []), selected.symbol])
  );
  const aUni = data.a_share_universe;
  const aStats = data.a_share_scan_stats;
  const aBenchState = aStats?.benchmark_direction_state || data.regimes?.A_SHARE?.direction_state;
  const aGateEnabled = aStats?.benchmark_gate_enabled ?? fw?.enable_a_share_benchmark_gate ?? true;
  const aGateOpen = aStats?.benchmark_gate_open ?? (aBenchState === "LONG_ONLY");

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      {/* Full A-Share Screener Status Strip */}
      {aUni?.enabled && (
        <div className="card" style={{ padding: "10px 14px", display: "flex", justifyContent: "space-between", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", fontSize: 12.5 }}>
            <span className={`badge ${aUni.running ? "badge-warn" : aUni.synced_count > 0 ? "badge-ok" : "badge-neutral"}`}>
              {aUni.running ? `A股同步中 (${aUni.phase})` : "A股全市场海选池"}
            </span>
            {aGateEnabled && aBenchState && (
              <span className={`badge ${aGateOpen ? "badge-ok" : "badge-warn"}`}>
                {aGateOpen ? "沪深300闸门: 多头放行" : `沪深300闸门: 空仓拦截 (${aBenchState})`}
              </span>
            )}
            {(aStats?.strength_ranking_enabled ?? fw?.enable_a_share_strength_ranking) && (
              <span className="badge badge-neutral">S7 强度主排 (RS60+大资金)</span>
            )}
            <span className="mono">
              合格活跃股 <strong>{aUni.eligible_count.toLocaleString()}</strong> / {aUni.total_raw.toLocaleString()} 只 · 本地已就绪{" "}
              <strong>{aUni.synced_count.toLocaleString()}</strong> 只
            </span>
            <span className="muted">
              （已剔除 ST/退市/北交所/流通市值&lt;{aUni.rules?.min_float_mktcap_yi ?? 30}亿/成交&lt;{aUni.rules?.min_daily_amount_wan ?? 5000}万 · 盘后 15:18 自动增量）
            </span>
            {aShareSyncMsg && <span className="badge badge-accent">{aShareSyncMsg}</span>}
          </div>
          <button className="btn btn-sm" onClick={handleSyncAShare} disabled={aShareSyncing || aUni.running}>
            <RefreshCw size={12} /> {aUni.running ? `同步中 ${aUni.backfill_done}/${aUni.backfill_total || aUni.eligible_count}` : "同步全市场 A 股"}
          </button>
        </div>
      )}

      {/* Split Pane: Left Signal List + Right Interactive Chart (Preserves selection & filter!) */}
      <div className="split-pane">
        {/* Left: Candidate & Blocked Signals */}
        <div className="card" style={{ display: "flex", flexDirection: "column", gap: 10 }}>
          <div className="card-header" style={{ marginBottom: 4 }}>
            <div>
              <div className="card-title">近 3 根执行周期 K 线信号 ({filteredSignals.length})</div>
              <div className="card-subtitle">
                A股 {fw?.execution_timeframes?.A_SHARE || "1D"} · 美股 {fw?.execution_timeframes?.US_STOCK || "1D"} · BTC {fw?.execution_timeframes?.BTC || "1D"} 收盘确认
              </div>
            </div>
            <button className="btn btn-sm" onClick={onRunScan} disabled={scanning}>
              <RefreshCw size={12} /> {scanning ? "扫描中..." : "重新扫描"}
            </button>
          </div>

          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            <div className="pill-group">
              {(["ALL", "BTC", "US_STOCK", "A_SHARE"] as const).map((m) => (
                <button
                  key={m}
                  className={`pill-btn ${marketFilter === m ? "active" : ""}`}
                  onClick={() => setMarketFilter(m)}
                >
                  {m === "ALL" ? "全部" : MARKET_LABELS[m]}
                </button>
              ))}
            </div>
            <label style={{ display: "inline-flex", alignItems: "center", gap: 5, fontSize: 11.5, color: "var(--text-2)", cursor: "pointer" }}>
              <input
                type="checkbox"
                checked={showBlocked}
                onChange={(e) => setShowBlocked(e.target.checked)}
              />
              包含被拦截/复盘信号
            </label>
          </div>

          {!data.has_scan ? (
            <div className="empty-state">
              尚未运行扫描。点击右上角「重新扫描」后展示候选信号与拦截明细。
            </div>
          ) : filteredSignals.length === 0 ? (
            <div className="empty-state">
              正常扫描完成：当前筛选条件下近 3 根执行周期 K 线无触发信号。
            </div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 8, maxHeight: 620, overflowY: "auto", paddingRight: 2 }}>
              {filteredSignals.map((sig) => {
                const isActive = selected.market === sig.market && selected.symbol === sig.symbol;
                const accountBlocked = sig.market !== "A_SHARE" && !perm?.okx_execution_allowed;
                return (
                  <div
                    key={`${sig.market}-${sig.symbol}-${sig.signal_date}-${sig.direction}`}
                    className="mobile-card"
                    style={{
                      cursor: "pointer",
                      borderColor: isActive ? "var(--accent)" : undefined,
                      background: isActive ? "rgba(56, 189, 248, 0.08)" : undefined,
                    }}
                    onClick={() => handleSelectSignal(sig)}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 6 }}>
                      <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                        <strong>{sig.symbol}</strong>
                        {sig.symbol_name && <span className="muted" style={{ fontSize: 12 }}>{sig.symbol_name}</span>}
                        <span className={`badge ${sig.direction === "LONG" ? "badge-long" : "badge-short"}`}>{sig.direction}</span>
                        <span className="badge badge-neutral">{sig.timeframe}</span>
                        <span className={`badge ${sig.conviction_tier === "HIGH" ? "badge-high" : sig.conviction_tier === "LOW" ? "badge-low" : "badge-medium"}`}>
                          {sig.conviction_tier}
                        </span>
                        {sig.market === "A_SHARE" && sig.strength_score != null && (
                          <span className="badge badge-accent mono" title="S7 主排序强度分 = 3.0*clip(RS60,-0.3,1.5) + 0.5*log10(成交额亿元)">
                            强度 {sig.strength_score.toFixed(2)}
                            {sig.rs60_pct != null ? ` · RS60 ${sig.rs60_pct >= 0 ? "+" : ""}${sig.rs60_pct.toFixed(1)}%` : ""}
                            {sig.turnover_yi != null ? ` · ${sig.turnover_yi.toFixed(1)}亿` : ""}
                          </span>
                        )}
                      </div>
                      <button
                        className="btn btn-primary btn-sm"
                        onClick={(e) => {
                          e.stopPropagation();
                          openOrderFor(sig);
                        }}
                        disabled={!sig.approved}
                      >
                        预览下单
                      </button>
                    </div>

                    {/* Explicitly separated: Trigger Reason / Scan Result / Execution Limit */}
                    <div style={{ fontSize: 11.5, display: "flex", flexDirection: "column", gap: 3 }}>
                      <div>
                        <span className="muted">触发原因：</span>
                        <span>{sig.reason}</span>
                      </div>
                      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                        <span className="muted">扫描结论：</span>
                        <span className={`badge ${sig.approved ? "badge-ok" : "badge-warn"}`}>
                          {sig.approved ? "规则通过" : `扫描拦截: ${sig.block_reason || "风控限制"}`}
                        </span>
                        <span className="muted">执行许可：</span>
                        <span className={`badge ${accountBlocked ? "badge-danger" : "badge-ok"}`}>
                          {sig.market === "A_SHARE"
                            ? perm?.local_ledger_allowed
                              ? "可记本地账本"
                              : "全局冻结中"
                            : accountBlocked
                            ? "账户限制增仓"
                            : "允许委托"}
                        </span>
                      </div>
                      <div className="mono" style={{ color: "var(--text-2)" }}>
                        参考 {fmtPrice(sig.entry_price)} · 止损 {fmtPrice(sig.stop_price)} · {fmtRRDisplay(sig, fw?.exit_mode, fw?.pullback_ma_period)}
                      </div>
                      <div style={{ fontSize: 11, color: "var(--text-2)" }}>
                        收盘时刻　{sig.confirmed_at || sig.signal_date} · {MARKET_TF_LABELS[sig.market]} · 策略版本 {sig.strategy_version || fw?.rule_version}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* Right: Interactive K-Line & Overlay Chart */}
        <div className="card">
          <div className="card-header">
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <select
                value={selected.market}
                onChange={(e) => {
                  const m = e.target.value as Market;
                  const firstSym = universe[m]?.symbols?.[0] || (m === "BTC" ? "BTC/USDT" : m === "US_STOCK" ? "NVDA" : "510300.SH");
                  setSelected({ market: m, symbol: firstSym });
                  setSelectedSignal(null);
                }}
                style={{ background: "var(--bg-0)", color: "var(--text-0)", border: "1px solid var(--border)", borderRadius: 6, padding: "5px 8px", fontSize: 12.5 }}
              >
                <option value="BTC">{MARKET_LABELS.BTC}</option>
                <option value="US_STOCK">{MARKET_LABELS.US_STOCK}</option>
                <option value="A_SHARE">{MARKET_LABELS.A_SHARE}</option>
              </select>
              <select
                value={selected.symbol}
                onChange={(e) => {
                  setSelected({ market: selected.market, symbol: e.target.value });
                  setSelectedSignal(null);
                }}
                style={{ background: "var(--bg-0)", color: "var(--text-0)", border: "1px solid var(--border)", borderRadius: 6, padding: "5px 8px", fontSize: 12.5 }}
              >
                {symbolsInMarket.map((sym) => (
                  <option key={sym} value={sym}>{sym}</option>
                ))}
              </select>
              {selected.market === "A_SHARE" && aUni?.enabled && (
                <div style={{ position: "relative" }}>
                  <input
                    type="text"
                    placeholder="搜全市场代码/简称..."
                    value={aShareQuery}
                    onChange={(e) => setAShareQuery(e.target.value)}
                    style={{ background: "var(--bg-0)", color: "var(--text-0)", border: "1px solid var(--border)", borderRadius: 6, padding: "5px 8px", fontSize: 12.5, width: 155 }}
                  />
                  {aShareMatches.length > 0 && (
                    <div style={{ position: "absolute", top: "100%", left: 0, right: 0, zIndex: 30, background: "var(--bg-1)", border: "1px solid var(--border)", borderRadius: 6, marginTop: 4, maxHeight: 220, overflowY: "auto", minWidth: 210 }}>
                      {aShareMatches.map((item) => (
                        <button
                          key={item.symbol}
                          className="btn btn-sm"
                          style={{ width: "100%", justifyContent: "space-between", border: "none", borderRadius: 0 }}
                          onClick={() => {
                            setSelected({ market: "A_SHARE", symbol: item.symbol });
                            setSelectedSignal(null);
                            setAShareQuery("");
                            setAShareMatches([]);
                          }}
                        >
                          <span className="mono">{item.symbol}</span>
                          <span className="muted">{item.name}</span>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              )}
              {chart && (
                <>
                  <span className="badge badge-accent">{chart.timeframe} · {chart.timezone || "本地"}</span>
                  <span className={`badge ${chart.direction_state === "LONG_ONLY" ? "badge-bull" : chart.direction_state === "SHORT_ONLY" ? "badge-bear" : "badge-chop"}`}>
                    日线方向 {chart.direction_state}
                  </span>
                </>
              )}
            </div>
            <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
              <label style={{ fontSize: 11.5, color: "var(--text-2)", display: "inline-flex", gap: 4, alignItems: "center" }}>
                <input type="checkbox" checked={showMA} onChange={(e) => setShowMA(e.target.checked)} /> MA{fw?.pullback_ma_period ?? 30}/MA{fw?.direction_ma_period ?? 60}
              </label>
              <label style={{ fontSize: 11.5, color: "var(--text-2)", display: "inline-flex", gap: 4, alignItems: "center" }}>
                <input type="checkbox" checked={showMarkers} onChange={(e) => setShowMarkers(e.target.checked)} /> 历史回测信号标
              </label>
              <button
                className="btn btn-primary btn-sm"
                disabled={!!selectedSignal && !selectedSignal.approved}
                onClick={() =>
                  onOpenOrder({
                    channel: selected.market === "A_SHARE" ? "LOCAL" : "OKX",
                    market: selected.market,
                    symbol: selected.symbol,
                    direction: selectedSignal?.direction || "LONG",
                    entryPrice: selectedSignal?.entry_price || chart?.candles?.[chart.candles.length - 1]?.close,
                    stopPrice: selectedSignal?.stop_price,
                    suggestedBaseQty: selectedSignal?.suggested_qty,
                    leverage: selectedSignal?.suggested_leverage || (selected.market === "A_SHARE" ? 1 : 2),
                    strategyName: selectedSignal?.strategy || "chart_review",
                    signal: selectedSignal || undefined,
                  })
                }
              >
                打开下单抽屉
              </button>
            </div>
          </div>

          <div className="info-box" style={{ marginBottom: 10, display: "flex", justifyContent: "space-between", flexWrap: "wrap", gap: 8 }}>
            <span>
              <strong>图例区分：</strong>实线 = 已确认持仓均价 / 生效保护止损；虚线 = 计划参考价 / 计划止损 / 计划目标；箭头 = 历史策略回测标记（非真实成交）。
            </span>
            {chart && (
              <span className="mono" style={{ fontSize: 11.5 }}>
                最新 K 线：{chart.last_bar_time || "—"}（共 {chart.bar_count ?? chart.candles.length} 根）
              </span>
            )}
          </div>

          {chartLoading ? (
            <div className="empty-state">正在加载 {selected.symbol} K 线与指标...</div>
          ) : chartErr ? (
            <div className="warn-box">
              <ShieldAlert size={14} style={{ verticalAlign: "middle", marginRight: 6 }} />
              无行情或加载失败：{chartErr}
            </div>
          ) : chart ? (
            <KlineChart data={chart} showMA={showMA} showMarkers={showMarkers} />
          ) : null}

          {selectedSignal && (
            <div className="card" style={{ marginTop: 12, padding: 12, background: "var(--bg-0)" }}>
              <div className="kpi-label">
                <span>当前选中信号复查：{selectedSignal.symbol} ({selectedSignal.direction})</span>
                <span className="mono">{selectedSignal.signal_date}</span>
              </div>
              <div className="metric-row">
                <span>策略触发依据</span>
                <span>{selectedSignal.reason}</span>
              </div>
              <div className="metric-row">
                <span>反面证据 · 仅供复核</span>
                <span>{selectedSignal.breakout_atr != null && <>突破 {selectedSignal.breakout_atr} ATR · </>}
                  {selectedSignal.counterpoints?.join(" · ") || "暂无已记录的警示"}</span>
              </div>
              <div className="metric-row">
                <span>离场与失效条件</span>
                <span>
                  {fmtRRDisplay(selectedSignal, fw?.exit_mode, fw?.pullback_ma_period)} · 保护止损 {fmtPrice(selectedSignal.stop_price)} · 日线 MA{fw?.direction_ma_period ?? 60} 反向或收盘破 MA{fw?.pullback_ma_period ?? 30} 离场
                </span>
              </div>
              <div className="metric-row">
                <span>风险预算与建议仓位</span>
                <span className="mono">
                  单笔风险 {selectedSignal.risk_budget_pct ?? "—"}%（系数 {selectedSignal.risk_multiplier ?? 1}x）· 建议资产量 {selectedSignal.suggested_qty}
                </span>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Collapsible Policy Intelligence (Clearly Marked Reference-Only, Separated from Order Execution) */}
      <div className="card">
        <div className="card-header" style={{ marginBottom: policyOpen ? 12 : 0 }}>
          <div className="card-title">
            <Newspaper size={15} /> 宏观与政策情报
            <span className="badge badge-neutral">参考情报 · 不直接触发自动下单</span>
          </div>
          <div style={{ display: "flex", gap: 8 }}>
            {policyOpen && (
              <button className="btn btn-sm" onClick={() => void loadPolicy(true)} disabled={policyLoading}>
                <RefreshCw size={12} /> {policyLoading ? "检索中..." : "刷新情报"}
              </button>
            )}
            <button className="btn btn-sm" onClick={() => setPolicyOpen((v) => !v)}>
              {policyOpen ? "收起情报详情" : "展开查看政策情报"}
            </button>
          </div>
        </div>

        {policyOpen && (
          policyLoading && !policyIntel ? (
            <div className="empty-state">正在加载三市场政策情报...</div>
          ) : policyIntel ? (
            <div className="grid-3">
              {(["A_SHARE", "US_STOCK", "BTC"] as Market[]).map((m) => {
                const a = policyIntel.assessments?.[m];
                if (!a) return null;
                return (
                  <div key={m} className="mobile-card">
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                      <strong>{MARKET_LABELS[m]}</strong>
                      <span className={`badge ${a.polarity === "POSITIVE" ? "badge-ok" : a.polarity === "NEGATIVE" ? "badge-danger" : "badge-neutral"}`}>
                        {a.polarity_zh} ({a.score.toFixed(2)})
                      </span>
                    </div>
                    <div className="kpi-sub">{a.summary_reason}</div>
                    <div style={{ fontSize: 11, color: "var(--text-2)" }}>
                      抓取时间：{fmtTimeShort(a.fetched_at)} · 来源：{(a.sources_used || []).join(" / ") || "公开财经源"}
                    </div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 4 }}>
                      {(a.items || []).slice(0, 4).map((item) => (
                        <div key={item.item_id} style={{ borderTop: "1px dashed var(--border)", paddingTop: 6, fontSize: 11.5 }}>
                          <a href={item.url} target="_blank" rel="noreferrer" style={{ color: "var(--accent)", textDecoration: "none" }}>
                            {item.title}
                          </a>
                          <div className="muted" style={{ fontSize: 10.5 }}>
                            {item.source} · {item.published_at || "—"} · {item.polarity}
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                );
              })}
            </div>
          ) : (
            <div className="empty-state">暂无缓存情报，点击「刷新情报」检索。</div>
          )
        )}
      </div>
    </div>
  );
}
