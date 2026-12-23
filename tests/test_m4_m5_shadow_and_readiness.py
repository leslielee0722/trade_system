"""Comprehensive M4 (T14, T15) & M5 (T16) Shadow Observation & Staged Readiness Gate Tests."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
import yaml

from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.live.shadow_runner import ShadowObservationStore
from quant_system.ops.readiness_report import GateStatus, evaluate_readiness_report


def test_t15_shadow_observation_isolation_delay_preservation_and_window_progress(tmp_path: Path) -> None:
    shadow = ShadowObservationStore(tmp_path / "shadow_ledger.db")

    # Day 1 delayed, then recovered -> MUST preserve original delay (on_time=False, delayed_recovered=True)!
    shadow.record_window(observed_date="2026-12-01", market="US_STOCK", target_close_date="2026-11-30", on_time=False, still_missing=True)
    rec = shadow.record_window(observed_date="2026-12-01", market="US_STOCK", target_close_date="2026-11-30", on_time=True, still_missing=False)
    assert rec["on_time"] is False and rec["delayed_recovered"] is True

    # Idempotent shadow intent recording
    assert shadow.record_shadow_intent(observed_date="2026-12-01", market="US_STOCK", symbol="NVDA", direction="LONG", signal_price=140.0, first_executable_price=140.2) is True
    assert shadow.record_shadow_intent(observed_date="2026-12-01", market="US_STOCK", symbol="NVDA", direction="LONG", signal_price=140.0) is False

    # Not enough days yet -> shadow_acceptance_met MUST be False (evaluated as of Day 1!)
    rep0 = shadow.build_daily_report(as_of_utc="2026-12-01T12:00:00Z")
    assert rep0["execution_write_isolated"] is True
    assert rep0["shadow_acceptance_met"] is False
    assert rep0["markets"]["US_STOCK"]["on_time_rate_pct"] == 0.0
    assert rep0["markets"]["US_STOCK"]["final_coverage_rate_pct"] == 100.0

    # Fill 30 contiguous natural days (>=20 A-share & >=20 US & >=30 BTC) in a FORMAL_SHADOW batch
    # + both ledger-verified recovery drills -> meets shadow acceptance!
    from quant_system.live.ledger import PortfolioLedger
    from quant_system.live.market_clock import expected_sessions
    import pandas as pd
    from quant_system.core.models import Market

    cfg_full = load_config("config/default.yaml")
    full_dir = tmp_path / "full_formal"
    full_dir.mkdir(parents=True, exist_ok=True)
    full_ledger = PortfolioLedger(full_dir / "ledger.db", cfg_full)
    sh2 = ShadowObservationStore(full_dir / "shadow_ledger.db")
    fb = sh2.start_formal_batch(
        environment="paper",
        rule_version=cfg_full.framework.rule_version,
        config_hash=cfg_full.config_hash(),
        enabled_markets=["A_SHARE", "US_STOCK", "BTC"],
        g1_approved_at_utc="2026-11-22T00:01:00Z",
        g1_evidence_sha256="a" * 64,
        g1_evidence_verified_at_utc="2026-11-22T00:01:00Z",
    )
    now_ts = pd.Timestamp("2026-12-22T12:00:00Z")
    for m in (Market.A_SHARE, Market.US_STOCK, Market.BTC):
        for s in expected_sessions(m, "2026-11-22", "2026-12-21", now_ts)["sessions"]:
            if s["due"]:
                sh2.record_window(
                    observed_date=s["target_close_date"],
                    market=m.value,
                    target_close_date=s["target_close_date"],
                    on_time=True,
                    decision_diff_verified=True,
                    batch_id=fb["batch_id"],
                    environment="paper",
                    rule_version=cfg_full.framework.rule_version,
                    config_hash=cfg_full.config_hash(),
                )
    # Create real completed recovery scan_jobs in ledger.db for both drills (F18)
    cl_r = full_ledger.claim_scan_job(
        market="BTC", target_close_date="2026-12-04", scheduled_at="2026-12-05T00:00:10Z",
        rule_version=cfg_full.framework.rule_version, config_hash=cfg_full.config_hash(),
        trigger_type="RECOVERY", lease_owner="drill:1", now_iso="2026-12-05T00:00:10Z",
        recovery_only=True, universe_known=True, universe_symbols=["BTC/USDT"],
    )
    assert cl_r is not None
    full_ledger.commit_scan_attempt(
        job_id=cl_r["job_id"], attempt_id=cl_r["attempt_id"], lease_token=cl_r["lease_token"],
        now_iso="2026-12-05T00:00:45Z", status="COMPLETED", end_reason="OK_RECOVERY",
        universe_known=True, universe_symbols=["BTC/USDT"],
        symbol_results=[{"symbol": "BTC/USDT", "status": "NO_SIGNAL", "bar_count": 100, "last_bar_date": "2026-12-04", "detail": ""}],
        is_complete_coverage=True, summary={"signals_approved": 0},
    )
    cl_d = full_ledger.claim_scan_job(
        market="A_SHARE", target_close_date="2026-12-10", scheduled_at="2026-12-10T00:01:00Z",
        rule_version=cfg_full.framework.rule_version, config_hash=cfg_full.config_hash(),
        trigger_type="RECOVERY", lease_owner="drill:2", now_iso="2026-12-10T00:01:00Z",
        recovery_only=True, universe_known=True, universe_symbols=["600519.SH"],
    )
    assert cl_d is not None
    full_ledger.commit_scan_attempt(
        job_id=cl_d["job_id"], attempt_id=cl_d["attempt_id"], lease_token=cl_d["lease_token"],
        now_iso="2026-12-10T00:04:00Z", status="COMPLETED", end_reason="OK_RECOVERY",
        universe_known=True, universe_symbols=["600519.SH"],
        symbol_results=[{"symbol": "600519.SH", "status": "NO_SIGNAL", "bar_count": 100, "last_bar_date": "2026-12-10", "detail": ""}],
        is_complete_coverage=True, summary={"signals_approved": 0},
    )

    sh2.record_drill(
        "PLANNED_RESTART", passed=True, notes="verified zero duplicate intents",
        batch_id=fb["batch_id"],
        fault_started_at="2026-12-05T00:00:00Z", detected_at="2026-12-05T00:00:10Z", recovered_at="2026-12-05T00:01:00Z",
        backfill_job_id=cl_r["job_id"], orders_emitted=0, ledger_db_path=full_ledger.db_path,
    )
    sh2.record_drill(
        "ISOLATED_DISCONNECT", passed=True, notes="verified recovery backfill",
        batch_id=fb["batch_id"],
        fault_started_at="2026-12-10T00:00:00Z", detected_at="2026-12-10T00:01:00Z", recovered_at="2026-12-10T00:05:00Z",
        backfill_job_id=cl_d["job_id"], orders_emitted=0, ledger_db_path=full_ledger.db_path,
    )

    sh2.renew_formal_batch_evidence(
        batch_id=fb["batch_id"],
        new_evidence_sha256="b" * 64,
        new_evidence_verified_at_utc="2026-12-12T06:00:00Z",
        as_of_utc="2026-12-12T07:00:00Z",
    )
    rep1 = sh2.build_daily_report(
        enabled_markets=["A_SHARE", "US_STOCK", "BTC"],
        environment="paper",
        rule_version=cfg_full.framework.rule_version,
        config_hash=cfg_full.config_hash(),
        as_of_utc="2026-12-22T06:00:00Z",
        ledger_db_path=full_ledger.db_path,
        expected_g1_evidence_sha256="b" * 64,
    )
    assert rep1["shadow_acceptance_met"] is True
    assert rep1["integrity"]["unexplained_missing"] == 0
    assert rep1["integrity"]["duplicate_intents"] == 0
    assert rep1["integrity"]["replay_diffs"] == 0


def test_t15_shadow_readonly_sync_from_ledger_scan_jobs(tmp_path: Path) -> None:
    from quant_system.live.ledger import PortfolioLedger

    cfg = load_config("config/default.yaml")
    ledger_path = tmp_path / "ledger.db"
    ledger = PortfolioLedger(ledger_path, cfg)

    claim = ledger.claim_scan_job(
        market="A_SHARE",
        target_close_date="2026-12-22",
        scheduled_at="2026-12-23T02:09:26Z",
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        trigger_type="RECOVERY",
        lease_owner="test:1",
        now_iso="2026-12-23T02:09:26Z",
        recovery_only=True,
        universe_known=True,
        universe_symbols=["600519.SH", "300750.SZ"],
    )
    assert claim is not None
    ledger.commit_scan_attempt(
        job_id=claim["job_id"],
        attempt_id=claim["attempt_id"],
        lease_token=claim["lease_token"],
        now_iso="2026-12-23T02:09:30Z",
        status="COMPLETED",
        end_reason="OK_RECOVERY",
        universe_known=True,
        universe_symbols=["600519.SH", "300750.SZ"],
        is_complete_coverage=True,
        symbol_results=[
            {"market": "A_SHARE", "symbol": "600519.SH", "status": "SIGNAL_EXPIRED", "bar_count": 200, "last_bar_date": "2026-12-22", "detail": "recovery_only", "signal": {"direction": "LONG", "entry_price": 1500.0}},
            {"market": "A_SHARE", "symbol": "300750.SZ", "status": "NO_SIGNAL", "bar_count": 200, "last_bar_date": "2026-12-22", "detail": ""},
        ],
        summary={"status_counts": {"SIGNAL_EXPIRED": 1, "NO_SIGNAL": 1}},
    )

    shadow = ShadowObservationStore(tmp_path / "shadow_ledger.db")
    res1 = shadow.sync_from_ledger_readonly(ledger_path)
    assert res1["synced_windows"] == 1
    assert res1["synced_intents"] == 1
    # Re-running sync is idempotent (0 duplicate intents)
    res2 = shadow.sync_from_ledger_readonly(ledger_path)
    assert res2["synced_intents"] == 0
    rep = shadow.build_daily_report()
    assert rep["markets"]["A_SHARE"]["on_time_completed"] == 0
    assert rep["markets"]["A_SHARE"]["delayed_recovered"] == 1
    assert rep["markets"]["A_SHARE"]["expired_signals"] == 1


def test_t16_staged_readiness_gates_and_hard_live_lock(tmp_path: Path, monkeypatch) -> None:
    for key in ("DASHBOARD_USER", "DASHBOARD_PASSWORD", "REQUIRE_DASHBOARD_AUTH"):
        monkeypatch.delenv(key, raising=False)

    # Gate 1 passes, Gate 2 blocked by legacy audit & unverified alerts, Gate 4 hard-locked
    rep = evaluate_readiness_report(
        rule_version="v2.8-execution",
        date_range="2022-01-01 ~ 2026-12-10",
        decision_reproducible=True,
        clock_inputs_traceable=True,
        execution_write_isolated=True,
        shadow_db_independent=True,
        legacy_audit_blocks_release=True,
        open_discrepancies_count=1,
        duplicate_and_protection_tests_passed=True,
        alert_delivery_verified=False,
        dr_rehearsal_recorded=True,
        shadow_acceptance_met=False,
        market_validations={
            "A_SHARE": {"verdict": "INSUFFICIENT_EVIDENCE", "reason": "19 cycles < 30", "caveats": ["静态10标的代表池"]},
            "BTC": {"verdict": "PAUSE", "reason": "CI95 lower bound < 0", "caveats": []},
            "US_STOCK": {"verdict": "INSUFFICIENT_EVIDENCE", "reason": "15 cycles < 30", "caveats": ["股票代理行情"]},
        },
        real_funds_authorized=False,
    )
    assert rep["auto_modifies_config"] is False and rep["auto_enables_trading"] is False
    gates = {g["gate"]: g for g in rep["gates"]}
    assert gates["ENTER_SHADOW"]["status"] == GateStatus.PASSED.value
    assert gates["ENTER_DEMO_EXECUTION"]["status"] == GateStatus.FAILED.value
    assert gates["PRE_LIVE_REAL_FUNDS"]["status"] == GateStatus.FAILED.value
    assert rep["markets"]["BTC"]["status"] == GateStatus.FAILED.value
    assert rep["markets"]["A_SHARE"]["status"] == GateStatus.INSUFFICIENT_EVIDENCE.value
    assert rep["overall_recommendation"] == "READY_FOR_SHADOW_OBSERVATION"

    # Verify read-only /api/shadow/report and /api/readiness/report endpoints
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    client = TestClient(create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env"))
    assert client.get("/api/shadow/report").status_code == 200
    r_ready = client.get("/api/readiness/report")
    assert r_ready.status_code == 200
    assert r_ready.json()["auto_enables_trading"] is False
