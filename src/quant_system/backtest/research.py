"""Kaufman Research & Pruning Lab ('先做加法，再做减法'): Leaderboard, Ablation Study, Walk-Forward Analysis."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant_system.backtest.engine import MarketBacktester, PortfolioBacktestResult, PortfolioBacktester
from quant_system.core.config import AppConfig
from quant_system.core.models import ConvictionTier, Market


@dataclass
class ResearchReport:
    baseline: PortfolioBacktestResult
    strategy_leaderboard: pd.DataFrame
    ablation_table: pd.DataFrame
    walk_forward_table: pd.DataFrame
    tier_validation_table: pd.DataFrame
    stress_tests: list[dict[str, Any]] = field(default_factory=list)
    monte_carlo: dict[str, Any] = field(default_factory=dict)
    experiment_record: dict[str, Any] = field(default_factory=dict)


def run_strategy_leaderboard(
    config: AppConfig,
    market_data: dict[Market, dict[str, pd.DataFrame]],
    benchmarks: dict[Market, pd.DataFrame],
    macro_df: pd.DataFrame | None = None,
    eval_start: str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Test each strategy standalone + ALL_UNIFORM + MARKET_ROUTED side-by-side."""
    rows: list[dict[str, Any]] = []
    # (label, explicit_override_list_or_None_for_routed)
    candidates: list[tuple[str, list[str] | None]] = (
        [(s, [s]) for s in config.strategies.enabled_list]
        + [("ALL_UNIFORM", config.strategies.enabled_list)]
        + [("MARKET_ROUTED", None)]
    )

    for label, strat_group in candidates:
        res = PortfolioBacktester(config).run(
            market_data, benchmarks, macro_df, enabled_strategies=strat_group, eval_start=eval_start
        )
        gs = res.global_summary
        row: dict[str, Any] = {
            "strategy": label,
            "global_return_pct": gs.total_return_pct,
            "cagr_pct": gs.cagr_pct,
            "max_dd_pct": gs.max_drawdown_pct,
            "sharpe": gs.sharpe_ratio,
            "calmar": gs.calmar_ratio,
            "trades": gs.trade_count,
            "win_rate_pct": gs.win_rate_pct,
            "profit_factor": gs.profit_factor,
            "expectancy_r": gs.expectancy_r,
            "vault_locked_cny": gs.vault_locked,
        }
        for m in [Market.A_SHARE, Market.US_STOCK, Market.BTC]:
            if m in res.market_results:
                row[f"{m.value}_ret%"] = res.market_results[m].summary.total_return_pct
                row[f"{m.value}_dd%"] = res.market_results[m].summary.max_drawdown_pct
        rows.append(row)

    return pd.DataFrame(rows).sort_values("calmar", ascending=False).reset_index(drop=True)


