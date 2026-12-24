"""Re-run AS01 against unchanged local 2,995-stock inputs and the CSI 300."""

import hashlib
import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path

import pandas as pd
from observed_run import record_run, save_run

from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.strategy_library import daily_inputs, research_config
from quant_system.core.config import load_config
from quant_system.core.industry_map import resolve_symbol_industry
from quant_system.core.models import Market

START = "2023-07-01"
END = "2026-12-17"
DATA = Path("data_store")
OUT = Path(__file__).resolve().parent / "as01"


def main():
    OUT.mkdir(exist_ok=True)
    base = load_config("config/default.yaml")
    market = Market.A_SHARE
    frames, benchmark, digest = daily_inputs(DATA, base, market, START, END)
    if len(frames) != 2995:
        raise RuntimeError(f"Expected 2,995 cached stocks, got {len(frames)}")
    names_path = DATA / "a_share" / "universe.parquet"
    metadata = pd.read_parquet(names_path)
    meta_map = metadata.set_index("symbol").to_dict("index")
    names = {
        s: str(meta_map[s]["name"])
        for s in frames
        if s in meta_map and pd.notna(meta_map[s]["name"])
    }
    industries = {
        s: resolve_symbol_industry(market, s, name=names.get(s, "")) for s in frames
    }
    inputs = pd.DataFrame(
        {
            "symbol": s,
            "name": names.get(s, ""),
            "industry": industries[s],
            "bars": len(df),
            "first": df.index[0],
            "last": df.index[-1],
            "has_raw_ohlc_and_factor": {"raw_open", "raw_close", "adj_factor"}
            <= set(df),
        }
        for s, df in frames.items()
    )
    inputs.to_csv(OUT / "universe.csv", index=False)
    bm_visible = benchmark.loc[START:END, "close"]
    manifest = {
        "config": base.config_identity(),
        "bars_source": str(DATA / "a_share" / "1d"),
        "bars_sha256": digest,
        "stocks": len(frames),
        "start": START,
        "end": END,
        "first_benchmark_trade_day": str(bm_visible.index[0].date()),
        "last_benchmark_trade_day": str(bm_visible.index[-1].date()),
        "benchmark": base.markets[market].benchmark,
        "benchmark_close_to_close_return_pct": round(
            float(bm_visible.iloc[-1] / bm_visible.iloc[0] - 1) * 100, 2
        ),
        "benchmark_end_vs_pre_start_close_return_pct": round(
            float(bm_visible.iloc[-1] / benchmark.loc[:START, "close"].iloc[-1] - 1)
            * 100,
            2,
        ),
        "independent_sizing": base.framework.per_market_independent_sizing,
        "per_market_drawdown_throttle": base.framework.per_market_dd_throttle,
        "industry_names_source": str(names_path),
        "industry_names_source_sha256": hashlib.sha256(
            names_path.read_bytes()
        ).hexdigest(),
        "industry_names_as_of": sorted(str(d) for d in metadata.trade_date.unique()),
        "industry_source": "Current cached names + repository curated/keyword resolver, unknowns receive per-symbol buckets",
        "stocks_with_name": len(names),
        "stocks_missing_name": len(frames) - len(names),
        "stocks_with_unclassified_industry": sum(
            v.startswith("A股未标注") for v in industries.values()
        ),
        "classified_industries": dict(
            sorted(
                Counter(
                    v for v in industries.values() if not v.startswith("A股未标注")
                ).items()
            )
        ),
        "industry_cap": base.framework.max_positions_per_industry,
        "symbol_count_ending_before_cutoff": int(
            (inputs["last"] < pd.Timestamp(END)).sum()
        ),
        "symbol_count_starting_after_eval_start": int(
            (inputs["first"] > pd.Timestamp(START)).sum()
        ),
        "stocks_with_raw_ohlc_and_factor": int(inputs.has_raw_ohlc_and_factor.sum()),
        "known_limits": [
            "Current stock selection and names, historical membership and daily ST unavailable",
            "Configured daily limit-lock approximation uses adjusted OHLC",
            "No full historical raw limit prices or authoritative industry classification",
        ],
    }
    (OUT / "inputs.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    )
    print(
        json.dumps(
            {
                key: manifest[key]
                for key in [
                    "stocks",
                    "stocks_with_name",
                    "stocks_missing_name",
                    "stocks_with_unclassified_industry",
                    "symbol_count_ending_before_cutoff",
                    "symbol_count_starting_after_eval_start",
                ]
            }
        ),
        flush=True,
    )
    summaries = []
    for cost in (1, 2):
        cfg = research_config(base, market, cost)
        engine = FrameworkPortfolioBacktester(cfg)
        result, opened, trades = record_run(
            engine,
            daily_data={market: frames},
            eval_start=START,
            eval_end=END,
            benchmark_data={market: benchmark},
            symbol_names=names,
            symbol_industries=industries,
        )
        detail = save_run(OUT, f"as01_{cost}x", result, opened, trades, market, frames)
        row = {
            "cost": cost,
            "research_identity": cfg.config_identity(),
            **asdict(result.market_summaries[market]),
            **detail,
        }
        summaries.append(row)
        (OUT / "summary.json").write_text(
            json.dumps(summaries, ensure_ascii=False, indent=2) + "\n"
        )
        print(json.dumps(row, ensure_ascii=False), flush=True)
    pd.DataFrame(summaries).to_csv(OUT / "summary.csv", index=False)


if __name__ == "__main__":
    main()
