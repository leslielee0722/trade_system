"""Comprehensive M3 (T09, T10, T11, T12, T13) PIT dataset, parity, cost/margin, validation & archive tests."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import zipfile

import numpy as np
import pandas as pd
import pytest

from quant_system.backtest.cost_margin_model import (
    MarginRuleSnapshot,
    MarginTier,
    compute_cost_breakdown,
    evaluate_margin_stress_scenarios,
)
from quant_system.backtest.extended_archive import verify_bundle_offline, write_extended_bundle
from quant_system.backtest.market_validation import (
    block_bootstrap_expectancy_ci,
    evaluate_e1_concentration,
    evaluate_market_verdict,
    merge_trades_into_cycles,
)
from quant_system.backtest.pit_dataset import PITSeriesStore
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market
from quant_system.strategies.decision_kernel import (
    compare_decision_sets,
    decide_bar_portfolio,
    evaluate_intrabar_sl_tp,
)


def _bars(n: int = 200, end: str = "2026-12-22", base: float = 100.0, breakout: bool = False) -> pd.DataFrame:
    dates = pd.bdate_range(end=end, periods=n)
    if breakout:
        early = np.linspace(base * 0.65, base * 0.85, max(10, n - 80)) + np.sin(np.linspace(0, 20, max(10, n - 80))) * (base * 0.06)
        trend = np.linspace(base * 0.86, base * 0.99, 54)
        squeeze = np.full(25, base * 0.995) + np.sin(np.linspace(0, 4, 25)) * (base * 0.0008)
        close = np.concatenate([early, trend, squeeze, np.array([base * 1.06])])[-n:]
    else:
        close = np.linspace(base * 0.85, base, n)
    vol = np.full(n, 2_000_000.0)
    df = pd.DataFrame(
        {"open": close * 0.998, "high": close * 1.005, "low": close * 0.994, "close": close, "volume": vol, "turnover": close * vol},
        index=pd.DatetimeIndex(dates, name="timestamp"),
    )
    if breakout:
        df.iloc[-1, df.columns.get_loc("open")] = base * 0.995
        df.iloc[-1, df.columns.get_loc("low")] = base * 0.992
        df.iloc[-1, df.columns.get_loc("high")] = base * 1.062
        df.iloc[-1, df.columns.get_loc("close")] = base * 1.060
        df.iloc[-1, df.columns.get_loc("volume")] = 4_500_000.0
    return df


# --- T09: Point-in-Time Replay Dataset ---

def test_t09_pit_no_future_leakage_revisions_delisting_and_us_proxy_separation() -> None:
    store = PITSeriesStore(market=Market.US_STOCK, universe_mode="STATIC_REPRESENTATIVE")
    df_v1 = _bars(100, end="2026-12-18", base=140.0)
    df_v1["available_at_utc"] = [pd.Timestamp(d, tz="UTC") + pd.Timedelta(hours=21) for d in df_v1.index]
    store.ingest_snapshot(symbol="NVDA", df=df_v1, available_at_utc="2026-12-18T21:00:00Z", source=None, adjustment_mode="auto_adjust", quote_kind="STOCK_PROXY")

    as_of_dec18 = pd.Timestamp("2026-12-18T22:00:00Z")
    vis_before = store.visible_bars_as_of("NVDA", as_of_dec18)
    assert len(vis_before) == 100
    # Legacy unknown source MUST stay "UNKNOWN" (never backfilled!)
    assert (vis_before["source"] == "UNKNOWN").all()

    # Later retroactive split/qfq revision + future bars arrive on Dec 22 -> MUST NOT alter Dec 18 PIT slice!
    df_v2 = _bars(102, end="2026-12-22", base=70.0)  # 2-for-1 split revision!
    df_v2["available_at_utc"] = [pd.Timestamp(d, tz="UTC") + pd.Timedelta(hours=21) for d in df_v2.index]
    store.ingest_snapshot(symbol="NVDA", df=df_v2, available_at_utc="2026-12-22T21:00:00Z", source="yfinance", adjustment_mode="auto_adjust", quote_kind="STOCK_PROXY")

    vis_after = store.visible_bars_as_of("NVDA", as_of_dec18)
    pd.testing.assert_frame_equal(vis_before, vis_after)
    assert len(store.visible_bars_as_of("NVDA", "2026-12-22T22:00:00Z")) == 102

    # Delisting & US contract quote vs stock proxy separation
    store.listing_dates["NVDA"] = pd.Timestamp("2026-06-01")
    store.delisting_dates["DELIST"] = pd.Timestamp("2026-10-01")
    assert store.us_quote_classification("NVDA", "2026-05-01") == "PROXY_ONLY_PRE_LISTING"
    assert store.us_quote_classification("NVDA", "2026-12-18") == "PROXY_ONLY_NO_CONTRACT_QUOTE"
    store.contract_quotes["NVDA"] = df_v1
    assert store.us_quote_classification("NVDA", "2026-12-18") == "TRADABLE_CONTRACT"
    manifest = store.coverage_manifest(as_of_dec18)
    assert manifest["unknown_source_bars"] == 100


# --- T10: Shared Decision Kernel Parity & Intrabar Ambiguity ---

def test_t10_shared_decision_kernel_zero_diff_gap_cap_and_intrabar_paths() -> None:
    cfg = load_config("config/default.yaml")
    cfg.markets[Market.US_STOCK].enabled = True
    cfg.markets[Market.US_STOCK].max_open_positions = 1
    bars = {
        "NVDA": _bars(200, end="2026-12-22", base=140.0, breakout=True),
        "MSFT": _bars(200, end="2026-12-22", base=420.0, breakout=True),
        "SPY": _bars(200, end="2026-12-22", base=500.0, breakout=False),
    }

    # Identical inputs -> ZERO decision differences
    d1 = decide_bar_portfolio(
        config=cfg, market=Market.US_STOCK, visible_bars=bars, benchmark_bars=bars["SPY"],
        global_equity_base=500_000.0, free_cash_ccy=30_000.0,
    )
    d2 = decide_bar_portfolio(
        config=cfg, market=Market.US_STOCK, visible_bars=dict(reversed(list(bars.items()))), benchmark_bars=bars["SPY"],
        global_equity_base=500_000.0, free_cash_ccy=30_000.0,
    )
    assert compare_decision_sets(d1, d2) == []
    enters = [d for d in d1 if d.action == "ENTER"]
    blocked = [d for d in d1 if d.action == "BLOCKED"]
    assert len(enters) == 1 and len(blocked) == 1 and blocked[0].block_reason == "MARKET_SLOT_CAP"

    # Adverse opening gap > 0.5 ATR rejects entry cleanly
    nvda_close = float(bars["NVDA"]["close"].iloc[-1])
    d_gap = decide_bar_portfolio(
        config=cfg, market=Market.US_STOCK, visible_bars={"NVDA": bars["NVDA"]}, benchmark_bars=bars["SPY"],
        global_equity_base=500_000.0, free_cash_ccy=30_000.0,
        next_bar_opens={"NVDA": nvda_close * 1.15},
    )
    assert d_gap[0].action == "BLOCKED" and d_gap[0].block_reason == "EXCESSIVE_GAP"

    # Intrabar SL + TP both touched -> explicitly reports conservative (SL) vs alternative (TP)
    amb = evaluate_intrabar_sl_tp(
        direction=Direction.LONG, bar_open=100.0, bar_high=112.0, bar_low=94.0, stop_price=95.0, target_price=110.0
    )
    assert amb.both_touched is True
    assert amb.conservative_outcome == "STOP_LOSS" and amb.conservative_fill == 95.0
    assert amb.alternative_outcome == "TAKE_PROFIT" and amb.alternative_fill == 110.0


# --- T11: Explicit Cost Breakdown & 6-Path Tiered Margin Stress ---

def test_t11_cost_breakdown_and_tiered_margin_stress_indeterminate_missing() -> None:
    cb = compute_cost_breakdown(
        symbol="BTC/USDT", direction="LONG", currency="USDT", base_currency="CNY", fx_rate="7.2",
        signal_price="50000", first_executable_quote="50010", simulated_fill_price="50040",
        quantity="10", contract_multiplier="0.01", commission_rate="0.0005", funding_cost_ccy="1.25",
    )
    # Slippage = (50040 - 50010) * 10 * 0.01 = 3.0 USDT; Comm = 5004 * 0.0005 = 2.502 USDT; Funding = 1.25 USDT
    assert cb.embedded_slippage_ccy == Decimal("3.00")
    assert cb.explicit_commission_ccy == Decimal("2.502000")
    assert cb.total_explicit_costs_ccy == Decimal("3.752000")
    assert cb.total_all_in_costs_base == Decimal("6.752000") * Decimal("7.2")

    rule = MarginRuleSnapshot(
        inst_id="BTC-USDT-SWAP", effective_date="2026-12-23", account_mode="isolated",
        contract_multiplier=0.01, taker_fee_rate=0.0005,
        tiers=(MarginTier(50_000.0, 0.004, 15.0), MarginTier(500_000.0, 0.01, 10.0)),
    )
    stress = evaluate_margin_stress_scenarios(
        rule=rule,
        positions=[{"inst_id": "BTC-USDT-SWAP", "direction": "LONG", "quantity": 100, "entry_price": 50_000.0, "margin_usd": 5_000.0}],
        equity_usd=5_000.0,
        price_bars=[
            {"time": "2026-12-20", "open": 49_500.0, "high": 50_200.0, "low": 44_000.0},
            {"time": "2026-12-21", "missing_quote": True},
        ],
        stop_loss_prices={"BTC-USDT-SWAP": 48_000.0},
    )
    assert stress["normal_stop"]["breach_points"] == 0
    assert stress["stop_failed"]["breach_points"] == 1
    assert stress["stop_failed"]["first_breach_time"] == "2026-12-20"
    assert stress["missing_quote"]["indeterminate_points"] == 1  # Missing quote NEVER counted as safe!


# --- T12: Cycle-Merged Concentration E1, Block Bootstrap CI & Market Verdicts ---

def test_t12_cycle_merge_concentration_block_bootstrap_and_verdicts() -> None:
    # Overlapping initial + add-on legs merge into 1 cycle; negative net PnL marks concentration N/A & FAIL
    trades = [
        {"asset_class": "US_STOCK", "symbol": "NVDA", "direction": "LONG", "entry_time": "2026-01-02", "exit_time": "2026-02-10", "entry_price": 100, "initial_stop": 95, "quantity": 10, "realized_pnl": -60.0, "add_on_flag": False},
        {"asset_class": "US_STOCK", "symbol": "NVDA", "direction": "LONG", "entry_time": "2026-01-15", "exit_time": "2026-02-10", "entry_price": 108, "initial_stop": 100, "quantity": 5, "realized_pnl": -40.0, "add_on_flag": True},
    ]
    cycles = merge_trades_into_cycles(trades)
    assert len(cycles) == 1 and cycles[0].legs_count == 2 and cycles[0].has_addon is True
    e1_neg = evaluate_e1_concentration(cycles, unrealized_pnl_base=150.0)
    assert e1_neg["applicable"] is False and e1_neg["passed"] is False

    # Healthy 35-cycle market passes E1 & block bootstrap CI -> CONTINUE_SHADOW
    good_trades = [
        {
            "asset_class": "BTC", "symbol": "BTC/USDT", "direction": "LONG",
            "entry_time": f"{2023 + (i // 12)}-{(i % 12) + 1:02d}-01", "exit_time": f"{2023 + (i // 12)}-{(i % 12) + 1:02d}-10",
            "entry_price": 50000, "initial_stop": 49000, "quantity": 1,
            "realized_pnl": 1800.0 if i % 2 == 0 else -700.0, "add_on_flag": False,
        }
        for i in range(36)
    ]
    good_cycles = merge_trades_into_cycles(good_trades)
    verdict = evaluate_market_verdict(market="BTC", cycles=good_cycles, stress_2x_net_pnl=10_000.0, min_cycles=30, seed=42)
    assert verdict["verdict"] == "CONTINUE_SHADOW"
    assert verdict["expectancy_ci"]["ci95_lower_positive"] is True

    # Deterministic block bootstrap with fixed seed
    ci1 = block_bootstrap_expectancy_ci([c.r_multiple for c in good_cycles], seed=7)
    ci2 = block_bootstrap_expectancy_ci([c.r_multiple for c in good_cycles], seed=7)
    assert ci1 == ci2


# --- T13: Extended Offline Reproducibility Bundle + Legacy v2.9 Compatibility ---

def test_t13_extended_bundle_roundtrip_corruption_and_legacy_replay(tmp_path: Path) -> None:
    bundle = tmp_path / "ext_bundle.zip"
    write_extended_bundle(
        output_zip=bundle,
        run_id="RUN-20261223-001",
        rule_version="v2.8-execution",
        config_hash="fb03ac7a636e",
        seed=42,
        universe_manifest={"A_SHARE": {"count": 10}},
        market_validations={"BTC": {"verdict": "CONTINUE_SHADOW"}},
        decisions=[{"symbol": "BTC/USDT", "action": "ENTER"}],
        trades=[{"trade_id": "T1", "pnl": 100.0}],
    )
    ok = verify_bundle_offline(bundle)
    assert ok["verified"] is True and ok["bundle_format"] == "v3.0-extended" and ok["trades_count"] == 1

    # Tamper trades.json -> MUST fail checksum verification!
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(bundle, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "trades.json":
                data = b'[{"trade_id": "T1", "pnl": 999999.0}]'
            zout.writestr(item, data)
    bad = verify_bundle_offline(tampered)
    assert bad["verified"] is False and "trades.json" in bad["corrupted_files"]

    # Legacy v2.9 replay.zip still verifies cleanly if present!
    legacy_zip = Path("reports/release_eb85e49/replay.zip")
    if legacy_zip.exists():
        leg = verify_bundle_offline(legacy_zip)
        assert leg["verified"] is True and leg["bundle_format"] == "v2.9-legacy" and leg["trades"] == 92


def test_v3_candidate_per_market_exit_and_frozen_v28_hash() -> None:
    from quant_system.core.config import load_config
    from quant_system.core.models import Market

    c28 = load_config("config/v2.8_frozen.yaml")
    assert c28.config_hash() == "fb03ac7a636e"
    assert c28.framework.exit_mode_for(Market.A_SHARE) == "MA20_TRAILING"
    assert c28.framework.exit_mode_for(Market.BTC) == "MA20_TRAILING"

    c31 = load_config("config/v3.1_four_market_frozen.yaml")
    assert c31.framework.rule_version == "v3.1-four-market"
    assert len(c31.markets[Market.US_STOCK].universe.all_symbols) == 60
    assert c31.markets[Market.COMMODITY].enabled is False
    assert len(c31.markets[Market.COMMODITY].universe.all_symbols) == 8

    c_prod = load_config("config/default.yaml")
    assert c_prod.system.environment == "paper"
    assert c_prod.framework.rule_version == "v3.2-okx-rolling"
    assert c_prod.framework.max_positions_per_industry == 3
    assert c_prod.framework.enforce_cn_limit_locks is True
    assert c_prod.framework.per_market_dd_throttle is True
    assert c_prod.framework.per_market_independent_sizing is True
    assert c_prod.framework.enable_pyramiding is True
    assert c_prod.framework.pyramid_requires_breakeven is False
    assert c_prod.framework.pyramid_count_full_cycle is True
    assert c_prod.framework.exit_mode_for(Market.A_SHARE) == "MA20_TRAILING"
    assert c_prod.framework.exit_mode_for(Market.BTC) == "MA20_TRAILING"
    assert c_prod.framework.breakeven_trigger_r_for(Market.BTC) == 2.5
    assert c_prod.markets[Market.A_SHARE].max_open_positions == 10
    assert c_prod.markets[Market.BTC].max_leverage == 3.0
    assert c_prod.markets[Market.US_STOCK].enabled is True
    assert c_prod.markets[Market.US_STOCK].allow_short is False
    assert len(c_prod.markets[Market.US_STOCK].universe.all_symbols) == 69
    assert c_prod.markets[Market.COMMODITY].enabled is True
    assert c_prod.markets[Market.COMMODITY].allow_short is False
    assert len(c_prod.markets[Market.COMMODITY].universe.all_symbols) == 7

    c30 = load_config("config/v3_candidate.yaml")
    assert c30.system.environment == "research"
    assert c30.framework.rule_version == "v3.0-candidate"
    assert c30.framework.per_market_dd_throttle is True
    with pytest.raises(ValueError, match="research"):
        c30.assert_exchange_allowed(simulated=True)
