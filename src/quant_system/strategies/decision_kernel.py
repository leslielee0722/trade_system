"""Pure, Side-Effect-Free Shared Decision Kernel for Backtest & Live Scanner Parity (T10).

Zero network, zero DB writes, zero order execution.
Given identical fixed inputs (as_of, visible bars, benchmark, config, account equity & open positions),
both backtest and live scanner produce IDENTICAL direction, ranking, entry, stop, quantity, exit,
and rejection decisions. Also explicitly reports conservative vs optimistic paths on intrabar SL+TP ambiguity.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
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
    target_price: float | None = None
    quantity: float = 0.0
    leverage: float = 1.0
    conviction_tier: str | None = None
    conviction_score: float | None = None
    strength_score: float | None = None
    block_reason: str = ""
    rule_version: str = ""
    trailing_ma_period: int = 30
    exit_mode: str = "MA20_TRAILING"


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


def _is_suspended_bar_df(df: pd.DataFrame) -> bool:
    if df is None or df.empty:
        return False
    last = df.iloc[-1]
    vol = float(last.get("volume", 0.0) or 0.0)
    return vol <= 0.0


def compute_last_direction_state(
    daily_df: pd.DataFrame,
    *,
    ma_period: int = 60,
    confirm_bars: int = 2,
    cross_lookback: int = 20,
    max_crosses: int = 3,
) -> str:
    """Fast exact last-bar MA60 direction state matching `compute_daily_direction_series`."""
    if daily_df is None or len(daily_df) < ma_period:
        return DirectionState.NO_TRADE.value
    tail_len = min(len(daily_df), ma_period + max(cross_lookback, confirm_bars) + 5)
    sub = daily_df.iloc[-tail_len:]
    close = sub["close"].astype(float)
    ma = close.rolling(ma_period, min_periods=ma_period).mean()
    if pd.isna(ma.iloc[-1]):
        return DirectionState.NO_TRADE.value
    side = np.where(close > ma, 1, np.where(close < ma, -1, 0))
    side_s = pd.Series(side, index=sub.index).replace(0, np.nan).ffill().fillna(0)
    crossed = ((side_s != side_s.shift(1)) & (side_s != 0) & (side_s.shift(1) != 0)).astype(int)
    cross_cnt = int(crossed.iloc[-cross_lookback:].sum())
    if cross_cnt >= max_crosses:
        return DirectionState.NO_TRADE.value
    if bool((close.iloc[-confirm_bars:] > ma.iloc[-confirm_bars:]).all()):
        return DirectionState.LONG_ONLY.value
    if bool((close.iloc[-confirm_bars:] < ma.iloc[-confirm_bars:]).all()):
        return DirectionState.SHORT_ONLY.value
    return DirectionState.NO_TRADE.value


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
    global_dd_ratio: float = 0.0,
    market_dd_ratio: float = 0.0,
    recovery_only: bool = False,
) -> list[BarDecision]:
    """Pure, deterministic portfolio-level bar decision shared by backtest and live scanner."""
    fw = config.framework
    mc = config.markets[market]
    if not mc.enabled:
        return []
    assets = AssetMasterRegistry(config)
    tf = Timeframe.D1
    occupied = set(open_symbols or set())
    fx = config.fx_to_base(mc.currency)
    slip_rate = mc.slippage_bps / 10000.0
    eff_exit_mode = fw.exit_mode_for(market)
    eff_tp_r = fw.fixed_tp_r_mult_for(market)

    # Portfolio hard halt & per-market vs global drawdown tiering (T22 parity with engine & scanner)
    if global_dd_ratio >= fw.drawdown_halt_pct:
        return [
            BarDecision(
                market=market.value,
                symbol=sym,
                bar_date=str(df.index[-1].date()) if (df is not None and not df.empty) else "",
                direction_state="NO_TRADE",
                action="BLOCKED",
                block_reason="PORTFOLIO_RISK_HALT",
                rule_version=fw.rule_version,
                trailing_ma_period=fw.pullback_ma_period,
                exit_mode=eff_exit_mode,
            )
            for sym, df in sorted(visible_bars.items())
        ]
    eff_dd_ratio = market_dd_ratio if fw.per_market_dd_throttle else global_dd_ratio
    dd_mult = 1.0
    allow_heavy = True
    require_high_only = False
    if fw.enable_tiered_dd_throttle:
        if eff_dd_ratio >= fw.dd_tier2_pct:
            dd_mult = fw.dd_tier2_mult
            allow_heavy = False
            require_high_only = fw.enable_conviction_sizing
        elif eff_dd_ratio >= fw.dd_tier1_pct:
            dd_mult = fw.dd_tier1_mult
            allow_heavy = False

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
    req_warmup = (
        max(60, fw.bb_width_window)
        if (market == Market.A_SHARE and fw.market_bb_width_quantile.get("A_SHARE", fw.bb_width_quantile) < 0.999)
        else max(60, fw.direction_ma_period)
    )

    for sym in sorted(visible_bars.keys()):
        df = visible_bars[sym]
        if sym in occupied:
            no_signal_decisions.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=str(df.index[-1].date()) if (df is not None and not df.empty) else "",
                    direction_state="NO_TRADE",
                    action="NO_SIGNAL",
                    block_reason="ALREADY_OCCUPIED",
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                    exit_mode=eff_exit_mode,
                )
            )
            continue
        if df is None or df.empty or len(df) < req_warmup:
            no_signal_decisions.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=str(df.index[-1].date()) if (df is not None and not df.empty) else "",
                    direction_state="NO_TRADE",
                    action="NO_SIGNAL",
                    block_reason="WARMUP_INSUFFICIENT",
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                    exit_mode=eff_exit_mode,
                )
            )
            continue
        if _is_suspended_bar_df(df):
            no_signal_decisions.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=str(df.index[-1].date()),
                    direction_state="NO_TRADE",
                    action="NO_SIGNAL",
                    block_reason="SUSPENDED",
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                    exit_mode=eff_exit_mode,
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
                    exit_mode=eff_exit_mode,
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

        if not block and require_high_only and sig.conviction_tier != "HIGH":
            block = "DD_TIER2_DEFENSE"

        conv_mult = sig.risk_multiplier if (fw.enable_conviction_sizing and allow_heavy) else (0.5 if sig.conviction_tier == "LOW" else 1.0)
        eff_risk_pct = fw.initial_risk_pct * conv_mult * dd_mult
        est_unit_cost = open_ref * (2.0 * mc.commission_rate + mc.stamp_duty_sell_rate + 2.0 * slip_rate)
        risk_budget_base = min(
            global_equity_base * eff_risk_pct,
            cash_rem * fx * fw.max_sub_account_trade_risk_pct,
            global_equity_base * fw.idea_max_risk_pct,
        )
        raw_qty = (risk_budget_base / max(fx, 1e-9)) / max(stop_dist + est_unit_cost, 1e-9) if stop_dist > 0 else 0.0
        lev_cap = strategy_leverage_cap(market, mc, fw, sig.conviction_tier == "HIGH" and allow_heavy)
        raw_qty = min(raw_qty, (cash_rem * lev_cap * 0.90) / max(open_ref, 1e-9)) if open_ref > 0 else 0.0
        qty = assets.round_lot_quantity(market, sym, raw_qty)
        notional = open_ref * qty
        lev = round(min(lev_cap, max(1.0, notional / max(cash_rem * 0.85, 1e-6))), 2) if notional > cash_rem else 1.0
        margin_req = notional / max(lev, 1.0)
        risk_base = stop_dist * qty * fx
        cost_base = est_unit_cost * qty * fx
        target_px = (
            round(open_ref + eff_tp_r * stop_dist if sig.direction == Direction.LONG else open_ref - eff_tp_r * stop_dist, 4)
            if (eff_exit_mode == "FIXED_2R" and stop_dist > 0)
            else None
        )

        if not block and recovery_only:
            block = "RECOVERY_ONLY_EXPIRED"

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
                target_price=target_px,
                quantity=round(qty, 4),
                leverage=lev,
                conviction_tier=sig.conviction_tier,
                conviction_score=sig.conviction_score,
                strength_score=round(sig.strength_score, 2) if sig.strength_score is not None else None,
                block_reason=block,
                rule_version=fw.rule_version,
                trailing_ma_period=fw.pullback_ma_period,
                exit_mode=eff_exit_mode,
            )
        )

    return decisions + no_signal_decisions


def build_observed_decisions_from_scan(
    *,
    config: AppConfig,
    market: Market,
    target_close_date: str,
    symbol_results: list[dict[str, Any]],
) -> list[BarDecision]:
    """P0-1 (T35): Translate REAL committed scanner `symbol_results` into `BarDecision` records.

    STRICTLY NEVER invokes `decide_bar_portfolio` or strategy signal detectors. Any mutation
    or discrepancy in the real scanner output flows verbatim into `observed_decisions.json`
    so independent replay immediately catches it.
    """
    fw = config.framework
    eff_exit_mode = fw.exit_mode_for(market)
    out: list[BarDecision] = []
    for row in sorted(symbol_results, key=lambda r: str(r.get("symbol", ""))):
        sym = str(row.get("symbol", ""))
        st = str(row.get("status", ""))
        bar_date = str(row.get("last_bar_date") or target_close_date)[:10]
        d_state = str(row.get("direction_state") or "NO_TRADE")
        sig = row.get("signal") if isinstance(row.get("signal"), dict) else None

        if st == "SIGNAL_APPROVED" and sig is not None:
            out.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=str(sig.get("signal_date") or bar_date)[:10],
                    direction_state=str(sig.get("direction_state") or d_state),
                    action="ENTER",
                    direction=str(sig.get("direction") or "") or None,
                    rank_index=int(sig["latest_bar_rank_index"]) if sig.get("latest_bar_rank_index") is not None else (int(row["rank_index"]) if row.get("rank_index") is not None else None),
                    entry_ref=round(float(sig["entry_price"]), 4) if sig.get("entry_price") is not None else None,
                    stop_price=round(float(sig["stop_price"]), 4) if sig.get("stop_price") is not None else None,
                    target_price=round(float(sig["target_price"]), 4) if sig.get("target_price") is not None else None,
                    quantity=round(float(sig.get("suggested_qty", 0.0) or 0.0), 4),
                    leverage=float(sig.get("suggested_leverage", 1.0) or 1.0),
                    conviction_tier=sig.get("conviction_tier"),
                    conviction_score=float(sig["conviction_score"]) if sig.get("conviction_score") is not None else None,
                    strength_score=round(float(sig["strength_score"]), 2) if sig.get("strength_score") is not None else None,
                    block_reason="",
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                    exit_mode=eff_exit_mode,
                )
            )
        elif st == "SIGNAL_BLOCKED":
            blk = (
                str(sig.get("block_code") or sig.get("block_reason") or row.get("detail") or "BLOCKED")
                if sig is not None
                else str(row.get("detail") or "BLOCKED")
            )
            out.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=str((sig.get("signal_date") if sig else None) or bar_date)[:10],
                    direction_state=str((sig.get("direction_state") if sig else None) or d_state),
                    action="BLOCKED",
                    direction=(str(sig.get("direction")) if sig and sig.get("direction") else None),
                    rank_index=int(sig["latest_bar_rank_index"]) if (sig and sig.get("latest_bar_rank_index") is not None) else (int(row["rank_index"]) if row.get("rank_index") is not None else None),
                    entry_ref=round(float(sig["entry_price"]), 4) if (sig and sig.get("entry_price") is not None) else None,
                    stop_price=round(float(sig["stop_price"]), 4) if (sig and sig.get("stop_price") is not None) else None,
                    target_price=round(float(sig["target_price"]), 4) if (sig and sig.get("target_price") is not None) else None,
                    quantity=round(float(sig.get("suggested_qty", 0.0) or 0.0), 4) if sig else 0.0,
                    leverage=float(sig.get("suggested_leverage", 1.0) or 1.0) if sig else 1.0,
                    conviction_tier=sig.get("conviction_tier") if sig else None,
                    conviction_score=float(sig["conviction_score"]) if (sig and sig.get("conviction_score") is not None) else None,
                    strength_score=round(float(sig["strength_score"]), 2) if (sig and sig.get("strength_score") is not None) else None,
                    block_reason=blk,
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                    exit_mode=eff_exit_mode,
                )
            )
        elif st == "SIGNAL_EXPIRED":
            sig_dt = str(sig.get("signal_date") or "")[:10] if sig is not None else ""
            if sig is not None and sig_dt == target_close_date[:10]:
                # Signal triggered ON target_close_date and expired due to recovery_only
                blk = str(sig.get("block_code") or "RECOVERY_ONLY_EXPIRED")
                out.append(
                    BarDecision(
                        market=market.value,
                        symbol=sym,
                        bar_date=sig_dt,
                        direction_state=str(sig.get("direction_state") or d_state),
                        action="BLOCKED",
                        direction=str(sig.get("direction") or "") or None,
                        rank_index=int(sig["latest_bar_rank_index"]) if sig.get("latest_bar_rank_index") is not None else (int(row["rank_index"]) if row.get("rank_index") is not None else None),
                        entry_ref=round(float(sig["entry_price"]), 4) if sig.get("entry_price") is not None else None,
                        stop_price=round(float(sig["stop_price"]), 4) if sig.get("stop_price") is not None else None,
                        target_price=round(float(sig["target_price"]), 4) if sig.get("target_price") is not None else None,
                        quantity=round(float(sig.get("suggested_qty", 0.0) or 0.0), 4),
                        leverage=float(sig.get("suggested_leverage", 1.0) or 1.0),
                        conviction_tier=sig.get("conviction_tier"),
                        conviction_score=float(sig["conviction_score"]) if sig.get("conviction_score") is not None else None,
                        strength_score=round(float(sig["strength_score"]), 2) if sig.get("strength_score") is not None else None,
                        block_reason=blk,
                        rule_version=fw.rule_version,
                        trailing_ma_period=fw.pullback_ma_period,
                        exit_mode=eff_exit_mode,
                    )
                )
            else:
                # 1-2 day old historical signal: on target_close_date itself there was NO signal
                out.append(
                    BarDecision(
                        market=market.value,
                        symbol=sym,
                        bar_date=bar_date,
                        direction_state=d_state,
                        action="NO_SIGNAL",
                        block_reason="",
                        rule_version=fw.rule_version,
                        trailing_ma_period=fw.pullback_ma_period,
                        exit_mode=eff_exit_mode,
                    )
                )
        elif st == "WARMUP_INSUFFICIENT":
            out.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=bar_date,
                    direction_state="NO_TRADE",
                    action="NO_SIGNAL",
                    block_reason="WARMUP_INSUFFICIENT",
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                    exit_mode=eff_exit_mode,
                )
            )
        elif st == "SUSPENDED":
            out.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=bar_date,
                    direction_state="NO_TRADE",
                    action="NO_SIGNAL",
                    block_reason="SUSPENDED",
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                    exit_mode=eff_exit_mode,
                )
            )
        elif st == "OPEN_POSITION":
            out.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=bar_date,
                    direction_state="NO_TRADE",
                    action="NO_SIGNAL",
                    block_reason="ALREADY_OCCUPIED",
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                    exit_mode=eff_exit_mode,
                )
            )
        elif st == "NO_SIGNAL":
            out.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=bar_date,
                    direction_state=d_state,
                    action="NO_SIGNAL",
                    block_reason="",
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                    exit_mode=eff_exit_mode,
                )
            )
        else:
            out.append(
                BarDecision(
                    market=market.value,
                    symbol=sym,
                    bar_date=bar_date,
                    direction_state=d_state,
                    action="BLOCKED",
                    block_reason=str(row.get("detail") or st or "UNKNOWN_STATUS"),
                    rule_version=fw.rule_version,
                    trailing_ma_period=fw.pullback_ma_period,
                    exit_mode=eff_exit_mode,
                )
            )
    return out


def compare_decision_sets(
    left: list[BarDecision],
    right: list[BarDecision],
) -> list[dict[str, Any]]:
    """Return symbol-by-symbol decision differences (empty list = 100% parity)."""
    l_map = {(d.market, d.bar_date, d.symbol): d for d in left}
    r_map = {(d.market, d.bar_date, d.symbol): d for d in right}
    diffs: list[dict[str, Any]] = []
    for key in sorted(set(l_map.keys()) | set(r_map.keys())):
        a = l_map.get(key)
        b = r_map.get(key)
        if a != b:
            category = "MISSING_ROW" if (a is None or b is None) else "DATA"
            if a and b:
                if a.bar_date != b.bar_date:
                    category = "TIME"
                elif a.rule_version != b.rule_version or a.exit_mode != b.exit_mode:
                    category = "RULE"
                elif a.block_reason != b.block_reason and (
                    "MARGIN" in a.block_reason or "MARGIN" in b.block_reason or "CAP" in a.block_reason or "CAP" in b.block_reason or "DD_" in a.block_reason or "DD_" in b.block_reason
                ):
                    category = "ACCOUNT"
                elif a.block_reason != b.block_reason:
                    category = "EXECUTION_LIMIT"
            diffs.append({"market": key[0], "bar_date": key[1], "symbol": key[2], "category": category, "left": a, "right": b})
    return diffs


def export_decision_diff_report(
    left: list[BarDecision],
    right: list[BarDecision],
    *,
    output_csv: str | Path,
) -> dict[str, Any]:
    """T22: Compare two decision streams, write `decision_diff.csv`, and refuse empty sample as PASSED."""
    import csv
    from pathlib import Path

    diffs = compare_decision_sets(left, right)
    all_keys = sorted(set((d.market, d.bar_date, d.symbol) for d in left) | set((d.market, d.bar_date, d.symbol) for d in right))
    missing_rows = sum(1 for d in diffs if d["category"] == "MISSING_ROW")
    mismatched_rows = len(diffs) - missing_rows
    compared_rows = len(all_keys)
    verified = (compared_rows > 0) and (len(diffs) == 0)

    out_p = Path(output_csv)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with out_p.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["market", "bar_date", "symbol", "category", "left_action", "right_action", "left_qty", "right_qty", "left_block", "right_block"])
        for d in diffs:
            la, ra = d["left"], d["right"]
            w.writerow([
                d["market"], d["bar_date"], d["symbol"], d["category"],
                la.action if la else "MISSING", ra.action if ra else "MISSING",
                la.quantity if la else "", ra.quantity if ra else "",
                la.block_reason if la else "", ra.block_reason if ra else "",
            ])
    return {
        "verified": verified,
        "compared_rows": compared_rows,
        "missing_rows": missing_rows,
        "mismatched_rows": mismatched_rows,
        "unexplained_mismatches": len(diffs),
        "csv_path": str(out_p),
    }
