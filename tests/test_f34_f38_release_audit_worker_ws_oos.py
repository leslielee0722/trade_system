"""Regression tests for F34–F38 counterexamples & acceptance gates (zero skips in clean CI)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import subprocess

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import pandas as pd
import pytest
from typer.testing import CliRunner
import yaml

from quant_system.api.server import create_app
from quant_system.backtest.v32_audit import (
    build_v32_per_market_oos_verdicts,
    build_v8_review_forensic_crosscheck,
    compute_market_bars_sha256,
    load_archived_daily_funding_series,
)
from quant_system.cli import app as cli_app
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.data.a_share_universe import AShareUniverseManager, fetch_sina_full_snapshot
from quant_system.data.store import DataWarehouse
from quant_system.execution.event_ledger import ReplayableExecutionLedger
from quant_system.execution.okx_adapter import OKXCredentials
from quant_system.execution.okx_ws_monitor import OKXPrivateWSMonitor
from quant_system.execution.oms import OrderManagementSystem
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scan_jobs import ScanJobCoordinator
from quant_system.live.scanner import LiveSignalScanner
from quant_system.live.shadow_runner import ShadowObservationStore
from quant_system.live.worker import (
    WORKER_HEARTBEAT_KEY,
    QuantBackgroundWorker,
    evaluate_calendar_scan_obligations,
    read_worker_heartbeat,
)
from quant_system.ops.boundary_execution_rehearsal import _BoundaryMockOKXAdapter
from quant_system.ops.execution_safety_audit import build_legacy_issues_audit_report
from quant_system.ops.natural_window_audit import audit_natural_windows_and_ashare_refresh
from quant_system.ops.offsite_backup import create_encrypted_state_bundle, verify_encrypted_backup_restore
from quant_system.ops.release_guard import (
    evaluate_release_worker_gate,
    extract_preexisting_scan_gap_triplets,
    run_release_guard_matrix_rehearsal,
)


class _NoopProvider:
    name = "noop"

    def fetch_ohlcv(self, symbol, timeframe, start=None, end=None):  # noqa: ANN001
        return pd.DataFrame()


class _MockResp:
    def __init__(self, payload, text: str = ""):  # noqa: ANN001
        self._payload = payload
        self.text = text or (payload if isinstance(payload, str) else json.dumps(payload))

    def raise_for_status(self) -> None:
        return None

    def json(self):  # noqa: ANN201
        return self._payload


class _MockSinaSession:
    def __init__(self, *, total_count: int, pages: dict[int, list[dict]], hq_probe_lines: list[str]) -> None:
        self.total_count = total_count
        self.pages = pages
        self.hq_probe_lines = hq_probe_lines

    def get(self, url: str, params=None, headers=None, timeout=None):  # noqa: ANN001, ARG002
        if "getHQNodeStockCount" in url:
            return _MockResp(str(self.total_count), text=f'"{self.total_count}"')
        if "hq.sinajs.cn" in url:
            return _MockResp("\n".join(self.hq_probe_lines), text="\n".join(self.hq_probe_lines))
        p = int((params or {}).get("page", 1))
        return _MockResp(self.pages.get(p, []))


def _sina_row(sym: str, code: str, name: str, trade: float) -> dict:
    return {
        "symbol": sym,
        "code": code,
        "name": name,
        "open": str(trade * 0.995),
        "high": str(trade * 1.01),
        "low": str(trade * 0.99),
        "trade": str(trade),
        "settlement": str(trade * 0.998),
        "volume": "5000000",
        "changepercent": "1.2",
        "mktcap": str(80_000_000.0),
        "nmc": str(80_000_000.0),
        "amount": str(2_000_000_000.0),
        "turnoverratio": "2.1",
        "per": "15.0",
        "pb": "2.0",
        "ticktime": "15:00:00",
    }


def _synth_bars(end_date: str, n: int = 160, base: float = 100.0, source: str = "tencent:qfq") -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=n)
    closes = [base + i * 0.25 for i in range(n)]
    return pd.DataFrame(
        {
            "open": [c - 0.2 for c in closes],
            "high": [c + 0.6 for c in closes],
            "low": [c - 0.6 for c in closes],
            "close": closes,
            "volume": [2_000_000.0] * n,
            "bar_source": [source] * n,
        },
        index=dates,
    )


# ===========================================================================
# F34: Independent Pre-Release Account Protection Gate & Full Rollback Matrix
# ===========================================================================


def test_f34_independent_protection_gate_exact_triplet_exemption_and_rollback_matrix(tmp_path: Path) -> None:
    # 1. Bash syntax & structural checks on release scripts
    for script in ("scripts/release.sh", "scripts/deploy_revision.sh"):
        chk = subprocess.run(["bash", "-n", script], capture_output=True, text=True, check=False)
        assert chk.returncode == 0, f"{script} syntax error: {chk.stderr}"
    deploy_txt = Path("scripts/deploy_revision.sh").read_text(encoding="utf-8")
    release_txt = Path("scripts/release.sh").read_text(encoding="utf-8")
    assert "export RELEASE_ENTRYPOINT=" in deploy_txt
    assert "evaluate_release_worker_gate" in release_txt
    assert "rollback_and_verify_previous_worker" in release_txt

    # 2. Direct F34 counterexample: stale 600s reconcile + pre-existing A-share gap MUST be rejected!
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "ds")
    Path(cfg.system.data_dir).mkdir(parents=True, exist_ok=True)
    ld = PortfolioLedger(Path(cfg.system.data_dir) / "ledger.db", cfg)
    now = datetime(2026, 12, 24, 5, 0, 0, tzinfo=timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    stale_iso = (now - timedelta(seconds=600)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ld.save_reconcile_report({"status": "MATCHED", "checked_at": stale_iso, "discrepancies": []})

    for m_ok, sym_ok in (("BTC", "BTC/USDT"), ("COMMODITY", "XAU"), ("US_STOCK", "NVDA")):
        cl_ok = ld.claim_scan_job(
            market=m_ok,
            target_close_date="2026-12-23",
            scheduled_at=now_iso,
            rule_version=cfg.framework.rule_version,
            config_hash=cfg.config_hash(),
            trigger_type="SCHEDULED",
            lease_owner="w_ok",
            now_iso=now_iso,
            lease_ttl_seconds=60,
            universe_known=True,
            universe_symbols=[sym_ok],
        )
        ld.commit_scan_attempt(
            job_id=cl_ok["job_id"],
            attempt_id=cl_ok["attempt_id"],
            lease_token=cl_ok["lease_token"],
            now_iso=now_iso,
            status="COMPLETED",
            is_complete_coverage=True,
            end_reason="OK",
            universe_known=True,
            universe_symbols=[sym_ok],
            symbol_results=[{"symbol": sym_ok, "status": "NO_SIGNAL", "bar_count": 120, "last_bar_date": "2026-12-23"}],
            summary={},
        )

    cl_a = ld.claim_scan_job(
        market="A_SHARE",
        target_close_date="2026-12-23",
        scheduled_at=now_iso,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        trigger_type="STARTUP",
        lease_owner="w_a",
        now_iso=now_iso,
        lease_ttl_seconds=60,
        recovery_only=True,
        universe_known=False,
        universe_symbols=None,
    )
    ld.commit_scan_attempt(
        job_id=cl_a["job_id"],
        attempt_id=cl_a["attempt_id"],
        lease_token=cl_a["lease_token"],
        now_iso=now_iso,
        status="DEGRADED",
        is_complete_coverage=False,
        end_reason="UNIVERSE_REFRESH_PENDING",
        universe_known=False,
        universe_symbols=None,
        universe_refresh_ready=False,
        symbol_results=[],
        summary={},
    )
    extracted_triplets = extract_preexisting_scan_gap_triplets(ld.db_path)
    assert extracted_triplets == ["A_SHARE:2026-12-23:UNIVERSE_REFRESH_PENDING"]

    ld.record_worker_job_run(
        run_id="wjr_sr_ce",
        job_name="startup_recovery",
        trigger_source="STARTUP",
        started_at_utc=now_iso,
        finished_at_utc=now_iso,
        status="DEGRADED",
        deployment_commit="290da3ba4f62",
        config_hash=cfg.config_hash(),
        detail={"recovery_status": "INCOMPLETE_RECOVERY"},
    )
    ld.record_worker_job_run(
        run_id="wjr_pr_ce",
        job_name="protect",
        trigger_source="INTERVAL_2M",
        started_at_utc=now_iso,
        finished_at_utc=now_iso,
        status="COMPLETED",
        deployment_commit="290da3ba4f62",
        config_hash=cfg.config_hash(),
        detail={"monitor": {"state": "MATCHED"}},
    )
    hb_payload = {
        "status": "RUNNING",
        "hostname": "ce-host",
        "pid": 100,
        "deployment_commit": "290da3ba4f62",
        "rule_version": cfg.framework.rule_version,
        "config_hash": cfg.config_hash(),
        "strategy_params_hash": cfg.strategy_params_hash(),
        "app_ops_hash": cfg.app_ops_hash(),
        "enabled_markets": cfg.enabled_markets_list(),
        "heartbeat_at_utc": now_iso,
        "ws_monitor": {"authenticated": True, "all_channels_ready": True},
        "ops_summary": {"monitor": {"state": "MATCHED"}},
    }
    with ld._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES (?, ?, ?)",
            (WORKER_HEARTBEAT_KEY, json.dumps(hb_payload), now_iso),
        )
    hb = read_worker_heartbeat(
        ld,
        expected_config_hash=cfg.config_hash(),
        expected_commit="290da3ba4f62",
        expected_markets=cfg.enabled_markets_list(),
        now_utc=now,
    )
    ident = cfg.config_identity("290da3ba4f62")
    gate_stale = evaluate_release_worker_gate(
        hb,
        expected_commit="290da3ba4f62",
        expected_config_identity=ident,
        actual_web_config_identity=ident,
        actual_worker_config_identity=ident,
        preexisting_gap_triplets=extracted_triplets,
        okx_configured=True,
    )
    assert gate_stale["allowed"] is False
    assert gate_stale["exit_code"] == 1
    assert gate_stale["block_code"].startswith("PROTECTION_GATE_FAILED:STALE_RECONCILE")

    # 3. Execute full 5-overlay + 2-rollback release guard matrix rehearsal
    matrix_out = tmp_path / "release_guard_matrix.json"
    matrix = run_release_guard_matrix_rehearsal(matrix_out)
    assert matrix["all_passed"] is True
    assert len(matrix["overlay_matrix"]) == 5
    assert len(matrix["rollback_rehearsals"]) == 2
    assert matrix_out.is_file()


# ===========================================================================
# F35: Read-Only A-Share Manifest Verifier & Linked Recovery Zero-Order Proof
# ===========================================================================


def test_f35_ashare_manifest_schema_readonly_missing_ledger_and_linked_recovery_evidence(
    tmp_path: Path,
) -> None:
    cfg = load_config("config/default.yaml")
    for m in cfg.markets:
        cfg.markets[m].enabled = m == Market.A_SHARE
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = True
    cfg.markets[Market.A_SHARE].universe.etfs = []
    cfg.markets[Market.A_SHARE].universe.watchlist = ["600519.SH"]
    t_1224 = pd.Timestamp("2026-12-24T07:30:00Z")

    # 1. Missing ledger.db MUST NOT initialize an empty SQLite DB!
    missing_ds = tmp_path / "empty_ds"
    missing_ds.mkdir(parents=True)
    rep_missing = audit_natural_windows_and_ashare_refresh(
        cfg=cfg,
        data_dir=missing_ds,
        target_ashare_date="2026-12-24",
        as_of=t_1224,
    )
    assert not (missing_ds / "ledger.db").exists()
    assert rep_missing["ledger_exists"] is False
    assert rep_missing["audit_status"] == "INSUFFICIENT_EVIDENCE_MISSING_LEDGER"
    assert rep_missing["ashare_natural_refresh_audit"]["pagination_complete"] is None
    assert rep_missing["ashare_natural_refresh_audit"]["date_verified"] is None
    assert rep_missing["ashare_natural_refresh_audit"]["source_total"] is None
    assert rep_missing["recovery_zero_order_verified"] is False
    assert rep_missing["all_enabled_markets_g1_ready"] is False

    # 2. Exact F25/F26 2-page + 1-static-stock setup (3/3 replay, direct recover_on_startup without worker_job_runs)
    ds = tmp_path / "data_store"
    cfg.system.data_dir = str(ds)
    cfg.system.reports_dir = str(tmp_path / "reports")
    wh = DataWarehouse(ds, providers={m: _NoopProvider() for m in cfg.markets})
    bars_1224 = {s: _synth_bars("2026-12-24") for s in ("000300.SH", "600519.SH", "600036.SH", "601318.SH")}
    for sym, df in bars_1224.items():
        wh.save_ohlcv(Market.A_SHARE, sym, df, Timeframe.D1)

    ledger = PortfolioLedger(ds / "ledger.db", cfg)
    ShadowObservationStore(ds / "shadow_ledger.db")
    scanner = LiveSignalScanner(cfg, wh, ledger)
    mgr = AShareUniverseManager(cfg, wh)
    scanner.a_share_universe = mgr
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: t_1224)

    sess_ok = _MockSinaSession(
        total_count=2,
        pages={
            1: [_sina_row("sh600036", "600036", "招商银行", 36.2)],
            2: [_sina_row("sh601318", "601318", "中国平安", 52.5)],
        },
        hq_probe_lines=[
            'var hq_str_sh600036="招商银行,36,35.9,36.2,36.5,35.8,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-24,15:00:00,00";',
            'var hq_str_sh601318="中国平安,52,51.9,52.5,52.8,51.8,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-24,15:00:00,00";',
        ],
    )
    r_ok = mgr.refresh_and_sync(
        max_workers=1,
        snapshot_fetcher=lambda: fetch_sina_full_snapshot(
            page_size=1, max_workers=1, session=sess_ok, max_page_attempts=1, retry_sleep_base=0.0
        ),
        kline_fetcher=lambda s, **_kw: bars_1224[s],
    )
    assert r_ok["status"] == "COMPLETED"
    rec = coord.recover_on_startup(refresh=False, as_of=t_1224)
    assert rec["status"] == "RECOVERED"

    # Without linked worker_job_runs, manifest fields MUST read True/2, while recovery_zero_order_verified MUST be False!
    rep_unlinked = audit_natural_windows_and_ashare_refresh(
        cfg=cfg,
        data_dir=ds,
        target_ashare_date="2026-12-24",
        as_of=t_1224,
    )
    aa = rep_unlinked["ashare_natural_refresh_audit"]
    assert aa["authoritative_ready"] is True
    assert aa["source_total"] == 2
    assert aa["expected_total_rows"] == 2
    assert aa["pagination_complete"] is True
    assert aa["date_verified"] is True
    assert aa["date_probe_verified"] is True
    assert aa["duplicate_pages"] == []
    assert aa["failed_pages"] == []
    assert aa["dedup_stats"] == {
        "raw_rows": 2,
        "unique_symbols": 2,
        "duplicate_rows": 0,
        "missing_vs_source_total": 0,
    }
    assert len(aa["readonly_recovery_attempts"]) == 1
    assert rep_unlinked["snapshot_replays"][0]["compared_rows"] == 3
    assert rep_unlinked["snapshot_replays"][0]["zero_diff_verified"] is True
    assert rep_unlinked["recovery_required"] is True
    assert rep_unlinked["recovery_runs_checked"] == 0
    assert rep_unlinked["recovery_audit_status"] == "INSUFFICIENT_EVIDENCE"
    assert rep_unlinked["recovery_zero_order_verified"] is False
    assert rep_unlinked["all_enabled_markets_g1_ready"] is False

    # 3. Record linked zero-order worker_job_runs for that exact (market, date, job_id, attempt_id) -> VERIFIED_ZERO_ORDER
    j_id = rec["scan_result"]["job_ids"]["A_SHARE"]
    att_id = rec["scan_result"]["attempt_ids"]["A_SHARE"]
    ledger.record_worker_job_run(
        run_id="wjr_rec_linked_1",
        job_name="startup_recovery",
        trigger_source="STARTUP",
        started_at_utc="2026-12-24T07:29:00Z",
        finished_at_utc="2026-12-24T07:30:05Z",
        status="COMPLETED",
        attempt_id=att_id,
        orders_delta=0,
        intents_delta=0,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        detail={
            "recovery_status": "RECOVERED",
            "recovered_markets": ["A_SHARE"],
            "job_ids": {"A_SHARE": j_id},
            "attempt_ids": {"A_SHARE": att_id},
            "target_close_dates": {"A_SHARE": "2026-12-24"},
        },
    )
    rep_linked = audit_natural_windows_and_ashare_refresh(
        cfg=cfg,
        data_dir=ds,
        target_ashare_date="2026-12-24",
        as_of=t_1224,
    )
    assert rep_linked["recovery_runs_checked"] == 1
    assert rep_linked["recovery_audit_status"] == "VERIFIED_ZERO_ORDER"
    assert rep_linked["recovery_zero_order_verified"] is True
    assert rep_linked["all_enabled_markets_g1_ready"] is True
    assert rep_linked["formal_g1_approved"] is False

    # 4. Older date pass MUST NOT rescue missing/failed next trading day (2026-12-25)
    t_1225 = pd.Timestamp("2026-12-25T08:00:00Z")
    rep_old_only = audit_natural_windows_and_ashare_refresh(
        cfg=cfg,
        data_dir=ds,
        as_of=t_1225,
    )
    assert rep_old_only["all_enabled_markets_g1_ready"] is False
    assert rep_old_only["market_window_audits"]["A_SHARE"]["older_snapshot_ignored"] == "2026-12-24"

    # 5. Non-zero order delta during recovery MUST violate & block readiness!
    ledger.record_worker_job_run(
        run_id="wjr_rec_violation",
        job_name="startup_recovery",
        trigger_source="STARTUP",
        started_at_utc="2026-12-24T07:31:00Z",
        finished_at_utc="2026-12-24T07:31:05Z",
        status="COMPLETED",
        attempt_id=att_id,
        orders_delta=1,
        intents_delta=0,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        detail={"attempt_ids": {"A_SHARE": att_id}},
    )
    rep_viol = audit_natural_windows_and_ashare_refresh(
        cfg=cfg,
        data_dir=ds,
        target_ashare_date="2026-12-24",
        as_of=t_1224,
    )
    assert rep_viol["recovery_audit_status"] == "VIOLATION_NONZERO_ORDER_OR_INTENT"
    assert rep_viol["recovery_zero_order_verified"] is False
    assert rep_viol["all_enabled_markets_g1_ready"] is False


# ===========================================================================
# F36: Calendar-Driven Overdue Scan Obligations, Query Failure & Fault Closure
# ===========================================================================


def test_f36_calendar_obligations_overdue_lease_query_error_and_docker_api_ui_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUANT_ENABLE_SCHEDULER", "0")
    cfg = load_config("config/default.yaml")
    for m in cfg.markets:
        cfg.markets[m].enabled = m == Market.BTC
    cfg.system.data_dir = str(tmp_path / "ds")
    cfg.system.reports_dir = str(tmp_path / "reports")
    Path(cfg.system.data_dir).mkdir(parents=True, exist_ok=True)
    cfg_path = tmp_path / "cfg_btc.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")

    worker = QuantBackgroundWorker(config_path=cfg_path, env_path=tmp_path / ".env")
    ld = worker.ledger

    # 1. Initial boot grace & post-close window -> NOT_YET_DUE
    boot_now = datetime(2026, 12, 24, 0, 5, 0, tzinfo=timezone.utc)
    worker.started_at_utc = "2026-12-24T00:04:00Z"
    obs_grace = evaluate_calendar_scan_obligations(
        ld, ["BTC"], now_utc=boot_now, worker_started_at_utc=worker.started_at_utc
    )
    assert obs_grace["coverage_verified"] is True
    assert obs_grace["gaps"] == []
    assert obs_grace["markets"]["BTC"]["obligation_state"] == "NOT_YET_DUE"

    # 2. Past post-close & startup grace with NO job ever created (F36 counterexample!) -> OVERDUE_NO_JOB
    overdue_now = datetime(2026, 12, 24, 2, 0, 0, tzinfo=timezone.utc)
    overdue_iso = overdue_now.strftime("%Y-%m-%dT%H:%M:%SZ")
    worker.started_at_utc = "2026-12-24T01:00:00Z"
    hb_raw = {
        "status": "RUNNING",
        "hostname": "f36-host",
        "pid": 200,
        "started_at_utc": worker.started_at_utc,
        "deployment_commit": "local",
        "rule_version": cfg.framework.rule_version,
        "config_hash": cfg.config_hash(),
        "enabled_markets": ["BTC"],
        "heartbeat_at_utc": overdue_iso,
        "ws_monitor": {},
        "ops_summary": {"monitor": {"state": "DISABLED"}},
    }
    with ld._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES (?, ?, ?)",
            (WORKER_HEARTBEAT_KEY, json.dumps(hb_raw), overdue_iso),
        )
    hb_overdue = read_worker_heartbeat(ld, expected_markets=["BTC"], now_utc=overdue_now)
    assert hb_overdue["healthy"] is False
    assert hb_overdue["axes"]["scan_jobs_healthy"] is False
    assert hb_overdue["scan_gap_markets"] == ["BTC:2026-12-23:OVERDUE_NO_JOB"]

    # 3. Older date (2026-12-19) COMPLETED while 2026-12-20..23 have NO job -> consecutive missed streak detected!
    cl_19 = ld.claim_scan_job(
        market="BTC",
        target_close_date="2026-12-19",
        scheduled_at="2026-12-20T00:10:00Z",
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        trigger_type="SCHEDULED",
        lease_owner="w1",
        now_iso="2026-12-20T00:10:00Z",
        lease_ttl_seconds=60,
        universe_known=True,
        universe_symbols=["BTC/USDT"],
    )
    ld.commit_scan_attempt(
        job_id=cl_19["job_id"],
        attempt_id=cl_19["attempt_id"],
        lease_token=cl_19["lease_token"],
        now_iso="2026-12-20T00:10:30Z",
        status="COMPLETED",
        is_complete_coverage=True,
        end_reason="OK",
        universe_known=True,
        universe_symbols=["BTC/USDT"],
        symbol_results=[{"symbol": "BTC/USDT", "status": "NO_SIGNAL", "bar_count": 120, "last_bar_date": "2026-12-19"}],
        summary={},
    )
    # Even if Worker just booted 10s ago, having an older job while due date is missing MUST report OVERDUE_NO_JOB!
    obs_streak = evaluate_calendar_scan_obligations(
        ld,
        ["BTC"],
        now_utc=overdue_now,
        worker_started_at_utc="2026-12-24T01:59:50Z",
    )
    assert obs_streak["gaps"] == ["BTC:2026-12-23:OVERDUE_NO_JOB"]
    assert obs_streak["markets"]["BTC"]["missed_due_dates"] == [
        "2026-12-20",
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
    ]
    assert obs_streak["markets"]["BTC"]["missed_window_count"] == 4

    # 4. RUNNING job past lease_expires_at -> LEASE_EXPIRED
    cl_23 = ld.claim_scan_job(
        market="BTC",
        target_close_date="2026-12-23",
        scheduled_at="2026-12-24T01:00:00Z",
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        trigger_type="SCHEDULED",
        lease_owner="w1",
        now_iso="2026-12-24T01:00:00Z",
        lease_ttl_seconds=60,
        universe_known=True,
        universe_symbols=["BTC/USDT"],
    )
    obs_expired = evaluate_calendar_scan_obligations(ld, ["BTC"], now_utc=overdue_now)
    assert obs_expired["gaps"] == ["BTC:2026-12-23:LEASE_EXPIRED"]
    assert obs_expired["markets"]["BTC"]["obligation_state"] == "LEASE_EXPIRED"

    # 5. Coverage DB query exception MUST NEVER clear open startup_recovery fault (F36 counterexample 2!)
    worker.ledger.set_scan_drain(True, "DRAIN_TEST")
    deg_sr = worker.run_startup_recovery_job(drain_wait_seconds=0.0)
    worker.ledger.set_scan_drain(False, "DRAIN_CLEAR")
    assert deg_sr["status"] == "DEGRADED" and deg_sr["resolved"] is False
    assert len(ld.list_unresolved_worker_job_runs()) == 1

    orig_cov_fn = ld.get_scan_coverage_summary
    ld.get_scan_coverage_summary = lambda *a, **kw: (_ for _ in ()).throw(  # type: ignore[method-assign]
        sqlite3.OperationalError("simulated coverage table error")
    )
    worker._execute_tracked_job(job_name="live_scan", trigger_source="SCHEDULED", fn=lambda: ("COMPLETED", None, {}))
    # Unresolved fault MUST remain 1 (NOT cleared to 0!)
    assert len(ld.list_unresolved_worker_job_runs()) == 1
    hb_qfail = read_worker_heartbeat(ld, expected_markets=["BTC"], now_utc=overdue_now)
    assert hb_qfail["healthy"] is False
    assert hb_qfail["scan_coverage_verified"] is False
    assert "SCAN_COVERAGE_QUERY_FAILED:" in hb_qfail["health_reason"]
    ld.get_scan_coverage_summary = orig_cov_fn  # type: ignore[method-assign]

    # Verify Docker CLI (`qsys worker-health`) and API (`/api/snapshot`) show the exact same reason when gap persists
    worker.write_heartbeat("RUNNING")
    runner = CliRunner()
    cli_gap = runner.invoke(cli_app, ["worker-health", "--config-path", str(cfg_path)])
    assert cli_gap.exit_code == 1
    cli_json = json.loads(cli_gap.stdout)
    client = TestClient(create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env"))
    api_snap = client.get("/api/snapshot").json()
    assert api_snap["worker_health"]["healthy"] is False
    assert api_snap["worker_health"]["health_reason"] == cli_json["health_reason"]

    # 6. Complete the current expected BTC window & verify fault closes with original latency & resolved_by_run_id!
    cur_expected_btc = evaluate_calendar_scan_obligations(ld, ["BTC"])["markets"]["BTC"]["expected_close_date"]
    now_real_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ld.interrupt_stale_scan_jobs(now_iso=now_real_iso, force_all_running=True)
    cl_cur = ld.claim_scan_job(
        market="BTC",
        target_close_date=cur_expected_btc,
        scheduled_at=now_real_iso,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        trigger_type="SCHEDULED",
        lease_owner="w1",
        now_iso=now_real_iso,
        lease_ttl_seconds=120,
        universe_known=True,
        universe_symbols=["BTC/USDT"],
    )
    ok_btc_job = ld.commit_scan_attempt(
        job_id=cl_cur["job_id"],
        attempt_id=cl_cur["attempt_id"],
        lease_token=cl_cur["lease_token"],
        now_iso=now_real_iso,
        status="COMPLETED",
        is_complete_coverage=True,
        end_reason="OK",
        universe_known=True,
        universe_symbols=["BTC/USDT"],
        symbol_results=[{"symbol": "BTC/USDT", "status": "NO_SIGNAL", "bar_count": 150, "last_bar_date": cur_expected_btc}],
        summary={},
    )
    worker.scan_coordinator.run_scan = lambda **_kw: {  # type: ignore[method-assign]
        "data_gaps": [],
        "job_ids": {"BTC": ok_btc_job["job_id"]},
        "attempt_ids": {"BTC": cl_cur["attempt_id"]},
        "persisted_jobs": {"BTC": ok_btc_job},
    }
    rec_run = worker.run_scheduled_scan()
    assert rec_run["status"] == "COMPLETED"
    assert len(ld.list_unresolved_worker_job_runs()) == 0
    hb_recovered = read_worker_heartbeat(ld, expected_markets=["BTC"])
    assert hb_recovered["healthy"] is True
    assert hb_recovered["recent_resolutions"][0]["fault_run_id"] == deg_sr["run_id"]
    assert hb_recovered["recent_resolutions"][0]["resolved_by_run_id"] == rec_run["run_id"]
    assert hb_recovered["recent_resolutions"][0]["original_latency_seconds"] is not None


# ===========================================================================
# F37: Dual-Endpoint WS Isolation, Reconnect Dedup, Protection Block & DR Funding
# ===========================================================================


def test_f37_dual_ws_channel_isolation_reconnect_dedup_protection_block_and_backup_funding(
    tmp_path: Path,
) -> None:
    callbacks: list[tuple[str, list[dict]]] = []
    ws = OKXPrivateWSMonitor(
        creds_loader=lambda: OKXCredentials("k", "s", "p", simulated=True),
        on_private_event=lambda ch, msg: callbacks.append((ch, msg["data"])),
        min_callback_interval_sec=0.0,
    )

    # 1. Exact F37 counterexample: private login succeeds, orders-algo subscribe rejected (60018)
    assert ws.handle_raw_message(json.dumps({"event": "login", "code": "0", "msg": ""}), endpoint="private") == "LOGIN_OK"
    ws.handle_raw_message(
        json.dumps({"event": "subscribe", "arg": {"channel": "orders", "instType": "SWAP"}}),
        endpoint="private",
    )
    ws.handle_raw_message(
        json.dumps({"event": "subscribe", "arg": {"channel": "positions", "instType": "SWAP"}}),
        endpoint="private",
    )
    ws.handle_raw_message(
        json.dumps({"event": "error", "code": "60018", "msg": "Wrong URL or channel:orders-algo,instType:SWAP doesn't exist"}),
        endpoint="private",
    )
    st_deg = ws.status()
    assert st_deg["private_channels_ready"] is True
    assert st_deg["algo_channel_ready"] is False
    assert st_deg["all_channels_ready"] is False
    assert st_deg["authenticated"] is False
    assert st_deg["degraded"] is True
    assert st_deg["ws_health_state"] == "DEGRADED_ALGO_CHANNEL"
    assert "orders-algo" in st_deg["connections"]["business"]["rejected_channels"]

    # 2. When protection cannot be confirmed (stale/missing reconcile), new risk orders MUST be blocked!
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "ds")
    Path(cfg.system.data_dir).mkdir(parents=True, exist_ok=True)
    ld = PortfolioLedger(Path(cfg.system.data_dir) / "ledger.db", cfg)
    ad = _BoundaryMockOKXAdapter()
    oms = OrderManagementSystem(cfg, ld, ad)
    stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=420)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ld.save_reconcile_report({"status": "MATCHED", "checked_at": stale_ts, "discrepancies": []})
    with pytest.raises(ValueError):
        oms.submit_okx_order(
            market=Market.BTC,
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG,
            size=1.0,
            stop_loss_price=8500.0,
            leverage=2.0,
            ref_price=9000.0,
            ct_val=0.01,
            source="MANUAL",
            intent_id="F37_BLOCKED_WHEN_PROTECTION_STALE",
            verify_live_risk_and_protection=True,
        )
    assert ld.count_oms_orders_and_intents()[0] == 0

    # 3. Reconnect `/ws/v5/business`, login + subscribe `orders-algo`, then disconnect & replay duplicate fill!
    ws.mark_endpoint_disconnected("business", "RECONNECT_TO_BUSINESS_ENDPOINT")
    assert ws.handle_raw_message(json.dumps({"event": "login", "code": "0", "msg": ""}), endpoint="business") == "LOGIN_OK"
    assert (
        ws.handle_raw_message(
            json.dumps({"event": "subscribe", "arg": {"channel": "orders-algo", "instType": "SWAP"}}),
            endpoint="business",
        )
        == "SUBSCRIBED:orders-algo"
    )
    ws.handle_raw_message("pong", endpoint="business")
    st_ready = ws.status()
    assert st_ready["all_channels_ready"] is True
    assert st_ready["authenticated"] is True
    assert st_ready["ws_health_state"] == "READY_ALL_SUBSCRIBED"
    assert st_ready["connections"]["business"]["last_reconnect_result"] == "RECONNECTED_AND_SUBSCRIBED"
    assert st_ready["connections"]["business"]["last_heartbeat_at_utc"] is not None

    fill_frame = json.dumps(
        {
            "arg": {"channel": "orders"},
            "data": [{"ordId": "ORD_99", "tradeId": "TRD_77", "accFillSz": "2", "state": "filled", "uTime": "1766550001000"}],
        }
    )
    assert ws.handle_raw_message(fill_frame, endpoint="private") == "DATA:orders"
    # Simulate disconnect & reconnect pushing the exact same fill event again -> dropped as DUPLICATE!
    ws.mark_endpoint_disconnected("private", "TRANSIENT_DROP")
    ws.handle_raw_message(json.dumps({"event": "login", "code": "0", "msg": ""}), endpoint="private")
    ws.handle_raw_message(json.dumps({"event": "subscribe", "arg": {"channel": "orders", "instType": "SWAP"}}), endpoint="private")
    ws.handle_raw_message(json.dumps({"event": "subscribe", "arg": {"channel": "positions", "instType": "SWAP"}}), endpoint="private")
    assert ws.handle_raw_message(fill_frame, endpoint="private") == "DUPLICATE:orders"
    assert len(callbacks) == 1
    assert ws.status()["duplicate_events_dropped"] == 1

    ev_ledger = ReplayableExecutionLedger(ld)
    for _ in range(2):
        ev_ledger.record_fill_event(
            environment="paper",
            account_id="demo_okx",
            exchange_event_id="ORD_99:TRD_77",
            market="BTC",
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            cycle_id="CYC_F37",
            direction="LONG",
            side="buy",
            qty="2",
            price="95000",
            fee="-0.95",
            currency="USDT",
            event_time_utc="2026-12-24T05:00:00Z",
            intent_id="INT_F37",
            cl_ord_id="CL_F37",
            exchange_ord_id="ORD_99",
            ct_val="0.01",
        )
    assert ev_ledger.snapshot_summary().fills_count == 1

    # 4. Unified legacy timeline + real-schema non-empty funding backup restore verification
    legacy_rep = build_legacy_issues_audit_report(ledger_db_path=ld.db_path, output_dir=tmp_path / "legacy_out")
    assert legacy_rep["g2_blocked"] is True
    assert legacy_rep["timeline_events_count"] >= 2
    assert (tmp_path / "legacy_out" / "legacy_event_timeline.jsonl").is_file()

    ShadowObservationStore(Path(cfg.system.data_dir) / "shadow_ledger.db")
    f_dir = Path(cfg.system.data_dir) / "okx_funding"
    f_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        [
            {
                "inst_id": "BTC-USDT-SWAP",
                "funding_time_ms": 1766448000000,
                "funding_time_utc": "2026-12-23T00:00:00Z",
                "funding_rate": 0.0001,
                "realized_rate": 0.0001,
                "method": "next_period",
            }
        ]
    ).to_parquet(f_dir / "BTC-USDT-SWAP.parquet", index=False)
    fkey = Fernet.generate_key().decode("utf-8")
    b_entry = create_encrypted_state_bundle(
        data_dir=cfg.system.data_dir,
        backup_dir=tmp_path / "bkp",
        encrypt_key=fkey,
    )
    dr_res = verify_encrypted_backup_restore(
        bundle_path=tmp_path / "bkp" / str(b_entry["encrypted_file"]),
        encrypt_key=fkey,
        source_data_dir=cfg.system.data_dir,
        second_independent_host=False,
    )
    assert dr_res["funding_parquet_files_count"] == 1
    assert dr_res["funding_total_rows"] == 1
    assert dr_res["funding_archive_verified"] is True
    assert dr_res["restore_integrity_verified"] is True
    assert dr_res["dr_gate_passed"] is False


# ===========================================================================
# F38: Three-Stage OOS Separation, Coherence, 2x Funding Scale & V8 Forensics
# ===========================================================================


def test_f38_three_stage_oos_coherence_2x_funding_scale_and_v8_forensics(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")

    # 1. Exact F38 counterexample: 1-day synthetic bar + passing mocked full-window stats MUST be rejected!
    one_bar = pd.DataFrame(
        {
            "open": [95000.0],
            "high": [96000.0],
            "low": [94000.0],
            "close": [95500.0],
            "volume": [100.0],
            "bar_source": ["okx:swap"],
        },
        index=pd.to_datetime(["2026-12-18"]),
    )
    fake_runs = [
        {
            "market": "BTC",
            "rolling_mode": "PYR2_4_2_1",
            "cost_mult": 1,
            "complete_cycle_count": 35,
            "total_return_pct": 25.0,
            "bootstrap_95_lower_cycle_pnl": 120.0,
            "top2_share_of_net_pct": 30.0,
        },
        {
            "market": "BTC",
            "rolling_mode": "PYR2_4_2_1",
            "cost_mult": 2,
            "complete_cycle_count": 35,
            "total_return_pct": 18.0,
            "bootstrap_95_lower_cycle_pnl": 85.0,
            "top2_share_of_net_pct": 32.0,
        },
    ]
    verdict_ce = build_v32_per_market_oos_verdicts(
        cfg=cfg,
        pure_bars={Market.BTC: {"BTC/USDT": one_bar}},
        funding_map={},
        pure_contract_runs=fake_runs,
        archived_cycle_rows=[],
        as01_audit={},
        selection_cutoff_date="2026-12-18",
    )
    assert verdict_ce["live_readiness_output_permitted"] is False
    assert verdict_ce["any_market_live_ready"] is False
    btc_ce = verdict_ce["markets"]["BTC"]
    assert btc_ce["data_summary_coherent"] is False
    assert "BARS_SHA256_MISMATCH_WITH_SUMMARY" in btc_ce["coherence_errors"]
    assert btc_ce["stage_2_temporal_holdout_40pct"]["evaluated"] is False
    assert btc_ce["stage_2_temporal_holdout_40pct"]["status"] == "INSUFFICIENT_BARS_FOR_HOLDOUT"
    assert btc_ce["t37_live_promotion_passed"] is False
    assert btc_ce["verdict"] == "RESEARCH_AND_SHADOW_ONLY"

    # 2. Full OHLCV content hash changes on a single close edit even with identical row count & boundary dates
    mutated_bar = one_bar.copy()
    mutated_bar.loc[mutated_bar.index[0], "close"] = 95501.0
    assert compute_market_bars_sha256({"BTC/USDT": one_bar}) != compute_market_bars_sha256({"BTC/USDT": mutated_bar})

    # 3. Funding loader supports archiver schema (`funding_time_ms` + `funding_rate` / `rate`)
    f_dir = tmp_path / "okx_funding"
    f_dir.mkdir(parents=True)
    pd.DataFrame(
        {
            "inst_id": ["BTC-USDT-SWAP", "BTC-USDT-SWAP"],
            "funding_time_ms": [1766448000000, 1766476800000],
            "funding_rate": [0.0002, 0.0001],
        }
    ).to_parquet(f_dir / "BTC-USDT-SWAP.parquet", index=False)
    pd.DataFrame(
        {
            "inst_id": ["XAU-USDT-SWAP"],
            "funding_time_ms": [1766448000000],
            "rate": [0.00015],
        }
    ).to_parquet(f_dir / "XAU-USDT-SWAP.parquet", index=False)
    f_map, f_cov = load_archived_daily_funding_series(
        tmp_path,
        {Market.BTC: ["BTC/USDT"], Market.COMMODITY: ["XAU"]},
    )
    assert f_cov["BTC-USDT-SWAP"]["archived"] is True and f_cov["BTC-USDT-SWAP"]["days"] == 1
    assert f_cov["XAU-USDT-SWAP"]["archived"] is True and (Market.COMMODITY, "XAU") in f_map
    assert abs(float(f_map[(Market.BTC, "BTC/USDT")].iloc[0]) - 0.0003) < 1e-9

    # 4. >= 140 bars evaluates BOTH 1x & 2x on 40% temporal holdout while keeping any_market_live_ready=False
    bars_150 = _synth_bars("2026-12-18", n=150, base=50000.0, source="okx:swap")
    sha_150 = compute_market_bars_sha256({"BTC/USDT": bars_150})
    coherent_runs = [
        {
            "market": "BTC",
            "rolling_mode": "PYR2_4_2_1",
            "cost_mult": 1,
            "source_bars_sha256": sha_150,
            "complete_cycle_count": 2,
            "total_return_pct": 4.0,
            "bootstrap_95_lower_cycle_pnl": -10.0,
            "top2_share_of_net_pct": 100.0,
        },
        {
            "market": "BTC",
            "rolling_mode": "PYR2_4_2_1",
            "cost_mult": 2,
            "source_bars_sha256": sha_150,
            "complete_cycle_count": 2,
            "total_return_pct": 2.0,
            "bootstrap_95_lower_cycle_pnl": -15.0,
            "top2_share_of_net_pct": 100.0,
        },
    ]
    verdict_150 = build_v32_per_market_oos_verdicts(
        cfg=cfg,
        pure_bars={Market.BTC: {"BTC/USDT": bars_150}},
        funding_map=f_map,
        pure_contract_runs=coherent_runs,
        archived_cycle_rows=[],
        as01_audit={},
        selection_cutoff_date="2026-12-18",
    )
    btc_150 = verdict_150["markets"]["BTC"]
    assert btc_150["data_summary_coherent"] is True
    assert btc_150["stage_2_temporal_holdout_40pct"]["evaluated"] is True
    assert "oos_return_1x_pct" in btc_150["stage_2_temporal_holdout_40pct"]
    assert "oos_return_2x_pct" in btc_150["stage_2_temporal_holdout_40pct"]
    assert verdict_150["any_market_live_ready"] is False

    # 5. Deterministic V8 forensic cross-check (self-contained fixture so clean CI needs no local data_store)
    v8_fix = tmp_path / "v8_fixture"
    (v8_fix / "as01").mkdir(parents=True)
    (v8_fix / "funding_coverage").mkdir(parents=True)
    pd.DataFrame(
        [
            {
                "run": "btc_2020-07-01_pyr2_1x",
                "initial": 15000.0,
                "final": 58102.46,
                "return_pct": 287.35,
                "realized": 25385.34,
                "unrealized_net": 17717.11,
                "top2_pct": 89.87,
                "ex_top2_pct": 17.14,
                "proxy_leg_days_pct": 94.82,
            },
            {
                "run": "btc_2020-07-01_pyr2_2x",
                "initial": 15000.0,
                "final": 32807.33,
                "return_pct": 118.72,
                "realized": 14130.51,
                "unrealized_net": 3676.83,
                "top2_pct": 123.30,
                "ex_top2_pct": -21.95,
                "proxy_leg_days_pct": 94.99,
            },
            {
                "run": "btc_2020-07-01_none_2x",
                "initial": 15000.0,
                "final": 44056.10,
                "return_pct": 193.71,
                "realized": 16004.18,
                "unrealized_net": 13051.92,
                "top2_pct": 101.30,
                "ex_top2_pct": -1.38,
                "proxy_leg_days_pct": 93.31,
            },
        ]
    ).to_csv(v8_fix / "review_34.csv", index=False)
    pd.DataFrame({"date": ["2026-07-09", "2026-12-17"], "equity": [507215.14, 507215.14]}).to_csv(
        v8_fix / "as01" / "as01_1x_equity.csv", index=False
    )
    pd.DataFrame(
        [
            {"symbol": "000001.SZ", "industry": "银行"},
            {"symbol": "000002.SZ", "industry": "A股未标注(000002.SZ)"},
        ]
    ).to_csv(v8_fix / "as01" / "universe.csv", index=False)
    pd.DataFrame([{"symbol": "000002.SZ"}, {"symbol": "000001.SZ"}]).to_csv(
        v8_fix / "as01" / "as01_1x_cycles.csv", index=False
    )
    (v8_fix / "funding_coverage" / "summary.json").write_text(
        json.dumps(
            [
                {
                    "market": "US_STOCK",
                    "mode": "PYR2",
                    "cost": 1,
                    "total_return_pct": 5.50,
                    "trade_only_reported_cycles": 65,
                    "total_costs": 2100.58,
                    "all_fixed_proxy_funding": 1526.45,
                    "all_archived_funding_net": -101.16,
                    "all_fixed_proxy_share_pct": 72.83,
                },
                {
                    "market": "US_STOCK",
                    "mode": "PYR2",
                    "cost": 2,
                    "total_return_pct": -2.15,
                    "trade_only_reported_cycles": 64,
                    "total_costs": 4070.67,
                    "all_fixed_proxy_funding": 2937.44,
                    "all_archived_funding_net": -51.14,
                    "all_fixed_proxy_share_pct": 74.12,
                },
            ]
        ),
        encoding="utf-8",
    )
    ds_bm = tmp_path / "bm_ds"
    wh_bm = DataWarehouse(ds_bm, providers={m: _NoopProvider() for m in cfg.markets})
    dates_bm = pd.bdate_range("2026-03-01", "2026-12-17")
    # Declining series keeps close < MA60 across 2026-07-09..2026-12-17 -> 0 LONG_ONLY days
    closes_bm = [5000.0 - i * 3.0 for i in range(len(dates_bm))]
    wh_bm.save_ohlcv(
        Market.A_SHARE,
        "000300.SH",
        pd.DataFrame(
            {
                "open": closes_bm,
                "high": [c + 5.0 for c in closes_bm],
                "low": [c - 5.0 for c in closes_bm],
                "close": closes_bm,
                "volume": [1e8] * len(dates_bm),
            },
            index=dates_bm,
        ),
        Timeframe.D1,
    )
    forensic = build_v8_review_forensic_crosscheck(cfg=cfg, data_dir=ds_bm, v8_review_dir=v8_fix)
    assert forensic["available"] is True
    assert forensic["AS01"]["csi300_macro_regime_20260709_20261217"]["long_only_bull_days"] == 0
    assert forensic["AS01"]["unknown_industry_audit"]["unknown_industry_symbols"] == 1
    assert forensic["AS01"]["unknown_industry_audit"]["cycles_in_unknown_industry_buckets"] == 1
    assert forensic["BTC01_LONG_WINDOW"]["pyr2_1x_top2_complete_cycles_share_of_realized_pct"] == 89.87
    assert forensic["SWAP_2X_COST_DECOMPOSITION"]["US01_PYR2"]["return_2x_pct"] == -2.15
