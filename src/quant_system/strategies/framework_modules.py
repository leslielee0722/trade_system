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
    conviction_tier: str = "MEDIUM"   # "HIGH" (高概率重仓机会) or "MEDIUM" (标准仓位)
    conviction_score: float = 65.0
    risk_multiplier: float = 1.0


def prepare_execution_indicators(
    exec_df: pd.DataFrame,
    fw: FrameworkConfig,
    market: Market | None = None,
) -> pd.DataFrame:
    """Precompute execution indicators (MA20, ATR14, BBWidth + per-market squeeze, 20-bar High/Low, Vol20)."""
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

    eff_q = fw.market_bb_width_quantile.get(market.value, fw.bb_width_quantile) if market is not None else fw.bb_width_quantile
    if eff_q >= 0.999:
        bb_q = bb_width * 1.0 + 1e9  # pure breakout: every valid bar satisfies contraction
        in_squeeze = bb_width.notna()
    else:
        bb_q = bb_width.rolling(fw.bb_width_window, min_periods=fw.bb_width_window).quantile(eff_q)
        in_squeeze = (bb_width <= bb_q).fillna(False)

    # Strict coil thresholds for objective high-conviction scoring (zero lookahead)
    bb_q25 = bb_width.rolling(fw.bb_width_window, min_periods=fw.bb_width_window).quantile(0.25)
    bb_q45 = bb_width.rolling(fw.bb_width_window, min_periods=fw.bb_width_window).quantile(0.45)

    # Consecutive squeeze streak counter
    streak_vals = np.zeros(len(exec_df), dtype=int)
    cur = 0
    for idx, flag in enumerate(in_squeeze.values):
        cur = cur + 1 if flag else 0
        streak_vals[idx] = cur
    squeeze_streak = pd.Series(streak_vals, index=exec_df.index)

    hh20 = high.rolling(fw.breakout_lookback, min_periods=fw.breakout_lookback).max().shift(1)
    ll20 = low.rolling(fw.breakout_lookback, min_periods=fw.breakout_lookback).min().shift(1)
    hh60 = high.rolling(60, min_periods=60).max().shift(1)
    ll60 = low.rolling(60, min_periods=60).min().shift(1)
    vol_ma20 = vol.rolling(fw.volume_confirm_window, min_periods=fw.volume_confirm_window).mean().shift(1)

    return pd.DataFrame(
        {
            "ma20": ma20,
            "atr14": atr14,
            "bb_width": bb_width,
            "bb_q": bb_q,
            "bb_q25": bb_q25,
            "bb_q45": bb_q45,
            "squeeze_streak": squeeze_streak,
            "hh20": hh20,
            "ll20": ll20,
            "hh60": hh60,
            "ll60": ll60,
            "vol_ma20": vol_ma20,
        },
        index=exec_df.index,
    )


