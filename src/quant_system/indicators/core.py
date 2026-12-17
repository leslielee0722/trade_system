"""Core mathematical indicators: Kaufman ER/KAMA, ATR, ADX, Donchian, Vegas Tunnel, RS."""

from __future__ import annotations

import numpy as np
import pandas as pd


def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(period, min_periods=max(1, period // 2)).mean()


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False, min_periods=1).mean()


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr1 = df["high"] - df["low"]
    tr2 = (df["high"] - prev_close).abs()
    tr3 = (df["low"] - prev_close).abs()
    return pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    tr = true_range(df)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=1).mean()


def adx(df: pd.DataFrame, period: int = 14) -> pd.DataFrame:
    """Wilder's ADX with +DI and -DI."""
    high = df["high"]
    low = df["low"]
    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=df.index)

    tr_smooth = true_range(df).ewm(alpha=1.0 / period, adjust=False, min_periods=1).mean()
    plus_di = 100.0 * plus_dm.ewm(alpha=1.0 / period, adjust=False, min_periods=1).mean() / tr_smooth.replace(0, np.nan)
    minus_di = 100.0 * minus_dm.ewm(alpha=1.0 / period, adjust=False, min_periods=1).mean() / tr_smooth.replace(0, np.nan)

    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    adx_val = dx.ewm(alpha=1.0 / period, adjust=False, min_periods=1).mean()
    return pd.DataFrame({"adx": adx_val.fillna(0.0), "plus_di": plus_di.fillna(0.0), "minus_di": minus_di.fillna(0.0)})


def donchian(df: pd.DataFrame, period: int = 20) -> pd.DataFrame:
    """Causal Donchian channel (shifted by 1 bar so breakout compares today vs prior N bars)."""
    upper = df["high"].rolling(period, min_periods=period).max().shift(1)
    lower = df["low"].rolling(period, min_periods=period).min().shift(1)
    mid = (upper + lower) / 2.0
    return pd.DataFrame({"upper": upper, "lower": lower, "mid": mid})


def efficiency_ratio(close: pd.Series, period: int = 10) -> pd.Series:
    """Perry Kaufman's Efficiency Ratio (ER) in [0, 1].

    ER -> 1.0: pure directional trend (clean signal).
    ER -> 0.0: pure sideways chop/noise.
    """
    direction = (close - close.shift(period)).abs()
    volatility = close.diff().abs().rolling(period, min_periods=period).sum()
    er = direction / volatility.replace(0.0, np.nan)
    return er.clip(0.0, 1.0).fillna(0.0)


def kama(
    close: pd.Series,
    er_period: int = 10,
    fast_sc: int = 2,
    slow_sc: int = 30,
) -> pd.Series:
    """Perry Kaufman's Adaptive Moving Average (KAMA)."""
    er = efficiency_ratio(close, period=er_period)
    fast_alpha = 2.0 / (fast_sc + 1.0)
    slow_alpha = 2.0 / (slow_sc + 1.0)
    sc = (er * (fast_alpha - slow_alpha) + slow_alpha) ** 2

    values = close.to_numpy(dtype=float)
    sc_arr = sc.to_numpy(dtype=float)
    out = np.full(len(values), np.nan, dtype=float)
    if len(values) == 0:
        return pd.Series(out, index=close.index)

    # Seed KAMA at the first valid point
    start_idx = min(er_period, len(values) - 1)
    out[: start_idx + 1] = values[: start_idx + 1]
    for i in range(start_idx + 1, len(values)):
        prev = out[i - 1]
        if np.isnan(prev):
            out[i] = values[i]
        else:
            out[i] = prev + sc_arr[i] * (values[i] - prev)
    return pd.Series(out, index=close.index)


def vegas_tunnel(
    close: pd.Series,
    ema_fast: int = 144,
    ema_slow: int = 169,
    filter_ema: int = 12,
) -> pd.DataFrame:
    """BitKing's Vegas Tunnel: EMA 144 / EMA 169 band + EMA 12 filter."""
    e_fast = ema(close, ema_fast)
    e_slow = ema(close, ema_slow)
    e_filter = ema(close, filter_ema)
    upper = pd.concat([e_fast, e_slow], axis=1).max(axis=1)
    lower = pd.concat([e_fast, e_slow], axis=1).min(axis=1)
    return pd.DataFrame(
        {
            "ema_fast": e_fast,
            "ema_slow": e_slow,
            "filter_ema": e_filter,
            "tunnel_upper": upper,
            "tunnel_lower": lower,
        }
    )


def relative_strength(
    asset_close: pd.Series,
    benchmark_close: pd.Series,
    lookback: int = 60,
) -> pd.Series:
    """Normalized relative strength score in [0, 1] comparing asset vs market benchmark."""
    aligned_bm = benchmark_close.reindex(asset_close.index).ffill()
    asset_ret = asset_close.pct_change(lookback)
    bm_ret = aligned_bm.pct_change(lookback)
    excess = (asset_ret - bm_ret).fillna(0.0)
    # Map excess return [-0.30, +0.30] smoothly into [0.0, 1.0]
    return pd.Series(np.clip(0.5 + excess / 0.60, 0.0, 1.0), index=asset_close.index)
