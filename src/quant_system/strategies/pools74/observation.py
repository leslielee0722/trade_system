"""Observation timestamps outside the deterministic 7.7 simulated accounts.

The strategy uses a prior daily signal and the 01 UTC opening quote. A refresh
can only replay that hour once its bar has closed. The refresh cutoff is not a
venue receipt or a measurement of order latency. Old fills remain undated.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from .swaps import B

HOUR = timedelta(hours=1)


def observe(previous, swaps, now):
    """Append observations for new WU adds only. Do not backdate earlier events."""
    old = (previous or {}).get("add_observations", [])
    prior = ((previous or {}).get("pools", {}).get("swaps") or {}).get("depth_study")
    if not swaps or swaps.get("depth_error") or not swaps.get("depth_study"):
        return old
    book = swaps["depth_study"]
    if not prior or prior["start"] != book["start"]:
        return []
    if book["cursor"] != swaps["cursor"]:
        return old
    n = len(prior["fills"])
    if len(book["fills"]) < n:
        raise ValueError("Shortened fill history")
    extra = []
    for index, event in enumerate(book["fills"][n:], n):
        if (event["plan"], event["market"], event["action"]) != ("WU", B, "add"):
            continue
        opened = datetime.fromisoformat(event["date"]).replace(tzinfo=UTC, hour=1)
        if (
            event["hour"] != 1
            or not datetime.fromisoformat(prior["cursor"])
            <= opened
            < datetime.fromisoformat(book["cursor"])
            <= now
        ):
            raise ValueError("Unexpected replay clock")
        extra.append({"index": index, "as_of": now.isoformat()})
    return old + extra if extra else old


def report(state):
    """Resolve only whitelisted times against the verified local comparison."""
    swaps = state["pools"]["swaps"]
    book = swaps["depth_study"]
    now = datetime.fromisoformat(state["as_of"])
    worst = 0
    last = -1
    observations = state.get("add_observations", [])
    if not observations:
        return None
    prior = datetime.fromisoformat(book["start"])
    row = {}
    for observation in observations:
        index = observation["index"]
        if type(index) is not int or index <= last:
            raise ValueError("Unordered timing records")
        last = index
        event = book["fills"][index]
        if (event["plan"], event["market"], event["action"], event["hour"]) != (
            "WU",
            B,
            "add",
            1,
        ):
            raise ValueError("Timing reference is not a WU BTC add")
        order_at = datetime.fromisoformat(event["date"]).replace(tzinfo=UTC, hour=1)
        close = order_at + HOUR
        cutoff = datetime.fromisoformat(observation["as_of"])
        if not (
            prior <= cutoff <= now
            and close <= cutoff
            and order_at >= datetime.fromisoformat(book["start"])
        ):
            raise ValueError("Inconsistent observation time")
        lag = int((cutoff - close).total_seconds())
        worst = max(worst, lag)
        prior = cutoff
        row = {
            "signal_close": (order_at - HOUR).isoformat(),
            "modeled_open": order_at.isoformat(),
            "bar_close": close.isoformat(),
            "refresh_cutoff": cutoff.isoformat(),
            "after_close_seconds": lag,
        }
    return {
        "role": "WU",
        "count": len(observations),
        "max_after_close_seconds": worst,
        **row,
    }
