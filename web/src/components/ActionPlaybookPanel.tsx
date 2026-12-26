import { useEffect, useRef, useState } from "react";
import { CheckCircle2, ClipboardList, ShieldAlert } from "lucide-react";
import { Dialog } from "./Dialog";
import { isPositive } from "../utils/inputs";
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
  const actionLock = useRef(false);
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
    if (actionLock.current || !item?.position_id || busyKey) return;
    if (!window.confirm(`仅将 ${item.symbol} 本地止损记为 ${fmtPrice(item.recommended_stop)}？不会修改交易所保护单。`)) return;
    actionLock.current = true;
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
      actionLock.current = false;
      setBusyKey(null);
    }
  };

  // Match the server's lot rules and show any discrepancy before it can round the quantity down.
  const fillProblem = (() => {
    if (!fillDraft) return "";
    const { cand, qty, fillPrice } = fillDraft;
    if (cand.market !== "A_SHARE" || candidatesUnknown || !cand.is_manual_broker_market ||
        ![cand.planned_entry_price, cand.initial_stop_price].every(v => Number.isFinite(v) && v > 0)) {
      return "候选信息待核验，请重新读取。";
    }
    const minimum = /^(688|689)/.test(cand.symbol) ? 200 : 100;
    if (!isPositive(fillPrice)) return "请输入大于 0 的实际成交价。";
    if (!Number.isSafeInteger(Number(qty)) || Number(qty) < minimum || Number(qty) % 100 !== 0) {
      return "本标的至少登记 " + minimum + " 股，股数须为 100 的整数倍。";
    }
    const limit = cand.max_chase_open_price;
    if (limit > 0 && (cand.direction === "LONG" ? Number(fillPrice) > limit + 1e-6 : Number(fillPrice) < limit - 1e-6)) {
      return "实际成交价超出允许范围，请核对原始成交记录。";
    }
    return "";
  })();

  const handleConfirmRecordFill = async () => {
    if (!fillDraft || busyKey || actionLock.current || fillProblem) return;
    actionLock.current = true;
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
      actionLock.current = false;
      setBusyKey(null);
    }
  };

  return (
    <section
      className={`panel playbook ${empty ? "quiet-playbook" : ""} ${mustExit.length || adjustments ? "has-actions" : ""}`}
      aria-label="今日待执行动作清单"
      data-testid="morning-action-playbook"
      aria-busy={loading}
    >
      <div className="between">
        <h2 className="row"><ClipboardList size={17} />
          {!loading && !mustExit.length && !adjustments && topCands.length ? "策略候选" : "今日待办"}</h2>
        {loading ? <small role="status">正在核对…</small> : !playbook || candidatesUnknown ? (
          <button className="btn btn-sm" disabled={Boolean(busyKey)} onClick={() => void loadPlaybook()}>重试读取</button>
        ) : empty ? <small>暂无待办或新候选</small> : null}
      </div>
      {!loading && !playbook && <p role="alert" className="amber">清单读取失败或不完整，待办数量未知。</p>}
      {!loading && candidatesUnknown && <p role="alert" className="amber">候选读取失败，请重试。持仓提醒仍可查看。</p>}
      {!loading && playbook && !empty && (
      <div className="task-grid">
        {mustExit.length > 0 && <div className="record-card">
          <div className="between">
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
          <div className="between">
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

        {topCands.length > 0 && <div className="candidate-list">
          {topCands.map(cand => (
            <div key={[cand.market, cand.symbol, cand.direction, cand.signal_date].join(":")} className="candidate-item">
              <div className="between">
                <span className="row">
                  <strong>{cand.symbol} {cand.name}</strong>
                  <small>{MARKET_LABELS[cand.market as Market]} · 候选</small>
                </span>
                <button type="button" className="link-btn" onClick={() =>
                  onNavigate("signals", { section: "signals", market: cand.market, symbol: cand.symbol,
                    direction: cand.direction, signalDate: cand.signal_date })}>
                  看K线
                </button>
              </div>
              <div className="candidate-prices">
                <span>参考 {fmtPrice(cand.planned_entry_price)}</span>
                <span>止损 {fmtPrice(cand.initial_stop_price)}</span>
                <span className="amber">{entryLimit(cand.direction, cand.max_chase_open_price)}</span>
              </div>
              <details>
                <summary>仓位建议{cand.is_manual_broker_market ? "与本地登记" : "与行业名额"}</summary>
                <div>
                  {cand.rank_index ? "排名 " + cand.rank_index + " · " : ""}
                  {cand.industry} {cand.industry_max_slots ? " (" + cand.industry_occupied_slots + "/" + cand.industry_max_slots + "席) · " : ""}
                  建议 {cand.suggested_lot_qty} {cand.market === "A_SHARE" ? "股" : cand.lot_unit_label} · 约 {fmtNum(cand.estimated_notional_ccy)} {cand.currency}
                </div>
                {cand.is_manual_broker_market && <button aria-haspopup="dialog" type="button" className="btn btn-sm"
                  disabled={Boolean(busyKey) || candidatesUnknown} onClick={() =>
                  setFillDraft({ cand, fillPrice: String(cand.planned_entry_price), qty: String(cand.suggested_lot_qty) })}>
                  登记本地成交
                </button>}
              </details>
            </div>
          ))}
        </div>}
      </div>
      )}

      {fillDraft && (
        <Dialog label="登记本地成交" busy={Boolean(busyKey)} onDismiss={() => setFillDraft(null)}>
          <div className="card-header"><h2>登记本地成交 · {fillDraft.cand.symbol} {fillDraft.cand.name}</h2></div>
          <p className="muted">
            {entryLimit(fillDraft.cand.direction, fillDraft.cand.max_chase_open_price)} · 初始止损 {fmtPrice(fillDraft.cand.initial_stop_price)}
          </p>
          <div className="form-grid">
            <div className="field">
              <label htmlFor="playbook-price">实际成交均价</label>
              <input id="playbook-price" type="number" step="any" min={0} inputMode="decimal"
                data-dialog-focus aria-describedby="fill-summary" value={fillDraft.fillPrice} disabled={Boolean(busyKey)}
                onChange={(e) => setFillDraft({ ...fillDraft, fillPrice: e.target.value })} />
            </div>
            <div className="field">
              <label htmlFor="playbook-qty">成交整手股数</label>
              <input id="playbook-qty" type="number" min={100} step={100} inputMode="numeric"
                aria-describedby="fill-summary" value={fillDraft.qty} disabled={Boolean(busyKey)}
                onChange={(e) => setFillDraft({ ...fillDraft, qty: e.target.value })} />
            </div>
          </div>
          <div id="fill-summary" className={fillProblem ? "warn-box dialog-help" : "info-box dialog-help"} role="status">
            {fillProblem || "成交金额约 ¥" + fmtNum(Number(fillDraft.fillPrice) * Number(fillDraft.qty)) +
              "，未计费用。只登记本地持仓，不向券商发单。"}
          </div>
          <div className="row" style={{ justifyContent: "flex-end", marginTop: 14 }}>
            <button type="button" className="btn" disabled={Boolean(busyKey)} onClick={() => setFillDraft(null)}>取消</button>
            <button type="button" className="btn btn-primary" disabled={Boolean(busyKey || fillProblem)}
              onClick={() => void handleConfirmRecordFill()}>
              {busyKey ? "正在核对…" : "确认登记本地成交"}
            </button>
          </div>
        </Dialog>
      )}
    </section>
  );
}