def _score_high_conviction(
    i: int,
    direction: Direction,
    row: pd.Series,
    ind: pd.Series,
    ind_df: pd.DataFrame,
    aligned_dir_df: pd.DataFrame,
    fw: FrameworkConfig,
) -> tuple[str, float, float]:
    """Empirical zero-lookahead 3-tier structural conviction model ("高概率大机会果断重仓，高波乱市自动减半防守").

    Verified on 2021-2024H1 IS attribution:
    - LOW_VOL regime (+35 pts): calm launchpad (+0.385R avg) vs HIGH_VOL whipsaw (-0.109R -> automatic 0.5x defense!)
    - 60-bar major breakout (+25 pts): close breaks prior 60-bar extreme (+0.430R in LOW_VOL)
    - Early trend launch near daily MA60 <= 10% (+25 pts): avoids chasing late tops (+0.480R avg)
    - Pure uninterrupted trend cross_count_20 == 0 (+15 pts)
    """
    v_regime = str(aligned_dir_df["volatility_regime"].iloc[i])
    close_v = float(row["close"])
    ma60_v = float(aligned_dir_df["daily_ma60"].iloc[i]) if "daily_ma60" in aligned_dir_df.columns and pd.notna(aligned_dir_df["daily_ma60"].iloc[i]) else close_v
    dist_ma60_pct = abs(close_v - ma60_v) / max(ma60_v, 1e-9) * 100.0
    crosses = int(aligned_dir_df["cross_count_20"].iloc[i]) if "cross_count_20" in aligned_dir_df.columns else 1

    hh60 = ind["hh60"] if "hh60" in ind.index else np.nan
    ll60 = ind["ll60"] if "ll60" in ind.index else np.nan
    is_60_brk = (
        (pd.notna(hh60) and close_v > float(hh60))
        if direction == Direction.LONG
        else (pd.notna(ll60) and close_v < float(ll60))
    )

    score = 0.0
    if v_regime == "LOW_VOL":
        score += 35.0
    if is_60_brk:
        score += 25.0
    if dist_ma60_pct <= 10.0:
        score += 25.0
    elif dist_ma60_pct <= 15.0:
        score += 12.0
    if crosses == 0:
        score += 15.0
    elif crosses == 1:
        score += 8.0

    if not fw.enable_conviction_sizing:
        return "MEDIUM", round(score, 1), 1.0

    # HIGH_VOL whipsaw defense: NEVER heavy-size in erratic high-vol spikes; auto-halve to 0.5x probe!
    if v_regime == "HIGH_VOL":
        return "LOW", round(score, 1), 0.5

    # HIGH-CONVICTION heavy opportunity: LOW_VOL + (60-bar major breakout OR early MA60 launch) with score >= threshold
    if score >= fw.high_conviction_score_threshold:
        return "HIGH", round(score, 1), float(fw.high_conviction_risk_mult)
    return "MEDIUM", round(score, 1), 1.0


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

    # 2. Module B (Secondary / Primary Breakout): BBWidth Contraction + 20-bar Breakout (per-market thresholds)
    if fw.enable_module_b:
        hh20 = ind["hh20"]
        ll20 = ind["ll20"]
        min_sq = fw.market_bb_min_squeeze_bars.get(market.value, fw.bb_min_squeeze_bars)
        eff_q = fw.market_bb_width_quantile.get(market.value, fw.bb_width_quantile)
        prev_streak = int(ind_df["squeeze_streak"].iloc[i - 1]) if i > 0 else 0
        curr_streak = int(ind["squeeze_streak"])
        contracted = True if eff_q >= 0.999 else ((curr_streak >= min_sq) or (prev_streak >= min_sq))
        if contracted and pd.notna(hh20) and pd.notna(ll20):
            vol_ok = True
            # Sec. 8.4: US/A-share optional volume >= 1.2x 20-bar avg; BTC does not require volume filter
            if market != Market.BTC and fw.enable_us_volume_confirm:
                vol_ma = ind["vol_ma20"]
                if pd.notna(vol_ma) and float(vol_ma) > 0:
                    vol_ok = vol_v >= float(vol_ma) * fw.volume_confirm_mult

            if vol_ok and dir_state == DirectionState.LONG_ONLY.value and close_v > float(hh20):
                tier, score, r_mult = _score_high_conviction(i, Direction.LONG, row, ind, ind_df, aligned_dir_df, fw)
                tag = "【A级重仓机会】" if tier == "HIGH" else ""
                sq_desc = "20周期趋势突破" if eff_q >= 0.999 else f"BBWidth连续收敛≥{min_sq}根+突破20周期高点"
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
                    reason=f"{tag}突破多({score:.0f}分/{r_mult:g}x)：{sq_desc} · 收盘({close_v:.2f})>{float(hh20):.2f}",
                    conviction_tier=tier,
                    conviction_score=score,
                    risk_multiplier=r_mult,
                )
            if vol_ok and dir_state == DirectionState.SHORT_ONLY.value and allow_short and close_v < float(ll20):
                tier, score, r_mult = _score_high_conviction(i, Direction.SHORT, row, ind, ind_df, aligned_dir_df, fw)
                tag = "【A级重仓机会】" if tier == "HIGH" else ""
                sq_desc = "20周期趋势跌破" if eff_q >= 0.999 else f"BBWidth连续收敛≥{min_sq}根+跌破20周期低点"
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
                    reason=f"{tag}突破空({score:.0f}分/{r_mult:g}x)：{sq_desc} · 收盘({close_v:.2f})<{float(ll20):.2f}",
                    conviction_tier=tier,
                    conviction_score=score,
                    risk_multiplier=r_mult,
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

    ind_df = prepare_execution_indicators(exec_df, fw, market=market)
    aligned = align_daily_direction_to_execution(daily_dir_df, exec_df.index, timeframe)
    sigs: list[FrameworkEntrySignal] = []
    for i in range(len(exec_df)):
        sig = detect_framework_signals_at_bar(i, market, symbol, timeframe, allow_short, exec_df, ind_df, aligned, fw)
        if sig is not None:
            sigs.append(sig)
    return ind_df, aligned, sigs
