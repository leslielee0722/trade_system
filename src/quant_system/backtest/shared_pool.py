"""7.1 research. One self-financing USDT book across three signal sources.

All amounts are USDT. This module does not connect to a venue or move funds.
"""

from dataclasses import dataclass
from math import floor, isfinite


@dataclass(frozen=True)
class Rule:
    capital: float
    trend: int
    breakout: int
    exit_ma: int
    width: float
    seats: int
    name_cap: float
    cost: float
    short: bool = False


RULES = {
    "US01": Rule(30000, 60, 20, 20, 2.0, 4, 0.25, 0.001),
    "CM01": Rule(20000, 90, 30, 30, 2.5, 2, 0.40, 0.001),
    "BTC01": Rule(15000, 120, 40, 40, 3.0, 1, 0.90, 0.0011, True),
}
TOTAL = sum(r.capital for r in RULES.values())


@dataclass
class Position:
    market: str
    symbol: str
    side: int
    qty: float
    initial: float
    entry: float
    distance: float
    stop: float
    mark: float
    stage: int = 0
    last_add: float = 0
    pending: bool = False
    cycle_net: float = 0.0

    @property
    def gross(self):
        return self.qty * self.mark

    @property
    def risk(self):
        return self.qty * max(0.0, self.side * (self.mark - self.stop))


class Book:
    """Settle price changes once on every mark. Never credit sale proceeds."""

    def __init__(self, markets, cost=1, fixed_risk=False, *, guard=False):
        if (
            not markets
            or not set(markets) <= RULES.keys()
            or len(set(markets)) != len(markets)
            or cost not in (1, 2)
        ):
            raise ValueError("Invalid USDT book")
        self.start = sum(RULES[m].capital for m in markets)
        self.pnl = dict.fromkeys(markets, 0.0)
        self.peak = self.start
        self.cost = cost
        self.fixed_risk = fixed_risk
        self.positions = {}
        self.events = []
        self.fees = self.carry = 0.0
        self.halt = False
        self.guard = guard
        self.market_peaks = {k: RULES[k].capital for k in markets}
        self.paused = set()
        self.funded_adds = False
        self.add_budget_cuts = 0

    @property
    def equity(self):
        return self.start + sum(self.pnl.values())

    def order_risk(self, market):
        basis = self.equity * (
            RULES[market].capital / self.start if self.fixed_risk else 1
        )
        return 0.02 * basis

    def market_reference(self, market):
        return RULES[market].capital + self.pnl[market]

    def permits_short(self, market):
        return RULES[market].short

    @property
    def gross(self):
        return sum(p.gross for p in self.positions.values())

    def mark(self, key, price):
        if not isfinite(price) or price <= 0:
            raise ValueError("Bad mark")
        p = self.positions[key]
        change = (price - p.mark) * p.side * p.qty
        self.pnl[p.market] += change
        p.cycle_net += change
        p.mark = price

    def fund(self, key, per_unit):
        if not isfinite(per_unit):
            raise ValueError("Invalid funding")
        p = self.positions[key]
        paid = p.qty * per_unit
        self.pnl[p.market] -= paid
        self.carry += paid
        p.cycle_net -= paid

    def _fill(self, date, p, action, qty):
        fees = qty * p.mark * RULES[p.market].cost * self.cost
        self.fees += fees
        p.cycle_net -= fees
        self.pnl[p.market] -= fees
        self.events.append(
            {
                "date": date,
                "market": p.market,
                "symbol": p.symbol,
                "side": p.side,
                "action": action,
                "quantity": qty,
                "price": p.mark,
                "fee": fees,
                "equity": self.equity,
                "gross": self.gross,
            }
        )

    def exit(self, date, key, reason):
        p = self.positions.pop(key)
        self._fill(date, p, reason, p.qty)

    def enter(
        self,
        date,
        key,
        side,
        price,
        close,
        atr,
        cap,
        step,
        minimum,
        min_value,
        *,
        addon=False,
    ):
        market, symbol = key
        if (
            market not in self.pnl
            or side not in (-1, 1)
            or (side < 0 and not self.permits_short(market))
        ):
            raise ValueError("Unsupported market or side")
        if (
            self.halt
            or market in self.paused
            or self.equity <= 0
            or not all(isfinite(z) and z > 0 for z in (price, close, atr, step))
            or not cap > 0
        ):
            return False
        r = RULES[market]
        p = self.positions.get(key)
        if addon != (p is not None) or side * (price - close) > atr:
            return False
        if p is None:
            if sum(k[0] == market for k in self.positions) >= r.seats:
                return False
            distance = atr * r.width
            if distance >= price:
                return False
            stop = price - side * distance
            limit = float("inf")
        else:
            if p.pending or p.stage >= 2 or side != p.side or p.mark != price:
                return False
            threshold = (p.stage + 1) * p.distance
            if min((close - p.entry) * side, (price - p.entry) * side) < threshold:
                return False
            lifted = p.entry + side * p.stage * p.distance
            stop = side * max(p.stop * side, lifted * side)
            distance = (price - stop) * side
            if distance <= 0:
                return False
            limit = min(
                p.initial / (2 ** (p.stage + 1)), p.last_add if p.stage else p.initial
            )
        used = sum(pos.risk for pos in self.positions.values() if pos is not p)
        if p:
            used += p.qty * distance
        risk = min(self.order_risk(market), 0.08 * self.equity - used)
        charge = r.cost * self.cost
        free = 0.98 * self.equity - self.gross
        name = r.name_cap * self.equity - (p.gross if p else 0.0)
        qty = min(
            limit,
            risk / (distance + 2 * price * charge),
            cap / price,
            free / (price * (1 + charge)),
            name / (price * (1 + charge)),
        )
        if p and self.funded_adds and qty > 0:
            # Net at the proposed stop, including an exit charge on existing units.
            available = p.cycle_net - p.qty * (distance + stop * charge)
            supported = max(0.0, available) / (distance + (price + stop) * charge)
            if floor(supported / step) < floor(qty / step):
                self.add_budget_cuts += 1
            qty = min(qty, supported)
        qty = floor(qty / step) * step
        if qty <= 0 or qty < minimum or price * qty < min_value:
            return False
        if p:
            p.stop = stop
            p.qty += qty
            p.stage += 1
            p.last_add = qty
        else:
            p = Position(market, symbol, side, qty, qty, price, distance, stop, price)
            self.positions[key] = p
        self._fill(date, p, "add" if addon else "open", qty)
        return True

    def settle(self):
        if self.guard:
            for market in self.pnl:
                value = self.market_reference(market)
                self.market_peaks[market] = max(value, self.market_peaks[market])
                if value <= 0.75 * self.market_peaks[market]:
                    self.paused.add(market)
        self.peak = max(self.peak, self.equity)
        if self.equity <= 0.75 * self.peak:
            self.halt = True
