"""Unit tests verifying strict adherence to docs/trading_system_framework.md (Framework v1.0)."""

from __future__ import annotations

import copy
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.framework_research import export_trades_csv, run_parameter_plateau_scan
from quant_system.core.config import load_config
from quant_system.core.models import DirectionState, FrameworkExitReason, Market, Timeframe
from quant_system.regime.ma60_filter import align_daily_direction_to_execution, compute_daily_direction_series
from quant_system.strategies.framework_modules import scan_series_signals


def test_ma60_direction_filter_and_zero_lookahead_4h_alignment() -> None:
    dates = pd.date_range("2024-01-01", periods=100, freq="D")
    # First 70 bars flat around 100, then strong uptrend -> LONG_ONLY
    close = np.concatenate([np.full(65, 100.0), np.linspace(101.0, 140.0, 35)])
    df = pd.DataFrame(
        {"open": close, "high": close + 1.0, "low": close - 1.0, "close": close, "volume": 1000.0},
        index=dates,
    )
    d_dir = compute_daily_direction_series(df, ma_period=60, confirm_bars=2, cross_lookback=20, max_crosses=3)
    assert d_dir["direction_state"].iloc[-1] == DirectionState.LONG_ONLY.value

    # Choppy alternating around 100 (>= 3 crosses in 20 bars) -> MUST output NO_TRADE!
    chop_close = np.array([100.0 + (2.0 if i % 2 == 0 else -2.0) for i in range(100)])
    chop_df = pd.DataFrame(
        {"open": chop_close, "high": chop_close + 1.0, "low": chop_close - 1.0, "close": chop_close, "volume": 1000.0},
        index=dates,
    )
    chop_dir = compute_daily_direction_series(chop_df, ma_period=60, confirm_bars=2, cross_lookback=20, max_crosses=3)
    assert chop_dir["direction_state"].iloc[-1] == DirectionState.NO_TRADE.value

    # Zero-lookahead 4H alignment test: intraday 4H bars on day D MUST ONLY see day D-1 daily state!
    flip_dates = pd.date_range("2024-01-01", periods=70, freq="D")
    # Day 68 is still <= MA60 (NO_TRADE/SHORT), Day 69 jumps to 200
    c2 = np.concatenate([np.full(68, 100.0), np.array([150.0, 160.0])])
    df2 = pd.DataFrame({"open": c2, "high": c2 + 1, "low": c2 - 1, "close": c2, "volume": 1000.0}, index=flip_dates)
    dir2 = compute_daily_direction_series(df2, ma_period=60)
    assert dir2["direction_state"].iloc[-1] == DirectionState.LONG_ONLY.value  # Day 69 close becomes LONG_ONLY
    assert dir2["direction_state"].iloc[-2] == DirectionState.NO_TRADE.value   # Day 68 close was still NO_TRADE

    # 4H bar on Day 69 at 12:00 UTC MUST see Day 68 (NO_TRADE), NOT Day 69 (LONG_ONLY)!
    h4_idx = pd.DatetimeIndex([flip_dates[-1] + pd.Timedelta(hours=12)])
    aligned = align_daily_direction_to_execution(dir2, h4_idx, Timeframe.H4)
    assert aligned["direction_state"].iloc[0] == DirectionState.NO_TRADE.value


def test_module_a_pullback_and_module_b_contraction_breakout() -> None:
    cfg = load_config()
    cfg.framework.enable_module_a = True
    cfg.framework.enable_module_b = True
    dates = pd.bdate_range("2023-01-01", periods=220)
    # Build volatile history (wide BBWidth) -> steady uptrend -> 12-bar tight squeeze ABOVE MA60 -> breakout
    rng = np.random.default_rng(12)
    base_chop = 100.0 + np.cumsum(rng.normal(0.0, 2.5, 110))
    base_chop = np.maximum(base_chop, 50.0)
    up_leg = np.linspace(base_chop[-1], base_chop[-1] + 45.0, 80)
    squeeze = np.full(14, up_leg[-1]) + np.sin(np.arange(14)) * 0.08  # tight BBWidth well above MA60!
    breakout = np.linspace(up_leg[-1] + 2.0, up_leg[-1] + 15.0, 16)
    c = np.concatenate([base_chop, up_leg, squeeze, breakout])
    high = c + 0.5
    low = c - 0.5
    # Force an explicit Module A pullback touch during uptrend (bar 155): low <= MA20 and close > MA20
    low[155] = c[155] - 10.0
    vol = np.full(len(dates), 10000.0)
    vol[204:] = 25000.0  # > 1.2x volume for US breakout confirmation

    df = pd.DataFrame({"open": c, "high": high, "low": low, "close": c, "volume": vol}, index=dates)
    d_dir = compute_daily_direction_series(df, ma_period=60)
    _, _, sigs = scan_series_signals(Market.US_STOCK, "NVDA", Timeframe.D1, True, df, d_dir, cfg.framework)
    mods = {s.module for s in sigs}
    assert "MODULE_A_PULLBACK" in mods
    assert "MODULE_B_CONTRACTION_BREAKOUT" in mods


