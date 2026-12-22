import { TradeReview } from "../components/Discipline";
import { useEffect, useState } from "react";
import { ChevronDown, ChevronRight, Plus, RefreshCw, ShieldAlert } from "lucide-react";
import { api, type DashboardPayload, type Direction, type Market, type PositionMonitor } from "../api";
import type { OrderDrawerSeed } from "../components/OrderDrawer";
import {
  fmtNum,
  fmtPrice,
  fmtTimeShort,
  getPyramidingProgressText,
  MARKET_LABELS,
  OMS_STATE_META,
  resolveDefaultInstId,
} from "../utils/format";

interface Props {
  data: DashboardPayload;
  onOpenOrder: (seed: OrderDrawerSeed) => void;
  onRefresh: () => void;
  onToast: (msg: string, isError?: boolean) => void;
}

interface UnifiedRow {
  key: string;
  market: Market;
  symbol: string;
  instId: string;
  direction: Direction;
  isExchangeHosted: boolean;
  localPos: PositionMonitor | null;
  exPos: NonNullable<DashboardPayload["global"]["okx_positions"]>[number] | null;
}

export function PositionsOrdersPage({ data, onOpenOrder, onRefresh, onToast }: Props) {
  const [expandedKey, setExpandedKey] = useState<string | null>(null);
  const [reviewId, setReviewId] = useState("");
  const [closedPositions, setClosedPositions] = useState<any[]>([]);
  const reviewing = closedPositions.find(p => p.position_id === reviewId);
  const [showClosed, setShowClosed] = useState(false);

  // Separate explicit action drawers/inline forms (Local stop vs Exchange stop vs Pyramid Add vs Local Close)
  const [localStopModal, setLocalStopModal] = useState<{ pos: PositionMonitor; price: string; markBe: boolean } | null>(null);
  const [exStopModal, setExStopModal] = useState<{ simulated: boolean; instId: string; direction: Direction; size: number; price: string; mgnMode: string; posSide?: string } | null>(null);
  const [addModal, setAddModal] = useState<{ pos: PositionMonitor; price: string; qty: string; newStop: string } | null>(null);
  const [closeModal, setCloseModal] = useState<{ pos: PositionMonitor; price: string; ratio: string; reason: string } | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (showClosed) {
      api.listPositions("CLOSED").then(setClosedPositions).catch(() => {});
    }
  }, [showClosed]);

  const okxStatus = data.global.okx_status || (data.global.okx_demo_connected ? "CONNECTED_DEMO" : "DISCONNECTED");
  const okxConnected = okxStatus.startsWith("CONNECTED");
  const fw = data.framework_config;
  const discrepancies = data.last_reconcile?.discrepancies || [];
  const lastVerifiedAt = data.last_reconcile?.checked_at;

  // Build unified side-by-side comparison WITHOUT ever merging via logical OR!
  const localPositions = data.position_monitors || [];
  const exchangePositions = okxConnected ? data.global.okx_positions || [] : [];

  const rowsMap = new Map<string, UnifiedRow>();
  for (const lp of localPositions) {
    const instId = resolveDefaultInstId(lp.market, lp.symbol);
    const key = `${lp.market}|${instId}|${lp.direction}`;
    rowsMap.set(key, {
      key,
      market: lp.market,
      symbol: lp.symbol,
      instId,
      direction: lp.direction,
      isExchangeHosted: lp.market !== "A_SHARE",
      localPos: lp,
      exPos: null,
    });
  }
  for (const ep of exchangePositions) {
    const inst = String(ep.inst_id).toUpperCase();
    const m: Market = inst.startsWith("BTC-") ? "BTC" : "US_STOCK";
    const sym = inst.startsWith("BTC-") ? "BTC/USDT" : inst.split("-")[0];
    const dir = ep.direction;
    const key = `${m}|${inst}|${dir}`;
    const existing = rowsMap.get(key);
    if (existing) {
      existing.exPos = ep;
    } else {
      rowsMap.set(key, {
        key,
        market: m,
        symbol: sym,
        instId: inst,
        direction: dir,
        isExchangeHosted: true,
        localPos: null,
        exPos: ep,
      });
    }
  }

  const allRows = Array.from(rowsMap.values());
  const okxRows = allRows.filter((r) => r.isExchangeHosted);
  const ashareRows = allRows.filter((r) => !r.isExchangeHosted);

  const renderExchangeQtyCell = (row: UnifiedRow) => {
    if (!row.isExchangeHosted) return <span className="muted">本地账本（不入 OKX）</span>;
    if (okxStatus === "DISCONNECTED") return <span className="badge badge-neutral">未连接</span>;
    if (okxStatus === "SYNC_FAILED") return <span className="badge badge-danger">同步失败</span>;
    if (!row.exPos) return <span className="mono">0 张（已知空仓）</span>;
    return <span className="mono">{row.exPos.quantity} 张</span>;
  };

  const findDiscrepancy = (row: UnifiedRow) =>
    discrepancies.filter(
      (d) => d.symbol === row.symbol || d.symbol === row.instId
    );

  const submitLocalStop = async () => {
    if (!localStopModal) return;
    setBusy(true);
    try {
      await api.updateStop(localStopModal.pos.position_id, {
        new_stop_price: Number(localStopModal.price),
        mark_breakeven: localStopModal.markBe,
      });
      onToast("已更新本地账本止损（注意：此操作未修改交易所保护单）");
      setLocalStopModal(null);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "更新本地止损失败", true);
    } finally {
      setBusy(false);
    }
  };

  const submitExchangeStop = async () => {
    if (!exStopModal) return;
    setBusy(true);
    try {
      const updated = await api.updateOKXExchangeStop({
        simulated: exStopModal.simulated,
        inst_id: exStopModal.instId,
        direction: exStopModal.direction,
        size: exStopModal.size,
        new_stop_price: Number(exStopModal.price),
        mgn_mode: exStopModal.mgnMode,
        pos_side: exStopModal.posSide,
      });
      onToast(`${exStopModal.instId} 交易所止损已调整至 ${updated.new_stop_price}，请重新对账`);
      setExStopModal(null);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "修改交易所保护止损失败", true);
      onRefresh();
    } finally {
      setBusy(false);
    }
  };

  const submitPyramidAdd = async () => {
    if (!addModal) return;
    setBusy(true);
    try {
      await api.pyramidAdd(addModal.pos.position_id, {
        add_price: Number(addModal.price),
        add_quantity: Number(addModal.qty),
        new_stop_price: addModal.newStop ? Number(addModal.newStop) : undefined,
      });
      onToast(`已完成本地正金字塔加仓记录：${addModal.pos.symbol}`);
      setAddModal(null);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "加仓被护栏拦截", true);
    } finally {
      setBusy(false);
    }
  };

  const submitLocalClose = async () => {
    if (!closeModal) return;
    setBusy(true);
    try {
      await api.closePosition(closeModal.pos.position_id, {
        exit_price: Number(closeModal.price),
        close_ratio: Number(closeModal.ratio) || 1,
        exit_reason: closeModal.reason || "MANUAL_EXIT",
      });
      onToast(`已登记本地平仓：${closeModal.pos.symbol}`);
      setCloseModal(null);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "登记平仓失败", true);
    } finally {
      setBusy(false);
    }
  };

  const handleCloseExchangePos = async (exPos: NonNullable<UnifiedRow["exPos"]>) => {
    if (!window.confirm(`确认向 OKX 市价平仓 ${exPos.inst_id} (${exPos.direction} ${exPos.quantity} 张)？`)) return;
    setBusy(true);
    try {
      await api.closeOKXPosition({
        simulated: data.okx_config?.simulated ?? true,
        inst_id: exPos.inst_id,
        mgn_mode: exPos.mgn_mode || "cross",
        pos_side: exPos.pos_side || undefined,
      });
      onToast(`已提交 OKX 平仓指令：${exPos.inst_id}，请执行对账确认清零`);
      onRefresh();
    } catch (e: any) {
      onToast(e?.message || "OKX 平仓失败", true);
    } finally {
      setBusy(false);
    }
  };

  const omsOrders = data.oms_orders || [];

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      {/* Action Header */}
      <div className="card">
        <div className="card-header" style={{ marginBottom: 0 }}>
          <div>
            <div className="card-title">持仓并列核对与订单管理</div>
            <div className="card-subtitle">
              并列显示本地账本与交易所真实持仓，绝不混用回退；A 股本地录单单独分区，不计入 OKX 对账差异。
            </div>
          </div>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
            <button
              className="btn btn-primary"
              onClick={() =>
                onOpenOrder({
                  channel: "OKX",
                  market: "BTC",
                  symbol: "BTC/USDT",
                  instId: "BTC-USDT-SWAP",
                  direction: "LONG",
                  leverage: 2,
                })
              }
            >
              <Plus size={14} /> OKX 预览下单
            </button>
            <button
              className="btn"
              onClick={() =>
                onOpenOrder({
                  channel: "LOCAL",
                  market: "A_SHARE",
                  symbol: "600519.SH",
                  direction: "LONG",
                  leverage: 1,
                })
              }
            >
              <Plus size={14} /> 本地手工录单
            </button>
            <button className="btn" onClick={onRefresh}>
              <RefreshCw size={13} /> 刷新快照
            </button>
          </div>
        </div>
      </div>

      {/* Section 1: OKX Hosted Positions (BTC + US_STOCK) Side-by-Side Comparison */}
      <div className="card">
        <div className="card-header">
          <div>
            <div className="card-title">OKX 托管标的持仓核对（BTC / 美股永续）({okxRows.length})</div>
            <div className="card-subtitle">
              最后核验时间：{fmtTimeShort(lastVerifiedAt)} · 交易所同步状态：
              {okxStatus === "SYNC_FAILED"
                ? `同步失败（最后有效 ${fmtTimeShort(data.global.okx_last_valid_at)}）`
                : okxStatus === "DISCONNECTED"
                ? "未连接"
                : `已连接（${fmtTimeShort(data.global.okx_synced_at)}）`}
            </div>
          </div>
        </div>

        {okxRows.length === 0 ? (
          <div className="empty-state">
            {okxStatus === "DISCONNECTED"
              ? "OKX 未连接，且本地账本无 BTC / 美股在途持仓。"
              : okxStatus === "SYNC_FAILED"
              ? "OKX 同步失败（不可假定为空仓），本地账本无在途持仓。"
              : "本地账本与 OKX 交易所均确认空仓（0 笔）。"}
          </div>
        ) : (
          <>
            {/* Desktop Table */}
            <div className="table-wrap desktop-table">
              <table>
                <thead>
                  <tr>
                    <th>标的 / 方向</th>
                    <th className="num">本地数量</th>
                    <th className="num">交易所数量</th>
                    <th>保护与对账覆盖</th>
                    <th>分市场加仓进度</th>
                    <th className="num">1R 与盈亏</th>
                    <th>操作（区分本地 / 交易所）</th>
                  </tr>
                </thead>
                <tbody>
                  {okxRows.map((row) => {
                    const diffs = findDiscrepancy(row);
                    const lp = row.localPos;
                    const ep = row.exPos;
                    const pyr = lp ? getPyramidingProgressText(row.market, lp.adds_count, fw) : null;
                    const initR = lp ? Math.abs(lp.avg_entry_price - lp.initial_stop_price) : 0;
                    const isExpanded = expandedKey === row.key;
                    const missingSl = diffs.some((d) => d.type === "MISSING_STOP_LOSS" || d.type === "STOP_LOSS_CHECK_UNAVAILABLE");
                    const qtyMismatch = diffs.some((d) => d.type === "QUANTITY_MISMATCH" || d.type === "MISSING_ON_EXCHANGE" || d.type === "UNTRACKED_ON_EXCHANGE");
                    return (
                      <>
                        <tr key={row.key}>
                          <td>
                            <button
                              className="btn btn-sm btn-icon"
                              style={{ marginRight: 6 }}
                              onClick={() => setExpandedKey(isExpanded ? null : row.key)}
                              aria-label="展开交易想法生命周期"
                            >
                              {isExpanded ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
                            </button>
                            <strong>{row.symbol}</strong>{" "}
                            <span className={`badge ${row.direction === "LONG" ? "badge-long" : "badge-short"}`}>{row.direction}</span>
                            <div className="muted" style={{ fontSize: 11, marginLeft: 28 }}>{row.instId}</div>
                          </td>
                          <td className="num">
                            {lp ? (
                              <>
                                <div>{lp.quantity}</div>
                                <div className="muted" style={{ fontSize: 11 }}>均价 {fmtPrice(lp.avg_entry_price)}</div>
                              </>
                            ) : (
                              <span className="neg">0（本地无记录）</span>
                            )}
                          </td>
                          <td className="num">
                            {renderExchangeQtyCell(row)}
                            {ep && <div className="muted" style={{ fontSize: 11 }}>均价 {fmtPrice(ep.avg_price)} · {ep.leverage}x</div>}
                          </td>
                          <td>
                            <div style={{ display: "flex", flexDirection: "column", gap: 4 }}>
                              {lp && (
                                <span style={{ fontSize: 11.5 }}>
                                  本地止损：<strong className="mono">{fmtPrice(lp.current_stop_price)}</strong>
                                </span>
                              )}
                              {missingSl ? (
                                <span className="badge badge-danger"><ShieldAlert size={11} /> 交易所保护单缺失/未知</span>
                              ) : qtyMismatch ? (
                                <span className="badge badge-danger">双方数量不符</span>
                              ) : data.last_reconcile?.status === "MATCHED" ? (
                                <span className="badge badge-ok">已核验保护覆盖</span>
                              ) : (
                                <span className="badge badge-warn">待对账核验保护</span>
                              )}
                            </div>
                          </td>
                          <td>
                            {pyr ? (
                              <span className={`badge ${pyr.reachedCap ? "badge-neutral" : "badge-accent"}`}>
                                {pyr.text}
                              </span>
                            ) : (
                              <span className="muted">—</span>
                            )}
                          </td>
                          <td className="num">
                            {lp ? (
                              <>
                                <div className={lp.unrealized_r >= 0 ? "pos" : "neg"} style={{ fontWeight: 700 }}>
                                  {lp.unrealized_r >= 0 ? "+" : ""}{lp.unrealized_r.toFixed(2)}R
                                </div>
                                <div className="muted" style={{ fontSize: 10.5 }}>1R={fmtPrice(initR)}（首仓）</div>
                              </>
                            ) : ep ? (
                              <div className={ep.unrealized_pnl >= 0 ? "pos" : "neg"}>${fmtNum(ep.unrealized_pnl)}</div>
                            ) : (
                              "—"
                            )}
                          </td>
                          <td>
                            <div style={{ display: "flex", gap: 4, flexWrap: "wrap" }}>
                              {lp && (
                                <>
                                  <button
                                    className="btn btn-sm"
                                    onClick={() =>
                                      setLocalStopModal({
                                        pos: lp,
                                        price: String(lp.current_stop_price),
                                        markBe: Boolean(lp.breakeven_activated),
                                      })
                                    }
                                  >
                                    记录本地止损
                                  </button>
                                  <button
                                    className="btn btn-sm"
                                    disabled={pyr?.reachedCap}
                                    onClick={() =>
                                      setAddModal({
                                        pos: lp,
                                        price: String(lp.mark_price || lp.avg_entry_price),
                                        qty: String(Number((lp.initial_quantity * (pyr?.nextRatio ?? 0.5)).toFixed(4))),
                                        newStop: String(lp.suggested_breakeven_stop || lp.current_stop_price),
                                      })
                                    }
                                  >
                                    记加仓
                                  </button>
                                  <button
                                    className="btn btn-sm"
                                    onClick={() =>
                                      setCloseModal({
                                        pos: lp,
                                        price: String(lp.mark_price || lp.avg_entry_price),
                                        ratio: "1",
                                        reason: "MANUAL_EXIT",
                                      })
                                    }
                                  >
                                    记本地平仓
                                  </button>
                                </>
                              )}
                              {ep && (
                                <>
                                  <button
                                    className="btn btn-warn btn-sm"
                                    onClick={() =>
                                      setExStopModal({
                                        simulated: data.okx_config?.simulated ?? true,
                                        instId: ep.inst_id,
                                        direction: ep.direction,
                                        size: ep.quantity,
                                        price: String(lp?.current_stop_price || ep.avg_price),
                                        mgnMode: ep.mgn_mode || "cross",
                                        posSide: ep.pos_side || undefined,
                                      })
                                    }
                                  >
                                    修改交易所保护单
                                  </button>
                                  <button
                                    className="btn btn-danger btn-sm"
                                    disabled={busy}
                                    onClick={() => void handleCloseExchangePos(ep)}
                                  >
                                    OKX 平仓
                                  </button>
                                </>
                              )}
                            </div>
                          </td>
                        </tr>
                        {isExpanded && (
                          <tr key={`${row.key}-exp`}>
                            <td colSpan={7} style={{ background: "var(--bg-0)", padding: 12 }}>
                              <div className="kpi-label">交易想法生命周期与护栏明细 ({row.symbol} · {row.direction})</div>
                              {lp ? (
                                <div className="grid-3" style={{ fontSize: 12 }}>
                                  <div>
                                    <div><strong>① 首仓锚点（固定 1R 口径）</strong></div>
                                    <div className="muted">入场时间：{fmtTimeShort(lp.entry_time)} · 首仓量 {lp.initial_quantity}</div>
                                    <div className="muted">首仓均价 {fmtPrice(lp.avg_entry_price)} · 初始止损 {fmtPrice(lp.initial_stop_price)}（1R = {fmtPrice(initR)}）</div>
                                  </div>
                                  <div>
                                    <div><strong>② 正金字塔滚仓状态</strong></div>
                                    <div className="muted">{pyr?.text}</div>
                                    <div className="muted">
                                      方向提示：
                                      {row.direction === "LONG"
                                        ? "多头仅允许价格高于均价且达触发 R 后顺势加仓，同步上移止损"
                                        : "空头仅允许价格低于均价且达触发 R 后顺势加仓，同步下移止损"}
                                    </div>
                                  </div>
                                  <div>
                                    <div><strong>③ 保护与对账差异</strong></div>
                                    <div className="muted">保本触发：{lp.breakeven_activated ? "已记录保本" : "尚未保本"} · 持仓天数 {lp.days_held} 天</div>
                                    {diffs.length > 0 ? (
                                      <div className="neg">{diffs.map((d) => `${d.type}: ${d.detail}`).join("；")}</div>
                                    ) : (
                                      <div className="pos">当前无记录对账差异</div>
                                    )}
                                  </div>
                                </div>
                              ) : (
                                <div className="warn-box">
                                  该仓位存在于 OKX 交易所，但本地账本无对应记录（UNTRACKED_ON_EXCHANGE）。请先核查历史委托决定补录或平仓。
                                </div>
                              )}
                            </td>
                          </tr>
                        )}
                      </>
                    );
                  })}
                </tbody>
              </table>
            </div>

            {/* Mobile Card List (390px: discrepancies & missing stops visible without horizontal scroll!) */}
            <div className="mobile-cards">
              {okxRows.map((row) => {
                const diffs = findDiscrepancy(row);
                const lp = row.localPos;
                const ep = row.exPos;
                const pyr = lp ? getPyramidingProgressText(row.market, lp.adds_count, fw) : null;
                return (
                  <div key={row.key} className="mobile-card" style={{ borderColor: diffs.length > 0 ? "rgba(239,68,68,0.5)" : undefined }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                      <strong>{row.symbol} ({row.direction})</strong>
                      {diffs.length > 0 ? (
                        <span className="badge badge-danger">存在差异/缺保护</span>
                      ) : (
                        <span className="badge badge-ok">保护正常</span>
                      )}
                    </div>
                    <div className="metric-row"><span>本地数量</span><span className="mono">{lp ? lp.quantity : "0（无记录）"}</span></div>
                    <div className="metric-row"><span>交易所数量</span>{renderExchangeQtyCell(row)}</div>
                    <div className="metric-row"><span>本地止损</span><span className="mono">{lp ? fmtPrice(lp.current_stop_price) : "—"}</span></div>
                    {pyr && <div className="metric-row"><span>加仓进度</span><span>{pyr.text}</span></div>}
                    <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                      {lp && (
                        <button className="btn btn-sm" onClick={() => setLocalStopModal({ pos: lp, price: String(lp.current_stop_price), markBe: Boolean(lp.breakeven_activated) })}>
                          记录本地止损
                        </button>
                      )}
                      {ep && (
                        <button className="btn btn-warn btn-sm" onClick={() => setExStopModal({ simulated: data.okx_config?.simulated ?? true, instId: ep.inst_id, direction: ep.direction, size: ep.quantity, price: String(lp?.current_stop_price || ep.avg_price), mgnMode: ep.mgn_mode || "cross", posSide: ep.pos_side || undefined })}>
                          改交易所保护单
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </>
        )}
      </div>

      {/* Section 2: A-Share Local Manual Positions (Strictly Excluded from OKX Diff) */}
      <div className="card">
        <div className="card-header">
          <div>
            <div className="card-title">A 股本地手工记录 ({ashareRows.length})</div>
            <div className="card-subtitle">仅本地账本托管（遵守 T+1 与 A1 最多加仓 1 次护栏），不计入 OKX 差异统计</div>
          </div>
        </div>
        {ashareRows.length === 0 ? (
          <div className="empty-state">当前无 A 股本地在途持仓。</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>标的</th>
                  <th className="num">数量（股）</th>
                  <th className="num">均价 / 现价</th>
                  <th className="num">本地止损</th>
                  <th>加仓进度 (A1)</th>
                  <th className="num">浮盈 R</th>
                  <th>本地操作</th>
                </tr>
              </thead>
              <tbody>
                {ashareRows.map((row) => {
                  const lp = row.localPos!;
                  const pyr = getPyramidingProgressText("A_SHARE", lp.adds_count, fw);
                  return (
                    <tr key={row.key}>
                      <td><strong>{lp.symbol}</strong> <span className="badge badge-long">LONG</span></td>
                      <td className="num">{lp.quantity}</td>
                      <td className="num">{fmtPrice(lp.avg_entry_price)} / {fmtPrice(lp.mark_price)}</td>
                      <td className="num">{fmtPrice(lp.current_stop_price)}</td>
                      <td><span className={`badge ${pyr.reachedCap ? "badge-neutral" : "badge-accent"}`}>{pyr.text}</span></td>
                      <td className={`num ${lp.unrealized_r >= 0 ? "pos" : "neg"}`}>{lp.unrealized_r >= 0 ? "+" : ""}{lp.unrealized_r.toFixed(2)}R</td>
                      <td>
                        <div style={{ display: "flex", gap: 4 }}>
                          <button className="btn btn-sm" onClick={() => setLocalStopModal({ pos: lp, price: String(lp.current_stop_price), markBe: Boolean(lp.breakeven_activated) })}>记录本地止损</button>
                          <button className="btn btn-sm" disabled={pyr.reachedCap} onClick={() => setAddModal({ pos: lp, price: String(lp.mark_price), qty: String(Math.floor(lp.initial_quantity * 0.5)), newStop: String(lp.suggested_breakeven_stop) })}>记加仓</button>
                          <button className="btn btn-sm" onClick={() => setCloseModal({ pos: lp, price: String(lp.mark_price), ratio: "1", reason: "MANUAL_EXIT" })}>记平仓</button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Section 3: OMS Orders & Partial Fill / Canceled Breakdown */}
      <div className="card">
        <div className="card-header">
          <div>
            <div className="card-title">OMS 委托、成交与已撤余量 ({omsOrders.length})</div>
            <div className="card-subtitle">独立展示委托数量、累计成交、已撤余量与费用；部分成交后撤余量完整保留已成交数量</div>
          </div>
        </div>
        {omsOrders.length === 0 ? (
          <div className="empty-state">暂无 OMS 委托记录。</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>客户端单号 (clOrdId)</th>
                  <th>合约 / 方向</th>
                  <th className="num">委托量</th>
                  <th className="num">累计成交</th>
                  <th className="num">已撤/未成余量</th>
                  <th className="num">成交均价</th>
                  <th className="num">费用</th>
                  <th>状态</th>
                  <th>来源 / 更新时间</th>
                </tr>
              </thead>
              <tbody>
                {omsOrders.map((o) => {
                  const st = OMS_STATE_META[o.state] || { label: o.state, badgeClass: "badge-neutral" };
                  const rem = Math.max(0, Number(o.requested_sz || 0) - Number(o.filled_sz || 0));
                  return (
                    <tr key={o.cl_ord_id}>
                      <td className="mono" style={{ fontSize: 11.5 }}>{o.cl_ord_id}</td>
                      <td>
                        <strong>{o.inst_id}</strong>{" "}
                        <span className={`badge ${o.direction === "LONG" ? "badge-long" : "badge-short"}`}>{o.direction}</span>
                        <span className="muted" style={{ fontSize: 11, marginLeft: 4 }}>{o.leverage}x</span>
                      </td>
                      <td className="num">{o.requested_sz}</td>
                      <td className="num pos">{o.filled_sz}</td>
                      <td className="num muted">{rem > 0 ? rem : 0}</td>
                      <td className="num">{o.avg_fill_price > 0 ? fmtPrice(o.avg_fill_price) : "—"}</td>
                      <td className="num">{o.fee_paid ? fmtNum(o.fee_paid, 4) : "0"}</td>
                      <td>
                        <span className={`badge ${st.badgeClass}`}>{st.label}</span>
                        {o.error_msg && <div className="neg" style={{ fontSize: 10.5, maxWidth: 200, whiteSpace: "normal" }}>{o.error_msg}</div>}
                      </td>
                      <td style={{ fontSize: 11 }} className="muted">
                        {o.source} · {fmtTimeShort(o.updated_at)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Section 4: Closed Trades Review */}
      <div className="card">
        <div className="card-header" style={{ marginBottom: showClosed ? 10 : 0 }}>
          <div className="card-title">历史已平仓复盘</div>
          <button className="btn btn-sm" onClick={() => setShowClosed((v) => !v)}>
            {showClosed ? "收起" : "展开历史平仓记录"}
          </button>
        </div>
        {showClosed && (
          closedPositions.length === 0 ? (
            <div className="empty-state">暂无历史已平仓记录。</div>
          ) : (
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>市场 / 标的</th>
                    <th>方向</th>
                    <th className="num">均价</th>
                    <th className="num">数量</th>
                    <th className="num">已实现盈亏</th>
                    <th>备注 / 平仓时间</th>
                    <th>执行评价</th>
                  </tr>
                </thead>
                <tbody>
                  {closedPositions.map((c) => (
                    <tr key={c.position_id}>
                      <td>{MARKET_LABELS[c.market as Market] || c.market} · <strong>{c.symbol}</strong></td>
                      <td><span className={`badge ${c.direction === "LONG" ? "badge-long" : "badge-short"}`}>{c.direction}</span></td>
                      <td className="num">{fmtPrice(c.avg_entry_price)}</td>
                      <td className="num">{c.initial_quantity}</td>
                      <td className={`num ${Number(c.realized_pnl) >= 0 ? "pos" : "neg"}`}>{fmtNum(Number(c.realized_pnl))}</td>
                      <td className="muted" style={{ fontSize: 11.5 }}>{c.notes || "—"} · {fmtTimeShort(c.exit_time)}</td>
                      <td><button className="btn btn-sm" onClick={() => setReviewId(c.position_id)}>
                        {c.review?.label || "待复盘"}
                      </button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )
        )}
      </div>

      {reviewing && <TradeReview key={reviewId} trade={reviewing} onClose={() => setReviewId("")}
        onSaved={review => {
          setClosedPositions(rows => rows.map(row => row.position_id === reviewId ? { ...row, review } : row));
          setReviewId("");
        }} />}

      {/* Inline Action Modals (Strictly separated actions!) */}
      {localStopModal && (
        <div className="drawer-overlay" onClick={() => setLocalStopModal(null)}>
          <div className="card" style={{ width: "min(420px, 94vw)", margin: "auto" }} onClick={(e) => e.stopPropagation()}>
            <div className="card-header">
              <div className="card-title">记录本地止损（仅写本地账本）</div>
            </div>
            <div className="warn-box" style={{ marginBottom: 10 }}>
              注意：此操作仅更新本地账本记录，<strong>不会</strong>向 OKX 发送或修改交易所保护单！
            </div>
            <div className="field">
              <label>新本地止损价（{localStopModal.pos.symbol} {localStopModal.pos.direction}）</label>
              <input type="number" step="any" value={localStopModal.price} onChange={(e) => setLocalStopModal({ ...localStopModal, price: e.target.value })} />
            </div>
            <label style={{ display: "flex", gap: 6, alignItems: "center", marginTop: 10, fontSize: 12 }}>
              <input type="checkbox" checked={localStopModal.markBe} onChange={(e) => setLocalStopModal({ ...localStopModal, markBe: e.target.checked })} />
              标记已触发保本（breakeven_activated）
            </label>
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 14 }}>
              <button className="btn" onClick={() => setLocalStopModal(null)}>取消</button>
              <button className="btn btn-primary" disabled={busy} onClick={() => void submitLocalStop()}>仅保存本地止损</button>
            </div>
          </div>
        </div>
      )}

      {exStopModal && (
        <div className="drawer-overlay" onClick={() => setExStopModal(null)}>
          <div className="card" style={{ width: "min(440px, 94vw)", margin: "auto" }} onClick={(e) => e.stopPropagation()}>
            <div className="card-header">
              <div className="card-title">修改 OKX 交易所保护止损单</div>
            </div>
            <div className="info-box" style={{ marginBottom: 10 }}>
              <strong className={exStopModal.simulated ? "" : "neg"}>{exStopModal.simulated ? "模拟盘" : "实盘"} · {exStopModal.instId} · {exStopModal.size} 张</strong>
              <div>核实新止损覆盖全仓后，再撤销系统管理的旧止损。其他委托和本地止损保持原样。</div>
            </div>
            <div className="field">
              <label>新交易所止损触发价（{exStopModal.direction}）</label>
              <input type="number" step="any" value={exStopModal.price} onChange={(e) => setExStopModal({ ...exStopModal, price: e.target.value })} />
            </div>
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 14 }}>
              <button className="btn" onClick={() => setExStopModal(null)}>取消</button>
              <button className="btn btn-warn" disabled={busy || !(Number(exStopModal.price) > 0) || data.okx_config?.simulated !== exStopModal.simulated} onClick={() => void submitExchangeStop()}>提交修改交易所保护单</button>
            </div>
          </div>
        </div>
      )}

      {addModal && (
        <div className="drawer-overlay" onClick={() => setAddModal(null)}>
          <div className="card" style={{ width: "min(440px, 94vw)", margin: "auto" }} onClick={(e) => e.stopPropagation()}>
            <div className="card-header">
              <div className="card-title">记录正金字塔浮盈加仓（{addModal.pos.symbol} {addModal.pos.direction}）</div>
            </div>
            <div className="info-box" style={{ marginBottom: 10 }}>
              {getPyramidingProgressText(addModal.pos.market, addModal.pos.adds_count, fw).text} · 严禁浮亏摊平，加仓须同步
              {addModal.pos.direction === "LONG" ? "上移" : "下移"}全仓保护止损。
            </div>
            <div className="form-grid">
              <div className="field">
                <label>加仓成交价</label>
                <input type="number" step="any" value={addModal.price} onChange={(e) => setAddModal({ ...addModal, price: e.target.value })} />
              </div>
              <div className="field">
                <label>加仓数量</label>
                <input type="number" step="any" value={addModal.qty} onChange={(e) => setAddModal({ ...addModal, qty: e.target.value })} />
              </div>
              <div className="field">
                <label>同步移动后的全仓止损价</label>
                <input type="number" step="any" value={addModal.newStop} onChange={(e) => setAddModal({ ...addModal, newStop: e.target.value })} />
              </div>
            </div>
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 14 }}>
              <button className="btn" onClick={() => setAddModal(null)}>取消</button>
              <button className="btn btn-primary" disabled={busy} onClick={() => void submitPyramidAdd()}>确认记录加仓</button>
            </div>
          </div>
        </div>
      )}

      {closeModal && (
        <div className="drawer-overlay" onClick={() => setCloseModal(null)}>
          <div className="card" style={{ width: "min(420px, 94vw)", margin: "auto" }} onClick={(e) => e.stopPropagation()}>
            <div className="card-header">
              <div className="card-title">登记本地平仓（{closeModal.pos.symbol}）</div>
            </div>
            <div className="form-grid">
              <div className="field">
                <label>平仓成交价</label>
                <input type="number" step="any" value={closeModal.price} onChange={(e) => setCloseModal({ ...closeModal, price: e.target.value })} />
              </div>
              <div className="field">
                <label>平仓比例 (0~1)</label>
                <input type="number" step="0.1" min="0.1" max="1" value={closeModal.ratio} onChange={(e) => setCloseModal({ ...closeModal, ratio: e.target.value })} />
              </div>
              <div className="field">
                <label>离场原因</label>
                <input value={closeModal.reason} onChange={(e) => setCloseModal({ ...closeModal, reason: e.target.value })} />
              </div>
            </div>
            <div style={{ display: "flex", justifyContent: "flex-end", gap: 8, marginTop: 14 }}>
              <button className="btn" onClick={() => setCloseModal(null)}>取消</button>
              <button className="btn btn-danger" disabled={busy} onClick={() => void submitLocalClose()}>确认登记平仓</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
