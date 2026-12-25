import { useEffect, useRef, useState } from "react";
import { CheckCircle2, ClipboardList, ShieldAlert, TrendingUp } from "lucide-react";
import { api, type Market } from "../api";
import type { CrossPageContext, PrimaryPage } from "../types/navigation";
import { fmtNum, fmtPrice, MARKET_LABELS } from "../utils/format";

interface Props {
  isLost: boolean;
  refreshTrigger?: string | number | null;
  onNavigate: (page: PrimaryPage, ctx?: CrossPageContext) => void;
  onRefresh?: () => void;
  onToast?: (msg: string, isError?: boolean) => void;
}

function entryLimit(direction: string, price: number) {
  if (direction === "LONG") return "做多最高价 " + fmtPrice(price);
  if (direction === "SHORT") return "做空最低价 " + fmtPrice(price);
  return "方向待核验";
}

export function ActionPlaybookPanel({
  isLost,
  refreshTrigger,
  onNavigate,
  onRefresh,
  onToast,
}: Props) {
  const [playbook, setPlaybook] = useState<any | null>(null);
  const [loading, setLoading] = useState(true);
  const requestId = useRef(0);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [fillDraft, setFillDraft] = useState<{
    cand: any;
    fillPrice: string;
    qty: string;
  } | null>(null);

  const loadPlaybook = async () => {
    if (isLost) return;
    const id = ++requestId.current;
    setLoading(true);
    setFillDraft(null);
    try {
      const res = await api.getTodayPlaybook(8);
      if (id !== requestId.current) return;
      const groups = ["must_exit", "move_to_breakeven", "pyramid_addons", "top_new_candidates"];
      const complete = groups.every((key) =>
        Array.isArray(res?.[key]) && res.counts?.[key] === res[key].length
      );
      setPlaybook(complete ? res : null);
    } catch {
      if (id === requestId.current) setPlaybook(null);
    } finally {
      if (id === requestId.current) setLoading(false);
    }
  };

  useEffect(() => {
    void loadPlaybook();
    return () => { requestId.current += 1; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isLost, refreshTrigger]);

  if (isLost) return null;

  const mustExit: any[] = playbook?.must_exit || [];
  const moveBe: any[] = playbook?.move_to_breakeven || [];
  const pyramidAddons: any[] = playbook?.pyramid_addons || [];
  const topCands: any[] = playbook?.top_new_candidates || [];
  const candidatesUnknown = playbook?.candidates_available === false;
  const adjustments = moveBe.length + pyramidAddons.length;
  const empty = !mustExit.length && !adjustments && !topCands.length;

  const handleApplyBreakeven = async (item: any) => {
    if (!item?.position_id || busyKey) return;
    if (!window.confirm(`仅将 ${item.symbol} 本地止损记为 ${fmtPrice(item.recommended_stop)}？不会修改交易所保护单。`)) return;
    setBusyKey(`be:${item.position_id}`);
    try {
      await api.updateStop(item.position_id, {
        new_stop_price: Number(item.recommended_stop),
        mark_breakeven: true,
      });
      onToast?.(`${item.symbol} 本地止损已记录为 ${fmtPrice(item.recommended_stop)}，未修改交易所保护单`);
      await loadPlaybook();
      onRefresh?.();
    } catch (e: any) {
      onToast?.(e?.message || "更新保本止损失败", true);
    } finally {
      setBusyKey(null);
    }
  };

  const handleConfirmRecordFill = async () => {
    if (!fillDraft || busyKey) return;
    const { cand, fillPrice, qty } = fillDraft;
    setBusyKey(`fill:${cand.symbol}`);
    try {
      await api.recordPlaybookFill({
        market: cand.market as Market,
        symbol: cand.symbol,
        direction: cand.direction,
        actual_fill_price: Number(fillPrice),
        planned_entry_price: Number(cand.planned_entry_price),
        max_chase_open_price: Number(cand.max_chase_open_price),
        quantity: Number(qty),
        stop_price: Number(cand.initial_stop_price),
        conviction_tier: cand.conviction_tier,
        strategy_name: playbook?.rule_version || "v3.2-okx-rolling",
        reason: cand.reason,
      });
      onToast?.(`已按作战计划转入本地持仓：${cand.symbol} ${qty} 股/张 @ ${fillPrice}`);
      setFillDraft(null);
      await loadPlaybook();
      onRefresh?.();
    } catch (e: any) {
      onToast?.(e?.message || "登记本地成交失败", true);
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <section
      className={empty ? "panel quiet-playbook" : "panel"}
      aria-label="今日待执行动作清单"
      data-testid="morning-action-playbook"
      aria-busy={loading}
    >
      <div className="between">
        <h2 className="row"><ClipboardList size={17} /> 今日待办</h2>
        {loading ? <small role="status">正在核对…</small> : !playbook || candidatesUnknown ? (
          <button className="btn btn-sm" disabled={Boolean(busyKey)} onClick={() => void loadPlaybook()}>重试读取</button>
        ) : empty ? <small>暂无待办或新候选</small> : null}
      </div>
      {!loading && !playbook && <p role="alert" className="amber">清单读取失败或不完整，待办数量未知。</p>}
      {!loading && candidatesUnknown && <p role="alert" className="amber">候选读取失败，请重试。持仓提醒仍可查看。</p>}
      {!loading && playbook && !empty && (
      <div className="task-grid">
        {mustExit.length > 0 && <div className="record-card">
          <div className="between" style={{ marginBottom: 8 }}>
            <strong className="row" style={{ gap: 6 }}>
              <ShieldAlert size={15} /> 待核对离场
            </strong>
            <span className="chip red">
              {mustExit.length} 笔
            </span>
          </div>
            <div style={{ display: "grid", gap: 8 }}>
              {mustExit.map((item) => (
                <div key={item.position_id} className="warn-box" style={{ padding: 8 }}>
                  <div className="between" style={{ flexWrap: "wrap", gap: 4 }}>
                    <strong>
                      {item.symbol} {item.name}
                    </strong>
                    <span className="chip red">{item.t_plus_one_locked ? "T+1锁定" : "开盘离场"}</span>
                  </div>
                  <div style={{ fontSize: 12, marginTop: 4 }}>{item.action_reason}</div>
                  <button
                    type="button"
                    className="btn btn-sm"
                    style={{ marginTop: 6 }}
                    onClick={() =>
                      onNavigate("positions", { market: item.market, symbol: item.symbol, direction: item.direction })
                    }
                  >
                    前往登记平仓
                  </button>
                </div>
              ))}
            </div>
        </div>}

        {adjustments > 0 && <div className="record-card">
          <div className="between" style={{ marginBottom: 8 }}>
            <strong className="row" style={{ gap: 6 }}>
              <CheckCircle2 size={15} /> 保本与加仓提醒
            </strong>
            <span className="chip amber">
              {adjustments} 项
            </span>
          </div>
            <div style={{ display: "grid", gap: 8 }}>
              {pyramidAddons.map((item) => (
                <div key={`pyr:${item.position_id}`} className="info-box" style={{ padding: 8 }}>
                  <div className="between" style={{ flexWrap: "wrap", gap: 4 }}>
                    <strong>
                      {item.symbol} {item.name}
                    </strong>
                    <span className="chip blue">{item.pyramid_plan?.label || "4:2:1浮盈加仓"}</span>
                  </div>
                  <div className="mono" style={{ fontSize: 12, marginTop: 4 }}>
                    首仓 +{item.pyramid_plan?.current_initial_r}R · 建议加{" "}
                    <strong>{item.pyramid_plan?.suggested_add_qty}</strong> · 建议全仓止损价{" "}
                    <strong>{fmtPrice(item.pyramid_plan?.suggested_lifted_stop)}</strong>
                  </div>
                  <button
                    type="button"
                    className="btn btn-sm btn-primary"
                    style={{ marginTop: 6 }}
                    onClick={() =>
                      onNavigate("positions", { market: item.market, symbol: item.symbol, direction: item.direction })
                    }
                  >
                    前往核对滚仓加仓
                  </button>
                </div>
              ))}
              {moveBe.map((item) => (
                <div key={item.position_id} className="info-box" style={{ padding: 8 }}>
                  <div className="between" style={{ flexWrap: "wrap", gap: 4 }}>
                    <strong>
                      {item.symbol} {item.name}
                    </strong>
                    <span className="chip green">峰值 +{item.peak_r}R</span>
                  </div>
                  <div className="mono" style={{ fontSize: 12, marginTop: 4 }}>
                    原止损 {fmtPrice(item.current_stop_price)} → 含费保本{" "}
                    <strong>{fmtPrice(item.recommended_stop)}</strong>
                  </div>
                  <button
                    type="button"
                    className="btn btn-sm btn-primary"
                    style={{ marginTop: 6 }}
                    disabled={Boolean(busyKey)}
                    onClick={() => void handleApplyBreakeven(item)}
                  >
                    仅记本地止损
                  </button>
                </div>
              ))}
            </div>
        </div>}

        {topCands.length > 0 && <div className="record-card">
          <div className="between" style={{ marginBottom: 8 }}>
            <strong className="row" style={{ gap: 6 }}>
              <TrendingUp size={15} /> 新候选
            </strong>
            <span className="chip blue">
              {topCands.length} 个
            </span>
          </div>
            <div style={{ display: "grid", gap: 8, maxHeight: 280, overflowY: "auto" }}>
              {topCands.map((cand) => (
                <div
                  key={`${cand.market}:${cand.symbol}:${cand.direction}:${cand.signal_date}`}
                  style={{
                    border: "1px solid var(--line, rgba(148,163,184,0.2))",
                    borderRadius: 8,
                    padding: 8,
                    fontSize: 12.5,
                  }}
                >
                  <div className="between" style={{ flexWrap: "wrap", gap: 4 }}>
                    <strong>
                      {cand.rank_index ? `#${cand.rank_index} ` : ""}
                      {cand.symbol} {cand.name}
                    </strong>
                    <span className="chip" style={{ whiteSpace: "normal" }}>
                      {MARKET_LABELS[cand.market as Market]} · {cand.industry}
                      {cand.industry_max_slots
                        ? ` (${cand.industry_occupied_slots}/${cand.industry_max_slots}席)`
                        : ""}
                    </span>
                  </div>
                  <div className="mono" style={{ marginTop: 4 }}>
                    参考价 {fmtPrice(cand.planned_entry_price)} ·{" "}
                    <span className="amber">
                      {entryLimit(cand.direction, cand.max_chase_open_price)}
                    </span>{" "}
                    · 止损 {fmtPrice(cand.initial_stop_price)}
                  </div>
                  <div className="mono muted" style={{ fontSize: 11.5, marginTop: 2 }}>
                    建议 {cand.suggested_lot_qty} ({cand.lot_unit_label}) · 约{" "}
                    {fmtNum(cand.estimated_notional_ccy)} {cand.currency}
                  </div>
                  <div className="row" style={{ gap: 6, marginTop: 6, flexWrap: "wrap" }}>
                    {cand.is_manual_broker_market && (
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        onClick={() =>
                          setFillDraft({
                            cand,
                            fillPrice: String(cand.planned_entry_price),
                            qty: String(cand.suggested_lot_qty),
                          })
                        }
                      >
                        登记本地成交
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() =>
                        onNavigate("signals", {
                          section: "signals",
                          market: cand.market,
                          symbol: cand.symbol,
                          direction: cand.direction,
                          signalDate: cand.signal_date,
                        })
                      }
                    >
                      看K线
                    </button>
                  </div>
                </div>
              ))}
            </div>
        </div>}
      </div>
      )}

      {fillDraft && (
        <div className="info-box" style={{ marginTop: 12 }}>
          <div className="between" style={{ marginBottom: 8, flexWrap: "wrap", gap: 6 }}>
            <strong>
              登记本地成交 · {fillDraft.cand.symbol} {fillDraft.cand.name}（{entryLimit(fillDraft.cand.direction, fillDraft.cand.max_chase_open_price)} · 初始止损{" "}
              {fmtPrice(fillDraft.cand.initial_stop_price)}）
            </strong>
            <button type="button" className="btn btn-sm" onClick={() => setFillDraft(null)}>
              取消
            </button>
          </div>
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <label style={{ fontSize: 12.5 }}>
              实际成交均价：
              <input
                type="number"
                step="0.01"
                className="control-input"
                style={{ width: 120, marginLeft: 6 }}
                value={fillDraft.fillPrice}
                onChange={(e) => setFillDraft({ ...fillDraft, fillPrice: e.target.value })}
              />
            </label>
            <label style={{ fontSize: 12.5 }}>
              成交整手股数：
              <input
                type="number"
                step="100"
                className="control-input"
                style={{ width: 120, marginLeft: 6 }}
                value={fillDraft.qty}
                onChange={(e) => setFillDraft({ ...fillDraft, qty: e.target.value })}
              />
            </label>
            <button
              type="button"
              className="btn btn-sm btn-primary"
              disabled={busyKey === `fill:${fillDraft.cand.symbol}`}
              onClick={() => void handleConfirmRecordFill()}
            >
              确认写入本地持仓（经统一事前风控）
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
