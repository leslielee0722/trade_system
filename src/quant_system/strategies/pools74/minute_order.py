"""BTC parent orders sized before each child sees its execution minute."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from hashlib import sha256
from math import floor, isfinite

from .minute_tape import Bar, corridor, require
from .swaps import addition_quantity


@dataclass(frozen=True, slots=True)
class Intent:
    """The opening registration, before the competing non-BTC reservations."""

    side: int
    equity: float
    gross: float
    risk: float
    rate: float
    fee: float
    cap: float
    atr: float
    close: float
    opening: float
    step: float
    minimum: float
    min_value: float
    stage: int = 0
    held: float = 0.0
    held_stop: float = 0.0
    prior_net: float = 0.0
    limit: float = 0.0
    hurdle: float = 0.0
    raised_stop: float = 0.0

    def __post_init__(self):
        require(
            type(self.stage) is int
            and self.stage in (0, 1, 2)
            and type(self.side) is int
            and self.side in (-1, 1)
            and all(
                type(v) in (int, float) and isfinite(v) for v in asdict(self).values()
            )
            and min(
                self.equity,
                self.rate,
                self.fee,
                self.cap,
                self.atr,
                self.close,
                self.opening,
                self.step,
                self.minimum,
            )
            > 0
            and min(self.gross, self.risk, self.held, self.min_value) >= 0
            and self.rate in (0.015, 0.0225, 0.03, 0.045)
            and (self.stage == 0) == (self.held == 0),
            "Invalid BTC order",
        )
        if self.stage:
            require(
                self.rate == 0.03
                and self.limit > 0
                and self.prior_net > 0
                and (self.raised_stop - self.held_stop) * self.side >= -1e-9
                and min(
                    self.side * (x - self.hurdle) for x in (self.opening, self.close)
                )
                >= -1e-8,
                "Unconfirmed BTC addition",
            )

    def quantity(
        self, price, *, reserve=0.0, reserve_fee=0.0, reserve_risk=0.0, ceiling=None
    ):
        """No quote, high, low, or volume from the execution minute enters the limit."""
        s = self.side
        if s * (price - self.close) > self.atr or (
            self.stage and s * (price - self.hurdle) < -1e-10
        ):
            return 0.0
        distance = (price - self.raised_stop) * s if self.stage else 3 * self.atr
        if distance <= 0 or (not self.stage and distance >= price):
            return 0.0
        change = s * self.held * (price - self.opening)
        equity = self.equity + change - reserve_fee
        risk = min(
            equity * self.rate,
            0.08 * equity - self.risk - reserve_risk - self.held * distance,
        )
        gross = self.gross + reserve + self.held * price
        cash = min(0.98 * equity - gross, 0.9 * equity - self.held * price)
        size = min(
            risk / (distance + 2 * price * self.fee),
            self.cap / price,
            cash / (price * (1 + self.fee)),
        )
        if self.stage:
            size = min(size, self.limit)
        if ceiling is not None:
            # Do not turn a previously registered exact lot into a lower lot by re-rounding it.
            size = min(size, ceiling + 0.25 * self.step)
        qty = (
            addition_quantity(size, self.step)
            if self.stage
            else max(0, floor(size / self.step)) * self.step
        )
        if qty < self.minimum or qty * price < self.min_value:
            return 0.0
        if self.stage and self.prior_net + change <= qty * price * self.fee:
            return 0.0
        return qty


@dataclass(frozen=True, slots=True)
class Reserve:
    gross: float = 0.0
    fee: float = 0.0
    risk: float = 0.0
    count: int = 0

    def __post_init__(self):
        require(
            type(self.count) is int
            and self.count >= 0
            and all(isfinite(n) and n >= 0 for n in (self.gross, self.fee, self.risk))
            and (
                (self.count == 0 and self.gross == self.fee == self.risk == 0)
                or (self.count > 0 and min(self.gross, self.fee, self.risk) > 0)
            ),
            "Invalid competing orders",
        )


class Children:
    """Private, proportional ledger for one parent. Never mark competing orders filled."""

    def __init__(self, intent, reserve):
        self.i = intent
        self.r = reserve
        self.size = 0.0
        self.notional = 0.0
        self.stop = None
        self.pieces = []
        self.registered = intent.quantity(intent.opening)
        require(self.registered > 0, "Empty registration")

    def balances(self, price):
        i = self.i
        delta = (
            i.side * (i.held * (price - i.opening) + self.size * price - self.notional)
            - self.notional * i.fee
        )
        return i.equity - self.r.fee + delta, i.prior_net + delta

    def allowance(self, price):
        i = self.i
        if i.stage:
            d = i.side * (price - i.raised_stop)
            paid = i.side * (self.notional - self.size * i.raised_stop)
        else:
            d = 3 * i.atr
            paid = self.size * d
        return d, paid + 2 * i.fee * self.notional

    def room(self, price):
        i = self.i
        eq, net = self.balances(price)
        if (
            i.stage and (net <= 0 or i.side * (price - i.hurdle) < -1e-10)
        ) or i.side * (price - i.close) > i.atr:
            return 0.0
        d, spent = self.allowance(price)
        if d <= 0:
            return 0.0
        held = i.held + self.size
        fee = i.fee
        stop = i.raised_stop if i.stage else self.stop
        risk = held * max(0.0, i.side * (price - stop)) if stop is not None else 0.0
        basis = min(eq, i.equity - self.r.fee + i.held * i.side * (price - i.opening))
        bounds = [
            (i.cap - self.notional) / price,
            (0.98 * eq - i.gross - self.r.gross - held * price) / (price * (1 + fee)),
            (0.9 * eq - held * price) / (price * (1 + fee)),
            (0.08 * eq - i.risk - self.r.risk - risk) / (d + 2 * fee * price),
            (i.rate * basis - spent) / (d + 2 * fee * price),
        ]
        if i.stage:
            bounds.append(net / (price * fee) * (1 - 1e-12))
        return addition_quantity(min(bounds), i.step)

    def submit(self, prior):
        i = self.i
        if prior.base <= 0 or not self.lo < prior.close < self.hi:
            return 0.0
        remaining = round(self.target / i.step) - round(self.size / i.step)
        quantity = min(
            remaining * i.step,
            addition_quantity(0.01 * prior.base, i.step),
            *(self.room(px) for px in (self.lo, self.hi, prior.close)),
        )
        return (
            quantity
            if quantity >= i.minimum and quantity * self.lo >= i.min_value
            else 0.0
        )

    def confirm(self, minute, wanted, bar):
        i = self.i
        volume = bar.supported(self.lo, self.hi)
        price = bar.worst(i.side, self.lo, self.hi, self.tick)
        qty = min(wanted, addition_quantity(0.01 * volume, i.step))
        if qty < i.minimum or qty * price < i.min_value:
            qty = 0.0
        line = {
            "at": minute,
            "wanted": wanted,
            "supported": volume,
            "qty": qty,
            "price": price if qty else 0.0,
        }
        self.pieces.append(line)
        if not qty:
            return
        require(
            self.lo < price < self.hi and bar.low <= price <= bar.high,
            "Outside minute price range",
        )
        before, _ = self.balances(price)
        d, paid = self.allowance(price)
        require(
            paid + qty * (d + 2 * price * i.fee) <= i.rate * before + 1e-6,
            "Child exceeds budget",
        )
        self.notional += qty * price
        self.size = round((self.size + qty) / i.step) * i.step
        avg = self.notional / self.size
        stop = i.raised_stop if i.stage else avg - i.side * 3 * i.atr
        if self.stop is not None:
            stop = i.side * max(i.side * stop, i.side * self.stop)
        self.stop = stop
        require(not bar.hit(i.side, self.stop), "Ambiguous new stop")
        eq, net = self.balances(price)
        btc = (i.held + self.size) * price
        gross = i.gross + self.r.gross + btc
        risk = (
            i.risk
            + self.r.risk
            + (i.held + self.size) * max(0.0, i.side * (price - stop))
        )
        require(
            eq > 0
            and btc <= 0.9 * eq + 1e-6
            and gross <= 0.98 * eq + 1e-6
            and risk <= 0.08 * eq + 1e-6
            and self.notional <= i.cap + 1e-6
            and self.size <= self.target + 1e-9
            and (not i.stage or net > 0),
            "Minute exposure exceeded",
        )
        line.update(stop=stop, eq=eq, risk=risk, gross=gross, btc=btc)

    def run(self, tape, tick, attempts):
        i = self.i
        require(
            attempts in (1, 5)
            and len(tape) == attempts + 1
            and isfinite(tick)
            and tick > 0,
            "Wrong order window",
        )
        self.tick = tick
        first = tape[0]
        self.lo, self.hi = corridor(first.close, tick)
        self.target = 0.0
        if not first.base or (i.stage and first.hit(i.side, i.held_stop)):
            return "empty" if not first.base else "protected"
        require(abs(first.opening - i.opening) < 1e-7, "Late first print")
        self.target = min(
            i.quantity(
                price,
                reserve=self.r.gross,
                reserve_risk=self.r.risk,
                reserve_fee=self.r.fee,
                ceiling=self.registered,
            )
            for price in (first.close, self.lo, self.hi)
        )
        if not self.target:
            return "no_room"
        for j in range(1, attempts + 1):
            wanted = self.submit(tape[j - 1])
            if not wanted:
                break
            current = (
                self.stop
                if self.stop is not None
                else (i.held_stop if i.stage else None)
            )
            bar = tape[j]
            require(
                current is None or not bar.hit(i.side, current),
                "Simultaneous entry and protection",
            )
            self.confirm(j, wanted, bar)
            if self.size + 1e-9 >= self.target:
                break
        if self.size <= 0:
            return "unfilled"
        return "full" if self.size + 1e-9 >= self.registered else "partial"


def match(intent, reserve, rows, tick, attempts):
    order = Children(intent, reserve)
    status = order.run(rows, tick, attempts)
    return {
        "registered": order.registered,
        "target": order.target,
        "status": status,
        "qty": order.size,
        "price": order.notional / order.size if order.size else 0.0,
        "lo": order.lo,
        "hi": order.hi,
        "stop": order.stop,
        "parts": order.pieces,
    }


def receipt(order):
    # This catches accidental changes in inputs that would round to the same fill.
    body = {k: v for k, v in order.items() if k != "digest"}
    return sha256(
        json.dumps(
            body, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def replay(order, attempts):
    require(order.get("digest") == receipt(order), "Incomplete order evidence")
    i = Intent(**order["intent"])
    r = Reserve(**order["reserve"])
    bars = [Bar(**x) for x in order["minutes"]]
    result = match(i, r, bars, order["tick"], attempts)
    require(result == order["result"], "Changed BTC receipt")
    return result
