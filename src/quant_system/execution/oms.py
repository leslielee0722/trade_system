"""Lightweight Order Management System (OMS) with idempotent clOrdId, fill reconciliation, and local/OKX Reconciler."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

from quant_system.core.asset_master import AssetMasterRegistry, classify_okx_inst_market
from quant_system.core.config import AppConfig
from quant_system.core.models import ConvictionTier, Direction, Market, is_okx_swap_market
from quant_system.execution.event_ledger import (
    IntentFrozenError,
    ReplayableExecutionLedger,
)
from quant_system.execution.okx_adapter import OKXExecutionAdapter, OrderRejected
from quant_system.execution.settlement import owned_live_position, recover_closures
from quant_system.execution.live_receipts import (
    check_receipt,
    is_linked_stop,
    is_market_stop,
    unsafe_position,
)
from quant_system.execution.protection import positive, protected_contracts
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import NotificationDispatcher
from quant_system.risk.account_risk import (
    ProtectionState,
    evaluate_risk_matrix,
    verify_post_fill_protection,
)
from quant_system.risk.pre_trade import PreTradeRiskGate

logger = logging.getLogger(__name__)


def make_idempotent_cl_ord_id(prefix: str, inst_id: str, direction: str, nonce: str) -> str:
    """Create OKX-compliant alphanumeric clOrdId (<= 32 chars) for idempotent order submission."""
    digest = hashlib.sha256(f"{prefix}:{inst_id}:{direction}:{nonce}".encode("utf-8")).hexdigest()[:16].upper()
    clean_p = "".join(ch for ch in prefix.upper() if ch.isalnum())[:6] or "QS"
    return f"{clean_p}{digest}"


class OrderManagementSystem:
    """Manages order lifecycle: PreTradeRiskGate -> CREATED -> SUBMITTED -> fill poll -> FILLED/PARTIAL/REJECTED."""

    def __init__(
        self,
        config: AppConfig,
        ledger: PortfolioLedger,
        adapter: OKXExecutionAdapter,
        risk_gate: PreTradeRiskGate | None = None,
    ) -> None:
        self.config = config
        self.ledger = ledger
        self.adapter = adapter
        self.risk_gate = risk_gate or PreTradeRiskGate(config, ledger)
        self.event_ledger = ReplayableExecutionLedger(ledger)

    def _account_env_id(self) -> tuple[str, str]:
        env = "demo" if self.adapter.creds.simulated else self.config.system.environment
        key = str(getattr(self.adapter.creds, "api_key", "") or "local")
        acct = hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]
        return env, acct

    def _query_pending_algos(self, inst_id: str) -> list[dict[str, Any]]:
        if hasattr(self.adapter, "get_pending_algo_orders"):
            res = self.adapter.get_pending_algo_orders(inst_id)
            if isinstance(res, list):
                return res
        if hasattr(self.adapter, "all_pending_algos"):
            res = self.adapter.all_pending_algos(inst_id)
            if isinstance(res, list):
                return res
        raise AttributeError("adapter missing pending algo query method")

    def _run_live_pre_trade_matrix(
        self,
        *,
        action: str,
        source: str,
        inst_id: str,
        direction: Direction,
        stop_loss_price: float,
        requested_qty: float = 0.0,
        operator_authorized: bool = True,
    ) -> Any:
        """T21: Query real exchange balance, positions, protection & reconcile state (ZERO hardcoded True)."""
        now_dt = datetime.now(timezone.utc)
        balance_ok = False
        try:
            bal = self.adapter.get_account_balance()
            balance_ok = isinstance(bal, dict) and float(bal.get("total_eq_usd", -1)) >= 0
        except Exception:
            balance_ok = False

        positions_ok = False
        open_positions: list[dict[str, Any]] = []
        try:
            pos_list = self.adapter.get_open_positions()
            if isinstance(pos_list, list):
                positions_ok = True
                open_positions = pos_list
        except Exception:
            positions_ok = False

        margin_ok = False
        try:
            spec = self.adapter.get_instrument_spec(inst_id)
            margin_ok = isinstance(spec, dict) and float(spec.get("ct_val", 0)) > 0
        except Exception:
            margin_ok = False

        # Reconcile freshness (5-minute TTL)
        rec = self.ledger.get_last_reconcile_report() or {}
        rec_status = str(rec.get("status") or "UNAVAILABLE")
        rec_ts = rec.get("checked_at")
        protection_state = ProtectionState.PROTECTED_OK
        if not positions_ok:
            protection_state = ProtectionState.PROTECTION_UNAVAILABLE
        else:
            matched_pos = [p for p in open_positions if p.get("inst_id") == inst_id]
            if matched_pos and action.upper() == "OPEN" and not self.adapter.creds.simulated:
                raise ValueError("已存在同合约实盘持仓，禁止调整杠杆或再次开仓")
            if matched_pos:
                try:
                    algos = self._query_pending_algos(inst_id)
                    algo_failed = False
                except Exception:
                    algos = None
                    algo_failed = True
                # For ADD_ON, existing open position is still at its current stop in local ledger;
                # verify 100% qty coverage against current stop first, then post-fill check enforces the new lifted_sl!
                pre_planned_stop = stop_loss_price
                if action.upper() == "ADD_ON":
                    for lp in self.ledger.list_positions(status="OPEN"):
                        lp_sym = str(lp.get("symbol", "")).upper()
                        if lp_sym.replace("/", "-") in inst_id.upper() or inst_id.upper().startswith(lp_sym.split("/")[0] + "-"):
                            if float(lp.get("current_stop_price") or 0.0) > 0:
                                pre_planned_stop = float(lp["current_stop_price"])
                                break
                aud = verify_post_fill_protection(
                    position=matched_pos[0],
                    orders=algos,
                    planned_stop=pre_planned_stop,
                    checked_at_utc=rec_ts,
                    now_utc=now_dt,
                    max_age_seconds=300.0,
                    query_failed=algo_failed,
                )
                protection_state = aud.state
            elif rec_ts:
                # Flat account: verify reconcile freshness (<= 300s) without falsely failing on empty algos
                aud_flat = verify_post_fill_protection(
                    position={"inst_id": inst_id, "direction": direction.value, "contracts": 0},
                    orders=[],
                    planned_stop=stop_loss_price,
                    checked_at_utc=rec_ts,
                    now_utc=now_dt,
                    max_age_seconds=300.0,
                    query_failed=False,
                )
                protection_state = aud_flat.state

        env_id, _ = self._account_env_id()
        continuity_ok = True
        with self.ledger._connect() as conn:
            rows = conn.execute(
                "SELECT value_json FROM app_kv WHERE key = 'account_continuity_lock' OR key LIKE ?",
                (f"account_continuity:{env_id}:%",),
            ).fetchall()
            for r in rows:
                data = json.loads(r[0])
                if data.get("locked") or data.get("verified") is False or data.get("continuity_verified") is False:
                    continuity_ok = False
                    break

        open_qty = sum(float(p.get("quantity", 0.0)) for p in open_positions if p.get("inst_id") == inst_id)
        reduce_dir_ok = True
        if action.upper() == "REDUCE" and open_positions:
            matched_p = [p for p in open_positions if p.get("inst_id") == inst_id]
            if matched_p:
                reduce_dir_ok = str(matched_p[0].get("direction", "")).upper() == direction.value

        return evaluate_risk_matrix(
            action=action,
            source=source,
            balance_confirmed=balance_ok,
            positions_confirmed=positions_ok,
            protection_state=protection_state,
            reconcile_status=rec_status,
            safe_mode_active=bool(self.ledger.get_safe_mode().get("safe_mode", False)),
            kill_switch_active=bool(self.ledger.get_kill_switch().get("active", False)),
            margin_params_confirmed=margin_ok,
            account_continuity_verified=continuity_ok,
            requested_qty=requested_qty,
            open_qty=open_qty,
            reduce_direction_matches=reduce_dir_ok,
            operator_authorized=operator_authorized,
        )

    def verify_and_guard_post_fill_protection(
        self,
        *,
        inst_id: str,
        direction: Direction,
        remaining_contracts: float,
        planned_stop: float,
        pos_side: str | None = None,
        mgn_mode: str = "cross",
        mark_price: float | None = None,
        entry_client: str | None = None,
    ) -> dict[str, Any]:
        """T21: Re-verify active exchange stop-loss immediately after fill/partial-fill; freeze new risk on any gap."""
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            algos = self._query_pending_algos(inst_id)
            query_failed = False
        except Exception:
            algos = None
            query_failed = True

        if not self.adapter.creds.simulated and algos is not None:
            if len(algos) != 1 or not is_linked_stop(algos[0], entry_client, planned_stop):
                query_failed = bool(algos)
                algos = []
        eff_mark = mark_price
        if not eff_mark or eff_mark <= 0:
            try:
                eff_mark = self.adapter.get_ticker_price(inst_id)
            except Exception:
                eff_mark = None

        aud = verify_post_fill_protection(
            position={
                "inst_id": inst_id,
                "direction": direction.value,
                "contracts": remaining_contracts,
                "pos_side": pos_side or ("long" if direction == Direction.LONG else "short"),
                "mgn_mode": mgn_mode,
                "mark_price": eff_mark,
            },
            orders=algos,
            planned_stop=planned_stop,
            checked_at_utc=now_iso,
            now_utc=now_dt,
            max_age_seconds=300.0,
            query_failed=query_failed,
        )
        if aud.state != ProtectionState.PROTECTED_OK:
            self.ledger.save_okx_auto_config({"enabled": False})
            self.ledger.set_kill_switch(
                True,
                f"成交后保护核验异常 ({aud.state.value}): {inst_id} {aud.detail}",
                mode="BLOCK_NEW_ORDERS",
            )
            self.ledger.record_alert(
                market=classify_okx_inst_market(inst_id, self.config)[0].value,
                symbol=inst_id,
                alert_type="POST_FILL_PROTECTION_GAP",
                severity="HIGH",
                title=f"成交后保护核验失败 ({aud.state.value}) — 已冻结新增风险",
                message=f"标的 `{inst_id}` 剩余 `{remaining_contracts}` 张，核验结果 `{aud.state.value}`：{aud.detail}",
                detail={"state": aud.state.value, "remaining": remaining_contracts},
                dedup_key=f"POST_FILL_PROT:{inst_id}:{aud.state.value}:{now_iso[:16]}",
            )
        return {
            "state": aud.state.value,
            "inst_id": inst_id,
            "required_contracts": float(aud.required_contracts),
            "covered_contracts": float(aud.covered_contracts),
            "raw_active_contracts": float(aud.raw_active_contracts),
            "detail": aud.detail,
            "checked_at_utc": now_iso,
        }

    def recover_frozen_intents(self) -> list[dict[str, Any]]:
        """T20 / F31: On restart or reconnect, query exchange by original clOrdId for every UNKNOWN_FROZEN/SENDING intent.

        Idempotently reconciles partial fills + cancels, settles local OMS/position state without duplicate orders,
        and verifies/lifts full-position stop-loss coverage on the actual live exchange quantity.
        """
        env, acct = self._account_env_id()
        results: list[dict[str, Any]] = []
        for row in self.event_ledger.list_frozen_intents(environment=env, account_id=acct):
            iid = str(row["intent_id"])
            cl_id = str(row["cl_ord_id"])
            inst_id = str(row["inst_id"])
            act_type = str(row.get("action_type") or "OPEN").upper()
            dir_enum = Direction(str(row["direction"]))
            oms_rec = self.ledger.get_oms_order(cl_id)
            planned_sl = float(row.get("stop_loss_price") or (oms_rec or {}).get("stop_loss_price") or 0.0)
            try:
                detail = self.adapter.get_order_detail(inst_id, cl_ord_id=cl_id)
                ex_state = str(detail.get("state", "")).lower()
                filled = float(detail.get("acc_fill_sz", 0.0) or 0.0)
                avg_px = float(detail.get("avg_px", 0.0) or 0.0)
                fee = float(detail.get("fee", 0.0) or 0.0)
                ex_ord_id = str(detail.get("ord_id") or detail.get("order_id") or "")
                if ex_state == "filled":
                    new_st = "FILLED"
                elif ex_state in {"canceled", "mmp_canceled"}:
                    new_st = "PARTIALLY_FILLED_CANCELED" if filled > 0 else "CANCELED"
                elif ex_state in {"live", "partially_filled"}:
                    new_st = "SUBMITTED"
                else:
                    new_st = "UNKNOWN_FROZEN"

                delta_qty = 0.0
                prot_check: dict[str, Any] | None = None
                if new_st != "UNKNOWN_FROZEN":
                    self.event_ledger.mark_intent_state(iid, new_st, reason=f"recovered:{ex_state}")
                    ct_val = float((oms_rec or {}).get("ct_val") or 1.0)
                    if filled > 0 and avg_px > 0:
                        snap = self.event_ledger.record_cumulative_fill_snapshot(
                            environment=env,
                            account_id=acct,
                            market=str(row["market"]),
                            symbol=str(row["symbol"]),
                            inst_id=inst_id,
                            cycle_id=f"CYC-{inst_id}-{cl_id[:8]}",
                            direction=str(row["direction"]),
                            side="buy" if str(row["direction"]) == "LONG" else "sell",
                            cum_qty=filled,
                            avg_price=avg_px,
                            cum_fee=fee,
                            event_time_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            intent_id=iid,
                            cl_ord_id=cl_id,
                            exchange_ord_id=ex_ord_id,
                            ct_val=ct_val,
                        )
                        delta_qty = float(snap.get("delta_qty") or 0.0)

                    # Settle OMS order & position mirror idempotently
                    if oms_rec is not None and new_st in {"FILLED", "PARTIALLY_FILLED_CANCELED", "CANCELED"}:
                        if act_type == "OPEN" and int(oms_rec.get("mirror_entry") or 0) == 1:
                            try:
                                self.ledger.settle_entry(
                                    cl_id,
                                    new_st,
                                    filled if filled > 0 else 0.0,
                                    avg_px if filled > 0 else 0.0,
                                    fee,
                                )
                            except Exception:
                                self.ledger.update_oms_order(
                                    cl_id, state=new_st, filled_sz=filled, avg_fill_price=avg_px, fee_paid=fee
                                )
                        else:
                            self.ledger.update_oms_order(
                                cl_id,
                                state=new_st,
                                exchange_ord_id=ex_ord_id or oms_rec.get("exchange_ord_id"),
                                filled_sz=filled,
                                avg_fill_price=avg_px,
                                fee_paid=fee,
                            )
                            if act_type == "ADD_ON" and delta_qty > 0 and avg_px > 0:
                                for lp in self.ledger.list_positions(status="OPEN"):
                                    if lp["market"] == str(row["market"]) and lp["symbol"] == str(row["symbol"]):
                                        try:
                                            self.ledger.pyramid_add_position(
                                                lp["position_id"],
                                                add_price=avg_px,
                                                add_quantity=round(delta_qty * ct_val, 6),
                                                new_stop_price=planned_sl if planned_sl > 0 else None,
                                            )
                                        except Exception as add_exc:
                                            logger.warning("Recovered add-on local mirror failed (%s): %s", lp["position_id"], add_exc)
                                        break

                    # F31: If add-on or entry filled any contracts during disconnect, verify/replace full-position stop!
                    if filled > 0 and planned_sl > 0:
                        live_total = 0.0
                        live_pos_side: str | None = None
                        live_mgn_mode = self.adapter.creds.td_mode
                        try:
                            for p in self.adapter.get_open_positions() or []:
                                if str(p.get("inst_id")) == inst_id and str(p.get("direction", "")).upper() == dir_enum.value:
                                    live_total += abs(float(p.get("quantity") or 0.0))
                                    live_pos_side = p.get("pos_side")
                                    live_mgn_mode = str(p.get("mgn_mode") or live_mgn_mode)
                        except Exception:
                            live_total = 0.0
                        eff_total = live_total if live_total > 0 else filled
                        if act_type == "ADD_ON" and delta_qty > 0 and hasattr(self.adapter, "replace_position_stop_loss"):
                            try:
                                self.adapter.replace_position_stop_loss(
                                    inst_id=inst_id,
                                    direction=dir_enum,
                                    total_size=eff_total,
                                    new_stop_loss_price=planned_sl,
                                    mgn_mode=live_mgn_mode,
                                    pos_side=live_pos_side,
                                )
                            except Exception as sl_exc:
                                self.ledger.save_okx_auto_config({"enabled": False})
                                self.ledger.set_kill_switch(
                                    True,
                                    f"恢复加仓意图 {iid} 后全仓止损替换异常 ({sl_exc}) — 已保留新保护并冻结新增风险",
                                    mode="BLOCK_NEW_ORDERS",
                                )
                        prot_check = self.verify_and_guard_post_fill_protection(
                            inst_id=inst_id,
                            direction=dir_enum,
                            remaining_contracts=eff_total,
                            planned_stop=planned_sl,
                            pos_side=live_pos_side,
                            mgn_mode=live_mgn_mode,
                            mark_price=avg_px,
                        )
                results.append(
                    {
                        "intent_id": iid,
                        "cl_ord_id": cl_id,
                        "action_type": act_type,
                        "state": new_st,
                        "filled_sz": filled,
                        "delta_qty": delta_qty,
                        "protection_check": prot_check,
                    }
                )
            except Exception as exc:
                self.event_ledger.mark_intent_state(iid, "UNKNOWN_FROZEN", reason=f"recover_failed:{type(exc).__name__}")
                results.append({"intent_id": iid, "cl_ord_id": cl_id, "state": "UNKNOWN_FROZEN", "error": str(exc)})
        return results

    def submit_reduce_order(
        self,
        *,
        inst_id: str,
        direction: Direction,
        requested_qty: float,
        mgn_mode: str = "cross",
        pos_side: str | None = None,
        operator_authorized: bool = True,
        client_id: str | None = None,
    ) -> dict[str, Any]:
        """T21: Explicitly validated REDUCE order (rejects zero-position, over-size, or wrong-direction reduce)."""
        decision = self._run_live_pre_trade_matrix(
            action="REDUCE",
            source="MANUAL",
            inst_id=inst_id,
            direction=direction,
            stop_loss_price=0.0,
            requested_qty=requested_qty,
            operator_authorized=operator_authorized,
        )
        if not decision.allowed:
            raise ValueError("; ".join(decision.blocking_reasons))
        if not self.adapter.creds.simulated:
            positions = [p for p in self.adapter.get_open_positions() if p.get("inst_id") == inst_id]
            if (
                not client_id
                or len(positions) != 1
                or positions[0].get("direction") != direction.value
                or positions[0].get("pos_side") != pos_side
                or positions[0].get("mgn_mode") != "isolated"
                or float(positions[0]["quantity"]) != requested_qty
                or self.adapter.get_pending_orders(inst_id) != []
            ):
                raise ValueError("平仓仓位或在途委托发生变化，请重新核对")
            res = self.adapter.close_okx_position(
                inst_id,
                mgn_mode=mgn_mode,
                pos_side=pos_side,
                direction=direction,
                requested_qty=requested_qty,
                client_id=client_id,
            )
            return {
                "status": "REDUCE_SUBMITTED",
                "inst_id": inst_id,
                "cl_ord_id": client_id,
                "order_id": res["data"][0].get("ordId"),
            }
        res = self.adapter.close_okx_position(inst_id, mgn_mode=mgn_mode, pos_side=pos_side)
        return {"status": "REDUCE_SUBMITTED", "inst_id": inst_id, "exchange_result": res}

    def submit_okx_order(
        self,
        market: Market,
        symbol: str,
        inst_id: str,
        direction: Direction,
        size: float,
        stop_loss_price: float,
        leverage: float = 1.0,
        order_type: str = "market",
        limit_price: float | None = None,
        take_profit_price: float | None = None,
        ref_price: float | None = None,
        ct_val: float = 1.0,
        source: str = "MANUAL",
        idempotency_nonce: str | None = None,
        conviction_tier: ConvictionTier = ConvictionTier.MEDIUM,
        conviction_score: float = 70.0,
        strategy_name: str = "okx_oms",
        mirror_to_ledger: bool = True,
        plan: dict[str, str] | None = None,
        intent_id: str | None = None,
        verify_live_risk_and_protection: bool = False,
        operator_authorized: bool = True,
        expected_total_contracts: float | None = None,
        defer_post_fill_protection_check: bool = False,
    ) -> dict[str, Any]:
        env_id, acct_id = self._account_env_id()
        action_type = "ADD_ON" if source == "OKX_AUTO_PYRAMID" else "OPEN"
        manual_live = not self.adapter.creds.simulated
        if manual_live and (
            self.config.system.environment != "live"
            or source != "MANUAL_OKX"
            or not verify_live_risk_and_protection
            or not operator_authorized
            or order_type != "fok"
            or not limit_price
            or not intent_id
            or leverage != 1
            or not mirror_to_ledger
            or defer_post_fill_protection_check
        ):
            raise ValueError("实盘开仓只能由手工确认并带限价和保护核验")

        # 0. T21 unified live risk matrix check (when enabled on real execution paths)
        if verify_live_risk_and_protection:
            matrix_dec = self._run_live_pre_trade_matrix(
                action=action_type,
                source="AUTO" if "AUTO" in source.upper() else "MANUAL",
                inst_id=inst_id,
                direction=direction,
                stop_loss_price=stop_loss_price,
                requested_qty=size,
                operator_authorized=operator_authorized,
            )
            if not matrix_dec.allowed:
                raise ValueError(f"统一风控矩阵拦截: {'; '.join(matrix_dec.blocking_reasons)}")

        # 1. T20 / P1-1 unified stable intent & atomic claim-before-send (also rejects frozen instruments!)
        nonce = idempotency_nonce or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        eff_intent_id = intent_id
        claimed_intent: dict[str, Any] | None = None
        if eff_intent_id:
            # P1-1: NEVER allow bypassing an UNKNOWN_FROZEN / SENDING intent on the same instrument
            # by swapping to a brand-new intent_id!
            frozen_list = self.event_ledger.list_frozen_intents(environment=env_id, account_id=acct_id, inst_id=inst_id)
            other_frozen = [f for f in frozen_list if str(f.get("intent_id")) != str(eff_intent_id)]
            if other_frozen:
                f0 = other_frozen[0]
                raise IntentFrozenError(
                    f"标的 {inst_id} 存在未决冻结意图 {f0['intent_id']} ({f0['cl_ord_id']} · {f0['state']})，禁止通过更换 intent_id 绕过对账确认"
                )
            claimed, claimed_intent = self.event_ledger.claim_intent_for_send(
                intent_id=eff_intent_id,
                environment=env_id,
                account_id=acct_id,
                market=market.value,
                symbol=symbol,
                inst_id=inst_id,
                direction=direction.value,
                action_type=action_type,
                size=size,
                stop_loss_price=stop_loss_price,
            )
            cl_ord_id = str(claimed_intent["cl_ord_id"])
            if not claimed:
                existing_oms = self.ledger.get_oms_order(cl_ord_id)
                return {
                    "status": "IDEMPOTENT_REPLAY",
                    "intent_id": eff_intent_id,
                    "cl_ord_id": cl_ord_id,
                    "order": existing_oms or claimed_intent,
                    "message": f"幂等拦截：意图 {eff_intent_id} ({cl_ord_id}) 已在途或已处理",
                }
        else:
            cl_ord_id = make_idempotent_cl_ord_id("QSO", inst_id, direction.value, nonce)
            existing = self.ledger.get_oms_order(cl_ord_id)
            if existing:
                if existing["state"] not in {"REJECTED", "CANCELED"}:
                    return {"status": "IDEMPOTENT_REPLAY", "order": existing, "message": f"幂等拦截：订单 {cl_ord_id} 已提交"}
                retry_nonce = f"{nonce}:retry:{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}"
                cl_ord_id = make_idempotent_cl_ord_id("QSO", inst_id, direction.value, retry_nonce)
            # Block bypassing an existing frozen intent on the same instrument with a fresh nonce!
            frozen_list = self.event_ledger.list_frozen_intents(environment=env_id, account_id=acct_id, inst_id=inst_id)
            if frozen_list:
                f0 = frozen_list[0]
                raise IntentFrozenError(
                    f"标的 {inst_id} 存在未决冻结意图 {f0['intent_id']} ({f0['cl_ord_id']} · {f0['state']})，禁止换编号重发"
                )

        # Use exactly the same tick-normalized price for the gate, ledger and exchange.
        spec = self.adapter.get_instrument_spec(inst_id)
        if isinstance(spec, dict) and spec.get("tick_sz_str"):
            stop_loss_price=float(OKXExecutionAdapter.format_to_step(stop_loss_price,spec["tick_sz_str"]))
        # 2. Mandatory Pre-Trade Risk Gate (includes P0-8 environment guardrail & P0-4 reconciliation lock)
        gate_res = self.risk_gate.check_order(
            market=market,
            inst_id=inst_id,
            symbol=symbol,
            direction=direction,
            size=size,
            leverage=leverage,
            stop_loss_price=stop_loss_price,
            ref_price=ref_price,
            limit_price=limit_price,
            ct_val=ct_val,
            is_addon=(source == "OKX_AUTO_PYRAMID"),
            check_exchange_env=True,
            simulated=self.adapter.creds.simulated,
            check_duplicate=(not bool(eff_intent_id)),
            exclude_intent_id=eff_intent_id,
        )
        if not gate_res.passed:
            if eff_intent_id:
                self.event_ledger.mark_intent_state(eff_intent_id, "REJECTED", reason=gate_res.reason[:200])
            raise ValueError(gate_res.reason)

        # 3. Record CREATED state (including ref_price & ct_val for pending risk reservation)
        self.ledger.create_oms_order(
            cl_ord_id=cl_ord_id,
            market=market.value,
            symbol=symbol,
            inst_id=inst_id,
            direction=direction.value,
            order_type=order_type,
            requested_sz=size,
            stop_loss_price=stop_loss_price,
            leverage=leverage,
            simulated=self.adapter.creds.simulated,
            source=source,
            ref_price=float(limit_price or ref_price or 0.0),
            plan=plan,
            mirror_entry=mirror_to_ledger,
            ct_val=float(ct_val or 1.0),
        )

        # 4. Submit to OKX with clOrdId & exchange-side stop-loss (network call strictly outside DB txn!)
        try:
            ack = self.adapter.place_confirmed_order(
                inst_id=inst_id,
                direction=direction,
                size=size,
                stop_loss_price=stop_loss_price,
                leverage=leverage,
                order_type=order_type,
                limit_price=limit_price,
                take_profit_price=take_profit_price,
                cl_ord_id=cl_ord_id,
            )
            order_rec = self.ledger.update_oms_order(cl_ord_id, state="SUBMITTED", exchange_ord_id=ack.order_id)
            if eff_intent_id:
                self.event_ledger.mark_intent_state(eff_intent_id, "SUBMITTED", reason=f"ord:{ack.order_id}")
        except Exception as exc:
            err_str = str(exc) if not manual_live else "实盘委托需核对：" + type(exc).__name__
            fail_state = "REJECTED" if isinstance(exc, OrderRejected) else "UNKNOWN_NEED_CHECK"
            self.ledger.update_oms_order(cl_ord_id, state=fail_state, error_msg=err_str[:500])
            if eff_intent_id:
                intent_fail = "REJECTED" if isinstance(exc, OrderRejected) else "UNKNOWN_FROZEN"
                self.event_ledger.mark_intent_state(eff_intent_id, intent_fail, reason=err_str[:250])
            raise

        # 5. Query actual fill execution details from OKX (actual fillPx, accFillSz, fee)
        fill_px = 0.0
        filled_sz = 0.0
        fee_paid = 0.0
        final_state = "PENDING_RECONCILIATION"

        try:
            for attempt in range(2):
                detail = self.adapter.get_order_detail(inst_id, ord_id=ack.order_id, cl_ord_id=cl_ord_id)
                if detail.get("cl_ord_id") and detail["cl_ord_id"] != cl_ord_id:
                    raise ValueError("委托编号不一致")
                if source == "MANUAL_OKX" and not self.adapter.creds.simulated and (
                    detail.get("cl_ord_id") != cl_ord_id
                    or (detail.get("ord_id") or detail.get("order_id")) != ack.order_id
                ):
                    raise ValueError("实盘回报与原委托编号未匹配")
                if manual_live:
                    check_receipt(order_rec, detail)
                ex_state = detail.get("state", "")
                if detail.get("avg_px", 0.0) > 0:
                    fill_px = float(detail["avg_px"])
                if detail.get("acc_fill_sz", 0.0) > 0:
                    filled_sz = float(detail["acc_fill_sz"])
                fee_paid = float(detail.get("fee", 0.0))

                if ex_state == "filled":
                    final_state = "FILLED"
                    break
                if ex_state == "partially_filled" and filled_sz > 0:
                    final_state = "PARTIALLY_FILLED"
                    break
                if ex_state in {"canceled", "mmp_canceled"}:
                    final_state = "PARTIALLY_FILLED_CANCELED" if filled_sz > 0 else "CANCELED"
                    break
                if attempt == 0 and order_type.lower() == "market":
                    time.sleep(0.35)
        except Exception as poll_exc:
            logger.warning(
                "Order detail poll failed for %s -> PENDING_RECONCILIATION: %s",
                cl_ord_id,
                type(poll_exc).__name__ if manual_live else poll_exc,
            )
            final_state = "PENDING_RECONCILIATION"

        # P0-4: NEVER treat unconfirmed SUBMITTED/timeout as filled; ALWAYS preserve confirmed partial fills even on cancel!
        has_confirmed_fill = filled_sz > 0 and fill_px > 0 and final_state in {"FILLED", "PARTIALLY_FILLED", "PARTIALLY_FILLED_CANCELED"}
        if final_state in {"FILLED", "PARTIALLY_FILLED", "PARTIALLY_FILLED_CANCELED"} and not has_confirmed_fill:
            final_state = "PENDING_RECONCILIATION"

        if manual_live and final_state != "PENDING_RECONCILIATION":
            try:
                PositionReconciler(self.config, self.ledger, self.adapter)._settle_pending_entry(
                    self, order_rec, detail, final_state
                )
                order_rec = self.ledger.get_oms_order(cl_ord_id)
                final_state = order_rec["state"]
            except (ValueError, KeyError, ArithmeticError) as exc:
                final_state = "UNKNOWN_NEED_CHECK"
                order_rec = self.ledger.update_oms_order(
                    cl_ord_id, state=final_state, error_msg=type(exc).__name__
                )
                self.ledger.set_kill_switch(True, "实盘成交无法完整入账，必须先核对")
        elif mirror_to_ledger:
            try:
                order_rec = self.ledger.settle_entry(
                    cl_ord_id, final_state, filled_sz if has_confirmed_fill else 0.0,
                    fill_px if has_confirmed_fill else 0.0, fee_paid, strategy_name=strategy_name,
                    conviction_tier=conviction_tier, conviction_score=conviction_score,
                )
                final_state = order_rec["state"]
            except (ValueError, KeyError) as exc:
                final_state = "UNKNOWN_NEED_CHECK"
                order_rec = self.ledger.update_oms_order(cl_ord_id, state=final_state, error_msg=str(exc))
                self.ledger.save_okx_auto_config({"enabled": False})
        else:
            order_rec = self.ledger.update_oms_order(
                cl_ord_id, state=final_state, filled_sz=filled_sz if has_confirmed_fill else 0.0,
                avg_fill_price=fill_px if has_confirmed_fill else 0.0, fee_paid=fee_paid,
            )

        # P0-2 Post-fill actual risk calculation based on real execution price + fees
        actual_risk_usd = (
            round(abs(fill_px - stop_loss_price) * filled_sz * ct_val + abs(fee_paid), 4)
            if has_confirmed_fill
            else 0.0
        )

        # T20 + T31: Monotonic cumulative fill mirroring into ReplayableExecutionLedger (does NOT double-charge!)
        if has_confirmed_fill and not manual_live:
            self.event_ledger.record_cumulative_fill_snapshot(
                environment=env_id,
                account_id=acct_id,
                market=market.value,
                symbol=symbol,
                inst_id=inst_id,
                cycle_id=f"CYC-{inst_id}-{cl_ord_id[:8]}",
                direction=direction.value,
                side="buy" if direction == Direction.LONG else "sell",
                cum_qty=filled_sz,
                avg_price=fill_px,
                cum_fee=fee_paid,
                event_time_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                intent_id=eff_intent_id,
                cl_ord_id=cl_ord_id,
                exchange_ord_id=ack.order_id,
                ct_val=ct_val,
            )
        if eff_intent_id and (
            not manual_live or final_state in {"PENDING_RECONCILIATION", "UNKNOWN_NEED_CHECK"}
        ):
            if final_state == "PENDING_RECONCILIATION":
                self.event_ledger.mark_intent_state(eff_intent_id, "TIMEOUT_QUERY_FIRST", reason="fill_poll_pending")
            else:
                self.event_ledger.mark_intent_state(eff_intent_id, final_state, reason="settled")

        # T21 + T32 (F06): Post-fill protection recheck against FULL total remaining contracts
        # (never only the incremental add-on fill size!)
        protection_check = None
        if verify_live_risk_and_protection and has_confirmed_fill and not defer_post_fill_protection_check:
            live_pos_qty = 0.0
            live_pos_side: str | None = None
            live_mark: float | None = None
            live_problem = ""
            try:
                open_rows = self.adapter.get_open_positions() or []
                if manual_live:
                    linked = [p for p in open_rows if p["inst_id"] == inst_id]
                    if (
                        len(linked) != 1
                        or linked[0]["direction"] != direction.value
                        or float(linked[0]["quantity"]) != filled_sz
                    ):
                        live_problem = "实盘仓位与成交回报不一致"
                    else:
                        live_problem = unsafe_position(linked[0], stop_loss_price)
                        if not owned_live_position(self.ledger, self.adapter, order_rec, linked[0]):
                            live_problem = "实盘仓位未能关联到原始开仓成交"
                for p in open_rows:
                    if str(p.get("inst_id", "")) == inst_id and str(p.get("direction", "")).upper() == direction.value:
                        live_pos_qty += abs(float(p.get("quantity", 0.0) or 0.0))
                        if p.get("pos_side"):
                            live_pos_side = str(p["pos_side"])
                        if float(p.get("mark_price") or 0.0) > 0:
                            live_mark = float(p["mark_price"])
            except Exception:
                live_pos_qty = 0.0
                if manual_live:
                    live_problem = "实盘仓位未能确认"
            total_contracts_to_protect = max(
                float(filled_sz),
                float(expected_total_contracts or 0.0),
                live_pos_qty,
            )
            protection_check = self.verify_and_guard_post_fill_protection(
                inst_id=inst_id,
                direction=direction,
                remaining_contracts=total_contracts_to_protect,
                planned_stop=stop_loss_price,
                pos_side=live_pos_side,
                mgn_mode=self.adapter.creds.td_mode,
                mark_price=live_mark or fill_px or ref_price,
                entry_client=cl_ord_id,
            )
            if manual_live:
                if final_state != "FILLED":
                    live_problem = "全部成交或取消委托出现异常回报"
                if live_problem:
                    self.ledger.set_kill_switch(True, live_problem, mode="BLOCK_NEW_ORDERS")
                    protection_check.update(state="PROTECTION_UNAVAILABLE", detail=live_problem)

        return {
            "status": final_state,
            "intent_id": eff_intent_id,
            "order_id": ack.order_id,
            "cl_ord_id": cl_ord_id,
            "inst_id": inst_id,
            "simulated": self.adapter.creds.simulated,
            "avg_fill_price": fill_px,
            "filled_sz": filled_sz,
            "fee_paid": fee_paid,
            "actual_risk_usd": actual_risk_usd,
            "protection_check": protection_check,
            "order": order_rec,
            "message": (
                "订单已提交但尚未确认成交，已进入 PENDING_RECONCILIATION 待对账状态（未写入本地持仓）"
                if final_state == "PENDING_RECONCILIATION"
                else ack.message
            ),
        }


class PositionReconciler:
    """Reconciles local SQLite open positions vs live OKX open positions (Blueprint Sec. 11).

    On ANY discrepancy -> pauses OKX Demo auto-trading and dispatches a WeChat alert!
    """

    def __init__(self, config: AppConfig, ledger: PortfolioLedger, adapter: OKXExecutionAdapter) -> None:
        self.config = config
        self.ledger = ledger
        self.adapter = adapter
        self.assets = AssetMasterRegistry(config)

    def _settle_pending_entry(self, oms, order, detail, target):
        """Keep delayed strategy fills, intent state and the position in one commit."""
        client_id = order["cl_ord_id"]
        exchange_id = detail.get("ord_id") or detail.get("order_id") or order["exchange_ord_id"]
        if order["exchange_ord_id"] and exchange_id != order["exchange_ord_id"]:
            raise ValueError("交易所委托编号不一致")
        if not self.adapter.creds.simulated:
            exchange_id = check_receipt(order, detail)
        env, account = oms._account_env_id()
        with self.ledger._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            intent = conn.execute(
                "SELECT * FROM strategy_intents WHERE cl_ord_id=?", (client_id,)
            ).fetchone()
            if intent and (intent["environment"], intent["account_id"]) != (env, account):
                raise ValueError("委托与对账账户不一致")
            if not self.adapter.creds.simulated and order["source"] == "MANUAL_OKX":
                if not intent or not exchange_id or detail.get("cl_ord_id") != client_id:
                    raise ValueError("实盘委托缺少匹配的意图、客户单号或交易所单号")
                # A lost POST response leaves no exchange ID. Bind it only in
                # the same transaction as the verified fill and position.
                updated = conn.execute(
                    """UPDATE oms_orders SET exchange_ord_id=?
                       WHERE cl_ord_id=? AND (exchange_ord_id IS NULL OR exchange_ord_id=?)""",
                    (exchange_id, client_id, exchange_id),
                )
                if not updated.rowcount:
                    raise ValueError("对账期间交易所委托编号已变化")
            plan = json.loads(order.get("plan_json") or "{}") if not self.adapter.creds.simulated else {}
            settled = self.ledger.settle_entry(
                client_id,
                target,
                float(detail["acc_fill_sz"]),
                float(detail["avg_px"]),
                float(detail["fee"]),
                _transaction=conn,
                strategy_name=plan.get("strategy") or "okx_oms",
                conviction_tier=ConvictionTier(plan.get("conviction_tier") or "MEDIUM"),
                conviction_score=float(plan.get("conviction_score") or 70.0),
            )
            if not intent:
                return  # Legacy orders have no stable strategy account binding.
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if settled["filled_sz"] > 0:
                oms.event_ledger.record_cumulative_fill_snapshot(
                    environment=env, account_id=account, market=settled["market"],
                    symbol=settled["symbol"], inst_id=settled["inst_id"],
                    cycle_id=f"CYC-{settled['inst_id']}-{client_id[:8]}",
                    direction=settled["direction"],
                    side="buy" if settled["direction"] == "LONG" else "sell",
                    cum_qty=settled["filled_sz"], avg_price=settled["avg_fill_price"],
                    cum_fee=settled["fee_paid"], event_time_utc=now,
                    intent_id=intent["intent_id"], cl_ord_id=client_id,
                    exchange_ord_id=exchange_id, ct_val=settled["ct_val"], _transaction=conn,
                )
            conn.execute(
                "UPDATE strategy_intents SET state=?, frozen_reason='', updated_at=? WHERE cl_ord_id=?",
                (settled["state"], now, client_id),
            )

    def recover_pending_entries(self, *, manual_live: bool = False) -> None:
        """Re-query cumulative quantities. Never resubmit, guess an exit or replay a pyramid fill."""
        oms = OrderManagementSystem(self.config, self.ledger, self.adapter)
        # Manual live supports initial entries only. Use the atomic settlement
        # below, never the general recovery which can amend pyramid stops.
        if not manual_live:
            try:
                oms.recover_frozen_intents()
            except Exception as exc:
                logger.warning("冻结意图恢复检查异常（保留冻结态）: %s", exc)
        for order in self.ledger.list_pending_oms_orders():
            if not order["mirror_entry"] or bool(order["simulated"]) != self.adapter.creds.simulated:
                continue
            if order["state"] == "CREATED" and not manual_live:
                continue
            try:
                detail = self.adapter.get_order_detail(
                    order["inst_id"], ord_id=order["exchange_ord_id"], cl_ord_id=order["cl_ord_id"]
                )
                if detail.get("cl_ord_id") and detail["cl_ord_id"] != order["cl_ord_id"]:
                    raise ValueError("委托编号不一致")
                size = float(detail["acc_fill_sz"])
                ex_state = detail["state"]
                if ex_state == "filled":
                    target = "FILLED"
                elif ex_state in {"canceled", "mmp_canceled"}:
                    target = "PARTIALLY_FILLED_CANCELED" if size else "CANCELED"
                elif ex_state in {"live", "partially_filled"} and size > 0:
                    target = "PARTIALLY_FILLED"
                else:
                    continue
                self._settle_pending_entry(oms, order, detail, target)
            except Exception as exc:
                logger.warning(
                    "保留委托冻结，成交回报暂不可用 %s: %s",
                    order["cl_ord_id"],
                    type(exc).__name__ if manual_live else exc,
                )

    def reconcile(
        self, push_wechat: bool = True, *, manual_live: bool = False, before_dispatch: str | None = None
    ) -> dict[str, Any]:
        # A reserved CREATED row belongs to the caller and has not reached OKX.
        # During this read-only snapshot do not settle, recover or publish an all-clear.
        if before_dispatch is not None:
            reserved = self.ledger.get_oms_order(before_dispatch)
            if (
                not manual_live
                or not reserved
                or reserved["state"] != "CREATED"
                or reserved["simulated"]
                or reserved["source"] != "MANUAL_OKX"
            ):
                raise ValueError("实盘发送前的委托状态不符")
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not self.adapter.creds.is_configured:
            report = {
                "checked_at": now_iso,
                "status": "SKIPPED_NOT_CONFIGURED",
                "matched_count": 0,
                "discrepancies": [],
                "auto_trading_paused": False,
                "summary": "OKX API 密钥尚未完整配置，跳过交易所对账。",
            }
            self.ledger.save_reconcile_report(report)
            return report

        if manual_live and (self.adapter.creds.simulated or self.config.system.environment != "live"):
            raise ValueError("实盘对账账户不符")
        if before_dispatch is None:
            self.recover_pending_entries(manual_live=manual_live)
        try:
            okx_positions = self.adapter.get_open_positions()
            if not isinstance(okx_positions, list):
                raise ValueError("持仓查询未返回列表")
        except Exception as exc:
            self.ledger.save_okx_auto_config({"enabled": False})
            report = {
                "checked_at": now_iso,
                "status": "UNKNOWN",
                "matched_count": 0,
                "simulated": self.adapter.creds.simulated,
                "discrepancies": [],
                "auto_trading_paused": True,
                "summary": "实盘持仓核验失败，禁止新增仓位"
                if manual_live
                else f"持仓核验失败，暂停交易：{exc}",
            }
            self.ledger.save_reconcile_report(report)
            return report
        local_positions = [
            p
            for p in self.ledger.list_positions(status="OPEN")
            if is_okx_swap_market(p["market"])
        ]

        discrepancies: list[dict[str, Any]] = []
        closures = (
            []
            if before_dispatch is not None
            else recover_closures(
                self.ledger, self.adapter, local_positions, okx_positions,
                manual_live=manual_live, issues=discrepancies
            )
        )
        if closures:
            closed={r["position_id"] for r in closures}
            local_positions=[p for p in local_positions if p["position_id"] not in closed]

        # Build comparable maps keyed by canonical symbol (BTC/USDT, XAU, CL, NVDA, SPY, ...)
        ex_map: dict[str, dict[str, Any]] = {}
        ambiguous = set()
        for p in okx_positions:
            inst_id = p["inst_id"]
            spec = self.assets.get_by_okx_inst_id(inst_id)
            sym = spec.data_symbol if spec else classify_okx_inst_market(inst_id, self.config)[1]
            # Multiple position sides or margin modes cannot be silently netted in this ledger.
            if sym.upper() in ex_map:
                ambiguous.add(sym.upper())
            try:
                ct_val = float(positive(self.adapter.get_instrument_spec(inst_id)["ct_val"]))
            except Exception:
                ct_val = 0.0
            if not ct_val or not positive(p.get("quantity")) or not positive(p.get("avg_price")):
                ambiguous.add(sym.upper())
            ex_map[sym.upper()] = {
                "inst_id": inst_id,
                "direction": p["direction"],
                "base_qty": float(p["quantity"]) * ct_val
                if manual_live
                else round(float(p["quantity"]) * ct_val, 6),
                "leverage": p.get("leverage"),
                "liquidation_price": p.get("liquidation_price"),
                "liquidation_penalty": p.get("liquidation_penalty"),
                "ct_val": ct_val,
                "inst_type": p.get("inst_type", "SWAP"),
                "contracts": float(p["quantity"]),
                "quantity": float(p["quantity"]),
                "venue_position_id": p.get("venue_position_id"),
                "opened_at_ms": p.get("opened_at_ms"),
                "pos_side": p.get("pos_side", "net"),
                "mark_price": p.get("mark_price"),
                "mgn_mode": p.get("mgn_mode"),
                "avg_price": float(p["avg_price"]),
            }

        loc_map: dict[str, dict[str, Any]] = {}
        for p in local_positions:
            key = str(p["symbol"]).upper()
            if key not in loc_map:
                loc_map[key] = {
                    "direction": p["direction"],
                    "base_qty": float(p["quantity"]),
                    "avg_price": float(p["avg_entry_price"]),
                    "leverage": float(p["leverage"]),
                    "position_id": p["position_id"],
                    "stop": float(p["current_stop_price"]),
                    "inst_id": (self.ledger.linked_entry(p["position_id"]) or {}).get("inst_id")
                    if manual_live
                    else None,
                }
            else:
                if manual_live or loc_map[key]["direction"] != p["direction"]:
                    ambiguous.add(key)
                tightest = max if p["direction"] == "LONG" else min
                loc_map[key]["stop"] = tightest(loc_map[key]["stop"], float(p["current_stop_price"]))
                prev_q = loc_map[key]["base_qty"]
                add_q = float(p["quantity"])
                tot_q = prev_q + add_q
                loc_map[key]["avg_price"] = (loc_map[key]["avg_price"] * prev_q + float(p["avg_entry_price"]) * add_q) / max(tot_q, 1e-9)
                loc_map[key]["base_qty"] = tot_q

        # P1-9: Fetch active protective algo stop-loss orders; timeout/failure MUST NEVER pass as MATCHED!
        algo_by_inst: dict[str, list[dict[str, Any]]] | None = None
        algo_check_error: str | None = None
        algos = []
        if ex_map or manual_live:
            try:
                # Use a single complete snapshot for coverage and orphan checks.
                algos = (
                    self.adapter.all_pending_algos()
                    if manual_live
                    else self.adapter.get_pending_algo_orders()
                )
                if isinstance(algos, list):
                    algo_by_inst = {}
                    for a in algos:
                        iid = str(a.get("instId", "")).upper()
                        # STRICT SL VALIDATION: require valid numeric slTriggerPx > 0 (TP-only algoId is NOT a stop-loss!)
                        raw_sl = a.get("slTriggerPx")
                        try:
                            sl_px = float(raw_sl) if raw_sl not in (None, "") else 0.0
                        except (TypeError, ValueError):
                            sl_px = 0.0
                        if iid and sl_px > 0:
                            algo_by_inst.setdefault(iid, []).append(a)
                else:
                    algo_check_error = "未返回有效条件单列表"
            except Exception as algo_exc:
                algo_by_inst = None
                algo_check_error = "实盘条件单查询失败" if manual_live else str(algo_exc)

        all_keys = sorted(set(ex_map.keys()) | set(loc_map.keys()))
        matched = 0

        for k in all_keys:
            in_ex = ex_map.get(k)
            in_loc = loc_map.get(k)
            if in_ex and not in_loc:
                discrepancies.append(
                    {
                        "symbol": k,
                        "type": "MISSING_IN_LOCAL",
                        "local": None,
                        "exchange": in_ex,
                        "detail": f"OKX 持有 {in_ex['direction']} {in_ex['base_qty']} ({in_ex['inst_id']})，但本地账本无记录",
                    }
                )
            elif in_loc and not in_ex:
                discrepancies.append(
                    {
                        "symbol": k,
                        "type": "MISSING_IN_EXCHANGE",
                        "local": in_loc,
                        "exchange": None,
                        "detail": f"本地账本记录持仓 {in_loc['direction']} {in_loc['base_qty']}，但 OKX 已无该持仓（可能已止损/手动平仓）",
                    }
                )
            elif in_ex and in_loc:
                qty_diff_pct = abs(in_ex["base_qty"] - in_loc["base_qty"]) / max(in_ex["base_qty"], in_loc["base_qty"], 1e-9)
                px_diff_pct = (
                    abs(in_ex["avg_price"] - in_loc["avg_price"]) / max(in_ex["avg_price"], in_loc["avg_price"], 1e-9)
                    if in_ex["avg_price"] > 0 and in_loc["avg_price"] > 0
                    else 0.0
                )
                has_issue = False
                if manual_live:
                    unsafe = unsafe_position(in_ex, in_loc["stop"])
                    entry = self.ledger.linked_entry(in_loc["position_id"])
                    if not entry or not in_ex["ct_val"] or in_ex["ct_val"] != entry["ct_val"]:
                        unsafe = "实盘合约面值与开仓记录不符，请核实持仓数量"
                    elif not owned_live_position(self.ledger, self.adapter, entry, in_ex):
                        unsafe = unsafe or "实盘持仓与原始开仓成交的交易所编号或时间不符"
                    if unsafe or in_loc["inst_id"] != in_ex["inst_id"]:
                        has_issue = True
                        discrepancies.append(
                            {
                                "symbol": k,
                                "type": "LIVE_POSITION_UNSAFE",
                                "local": in_loc,
                                "exchange": in_ex,
                                "detail": unsafe or "实盘合约与账本不一致",
                            }
                        )
                if (
                    k in ambiguous
                    or in_ex["direction"] != in_loc["direction"]
                    or qty_diff_pct > (1e-10 if manual_live else 1e-6)
                ):
                    has_issue = True
                    discrepancies.append(
                        {
                            "symbol": k,
                            "type": "QTY_OR_DIR_MISMATCH",
                            "local": in_loc,
                            "exchange": in_ex,
                            "detail": f"持仓不一致：本地 {in_loc['direction']} {in_loc['base_qty']} vs OKX {in_ex['direction']} {in_ex['base_qty']}",
                        }
                    )
                elif px_diff_pct > (1e-6 if manual_live else 0.03):
                    has_issue = True
                    discrepancies.append(
                        {
                            "symbol": k,
                            "type": "AVG_PRICE_DRIFT",
                            "local": in_loc,
                            "exchange": in_ex,
                            "detail": f"成交均价漂移 {px_diff_pct*100:.1f}%：本地 {in_loc['avg_price']:.2f} vs OKX {in_ex['avg_price']:.2f}",
                        }
                    )
                if algo_check_error is not None:
                    has_issue = True
                    discrepancies.append(
                        {
                            "symbol": k,
                            "type": "STOP_LOSS_CHECK_UNAVAILABLE",
                            "local": in_loc,
                            "exchange": in_ex,
                            "detail": f"无法确认 {in_ex['inst_id']} 交易所保护止损单（查询失败: {algo_check_error}），禁止视为安全！",
                        }
                    )
                else:
                    orders = (algo_by_inst or {}).get(in_ex["inst_id"].upper(), [])
                    if manual_live:
                        linked = len(orders) == 1 and is_linked_stop(
                            orders[0], (entry or {}).get("cl_ord_id"), in_loc["stop"]
                        )
                        audited = verify_post_fill_protection(
                            position=in_ex,
                            orders=orders if linked else [],
                            planned_stop=in_loc["stop"],
                            checked_at_utc=now_iso,
                        )
                        covered = audited.covered_contracts
                        if audited.state != ProtectionState.PROTECTED_OK and covered >= positive(
                            in_ex["contracts"]
                        ):
                            has_issue = True
                            discrepancies.append(
                                {
                                    "symbol": k,
                                    "type": "EXCESS_STOP_COVERAGE",
                                    "local": in_loc,
                                    "exchange": in_ex,
                                    "detail": audited.detail,
                                }
                            )
                    else:
                        covered = protected_contracts(in_ex, orders, in_loc["stop"])
                    required = positive(in_ex["contracts"])
                    in_ex["protected_contracts"] = float(covered)
                    if not required or covered < required:
                        has_issue = True
                        discrepancies.append({
                            "symbol": k, "type": "INSUFFICIENT_STOP_COVERAGE" if orders else "MISSING_STOP_LOSS",
                            "local": in_loc, "exchange": in_ex,
                            "detail": f"有效止损覆盖 {covered} / {required} 张，核对方向、止损价及剩余数量",
                        })
                if not has_issue:
                    matched += 1

        if manual_live:
            if algo_check_error and not any(
                d["type"] == "STOP_LOSS_CHECK_UNAVAILABLE" for d in discrepancies
            ):
                discrepancies.append(
                    {
                        "symbol": "OKX",
                        "type": "STOP_LOSS_CHECK_UNAVAILABLE",
                        "detail": "实盘条件单无法完整核对",
                    }
                )
            elif not algo_check_error:
                # Count every row, including conditional orders that cannot protect us.
                by_inst = {p["inst_id"]: (k, p) for k, p in ex_map.items()}
                seen_algos = set()
                for algo in algos:
                    symbol, pos = by_inst.get(algo.get("instId"), ("OKX", None))
                    if (
                        not pos
                        or not is_market_stop(algo)
                        or not algo.get("algoId")
                        or algo["algoId"] in seen_algos
                        or algo.get("posSide") != pos.get("pos_side")
                        or algo.get("tdMode") != "isolated"
                        or algo.get("state") != "live"
                        or algo.get("ordType") not in {"conditional", "oco"}
                        or (pos["pos_side"] == "net" and str(algo.get("reduceOnly")).lower() != "true")
                        or not positive(algo.get("slTriggerPx"))
                        or algo.get("side") != ("sell" if pos["direction"] == "LONG" else "buy")
                    ):
                        discrepancies.append(
                            {
                                "symbol": symbol,
                                "type": "UNTRACKED_ALGO",
                                "detail": "存在未核验的保护单或其他条件委托",
                            }
                        )
                        break
                    seen_algos.add(algo["algoId"])

        for pending in self.ledger.list_pending_oms_orders():
            if (
                before_dispatch is not None
                and pending["cl_ord_id"] == before_dispatch
                and pending["state"] == "CREATED"
            ):
                continue
            discrepancies.append({"symbol": pending["symbol"], "type": "PENDING_ORDER", "local": None,
                                  "exchange": None, "detail": f"委托 {pending['cl_ord_id']} 尚未确认终态"})
        paused = False
        if discrepancies and not manual_live:
            # Constitutional safety rule: freeze auto-trading on mismatch until reconciled!
            self.ledger.save_okx_auto_config({"enabled": False})
            paused = True
            dispatcher = NotificationDispatcher(self.ledger.get_webhook_config())
            msg_lines = "\n".join(f"- **{d['symbol']}**: {d['detail']}" for d in discrepancies)
            delivered = (
                dispatcher.dispatch(
                    title=f"对账差异红牌告警（发现 {len(discrepancies)} 处不一致）",
                    markdown_body=f"{msg_lines}\n\n- **系统动作**: 已自动暂停模拟盘自动交易，请人工核对本地账本与 OKX 持仓！",
                    level="CRITICAL",
                )
                if push_wechat
                else []
            )
            self.ledger.record_alert(
                market="BTC",
                symbol="RECONCILE",
                alert_type="RECONCILE_MISMATCH",
                severity="CRITICAL",
                title=f"本地 vs OKX 对账异常（{len(discrepancies)} 处差异）",
                message=msg_lines,
                detail={"discrepancies": discrepancies},
                delivered_channels=delivered,
            )

        if not discrepancies:
            status = "MATCHED"
        elif algo_check_error is not None and all(d["type"] == "STOP_LOSS_CHECK_UNAVAILABLE" for d in discrepancies):
            status = "UNKNOWN"
        else:
            status = "MISMATCH"
        report = {
            "checked_at": now_iso,
            "status": status,
            "simulated": self.adapter.creds.simulated,
            "matched_count": matched,
            "settled": closures,
            "coverage": [
                {
                    "inst_id": x["inst_id"],
                    "direction": x["direction"],
                    "contracts": x["contracts"],
                    "ct_val": x["ct_val"],
                    "position_id": (loc_map.get(k) or {}).get("position_id"),
                    "protected": x.get("protected_contracts"),
                    "mark_price": x.get("mark_price"),
                    "liquidation_price": x.get("liquidation_price"),
                    "leverage": x.get("leverage"),
                    "verified": k not in ambiguous
                    and not any(d["symbol"] == k and d["type"] != "PENDING_ORDER" for d in discrepancies)
                    and x.get("protected_contracts", 0) >= x["contracts"] > 0,
                }
                for k, x in ex_map.items()
            ],
            "local_open_count": len(loc_map),
            "exchange_open_count": len(ex_map),
            "discrepancies": discrepancies,
            "auto_trading_paused": paused,
            "summary": (
                f"对账完全一致（共同核对 {matched} 个在途持仓）"
                if not discrepancies
                else f"发现 {len(discrepancies)} 处持仓差异，已自动暂停自动交易等待核对"
            ),
        }
        if not manual_live:
            self.ledger.save_reconcile_report(report)
        return report
