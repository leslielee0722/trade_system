"""Comprehensive end-to-end regression suite for all 13 v3.1 architecture & trader-UX optimizations."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
import yaml

from quant_system.api.server import create_app
from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.core.config import load_config
from quant_system.core.industry_map import resolve_symbol_industry
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.data.funding_archiver import (
    COLUMNS,
    archive_funding_rates,
    compute_position_accrued_funding,
)
from quant_system.data.fx_service import get_fx_snapshot_status, refresh_fx_rates_snapshot
from quant_system.data.pit_a_share import (
    audit_and_record_qfq_revision,
    is_limit_up_unbuyable,
    is_one_word_limit_down_unsellable,
    round_cn_order_shares,
)
from quant_system.data.store import DataWarehouse
from quant_system.execution.base import OrderIntent
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.okx_ws_monitor import OKXPrivateWSMonitor, build_ws_login_payload
from quant_system.execution.us_broker_adapter import AlpacaCredentials, AlpacaUSCashAdapter
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import NotificationDispatcher
from quant_system.live.scanner import LiveSignalScanner
from quant_system.live.worker import QuantBackgroundWorker, read_worker_heartbeat
from quant_system.ops.offsite_backup import create_encrypted_state_bundle
from quant_system.strategies.decision_kernel import (
    compute_breakeven_stop_price,
    decide_bar_portfolio,
    decide_open_position_action,
)


def _synth_breakout_bars(periods: int = 160, base: float = 100.0) -> pd.DataFrame:
    idx = pd.date_range("2025-01-01", periods=periods, freq="D")
    p1 = np.linspace(base * 0.75, base, periods - 25)
    p2 = np.full(24, base * 1.002)
    p3 = np.array([base * 1.045])
    close = np.concatenate([p1, p2, p3])
    open_px = np.r_[close[0], close[:-1]]
    vol = np.r_[np.full(periods - 1, 100_000.0), [250_000.0]]
    return pd.DataFrame(
        {
            "open": open_px,
            "high": np.maximum(open_px, close) * 1.006,
            "low": np.minimum(open_px, close) * 0.994,
            "close": close,
            "volume": vol,
            "turnover": close * vol,
        },
        index=idx,
    )


def test_unified_open_position_breakeven_kernel_and_autotrader_lift(tmp_path: Path) -> None:
    """Verify +2.5R cost+funding-buffered breakeven stop lift in shared kernel & OKXDemoAutoTrader."""
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")

    # 1. Shared kernel exact cost + funding buffer check
    be_px = compute_breakeven_stop_price(
        config=cfg,
        market=Market.BTC,
        direction=Direction.LONG,
        entry_price=90_000.0,
        quantity=0.1,
        contract_multiplier=1.0,
        accrued_funding_ccy=9.0,  # +90 USD/BTC unit funding drag
    )
    mc_btc = cfg.markets[Market.BTC]
    exp_be = 90_000.0 * (1.0 + (2.0 * mc_btc.commission_rate + 2.0 * mc_btc.slippage_bps / 10000.0) * cfg.framework.breakeven_cost_buffer_mult) + 90.0
    assert abs(be_px - exp_be) < 1e-4

    # Below +2.5R -> HOLD (never premature breakeven!)
    d_hold = decide_open_position_action(
        config=cfg,
        market=Market.BTC,
        symbol="BTC/USDT",
        direction=Direction.LONG,
        entry_price=90_000.0,
        initial_stop=86_000.0,
        current_stop=86_000.0,
        mark_price=97_000.0,  # +1.75R < +2.5R
        confirmed_close=97_000.0,
        direction_state="LONG_ONLY",
        trailing_ma_value=91_000.0,
        signal_atr=2_000.0,
        quantity=0.1,
        accrued_funding_ccy=9.0,
    )
    assert d_hold.action == "HOLD"

    # At +2.6R -> MOVE_STOP_BREAKEVEN
    d_be = decide_open_position_action(
        config=cfg,
        market=Market.BTC,
        symbol="BTC/USDT",
        direction=Direction.LONG,
        entry_price=90_000.0,
        initial_stop=86_000.0,
        current_stop=86_000.0,
        mark_price=100_500.0,  # +2.625R >= +2.5R
        confirmed_close=100_500.0,
        direction_state="LONG_ONLY",
        trailing_ma_value=92_000.0,
        signal_atr=2_000.0,
        quantity=0.1,
        accrued_funding_ccy=9.0,
    )
    assert d_be.action == "MOVE_STOP_BREAKEVEN"
    assert abs(d_be.recommended_stop - exp_be) < 1e-4

    # 2. OKXDemoAutoTrader executes MOVE_STOP_BREAKEVEN on exchange & updates local ledger
    wh = DataWarehouse(cfg.system.data_dir)
    now_utc = pd.Timestamp.now(tz="UTC")
    last_1dutc = (now_utc.floor("24h") - pd.Timedelta("24h")).tz_localize(None)
    idx = pd.date_range(end=last_1dutc, periods=280, freq="D")
    close = np.linspace(65_000.0, 101_000.0, 280)
    btc_df = pd.DataFrame(
        {
            "open": close * 0.995,
            "high": close * 1.008,
            "low": close * 0.992,
            "close": close,
            "volume": np.full(280, 15_000.0),
            "bar_source": "okx:swap",
        },
        index=idx,
    )
    wh.save_ohlcv(Market.BTC, "BTC/USDT", btc_df, Timeframe.D1)

    ledger = PortfolioLedger(Path(cfg.system.data_dir) / "ledger.db", config=cfg)
    pos = ledger.open_manual_position(
        market=Market.BTC,
        symbol="BTC/USDT",
        direction=Direction.LONG,
        entry_price=90_000.0,
        quantity=0.10,
        stop_price=86_000.0,
        leverage=2.0,
        plan={"reason": "test", "initial_entry": "90000", "initial_stop": "86000", "invalidation": "86000"},
    )

    creds = OKXCredentials(api_key="demo_k1234", api_secret="demo_s1234", passphrase="p", simulated=True)
    adapter = MagicMock(spec=OKXExecutionAdapter)
    adapter.creds = creds
    adapter.get_account_balance.return_value = {"total_eq_usd": 15_000.0}
    adapter.discover_instruments.return_value = {
        "mapped_watchlist": [{"symbol": "BTC/USDT", "swap_inst_id": "BTC-USDT-SWAP"}]
    }
    adapter.get_instrument_spec.return_value = {
        "ct_val": 0.01,
        "lot_sz": 1.0,
        "min_sz": 1.0,
        "tick_sz": 0.1,
        "tick_sz_str": "0.1",
    }
    current_algo_sl = {"px": "86000"}

    def _mock_algos(_inst_id: str = "", *_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [
            {
                "algoId": "alg_1",
                "state": "live",
                "ordType": "conditional",
                "instId": "BTC-USDT-SWAP",
                "tdMode": "cross",
                "side": "sell",
                "posSide": "net",
                "reduceOnly": True,
                "sz": "10",
                "slTriggerPx": current_algo_sl["px"],
            }
        ]

    def _replace_sl(*, new_stop_loss_price: float, **_kw: Any) -> dict[str, Any]:
        current_algo_sl["px"] = str(round(new_stop_loss_price, 4))
        return {"algo_id": "alg_be_1"}

    adapter.get_open_positions.return_value = [
        {
            "inst_id": "BTC-USDT-SWAP",
            "inst_type": "SWAP",
            "direction": "LONG",
            "pos_side": "net",
            "mgn_mode": "cross",
            "quantity": 10.0,  # 10 contracts * 0.01 ctVal = 0.10 BTC
            "avg_price": 90_000.0,
            "mark_price": 101_000.0,
            "leverage": 2.0,
            "unrealized_pnl": 1_100.0,
        }
    ]
    adapter.get_pending_orders.return_value = []
    adapter.get_pending_algo_orders.side_effect = _mock_algos
    adapter.all_pending_algos.side_effect = _mock_algos
    adapter.replace_position_stop_loss.side_effect = _replace_sl

    scanner = LiveSignalScanner(cfg, wh, ledger)
    trader = OKXDemoAutoTrader(cfg, wh, ledger, scanner, adapter)
    res = trader.run_cycle(
        scan_result={"entry_signals": [], "portfolio_risk": {"risk_halt_triggered": False}, "market_equity": {"BTC": 15_000.0}},
        push_webhooks=False,
    )
    be_actions = [a for a in res.get("actions", []) if a.get("action") == "AUTO_MOVE_BREAKEVEN"]
    assert len(be_actions) == 1
    assert adapter.replace_position_stop_loss.called
    updated_pos = ledger.list_positions(status="OPEN")[0]
    assert int(updated_pos["breakeven_activated"]) == 1
    assert float(updated_pos["current_stop_price"]) > 90_000.0


def test_a_share_industry_cap_and_pit_limit_locks(tmp_path: Path) -> None:
    """Verify A-share max_positions_per_industry=3 blocks 4th chip stock while admitting 1st pharma stock, plus limit-up/down & PIT revision audit."""
    cfg = load_config("config/default.yaml")
    assert cfg.framework.max_positions_per_industry == 3
    assert cfg.framework.enforce_cn_limit_locks is True

    # 4 semiconductor stocks + 1 pharma stock, ranked by strength
    syms = ["688981.SH", "688041.SH", "688256.SH", "002371.SZ", "600276.SH"]
    bars: dict[str, pd.DataFrame] = {}
    for idx_s, s in enumerate(syms):
        df = _synth_breakout_bars(160, base=100.0 + idx_s * 10.0)
        # Boost 60-day return in descending order so rank order is deterministic
        df.iloc[-1, df.columns.get_loc("close")] *= 1.08 - idx_s * 0.01
        df.iloc[-1, df.columns.get_loc("high")] = df.iloc[-1]["close"] * 1.005
        bars[s] = df

    bm = _synth_breakout_bars(160, base=3500.0)
    decisions = decide_bar_portfolio(
        config=cfg,
        market=Market.A_SHARE,
        visible_bars=bars,
        benchmark_bars=bm,
        global_equity_base=500_000.0,
        free_cash_ccy=500_000.0,
        market_equity_ccy=500_000.0,
    )
    by_sym = {d.symbol: d for d in decisions}
    # Top 3 chip stocks enter; 4th chip stock (002371.SZ) is blocked by INDUSTRY_CAP_REACHED; pharma stock (600276.SH) enters!
    chip_enters = [s for s in syms[:4] if by_sym[s].action == "ENTER"]
    chip_blocked = [s for s in syms[:4] if by_sym[s].block_reason == "INDUSTRY_CAP_REACHED"]
    assert len(chip_enters) == 3
    assert len(chip_blocked) == 1
    assert by_sym["600276.SH"].action == "ENTER"

    # Limit-up unbuyable & one-word limit-down unsellable rules + STAR 200-share lot
    assert round_cn_order_shares("688981.SH", 150) == 0
    assert round_cn_order_shares("688981.SH", 260) == 200
    assert round_cn_order_shares("600519.SH", 150) == 100
    assert is_limit_up_unbuyable(10.00, 11.00, 11.00, 11.00, "600519.SH") is True
    assert is_one_word_limit_down_unsellable(10.00, 9.00, 9.00, 9.00, "600519.SH") is True
    assert resolve_symbol_industry(Market.A_SHARE, "300999.SZ", name="某某半导体芯片") == "半导体与芯片"

    # PIT corporate-action qfq revision lineage logging
    old_df = _synth_breakout_bars(30, base=100.0)
    new_df = old_df.copy()
    new_df["close"] = new_df["close"] * 0.95  # 5% dividend qfq shift
    rev = audit_and_record_qfq_revision(old_df, new_df, symbol="600519.SH", data_dir=tmp_path)
    assert rev["revised"] is True
    assert (tmp_path / "pit_revisions.jsonl").exists()


def test_orderbook_spread_guard_ws_monitor_us_cash_adapter_and_fx_backup(tmp_path: Path) -> None:
    """Verify OKX spread collar, WS private event monitor, Alpaca US01 cash adapter, FX sync, funding accrual & encrypted offsite backup."""
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")

    # 1. Protected marketable limit price
    lim_long = OKXExecutionAdapter.compute_protected_limit_price(
        Direction.LONG, 100.0, slippage_bps=15.0, tick_sz_str="0.01"
    )
    lim_short = OKXExecutionAdapter.compute_protected_limit_price(
        Direction.SHORT, 100.0, slippage_bps=15.0, tick_sz_str="0.01"
    )
    assert lim_long == 100.15
    assert lim_short == 99.85

    # 2. OKX Private WebSocket login signature & event callback
    creds = OKXCredentials(api_key="k12345678", api_secret="s12345678", passphrase="p", simulated=True)
    login_frame = build_ws_login_payload(creds, timestamp_sec=1700000000)
    assert login_frame["op"] == "login" and login_frame["args"][0]["sign"]
    triggered: list[str] = []
    ws_mon = OKXPrivateWSMonitor(lambda: creds, lambda ch, _m: triggered.append(ch), min_callback_interval_sec=0.0)
    assert ws_mon.handle_raw_message(json.dumps({"event": "login", "code": "0"})) == "LOGIN_OK"
    assert ws_mon.handle_raw_message(
        json.dumps({"arg": {"channel": "orders-algo"}, "data": [{"instId": "BTC-USDT-SWAP", "state": "effective"}]})
    ) == "DATA:orders-algo"
    assert triggered == ["orders-algo"]

    # 3. Alpaca US01 zero-funding cash adapter (LONG-only, mandatory stop-loss, live hard-lock)
    unconf_alpaca = AlpacaUSCashAdapter(AlpacaCredentials(api_key="", api_secret="", paper=True))
    draft_ack = unconf_alpaca.submit_order(
        OrderIntent(
            timestamp=datetime.now(timezone.utc),
            market=Market.US_STOCK,
            symbol="NVDA",
            direction=Direction.LONG,
            quantity=10,
            order_type="LIMIT",
            limit_price=140.0,
            stop_price=128.0,
        )
    )
    assert draft_ack.status == "DRAFT_MANUAL"
    with pytest.raises(ValueError, match="只做多"):
        unconf_alpaca.submit_order(
            OrderIntent(
                timestamp=datetime.now(timezone.utc),
                market=Market.US_STOCK,
                symbol="NVDA",
                direction=Direction.SHORT,
                quantity=10,
                order_type="MARKET",
                stop_price=150.0,
            )
        )
    live_alpaca = AlpacaUSCashAdapter(AlpacaCredentials(api_key="ak", api_secret="as", paper=False), allow_live=False)
    with pytest.raises(ValueError, match="实盘硬锁"):
        live_alpaca.get_account_summary()

    # 4. Funding accrual from real archived Parquet + FX refresh + Encrypted Offsite Bundle
    f_dir = Path(cfg.system.data_dir) / "okx_funding"
    t_entry = pd.Timestamp("2026-12-20T00:00:00Z")
    t_settle = int(pd.Timestamp("2026-12-20T08:00:00Z").timestamp() * 1000)
    batch = pd.DataFrame({"funding_time_ms": [t_settle], "rate": [0.0005]})
    batch["timestamp"] = pd.to_datetime(batch["funding_time_ms"], unit="ms", utc=True).dt.tz_localize(None)
    batch["date"] = batch["timestamp"].dt.normalize()
    archive_funding_rates(out_dir=f_dir, inst_ids=["BTC-USDT-SWAP"], fetcher=lambda _i, _s: batch[COLUMNS])

    acc = compute_position_accrued_funding(
        data_dir=cfg.system.data_dir,
        market=Market.BTC,
        symbol="BTC/USDT",
        direction=Direction.LONG,
        notional_ccy=10_000.0,
        opened_at_iso=t_entry.isoformat(),
        closed_at_iso="2026-12-20T12:00:00Z",
    )
    assert acc["source"] == "OKX_ARCHIVED_REAL" and abs(acc["accrued_funding_ccy"] - 5.0) < 1e-4

    ledger = PortfolioLedger(Path(cfg.system.data_dir) / "ledger.db", config=cfg)
    fx_snap = refresh_fx_rates_snapshot(ledger, cfg, fetcher=lambda: (7.285, "mock_fx"))
    assert fx_snap["rates"]["USD"] == 7.285
    assert get_fx_snapshot_status(cfg, ledger)["rates"]["USDT"] == 7.285

    fkey = Fernet.generate_key().decode("utf-8")
    offsite_dir = tmp_path / "offsite_cos_bucket"
    bundle = create_encrypted_state_bundle(
        data_dir=cfg.system.data_dir,
        backup_dir=tmp_path / "local_backups",
        encrypt_key=fkey,
        offsite_copy_dir=offsite_dir,
    )
    assert bundle["encrypted"] is True
    assert bundle["offsite_status"] == "OFFSITE_SYNCED"
    assert "ledger.db" in bundle["included"] and "okx_funding/" in bundle["included"]
    assert (offsite_dir / bundle["encrypted_file"]).exists()

    # 5. Two-tier alert noise control
    disp = NotificationDispatcher({"enabled": True, "quiet_routine_noise": True, "wecom_url": ""})
    assert disp.dispatch("routine", "msg", level="INFO", force=False) == []


def test_new_modular_api_endpoints_playbook_ledger_attribution_and_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Playbook, One-Click Plan-to-Position (with chase guard), Strategy Ledger, Attribution, Worker & RBAC."""
    monkeypatch.setenv("REQUIRE_DASHBOARD_AUTH", "1")
    monkeypatch.setenv("DASHBOARD_USER", "admin_op")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "StrongPass!123")
    monkeypatch.setenv("DASHBOARD_READONLY_USER", "viewer_ro")
    monkeypatch.setenv("DASHBOARD_READONLY_PASSWORD", "ViewerPass!123")
    monkeypatch.setenv("QUANT_ENABLE_SCHEDULER", "0")

    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")

    # Write a fresh worker heartbeat
    worker = QuantBackgroundWorker(config_path=cfg_path, env_path=tmp_path / ".env")
    worker.write_heartbeat("RUNNING")
    assert read_worker_heartbeat(worker.ledger)["healthy"] is True

    client = TestClient(create_app(config_path=cfg_path, enable_scheduler=True, env_path=tmp_path / ".env"))
    op_hdr = {"Authorization": "Basic " + base64.b64encode(b"admin_op:StrongPass!123").decode()}
    ro_hdr = {"Authorization": "Basic " + base64.b64encode(b"viewer_ro:ViewerPass!123").decode()}

    # READONLY user can read all new GET endpoints
    for ep in (
        "/api/playbook/today",
        "/api/positions/attribution",
        "/api/strategy-ledger",
        "/api/ops/worker-status",
        "/api/ops/funding-status",
        "/api/ops/fx-status",
        "/api/ops/backup-status",
        "/api/brokers/us-cash/status",
    ):
        r = client.get(ep, headers=ro_hdr)
        assert r.status_code == 200, f"{ep}: {r.text}"

    assert client.get("/api/ops/worker-status", headers=ro_hdr).json()["architecture_mode"] == "DUAL_CONTAINER_WORKER"
    sl = client.get("/api/strategy-ledger", headers=ro_hdr).json()
    assert [s["id"] for s in sl["strategies"]] == ["AS01", "US01", "BTC01", "CM01"]

    # READONLY user blocked from POST /api/playbook/record-fill (403)
    fill_body = {
        "market": "A_SHARE",
        "symbol": "600519.SH",
        "direction": "LONG",
        "actual_fill_price": 1510.0,
        "planned_entry_price": 1500.0,
        "max_chase_open_price": 1520.0,
        "quantity": 100,
        "stop_price": 1440.0,
    }
    assert client.post("/api/playbook/record-fill", json=fill_body, headers=ro_hdr).status_code == 403

    # Chase guard rejects fill price exceeding max_chase_open_price
    over_chase = {**fill_body, "actual_fill_price": 1535.0}
    r_chase = client.post("/api/playbook/record-fill", json=over_chase, headers=op_hdr)
    assert r_chase.status_code == 400 and "追高保护拦截" in r_chase.text

    # Valid fill within max_chase_open_price opens local position and shows up in 3-part attribution
    r_ok = client.post("/api/playbook/record-fill", json=fill_body, headers=op_hdr)
    assert r_ok.status_code == 200, r_ok.text
    attr = client.get("/api/positions/attribution", headers=op_hdr).json()
    assert len(attr["open_positions"]) == 1
    assert attr["open_positions"][0]["attribution"]["implementation_shortfall_bps"] > 0
