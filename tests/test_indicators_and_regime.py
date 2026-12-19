"""Tests for core indicators (SMA, True Range, ATR) and pure Daily MA60 direction filter."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.core.models import DirectionState, Timeframe
from quant_system.indicators.core import atr, sma, true_range
from quant_system.regime.ma60_filter import align_daily_direction_to_execution, compute_daily_direction_series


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
        },
        index=idx,
    )


def test_core_sma_and_atr_indicators() -> None:
    prices = np.linspace(100.0, 200.0, 80)
    df = _make_ohlcv(prices)
    ma20 = sma(df["close"], 20)
    tr = true_range(df)
    atr14 = atr(df, 14)

    assert len(ma20) == len(df)
    assert ma20.iloc[-1] < df["close"].iloc[-1]
    assert (tr > 0).all()
    assert (atr14 > 0).all()


def test_ma60_filter_classifies_bull_bear_and_chop() -> None:
    # Strong bull trend -> LONG_ONLY
    bull_df = _make_ohlcv(np.linspace(100.0, 220.0, 120))
    bull_dir = compute_daily_direction_series(bull_df, ma_period=60)
    assert bull_dir["direction_state"].iloc[-1] == DirectionState.LONG_ONLY.value
    assert bull_dir["market_regime"].iloc[-1] == "BULL"

    # Strong bear trend -> SHORT_ONLY
    bear_df = _make_ohlcv(np.linspace(220.0, 90.0, 120))
    bear_dir = compute_daily_direction_series(bear_df, ma_period=60)
    assert bear_dir["direction_state"].iloc[-1] == DirectionState.SHORT_ONLY.value
    assert bear_dir["market_regime"].iloc[-1] == "BEAR"

    # Alternating chop around MA60 -> NO_TRADE
    chop_prices = np.array([100.0 + (3.0 if i % 2 == 0 else -3.0) for i in range(120)])
    chop_df = _make_ohlcv(chop_prices)
    chop_dir = compute_daily_direction_series(chop_df, ma_period=60)
    assert chop_dir["direction_state"].iloc[-1] == DirectionState.NO_TRADE.value
    assert chop_dir["market_regime"].iloc[-1] == "CHOP"


def test_4h_daily_alignment_has_zero_lookahead() -> None:
    dates = pd.date_range("2024-01-01", periods=70, freq="D")
    c = np.concatenate([np.full(68, 100.0), np.array([150.0, 160.0])])
    df = pd.DataFrame({"open": c, "high": c + 1, "low": c - 1, "close": c, "volume": 1000.0}, index=dates)
    d_dir = compute_daily_direction_series(df, ma_period=60)
    assert d_dir["direction_state"].iloc[-1] == DirectionState.LONG_ONLY.value
    assert d_dir["direction_state"].iloc[-2] == DirectionState.NO_TRADE.value

    h4_idx = pd.DatetimeIndex([dates[-1] + pd.Timedelta(hours=12)])
    aligned = align_daily_direction_to_execution(d_dir, h4_idx, Timeframe.H4)
    assert aligned["direction_state"].iloc[0] == DirectionState.NO_TRADE.value
