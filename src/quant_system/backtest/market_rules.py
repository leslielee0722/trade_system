"""Market-specific execution friction, T+1/price-limit constraints, financing, and funding costs."""

from __future__ import annotations

from quant_system.core.config import MarketConfig
from quant_system.core.models import Direction, Position


def apply_slippage(price: float, side: str, slippage_bps: float) -> float:
    """Apply conservative slippage: buys fill higher, sells fill lower."""
    mult = slippage_bps / 10_000.0
    if side == "BUY":
        return price * (1.0 + mult)
    return price * (1.0 - mult)


def compute_trade_fee(notional: float, side: str, cfg: MarketConfig) -> float:
    """Commission + A-share sell stamp duty."""
    fee = notional * cfg.commission_rate
    if side == "SELL" and cfg.stamp_duty_sell_rate > 0:
        fee += notional * cfg.stamp_duty_sell_rate
    return fee


def is_limit_locked(bar_open: float, bar_high: float, bar_low: float, bar_close: float, prev_close: float, cfg: MarketConfig, side: str) -> bool:
    """Detect A-share one-tick locked limit-up (cannot buy) or limit-down (cannot sell)."""
    if cfg.price_limit_pct is None or prev_close <= 0:
        return False
    is_flat = abs(bar_high - bar_low) / max(bar_close, 1e-9) < 1e-4
    if not is_flat:
        return False
    ret = (bar_close - prev_close) / prev_close
    if side == "BUY" and ret >= cfg.price_limit_pct * 0.96:
        return True
    if side == "SELL" and ret <= -cfg.price_limit_pct * 0.96:
        return True
    return False


def compute_daily_carry_cost(pos: Position, mark_price: float, cfg: MarketConfig) -> float:
    """Daily margin interest (US stocks) or perpetual funding cost (BTC)."""
    cur_notional = pos.quantity * mark_price
    cost = 0.0
    # US stock margin / short borrow interest
    if cfg.margin_annual_rate > 0:
        borrowed = cur_notional if pos.direction == Direction.SHORT else max(0.0, cur_notional - pos.margin_used)
        cost += borrowed * (cfg.margin_annual_rate / 365.0)
    # BTC perpetual funding (3 intervals of 8h per day)
    if cfg.funding_rate_8h != 0:
        # Positive funding: longs pay, shorts receive (capped conservatively for shorts at 50% credit)
        daily_rate = cfg.funding_rate_8h * 3.0
        if pos.direction == Direction.LONG:
            cost += cur_notional * daily_rate
        else:
            cost -= cur_notional * daily_rate * 0.5
    return cost
