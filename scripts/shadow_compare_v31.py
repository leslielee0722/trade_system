"""Read-only shadow comparator: local v3.1-four-market vs legacy v3.0-shadow baseline.

Strictly zero network, zero order execution, zero ledger writes.
Evaluates `decide_bar_portfolio` on identical local cached bars across all active markets
and exports `decision_diff.csv`, `summary.json`, and `README.md`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import pandas as pd

from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.strategies.decision_kernel import (
    BarDecision,
    decide_bar_portfolio,
    export_decision_diff_report,
)


def build_v30_baseline_from_v31(v31_cfg: AppConfig) -> AppConfig:
    """Construct the exact pre-v3.1 `v3.0-shadow` baseline parameters over the same market pools."""
    cfg = v31_cfg.model_copy(deep=True)
    fw = cfg.framework
    fw.rule_version = "v3.0-shadow"
    fw.per_market_independent_sizing = False
    fw.initial_risk_pct = 0.0055
    fw.idea_max_risk_pct = 0.0150
    fw.market_initial_risk_pct = {}
    fw.market_bb_width_quantile = {"A_SHARE": 0.30, "US_STOCK": 1.00, "COMMODITY": 1.00, "BTC": 1.00}
    fw.market_bb_min_squeeze_bars = {"A_SHARE": 3, "US_STOCK": 1, "COMMODITY": 1, "BTC": 1}
    fw.market_exit_mode = {"A_SHARE": "MA20_TRAILING", "US_STOCK": "MA20_TRAILING", "COMMODITY": "MA20_TRAILING", "BTC": "FIXED_2R"}
    fw.market_fixed_tp_r_mult = {"BTC": 4.0}
    fw.market_high_vol_risk_mult = {}
    fw.breakeven_trigger_r = 1.0
    fw.market_breakeven_trigger_r = {}
    fw.breakeven_include_cost_buffer = False
    fw.breakeven_counts_as_loss = True
    fw.max_entry_gap_atr = 0.5
    fw.market_max_entry_gap_atr = {}
    fw.max_portfolio_risk_pct = 0.08
    fw.max_correlated_us_risk_pct = 0.045
    fw.dd_tier1_pct = 0.10
    fw.dd_tier2_pct = 0.15
    cfg.risk.cooldown_bars = 5
    return cfg


def _load_local_visible_bars(
    wh: DataWarehouse,
    cfg: AppConfig,
    market: Market,
    *,
    as_of_date: str | None = None,
    swap_bars_dir: Path | None = None,
) -> tuple[dict[str, pd.DataFrame], pd.DataFrame | None]:
    mc = cfg.markets[market]
    visible: dict[str, pd.DataFrame] = {}

    if market == Market.A_SHARE:
        d_dir = Path(cfg.system.data_dir) / "a_share" / "1d"
        syms = [p.stem.replace("_", ".") for p in sorted(d_dir.glob("*.parquet")) if p.stem != "000300_SH"]
    else:
        syms = mc.universe.all_symbols

    for sym in syms:
        df: pd.DataFrame | None = None
        if swap_bars_dir is not None and market in {Market.BTC, Market.US_STOCK, Market.COMMODITY}:
            inst = f"{sym.split('/')[0]}-USDT-SWAP.parquet"
            sp = swap_bars_dir / inst
            if sp.exists():
                df = pd.read_parquet(sp)
        if df is None:
            p = wh._parquet_path(market, sym, Timeframe.D1)
            if p.exists():
                df = wh.cached_ohlcv(market, sym, Timeframe.D1)
        if df is not None and not df.empty:
            if as_of_date:
                df = df.loc[:as_of_date]
            if not df.empty:
                visible[sym] = df.iloc[-360:]

    bm_df: pd.DataFrame | None = None
    if mc.benchmark:
        if mc.benchmark in visible:
            bm_df = visible[mc.benchmark]
        else:
            bp = wh._parquet_path(market, mc.benchmark, Timeframe.D1)
            if bp.exists():
                b0 = wh.cached_ohlcv(market, mc.benchmark, Timeframe.D1)
                if as_of_date:
                    b0 = b0.loc[:as_of_date]
                if not b0.empty:
                    bm_df = b0.iloc[-360:]
    return visible, bm_df


def run_shadow_comparison(
    *,
    v31_config_path: str | Path = "config/default.yaml",
    data_dir: str | Path = "data_store",
    swap_bars_dir: str | Path | None = None,
    out_dir: str | Path = "reports/shadow_v31_vs_v30/latest",
    as_of_date: str | None = None,
    markets: list[Market] | None = None,
) -> dict[str, Any]:
    v31_cfg = load_config(v31_config_path)
    v31_cfg.system.data_dir = str(data_dir)
    v30_cfg = build_v30_baseline_from_v31(v31_cfg)

    wh = DataWarehouse(data_dir)
    swap_path = Path(swap_bars_dir) if swap_bars_dir and Path(swap_bars_dir).exists() else None
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    target_markets = markets or [Market.A_SHARE, Market.US_STOCK, Market.BTC]
    global_eq_base = sum(
        v31_cfg.markets[m].initial_capital * v31_cfg.fx_to_base(v31_cfg.markets[m].currency)
        for m in target_markets
        if m in v31_cfg.markets and v31_cfg.markets[m].enabled
    )

    all_v30: list[BarDecision] = []
    all_v31: list[BarDecision] = []
    market_stats: dict[str, Any] = {}

    for m in target_markets:
        if m not in v31_cfg.markets or not v31_cfg.markets[m].enabled:
            continue
        vis, bm = _load_local_visible_bars(wh, v31_cfg, m, as_of_date=as_of_date, swap_bars_dir=swap_path)
        if not vis:
            market_stats[m.value] = {"symbols": 0, "v30_enters": 0, "v31_enters": 0, "diffs": 0}
            continue
        free_cash = float(v31_cfg.markets[m].initial_capital)
        d30 = decide_bar_portfolio(
            config=v30_cfg,
            market=m,
            visible_bars=vis,
            benchmark_bars=bm,
            global_equity_base=global_eq_base,
            free_cash_ccy=free_cash,
        )
        d31 = decide_bar_portfolio(
            config=v31_cfg,
            market=m,
            visible_bars=vis,
            benchmark_bars=bm,
            global_equity_base=global_eq_base,
            free_cash_ccy=free_cash,
        )
        all_v30.extend(d30)
        all_v31.extend(d31)

        enter30 = [d for d in d30 if d.action == "ENTER"]
        enter31 = [d for d in d31 if d.action == "ENTER"]
        blk30 = [d for d in d30 if d.action == "BLOCKED"]
        blk31 = [d for d in d31 if d.action == "BLOCKED"]
        market_stats[m.value] = {
            "symbols": len(vis),
            "last_bar_date": max(str(df.index[-1].date()) for df in vis.values()),
            "v30_enters": len(enter30),
            "v31_enters": len(enter31),
            "v30_blocked": len(blk30),
            "v31_blocked": len(blk31),
            "v30_enter_symbols": [f"{d.symbol}({d.direction},q={d.quantity})" for d in enter30[:12]],
            "v31_enter_symbols": [f"{d.symbol}({d.direction},q={d.quantity})" for d in enter31[:12]],
        }

    diff_rep = export_decision_diff_report(all_v30, all_v31, output_csv=out_path / "decision_diff.csv")
    summary = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "read_only": True,
        "as_of_date": as_of_date or "LATEST_LOCAL_BAR",
        "v30_rule_version": v30_cfg.framework.rule_version,
        "v30_config_hash": v30_cfg.config_hash(),
        "v31_rule_version": v31_cfg.framework.rule_version,
        "v31_config_hash": v31_cfg.config_hash(),
        "compared_rows": diff_rep["compared_rows"],
        "diff_rows": diff_rep["unexplained_mismatches"],
        "markets": market_stats,
    }
    (out_path / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        f"# 影子对照报告 · {summary['v31_rule_version']} (`{summary['v31_config_hash']}`) vs {summary['v30_rule_version']} (`{summary['v30_config_hash']}`)",
        "",
        f"- 生成时间 (UTC): `{summary['generated_at_utc']}` | 截止口径: `{summary['as_of_date']}` | 只读无下单",
        f"- 对比标的总数: `{summary['compared_rows']}` | 决策/版本差异行: `{summary['diff_rows']}`（明细见 `decision_diff.csv`）",
        "",
        "| 市场 | 扫描标的数 | 最新 K 线日 | v3.0 批准入场 | v3.1 批准入场 | v3.0 拦截 | v3.1 拦截 | v3.1 拟入场示例 |",
        "|---|---:|---|---:|---:|---:|---:|---|",
    ]
    for m_name, st in market_stats.items():
        sample = ", ".join(st.get("v31_enter_symbols", [])[:5]) or "—"
        lines.append(
            f"| {m_name} | {st['symbols']} | {st.get('last_bar_date', '—')} | "
            f"{st['v30_enters']} | {st['v31_enters']} | {st.get('v30_blocked', 0)} | {st.get('v31_blocked', 0)} | {sample} |"
        )
    (out_path / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/default.yaml")
    parser.add_argument("--data", default="data_store")
    parser.add_argument("--swap-bars", default="reports/return_study/bars")
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    tag = args.as_of or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out_dir = args.out or f"reports/shadow_v31_vs_v30/{tag}"
    res = run_shadow_comparison(
        v31_config_path=args.config,
        data_dir=args.data,
        swap_bars_dir=args.swap_bars,
        out_dir=out_dir,
        as_of_date=args.as_of,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
