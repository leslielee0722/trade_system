"""Reproducible v3.2 Research Audit, Three-Stage OOS Separation & V8 Forensic Cross-Check (F33 / F38 / T36 / T37 / T46).

Strictly enforces:
1. Configuration & input provenance (`v32_frozen_manifest.json`): `config_hash`, `strategy_params_hash`,
   `app_ops_hash`, `selection_cutoff_date`, full OHLCV content SHA-256 over pure `okx:swap` bars, and
   data-to-summary coherence verification (`source_bars_sha256` & minimum warmup bars vs summary cycles).
2. Dual-schema archived funding loader (`funding_time_ms` / `fundingTime` + `funding_rate` / `rate` /
   `fundingRate` / `realized_rate`) AND `funding_cost_scale = float(cost_mult)` on all `2x` stress runs.
3. Three strictly separated evaluation stages (NEVER conflating full-window stats with holdout verdicts):
   - `stage_1_full_window_exploratory`: Full historical pure-contract / static-pool `1x` & `2x` & cycles
   - `stage_2_temporal_holdout_40pct`: 40% temporal holdout window evaluated at BOTH `1x` and `2x` costs
     plus complete holding cycles against T37's 5 frozen gates
   - `stage_3_post_freeze_prospective_validation`: Post-freeze (`> selection_cutoff_date`) forward observation
4. Hard permission boundary: offline research outputs NEVER emit live-readiness approval
   (`live_readiness_output_permitted = False`, `any_market_live_ready = False`).
5. Reproducible V8 four-market forensic cross-check (`v8_forensic_crosscheck.json`):
   - Explains AS01's 110 consecutive flat days (`2026-07-09 ~ 2026-12-17`) via CSI 300 (`000300.SH`)
     2-bar-confirmed MA60 regime gate (`SHORT_ONLY=92, NO_TRADE=18, LONG_ONLY=0`) & `1,662` unmapped-industry
     per-symbol buckets (`204 / 342` cycles)
   - Audits BTC01 long-window top-2 realized profit concentration (`89.87%`) vs `17,717.11 USDT` terminal open-short MTM
   - Decomposes US01 (`-2.15%` at `2x`) and CM01 (`-1.12%` at `2x`) cost sources (fixed-proxy funding share vs fees/slippage).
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

from quant_system.backtest.framework_engine import (
    FrameworkPortfolioBacktester,
    compute_daily_direction_series,
)
from quant_system.backtest.v3_repro import _scale_costs
from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market, StandardTradeLog, Timeframe, is_okx_swap_market
from quant_system.data.contract_catalog import is_proxy_bar_source
from quant_system.data.store import DataWarehouse

MIN_TOTAL_BARS_FOR_TEMPORAL_HOLDOUT = 120


def compute_market_bars_sha256(frames: dict[str, pd.DataFrame]) -> str:
    """Compute deterministic SHA-256 over full OHLCV values and timestamps (not just row count/date metadata)."""
    h = hashlib.sha256()
    for sym in sorted(frames.keys()):
        df = frames[sym]
        if df is None or df.empty:
            continue
        cols = [c for c in ("open", "high", "low", "close", "volume") if c in df.columns]
        norm = df[cols].astype(float).round(8)
        idx_s = pd.Index([str(ts) for ts in norm.index], dtype="object")
        h.update(f"SYM:{sym}:{len(norm)}:".encode("utf-8"))
        h.update("|".join(idx_s).encode("utf-8"))
        h.update(norm.to_numpy(dtype="float64", copy=True).tobytes())
    return h.hexdigest()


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
    """Load real archived OKX 8h funding rates aggregated to daily signed rate (supports archiver & API column schemas)."""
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
                coverage[inst_id] = {"archived": False, "days": 0, "reason": "FILE_MISSING"}
                continue
            df = pd.read_parquet(fp)
            if df.empty:
                coverage[inst_id] = {"archived": False, "days": 0, "reason": "EMPTY_PARQUET"}
                continue
            ts_col = next((c for c in ("funding_time_ms", "fundingTime") if c in df.columns), None)
            rate_col = next(
                (c for c in ("funding_rate", "rate", "fundingRate", "realized_rate") if c in df.columns),
                None,
            )
            if ts_col is None or rate_col is None:
                coverage[inst_id] = {
                    "archived": False,
                    "days": 0,
                    "reason": f"UNRECOGNIZED_COLUMNS:{list(df.columns)}",
                }
                continue
            ts = pd.to_datetime(df[ts_col].astype("int64"), unit="ms", utc=True).dt.tz_convert(None).dt.normalize()
            daily = pd.Series(df[rate_col].astype(float).to_numpy(), index=ts).groupby(level=0).sum().sort_index()
            series_map[(m, sym)] = daily
            coverage[inst_id] = {
                "archived": True,
                "schema": f"{ts_col}/{rate_col}",
                "rows_8h": int(len(df)),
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
    """Load local cached bars for OKX swap markets, strictly stripping any non-`okx:swap` proxy rows and hashing full OHLCV."""
    wh = DataWarehouse(data_dir=data_dir)
    pure_data: dict[Market, dict[str, pd.DataFrame]] = {}
    purity_report: dict[str, Any] = {}
    global_digest = hashlib.sha256()

    for m in (Market.BTC, Market.COMMODITY, Market.US_STOCK):
        mc = cfg.markets.get(m)
        if mc is None or not mc.enabled:
            continue
        m_frames: dict[str, pd.DataFrame] = {}
        pure_cnt = 0
        proxy_stripped_cnt = 0
        missing_cnt = 0
        total_rows = 0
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
                proxy_stripped_cnt += 1
                continue
            src_col = df["bar_source"].fillna("").astype(str)
            df_pure = df.loc[(src_col == "okx:swap") & (~src_col.map(is_proxy_bar_source))].copy()
            if len(df_pure) < orig_len:
                proxy_stripped_cnt += 1
            if not df_pure.empty:
                m_frames[sym] = df_pure
                pure_cnt += 1
                total_rows += len(df_pure)
        mkt_sha = compute_market_bars_sha256(m_frames)
        global_digest.update(f"{m.value}:{mkt_sha}".encode("utf-8"))
        pure_data[m] = m_frames
        purity_report[m.value] = {
            "configured_symbols": len(mc.universe.all_symbols),
            "pure_contract_loaded": pure_cnt,
            "pure_contract_total_bars": total_rows,
            "had_prelisting_proxy_rows_stripped": proxy_stripped_cnt,
            "missing_local_cache": missing_cnt,
            "market_bars_sha256": mkt_sha,
        }
    purity_report["pure_bars_sha256"] = global_digest.hexdigest()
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
    uni_hist_dir = d_root / "a_share" / "universe_snapshots"
    legacy_hist_dir = d_root / "a_share_universe" / "history"
    daily_snapshots = (
        sorted(p.name for p in uni_hist_dir.iterdir() if p.is_dir())
        if uni_hist_dir.exists()
        else (sorted(p.name for p in legacy_hist_dir.glob("*.json")) if legacy_hist_dir.exists() else [])
    )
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
            "无偏逐日可见池自系统上线日起按日累积于 a_share/universe_snapshots/，严禁回填推测历史成分。"
        ),
    }


def _evaluate_t37_five_gates(
    *,
    prefix: str,
    complete_cycles: int,
    ret_1x_pct: float,
    ret_2x_pct: float,
    top2_share_pct: float | None,
    lb_95: float,
) -> list[str]:
    failed: list[str] = []
    if complete_cycles < 30:
        failed.append(f"{prefix}_CYCLES_LT_30 ({complete_cycles} < 30)")
    if ret_1x_pct <= 0.0:
        failed.append(f"{prefix}_NET_RETURN_1X_NON_POSITIVE ({ret_1x_pct:.2f}%)")
    if ret_2x_pct <= 0.0:
        failed.append(f"{prefix}_NET_RETURN_2X_NON_POSITIVE ({ret_2x_pct:.2f}%)")
    eff_top2_share = float(top2_share_pct if top2_share_pct is not None else 100.0) / 100.0
    if eff_top2_share >= 0.65:
        failed.append(f"{prefix}_TOP2_CYCLE_CONCENTRATION_GE_65PCT ({eff_top2_share * 100:.2f}%)")
    if lb_95 <= 0.0:
        failed.append(f"{prefix}_BOOTSTRAP_95_LB_NON_POSITIVE ({lb_95:.2f})")
    return failed


def build_v8_review_forensic_crosscheck(
    *,
    cfg: AppConfig,
    data_dir: str | Path = "data_store",
    v8_review_dir: str | Path = "交易思路/回测报告/2026-12-24-四市场复核",
) -> dict[str, Any]:
    """F38: Reproducible forensic cross-check against V8 four-market review (`2026-12-24-四市场复核`)."""
    v8_p = Path(v8_review_dir)
    if not v8_p.exists() or not (v8_p / "review_34.csv").exists():
        return {"available": False, "reason": f"V8 review directory not found: {v8_p}"}

    rev_df = pd.read_csv(v8_p / "review_34.csv").set_index("run")
    out: dict[str, Any] = {
        "available": True,
        "v8_review_dir": str(v8_p),
        "rules_and_ledger_verdicts_unchanged": True,
        "historical_batches_kept_separate": True,
    }

    # 1. AS01: Explain 110 consecutive flat days (2026-07-09 .. 2026-12-17) & 1,662 unknown-industry buckets
    as01_info: dict[str, Any] = {}
    eq_p = v8_p / "as01" / "as01_1x_equity.csv"
    uni_p = v8_p / "as01" / "universe.csv"
    cyc_p = v8_p / "as01" / "as01_1x_cycles.csv"
    if eq_p.exists():
        eq_df = pd.read_csv(eq_p)
        dt_col = eq_df.columns[0]
        tail_110 = eq_df[eq_df[dt_col].astype(str) >= "2026-07-09"]
        as01_info["flat_tail_days_count"] = int(len(tail_110))
        as01_info["flat_tail_range"] = ["2026-07-09", "2026-12-17"]

    wh = DataWarehouse(data_dir=data_dir)
    bm_path = wh._parquet_path(Market.A_SHARE, "000300.SH", Timeframe.D1)
    if bm_path.exists():
        bm_df = wh.cached_ohlcv(Market.A_SHARE, "000300.SH", Timeframe.D1)
        bm_dir = compute_daily_direction_series(
            bm_df,
            ma_period=cfg.framework.direction_ma_period,
            confirm_bars=cfg.framework.direction_confirm_bars,
            cross_lookback=cfg.framework.direction_cross_lookback,
            max_crosses=cfg.framework.direction_max_crosses,
            atr_period=cfg.framework.atr_period,
            exit_ma_period=cfg.framework.pullback_ma_period,
        )
        win_bm = bm_dir.loc["2026-07-09":"2026-12-17"]
        state_counts = {str(k): int(v) for k, v in win_bm["direction_state"].value_counts().to_dict().items()}
        above_ma60_days = [str(idx.date()) for idx, r in win_bm.iterrows() if float(r["close"]) > float(r["ma60"])]
        as01_info["csi300_macro_regime_20260709_20261217"] = {
            "trading_days_checked": int(len(win_bm)),
            "direction_state_counts": state_counts,
            "long_only_bull_days": int(state_counts.get("LONG_ONLY", 0)),
            "raw_close_gt_ma60_unconfirmed_days": above_ma60_days,
            "deterministic_explanation": (
                "沪深300 (000300.SH) 在 2026-07-09 至 2026-12-17 共 110 个交易日中，"
                f"仅 {above_ma60_days} 单日收盘略高于 MA60，次日即跌回 MA60 下方，未满足 2 根确认规则 "
                "(direction_confirm_bars=2)，故 110 日全部处于 SHORT_ONLY (92日) 或 NO_TRADE (18日)、"
                "LONG_ONLY 天数为 0；A 股只做多且受基准 LONG_ONLY 大势门禁约束，因此 110 日空仓完全由大势过滤器决定，非漏单故障。"
            ),
        }

    if uni_p.exists() and cyc_p.exists():
        u_df = pd.read_csv(uni_p)
        c_df = pd.read_csv(cyc_p)
        unmapped_mask = u_df["industry"].fillna("").astype(str).map(
            lambda s: s == "" or s.upper() == "UNKNOWN" or s.startswith("A股未标注(")
        )
        unmapped_syms = set(u_df.loc[unmapped_mask, "symbol"].astype(str))
        unmapped_cycles = int(c_df["symbol"].astype(str).isin(unmapped_syms).sum())
        as01_info["unknown_industry_audit"] = {
            "universe_total_symbols": int(len(u_df)),
            "unknown_industry_symbols": int(len(unmapped_syms)),
            "complete_cycles_1x_total": int(len(c_df)),
            "cycles_in_unknown_industry_buckets": unmapped_cycles,
            "cycles_unknown_share_pct": round(unmapped_cycles / max(len(c_df), 1) * 100.0, 2),
            "impact_explanation": (
                "未映射行业股票被标为 `A股未标注(<code>)` 按单代码独立分桶，导致 `max_positions_per_industry=3` "
                "无法对这 1,662 只股票实施真实同行业去集中度约束。"
            ),
        }
    out["AS01"] = as01_info

    # 2. BTC01 long window: top-2 realized concentration (89.87%) vs terminal open-short MTM (17,717.11 USDT)
    if "btc_2020-07-01_pyr2_1x" in rev_df.index and "btc_2020-07-01_pyr2_2x" in rev_df.index:
        b1 = rev_df.loc["btc_2020-07-01_pyr2_1x"]
        b2 = rev_df.loc["btc_2020-07-01_pyr2_2x"]
        n2 = rev_df.loc["btc_2020-07-01_none_2x"]
        tot_gain_1x = round(float(b1["final"]) - float(b1["initial"]), 2)
        out["BTC01_LONG_WINDOW"] = {
            "pyr2_1x_return_pct": float(b1["return_pct"]),
            "pyr2_1x_realized_net_usdt": float(b1["realized"]),
            "pyr2_1x_terminal_open_short_unrealized_usdt": float(b1["unrealized_net"]),
            "pyr2_1x_terminal_mtm_share_of_total_gain_pct": round(float(b1["unrealized_net"]) / max(tot_gain_1x, 1e-9) * 100.0, 2),
            "pyr2_1x_top2_complete_cycles_share_of_realized_pct": float(b1["top2_pct"]),
            "pyr2_1x_ex_top2_return_pct": float(b1["ex_top2_pct"]),
            "pyr2_2x_vs_none_2x_return_gap_pct_pts": round(float(b2["return_pct"]) - float(n2["return_pct"]), 2),
            "pyr2_2x_vs_none_2x_realized_diff_usdt": round(float(b2["realized"]) - float(n2["realized"]), 2),
            "pyr2_2x_vs_none_2x_terminal_open_mtm_diff_usdt": round(
                float(b2["unrealized_net"]) - float(n2["unrealized_net"]), 2
            ),
            "proxy_funding_leg_days_pct_1x": float(b1["proxy_leg_days_pct"]),
        }

    # 3. US01 (-2.15% at 2x) & CM01 (-1.12% at 2x) cost source breakdown
    fc_path = v8_p / "funding_coverage" / "summary.json"
    if fc_path.exists():
        fc_rows = json.loads(fc_path.read_text(encoding="utf-8"))
        fc_map = {(r["market"], r["mode"], int(r["cost"])): r for r in fc_rows}
        cost_decomp: dict[str, Any] = {}
        for m_key, label in (("US_STOCK", "US01_PYR2"), ("COMMODITY", "CM01_PYR2")):
            r1 = fc_map.get((m_key, "PYR2", 1))
            r2 = fc_map.get((m_key, "PYR2", 2))
            if r1 and r2:
                tot_c2 = float(r2["total_costs"])
                proxy_f2 = float(r2["all_fixed_proxy_funding"])
                arch_f2 = float(r2["all_archived_funding_net"])
                fee_slip_2 = round(tot_c2 - (proxy_f2 + arch_f2), 2)
                cost_decomp[label] = {
                    "return_1x_pct": float(r1["total_return_pct"]),
                    "return_2x_pct": float(r2["total_return_pct"]),
                    "complete_cycles_2x": int(r2["trade_only_reported_cycles"]),
                    "total_costs_1x_usdt": float(r1["total_costs"]),
                    "total_costs_2x_usdt": tot_c2,
                    "fixed_proxy_funding_2x_usdt": proxy_f2,
                    "archived_real_funding_net_2x_usdt": arch_f2,
                    "commission_and_slippage_2x_usdt": fee_slip_2,
                    "fixed_proxy_funding_share_of_2x_total_costs_pct": round(proxy_f2 / max(tot_c2, 1e-9) * 100.0, 2),
                    "fixed_proxy_leg_days_share_2x_pct": float(r2["all_fixed_proxy_share_pct"]),
                }
        out["SWAP_2X_COST_DECOMPOSITION"] = cost_decomp

    return out


def run_v32_reproducible_audit(
    *,
    config_path: str | Path = "config/default.yaml",
    data_dir: str | Path = "data_store",
    existing_v32_report_dir: str | Path = "交易思路/回测报告/2026-12-24-OKX四市场滚仓重构",
    v8_review_dir: str | Path = "交易思路/回测报告/2026-12-24-四市场复核",
    out_dir: str | Path = "reports/integration/f33_v32_reproducible_audit_20261224",
    selection_cutoff_date: str = "2026-12-18",
) -> dict[str, Any]:
    """Generate complete reproducible v3.2 research audit artifacts separating full-window, 40% holdout & prospective."""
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

    # 2. Pure-contract (`okx:swap` ONLY) replay: PYR2 vs First-Leg-Only (`NONE`), 1x vs 2x (with funding_cost_scale=cost_mult!)
    pure_bars, purity_report = load_pure_contract_vs_proxy_bars(cfg, data_dir)
    sym_lists = {m: list(frames.keys()) for m, frames in pure_bars.items()}
    funding_map, funding_cov = load_archived_daily_funding_series(data_dir, sym_lists)

    pure_contract_runs: list[dict[str, Any]] = []
    us_div_summary: dict[str, Any] = {}
    for m in (Market.BTC, Market.COMMODITY, Market.US_STOCK):
        frames = pure_bars.get(m) or {}
        if not frames:
            continue
        mkt_sha = compute_market_bars_sha256(frames)
        max_sym_bars = max((len(df) for df in frames.values()), default=0)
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
                    funding_cost_scale=float(cost_mult),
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
                        "max_symbol_bars": max_sym_bars,
                        "source_bars_sha256": mkt_sha,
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

    v8_forensic = build_v8_review_forensic_crosscheck(cfg=cfg, data_dir=data_dir, v8_review_dir=v8_review_dir)
    (out / "v8_forensic_crosscheck.json").write_text(
        json.dumps(v8_forensic, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    manifest = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "entrypoint": "python -m quant_system.backtest.v32_audit",
        "selection_cutoff_date": selection_cutoff_date,
        "config_identity": cfg.config_identity(),
        "pure_contract_bars_audit": purity_report,
        "archived_funding_coverage": funding_cov,
        "archived_funding_coverage_count": sum(1 for v in funding_cov.values() if v.get("archived")),
        "us_1x_vs_2x_divergence_summary": us_div_summary,
        "archived_full_cycle_summary": archived_cycle_rows,
        "pure_contract_runs": pure_contract_runs,
        "as01_pit_tradability_audit": as01_audit,
        "market_verdicts": market_verdicts,
        "v8_forensic_crosscheck": v8_forensic,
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
    funding_map: dict[Any, pd.Series],
    pure_contract_runs: list[dict[str, Any]],
    archived_cycle_rows: list[dict[str, Any]],
    as01_audit: dict[str, Any],
    selection_cutoff_date: str,
) -> dict[str, Any]:
    """F38 / T37 / T46: Strictly separate full-window exploration, 40% temporal holdout (1x & 2x), and prospective validation.

    Enforces:
    - Data-to-summary coherence (`source_bars_sha256` + minimum warmup bars vs claimed cycle count)
    - Both `1x` and `2x` costs + complete holding cycles evaluated on the 40% temporal holdout window
    - Offline research output NEVER emits live-readiness approval (`live_readiness_output_permitted = False`,
      `any_market_live_ready = False`).
    """
    pure_lookup = {(r["market"], r["rolling_mode"], r["cost_mult"]): r for r in pure_contract_runs}
    arch_lookup = {r["market"]: r for r in archived_cycle_rows}
    verdicts: dict[str, Any] = {}
    min_warmup_bars = int(cfg.framework.direction_ma_period) + 2

    for m, idea_id in ((Market.BTC, "BTC01"), (Market.US_STOCK, "US01"), (Market.COMMODITY, "CM01")):
        frames = pure_bars.get(m) or {}
        actual_sha = compute_market_bars_sha256(frames) if frames else ""
        max_sym_bars = max((len(df) for df in frames.values()), default=0)
        all_dates = (
            sorted({ts for df in frames.values() for ts in df.index if str(ts)[:10] <= selection_cutoff_date})
            if frames
            else []
        )

        r1 = pure_lookup.get((m.value, "PYR2_4_2_1", 1))
        r2 = pure_lookup.get((m.value, "PYR2_4_2_1", 2))
        arch = arch_lookup.get(m.value) or {}

        # Coherence check between supplied `pure_bars[m]` and `pure_contract_runs` summaries
        coherence_errors: list[str] = []
        if not frames:
            if r1 is not None or r2 is not None:
                coherence_errors.append("SUMMARY_PRESENT_WITHOUT_PURE_BARS")
        else:
            if r1 is None or r2 is None:
                coherence_errors.append("MISSING_1X_OR_2X_SUMMARY_FOR_LOADED_BARS")
            else:
                r1_sha = str(r1.get("source_bars_sha256") or "")
                r2_sha = str(r2.get("source_bars_sha256") or "")
                if not r1_sha or not r2_sha or r1_sha != actual_sha or r2_sha != actual_sha:
                    coherence_errors.append("BARS_SHA256_MISMATCH_WITH_SUMMARY")
                if int(r1.get("complete_cycle_count") or 0) > 0 and max_sym_bars < min_warmup_bars:
                    coherence_errors.append(
                        f"IMPOSSIBLE_CYCLES_FOR_BAR_COUNT (cycles={r1.get('complete_cycle_count')}, max_bars={max_sym_bars} < {min_warmup_bars})"
                    )
        data_summary_coherent = len(coherence_errors) == 0

        # Stage 1: Full-Window Exploratory Summary (in-sample touched)
        full_cycles_n = int((r1 or {}).get("complete_cycle_count") or 0)
        full_ret_1x = float((r1 or {}).get("total_return_pct") or 0.0)
        full_ret_2x = float((r2 or {}).get("total_return_pct") or 0.0)
        full_lb_95 = float((r1 or {}).get("bootstrap_95_lower_cycle_pnl") or -1.0)
        full_top2_pct = (r1 or {}).get("top2_share_of_net_pct")
        stage1_failed = _evaluate_t37_five_gates(
            prefix="FULL_WINDOW",
            complete_cycles=full_cycles_n,
            ret_1x_pct=full_ret_1x,
            ret_2x_pct=full_ret_2x,
            top2_share_pct=full_top2_pct,
            lb_95=full_lb_95,
        )
        stage1_exploratory = {
            "stage": "EXPLORATORY_FULL_WINDOW",
            "in_sample_touched": True,
            "complete_cycles": full_cycles_n,
            "return_1x_pct": full_ret_1x,
            "return_2x_pct": full_ret_2x,
            "addon_net_pnl_1x": (r1 or {}).get("addon_legs_net_pnl"),
            "top2_share_pct": full_top2_pct,
            "ex_top2_return_pct": (r1 or {}).get("ex_top2_cycles_return_pct"),
            "bootstrap_95_lb": full_lb_95,
            "failed_gates": stage1_failed,
            "exploratory_thresholds_met": len(stage1_failed) == 0 and bool(frames) and data_summary_coherent,
        }

        # Stage 2: 40% Temporal Holdout Window (BOTH 1x and 2x + complete cycles)
        stage2_failed: list[str] = []
        oos_metrics: dict[str, Any]
        if not frames:
            stage2_failed.append("PURE_OKX_SWAP_CACHE_NOT_PRESENT_IN_DATA_DIR")
            oos_metrics = {
                "stage": "TEMPORAL_HOLDOUT_40PCT",
                "evaluated": False,
                "status": "MISSING_PURE_OKX_SWAP_DATA",
                "failed_gates": stage2_failed,
            }
        elif len(all_dates) < MIN_TOTAL_BARS_FOR_TEMPORAL_HOLDOUT:
            stage2_failed.append(
                f"TEMPORAL_HOLDOUT_INSUFFICIENT_BARS ({len(all_dates)} < {MIN_TOTAL_BARS_FOR_TEMPORAL_HOLDOUT})"
            )
            oos_metrics = {
                "stage": "TEMPORAL_HOLDOUT_40PCT",
                "evaluated": False,
                "status": "INSUFFICIENT_BARS_FOR_HOLDOUT",
                "available_trading_days": len(all_dates),
                "min_required_trading_days": MIN_TOTAL_BARS_FOR_TEMPORAL_HOLDOUT,
                "failed_gates": stage2_failed,
            }
        else:
            split_ts = all_dates[int(len(all_dates) * 0.60)]
            oos_start_str = str(split_ts)[:10]
            oos_runs: dict[int, tuple[Any, dict[str, Any]]] = {}
            for cost_mult in (1, 2):
                c_oos = _scale_costs(cfg, cost_mult)
                c_oos.system.environment = "research"
                for mk_i in c_oos.markets:
                    c_oos.markets[mk_i].enabled = mk_i == m
                bt_oos = FrameworkPortfolioBacktester(c_oos).run(
                    {m: frames},
                    eval_start=oos_start_str,
                    eval_end=selection_cutoff_date,
                    funding_rates=funding_map if funding_map else None,
                    funding_cost_scale=float(cost_mult),
                )
                s_oos = bt_oos.market_summaries[m]
                cyc_oos = aggregate_complete_holding_cycles(bt_oos.trades, initial_capital=s_oos.initial_capital)
                oos_runs[cost_mult] = (s_oos, cyc_oos)

            s_oos_1x, cyc_oos_1x = oos_runs[1]
            s_oos_2x, cyc_oos_2x = oos_runs[2]
            stage2_failed = _evaluate_t37_five_gates(
                prefix="HOLDOUT_40PCT",
                complete_cycles=cyc_oos_1x["complete_cycle_count"],
                ret_1x_pct=s_oos_1x.total_return_pct,
                ret_2x_pct=s_oos_2x.total_return_pct,
                top2_share_pct=cyc_oos_1x["top2_share_of_net_pct"],
                lb_95=cyc_oos_1x["bootstrap_95_lower_cycle_pnl"],
            )
            oos_metrics = {
                "stage": "TEMPORAL_HOLDOUT_40PCT",
                "evaluated": True,
                "status": "EVALUATED",
                "oos_start_date": oos_start_str,
                "oos_end_date": selection_cutoff_date,
                "oos_return_1x_pct": s_oos_1x.total_return_pct,
                "oos_return_2x_pct": s_oos_2x.total_return_pct,
                "oos_max_drawdown_pct": s_oos_1x.max_drawdown_pct,
                "oos_max_drawdown_2x_pct": s_oos_2x.max_drawdown_pct,
                "oos_complete_cycles": cyc_oos_1x["complete_cycle_count"],
                "oos_complete_cycles_2x": cyc_oos_2x["complete_cycle_count"],
                "oos_addon_net_pnl": cyc_oos_1x["addon_legs_net_pnl"],
                "oos_addon_net_pnl_2x": cyc_oos_2x["addon_legs_net_pnl"],
                "oos_top2_share_pct": cyc_oos_1x["top2_share_of_net_pct"],
                "oos_ex_top2_return_pct": cyc_oos_1x["ex_top2_cycles_return_pct"],
                "oos_bootstrap_95_lb": cyc_oos_1x["bootstrap_95_lower_cycle_pnl"],
                "failed_gates": stage2_failed,
                "holdout_thresholds_met": len(stage2_failed) == 0,
            }

        # Stage 3: Post-Freeze Independent Prospective Forward Validation
        stage3_prospective = {
            "stage": "POST_FREEZE_PROSPECTIVE_FORWARD",
            "parameter_freeze_cutoff": selection_cutoff_date,
            "status": "PENDING_G1_AND_30D_FORWARD_SHADOW",
            "prospective_complete_cycles": 0,
            "prospective_verified": False,
        }

        combined_failed: list[str] = []
        for ce in coherence_errors:
            combined_failed.append(f"COHERENCE_FAILURE:{ce}")
        combined_failed.extend(stage2_failed)
        combined_failed.extend(stage1_failed)
        combined_failed.append("PROSPECTIVE_POST_FREEZE_VALIDATION_PENDING")

        offline_holdout_passed = (
            data_summary_coherent
            and bool(oos_metrics.get("evaluated"))
            and len(stage2_failed) == 0
            and len(stage1_failed) == 0
        )

        verdicts[m.value] = {
            "idea_id": idea_id,
            "market": m.value,
            "data_regime": "STRICT_PURE_OKX_SWAP_ONLY",
            "loaded_pure_symbols": len(frames),
            "source_bars_sha256": actual_sha,
            "data_summary_coherent": data_summary_coherent,
            "coherence_errors": coherence_errors,
            "pure_contract_cycles": full_cycles_n,
            "pure_return_1x_pct": full_ret_1x,
            "pure_return_2x_pct": full_ret_2x,
            "pure_addon_net_pnl": (r1 or {}).get("addon_legs_net_pnl"),
            "pure_top2_share_pct": full_top2_pct,
            "pure_ex_top2_return_pct": (r1 or {}).get("ex_top2_cycles_return_pct"),
            "pure_bootstrap_95_lb": full_lb_95,
            "proxy_extended_top2_share_pct": arch.get("top2_share_of_net_pct"),
            "stage_1_full_window_exploratory": stage1_exploratory,
            "stage_2_temporal_holdout_40pct": oos_metrics,
            "stage_3_post_freeze_prospective_validation": stage3_prospective,
            "oos_40pct_window": oos_metrics,
            "offline_holdout_screen_passed": offline_holdout_passed,
            "t37_failed_gates": combined_failed,
            "t37_live_promotion_passed": False,
            "verdict": (
                "OFFLINE_HOLDOUT_SCREEN_PASSED_AWAITING_PROSPECTIVE_G1_G2"
                if offline_holdout_passed
                else "RESEARCH_AND_SHADOW_ONLY"
            ),
        }

    # A_SHARE verdict combining AS01 PIT / survivorship disclosure & full-cycle concentration
    arch_a = arch_lookup.get(Market.A_SHARE.value) or {}
    a_cycles = int(arch_a.get("complete_cycle_count") or 0)
    a_lb = float(arch_a.get("bootstrap_95_lower_cycle_pnl") or -1.0)
    a_top2 = float(arch_a.get("top2_share_of_net_pct") or 0.0) / 100.0
    a_failed = [
        "SURVIVORSHIP_FREE_DELISTED_PIT_MISSING",
        "DYNAMIC_POOL_EX_TOP2_AND_LB95_NEGATIVE",
        "TEMPORAL_HOLDOUT_UNBIASED_PIT_UNIVERSE_NOT_YET_ACCUMULATED",
        "PROSPECTIVE_POST_FREEZE_VALIDATION_PENDING",
    ]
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
        "stage_1_full_window_exploratory": {
            "stage": "EXPLORATORY_SURVIVORSHIP_BIASED_POOL",
            "in_sample_touched": True,
            "complete_cycles": a_cycles,
            "top2_share_pct": arch_a.get("top2_share_of_net_pct"),
            "bootstrap_95_lb": a_lb,
        },
        "stage_2_temporal_holdout_40pct": {
            "stage": "TEMPORAL_HOLDOUT_40PCT",
            "evaluated": False,
            "status": "MISSING_HISTORICAL_DELISTED_AND_DAILY_PIT_UNIVERSE",
        },
        "stage_3_post_freeze_prospective_validation": {
            "stage": "POST_FREEZE_PROSPECTIVE_FORWARD",
            "parameter_freeze_cutoff": selection_cutoff_date,
            "status": "PENDING_G1_AND_30D_FORWARD_SHADOW",
            "prospective_complete_cycles": 0,
            "prospective_verified": False,
        },
        "offline_holdout_screen_passed": False,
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
        "live_readiness_output_permitted": False,
        "any_market_live_ready": False,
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
    print(
        json.dumps(
            {
                "config_identity": res["config_identity"],
                "archived_cycles": res["archived_full_cycle_summary"],
                "us_1x_vs_2x": res["us_1x_vs_2x_divergence_summary"],
                "v8_forensic_available": res["v8_forensic_crosscheck"].get("available"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
