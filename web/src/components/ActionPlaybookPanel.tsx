import { useEffect, useState } from "react";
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

export function ActionPlaybookPanel({
  isLost,
  refreshTrigger,
  onNavigate,
  onRefresh,
  onToast,
}: Props) {
  const [playbook, setPlaybook] = useState<any | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [fillDraft, setFillDraft] = useState<{
    cand: any;
    fillPrice: string;
    qty: string;
  } | null>(null);

  const loadPlaybook = async () => {
    if (isLost) return;
    setLoading(true);
    try {
      const res = await api.getTodayPlaybook(8);
      setPlaybook(res);
    } catch {
      // Non-blocking diagnostic panel
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void loadPlaybook();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isLost, refreshTrigger]);

  if (isLost) return null;

  const mustExit: any[] = playbook?.must_exit || [];
  const moveBe: any[] = playbook?.move_to_breakeven || [];
  const pyramidAddons: any[] = playbook?.pyramid_addons || [];
  const topCands: any[] = playbook?.top_new_candidates || [];
  const beTriggerR = playbook?.breakeven_trigger_r ?? 2.5;
  const maLabel = playbook?.trailing_ma_label || "MA30";
  const indCap = playbook?.max_positions_per_industry || 3;

  const handleApplyBreakeven = async (item: any) => {
    if (!item?.position_id || busyKey) return;
    setBusyKey(`be:${item.position_id}`);
    try {
      await api.updateStop(item.position_id, {
        new_stop_price: Number(item.recommended_stop),
        mark_breakeven: true,
      });
      onToast?.(`已将 ${item.symbol} 保护止损上移至含费保本位 ${fmtPrice(item.recommended_stop)}`);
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
      onToast?.(e?.message || "一键转持仓被风控拦截", true);
    } finally {
      setBusyKey(null);
    }
  };

  return (
    <section
      className="panel"
      aria-label="今日待执行动作清单"
      data-testid="morning-action-playbook"
    >
      <div className="between" style={{ marginBottom: 12, flexWrap: "wrap", gap: 8 }}>
        <div>
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <ClipboardList size={18} />
            <h2>今日待执行动作清单（早盘作战卡）</h2>
            <span className="chip blue" style={{ whiteSpace: "normal" }}>
              {maLabel} 趋势跟踪 · +{beTriggerR}R 含费保本 · OKX 4:2:1 浮盈滚仓 · A股同行业≤{indCap}席
            </span>
          </div>
          <small>
            直接汇总「必卖离场」「+{beTriggerR}R 推保本 / +1.25R·+2.50R 浮盈滚仓」与「新开仓最高允许追高价 / 整手张数」
          </small>
        </div>
        <small className="muted">{loading ? "同步中..." : `在途健康持有 ${playbook?.counts?.healthy_holds ?? 0} 笔`}</small>
      </div>

      <div className="grid-3">
        {/* Column 1: Must Exit */}
        <div className="record-card">
          <div className="between" style={{ marginBottom: 8 }}>
            <strong className="row" style={{ gap: 6 }}>
              <ShieldAlert size={15} /> ① 今日必卖 / 离场
            </strong>
            <span className={`chip ${mustExit.length > 0 ? "red" : "green"}`}>
              {mustExit.length} 笔
            </span>
          </div>
          {mustExit.length === 0 ? (
            <small className="muted">当前无破位 {maLabel} 或大势转向的待平仓标的。</small>
          ) : (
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
                      onNavigate("positions", { market: item.market, symbol: item.symbol })
                    }
                  >
                    前往登记平仓
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Column 2: Move Stop to +2.5R Cost-Buffered Breakeven & PYR2 4:2:1 Rolling Add-ons */}
        <div className="record-card">
          <div className="between" style={{ marginBottom: 8 }}>
            <strong className="row" style={{ gap: 6 }}>
              <CheckCircle2 size={15} /> ② 待推 +{beTriggerR}R 保本 / 4:2:1 滚仓
            </strong>
            <span className={`chip ${moveBe.length + pyramidAddons.length > 0 ? "amber" : ""}`}>
              {moveBe.length + pyramidAddons.length} 笔
            </span>
          </div>
          {moveBe.length === 0 && pyramidAddons.length === 0 ? (
            <small className="muted">
              当前无新触达 +{beTriggerR}R 待推保本或 +1.25R/+2.50R 待浮盈加仓的持仓（未达门槛严禁提前推保本防震出）。
            </small>
          ) : (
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
                    <strong>{item.pyramid_plan?.suggested_add_qty}</strong> · 全仓止损同步上移至{" "}
                    <strong>{fmtPrice(item.pyramid_plan?.suggested_lifted_stop)}</strong>
                  </div>
                  <button
                    type="button"
                    className="btn btn-sm btn-primary"
                    style={{ marginTop: 6 }}
                    onClick={() =>
                      onNavigate("positions", { market: item.market, symbol: item.symbol })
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
                    disabled={busyKey === `be:${item.position_id}`}
                    onClick={() => void handleApplyBreakeven(item)}
                  >
                    一键更新本地保本止损
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Column 3: Top New Candidates with Max Chase Price & Board Lot Shares */}
        <div className="record-card">
          <div className="between" style={{ marginBottom: 8 }}>
            <strong className="row" style={{ gap: 6 }}>
              <TrendingUp size={15} /> ③ 今日新开仓候选 Top N
            </strong>
            <span className={`chip ${topCands.length > 0 ? "blue" : ""}`}>
              {topCands.length} 个
            </span>
          </div>
          {topCands.length === 0 ? (
            <small className="muted">今日无规则通过的新开仓信号，按纪律耐心等待趋势突破。</small>
          ) : (
            <div style={{ display: "grid", gap: 8, maxHeight: 280, overflowY: "auto" }}>
              {topCands.slice(0, 5).map((cand) => (
                <div
                  key={`${cand.market}:${cand.symbol}`}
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
                      限追≤{fmtPrice(cand.max_chase_open_price)}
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
                        按计划一键转持仓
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
                        })
                      }
                    >
                      看K线
                    </button>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

      {fillDraft && (
        <div className="info-box" style={{ marginTop: 12 }}>
          <div className="between" style={{ marginBottom: 8, flexWrap: "wrap", gap: 6 }}>
            <strong>
              一键转入本地持仓：{fillDraft.cand.symbol} {fillDraft.cand.name}（限追上限{" "}
              {fmtPrice(fillDraft.cand.max_chase_open_price)} · 初始止损{" "}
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