def run_ablation_study(
    config: AppConfig,
    market_data: dict[Market, dict[str, pd.DataFrame]],
    benchmarks: dict[Market, pd.DataFrame],
    macro_df: pd.DataFrame | None = None,
    eval_start: str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Systematically toggle each module OFF/ON to measure real contribution for scientific pruning ('做减法')."""
    experiments: list[tuple[str, Any]] = [
        ("0_PRUNED_BASELINE", lambda c: c),
        ("1_NO_REGIME_FILTER", lambda c: _mutate(c, "regime.enabled", False)),
        ("2_TOGGLE_THREE_DAY_RULE", lambda c: _mutate(c, "risk.enable_three_day_rule", not c.risk.enable_three_day_rule)),
        ("3_NO_BREAKEVEN_STOP", lambda c: _mutate(c, "risk.enable_breakeven_stop", False)),
        ("4_NO_CLIMAX_EXIT", lambda c: _mutate(c, "risk.enable_climax_exit", False)),
        ("5_NO_PROFIT_VAULT", lambda c: _mutate(c, "risk.enable_profit_vault", False)),
        ("6_INCLUDE_LOW_TIER", lambda c: _mutate_tier_low(c, True)),
        ("7_NO_COOLDOWN_BREAKER", lambda c: _mutate(c, "risk.max_consecutive_losses", 999)),
        ("8_EXP_MARTINGALE_RETRY", lambda c: _mutate(c, "risk.enable_martingale_retry", True)),
        ("9_RESTORE_S4_S5_NOISE", lambda c: _mutate_all_markets_strategies(c, ["s1_consolidation_breakout", "s2_vegas_tunnel", "s3_kama_adaptive", "s4_structural_patterns", "s5_trend_shock_pullback"])),
    ]

    rows: list[dict[str, Any]] = []
    for name, fn in experiments:
        cfg_copy = copy.deepcopy(config)
        fn(cfg_copy)
        res = PortfolioBacktester(cfg_copy).run(market_data, benchmarks, macro_df, eval_start=eval_start)
        gs = res.global_summary
        rows.append(
            {
                "experiment": name,
                "return_pct": gs.total_return_pct,
                "cagr_pct": gs.cagr_pct,
                "max_dd_pct": gs.max_drawdown_pct,
                "sharpe": gs.sharpe_ratio,
                "calmar": gs.calmar_ratio,
                "trades": gs.trade_count,
                "win_rate_pct": gs.win_rate_pct,
                "profit_factor": gs.profit_factor,
                "expectancy_r": gs.expectancy_r,
                "vault_locked_cny": gs.vault_locked,
            }
        )
    return pd.DataFrame(rows)


def run_walk_forward(
    config: AppConfig,
    market_data: dict[Market, dict[str, pd.DataFrame]],
    benchmarks: dict[Market, pd.DataFrame],
    macro_df: pd.DataFrame | None = None,
    n_splits: int = 3,
    eval_start: str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Split timeline into chronological Out-of-Sample segments (Kaufman WFA) to check regime robustness."""
    all_dates = sorted(set().union(*(bm.index for bm in benchmarks.values() if not bm.empty)))
    if eval_start is not None:
        usable = [d for d in all_dates if d >= pd.Timestamp(eval_start)]
    else:
        usable = all_dates[180:]
    if len(usable) < 120:
        return pd.DataFrame()

    fold_size = max(40, len(usable) // n_splits)
    rows: list[dict[str, Any]] = []

    for fold in range(n_splits):
        seg_start = usable[fold * fold_size]
        seg_end = usable[min(len(usable) - 1, (fold + 1) * fold_size - 1)]
        warm_start = seg_start - pd.Timedelta(days=365)

        sliced_data: dict[Market, dict[str, pd.DataFrame]] = {}
        sliced_bm: dict[Market, pd.DataFrame] = {}
        for m, syms in market_data.items():
            sliced_data[m] = {s: df.loc[(df.index >= warm_start) & (df.index <= seg_end)] for s, df in syms.items()}
            sliced_bm[m] = benchmarks[m].loc[(benchmarks[m].index >= warm_start) & (benchmarks[m].index <= seg_end)]

        sliced_macro = macro_df.loc[(macro_df.index >= warm_start) & (macro_df.index <= seg_end)] if macro_df is not None and not macro_df.empty else None
        res = PortfolioBacktester(config).run(sliced_data, sliced_bm, sliced_macro, eval_start=seg_start)
        # Evaluate metrics strictly inside [seg_start, seg_end] OOS window
        oos_curve = res.global_equity_curve.loc[res.global_equity_curve.index >= seg_start]
        if oos_curve.empty:
            continue
        w0 = float(oos_curve["total_wealth"].iloc[0])
        w1 = float(oos_curve["total_wealth"].iloc[-1])
        oos_ret = (w1 / max(w0, 1e-6) - 1.0) * 100.0
        dd = ((oos_curve["total_wealth"] - oos_curve["total_wealth"].cummax()) / oos_curve["total_wealth"].cummax()).min() * 100.0
        oos_trades = [t for r in res.market_results.values() for t in r.trades if pd.Timestamp(t.entry_time) >= seg_start]
        rows.append(
            {
                "fold": f"OOS_{fold + 1}",
                "start": str(seg_start.date()),
                "end": str(seg_end.date()),
                "oos_return_pct": round(oos_ret, 2),
                "oos_max_dd_pct": round(float(dd), 2),
                "oos_trades": len(oos_trades),
                "oos_win_rate_pct": round(sum(1 for t in oos_trades if t.net_pnl > 0) / max(1, len(oos_trades)) * 100.0, 2),
            }
        )
    return pd.DataFrame(rows)


def build_tier_validation_table(result: PortfolioBacktestResult) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for label, stats in [("GLOBAL", result.global_summary.tier_stats)] + [
        (m.value, r.summary.tier_stats) for m, r in result.market_results.items()
    ]:
        for tier_name in ["LOW", "MEDIUM", "HIGH"]:
            st = stats.get(tier_name, {})
            rows.append(
                {
                    "scope": label,
                    "tier": tier_name,
                    "count": st.get("count", 0),
                    "win_rate_pct": st.get("win_rate_pct", 0.0),
                    "avg_r": st.get("avg_r", 0.0),
                    "profit_factor": st.get("profit_factor", 0.0),
                    "net_pnl": st.get("net_pnl", 0.0),
                }
            )
    return pd.DataFrame(rows)


def run_cost_stress_tests(
    config: AppConfig,
    market_data: dict[Market, dict[str, pd.DataFrame]],
    benchmarks: dict[Market, pd.DataFrame],
    macro_df: pd.DataFrame | None = None,
    eval_start: str | pd.Timestamp | None = None,
) -> list[dict[str, Any]]:
    """Test strategy survival under 1x (base), 2x, and 3x transaction fees, slippage, and funding/interest."""
    rows: list[dict[str, Any]] = []
    for mult in (1.0, 2.0, 3.0):
        c = copy.deepcopy(config)
        for mc in c.markets.values():
            mc.commission_rate *= mult
            mc.stamp_duty_sell_rate *= mult
            mc.slippage_bps *= mult
            mc.margin_annual_rate *= mult
            mc.funding_rate_8h *= mult
        res = PortfolioBacktester(c).run(market_data, benchmarks, macro_df, eval_start=eval_start)
        gs = res.global_summary
        rows.append(
            {
                "scenario": f"{mult:.0f}x 交易摩擦 (手续费+滑点+费率)",
                "multiplier": mult,
                "return_pct": gs.total_return_pct,
                "cagr_pct": gs.cagr_pct,
                "max_dd_pct": gs.max_drawdown_pct,
                "sharpe": gs.sharpe_ratio,
                "profit_factor": gs.profit_factor,
                "wear_pct": gs.wear_pct_of_initial,
            }
        )
    return rows


def run_monte_carlo(result: PortfolioBacktestResult, n_sims: int = 1000, seed: int = 42) -> dict[str, Any]:
    """Bootstrap/shuffle realized trade PnL returns 1,000 times to estimate 95%/99% tail drawdown risk."""
    fx_pnls: list[float] = []
    init_cap = max(result.global_summary.initial_capital, 1.0)
    # Use market FX ratios from equity curve scaling
    for m, mr in result.market_results.items():
        # Convert each trade's net_pnl into % of initial global capital using currency approx
        fx = 7.2 if mr.summary.currency in {"USD", "USDT"} else 1.0
        for t in mr.trades:
            fx_pnls.append((t.net_pnl * fx) / init_cap)

    if len(fx_pnls) < 10:
        return {
            "iterations": n_sims,
            "sample_trades": len(fx_pnls),
            "median_return_pct": result.global_summary.total_return_pct,
            "p05_return_pct": result.global_summary.total_return_pct,
            "p95_return_pct": result.global_summary.total_return_pct,
            "median_max_dd_pct": result.global_summary.max_drawdown_pct,
            "p95_worst_dd_pct": result.global_summary.max_drawdown_pct,
            "p99_worst_dd_pct": result.global_summary.max_drawdown_pct,
            "prob_profitable_pct": 100.0 if result.global_summary.total_return_pct > 0 else 0.0,
        }

    rng = np.random.default_rng(seed)
    arr = np.array(fx_pnls, dtype=float)
    n = len(arr)
    final_rets = np.zeros(n_sims, dtype=float)
    max_dds = np.zeros(n_sims, dtype=float)

    for s in range(n_sims):
        # Bootstrap with replacement to stress unfavorable winning/losing streak clustering
        sample = rng.choice(arr, size=n, replace=True)
        equity = 1.0 + np.cumsum(sample)
        equity = np.maximum(equity, 0.05)
        peak = np.maximum.accumulate(np.r_[1.0, equity])[1:]
        dd = (equity - peak) / peak
        final_rets[s] = (equity[-1] - 1.0) * 100.0
        max_dds[s] = float(np.min(dd)) * 100.0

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
    }


def _git_short_commit() -> str:
    try:
        out = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL, timeout=2)
        return out.decode("utf-8").strip()
    except Exception:
        return "local"