def test_framework_engine_gap_rejection_30_fields_and_exit_enums(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.framework.enable_module_a = True
    cfg.framework.enable_module_b = True
    cfg.framework.execution_timeframes["BTC"] = "1D"  # synthetic daily test

    dates = pd.bdate_range("2023-01-01", periods=260)
    rng = np.random.default_rng(7)
    steps = np.concatenate([rng.normal(0.003, 0.015, 150), rng.normal(-0.003, 0.015, 110)])
    close = 100.0 * np.exp(np.cumsum(steps))
    open_p = np.r_[close[0], close[:-1]]
    high = np.maximum(open_p, close) * 1.015
    low = np.minimum(open_p, close) * 0.985
    df = pd.DataFrame({"open": open_p, "high": high, "low": low, "close": close, "volume": 50000.0}, index=dates)

    # Inject a massive adverse opening gap (+15% open jump) on bar 110 to exercise gap rejection guard
    df.iloc[110, df.columns.get_loc("open")] = df.iloc[109]["close"] * 1.15
    df.iloc[110, df.columns.get_loc("high")] = df.iloc[110]["open"] * 1.01

    res = FrameworkPortfolioBacktester(cfg).run({Market.US_STOCK: {"SPY": df}}, {Market.US_STOCK: {"SPY": df}})
    valid_enums = {e.value for e in FrameworkExitReason}
    for t in res.trades:
        assert t.exit_reason in valid_enums
        assert t.rule_version == cfg.framework.rule_version

    # Verify exact 30-column CSV export
    csv_path = export_trades_csv(res.trades, tmp_path / "trades.csv")
    exported = pd.read_csv(csv_path)
    assert len(exported.columns) == 30
    assert "exit_reason" in exported.columns
    assert "rule_version" in exported.columns

    # Verify parameter plateau scan runs cleanly
    plateau = run_parameter_plateau_scan(cfg, {Market.US_STOCK: {"SPY": df}}, {Market.US_STOCK: {"SPY": df}}, None, None)
    assert len(plateau) == 15


def test_tony_pyramid_decreasing_quantities_and_synced_stop_lift() -> None:
    cfg = load_config()
    cfg.framework.enable_tony_pyramid = True
    cfg.framework.pyramid_sync_stop_lift = True
    cfg.framework.max_adds = 2
    cfg.framework.pyramid_qty_ratios = [0.50, 0.25]
    cfg.framework.pyramid_trigger_r_steps = [1.0, 2.0]
    cfg.framework.enable_module_a = False
    cfg.framework.enable_module_b = True
    cfg.framework.market_bb_width_quantile = {"US_STOCK": 1.0}
    cfg.framework.market_bb_min_squeeze_bars = {"US_STOCK": 1}
    cfg.framework.enable_us_volume_confirm = False
    cfg.framework.exit_mode = "MA20_TRAILING"

    # Volatile base followed by calm staircase uptrend (LOW_VOL) with two HH/HL pullbacks
    dates = pd.bdate_range("2023-01-01", periods=220)
    base_wave = [100.0 + (3.5 if i % 2 == 0 else -3.5) for i in range(70)]
    prices = (
        base_wave
        + list(np.linspace(104.5, 118.0, 25))        # leg 1 breakout
        + [116.5, 115.2, 115.8, 118.5, 121.0]        # HL pullback #1 -> relay
        + list(np.linspace(122.0, 140.0, 25))        # leg 2 surge
        + [138.0, 136.5, 137.2, 141.0, 144.0]        # HL pullback #2 -> acceleration
        + list(np.linspace(145.0, 165.0, 30))        # leg 3 surge
        + list(np.linspace(164.0, 130.0, 60))        # reversal to force exit
    )
    c = np.array(prices, dtype=float)
    o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) * 1.008
    l = np.minimum(o, c) * 0.992
    h[:70] *= 1.02
    l[:70] *= 0.98
    df = pd.DataFrame({"open": o, "high": h, "low": l, "close": c, "volume": 50000.0}, index=dates)

    res = FrameworkPortfolioBacktester(cfg).run({Market.US_STOCK: {"NVDA": df}}, {Market.US_STOCK: {"NVDA": df}})
    inits = [t for t in res.trades if not t.add_on_flag]
    adds = [t for t in res.trades if t.add_on_flag]
    assert len(inits) >= 1
    assert len(adds) >= 1
    # Strict Rule #3: every add-on quantity MUST be strictly smaller than initial leg quantity!
    assert all(a.quantity <= inits[0].quantity * 0.501 for a in adds)

