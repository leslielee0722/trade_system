"""S4: Structural Patterns (BitKing Triangles + 123 Bottom + Exhaustion + Tony Fib 0.382/0.618 Cluster)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.core.models import Direction, Market, Signal
from quant_system.core.registry import strategy_registry
from quant_system.indicators.core import atr
from quant_system.indicators.patterns import (
    detect_bottom_123,
    detect_exhaustion_bottom,
    detect_fib_cluster_zone,
    detect_triangle_breakout,
)
from quant_system.strategies.base import BaseStrategy


@strategy_registry.register("s4_structural_patterns")
class StructuralPatternsStrategy(BaseStrategy):
    name = "s4_structural_patterns"

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        pw = int(self.params.get("pivot_window", 4))
        fib_levels = tuple(float(x) for x in self.params.get("fib_levels", [0.382, 0.618]))
        fib_tol = float(self.params.get("fib_tolerance_pct", 0.025))

        out = pd.DataFrame(index=df.index)
        out["atr"] = atr(df, 14)

        if self.params.get("enable_triangle", True):
            tri = detect_triangle_breakout(df, pivot_window=max(2, pw - 1))
            out = out.join(tri)
        else:
            out["triangle_bull"] = False
            out["triangle_bear"] = False
            out["triangle_stop"] = np.nan

        if self.params.get("enable_bottom_123", True):
            b123 = detect_bottom_123(df, pivot_window=max(2, pw - 1))
            out = out.join(b123)
        else:
            out["bottom_123_bull"] = False
            out["top_123_bear"] = False
            out["struct_stop"] = np.nan

        if self.params.get("enable_exhaustion", True):
            exh = detect_exhaustion_bottom(df)
            out = out.join(exh)
        else:
            out["exhaustion_bull"] = False
            out["exhaustion_stop"] = np.nan

        if self.params.get("enable_fib_cluster", True):
            fib = detect_fib_cluster_zone(df, fib_levels=fib_levels, tolerance_pct=fib_tol)
            out = out.join(fib)
        else:
            out["fib_cluster_bull"] = False
            out["fib_cluster_bear"] = False
            out["fib_stop"] = np.nan

        return out

    def generate_signals(
        self,
        market: Market,
        symbol: str,
        df: pd.DataFrame,
        prepared: pd.DataFrame,
    ) -> dict[pd.Timestamp, Signal]:
        signals: dict[pd.Timestamp, Signal] = {}
        if len(df) < 85:
            return signals

        close = df["close"].to_numpy(dtype=float)
        atr_a = prepared["atr"].to_numpy(dtype=float)

        for i in range(82, len(df)):
            cur_atr = atr_a[i]
            if np.isnan(cur_atr) or cur_atr <= 0:
                continue

            c = close[i]
            ts = df.index[i]
            row = prepared.iloc[i]

            bull_hits: list[tuple[str, float, float]] = []
            bear_hits: list[tuple[str, float, float]] = []

            if bool(row["triangle_bull"]):
                bull_hits.append(("triangle_bull", float(row["triangle_stop"]), 0.80))
            if bool(row["bottom_123_bull"]):
                bull_hits.append(("bottom_123_bull", float(row["struct_stop"]), 0.78))
            if bool(row["fib_cluster_bull"]):
                bull_hits.append(("fib_0.382_0.618_cluster", float(row["fib_stop"]), 0.75))
            if bool(row["exhaustion_bull"]):
                bull_hits.append(("exhaustion_bottom", float(row["exhaustion_stop"]), 0.68))

            if bool(row["triangle_bear"]):
                bear_hits.append(("triangle_bear", float(row["triangle_stop"]), 0.80))
            if bool(row["top_123_bear"]):
                bear_hits.append(("top_123_bear", float(row["struct_stop"]), 0.78))
            if bool(row["fib_cluster_bear"]):
                bear_hits.append(("fib_0.382_0.618_cluster_short", float(row["fib_stop"]), 0.75))

            if bull_hits:
                names = [h[0] for h in bull_hits]
                valid_stops = [h[1] for h in bull_hits if not np.isnan(h[1]) and h[1] < c]
                raw_stop = max(valid_stops) if valid_stops else c - 1.8 * cur_atr
                stop = min(raw_stop, c - 1.0 * cur_atr)
                stop = max(stop, c - 2.5 * cur_atr)
                base_q = max(h[2] for h in bull_hits)
                quality = float(np.clip(base_q + 0.12 * (len(bull_hits) - 1), 0.3, 1.0))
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
                    reason=f"Structural long: {', '.join(names)}",
                    metadata={"patterns": names},
                )
            elif bear_hits:
                names = [h[0] for h in bear_hits]
                valid_stops = [h[1] for h in bear_hits if not np.isnan(h[1]) and h[1] > c]
                raw_stop = min(valid_stops) if valid_stops else c + 1.8 * cur_atr
                stop = max(raw_stop, c + 1.0 * cur_atr)
                stop = min(stop, c + 2.5 * cur_atr)
                base_q = max(h[2] for h in bear_hits)
                quality = float(np.clip(base_q + 0.12 * (len(bear_hits) - 1), 0.3, 1.0))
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
                    reason=f"Structural short: {', '.join(names)}",
                    metadata={"patterns": names},
                )
        return signals
