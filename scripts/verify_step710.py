"""Reconcile historical and corrected W books independently, without trading.

PYTHONPATH=src .venv/bin/python scripts/verify_step710.py SOURCE --output reports/verify_step710.csv
The archive comparison uses frozen local price and account tapes from the research tree.
Neither the reference books nor this script are required to run the web service.
"""

from __future__ import annotations

import argparse
from itertools import product
from math import floor
from pathlib import Path

import pandas as pd
from verify_depth77 import (
    STARTS,
    Archive,
    compare_frame,
    compare_positions,
    history,
    replay,
)

from quant_system.strategies.pools74.combo import ComboPool
from quant_system.strategies.pools74.depth import DepthPool


class Legacy:
    """Only for reproducing previously sealed reference reports."""

    @staticmethod
    def _addition_quantity(size, step):
        return floor(size / step) * step


class OldCombo(Legacy, ComboPool):
    pass


class OldDepth(Legacy, DepthPool):
    pass


def verify(source, frames, venue, start, cost, version, layer, arm):
    engine = {
        ("first", "combo"): OldCombo,
        ("first", "depth"): OldDepth,
        ("lotcheck", "combo"): ComboPool,
        ("lotcheck", "depth"): DepthPool,
    }[version, layer]
    suffix = {"BCU": "U", "BC": "O"}[arm]
    role = ("OC" if layer == "combo" else "W") + suffix
    days, events, held, resets, pool = replay(
        engine, frames, start, role, cost, "close"
    )
    # Only after a complete, market-only simulation read the reference trades.
    folder = source / "reports/pools710" / version / f"{venue}_{start}"
    variant = f"W{suffix}_{arm}_normal_W"

    def read(table):
        return pd.read_parquet(
            folder / (table + ".parquet"),
            filters=[("variant", "=", variant), ("cost", "=", cost)],
        ).reset_index(drop=True)

    daily, fills, cycles = read("daily"), read("fills"), read("cycles")
    if len(days) != len(daily) or len(events) != len(fills) or not len(cycles):
        raise ValueError(("Mismatched path lengths", venue, start, cost, version, role))
    fills_err = compare_frame(
        "fill",
        fills,
        events,
        ["date", "hour", "market", "symbol", "action", "side", "stage"],
        ["price", "quantity", "fee", "stop", "net"],
    )
    day_err = compare_frame(
        "day", daily, days, ["date"], [c for c in days.columns if c != "date"]
    )
    qty_err = compare_positions(days.date, fills, held)
    net = float(cycles.net.sum())
    closed = float(cycles.loc[cycles.closed, "net"].sum())
    opened = sum(p.cycle_net for p in pool.positions.values())
    if abs(net + 65000 - pool.equity) > 1e-6 or abs(net - closed - opened) > 1e-6:
        raise ValueError("Cycle P&L or open profit mismatch")
    return {
        "source": venue,
        "start": start,
        "cost": cost,
        "arm": arm,
        "layer": layer,
        "rounding": "decimal" if version == "lotcheck" else "legacy",
        "days": len(days),
        "fills": len(events),
        "cycles": len(cycles),
        "restores": resets,
        "net": net,
        "closed": closed,
        "floating": opened,
        "fill_err": fills_err,
        "day_err": day_err,
        "qty_err": qty_err,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    inputs = Archive(args.source)
    result = []
    for venue in ("okx", "binance"):
        frames = history(inputs, venue)
        for fields in product(
            STARTS + ("2023-01-01",),
            (1, 2),
            ("first", "lotcheck"),
            ("combo", "depth"),
            ("BCU", "BC"),
        ):
            row = verify(args.source, frames, venue, *fields)
            result.append(row)
            print(len(result), venue, *fields, row["day_err"], flush=True)
    table = pd.DataFrame(result)
    if len(table) != 160 or table.isna().any().any():
        raise ValueError("Incomplete replay")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(args.output, index=False, float_format="%.15g")


if __name__ == "__main__":
    main()
