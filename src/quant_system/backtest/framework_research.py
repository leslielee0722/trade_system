"""Framework v1.0 Research, Grouped Analytics, Variant Comparison, Parameter Plateau Scan & Stress Suite."""

from __future__ import annotations

import copy
import json
import os
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np
import pandas as pd

from quant_system.backtest.archive import publish
from quant_system.backtest.framework_engine import (
    FrameworkBacktestResult,
    FrameworkPortfolioBacktester,
)
from quant_system.core.config import AppConfig
from quant_system.core.models import Market


@dataclass
class FrameworkResearchReport:
    baseline: FrameworkBacktestResult
    variant_comparison: list[dict[str, Any]]
    walk_forward: list[dict[str, Any]]
    parameter_plateau: list[dict[str, Any]]
    stress_tests: list[dict[str, Any]]
    monte_carlo: dict[str, Any]
    pass_checklist: list[dict[str, Any]]
    experiment_record: dict[str, Any]


def _git_short_commit() -> str:
    if os.environ.get("DEPLOYMENT_COMMIT"):
        return os.environ["DEPLOYMENT_COMMIT"]
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL, timeout=2).decode().strip()
    except Exception:
        return "local"


def run_variant_comparison(
    config: AppConfig,
    daily_data: dict[Market, dict[str, pd.DataFrame]],
    exec_data: dict[Market, dict[str, pd.DataFrame]],
    eval_start: str | None,
    eval_end: str | None,
    benchmark_data: dict[Market, pd.DataFrame] | None = None,
) -> list[dict[str, Any]]:
    """Compare YC_Trading v2.7 core baseline against key structural ablations."""

    def _cfg(**fw_overrides: Any) -> AppConfig:
        c = copy.deepcopy(config)
        for k, v in fw_overrides.items():
            setattr(c.framework, k, v)
        return c

    scenarios: list[tuple[str, AppConfig]] = [
        ("v2.8 核心主策略 (A股300闸门+S7强度主排 + A级2x重仓 + Tony 4:2:1滚仓)", _cfg()),
        ("消融 · 关闭 A股沪深300闸门与S7强度主排", _cfg(enable_a_share_benchmark_gate=False, enable_a_share_strength_ranking=False)),
        ("消融 · 开启 10 根时间止损 (v2.1 旧版)", _cfg(enable_time_stop=True)),
        ("对比 · 固定 2R 止盈 (vs MA30 趋势跟踪)", _cfg(exit_mode="FIXED_2R")),
        ("消融 · 结构止损 (±0.1ATR, ≤3ATR) 替代 2×ATR", _cfg(use_structural_stop=True)),
        ("消融 · 关闭 A级2x重仓 / 高波0.5x防守", _cfg(enable_conviction_sizing=False)),
        ("消融 · 关闭 Tony 4:2:1 滚仓 (仅首仓)", _cfg(enable_pyramiding=False)),
        ("消融 · 关闭 10/15% 阶梯降仓防爆", _cfg(enable_tiered_dd_throttle=False)),
        (
            "独立对照 · Tony 原典安全版 (MA20+EMA21+结构止损)",
            _cfg(
                tony_canonical_mode=True,
                tony_ma_max_crosses_10=4,
                tony_trial_margin_pct=0.30,
                tony_trial_loss_cap_pct=0.0045,
                tony_account_halt_drawdown_pct=0.15,
                initial_risk_pct=0.0045,
                addon_risk_pct=0.0030,
                idea_max_risk_pct=0.0075,
                max_portfolio_risk_pct=0.03,
                enable_conviction_sizing=False,
            ),
        ),
    ]

    rows: list[dict[str, Any]] = []
    for name, c in scenarios:
        res = FrameworkPortfolioBacktester(c).run(
            daily_data, exec_data, eval_start=eval_start, eval_end=eval_end, benchmark_data=benchmark_data
        )
        gs = res.global_summary
        rows.append(
            {
                "variant": name,
                "return_pct": gs.total_return_pct,
                "cagr_pct": gs.cagr_pct,
                "max_dd_pct": gs.max_drawdown_pct,
                "calmar": gs.calmar_ratio,
                "sharpe": gs.sharpe_ratio,
                "trades": gs.trade_count,
                "win_rate_pct": gs.win_rate_pct,
                "payoff_ratio": gs.payoff_ratio,
                "profit_factor": gs.profit_factor,
                "expectancy_r": gs.expectancy_r,
                "A_SHARE_ret%": res.market_summaries[Market.A_SHARE].total_return_pct if Market.A_SHARE in res.market_summaries else 0.0,
                "US_STOCK_ret%": res.market_summaries[Market.US_STOCK].total_return_pct if Market.US_STOCK in res.market_summaries else 0.0,
                "BTC_ret%": res.market_summaries[Market.BTC].total_return_pct if Market.BTC in res.market_summaries else 0.0,
                "risk_halt": gs.risk_halt_triggered,
            }
        )
    return rows


