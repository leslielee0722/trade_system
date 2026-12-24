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
from quant_system.core.industry_map import resolve_symbol_industry
from quant_system.core.models import Direction, DirectionState, Market, Timeframe
from quant_system.data.pit_a_share import a_share_price_limit_pct, is_limit_up_unbuyable
from quant_system.regime.ma60_filter import align_daily_direction_to_execution, compute_daily_direction_series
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
class OpenPositionDecision:
    market: str
    symbol: str
    direction: str
    action: str  # "HOLD" | "MOVE_STOP_BREAKEVEN" | "EXIT_TRAILING_MA" | "EXIT_PREMISE_INVALID"
    reason: str
    current_r: float
    peak_r: float
    recommended_stop: float
    breakeven_stop: float
    trailing_ma_period: int
    trailing_ma_value: float | None
    ma_safety_cushion_pct: float | None
    t_plus_one_locked: bool = False


def compute_breakeven_stop_price(
    *,
    config: AppConfig,
    market: Market,
    direction: Direction,
    entry_price: float,
    quantity: float = 1.0,
    contract_multiplier: float = 1.0,
    accrued_funding_ccy: float = 0.0,
) -> float:
    """Bit-exact breakeven stop price matching `FrameworkPortfolioBacktester` (round-trip fees + slippage + funding)."""
    fw = config.framework
    mc = config.markets[market]
    be_buf = 0.0
    if fw.breakeven_include_cost_buffer:
        slip_r = mc.slippage_bps / 10000.0
        unit_fund = max(0.0, float(accrued_funding_ccy)) / max(float(quantity) * float(contract_multiplier), 1e-9)
        be_buf = (
            float(entry_price)
            * (2.0 * mc.commission_rate + mc.stamp_duty_sell_rate + 2.0 * slip_r)
            * fw.breakeven_cost_buffer_mult
            + unit_fund
        )
    if direction == Direction.LONG:
        return round(float(entry_price) + be_buf, 6)
    return round(max(1e-6, float(entry_price) - be_buf), 6)


