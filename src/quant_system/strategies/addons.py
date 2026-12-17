"""Pyramiding add-on confirmation triggers: Tony's Third-Buy Retest + BitKing's Vegas Pullback + Continuation Breakout."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.core.models import AddonTriggerSignal, Direction
from quant_system.indicators.core import atr, donchian, vegas_tunnel
from quant_system.indicators.patterns import detect_third_buy_retest


class AddonTriggerEngine:
    """Precomputes valid add-on confirmation signals for high-conviction pyramiding."""

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        out = pd.DataFrame(index=df.index)
        out["atr"] = atr(df, 14)
        tb = detect_third_buy_retest(df, box_window=20, lookback_breakout=8)
        out["third_buy"] = tb["third_buy"]
        out["third_sell"] = tb["third_sell"]
        out["box_level"] = tb["box_level"]
        vt = vegas_tunnel(df["close"], 144, 169, 12)
        out["tunnel_upper"] = vt["tunnel_upper"]
        out["tunnel_lower"] = vt["tunnel_lower"]
        dc = donchian(df, 10)
        out["dc10_upper"] = dc["upper"]
        out["dc10_lower"] = dc["lower"]
        return out

    def check_bar(
        self,
        symbol: str,
        df: pd.DataFrame,
        prepared: pd.DataFrame,
        idx: int,
        direction: Direction,
    ) -> AddonTriggerSignal | None:
        if idx < 25 or idx >= len(df):
            return None

        ts = df.index[idx]
        c = float(df["close"].iloc[idx])
        o = float(df["open"].iloc[idx])
        l = float(df["low"].iloc[idx])
        h = float(df["high"].iloc[idx])
        row = prepared.iloc[idx]
        cur_atr = float(row["atr"])
        if np.isnan(cur_atr) or cur_atr <= 0:
            return None

        if direction == Direction.LONG:
            # 1) Tony's Third-Buy retest holding above breakout box top
            if bool(row["third_buy"]):
                lvl = float(row["box_level"])
                stop = min(lvl - 0.5 * cur_atr, c - 1.5 * cur_atr)
                return AddonTriggerSignal(
                    timestamp=ts.to_pydatetime(),
                    symbol=symbol,
                    trigger_name="third_buy_retest",
                    direction=Direction.LONG,
                    price=c,
                    stop_price=stop,
                    reason=f"Third-buy retest held above box top {lvl:.2f}",
                )
            # 2) BitKing's Vegas Tunnel pullback bounce
            tu = float(row["tunnel_upper"])
            tl = float(row["tunnel_lower"])
            if not np.isnan(tu) and l <= tu + 0.5 * cur_atr and c > tu and c > o:
                stop = min(tl - 0.5 * cur_atr, c - 1.5 * cur_atr)
                return AddonTriggerSignal(
                    timestamp=ts.to_pydatetime(),
                    symbol=symbol,
                    trigger_name="vegas_pullback",
                    direction=Direction.LONG,
                    price=c,
                    stop_price=stop,
                    reason="Vegas tunnel pullback add-on confirmation",
                )
            # 3) Fresh 10-bar trend continuation breakout
            dc_u = float(row["dc10_upper"])
            prev_c = float(df["close"].iloc[idx - 1])
            if not np.isnan(dc_u) and c > dc_u and prev_c <= dc_u:
                return AddonTriggerSignal(
                    timestamp=ts.to_pydatetime(),
                    symbol=symbol,
                    trigger_name="continuation_breakout",
                    direction=Direction.LONG,
                    price=c,
                    stop_price=c - 1.8 * cur_atr,
                    reason=f"10-bar trend continuation breakout > {dc_u:.2f}",
                )
        else:
            if bool(row["third_sell"]):
                lvl = float(row["box_level"])
                stop = max(lvl + 0.5 * cur_atr, c + 1.5 * cur_atr)
                return AddonTriggerSignal(
                    timestamp=ts.to_pydatetime(),
                    symbol=symbol,
                    trigger_name="third_sell_retest",
                    direction=Direction.SHORT,
                    price=c,
                    stop_price=stop,
                    reason=f"Third-sell retest rejected below box floor {lvl:.2f}",
                )
            tu = float(row["tunnel_upper"])
            tl = float(row["tunnel_lower"])
            if not np.isnan(tl) and h >= tl - 0.5 * cur_atr and c < tl and c < o:
                stop = max(tu + 0.5 * cur_atr, c + 1.5 * cur_atr)
                return AddonTriggerSignal(
                    timestamp=ts.to_pydatetime(),
                    symbol=symbol,
                    trigger_name="vegas_pullback_short",
                    direction=Direction.SHORT,
                    price=c,
                    stop_price=stop,
                    reason="Vegas tunnel pullback short add-on confirmation",
                )
            dc_l = float(row["dc10_lower"])
            prev_c = float(df["close"].iloc[idx - 1])
            if not np.isnan(dc_l) and c < dc_l and prev_c >= dc_l:
                return AddonTriggerSignal(
                    timestamp=ts.to_pydatetime(),
                    symbol=symbol,
                    trigger_name="continuation_breakdown",
                    direction=Direction.SHORT,
                    price=c,
                    stop_price=c + 1.8 * cur_atr,
                    reason=f"10-bar trend continuation breakdown < {dc_l:.2f}",
                )
        return None
