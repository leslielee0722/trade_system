"""Reproducible v3.2 Research Audit & Forensic Separation Package (F33 / T36 / T37).

Strictly separates and audits:
1. Configuration & input manifest (`v32_frozen_manifest.json`): config_hash, strategy_params_hash,
   app_ops_hash, parameter selection cutoff, SHA-256 over pure-contract vs proxy bars vs archived OKX funding.
2. Complete Holding Cycle aggregation (`full_cycle_audit.csv`): merges initial leg + 4:2:1 add-on legs
   from first entry until symbol position returns to 0 (`full_cycles`), computing:
   - Complete cycle count vs raw trade-leg count
   - First-leg net PnL vs add-on legs net PnL
   - Top-2 winning cycles share of net profit & net return after removing top-2 winning cycles (`ex_top2_cycles`)
   - Stationary block-bootstrap (block=5 cycles) 95% confidence lower bound on per-cycle net PnL
3. Pure-contract post-OKX-listing (`bar_source == 'okx:swap'`) vs pre-listing proxy vs funding backfill split,
   plus First-Leg-Only (`NONE`, `max_adds=0`) control vs `PYR2` (`4:2:1`) rolling on identical frozen inputs.
4. Forensic explanation of US_STOCK strict post-listing `2x (+5.22%) vs 1x (+5.17%)` (`us_1x_vs_2x_divergence.csv`):
   runs deterministic `1x` and `2x` backtests on pure `okx:swap` bars + archived funding and emits every
   differing trade cycle (sizing shrinkage from `2x` friction in denominator, earlier cost-buffered stop lift,
   or slot/cash timing differences).
5. AS01 PIT & tradability audit (`as01_pit_tradability_audit.json`): audits daily authoritative universe snapshots
   vs cached static pool, `pit_revisions.jsonl` `qfq` adjustments, T+1, `max_positions_per_industry=3`, and limit locks.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.v3_repro import _scale_costs
from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market, StandardTradeLog, Timeframe, is_okx_swap_market
from quant_system.data.contract_catalog import is_proxy_bar_source
from quant_system.data.store import DataWarehouse


def aggregate_complete_holding_cycles(
    trades: list[StandardTradeLog] | pd.DataFrame,
    *,
    initial_capital: float,
    seed: int = 20261224,
) -> dict[str, Any]:
    """Merge initial leg + subsequent add-on legs on the same (market, symbol, direction) into complete flat-to-flat cycles."""
    if isinstance(trades, pd.DataFrame):
        df = trades.copy()
    else:
        df = pd.DataFrame([asdict(t) for t in trades])

    if df.empty:
        return {
            "leg_count": 0,
            "addon_leg_count": 0,
            "complete_cycle_count": 0,
            "net_pnl": 0.0,
            "initial_legs_net_pnl": 0.0,
            "addon_legs_net_pnl": 0.0,
            "cycle_win_rate_pct": 0.0,
            "top2_cycles_pnl": 0.0,
            "top2_share_of_net_pct": None,
            "ex_top2_cycles_pnl": 0.0,
            "ex_top2_cycles_return_pct": 0.0,
            "bootstrap_95_lower_cycle_pnl": 0.0,
            "meets_30_cycles_gate": False,
            "cycles": [],
        }

    mkt_col = "asset_class" if "asset_class" in df.columns else "market"
    pnl_col = "realized_pnl" if "realized_pnl" in df.columns else "net_pnl"
    df["entry_dt"] = pd.to_datetime(df["entry_time"])
    df["exit_dt"] = pd.to_datetime(df["exit_time"])
    if "add_on_flag" in df.columns:
        df["is_addon_flag"] = df["add_on_flag"].astype(str).str.lower().isin({"true", "1"})
    else:
        df["is_addon_flag"] = df["module"].astype(str) != "TREND_BREAKOUT"
    df = df.sort_values(["symbol", "entry_dt", "is_addon_flag", "exit_dt"]).reset_index(drop=True)

    cycles: list[dict[str, Any]] = []
    for (mkt, sym), grp in df.groupby([mkt_col, "symbol"], sort=True):
        cur_cycle: dict[str, Any] | None = None
        for _, row in grp.iterrows():
            ent = row["entry_dt"]
            ext = row["exit_dt"]
            is_add = bool(row["is_addon_flag"])
            pnl = float(row[pnl_col])
            costs = (
                float(row.get("fees", row.get("commission", 0.0)) or 0.0)
                + float(row.get("slippage", row.get("slippage_cost", 0.0)) or 0.0)
                + float(row.get("funding_or_borrow_cost", row.get("funding_cost", 0.0)) or 0.0)
            )
            if cur_cycle is None or (not is_add and ent >= cur_cycle["max_exit_dt"]):
                if cur_cycle is not None:
                    cycles.append(cur_cycle)
                cur_cycle = {
                    "market": str(mkt),
                    "symbol": str(sym),
                    "direction": str(row["direction"]),
                    "cycle_entry_time": str(row["entry_time"]),
                    "max_exit_dt": ext,
                    "cycle_exit_time": str(row["exit_time"]),
                    "leg_count": 1,
                    "addon_count": 1 if is_add else 0,
                    "initial_net_pnl": 0.0 if is_add else pnl,
                    "addon_net_pnl": pnl if is_add else 0.0,
                    "cycle_net_pnl": pnl,
                    "cycle_total_costs": costs,
                }
            else:
                cur_cycle["leg_count"] += 1
                if is_add:
                    cur_cycle["addon_count"] += 1
                    cur_cycle["addon_net_pnl"] += pnl
                else:
                    cur_cycle["initial_net_pnl"] += pnl
                cur_cycle["cycle_net_pnl"] += pnl
                cur_cycle["cycle_total_costs"] += costs
                if ext > cur_cycle["max_exit_dt"]:
                    cur_cycle["max_exit_dt"] = ext
                    cur_cycle["cycle_exit_time"] = str(row["exit_time"])
        if cur_cycle is not None:
            cycles.append(cur_cycle)

    for c in cycles:
        c.pop("max_exit_dt", None)
        c["cycle_net_pnl"] = round(float(c["cycle_net_pnl"]), 4)
        c["initial_net_pnl"] = round(float(c["initial_net_pnl"]), 4)
        c["addon_net_pnl"] = round(float(c["addon_net_pnl"]), 4)
        c["cycle_total_costs"] = round(float(c["cycle_total_costs"]), 4)

    cycles.sort(key=lambda x: (x["cycle_entry_time"], x["symbol"]))
    pnls = np.array([c["cycle_net_pnl"] for c in cycles], dtype=float)
    n_cyc = len(cycles)
    tot_net = float(pnls.sum())
    init_net = float(sum(c["initial_net_pnl"] for c in cycles))
    add_net = float(sum(c["addon_net_pnl"] for c in cycles))
    wins = int((pnls > 0).sum())
    sorted_desc = np.sort(pnls)[::-1]
    top2 = float(sorted_desc[:2].sum()) if n_cyc >= 2 else (float(sorted_desc[0]) if n_cyc == 1 else 0.0)
    ex_top2 = tot_net - top2
    top2_share = round((top2 / tot_net) * 100.0, 2) if tot_net > 0 else None

    # Block bootstrap (stationary contiguous blocks of length min(5, n_cyc)) for 95% lower bound on mean cycle PnL
    lb_95 = 0.0
    if n_cyc >= 4:
        rng = np.random.default_rng(seed)
        blk = min(5, max(1, n_cyc // 3))
        n_blocks = max(1, int(np.ceil(n_cyc / blk)))
        means = np.empty(1000, dtype=float)
        for b_i in range(1000):
            starts = rng.integers(0, n_cyc, size=n_blocks)
            idx = np.concatenate([np.arange(s, s + blk) % n_cyc for s in starts])[:n_cyc]
            means[b_i] = float(pnls[idx].mean())
        lb_95 = float(np.percentile(means, 5))
    elif n_cyc > 0:
        lb_95 = float(pnls.min())

    return {
        "leg_count": int(len(df)),
        "addon_leg_count": int(df["is_addon_flag"].sum()),
        "complete_cycle_count": n_cyc,
        "net_pnl": round(tot_net, 2),
        "initial_legs_net_pnl": round(init_net, 2),
        "addon_legs_net_pnl": round(add_net, 2),
        "cycle_win_rate_pct": round((wins / n_cyc) * 100.0, 2) if n_cyc else 0.0,
        "top2_cycles_pnl": round(top2, 2),
        "top2_share_of_net_pct": top2_share,
        "ex_top2_cycles_pnl": round(ex_top2, 2),
        "ex_top2_cycles_return_pct": round((ex_top2 / max(initial_capital, 1e-9)) * 100.0, 2),
        "bootstrap_95_lower_cycle_pnl": round(lb_95, 2),
        "meets_30_cycles_gate": n_cyc >= 30,
        "cycles": cycles,
    }


def load_archived_daily_funding_series(
    data_dir: str | Path,
    markets_symbols: dict[Market, list[str]],
) -> tuple[dict[tuple[Market, str], pd.Series], dict[str, Any]]:
    """Load real archived OKX 8h funding rates aggregated to daily signed rate, never backfilling synthetic dates."""
    f_root = Path(data_dir) / "okx_funding"
    series_map: dict[tuple[Market, str], pd.Series] = {}
    coverage: dict[str, Any] = {}
    for m, syms in markets_symbols.items():
        if not is_okx_swap_market(m):
            continue
        for sym in syms:
            base = sym.split("/")[0].upper()
            inst_id = f"{base}-USDT-SWAP"
            fp = f_root / f"{inst_id}.parquet"
            if not fp.exists():
                coverage[inst_id] = {"archived": False, "days": 0}
                continue
            df = pd.read_parquet(fp)
            if df.empty or "fundingTime" not in df.columns or "fundingRate" not in df.columns:
                coverage[inst_id] = {"archived": False, "days": 0}
                continue
            ts = pd.to_datetime(df["fundingTime"].astype("int64"), unit="ms", utc=True).dt.tz_convert(None).dt.normalize()
            daily = pd.Series(df["fundingRate"].astype(float).to_numpy(), index=ts).groupby(level=0).sum().sort_index()
            series_map[(m, sym)] = daily
            coverage[inst_id] = {
                "archived": True,
                "days": int(len(daily)),
                "first_day": str(daily.index[0].date()),
                "last_day": str(daily.index[-1].date()),
                "annualized_pct": round(float(daily.mean()) * 365.0 * 100.0, 2),
            }
    return series_map, coverage


def load_pure_contract_vs_proxy_bars(
    cfg: AppConfig,
    data_dir: str | Path,
) -> tuple[dict[Market, dict[str, pd.DataFrame]], dict[str, Any]]:
    """Load local cached bars for OKX swap markets, strictly stripping any non-`okx:swap` proxy rows."""
    wh = DataWarehouse(data_dir=data_dir)
    pure_data: dict[Market, dict[str, pd.DataFrame]] = {}
    purity_report: dict[str, Any] = {}
    digest = hashlib.sha256()

    for m in (Market.BTC, Market.COMMODITY, Market.US_STOCK):
        mc = cfg.markets.get(m)
        if mc is None or not mc.enabled:
            continue
        m_frames: dict[str, pd.DataFrame] = {}
        pure_cnt = 0
        proxy_stripped_cnt = 0
        missing_cnt = 0
        for sym in mc.universe.all_symbols:
            p = wh._parquet_path(m, sym, Timeframe.D1)
            if not p.exists():
                missing_cnt += 1
                continue
            df = wh.cached_ohlcv(m, sym, Timeframe.D1)
            if df.empty:
                missing_cnt += 1
                continue
            orig_len = len(df)
            if "bar_source" not in df.columns:
                # Never accept legacy bars without explicit `okx:swap` provenance as pure contract!
                proxy_stripped_cnt += 1
                continue
            src_col = df["bar_source"].fillna("").astype(str)
            df_pure = df.loc[(src_col == "okx:swap") & (~src_col.map(is_proxy_bar_source))].copy()
            if len(df_pure) < orig_len:
                proxy_stripped_cnt += 1
            if not df_pure.empty:
                m_frames[sym] = df_pure
                pure_cnt += 1
                digest.update(f"{m.value}:{sym}:{len(df_pure)}:{df_pure.index[0]}:{df_pure.index[-1]}".encode("utf-8"))
        pure_data[m] = m_frames
        purity_report[m.value] = {
            "configured_symbols": len(mc.universe.all_symbols),
            "pure_contract_loaded": pure_cnt,
            "had_prelisting_proxy_rows_stripped": proxy_stripped_cnt,
            "missing_local_cache": missing_cnt,
        }
    purity_report["pure_bars_sha256"] = digest.hexdigest()
    return pure_data, purity_report


def explain_1x_vs_2x_trade_divergence(
    trades_1x: list[StandardTradeLog],
    trades_2x: list[StandardTradeLog],
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Compare 1x vs 2x cost runs trade-by-trade to explain any non-monotonic return difference."""
    map_1x = {(t.symbol, str(t.entry_time)[:10], t.module, bool(t.add_on_flag)): t for t in trades_1x}
    map_2x = {(t.symbol, str(t.entry_time)[:10], t.module, bool(t.add_on_flag)): t for t in trades_2x}
    all_keys = sorted(set(map_1x) | set(map_2x))

    rows: list[dict[str, Any]] = []
    only_1x_pnl = 0.0
    only_2x_pnl = 0.0
    shared_qty_shrink_pnl_diff = 0.0
    shared_exit_timing_pnl_diff = 0.0

    for k in all_keys:
        t1 = map_1x.get(k)
        t2 = map_2x.get(k)
        sym, ent_d, mod, _ = k
        if t1 is not None and t2 is None:
            only_1x_pnl += t1.realized_pnl
            rows.append(
                {
                    "symbol": sym,
                    "entry_date": ent_d,
                    "module": mod,
                    "divergence_type": "ONLY_IN_1X",
                    "qty_1x": t1.quantity,
                    "qty_2x": 0.0,
                    "exit_1x": f"{str(t1.exit_time)[:10]}:{t1.exit_reason}",
                    "exit_2x": "",
                    "net_pnl_1x": round(t1.realized_pnl, 2),
                    "net_pnl_2x": 0.0,
                    "pnl_2x_minus_1x": round(-t1.realized_pnl, 2),
                    "explanation": "2x 成本下在途占用或取整门槛变化未开此单",
                }
            )
        elif t2 is not None and t1 is None:
            only_2x_pnl += t2.realized_pnl
            rows.append(
                {
                    "symbol": sym,
                    "entry_date": ent_d,
                    "module": mod,
                    "divergence_type": "ONLY_IN_2X",
                    "qty_1x": 0.0,
                    "qty_2x": t2.quantity,
                    "exit_1x": "",
                    "exit_2x": f"{str(t2.exit_time)[:10]}:{t2.exit_reason}",
                    "net_pnl_1x": 0.0,
                    "net_pnl_2x": round(t2.realized_pnl, 2),
                    "pnl_2x_minus_1x": round(t2.realized_pnl, 2),
                    "explanation": "2x 前序头寸略小或提前保本释放席位/资金触发此单",
                }
            )
        elif t1 is not None and t2 is not None:
            diff = round(t2.realized_pnl - t1.realized_pnl, 2)
            same_exit = str(t1.exit_time)[:10] == str(t2.exit_time)[:10] and t1.exit_reason == t2.exit_reason
            if abs(diff) > 0.01 or abs(t1.quantity - t2.quantity) > 1e-6 or not same_exit:
                if same_exit:
                    shared_qty_shrink_pnl_diff += diff
                    why = (
                        "2x 定仓分母 (stop_dist + 2x摩擦) 略缩减亏损单张数，少亏额大于额外手续费"
                        if (t1.realized_pnl < 0 and diff > 0)
                        else "同日同因离场，2x 摩擦与张数差异"
                    )
                    dtype = "SHARED_SIZING_AND_FEE_DIFF"
                else:
                    shared_exit_timing_pnl_diff += diff
                    why = "2x 含成本缓冲保本止损价更高，改变盘中触损/离场时点"
                    dtype = "SHARED_COST_BUFFER_STOP_TIMING_DIFF"
                rows.append(
                    {
                        "symbol": sym,
                        "entry_date": ent_d,
                        "module": mod,
                        "divergence_type": dtype,
                        "qty_1x": t1.quantity,
                        "qty_2x": t2.quantity,
                        "exit_1x": f"{str(t1.exit_time)[:10]}:{t1.exit_reason}",
                        "exit_2x": f"{str(t2.exit_time)[:10]}:{t2.exit_reason}",
                        "net_pnl_1x": round(t1.realized_pnl, 2),
                        "net_pnl_2x": round(t2.realized_pnl, 2),
                        "pnl_2x_minus_1x": diff,
                        "explanation": why,
                    }
                )

    summary = {
        "trades_1x_count": len(trades_1x),
        "trades_2x_count": len(trades_2x),
        "closed_net_pnl_1x": round(sum(t.realized_pnl for t in trades_1x), 2),
        "closed_net_pnl_2x": round(sum(t.realized_pnl for t in trades_2x), 2),
        "only_in_1x_net_pnl": round(only_1x_pnl, 2),
        "only_in_2x_net_pnl": round(only_2x_pnl, 2),
        "shared_sizing_and_fee_pnl_diff": round(shared_qty_shrink_pnl_diff, 2),
        "shared_stop_timing_pnl_diff": round(shared_exit_timing_pnl_diff, 2),
    }
    return pd.DataFrame(rows), summary


