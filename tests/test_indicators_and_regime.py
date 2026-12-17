"""Tests for Kaufman ER/KAMA, causal Weekly MA20, Dow structure, patterns, and 3-layer regime engine."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.core.config import RegimeConfig
from quant_system.core.models import Direction, Market, MarketRegime
from quant_system.indicators.core import efficiency_ratio, kama
from quant_system.indicators.patterns import detect_climax_acceleration, detect_dow_trend
from quant_system.regime.market_regime import MarketRegimeEngine, _causal_weekly_ma


def _make_ohlcv(prices: np.ndarray, start: str = "2022-01-03", vol: float = 1_000_000.0) -> pd.DataFrame:
    idx = pd.bdate_range(start, periods=len(prices))
    open_ = np.r_[prices[0], prices[:-1]]
    high = np.maximum(open_, prices) * 1.01
    low = np.minimum(open_, prices) * 0.99
    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": prices,
            "volume": np.full(len(prices), vol),
            "turnover": prices * vol,
        },
        index=idx,
    )


def test_kaufman_er_and_kama_behavior() -> None:
    # Straight trend -> ER == 1.0
    trend = pd.Series(np.linspace(100.0, 200.0, 50))
    er_trend = efficiency_ratio(trend, period=10)
    assert er_trend.iloc[-1] > 0.99

    # Pure alternating chop -> ER close to 0.0
    chop = pd.Series([100.0 if i % 2 == 0 else 102.0 for i in range(50)])
    er_chop = efficiency_ratio(chop, period=10)
    assert er_chop.iloc[-1] < 0.15

    # KAMA tracks trend closer than chop
    k_trend = kama(trend, er_period=10, fast_sc=2, slow_sc=30)
    assert abs(k_trend.iloc[-1] - trend.iloc[-1]) < 5.0


def test_causal_weekly_ma_has_zero_lookahead() -> None:
    prices = np.linspace(100.0, 180.0, 200)
    s_full = pd.Series(prices, index=pd.bdate_range("2022-01-03", periods=200))
    s_modified = s_full.copy()
    # Drastically mutate future bars after index 120
    s_modified.iloc[121:] *= 5.0

    w_full = _causal_weekly_ma(s_full, weeks=20)
    w_mod = _causal_weekly_ma(s_modified, weeks=20)
    # Bar 120 and all earlier bars MUST be bit-for-bit identical!
    np.testing.assert_allclose(w_full.iloc[:121].to_numpy(), w_mod.iloc[:121].to_numpy())


def test_regime_engine_classifies_bull_bear_chop_and_blocks_ashare_short() -> None:
    engine = MarketRegimeEngine(RegimeConfig())

    # Strong bull trend
    bull_df = _make_ohlcv(np.linspace(100.0, 220.0, 220))
    bull_states = engine.compute_series(Market.A_SHARE, bull_df)
    last_bull = bull_states[bull_df.index[-1]]
    assert last_bull.regime == MarketRegime.BULL
    assert last_bull.allows_direction(Direction.LONG, allow_short=False)
    assert not last_bull.allows_direction(Direction.SHORT, allow_short=True)

    # Strong bear trend
    bear_df = _make_ohlcv(np.linspace(220.0, 90.0, 220))
    bear_states = engine.compute_series(Market.A_SHARE, bear_df)
    last_bear = bear_states[bear_df.index[-1]]
    assert last_bear.regime == MarketRegime.BEAR
    # A-share (allow_short=False) MUST forbid both LONG and SHORT in bear market!
    assert not last_bear.allows_direction(Direction.LONG, allow_short=False)
    assert not last_bear.allows_direction(Direction.SHORT, allow_short=False)
    # US/BTC (allow_short=True) allows SHORT in bear market
    assert last_bear.allows_direction(Direction.SHORT, allow_short=True)

    # Sideways chop
    rng = np.random.default_rng(42)
    chop_prices = 100.0 + np.sin(np.linspace(0, 30, 220)) * 2.0 + rng.normal(0, 0.5, 220)
    chop_df = _make_ohlcv(chop_prices)
    chop_states = engine.compute_series(Market.BTC, chop_df)
    chop_ratio = sum(1 for s in list(chop_states.values())[100:] if s.regime == MarketRegime.CHOP) / 120.0
    assert chop_ratio > 0.65


def test_climax_and_dow_detection() -> None:
    # Steady uptrend followed by sudden 5-bar parabolic spike
    base = np.linspace(100.0, 130.0, 80)
    spike = np.array([138.0, 148.0, 160.0, 175.0, 195.0])
    df = _make_ohlcv(np.r_[base, spike])
    climax = detect_climax_acceleration(df, deviation_ma20_pct=0.20, roc_atr_mult=4.0)
    assert bool(climax["climax_up"].iloc[-1])

    dow = detect_dow_trend(df, pivot_lookback=3)
    assert len(dow) == len(df)
