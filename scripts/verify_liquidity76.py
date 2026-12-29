"""Offline check of per-book participation using previous frozen research archives.

PYTHONPATH=src python scripts/verify_liquidity76.py SOURCE OUTPUT
SOURCE is the local research checkout. This script reads archived data, never a venue.
"""

from __future__ import annotations

import argparse
from functools import lru_cache
from hashlib import sha256
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.strategies.pools74.liquidity import summary, turnover
from quant_system.strategies.pools74.paired import ROLES
from quant_system.strategies.pools74.swaps import LABELS, NAMES

WINDOWS = {
    "": "2017-01-01",
    "_fees": "2022-03-01",
    "_3y": "2023-12-25",
    "_2026": "2026-01-01",
}
CLOSED = "2026-12-26T00:00:00+00:00"
COLS = ["date", "hour", "market", "symbol", "action", "price", "quantity"]


def location(root, venue, symbol):
    if venue == "okx":
        return (
            root / "reports/v35_periods/raw/okx_flow" / (symbol + "-USDT-SWAP.parquet")
        )
    if venue != "binance":
        raise ValueError("Unknown venue")
    if symbol == "BTC":
        return root / "reports/v34_long/raw/external_btc/klines.parquet"
    return root / "reports/v35_periods/raw/bn/klines" / (symbol + "USDT.parquet")


class Inputs:
    def __init__(self, source):
        self.source = source
        self.assets = {}
        self.tape = lru_cache(maxsize=128)(self.read)

    def used(self, p):
        tag = p.relative_to(self.source).as_posix()
        if tag not in self.assets:
            self.assets[tag] = sha256(p.read_bytes()).hexdigest()
        return p

    def read(self, venue, symbol):
        p = self.used(location(self.source, venue, symbol))
        q = pd.read_parquet(p)
        if (
            q.index.has_duplicates
            or not q.index.is_monotonic_increasing
            or not q.index.equals(q.index.floor("h"))
        ):
            raise ValueError("Malformed tape " + p.name)
        return q

    def volume(self, venue, symbol, at):
        q = self.tape(venue, symbol)
        if at not in q.index:
            return None
        row = q.loc[at]
        if venue == "okx":
            return turnover(
                [
                    0,
                    row.open,
                    row.high,
                    row.low,
                    row.close,
                    row.volume,
                    row.base,
                    row.turnover,
                    1,
                ]
            )
        return (
            float(row.turnover)
            if np.isfinite(row.turnover) and row.turnover > 0 and row.volume > 0
            else None
        )

    def fills(self, venue, suffix, role, cost):
        folder = self.source / "交易思路/回测报告"
        if role in ROLES:
            base = (
                folder
                / "2026-12-29-双池增益验证/美股归因/逐窗"
                / (venue + "_equity_" + WINDOWS[suffix])
            )
            variant = role + "_" + role[-1]
        else:
            which = "单通道/逐窗" if role == "once" else "趋势试仓/确认"
            base = folder / "2026-12-29-双池趋势与滚仓" / which / (venue + suffix)
            variant = "N40-B300-L1" if role == "once" else role
        p = self.used(base / "fills.parquet")
        f = pd.read_parquet(
            p, filters=[("variant", "=", variant), ("cost", "=", cost)], columns=COLS
        )
        if f.empty or not f.date.between(WINDOWS[suffix], "2026-12-25").all():
            raise ValueError((base, role, cost))
        return f.reset_index(drop=True)


