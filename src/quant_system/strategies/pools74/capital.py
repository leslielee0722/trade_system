"""7.13 matched capital experiment. Each role has a fresh, private simulation.

S is an accounting sum of three independent paths. P uses the common strategy
with 15,000 and keeps 50,000 idle outside its trading budget. No inter-book
cash movement, routing interface, borrowing, or access to a trading account.
"""

from __future__ import annotations

from math import fsum, isclose, isfinite

from . import depth
from .swaps import B, C, U

VERSION = "7.13"
INITIAL = 65_000.0
SPLIT = ("B15", "C20", "U30")
DEFINITIONS = {
    "B15": (15_000.0, (B,)),
    "C20": (20_000.0, (C,)),
    "U30": (30_000.0, (U,)),
    "B65": (INITIAL, (B,)),
    "O": (INITIAL, (B, C)),
    "U": (INITIAL, (B, C, U)),
    "P": (15_000.0, (B, C, U)),
}
PLANS = dict.fromkeys(DEFINITIONS, "wait")
ACCOUNTS = {"U": ("U",), "S": SPLIT, "O": ("O",), "B65": ("B65",), "P": ("P",)}
LABEL = {B: "btc", C: "commodity", U: "us"}


class CapitalPool(depth.DepthPool):
    def __init__(self, role, cost=1):
        if role not in DEFINITIONS:
            raise ValueError("Unknown capital role")
        super().__init__("WU", cost)
        self.role = role
        self.start, self.enabled = DEFINITIONS[role]
        self.peak = self.start

    def process(self, date, hour, prior, quotes, volume, *, btc_estimated=False):
        # DepthPool processes BTC outside the non-BTC reservation loop.
        # Filter the signal set upstream of both entry paths.
        selected = {k: s for k, s in prior.items() if k[0] in self.enabled}
        super().process(
            date, hour, selected, quotes, volume, btc_estimated=btc_estimated
        )

    def _fill(self, date, p, action, qty):
        if p.market not in self.enabled:
            raise ValueError("Capital crossed into an excluded market")
        super()._fill(date, p, action, qty)
        if action in depth.EXIT:
            self.events[-1]["completed_net"] = p.cycle_net

    def dump(self):
        return dict(super().dump(), initial=self.start)

    @classmethod
    def restore(cls, record):
        a = super().restore(record)
        if (
            record["initial"] != a.start
            or type(a.cost) is not int
            or type(a.halt) is not bool
            or not all(isfinite(v) for v in (*a.pnl.values(), a.carry, a.fees, a.trim))
            or any(k[0] not in a.enabled for k in a.blocked)
            or (B not in a.enabled and (a.probe or a.confirmed or a.trim))
        ):
            raise ValueError("Changed capital account")
        return a


def reconcile(a, events):
    # End-of-cycle cash is recorded on the last fill, including fees and carry.
    closed = {market: [] for market in LABEL}
    stages = {}
    for event in events:
        market = event["market"]
        key = market, event["symbol"]
        action = event["action"]
        if action == "open":
            stages[key] = 0
        elif action == "add":
            stages[key] += 1
        if (
            type(event["stage"]) is not int
            or event["stage"] != stages[key]
            or stages[key] > 2
        ):
            raise ValueError("Unreconciled pyramid")
        if action in depth.EXIT:
            closed[market].append(event["completed_net"])
            del stages[key]
        elif "completed_net" in event:
            raise ValueError("Open position reported as a closed cycle")
    if stages != {k: p.stage for k, p in a.positions.items()}:
        raise ValueError("Inventory stage changed")
    for market in LABEL:
        marked = fsum(p.cycle_net for p in a.positions.values() if p.market == market)
        if not isclose(
            fsum(closed[market]) + marked, a.pnl[market], abs_tol=1e-6, rel_tol=1e-11
        ):
            raise ValueError("Unreconciled capital attribution")
    return {
        "cycles": sum(map(len, closed.values())),
        **{label: a.pnl[k] for k, label in LABEL.items()},
    }


def aggregate(name, roles, books, nav):
    idle = INITIAL - fsum(DEFINITIONS[r][0] for r in roles)
    rows = [books[r] for r in roles]

    def total(field):
        return fsum(b[field] for b in rows)

    equity = idle + total("equity")
    peak = INITIAL
    dd = 0.0
    # The three maxima of the split books need not occur on the same day.
    for day in nav:
        x = idle + fsum(day[r] for r in roles)
        peak = max(peak, x)
        dd = max(dd, 100 * (1 - x / peak))
    return {
        "id": name,
        "equity": equity,
        "idle": idle,
        "dd_pct": dd,
        "open_net": equity - INITIAL - total("closed"),
        "halted": any(b["halted"] for b in rows),
        **{
            k: total(k)
            for k in ("closed", "fees", "funding", "queued_usdt", *LABEL.values())
        },
        **{k: sum(b[k] for b in rows) for k in ("fills", "adds", "cycles", "waiting")},
    }


def summary(record):
    """Release only reconciled aggregates. All five views must share one clock."""
    checked = depth.checked_summary(
        record, VERSION, PLANS, CapitalPool, reconcile, definitions=DEFINITIONS
    )
    books = {b["id"]: b for b in checked["books"]}
    groups = {
        k: aggregate(k, roles, books, record["nav"]) for k, roles in ACCOUNTS.items()
    }
    # The decomposition uses a fixed order. U-B65 is a separate comparison.
    scale = groups["B65"]["btc"] - books["B15"]["btc"]
    commodity = (
        groups["O"]["equity"] - groups["B65"]["equity"] - books["C20"]["commodity"]
    )
    stock = groups["U"]["equity"] - groups["O"]["equity"] - books["U30"]["us"]
    delta = groups["U"]["equity"] - groups["S"]["equity"]
    if not isclose(scale + commodity + stock, delta, abs_tol=1e-6, rel_tol=1e-11):
        raise ValueError("Capital decomposition does not balance")
    return {
        **checked,
        "books": list(groups.values()),
        "days": len(record["nav"]),
        "difference": delta,
        "btc_scale": scale,
        "commodity_step": commodity,
        "us_step": stock,
        "closed_difference": groups["U"]["closed"] - groups["S"]["closed"],
    }
