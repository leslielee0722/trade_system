import { StopCoverage } from "../components/RiskMetrics";
import { useEffect, useState } from "react";
import { AlertOctagon, CheckCheck, CheckCircle2, Database, RefreshCw, ShieldAlert, ShieldCheck, Unlock } from "lucide-react";
import { api, type DashboardPayload, type DataQualityAuditPayload } from "../api";
import {
  DD_TIER_META,
  FLATTEN_STATUS_META,
  fmtTimeShort,
  mergeAlertsByEvent,
  RECONCILE_STATUS_META,
} from "../utils/format";

interface Props {
  data: DashboardPayload;
  onRefresh: () => void;
  onToast: (msg: string, isError?: boolean) => void;
}

export function RiskReconcilePage({ data, onRefresh, onToast }: Props) {
  const [busy, setBusy] = useState(false);
  const [flattenConfirm, setFlattenConfirm] = useState(false);
  const [flattenReason, setFlattenReason] = useState("人工触发紧急撤单全平");
  const [quality, setQuality] = useState<DataQualityAuditPayload | null>(null);
  const [qualityLoading, setQualityLoading] = useState(false);
  const [showResolved, setShowResolved] = useState(false);
  const [shadowRep, setShadowRep] = useState<any | null>(null);
  const [readinessRep, setReadinessRep] = useState<any | null>(null);

  useEffect(() => {
    let active = true;
    Promise.all([
      api.getShadowReport().catch(() => null),
      api.getReadinessReport().catch(() => null),
    ]).then(([sh, rd]) => {
      if (!active) return;
      if (sh) setShadowRep(sh);
      if (rd) setReadinessRep(rd);
    });
    return () => { active = false; };
  }, [data.last_reconcile?.checked_at, data.operations?.scan?.completed_at]);

  const perm = data.execution_permission;
  const rec = data.last_reconcile;
  const recStatus = perm?.reconcile_status || rec?.status || "NEVER_RUN";
  const recMeta = RECONCILE_STATUS_META[recStatus] || RECONCILE_STATUS_META.NEVER_RUN;
  const ks = data.kill_switch;
  const sm = data.safe_mode;
  const pr = data.portfolio_risk;
  const ddMeta = DD_TIER_META[pr?.dd_tier || "NORMAL"] || DD_TIER_META.NORMAL;
  const flatten = data.last_flatten;
  const flattenMeta = flatten ? FLATTEN_STATUS_META[flatten.status] || FLATTEN_STATUS_META.FLATTEN_FAILED : null;

  const canFlatten = Boolean(data.okx_config?.configured && data.okx_config.simulated);
  useEffect(() => { setFlattenConfirm(false); }, [canFlatten]);
  const pendingOms = data.pending_oms ?? (data.oms_orders || []).filter((o) =>
    ["CREATED", "UNKNOWN_NEED_CHECK", "PENDING_RECONCILIATION", "SUBMITTED", "PARTIALLY_FILLED"].includes(o.state)
  );

  const mergedAlerts = mergeAlertsByEvent(data.alerts || []);
  const visibleAlerts = showResolved ? mergedAlerts : mergedAlerts.filter((g) => g.unresolvedCount > 0);
  const pinnedCritical = mergedAlerts.filter(
    (g) => g.unresolvedCount > 0 && ["CRITICAL", "HIGH"].includes(g.latest.severity)
  );

  const runReconcile = async () => {
    setBusy(true);
    try {
      const r = await api.runReconcile();
      onToast(`对账完成：${r.status} · ${r.summary}`, r.status !== "MATCHED");
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "对账请求失败", true);
    } finally {
      setBusy(false);
    }
  };

  const toggleBlockNewOrders = async (active: boolean) => {
    setBusy(true);
    try {
      await api.setKillSwitch(
        active,
        active ? "操作员手动激活禁止新开仓（不平已有仓）" : "操作员在风控页核查后解除禁止新开仓（自动交易仍保持关闭）",
        active ? "BLOCK_NEW_ORDERS" : "NONE"
      );
      onToast(
        active
          ? "已激活「禁止新开仓」（已有仓位保持不变，自动交易已关闭）"
          : "已解除禁止新开仓；如需恢复自动交易请前往「设置」页单独手动开启"
      );
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "更新急停开关失败", true);
    } finally {
      setBusy(false);
    }
  };

  const handleEmergencyFlatten = async () => {
    if (!canFlatten || !flattenConfirm) return;
    setBusy(true);
    try {
      const res = await api.triggerEmergencyFlatten(flattenReason || "手动紧急强平", false);
      onToast(res.message, res.status !== "FLATTEN_CONFIRMED");
      setFlattenConfirm(false);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "紧急平仓请求失败", true);
    } finally {
      setBusy(false);
    }
  };

  const handleAckSafeMode = async () => {
    setBusy(true);
    try {
      await api.ackSafeMode();
      onToast("已确认版本对齐并解除安全模式（自动交易仍需单独手动开启）");
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "解除安全模式失败", true);
    } finally {
      setBusy(false);
    }
  };

  const runDataQuality = async () => {
    setQualityLoading(true);
    try {
      const res = await api.getDataQuality();
      setQuality(res);
    } catch (e: any) {
      onToast(e?.message || "数据质量巡检失败", true);
    } finally {
      setQualityLoading(false);
    }
  };

  const markGroupRead = async (ids: string[]) => {
    setBusy(true);
    try {
      await Promise.all(ids.map((id) => api.ackAlert(id)));
      onToast("已标记已读");
      onRefresh();
    } finally {
      setBusy(false);
    }
  };

  const markGroupResolved = async (ids: string[]) => {
    setBusy(true);
    try {
      await Promise.all(ids.map((id) => api.resolveAlert(id)));
      onToast("已标记事件已解决");
      onRefresh();
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      {!!data.pending_exits?.length && <div className="card card-danger">
        <div className="card-title">已触发退出，本地仍有持仓</div>
        <p className="muted">请核对实际成交和剩余保护数量。读过告警不会解除同标的增仓限制。</p>
        {data.pending_exits.map(p => <div className="metric-row" key={p.position_id}>
          <strong>{p.market} · {p.symbol}</strong><span>{p.pending_exit}</span>
        </div>)}
      </div>}
      {/* Pinned Critical Unresolved Alerts (Never rely only on 4-second toasts!) */}
      {pinnedCritical.length > 0 && (
        <div className="card card-danger">
          <div className="card-header" style={{ marginBottom: 8 }}>
            <div className="card-title"><AlertOctagon size={16} className="neg" /> 固定置顶 · 待处理关键风险告警 ({pinnedCritical.length})</div>
            <span className="card-subtitle">关键告警永久置顶展示，直至人工点击「已解决」</span>
          </div>
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {pinnedCritical.slice(0, 5).map((g) => (
              <div key={g.key} className="mobile-card" style={{ borderColor: "rgba(239,68,68,0.45)" }}>
                <div style={{ display: "flex", justifyContent: "space-between", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
                  <div>
                    <span className="badge badge-danger" style={{ marginRight: 6 }}>{g.latest.severity}</span>
                    <strong>{g.latest.title}</strong>
                    {g.count > 1 && <span className="badge badge-warn" style={{ marginLeft: 6 }}>合并 ×{g.count}</span>}
                  </div>
                  <div style={{ display: "flex", gap: 6 }}>
                    {g.unreadCount > 0 && (
                      <button className="btn btn-sm" disabled={busy} onClick={() => void markGroupRead(g.allIds)}>标记已读</button>
                    )}
                    <button className="btn btn-success btn-sm" disabled={busy} onClick={() => void markGroupResolved(g.allIds)}>
                      <CheckCheck size={12} /> 标记已解决
                    </button>
                  </div>
                </div>
                <div style={{ fontSize: 12, color: "var(--text-1)", whiteSpace: "pre-line" }}>{g.latest.message}</div>
                <div className="muted" style={{ fontSize: 11 }}>最新触发：{fmtTimeShort(g.latest.created_at)}</div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* 1. Reconcile & Protection Coverage Panel */}
      <div className={`card ${recStatus === "MISMATCH" ? "card-danger" : recStatus !== "MATCHED" ? "card-warn" : ""}`}>
        <div className="card-header">
          <div>
            <div className="card-title">
              {recStatus === "MATCHED" ? <ShieldCheck size={16} className="pos" /> : <ShieldAlert size={16} className="neg" />}
              本地账本 vs 交易所持仓与保护单对账
              <span className={`badge ${recMeta.badgeClass}`}>{recMeta.label}</span>
            </div>
            <div className="card-subtitle">
              核验账户：{data.okx_config?.configured ? (data.okx_config.simulated ? "OKX 模拟盘 Demo" : "OKX 实盘") : "未配置"} · 核验时间：
              {fmtTimeShort(rec?.checked_at)} · 后续动作：{recMeta.nextAction}
            </div>
          </div>
          <button className="btn btn-primary" disabled={busy} onClick={() => void runReconcile()}>
            <RefreshCw size={13} /> 立即重新对账
          </button>
        </div>

        <div className="info-box" style={{ marginBottom: 10 }}>
          {rec?.summary || recMeta.description}
        </div>

        <StopCoverage rows={rec?.coverage} stale={Boolean(perm?.reconcile_stale) || (recStatus !== "MATCHED" && recStatus !== "MISMATCH")} />

        {(rec?.discrepancies || []).length > 0 && (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>标的 / 合约</th>
                  <th>差异类型</th>
                  <th>详细说明（数量 / 差额 / 保护单缺口）</th>
                </tr>
              </thead>
              <tbody>
                {rec!.discrepancies.map((d, idx) => (
                  <tr key={`${d.symbol}-${d.type}-${idx}`}>
                    <td><strong>{d.symbol}</strong></td>
                    <td><span className="badge badge-danger">{d.type}</span></td>
                    <td style={{ whiteSpace: "normal" }}>{d.detail}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {/* Pending OMS Orders requiring reconciliation */}
        {pendingOms.length > 0 && (
          <div className="warn-box" style={{ marginTop: 10 }}>
            <strong>存在 {pendingOms.length} 笔待确认委托：</strong>
            {pendingOms.map((o) => (
              <div key={o.cl_ord_id} className="mono" style={{ marginTop: 4, fontSize: 11.5 }}>
                • {o.cl_ord_id} | {o.inst_id} {o.direction} | 已确认 {o.filled_sz} / 待确认 {Math.max(0, o.requested_sz - o.filled_sz)} | 状态 {o.state}
              </div>
            ))}
          </div>
        )}
      </div>

      {/* 2. Separated Emergency Controls: Block New Orders vs Emergency Flatten vs Safe Mode */}
      <div className="grid-3">
        {/* A. Block New Orders (Does NOT flatten existing positions) */}
        <div className={`card ${ks?.active ? "card-danger" : ""}`}>
          <div className="card-header">
            <div className="card-title">① 禁止新开仓（不平已有仓）</div>
            <span className={`badge ${ks?.active ? "badge-danger" : "badge-ok"}`}>
              {ks?.active ? ks.mode || "BLOCK_NEW_ORDERS" : "未限制"}
            </span>
          </div>
          <div className="kpi-sub" style={{ marginBottom: 10 }}>
            此开关仅阻止所有自动与手工新开仓委托，<strong>不会</strong>平掉交易所已有持仓。解除后不会自动恢复自动化，仍需单独手动开启。
          </div>
          {ks?.active && (
            <div className="blocker-box" style={{ marginBottom: 10 }}>
              <div><strong>当前阻断原因：</strong>{ks.reason || "已激活禁止新开仓"}</div>
              <div className="muted" style={{ marginTop: 4 }}>激活时间：{fmtTimeShort(ks.updated_at)}</div>
            </div>
          )}
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
            {!ks?.active ? (
              <button className="btn btn-danger" disabled={busy} onClick={() => void toggleBlockNewOrders(true)}>
                立即禁止新开仓
              </button>
            ) : (
              <button className="btn btn-success" disabled={busy} onClick={() => void toggleBlockNewOrders(false)}>
                <Unlock size={13} /> 人工确认解除禁止新开仓
              </button>
            )}
          </div>
        </div>

        {/* B. Emergency Flatten Progress & Control */}
        <div className={`card ${flatten?.status === "FLATTEN_FAILED" ? "card-danger" : flatten ? "card-warn" : ""}`}>
          <div className="card-header">
            <div className="card-title">② 模拟盘紧急全平</div>
            {flattenMeta ? (
              <span className={`badge ${flattenMeta.badgeClass}`}>{flatten!.status}</span>
            ) : (
              <span className="badge badge-neutral">暂无记录</span>
            )}
          </div>
          {flatten && (
            <div className={flatten.status === "FLATTEN_FAILED" ? "blocker-box" : "warn-box"} style={{ marginBottom: 10 }}>
              <div><strong>{flattenMeta?.label}</strong></div>
              <div style={{ marginTop: 4 }}>{flatten.message}</div>
              {flatten.actions?.filter(a => a.status === "FAILED").map((a, i) =>
                <div key={i} className="neg">{a.inst_id || a.action} · {a.error || "操作未确认"}</div>
              )}
              <div className="mono" style={{ marginTop: 4, fontSize: 11 }}>
                执行时间：{fmtTimeShort(flatten.executed_at)} · 交易所剩余仓位 {flatten.remaining_positions_count ?? "未核实"} · 对账 {flatten.reconcile_status ?? "未执行"}
              </div>
            </div>
          )}
          <div className="field" style={{ marginBottom: 8 }}>
            {!canFlatten && <div className="warn-box">仅限已配置的 OKX 模拟盘。当前不能通过此处撤单或平仓。</div>}
            <label>紧急平仓原因（写入审计日志）</label>
            <input disabled={!canFlatten} value={flattenReason} onChange={(e) => setFlattenReason(e.target.value)} />
          </div>
          <label style={{ display: "flex", gap: 6, alignItems: "center", fontSize: 11.5, marginBottom: 8, color: "var(--amber)" }}>
            <input type="checkbox" disabled={!canFlatten} checked={flattenConfirm} onChange={(e) => setFlattenConfirm(e.target.checked)} />
            确认撤销全部挂单并市价清零 OKX 模拟盘全部持仓
          </label>
          <button
            className="btn btn-danger-solid"
            disabled={!canFlatten || !flattenConfirm || busy}
            onClick={() => void handleEmergencyFlatten()}
          >
            执行紧急全平（撤单+平仓+复查）
          </button>
        </div>

        {/* C. Safe Mode Version Drift & Drawdown Tier */}
        <div className={`card ${sm?.safe_mode ? "card-warn" : ""}`}>
          <div className="card-header">
            <div className="card-title">③ 版本安全模式与回撤档位</div>
            <span className={`badge ${sm?.safe_mode ? "badge-warn" : "badge-ok"}`}>
              {sm?.safe_mode ? sm.status : "版本一致"}
            </span>
          </div>
          <div className="metric-row">
            <span>当前回撤档位</span>
            <span className={`badge ${ddMeta.badgeClass}`}>{ddMeta.label}</span>
          </div>
          <div className="metric-row">
            <span>当前回撤 / 停机线</span>
            <span className="mono">-{pr?.current_drawdown_pct ?? 0}% / -{pr?.drawdown_halt_pct ?? 25}%</span>
          </div>
          <div className="metric-row">
            <span>生效策略版本 / Commit</span>
            <span className="mono">{data.runtime_meta?.rule_version} · {data.runtime_meta?.deployment_commit}</span>
          </div>
          {sm?.safe_mode && (
            <>
              <div className="warn-box" style={{ marginTop: 8, marginBottom: 8 }}>
                {sm.reason}
              </div>
              <button className="btn btn-warn" disabled={busy} onClick={() => void handleAckSafeMode()}>
                <CheckCircle2 size={13} /> 我已完成对账核实，解除安全模式
              </button>
            </>
          )}
        </div>
      </div>

      {/* 3. Merged Notification Center (Separates Read vs Resolved) */}
      <div className="card">
        <div className="card-header">
          <div>
            <div className="card-title">事件时间线与合并通知中心 ({visibleAlerts.length})</div>
            <div className="card-subtitle">同一市场、标的与事件自动合并计数；严格区分「已读」与「已解决」</div>
          </div>
          <label style={{ display: "inline-flex", gap: 6, alignItems: "center", fontSize: 12, color: "var(--text-2)" }}>
            <input type="checkbox" checked={showResolved} onChange={(e) => setShowResolved(e.target.checked)} />
            显示已解决历史事件
          </label>
        </div>
        {visibleAlerts.length === 0 ? (
          <div className="empty-state">当前无待解决告警事件。</div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
            {visibleAlerts.map((g) => (
              <div key={g.key} className="mobile-card">
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                    <span className={`badge ${g.latest.severity === "CRITICAL" ? "badge-danger" : g.latest.severity === "HIGH" ? "badge-warn" : "badge-neutral"}`}>
                      {g.latest.severity}
                    </span>
                    <strong>{g.latest.title}</strong>
                    {g.count > 1 && <span className="badge badge-accent">重复 ×{g.count}</span>}
                    <span className={`badge ${g.unresolvedCount === 0 ? "badge-ok" : g.unreadCount === 0 ? "badge-neutral" : "badge-warn"}`}>
                      {g.unresolvedCount === 0 ? "已解决" : g.unreadCount === 0 ? "已读·未解决" : "未读·未解决"}
                    </span>
                  </div>
                  <div style={{ display: "flex", gap: 6 }}>
                    {g.unreadCount > 0 && (
                      <button className="btn btn-sm" disabled={busy} onClick={() => void markGroupRead(g.allIds)}>已读</button>
                    )}
                    {g.unresolvedCount > 0 && (
                      <button className="btn btn-success btn-sm" disabled={busy} onClick={() => void markGroupResolved(g.allIds)}>已解决</button>
                    )}
                  </div>
                </div>
                <div style={{ fontSize: 12, color: "var(--text-2)", whiteSpace: "pre-line" }}>{g.latest.message}</div>
                <div className="muted" style={{ fontSize: 11 }}>
                  {g.latest.market} · {g.latest.symbol} · {fmtTimeShort(g.latest.created_at)}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* 4. Formal Shadow Observation & G1/G2 Gate Status (Read-Only, F17-F19) */}
      {(shadowRep || readinessRep) && (
        <div className="card">
          <div className="card-header" style={{ marginBottom: 10 }}>
            <div className="card-title"><ShieldCheck size={15} /> 正式影子观察与准入门禁（G1 / G2）</div>
            <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
              {shadowRep && (
                <span className={`badge ${shadowRep.batch_kind === "FORMAL_SHADOW" ? "badge-accent" : "badge-warn"}`}>
                  {shadowRep.batch_kind === "FORMAL_SHADOW" ? "正式批次 FORMAL_SHADOW" : "仅诊断批次 DIAGNOSTIC"}
                </span>
              )}
              {shadowRep?.controlled_g1_evidence && (
                <span className={`badge ${shadowRep.controlled_g1_evidence.status === "OK" ? "badge-ok" : "badge-danger"}`}>
                  受控 G1 证据：{shadowRep.controlled_g1_evidence.status}
                </span>
              )}
              {readinessRep?.overall_recommendation && (
                <span className="badge badge-neutral">{readinessRep.overall_recommendation}</span>
              )}
            </div>
          </div>
          {shadowRep && (
            <div style={{ display: "grid", gap: 8, fontSize: 12.5 }}>
              <div className="muted" style={{ wordBreak: "break-all" }}>
                批次：<span className="mono">{shadowRep.batch_id}</span>
                {shadowRep.batch_metadata?.g1_approved_at_utc && (
                  <> · G1 获准：<span className="mono">{shadowRep.batch_metadata.g1_approved_at_utc}</span></>
                )}
                {shadowRep.batch_metadata?.g1_evidence_expires_at_utc && (
                  <> · 证据有效期至：<span className="mono">{shadowRep.batch_metadata.g1_evidence_expires_at_utc}</span>（剩余 {shadowRep.batch_metadata.g1_evidence_days_remaining ?? "?"} 天，禁自动续期）</>
                )}
              </div>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                <span className="badge badge-neutral">
                  自然日跨度：{shadowRep.observation_progress?.natural_calendar_span_days ?? shadowRep.observation_progress?.calendar_span_days ?? 0} / {shadowRep.observation_progress?.required_calendar_days ?? 30}
                </span>
                <span className="badge badge-neutral">
                  目标交易日跨度：{shadowRep.observation_progress?.target_date_span_days ?? 0}
                </span>
                <span className="badge badge-neutral">
                  A 股：{shadowRep.observation_progress?.a_share_trading_days ?? 0} / {shadowRep.observation_progress?.required_a_share_days ?? 20}
                </span>
                <span className="badge badge-neutral">
                  BTC：{shadowRep.observation_progress?.btc_daily_windows ?? 0} / {shadowRep.observation_progress?.required_btc_days ?? 30}
                </span>
                <span className={`badge ${shadowRep.shadow_acceptance_met ? "badge-ok" : "badge-warn"}`}>
                  T44 正式验收：{shadowRep.shadow_acceptance_met ? "通过" : "未通过"}
                </span>
              </div>
              {Array.isArray(shadowRep.acceptance_blocking_reasons) && shadowRep.acceptance_blocking_reasons.length > 0 && (
                <div style={{ padding: "8px 10px", borderRadius: 6, background: "rgba(245, 158, 11, 0.08)", border: "1px solid rgba(245, 158, 11, 0.25)", fontSize: 12 }}>
                  <strong>T44 / G2 阻断原因：</strong>
                  <ul style={{ margin: "4px 0 0 16px", padding: 0 }}>
                    {shadowRep.acceptance_blocking_reasons.map((r: string, i: number) => (
                      <li key={i}>{r}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}
          {Array.isArray(readinessRep?.gates) && readinessRep.gates.length > 0 && (
            <div className="table-wrap" style={{ marginTop: 10 }}>
              <table>
                <thead>
                  <tr>
                    <th>门禁阶段</th>
                    <th>状态</th>
                    <th>阻断或缺失说明</th>
                  </tr>
                </thead>
                <tbody>
                  {readinessRep.gates.map((g: any) => (
                    <tr key={g.gate}>
                      <td className="mono">{g.gate}</td>
                      <td>
                        <span className={`badge ${g.status === "PASSED" ? "badge-ok" : g.status === "FAILED" ? "badge-danger" : "badge-warn"}`}>
                          {g.status}
                        </span>
                      </td>
                      <td style={{ fontSize: 12 }}>{g.failure_reason || "无"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* 5. Data Quality & Lineage Audit */}
      <div className="card">
        <div className="card-header" style={{ marginBottom: quality ? 12 : 0 }}>
          <div className="card-title"><Database size={15} /> 行情数据质量与血缘巡检</div>
          <button className="btn btn-sm" disabled={qualityLoading} onClick={() => void runDataQuality()}>
            <RefreshCw size={12} /> {qualityLoading ? "巡检中..." : "执行数据质量检查"}
          </button>
        </div>
        {quality && (
          <div>
            <div style={{ display: "flex", gap: 8, marginBottom: 10, flexWrap: "wrap" }}>
              <span className={`badge ${quality.overall_status === "HEALTHY" ? "badge-ok" : quality.overall_status === "WARNING" ? "badge-warn" : "badge-danger"}`}>
                总体：{quality.overall_status}
              </span>
              <span className="badge badge-ok">健康 {quality.healthy_count}</span>
              <span className="badge badge-warn">警告 {quality.warning_count}</span>
              <span className="badge badge-danger">异常 {quality.critical_count}</span>
              <span className="muted" style={{ fontSize: 11.5 }}>检查时间：{fmtTimeShort(quality.checked_at)}</span>
            </div>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>市场 / 标的</th>
                    <th className="num">K线数</th>
                    <th>时间范围</th>
                    <th className="num">陈旧天数</th>
                    <th>状态与问题</th>
                  </tr>
                </thead>
                <tbody>
                  {quality.reports.slice(0, 20).map((r) => (
                    <tr key={`${r.market}-${r.symbol}`}>
                      <td>{r.market} · <strong>{r.symbol}</strong></td>
                      <td className="num">{r.bars_count}</td>
                      <td className="mono" style={{ fontSize: 11.5 }}>{r.start_date} ~ {r.end_date}</td>
                      <td className="num">{r.stale_days}</td>
                      <td>
                        <span className={`badge ${r.status === "HEALTHY" ? "badge-ok" : r.status === "WARNING" ? "badge-warn" : "badge-danger"}`}>{r.status}</span>
                        {r.issues.length > 0 && <span className="muted" style={{ marginLeft: 6, fontSize: 11.5 }}>{r.issues.join("；")}</span>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
