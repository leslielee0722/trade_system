"""S6: Old Demon (老恶魔) Volume Impulse + Tight Hold Continuation Strategy.

Core price-action logic distilled from real trade reviews (图14 & 图16):
- Bullish impulse continuation (追涨):
  1) A high-volume bullish impulse bar occurs (volume >= vol_mult * MA20_vol, body >= body_atr_mult * ATR)
     aligned with daily trend strength (close > MA20).
  2) Over the next 1..hold_window bars, price does NOT fall back into the lower half of that impulse candle;
     instead it consolidates tightly or steps upward while holding above the impulse midpoint.
  3) Entry triggers on continuation bar; stop-loss placed strictly at the 3~5 bar swing low (结构止损).
  4) Target applies round-number shading (大整数关口避让) so exits sit safely ahead of major psychological levels.
- Bearish impulse continuation (追空): symmetric mirror on high-volume bearish impulse bars.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd

from quant_system.core.models import Direction, Market, Signal
from quant_system.core.registry import strategy_registry
from quant_system.indicators.core import atr, sma
from quant_system.strategies.base import BaseStrategy


def shade_round_number(price: float, target: float, direction: Direction) -> float:
    """Pull take-profit slightly inside major round numbers (避开大整数关口, 图15)."""
    if target <= 0:
        return target
    mag = 10 ** max(0, int(math.floor(math.log10(target))) - 1)
    step = mag * 5.0 if target / mag >= 50 else mag
    if direction == Direction.LONG:
        nearest = round(target / step) * step
        # If target sits just above or right on a major round level, pull 0.8% below it
        if nearest > 0 and nearest > price and abs(target - nearest) / nearest <= 0.02:
            return nearest * 0.992
    else:
        nearest = round(target / step) * step
        if nearest > 0 and nearest < price and abs(target - nearest) / nearest <= 0.02:
            return nearest * 1.008
    return target


@strategy_registry.register("s6_volume_impulse_continuation")
class VolumeImpulseContinuationStrategy(BaseStrategy):
    name = "s6_volume_impulse_continuation"

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        out = pd.DataFrame(index=df.index)
        out["atr"] = atr(df, 14)
        out["ma20"] = sma(df["close"], 20)
        out["ma60"] = sma(df["close"], 60)
        out["vol_ma20"] = df["volume"].rolling(20, min_periods=5).mean()
        out["low_5"] = df["low"].rolling(5, min_periods=3).min()
        out["high_5"] = df["high"].rolling(5, min_periods=3).max()
        return out

    def generate_signals(
        self,
        market: Market,
        symbol: str,
        df: pd.DataFrame,
        prepared: pd.DataFrame,
    ) -> dict[pd.Timestamp, Signal]:
        signals: dict[pd.Timestamp, Signal] = {}
        if len(df) < 65:
            return signals

        vol_mult = float(self.params.get("impulse_vol_mult", 1.8))
        body_mult = float(self.params.get("impulse_body_atr_mult", 1.1))
        hold_bars = int(self.params.get("hold_lookback_bars", 3))

        open_ = df["open"].to_numpy(dtype=float)
        high = df["high"].to_numpy(dtype=float)
        low = df["low"].to_numpy(dtype=float)
        close = df["close"].to_numpy(dtype=float)
        vol = df["volume"].to_numpy(dtype=float)

        atr_a = prepared["atr"].to_numpy(dtype=float)
        ma20 = prepared["ma20"].to_numpy(dtype=float)
        ma60 = prepared["ma60"].to_numpy(dtype=float)
        vol_ma = prepared["vol_ma20"].to_numpy(dtype=float)
        low_5 = prepared["low_5"].to_numpy(dtype=float)
        high_5 = prepared["high_5"].to_numpy(dtype=float)

        for i in range(62, len(df)):
            cur_atr = atr_a[i]
            if np.isnan(cur_atr) or cur_atr <= 0 or np.isnan(ma60[i]):
                continue

            ts = df.index[i]
            c = close[i]

            # Search recent impulse bar j in [i - hold_bars, i - 1]
            bull_match = None
            bear_match = None

            for j in range(i - 1, max(60, i - hold_bars - 1), -1):
                j_atr = atr_a[j]
                j_vma = vol_ma[j]
                if np.isnan(j_atr) or j_atr <= 0 or np.isnan(j_vma) or j_vma <= 0:
                    continue

                vol_ratio = vol[j] / j_vma
                body = close[j] - open_[j]

                # Bullish high-volume impulse candle
                if body >= body_mult * j_atr and vol_ratio >= vol_mult and close[j] > ma20[j]:
                    imp_mid = open_[j] + 0.45 * body
                    # All subsequent bars (j+1..i) held above impulse midpoint & today closes higher / strong
                    held_above = np.min(close[j + 1 : i + 1]) >= imp_mid and np.min(low[j + 1 : i + 1]) >= open_[j]
                    stepping_up = c > open_[i] and c >= close[j] * 0.995 and c > ma20[i] and ma20[i] >= ma60[i] * 0.97
                    if held_above and stepping_up:
                        bull_match = (j, vol_ratio, body / j_atr, open_[j])
                        break

                # Bearish high-volume impulse candle
                if -body >= body_mult * j_atr and vol_ratio >= vol_mult and close[j] < ma20[j]:
                    imp_mid = open_[j] + 0.45 * body  # body < 0, so below open
                    held_below = np.max(close[j + 1 : i + 1]) <= imp_mid and np.max(high[j + 1 : i + 1]) <= open_[j]
                    stepping_down = c < open_[i] and c <= close[j] * 1.005 and c < ma20[i] and ma20[i] <= ma60[i] * 1.03
                    if held_below and stepping_down:
                        bear_match = (j, vol_ratio, abs(body) / j_atr, open_[j])
                        break

            if bull_match is not None:
                _, v_ratio, b_atr, imp_open = bull_match
                # Old Demon 3-5 day swing low structural stop
                struct_stop = min(low_5[i], imp_open) - 0.15 * cur_atr
                stop = max(struct_stop, c - 2.3 * cur_atr)
                stop = min(stop, c - 0.9 * cur_atr)
                raw_target, rr = self._estimate_rr(c, stop, cur_atr, Direction.LONG, target_atr_mult=6.5)
                target = shade_round_number(c, raw_target, Direction.LONG)
                rr = abs(target - c) / max(abs(c - stop), 1e-9)
                quality = float(np.clip(0.62 + 0.12 * min(2.0, v_ratio - 1.5) + 0.10 * min(1.5, b_atr - 1.0), 0.4, 1.0))
                signals[ts] = Signal(
                    timestamp=ts.to_pydatetime(),
                    market=market,
                    symbol=symbol,
                    strategy_name=self.name,
                    direction=Direction.LONG,
                    timeframe=self.timeframe,
                    entry_price=c,
                    stop_price=stop,
                    target_price=target,
                    pattern_quality=quality,
                    expected_rr=rr,
                    reason=f"放量脉冲延续做多 (量比{v_ratio:.1f}x, 守住阳线实体, 5日低点止损)",
                    metadata={"vol_ratio": round(float(v_ratio), 2), "impulse_body_atr": round(float(b_atr), 2)},
                )
            elif bear_match is not None:
                _, v_ratio, b_atr, imp_open = bear_match
                struct_stop = max(high_5[i], imp_open) + 0.15 * cur_atr
                stop = min(struct_stop, c + 2.3 * cur_atr)
                stop = max(stop, c + 0.9 * cur_atr)
                raw_target, rr = self._estimate_rr(c, stop, cur_atr, Direction.SHORT, target_atr_mult=6.5)
                target = shade_round_number(c, raw_target, Direction.SHORT)
                rr = abs(target - c) / max(abs(c - stop), 1e-9)
                quality = float(np.clip(0.62 + 0.12 * min(2.0, v_ratio - 1.5) + 0.10 * min(1.5, b_atr - 1.0), 0.4, 1.0))
                signals[ts] = Signal(
                    timestamp=ts.to_pydatetime(),
                    market=market,
                    symbol=symbol,
                    strategy_name=self.name,
                    direction=Direction.SHORT,
                    timeframe=self.timeframe,
                    entry_price=c,
                    stop_price=stop,
                    target_price=target,
                    pattern_quality=quality,
                    expected_rr=rr,
                    reason=f"放量脉冲延续做空 (量比{v_ratio:.1f}x, 反弹无力, 5日高点止损)",
                    metadata={"vol_ratio": round(float(v_ratio), 2), "impulse_body_atr": round(float(b_atr), 2)},
                )

        return signals
