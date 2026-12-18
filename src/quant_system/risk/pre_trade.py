"""Pre-Trade Order-Level Risk Gate (SEC Market Access style) + Global Kill Switch."""

from __future__ import annotations

from dataclasses import dataclass

from quant_system.core.config import AppConfig
from quant_system.core.models import Direction, Market
from quant_system.live.ledger import PortfolioLedger


@dataclass
class PreTradeCheckResult:
    passed: bool
    reason: str = ""


class PreTradeRiskGate:
    """Mandatory order-level gate evaluated before ANY exchange order submission."""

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
    ) -> PreTradeCheckResult:
        # 1. Global Kill Switch
        ks = self.ledger.get_kill_switch()
        if ks.get("active"):
            return PreTradeCheckResult(False, f"全局急停开关 (Kill Switch) 已开启: {ks.get('reason') or '禁止一切发单'}")

        # 2. Market eligibility & direction constraint
        m_cfg = self.config.markets[market]
        if direction == Direction.SHORT and not m_cfg.allow_short:
            return PreTradeCheckResult(False, f"{market.value} 严格禁止做空")

        # 3. Cooldown circuit breaker
        accts = {a["market"]: a for a in self.ledger.get_market_accounts()}
        if accts.get(market.value, {}).get("cooldown_until"):
            return PreTradeCheckResult(False, f"{market.value} 处于冷静期锁定 ({accts[market.value]['cooldown_until']})，禁止开新仓")

        # 4. Hard leverage ceiling & positive size/stop
        if leverage < 1.0 or leverage > m_cfg.max_leverage:
            return PreTradeCheckResult(False, f"杠杆 {leverage}x 超出 {market.value} 硬上限 {m_cfg.max_leverage}x")
        if size <= 0 or stop_loss_price <= 0:
            return PreTradeCheckResult(False, "下单数量与交易所止损价必须 > 0（禁止裸奔无止损下单）")

        # 5. Stop-loss directional geometry & fat-finger price deviation check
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

            # 6. Single-order notional hard cap
            est_notional = size * ct_val * anchor_px
            if est_notional > self.max_single_order_notional_usd:
                return PreTradeCheckResult(
                    False,
                    f"单笔名义金额 ${est_notional:,.0f} 超出事前风控上限 ${self.max_single_order_notional_usd:,.0f}",
                )

        # 7. Duplicate-order throttle (prevent double-click / retry spam within 60s)
        if self.ledger.has_recent_duplicate_oms_order(inst_id, direction.value, size, window_seconds=60):
            return PreTradeCheckResult(False, f"60 秒内检测到相同订单 ({inst_id} {direction.value} sz={size})，已防重拦截")

        return PreTradeCheckResult(True, "Pre-trade risk checks passed")
