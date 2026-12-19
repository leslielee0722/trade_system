"""Independent Canonical Tony Strategy Module (`TONY_CANONICAL`).

Extracts Tony's core trading rules into a standalone, auditable, zero-lookahead module:
1. Trend state on execution-timeframe MA20 (`TREND_LONG`, `TREND_SHORT`, `NO_TRADE` with chop guard).
2. Two independently tagged entry setups:
   - `BREAKOUT`: close breaks prior N-bar high/low aligned with trend.
   - `EMA21_PULLBACK`: wick touches/pierces EMA21 and closes back on trend side with directional body.
3. Structural stop-loss: signal bar low/high +/- `stop_buffer_atr * ATR`, rejected if distance > `max_stop_atr * ATR`.
4. Strict 4:2:1 positive pyramiding (`1 : 0.50 : 0.25`) gated by multi-condition `can_add_on`.
5. Synchronized full-position stop-loss lift (Add#1 breakeven + fee/slippage buffer; Add#2 +0.30R profit lock).
6. Trend-following exit on `tony_trend_ma` close break (consistent with entry trend MA).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from quant_system.core.config import FrameworkConfig
from quant_system.core.models import Direction, DirectionState, Market, Timeframe


@dataclass(frozen=True)
class TrialSize:
    quantity: float
    notional: float
    margin: float
    worst_case_loss: float


@dataclass(frozen=True)
class TonySignal:
    timestamp: pd.Timestamp
    market: Market
    symbol: str
    timeframe: Timeframe
    direction: Direction
    setup_type: str  # "BREAKOUT" or "EMA21_PULLBACK"
    signal_close: float
    signal_bar_low: float
    signal_bar_high: float
    signal_atr: float
    trend_ma: float
    ema21: float
    stop_price: float
    trend_state: str
    reason: str


@dataclass(frozen=True)
class TonyPyramidSignal:
    """Explicit structured pyramid add-on confirmation (P1-2 / P1-3)."""

    timestamp: pd.Timestamp
    market: Market
    symbol: str
    timeframe: Timeframe
    direction: Direction
    add_index: int
    signal_close: float
    signal_bar_low: float
    signal_bar_high: float
    signal_atr: float
    stop_price: float
    trend_confirmed: bool
    structure_confirmed: bool
    pullback_confirmed: bool
    acceleration_confirmed: bool
    trigger_mode: str
    reason: str


def size_trial_position(
    equity: float,
    entry_price: float,
    stop_price: float,
    *,
    max_loss_pct: float = 0.05,
    margin_pct: float = 0.10,
    leverage: float = 10.0,
    contract_multiplier: float = 1.0,
    commission_rate: float = 0.0,
    slippage_bps: float = 0.0,
) -> TrialSize:
    """Size initial probe under both loss-cap (with fee/slippage) and margin-cap constraints."""
    if equity <= 0 or entry_price <= 0 or stop_price <= 0 or entry_price == stop_price:
        return TrialSize(0.0, 0.0, 0.0, 0.0)
    stop_distance = abs(entry_price - stop_price)
    slip_rate = max(slippage_bps, 0.0) / 10000.0
    unit_friction = entry_price * (2.0 * max(commission_rate, 0.0) + 2.0 * slip_rate)
    unit_risk = (stop_distance + unit_friction) * max(contract_multiplier, 1e-9)
    risk_qty = equity * max(max_loss_pct, 0.0) / max(unit_risk, 1e-12)
    margin_qty = equity * max(margin_pct, 0.0) * max(leverage, 1.0) / max(entry_price * contract_multiplier, 1e-12)
    quantity = max(0.0, min(risk_qty, margin_qty))
    notional = quantity * entry_price * contract_multiplier
    return TrialSize(
        quantity=quantity,
        notional=notional,
        margin=notional / max(leverage, 1.0),
        worst_case_loss=quantity * unit_risk,
    )


def can_add_on(
    *,
    entry_price: float | None = None,
    mark_price: float | None = None,
    direction: str | None = None,
    current_r: float | None = None,
    min_required_r: float = 1.0,
    stop_is_breakeven: bool = True,
    direction_is_valid: bool = True,
    structure_confirmed: bool = True,
    portfolio_risk_available: bool = True,
    volatility_allowed: bool = True,
) -> bool:
    """Multi-condition positive-pyramiding gate (never allows floating-loss averaging down)."""
    if entry_price is not None and mark_price is not None and direction is not None:
        d = direction.upper()
        if d == "LONG":
            if mark_price <= entry_price:
                return False
        elif d == "SHORT":
            if mark_price >= entry_price:
                return False
        else:
            raise ValueError(f"Unsupported direction: {direction}")

    if current_r is not None and current_r < min_required_r:
        return False

    return bool(
        stop_is_breakeven
        and direction_is_valid
        and structure_confirmed
        and portfolio_risk_available
        and volatility_allowed
    )


def pyramid_quantity(initial_quantity: float, add_index: int, ratios: tuple[float, ...] = (0.50, 0.25)) -> float:
    """Return strict 4:2:1 decreasing add-on quantity cap (`add_index=0 -> 0.50`, `add_index=1 -> 0.25`)."""
    if initial_quantity <= 0 or add_index < 0:
        return 0.0
    if add_index >= len(ratios):
        return 0.0
    return initial_quantity * max(0.0, ratios[add_index])


class TonyCanonicalStrategy:
    """Standalone, zero-lookahead implementation of Tony Canonical trading rules."""

    @staticmethod
    def prepare_indicators(exec_df: pd.DataFrame, fw: FrameworkConfig) -> pd.DataFrame:
        """Compute Tony indicators with strict full warmup periods (P1-1: zero early-bar artifacts)."""
        close = exec_df["close"].astype(float)
        high = exec_df["high"].astype(float)
        low = exec_df["low"].astype(float)

        ma_p = max(2, int(fw.tony_trend_ma_period))
        ema_p = max(2, int(fw.tony_support_ema_period))
        lb = max(2, int(fw.tony_breakout_lookback))

        # Strict full warmup: MA20 needs 20 bars, EMA21 needs 21 bars, breakout needs lb+1 bars
        trend_ma = close.rolling(ma_p, min_periods=ma_p).mean()
        ema21 = close.ewm(span=ema_p, adjust=False, min_periods=ema_p).mean()
        if len(ema21) > 0:
            ema21.iloc[: min(ema_p - 1, len(ema21))] = np.nan
        prior_high = high.rolling(lb, min_periods=lb).max().shift(1)
        prior_low = low.rolling(lb, min_periods=lb).min().shift(1)

        # Count recent MA20 crosses over last 10 bars to detect MA-hugging chop -> NO_TRADE
        sign = np.where(trend_ma.isna(), 0, np.where(close > trend_ma, 1, np.where(close < trend_ma, -1, 0)))
        sign_s = pd.Series(sign, index=exec_df.index)
        crosses = (sign_s != sign_s.shift(1)) & (sign_s != 0) & (sign_s.shift(1).fillna(0) != 0)
        cross_cnt_10 = crosses.rolling(10, min_periods=1).sum().astype(int)

        return pd.DataFrame(
            {
                "tony_trend_ma": trend_ma,
                "ema21": ema21,
                "tony_prior_high": prior_high,
                "tony_prior_low": prior_low,
                "tony_ma_crosses_10": cross_cnt_10,
            },
            index=exec_df.index,
        )

    @staticmethod
    def trend_state(
        close_v: float,
        trend_ma_v: float,
        atr_v: float = 0.0,
        ma_crosses_10: int = 0,
        max_crosses_10: int = 4,
        deadzone_atr: float = 0.0,
    ) -> str:
        """3-state execution trend filter: TREND_LONG / TREND_SHORT / NO_TRADE."""
        if np.isnan(trend_ma_v) or close_v == trend_ma_v:
            return "NO_TRADE"
        if max_crosses_10 > 0 and ma_crosses_10 >= max_crosses_10:
            return "NO_TRADE"
        if deadzone_atr > 0 and atr_v > 0 and abs(close_v - trend_ma_v) <= deadzone_atr * atr_v:
            return "NO_TRADE"
        return "TREND_LONG" if close_v > trend_ma_v else "TREND_SHORT"

    @staticmethod
    def initial_stop(
        direction: Direction,
        signal_bar_low: float,
        signal_bar_high: float,
        atr_v: float,
        buffer_atr: float = 0.10,
    ) -> float:
        """Key structural level (signal bar extreme) plus small ATR noise buffer."""
        buf = max(0.0, buffer_atr) * max(atr_v, 0.0)
        if direction == Direction.LONG:
            return max(1e-9, signal_bar_low - buf)
        return signal_bar_high + buf

    @staticmethod
    def validate_stop_distance(entry_price: float, stop_price: float, atr_v: float, max_stop_atr: float = 3.0) -> bool:
        """Reject trade if structural stop is too far (> max_stop_atr * ATR) or invalid."""
        dist = abs(entry_price - stop_price)
        if dist <= 0 or stop_price <= 0:
            return False
        if max_stop_atr > 0 and atr_v > 0 and dist > max_stop_atr * atr_v:
            return False
        return True

    @staticmethod
    def detect_breakout(
        direction: Direction,
        close_v: float,
        prior_high: float,
        prior_low: float,
    ) -> bool:
        if direction == Direction.LONG:
            return bool(pd.notna(prior_high) and close_v > float(prior_high))
        return bool(pd.notna(prior_low) and close_v < float(prior_low))

    @staticmethod
    def detect_pullback(
        direction: Direction,
        open_v: float,
        high_v: float,
        low_v: float,
        close_v: float,
        ema21_v: float,
    ) -> bool:
        if pd.isna(ema21_v):
            return False
        if direction == Direction.LONG:
            return bool(low_v <= ema21_v and close_v > ema21_v and close_v > open_v)
        return bool(high_v >= ema21_v and close_v < ema21_v and close_v < open_v)

    @staticmethod
    def exit_signal(direction: Direction, close_v: float, trend_ma_v: float) -> bool:
        """Trend-following close exit using consistent `tony_trend_ma`."""
        if pd.isna(trend_ma_v):
            return False
        if direction == Direction.LONG:
            return close_v < float(trend_ma_v)
        return close_v > float(trend_ma_v)

    @classmethod
    def detect_entry_at_bar(
        cls,
        i: int,
        market: Market,
        symbol: str,
        timeframe: Timeframe,
        allow_short: bool,
        exec_df: pd.DataFrame,
        ind_df: pd.DataFrame,
        fw: FrameworkConfig,
    ) -> TonySignal | None:
        row = exec_df.iloc[i]
        ind = ind_df.iloc[i]
        atr_val = ind.get("atr14")
        trend_ma = ind.get("tony_trend_ma")
        ema21 = ind.get("ema21")
        if pd.isna(atr_val) or float(atr_val) <= 0 or pd.isna(trend_ma) or pd.isna(ema21):
            return None

        open_v = float(row["open"])
        high_v = float(row["high"])
        low_v = float(row["low"])
        close_v = float(row["close"])
        atr_v = float(atr_val)
        trend_ma_v = float(trend_ma)
        ema21_v = float(ema21)
        crosses_10 = int(ind.get("tony_ma_crosses_10", 0))

        t_state = cls.trend_state(
            close_v=close_v,
            trend_ma_v=trend_ma_v,
            atr_v=atr_v,
            ma_crosses_10=crosses_10,
            max_crosses_10=fw.tony_ma_max_crosses_10,
            deadzone_atr=fw.tony_ma_deadzone_atr,
        )
        if t_state == "NO_TRADE":
            return None

        direction = Direction.LONG if t_state == "TREND_LONG" else Direction.SHORT
        if direction == Direction.SHORT and not allow_short:
            return None

        modes = {m.upper() for m in fw.tony_entry_modes}
        is_breakout = "BREAKOUT" in modes and cls.detect_breakout(
            direction, close_v, ind.get("tony_prior_high", np.nan), ind.get("tony_prior_low", np.nan)
        )
        is_pullback = "EMA21_PULLBACK" in modes and cls.detect_pullback(
            direction, open_v, high_v, low_v, close_v, ema21_v
        )

        if not (is_breakout or is_pullback):
            return None

        setup_type = "BREAKOUT" if is_breakout else "EMA21_PULLBACK"
        stop_px = cls.initial_stop(direction, low_v, high_v, atr_v, buffer_atr=fw.tony_stop_buffer_atr)
        if not cls.validate_stop_distance(close_v, stop_px, atr_v, max_stop_atr=fw.tony_max_stop_atr):
            return None

        trigger = f"突破{fw.tony_breakout_lookback}周期极值" if setup_type == "BREAKOUT" else f"EMA{fw.tony_support_ema_period}回调确认"
        dir_state = DirectionState.LONG_ONLY.value if direction == Direction.LONG else DirectionState.SHORT_ONLY.value
        return TonySignal(
            timestamp=exec_df.index[i],
            market=market,
            symbol=symbol,
            timeframe=timeframe,
            direction=direction,
            setup_type=setup_type,
            signal_close=close_v,
            signal_bar_low=low_v,
            signal_bar_high=high_v,
            signal_atr=atr_v,
            trend_ma=trend_ma_v,
            ema21=ema21_v,
            stop_price=stop_px,
            trend_state=dir_state,
            reason=f"Tony原典[{setup_type}]：{trigger}，顺势{'做多' if direction == Direction.LONG else '做空'}",
        )

    @classmethod
    def detect_pyramid_entry(
        cls,
        *,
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
    ) -> TonyPyramidSignal | None:
        """Unified backtest + live Tony pyramid add-on detector (P1-2 & P1-3).

        Explicitly checks and returns:
        - trend_confirmed: active direction filter matches position direction
        - structure_confirmed: new HH/LL extension >= 0.8 ATR beyond prev entry & close profitable >= 0.5 ATR
        - pullback_confirmed: HL/LH pullback near MA20/EMA21 holding above prev entry + directional resumption
        - acceleration_confirmed: 10-bar trend acceleration breakout on trend side of MA20
        """
        if i < 12:
            return None

        row = exec_df.iloc[i]
        prev_row = exec_df.iloc[i - 1]
        ind = ind_df.iloc[i]
        atr_val = ind.get("atr14")
        ma_ref = ind.get("tony_trend_ma") if fw.tony_canonical_mode else ind.get("ma20")
        if pd.isna(ma_ref) or pd.isna(atr_val) or float(atr_val) <= 0:
            return None

        open_v = float(row["open"])
        high_v = float(row["high"])
        low_v = float(row["low"])
        close_v = float(row["close"])
        prev_high = float(prev_row["high"])
        prev_low = float(prev_row["low"])
        ma_v = float(ma_ref)
        atr_v = float(atr_val)
        v_regime = str(aligned_dir_df["volatility_regime"].iloc[i])

        if v_regime == "HIGH_VOL":
            return None

        if fw.tony_canonical_mode:
            t_state = cls.trend_state(
                close_v=close_v,
                trend_ma_v=ma_v,
                atr_v=atr_v,
                ma_crosses_10=int(ind.get("tony_ma_crosses_10", 0)),
                max_crosses_10=fw.tony_ma_max_crosses_10,
                deadzone_atr=fw.tony_ma_deadzone_atr,
            )
            trend_ok = (t_state == "TREND_LONG" and direction == Direction.LONG) or (
                t_state == "TREND_SHORT" and direction == Direction.SHORT
            )
        else:
            dir_state = str(aligned_dir_df["direction_state"].iloc[i])
            expected = DirectionState.LONG_ONLY.value if direction == Direction.LONG else DirectionState.SHORT_ONLY.value
            trend_ok = dir_state == expected

        if not trend_ok:
            return None

        recent_slice = exec_df.iloc[max(0, i - 10) : i]
        hh10 = float(recent_slice["high"].max())
        ll10 = float(recent_slice["low"].min())
        recent_5 = exec_df.iloc[max(0, i - 5) : i + 1]

        pullback_ok = False
        accel_ok = False
        trigger_mode = ""

        if direction == Direction.LONG:
            structure_ok = (close_v > prev_entry_price + 0.5 * atr_v) and (peak_since_prev >= prev_entry_price + 0.8 * atr_v)
            if not structure_ok:
                return None
            if fw.pyramid_allow_pullback_relay:
                pullback_low = float(recent_5["low"].min())
                had_pullback = (peak_since_prev - pullback_low) >= 0.5 * atr_v or pullback_low <= ma_v * 1.01
                higher_low_intact = pullback_low > prev_entry_price - 0.25 * atr_v
                resumed = close_v > open_v and close_v > ma_v and close_v > prev_high
                if had_pullback and higher_low_intact and resumed:
                    pullback_ok = True
                    trigger_mode = f"HL顺势回调企稳接力(HL={pullback_low:.2f})"
            if close_v > hh10 and close_v > open_v and close_v > ma_v:
                accel_ok = True
                if not trigger_mode:
                    trigger_mode = f"趋势加速突破10周期高点({hh10:.2f})"
            stop_px = close_v - fw.initial_stop_atr_mult * atr_v
        else:
            structure_ok = (close_v < prev_entry_price - 0.5 * atr_v) and (peak_since_prev <= prev_entry_price - 0.8 * atr_v)
            if not structure_ok:
                return None
            if fw.pyramid_allow_pullback_relay:
                pullback_high = float(recent_5["high"].max())
                had_pullback = (pullback_high - peak_since_prev) >= 0.5 * atr_v or pullback_high >= ma_v * 0.99
                lower_high_intact = pullback_high < prev_entry_price + 0.25 * atr_v
                resumed = close_v < open_v and close_v < ma_v and close_v < prev_low
                if had_pullback and lower_high_intact and resumed:
                    pullback_ok = True
                    trigger_mode = f"LH顺势反弹遇阻接力(LH={pullback_high:.2f})"
            if close_v < ll10 and close_v < open_v and close_v < ma_v:
                accel_ok = True
                if not trigger_mode:
                    trigger_mode = f"趋势加速跌破10周期低点({ll10:.2f})"
            stop_px = close_v + fw.initial_stop_atr_mult * atr_v

        if not (pullback_ok or accel_ok):
            return None

        stage_label = "②浮盈加仓(递减)" if add_index == 0 else "③加速再加(最轻)"
        return TonyPyramidSignal(
            timestamp=exec_df.index[i],
            market=market,
            symbol=symbol,
            timeframe=timeframe,
            direction=direction,
            add_index=add_index,
            signal_close=close_v,
            signal_bar_low=low_v,
            signal_bar_high=high_v,
            signal_atr=atr_v,
            stop_price=max(1e-9, stop_px),
            trend_confirmed=True,
            structure_confirmed=True,
            pullback_confirmed=pullback_ok,
            acceleration_confirmed=accel_ok,
            trigger_mode=trigger_mode,
            reason=f"Tony滚仓{stage_label}：{trigger_mode}",
        )
