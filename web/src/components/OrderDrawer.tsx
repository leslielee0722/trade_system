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
import { fmtNum, fmtPrice, fmtTimeShort, MARKET_LABELS, resolveDefaultInstId } from "../utils/format";

// P1-1: Durable in-memory fallback when window.sessionStorage is disabled or throws SecurityError/QuotaExceededError.
// Ensures cross-minute / post-timeout retries still reuse the exact same client intent_id.
const memoryDraftIntents = new Map<string, string>();
const TERMINAL_ORDER_STATUSES = new Set(["FILLED", "REJECTED", "CANCELED", "IDEMPOTENT_REPLAY"]);

function resolveDraftIntentId(draftKey: string): string {
  const mint = () => {
    const rnd = typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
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
  seed: OrderDrawerSeed | null;
  snapshot: DashboardPayload;
  onClose: () => void;
  onSubmitted: (msg: string) => void;
  onError: (msg: string) => void;
}

export function OrderDrawer({ seed, snapshot, onClose, onSubmitted, onError }: Props) {
  const isDemo = snapshot.okx_config?.simulated ?? true;
  const currentEnv: "demo" | "live" = isDemo ? "demo" : "live";

  const [channel, setChannel] = useState<"OKX" | "LOCAL">("OKX");
  const [market, setMarket] = useState<Market>("BTC");
  const [symbol, setSymbol] = useState("BTC/USDT");
  const [instId, setInstId] = useState("BTC-USDT-SWAP");
  const [instType, setInstType] = useState<"SWAP" | "SPOT">("SWAP");
  const [direction, setDirection] = useState<Direction>("LONG");
  const [orderType, setOrderType] = useState<"market" | "limit">("market");
  const [limitPrice, setLimitPrice] = useState("");
  const [stopPrice, setStopPrice] = useState("");
  const [leverage, setLeverage] = useState("2");
  const [sizeMode, setSizeMode] = useState<"BASE" | "CONTRACTS">("BASE");
  const [baseQtyInput, setBaseQtyInput] = useState("");
  const [contractsInput, setContractsInput] = useState("");
  const [localEntryPrice, setLocalEntryPrice] = useState("");
  const [localNotes, setLocalNotes] = useState("");
  const [reason, setReason] = useState("");
  const [invalidation, setInvalidation] = useState("");
  const [exitRule, setExitRule] = useState("");
  const [override, setOverride] = useState("");
  const [liveConfirmed, setLiveConfirmed] = useState(false);

  const [preview, setPreview] = useState<OrderPreviewResponse | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewErr, setPreviewErr] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const submitLockRef = useRef(false);
  const reqSeqRef = useRef(0);

  // Re-initialize cleanly whenever seed changes
  useEffect(() => {
    if (!seed) return;
    reqSeqRef.current += 1;
    setPreview(null);
    setPreviewErr("");
    setLiveConfirmed(false);

    const effChannel: "OKX" | "LOCAL" = seed.market === "A_SHARE" ? "LOCAL" : seed.channel;
    setChannel(effChannel);
    setMarket(seed.market);
    setSymbol(seed.symbol);
    setInstId(seed.instId || resolveDefaultInstId(seed.market, seed.symbol));
    setInstType("SWAP");
    setDirection(seed.direction);
    setOrderType("market");
    setLimitPrice("");
    setStopPrice(seed.stopPrice && seed.stopPrice > 0 ? String(seed.stopPrice) : "");
    setLeverage(String(seed.leverage && seed.leverage >= 1 ? seed.leverage : seed.market === "A_SHARE" ? 1 : 2));
    setSizeMode("BASE");
    setBaseQtyInput(seed.suggestedBaseQty && seed.suggestedBaseQty > 0 ? String(seed.suggestedBaseQty) : "");
    setContractsInput("");
    setLocalEntryPrice(seed.entryPrice && seed.entryPrice > 0 ? String(seed.entryPrice) : "");
    setLocalNotes(seed.strategyName ? `源自信号 ${seed.strategyName}` : "");
  }, [seed]);

  // Immediately clear stale preview & quote whenever contract / market / channel switches!
  const handleInstChange = (nextInst: string) => {
    reqSeqRef.current += 1;
    setPreview(null);
    setPreviewErr("");
    setInstId(nextInst.toUpperCase());
  };

  const handleMarketChange = (nextMarket: Market) => {
    reqSeqRef.current += 1;
    setPreview(null);
    setPreviewErr("");
    setMarket(nextMarket);
    if (nextMarket === "A_SHARE") {
      setChannel("LOCAL");
      setDirection("LONG");
      setLeverage("1");
      setSymbol("600519.SH");
      setInstId("600519.SH");
    } else if (nextMarket === "BTC") {
      setSymbol("BTC/USDT");
      setInstId("BTC-USDT-SWAP");
    } else {
      setDirection("LONG");
      setSymbol("NVDA");
      setInstId("NVDA-USDT-SWAP");
    }
  };

  const signal = seed?.signal && seed.market === market && seed.symbol === symbol && seed.direction === direction
    && (channel === "LOCAL" || (seed.instId || resolveDefaultInstId(market, symbol)) === instId) ? seed.signal : undefined;
  const trailMa = snapshot.framework_config?.pullback_ma_period ?? 30;
  useEffect(() => {
    setReason(signal?.reason || "");
    setInvalidation(signal ? "触及保护止损或趋势方向失效" : "");
    setExitRule(signal ? (signal.target_price ? "目标价 " + signal.target_price : `收盘跌破或上穿 MA${trailMa} 逆向离场`) : "");
    setOverride("");
  }, [signal, seed, market, symbol, direction, instId, channel, trailMa]);

  // Authoritative server-side preview for OKX orders (discards out-of-order late responses via seqRef)
  const runPreview = async () => {
    if (!seed || channel !== "OKX") return;
    const slNum = Number(stopPrice);
    if (!slNum || slNum <= 0) {
      setPreview(null);
      setPreviewErr("请填写有效的止损价后自动核算合约张数与风险");
      return;
    }
    const seq = ++reqSeqRef.current;
    setLiveConfirmed(false);
    setPreview(null);
    setPreviewLoading(true);
    setPreviewErr("");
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
      // Discard stale/late response if user already switched contract or changed parameters!
      if (seq !== reqSeqRef.current) return;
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
    if (!seed || channel !== "OKX") return;
    const t = window.setTimeout(() => {
      void runPreview();
    }, 260);
    return () => window.clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seed, channel, market, symbol, instId, instType, direction, stopPrice, leverage, orderType, limitPrice, sizeMode, baseQtyInput, contractsInput]);

  if (!seed) return null;

  // Validate quote matches current contract + environment + freshness (< 90s) before enabling quick-fill SL!
  const quoteMatched =
    preview !== null &&
    preview.inst_id === instId.trim().toUpperCase() &&
    preview.environment === currentEnv &&
    preview.quote_price !== null &&
    preview.quote_price > 0 &&
    preview.quoted_at !== null &&
    Date.now() - Date.parse(preview.quoted_at) < 90_000;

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
    const account = snapshot.global.accounts.find(a => a.market === market);
    if (account?.cooldown_until) localBlockers.push("市场冷静期未解除 · " + account.cooldown_until);
    if (snapshot.pending_oms?.some(o => o.market === market && o.symbol === symbol)) {
      localBlockers.push("该标的有待确认委托，请先对账");
    }
    const ep = Number(localEntryPrice);
    const sl = Number(stopPrice);
    const qty = Number(baseQtyInput);
    if (!ep || ep <= 0) localBlockers.push("请输入有效的入场成交价");
    if (!sl || sl <= 0) localBlockers.push("请输入有效的初始止损价");
    if (!qty || qty <= 0) localBlockers.push("请输入大于 0 的数量");
    if (ep > 0 && sl > 0) {
      if (direction === "LONG" && sl >= ep) localBlockers.push("做多止损价必须低于入场价");
      if (direction === "SHORT" && sl <= ep) localBlockers.push("做空止损价必须高于入场价");
    }
  }

  const okxBlockers = preview ? preview.blocking_reasons : [...(perm?.blocking_reasons || []), previewErr || "正在等待合约规格与报价核算"];
  const plan = { reason:reason.trim(), invalidation:invalidation.trim(), exit_rule:exitRule.trim(),
    override_reason:override.trim(), signal_date:signal?.signal_date || "" };
  const needsOverride = channel === "OKX" && !!preview?.strategy_diff.length;
  const planComplete = !!(plan.reason && plan.invalidation && plan.exit_rule && (!needsOverride || plan.override_reason));
  const canSubmit = planComplete && (!signal || signal.approved) && (
    channel === "LOCAL"
      ? localBlockers.length === 0
      : Boolean(preview && preview.can_submit && preview.contracts > 0 && quoteMatched && (isDemo || liveConfirmed)));

  const handleSubmit = async () => {
    if (!canSubmit || submitting || submitLockRef.current) return;
    if (channel === "OKX" && (!preview?.quoted_at || Date.now() - Date.parse(preview.quoted_at) >= 90_000)) {
      void runPreview();
      onError("报价已过期，正在刷新，请复核后重新提交");
      return;
    }
    submitLockRef.current = true;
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
        onSubmitted(`已写入本地账本：${market} ${symbol} ${direction}（未向交易所发单）`);
        onClose();
      } else if (preview) {
        // P0-4 / P1-1: Persist an explicit client request_id/intent_id per confirmation draft
        // in sessionStorage with durable in-memory fallback when storage is unavailable.
        // Only clear once a definitive terminal status returns; preserve on timeout/unknown/network error!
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
          `已提交 OKX ${isDemo ? "模拟盘" : "实盘"}委托：${preview.inst_id} ${preview.contracts} ${preview.inst_type === "SWAP" ? "张" : preview.ct_val_ccy} · 状态 ${res.status} · 意图 ${activeIntentId}`
        );
        onClose();
      }
    } catch (e: any) {
      onError(e?.message || "提交失败");
    } finally {
      submitLockRef.current = false;
      setSubmitting(false);
    }
  };

  const submitLabel =
    channel === "LOCAL"
      ? "仅写本地账本"
      : isDemo
      ? "提交 OKX 模拟委托"
      : "确认实盘委托";

  return (
    <div className="drawer-overlay" onClick={onClose}>
      <div className="drawer-panel" onClick={(e) => e.stopPropagation()} role="dialog" aria-label="统一下单与预检抽屉">
        <div className="drawer-header">
          <div>
            <div style={{ fontWeight: 700, fontSize: 15 }}>统一下单与风控预检</div>
            <div className="card-subtitle">
              {channel === "LOCAL"
                ? "本地手工账本（仅记录本地，不发往任何交易所）"
                : isDemo
                ? "OKX 官方模拟盘通道 (Demo)"
                : "OKX 实盘交易通道（真实资金）"}
            </div>
          </div>
          <button className="btn btn-icon" onClick={onClose} aria-label="关闭抽屉">
            <X size={16} />
          </button>
        </div>

        <div className="drawer-body">
          {/* Step 1: Account & Channel */}
          <div className="card" style={{ padding: 12 }}>
            <div className="kpi-label">
              <span>① 账户与执行通道</span>
              <span className={`badge ${channel === "LOCAL" ? "badge-neutral" : isDemo ? "badge-accent" : "badge-danger"}`}>
                {channel === "LOCAL" ? "仅本地账本" : isDemo ? "OKX 模拟盘" : "OKX 实盘"}
              </span>
            </div>
            <div className="pill-group" style={{ marginTop: 6 }}>
              <button
                className={`pill-btn ${channel === "OKX" ? "active" : ""}`}
                disabled={market === "A_SHARE"}
                onClick={() => {
                  reqSeqRef.current += 1;
                  setPreview(null);
                  setChannel("OKX");
                }}
              >
                OKX 交易所 ({isDemo ? "模拟盘" : "实盘"})
              </button>
              <button
                className={`pill-btn ${channel === "LOCAL" ? "active" : ""}`}
                onClick={() => {
                  reqSeqRef.current += 1;
                  setPreview(null);
                  setChannel("LOCAL");
                }}
              >
                仅写本地账本
              </button>
            </div>
            {market === "A_SHARE" && (
              <div className="kpi-sub">A 股不支持 OKX 通道，自动锁定为「仅写本地账本」。</div>
            )}
          </div>

          {/* Step 2: Instrument & Direction */}
          <div className="card" style={{ padding: 12 }}>
            <div className="kpi-label"><span>② 标的与方向</span></div>
            <div className="form-grid" style={{ marginTop: 6 }}>
              <div className="field">
                <label>市场</label>
                <select value={market} onChange={(e) => handleMarketChange(e.target.value as Market)}>
                  <option value="BTC">{MARKET_LABELS.BTC}</option>
                  <option value="US_STOCK">{MARKET_LABELS.US_STOCK}</option>
                  <option value="A_SHARE">{MARKET_LABELS.A_SHARE}</option>
                </select>
              </div>
              <div className="field">
                <label>内部标的</label>
                <input value={symbol} onChange={(e) => setSymbol(e.target.value)} />
              </div>
              {channel === "OKX" && (
                <div className="field">
                  <label>OKX 合约 / 现货 instId</label>
                  <input value={instId} onChange={(e) => handleInstChange(e.target.value)} />
                </div>
              )}
              <div className="field">
                <label>方向</label>
                <select value={direction} onChange={(e) => setDirection(e.target.value as Direction)}>
                  <option value="LONG">做多 (LONG)</option>
                  {market === "BTC" && <option value="SHORT">做空 (SHORT)</option>}
                </select>
              </div>
              <div className="field">
                <label>杠杆 {market === "A_SHARE" ? "(1x)" : "(≤15x · 按合约限幅)"}</label>
                <input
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
                  <label>品种类型</label>
                  <select value={instType} onChange={(e) => setInstType(e.target.value as "SWAP" | "SPOT")}>
                    <option value="SWAP">永续合约 (SWAP · 按张)</option>
                    <option value="SPOT">现货 (SPOT · 按资产量)</option>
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
                <button className="btn btn-sm" onClick={() => void runPreview()} disabled={previewLoading}>
                  <RefreshCw size={12} /> {previewLoading ? "核算中..." : "刷新报价与规格"}
                </button>
              )}
            </div>
            {channel === "OKX" && (
              <div className="pill-group" style={{ marginBottom: 8 }}>
                <button
                  className={`pill-btn ${sizeMode === "BASE" ? "active" : ""}`}
                  onClick={() => setSizeMode("BASE")}
                >
                  按目标资产量换算张数
                </button>
                <button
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
                  <label>{channel === "LOCAL" ? "数量（股 / 币）" : `目标资产数量 (${symbol.split("/")[0]})`}</label>
                  <input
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
                  <label>直接提交数量 ({instType === "SWAP" ? "合约张数" : "现货数量"})</label>
                  <input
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
                  <label>入场成交价</label>
                  <input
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
                  <span className="mono">{preview.min_sz} / {preview.lot_sz}</span>
                </div>
                <div className="metric-row">
                  <span>后端确认可提交委托量</span>
                  <strong className="mono info">
                    {preview.contracts > 0 ? `${preview.contracts} ${preview.inst_type === "SWAP" ? "张" : preview.ct_val_ccy}` : "0（低于最小步长，禁止提交）"}
                  </strong>
                </div>
                <div className="metric-row">
                  <span>折合标的数量</span>
                  <span className="mono">{preview.base_qty} {preview.ct_val_ccy}</span>
                </div>
              </div>
            )}
          </div>

          {/* Step 4: Price & Stop-Loss (with strict quote-match quick-fill) */}
          <div className="card" style={{ padding: 12 }}>
            <div className="kpi-label">
              <span>④ 价格与保护止损</span>
              {channel === "OKX" && (
                <span className="mono" style={{ fontSize: 11 }}>
                  {quoteMatched && preview?.quote_price
                    ? `最新 ${fmtPrice(preview.quote_price)} · ${fmtTimeShort(preview.quoted_at)}`
                    : "报价未就绪或已切换标的"}
                </span>
              )}
            </div>
            <div className="form-grid" style={{ marginTop: 6 }}>
              {channel === "OKX" && (
                <div className="field">
                  <label>委托类型</label>
                  <select value={orderType} onChange={(e) => setOrderType(e.target.value as "market" | "limit")}>
                    <option value="market">市价单 (market)</option>
                    <option value="limit">限价单 (limit · 校验实时市价偏离)</option>
                  </select>
                </div>
              )}
              {channel === "OKX" && orderType === "limit" && (
                <div className="field">
                  <label>限价价格</label>
                  <input
                    type="number"
                    min={0}
                    step="any"
                    value={limitPrice}
                    onChange={(e) => setLimitPrice(e.target.value)}
                  />
                </div>
              )}
              <div className="field">
                <label>{channel === "OKX" ? "交易所条件止损价（必填）" : "本地初始止损价（必填）"}</label>
                <input
                  type="number"
                  min={0}
                  step="any"
                  value={stopPrice}
                  onChange={(e) => setStopPrice(e.target.value)}
                />
              </div>
            </div>

            {channel === "OKX" && (
              <div style={{ display: "flex", gap: 6, marginTop: 8, flexWrap: "wrap", alignItems: "center" }}>
                <span className="card-subtitle">快捷止损（仅当标的、环境与新鲜报价均匹配时可用）：</span>
                <button
                  className="btn btn-sm"
                  disabled={!quoteMatched}
                  onClick={() => applyQuickStop(0.02)}
                >
                  {direction === "LONG" ? "现价 -2%" : "现价 +2%"}
                </button>
                <button
                  className="btn btn-sm"
                  disabled={!quoteMatched}
                  onClick={() => applyQuickStop(0.05)}
                >
                  {direction === "LONG" ? "现价 -5%" : "现价 +5%"}
                </button>
              </div>
            )}

            {channel === "LOCAL" && (
              <div className="field" style={{ marginTop: 8 }}>
                <label>备注</label>
                <input value={localNotes} onChange={(e) => setLocalNotes(e.target.value)} />
              </div>
            )}
          </div>

          {/* Step 5–7: Margin, Cost Assumption, Stop Scenario & Post-Order Budget */}
          {channel === "OKX" && preview && (
            <div className="card" style={{ padding: 12 }}>
              <div className="kpi-label"><span>⑤ 保证金、费用滑点假设与止损情景估算</span></div>
              <div className="metric-row">
                <span>名义价值 / 预计保证金</span>
                <span className="mono">${fmtNum(preview.notional_usd)} / ${fmtNum(preview.estimated_margin_usd)}</span>
              </div>
              <div className="metric-row">
                <span>双边费用 + 滑点假设 ({preview.cost_assumption_pct}%)</span>
                <span className="mono">${fmtNum(preview.estimated_fee_slippage_usd)}</span>
              </div>
              <div className="metric-row">
                <span>止损情景估算损失（非保证最大亏损）</span>
                <strong className="mono warn">
                  -${fmtNum(preview.scenario_stop_loss_usd)} (≈ ¥{fmtNum(preview.scenario_stop_loss_cny)})
                </strong>
              </div>
              <div className="metric-row">
                <span>本单止损损失占 OKX 权益</span>
                <span className="mono">{preview.okx_added_risk_pct.toFixed(3)}%</span>
              </div>
              <div className="metric-row">
                <span>跳空压力情景 · 再滑出半个止损距离</span>
                <span className="mono warn">-${fmtNum(preview.stress_loss_usd)}</span>
              </div>
              <div className="metric-row">
                <span>操作后预计组合风险占比</span>
                <span className="mono">
                  {preview.post_order_portfolio_risk_pct.toFixed(2)}%（新增 +{preview.added_risk_pct.toFixed(2)}%）
                </span>
              </div>
              <div className="kpi-sub">
                提示：情景损失按当前参考价至止损价估算，极端跳空或流动性不足时实际滑点可能大于估算值。
              </div>
              {preview.strategy_diff.length > 0 && (
                <div className="warn-box" style={{ marginTop: 8 }}>
                  <strong>已手工覆盖策略参数：</strong>
                  <ul style={{ marginLeft: 16, marginTop: 4 }}>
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

          {/* Blockers */}
          {(channel === "LOCAL" ? localBlockers : okxBlockers).length > 0 && (
            <div className="blocker-box">
              <div style={{ display: "flex", alignItems: "center", gap: 6, fontWeight: 700, marginBottom: 4 }}>
                <ShieldAlert size={15} /> 当前阻断原因（不可提交）
              </div>
              <ul style={{ marginLeft: 16 }}>
                {(channel === "LOCAL" ? localBlockers : okxBlockers).map((b, i) => (
                  <li key={i}>{b}</li>
                ))}
              </ul>
            </div>
          )}

          <div className="card" style={{padding:12, display:"grid", gap:8}}>
            <strong>交易计划 · 各项必填</strong>
            {!!signal?.counterpoints?.length && <div className="warn-box">反面证据　{signal.counterpoints.join(" · ")}</div>}
            <div className="field"><label htmlFor="why">入场理由</label>
              <input id="why" maxLength={500} value={reason} onChange={e=>setReason(e.target.value)} placeholder="等待的条件如何得到确认？"/></div>
            <div className="field"><label htmlFor="invalid">失效条件</label>
              <input id="invalid" maxLength={500} value={invalidation} onChange={e=>setInvalidation(e.target.value)} placeholder="出现什么情况就认错？"/></div>
            <div className="field"><label htmlFor="exitRule">退出规则或盈利目标</label>
              <input id="exitRule" maxLength={500} value={exitRule} onChange={e=>setExitRule(e.target.value)} placeholder="按什么规则持有或离场？"/></div>
            {needsOverride && <div className="field"><label htmlFor="override">偏离策略的原因</label>
              <input id="override" maxLength={500} value={override} onChange={e=>setOverride(e.target.value)}/></div>}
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
                <AlertTriangle size={13} style={{ verticalAlign: "middle", marginRight: 4 }} />
                我已核对标的、合约张数与止损价，确认向 <strong>OKX 真实资金实盘</strong> 提交该委托。
              </span>
            </label>
          )}
        </div>

        <div className="drawer-footer">
          <div style={{ display: "flex", gap: 8, justifyContent: "flex-end" }}>
            <button className="btn" onClick={onClose}>
              取消
            </button>
            <button
              className={`btn ${channel === "LOCAL" ? "btn-primary" : isDemo ? "btn-success" : "btn-danger-solid"}`}
              disabled={!canSubmit || submitting}
              onClick={() => void handleSubmit()}
            >
              {submitting ? "提交中..." : submitLabel}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
