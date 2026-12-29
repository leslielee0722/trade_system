"""Matched shadow experiment for breakout definitions and profit-funded additions.

Every role is an alternative use of the same starting balance. Signals, positions
and records are private to this study. There is no order or transfer interface.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from . import capital, depth
from .swaps import B, Signal, signal

VERSION = "7.14"
LEVELS = {"Z": 0, "L": 1, "W": 2, "TF": 2}
ARMS = ("U", "O", "B")
PLANS = {plan + arm: "wait" for arm in ARMS for plan in LEVELS}


@dataclass(frozen=True)
class ChannelSignal(Signal):
    """Signal of the ordinary account plus the two earlier closing-price bounds."""

    edge10: float = 0.0
    edge40: float = 0.0
    traded: bool = False

    def __post_init__(self):
        if (
            self.market != B
            or type(self.traded) is not bool
            or not all(
                isfinite(v) and v > 0 for v in (self.edge10, self.edge40, self.close)
            )
            or not all(
                isfinite(v) for v in (self.strength, self.atr, self.cap, self.exit_line)
            )
        ):
            raise ValueError("Invalid BTC channel inputs")
        if (
            self.atr < 0
            or self.cap < 0
            or self.exit_line <= 0
            or self.side * (self.edge40 - self.edge10) < 0
        ):
            raise ValueError("Invalid closing boundaries")
        if any(
            type(v) is not int or v not in (0, self.side)
            for v in (self.direct, self.early)
        ) or (self.early and self.direct):
            raise ValueError("Inconsistent direction")
        # A close outside the entire high-low span is also outside the closing range.
        if abs(self.code(False)) > abs(self.code(True)):
            raise ValueError("Signal contradicts the closing range")

    @property
    def side(self):
        return int(self.strength > 0) - int(self.strength < 0)

    def code(self, alternate):
        if not alternate:
            return 2 * self.direct + self.early
        side = self.side
        if not self.traded or not side or self.atr <= 0 or self.cap <= 0:
            return 0
        if (self.close - self.edge40) * side > 0:
            return 2 * side
        return side if (self.close - self.edge10) * side > 0 else 0

    def alternative(self):
        code = self.code(True)
        # Return an ordinary signal to the common execution engine.
        return Signal(
            self.market,
            self.symbol,
            self.close,
            self.atr,
            self.cap,
            self.strength,
            self.exit_line,
            code // 2 if abs(code) == 2 else 0,
            code if abs(code) == 1 else 0,
            self.edge10 if abs(code) == 1 else 0.0,
        )


def derive(market, symbol, history):
    s = signal(market, symbol, history)
    if s is None or market != B:
        return s
    close = history.close.iloc[-41:-1].to_numpy(dtype=float)
    extreme = max if s.strength >= 0 else min
    return ChannelSignal(
        **vars(s),
        edge10=float(extreme(close[-10:])),
        edge40=float(extreme(close)),
        traded=bool(float(history.turnover.iloc[-1]) > 0),
    )


def decode(row):
    return (ChannelSignal if row["market"] == B else Signal)(**row)


def observation(signals):
    selected = [s for k, s in signals.items() if k[0] == B]
    if len(selected) != 1 or not isinstance(selected[0], ChannelSignal):
        raise ValueError("Missing closing-price observation")
    s = selected[0]
    return {"original": s.code(False), "alternative": s.code(True)}


class ChannelPool(depth.DepthPool):
    def __init__(self, role, cost=1):
        if role not in PLANS:
            raise ValueError("Invalid channel role")
        super().__init__("W" + role[-1], cost)
        self.role = role
        self.levels = LEVELS[role[:-1]]

    def process(self, date, hour, prior, quotes, volume, *, btc_estimated=False):
        if hour == 1:
            prior = {
                k: s.alternative() if k[0] == B and self.role.startswith("TF") else s
                for k, s in prior.items()
                if k[0] in self.enabled
            }
        super().process(date, hour, prior, quotes, volume, btc_estimated=btc_estimated)

    def _fill(self, date, p, action, qty):
        if p.market not in self.enabled:
            raise ValueError("Market crossed the comparison boundary")
        super()._fill(date, p, action, qty)
        if action in depth.EXIT:
            self.events[-1]["completed_net"] = p.cycle_net

    def dump(self):
        return dict(super().dump(), channel=self.role[:-1], levels=self.levels)

    @classmethod
    def restore(cls, record):
        a = super().restore(record)
        if (
            record["channel"] != a.role[:-1]
            or record["levels"] != a.levels
            or type(record["levels"]) is not int
            or type(a.cost) is not int
            or type(a.halt) is not bool
            or any(k[0] not in a.enabled for k in a.blocked)
            or not all(isfinite(v) for v in (*a.pnl.values(), a.fees, a.carry, a.trim))
        ):
            raise ValueError("Changed channel account")
        return a


def reconcile(a, events):
    sums = capital.reconcile(a, events)
    adds = [e["stage"] for e in events if e["action"] == "add"]
    if any(n > a.levels for n in adds):
        raise ValueError("Additional level exceeds the strategy definition")
    return dict(**sums, first=adds.count(1), second=adds.count(2))


def summary(record):
    checked = depth.checked_summary(record, VERSION, PLANS, ChannelPool, reconcile)
    last = datetime.fromisoformat(record["cursor"]).date() - timedelta(days=1)
    if record["signal_day"] != last.isoformat():
        raise ValueError("Misaligned signal day")
    rows = [decode(row) for row in record["signals"]]
    daily = {s.key: s for s in rows}
    if len(rows) != len(daily):
        raise ValueError("Duplicate observation")
    current = observation(daily)
    nav = record["nav"]
    if nav and any(nav[-1][k] != v for k, v in current.items()):
        raise ValueError("Latest comparison no longer agrees with its record")
    for d in nav:
        w, tf = d["original"], d["alternative"]
        if (
            any(type(x) is not int or abs(x) > 2 for x in (w, tf))
            or w * tf < 0
            or abs(w) > abs(tf)
        ):
            raise ValueError("Impossible paired signal")
    return {
        **checked,
        "days": len(nav),
        "disagreements": sum(d["original"] != d["alternative"] for d in nav),
        "signal_day": record["signal_day"],
        **current,
    }