def record_experiment(
    config: AppConfig,
    baseline: PortfolioBacktestResult,
    stress_tests: list[dict[str, Any]],
    monte_carlo: dict[str, Any],
    start: str = "",
    end: str = "",
    log_path: str | Path | None = None,
) -> dict[str, Any]:
    """Persist reproducible experiment metadata (git commit, config hash, core KPIs, MC tail risk)."""
    cfg_json = json.dumps(config.model_dump(mode="json"), sort_keys=True)
    cfg_hash = hashlib.sha256(cfg_json.encode("utf-8")).hexdigest()[:10]
    gs = baseline.global_summary
    stress_2x = next((s["return_pct"] for s in stress_tests if s.get("multiplier") == 2.0), None)
    rec = {
        "run_id": f"EXP-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}",
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_commit": _git_short_commit(),
        "config_hash": cfg_hash,
        "window": f"{start} ~ {end}" if start else "default",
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
    path = Path(log_path) if log_path else Path(config.system.reports_dir) / "experiments_log.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    history: list[dict[str, Any]] = []
    if path.exists():
        try:
            history = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            history = []
    history.insert(0, rec)
    path.write_text(json.dumps(history[:50], ensure_ascii=False, indent=2), encoding="utf-8")
    return rec


def run_full_research(
    config: AppConfig,
    market_data: dict[Market, dict[str, pd.DataFrame]],
    benchmarks: dict[Market, pd.DataFrame],
    macro_df: pd.DataFrame | None = None,
    eval_start: str | pd.Timestamp | None = None,
    eval_end: str | None = None,
) -> ResearchReport:
    baseline = PortfolioBacktester(config).run(market_data, benchmarks, macro_df, eval_start=eval_start)
    leaderboard = run_strategy_leaderboard(config, market_data, benchmarks, macro_df, eval_start=eval_start)
    ablation = run_ablation_study(config, market_data, benchmarks, macro_df, eval_start=eval_start)
    wfa = run_walk_forward(config, market_data, benchmarks, macro_df, n_splits=3, eval_start=eval_start)
    tier_tbl = build_tier_validation_table(baseline)
    stress = run_cost_stress_tests(config, market_data, benchmarks, macro_df, eval_start=eval_start)
    mc = run_monte_carlo(baseline, n_sims=1000)
    exp_rec = record_experiment(
        config,
        baseline,
        stress,
        mc,
        start=str(eval_start or ""),
        end=str(eval_end or ""),
    )
    return ResearchReport(baseline, leaderboard, ablation, wfa, tier_tbl, stress, mc, exp_rec)


def export_markdown_report(report: ResearchReport, output_path: str | Path, start: str, end: str) -> Path:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    gs = report.baseline.global_summary

    def _df_md(df: pd.DataFrame) -> str:
        if df is None or df.empty:
            return "_无数据_"
        cols = list(df.columns)
        lines = [
            "| " + " | ".join(str(c) for c in cols) + " |",
            "| " + " | ".join(["---"] * len(cols)) + " |",
        ]
        for _, row in df.iterrows():
            lines.append("| " + " | ".join(str(row[c]) for c in cols) + " |")
        return "\n".join(lines)

    market_rows = []
    for m, res in report.baseline.market_results.items():
        s = res.summary
        market_rows.append(
            {
                "市场": m.value,
                "币种": s.currency,
                "初始本金": s.initial_capital,
                "期末活跃净值": s.final_active_equity,
                "安全金库锁利": s.vault_locked,
                "期末总财富": s.final_total_wealth,
                "总收益%": s.total_return_pct,
                "年化CAGR%": s.cagr_pct,
                "最大回撤%": s.max_drawdown_pct,
                "夏普": s.sharpe_ratio,
                "Calmar": s.calmar_ratio,
                "交易笔数": s.trade_count,
                "胜率%": s.win_rate_pct,
                "盈亏比(PF)": s.profit_factor,
                "期望R": s.expectancy_r,
                "连亏冷静次数": s.cooldown_triggers,
            }
        )
    market_df = pd.DataFrame(market_rows)

    md = f"""# 多市场自适应趋势量化系统 —— 首份历史回测与消融研究报告

- **回测区间**：`{start}` 至 `{end}`
- **全局基准币种**：`{gs.currency}`（初始总折算本金 `{gs.initial_capital:,.2f}`）
- **全局总财富**：`{gs.final_total_wealth:,.2f}`（活跃净值 `{gs.final_active_equity:,.2f}` + 安全金库锁利 `{gs.vault_locked:,.2f}`）
- **全局核心指标**：总收益率 `{gs.total_return_pct:+.2f}%` | 年化 CAGR `{gs.cagr_pct:+.2f}%` | 最大回撤 `{gs.max_drawdown_pct:.2f}%` | 夏普 `{gs.sharpe_ratio:.3f}` | Calmar `{gs.calmar_ratio:.3f}` | 交易 `{gs.trade_count}` 笔 | 胜率 `{gs.win_rate_pct:.2f}%` | 盈亏比 PF `{gs.profit_factor:.2f}` | 单笔期望 `{gs.expectancy_r:+.3f}R`

---

## 一、三市场独立子账户表现对比

{_df_md(market_df)}

### 三市场日收益相关性矩阵
{_df_md(report.baseline.correlation_matrix.reset_index().rename(columns={"index": "Market"})) if not report.baseline.correlation_matrix.empty else "_单市场或样本不足_"}

---

## 二、单策略独立榜单 vs 全部融合（“先做加法”横向评估）

{_df_md(report.strategy_leaderboard)}

---

## 三、三档确定性评分有效性校验（低 / 中 / 高）

{_df_md(report.tier_validation_table)}

---

## 四、逐模块消融实验（Kaufman 科学“做减法”依据）

{_df_md(report.ablation_table)}

---

## 五、Walk-Forward 样本外滚动验证（防过拟合检验）

{_df_md(report.walk_forward_table)}

---

## 六、退出原因分布（全局）

{_df_md(pd.DataFrame([{"退出原因": k, "次数": v} for k, v in sorted(gs.exit_reason_counts.items())]))}
"""
    path.write_text(md, encoding="utf-8")
    return path


def _mutate(cfg: AppConfig, dotted_path: str, value: Any) -> None:
    parts = dotted_path.split(".")
    obj: Any = cfg
    for p in parts[:-1]:
        obj = getattr(obj, p)
    setattr(obj, parts[-1], value)


def _mutate_tier_low(cfg: AppConfig, enabled: bool) -> None:
    cfg.scoring.tier_actions[ConvictionTier.LOW].trade_enabled = enabled


def _mutate_all_markets_strategies(cfg: AppConfig, strat_list: list[str]) -> None:
    cfg.strategies.enabled_list = list(strat_list)
    for m_cfg in cfg.markets.values():
        m_cfg.enabled_strategies = list(strat_list)
