"""Pure Daily MA60 Direction Filter (docs/trading_system_framework.md Sec. 6).

Outputs strictly one of three states:
- LONG_ONLY: 2 consecutive daily closes > MA60 AND < 3 crosses in last 20 daily bars
- SHORT_ONLY: 2 consecutive daily closes < MA60 AND < 3 crosses in last 20 daily bars
- NO_TRADE: >= 3 MA60 crosses in last 20 daily bars, or neither 2-bar confirmation holds

Also attaches auxiliary analytics tags (market_regime, volatility_regime) solely for
Sec. 14.3 grouped reporting — never overriding the pure MA60 rule.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.core.models import DirectionState, Timeframe
from quant_system.indicators.core import atr, sma


def compute_daily_direction_series(
    daily_df: pd.DataFrame,
    ma_period: int = 60,
    confirm_bars: int = 2,
    cross_lookback: int = 20,
    max_crosses: int = 3,
    atr_period: int = 14,
    exit_ma_period: int = 20,
) -> pd.DataFrame:
    """Compute daily MA60 direction state series without any redundant indicator voting."""
    if daily_df is None or daily_df.empty:
        return pd.DataFrame(
            columns=["close", "ma60", "exit_ma", "cross_count_20", "direction_state", "market_regime", "volatility_regime", "atr_pct"]
        )

    close = daily_df["close"].astype(float)
    ma60 = sma(close, ma_period)
    exit_ma = sma(close, exit_ma_period)

    above = (close > ma60).astype(int)
    below = (close < ma60).astype(int)

    # A crossing occurs when close moves from >MA60 to <=MA60 or from <MA60 to >=MA60 (sign change)
    side = np.where(close > ma60, 1, np.where(close < ma60, -1, 0))
    side_s = pd.Series(side, index=daily_df.index)
    # Forward-fill exact ties (side==0) so touching MA60 doesn't double-count crosses
    side_ff = side_s.replace(0, np.nan).ffill().fillna(0)
    crossed = ((side_ff != side_ff.shift(1)) & (side_ff != 0) & (side_ff.shift(1) != 0)).astype(int)
    cross_count = crossed.rolling(cross_lookback, min_periods=1).sum().fillna(0).astype(int)

    above_streak = above.rolling(confirm_bars, min_periods=confirm_bars).sum() == confirm_bars
    below_streak = below.rolling(confirm_bars, min_periods=confirm_bars).sum() == confirm_bars

    states: list[str] = []
    regimes: list[str] = []
    for i in range(len(daily_df)):
        if pd.isna(ma60.iloc[i]) or int(cross_count.iloc[i]) >= max_crosses:
            states.append(DirectionState.NO_TRADE.value)
            regimes.append("CHOP")
        elif bool(above_streak.iloc[i]):
            states.append(DirectionState.LONG_ONLY.value)
            regimes.append("BULL")
        elif bool(below_streak.iloc[i]):
            states.append(DirectionState.SHORT_ONLY.value)
            regimes.append("BEAR")
        else:
            states.append(DirectionState.NO_TRADE.value)
            regimes.append("CHOP")

    atr_s = atr(daily_df, atr_period)
    atr_pct = (atr_s / close.replace(0, np.nan)).fillna(0.0)
    vol_med = atr_pct.rolling(120, min_periods=20).median().bfill().fillna(0.02)
    vol_regime = np.where(atr_pct >= vol_med, "HIGH_VOL", "LOW_VOL")

    return pd.DataFrame(
        {
            "close": close,
            "ma60": ma60,
            "exit_ma": exit_ma,
            "cross_count_20": cross_count,
            "direction_state": states,
            "market_regime": regimes,
            "volatility_regime": vol_regime,
            "atr_pct": atr_pct,
        },
        index=daily_df.index,
    )


def align_daily_direction_to_execution(
    daily_dir_df: pd.DataFrame,
    exec_index: pd.DatetimeIndex,
    exec_timeframe: Timeframe,
) -> pd.DataFrame:
    """Align daily MA60 direction to execution timestamps with STRICT zero-lookahead guarantee.

    - For 1D execution (US Stocks / A-Share): bar `t` close sees daily bar `t` close (executes at `t+1` open).
    - For intraday 4H execution (BTC): bar at timestamp `ts` ONLY sees the latest strictly COMPLETED daily bar
      whose date < `ts.normalize()` (zero intraday lookahead!).
    """
    if daily_dir_df.empty or len(exec_index) == 0:
        return pd.DataFrame(
            {
                "direction_state": [DirectionState.NO_TRADE.value] * len(exec_index),
                "market_regime": ["CHOP"] * len(exec_index),
                "volatility_regime": ["LOW_VOL"] * len(exec_index),
                "daily_ma60": [np.nan] * len(exec_index),
                "daily_close": [np.nan] * len(exec_index),
                "daily_exit_ma": [np.nan] * len(exec_index),
                "cross_count_20": [0] * len(exec_index),
            },
            index=exec_index,
        )

    daily_dates = daily_dir_df.index.normalize()
    dir_vals = daily_dir_df["direction_state"].values
    reg_vals = daily_dir_df["market_regime"].values
    vol_vals = daily_dir_df["volatility_regime"].values
    ma_vals = daily_dir_df["ma60"].values
    close_vals = daily_dir_df["close"].values if "close" in daily_dir_df.columns else np.full(len(daily_dir_df), np.nan)
    exit_ma_vals = daily_dir_df["exit_ma"].values if "exit_ma" in daily_dir_df.columns else np.full(len(daily_dir_df), np.nan)
    cross_vals = daily_dir_df["cross_count_20"].values

    exec_dates = exec_index.normalize()
    if exec_timeframe == Timeframe.D1:
        # On daily close of day d, day d's close is complete -> searchsorted right - 1
        pos = daily_dates.searchsorted(exec_dates, side="right") - 1
    else:
        # On 4H intraday bar during day d, day d is NOT closed yet -> strictly use day < d (side="left" - 1)
        pos = daily_dates.searchsorted(exec_dates, side="left") - 1

    out_dir = []
    out_reg = []
    out_vol = []
    out_ma = []
    out_close = []
    out_exit_ma = []
    out_cross = []
    for idx_pos in pos:
        if idx_pos < 0:
            out_dir.append(DirectionState.NO_TRADE.value)
            out_reg.append("CHOP")
            out_vol.append("LOW_VOL")
            out_ma.append(np.nan)
            out_close.append(np.nan)
            out_exit_ma.append(np.nan)
            out_cross.append(0)
        else:
            out_dir.append(str(dir_vals[idx_pos]))
            out_reg.append(str(reg_vals[idx_pos]))
            out_vol.append(str(vol_vals[idx_pos]))
            out_ma.append(float(ma_vals[idx_pos]) if pd.notna(ma_vals[idx_pos]) else np.nan)
            out_close.append(float(close_vals[idx_pos]) if pd.notna(close_vals[idx_pos]) else np.nan)
            out_exit_ma.append(float(exit_ma_vals[idx_pos]) if pd.notna(exit_ma_vals[idx_pos]) else np.nan)
            out_cross.append(int(cross_vals[idx_pos]))

    return pd.DataFrame(
        {
            "direction_state": out_dir,
            "market_regime": out_reg,
            "volatility_regime": out_vol,
            "daily_ma60": out_ma,
            "daily_close": out_close,
            "daily_exit_ma": out_exit_ma,
            "cross_count_20": out_cross,
        },
        index=exec_index,
    )