def run_framework_walk_forward(
    config: AppConfig,
    daily_data: dict[Market, dict[str, pd.DataFrame]],
    exec_data: dict[Market, dict[str, pd.DataFrame]],
    eval_start: str | None,
    eval_end: str | None,
    n_splits: int = 3,
    benchmark_data: dict[Market, pd.DataFrame] | None = None,
) -> list[dict[str, Any]]:
    """Rolling out-of-sample evaluation splits (Sec. 14.2)."""
    all_dates = sorted(
        {
            ts.normalize()
            for m_dict in daily_data.values()
            for df in m_dict.values()
            if df is not None and not df.empty
            for ts in df.index
            if (eval_start is None or ts >= pd.Timestamp(eval_start)) and (eval_end is None or ts <= pd.Timestamp(eval_end))
        }
    )
    if len(all_dates) < 120:
        return []

    chunk = len(all_dates) // n_splits
    rows: list[dict[str, Any]] = []
    for k in range(n_splits):
        s_idx = k * chunk
        e_idx = len(all_dates) - 1 if k == n_splits - 1 else (k + 1) * chunk - 1
        s_str = str(all_dates[s_idx].date())
        e_str = str(all_dates[e_idx].date())
        res = FrameworkPortfolioBacktester(config).run(
            daily_data, exec_data, eval_start=s_str, eval_end=e_str, benchmark_data=benchmark_data
        )
        gs = res.global_summary
        rows.append(
            {
                "fold": f"历史分段 {k + 1}",
                "start": s_str,
                "end": e_str,
                "oos_return_pct": gs.total_return_pct,
                "oos_max_dd_pct": gs.max_drawdown_pct,
                "oos_sharpe": gs.sharpe_ratio,
                "oos_trades": gs.trade_count,
                "oos_win_rate_pct": gs.win_rate_pct,
                "oos_expectancy_r": gs.expectancy_r,
            }
        )
    return rows


def run_parameter_plateau_scan(
    config: AppConfig,
    daily_data: dict[Market, dict[str, pd.DataFrame]],
    exec_data: dict[Market, dict[str, pd.DataFrame]],
    eval_start: str | None,
    eval_end: str | None,
    benchmark_data: dict[Market, pd.DataFrame] | None = None,
) -> list[dict[str, Any]]:
    """Coarse 1D neighborhood plateau stability scan across Sec. 15 parameter ranges."""
    grid_defs: list[tuple[str, str, list[Any], Any]] = [
        ("趋势方向均线 (MA60)", "direction_ma_period", [50, 55, 60, 65, 70], config.framework.direction_ma_period),
        (f"跟踪离场均线 (MA{config.framework.pullback_ma_period})", "pullback_ma_period", [25, 28, 30, 35], config.framework.pullback_ma_period),
        ("突破回看周期", "breakout_lookback", [15, 20, 25, 30], config.framework.breakout_lookback),
        ("ATR 初始止损倍数", "initial_stop_atr_mult", [1.5, 2.0, 2.5], config.framework.initial_stop_atr_mult),
    ]
    rows: list[dict[str, Any]] = []
    for label, field_name, values, default_val in grid_defs:
        for val in values:
            c = copy.deepcopy(config)
            setattr(c.framework, field_name, val)
            res = FrameworkPortfolioBacktester(c).run(
                daily_data, exec_data, eval_start=eval_start, eval_end=eval_end, benchmark_data=benchmark_data
            )
            gs = res.global_summary
            rows.append(
                {
                    "parameter": label,
                    "field": field_name,
                    "value": val,
                    "is_default": val == default_val,
                    "return_pct": gs.total_return_pct,
                    "max_dd_pct": gs.max_drawdown_pct,
                    "sharpe": gs.sharpe_ratio,
                    "profit_factor": gs.profit_factor,
                    "expectancy_r": gs.expectancy_r,
                    "trades": gs.trade_count,
                }
            )
    return rows


