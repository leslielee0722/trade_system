"""Version-Controlled Paired Research Re-Computation & Offline Replay Packager (T23).

Runs controlled paired comparisons on IDENTICAL fixed inputs (`2023-07-01 ~ 2026-12-18`),
never mutates parameters mid-comparison, produces `comparison.md`, `market_verdicts.json`,
and a fully offline-recomputable `replay.zip` verified on BOTH file integrity AND recomputation.
"""

from __future__ import annotations

import csv
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from typing import Any

import pandas as pd
import yaml

from quant_system.backtest.extended_archive import (
    serialize_ohlcv_csv,
    verify_bundle_offline,
    write_extended_bundle,
)
from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.market_validation import (
    evaluate_leave_one_market_out,
    evaluate_market_verdict,
    merge_trades_into_cycles,
)
from quant_system.core.asset_master import validate_a_share_symbol_exchange
from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market


def _scale_costs(cfg: AppConfig, mult: float) -> AppConfig:
    c = deepcopy(cfg)
    for mc in c.markets.values():
        mc.commission_rate *= mult
        mc.stamp_duty_sell_rate *= mult
        mc.slippage_bps *= mult
        mc.funding_rate_8h *= mult
        mc.margin_annual_rate *= mult
    return c


def _trades_to_dicts(trades: list[Any], cfg: AppConfig) -> list[dict[str, Any]]:
    rows = []
    for t in trades:
        d = asdict(t)
        fx = cfg.fx_to_base(d.get("currency", "CNY"))
        d["fx_rate"] = fx
        d["realized_pnl_base"] = float(d.get("realized_pnl", 0.0)) * fx
        rows.append(d)
    return rows


