"""Check the 7.7 shadow engine using only local, frozen 7.6 reference data.

PYTHONPATH=src .venv/bin/python scripts/verify_depth77.py SOURCE --output reports/depth77/result.csv
Pass --venue binance for the second historical tape. Each path starts flat.
The simulation receives only market history, never archived orders or account state.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from hashlib import sha256
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.strategies.pools74.swaps import MARKETS, B, Quote, U, signal

REPORT = Path("交易思路/回测报告/2026-12-29-双池机会成本")
PERIODS = Path("reports/v35_periods")
STARTS = ("2017-01-01", "2022-03-01", "2023-12-25", "2026-01-01")
END = "2026-12-25"
ROLES = ("WU", "WO", "FU", "FO", "WB", "FB", "W1U", "W1O", "W0U", "W0O")
HOUR = pd.Timedelta(hours=1)
DAY = pd.Timedelta(days=1)
# The native panel is denominated in pre-split units. The mixed-price
# transition hour is never used for capacity, even as the previous hour.
SPLITS = {
    "okx": {
        "CRWD": ("2026-07-02 00", 4.0),
        "SNDK": ("2026-11-20 03", 8.0),
        "CYPH": ("2026-12-11 01", 0.1),
    },
    "binance": {
        "CRWD": ("2026-07-02 13", 4.0),
        "SNDK": ("2026-11-20 02", 8.0),
        "CYPH": ("2026-12-11 02", 0.1),
    },
}


class Archive:
    def __init__(self, source):
        self.source = source
        self.used = {}
        self.lock = dict(
            line.split("  ", 1)[::-1]
            for line in (source / REPORT / "SHA256SUMS").read_text().splitlines()
        )
        manifest = json.loads(self.file(REPORT / "共池限量/输入.json").read_text())
        self.lock.update(manifest["turnover"])
        self.lock.update(manifest["panels"])
        if manifest["rates"]["normal"] != 0.01:
            raise ValueError("Reference participation changed")

    def file(self, name):
        key = str(name)
        path = self.source / name
        if key not in self.used:
            actual = sha256(path.read_bytes()).hexdigest()
            if self.lock.get(key) != actual:
                raise ValueError(f"Missing or changed reference input {name}")
            self.used[key] = actual
        return path


def flow_path(venue, symbol):
    if venue == "okx":
        return PERIODS / "raw/okx_flow" / (symbol + "-USDT-SWAP.parquet")
    if symbol == "BTC":
        return Path("reports/v34_long/raw/external_btc/klines.parquet")
    return PERIODS / "raw/bn/klines" / (symbol + "USDT.parquet")


@dataclass
class Day:
    tape: np.ndarray
    volume: np.ndarray
    lot: np.ndarray
    prices: np.ndarray


def observations(raw, venue, symbol, dates, hours, asset):
    stamps = pd.DatetimeIndex(np.repeat(dates.values, 24)) + pd.to_timedelta(
        np.tile(np.arange(24), len(dates)), unit="h"
    )
    if raw.index.has_duplicates or not raw.index.is_monotonic_increasing:
        raise ValueError(("Bad hourly order", symbol))
    bars = raw.loc[stamps]
    amount = bars.turnover.to_numpy(float)
    units = bars["base" if venue == "okx" else "volume"].to_numpy(float)
    if not (
        np.isfinite(amount).all()
        and np.isfinite(units).all()
        and (amount >= 0).all()
        and (units >= 0).all()
    ):
        raise ValueError(("Invalid hourly turnover", symbol))
    daily_amount = amount.reshape(-1, 24).sum(axis=1)
    capacity = raw.turnover.copy()
    factor = np.ones(len(stamps))
    if symbol in SPLITS[venue]:
        cut, split = SPLITS[venue][symbol]
        at = pd.Timestamp(cut)
        capacity.loc[at] = 0.0
        factor[stamps > at] = split
    current = capacity.loc[stamps].to_numpy(float)
    previous = capacity.reindex(stamps - HOUR, fill_value=0).to_numpy(float)
    price = (
        np.divide(current, units, out=np.zeros_like(current), where=units > 0) * factor
    )
    # Normalize the terminal tick of a split hour separately. Its opening
    # terms are immaterial to execution because the capacity is zero.
    adjusted = bars[["open", "close"]].to_numpy(float) * factor[:, None]
    if symbol in SPLITS[venue]:
        adjusted[stamps == at, 1] *= split
        if venue == "binance" or symbol == "SNDK":
            adjusted[stamps == at, 0] *= split
    hourly = hours.reshape(-1, hours.shape[-1])
    op, hi, lo = hourly[:, :3].T
    if not np.array_equal(np.isfinite(op), units > 0):
        raise ValueError(("Missing quote", symbol))
    active = current > 0
    if np.any(active & ((price < lo * (1 - 1e-5)) | (price > hi * (1 + 1e-5)))):
        raise ValueError(("Unexpected VWAP scale", symbol))
    terms = np.column_stack(
        [asset[0] / factor, asset[1] / factor, np.full(len(factor), asset[4])]
    )
    return (
        daily_amount,
        np.column_stack([previous, current, price]).reshape(-1, 24, 3),
        terms.reshape(-1, 24, 3),
        adjusted.reshape(-1, 24, 2),
    )


def history(source, venue, *, derive=signal, lookback=120):
    if lookback not in (120, 121):
        raise ValueError("Unexpected daily observation count")
    features, quotes = {}, {}
    for group in ("btc", "cm", "us"):
        folder = PERIODS / "panels/test" / (venue + "_" + group)
        info = json.loads(source.file(folder / "info.json").read_text())

        def load(k, folder=folder):
            return np.load(
                source.file(folder / (k + ".npy")), mmap_mode="r", allow_pickle=False
            )

        dates = pd.DatetimeIndex(load("dates"))
        x, h, assets, days, valid, offset = map(
            load, ("px", "hours", "asset", "day", "valid", "offsets")
        )
        for j, sym in enumerate(info["symbols"]):
            market = info["market"]
            key = market, sym
            a, b = offset[j : j + 2]
            idx = dates[days[a:b]]
            raw = pd.read_parquet(source.file(flow_path(venue, sym)))
            amount, flow, lots, prices = observations(
                raw, venue, sym, idx, h[a:b], assets[j]
            )
            bars = pd.DataFrame(
                x[a:b, :4], index=idx, columns=["open", "high", "low", "close"]
            )
            bars["turnover"] = amount
            bars = bars[valid[a:b]]
            for k, r in enumerate(a + np.flatnonzero(valid[a:b])):
                stamp = bars.index[k]
                s = derive(market, sym, bars.iloc[max(k + 1 - lookback, 0) : k + 1])
                if s is None:
                    continue
                if not np.isclose(s.atr, x[r, 9], atol=1e-8, rtol=0) or not np.isclose(
                    s.cap, x[r, 5], atol=1e-7, rtol=1e-12
                ):
                    raise ValueError(
                        ("Daily indicators", sym, stamp, s.atr, x[r, 9], s.cap, x[r, 5])
                    )
                if x[r, 12]:
                    features.setdefault(stamp, {})[key] = s
                quotes.setdefault(stamp, {})[key] = Day(
                    h[r], flow[r - a], lots[r - a], prices[r - a]
                )
    return features, quotes


def funding(rate, credit, side, cost):
    # Some Binance observations include two settlements, e.g. NVDA funding
    # and a separate dividend credit. Apply the cost multiplier to outlays
    # independently, then express that total through the single Quote field.
    if cost == 1 or not (rate and credit):
        return rate + credit
    net = sum(v * cost if v > 0 else v for v in (side * rate, side * credit))
    return side * net / (cost if net > 0 else 1)


def hourly(rows, positions, keys, hour, cost, mark):
    quotes, volume = {}, {}
    for key in keys:
        day = rows[key]
        op, hi, lo, _, _, rate, proxy, _, credit = map(float, day.tape[hour])
        if proxy:
            if rate or credit or key[0] != B:
                raise ValueError("Mixed proxy and ordinary funding")
            # Pre-2022 proxy funding is an expense on either side.
            rate = proxy * positions[key].side if key in positions else 0.0
        active = float(np.isfinite(op))
        opening, close = map(float, day.prices[hour])
        if not active:
            op = opening
            lo, hi = min(op, close), max(op, close)
        step, minimum, value = map(float, day.lot[hour])
        quotes[key] = Quote(
            op,
            hi,
            lo,
            close if mark == "close" else op,
            active,
            step,
            minimum,
            funding(rate, credit, positions[key].side if key in positions else 1, cost),
            value,
        )
        if key[0] != B:
            volume[key] = tuple(map(float, day.volume[hour]))
    return quotes, volume


def reference(role):
    plan = role[0] + ("U" if role.endswith("U") else "O")
    arm = {"U": "BCU", "O": "BC", "B": "B"}[role[-1]]
    name = plan + "_" + arm + "_normal"
    if len(role) == 3:
        return "限量与滚仓", name + {"1": "_one", "0": "_zero"}[role[1]]
    return "共池限量", name


def restore(pool):
    data = json.loads(json.dumps(pool.dump(), allow_nan=False))
    other = type(pool).restore(data)
    if json.loads(json.dumps(other.dump(), allow_nan=False)) != data:
        raise ValueError("JSON restore changed live state")
    return other


def replay(engine, frames, start, role, cost, mark, *, end=END):
    features, history = frames
    pool = engine(role, cost)
    days, events, held = [], [], []
    restores = 0
    # Signed cash since each position opened. This calculation is independent
    # of Pool.mark() and records cycle P&L immediately after each fill.
    cash = {}
    unpriced = {}
    for day in pd.date_range(start, end):
        date = day.date().isoformat()
        prior = features.get(day - DAY, {})
        bars = history.get(day, {})
        for hour in range(24):
            keys = set(pool.positions)
            if hour == 1:
                keys.update(
                    k
                    for k, s in prior.items()
                    if s.direction(pool.plan) or (hasattr(s, "code") and s.code(True))
                )
            if not keys and hour > 1:
                continue
            quotes, volume = hourly(bars, pool.positions, keys, hour, cost, mark)
            for key, p in pool.positions.items():
                signed, proxy, credit = bars[key].tape[hour, [5, 6, 8]]
                for amount in (signed * p.side, proxy, credit * p.side):
                    cash[key] -= p.qty * amount * (cost if amount > 0 else 1)
            offset = len(pool.events)
            pool.process(date, hour, prior, quotes, volume)
            partial = False
            for k in pool.unpriced:
                if quotes[k].volume or not pool.positions[k].pending:
                    raise ValueError("An unpriced order must remain pending")
                unpriced.setdefault(k, day + hour * HOUR)
            for event in pool.events[offset:]:
                key = (event["market"], event["symbol"])
                px = event["price"]
                action = event["action"]
                entry = action in ("open", "add")
                if action == "open":
                    if key in cash:
                        raise ValueError("Overlapping cycles")
                    cash[key] = 0.0
                cash[key] += (
                    event["quantity"] * px * event["side"] * (-1 if entry else 1)
                    - event["fee"]
                )
                if key[0] != B:
                    previous, current, vwap = volume[key]
                    if (
                        abs(px - vwap) > 1e-8
                        or px * event["quantity"] > min(previous, current) * 0.01 + 1e-7
                    ):
                        raise ValueError(
                            ("Capacity", date, hour, key, volume[key], event)
                        )
                    partial |= action == "trim"
                qty = pool.positions[key].qty if key in pool.positions else 0.0
                net = cash[key] + qty * px * event["side"]
                if not qty:
                    del cash[key]
                inactive = "|".join(
                    k[1] for k in pool.positions if not quotes[k].volume
                )
                queued = unpriced.get(key)
                if not qty:
                    unpriced.pop(key, None)
                events.append(
                    {
                        **event,
                        "net": net,
                        "inactive": inactive,
                        "unpriced_since": queued,
                    }
                )
            if partial or pool.unpriced:
                pool = restore(pool)
                restores += 1
        pool.close(features.get(day, {}))
        if day.is_month_end or date == end:
            pool = restore(pool)
            restores += 1
        snapshot = {
            "date": day,
            "equity": pool.equity,
            "gross": pool.gross,
            "risk": sum(p.risk for p in pool.positions.values()),
            "fees": pool.fees,
            "funding": pool.carry,
        }
        for market in MARKETS:
            snapshot[market + "_pnl"] = pool.pnl[market]
            snapshot[market + "_gross"] = sum(
                p.gross for p in pool.positions.values() if p.market == market
            )
        days.append(snapshot)
        for key, p in pool.positions.items():
            if abs(cash[key] + p.mark * p.side * p.qty - p.cycle_net) > 1e-6:
                raise ValueError(("Cycle mismatch", date, key))
        held.append({k: p.side * p.qty for k, p in pool.positions.items()})
    orders = pd.DataFrame(events)
    orders["date"] = pd.to_datetime(orders.date)
    return pd.DataFrame(days), orders, held, restores, pool


def compare_frame(name, expected, actual, exact, numeric):
    for key in exact:
        equal = actual[key].eq(expected[key])
        if not equal.all():
            i = int(equal.idxmin())
            raise ValueError(
                (name, key, i, actual.iloc[i].to_dict(), expected.iloc[i].to_dict())
            )
    err = 0.0
    for key in numeric:
        gap = np.abs(expected[key].to_numpy(float) - actual[key].to_numpy(float))
        bad = np.flatnonzero((gap > 1e-6) | ~np.isfinite(gap))
        if len(bad):
            i = int(bad[0])
            raise ValueError(
                (name, key, i, actual.iloc[i].to_dict(), expected.iloc[i].to_dict())
            )
        err = max(err, float(gap.max(initial=0)))
    return err


def compare_positions(dates, orders, held):
    pending = iter(orders.itertuples())
    row = next(pending, None)
    expected = {}
    peak = 0.0
    for day, actual in zip(dates, held, strict=True):
        while row and row.date == day:
            key = (row.market, row.symbol)
            increment = row.side * row.quantity
            if row.action not in ("open", "add"):
                increment *= -1
            expected[key] = expected.get(key, 0.0) + increment
            if abs(expected[key]) < 1e-9:
                del expected[key]
            row = next(pending, None)
        if expected.keys() != actual.keys():
            raise ValueError(("Daily positions", day, actual, expected))
        for key, qty in actual.items():
            peak = max(peak, abs(expected[key] - qty))
    if row is not None or peak > 1e-8:
        raise ValueError(("Position quantity", peak))
    return peak


def verify(
    engine, inputs, frames, venue, start, role, cost, mark, changes, *, target=None
):
    daily, events, held, resets, account = replay(
        engine, frames, start, role, cost, mark
    )
    # Only the audit stage is allowed to read historical account paths.
    if target is None:
        family, variant = reference(role)
        folder = REPORT / family / "逐窗" / (venue + "_" + start)
    else:
        folder, variant = target

    def read(table):
        path = inputs.file(folder / (table + ".parquet"))
        return pd.read_parquet(
            path, filters=[("variant", "=", variant), ("cost", "=", cost)]
        ).reset_index(drop=True)

    records = read("daily")
    orders = read("fills")
    cycles = read("cycles")
    if len(daily) != len(records) or len(events) != len(orders):
        actual = events[["date", "hour", "market", "symbol", "action"]]
        ref = orders[actual.columns]
        raise ValueError(
            (
                "Path lengths",
                len(daily),
                len(records),
                len(events),
                len(orders),
                actual.ne(ref).any(axis=1).idxmax(),
            )
        )
    fill_err = compare_frame(
        "fill",
        orders,
        events,
        ["date", "hour", "market", "symbol", "action", "side", "stage"],
        ["price", "quantity", "fee", "stop", "net"],
    )
    gap = events[["equity", "gross"]] - orders[["equity", "gross"]]
    changed = gap.abs().max(axis=1) > 1e-6
    if (
        not np.isfinite(gap).all().all()
        or (changed & events.inactive.eq("")).any()
        or (mark == "open" and changed.any())
    ):
        raise ValueError(("Unexplained transaction mark change", gap[changed].head()))
    for i, r in events[changed].iterrows():
        # Audit valuation only after all orders have been generated. The
        # archived cases differ at a single idle, long-only US position.
        key = (U, r.inactive)
        bar = frames[1][r.date][key]
        if r.hour < 1 or bar.volume[r.hour, 1] != 0 or bar.volume[r.hour - 1, 1] <= 0:
            raise ValueError("Unexpected idle interval")
        prior_open, prior_close = bar.prices[r.hour - 1]
        earlier = orders.iloc[:i]
        trades = earlier[earlier.symbol.eq(r.inactive) & earlier.market.eq(U)]
        held_qty = float(np.where(trades.action.eq("open"), 1, -1) @ trades.quantity)
        calculated = held_qty * (prior_close - prior_open)
        if held_qty <= 0 or not np.allclose(
            gap.loc[i].to_numpy(), calculated, rtol=0, atol=1e-6
        ):
            raise ValueError(
                (
                    "Unexplained valuation difference",
                    key,
                    r.date,
                    r.hour,
                    gap.loc[i],
                    calculated,
                )
            )
        changes.append(
            {
                "venue": venue,
                "window": start,
                "role": role,
                "cost": cost,
                "date": r.date,
                "hour": r.hour,
                "symbol": r.symbol,
                "action": r.action,
                "inactive": r.inactive,
                "equity_gap": gap.at[i, "equity"],
                "gross_gap": gap.at[i, "gross"],
                "held_qty": held_qty,
                "prior_open": prior_open,
                "prior_close": prior_close,
                "calculated": calculated,
            }
        )
    daily_err = compare_frame(
        "day", records, daily, ["date"], [c for c in daily.columns if c != "date"]
    )
    qty_err = compare_positions(daily.date, orders, held)
    limits = events[events.market != B].reset_index(drop=True)
    attempts = read("attempts")
    actual = attempts[attempts.filled > 0].reset_index(drop=True)
    exits = attempts[attempts.reason != "open"]
    if len(actual) != len(limits):
        raise ValueError("Executed request count")
    queue_err = 0.0
    if len(actual):
        expected = actual.rename(
            columns={
                "prior_usdt": "prior_turnover",
                "turnover": "hour_turnover_usdt",
                "filled": "quantity",
            }
        )
        queue_err = compare_frame(
            "request",
            expected,
            limits,
            ["market", "symbol", "side", "reason"],
            ["budget", "requested", "prior_turnover", "hour_turnover_usdt", "quantity"],
        )
        stamp = limits.date + pd.to_timedelta(limits.hour, unit="h")
        if (
            not stamp.eq(expected.submitted).all()
            or not (stamp + HOUR).eq(expected.confirmed_at).all()
        ):
            raise ValueError("Submission or settlement clock")
    # No-quote signals now count waiting from first eligibility. They keep
    # the original sale priority when the first tradable quote arrives.
    legacy_wait = 0 if exits.empty else int(exits.wait_hours.max())
    expected_wait = legacy_wait
    wait_changes = []
    for i, r in limits[limits.unpriced_since.notna()].iterrows():
        old = actual.iloc[i]
        key = r.market, r.symbol
        missing = pd.date_range(
            r.unpriced_since, old.trigger, freq="h", inclusive="left"
        )
        if (
            old.reason != "signal"
            or not len(missing)
            or any(
                np.isfinite(frames[1][t.normalize()][key].tape[t.hour, 0])
                for t in missing
            )
        ):
            raise ValueError(("Unexpected start of waiting", old, r))
        new = int((old.confirmed_at - r.unpriced_since) / HOUR)
        if new != int(old.wait_hours) + len(missing):
            raise ValueError("Incorrect wait adjustment")
        expected_wait = max(expected_wait, new)
        if r.action != "trim":
            wait_changes.append(
                [r.symbol, str(r.unpriced_since), int(old.wait_hours), new]
            )
    top = records.equity.cummax().clip(lower=account.start)
    dd = 100 * (1 - records.equity / top).max()
    if (
        account.waiting
        or account.partial_fills != int(limits.action.eq("trim").sum())
        or account.longest_hours != expected_wait
        or abs(account.max_drawdown - dd) > 1e-7
    ):
        raise ValueError(
            (
                "Queue state or drawdown",
                account.longest_hours,
                account.partial_fills,
                account.max_drawdown,
                dd,
            )
        )
    opened = sum(p.cycle_net for p in account.positions.values())
    realized = account.equity - account.start - opened
    cycle_err = max(
        abs(realized - cycles[cycles.closed].net.sum()),
        abs(opened - cycles[~cycles.closed].net.sum()),
    )
    if (
        cycle_err > 1e-6
        or account.halt
        or len(cycles[~cycles.closed]) != len(account.positions)
    ):
        raise ValueError(("Terminal cycle mismatch", cycle_err))
    return {
        "venue": venue,
        "window": start,
        "role": role,
        "cost": cost,
        "variant": variant,
        "mark": mark,
        "mark_events": int(changed.sum()),
        "equity_mark_error": gap.equity.abs().max(),
        "gross_mark_error": gap.gross.abs().max(),
        "days": len(daily),
        "fills": len(events),
        "adds": int(events.action.eq("add").sum()),
        "partial": int((events.action.eq("trim") & events.market.ne(B)).sum()),
        "closed": int(cycles.closed.sum()),
        "remaining": len(account.positions),
        "restores": resets,
        "ending": account.equity,
        "realized": realized,
        "open_net": opened,
        "fees": account.fees,
        "funding": account.carry,
        **account.pnl,
        "max_error": max(fill_err, daily_err, cycle_err, queue_err),
        "queue_error": queue_err,
        "max_wait": account.longest_hours,
        "old_max_wait": legacy_wait,
        "unpriced_exits": len(wait_changes),
        "wait_changes": json.dumps(wait_changes),
        "dd_pct": account.max_drawdown,
        "daily_error": daily_err,
        "fill_error": fill_err,
        "qty_error": qty_err,
    }


def main():
    from quant_system.strategies.pools74.depth import DepthPool

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--venue", choices=["okx", "binance"], default="okx")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--mark",
        choices=["open", "close"],
        default="close",
        help="End-of-hour valuation. Use open to reproduce the historical tape's marks.",
    )
    opts = parser.parse_args()
    inputs = Archive(opts.source)
    frames = history(inputs, opts.venue)
    rows, changes = [], []
    for start, role, cost in product(reversed(STARTS), ROLES, (1, 2)):
        try:
            row = verify(
                DepthPool,
                inputs,
                frames,
                opts.venue,
                start,
                role,
                cost,
                opts.mark,
                changes,
            )
        except Exception as error:
            raise RuntimeError((opts.venue, start, role, cost)) from error
        print(start, role, cost, row["fills"], row["max_error"], flush=True)
        rows.append(row)
    results = pd.DataFrame(rows)
    opts.output.parent.mkdir(exist_ok=True, parents=True)
    results.to_csv(opts.output, index=False)
    pd.DataFrame(
        changes,
        columns=[
            "venue",
            "window",
            "role",
            "cost",
            "date",
            "hour",
            "symbol",
            "action",
            "inactive",
            "equity_gap",
            "gross_gap",
            "held_qty",
            "prior_open",
            "prior_close",
            "calculated",
        ],
    ).to_csv(opts.output.with_suffix(".marks.csv"), index=False)
    opts.output.with_suffix(".sha256").write_text(
        "".join(f"{digest}  {file}\n" for file, digest in sorted(inputs.used.items()))
    )
    print(
        len(results), results.days.sum(), results.fills.sum(), results.max_error.max()
    )


if __name__ == "__main__":
    main()
