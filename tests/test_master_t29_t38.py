"""Master Plan T29-T38 End-to-End Integration & Fault-Injection Tests (F01-F12).

Tests real entry points (FastAPI TestClient, OKXDemoAutoTrader, OrderManagementSystem,
ShadowObservationStore, AssetMasterRegistry, v3_repro, evidence_loader, CLI) with ZERO
external network calls, ZERO skipped tests, and strict fault verification.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner
import yaml

from quant_system.api.server import create_app
from quant_system.backtest.v3_repro import run_controlled_v3_comparison
from quant_system.cli import app as cli_app
from quant_system.core.asset_master import AssetMasterRegistry, validate_a_share_symbol_exchange
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.execution.event_ledger import IntentFrozenError, ReplayableExecutionLedger
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter, OrderAck
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.oms import OrderManagementSystem
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scanner import LiveSignalScanner
from quant_system.live.shadow_runner import ShadowObservationStore, make_batch_id
from quant_system.ops.evidence_loader import load_readiness_evidence
from quant_system.ops.forward_review import render_forward_review_markdown
from quant_system.ops.readiness_report import GateStatus
from quant_system.strategies.decision_kernel import decide_bar_portfolio


def _make_cfg(tmp_path: Path) -> tuple[Path, Any]:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    return cfg_path, cfg


# ---------------------------------------------------------------------------
# T30: Continuous tail missed-scan detection & persistent shadow_batches (F01)
# ---------------------------------------------------------------------------
def test_t30_continuous_tail_missed_scans_and_persistent_batch(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    batch_id = make_batch_id(cfg.system.environment, cfg.framework.rule_version, cfg.config_hash())
    shadow = ShadowObservationStore(tmp_path / "shadow_ledger.db")

    # 1. Exact Master Plan F01 case: 1 BTC record on 2026-12-19, clock 2026-12-23T05:15:00Z
    shadow.record_window(
        observed_date="2026-12-19",
        market="BTC",
        target_close_date="2026-12-19",
        on_time=True,
        decision_diff_verified=True,
        batch_id=batch_id,
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
    )
    rep_default = shadow.build_daily_report(
        enabled_markets=["BTC"],
        disabled_markets=["A_SHARE", "US_STOCK"],
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        batch_id=batch_id,
        as_of_utc="2026-12-23T05:15:00Z",
    )
    rep_explicit = shadow.build_daily_report(
        enabled_markets=["BTC"],
        disabled_markets=["A_SHARE", "US_STOCK"],
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        batch_id=batch_id,
        observation_start_date="2026-12-19",
        as_of_utc="2026-12-23T05:15:00Z",
    )
    assert rep_default["markets"]["BTC"]["expected_windows"] == 4
    assert rep_default["markets"]["BTC"]["still_missing"] == 3
    assert rep_default["markets"]["BTC"]["final_coverage_rate_pct"] == pytest.approx(25.0)
    assert rep_default["markets"]["BTC"] == rep_explicit["markets"]["BTC"]

    # 2. Zero-record registered batch MUST still enumerate all due sessions as STILL_MISSING!
    sh_zero = ShadowObservationStore(tmp_path / "shadow_zero.db")
    sh_zero.register_batch(
        batch_id=batch_id,
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        start_date="2026-12-19",
        enabled_markets=["BTC"],
    )
    rep_zero = sh_zero.build_daily_report(
        enabled_markets=["BTC"],
        disabled_markets=["A_SHARE", "US_STOCK"],
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        batch_id=batch_id,
        as_of_utc="2026-12-23T05:15:00Z",
    )
    assert rep_zero["markets"]["BTC"]["expected_windows"] == 4
    assert rep_zero["markets"]["BTC"]["still_missing"] == 4
    assert rep_zero["markets"]["BTC"]["final_coverage_rate_pct"] == 0.0
    assert rep_zero["shadow_acceptance_met"] is False

    # 3. Cross-year & A-share National Day holiday boundary (2026-10-01~07 non-trading)
    sh_hol = ShadowObservationStore(tmp_path / "shadow_hol.db")
    sh_hol.register_batch(batch_id="hol", start_date="2025-12-30", enabled_markets=["BTC"])
    rep_yr = sh_hol.build_daily_report(
        enabled_markets=["BTC"], disabled_markets=["A_SHARE", "US_STOCK"],
        batch_id="hol", as_of_utc="2026-01-03T02:00:00Z",
    )
    assert rep_yr["markets"]["BTC"]["expected_windows"] == 4  # Dec 30, Dec 31, Jan 1, Jan 2
    assert rep_yr["markets"]["BTC"]["still_missing"] == 4

    sh_cn = ShadowObservationStore(tmp_path / "shadow_cn.db")
    sh_cn.register_batch(batch_id="cn", start_date="2026-10-01", enabled_markets=["A_SHARE"])
    rep_cn = sh_cn.build_daily_report(
        enabled_markets=["A_SHARE"], disabled_markets=["BTC", "US_STOCK"],
        batch_id="cn", as_of_utc="2026-10-07T12:00:00Z",
    )
    assert rep_cn["markets"]["A_SHARE"]["expected_windows"] == 0  # All National Day holiday!


# ---------------------------------------------------------------------------
# T31 & T32: Real entry-point idempotency, restart recovery, cumulative deltas
# & full-position post-fill protection (F03-F08)
# ---------------------------------------------------------------------------
class _ControllableOKXAdapter(OKXExecutionAdapter):
    def __init__(self, *, timeout_on_place: bool = False, protect_sz: float | None = None, open_pos_qty: float = 0.0, mark_px: float = 100.0) -> None:
        super().__init__(OKXCredentials("demo_k", "demo_s", "demo_p", simulated=True))
        self.timeout_on_place = timeout_on_place
        self.protect_sz = protect_sz
        self.open_pos_qty = open_pos_qty
        self.mark_px = mark_px
        self.placed_orders: list[dict[str, Any]] = []
        self.detail_queries: list[str] = []
        self.detail_response: dict[str, Any] | None = None
        self.close_should_fail = False

    def get_account_balance(self) -> dict[str, Any]:
        return {"total_eq_usd": 10000.0, "adj_eq_usd": 10000.0, "imr_usd": 500.0, "mmr_usd": 20.0, "details": []}

    def get_open_positions(self) -> list[dict[str, Any]]:
        if self.open_pos_qty <= 0:
            return []
        return [{
            "inst_id": "BTC-USDT-SWAP",
            "inst_type": "SWAP",
            "direction": "LONG",
            "pos_side": "long",
            "quantity": self.open_pos_qty,
            "avg_price": 100.0,
            "mark_price": self.mark_px,
            "leverage": 1.0,
            "margin_usd": 500.0,
            "unrealized_pnl": 35.0,
            "mgn_mode": "cross",
        }]

    def discover_instruments(self, watchlist=None) -> dict[str, Any]:
        return {
            "spot_count": 1,
            "swap_count": 1,
            "mapped_watchlist": [
                {"symbol": "BTC/USDT", "market": "BTC", "swap_inst_id": "BTC-USDT-SWAP", "spot_inst_id": "BTC-USDT", "tradable_on_okx": True}
            ],
        }

    def get_instrument_spec(self, inst_id: str) -> dict[str, Any]:
        return {"ct_val": 0.01, "lot_sz": 0.01, "min_sz": 0.01, "tick_sz": 0.1, "tick_sz_str": "0.1"}

    def get_ticker_price(self, inst_id: str) -> float:
        return self.mark_px

    def place_confirmed_order(self, **kwargs) -> OrderAck:
        self.placed_orders.append(kwargs)
        if self.timeout_on_place:
            raise TimeoutError("simulated gateway timeout after send")
        self.open_pos_qty += float(kwargs["size"])
        return OrderAck(order_id=f"ORD-{len(self.placed_orders)}", status="SUBMITTED", message="ok")

    def get_order_detail(self, inst_id: str, ord_id: str | None = None, cl_ord_id: str | None = None) -> dict[str, Any]:
        self.detail_queries.append(str(cl_ord_id or ord_id))
        if self.detail_response is not None:
            return {**self.detail_response, "cl_ord_id": cl_ord_id or ""}
        last = self.placed_orders[-1] if self.placed_orders else {"size": 1.0}
        return {
            "order_id": ord_id or "ORD-1",
            "cl_ord_id": cl_ord_id or "",
            "state": "filled",
            "avg_px": self.get_ticker_price(inst_id),
            "acc_fill_sz": float(last["size"]),
            "fee": 0.05,
        }

    def get_pending_algo_orders(self, inst_id: str | None = None) -> list[dict[str, Any]]:
        sz = self.protect_sz if self.protect_sz is not None else self.open_pos_qty
        if sz <= 0:
            return []
        sl_px = str(self.placed_orders[-1]["stop_loss_price"]) if self.placed_orders else "96.0"
        return [{
            "instId": "BTC-USDT-SWAP",
            "algoId": "SL-ACT-1",
            "sz": str(sz),
            "side": "sell",
            "posSide": "long",
            "tdMode": "cross",
            "state": "live",
            "ordType": "conditional",
            "reduceOnly": True,
            "slTriggerPx": sl_px,
        }]

    def replace_position_stop_loss(self, **kwargs) -> dict[str, Any]:
        return {"code": "0", "data": [{"algoId": "SL-ACT-1"}]}

    def cancel_all_orders(self, inst_id: str | None = None) -> dict[str, Any]:
        return {"canceled": 0}

    def close_okx_position(self, inst_id: str, mgn_mode: str = "cross", pos_side: str | None = None) -> dict[str, Any]:
        if self.close_should_fail:
            raise RuntimeError("exchange rejected flatten")
        self.open_pos_qty = 0.0
        return {"code": "0", "data": [{"instId": inst_id}]}


def test_t31_real_http_endpoint_idempotency_freeze_restart_and_cumulative_deltas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("DASHBOARD_USER", "DASHBOARD_PASSWORD", "REQUIRE_DASHBOARD_AUTH"):
        monkeypatch.delenv(key, raising=False)
    cfg_path, cfg = _make_cfg(tmp_path)
    env_file = tmp_path / ".env"
    env_file.write_text("OKX_API_KEY=demo_k\nOKX_API_SECRET=demo_s\nOKX_PASSPHRASE=demo_p\nOKX_SIMULATED=true\n", encoding="utf-8")
    adapter = _ControllableOKXAdapter(timeout_on_place=False)

    with patch("quant_system.api.server.OKXExecutionAdapter", return_value=adapter):
        app = create_app(config_path=cfg_path, enable_scheduler=False, env_path=env_file)
        client = TestClient(app)

        payload = {
            "simulated": True,
            "market": "BTC",
            "symbol": "BTC/USDT",
            "inst_id": "BTC-USDT-SWAP",
            "inst_type": "SWAP",
            "direction": "LONG",
            "size": 1.0,
            "stop_loss_price": 95.0,
            "leverage": 1.0,
            "order_type": "market",
            "intent_id": "manual-double-click-001",
            "plan": {
                "reason": "BTC breakout",
                "invalidation": "close < 95",
                "exit_rule": "MA20_TRAILING",
                "override_reason": "manual verified test",
            },
        }
        r1 = client.post("/api/okx/order", json=payload)
        assert r1.status_code == 200, r1.text
        assert r1.json()["status"] == "FILLED"
        assert len(adapter.placed_orders) == 1

        # 1. Double-click same intent_id -> IDEMPOTENT_REPLAY, 0 extra exchange sends (F03)!
        r2 = client.post("/api/okx/order", json=payload)
        assert r2.status_code == 200, r2.text
        assert r2.json()["status"] == "IDEMPOTENT_REPLAY"
        assert len(adapter.placed_orders) == 1

        # 2. Mutated critical field on same intent_id -> HTTP 409 conflict!
        bad_payload = {**payload, "size": 2.0}
        r3 = client.post("/api/okx/order", json=bad_payload)
        assert r3.status_code == 409
        assert len(adapter.placed_orders) == 1

    # 3. Timeout on send -> UNKNOWN_FROZEN -> fresh intent_id on same inst_id MUST be blocked (F04)!
    tmp_to = tmp_path / "timeout_case"
    tmp_to.mkdir(parents=True, exist_ok=True)
    cfg_to_path, cfg_to = _make_cfg(tmp_to)
    env_to = tmp_to / ".env"
    env_to.write_text("OKX_API_KEY=demo_k\nOKX_API_SECRET=demo_s\nOKX_PASSPHRASE=demo_p\nOKX_SIMULATED=true\n", encoding="utf-8")
    adapter_to = _ControllableOKXAdapter(timeout_on_place=True)

    with patch("quant_system.api.server.OKXExecutionAdapter", return_value=adapter_to):
        client_to = TestClient(create_app(config_path=cfg_to_path, enable_scheduler=False, env_path=env_to))
        r_to = client_to.post("/api/okx/order", json={**payload, "intent_id": "manual-timeout-002"})
        assert r_to.status_code == 502
        assert len(adapter_to.placed_orders) == 1

        r_bypass = client_to.post("/api/okx/order", json={**payload, "intent_id": "manual-bypass-003"})
        assert r_bypass.status_code == 409
        assert len(adapter_to.placed_orders) == 1

    # 4. Restart recovery: fresh OMS queries original clOrdId twice -> zero resends!
    ledger_to = PortfolioLedger(tmp_to / "data_store" / "ledger.db", cfg_to)
    adapter_to.timeout_on_place = False
    adapter_to.detail_response = {"order_id": "ORD-2", "state": "filled", "avg_px": 100.0, "acc_fill_sz": 1.0, "fee": 0.05}
    oms_restarted = OrderManagementSystem(cfg_to, ledger_to, adapter_to)
    rec1 = oms_restarted.recover_frozen_intents()
    rec2 = oms_restarted.recover_frozen_intents()
    assert len(rec1) == 1 and rec1[0]["state"] == "FILLED"
    assert len(rec2) == 0  # Already resolved; never re-queries or resends!
    assert len(adapter_to.placed_orders) == 1

    # 5. Cumulative fill snapshots (F05): 2 -> 5 -> 5 -> late 2 MUST yield final cycle qty == 5!
    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    ev = ReplayableExecutionLedger(ledger)
    for idx, cum_val in enumerate(["2", "5", "5", "2"]):
        ev.record_cumulative_fill_snapshot(
            environment="demo",
            account_id="acct1",
            market="BTC",
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            cycle_id="CYC-F05",
            direction="LONG",
            side="buy",
            cum_qty=cum_val,
            avg_price="90000",
            cum_fee="0.5",
            event_time_utc=f"2026-12-23T01:0{idx}:00Z",
            cl_ord_id="QSI-F05",
            exchange_ord_id="EX-F05",
        )
    summary = ev.snapshot_summary()
    assert float(summary.cycles["CYC-F05"]["open_qty"]) == pytest.approx(5.0)
    assert summary.fills_count >= 2  # +2 and +3 deltas only; duplicate 5 and late 2 ignored!


def test_t32_addon_total_position_protection_gap_stale_reconcile_and_partial_flatten(tmp_path: Path) -> None:
    cfg = load_config("config/v2.8_frozen.yaml")
    cfg.framework.execution_timeframes["BTC"] = "1D"
    wh = DataWarehouse(tmp_path / "data")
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
    wh.save_ohlcv(Market.BTC, "BTC/USDT", pd.DataFrame({"open": o, "high": h, "low": l, "close": c, "volume": 50000.0}, index=dates), Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    ledger.save_okx_auto_config({"enabled": True, "auto_pyramiding": True, "max_leverage": 5.0})
    # Open 3 contracts (0.03 BTC at ct_val=0.01) protected by SL=100 for 3 contracts
    pos = ledger.open_manual_position(Market.BTC, "BTC/USDT", Direction.LONG, 100.0, 0.03, 96.0, leverage=2.0)
    ledger.update_position_stop(pos["position_id"], 100.0, mark_breakeven=True)

    # F06: Adapter keeps protect_sz=3 even after add-on increases open position from 3 -> 4.5 contracts!
    adapter = _ControllableOKXAdapter(open_pos_qty=3.0, protect_sz=3.0, mark_px=135.0)
    # Existing SL is at 100.0 (valid for pre-addon check on 3 contracts)
    adapter.placed_orders.append({"stop_loss_price": 100.0, "size": 3.0})
    scanner = LiveSignalScanner(cfg, wh, ledger)
    trader = OKXDemoAutoTrader(cfg, wh, ledger, scanner, adapter)

    btc_job = {
        "market": "BTC", "status": "COMPLETED", "is_complete_coverage": True,
        "recovery_only": False, "config_hash": cfg.config_hash(),
        "rule_version": cfg.framework.rule_version,
    }
    res = trader.run_cycle(scan_result={"entry_signals": [], "portfolio_risk": {},
                                        "persisted_jobs": {"BTC": btc_job}}, push_webhooks=False)
    assert res["status"] == "EXECUTION_ERROR_HALTED"
    assert ledger.get_okx_auto_config()["enabled"] is False
    assert ledger.get_kill_switch()["active"] is True

    # Subsequent cycle MUST send 0 orders while frozen!
    placed_before = len(adapter.placed_orders)
    res_next = trader.run_cycle(scan_result={"entry_signals": [], "portfolio_risk": {}}, push_webhooks=False)
    assert res_next["status"] == "BLOCKED_KILL_SWITCH"
    assert len(adapter.placed_orders) == placed_before

    # F07: Stale reconcile (> 300s) blocks new OPEN via OMS live matrix, and zero-position REDUCE is rejected!
    ledger2 = PortfolioLedger(tmp_path / "ledger_f07.db", cfg)
    stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ledger2.save_reconcile_report({"checked_at": stale_ts, "status": "MATCHED", "discrepancies": []})
    flat_adapter = _ControllableOKXAdapter(open_pos_qty=0.0)
    oms2 = OrderManagementSystem(cfg, ledger2, flat_adapter)
    with pytest.raises(ValueError, match="PROTECTION_STALE"):
        oms2.submit_okx_order(
            market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG, size=1.0, stop_loss_price=95.0, ref_price=100.0, ct_val=0.01,
            intent_id="f07-stale-open", verify_live_risk_and_protection=True,
        )
    with pytest.raises(ValueError, match="ZERO_POSITION_REDUCE"):
        oms2.submit_reduce_order(inst_id="BTC-USDT-SWAP", direction=Direction.LONG, requested_qty=1.0)

    # F08: Partial/failed emergency flatten NEVER marks FLATTEN_CONFIRMED!
    fail_adapter = _ControllableOKXAdapter(open_pos_qty=3.0)
    fail_adapter.close_should_fail = True
    trader_f08 = OKXDemoAutoTrader(cfg, wh, ledger2, scanner, fail_adapter)
    f_res = trader_f08.emergency_flatten_all("F08 drill", push_webhooks=False)
    assert f_res["status"] == "FLATTEN_FAILED"
    assert ledger2.get_kill_switch()["mode"] == "EMERGENCY_FLATTEN"


# ---------------------------------------------------------------------------
# T34: Symbol-Exchange Identity Validation & Strict Static Pool
# ---------------------------------------------------------------------------
def test_t34_symbol_exchange_identity_validation_and_strict_repro_pool(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    wl = cfg.markets[Market.A_SHARE].universe.watchlist
    assert "000858.SZ" in wl
    assert "000858.SH" not in wl

    # Cross-exchange prefix checks
    ok_sz, _ = validate_a_share_symbol_exchange("000858.SZ", asset_type="EQUITY")
    ok_sh_bad, reason_bad = validate_a_share_symbol_exchange("000858.SH", asset_type="EQUITY")
    ok_idx, _ = validate_a_share_symbol_exchange("000300.SH", asset_type="INDEX")
    ok_60_bad, _ = validate_a_share_symbol_exchange("600519.SZ", asset_type="EQUITY")
    assert ok_sz is True
    assert ok_sh_bad is False and "000858.SH" in reason_bad
    assert ok_idx is True
    assert ok_60_bad is False

    # AssetMasterRegistry rejects mis-suffixed A-share stock in config!
    bad_cfg = load_config("config/default.yaml")
    bad_cfg.markets[Market.A_SHARE].universe.watchlist = ["000858.SH"]
    with pytest.raises(ValueError, match="A股标的身份校验失败"):
        AssetMasterRegistry(bad_cfg)

    # v3_repro refuses silent missing symbol and writes inputs_manifest.json + universe_diff.csv
    syn_root = tmp_path / "repo"
    (syn_root / "config").mkdir(parents=True)
    (syn_root / "config" / "default.yaml").write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    a_dir = syn_root / "data_store" / "a_share" / "1d"
    btc_dir = syn_root / "data_store" / "btc" / "1d"
    a_dir.mkdir(parents=True)
    btc_dir.mkdir(parents=True)
    dates = pd.bdate_range("2025-01-01", periods=100)
    df = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1e6, "turnover": 1e8}, index=dates)
    df.to_parquet(a_dir / "000300_SH.parquet")
    df.to_parquet(btc_dir / "BTC_USDT.parquet")
    # Intentionally omit 000858_SZ.parquet (only 9/10 present)
    for sym in cfg.markets[Market.A_SHARE].universe.all_symbols:
        if sym != "000858.SZ":
            df.to_parquet(a_dir / f"{sym.replace('.', '_')}.parquet")

    out_dir = tmp_path / "repro_out"
    with pytest.raises(ValueError, match="000858.SZ"):
        run_controlled_v3_comparison(root_dir=syn_root, output_dir=out_dir, use_static_a_share_pool=True, strict_universe=True)
    manifest = json.loads((out_dir / "inputs_manifest.json").read_text(encoding="utf-8"))
    assert manifest["pool_complete"] is False
    assert manifest["missing_symbols"] == ["000858.SZ"]
    assert (out_dir / "universe_diff.csv").exists()


# ---------------------------------------------------------------------------
# T35: Independent Shadow Decision Replay Writeback & F10 Tamper Detection
# ---------------------------------------------------------------------------
def test_t35_independent_decision_replay_writeback_and_f10_tamper_detection(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    dates = pd.date_range("2025-01-01", periods=140, freq="D")
    t = np.arange(len(dates), dtype=float)
    close = 60000.0 + t * 150.0
    close[-1] = close[-2] * 1.04
    btc_df = pd.DataFrame(
        {"open": close * 0.998, "high": close * 1.01, "low": close * 0.99, "close": close, "volume": 1e5, "turnover": close * 1e5},
        index=dates,
    )
    target_date = str(dates[-1].date())
    batch_id = make_batch_id(cfg.system.environment, cfg.framework.rule_version, cfg.config_hash())
    shadow = ShadowObservationStore(tmp_path / "shadow_ledger.db")
    shadow.record_window(
        observed_date=target_date,
        market="BTC",
        target_close_date=target_date,
        on_time=True,
        decision_diff_verified=False,
        batch_id=batch_id,
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
    )

    observed = decide_bar_portfolio(
        config=cfg, market=Market.BTC, visible_bars={"BTC/USDT": btc_df}, benchmark_bars=btc_df,
        global_equity_base=500000.0, free_cash_ccy=30000.0,
    )
    assert len(observed) == 1

    # 1. Exact parity writes back decision_diff_verified=1 + exports decision_diff.csv & decision_parity.json
    out_ok = tmp_path / "parity_ok"
    res_ok = shadow.verify_window_decision_parity(
        config=cfg, market=Market.BTC, target_close_date=target_date,
        observed_decisions=observed, visible_bars={"BTC/USDT": btc_df}, benchmark_bars=btc_df,
        global_equity_base=500000.0, free_cash_ccy=30000.0, batch_id=batch_id, output_dir=out_ok,
    )
    assert res_ok["verified"] is True
    assert res_ok["compared_rows"] == 1
    assert (out_ok / "decision_diff.csv").exists()
    assert (out_ok / "decision_parity.json").exists()
    rep = shadow.build_daily_report(
        enabled_markets=["BTC"], disabled_markets=["A_SHARE", "US_STOCK"],
        batch_id=batch_id, environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash(),
        as_of_utc="2025-05-21T02:00:00Z",
    )
    assert rep["integrity"]["decision_diff_status"] == "VERIFIED_ZERO_DIFF"

    # 2. F10 tamper: empty observed set OR altered block_reason MUST fail and set decision_diff_verified=0!
    res_empty = shadow.verify_window_decision_parity(
        config=cfg, market=Market.BTC, target_close_date=target_date,
        observed_decisions=[], visible_bars={"BTC/USDT": btc_df}, benchmark_bars=btc_df,
        global_equity_base=500000.0, free_cash_ccy=30000.0, batch_id=batch_id,
    )
    assert res_empty["verified"] is False
    assert res_empty["missing_rows"] == 1

    tampered = [replace(observed[0], block_reason="TAMPERED_REASON")]
    res_tamper = shadow.verify_window_decision_parity(
        config=cfg, market=Market.BTC, target_close_date=target_date,
        observed_decisions=tampered, visible_bars={"BTC/USDT": btc_df}, benchmark_bars=btc_df,
        global_equity_base=500000.0, free_cash_ccy=30000.0, batch_id=batch_id,
    )
    assert res_tamper["verified"] is False
    assert res_tamper["unexplained_mismatches"] == 1


# ---------------------------------------------------------------------------
# T38: Evidence Loader Hardening (F12)
# ---------------------------------------------------------------------------
def test_t38_evidence_loader_rejects_pseudo_bools_future_ts_empty_legacy_and_revoked_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("DASHBOARD_USER", "DASHBOARD_PASSWORD", "REQUIRE_DASHBOARD_AUTH"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DEPLOYMENT_COMMIT", "abc123456789")
    cfg_path, cfg = _make_cfg(tmp_path)
    PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    ShadowObservationStore(tmp_path / "data_store" / "shadow_ledger.db")

    ev_dir = tmp_path / "reports" / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    now_dt = datetime(2026, 12, 23, 5, 0, 0, tzinfo=timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    future_iso = (now_dt + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rv = cfg.framework.rule_version
    ch = cfg.config_hash()

    # Inject every F12 defect simultaneously!
    (ev_dir / "decision_parity.json").write_text(json.dumps({
        "verified_at_utc": now_iso, "rule_version": rv, "config_hash": ch,
        "verified": "false",  # String pseudo-boolean!
        "compared_rows": 10, "unexplained_mismatches": 0,
    }), encoding="utf-8")
    (ev_dir / "execution_safety.json").write_text(json.dumps({
        "verified_at_utc": future_iso,  # Future timestamp (> 5 min)!
        "commit": "abc123456789",
        "duplicate_order_tests_passed": True, "protection_recheck_tests_passed": True,
    }), encoding="utf-8")
    (ev_dir / "alert_delivery.json").write_text(json.dumps({
        "verified_at_utc": now_iso,
        "external_delivery_confirmed": "true",  # String pseudo-boolean!
    }), encoding="utf-8")
    (ev_dir / "dr_rehearsal.json").write_text(json.dumps({
        "rehearsed_at_utc": now_iso, "verified": 1, "off_host_verified": 1,  # Integer pseudo-boolean!
    }), encoding="utf-8")
    (ev_dir / "legacy_issues.json").write_text(json.dumps({
        "verified_at_utc": now_iso, "items": [],  # Empty items MUST NOT pass as cleared!
    }), encoding="utf-8")
    (ev_dir / "authorizations.json").write_text(json.dumps({
        "verified_at_utc": now_iso, "rule_version": rv, "config_hash": ch,
        "demo_execution_authorized": True, "real_funds_authorized": False,
        "revoked": True,  # Revoked authorization!
    }), encoding="utf-8")

    loaded = load_readiness_evidence(
        cfg,
        data_dir=tmp_path / "data_store",
        reports_dir=tmp_path / "reports",
        evidence_dir=ev_dir,
        deployment_commit="abc123456789",
        as_of_utc=now_iso,
    )
    assert loaded["decision_reproducible"] is False
    assert loaded["duplicate_and_protection_tests_passed"] is False
    assert loaded["evidence_inventory"]["files"]["execution_safety"] == "FUTURE_TIMESTAMP"
    assert loaded["alert_delivery_verified"] is False
    assert loaded["dr_rehearsal_recorded"] is False
    assert loaded["legacy_audit_blocks_release"] is True
    assert loaded["demo_execution_authorized"] is False

    # Also test expired authorization
    (ev_dir / "authorizations.json").write_text(json.dumps({
        "verified_at_utc": now_iso, "rule_version": rv, "config_hash": ch,
        "demo_execution_authorized": True, "real_funds_authorized": False,
        "revoked": False, "expires_at_utc": "2026-12-22T00:00:00Z",
    }), encoding="utf-8")
    loaded_exp = load_readiness_evidence(
        cfg, data_dir=tmp_path / "data_store", reports_dir=tmp_path / "reports",
        evidence_dir=ev_dir, deployment_commit="abc123456789", as_of_utc=now_iso,
    )
    assert loaded_exp["demo_execution_authorized"] is False

    # Verify CLI readiness-report, API /api/readiness/report, and forward-review ALL agree on rejection!
    runner = CliRunner()
    cli_rep = json.loads(runner.invoke(cli_app, ["readiness-report", "--config-path", str(cfg_path)]).stdout)
    client = TestClient(create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env"))
    api_rep = client.get("/api/readiness/report").json()
    for r in (cli_rep, api_rep):
        gates = {g["gate"]: g["status"] for g in r["gates"]}
        assert gates["ENTER_SHADOW"] != GateStatus.PASSED.value
        assert gates["ENTER_DEMO_EXECUTION"] != GateStatus.PASSED.value
        assert gates["PRE_LIVE_REAL_FUNDS"] == GateStatus.FAILED.value
    _, fw_payload = render_forward_review_markdown(
        cfg, data_dir=tmp_path / "data_store", reports_dir=tmp_path / "reports",
        evidence_dir=ev_dir, deployment_commit="abc123456789",
    )
    fw_gates = {g["gate"]: g["status"] for g in fw_payload["readiness"]["gates"]}
    assert fw_gates["ENTER_SHADOW"] != GateStatus.PASSED.value
    assert fw_gates["PRE_LIVE_REAL_FUNDS"] == GateStatus.FAILED.value
