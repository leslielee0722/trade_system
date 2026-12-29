"""Exercise the actual eight-book forward loop with frozen native bars and no network.

PYTHONPATH=src .venv/bin/python scripts/verify_combo78_forward.py SOURCE --output reports/combo78/forward.csv
"""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
from verify_combo78 import CACHE, ROLES, label, snapshot
from verify_depth77 import END, Archive, compare_frame, flow_path, history, hourly

from quant_system.core.models import Market
from quant_system.strategies.pools74 import combo, forward, quotes
from quant_system.strategies.pools74.swaps import B, C, U

STARTS = ("2026-01-01", "2025-07-01", "2023-12-25")
VENUES = ("okx", "binance")
THROUGH = datetime.fromisoformat(END).replace(tzinfo=UTC) + timedelta(days=1)


class HistoryFeed:
    def __init__(self, frames):
        self.signals, self.bars = frames
        self.mapping = {k[1]: k for row in self.bars.values() for k in row}
        if any(k != self.mapping[k[1]] for row in self.bars.values() for k in row):
            raise ValueError("Ambiguous symbol")
        self.volume = {}
        self.monthly_only = set()

    def day(self, day):
        return self.signals[pd.Timestamp(day)]

    def read(self, symbol, cursor, through):
        if cursor >= through:
            raise ValueError("Unclosed hour")
        key = self.mapping[symbol]
        rows = self.bars[pd.Timestamp(cursor.date())]
        if rows[key].tape[cursor.hour, 6]:
            raise ValueError("The shared feed requires native settlements")
        prices, size = hourly(rows, {}, [key], cursor.hour, 1, "close")
        if key[0] != B:
            self.volume[symbol] = cursor, size[key]
        if cursor.hour == 1 and key[0] == C:
            sig = self.day(cursor.date() - timedelta(days=1))[key]
            if sig.vote and not sig.direct:
                self.monthly_only.add((symbol, cursor))
        return prices[key]

    def capacity(self, symbol, cursor):
        date, volume = self.volume[symbol]
        if date != cursor:
            raise ValueError("Stale tape")
        return volume


def session(feed, start):
    begin = datetime.fromisoformat(start).replace(tzinfo=UTC)
    checkpoints = [begin]
    for first in pd.date_range(begin, THROUGH, freq="MS"):
        checkpoints.extend(
            first.to_pydatetime() + timedelta(hours=i) for i in (0, 1, 2)
        )
    checkpoints.append(THROUGH)
    state = None
    count = 0
    for cursor in sorted(set(checkpoints)):
        record = forward._advance(
            cursor, state, feed, feed.day, matched=True, limited=True, combined=True
        )
        state = json.loads(json.dumps(record, allow_nan=False))
        result = combo.summary(state)
        if len(result["books"]) != len(ROLES) or state["cursor"] != cursor.isoformat():
            raise ValueError("Incorrect roster or cursor")
        same = forward._advance(
            cursor, state, feed, feed.day, matched=True, limited=True, combined=True
        )
        if same != state:
            raise ValueError("Duplicate processing after a restart")
        count += 1
    return state, result, count


def compare(inputs, venue, start, state, result, checks, quotes):
    folder = CACHE / (venue + "_" + start)
    daily, orders = [
        pd.read_parquet(inputs.file(folder / (t + ".parquet")))
        for t in ("daily", "fills")
    ]
    groups = [x.groupby(["variant", "cost"], sort=False) for x in (daily, orders)]
    nav = pd.DataFrame(state["nav"])
    fills = pd.DataFrame(state["fills"])
    fills["date"] = pd.to_datetime(fills.date)
    rows = []
    for book in result["books"]:
        role = book["id"]
        expected, events = [
            g.get_group((label(role), 1)).reset_index(drop=True) for g in groups
        ]
        actual = fills[fills.plan == role].reset_index(drop=True)
        if not np.array_equal(pd.to_datetime(nav.date), expected.date) or len(
            events
        ) != len(actual):
            raise ValueError(
                ("Path lengths", venue, start, role, len(actual), len(events))
            )
        error = compare_frame(
            "forward",
            events,
            actual,
            ["date", "hour", "market", "symbol", "action", "side", "stage"],
            ["price", "fee", "quantity", "stop"],
        )
        gap = (nav[role] - expected.equity).abs().max()
        if (
            not np.isfinite(gap)
            or gap > 1e-6
            or abs(book["equity"] - expected.equity.iloc[-1]) > 1e-6
        ):
            raise ValueError(("NAV", venue, start, role, gap))
        rows.append(
            {
                "venue": venue,
                "start": start,
                "role": role,
                "days": len(nav),
                "fills": len(actual),
                "daily_error": gap,
                "fill_error": error,
                "summary_checks": checks,
                "vote_reads": quotes,
                "equity": book["equity"],
                "probe_cuts": book["probe_cuts"],
                "cm_opens": book["cm_opens"],
            }
        )
    return rows


