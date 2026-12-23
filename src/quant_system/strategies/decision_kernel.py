"""Pure, Side-Effect-Free Shared Decision Kernel for Backtest & Live Scanner Parity (T10).

Zero network, zero DB writes, zero order execution.
Given identical fixed inputs (as_of, visible bars, benchmark, config, account equity & open positions),
both backtest and live scanner produce IDENTICAL direction, ranking, entry, stop, quantity, exit,
and rejection decisions. Also explicitly reports conservative vs optimistic paths on intrabar SL+TP ambiguity.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np
import pandas as pd

from quant_system.core.asset_master import AssetMasterRegistry
from quant_system.core.config import AppConfig
from quant_system.core.models import Direction, DirectionState, Market, Timeframe
from quant_system.regime.ma60_filter import align_daily_direction_to_execution, compute_daily_direction_series
from quant_system.risk.allocator import RiskReservationBook, allocation_priority, excessive_gap, strategy_leverage_cap
from quant_system.strategies.framework_modules import (
    FrameworkEntrySignal,
    compute_a_share_strength,
    compute_signal_stop,
    detect_framework_signals_at_bar,
    prepare_execution_indicators,
)


@dataclass(frozen=True)
class BarDecision:
    market: str
    symbol: str
    bar_date: str
    direction_state: str
    action: str  # "ENTER" | "BLOCKED" | "NO_SIGNAL"
    direction: str | None = None
    rank_index: int | None = None
    entry_ref: float | None = None
    stop_price: float | None = None
    quantity: float = 0.0
    leverage: float = 1.0
    conviction_tier: str | None = None
    conviction_score: float | None = None
    strength_score: float | None = None
    block_reason: str = ""
    rule_version: str = ""
    trailing_ma_period: int = 30


@dataclass(frozen=True)
class IntrabarAmbiguityResult:
    both_touched: bool
    conservative_outcome: str  # "STOP_LOSS" | "TAKE_PROFIT" | "NONE"
    alternative_outcome: str   # "TAKE_PROFIT" | "STOP_LOSS" | "NONE"
    conservative_fill: float | None
    alternative_fill: float | None


def evaluate_intrabar_sl_tp(
    *,
    direction: Direction,
    bar_open: float,
    bar_high: float,
    bar_low: float,
    stop_price: float,
    target_price: float | None,
) -> IntrabarAmbiguityResult:
    """Explicitly report conservative (SL-first) and alternative (TP-first) paths when a daily bar touches both."""
    sl_hit = (bar_low <= stop_price) if direction == Direction.LONG else (bar_high >= stop_price)
    tp_hit = (
        (target_price is not None and bar_high >= target_price)
        if direction == Direction.LONG
        else (target_price is not None and bar_low <= target_price)
    )
    sl_fill = min(bar_open, stop_price) if direction == Direction.LONG else max(bar_open, stop_price)
    tp_fill = (
        (max(bar_open, target_price) if direction == Direction.LONG else min(bar_open, target_price))
        if target_price is not None
        else None
    )
    if sl_hit and tp_hit:
        return IntrabarAmbiguityResult(True, "STOP_LOSS", "TAKE_PROFIT", sl_fill, tp_fill)
    if sl_hit:
        return IntrabarAmbiguityResult(False, "STOP_LOSS", "STOP_LOSS", sl_fill, sl_fill)
    if tp_hit:
        return IntrabarAmbiguityResult(False, "TAKE_PROFIT", "TAKE_PROFIT", tp_fill, tp_fill)
    return IntrabarAmbiguityResult(False, "NONE", "NONE", None, None)


def decide_bar_portfolio(
    *,
    config: AppConfig,
    market: Market,
    visible_bars: dict[str, pd.DataFrame],
    benchmark_bars: pd.DataFrame | None,
    global_equity_base: float,
    free_cash_ccy: float,
    open_symbols: set[str] | None = None,
    open_risk_base: float = 0.0,
    us_long_risk_base: float = 0.0,
    us_short_risk_base: float = 0.0,
    next_bar_opens: dict[str, float] | None = None,
) -> list[BarDecision]:
    """Pure, deterministic portfolio-level bar decision shared by backtest and live scanner."""
    fw = config.framework
    mc = config.markets[market]
    assets = AssetMasterRegistry(config)
    tf = Timeframe.D1
    occupied = set(open_symbols or set())
    fx = config.fx_to_base(mc.currency)
    slip_rate = mc.slippage_bps / 10000.0

    # Benchmark direction & 60d return for A-share S7 parity
    bm_state_map: dict[pd.Timestamp, str] = {}
    bm_ret60_map: dict[pd.Timestamp, float] = {}
    if benchmark_bars is not None and not benchmark_bars.empty:
        bm_dir = compute_daily_direction_series(
            benchmark_bars,
            ma_period=fw.direction_ma_period,
            confirm_bars=fw.direction_confirm_bars,
            cross_lookback=fw.direction_cross_lookback,
            max_crosses=fw.direction_max_crosses,
            atr_period=fw.atr_period,
        )
        bm_state_map = {idx.normalize(): str(v) for idx, v in bm_dir["direction_state"].items()}
        bm_r60 = benchmark_bars["close"].astype(float) / benchmark_bars["close"].astype(float).shift(60) - 1.0
        bm_ret60_map = {idx.normalize(): (0.0 if pd.isna(v) else float(v)) for idx, v in bm_r60.items()}

    raw_candidates: list[tuple[FrameworkEntrySignal, str, str]] = []
    no_signal_decisions: list[BarDecision] = []

    for sym in sorted(visible_bars.keys()):
        df = visible_bars[sym]
        if df is None or df.empty or len(df) < 60:
            no_signal_decisions.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=str(df.index[-1].date()) if (df is not None and not df.empty) else "",
                    direction_state="NO_TRADE",
                    action="NO_SIGNAL",
                    block_reason="INSUFFICIENT_BARS",
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                )
            )
            continue
        d_dir = compute_daily_direction_series(
            df,
            ma_period=fw.direction_ma_period,
            confirm_bars=fw.direction_confirm_bars,
            cross_lookback=fw.direction_cross_lookback,
            max_crosses=fw.direction_max_crosses,
            atr_period=fw.atr_period,
        )
        ind_df = prepare_execution_indicators(df, fw, market=market)
        aligned = align_daily_direction_to_execution(d_dir, df.index, tf)
        i = len(df) - 1
        ts = df.index[i]
        d_state = str(aligned["direction_state"].iloc[i])
        sig = detect_framework_signals_at_bar(i, market, sym, tf, mc.allow_short, df, ind_df, aligned, fw)
        if sig is None:
            no_signal_decisions.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=str(ts.date()),
                    direction_state=d_state,
                    action="NO_SIGNAL",
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                )
            )
            continue

        if market == Market.A_SHARE and not fw.tony_canonical_mode and fw.enable_a_share_strength_ranking:
            s_score, rs60_pct, turn_yi = compute_a_share_strength(df, i, bm_ret60_map.get(ts.normalize(), 0.0))
            sig = replace(sig, strength_score=s_score, rs60_pct=rs60_pct, turnover_yi=turn_yi)

        pre_block = ""
        if (
            market == Market.A_SHARE
            and not fw.tony_canonical_mode
            and fw.enable_a_share_benchmark_gate
            and bm_state_map
            and bm_state_map.get(ts.normalize()) != DirectionState.LONG_ONLY.value
        ):
            pre_block = "A_SHARE_BENCHMARK_GATE"
        raw_candidates.append((sig, d_state, pre_block))

    risk_book = RiskReservationBook(
        total_equity_base=global_equity_base,
        max_portfolio_risk_pct=fw.max_portfolio_risk_pct,
        max_correlated_us_risk_pct=fw.max_correlated_us_risk_pct,
        enable_correlated_us_cap=fw.enable_correlated_us_cap,
        open_position_risk_base=open_risk_base,
        us_long_risk_base=us_long_risk_base,
        us_short_risk_base=us_short_risk_base,
    )

    decisions: list[BarDecision] = []
    cash_rem = float(free_cash_ccy)
    for rank_idx, (sig, d_state, pre_block) in enumerate(
        sorted(raw_candidates, key=lambda x: allocation_priority(x[0])), start=1
    ):
        sym = sig.symbol
        open_ref = float((next_bar_opens or {}).get(sym, sig.signal_close))
        block = pre_block
        if not block and next_bar_opens and sym in next_bar_opens:
            if excessive_gap(sig.direction, open_ref, sig.signal_close, sig.signal_atr, fw.max_entry_gap_atr):
                block = "EXCESSIVE_GAP"

        stop_res = compute_signal_stop(
            direction=sig.direction,
            entry_price=open_ref,
            signal_bar_low=sig.signal_bar_low,
            signal_bar_high=sig.signal_bar_high,
            signal_atr=sig.signal_atr,
            fw=fw,
            module=sig.module,
        )
        if stop_res is None:
            block = block or "INVALID_STOP"
            stop_px, stop_dist = 0.0, 0.0
        else:
            stop_px, stop_dist = stop_res

        conv_mult = sig.risk_multiplier if fw.enable_conviction_sizing else 1.0
        eff_risk_pct = fw.initial_risk_pct * conv_mult
        est_unit_cost = open_ref * (2.0 * mc.commission_rate + mc.stamp_duty_sell_rate + 2.0 * slip_rate)
        risk_budget_base = min(
            global_equity_base * eff_risk_pct,
            cash_rem * fx * fw.max_sub_account_trade_risk_pct,
            global_equity_base * fw.idea_max_risk_pct,
        )
        raw_qty = (risk_budget_base / max(fx, 1e-9)) / max(stop_dist + est_unit_cost, 1e-9) if stop_dist > 0 else 0.0
        lev_cap = strategy_leverage_cap(market, mc, fw, sig.conviction_tier == "HIGH")
        raw_qty = min(raw_qty, (cash_rem * lev_cap * 0.90) / max(open_ref, 1e-9)) if open_ref > 0 else 0.0
        qty = assets.round_lot_quantity(market, sym, raw_qty)
        notional = open_ref * qty
        lev = round(min(lev_cap, max(1.0, notional / max(cash_rem * 0.85, 1e-6))), 2) if notional > cash_rem else 1.0
        margin_req = notional / max(lev, 1.0)
        risk_base = stop_dist * qty * fx
        cost_base = est_unit_cost * qty * fx

        if not block:
            if sym in occupied:
                block = "ALREADY_OCCUPIED"
            elif len(occupied) >= mc.max_open_positions:
                block = "MARKET_SLOT_CAP"
            elif qty <= 0:
                block = "QTY_BELOW_MIN_LOT"
            elif margin_req > cash_rem:
                block = "INSUFFICIENT_MARGIN"
            else:
                alloc = risk_book.try_reserve(
                    market=market,
                    symbol=sym,
                    direction=sig.direction,
                    risk_base=risk_base,
                    estimated_cost_base=cost_base,
                    high_conviction_boost=(sig.conviction_tier == "HIGH"),
                )
                if alloc.approved:
                    occupied.add(sym)
                    cash_rem -= margin_req
                else:
                    block = alloc.reason

        decisions.append(
            BarDecision(
                market=market.value,
                symbol=sym,
                bar_date=str(sig.timestamp.date()),
                direction_state=d_state,
                action="ENTER" if not block else "BLOCKED",
                direction=sig.direction.value,
                rank_index=rank_idx,
                entry_ref=round(open_ref, 4),
                stop_price=round(stop_px, 4),
                quantity=qty,
                leverage=lev,
                conviction_tier=sig.conviction_tier,
                conviction_score=sig.conviction_score,
                strength_score=sig.strength_score,
                block_reason=block,
                rule_version=fw.rule_version,
                trailing_ma_period=fw.pullback_ma_period,
            )
        )

    return decisions + no_signal_decisions


def compare_decision_sets(
    left: list[BarDecision],
    right: list[BarDecision],
) -> list[dict[str, Any]]:
    """Return symbol-by-symbol decision differences (empty list = 100% parity)."""
    l_map = {d.symbol: d for d in left}
    r_map = {d.symbol: d for d in right}
    diffs: list[dict[str, Any]] = []
    for sym in sorted(set(l_map.keys()) | set(r_map.keys())):
        a = l_map.get(sym)
        b = r_map.get(sym)
        if a != b:
            category = "DATA"
            if a and b:
                if a.bar_date != b.bar_date:
                    category = "TIME"
                elif a.rule_version != b.rule_version:
                    category = "RULE"
                elif a.block_reason != b.block_reason and ("MARGIN" in a.block_reason or "MARGIN" in b.block_reason or "CAP" in a.block_reason or "CAP" in b.block_reason):
                    category = "ACCOUNT"
                elif a.block_reason != b.block_reason:
                    category = "EXECUTION_LIMIT"
            diffs.append({"symbol": sym, "category": category, "left": a, "right": b})
    return diffs
