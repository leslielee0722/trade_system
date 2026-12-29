"""Dedicated Background Worker Process (`quant-worker`) for Dual-Container Process Isolation.

Isolates time-critical operational jobs from the `quant-system` Web API & Research container:
- Every 2m: `run_protection_watch_job` exchange protection, reconcile & independent emergency reduction guard
- Authenticated OKX v5 Private + Business WebSocket monitor (instant reconcile on fill / algo stop trigger)
- Scheduled market scans + `15:18` A-share post-close dynamic universe refresh & completion backfill
- Daily `00:15 UTC`: OKX historical funding-rate Parquet archival (defeats 93-day retention cliff)
- Daily `00:20 UTC`: Spot `USD/CNY` & `USDT/CNY` FX snapshot refresh
- Daily `00:35 UTC`: Encrypted full-state backup bundle (`ledger.db` + `shadow_ledger.db` + `okx_funding/`)
- Twice-daily trader battle reports (`08:10` CST 1Dutc close & `15:25` CST A-share post-close)
- Every 25s: Persists `worker_heartbeat` into `ledger.db` (`app_kv`) for Docker healthcheck & UI monitoring.
- Persists every job execution in `worker_job_runs` with `orders_delta`, `intents_delta`, scoped recovery
  closure, and calendar-driven overdue scan obligation verification (F32 / F36 / F37).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import signal
import socket
import threading
import time
from typing import Any
import uuid

from apscheduler.schedulers.background import BackgroundScheduler
import pandas as pd

from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market, Timeframe, is_okx_swap_market
from quant_system.data.funding_archiver import archive_funding_rates, get_funding_archive_status
from quant_system.data.fx_service import get_fx_snapshot_status, refresh_fx_rates_snapshot
from quant_system.data.store import DataWarehouse
from quant_system.execution.okx_adapter import EnvSecretStore, OKXExecutionAdapter
from quant_system.execution.paper_mode import enable_paper_markets
from quant_system.execution.credit_auto import CreditAuto
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.okx_ws_monitor import OKXPrivateWSMonitor
from quant_system.execution.oms import PositionReconciler
from quant_system.execution.live_supervision import watch_live_account
from quant_system.execution.live_account import live_credentials, monitor_status
from quant_system.live.daily_digest import DailyDigestReporter
from quant_system.live.ledger import CRITICAL_WORKER_JOBS, PortfolioLedger
from quant_system.live.market_clock import expected_sessions, session_close_utc, try_latest_bar
from quant_system.live.operations import Operations
from quant_system.live.playbook import build_action_playbook
from quant_system.live.scan_jobs import ScanDrainActiveError, ScanJobCoordinator, ScanLeaseBusyError
from quant_system.live.scanner import LiveSignalScanner
from quant_system.live.watchdog import AlertLifecycleManager
from quant_system.ops.offsite_backup import create_encrypted_state_bundle

logger = logging.getLogger(__name__)
WORKER_HEARTBEAT_KEY = "worker_heartbeat"
SCAN_FAMILY_JOBS = ("startup_recovery", "live_scan", "a_share_post_close_sync")


def _parse_utc(ts_str: str | None) -> datetime | None:
    if not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(str(ts_str).strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def first_scan_after_restart(ledger, interval_minutes: int, now: datetime) -> datetime:
    """A restart must not postpone an already-due scan by another entire interval.

    Leave three minutes for boot-time protection and the deployment handoff. Coalesce all
    overdue intervals into one scan of the current windows. Never replay historical trades.
    """
    interval = timedelta(minutes=max(5, interval_minutes))
    last_run = ledger.list_worker_job_runs("live_scan", limit=1)
    last_start = _parse_utc(last_run[0]["started_at_utc"]) if last_run else None
    if last_start is None or last_start > now:
        return now + interval
    return max(now + timedelta(minutes=3), last_start + interval)


def _external_alert_delivery_axis(ledger: PortfolioLedger) -> tuple[str, str]:
    wh_cfg = ledger.get_webhook_config()
    if not wh_cfg.get("enabled"):
        return "DISABLED", "app_kv.webhooks (enabled=false)"
    try:
        with ledger._connect() as conn:
            row = conn.execute(
                "SELECT alert_id, created_at FROM alerts WHERE delivery_verified = 1 ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        if row is not None:
            return "VERIFIED", f"alerts.delivery_verified=1 (latest={row['alert_id']}@{row['created_at']})"
        return "UNVERIFIED_EXTERNAL", "app_kv.webhooks (enabled=true, alerts.delivery_verified=0)"
    except Exception:
        return "UNVERIFIED_EXTERNAL", "app_kv.webhooks (enabled=true, receipt_query_error)"


def _protection_effective_axis(
    ledger: PortfolioLedger,
    *,
    max_age_seconds: float = 300.0,
    now_utc: datetime | None = None,
) -> tuple[bool, str, str]:
    now = now_utc or datetime.now(timezone.utc)
    rec = ledger.get_last_reconcile_report()
    if not rec:
        return False, "NEVER_RECONCILED", "app_kv.last_reconcile (missing)"
    st = str(rec.get("status") or "UNKNOWN")
    chk_s = str(rec.get("checked_at") or "").strip()
    if st != "MATCHED":
        return False, st, f"app_kv.last_reconcile (status={st}, checked_at={chk_s or 'none'})"
    chk_dt = _parse_utc(chk_s)
    if chk_dt is None:
        return False, "INVALID_TIMESTAMP", "app_kv.last_reconcile (invalid_timestamp)"
    age = (now - chk_dt).total_seconds()
    if 0 <= age <= max_age_seconds:
        return True, "FRESH_MATCHED", f"app_kv.last_reconcile (status=MATCHED, age={age:.1f}s <= {max_age_seconds:.0f}s)"
    return (
        False,
        f"STALE_RECONCILE ({age:.0f}s)",
        f"app_kv.last_reconcile (status=MATCHED, age={age:.1f}s > {max_age_seconds:.0f}s)",
    )


def _market_exec_tf(cfg: AppConfig, market: Market) -> Timeframe:
    raw = cfg.framework.execution_timeframes.get(market.value, "1D").upper()
    return Timeframe.H4 if raw == "4H" else Timeframe.D1


def _market_post_close_grace_seconds(cfg: AppConfig, market: Market) -> float:
    # A-share dynamic universe post-close refresh runs at 15:18 CST (18m after 15:00 CST close) -> 25m grace.
    if market == Market.A_SHARE and cfg.markets.get(market) and cfg.markets[market].universe.dynamic_full_market:
        return 25.0 * 60.0
    return 15.0 * 60.0


def evaluate_calendar_scan_obligations(
    ledger: PortfolioLedger,
    enabled_markets: list[str],
    *,
    now_utc: datetime | None = None,
    expected_config_hash: str | None = None,
    worker_started_at_utc: str | None = None,
    startup_grace_seconds: float = 300.0,
) -> dict[str, Any]:
    """F36: Calendar & schedule-driven due scan obligation evaluator.

    Explicitly distinguishes per enabled market:
    - `NOT_YET_DUE`: Within post-close schedule window OR initial Worker boot grace on an empty ledger
    - `OVERDUE_NO_JOB`: Expected trading window past deadline with no `scan_jobs` row (never created,
      consecutive missed days, or older date `COMPLETED` while new due date has no job)
    - `LEASE_EXPIRED`: `scan_jobs.status == 'RUNNING'` past `lease_expires_at`
    - `IN_PROGRESS_LEASE_VALID`: Actively running within valid lease TTL
    - `INCOMPLETE_OR_DEGRADED`: `FAILED`, `DEGRADED`, `INTERRUPTED`, `EXHAUSTED`, or superseded `config_hash`
    - `COMPLETE`: Expected window `COMPLETED` with `is_complete_coverage == True` under `expected_config_hash`
    - `QUERY_FAILED`: Never swallows DB errors as empty gaps (`coverage_verified = False`)
    """
    now = now_utc or datetime.now(timezone.utc)
    now_ts = pd.Timestamp(now)
    now_utc_ts = now_ts.tz_convert("UTC") if now_ts.tzinfo else now_ts.tz_localize("UTC")
    cfg = ledger.config
    exp_cfg_hash = expected_config_hash if expected_config_hash is not None else cfg.config_hash()

    expected_by_market: dict[str, str] = {}
    close_utc_by_market: dict[str, pd.Timestamp] = {}
    calendar_paused: dict[str, str] = {}

    for m_str in sorted(enabled_markets):
        try:
            m_enum = Market(m_str)
        except Exception:
            continue
        tf = _market_exec_tf(cfg, m_enum)
        bar_ts, cal_err = try_latest_bar(m_enum, tf, now_utc_ts)
        if cal_err is not None or bar_ts is None:
            calendar_paused[m_str] = str(cal_err or "PAUSED_CALENDAR_UNAVAILABLE")
            continue
        t_close = str(bar_ts.date()) if tf == Timeframe.D1 else bar_ts.isoformat()
        expected_by_market[m_str] = t_close
        try:
            if tf == Timeframe.D1 and m_enum == Market.US_STOCK:
                # XNYS can close early and observes DST. The execution bar always closes at UTC midnight.
                from quant_system.data.contract_catalog import okx_1dutc_close_utc

                close_utc_by_market[m_str] = okx_1dutc_close_utc(t_close)
            elif tf == Timeframe.D1:
                close_utc_by_market[m_str] = session_close_utc(m_enum, t_close)
            else:
                b_utc = bar_ts.tz_convert("UTC") if bar_ts.tzinfo else bar_ts.tz_localize("UTC")
                close_utc_by_market[m_str] = b_utc + pd.Timedelta(hours=4)
        except Exception:
            close_utc_by_market[m_str] = now_utc_ts

    if not hasattr(ledger, "get_scan_coverage_summary"):
        return {
            "coverage_verified": False,
            "query_error": "LEDGER_MISSING_COVERAGE_API",
            "gaps": ["GLOBAL:UNKNOWN:COVERAGE_API_MISSING"],
            "markets": {},
        }

    try:
        cov = ledger.get_scan_coverage_summary(expected_by_market=expected_by_market)
        mkts_map = cov.get("markets") or {}
        jobs_for_expected: dict[str, dict[str, Any] | None] = {}
        with ledger._connect() as conn:
            for m_str, exp_date in expected_by_market.items():
                row = conn.execute(
                    """
                    SELECT job_id, market, target_close_date, status, is_complete_coverage,
                           end_reason, config_hash, rule_version, lease_expires_at,
                           scheduled_at, completed_at, updated_at
                    FROM scan_jobs
                    WHERE market = ? AND target_close_date = ?
                    LIMIT 1
                    """,
                    (m_str, exp_date),
                ).fetchone()
                jobs_for_expected[m_str] = dict(row) if row is not None else None
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"
        return {
            "coverage_verified": False,
            "query_error": err_msg,
            "gaps": [f"GLOBAL:UNKNOWN:COVERAGE_QUERY_FAILED({type(exc).__name__})"],
            "markets": {},
        }

    started_dt = _parse_utc(worker_started_at_utc)
    in_initial_boot_grace = (
        started_dt is not None
        and startup_grace_seconds > 0
        and 0.0 <= (now - started_dt).total_seconds() <= startup_grace_seconds
    )

    gaps: list[str] = []
    market_details: dict[str, dict[str, Any]] = {}

    for m_str in sorted(enabled_markets):
        if m_str in calendar_paused:
            gaps.append(f"{m_str}:CALENDAR_UNKNOWN:PAUSED_CALENDAR_UNAVAILABLE")
            market_details[m_str] = {
                "market": m_str,
                "obligation_state": "CALENDAR_UNAVAILABLE",
                "expected_close_date": None,
                "reason": calendar_paused[m_str],
            }
            continue

        exp_date = expected_by_market.get(m_str)
        if not exp_date:
            continue

        m_enum = Market(m_str)
        m_info = mkts_map.get(m_str) or {}
        latest_job = m_info.get("latest_job")
        last_ok_date = m_info.get("last_successful_close_date")
        exp_job = jobs_for_expected.get(m_str)
        close_utc = close_utc_by_market.get(m_str)
        post_close_grace = _market_post_close_grace_seconds(cfg, m_enum)
        since_close_sec = (
            (now - close_utc.to_pydatetime()).total_seconds() if close_utc is not None else 999999.0
        )
        within_post_close_window = 0.0 <= since_close_sec <= post_close_grace
        if (
            m_enum == Market.US_STOCK
            and since_close_sec < 0
            and (
                exp_job is None
                or (
                    exp_job["status"] == "DEGRADED"
                    and exp_job["config_hash"] == exp_cfg_hash
                    and exp_job["end_reason"] == "CONTRACT_CLOCK_UNALIGNED:DUAL_CLOCK_PENDING_OKX_1DUTC_CLOSE"
                )
            )
        ):
            market_details[m_str] = {
                "market": m_str,
                "obligation_state": "NOT_YET_DUE",
                "sub_reason": "WAITING_CONFIRMED_SWAP_CLOSE",
                "expected_close_date": exp_date,
                "contract_close_utc": close_utc.isoformat(),
            }
            continue

        if exp_job is None:
            # Distinguish first-round/post-close grace vs overdue missing job (never created / older date only / streak)
            has_any_prior_job = latest_job is not None
            if within_post_close_window:
                market_details[m_str] = {
                    "market": m_str,
                    "obligation_state": "NOT_YET_DUE",
                    "sub_reason": "WITHIN_POST_CLOSE_SCHEDULE_WINDOW",
                    "expected_close_date": exp_date,
                    "seconds_since_close": round(since_close_sec, 1),
                    "grace_seconds": post_close_grace,
                }
                continue
            if not has_any_prior_job and in_initial_boot_grace:
                market_details[m_str] = {
                    "market": m_str,
                    "obligation_state": "NOT_YET_DUE",
                    "sub_reason": "INITIAL_STARTUP_GRACE",
                    "expected_close_date": exp_date,
                    "worker_age_seconds": round((now - started_dt).total_seconds(), 1) if started_dt else None,
                    "startup_grace_seconds": startup_grace_seconds,
                }
                continue

            missed_dates = [exp_date]
            if last_ok_date and last_ok_date < exp_date:
                try:
                    start_check = (pd.Timestamp(last_ok_date) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
                    es = expected_sessions(m_enum, start_check, exp_date, now_utc=now_utc_ts, grace_minutes=15)
                    due_list = [s["target_close_date"] for s in es.get("sessions", []) if s.get("due")]
                    if due_list:
                        missed_dates = due_list
                except Exception:
                    missed_dates = [exp_date]

            gaps.append(f"{m_str}:{exp_date}:OVERDUE_NO_JOB")
            market_details[m_str] = {
                "market": m_str,
                "obligation_state": "OVERDUE_NO_JOB",
                "expected_close_date": exp_date,
                "last_successful_close_date": last_ok_date,
                "missed_due_dates": missed_dates,
                "missed_window_count": len(missed_dates),
                "overdue_seconds": round(max(0.0, since_close_sec), 1),
            }
            continue

        j_st = str(exp_job.get("status") or "").upper()
        j_comp = bool(int(exp_job.get("is_complete_coverage") or 0))
        j_ch = str(exp_job.get("config_hash") or "")

        if j_st == "RUNNING":
            lease_exp_dt = _parse_utc(exp_job.get("lease_expires_at"))
            if lease_exp_dt is None or now >= lease_exp_dt:
                gaps.append(f"{m_str}:{exp_date}:LEASE_EXPIRED")
                market_details[m_str] = {
                    "market": m_str,
                    "obligation_state": "LEASE_EXPIRED",
                    "expected_close_date": exp_date,
                    "job_id": exp_job.get("job_id"),
                    "lease_expires_at": exp_job.get("lease_expires_at"),
                }
            else:
                market_details[m_str] = {
                    "market": m_str,
                    "obligation_state": "IN_PROGRESS_LEASE_VALID",
                    "expected_close_date": exp_date,
                    "job_id": exp_job.get("job_id"),
                    "lease_expires_at": exp_job.get("lease_expires_at"),
                }
            continue

        if exp_cfg_hash and j_ch and j_ch != exp_cfg_hash:
            gaps.append(f"{m_str}:{exp_date}:CONFIG_SUPERSEDED")
            market_details[m_str] = {
                "market": m_str,
                "obligation_state": "INCOMPLETE_OR_DEGRADED",
                "expected_close_date": exp_date,
                "job_id": exp_job.get("job_id"),
                "end_reason": "CONFIG_SUPERSEDED",
            }
            continue

        if j_st != "COMPLETED" or not j_comp:
            end_r = str(exp_job.get("end_reason") or j_st or "INCOMPLETE")
            gaps.append(f"{m_str}:{exp_date}:{end_r}")
            market_details[m_str] = {
                "market": m_str,
                "obligation_state": "INCOMPLETE_OR_DEGRADED",
                "expected_close_date": exp_date,
                "job_id": exp_job.get("job_id"),
                "status": j_st,
                "end_reason": end_r,
            }
            continue

        comp_dt = _parse_utc(exp_job.get("completed_at"))
        orig_delay_sec = (
            round(max(0.0, (comp_dt - close_utc.to_pydatetime()).total_seconds()), 1)
            if (comp_dt is not None and close_utc is not None)
            else None
        )
        market_details[m_str] = {
            "market": m_str,
            "obligation_state": "COMPLETE",
            "expected_close_date": exp_date,
            "job_id": exp_job.get("job_id"),
            "completed_at": exp_job.get("completed_at"),
            "original_completion_delay_seconds": orig_delay_sec,
        }

    return {
        "coverage_verified": True,
        "query_error": None,
        "gaps": gaps,
        "markets": market_details,
    }


def _format_ws_axis_description(ws_st: dict[str, Any]) -> str:
    if not ws_st:
        return "DISCONNECTED"
    conns = ws_st.get("connections") or {}
    priv = conns.get("private") or {}
    biz = conns.get("business") or {}
    if ws_st.get("all_channels_ready"):
        p_subs = ",".join(priv.get("subscribed_channels") or [])
        b_subs = ",".join(biz.get("subscribed_channels") or [])
        return f"READY_ALL_SUBSCRIBED(private=[{p_subs}],business=[{b_subs}])"
    ws_h = str(ws_st.get("ws_health_state") or ws_st.get("auth_state") or "")
    if priv or biz:
        p_st = priv.get("channel_state") or ("LOGGED_IN" if priv.get("logged_in") else "DISCONNECTED")
        b_st = biz.get("channel_state") or ("LOGGED_IN" if biz.get("logged_in") else "DISCONNECTED")
        return f"{ws_h or 'DEGRADED'}(private={p_st},business={b_st})"
    if ws_st.get("authenticated") and ws_st.get("all_channels_ready") is not False:
        return "AUTHENTICATED"
    return ws_h or ("CONNECTED_UNAUTH" if ws_st.get("connected") else "DISCONNECTED")


def _recent_fault_resolutions(ledger: PortfolioLedger, limit: int = 10) -> list[dict[str, Any]]:
    if not hasattr(ledger, "list_worker_job_runs"):
        return []
    try:
        rows = ledger.list_worker_job_runs(limit=40)
        out: list[dict[str, Any]] = []
        for r in rows:
            if r.get("resolved_by_run_id"):
                st_dt = _parse_utc(r.get("started_at_utc"))
                res_dt = _parse_utc(r.get("resolved_at_utc"))
                lat = (
                    round(max(0.0, (res_dt - st_dt).total_seconds()), 1)
                    if (st_dt is not None and res_dt is not None)
                    else None
                )
                out.append(
                    {
                        "fault_run_id": r.get("run_id"),
                        "job_name": r.get("job_name"),
                        "fault_key": r.get("fault_key"),
                        "original_started_at_utc": r.get("started_at_utc"),
                        "resolved_at_utc": r.get("resolved_at_utc"),
                        "original_latency_seconds": lat,
                        "resolved_by_run_id": r.get("resolved_by_run_id"),
                    }
                )
                if len(out) >= limit:
                    break
        return out
    except Exception:
        return []


def read_worker_heartbeat(
    ledger: PortfolioLedger,
    *,
    max_age_seconds: float = 120.0,
    protection_max_age_seconds: float = 300.0,
    lease_busy_timeout_seconds: float = 900.0,
    max_consecutive_lease_skips: int = 2,
    startup_grace_seconds: float = 300.0,
    expected_config_hash: str | None = None,
    expected_commit: str | None = None,
    expected_markets: list[str] | None = None,
    manual_live_configured: bool | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Read-only check of dedicated `quant-worker` process, config identity, and 4-axis business job health (F32 / F36 / F37)."""
    now = now_utc or datetime.now(timezone.utc)
    ext_axis, ext_source = _external_alert_delivery_axis(ledger)
    prot_eff, prot_reason, prot_source = _protection_effective_axis(
        ledger, max_age_seconds=protection_max_age_seconds, now_utc=now
    )
    try:
        with ledger._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = ?", (WORKER_HEARTBEAT_KEY,)).fetchone()
        if not row or not row[0]:
            return {
                "present": False,
                "healthy": False,
                "health_grade": "NOT_STARTED",
                "health_reason": "NOT_STARTED",
                "mode": "IN_PROCESS_OR_NOT_STARTED",
                "axes": {
                    "process_running": False,
                    "scan_jobs_healthy": False,
                    "protection_effective": prot_eff,
                    "protection_reason": prot_reason,
                    "external_alert_delivered": ext_axis,
                },
                "axis_sources": {
                    "process_running": "app_kv.worker_heartbeat (missing)",
                    "scan_jobs_healthy": "worker_job_runs + scan_jobs (worker_not_started)",
                    "protection_effective": prot_source,
                    "external_alert_delivered": ext_source,
                },
            }
        payload = json.loads(row[0])
        hb_str = str(payload.get("heartbeat_at_utc") or "")
        hb_dt = _parse_utc(hb_str)
        age = (now - hb_dt).total_seconds() if hb_dt is not None else 999999.0
        age_fresh = 0 <= age <= max_age_seconds
        status_str = str(payload.get("status") or "").upper()
        process_running = age_fresh and status_str == "RUNNING"

        exp_ch = expected_config_hash if expected_config_hash is not None else ledger.config.config_hash()
        exp_mkts = sorted(expected_markets) if expected_markets is not None else ledger.config.enabled_markets_list()
        hb_ch = str(payload.get("config_hash") or "")
        hb_mkts = sorted(payload.get("enabled_markets") or exp_mkts)
        hb_commit = str(payload.get("deployment_commit") or "local")

        config_ok = (hb_ch == exp_ch) and (hb_mkts == exp_mkts)
        commit_ok = True
        if (
            expected_commit
            and expected_commit != "local"
            and hb_commit != "local"
            and not (hb_commit.startswith(expected_commit) or expected_commit.startswith(hb_commit))
        ):
            commit_ok = False

        latest_jobs = ledger.latest_worker_job_status_map() if hasattr(ledger, "latest_worker_job_status_map") else {}
        unresolved_runs = (
            ledger.list_unresolved_worker_job_runs() if hasattr(ledger, "list_unresolved_worker_job_runs") else []
        )

        failed_set: set[str] = set()
        degraded_set: set[str] = set()
        lease_rows_by_job: dict[str, list[dict[str, Any]]] = {}

        for u_row in unresolved_runs:
            jn = str(u_row.get("job_name") or "")
            ust = str(u_row.get("status") or "").upper()
            if jn in CRITICAL_WORKER_JOBS:
                if ust == "FAILED":
                    failed_set.add(jn)
                elif ust == "DEGRADED":
                    degraded_set.add(jn)
                elif ust == "SKIPPED_LEASE_BUSY":
                    lease_rows_by_job.setdefault(jn, []).append(u_row)

        for jn in CRITICAL_WORKER_JOBS:
            lj = latest_jobs.get(jn)
            if not lj or lj.get("resolved", True):
                continue
            lst = str(lj.get("status") or "").upper()
            if lst == "FAILED":
                failed_set.add(jn)
            elif lst == "DEGRADED":
                degraded_set.add(jn)
            elif lst == "SKIPPED_LEASE_BUSY" and jn not in lease_rows_by_job:
                lease_rows_by_job[jn] = [lj]

        failed_critical_jobs = sorted(failed_set)
        degraded_critical_jobs = sorted(degraded_set - failed_set)
        timed_out_lease_jobs: list[str] = []
        deferred_lease_jobs: list[str] = []
        lease_contention_details: dict[str, dict[str, Any]] = {}

        for jn, lrows in sorted(lease_rows_by_job.items()):
            first_dt = _parse_utc(str(lrows[0].get("started_at_utc") or ""))
            streak_age = max(0.0, (now - first_dt).total_seconds()) if first_dt is not None else 999999.0
            streak_cnt = len(lrows)
            timed_out = (streak_cnt >= max_consecutive_lease_skips) or (streak_age > lease_busy_timeout_seconds)
            lease_contention_details[jn] = {
                "consecutive_skips": streak_cnt,
                "first_skipped_at_utc": lrows[0].get("started_at_utc"),
                "age_seconds": round(streak_age, 1),
                "timeout_seconds": lease_busy_timeout_seconds,
                "max_consecutive_skips": max_consecutive_lease_skips,
                "escalated": timed_out,
            }
            if timed_out:
                timed_out_lease_jobs.append(jn)
            else:
                deferred_lease_jobs.append(jn)

        obligations = evaluate_calendar_scan_obligations(
            ledger,
            exp_mkts,
            now_utc=now,
            expected_config_hash=exp_ch,
            worker_started_at_utc=payload.get("started_at_utc"),
            startup_grace_seconds=startup_grace_seconds,
        )
        coverage_verified = bool(obligations["coverage_verified"])
        scan_gap_markets = list(obligations["gaps"])

        scan_job_faults = [
            jn
            for jn in SCAN_FAMILY_JOBS
            if jn in failed_critical_jobs or jn in degraded_critical_jobs or jn in timed_out_lease_jobs
        ]
        scan_jobs_healthy = coverage_verified and (len(scan_job_faults) == 0) and (len(scan_gap_markets) == 0)

        protect_job_fault = ("protect" in failed_critical_jobs) or ("protect" in degraded_critical_jobs)
        mon_state = str(((payload.get("ops_summary") or {}).get("monitor") or {}).get("state") or "")
        has_reconcile_record = ledger.get_last_reconcile_report() is not None
        okx_monitor_active = mon_state not in {"", "WAITING", "DISABLED"}
        if protect_job_fault:
            protect_gate_ok = False
            eff_prot = False
            eff_prot_reason = f"PROTECT_JOB_{latest_jobs.get('protect', {}).get('status', 'FAULT')}"
        elif has_reconcile_record or okx_monitor_active:
            protect_gate_ok = prot_eff
            eff_prot = prot_eff
            eff_prot_reason = prot_reason
        else:
            protect_gate_ok = True
            eff_prot = False
            eff_prot_reason = prot_reason

        reasons: list[str] = []
        if status_str != "RUNNING":
            reasons.append(f"WORKER_{status_str or 'UNKNOWN'}")
        if not age_fresh:
            reasons.append(f"HEARTBEAT_STALE ({age:.1f}s > {max_age_seconds:.0f}s)")
        if not config_ok:
            reasons.append(f"CONFIG_OR_MARKETS_MISMATCH (worker={hb_ch}/{hb_mkts} != expected={exp_ch}/{exp_mkts})")
        if not commit_ok:
            reasons.append(f"COMMIT_MISMATCH (worker={hb_commit} != expected={expected_commit})")
        if failed_critical_jobs:
            reasons.append(f"JOB_FAILED:{','.join(failed_critical_jobs)}")
        if degraded_critical_jobs:
            reasons.append(f"JOB_DEGRADED:{','.join(degraded_critical_jobs)}")
        if timed_out_lease_jobs:
            reasons.append(f"LEASE_CONTENTION_TIMEOUT:{','.join(timed_out_lease_jobs)}")
        if not protect_gate_ok and not protect_job_fault:
            reasons.append(f"PROTECTION_INEFFECTIVE:{eff_prot_reason}")
        if not coverage_verified:
            reasons.append(f"SCAN_COVERAGE_QUERY_FAILED:{obligations.get('query_error')}")
        elif scan_gap_markets:
            reasons.append(f"SCAN_COVERAGE_GAPS:{','.join(scan_gap_markets)}")

        live_required = manual_live_configured is True or payload.get("manual_live_configured") is True
        live_status = monitor_status(
            payload.get("live_watch", {}),
            now=now.timestamp(),
            config=exp_ch,
            commit=hb_commit,
            configured=live_required,
        )
        if live_status == "MATCHED" and (not commit_ok or not config_ok):
            live_status = "VERSION_MISMATCH"
        live_ok = live_status == "MATCHED" or (not live_required and live_status == "NOT_CONFIGURED")
        if not live_ok:
            reasons.append("MANUAL_LIVE_MONITOR:" + live_status)

        credit_fault = "credit_auto" in (failed_critical_jobs + degraded_critical_jobs + timed_out_lease_jobs)
        healthy = (
            process_running
            and config_ok
            and commit_ok
            and protect_gate_ok
            and scan_jobs_healthy
            and not credit_fault
            and live_ok
        )
        if healthy:
            health_grade = "TRANSIENT_LEASE_BUSY" if deferred_lease_jobs else "HEALTHY"
        elif not process_running or not config_ok or not commit_ok or failed_critical_jobs or not coverage_verified:
            health_grade = "UNHEALTHY"
        else:
            health_grade = "DEGRADED"

        ws_st = payload.get("ws_monitor") or {}
        ws_desc = _format_ws_axis_description(ws_st)
        axis_sources = {
            "process_running": (
                f"app_kv.worker_heartbeat (status={status_str or 'UNKNOWN'}, age={age:.1f}s, "
                f"commit={hb_commit}, pid={payload.get('pid')})"
            ),
            "scan_jobs_healthy": (
                f"worker_job_runs + calendar_obligations (verified={coverage_verified}, failed={failed_critical_jobs}, "
                f"degraded={degraded_critical_jobs}, lease_timeout={timed_out_lease_jobs}, "
                f"lease_deferred={deferred_lease_jobs}, gaps={scan_gap_markets})"
            ),
            "protection_effective": f"{prot_source}; worker_job_runs.protect; okx_ws={ws_desc}",
            "external_alert_delivered": ext_source,
        }

        return {
            "present": True,
            "healthy": healthy,
            "health_grade": health_grade,
            "health_reason": "OK" if healthy else "; ".join(reasons),
            "age_seconds": round(age, 1),
            "has_reconcile_record": has_reconcile_record,
            "scan_coverage_verified": coverage_verified,
            "scan_obligations": obligations,
            "recent_resolutions": _recent_fault_resolutions(ledger),
            "axes": {
                "process_running": process_running,
                "scan_jobs_healthy": scan_jobs_healthy,
                "protection_effective": eff_prot,
                "protection_reason": eff_prot_reason,
                "external_alert_delivered": ext_axis,
            },
            "axis_sources": axis_sources,
            "failed_critical_jobs": failed_critical_jobs,
            "degraded_critical_jobs": degraded_critical_jobs,
            "timed_out_lease_jobs": timed_out_lease_jobs,
            "deferred_lease_jobs": deferred_lease_jobs,
            "lease_contentions": lease_contention_details,
            "scan_gap_markets": scan_gap_markets,
            "latest_jobs": latest_jobs,
            **payload,
            # Expose a fixed verdict only. Never return real account data or raw exception text.
            "live_watch": {"status": live_status},
            "manual_live_configured": live_required,
        }
    except Exception as exc:
        return {
            "present": False,
            "healthy": False,
            "health_grade": "ERROR",
            "health_reason": f"ERROR: {exc}",
            "error": str(exc),
        }


