"""Comprehensive M2 (T04, T05, T06, T07, T08) fault-injection & safety matrix test suite."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
import zipfile

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import pandas as pd
import pytest
import yaml

from quant_system.api.security import (
    ROLE_OPERATOR,
    ROLE_READONLY,
    check_csrf_origin,
    check_role_permission,
    redact_secrets,
    safe_resolve_under,
    validate_zip_bundle,
)
from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.core.config_audit import ConfigAuditManager
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.execution.event_ledger import IntentFrozenError, ReplayableExecutionLedger
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.market_clock import (
    CalendarCoverageError,
    calendar_status,
    latest_bar,
    session_close_utc,
)
from quant_system.live.watchdog import AlertLifecycleManager, ExternalWatchdog
from quant_system.ops.dr_rehearsal import (
    check_reports_capacity,
    encrypt_backup,
    rehearse_isolated_restore,
    sha256_file,
)
from quant_system.risk.account_risk import (
    ProtectionState,
    compute_cashflow_adjusted_strategy_pnl,
    evaluate_risk_matrix,
    is_account_continuity_verified,
    record_account_cashflow,
    verify_post_fill_protection,
)


def _cfg(tmp_path: Path):
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    return cfg


# --- T04: Replayable Execution Event Ledger ---

def test_t04_replay_3x_out_of_order_partial_pyramid_late_fee_and_discrepancy(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    evl = ReplayableExecutionLedger(ledger, rounding_tolerance=Decimal("0.01"))

    # Stable intent persisted before sending; UNKNOWN/TIMEOUT freezes intent against re-issue
    it = evl.prepare_intent(
        intent_id="intent_btc_1",
        environment="demo",
        account_id="acct_demo_1",
        market="BTC",
        symbol="BTC/USDT",
        inst_id="BTC-USDT-SWAP",
        direction="LONG",
    )
    evl.mark_intent_state("intent_btc_1", "UNKNOWN_FROZEN", reason="disconnect_after_ack")
    with pytest.raises(IntentFrozenError):
        evl.prepare_intent(
            intent_id="intent_btc_1",
            environment="demo",
            account_id="acct_demo_1",
            market="BTC",
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            direction="LONG",
        )

    # Stream with partial fills, pyramid add-on, partial exit, final exit, late funding & duplicates/reordering
    base_events = [
        # Late funding arrives first (out-of-order!)
        {"kind": "FEE", "environment": "demo", "account_id": "acct_demo_1", "exchange_event_id": "bill_fund_1", "market": "BTC", "symbol": "BTC/USDT", "inst_id": "BTC-USDT-SWAP", "cycle_id": "cyc_1", "direction": "LONG", "fee_type": "FUNDING", "amount": "-0.50", "currency": "USDT", "event_time_utc": "2026-12-20T08:00:00Z", "ct_val": "0.01"},
        # Final exit before partial exit (out-of-order!)
        {"kind": "FILL", "environment": "demo", "account_id": "acct_demo_1", "exchange_event_id": "tr_exit_2", "market": "BTC", "symbol": "BTC/USDT", "inst_id": "BTC-USDT-SWAP", "cycle_id": "cyc_1", "direction": "LONG", "side": "sell", "qty": "9", "price": "52000", "fee": "-0.45", "currency": "USDT", "event_time_utc": "2026-12-21T02:00:00Z", "ct_val": "0.01"},
        # Initial entry partial fill 1 & 2
        {"kind": "FILL", "environment": "demo", "account_id": "acct_demo_1", "exchange_event_id": "tr_open_1", "market": "BTC", "symbol": "BTC/USDT", "inst_id": "BTC-USDT-SWAP", "cycle_id": "cyc_1", "direction": "LONG", "side": "buy", "qty": "4", "price": "50000", "fee": "-0.20", "currency": "USDT", "event_time_utc": "2026-12-19T01:00:00Z", "ct_val": "0.01"},
        {"kind": "FILL", "environment": "demo", "account_id": "acct_demo_1", "exchange_event_id": "tr_open_2", "market": "BTC", "symbol": "BTC/USDT", "inst_id": "BTC-USDT-SWAP", "cycle_id": "cyc_1", "direction": "LONG", "side": "buy", "qty": "6", "price": "50000", "fee": "-0.30", "currency": "USDT", "event_time_utc": "2026-12-19T01:00:05Z", "ct_val": "0.01"},
        # Pyramid add-on
        {"kind": "FILL", "environment": "demo", "account_id": "acct_demo_1", "exchange_event_id": "tr_add_1", "market": "BTC", "symbol": "BTC/USDT", "inst_id": "BTC-USDT-SWAP", "cycle_id": "cyc_1", "direction": "LONG", "side": "buy", "qty": "5", "price": "51500", "fee": "-0.25", "currency": "USDT", "event_time_utc": "2026-12-20T01:00:00Z", "ct_val": "0.01"},
        # Partial exit
        {"kind": "FILL", "environment": "demo", "account_id": "acct_demo_1", "exchange_event_id": "tr_exit_1", "market": "BTC", "symbol": "BTC/USDT", "inst_id": "BTC-USDT-SWAP", "cycle_id": "cyc_1", "direction": "LONG", "side": "sell", "qty": "6", "price": "52000", "fee": "-0.30", "currency": "USDT", "event_time_utc": "2026-12-20T12:00:00Z", "ct_val": "0.01"},
    ]

    # Replay 3 times (including reversed & duplicated stream) -> identical results!
    s1 = evl.replay_events(base_events)
    s2 = evl.replay_events(list(reversed(base_events)) + base_events[:2])
    # Restart DB connection for 3rd replay
    evl_restarted = ReplayableExecutionLedger(PortfolioLedger(tmp_path / "ledger.db", cfg), rounding_tolerance=Decimal("0.01"))
    s3 = evl_restarted.replay_events(base_events)

    assert s1 == s2 == s3
    assert s1.fills_count == 5
    assert s1.fee_events_count == 1
    cyc = s1.cycles["cyc_1"]
    assert cyc["status"] == "CLOSED"
    assert Decimal(cyc["open_qty"]) == Decimal("0")
    # Weighted avg entry = (10*50000 + 5*51500)/15 = 50500; exit 15 @ 52000 -> gross = +225.00; fees = -1.50; funding = -0.50 -> net = 223.00 USDT!
    assert Decimal(cyc["avg_entry"]) == Decimal("50500")
    assert Decimal(cyc["realized_pnl"]) == Decimal("223.00")

    # Within tolerance -> no discrepancy; outside tolerance -> queued cleanly
    assert evl_restarted.check_exchange_net_discrepancy(cycle_id="cyc_1", exchange_net_pnl="223.005") is None
    disc = evl_restarted.check_exchange_net_discrepancy(cycle_id="cyc_1", exchange_net_pnl="220.49")
    assert disc is not None
    assert len(evl_restarted.list_discrepancies("OPEN")) == 1


# --- T05: Post-Fill Protection Verification, Risk Decision Matrix & Cashflow Continuity ---

def test_t05_protection_states_risk_matrix_and_cashflow_continuity(tmp_path: Path) -> None:
    now = datetime(2026, 12, 23, 2, 0, 0, tzinfo=timezone.utc)
    pos = {"inst_id": "BTC-USDT-SWAP", "direction": "LONG", "pos_side": "net", "mgn_mode": "cross", "contracts": "10", "mark_price": 51000}
    valid_sl = {"instId": "BTC-USDT-SWAP", "algoId": "a1", "state": "live", "side": "sell", "posSide": "net", "tdMode": "cross", "reduceOnly": "true", "ordType": "oco", "sz": "10", "slTriggerPx": "48000"}

    # 1. OK
    ok = verify_post_fill_protection(position=pos, orders=[valid_sl, valid_sl], planned_stop=48000, checked_at_utc="2026-12-23T01:58:00Z", now_utc=now)
    assert ok.state == ProtectionState.PROTECTED_OK
    # 2. Missing (under-protected after pyramid add-on)
    miss = verify_post_fill_protection(position={**pos, "contracts": "15"}, orders=[valid_sl], planned_stop=48000, checked_at_utc="2026-12-23T01:58:00Z", now_utc=now)
    assert miss.state == ProtectionState.PROTECTION_MISSING
    # 3. Over-protected (partial exit left excess stop orders!)
    over = verify_post_fill_protection(position={**pos, "contracts": "6"}, orders=[valid_sl], planned_stop=48000, checked_at_utc="2026-12-23T01:58:00Z", now_utc=now)
    assert over.state == ProtectionState.PROTECTION_OVER
    # 4. Stale (> 5 min)
    stale = verify_post_fill_protection(position=pos, orders=[valid_sl], planned_stop=48000, checked_at_utc="2026-12-23T01:50:00Z", now_utc=now)
    assert stale.state == ProtectionState.PROTECTION_STALE
    # 5. Unavailable
    unavail = verify_post_fill_protection(position=pos, orders=None, planned_stop=48000, query_failed=True)
    assert unavail.state == ProtectionState.PROTECTION_UNAVAILABLE

    # Unified risk matrix blocks BOTH manual & auto risk-increasing opens under ANY fault, while REDUCE still works!
    for fault_kw in (
        {"balance_confirmed": False},
        {"positions_confirmed": False},
        {"protection_state": ProtectionState.PROTECTION_MISSING},
        {"reconcile_status": "MISMATCH"},
        {"safe_mode_active": True},
        {"margin_params_confirmed": False},
        {"account_continuity_verified": False},
    ):
        base = dict(
            action="OPEN", source="MANUAL", balance_confirmed=True, positions_confirmed=True,
            protection_state=ProtectionState.PROTECTED_OK, reconcile_status="MATCHED",
            safe_mode_active=False, kill_switch_active=False, margin_params_confirmed=True,
            account_continuity_verified=True,
        )
        base.update(fault_kw)
        dec = evaluate_risk_matrix(**base)
        assert dec.allowed is False and dec.added_exposure_allowed is False and dec.readonly_monitoring_active is True

    # Reduce stays allowed during safe_mode if direction & size valid, blocked if size > open_qty
    red_ok = evaluate_risk_matrix(
        action="REDUCE", source="MANUAL", balance_confirmed=False, positions_confirmed=True,
        protection_state=ProtectionState.PROTECTION_STALE, reconcile_status="MISMATCH",
        safe_mode_active=True, kill_switch_active=True, margin_params_confirmed=False,
        requested_qty=5.0, open_qty=10.0, reduce_direction_matches=True,
    )
    assert red_ok.allowed is True
    red_bad = evaluate_risk_matrix(
        action="REDUCE", source="MANUAL", balance_confirmed=True, positions_confirmed=True,
        protection_state=ProtectionState.PROTECTED_OK, reconcile_status="MATCHED",
        safe_mode_active=False, kill_switch_active=False, margin_params_confirmed=True,
        requested_qty=12.0, open_qty=10.0, reduce_direction_matches=True,
    )
    assert red_bad.allowed is False

    # Cashflow separation & unverified key rotation continuity lock
    cfg = _cfg(tmp_path)
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    record_account_cashflow(ledger, environment="demo", account_id="okx_1", api_key="key_v1", event_type="DEPOSIT", amount="1000")
    record_account_cashflow(ledger, environment="demo", account_id="okx_1", api_key="key_v1", event_type="WITHDRAWAL", amount="200")
    adj_pnl = compute_cashflow_adjusted_strategy_pnl(ledger, environment="demo", account_id="okx_1", start_equity="5000", end_equity="6100")
    assert Decimal(adj_pnl["net_external_cashflow"]) == Decimal("800")
    assert Decimal(adj_pnl["strategy_pnl"]) == Decimal("300")  # (6100-5000) - 800 = 300!

    record_account_cashflow(ledger, environment="demo", account_id="okx_1", api_key="key_v2", event_type="KEY_ROTATION", amount="0", continuity_verified=False, note="rotated api key")
    verified, reason = is_account_continuity_verified(ledger, environment="demo", account_id="okx_1")
    assert verified is False and "rotated" in reason


# --- T06: Independent Watchdog, Fault Coalescing, Local Webhook Receiver & Calendar Boundaries ---

def test_t06_watchdog_protection_expiry_local_receiver_and_calendar_boundaries(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    ledger.save_okx_auto_config({"enabled": True})

    # Spin up isolated local HTTP webhook receiver
    received: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            ln = int(self.headers.get("Content-Length", "0"))
            received.append(json.loads(self.rfile.read(ln).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            return

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        webhook_url = f"http://127.0.0.1:{port}/hook"
        now = datetime(2026, 12, 23, 2, 10, 0, tzinfo=timezone.utc)
        # Reconcile 8 minutes ago (> 5 min TTL!) -> MUST mark expired, block new risk, disable auto & deliver alert!
        ledger.save_reconcile_report({"status": "MATCHED", "checked_at": "2026-12-23T02:02:00Z", "summary": "old"})
        wd = ExternalWatchdog(ledger, protection_max_age_seconds=300.0)
        res1 = wd.inspect(now_dt=now, webhook_url=webhook_url, enforce_block_on_stale_protection=True)
        assert res1["axes"]["protection_valid"] is False
        assert res1["protection"]["blocks_new_risk"] is True
        assert ledger.get_okx_auto_config()["enabled"] is False
        assert len(received) == 1

        # Second inspect with same ongoing fault -> coalesced (NO duplicate webhook spam!)
        wd.inspect(now_dt=now + timedelta(seconds=30), webhook_url=webhook_url, enforce_block_on_stale_protection=True)
        assert len(received) == 1

        # Fresh reconcile arrives -> recovery event recorded & delivered!
        ledger.save_reconcile_report({"status": "MATCHED", "checked_at": "2026-12-23T02:11:00Z", "summary": "fresh"})
        res3 = wd.inspect(now_dt=now + timedelta(minutes=2), webhook_url=webhook_url, enforce_block_on_stale_protection=True)
        assert res3["axes"]["protection_valid"] is True
        assert any(r.get("event") == "RECOVERED" for r in received)
    finally:
        srv.shutdown()

    # Calendar boundary verification: US DST, US early close (2026-11-27 Black Friday 13:00 EST = 18:00 UTC), BTC 00:00 UTC, beyond-coverage error!
    bf_close = session_close_utc(Market.US_STOCK, "2026-11-27")
    assert bf_close.hour == 18  # 13:00 EST early close!
    summer_close = session_close_utc(Market.US_STOCK, "2026-07-01")
    winter_close = session_close_utc(Market.US_STOCK, "2026-12-01")
    assert summer_close.hour == 20 and winter_close.hour == 21  # EDT vs EST!
    btc_bar = latest_bar(Market.BTC, Timeframe.D1, pd.Timestamp("2026-12-23T00:05:00Z"))
    assert str(btc_bar.date()) == "2026-12-22"
    # Far future date beyond calendar coverage MUST raise CalendarCoverageError (never silent BDay!)
    with pytest.raises(CalendarCoverageError):
        latest_bar(Market.A_SHARE, Timeframe.D1, pd.Timestamp("2035-01-15T08:00:00Z"))
    st_far = calendar_status(Market.US_STOCK, pd.Timestamp("2035-01-15T08:00:00Z"))
    assert st_far["covered"] is False and st_far["last_trusted_date"] is not None


# --- T07: RBAC, CSRF, Path Traversal, Zip Bomb Guard, Secret Redaction & Config Audit ---

def test_t07_security_boundaries_rbac_and_config_audit(tmp_path: Path, monkeypatch) -> None:
    # Secret redaction
    raw_log = "OKX_API_SECRET=super_secret_123456 \"passphrase\":\"my_pass\" sk-1234567890abcdef"
    clean = redact_secrets(raw_log)
    assert "super_secret_123456" not in clean and "my_pass" not in clean and "sk-1234567890abcdef" not in clean

    # Path traversal & zip bomb protection
    base = tmp_path / "reports"
    base.mkdir()
    with pytest.raises(PermissionError):
        safe_resolve_under(base, "../../etc/passwd")

    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", "boom")
    with pytest.raises(PermissionError):
        validate_zip_bundle(bad_zip)

    # RBAC + CSRF + Auth on FastAPI app
    monkeypatch.setenv("DASHBOARD_USER", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "OpPass123!")
    monkeypatch.setenv("DASHBOARD_READONLY_USER", "viewer")
    monkeypatch.setenv("DASHBOARD_READONLY_PASSWORD", "ViewPass123!")
    cfg = _cfg(tmp_path)
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    app = create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env")
    client = TestClient(app)

    # Anonymous private access -> 401
    assert client.get("/api/snapshot").status_code == 401
    # Health returns minimal ok without leaking internal version
    assert client.get("/api/health").json() == {"status": "ok"}

    # Readonly role can GET private views, CANNOT POST/PUT mutating endpoints -> 403!
    ro_hdr = {"Authorization": "Basic " + base64.b64encode(b"viewer:ViewPass123!").decode()}
    assert client.get("/api/snapshot", headers=ro_hdr).status_code == 200
    assert client.post("/api/kill-switch", json={"active": True, "reason": "x"}, headers=ro_hdr).status_code == 403

    # Cross-site Origin on operator write -> 403!
    op_hdr = {
        "Authorization": "Basic " + base64.b64encode(b"admin:OpPass123!").decode(),
        "Origin": "https://evil.example.com",
    }
    assert client.post("/api/kill-switch", json={"active": True, "reason": "x"}, headers=op_hdr).status_code == 403

    # Persistent config change audit & rollback + open-position safety lock!
    ledger = PortfolioLedger(Path(cfg.system.data_dir) / "ledger.db", cfg)
    ledger.open_manual_position(Market.BTC, "BTC/USDT", Direction.LONG, 50000, 0.01, 48000)
    auditor = ConfigAuditManager(ledger)
    chg = auditor.apply_persistent_change(cfg=cfg, updates={"max_entry_gap_atr": 0.4}, operator="admin", role=ROLE_OPERATOR, reason="tighten")
    assert chg["open_positions_locked"] is True
    assert ledger.get_kill_switch()["active"] is True
    rb = auditor.rollback_change(cfg=cfg, change_id=chg["change_id"], operator="admin", role=ROLE_OPERATOR)
    assert cfg.framework.max_entry_gap_atr == 0.5
    assert rb["rolled_back_from"] == chg["change_id"]
    assert len(auditor.list_changes()) == 2


# --- T08: Checksummed/Encrypted Backup, Corrupted Backup Rejection & Isolated DR Rehearsal ---

def test_t08_encrypted_backup_and_isolated_dr_rehearsal(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    db_path = tmp_path / "data_store" / "ledger.db"
    ledger = PortfolioLedger(db_path, cfg)
    ledger.open_manual_position(Market.BTC, "BTC/USDT", Direction.LONG, 50000, 0.02, 48000)
    ledger.save_okx_auto_config({"enabled": True})

    # Online SQLite WAL backup + DR rehearsal forces auto_trading OFF and verifies integrity
    import importlib.util
    spec = importlib.util.spec_from_file_location("backup_ledger", Path("scripts/backup_ledger.py"))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    snap_db = tmp_path / "backups" / "snap.db"
    manifest = mod.backup(db_path, snap_db)
    sha = manifest["sha256"]
    assert sha == sha256_file(snap_db)
    dr_ok = rehearse_isolated_restore(backup_path=snap_db, expected_sha256=sha, expected_min_positions=1)
    assert dr_ok["verified"] is True
    assert dr_ok["positions_open"] == 1
    assert dr_ok["auto_trading_forced_off"] is True

    # Tampered checksum MUST fail
    dr_bad_sha = rehearse_isolated_restore(backup_path=snap_db, expected_sha256="0" * 64)
    assert dr_bad_sha["verified"] is False and dr_bad_sha["error"] == "CHECKSUM_MISMATCH"

    # Encrypted off-host backup round-trip + wrong-key rejection
    key = Fernet.generate_key()
    enc_path = tmp_path / "backups" / "snap.db.enc"
    enc_meta = encrypt_backup(snap_db, enc_path, key)
    dr_enc = rehearse_isolated_restore(backup_path=enc_path, expected_sha256=enc_meta["ciphertext_sha256"], decryption_key=key, expected_min_positions=1)
    assert dr_enc["verified"] is True
    dr_wrong_key = rehearse_isolated_restore(backup_path=enc_path, decryption_key=Fernet.generate_key())
    assert dr_wrong_key["verified"] is False

    # Protected report dirs never included in cleanup preview
    rep = tmp_path / "reports"
    (rep / "release_eb85e49").mkdir(parents=True)
    (rep / "release_eb85e49" / "replay.zip").write_bytes(b"frozen")
    (rep / "FW-20261223-000000").mkdir(parents=True)
    (rep / "FW-20261223-000000" / "tmp.json").write_text("{}")
    cap = check_reports_capacity(rep, warn_mb=100.0)
    assert all("release_eb85e49" not in c["path"] for c in cap["cleanup_preview"])
    assert any("FW-20261223-000000" in c["path"] for c in cap["cleanup_preview"])
