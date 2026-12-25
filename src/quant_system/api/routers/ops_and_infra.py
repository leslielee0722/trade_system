"""FastAPI Router: Infrastructure Status (Worker Heartbeat, Funding Archiver, FX Sync, Encrypted Backup, US Cash Broker)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter

from quant_system.core.config import AppConfig
from quant_system.data.funding_archiver import archive_funding_rates, configured_okx_inst_ids, get_funding_archive_status
from quant_system.data.fx_service import get_fx_snapshot_status, refresh_fx_rates_snapshot
from quant_system.execution.okx_adapter import EnvSecretStore
from quant_system.execution.us_broker_adapter import load_alpaca_credentials
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.worker import read_worker_heartbeat
from quant_system.ops.offsite_backup import get_backup_status


def build_ops_and_infra_router(
    *,
    cfg: AppConfig,
    ledger: PortfolioLedger,
    env_store: EnvSecretStore,
    in_process_scheduler_enabled: bool,
) -> APIRouter:
    router = APIRouter(tags=["ops-and-infra"])

    @router.get("/api/ops/worker-status")
    def get_worker_status() -> dict[str, Any]:
        hb = read_worker_heartbeat(
            ledger,
            expected_config_hash=cfg.config_hash(),
            expected_markets=cfg.enabled_markets_list(),
        )
        return {
            "architecture_mode": "DUAL_CONTAINER_WORKER" if not in_process_scheduler_enabled else "SINGLE_PROCESS_COMBINED",
            "web_in_process_scheduler": in_process_scheduler_enabled,
            "config_identity": cfg.config_identity(),
            "dedicated_worker": hb,
            "recent_job_runs": ledger.list_worker_job_runs(limit=20) if hasattr(ledger, "list_worker_job_runs") else [],
        }

    @router.get("/api/ops/funding-status")
    def get_funding_status() -> dict[str, Any]:
        return get_funding_archive_status(cfg.system.data_dir)

    @router.post("/api/ops/funding-archive")
    def trigger_funding_archive() -> dict[str, Any]:
        creds = env_store.load_okx()
        out_dir = Path(cfg.system.data_dir) / "okx_funding"
        res = archive_funding_rates(
            out_dir=out_dir,
            inst_ids=configured_okx_inst_ids(cfg),
            proxy_url=creds.proxy_url or None,
        )
        return {
            "archived_at_utc": res["archived_at_utc"],
            "contract_count": res["contract_count"],
            "archived_contracts": len(res["contracts"]),
            "error_count": len(res["errors"]),
        }

    @router.get("/api/ops/fx-status")
    def get_fx_status() -> dict[str, Any]:
        return get_fx_snapshot_status(cfg, ledger)

    @router.post("/api/ops/fx-refresh")
    def trigger_fx_refresh() -> dict[str, Any]:
        creds = env_store.load_okx()
        return refresh_fx_rates_snapshot(ledger, cfg, proxy_url=creds.proxy_url or None)

    @router.get("/api/ops/backup-status")
    def get_encrypted_backup_status() -> dict[str, Any]:
        status = get_backup_status(verify_checksum=True)
        status["encryption_configured"] = status["encryption_configured"] or bool(
            env_store._read_map().get("QUANT_BACKUP_FERNET_KEY")
        )
        runs = ledger.list_worker_job_runs(job_name="daily_encrypted_backup", limit=1)
        status["last_job_status"] = runs[0]["status"] if runs else None
        status["credit_account_present"] = (Path(cfg.system.data_dir) / "credit_paper/data/state.json").is_file()
        return status

    @router.get("/api/brokers/us-cash/status")
    def get_us_cash_broker_status() -> dict[str, Any]:
        return load_alpaca_credentials(env_store.env_path).masked_summary()

    return router