def run_controlled_v3_comparison(
    *,
    root_dir: Path,
    output_dir: Path,
    eval_start: str = "2023-07-01",
    eval_end: str = "2026-12-18",
    use_static_a_share_pool: bool = True,
    strict_universe: bool = True,
    seed: int = 42,
) -> dict[str, Any]:
    """Run paired comparison on identical inputs:
    1) Candidate 8436d89 (`per_market_dd_throttle=False`)
    2) Deployed v3.0-shadow (`per_market_dd_throttle=True`, exact `config/default.yaml`)
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        git_sha = subprocess.check_output(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=root_dir,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        env_sha = str(os.environ.get("DEPLOYMENT_COMMIT") or "").strip()
        git_sha = env_sha if (env_sha and env_sha.lower() != "local") else "synthetic"

    deployed_cfg = load_config(root_dir / "config" / "default.yaml")
    # Control variant: identical deployed v3.0 EXCEPT per_market_dd_throttle=False (isolates exact effect!)
    control_global_dd_cfg = deepcopy(deployed_cfg)
    control_global_dd_cfg.framework.per_market_dd_throttle = False
    control_global_dd_cfg.framework.rule_version = "v3.0-control-global-dd"

    # Load identical fixed inputs with explicit requested/loaded/missing universe tracking (T34)
    a_dir = root_dir / "data_store" / "a_share" / "1d"
    bm_a = pd.read_parquet(a_dir / "000300_SH.parquet")
    bm_a.index = pd.DatetimeIndex(bm_a.index)
    btc_1d = pd.read_parquet(root_dir / "data_store" / "btc" / "1d" / "BTC_USDT.parquet")
    btc_1d.index = pd.DatetimeIndex(btc_1d.index)

    etf_set = set(deployed_cfg.markets[Market.A_SHARE].universe.etfs)
    requested_symbols: list[str] = []
    loaded_symbols: list[str] = []
    missing_symbols: list[str] = []
    invalid_symbols: dict[str, str] = {}
    symbol_stats: list[dict[str, Any]] = []
    a_bars: dict[str, pd.DataFrame] = {}

    if use_static_a_share_pool:
        requested_symbols = list(deployed_cfg.markets[Market.A_SHARE].universe.all_symbols)
        for sym in requested_symbols:
            atype = "ETF" if sym in etf_set else "EQUITY"
            ok_ex, err_ex = validate_a_share_symbol_exchange(sym, asset_type=atype)
            if not ok_ex:
                invalid_symbols[sym] = err_ex
                symbol_stats.append({"symbol": sym, "asset_type": atype, "status": "INVALID_IDENTITY", "rows": 0, "reason": err_ex})
                continue
            p = a_dir / f"{sym.replace('.', '_')}.parquet"
            if p.exists():
                df = pd.read_parquet(p)
                df.index = pd.DatetimeIndex(df.index)
                a_bars[sym] = df
                loaded_symbols.append(sym)
                symbol_stats.append({
                    "symbol": sym,
                    "asset_type": atype,
                    "status": "LOADED",
                    "rows": len(df),
                    "first_date": str(df.index.min().date()) if len(df) else "",
                    "last_date": str(df.index.max().date()) if len(df) else "",
                    "last_close": round(float(df["close"].iloc[-1]), 4) if len(df) else 0.0,
                    "reason": "",
                })
            else:
                missing_symbols.append(sym)
                symbol_stats.append({"symbol": sym, "asset_type": atype, "status": "MISSING_FILE", "rows": 0, "reason": f"missing:{p.name}"})
    else:
        for p in sorted(a_dir.glob("*.parquet")):
            if p.stem == "000300_SH":
                continue
            sym = p.stem.replace("_", ".")
            if sym.endswith(".BJ") or sym.startswith("51") or sym.startswith("159"):
                continue
            requested_symbols.append(sym)
            ok_ex, err_ex = validate_a_share_symbol_exchange(sym, asset_type="EQUITY")
            if not ok_ex:
                invalid_symbols[sym] = err_ex
                symbol_stats.append({"symbol": sym, "asset_type": "EQUITY", "status": "INVALID_IDENTITY", "rows": 0, "reason": err_ex})
                continue
            df = pd.read_parquet(p)
            if len(df) >= 200:
                df.index = pd.DatetimeIndex(df.index)
                a_bars[sym] = df
                loaded_symbols.append(sym)
                symbol_stats.append({
                    "symbol": sym,
                    "asset_type": "EQUITY",
                    "status": "LOADED",
                    "rows": len(df),
                    "first_date": str(df.index.min().date()),
                    "last_date": str(df.index.max().date()),
                    "last_close": round(float(df["close"].iloc[-1]), 4),
                    "reason": "",
                })

    pool_complete = (len(missing_symbols) == 0) and (len(invalid_symbols) == 0)
    inputs_manifest = {
        "generated_at_utc": now_iso,
        "git_commit": git_sha,
        "rule_version": deployed_cfg.framework.rule_version,
        "config_hash": deployed_cfg.config_hash(),
        "pool_mode": "static_10_repro" if use_static_a_share_pool else "cached_all_a_share_min200",
        "pool_complete": pool_complete,
        "requested_symbols": requested_symbols,
        "loaded_symbols": loaded_symbols,
        "missing_symbols": missing_symbols,
        "invalid_symbols": invalid_symbols,
        "btc_bars_1d": len(btc_1d),
        "benchmark_a_bars_1d": len(bm_a),
    }
    (output_dir / "inputs_manifest.json").write_text(json.dumps(inputs_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    with (output_dir / "universe_diff.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["symbol", "asset_type", "status", "rows", "first_date", "last_date", "last_close", "reason"])
        w.writeheader()
        for row in symbol_stats:
            w.writerow({k: row.get(k, "") for k in w.fieldnames})

    if strict_universe and use_static_a_share_pool and not pool_complete:
        raise ValueError(
            f"A股静态标的池不完整或存在非法代码归属：missing={missing_symbols}, invalid={invalid_symbols}；拒绝静默缺股继续复现"
        )

    daily = {Market.A_SHARE: a_bars, Market.BTC: {"BTC/USDT": btc_1d}}
    bms = {Market.A_SHARE: bm_a, Market.BTC: btc_1d}

    runs: dict[str, dict[str, Any]] = {}
    equity_curves: dict[str, pd.Series] = {}
    deployed_trades_dicts: list[dict[str, Any]] = []
    deployed_verdicts: dict[str, Any] = {}
    deployed_lomo: dict[str, Any] = {}
    deployed_final_eq = 0.0
    deployed_margin: list[dict[str, Any]] = []

    for label, cfg in [
        ("control_global_dd", control_global_dd_cfg),
        ("deployed_v3_shadow", deployed_cfg),
    ]:
        c2 = _scale_costs(cfg, 2.0)
        r1 = FrameworkPortfolioBacktester(cfg).run(daily, eval_start=eval_start, eval_end=eval_end, benchmark_data=bms, margin_stress=True)
        r2 = FrameworkPortfolioBacktester(c2).run(daily, eval_start=eval_start, eval_end=eval_end, benchmark_data=bms)
        if getattr(r1, "global_equity_curve", None) is not None and not r1.global_equity_curve.empty:
            equity_curves[label] = r1.global_equity_curve
        t1 = _trades_to_dicts(r1.trades, cfg)
        t2 = _trades_to_dicts(r2.trades, c2)
        cyc1 = merge_trades_into_cycles(t1)
        cyc2 = merge_trades_into_cycles(t2)

        mv: dict[str, Any] = {}
        for m_key in ("A_SHARE", "BTC"):
            mc1 = [c for c in cyc1 if c.market == m_key]
            mc2 = [c for c in cyc2 if c.market == m_key]
            mv[m_key] = evaluate_market_verdict(
                market=m_key, cycles=mc1, stress_2x_net_pnl=sum(c.net_pnl_base for c in mc2), min_cycles=30, seed=seed,
            )
        mv["US_STOCK"] = {
            "market": "US_STOCK",
            "verdict": "NOT_APPLICABLE",
            "reason": "美股 OKX 永续合约在本版本已停用，不计入新增交易",
        }
        lomo = evaluate_leave_one_market_out(cyc1)
        runs[label] = {
            "rule_version": cfg.framework.rule_version,
            "config_hash": cfg.config_hash(),
            "per_market_dd_throttle": cfg.framework.per_market_dd_throttle,
            "global_1x_return_pct": round(r1.global_summary.total_return_pct, 2),
            "global_1x_cagr_pct": round(r1.global_summary.cagr_pct, 2),
            "global_1x_max_dd_pct": round(r1.global_summary.max_drawdown_pct, 2),
            "global_1x_final_equity": round(r1.global_summary.final_equity, 2),
            "global_2x_return_pct": round(r2.global_summary.total_return_pct, 2),
            "trades_count": len(t1),
            "cycles_count": len(cyc1),
            "leave_one_market_out": lomo,
            "margin_stress_worst": (
                min(
                    r1.margin_stress,
                    key=lambda x: float(x["minimum_buffer_pct"]) if x.get("minimum_buffer_pct") is not None else 9999.0,
                )
                if r1.margin_stress
                else None
            ),
            "markets": mv,
            "equity_index_first_diff": None,
        }
        if label == "deployed_v3_shadow":
            deployed_trades_dicts = t1
            deployed_verdicts = mv
            deployed_lomo = lomo
            deployed_final_eq = round(r1.global_summary.final_equity, 2)
            deployed_margin = r1.margin_stress

    # T36: Write `first_divergence.csv` comparing control vs deployed daily equity curve!
    first_div_date: str | None = None
    div_rows: list[dict[str, Any]] = []
    if "control_global_dd" in equity_curves and "deployed_v3_shadow" in equity_curves:
        s_ctl = equity_curves["control_global_dd"]
        s_dep = equity_curves["deployed_v3_shadow"]
        all_idx = sorted(set(s_ctl.index) | set(s_dep.index))
        for ts in all_idx:
            vc = float(s_ctl.get(ts, float("nan")))
            vd = float(s_dep.get(ts, float("nan")))
            diff = (vd - vc) if (pd.notna(vc) and pd.notna(vd)) else float("nan")
            is_diff = pd.isna(diff) or abs(diff) > 0.01
            if is_diff and first_div_date is None:
                first_div_date = str(pd.Timestamp(ts).date())
            if is_diff:
                div_rows.append({
                    "date": str(pd.Timestamp(ts).date()),
                    "control_equity": round(vc, 2) if pd.notna(vc) else "",
                    "deployed_equity": round(vd, 2) if pd.notna(vd) else "",
                    "diff_base": round(diff, 2) if pd.notna(diff) else "",
                })
    runs["deployed_v3_shadow"]["equity_index_first_diff"] = first_div_date
    with (output_dir / "first_divergence.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["date", "control_equity", "deployed_equity", "diff_base"])
        w.writeheader()
        for row in div_rows:
            w.writerow(row)

    # Build fully offline-recomputable extended bundle with embedded config + frozen input CSVs!
    input_bars_map: dict[str, bytes] = {}
    for m, sym_map in daily.items():
        for sym, df in sorted(sym_map.items()):
            input_bars_map[f"{m.value}/{sym}"] = serialize_ohlcv_csv(df)
    bm_bars_map = {f"{m.value}/{m.value}": serialize_ohlcv_csv(df) for m, df in bms.items()}

    bundle_path = output_dir / "replay_v3.zip"
    write_extended_bundle(
        output_zip=bundle_path,
        run_id=f"T23-DEPLOYED-{git_sha}",
        rule_version=deployed_cfg.framework.rule_version,
        config_hash=deployed_cfg.config_hash(),
        seed=seed,
        universe_manifest={
            "git_commit": git_sha,
            "pool_mode": "static_10_repro" if use_static_a_share_pool else "cached_all_a_share_min200",
            "pool_complete": pool_complete,
            "requested_symbols": requested_symbols,
            "loaded_symbols": loaded_symbols,
            "missing_symbols": missing_symbols,
            "a_share_symbols_count": len(a_bars),
            "btc_bars_1d": len(btc_1d),
            "us_stock_enabled": False,
            "eval_start": eval_start,
            "eval_end": eval_end,
            "caveats": [
                "A股历史数据为存续标的缓存，缺少已退市成分完整PIT记录",
                "BTC成本含内嵌滑点与显式手续费/资金费估算，未重复扣减滑点",
                "回测保证金缓冲不可直接等同于交易所实盘强平机制",
            ],
        },
        market_validations=deployed_verdicts,
        decisions=[
            {
                "trade_id": d.get("trade_id"),
                "market": d.get("asset_class"),
                "symbol": d.get("symbol"),
                "direction": d.get("direction"),
                "entry_time": d.get("entry_time"),
                "exit_time": d.get("exit_time"),
                "exit_reason": d.get("exit_reason"),
                "r_multiple": d.get("r_multiple"),
            }
            for d in deployed_trades_dicts
        ],
        trades=deployed_trades_dicts,
        margin_stress={"samples": deployed_margin},
        config_payload=deployed_cfg.model_dump(mode="json"),
        input_bars=input_bars_map,
        benchmark_bars=bm_bars_map,
        eval_start=eval_start,
        eval_end=eval_end,
        expected_final_equity=deployed_final_eq,
    )
    verify_res = verify_bundle_offline(bundle_path, recompute=True)

    verdicts_payload = {
        "verified_at_utc": now_iso,
        "git_commit": git_sha,
        "rule_version": deployed_cfg.framework.rule_version,
        "config_hash": deployed_cfg.config_hash(),
        "window": f"{eval_start} ~ {eval_end}",
        "markets": deployed_verdicts,
        "leave_one_market_out": deployed_lomo,
        "first_divergence_date": first_div_date,
        "bundle_verification": verify_res,
    }
    (output_dir / "market_verdicts.json").write_text(json.dumps(verdicts_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    c0 = runs["control_global_dd"]
    d0 = runs["deployed_v3_shadow"]
    md = "\n".join([
        f"# T23 受控配对比较与部署版重算报告 (`{git_sha}`)",
        "",
        f"- 生成时间 (UTC): `{now_iso}` | 固定区间: `{eval_start} ~ {eval_end}` | 种子: `{seed}`",
        f"- 离线归档五轴校验: `file_integrity={verify_res['file_integrity_verified']}` | `trades={verify_res.get('trades_recomputation_verified')}` | `decisions={verify_res.get('decisions_recomputation_verified')}` | `risk={verify_res.get('risk_recomputation_verified')}` | `verdicts={verify_res.get('verdicts_recomputation_verified')}` (`replay_v3.zip`)",
        f"- 首次净值分歧日: `{first_div_date or '无差异 (完全一致)'}` (`first_divergence.csv`)",
        "",
        "## 配对比较（严格相同输入，仅变量为 `per_market_dd_throttle`）",
        "",
        "| 版本 | 配置摘要 | 分市场降档 | 1x 总收益 | 2x 总收益 | 最大回撤 | 期末净值 | 完整周期 |",
        "|---|---|---|---:|---:|---:|---:|---:|",
        f"| 对照组 (`{c0['rule_version']}`) | `{c0['config_hash']}` | `False` | {c0['global_1x_return_pct']:+.2f}% | {c0['global_2x_return_pct']:+.2f}% | {c0['global_1x_max_dd_pct']:.2f}% | ¥{c0['global_1x_final_equity']:,.2f} | {c0['cycles_count']} |",
        f"| 部署版 (`{d0['rule_version']}`) | `{d0['config_hash']}` | `True` | {d0['global_1x_return_pct']:+.2f}% | {d0['global_2x_return_pct']:+.2f}% | {d0['global_1x_max_dd_pct']:.2f}% | ¥{d0['global_1x_final_equity']:,.2f} | {d0['cycles_count']} |",
        "",
        "## 部署版逐市场裁决",
        "",
        f"- **A_SHARE**: `{deployed_verdicts['A_SHARE']['verdict']}` — {deployed_verdicts['A_SHARE']['reason']}",
        f"- **BTC**: `{deployed_verdicts['BTC']['verdict']}` — {deployed_verdicts['BTC']['reason']}",
        f"- **US_STOCK**: `{deployed_verdicts['US_STOCK']['verdict']}` — {deployed_verdicts['US_STOCK']['reason']}",
    ])
    (output_dir / "comparison.md").write_text(md, encoding="utf-8")
    return {
        "runs": runs,
        "bundle_verification": verify_res,
        "inputs_manifest": inputs_manifest,
        "output_dir": str(output_dir),
    }
