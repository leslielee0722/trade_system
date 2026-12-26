"""Pre-Release Independent Account Protection Gate & Full Rollback Verification (F34 · T32, T40, T43).

Guarantees:
1. Independent verification priority BEFORE any scan-gap exemption is evaluated:
   - Container & heartbeat `deployment_commit` + `config_identity` (`config_hash`, `strategy_params_hash`,
     `app_ops_hash`, `enabled_markets`) + `SAFE_MODE_VERSION_MISMATCH` absence
   - Fresh `quant-worker` heartbeat (`process_running == True`), zero `DRAIN_ACTIVE` startup race,
     zero failed critical jobs, zero lease timeouts, and `orders_delta == 0 / intents_delta == 0`
   - Account protection effectiveness (`axes.protection_effective == True` / `FRESH_MATCHED`) whenever
     OKX is configured or a reconcile state exists — NEVER bypassable by pre-existing scan gaps!
2. Pre-existing scan gap exemptions strictly match exact `(market, target_close_date, end_reason)` triplets
   (`MARKET:YYYY-MM-DD:END_REASON`), rejecting any new market, new date, or changed `end_reason`.
3. Rollback verification enforces commit/config restoration, cleared release drain, fresh heartbeat,
   completed first protection round on rolled-back Worker, SQLite `PRAGMA integrity_check == ok`,
   and `orders_delta == 0 / intents_delta == 0`.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import Any

from quant_system.core.config import load_config
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.worker import WORKER_HEARTBEAT_KEY, read_worker_heartbeat


def _is_exact_gap_triplet(item: str) -> bool:
    parts = [p.strip() for p in str(item or "").split(":", 2)]
    return len(parts) == 3 and all(bool(p) for p in parts)


def extract_preexisting_scan_gap_triplets(snapshot_db_path: str | Path) -> list[str]:
    """Read exact `MARKET:TARGET_CLOSE_DATE:END_REASON` triplets from pre-release snapshot (`mode=ro`)."""
    snap = Path(snapshot_db_path)
    if not snap.exists():
        return []
    triplets: set[str] = set()
    with closing(sqlite3.connect(f"file:{snap.resolve()}?mode=ro", uri=True, timeout=5.0)) as db:
        tbls = {str(r[0]) for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "scan_jobs" in tbls:
            rows = db.execute(
                """
                SELECT market, target_close_date, status, is_complete_coverage, end_reason
                FROM (
                    SELECT market, target_close_date, status, is_complete_coverage, end_reason,
                           ROW_NUMBER() OVER (
                               PARTITION BY market ORDER BY target_close_date DESC, updated_at DESC
                           ) AS rn
                    FROM scan_jobs
                )
                WHERE rn = 1
                """
            ).fetchall()
            for mkt, dt, st, comp, end_r in rows:
                st_up = str(st or "").upper()
                if st_up != "COMPLETED" or not int(comp or 0):
                    reason = str(end_r or st_up or "INCOMPLETE").strip()
                    if mkt and dt and reason:
                        triplets.add(f"{mkt}:{dt}:{reason}")
    return sorted(triplets)


def read_order_and_intent_counts_readonly(ledger_db_path: str | Path) -> tuple[int, int]:
    """Read `(oms_orders_count, strategy_intents_count)` strictly in `mode=ro` without creating DB files."""
    db_p = Path(ledger_db_path)
    if not db_p.exists():
        return 0, 0
    with closing(sqlite3.connect(f"file:{db_p.resolve()}?mode=ro", uri=True, timeout=5.0)) as db:
        tbls = {str(r[0]) for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        o_cnt = int(db.execute("SELECT COUNT(*) FROM oms_orders").fetchone()[0]) if "oms_orders" in tbls else 0
        i_cnt = (
            int(db.execute("SELECT COUNT(*) FROM strategy_intents").fetchone()[0])
            if "strategy_intents" in tbls
            else 0
        )
    return o_cnt, i_cnt


def verify_sqlite_integrity_readonly(db_path: str | Path) -> bool:
    p = Path(db_path)
    if not p.exists():
        return False
    with closing(sqlite3.connect(f"file:{p.resolve()}?mode=ro", uri=True, timeout=5.0)) as db:
        return db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]


def _commit_matches(actual: str | None, expected: str | None) -> bool:
    exp = str(expected or "").strip()
    act = str(actual or "").strip()
    if not exp or exp == "local":
        return True
    if not act or act == "local":
        return False
    return act.startswith(exp) or exp.startswith(act)


def _identity_matches(actual: dict[str, Any] | None, expected: dict[str, Any]) -> bool:
    if actual is None:
        return True
    for k in ("rule_version", "config_hash", "strategy_params_hash", "app_ops_hash"):
        if k in expected and str(actual.get(k) or "") != str(expected.get(k) or ""):
            return False
    if "enabled_markets" in expected:
        if sorted(actual.get("enabled_markets") or []) != sorted(expected.get("enabled_markets") or []):
            return False
    return True


def _protection_required(hb: dict[str, Any], *, okx_configured: bool) -> bool:
    if okx_configured:
        return True
    mon_state = str(((hb.get("ops_summary") or {}).get("monitor") or {}).get("state") or "").upper()
    if mon_state not in {"", "WAITING", "DISABLED"}:
        return True
    prot_reason = str(((hb.get("axes") or {}).get("protection_reason") or "")).upper()
    if prot_reason not in {"", "NEVER_RECONCILED"}:
        return True
    return False


def evaluate_release_worker_gate(
    hb: dict[str, Any],
    *,
    expected_commit: str,
    expected_config_identity: dict[str, Any],
    actual_web_config_identity: dict[str, Any] | None = None,
    actual_worker_config_identity: dict[str, Any] | None = None,
    preexisting_gap_triplets: list[str] | set[str] | None = None,
    okx_configured: bool = False,
    manual_live_configured: bool = False,
    safe_mode: dict[str, Any] | None = None,
    pre_counts: tuple[int, int] | None = None,
    post_counts: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Evaluate post-switch dual-service & Worker release health with strict independent protection priority.

    Exit codes for shell integration:
    - `0`: Release verified (`allowed=True`)
    - `2`: Startup or first job cycle on `expected_commit` still in progress (`PENDING_STARTUP`)
    - `1`: Deterministic gate rejection (`allowed=False`, triggers rollback)
    """
    axes = hb.get("axes") or {}
    if not hb.get("present") or not axes.get("process_running"):
        return {
            "allowed": False,
            "exit_code": 2,
            "status": "PENDING_STARTUP",
            "block_code": "WORKER_HEARTBEAT_NOT_READY",
            "detail": str(hb.get("health_reason") or "Worker heartbeat not yet RUNNING/fresh"),
        }

    # 1. Independent Version & Config Identity Gate (checked BEFORE waiting/exempting scan gaps)
    if not _commit_matches(hb.get("deployment_commit"), expected_commit):
        return {
            "allowed": False,
            "exit_code": 2,
            "status": "PENDING_COMMIT_HANDOFF",
            "block_code": "HEARTBEAT_COMMIT_NOT_YET_SWITCHED",
            "detail": f"worker={hb.get('deployment_commit')} != expected={expected_commit}",
        }

    if not _identity_matches(actual_web_config_identity, expected_config_identity) or not _identity_matches(
        actual_worker_config_identity, expected_config_identity
    ):
        return {
            "allowed": False,
            "exit_code": 1,
            "status": "REJECTED",
            "block_code": "VERSION_OR_CONFIG_MISMATCH",
            "detail": "Container config_identity mismatch across built image / web / worker",
        }

    hb_ident = {
        "rule_version": hb.get("rule_version"),
        "config_hash": hb.get("config_hash"),
        "strategy_params_hash": hb.get("strategy_params_hash", expected_config_identity.get("strategy_params_hash")),
        "app_ops_hash": hb.get("app_ops_hash", expected_config_identity.get("app_ops_hash")),
        "enabled_markets": hb.get("enabled_markets"),
    }
    if not _identity_matches(hb_ident, expected_config_identity):
        return {
            "allowed": False,
            "exit_code": 1,
            "status": "REJECTED",
            "block_code": "VERSION_OR_CONFIG_MISMATCH",
            "detail": f"Worker heartbeat config_identity mismatch: {hb_ident} != {expected_config_identity}",
        }

    sm = safe_mode or {}
    if sm.get("safe_mode") and "VERSION_MISMATCH" in str(sm.get("reason_code") or sm.get("reason") or "").upper():
        return {
            "allowed": False,
            "exit_code": 1,
            "status": "REJECTED",
            "block_code": "VERSION_OR_CONFIG_MISMATCH",
            "detail": f"SAFE_MODE_VERSION_MISMATCH active: {sm}",
        }

    # 2. Wait for initial `startup_recovery` and `protect` job runs on `expected_commit`
    lj = hb.get("latest_jobs") or {}
    sr = lj.get("startup_recovery")
    pr = lj.get("protect")
    if (
        not sr
        or not _commit_matches(sr.get("deployment_commit"), expected_commit)
        or not pr
        or not _commit_matches(pr.get("deployment_commit"), expected_commit)
    ):
        return {
            "allowed": False,
            "exit_code": 2,
            "status": "PENDING_INITIAL_JOBS",
            "block_code": "INITIAL_JOBS_NOT_YET_RECORDED",
            "detail": "Waiting for startup_recovery and protect runs on target commit",
        }

    # 3. Drain-race, critical job failures, lease contention timeout & zero-order delta check
    sr_rec_st = str((sr.get("detail") or {}).get("recovery_status") or "")
    if sr_rec_st == "DRAIN_ACTIVE":
        return {
            "allowed": False,
            "exit_code": 1,
            "status": "REJECTED",
            "block_code": "DRAIN_ACTIVE_STARTUP_RACE",
            "detail": "startup_recovery hit DRAIN_ACTIVE during release switch",
        }

    if hb.get("failed_critical_jobs") or hb.get("timed_out_lease_jobs"):
        return {
            "allowed": False,
            "exit_code": 1,
            "status": "REJECTED",
            "block_code": "CRITICAL_WORKER_JOB_FAILURE",
            "detail": str(hb.get("health_reason") or "Critical worker job failed or timed out"),
        }

    if hb.get("scan_coverage_verified") is False:
        return {
            "allowed": False,
            "exit_code": 1,
            "status": "REJECTED",
            "block_code": "SCAN_COVERAGE_UNVERIFIED",
            "detail": str(hb.get("health_reason") or "Scan coverage query failed"),
        }

    orders_delta = 0
    intents_delta = 0
    if pre_counts is not None and post_counts is not None:
        orders_delta = int(post_counts[0]) - int(pre_counts[0])
        intents_delta = int(post_counts[1]) - int(pre_counts[1])
        if orders_delta != 0 or intents_delta != 0:
            return {
                "allowed": False,
                "exit_code": 1,
                "status": "REJECTED",
                "block_code": "UNEXPECTED_RELEASE_ORDER_DELTA",
                "orders_delta": orders_delta,
                "intents_delta": intents_delta,
                "detail": f"Release emitted non-zero orders_delta={orders_delta} or intents_delta={intents_delta}",
            }

    # 4. Independent Account Protection Gate (NEVER offset or exempted by pre-existing scan gaps!)
    prot_req = _protection_required(hb, okx_configured=okx_configured)
    prot_eff = bool(axes.get("protection_effective"))
    prot_reason = str(axes.get("protection_reason") or "UNKNOWN")
    if str(pr.get("status") or "").upper() != "COMPLETED" or "protect" in (hb.get("degraded_critical_jobs") or []):
        return {
            "allowed": False,
            "exit_code": 1,
            "status": "REJECTED",
            "block_code": f"PROTECTION_JOB_NOT_HEALTHY:{pr.get('status')}",
            "protection_required": prot_req,
            "protection_effective": prot_eff,
            "protection_reason": prot_reason,
            "detail": f"protect job status={pr.get('status')}, reason={hb.get('health_reason')}",
        }
    if prot_req and (not prot_eff or prot_reason != "FRESH_MATCHED"):
        return {
            "allowed": False,
            "exit_code": 1,
            "status": "REJECTED",
            "block_code": f"PROTECTION_GATE_FAILED:{prot_reason}",
            "protection_required": True,
            "protection_effective": prot_eff,
            "protection_reason": prot_reason,
            "detail": f"Account protection ineffective during release: {prot_reason} ({hb.get('health_reason')})",
        }

    live_required = manual_live_configured or hb.get("manual_live_configured") is True
    live_status = (hb.get("live_watch") or {}).get("status") or (
        "WAITING" if live_required else "NOT_CONFIGURED"
    )
    if live_status != ("MATCHED" if live_required else "NOT_CONFIGURED"):
        waiting = live_status == "WAITING"
        return {
            "allowed": False,
            "exit_code": 2 if waiting else 1,
            "status": "PENDING_LIVE_MONITOR" if waiting else "REJECTED",
            "block_code": "MANUAL_LIVE_MONITOR_NOT_READY",
            "detail": "Manual OKX supervision missing, stale or not reconciled",
        }

    # 5. Scan Coverage & Exact-Triplet Pre-Existing Gap Exemption Gate
    ws_mon = hb.get("ws_monitor") or {}
    summary_base = {
        "manual_live_monitor": live_status,
        "healthy": bool(hb.get("healthy")),
        "health_grade": hb.get("health_grade"),
        "health_reason": hb.get("health_reason"),
        "axes": axes,
        "protection_required": prot_req,
        "protection_effective": prot_eff,
        "protection_reason": prot_reason,
        "startup_recovery_status": sr.get("status"),
        "startup_recovery_detail": sr.get("detail"),
        "ws_authenticated": bool(ws_mon.get("authenticated")),
        "ws_all_channels_ready": bool(ws_mon.get("all_channels_ready", False)),
        "orders_delta": orders_delta,
        "intents_delta": intents_delta,
    }

    if hb.get("healthy"):
        return {
            "allowed": True,
            "exit_code": 0,
            "status": "ALLOWED_HEALTHY",
            "block_code": "",
            "exempted_gaps": [],
            **summary_base,
        }

    deg_jobs = set(hb.get("degraded_critical_jobs") or [])
    if not deg_jobs.issubset({"startup_recovery", "live_scan"}):
        return {
            "allowed": False,
            "exit_code": 1,
            "status": "REJECTED",
            "block_code": "NON_SCAN_CRITICAL_DEGRADATION",
            "detail": f"Non-exemptable degraded jobs {sorted(deg_jobs)}: {hb.get('health_reason')}",
            **summary_base,
        }

    # Ensure ZERO non-scan failure tokens exist in `health_reason`
    reason_tokens = [tok.strip() for tok in str(hb.get("health_reason") or "").split(";") if tok.strip()]
    for tok in reason_tokens:
        if tok.startswith("JOB_DEGRADED:"):
            jobs_in_tok = {j.strip() for j in tok.split(":", 1)[1].split(",") if j.strip()}
            if not jobs_in_tok.issubset({"startup_recovery", "live_scan"}):
                return {
                    "allowed": False,
                    "exit_code": 1,
                    "status": "REJECTED",
                    "block_code": "NON_EXEMPTABLE_HEALTH_REASON",
                    "detail": f"Disallowed degraded job token: {tok}",
                    **summary_base,
                }
        elif tok.startswith("SCAN_COVERAGE_GAPS:"):
            continue
        else:
            return {
                "allowed": False,
                "exit_code": 1,
                "status": "REJECTED",
                "block_code": "NON_EXEMPTABLE_HEALTH_REASON",
                "detail": f"Disallowed non-gap health reason token: {tok}",
                **summary_base,
            }

    allowed_triplets = {str(g).strip() for g in (preexisting_gap_triplets or []) if _is_exact_gap_triplet(str(g))}
    current_triplets = {str(g).strip() for g in (hb.get("scan_gap_markets") or []) if str(g).strip()}
    if not current_triplets:
        return {
            "allowed": False,
            "exit_code": 1,
            "status": "REJECTED",
            "block_code": "DEGRADED_WITHOUT_EXACT_SCAN_GAP",
            "detail": f"Worker degraded without explicit scan gap triplet: {hb.get('health_reason')}",
            **summary_base,
        }

    unexempted = sorted(current_triplets - allowed_triplets)
    if unexempted:
        return {
            "allowed": False,
            "exit_code": 1,
            "status": "REJECTED",
            "block_code": "UNEXEMPTED_SCAN_COVERAGE_GAPS",
            "unexempted_gaps": unexempted,
            "allowed_preexisting_gaps": sorted(allowed_triplets),
            "detail": f"New or changed-reason scan gaps not in pre-release snapshot: {unexempted}",
            **summary_base,
        }

    return {
        "allowed": True,
        "exit_code": 0,
        "status": "DIAGNOSTIC_RELEASE_WITH_EXACT_PREEXISTING_GAP",
        "block_code": "",
        "exempted_gaps": sorted(current_triplets),
        **summary_base,
    }


