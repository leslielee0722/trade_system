"""S5: Strong Trend Unexpected Shock Pullback (Rule 14: fade counter-trend news shocks in strong trends)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.core.models import Direction, Market, Signal
from quant_system.core.registry import strategy_registry
from quant_system.indicators.core import atr, efficiency_ratio, sma
from quant_system.strategies.base import BaseStrategy


@strategy_registry.register("s5_trend_shock_pullback")
class TrendShockPullbackStrategy(BaseStrategy):
    name = "s5_trend_shock_pullback"

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        ma_p = int(self.params.get("trend_ma_period", 60))
        out = pd.DataFrame(index=df.index)
        out["atr"] = atr(df, 14)
        out["trend_ma"] = sma(df["close"], ma_p)
        out["ma20"] = sma(df["close"], 20)
        out["er"] = efficiency_ratio(df["close"], 20)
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

        shock_mult = float(self.params.get("shock_atr_mult", 1.8))
        min_er = float(self.params.get("min_trend_er", 0.28))

        close = df["close"].to_numpy(dtype=float)
        open_ = df["open"].to_numpy(dtype=float)
        high = df["high"].to_numpy(dtype=float)
        low = df["low"].to_numpy(dtype=float)
        atr_a = prepared["atr"].to_numpy(dtype=float)
        t_ma = prepared["trend_ma"].to_numpy(dtype=float)
        er_a = prepared["er"].to_numpy(dtype=float)

        for i in range(62, len(df)):
            cur_atr = atr_a[i]
            prev_atr = atr_a[i - 1]
            if np.isnan(cur_atr) or cur_atr <= 0 or np.isnan(t_ma[i]) or np.isnan(prev_atr) or prev_atr <= 0:
                continue

            ts = df.index[i]
            # Strong uptrend prior to yesterday's sudden shock drop, today stabilizes & rebounds
            strong_up = (
                close[i - 2] > t_ma[i - 2]
                and t_ma[i] > t_ma[i - 10]
                and er_a[i - 2] >= min_er
            )
            shock_down_yesterday = (close[i - 2] - close[i - 1]) >= shock_mult * prev_atr
            trend_intact = close[i - 1] >= t_ma[i - 1] * 0.96
            rebound_today = close[i] > open_[i] and close[i] > close[i - 1]

            if strong_up and shock_down_yesterday and trend_intact and rebound_today:
                stop = min(low[i - 1], low[i]) - 0.4 * cur_atr
                stop = max(stop, close[i] - 2.4 * cur_atr)
                quality = float(np.clip(0.65 + 0.30 * min(1.0, er_a[i - 2] / 0.65), 0.3, 0.95))
                target, rr = self._estimate_rr(close[i], stop, cur_atr, Direction.LONG, target_atr_mult=6.0)
                signals[ts] = Signal(
                    timestamp=ts.to_pydatetime(),
                    market=market,
                    symbol=symbol,
                    strategy_name=self.name,
                    direction=Direction.LONG,
                    timeframe=self.timeframe,
                    entry_price=close[i],
                    stop_price=stop,
                    target_price=target,
                    pattern_quality=quality,
                    expected_rr=rr,
                    reason="Strong uptrend shock drop stabilization rebound",
                    metadata={"shock_drop_atr": float((close[i - 2] - close[i - 1]) / prev_atr)},
                )

            # Symmetric strong downtrend sudden spike up -> short on rejection
            strong_down = (
                close[i - 2] < t_ma[i - 2]
                and t_ma[i] < t_ma[i - 10]
                and er_a[i - 2] >= min_er
            )
            shock_up_yesterday = (close[i - 1] - close[i - 2]) >= shock_mult * prev_atr
            down_intact = close[i - 1] <= t_ma[i - 1] * 1.04
            reject_today = close[i] < open_[i] and close[i] < close[i - 1]

            if strong_down and shock_up_yesterday and down_intact and reject_today:
                stop = max(high[i - 1], high[i]) + 0.4 * cur_atr
                stop = min(stop, close[i] + 2.4 * cur_atr)
                quality = float(np.clip(0.65 + 0.30 * min(1.0, er_a[i - 2] / 0.65), 0.3, 0.95))
                target, rr = self._estimate_rr(close[i], stop, cur_atr, Direction.SHORT, target_atr_mult=6.0)
                signals[ts] = Signal(
                    timestamp=ts.to_pydatetime(),
                    market=market,
                    symbol=symbol,
                    strategy_name=self.name,
                    direction=Direction.SHORT,
                    timeframe=self.timeframe,
                    entry_price=close[i],
                    stop_price=stop,
                    target_price=target,
                    pattern_quality=quality,
                    expected_rr=rr,
                    reason="Strong downtrend shock spike rejection short",
                    metadata={"shock_spike_atr": float((close[i - 1] - close[i - 2]) / prev_atr)},
                )
        return signals
