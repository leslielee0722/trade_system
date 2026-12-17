"""S3: Perry Kaufman Adaptive Moving Average (KAMA) + Efficiency Ratio Trend System."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.core.models import Direction, Market, Signal
from quant_system.core.registry import strategy_registry
from quant_system.indicators.core import atr, efficiency_ratio, kama
from quant_system.strategies.base import BaseStrategy


@strategy_registry.register("s3_kama_adaptive")
class KamaAdaptiveStrategy(BaseStrategy):
    name = "s3_kama_adaptive"

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        er_p = int(self.params.get("er_period", 10))
        fast_sc = int(self.params.get("fast_sc", 2))
        slow_sc = int(self.params.get("slow_sc", 30))

        out = pd.DataFrame(index=df.index)
        out["er"] = efficiency_ratio(df["close"], period=er_p)
        out["kama"] = kama(df["close"], er_period=er_p, fast_sc=fast_sc, slow_sc=slow_sc)
        out["kama_slow"] = kama(df["close"], er_period=max(20, er_p * 2), fast_sc=3, slow_sc=50)
        out["atr"] = atr(df, 14)
        out["high_10"] = df["high"].rolling(10, min_periods=10).max().shift(1)
        out["low_10"] = df["low"].rolling(10, min_periods=10).min().shift(1)
        return out

    def generate_signals(
        self,
        market: Market,
        symbol: str,
        df: pd.DataFrame,
        prepared: pd.DataFrame,
    ) -> dict[pd.Timestamp, Signal]:
        signals: dict[pd.Timestamp, Signal] = {}
        if len(df) < 55:
            return signals

        min_er = float(self.params.get("min_er_entry", 0.30))
        slope_filter = float(self.params.get("slope_filter_atr", 0.15))

        close = df["close"].to_numpy(dtype=float)
        er_a = prepared["er"].to_numpy(dtype=float)
        k_fast = prepared["kama"].to_numpy(dtype=float)
        k_slow = prepared["kama_slow"].to_numpy(dtype=float)
        atr_a = prepared["atr"].to_numpy(dtype=float)
        h10 = prepared["high_10"].to_numpy(dtype=float)
        l10 = prepared["low_10"].to_numpy(dtype=float)

        for i in range(52, len(df)):
            cur_atr = atr_a[i]
            if np.isnan(cur_atr) or cur_atr <= 0 or np.isnan(k_fast[i]) or np.isnan(h10[i]):
                continue
            if er_a[i] < min_er:
                continue

            c = close[i]
            kama_slope = k_fast[i] - k_fast[i - 3]
            ts = df.index[i]

            # Long: KAMA rising cleanly, above slow KAMA, price crosses KAMA or breaks 10-bar high
            long_cross = (c > k_fast[i] and close[i - 1] <= k_fast[i - 1]) or (c > h10[i] and close[i - 1] <= h10[i])
            if long_cross and c > k_fast[i] and k_fast[i] >= k_slow[i] and kama_slope >= slope_filter * cur_atr:
                stop = min(k_fast[i] - 0.8 * cur_atr, c - 1.8 * cur_atr)
                quality = float(np.clip(0.45 + 0.55 * min(1.0, er_a[i] / 0.70), 0.3, 1.0))
                target, rr = self._estimate_rr(c, stop, cur_atr, Direction.LONG, target_atr_mult=6.0)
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
                    reason=f"KAMA adaptive trend long (ER={er_a[i]:.2f})",
                    metadata={"er": float(er_a[i]), "kama": float(k_fast[i])},
                )

            short_cross = (c < k_fast[i] and close[i - 1] >= k_fast[i - 1]) or (c < l10[i] and close[i - 1] >= l10[i])
            if short_cross and c < k_fast[i] and k_fast[i] <= k_slow[i] and kama_slope <= -slope_filter * cur_atr:
                stop = max(k_fast[i] + 0.8 * cur_atr, c + 1.8 * cur_atr)
                quality = float(np.clip(0.45 + 0.55 * min(1.0, er_a[i] / 0.70), 0.3, 1.0))
                target, rr = self._estimate_rr(c, stop, cur_atr, Direction.SHORT, target_atr_mult=6.0)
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
                    reason=f"KAMA adaptive trend short (ER={er_a[i]:.2f})",
                    metadata={"er": float(er_a[i]), "kama": float(k_fast[i])},
                )
        return signals
