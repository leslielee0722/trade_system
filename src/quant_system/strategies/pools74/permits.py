"""7.23. Compare two BTC entry clocks without sharing cash between alternatives."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

import numpy as np

from . import budgets, channels, depth
from .swaps import B, Signal, signal

VERSION = "7.23"
PLANS = {u + t: "wait" for u in "IJ" for t in "WABF"}
DEFINITIONS = {k: (65000.0, depth.ALLOWED["U"]) for k in PLANS}


@dataclass(frozen=True)
class PermitSignal(Signal):
    """Signed distance of the last two complete closes and the preceding direction."""

    previous_side: int | None = None
    previous_z: float | None = None
    traded: bool = False

    def __post_init__(self):
        if (
            self.market != B
            or type(self.traded) is not bool
            or not self.symbol
            or (
                self.previous_side is not None
                and (type(self.previous_side) is not int or abs(self.previous_side) > 1)
            )
            or (
                self.previous_z is not None
                and (
                    type(self.previous_z) not in (int, float)
                    or not isfinite(self.previous_z)
                )
            )
            or not all(
                type(v) in (int, float) and isfinite(v)
                for v in (
                    self.close,
                    self.atr,
                    self.cap,
                    self.exit_line,
                    self.strength,
                    self.probe_line,
                )
            )
            or min(self.atr, self.cap, self.probe_line) < 0
            or min(self.close, self.exit_line) <= 0
            or any(
                type(c) is not int or c not in (0, self.side)
                for c in (self.direct, self.early)
            )
            or (self.direct and self.early)
            or self.vote != 0
            or (
                (self.early or self.direct)
                and (not self.traded or self.atr <= 0 or self.cap <= 0)
            )
        ):
            raise ValueError("Invalid transition observation")

    @property
    def side(self):
        return int(self.strength > 0) - int(self.strength < 0)

    @property
    def shift(self):
        return (
            self.side != 0
            and self.previous_side is not None
            and self.previous_side != self.side
        )

    def code(self, alternate):
        if not alternate:
            return 2 * self.direct + self.early
        if self.atr <= 0 or not self.side or not self.traded or self.cap <= 0:
            return 0
        distance = self.side * (self.close - self.exit_line) / self.atr
        for level, bound in ((2, 1.5), (1, 0.5)):
            crossed = (
                self.previous_z is not None and self.side * self.previous_z <= bound
            )
            if distance > bound and (crossed or self.shift):
                return self.side * level
        return 0

    def select(self, clock):
        if clock not in ("W", "A", "B", "F"):
            raise ValueError("Unknown entry clock")
        seed = self.code(clock in ("A", "F"))
        full = self.code(clock in ("B", "F"))
        direct = self.side if abs(full) == 2 else 0
        early = self.side if not direct and seed else 0
        return Signal(
            self.market,
            self.symbol,
            self.close,
            self.atr,
            self.cap,
            self.strength,
            self.exit_line,
            direct,
            early,
            self.probe_line if early and self.early else 0.0,
        )


def derive(market, symbol, history):
    s = signal(market, symbol, history)
    if market != B or s is None:
        return s
    # No prior 120-day direction exists on the first day after warm-up.
    # The 40-day distance is already known and can still cross a boundary.
    h = history.iloc[-121:-1]
    x = h[["high", "low", "close"]].to_numpy(dtype=float)
    hi, lo, px = x.T
    if (
        not np.isfinite(x).all()
        or np.any(lo <= 0)
        or np.any(hi < px)
        or np.any(lo > px)
    ):
        raise ValueError("Invalid prior daily bar")
    atr = float(
        np.mean(np.maximum(hi[-14:], px[-15:-1]) - np.minimum(lo[-14:], px[-15:-1]))
    )
    prev = float((px[-1] - px[-40:].mean()) / atr) if atr > 0 else None
    before = int(np.sign(px[-1] - px.mean())) if len(px) == 120 else None
    return PermitSignal(
        **vars(s),
        previous_side=before,
        previous_z=prev,
        traded=bool(history.turnover.iloc[-1] > 0),
    )


def decode(row):
    return (PermitSignal if row["market"] == B else Signal)(**row)


def observation(signals):
    btc = [s for k, s in signals.items() if k[0] == B]
    if len(btc) != 1 or not isinstance(btc[0], PermitSignal):
        raise ValueError("Missing BTC direction history")
    s = btc[0]
    return {"original": s.code(False), "alternative": s.code(True), "changed": s.shift}


class PermitPool(budgets.BudgetPool):
    def __init__(self, role, cost=1):
        if role not in PLANS:
            raise ValueError("Unknown transition plan")
        super().__init__("W2" if role[0] == "I" else "J2", cost)
        self.role = role

    def process(self, date, hour, prior, quotes, volume, *, btc_estimated=False):
        if hour == 1:
            prior = {
                k: s.select(self.role[1]) if k[0] == B else s for k, s in prior.items()
            }
        super().process(date, hour, prior, quotes, volume, btc_estimated=btc_estimated)

    def dump(self):
        return dict(super().dump(), entry_clock=self.role[1])

    @classmethod
    def restore(cls, record):
        result = super().restore(record)
        if record["entry_clock"] != result.role[1]:
            raise ValueError("Entry clock changed")
        return result


def summary(record):
    result = depth.checked_summary(
        record, VERSION, PLANS, PermitPool, channels.reconcile, definitions=DEFINITIONS
    )
    return check_signals(record, result, PLANS)


def check_signals(record, result, plans):
    last = datetime.fromisoformat(record["cursor"]).date() - timedelta(days=1)
    decoded = [decode(s) for s in record["signals"]]
    signals = {s.key: s for s in decoded}
    if (
        last.isoformat() != record["signal_day"]
        or len(signals) != len(decoded)
        or any(market not in depth.ALLOWED["U"] for market, _ in signals)
    ):
        raise ValueError("Inconsistent daily prices")
    nav = record["nav"]
    info = observation(signals)
    if nav and any(nav[-1][k] != v for k, v in info.items()):
        raise ValueError("Latest transition changed")
    for item in nav:
        if (
            set(item) != {"date", *info, *plans}
            or type(item["changed"]) is not bool
            or any(
                type(item[k]) is not int or abs(item[k]) > 2
                for k in ("original", "alternative")
            )
            or item["original"] * item["alternative"] < 0
        ):
            raise ValueError("Invalid transition log")
    return {
        **result,
        **info,
        "days": len(nav),
        "signal_day": record["signal_day"],
        "disagreements": sum(r["original"] != r["alternative"] for r in nav),
    }
