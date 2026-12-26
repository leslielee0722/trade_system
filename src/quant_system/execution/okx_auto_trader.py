"""OKX Demo (Simulated Trading) Automated Trading Engine — YC_Trading v2.1.

STRICT CONSTITUTIONAL SAFETY LOCKS:
1. GLOBAL KILL SWITCH & DRAWDOWN RISK_HALT: Halts new entries & flattens Demo positions if drawdown >= halt threshold.
2. LIVE-MODE HARD LOCK: Refuses to auto-execute unless `creds.simulated is True` (`x-simulated-trading: 1`).
3. MANDATORY EXCHANGE STOP-LOSS: Every entry attaches exchange stop-loss (`attachAlgoOrds`) and syncs SL on pyramid add-ons.
4. TONY 4:2:1 POSITIVE PYRAMID ROLLING + TIERED DRAWDOWN THROTTLE + 0.5 ATR GAP GUARD.
"""

from __future__ import annotations

import logging
import math
import uuid
from datetime import datetime, timezone
from typing import Any

import pandas as pd

from quant_system.core.asset_master import classify_okx_inst_market
from quant_system.core.config import AppConfig
from quant_system.core.models import ConvictionTier, Direction, DirectionState, Market, Timeframe, is_okx_swap_market
from quant_system.data.funding_archiver import compute_position_accrued_funding
from quant_system.data.store import DataWarehouse
from quant_system.execution.okx_adapter import OKXExecutionAdapter, resolve_okx_inst_id
from quant_system.execution.oms import OrderManagementSystem, PositionReconciler
from quant_system.live.discipline import closes
from quant_system.risk.exchange import account_drawdown, check_account
from quant_system.data.contract_catalog import executable_signal
from quant_system.live.market_clock import CalendarCoverageError, is_session_open, latest_bar
from quant_system.risk.allocator import excessive_gap, strategy_leverage_cap
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import NotificationDispatcher
from quant_system.live.scanner import LiveSignalScanner
from quant_system.regime.ma60_filter import align_daily_direction_to_execution, compute_daily_direction_series
from quant_system.strategies.decision_kernel import decide_open_position_action
from quant_system.strategies.framework_modules import (
    detect_framework_signals_at_bar,
    detect_tony_pyramid_signal,
    prepare_execution_indicators,
)

logger = logging.getLogger(__name__)


