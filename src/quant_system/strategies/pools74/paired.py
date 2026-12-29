"""Controlled forward experiment. U and O have identical clocks and separate capital."""

from __future__ import annotations

from math import isclose

from .swaps import B, C, Pool, U

ROLES = {"WU": "wait", "WO": "wait", "FU": "once", "FO": "once"}
NO_US = frozenset(("WO", "FO"))


def pair_summary(arms, fills, first, second):
    take, skip = arms[first], arms[second]
    if (
        take.plan != skip.plan
        or take.start != skip.start
        or skip.pnl[U] != 0
        or any(k[0] == U for k in skip.positions)
        or any(e["plan"] == second and e["market"] == U for e in fills)
    ):
        raise ValueError("Invalid matched accounts")
    contribution = {m: take.pnl[m] - skip.pnl[m] for m in (B, C, U)}
    net = take.equity - skip.equity
    if not isclose(sum(contribution.values()), net, abs_tol=1e-6, rel_tol=0):
        raise ValueError("Contribution mismatch")

    def open_cycles(account):
        return sum(p.cycle_net for p in account.positions.values())

    closed = net - open_cycles(take) + open_cycles(skip)
    us = [e for e in fills if e["plan"] == first and e["market"] == U]
    opens = sum(e["action"] == "open" for e in us)
    exits = sum(e["action"] not in {"open", "add", "trim"} for e in us)
    if opens - exits != sum(k[0] == U for k in take.positions):
        raise ValueError("US cycle count mismatch")
    return {
        "plan": take.plan,
        "with_us": take.equity,
        "without_us": skip.equity,
        "net": net,
        "closed": closed,
        "us_direct": contribution[U],
        "btc_change": contribution[B],
        "commodity_change": contribution[C],
        "us_opens": opens,
        "us_closed": exits,
        "halted": take.halt or skip.halt,
    }


def summary(record):
    """Project only aggregate simulated amounts. Never expose account internals."""
    arms = {}
    for item in record["accounts"]:
        key = item["role"]
        if key in arms or item["cost"] != 1 or ROLES[key] != item["plan"]:
            raise ValueError("Repeated or changed role")
        arms[key] = Pool.restore(item)
    if set(arms) != set(ROLES) or any(e["plan"] not in arms for e in record["fills"]):
        raise ValueError("Incomplete comparison")
    return {
        "start": record["start"],
        "as_of": record["cursor"],
        "initial": arms["WU"].start,
        "currency": "USDT",
        "pairs": [
            pair_summary(arms, record["fills"], prefix + "U", prefix + "O")
            for prefix in ("W", "F")
        ],
    }
