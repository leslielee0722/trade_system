"""Replay closed public market history into each 7.18 shadow account.

Use PYTHONPATH=src python scripts/verify_budgets718.py SOURCE --output CHECK.csv.
SOURCE is the research tree containing the sealed input archives. The simulation
reads no precomputed target fills or positions until the comparison phase.
"""

from __future__ import annotations

import argparse
import json
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd
from verify_depth77 import (
    END,
    STARTS,
    Archive,
    compare_frame,
    compare_positions,
    history,
    replay,
)

from quant_system.strategies.pools74.budgets import PLANS, BudgetPool

ROOT = Path("交易思路/回测报告/2026-12-29-双池预算与风险边界/共池定标")
REF = Path("reports/pools718/joint/primary")
VARIANTS = {"W": "P011", "B": "P311", "N": "P001", "J": "P301"}
LABELS = {"2": "base", "1": "L", "0": "Z"}


def verify(archive, prices, venue, start, role, cost):
    end = END
    variant = f"WU_{VARIANTS[role[0]]}_{LABELS[role[1]]}"
    days, events, held, restarts, pool = replay(
        BudgetPool, prices, start, role, cost, "open", end=end
    )
    current, recent, open_positions, extra, fresh = replay(
        BudgetPool, prices, start, role, cost, "close", end=end
    )
    directory = REF / f"{venue}_{start}_{end}"

    def read(name):
        p = archive.file(directory / (name + ".parquet"))
        return pd.read_parquet(
            p, filters=[("variant", "=", variant), ("cost", "=", cost)]
        ).reset_index(drop=True)

    daily, fills, cycles = map(read, ["daily", "fills", "cycles"])
    if len(days) != len(daily) or len(events) != len(fills) or not len(cycles):
        raise ValueError((venue, start, role, cost, "Lengths"))
    fill_err = compare_frame(
        "fill",
        fills,
        events,
        ["date", "hour", "market", "symbol", "side", "action", "stage"],
        ["price", "quantity", "fee", "stop", "net", "gross", "equity"],
    )
    day_err = compare_frame(
        "day", daily, days, ["date"], [x for x in days if x != "date"]
    )
    position_err = compare_positions(days.date, fills, held)
    net = pool.equity - pool.start
    closed = cycles[cycles.closed].net.to_numpy()
    exits = events[events.action.isin(["stop", "gap", "signal", "halt"])]
    marked = sum(p.cycle_net for p in pool.positions.values())
    if len(closed) != len(exits):
        raise ValueError("Inconsistent round trip counts")
    np.testing.assert_allclose(
        np.sort(closed), np.sort(exits.completed_net), rtol=0, atol=1e-6
    )
    np.testing.assert_allclose(
        [net, net], [cycles.net.sum(), closed.sum() + marked], rtol=0, atol=1e-6
    )
    # Historical research carried the last open quote until the next quote.
    # The forward application uses the last available close. Reconcile both.
    by = ["date", "hour", "market", "symbol", "side", "action", "stage"]
    # Alignment by fill identity is required once a partial exit can change by an hour.
    left = events.set_index(by).quantity
    right = recent.set_index(by).quantity
    if not left.index.is_unique or not right.index.is_unique:
        raise ValueError("Ambiguous intrahour fill")
    change = right.subtract(left, fill_value=0).sort_index()
    touched = change[change.abs() > 1e-9]
    compare_positions(current.date, recent, open_positions)
    completed = recent[
        recent.action.isin(["stop", "gap", "signal", "halt"])
    ].completed_net.sum()
    marked_now = sum(p.cycle_net for p in fresh.positions.values())
    np.testing.assert_allclose(
        fresh.equity - fresh.start, completed + marked_now, rtol=0, atol=1e-6
    )
    if len(touched):
        k = touched.index[0]
        if k not in right.index or k not in left.index:
            raise ValueError(("Unexplained initial fill", venue, start, role, cost, k))
        row = recent.set_index(by).loc[k]
        if not row.inactive:
            raise ValueError(
                (
                    "First quantity change without a stale quote",
                    venue,
                    start,
                    role,
                    cost,
                    k,
                    row,
                )
            )
        changed_on = str(k[0].date())
        prev, now = left.loc[k], right.loc[k]
        symbol = row.inactive
        # The ledgers through the previous daily close must still be identical.
        earlier = days.date < k[0]
        np.testing.assert_allclose(
            days.equity[earlier], current.equity[earlier], rtol=0, atol=1e-6
        )
    else:
        changed_on, symbol, prev, now = "-", "-", 0.0, 0.0
        compare_frame(
            "daily", days, current, ["date"], [k for k in days if k != "date"]
        )
        compare_frame(
            "amounts", events, recent, by, ["price", "quantity", "stop", "net", "fee"]
        )
    return {
        "source": venue,
        "start": start,
        "end": end,
        "role": role,
        "cost": cost,
        "active_seed": pool.start,
        "days": len(days),
        "fills": len(fills),
        "cycles": len(cycles),
        "completed": len(closed),
        "profit": net,
        "closed": closed.sum(),
        "open_net": marked,
        "restarts": restarts,
        "day_err": day_err,
        "fill_err": fill_err,
        "position_err": position_err,
        "forward_restarts": extra,
        "changed_fills": len(touched),
        "forward_fills": len(recent),
        "forward_completed": int(
            recent.action.isin(["stop", "gap", "signal", "halt"]).sum()
        ),
        "changed_on": changed_on,
        "inactive": symbol,
        "earlier_size": prev,
        "later_size": now,
        "forward_profit": fresh.equity - fresh.start,
        "forward_closed": completed,
        "forward_dd": fresh.max_drawdown,
        "close_delta": fresh.equity - pool.equity,
        "peak_day_gap": (days.equity - current.equity).abs().max(),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, required=True)

    args = parser.parse_args()
    archive = Archive(args.source)
    archive.lock.update(json.loads((args.source / ROOT / "原生锁.json").read_text()))
    out = []
    for venue in ("okx", "binance"):
        prices = history(archive, venue)
        for start in STARTS:
            for role, cost in product(PLANS, (1, 2)):
                out.append(verify(archive, prices, venue, start, role, cost))
            print(venue, start, len(out), flush=True)
    table = pd.DataFrame(out)
    if len(table) != 192 or table.isna().any().any():
        raise ValueError("Missing comparisons")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(args.output, index=False, float_format="%.15g")
    print(table[["days", "fills", "cycles", "completed", "restarts"]].sum())
    print(table[["day_err", "fill_err", "position_err"]].max())


if __name__ == "__main__":
    main()
