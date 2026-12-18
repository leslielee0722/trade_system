"""Tests for 3-tier conviction scoring, 2-phase risk lifecycle, 5x leverage caps, cooldown, vault, and screener."""

from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd

from quant_system.core.config import load_config
from quant_system.core.models import (
    ConvictionScore,
    ConvictionTier,
    Direction,
    ExitReason,
    Market,
    MarketRegime,
    PolicyStance,
    Position,
    PositionStage,
    RegimeState,
    Signal,
    Timeframe,
    Tranche,
)
from quant_system.data.screener import FundamentalScreener, SecurityMeta
from quant_system.risk.guardrails import RiskGuardrails
from quant_system.risk.lifecycle import PositionLifecycleManager
from quant_system.risk.sizer import VolatilityPositionSizer
from quant_system.risk.vault import ProfitVault
from quant_system.scoring.conviction import ConvictionScorer


def _bull_regime(market: Market = Market.BTC, er: float = 0.55) -> RegimeState:
    return RegimeState(
        timestamp=datetime(2024, 1, 15),
        market=market,
        regime=MarketRegime.BULL,
        weekly_above_ma20=True,
        dow_trend="UP",
        efficiency_ratio=er,
        adx=32.0,
        deviation_200d=0.12,
        valuation_size_mult=1.0,
        macro_score=0.6,
        policy_stance=PolicyStance.TAILWIND,
    )


def test_conviction_scorer_distinguishes_tiers() -> None:
    cfg = load_config()
    scorer = ConvictionScorer(cfg.scoring)

    strong_sig = Signal(
        timestamp=datetime(2024, 1, 15),
        market=Market.BTC,
        symbol="BTC/USDT",
        strategy_name="s1_consolidation_breakout",
        direction=Direction.LONG,
        timeframe=Timeframe.D1,
        entry_price=50000.0,
        stop_price=48000.0,
        pattern_quality=0.90,
        expected_rr=5.5,
    )
    high_score = scorer.score(
        strong_sig,
        _bull_regime(Market.BTC, er=0.55),
        relative_strength=0.90,
        confluence_strategies=["s1_consolidation_breakout", "s2_vegas_tunnel"],
    )
    assert high_score.tier == ConvictionTier.HIGH
    assert high_score.total >= 80.0

    weak_sig = Signal(
        timestamp=datetime(2024, 1, 15),
        market=Market.BTC,
        symbol="BTC/USDT",
        strategy_name="s1_consolidation_breakout",
        direction=Direction.LONG,
        timeframe=Timeframe.D1,
        entry_price=50000.0,
        stop_price=45000.0,
        pattern_quality=0.25,
        expected_rr=1.5,
    )
    weak_regime = _bull_regime(Market.BTC, er=0.10)
    weak_regime.macro_score = -0.8
    weak_regime.policy_stance = PolicyStance.HEADWIND
    weak_regime.valuation_size_mult = 0.6
    low_score = scorer.score(weak_sig, weak_regime, relative_strength=0.15)
    assert low_score.tier == ConvictionTier.LOW
    assert low_score.total < 60.0


def test_sizer_forbids_averaging_down_and_enforces_leverage_decay() -> None:
    cfg = load_config()
    sizer = VolatilityPositionSizer(cfg.risk, cfg.scoring)
    btc_cfg = cfg.markets[Market.BTC]
    a_cfg = cfg.markets[Market.A_SHARE]

    # A-share strictly <= 1x
    a_plan = sizer.size_initial_entry(
        a_cfg, ConvictionTier.HIGH, Direction.LONG, 100.0, 96.0, 200000.0, 200000.0, 200000.0, _bull_regime(Market.A_SHARE)
    )
    assert a_plan.approved and a_plan.leverage <= 1.0

    # BitKing equity-tiered leverage decay (10x -> 5x -> 3x -> 1x)
    assert sizer.equity_leverage_cap(15000.0, 15000.0, 10.0) == 10.0
    assert sizer.equity_leverage_cap(50000.0, 15000.0, 10.0) == 5.0
    assert sizer.equity_leverage_cap(160000.0, 15000.0, 10.0) == 3.0
    assert sizer.equity_leverage_cap(500000.0, 15000.0, 10.0) == 1.0

    # Build a HIGH tier position
    pos = Position(
        position_id="BTC-1",
        market=Market.BTC,
        symbol="BTC/USDT",
        direction=Direction.LONG,
        timeframe=Timeframe.D1,
        strategy_name="s1",
        conviction=ConvictionScore(total=88.0, tier=ConvictionTier.HIGH),
        stage=PositionStage.PROBE,
        entry_time=datetime(2024, 1, 1),
        avg_entry_price=50000.0,
        quantity=0.10,
        initial_quantity=0.10,
        notional=5000.0,
        margin_used=3000.0,
        leverage=5000.0 / 3000.0,
        stop_price=48000.0,
        initial_stop_price=48000.0,
        highest_price=50000.0,
        lowest_price=50000.0,
        entry_atr=1500.0,
        tranches=[Tranche(datetime(2024, 1, 1), 50000.0, 0.10, 5000.0, 3000.0, 48000.0)],
    )

    # STRICT CONSTITUTION: pyramiding MUST be rejected when losing (49000 < 50000)
    bad_add = sizer.size_pyramiding_add(pos, btc_cfg, 49000.0, 47000.0, 15000.0, 12000.0, 15000.0)
    assert not bad_add.approved

    # Approved when in profit >= 1 ATR (52500 > 50000 + 1500) and <= 1.0x initial quantity
    good_add = sizer.size_pyramiding_add(pos, btc_cfg, 52500.0, 50500.0, 15000.0, 12000.0, 15000.0)
    assert good_add.approved
    assert good_add.quantity <= pos.initial_quantity + 1e-9
    assert good_add.leverage <= 10.0


