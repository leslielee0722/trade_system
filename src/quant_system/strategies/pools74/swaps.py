"""Forward port of 7.4's three frozen BTC variants. One account per comparison.

Only closed bars enter the strategy. Inputs and state are plain, auditable values.
This module has no connection to any venue, trading ledger or live account.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal, localcontext
from math import floor, isfinite

import numpy as np

from quant_system.backtest.shared_pool import RULES, Book, Position

U, C, B = MARKETS = tuple(RULES)
LABELS = {
    "wait": "10 日试仓，40 日确认",
    "once": "40 日突破，追加一次",
    "reference": "40 日突破，追加两次",
}
NAMES = {B: "BTC", U: "US_STOCK", C: "COMMODITY"}
MA = {B: (120, 40), C: (90, 30), U: (60, 20)}


@dataclass(frozen=True)
class Signal:
    market: str
    symbol: str
    close: float
    atr: float
    cap: float
    strength: float
    exit_line: float
    direct: int
    early: int = 0
    probe_line: float = 0.0
    vote: int = 0

    @property
    def key(self):
        return self.market, self.symbol

    def direction(self, plan):
        return self.direct or (self.early if plan == "wait" else 0)


@dataclass(frozen=True)
class Quote:
    opening: float
    high: float
    low: float
    close: float
    volume: float
    step: float
    minimum: float
    funding: float = 0.0
    min_value: float = 0.0

    def __post_init__(self):
        if (
            not all(isfinite(v) for v in vars(self).values())
            or min(self.low, self.step, self.minimum) <= 0
            or min(self.volume, self.min_value) < 0
            or not self.low
            <= min(self.opening, self.close)
            <= max(self.opening, self.close)
            <= self.high
        ):
            raise ValueError("Invalid hourly quote")


def signal(market, symbol, history):
    """Prior 10/30/40 highs and lows exclude the close used to decide."""
    trend, finish = MA[market]
    if len(history) < trend:
        return None
    if not history.index.is_monotonic_increasing or history.index.has_duplicates:
        raise ValueError("Unordered session series")
    values = history.iloc[-trend:][
        ["high", "low", "close", "turnover", "open"]
    ].to_numpy(dtype=float)
    hi, lo, cl, amount, op = values.T
    if (
        not np.isfinite(values).all()
        or np.any(lo <= 0)
        or np.any(hi < np.maximum(cl, op))
        or np.any(lo > np.minimum(cl, op))
        or np.any(amount < 0)
    ):
        raise ValueError("Invalid daily quote")
    atr = float(
        np.mean(np.maximum(hi[-14:], cl[-15:-1]) - np.minimum(lo[-14:], cl[-15:-1]))
    )
    close = float(cl[-1])
    cap = float(np.median(amount[-20:])) * 0.005
    score = (close - float(cl.mean())) / atr if atr > 0 else 0.0
    direct = early = 0
    if atr > 0 and cap > 0 and amount[-1] > 0:
        if market == U:
            direct = int(
                score > 0 and close > cl[-10:].mean() and cl[-2] <= cl[-11:-1].mean()
            )
        else:

            def breakout(n):
                if score > 0 and close > hi[-n - 1 : -1].max():
                    return 1
                if score < 0 and close < lo[-n - 1 : -1].min():
                    return -1
                return 0

            direct = breakout(40 if market == B else 30)
            if market == B and not direct:
                early = breakout(10)
    line = 0.0
    if early:
        line = float(hi[-11:-1].max() if early > 0 else lo[-11:-1].min())
    vote = 0
    stamp = history.index[-1]
    if (
        market == C
        and len(history) >= 91
        and hasattr(stamp, "weekday")
        and stamp.weekday() == 2
        and stamp.day <= 7
        and atr > 0
        and cap > 0
        and amount[-1] > 0
    ):
        anchor = float(history.iloc[-91]["close"])
        if isfinite(anchor) and anchor > 0:
            count = int(np.sign(np.diff(np.r_[anchor, cl])).sum())
            if count * score > 0:
                vote = count
    return Signal(
        market,
        symbol,
        close,
        atr,
        cap,
        score,
        float(cl[-finish:].mean()),
        direct,
        early,
        line,
        vote,
    )


def addition_quantity(size: float, step: float) -> float:
    """Round a positive BTC add down in quoted decimal units.

    Do not add an epsilon: a budget immediately below one lot must stay below
    one lot. A prior fill can itself be the cap, e.g. 0.6786 at step 0.0001.
    """
    if not isfinite(size) or not isfinite(step) or step <= 0:
        raise ValueError("Invalid BTC addition size or step")
    if size < step:
        return 0.0
    raw, lot = Decimal(str(size)), Decimal(str(step))
    with localcontext() as ctx:
        # The quotient must fit even for small decimal increments. The product
        # is exact before serialization to the float used by the shadow book.
        ctx.prec = max(34, raw.adjusted() - lot.adjusted() + 20)
        return float((raw // lot) * lot)


class Pool(Book):
    """One self-financing 65,000 USDT simulation with BTC-only pyramiding."""

    def __init__(self, plan, cost=1):
        if plan not in LABELS:
            raise ValueError("Unknown comparison")
        super().__init__(MARKETS, cost)
        self.plan = plan
        self.probe = False
        self.confirmed = False
        self.trim = 0.0
        self.blocked = set()
        self.hour = -1
        self.last_fills = []

    def permits_short(self, market):
        return market in (C, B)

    def order_risk(self, market):
        if market == B:
            return self.equity * (0.015 if self.probe and not self.confirmed else 0.03)
        return super().order_risk(market) / RULES[market].seats

    def exit(self, date, key, reason):
        super().exit(date, key, reason)
        self.blocked.add(key)
        if key[0] == B:
            self.probe = self.confirmed = False
            self.trim = 0.0

    def _fill(self, date, p, action, qty):
        super()._fill(date, p, action, qty)
        self.events[-1].update(
            hour=self.hour,
            stage=p.stage,
            stop=p.stop,
            probe=self.probe and p.market == B,
        )
        self.last_fills.append(self.events[-1])
        self.last_fills = self.last_fills[-20:]

    def _trim(self, date, p, q):
        target = min(p.qty - q.minimum, self.trim)
        self.trim = 0.0
        qty = floor(target / q.step) * q.step
        if qty >= q.minimum and min(qty, p.qty - qty) * q.opening >= q.min_value:
            self.mark((B, p.symbol), q.opening)
            p.qty -= qty
            self._fill(date, p, "trim", qty)
            self.blocked.add((B, p.symbol))

    def _qualifies(self, p, s, price):
        return (
            p.market == B
            and not p.pending
            and p.cycle_net > 0
            and (not self.probe or self.confirmed)
            and p.stage < (1 if self.plan == "once" else 2)
            and min((s.close - p.entry) * p.side, (price - p.entry) * p.side)
            >= (p.stage + 1) * p.distance
        )

    _addition_quantity = staticmethod(addition_quantity)

    def _add(self, date, p, s, q):
        price = q.opening
        if (
            not self._qualifies(p, s, price)
            or p.side * (price - s.close) > s.atr
            or s.atr <= 0
            or s.cap <= 0
            or self.halt
            or s.key in self.blocked
        ):
            return
        stop = p.side * max(p.side * p.stop, p.side * p.entry + p.stage * p.distance)
        distance = (price - stop) * p.side
        if distance <= 0:
            return
        used = (
            sum(other.risk for other in self.positions.values() if other is not p)
            + p.qty * distance
        )
        risk = min(self.order_risk(B), 0.08 * self.equity - used)
        room = min(
            0.98 * self.equity - self.gross, RULES[B].name_cap * self.equity - p.gross
        )
        fee = self.cost * RULES[B].cost
        limit = p.initial * (2 if self.probe else 1)
        if p.stage:
            limit = min(limit, p.last_add)
        size = min(
            limit,
            risk / (distance + 2 * price * fee),
            s.cap / price,
            room / (price * (1 + fee)),
        )
        qty = self._addition_quantity(size, q.step)
        # Gross price appreciation can be consumed by settled funding and fees.
        # Never modify the protective stop or stage on a refused addition.
        if (
            qty <= 0
            or qty < q.minimum
            or qty * price < q.min_value
            or p.cycle_net <= qty * price * fee
        ):
            return
        p.qty += qty
        p.stop = stop
        p.last_add = qty
        p.stage += 1
        self._fill(date, p, "add", qty)

    def _allocate(self, date, prior, quotes):
        queue = []
        for key, s in prior.items():
            side = s.direction(self.plan)
            if side:
                queue.append((-side * s.strength, key, side, False))
        for key, p in sorted(
            self.positions.items(), key=lambda item: MARKETS.index(item[0][0])
        ):
            q = quotes[key]
            s = prior[key]
            if p.market == B and self.probe and s.direct == p.side and not p.pending:
                self.confirmed = True
            if not q.volume:
                # A protective cut is still due at the next tradable hour.
                continue
            if (
                self.trim
                and p.market == B
                and not (self.halt or p.pending)
                and (q.opening - p.stop) * p.side > 0
            ):
                self._trim(date, p, q)
            self.mark(key, q.opening)
            if self.halt or p.pending or (q.opening - p.stop) * p.side <= 0:
                self.exit(
                    date, key, "halt" if self.halt else "signal" if p.pending else "gap"
                )
            elif self._qualifies(p, s, q.opening):
                queue.append((-s.strength * p.side, key, p.side, True))
        if self.halt:
            return
        for _, key, side, addon in sorted(queue):
            if key in self.blocked or (key in self.positions) != addon:
                continue
            s = prior[key]
            q = quotes[key]
            if not q.volume:
                continue
            if addon:
                self._add(date, self.positions[key], s, q)
                continue
            if s.market == B:
                self.probe = not s.direct
                self.confirmed = False
            accepted = self.enter(
                date,
                key,
                side,
                q.opening,
                s.close,
                s.atr,
                s.cap,
                q.step,
                q.minimum,
                q.min_value,
            )
            if s.market == B and not accepted:
                self.probe = False

    def process(self, date, hour, prior, quotes):
        """Process one completed UTC hour. Settle old quantity before changing it."""
        if not 0 <= hour <= 23:
            raise ValueError("Invalid hour")
        self.hour = hour
        if hour == 0:
            self.blocked.clear()
        for key, p in self.positions.items():
            rate = quotes[key].funding * p.side
            self.fund(key, rate * self.cost if rate > 0 else rate)
        if hour == 1:
            for key in self.positions:
                if quotes[key].volume:
                    self.mark(key, quotes[key].opening)
            self._allocate(date, prior, quotes)
        exits = []
        for key, p in self.positions.items():
            q = quotes[key]
            if q.volume:
                extreme = q.low if p.side == 1 else q.high
                if hour >= 1 and (self.halt or p.pending):
                    exits.append((0, key, q.opening, "halt" if self.halt else "signal"))
                    continue
                if (
                    hour > 1
                    and self.trim
                    and p.market == B
                    and (q.opening - p.stop) * p.side > 0
                ):
                    # Funding above was for the old quantity. Full exits and
                    # opening gaps take precedence, then check the remaining
                    # quantity against this hour's adverse extreme.
                    self._trim(date, p, q)
                if (extreme - p.stop) * p.side <= 0:
                    gap = (q.opening - p.stop) * p.side <= 0
                    exits.append(
                        (
                            int(not gap),
                            key,
                            q.opening if gap else p.stop,
                            "gap" if gap else "stop",
                        )
                    )
        for _, key, price, reason in sorted(exits):
            self.mark(key, price)
            self.exit(date, key, reason)
        for key in self.positions:
            self.mark(key, quotes[key].close)
        self.check()

    def close(self, signals):
        """After the final hour, ratchet stops and schedule the next tradable exit."""
        self.trim = 0.0
        for key, p in self.positions.items():
            s = signals[key]
            self.mark(key, s.close)
            p.pending = (
                p.pending
                or p.side * (p.mark - p.stop) <= 0
                or p.side * (p.mark - s.exit_line) < 0
            )
            distance = (6 if p.market == B else RULES[p.market].width) * s.atr
            p.stop = p.side * max(p.side * p.stop, p.side * p.mark - distance)
        for p in self.positions.values():
            if p.market == B and not p.pending and p.risk > self.equity * 0.10:
                self.trim = p.qty - self.equity * 0.08 / abs(p.mark - p.stop)
        self.settle()
        self.check()

    def check(self):
        if not (
            isfinite(self.equity)
            and self.equity > 0
            and isfinite(self.gross)
            and self.peak >= self.start
        ):
            raise ValueError("Invalid simulated equity")
        for key, p in self.positions.items():
            if (
                key != (p.market, p.symbol)
                or p.side not in (-1, 1)
                or (p.side == -1 and not self.permits_short(p.market))
                or not all(
                    isfinite(v) and v > 0
                    for v in (p.initial, p.qty, p.mark, p.entry, p.distance)
                )
                or not isfinite(p.stop)
                or p.stage not in (0, 1, 2)
            ):
                raise ValueError("Position mismatch")

    def dump(self):
        self.check()
        return {
            "plan": self.plan,
            "cost": self.cost,
            "pnl": self.pnl.copy(),
            "peak": self.peak,
            "fees": self.fees,
            "carry": self.carry,
            "halt": self.halt,
            "probe": self.probe,
            "confirmed": self.confirmed,
            "trim": self.trim,
            "positions": [asdict(p) for p in self.positions.values()],
            "blocked": sorted(self.blocked),
            "last_fills": self.last_fills.copy(),
        }

    @classmethod
    def restore(cls, record):
        obj = cls(record["plan"], record["cost"])
        if set(record["pnl"]) != set(MARKETS):
            raise ValueError("Mixed capital pools")
        for k in (
            "pnl",
            "peak",
            "fees",
            "carry",
            "halt",
            "probe",
            "confirmed",
            "trim",
            "last_fills",
        ):
            value = record[k]
            setattr(obj, k, value.copy() if isinstance(value, (dict, list)) else value)
        for item in record["positions"]:
            p = Position(**item)
            if (p.market, p.symbol) in obj.positions or p.market not in obj.pnl:
                raise ValueError("Invalid position key")
            obj.positions[p.market, p.symbol] = p
        obj.blocked = {tuple(k) for k in record["blocked"]}
        obj.check()
        return obj
