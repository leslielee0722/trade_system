"""Replay 7.13 with market history only. No private or broker API.

PYTHONPATH=src .venv/bin/python scripts/verify_capital713.py SOURCE --output reports/capital713.csv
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

from quant_system.strategies.pools74.capital import DEFINITIONS, CapitalPool

ROOT = Path("交易思路/回测报告/2026-12-29-收益差距与可比基准/共享桥接")
REF = Path("reports/pools713/poolbridge")
OLD = "2023-12-18"


def verify(archive, prices, venue, start, role, cost):
    end = "2026-12-18" if start == OLD else END
    days, events, held, restarts, pool = replay(
        CapitalPool, prices, start, role, cost, "close", end=end
    )
    base = REF / "risk" if role == "P" else REF

    def read(name):
        p = archive.file(base / f"{venue}_{start}" / (name + ".parquet"))
        return pd.read_parquet(
            p, filters=[("variant", "=", role), ("cost", "=", cost)]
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
    args = parser.parse_args()
    archive = Archive(args.source)
    for ref in ["输出锁.json", "等波动/复验锁.json"]:
        for k, v in json.loads((args.source / ROOT / ref).read_text()).items():
            if k.startswith(str(REF) + "/"):
                archive.lock[k] = v
    out = []
    for venue in ("okx", "binance"):
        prices = history(archive, venue)
        for start in (OLD, *STARTS) if venue == "okx" else STARTS:
            for role, cost in product(DEFINITIONS, (1, 2)):
                out.append(verify(archive, prices, venue, start, role, cost))
            print(venue, start, len(out), flush=True)
    table = pd.DataFrame(out)
    if len(table) != 126 or table.isna().any().any():
        raise ValueError("Missing results")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    table.to_csv(args.output, index=False, float_format="%.15g")
    print(table[["days", "fills", "cycles", "completed", "restarts"]].sum())
    print(table[["day_err", "fill_err", "position_err"]].max())


if __name__ == "__main__":
    main()
