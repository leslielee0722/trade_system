"""S1: Consolidation Squeeze + Donchian/Box Breakout (Livermore + Tony classic trend entry)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.core.models import Direction, Market, Signal
from quant_system.core.registry import strategy_registry
from quant_system.indicators.core import atr, donchian, sma
from quant_system.indicators.patterns import detect_consolidation_box
from quant_system.strategies.base import BaseStrategy


@strategy_registry.register("s1_consolidation_breakout")
class ConsolidationBreakoutStrategy(BaseStrategy):
    name = "s1_consolidation_breakout"

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        don_p = int(self.params.get("donchian_period", 20))
        box_w = int(self.params.get("consolidation_window", 20))
        max_ratio = float(self.params.get("max_range_atr_ratio", 6.5))

        out = pd.DataFrame(index=df.index)
        out["atr"] = atr(df, 14)
        out["ma20"] = sma(df["close"], 20)
        out["ma60"] = sma(df["close"], 60)
        dc = donchian(df, don_p)
        out["dc_upper"] = dc["upper"]
        out["dc_lower"] = dc["lower"]
        box = detect_consolidation_box(df, window=box_w, max_range_atr_ratio=max_ratio)
        out["box_high"] = box["box_high"]
        out["box_low"] = box["box_low"]
        out["is_consolidated"] = box["is_consolidated"]
        out["squeeze_quality"] = box["squeeze_quality"]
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

        close = df["close"].to_numpy(dtype=float)
        open_ = df["open"].to_numpy(dtype=float)
        atr_a = prepared["atr"].to_numpy(dtype=float)
        ma20 = prepared["ma20"].to_numpy(dtype=float)
        ma60 = prepared["ma60"].to_numpy(dtype=float)
        dc_u = prepared["dc_upper"].to_numpy(dtype=float)
        dc_l = prepared["dc_lower"].to_numpy(dtype=float)
        box_l = prepared["box_low"].to_numpy(dtype=float)
        box_h = prepared["box_high"].to_numpy(dtype=float)
        is_cons = prepared["is_consolidated"].to_numpy(dtype=bool)
        sq = prepared["squeeze_quality"].to_numpy(dtype=float)

        for i in range(61, len(df)):
            c = close[i]
            cur_atr = atr_a[i]
            if np.isnan(cur_atr) or cur_atr <= 0 or np.isnan(dc_u[i]) or np.isnan(ma60[i]):
                continue

            ts = df.index[i]
            # Long breakout: fresh close above Donchian upper + MA20 above MA60 (or rising)
            if c > dc_u[i] and close[i - 1] <= dc_u[i] and c > ma20[i] and ma20[i] >= ma60[i] * 0.98 and c > open_[i]:
                struct_stop = max(box_l[i], c - 2.2 * cur_atr) if not np.isnan(box_l[i]) else c - 2.0 * cur_atr
                stop = min(struct_stop, c - 1.2 * cur_atr)
                quality = float(np.clip(0.50 + 0.45 * sq[i] + (0.10 if is_cons[i] else 0.0), 0.2, 1.0))
                target, rr = self._estimate_rr(c, stop, cur_atr, Direction.LONG, target_atr_mult=6.5)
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
                    reason=f"Breakout > {dc_u[i]:.2f} (squeeze={sq[i]:.2f})",
                    metadata={"box_high": float(dc_u[i]), "box_low": float(box_l[i]), "consolidated": bool(is_cons[i])},
                )
            # Short breakdown
            elif c < dc_l[i] and close[i - 1] >= dc_l[i] and c < ma20[i] and ma20[i] <= ma60[i] * 1.02 and c < open_[i]:
                struct_stop = min(box_h[i], c + 2.2 * cur_atr) if not np.isnan(box_h[i]) else c + 2.0 * cur_atr
                stop = max(struct_stop, c + 1.2 * cur_atr)
                quality = float(np.clip(0.50 + 0.45 * sq[i] + (0.10 if is_cons[i] else 0.0), 0.2, 1.0))
                target, rr = self._estimate_rr(c, stop, cur_atr, Direction.SHORT, target_atr_mult=6.5)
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
                    reason=f"Breakdown < {dc_l[i]:.2f} (squeeze={sq[i]:.2f})",
                    metadata={"box_high": float(box_h[i]), "box_low": float(dc_l[i]), "consolidated": bool(is_cons[i])},
                )
        return signals
