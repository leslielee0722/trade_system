"""Batch A (T17, T18, T19) Entry-Point Integration & Fault-Injection Tests.

Tests real API (TestClient), CLI (CliRunner), ScanJobCoordinator, and ShadowObservationStore
in isolated temp directories with ZERO network, ZERO real alerts, and ZERO exchange writes.
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from unittest.mock import patch

from fastapi.testclient import TestClient
import pandas as pd
import pytest
from typer.testing import CliRunner
import yaml

from quant_system.api.server import create_app
from quant_system.cli import app as cli_app
from quant_system.core.config import load_config
from quant_system.core.models import Market
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.shadow_runner import ShadowObservationStore, make_batch_id
from quant_system.ops.readiness_report import GateStatus, build_readiness_report_from_disk


def _write_cfg(
    tmp_path: Path,
    *,
    us_enabled: bool = False,
    commodity_enabled: bool = False,
    a_enabled: bool = True,
    btc_enabled: bool = True,
) -> tuple[Path, object]:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = a_enabled
    cfg.markets[Market.BTC].enabled = btc_enabled
    cfg.markets[Market.US_STOCK].enabled = us_enabled
    if Market.COMMODITY in cfg.markets:
        cfg.markets[Market.COMMODITY].enabled = commodity_enabled
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    return cfg_path, cfg


def _seed_full_valid_evidence(
    tmp_path: Path,
    cfg,
    *,
    now_iso: str = "2026-12-22T12:00:00Z",
    commit: str = "54982df395ce",
    demo_authorized: bool = True,
    real_funds_authorized: bool = False,
) -> Path:
    ev_dir = tmp_path / "reports" / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    rv = cfg.framework.rule_version
    ch = cfg.config_hash()

    enabled_mkts = sorted(m.value for m, mc in cfg.markets.items() if mc.enabled)
    (ev_dir / "decision_parity.json").write_text(
        json.dumps(
            {
                "verified_at_utc": now_iso,
                "environment": cfg.system.environment,
                "rule_version": rv,
                "config_hash": ch,
                "verified": True,
                "observed_source": "LIVE_SCANNER_COMMITTED",
                "expected_rows": 42 * max(1, len(enabled_mkts)),
                "observed_rows": 42 * max(1, len(enabled_mkts)),
                "compared_rows": 42 * max(1, len(enabled_mkts)),
                "missing_rows": 0,
                "mismatched_rows": 0,
                "unexplained_mismatches": 0,
                "markets": {
                    m_name: {
                        "verified": True,
                        "observed_source": "LIVE_SCANNER_COMMITTED",
                        "attempt_id": f"att_seed_{m_name.lower()}",
                        "input_sha256": "a" * 64,
                        "expected_rows": 42,
                        "observed_rows": 42,
                        "compared_rows": 42,
                        "missing_rows": 0,
                        "mismatched_rows": 0,
                        "unexplained_mismatches": 0,
                    }
                    for m_name in enabled_mkts
                },
            }
        ),
        encoding="utf-8",
    )
    (ev_dir / "execution_safety.json").write_text(
        json.dumps(
            {
                "verified_at_utc": now_iso,
                "commit": commit,
                "duplicate_order_tests_passed": True,
                "protection_recheck_tests_passed": True,
            }
        ),
        encoding="utf-8",
    )
    (ev_dir / "alert_delivery.json").write_text(
        json.dumps(
            {
                "verified_at_utc": now_iso,
                "external_delivery_confirmed": True,
                "delivery_verified": True,
            }
        ),
        encoding="utf-8",
    )
    (ev_dir / "dr_rehearsal.json").write_text(
        json.dumps(
            {
                "rehearsed_at_utc": now_iso,
                "verified": True,
                "off_host_verified": True,
                "rto_seconds": 120.0,
            }
        ),
        encoding="utf-8",
    )
    (ev_dir / "legacy_issues.json").write_text(
        json.dumps(
            {
                "verified_at_utc": now_iso,
                "items": [
                    {"id": "BTC-LIQ-NOTICE", "title": "BTC 界面强平提示核查", "status": "RESOLVED"},
                    {"id": "NVDA-LEGACY-EXIT", "title": "NVDA 旧空仓处置", "status": "RESOLVED"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (ev_dir / "market_verdicts.json").write_text(
        json.dumps(
            {
                "verified_at_utc": now_iso,
                "rule_version": rv,
                "config_hash": ch,
                "markets": {
                    "A_SHARE": {
                        "verdict": "CONTINUE_SHADOW",
                        "demo_cycles_verified": False,
                        "cost_and_liquidity_verified": False,
                        "reason": "仅完成历史回测初筛",
                    },
                    "BTC": {
                        "verdict": "CONTINUE_SHADOW",
                        "demo_cycles_verified": True,
                        "cost_and_liquidity_verified": True,
                        "reason": "完成模拟周期核验",
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (ev_dir / "authorizations.json").write_text(
        json.dumps(
            {
                "verified_at_utc": now_iso,
                "rule_version": rv,
                "config_hash": ch,
                "demo_execution_authorized": demo_authorized,
                "real_funds_authorized": real_funds_authorized,
            }
        ),
        encoding="utf-8",
    )
    return ev_dir


def _seed_valid_30d_shadow(
    tmp_path: Path,
    cfg,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    ev_dir: Path | None = None,
) -> ShadowObservationStore:
    import hashlib
    from quant_system.live.market_clock import expected_sessions

    now_ts = pd.Timestamp.now(tz="UTC")
    eff_end = end_date or now_ts.normalize().strftime("%Y-%m-%d")
    eff_start = start_date or (pd.Timestamp(eff_end) - pd.Timedelta(days=30)).strftime("%Y-%m-%d")
    shadow = ShadowObservationStore(tmp_path / "data_store" / "shadow_ledger.db")
    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)

    ev_sha = "a" * 64
    ev_ver_at = (now_ts - pd.Timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if ev_dir is not None and (ev_dir / "decision_parity.json").exists():
        ev_file = ev_dir / "decision_parity.json"
        ev_sha = hashlib.sha256(ev_file.read_bytes()).hexdigest()
        ev_ver_at = json.loads(ev_file.read_text(encoding="utf-8")).get("verified_at_utc") or ev_ver_at

    # Anchor formal batch 1 minute after eff_start 00:00Z so eff_start is the first due BTC window
    g1_anchor_ts = pd.Timestamp(eff_start, tz="UTC") + pd.Timedelta(minutes=1)
    g1_anchor_iso = g1_anchor_ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    en_markets = sorted(m.value for m, mc in cfg.markets.items() if mc.enabled)
    fb = shadow.start_formal_batch(
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        enabled_markets=en_markets,
        g1_approved_at_utc=g1_anchor_iso,
        g1_evidence_sha256=ev_sha,
        g1_evidence_verified_at_utc=ev_ver_at,
        evidence_ttl_days=60,
    )
    batch_id = fb["batch_id"]
    for m in (Market.A_SHARE, Market.BTC):
        if not cfg.markets[m].enabled:
            continue
        exp = expected_sessions(m, eff_start, eff_end, now_ts)
        for s in exp["sessions"]:
            if s["due"]:
                shadow.record_window(
                    observed_date=s["target_close_date"],
                    market=m.value,
                    target_close_date=s["target_close_date"],
                    on_time=True,
                    decision_diff_verified=True,
                    batch_id=batch_id,
                    environment=cfg.system.environment,
                    rule_version=cfg.framework.rule_version,
                    config_hash=cfg.config_hash(),
                    event_time_utc=s["expected_close_utc"],
                )

    # Seed real completed recovery jobs in ledger.db after g1_anchor for F18 drill cross-verification
    d1_base = g1_anchor_ts + pd.Timedelta(days=5)
    d2_base = g1_anchor_ts + pd.Timedelta(days=10)
    d1_s, d1_m, d1_e = (
        d1_base.strftime("%Y-%m-%dT01:00:00Z"),
        d1_base.strftime("%Y-%m-%dT01:00:10Z"),
        d1_base.strftime("%Y-%m-%dT01:01:30Z"),
    )
    d2_s, d2_m, d2_e = (
        d2_base.strftime("%Y-%m-%dT01:00:00Z"),
        d2_base.strftime("%Y-%m-%dT01:02:00Z"),
        d2_base.strftime("%Y-%m-%dT01:06:00Z"),
    )
    cl1 = ledger.claim_scan_job(
        market="BTC", target_close_date=d1_base.strftime("%Y-%m-%d"), scheduled_at=d1_m,
        rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash(),
        trigger_type="RECOVERY", lease_owner="t18:1", now_iso=d1_m,
        recovery_only=True, universe_known=True, universe_symbols=["BTC/USDT"], allow_rerun_completed=True,
    )
    assert cl1 is not None
    ledger.commit_scan_attempt(
        job_id=cl1["job_id"], attempt_id=cl1["attempt_id"], lease_token=cl1["lease_token"],
        now_iso=d1_base.strftime("%Y-%m-%dT01:01:00Z"), status="COMPLETED", end_reason="OK_RECOVERY",
        universe_known=True, universe_symbols=["BTC/USDT"],
        symbol_results=[{"symbol": "BTC/USDT", "status": "NO_SIGNAL", "bar_count": 100, "last_bar_date": d1_base.strftime("%Y-%m-%d"), "detail": ""}],
        is_complete_coverage=True, summary={"signals_approved": 0},
    )
    cl2 = ledger.claim_scan_job(
        market="A_SHARE", target_close_date=d2_base.strftime("%Y-%m-%d"), scheduled_at=d2_m,
        rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash(),
        trigger_type="RECOVERY", lease_owner="t18:2", now_iso=d2_m,
        recovery_only=True, universe_known=True, universe_symbols=["600519.SH"], allow_rerun_completed=True,
    )
    assert cl2 is not None
    ledger.commit_scan_attempt(
        job_id=cl2["job_id"], attempt_id=cl2["attempt_id"], lease_token=cl2["lease_token"],
        now_iso=d2_base.strftime("%Y-%m-%dT01:05:00Z"), status="COMPLETED", end_reason="OK_RECOVERY",
        universe_known=True, universe_symbols=["600519.SH"],
        symbol_results=[{"symbol": "600519.SH", "status": "NO_SIGNAL", "bar_count": 100, "last_bar_date": d2_base.strftime("%Y-%m-%d"), "detail": ""}],
        is_complete_coverage=True, summary={"signals_approved": 0},
    )
    shadow.record_drill(
        "PLANNED_RESTART",
        passed=True,
        notes="verified drain restart",
        batch_id=batch_id,
        fault_started_at=d1_s,
        detected_at=d1_m,
        recovered_at=d1_e,
        backfill_job_id=cl1["job_id"],
        orders_emitted=0,
        ledger_db_path=ledger.db_path,
    )
    shadow.record_drill(
        "ISOLATED_DISCONNECT",
        passed=True,
        notes="verified disconnect recovery",
        batch_id=batch_id,
        fault_started_at=d2_s,
        detected_at=d2_m,
        recovered_at=d2_e,
        backfill_job_id=cl2["job_id"],
        orders_emitted=0,
        ledger_db_path=ledger.db_path,
    )
    return shadow


def test_t17_readonly_get_never_creates_dbs_or_triggers_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("DASHBOARD_USER", "DASHBOARD_PASSWORD", "REQUIRE_DASHBOARD_AUTH"):
        monkeypatch.delenv(key, raising=False)
    cfg_path, cfg = _write_cfg(tmp_path)

    # 1. CLI readiness-report on empty directory MUST NOT create ledger.db or shadow_ledger.db, and MUST NOT pass!
    runner = CliRunner()
    res = runner.invoke(cli_app, ["readiness-report", "--config-path", str(cfg_path)])
    assert res.exit_code == 0, res.output
    cli_rep = json.loads(res.stdout)
    assert not (tmp_path / "data_store" / "ledger.db").exists()
    assert not (tmp_path / "data_store" / "shadow_ledger.db").exists()
    gates = {g["gate"]: g for g in cli_rep["gates"]}
    assert gates["ENTER_SHADOW"]["status"] == GateStatus.INSUFFICIENT_EVIDENCE.value
    assert gates["ENTER_DEMO_EXECUTION"]["status"] == GateStatus.INSUFFICIENT_EVIDENCE.value
    assert cli_rep["markets"]["US_STOCK"]["status"] == GateStatus.NOT_APPLICABLE.value
    assert cli_rep["auto_enables_trading"] is False

    # 2. GET /api/dashboard?scan=true&refresh=true MUST NOT invoke scan_all or create shadow DB!
    with patch("quant_system.live.scanner.LiveSignalScanner.scan_all", side_effect=AssertionError("GET triggered scan!")):
        client = TestClient(create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env"))
        r_dash = client.get("/api/dashboard?scan=true&refresh=true")
        assert r_dash.status_code == 200
        r_sh = client.get("/api/shadow/report")
        assert r_sh.status_code == 200
        assert r_sh.json()["db_exists"] is False
        assert not (tmp_path / "data_store" / "shadow_ledger.db").exists()


def test_t18_api_cli_parity_corruption_expiry_version_mismatch_and_empty_markets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for key in ("DASHBOARD_USER", "DASHBOARD_PASSWORD", "REQUIRE_DASHBOARD_AUTH"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DEPLOYMENT_COMMIT", "54982df395ce")
    cfg_path, cfg = _write_cfg(tmp_path)
    PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    ev_dir = _seed_full_valid_evidence(tmp_path, cfg)
    _seed_valid_30d_shadow(tmp_path, cfg, ev_dir=ev_dir)

    # 1. Exact API vs CLI parity on identical full evidence
    runner = CliRunner()
    cli_rep = json.loads(runner.invoke(cli_app, ["readiness-report", "--config-path", str(cfg_path)]).stdout)
    client = TestClient(create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env"))
    api_rep = client.get("/api/readiness/report").json()

    for rep in (cli_rep, api_rep):
        rep.pop("generated_at_utc", None)
    assert api_rep == cli_rep

    gates = {g["gate"]: g for g in api_rep["gates"]}
    assert gates["ENTER_SHADOW"]["status"] == GateStatus.PASSED.value
    assert gates["ENTER_DEMO_EXECUTION"]["status"] == GateStatus.PASSED.value
    assert gates["PRE_LIVE_REAL_FUNDS"]["status"] == GateStatus.FAILED.value
    # A_SHARE only has CONTINUE_SHADOW (no demo cycles verified) -> MUST NOT pass Gate 3!
    assert api_rep["markets"]["A_SHARE"]["status"] == GateStatus.INSUFFICIENT_EVIDENCE.value
    assert api_rep["markets"]["BTC"]["status"] == GateStatus.PASSED.value
    assert api_rep["markets"]["US_STOCK"]["status"] == GateStatus.NOT_APPLICABLE.value

    # 2. Unresolved legacy issue blocks ENTER_DEMO_EXECUTION even when safe_mode=False & pending_exits=[]
    (ev_dir / "legacy_issues.json").write_text(
        json.dumps({"verified_at_utc": "2026-12-23T06:00:00Z", "items": [{"id": "BTC-LIQ", "title": "强平提示", "status": "PENDING_VERIFICATION"}]}),
        encoding="utf-8",
    )
    rep_leg = build_readiness_report_from_disk(cfg, deployment_commit="54982df395ce", as_of_utc="2026-12-23T06:00:00Z")
    assert {g["gate"]: g for g in rep_leg["gates"]}["ENTER_DEMO_EXECUTION"]["status"] == GateStatus.FAILED.value

    # Restore legacy_issues and test deleting, corrupting, expiring, and version-mismatching evidence
    _seed_full_valid_evidence(tmp_path, cfg)
    (ev_dir / "decision_parity.json").unlink()
    rep_miss = build_readiness_report_from_disk(cfg, deployment_commit="54982df395ce", as_of_utc="2026-12-23T06:00:00Z")
    assert {g["gate"]: g for g in rep_miss["gates"]}["ENTER_SHADOW"]["status"] == GateStatus.INSUFFICIENT_EVIDENCE.value

    (ev_dir / "decision_parity.json").write_text("{broken json", encoding="utf-8")
    rep_corrupt = build_readiness_report_from_disk(cfg, deployment_commit="54982df395ce", as_of_utc="2026-12-23T06:00:00Z")
    assert {g["gate"]: g for g in rep_corrupt["gates"]}["ENTER_SHADOW"]["status"] == GateStatus.FAILED.value

    # Old config_hash rejected
    (ev_dir / "decision_parity.json").write_text(
        json.dumps({"verified_at_utc": "2026-12-23T06:00:00Z", "rule_version": "v2.8-execution", "config_hash": "fb03ac7a636e", "verified": True, "compared_rows": 10, "unexplained_mismatches": 0}),
        encoding="utf-8",
    )
    rep_old = build_readiness_report_from_disk(cfg, deployment_commit="54982df395ce", as_of_utc="2026-12-23T06:00:00Z")
    assert {g["gate"]: g for g in rep_old["gates"]}["ENTER_SHADOW"]["status"] == GateStatus.INSUFFICIENT_EVIDENCE.value

    # Empty enabled markets set MUST FAIL overall acceptance!
    _, cfg_empty = _write_cfg(tmp_path, a_enabled=False, btc_enabled=False, us_enabled=False)
    rep_empty = build_readiness_report_from_disk(cfg_empty, deployment_commit="54982df395ce", as_of_utc="2026-12-23T06:00:00Z")
    assert {g["gate"]: g for g in rep_empty["gates"]}["ENTER_SHADOW"]["status"] == GateStatus.FAILED.value
    assert rep_empty["overall_recommendation"] == "OFFLINE_RESEARCH_ONLY"


def test_t19_shadow_calendar_gaps_batch_isolation_drills_and_exports(tmp_path: Path) -> None:
    _, cfg = _write_cfg(tmp_path)
    shadow = ShadowObservationStore(tmp_path / "shadow_ledger.db")
    v3_batch = make_batch_id(cfg.system.environment, cfg.framework.rule_version, cfg.config_hash())
    v28_batch = make_batch_id("paper", "v2.8-execution", "fb03ac7a636e")

    # 1. Cross-version isolation: legacy v2.8 US_STOCK window MUST NOT pollute v3.0-shadow batch
    shadow.record_window(
        observed_date="2026-12-20", market="US_STOCK", target_close_date="2026-12-20",
        on_time=True, decision_diff_verified=True, batch_id=v28_batch, rule_version="v2.8-execution", config_hash="fb03ac7a636e",
    )
    # 2. Full-day missed scan (2026-12-21 present, 2026-12-22 NEVER created, 2026-12-23 present)
    shadow.record_window(
        observed_date="2026-12-21", market="BTC", target_close_date="2026-12-21",
        on_time=True, decision_diff_verified=True, batch_id=v3_batch, rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash(),
    )
    shadow.record_window(
        observed_date="2026-12-23", market="BTC", target_close_date="2026-12-23",
        on_time=True, decision_diff_verified=True, batch_id=v3_batch, rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash(),
    )
    rep_gap = shadow.build_daily_report(
        enabled_markets=["A_SHARE", "BTC"],
        disabled_markets=["US_STOCK"],
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        as_of_utc="2026-12-24T05:00:00Z",
    )
    assert rep_gap["legacy_unattributed_windows_count"] == 1
    assert rep_gap["markets"]["US_STOCK"]["status"] == "NOT_APPLICABLE"
    assert rep_gap["markets"]["BTC"]["expected_windows"] == 3
    assert rep_gap["markets"]["BTC"]["still_missing"] == 1
    assert rep_gap["markets"]["BTC"]["final_coverage_rate_pct"] == pytest.approx(66.67, abs=0.05)
    assert rep_gap["integrity"]["unexplained_missing"] >= 1
    assert rep_gap["shadow_acceptance_met"] is False

    # 3. Bare drill note without linked evidence MUST NOT verify!
    d_bare = shadow.record_drill("PLANNED_RESTART", passed=True, notes="just text", batch_id=v3_batch)
    assert d_bare["evidence_verified"] is False
    rep_bare = shadow.build_daily_report(
        enabled_markets=["BTC"], disabled_markets=["US_STOCK"], batch_id=v3_batch,
        rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash(), as_of_utc="2026-12-24T05:00:00Z",
    )
    assert rep_bare["observation_progress"]["planned_restart_drill_passed"] is False

    # 4. Calendar out-of-bounds -> CALENDAR_UNKNOWN and denominator_known=False (rates MUST be None!)
    rep_oob = shadow.build_daily_report(
        enabled_markets=["A_SHARE"], disabled_markets=["US_STOCK"], batch_id=v3_batch,
        rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash(),
        observation_start_date="2035-01-01", as_of_utc="2035-01-05T12:00:00Z",
    )
    assert rep_oob["markets"]["A_SHARE"]["denominator_known"] is False
    assert rep_oob["markets"]["A_SHARE"]["on_time_rate_pct"] is None
    assert rep_oob["markets"]["A_SHARE"]["final_coverage_rate_pct"] is None
    assert rep_oob["integrity"]["calendar_unknown_windows"] >= 1

    # 5. Repeated sync 3x never inflates days & missing quote records explicit reason & UNVERIFIED diff blocks acceptance
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    claim = ledger.claim_scan_job(
        market="BTC", target_close_date="2026-12-22", scheduled_at="2026-12-23T00:05:00Z",
        rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash(),
        trigger_type="RECOVERY", lease_owner="w:1", now_iso="2026-12-23T01:00:00Z",
        recovery_only=True, universe_known=True, universe_symbols=["BTC/USDT"],
    )
    assert claim is not None
    ledger.commit_scan_attempt(
        job_id=claim["job_id"], attempt_id=claim["attempt_id"], lease_token=claim["lease_token"],
        now_iso="2026-12-23T01:00:10Z", status="COMPLETED", end_reason="OK_RECOVERY",
        universe_known=True, universe_symbols=["BTC/USDT"], is_complete_coverage=True,
        symbol_results=[{"market": "BTC", "symbol": "BTC/USDT", "status": "SIGNAL_EXPIRED", "bar_count": 200, "last_bar_date": "2026-12-22", "detail": "", "signal": {"direction": "LONG", "entry_price": 90000.0}}],
        summary={"status_counts": {"SIGNAL_EXPIRED": 1}},
    )
    for _ in range(3):
        shadow.sync_from_ledger_readonly(tmp_path / "ledger.db", environment=cfg.system.environment, active_rule_version=cfg.framework.rule_version, active_config_hash=cfg.config_hash())
    rep_after_sync = shadow.build_daily_report(
        enabled_markets=["BTC"], disabled_markets=["US_STOCK"], batch_id=v3_batch,
        rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash(), as_of_utc="2026-12-24T05:00:00Z",
    )
    assert rep_after_sync["markets"]["BTC"]["expected_windows"] == 3
    assert rep_after_sync["markets"]["BTC"]["delayed_recovered"] == 1
    assert rep_after_sync["shadow_intents_recorded"] == 1
    assert rep_after_sync["intents"][0]["missing_reason"] == "NO_EXECUTABLE_QUOTE_AT_SYNC"
    assert rep_after_sync["integrity"]["decision_diff_status"] == "UNVERIFIED"

    # 6. Export CSV/JSON artifacts
    arts = shadow.export_artifacts(
        tmp_path / "exports", enabled_markets=["BTC"], disabled_markets=["US_STOCK"], batch_id=v3_batch,
        rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash(), as_of_utc="2026-12-24T05:00:00Z",
    )
    assert Path(arts["shadow_windows_csv"]).exists()
    assert Path(arts["intent_diff_csv"]).exists()
    assert Path(arts["drills_json"]).exists()

    # 7. 30 non-contiguous dates (1 gap in middle) MUST NOT pass acceptance!
    sh_noncontig = ShadowObservationStore(tmp_path / "noncontig.db")
    dates = pd.date_range("2026-10-01", periods=31, freq="D")
    for idx, dt in enumerate(dates):
        if idx == 15:
            continue  # Skip day 16 -> 30 non-contiguous days!
        d_s = dt.strftime("%Y-%m-%d")
        sh_noncontig.record_window(observed_date=d_s, market="BTC", target_close_date=d_s, on_time=True, decision_diff_verified=True)
    sh_noncontig.record_drill("PLANNED_RESTART", passed=True, fault_started_at="2026-10-10T00:00:00Z", detected_at="2026-10-10T00:01:00Z", recovered_at="2026-10-10T00:02:00Z", backfill_job_id="j1", orders_emitted=0)
    sh_noncontig.record_drill("ISOLATED_DISCONNECT", passed=True, fault_started_at="2026-10-20T00:00:00Z", detected_at="2026-10-20T00:01:00Z", recovered_at="2026-10-20T00:02:00Z", backfill_job_id="j2", orders_emitted=0)
    rep_nc = sh_noncontig.build_daily_report(enabled_markets=["BTC"], disabled_markets=["A_SHARE", "US_STOCK"], as_of_utc="2026-11-01T00:30:00Z")
    assert rep_nc["markets"]["BTC"]["still_missing"] == 1
    assert rep_nc["shadow_acceptance_met"] is False
    # Advancing clock to 2026-11-05 MUST also expose the 4 continuous tail missed windows (1 middle + 4 tail = 5)!
    rep_nc_tail = sh_noncontig.build_daily_report(enabled_markets=["BTC"], disabled_markets=["A_SHARE", "US_STOCK"], as_of_utc="2026-11-05T00:00:00Z")
    assert rep_nc_tail["markets"]["BTC"]["still_missing"] == 5
