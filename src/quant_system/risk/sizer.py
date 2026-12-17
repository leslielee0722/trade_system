"""Kaufman volatility-normalized position sizing, equity-tiered leverage decay, and liquidation safety."""

from __future__ import annotations

from dataclasses import dataclass

from quant_system.core.config import MarketConfig, RiskConfig, ScoringConfig
from quant_system.core.models import ConvictionTier, Direction, Position, RegimeState


@dataclass
class SizingPlan:
    approved: bool
    quantity: float
    notional: float
    margin_required: float
    leverage: float
    liquidation_price: float | None
    reason: str = ""


class VolatilityPositionSizer:
    """Computes safe probe and pyramiding add-on sizes anchored on stop-loss risk ('以损定仓')."""

    def __init__(self, risk_cfg: RiskConfig, scoring_cfg: ScoringConfig) -> None:
        self.risk_cfg = risk_cfg
        self.scoring_cfg = scoring_cfg

    def equity_leverage_cap(self, active_equity: float, initial_capital: float, market_cap: float) -> float:
        """BitKing compounding principle: as equity grows multiples larger, automatically reduce max leverage."""
        if not self.risk_cfg.enable_equity_leverage_decay or not self.risk_cfg.equity_leverage_tiers:
            return market_cap
        multiple = active_equity / max(initial_capital, 1e-9)
        cap = market_cap
        for tier in sorted(self.risk_cfg.equity_leverage_tiers, key=lambda t: t.min_multiple):
            if multiple >= tier.min_multiple:
                cap = min(market_cap, tier.leverage_cap)
        return max(1.0, cap)

    @staticmethod
    def estimate_liquidation_price(
        entry_price: float,
        direction: Direction,
        leverage: float,
        maintenance_margin_rate: float,
    ) -> float | None:
        if leverage <= 1.0:
            return None
        mmr = max(0.01, maintenance_margin_rate)
        if direction == Direction.LONG:
            return max(0.0, entry_price * (1.0 - (1.0 / leverage) + mmr))
        return entry_price * (1.0 + (1.0 / leverage) - mmr)

    def size_initial_entry(
        self,
        market_cfg: MarketConfig,
        tier: ConvictionTier,
        direction: Direction,
        entry_price: float,
        stop_price: float,
        active_equity: float,
        free_cash: float,
        initial_capital: float,
        regime: RegimeState,
        retry_multiplier: float = 1.0,
        bar_amplitude_pct: float = 0.0,
    ) -> SizingPlan:
        action = self.scoring_cfg.tier_actions[tier]
        if not action.trade_enabled:
            return SizingPlan(False, 0.0, 0.0, 0.0, 0.0, None, f"Tier {tier.value} trading disabled")

        stop_dist = abs(entry_price - stop_price)
        if stop_dist <= 1e-9 or entry_price <= 0 or active_equity <= 0 or free_cash <= 0:
            return SizingPlan(False, 0.0, 0.0, 0.0, 0.0, None, "Invalid price/stop/equity")

        # Enforce per-market minimum conviction tier for shorting (e.g. US equities require HIGH bear conviction)
        tier_rank = {ConvictionTier.LOW: 0, ConvictionTier.MEDIUM: 1, ConvictionTier.HIGH: 2}
        if direction == Direction.SHORT and tier_rank[tier] < tier_rank[market_cfg.short_min_tier]:
            return SizingPlan(
                False, 0.0, 0.0, 0.0, 0.0, None,
                f"Short requires >= {market_cfg.short_min_tier.value} tier in {market_cfg.benchmark}",
            )

        # Effective max leverage considering market rule, tier limit, equity decay, and high-amplitude cut (老恶魔高波动降杠杆)
        eq_cap = self.equity_leverage_cap(active_equity, initial_capital, market_cfg.max_leverage)
        tier_max_lev = min(market_cfg.max_leverage, action.max_leverage, eq_cap)
        if self.risk_cfg.enable_volatility_leverage_cut and bar_amplitude_pct > 0:
            amp_thresh = (
                self.risk_cfg.high_amplitude_threshold_crypto
                if market_cfg.currency == "USDT"
                else self.risk_cfg.high_amplitude_threshold_equity
            )
            if bar_amplitude_pct >= amp_thresh:
                tier_max_lev = max(1.0, tier_max_lev * self.risk_cfg.high_amplitude_leverage_mult)

        # Constitutional rule: Initial entry never jumps straight to 5x!
        # Probe starts conservative (<= normal_leverage_cap and <= 2.0x); higher leverage unlocked only via pyramiding.
        initial_lev_cap = min(tier_max_lev, market_cfg.normal_leverage_cap, 2.0)

        # Risk-based sizing ('以损定仓')
        risk_budget = active_equity * action.risk_per_trade_pct * regime.valuation_size_mult * retry_multiplier
        # Scale initial probe risk for HIGH tier so full risk budget unfolds across probe + add-ons
        probe_risk_budget = risk_budget * (0.65 if action.allow_pyramiding else 1.0)
        qty_by_risk = probe_risk_budget / stop_dist

        # Capital / margin cap for this entry tranche (respects single-asset sub-accounts like BTC)
        scaled_target_pct = min(0.85, action.target_position_pct * market_cfg.position_budget_multiplier)
        target_margin_pct = scaled_target_pct * action.probe_fraction * regime.valuation_size_mult
        max_margin_for_tranche = min(free_cash * 0.95, active_equity * target_margin_pct)
        max_notional = max_margin_for_tranche * initial_lev_cap

        raw_notional = min(qty_by_risk * entry_price, max_notional)
        if raw_notional <= 1e-6:
            return SizingPlan(False, 0.0, 0.0, 0.0, 0.0, None, "Insufficient free margin")

        # Compute actual leverage needed on allocated margin
        margin_used = min(max_margin_for_tranche, raw_notional)
        if margin_used <= 1e-6:
            return SizingPlan(False, 0.0, 0.0, 0.0, 0.0, None, "Zero margin allocated")
        actual_lev = max(1.0, raw_notional / margin_used)
        actual_lev = min(actual_lev, initial_lev_cap)

        # Verify stop-loss sits safely inside liquidation boundary
        liq = self.estimate_liquidation_price(entry_price, direction, actual_lev, market_cfg.maintenance_margin_rate)
        if liq is not None:
            buf = self.risk_cfg.liquidation_safety_buffer
            if direction == Direction.LONG and stop_price <= liq * (1.0 + buf * 0.1):
                actual_lev = 1.0
                liq = None
                raw_notional = min(raw_notional, margin_used)
            elif direction == Direction.SHORT and stop_price >= liq * (1.0 - buf * 0.1):
                actual_lev = 1.0
                liq = None
                raw_notional = min(raw_notional, margin_used)

        qty = raw_notional / entry_price
        margin_req = raw_notional / actual_lev
        return SizingPlan(True, qty, raw_notional, margin_req, actual_lev, liq, "Approved initial entry")

    def size_pyramiding_add(
        self,
        position: Position,
        market_cfg: MarketConfig,
        add_price: float,
        add_stop_price: float,
        active_equity: float,
        free_cash: float,
        initial_capital: float,
    ) -> SizingPlan:
        """Size a floating-profit pyramiding add-on (strictly forbidden when in loss!)."""
        action = self.scoring_cfg.tier_actions[position.conviction.tier]
        if not action.allow_pyramiding:
            return SizingPlan(False, 0.0, 0.0, 0.0, position.leverage, None, "Tier forbids pyramiding")
        if position.adds_count >= self.risk_cfg.pyramiding_max_adds:
            return SizingPlan(False, 0.0, 0.0, 0.0, position.leverage, None, "Max pyramiding adds reached")

        # Constitutional guardrail: NEVER add to a losing position!
        if position.unrealized_pnl(add_price) <= 0:
            return SizingPlan(False, 0.0, 0.0, 0.0, position.leverage, None, "Forbidden: unrealized PnL <= 0")
        if position.unrealized_atr(add_price) < self.risk_cfg.pyramiding_min_profit_atr:
            return SizingPlan(False, 0.0, 0.0, 0.0, position.leverage, None, "Profit < min pyramiding ATR threshold")

        eq_cap = self.equity_leverage_cap(active_equity, initial_capital, market_cfg.max_leverage)
        allowed_max_lev = min(market_cfg.max_leverage, action.max_leverage, eq_cap)
        if self.risk_cfg.pyramiding_cap_at_initial_leverage and position.tranches:
            init_lev = position.tranches[0].notional / max(position.tranches[0].margin_used, 1e-6)
            allowed_max_lev = min(allowed_max_lev, max(1.0, init_lev))

        # BitKing rule: single add-on quantity <= pyramiding_max_add_ratio (1.0x) of initial base quantity
        max_add_qty_by_base = position.initial_quantity * self.risk_cfg.pyramiding_max_add_ratio

        # Also size by independent add-on stop risk
        stop_dist = max(abs(add_price - add_stop_price), position.entry_atr * 0.8, 1e-9)
        add_risk_budget = active_equity * (action.risk_per_trade_pct * 0.75)
        qty_by_risk = add_risk_budget / stop_dist

        # Max total notional allowed for this position under target_position_pct * allowed_max_lev
        scaled_target_pct = min(0.90, action.target_position_pct * market_cfg.position_budget_multiplier)
        max_pos_margin = active_equity * scaled_target_pct
        max_pos_notional = max_pos_margin * allowed_max_lev
        cur_notional = position.quantity * add_price
        headroom_notional = max(0.0, max_pos_notional - cur_notional)

        add_qty = min(max_add_qty_by_base, qty_by_risk, headroom_notional / add_price)
        if add_qty <= 1e-8:
            return SizingPlan(False, 0.0, 0.0, 0.0, position.leverage, None, "No notional headroom for add-on")

        add_notional = add_qty * add_price
        # Additional margin needed (can also reuse part of unrealized profit headroom safely, bounded by free_cash)
        new_total_notional = cur_notional + add_notional
        # Keep margin allocated up to max_pos_margin while respecting free_cash
        desired_extra_margin = max(0.0, min(free_cash * 0.90, max_pos_margin - position.margin_used, add_notional / max(1.0, allowed_max_lev * 0.6)))
        new_total_margin = position.margin_used + desired_extra_margin
        if new_total_margin <= 1e-6:
            return SizingPlan(False, 0.0, 0.0, 0.0, position.leverage, None, "Zero margin for add-on")

        new_leverage = new_total_notional / new_total_margin
        if new_leverage > allowed_max_lev:
            # Trim add_notional so resulting leverage never exceeds allowed_max_lev
            max_allowed_add_notional = max(0.0, new_total_margin * allowed_max_lev - cur_notional)
            if max_allowed_add_notional <= 1e-6:
                return SizingPlan(False, 0.0, 0.0, 0.0, position.leverage, None, "Leverage ceiling reached")
            add_notional = max_allowed_add_notional
            add_qty = add_notional / add_price
            new_leverage = (cur_notional + add_notional) / new_total_margin

        # Check new average entry & liquidation safety buffer
        new_qty = position.quantity + add_qty
        new_avg = (position.avg_entry_price * position.quantity + add_price * add_qty) / new_qty
        liq = self.estimate_liquidation_price(new_avg, position.direction, new_leverage, market_cfg.maintenance_margin_rate)
        if liq is not None:
            if position.direction == Direction.LONG and add_stop_price <= liq * 1.03:
                return SizingPlan(False, 0.0, 0.0, 0.0, new_leverage, liq, "Add-on breaches liquidation safety cushion")
            if position.direction == Direction.SHORT and add_stop_price >= liq * 0.97:
                return SizingPlan(False, 0.0, 0.0, 0.0, new_leverage, liq, "Add-on breaches liquidation safety cushion")

        return SizingPlan(True, add_qty, add_notional, desired_extra_margin, new_leverage, liq, "Approved pyramiding add-on")
