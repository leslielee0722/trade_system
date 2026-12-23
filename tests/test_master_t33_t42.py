"""Master Plan T33, T36, T37 & T41 Verification and Fault-Injection Tests (F05, F11, F15)."""

from __future__ import annotations

import base64
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3
import zipfile

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
import yaml

from quant_system.api.security import redact_secrets, safe_resolve_under, validate_zip_bundle
from quant_system.api.server import create_app
from quant_system.backtest.extended_archive import verify_bundle_offline
from quant_system.backtest.market_validation import (
    MergedCycle,
    evaluate_directional_breakdown,
    evaluate_leave_one_market_out,
    evaluate_market_verdict,
)
from quant_system.backtest.v3_repro import run_controlled_v3_comparison
from quant_system.core.config import load_config
from quant_system.core.config_audit import ConfigAuditManager
from quant_system.core.models import Direction, Market
from quant_system.execution.legacy_audit import reconcile_legacy_ledger_readonly
from quant_system.live.ledger import PortfolioLedger


def _basic_auth(user: str, pwd: str) -> dict[str, str]:
    tok = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
    return {"Authorization": f"Basic {tok}"}


def _reseal_tampered_zip(src_zip: Path, dst_zip: Path, target_member: str, mutate_fn) -> None:
    """Tamper a JSON member inside an extended archive AND recompute its SHA-256 in extended_manifest.json.
    Proves file_integrity_verified=True alone can NEVER hide tampered decisions, costs, risk, or verdicts (F11)."""
    with zipfile.ZipFile(src_zip, "r") as zin:
        files = {name: zin.read(name) for name in zin.namelist()}
    obj = json.loads(files[target_member].decode("utf-8"))
    mutated = mutate_fn(obj)
    new_bytes = json.dumps(mutated, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
    files[target_member] = new_bytes
    manifest = json.loads(files["extended_manifest.json"].decode("utf-8"))
    manifest["checksums"][target_member] = hashlib.sha256(new_bytes).hexdigest()
    files["extended_manifest.json"] = json.dumps(manifest, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
    with zipfile.ZipFile(dst_zip, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name, blob in files.items():
            zout.writestr(name, blob)


# ---------------------------------------------------------------------------
# T33: Legacy Two-Position Reconciliation & Unmatched Notice Preservation (F05)
# ---------------------------------------------------------------------------
def test_t33_legacy_ledger_reconciliation_idempotent_and_preserves_unmatched_notice(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    db_path = tmp_path / "ledger.db"
    ledger = PortfolioLedger(db_path, cfg)

    # Seed the exact two historical cloud demo positions & verified adjustments
    with ledger._connect() as conn:
        conn.execute(
            """
            INSERT INTO positions (
                position_id, market, symbol, direction, timeframe, strategy_name,
                conviction_tier, conviction_score, stage, entry_time, avg_entry_price,
                quantity, initial_quantity, margin_used, leverage, initial_stop_price,
                current_stop_price, highest_price, lowest_price, entry_atr,
                adds_count, breakeven_activated, climax_trimmed, status,
                exit_time, exit_price, exit_reason, realized_pnl
            ) VALUES
            ('POS-BTC-79539884','BTC','BTC/USDT','SHORT','1D','fw_MODULE_A_PULLBACK','MEDIUM',0.42,'PROBE',
             '2026-12-18T13:57:19Z',44046.2185185,0.0,0.0054,0.0,1.0,46692.658,46692.658,44046.2185,44046.2185,1323.22,
             0,0,0,'CLOSED','2026-12-19T16:02:33Z',47199.9,'MANUAL_EXIT',-17.02988000),
            ('POS-US_STOCK-B34BE615','US_STOCK','NVDA','SHORT','1D','fw_MODULE_A_PULLBACK','MEDIUM',0.44,'PROBE',
             '2026-12-18T19:20:57Z',138.8861538,0.0,0.78,0.0,1.0,157.2616,157.2616,138.8861,138.8861,9.19,
             0,0,0,'CLOSED','2026-12-23T03:22:45Z',133.63,'MANUAL_EXIT',4.09980000)
            """
        )
        conn.execute(
            """
            INSERT INTO ledger_adjustments (
                adjustment_id, created_at, position_id, market, symbol,
                adjustment_type, currency, delta_amount, reason, evidence_ref, status, detail_json
            ) VALUES
            ('adj_746d3c5874d24b','2026-12-23T03:21:46Z','POS-BTC-79539884','BTC','BTC/USDT',
             'EXCHANGE_PNL_RECONCILIATION','USDT',2.51326007,'BTC stop-loss diff','okx_demo:positions-history:4197654040257785859',
             'VERIFIED_USER_AUTHORIZED','{"exchange_net_pnl_usdt": -14.516619934}'),
            ('adj_22965f4cd44243','2026-12-23T03:22:45Z','POS-US_STOCK-B34BE615','US_STOCK','NVDA',
             'EXCHANGE_PNL_RECONCILIATION','USDT',0.029349,'NVDA close diff','okx_demo:positions-history:4198305624276889601',
             'VERIFIED_USER_AUTHORIZED','{"exchange_net_pnl_usdt": 4.1291}')
            """
        )

    notices = [{
        "id": "BTC-USER-LIQUIDATION-NOTICE",
        "title": "BTC 用户界面强平提示核查",
        "status": "PENDING_VERIFICATION",
        "detail": "模拟盘 positions-history 仅记录保护止损 (type=2, liqPenalty=0)，尚未匹配到强平事件，保留独立待核实项",
        "scope_checked": "okx_demo positions-history / orders-history / bills",
        "evidence_refs": ["okx_demo:positions-history:4197654040257785859"],
    }]

    out_dir = tmp_path / "t33_out"
    runs = [
        reconcile_legacy_ledger_readonly(
            db_path,
            output_dir=out_dir,
            unmatched_notices=notices,
            rounding_tolerance=Decimal("0.0001"),
        )
        for _ in range(3)
    ]
    # F05: 3 identical replays produce identical reconciled numbers (zero double-deduction!)
    assert runs[0]["diff_rows"] == runs[1]["diff_rows"] == runs[2]["diff_rows"]
    rows_by_id = {r["position_id"]: r for r in runs[0]["diff_rows"]}
    assert rows_by_id["POS-BTC-79539884"]["within_rounding_tolerance"] is True
    assert abs(Decimal(rows_by_id["POS-BTC-79539884"]["residual_diff"])) < Decimal("0.0001")
    assert rows_by_id["POS-US_STOCK-B34BE615"]["within_rounding_tolerance"] is True
    assert abs(Decimal(rows_by_id["POS-US_STOCK-B34BE615"]["residual_diff"])) < Decimal("0.0001")

    # Unmatched notice MUST stay PENDING_VERIFICATION (all_resolved=False!)
    issues = runs[0]["legacy_issues"]
    assert issues["unresolved_count"] == 1
    assert issues["all_resolved"] is False
    assert (out_dir / "ledger_diff.csv").exists()
    assert (out_dir / "legacy_issues.json").exists()


# ---------------------------------------------------------------------------
# T36: Five-Axis Offline Recomputation & F11 Tamper Detection (Even Re-Sealed!)
# ---------------------------------------------------------------------------
def test_t36_extended_archive_five_axis_recomputation_and_f11_tamper_detection(tmp_path: Path) -> None:
    syn_root = tmp_path / "repo"
    (syn_root / "config").mkdir(parents=True)
    cfg = load_config("config/default.yaml")
    (syn_root / "config" / "default.yaml").write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")

    a_dir = syn_root / "data_store" / "a_share" / "1d"
    btc_dir = syn_root / "data_store" / "btc" / "1d"
    a_dir.mkdir(parents=True)
    btc_dir.mkdir(parents=True)

    dates = pd.bdate_range("2024-06-01", "2026-06-30")
    n = len(dates)
    t_idx = np.arange(n, dtype=float)
    bm_close = 3200.0 + t_idx * 2.5 + np.sin(t_idx / 9.0) * 60.0
    pd.DataFrame(
        {"open": bm_close * 0.998, "high": bm_close * 1.01, "low": bm_close * 0.99, "close": bm_close, "volume": 1e8, "turnover": bm_close * 1e8},
        index=dates,
    ).to_parquet(a_dir / "000300_SH.parquet")

    for k, sym in enumerate(cfg.markets[Market.A_SHARE].universe.all_symbols):
        wave = 100.0 + t_idx * (0.25 + 0.03 * k) + np.sin(t_idx / (11.0 + k)) * 8.0
        wave[160:190] = wave[159] + np.sin(np.linspace(0, 2, 30)) * 0.3
        wave[190:230] = wave[189] + np.linspace(4.0, 28.0, 40)
        wave[230:270] = wave[229] - np.linspace(1.0, 18.0, 40)
        pd.DataFrame(
            {"open": wave * 0.998, "high": wave * 1.012, "low": wave * 0.988, "close": wave, "volume": 5e6, "turnover": wave * 5e6},
            index=dates,
        ).to_parquet(a_dir / f"{sym.replace('.', '_')}.parquet")

    btc_dates = pd.date_range("2024-06-01", "2026-06-30", freq="D")
    bt = np.arange(len(btc_dates), dtype=float)
    b_close = 60000.0 + bt * 60.0 + np.sin(bt / 14.0) * 4000.0
    b_close[200:260] = b_close[199] + np.linspace(1000.0, 32000.0, 60)
    b_close[260:320] = b_close[259] - np.linspace(1000.0, 25000.0, 60)
    pd.DataFrame(
        {"open": b_close * 0.997, "high": b_close * 1.015, "low": b_close * 0.985, "close": b_close, "volume": 1e5, "turnover": b_close * 1e5},
        index=btc_dates,
    ).to_parquet(btc_dir / "BTC_USDT.parquet")

    out = tmp_path / "t36_run"
    res = run_controlled_v3_comparison(
        root_dir=syn_root, output_dir=out, eval_start="2025-01-01", eval_end="2026-06-30",
        use_static_a_share_pool=True, strict_universe=True, seed=42,
    )
    bv = res["bundle_verification"]
    assert bv["file_integrity_verified"] is True
    assert bv["trades_recomputation_verified"] is True
    assert bv["decisions_recomputation_verified"] is True
    assert bv["risk_recomputation_verified"] is True
    assert bv["verdicts_recomputation_verified"] is True
    assert bv["recomputation_verified"] is True
    assert (out / "first_divergence.csv").exists()
    assert (out / "comparison.md").exists()

    bundle = out / "replay_v3.zip"

    # F11-1: Tamper 1 decision + re-seal SHA-256 -> caught by decisions_recomputation_verified!
    t_dec = tmp_path / "tamper_decision.zip"
    _reseal_tampered_zip(bundle, t_dec, "decisions.json", lambda rows: [{**rows[0], "exit_reason": "FORGED_EXIT"}, *rows[1:]])
    v_dec = verify_bundle_offline(t_dec, recompute=True)
    assert v_dec["file_integrity_verified"] is True
    assert v_dec["decisions_recomputation_verified"] is False
    assert v_dec["recomputation_verified"] is False

    # F11-2: Tamper 1 trade's fee + re-seal SHA-256 -> caught by trades_recomputation_verified!
    t_fee = tmp_path / "tamper_fee.zip"
    _reseal_tampered_zip(bundle, t_fee, "trades.json", lambda rows: [{**rows[0], "fees": float(rows[0].get("fees", 0.0)) + 999.0}, *rows[1:]])
    v_fee = verify_bundle_offline(t_fee, recompute=True)
    assert v_fee["file_integrity_verified"] is True
    assert v_fee["trades_recomputation_verified"] is False
    assert v_fee["recomputation_verified"] is False

    # F11-3: Tamper 1 market verdict + re-seal SHA-256 -> caught by verdicts_recomputation_verified!
    t_verd = tmp_path / "tamper_verdict.zip"
    _reseal_tampered_zip(bundle, t_verd, "market_validations.json", lambda d: {**d, "BTC": {**d["BTC"], "verdict": "CONTINUE_SHADOW"}})
    v_verd = verify_bundle_offline(t_verd, recompute=True)
    assert v_verd["file_integrity_verified"] is True
    assert v_verd["verdicts_recomputation_verified"] is False
    assert v_verd["recomputation_verified"] is False


# ---------------------------------------------------------------------------
# T37: Leave-One-Market-Out & Directional Breakdown
# ---------------------------------------------------------------------------
def test_t37_leave_one_market_out_and_directional_breakdown() -> None:
    cycles = [
        MergedCycle("C1", "A_SHARE", "600519.SH", "LONG", "2025-01-01", "2025-01-20", 1, False, 5000.0, 50.0, 2000.0, 2.5),
        MergedCycle("C2", "BTC", "BTC/USDT", "LONG", "2025-02-01", "2025-02-15", 1, False, 3000.0, 40.0, 1500.0, 2.0),
        MergedCycle("C3", "BTC", "BTC/USDT", "SHORT", "2025-03-01", "2025-03-10", 1, False, -4000.0, 40.0, 1500.0, -2.67),
    ]
    lomo = evaluate_leave_one_market_out(cycles)
    assert lomo["portfolio_total_net_pnl_base"] == 4000.0
    assert lomo["by_market"]["BTC"]["standalone_net_pnl_base"] == -1000.0
    assert lomo["by_market"]["BTC"]["portfolio_without_market_net_pnl_base"] == 5000.0

    btc_split = evaluate_directional_breakdown([c for c in cycles if c.market == "BTC"])
    assert btc_split["LONG"]["net_pnl_base"] == 3000.0
    assert btc_split["SHORT"]["net_pnl_base"] == -4000.0

    # Even if portfolio net PnL is positive, a single failing market with 30 negative cycles MUST be PAUSE!
    bad_btc = [
        MergedCycle(f"B{i}", "BTC", "BTC/USDT", "LONG" if i % 2 == 0 else "SHORT", "2025-01-01", f"2025-02-{i+1:02d}", 1, False, -100.0 if i % 3 else 50.0, 5.0, 100.0, -1.0 if i % 3 else 0.5)
        for i in range(30)
    ]
    v = evaluate_market_verdict(market="BTC", cycles=bad_btc, stress_2x_net_pnl=-2000.0, min_cycles=30, seed=42)
    assert v["verdict"] == "PAUSE"
    assert "LONG" in v["directional_breakdown"] and "SHORT" in v["directional_breakdown"]


# ---------------------------------------------------------------------------
# T41: RBAC, CSRF, Secret Redaction, Path/Zip Safety & Config Audit Rollback (F15)
# ---------------------------------------------------------------------------
def test_t41_rbac_csrf_secret_redaction_zip_safety_and_config_audit_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REQUIRE_DASHBOARD_AUTH", "1")
    monkeypatch.setenv("DASHBOARD_USER", "admin")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "OpPass!2026")
    monkeypatch.setenv("DASHBOARD_READONLY_USER", "viewer")
    monkeypatch.setenv("DASHBOARD_READONLY_PASSWORD", "RoPass!2026")

    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")

    app = create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env")
    client = TestClient(app)

    # 1. Anonymous rejected (401) across protected GET & POST routes
    for method, path in [
        ("GET", "/api/dashboard"),
        ("GET", "/api/readiness/report"),
        ("POST", "/api/scan"),
        ("POST", "/api/kill-switch"),
    ]:
        resp = client.request(method, path)
        assert resp.status_code == 401, f"anonymous {method} {path} got {resp.status_code}"

    # 2. READONLY user allowed on GET, strictly 403 on ALL mutating routes with ZERO DB side effects!
    ro_hdr = _basic_auth("viewer", "RoPass!2026")
    assert client.get("/api/readiness/report", headers=ro_hdr).status_code == 200
    assert client.get("/api/shadow/report", headers=ro_hdr).status_code == 200

    ledger_path = tmp_path / "data_store" / "ledger.db"
    def _row_counts() -> dict[str, int]:
        with sqlite3.connect(ledger_path) as c:
            return {
                t: int(c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
                for t in ("positions", "oms_orders", "alerts", "config_audit_log")
            }

    before_counts = _row_counts()
    for method, path, body in [
        ("POST", "/api/scan", {"refresh": False, "push_webhooks": False}),
        ("POST", "/api/kill-switch", {"active": True, "reason": "ro_attempt"}),
        ("PUT", "/api/okx/auto", {"enabled": True}),
        ("PUT", "/api/config/framework", {"exit_mode": "FIXED_2R"}),
        ("POST", "/api/alerts/test", {}),
    ]:
        r = client.request(method, path, json=body, headers=ro_hdr)
        assert r.status_code == 403, f"READONLY {method} {path} expected 403 got {r.status_code}"
    assert _row_counts() == before_counts

    # 3. Cross-site CSRF write by OPERATOR blocked (403)
    op_hdr = {**_basic_auth("admin", "OpPass!2026"), "Origin": "https://evil.example"}
    r_csrf = client.post("/api/kill-switch", json={"active": True, "reason": "csrf"}, headers=op_hdr)
    assert r_csrf.status_code == 403

    # 4. Path traversal, zip traversal & secret redaction
    with pytest.raises(PermissionError):
        safe_resolve_under(tmp_path / "reports", "../../.env")
    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.txt", b"pwn")
    with pytest.raises(PermissionError):
        validate_zip_bundle(bad_zip)
    scrubbed = redact_secrets('OKX_API_SECRET=supersecret123 {"passphrase":"p123"} ghp_1234567890abcdef')
    assert "supersecret123" not in scrubbed and "p123" not in scrubbed and "ghp_1234567890abcdef" not in scrubbed

    # 5. ConfigAuditManager persistent change -> open-position lock -> rollback restores exact original hash!
    ledger = PortfolioLedger(tmp_path / "cfg_audit.db", cfg)
    ledger.open_manual_position(Market.A_SHARE, "600519.SH", Direction.LONG, 1500.0, 100.0, 1450.0)
    mgr = ConfigAuditManager(ledger)
    orig_hash = cfg.config_hash()
    chg = mgr.apply_persistent_change(cfg=cfg, updates={"pullback_ma_period": 25}, operator="admin", role="OPERATOR", reason="T41 test")
    assert chg["old_hash"] == orig_hash
    assert chg["new_hash"] != orig_hash
    assert chg["open_positions_locked"] is True
    assert ledger.get_kill_switch()["active"] is True

    rb = mgr.rollback_change(cfg=cfg, change_id=chg["change_id"], operator="admin", role="OPERATOR", reason="T41 rollback")
    assert rb["new_hash"] == orig_hash
    assert rb["rolled_back_from"] == chg["change_id"]
