"""Permanent CI regression suite for v2.3 execution safety, strategy parity & Tony recovery.

Covers all 9 second-round audit scenarios plus Tony Tier-2 non-deadlock,
per-market pyramiding configuration, and limit-order fat-finger reference checks.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient

from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.execution.base import OrderAck
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.oms import PositionReconciler
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scanner import LiveSignalScanner

INST = "BTC-USDT-SWAP"
SYMBOL = "BTC/USDT"


@pytest.fixture
def trader_env(tmp_path: Path) -> OKXDemoAutoTrader:
    cfg = load_config("config/tony_safe_paper.yaml")
    ledger = PortfolioLedger(tmp_path / "sandbox.db", cfg)
    wh = Mock()
    wh.load_ohlcv.return_value = pd.DataFrame()
    sc = LiveSignalScanner(cfg, wh, ledger, policy_retriever=Mock())
    sc.refresh_policies = Mock(return_value={})
    adapter = Mock(spec=OKXExecutionAdapter)
    adapter.creds = OKXCredentials("dummy", "dummy", "dummy", simulated=True)
    adapter.get_open_positions.return_value = []
    adapter.get_pending_algo_orders.return_value = []
    adapter.get_instrument_spec.return_value = {"ct_val": 0.01, "lot_sz": 0.01, "min_sz": 0.01}
    adapter.get_account_balance.return_value = {"total_eq_usd": 10000.0}
    adapter.get_ticker_price.return_value = 50000.0
    adapter.discover_instruments.return_value = {"mapped_watchlist": [{"swap_inst_id": INST}]}
    adapter.convert_base_qty_to_okx_sz = OKXExecutionAdapter.convert_base_qty_to_okx_sz
    adapter.place_confirmed_order.return_value = OrderAck(order_id="test", status="SUBMITTED", message="ok")
    adapter.cancel_all_pending_orders.return_value = {}
    ledger.save_okx_auto_config({"enabled": True})
    return OKXDemoAutoTrader(cfg, wh, ledger, sc, adapter)


def _seed_btc_position(trader: OKXDemoAutoTrader) -> None:
    trader.ledger.open_manual_position(
        Market.BTC, SYMBOL, Direction.LONG, 50000.0, 0.05, 48000.0, leverage=2.0
    )
    trader.adapter.get_open_positions.return_value = [
        {
            "inst_id": INST,
            "direction": "LONG",
            "quantity": 5.0,
            "avg_price": 50000.0,
            "mark_price": 60000.0,
            "leverage": 2.0,
            "unrealized_pnl": 500.0,
        }
    ]


def _submit_oms(trader: OKXDemoAutoTrader, state: str, px: float = 0.0, filled: float = 0.0) -> dict:
    trader.adapter.get_order_detail.return_value = {
        "state": state,
        "avg_px": px,
        "acc_fill_sz": filled,
        "fee": 0.0,
    }
    return trader.oms.submit_okx_order(
        Market.BTC,
        SYMBOL,
        INST,
        Direction.LONG,
        size=2.0,
        stop_loss_price=48000.0,
        ref_price=50000.0,
        ct_val=0.01,
        leverage=2.0,
    )


def test_v23_failed_emergency_close_stays_flatten_failed(trader_env: OKXDemoAutoTrader) -> None:
    _seed_btc_position(trader_env)
    trader_env.adapter.close_okx_position.side_effect = RuntimeError("close rejected")
    result = trader_env.emergency_flatten_all("test", push_webhooks=False)
    assert result["status"] == "FLATTEN_FAILED"
    assert trader_env.ledger.get_kill_switch()["mode"] == "EMERGENCY_FLATTEN"


@pytest.mark.parametrize("mode", ["tp_only", "timeout"])
def test_v23_unverified_stop_loss_is_never_matched(trader_env: OKXDemoAutoTrader, mode: str) -> None:
    _seed_btc_position(trader_env)
    if mode == "timeout":
        trader_env.adapter.get_pending_algo_orders.side_effect = TimeoutError("unavailable")
    else:
        trader_env.adapter.get_pending_algo_orders.return_value = [
            {"instId": INST, "algoId": "tp", "tpTriggerPx": "55000", "slTriggerPx": ""}
        ]
    report = PositionReconciler(trader_env.config, trader_env.ledger, trader_env.adapter).reconcile(
        push_wechat=False
    )
    assert report["status"] != "MATCHED"
    assert report["auto_trading_paused"] is True


def test_v23_canceled_order_preserves_confirmed_partial_fill(trader_env: OKXDemoAutoTrader) -> None:
    result = _submit_oms(trader_env, "canceled", px=50000.0, filled=1.0)
    assert result["status"] == "PARTIALLY_FILLED_CANCELED"
    assert result["order"]["filled_sz"] == pytest.approx(1.0)
    assert sum(x["quantity"] for x in trader_env.ledger.list_positions(status="OPEN")) == pytest.approx(0.01)


def test_v23_pending_order_reserves_portfolio_risk_budget(trader_env: OKXDemoAutoTrader) -> None:
    _submit_oms(trader_env, "live")
    risk = trader_env.scanner.scan_all(push_webhooks=False)["portfolio_risk"]
    assert risk["reserved_total_risk_pct"] >= 0.054


def test_v23_separate_market_peaks_never_create_phantom_portfolio_hwm(trader_env: OKXDemoAutoTrader) -> None:
    trader_env.ledger.update_market_equity_hwm(Market.A_SHARE, 300000.0)
    trader_env.ledger.update_market_equity_hwm(Market.US_STOCK, 116000.0 / 7.2)
    trader_env.ledger.update_global_hwm(524000.0)
    risk = trader_env.scanner.scan_all(push_webhooks=False)["portfolio_risk"]
    assert risk["current_drawdown_pct"] == 0.0
    assert risk["risk_halt_triggered"] is False


def test_v23_safe_trial_risk_cap_is_strictly_respected(trader_env: OKXDemoAutoTrader) -> None:
    sig = {
        "market": "BTC",
        "symbol": SYMBOL,
        "direction": "LONG",
        "approved": True,
        "entry_price": 50000.0,
        "stop_price": 48000.0,
        "risk_multiplier": 1.0,
        "risk_budget_pct": 0.45,
        "strategy": "TONY_CANONICAL",
        "signal_date": str((pd.Timestamp.now(tz="UTC").floor("4h") - pd.Timedelta(hours=4)).tz_localize(None)),
        "reason": "test",
        "signal_atr": 1000.0,
    }
    trader_env.adapter.get_order_detail.return_value = {"state": "live", "avg_px": 0.0, "acc_fill_sz": 0.0, "fee": 0.0}
    btc_job = {
        "market": "BTC", "status": "COMPLETED", "is_complete_coverage": True,
        "recovery_only": False, "config_hash": trader_env.config.config_hash(),
        "rule_version": trader_env.config.framework.rule_version,
    }
    trader_env.run_cycle({"entry_signals": [sig], "portfolio_risk": {},
                          "persisted_jobs": {"BTC": btc_job}}, push_webhooks=False)
    submitted = trader_env.adapter.place_confirmed_order.call_args
    assert submitted is not None
    assert submitted.kwargs["size"] * 0.01 * 2000.0 <= 10000.0 * 0.0045 + 1e-6


def test_v23_unfilled_pyramid_add_does_not_mutate_ledger_or_stop(
    trader_env: OKXDemoAutoTrader, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_btc_position(trader_env)
    trader_env.adapter.get_pending_algo_orders.return_value = [
        {"instId": INST, "sz": "5", "reduceOnly": True, "state": "live", "ordType": "conditional",
         "side": "sell", "algoId": "sl", "slTriggerPx": "48000"}]
    c = np.linspace(40000.0, 60000.0, 120)
    trader_env.warehouse.load_ohlcv.return_value = pd.DataFrame(
        {"open": c - 10.0, "high": c + 100.0, "low": c - 100.0, "close": c, "volume": 10000.0},
        index=pd.date_range("2024-01-01", periods=len(c)),
    )
    monkeypatch.setattr(
        "quant_system.execution.okx_auto_trader.detect_tony_pyramid_signal",
        lambda **k: SimpleNamespace(
            direction=Direction.LONG,
            signal_atr=200.0,
            module="TONY_PYRAMID_ADDON",
            reason="test",
        ),
    )
    trader_env.oms.submit_okx_order = Mock(return_value={"status": "PENDING_RECONCILIATION", "filled_sz": 0.0})
    trader_env.run_cycle({"entry_signals": [], "portfolio_risk": {}}, push_webhooks=False)
    pos = trader_env.ledger.list_positions(status="OPEN")[0]
    assert (pos["quantity"], pos["adds_count"], trader_env.adapter.replace_position_stop_loss.call_count) == (
        0.05,
        0,
        0,
    )


def test_v23_short_refresh_merges_and_preserves_historical_bars(tmp_path: Path) -> None:
    provider = Mock()
    wh = DataWarehouse(tmp_path, providers={Market.BTC: provider})
    df = pd.DataFrame(
        {"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0, "volume": 1000.0},
        index=pd.date_range("2024-01-01", periods=100),
    )
    path = wh.save_ohlcv(Market.BTC, SYMBOL, df)
    provider.fetch_ohlcv.return_value = df.tail(5)
    wh.load_ohlcv(Market.BTC, SYMBOL, start=df.index[-5], end=df.index[-1], refresh=True)
    assert len(pd.read_parquet(path)) == 100


def test_v23_tony_tier2_drawdown_allows_restricted_trial_without_deadlock(tmp_path: Path) -> None:
    cfg = load_config("config/tony_safe_paper.yaml")
    assert cfg.framework.enable_conviction_sizing is False
    ledger = PortfolioLedger(tmp_path / "tony.db", cfg)
    # Seed HWM such that current equity (524,000 CNY) is at 13.0% drawdown (between 12% tier2 and 15% halt)
    ledger.update_global_hwm(524000.0 / 0.87)

    # Create clear bullish breakout data on BTC (within 3x ATR stop distance)
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    dates_4h = pd.date_range(end=now.floor("4h") - pd.Timedelta(hours=4), periods=120, freq="4h")
    c4 = np.r_[np.linspace(45000.0, 48000.0, 119), 48450.0]
    o4 = np.r_[c4[0], c4[:-1]]
    df_4h = pd.DataFrame(
        {"open": o4, "high": np.maximum(o4, c4) + 250.0, "low": np.minimum(o4, c4) - 250.0, "close": c4, "volume": 1000.0},
        index=dates_4h,
    )
    dates_1d = pd.date_range(end=now.normalize() - pd.Timedelta(days=1), periods=150, freq="1D")
    c1 = np.linspace(40000.0, 48450.0, 150)
    o1 = np.r_[c1[0], c1[:-1]]
    df_1d = pd.DataFrame(
        {"open": o1, "high": np.maximum(o1, c1) + 400.0, "low": np.minimum(o1, c1) - 400.0, "close": c1, "volume": 5000.0},
        index=dates_1d,
    )
    wh = Mock()
    wh.load_ohlcv.side_effect = lambda m, s, timeframe=Timeframe.D1, **kw: (
        (df_4h if timeframe == Timeframe.H4 else df_1d)
        if (m == Market.BTC and s == SYMBOL)
        else pd.DataFrame()
    )
    sc = LiveSignalScanner(cfg, wh, ledger, policy_retriever=Mock())
    sc.refresh_policies = Mock(return_value={})
    res = sc.scan_all(push_webhooks=False)
    pr = res["portfolio_risk"]
    assert 12.0 <= pr["current_drawdown_pct"] < 15.0
    assert pr["risk_halt_triggered"] is False
    assert pr["dd_tier"] == "TIER2_DEFENSE"
    btc_sigs = [s for s in res["entry_signals"] if s["symbol"] == SYMBOL]
    assert btc_sigs, "Tony canonical strategy should still emit restricted-size recovery signals between 12% and 15% DD"
    assert btc_sigs[0]["approved"] is True
    assert btc_sigs[0]["risk_multiplier"] == pytest.approx(cfg.framework.dd_tier2_mult)

    # Same prices, one cycle late. Historical setups cannot consume capital.
    df_4h.index -= pd.Timedelta(hours=4)
    late = sc.scan_all(push_webhooks=False)
    stale = next(s for s in late["entry_signals"] if s["symbol"] == SYMBOL)
    assert not stale["approved"] and "行情滞后" in stale["block_reason"]
    assert late["portfolio_risk"]["reserved_total_risk_pct"] == 0


def test_v23_limit_order_requires_real_ticker_ref_price_and_rejects_fat_finger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)

    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data")
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text(
        "OKX_API_KEY=key123456\nOKX_API_SECRET=sec\nOKX_PASSPHRASE=pass\nOKX_SIMULATED=true\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        OKXExecutionAdapter,
        "get_instrument_spec",
        lambda self, inst_id: {"ct_val": 0.01, "lot_sz": 0.01, "min_sz": 0.01},
    )
    monkeypatch.setattr(DataWarehouse, "load_ohlcv", lambda self, *a, **kw: pd.DataFrame())

    app = create_app(config_path=cfg_path, enable_scheduler=False, env_path=env_path)
    client = TestClient(app)

    # 1. Missing live ticker -> MUST fail closed (never substitute limit_price as ref_price)
    def _raise_timeout(self, inst_id: str) -> float:
        raise RuntimeError("ticker timeout")

    monkeypatch.setattr(OKXExecutionAdapter, "get_ticker_price", _raise_timeout)
    r_missing = client.post(
        "/api/okx/order",
        json={
            "market": "BTC",
            "symbol": SYMBOL,
            "inst_id": INST,
            "direction": "LONG",
            "size": 1.0,
            "leverage": 2.0,
            "stop_loss_price": 48000.0,
            "order_type": "limit",
            "limit_price": 50000.0,
        },
    )
    assert r_missing.status_code == 502
    assert "实时参考市价" in r_missing.json()["detail"]

    # 2. Fat-finger limit price (+25% off real ticker 50000) -> rejected by PreTradeRiskGate!
    monkeypatch.setattr(OKXExecutionAdapter, "get_ticker_price", lambda self, inst_id: 50000.0)
    r_fat = client.post(
        "/api/okx/order",
        json={
            "market": "BTC",
            "symbol": SYMBOL,
            "inst_id": INST,
            "direction": "LONG",
            "size": 1.0,
            "leverage": 2.0,
            "stop_loss_price": 48000.0,
            "order_type": "limit",
            "limit_price": 62500.0,
        },
    )
    assert r_fat.status_code == 400
    assert "偏离" in r_fat.json()["detail"]


def test_v23_market_pyramiding_config_overrides_max_adds(tmp_path: Path) -> None:
    cfg = load_config("config/v2.8_frozen.yaml")
    # Production default is A1 / US1 / BTC2
    assert cfg.framework.pyramiding_rules_for(Market.A_SHARE) == (1, [0.50])
    assert cfg.framework.pyramiding_rules_for(Market.US_STOCK) == (1, [0.50])
    assert cfg.framework.pyramiding_rules_for(Market.BTC) == (2, [0.50, 0.25])

    ledger = PortfolioLedger(tmp_path / "pyr.db", cfg)
    # US_STOCK allows 1st add (<=50%), MUST reject 2nd add
    us_pos = ledger.open_manual_position(Market.US_STOCK, "NVDA", Direction.LONG, 100.0, 10.0, 90.0, leverage=1.0)
    ledger.pyramid_add_position(us_pos["position_id"], add_price=115.0, add_quantity=5.0, new_stop_price=105.0)
    with pytest.raises(ValueError, match="最大加仓次数"):
        ledger.pyramid_add_position(us_pos["position_id"], add_price=130.0, add_quantity=2.0, new_stop_price=112.0)

    # BTC allows 2 adds (4:2:1) and rejects 3rd add
    btc_pos = ledger.open_manual_position(Market.BTC, SYMBOL, Direction.LONG, 50000.0, 0.10, 48000.0, leverage=2.0)
    ledger.pyramid_add_position(btc_pos["position_id"], add_price=53000.0, add_quantity=0.05, new_stop_price=51000.0)
    ledger.pyramid_add_position(btc_pos["position_id"], add_price=56000.0, add_quantity=0.025, new_stop_price=52500.0)
    with pytest.raises(ValueError, match="最大加仓次数"):
        ledger.pyramid_add_position(btc_pos["position_id"], add_price=60000.0, add_quantity=0.01, new_stop_price=54000.0)


def test_v23_ui_snapshot_order_preview_and_reconcile_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)

    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data")
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text(
        "OKX_API_KEY=key123456\nOKX_API_SECRET=sec\nOKX_PASSPHRASE=pass\nOKX_SIMULATED=true\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        OKXExecutionAdapter,
        "get_account_balance",
        lambda self: {"total_eq_usd": 10000.0, "imr_usd": 0.0, "details": [{"ccy": "USDT", "avail_bal": 10000.0}]},
    )
    monkeypatch.setattr(OKXExecutionAdapter, "get_open_positions", lambda self: [])
    monkeypatch.setattr(
        OKXExecutionAdapter,
        "get_instrument_spec",
        lambda self, inst_id: {"ct_val": 0.01, "ct_val_ccy": "BTC", "lot_sz": 0.01, "lot_sz_str": "0.01", "min_sz": 0.01, "tick_sz": 0.1, "max_lever": 10.0},
    )
    monkeypatch.setattr(OKXExecutionAdapter, "get_ticker_price", lambda self, inst_id: 50000.0)
    monkeypatch.setattr(OKXExecutionAdapter, "get_pending_algo_orders", lambda self, inst_id=None: [])

    app = create_app(config_path=cfg_path, enable_scheduler=False, env_path=env_path)
    client = TestClient(app)

    # 1. Read-only /api/snapshot must NOT run scan (has_scan=False) and splits readiness clearly
    r_snap = client.get("/api/snapshot")
    assert r_snap.status_code == 200
    snap = r_snap.json()
    assert snap["has_scan"] is False
    assert snap["execution_permission"]["channel_status"] == "CONNECTED_DEMO"
    assert snap["execution_permission"]["reconcile_status"] == "NEVER_RUN"
    assert snap["execution_permission"]["okx_execution_allowed"] is False

    # 2. Run reconcile -> MATCHED unlocks OKX execution permission
    r_rec = client.post("/api/okx/reconcile")
    assert r_rec.status_code == 200
    assert r_rec.json()["status"] == "MATCHED"

    # 3. Order preview converts 0.02 BTC -> 2.0 contracts (with ct_val=0.01) and rejects 0 without padding to 0.01!
    r_prev_ok = client.post(
        "/api/okx/order-preview",
        json={
            "market": "BTC",
            "symbol": SYMBOL,
            "inst_id": INST,
            "direction": "LONG",
            "desired_base_qty": 0.02,
            "stop_loss_price": 48000.0,
            "leverage": 2.0,
        },
    )
    assert r_prev_ok.status_code == 200
    p_ok = r_prev_ok.json()
    assert p_ok["contracts"] == pytest.approx(2.0)
    assert p_ok["base_qty"] == pytest.approx(0.02)
    assert p_ok["quoted_at"] is not None
    assert p_ok["environment"] == "demo"
    assert p_ok["can_submit"] is True
    assert p_ok["stress_loss_usd"] == pytest.approx(p_ok["scenario_stop_loss_usd"] + 20)
    assert p_ok["okx_added_risk_pct"] == pytest.approx(p_ok["scenario_stop_loss_usd"] / 100, abs=0.001)
    assert p_ok["added_risk_pct"] != p_ok["okx_added_risk_pct"]

    # Direct submits cannot bypass the plan requirement or use a previous preview after funds change.
    body = {"market": "BTC", "symbol": SYMBOL, "inst_id": INST, "direction": "LONG",
            "size": 2, "stop_loss_price": 48000, "leverage": 2}
    assert "入场理由" in client.post("/api/okx/order", json=body).json()["detail"]
    body["plan"] = {"reason": "区间突破", "invalidation": "跌回区间", "exit_rule": "MA20"}
    with monkeypatch.context() as patch:
        patch.setattr(OKXExecutionAdapter, "get_account_balance", lambda self: {"total_eq_usd": 100})
        submit = Mock()
        patch.setattr(OKXExecutionAdapter, "place_confirmed_order", submit)
        rejected = client.post("/api/okx/order", json=body)
        assert rejected.status_code == 400
        assert "子账户风险上限" in rejected.json()["detail"]
        submit.assert_not_called()

    r_prev_zero = client.post(
        "/api/okx/order-preview",
        json={
            "market": "BTC",
            "symbol": SYMBOL,
            "inst_id": INST,
            "direction": "LONG",
            "desired_base_qty": 0.0,
            "stop_loss_price": 48000.0,
            "leverage": 2.0,
        },
    )
    assert r_prev_zero.status_code == 200
    p_zero = r_prev_zero.json()
    assert p_zero["contracts"] == 0.0
    assert p_zero["can_submit"] is False

    # 4. Alert ack vs resolve remain cleanly separated
    r_ks = client.post("/api/kill-switch", json={"active": True, "reason": "test", "mode": "BLOCK_NEW_ORDERS"})
    assert r_ks.status_code == 200
    alerts = client.get("/api/alerts").json()
    aid = alerts[0]["alert_id"]
    a_ack = client.post(f"/api/alerts/{aid}/ack").json()
    assert a_ack["acknowledged"] == 1
    assert a_ack["resolved"] == 0
    a_res = client.post(f"/api/alerts/{aid}/resolve").json()
    assert a_res["resolved"] == 1
