"""Research-only four-market controls. Never reads the ledger or sends orders."""

import argparse
import hashlib
import json
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

import pandas as pd

from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.strategy_library import daily_inputs
from quant_system.backtest.v3_repro import _scale_costs
from quant_system.core.asset_master import AssetMasterRegistry
from quant_system.core.config import load_config
from quant_system.core.models import Market
from quant_system.regime.ma60_filter import compute_daily_direction_series
from quant_system.strategies.framework_modules import prepare_execution_indicators

A, U, C, B = Market.A_SHARE, Market.US_STOCK, Market.COMMODITY, Market.BTC


class SnapshotLots(AssetMasterRegistry):
    """The engine stores base units. OKX quotes lotSz and minSz in contracts."""

    def __init__(self, cfg, specs):
        super().__init__(cfg)
        self.specs = specs

    def round_lot_quantity(self, market, symbol, raw_qty):
        if market == A:
            return super().round_lot_quantity(market, symbol, raw_qty)
        info = self.specs[self.get_by_symbol(market, symbol).okx_swap_id]
        size = Decimal(info["ctVal"])
        step = Decimal(info["lotSz"]) * size
        minimum = Decimal(info["minSz"]) * size
        if min(step, minimum) <= 0:
            raise ValueError("invalid contract specification")
        qty = Decimal(str(raw_qty)) // step * step
        return float(qty) if qty >= minimum else 0.0


def scenario(base, name, cost):
    cfg = _scale_costs(base, cost)
    cfg.system.environment = "research"
    fw = cfg.framework
    if fw.enable_pyramiding or fw.enable_tony_pyramid:
        raise ValueError("首仓实验不允许加仓")
    if name not in (
        "native",
        "base",
        "us_long",
        "btc_trail",
        "later_be",
        "trail_be",
        "cap",
        "no_funding",
        "no_heavy",
        "lower_risk",
    ):
        raise ValueError(name)
    if name in ("btc_trail", "trail_be"):
        fw.market_exit_mode["BTC"] = "MA20_TRAILING"
    if name in ("later_be", "trail_be"):
        fw.breakeven_trigger_r = 2
    if name == "us_long":
        cfg.markets[U].allow_short = False
    if name == "cap":
        fw.max_sub_account_trade_risk_pct = 0.015
    if name == "no_funding":
        for mc in cfg.markets.values():
            mc.funding_rate_8h = 0
    if name == "no_heavy":
        fw.high_conviction_risk_mult = 1
    if name == "lower_risk":
        fw.initial_risk_pct = 0.0035
    return cfg


def eligible_stocks(frames, bm, cfg, start):
    """Omit only symbols with no possible entry. Retain the full session calendar."""
    fw = cfg.framework
    if (
        not fw.enable_a_share_benchmark_gate
        or cfg.markets[A].allow_short
        or fw.tony_canonical_mode
        or fw.enable_ema21_pullback_addon_entry
    ):
        return frames
    trend = compute_daily_direction_series(
        bm,
        fw.direction_ma_period,
        fw.direction_confirm_bars,
        fw.direction_cross_lookback,
        fw.direction_max_crosses,
        fw.atr_period,
    )
    good = trend.loc[start:].query("direction_state == 'LONG_ONLY'").index
    days = set()
    keep = {}
    for symbol, df in frames.items():
        if not df.index.isin(list(days)).all():
            days.update(df.index)
            keep[symbol] = df
            continue
        close_break = df.close > df.high.rolling(fw.breakout_lookback).max().shift()
        possible = close_break & df.index.isin(good)
        if fw.enable_us_volume_confirm:
            avg = df.volume.rolling(fw.volume_confirm_window).mean().shift()
            possible &= (
                (df.volume >= avg * fw.volume_confirm_mult) | avg.isna() | (avg <= 0)
            )
        if not possible.any():
            continue
        if fw.market_bb_width_quantile.get(A.value, fw.bb_width_quantile) < 0.999:
            ind = prepare_execution_indicators(df, fw, market=A)
            coil = ind.squeeze_streak >= fw.market_bb_min_squeeze_bars.get(
                A.value, fw.bb_min_squeeze_bars
            )
            possible &= coil | coil.shift(1, fill_value=False)
        if possible.any():
            keep[symbol] = df
    return keep


def read_swaps(cfg, root, end):
    specs = json.loads((root / "specs.json").read_text())
    data = {}
    inputs = {}
    for m in (U, C, B):
        data[m] = {}
        for symbol in cfg.markets[m].universe.all_symbols:
            inst = symbol.split("/")[0] + "-USDT-SWAP"
            bars = pd.read_parquet(root / f"{inst}.parquet").loc[:end]
            first = pd.Timestamp(int(specs[inst]["listTime"]), unit="ms").normalize()
            if (
                bars.empty
                or bars.index[0] < first
                or bars.index[-1] != pd.Timestamp(end)
                or not bars.index.equals(pd.date_range(bars.index[0], end))
            ):
                raise ValueError(f"{inst} 行情缺失或跨越上市边界")
            data[m][symbol] = bars
            inputs[inst] = {
                **specs[inst],
                "count": len(bars),
                "first": str(bars.index[0].date()),
                "sha256": hashlib.sha256(
                    pd.util.hash_pandas_object(bars, index=True).values.tobytes()
                ).hexdigest(),
            }
    return data, inputs