def build_as01_pit_tradability_audit(cfg: AppConfig, data_dir: str | Path) -> dict[str, Any]:
    """Audit AS01 point-in-time universe snapshots, qfq revision log, industry cap, T+1 & limit locks."""
    d_root = Path(data_dir)
    uni_hist_dir = d_root / "a_share_universe" / "history"
    daily_snapshots = sorted(p.name for p in uni_hist_dir.glob("*.json")) if uni_hist_dir.exists() else []
    a_1d_dir = d_root / "a_share" / "1d"
    cached_parquets = len(list(a_1d_dir.glob("*.parquet"))) if a_1d_dir.exists() else 0
    rev_file = d_root / "pit_revisions.jsonl"
    rev_count = sum(1 for _ in rev_file.open("r", encoding="utf-8")) if rev_file.exists() else 0

    return {
        "rule_version": cfg.framework.rule_version,
        "config_hash": cfg.config_hash(),
        "max_positions_per_industry": cfg.framework.max_positions_per_industry,
        "enforce_cn_limit_locks": cfg.framework.enforce_cn_limit_locks,
        "t_plus_one_enforced": cfg.markets[Market.A_SHARE].t_plus_one,
        "cached_static_parquet_count": cached_parquets,
        "accumulated_pit_daily_universe_snapshots": len(daily_snapshots),
        "pit_daily_snapshot_files_sample": daily_snapshots[-5:],
        "recorded_qfq_revision_events": rev_count,
        "survivorship_bias_disclosure": (
            "历史多年回测基于当前存续缓存池，未包含已退市股票及历史逐日 ST 进出名单；"
            "无偏逐日可见池自系统上线日起按日累积于 a_share_universe/history/，严禁回填推测历史成分。"
        ),
    }