def run_framework_cost_stress(
    config: AppConfig,
    daily_data: dict[Market, dict[str, pd.DataFrame]],
    exec_data: dict[Market, dict[str, pd.DataFrame]],
    eval_start: str | None,
    eval_end: str | None,
    benchmark_data: dict[Market, pd.DataFrame] | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for mult in (1.0, 2.0, 3.0):
        c = copy.deepcopy(config)
        for mc in c.markets.values():
            mc.commission_rate *= mult
            mc.stamp_duty_sell_rate *= mult
            mc.slippage_bps *= mult
            mc.margin_annual_rate *= mult
            mc.funding_rate_8h *= mult
        res = FrameworkPortfolioBacktester(c).run(
            daily_data, exec_data, eval_start=eval_start, eval_end=eval_end, benchmark_data=benchmark_data
        )
        gs = res.global_summary
        wear_pct = round(gs.total_costs / max(gs.initial_capital, 1.0) * 100.0, 2)
        rows.append(
            {
                "scenario": f"{mult:.0f}x 交易摩擦 (手续费+滑点+费率)",
                "multiplier": mult,
                "return_pct": gs.total_return_pct,
                "cagr_pct": gs.cagr_pct,
                "max_dd_pct": gs.max_drawdown_pct,
                "sharpe": gs.sharpe_ratio,
                "profit_factor": gs.profit_factor,
                "wear_pct": wear_pct,
            }
        )
    return rows


def run_framework_monte_carlo(
    config: AppConfig,
    baseline: FrameworkBacktestResult,
    n_sims: int = 1000,
    seed: int = 42,
) -> dict[str, Any]:
    init_cap = max(baseline.global_summary.initial_capital, 1.0)
    trade_rets = [t.realized_pnl * config.fx_to_base(t.currency) / init_cap for t in baseline.trades]
    if len(trade_rets) < 10:
        gs = baseline.global_summary
        return {
            "iterations": n_sims,
            "sample_trades": len(trade_rets),
            "median_return_pct": gs.total_return_pct,
            "p05_return_pct": gs.total_return_pct,
            "p95_return_pct": gs.total_return_pct,
            "median_max_dd_pct": gs.max_drawdown_pct,
            "p95_worst_dd_pct": gs.max_drawdown_pct,
            "p99_worst_dd_pct": gs.max_drawdown_pct,
            "prob_profitable_pct": 100.0 if gs.total_return_pct > 0 else 0.0,
        }

    rng = np.random.default_rng(seed)
    arr = np.array(trade_rets, dtype=float)
    n = len(arr)
    final_rets = np.zeros(n_sims, dtype=float)
    max_dds = np.zeros(n_sims, dtype=float)
    max_consec_losses = np.zeros(n_sims, dtype=int)
    max_underwater_trades = np.zeros(n_sims, dtype=int)
    halt_thresh = -abs(config.framework.drawdown_halt_pct)

    for s in range(n_sims):
        # Path-dependent bootstrap with trade-order permutation + drawdown halt tracking (P1-6)
        sample = rng.choice(arr, size=n, replace=True)
        equity = np.maximum(1.0 + np.cumsum(sample), 0.05)
        peak = np.maximum.accumulate(np.r_[1.0, equity])[1:]
        dd = (equity - peak) / peak
        final_rets[s] = (equity[-1] - 1.0) * 100.0
        max_dds[s] = float(np.min(dd)) * 100.0

        # Consecutive loss streak & underwater recovery length
        cur_loss = 0
        best_loss = 0
        cur_uw = 0
        best_uw = 0
        for idx_t in range(n):
            if sample[idx_t] < 0:
                cur_loss += 1
                if cur_loss > best_loss:
                    best_loss = cur_loss
            else:
                cur_loss = 0
            if dd[idx_t] < -1e-9:
                cur_uw += 1
                if cur_uw > best_uw:
                    best_uw = cur_uw
            else:
                cur_uw = 0
        max_consec_losses[s] = best_loss
        max_underwater_trades[s] = best_uw

    return {
        "iterations": n_sims,
        "sample_trades": n,
        "median_return_pct": round(float(np.percentile(final_rets, 50)), 2),
        "p05_return_pct": round(float(np.percentile(final_rets, 5)), 2),
        "p95_return_pct": round(float(np.percentile(final_rets, 95)), 2),
        "median_max_dd_pct": round(float(np.percentile(max_dds, 50)), 2),
        "p95_worst_dd_pct": round(float(np.percentile(max_dds, 5)), 2),
        "p99_worst_dd_pct": round(float(np.percentile(max_dds, 1)), 2),
        "prob_profitable_pct": round(float(np.mean(final_rets > 0) * 100.0), 2),
        "p95_max_consec_losses": int(np.percentile(max_consec_losses, 95)),
        "prob_halt_dd_pct": round(float(np.mean(max_dds <= halt_thresh * 100.0) * 100.0), 2),
        "median_recovery_trades": int(np.percentile(max_underwater_trades, 50)),
    }


def evaluate_pass_criteria(
    config: AppConfig,
    baseline: FrameworkBacktestResult,
    wfa: list[dict[str, Any]],
    plateau: list[dict[str, Any]],
    stress_tests: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Historical subperiod, sample-size, cost-stress & plateau verification checklist (P1-4)."""
    gs = baseline.global_summary
    oos_all_pos = all(w["oos_expectancy_r"] > 0 for w in wfa) if wfa else False
    oos_no_catastrophic_fold = (
        all(w["oos_expectancy_r"] > -0.10 and w["oos_return_pct"] > -8.0 and w["oos_trades"] >= 5 for w in wfa)
        if wfa
        else False
    )
    oos_avg_r = float(np.mean([w["oos_expectancy_r"] for w in wfa])) if wfa else 0.0
    worst_fold_ret = min((w["oos_return_pct"] for w in wfa), default=0.0)
    stress_2x_ret = next((s["return_pct"] for s in (stress_tests or []) if s.get("multiplier") == 2.0), None)
    stress_ok = stress_2x_ret is not None and stress_2x_ret > 0

    # Check if top 2 winning trades dominate > 65% of net profit
    pnls = sorted([t.realized_pnl * config.fx_to_base(t.currency) for t in baseline.trades], reverse=True)
    net_sum = sum(pnls)
    top2_share = (sum(pnls[:2]) / net_sum * 100.0) if net_sum > 1e-6 and len(pnls) >= 2 else 0.0
    not_top2_dependent = net_sum > 0 and top2_share < 65.0

    # Parameter plateau check: >= 75% of tested neighbor points remain positive
    pos_pts = sum(1 for p in plateau if p["return_pct"] > 0)
    plateau_ratio = (pos_pts / len(plateau) * 100.0) if plateau else 0.0

    return [
        {
            "criterion": "1. 分段历史回放 + 2x 交易成本抗压",
            "passed": gs.expectancy_r > 0 and oos_avg_r > 0 and oos_no_catastrophic_fold and stress_ok,
            "detail": (
                f"全局期望 {gs.expectancy_r:+.3f}R，分段均值 {oos_avg_r:+.3f}R（最差折 {worst_fold_ret:+.1f}%，全部正期望: {'是' if oos_all_pos else '否'}）"
                + (f"，2x摩擦 {stress_2x_ret:+.1f}%" if stress_2x_ret is not None else "")
            ),
        },
        {
            "criterion": "2. 最大回撤未突破 15% 警戒线",
            "passed": abs(gs.max_drawdown_pct) < 15.0 and not gs.risk_halt_triggered,
            "detail": f"历史最大回撤 {gs.max_drawdown_pct:.2f}%，触发 RISK_HALT: {'是' if gs.risk_halt_triggered else '否'}",
        },
        {
            "criterion": "3. 表现不依赖极少数交易 (Top2占比<65% 且样本≥30)",
            "passed": not_top2_dependent and gs.trade_count >= 30,
            "detail": f"共 {gs.trade_count} 笔交易，前2大盈利单占已平仓净收益 {top2_share:.1f}%",
        },
        {
            "criterion": "4. 参数邻域平台稳健（非孤立尖峰）",
            "passed": plateau_ratio >= 75.0,
            "detail": f"全网格 {len(plateau)} 个参数点中 {pos_pts} 个正收益（稳定度 {plateau_ratio:.1f}%）",
        },
        {
            "criterion": "5. 多头与空头平仓净收益均为正",
            "passed": gs.long_pnl > 0 and gs.short_pnl > 0,
            "detail": f"多头净盈亏 ¥{gs.long_pnl:,.0f} / 空头净盈亏 ¥{gs.short_pnl:,.0f}",
        },
    ]


def export_trades_csv(trades: list[Any], output_path: str | Path) -> Path:
    """Export exact 30-field Sec. 16 trade log to CSV."""
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = [
        "trade_id", "symbol", "asset_class", "module", "direction",
        "signal_time", "entry_time", "entry_price", "initial_stop", "target_price",
        "atr_at_entry", "initial_risk_pct", "add_on_flag", "add_on_price",
        "exit_time", "exit_price", "exit_reason", "quantity", "contract_multiplier",
        "fees", "funding_or_borrow_cost", "slippage", "realized_pnl", "r_multiple",
        "equity_before", "equity_after", "trend_state", "market_regime", "rule_version",
        "execution_exception",
    ]
    rows = [{c: asdict(t).get(c) for c in cols} for t in trades]
    from tempfile import NamedTemporaryFile
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp=Path(tmp.name)
    try:
        pd.DataFrame(rows, columns=cols).to_csv(temp, index=False, encoding="utf-8-sig")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return path


def record_framework_experiment(
    config: AppConfig,
    baseline: FrameworkBacktestResult,
    stress_tests: list[dict[str, Any]],
    monte_carlo: dict[str, Any],
    start: str,
    end: str,
    log_path: str | Path | None = None,
    *, inputs=None,
) -> dict[str, Any]:
    cfg_hash = config.config_hash()
    gs = baseline.global_summary
    stress_2x = next((s["return_pct"] for s in stress_tests if s.get("multiplier") == 2.0), None)
    rec = {
        "run_id": f"FW-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}",
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rule_version": config.framework.rule_version,
        "exit_mode": config.framework.exit_mode,
        "git_commit": _git_short_commit(),
        "config_hash": cfg_hash,
        "window": f"{start} ~ {end}",
        "return_pct": gs.total_return_pct,
        "max_dd_pct": gs.max_drawdown_pct,
        "sharpe": gs.sharpe_ratio,
        "calmar": gs.calmar_ratio,
        "profit_factor": gs.profit_factor,
        "trades": gs.trade_count,
        "stress_2x_return_pct": stress_2x,
        "mc_p95_worst_dd_pct": monte_carlo.get("p95_worst_dd_pct"),
        "mc_prob_profit_pct": monte_carlo.get("prob_profitable_pct"),
    }
    if inputs is not None:
        rec["run_id"]=uuid4().hex
        publish(config,inputs,baseline,rec)
    path = Path(log_path) if log_path else Path(config.system.reports_dir) / "experiments_log.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    history: list[dict[str, Any]] = []
    if path.exists():
        try:
            history = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            history = []
    history.insert(0, rec)
    tmp=path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(history[:50], ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return rec


def run_framework_research(
    config: AppConfig,
    daily_data: dict[Market, dict[str, pd.DataFrame]],
    exec_data: dict[Market, dict[str, pd.DataFrame]],
    eval_start: str = "2021-01-01",
    eval_end: str = "2026-12-01",
    benchmark_data: dict[Market, pd.DataFrame] | None = None,
    *, inputs=None,
) -> FrameworkResearchReport:
    baseline = FrameworkPortfolioBacktester(config).run(
        daily_data, exec_data, eval_start=eval_start, eval_end=eval_end, benchmark_data=benchmark_data, margin_stress=True
    )
    variants = run_variant_comparison(
        config, daily_data, exec_data, eval_start=eval_start, eval_end=eval_end, benchmark_data=benchmark_data
    )
    wfa = run_framework_walk_forward(
        config, daily_data, exec_data, eval_start=eval_start, eval_end=eval_end, n_splits=3, benchmark_data=benchmark_data
    )
    plateau = run_parameter_plateau_scan(
        config, daily_data, exec_data, eval_start=eval_start, eval_end=eval_end, benchmark_data=benchmark_data
    )
    stress = run_framework_cost_stress(
        config, daily_data, exec_data, eval_start=eval_start, eval_end=eval_end, benchmark_data=benchmark_data
    )
    mc = run_framework_monte_carlo(config, baseline, n_sims=1000)
    checklist = evaluate_pass_criteria(config, baseline, wfa, plateau, stress_tests=stress)
    if inputs is None:
        export_trades_csv(baseline.trades, Path(config.system.reports_dir) / "framework_trades.csv")
    exp_rec = record_framework_experiment(config, baseline, stress, mc, eval_start, eval_end, inputs=inputs)
    return FrameworkResearchReport(
        baseline=baseline,
        variant_comparison=variants,
        walk_forward=wfa,
        parameter_plateau=plateau,
        stress_tests=stress,
        monte_carlo=mc,
        pass_checklist=checklist,
        experiment_record=exp_rec,
    )
