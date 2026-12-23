"""Independent maintenance-margin stress on the positions actually held by a backtest.

Each observation is one symbol/bar (isolated) or market/bar (cross). We do not
feed hypothetical liquidations back into the original strategy or infer a fill
from an OHLC extreme. A basket's adverse extremes need not occur simultaneously.
"""

import math
from collections import defaultdict
from dataclasses import dataclass, field

from quant_system.core.models import Direction, Market


@dataclass
class Scenario:
    mode: str
    leverage: int | None = None
    samples: int = 0
    gap: int = 0
    before_stop: int = 0
    failed_stop: int = 0
    incomplete: int = 0
    minimum_buffer_pct: float | None = None
    worst: dict | None = None
    examples: list[dict] = field(default_factory=list)

    def observe(self, ts, market, group, free_cash, mc):
        # Capture opening gaps before scheduled exits, intrabar exposures after entries.
        points = ["gap"] if group[0][2] is None else ["before_stop", "failed_stop"]
        amount = sum(
            l.entry_price * l.quantity * l.contract_multiplier for l, _, _ in group
        )
        collateral = (
            amount / self.leverage
            if self.leverage
            else free_cash + sum(l.margin_used for l, _, _ in group)
        )
        if not math.isfinite(collateral) or not amount > 0:
            raise ValueError("保证金或持仓名义金额无效")
        breached = False
        self.samples += 1
        for point in points:
            buffer = collateral
            total = 0.0
            for leg, op, extreme in group:
                long = leg.direction == Direction.LONG
                px = op if point == "gap" else extreme
                if point == "before_stop":
                    # Cap adverse move at first achievable stop fill, allowing gaps/slippage.
                    stop = leg.current_stop
                    slip = mc.slippage_bps / 10000
                    if long and extreme <= stop:
                        px = min(op, stop) * (1 - slip)
                    if not long and extreme >= stop:
                        px = max(op, stop) * (1 + slip)
                if not math.isfinite(px) or px <= 0:
                    raise ValueError("保证金压力测试行情无效")
                total += px * leg.quantity * leg.contract_multiplier
                buffer += leg.unrealized_pnl(px) - leg.funding_or_borrow_cost
            buffer -= total * (mc.maintenance_margin_rate + mc.commission_rate)
            pct = 100 * buffer / amount
            if not math.isfinite(pct):
                raise ValueError("无法计算保证金缺口")
            if (
                self.minimum_buffer_pct is None
                or pct < self.minimum_buffer_pct
                or (buffer <= 0 and not breached and len(self.examples) < 5)
            ):
                detail = {
                    "time": str(ts),
                    "market": market.value,
                    "symbols": sorted({l.symbol for l, _, _ in group}),
                    "phase": point,
                    "buffer_pct": round(pct, 5),
                    "buffer": round(buffer, 4),
                    "currency": mc.currency,
                }
                if self.minimum_buffer_pct is None or pct < self.minimum_buffer_pct:
                    self.minimum_buffer_pct = pct
                    self.worst = detail
                if buffer <= 0 and not breached and len(self.examples) < 5:
                    self.examples.append(detail)
            if buffer <= 0 and not breached:
                setattr(self, point, getattr(self, point) + 1)
                breached = True


class MarginProbe:
    def __init__(self, cfg):
        self.config = cfg
        self.scenarios = [
            Scenario("cross"),
            Scenario("isolated"),
            *(Scenario("isolated", k) for k in (5, 10, 15)),
        ]

    def check(self, ts, positions, bars, cash, *, opening):
        groups = defaultdict(list)
        missing = set()
        active = {m for m, _ in bars}
        for (market, symbol), legs in positions.items():
            if not legs or market == Market.A_SHARE or market not in active:
                continue
            mc = self.config.markets[market]
            prices = bars.get((market, symbol))
            if not prices or not 0 < mc.maintenance_margin_rate < 1:
                missing.add(market)
                for scenario in self.scenarios[1:]:
                    scenario.incomplete += 1
                continue
            op, low, high = prices
            group = [
                (
                    leg,
                    op,
                    None
                    if opening
                    else (low if leg.direction == Direction.LONG else high),
                )
                for leg in legs
            ]
            groups[market].extend(group)
            for scenario in self.scenarios[1:]:
                scenario.observe(ts, market, group, 0, mc)
        cross = self.scenarios[0]
        cross.incomplete += len(missing)
        for market, group in groups.items():
            if market not in missing:
                cross.observe(
                    ts, market, group, cash[market], self.config.markets[market]
                )
