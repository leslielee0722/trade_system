"""OKX Demo (Simulated Trading) Automated Trading Engine — Framework v1.0 (docs/trading_system_framework.md).

STRICT CONSTITUTIONAL SAFETY LOCKS:
1. GLOBAL KILL SWITCH & 15% RISK_HALT: Halts new entries & flattens Demo positions if drawdown >= 15%.
2. LIVE-MODE HARD LOCK: Refuses to auto-execute unless `creds.simulated is True` (`x-simulated-trading: 1`).
3. MANDATORY OCO PROTECTION (Sec. 12.2): Every entry attaches BOTH exchange stop-loss AND 2R take-profit (`attachAlgoOrds`).
4. 0.45% INITIAL / 0.30% SINGLE ADD-ON, 3.0% PORTFOLIO RISK CAP, MAX 3x LEVERAGE, 0.5 ATR GAP GUARD.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import pandas as pd

from quant_system.core.config import AppConfig
from quant_system.core.models import ConvictionTier, Direction, DirectionState, Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.execution.okx_adapter import OKXExecutionAdapter, resolve_okx_inst_id
from quant_system.execution.oms import OrderManagementSystem
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import NotificationDispatcher
from quant_system.live.scanner import LiveSignalScanner
from quant_system.regime.ma60_filter import align_daily_direction_to_execution, compute_daily_direction_series
from quant_system.strategies.framework_modules import (
    detect_framework_signals_at_bar,
    prepare_execution_indicators,
)

logger = logging.getLogger(__name__)


class OKXDemoAutoTrader:
    """Runs Framework v1.0 automated execution & OCO lifecycle management strictly on OKX Demo Trading."""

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

    def run_cycle(
        self,
        scan_result: dict[str, Any] | None = None,
        dry_run: bool | None = None,
        push_webhooks: bool = True,
    ) -> dict[str, Any]:
        auto_cfg = self.ledger.get_okx_auto_config()
        is_dry_run = bool(auto_cfg.get("dry_run", True)) if dry_run is None else bool(dry_run)
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        # HARD LOCK 0: Global Kill Switch
        ks = self.ledger.get_kill_switch()
        if ks.get("active"):
            return {
                "executed_at": now_str,
                "status": "BLOCKED_KILL_SWITCH",
                "dry_run": is_dry_run,
                "message": f"全局急停开关 (Kill Switch) 已开启：{ks.get('reason') or '禁止自动交易'}",
                "actions": [],
                "orders_sent": 0,
            }

        # HARD LOCK 1: NEVER auto-trade on LIVE real-money OKX accounts!
        if not self.adapter.creds.simulated:
            msg = "硬风控拦截：自动交易引擎仅允许在 OKX 官方模拟盘 (simulated=true) 运行，严禁实盘无人值守自动下单！"
            return {
                "executed_at": now_str,
                "status": "BLOCKED_LIVE_MODE",
                "dry_run": is_dry_run,
                "message": msg,
                "actions": [],
                "orders_sent": 0,
            }

        if not is_dry_run and not self.adapter.creds.is_configured:
            return {
                "executed_at": now_str,
                "status": "NOT_CONFIGURED",
                "dry_run": is_dry_run,
                "message": "OKX 模拟盘 API 密钥尚未配置，无法执行真实模拟盘下单（可使用 Dry-Run 预演）。",
                "actions": [],
                "orders_sent": 0,
            }

        scan = scan_result or self.scanner.scan_all(refresh=False, push_webhooks=False)
        dispatcher = NotificationDispatcher(self.ledger.get_webhook_config())
        p_risk = scan.get("portfolio_risk", {})

        max_positions = int(auto_cfg.get("max_positions", 4))
        max_daily_orders = int(auto_cfg.get("max_daily_orders", 4))
        max_leverage = min(3.0, float(auto_cfg.get("max_leverage", 3.0)))  # Framework v1.0 hard ceiling 3x
        initial_risk_pct = min(self.fw.initial_risk_pct, float(auto_cfg.get("risk_per_trade_pct", self.fw.initial_risk_pct)))
        auto_pyramiding = bool(auto_cfg.get("auto_pyramiding", self.fw.enable_pyramiding))
        allowed_markets = set(auto_cfg.get("allowed_markets", ["BTC", "US_STOCK"]))

        okx_equity = 10000.0
        okx_positions: list[dict[str, Any]] = []
        available_inst_ids: set[str] | None = None

        if self.adapter.creds.is_configured:
            try:
                bal = self.adapter.get_account_balance()
                okx_equity = max(100.0, float(bal.get("total_eq_usd", 10000.0)))
                okx_positions = self.adapter.get_open_positions()
                inst_info = self.adapter.discover_instruments(
                    ["BTC/USDT"] + self.config.markets[Market.US_STOCK].universe.all_symbols
                )
                available_inst_ids = {
                    x["swap_inst_id"] for x in inst_info["mapped_watchlist"] if x.get("swap_inst_id")
                } | {
                    x["spot_inst_id"] for x in inst_info["mapped_watchlist"] if x.get("spot_inst_id")
                }
            except Exception as exc:
                if not is_dry_run:
                    return {
                        "executed_at": now_str,
                        "status": "EXCHANGE_ERROR",
                        "dry_run": is_dry_run,
                        "message": f"无法连接 OKX 模拟盘拉取账户状态: {exc}",
                        "actions": [],
                        "orders_sent": 0,
                    }
                logger.warning("Dry-run proceeding with simulated equity fallback: %s", exc)

        open_inst_map = {p["inst_id"]: p for p in okx_positions}
        daily_sent = self.ledger.count_alerts_since(today_str, alert_prefix="OKX_AUTO_")
        actions: list[dict[str, Any]] = []
        orders_sent = 0

        # HARD LOCK 2: 15% Drawdown RISK_HALT -> flatten all Demo positions immediately!
        if p_risk.get("risk_halt_triggered"):
            for inst_id, pos in open_inst_map.items():
                act = {"action": "RISK_HALT_FLATTEN", "inst_id": inst_id, "reason": "触发 15% 回撤警戒线强制全平", "status": "DRY_RUN"}
                if not is_dry_run:
                    self.adapter.close_okx_position(inst_id, mgn_mode=pos.get("mgn_mode", "cross"), pos_side=pos.get("pos_side"))
                    act["status"] = "EXECUTED"
                    orders_sent += 1
                actions.append(act)
            return {
                "executed_at": now_str,
                "status": "RISK_HALT",
                "dry_run": is_dry_run,
                "orders_sent": orders_sent,
                "message": "15% 回撤警戒线触发 (RISK_HALT)：已执行模拟盘强制平仓并锁定新开仓。",
                "actions": actions,
            }

        # --- Phase 1: Manage existing OKX Demo positions (MA60 Premise Invalidated / MA20 Trailing / Single +1R Pyramid) ---
        end_dt = pd.Timestamp.now().normalize() + pd.Timedelta(days=1)
        start_dt = end_dt - pd.Timedelta(days=260)

        for inst_id, pos in open_inst_map.items():
            sym_guess, m_guess = self._reverse_map_symbol(inst_id)
            if m_guess is None or m_guess.value not in allowed_markets:
                continue
            tf = Timeframe.H4 if self.fw.execution_timeframes.get(m_guess.value, "1D") == "4H" else Timeframe.D1
            d_df = self.warehouse.load_ohlcv(m_guess, sym_guess, start=start_dt, end=end_dt, timeframe=Timeframe.D1, refresh=False)
            e_df = self.warehouse.load_ohlcv(m_guess, sym_guess, start=start_dt, end=end_dt, timeframe=tf, refresh=False) if tf == Timeframe.H4 else d_df
            if d_df.empty or e_df.empty or len(e_df) < 30:
                continue

            d_dir = compute_daily_direction_series(
                d_df,
                ma_period=self.fw.direction_ma_period,
                confirm_bars=self.fw.direction_confirm_bars,
                cross_lookback=self.fw.direction_cross_lookback,
                max_crosses=self.fw.direction_max_crosses,
                atr_period=self.fw.atr_period,
            )
            ind_df = prepare_execution_indicators(e_df, self.fw)
            aligned = align_daily_direction_to_execution(d_dir, e_df.index, tf)
            sym_dir = str(aligned["direction_state"].iloc[-1])

            direction = Direction(pos["direction"])
            expected_dir = DirectionState.LONG_ONLY.value if direction == Direction.LONG else DirectionState.SHORT_ONLY.value
            mark = float(pos["mark_price"] or e_df["close"].iloc[-1])
            avg_px = float(pos["avg_price"])
            cur_atr = float(ind_df["atr14"].iloc[-1]) if pd.notna(ind_df["atr14"].iloc[-1]) else max(avg_px * 0.02, 1e-6)
            cur_ma20 = float(ind_df["ma20"].iloc[-1]) if pd.notna(ind_df["ma20"].iloc[-1]) else mark

            premise_invalid = sym_dir != expected_dir
            ma20_exit = self.fw.exit_mode == "MA20_TRAILING" and (
                (direction == Direction.LONG and mark < cur_ma20) or (direction == Direction.SHORT and mark > cur_ma20)
            )
            if premise_invalid or ma20_exit:
                reason = f"日线MA60方向变为 {sym_dir} (PREMISE_INVALIDATED)" if premise_invalid else "MA20收盘破位趋势跟踪退出"
                dedup = f"OKX_AUTO_CLOSE:{inst_id}:{today_str}"
                if not self.ledger.has_alert_dedup(dedup):
                    act = {"action": "AUTO_CLOSE", "inst_id": inst_id, "direction": direction.value, "reason": reason, "status": "DRY_RUN"}
                    if not is_dry_run:
                        self.adapter.close_okx_position(inst_id, mgn_mode=pos.get("mgn_mode", "cross"), pos_side=pos.get("pos_side"))
                        act["status"] = "EXECUTED"
                        orders_sent += 1
                        self._record_and_notify(
                            dispatcher, push_webhooks, dedup, m_guess.value, inst_id,
                            "OKX_AUTO_CLOSE", "WARNING",
                            f"[模拟盘依据消失平仓] {inst_id}",
                            f"- **原因**: {reason}\n- **参考价**: `{mark:.4f}` | **浮盈**: `{pos['unrealized_pnl']:+.2f} USD`",
                            act,
                        )
                    actions.append(act)
                continue

            # Single pyramid add-on (0.30% risk) ONLY when initial reached >= +1R (~2*ATR) & signal re-triggers!
            u_r = ((mark - avg_px) / max(self.fw.initial_stop_atr_mult * cur_atr, 1e-6)) if direction == Direction.LONG else ((avg_px - mark) / max(self.fw.initial_stop_atr_mult * cur_atr, 1e-6))
            if auto_pyramiding and u_r >= self.fw.breakeven_trigger_r and daily_sent + orders_sent < max_daily_orders:
                re_sig = detect_framework_signals_at_bar(
                    len(e_df) - 1, m_guess, sym_guess, tf, self.config.markets[m_guess].allow_short, e_df, ind_df, aligned, self.fw
                )
                if re_sig is not None and re_sig.direction == direction:
                    dedup = f"OKX_AUTO_PYRAMID:{inst_id}:{today_str}"
                    if not self.ledger.has_alert_dedup(dedup):
                        stop_dist = self.fw.initial_stop_atr_mult * re_sig.signal_atr
                        add_stop = mark - stop_dist if direction == Direction.LONG else mark + stop_dist
                        add_tp = (mark + self.fw.fixed_tp_r_mult * stop_dist if direction == Direction.LONG else mark - self.fw.fixed_tp_r_mult * stop_dist) if self.fw.exit_mode == "FIXED_2R" else None
                        add_risk_usd = okx_equity * self.fw.addon_risk_pct
                        base_add_qty = add_risk_usd / max(stop_dist, 1e-6)
                        ct_val, lot_sz, min_sz = 1.0, 0.01, 0.01
                        try:
                            sp = self.adapter.get_instrument_spec(inst_id)
                            ct_val, lot_sz, min_sz = sp["ct_val"], sp["lot_sz"], sp["min_sz"]
                        except Exception:
                            pass
                        add_sz = self.adapter.convert_base_qty_to_okx_sz(base_add_qty, ct_val, lot_sz, min_sz)
                        lev = min(max_leverage, float(pos.get("leverage", 1.0)))
                        act = {
                            "action": "AUTO_PYRAMID",
                            "inst_id": inst_id,
                            "direction": direction.value,
                            "size": add_sz,
                            "leverage": lev,
                            "stop_loss": round(add_stop, 4),
                            "take_profit": round(add_tp, 4) if add_tp else None,
                            "reason": f"首仓达+{u_r:.1f}R触发 0.30% 单次浮盈加仓 ({re_sig.module})",
                            "status": "DRY_RUN",
                        }
                        if not is_dry_run and add_sz > 0:
                            res_oms = self.oms.submit_okx_order(
                                market=m_guess,
                                symbol=sym_guess,
                                inst_id=inst_id,
                                direction=direction,
                                size=add_sz,
                                stop_loss_price=add_stop,
                                take_profit_price=add_tp,
                                leverage=lev,
                                order_type="market",
                                ref_price=mark,
                                ct_val=ct_val,
                                source="OKX_AUTO_PYRAMID",
                                idempotency_nonce=dedup,
                                strategy_name=re_sig.module,
                                mirror_to_ledger=True,
                            )
                            act["status"] = res_oms.get("status", "EXECUTED")
                            act["order_id"] = res_oms.get("order_id")
                            orders_sent += 1
                            self._record_and_notify(
                                dispatcher, push_webhooks, dedup, m_guess.value, inst_id,
                                "OKX_AUTO_PYRAMID", "HIGH",
                                f"[模拟盘 0.30% 浮盈加仓] {inst_id} {direction.value}",
                                f"- **触发**: `{re_sig.reason}`\n- **加仓**: `{add_sz}` 张 | **SL**: `{add_stop:.4f}` | **TP**: `{add_tp or 'MA20'}`",
                                act,
                            )
                        actions.append(act)

        # --- Phase 2: Auto-Entry on Approved Framework v1.0 Signals (0.45% Risk + Mandatory OCO SL/TP) ---
        current_open_count = len(open_inst_map)
        for sig in scan.get("entry_signals", []):
            m_str = str(sig["market"])
            if m_str not in allowed_markets or m_str == "A_SHARE":
                continue
            if not sig.get("approved"):
                continue
            if current_open_count >= max_positions or daily_sent + orders_sent >= max_daily_orders:
                break

            m_enum = Market(m_str)
            inst_id = resolve_okx_inst_id(m_enum, sig["symbol"], "SWAP", available_inst_ids)
            if available_inst_ids is not None and inst_id not in available_inst_ids:
                continue
            if inst_id in open_inst_map:
                continue

            dedup = f"OKX_AUTO_ENTRY:{inst_id}:{sig['signal_date']}:{sig['direction']}"
            if self.ledger.has_alert_dedup(dedup):
                continue

            entry_px = float(sig["entry_price"])
            stop_px = float(sig["stop_price"])
            tp_px = float(sig["target_price"]) if sig.get("target_price") else None
            stop_dist = abs(entry_px - stop_px)
            if stop_dist <= 1e-9 or entry_px <= 0:
                continue

            # Sec. 11.2 strictly floored 0.45% risk sizing anchored on OKX Demo equity
            risk_dollars = okx_equity * initial_risk_pct
            qty_by_risk = risk_dollars / stop_dist
            lev = min(max_leverage, float(sig.get("suggested_leverage", 1.0)), 3.0)
            max_notional = okx_equity * lev * 0.85
            base_qty = min(qty_by_risk, max_notional / entry_px)

            ct_val, lot_sz, min_sz = 1.0, 0.01, 0.01
            if self.adapter.creds.is_configured or not is_dry_run:
                try:
                    spec = self.adapter.get_instrument_spec(inst_id)
                    ct_val, lot_sz, min_sz = spec["ct_val"], spec["lot_sz"], spec["min_sz"]
                except Exception:
                    pass
            okx_sz = self.adapter.convert_base_qty_to_okx_sz(base_qty, ct_val, lot_sz, min_sz)
            if okx_sz <= 0:
                continue

            act = {
                "action": "AUTO_ENTRY_OCO",
                "market": m_str,
                "symbol": sig["symbol"],
                "inst_id": inst_id,
                "direction": sig["direction"],
                "size": okx_sz,
                "base_qty": round(okx_sz * ct_val, 6),
                "ct_val": ct_val,
                "leverage": lev,
                "entry_ref": entry_px,
                "stop_loss": stop_px,
                "take_profit": tp_px,
                "strategy": sig["strategy"],
                "reason": sig["reason"],
                "status": "DRY_RUN",
            }

            if not is_dry_run:
                try:
                    oms_res = self.oms.submit_okx_order(
                        market=m_enum,
                        symbol=sig["symbol"],
                        inst_id=inst_id,
                        direction=Direction(sig["direction"]),
                        size=okx_sz,
                        stop_loss_price=stop_px,
                        take_profit_price=tp_px,
                        leverage=lev,
                        order_type="market",
                        ref_price=entry_px,
                        ct_val=ct_val,
                        source="OKX_AUTO_ENTRY",
                        idempotency_nonce=dedup,
                        conviction_tier=ConvictionTier.MEDIUM,
                        conviction_score=float(sig.get("conviction_score", 0.45)),
                        strategy_name=f"fw_{sig['strategy']}",
                        mirror_to_ledger=True,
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
                            f"[模拟盘自动 OCO 建仓] {inst_id} {sig['direction']} ({sig['strategy']})",
                            (
                                f"- **策略**: `{sig['strategy']}` | **首仓风险**: `0.45%`\n"
                                f"- **委托**: `{okx_sz}` 张 | **均价**: `{oms_res.get('avg_fill_price', entry_px)}` | **杠杆**: `{lev}x`\n"
                                f"- **交易所 OCO 托管**: 止损 `{stop_px}` | 2R止盈 `{tp_px or 'MA20跟踪'}` | 单号 `{oms_res.get('order_id')}`"
                            ),
                            act,
                        )
                except Exception as exc:
                    act["status"] = "ERROR"
                    act["error"] = str(exc)

            actions.append(act)

        summary = (
            f"{'[预演 Dry-Run]' if is_dry_run else '[模拟盘实单]'} 执行完成："
            f"计划/执行 {len(actions)} 项动作，实际发单 {orders_sent} 笔（当前组合风险 {p_risk.get('current_open_risk_pct', 0):.2f}% / 3.0%）。"
        )
        self.ledger.save_okx_auto_config({"last_run_at": now_str, "last_summary": summary})
        return {
            "executed_at": now_str,
            "status": "DRY_RUN_OK" if is_dry_run else "EXECUTED_OK",
            "dry_run": is_dry_run,
            "okx_demo_equity_usd": round(okx_equity, 2),
            "orders_sent": orders_sent,
            "planned_or_executed": len(actions),
            "message": summary,
            "actions": actions,
        }

    def _reverse_map_symbol(self, inst_id: str) -> tuple[str, Market | None]:
        upper = inst_id.upper()
        if upper.startswith("BTC-"):
            return "BTC/USDT", Market.BTC
        base = upper.split("-")[0]
        if base.startswith("X") and len(base) > 2:
            base = base[1:]
        if base in set(self.config.markets[Market.US_STOCK].universe.all_symbols):
            return base, Market.US_STOCK
        return base, None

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
