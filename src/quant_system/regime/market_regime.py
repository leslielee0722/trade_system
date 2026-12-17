"""Three-layer adaptive market regime filter.

Combines:
1. Tony's Weekly MA20 bull/bear ruler (computed causally with zero intra-week lookahead).
2. Dow Theory structure (HH/HL vs LH/LL) + Daily MA20/MA60 alignment.
3. Perry Kaufman's Efficiency Ratio (ER) + Wilder ADX chop detector -> CHOP forces cash!
4. High-deviation / valuation throttle (index far above 200d MA reduces max new position size).
5. Macro liquidity score (DXY/US10Y/ETF flow) + manual PolicyStance switch (for A-share policy regimes).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.core.config import RegimeConfig
from quant_system.core.models import Market, MarketRegime, PolicyStance, RegimeState
from quant_system.indicators.core import adx, efficiency_ratio, sma
from quant_system.indicators.patterns import detect_dow_trend


def _causal_weekly_ma(daily_close: pd.Series, weeks: int = 20) -> pd.Series:
    """Compute Weekly MA(N) causally on every daily bar without future week-end peeking.

    For day t inside week W, uses the completed closes of the previous (N-1) weeks plus today's close[t].
    """
    if daily_close.empty:
        return pd.Series(dtype=float)

    iso = daily_close.index.isocalendar()
    week_key = iso.year.astype(str) + "-" + iso.week.astype(str).str.zfill(2)

    completed_closes: list[float] = []
    out = np.full(len(daily_close), np.nan, dtype=float)
    vals = daily_close.to_numpy(dtype=float)
    keys = week_key.to_numpy()

    prev_key = keys[0]
    prev_val = vals[0]

    for i in range(len(vals)):
        k = keys[i]
        v = vals[i]
        if k != prev_key:
            completed_closes.append(prev_val)
            prev_key = k
        prev_val = v

        # Use up to (weeks - 1) completed weekly closes + current bar close
        window_hist = completed_closes[-(weeks - 1) :] if weeks > 1 else []
        if len(window_hist) >= max(4, weeks // 3):
            out[i] = float(np.mean(window_hist + [v]))
        else:
            out[i] = float(np.mean(vals[: i + 1]))

    return pd.Series(out, index=daily_close.index)


class MarketRegimeEngine:
    """Computes daily RegimeState series for a given market benchmark."""

    def __init__(self, config: RegimeConfig) -> None:
        self.config = config

    def compute_series(
        self,
        market: Market,
        benchmark_df: pd.DataFrame,
        macro_df: pd.DataFrame | None = None,
        policy_stance: PolicyStance = PolicyStance.NEUTRAL,
    ) -> dict[pd.Timestamp, RegimeState]:
        if benchmark_df.empty:
            return {}

        close = benchmark_df["close"]
        w_ma = _causal_weekly_ma(close, self.config.weekly_ma_period)
        ma_fast = sma(close, self.config.daily_ma_fast)
        ma_slow = sma(close, self.config.daily_ma_slow)
        ma_long = sma(close, self.config.daily_ma_long)
        er_s = efficiency_ratio(close, self.config.er_period)
        adx_df = adx(benchmark_df, self.config.adx_period)
        dow_s = detect_dow_trend(benchmark_df, self.config.dow_pivot_lookback)

        if macro_df is not None and not macro_df.empty and "macro_score" in macro_df.columns:
            macro_aligned = macro_df["macro_score"].reindex(benchmark_df.index).ffill().fillna(0.0)
        else:
            macro_aligned = pd.Series(0.0, index=benchmark_df.index)

        states: dict[pd.Timestamp, RegimeState] = {}
        for ts in benchmark_df.index:
            c = float(close.loc[ts])
            wm = float(w_ma.loc[ts])
            mf = float(ma_fast.loc[ts])
            ms = float(ma_slow.loc[ts])
            ml = float(ma_long.loc[ts])
            er_v = float(er_s.loc[ts])
            adx_v = float(adx_df.loc[ts, "adx"])
            dow_v = str(dow_s.loc[ts])
            macro_v = float(macro_aligned.loc[ts]) if self.config.enable_macro_liquidity else 0.0

            weekly_above = c >= wm
            dev_200 = (c - ml) / ml if ml > 0 else 0.0

            # Layer 1: Regime classification (BULL / BEAR / CHOP)
            if not self.config.enabled:
                regime = MarketRegime.BULL if weekly_above else MarketRegime.BEAR
                notes = "Regime filter disabled (ablation mode)"
            else:
                is_chop_noise = (er_v < self.config.er_chop_threshold) and (adx_v < self.config.adx_chop_threshold)
                bull_votes = int(weekly_above) + int(c > mf) + int(mf >= ms) + int(dow_v == "UP")
                bear_votes = int(not weekly_above) + int(c < mf) + int(mf < ms) + int(dow_v == "DOWN")

                if is_chop_noise and max(bull_votes, bear_votes) < 4:
                    regime = MarketRegime.CHOP
                    notes = f"Chop filtered (ER={er_v:.2f}, ADX={adx_v:.1f})"
                elif weekly_above and bull_votes >= 3:
                    regime = MarketRegime.BULL
                    notes = f"Bull trend (W-MA20+, Dow={dow_v}, ER={er_v:.2f})"
                elif (not weekly_above) and bear_votes >= 3:
                    regime = MarketRegime.BEAR
                    notes = f"Bear trend (W-MA20-, Dow={dow_v}, ER={er_v:.2f})"
                else:
                    regime = MarketRegime.CHOP
                    notes = f"Mixed signals -> CHOP (bull={bull_votes}, bear={bear_votes})"

            # Layer 2: High-deviation valuation throttle
            val_mult = 1.0
            if self.config.enable_valuation_throttle and abs(dev_200) > self.config.high_deviation_200d_pct:
                val_mult = self.config.high_deviation_size_mult

            # Layer 3: Manual policy stance adjustment (primarily A-share live/paper mode)
            if policy_stance == PolicyStance.HEADWIND:
                val_mult *= 0.65
            elif policy_stance == PolicyStance.TAILWIND:
                val_mult = min(1.15, val_mult * 1.10)

            states[ts] = RegimeState(
                timestamp=ts.to_pydatetime(),
                market=market,
                regime=regime,
                weekly_above_ma20=weekly_above,
                dow_trend=dow_v,
                efficiency_ratio=er_v,
                adx=adx_v,
                deviation_200d=dev_200,
                valuation_size_mult=val_mult,
                macro_score=macro_v,
                policy_stance=policy_stance,
                notes=notes,
            )

        return states