def check_daily(inputs, folder, feed):
    # Verify the public daily parser too, using local resampled OKX history.
    # No requests are possible: there is no PublicTape or fallback loader.
    specs = [
        (B, Market.BTC, "BTC"),
        (C, Market.COMMODITY, "XAU"),
        (U, Market.US_STOCK, "AAPL"),
    ]
    markets = {}
    day = pd.Timestamp("2026-12-02")
    for _, kind, symbol in specs:
        path = inputs.file(flow_path("okx", symbol))
        df = pd.read_parquet(path).loc[: str(day.date())]
        d = (
            df[df.turnover > 0]
            .resample("D")
            .agg(
                {
                    "open": "first",
                    "high": "max",
                    "low": "min",
                    "close": "last",
                    "turnover": "sum",
                }
            )
        )
        d["bar_source"] = "okx:swap"
        out = folder / kind.value.lower() / "1d" / (symbol + ".parquet")
        out.parent.mkdir(exist_ok=True, parents=True)
        d.tail(120).to_parquet(out)
        markets[kind] = SimpleNamespace(universe=SimpleNamespace(all_symbols=[symbol]))
    cfg = SimpleNamespace(markets=markets)
    legacy = quotes.daily(folder, cfg, day.date())
    current = quotes.daily(folder, cfg, day.date(), monthly=True)
    for key, sig in current.items():
        ref = feed.day(day)[key]
        if legacy[key] != replace(sig, vote=0) or (sig.vote, sig.probe_line) != (
            ref.vote,
            ref.probe_line,
        ):
            raise ValueError(("Daily adapter", key, day, legacy[key], sig, ref))
        np.testing.assert_allclose(
            [sig.close, sig.atr, sig.cap],
            [ref.close, ref.atr, ref.cap],
            rtol=1e-12,
            atol=1e-7,
        )
    x = current[C, "XAU"]
    if not x.vote or x.direct:
        raise ValueError("Missing monthly-only decision")
    return {"day": str(day.date()), "signal": vars(x), "legacy": vars(legacy[C, "XAU"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    out = args.output
    out.parent.mkdir(exist_ok=True, parents=True)
    inputs = Archive(args.source)
    snapshot(inputs, VENUES, STARTS, out.with_suffix(".reference.sha256"))
    rows = []
    for v in VENUES:
        feed = HistoryFeed(history(inputs, v))
        for start in STARTS:
            feed.monthly_only.clear()
            s, r, n = session(feed, start)
            records = compare(inputs, v, start, s, r, n, len(feed.monthly_only))
            rows.extend(records)
            print(v, start, len(s["fills"]), n, len(feed.monthly_only), flush=True)
        if v == "okx":
            evidence = check_daily(inputs, out.parent / "daily", feed)
            out.with_suffix(".daily.json").write_text(
                json.dumps(evidence, indent=2, allow_nan=False)
            )
    df = pd.DataFrame(rows)
    df.to_csv(out, index=False)
    print(
        len(df),
        df.days.sum(),
        df.fills.sum(),
        df.daily_error.max(),
        df.fill_error.max(),
    )


if __name__ == "__main__":
    main()
