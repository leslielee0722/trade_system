import { Bell, BookOpen, KeyRound, Sliders } from "lucide-react";
import type { DisplayTimezone, PositionsView, SettingsPageState } from "../types/navigation";

export function PositionsTabs({
  view,
  pending,
  onNavigate,
  live,
}: {
  view: PositionsView;
  pending: number;
  onNavigate: (view: PositionsView) => void;
  live?: boolean;
}) {
  return (
    <div className="segment view-tabs" role="group" aria-label="持仓与订单分区">
      {(
        [
          ["positions", "持仓概况"],
          ["activity", live ? "实盘执行" : "模拟执行"],
          ["orders", "OKX 委托"],
        ] as const
      ).map(([id, label]) => (
        <button
          key={id}
          aria-pressed={view === id}
          onClick={() => {
            if (view !== id) onNavigate(id);
          }}
        >
          {label}
          {id === "orders" && pending > 0 && " (" + pending + ")"}
        </button>
      ))}
    </div>
  );
}

export function SettingsTabs({
  state,
  setState,
}: {
  state: SettingsPageState;
  setState: (state: SettingsPageState) => void;
}) {
  return (
    <div className="segment settings-tabs" role="group" aria-label="持久配置分区">
      <button
        type="button"
        aria-pressed={state.subTab === "connection"}
        onClick={() => setState({ subTab: "connection" })}
      >
        <KeyRound size={14} /> 账户连接
      </button>
      <button
        type="button"
        aria-pressed={state.subTab === "automation"}
        onClick={() => setState({ subTab: "automation" })}
      >
        <Sliders size={14} /> 自动交易
      </button>
      <button
        type="button"
        aria-pressed={state.subTab === "notifications"}
        onClick={() => setState({ subTab: "notifications" })}
      >
        <Bell size={14} /> 通知与扫描
      </button>
      <button
        type="button"
        aria-pressed={state.subTab === "audit_rules"}
        onClick={() => setState({ subTab: "audit_rules" })}
      >
        <BookOpen size={14} /> 变更记录
      </button>
    </div>
  );
}

export function DisplayPreferences({
  tz,
  onChangeTz,
  pushOnScan,
  onChangePushOnScan,
}: {
  tz: DisplayTimezone;
  onChangeTz: (tz: DisplayTimezone) => void;
  pushOnScan?: boolean;
  onChangePushOnScan?: (on: boolean) => void;
}) {
  return (
    <details className="panel-disclosure" aria-label="临时会话参数">
      <summary>
        界面偏好 · {tz === "Asia/Shanghai" ? "北京时间" : "UTC"}
        {onChangePushOnScan && (pushOnScan ? " · 手动扫描推送" : " · 手动扫描不推送")}
      </summary>
      <div className="between" style={{ marginBottom: 10 }}>
        <div>
          <h2>临时会话参数</h2>
          <small>切换账户时保留时区，市场收盘日按各自日历显示。</small>
        </div>
        <span className="chip amber">不写服务端</span>
      </div>

      <div className="grid-2">
        <div className="record-card">
          <div className="between">
            <div>
              <strong>界面操作时间显示时区</strong>
              <div className="muted" style={{ fontSize: 12.5 }}>
                仅影响当前浏览器的时间显示。
              </div>
            </div>
            <div className="segment" role="group" aria-label="切换操作时区">
              <button
                type="button"
                aria-pressed={tz === "Asia/Shanghai"}
                onClick={() => onChangeTz("Asia/Shanghai")}
              >
                北京时间 (UTC+8)
              </button>
              <button type="button" aria-pressed={tz === "UTC"} onClick={() => onChangeTz("UTC")}>
                UTC
              </button>
            </div>
          </div>
        </div>

        {onChangePushOnScan && (
          <div className="record-card">
            <div className="between">
              <div>
                <strong>手动「刷新行情并扫描」同步推送选项</strong>
                <div className="muted" style={{ fontSize: 12.5 }}>
                  仅在手动扫描时生效。更新状态和切换页面不会推送。
                </div>
              </div>
              <label style={{ display: "inline-flex", alignItems: "center", gap: 6, fontSize: 13 }}>
                <input
                  type="checkbox"
                  checked={pushOnScan}
                  onChange={(e) => onChangePushOnScan(e.target.checked)}
                />
                {pushOnScan ? "已勾选推送" : "默认不推送"}
              </label>
            </div>
          </div>
        )}
      </div>
    </details>
  );
}