def summarize(run, cfg, prefix):
    rows = []
    for m, summary in [(None, run.global_summary), *run.market_summaries.items()]:
        curve = run.equity_curve if m is None else run.market_curves[m]
        trades = [t for t in run.trades if m is None or t.asset_class == m.value]
        factor = 1.0 if m is not None else None
        pnls = [
            t.realized_pnl
            * (factor if factor is not None else cfg.fx_to_base(t.currency))
            for t in trades
        ]
        rows.append(
            {
                **prefix,
                "market": m.value if m else "GLOBAL",
                "currency": summary.currency,
                "initial": summary.initial_capital,
                "ret_pct": summary.total_return_pct,
                "dd_pct": summary.max_drawdown_pct,
                "gross_avg_pct": round(100 * curve.gross_leverage.mean(), 2),
                "flat_pct": round(100 * (curve.open_symbols == 0).mean(), 2),
                "closed": len(trades),
                "wins": sum(x > 0 for x in pnls),
                "net": summary.closed_net_pnl,
                "ex_top2": round(sum(sorted(pnls)[:-2]), 2),
                "open": summary.open_net_pnl,
                "long": summary.long_pnl,
                "short": summary.short_pnl,
                "costs": summary.total_costs,
                "funding": round(
                    sum(t.funding_or_borrow_cost * factor(t) for t in trades), 2
                ),
                "fees": round(sum(t.fees * factor(t) for t in trades), 2),
                "slippage": round(sum(t.slippage * factor(t) for t in trades), 2),
                "halt": run.risk_halt_triggered,
            }
        )
    return rows


def simulate(base, data, bench, specs, start, end, name, cost):
    cfg = scenario(base, name, cost)
    engine = FrameworkPortfolioBacktester(cfg)
    if name != "native":
        engine.assets = SnapshotLots(cfg, specs)
    run = engine.run(data, eval_start=start, eval_end=end, benchmark_data=bench)
    prefix = {"start": start, "end": end, "variant": name, "cost": cost}
    return run, summarize(run, cfg, prefix)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--bars", type=Path, required=True)
    parser.add_argument("--data", type=Path, default=Path("data_store"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--btc", action="store_true")
    parser.add_argument("--variants", nargs="+")
    parser.add_argument("--starts", nargs="+", default=["2026-01-01"])
    parser.add_argument("--end", default="2026-12-18")
    args = parser.parse_args()
    base = load_config(args.config)
    data, specs = read_swaps(base, args.bars, args.end)
    bench = {}
    manifest = {"config": base.config_hash(), "end": args.end, "swaps": specs}
    if args.btc:
        data = {B: data[B]}
        windows = [
            ("2020-07-01", "2022-12-31"),
            ("2023-01-01", "2024-12-31"),
            ("2025-01-01", args.end),
            ("2020-07-01", args.end),
        ]
        names = ["native", "base", "btc_trail", "later_be", "trail_be", "no_funding"]
    else:
        stocks, bm, sha = daily_inputs(args.data, base, A, min(args.starts), args.end)
        data[A] = (
            stocks if args.full else eligible_stocks(stocks, bm, base, min(args.starts))
        )
        bench[A] = bm
        manifest["a_share"] = {
            "count": len(stocks),
            "retained": len(data[A]),
            "sha256": sha,
        }
        print(manifest["a_share"], flush=True)
        windows = [(s, args.end) for s in args.starts]
        names = [
            "native",
            "base",
            "us_long",
            "btc_trail",
            "later_be",
            "trail_be",
            "cap",
            "no_heavy",
            "lower_risk",
            "no_funding",
        ]
    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / "inputs.json").write_text(json.dumps(manifest, indent=2) + "\n")
    rows = []
    for start, end in windows:
        for name in args.variants or names:
            for cost in (1, 2):
                run, summary = simulate(
                    base, data, bench, specs, start, end, name, cost
                )
                rows.extend(summary)
                print(
                    start,
                    end,
                    name,
                    cost,
                    summary[0]["ret_pct"],
                    summary[0]["dd_pct"],
                    flush=True,
                )
                if cost == 1:
                    file = f"{start}_{end}_{name}"
                    pd.DataFrame([asdict(t) for t in run.trades]).to_csv(
                        args.out / f"{file}.csv", index=False
                    )
                    run.equity_curve.to_csv(
                        args.out / f"{file}_nav.csv", index_label="date"
                    )
                pd.DataFrame(rows).to_csv(args.out / "summary.csv", index=False)


if __name__ == "__main__":
    main()
