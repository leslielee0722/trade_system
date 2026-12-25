"""Comprehensive tests for TonyCanonicalStrategy, strict 4:2:1 ledger lock, and SL-replace failure freeze."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quant_system.core.config import load_config
from quant_system.core.models import ConvictionTier, Direction, Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.execution.base import OrderAck
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scanner import LiveSignalScanner
from quant_system.regime.ma60_filter import compute_daily_direction_series
from quant_system.strategies.framework_modules import scan_series_signals
from quant_system.strategies.tony_canonical import (
    TonyCanonicalStrategy,
    can_add_on,
    pyramid_quantity,
    size_trial_position,
)


def _ohlcv(close: np.ndarray) -> pd.DataFrame:
    index = pd.bdate_range("2023-01-02", periods=len(close))
    open_ = np.r_[close[0], close[:-1]]
    return pd.DataFrame(
        {
            "open": open_,
            "high": np.maximum(open_, close) + 1.0,
            "low": np.maximum(0.01, np.minimum(open_, close) - 1.0),
            "close": close,
            "volume": 1000.0,
        },
        index=index,
    )


def test_canonical_mode_uses_unfiltered_breakout_and_tags_setup_type() -> None:
    cfg = load_config("config/tony_canonical.yaml")
    close = np.r_[np.linspace(100.0, 120.0, 80), np.linspace(125.0, 150.0, 20)]
    df = _ohlcv(close)
    daily_dir = compute_daily_direction_series(df, ma_period=60)
    _, _, signals = scan_series_signals(
        Market.BTC,
        "BTC/USDT",
        Timeframe.D1,
        True,
        df,
        daily_dir,
        cfg.framework,
    )
    assert signals
    assert all(signal.module == "TONY_CANONICAL" for signal in signals)
    assert all(signal.direction == Direction.LONG for signal in signals)
    assert any(signal.setup_type == "BREAKOUT" for signal in signals)


def test_tony_three_state_trend_structural_stop_buffer_and_max_stop_filter() -> None:
    # 3-state MA20 trend with chop guard
    assert TonyCanonicalStrategy.trend_state(105.0, 100.0, ma_crosses_10=1, max_crosses_10=4) == "TREND_LONG"
    assert TonyCanonicalStrategy.trend_state(95.0, 100.0, ma_crosses_10=1, max_crosses_10=4) == "TREND_SHORT"
    assert TonyCanonicalStrategy.trend_state(100.0, 100.0, ma_crosses_10=0, max_crosses_10=4) == "NO_TRADE"
    assert TonyCanonicalStrategy.trend_state(105.0, 100.0, ma_crosses_10=4, max_crosses_10=4) == "NO_TRADE"

    # Structural stop includes 0.10 ATR noise buffer
    sl_long = TonyCanonicalStrategy.initial_stop(Direction.LONG, 98.0, 102.0, atr_v=2.0, buffer_atr=0.10)
    assert sl_long == pytest.approx(97.8)
    sl_short = TonyCanonicalStrategy.initial_stop(Direction.SHORT, 98.0, 102.0, atr_v=2.0, buffer_atr=0.10)
    assert sl_short == pytest.approx(102.2)

    # Rejects excessively wide structural stop (> 3.0 ATR)
    assert TonyCanonicalStrategy.validate_stop_distance(100.0, 95.0, atr_v=2.0, max_stop_atr=3.0)
    assert not TonyCanonicalStrategy.validate_stop_distance(100.0, 92.0, atr_v=2.0, max_stop_atr=3.0)

    # Consistent trend MA exit
    assert TonyCanonicalStrategy.exit_signal(Direction.LONG, 99.0, 100.0)
    assert not TonyCanonicalStrategy.exit_signal(Direction.LONG, 101.0, 100.0)
    assert TonyCanonicalStrategy.exit_signal(Direction.SHORT, 101.0, 100.0)


def test_canonical_trial_sizing_and_multi_condition_can_add_on() -> None:
    sized_no_fee = size_trial_position(100_000.0, 100.0, 95.0)
    sized_with_fee = size_trial_position(100_000.0, 100.0, 95.0, commission_rate=0.0005, slippage_bps=5.0)
    assert sized_no_fee.margin <= 10_000.0 + 1e-9
    assert sized_no_fee.worst_case_loss <= 5_000.0 + 1e-9
    assert sized_with_fee.quantity < sized_no_fee.quantity  # friction properly tightens position size

    assert can_add_on(entry_price=100.0, mark_price=105.0, direction="LONG", current_r=1.2, min_required_r=1.0)
    assert not can_add_on(entry_price=100.0, mark_price=99.0, direction="LONG")
    assert not can_add_on(entry_price=100.0, mark_price=101.0, direction="LONG", current_r=0.2, min_required_r=1.0)
    assert not can_add_on(entry_price=100.0, mark_price=105.0, direction="LONG", current_r=1.5, stop_is_breakeven=False)
    assert not can_add_on(entry_price=100.0, mark_price=105.0, direction="LONG", current_r=1.5, volatility_allowed=False)

    assert pyramid_quantity(100.0, 0) == 50.0
    assert pyramid_quantity(100.0, 1) == 25.0
    assert pyramid_quantity(100.0, 2) == 0.0


def test_ledger_enforces_strict_4_2_1_pyramid_ratios_across_all_adds(tmp_path: Path) -> None:
    cfg = load_config("config/v2.8_frozen.yaml")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)

    pos = ledger.open_manual_position(
        Market.BTC, "BTC/USDT", Direction.LONG, 80000.0, 0.10, 76000.0, leverage=2.0, conviction_tier=ConvictionTier.HIGH
    )
    # Add #1: <= 50% (0.05) allowed, 0.06 rejected
    with pytest.raises(ValueError, match="0.50x"):
        ledger.pyramid_add_position(pos["position_id"], add_price=85000.0, add_quantity=0.06)
    p1 = ledger.pyramid_add_position(pos["position_id"], add_price=85000.0, add_quantity=0.05, new_stop_price=81700.0)
    assert p1["adds_count"] == 1
    assert p1["quantity"] == pytest.approx(0.15)

    # Add #2: MUST enforce <= 25% (0.025) — attempting 50% (0.05) again MUST fail!
    with pytest.raises(ValueError, match="0.25x"):
        ledger.pyramid_add_position(pos["position_id"], add_price=90000.0, add_quantity=0.05)
    p2 = ledger.pyramid_add_position(pos["position_id"], add_price=90000.0, add_quantity=0.025, new_stop_price=84000.0)
    assert p2["adds_count"] == 2
    assert p2["quantity"] == pytest.approx(0.175)  # 0.10 : 0.05 : 0.025 == 4 : 2 : 1

    # Add #3: strictly rejected (max_adds = 2)
    with pytest.raises(ValueError, match="最大加仓次数"):
        ledger.pyramid_add_position(pos["position_id"], add_price=95000.0, add_quantity=0.01)


def test_tony_safe_paper_config_loads_safely() -> None:
    cfg = load_config("config/tony_safe_paper.yaml")
    assert cfg.framework.tony_canonical_mode is True
    assert cfg.framework.initial_risk_pct == pytest.approx(0.0045)
    assert cfg.framework.max_portfolio_risk_pct == pytest.approx(0.03)
    assert cfg.framework.drawdown_halt_pct == pytest.approx(0.15)
    assert cfg.framework.enable_time_stop is False


class _FailingSLOKXAdapter(OKXExecutionAdapter):
    def __init__(self) -> None:
        super().__init__(OKXCredentials("key123456", "sec", "pass", simulated=True))

    def get_account_balance(self) -> dict:
        return {"total_eq_usd": 10000.0, "adj_eq_usd": 10000.0, "imr_usd": 1000.0, "mmr_usd": 50.0, "details": []}

    def get_open_positions(self) -> list[dict]:
        return [
            {
                "inst_id": "BTC-USDT-SWAP",
                "inst_type": "SWAP",
                "direction": "LONG",
                "pos_side": "long",
                "quantity": 10.0,
                "avg_price": 100.0,
                "mark_price": 135.0,
                "leverage": 2.0,
                "margin_usd": 500.0,
                "unrealized_pnl": 35.0,
                "mgn_mode": "cross",
            }
        ]

    def discover_instruments(self, watchlist=None) -> dict:
        return {
            "spot_count": 1,
            "swap_count": 1,
            "mapped_watchlist": [{"symbol": "BTC/USDT", "market": "BTC", "swap_inst_id": "BTC-USDT-SWAP", "spot_inst_id": "BTC-USDT", "tradable_on_okx": True}],
        }

    def get_instrument_spec(self, inst_id: str) -> dict[str, float]:
        return {"ct_val": 0.01, "lot_sz": 0.01, "min_sz": 0.01, "tick_sz": 0.1}

    def place_confirmed_order(self, **kwargs) -> OrderAck:
        return OrderAck(order_id="OKX-ADD-1", status="SUBMITTED", message="ok")

    def get_order_detail(self, inst_id: str, ord_id: str | None = None, cl_ord_id: str | None = None) -> dict:
        return {"order_id": ord_id or "OKX-ADD-1", "cl_ord_id": cl_ord_id or "", "state": "filled", "avg_px": 135.0, "acc_fill_sz": 5.0, "fee": 0.1}

    def get_pending_algo_orders(self, inst_id=None):
        return [{"instId": "BTC-USDT-SWAP", "sz": "10", "posSide": "long", "tdMode": "cross",
                 "state": "live", "ordType": "conditional", "side": "sell", "algoId": "sl", "slTriggerPx": "100"}]

    def replace_position_stop_loss(self, **kwargs) -> dict:
        raise RuntimeError("OKX algo endpoint timeout 50011")


def test_okx_sl_replace_failure_freezes_auto_trading_and_triggers_kill_switch(tmp_path: Path) -> None:
    cfg = load_config("config/v2.8_frozen.yaml")
    cfg.framework.execution_timeframes["BTC"] = "1D"
    wh = DataWarehouse(tmp_path / "data")
    # Build 300-day cache covering the full 260-day lookback so DataWarehouse never hits the network
    dates = pd.date_range(end=pd.Timestamp.now(tz="UTC").tz_localize(None).normalize() - pd.Timedelta(days=1), periods=300, freq="D")
    base_wave = [95.0 + (2.5 if i % 2 == 0 else -2.5) for i in range(240)]
    ramp = list(np.linspace(98.0, 128.0, 50))
    relay = [127.0, 126.0, 125.5, 126.5, 128.5, 130.0, 131.5, 132.5, 133.5, 135.0]
    c = np.array(base_wave + ramp + relay, dtype=float)
    o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) * 1.005
    l = np.minimum(o, c) * 0.995
    h[:240] *= 1.02
    l[:240] *= 0.98
    df = pd.DataFrame({"open": o, "high": h, "low": l, "close": c, "volume": 50000.0}, index=dates)
    wh.save_ohlcv(Market.BTC, "BTC/USDT", df, Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    ledger.save_okx_auto_config({"enabled": True, "auto_pyramiding": True, "max_leverage": 5.0})
    # Open matching local position at entry=100, stop=96 (so at 135, u_r = 8.75R >> 1.25R!)
    pos = ledger.open_manual_position(Market.BTC, "BTC/USDT", Direction.LONG, 100.0, 0.10, 96.0, leverage=2.0)
    ledger.update_position_stop(pos["position_id"], 100.0, mark_breakeven=True)

    scanner = LiveSignalScanner(cfg, wh, ledger)
    trader = OKXDemoAutoTrader(cfg, wh, ledger, scanner, _FailingSLOKXAdapter())
    scan = {"entry_signals": [], "portfolio_risk": {}}
    blocked = trader.run_cycle(scan_result=scan, push_webhooks=False)
    assert blocked["orders_sent"] == 0
    assert not ledger.get_kill_switch()["active"]
    assert ledger.get_position(pos["position_id"])["adds_count"] == 0

    scan["persisted_jobs"] = {"BTC": {
        "market": "BTC", "status": "COMPLETED", "is_complete_coverage": True,
        "recovery_only": False, "config_hash": cfg.config_hash(),
        "rule_version": cfg.framework.rule_version,
    }}
    res = trader.run_cycle(scan_result=scan, push_webhooks=False)

    assert res["status"] == "EXECUTION_ERROR_HALTED"
    assert ledger.get_okx_auto_config()["enabled"] is False
    assert ledger.get_kill_switch()["active"] is True
    assert "止损替换失败" in ledger.get_kill_switch()["reason"]