def verify_rollback_state(
    *,
    ledger_db_path: str | Path,
    hb: dict[str, Any],
    expected_rollback_commit: str,
    expected_rollback_identity: dict[str, Any],
    actual_web_config_identity: dict[str, Any] | None = None,
    actual_worker_config_identity: dict[str, Any] | None = None,
    drain_active: bool = False,
    okx_configured: bool = False,
    pre_counts: tuple[int, int] | None = None,
    shadow_db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Verify full post-rollback safety: commit, config, drain cleared, first protect round, SQLite integrity & 0 order delta."""
    ledger_ok = verify_sqlite_integrity_readonly(ledger_db_path)
    shadow_p = Path(shadow_db_path) if shadow_db_path else (Path(ledger_db_path).parent / "shadow_ledger.db")
    shadow_ok = True if not shadow_p.exists() else verify_sqlite_integrity_readonly(shadow_p)
    if not ledger_ok or not shadow_ok:
        return {
            "verified": False,
            "exit_code": 1,
            "block_code": "SQLITE_INTEGRITY_FAILED",
            "ledger_integrity_ok": ledger_ok,
            "shadow_integrity_ok": shadow_ok,
        }

    if drain_active:
        return {
            "verified": False,
            "exit_code": 1,
            "block_code": "ROLLBACK_DRAIN_STILL_ACTIVE",
            "ledger_integrity_ok": True,
        }

    post_counts = read_order_and_intent_counts_readonly(ledger_db_path)
    orders_delta = (post_counts[0] - pre_counts[0]) if pre_counts is not None else 0
    intents_delta = (post_counts[1] - pre_counts[1]) if pre_counts is not None else 0
    if orders_delta != 0 or intents_delta != 0:
        return {
            "verified": False,
            "exit_code": 1,
            "block_code": "ROLLBACK_NONZERO_ORDER_DELTA",
            "orders_delta": orders_delta,
            "intents_delta": intents_delta,
        }

    if not _identity_matches(actual_web_config_identity, expected_rollback_identity) or not _identity_matches(
        actual_worker_config_identity, expected_rollback_identity
    ):
        return {
            "verified": False,
            "exit_code": 1,
            "block_code": "ROLLBACK_CONFIG_IDENTITY_MISMATCH",
        }

    axes = hb.get("axes") or {}
    if not hb.get("present") or not axes.get("process_running"):
        return {
            "verified": False,
            "exit_code": 2,
            "block_code": "WAITING_FOR_ROLLED_BACK_WORKER_HEARTBEAT",
        }

    if not _commit_matches(hb.get("deployment_commit"), expected_rollback_commit):
        return {
            "verified": False,
            "exit_code": 2,
            "block_code": "WAITING_FOR_ROLLED_BACK_COMMIT_HEARTBEAT",
        }

    pr = (hb.get("latest_jobs") or {}).get("protect")
    if not pr or not _commit_matches(pr.get("deployment_commit"), expected_rollback_commit):
        return {
            "verified": False,
            "exit_code": 2,
            "block_code": "WAITING_FOR_FIRST_ROLLBACK_PROTECT_ROUND",
        }

    prot_req = _protection_required(hb, okx_configured=okx_configured)
    prot_eff = bool(axes.get("protection_effective"))
    prot_reason = str(axes.get("protection_reason") or "UNKNOWN")
    if str(pr.get("status") or "").upper() != "COMPLETED":
        return {
            "verified": False,
            "exit_code": 1,
            "block_code": f"ROLLBACK_PROTECT_JOB_FAILED:{pr.get('status')}",
        }
    if prot_req and (not prot_eff or prot_reason != "FRESH_MATCHED"):
        return {
            "verified": False,
            "exit_code": 1,
            "block_code": f"ROLLBACK_PROTECTION_INEFFECTIVE:{prot_reason}",
        }

    return {
        "verified": True,
        "exit_code": 0,
        "block_code": "",
        "rolled_back_commit": hb.get("deployment_commit"),
        "config_hash": hb.get("config_hash"),
        "ledger_integrity_ok": ledger_ok,
        "shadow_integrity_ok": shadow_ok,
        "drain_cleared": not drain_active,
        "first_protect_status": pr.get("status"),
        "protection_required": prot_req,
        "protection_effective": prot_eff,
        "protection_reason": prot_reason,
        "orders_delta": orders_delta,
        "intents_delta": intents_delta,
    }


def _seed_release_test_ledger(
    td: Path,
    *,
    commit: str,
    now: datetime,
    reconcile_status: str,
    reconcile_age_sec: int,
    gap_reason: str = "UNIVERSE_REFRESH_PENDING",
    other_markets_completed: bool = True,
) -> tuple[PortfolioLedger, Any, list[str]]:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(td)
    ld = PortfolioLedger(td / "ledger.db", cfg)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    rec_iso = (now - timedelta(seconds=reconcile_age_sec)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ld.save_reconcile_report({"status": reconcile_status, "checked_at": rec_iso, "discrepancies": []})

    if other_markets_completed:
        for m_ok, sym_ok in (("BTC", "BTC/USDT"), ("COMMODITY", "XAU"), ("US_STOCK", "NVDA")):
            cl_ok = ld.claim_scan_job(
                market=m_ok,
                target_close_date="2026-12-23",
                scheduled_at=now_iso,
                rule_version=cfg.framework.rule_version,
                config_hash=cfg.config_hash(),
                trigger_type="SCHEDULED",
                lease_owner="w_prev",
                now_iso=now_iso,
                lease_ttl_seconds=60,
                recovery_only=False,
                max_retries=3,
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
                universe_refresh_ready=True,
                summary={},
                symbol_results=[{"symbol": sym_ok, "status": "NO_SIGNAL", "bar_count": 120, "last_bar_date": "2026-12-23"}],
            )

    cl = ld.claim_scan_job(
        market="A_SHARE",
        target_close_date="2026-12-23",
        scheduled_at=now_iso,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        trigger_type="STARTUP",
        lease_owner="w1",
        now_iso=now_iso,
        lease_ttl_seconds=60,
        recovery_only=True,
        max_retries=3,
        universe_known=False,
        universe_symbols=None,
    )
    ld.commit_scan_attempt(
        job_id=cl["job_id"],
        attempt_id=cl["attempt_id"],
        lease_token=cl["lease_token"],
        now_iso=now_iso,
        status="DEGRADED",
        is_complete_coverage=False,
        end_reason=gap_reason,
        universe_known=False,
        universe_symbols=None,
        universe_refresh_ready=False,
        summary={},
        symbol_results=[],
    )
    pre_triplets = ["A_SHARE:2026-12-23:UNIVERSE_REFRESH_PENDING"]

    ld.record_worker_job_run(
        run_id="wjr_sr_1",
        job_name="startup_recovery",
        trigger_source="STARTUP",
        started_at_utc=now_iso,
        finished_at_utc=now_iso,
        status="DEGRADED",
        deployment_commit=commit,
        config_hash=cfg.config_hash(),
        detail={"recovery_status": "INCOMPLETE_RECOVERY"},
    )
    ld.record_worker_job_run(
        run_id="wjr_pr_1",
        job_name="protect",
        trigger_source="INTERVAL_2M",
        started_at_utc=now_iso,
        finished_at_utc=now_iso,
        status="COMPLETED",
        deployment_commit=commit,
        config_hash=cfg.config_hash(),
        detail={"monitor": {"state": reconcile_status}},
    )
    hb_payload = {
        "status": "RUNNING",
        "hostname": "rehearsal-host",
        "pid": 4321,
        "deployment_commit": commit,
        "rule_version": cfg.framework.rule_version,
        "config_hash": cfg.config_hash(),
        "strategy_params_hash": cfg.strategy_params_hash(),
        "app_ops_hash": cfg.app_ops_hash(),
        "enabled_markets": cfg.enabled_markets_list(),
        "heartbeat_at_utc": now_iso,
        "ws_monitor": {"authenticated": True, "all_channels_ready": True},
        "ops_summary": {"monitor": {"state": reconcile_status}},
    }
    with ld._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES (?, ?, ?)",
            (WORKER_HEARTBEAT_KEY, json.dumps(hb_payload), now_iso),
        )
    return ld, cfg, pre_triplets


def run_release_guard_matrix_rehearsal(out_path: str | Path | None = None) -> dict[str, Any]:
    """Execute F34 5-overlay release gate matrix + 2 rollback recovery rehearsals."""
    now = datetime(2026, 12, 24, 5, 10, 0, tzinfo=timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    target_commit = "c2new9999999"
    prev_commit = "290da3ba4f62"
    cases: list[dict[str, Any]] = []

    # 1) Exact pre-existing gap + fresh MATCHED protection -> ALLOWED (diagnostic release)
    with tempfile.TemporaryDirectory() as td:
        ld, cfg, pre_gaps = _seed_release_test_ledger(
            Path(td), commit=target_commit, now=now, reconcile_status="MATCHED", reconcile_age_sec=25
        )
        hb = read_worker_heartbeat(
            ld,
            expected_config_hash=cfg.config_hash(),
            expected_commit=target_commit,
            expected_markets=cfg.enabled_markets_list(),
            now_utc=now,
        )
        ident = cfg.config_identity(target_commit)
        res = evaluate_release_worker_gate(
            hb,
            expected_commit=target_commit,
            expected_config_identity=ident,
            actual_web_config_identity=ident,
            actual_worker_config_identity=ident,
            preexisting_gap_triplets=pre_gaps,
            okx_configured=True,
            pre_counts=(0, 0),
            post_counts=(0, 0),
        )
        cases.append(
            {
                "case_id": "M1_OLD_GAP_PLUS_FRESH_MATCHED_PROTECTION",
                "overlay": "A_SHARE:2026-12-23:UNIVERSE_REFRESH_PENDING + 25s FRESH_MATCHED protection",
                "expected_allowed": True,
                "actual_allowed": res["allowed"],
                "status": res["status"],
                "block_code": res["block_code"],
                "passed": res["allowed"] is True and res["status"] == "DIAGNOSTIC_RELEASE_WITH_EXACT_PREEXISTING_GAP",
            }
        )

    # 2) Exact pre-existing gap + STALE 600s reconcile (F34 counterexample!) -> REJECTED
    with tempfile.TemporaryDirectory() as td:
        ld, cfg, pre_gaps = _seed_release_test_ledger(
            Path(td), commit=target_commit, now=now, reconcile_status="MATCHED", reconcile_age_sec=600
        )
        hb = read_worker_heartbeat(
            ld,
            expected_config_hash=cfg.config_hash(),
            expected_commit=target_commit,
            expected_markets=cfg.enabled_markets_list(),
            now_utc=now,
        )
        ident = cfg.config_identity(target_commit)
        res = evaluate_release_worker_gate(
            hb,
            expected_commit=target_commit,
            expected_config_identity=ident,
            actual_web_config_identity=ident,
            actual_worker_config_identity=ident,
            preexisting_gap_triplets=pre_gaps,
            okx_configured=True,
        )
        cases.append(
            {
                "case_id": "M2_OLD_GAP_PLUS_STALE_600S_RECONCILE",
                "overlay": "A_SHARE:2026-12-23:UNIVERSE_REFRESH_PENDING + 600s STALE_RECONCILE",
                "expected_allowed": False,
                "actual_allowed": res["allowed"],
                "status": res["status"],
                "block_code": res["block_code"],
                "passed": res["allowed"] is False and res["block_code"].startswith("PROTECTION_GATE_FAILED:STALE_RECONCILE"),
            }
        )

    # 3) Exact pre-existing gap + MISMATCH reconcile -> REJECTED
    with tempfile.TemporaryDirectory() as td:
        ld, cfg, pre_gaps = _seed_release_test_ledger(
            Path(td), commit=target_commit, now=now, reconcile_status="MISMATCH", reconcile_age_sec=15
        )
        hb = read_worker_heartbeat(
            ld,
            expected_config_hash=cfg.config_hash(),
            expected_commit=target_commit,
            expected_markets=cfg.enabled_markets_list(),
            now_utc=now,
        )
        ident = cfg.config_identity(target_commit)
        res = evaluate_release_worker_gate(
            hb,
            expected_commit=target_commit,
            expected_config_identity=ident,
            actual_web_config_identity=ident,
            actual_worker_config_identity=ident,
            preexisting_gap_triplets=pre_gaps,
            okx_configured=True,
        )
        cases.append(
            {
                "case_id": "M3_OLD_GAP_PLUS_RECONCILE_MISMATCH",
                "overlay": "A_SHARE:2026-12-23:UNIVERSE_REFRESH_PENDING + reconcile MISMATCH",
                "expected_allowed": False,
                "actual_allowed": res["allowed"],
                "status": res["status"],
                "block_code": res["block_code"],
                "passed": res["allowed"] is False and res["block_code"] == "PROTECTION_GATE_FAILED:MISMATCH",
            }
        )

    # 4) Exact pre-existing gap + fresh protection + version/config drift -> REJECTED
    with tempfile.TemporaryDirectory() as td:
        ld, cfg, pre_gaps = _seed_release_test_ledger(
            Path(td), commit=target_commit, now=now, reconcile_status="MATCHED", reconcile_age_sec=20
        )
        hb = read_worker_heartbeat(
            ld,
            expected_config_hash=cfg.config_hash(),
            expected_commit=target_commit,
            expected_markets=cfg.enabled_markets_list(),
            now_utc=now,
        )
        ident = cfg.config_identity(target_commit)
        drifted_worker_ident = {**ident, "config_hash": "deadbeef0000"}
        res = evaluate_release_worker_gate(
            hb,
            expected_commit=target_commit,
            expected_config_identity=ident,
            actual_web_config_identity=ident,
            actual_worker_config_identity=drifted_worker_ident,
            preexisting_gap_triplets=pre_gaps,
            okx_configured=True,
        )
        cases.append(
            {
                "case_id": "M4_OLD_GAP_PLUS_CONFIG_VERSION_DRIFT",
                "overlay": "A_SHARE:2026-12-23:UNIVERSE_REFRESH_PENDING + drifted worker config_hash",
                "expected_allowed": False,
                "actual_allowed": res["allowed"],
                "status": res["status"],
                "block_code": res["block_code"],
                "passed": res["allowed"] is False and res["block_code"] == "VERSION_OR_CONFIG_MISMATCH",
            }
        )

    # 5) Same market & date (`A_SHARE:2026-12-23`) but CHANGED failure reason (`DATA_GAPS:12`) -> REJECTED
    with tempfile.TemporaryDirectory() as td:
        ld, cfg, pre_gaps = _seed_release_test_ledger(
            Path(td),
            commit=target_commit,
            now=now,
            reconcile_status="MATCHED",
            reconcile_age_sec=20,
            gap_reason="DATA_GAPS:12",
        )
        hb = read_worker_heartbeat(
            ld,
            expected_config_hash=cfg.config_hash(),
            expected_commit=target_commit,
            expected_markets=cfg.enabled_markets_list(),
            now_utc=now,
        )
        ident = cfg.config_identity(target_commit)
        res = evaluate_release_worker_gate(
            hb,
            expected_commit=target_commit,
            expected_config_identity=ident,
            actual_web_config_identity=ident,
            actual_worker_config_identity=ident,
            preexisting_gap_triplets=pre_gaps,
            okx_configured=True,
        )
        cases.append(
            {
                "case_id": "M5_SAME_MARKET_DATE_CHANGED_GAP_REASON",
                "overlay": "A_SHARE:2026-12-23:DATA_GAPS:12 vs allowed A_SHARE:2026-12-23:UNIVERSE_REFRESH_PENDING",
                "expected_allowed": False,
                "actual_allowed": res["allowed"],
                "status": res["status"],
                "block_code": res["block_code"],
                "passed": res["allowed"] is False and res["block_code"] == "UNEXEMPTED_SCAN_COVERAGE_GAPS",
            }
        )

    rollback_rehearsals: list[dict[str, Any]] = []

    # Rollback Rehearsal R1: Post-stop drain-clear failure -> restore old worker, clear drain via fallback, verify
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        ld, cfg, _ = _seed_release_test_ledger(
            td_p, commit=prev_commit, now=now, reconcile_status="MATCHED", reconcile_age_sec=30
        )
        pre_counts = read_order_and_intent_counts_readonly(td_p / "ledger.db")
        # Step 1: Drain started & old worker stopped, then candidate drain-clear command fails leaving drain active
        ld.set_scan_drain(True, f"RELEASE_{target_commit}", now_iso=now_iso)
        with ld._connect() as conn:
            old_hb = json.loads(
                conn.execute("SELECT value_json FROM app_kv WHERE key = ?", (WORKER_HEARTBEAT_KEY,)).fetchone()[0]
            )
            old_hb["status"] = "STOPPED"
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES (?, ?, ?)",
                (WORKER_HEARTBEAT_KEY, json.dumps(old_hb), now_iso),
            )
        hb_mid = read_worker_heartbeat(
            ld, expected_config_hash=cfg.config_hash(), expected_commit=prev_commit, now_utc=now
        )
        fail_mid = verify_rollback_state(
            ledger_db_path=td_p / "ledger.db",
            hb=hb_mid,
            expected_rollback_commit=prev_commit,
            expected_rollback_identity=cfg.config_identity(prev_commit),
            drain_active=bool(ld.get_scan_drain().get("active")),
            okx_configured=True,
            pre_counts=pre_counts,
        )
        # Step 2: Rollback handler clears drain, restarts old worker on `prev_commit`, runs first `protect` round
        ld.set_scan_drain(False, "ROLLBACK_DRAIN_CLEARED", now_iso=now_iso)
        rb_ts = (now + timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ld.save_reconcile_report({"status": "MATCHED", "checked_at": rb_ts, "discrepancies": []})
        ld.record_worker_job_run(
            run_id="wjr_pr_rb1",
            job_name="protect",
            trigger_source="INTERVAL_2M",
            started_at_utc=rb_ts,
            finished_at_utc=rb_ts,
            status="COMPLETED",
            deployment_commit=prev_commit,
            config_hash=cfg.config_hash(),
            detail={"monitor": {"state": "MATCHED"}},
        )
        old_hb["status"] = "RUNNING"
        old_hb["deployment_commit"] = prev_commit
        old_hb["heartbeat_at_utc"] = rb_ts
        with ld._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES (?, ?, ?)",
                (WORKER_HEARTBEAT_KEY, json.dumps(old_hb), rb_ts),
            )
        hb_restored = read_worker_heartbeat(
            ld,
            expected_config_hash=cfg.config_hash(),
            expected_commit=prev_commit,
            expected_markets=cfg.enabled_markets_list(),
            now_utc=now + timedelta(seconds=10),
        )
        prev_ident = cfg.config_identity(prev_commit)
        ver_r1 = verify_rollback_state(
            ledger_db_path=td_p / "ledger.db",
            hb=hb_restored,
            expected_rollback_commit=prev_commit,
            expected_rollback_identity=prev_ident,
            actual_web_config_identity=prev_ident,
            actual_worker_config_identity=prev_ident,
            drain_active=bool(ld.get_scan_drain().get("active")),
            okx_configured=True,
            pre_counts=pre_counts,
        )
        rollback_rehearsals.append(
            {
                "rehearsal_id": "R1_POST_STOP_DRAIN_CLEAR_FAILURE_ROLLBACK",
                "mid_failure_blocked_code": fail_mid["block_code"],
                "rollback_verification": ver_r1,
                "passed": (
                    fail_mid["verified"] is False
                    and ver_r1["verified"] is True
                    and ver_r1["orders_delta"] == 0
                    and ver_r1["intents_delta"] == 0
                ),
            }
        )

    # Rollback Rehearsal R2: Container switch / candidate verification failure -> revert to `prev_commit` & verify
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        ld, cfg, pre_gaps = _seed_release_test_ledger(
            td_p, commit=target_commit, now=now, reconcile_status="STALE", reconcile_age_sec=900
        )
        pre_counts = read_order_and_intent_counts_readonly(td_p / "ledger.db")
        hb_bad = read_worker_heartbeat(
            ld,
            expected_config_hash=cfg.config_hash(),
            expected_commit=target_commit,
            expected_markets=cfg.enabled_markets_list(),
            now_utc=now,
        )
        cand_gate = evaluate_release_worker_gate(
            hb_bad,
            expected_commit=target_commit,
            expected_config_identity=cfg.config_identity(target_commit),
            preexisting_gap_triplets=pre_gaps,
            okx_configured=True,
        )
        # Candidate rejected -> revert image & repo to `prev_commit`, run fresh reconcile & protect on `prev_commit`
        rb_ts = (now + timedelta(seconds=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
        ld.save_reconcile_report({"status": "MATCHED", "checked_at": rb_ts, "discrepancies": []})
        ld.record_worker_job_run(
            run_id="wjr_pr_rb2",
            job_name="protect",
            trigger_source="INTERVAL_2M",
            started_at_utc=rb_ts,
            finished_at_utc=rb_ts,
            status="COMPLETED",
            deployment_commit=prev_commit,
            config_hash=cfg.config_hash(),
            detail={"monitor": {"state": "MATCHED"}},
        )
        with ld._connect() as conn:
            cur_hb = json.loads(
                conn.execute("SELECT value_json FROM app_kv WHERE key = ?", (WORKER_HEARTBEAT_KEY,)).fetchone()[0]
            )
            cur_hb["deployment_commit"] = prev_commit
            cur_hb["heartbeat_at_utc"] = rb_ts
            cur_hb["ops_summary"] = {"monitor": {"state": "MATCHED"}}
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES (?, ?, ?)",
                (WORKER_HEARTBEAT_KEY, json.dumps(cur_hb), rb_ts),
            )
        hb_rb2 = read_worker_heartbeat(
            ld,
            expected_config_hash=cfg.config_hash(),
            expected_commit=prev_commit,
            expected_markets=cfg.enabled_markets_list(),
            now_utc=now + timedelta(seconds=15),
        )
        prev_ident = cfg.config_identity(prev_commit)
        ver_r2 = verify_rollback_state(
            ledger_db_path=td_p / "ledger.db",
            hb=hb_rb2,
            expected_rollback_commit=prev_commit,
            expected_rollback_identity=prev_ident,
            actual_web_config_identity=prev_ident,
            actual_worker_config_identity=prev_ident,
            drain_active=bool(ld.get_scan_drain().get("active")),
            okx_configured=True,
            pre_counts=pre_counts,
        )
        rollback_rehearsals.append(
            {
                "rehearsal_id": "R2_CONTAINER_SWITCH_AND_GATE_FAILURE_ROLLBACK",
                "candidate_rejected_code": cand_gate["block_code"],
                "rollback_verification": ver_r2,
                "passed": (
                    cand_gate["allowed"] is False
                    and ver_r2["verified"] is True
                    and ver_r2["rolled_back_commit"] == prev_commit
                    and ver_r2["orders_delta"] == 0
                    and ver_r2["intents_delta"] == 0
                ),
            }
        )

    payload = {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "f34_independent_protection_priority": True,
        "exact_triplet_scan_gap_exemption": True,
        "overlay_matrix": cases,
        "rollback_rehearsals": rollback_rehearsals,
        "all_passed": all(c["passed"] for c in cases) and all(r["passed"] for r in rollback_rehearsals),
    }
    if out_path is not None:
        op = Path(out_path)
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload
