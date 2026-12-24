"""Moving-block intervals from existing research curves and flat-to-flat cycles."""

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "stats"
BLOCK_LENGTHS = (10, 20, 40)
REPETITIONS = 10000
SEED = 20261224


def dataset(directory, summary):
    def prefix(row):
        if directory.name == "as01":
            return f"as01_{row.cost}x"
        label = f"{row.market.lower()}_{row.window_requested_start}_{row.mode.lower()}_{row.cost}x"
        if directory.name == "sensitivity":
            label += f"_risk_{row.base_risk_pct:g}pct"
        return label

    for row in summary.itertuples(index=False):
        run = prefix(row)
        curve = pd.read_csv(
            directory / f"{run}_equity.csv", index_col="date", parse_dates=True
        )
        if not curve.index.is_monotonic_increasing or not curve.index.is_unique:
            raise RuntimeError(f"Invalid market calendar: {run}")
        cycles = pd.read_csv(
            directory / f"{run}_cycles.csv", parse_dates=["last_leg_exit_time"]
        )
        fully_flat = cycles.loc[cycles.complete]
        if (
            len(fully_flat) != row.complete_hold_cycles
            or not fully_flat.last_leg_exit_time.isin(curve.index).all()
        ):
            raise RuntimeError(f"Cycle count or exit dates mismatch: {run}")
        observed = fully_flat.groupby("last_leg_exit_time").closed_net_pnl.agg(
            ["sum", "count"]
        )
        daily = observed.reindex(curve.index, fill_value=0).rename(
            columns={"sum": "cycle_pnl", "count": "cycle_count"}
        )
        daily["return"] = curve.total_wealth.pct_change()
        daily.iloc[0, daily.columns.get_loc("return")] = (
            curve.total_wealth.iloc[0] / row.initial_capital - 1
        )
        yield run, row, daily


def sample_totals(arrays, block_length):
    """Sum daily columns along the same sampled calendar, with a truncated last block."""
    n = len(arrays)
    if n < block_length:
        raise RuntimeError(f"Only {n} days for block length {block_length}")
    blocks = (n + block_length - 1) // block_length
    starts = np.random.default_rng(SEED).integers(
        0, n - block_length + 1, size=(REPETITIONS, blocks)
    )
    lengths = np.full(blocks, block_length)
    lengths[-1] = n - (blocks - 1) * block_length
    prefix = np.vstack([np.zeros(arrays.shape[1]), np.cumsum(arrays, axis=0)])
    return (prefix[starts + lengths] - prefix[starts]).sum(axis=1)


def quantiles(values):
    if len(values) == 0:
        return np.nan, np.nan
    return np.quantile(values, [0.025, 0.975])


def cycle_rows(category, name, row, daily, draws, block_length):
    totals, counts = draws.T
    valid = counts > 0
    estimate = totals[valid] / counts[valid]
    lower, upper = quantiles(estimate)
    cycle_count = int(daily.cycle_count.sum())
    record = {
        "batch": category,
        "run": name,
        "market": getattr(row, "market", row.scope),
        "mode": getattr(row, "mode", "NONE"),
        "base_risk_pct": getattr(row, "base_risk_pct", 1.0),
        "cost": row.cost,
        "currency": row.currency,
        "first_market_day": daily.index[0].date(),
        "last_market_day": daily.index[-1].date(),
        "market_days": len(daily),
        "complete_cycles": cycle_count,
        "block_days": block_length,
        "expectancy_per_cycle": daily.cycle_pnl.sum() / cycle_count
        if cycle_count
        else np.nan,
        "ci95_lower": lower,
        "ci95_upper": upper,
        "valid_draws": int(valid.sum()),
        "zero_cycle_draws": int((~valid).sum()),
        "zero_cycle_draw_share_pct": float((~valid).mean() * 100),
    }
    return record


def main():
    OUT.mkdir(exist_ok=True)
    cycles = []
    pairs = []
    for category in ("swaps", "sensitivity", "as01"):
        directory = ROOT / category
        summary = pd.read_csv(directory / "summary.csv")
        runs = list(dataset(directory, summary))
        associated = {}
        for name, row, daily in runs:
            if category == "as01":
                key = ("A_SHARE", "2023-07-01", 1.0, row.cost)
            else:
                key = (
                    row.market,
                    row.window_requested_start,
                    row.base_risk_pct,
                    row.cost,
                )
            associated.setdefault(key, []).append((name, row, daily))
        for (market, start, risk, cost), group in associated.items():
            date_index = group[0][2].index
            if any(not daily.index.equals(date_index) for _, _, daily in group):
                raise RuntimeError(
                    f"Paired strategies differ in market dates: {market}, {start}, {risk}, {cost}"
                )
            by_mode = (
                {row.mode: daily for _, row, daily in group}
                if category != "as01"
                else {}
            )
            difference = (
                (by_mode["PYR2"]["return"] - by_mode["NONE"]["return"])
                if by_mode
                else None
            )
            daily_columns = [
                daily[["cycle_pnl", "cycle_count"]].to_numpy() for _, _, daily in group
            ]
            if difference is not None:
                daily_columns.append(difference.to_numpy().reshape(-1, 1))
            for block_length in BLOCK_LENGTHS:
                draws = sample_totals(np.column_stack(daily_columns), block_length)
                for position, (name, row, daily) in enumerate(group):
                    cycles.append(
                        cycle_rows(
                            category,
                            name,
                            row,
                            daily,
                            draws[:, position * 2 : (position + 1) * 2],
                            block_length,
                        )
                    )
                if difference is not None:
                    estimate = draws[:, -1] / len(date_index) * 10000
                    lower, upper = quantiles(estimate)
                    pairs.append(
                        {
                            "batch": category,
                            "market": market,
                            "requested_start": start,
                            "base_risk_pct": risk,
                            "cost": cost,
                            "first_market_day": date_index[0].date(),
                            "last_market_day": date_index[-1].date(),
                            "market_days": len(date_index),
                            "block_days": block_length,
                            "mean_daily_difference_bps": difference.mean() * 10000,
                            "ci95_lower_bps": lower,
                            "ci95_upper_bps": upper,
                            "pyr2_mean_daily_bps": by_mode["PYR2"]["return"].mean()
                            * 10000,
                            "none_mean_daily_bps": by_mode["NONE"]["return"].mean()
                            * 10000,
                            "bootstrap_draws": REPETITIONS,
                        }
                    )
    cycle_table = pd.DataFrame(cycles)
    pair_table = pd.DataFrame(pairs)
    if len(cycle_table) != 34 * len(BLOCK_LENGTHS) or len(pair_table) != 16 * len(
        BLOCK_LENGTHS
    ):
        raise RuntimeError("Unexpected count of run or pair intervals")
    cycle_table.to_csv(
        OUT / "cycle_expectancy_intervals.csv", index=False, float_format="%.8f"
    )
    cycle_table[
        [
            "batch",
            "run",
            "market",
            "block_days",
            "valid_draws",
            "zero_cycle_draws",
            "zero_cycle_draw_share_pct",
        ]
    ].to_csv(OUT / "zero_cycle_resamples.csv", index=False, float_format="%.8f")
    pair_table.to_csv(
        OUT / "pyr2_minus_none_daily_return_intervals.csv",
        index=False,
        float_format="%.8f",
    )
    print(
        f"{cycle_table.run.nunique()} distinct run names, {len(cycle_table)} cycle rows, {len(pair_table)} paired rows"
    )


if __name__ == "__main__":
    main()
