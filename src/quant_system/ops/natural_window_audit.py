"""Read-only A-Share Natural Refresh & Frozen Snapshot Zero-Diff Replay Verifier (T30, T34, T38, T43).

Verifies without mutating `ledger.db` or `shadow_ledger.db`:
1. A-share post-close dynamic universe refresh provenance:
   - Real upstream cross-section trade date & benchmark/sample date probe (`F26`)
   - Pagination completeness, expected vs fetched count, failed pages & duplicate page count (`F25`)
   - Raw vs eligible candidate counts & filter breakdown
   - Preserves `DEGRADED` status on `A_SHARE` scan job whenever authoritative refresh is incomplete
2. Independent isolated replay of all current-config (`config_hash`) frozen parity snapshots:
   - Verifies SHA-256 input digest, per-symbol zero-diff (`compared_rows`, `missing_rows`, `diff_count == 0`)
   - Confirms recovery scans produced `orders_delta == 0` and `intents_delta == 0`
   - Gates `all_enabled_markets_g1_ready = True` strictly on ALL enabled markets passing under identical `config_hash`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import tempfile
from typing import Any

from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market
from quant_system.data.a_share_universe import (
    AShareUniverseManager,
    load_authoritative_a_share_universe_for_date,
)
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.shadow_runner import make_batch_id, replay_frozen_window_snapshot


def audit_natural_windows_and_ashare_refresh(
    *,
    config_path: str | Path | None = None,
    cfg: AppConfig | None = None,
    data_dir: str | Path | None = None,
    target_ashare_date: str | None = None,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    app_cfg = cfg or load_config(config_path)
    d_dir = Path(data_dir or app_cfg.system.data_dir)
    ledger_path = d_dir / "ledger.db"
    shadow_path = d_dir / "shadow_ledger.db"
    ledger = PortfolioLedger(ledger_path, app_cfg)
    mgr = AShareUniverseManager(app_cfg, d_dir)

    # 1. Inspect A-share universe manifest & target-date readiness
    a_status = mgr.get_status()
    manifest_path = d_dir / "a_share_universe" / "universe_manifest.json"
    raw_manifest: dict[str, Any] = {}
    if manifest_path.exists():
        try:
            raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            raw_manifest = {}

    latest_a_jobs = ledger.list_scan_jobs(market=Market.A_SHARE.value, limit=3)
    inferred_a_date = (
        target_ashare_date
        or (latest_a_jobs[0]["target_close_date"] if latest_a_jobs else None)
        or a_status.get("trade_date")
        or ""
    )
    auth_check = (
        load_authoritative_a_share_universe_for_date(d_dir, str(inferred_a_date))
        if inferred_a_date
        else {"ready": False, "reason": "NO_TARGET_DATE"}
    )
    upstream = raw_manifest.get("upstream_integrity") or {}
    date_probe = raw_manifest.get("date_probe") or upstream.get("date_probe") or {}
    latest_a_job = next(
        (j for j in latest_a_jobs if j.get("target_close_date") == inferred_a_date),
        latest_a_jobs[0] if latest_a_jobs else None,
    )
    a_job_status = str((latest_a_job or {}).get("status") or "MISSING")
    a_job_complete = bool((latest_a_job or {}).get("is_complete_coverage"))

    ashare_audit = {
        "target_close_date": inferred_a_date,
        "manifest_trade_date": raw_manifest.get("trade_date") or a_status.get("trade_date"),
        "manifest_updated_at": raw_manifest.get("updated_at") or a_status.get("updated_at"),
        "authoritative_ready": bool(auth_check.get("ready")),
        "authoritative_reason": str(auth_check.get("reason") or ""),
        "pagination_complete": bool(upstream.get("pagination_complete", False)),
        "expected_total_rows": upstream.get("expected_total"),
        "fetched_total_rows": upstream.get("fetched_rows", raw_manifest.get("total_raw") or a_status.get("total_raw")),
        "failed_pages_count": len(upstream.get("failed_pages") or [])
        if isinstance(upstream.get("failed_pages"), list)
        else int(upstream.get("failed_pages_count") or 0),
        "duplicate_pages_count": int(upstream.get("duplicate_pages_count") or 0),
        "date_probe_verified": bool(upstream.get("date_probe_verified", date_probe.get("verified", False))),
        "date_probe_detail": date_probe,
        "total_raw_candidates": raw_manifest.get("total_raw") or a_status.get("total_raw") or 0,
        "eligible_candidates": raw_manifest.get("eligible_count") or a_status.get("eligible_count") or 0,
        "filter_stats": raw_manifest.get("filter_stats") or a_status.get("filter_stats") or {},
        "scan_job_id": (latest_a_job or {}).get("job_id"),
        "scan_job_status": a_job_status,
        "scan_job_complete_coverage": a_job_complete,
        "scan_job_end_reason": (latest_a_job or {}).get("end_reason"),
        "incomplete_preserved_as_degraded": (
            True if auth_check.get("ready") else (a_job_status != "COMPLETED" and not a_job_complete)
        ),
    }

    # 2. Replay all current-config frozen snapshots in an isolated temporary shadow DB (0 side effects)
    cfg_hash = app_cfg.config_hash()
    batch_key = make_batch_id(app_cfg.system.environment, app_cfg.framework.rule_version, cfg_hash).replace(":", "_")
    snap_dir_batch = d_dir / "shadow_snapshots" / batch_key
    snap_dirs = (
        sorted(p.parent for p in snap_dir_batch.rglob("snapshot_meta.json"))
        if snap_dir_batch.exists()
        else []
    )

    replays: list[dict[str, Any]] = []
    verified_markets: set[str] = set()
    with tempfile.TemporaryDirectory() as td:
        tmp_shadow = Path(td) / "shadow_ledger.db"
        if shadow_path.exists():
            shutil.copy2(shadow_path, tmp_shadow)
        for sp in snap_dirs:
            meta = json.loads((sp / "snapshot_meta.json").read_text(encoding="utf-8"))
            rep = replay_frozen_window_snapshot(
                snapshot_dir=sp,
                shadow_db_path=tmp_shadow,
                ledger_db_path=ledger_path if ledger_path.exists() else None,
                data_dir=d_dir,
            )
            diff_list = rep.get("diffs") or []
            ok_zero = rep.get("status") == "VERIFIED_ZERO_DIFF" and len(diff_list) == 0 and int(rep.get("missing_rows") or 0) == 0
            mkt_str = str(meta.get("market") or "")
            if ok_zero:
                verified_markets.add(mkt_str)
            replays.append(
                {
                    "market": mkt_str,
                    "target_close_date": meta.get("target_close_date"),
                    "job_id": meta.get("job_id"),
                    "attempt_id": meta.get("attempt_id"),
                    "recovery_only": bool(meta.get("recovery_only")),
                    "input_sha256": meta.get("input_sha256"),
                    "replay_status": rep.get("status"),
                    "compared_rows": int(rep.get("compared_rows") or 0),
                    "missing_rows": int(rep.get("missing_rows") or 0),
                    "diff_count": len(diff_list),
                    "zero_diff_verified": ok_zero,
                }
            )

    # 3. Verify recovery worker jobs emitted 0 orders and 0 intents
    wjr_rows = ledger.list_worker_job_runs(limit=50)
    recovery_runs = [
        r
        for r in wjr_rows
        if r.get("config_hash") == cfg_hash
        and (
            r.get("job_name") == "startup_recovery"
            or (r.get("job_name") == "a_share_post_close_sync" and (r.get("detail") or {}).get("branch") == "RECOVERY_BACKFILL_ZERO_ORDER")
        )
    ]
    rec_orders_delta = sum(abs(int(r.get("orders_delta") or 0)) for r in recovery_runs)
    rec_intents_delta = sum(abs(int(r.get("intents_delta") or 0)) for r in recovery_runs)

    enabled_mkts = sorted(app_cfg.enabled_markets_list())
    missing_g1_mkts = sorted(set(enabled_mkts) - verified_markets)
    all_g1_ready = (
        len(missing_g1_mkts) == 0
        and rec_orders_delta == 0
        and rec_intents_delta == 0
        and (Market.A_SHARE.value not in enabled_mkts or ashare_audit["authoritative_ready"])
    )

    report = {
        "audited_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config_identity": app_cfg.config_identity(),
        "ashare_natural_refresh_audit": ashare_audit,
        "snapshot_replays_count": len(replays),
        "snapshot_replays": replays,
        "verified_zero_diff_markets": sorted(verified_markets),
        "missing_g1_markets": missing_g1_mkts,
        "recovery_runs_checked": len(recovery_runs),
        "recovery_orders_delta": rec_orders_delta,
        "recovery_intents_delta": rec_intents_delta,
        "recovery_zero_order_verified": (rec_orders_delta == 0 and rec_intents_delta == 0),
        "all_enabled_markets_g1_ready": all_g1_ready,
    }
    if out_path is not None:
        op = Path(out_path)
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report
