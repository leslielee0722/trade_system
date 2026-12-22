import { useEffect, useState } from "react";
import { Bell, BookOpen, KeyRound, Play, Save, ShieldCheck, Sliders } from "lucide-react";
import {
  api,
  type DashboardPayload,
  type Market,
  type OKXAutoConfig,
  type SystemLogicPayload,
  type WebhookConfig,
} from "../api";
import { fmtTimeShort, MARKET_LABELS } from "../utils/format";

interface Props {
  data: DashboardPayload;
  onRefresh: () => void;
  onToast: (msg: string, isError?: boolean) => void;
}

export function SettingsPage({ data, onRefresh, onToast }: Props) {
  const [subTab, setSubTab] = useState<"connection" | "automation" | "notifications" | "rules">("connection");
  const [busy, setBusy] = useState(false);

  // OKX API Config
  const [apiKey, setApiKey] = useState("");
  const [apiSecret, setApiSecret] = useState("");
  const [passphrase, setPassphrase] = useState("");
  const [simulated, setSimulated] = useState(data.okx_config?.simulated ?? true);
  const [proxyUrl, setProxyUrl] = useState(data.okx_config?.proxy_url ?? "");
  const [tdMode, setTdMode] = useState<"cross" | "isolated">(data.okx_config?.td_mode ?? "cross");

  // Auto-trading Config (requires explicit separate confirmation to re-enable!)
  const [autoCfg, setAutoCfg] = useState<Omit<OKXAutoConfig, "last_run_at" | "last_summary">>({
    enabled: data.okx_auto?.enabled ?? false,
    min_tier: data.okx_auto?.min_tier ?? "MEDIUM",
    max_positions: data.okx_auto?.max_positions ?? 4,
    max_daily_orders: data.okx_auto?.max_daily_orders ?? 4,
    max_leverage: data.okx_auto?.max_leverage ?? 15,
    risk_per_trade_pct: data.okx_auto?.risk_per_trade_pct ?? 0.008,
    auto_pyramiding: data.okx_auto?.auto_pyramiding ?? true,
    allowed_markets: data.okx_auto?.allowed_markets ?? ["BTC", "US_STOCK"],
  });
  const [confirmAutoReenable, setConfirmAutoReenable] = useState(false);

  // Webhooks
  const [wh, setWh] = useState<WebhookConfig>(data.webhooks);

  // Framework live toggles
  const [exitMode, setExitMode] = useState<"MA20_TRAILING" | "FIXED_2R">(data.framework_config?.exit_mode ?? "MA20_TRAILING");
  const [enablePyr, setEnablePyr] = useState(data.framework_config?.enable_pyramiding ?? true);
  const [enableCorrUs, setEnableCorrUs] = useState(data.framework_config?.enable_correlated_us_cap ?? true);
  const [enableUsVol, setEnableUsVol] = useState(data.framework_config?.enable_us_volume_confirm ?? true);
  const [maxGapAtr, setMaxGapAtr] = useState(String(data.framework_config?.max_entry_gap_atr ?? 0.5));

  // System Logic Rulebook
  const [logic, setLogic] = useState<SystemLogicPayload | null>(null);

  useEffect(() => {
    if (subTab === "rules" && !logic) {
      api.getSystemLogic().then(setLogic).catch(() => {});
    }
  }, [subTab, logic]);

  const perm = data.execution_permission;

  const saveOkx = async () => {
    setBusy(true);
    try {
      await api.saveOKXConfig({
        api_key: apiKey.trim() || undefined,
        api_secret: apiSecret.trim() || undefined,
        passphrase: passphrase.trim() || undefined,
        simulated,
        proxy_url: proxyUrl.trim(),
        td_mode: tdMode,
      });
      setApiKey("");
      setApiSecret("");
      setPassphrase("");
      onToast("OKX 连接配置已保存至服务端 .env（切换实盘会自动关闭自动交易）");
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "保存 OKX 配置失败", true);
    } finally {
      setBusy(false);
    }
  };

  const testOkx = async () => {
    setBusy(true);
    try {
      const r = await api.testOKX();
      onToast(
        `${r.reachable ? "连通成功" : "无法连通"} · ${r.simulated ? "模拟盘" : "实盘"} · ${r.auth_message}`,
        !r.reachable || !r.auth_ok
      );
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "OKX 连通测试失败", true);
    } finally {
      setBusy(false);
    }
  };

  const saveAuto = async () => {
    if (autoCfg.enabled && !confirmAutoReenable && !data.okx_auto?.enabled) {
      onToast("开启自动交易前请勾选「我已核对对账状态并确认开启模拟盘自动执行」", true);
      return;
    }
    setBusy(true);
    try {
      await api.saveOKXAuto(autoCfg);
      setConfirmAutoReenable(false);
      onToast(`OKX 模拟盘自动交易配置已保存（当前：${autoCfg.enabled ? "开启" : "关闭"}）`);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "保存自动交易配置失败", true);
    } finally {
      setBusy(false);
    }
  };

  const runAutoOnce = async () => {
    setBusy(true);
    try {
      const r = await api.runOKXAuto(false);
      onToast(`模拟盘自动周期完成：${r.status} · ${r.message}`, r.status.includes("FAIL") || r.status.includes("BLOCK"));
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "执行自动交易失败", true);
    } finally {
      setBusy(false);
    }
  };

  const saveFw = async () => {
    setBusy(true);
    try {
      await api.updateFrameworkConfig({
        exit_mode: exitMode,
        enable_pyramiding: enablePyr,
        enable_correlated_us_cap: enableCorrUs,
        enable_us_volume_confirm: enableUsVol,
        max_entry_gap_atr: Number(maxGapAtr) || 0.5,
      });
      onToast("策略运行参数已更新");
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "保存策略参数失败", true);
    } finally {
      setBusy(false);
    }
  };

  const saveWh = async () => {
    setBusy(true);
    try {
      setWh(await api.saveWebhooks(wh));
      onToast("微信通知与定时扫描间隔已保存");
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "保存通知配置失败", true);
    } finally {
      setBusy(false);
    }
  };

  const testWh = async () => {
    setBusy(true);
    try {
      const r = await api.testWebhooks();
      onToast(r.success ? `测试消息已发送至：${r.delivered_channels.join(", ")}` : "未配置有效微信通道或推送失败", !r.success);
    } catch (e: any) {
      onToast(e?.message || "测试推送失败", true);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      {/* Sub-navigation */}
      <div className="pill-group">
        <button className={`pill-btn ${subTab === "connection" ? "active" : ""}`} onClick={() => setSubTab("connection")}>
          <KeyRound size={12} style={{ verticalAlign: "middle", marginRight: 4 }} /> 账户连接与密钥
        </button>
        <button className={`pill-btn ${subTab === "automation" ? "active" : ""}`} onClick={() => setSubTab("automation")}>
          <Sliders size={12} style={{ verticalAlign: "middle", marginRight: 4 }} /> 执行权限、自动化与版本
        </button>
        <button className={`pill-btn ${subTab === "notifications" ? "active" : ""}`} onClick={() => setSubTab("notifications")}>
          <Bell size={12} style={{ verticalAlign: "middle", marginRight: 4 }} /> 微信告警与定时策略
        </button>
        <button className={`pill-btn ${subTab === "rules" ? "active" : ""}`} onClick={() => setSubTab("rules")}>
          <BookOpen size={12} style={{ verticalAlign: "middle", marginRight: 4 }} /> 交易系统逻辑与演进
        </button>
      </div>

      {/* 1. Connection & Keys */}
      {subTab === "connection" && (
        <div className="grid-2">
          <div className="card">
            <div className="card-header">
              <div className="card-title">OKX v5 API 通道配置（BTC + 美股永续）</div>
              <span className={`badge ${data.okx_config?.configured ? "badge-ok" : "badge-neutral"}`}>
                {data.okx_config?.configured ? `已配置 ${data.okx_config.api_key_masked}` : "未配置密钥"}
              </span>
            </div>
            <div className="info-box" style={{ marginBottom: 12 }}>
              密钥仅保存在服务端 <code>.env</code>（权限 600，绝不提交 Git）；申请 API Key 时切勿勾选「提现」权限。
            </div>
            <label style={{ display: "flex", alignItems: "flex-start", gap: 8, marginBottom: 12, fontSize: 12.5, cursor: "pointer" }}>
              <input type="checkbox" checked={simulated} onChange={(e) => setSimulated(e.target.checked)} style={{ marginTop: 3 }} />
              <span>使用 OKX 官方模拟盘（<code>x-simulated-trading: 1</code>；取消勾选切实盘将自动禁用自动交易）</span>
            </label>
            <div className="form-grid">
              <div className="field">
                <label>OKX API Key（留空保持不变）</label>
                <input value={apiKey} onChange={(e) => setApiKey(e.target.value)} placeholder={data.okx_config?.api_key_masked || "输入 API Key"} />
              </div>
              <div className="field">
                <label>OKX Secret Key（留空保持不变）</label>
                <input type="password" value={apiSecret} onChange={(e) => setApiSecret(e.target.value)} placeholder={data.okx_config?.has_secret ? "已保存" : "输入 Secret"} />
              </div>
              <div className="field">
                <label>OKX Passphrase（留空保持不变）</label>
                <input type="password" value={passphrase} onChange={(e) => setPassphrase(e.target.value)} placeholder={data.okx_config?.has_passphrase ? "已保存" : "输入 Passphrase"} />
              </div>
              <div className="field">
                <label>代理地址（海外服务器可留空）</label>
                <input type="password" autoComplete="new-password" value={proxyUrl} onChange={(e) => setProxyUrl(e.target.value)} placeholder="http://127.0.0.1:7890" />
              </div>
              <div className="field">
                <label>保证金模式</label>
                <select value={tdMode} onChange={(e) => setTdMode(e.target.value as "cross" | "isolated")}>
                  <option value="cross">全仓 (cross)</option>
                  <option value="isolated">逐仓 (isolated)</option>
                </select>
              </div>
            </div>
            <div style={{ display: "flex", gap: 8, marginTop: 14, flexWrap: "wrap" }}>
              <button className="btn btn-primary" disabled={busy} onClick={() => void saveOkx()}><Save size={13} /> 保存至 .env</button>
              <button className="btn" disabled={busy} onClick={() => void testOkx()}>测试连通与鉴权</button>
            </div>
          </div>

          <div className="card">
            <div className="card-header">
              <div className="card-title"><ShieldCheck size={15} /> 运行版本与账户冷却工具</div>
            </div>
            <div className="metric-row"><span>系统版本</span><span className="mono">{data.runtime_meta?.version || "未知"}</span></div>
            <div className="metric-row"><span>生效策略版本</span><span className="mono">{data.runtime_meta?.rule_version}</span></div>
            <div className="metric-row"><span>配置哈希 (config_hash)</span><span className="mono">{data.runtime_meta?.config_hash}</span></div>
            <div className="metric-row"><span>部署提交号 (Git SHA)</span><span className="mono">{data.runtime_meta?.deployment_commit}</span></div>
            <div className="metric-row"><span>运行级别 (environment)</span><span className="badge badge-accent">{data.runtime_meta?.environment}</span></div>
            <div className="metric-row">
              <span>分市场加仓上限</span>
              <span className="mono">
                A股 {data.framework_config?.market_pyramiding?.A_SHARE?.max_adds ?? 1} · 美股{" "}
                {data.framework_config?.market_pyramiding?.US_STOCK?.max_adds ?? 1} · BTC{" "}
                {data.framework_config?.market_pyramiding?.BTC?.max_adds ?? 2}
              </span>
            </div>

            <div style={{ marginTop: 14, paddingTop: 12, borderTop: "1px solid var(--border)" }}>
              <div className="kpi-label"><span>账户冷静期控制（已从工作台首屏移至此处）</span></div>
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 6 }}>
                {(["A_SHARE", "US_STOCK", "BTC"] as Market[]).map((m) => (
                  <button
                    key={m}
                    className="btn btn-sm"
                    disabled={busy}
                    onClick={async () => {
                      setBusy(true);
                      try {
                        await api.resetCooldown(m);
                        onToast(`已重置 ${MARKET_LABELS[m]} 冷静期与连亏计数`);
                        onRefresh();
                      } finally {
                        setBusy(false);
                      }
                    }}
                  >
                    重置 {MARKET_LABELS[m]} 冷静期
                  </button>
                ))}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* 2. Execution Permissions & Automation */}
      {subTab === "automation" && (
        <div className="grid-2">
          <div className="card">
            <div className="card-header">
              <div className="card-title">OKX 模拟盘自动交易引擎（实盘物理隔离）</div>
              <span className={`badge ${data.okx_auto?.enabled ? "badge-ok" : "badge-neutral"}`}>
                {data.okx_auto?.enabled ? "运行中" : "已关闭"}
              </span>
            </div>
            {perm && !perm.okx_execution_allowed && (
              <div className="blocker-box" style={{ marginBottom: 10 }}>
                <strong>当前存在账户级阻断，自动交易即使开启也会被服务端拦截：</strong>
                {perm.blocking_reasons.map((r, i) => <div key={i}>• {r}</div>)}
              </div>
            )}
            <div className="form-grid">
              <div className="field">
                <label>定时全自动开关（仅限 OKX 模拟盘）</label>
                <select
                  value={autoCfg.enabled ? "on" : "off"}
                  onChange={(e) => setAutoCfg({ ...autoCfg, enabled: e.target.value === "on" })}
                >
                  <option value="off">关闭（推荐：待对账一致后再手动开启）</option>
                  <option value="on" disabled={!data.okx_config?.simulated}>开启（随定时扫描自动执行）</option>
                </select>
              </div>
              <div className="field">
                <label>最大同时持仓数</label>
                <input type="number" min={1} max={10} value={autoCfg.max_positions} onChange={(e) => setAutoCfg({ ...autoCfg, max_positions: Number(e.target.value) })} />
              </div>
              <div className="field">
                <label>单日最大自动单数</label>
                <input type="number" min={1} max={20} value={autoCfg.max_daily_orders} onChange={(e) => setAutoCfg({ ...autoCfg, max_daily_orders: Number(e.target.value) })} />
              </div>
              <div className="field">
                <label>自动最大杠杆 (≤15x · 按合约实盘限幅)</label>
                <input type="number" min={1} max={15} value={autoCfg.max_leverage} onChange={(e) => setAutoCfg({ ...autoCfg, max_leverage: Number(e.target.value) })} />
              </div>
              <div className="field">
                <label>单笔首仓风险比例 (0.008 = 0.80%)</label>
                <input type="number" step="0.0005" min={0.001} max={0.025} value={autoCfg.risk_per_trade_pct} onChange={(e) => setAutoCfg({ ...autoCfg, risk_per_trade_pct: Number(e.target.value) })} />
              </div>
              <div className="field">
                <label>自动浮盈正金字塔加仓</label>
                <select value={autoCfg.auto_pyramiding ? "on" : "off"} onChange={(e) => setAutoCfg({ ...autoCfg, auto_pyramiding: e.target.value === "on" })}>
                  <option value="on">开启（严格遵守 A1/US1/BTC2）</option>
                  <option value="off">关闭</option>
                </select>
              </div>
            </div>

            {autoCfg.enabled && !data.okx_auto?.enabled && (
              <label className="warn-box" style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 10, cursor: "pointer" }}>
                <input type="checkbox" checked={confirmAutoReenable} onChange={(e) => setConfirmAutoReenable(e.target.checked)} />
                我已核对对账通过、确认无残留差异，并单独确认恢复模拟盘自动化执行。
              </label>
            )}

            <div style={{ display: "flex", gap: 8, marginTop: 12, flexWrap: "wrap" }}>
              <button className="btn btn-primary" disabled={busy} onClick={() => void saveAuto()}><Save size={13} /> 保存自动交易配置</button>
              <button className="btn btn-success" disabled={busy || !data.okx_config?.simulated} onClick={() => void runAutoOnce()}><Play size={13} /> 立即执行一轮模拟盘自动检查</button>
            </div>
            {data.okx_auto?.last_run_at && (
              <div className="kpi-sub" style={{ marginTop: 8 }}>
                上次执行：{fmtTimeShort(data.okx_auto.last_run_at)} · {data.okx_auto.last_summary}
              </div>
            )}
          </div>

          <div className="card">
            <div className="card-header"><div className="card-title">策略框架运行参数</div></div>
            <div className="form-grid">
              <div className="field">
                <label>趋势离场模式</label>
                <select value={exitMode} onChange={(e) => setExitMode(e.target.value as "MA20_TRAILING" | "FIXED_2R")}>
                  <option value="MA20_TRAILING">MA{data.framework_config?.pullback_ma_period ?? 30} 收盘破位跟踪（主方案）</option>
                  <option value="FIXED_2R">固定 2R 止盈（对照组）</option>
                </select>
              </div>
              <div className="field">
                <label>开盘跳空拒单上限 (ATR 倍数)</label>
                <input type="number" step="0.1" min={0} max={3} value={maxGapAtr} onChange={(e) => setMaxGapAtr(e.target.value)} />
              </div>
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: 8, marginTop: 12, fontSize: 12.5 }}>
              <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
                <input type="checkbox" checked={enablePyr} onChange={(e) => setEnablePyr(e.target.checked)} />
                开启分市场正金字塔加仓（A1 / US1 / BTC2）
              </label>
              <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
                <input type="checkbox" checked={enableCorrUs} onChange={(e) => setEnableCorrUs(e.target.checked)} />
                开启美股同向相关性风险上限保护
              </label>
              <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
                <input type="checkbox" checked={enableUsVol} onChange={(e) => setEnableUsVol(e.target.checked)} />
                开启股票突破放量确认（≥1.2× 20日均量）
              </label>
            </div>
            <div style={{ marginTop: 14 }}>
              <button className="btn btn-primary" disabled={busy} onClick={() => void saveFw()}><Save size={13} /> 应用框架参数</button>
            </div>
          </div>
        </div>
      )}

      {/* 3. Notifications & Scheduled Safety Alerts */}
      {subTab === "notifications" && (
        <div className="card">
          <div className="card-header">
            <div>
              <div className="card-title">微信通知与定时扫描策略</div>
              <div className="card-subtitle">普通「刷新行情并扫描」默认不触发推送；此处仅管理定时安全告警与显式推送通道</div>
            </div>
          </div>
          <label style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 12, fontSize: 12.5 }}>
            <input type="checkbox" checked={wh.enabled} onChange={(e) => setWh({ ...wh, enabled: e.target.checked })} />
            启用微信推送，包括持仓核对预警。已保存的密钥以星号显示，留空保存会清除。
          </label>
          <div className="form-grid">
            <div className="field">
              <label>企业微信机器人 Webhook URL</label>
              <input type="password" autoComplete="new-password" value={wh.wecom_url} onChange={(e) => setWh({ ...wh, wecom_url: e.target.value })} placeholder="https://qyapi.weixin.qq.com/..." />
            </div>
            <div className="field">
              <label>Server酱 SendKey</label>
              <input type="password" autoComplete="new-password" value={wh.serverchan_key} onChange={(e) => setWh({ ...wh, serverchan_key: e.target.value })} />
            </div>
            <div className="field">
              <label>PushPlus Token</label>
              <input type="password" autoComplete="new-password" value={wh.pushplus_token} onChange={(e) => setWh({ ...wh, pushplus_token: e.target.value })} />
            </div>
            <div className="field">
              <label>后台定时扫描间隔（分钟）</label>
              <input type="number" min={5} max={1440} value={wh.scan_interval_minutes} onChange={(e) => setWh({ ...wh, scan_interval_minutes: Number(e.target.value) })} />
            </div>
          </div>
          <div style={{ display: "flex", gap: 8, marginTop: 14, flexWrap: "wrap" }}>
            <button className="btn btn-primary" disabled={busy} onClick={() => void saveWh()}><Save size={13} /> 保存微信通知配置</button>
            <button className="btn" disabled={busy} onClick={() => void testWh()}>发送测试微信消息</button>
            <button
              className="btn"
              disabled={busy}
              onClick={async () => {
                setBusy(true);
                try {
                  const r = await api.sendDailyDigest(true);
                  onToast(`每日简报已生成（通道：${r.delivered_channels.join(", ") || "仅站内"}）`);
                } finally {
                  setBusy(false);
                }
              }}
            >
              发送每日组合简报
            </button>
          </div>
        </div>
      )}

      {/* 4. Full System Logic & Evolution History */}
      {subTab === "rules" && (
        logic ? (
          <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
            <div className="card">
              <div className="card-title" style={{ marginBottom: 8 }}>{logic.philosophy.core_motto}</div>
              <div className="grid-2">
                {logic.philosophy.constitution.map((c, i) => (
                  <div key={i} className="info-box">
                    <div style={{ fontWeight: 700, marginBottom: 4 }}>{c.title}</div>
                    <div className="muted" style={{ fontSize: 12 }}>{c.detail}</div>
                  </div>
                ))}
              </div>
            </div>

            <div className="card">
              <div className="card-header"><div className="card-title">滚仓三大铁律（当前分市场配置：A1 / US1 / BTC2）</div></div>
              <div className="grid-3">
                {logic.addon_triggers.map((t, i) => (
                  <div key={i} className="mobile-card">
                    <strong>{t.name}</strong>
                    <div className="muted" style={{ fontSize: 12 }}>{t.rule}</div>
                  </div>
                ))}
              </div>
            </div>

            <div className="card">
              <div className="card-header"><div className="card-title">版本演进记录</div></div>
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th>版本</th>
                      <th>核心迭代</th>
                      <th>收益 / 回撤</th>
                      <th>Sharpe / 验证</th>
                    </tr>
                  </thead>
                  <tbody>
                    {logic.evolution_history.map((e, i) => (
                      <tr key={i}>
                        <td><strong>{e.round}</strong></td>
                        <td style={{ whiteSpace: "normal", maxWidth: 420 }}>{e.change}</td>
                        <td className="mono">{e.global_return}<div className="neg">{e.max_dd}</div></td>
                        <td className="mono">{e.sharpe}<div className="muted">{e.pf}</div></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        ) : (
          <div className="card"><div className="empty-state">正在加载系统规则手册...</div></div>
        )
      )}
    </div>
  );
}