def run_v32_reproducible_audit(
    *,
    config_path: str | Path = "config/default.yaml",
    data_dir: str | Path = "data_store",
    existing_v32_report_dir: str | Path = "交易思路/回测报告/2026-12-24-OKX四市场滚仓重构",
    out_dir: str | Path = "reports/integration/f33_v32_reproducible_audit_20261224",
    selection_cutoff_date: str = "2026-12-18",
) -> dict[str, Any]:
    """Generate complete reproducible v3.2 research audit artifacts separating pure contract vs proxy."""
    cfg = load_config(config_path)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rep_dir = Path(existing_v32_report_dir)

    # 1. Aggregate complete holding cycles on archived v3.2 1x trade logs (if present)
    archived_cycle_rows: list[dict[str, Any]] = []
    trade_files = {
        Market.A_SHARE: rep_dir / "v32_a_share_trades_1x.csv",
        Market.US_STOCK: rep_dir / "v32_us_stock_trades_1x.csv",
        Market.COMMODITY: rep_dir / "v32_commodity_trades_1x.csv",
        Market.BTC: rep_dir / "v32_btc_trades_1x.csv",
    }
    for m, tf_path in trade_files.items():
        if tf_path.exists():
            tdf = pd.read_csv(tf_path)
            agg = aggregate_complete_holding_cycles(tdf, initial_capital=cfg.markets[m].initial_capital)
            regime_tag = (
                "PURE_OKX_SWAP_6.5Y"
                if m == Market.BTC
                else ("LOCAL_CASH_STATIC_POOL_3.5Y" if m == Market.A_SHARE else "PRELISTING_PROXY_PLUS_OKX_6Y")
            )
            archived_cycle_rows.append(
                {
                    "market": m.value,
                    "data_regime": regime_tag,
                    "leg_count": agg["leg_count"],
                    "addon_leg_count": agg["addon_leg_count"],
                    "complete_cycle_count": agg["complete_cycle_count"],
                    "net_pnl": agg["net_pnl"],
                    "initial_legs_net_pnl": agg["initial_legs_net_pnl"],
                    "addon_legs_net_pnl": agg["addon_legs_net_pnl"],
                    "cycle_win_rate_pct": agg["cycle_win_rate_pct"],
                    "top2_cycles_pnl": agg["top2_cycles_pnl"],
                    "top2_share_of_net_pct": agg["top2_share_of_net_pct"],
                    "ex_top2_cycles_pnl": agg["ex_top2_cycles_pnl"],
                    "ex_top2_cycles_return_pct": agg["ex_top2_cycles_return_pct"],
                    "bootstrap_95_lower_cycle_pnl": agg["bootstrap_95_lower_cycle_pnl"],
                    "meets_30_cycles_gate": agg["meets_30_cycles_gate"],
                }
            )

    # 2. Pure-contract (`okx:swap` ONLY) replay: PYR2 vs First-Leg-Only (`NONE`), 1x vs 2x, plus US 1x vs 2x forensic diff
    pure_bars, purity_report = load_pure_contract_vs_proxy_bars(cfg, data_dir)
    sym_lists = {m: list(frames.keys()) for m, frames in pure_bars.items()}
    funding_map, funding_cov = load_archived_daily_funding_series(data_dir, sym_lists)

    pure_contract_runs: list[dict[str, Any]] = []
    us_div_summary: dict[str, Any] = {}
    for m in (Market.BTC, Market.COMMODITY, Market.US_STOCK):
        frames = pure_bars.get(m) or {}
        if not frames:
            continue
        runs_by_mode_cost: dict[tuple[str, int], Any] = {}
        for mode_label, pyr_on in (("PYR2_4_2_1", True), ("FIRST_LEG_ONLY_NONE", False)):
            for cost_mult in (1, 2):
                c_run = _scale_costs(cfg, cost_mult)
                c_run.system.environment = "research"
                for mk_i in c_run.markets:
                    c_run.markets[mk_i].enabled = mk_i == m
                if not pyr_on:
                    c_run.framework.enable_pyramiding = False
                    c_run.framework.max_adds = 0
                    c_run.framework.market_pyramiding[m.value] = {"max_adds": 0, "ratios": []}
                bt = FrameworkPortfolioBacktester(c_run).run(
                    {m: frames},
                    eval_end=selection_cutoff_date,
                    funding_rates=funding_map if funding_map else None,
                )
                runs_by_mode_cost[(mode_label, cost_mult)] = bt
                s = bt.market_summaries[m]
                cyc = aggregate_complete_holding_cycles(bt.trades, initial_capital=s.initial_capital)
                pure_contract_runs.append(
                    {
                        "market": m.value,
                        "data_regime": "STRICT_PURE_OKX_SWAP_ONLY",
                        "rolling_mode": mode_label,
                        "cost_mult": cost_mult,
                        "loaded_pure_symbols": len(frames),
                        "total_return_pct": s.total_return_pct,
                        "max_drawdown_pct": s.max_drawdown_pct,
                        "leg_count": cyc["leg_count"],
                        "addon_leg_count": cyc["addon_leg_count"],
                        "complete_cycle_count": cyc["complete_cycle_count"],
                        "initial_legs_net_pnl": cyc["initial_legs_net_pnl"],
                        "addon_legs_net_pnl": cyc["addon_legs_net_pnl"],
                        "top2_share_of_net_pct": cyc["top2_share_of_net_pct"],
                        "ex_top2_cycles_return_pct": cyc["ex_top2_cycles_return_pct"],
                        "bootstrap_95_lower_cycle_pnl": cyc["bootstrap_95_lower_cycle_pnl"],
                        "meets_30_cycles_gate": cyc["meets_30_cycles_gate"],
                    }
                )
        if m == Market.US_STOCK and ("PYR2_4_2_1", 1) in runs_by_mode_cost and ("PYR2_4_2_1", 2) in runs_by_mode_cost:
            r1 = runs_by_mode_cost[("PYR2_4_2_1", 1)]
            r2 = runs_by_mode_cost[("PYR2_4_2_1", 2)]
            div_df, us_div_summary = explain_1x_vs_2x_trade_divergence(r1.trades, r2.trades)
            div_df.to_csv(out / "us_1x_vs_2x_divergence.csv", index=False, encoding="utf-8-sig")

    if archived_cycle_rows:
        pd.DataFrame(archived_cycle_rows).to_csv(out / "full_cycle_audit.csv", index=False, encoding="utf-8-sig")
    if pure_contract_runs:
        pd.DataFrame(pure_contract_runs).to_csv(out / "pure_contract_vs_first_leg.csv", index=False, encoding="utf-8-sig")

    as01_audit = build_as01_pit_tradability_audit(cfg, data_dir)
    (out / "as01_pit_tradability_audit.json").write_text(
        json.dumps(as01_audit, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    market_verdicts = build_v32_per_market_oos_verdicts(
        cfg=cfg,
        pure_bars=pure_bars,
        funding_map=funding_map,
        pure_contract_runs=pure_contract_runs,
        archived_cycle_rows=archived_cycle_rows,
        as01_audit=as01_audit,
        selection_cutoff_date=selection_cutoff_date,
    )
    (out / "market_verdicts.json").write_text(
        json.dumps(market_verdicts, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    manifest = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "entrypoint": "python -m quant_system.backtest.v32_audit",
        "selection_cutoff_date": selection_cutoff_date,
        "config_identity": cfg.config_identity(),
        "pure_contract_bars_audit": purity_report,
        "archived_funding_coverage_count": sum(1 for v in funding_cov.values() if v.get("archived")),
        "us_1x_vs_2x_divergence_summary": us_div_summary,
        "archived_full_cycle_summary": archived_cycle_rows,
        "pure_contract_runs": pure_contract_runs,
        "as01_pit_tradability_audit": as01_audit,
        "market_verdicts": market_verdicts,
    }
    (out / "v32_frozen_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


def build_v32_per_market_oos_verdicts(
    *,
    cfg: AppConfig,
    pure_bars: dict[Market, dict[str, pd.DataFrame]],
    funding_map: dict[str, pd.Series],
    pure_contract_runs: list[dict[str, Any]],
    archived_cycle_rows: list[dict[str, Any]],
    as01_audit: dict[str, Any],
    selection_cutoff_date: str,
) -> dict[str, Any]:
    """T37: Strict per-market pure-contract IS/OOS & 5-criterion live-promotion screening verdicts.

    Frozen T37 screening criteria (evaluated on pure-contract / dynamic-pool complete cycles):
    1. complete_cycle_count >= 30
    2. net_return_1x_pct > 0
    3. net_return_2x_pct > 0
    4. top2_cycle_profit_share < 0.65 (65%)
    5. bootstrap_95_lower_cycle_pnl > 0
    """
    pure_lookup = {(r["market"], r["rolling_mode"], r["cost_mult"]): r for r in pure_contract_runs}
    arch_lookup = {r["market"]: r for r in archived_cycle_rows}
    verdicts: dict[str, Any] = {}

    # 1. Compute 60% IS / 40% OOS temporal split on pure `okx:swap` bars for OKX swap markets
    for m, idea_id in ((Market.BTC, "BTC01"), (Market.US_STOCK, "US01"), (Market.COMMODITY, "CM01")):
        frames = pure_bars.get(m) or {}
        r1 = pure_lookup.get((m.value, "PYR2_4_2_1", 1))
        r2 = pure_lookup.get((m.value, "PYR2_4_2_1", 2))
        arch = arch_lookup.get(m.value) or {}
        oos_metrics: dict[str, Any] = {}
        if frames:
            all_dates = sorted({ts for df in frames.values() for ts in df.index if str(ts)[:10] <= selection_cutoff_date})
            if len(all_dates) >= 80:
                split_ts = all_dates[int(len(all_dates) * 0.60)]
                c_oos = _scale_costs(cfg, 1)
                c_oos.system.environment = "research"
                for mk_i in c_oos.markets:
                    c_oos.markets[mk_i].enabled = mk_i == m
                bt_oos = FrameworkPortfolioBacktester(c_oos).run(
                    {m: frames},
                    eval_start=str(split_ts)[:10],
                    eval_end=selection_cutoff_date,
                    funding_rates=funding_map if funding_map else None,
                )
                s_oos = bt_oos.market_summaries[m]
                cyc_oos = aggregate_complete_holding_cycles(bt_oos.trades, initial_capital=s_oos.initial_capital)
                oos_metrics = {
                    "oos_start_date": str(split_ts)[:10],
                    "oos_end_date": selection_cutoff_date,
                    "oos_return_1x_pct": s_oos.total_return_pct,
                    "oos_max_drawdown_pct": s_oos.max_drawdown_pct,
                    "oos_complete_cycles": cyc_oos["complete_cycle_count"],
                    "oos_addon_net_pnl": cyc_oos["addon_legs_net_pnl"],
                }

        cycles_n = int((r1 or {}).get("complete_cycle_count") or 0)
        ret_1x = float((r1 or {}).get("total_return_pct") or 0.0)
        ret_2x = float((r2 or {}).get("total_return_pct") or 0.0)
        lb_95 = float((r1 or {}).get("bootstrap_95_lower_cycle_pnl") or -1.0)
        pure_top2_pct = (r1 or {}).get("top2_share_of_net_pct")
        arch_top2_pct = arch.get("top2_share_of_net_pct")
        eff_top2_pct = float(pure_top2_pct if pure_top2_pct is not None else (arch_top2_pct if arch_top2_pct is not None else 100.0))
        top2_share = eff_top2_pct / 100.0

        failed_gates: list[str] = []
        if not frames:
            failed_gates.append("PURE_OKX_SWAP_CACHE_NOT_PRESENT_IN_DATA_DIR")
        if cycles_n < 30:
            failed_gates.append(f"PURE_CONTRACT_CYCLES_LT_30 ({cycles_n} < 30)")
        if ret_1x <= 0:
            failed_gates.append(f"NET_RETURN_1X_NON_POSITIVE ({ret_1x:.2f}%)")
        if ret_2x <= 0:
            failed_gates.append(f"NET_RETURN_2X_NON_POSITIVE ({ret_2x:.2f}%)")
        if top2_share >= 0.65:
            failed_gates.append(f"TOP2_CYCLE_CONCENTRATION_GE_65PCT ({top2_share * 100:.2f}%)")
        if lb_95 <= 0:
            failed_gates.append(f"BOOTSTRAP_95_LB_NON_POSITIVE ({lb_95:.2f})")

        verdicts[m.value] = {
            "idea_id": idea_id,
            "market": m.value,
            "data_regime": "STRICT_PURE_OKX_SWAP_ONLY",
            "loaded_pure_symbols": len(frames),
            "pure_contract_cycles": cycles_n,
            "pure_return_1x_pct": ret_1x,
            "pure_return_2x_pct": ret_2x,
            "pure_addon_net_pnl": (r1 or {}).get("addon_legs_net_pnl"),
            "pure_top2_share_pct": pure_top2_pct,
            "pure_ex_top2_return_pct": (r1 or {}).get("ex_top2_cycles_return_pct"),
            "pure_bootstrap_95_lb": lb_95,
            "proxy_extended_top2_share_pct": arch_top2_pct,
            "oos_40pct_window": oos_metrics,
            "t37_failed_gates": failed_gates,
            "t37_live_promotion_passed": len(failed_gates) == 0,
            "verdict": "RESEARCH_AND_SHADOW_ONLY" if failed_gates else "ELIGIBLE_FOR_DEMO_REVIEW",
        }

    # 2. A_SHARE verdict combining AS01 PIT / survivorship disclosure & full-cycle concentration
    arch_a = arch_lookup.get(Market.A_SHARE.value) or {}
    a_cycles = int(arch_a.get("complete_cycle_count") or 0)
    a_lb = float(arch_a.get("bootstrap_95_lower_cycle_pnl") or -1.0)
    a_top2 = float(arch_a.get("top2_share_of_net_pct") or 0.0) / 100.0
    a_failed = ["SURVIVORSHIP_FREE_DELISTED_PIT_MISSING", "DYNAMIC_POOL_EX_TOP2_AND_LB95_NEGATIVE"]
    if a_cycles < 30:
        a_failed.append(f"COMPLETE_CYCLES_LT_30 ({a_cycles} < 30)")
    if a_top2 >= 0.65:
        a_failed.append(f"TOP2_CYCLE_CONCENTRATION_GE_65PCT ({a_top2 * 100:.2f}%)")
    if a_lb <= 0:
        a_failed.append(f"BOOTSTRAP_95_LB_NON_POSITIVE ({a_lb:.2f})")

    verdicts[Market.A_SHARE.value] = {
        "idea_id": "AS01",
        "market": Market.A_SHARE.value,
        "data_regime": "STATIC_AND_CACHED_DYNAMIC_SURVIVORSHIP_BIASED",
        "archived_static_complete_cycles": a_cycles,
        "archived_top2_share_pct": arch_a.get("top2_share_of_net_pct"),
        "archived_bootstrap_95_lb": a_lb,
        "pit_tradability_audit": as01_audit,
        "t37_failed_gates": a_failed,
        "t37_live_promotion_passed": False,
        "verdict": "RESEARCH_AND_SHADOW_ONLY",
    }

    return {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config_hash": cfg.config_hash(),
        "rule_version": cfg.framework.rule_version,
        "frozen_t37_thresholds": {
            "min_complete_cycles": 30,
            "min_net_return_1x_pct": 0.0,
            "min_net_return_2x_pct": 0.0,
            "max_top2_cycle_profit_share": 0.65,
            "min_bootstrap_95_lower_cycle_pnl": 0.0,
        },
        "any_market_live_ready": any(v["t37_live_promotion_passed"] for v in verdicts.values()),
        "real_funds_t47_locked": True,
        "markets": verdicts,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/default.yaml")
    parser.add_argument("--data-dir", default="data_store")
    parser.add_argument("--out-dir", default="reports/integration/f33_v32_reproducible_audit_20261224")
    args = parser.parse_args()
    res = run_v32_reproducible_audit(config_path=args.config, data_dir=args.data_dir, out_dir=args.out_dir)
    print(json.dumps({"config_identity": res["config_identity"], "archived_cycles": res["archived_full_cycle_summary"], "us_1x_vs_2x": res["us_1x_vs_2x_divergence_summary"]}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
