import { MarketCapacity } from "../components/RiskMetrics";
import { WatchPool } from "../components/Discipline";
import { AlertTriangle, ArrowRight, CheckCircle2, Eye, Play, ShieldAlert, TrendingUp } from "lucide-react";
import type { DashboardPayload, EntrySignal, Market } from "../api";
import type { OrderDrawerSeed } from "../components/OrderDrawer";
import {
  DD_TIER_META,
  FLATTEN_STATUS_META,
  fmtNum,
  fmtPct,
  fmtPrice,
  fmtRRDisplay,
  fmtTimeShort,
  MARKET_LABELS,
  RECONCILE_STATUS_META,
} from "../utils/format";

export type PrimaryPage = "workbench" | "signals" | "positions" | "risk" | "research" | "settings";

interface Props {
  data: DashboardPayload;
  onNavigate: (page: PrimaryPage, focusSymbol?: { market: Market; symbol: string }) => void;
  onOpenOrder: (seed: OrderDrawerSeed) => void;
  onRunScan: () => void;
  scanning: boolean;
}

export function WorkbenchPage({ data, onNavigate, onOpenOrder, onRunScan, scanning }: Props) {
  const perm = data.execution_permission;
  const pr = data.portfolio_risk;
  const fw = data.framework_config;
  const okxStatus = data.global.okx_status || (data.global.okx_demo_connected ? "CONNECTED_DEMO" : "DISCONNECTED");
  const isDemo = data.okx_config?.simulated ?? true;
  const recStatus = perm?.reconcile_status || data.last_reconcile?.status || "NEVER_RUN";
  const recMeta = RECONCILE_STATUS_META[recStatus] || RECONCILE_STATUS_META.NEVER_RUN;
  const ddTier = pr?.dd_tier || "NORMAL";
  const ddMeta = DD_TIER_META[ddTier] || DD_TIER_META.NORMAL;

  // Risk budget math: current_open_risk_pct ALREADY includes pending OMS orders (avoid double-counting!)
  const hasRisk = pr?.current_open_risk_pct != null;
  const committedPct = pr?.current_open_risk_pct ?? 0;
  const reservedTotalPct = pr?.reserved_total_risk_pct ?? committedPct;
  const scanNewReservedPct = Math.max(0, reservedTotalPct - committedPct);
  const maxBaseCapPct = pr?.max_portfolio_risk_pct ?? (fw ? fw.max_portfolio_risk_pct * 100 : 8.0);
  const availablePct = pr?.available_risk_pct ?? Math.max(0, maxBaseCapPct - reservedTotalPct);


  // Determine the single highest-priority exception & CTA
  let primaryCta: { label: string; target: PrimaryPage; urgent: boolean; detail: string } | null = null;
  if (data.last_flatten?.status === "FLATTEN_FAILED") {
    primaryCta = {
      label: "复查全平结果",
      target: "risk",
      urgent: true,
      detail: data.last_flatten.message,
    };
  } else if (data.safe_mode?.safe_mode) {
    primaryCta = {
      label: "核对版本并解除安全模式",
      target: "risk",
      urgent: true,
      detail: data.safe_mode.reason || "检测到策略或配置版本变更，已暂停自动化",
    };
  } else if (data.kill_switch?.active) {
    primaryCta = {
      label: "查看急停状态与解除条件",
      target: "risk",
      urgent: true,
      detail: `当前模式 ${data.kill_switch.mode || "BLOCK_NEW_ORDERS"}：${data.kill_switch.reason || "已禁止新开仓"}`,
    };
  } else if (recStatus === "MISMATCH" || recStatus === "UNKNOWN" || recStatus === "STALE") {
    primaryCta = {
      label: "前往处理对账与保护缺口",
      target: "risk",
      urgent: recStatus !== "STALE",
      detail: data.last_reconcile?.summary || recMeta.description,
    };
  } else if ((perm?.pending_oms_count ?? 0) > 0) {
    primaryCta = {
      label: `核查 ${perm?.pending_oms_count} 笔待确认委托`,
      target: "positions",
      urgent: true,
      detail: "存在未确认回报的委托，同标的已锁定防重发",
    };
  } else if (!data.has_scan) {
    primaryCta = {
      label: "执行行情扫描",
      target: "signals",
      urgent: false,
      detail: "当前仅加载了只读状态快照，尚未运行本轮行情与策略扫描",
    };
  }

  // Priority positions needing attention first (flags, stop adjustments, discrepancies)
  const discrepancySymbols = new Set((data.last_reconcile?.discrepancies || []).map((d) => d.symbol));
  const sortedPositions = [...(data.position_monitors || [])].sort((a, b) => {
    const score = (p: typeof a) => {
      let s = 0;
      if (discrepancySymbols.has(p.symbol) || discrepancySymbols.has(`${p.symbol.split("/")[0]}-USDT-SWAP`)) s += 100;
      if ((p.status_flags || []).length > 0) s += 40;
      if (p.unrealized_r >= 1 && !p.breakeven_activated) s += 20;
      return s;
    };
    return score(b) - score(a);
  });

  const approvedSignals = (data.entry_signals || []).filter((s) => s.approved);
  const marketRows: Market[] = ["A_SHARE", "US_STOCK", "BTC"];

  const openSignalDrawer = (sig: EntrySignal) => {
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

  const ops = data.operations;
  const monitor = ops?.monitor;
  const stale = !monitor?.checked_at || Date.now() - Date.parse(monitor.checked_at) > 300000;
  const labels: Record<string, string> = {WAITING: "等待首次运行", UNKNOWN: "无法核实", DISABLED: "未启用", MATCHED: "核对一致", MISMATCH: "存在差异", RISK_BLOCK: "达到回撤上限", RUNNING: "扫描中", OK: "已完成", FAILED: "运行失败", DEGRADED: "行情不完整"};
  const localTime = (stamp?:string) => stamp ? new Date(stamp).toLocaleString("zh-CN", {hour12: false}) : "暂无记录";

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      {ops && monitor && <section className="card" aria-label="运行状态">
        <div className="grid-4">
          <div><div className="kpi-label">持仓与保护单</div>
            <strong className={stale || monitor.state !== "MATCHED" ? "neg" : "pos"}>{stale && monitor.checked_at ? "核对已超时" : labels[monitor.state] || monitor.state}</strong>
            <div className="kpi-sub">{localTime(monitor.checked_at)}</div></div>
          <div><div className="kpi-label">账户回撤</div>
            <strong>{monitor.drawdown_pct == null ? "待核实" : monitor.drawdown_pct.toFixed(2) + "%"}</strong>
            <div className="kpi-sub">按本账户已记录的权益峰值计算</div></div>
          <div><div className="kpi-label">行情扫描</div>
            <strong>{labels[ops.scan.state] || ops.scan.state} {ops.scan.gaps ? " · " + ops.scan.gaps + " 项缺口" : ""}</strong>
            <div className="kpi-sub">{localTime(ops.scan.completed_at)}</div></div>
          <div><div className="kpi-label">外部通知</div>
            <strong>{ops.notifications ? "已启用" : "关闭"}</strong>
            <div className="kpi-sub">{ops.notifications ? "送达需另行测试" : "请在看板查看预警"}</div></div>
        </div>
        {Boolean(data.data_gaps?.length) && <details style={{marginTop: 10}}><summary>最近扫描的行情缺口（前 20 项）</summary>
          {data.data_gaps?.slice(0,20).map((gap,i) => <div key={i} className="muted">{gap}</div>)}</details>}
      </section>}
      <div className={`card ${primaryCta?.urgent ? "card-danger" : primaryCta ? "card-warn" : ""}`}>
        <div className="card-header" style={{ marginBottom: 10 }}>
          <div>
            <div className="card-title">
              {primaryCta?.urgent ? <ShieldAlert size={16} className="neg" /> : <CheckCircle2 size={16} className="pos" />}
              当前管理账户：{data.okx_config?.configured ? (isDemo ? "OKX 官方模拟盘 (Demo)" : "OKX 实盘账户") : "仅本地跨市场账本"}
              {data.runtime_meta && (
                <span className="badge badge-neutral mono">
                  {data.runtime_meta.rule_version} · {data.runtime_meta.deployment_commit}
                </span>
              )}
            </div>
            <div className="card-subtitle" style={{ marginTop: 3 }}>
              {primaryCta
                ? primaryCta.detail
                : "请结合下方持仓保护核对时间、扫描结果和风险限额审阅信号。"}
            </div>
          </div>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
            {primaryCta && (
              <button
                className={`btn ${primaryCta.urgent ? "btn-danger-solid" : "btn-primary"}`}
                onClick={() => (primaryCta!.label === "执行行情扫描" ? onRunScan() : onNavigate(primaryCta!.target))}
                disabled={scanning}
              >
                {primaryCta.label} <ArrowRight size={14} />
              </button>
            )}
            <button className="btn" onClick={() => onNavigate("risk")}>
              查看风控与对账
            </button>
          </div>
        </div>

        {/* Strict 3-way split: Channel Connection vs Scan Result vs Execution Permission */}
        <div className="grid-3">
          <div className="info-box">
            <div className="kpi-label">
              <span>① 交易所通道连接</span>
              <span
                className={`badge ${
                  okxStatus.startsWith("CONNECTED")
                    ? "badge-ok"
                    : okxStatus === "SYNC_FAILED"
                    ? "badge-danger"
                    : "badge-neutral"
                }`}
              >
                {okxStatus === "CONNECTED_DEMO"
                  ? "模拟盘已连"
                  : okxStatus === "CONNECTED_LIVE"
                  ? "实盘已连"
                  : okxStatus === "SYNC_FAILED"
                  ? "同步失败"
                  : "未连接"}
              </span>
            </div>
            <div style={{ fontSize: 12 }}>
              {okxStatus === "SYNC_FAILED"
                ? `请求失败 · 最后有效：${fmtTimeShort(data.global.okx_last_valid_at)}`
                : okxStatus.startsWith("CONNECTED")
                ? `最近同步：${fmtTimeShort(data.global.okx_synced_at)}`
                : "未配置 OKX 密钥（A股及本地录单不受影响）"}
            </div>
          </div>

          <div className="info-box">
            <div className="kpi-label">
              <span>② 策略扫描结果</span>
              <span className={`badge ${data.has_scan ? "badge-accent" : "badge-neutral"}`}>
                {data.has_scan ? `${approvedSignals.length} 候选 / ${data.entry_signals.length} 总命中` : "尚未扫描"}
              </span>
            </div>
            <div style={{ fontSize: 12 }}>
              {data.has_scan ? `最近扫描：${data.scanned_at}` : "仅加载只读快照，点击顶部「刷新行情并扫描」获取最新信号"}
            </div>
          </div>

          <div className="info-box">
            <div className="kpi-label">
              <span>③ 账户级执行许可</span>
              <span className={`badge ${perm?.okx_execution_allowed ? "badge-ok" : "badge-danger"}`}>
                {perm?.okx_execution_allowed ? "允许向 OKX 增仓" : "限制 OKX 增仓"}
              </span>
            </div>
            <div style={{ fontSize: 12 }}>
              {perm?.okx_execution_allowed
                ? `对账通过 (${fmtTimeShort(perm.reconcile_checked_at)}) · 自动交易：${data.okx_auto?.enabled ? "开启" : "关闭"}`
                : perm?.blocking_reasons?.[0] || "存在阻断条件，可查看与预览但禁止增仓"}
            </div>
          </div>
        </div>
      </div>

      {/* 2. Equity, Drawdown & Risk Budget (Explicit Sources & Denominators, Zero Double-Counting) */}
      <div className="grid-3">
        {/* OKX Account Equity */}
        <div className="card">
          <div className="kpi-label">
            <span>OKX 账户权益（美股合约 + BTC 共用资金池，仅计一次）</span>
            <span className={`badge ${okxStatus.startsWith("CONNECTED") ? "badge-accent" : okxStatus === "SYNC_FAILED" ? "badge-danger" : "badge-neutral"}`}>
              {isDemo ? "模拟盘 USD" : "实盘 USD"}
            </span>
          </div>
          {okxStatus === "DISCONNECTED" ? (
            <>
              <div className="kpi-value muted">未连接</div>
              <div className="kpi-sub">未配置 OKX API 密钥；不同来源资金不与本地人民币账本简单相加。</div>
            </>
          ) : okxStatus === "SYNC_FAILED" ? (
            <>
              <div className="kpi-value neg">同步失败</div>
              <div className="kpi-sub">
                错误：{data.global.okx_demo_error || "网络或鉴权超时"}
                <br />
                最后有效时间：{fmtTimeShort(data.global.okx_last_valid_at)}
              </div>
            </>
          ) : (
            <>
              <div className="kpi-value mono">${fmtNum(data.global.okx_demo_total_eq_usd)}</div>
              <div className="kpi-sub">
                可用 <strong className="mono">${fmtNum(data.global.okx_demo_avail_usd)}</strong> · 占用保证金{" "}
                <strong className="mono">${fmtNum(data.global.okx_demo_margin_used_usd)}</strong> · 未实现盈亏{" "}
                <strong className={`mono ${(data.global.okx_demo_unrealized_pnl_usd ?? 0) >= 0 ? "pos" : "neg"}`}>
                  ${fmtNum(data.global.okx_demo_unrealized_pnl_usd)}
                </strong>
              </div>
            </>
          )}
        </div>

        {/* Cross-market Portfolio Drawdown & Tier */}
        <div className="card">
          <div className="kpi-label">
            <span>跨市场组合回撤与档位（本地账本 CNY 口径）</span>
            {hasRisk && <span className={`badge ${ddMeta.badgeClass}`}>{ddMeta.label}</span>}
          </div>
          <div className="kpi-value mono">
            {pr?.current_drawdown_pct != null ? `-${pr.current_drawdown_pct.toFixed(2)}%` : "待扫描"}
          </div>
          <div className="kpi-sub">
            历史峰值 (HWM)：<span className="mono">¥{fmtNum(pr?.global_high_water_mark, 0)}</span> · 当前仓位系数{" "}
            <strong className="mono">{pr?.dd_throttle_mult !== undefined ? `${pr.dd_throttle_mult.toFixed(2)}x` : "—"}</strong> · 停机线{" "}
            <span className="mono">-{pr?.drawdown_halt_pct ?? 25}%</span>
          </div>
        </div>

        {/* Risk Budget Breakdown (No Double-Counting) */}
        <div className="card">
          <div className="kpi-label">
            <span>名义风险预算（非可立即下单金额）</span>
            <span className="badge badge-neutral">账本估算</span>
          </div>
          {!hasRisk ? <div className="kpi-sub">请先运行扫描，核算持仓、待确认委托与候选占用。</div> : (
            <>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", marginBottom: 6 }}>
                <span className="kpi-value mono">{reservedTotalPct.toFixed(2)}%</span>
                <span className="card-subtitle mono">
                  基础上限 {maxBaseCapPct.toFixed(1)}%（A级可上浮至 {(maxBaseCapPct * 1.25).toFixed(1)}%）
                </span>
              </div>
              <div className="progress-track" style={{ marginBottom: 8 }}>
                <div style={{ width: `${Math.min(100, (committedPct / Math.max(maxBaseCapPct, 1)) * 100)}%`, background: "#38bdf8" }} />
                <div style={{ width: `${Math.min(100, (scanNewReservedPct / Math.max(maxBaseCapPct, 1)) * 100)}%`, background: "#f59e0b" }} />
              </div>
              <div className="kpi-sub">
                已承诺(含待确认委托) <strong className="mono">{committedPct.toFixed(2)}%</strong> · 扫描新增预留{" "}
                <strong className="mono">{scanNewReservedPct.toFixed(2)}%</strong> · 剩余{" "}
                <strong className="mono pos">{availablePct.toFixed(2)}%</strong>
              </div>
            </>
          )}
        </div>
      </div>

      <MarketCapacity slots={pr?.market_slots} />

      {/* 3. Priority Attention Positions + Latest Execution / Flatten Status */}
      <div className="grid-2">
        <div className="card">
          <div className="card-header">
            <div>
              <div className="card-title">持仓保护与优先处置 ({sortedPositions.length})</div>
              <div className="card-subtitle">优先置顶存在对账差异、保护缺口或需移止损的在途持仓</div>
            </div>
            <button className="btn btn-sm" onClick={() => onNavigate("positions")}>
              全部持仓与订单 <ArrowRight size={12} />
            </button>
          </div>
          {sortedPositions.length === 0 ? (
            <div className="empty-state">
              {okxStatus.startsWith("CONNECTED") && (data.global.okx_positions?.length ?? 0) > 0
                ? `本地账本 0 笔持仓，但 OKX 存在 ${data.global.okx_positions?.length} 笔仓位——请立即前往「持仓与订单」或「风控与对账」核查！`
                : "当前无本地在途持仓（空仓等待趋势机会）"}
            </div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {sortedPositions.slice(0, 5).map((p) => {
                const hasDiff = discrepancySymbols.has(p.symbol) || discrepancySymbols.has(`${p.symbol.split("/")[0]}-USDT-SWAP`);
                return (
                  <div
                    key={p.position_id}
                    className="mobile-card"
                    style={{ borderColor: hasDiff ? "rgba(239,68,68,0.5)" : undefined }}
                  >
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                      <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                        <strong>{p.symbol}</strong>
                        <span className={`badge ${p.direction === "LONG" ? "badge-long" : "badge-short"}`}>{p.direction}</span>
                        <span className="badge badge-neutral">{MARKET_LABELS[p.market]}</span>
                        {hasDiff && <span className="badge badge-danger">对账差异/缺保护</span>}
                        {p.status_flags.map((f) => (
                          <span key={f} className="badge badge-warn">{f}</span>
                        ))}
                      </div>
                      <span className={`mono ${p.unrealized_r >= 0 ? "pos" : "neg"}`} style={{ fontWeight: 700 }}>
                        {p.unrealized_r >= 0 ? "+" : ""}{p.unrealized_r.toFixed(2)}R
                      </span>
                    </div>
                    <div style={{ display: "flex", justifyContent: "space-between", fontSize: 12, color: "var(--text-2)" }}>
                      <span>本地均价 {fmtPrice(p.avg_entry_price)} · 止损 {fmtPrice(p.current_stop_price)}</span>
                      <span>数量 {p.quantity} · 已加 {p.adds_count} 次</span>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* Today's Candidate Signals */}
        <div className="card">
          <div className="card-header">
            <div>
              <div className="card-title">今日待审候选信号 ({approvedSignals.length})</div>
              <div className="card-subtitle">按评分从高到低预留，同分按市场与标的代码排序。下单前仍需复核账户许可。</div>
            </div>
            <button className="btn btn-sm" onClick={() => onNavigate("signals")}>
              全部信号与 K 线 <ArrowRight size={12} />
            </button>
          </div>
          {!data.has_scan ? (
            <div className="empty-state">
              尚未运行扫描。
              <div style={{ marginTop: 8 }}>
                <button className="btn btn-primary btn-sm" onClick={onRunScan} disabled={scanning}>
                  <Play size={12} /> 立即扫描行情
                </button>
              </div>
            </div>
          ) : approvedSignals.length === 0 ? (
            <div className="empty-state">本轮扫描正常完成，近 3 根执行周期 K 线无新入场信号。</div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {approvedSignals.slice(0, 5).map((sig) => {
                const blockedByAccount = sig.market !== "A_SHARE" && !perm?.okx_execution_allowed;
                return (
                  <div key={`${sig.market}-${sig.symbol}-${sig.signal_date}`} className="mobile-card">
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                      <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                        <strong>{sig.symbol}</strong>
                        {sig.symbol_name && <span className="muted" style={{ fontSize: 12 }}>{sig.symbol_name}</span>}
                        <span className={`badge ${sig.direction === "LONG" ? "badge-long" : "badge-short"}`}>{sig.direction}</span>
                        <span className={`badge ${sig.conviction_tier === "HIGH" ? "badge-high" : "badge-medium"}`}>
                          {sig.conviction_tier === "HIGH" ? "A级重仓" : "B级标准"}
                        </span>
                        {blockedByAccount && <span className="badge badge-danger">账户限制增仓</span>}
                      </div>
                      <div style={{ display: "flex", gap: 6 }}>
                        <button
                          className="btn btn-sm"
                          onClick={() => onNavigate("signals", { market: sig.market, symbol: sig.symbol })}
                        >
                          <Eye size={12} /> 看图
                        </button>
                        <button className="btn btn-primary btn-sm" onClick={() => openSignalDrawer(sig)}>
                          预览下单
                        </button>
                      </div>
                    </div>
                    <div style={{ fontSize: 12, color: "var(--text-2)" }}>
                      参考 {fmtPrice(sig.entry_price)} · 止损 {fmtPrice(sig.stop_price)} · {fmtRRDisplay(sig, fw?.exit_mode, fw?.pullback_ma_period)} · {sig.signal_date}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>

      <WatchPool data={data} inspect={item => onNavigate("signals", item)} />

      {/* 4. Compact 3-Row Market Overview + Last Reconcile / Flatten Summary */}
      <div className="grid-2">
        <div className="card">
          <div className="card-header">
            <div className="card-title"><TrendingUp size={15} /> 三市场日线方向概览</div>
            <div className="card-subtitle">日线 MA60 唯一方向过滤器</div>
          </div>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>市场</th>
                  <th>方向状态</th>
                  <th>执行周期</th>
                  <th className="num">基准收盘 / MA60</th>
                  <th>波动/穿越</th>
                </tr>
              </thead>
              <tbody>
                {marketRows.map((m) => {
                  const reg = data.regimes?.[m];
                  if (!reg) {
                    return (
                      <tr key={m}>
                        <td><strong>{MARKET_LABELS[m]}</strong></td>
                        <td colSpan={4} className="muted">等待扫描加载方向状态</td>
                      </tr>
                    );
                  }
                  const dirCls =
                    reg.direction_state === "LONG_ONLY"
                      ? "badge-bull"
                      : reg.direction_state === "SHORT_ONLY"
                      ? "badge-bear"
                      : "badge-chop";
                  return (
                    <tr key={m}>
                      <td><strong>{MARKET_LABELS[m]}</strong> <span className="muted" style={{ fontSize: 11 }}>{reg.benchmark}</span></td>
                      <td><span className={`badge ${dirCls}`}>{reg.direction_state || reg.regime}</span></td>
                      <td className="mono">{reg.execution_timeframe || fw?.execution_timeframes?.[m] || "1D"}</td>
                      <td className="num">{fmtPrice(reg.benchmark_close)} / {fmtPrice(reg.daily_ma60)}</td>
                      <td style={{ fontSize: 11.5 }}>{reg.volatility_regime || "—"} · 穿越 {reg.cross_count_20 ?? 0} 次</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>

        <div className="card">
          <div className="card-header">
            <div className="card-title"><AlertTriangle size={15} /> 最近对账与执行回报</div>
            <button className="btn btn-sm" onClick={() => onNavigate("risk")}>进入风控页</button>
          </div>
          <div className="metric-row">
            <span>最近对账状态</span>
            <span className={`badge ${recMeta.badgeClass}`}>{recMeta.label}</span>
          </div>
          <div className="metric-row">
            <span>对账时间</span>
            <span className="mono">{fmtTimeShort(data.last_reconcile?.checked_at)}</span>
          </div>
          <div className="metric-row">
            <span>自动交易状态</span>
            <span className={`badge ${data.okx_auto?.enabled ? "badge-ok" : "badge-neutral"}`}>
              {data.okx_auto?.enabled ? "模拟盘自动运行中" : "已关闭"}
            </span>
          </div>
          {data.okx_auto?.last_summary && (
            <div className="metric-row">
              <span>最近自动执行摘要</span>
              <span style={{ fontSize: 11.5, textAlign: "right" }}>{data.okx_auto.last_summary}</span>
            </div>
          )}
          {data.last_flatten && (
            <div className="metric-row">
              <span>最近紧急全平</span>
              <span className={`badge ${(FLATTEN_STATUS_META[data.last_flatten.status] || FLATTEN_STATUS_META.FLATTEN_FAILED).badgeClass}`}>
                {data.last_flatten.status}（剩余 {data.last_flatten.remaining_positions_count ?? "未核实"}）
              </span>
            </div>
          )}
          <div className="kpi-sub" style={{ marginTop: 8 }}>
            系统策略版本：{data.runtime_meta?.rule_version || fw?.rule_version} · 配置哈希{" "}
            <span className="mono">{data.runtime_meta?.config_hash || "—"}</span> · 组合回撤{" "}
            <span className="mono">{fmtPct(-(pr?.current_drawdown_pct ?? 0), false)}</span>
          </div>
        </div>
      </div>

      {/* T14 Evidence Chain: Per-Market Scan Windows & Coverage Status */}
      {data.scan_coverage && (
        <div className="card">
          <div className="card-header">
            <div className="card-title">
              <CheckCircle2 size={15} /> 三市场扫描窗口覆盖与任务追踪
            </div>
            <div style={{ display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
              {data.scan_coverage.drain?.active && (
                <span className="badge badge-warn">发布排水中 ({data.scan_coverage.drain.reason})</span>
              )}
              <button className="btn btn-sm" onClick={() => onNavigate("signals")}>查看信号与缺口</button>
            </div>
          </div>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>市场</th>
                  <th>应跑收盘日</th>
                  <th>最后完整收盘日</th>
                  <th>最新任务状态</th>
                  <th>覆盖分母</th>
                  <th>未覆盖/异常</th>
                </tr>
              </thead>
              <tbody>
                {marketRows.map((m) => {
                  const cov = data.scan_coverage?.markets?.[m];
                  const job = cov?.latest_job;
                  const statusCls =
                    job?.status === "COMPLETED" && job?.is_complete_coverage
                      ? "badge-ok"
                      : job?.status === "RUNNING"
                      ? "badge-accent"
                      : "badge-warn";
                  const denomText = !job
                    ? "尚无记录"
                    : !job.universe_known || job.universe_count == null
                    ? "分母未知"
                    : `${job.classified_total} / ${job.universe_count}`;
                  const warmupCnt = job?.status_counts?.WARMUP_INSUFFICIENT || 0;
                  return (
                    <tr key={m}>
                      <td><strong>{MARKET_LABELS[m]}</strong></td>
                      <td className="mono">{cov?.expected_close_date || "—"}</td>
                      <td className="mono">{cov?.last_successful_close_date || "尚未完成"}</td>
                      <td>
                        <span className={`badge ${statusCls}`}>
                          {job ? `${job.status} (${job.trigger_type})` : "PENDING"}
                        </span>
                      </td>
                      <td className="mono">{denomText}</td>
                      <td style={{ fontSize: 11.5 }}>
                        {job?.end_reason || (cov?.missing_or_incomplete_expected ? "待补扫" : "完整")}
                        {warmupCnt > 0 ? ` · 预热不足 ${warmupCnt}` : ""}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
