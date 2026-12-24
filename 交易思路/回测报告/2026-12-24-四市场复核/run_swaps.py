"""Paired strict listing-window swaps, with observed flat-to-flat cycles."""

import hashlib
import json
from dataclasses import asdict
from pathlib import Path

import pandas as pd
from observed_run import funding_coverage, record_run, save_run

from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.return_review import SnapshotLots
from quant_system.backtest.v3_repro import _scale_costs
from quant_system.backtest.v32_audit import (
    aggregate_complete_holding_cycles,
    explain_1x_vs_2x_trade_divergence,
)
from quant_system.core.config import load_config
from quant_system.core.models import Market

ARCHIVE = Path("reports/okx_universe_20261224/okx_bars")
FUNDING = Path("data_store/okx_funding")
OUT = Path(__file__).resolve().parent / "swaps"
END = pd.Timestamp("2026-12-18")
WINDOWS = {
    Market.BTC: ("2020-07-01", "2026-02-25"),
    Market.COMMODITY: ("2025-04-09",),
    Market.US_STOCK: ("2026-02-25",),
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_inputs(cfg, specs):
    frames = {market: {} for market in WINDOWS}
    funding = {}
    input_rows = []
    for market, starts in WINDOWS.items():
        for symbol in cfg.markets[market].universe.all_symbols:
            key = (market, symbol)
            inst = symbol.split("/")[0] + "-USDT-SWAP"
            file = ARCHIVE / f"{inst}.parquet"
            bars = pd.read_parquet(file)
            listing = pd.Timestamp(int(specs[inst]["listTime"]), unit="ms")
            first_full_day = listing.ceil("D")
            if (
                not isinstance(bars.index, pd.DatetimeIndex)
                or not bars.index.is_unique
                or not bars.index.is_monotonic_increasing
            ):
                raise ValueError(f"Invalid UTC daily index: {inst}")
            if not bars.bar_source.eq("okx:swap").all():
                raise ValueError(f"Unexpected bar source: {inst}")
            if bars.index[0] < listing.normalize():
                raise ValueError(f"Archive contains pre-listing candle: {inst}")
            frames[market][symbol] = eligible = bars.loc[first_full_day:END]
            if eligible.empty or eligible.index[-1] != END:
                raise ValueError(f"Missing final candle: {inst}")
            expected = pd.date_range(eligible.index[0], END, freq="D")
            if not eligible.index.equals(expected):
                raise ValueError(f"Gap inside strict candle period: {inst}")
            if market != Market.BTC and eligible.index[0] != first_full_day:
                raise ValueError(
                    f"Archive starts after first full UTC listing day: {inst}"
                )
            funding_file = FUNDING / f"{inst}.parquet"
            daily_rate = pd.Series(dtype=float, index=pd.DatetimeIndex([]))
            count = 0
            intervals = []
            if funding_file.exists():
                archive_funding = pd.read_parquet(
                    funding_file, columns=["funding_time_ms", "rate"]
                )
                if (
                    not archive_funding.funding_time_ms.is_unique
                    or archive_funding.rate.isna().any()
                ):
                    raise ValueError(f"Invalid funding archive: {inst}")
                times = pd.to_datetime(
                    archive_funding.funding_time_ms, unit="ms", utc=True
                ).dt.tz_localize(None)
                events = pd.Series(
                    archive_funding.rate.to_numpy(), index=pd.DatetimeIndex(times)
                ).sort_index()
                intervals = sorted(
                    round(d, 2)
                    for d in (
                        events.index.to_series().diff().dropna() / pd.Timedelta(hours=1)
                    ).unique()
                )
                events = events.loc[
                    eligible.index[0] : END
                    + pd.Timedelta(days=1)
                    - pd.Timedelta(milliseconds=1)
                ]
                count = len(events)
                daily_rate = events.groupby(events.index.normalize()).sum()
                if not daily_rate.empty:
                    funding[key] = daily_rate
            input_row = {
                "market": market.value,
                "symbol": symbol,
                "instrument": inst,
                "list_time_utc": listing.isoformat() + "Z",
                "first_full_listing_day": first_full_day.date().isoformat(),
                "archive_first_bar": bars.index[0].date().isoformat(),
                "first_bar_used": eligible.index[0].date().isoformat(),
                "last_bar_used": eligible.index[-1].date().isoformat(),
                "strict_bar_count": len(eligible),
                "bar_sha256": digest(file),
                "funding_sha256": digest(funding_file)
                if funding_file.exists()
                else None,
                "funding_settlement_intervals_h": intervals,
                "funding_event_count_in_strict_bars": count,
                "funding_daily_count_in_strict_bars": len(daily_rate),
                "funding_first_date": daily_rate.index[0].date().isoformat()
                if len(daily_rate)
                else None,
                "funding_last_date": daily_rate.index[-1].date().isoformat()
                if len(daily_rate)
                else None,
                **specs[inst],
            }
            for start in starts:
                in_eval = eligible.loc[start:].index
                input_row[f"eval_days_{start}"] = len(in_eval)
                input_row[f"funding_days_{start}"] = len(
                    in_eval.intersection(daily_rate.index)
                )
            input_rows.append(input_row)
    return frames, funding, input_rows


def run_case(
    base,
    market,
    bars,
    specs,
    funding,
    start,
    mode,
    cost,
    *,
    output=OUT,
    risk=None,
    capture_funding=False,
    save_detailed=True,
):
    cfg = _scale_costs(base, cost)
    cfg.system.environment = "research"
    for key, account in cfg.markets.items():
        account.enabled = key == market
    if risk is not None:
        cfg.framework.market_initial_risk_pct[market.value] = risk
    if mode == "NONE":
        cfg.framework.enable_pyramiding = False
        cfg.framework.enable_tony_pyramid = False
        cfg.framework.max_adds = 0
        cfg.framework.market_pyramiding[market.value] = {"max_adds": 0, "ratios": []}
    engine = FrameworkPortfolioBacktester(cfg)
    engine.assets = SnapshotLots(cfg, specs)
    result, opened, trades = record_run(
        engine,
        capture_funding=capture_funding,
        daily_data={market: bars},
        eval_start=start,
        eval_end=END,
        funding_rates=funding,
        funding_cost_scale=cost,
    )
    sub = result.market_summaries[market]
    run_name = f"{market.value.lower()}_{start}_{mode.lower()}_{cost}x"
    if risk is not None:
        run_name += f"_risk_{risk * 100:g}pct"
    snapshot = (
        save_run(output, run_name, result, opened, trades, market, bars)
        if save_detailed
        else {}
    )
    accrual = (
        funding_coverage(output, run_name, opened, trades) if capture_funding else {}
    )
    curve = result.market_curves[market]
    if curve.index[-1] != END:
        raise RuntimeError(f"Wrong effective cutoff: {curve.index[-1]}")
    trade_only = aggregate_complete_holding_cycles(
        result.trades, initial_capital=sub.initial_capital
    )
    row = {
        "market": market.value,
        "window_requested_start": start,
        "first_nav_day": curve.index[0].date().isoformat(),
        "nav_cutoff": END.date().isoformat(),
        "mode": mode,
        "cost": cost,
        "config_hash": cfg.config_hash(),
        "base_risk_pct": cfg.framework.initial_risk_pct_for(market) * 100,
        "symbols": len(bars),
        "trade_only_reported_cycles": trade_only["complete_cycle_count"],
        **asdict(sub),
        **snapshot,
        **accrual,
    }
    print(json.dumps(row, ensure_ascii=False), flush=True)
    return row, result


def main():
    OUT.mkdir(exist_ok=True)
    base = load_config("config/default.yaml")
    specs_path = ARCHIVE / "specs.json"
    specs = json.loads(specs_path.read_text())
    frames, funding, input_rows = read_inputs(base, specs)
    (OUT / "inputs.json").write_text(
        json.dumps(
            {
                "config": base.config_identity(),
                "candle_archive": str(ARCHIVE),
                "spec_sha256": digest(specs_path),
                "archive_builder": "scripts/build_okx_universe.py, reusing same-contract data from scripts/refresh_swap_research.py where applicable",
                "listing_policy": "First full UTC day at or after recorded listTime. Incomplete listing-day bars removed. No cash, spot, or futures proxy.",
                "cutoff": "2026-12-18 candle inclusive, 2026-12-19 00:00Z close",
                "funding_archive": str(FUNDING),
                "funding_policy": "Sum UTC archived settlements into daily signed rate and apply to daily close notional. Configured fixed funding charges apply on missing archive days. Scale positive daily signed debits and fixed charges at 2x, preserve rebates. Daily model approximates intraday accrual.",
                "cost_policy": "Apply 1x and 2x commissions, slippage, fixed funding and positive archived daily funding debits",
                "exchange_lot_policy": "Use current frozen OKX ctVal × lotSz and minSz translated to base units",
                "universe_policy": "Current config only, historical instrument-selection bias remains",
                "independent_sizing": base.framework.per_market_independent_sizing,
                "instruments": input_rows,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    pd.DataFrame(input_rows).to_csv(OUT / "instruments.csv", index=False)
    rows = []
    for market, starts in WINDOWS.items():
        for start in starts:
            for mode in ("NONE", "PYR2"):
                results = {}
                for cost in (1, 2):
                    row, result = run_case(
                        base, market, frames[market], specs, funding, start, mode, cost
                    )
                    rows.append(row)
                    results[cost] = result
                if market == Market.US_STOCK:
                    differences, _ = explain_1x_vs_2x_trade_divergence(
                        results[1].trades, results[2].trades
                    )
                    differences.drop(columns="explanation").to_csv(
                        OUT / f"us_{mode.lower()}_cost_divergences.csv", index=False
                    )
    (OUT / "summary.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2) + "\n"
    )
    pd.DataFrame(rows).to_csv(OUT / "summary.csv", index=False)


if __name__ == "__main__":
    main()
