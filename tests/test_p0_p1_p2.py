"""Tests for P0 + P1 + P2 institutional modules: AssetMaster, DataQuality, PreTradeRiskGate, OMS, Reconciler, Stress/MC, Digest."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.framework_research import (
    record_framework_experiment,
    run_framework_cost_stress,
    run_framework_monte_carlo,
)
from quant_system.core.asset_master import AssetMasterRegistry
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market
from quant_system.data.quality import DataLineageStore, DataQualityValidator
from quant_system.execution.base import OrderAck
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter
from quant_system.execution.oms import OrderManagementSystem, PositionReconciler
from quant_system.live.daily_digest import DailyDigestReporter
from quant_system.live.ledger import PortfolioLedger
from quant_system.risk.pre_trade import PreTradeRiskGate


class _MockOKXAdapter(OKXExecutionAdapter):
    def __init__(self, open_positions: list[dict] | None = None) -> None:
        super().__init__(OKXCredentials("key123456", "sec", "pass", simulated=True))
        self.orders: list[dict] = []
        self._open_positions = open_positions or []

    def place_confirmed_order(self, **kwargs) -> OrderAck:
        self.orders.append(kwargs)
        return OrderAck(order_id=f"OKX-{len(self.orders)}", status="SUBMITTED", message="submitted")

    def get_order_detail(self, inst_id: str, ord_id: str | None = None, cl_ord_id: str | None = None) -> dict:
        last = self.orders[-1]
        return {
            "order_id": ord_id or "OKX-1",
            "cl_ord_id": cl_ord_id or "",
            "state": "filled",
            "avg_px": 50250.0,
            "acc_fill_sz": float(last["size"]),
            "fee": 1.25,
        }

    def get_open_positions(self) -> list[dict]:
        return self._open_positions

    def get_pending_algo_orders(self, inst_id: str | None = None) -> list[dict]:
        return [{"instId": p["inst_id"], "algoId": "ALGO-SL-1", "slTriggerPx": "48000",
                 "sz": "5", "state": "live", "ordType": "conditional", "reduceOnly": True, "side": "sell"} for p in self._open_positions]

    def get_instrument_spec(self, inst_id: str) -> dict[str, float]:
        if inst_id == "BTC-USDT-SWAP":
            return {"ct_val": 0.01, "lot_sz": 0.01, "min_sz": 0.01}
        return {"ct_val": 1.0, "lot_sz": 0.01, "min_sz": 0.01}


def test_asset_master_registry_and_lot_rounding() -> None:
    cfg = load_config()
    reg = AssetMasterRegistry(cfg)
    btc = reg.get_by_symbol(Market.BTC, "BTC/USDT")
    assert btc is not None
    assert btc.asset_id == "CRYPTO:PERP:BTC"
    assert btc.okx_swap_id == "BTC-USDT-SWAP"
    assert reg.get_by_okx_inst_id("BTC-USDT-SWAP").asset_id == "CRYPTO:PERP:BTC"

    # A-share 100-share board lot rounding
    a_spec = reg.get_by_symbol(Market.A_SHARE, "600519.SH")
    assert a_spec is not None
    assert a_spec.lot_size == 100.0
    assert reg.round_lot_quantity(Market.A_SHARE, "600519.SH", 287.6) == 200.0
    assert reg.round_lot_quantity(Market.A_SHARE, "600519.SH", 50.0) == 0.0


def test_data_quality_validator_and_lineage(tmp_path: Path) -> None:
    validator = DataQualityValidator()
    dates = pd.date_range(end=pd.Timestamp.now().normalize(), periods=100, freq="B")
    close = np.linspace(100.0, 120.0, len(dates))
    good_df = pd.DataFrame(
        {"open": close * 0.995, "high": close * 1.01, "low": close * 0.99, "close": close, "volume": 10000.0},
        index=dates,
    )
    rep_good = validator.validate_dataframe(Market.US_STOCK, "NVDA", good_df)
    assert rep_good.status == "HEALTHY"
    assert rep_good.invalid_ohlc_bars == 0

    bad_df = good_df.copy()
    bad_df.iloc[10, bad_df.columns.get_loc("high")] = bad_df.iloc[10]["low"] - 5.0
    rep_bad = validator.validate_dataframe(Market.US_STOCK, "NVDA", bad_df)
    assert rep_bad.status == "CRITICAL"
    assert rep_bad.invalid_ohlc_bars >= 1

    lineage = DataLineageStore(tmp_path / "lineage.json")
    rec = lineage.record(Market.US_STOCK, "NVDA", "YahooUSProvider", good_df)
    assert rec["bars"] == 100
    assert len(lineage.list_all()) == 1


def test_pre_trade_risk_gate_and_kill_switch(tmp_path: Path) -> None:
    cfg = load_config()
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    gate = PreTradeRiskGate(cfg, ledger)

    # Normal valid BTC order passes
    ok = gate.check_order(
        market=Market.BTC,
        inst_id="BTC-USDT-SWAP",
        direction=Direction.LONG,
        size=10.0,
        leverage=2.0,
        stop_loss_price=48000.0,
        ref_price=50000.0,
        ct_val=0.01,
    )
    assert ok.passed

    # Fat-finger limit price deviation (> 8%) rejected
    fat = gate.check_order(
        market=Market.BTC,
        inst_id="BTC-USDT-SWAP",
        direction=Direction.LONG,
        size=10.0,
        leverage=2.0,
        stop_loss_price=48000.0,
        ref_price=50000.0,
        limit_price=60000.0,
        ct_val=0.01,
    )
    assert not fat.passed
    assert "偏离" in fat.reason

    # Stop geometry violation (LONG stop above ref price) rejected
    bad_stop = gate.check_order(
        market=Market.BTC,
        inst_id="BTC-USDT-SWAP",
        direction=Direction.LONG,
        size=10.0,
        leverage=2.0,
        stop_loss_price=52000.0,
        ref_price=50000.0,
        ct_val=0.01,
    )
    assert not bad_stop.passed

    # Global Kill Switch blocks everything
    ledger.set_kill_switch(True, "黑天鹅紧急停机")
    ks_block = gate.check_order(
        market=Market.BTC,
        inst_id="BTC-USDT-SWAP",
        direction=Direction.LONG,
        size=10.0,
        leverage=2.0,
        stop_loss_price=48000.0,
        ref_price=50000.0,
        ct_val=0.01,
    )
    assert not ks_block.passed
    assert "急停" in ks_block.reason


def test_oms_idempotency_fill_mirroring_and_reconciler(tmp_path: Path) -> None:
    cfg = load_config()
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    adapter = _MockOKXAdapter()
    oms = OrderManagementSystem(cfg, ledger, adapter)

    res1 = oms.submit_okx_order(
        market=Market.BTC,
        symbol="BTC/USDT",
        inst_id="BTC-USDT-SWAP",
        direction=Direction.LONG,
        size=5.0,
        stop_loss_price=48000.0,
        leverage=2.0,
        ref_price=50000.0,
        ct_val=0.01,
        source="TEST",
        idempotency_nonce="FIXED-NONCE-001",
    )
    assert res1["status"] == "FILLED"
    assert res1["avg_fill_price"] == 50250.0
    assert res1["fee_paid"] == 1.25
    assert len(adapter.orders) == 1

    # Mirrored into local positions with REAL fill price (50250.0) and base qty (5.0 * 0.01 = 0.05)
    pos = ledger.list_positions(status="OPEN")
    assert len(pos) == 1
    assert pos[0]["avg_entry_price"] == 50250.0
    assert pos[0]["quantity"] == pytest.approx(0.05)

    # Idempotent replay with same nonce MUST NOT re-submit to OKX!
    res2 = oms.submit_okx_order(
        market=Market.BTC,
        symbol="BTC/USDT",
        inst_id="BTC-USDT-SWAP",
        direction=Direction.LONG,
        size=5.0,
        stop_loss_price=48000.0,
        leverage=2.0,
        ref_price=50000.0,
        ct_val=0.01,
        source="TEST",
        idempotency_nonce="FIXED-NONCE-001",
    )
    assert res2["status"] == "IDEMPOTENT_REPLAY"
    assert len(adapter.orders) == 1

    # Reconciler: when OKX has 0 positions while local has 1 open BTC position -> MISMATCH & pauses auto-trading!
    ledger.save_okx_auto_config({"enabled": True})
    reconciler = PositionReconciler(cfg, ledger, adapter)
    rec = reconciler.reconcile(push_wechat=False)
    assert rec["status"] == "MISMATCH"
    assert rec["auto_trading_paused"] is True
    assert ledger.get_okx_auto_config()["enabled"] is False
    assert len(rec["discrepancies"]) == 1

    # When OKX matches local position (5 contracts * 0.01 = 0.05 BTC) -> MATCHED!
    matched_adapter = _MockOKXAdapter(
        open_positions=[
            {"inst_id": "BTC-USDT-SWAP", "direction": "LONG", "quantity": 5.0, "avg_price": 50250.0, "mark_price": 51000.0}
        ]
    )
    rec_ok = PositionReconciler(cfg, ledger, matched_adapter).reconcile(push_wechat=False)
    assert rec_ok["status"] == "MATCHED"
    assert rec_ok["matched_count"] == 1


def test_stress_tests_monte_carlo_experiment_log_and_digest(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.framework.execution_timeframes["BTC"] = "1D"
    dates = pd.bdate_range("2023-01-01", periods=320)
    close = np.concatenate(
        [
            np.linspace(100, 102, 80),
            np.linspace(102, 165, 160),
            np.linspace(165, 155, 80),
        ]
    )
    df = pd.DataFrame(
        {"open": close * 0.996, "high": close * 1.012, "low": close * 0.99, "close": close, "volume": 50000.0},
        index=dates,
    )
    m_data = {Market.BTC: {"BTC/USDT": df}}

    stress = run_framework_cost_stress(cfg, m_data, m_data, eval_start=None, eval_end=None)
    assert len(stress) == 3
    assert [s["multiplier"] for s in stress] == [1.0, 2.0, 3.0]

    baseline = FrameworkPortfolioBacktester(cfg).run(m_data, m_data)
    mc = run_framework_monte_carlo(cfg, baseline, n_sims=200)
    assert mc["iterations"] == 200
    assert "p95_worst_dd_pct" in mc

    log_path = tmp_path / "experiments_log.json"
    exp = record_framework_experiment(cfg, baseline, stress, mc, start="2023-01-01", end="2024-04-01", log_path=log_path)
    assert exp["run_id"].startswith("FW-")
    assert log_path.exists()

    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    digest = DailyDigestReporter(cfg, ledger).send_digest(
        global_summary={"total_wealth_cny": 1200000.0, "total_return_pct": 12.5, "vault_locked_cny": 50000.0},
        regimes={"BTC": {"regime": "BULL", "efficiency_ratio": 0.42, "policy_polarity_zh": "正面"}},
        quality_audit={"overall_status": "HEALTHY", "healthy_count": 20, "total_symbols": 20},
        reconcile_report={"summary": "本地与 OKX 对账完全一致"},
        open_positions_count=2,
        actionable_signals_count=1,
        force=False,
    )
    assert "每日复盘日报" in digest["title"]
    assert "1,200,000.00" in digest["body"]
