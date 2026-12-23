"""Regression tests covering all P0 execution safety fixes & P1 parity/infrastructure upgrades."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.execution.base import OrderAck
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.oms import OrderManagementSystem, PositionReconciler
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scanner import LiveSignalScanner
from quant_system.regime.ma60_filter import compute_daily_direction_series
from quant_system.risk.allocator import RiskReservationBook
from quant_system.risk.pre_trade import PreTradeRiskGate
from quant_system.strategies.framework_modules import compute_signal_stop, scan_series_signals
from quant_system.strategies.tony_canonical import TonyCanonicalStrategy


def test_p0_1_startup_version_drift_enters_safe_mode_and_unlocks(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    db_path = tmp_path / "ledger.db"
    ledger = PortfolioLedger(db_path, cfg)

    # First boot records current version cleanly
    res1 = ledger.check_and_record_runtime_version(rule_version="v2.1-old", config_hash="hash_old", deployment_commit="aaa")
    assert res1["safe_mode"] is False
    ledger.save_okx_auto_config({"enabled": True})

    # Second boot with upgraded rule_version MUST enter SAFE_MODE_VERSION_MISMATCH & disable okx_auto!
    res2 = ledger.check_and_record_runtime_version(rule_version="v2.2-tony-fusion", config_hash="hash_new", deployment_commit="bbb")
    assert res2["safe_mode"] is True
    assert res2["status"] == "SAFE_MODE_VERSION_MISMATCH"
    assert ledger.get_okx_auto_config()["enabled"] is False

    # PreTradeRiskGate blocks orders while in SAFE_MODE
    gate = PreTradeRiskGate(cfg, ledger)
    chk = gate.check_order(Market.BTC, "BTC-USDT-SWAP", Direction.LONG, 1.0, 2.0, 48000.0, ref_price=50000.0)
    assert not chk.passed
    assert "安全模式" in chk.reason

    # Explicit acknowledgment after reconciliation clears SAFE_MODE
    ack = ledger.acknowledge_safe_mode(rule_version="v2.2-tony-fusion", config_hash="hash_new", deployment_commit="bbb")
    assert ack["safe_mode"] is False
    chk2 = gate.check_order(Market.BTC, "BTC-USDT-SWAP", Direction.LONG, 1.0, 2.0, 48000.0, ref_price=50000.0)
    assert chk2.passed


def test_p0_2_signal_carries_unified_stop_price_across_modes() -> None:
    dates = pd.bdate_range("2023-01-01", periods=120)
    c = np.r_[np.linspace(100.0, 110.0, 90), np.linspace(112.0, 145.0, 30)]
    o = np.r_[c[0], c[:-1]]
    df = pd.DataFrame({"open": o, "high": np.maximum(o, c) + 1.0, "low": np.minimum(o, c) - 1.0, "close": c, "volume": 50000.0}, index=dates)
    d_dir = compute_daily_direction_series(df, ma_period=60)

    # Default TREND_BREAKOUT mode
    cfg_v22 = load_config("config/default.yaml")
    _, _, sigs_v22 = scan_series_signals(Market.BTC, "BTC/USDT", Timeframe.D1, True, df, d_dir, cfg_v22.framework)
    assert sigs_v22
    for s in sigs_v22:
        expected = compute_signal_stop(
            direction=s.direction,
            entry_price=s.signal_close,
            signal_bar_low=s.signal_bar_low,
            signal_bar_high=s.signal_bar_high,
            signal_atr=s.signal_atr,
            fw=cfg_v22.framework,
            module=s.module,
        )
        assert expected is not None
        assert s.stop_price == pytest.approx(expected[0])
        assert s.stop_distance == pytest.approx(expected[1])
        assert s.strategy_version == cfg_v22.framework.rule_version

    # Tony Canonical mode (structural stop)
    cfg_tony = load_config("config/tony_safe_paper.yaml")
    _, _, sigs_tony = scan_series_signals(Market.BTC, "BTC/USDT", Timeframe.D1, True, df, d_dir, cfg_tony.framework)
    assert sigs_tony
    for s in sigs_tony:
        expected = compute_signal_stop(
            direction=s.direction,
            entry_price=s.signal_close,
            signal_bar_low=s.signal_bar_low,
            signal_bar_high=s.signal_bar_high,
            signal_atr=s.signal_atr,
            fw=cfg_tony.framework,
            module=s.module,
        )
        assert expected is not None
        assert s.stop_price == pytest.approx(expected[0])


class _EmergencyFlattenMockAdapter(OKXExecutionAdapter):
    def __init__(self) -> None:
        super().__init__(OKXCredentials("key123456", "sec", "pass", simulated=True))
        self.canceled_all = False
        self.closed_insts: list[str] = []
        self._positions = [
            {"inst_id": "BTC-USDT-SWAP", "direction": "LONG", "pos_side": "long", "quantity": 5.0, "avg_price": 50000.0, "mgn_mode": "cross"}
        ]

    def get_pending_orders(self, inst_id=None):
        return []

    def all_pending_algos(self, inst_id=None):
        return []

    def cancel_all_pending_orders(self, inst_id: str | None = None, *, preserve_protection=False) -> dict:
        self.canceled_all = True
        return {"canceled_regular": ["ORD-1"], "canceled_algos": ["ALGO-1"]}

    def get_open_positions(self) -> list[dict]:
        return list(self._positions)

    def get_pending_algo_orders(self, inst_id: str | None = None) -> list[dict]:
        return []

    def close_okx_position(self, inst_id: str, mgn_mode: str = "cross", pos_side: str | None = None) -> dict:
        self.closed_insts.append(inst_id)
        self._positions = [p for p in self._positions if p["inst_id"] != inst_id]
        return {"code": "0", "data": []}


def test_p0_3_emergency_flatten_executes_even_when_kill_switch_active(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    wh = DataWarehouse(tmp_path / "data")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    adapter = _EmergencyFlattenMockAdapter()
    scanner = LiveSignalScanner(cfg, wh, ledger)
    trader = OKXDemoAutoTrader(cfg, wh, ledger, scanner, adapter)

    # Simulate scanner triggering EMERGENCY_FLATTEN kill switch
    ledger.set_kill_switch(True, "回撤达25%", mode="EMERGENCY_FLATTEN")
    res = trader.run_cycle(scan_result={"entry_signals": [], "portfolio_risk": {"risk_halt_triggered": True}}, push_webhooks=False)

    assert res["status"] == "FLATTEN_CONFIRMED"
    assert adapter.canceled_all is True
    assert adapter.closed_insts == ["BTC-USDT-SWAP"]
    # Afterward transitions to frozen BLOCK_NEW_ORDERS awaiting human unlock
    ks_after = ledger.get_kill_switch()
    assert ks_after["active"] is True
    assert ks_after["mode"] == "BLOCK_NEW_ORDERS"


class _UnconfirmedSubmitAdapter(OKXExecutionAdapter):
    def __init__(self) -> None:
        super().__init__(OKXCredentials("key123456", "sec", "pass", simulated=True))

    def get_instrument_spec(self, inst_id: str) -> dict:
        return {"ct_val": 0.01, "lot_sz": 0.01, "min_sz": 0.01, "tick_sz": 0.1}

    def place_confirmed_order(self, **kwargs) -> OrderAck:
        return OrderAck(order_id="OKX-UNCONF-1", status="SUBMITTED", message="submitted")

    def get_order_detail(self, inst_id: str, ord_id: str | None = None, cl_ord_id: str | None = None) -> dict:
        # Simulate live exchange returning live/unfilled status -> MUST NOT mirror to local positions!
        return {"order_id": ord_id or "OKX-UNCONF-1", "state": "live", "avg_px": 0.0, "acc_fill_sz": 0.0, "fee": 0.0}


def test_p0_4_submitted_order_never_creates_local_position_and_locks_symbol(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    oms = OrderManagementSystem(cfg, ledger, _UnconfirmedSubmitAdapter())

    res = oms.submit_okx_order(
        market=Market.BTC,
        symbol="BTC/USDT",
        inst_id="BTC-USDT-SWAP",
        direction=Direction.LONG,
        size=2.0,
        stop_loss_price=48000.0,
        leverage=2.0,
        ref_price=50000.0,
        ct_val=0.01,
        source="TEST",
    )
    assert res["status"] == "PENDING_RECONCILIATION"
    # Zero fake local positions created!
    assert ledger.list_positions(status="OPEN") == []
    # Subsequent order on same symbol MUST be blocked until reconciled!
    with pytest.raises(ValueError, match="PENDING_RECONCILIATION"):
        oms.submit_okx_order(
            market=Market.BTC,
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG,
            size=1.0,
            stop_loss_price=48000.0,
            leverage=2.0,
            ref_price=50000.0,
            ct_val=0.01,
            source="TEST",
        )


def test_p0_5_risk_reservation_book_prevents_concurrent_cap_breach() -> None:
    book = RiskReservationBook(
        total_equity_base=100_000.0,
        max_portfolio_risk_pct=0.03,
        max_correlated_us_risk_pct=0.02,
        enable_correlated_us_cap=True,
        open_position_risk_base=500.0,
    )
    # Signal A (1.2% US LONG) passes -> total 1.7%, US LONG 1.2%
    r1 = book.try_reserve(market=Market.US_STOCK, symbol="NVDA", direction=Direction.LONG, risk_base=1200.0)
    assert r1.approved
    # Signal B (1.2% US LONG) breaches 2.0% US correlated cap!
    r2 = book.try_reserve(market=Market.US_STOCK, symbol="MSFT", direction=Direction.LONG, risk_base=1200.0)
    assert not r2.approved
    assert "US_CORR_RISK_CAP" in r2.reason
    # Signal C (1.0% BTC) passes -> total 2.7% <= 3.0%
    r3 = book.try_reserve(market=Market.BTC, symbol="BTC/USDT", direction=Direction.LONG, risk_base=1000.0)
    assert r3.approved
    # Signal D (0.5% A-share) breaches 3.0% total portfolio cap!
    r4 = book.try_reserve(market=Market.A_SHARE, symbol="600519.SH", direction=Direction.LONG, risk_base=500.0)
    assert not r4.approved
    assert "PORTFOLIO_RISK_CAP" in r4.reason


def test_p0_6_manual_api_uses_unified_pre_trade_gate_and_ashare_t_plus_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)

    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data")
    cfg_path = tmp_path / "cfg.yaml"
    import yaml
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")

    app = create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env")
    client = TestClient(app)

    # Long-only market (A_SHARE) SHORT rejected by unified PreTradeRiskGate on manual POST /api/positions
    r_short = client.post(
        "/api/positions",
        json={
            "market": "A_SHARE",
            "symbol": "600519.SH",
            "direction": "SHORT",
            "entry_price": 1500.0,
            "quantity": 100.0,
            "stop_price": 1600.0,
            "leverage": 1.0,
        },
    )
    assert r_short.status_code == 400
    assert "禁止做空" in r_short.json()["detail"]

    # Valid A-share open succeeds, but same-day close MUST be blocked by T+1!
    r_open = client.post(
        "/api/positions",
        json={
            "market": "A_SHARE",
            "symbol": "600519.SH",
            "direction": "LONG",
            "entry_price": 1500.0,
            "quantity": 10.0,
            "stop_price": 1400.0,
            "leverage": 1.0,
        },
    )
    assert r_open.status_code == 200
    pid = r_open.json()["position_id"]

    r_close = client.post(f"/api/positions/{pid}/close", json={"exit_price": 1550.0, "exit_reason": "MANUAL_EXIT"})
    assert r_close.status_code == 400
    assert "T+1" in r_close.json()["detail"]


def test_p0_7_and_p1_10_hwm_persists_across_restarts_and_sqlite_uses_wal(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    db_path = tmp_path / "ledger.db"
    l1 = PortfolioLedger(db_path, cfg)

    # Verify WAL journal mode (P1-10)
    with l1._connect() as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"

    # Raise HWM to 200k then drop to 180k -> 10% drawdown
    l1.update_global_hwm(200_000.0)
    l1.update_global_hwm(180_000.0)

    # Simulate process restart with brand-new PortfolioLedger instance
    l2 = PortfolioLedger(db_path, cfg)
    hwm = l2.get_global_hwm()
    assert hwm["high_water_mark"] == pytest.approx(200_000.0)
    assert hwm["drawdown_pct"] == pytest.approx(10.0)


def test_p0_8_environment_guardrail_blocks_research_profile_and_unsafe_live() -> None:
    cfg_res = load_config("config/tony_canonical.yaml")
    assert cfg_res.system.environment == "research"
    with pytest.raises(ValueError, match="research"):
        cfg_res.assert_exchange_allowed(simulated=True)

    cfg_paper = load_config("config/default.yaml")
    cfg_paper.assert_exchange_allowed(simulated=True)  # demo allowed in paper
    with pytest.raises(ValueError, match="live"):
        cfg_paper.assert_exchange_allowed(simulated=False)  # live blocked in paper

    cfg_live = load_config("config/default.yaml")
    cfg_live.system.environment = "live"
    cfg_live.framework.initial_risk_pct = 0.05  # unsafe 5% in live!
    with pytest.raises(ValueError, match="白名单"):
        cfg_live.assert_exchange_allowed(simulated=False)


def test_p1_1_tony_indicators_enforce_full_warmup_periods() -> None:
    cfg = load_config("config/tony_safe_paper.yaml")
    dates = pd.bdate_range("2024-01-01", periods=30)
    c = np.linspace(100.0, 130.0, 30)
    df = pd.DataFrame({"open": c, "high": c + 1.0, "low": c - 1.0, "close": c, "volume": 1000.0}, index=dates)
    ind = TonyCanonicalStrategy.prepare_indicators(df, cfg.framework)
    # MA20 must be NaN for first 19 bars (index 0..18) and valid starting at bar 19
    assert ind["tony_trend_ma"].iloc[:19].isna().all()
    assert pd.notna(ind["tony_trend_ma"].iloc[19])
    # EMA21 must be NaN for first 20 bars (index 0..19) and valid starting at bar 20
    assert ind["ema21"].iloc[:20].isna().all()
    assert pd.notna(ind["ema21"].iloc[20])


class _NoStopLossOKXAdapter(OKXExecutionAdapter):
    def __init__(self) -> None:
        super().__init__(OKXCredentials("key123456", "sec", "pass", simulated=True))

    def get_open_positions(self) -> list[dict]:
        return [{"inst_id": "BTC-USDT-SWAP", "direction": "LONG", "quantity": 5.0, "avg_price": 50000.0}]

    def get_instrument_spec(self, inst_id: str) -> dict[str, float]:
        return {"ct_val": 0.01, "lot_sz": 0.01, "min_sz": 0.01}

    def get_pending_algo_orders(self, inst_id: str | None = None) -> list[dict]:
        return []  # No protective SL order on OKX!


def test_p1_9_reconciler_detects_missing_stop_loss_algo_order(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    ledger.save_okx_auto_config({"enabled": True})
    ledger.open_manual_position(Market.BTC, "BTC/USDT", Direction.LONG, 50000.0, 0.05, 48000.0, leverage=2.0)

    rec = PositionReconciler(cfg, ledger, _NoStopLossOKXAdapter()).reconcile(push_wechat=False)
    assert rec["status"] == "MISMATCH"
    assert rec["auto_trading_paused"] is True
    assert any(d["type"] == "MISSING_STOP_LOSS" for d in rec["discrepancies"])
