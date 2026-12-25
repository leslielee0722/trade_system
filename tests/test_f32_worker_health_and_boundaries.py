"""F32 Worker Health Grading, Same-Fault Recovery Closure, Release Drain Order & Boundary Rehearsal Tests."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest
from typer.testing import CliRunner
import yaml

from quant_system.api.server import create_app
from quant_system.backtest.v32_audit import run_v32_reproducible_audit
from quant_system.cli import app as cli_app
from quant_system.core.config import load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.execution.okx_ws_monitor import (
    OKX_WS_PRIVATE_DEMO,
    OKX_WS_PRIVATE_LIVE,
)
from quant_system.live.scan_jobs import ScanLeaseBusyError
from quant_system.live.worker import QuantBackgroundWorker, read_worker_heartbeat
from quant_system.ops.boundary_execution_rehearsal import run_isolated_execution_boundary_suite
from quant_system.ops.natural_window_audit import audit_natural_windows_and_ashare_refresh


def _write_temp_cfg(tmp_path: Path) -> Path:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    Path(cfg.system.data_dir).mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    return cfg_path


def test_f32_worker_degraded_grading_lease_timeout_and_same_fault_recovery_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inject startup_recovery=DEGRADED, protect=DEGRADED, scan gap, lease contention & verify recovery closure."""
    monkeypatch.setenv("QUANT_ENABLE_SCHEDULER", "0")
    cfg_path = _write_temp_cfg(tmp_path)
    worker = QuantBackgroundWorker(config_path=cfg_path, env_path=tmp_path / ".env")
    worker.startup_drain_wait_seconds = 0.0
    worker.write_heartbeat("RUNNING")

    # Baseline: fresh worker heartbeat with 4 axes + axis_sources
    hb0 = read_worker_heartbeat(worker.ledger)
    assert hb0["healthy"] is True and hb0["health_grade"] == "HEALTHY"
    assert set(hb0["axis_sources"]) == {
        "process_running",
        "scan_jobs_healthy",
        "protection_effective",
        "external_alert_delivered",
    }

    # --- 1. startup_recovery=DEGRADED (DRAIN_ACTIVE) -> RED on CLI/Docker & API snapshot -> auto-retry closes fault! ---
    worker.ledger.set_scan_drain(True, "RELEASE_DEPLOY")
    deg_sr = worker.run_startup_recovery_job(drain_wait_seconds=0.0)
    assert deg_sr["status"] == "DEGRADED"
    assert deg_sr["severity_grade"] == "DEGRADED_CRITICAL"
    assert deg_sr["resolved"] is False
    assert deg_sr["fault_key"] == "WORKER_JOB:startup_recovery"

    hb_sr_deg = read_worker_heartbeat(worker.ledger)
    assert hb_sr_deg["healthy"] is False
    assert hb_sr_deg["health_grade"] == "DEGRADED"
    assert "startup_recovery" in hb_sr_deg["degraded_critical_jobs"]
    assert "JOB_DEGRADED:startup_recovery" in hb_sr_deg["health_reason"]
    assert hb_sr_deg["axes"]["scan_jobs_healthy"] is False

    # Docker HEALTHCHECK CLI (`qsys worker-health`) and Dashboard `/api/snapshot` MUST both mark RED
    runner = CliRunner()
    cli_res = runner.invoke(cli_app, ["worker-health", "--config-path", str(cfg_path)])
    assert cli_res.exit_code == 1

    client = TestClient(create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env"))
    snap_deg = client.get("/api/snapshot").json()
    assert snap_deg["worker_health"]["healthy"] is False
    assert snap_deg["worker_health"]["health_grade"] == "DEGRADED"

    # Clear drain & let protection watch auto-trigger post-drain startup recovery -> closes exact fault!
    worker.ledger.set_scan_drain(False, "RELEASE_COMPLETE")
    worker.scan_coordinator.recover_on_startup = lambda **_kw: {  # type: ignore[method-assign]
        "status": "NO_RECOVERY_NEEDED",
        "recovered_markets": [],
        "exhausted_markets": [],
    }
    worker.ops.watch = lambda: worker.ops.monitor.update({"state": "DISABLED"})  # type: ignore[method-assign]
    worker.run_protection_watch_job()

    sr_runs = worker.ledger.list_worker_job_runs(job_name="startup_recovery", limit=5)
    assert sr_runs[0]["status"] == "COMPLETED"
    assert sr_runs[0]["trigger_source"] == "POST_DRAIN_AUTO_RETRY"
    assert sr_runs[0]["resolves_run_id"] == deg_sr["run_id"]
    old_sr_row = next(r for r in sr_runs if r["run_id"] == deg_sr["run_id"])
    assert old_sr_row["resolved"] is True
    assert old_sr_row["resolved_by_run_id"] == sr_runs[0]["run_id"]
    assert read_worker_heartbeat(worker.ledger)["healthy"] is True

    # Verify alert for WORKER_JOB:startup_recovery was created and marked resolved=1
    with worker.ledger._connect() as conn:
        al_sr = conn.execute(
            "SELECT resolved, recovered_at FROM alerts WHERE dedup_key = 'WORKER_JOB:startup_recovery' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    assert al_sr is not None and int(al_sr["resolved"]) == 1 and al_sr["recovered_at"]

    # --- 2. Protection degradation (`protect=DEGRADED` + MISMATCH reconcile) -> RED -> subsequent MATCHED closes fault ---
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    worker.ledger.save_reconcile_report({"status": "MISMATCH", "checked_at": now_iso, "discrepancies": [{"symbol": "BTC"}]})
    worker.ops.watch = lambda: worker.ops.monitor.update({"state": "MISMATCH", "checked_at": now_iso})  # type: ignore[method-assign]
    deg_prot = worker.run_protection_watch_job()
    assert deg_prot["status"] == "DEGRADED" and deg_prot["resolved"] is False

    hb_prot_deg = read_worker_heartbeat(worker.ledger)
    assert hb_prot_deg["healthy"] is False
    assert hb_prot_deg["axes"]["protection_effective"] is False
    assert "protect" in hb_prot_deg["degraded_critical_jobs"]

    worker.ledger.save_reconcile_report({"status": "MATCHED", "checked_at": now_iso, "discrepancies": []})
    worker.ops.watch = lambda: worker.ops.monitor.update({"state": "MATCHED", "checked_at": now_iso})  # type: ignore[method-assign]
    ok_prot = worker.run_protection_watch_job()
    assert ok_prot["status"] == "COMPLETED" and ok_prot["resolves_run_id"] == deg_prot["run_id"]
    hb_prot_ok = read_worker_heartbeat(worker.ledger)
    assert hb_prot_ok["healthy"] is True and hb_prot_ok["axes"]["protection_effective"] is True

    # --- 3. Scan coverage gap (`scan_jobs` DEGRADED + `live_scan=DEGRADED`) -> RED -> full completion closes fault ---
    # F36 evaluates the most recently closed BTC daily bar, not the last row inserted.
    btc_close = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    cl = worker.ledger.claim_scan_job(
        market="BTC",
        target_close_date=btc_close,
        scheduled_at=now_iso,
        trigger_type="SCHEDULED",
        lease_owner="test:1",
        now_iso=now_iso,
        lease_ttl_seconds=120,
        universe_symbols=["BTC/USDT"],
        universe_known=True,
        rule_version=worker.cfg.framework.rule_version,
        config_hash=worker.cfg.config_hash(),
    )
    assert cl is not None
    gap_job = worker.ledger.commit_scan_attempt(
        job_id=cl["job_id"],
        attempt_id=cl["attempt_id"],
        lease_token=cl["lease_token"],
        now_iso=now_iso,
        status="DEGRADED",
        end_reason="DATA_GAPS:1",
        universe_known=True,
        universe_symbols=["BTC/USDT"],
        symbol_results=[{"symbol": "BTC/USDT", "status": "DOWNLOAD_TIMEOUT", "bar_count": 0, "last_bar_date": None}],
        is_complete_coverage=False,
        summary={"fault_count": 1},
    )
    worker.scan_coordinator.run_scan = lambda **_kw: {  # type: ignore[method-assign]
        "data_gaps": ["BTC/USDT timeout"],
        "job_ids": {"BTC": gap_job["job_id"]},
        "attempt_ids": {"BTC": cl["attempt_id"]},
        "persisted_jobs": {"BTC": gap_job},
    }
    deg_scan = worker.run_scheduled_scan()
    assert deg_scan["status"] == "DEGRADED"
    hb_gap = read_worker_heartbeat(worker.ledger)
    assert hb_gap["healthy"] is False
    assert hb_gap["axes"]["scan_jobs_healthy"] is False
    assert any(g.startswith(f"BTC:{btc_close}:") for g in hb_gap["scan_gap_markets"])

    # Recover BTC scan job to COMPLETED
    cl2 = worker.ledger.claim_scan_job(
        market="BTC",
        target_close_date=btc_close,
        scheduled_at=now_iso,
        trigger_type="SCHEDULED",
        lease_owner="test:1",
        now_iso=now_iso,
        lease_ttl_seconds=120,
        universe_symbols=["BTC/USDT"],
        universe_known=True,
        rule_version=worker.cfg.framework.rule_version,
        config_hash=worker.cfg.config_hash(),
    )
    assert cl2 is not None
    ok_job = worker.ledger.commit_scan_attempt(
        job_id=cl2["job_id"],
        attempt_id=cl2["attempt_id"],
        lease_token=cl2["lease_token"],
        now_iso=now_iso,
        status="COMPLETED",
        end_reason="OK",
        universe_known=True,
        universe_symbols=["BTC/USDT"],
        symbol_results=[{"symbol": "BTC/USDT", "status": "NO_SIGNAL", "bar_count": 150, "last_bar_date": btc_close}],
        is_complete_coverage=True,
        summary={"fault_count": 0},
    )
    worker.scan_coordinator.run_scan = lambda **_kw: {  # type: ignore[method-assign]
        "data_gaps": [],
        "job_ids": {"BTC": ok_job["job_id"]},
        "attempt_ids": {"BTC": cl2["attempt_id"]},
        "persisted_jobs": {"BTC": ok_job},
    }
    ok_scan = worker.run_scheduled_scan()
    assert ok_scan["status"] == "COMPLETED" and ok_scan["resolves_run_id"] == deg_scan["run_id"]
    assert read_worker_heartbeat(worker.ledger)["healthy"] is True

    # --- 4. Lease contention (`SKIPPED_LEASE_BUSY`): 1st deferred within grace -> timeout/2nd skip escalates -> recovery ---
    def _raise_busy(**_kw):
        raise ScanLeaseBusyError("scan lease held")

    worker.scan_coordinator.run_scan = _raise_busy  # type: ignore[method-assign]
    skip1 = worker.run_scheduled_scan()
    assert skip1["status"] == "SKIPPED_LEASE_BUSY" and skip1["resolved"] is False

    hb_defer = read_worker_heartbeat(worker.ledger)
    assert hb_defer["healthy"] is True
    assert hb_defer["health_grade"] == "TRANSIENT_LEASE_BUSY"
    assert hb_defer["deferred_lease_jobs"] == ["live_scan"]

    # After timeout (e.g. +20 minutes), even 1 unresolved skip MUST escalate to RED!
    future_now = datetime.now(timezone.utc) + timedelta(minutes=20)
    worker.write_heartbeat("RUNNING")
    # Refresh heartbeat & reconcile timestamps to future_now so only lease timeout triggers
    future_iso = future_now.strftime("%Y-%m-%dT%H:%M:%SZ")
    with worker.ledger._connect() as conn:
        hb_raw = json.loads(conn.execute("SELECT value_json FROM app_kv WHERE key='worker_heartbeat'").fetchone()[0])
        hb_raw["heartbeat_at_utc"] = future_iso
        conn.execute("UPDATE app_kv SET value_json=? WHERE key='worker_heartbeat'", (json.dumps(hb_raw),))
    worker.ledger.save_reconcile_report({"status": "MATCHED", "checked_at": future_iso, "discrepancies": []})

    hb_timeout = read_worker_heartbeat(worker.ledger, now_utc=future_now)
    assert hb_timeout["healthy"] is False
    assert "live_scan" in hb_timeout["timed_out_lease_jobs"]
    assert "LEASE_CONTENTION_TIMEOUT:live_scan" in hb_timeout["health_reason"]

    # 2nd consecutive skip also escalates immediately even without clock advance
    worker.write_heartbeat("RUNNING")
    now2_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    worker.ledger.save_reconcile_report({"status": "MATCHED", "checked_at": now2_iso, "discrepancies": []})
    skip2 = worker.run_scheduled_scan()
    hb_streak = read_worker_heartbeat(worker.ledger)
    assert hb_streak["healthy"] is False and "live_scan" in hb_streak["timed_out_lease_jobs"]

    # Subsequent successful scan resolves BOTH skipped lease runs!
    worker.scan_coordinator.run_scan = lambda **_kw: {  # type: ignore[method-assign]
        "data_gaps": [],
        "job_ids": {"BTC": ok_job["job_id"]},
        "attempt_ids": {"BTC": cl2["attempt_id"]},
        "persisted_jobs": {"BTC": ok_job},
    }
    rec_scan = worker.run_scheduled_scan()
    assert rec_scan["status"] == "COMPLETED"
    resolved_set = set((rec_scan["resolves_run_id"] or "").split(","))
    assert {skip1["run_id"], skip2["run_id"]}.issubset(resolved_set)
    hb_final = read_worker_heartbeat(worker.ledger)
    assert hb_final["healthy"] is True and hb_final["health_grade"] == "HEALTHY"


def test_release_scripts_drain_before_start_and_ws_port443_endpoints() -> None:
    """Verify release scripts eliminate drain-vs-startup race, record provenance, and WS uses port 443."""
    assert ":8443" not in OKX_WS_PRIVATE_LIVE and OKX_WS_PRIVATE_LIVE.startswith("wss://ws.okx.com/")
    assert ":8443" not in OKX_WS_PRIVATE_DEMO and OKX_WS_PRIVATE_DEMO.startswith("wss://wspap.okx.com/")

    deploy_sh = Path("scripts/deploy_revision.sh").read_text(encoding="utf-8")
    release_sh = Path("scripts/release.sh").read_text(encoding="utf-8")
    assert "Backend Pytest & Frontend Build" in deploy_sh
    assert "RELEASE_ENTRYPOINT" in deploy_sh and "RELEASE_CI_CHECK_URL" in deploy_sh

    # Drain must be cleared BEFORE `docker compose up -d --no-deps --no-build quant-system quant-worker`!
    clear_idx = release_sh.index("release-drain --action clear")
    up_idx = release_sh.index("docker compose up -d --no-deps --no-build quant-system quant-worker")
    assert clear_idx < up_idx
    assert "docker exec -i quant-worker" in release_sh
    assert 'sr_rec_st == "DRAIN_ACTIVE"' in release_sh
    assert '"release_entrypoint": entry' in release_sh


def test_natural_window_ashare_verifier_preserves_degraded_and_gates_g1(tmp_path: Path) -> None:
    cfg_path = _write_temp_cfg(tmp_path)
    cfg = load_config(cfg_path)
    d_dir = Path(cfg.system.data_dir)
    uni_dir = d_dir / "a_share_universe"
    uni_dir.mkdir(parents=True, exist_ok=True)
    # Write a pre-F25/F26 legacy manifest missing pagination_complete & date_probe_verified
    (uni_dir / "universe_manifest.json").write_text(
        json.dumps({"trade_date": "2026-12-23", "total_raw": 5583, "eligible_count": 2859}),
        encoding="utf-8",
    )
    rep = audit_natural_windows_and_ashare_refresh(cfg=cfg, data_dir=d_dir, target_ashare_date="2026-12-23")
    assert rep["ashare_natural_refresh_audit"]["authoritative_ready"] is False
    assert rep["ashare_natural_refresh_audit"]["incomplete_preserved_as_degraded"] is True
    assert rep["all_enabled_markets_g1_ready"] is False
    assert Market.A_SHARE.value in rep["missing_g1_markets"]


def test_isolated_execution_boundary_suite_and_dr_honesty(tmp_path: Path) -> None:
    rep = run_isolated_execution_boundary_suite(out_dir=tmp_path / "boundary_out")
    assert rep["all_isolated_rehearsals_passed"] is True
    assert rep["auto_trading_remained_disabled"] is True
    assert rep["real_or_demo_exchange_orders_sent"] == 0
    assert (tmp_path / "boundary_out" / "boundary_execution_report.json").is_file()
    assert (tmp_path / "boundary_out" / "protection_coverage.csv").is_file()
    assert (tmp_path / "boundary_out" / "event_chain_timeline.jsonl").is_file()
    assert (tmp_path / "boundary_out" / "dr_isolated_rehearsal.json").is_file()


def test_v32_per_market_oos_verdicts_export_and_t37_gates(tmp_path: Path) -> None:
    import numpy as np
    import pandas as pd

    cfg_path = _write_temp_cfg(tmp_path)
    cfg = load_config(cfg_path)
    wh = DataWarehouse(cfg.system.data_dir)
    idx = pd.date_range("2026-06-01", periods=140, freq="D")
    px = np.linspace(80000.0, 96000.0, 140)
    df = pd.DataFrame(
        {
            "open": px * 0.998,
            "high": px * 1.01,
            "low": px * 0.99,
            "close": px,
            "volume": 1000.0,
            "turnover": px * 1000.0,
            "bar_source": "okx:swap",
        },
        index=idx,
    )
    wh.save_ohlcv(Market.BTC, "BTC/USDT", df, Timeframe.D1)
    manifest = run_v32_reproducible_audit(
        config_path=cfg_path,
        data_dir=cfg.system.data_dir,
        existing_v32_report_dir=tmp_path / "no_archived_reports",
        out_dir=tmp_path / "v32_out",
        selection_cutoff_date="2026-10-31",
    )
    mv = manifest["market_verdicts"]
    assert mv["real_funds_t47_locked"] is True
    assert mv["any_market_live_ready"] is False
    assert "oos_start_date" in mv["markets"]["BTC"]["oos_40pct_window"]
    assert (tmp_path / "v32_out" / "market_verdicts.json").is_file()

