"""Dedicated Background Worker Process (`quant-worker`) for Dual-Container Process Isolation.

Isolates time-critical operational jobs from the `quant-system` Web API & Research container:
- Every 2m: `ops.watch` exchange protection & reconcile check
- Authenticated OKX v5 Private WebSocket monitor (instant reconcile on fill / algo stop trigger)
- Scheduled market scans + `15:18` A-share post-close dynamic universe refresh & completion backfill
- Daily `00:15 UTC`: OKX historical funding-rate Parquet archival (defeats 93-day retention cliff)
- Daily `00:20 UTC`: Spot `USD/CNY` & `USDT/CNY` FX snapshot refresh
- Daily `00:35 UTC`: Encrypted full-state backup bundle (`ledger.db` + `shadow_ledger.db` + `okx_funding/`)
- Twice-daily trader battle reports (`08:10` CST 1Dutc close & `15:25` CST A-share post-close)
- Every 25s: Persists `worker_heartbeat` into `ledger.db` (`app_kv`) for Docker healthcheck & UI monitoring.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import signal
import socket
import threading
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
import pandas as pd

from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market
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
from quant_system.ops.offsite_backup import create_encrypted_state_bundle

logger = logging.getLogger(__name__)
WORKER_HEARTBEAT_KEY = "worker_heartbeat"


def read_worker_heartbeat(ledger: PortfolioLedger, *, max_age_seconds: float = 120.0) -> dict[str, Any]:
    """Read-only check of dedicated `quant-worker` heartbeat freshness."""
    try:
        with ledger._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = ?", (WORKER_HEARTBEAT_KEY,)).fetchone()
        if not row or not row[0]:
            return {"present": False, "healthy": False, "mode": "IN_PROCESS_OR_NOT_STARTED"}
        payload = json.loads(row[0])
        hb_str = str(payload.get("heartbeat_at_utc") or "")
        hb_dt = datetime.fromisoformat(hb_str.replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - hb_dt).total_seconds()
        return {
            "present": True,
            "healthy": 0 <= age <= max_age_seconds,
            "age_seconds": round(age, 1),
            **payload,
        }
    except Exception as exc:
        return {"present": False, "healthy": False, "error": str(exc)}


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
        self.deploy_commit = (os.environ.get("DEPLOYMENT_COMMIT") or "local").strip()
        self._stop_event = threading.Event()
        self._last_scan: dict[str, Any] | None = None
        self._ws_monitor = OKXPrivateWSMonitor(
            creds_loader=self.env_store.load_okx,
            on_private_event=self._on_okx_ws_event,
        )
        self._scheduler = BackgroundScheduler()

    def _on_okx_ws_event(self, channel: str, _msg: dict[str, Any]) -> None:
        """Triggered immediately on OKX private WebSocket order/algo/position push."""
        try:
            creds = self.env_store.load_okx()
            if creds.is_configured and self.cfg.system.environment != "research":
                adapter = OKXExecutionAdapter(creds)
                PositionReconciler(self.cfg, self.ledger, adapter).reconcile(push_wechat=True)
        except Exception as exc:
            logger.warning("WS-triggered immediate reconcile failed (%s): %s", channel, exc)

    def write_heartbeat(self, status: str = "RUNNING") -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {
            "status": status,
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
            "deployment_commit": self.deploy_commit,
            "rule_version": self.cfg.framework.rule_version,
            "config_hash": self.cfg.config_hash(),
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

    def run_scheduled_scan(self, trigger_type: str = "SCHEDULED") -> None:
        wh = self.ledger.get_webhook_config()
        try:
            scan_res = self.ops.scan(
                self.scan_coordinator.run_scan,
                trigger_type=trigger_type,
                recovery_only=False,
                refresh=True,
                push_webhooks=bool(wh.get("enabled", False)),
            )
            self._last_scan = scan_res
            auto_cfg = self.ledger.get_okx_auto_config()
            creds = self.env_store.load_okx()
            ks = self.ledger.get_kill_switch()
            need_flatten = ks.get("active") and ks.get("mode") == "EMERGENCY_FLATTEN"
            if (auto_cfg.get("enabled") or need_flatten) and creds.simulated and creds.is_configured:
                with self.ops.execution:
                    trader = OKXDemoAutoTrader(
                        self.cfg, self.warehouse, self.ledger, self.scanner, OKXExecutionAdapter(creds)
                    )
                    trader.run_cycle(scan_result=scan_res, push_webhooks=bool(wh.get("enabled", True)))
        except (BlockingIOError, ScanLeaseBusyError, ScanDrainActiveError):
            pass
        except Exception as exc:
            logger.warning("Worker scheduled scan failed: %s", exc)

    def run_a_share_post_close(self) -> None:
        try:
            sync_res = self.scanner.a_share_universe.refresh_and_sync(force_full_history=False)
            if sync_res.get("status") != "COMPLETED":
                logger.warning("Worker A-share post-close refresh incomplete: %s", sync_res.get("status"))
                return
            now_utc = pd.Timestamp.now(tz="UTC")
            expected_wins, _ = self.scan_coordinator.expected_windows_with_status(now_utc)
            a_win = expected_wins.get(Market.A_SHARE)
            has_pre_refresh = False
            if a_win is not None:
                _, a_close = a_win
                recent_a = self.ledger.list_scan_jobs(market=Market.A_SHARE.value, limit=3)
                match_a = next((j for j in recent_a if j["target_close_date"] == a_close), None)
                if match_a is not None and not match_a.get("is_complete_coverage"):
                    has_pre_refresh = True
            if has_pre_refresh:
                self.scan_coordinator.recover_on_startup(refresh=True, push_webhooks=False)
            else:
                self.run_scheduled_scan(trigger_type="POST_CLOSE")
        except Exception as exc:
            logger.warning("Worker A-share post-close sync failed: %s", exc)

    def run_funding_archive_job(self) -> dict[str, Any]:
        creds = self.env_store.load_okx()
        out_dir = Path(self.cfg.system.data_dir) / "okx_funding"
        return archive_funding_rates(
            out_dir=out_dir,
            inst_ids=[
                f"{sym.split('/')[0]}-USDT-SWAP"
                for m in (Market.BTC, Market.COMMODITY, Market.US_STOCK)
                if m in self.cfg.markets
                for sym in self.cfg.markets[m].universe.all_symbols
            ],
            proxy_url=creds.proxy_url or None,
        )

    def run_fx_refresh_job(self) -> dict[str, Any]:
        creds = self.env_store.load_okx()
        return refresh_fx_rates_snapshot(self.ledger, self.cfg, proxy_url=creds.proxy_url or None)

    def run_backup_job(self) -> dict[str, Any]:
        return create_encrypted_state_bundle(data_dir=self.cfg.system.data_dir)

    def run_battle_report_job(self, slot_label: str) -> None:
        try:
            pb = build_action_playbook(self.cfg, self.warehouse, self.ledger, latest_scan=self._last_scan)
            self.digest_reporter.send_battle_report(
                slot_label=slot_label,
                playbook=pb,
                reconcile_report=self.ledger.get_last_reconcile_report(),
                fx_status=get_fx_snapshot_status(self.cfg, self.ledger),
                funding_status=get_funding_archive_status(self.cfg.system.data_dir),
                force=False,
            )
        except Exception as exc:
            logger.warning("Battle report (%s) failed: %s", slot_label, exc)

    def serve_forever(self) -> None:
        interval_min = int(self.ledger.get_webhook_config().get("scan_interval_minutes", 60))
        self._scheduler.add_job(self.run_scheduled_scan, "interval", minutes=max(5, interval_min), id="live_scan")
        if self.cfg.markets[Market.A_SHARE].enabled and self.cfg.markets[Market.A_SHARE].universe.dynamic_full_market:
            self._scheduler.add_job(
                self.run_a_share_post_close,
                "cron",
                day_of_week="mon-fri",
                hour=15,
                minute=18,
                timezone="Asia/Shanghai",
                id="a_share_post_close_sync",
            )
        self._scheduler.add_job(
            self.ops.watch,
            "interval",
            minutes=2,
            id="protect",
            max_instances=1,
            coalesce=True,
            next_run_time=datetime.now(timezone.utc),
        )
        self._scheduler.add_job(
            self.run_funding_archive_job,
            "cron",
            hour=0,
            minute=15,
            timezone="UTC",
            id="archive_okx_funding",
        )
        self._scheduler.add_job(
            self.run_fx_refresh_job,
            "cron",
            hour=0,
            minute=20,
            timezone="UTC",
            id="refresh_fx_rates",
        )
        self._scheduler.add_job(
            self.run_backup_job,
            "cron",
            hour=0,
            minute=35,
            timezone="UTC",
            id="daily_encrypted_backup",
        )
        self._scheduler.add_job(
            lambda: self.run_battle_report_job("08:10 1Dutc收盘战报"),
            "cron",
            hour=8,
            minute=10,
            timezone="Asia/Shanghai",
            id="battle_report_0810",
        )
        self._scheduler.add_job(
            lambda: self.run_battle_report_job("15:25 A股收盘作战卡"),
            "cron",
            day_of_week="mon-fri",
            hour=15,
            minute=25,
            timezone="Asia/Shanghai",
            id="battle_report_1525",
        )
        self._scheduler.add_job(self.write_heartbeat, "interval", seconds=25, id="worker_heartbeat")

        def _handle_sig(_signum: int, _frame: Any) -> None:
            self._stop_event.set()

        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)

        self.write_heartbeat("STARTING")
        self._ws_monitor.start()
        self._scheduler.start()
        threading.Thread(
            target=lambda: self.scan_coordinator.recover_on_startup(refresh=True, push_webhooks=False),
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
