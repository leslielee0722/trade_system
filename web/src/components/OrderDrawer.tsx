import { Dialog } from "./Dialog";
import { isPositive } from "../utils/inputs";
import { displayCode } from "../utils/labels";
import { useEffect, useRef, useState } from "react";
import { AlertTriangle, RefreshCw, ShieldAlert, X } from "lucide-react";
import {
  api,
  type DashboardPayload,
  type Direction,
  type EntrySignal,
  type Market,
  type OrderPreviewResponse,
} from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { fmtNum, fmtPrice, fmtTimeShort, MARKET_LABELS, matchesSwapInstrument, pendingOrders, resolveDefaultInstId } from "../utils/format";

// Durable in-memory fallback when window.sessionStorage is disabled or throws SecurityError/QuotaExceededError.
// Ensures cross-minute / post-timeout retries still reuse the exact same client intent_id.
const memoryDraftIntents = new Map<string, string>();
const TERMINAL_ORDER_STATUSES = new Set(["FILLED", "REJECTED", "CANCELED", "IDEMPOTENT_REPLAY"]);
const QUOTE_TTL_MS = 90_000;

function resolveDraftIntentId(draftKey: string): string {
  const mint = () => {
    const rnd =
      typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
        ? crypto.randomUUID()
        : `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
    return `ui_${rnd}`;
  };
  try {
    const existing = window.sessionStorage.getItem(draftKey);
    if (existing) {
      memoryDraftIntents.set(draftKey, existing);
      return existing;
    }
    const mem = memoryDraftIntents.get(draftKey);
    const id = mem || mint();
    memoryDraftIntents.set(draftKey, id);
    window.sessionStorage.setItem(draftKey, id);
    return id;
  } catch {
    const mem = memoryDraftIntents.get(draftKey);
    if (mem) return mem;
    const id = mint();
    memoryDraftIntents.set(draftKey, id);
    return id;
  }
}

function clearDraftIntentId(draftKey: string): void {
  memoryDraftIntents.delete(draftKey);
  try {
    window.sessionStorage.removeItem(draftKey);
  } catch {
    // ignore storage cleanup errors
  }
}

export interface OrderDrawerSeed {
  channel: "OKX" | "LOCAL";
  market: Market;
  symbol: string;
  instId?: string;
  direction: Direction;
  entryPrice?: number;
  stopPrice?: number;
  suggestedBaseQty?: number;
  leverage?: number;
  strategyName?: string;
  signal?: EntrySignal;
}

interface Props {
  seed: OrderDrawerSeed;
  snapshot: DashboardPayload;
  okxAllowed: boolean;
  tz?: DisplayTimezone;
  onClose: () => void;
  onSubmitted: (msg: string) => void;
  onError: (msg: string) => void;
}

export function OrderDrawer({ seed, snapshot, okxAllowed, tz = "Asia/Shanghai", onClose, onSubmitted, onError }: Props) {
  const isDemo = snapshot.okx_config?.simulated ?? true;
  const initialEnv = useRef(isDemo);
  const envChanged = initialEnv.current !== isDemo;
  const currentEnv: "demo" | "live" = isDemo ? "demo" : "live";

  const [channel, setChannel] = useState<"OKX" | "LOCAL">(seed.market === "A_SHARE" ? "LOCAL" : seed.channel);
  const [market, setMarket] = useState<Market>(seed.market);
  const [symbol, setSymbol] = useState(seed.symbol);
  const [instId, setInstId] = useState(() => seed.instId || resolveDefaultInstId(seed.market, seed.symbol));
  const [instType, setInstType] = useState<"SWAP">("SWAP");
  const [direction, setDirection] = useState<Direction>(seed.direction);
  const [orderType, setOrderType] = useState<"market" | "limit">("market");
  const [limitPrice, setLimitPrice] = useState("");
  const [stopPrice, setStopPrice] = useState(seed.stopPrice && seed.stopPrice > 0 ? String(seed.stopPrice) : "");
  const [leverage, setLeverage] = useState(String(seed.market === "A_SHARE" ? 1 : (seed.leverage ?? 2)));
  const [sizeMode, setSizeMode] = useState<"BASE" | "CONTRACTS">("BASE");
  const [baseQtyInput, setBaseQtyInput] = useState(seed.suggestedBaseQty && seed.suggestedBaseQty > 0 ? String(seed.suggestedBaseQty) : "");
  const [contractsInput, setContractsInput] = useState("");
  const [localEntryPrice, setLocalEntryPrice] = useState(seed.entryPrice && seed.entryPrice > 0 ? String(seed.entryPrice) : "");
  const [localNotes, setLocalNotes] = useState(seed.strategyName ? `源自信号 ${seed.strategyName}` : "");
  const [reason, setReason] = useState("");
  const [invalidation, setInvalidation] = useState("");
  const [exitRule, setExitRule] = useState("");
  const [override, setOverride] = useState("");
  const [liveConfirmed, setLiveConfirmed] = useState(false);

  const [preview, setPreview] = useState<OrderPreviewResponse | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewErr, setPreviewErr] = useState("");
  const [quoteReverifyRequired, setQuoteReverifyRequired] = useState(false);
  const [quoteExpiredNotice, setQuoteExpiredNotice] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const submitLockRef = useRef(false);
  const reqSeqRef = useRef(0);
  const [submissionError, setSubmissionError] = useState("");
  const resetInstrumentDraft = () => {
    setStopPrice("");
    setLimitPrice("");
    setBaseQtyInput("");
    setContractsInput("");
    setLocalEntryPrice("");
    setLocalNotes("");
    setLiveConfirmed(false);
    setPreview(null);
    setPreviewErr("");
    setQuoteReverifyRequired(false);
    setQuoteExpiredNotice("");
    reqSeqRef.current += 1;
  };

  const handleSymbolChange = (value: string) => {
    resetInstrumentDraft();
    const next = value.trim().toUpperCase();
    setSymbol(next);
    setInstId(next ? resolveDefaultInstId(market, next) : "");
  };

  const handleInstChange = (nextInst: string) => {
    resetInstrumentDraft();
    setInstId(nextInst.trim().toUpperCase());
  };

  const handleMarketChange = (nextMarket: Market) => {
    resetInstrumentDraft();
    setMarket(nextMarket);
    if (nextMarket === "A_SHARE") {
      setChannel("LOCAL");
      setDirection("LONG");
      setLeverage("1");
      setSymbol("600519.SH");
      setInstId("600519.SH");
    } else if (nextMarket === "BTC") {
      setChannel("OKX");
      setSymbol("BTC/USDT");
      setInstId("BTC-USDT-SWAP");
    } else if (nextMarket === "COMMODITY") {
      setChannel("OKX");
      setSymbol("XAU");
      setInstId("XAU-USDT-SWAP");
    } else {
      setChannel("OKX");
      setSymbol("NVDA");
      setInstId("NVDA-USDT-SWAP");
    }
  };

  const instrument = instId.trim().toUpperCase();
  const instrumentMismatch = channel === "OKX" && !matchesSwapInstrument(market, symbol, instrument);
  const signal =
    seed.signal &&
    seed.market === market &&
    seed.symbol === symbol &&
    seed.direction === direction &&
    !instrumentMismatch
      ? seed.signal
      : undefined;
  const trailMa = snapshot.framework_config?.pullback_ma_period ?? 30;

  useEffect(() => {
    setReason(signal?.reason || "");
    setInvalidation(signal ? "触及保护止损或趋势方向失效" : "");
    setExitRule(
      signal ? (signal.target_price ? `目标价 ${signal.target_price}` : `收盘跌破或上穿 MA${trailMa} 逆向离场`) : ""
    );
    setOverride("");
  }, [signal, seed, market, symbol, direction, instId, channel, trailMa]);

  // Authoritative server-side preview for OKX orders (discards out-of-order late responses via seqRef)
  const runPreview = async (fromAutoExpiry = false) => {
    if (channel !== "OKX" || envChanged || submitLockRef.current) return;
    if (instrumentMismatch) {
      setPreviewErr("标的代码与合约代码不一致，请先核对");
      return;
    }
    const slNum = Number(stopPrice);
    if (!isPositive(stopPrice)) {
      setPreview(null);
      setPreviewErr("请填写有效的止损价后自动核算合约张数与风险");
      return;
    }
    const quantity = sizeMode === "BASE" ? baseQtyInput : contractsInput;
    if (!isPositive(leverage) || (quantity && !isPositive(quantity)) ||
        (orderType === "limit" && !isPositive(limitPrice))) {
      setPreviewErr("请核对数量、杠杆与价格后再预检");
      return;
    }
    const seq = ++reqSeqRef.current;
    setLiveConfirmed(false);
    setPreview(null);
    setPreviewLoading(true);
    setPreviewErr("");
    if (!fromAutoExpiry) {
      setQuoteReverifyRequired(false);
      setQuoteExpiredNotice("");
    }
    try {
      const desiredBase = sizeMode === "BASE" && baseQtyInput !== "" ? Number(baseQtyInput) : null;
      const desiredContracts = sizeMode === "CONTRACTS" && contractsInput !== "" ? Number(contractsInput) : null;
      const res = await api.previewOKXOrder({
        market,
        symbol,
        inst_id: instId.trim().toUpperCase(),
        inst_type: instType,
        direction,
        desired_base_qty: desiredBase,
        desired_contracts: desiredContracts,
        stop_loss_price: slNum,
        leverage: Number(leverage) || 1,
        order_type: orderType,
        limit_price: orderType === "limit" && limitPrice ? Number(limitPrice) : null,
        strategy_entry_price: signal?.entry_price ?? null,
        strategy_stop_price: signal?.stop_price ?? null,
        strategy_qty: signal?.suggested_qty ?? null,
      });
      if (seq !== reqSeqRef.current) return;
      if (typeof res?.can_submit !== "boolean" || !Number.isFinite(res.contracts) ||
          ![res.okx_added_risk_pct, res.post_order_portfolio_risk_pct, res.added_risk_pct].every(Number.isFinite) ||
          ![res.strategy_diff, res.warnings, res.blocking_reasons].every(Array.isArray)) {
        throw new Error("预检数据不完整，请刷新后重新核对");
      }
      setPreview(res);
    } catch (e: any) {
      if (seq !== reqSeqRef.current) return;
      setPreview(null);
      setPreviewErr(e?.message || "无法获取合约规格或报价预览");
    } finally {
      if (seq === reqSeqRef.current) setPreviewLoading(false);
    }
  };

  useEffect(() => {
    reqSeqRef.current += 1;
    setPreview(null);
    setPreviewLoading(false);
    setPreviewErr("");
    setLiveConfirmed(false);
    setQuoteReverifyRequired(false);
    setQuoteExpiredNotice("");
    setSubmissionError("");
    if (channel !== "OKX" || envChanged || submitLockRef.current) return;
    const t = window.setTimeout(() => {
      void runPreview(false);
    }, 260);
    return () => window.clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    seed,
    envChanged,
    channel,
    okxAllowed,
    currentEnv,
    market,
    symbol,
    instId,
    instType,
    direction,
    stopPrice,
    leverage,
    orderType,
    limitPrice,
    sizeMode,
    baseQtyInput,
    contractsInput,
  ]);

  // Proactive 90-second quote expiration timer: refreshes preview & requires manual re-verification (NEVER auto-resends!)
  useEffect(() => {
    if (channel !== "OKX" || !preview?.quoted_at) return;
    const quotedMs = Date.parse(preview.quoted_at);
    const age = Date.now() - quotedMs;
    // A provider returning the same old quote must not cause a request loop.
    if (!Number.isFinite(age) || age < -5_000 || age >= QUOTE_TTL_MS || envChanged) return;
    const remainingMs = Math.max(1, QUOTE_TTL_MS - age);
    const timer = window.setTimeout(() => {
      setLiveConfirmed(false);
      setQuoteReverifyRequired(true);
      setQuoteExpiredNotice("报价已满 90 秒。请复核刷新后的报价再提交，系统不会自动发单。");
      void runPreview(true);
    }, remainingMs);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seed, channel, preview?.quoted_at, envChanged]);


  const quoteMatched =
    preview !== null &&
    preview.inst_id === instId.trim().toUpperCase() &&
    preview.environment === currentEnv &&
    preview.quote_price !== null && Number.isFinite(preview.quote_price) &&
    preview.quote_price > 0 &&
    preview.quoted_at !== null &&
    Date.now() - Date.parse(preview.quoted_at) >= -5_000 &&
    Date.now() - Date.parse(preview.quoted_at) < QUOTE_TTL_MS;

  const applyQuickStop = (pct: number) => {
    if (!quoteMatched || !preview?.quote_price) return;
    const base = preview.quote_price;
    const target = direction === "LONG" ? base * (1 - pct) : base * (1 + pct);
    const digits = base >= 1000 ? 1 : base >= 10 ? 2 : 4;
    setStopPrice(target.toFixed(digits));
  };

  const perm = snapshot.execution_permission;
  const localBlockers = [...(perm?.local_blocking_reasons || [])];
  if (channel === "LOCAL") {
    if (!perm?.local_ledger_allowed && !localBlockers.length) localBlockers.push("账户暂不允许本地开仓，请核查风控限制");
    const account = snapshot.global.accounts.find((a) => a.market === market);
    if (account?.cooldown_until) localBlockers.push(`市场冷静期未解除 · ${account.cooldown_until}`);
    if (pendingOrders(snapshot).some((o) => o.market === market && o.symbol === symbol)) {
      localBlockers.push("该标的有待确认委托，请先对账");
    }
    const ep = Number(localEntryPrice);
    const sl = Number(stopPrice);
    if (!isPositive(localEntryPrice)) localBlockers.push("请输入有效的入场成交价");
    if (!isPositive(stopPrice)) localBlockers.push("请输入有效的初始止损价");
    if (!isPositive(baseQtyInput)) localBlockers.push("请输入大于 0 的数量");
    if (ep > 0 && sl > 0) {
      if (direction === "LONG" && sl >= ep) localBlockers.push("做多止损价必须低于入场价");
      if (direction === "SHORT" && sl <= ep) localBlockers.push("做空止损价必须高于入场价");
    }
  }

  const okxServerBlockers = preview
    ? [...preview.blocking_reasons]
    : [...(perm?.blocking_reasons || []), previewErr || "正在等待合约规格与报价核算"];

  if (channel === "OKX") {
    if (instrumentMismatch) okxServerBlockers.push("标的代码与合约代码不一致，请先核对");
    if (envChanged) okxServerBlockers.push("交易环境已变化，请关闭抽屉后重新预检");
    if (!okxAllowed) okxServerBlockers.push(...(perm?.blocking_reasons?.length
      ? perm.blocking_reasons : ["账户增仓许可未通过，请先核对通道、委托与止损保护"]));
    if (!instId.trim()) okxServerBlockers.push("请输入永续合约代码");
    if (!isPositive(stopPrice)) okxServerBlockers.push("请输入有效的止损价");
    if (orderType === "limit" && !isPositive(limitPrice)) okxServerBlockers.push("限价必须大于 0");
    const desired = sizeMode === "BASE" ? baseQtyInput : contractsInput;
    if (desired && !isPositive(desired)) okxServerBlockers.push("委托数量必须大于 0");
  }
  if (channel === "OKX" && preview && preview.contracts <= 0 && !okxServerBlockers.some((b) => b.includes("步长"))) {
    okxServerBlockers.push("换算后可提交张数为 0（低于最小下单步长），禁止提交");
  }
  if (channel === "OKX" && preview && !quoteMatched) {
    okxServerBlockers.push("实时报价未匹配当前合约/环境或已超过 90 秒有效期，请刷新复核");
  }
  if (channel === "OKX" && quoteReverifyRequired) {
    okxServerBlockers.push("原报价已满 90 秒并刷新，请点击「我已复核刷新后的最新报价」后再提交");
  }

  const plan = {
    reason: reason.trim(),
    invalidation: invalidation.trim(),
    exit_rule: exitRule.trim(),
    override_reason: override.trim(),
    signal_date: signal?.signal_date || "",
  };
  const needsOverride = channel === "OKX" && Boolean(preview?.strategy_diff.length);

  const planBlockers: string[] = [];
  if (snapshot.kill_switch?.active) planBlockers.push("当前已禁止新开仓");
  if (!symbol.trim()) planBlockers.push("请输入标的代码");
  if (!isPositive(leverage) || Number(leverage) < 1 || Number(leverage) > (market === "A_SHARE" ? 1 : 15)) {
    planBlockers.push("请核对杠杆倍数");
  }
  if (signal && !snapshot.entry_signals?.some(current =>
    current.market === signal.market && current.symbol === signal.symbol && current.direction === signal.direction &&
    current.signal_date === signal.signal_date && current.approved === signal.approved &&
    current.entry_price === signal.entry_price && current.stop_price === signal.stop_price &&
    current.suggested_qty === signal.suggested_qty
  )) planBlockers.push("候选信号已更新，请重新选择并预检");
  if (signal && !signal.approved) {
    planBlockers.push(`该信号已被策略拦截（${signal.block_reason || "不满足规则"}），不可提交`);
  }
  if (!plan.reason) planBlockers.push("请填写交易计划：入场理由");
  if (!plan.invalidation) planBlockers.push("请填写交易计划：失效条件");
  if (!plan.exit_rule) planBlockers.push("请填写交易计划：退出规则或盈利目标");
  if (needsOverride && !plan.override_reason) {
    planBlockers.push("已手工偏离策略参数，请填写偏离策略的原因");
  }
  if (channel === "OKX" && !isDemo && !liveConfirmed) {
    planBlockers.push("实盘模式下请勾选真实资金委托确认框");
  }

  const combinedBlockers = Array.from(new Set([
    ...(channel === "LOCAL" ? localBlockers : okxServerBlockers),
    ...planBlockers,
  ]));

  const planComplete = Boolean(
    plan.reason && plan.invalidation && plan.exit_rule && (!needsOverride || plan.override_reason)
  );
  const canSubmit =
    !combinedBlockers.length &&
    !quoteReverifyRequired &&
    planComplete &&
    (!signal || signal.approved) &&
    (channel === "LOCAL"
      ? localBlockers.length === 0
      : Boolean(okxAllowed && !okxServerBlockers.length && preview?.can_submit &&
          preview.contracts > 0 && quoteMatched && (isDemo || liveConfirmed)));

  const handleSubmit = async () => {
    if (!canSubmit || submitting || submitLockRef.current) return;
    if (channel === "OKX" && (!preview?.quoted_at || Date.now() - Date.parse(preview.quoted_at) >= QUOTE_TTL_MS)) {
      setQuoteReverifyRequired(true);
      setQuoteExpiredNotice("报价已满 90 秒，正在刷新最新报价，请重新复核后再提交（禁止自动重发）。");
      void runPreview(true);
      onError("报价已过期，已自动刷新预检，请重新复核后再提交");
      return;
    }
    submitLockRef.current = true;
    setSubmissionError("");
    setSubmitting(true);
    try {
      if (channel === "LOCAL") {
        await api.openPosition({
          plan,
          market,
          symbol: symbol.trim().toUpperCase(),
          direction,
          entry_price: Number(localEntryPrice),
          quantity: Number(baseQtyInput),
          stop_price: Number(stopPrice),
          leverage: Number(leverage) || 1,
          strategy_name: signal?.strategy || "manual_local",
          notes: localNotes || "本地手工录单（未发往交易所）",
        });
        onSubmitted(`已写入本地账本：${MARKET_LABELS[market]} ${symbol} ${displayCode(direction)}（未向交易所发单）`);
        onClose();
      } else if (preview) {
        const draftKey = `yc_okx_intent_v1:${isDemo ? "demo" : "live"}:${preview.inst_id}:${direction}:${preview.contracts}:${Number(stopPrice)}:${Number(leverage) || 1}:${orderType}:${limitPrice || ""}`;
        const activeIntentId = resolveDraftIntentId(draftKey);
        const res = await api.placeOKXOrder({
          simulated: isDemo,
          plan,
          market,
          symbol: symbol.trim().toUpperCase(),
          inst_id: preview.inst_id,
          inst_type: preview.inst_type,
          direction,
          size: preview.contracts,
          stop_loss_price: Number(stopPrice),
          leverage: Number(leverage) || 1,
          order_type: orderType,
          limit_price: orderType === "limit" && limitPrice ? Number(limitPrice) : undefined,
          intent_id: activeIntentId,
          request_id: activeIntentId,
        });
        if (TERMINAL_ORDER_STATUSES.has(String(res.status || "").toUpperCase())) {
          clearDraftIntentId(draftKey);
        }
        onSubmitted(
          `已提交 OKX ${isDemo ? "模拟盘" : "实盘"}委托：${preview.inst_id} ${preview.contracts} ${preview.inst_type === "SWAP" ? "张" : preview.ct_val_ccy} · 状态 ${displayCode(res.status)} · 意图 ${activeIntentId}`
        );
        onClose();
      }
    } catch (e: any) {
      const message = e?.message || "提交失败，请核对账本和委托状态";
      setSubmissionError(message);
      onError(message);
    } finally {
      submitLockRef.current = false;
      setSubmitting(false);
    }
  };

  const submitLabel =
    channel === "LOCAL" ? "仅写本地账本" : isDemo ? "提交 OKX 模拟委托" : "确认实盘委托";

  return (
    <Dialog label="统一下单与风控预检" variant="drawer" onDismiss={onClose} busy={submitting}>
        <div className="drawer-header">
          <div data-dialog-focus tabIndex={-1} style={{ outline: "none" }}>
            <div id="order-drawer-title" style={{ fontWeight: 700, fontSize: 16 }}>
              统一下单与风控预检
            </div>
            <div className="card-subtitle">
              {channel === "LOCAL"
                ? "本地手工账本（仅写本地库，绝不发往任何交易所）"
                : isDemo
                ? "OKX 官方模拟盘通道"
                : "OKX 实盘交易通道（真实资金）"}
            </div>
          </div>
          <button type="button" className="btn btn-icon" onClick={onClose} disabled={submitting} aria-label="关闭下单抽屉">
            <X size={16} />
          </button>
        </div>

        <fieldset className="drawer-body" disabled={submitting}>
          {/* Step 1: Account & Channel */}
          <div className="card" style={{ padding: 12 }}>
            <div className="kpi-label">
              <span>① 账户与执行通道</span>
              <span className={`chip ${channel === "LOCAL" ? "" : isDemo ? "blue" : "red"}`}>
                {channel === "LOCAL" ? "仅本地账本" : isDemo ? "OKX 模拟盘" : "OKX 实盘"}
              </span>
            </div>
            <div className="pill-group" style={{ marginTop: 6 }}>
              <button
                type="button"
                aria-pressed={channel === "OKX"}
                className={`pill-btn ${channel === "OKX" ? "active" : ""}`}
                disabled={market === "A_SHARE"}
                onClick={() => {
                  if (channel === "OKX") return;
                  resetInstrumentDraft();
                  setChannel("OKX");
                }}
              >
                OKX 交易所 ({isDemo ? "模拟盘" : "实盘"})
              </button>
              <button
                type="button"
                aria-pressed={channel === "LOCAL"}
                className={`pill-btn ${channel === "LOCAL" ? "active" : ""}`}
                onClick={() => {
                  if (channel === "LOCAL") return;
                  resetInstrumentDraft();
                  setChannel("LOCAL");
                }}
              >
                本地账本通道
              </button>
            </div>
            {market === "A_SHARE" && (
              <div className="kpi-sub">A 股不支持 OKX 通道，自动锁定为「仅写本地账本」。</div>
            )}
          </div>

          {/* Step 2: Instrument & Direction */}
          <div className="card" style={{ padding: 12 }}>
            <div className="kpi-label">
              <span>② 标的与方向</span>
            </div>
            <div className="form-grid" style={{ marginTop: 6 }}>
              <div className="field">
                <label htmlFor="drawer-market">市场</label>
                <select id="drawer-market" value={market} onChange={(e) => handleMarketChange(e.target.value as Market)}>
                  <option value="BTC">{MARKET_LABELS.BTC}</option>
                  <option value="COMMODITY">{MARKET_LABELS.COMMODITY}</option>
                  <option value="US_STOCK">{MARKET_LABELS.US_STOCK}</option>
                  <option value="A_SHARE">{MARKET_LABELS.A_SHARE}</option>
                </select>
              </div>
              <div className="field">
                <label htmlFor="drawer-symbol">内部标的</label>
                <input id="drawer-symbol" value={symbol} onChange={(e) => handleSymbolChange(e.target.value)} />
              </div>
              {channel === "OKX" && (
                <div className="field">
                  <label htmlFor="drawer-instrument">OKX 永续合约代码</label>
                  <input id="drawer-instrument" value={instId} onChange={(e) => handleInstChange(e.target.value)} />
                </div>
              )}
              <div className="field">
                <label htmlFor="drawer-direction">方向</label>
                <select id="drawer-direction" value={direction} onChange={(e) => { resetInstrumentDraft(); setDirection(e.target.value as Direction); }}>
                  <option value="LONG">做多</option>
                  {market !== "A_SHARE" && <option value="SHORT">做空</option>}
                </select>
              </div>
              <div className="field">
                <label htmlFor="drawer-leverage">杠杆 {market === "A_SHARE" ? "(1x)" : "(≤15x · 按合约限幅)"}</label>
                <input id="drawer-leverage"
                  type="number"
                  min={1}
                  max={market === "A_SHARE" ? 1 : 15}
                  step="0.5"
                  value={leverage}
                  onChange={(e) => setLeverage(e.target.value)}
                  disabled={market === "A_SHARE"}
                />
              </div>
              {channel === "OKX" && (
                <div className="field">
                  <label htmlFor="drawer-product">品种类型（仅限合约）</label>
                  <select id="drawer-product" value={instType} onChange={() => setInstType("SWAP")} disabled>
                    <option value="SWAP">永续合约（支持多空）</option>
                  </select>
                </div>
              )}
            </div>
          </div>

          {/* Step 3: Quantity & Authoritative Unit Conversion */}
          <div className="card" style={{ padding: 12 }}>
            <div className="kpi-label">
              <span>③ 数量与合约面值换算</span>
              {channel === "OKX" && (
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => void runPreview(false)}
                  disabled={previewLoading}
                >
                  <RefreshCw size={12} /> {previewLoading ? "核算中..." : "刷新报价与规格"}
                </button>
              )}
            </div>
            {channel === "OKX" && (
              <div className="pill-group" style={{ marginBottom: 8 }}>
                <button
                  type="button"
                  className={`pill-btn ${sizeMode === "BASE" ? "active" : ""}`}
                  onClick={() => setSizeMode("BASE")}
                >
                  按目标资产量换算张数
                </button>
                <button
                  type="button"
                  className={`pill-btn ${sizeMode === "CONTRACTS" ? "active" : ""}`}
                  onClick={() => setSizeMode("CONTRACTS")}
                >
                  直接填提交{instType === "SWAP" ? "张数" : "数量"}
                </button>
              </div>
            )}
            <div className="form-grid">
              {channel === "LOCAL" || sizeMode === "BASE" ? (
                <div className="field">
                  <label htmlFor="drawer-base-quantity">{channel === "LOCAL" ? "数量（股 / 币）" : `目标资产数量 (${symbol.split("/")[0]})`}</label>
                  <input id="drawer-base-quantity"
                    type="number"
                    min={0}
                    step="any"
                    value={baseQtyInput}
                    onChange={(e) => setBaseQtyInput(e.target.value)}
                    placeholder="严禁为 0 自动补 0.01"
                  />
                </div>
              ) : (
                <div className="field">
                  <label htmlFor="drawer-size">直接提交数量 ({instType === "SWAP" ? "合约张数" : "现货数量"})</label>
                  <input id="drawer-size"
                    type="number"
                    min={0}
                    step="any"
                    value={contractsInput}
                    onChange={(e) => setContractsInput(e.target.value)}
                  />
                </div>
              )}
              {channel === "LOCAL" && (
                <div className="field">
                  <label htmlFor="drawer-entry">入场成交价</label>
                  <input id="drawer-entry"
                    type="number"
                    min={0}
                    step="any"
                    value={localEntryPrice}
                    onChange={(e) => setLocalEntryPrice(e.target.value)}
                  />
                </div>
              )}
            </div>

            {channel === "OKX" && preview && (
              <div className="info-box" style={{ marginTop: 10 }}>
                <div className="metric-row">
                  <span>交易所规格单位</span>
                  <strong className="mono">{preview.unit_label}</strong>
                </div>
                <div className="metric-row">
                  <span>最小下单量 / 步长</span>
                  <span className="mono">
                    {preview.min_sz} / {preview.lot_sz}
                  </span>
                </div>
                <div className="metric-row">
                  <span>后端确认可提交委托量</span>
                  <strong className="mono info">
                    {preview.contracts > 0
                      ? `${preview.contracts} ${preview.inst_type === "SWAP" ? "张" : preview.ct_val_ccy}`
                      : "0（低于最小步长，禁止提交）"}
                  </strong>
                </div>
                <div className="metric-row">
                  <span>折合标的数量</span>
                  <span className="mono">
                    {preview.base_qty} {preview.ct_val_ccy}
                  </span>
                </div>
              </div>
            )}
          </div>

          {/* Step 4: Price & Stop-Loss (with strict quote-match quick-fill & 90s expiry re-verify) */}
          <div className="card" style={{ padding: 12 }}>
            <div className="kpi-label">
              <span>④ 价格与保护止损（有效期 90 秒）</span>
              {channel === "OKX" && (
                <span className={`mono ${quoteMatched ? "green" : "amber"}`} style={{ fontSize: 11.5 }}>
                  {quoteMatched && preview?.quote_price
                    ? `预检报价 ${fmtPrice(preview.quote_price)} USD · ${fmtTimeShort(preview.quoted_at, tz)}`
                    : "报价未获取或已过期"}
                </span>
              )}
            </div>

            {quoteExpiredNotice && (
              <div className="warn-box between" style={{ marginBottom: 8 }}>
                <span>{quoteExpiredNotice}</span>
                {quoteReverifyRequired && quoteMatched && (
                  <button
                    type="button"
                    className="btn btn-sm btn-warn"
                    onClick={() => {
                      setQuoteReverifyRequired(false);
                      setQuoteExpiredNotice("");
                    }}
                  >
                    我已复核刷新后的最新报价
                  </button>
                )}
              </div>
            )}

            <div className="form-grid" style={{ marginTop: 6 }}>
              {channel === "OKX" && (
                <div className="field">
                  <label htmlFor="drawer-order-type">委托类型</label>
                  <select id="drawer-order-type" value={orderType} onChange={(e) => setOrderType(e.target.value as "market" | "limit")}>
                    <option value="market">市价单</option>
                    <option value="limit">限价单（校验市价偏离）</option>
                  </select>
                </div>
              )}
              {channel === "OKX" && orderType === "limit" && (
                <div className="field">
                  <label htmlFor="drawer-limit">限价价格</label>
                  <input id="drawer-limit"
                    type="number"
                    min={0}
                    step="any"
                    value={limitPrice}
                    onChange={(e) => setLimitPrice(e.target.value)}
                  />
                </div>
              )}
              <div className="field">
                <label htmlFor="drawer-stop">{channel === "OKX" ? "交易所条件止损价（必填）" : "本地初始止损价（必填）"}</label>
                <input id="drawer-stop"
                  type="number"
                  min={0}
                  step="any"
                  value={stopPrice}
                  onChange={(e) => setStopPrice(e.target.value)}
                />
              </div>
            </div>

            {channel === "OKX" && (
              <div className="row" style={{ gap: 6, marginTop: 8 }}>
                <span className="card-subtitle">快捷止损（仅当标的、环境与 90s 内报价匹配时可用）：</span>
                <button type="button" className="btn btn-sm" disabled={!quoteMatched} onClick={() => applyQuickStop(0.02)}>
                  {direction === "LONG" ? "现价 −2%" : "现价 +2%"}
                </button>
                <button type="button" className="btn btn-sm" disabled={!quoteMatched} onClick={() => applyQuickStop(0.05)}>
                  {direction === "LONG" ? "现价 −5%" : "现价 +5%"}
                </button>
              </div>
            )}

            {channel === "LOCAL" && (
              <div className="field" style={{ marginTop: 8 }}>
                <label htmlFor="drawer-note">备注</label>
                <input id="drawer-note" value={localNotes} onChange={(e) => setLocalNotes(e.target.value)} />
              </div>
            )}
          </div>

          {/* Step 5: Margin, Cost Assumption, Stop Scenario & Strategy Diff */}
          {channel === "OKX" && preview && (
            <div className="card" style={{ padding: 12 }}>
              <div className="kpi-label">
                <span>⑤ 保证金、费用滑点假设与止损情景估算</span>
              </div>
              <div className="metric-row">
                <span>名义价值 / 预计保证金</span>
                <span className="mono">
                  {fmtNum(preview.notional_usd)} USD / {fmtNum(preview.estimated_margin_usd)} USD
                </span>
              </div>
              <div className="metric-row">
                <span>双边费用 + 滑点假设 ({preview.cost_assumption_pct}%)</span>
                <span className="mono">{fmtNum(preview.estimated_fee_slippage_usd)} USD</span>
              </div>
              <div className="metric-row">
                <span>止损情景估算损失（非保证最大亏损）</span>
                <strong className="mono warn">
                  −{fmtNum(preview.scenario_stop_loss_usd)} USD (≈ {fmtNum(preview.scenario_stop_loss_cny)} CNY)
                </strong>
              </div>
              <div className="metric-row">
                <span>本单止损损失占 OKX 权益</span>
                <span className="mono">{preview.okx_added_risk_pct.toFixed(3)}%</span>
              </div>
              <div className="metric-row">
                <span>跳空压力情景（再滑半个止损距离）</span>
                <span className="mono warn">−{fmtNum(preview.stress_loss_usd)} USD</span>
              </div>
              <div className="metric-row">
                <span>操作后预计组合风险占比</span>
                <span className="mono">
                  {preview.post_order_portfolio_risk_pct.toFixed(2)}%（新增 +{preview.added_risk_pct.toFixed(2)}%）
                </span>
              </div>
              {preview.strategy_diff.length > 0 && (
                <div className="warn-box" style={{ marginTop: 8 }}>
                  <strong>策略差异提示（已手工修改策略建议参数）：</strong>
                  <ul style={{ marginLeft: 18, marginTop: 4 }}>
                    {preview.strategy_diff.map((d, i) => (
                      <li key={i}>{d}</li>
                    ))}
                  </ul>
                </div>
              )}
              {preview.warnings.length > 0 && (
                <div className="warn-box" style={{ marginTop: 8 }}>
                  {preview.warnings.map((w, i) => (
                    <div key={i}>• {w}</div>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* Step 6: Mandatory Trading Plan */}
          <div className="card" style={{ padding: 12, display: "grid", gap: 8 }}>
            <strong>⑥ 交易计划 · 各项必填</strong>
            {Boolean(signal?.counterpoints?.length) && (
              <div className="warn-box">反面证据：{signal!.counterpoints!.join(" · ")}</div>
            )}
            <div className="field">
              <label htmlFor="drawer-why">入场理由</label>
              <input
                id="drawer-why"
                maxLength={500}
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                placeholder="等待的条件如何得到确认？"
              />
            </div>
            <div className="field">
              <label htmlFor="drawer-invalid">失效条件</label>
              <input
                id="drawer-invalid"
                maxLength={500}
                value={invalidation}
                onChange={(e) => setInvalidation(e.target.value)}
                placeholder="出现什么情况就认错离场？"
              />
            </div>
            <div className="field">
              <label htmlFor="drawer-exit">退出规则或盈利目标</label>
              <input
                id="drawer-exit"
                maxLength={500}
                value={exitRule}
                onChange={(e) => setExitRule(e.target.value)}
                placeholder="按什么规则持有或离场？"
              />
            </div>
            {needsOverride && (
              <div className="field">
                <label htmlFor="drawer-override">偏离策略的原因（必填）</label>
                <input
                  id="drawer-override"
                  maxLength={500}
                  value={override}
                  onChange={(e) => setOverride(e.target.value)}
                  placeholder="说明为何调整策略建议数量、价格或止损"
                />
              </div>
            )}
          </div>

          {/* Live confirmation checkbox */}
          {channel === "OKX" && !isDemo && (
            <label className="warn-box" style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
              <input
                type="checkbox"
                checked={liveConfirmed}
                onChange={(e) => setLiveConfirmed(e.target.checked)}
                style={{ width: "auto" }}
              />
              <span>
                <AlertTriangle size={13} style={{ display: "inline", verticalAlign: "middle", marginRight: 4 }} />
                我已核对标的、合约张数与止损价，确认向 <strong>OKX 真实资金实盘</strong> 提交该委托。
              </span>
            </label>
          )}
        </fieldset>

        {/* Submit Footer: Blocking Reasons Placed Directly Above Submit Buttons! */}
        <div className="drawer-footer">
          {submissionError && <div className="warn-box" role="alert">{submissionError}</div>}
          {submitting && <div className="info-box" role="status">已发送，正在等待回执。请勿重复提交。</div>}
          {combinedBlockers.length > 0 && (
            <div className="blocker-box" role="status" tabIndex={0} style={{ maxHeight: 120, overflowY: "auto" }}>
              <div className="row" style={{ gap: 6, fontWeight: 650, marginBottom: 4 }}>
                <ShieldAlert size={14} /> 当前阻断原因（共 {combinedBlockers.length} 项，满足前禁止提交）
              </div>
              <ul style={{ marginLeft: 18, fontSize: 12.5 }}>
                {combinedBlockers.map((b, i) => (
                  <li key={i}>{b}</li>
                ))}
              </ul>
            </div>
          )}

          {canSubmit && (
            <div className="order-summary" role="status">
              <strong>{channel === "LOCAL" ? "本地记账" : isDemo ? "模拟盘" : "实盘"} · {displayCode(direction)} {channel === "OKX" ? instrument : symbol}</strong>
              <span>{channel === "OKX" ? `${preview?.contracts} 张` : `数量 ${baseQtyInput}`} · 止损 {stopPrice}</span>
            </div>
          )}
          <div className="between">
            <small>{channel === "LOCAL" ? "仅记录本地成交，不发送交易所委托" : "复用意图编号防重发 · 超时不自动重发"}</small>
            <div className="row" style={{ gap: 8 }}>
              <button type="button" className="btn" onClick={onClose} disabled={submitting}>
                取消
              </button>
              <button
                type="button"
                className={`btn ${
                  channel === "LOCAL" ? "btn-primary" : isDemo ? "btn-success" : "btn-danger-solid"
                }`}
                disabled={!canSubmit || submitting}
                onClick={() => void handleSubmit()}
              >
                {submitting ? "提交中..." : submitLabel}
              </button>
            </div>
          </div>
        </div>
    </Dialog>
  );
}