class QuantBackgroundWorker:
    """Standalone background daemon isolating trading protection & scheduled jobs from Web/Research CPU."""

    def __init__(self, config_path: str | Path | None = None, env_path: str | Path | None = None) -> None:
        self.cfg: AppConfig = load_config(config_path)
        self._config_path = config_path
        self.warehouse = DataWarehouse(data_dir=self.cfg.system.data_dir)
        self.ledger = PortfolioLedger(db_path=Path(self.cfg.system.data_dir) / "ledger.db", config=self.cfg)
        resolved_env = Path(env_path) if env_path else Path(os.environ.get("QUANT_ENV_FILE") or ".env")
        self.env_store = EnvSecretStore(resolved_env)
        self.ops = Operations(self.cfg, self.ledger, self.env_store)
        self.scanner = LiveSignalScanner(self.cfg, self.warehouse, self.ledger)
        self.scan_coordinator = ScanJobCoordinator(self.cfg, self.warehouse, self.ledger, self.scanner)
        self.digest_reporter = DailyDigestReporter(self.cfg, self.ledger)
        self.alerts = AlertLifecycleManager(self.ledger)
        self.deploy_commit = (os.environ.get("DEPLOYMENT_COMMIT") or "local").strip()
        self.started_at_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.startup_drain_wait_seconds = float(os.environ.get("QUANT_STARTUP_DRAIN_WAIT_SEC") or 12.0)
        self._stop_event = threading.Event()
        self._post_drain_retry_lock = threading.Lock()
        self._pending_post_drain_recovery = False
        self._last_scan: dict[str, Any] | None = None
        self._ws_monitor = OKXPrivateWSMonitor(
            creds_loader=self.env_store.load_okx,
            on_private_event=self._on_okx_ws_event,
        )
        self._scheduler = BackgroundScheduler()

    def _make_adapter(self, creds: Any) -> OKXExecutionAdapter:
        return OKXExecutionAdapter(creds)

    def _on_okx_ws_event(self, channel: str, _msg: dict[str, Any]) -> None:
        """Triggered immediately on OKX private/business WebSocket order/algo/position push."""
        try:
            creds = self.env_store.load_okx()
            if creds.is_configured and self.cfg.system.environment != "research":
                adapter = self._make_adapter(creds)
                PositionReconciler(self.cfg, self.ledger, adapter).reconcile(push_wechat=True)
        except Exception as exc:
            logger.warning("WS-triggered immediate reconcile failed (%s): %s", channel, exc)

    def write_heartbeat(self, status: str = "RUNNING") -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        ident = self.cfg.config_identity(self.deploy_commit)
        payload = {
            "status": status,
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
            "started_at_utc": getattr(self, "started_at_utc", now_iso),
            "deployment_commit": self.deploy_commit,
            "rule_version": ident["rule_version"],
            "config_hash": ident["config_hash"],
            "strategy_params_hash": ident["strategy_params_hash"],
            "app_ops_hash": ident["app_ops_hash"],
            "enabled_markets": ident["enabled_markets"],
            "heartbeat_at_utc": now_iso,
            "ws_monitor": self._ws_monitor.status(),
            "live_watch": getattr(self, "_live_watch", {"status": "WAITING"}),
            "manual_live_configured": live_credentials(self.env_store) is not None,
            "ops_summary": self.ops.summary(),
        }
        with self.ledger._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES (?, ?, ?)",
                (WORKER_HEARTBEAT_KEY, json.dumps(payload, ensure_ascii=False), now_iso),
            )
        return payload

    def _maybe_retry_post_drain_startup_recovery(self) -> dict[str, Any] | None:
        """Close any startup_recovery=DRAIN_ACTIVE fault automatically as soon as release drain clears."""
        if self.ledger.get_scan_drain().get("active"):
            return None
        need_retry = self._pending_post_drain_recovery
        if not need_retry:
            latest = self.ledger.latest_worker_job_status_map().get("startup_recovery")
            if latest and not latest.get("resolved", True):
                rec_st = str((latest.get("detail") or {}).get("recovery_status") or "")
                if rec_st in {"DRAIN_ACTIVE", "SKIPPED_CONTENTION"}:
                    need_retry = True
        if not need_retry:
            return None
        if not self._post_drain_retry_lock.acquire(blocking=False):
            return None
        try:
            self._pending_post_drain_recovery = False
            return self.run_startup_recovery_job(trigger_source="POST_DRAIN_AUTO_RETRY", drain_wait_seconds=0.0)
        finally:
            self._post_drain_retry_lock.release()

    def _resolve_verified_scan_fault_keys(
        self,
        *,
        job_name: str,
        cfg_hash: str,
        now_dt: datetime,
    ) -> tuple[list[str], dict[str, Any]]:
        """F36: Only close scan-family faults when coverage query succeeds AND target scope is verified COMPLETE."""
        job_fault_key = f"WORKER_JOB:{job_name}"
        lease_fault_key = f"WORKER_LEASE_CONTENTION:{job_name}"
        obligations = evaluate_calendar_scan_obligations(
            self.ledger,
            self.cfg.enabled_markets_list(),
            now_utc=now_dt,
            expected_config_hash=cfg_hash,
            worker_started_at_utc=getattr(self, "started_at_utc", None),
        )
        if not obligations["coverage_verified"]:
            # Coverage query failed -> NEVER close existing faults or alerts while coverage is unknown!
            return [], obligations

        if obligations["gaps"]:
            # Only close faults strictly scoped to markets/dates that are now COMPLETE, never global/incomplete ones!
            resolves_fks: list[str] = []
            open_rows = (
                self.ledger.list_unresolved_worker_job_runs()
                if hasattr(self.ledger, "list_unresolved_worker_job_runs")
                else []
            )
            mkts_obs = obligations.get("markets") or {}
            for u_row in open_rows:
                if str(u_row.get("config_hash") or cfg_hash) != cfg_hash:
                    continue
                u_fk = str(u_row.get("fault_key") or "")
                u_det = u_row.get("detail") or {}
                scope_dates = u_det.get("target_close_dates") if isinstance(u_det.get("target_close_dates"), dict) else {}
                if scope_dates and all(
                    (mkts_obs.get(m) or {}).get("obligation_state") == "COMPLETE"
                    and (mkts_obs.get(m) or {}).get("expected_close_date") == dt
                    for m, dt in scope_dates.items()
                ):
                    if u_fk:
                        resolves_fks.append(u_fk)
            return list(dict.fromkeys(resolves_fks)), obligations

        # Coverage verified with 0 gaps -> safe to close same-config scan-family faults
        resolves_fks = [job_fault_key, lease_fault_key]
        open_rows = (
            self.ledger.list_unresolved_worker_job_runs()
            if hasattr(self.ledger, "list_unresolved_worker_job_runs")
            else []
        )
        mkts_obs = obligations.get("markets") or {}
        for u_row in open_rows:
            u_jn = str(u_row.get("job_name") or "")
            if u_jn not in SCAN_FAMILY_JOBS:
                continue
            if str(u_row.get("config_hash") or cfg_hash) != cfg_hash:
                continue
            u_fk = str(u_row.get("fault_key") or "")
            u_det = u_row.get("detail") or {}
            scope_dates = u_det.get("target_close_dates") if isinstance(u_det.get("target_close_dates"), dict) else {}
            if scope_dates:
                # Verify every scoped (market, target_close_date) is actually COMPLETED in scan_jobs
                all_scoped_done = True
                try:
                    with self.ledger._connect() as conn:
                        for m_s, dt_s in scope_dates.items():
                            r_chk = conn.execute(
                                "SELECT status, is_complete_coverage, config_hash FROM scan_jobs WHERE market = ? AND target_close_date = ?",
                                (m_s, dt_s),
                            ).fetchone()
                            if (
                                r_chk is None
                                or str(r_chk["status"]).upper() != "COMPLETED"
                                or int(r_chk["is_complete_coverage"] or 0) != 1
                                or str(r_chk["config_hash"] or cfg_hash) != cfg_hash
                            ):
                                all_scoped_done = False
                                break
                except Exception:
                    all_scoped_done = False
                if not all_scoped_done:
                    continue
            elif any(
                (mkts_obs.get(m) or {}).get("obligation_state") not in {"COMPLETE", "NOT_YET_DUE"}
                for m in self.cfg.enabled_markets_list()
            ):
                continue
            if u_fk:
                resolves_fks.append(u_fk)
        return list(dict.fromkeys(resolves_fks)), obligations

    def _execute_tracked_job(
        self,
        *,
        job_name: str,
        trigger_source: str,
        fn: Callable[[], tuple[str, str | None, dict[str, Any]]],
    ) -> dict[str, Any]:
        run_id = f"wjr_{job_name}_{uuid.uuid4().hex[:12]}"
        started_dt = datetime.now(timezone.utc)
        started_iso = started_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        o_before, i_before = self.ledger.count_oms_orders_and_intents()
        job_fault_key = f"WORKER_JOB:{job_name}"
        lease_fault_key = f"WORKER_LEASE_CONTENTION:{job_name}"
        cfg_hash = self.cfg.config_hash()
        try:
            status_raw, attempt_id, detail = fn()
            status = str(status_raw or "COMPLETED").upper()
            finished_dt = datetime.now(timezone.utc)
            finished_iso = finished_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            o_after, i_after = self.ledger.count_oms_orders_and_intents()
            eff_detail = dict(detail or {})

            resolves_fks: list[str] = []
            coverage_check_failed = False
            if status == "COMPLETED":
                if job_name in SCAN_FAMILY_JOBS:
                    resolves_fks, obs = self._resolve_verified_scan_fault_keys(
                        job_name=job_name,
                        cfg_hash=cfg_hash,
                        now_dt=finished_dt,
                    )
                    if not obs["coverage_verified"]:
                        coverage_check_failed = True
                        eff_detail["coverage_verification_error"] = obs.get("query_error")
                else:
                    resolves_fks = [job_fault_key, lease_fault_key]

            rec = self.ledger.record_worker_job_run(
                run_id=run_id,
                job_name=job_name,
                trigger_source=trigger_source,
                started_at_utc=started_iso,
                finished_at_utc=finished_iso,
                status=status,
                attempt_id=attempt_id,
                orders_delta=o_after - o_before,
                intents_delta=i_after - i_before,
                rule_version=self.cfg.framework.rule_version,
                config_hash=cfg_hash,
                deployment_commit=self.deploy_commit,
                detail=eff_detail,
                resolves_fault_keys=resolves_fks if (status == "COMPLETED" and not coverage_check_failed) else [],
            )
            # Notice: in ledger.record_worker_job_run, if target_fks is empty and status=="COMPLETED",
            # it defaulted to `[WORKER_JOB:job_name, WORKER_LEASE_CONTENTION:job_name]`.
            # When `coverage_check_failed` is True, we explicitly pass a non-matching sentinel to prevent ANY resolution!
            if status == "COMPLETED" and not coverage_check_failed:
                for fk in resolves_fks:
                    self.alerts.record_recovery(fault_key=fk, now_dt=finished_dt, resolved_by_run_id=run_id)
                if job_fault_key in resolves_fks:
                    self.alerts.record_recovery(
                        fault_key=f"WORKER_JOB_FAIL:{job_name}",
                        now_dt=finished_dt,
                        resolved_by_run_id=run_id,
                    )
            elif status == "DEGRADED":
                deg_reason = str(
                    eff_detail.get("degraded_reason")
                    or eff_detail.get("recovery_status")
                    or eff_detail.get("reason")
                    or "DEGRADED"
                )
                self.alerts.report_fault(
                    fault_key=job_fault_key,
                    market="GLOBAL",
                    symbol=job_name.upper(),
                    alert_type="WORKER_JOB_DEGRADED",
                    severity="CRITICAL" if job_name == "protect" else ("HIGH" if job_name in CRITICAL_WORKER_JOBS else "WARNING"),
                    title=f"Worker 任务降级 ({job_name})",
                    message=f"任务 `{job_name}` ({trigger_source}) 处于降级状态: `{deg_reason[:220]}` (run_id={run_id})",
                )
            elif status == "SKIPPED_LEASE_BUSY":
                busy_reason = str(eff_detail.get("reason") or "LEASE_BUSY")
                self.alerts.report_fault(
                    fault_key=lease_fault_key,
                    market="GLOBAL",
                    symbol=job_name.upper(),
                    alert_type="WORKER_LEASE_CONTENTION",
                    severity="WARNING",
                    title=f"Worker 扫描租约冲突暂缓 ({job_name})",
                    message=f"任务 `{job_name}` ({trigger_source}) 因租约占用暂缓: `{busy_reason[:200]}` (run_id={run_id})",
                )
            return rec
        except Exception as exc:
            finished_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            o_after, i_after = self.ledger.count_oms_orders_and_intents()
            err_msg = f"{type(exc).__name__}: {exc}"
            rec = self.ledger.record_worker_job_run(
                run_id=run_id,
                job_name=job_name,
                trigger_source=trigger_source,
                started_at_utc=started_iso,
                finished_at_utc=finished_iso,
                status="FAILED",
                orders_delta=o_after - o_before,
                intents_delta=i_after - i_before,
                error_detail=err_msg,
                rule_version=self.cfg.framework.rule_version,
                config_hash=cfg_hash,
                deployment_commit=self.deploy_commit,
                fault_key=job_fault_key,
            )
            self.alerts.report_fault(
                fault_key=job_fault_key,
                market="GLOBAL",
                symbol=job_name.upper(),
                alert_type="WORKER_JOB_FAILED",
                severity="CRITICAL" if job_name in {"protect", "emergency_reduction"} else "HIGH",
                title=f"Worker 后台任务异常 ({job_name})",
                message=f"任务 `{job_name}` ({trigger_source}) 执行失败: `{err_msg[:240]}` (run_id={run_id})",
            )
            logger.warning("Worker job %s (%s) failed: %s", job_name, trigger_source, err_msg)
            return rec

    def run_emergency_and_reduction_guard(self, *, push_webhooks: bool | None = None) -> dict[str, Any] | None:
        """F31: Independent emergency de-risking guard."""
        ks = self.ledger.get_kill_switch()
        need_acct_flat = bool(ks.get("active") and ks.get("mode") == "EMERGENCY_FLATTEN")
        need_mkt_flat = any(
            mh.get("active") and mh.get("mode") == "EMERGENCY_FLATTEN_MARKET" and is_okx_swap_market(m_str)
            for m_str, mh in self.ledger.get_market_halts().items()
        )
        if not (need_acct_flat or need_mkt_flat):
            return None
        creds = self.env_store.load_okx()
        if not (creds.simulated and creds.is_configured):
            return None
        eff_push = bool(self.ledger.get_webhook_config().get("enabled", True)) if push_webhooks is None else push_webhooks
        with self.ops.execution:
            trader = OKXDemoAutoTrader(
                self.cfg, self.warehouse, self.ledger, self.scanner, self._make_adapter(creds)
            )
            return trader.process_emergency_reductions(push_webhooks=eff_push)

    def run_protection_watch_job(self) -> dict[str, Any]:
        def _inner() -> tuple[str, str | None, dict[str, Any]]:
            emerg = self.run_emergency_and_reduction_guard()
            self.ops.watch()
            mon_state = str(self.ops.monitor.get("state") or "UNKNOWN")
            if mon_state == "UNKNOWN":
                raise RuntimeError(self.ops.monitor.get("error") or "ops.watch failed")
            st = "COMPLETED" if mon_state in {"MATCHED", "DISABLED", "RISK_BLOCK"} else "DEGRADED"
            return st, None, {
                "monitor": self.ops.monitor,
                "emergency_result": emerg,
                "degraded_reason": "" if st == "COMPLETED" else f"MONITOR_{mon_state}",
            }

        rec = self._execute_tracked_job(job_name="protect", trigger_source="INTERVAL_2M", fn=_inner)
        self._maybe_retry_post_drain_startup_recovery()
        return rec

    def run_startup_recovery_job(
        self,
        *,
        trigger_source: str = "STARTUP",
        drain_wait_seconds: float | None = None,
    ) -> dict[str, Any]:
        wait_cap = self.startup_drain_wait_seconds if drain_wait_seconds is None else max(0.0, float(drain_wait_seconds))

        def _inner() -> tuple[str, str | None, dict[str, Any]]:
            self.run_emergency_and_reduction_guard()
            waited_sec = 0.0
            if wait_cap > 0 and self.ledger.get_scan_drain().get("active"):
                deadline = time.monotonic() + wait_cap
                while time.monotonic() < deadline and not self._stop_event.is_set():
                    if not self.ledger.get_scan_drain().get("active"):
                        break
                    time.sleep(0.25)
                waited_sec = round(min(wait_cap, max(0.0, wait_cap - (deadline - time.monotonic()))), 2)

            res = self.scan_coordinator.recover_on_startup(refresh=True, push_webhooks=False)
            scan_res = res.get("scan_result")
            if scan_res:
                self._last_scan = scan_res

            rec_status = str(res.get("status") or "COMPLETED")
            exhausted = list(res.get("exhausted_markets") or [])
            persisted = (scan_res or {}).get("persisted_jobs") or {}
            job_ids = (scan_res or {}).get("job_ids") or res.get("job_ids") or {}
            att_ids = (scan_res or {}).get("attempt_ids") or {}
            target_dates = {
                m: j.get("target_close_date")
                for m, j in sorted(persisted.items())
                if isinstance(j, dict) and j.get("target_close_date")
            }
            first_att = next(iter(att_ids.values()), None) if isinstance(att_ids, dict) and att_ids else None
            incomplete_recovered = [
                f"{m}:{j.get('end_reason') or j.get('status')}"
                for m, j in sorted(persisted.items())
                if j.get("status") != "COMPLETED" or not j.get("is_complete_coverage")
            ]
            has_scan_gaps = bool((scan_res or {}).get("data_gaps")) or bool(incomplete_recovered)

            if rec_status in {"DRAIN_ACTIVE", "SKIPPED_CONTENTION"}:
                self._pending_post_drain_recovery = True
                st = "DEGRADED"
                deg_reason = rec_status
            elif exhausted:
                st = "DEGRADED"
                deg_reason = f"EXHAUSTED_MARKETS:{','.join(exhausted)}"
            elif rec_status in {"NO_RECOVERY_NEEDED", "NO_GAPS", "COMPLETED"} or (
                rec_status == "RECOVERED" and not has_scan_gaps
            ):
                self._pending_post_drain_recovery = False
                st = "COMPLETED"
                deg_reason = ""
            else:
                st = "DEGRADED"
                deg_reason = (
                    f"INCOMPLETE_RECOVERY:{','.join(incomplete_recovered)}"
                    if incomplete_recovered
                    else rec_status
                )

            return st, first_att, {
                "recovery_status": rec_status,
                "recovered_markets": res.get("recovered_markets", []),
                "job_ids": job_ids,
                "attempt_ids": att_ids,
                "target_close_dates": target_dates,
                "exhausted_markets": exhausted,
                "incomplete_recovered": incomplete_recovered,
                "drain_waited_seconds": waited_sec,
                "degraded_reason": deg_reason,
            }

        return self._execute_tracked_job(job_name="startup_recovery", trigger_source=trigger_source, fn=_inner)

    def run_scheduled_scan(self, trigger_type: str = "SCHEDULED") -> dict[str, Any]:
        wh = self.ledger.get_webhook_config()

        def _inner() -> tuple[str, str | None, dict[str, Any]]:
            pre_emerg = self.run_emergency_and_reduction_guard(push_webhooks=bool(wh.get("enabled", True)))
            scan_res: dict[str, Any] | None = None
            lease_skipped = False
            try:
                scan_res = self.ops.scan(
                    self.scan_coordinator.run_scan,
                    trigger_type=trigger_type,
                    recovery_only=False,
                    refresh=True,
                    push_webhooks=bool(wh.get("enabled", False)),
                )
                self._last_scan = scan_res
            except ScanDrainActiveError as drain_exc:
                lease_skipped = True
                return "DEGRADED", None, {
                    "reason": type(drain_exc).__name__,
                    "degraded_reason": f"DRAIN_ACTIVE:{drain_exc}",
                    "pre_emergency": pre_emerg.get("status") if pre_emerg else None,
                }
            except (BlockingIOError, ScanLeaseBusyError) as busy_exc:
                lease_skipped = True
                return "SKIPPED_LEASE_BUSY", None, {
                    "reason": type(busy_exc).__name__,
                    "pre_emergency": pre_emerg.get("status") if pre_emerg else None,
                }
            finally:
                post_emerg = self.run_emergency_and_reduction_guard(push_webhooks=bool(wh.get("enabled", True)))

            auto_res: dict[str, Any] | None = None
            if not lease_skipped and scan_res and not scan_res.get("recovery_only"):
                if self.ledger.credit_enabled():
                    CreditAuto(self.ledger).protect(scan_res)
                auto_cfg = self.ledger.get_okx_auto_config()
                creds = self.env_store.load_okx()
                if self.cfg.system.environment == "paper" and auto_cfg.get("enabled") and creds.simulated and creds.is_configured:
                    if not self.ledger.get_safe_mode().get("safe_mode") and not self.ledger.get_kill_switch().get("active"):
                        with self.ops.execution:
                            trader = OKXDemoAutoTrader(
                                self.cfg, self.warehouse, self.ledger, self.scanner, self._make_adapter(creds)
                            )
                            auto_res = trader.run_cycle(scan_result=scan_res, push_webhooks=bool(wh.get("enabled", True)))

            job_ids = scan_res.get("job_ids", {}) if isinstance(scan_res, dict) else {}
            att_ids = scan_res.get("attempt_ids", {}) if isinstance(scan_res, dict) else {}
            persisted_jobs = scan_res.get("persisted_jobs", {}) if isinstance(scan_res, dict) else {}
            target_dates = {
                m: j.get("target_close_date")
                for m, j in sorted(persisted_jobs.items())
                if isinstance(j, dict) and j.get("target_close_date")
            }
            incomplete_mkts = [
                f"{m}:{j.get('end_reason') or j.get('status')}"
                for m, j in sorted(persisted_jobs.items())
                if isinstance(j, dict) and (j.get("status") != "COMPLETED" or not j.get("is_complete_coverage"))
            ]
            first_att = next(iter(att_ids.values()), None) if isinstance(att_ids, dict) and att_ids else None
            has_gaps = bool(scan_res and scan_res.get("data_gaps")) or bool(incomplete_mkts)
            return (
                "DEGRADED" if has_gaps else "COMPLETED",
                first_att,
                {
                    "job_ids": job_ids,
                    "attempt_ids": att_ids,
                    "target_close_dates": target_dates,
                    "data_gaps_count": len((scan_res or {}).get("data_gaps", [])),
                    "incomplete_markets": incomplete_mkts,
                    "degraded_reason": (
                        f"INCOMPLETE_MARKETS:{','.join(incomplete_mkts)}"
                        if incomplete_mkts
                        else ("DATA_GAPS" if has_gaps else "")
                    ),
                    "pre_emergency": pre_emerg.get("status") if pre_emerg else None,
                    "post_emergency": post_emerg.get("status") if post_emerg else None,
                    "auto_status": auto_res.get("status") if auto_res else None,
                },
            )

        return self._execute_tracked_job(job_name="live_scan", trigger_source=trigger_type, fn=_inner)

    def run_a_share_post_close(self) -> dict[str, Any]:
        def _inner() -> tuple[str, str | None, dict[str, Any]]:
            sync_res = self.scanner.a_share_universe.refresh_and_sync(force_full_history=False)
            if sync_res.get("status") != "COMPLETED":
                raise RuntimeError(
                    f"A-share universe refresh {sync_res.get('status')}: {sync_res.get('reason') or sync_res.get('error') or 'incomplete'}"
                )
            now_utc = pd.Timestamp.now(tz="UTC")
            expected_wins, _ = self.scan_coordinator.expected_windows_with_status(now_utc)
            a_win = expected_wins.get(Market.A_SHARE)
            has_pre_refresh = False
            already_completed = False
            a_close_str = ""
            if a_win is not None:
                _, a_close_str = a_win
                recent_a = self.ledger.list_scan_jobs(market=Market.A_SHARE.value, limit=3)
                match_a = next((j for j in recent_a if j["target_close_date"] == a_close_str), None)
                if match_a is not None:
                    if match_a.get("is_complete_coverage") and match_a.get("status") == "COMPLETED":
                        already_completed = True
                    else:
                        has_pre_refresh = True
            if already_completed:
                return "COMPLETED", None, {"branch": "ALREADY_COMPLETED_PRESERVED", "sync_status": sync_res.get("status")}
            if has_pre_refresh:
                rec_res = self.scan_coordinator.recover_on_startup(refresh=True, push_webhooks=False)
                rec_scan = rec_res.get("scan_result") or {}
                p_jobs = rec_scan.get("persisted_jobs") or {}
                job_ids = rec_scan.get("job_ids") or rec_res.get("job_ids") or {}
                att_ids = rec_scan.get("attempt_ids") or {}
                target_dates = {
                    m: j.get("target_close_date")
                    for m, j in sorted(p_jobs.items())
                    if isinstance(j, dict) and j.get("target_close_date")
                }
                if a_close_str and Market.A_SHARE.value not in target_dates:
                    target_dates[Market.A_SHARE.value] = a_close_str
                a_att = att_ids.get(Market.A_SHARE.value) or (
                    next(iter(att_ids.values()), None) if isinstance(att_ids, dict) and att_ids else None
                )
                a_job = p_jobs.get(Market.A_SHARE.value)
                a_incomplete = isinstance(a_job, dict) and (
                    a_job.get("status") != "COMPLETED" or not a_job.get("is_complete_coverage")
                )
                rec_ok = rec_res.get("status") in {"RECOVERED", "NO_RECOVERY_NEEDED"} and not a_incomplete
                return ("COMPLETED" if rec_ok else "DEGRADED"), a_att, {
                    "branch": "RECOVERY_BACKFILL_ZERO_ORDER",
                    "recovery_status": rec_res.get("status"),
                    "recovered_markets": rec_res.get("recovered_markets", []),
                    "job_ids": job_ids,
                    "attempt_ids": att_ids,
                    "target_close_dates": target_dates,
                    "degraded_reason": "" if rec_ok else f"POST_CLOSE_RECOVERY_{rec_res.get('status')}",
                }
            sub = self.run_scheduled_scan(trigger_type="POST_CLOSE")
            return str(sub.get("status") or "COMPLETED"), sub.get("attempt_id"), {
                "branch": "FIRST_POST_CLOSE_SCAN",
                "scan_run_id": sub.get("run_id"),
            }

        return self._execute_tracked_job(job_name="a_share_post_close_sync", trigger_source="CRON_1518_CST", fn=_inner)

    def run_funding_archive_job(self) -> dict[str, Any]:
        def _inner() -> tuple[str, str | None, dict[str, Any]]:
            creds = self.env_store.load_okx()
            out_dir = Path(self.cfg.system.data_dir) / "okx_funding"
            res = archive_funding_rates(
                out_dir=out_dir,
                inst_ids=[
                    f"{sym.split('/')[0]}-USDT-SWAP"
                    for m in (Market.BTC, Market.COMMODITY, Market.US_STOCK)
                    if m in self.cfg.markets
                    for sym in self.cfg.markets[m].universe.all_symbols
                ],
                proxy_url=creds.proxy_url or None,
            )
            st = "DEGRADED" if res.get("errors") else "COMPLETED"
            return st, None, {"contract_count": res.get("contract_count"), "error_count": len(res.get("errors") or {})}

        return self._execute_tracked_job(job_name="archive_okx_funding", trigger_source="CRON_0015_UTC", fn=_inner)

    def run_fx_refresh_job(self) -> dict[str, Any]:
        def _inner() -> tuple[str, str | None, dict[str, Any]]:
            creds = self.env_store.load_okx()
            res = refresh_fx_rates_snapshot(self.ledger, self.cfg, proxy_url=creds.proxy_url or None)
            return "COMPLETED", None, {"rates": res.get("rates"), "source": res.get("source")}

        return self._execute_tracked_job(job_name="refresh_fx_rates", trigger_source="CRON_0020_UTC", fn=_inner)

    def run_backup_job(self) -> dict[str, Any]:
        def _inner() -> tuple[str, str | None, dict[str, Any]]:
            key = os.environ.get("QUANT_BACKUP_FERNET_KEY") or self.env_store._read_map().get("QUANT_BACKUP_FERNET_KEY")
            res = create_encrypted_state_bundle(data_dir=self.cfg.system.data_dir, encrypt_key=key)
            detail = {k: res[k] for k in (
                "encrypted_file", "encrypted_sha256", "credit_paper_included", "offsite_status"
            )}
            detail["live_ledger_count"] = res.get("live_ledger_count", 0)
            if res["offsite_status"] == "OFFSITE_SYNC_FAILED":
                return "DEGRADED", None, {**detail, "degraded_reason": "异地同步失败"}
            return "COMPLETED", None, detail

        return self._execute_tracked_job(job_name="daily_encrypted_backup", trigger_source="CRON_0035_UTC", fn=_inner)

    def run_battle_report_job(self, slot_label: str) -> dict[str, Any]:
        def _inner() -> tuple[str, str | None, dict[str, Any]]:
            pb = build_action_playbook(self.cfg, self.warehouse, self.ledger, latest_scan=self._last_scan)
            res = self.digest_reporter.send_battle_report(
                slot_label=slot_label,
                playbook=pb,
                reconcile_report=self.ledger.get_last_reconcile_report(),
                fx_status=get_fx_snapshot_status(self.cfg, self.ledger),
                funding_status=get_funding_archive_status(self.cfg.system.data_dir),
                force=False,
            )
            return "COMPLETED", None, {"slot": slot_label, "sent": bool(res.get("sent", False))}

        return self._execute_tracked_job(job_name="battle_report", trigger_source=slot_label, fn=_inner)

    def run_live_watch(self):
        """Read-only live supervision stays separate from paper trading and its scheduler locks."""
        try:
            result = watch_live_account(self.ledger, self.env_store)
        except Exception as exc:
            logger.error("实盘只读核对失败 (%s)", type(exc).__name__)
            result = {"status": "UNKNOWN"}
        if result["status"] not in {"NOT_CONFIGURED", "BUSY"}:
            self._live_watch = result
        elif result["status"] == "NOT_CONFIGURED":
            self._live_watch = {"status": "NOT_CONFIGURED"}
        return result

    def run_credit_auto(self):
        if not self.ledger.credit_enabled() or self.cfg.system.environment != "paper":
            return

        def run():
            return "COMPLETED", None, {"credit_status": CreditAuto(self.ledger).run()}

        return self._execute_tracked_job(job_name="credit_auto", trigger_source="AS01_SESSION", fn=run)

    def register_scheduled_jobs(self) -> BackgroundScheduler:
        """Register all production worker jobs on `self._scheduler` (explicitly testable without blocking)."""
        interval_min = int(self.ledger.get_webhook_config().get("scan_interval_minutes", 60))
        first = first_scan_after_restart(self.ledger, interval_min, datetime.now(timezone.utc))
        self._scheduler.add_job(
            self.run_scheduled_scan,
            "interval",
            minutes=max(5, interval_min),
            id="live_scan",
            next_run_time=first,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=120,
            replace_existing=True,
        )
        if self.cfg.markets[Market.A_SHARE].enabled and self.cfg.markets[Market.A_SHARE].universe.dynamic_full_market:
            self._scheduler.add_job(
                self.run_a_share_post_close,
                "cron",
                day_of_week="mon-fri",
                hour=15,
                minute=18,
                timezone="Asia/Shanghai",
                id="a_share_post_close_sync",
                replace_existing=True,
            )
        self._scheduler.add_job(
            self.run_live_watch,
            "interval",
            seconds=45,
            id="manual_live_watch",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(timezone.utc),
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.run_protection_watch_job,
            "interval",
            minutes=2,
            id="protect",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(timezone.utc),
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.run_funding_archive_job,
            "cron",
            hour=0,
            minute=15,
            timezone="UTC",
            id="archive_okx_funding",
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.run_fx_refresh_job,
            "cron",
            hour=0,
            minute=20,
            timezone="UTC",
            id="refresh_fx_rates",
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.run_backup_job,
            "cron",
            hour=0,
            minute=35,
            timezone="UTC",
            id="daily_encrypted_backup",
            replace_existing=True,
        )
        self._scheduler.add_job(
            lambda: self.run_battle_report_job("08:10 1Dutc收盘战报"),
            "cron",
            hour=8,
            minute=10,
            timezone="Asia/Shanghai",
            id="battle_report_0810",
            replace_existing=True,
        )
        self._scheduler.add_job(
            lambda: self.run_battle_report_job("15:25 A股收盘作战卡"),
            "cron",
            day_of_week="mon-fri",
            hour=15,
            minute=25,
            timezone="Asia/Shanghai",
            id="battle_report_1525",
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.run_credit_auto, "cron", day_of_week="mon-fri", hour="9-11,13-14",
            minute="1-56/5", timezone="Asia/Shanghai", id="credit_auto",
            max_instances=1, coalesce=True, replace_existing=True,
        )
        if os.environ.get("QUANT_POOLS74_SHADOW") == "1":
            from quant_system.live.pools74 import run_isolated

            self._scheduler.add_job(
                run_isolated, "interval", minutes=15, args=[self._config_path],
                id="pools74_shadow", max_instances=1, coalesce=True, replace_existing=True,
                next_run_time=datetime.now(timezone.utc) + timedelta(seconds=75),
            )
        self._scheduler.add_job(self.write_heartbeat, "interval", seconds=25, id="worker_heartbeat", replace_existing=True)
        return self._scheduler

    def serve_forever(self) -> None:
        if self.cfg.system.environment == "paper":
            try:
                enable_paper_markets(self.ledger, self.env_store.load_okx())
            except Exception as exc:
                logger.warning("未自动初始化模拟交易，请核对风险锁与模拟账户 (%s)", type(exc).__name__)
        self.register_scheduled_jobs()

        def _handle_sig(_signum: int, _frame: Any) -> None:
            self._stop_event.set()

        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)

        self.write_heartbeat("STARTING")
        self._ws_monitor.start()
        self._scheduler.start()
        threading.Thread(
            target=self.run_startup_recovery_job,
            name="worker-startup-recovery",
            daemon=True,
        ).start()
        threading.Thread(target=self.run_fx_refresh_job, name="worker-startup-fx", daemon=True).start()
        self.write_heartbeat("RUNNING")

        try:
            self._stop_event.wait()
        finally:
            self._ws_monitor.stop()
            self._scheduler.shutdown(wait=False)
            self.write_heartbeat("STOPPED")
