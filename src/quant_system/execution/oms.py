"""Lightweight Order Management System (OMS) with idempotent clOrdId, fill reconciliation, and local/OKX Reconciler."""

from __future__ import annotations

import hashlib
import logging
import time
from datetime import datetime, timezone
from typing import Any

from quant_system.core.asset_master import AssetMasterRegistry
from quant_system.core.config import AppConfig
from quant_system.core.models import ConvictionTier, Direction, Market
from quant_system.execution.okx_adapter import OKXExecutionAdapter, OrderRejected
from quant_system.execution.settlement import recover_closures
from quant_system.execution.protection import positive, protected_contracts
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import NotificationDispatcher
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
    ) -> dict[str, Any]:
        # 1. Idempotency check if deterministic nonce supplied
        nonce = idempotency_nonce or datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        cl_ord_id = make_idempotent_cl_ord_id("QSO", inst_id, direction.value, nonce)
        existing = self.ledger.get_oms_order(cl_ord_id)
        if existing:
            if existing["state"] not in {"REJECTED", "CANCELED"}:
                return {"status": "IDEMPOTENT_REPLAY", "order": existing, "message": f"幂等拦截：订单 {cl_ord_id} 已提交"}
            # Previous attempt was REJECTED/CANCELED -> issue a brand-new clOrdId so retry never collides in SQLite or OKX
            retry_nonce = f"{nonce}:retry:{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}"
            cl_ord_id = make_idempotent_cl_ord_id("QSO", inst_id, direction.value, retry_nonce)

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
        )
        if not gate_res.passed:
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

        # 4. Submit to OKX with clOrdId & exchange-side stop-loss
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
        except Exception as exc:
            err_str = str(exc)
            fail_state = "REJECTED" if isinstance(exc, OrderRejected) else "UNKNOWN_NEED_CHECK"
            self.ledger.update_oms_order(cl_ord_id, state=fail_state, error_msg=err_str[:500])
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
            logger.warning("Order detail poll failed for %s -> PENDING_RECONCILIATION: %s", cl_ord_id, poll_exc)
            final_state = "PENDING_RECONCILIATION"

        # P0-4: NEVER treat unconfirmed SUBMITTED/timeout as filled; ALWAYS preserve confirmed partial fills even on cancel!
        has_confirmed_fill = filled_sz > 0 and fill_px > 0 and final_state in {"FILLED", "PARTIALLY_FILLED", "PARTIALLY_FILLED_CANCELED"}
        if final_state in {"FILLED", "PARTIALLY_FILLED", "PARTIALLY_FILLED_CANCELED"} and not has_confirmed_fill:
            final_state = "PENDING_RECONCILIATION"

        if mirror_to_ledger:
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

        return {
            "status": final_state,
            "order_id": ack.order_id,
            "cl_ord_id": cl_ord_id,
            "inst_id": inst_id,
            "simulated": self.adapter.creds.simulated,
            "avg_fill_price": fill_px,
            "filled_sz": filled_sz,
            "fee_paid": fee_paid,
            "actual_risk_usd": actual_risk_usd,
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

    def recover_pending_entries(self) -> None:
        """Re-query cumulative quantities. Never resubmit, guess an exit or replay a pyramid fill."""
        for order in self.ledger.list_pending_oms_orders():
            if not order["mirror_entry"] or bool(order["simulated"]) != self.adapter.creds.simulated:
                continue
            if order["state"] == "CREATED":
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
                self.ledger.settle_entry(order["cl_ord_id"], target, size, float(detail["avg_px"]), float(detail["fee"]))
            except Exception as exc:
                logger.warning("保留委托冻结，成交回报暂不可用 %s: %s", order["cl_ord_id"], exc)

    def reconcile(self, push_wechat: bool = True) -> dict[str, Any]:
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

        self.recover_pending_entries()
        try:
            okx_positions = self.adapter.get_open_positions()
            if not isinstance(okx_positions, list):
                raise ValueError("持仓查询未返回列表")
        except Exception as exc:
            self.ledger.save_okx_auto_config({"enabled": False})
            report = {"checked_at": now_iso, "status": "UNKNOWN", "matched_count": 0,
                      "simulated": self.adapter.creds.simulated, "discrepancies": [],
                      "auto_trading_paused": True, "summary": f"持仓核验失败，暂停交易：{exc}"}
            self.ledger.save_reconcile_report(report)
            return report
        local_positions = [
            p
            for p in self.ledger.list_positions(status="OPEN")
            if p["market"] in {"BTC", "US_STOCK"}
        ]

        closures=recover_closures(self.ledger,self.adapter,local_positions,okx_positions)
        if closures:
            closed={r["position_id"] for r in closures}
            local_positions=[p for p in local_positions if p["position_id"] not in closed]

        # Build comparable maps keyed by canonical symbol (BTC/USDT, NVDA, SPY, ...)
        ex_map: dict[str, dict[str, Any]] = {}
        ambiguous = set()
        for p in okx_positions:
            inst_id = p["inst_id"]
            spec = self.assets.get_by_okx_inst_id(inst_id)
            sym = spec.data_symbol if spec else inst_id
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
                "base_qty": round(float(p["quantity"]) * ct_val, 6),
                "contracts": float(p["quantity"]),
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
                }
            else:
                if loc_map[key]["direction"] != p["direction"]:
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
        if ex_map:
            try:
                algos = self.adapter.get_pending_algo_orders()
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
                algo_check_error = str(algo_exc)

        all_keys = sorted(set(ex_map.keys()) | set(loc_map.keys()))
        discrepancies: list[dict[str, Any]] = []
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
                if k in ambiguous or in_ex["direction"] != in_loc["direction"] or qty_diff_pct > 1e-6:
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
                elif px_diff_pct > 0.03:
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

        for pending in self.ledger.list_pending_oms_orders():
            discrepancies.append({"symbol": pending["symbol"], "type": "PENDING_ORDER", "local": None,
                                  "exchange": None, "detail": f"委托 {pending['cl_ord_id']} 尚未确认终态"})
        paused = False
        if discrepancies:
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
            "coverage": [{"inst_id": x["inst_id"], "direction": x["direction"], "contracts": x["contracts"],
                          "protected": x.get("protected_contracts"), "verified": k not in ambiguous
                          and x.get("protected_contracts", 0) >= x["contracts"] > 0}
                         for k, x in ex_map.items()],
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
        self.ledger.save_reconcile_report(report)
        return report
