"""Comprehensive regression suite for P0-1, P0-2, P0-3, and P1 acceptance criteria.

Covers:
- P0-1 (T38/T44): G1-anchored independent FORMAL_SHADOW batch, actual close-time boundary,
  pre-G1 backfill/old gap isolation (Nov 1 + missing Nov 2 + Nov 3..Dec 2 reproduction),
  same-config re-initiation & restart, 30-day evidence expiry forbidding auto-renewal.
- P0-2 (T30/T34/T35): Raw cross-section + filter decisions + universe diff manifest,
  in-place invalid CN suffix repair (`000858.SH -> 000858.SZ`) preserving frozen universe,
  forbidding same-version silent pool swap from counting as completion,
  and read-only attempt-to-attempt forensic diff marking unverifiable removals honestly.
- P0-3 & P1 (T31-T33/T39/T44): Isolated planned restart & disconnect drills with real recovery jobs
  and 0 emitted orders, isolated 3-entry execution safety audit, and honest legacy issues consolidation.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3

import pandas as pd
import pytest

from quant_system.core.config import load_config
from quant_system.core.models import Market
from quant_system.data.a_share_universe import (
    AShareUniverseManager,
    audit_scan_attempt_universe_diff,
    repair_invalid_cn_symbols_in_place,
)
from quant_system.data.store import DataWarehouse
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.shadow_runner import ShadowObservationStore, make_batch_id
from quant_system.live.watchdog import ExternalWatchdog
from quant_system.ops.evidence_loader import load_readiness_evidence
from quant_system.ops.execution_safety_audit import (
    build_legacy_issues_audit_report,
    run_isolated_three_entry_safety_audit,
)
from quant_system.ops.readiness_report import build_readiness_report_from_disk


def _write_valid_g1_evidence(
    evidence_dir: Path,
    *,
    cfg,
    verified_at_utc: str,
    batch_id: str,
    expires_at_utc: str | None = None,
) -> tuple[Path, str]:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    en_markets = sorted(m.value for m, mc in cfg.markets.items() if mc.enabled)
    mkts_block = {}
    for m in en_markets:
        mkts_block[m] = {
            "verified": True,
            "observed_source": "LIVE_SCANNER_COMMITTED",
            "attempt_id": f"att_test_{m.lower()}",
            "input_sha256": hashlib.sha256(f"{m}:{verified_at_utc}".encode()).hexdigest(),
            "expected_rows": 10 if m == "A_SHARE" else 1,
            "observed_rows": 10 if m == "A_SHARE" else 1,
            "compared_rows": 10 if m == "A_SHARE" else 1,
            "missing_rows": 0,
            "unexplained_mismatches": 0,
        }
    payload = {
        "verified": True,
        "verified_at_utc": verified_at_utc,
        "environment": cfg.system.environment,
        "rule_version": cfg.framework.rule_version,
        "config_hash": cfg.config_hash(),
        "batch_id": batch_id,
        "observed_source": "LIVE_SCANNER_COMMITTED",
        "markets": mkts_block,
    }
    if expires_at_utc is not None:
        payload["expires_at_utc"] = expires_at_utc
    p = evidence_dir / "decision_parity.json"
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p, hashlib.sha256(p.read_bytes()).hexdigest()


def test_formal_batch_excludes_pre_g1_windows_and_old_gaps_repro(tmp_path: Path) -> None:
    """Reproduce exact review scenario: Nov 1 + missing Nov 2 + Nov 3..Dec 2 verified BTC daily.
    Old pre-G1 gap on Nov 2 MUST NOT block the formal batch anchored on Nov 3;
    a gap INSIDE the formal batch MUST still block contiguous_window_met!"""
    shadow = ShadowObservationStore(tmp_path / "shadow_ledger.db")
    diag_batch = make_batch_id("paper", "v3.0-shadow", "hash_test_01")

    # Pre-G1 diagnostic window on Nov 1 (Nov 2 is missing!)
    shadow.record_window(
        observed_date="2026-11-01",
        market="BTC",
        target_close_date="2026-11-01",
        on_time=True,
        decision_diff_verified=True,
        batch_id=diag_batch,
        environment="paper",
        rule_version="v3.0-shadow",
        config_hash="hash_test_01",
        event_time_utc="2026-11-02T00:10:00Z",
    )

    # Anchor independent formal batch at 2026-11-03T12:00:00Z (after Nov 2 close 2026-11-03T00:00:00Z!)
    fb = shadow.start_formal_batch(
        environment="paper",
        rule_version="v3.0-shadow",
        config_hash="hash_test_01",
        enabled_markets=["BTC"],
        g1_approved_at_utc="2026-11-03T12:00:00Z",
        g1_evidence_sha256="a" * 64,
        g1_evidence_verified_at_utc="2026-11-03T11:30:00Z",
        deployment_commit="abc1234",
    )
    formal_id = fb["batch_id"]
    assert formal_id.startswith("formal:paper:v3.0-shadow:hash_test_01:")

    # Record 30 contiguous verified BTC windows from Nov 3 through Dec 2
    for d in pd.date_range("2026-11-03", "2026-12-02", freq="D"):
        ds = d.strftime("%Y-%m-%d")
        ev_ts = (d + pd.Timedelta(days=1, minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        shadow.record_window(
            observed_date=ds,
            market="BTC",
            target_close_date=ds,
            on_time=True,
            decision_diff_verified=True,
            batch_id=formal_id,
            environment="paper",
            rule_version="v3.0-shadow",
            config_hash="hash_test_01",
            event_time_utc=ev_ts,
        )

    rep = ShadowObservationStore.inspect_readonly(
        tmp_path / "shadow_ledger.db",
        enabled_markets=["BTC"],
        disabled_markets=["A_SHARE", "US_STOCK"],
        environment="paper",
        rule_version="v3.0-shadow",
        config_hash="hash_test_01",
        as_of_utc="2026-12-03T01:00:00Z",
    )
    assert rep["batch_id"] == formal_id
    assert rep["batch_kind"] == "FORMAL_SHADOW"
    assert rep["pre_g1_diagnostic_windows_count"] == 1
    assert rep["integrity"]["unexplained_missing"] == 0
    assert rep["observation_progress"]["btc_daily_windows"] == 30
    assert rep["observation_progress"]["contiguous_window_met"] is True

    # Now delete ONE window INSIDE the formal batch (Nov 15) -> MUST immediately block!
    with sqlite3.connect(tmp_path / "shadow_ledger.db") as conn:
        conn.execute(
            "DELETE FROM shadow_windows WHERE batch_id = ? AND target_close_date = '2026-11-15'",
            (formal_id,),
        )
    rep_gap = ShadowObservationStore.inspect_readonly(
        tmp_path / "shadow_ledger.db",
        enabled_markets=["BTC"],
        disabled_markets=["A_SHARE", "US_STOCK"],
        environment="paper",
        rule_version="v3.0-shadow",
        config_hash="hash_test_01",
        as_of_utc="2026-12-03T01:00:00Z",
    )
    assert rep_gap["integrity"]["unexplained_missing"] == 1
    assert rep_gap["observation_progress"]["contiguous_window_met"] is False
    assert rep_gap["shadow_acceptance_met"] is False


def test_formal_batch_pre_g1_backfill_cross_day_and_reinitiation(tmp_path: Path) -> None:
    """Verify G1 approval at 2026-12-23T10:54:00Z isolates pre-G1 manual backfills & supports same-config re-initiation."""
    cfg = load_config()
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    shadow = ShadowObservationStore(tmp_path / "shadow_ledger.db")
    ch = cfg.config_hash()
    rv = cfg.framework.rule_version

    # Insert pre-G1 A_SHARE 2026-12-23 (closed 07:00Z) & BTC 2026-12-22 (closed 00:00Z)
    for m, d, ts in [
        ("A_SHARE", "2026-12-23", "2026-12-23T10:34:00Z"),
        ("BTC", "2026-12-22", "2026-12-23T10:30:04Z"),
    ]:
        cl = ledger.claim_scan_job(
            market=m, target_close_date=d, scheduled_at=ts, rule_version=rv, config_hash=ch,
            trigger_type="MANUAL", lease_owner="t", now_iso=ts, universe_known=True, universe_symbols=["SYM1"],
        )
        assert cl is not None
        ledger.commit_scan_attempt(
            job_id=cl["job_id"], attempt_id=cl["attempt_id"], lease_token=cl["lease_token"],
            now_iso=ts, status="COMPLETED", end_reason="OK", universe_known=True, universe_symbols=["SYM1"],
            symbol_results=[{"symbol": "SYM1", "status": "NO_SIGNAL", "bar_count": 100, "last_bar_date": d, "detail": ""}],
            is_complete_coverage=True, summary={"status_counts": {"NO_SIGNAL": 1}},
        )

    fb1 = shadow.start_formal_batch(
        environment="paper",
        rule_version=rv,
        config_hash=ch,
        enabled_markets=["A_SHARE", "BTC"],
        g1_approved_at_utc="2026-12-23T10:54:00Z",
        g1_evidence_sha256="b" * 64,
        g1_evidence_verified_at_utc="2026-12-23T10:46:21Z",
    )

    # Also simulate a post-G1 manual backfill of pre-G1 A_SHARE 2026-12-22 -> MUST stay in diagnostic batch!
    cl_old = ledger.claim_scan_job(
        market="A_SHARE", target_close_date="2026-12-22", scheduled_at="2026-12-23T11:20:00Z",
        rule_version=rv, config_hash=ch, trigger_type="RECOVERY", lease_owner="t",
        now_iso="2026-12-23T11:20:00Z", recovery_only=True, universe_known=True, universe_symbols=["SYM1"],
    )
    assert cl_old is not None
    ledger.commit_scan_attempt(
        job_id=cl_old["job_id"], attempt_id=cl_old["attempt_id"], lease_token=cl_old["lease_token"],
        now_iso="2026-12-23T11:21:00Z", status="COMPLETED", end_reason="OK_RECOVERY",
        universe_known=True, universe_symbols=["SYM1"],
        symbol_results=[{"symbol": "SYM1", "status": "NO_SIGNAL", "bar_count": 100, "last_bar_date": "2026-12-22", "detail": ""}],
        is_complete_coverage=True, summary={"status_counts": {"NO_SIGNAL": 1}},
    )

    shadow.sync_from_ledger_readonly(tmp_path / "ledger.db", environment="paper", active_rule_version=rv, active_config_hash=ch)

    # At 2026-12-23T11:30:00Z: zero post-G1 windows are due yet!
    rep_now = ShadowObservationStore.inspect_readonly(
        tmp_path / "shadow_ledger.db",
        enabled_markets=["A_SHARE", "BTC"],
        disabled_markets=["US_STOCK"],
        environment="paper",
        rule_version=rv,
        config_hash=ch,
        as_of_utc="2026-12-23T11:30:00Z",
    )
    assert rep_now["batch_id"] == fb1["batch_id"]
    assert rep_now["observation_progress"]["a_share_trading_days"] == 0
    assert rep_now["observation_progress"]["btc_daily_windows"] == 0
    assert rep_now["pre_g1_diagnostic_windows_count"] == 3
    assert rep_now["integrity"]["unexplained_missing"] == 0

    # Advance across midnight UTC to 2026-12-24T01:00:00Z -> BTC 2026-12-23 (close 2026-12-24T00:00:00Z) is now DUE & MISSING!
    rep_next = ShadowObservationStore.inspect_readonly(
        tmp_path / "shadow_ledger.db",
        enabled_markets=["A_SHARE", "BTC"],
        disabled_markets=["US_STOCK"],
        environment="paper",
        rule_version=rv,
        config_hash=ch,
        as_of_utc="2026-12-24T01:00:00Z",
    )
    assert rep_next["markets"]["BTC"]["expected_windows"] == 1
    assert rep_next["markets"]["BTC"]["still_missing"] == 1
    assert rep_next["markets"]["A_SHARE"]["expected_windows"] == 0  # closes at 07:00Z

    # Same-config re-initiation on 2026-12-24T02:00:00Z creates a second distinct formal batch & preserves old batch
    fb2 = shadow.start_formal_batch(
        environment="paper",
        rule_version=rv,
        config_hash=ch,
        enabled_markets=["A_SHARE", "BTC"],
        g1_approved_at_utc="2026-12-24T02:00:00Z",
        g1_evidence_sha256="c" * 64,
        g1_evidence_verified_at_utc="2026-12-24T01:55:00Z",
    )
    assert fb2["batch_id"] != fb1["batch_id"]
    # Simulated restart: fresh readonly lookup resolves fb2 cleanly and old BTC 12-23 gap does not block fb2
    rep_reinit = ShadowObservationStore.inspect_readonly(
        tmp_path / "shadow_ledger.db",
        enabled_markets=["A_SHARE", "BTC"],
        disabled_markets=["US_STOCK"],
        environment="paper",
        rule_version=rv,
        config_hash=ch,
        as_of_utc="2026-12-24T03:00:00Z",
    )
    assert rep_reinit["batch_id"] == fb2["batch_id"]
    assert rep_reinit["integrity"]["unexplained_missing"] == 0


def test_g1_evidence_30_day_expiry_and_no_auto_renewal(tmp_path: Path) -> None:
    """Evidence expires after 30 days, warns <= 5 days prior, NEVER auto-renews, and forbids renewal after expiry."""
    cfg = load_config()
    cfg.system.data_dir = str(tmp_path)
    cfg.system.reports_dir = str(tmp_path / "reports")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    ledger.save_okx_auto_config({"enabled": False})
    shadow = ShadowObservationStore(tmp_path / "shadow_ledger.db")
    ev_dir = tmp_path / "reports" / "evidence"
    ev_path, ev_sha = _write_valid_g1_evidence(
        ev_dir, cfg=cfg, verified_at_utc="2026-12-23T10:00:00Z", batch_id="formal:test"
    )
    fb = shadow.start_formal_batch(
        environment="paper",
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        enabled_markets=["A_SHARE", "BTC"],
        g1_approved_at_utc="2026-12-23T10:30:00Z",
        g1_evidence_sha256=ev_sha,
        g1_evidence_verified_at_utc="2026-12-23T10:00:00Z",
    )

    # Day 27: still PASSED, but expiring_soon=True and watchdog flags warning
    ev_27 = load_readiness_evidence(
        cfg, data_dir=tmp_path, reports_dir=tmp_path / "reports", evidence_dir=ev_dir,
        as_of_utc="2027-01-19T10:00:00Z",
    )
    assert ev_27["decision_reproducible"] is True
    assert ev_27["decision_evidence_expiry"]["expiring_soon"] is True
    assert ev_27["decision_evidence_expiry"]["auto_renewal_forbidden"] is True

    wd = ExternalWatchdog(ledger)
    wd_27 = wd.inspect(now_dt=pd.Timestamp("2027-01-19T10:00:00Z").to_pydatetime(), enforce_block_on_stale_protection=False)
    assert wd_27["evidence_expiry_warning"] is True
    assert wd_27["evidence_expiry"]["auto_renewal_forbidden"] is True

    # Day 31: EXPIRED -> G1 MUST NOT PASS and renewal AFTER expiry MUST raise!
    rep_31 = build_readiness_report_from_disk(
        cfg, data_dir=tmp_path, reports_dir=tmp_path / "reports", evidence_dir=ev_dir,
        as_of_utc="2027-01-23T12:00:00Z",
    )
    g1_31 = next(g for g in rep_31["gates"] if g["gate"] == "ENTER_SHADOW")
    assert g1_31["status"] == "INSUFFICIENT_EVIDENCE"
    assert "过期" in g1_31["failure_reason"]

    with pytest.raises(ValueError, match="过期"):
        shadow.renew_formal_batch_evidence(
            batch_id=fb["batch_id"],
            new_evidence_sha256="d" * 64,
            new_evidence_verified_at_utc="2027-01-23T11:00:00Z",
            as_of_utc="2027-01-23T12:00:00Z",
        )

    # Renewal BEFORE expiry (Day 28) with a newer window succeeds cleanly
    ren = shadow.renew_formal_batch_evidence(
        batch_id=fb["batch_id"],
        new_evidence_sha256="e" * 64,
        new_evidence_verified_at_utc="2027-01-20T09:00:00Z",
        as_of_utc="2027-01-20T10:00:00Z",
    )
    assert ren["g1_evidence_sha256"] == "e" * 64
    assert ev_path.exists()


def test_in_place_cn_repair_and_pool_swap_blocks_completion(tmp_path: Path) -> None:
    """P0-2: Same-version retry repairs 000858.SH in-place WITHOUT reloading full pool,
    and any unexpected same-version pool swap forces DEGRADED (forbids counting swap as completion)."""
    repaired, diff = repair_invalid_cn_symbols_in_place(["000858.SH", "000858.SZ", "600519.SH", "000300.SH"])
    assert repaired == ["000858.SZ", "600519.SH", "000300.SH"]
    assert diff["changed"] is True
    assert diff["unexpected_change_count"] == 0
    assert diff["repaired_mappings"][0]["from"] == "000858.SH"
    assert diff["repaired_mappings"][0]["to"] == "000858.SZ"
    assert diff["repaired_mappings"][0]["deduplicated"] is True

    cfg = load_config()
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    rv, ch = cfg.framework.rule_version, cfg.config_hash()

    # Attempt 1 freezes 4 symbols including wrong suffix 000858.SH + stale 000049.SZ
    orig_syms = ["000858.SH", "000858.SZ", "000049.SZ", "600519.SH"]
    cl1 = ledger.claim_scan_job(
        market="A_SHARE", target_close_date="2026-12-23", scheduled_at="2026-12-23T08:00:00Z",
        rule_version=rv, config_hash=ch, trigger_type="SCHEDULED", lease_owner="w1",
        now_iso="2026-12-23T08:00:00Z", universe_known=True, universe_symbols=orig_syms,
    )
    assert cl1 is not None
    ledger.commit_scan_attempt(
        job_id=cl1["job_id"], attempt_id=cl1["attempt_id"], lease_token=cl1["lease_token"],
        now_iso="2026-12-23T08:01:00Z", status="DEGRADED", end_reason="DATA_GAPS:2",
        universe_known=True, universe_symbols=orig_syms,
        symbol_results=[
            {"symbol": "000858.SH", "status": "DOWNLOAD_TIMEOUT", "bar_count": 0, "last_bar_date": None, "detail": "missing"},
            {"symbol": "000858.SZ", "status": "NO_SIGNAL", "bar_count": 100, "last_bar_date": "2026-12-23", "detail": ""},
            {"symbol": "000049.SZ", "status": "STALE_DATA", "bar_count": 100, "last_bar_date": "2026-12-22", "detail": "stale"},
            {"symbol": "600519.SH", "status": "NO_SIGNAL", "bar_count": 100, "last_bar_date": "2026-12-23", "detail": ""},
        ],
        is_complete_coverage=False, summary={"fault_count": 2},
    )

    # Attempt 2 (same-version retry): claim repairs ONLY 000858.SH in-place, preserving 000049.SZ!
    cl2 = ledger.claim_scan_job(
        market="A_SHARE", target_close_date="2026-12-23", scheduled_at="2026-12-23T08:10:00Z",
        rule_version=rv, config_hash=ch, trigger_type="RECOVERY", lease_owner="w2",
        now_iso="2026-12-23T08:10:00Z", recovery_only=True,
    )
    assert cl2 is not None
    assert cl2["frozen_symbols"] == ["000858.SZ", "000049.SZ", "600519.SH"]
    assert cl2["universe_repair_diff"]["removed_symbols"] == ["000858.SH"]

    # If caller tries to silently drop stale 000049.SZ and add 000012.SZ -> MUST BE BLOCKED!
    swapped_syms = ["000858.SZ", "600519.SH", "000012.SZ"]
    job_after = ledger.commit_scan_attempt(
        job_id=cl2["job_id"], attempt_id=cl2["attempt_id"], lease_token=cl2["lease_token"],
        now_iso="2026-12-23T08:11:00Z", status="COMPLETED", end_reason="OK",
        universe_known=True, universe_symbols=swapped_syms,
        symbol_results=[
            {"symbol": s, "status": "NO_SIGNAL", "bar_count": 100, "last_bar_date": "2026-12-23", "detail": ""}
            for s in swapped_syms
        ],
        is_complete_coverage=True, summary={"fault_count": 0},
    )
    assert job_after["status"] == "DEGRADED"
    assert bool(job_after["is_complete_coverage"]) is False
    assert "UNEXPECTED_UNIVERSE_SWAP" in str(job_after["end_reason"])

    # Run forensic audit between Attempt 1 and Attempt 2 -> marks 000858.SH repaired & 000049.SZ unverifiable
    audit = audit_scan_attempt_universe_diff(
        ledger_db_path=tmp_path / "ledger.db",
        attempt_a_id=cl1["attempt_id"],
        attempt_b_id=cl2["attempt_id"],
        data_dir=tmp_path,
        output_dir=tmp_path / "audit_out",
    )
    assert audit["counts"]["common"] == 2
    assert audit["counts"]["removed"] == 2
    assert audit["counts"]["added"] == 1
    assert audit["pool_swap_blocks_completion"] is True
    assert audit["reason_counts"]["REMOVED:INVALID_CN_EXCHANGE_SUFFIX_REMOVED"] == 1
    assert audit["reason_counts"]["REMOVED:UNVERIFIABLE_MISSING_RAW_SNAPSHOT"] == 1
    assert (tmp_path / "audit_out" / "universe_diff.csv").exists()
    assert (tmp_path / "audit_out" / "inputs_manifest.json").exists()


def test_a_share_universe_refresh_persists_raw_snapshot_and_suspended_filter(tmp_path: Path) -> None:
    """P0-2: refresh_and_sync persists raw cross-section, per-symbol filter decisions (incl. suspended), and diff manifest."""
    cfg = load_config()
    cfg.system.data_dir = str(tmp_path)
    wh = DataWarehouse(tmp_path)
    mgr = AShareUniverseManager(cfg, wh)

    def _snap_day1():
        return pd.DataFrame(
            [
                {"symbol": "600519.SH", "code": "600519", "name": "贵州茅台", "exchange": "SH", "open": 1500.0, "high": 1520.0, "low": 1490.0, "close": 1510.0, "prev_close": 1500.0, "volume": 100000.0, "amount": 1.5e8, "mktcap_yi": 18000.0, "float_mktcap_yi": 18000.0, "trade_date": "2026-12-23"},
                {"symbol": "000001.SZ", "code": "000001", "name": "平安银行", "exchange": "SZ", "open": 0.0, "high": 0.0, "low": 0.0, "close": 0.0, "prev_close": 10.0, "volume": 0.0, "amount": 0.0, "mktcap_yi": 2000.0, "float_mktcap_yi": 2000.0, "trade_date": "2026-12-23"},
                {"symbol": "600001.SH", "code": "600001", "name": "*ST测试", "exchange": "SH", "open": 5.0, "high": 5.1, "low": 4.9, "close": 5.0, "prev_close": 5.0, "volume": 100000.0, "amount": 1e8, "mktcap_yi": 100.0, "float_mktcap_yi": 100.0, "trade_date": "2026-12-23"},
                {"symbol": "830001.BJ", "code": "830001", "name": "北交测试", "exchange": "BJ", "open": 10.0, "high": 10.2, "low": 9.8, "close": 10.0, "prev_close": 10.0, "volume": 100000.0, "amount": 1e8, "mktcap_yi": 100.0, "float_mktcap_yi": 100.0, "trade_date": "2026-12-23"},
            ]
        )

    def _kline(sym: str, bars: int = 360) -> pd.DataFrame:
        idx = pd.date_range("2026-06-01", periods=150, freq="B")
        return pd.DataFrame({"open": 10.0, "high": 10.5, "low": 9.5, "close": 10.2, "volume": 1e6, "turnover": 1e7}, index=idx)

    res = mgr.refresh_and_sync(snapshot_fetcher=_snap_day1, kline_fetcher=_kline, max_workers=1)
    assert res["status"] == "COMPLETED"
    snap_dir = Path(res["latest_snapshot_dir"]) if "latest_snapshot_dir" in res else (tmp_path / "a_share" / "universe_snapshots" / res["trade_date"])
    assert (snap_dir / "raw_snapshot.parquet").exists()
    assert (snap_dir / "filter_decisions.parquet").exists()
    assert (snap_dir / "universe_manifest.json").exists()
    ddf = pd.read_parquet(snap_dir / "filter_decisions.parquet")
    st_map = dict(zip(ddf["symbol"], ddf["filter_status"]))
    assert st_map["600519.SH"] == "ELIGIBLE"
    assert st_map["000001.SZ"] == "EXCLUDED_SUSPENDED"
    assert st_map["600001.SH"] == "EXCLUDED_ST_DELIST"
    assert st_map["830001.BJ"] == "EXCLUDED_BSE"


def test_isolated_drills_three_entry_safety_and_legacy_audit(tmp_path: Path) -> None:
    """P0-3 & P1: Isolated planned restart / disconnect drills + 3-entry execution safety + honest legacy audit."""
    cfg = load_config()
    shadow = ShadowObservationStore(tmp_path / "shadow_ledger.db")
    fb = shadow.start_formal_batch(
        environment="paper",
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        enabled_markets=["A_SHARE", "BTC"],
        g1_approved_at_utc="2026-12-23T10:54:00Z",
        g1_evidence_sha256="f" * 64,
        g1_evidence_verified_at_utc="2026-12-23T10:46:21Z",
    )
    d1 = shadow.record_drill(
        "PLANNED_RESTART",
        passed=True,
        batch_id=fb["batch_id"],
        fault_started_at="2026-12-24T00:05:00Z",
        detected_at="2026-12-24T00:06:00Z",
        recovered_at="2026-12-24T00:08:00Z",
        backfill_job_id="scan_BTC_2026-12-23_drill1",
        orders_emitted=0,
        notes="Isolated restart drill",
    )
    d2 = shadow.record_drill(
        "ISOLATED_DISCONNECT",
        passed=True,
        batch_id=fb["batch_id"],
        fault_started_at="2026-12-24T07:05:00Z",
        detected_at="2026-12-24T07:07:00Z",
        recovered_at="2026-12-24T07:12:00Z",
        backfill_job_id="scan_A_SHARE_2026-12-24_drill2",
        orders_emitted=0,
        notes="Isolated disconnect drill",
    )
    assert d1["evidence_verified"] is True
    assert d2["evidence_verified"] is True

    # P1 isolated 3-entry execution safety audit
    es = run_isolated_three_entry_safety_audit(output_dir=tmp_path / "p1_es", deployment_commit="test123")
    assert es["duplicate_order_tests_passed"] is True
    assert es["protection_recheck_tests_passed"] is True
    assert es["all_cases_passed"] is True
    assert (tmp_path / "p1_es" / "execution_safety.json").exists()
    assert (tmp_path / "p1_es" / "risk_matrix.csv").exists()

    # P1 legacy issues audit preserves uncorroborated liquidation notice as PENDING_VERIFICATION
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    leg = build_legacy_issues_audit_report(ledger_db_path=ledger.db_path, output_dir=tmp_path / "p1_leg")
    assert leg["blocks_g2_release"] is True
    liq_item = next(i for i in leg["items"] if i["id"] == "LEGACY-BTC-LIQUIDATION-NOTICE")
    assert liq_item["status"] == "PENDING_VERIFICATION"
