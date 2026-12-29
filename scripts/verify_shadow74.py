"""Offline parity check against the original, separately stored 7.4 hourly panels and fills.

Run from checkout with PYTHONPATH=src. SOURCE is a local research checkout with
reports/v35_periods/panels/test and the original dated 7.4 archive. No downloads.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.strategies.pools74.paired import NO_US, ROLES
from quant_system.strategies.pools74.swaps import LABELS, Pool, Quote, U, signal

START = {
    "": "2017-01-01",
    "_fees": "2022-03-01",
    "_3y": "2023-12-25",
    "_2026": "2026-01-01",
}
END = "2026-12-25"


def history(folder):
    # 7.4 stores median turnover, rather than all individual reported volumes.
    # Feed that stored capacity after independently recomputing price indicators.
    features = {}
    quotes = {}
    for subgroup in ("us", "cm", "btc"):
        base = folder / ("okx_" + subgroup)
        meta = json.loads((base / "info.json").read_text())

        def load(key, base=base):
            return np.load(base / (key + ".npy"), mmap_mode="r", allow_pickle=False)

        dates = pd.DatetimeIndex(load("dates"))
        x, h, offsets, assets, days, valid = map(
            load, ["px", "hours", "offsets", "asset", "day", "valid"]
        )
        for j, sym in enumerate(meta["symbols"]):
            a, b = offsets[j : j + 2]
            market = meta["market"]
            key = market, sym
            rows = np.flatnonzero(valid[a:b]) + a
            df = pd.DataFrame(
                x[rows, :4],
                index=dates[days[rows]],
                columns=["open", "high", "low", "close"],
            )
            df["turnover"] = 1.0
            for k, r in enumerate(rows):
                date = df.index[k]
                s = signal(market, sym, df.iloc[max(0, k - 119) : k + 1])
                if not s or not x[r, 12]:
                    continue
                if abs(s.atr - x[r, 9]) > 1e-6:
                    raise ValueError(("ATR", date, sym, s.atr, x[r, 9]))
                s = replace(s, cap=float(x[r, 5]), atr=float(x[r, 9]))
                features.setdefault(date, {})[key] = s
                quotes.setdefault(date, {})[key] = (h[r], assets[j], x[r, 4], s.close)
    return features, quotes


def inputs(rows, hour, keys, positions):
    q = {}
    for key in keys:
        h, terms, fac, closing = rows[key]
        op, hi, lo, _, _, positive, proxy, _, credit = h[hour]
        if proxy and key in positions:
            # The historical pre-2022 fallback was an expense in both directions.
            if positive or credit:
                raise ValueError("Mixed estimated and signed funding")
            positive = proxy * positions[key].side
        volume = float(np.isfinite(op))
        if not volume:
            op = lo = hi = closing
        # The stored tape has no hourly closes. Intraday orders use only the
        # available open, high and low. Session close is applied separately.
        q[key] = Quote(
            op,
            hi,
            lo,
            op,
            volume,
            terms[0] / fac,
            terms[1] / fac,
            positive + credit,
            terms[4],
        )
    return q


def run(frames, archive, suffix, plan, cost, *, role=None):
    dates = pd.date_range(START[suffix], END)
    features, quotes = frames
    base = (
        archive
        / ("单通道/逐窗" if plan == "once" else "趋势试仓/确认")
        / ("okx" + suffix)
    )
    filters = [
        ("cost", "=", cost),
        ("variant", "=", "N40-B300-L1" if plan == "once" else plan),
    ]
    if role is not None:
        if ROLES[role] != plan:
            raise ValueError("Invalid paired plan")
        base = archive / "美股归因" / "逐窗" / ("okx_equity_" + START[suffix])
        filters = [("cost", "=", cost), ("variant", "=", role + "_" + role[-1])]
    expected = pd.read_parquet(base / "daily.parquet", filters=filters).set_index(
        "date"
    )
    fills = pd.read_parquet(base / "fills.parquet", filters=filters).reset_index(
        drop=True
    )
    account = Pool(plan, cost)
    err = 0
    prev = 0
    for date in dates:
        prior = features.get(date - pd.Timedelta(days=1), {})
        if role in NO_US:
            prior = {k: v for k, v in prior.items() if k[0] != U}
        bars = quotes.get(date, {})
        for hour in range(24):
            keys = set(account.positions)
            if hour == 1:
                keys.update(k for k, v in prior.items() if v.direction(plan))
            if not keys:
                if hour == 0:
                    account.blocked.clear()
                continue
            q = inputs(bars, hour, keys, account.positions)
            account.process(date, hour, prior, q)
        account.close(features.get(date, {}))
        diff = max(
            abs(account.equity - expected.at[date, "equity"]),
            *(abs(v - expected.at[date, k + "_pnl"]) for k, v in account.pnl.items()),
        )
        if diff > 1e-5:
            raise ValueError(
                (
                    suffix,
                    plan,
                    cost,
                    date,
                    diff,
                    account.events[-3:],
                    fills[fills.date == date].to_dict("records")[:3],
                )
            )
        err = max(diff, err)
        for actual in account.events[prev:]:
            row = fills.iloc[prev]
            for key in ("date", "market", "symbol", "side", "action", "hour", "stage"):
                if actual[key] != row[key]:
                    raise ValueError(
                        (suffix, plan, cost, date, key, actual[key], row[key])
                    )
            for key in ("quantity", "price", "fee", "stop"):
                if abs(row[key] - actual[key]) > 1e-6:
                    raise ValueError(
                        (suffix, plan, cost, date, key, actual[key], row[key])
                    )
            prev += 1
    if prev != len(fills):
        raise ValueError("Missing fills")
    return {
        "window": START[suffix],
        "plan": role or plan,
        "cost": cost,
        "fills": prev,
        "days": len(dates),
        "max_error": err,
        "ending": account.equity,
    }


def main():
    args = argparse.ArgumentParser()
    args.add_argument("source", type=Path)
    args.add_argument("--output", type=Path)
    args.add_argument(
        "--paired",
        action="store_true",
        help="Check the four U/O forward comparisons against the 7.5 archive.",
    )
    opts = args.parse_args()
    frames = history(opts.source / "reports/v35_periods/panels/test")
    archive = opts.source / "交易思路/回测报告/2026-12-29-双池趋势与滚仓"
    if opts.paired:
        archive = archive.parent / "2026-12-29-双池增益验证"
    rows = []
    for suffix in ("_2026", "_3y", "_fees", ""):
        for key in ROLES if opts.paired else LABELS:
            for cost in (1, 2):
                row = run(
                    frames,
                    archive,
                    suffix,
                    ROLES.get(key, key),
                    cost,
                    role=key if opts.paired else None,
                )
                print(row, flush=True)
                rows.append(row)
    if opts.output:
        pd.DataFrame(rows).to_csv(opts.output, index=False)


if __name__ == "__main__":
    main()