def test_lifecycle_three_day_rule_breakeven_and_climax_trim() -> None:
    cfg = load_config()
    cfg.risk.enable_three_day_rule = True
    cfg.risk.enable_climax_exit = True
    lm = PositionLifecycleManager(cfg.risk)

    def _new_pos() -> Position:
        return Position(
            position_id="P1",
            market=Market.US_STOCK,
            symbol="NVDA",
            direction=Direction.LONG,
            timeframe=Timeframe.D1,
            strategy_name="s1",
            conviction=ConvictionScore(total=85.0, tier=ConvictionTier.HIGH),
            stage=PositionStage.PROBE,
            entry_time=datetime(2024, 1, 1),
            avg_entry_price=100.0,
            quantity=10.0,
            initial_quantity=10.0,
            notional=1000.0,
            margin_used=1000.0,
            leverage=1.0,
            stop_price=95.0,
            initial_stop_price=95.0,
            highest_price=100.0,
            lowest_price=100.0,
            entry_atr=2.0,
        )

    # Test 3-day unprofitable exit during PROBE
    p1 = _new_pos()
    for _ in range(2):
        d = lm.evaluate_bar(p1, 99.5, 100.2, 98.5, 99.0, 2.0, 99.0, False, False)
        assert d.action == "HOLD"
    d3 = lm.evaluate_bar(p1, 99.0, 99.5, 98.0, 99.2, 2.0, 99.0, False, False)
    assert d3.action == "EXIT_ALL"
    assert d3.exit_reason == ExitReason.THREE_DAY_RULE

    # Test Tony's Break-even promotion & Climax partial trim
    p2 = _new_pos()
    # Jump +3 ATR (> 1.2 ATR breakeven trigger)
    d_be = lm.evaluate_bar(p2, 101.0, 107.0, 100.5, 106.0, 2.0, 102.0, False, False)
    assert d_be.action == "HOLD"
    assert p2.breakeven_activated
    assert p2.stage == PositionStage.CONFIRMED
    assert p2.stop_price > 100.0

    # Climax acceleration bar -> trims 40% and tightens stop
    d_climax = lm.evaluate_bar(p2, 110.0, 125.0, 109.0, 124.0, 2.5, 108.0, True, False)
    assert d_climax.action == "PARTIAL_TRIM"
    assert d_climax.exit_reason == ExitReason.CLIMAX_PARTIAL
    assert abs(d_climax.trim_ratio - cfg.risk.climax_trim_ratio) < 1e-9
    assert p2.stage == PositionStage.CLIMAX_TRIMMED
    assert p2.stop_price >= 125.0 - cfg.risk.climax_tight_atr_mult * 2.5 - 1e-6


def test_guardrails_cooldown_and_profit_vault_and_screener() -> None:
    cfg = load_config()
    gr = RiskGuardrails(cfg.risk)
    assert gr.can_open_new_position()
    gr.record_trade_outcome(-100.0)
    gr.record_trade_outcome(-100.0)
    assert gr.can_open_new_position()
    gr.record_trade_outcome(-100.0)  # 3rd consecutive loss!
    assert not gr.can_open_new_position()
    assert gr.cooldown_triggers == 1
    for _ in range(cfg.risk.cooldown_bars):
        gr.on_new_bar()
    assert gr.can_open_new_position()

    # Profit Vault '提半留半'
    vault = ProfitVault(cfg.risk, initial_capital=100_000.0)
    skimmed = vault.try_skim(datetime(2024, 6, 1), active_equity=160_000.0, free_cash=160_000.0)
    assert abs(skimmed - 30_000.0) < 1e-6  # 50% of 60,000 gain locked
    assert abs(vault.locked_balance - 30_000.0) < 1e-6

    # Fundamental Screener blocks ST & penny junk stocks
    screener = FundamentalScreener(cfg.screener)
    st_res = screener.evaluate(SecurityMeta(symbol="000001.SZ", market=Market.A_SHARE, is_st=True))
    assert not st_res.passed

    penny_df = pd.DataFrame(
        {"open": [2.0] * 25, "high": [2.2] * 25, "low": [1.9] * 25, "close": [2.1] * 25, "volume": [1e6] * 25, "turnover": [2.1e6] * 25},
        index=pd.bdate_range("2024-01-01", periods=25),
    )
    us_res = screener.evaluate(SecurityMeta(symbol="JUNK", market=Market.US_STOCK, roe=0.01), ohlcv=penny_df)
    assert not us_res.passed