def decide_open_position_action(
    *,
    config: AppConfig,
    market: Market,
    symbol: str,
    direction: Direction,
    entry_price: float,
    initial_stop: float,
    current_stop: float,
    mark_price: float,
    confirmed_close: float,
    direction_state: str,
    trailing_ma_value: float | None,
    signal_atr: float = 0.0,
    bar_high: float | None = None,
    bar_low: float | None = None,
    signal_bar_low: float | None = None,
    signal_bar_high: float | None = None,
    quantity: float = 1.0,
    contract_multiplier: float = 1.0,
    breakeven_activated: bool = False,
    accrued_funding_ccy: float = 0.0,
    t_plus_one_locked: bool = False,
) -> OpenPositionDecision:
    """Unified side-effect-free open-position lifecycle kernel shared by AutoTrader, Scanner, and Morning Playbook."""
    fw = config.framework
    r_dist = max(abs(float(entry_price) - float(initial_stop)), 1e-9)
    sign = 1.0 if direction == Direction.LONG else -1.0
    cur_r = sign * (float(mark_price) - float(entry_price)) / r_dist
    favorable_px = (
        max(float(mark_price), float(bar_high) if bar_high is not None else float(mark_price))
        if direction == Direction.LONG
        else min(float(mark_price), float(bar_low) if bar_low is not None else float(mark_price))
    )
    peak_r = sign * (favorable_px - float(entry_price)) / r_dist

    be_px = compute_breakeven_stop_price(
        config=config,
        market=market,
        direction=direction,
        entry_price=entry_price,
        quantity=quantity,
        contract_multiplier=contract_multiplier,
        accrued_funding_ccy=accrued_funding_ccy,
    )

    ma_cushion: float | None = None
    if trailing_ma_value is not None and np.isfinite(trailing_ma_value) and trailing_ma_value > 0:
        ma_cushion = round(sign * (float(confirmed_close) - float(trailing_ma_value)) / float(trailing_ma_value) * 100.0, 2)

    expected_dir = DirectionState.LONG_ONLY.value if direction == Direction.LONG else DirectionState.SHORT_ONLY.value
    if not t_plus_one_locked:
        if direction_state != expected_dir:
            return OpenPositionDecision(
                market=market.value,
                symbol=symbol,
                direction=direction.value,
                action="EXIT_PREMISE_INVALID",
                reason=f"日线MA{fw.direction_ma_period}方向变为 {direction_state} (依据消失)",
                current_r=round(cur_r, 3),
                peak_r=round(peak_r, 3),
                recommended_stop=float(current_stop),
                breakeven_stop=be_px,
                trailing_ma_period=fw.pullback_ma_period,
                trailing_ma_value=trailing_ma_value,
                ma_safety_cushion_pct=ma_cushion,
            )
        if direction == Direction.LONG and signal_bar_low is not None and signal_bar_low > 0 and confirmed_close < signal_bar_low:
            return OpenPositionDecision(
                market=market.value,
                symbol=symbol,
                direction=direction.value,
                action="EXIT_PREMISE_INVALID",
                reason=f"收盘跌破信号K线低点 {signal_bar_low:.4f} (结构失效)",
                current_r=round(cur_r, 3),
                peak_r=round(peak_r, 3),
                recommended_stop=float(current_stop),
                breakeven_stop=be_px,
                trailing_ma_period=fw.pullback_ma_period,
                trailing_ma_value=trailing_ma_value,
                ma_safety_cushion_pct=ma_cushion,
            )
        if direction == Direction.SHORT and signal_bar_high is not None and signal_bar_high > 0 and confirmed_close > signal_bar_high:
            return OpenPositionDecision(
                market=market.value,
                symbol=symbol,
                direction=direction.value,
                action="EXIT_PREMISE_INVALID",
                reason=f"收盘升破信号K线高点 {signal_bar_high:.4f} (结构失效)",
                current_r=round(cur_r, 3),
                peak_r=round(peak_r, 3),
                recommended_stop=float(current_stop),
                breakeven_stop=be_px,
                trailing_ma_period=fw.pullback_ma_period,
                trailing_ma_value=trailing_ma_value,
                ma_safety_cushion_pct=ma_cushion,
            )
        if (
            fw.exit_mode_for(market) == "MA20_TRAILING"
            and trailing_ma_value is not None
            and np.isfinite(trailing_ma_value)
            and (
                (direction == Direction.LONG and confirmed_close < trailing_ma_value)
                or (direction == Direction.SHORT and confirmed_close > trailing_ma_value)
            )
        ):
            return OpenPositionDecision(
                market=market.value,
                symbol=symbol,
                direction=direction.value,
                action="EXIT_TRAILING_MA",
                reason=f"收盘破位 MA{fw.pullback_ma_period} ({trailing_ma_value:.4f}) 趋势跟踪离场",
                current_r=round(cur_r, 3),
                peak_r=round(peak_r, 3),
                recommended_stop=float(current_stop),
                breakeven_stop=be_px,
                trailing_ma_period=fw.pullback_ma_period,
                trailing_ma_value=trailing_ma_value,
                ma_safety_cushion_pct=ma_cushion,
            )

    eff_be_r = fw.breakeven_trigger_r_for(market)
    if peak_r >= eff_be_r and not breakeven_activated:
        min_gap = max(float(signal_atr) * 0.05, abs(float(entry_price)) * 0.0005)
        if direction == Direction.LONG and be_px > float(current_stop) + 1e-6 and float(mark_price) > be_px + min_gap:
            return OpenPositionDecision(
                market=market.value,
                symbol=symbol,
                direction=direction.value,
                action="MOVE_STOP_BREAKEVEN",
                reason=f"已达 +{peak_r:.2f}R (>= +{eff_be_r:g}R)，上移至含成本缓冲保本止损 {be_px:.4f}",
                current_r=round(cur_r, 3),
                peak_r=round(peak_r, 3),
                recommended_stop=be_px,
                breakeven_stop=be_px,
                trailing_ma_period=fw.pullback_ma_period,
                trailing_ma_value=trailing_ma_value,
                ma_safety_cushion_pct=ma_cushion,
                t_plus_one_locked=t_plus_one_locked,
            )
        if direction == Direction.SHORT and (float(current_stop) <= 0 or be_px < float(current_stop) - 1e-6) and float(mark_price) < be_px - min_gap:
            return OpenPositionDecision(
                market=market.value,
                symbol=symbol,
                direction=direction.value,
                action="MOVE_STOP_BREAKEVEN",
                reason=f"已达 +{peak_r:.2f}R (>= +{eff_be_r:g}R)，下移至含成本缓冲保本止损 {be_px:.4f}",
                current_r=round(cur_r, 3),
                peak_r=round(peak_r, 3),
                recommended_stop=be_px,
                breakeven_stop=be_px,
                trailing_ma_period=fw.pullback_ma_period,
                trailing_ma_value=trailing_ma_value,
                ma_safety_cushion_pct=ma_cushion,
                t_plus_one_locked=t_plus_one_locked,
            )

    return OpenPositionDecision(
        market=market.value,
        symbol=symbol,
        direction=direction.value,
        action="HOLD",
        reason="趋势完好，继续按保护止损与跟踪均线持有",
        current_r=round(cur_r, 3),
        peak_r=round(peak_r, 3),
        recommended_stop=float(current_stop),
        breakeven_stop=be_px,
        trailing_ma_period=fw.pullback_ma_period,
        trailing_ma_value=trailing_ma_value,
        ma_safety_cushion_pct=ma_cushion,
        t_plus_one_locked=t_plus_one_locked,
    )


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
    next_bar_ohlc: dict[str, tuple[float, float, float]] | None = None,
    global_dd_ratio: float = 0.0,
    market_dd_ratio: float = 0.0,
    recovery_only: bool = False,
    market_equity_ccy: float | None = None,
    symbol_industries: dict[str, str] | None = None,
    symbol_names: dict[str, str] | None = None,
    safe_mode_active: bool = False,
    account_kill_switch_active: bool = False,
    market_halt_active: bool = False,
) -> list[BarDecision]:
    """Pure, deterministic portfolio-level bar decision shared by backtest and live scanner."""
    from quant_system.risk.allocator import RiskReservationBook, allocation_priority, excessive_gap, strategy_leverage_cap
    from quant_system.risk.unified_account_risk import evaluate_unified_account_and_market_risk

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

    # F30: Unified per-market sub-account halt vs portfolio drawdown halt & tiering (100% parity with engine, scanner & OMS)
    unified_risk = evaluate_unified_account_and_market_risk(
        config=config,
        market=market,
        action="OPEN",
        market_dd_ratio=market_dd_ratio,
        global_dd_ratio=global_dd_ratio,
    )
    if not unified_risk.allowed:
        return [
            BarDecision(
                market=market.value,
                symbol=sym,
                bar_date=str(df.index[-1].date()) if (df is not None and not df.empty) else "",
                direction_state="NO_TRADE",
                action="BLOCKED",
                block_reason=unified_risk.block_code,
                rule_version=fw.rule_version,
                trailing_ma_period=fw.pullback_ma_period,
                exit_mode=eff_exit_mode,
            )
            for sym, df in sorted(visible_bars.items())
        ]
    dd_mult = unified_risk.dd_throttle_mult
    allow_heavy = unified_risk.allow_heavy
    require_high_only = unified_risk.require_high_conviction_only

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

    own_eq_for_book = (
        float(market_equity_ccy if market_equity_ccy is not None else free_cash_ccy) * fx
        if fw.per_market_independent_sizing
        else global_equity_base
    )
    risk_book = RiskReservationBook(
        total_equity_base=own_eq_for_book,
        max_portfolio_risk_pct=fw.max_portfolio_risk_pct,
        max_correlated_us_risk_pct=fw.max_correlated_us_risk_pct,
        enable_correlated_us_cap=fw.enable_correlated_us_cap,
        open_position_risk_base=open_risk_base,
        us_long_risk_base=us_long_risk_base,
        us_short_risk_base=us_short_risk_base,
    )

    decisions: list[BarDecision] = []
    cash_rem = float(free_cash_ccy)
    ind_cap = int(fw.max_positions_per_industry) if market == Market.A_SHARE else 0
    industry_counts: dict[str, int] = {}
    if ind_cap > 0:
        for occ_sym in occupied:
            occ_ind = (symbol_industries or {}).get(occ_sym) or resolve_symbol_industry(
                market, occ_sym, name=(symbol_names or {}).get(occ_sym, "")
            )
            industry_counts[occ_ind] = industry_counts.get(occ_ind, 0) + 1

    for rank_idx, (sig, d_state, pre_block) in enumerate(
        sorted(raw_candidates, key=lambda x: allocation_priority(x[0])), start=1
    ):
        sym = sig.symbol
        sym_nm = (symbol_names or {}).get(sym, "")
        sym_ind = (symbol_industries or {}).get(sym) or resolve_symbol_industry(market, sym, name=sym_nm)
        open_ref = float((next_bar_opens or {}).get(sym, sig.signal_close))
        block = pre_block
        if not block and market == Market.A_SHARE and fw.enforce_cn_limit_locks:
            if next_bar_ohlc and sym in next_bar_ohlc:
                nb_open, nb_high, nb_low = next_bar_ohlc[sym]
                if is_limit_up_unbuyable(sig.signal_close, nb_open, nb_high, nb_low, sym, name=sym_nm):
                    block = "LIMIT_UP_UNBUYABLE"
            elif next_bar_opens and sym in next_bar_opens:
                lim_pct = a_share_price_limit_pct(sym, name=sym_nm)
                if open_ref >= round(sig.signal_close * (1.0 + lim_pct), 2) * 0.9985:
                    block = "LIMIT_UP_UNBUYABLE"
        if not block and next_bar_opens and sym in next_bar_opens:
            if excessive_gap(sig.direction, open_ref, sig.signal_close, sig.signal_atr, fw.max_entry_gap_atr_for(market)):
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
        eff_risk_pct = fw.initial_risk_pct_for(market) * conv_mult * dd_mult
        comp_cap = fw.compounding_cap_for(market)
        if comp_cap > 1.0 and market_equity_ccy and mc.initial_capital > 0:
            eff_risk_pct *= min(comp_cap, max(1.0, float(market_equity_ccy) / mc.initial_capital))
        est_unit_cost = open_ref * (2.0 * mc.commission_rate + mc.stamp_duty_sell_rate + 2.0 * slip_rate)
        own_eq_ccy = float(market_equity_ccy) if market_equity_ccy is not None else float(free_cash_ccy)
        sizing_eq_base = (own_eq_ccy * fx) if fw.per_market_independent_sizing else global_equity_base
        risk_budget_base = min(
            sizing_eq_base * eff_risk_pct,
            cash_rem * fx * fw.max_sub_account_trade_risk_pct,
            sizing_eq_base * fw.idea_max_risk_pct,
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
        if not block and safe_mode_active:
            block = "SAFE_MODE_VERSION_MISMATCH"
        if not block and account_kill_switch_active:
            block = "KILL_SWITCH_OR_RISK_HALT"
        if not block and market_halt_active:
            block = "MARKET_RISK_HALT"

        if not block:
            if sym in occupied:
                block = "ALREADY_OCCUPIED"
            elif len(occupied) >= mc.max_open_positions:
                block = "MARKET_SLOT_CAP"
            elif ind_cap > 0 and industry_counts.get(sym_ind, 0) >= ind_cap:
                block = "INDUSTRY_CAP_REACHED"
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
                    if ind_cap > 0:
                        industry_counts[sym_ind] = industry_counts.get(sym_ind, 0) + 1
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
