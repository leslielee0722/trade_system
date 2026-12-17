"""S2: BitKing's Vegas Tunnel (EMA 144 / EMA 169) Breakout & Trend Pullback strategy."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.core.models import Direction, Market, Signal
from quant_system.core.registry import strategy_registry
from quant_system.indicators.core import atr, vegas_tunnel
from quant_system.strategies.base import BaseStrategy


@strategy_registry.register("s2_vegas_tunnel")
class VegasTunnelStrategy(BaseStrategy):
    name = "s2_vegas_tunnel"

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        ef = int(self.params.get("ema_fast", 144))
        es = int(self.params.get("ema_slow", 169))
        flt = int(self.params.get("filter_ema", 12))

        vt = vegas_tunnel(df["close"], ema_fast=ef, ema_slow=es, filter_ema=flt)
        vt["atr"] = atr(df, 14)
        vt["vol_ma20"] = df["volume"].rolling(20, min_periods=5).mean()
        return vt

    def generate_signals(
        self,
        market: Market,
        symbol: str,
        df: pd.DataFrame,
        prepared: pd.DataFrame,
    ) -> dict[pd.Timestamp, Signal]:
        signals: dict[pd.Timestamp, Signal] = {}
        if len(df) < 175:
            return signals

        body_mult = float(self.params.get("breakout_body_atr_mult", 1.0))
        pb_tol = float(self.params.get("pullback_tolerance_atr", 0.6))

        close = df["close"].to_numpy(dtype=float)
        open_ = df["open"].to_numpy(dtype=float)
        high = df["high"].to_numpy(dtype=float)
        low = df["low"].to_numpy(dtype=float)
        vol = df["volume"].to_numpy(dtype=float)

        tu = prepared["tunnel_upper"].to_numpy(dtype=float)
        tl = prepared["tunnel_lower"].to_numpy(dtype=float)
        f_ema = prepared["filter_ema"].to_numpy(dtype=float)
        atr_a = prepared["atr"].to_numpy(dtype=float)
        vol_ma = prepared["vol_ma20"].to_numpy(dtype=float)

        for i in range(170, len(df)):
            cur_atr = atr_a[i]
            if np.isnan(cur_atr) or cur_atr <= 0 or np.isnan(tu[i]):
                continue

            c, o, h, l = close[i], open_[i], high[i], low[i]
            body = abs(c - o)
            vol_boost = 1.0 if (not np.isnan(vol_ma[i]) and vol_ma[i] > 0 and vol[i] > vol_ma[i] * 1.2) else 0.0
            ts = df.index[i]

            # Mode A: Strong breakout bar crossing Vegas Tunnel
            if c > tu[i] and close[i - 1] <= tu[i - 1] and c > o and body >= body_mult * cur_atr:
                stop = min(tl[i] - 0.5 * cur_atr, c - 1.5 * cur_atr)
                quality = float(np.clip(0.70 + 0.15 * vol_boost + min(0.15, (body / cur_atr - 1.0) * 0.1), 0.3, 1.0))
                target, rr = self._estimate_rr(c, stop, cur_atr, Direction.LONG, target_atr_mult=7.0)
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
                    reason="Vegas tunnel strong bullish breakout",
                    metadata={"mode": "vegas_breakout", "tunnel_upper": float(tu[i])},
                )
            elif c < tl[i] and close[i - 1] >= tl[i - 1] and c < o and body >= body_mult * cur_atr:
                stop = max(tu[i] + 0.5 * cur_atr, c + 1.5 * cur_atr)
                quality = float(np.clip(0.70 + 0.15 * vol_boost + min(0.15, (body / cur_atr - 1.0) * 0.1), 0.3, 1.0))
                target, rr = self._estimate_rr(c, stop, cur_atr, Direction.SHORT, target_atr_mult=7.0)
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
                    reason="Vegas tunnel strong bearish breakdown",
                    metadata={"mode": "vegas_breakdown", "tunnel_lower": float(tl[i])},
                )
            # Mode B: Trend pullback touching Vegas Tunnel & bouncing cleanly
            elif (
                f_ema[i] > tu[i]
                and close[i - 5] > tu[i - 5]
                and l <= tu[i] + pb_tol * cur_atr
                and c > tu[i]
                and c > o
            ):
                stop = min(tl[i] - 0.6 * cur_atr, l - 0.5 * cur_atr)
                quality = float(np.clip(0.65 + 0.15 * vol_boost, 0.3, 0.95))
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
                    reason="Vegas tunnel trend pullback support bounce",
                    metadata={"mode": "vegas_pullback", "tunnel_upper": float(tu[i])},
                )
            elif (
                f_ema[i] < tl[i]
                and close[i - 5] < tl[i - 5]
                and h >= tl[i] - pb_tol * cur_atr
                and c < tl[i]
                and c < o
            ):
                stop = max(tu[i] + 0.6 * cur_atr, h + 0.5 * cur_atr)
                quality = float(np.clip(0.65 + 0.15 * vol_boost, 0.3, 0.95))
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
                    reason="Vegas tunnel trend pullback resistance reject",
                    metadata={"mode": "vegas_pullback_short", "tunnel_lower": float(tl[i])},
                )
        return signals
