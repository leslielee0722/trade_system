"""Pre-Trade Order-Level Risk Gate (SEC Market Access style) + Global Kill Switch + Safe Mode."""

from __future__ import annotations

import math
from dataclasses import dataclass

from quant_system.core.config import AppConfig
from quant_system.core.models import Direction, Market
from quant_system.live.ledger import PortfolioLedger
from quant_system.risk.unified_account_risk import evaluate_unified_account_and_market_risk


@dataclass
class PreTradeCheckResult:
    passed: bool
    reason: str = ""


class PreTradeRiskGate:
    """Mandatory order-level gate evaluated before ANY exchange OR manual order submission (P0-6)."""

    def __init__(
        self,
        config: AppConfig,
        ledger: PortfolioLedger,
        max_price_deviation_pct: float = 0.08,
        max_single_order_notional_usd: float = 100_000.0,
    ) -> None:
        self.config = config
        self.ledger = ledger
        self.max_price_deviation_pct = max_price_deviation_pct
        self.max_single_order_notional_usd = max_single_order_notional_usd

    def check_order(
        self,
        market: Market,
        inst_id: str,
        direction: Direction,
        size: float,
        leverage: float,
        stop_loss_price: float,
        ref_price: float | None = None,
        limit_price: float | None = None,
        ct_val: float = 1.0,
        *,
        symbol: str | None = None,
        is_addon: bool = False,
        check_exchange_env: bool = False,
        simulated: bool = True,
        check_duplicate: bool = True,
        exclude_intent_id: str | None = None,
    ) -> PreTradeCheckResult:
        # 0. P0-8 Environment Guardrail (blocks research profiles from touching exchanges / unsafe live params)
        if check_exchange_env:
            try:
                self.config.assert_exchange_allowed(simulated=simulated)
            except ValueError as exc:
                return PreTradeCheckResult(False, str(exc))

        # 1. P0-1 / F30 Unified System, Account & Per-Market Risk Halt Check
        sm = self.ledger.get_safe_mode()
        ks = self.ledger.get_kill_switch()
        m_halt = self.ledger.get_market_halt(market) if hasattr(self.ledger, "get_market_halt") else {"active": False, "reason": ""}
        accts = {a["market"]: a for a in self.ledger.get_market_accounts()}
        mkt_dd_ratio = float(accts.get(market.value, {}).get("drawdown_pct", 0.0) or 0.0) / 100.0
        g_hwm = self.ledger.get_global_hwm() if hasattr(self.ledger, "get_global_hwm") else {"drawdown_pct": 0.0}
        glob_dd_ratio = float(g_hwm.get("drawdown_pct", 0.0) or 0.0) / 100.0
        unified = evaluate_unified_account_and_market_risk(
            config=self.config,
            market=market,
            action="ADD_ON" if is_addon else "OPEN",
            market_dd_ratio=mkt_dd_ratio,
            global_dd_ratio=glob_dd_ratio,
            market_halt_active=bool(m_halt.get("active", False)),
            market_halt_reason=str(m_halt.get("reason") or ""),
            account_kill_switch_active=bool(ks.get("active", False)),
            account_kill_switch_reason=(
                f"全局急停开关 (Kill Switch / {ks.get('mode', 'BLOCK_NEW_ORDERS')}) 已开启: {ks.get('reason') or '禁止一切发单'}"
            ),
            safe_mode_active=bool(sm.get("safe_mode", False)),
            safe_mode_reason=f"安全模式拦截 ({sm.get('status')}): {sm.get('reason') or '请先完成对账并确认版本迁移'}",
        )
        if not unified.allowed:
            return PreTradeCheckResult(False, f"{unified.block_code}: {unified.block_reason}")

        # 3. P0-4 / P1-1 Pending Reconciliation & Unknown-Frozen Intent Lock on same symbol/inst_id
        for key in {k for k in (inst_id, symbol) if k}:
            if self.ledger.has_pending_reconciliation_order(key):
                return PreTradeCheckResult(
                    False,
                    f"{key} 存在待确认/未对账订单 (PENDING_RECONCILIATION)，对账完成前冻结该标的新发单！",
                )
        try:
            with self.ledger._connect() as conn:
                if exclude_intent_id:
                    frz = conn.execute(
                        """
                        SELECT intent_id, cl_ord_id, state FROM strategy_intents
                        WHERE inst_id = ? AND intent_id != ? AND state IN ('UNKNOWN_FROZEN', 'TIMEOUT_QUERY_FIRST', 'SENDING')
                        LIMIT 1
                        """,
                        (inst_id, exclude_intent_id),
                    ).fetchone()
                else:
                    frz = conn.execute(
                        """
                        SELECT intent_id, cl_ord_id, state FROM strategy_intents
                        WHERE inst_id = ? AND state IN ('UNKNOWN_FROZEN', 'TIMEOUT_QUERY_FIRST', 'SENDING')
                        LIMIT 1
                        """,
                        (inst_id,),
                    ).fetchone()
            if frz is not None:
                return PreTradeCheckResult(
                    False,
                    f"{inst_id} 存在未知/冻结意图 {frz['intent_id']} ({frz['cl_ord_id']} · {frz['state']})，禁止换号绕过对账确认！",
                )
        except Exception:
            pass

        # 4. Market eligibility & direction constraint
        m_cfg = self.config.markets[market]
        if direction == Direction.SHORT and not m_cfg.allow_short:
            return PreTradeCheckResult(False, f"{market.value} 严格禁止做空")

        # 5. Cooldown circuit breaker & max_open_positions market constraint (P1-8)
        if accts.get(market.value, {}).get("cooldown_until"):
            return PreTradeCheckResult(False, f"{market.value} 处于冷静期锁定 ({accts[market.value]['cooldown_until']})，禁止开仓和加仓")

        for pending in self.ledger.pending_exits():
            if pending["market"] == market.value and pending["symbol"].upper() == (symbol or inst_id).upper():
                return PreTradeCheckResult(False, f"{pending['symbol']} 存在未完成的退出，禁止增加风险")

        if not is_addon:
            open_in_mkt = self.ledger.list_positions(status="OPEN", market=market)
            existing_syms = {str(p["symbol"]).upper() for p in open_in_mkt}
            existing_syms.update(o["symbol"].upper() for o in self.ledger.list_pending_oms_orders()
                                 if o["market"] == market.value)
            sym_check = (symbol or inst_id).upper()
            if sym_check not in existing_syms and len(existing_syms) >= m_cfg.max_open_positions:
                return PreTradeCheckResult(
                    False,
                    f"{market.value} 已达最大同时持仓数上限 ({len(existing_syms)} / {m_cfg.max_open_positions})",
                )

        # 6. Hard leverage ceiling & positive size/stop
        values = (size, leverage, stop_loss_price, ct_val, ref_price, limit_price)
        if any(v is not None and not math.isfinite(v) for v in values) or ct_val <= 0:
            return PreTradeCheckResult(False, "无效交易参数或合约面值")
        if leverage < 1.0 or leverage > m_cfg.max_leverage:
            return PreTradeCheckResult(False, f"杠杆 {leverage}x 超出 {market.value} 硬上限 {m_cfg.max_leverage}x")
        if size <= 0 or stop_loss_price <= 0:
            return PreTradeCheckResult(False, "下单数量与止损价必须 > 0（禁止裸奔无止损下单）")

        # 7. Stop-loss directional geometry & fat-finger price deviation check
        anchor_px = limit_price or ref_price
        if anchor_px and anchor_px > 0:
            if direction == Direction.LONG and stop_loss_price >= anchor_px:
                return PreTradeCheckResult(False, f"做多止损价 ({stop_loss_price}) 必须低于入场参考价 ({anchor_px})")
            if direction == Direction.SHORT and stop_loss_price <= anchor_px:
                return PreTradeCheckResult(False, f"做空止损价 ({stop_loss_price}) 必须高于入场参考价 ({anchor_px})")

            if limit_price and ref_price and ref_price > 0:
                dev = abs(limit_price - ref_price) / ref_price
                if dev > self.max_price_deviation_pct:
                    return PreTradeCheckResult(
                        False,
                        f"限价偏离市价 {dev * 100:.1f}% 超过胖手指上限 {self.max_price_deviation_pct * 100:.0f}%",
                    )

            # 8. Single-order notional hard cap (USD equivalent)
            fx_to_usd = 1.0 / max(self.config.fx_to_base("USD"), 1e-6) if m_cfg.currency == "CNY" else 1.0
            est_notional_usd = size * ct_val * anchor_px * fx_to_usd
            if est_notional_usd > self.max_single_order_notional_usd:
                return PreTradeCheckResult(
                    False,
                    f"单笔名义金额 ${est_notional_usd:,.0f} 超出事前风控上限 ${self.max_single_order_notional_usd:,.0f}",
                )

        # 9. Duplicate-order throttle (prevent double-click / retry spam within 60s)
        if check_duplicate and self.ledger.has_recent_duplicate_oms_order(inst_id, direction.value, size, window_seconds=60):
            return PreTradeCheckResult(False, f"60 秒内检测到相同订单 ({inst_id} {direction.value} sz={size})，已防重拦截")

        return PreTradeCheckResult(True, "Pre-trade risk checks passed")
