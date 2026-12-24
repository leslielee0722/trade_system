"""Reconcile archived outputs and build comparison tables without running a backtest."""

from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent


def check(condition, label):
    if not condition:
        raise ValueError(f"Reconciliation failed for {label}")


def main():
    stats = pd.read_csv(ROOT / "stats/cycle_expectancy_intervals.csv")
    pairs = pd.read_csv(ROOT / "stats/pyr2_minus_none_daily_return_intervals.csv")
    check(len(stats) == 102 and len(pairs) == 48, "interval counts")
    cover = pd.read_csv(ROOT / "funding_coverage/summary.csv")
    rows = []
    for batch in ("as01", "swaps", "sensitivity"):
        folder = ROOT / batch
        for record in pd.read_csv(folder / "summary.csv").to_dict("records"):
            name = record["scope"]
            mode = record.get("mode", "NONE")
            cost = record["cost"]
            start = record.get("window_requested_start", "2023-07-01")
            risk = record.get("base_risk_pct", 1.0)
            run = f"{name.lower()}_{start}_{mode.lower()}_{cost}x"
            if batch == "as01":
                run = f"as01_{cost}x"
            elif batch == "sensitivity":
                run += f"_risk_{risk:g}pct"
            trades = pd.read_csv(folder / f"{run}_trades.csv")
            curve = pd.read_csv(folder / f"{run}_equity.csv")
            legs = pd.read_csv(folder / f"{run}_legs.csv")
            cycles = pd.read_csv(folder / f"{run}_cycles.csv")
            closed = cycles.loc[cycles.complete]
            initial, final = record["initial_capital"], record["final_equity"]
            check(len(closed) == record["complete_hold_cycles"], run)
            check(len(trades) == record["trade_count"] == cycles.closed_legs.sum(), run)
            check(len(legs) == len(trades) + record["open_legs"], run)
            check(abs(trades.realized_pnl.sum() - record["closed_net_pnl"]) < 0.03, run)
            check(
                abs(legs.open_mark_net_pnl.sum() - record["open_net_pnl"]) < 0.02, run
            )
            check(
                abs(initial + record["closed_net_pnl"] + record["open_net_pnl"] - final)
                < 0.02,
                run,
            )
            check(abs(curve.total_wealth.iloc[-1] - final) < 0.02, run)
            check(
                abs((final / initial - 1) * 100 - record["total_return_pct"]) < 0.006,
                run,
            )
            interval = stats[(stats.run == run) & (stats.block_days == 20)]
            check(len(interval) == 1, run)
            interval = interval.iloc[0]
            check(
                abs(interval.expectancy_per_cycle - closed.closed_net_pnl.mean())
                < 0.0001,
                run,
            )
            fee = record
            if batch == "swaps":
                match = cover[
                    (cover.config_hash == record["config_hash"])
                    & (cover.window_requested_start == start)
                    & (cover.market == name)
                    & (cover["mode"] == mode)
                    & (cover.cost == cost)
                ]
                check(len(match) == 1 and match.iloc[0].final_equity == final, run)
                fee = match.iloc[0]
            if batch != "as01":
                check(
                    abs(
                        fee["all_archived_funding_net"]
                        + fee["all_fixed_proxy_funding"]
                        - legs.funding.sum()
                    )
                    < 0.02,
                    run,
                )
            rows.append(
                {
                    "run": run,
                    "market": name,
                    "mode": mode,
                    "risk_pct": risk,
                    "cost": cost,
                    "currency": record["currency"],
                    "first_day": curve.date.iloc[0],
                    "cutoff": curve.date.iloc[-1],
                    "initial": initial,
                    "final": final,
                    "return_pct": record["total_return_pct"],
                    "drawdown_pct": record["max_drawdown_pct"],
                    "cycles": len(closed),
                    "incomplete_cycles": record["incomplete_hold_cycles"],
                    "realized": record["closed_net_pnl"],
                    "unrealized_net": record["open_net_pnl"],
                    "realized_addons": record["addon_net_pnl"],
                    "top2_pct": record["top2_complete_winner_share_pct"],
                    "ex_top2_pct": record["complete_ex_top2_return_pct"],
                    "mean_per_cycle": interval.expectancy_per_cycle,
                    "lower95": interval.ci95_lower,
                    "upper95": interval.ci95_upper,
                    "proxy_leg_days_pct": fee.get("all_fixed_proxy_share_pct"),
                    "source": batch,
                }
            )
    data = pd.DataFrame(rows)
    check(len(data) == data.run.nunique() == 34, "unique runs")
    keys = ["market", "first_day", "cutoff", "risk_pct", "cost", "initial", "source"]
    comparison = data[data["mode"] == "NONE"].merge(
        data[data["mode"] == "PYR2"],
        on=keys,
        suffixes=("_none", "_pyr2"),
        validate="one_to_one",
    )
    comparison["delta_pp"] = (
        (comparison.final_pyr2 - comparison.final_none) / comparison.initial * 100
    )
    comparison["realized_delta"] = comparison.realized_pyr2 - comparison.realized_none
    comparison["unrealized_delta"] = (
        comparison.unrealized_net_pyr2 - comparison.unrealized_net_none
    )
    check(len(comparison) == 16, "pairs")
    data.to_csv(ROOT / "review_34.csv", index=False, float_format="%.4f")
    fields = keys + [
        "return_pct_none",
        "return_pct_pyr2",
        "delta_pp",
        "drawdown_pct_none",
        "drawdown_pct_pyr2",
        "realized_delta",
        "unrealized_delta",
        "realized_addons_pyr2",
    ]
    comparison[fields].to_csv(ROOT / "pairs_16.csv", index=False, float_format="%.4f")
    print("34 simulations and 16 matched comparisons reconciled.")


if __name__ == "__main__":
    main()
