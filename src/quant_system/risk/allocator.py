"""Real-Time Portfolio Risk Allocator & Reservation Book (P0-5).

Prevents concurrent multi-symbol signals from independently passing against stale
open-risk snapshots and collectively breaching portfolio or correlated market caps.

Tracks in base currency (CNY):
- open_position_risk: existing open positions' risk to current_stop
- pending_order_risk: OMS orders in SUBMITTED / PENDING_RECONCILIATION state
- reserved_risk: risk newly reserved by approved signals during the current scan/execution cycle
"""

from __future__ import annotations

from dataclasses import dataclass, field

from quant_system.core.models import Direction, Market


@dataclass(frozen=True)
class RiskAllocationDecision:
    approved: bool
    reason: str
    total_risk_after_pct: float
    available_risk_after_pct: float


@dataclass
class RiskReservationBook:
    total_equity_base: float
    max_portfolio_risk_pct: float
    max_correlated_us_risk_pct: float
    enable_correlated_us_cap: bool = True
    open_position_risk_base: float = 0.0
    pending_order_risk_base: float = 0.0
    us_long_risk_base: float = 0.0
    us_short_risk_base: float = 0.0
    reserved_risk_base: float = 0.0
    reservations: list[dict[str, float | str]] = field(default_factory=list)

    @property
    def equity_safe(self) -> float:
        return max(self.total_equity_base, 1e-9)

    @property
    def total_committed_risk_base(self) -> float:
        return self.open_position_risk_base + self.pending_order_risk_base + self.reserved_risk_base

    @property
    def total_committed_risk_pct(self) -> float:
        return (self.total_committed_risk_base / self.equity_safe) * 100.0

    @property
    def available_risk_pct(self) -> float:
        return max(0.0, self.max_portfolio_risk_pct * 100.0 - self.total_committed_risk_pct)

    def try_reserve(
        self,
        *,
        market: Market,
        symbol: str,
        direction: Direction,
        risk_base: float,
        estimated_cost_base: float = 0.0,
        high_conviction_boost: bool = False,
    ) -> RiskAllocationDecision:
        """Atomically check AND reserve risk + friction for a candidate signal/order."""
        need_base = max(0.0, risk_base) + max(0.0, estimated_cost_base)
        cap_mult = 1.25 if high_conviction_boost else 1.0
        port_cap_base = self.equity_safe * self.max_portfolio_risk_pct * cap_mult
        new_total_base = self.total_committed_risk_base + need_base
        new_total_pct = (new_total_base / self.equity_safe) * 100.0

        if new_total_base > port_cap_base + 1e-6:
            return RiskAllocationDecision(
                approved=False,
                reason=(
                    f"PORTFOLIO_RISK_CAP (已占+预留 {self.total_committed_risk_pct:.2f}% + "
                    f"本笔 {need_base / self.equity_safe * 100:.2f}% > {port_cap_base / self.equity_safe * 100:.1f}%)"
                ),
                total_risk_after_pct=round(self.total_committed_risk_pct, 3),
                available_risk_after_pct=round(self.available_risk_pct, 3),
            )

        if market == Market.US_STOCK and self.enable_correlated_us_cap:
            us_cap_base = self.equity_safe * self.max_correlated_us_risk_pct * cap_mult
            cur_dir_base = self.us_long_risk_base if direction == Direction.LONG else self.us_short_risk_base
            if cur_dir_base + need_base > us_cap_base + 1e-6:
                return RiskAllocationDecision(
                    approved=False,
                    reason=(
                        f"US_CORR_RISK_CAP (美股同向已占+预留 {cur_dir_base / self.equity_safe * 100:.2f}% + "
                        f"本笔 {need_base / self.equity_safe * 100:.2f}% > {us_cap_base / self.equity_safe * 100:.1f}%)"
                    ),
                    total_risk_after_pct=round(self.total_committed_risk_pct, 3),
                    available_risk_after_pct=round(self.available_risk_pct, 3),
                )

        # Commit reservation immediately so subsequent signals see reduced remaining budget
        self.reserved_risk_base += need_base
        if market == Market.US_STOCK:
            if direction == Direction.LONG:
                self.us_long_risk_base += need_base
            else:
                self.us_short_risk_base += need_base
        self.reservations.append(
            {
                "market": market.value,
                "symbol": symbol,
                "direction": direction.value,
                "reserved_base": round(need_base, 2),
                "reserved_pct": round(need_base / self.equity_safe * 100.0, 3),
            }
        )
        return RiskAllocationDecision(
            approved=True,
            reason="RESERVED",
            total_risk_after_pct=round(new_total_pct, 3),
            available_risk_after_pct=round(max(0.0, port_cap_base / self.equity_safe * 100.0 - new_total_pct), 3),
        )


def allocation_priority(signal) -> tuple[float, float, str, str]:
    """Rank only on known signal data. Market and symbol break score ties.

    For A-share signals carrying a validated S7 strength_score (RS60 + log10 turnover),
    rank primarily by strength_score mapped monotonically onto the 0-100 conviction scale
    (`50 + 10 * strength_score`), preserving exact within-A-share strength order while
    staying directly comparable to cross-market conviction scores.
    """
    conv = float(signal.conviction_score)
    strength = getattr(signal, "strength_score", None)
    if getattr(signal, "market", None) == Market.A_SHARE and strength is not None:
        primary = 50.0 + 10.0 * float(strength)
        return (-primary, -conv, signal.market.value, signal.symbol)
    return (-conv, -conv, signal.market.value, signal.symbol)


def strategy_leverage_cap(market, mc, fw, high_conviction: bool) -> float:
    if fw.tony_canonical_mode:
        return mc.max_leverage
    if market == Market.US_STOCK and mc.margin_annual_rate > 0:
        high_conviction = False
    return mc.max_leverage if high_conviction else min(mc.max_leverage, mc.normal_leverage_cap)


def excessive_gap(direction: Direction, price: float, close: float, atr: float, limit: float) -> bool:
    adverse = (price - close) if direction == Direction.LONG else (close - price)
    return limit > 0 and adverse > limit * max(atr, 0.0)
