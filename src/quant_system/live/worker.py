"""Dedicated Background Worker Process (`quant-worker`) for Dual-Container Process Isolation.

Isolates time-critical operational jobs from the `quant-system` Web API & Research container:
- Every 2m: `run_protection_watch_job` exchange protection, reconcile & independent emergency reduction guard
- Authenticated OKX v5 Private WebSocket monitor (instant reconcile on fill / algo stop trigger)
- Scheduled market scans + `15:18` A-share post-close dynamic universe refresh & completion backfill
- Daily `00:15 UTC`: OKX historical funding-rate Parquet archival (defeats 93-day retention cliff)
- Daily `00:20 UTC`: Spot `USD/CNY` & `USDT/CNY` FX snapshot refresh
- Daily `00:35 UTC`: Encrypted full-state backup bundle (`ledger.db` + `shadow_ledger.db` + `okx_funding/`)
- Twice-daily trader battle reports (`08:10` CST 1Dutc close & `15:25` CST A-share post-close)
- Every 25s: Persists `worker_heartbeat` into `ledger.db` (`app_kv`) for Docker healthcheck & UI monitoring.
- Persists every job execution in `worker_job_runs` with `orders_delta`, `intents_delta`, and coalesced alerts (F32).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import signal
import socket
import threading
from typing import Any
import uuid

from apscheduler.schedulers.background import BackgroundScheduler
import pandas as pd

from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market, is_okx_swap_market
from quant_system.data.funding_archiver import archive_funding_rates, get_funding_archive_status
from quant_system.data.fx_service import get_fx_snapshot_status, refresh_fx_rates_snapshot
from quant_system.data.store import DataWarehouse
from quant_system.execution.okx_adapter import EnvSecretStore, OKXExecutionAdapter
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.okx_ws_monitor import OKXPrivateWSMonitor
from quant_system.execution.oms import PositionReconciler
from quant_system.live.daily_digest import DailyDigestReporter
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.operations import Operations
from quant_system.live.playbook import build_action_playbook
from quant_system.live.scan_jobs import ScanDrainActiveError, ScanJobCoordinator, ScanLeaseBusyError
from quant_system.live.scanner import LiveSignalScanner
from quant_system.live.watchdog import AlertLifecycleManager
from quant_system.ops.offsite_backup import create_encrypted_state_bundle

logger = logging.getLogger(__name__)
WORKER_HEARTBEAT_KEY = "worker_heartbeat"


def _external_alert_delivery_axis(ledger: PortfolioLedger) -> str:
    wh_cfg = ledger.get_webhook_config()
    if not wh_cfg.get("enabled"):
        return "DISABLED"
    try:
        with ledger._connect() as conn:
            row = conn.execute("SELECT 1 FROM alerts WHERE delivery_verified = 1 LIMIT 1").fetchone()
        return "VERIFIED" if row is not None else "UNVERIFIED_EXTERNAL"
    except Exception:
        return "UNVERIFIED_EXTERNAL"


def _protection_effective_axis(ledger: PortfolioLedger, max_age_seconds: float = 300.0) -> tuple[bool, str]:
    rec = ledger.get_last_reconcile_report()
    if not rec:
        return False, "NEVER_RECONCILED"
    st = str(rec.get("status") or "UNKNOWN")
    if st != "MATCHED":
        return False, st
    chk_s = str(rec.get("checked_at") or "").strip()
    if not chk_s:
        return False, "MISSING_TIMESTAMP"
    try:
        chk_dt = datetime.fromisoformat(chk_s.replace("Z", "+00:00"))
        if chk_dt.tzinfo is None:
            chk_dt = chk_dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - chk_dt).total_seconds()
        if 0 <= age <= max_age_seconds:
            return True, "FRESH_MATCHED"
        return False, f"STALE_RECONCILE ({age:.0f}s)"
    except Exception:
        return False, "INVALID_TIMESTAMP"


def read_worker_heartbeat(
    ledger: PortfolioLedger,
    *,
    max_age_seconds: float = 120.0,
    expected_config_hash: str | None = None,
    expected_commit: str | None = None,
    expected_markets: list[str] | None = None,
) -> dict[str, Any]:
    """Read-only check of dedicated `quant-worker` process, config identity, and business job completion (F32)."""
    try:
        with ledger._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = ?", (WORKER_HEARTBEAT_KEY,)).fetchone()
        if not row or not row[0]:
            return {
                "present": False,
                "healthy": False,
                "health_reason": "NOT_STARTED",
                "mode": "IN_PROCESS_OR_NOT_STARTED",
                "axes": {
                    "process_running": False,
                    "scan_jobs_healthy": False,
                    "protection_effective": False,
                    "external_alert_delivered": _external_alert_delivery_axis(ledger),
                },
            }
        payload = json.loads(row[0])
        hb_str = str(payload.get("heartbeat_at_utc") or "")
        hb_dt = datetime.fromisoformat(hb_str.replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - hb_dt).total_seconds()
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
        if expected_commit and expected_commit != "local" and hb_commit != expected_commit:
            commit_ok = False

        latest_jobs = ledger.latest_worker_job_status_map() if hasattr(ledger, "latest_worker_job_status_map") else {}
        failed_critical_jobs = sorted(
            j_name
            for j_name in ("protect", "live_scan", "a_share_post_close_sync")
            if latest_jobs.get(j_name, {}).get("status") == "FAILED"
        )
        scan_jobs_healthy = (
            latest_jobs.get("live_scan", {}).get("status") != "FAILED"
            and latest_jobs.get("a_share_post_close_sync", {}).get("status") != "FAILED"
        )
        protect_job_healthy = latest_jobs.get("protect", {}).get("status") != "FAILED"
        prot_eff, prot_reason = _protection_effective_axis(ledger)
        ext_axis = _external_alert_delivery_axis(ledger)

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

        healthy = process_running and config_ok and commit_ok and protect_job_healthy and scan_jobs_healthy
        return {
            "present": True,
            "healthy": healthy,
            "health_reason": "OK" if healthy else "; ".join(reasons),
            "age_seconds": round(age, 1),
            "axes": {
                "process_running": process_running,
                "scan_jobs_healthy": scan_jobs_healthy,
                "protection_effective": prot_eff,
                "protection_reason": prot_reason,
                "external_alert_delivered": ext_axis,
            },
            "failed_critical_jobs": failed_critical_jobs,
            "latest_jobs": latest_jobs,
            **payload,
        }
    except Exception as exc:
        return {"present": False, "healthy": False, "health_reason": f"ERROR: {exc}", "error": str(exc)}


class QuantBackgroundWorker:
    """Standalone background daemon isolating trading protection & scheduled jobs from Web/Research CPU."""

    def __init__(self, config_path: str | Path | None = None, env_path: str | Path | None = None) -> None:
        self.cfg: AppConfig = load_config(config_path)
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
        self._stop_event = threading.Event()
        self._last_scan: dict[str, Any] | None = None
        self._ws_monitor = OKXPrivateWSMonitor(
            creds_loader=self.env_store.load_okx,
            on_private_event=self._on_okx_ws_event,
        )
        self._scheduler = BackgroundScheduler()

    def _make_adapter(self, creds: Any) -> OKXExecutionAdapter:
        return OKXExecutionAdapter(creds)

    def _on_okx_ws_event(self, channel: str, _msg: dict[str, Any]) -> None:
        """Triggered immediately on OKX private WebSocket order/algo/position push."""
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
            "deployment_commit": self.deploy_commit,
            "rule_version": ident["rule_version"],
            "config_hash": ident["config_hash"],
            "strategy_params_hash": ident["strategy_params_hash"],
            "app_ops_hash": ident["app_ops_hash"],
            "enabled_markets": ident["enabled_markets"],
            "heartbeat_at_utc": now_iso,
            "ws_monitor": self._ws_monitor.status(),
            "ops_summary": self.ops.summary(),
        }
        with self.ledger._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES (?, ?, ?)",
                (WORKER_HEARTBEAT_KEY, json.dumps(payload, ensure_ascii=False), now_iso),
            )
        return payload

    def _execute_tracked_job(
        self,
        *,
        job_name: str,
        trigger_source: str,
        fn: Callable[[], tuple[str, str | None, dict[str, Any]]],
    ) -> dict[str, Any]:
        run_id = f"wjr_{job_name}_{uuid.uuid4().hex[:12]}"
        started_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        o_before, i_before = self.ledger.count_oms_orders_and_intents()
        fault_key = f"WORKER_JOB_FAIL:{job_name}"
        try:
            status, attempt_id, detail = fn()
            finished_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            o_after, i_after = self.ledger.count_oms_orders_and_intents()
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
                config_hash=self.cfg.config_hash(),
                deployment_commit=self.deploy_commit,
                detail=detail,
            )
            if status in {"COMPLETED", "DEGRADED", "SKIPPED_LEASE_BUSY"}:
                self.alerts.record_recovery(fault_key=fault_key)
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
                config_hash=self.cfg.config_hash(),
                deployment_commit=self.deploy_commit,
            )
            self.alerts.report_fault(
                fault_key=fault_key,
                market="GLOBAL",
                symbol=job_name.upper(),
                alert_type="WORKER_JOB_FAILED",
                severity="CRITICAL" if job_name in {"protect", "emergency_reduction"} else "HIGH",
                title=f"Worker 后台任务异常 ({job_name})",
                message=f"任务 `{job_name}` ({trigger_source}) 执行失败: `{err_msg[:240]}`",
            )
            logger.warning("Worker job %s (%s) failed: %s", job_name, trigger_source, err_msg)
            return rec

    def run_emergency_and_reduction_guard(self, *, push_webhooks: bool | None = None) -> dict[str, Any] | None:
        """F31: Independent emergency de-risking guard.

        Decoupled from `ops.scan` and `SAFE_MODE_VERSION_MISMATCH`: executes immediately whenever
        account-level `EMERGENCY_FLATTEN` or per-market `EMERGENCY_FLATTEN_MARKET` is active,
        even if a scan lease is busy, draining, timed out, or in migration safe mode!
        """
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
            return st, None, {"monitor": self.ops.monitor, "emergency_result": emerg}

        return self._execute_tracked_job(job_name="protect", trigger_source="INTERVAL_2M", fn=_inner)

    def run_startup_recovery_job(self) -> dict[str, Any]:
        def _inner() -> tuple[str, str | None, dict[str, Any]]:
            self.run_emergency_and_reduction_guard()
            res = self.scan_coordinator.recover_on_startup(refresh=True, push_webhooks=False)
            if res.get("scan_result"):
                self._last_scan = res["scan_result"]
            st = "COMPLETED" if res.get("status") in {"NO_GAPS", "RECOVERED", "COMPLETED", None} else "DEGRADED"
            return st, None, {
                "recovery_status": res.get("status"),
                "recovered_markets": res.get("recovered_markets", []),
            }

        return self._execute_tracked_job(job_name="startup_recovery", trigger_source="STARTUP", fn=_inner)

    def run_scheduled_scan(self, trigger_type: str = "SCHEDULED") -> dict[str, Any]:
        wh = self.ledger.get_webhook_config()

        def _inner() -> tuple[str, str | None, dict[str, Any]]:
            # F31: Always service emergency flatten BEFORE attempting scan lease!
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
            except (BlockingIOError, ScanLeaseBusyError, ScanDrainActiveError) as busy_exc:
                lease_skipped = True
                return "SKIPPED_LEASE_BUSY", None, {
                    "reason": type(busy_exc).__name__,
                    "pre_emergency": pre_emerg.get("status") if pre_emerg else None,
                }
            finally:
                # F31: Even if scan triggered a halt or raised an error, run emergency de-risking immediately!
                post_emerg = self.run_emergency_and_reduction_guard(push_webhooks=bool(wh.get("enabled", True)))

            auto_res: dict[str, Any] | None = None
            if not lease_skipped and scan_res and not scan_res.get("recovery_only"):
                auto_cfg = self.ledger.get_okx_auto_config()
                creds = self.env_store.load_okx()
                if auto_cfg.get("enabled") and creds.simulated and creds.is_configured:
                    if not self.ledger.get_safe_mode().get("safe_mode") and not self.ledger.get_kill_switch().get("active"):
                        with self.ops.execution:
                            trader = OKXDemoAutoTrader(
                                self.cfg, self.warehouse, self.ledger, self.scanner, self._make_adapter(creds)
                            )
                            auto_res = trader.run_cycle(scan_result=scan_res, push_webhooks=bool(wh.get("enabled", True)))

            job_ids = scan_res.get("job_ids", {}) if isinstance(scan_res, dict) else {}
            att_ids = scan_res.get("attempt_ids", {}) if isinstance(scan_res, dict) else {}
            first_att = next(iter(att_ids.values()), None) if isinstance(att_ids, dict) and att_ids else None
            has_gaps = bool(scan_res and scan_res.get("data_gaps"))
            return (
                "DEGRADED" if has_gaps else "COMPLETED",
                first_att,
                {
                    "job_ids": job_ids,
                    "attempt_ids": att_ids,
                    "data_gaps_count": len((scan_res or {}).get("data_gaps", [])),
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
            if a_win is not None:
                _, a_close = a_win
                recent_a = self.ledger.list_scan_jobs(market=Market.A_SHARE.value, limit=3)
                match_a = next((j for j in recent_a if j["target_close_date"] == a_close), None)
                if match_a is not None:
                    if match_a.get("is_complete_coverage") and match_a.get("status") == "COMPLETED":
                        already_completed = True
                    else:
                        has_pre_refresh = True
            if already_completed:
                return "COMPLETED", None, {"branch": "ALREADY_COMPLETED_PRESERVED", "sync_status": sync_res.get("status")}
            if has_pre_refresh:
                rec_res = self.scan_coordinator.recover_on_startup(refresh=True, push_webhooks=False)
                return "COMPLETED", None, {
                    "branch": "RECOVERY_BACKFILL_ZERO_ORDER",
                    "recovered_markets": rec_res.get("recovered_markets", []),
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
            res = create_encrypted_state_bundle(data_dir=self.cfg.system.data_dir)
            return "COMPLETED", None, {"bundle_path": res.get("bundle_path"), "sha256": res.get("sha256")}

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

    def register_scheduled_jobs(self) -> BackgroundScheduler:
        """Register all production worker jobs on `self._scheduler` (explicitly testable without blocking)."""
        interval_min = int(self.ledger.get_webhook_config().get("scan_interval_minutes", 60))
        self._scheduler.add_job(self.run_scheduled_scan, "interval", minutes=max(5, interval_min), id="live_scan", replace_existing=True)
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
        self._scheduler.add_job(self.write_heartbeat, "interval", seconds=25, id="worker_heartbeat", replace_existing=True)
        return self._scheduler

    def serve_forever(self) -> None:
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
