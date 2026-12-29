"""Replay 7.14 with market history only. No private or broker API.

PYTHONPATH=src .venv/bin/python scripts/verify_channels714.py SOURCE --output reports/channels714.csv
SOURCE is the local historical research tree. Compare archived account paths
only after simulation, including partial fills and the last open position.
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

from quant_system.strategies.pools74.channels import ARMS, ChannelPool, derive

ROOT = Path("交易思路/回测报告/2026-12-29-突破尺度与独立收益/收盘突破")
REF = Path("reports/pools714/btcclose")
GAPS = Path("reports/pools715/btcgap/paths")
GAP_STARTS = ("2022-03-01", "2025-05-01", "2026-01-01")


def verify(archive, prices, venue, start, role, cost, *, gaps):
    end = END
    arm = {"B": "B", "O": "BC", "U": "BCU"}[role[-1]]
    name = "WU" if arm == "BCU" else "WO"
    variant = f"{name}_{arm}_normal_{role[:-1]}"
    days, events, held, restarts, pool = replay(
        ChannelPool, prices, start, role, cost, "close", end=end
    )
    if gaps:
        directory = GAPS / f"{venue}_{start}_{arm}_{cost}"
        archive.lock.update(
            json.loads((archive.source / directory / "done.json").read_text())
        )
        directory /= "clean"
    else:
        directory = REF / f"{venue}_{start}"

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
        ["price", "quantity", "fee", "stop", "net"],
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
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--gaps",
        action="store_true",
        help="Use 7.15 paired zero/one/two-add baselines instead.",
    )
    args = parser.parse_args()
    archive = Archive(args.source)
    if not args.gaps:
        archive.lock.update(
            json.loads((args.source / ROOT / "复验锁.json").read_text())
        )
    out = []
    for venue in ("okx", "binance"):
        prices = history(archive, venue, derive=derive)
        for start in GAP_STARTS if args.gaps else STARTS:
            for arm, plan, cost in product(
                ARMS, ("Z", "L", "W") if args.gaps else ("W", "TF"), (1, 2)
            ):
                out.append(
                    verify(
                        archive, prices, venue, start, plan + arm, cost, gaps=args.gaps
                    )
                )
            print(venue, start, len(out), flush=True)
    table = pd.DataFrame(out)
    if len(table) != (108 if args.gaps else 96) or table.isna().any().any():
        raise ValueError("Missing channel comparison")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(args.output, index=False, float_format="%.15g")
    print(table[["days", "fills", "cycles", "completed", "restarts"]].sum())
    print(table[["day_err", "fill_err", "position_err"]].max())


if __name__ == "__main__":
    main()
