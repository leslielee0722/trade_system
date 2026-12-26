import { displayCode, workerReason } from "../utils/labels";
import { useEffect, useLayoutEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  Bell,
  BookOpen,
  CheckCircle2,
  KeyRound,
  Play,
  RefreshCw,
  Save,
  Sliders,
} from "lucide-react";
import {
  api,
  type DashboardPayload,
  type FrameworkConfig,
  type Market,
  type OKXAutoConfig,
  type OKXConfigSummary,
  type SystemLogicPayload,
  type WebhookConfig,
} from "../api";
import { OperationalBanner } from "../components/OperationalBanner";
import { TimeText } from "../components/TimeText";
import type {
  CrossPageContext,
  DisplayTimezone,
  PrimaryPage,
  SettingsPageState,
  SnapshotLoadState,
} from "../types/navigation";
import type { OperationalEventsSummary } from "../utils/events";
import { MARKET_LABELS } from "../utils/format";

interface Props {
  data: DashboardPayload;
  events: OperationalEventsSummary;
  snapshotState: SnapshotLoadState;
  tz: DisplayTimezone;
  onChangeTz: (tz: DisplayTimezone) => void;
  pushOnScan: boolean;
  onChangePushOnScan: (v: boolean) => void;
  authInfo: { auth_enabled: boolean; username: string | null };
  state: SettingsPageState;
  setState: React.Dispatch<React.SetStateAction<SettingsPageState>>;
  onNavigate: (page: PrimaryPage, ctx?: CrossPageContext) => void;
  onDirtyChange: (changed: boolean) => void;
  onRefresh: (refreshOkx?: boolean) => void;
  onRetrySnapshot: () => void;
  onToast: (msg: string, isError?: boolean) => void;
}

interface DiffEntry {
  field: string;
  before: string;
  after: string;
}

interface FormSaveFeedback {
  status: "IDLE" | "SAVING" | "VERIFIED" | "UNAPPLIED";
  message: string;
  at?: string;
}

function maskSecretInput(raw: string) {
  return raw === "********" ? "已保存（已脱敏）" : "已填写（已脱敏）";
}

const autoDraft = (config?: OKXAutoConfig) => ({
    enabled: config?.enabled ?? false,
    min_tier: config?.min_tier ?? "MEDIUM",
    max_positions: config?.max_positions ?? 4,
    max_daily_orders: config?.max_daily_orders ?? 4,
    max_leverage: config?.max_leverage ?? 15,
    risk_per_trade_pct: config?.risk_per_trade_pct ?? 0.008,
    auto_pyramiding: config?.auto_pyramiding ?? true,
    allowed_markets: config?.allowed_markets ?? ["BTC", "US_STOCK", "COMMODITY"],
  });

const hookDraft = (config?: WebhookConfig): WebhookConfig => ({
  enabled: config?.enabled ?? false,
  quiet_routine_noise: config?.quiet_routine_noise ?? true,
  scan_interval_minutes: config?.scan_interval_minutes ?? 60,
  wecom_url: config?.wecom_url ?? "",
  serverchan_key: config?.serverchan_key ?? "",
  pushplus_token: config?.pushplus_token ?? "",
});

const inRange = (n: number, min: number, max: number) => Number.isFinite(n) && n >= min && n <= max;
const validCount = (n: number, min: number, max: number) => Number.isInteger(n) && inRange(n, min, max);