def measure(inputs, frame, venue, role):
    group = frame.copy()
    group["notional"] = group.price * group.quantity
    group["stamp"] = group.date + pd.to_timedelta(group.hour, unit="h")
    group["hour_turnover_usdt"] = [
        inputs.volume(venue, s, t)
        for s, t in zip(group.symbol, group.stamp, strict=True)
    ]
    stats = (
        group.groupby(["market", "symbol", "stamp"], sort=True)
        .agg(
            fills=("hour", "size"),
            notional=("notional", "sum"),
            turnover=("hour_turnover_usdt", "first"),
            actions=("action", "|".join),
        )
        .reset_index()
    )
    stats["share_pct"] = 100 * stats.notional / stats.turnover
    stats["missing"] = stats.share_pct.isna().astype(int)
    stats["over_one"] = (stats.share_pct > 1.0 + 1.0e-10).astype(int)
    stats["over_hour"] = (stats.share_pct > 100.0 + 1.0e-10).astype(int)
    projected = group.assign(
        date=group.date.dt.strftime("%Y-%m-%d"), plan=role
    ).to_dict("records")
    state = {"cursor": CLOSED, "fills": projected if role in LABELS else []}
    if role in ROLES:
        state["us_study"] = {"cursor": CLOSED, "fills": projected}
    out = next(t for t in summary(state)["books"] if t["id"] == role)
    observed = (
        out["fills"],
        out["hours"],
        out["missing"],
        out["above_one_pct"],
        out["exceeds_hour"],
    )
    expected = (
        len(group),
        len(stats),
        int(stats.missing.sum()),
        int(stats.over_one.sum()),
        int(stats.over_hour.sum()),
    )
    if observed != expected:
        raise ValueError((observed, expected))
    if out["worst"] is not None:
        np.testing.assert_allclose(
            out["worst"]["share_pct"], stats.share_pct.max(), rtol=1.0e-10
        )
    stats["market"] = stats.market.map(NAMES)
    return stats


def totals(d):
    keys = ["venue", "start", "cost", "role"]
    if "arm" in d:
        keys.append("arm")
    sums = d.groupby(keys + ["market"], as_index=False).agg(
        fills=("fills", "sum"),
        hours=("stamp", "size"),
        missing=("missing", "sum"),
        above_one_pct=("over_one", "sum"),
        exceeds_hour=("over_hour", "sum"),
        gross_usdt=("notional", "sum"),
        max_pct=("share_pct", "max"),
    )
    if sums.market.isna().any() or sums.fills.sum() != d.fills.sum():
        raise ValueError("Incomplete summary")
    return sums


def collect(inputs):
    frames = []
    for venue, suffix, cost in product(("okx", "binance"), WINDOWS, (1, 2)):
        base = {}
        for role in (*LABELS, *ROLES):
            f = inputs.fills(venue, suffix, role, cost)
            if role in ("WU", "FU"):
                pd.testing.assert_frame_equal(
                    f, base[ROLES[role]], check_dtype=False, rtol=1.0e-9, atol=1.0e-7
                )
            base[role] = f
            g = measure(inputs, f, venue, role)
            frames.append(
                g.assign(venue=venue, start=WINDOWS[suffix], cost=cost, role=role)
            )
    return pd.concat(frames, ignore_index=True)


def save(d, inputs, dest):
    dest.mkdir(exist_ok=True, parents=True)
    s = totals(d)
    s.to_csv(dest / "品类容量.csv", index=False, float_format="%.14g")
    d[d.over_hour > 0].to_csv(dest / "超整小时.csv", index=False, float_format="%.14g")
    d.to_parquet(dest / "逐小时核对.parquet", index=False)
    (dest / "输入.sha256").write_text(
        "".join(f"{v}  {p}\n" for p, v in sorted(inputs.assets.items()))
    )
    print(len(d), d.fills.sum(), d.over_hour.sum(), d.missing.sum(), len(inputs.assets))
    print(
        s[~s.role.isin(["wait", "once"])]
        .groupby(["venue", "market"])[
            ["fills", "hours", "missing", "above_one_pct", "exceeds_hour"]
        ]
        .sum()
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("dest", type=Path)
    cmd = parser.parse_args()
    a = Inputs(cmd.source)
    save(collect(a), a, cmd.dest)


if __name__ == "__main__":
    main()
