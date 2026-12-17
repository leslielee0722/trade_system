"""Causal (lookahead-free) structural & price-action pattern detectors.

Implements:
- Dow Theory structure (HH/HL vs LH/LL)
- Consolidation box & volatility squeeze (Livermore / Tony)
- Third-Buy / Third-Sell retest confirmation (Tony 钉钉群第三类买点)
- Fibonacci 0.382/0.618 overlapping prior dense trading cluster (Tony)
- Ascending / Descending triangle breakout (比特皇形态一)
- Bottoming 123 structure B>A & D>C (比特皇形态二)
- Slowing downtrend slope + shrinking volume exhaustion bottom (比特皇形态三)
- Parabolic climax acceleration detector (见顶加速检测)
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.indicators.core import atr, sma


def find_causal_pivots(
    high: np.ndarray,
    low: np.ndarray,
    window: int = 4,
) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """Return lists of (bar_index, price) for swing highs and swing lows confirmed strictly <= len-1.

    A pivot at index `p` is confirmed only when `p + window < len(high)` and `high[p]` is the strict
    local extremum across `[p - window, p + window]`.
    """
    n = len(high)
    swing_highs: list[tuple[int, float]] = []
    swing_lows: list[tuple[int, float]] = []
    if n < 2 * window + 1:
        return swing_highs, swing_lows

    for p in range(window, n - window):
        seg_h = high[p - window : p + window + 1]
        seg_l = low[p - window : p + window + 1]
        if high[p] >= np.max(seg_h) and np.sum(seg_h == high[p]) == 1:
            swing_highs.append((p, float(high[p])))
        if low[p] <= np.min(seg_l) and np.sum(seg_l == low[p]) == 1:
            swing_lows.append((p, float(low[p])))
    return swing_highs, swing_lows


def detect_dow_trend(df: pd.DataFrame, pivot_lookback: int = 5) -> pd.Series:
    """Causal Dow Theory trend series: 'UP' (HH+HL), 'DOWN' (LH+LL), or 'RANGE'."""
    n = len(df)
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    result = ["RANGE"] * n
    if n < 2 * pivot_lookback + 1:
        return pd.Series(result, index=df.index)

    confirmed_highs: list[float] = []
    confirmed_lows: list[float] = []
    w = pivot_lookback

    for t in range(2 * w, n):
        p = t - w  # candidate pivot confirmed at bar t
        seg_h = high[p - w : p + w + 1]
        seg_l = low[p - w : p + w + 1]
        if high[p] >= np.max(seg_h):
            confirmed_highs.append(float(high[p]))
        if low[p] <= np.min(seg_l):
            confirmed_lows.append(float(low[p]))

        if len(confirmed_highs) >= 2 and len(confirmed_lows) >= 2:
            hh = confirmed_highs[-1] > confirmed_highs[-2]
            hl = confirmed_lows[-1] > confirmed_lows[-2]
            lh = confirmed_highs[-1] < confirmed_highs[-2]
            ll = confirmed_lows[-1] < confirmed_lows[-2]
            if hh and hl:
                result[t] = "UP"
            elif lh and ll:
                result[t] = "DOWN"
            else:
                result[t] = "RANGE"
    return pd.Series(result, index=df.index)


def detect_consolidation_box(
    df: pd.DataFrame,
    window: int = 20,
    max_range_atr_ratio: float = 6.5,
) -> pd.DataFrame:
    """Detect prior N-bar consolidation box (shifted by 1 bar) and squeeze quality in [0, 1]."""
    atr_s = atr(df, 14)
    box_high = df["high"].rolling(window, min_periods=window).max().shift(1)
    box_low = df["low"].rolling(window, min_periods=window).min().shift(1)
    box_width = box_high - box_low
    range_atr_ratio = box_width / atr_s.shift(1).replace(0.0, np.nan)

    is_consolidated = (range_atr_ratio <= max_range_atr_ratio) & range_atr_ratio.notna()
    # Tighter box relative to ATR => higher coiled energy score in [0, 1]
    squeeze_quality = np.clip(1.0 - (range_atr_ratio / (max_range_atr_ratio * 1.25)), 0.0, 1.0).fillna(0.0)
    return pd.DataFrame(
        {
            "box_high": box_high,
            "box_low": box_low,
            "range_atr_ratio": range_atr_ratio,
            "is_consolidated": is_consolidated,
            "squeeze_quality": squeeze_quality,
        }
    )


def detect_third_buy_retest(
    df: pd.DataFrame,
    box_window: int = 20,
    lookback_breakout: int = 8,
    tolerance_atr: float = 0.35,
) -> pd.DataFrame:
    """Tony's Third-Buy / Third-Sell breakout retest confirmation.

    Long (Third-Buy):
      1) Within the past [2, lookback_breakout] bars, price broke out above prior box_high.
      2) Today (or yesterday) dipped close to that box_high without closing back inside the box.
      3) Today's close rebounds upward (close > open and close > box_high).
    Short (Third-Sell): symmetric mirror below box_low.
    """
    atr_s = atr(df, 14)
    box_high = df["high"].rolling(box_window, min_periods=box_window).max().shift(1)
    box_low = df["low"].rolling(box_window, min_periods=box_window).min().shift(1)

    n = len(df)
    long_sig = np.zeros(n, dtype=bool)
    short_sig = np.zeros(n, dtype=bool)
    ref_level = np.full(n, np.nan, dtype=float)

    close = df["close"].to_numpy(dtype=float)
    open_ = df["open"].to_numpy(dtype=float)
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    bh = box_high.to_numpy(dtype=float)
    bl = box_low.to_numpy(dtype=float)
    atr_arr = atr_s.to_numpy(dtype=float)

    for i in range(box_window + lookback_breakout, n):
        cur_atr = atr_arr[i]
        if np.isnan(cur_atr) or cur_atr <= 0:
            continue

        # Search recent breakout bar j in [i - lookback_breakout, i - 2]
        for j in range(i - 2, i - lookback_breakout - 1, -1):
            level_h = bh[j]
            if not np.isnan(level_h) and close[j] > level_h and close[j - 1] <= level_h:
                # Check none of bars (j+1..i) closed back deep inside box
                min_close_since = np.min(close[j + 1 : i + 1])
                retested = (low[i] <= level_h + tolerance_atr * cur_atr) or (
                    low[i - 1] <= level_h + tolerance_atr * cur_atr
                )
                held_above = min_close_since >= level_h - 0.15 * cur_atr
                if retested and held_above and close[i] > open_[i] and close[i] > level_h:
                    long_sig[i] = True
                    ref_level[i] = level_h
                    break

        for j in range(i - 2, i - lookback_breakout - 1, -1):
            level_l = bl[j]
            if not np.isnan(level_l) and close[j] < level_l and close[j - 1] >= level_l:
                max_close_since = np.max(close[j + 1 : i + 1])
                retested = (high[i] >= level_l - tolerance_atr * cur_atr) or (
                    high[i - 1] >= level_l - tolerance_atr * cur_atr
                )
                held_below = max_close_since <= level_l + 0.15 * cur_atr
                if retested and held_below and close[i] < open_[i] and close[i] < level_l:
                    short_sig[i] = True
                    ref_level[i] = level_l
                    break

    return pd.DataFrame(
        {"third_buy": long_sig, "third_sell": short_sig, "box_level": ref_level},
        index=df.index,
    )


def detect_triangle_breakout(
    df: pd.DataFrame,
    lookback: int = 35,
    pivot_window: int = 3,
    flat_tol_pct: float = 0.02,
) -> pd.DataFrame:
    """BitKing Pattern 1: Ascending (bullish) & Descending (bearish) triangle breakout."""
    n = len(df)
    bull = np.zeros(n, dtype=bool)
    bear = np.zeros(n, dtype=bool)
    stop_lvl = np.full(n, np.nan, dtype=float)

    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    close = df["close"].to_numpy(dtype=float)

    for i in range(lookback + 1, n):
        seg_h = high[i - lookback : i]
        seg_l = low[i - lookback : i]
        sh, sl = find_causal_pivots(seg_h, seg_l, window=pivot_window)
        if len(sh) < 2 or len(sl) < 2:
            continue

        h1, h2 = sh[-2][1], sh[-1][1]
        l1, l2 = sl[-2][1], sl[-1][1]
        top_flat = abs(h2 - h1) / max(h1, 1e-9) <= flat_tol_pct
        bot_flat = abs(l2 - l1) / max(l1, 1e-9) <= flat_tol_pct
        rising_lows = l2 > l1 * 1.005
        falling_highs = h2 < h1 * 0.995

        res = max(h1, h2)
        sup = min(l1, l2)
        if top_flat and rising_lows and close[i] > res and close[i - 1] <= res:
            bull[i] = True
            stop_lvl[i] = l2
        elif bot_flat and falling_highs and close[i] < sup and close[i - 1] >= sup:
            bear[i] = True
            stop_lvl[i] = h2

    return pd.DataFrame({"triangle_bull": bull, "triangle_bear": bear, "triangle_stop": stop_lvl}, index=df.index)


def detect_bottom_123(
    df: pd.DataFrame,
    lookback: int = 45,
    pivot_window: int = 3,
) -> pd.DataFrame:
    """BitKing Pattern 2: 123 bottom reversal (rebound B > A and higher low D > C) and mirror top."""
    n = len(df)
    bull = np.zeros(n, dtype=bool)
    bear = np.zeros(n, dtype=bool)
    stop_lvl = np.full(n, np.nan, dtype=float)

    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    close = df["close"].to_numpy(dtype=float)

    for i in range(lookback + 1, n):
        seg_h = high[i - lookback : i]
        seg_l = low[i - lookback : i]
        sh, sl = find_causal_pivots(seg_h, seg_l, window=pivot_window)
        if len(sh) < 2 or len(sl) < 2:
            continue

        # Bullish 123 bottom: prior decline into C, bounce A, higher low D > C, breakout B > A
        a_idx, a_val = sh[-2]
        b_idx, b_val = sh[-1]
        c_idx, c_val = sl[-2]
        d_idx, d_val = sl[-1]

        if b_val > a_val and d_val > c_val and c_idx < a_idx < d_idx:
            if close[i] > b_val and close[i - 1] <= b_val:
                bull[i] = True
                stop_lvl[i] = d_val

        # Bearish 123 top: lower high & break below prior swing low
        if b_val < a_val and d_val < c_val and a_idx < c_idx < b_idx:
            if close[i] < d_val and close[i - 1] >= d_val:
                bear[i] = True
                stop_lvl[i] = b_val

    return pd.DataFrame({"bottom_123_bull": bull, "top_123_bear": bear, "struct_stop": stop_lvl}, index=df.index)


def detect_exhaustion_bottom(
    df: pd.DataFrame,
    slow_window: int = 20,
    fast_window: int = 7,
) -> pd.DataFrame:
    """BitKing Pattern 3: Slowing downtrend slope + shrinking volume exhaustion, then uptick."""
    close = df["close"]
    vol = df["volume"]
    slope_slow = (close.shift(fast_window) - close.shift(slow_window)) / slow_window
    slope_fast = (close - close.shift(fast_window)) / fast_window

    # Prior strong decline, recent slope visibly flattened (less negative or slightly positive)
    prior_downtrend = slope_slow < 0
    slope_flattening = (slope_fast > slope_slow * 0.45) & (slope_fast > -close * 0.004)
    vol_shrinking = vol.rolling(fast_window).mean() < vol.rolling(slow_window).mean() * 0.80
    rebound_bar = (close > df["open"]) & (close > close.shift(1))

    bull_exhaustion = prior_downtrend & slope_flattening & vol_shrinking & rebound_bar
    stop_lvl = df["low"].rolling(fast_window).min()
    return pd.DataFrame({"exhaustion_bull": bull_exhaustion.fillna(False), "exhaustion_stop": stop_lvl}, index=df.index)


def detect_fib_cluster_zone(
    df: pd.DataFrame,
    impulse_lookback: int = 40,
    cluster_lookback: int = 80,
    fib_levels: tuple[float, ...] = (0.382, 0.618),
    tolerance_pct: float = 0.025,
) -> pd.DataFrame:
    """Tony's Fib 0.382/0.618 overlapping prior dense trading zone (high-volume price node)."""
    n = len(df)
    bull_zone = np.zeros(n, dtype=bool)
    bear_zone = np.zeros(n, dtype=bool)
    zone_stop = np.full(n, np.nan, dtype=float)

    close = df["close"].to_numpy(dtype=float)
    open_ = df["open"].to_numpy(dtype=float)
    high = df["high"].to_numpy(dtype=float)
    low = df["low"].to_numpy(dtype=float)
    vol = df["volume"].to_numpy(dtype=float)
    ma20 = sma(df["close"], 20).to_numpy(dtype=float)

    start_i = max(impulse_lookback, cluster_lookback) + 1
    for i in range(start_i, n):
        imp_h = np.max(high[i - impulse_lookback : i])
        imp_l = np.min(low[i - impulse_lookback : i])
        span = imp_h - imp_l
        if span <= 1e-9 or imp_h <= 0:
            continue

        # Build 12-bin volume/close density profile over prior consolidation window
        hist_c = close[i - cluster_lookback : i - 5]
        hist_v = np.maximum(vol[i - cluster_lookback : i - 5], 1.0)
        lo_p, hi_p = np.min(hist_c), np.max(hist_c)
        if hi_p <= lo_p:
            continue
        hist_weights, edges = np.histogram(hist_c, bins=12, range=(lo_p, hi_p), weights=hist_v)
        top_bins = np.argsort(hist_weights)[-3:]  # Top 3 dense trading zones
        cluster_centers = [(edges[b] + edges[b + 1]) / 2.0 for b in top_bins]

        # Check bullish pullback into Fib 0.382 / 0.618 overlapping dense cluster
        if close[i] > open_[i] and not np.isnan(ma20[i]) and close[i] >= ma20[i] * 0.97:
            for fib in fib_levels:
                fib_price = imp_h - fib * span
                near_fib = abs(low[i] - fib_price) / fib_price <= tolerance_pct
                overlaps_cluster = any(abs(c - fib_price) / fib_price <= tolerance_pct * 1.2 for c in cluster_centers)
                if near_fib and overlaps_cluster:
                    bull_zone[i] = True
                    zone_stop[i] = min(low[i], fib_price * (1.0 - tolerance_pct))
                    break

        # Check bearish rally into Fib 0.382 / 0.618 overlapping dense cluster
        if close[i] < open_[i] and not np.isnan(ma20[i]) and close[i] <= ma20[i] * 1.03:
            for fib in fib_levels:
                fib_price = imp_l + fib * span
                near_fib = abs(high[i] - fib_price) / fib_price <= tolerance_pct
                overlaps_cluster = any(abs(c - fib_price) / fib_price <= tolerance_pct * 1.2 for c in cluster_centers)
                if near_fib and overlaps_cluster:
                    bear_zone[i] = True
                    zone_stop[i] = max(high[i], fib_price * (1.0 + tolerance_pct))
                    break

    return pd.DataFrame(
        {"fib_cluster_bull": bull_zone, "fib_cluster_bear": bear_zone, "fib_stop": zone_stop},
        index=df.index,
    )


def detect_climax_acceleration(
    df: pd.DataFrame,
    deviation_ma20_pct: float = 0.22,
    roc_atr_mult: float = 4.5,
) -> pd.DataFrame:
    """Detect sudden parabolic acceleration after steady trend (见顶/见底加速信号)."""
    ma20 = sma(df["close"], 20)
    atr_s = atr(df, 14).replace(0.0, np.nan)

    dev_ma20 = (df["close"] - ma20) / ma20.replace(0.0, np.nan)
    roc_5_atr = (df["close"] - df["close"].shift(5)) / atr_s
    bar_range_atr = (df["high"] - df["low"]) / atr_s

    climax_up = (dev_ma20 >= deviation_ma20_pct) & (roc_5_atr >= roc_atr_mult) & (bar_range_atr >= 1.4)
    climax_down = (dev_ma20 <= -deviation_ma20_pct) & (roc_5_atr <= -roc_atr_mult) & (bar_range_atr >= 1.4)

    return pd.DataFrame(
        {
            "climax_up": climax_up.fillna(False),
            "climax_down": climax_down.fillna(False),
            "dev_ma20": dev_ma20.fillna(0.0),
            "roc_5_atr": roc_5_atr.fillna(0.0),
        },
        index=df.index,
    )
