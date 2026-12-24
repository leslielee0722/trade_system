"""Batch D (T24, T25, T26) & Batch E (T28) Fault-Injection, DR, RBAC, Read-Only & Forward Review Tests."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import sqlite3
from threading import Thread
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import pytest
import yaml

from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.watchdog import AlertLifecycleManager, ExternalWatchdog
from quant_system.ops.dr_rehearsal import encrypt_backup, rehearse_isolated_restore
from quant_system.ops.forward_review import render_forward_review_markdown


def test_t24_watchdog_local_webhook_faults_and_delivery_state_separation(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    alm = AlertLifecycleManager(ledger)

    # Local mock receiver cycling 429 rate-limit -> 200 OK (proves retry & delivery verification!)
    attempts: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8", errors="ignore")
            attempts.append({"n": len(attempts) + 1, "body": body})
            if len(attempts) == 1:
                self.send_response(429)
                self.end_headers()
                self.wfile.write(b'{"errcode":429,"errmsg":"rate limited"}')
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"errcode":0,"errmsg":"ok"}')

        def log_message(self, format, *args):
            return

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{port}/hook"
        # First call hits 429 on attempt 0, retries and gets 200 on attempt 1 -> verified!
        a1 = alm.report_fault(
            fault_key="WD:STALE", market="BTC", symbol="BTC/USDT", alert_type="STALE",
            severity="HIGH", title="stale protection", message="test", webhook_url=url,
        )
        assert len(attempts) == 2
        assert a1["delivery_status"] == "VERIFIED"

        # Repeated fault coalesces without duplicate spam
        a2 = alm.report_fault(
            fault_key="WD:STALE", market="BTC", symbol="BTC/USDT", alert_type="STALE",
            severity="HIGH", title="stale protection", message="test 2", webhook_url=url,
        )
        assert a2["coalesced"] is True and a2["occurrence_count"] == 2
        assert len(attempts) == 2

        rec = alm.record_recovery(fault_key="WD:STALE", webhook_url=url)
        assert rec is not None and rec["recovered_at"] and rec["recovery_notified"] is True
    finally:
        srv.shutdown()

    # External watchdog separates axes and flags DISABLED when no real external webhook is enabled
    wd = ExternalWatchdog(ledger)
    insp = wd.inspect(enforce_block_on_stale_protection=False)
    assert insp["axes"]["notification_delivered"] == "DISABLED"
    assert insp["axes"]["protection_valid"] is False


def test_t25_dr_fault_injection_corrupt_missing_key_and_encrypted_restore(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    src_db = tmp_path / "live.db"
    ledger = PortfolioLedger(src_db, cfg)
    ledger.open_manual_position(Market.BTC, "BTC/USDT", Direction.LONG, 90000.0, 0.05, 86000.0)
    ledger.save_okx_auto_config({"enabled": True})

    # Clean online SQLite backup snapshot (matches scripts/backup_ledger.py)
    snap_db = tmp_path / "snap.db"
    with sqlite3.connect(src_db) as s_conn, sqlite3.connect(snap_db) as d_conn:
        s_conn.backup(d_conn)

    # 1. Corrupt backup rejected
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"NOT A SQLITE FILE")
    r_bad = rehearse_isolated_restore(backup_path=corrupt)
    assert r_bad["verified"] is False and "SQLITE_CORRUPT" in r_bad["error"]

    # 2. Encrypted backup: wrong key fails, correct key restores with auto_trading forced OFF!
    key = Fernet.generate_key()
    wrong_key = Fernet.generate_key()
    enc_path = tmp_path / "live.db.enc"
    meta = encrypt_backup(snap_db, enc_path, key)

    r_wrong = rehearse_isolated_restore(backup_path=enc_path, decryption_key=wrong_key)
    assert r_wrong["verified"] is False and "DECRYPT_OR_COPY_FAILED" in r_wrong["error"]

    r_ok = rehearse_isolated_restore(
        backup_path=enc_path,
        expected_sha256=meta["ciphertext_sha256"],
        decryption_key=key,
        expected_min_positions=1,
    )
    assert r_ok["verified"] is True
    assert r_ok["positions_total"] == 1
    assert r_ok["auto_trading_forced_off"] is True


def test_t26_rbac_permission_matrix_and_readonly_browsing_zero_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REQUIRE_DASHBOARD_AUTH", "1")
    monkeypatch.setenv("DASHBOARD_USER", "admin_op")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "StrongPass!123")
    monkeypatch.setenv("DASHBOARD_READONLY_USER", "viewer_ro")
    monkeypatch.setenv("DASHBOARD_READONLY_PASSWORD", "ViewerPass!123")

    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")

    client = TestClient(create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env"))

    # 1. Anonymous user blocked on protected endpoints (401); /api/health returns minimal ok
    assert client.get("/api/health").json() == {"status": "ok"}
    assert client.get("/api/dashboard").status_code == 401
    assert client.get("/api/readiness/report").status_code == 401

    # 2. READONLY viewer can read ALL 6 page read endpoints with ZERO scans, MUST get 403 on write endpoints!
    ro_hdr = {"Authorization": "Basic " + base64.b64encode(b"viewer_ro:ViewerPass!123").decode()}
    with patch("quant_system.live.scanner.LiveSignalScanner.scan_all", side_effect=AssertionError("Readonly GET triggered scan!")):
        for ep in (
            "/api/dashboard?scan=true&refresh=true",
            "/api/snapshot",
            "/api/scan/coverage",
            "/api/execution/cycles",
            "/api/ops/watchdog",
            "/api/shadow/report",
            "/api/readiness/report",
            "/api/framework/config",
            "/api/config/audit",
        ):
            resp = client.get(ep, headers=ro_hdr)
            assert resp.status_code == 200, f"{ep} failed: {resp.status_code} {resp.text}"

    # Write endpoints MUST return 403 for READONLY role
    assert client.post("/api/kill-switch", json={"active": True, "reason": "ro test"}, headers=ro_hdr).status_code == 403
    assert client.put(
        "/api/framework/config",
        json={"exit_mode": "MA20_TRAILING", "enable_pyramiding": False, "enable_correlated_us_cap": True, "enable_us_volume_confirm": True, "max_entry_gap_atr": 0.5},
        headers=ro_hdr,
    ).status_code == 403

    # 3. T28 Forward Review Markdown renders cleanly without mutating DBs (both frozen v3.1 disabled COMMODITY and v3.2 enabled COMMODITY)
    cfg_v31 = load_config("config/v3.1_four_market_frozen.yaml")
    _, payload_v31 = render_forward_review_markdown(cfg_v31, data_dir=tmp_path / "data_store", reports_dir=tmp_path / "reports", deployment_commit="test1234")
    assert payload_v31["readiness"]["markets"]["COMMODITY"]["status"] == "NOT_APPLICABLE"

    md, payload = render_forward_review_markdown(cfg, data_dir=tmp_path / "data_store", reports_dir=tmp_path / "reports", deployment_commit="test1234")
    assert "T28 分市场前向观察与模拟准入评审报告" in md
    assert payload["readiness"]["auto_enables_trading"] is False
    assert payload["readiness"]["markets"]["US_STOCK"]["status"] == "INSUFFICIENT_EVIDENCE"
    assert payload["readiness"]["markets"]["COMMODITY"]["status"] == "INSUFFICIENT_EVIDENCE"
