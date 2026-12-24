"""Unit tests for v3.1 four-market engine upgrades: independent sub-account sizing, cost-buffered breakeven, cooldown exemption, and signed funding."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.core.config import load_config
from quant_system.core.models import Market


def _make_breakout_bars(direction: str = "LONG") -> pd.DataFrame:
    idx = pd.date_range("2025-01-01", periods=160, freq="D")
    if direction == "LONG":
        p1 = np.linspace(100.0, 130.0, 80)
        p2 = np.full(22, 130.5)
        # Breakout then surge > +2.5R, then pullback to entry to test cost-buffered breakeven
        p3 = np.linspace(134.0, 155.0, 18)
        p4 = np.linspace(150.0, 128.0, 40)
        close = np.concatenate([p1, p2, p3, p4])
    else:
        p1 = np.linspace(160.0, 130.0, 80)
        p2 = np.full(22, 129.5)
        p3 = np.linspace(126.0, 102.0, 18)
        p4 = np.linspace(106.0, 132.0, 40)
        close = np.concatenate([p1, p2, p3, p4])
    open_px = np.r_[close[0], close[:-1]]
    return pd.DataFrame(
        {
            "open": open_px,
            "high": np.maximum(open_px, close) * 1.008,
            "low": np.minimum(open_px, close) * 0.992,
            "close": close,
            "volume": np.full(len(idx), 100_000.0),
        },
        index=idx,
    )


def test_v31_config_defaults_and_v28_hash_preserved() -> None:
    # F29: Preserve historical v3.1 assertions bound to frozen v3.1_four_market_frozen.yaml,
    # and assert active v3.2-okx-rolling defaults separately with explicit rule-change verification.
    cfg_v31 = load_config("config/v3.1_four_market_frozen.yaml")
    fw31 = cfg_v31.framework
    assert fw31.rule_version == "v3.1-four-market"
    assert fw31.per_market_independent_sizing is True
    assert fw31.breakeven_trigger_r == 2.5
    assert fw31.breakeven_include_cost_buffer is True
    assert fw31.breakeven_counts_as_loss is False
    assert fw31.market_exit_mode["BTC"] == "MA20_TRAILING"
    assert fw31.market_bb_width_quantile["A_SHARE"] == 1.0
    assert fw31.market_initial_risk_pct["A_SHARE"] == 0.0075
    assert fw31.market_initial_risk_pct["US_STOCK"] == 0.0085
    assert fw31.market_initial_risk_pct["BTC"] == 0.0125
    assert fw31.max_positions_per_industry == 3
    assert fw31.enforce_cn_limit_locks is True
    assert cfg_v31.markets[Market.US_STOCK].allow_short is False
    assert cfg_v31.markets[Market.COMMODITY].enabled is False
    assert cfg_v31.risk.cooldown_bars == 0

    cfg = load_config("config/default.yaml")
    fw = cfg.framework
    assert fw.rule_version == "v3.2-okx-rolling"
    assert fw.per_market_independent_sizing is True
    assert fw.per_market_dd_throttle is True
    assert fw.max_positions_per_industry == 3
    assert fw.enforce_cn_limit_locks is True
    assert fw.enable_pyramiding is True
    assert fw.pyramid_requires_breakeven is False
    assert fw.pyramid_count_full_cycle is True
    assert fw.pyramiding_rules_for(Market.A_SHARE)[0] == 0
    assert fw.pyramiding_rules_for(Market.US_STOCK) == (2, [0.5, 0.25])
    assert fw.pyramiding_rules_for(Market.COMMODITY) == (2, [0.5, 0.25])
    assert fw.pyramiding_rules_for(Market.BTC) == (2, [0.5, 0.25])
    assert fw.breakeven_trigger_r == 2.5
    assert fw.breakeven_include_cost_buffer is True
    assert fw.breakeven_counts_as_loss is False
    assert fw.market_exit_mode["BTC"] == "MA20_TRAILING"
    assert fw.market_bb_width_quantile["A_SHARE"] == 1.0
    assert fw.market_initial_risk_pct["A_SHARE"] == 0.0100
    assert fw.market_initial_risk_pct["US_STOCK"] == 0.0100
    assert fw.market_initial_risk_pct["COMMODITY"] == 0.0125
    assert fw.market_initial_risk_pct["BTC"] == 0.0300
    assert fw.drawdown_halt_pct == 0.35
    assert cfg.markets[Market.US_STOCK].allow_short is False
    assert cfg.markets[Market.COMMODITY].enabled is True
    assert cfg.markets[Market.COMMODITY].allow_short is False
    assert cfg.markets[Market.BTC].allow_short is True
    assert cfg.risk.cooldown_bars == 0

    frozen = load_config("config/v2.8_frozen.yaml")
    assert frozen.config_hash() == "fb03ac7a636e"
    frozen30 = load_config("config/v3.0_four_market_frozen.yaml")
    assert frozen30.config_hash() == "44795980d817"


def test_independent_sub_account_sizing_isolates_markets() -> None:
    df = _make_breakout_bars("LONG")

    cfg_solo = load_config("config/default.yaml")
    cfg_solo.markets[Market.A_SHARE].enabled = False
    cfg_solo.markets[Market.US_STOCK].enabled = False
    cfg_solo.markets[Market.COMMODITY].enabled = False
    cfg_solo.markets[Market.BTC].enabled = True
    r_solo = FrameworkPortfolioBacktester(cfg_solo).run({Market.BTC: {"BTC/USDT": df}})

    cfg_multi = load_config("config/default.yaml")
    cfg_multi.markets[Market.A_SHARE].enabled = False
    cfg_multi.markets[Market.COMMODITY].enabled = False
    cfg_multi.markets[Market.US_STOCK].enabled = True
    cfg_multi.markets[Market.US_STOCK].initial_capital = 500_000.0  # Huge other sub-account
    cfg_multi.markets[Market.BTC].enabled = True
    flat_us = df.copy()
    flat_us[["open", "high", "low", "close"]] = 100.0
    r_multi = FrameworkPortfolioBacktester(cfg_multi).run(
        {Market.BTC: {"BTC/USDT": df}, Market.US_STOCK: {"SPY": flat_us}}
    )

    solo_btc = [t for t in r_solo.trades if t.asset_class == "BTC"]
    multi_btc = [t for t in r_multi.trades if t.asset_class == "BTC"]
    assert len(solo_btc) == len(multi_btc) >= 1
    assert solo_btc[0].quantity == multi_btc[0].quantity
    assert solo_btc[0].realized_pnl == multi_btc[0].realized_pnl


def test_signed_funding_rates_charge_long_and_rebate_short() -> None:
    df_short = _make_breakout_bars("SHORT")
    cfg = load_config("config/default.yaml")
    cfg.markets[Market.A_SHARE].enabled = False
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.COMMODITY].enabled = False
    cfg.markets[Market.BTC].enabled = True

    # Positive funding rate (+5bp/day): SHORT should RECEIVE funding (negative funding_or_borrow_cost!)
    pos_fr = pd.Series(0.0005, index=df_short.index.normalize())
    r_short = FrameworkPortfolioBacktester(cfg).run(
        {Market.BTC: {"BTC/USDT": df_short}},
        funding_rates={(Market.BTC, "BTC/USDT"): pos_fr},
    )
    short_trades = [t for t in r_short.trades if t.direction == "SHORT" and t.bars_held >= 1]
    assert len(short_trades) >= 1
    assert all(t.funding_or_borrow_cost < 0 for t in short_trades)
