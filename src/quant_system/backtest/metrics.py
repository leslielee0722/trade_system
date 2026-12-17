"""Performance analytics, 3-tier conviction validation, and trade review snapshots."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from quant_system.core.models import ConvictionTier, Market, ReviewSnapshot, TradeRecord


@dataclass
class BacktestSummary:
    market: str
    currency: str
    initial_capital: float
    final_active_equity: float
    vault_locked: float
    final_total_wealth: float
    total_return_pct: float
    cagr_pct: float
    max_drawdown_pct: float
    sharpe_ratio: float
    sortino_ratio: float
    calmar_ratio: float
    trade_count: int
    win_rate_pct: float
    profit_factor: float
    avg_win_r: float
    avg_loss_r: float
    payoff_ratio: float
    expectancy_r: float
    avg_bars_held: float
    exposure_pct: float
    cooldown_triggers: int
    total_fees: float
    total_funding: float
    total_wear: float = 0.0
    wear_pct_of_initial: float = 0.0
    tier_stats: dict[str, dict[str, Any]] = field(default_factory=dict)
    strategy_stats: dict[str, dict[str, Any]] = field(default_factory=dict)
    exit_reason_counts: dict[str, int] = field(default_factory=dict)


@dataclass
class MarketBacktestResult:
    market: Market
    summary: BacktestSummary
    equity_curve: pd.DataFrame
    trades: list[TradeRecord]
    reviews: list[ReviewSnapshot]


def compute_metrics(
    market_label: str,
    currency: str,
    initial_capital: float,
    equity_curve: pd.DataFrame,
    trades: list[TradeRecord],
    cooldown_triggers: int = 0,
    periods_per_year: int = 252,
) -> BacktestSummary:
    if equity_curve.empty:
        return BacktestSummary(
            market=market_label,
            currency=currency,
            initial_capital=initial_capital,
            final_active_equity=initial_capital,
            vault_locked=0.0,
            final_total_wealth=initial_capital,
            total_return_pct=0.0,
            cagr_pct=0.0,
            max_drawdown_pct=0.0,
            sharpe_ratio=0.0,
            sortino_ratio=0.0,
            calmar_ratio=0.0,
            trade_count=0,
            win_rate_pct=0.0,
            profit_factor=0.0,
            avg_win_r=0.0,
            avg_loss_r=0.0,
            payoff_ratio=0.0,
            expectancy_r=0.0,
            avg_bars_held=0.0,
            exposure_pct=0.0,
            cooldown_triggers=cooldown_triggers,
            total_fees=0.0,
            total_funding=0.0,
        )

    wealth = equity_curve["total_wealth"].astype(float)
    final_active = float(equity_curve["active_equity"].iloc[-1])
    vault_locked = float(equity_curve["vault_balance"].iloc[-1])
    final_wealth = float(wealth.iloc[-1])

    total_ret = (final_wealth / initial_capital) - 1.0
    n_days = max(1, (equity_curve.index[-1] - equity_curve.index[0]).days)
    years = max(n_days / 365.25, 1.0 / 12.0)
    cagr = (max(final_wealth, 1e-6) / initial_capital) ** (1.0 / years) - 1.0 if final_wealth > 0 else -1.0

    rolling_max = wealth.cummax()
    dd = (wealth - rolling_max) / rolling_max.replace(0, np.nan)
    max_dd = float(dd.min()) if not dd.empty else 0.0

    daily_ret = wealth.pct_change().dropna()
    std = float(daily_ret.std()) if len(daily_ret) > 1 else 0.0
    sharpe = float((daily_ret.mean() / std) * np.sqrt(periods_per_year)) if std > 1e-12 else 0.0

    downside = daily_ret[daily_ret < 0]
    down_std = float(downside.std()) if len(downside) > 1 else 0.0
    sortino = float((daily_ret.mean() / down_std) * np.sqrt(periods_per_year)) if down_std > 1e-12 else 0.0
    calmar = float(cagr / abs(max_dd)) if abs(max_dd) > 1e-6 else 0.0

    exposure_pct = float((equity_curve["open_positions"] > 0).mean() * 100.0) if "open_positions" in equity_curve.columns else 0.0

    # Trade-level statistics
    n_trades = len(trades)
    if n_trades > 0:
        wins = [t for t in trades if t.net_pnl > 0]
        losses = [t for t in trades if t.net_pnl <= 0]
        win_rate = len(wins) / n_trades * 100.0
        gross_win = sum(t.net_pnl for t in wins)
        gross_loss = abs(sum(t.net_pnl for t in losses))
        profit_factor = gross_win / gross_loss if gross_loss > 1e-9 else (99.0 if gross_win > 0 else 0.0)
        avg_win_r = float(np.mean([t.r_multiple for t in wins])) if wins else 0.0
        avg_loss_r = float(np.mean([abs(t.r_multiple) for t in losses])) if losses else 0.0
        payoff = avg_win_r / avg_loss_r if avg_loss_r > 1e-9 else 0.0
        expectancy_r = float(np.mean([t.r_multiple for t in trades]))
        avg_bars = float(np.mean([t.bars_held for t in trades]))
        total_fees = sum(t.fees for t in trades)
        total_funding = sum(t.funding_and_interest for t in trades)
    else:
        win_rate = profit_factor = avg_win_r = avg_loss_r = payoff = expectancy_r = avg_bars = total_fees = total_funding = 0.0

    # 3-Tier Conviction Validation Table
    tier_stats: dict[str, dict[str, Any]] = {}
    for tier in [ConvictionTier.LOW, ConvictionTier.MEDIUM, ConvictionTier.HIGH]:
        group = [t for t in trades if t.conviction_tier == tier]
        if not group:
            tier_stats[tier.value] = {"count": 0, "win_rate_pct": 0.0, "avg_r": 0.0, "profit_factor": 0.0, "net_pnl": 0.0}
            continue
        gw = sum(t.net_pnl for t in group if t.net_pnl > 0)
        gl = abs(sum(t.net_pnl for t in group if t.net_pnl <= 0))
        tier_stats[tier.value] = {
            "count": len(group),
            "win_rate_pct": round(sum(1 for t in group if t.net_pnl > 0) / len(group) * 100.0, 2),
            "avg_r": round(float(np.mean([t.r_multiple for t in group])), 3),
            "profit_factor": round(gw / gl if gl > 1e-9 else (99.0 if gw > 0 else 0.0), 2),
            "net_pnl": round(sum(t.net_pnl for t in group), 2),
        }

    # Per-strategy attribution
    strategy_stats: dict[str, dict[str, Any]] = {}
    for s_name in sorted({t.strategy_name for t in trades}):
        group = [t for t in trades if t.strategy_name == s_name]
        gw = sum(t.net_pnl for t in group if t.net_pnl > 0)
        gl = abs(sum(t.net_pnl for t in group if t.net_pnl <= 0))
        strategy_stats[s_name] = {
            "count": len(group),
            "win_rate_pct": round(sum(1 for t in group if t.net_pnl > 0) / len(group) * 100.0, 2),
            "avg_r": round(float(np.mean([t.r_multiple for t in group])), 3),
            "profit_factor": round(gw / gl if gl > 1e-9 else (99.0 if gw > 0 else 0.0), 2),
            "net_pnl": round(sum(t.net_pnl for t in group), 2),
        }

    exit_counts: dict[str, int] = {}
    for t in trades:
        k = t.exit_reason.value
        exit_counts[k] = exit_counts.get(k, 0) + 1

    return BacktestSummary(
        market=market_label,
        currency=currency,
        initial_capital=round(initial_capital, 2),
        final_active_equity=round(final_active, 2),
        vault_locked=round(vault_locked, 2),
        final_total_wealth=round(final_wealth, 2),
        total_return_pct=round(total_ret * 100.0, 2),
        cagr_pct=round(cagr * 100.0, 2),
        max_drawdown_pct=round(max_dd * 100.0, 2),
        sharpe_ratio=round(sharpe, 3),
        sortino_ratio=round(sortino, 3),
        calmar_ratio=round(calmar, 3),
        trade_count=n_trades,
        win_rate_pct=round(win_rate, 2),
        profit_factor=round(profit_factor, 2),
        avg_win_r=round(avg_win_r, 3),
        avg_loss_r=round(avg_loss_r, 3),
        payoff_ratio=round(payoff, 2),
        expectancy_r=round(expectancy_r, 3),
        avg_bars_held=round(avg_bars, 1),
        exposure_pct=round(exposure_pct, 2),
        cooldown_triggers=cooldown_triggers,
        total_fees=round(total_fees, 2),
        total_funding=round(total_funding, 2),
        total_wear=round(total_fees + total_funding, 2),
        wear_pct_of_initial=round((total_fees + total_funding) / max(initial_capital, 1e-6) * 100.0, 2),
        tier_stats=tier_stats,
        strategy_stats=strategy_stats,
        exit_reason_counts=exit_counts,
    )