class OKXDemoAutoTrader:
    """Runs YC_Trading v2.1 automated execution & Tony 4:2:1 rolling lifecycle strictly on OKX Demo Trading."""

    def __init__(
        self,
        config: AppConfig,
        warehouse: DataWarehouse,
        ledger: PortfolioLedger,
        scanner: LiveSignalScanner,
        adapter: OKXExecutionAdapter,
    ) -> None:
        self.config = config
        self.fw = config.framework
        self.warehouse = warehouse
        self.ledger = ledger
        self.scanner = scanner
        self.adapter = adapter
        self.oms = OrderManagementSystem(config, ledger, adapter)

    def emergency_flatten_all(self, reason: str, push_webhooks: bool = True) -> dict[str, Any]:
        """P0-3: Independent emergency flatten handler (NEVER skipped by Kill Switch early return!).

        Order of operations:
        1. Freeze new orders immediately (`EMERGENCY_FLATTEN` mode + disable auto-trading)
        2. Cancel risk-increasing orders while keeping protection until flat
        3. Close all open OKX Demo positions
        4. Run PositionReconciler to verify flat state
        5. Transition Kill Switch to frozen `BLOCK_NEW_ORDERS` awaiting manual unlock
        """
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.ledger.set_kill_switch(True, reason, mode="EMERGENCY_FLATTEN")
        self.ledger.save_okx_auto_config({"enabled": False})

        if not self.adapter.creds.simulated or not self.adapter.creds.is_configured:
            return {
                "executed_at": now_str,
                "status": "EMERGENCY_FLATTEN_SKIPPED",
                "orders_sent": 0,
                "message": "未连接 OKX 模拟盘密钥，已锁定本地急停开关。",
                "actions": [],
            }

        actions: list[dict[str, Any]] = []
        orders_sent = 0
        close_failures = 0
        cancel_failed = False
        try:
            cancel_res = self.adapter.cancel_all_pending_orders(preserve_protection=True)
            actions.append({"action": "CANCEL_ALL_PENDING", "detail": cancel_res, "status": "EXECUTED"})
        except Exception as exc:
            cancel_failed = True
            logger.error("Emergency cancel pending orders failed: %s", exc)
            actions.append({"action": "CANCEL_ALL_PENDING", "error": str(exc), "status": "FAILED"})

        try:
            open_pos = self.adapter.get_open_positions()
            if not isinstance(open_pos, list):
                raise ValueError("未取得有效持仓列表")
        except Exception as exc:
            logger.error("Emergency flatten failed to fetch positions: %s", exc)
            actions.append({"action": "QUERY_POSITIONS", "status": "FAILED", "error": str(exc)})
            report = {
                "executed_at": now_str,
                "remaining_positions_count": None,
                "status": "FLATTEN_FAILED",
                "orders_sent": orders_sent,
                "reconcile_status": "UNKNOWN",
                "message": f"紧急强平拉取 OKX 持仓失败: {exc}",
                "actions": actions,
            }

            self.ledger.save_flatten_report(report)
            return report

        for pos in open_pos:
            inst_id = pos["inst_id"]
            try:
                self.adapter.close_okx_position(inst_id, mgn_mode=pos.get("mgn_mode", "cross"), pos_side=pos.get("pos_side"))
                orders_sent += 1
                actions.append({"action": "EMERGENCY_FLATTEN", "inst_id": inst_id, "reason": reason, "status": "EXECUTED"})
            except Exception as exc:
                close_failures += 1
                logger.error("Emergency close failed for %s: %s", inst_id, exc)
                actions.append({"action": "EMERGENCY_FLATTEN", "inst_id": inst_id, "error": str(exc), "status": "FAILED"})

        # Re-query exchange to CONFIRM positions are genuinely zero before marking FLATTEN_CONFIRMED!
        remaining_positions: list[dict[str, Any]] = []
        requery_failed = False
        try:
            remaining_positions = self.adapter.get_open_positions()
            if not isinstance(remaining_positions, list):
                raise ValueError("持仓复查无效")
            if not remaining_positions:
                cleanup = self.adapter.cancel_all_pending_orders()
                actions.append({"action": "CANCEL_REMAINING", "detail": cleanup, "status": "SUBMITTED"})
                regular = self.adapter.get_pending_orders()
                algos = self.adapter.all_pending_algos()
                if not isinstance(regular, list) or not isinstance(algos, list) or regular or algos:
                    raise RuntimeError("交易所仍有挂单或查询结果不完整")
                remaining_positions = self.adapter.get_open_positions()
                if not isinstance(remaining_positions, list):
                    raise ValueError("撤单后持仓复查无效")
        except Exception as exc:
            requery_failed = True
            actions.append({"action": "VERIFY_FLAT", "status": "FAILED", "error": str(exc)})
            logger.error("Post-flatten re-query failed: %s", exc)

        rec = {}
        rec_status = "SKIPPED"
        try:
            rec = PositionReconciler(self.config, self.ledger, self.adapter).reconcile(push_wechat=False)
            rec_status = rec.get("status", "UNKNOWN")
        except Exception as exc:
            rec_status = "UNKNOWN"
            logger.warning("Post-flatten reconcile failed: %s", exc)

        flatten_confirmed = (
            not cancel_failed and close_failures == 0 and not requery_failed and not remaining_positions
            and rec_status == "MATCHED" and rec.get("exchange_open_count") == 0
            and not self.ledger.list_pending_oms_orders()
        )
        dispatcher = NotificationDispatcher(self.ledger.get_webhook_config())

        if not flatten_confirmed:
            # Keep Kill Switch in EMERGENCY_FLATTEN mode so operators & retries know risk is NOT cleared!
            remaining_count = None if requery_failed else len(remaining_positions)
            remaining_text = "未核实" if remaining_count is None else f"{remaining_count} 笔"
            reasons = ["全平未确认"]
            if cancel_failed:
                reasons.append("撤单未确认")
            if requery_failed:
                reasons.append("挂单或持仓复查失败")
            if close_failures:
                reasons.append(f"平仓失败 {close_failures} 笔")
            reasons.extend([f"剩余持仓 {remaining_text}", f"对账 {rec_status}", "保持冻结"])
            fail_msg = "，".join(reasons)
            self.ledger.set_kill_switch(True, fail_msg, mode="EMERGENCY_FLATTEN")
            self._record_and_notify(
                dispatcher,
                push_webhooks,
                f"EMERGENCY_FLATTEN_FAIL:{datetime.now(timezone.utc).strftime('%Y-%m-%d-%H')}",
                "GLOBAL",
                "PORTFOLIO",
                "OKX_AUTO_EMERGENCY_FLATTEN_FAILED",
                "CRITICAL",
                "🔴 严重告警：紧急强平未完全清零 (FLATTEN_FAILED)",
                f"- **触发原因**: {reason}\n- **失败详情**: {fail_msg}",
                {"orders_sent": orders_sent, "close_failures": close_failures, "remaining_count": remaining_count, "reconcile_status": rec_status, "actions": actions},
            )
            report = {
                "executed_at": now_str,
                "status": "FLATTEN_FAILED",
                "orders_sent": orders_sent,
                "close_failures": close_failures,
                "remaining_positions_count": remaining_count,
                "remaining_positions": remaining_positions,
                "reconcile_status": rec_status,
                "message": fail_msg,
                "actions": actions,
            }
            self.ledger.save_flatten_report(report)
            return report

        self.ledger.set_kill_switch(True, f"{reason}（已完成紧急撤单强平，对账={rec_status}，等待人工解锁）", mode="BLOCK_NEW_ORDERS")
        self._record_and_notify(
            dispatcher,
            push_webhooks,
            f"EMERGENCY_FLATTEN:{datetime.now(timezone.utc).strftime('%Y-%m-%d-%H')}",
            "GLOBAL",
            "PORTFOLIO",
            "OKX_AUTO_EMERGENCY_FLATTEN",
            "CRITICAL",
            "🔴 已确认完成紧急强平 (FLATTEN_CONFIRMED)",
            f"- **触发原因**: {reason}\n- **已强平仓位数**: `{orders_sent}` | **交易所残留仓位**: `0` | **对账状态**: `{rec_status}`\n- **当前状态**: 已冻结一切新发单 (`BLOCK_NEW_ORDERS`)，等待人工复核解锁。",
            {"orders_sent": orders_sent, "reconcile_status": rec_status, "actions": actions},
        )
        report = {
            "executed_at": now_str,
            "status": "FLATTEN_CONFIRMED",
            "orders_sent": orders_sent,
            "remaining_positions_count": 0,
            "remaining_positions": [],
            "reconcile_status": rec_status,
            "message": f"已确认完成紧急撤单与强平（平仓 {orders_sent} 笔，交易所清零，对账 {rec_status}），系统已冻结等待人工解锁。",
            "actions": actions,
        }
        self.ledger.save_flatten_report(report)
        return report

    def emergency_flatten_market(
        self,
        market: Market,
        reason: str = "触发单市场子账户熔断",
        push_webhooks: bool = True,
    ) -> dict[str, Any]:
        """F30 / F31: Flatten ONLY positions and pending orders belonging to `market` without touching sibling markets."""
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not self.adapter.creds.simulated or not self.adapter.creds.is_configured:
            return {
                "executed_at": now_str,
                "market": market.value,
                "status": "SKIPPED_NOT_SIMULATED_OR_UNCONFIGURED",
                "orders_sent": 0,
                "actions": [],
            }
        actions: list[dict[str, Any]] = []
        orders_sent = 0
        close_failures = 0
        cancel_failed = False

        def _belongs_to_market(inst_id: str) -> bool:
            _, mk = self._reverse_map_symbol(inst_id)
            return mk == market

        try:
            open_pos = [p for p in (self.adapter.get_open_positions() or []) if _belongs_to_market(str(p.get("inst_id", "")))]
        except Exception as exc:
            report = {
                "executed_at": now_str,
                "market": market.value,
                "status": "FLATTEN_FAILED",
                "orders_sent": 0,
                "message": f"{market.value} 单市场强平查询持仓失败: {exc}",
                "actions": [{"action": "QUERY_POSITIONS", "status": "FAILED", "error": str(exc)}],
            }
            self.ledger.set_market_halt(market, True, report["message"], mode="EMERGENCY_FLATTEN_MARKET")
            return report

        try:
            reg_orders = [r for r in (self.adapter.get_pending_orders() or []) if _belongs_to_market(str(r.get("instId", "")))]
            algo_orders = [r for r in (self.adapter.all_pending_algos() or []) if _belongs_to_market(str(r.get("instId", "")))]
            for inst_c in sorted({str(r["instId"]) for r in [*reg_orders, *algo_orders] if r.get("instId")}):
                c_res = self.adapter.cancel_all_pending_orders(inst_c)
                actions.append({"action": "MARKET_CANCEL_ORDERS", "inst_id": inst_c, "detail": c_res, "status": "SUBMITTED"})
        except Exception as exc:
            cancel_failed = True
            actions.append({"action": "MARKET_CANCEL_ORDERS", "status": "FAILED", "error": str(exc)})

        for pos in open_pos:
            inst_id = str(pos["inst_id"])
            try:
                self.adapter.close_okx_position(inst_id, mgn_mode=pos.get("mgn_mode", "cross"), pos_side=pos.get("pos_side"))
                orders_sent += 1
                actions.append({"action": "EMERGENCY_FLATTEN_MARKET", "market": market.value, "inst_id": inst_id, "status": "EXECUTED"})
            except Exception as exc:
                close_failures += 1
                actions.append({"action": "EMERGENCY_FLATTEN_MARKET", "market": market.value, "inst_id": inst_id, "status": "FAILED", "error": str(exc)})

        requery_failed = False
        remaining_mkt: list[dict[str, Any]] = []
        try:
            remaining_mkt = [p for p in (self.adapter.get_open_positions() or []) if _belongs_to_market(str(p.get("inst_id", "")))]
            reg_rem = [r for r in (self.adapter.get_pending_orders() or []) if _belongs_to_market(str(r.get("instId", "")))]
            algo_rem = [r for r in (self.adapter.all_pending_algos() or []) if _belongs_to_market(str(r.get("instId", "")))]
            if reg_rem or algo_rem:
                for inst_c in sorted({str(r["instId"]) for r in [*reg_rem, *algo_rem] if r.get("instId")}):
                    self.adapter.cancel_all_pending_orders(inst_c)
                reg_rem = [r for r in (self.adapter.get_pending_orders() or []) if _belongs_to_market(str(r.get("instId", "")))]
                algo_rem = [r for r in (self.adapter.all_pending_algos() or []) if _belongs_to_market(str(r.get("instId", "")))]
                if reg_rem or algo_rem:
                    raise RuntimeError(f"{market.value} 仍有未撤挂单")
        except Exception as exc:
            requery_failed = True
            actions.append({"action": "VERIFY_MARKET_FLAT", "status": "FAILED", "error": str(exc)})

        try:
            PositionReconciler(self.config, self.ledger, self.adapter).reconcile(push_wechat=False)
        except Exception:
            pass

        confirmed = (not cancel_failed and close_failures == 0 and not requery_failed and len(remaining_mkt) == 0)
        if not confirmed:
            msg = f"{market.value} 单市场强平未完全确认 (剩余 {len(remaining_mkt)} 笔，平仓失败 {close_failures})，保持 EMERGENCY_FLATTEN_MARKET"
            self.ledger.set_market_halt(market, True, msg, mode="EMERGENCY_FLATTEN_MARKET")
            return {
                "executed_at": now_str,
                "market": market.value,
                "status": "FLATTEN_FAILED",
                "orders_sent": orders_sent,
                "remaining_positions_count": len(remaining_mkt),
                "message": msg,
                "actions": actions,
            }

        msg_ok = f"{reason}（已完成 {market.value} 单市场撤单与强平，其余健康市场不受影响，等待人工解锁）"
        self.ledger.set_market_halt(market, True, msg_ok, mode="BLOCK_MARKET_NEW_ORDERS")
        return {
            "executed_at": now_str,
            "market": market.value,
            "status": "FLATTEN_CONFIRMED",
            "orders_sent": orders_sent,
            "remaining_positions_count": 0,
            "message": msg_ok,
            "actions": actions,
        }

    def process_emergency_reductions(self, *, push_webhooks: bool = True) -> dict[str, Any] | None:
        """F31: Unified emergency risk-reduction entrypoint.

        ALWAYS runs BEFORE and INDEPENDENTLY OF `SAFE_MODE_VERSION_MISMATCH` and `ops.scan` lease locks!
        """
        ks = self.ledger.get_kill_switch()
        if ks.get("active") and ks.get("mode") == "EMERGENCY_FLATTEN":
            return self.emergency_flatten_all(ks.get("reason") or "回撤强平触发", push_webhooks=push_webhooks)

        market_reports: list[dict[str, Any]] = []
        for m_str, mh in self.ledger.get_market_halts().items():
            if mh.get("active") and mh.get("mode") == "EMERGENCY_FLATTEN_MARKET" and is_okx_swap_market(m_str):
                rep = self.emergency_flatten_market(
                    Market(m_str),
                    mh.get("reason") or f"{m_str} 单市场回撤熔断",
                    push_webhooks=push_webhooks,
                )
                market_reports.append(rep)
        if market_reports:
            all_ok = all(r.get("status") == "FLATTEN_CONFIRMED" for r in market_reports)
            return {
                "executed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "status": "MARKET_FLATTEN_CONFIRMED" if all_ok else "MARKET_FLATTEN_FAILED",
                "orders_sent": sum(int(r.get("orders_sent") or 0) for r in market_reports),
                "market_reports": market_reports,
                "message": "; ".join(str(r.get("message") or "") for r in market_reports),
                "actions": [a for r in market_reports for a in (r.get("actions") or [])],
            }
        return None

    def run_cycle(
        self,
        scan_result: dict[str, Any] | None = None,
        push_webhooks: bool = True,
    ) -> dict[str, Any]:
        if scan_result and scan_result.get("recovery_only"):
            return {"status": "BLOCKED_RECOVERY", "orders_sent": 0, "actions": []}
        result = self._run_cycle(scan_result, push_webhooks)
        if self.adapter.creds.simulated and self.config.system.environment == "paper":
            for action in result.get("actions", []):
                detail = {k: action[k] for k in (
                    "order_id", "cl_ord_id", "avg_fill_price", "direction", "size",
                    "qty", "leverage", "stop_price", "signal_date", "strategy", "market"
                ) if k in action}
                if action.get("symbol") and action.get("signal_date"):
                    detail["signal_symbol"] = action["symbol"]
                self.ledger.paper_record(
                    uuid.uuid4().hex, "OKX", action.get("inst_id") or action.get("symbol") or "-",
                    action.get("action") or "CHECK", action.get("status") or ("skipped" if action.get("action", "").startswith(("SKIP","PAUSE")) else result["status"]),
                    str(action.get("reason") or "")[:180], detail,
                )
        return result

    def _run_cycle(self, scan_result, push_webhooks):
        auto_cfg = self.ledger.get_okx_auto_config()
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        # HARD LOCK 0 (F31 FIXED): Emergency risk reduction MUST run BEFORE Safe Mode & Kill Switch early returns!
        emerg_res = self.process_emergency_reductions(push_webhooks=push_webhooks)
        if emerg_res is not None and emerg_res.get("status") in {"FLATTEN_CONFIRMED", "FLATTEN_FAILED", "MARKET_FLATTEN_FAILED"}:
            return emerg_res

        # HARD LOCK 0.5: P0-1 Safe Mode Version Drift Guard (blocks all risk-increasing cycles after emergency reduction!)
        sm = self.ledger.get_safe_mode()
        if sm.get("safe_mode"):
            return {
                "executed_at": now_str,
                "status": "SAFE_MODE_VERSION_MISMATCH",
                "message": sm.get("reason") or "版本漂移安全模式已激活，请先对账并确认版本迁移。",
                "actions": [],
                "orders_sent": 0,
            }

        # HARD LOCK 0.8: Global Kill Switch (BLOCK_NEW_ORDERS)
        ks = self.ledger.get_kill_switch()
        if ks.get("active"):
            return {
                "executed_at": now_str,
                "status": "BLOCKED_KILL_SWITCH",
                "message": f"全局急停开关 (Kill Switch / {ks.get('mode', 'BLOCK_NEW_ORDERS')}) 已开启：{ks.get('reason') or '禁止自动交易'}",
                "actions": [],
                "orders_sent": 0,
            }

        # HARD LOCK 1: Simulated-Only Hard Lock + P0-8 Environment Guardrail
        if not self.adapter.creds.simulated:
            msg = "硬风控拦截：自动交易引擎仅允许在 OKX 虚拟盘 (simulated=true) 运行，严禁实盘无人值守自动下单！"
            return {
                "executed_at": now_str,
                "status": "BLOCKED_LIVE_MODE",
                "message": msg,
                "actions": [],
                "orders_sent": 0,
            }

        try:
            self.config.assert_exchange_allowed(simulated=self.adapter.creds.simulated)
        except ValueError as env_exc:
            return {
                "executed_at": now_str,
                "status": "BLOCKED_ENVIRONMENT",
                "message": str(env_exc),
                "actions": [],
                "orders_sent": 0,
            }

        if not self.adapter.creds.is_configured:
            return {
                "executed_at": now_str,
                "status": "NOT_CONFIGURED",
                "message": "OKX 虚拟盘 API 密钥尚未配置，请先在「OKX 对接」填写虚拟盘密钥。",
                "actions": [],
                "orders_sent": 0,
            }

        # T31: Recover any UNKNOWN_FROZEN / TIMEOUT_QUERY_FIRST intents by original clOrdId BEFORE any new order
        self.oms.recover_frozen_intents()
        env_id, acct_id = self.oms._account_env_id()

        scan = scan_result or self.scanner.scan_all(refresh=False, push_webhooks=False)
        dispatcher = NotificationDispatcher(self.ledger.get_webhook_config())
        p_risk = scan.get("portfolio_risk", {})

        max_positions = int(auto_cfg.get("max_positions", 4))
        max_daily_orders = int(auto_cfg.get("max_daily_orders", 4))
        max_leverage = min(15.0, max(1.0, float(auto_cfg.get("max_leverage", 3.0))))
        default_risk_cap = max([self.fw.initial_risk_pct, *self.fw.market_initial_risk_pct.values()])
        initial_risk_pct = min(0.030, max(0.001, float(auto_cfg.get("risk_per_trade_pct", default_risk_cap))))
        auto_pyramiding = bool(auto_cfg.get("auto_pyramiding", self.fw.enable_pyramiding))
        allowed_markets = set(auto_cfg.get("allowed_markets", ["BTC", "US_STOCK", "COMMODITY"]))
        # Live safety rail: operator ceiling stays clamped to <= 3.0% per trade in simulated mode.
        operator_risk_ceiling = initial_risk_pct
        scan_mkt_eq: dict[str, float] = dict(scan.get("market_equity") or {})

        def _mkt_risk(mk: Market) -> float:
            """Per-market strategy risk (independent sub-account), never above the operator ceiling."""
            return min(operator_risk_ceiling, max(0.001, self.fw.initial_risk_pct_for(mk)))

        def _mkt_base_eq(mk: Market, okx_eq: float) -> float:
            """Independent sizing: allocate shared OKX equity proportionally across active OKX sub-accounts."""
            if not self.fw.per_market_independent_sizing:
                return okx_eq
            active_okx_inits = {
                m_i: float(mc_i.initial_capital)
                for m_i, mc_i in self.config.markets.items()
                if mc_i.enabled and is_okx_swap_market(m_i) and float(mc_i.initial_capital) > 0
            }
            tot_okx_init = sum(active_okx_inits.values())
            share_eq = (
                okx_eq * (active_okx_inits[mk] / tot_okx_init)
                if (mk in active_okx_inits and tot_okx_init > 0)
                else okx_eq
            )
            m_eq = float(scan_mkt_eq.get(mk.value) or 0.0)
            return min(share_eq, m_eq) if m_eq > 0 else share_eq

        def _mkt_comp(mk: Market) -> float:
            cap = self.fw.compounding_cap_for(mk)
            init = float(self.config.markets[mk].initial_capital) if mk in self.config.markets else 0.0
            m_eq = float(scan_mkt_eq.get(mk.value) or 0.0)
            return min(cap, max(1.0, m_eq / init)) if (cap > 1.0 and init > 0 and m_eq > 0) else 1.0

        try:
            bal = self.adapter.get_account_balance()
            okx_equity = max(0.0, float(bal.get("total_eq_usd", 0.0)))
            okx_avail_margin: float | None = None
            if "avail_eq_usd" in bal and bal["avail_eq_usd"] is not None:
                okx_avail_margin = max(0.0, float(bal["avail_eq_usd"]))
            elif "imr_usd" in bal and bal["imr_usd"] is not None:
                adj_eq = float(bal.get("adj_eq_usd") or okx_equity)
                okx_avail_margin = max(0.0, adj_eq - float(bal["imr_usd"]))
            okx_positions = self.adapter.get_open_positions()
            discover_targets = list(
                dict.fromkeys(
                    ["BTC/USDT"]
                    + (self.config.markets[Market.US_STOCK].universe.all_symbols if Market.US_STOCK in self.config.markets else [])
                    + (self.config.markets[Market.COMMODITY].universe.all_symbols if Market.COMMODITY in self.config.markets else [])
                )
            )
            inst_info = self.adapter.discover_instruments(discover_targets)
            available_inst_ids = {
                x["swap_inst_id"] for x in inst_info["mapped_watchlist"] if x.get("swap_inst_id")
            }
        except Exception as exc:
            return {
                "executed_at": now_str,
                "status": "EXCHANGE_ERROR",
                "message": f"无法连接 OKX 虚拟盘拉取账户状态: {exc}",
                "actions": [],
                "orders_sent": 0,
            }

        if okx_equity <= 0:
            return {
                "executed_at": now_str,
                "status": "ZERO_BALANCE",
                "okx_demo_equity_usd": 0.0,
                "message": "当前 OKX 虚拟盘账户权益为 0，跳过自动下单。",
                "actions": [],
                "orders_sent": 0,
            }

        open_inst_map = {p["inst_id"]: p for p in okx_positions}
        daily_sent = self.ledger.count_alerts_since(today_str, alert_prefix="OKX_AUTO_")
        actions: list[dict[str, Any]] = []
        orders_sent = 0

        # HARD LOCK 2 (F30): Separate account-level OKX drawdown halt vs per-market sub-account halts!
        halt_pct_str = f"{self.fw.effective_account_halt_pct() * 100:.0f}%"
        okx_acct_dd = account_drawdown(self.ledger, self.adapter.creds, okx_equity)
        if p_risk.get("risk_halt_triggered") or okx_acct_dd >= self.fw.effective_account_halt_pct():
            return self.emergency_flatten_all(
                f"触发 OKX 账户级 {halt_pct_str} 回撤警戒线强制全平 (账户回撤={okx_acct_dd*100:.2f}%)",
                push_webhooks=push_webhooks,
            )
        emerg_post_scan = self.process_emergency_reductions(push_webhooks=push_webhooks)
        if emerg_post_scan is not None and emerg_post_scan.get("status") == "MARKET_FLATTEN_FAILED":
            return emerg_post_scan

        # Every invocation, including manual demo cycles, must verify current protection.
        rec = PositionReconciler(self.config, self.ledger, self.adapter).reconcile(push_wechat=push_webhooks)
        if rec["status"] != "MATCHED" or self.ledger.list_pending_oms_orders():
            return {"executed_at": now_str, "status": "BLOCKED_RECONCILIATION", "orders_sent": 0,
                    "message": "对账未通过或存在待确认委托，已停止本轮自动交易", "actions": []}

        # --- Phase 1: Manage existing OKX Demo positions (MA60 Premise Invalidated / MA20 Trailing / Single +1R Pyramid) ---
        end_dt = pd.Timestamp.now().normalize() + pd.Timedelta(days=1)
        start_dt = end_dt - pd.Timedelta(days=260)

        def complete(market):
            # Missing scan evidence blocks new exposure, never protective exits.
            jobs = scan.get("persisted_jobs")
            job = jobs.get(market) if isinstance(jobs, dict) else None
            return (
                isinstance(job, dict)
                and job.get("market") == market
                and job.get("status") == "COMPLETED"
                and job.get("is_complete_coverage") is True
                and job.get("recovery_only") is False
                and job.get("config_hash") == self.config.config_hash()
                and job.get("rule_version") == self.fw.rule_version
            )

        exit_required=bool(self.ledger.pending_exits())
        for inst_id, pos in open_inst_map.items():
            sym_guess, m_guess = self._reverse_map_symbol(inst_id)
            if m_guess is None or m_guess.value not in allowed_markets:
                continue
            tf = Timeframe.H4 if self.fw.execution_timeframes.get(m_guess.value, "1D") == "4H" else Timeframe.D1
            d_df = self.warehouse.load_ohlcv(m_guess, sym_guess, start=start_dt, end=end_dt, timeframe=Timeframe.D1, refresh=False)
            e_df = self.warehouse.load_ohlcv(m_guess, sym_guess, start=start_dt, end=end_dt, timeframe=tf, refresh=False) if tf == Timeframe.H4 else d_df
            if d_df.empty or e_df.empty or len(e_df) < 30:
                continue

            now_utc = pd.Timestamp.now(tz="UTC")
            d_df = d_df.loc[closes(d_df.index, m_guess, Timeframe.D1) <= now_utc]
            e_df = e_df.loc[closes(e_df.index, m_guess, tf) <= now_utc]
            if d_df.empty or len(e_df) < max(self.fw.pullback_ma_period, 30):
                continue
            try:
                exp_exec_bar = latest_bar(m_guess, tf, now_utc)
                exp_daily_bar = latest_bar(m_guess, Timeframe.D1, now_utc)
            except CalendarCoverageError as cal_exc:
                actions.append({"action": "PAUSED_CALENDAR", "inst_id": inst_id, "reason": str(cal_exc)})
                continue
            if e_df.index[-1] != exp_exec_bar or d_df.index[-1] != exp_daily_bar:
                actions.append({"action":"STALE","inst_id":inst_id,"reason":"行情滞后，保留交易所保护单"})
                continue
            d_dir = compute_daily_direction_series(
                d_df,
                ma_period=self.fw.direction_ma_period,
                confirm_bars=self.fw.direction_confirm_bars,
                cross_lookback=self.fw.direction_cross_lookback,
                max_crosses=self.fw.direction_max_crosses,
                atr_period=self.fw.atr_period,
            )
            ind_df = prepare_execution_indicators(e_df, self.fw, market=m_guess)
            aligned = align_daily_direction_to_execution(d_dir, e_df.index, tf)
            sym_dir = str(aligned["direction_state"].iloc[-1])

            direction = Direction(pos["direction"])
            mark = float(pos["mark_price"] or e_df["close"].iloc[-1])
            avg_px = float(pos["avg_price"])
            cur_atr = float(ind_df["atr14"].iloc[-1]) if pd.notna(ind_df["atr14"].iloc[-1]) else max(avg_px * 0.02, 1e-6)
            cur_ma_trail = float(ind_df["ma20"].iloc[-1]) if pd.notna(ind_df["ma20"].iloc[-1]) else mark
            confirmed = float(e_df.close.iloc[-1])

            local_open = [
                lp for lp in self.ledger.list_positions(status="OPEN", market=m_guess)
                if lp["symbol"] == sym_guess and lp["direction"] == direction.value
            ]
            local_pos = local_open[0] if local_open else None
            plan = (local_pos or {}).get("plan") or {}
            init_entry = float(plan.get("initial_entry") or (local_pos or {}).get("entry_price") or avg_px)
            init_stop = float(
                plan.get("initial_stop")
                or (local_pos or {}).get("initial_stop_price")
                or (avg_px - self.fw.initial_stop_atr_mult * cur_atr if direction == Direction.LONG else avg_px + self.fw.initial_stop_atr_mult * cur_atr)
            )
            cur_stop_px = float((local_pos or {}).get("current_stop_price") or init_stop)
            be_done = bool((local_pos or {}).get("breakeven_activated"))
            cur_okx_sz = float(pos.get("quantity", 0.0) or 0.0)
            try:
                sp_cur = self.adapter.get_instrument_spec(inst_id)
                ct_val_cur = float(sp_cur.get("ct_val", 1.0) or 1.0)
            except Exception:
                ct_val_cur = 1.0
            fund_info = compute_position_accrued_funding(
                data_dir=self.config.system.data_dir,
                market=m_guess,
                symbol=sym_guess,
                direction=direction,
                notional_ccy=avg_px * max(cur_okx_sz * ct_val_cur, 1e-6),
                opened_at_iso=str((local_pos or {}).get("opened_at") or ""),
                fallback_rate_8h=self.config.markets[m_guess].funding_rate_8h,
            )
            pos_decision = decide_open_position_action(
                config=self.config,
                market=m_guess,
                symbol=sym_guess,
                direction=direction,
                entry_price=init_entry,
                initial_stop=init_stop,
                current_stop=cur_stop_px,
                mark_price=mark,
                confirmed_close=confirmed,
                direction_state=sym_dir,
                trailing_ma_value=cur_ma_trail,
                signal_atr=cur_atr,
                bar_high=float(e_df["high"].iloc[-1]),
                bar_low=float(e_df["low"].iloc[-1]),
                quantity=max(cur_okx_sz, 1e-6),
                contract_multiplier=ct_val_cur,
                breakeven_activated=be_done,
                accrued_funding_ccy=float(fund_info.get("accrued_funding_ccy") or 0.0),
            )

            if pos_decision.action in {"EXIT_PREMISE_INVALID", "EXIT_TRAILING_MA"}:
                exit_required = True
                reason = pos_decision.reason
                dedup = f"OKX_AUTO_CLOSE:{inst_id}:{today_str}"
                if not self.ledger.has_alert_dedup(dedup):
                    self.adapter.close_okx_position(inst_id, mgn_mode=pos.get("mgn_mode", "cross"), pos_side=pos.get("pos_side"))
                    act = {"action": "AUTO_CLOSE", "inst_id": inst_id, "direction": direction.value, "reason": reason, "status": "PENDING_RECONCILIATION"}
                    orders_sent += 1
                    self._record_and_notify(
                        dispatcher, push_webhooks, dedup, m_guess.value, inst_id,
                        "OKX_AUTO_CLOSE", "WARNING",
                        f"[虚拟盘依据消失平仓] {inst_id}",
                        f"- **原因**: {reason}\n- **参考价**: `{mark:.4f}` | **浮盈**: `{pos['unrealized_pnl']:+.2f} USD`",
                        act,
                    )
                    actions.append(act)
                continue

            # Unified +2.5R Cost+Funding-Buffered Breakeven Stop Replacement on OKX Exchange!
            if not exit_required and pos_decision.action == "MOVE_STOP_BREAKEVEN" and cur_okx_sz > 0:
                be_sl = float(pos_decision.recommended_stop)
                be_dedup = f"OKX_AUTO_BREAKEVEN:{inst_id}:{round(be_sl, 4)}"
                if not self.ledger.has_alert_dedup(be_dedup):
                    try:
                        self.adapter.replace_position_stop_loss(
                            inst_id=inst_id,
                            direction=direction,
                            total_size=cur_okx_sz,
                            new_stop_loss_price=be_sl,
                            mgn_mode=pos.get("mgn_mode", "cross"),
                            pos_side=pos.get("pos_side"),
                        )
                    except Exception as sl_exc:
                        freeze_reason = f"严重执行异常：{inst_id} 保本止损替换失败 ({sl_exc})，已自动冻结交易！"
                        self.ledger.save_okx_auto_config({"enabled": False})
                        self.ledger.set_kill_switch(True, freeze_reason)
                        self._record_and_notify(
                            dispatcher, push_webhooks, f"BE_SL_FAIL:{inst_id}:{today_str}",
                            m_guess.value, inst_id, "OKX_AUTO_SL_REPLACE_FAIL", "CRITICAL",
                            f"🔴 严重异常：OKX 保本止损同步失败并已冻结 | {inst_id}",
                            f"- **原因**: 尝试将 `{cur_okx_sz}` 张止损上移至保本位 `{be_sl:.4f}` 失败：`{sl_exc}`",
                            {"inst_id": inst_id, "target_sl": be_sl, "error": str(sl_exc)},
                        )
                        return {
                            "executed_at": now_str,
                            "status": "EXECUTION_ERROR_HALTED",
                            "okx_demo_equity_usd": round(okx_equity, 2),
                            "orders_sent": orders_sent,
                            "message": freeze_reason,
                            "actions": actions,
                        }
                    be_prot = self.oms.verify_and_guard_post_fill_protection(
                        inst_id=inst_id,
                        direction=direction,
                        remaining_contracts=cur_okx_sz,
                        planned_stop=be_sl,
                        pos_side=pos.get("pos_side"),
                        mgn_mode=pos.get("mgn_mode", "cross"),
                        mark_price=mark,
                    )
                    if be_prot.get("state") != "PROTECTED_OK":
                        freeze_reason = f"保本上移后保护核验失败 ({be_prot.get('state')}): {inst_id} 应保 {cur_okx_sz} 张"
                        return {
                            "executed_at": now_str,
                            "status": "EXECUTION_ERROR_HALTED",
                            "okx_demo_equity_usd": round(okx_equity, 2),
                            "orders_sent": orders_sent,
                            "message": freeze_reason,
                            "actions": actions,
                        }
                    if local_pos is not None:
                        try:
                            self.ledger.update_position_stop(local_pos["position_id"], be_sl, mark_breakeven=True)
                        except Exception:
                            pass
                    be_act = {
                        "action": "AUTO_MOVE_BREAKEVEN",
                        "inst_id": inst_id,
                        "direction": direction.value,
                        "new_stop": round(be_sl, 4),
                        "peak_r": pos_decision.peak_r,
                        "reason": pos_decision.reason,
                        "status": "PROTECTED_OK",
                    }
                    self._record_and_notify(
                        dispatcher, push_webhooks, be_dedup, m_guess.value, inst_id,
                        "OKX_AUTO_BREAKEVEN", "INFO",
                        f"[虚拟盘保本上移] {inst_id} -> {be_sl:.4f}",
                        f"- **触发**: {pos_decision.reason}\n- **累计资金费纳入缓冲**: `{fund_info.get('accrued_funding_ccy', 0.0):+.4f} USD`",
                        be_act,
                    )
                    actions.append(be_act)

            # Tony Positive Pyramid Rolling (4:2:1 strict decreasing + synced full-position stop-loss lift!)
            adds_done = int(local_pos["adds_count"]) if local_pos else 0
            eff_max_adds, eff_pyr_ratios = self.fw.pyramiding_rules_for(m_guess)
            if (
                not exit_required
                and self.fw.enable_pyramiding
                and auto_pyramiding
                and complete(m_guess.value)
                and adds_done < eff_max_adds
                and (not self.fw.pyramid_requires_breakeven or (local_pos is not None and int(local_pos["breakeven_activated"]) == 1))
                and daily_sent + orders_sent < max_daily_orders
            ):
                req_r = (
                    self.fw.pyramid_trigger_r_steps[adds_done]
                    if adds_done < len(self.fw.pyramid_trigger_r_steps)
                    else float(adds_done + 1)
                )
                qty_ratio = (
                    eff_pyr_ratios[adds_done]
                    if adds_done < len(eff_pyr_ratios)
                    else (0.5 ** (adds_done + 1))
                )
                r_unit = max(self.fw.initial_stop_atr_mult * cur_atr, 1e-6)
                plan = (local_pos or {}).get("plan") or {}
                first = float(plan.get("initial_entry", avg_px))
                if plan.get("initial_stop"):
                    r_unit = max(abs(first - float(plan["initial_stop"])), 1e-6)
                sign = 1 if direction == Direction.LONG else -1
                u_r = sign * (mark - first) / r_unit
                if u_r >= req_r and sign * (mark - avg_px) > 0:
                    peak_px = float(e_df["high"].tail(15).max()) if direction == Direction.LONG else float(e_df["low"].tail(15).min())
                    re_sig = (
                        detect_tony_pyramid_signal(
                            i=len(e_df) - 1,
                            market=m_guess,
                            symbol=sym_guess,
                            timeframe=tf,
                            direction=direction,
                            add_index=adds_done,
                            prev_entry_price=avg_px,
                            peak_since_prev=peak_px,
                            exec_df=e_df,
                            ind_df=ind_df,
                            aligned_dir_df=aligned,
                            fw=self.fw,
                        )
                        if self.fw.enable_tony_pyramid
                        else detect_framework_signals_at_bar(
                            len(e_df) - 1, m_guess, sym_guess, tf, self.config.markets[m_guess].allow_short, e_df, ind_df, aligned, self.fw
                        )
                    )
                    if re_sig is not None and re_sig.direction == direction:
                        dedup = f"OKX_AUTO_PYRAMID:{inst_id}:STEP{adds_done + 1}:{today_str}"
                        if not self.ledger.has_alert_dedup(dedup):
                            stop_dist = self.fw.initial_stop_atr_mult * re_sig.signal_atr
                            add_tp = (mark + self.fw.fixed_tp_r_mult * stop_dist if direction == Direction.LONG else mark - self.fw.fixed_tp_r_mult * stop_dist) if self.fw.exit_mode == "FIXED_2R" else None
                            add_risk_usd = _mkt_base_eq(m_guess, okx_equity) * (_mkt_risk(m_guess) * _mkt_comp(m_guess) * qty_ratio)
                            base_add_qty = add_risk_usd / max(stop_dist, 1e-6)
                            try:
                                sp = self.adapter.get_instrument_spec(inst_id)
                                ct_val, lot_sz, min_sz = sp["ct_val"], sp["lot_sz"], sp["min_sz"]
                            except Exception as exc:
                                actions.append({"action": "SKIP_ADD", "inst_id": inst_id, "reason": f"合约规格不可用 {exc}"})
                                continue
                            # HARD RULE #3: strictly decreasing pyramid quantity (<= ratio * initial_qty AND < current_pos_qty)
                            cur_okx_sz = float(pos.get("quantity", 0.0) or 0.0)
                            init_base_qty = float(local_pos["initial_quantity"]) if local_pos else (cur_okx_sz * ct_val)
                            base_add_qty = min(base_add_qty, init_base_qty * qty_ratio)
                            add_sz = self.adapter.convert_base_qty_to_okx_sz(base_add_qty, ct_val, lot_sz, min_sz)
                            if cur_okx_sz > 0 and add_sz >= cur_okx_sz * 0.99:
                                add_sz = self.adapter.convert_base_qty_to_okx_sz((cur_okx_sz * ct_val) * 0.5, ct_val, lot_sz, min_sz)
                            lev = min(max_leverage, self.config.markets[m_guess].max_leverage, float(pos.get("leverage", 1.0)))
                            if add_sz > 0:
                                # HARD RULE #2: compute synchronized full-position stop-loss lift (①profit cushion+cost buffer / ②lock profit)
                                new_total_sz = cur_okx_sz + add_sz
                                comb_avg = (avg_px * cur_okx_sz + mark * add_sz) / max(new_total_sz, 1e-9)
                                mc_m = self.config.markets[m_guess]
                                cost_buf = comb_avg * (2.0 * mc_m.commission_rate + 2.0 * mc_m.slippage_bps / 10000.0) * self.fw.breakeven_cost_buffer_mult
                                if direction == Direction.LONG:
                                    target_sl = (comb_avg + cost_buf) if adds_done == 0 else (comb_avg + 0.30 * r_unit)
                                    lifted_sl = min(target_sl, mark - 1.25 * re_sig.signal_atr)
                                else:
                                    target_sl = (comb_avg - cost_buf) if adds_done == 0 else (comb_avg - 0.30 * r_unit)
                                    lifted_sl = max(target_sl, mark + 1.25 * re_sig.signal_atr)

                                stage_tag = "②浮盈加仓(50%·利润兜底)" if adds_done == 0 else "③加速再加(25%·锁定盈利)"
                                act = {
                                    "action": "AUTO_PYRAMID",
                                    "inst_id": inst_id,
                                    "direction": direction.value,
                                    "size": add_sz,
                                    "leverage": lev,
                                    "stop_loss": round(lifted_sl, 4),
                                    "take_profit": round(add_tp, 4) if add_tp else None,
                                    "reason": f"Tony滚仓{stage_tag} · 首仓达+{u_r:.1f}R · 全仓止损同步上移至 {lifted_sl:.2f}",
                                    "status": "EXECUTED",
                                }
                                try:
                                    check_account(
                                        self.config,
                                        self.ledger,
                                        self.adapter.creds,
                                        okx_equity,
                                        m_guess,
                                        sym_guess,
                                        direction,
                                        add_sz * ct_val * (abs(mark - lifted_sl) + cost_buf),
                                        avail_eq_usd=okx_avail_margin,
                                    )
                                except ValueError as exc:
                                    actions.append({"action": "SKIP_ADD", "reason": str(exc)})
                                    continue
                                add_intent_id = f"strat:{env_id}:{acct_id}:{self.fw.rule_version}:{today_str}:{inst_id}:{direction.value}:ADD_{adds_done + 1}"
                                res_oms = self.oms.submit_okx_order(
                                    market=m_guess,
                                    symbol=sym_guess,
                                    inst_id=inst_id,
                                    direction=direction,
                                    size=add_sz,
                                    stop_loss_price=lifted_sl,
                                    take_profit_price=add_tp,
                                    leverage=lev,
                                    order_type="market",
                                    ref_price=mark,
                                    ct_val=ct_val,
                                    source="OKX_AUTO_PYRAMID",
                                    idempotency_nonce=dedup,
                                    strategy_name=re_sig.module,
                                    mirror_to_ledger=False,
                                    intent_id=add_intent_id,
                                    verify_live_risk_and_protection=True,
                                    operator_authorized=True,
                                    expected_total_contracts=new_total_sz,
                                    defer_post_fill_protection_check=True,
                                )
                                # P0 STRICT FILL CHECK: ONLY update protective SL & local ledger when add-on has CONFIRMED filled_sz > 0!
                                oms_status = str(res_oms.get("status", ""))
                                confirmed_fill_sz = float(res_oms.get("filled_sz") or 0.0)
                                confirmed_fill_px = float(res_oms.get("avg_fill_price") or mark)
                                has_confirmed_add_fill = (
                                    oms_status in {"FILLED", "PARTIALLY_FILLED", "PARTIALLY_FILLED_CANCELED"}
                                    and confirmed_fill_sz > 0
                                )

                                if not has_confirmed_add_fill:
                                    act["status"] = oms_status or "PENDING_RECONCILIATION"
                                    act["order_id"] = res_oms.get("order_id")
                                    act["filled_sz"] = 0.0
                                    actions.append(act)
                                    continue

                                actual_new_total_sz = cur_okx_sz + confirmed_fill_sz
                                actual_comb_avg = (avg_px * cur_okx_sz + confirmed_fill_px * confirmed_fill_sz) / max(actual_new_total_sz, 1e-9)
                                actual_cost_buf = actual_comb_avg * (2.0 * mc_m.commission_rate + 2.0 * mc_m.slippage_bps / 10000.0) * self.fw.breakeven_cost_buffer_mult
                                if direction == Direction.LONG:
                                    actual_target_sl = (actual_comb_avg + actual_cost_buf) if adds_done == 0 else (actual_comb_avg + 0.30 * r_unit)
                                    lifted_sl = min(actual_target_sl, confirmed_fill_px - 1.25 * re_sig.signal_atr)
                                else:
                                    actual_target_sl = (actual_comb_avg - actual_cost_buf) if adds_done == 0 else (actual_comb_avg - 0.30 * r_unit)
                                    lifted_sl = max(actual_target_sl, confirmed_fill_px + 1.25 * re_sig.signal_atr)

                                # Synchronously replace OKX exchange stop-loss for the CONFIRMED combined position!
                                if self.fw.pyramid_sync_stop_lift:
                                    try:
                                        self.adapter.replace_position_stop_loss(
                                            inst_id=inst_id,
                                            direction=direction,
                                            total_size=actual_new_total_sz,
                                            new_stop_loss_price=lifted_sl,
                                            mgn_mode=pos.get("mgn_mode", "cross"),
                                            pos_side=pos.get("pos_side"),
                                        )
                                    except Exception as sl_exc:
                                        logger.error("CRITICAL: Failed to replace unified OKX SL for %s: %s", inst_id, sl_exc)
                                        freeze_reason = f"严重执行异常：{inst_id} 加仓后全仓止损替换失败 ({sl_exc})，已自动冻结交易！"
                                        self.ledger.save_okx_auto_config({"enabled": False})
                                        self.ledger.set_kill_switch(True, freeze_reason)
                                        self._record_and_notify(
                                            dispatcher,
                                            push_webhooks,
                                            f"SL_FAIL:{inst_id}:{today_str}",
                                            m_guess.value,
                                            inst_id,
                                            "OKX_AUTO_SL_REPLACE_FAIL",
                                            "CRITICAL",
                                            f"🔴 严重异常：OKX 全仓止损同步失败并已冻结 | {inst_id}",
                                            f"- **原因**: 加仓后尝试将全仓 `{actual_new_total_sz}` 张止损同步抬升至 `{lifted_sl:.4f}` 失败：`{sl_exc}`\n- **系统动作**: 已自动关闭模拟盘自动交易并触发全局急停开关，请立即手动检查交易所止损单！",
                                            {"inst_id": inst_id, "target_sl": lifted_sl, "error": str(sl_exc)},
                                        )
                                        actions.append({"action": "SL_REPLACE_FAIL_FREEZE", "inst_id": inst_id, "error": str(sl_exc), "status": "HALTED"})
                                        return {
                                            "executed_at": now_str,
                                            "status": "EXECUTION_ERROR_HALTED",
                                            "okx_demo_equity_usd": round(okx_equity, 2),
                                            "orders_sent": orders_sent + 1,
                                            "message": freeze_reason,
                                            "actions": actions,
                                        }
                                # T32 (F06): Mandatory full-position protection recheck against combined contracts (orig + added)!
                                add_prot = self.oms.verify_and_guard_post_fill_protection(
                                    inst_id=inst_id,
                                    direction=direction,
                                    remaining_contracts=actual_new_total_sz,
                                    planned_stop=lifted_sl,
                                    pos_side=pos.get("pos_side"),
                                    mgn_mode=pos.get("mgn_mode", "cross"),
                                    mark_price=mark,
                                )
                                if add_prot.get("state") != "PROTECTED_OK":
                                    freeze_reason = (
                                        f"加仓后全仓保护核验失败 ({add_prot.get('state')}): "
                                        f"{inst_id} 应保 {actual_new_total_sz} 张，实保 {add_prot.get('covered_contracts')} 张 — 已冻结新增风险"
                                    )
                                    actions.append({
                                        "action": "POST_FILL_PROTECTION_GAP_HALT",
                                        "inst_id": inst_id,
                                        "protection_check": add_prot,
                                        "status": "HALTED",
                                    })
                                    return {
                                        "executed_at": now_str,
                                        "status": "EXECUTION_ERROR_HALTED",
                                        "okx_demo_equity_usd": round(okx_equity, 2),
                                        "orders_sent": orders_sent + 1,
                                        "message": freeze_reason,
                                        "actions": actions,
                                    }
                                if local_pos is not None:
                                    try:
                                        self.ledger.pyramid_add_position(
                                            local_pos["position_id"],
                                            add_price=confirmed_fill_px,
                                            add_quantity=round(confirmed_fill_sz * ct_val, 6),
                                            new_stop_price=lifted_sl,
                                        )
                                    except Exception as lp_exc:
                                        logger.debug("Local ledger pyramid mirror skipped for %s: %s", inst_id, lp_exc)
                                act["status"] = oms_status
                                act["order_id"] = res_oms.get("order_id")
                                act["filled_sz"] = confirmed_fill_sz
                                orders_sent += 1
                                self._record_and_notify(
                                    dispatcher, push_webhooks, dedup, m_guess.value, inst_id,
                                    "OKX_AUTO_PYRAMID", "HIGH",
                                    f"[虚拟盘 Tony {stage_tag}] {inst_id} {direction.value}",
                                    f"- **触发**: `{re_sig.reason}`\n- **实际成交加仓**: `{confirmed_fill_sz}` 张 (总 `{actual_new_total_sz:.2f}` 张)\n- **全仓止损同步上移**: `{lifted_sl:.4f}` (合并均价 `{actual_comb_avg:.4f}`)",
                                    act,
                                )
                                actions.append(act)

        if exit_required:
            return {"executed_at":now_str,"status":"PENDING_RECONCILIATION","orders_sent":orders_sent,
                    "message":"存在退出或待核实的平仓，本轮不再开仓","actions":actions}
        # Phase 2: entries with mandatory exchange SL
        current_open_count = len(open_inst_map)
        for sig in scan.get("entry_signals", []):
            if self.ledger.list_pending_oms_orders():
                actions.append({"action": "PAUSE_ENTRY", "reason": "存在未完成委托，暂停本轮开仓"})
                break
            m_str = str(sig["market"])
            if m_str not in allowed_markets or not is_okx_swap_market(m_str):
                continue
            if not sig.get("approved"):
                continue
            entry = {
                "action": "SKIP_ENTRY", "market": m_str, "symbol": sig["symbol"],
                "signal_date": sig.get("signal_date"), "direction": sig.get("direction"),
                "strategy": sig.get("strategy"),
            }
            if not complete(m_str):
                actions.append({**entry, "reason": "扫描不完整或版本不符"})
                continue
            if current_open_count >= max_positions or daily_sent + orders_sent >= max_daily_orders:
                reason = "已达持仓数量上限" if current_open_count >= max_positions else "已达当日委托上限"
                actions.append({**entry, "action": "PAUSE_ENTRY", "reason": reason + "，暂停本轮开仓"})
                break

            m_enum = Market(m_str)
            tf = Timeframe(self.fw.execution_timeframes.get(m_str, "1D"))
            tiers = {"LOW": 0, "MEDIUM": 1, "HIGH": 2}
            if not executable_signal(sig, m_enum, tf):
                actions.append({**entry, "reason": "信号已过期，请等待新一轮扫描"})
                continue
            tier = sig.get("conviction_tier", "MEDIUM")
            threshold = auto_cfg.get("min_tier", "MEDIUM")
            if tiers.get(tier, -1) < tiers.get(threshold, 1):
                labels = {"LOW": "低", "MEDIUM": "中", "HIGH": "高"}
                reason = f"信号等级为{labels.get(tier, '未知')}，低于模拟自动交易最低等级（{labels.get(threshold, '中')}）"
                actions.append({**entry, "reason": reason})
                continue
            inst_id = resolve_okx_inst_id(m_enum, sig["symbol"], "SWAP", available_inst_ids)
            entry["inst_id"] = inst_id
            if available_inst_ids is not None and inst_id not in available_inst_ids:
                actions.append(
                    {
                        **entry, "action": "DEMO_VENUE_UNLISTED",
                        "status": "skipped",
                        "reason": "当前 OKX 模拟盘未上架该永续合约，已自动隔离跳过",
                    }
                )
                continue
            if inst_id in open_inst_map:
                # A repeat poll after a delayed fill must not relabel the entry as skipped.
                continue

            # Liquidity window guard for US_STOCK perpetual swaps (prevents dark-hours weekend/overnight wide-spread fills)
            if m_enum == Market.US_STOCK and self.fw.enforce_us_swap_liquidity_hours:
                try:
                    if not is_session_open(Market.US_STOCK, pd.Timestamp.now(tz="UTC")):
                        actions.append(
                            {
                                **entry, "action": "SKIP_OFF_HOURS_SPREAD_GUARD",
                                "reason": "美股非主力交易时段，已拦截新增开仓以规避暗盘流动性滑点",
                            }
                        )
                        continue
                except Exception:
                    pass

            dedup = f"OKX_AUTO_ENTRY:{inst_id}:{sig['signal_date']}:{sig['direction']}"
            if self.ledger.has_alert_dedup(dedup):
                continue

            entry_px = float(sig["entry_price"])
            book_top = self.adapter.get_orderbook_top(inst_id, depth=5) if hasattr(self.adapter, "get_orderbook_top") else None
            if isinstance(book_top, dict) and float(book_top.get("spread_bps", 0.0)) > self.fw.max_orderbook_spread_bps:
                actions.append(
                    {
                        **entry, "action": "SKIP_WIDE_SPREAD",
                        "spread_bps": book_top["spread_bps"],
                        "reason": f"盘口买一卖一点差 {book_top['spread_bps']:.1f} bps 超过上限 {self.fw.max_orderbook_spread_bps:.1f} bps",
                    }
                )
                continue
            live_px = (
                (float(book_top["ask1"]) if sig["direction"] == "LONG" else float(book_top["bid1"]))
                if isinstance(book_top, dict)
                else self.adapter.get_ticker_price(inst_id)
            )
            if not live_px or live_px <= 0 or not math.isfinite(live_px):
                actions.append({**entry, "reason": "实时行情不可用"})
                continue
            if excessive_gap(Direction(sig["direction"]), live_px, entry_px,
                             float(sig.get("signal_atr") or 0), self.fw.max_entry_gap_atr_for(m_enum)):
                actions.append({**entry, "reason": "跳空超过策略上限"})
                continue
            entry_px = live_px
            stop_px = float(sig["stop_price"])
            tp_px = float(sig["target_price"]) if sig.get("target_price") else None
            stop_dist = abs(entry_px - stop_px)
            if stop_dist <= 1e-9 or entry_px <= 0:
                actions.append({**entry, "reason": "止损距离或入场价无效"})
                continue
            if (sig["direction"] == "LONG" and stop_px >= entry_px) or (sig["direction"] == "SHORT" and stop_px <= entry_px):
                actions.append({**entry, "reason": "止损价已越过当前入场价"})
                continue

            # Take the MINIMUM across all active risk budgets (auto_cfg, framework trial cap, signal budget) + fees/slippage!
            sig_mult = float(sig.get("risk_multiplier", 1.0))
            mkt_risk = _mkt_risk(m_enum) * _mkt_comp(m_enum)
            fw_base_cap = min(mkt_risk, self.fw.tony_trial_loss_cap_pct) if self.fw.tony_canonical_mode else mkt_risk
            sig_budget_raw = float(sig.get("risk_budget_pct") or 0.0) / 100.0
            budget_caps = [
                operator_risk_ceiling * max(0.25, sig_mult) * _mkt_comp(m_enum),
                fw_base_cap * max(0.25, sig_mult),
                self.fw.idea_max_risk_pct,
                self.fw.max_portfolio_risk_pct,
            ]
            if sig_budget_raw > 0:
                budget_caps.append(sig_budget_raw)
            eff_risk_pct = min(0.04, min(budget_caps))

            mc_e = self.config.markets[m_enum]
            est_unit_friction = entry_px * (2.0 * mc_e.commission_rate + 2.0 * mc_e.slippage_bps / 10000.0)
            risk_dollars = _mkt_base_eq(m_enum, okx_equity) * eff_risk_pct
            qty_by_risk = risk_dollars / max(stop_dist + est_unit_friction, 1e-9)
            lev_cap = strategy_leverage_cap(m_enum, mc_e, self.fw, sig.get("conviction_tier") == "HIGH" and sig_mult > 1)
            lev = min(max_leverage, lev_cap, max(1.0, float(sig.get("suggested_leverage", 1.0))))
            max_notional = okx_equity * lev * 0.85
            if self.fw.tony_canonical_mode:
                max_notional = min(max_notional, okx_equity * self.fw.tony_trial_margin_pct * lev)
            base_qty = min(qty_by_risk, max_notional / entry_px)

            try:
                spec = self.adapter.get_instrument_spec(inst_id)
                ct_val, lot_sz, min_sz = spec["ct_val"], spec["lot_sz"], spec["min_sz"]
            except Exception as exc:
                actions.append({**entry, "reason": f"合约规格不可用 {exc}"})
                continue
            okx_sz = self.adapter.convert_base_qty_to_okx_sz(base_qty, ct_val, lot_sz, min_sz)
            if okx_sz <= 0:
                actions.append({**entry, "reason": "按风险预算折算后不足最小下单量"})
                continue
            # Final pre-submit risk re-verification after lot rounding
            if okx_sz * ct_val * stop_dist > risk_dollars + 1e-6:
                actions.append({**entry, "reason": "张数取整后超过单笔风险预算"})
                continue

            act = {
                **entry,
                "action": "AUTO_ENTRY_OCO",
                "size": okx_sz,
                "base_qty": round(okx_sz * ct_val, 6),
                "ct_val": ct_val,
                "leverage": lev,
                "entry_ref": entry_px,
                "stop_loss": stop_px,
                "take_profit": tp_px,
                "strategy": sig["strategy"],
                "reason": sig["reason"],
                "status": "SUBMITTED",
            }

            order_type_to_use = "market"
            limit_px_to_use: float | None = None
            if isinstance(book_top, dict) and self.fw.protected_limit_slippage_bps > 0:
                order_type_to_use = "limit"
                limit_px_to_use = OKXExecutionAdapter.compute_protected_limit_price(
                    Direction(sig["direction"]),
                    entry_px,
                    slippage_bps=self.fw.protected_limit_slippage_bps,
                    tick_sz_str=str(spec.get("tick_sz_str") or spec.get("tick_sz") or "0.01"),
                )

            try:
                check_account(
                    self.config,
                    self.ledger,
                    self.adapter.creds,
                    okx_equity,
                    m_enum,
                    sig["symbol"],
                    Direction(sig["direction"]),
                    okx_sz * ct_val * (stop_dist + est_unit_friction),
                    avail_eq_usd=okx_avail_margin,
                )
                act.update(signal_date=sig["signal_date"], strategy=sig["strategy"], size=okx_sz)
                entry_intent_id = f"strat:{env_id}:{acct_id}:{self.fw.rule_version}:{sig['signal_date']}:{inst_id}:{sig['direction']}:OPEN"
                oms_res = self.oms.submit_okx_order(
                    market=m_enum,
                    symbol=sig["symbol"],
                    inst_id=inst_id,
                    direction=Direction(sig["direction"]),
                    size=okx_sz,
                    stop_loss_price=stop_px,
                    take_profit_price=tp_px,
                    leverage=lev,
                    order_type=order_type_to_use,
                    limit_price=limit_px_to_use,
                    ref_price=entry_px,
                    ct_val=ct_val,
                    source="OKX_AUTO_ENTRY",
                    idempotency_nonce=dedup,
                    conviction_tier=ConvictionTier(sig.get("conviction_tier", "MEDIUM")) if sig.get("conviction_tier") in {"HIGH", "MEDIUM", "LOW"} else ConvictionTier.MEDIUM,
                    conviction_score=float(sig.get("conviction_score", 65.0)),
                    strategy_name=f"fw_{sig['strategy']}",
                    plan={"reason": sig["reason"], "signal_date": sig["signal_date"],
                          "invalidation": f"触及保护止损 {stop_px:g} 或方向失效",
                          "exit_rule": self.fw.exit_mode},
                    mirror_to_ledger=True,
                    intent_id=entry_intent_id,
                    verify_live_risk_and_protection=True,
                    operator_authorized=True,
                )
                act["status"] = oms_res.get("status", "EXECUTED")
                act["order_id"] = oms_res.get("order_id")
                act["cl_ord_id"] = oms_res.get("cl_ord_id")
                act["avg_fill_price"] = oms_res.get("avg_fill_price")
                if act["status"] != "IDEMPOTENT_REPLAY":
                    orders_sent += 1
                    current_open_count += 1
                    open_inst_map[inst_id] = {"inst_id": inst_id, "direction": sig["direction"]}
                    self._record_and_notify(
                        dispatcher, push_webhooks, dedup, m_str, inst_id,
                        "OKX_AUTO_ENTRY", "HIGH",
                        f"[模拟盘开仓委托 {act['status']}] {inst_id} {sig['direction']} ({sig['strategy']})",
                        (
                            f"- **策略**: `{sig['strategy']}` | **首仓风险**: `{initial_risk_pct * 100:.2f}%`\n"
                            f"- **委托**: `{okx_sz}` 张 | **均价**: `{oms_res.get('avg_fill_price', entry_px)}` | **杠杆**: `{lev}x`\n"
                            f"- **计划保护（待对账核实）**: 止损 `{stop_px}` | 2R止盈 `{tp_px or f'MA{self.fw.pullback_ma_period}跟踪'}` | 单号 `{oms_res.get('order_id')}`"
                        ),
                        act,
                    )
            except Exception as exc:
                act["status"] = "ERROR"
                act["error"] = str(exc)

            actions.append(act)

        summary = (
            f"[OKX 虚拟盘自动执行] 完成："
            f"处理 {len(actions)} 项动作，实际发单 {orders_sent} 笔（当前组合风险 {p_risk.get('current_open_risk_pct', 0):.2f}% / {self.fw.max_portfolio_risk_pct * 100:.1f}%）。"
        )
        self.ledger.save_okx_auto_config({"last_run_at": now_str, "last_summary": summary})
        return {
            "executed_at": now_str,
            "status": "EXECUTED_OK",
            "okx_demo_equity_usd": round(okx_equity, 2),
            "orders_sent": orders_sent,
            "planned_or_executed": len(actions),
            "message": summary,
            "actions": actions,
        }

    def _reverse_map_symbol(self, inst_id: str) -> tuple[str, Market | None]:
        m_guess, sym_guess = classify_okx_inst_market(inst_id, self.config)
        if m_guess == Market.BTC:
            return "BTC/USDT", Market.BTC
        if m_guess in self.config.markets and sym_guess in set(self.config.markets[m_guess].universe.all_symbols):
            return sym_guess, m_guess
        return sym_guess, None

    def _record_and_notify(
        self,
        dispatcher: NotificationDispatcher,
        push_webhooks: bool,
        dedup_key: str,
        market: str,
        symbol: str,
        alert_type: str,
        severity: str,
        title: str,
        markdown_body: str,
        detail: dict[str, Any],
    ) -> None:
        delivered = dispatcher.dispatch(title, markdown_body, level=severity) if push_webhooks else []
        self.ledger.record_alert(
            market=market,
            symbol=symbol,
            alert_type=alert_type,
            severity=severity,
            title=title,
            message=markdown_body,
            detail=detail,
            delivered_channels=delivered,
            dedup_key=dedup_key,
        )
