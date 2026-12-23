"""Core Entry & Tony Pyramid Rolling Modules (YC_Trading v2.1).

1. Core Entry (`TREND_BREAKOUT`): Per-Market Trend Breakout under Pure Daily MA60 Filter
   - A-Share (1D): Strict BBWidth contraction (<= 120-bar 20th percentile for >= 5 bars) + 20-bar breakout + 1.2x volume
   - US Stock (1D): 20-bar breakout + 1.2x volume (long-only)
   - BTC (4H): 20-bar breakout (long & short, zero-lookahead previous completed daily MA60)
   - High-Conviction 3-Tier Sizing: LOW_VOL + 60-bar breakout / early MA60 launch -> 2.0x heavy; HIGH_VOL -> 0.5x defense

2. Master Tony Positive Pyramid Rolling (`TONY_PYRAMID_ADDON`):
   - Pure HH/HL price structure pullback relay OR 10-bar trend acceleration breakout
   - Strict 4:2:1 decreasing quantities (`1 : 0.50 : 0.25`) + synchronized full-position stop-loss lift
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

import numpy as np
import pandas as pd

from quant_system.core.config import FrameworkConfig
from quant_system.core.models import Direction, DirectionState, Market, Timeframe
from quant_system.indicators.core import atr, sma
from quant_system.strategies.tony_canonical import TonyCanonicalStrategy


@dataclass(frozen=True)
class FrameworkEntrySignal:
    timestamp: pd.Timestamp
    market: Market
    symbol: str
    timeframe: Timeframe
    module: str  # "TREND_BREAKOUT", "TONY_CANONICAL", or "TONY_PYRAMID_ADDON"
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
    conviction_tier: str = "MEDIUM"
    conviction_score: float = 65.0
    risk_multiplier: float = 1.0
    setup_type: str = "BREAKOUT"  # "BREAKOUT", "EMA21_PULLBACK", or "TONY_PYRAMID"
    stop_price: float = 0.0
    stop_distance: float = 0.0
    strategy_version: str = ""
    strength_score: float | None = None
    rs60_pct: float | None = None
    turnover_yi: float | None = None


def compute_a_share_strength(
    exec_df: pd.DataFrame,
    i: int,
    bench_ret60: float | None = 0.0,
) -> tuple[float, float, float]:
    """Single authoritative A-share S7 leadership strength score shared by backtest and live scanner.

    Formula (zero-lookahead at completed bar `i`):
      rs60 = (close[i] / close[i - 60] - 1) - bench_ret60[i]
      turn_yi = max(turnover[i] / 1e8, 0.1)
      strength_score = 3.0 * clip(rs60, -0.3, 1.5) + 0.5 * log10(turn_yi)
    Returns `(strength_score, rs60_pct, turnover_yi)`.
    """
    close_s = exec_df["close"].astype(float)
    close_i = float(close_s.iloc[i])
    if i >= 60 and float(close_s.iloc[i - 60]) > 0:
        stock_ret60 = close_i / float(close_s.iloc[i - 60]) - 1.0
    else:
        stock_ret60 = 0.0
    b_ret = 0.0 if (bench_ret60 is None or pd.isna(bench_ret60)) else float(bench_ret60)
    rs60 = stock_ret60 - b_ret

    if "turnover" in exec_df.columns and pd.notna(exec_df["turnover"].iloc[i]) and float(exec_df["turnover"].iloc[i]) > 0:
        turn_raw = float(exec_df["turnover"].iloc[i])
    else:
        vol_i = float(exec_df["volume"].iloc[i]) if "volume" in exec_df.columns and pd.notna(exec_df["volume"].iloc[i]) else 0.0
        turn_raw = close_i * vol_i
    turn_yi = max(turn_raw / 1e8, 0.1)
    score = 3.0 * float(np.clip(rs60, -0.3, 1.5)) + 0.5 * math.log10(turn_yi)
    return round(score, 6), round(rs60 * 100.0, 2), round(turn_raw / 1e8, 2)


def compute_signal_stop(
    *,
    direction: Direction,
    entry_price: float,
    signal_bar_low: float,
    signal_bar_high: float,
    signal_atr: float,
    fw: FrameworkConfig,
    module: str = "TREND_BREAKOUT",
    is_addon: bool = False,
) -> tuple[float, float] | None:
    """Single authoritative stop-loss calculation shared by backtest, scanner, chart, and auto-trader (P0-2).

    Returns `(stop_price, stop_distance)` or `None` if stop is invalid / violates max_stop_atr.
    """
    if entry_price <= 0 or signal_atr <= 0:
        return None
    use_struct = (fw.tony_canonical_mode and module == "TONY_CANONICAL") or (fw.use_structural_stop and not is_addon)
    if use_struct:
        stop_px = TonyCanonicalStrategy.initial_stop(
            direction,
            signal_bar_low,
            signal_bar_high,
            signal_atr,
            buffer_atr=fw.tony_stop_buffer_atr,
        )
        if not TonyCanonicalStrategy.validate_stop_distance(entry_price, stop_px, signal_atr, max_stop_atr=fw.tony_max_stop_atr):
            return None
        if (direction == Direction.LONG and stop_px >= entry_price) or (
            direction == Direction.SHORT and stop_px <= entry_price
        ):
            return None
        return stop_px, abs(entry_price - stop_px)

    stop_dist = fw.initial_stop_atr_mult * signal_atr
    stop_px = entry_price - stop_dist if direction == Direction.LONG else entry_price + stop_dist
    if stop_px <= 0 or stop_dist <= 0:
        return None
    return stop_px, stop_dist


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
    tony_ind = TonyCanonicalStrategy.prepare_indicators(exec_df, fw)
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

    eff_brk = fw.breakout_lookback_for(market) if market is not None else fw.breakout_lookback
    hh20 = high.rolling(eff_brk, min_periods=eff_brk).max().shift(1)
    ll20 = low.rolling(eff_brk, min_periods=eff_brk).min().shift(1)
    hh60 = high.rolling(60, min_periods=60).max().shift(1)
    ll60 = low.rolling(60, min_periods=60).min().shift(1)
    vol_ma20 = vol.rolling(fw.volume_confirm_window, min_periods=fw.volume_confirm_window).mean().shift(1)

    return pd.DataFrame(
        {
            "ma20": ma20,
            "tony_trend_ma": tony_ind["tony_trend_ma"],
            "ema21": tony_ind["ema21"],
            "tony_prior_high": tony_ind["tony_prior_high"],
            "tony_prior_low": tony_ind["tony_prior_low"],
            "tony_ma_crosses_10": tony_ind["tony_ma_crosses_10"],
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
    market: Market | None = None,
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

    # HIGH_VOL whipsaw defense: NEVER heavy-size in erratic high-vol spikes; per-market high-vol multiplier (default 0.5x)
    if v_regime == "HIGH_VOL":
        hv_mult = fw.high_vol_risk_mult_for(market) if market is not None else 0.5
        return ("LOW" if hv_mult < 1.0 else "MEDIUM"), round(score, 1), hv_mult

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
    """Evaluate core Per-Market Trend Breakout entry on execution bar `i` close."""
    row = exec_df.iloc[i]
    ind = ind_df.iloc[i]
    ma20 = ind["ma20"]
    atr_val = ind["atr14"]
    if pd.isna(ma20) or pd.isna(atr_val) or float(atr_val) <= 0:
        return None

    ts = exec_df.index[i]
    open_v = float(row["open"])
    low_v = float(row["low"])
    high_v = float(row["high"])
    close_v = float(row["close"])
    vol_v = float(row["volume"])
    ma20_v = float(ma20)
    atr_v = float(atr_val)
    bbw_v = float(ind["bb_width"]) if pd.notna(ind["bb_width"]) else None
    m_regime = str(aligned_dir_df["market_regime"].iloc[i])
    v_regime = str(aligned_dir_df["volatility_regime"].iloc[i])

    # Independent Tony Canonical Strategy delegation
    if fw.tony_canonical_mode:
        t_sig = TonyCanonicalStrategy.detect_entry_at_bar(
            i=i,
            market=market,
            symbol=symbol,
            timeframe=timeframe,
            allow_short=allow_short,
            exec_df=exec_df,
            ind_df=ind_df,
            fw=fw,
        )
        if t_sig is None:
            return None
        return FrameworkEntrySignal(
            timestamp=t_sig.timestamp,
            market=t_sig.market,
            symbol=t_sig.symbol,
            timeframe=t_sig.timeframe,
            module="TONY_CANONICAL",
            direction=t_sig.direction,
            signal_close=t_sig.signal_close,
            signal_bar_low=t_sig.signal_bar_low,
            signal_bar_high=t_sig.signal_bar_high,
            signal_atr=t_sig.signal_atr,
            ma20=t_sig.trend_ma,
            bb_width=bbw_v,
            trend_state=t_sig.trend_state,
            market_regime=m_regime,
            volatility_regime=v_regime,
            reason=t_sig.reason,
            conviction_tier="MEDIUM",
            conviction_score=65.0,
            risk_multiplier=1.0,
            setup_type=t_sig.setup_type,
            stop_price=t_sig.stop_price,
            stop_distance=abs(t_sig.signal_close - t_sig.stop_price),
            strategy_version=fw.rule_version,
        )

    dir_state = str(aligned_dir_df["direction_state"].iloc[i])
    if dir_state == DirectionState.NO_TRADE.value:
        return None
    if dir_state == DirectionState.SHORT_ONLY.value and not allow_short:
        return None

    # Core Entry: Per-Market Trend Breakout (A-share strict BBWidth squeeze; US Tech & BTC 20-bar breakout)
    hh20 = ind["hh20"]
    ll20 = ind["ll20"]
    min_sq = fw.market_bb_min_squeeze_bars.get(market.value, fw.bb_min_squeeze_bars)
    eff_q = fw.market_bb_width_quantile.get(market.value, fw.bb_width_quantile)
    prev_streak = int(ind_df["squeeze_streak"].iloc[i - 1]) if i > 0 else 0
    curr_streak = int(ind["squeeze_streak"])
    contracted = True if eff_q >= 0.999 else ((curr_streak >= min_sq) or (prev_streak >= min_sq))
    if contracted and pd.notna(hh20) and pd.notna(ll20):
        vol_ok = True
        if market not in {Market.BTC, Market.COMMODITY} and fw.enable_us_volume_confirm:
            vol_ma = ind["vol_ma20"]
            if pd.notna(vol_ma) and float(vol_ma) > 0:
                vol_ok = vol_v >= float(vol_ma) * fw.volume_confirm_mult

        if vol_ok and dir_state == DirectionState.LONG_ONLY.value and close_v > float(hh20):
            stop_res = compute_signal_stop(
                direction=Direction.LONG,
                entry_price=close_v,
                signal_bar_low=low_v,
                signal_bar_high=high_v,
                signal_atr=atr_v,
                fw=fw,
                module="TREND_BREAKOUT",
            )
            if stop_res is None:
                return None
            stop_px, stop_dist = stop_res
            tier, score, r_mult = _score_high_conviction(i, Direction.LONG, row, ind, ind_df, aligned_dir_df, fw, market=market)
            tag = "【A级重仓机会】" if tier == "HIGH" else ""
            sq_desc = "20周期趋势突破" if eff_q >= 0.999 else f"BBWidth连续收敛≥{min_sq}根+突破20周期高点"
            return FrameworkEntrySignal(
                timestamp=ts,
                market=market,
                symbol=symbol,
                timeframe=timeframe,
                module="TREND_BREAKOUT",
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
                setup_type="BREAKOUT",
                stop_price=stop_px,
                stop_distance=stop_dist,
                strategy_version=fw.rule_version,
            )
        if vol_ok and dir_state == DirectionState.SHORT_ONLY.value and allow_short and close_v < float(ll20):
            stop_res = compute_signal_stop(
                direction=Direction.SHORT,
                entry_price=close_v,
                signal_bar_low=low_v,
                signal_bar_high=high_v,
                signal_atr=atr_v,
                fw=fw,
                module="TREND_BREAKOUT",
            )
            if stop_res is None:
                return None
            stop_px, stop_dist = stop_res
            tier, score, r_mult = _score_high_conviction(i, Direction.SHORT, row, ind, ind_df, aligned_dir_df, fw, market=market)
            tag = "【A级重仓机会】" if tier == "HIGH" else ""
            sq_desc = "20周期趋势跌破" if eff_q >= 0.999 else f"BBWidth连续收敛≥{min_sq}根+跌破20周期低点"
            return FrameworkEntrySignal(
                timestamp=ts,
                market=market,
                symbol=symbol,
                timeframe=timeframe,
                module="TREND_BREAKOUT",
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
                setup_type="BREAKOUT",
                stop_price=stop_px,
                stop_distance=stop_dist,
                strategy_version=fw.rule_version,
            )

    # Optional EMA21 pullback supplementary entry under Daily MA60 direction (for fusion ablation)
    if fw.enable_ema21_pullback_addon_entry:
        ema21 = ind.get("ema21")
        if pd.notna(ema21):
            ema21_v = float(ema21)
            if dir_state == DirectionState.LONG_ONLY.value and TonyCanonicalStrategy.detect_pullback(
                Direction.LONG, open_v, high_v, low_v, close_v, ema21_v
            ):
                stop_res = compute_signal_stop(
                    direction=Direction.LONG, entry_price=close_v, signal_bar_low=low_v, signal_bar_high=high_v, signal_atr=atr_v, fw=fw
                )
                if stop_res is None:
                    return None
                stop_px, stop_dist = stop_res
                tier, score, r_mult = _score_high_conviction(i, Direction.LONG, row, ind, ind_df, aligned_dir_df, fw, market=market)
                return FrameworkEntrySignal(
                    timestamp=ts,
                    market=market,
                    symbol=symbol,
                    timeframe=timeframe,
                    module="TREND_BREAKOUT",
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
                    reason=f"MA60顺势+EMA21回调多({score:.0f}分/{r_mult:g}x)：最低({low_v:.2f})回踩EMA21({ema21_v:.2f})收阳",
                    conviction_tier=tier,
                    conviction_score=score,
                    risk_multiplier=r_mult,
                    setup_type="EMA21_PULLBACK",
                    stop_price=stop_px,
                    stop_distance=stop_dist,
                    strategy_version=fw.rule_version,
                )
            if dir_state == DirectionState.SHORT_ONLY.value and allow_short and TonyCanonicalStrategy.detect_pullback(
                Direction.SHORT, open_v, high_v, low_v, close_v, ema21_v
            ):
                stop_res = compute_signal_stop(
                    direction=Direction.SHORT, entry_price=close_v, signal_bar_low=low_v, signal_bar_high=high_v, signal_atr=atr_v, fw=fw
                )
                if stop_res is None:
                    return None
                stop_px, stop_dist = stop_res
                tier, score, r_mult = _score_high_conviction(i, Direction.SHORT, row, ind, ind_df, aligned_dir_df, fw, market=market)
                return FrameworkEntrySignal(
                    timestamp=ts,
                    market=market,
                    symbol=symbol,
                    timeframe=timeframe,
                    module="TREND_BREAKOUT",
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
                    reason=f"MA60顺势+EMA21反抽空({score:.0f}分/{r_mult:g}x)：最高({high_v:.2f})反抽EMA21({ema21_v:.2f})收阴",
                    conviction_tier=tier,
                    conviction_score=score,
                    risk_multiplier=r_mult,
                    setup_type="EMA21_PULLBACK",
                    stop_price=stop_px,
                    stop_distance=stop_dist,
                    strategy_version=fw.rule_version,
                )

    return None


def detect_tony_pyramid_signal(
    i: int,
    market: Market,
    symbol: str,
    timeframe: Timeframe,
    direction: Direction,
    add_index: int,
    prev_entry_price: float,
    peak_since_prev: float,
    exec_df: pd.DataFrame,
    ind_df: pd.DataFrame,
    aligned_dir_df: pd.DataFrame,
    fw: FrameworkConfig,
) -> FrameworkEntrySignal | None:
    """Unified wrapper delegating directly to TonyCanonicalStrategy.detect_pyramid_entry (P1-2/P1-3)."""
    p_sig = TonyCanonicalStrategy.detect_pyramid_entry(
        i=i,
        market=market,
        symbol=symbol,
        timeframe=timeframe,
        direction=direction,
        add_index=add_index,
        prev_entry_price=prev_entry_price,
        peak_since_prev=peak_since_prev,
        exec_df=exec_df,
        ind_df=ind_df,
        aligned_dir_df=aligned_dir_df,
        fw=fw,
    )
    if p_sig is None or not (p_sig.trend_confirmed and p_sig.structure_confirmed):
        return None

    ind = ind_df.iloc[i]
    ma_ref = float(ind["tony_trend_ma"]) if fw.tony_canonical_mode and pd.notna(ind.get("tony_trend_ma")) else float(ind["ma20"])
    bbw_v = float(ind["bb_width"]) if pd.notna(ind.get("bb_width")) else None
    return FrameworkEntrySignal(
        timestamp=p_sig.timestamp,
        market=p_sig.market,
        symbol=p_sig.symbol,
        timeframe=p_sig.timeframe,
        module="TONY_PYRAMID_ADDON",
        direction=p_sig.direction,
        signal_close=p_sig.signal_close,
        signal_bar_low=p_sig.signal_bar_low,
        signal_bar_high=p_sig.signal_bar_high,
        signal_atr=p_sig.signal_atr,
        ma20=ma_ref,
        bb_width=bbw_v,
        trend_state=DirectionState.LONG_ONLY.value if p_sig.direction == Direction.LONG else DirectionState.SHORT_ONLY.value,
        market_regime=str(aligned_dir_df["market_regime"].iloc[i]),
        volatility_regime=str(aligned_dir_df["volatility_regime"].iloc[i]),
        reason=p_sig.reason,
        conviction_tier="HIGH",
        conviction_score=80.0,
        risk_multiplier=1.0,
        setup_type="TONY_PYRAMID",
        stop_price=p_sig.stop_price,
        stop_distance=abs(p_sig.signal_close - p_sig.stop_price),
        strategy_version=fw.rule_version,
    )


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
