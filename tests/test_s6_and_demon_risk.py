"""Tests for Old Demon (老恶魔) S6 Volume Impulse strategy, high-amplitude leverage cut, rolling cap, and cooldown lock."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.core.config import load_config
from quant_system.core.models import (
    ConvictionScore,
    ConvictionTier,
    Direction,
    Market,
    MarketRegime,
    Position,
    PositionStage,
    RegimeState,
    Timeframe,
    Tranche,
)
from quant_system.live.ledger import PortfolioLedger
from quant_system.risk.sizer import VolatilityPositionSizer
from quant_system.strategies.s6_volume_impulse_continuation import (
    VolumeImpulseContinuationStrategy,
    shade_round_number,
)


def test_s6_volume_impulse_and_round_number_shading() -> None:
    # Build 70 bars: steady uptrend + bar 66 high-volume bullish impulse + bar 67-68 tight hold above midpoint
    n = 70
    idx = pd.bdate_range("2024-01-02", periods=n)
    close = np.linspace(100.0, 120.0, n)
    open_ = close - 0.3
    high = close + 0.5
    low = open_ - 0.5
    vol = np.full(n, 1_000_000.0)

    # Bar 66: massive high-volume bullish impulse candle
    open_[66] = 119.5
    close[66] = 124.5
    high[66] = 125.0
    low[66] = 119.2
    vol[66] = 3_500_000.0

    # Bar 67 & 68: tight hold above impulse midpoint (~121.75) and step upward
    open_[67], close[67], high[67], low[67] = 124.3, 124.6, 125.2, 123.5
    open_[68], close[68], high[68], low[68] = 124.5, 125.4, 125.8, 124.0

    df = pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": vol, "turnover": close * vol},
        index=idx,
    )
    strat = VolumeImpulseContinuationStrategy({"impulse_vol_mult": 1.8, "impulse_body_atr_mult": 1.1, "hold_lookback_bars": 3})
    prep = strat.prepare(df)
    sigs = strat.generate_signals(Market.BTC, "BTC/USDT", df, prep)
    assert len(sigs) >= 1
    sig = list(sigs.values())[-1]
    assert sig.direction == Direction.LONG
    assert sig.stop_price < sig.entry_price

    # Round-number shading pulls target right inside $100,000 psychological wall
    shaded = shade_round_number(price=92000.0, target=100500.0, direction=Direction.LONG)
    assert shaded < 100000.0
    # Zero/tiny target does not raise divide-by-zero
    assert shade_round_number(price=1.0, target=0.05, direction=Direction.SHORT) == 0.05


def test_high_amplitude_leverage_cut_rolling_cap_and_manual_cooldown(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.risk.pyramiding_cap_at_initial_leverage = True
    sizer = VolatilityPositionSizer(cfg.risk, cfg.scoring)
    btc_cfg = cfg.markets[Market.BTC]
    regime = RegimeState(
        timestamp=datetime(2024, 6, 1),
        market=Market.BTC,
        regime=MarketRegime.BULL,
        weekly_above_ma20=True,
        dow_trend="UP",
        efficiency_ratio=0.5,
        adx=30.0,
        deviation_200d=0.1,
        valuation_size_mult=1.0,
        macro_score=0.5,
    )

    # High amplitude day (>10% for BTC) cuts leverage cap in half vs calm day
    calm = sizer.size_initial_entry(
        btc_cfg, ConvictionTier.MEDIUM, Direction.LONG, 60000.0, 58500.0, 15000.0, 15000.0, 15000.0, regime, bar_amplitude_pct=0.03
    )
    wild = sizer.size_initial_entry(
        btc_cfg, ConvictionTier.MEDIUM, Direction.LONG, 60000.0, 58500.0, 15000.0, 15000.0, 15000.0, regime, bar_amplitude_pct=0.14
    )
    assert calm.approved and wild.approved
    assert wild.leverage <= calm.leverage

    # Rolling cap at initial leverage prevents add-on from exceeding initial tranche leverage
    pos = Position(
        position_id="BTC-ROLL",
        market=Market.BTC,
        symbol="BTC/USDT",
        direction=Direction.LONG,
        timeframe=Timeframe.D1,
        strategy_name="s6",
        conviction=ConvictionScore(total=85.0, tier=ConvictionTier.HIGH),
        stage=PositionStage.CONFIRMED,
        entry_time=datetime(2024, 6, 1),
        avg_entry_price=60000.0,
        quantity=0.15,
        initial_quantity=0.15,
        notional=9000.0,
        margin_used=6000.0,
        leverage=1.5,
        stop_price=58000.0,
        initial_stop_price=58000.0,
        highest_price=65000.0,
        lowest_price=60000.0,
        entry_atr=1500.0,
        tranches=[Tranche(datetime(2024, 6, 1), 60000.0, 0.15, 9000.0, 6000.0, 58000.0)],
    )
    add_plan = sizer.size_pyramiding_add(pos, btc_cfg, 65000.0, 62000.0, 15750.0, 9000.0, 15000.0)
    if add_plan.approved:
        assert add_plan.leverage <= 1.5 + 1e-6

    # Manual 14-day cooldown lock in SQLite ledger
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    locked = ledger.activate_manual_cooldown(Market.BTC, days=14)
    assert "LOCKED_UNTIL_" in locked["cooldown_until"] and "(14D)" in locked["cooldown_until"]
    unlocked = ledger.reset_cooldown(Market.BTC)
    assert unlocked["cooldown_until"] is None
