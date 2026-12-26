import { useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import { api, type SystemLogicPayload } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { TimeText } from "./TimeText";

type Change = {
  change_id: string;
  changed_at: string;
  operator: string;
  role: string;
  scope: string;
  old_hash: string;
  new_hash: string;
  open_positions_locked: boolean;
  diff?: Record<string, { before: unknown; after: unknown }>;
};

// The audit feed and research history are shared, independent of the execution account.
export function RuleHistory({ tz, isLost }: { tz: DisplayTimezone; isLost: boolean }) {
  const [auditLogs, setAuditLogs] = useState<Change[]>([]);
  const [auditHash, setAuditHash] = useState("");
  const [auditLoading, setAuditLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [logic, setLogic] = useState<SystemLogicPayload | null>();
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    if (isLost) return;
    let active = true;
    setAuditLoading(true);
    setFailed(false);
    api
      .getConfigAudit(30)
      .then((res) => {
        if (!active) return;
        if (!Array.isArray(res?.changes)) throw new Error("缺少变更记录");
        setAuditLogs(res.changes);
        setAuditHash(res.config_hash || "");
      })
      .catch(() => {
        if (active) setFailed(true);
      })
      .finally(() => {
        if (active) setAuditLoading(false);
      });
    api
      .getSystemLogic()
      .then((data) => {
        if (active)
          setLogic(
            data?.philosophy &&
              Array.isArray(data.philosophy.constitution) &&
              Array.isArray(data.addon_triggers) &&
              Array.isArray(data.evolution_history)
              ? data
              : null,
          );
      })
      .catch(() => {
        if (active) setLogic(null);
      });
    return () => {
      active = false;
    };
  }, [isLost, refresh]);
  return (
    <div className="stack">
      <section className="panel" aria-label="服务端配置变更审计记录">
        <div className="between" style={{ marginBottom: 10 }}>
          <div>
            <h2>策略变更记录{!auditLoading && !failed && !isLost && " (" + auditLogs.length + ")"}</h2>
            <small>两盘共享策略历史。这里只记录策略参数修改，不含密钥、通知和自动交易开关。</small>
          </div>
          <div className="row" style={{ gap: 8 }}>
            {!isLost && !failed && auditHash && <span className="chip mono">当前哈希 {auditHash}</span>}
            <button
              type="button"
              className="btn btn-sm"
              disabled={auditLoading || isLost}
              onClick={() => setRefresh((n) => n + 1)}
            >
              <RefreshCw size={12} /> {auditLoading ? "查询中..." : "更新记录"}
            </button>
          </div>
        </div>

        {isLost ? (
          <div className="warn-box">快照失联，无法读取服务端配置审计历史。</div>
        ) : auditLoading ? (
          <p role="status">正在读取变更记录…</p>
        ) : failed ? (
          <p role="alert" className="warn-box">
            未能读取策略变更记录，请点「更新记录」重试。
          </p>
        ) : auditLogs.length === 0 ? (
          <div className="empty-state">暂无策略参数变更记录。</div>
        ) : (
          <table className="resp-table">
            <thead>
              <tr>
                <th>变更编号 / 时间</th>
                <th>操作员 / 作用范围</th>
                <th>哈希变更</th>
                <th style={{ textAlign: "right" }}>字段差异与锁状态</th>
              </tr>
            </thead>
            <tbody>
              {auditLogs.map((log) => (
                <tr key={log.change_id}>
                  <td>
                    <strong className="mono">{log.change_id}</strong>
                    <div style={{ fontSize: 12 }}>
                      <TimeText value={log.changed_at} tz={tz} />
                    </div>
                  </td>
                  <td data-label="操作员">
                    {log.operator} ({log.role}) · <span className="chip">{log.scope}</span>
                  </td>
                  <td data-label="哈希变更" className="mono">
                    {log.old_hash} → {log.new_hash}
                  </td>
                  <td data-label="差异">
                    <div style={{ fontSize: 12 }}>
                      {Object.entries(log.diff || {})
                        .map(([k, v]) => `${k}: ${String(v.before)} → ${String(v.after)}`)
                        .join("；") || "无字段变化"}
                    </div>
                    {Boolean(log.open_positions_locked) && <span className="chip amber">已触发持仓安全锁</span>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      {!isLost && logic === null && (
        <p role="alert" className="warn-box">
          交易规则读取失败，请更新记录。
        </p>
      )}
      {!isLost && logic && (
        <details className="panel-disclosure" open>
          <summary>交易规则与历史版本</summary>
          <div className="stack" style={{ marginTop: 8 }}>
            <div className="record-card">
              <strong>{logic.philosophy.core_motto}</strong>
              <div className="grid-2" style={{ marginTop: 8 }}>
                {logic.philosophy.constitution.map((c, i) => (
                  <div key={i} className="info-box">
                    <div style={{ fontWeight: 650, marginBottom: 3 }}>{c.title}</div>
                    <small>{c.detail}</small>
                  </div>
                ))}
              </div>
            </div>

            <div className="record-card">
              <strong>PYR2 滚仓三大铁律（AS0 · US2 · CM2 · BTC2）</strong>
              <div className="grid-3" style={{ marginTop: 8 }}>
                {logic.addon_triggers.map((t, i) => (
                  <div key={i} className="info-box">
                    <strong>{t.name}</strong>
                    <div>
                      <small>{t.rule}</small>
                    </div>
                  </div>
                ))}
              </div>
            </div>

            <table className="resp-table">
              <thead>
                <tr>
                  <th>版本轮次</th>
                  <th>核心迭代</th>
                  <th>收益 / 最大回撤</th>
                  <th style={{ textAlign: "right" }}>夏普比率 / 盈利因子</th>
                </tr>
              </thead>
              <tbody>
                {logic.evolution_history.map((e, i) => (
                  <tr key={i}>
                    <td>
                      <strong>{e.round}</strong>
                    </td>
                    <td data-label="核心迭代">{e.change}</td>
                    <td data-label="收益 / 回撤" className="mono">
                      {e.global_return} / <span className="red">{e.max_dd}</span>
                    </td>
                    <td data-label="夏普 / 盈利因子" className="mono">
                      {e.sharpe ?? "—"} · {e.pf ?? "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}
    </div>
  );
}
