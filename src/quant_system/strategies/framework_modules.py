"""Authoritative Entry Modules A & B (docs/trading_system_framework.md Sec. 7 & 8).

Module A (Primary): MA20 Trend Pullback
- LONG_ONLY: exec bar low <= MA20 AND close > MA20 -> next bar open LONG
- SHORT_ONLY: exec bar high >= MA20 AND close < MA20 -> next bar open SHORT

Module B (Secondary / Independent Toggle): BBWidth Contraction + 20-bar Breakout
- BBWidth = (BB_upper - BB_lower) / BB_mid
- Contraction: BBWidth <= 120-bar 20th percentile for >= 5 consecutive bars (ending on bar i-1 or i)
- LONG_ONLY: close > prior 20-bar highest high (US/A-share optional volume >= 1.2 * 20-bar avg)
- SHORT_ONLY: close < prior 20-bar lowest low (US optional volume >= 1.2 * 20-bar avg)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from quant_system.core.config import FrameworkConfig
from quant_system.core.models import Direction, DirectionState, Market, Timeframe
from quant_system.indicators.core import atr, sma


@dataclass(frozen=True)
class FrameworkEntrySignal:
    timestamp: pd.Timestamp
    market: Market
    symbol: str
    timeframe: Timeframe
    module: str  # "MODULE_A_PULLBACK" or "MODULE_B_CONTRACTION_BREAKOUT"
    direction: Direction
    signal_close: float
    signal_bar_low: float
    signal_bar_high: float
    signal_atr: float
    ma20: float
    bb_width: float | None
    trend_state: str
    market_regime: str
    volatility_regime: str
    reason: str


def prepare_execution_indicators(exec_df: pd.DataFrame, fw: FrameworkConfig) -> pd.DataFrame:
    """Precompute strictly the single-role indicators from Sec. 3.1 (MA20, ATR14, BBWidth, 20-bar High/Low, Vol20)."""
    close = exec_df["close"].astype(float)
    high = exec_df["high"].astype(float)
    low = exec_df["low"].astype(float)
    vol = exec_df["volume"].astype(float)

    ma20 = sma(close, fw.pullback_ma_period)
    atr14 = atr(exec_df, fw.atr_period)

    bb_mid = sma(close, fw.bb_period)
    bb_std = close.rolling(fw.bb_period, min_periods=fw.bb_period).std(ddof=0)
    bb_upper = bb_mid + fw.bb_std * bb_std
    bb_lower = bb_mid - fw.bb_std * bb_std
    bb_width = (bb_upper - bb_lower) / bb_mid.replace(0, np.nan)
    bb_q = bb_width.rolling(fw.bb_width_window, min_periods=fw.bb_width_window).quantile(fw.bb_width_quantile)
    in_squeeze = (bb_width <= bb_q).fillna(False)

    # Consecutive squeeze streak counter
    streak_vals = np.zeros(len(exec_df), dtype=int)
    cur = 0
    for idx, flag in enumerate(in_squeeze.values):
        cur = cur + 1 if flag else 0
        streak_vals[idx] = cur
    squeeze_streak = pd.Series(streak_vals, index=exec_df.index)

    hh20 = high.rolling(fw.breakout_lookback, min_periods=fw.breakout_lookback).max().shift(1)
    ll20 = low.rolling(fw.breakout_lookback, min_periods=fw.breakout_lookback).min().shift(1)
    vol_ma20 = vol.rolling(fw.volume_confirm_window, min_periods=fw.volume_confirm_window).mean().shift(1)

    return pd.DataFrame(
        {
            "ma20": ma20,
            "atr14": atr14,
            "bb_width": bb_width,
            "bb_q": bb_q,
            "squeeze_streak": squeeze_streak,
            "hh20": hh20,
            "ll20": ll20,
            "vol_ma20": vol_ma20,
        },
        index=exec_df.index,
    )


def detect_framework_signals_at_bar(
    i: int,
    market: Market,
    symbol: str,
    timeframe: Timeframe,
    allow_short: bool,
    exec_df: pd.DataFrame,
    ind_df: pd.DataFrame,
    aligned_dir_df: pd.DataFrame,
    fw: FrameworkConfig,
) -> FrameworkEntrySignal | None:
    """Evaluate Module A (primary) and Module B (secondary) on execution bar `i` close."""
    dir_state = str(aligned_dir_df["direction_state"].iloc[i])
    if dir_state == DirectionState.NO_TRADE.value:
        return None
    if dir_state == DirectionState.SHORT_ONLY.value and not allow_short:
        return None

    row = exec_df.iloc[i]
    ind = ind_df.iloc[i]
    ma20 = ind["ma20"]
    atr_val = ind["atr14"]
    if pd.isna(ma20) or pd.isna(atr_val) or float(atr_val) <= 0:
        return None

    ts = exec_df.index[i]
    low_v = float(row["low"])
    high_v = float(row["high"])
    close_v = float(row["close"])
    vol_v = float(row["volume"])
    ma20_v = float(ma20)
    atr_v = float(atr_val)
    bbw_v = float(ind["bb_width"]) if pd.notna(ind["bb_width"]) else None
    m_regime = str(aligned_dir_df["market_regime"].iloc[i])
    v_regime = str(aligned_dir_df["volatility_regime"].iloc[i])

    # 1. Module A (Primary): MA20 Trend Pullback (Sec. 7)
    if fw.enable_module_a:
        if dir_state == DirectionState.LONG_ONLY.value and low_v <= ma20_v and close_v > ma20_v:
            return FrameworkEntrySignal(
                timestamp=ts,
                market=market,
                symbol=symbol,
                timeframe=timeframe,
                module="MODULE_A_PULLBACK",
                direction=Direction.LONG,
                signal_close=close_v,
                signal_bar_low=low_v,
                signal_bar_high=high_v,
                signal_atr=atr_v,
                ma20=ma20_v,
                bb_width=bbw_v,
                trend_state=dir_state,
                market_regime=m_regime,
                volatility_regime=v_regime,
                reason=f"模块A多头回调：日线MA60多头 + 最低价({low_v:.2f})触及MA20({ma20_v:.2f})且收盘({close_v:.2f})重回上方",
            )
        if dir_state == DirectionState.SHORT_ONLY.value and allow_short and high_v >= ma20_v and close_v < ma20_v:
            return FrameworkEntrySignal(
                timestamp=ts,
                market=market,
                symbol=symbol,
                timeframe=timeframe,
                module="MODULE_A_PULLBACK",
                direction=Direction.SHORT,
                signal_close=close_v,
                signal_bar_low=low_v,
                signal_bar_high=high_v,
                signal_atr=atr_v,
                ma20=ma20_v,
                bb_width=bbw_v,
                trend_state=dir_state,
                market_regime=m_regime,
                volatility_regime=v_regime,
                reason=f"模块A空头反弹：日线MA60空头 + 最高价({high_v:.2f})触及MA20({ma20_v:.2f})且收盘({close_v:.2f})重回下方",
            )

    # 2. Module B (Secondary): BBWidth Contraction + 20-bar Breakout (Sec. 8)
    if fw.enable_module_b:
        hh20 = ind["hh20"]
        ll20 = ind["ll20"]
        prev_streak = int(ind_df["squeeze_streak"].iloc[i - 1]) if i > 0 else 0
        curr_streak = int(ind["squeeze_streak"])
        contracted = (curr_streak >= fw.bb_min_squeeze_bars) or (prev_streak >= fw.bb_min_squeeze_bars)
        if contracted and pd.notna(hh20) and pd.notna(ll20):
            vol_ok = True
            # Sec. 8.4: US/A-share optional volume >= 1.2x 20-bar avg; BTC does not require volume filter
            if market != Market.BTC and fw.enable_us_volume_confirm:
                vol_ma = ind["vol_ma20"]
                if pd.notna(vol_ma) and float(vol_ma) > 0:
                    vol_ok = vol_v >= float(vol_ma) * fw.volume_confirm_mult

            if vol_ok and dir_state == DirectionState.LONG_ONLY.value and close_v > float(hh20):
                return FrameworkEntrySignal(
                    timestamp=ts,
                    market=market,
                    symbol=symbol,
                    timeframe=timeframe,
                    module="MODULE_B_CONTRACTION_BREAKOUT",
                    direction=Direction.LONG,
                    signal_close=close_v,
                    signal_bar_low=low_v,
                    signal_bar_high=high_v,
                    signal_atr=atr_v,
                    ma20=ma20_v,
                    bb_width=bbw_v,
                    trend_state=dir_state,
                    market_regime=m_regime,
                    volatility_regime=v_regime,
                    reason=f"模块B收敛突破多：BBWidth连续收敛≥{fw.bb_min_squeeze_bars}根 + 收盘({close_v:.2f})突破20周期高点({float(hh20):.2f})",
                )
            if vol_ok and dir_state == DirectionState.SHORT_ONLY.value and allow_short and close_v < float(ll20):
                return FrameworkEntrySignal(
                    timestamp=ts,
                    market=market,
                    symbol=symbol,
                    timeframe=timeframe,
                    module="MODULE_B_CONTRACTION_BREAKOUT",
                    direction=Direction.SHORT,
                    signal_close=close_v,
                    signal_bar_low=low_v,
                    signal_bar_high=high_v,
                    signal_atr=atr_v,
                    ma20=ma20_v,
                    bb_width=bbw_v,
                    trend_state=dir_state,
                    market_regime=m_regime,
                    volatility_regime=v_regime,
                    reason=f"模块B收敛突破空：BBWidth连续收敛≥{fw.bb_min_squeeze_bars}根 + 收盘({close_v:.2f})跌破20周期低点({float(ll20):.2f})",
                )

    return None


def scan_series_signals(
    market: Market,
    symbol: str,
    timeframe: Timeframe,
    allow_short: bool,
    exec_df: pd.DataFrame,
    daily_dir_df: pd.DataFrame,
    fw: FrameworkConfig,
) -> tuple[pd.DataFrame, pd.DataFrame, list[FrameworkEntrySignal]]:
    """Scan an entire execution bar series and return indicators, aligned direction, and all entry signals."""
    from quant_system.regime.ma60_filter import align_daily_direction_to_execution

    ind_df = prepare_execution_indicators(exec_df, fw)
    aligned = align_daily_direction_to_execution(daily_dir_df, exec_df.index, timeframe)
    sigs: list[FrameworkEntrySignal] = []
    for i in range(len(exec_df)):
        sig = detect_framework_signals_at_bar(i, market, symbol, timeframe, allow_short, exec_df, ind_df, aligned, fw)
        if sig is not None:
            sigs.append(sig)
    return ind_df, aligned, sigs
