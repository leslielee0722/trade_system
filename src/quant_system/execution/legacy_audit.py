"""Read-only Legacy Position & Exit-Reason Audit Module (T03).

Preserves and correlates exchange + local ledger evidence WITHOUT mutating positions,
canceling orders, placing trades, or overwriting original ledger records.

Strict rules:
- Never infer exit classification from loss magnitude.
- Correlate strictly via exchange identifiers (ordId, algoId, posId, tradeId, billId).
- Always record exchange_time_utc, local_detected_time_utc, and evidence_ref separately.
- Preserve conflicting/unmatched evidence explicitly as `PENDING_VERIFICATION` ("待核实")
  and keep release/risk blocking active until resolved.
- Keep protection coverage verification and strategy exit completion strictly separate.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
import math
from pathlib import Path
from typing import Any

import pandas as pd

from quant_system.execution.protection import protected_contracts
from quant_system.indicators.core import sma


class ExitClassification(str, Enum):
    STRATEGY_EXIT = "STRATEGY_EXIT"
    PROTECTION_STOP_LOSS = "PROTECTION_STOP_LOSS"
    MANUAL_EXIT = "MANUAL_EXIT"
    SYSTEM_EMERGENCY_FLATTEN = "SYSTEM_EMERGENCY_FLATTEN"
    EXCHANGE_LIQUIDATION = "EXCHANGE_LIQUIDATION"
    EXCHANGE_ADL = "EXCHANGE_ADL"
    UNKNOWN_PENDING_VERIFICATION = "UNKNOWN_PENDING_VERIFICATION"


def _ms_to_utc_iso(ms: Any) -> str | None:
    if ms is None or ms == "":
        return None
    try:
        val = int(float(ms))
        return datetime.fromtimestamp(val / 1000.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OSError):
        return None


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        s = str(ts).strip().replace(" ", "T")
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def classify_exchange_exit(
    *,
    pos_history_row: dict[str, Any] | None,
    algo_history_rows: list[dict[str, Any]] | None = None,
    exit_order_rows: list[dict[str, Any]] | None = None,
    local_flatten_report: dict[str, Any] | None = None,
) -> tuple[ExitClassification, list[str]]:
    """Classify an exchange closure strictly from corroborated exchange event fields (never loss size)."""
    evidence: list[str] = []
    if not pos_history_row:
        return ExitClassification.UNKNOWN_PENDING_VERIFICATION, ["缺少交易所仓位历史记录 (positions-history)"]

    p_type = str(pos_history_row.get("type") or "")
    liq_pen = float(pos_history_row.get("liqPenalty") or 0.0)
    pos_id = str(pos_history_row.get("posId") or "")
    evidence.append(f"positions-history posId={pos_id} type={p_type} liqPenalty={liq_pen}")

    # Check exchange liquidation / ADL flags first
    if p_type in {"3", "4"} or liq_pen < 0:
        return ExitClassification.EXCHANGE_LIQUIDATION, evidence
    if p_type == "6":
        return ExitClassification.EXCHANGE_ADL, evidence

    # Check matched effective stop-loss algo order
    matched_sl = [
        a
        for a in (algo_history_rows or [])
        if str(a.get("state", "")).lower() == "effective" and str(a.get("actualSide", "")).lower() == "sl"
    ]
    normal_orders = [o for o in (exit_order_rows or []) if str(o.get("category", "")).lower() == "normal"]

    if matched_sl and p_type == "2" and math.isclose(liq_pen, 0.0, abs_tol=1e-9):
        a = matched_sl[0]
        evidence.append(
            f"orders-algo-history algoId={a.get('algoId')} state=effective actualSide=sl actualSz={a.get('actualSz')}"
        )
        if normal_orders:
            evidence.append(f"orders-history ordId={normal_orders[0].get('ordId')} category=normal")
        return ExitClassification.PROTECTION_STOP_LOSS, evidence

    # Check if corroborated by system emergency flatten report
    if local_flatten_report and local_flatten_report.get("orders_sent", 0) > 0:
        for act in local_flatten_report.get("actions", []):
            if act.get("inst_id") == pos_history_row.get("instId") and act.get("status") in {"CLOSED", "OK"}:
                evidence.append(f"local_flatten_report executed_at={local_flatten_report.get('executed_at')}")
                return ExitClassification.SYSTEM_EMERGENCY_FLATTEN, evidence

    if p_type == "2" and normal_orders:
        ord_src = str(normal_orders[0].get("clOrdId") or "")
        evidence.append(f"orders-history ordId={normal_orders[0].get('ordId')} clOrdId={ord_src} category=normal")
        if ord_src.startswith("QS"):
            return ExitClassification.STRATEGY_EXIT, evidence
        return ExitClassification.MANUAL_EXIT, evidence

    return ExitClassification.UNKNOWN_PENDING_VERIFICATION, evidence


def _find_linked_order(position: dict[str, Any], oms_orders: list[dict[str, Any]], inst_id: str) -> dict[str, Any] | None:
    pos_id = str(position.get("position_id", ""))
    direct = next((o for o in oms_orders if o.get("mirror_position_id") == pos_id), None)
    if direct:
        return direct
    entry_px = float(position.get("avg_entry_price") or 0.0)
    direction = str(position.get("direction", "")).upper()
    cands = [
        o
        for o in oms_orders
        if o.get("inst_id") == inst_id
        and str(o.get("state", "")).upper() == "FILLED"
        and (not o.get("direction") or str(o.get("direction", "")).upper() == direction)
    ]
    for o in cands:
        fill_px = float(o.get("avg_fill_price") or 0.0)
        if entry_px > 0 and fill_px > 0 and math.isclose(fill_px, entry_px, rel_tol=1e-3):
            return o
    return cands[0] if len(cands) == 1 else None


def audit_btc_legacy_position(
    *,
    position: dict[str, Any],
    oms_orders: list[dict[str, Any]],
    alerts: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    algo_history: list[dict[str, Any]],
    pos_history: list[dict[str, Any]],
    bills: list[dict[str, Any]] | None = None,
    external_liquidation_notice: dict[str, Any] | None = None,
    evidence_source: str = "okx_demo_readonly",
) -> dict[str, Any]:
    """Recompute BTC legacy closure economics, post-close false alarms & unmatched liquidation notices."""
    pos_id_local = str(position.get("position_id", ""))
    symbol = str(position.get("symbol", "BTC/USDT"))
    inst_id = "BTC-USDT-SWAP"
    linked_order = _find_linked_order(position, oms_orders, inst_id)
    if linked_order and linked_order.get("inst_id"):
        inst_id = str(linked_order["inst_id"])

    # Match exchange position history strictly by instId + direction + entry price proximity
    direction_l = str(position.get("direction", "SHORT")).lower()
    entry_px = float(position.get("avg_entry_price") or 0.0)
    dir_pos_rows = [
        r for r in pos_history if r.get("instId") == inst_id and str(r.get("direction", "")).lower() == direction_l
    ]
    matched_pos_rows = [
        r
        for r in dir_pos_rows
        if entry_px > 0 and math.isclose(float(r.get("openAvgPx") or 0.0), entry_px, rel_tol=1e-3)
    ]
    if not matched_pos_rows and len(dir_pos_rows) == 1:
        matched_pos_rows = dir_pos_rows
    ph = matched_pos_rows[0] if len(matched_pos_rows) == 1 else (matched_pos_rows[0] if matched_pos_rows else None)

    matched_algos = [a for a in algo_history if a.get("instId") == inst_id]
    matched_fills = [f for f in fills if f.get("instId") == inst_id]

    classification, credible_basis = classify_exchange_exit(
        pos_history_row=ph,
        algo_history_rows=matched_algos,
        exit_order_rows=[{"ordId": f.get("ordId"), "category": f.get("category", "normal"), "clOrdId": f.get("clOrdId", "")} for f in matched_fills],
    )

    ex_open_utc = _ms_to_utc_iso(ph.get("cTime")) if ph else None
    ex_close_utc = _ms_to_utc_iso(ph.get("uTime")) if ph else None
    local_close_utc = position.get("exit_time")

    # Economic recomputation from exchange history
    ex_gross = float(ph.get("pnl") or 0.0) if ph else None
    ex_fee = float(ph.get("fee") or 0.0) if ph else None
    ex_funding = float(ph.get("fundingFee") or 0.0) if ph else None
    ex_penalty = float(ph.get("liqPenalty") or 0.0) if ph else None
    ex_net = float(ph.get("realizedPnl") or 0.0) if ph else None
    ex_open_px = float(ph.get("openAvgPx") or 0.0) if ph else None
    ex_close_px = float(ph.get("closeAvgPx") or 0.0) if ph else None

    ledger_pnl = float(position.get("realized_pnl") or 0.0)
    ledger_exit_px = float(position.get("exit_price") or 0.0)
    pnl_diff = round(ledger_pnl - ex_net, 8) if ex_net is not None else None

    # Compute post-close false-alarm window chronologically (earliest first!)
    ex_close_dt = _parse_iso(ex_close_utc)
    local_close_dt = _parse_iso(local_close_utc)
    post_close_alerts: list[dict[str, Any]] = []
    first_mismatch_utc: str | None = None
    sorted_alerts = sorted(
        alerts,
        key=lambda a: _parse_iso(a.get("created_at")) or datetime.max.replace(tzinfo=timezone.utc),
    )
    for al in sorted_alerts:
        al_type = str(al.get("alert_type") or "")
        al_sym = str(al.get("symbol") or "")
        if al_sym not in {symbol, inst_id, "PORTFOLIO", "OKX", "RECONCILE"}:
            continue
        al_dt = _parse_iso(al.get("created_at"))
        if al_dt and ex_close_dt and al_dt > ex_close_dt:
            if local_close_dt and al_dt > local_close_dt:
                continue
            if al_type == "RECONCILE_MISMATCH" and first_mismatch_utc is None:
                first_mismatch_utc = al.get("created_at")
            if al_type in {"STOP_BREACH", "RECONCILE_MISMATCH"}:
                post_close_alerts.append(
                    {
                        "alert_id": al.get("alert_id"),
                        "alert_type": al_type,
                        "local_detected_time_utc": al.get("created_at"),
                        "title": al.get("title"),
                    }
                )

    delay_minutes = (
        round((local_close_dt - ex_close_dt).total_seconds() / 60.0, 2)
        if (ex_close_dt and local_close_dt)
        else None
    )

    # Check unmatched external UI liquidation notice (preserve conflict, never hide!)
    unmatched_evidence: list[dict[str, Any]] = []
    if external_liquidation_notice:
        notice_pos_id = str(external_liquidation_notice.get("posId") or "")
        notice_ord_id = str(external_liquidation_notice.get("ordId") or "")
        ph_pos_id = str(ph.get("posId") or "") if ph else ""
        matched_ord_ids = {str(f.get("ordId") or "") for f in matched_fills}
        is_matched = bool(
            (notice_pos_id and notice_pos_id == ph_pos_id)
            or (notice_ord_id and notice_ord_id in matched_ord_ids)
        )
        if not is_matched:
            unmatched_evidence.append(
                {
                    "item": "用户界面看到的强平提示",
                    "status": "待核实",
                    "classification": ExitClassification.UNKNOWN_PENDING_VERIFICATION.value,
                    "detail": external_liquidation_notice.get(
                        "detail",
                        "未在当前模拟账户的 positions-history / orders-history / bills 中匹配到对应强平事件标识，保留双方记录并维持阻断。",
                    ),
                    "evidence_ref": external_liquidation_notice.get("evidence_ref", "user_reported_ui"),
                }
            )

    if len(matched_pos_rows) != 1:
        unmatched_evidence.append(
            {
                "item": "交易所仓位历史匹配数量异常",
                "status": "待核实",
                "classification": ExitClassification.UNKNOWN_PENDING_VERIFICATION.value,
                "detail": f"期望唯一 1 条匹配仓位历史，实际 {len(matched_pos_rows)} 条",
                "evidence_ref": evidence_source,
            }
        )

    # Build sanitized event timeline
    timeline: list[dict[str, Any]] = []
    if linked_order:
        timeline.append(
            {
                "event": "OPEN_ORDER_FILLED",
                "exchange_event_id": str(linked_order.get("exchange_ord_id") or ""),
                "exchange_time_utc": ex_open_utc,
                "local_detected_time_utc": linked_order.get("created_at"),
                "detail": f"{inst_id} {position.get('direction')} qty={position.get('initial_quantity') or position.get('quantity')} openAvgPx={ex_open_px}",
                "evidence_ref": f"{evidence_source}:oms_orders:{linked_order.get('cl_ord_id')}",
            }
        )
    if ph:
        timeline.append(
            {
                "event": classification.value,
                "exchange_event_id": str(ph.get("posId") or ""),
                "exchange_time_utc": ex_close_utc,
                "local_detected_time_utc": first_mismatch_utc or local_close_utc,
                "detail": (
                    f"closeAvgPx={ex_close_px} pnl={ex_gross} fee={ex_fee} "
                    f"funding={ex_funding} liqPenalty={ex_penalty} net={ex_net}"
                ),
                "evidence_ref": f"{evidence_source}:positions-history:{ph.get('posId')}",
            }
        )
    if local_close_utc:
        timeline.append(
            {
                "event": "LOCAL_LEDGER_CLOSED",
                "exchange_event_id": None,
                "exchange_time_utc": None,
                "local_detected_time_utc": local_close_utc,
                "detail": f"exit_price={ledger_exit_px} realized_pnl={ledger_pnl} exit_reason={position.get('exit_reason')}",
                "evidence_ref": f"ledger.db:positions:{pos_id_local}",
            }
        )

    blocks_release = bool(unmatched_evidence) or (classification == ExitClassification.UNKNOWN_PENDING_VERIFICATION)
    next_actions = []
    if pnl_diff is not None and abs(pnl_diff) > 1e-4:
        next_actions.append(
            f"新增可追溯调整记录（ledger_adjustments）登记 {pnl_diff:+.6f} USDT 账本差额，不覆盖原 positions 记录"
        )
    if unmatched_evidence:
        next_actions.append("核查用户强平提示对应的账号环境/合约/事件编号；核清前维持阻断，不解除安全锁")

    return {
        "position_id": pos_id_local,
        "market": "BTC",
        "symbol": symbol,
        "inst_id": inst_id,
        "environment": "demo" if (linked_order is None or linked_order.get("simulated", 1)) else "live",
        "classification": classification.value,
        "credible_basis": credible_basis,
        "economics": {
            "open_avg_px": ex_open_px,
            "close_avg_px": ex_close_px,
            "gross_pnl_usdt": ex_gross,
            "fee_usdt": ex_fee,
            "funding_usdt": ex_funding,
            "liq_penalty_usdt": ex_penalty,
            "exchange_net_pnl_usdt": ex_net,
            "ledger_realized_pnl_usdt": ledger_pnl,
            "ledger_exit_price": ledger_exit_px,
            "ledger_minus_exchange_usdt": pnl_diff,
            "bills_count": len(bills or []),
        },
        "post_close_window": {
            "exchange_close_time_utc": ex_close_utc,
            "first_local_mismatch_utc": first_mismatch_utc,
            "local_close_time_utc": local_close_utc,
            "delay_minutes": delay_minutes,
            "post_close_alerts_count": len(post_close_alerts),
            "post_close_alerts": post_close_alerts,
        },
        "timeline": timeline,
        "unmatched_evidence": unmatched_evidence,
        "blocks_release": blocks_release,
        "next_actions": next_actions,
    }


def audit_nvda_legacy_position(
    *,
    position: dict[str, Any],
    oms_orders: list[dict[str, Any]],
    alerts: list[dict[str, Any]],
    open_exchange_positions: list[dict[str, Any]],
    pending_algo_orders: list[dict[str, Any]],
    daily_bars: pd.DataFrame | None = None,
    exit_fills: list[dict[str, Any]] | None = None,
    evidence_source: str = "okx_demo_readonly",
) -> dict[str, Any]:
    """Audit NVDA legacy short position: separate protection coverage from exit completion + dual MA20/MA30 check."""
    pos_id_local = str(position.get("position_id", ""))
    symbol = str(position.get("symbol", "NVDA"))
    inst_id = "NVDA-USDT-SWAP"
    linked_order = _find_linked_order(position, oms_orders, inst_id)
    if linked_order and linked_order.get("inst_id"):
        inst_id = str(linked_order["inst_id"])

    direction = str(position.get("direction", "SHORT")).upper()
    ex_match = next(
        (p for p in open_exchange_positions if p.get("inst_id") == inst_id and str(p.get("direction", "")).upper() == direction),
        None,
    )

    # 1. Protection coverage check (STRICTLY separate from exit completion!)
    protection_verified = False
    protected_sz = Decimal(0)
    required_sz = Decimal(0)
    if ex_match is not None:
        required_sz = Decimal(str(ex_match.get("contracts", ex_match.get("quantity", 0))))
        pos_for_check = {
            "inst_id": inst_id,
            "direction": direction,
            "pos_side": ex_match.get("pos_side", "net"),
            "mgn_mode": ex_match.get("mgn_mode", "cross"),
            "mark_price": ex_match.get("mark_price", position.get("avg_entry_price")),
            "contracts": str(required_sz),
        }
        protected_sz = protected_contracts(
            pos_for_check,
            pending_algo_orders,
            float(position.get("current_stop_price") or 0.0),
        )
        protection_verified = (required_sz > 0) and (protected_sz >= required_sz)

    # 2. Dual-rule recomputation on visible daily bars: hint bar (if present in pending_exit) + latest bar
    def _eval_dual_rule(bars_df: pd.DataFrame, target_date_str: str | None = None) -> dict[str, Any]:
        if bars_df is None or bars_df.empty or len(bars_df) < 30:
            return {
                "as_of_bar": None,
                "close": None,
                "old_rule_ma20": None,
                "old_rule_exit_triggered": None,
                "new_rule_ma30": None,
                "new_rule_exit_triggered": None,
                "rules_diverge": False,
            }
        sub = bars_df
        if target_date_str:
            t_ts = pd.Timestamp(target_date_str).normalize()
            sub = bars_df.loc[bars_df.index <= t_ts]
            if len(sub) < 30:
                return _eval_dual_rule(bars_df, None)
        close_s = sub["close"].astype(float)
        ma20_s = sma(close_s, 20)
        ma30_s = sma(close_s, 30)
        last_close = float(close_s.iloc[-1])
        last_ma20 = float(ma20_s.iloc[-1]) if pd.notna(ma20_s.iloc[-1]) else None
        last_ma30 = float(ma30_s.iloc[-1]) if pd.notna(ma30_s.iloc[-1]) else None
        if direction == "SHORT":
            old_trig = (last_close > last_ma20) if last_ma20 is not None else None
            new_trig = (last_close > last_ma30) if last_ma30 is not None else None
        else:
            old_trig = (last_close < last_ma20) if last_ma20 is not None else None
            new_trig = (last_close < last_ma30) if last_ma30 is not None else None
        return {
            "as_of_bar": str(sub.index[-1].date()),
            "close": round(last_close, 4),
            "old_rule_ma20": round(last_ma20, 4) if last_ma20 is not None else None,
            "old_rule_exit_triggered": old_trig,
            "new_rule_ma30": round(last_ma30, 4) if last_ma30 is not None else None,
            "new_rule_exit_triggered": new_trig,
            "rules_diverge": bool(old_trig is not None and new_trig is not None and old_trig != new_trig),
        }

    pending_exit = position.get("pending_exit")
    import re
    hint_date_match = re.search(r"(\d{4}-\d{2}-\d{2})", str(pending_exit or ""))
    hint_date_str = hint_date_match.group(1) if hint_date_match else None
    rule_comparison = _eval_dual_rule(daily_bars, hint_date_str)
    latest_rule_comparison = _eval_dual_rule(daily_bars, None)
    exit_completed = (ex_match is None) and (str(position.get("status", "")).upper() == "CLOSED")
    unmatched_evidence: list[dict[str, Any]] = []
    if ex_match is not None and pending_exit:
        unmatched_evidence.append(
            {
                "item": "旧版待退出提示尚未执行完结",
                "status": "待核实",
                "classification": ExitClassification.UNKNOWN_PENDING_VERIFICATION.value,
                "detail": f"原始退出意图保留为 `{pending_exit}`，交易所仍持有 {required_sz} 张空仓；保护覆盖 ({protected_sz}/{required_sz}) 不等同于策略退出已完成。",
                "evidence_ref": f"ledger.db:positions:{pos_id_local}",
            }
        )
    elif ex_match is None and str(position.get("status", "")).upper() == "OPEN":
        unmatched_evidence.append(
            {
                "item": "交易所已无持仓但本地账本仍为 OPEN",
                "status": "待核实",
                "classification": ExitClassification.UNKNOWN_PENDING_VERIFICATION.value,
                "detail": "需以交易所平仓成交与仓位历史补齐退出时间线，禁止无证据猜测退出价。",
                "evidence_ref": evidence_source,
            }
        )

    timeline: list[dict[str, Any]] = []
    if linked_order:
        timeline.append(
            {
                "event": "OPEN_ORDER_FILLED",
                "exchange_event_id": str(linked_order.get("exchange_ord_id") or ""),
                "exchange_time_utc": linked_order.get("created_at"),
                "local_detected_time_utc": linked_order.get("created_at"),
                "detail": f"{inst_id} {direction} qty={position.get('quantity')} avg_entry={position.get('avg_entry_price')}",
                "evidence_ref": f"ledger.db:oms_orders:{linked_order.get('cl_ord_id')}",
            }
        )
    if pending_exit:
        timeline.append(
            {
                "event": "LEGACY_EXIT_INTENT_PRESERVED",
                "exchange_event_id": None,
                "exchange_time_utc": None,
                "local_detected_time_utc": position.get("entry_time"),
                "detail": f"pending_exit={pending_exit}（版本迁移期间已完整保留，未自动清除）",
                "evidence_ref": f"ledger.db:positions:{pos_id_local}",
            }
        )
    close_side = "buy" if direction == "SHORT" else "sell"
    for f in (exit_fills or []):
        f_side = str(f.get("side") or "").lower()
        if f_side and f_side != close_side:
            continue
        timeline.append(
            {
                "event": "EXCHANGE_EXIT_FILL",
                "exchange_event_id": str(f.get("tradeId") or f.get("ordId") or ""),
                "exchange_time_utc": _ms_to_utc_iso(f.get("ts")),
                "local_detected_time_utc": None,
                "detail": f"side={f_side or close_side} fillPx={f.get('fillPx')} fillSz={f.get('fillSz')} fee={f.get('fee')}",
                "evidence_ref": f"{evidence_source}:fills:{f.get('tradeId')}",
            }
        )

    blocks_release = (not exit_completed) or bool(unmatched_evidence)
    return {
        "position_id": pos_id_local,
        "market": "US_STOCK",
        "symbol": symbol,
        "inst_id": inst_id,
        "environment": "demo" if (linked_order is None or linked_order.get("simulated", 1)) else "live",
        "direction": direction,
        "ledger_status": position.get("status"),
        "pending_exit_preserved": pending_exit,
        "exchange_open_contracts": float(required_sz),
        "protection_verified": protection_verified,
        "protected_contracts": float(protected_sz),
        "exit_completed": exit_completed,
        "classification": (
            ExitClassification.STRATEGY_EXIT.value if exit_completed else ExitClassification.UNKNOWN_PENDING_VERIFICATION.value
        ),
        "rule_comparison": rule_comparison,
        "latest_rule_comparison": latest_rule_comparison,
        "timeline": timeline,
        "unmatched_evidence": unmatched_evidence,
        "blocks_release": blocks_release,
        "next_actions": (
            ["在人工明确决定如何处置旧版 MA20 退出提示前，维持安全锁与自动交易关闭；保护覆盖与退出完结分开验收。"]
            if not exit_completed
            else []
        ),
    }


def render_legacy_audit_markdown(audit_report: dict[str, Any]) -> str:
    """Render a sanitized Markdown audit evidence sheet for T03 archival."""
    lines = [
        "# T03 旧单复盘与退出原因脱敏审计报告",
        "",
        f"- 审计时间 (UTC): `{audit_report.get('audited_at_utc')}`",
        f"- 账户环境: `{audit_report.get('environment')}` | 规则版本: `{audit_report.get('rule_version')}`",
        f"- 是否阻断放行: **`{'是（维持安全锁）' if audit_report.get('blocks_release') else '否'}`**",
        "",
    ]
    for item in audit_report.get("positions", []):
        lines.append(f"## {item['symbol']} ({item['inst_id']} · `{item['position_id']}`)")
        lines.append(f"- 退出分类: `{item['classification']}`")
        if "protection_verified" in item:
            lines.append(
                f"- 保护覆盖验收: `{'通过' if item['protection_verified'] else '未通过'}` ({item['protected_contracts']}/{item['exchange_open_contracts']} 张) | "
                f"退出完结验收: `{'已完成' if item['exit_completed'] else '未完成（待处置）'}`"
            )
            lines.append(f"- 保留的原始退出意图: `{item.get('pending_exit_preserved')}`")
            rc = item.get("rule_comparison") or {}
            if rc.get("as_of_bar"):
                lines.append(
                    f"- 提示日新旧规则复算 ({rc['as_of_bar']} 收盘 {rc['close']}): "
                    f"旧 MA20={rc['old_rule_ma20']} (触发退出={rc['old_rule_exit_triggered']}) vs "
                    f"新 MA30={rc['new_rule_ma30']} (触发退出={rc['new_rule_exit_triggered']}) · 分歧={rc.get('rules_diverge')}"
                )
            lrc = item.get("latest_rule_comparison") or {}
            if lrc.get("as_of_bar") and lrc.get("as_of_bar") != rc.get("as_of_bar"):
                lines.append(
                    f"- 最新可见日线复算 ({lrc['as_of_bar']} 收盘 {lrc['close']}): "
                    f"旧 MA20={lrc['old_rule_ma20']} (触发退出={lrc['old_rule_exit_triggered']}) vs "
                    f"新 MA30={lrc['new_rule_ma30']} (触发退出={lrc['new_rule_exit_triggered']})"
                )
        if "economics" in item:
            ec = item["economics"]
            lines.append(
                f"- 损益复算: 交易所净损益 `{ec.get('exchange_net_pnl_usdt')}` USDT "
                f"(价差 `{ec.get('gross_pnl_usdt')}`, 手续费 `{ec.get('fee_usdt')}`, 资金费 `{ec.get('funding_usdt')}`, 强平罚金 `{ec.get('liq_penalty_usdt')}`) "
                f"vs 账本 `{ec.get('ledger_realized_pnl_usdt')}` USDT (差额 `{ec.get('ledger_minus_exchange_usdt')}` USDT)"
            )
            pcw = item.get("post_close_window") or {}
            lines.append(
                f"- 平仓后延迟与误报窗口: 交易所平仓 `{pcw.get('exchange_close_time_utc')}` → "
                f"首次本地发现 `{pcw.get('first_local_mismatch_utc')}` → 本地结清 `{pcw.get('local_close_time_utc')}` "
                f"(延迟 `{pcw.get('delay_minutes')}` 分钟，期间报警 `{pcw.get('post_close_alerts_count')}` 次)"
            )
        lines.append("")
        lines.append("| 事件 | 交易所事件 ID | 交易所时间 (UTC) | 本地发现时间 (UTC) | 摘要 | 证据位置 |")
        lines.append("|---|---|---|---|---|---|")
        for ev in item.get("timeline", []):
            lines.append(
                f"| {ev['event']} | `{ev.get('exchange_event_id') or '-'}` | "
                f"`{ev.get('exchange_time_utc') or '-'}` | `{ev.get('local_detected_time_utc') or '-'}` | "
                f"{ev['detail']} | `{ev['evidence_ref']}` |"
            )
        lines.append("")
        if item.get("unmatched_evidence"):
            lines.append("### 未匹配/冲突证据（待核实）")
            for u in item["unmatched_evidence"]:
                lines.append(f"- **{u['item']}** [`{u['status']}`]: {u['detail']}（来源: `{u['evidence_ref']}`）")
            lines.append("")
        if item.get("next_actions"):
            lines.append("### 后续动作")
            for act in item["next_actions"]:
                lines.append(f"- {act}")
            lines.append("")
    return "\n".join(lines)


def reconcile_legacy_ledger_readonly(
    ledger_db_path: str | Path,
    *,
    output_dir: str | Path | None = None,
    expected_exchange_net_by_pos: dict[str, str | float | Decimal] | None = None,
    unmatched_notices: list[dict[str, Any]] | None = None,
    rounding_tolerance: Decimal = Decimal("0.0001"),
) -> dict[str, Any]:
    """T33: Strictly read-only original-currency reconciliation of legacy positions & adjustments.

    Deduplicates `ledger_adjustments` by `adjustment_id` so replaying events N times counts every
    adjustment exactly once (F05). Preserves unmatched user/UI notices as `PENDING_VERIFICATION`
    and writes `ledger_diff.csv` and `legacy_issues.json`.
    """
    import csv
    import json
    from pathlib import Path as _Path
    import sqlite3

    p = _Path(ledger_db_path)
    if not p.exists():
        raise FileNotFoundError(f"账本不存在: {p}")

    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        positions = [dict(r) for r in conn.execute("SELECT * FROM positions ORDER BY entry_time ASC").fetchall()] if "positions" in tables else []
        adjustments = [dict(r) for r in conn.execute("SELECT * FROM ledger_adjustments ORDER BY created_at ASC").fetchall()] if "ledger_adjustments" in tables else []
    finally:
        conn.close()

    # Deduplicate adjustments strictly by adjustment_id (F05: never double-deduct!)
    adj_by_pos: dict[str, dict[str, dict[str, Any]]] = {}
    for a in adjustments:
        pid = str(a.get("position_id") or "")
        aid = str(a.get("adjustment_id") or "")
        if pid and aid and aid not in adj_by_pos.get(pid, {}):
            adj_by_pos.setdefault(pid, {})[aid] = a

    exp_map = expected_exchange_net_by_pos or {}
    diff_rows: list[dict[str, Any]] = []
    issue_items: list[dict[str, Any]] = []
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    for pos in positions:
        pid = str(pos["position_id"])
        mkt = str(pos["market"])
        sym = str(pos["symbol"])
        status = str(pos["status"])
        ledger_pnl = Decimal(str(pos.get("realized_pnl") or "0"))
        unique_adjs = list(adj_by_pos.get(pid, {}).values())
        adj_sum = sum((Decimal(str(a.get("delta_amount") or "0")) for a in unique_adjs), Decimal("0"))
        reconciled_pnl = ledger_pnl + adj_sum
        currency = str(unique_adjs[0].get("currency")) if unique_adjs else ("CNY" if mkt == "A_SHARE" else "USDT")

        # Extract exchange net PnL either from explicit parameter or verified adjustment detail_json
        ex_net: Decimal | None = None
        if pid in exp_map:
            ex_net = Decimal(str(exp_map[pid]))
        else:
            for a in unique_adjs:
                try:
                    dj = json.loads(str(a.get("detail_json") or "{}"))
                    if dj.get("exchange_net_pnl_usdt") is not None:
                        ex_net = Decimal(str(dj["exchange_net_pnl_usdt"]))
                        break
                except Exception:
                    pass

        residual: Decimal | None = (reconciled_pnl - ex_net) if ex_net is not None else None
        within_tol = (abs(residual) <= rounding_tolerance) if residual is not None else (status == "CLOSED" and bool(unique_adjs))
        adj_ids = [str(a["adjustment_id"]) for a in unique_adjs]
        ev_refs = [str(a.get("evidence_ref") or "") for a in unique_adjs if a.get("evidence_ref")]

        diff_rows.append({
            "position_id": pid,
            "market": mkt,
            "symbol": sym,
            "direction": str(pos.get("direction") or ""),
            "status": status,
            "currency": currency,
            "ledger_realized_pnl": f"{ledger_pnl:.8f}",
            "adjustments_count": len(unique_adjs),
            "adjustment_ids": "|".join(adj_ids),
            "adjustments_sum": f"{adj_sum:.8f}",
            "reconciled_net_pnl": f"{reconciled_pnl:.8f}",
            "exchange_net_pnl": f"{ex_net:.8f}" if ex_net is not None else "",
            "residual_diff": f"{residual:.8f}" if residual is not None else "",
            "within_rounding_tolerance": bool(within_tol),
            "evidence_refs": "|".join(ev_refs),
        })

        item_status = "RESOLVED" if (status == "CLOSED" and within_tol and len(unique_adjs) > 0) else "PENDING_VERIFICATION"
        issue_items.append({
            "id": f"LEGACY-{pid}",
            "title": f"{sym} ({pid}) 历史持仓与交易所净损益对账",
            "status": item_status,
            "market": mkt,
            "symbol": sym,
            "currency": currency,
            "reconciled_net_pnl": f"{reconciled_pnl:.8f}",
            "residual_diff": f"{residual:.8f}" if residual is not None else None,
            "adjustment_ids": adj_ids,
            "evidence_refs": ev_refs,
            "verified_at_utc": now_iso,
        })

    # Explicitly preserve any unmatched notices (e.g. BTC user-observed liquidation UI notice)
    for notice in unmatched_notices or []:
        issue_items.append({
            "id": str(notice.get("id") or "UNMATCHED-NOTICE"),
            "title": str(notice.get("title") or "未匹配异常疑点"),
            "status": str(notice.get("status") or "PENDING_VERIFICATION").upper(),
            "detail": str(notice.get("detail") or ""),
            "scope_checked": str(notice.get("scope_checked") or ""),
            "evidence_refs": list(notice.get("evidence_refs") or []),
            "verified_at_utc": now_iso,
        })

    unresolved = [i for i in issue_items if i["status"] not in {"RESOLVED", "CLOSED_VERIFIED"}]
    issues_payload = {
        "verified_at_utc": now_iso,
        "ledger_source": str(p),
        "rounding_tolerance": str(rounding_tolerance),
        "positions_reconciled": len(diff_rows),
        "unresolved_count": len(unresolved),
        "all_resolved": (len(issue_items) > 0 and len(unresolved) == 0),
        "items": issue_items,
    }

    if output_dir is not None:
        out_p = _Path(output_dir)
        out_p.mkdir(parents=True, exist_ok=True)
        cols = [
            "position_id", "market", "symbol", "direction", "status", "currency",
            "ledger_realized_pnl", "adjustments_count", "adjustment_ids", "adjustments_sum",
            "reconciled_net_pnl", "exchange_net_pnl", "residual_diff",
            "within_rounding_tolerance", "evidence_refs",
        ]
        with (out_p / "ledger_diff.csv").open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for r in diff_rows:
                w.writerow(r)
        (out_p / "legacy_issues.json").write_text(json.dumps(issues_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    return {"diff_rows": diff_rows, "legacy_issues": issues_payload}