export function SettingsPage({
  data,
  events,
  snapshotState,
  tz,
  onChangeTz,
  pushOnScan,
  onChangePushOnScan,
  authInfo,
  state,
  setState,
  onNavigate,
  onRefresh,
  onDirtyChange,
  onRetrySnapshot,
  onToast,
}: Props) {
  const isLost = snapshotState === "STALE_LOST";
  const [busy, setBusy] = useState(false);

  // Confirmed server baselines (updated on initial load and after verified read-back)
  const [okxBaseline, setOkxBaseline] = useState<OKXConfigSummary | undefined>(data.okx_config);
  const [autoBaseline, setAutoBaseline] = useState(() => autoDraft(data.okx_auto));
  const [fwBaseline, setFwBaseline] = useState<FrameworkConfig | undefined>(data.framework_config);
  const [whBaseline, setWhBaseline] = useState(() => hookDraft(data.webhooks));

  // 1. OKX Connection Draft
  const [apiKey, setApiKey] = useState("");
  const [apiSecret, setApiSecret] = useState("");
  const [passphrase, setPassphrase] = useState("");
  const simulated = true;
  const [proxyUrl, setProxyUrl] = useState(data.okx_config?.proxy_url ?? "");
  const [tdMode, setTdMode] = useState<"cross" | "isolated">(data.okx_config?.td_mode ?? "cross");
  const [okxFeedback, setOkxFeedback] = useState<FormSaveFeedback>({ status: "IDLE", message: "" });

  // 2. Auto-Trading Draft
  const [autoCfg, setAutoCfg] = useState(() => autoDraft(data.okx_auto));
  const [confirmAutoReenable, setConfirmAutoReenable] = useState(false);
  const [autoFeedback, setAutoFeedback] = useState<FormSaveFeedback>({ status: "IDLE", message: "" });

  // 3. Framework Rules Draft
  const [exitMode, setExitMode] = useState<"MA20_TRAILING" | "FIXED_2R">(
    data.framework_config?.exit_mode ?? "MA20_TRAILING"
  );
  const [enablePyr, setEnablePyr] = useState(data.framework_config?.enable_pyramiding ?? true);
  const [enableCorrUs, setEnableCorrUs] = useState(
    data.framework_config?.enable_correlated_us_cap ?? true
  );
  const [enableUsVol, setEnableUsVol] = useState(
    data.framework_config?.enable_us_volume_confirm ?? true
  );
  const [maxGapAtr, setMaxGapAtr] = useState(String(data.framework_config?.max_entry_gap_atr ?? 0.5));
  const [fwFeedback, setFwFeedback] = useState<FormSaveFeedback>({ status: "IDLE", message: "" });

  // 4. Webhooks Draft
  const [wh, setWh] = useState(() => hookDraft(data.webhooks));
  const [whFeedback, setWhFeedback] = useState<FormSaveFeedback>({ status: "IDLE", message: "" });

  // Server-queryable Config Audit History, System Logic & Infrastructure Health
  const [auditLogs, setAuditLogs] = useState<any[]>([]);
  const [auditHash, setAuditHash] = useState<string>("");
  const [auditLoading, setAuditLoading] = useState(false);
  const [logic, setLogic] = useState<SystemLogicPayload | null>(null);
  const [infraStatus, setInfraStatus] = useState<{
    worker?: any;
    funding?: any;
    fx?: any;
    backup?: any;
    usCash?: any;
  }>({});

  useEffect(() => {
    if (isLost) return;
    let active = true;
    const refresh = () => Promise.all([
      api.getWorkerStatus().catch(() => null),
      api.getFundingStatus().catch(() => null),
      api.getFXStatus().catch(() => null),
      api.getBackupStatus().catch(() => null),
      api.getUSCashBrokerStatus().catch(() => null),
    ]).then(([worker, funding, fx, backup, usCash]) => {
      if (active) setInfraStatus({ worker, funding, fx, backup, usCash });
    });
    let pending = false;
    const refreshVisible = () => {
      if (document.hidden || pending || !navigator.onLine) return;
      pending = true;
      void refresh().finally(() => { pending = false; });
    };
    refreshVisible();
    const timer = window.setInterval(refreshVisible, 60_000);
    document.addEventListener("visibilitychange", refreshVisible);
    return () => {
      active = false;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", refreshVisible);
    };
  }, [isLost]);

  const loadConfigAudit = async () => {
    if (isLost) return;
    setAuditLoading(true);
    try {
      const res = await api.getConfigAudit(30);
      setAuditLogs(res?.changes || []);
      setAuditHash(res?.config_hash || "");
    } catch {
      // Keep existing list if audit endpoint fails
    } finally {
      setAuditLoading(false);
    }
  };

  useEffect(() => {
    if (state.subTab === "audit_rules" && !isLost) {
      void loadConfigAudit();
      if (!logic) {
        api.getSystemLogic().then(setLogic).catch(() => {});
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.subTab, isLost]);

  // Compute Redacted Pre-Save Diffs (Never exposes raw secrets!)
  const okxDiffs = useMemo<DiffEntry[]>(() => {
    const diffs: DiffEntry[] = [];
    const baseSim = okxBaseline?.simulated ?? true;
    const baseTd = okxBaseline?.td_mode ?? "cross";
    const baseProxy = okxBaseline?.proxy_url ?? "";
    if (simulated !== baseSim) {
      diffs.push({
        field: "交易环境 (simulated)",
        before: baseSim ? "OKX 模拟盘" : "OKX 实盘",
        after: simulated ? "OKX 模拟盘" : "OKX 实盘（保存后自动关闭自动交易）",
      });
    }
    if (tdMode !== baseTd) {
      diffs.push({ field: "保证金模式", before: baseTd, after: tdMode });
    }
    if (apiKey.trim()) {
      diffs.push({
        field: "OKX API Key",
        before: okxBaseline?.api_key_masked || "未配置",
        after: maskSecretInput(apiKey),
      });
    }
    if (apiSecret.trim()) {
      diffs.push({
        field: "OKX Secret Key",
        before: okxBaseline?.has_secret ? "已保存（已脱敏）" : "未配置",
        after: maskSecretInput(apiSecret),
      });
    }
    if (passphrase.trim()) {
      diffs.push({
        field: "OKX Passphrase",
        before: okxBaseline?.has_passphrase ? "已保存（已脱敏）" : "未配置",
        after: maskSecretInput(passphrase),
      });
    }
    if (proxyUrl.trim() !== baseProxy) {
      diffs.push({
        field: "代理地址",
        before: baseProxy ? maskSecretInput(baseProxy) : "未设置",
        after: proxyUrl.trim() ? maskSecretInput(proxyUrl) : "清空代理",
      });
    }
    return diffs;
  }, [okxBaseline, simulated, tdMode, apiKey, apiSecret, passphrase, proxyUrl]);

  const autoDiffs = useMemo<DiffEntry[]>(() => {
    const diffs: DiffEntry[] = [];
    if (autoCfg.enabled !== autoBaseline.enabled) {
      diffs.push({
        field: "定时自动交易开关",
        before: autoBaseline.enabled ? "开启" : "关闭",
        after: autoCfg.enabled ? "开启" : "关闭",
      });
    }
    if (autoCfg.max_positions !== autoBaseline.max_positions) {
      diffs.push({
        field: "最大同时持仓数",
        before: String(autoBaseline.max_positions),
        after: String(autoCfg.max_positions),
      });
    }
    if (autoCfg.max_daily_orders !== autoBaseline.max_daily_orders) {
      diffs.push({
        field: "单日最大自动单数",
        before: String(autoBaseline.max_daily_orders),
        after: String(autoCfg.max_daily_orders),
      });
    }
    if (autoCfg.max_leverage !== autoBaseline.max_leverage) {
      diffs.push({
        field: "自动最大杠杆",
        before: `${autoBaseline.max_leverage}x`,
        after: `${autoCfg.max_leverage}x`,
      });
    }
    if (Number(autoCfg.risk_per_trade_pct) !== Number(autoBaseline.risk_per_trade_pct)) {
      diffs.push({
        field: "单笔首仓风险比例",
        before: String(autoBaseline.risk_per_trade_pct),
        after: String(autoCfg.risk_per_trade_pct),
      });
    }
    if (autoCfg.auto_pyramiding !== autoBaseline.auto_pyramiding) {
      diffs.push({
        field: "自动正金字塔加仓",
        before: autoBaseline.auto_pyramiding ? "开启" : "关闭",
        after: autoCfg.auto_pyramiding ? "开启" : "关闭",
      });
    }
    return diffs;
  }, [autoBaseline, autoCfg]);

  const fwDiffs = useMemo<DiffEntry[]>(() => {
    const diffs: DiffEntry[] = [];
    if (exitMode !== (fwBaseline?.exit_mode ?? "MA20_TRAILING")) {
      diffs.push({ field: "趋势离场模式", before: displayCode(fwBaseline?.exit_mode ?? "MA20_TRAILING"), after: displayCode(exitMode) });
    }
    if (enablePyr !== (fwBaseline?.enable_pyramiding ?? true)) {
      diffs.push({
        field: "正金字塔加仓",
        before: (fwBaseline?.enable_pyramiding ?? true) ? "开启" : "关闭",
        after: enablePyr ? "开启" : "关闭",
      });
    }
    if (enableCorrUs !== (fwBaseline?.enable_correlated_us_cap ?? true)) {
      diffs.push({
        field: "美股相关性上限保护",
        before: (fwBaseline?.enable_correlated_us_cap ?? true) ? "开启" : "关闭",
        after: enableCorrUs ? "开启" : "关闭",
      });
    }
    if (enableUsVol !== (fwBaseline?.enable_us_volume_confirm ?? true)) {
      diffs.push({
        field: "突破放量确认",
        before: (fwBaseline?.enable_us_volume_confirm ?? true) ? "开启" : "关闭",
        after: enableUsVol ? "开启" : "关闭",
      });
    }
    const nextGap = Number(maxGapAtr);
    if (!maxGapAtr || nextGap !== (fwBaseline?.max_entry_gap_atr ?? 0.5)) {
      diffs.push({
        field: "开盘跳空拒单上限 (ATR)",
        before: String(fwBaseline?.max_entry_gap_atr ?? 0.5),
        after: maxGapAtr || "尚未填写",
      });
    }
    return diffs;
  }, [fwBaseline, exitMode, enablePyr, enableCorrUs, enableUsVol, maxGapAtr]);

  const whDiffs = useMemo<DiffEntry[]>(() => {
    const diffs: DiffEntry[] = [];
    if (wh.enabled !== whBaseline.enabled) {
      diffs.push({
        field: "外部微信推送开关",
        before: whBaseline.enabled ? "已启用" : "关闭",
        after: wh.enabled ? "已启用" : "关闭",
      });
    }
    if (wh.quiet_routine_noise !== whBaseline.quiet_routine_noise) {
      diffs.push({
        field: "仅推送紧急预警与简报",
        before: whBaseline.quiet_routine_noise ? "开启" : "关闭",
        after: wh.quiet_routine_noise ? "开启" : "关闭",
      });
    }
    if (wh.scan_interval_minutes !== whBaseline.scan_interval_minutes) {
      diffs.push({
        field: "定时扫描间隔（分钟）",
        before: `${whBaseline.scan_interval_minutes} 分钟`,
        after: `${wh.scan_interval_minutes} 分钟`,
      });
    }
    const checkSecretChannel = (label: string, beforeVal: string, afterVal: string) => {
      if (afterVal !== beforeVal) {
        diffs.push({
          field: label,
          before: beforeVal ? maskSecretInput(beforeVal) : "未配置",
          after: afterVal.trim() ? maskSecretInput(afterVal) : "清空通道密钥",
        });
      }
    };
    checkSecretChannel("企业微信 Webhook", whBaseline.wecom_url, wh.wecom_url);
    checkSecretChannel("Server酱 推送密钥（SendKey）", whBaseline.serverchan_key, wh.serverchan_key);
    checkSecretChannel("PushPlus Token", whBaseline.pushplus_token, wh.pushplus_token);
    return diffs;
  }, [wh, whBaseline]);

  const pendingSections = [
    okxDiffs.length && "账户连接", autoDiffs.length && "自动交易",
    fwDiffs.length && "策略配置", whDiffs.length && "通知与扫描",
  ].filter(Boolean);
  const dirty = pendingSections.length > 0;
  useLayoutEffect(() => {
    onDirtyChange(dirty);
    if (!dirty) return;
    const preventLoss = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = true;
    };
    window.addEventListener("beforeunload", preventLoss);
    return () => {
      onDirtyChange(false);
      window.removeEventListener("beforeunload", preventLoss);
    };
  }, [dirty, onDirtyChange]);

  const intervalValid = validCount(wh.scan_interval_minutes, 5, 1440);
  const gapValid = Boolean(maxGapAtr.trim()) && inRange(Number(maxGapAtr), 0, 3);
  const autoValid = validCount(autoCfg.max_positions, 1, 20) && validCount(autoCfg.max_daily_orders, 1, 30) &&
    inRange(autoCfg.max_leverage, 1, 15) && inRange(autoCfg.risk_per_trade_pct, 0.001, 0.03);
  const autoNeedsConfirmation = autoCfg.enabled && (!autoBaseline.enabled || !data.okx_auto?.enabled);
  const autoBlocked = autoCfg.enabled && (!data.okx_config?.simulated || !events.effectiveOkxAllowed);

  useEffect(() => {
    if (!autoNeedsConfirmation || autoBlocked) setConfirmAutoReenable(false);
  }, [autoNeedsConfirmation, autoBlocked]);

  // Save + Read-Back Confirmation + Failure Input Retention Handlers
  const saveOkx = async () => {
    if (busy || isLost || !okxDiffs.length) return;
    if (!window.confirm("确认保存 OKX " + (simulated ? "模拟盘" : "实盘（真实资金）") +
      "连接配置？保存后将关闭自动交易，并要求重新对账。")) return;
    setBusy(true);
    setOkxFeedback({ status: "SAVING", message: "正在保存并回读确认..." });
    try {
      await api.saveOKXConfig({
        api_key: apiKey.trim() || undefined,
        api_secret: apiSecret.trim() || undefined,
        passphrase: passphrase.trim() || undefined,
        simulated,
        proxy_url: proxyUrl.trim(),
        td_mode: tdMode,
      });
      // Read-back verification!
      const readback = await api.getOKXConfig();
      if (readback.simulated !== simulated || readback.td_mode !== tdMode ||
          Boolean(readback.proxy_url) !== Boolean(proxyUrl.trim()) ||
          (apiKey.trim() && !readback.api_key_masked) || (apiSecret.trim() && !readback.has_secret) ||
          (passphrase.trim() && !readback.has_passphrase)) {
        throw new Error("回读校验不一致：连接参数或密钥配置状态与提交值不符");
      }
      setOkxBaseline(readback);
      setAutoBaseline(prev => ({ ...prev, enabled: false }));
      setAutoCfg(prev => ({ ...prev, enabled: false }));
      setConfirmAutoReenable(false);
      setApiKey("");
      setApiSecret("");
      setPassphrase("");
      setProxyUrl(readback.proxy_url ?? "");
      setOkxFeedback({
        status: "VERIFIED",
        message: `已核对环境、保证金模式和密钥配置状态，连接需单独测试（${readback.simulated ? "模拟盘" : "实盘"} · ${readback.td_mode}）`,
        at: new Date().toISOString(),
      });
      onToast("OKX 连接配置已保存，自动交易已关闭，请重新对账");
      onRefresh(true);
    } catch (e: any) {
      const msg = e?.message || "保存失败";
      setOkxFeedback({
        status: "UNAPPLIED",
        message: `无法确认是否已生效，已保留输入，请先核对：${msg}`,
        at: new Date().toISOString(),
      });
      onToast(`保存结果待核验：${msg}`, true);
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
      onRefresh(true);
    } catch (e: any) {
      onToast(e?.message || "OKX 连通测试失败", true);
    } finally {
      setBusy(false);
    }
  };

  const saveAuto = async () => {
    if (busy || isLost || autoBlocked || !autoValid || !autoDiffs.length) return;
    if (autoNeedsConfirmation && !confirmAutoReenable) {
      setAutoFeedback({
        status: "UNAPPLIED",
        message: "未生效：开启自动交易前请先勾选下方对账核实确认框（已保留当前输入）",
      });
      onToast("请先勾选确认开启模拟盘自动执行", true);
      return;
    }
    setBusy(true);
    setAutoFeedback({ status: "SAVING", message: "正在保存并回读确认..." });
    try {
      await api.saveOKXAuto(autoCfg);
      const readback = await api.getOKXAuto();
      if (
        readback.config.enabled !== autoCfg.enabled ||
        readback.config.max_positions !== autoCfg.max_positions ||
        readback.config.max_daily_orders !== autoCfg.max_daily_orders ||
        readback.config.max_leverage !== autoCfg.max_leverage ||
        readback.config.risk_per_trade_pct !== autoCfg.risk_per_trade_pct ||
        readback.config.auto_pyramiding !== autoCfg.auto_pyramiding ||
        readback.config.min_tier !== autoCfg.min_tier ||
        JSON.stringify([...readback.config.allowed_markets].sort()) !== JSON.stringify([...autoCfg.allowed_markets].sort())
      ) {
        throw new Error("回读确认不一致：服务端自动交易配置未更新为提交值");
      }
      setAutoBaseline(autoDraft(readback.config));
      setConfirmAutoReenable(false);
      setAutoFeedback({
        status: "VERIFIED",
        message: `已保存并回读确认生效（自动交易：${readback.config.enabled ? "开启" : "关闭"}）`,
        at: new Date().toISOString(),
      });
      onToast("自动交易配置已保存并回读确认");
      onRefresh();
    } catch (e: any) {
      const msg = e?.message || "保存自动交易配置失败";
      setAutoFeedback({
        status: "UNAPPLIED",
        message: `无法确认是否已生效，已保留输入，请先核对：${msg}`,
        at: new Date().toISOString(),
      });
      onToast(`保存结果待核验：${msg}`, true);
    } finally {
      setBusy(false);
    }
  };

  const runAutoOnce = async () => {
    if (busy || isLost || !data.okx_config?.simulated ||
      !window.confirm("按服务端已保存的配置执行一轮 OKX 模拟盘自动交易？本轮可能产生模拟委托并推送通知。")) return;
    setBusy(true);
    try {
      const r = await api.runOKXAuto(false);
      onToast(
        `模拟盘本轮执行结果：${displayCode(r.status)} · ${r.message}`,
        r.status.includes("FAIL") || r.status.includes("BLOCK")
      );
      onRefresh(true);
    } catch (e: any) {
      onToast(e?.message || "执行自动检查失败", true);
    } finally {
      setBusy(false);
    }
  };

  const saveFw = async () => {
    if (busy || isLost || !gapValid || !fwDiffs.length || !data.framework_config) return;
    if (!window.confirm("确认保存策略配置？系统将清除上次扫描结果。存在持仓时可能触发安全锁，请在保存后核对风控状态。")) return;
    const nextGap = Number(maxGapAtr);
    setBusy(true);
    setFwFeedback({ status: "SAVING", message: "正在保存策略规则并回读确认..." });
    try {
      await api.updateFrameworkConfig({
        exit_mode: exitMode,
        enable_pyramiding: enablePyr,
        enable_correlated_us_cap: enableCorrUs,
        enable_us_volume_confirm: enableUsVol,
        max_entry_gap_atr: nextGap,
      });
      const [readback, auditRes] = await Promise.all([
        api.getFrameworkConfig(),
        api.getConfigAudit(30).catch(() => null),
      ]);
      if (readback.exit_mode !== exitMode || readback.enable_pyramiding !== enablePyr ||
          readback.enable_correlated_us_cap !== enableCorrUs || readback.enable_us_volume_confirm !== enableUsVol ||
          readback.max_entry_gap_atr !== nextGap) {
        throw new Error("回读确认不一致：服务端策略框架配置与提交值不符");
      }
      setFwBaseline(readback);
      if (auditRes) {
        setAuditLogs(auditRes.changes || []);
        setAuditHash(auditRes.config_hash || "");
      }
      setFwFeedback({
        status: "VERIFIED",
        message: `已保存并回读确认生效${auditRes?.config_hash ? `（新配置哈希 ${auditRes.config_hash}）` : ""}`,
        at: new Date().toISOString(),
      });
      onToast("策略框架参数已保存并完成回读确认");
      onRefresh();
    } catch (e: any) {
      const msg = e?.message || "保存策略参数失败";
      setFwFeedback({
        status: "UNAPPLIED",
        message: `无法确认是否已生效，已保留输入，请先核对：${msg}`,
        at: new Date().toISOString(),
      });
      onToast(`保存结果待核验：${msg}`, true);
    } finally {
      setBusy(false);
    }
  };

  const saveWh = async () => {
    if (busy || isLost || !intervalValid || !whDiffs.length || !data.webhooks) return;
    const clearing = whDiffs.filter(d => d.after === "清空通道密钥").map(d => d.field);
    if (clearing.length && !window.confirm("确认清除已保存的" + clearing.join("、") + "？清除后对应通道将无法推送通知。")) return;
    setBusy(true);
    setWhFeedback({ status: "SAVING", message: "正在保存通知配置并回读确认..." });
    try {
      await api.saveWebhooks(wh);
      // Read back from read-only snapshot to confirm persisted redacted webhook config
      const snap = await api.getSnapshot(false);
      if (
        snap.webhooks.enabled !== wh.enabled ||
        snap.webhooks.scan_interval_minutes !== wh.scan_interval_minutes ||
        (snap.webhooks.quiet_routine_noise ?? true) !== wh.quiet_routine_noise ||
        (["wecom_url", "serverchan_key", "pushplus_token"] as const).some(key =>
          Boolean(snap.webhooks[key]) !== Boolean(wh[key].trim()))
      ) {
        throw new Error("回读确认不一致：通知设置或通道配置状态与提交值不符");
      }
      setWh(hookDraft(snap.webhooks));
      setWhBaseline(hookDraft(snap.webhooks));
      setWhFeedback({
        status: "VERIFIED",
        message: `已保存并回读确认生效（外部通知：${snap.webhooks.enabled ? "启用" : "关闭"} · 间隔 ${snap.webhooks.scan_interval_minutes} 分钟）`,
        at: new Date().toISOString(),
      });
      onToast("微信通知与扫描间隔已保存并回读确认");
      onRefresh();
    } catch (e: any) {
      const msg = e?.message || "保存通知配置失败";
      setWhFeedback({
        status: "UNAPPLIED",
        message: `无法确认是否已生效，已保留输入，请先核对：${msg}`,
        at: new Date().toISOString(),
      });
      onToast(`保存结果待核验：${msg}`, true);
    } finally {
      setBusy(false);
    }
  };

  const testWh = async () => {
    setBusy(true);
    try {
      const r = await api.testWebhooks();
      onToast(
        r.success
          ? `测试消息已送达：${r.delivered_channels.join(", ")}`
          : "未配置有效推送通道或送达失败",
        !r.success
      );
    } catch (e: any) {
      onToast(e?.message || "测试推送失败", true);
    } finally {
      setBusy(false);
    }
  };

  const renderDiffAndFeedback = (diffs: DiffEntry[], feedback: FormSaveFeedback) => (
    <div style={{ display: "grid", gap: 8, marginTop: 12 }}>
      {diffs.length > 0 ? (
        <div className="info-box">
          <div className="between" style={{ marginBottom: 4 }}>
            <strong>保存前脱敏差异预览 ({diffs.length} 项变更)</strong>
            <span className="chip amber">待保存</span>
          </div>
          {diffs.map((d) => (
            <div key={d.field} style={{ fontSize: 12.5 }}>
              • <strong>{d.field}：</strong>
              <span className="muted">{d.before}</span> → <span className="green">{d.after}</span>
            </div>
          ))}
        </div>
      ) : (
        <small>当前没有待保存的修改。</small>
      )}

      {feedback.status === "VERIFIED" && !diffs.length && (
        <div className="ok-box between" role="status">
          <span className="row" style={{ gap: 6 }}>
            <CheckCircle2 size={15} /> {feedback.message}
          </span>
          {feedback.at && <TimeText value={feedback.at} tz={tz} />}
        </div>
      )}

      {feedback.status === "UNAPPLIED" && (
        <div className="blocker-box between" role="alert">
          <span className="row" style={{ gap: 6 }}>
            <AlertTriangle size={15} />
            <span className="chip red">待核验</span>
            <span>{feedback.message}</span>
          </span>
          {feedback.at && <TimeText value={feedback.at} tz={tz} />}
        </div>
      )}
    </div>
  );

  const perm = data.execution_permission;
  const backup = infraStatus.backup;
  const backupIssue = isLost || backup === null ? "备份状态暂无法核实"
    : !backup ? ""
    : !backup.encryption_configured ? "未配置加密密钥，定时备份无法运行"
    : backup.last_job_status === "FAILED" ? "最近一次定时备份失败，请检查后台任务"
    : !backup.encrypted_file_present ? "尚未找到加密备份文件"
    : backup.checksum_ok === false ? "备份文件校验失败，请检查密文和备份清单"
    : !backup.fresh ? "加密备份已超过 26 小时或时间异常"
    : backup.credit_account_present && !backup.latest_bundle?.credit_paper_included ? "最近备份未包含 A 股模拟账户"
    : backup.last_job_status === "DEGRADED" ? "本地备份已保存，异地同步失败"
    : "";

  return (
    <div className="stack">
      {isLost && (
        <OperationalBanner
          banner={events.banner}
          currentPage="settings"
          onNavigate={onNavigate}
          onRetrySnapshot={onRetrySnapshot}
        />
      )}

      {/* 1. First-Screen Overview: Environment, Permissions, Switches & Configuration Scope */}
      {backupIssue && (
        <div className="blocker-box" role="alert">
          <strong>账本备份</strong>　{backupIssue}
        </div>
      )}
      <details className="panel-disclosure" open={isLost || Boolean(data.worker_health?.present && !data.worker_health.healthy)}>
        <summary>账户权限、后台运行与配置说明 · {isLost ? "待核验" : data.okx_auto?.enabled ? "自动交易开启" : "自动交易关闭"}</summary>
      <div className="grid-2">
        <section className="panel" aria-label="账户与权限概览">
          <h2 style={{ marginBottom: 10 }}>账户环境、权限与开关状态</h2>
          <div className="queue-list">
            <div className="queue-item">
              <div className="queue-item-main">
                <b>OKX 交易通道环境</b>
                <small>
                  {isLost
                    ? "快照失联期间不展示缓存连接结论"
                    : data.okx_config?.configured
                    ? `已配置脱敏 Key ${data.okx_config.api_key_masked} · 不展示任何明文密钥`
                    : "尚未配置 OKX API 密钥（仅维护本地账本）"}
                </small>
              </div>
              <span
                className={`chip ${
                  isLost
                    ? "amber"
                    : data.okx_config?.configured
                    ? data.okx_config.simulated
                      ? "blue"
                      : "red"
                    : ""
                }`}
              >
                {isLost
                  ? "待核验"
                  : data.okx_config?.configured
                  ? data.okx_config.simulated
                    ? "OKX 模拟盘"
                    : "OKX 实盘"
                  : "未配置"}
              </span>
            </div>

            <div className="queue-item">
              <div className="queue-item-main">
                <b>当前身份与账户增仓许可</b>
                <small>
                  登录身份：{authInfo.auth_enabled ? authInfo.username || "已认证会话" : "本地操作员"} ·
                  通道已连接与账户受限可同时存在
                </small>
              </div>
              <span className={`chip ${isLost ? "amber" : events.effectiveOkxAllowed ? "green" : "red"}`}>
                {isLost ? "待核验" : events.effectiveOkxAllowed ? "允许增仓" : "增仓受限"}
              </span>
            </div>

            <div className="queue-item">
              <div className="queue-item-main">
                <b>自动交易与外部通知开关</b>
                <small>自动交易独立于连接状态；外部通知配置开关与实际送达分别核实</small>
              </div>
              <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
                <span className={`chip ${isLost ? "amber" : data.okx_auto?.enabled ? "green" : ""}`}>
                  自动交易: {isLost ? "待核验" : data.okx_auto?.enabled ? "开启" : "关闭"}
                </span>
                <span className={`chip ${isLost ? "amber" : data.webhooks?.enabled ? "green" : ""}`}>
                  通知: {isLost ? "待核验" : data.webhooks?.enabled ? "已启用" : "关闭"}
                </span>
              </div>
            </div>

            {!backupIssue && backup?.latest_bundle && (
              <div className="queue-item">
                <div className="queue-item-main">
                  <b>最近加密备份</b>
                  <small>
                    <TimeText value={backup.latest_bundle.created_at_utc} tz={tz} />
                    {backup.latest_bundle.credit_paper_included && " · 含 A 股模拟账户"}
                    {backup.latest_bundle.offsite_status === "OFFSITE_SYNCED" ? " · 已异地同步" : " · 仅本地"}
                  </small>
                </div>
              </div>
            )}
            {(() => {
              const dw = infraStatus.worker?.dedicated_worker || data.worker_health;
              const axes = dw?.axes;
              const sources = dw?.axis_sources;
              const wsInfo = dw?.ws_monitor;
              const chipTone = dw?.present
                ? dw.healthy
                  ? "green"
                  : "red"
                : infraStatus.worker?.web_in_process_scheduler
                ? "blue"
                : "amber";
              const chipText = dw?.present
                ? dw.healthy
                  ? dw.health_grade === "TRANSIENT_LEASE_BUSY"
                    ? "后台在线（等待租约）"
                    : "后台运行正常"
                  : `后台异常（${displayCode(dw.health_grade, "运行降级")}）`
                : infraStatus.worker?.web_in_process_scheduler
                ? "单进程内置调度"
                : "后台待启动";
              return (
                <>
                  <div className="queue-item" data-testid="infra-health-summary">
                    <div className="queue-item-main">
                      <b>后台任务与数据通道</b>
                      <small>
                        汇率 USD/CNY={infraStatus.fx?.rates?.USD ?? "7.20"} ({infraStatus.fx?.source || "默认"}) ·
                        资金费已归档 {infraStatus.funding?.archived_contracts ?? 0} 合约 ·
                        OKX 私有连接 {wsInfo?.all_channels_ready
                          ? "已订阅普通单和条件单"
                          : displayCode(wsInfo?.ws_health_state || wsInfo?.auth_state, "未鉴权")} ·
                        美股现金账户（Alpaca）{infraStatus.usCash?.configured ? "已配置" : "未配置（草稿模式）"}
                      </small>
                      {dw?.present && !dw.healthy && dw?.health_reason && (
                        <small style={{ color: "var(--red)", display: "block", marginTop: 4 }}>
                          尚未恢复的异常　{workerReason(dw.health_reason)}
                        </small>
                      )}
                      {Array.isArray(dw?.recent_resolutions) && dw.recent_resolutions.length > 0 && (
                        <small style={{ display: "block", marginTop: 2, opacity: 0.85 }}>
                          最近恢复任务 {displayCode(dw.recent_resolutions[0].job_name)} → <code>{dw.recent_resolutions[0].resolved_by_run_id}</code>
                          {dw.recent_resolutions[0].original_latency_seconds != null
                            ? `（原始延迟 ${dw.recent_resolutions[0].original_latency_seconds}s）`
                            : ""}
                        </small>
                      )}
                    </div>
                    <span className={`chip ${chipTone}`}>{chipText}</span>
                  </div>
                  {dw?.present && axes && (
                    <div className="queue-item" data-testid="worker-four-axes-summary">
                      <div className="queue-item-main">
                        <b>后台健康检查</b>
                        <small style={{ display: "block", marginTop: 2 }}>
                          进程运行　{axes.process_running ? "正常" : "异常"}
                        </small>
                        <small style={{ display: "block" }}>
                          扫描与恢复　{axes.scan_jobs_healthy ? "正常" : "存在降级或缺口"}
                        </small>
                        <small style={{ display: "block" }}>
                          交易所保护　{axes.protection_effective ? "有效" : displayCode(axes.protection_reason, "未核实")}
                        </small>
                        <small style={{ display: "block" }}>
                          外部告警送达　{displayCode(axes.external_alert_delivered)}
                        </small>
                        {sources && <details className="health-evidence">
                          <summary>查看原始状态与核查依据</summary>
                          <p>状态　{dw.health_reason || "—"}</p>
                          <p>进程　{sources.process_running || "—"}</p>
                          <p>扫描　{sources.scan_jobs_healthy || "—"}</p>
                          <p>保护　{sources.protection_effective || "—"}</p>
                          <p>通知　{sources.external_alert_delivered || "—"}</p>
                        </details>}
                      </div>
                    </div>
                  )}
                </>
              );
            })()}
          </div>
        </section>

        <section className="panel" aria-label="配置生效范围">
          <h2 style={{ marginBottom: 10 }}>配置生效范围</h2>
          <div className="queue-list">
            <div className="queue-item">
              <div className="queue-item-main">
                <b>临时会话参数（仅当前浏览器页面内存生效）</b>
                <small>包含显示时区、手动扫描推送勾选与各页筛选器；不写入服务端文件或数据库。</small>
              </div>
              <span className="chip amber">临时会话</span>
            </div>
            <div className="queue-item">
              <div className="queue-item-main">
                <b>持久服务端配置（.env / SQLite 配置库）</b>
                <small>
                  OKX 密钥写入服务端 <code>.env</code>；自动交易、通知与策略框架覆盖项写入 SQLite（仓库基础 YAML 保持受控）。持仓期间修改策略规则会自动触发禁止新开仓安全锁。
                </small>
              </div>
              <span className="chip blue">持久生效</span>
            </div>
          </div>

          <details>
            <summary>查看配置变更前核对清单</summary>
            <p style={{ marginTop: 6 }}>
              先核对原值、新值和目标环境，再检查未确认委托、待退出持仓和保护缺口。保存后请查看回读结果。若显示「待核验」，请先核对服务端状态，避免重复提交。
            </p>
          </details>
        </section>
      </div>

      </details>

      {/* 2. Temporary Session Parameters Box (Explicitly separated from persistent server configs!) */}
      <details className="panel-disclosure" aria-label="临时会话参数">
        <summary>界面与扫描偏好 · {tz === "Asia/Shanghai" ? "北京时间" : "UTC"} · {pushOnScan ? "手动扫描推送" : "手动扫描不推送"}</summary>
        <div className="between" style={{ marginBottom: 10 }}>
          <div>
            <h2>临时会话参数</h2>
            <small>仅在当前网页会话内立即生效，绝不触发服务端配置写入</small>
          </div>
          <span className="chip amber">不写服务端</span>
        </div>

        <div className="grid-2">
          <div className="record-card">
            <div className="between">
              <div>
                <strong>界面操作时间显示时区</strong>
                <div className="muted" style={{ fontSize: 12.5 }}>
                  默认北京时间；市场纯收盘日（上海/纽约/UTC）始终保持原日历日期不跨时区换算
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

          <div className="record-card">
            <div className="between">
              <div>
                <strong>手动「刷新行情并扫描」同步推送选项</strong>
                <div className="muted" style={{ fontSize: 12.5 }}>
                  默认关闭；普通打开、轮询、切页和重试只读快照在任何情况下都不会触发扫描或推送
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
        </div>
      </details>

      {/* 3. Persistent Server Configuration Sub-Navigation */}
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

      {dirty && (
        <div role="status" className="settings-dirty">
          <span>尚未保存 · {pendingSections.join("、")}</span>
          <small>切换设置分区会保留输入，离开设置前请保存。</small>
        </div>
      )}
      <fieldset className="settings-forms" disabled={busy}>
      {/* Tab 1: Persistent OKX Connection (.env) & Runtime Version / Cooldown */}
      {state.subTab === "connection" && (
        <div className="grid-2">
          <section className="panel">
            <div className="between" style={{ marginBottom: 10 }}>
              <h2>OKX 接口配置（保存在服务器）</h2>
              <span className="chip blue">持久配置</span>
            </div>
            <div className="info-box" style={{ marginBottom: 12 }}>
              密钥保存在服务端。保存连接配置会关闭自动交易并要求重新对账。存在在途仓位或未确认委托时禁止切换交易账户。
            </div>

            <p>这里只保存 OKX 模拟盘密钥。实盘使用服务端独立密钥，在顶部「模拟盘 ⇄ 实盘」逐笔确认。</p>

            <div className="form-grid">
              <div className="field">
                <label htmlFor="settings-api-key">接口标识（API Key，留空不变）</label>
                <input id="settings-api-key" type="password" autoComplete="new-password"
                  value={apiKey}
                  onChange={(e) => setApiKey(e.target.value)}
                  placeholder={okxBaseline?.api_key_masked || "输入新 API Key"}
                />
              </div>
              <div className="field">
                <label htmlFor="settings-api-secret">接口密钥（Secret Key，留空不变）</label>
                <input id="settings-api-secret"
                  type="password"
                  value={apiSecret}
                  onChange={(e) => setApiSecret(e.target.value)}
                  placeholder={okxBaseline?.has_secret ? "已保存" : "输入接口密钥"}
                />
              </div>
              <div className="field">
                <label htmlFor="settings-passphrase">接口口令（Passphrase，留空不变）</label>
                <input id="settings-passphrase"
                  type="password"
                  value={passphrase}
                  onChange={(e) => setPassphrase(e.target.value)}
                  placeholder={okxBaseline?.has_passphrase ? "已保存" : "输入接口口令"}
                />
              </div>
              <div className="field">
                <label htmlFor="settings-proxy">代理地址（海外主机可留空）</label>
                <input id="settings-proxy"
                  type="password"
                  autoComplete="new-password"
                  value={proxyUrl}
                  onChange={(e) => setProxyUrl(e.target.value)}
                  placeholder="http://127.0.0.1:7890"
                />
              </div>
              <div className="field">
                <label htmlFor="settings-margin">保证金模式</label>
                <select id="settings-margin" value={tdMode} onChange={(e) => setTdMode(e.target.value as "cross" | "isolated")}>
                  <option value="cross">全仓 (cross)</option>
                  <option value="isolated">逐仓 (isolated)</option>
                </select>
              </div>
            </div>

            {renderDiffAndFeedback(okxDiffs, okxFeedback)}

            <div className="row" style={{ gap: 8, marginTop: 14 }}>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy || isLost || !okxDiffs.length}
                onClick={() => void saveOkx()}
              >
                <Save size={13} /> 保存并回读确认
              </button>
              <button type="button" className="btn" disabled={busy || isLost} onClick={() => void testOkx()}>
                测试连通与鉴权
              </button>
            </div>
          </section>

          <details className="panel">
            <summary>高级设置 · 版本与冷静期工具</summary>
            <h2 style={{ marginBottom: 10 }}>部署版本与市场冷静期工具</h2>
            {isLost ? (
              <div className="warn-box">快照失联，无法核验当前部署版本与配置哈希。</div>
            ) : (
              <>
                <div className="metric-row">
                  <span>系统版本</span>
                  <span className="mono">{data.runtime_meta?.version || "未记录"}</span>
                </div>
                <div className="metric-row">
                  <span>生效策略版本</span>
                  <span className="mono">{data.runtime_meta?.rule_version || "—"}</span>
                </div>
                <div className="metric-row">
                  <span>配置哈希 (config_hash)</span>
                  <span className="mono">{data.runtime_meta?.config_hash || "—"}</span>
                </div>
                <div className="metric-row">
                  <span>部署版本</span>
                  <span className="mono">{data.runtime_meta?.deployment_commit || "—"}</span>
                </div>
                <div className="metric-row">
                  <span>运行环境标识</span>
                  <span className="chip blue">{data.runtime_meta?.environment || "paper"}</span>
                </div>
                <div className="metric-row">
                  <span>分市场加仓上限</span>
                  <span className="mono">
                    A股 {data.framework_config?.market_pyramiding?.A_SHARE?.max_adds ?? 0} · 美股{" "}
                    {data.framework_config?.market_pyramiding?.US_STOCK?.max_adds ?? 0} · 大宗{" "}
                    {data.framework_config?.market_pyramiding?.COMMODITY?.max_adds ?? 0} · BTC{" "}
                    {data.framework_config?.market_pyramiding?.BTC?.max_adds ?? 0}
                  </span>
                </div>
              </>
            )}

            <div style={{ marginTop: 14, paddingTop: 12, borderTop: "1px solid var(--line)" }}>
              <small style={{ display: "block", marginBottom: 8 }}>市场连亏冷静期手动重置（持久写入账本）：</small>
              <div className="row" style={{ gap: 6 }}>
                {(["A_SHARE", "US_STOCK", "COMMODITY", "BTC"] as Market[]).map((m) => (
                  <button
                    key={m}
                    type="button"
                    className="btn btn-sm"
                    disabled={busy || isLost}
                    onClick={async () => {
                      if (!window.confirm("确认重置" + MARKET_LABELS[m] + "的冷静期和连亏计数？操作会写入账本。")) return;
                      setBusy(true);
                      try {
                        await api.resetCooldown(m);
                        onToast(`已重置 ${MARKET_LABELS[m]} 冷静期与连亏计数`);
                        onRefresh();
                      } catch (e: any) {
                        onToast(e?.message || "重置冷静期失败", true);
                      } finally {
                        setBusy(false);
                      }
                    }}
                  >
                    重置 {MARKET_LABELS[m]}
                  </button>
                ))}
              </div>
            </div>
          </details>
        </div>
      )}

      {/* Tab 2: Persistent Auto-Trading & Strategy Framework Overrides */}
      {state.subTab === "automation" && (
        <div className="grid-2">
          <section className="panel">
            <div className="between" style={{ marginBottom: 10 }}>
              <h2>OKX 模拟盘自动交易（持久配置）</h2>
              <span className={`chip ${autoBaseline?.enabled ? "green" : ""}`}>
                {isLost || !data.okx_auto ? "状态待核验" : data.okx_auto.enabled ? "当前已开启" : "当前已关闭"}
              </span>
            </div>

            {perm && !events.effectiveOkxAllowed && !isLost && (
              <div className="blocker-box" style={{ marginBottom: 10 }}>
                <strong>账户执行许可待核验，暂不可开启自动交易。</strong>
                {(perm.blocking_reasons || []).map((r, i) => (
                  <div key={i}>• {r}</div>
                ))}
              </div>
            )}

            <div className="form-grid">
              <div className="field">
                <label htmlFor="settings-auto">定时自动交易（仅模拟盘）</label>
                <select id="settings-auto"
                  value={autoCfg.enabled ? "on" : "off"}
                  onChange={(e) => setAutoCfg({ ...autoCfg, enabled: e.target.value === "on" })}
                >
                  <option value="off">关闭</option>
                  <option value="on" disabled={!data.okx_config?.simulated || !events.effectiveOkxAllowed}>
                    开启 · OKX 模拟盘
                  </option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="settings-max-positions">最大同时持仓数</label>
                <input id="settings-max-positions"
                  type="number"
                  min={1}
                  max={20}
                  value={autoCfg.max_positions || ""}
                  onChange={(e) => setAutoCfg({ ...autoCfg, max_positions: Number(e.target.value) })}
                />
              </div>
              <div className="field">
                <label htmlFor="settings-max-orders">单日最大自动单数</label>
                <input id="settings-max-orders"
                  type="number"
                  min={1}
                  max={30}
                  value={autoCfg.max_daily_orders || ""}
                  onChange={(e) => setAutoCfg({ ...autoCfg, max_daily_orders: Number(e.target.value) })}
                />
              </div>
              <div className="field">
                <label htmlFor="settings-leverage">自动最大杠杆 (≤15x)</label>
                <input id="settings-leverage"
                  type="number"
                  min={1}
                  max={15}
                  step="any" value={autoCfg.max_leverage || ""}
                  onChange={(e) => setAutoCfg({ ...autoCfg, max_leverage: Number(e.target.value) })}
                />
              </div>
              <div className="field">
                <label htmlFor="settings-max-risk">单笔首仓风险上限 (0.030 = 3.00%)</label>
                <input id="settings-max-risk"
                  type="number"
                  step="any"
                  min={0.001}
                  max={0.030}
                  value={autoCfg.risk_per_trade_pct || ""}
                  onChange={(e) => setAutoCfg({ ...autoCfg, risk_per_trade_pct: Number(e.target.value) })}
                />
              </div>
              <div className="field">
                <label htmlFor="settings-addon">自动滚仓（4∶2∶1）</label>
                <select id="settings-addon" aria-describedby="addon-explanation"
                  value={autoCfg.auto_pyramiding ? "on" : "off"}
                  onChange={(e) => setAutoCfg({ ...autoCfg, auto_pyramiding: e.target.value === "on" })}
                >
                  <option value="on">开启 · 递减加仓</option>
                  <option value="off">关闭 · 仅首仓</option>
                </select>
              </div>
            </div>
            <small className="addon-explanation" id="addon-explanation">
              {autoCfg.auto_pyramiding
                ? "开启时，OKX 模拟盘的正金字塔规则在 +1.25R 和 +2.50R 分别按初始仓位的 50% 和 25% 加仓，同步收紧保护止损。"
                : "关闭时，仅保留首仓，按 +2.5R 含费保本方案对照。"}
              对账通过后再开启自动交易。实际执行受分市场规则与账户许可限制。
            </small>

            {autoNeedsConfirmation && (
              <label
                className="warn-box"
                style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 10, cursor: "pointer" }}
              >
                <input
                  type="checkbox"
                  checked={confirmAutoReenable}
                  onChange={(e) => setConfirmAutoReenable(e.target.checked)}
                />
                我已核对对账一致、无残留保护缺口，并单独确认开启模拟盘自动执行。
              </label>
            )}

            {!autoValid && <p className="red" role="alert">请核对持仓数（1–20）、每日单数（1–30）、杠杆（1–15）与风险比例（0.001–0.03）。</p>}
            {renderDiffAndFeedback(autoDiffs, autoFeedback)}

            <div className="row" style={{ gap: 8, marginTop: 14 }}>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy || isLost || autoBlocked || !autoValid || !autoDiffs.length || (autoNeedsConfirmation && !confirmAutoReenable)}
                onClick={() => void saveAuto()}
              >
                <Save size={13} /> 保存并回读确认
              </button>
              <button
                type="button"
                className="btn btn-success"
                disabled={busy || isLost || !data.okx_config?.simulated}
                onClick={() => void runAutoOnce()}
              >
                <Play size={13} /> 执行一轮模拟盘自动交易
              </button>
            </div>

            {data.okx_auto?.last_run_at && (
              <small style={{ display: "block", marginTop: 8 }}>
                上次自动运行：<TimeText value={data.okx_auto.last_run_at} tz={tz} /> ·{" "}
                {data.okx_auto.last_summary}
              </small>
            )}
          </section>

          <details className="panel">
            <summary>高级设置 · 策略参数与持仓限制</summary>
            <div className="between" style={{ marginBottom: 10 }}>
              <h2>策略框架覆盖参数（SQLite 持久化 + 审计记录）</h2>
              <span className="chip blue">写入审计表</span>
            </div>
            <small style={{ display: "block", marginBottom: 10 }}>
              持久写入服务端覆盖项并计入 <code>config_audit_log</code>（版本库默认 YAML 文件保持不变）；若存在在途持仓将自动锁定禁止新开仓。
            </small>

            <div className="form-grid">
              <div className="field">
                <label htmlFor="settings-exit">趋势离场模式</label>
                <select id="settings-exit"
                  value={exitMode}
                  onChange={(e) => setExitMode(e.target.value as "MA20_TRAILING" | "FIXED_2R")}
                >
                  <option value="MA20_TRAILING">
                    MA{data.framework_config?.pullback_ma_period ?? 30} 收盘破位跟踪
                  </option>
                  <option value="FIXED_2R">固定 2R 止盈</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="settings-gap-limit">开盘跳空拒单上限 (ATR 倍数)</label>
                <input id="settings-gap-limit"
                  type="number"
                  step="any"
                  min={0}
                  max={3}
                  value={maxGapAtr}
                  onChange={(e) => setMaxGapAtr(e.target.value)}
                />
              </div>
            </div>

            <div style={{ display: "grid", gap: 8, marginTop: 12, fontSize: 13 }}>
              <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
                <input
                  type="checkbox"
                  checked={enableCorrUs}
                  onChange={(e) => setEnableCorrUs(e.target.checked)}
                />
                开启美股同向相关性风险上限保护
              </label>
              <label style={{ display: "flex", gap: 8, alignItems: "center" }}>
                <input
                  type="checkbox"
                  checked={enableUsVol}
                  onChange={(e) => setEnableUsVol(e.target.checked)}
                />
                开启股票突破放量确认（≥1.2× 20日均量）
              </label>
              <details>
                <summary className="muted" style={{ cursor: "pointer" }}>
                  分市场正金字塔滚仓总开关（v3.2 默认开启：美股/大宗/BTC 限加 2 次，A股 0 次）
                </summary>
                <label style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 6 }}>
                  <input
                    type="checkbox"
                    checked={enablePyr}
                    onChange={(e) => setEnablePyr(e.target.checked)}
                  />
                  开启分市场正金字塔 4:2:1 滚仓（PYR2）
                </label>
              </details>
            </div>

            {!gapValid && <p className="red" role="alert">请填写 0 至 3 之间的 ATR 倍数。</p>}
            {renderDiffAndFeedback(fwDiffs, fwFeedback)}

            <div className="row" style={{ gap: 8, marginTop: 14 }}>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy || isLost || !gapValid || !fwDiffs.length || !data.framework_config}
                onClick={() => void saveFw()}
              >
                <Save size={13} /> 保存并回读确认
              </button>
            </div>
          </details>
        </div>
      )}

      {/* Tab 3: Persistent External Notifications & Scheduled Scan Interval */}
      {state.subTab === "notifications" && (
        <section className="panel">
          <div className="between" style={{ marginBottom: 10 }}>
            <div>
              <h2>外部微信通知与后台定时扫描（持久配置）</h2>
              <small>已保存密钥以星号脱敏返回；留空提交会清除对应通道密钥</small>
            </div>
            <span className="chip blue">持久配置</span>
          </div>

          <label style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 8, fontSize: 13 }}>
            <input
              type="checkbox"
              checked={wh.enabled}
              onChange={(e) => setWh({ ...wh, enabled: e.target.checked })}
            />
            启用外部微信告警推送（含对账差异与保护缺口预警；实际送达请用下方测试按钮核实）
          </label>

          <label style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: 12, fontSize: 13 }}>
            <input
              type="checkbox"
              checked={wh.quiet_routine_noise ?? true}
              onChange={(e) => setWh({ ...wh, quiet_routine_noise: e.target.checked })}
            />
            仅实时推送紧急预警，每日 08:10、15:25 定时发送简报，关闭普通提示推送
          </label>

          <div className="form-grid">
            <div className="field">
              <label htmlFor="settings-wecom">企业微信机器人接收地址</label>
              <input id="settings-wecom"
                type="password"
                autoComplete="new-password"
                value={wh.wecom_url}
                onChange={(e) => setWh({ ...wh, wecom_url: e.target.value })}
                placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..."
              />
            </div>
            <div className="field">
              <label htmlFor="settings-sendkey">Server酱 推送密钥（SendKey）</label>
              <input id="settings-sendkey"
                type="password"
                autoComplete="new-password"
                value={wh.serverchan_key}
                onChange={(e) => setWh({ ...wh, serverchan_key: e.target.value })}
              />
            </div>
            <div className="field">
              <label htmlFor="settings-pushplus">PushPlus Token</label>
              <input id="settings-pushplus"
                type="password"
                autoComplete="new-password"
                value={wh.pushplus_token}
                onChange={(e) => setWh({ ...wh, pushplus_token: e.target.value })}
              />
            </div>
            <div className="field">
              <label htmlFor="settings-interval">后台定时扫描间隔（分钟）</label>
              <input id="settings-interval"
                type="number"
                min={5}
                max={1440}
                value={wh.scan_interval_minutes || ""}
                onChange={(e) => setWh({ ...wh, scan_interval_minutes: Number(e.target.value) })}
              />
            </div>
          </div>

          {!intervalValid && <p className="red" role="alert">扫描间隔应为 5 至 1440 之间的整数分钟。</p>}
            {renderDiffAndFeedback(whDiffs, whFeedback)}

          <div className="row" style={{ gap: 8, marginTop: 14 }}>
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy || isLost || !intervalValid || !whDiffs.length || !data.webhooks}
              onClick={() => void saveWh()}
            >
              <Save size={13} /> 保存并回读确认
            </button>
            <button type="button" className="btn" disabled={busy || isLost} onClick={() => void testWh()}>
              发送测试微信消息
            </button>
            <button
              type="button"
              className="btn"
              disabled={busy || isLost}
              onClick={async () => {
                setBusy(true);
                try {
                  const r = await api.sendDailyDigest(true);
                  onToast(`每日简报已生成（送达通道：${r.delivered_channels.join(", ") || "仅站内"}）`);
                } catch (e: any) {
                  onToast(e?.message || "发送每日简报失败", true);
                } finally {
                  setBusy(false);
                }
              }}
            >
              发送每日组合简报
            </button>
          </div>
        </section>
      )}

      </fieldset>

      {/* Tab 4: Server-Queryable Config Audit History + System Logic Rulebook */}
      {state.subTab === "audit_rules" && (
        <div className="stack">
          <section className="panel" aria-label="服务端配置变更审计记录">
            <div className="between" style={{ marginBottom: 10 }}>
              <div>
                <h2>服务端配置变更审计历史 ({auditLogs.length})</h2>
                <small>
                  仅展示服务端 <code>/api/config/audit</code> 实际可查的策略框架变更记录；密钥(.env)、通知与自动交易开关未在该表留存历史快照，前端不伪造本地历史。
                </small>
              </div>
              <div className="row" style={{ gap: 8 }}>
                {auditHash && <span className="chip mono">当前哈希 {auditHash}</span>}
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={auditLoading || isLost}
                  onClick={() => void loadConfigAudit()}
                >
                  <RefreshCw size={12} /> {auditLoading ? "查询中..." : "刷新审计表"}
                </button>
              </div>
            </div>

            {isLost ? (
              <div className="warn-box">快照失联，无法读取服务端配置审计历史。</div>
            ) : auditLogs.length === 0 ? (
              <div className="empty-state">服务端 config_audit_log 表暂无策略参数变更记录。</div>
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
                  {auditLogs.map((log: any) => (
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
                            .map(([k, v]: [string, any]) => `${k}: ${String(v.before)} → ${String(v.after)}`)
                            .join("；") || "无字段变化"}
                        </div>
                        {Boolean(log.open_positions_locked) && (
                          <span className="chip amber">已触发持仓安全锁</span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>

          {logic && (
            <details className="panel-disclosure" open>
              <summary>展开交易系统核心逻辑与版本演进手册</summary>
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
      )}
    </div>
  );
}
