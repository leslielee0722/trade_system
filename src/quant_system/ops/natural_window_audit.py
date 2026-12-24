"""Read-Only A-Share Natural Refresh & Linked Recovery Evidence Verifier (F35 · T30, T34, T35, T38).

Strictly read-only (`sqlite3` `mode=ro`, never creating or mutating `ledger.db` or `shadow_ledger.db`):
1. Directly reuses `load_authoritative_a_share_universe_for_date` for the target trading date and reads
   unified `a_share/universe_snapshots/<trade_date>/universe_manifest.json` fields (`source_total`,
   `pagination_complete`, `date_verified`, `cross_section_trade_date`, `benchmark_trade_date`,
   `failed_pages`, `duplicate_pages`, `dedup_stats`, `filter_stats`). Missing fields stay `None` (UNKNOWN).
2. Links expected per-market trading windows (`market_clock.try_latest_bar`), `scan_jobs`, `scan_attempts`
   (separating first/scheduled scans vs read-only recovery backfills), frozen snapshots, and `worker_job_runs`
   by `(market, expected_close_date, config_hash, rule_version, job_id, attempt_id)`.
3. Rejects missing ledgers (never initializing an empty DB), prior-date passes when current expected date
   failed/missing, zero-row replays (`compared_rows <= 0`), unlinked recovery attempts (`INSUFFICIENT_EVIDENCE`),
   and any non-zero order or intent delta. Reports `NOT_APPLICABLE` when no recovery attempt was needed/used.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import Any

import pandas as pd

from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.a_share_universe import load_authoritative_a_share_universe_for_date
from quant_system.live.market_clock import try_latest_bar
from quant_system.live.shadow_runner import make_batch_id, replay_frozen_window_snapshot


def _exec_tf(cfg: AppConfig, market: Market) -> Timeframe:
    raw = cfg.framework.execution_timeframes.get(market.value, "1D").upper()
    return Timeframe.H4 if raw == "4H" else Timeframe.D1


def _resolve_expected_windows(
    cfg: AppConfig,
    as_of: pd.Timestamp | str | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    if as_of is None:
        now_utc = pd.Timestamp.now(tz="UTC")
    else:
        ts = pd.Timestamp(as_of)
        now_utc = ts.tz_convert("UTC") if ts.tzinfo else ts.tz_localize("UTC")
    expected: dict[str, str] = {}
    calendar_errors: dict[str, str] = {}
    for m, mc in sorted(cfg.markets.items(), key=lambda kv: kv[0].value):
        if not mc.enabled:
            continue
        tf = _exec_tf(cfg, m)
        bar_ts, cal_err = try_latest_bar(m, tf, now_utc)
        if cal_err is not None or bar_ts is None:
            calendar_errors[m.value] = str(cal_err or "CALENDAR_UNAVAILABLE")
            continue
        expected[m.value] = str(bar_ts.date()) if tf == Timeframe.D1 else bar_ts.isoformat()
    return expected, calendar_errors


def _open_ro_sqlite(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _read_ledger_readonly_tables(
    ledger_path: Path,
    *,
    cfg_hash: str,
    rule_version: str,
) -> dict[str, Any]:
    with closing(_open_ro_sqlite(ledger_path)) as conn:
        tbls = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        jobs_by_mkt_date: dict[tuple[str, str], dict[str, Any]] = {}
        latest_job_by_mkt: dict[str, dict[str, Any]] = {}
        attempts_by_job: dict[str, list[dict[str, Any]]] = {}
        worker_runs: list[dict[str, Any]] = []
        orders_rows: list[dict[str, Any]] = []
        intents_rows: list[dict[str, Any]] = []

        if "scan_attempts" in tbls:
            for r in conn.execute("SELECT * FROM scan_attempts ORDER BY attempt_no ASC, started_at ASC").fetchall():
                d = dict(r)
                d["recovery_only"] = bool(int(d.get("recovery_only") or 0))
                d["summary"] = json.loads(d.pop("summary_json", "{}") or "{}")
                attempts_by_job.setdefault(str(d["job_id"]), []).append(d)

        if "scan_jobs" in tbls:
            for r in conn.execute(
                "SELECT * FROM scan_jobs ORDER BY target_close_date DESC, updated_at DESC"
            ).fetchall():
                d = dict(r)
                d["is_complete_coverage"] = bool(int(d.get("is_complete_coverage") or 0))
                d["recovery_only"] = bool(int(d.get("recovery_only") or 0))
                d["universe_known"] = bool(int(d.get("universe_known") or 0))
                d["universe_refresh_ready"] = bool(int(d.get("universe_refresh_ready", 1)))
                d["summary"] = json.loads(d.pop("summary_json", "{}") or "{}")
                d["attempts"] = attempts_by_job.get(str(d["job_id"]), [])
                key = (str(d["market"]), str(d["target_close_date"]))
                if key not in jobs_by_mkt_date:
                    jobs_by_mkt_date[key] = d
                if str(d["market"]) not in latest_job_by_mkt:
                    latest_job_by_mkt[str(d["market"])] = d

        if "worker_job_runs" in tbls:
            for r in conn.execute(
                """
                SELECT * FROM worker_job_runs
                WHERE config_hash = ? AND (rule_version = ? OR rule_version IS NULL OR rule_version = '')
                ORDER BY started_at_utc ASC, rowid ASC
                """,
                (cfg_hash, rule_version),
            ).fetchall():
                d = dict(r)
                d["detail"] = json.loads(d.pop("detail_json", "{}") or "{}")
                d["resolved"] = bool(int(d.get("resolved", 1)))
                worker_runs.append(d)

        if "oms_orders" in tbls:
            orders_rows = [
                dict(r)
                for r in conn.execute("SELECT cl_ord_id, market, created_at, source, state FROM oms_orders").fetchall()
            ]
        if "strategy_intents" in tbls:
            intents_rows = [
                dict(r)
                for r in conn.execute("SELECT * FROM strategy_intents").fetchall()
            ]

    return {
        "jobs_by_mkt_date": jobs_by_mkt_date,
        "latest_job_by_mkt": latest_job_by_mkt,
        "worker_runs": worker_runs,
        "orders_rows": orders_rows,
        "intents_rows": intents_rows,
    }


def _build_ashare_manifest_audit(
    *,
    app_cfg: AppConfig,
    d_dir: Path,
    target_a_date: str,
    a_job: dict[str, Any] | None,
) -> dict[str, Any]:
    static_syms = app_cfg.markets[Market.A_SHARE].universe.all_symbols if Market.A_SHARE in app_cfg.markets else []
    auth_check = (
        load_authoritative_a_share_universe_for_date(
            d_dir,
            target_a_date,
            static_symbols=static_syms,
            check_running=True,
        )
        if target_a_date
        else {"ready": False, "reason": "NO_TARGET_DATE", "manifest": None}
    )

    manifest_path = (
        d_dir / "a_share" / "universe_snapshots" / target_a_date / "universe_manifest.json"
        if target_a_date
        else None
    )
    manifest: dict[str, Any] | None = auth_check.get("manifest") if isinstance(auth_check.get("manifest"), dict) else None
    if manifest is None and manifest_path is not None and manifest_path.exists():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                manifest = loaded
        except Exception:
            manifest = None

    meta_path = d_dir / "a_share" / "universe_meta.json"
    meta_info: dict[str, Any] = {}
    if meta_path.exists():
        try:
            meta_info = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta_info = {}

    upstream = manifest.get("upstream_integrity") if isinstance(manifest, dict) and isinstance(manifest.get("upstream_integrity"), dict) else None
    dedup_stats = upstream.get("dedup_stats") if isinstance(upstream, dict) and isinstance(upstream.get("dedup_stats"), dict) else None
    filter_stats = manifest.get("filter_stats") if isinstance(manifest, dict) and isinstance(manifest.get("filter_stats"), dict) else None
    failed_pages = list(upstream["failed_pages"]) if isinstance(upstream, dict) and isinstance(upstream.get("failed_pages"), list) else None
    duplicate_pages = list(upstream["duplicate_pages"]) if isinstance(upstream, dict) and isinstance(upstream.get("duplicate_pages"), list) else None

    source_total = upstream.get("source_total") if isinstance(upstream, dict) and "source_total" in upstream else None
    pag_complete = (
        bool(upstream["pagination_complete"])
        if isinstance(upstream, dict) and upstream.get("pagination_complete") is not None
        else None
    )
    date_ver = (
        bool(upstream["date_verified"])
        if isinstance(upstream, dict) and upstream.get("date_verified") is not None
        else None
    )
    raw_before_dedup = (
        dedup_stats.get("raw_rows")
        if isinstance(dedup_stats, dict) and "raw_rows" in dedup_stats
        else ((filter_stats or {}).get("total_raw") if isinstance(filter_stats, dict) else None)
    )
    unique_after_dedup = (
        dedup_stats.get("unique_symbols")
        if isinstance(dedup_stats, dict) and "unique_symbols" in dedup_stats
        else None
    )
    elig_cnt = (
        len(auth_check["eligible_symbols"])
        if isinstance(auth_check.get("eligible_symbols"), list)
        else ((filter_stats or {}).get("eligible") if isinstance(filter_stats, dict) else None)
    )
    union_cnt = (
        len(auth_check["authoritative_union"])
        if isinstance(auth_check.get("authoritative_union"), list)
        else None
    )

    attempts = list((a_job or {}).get("attempts") or [])
    first_scans = [
        {
            "attempt_id": a.get("attempt_id"),
            "attempt_no": a.get("attempt_no"),
            "trigger_type": a.get("trigger_type"),
            "started_at": a.get("started_at"),
            "finished_at": a.get("finished_at"),
            "status": a.get("status"),
            "end_reason": a.get("end_reason"),
        }
        for a in attempts
        if not a.get("recovery_only")
    ]
    recovery_backfills = [
        {
            "attempt_id": a.get("attempt_id"),
            "attempt_no": a.get("attempt_no"),
            "trigger_type": a.get("trigger_type"),
            "started_at": a.get("started_at"),
            "finished_at": a.get("finished_at"),
            "status": a.get("status"),
            "end_reason": a.get("end_reason"),
        }
        for a in attempts
        if a.get("recovery_only")
    ]

    a_job_status = str((a_job or {}).get("status") or "MISSING")
    a_job_complete = bool((a_job or {}).get("is_complete_coverage"))

    return {
        "target_close_date": target_a_date or None,
        "manifest_path": str(manifest_path) if manifest_path is not None else None,
        "manifest_exists": bool(manifest_path is not None and manifest_path.exists()),
        "manifest_trade_date": manifest.get("trade_date") if isinstance(manifest, dict) else None,
        "manifest_updated_at": (
            (manifest.get("captured_at_utc") or manifest.get("updated_at"))
            if isinstance(manifest, dict)
            else None
        ),
        "prior_meta_trade_date": meta_info.get("trade_date"),
        "failed_target_date_in_meta": meta_info.get("failed_target_date"),
        "latest_diagnostic_dir": meta_info.get("latest_diagnostic_dir"),
        "authoritative_ready": bool(auth_check.get("ready")),
        "authoritative_reason": str(auth_check.get("reason") or ("READY" if auth_check.get("ready") else "UNKNOWN")),
        "source_total": source_total,
        "expected_total_rows": source_total,
        "pages_fetched": upstream.get("pages_fetched") if isinstance(upstream, dict) else None,
        "pagination_complete": pag_complete,
        "date_verified": date_ver,
        "date_probe_verified": date_ver,
        "cross_section_trade_date": upstream.get("cross_section_trade_date") if isinstance(upstream, dict) else None,
        "benchmark_trade_date": upstream.get("benchmark_trade_date") if isinstance(upstream, dict) else None,
        "failed_pages": failed_pages,
        "failed_pages_count": len(failed_pages) if failed_pages is not None else None,
        "duplicate_pages": duplicate_pages,
        "duplicate_pages_count": len(duplicate_pages) if duplicate_pages is not None else None,
        "dedup_stats": dedup_stats,
        "total_raw_candidates": raw_before_dedup,
        "dedup_unique_candidates": unique_after_dedup,
        "eligible_candidates": elig_cnt,
        "authoritative_union_count": union_cnt,
        "filter_stats": filter_stats,
        "raw_sha256": manifest.get("raw_sha256") if isinstance(manifest, dict) else None,
        "eligible_sha256": manifest.get("eligible_sha256") if isinstance(manifest, dict) else None,
        "scan_job_id": (a_job or {}).get("job_id"),
        "scan_job_status": a_job_status,
        "scan_job_complete_coverage": a_job_complete,
        "scan_job_end_reason": (a_job or {}).get("end_reason"),
        "first_scan_attempts": first_scans,
        "readonly_recovery_attempts": recovery_backfills,
        "incomplete_preserved_as_degraded": (
            True if auth_check.get("ready") else (a_job_status != "COMPLETED" and not a_job_complete)
        ),
    }


def _match_worker_recovery_runs(
    *,
    market: str,
    expected_date: str,
    job_id: str,
    attempt_id: str,
    worker_runs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for r in worker_runs:
        jn = str(r.get("job_name") or "")
        if jn not in {"startup_recovery", "a_share_post_close_sync", "live_scan"}:
            continue
        det = r.get("detail") or {}
        if jn == "a_share_post_close_sync" and det.get("branch") not in {
            "RECOVERY_BACKFILL_ZERO_ORDER",
            None,
        }:
            if det.get("branch") != "RECOVERY_BACKFILL_ZERO_ORDER":
                continue
        att_map = det.get("attempt_ids") if isinstance(det.get("attempt_ids"), dict) else {}
        job_map = det.get("job_ids") if isinstance(det.get("job_ids"), dict) else {}
        date_map = det.get("target_close_dates") if isinstance(det.get("target_close_dates"), dict) else {}
        rec_mkts = det.get("recovered_markets") if isinstance(det.get("recovered_markets"), list) else []

        exact_att = (str(r.get("attempt_id") or "") == attempt_id) or (str(att_map.get(market) or "") == attempt_id)
        exact_job = (
            str(job_map.get(market) or "") == job_id
            and (not date_map or str(date_map.get(market) or expected_date) == expected_date)
            and (not rec_mkts or market in rec_mkts)
        )
        if exact_att or exact_job:
            matched.append(r)
    return matched


def _count_orders_or_intents_in_window(
    rows: list[dict[str, Any]],
    *,
    market: str,
    started_at: str | None,
    finished_at: str | None,
) -> int:
    if not started_at or not finished_at:
        return 0
    cnt = 0
    for row in rows:
        r_mkt = str(row.get("market") or "")
        if r_mkt and r_mkt != market:
            continue
        ts = str(row.get("created_at") or row.get("created_at_utc") or row.get("updated_at") or "")
        if ts and started_at <= ts <= finished_at:
            cnt += 1
    return cnt


def audit_natural_windows_and_ashare_refresh(
    *,
    config_path: str | Path | None = None,
    cfg: AppConfig | None = None,
    data_dir: str | Path | None = None,
    target_ashare_date: str | None = None,
    as_of: pd.Timestamp | str | None = None,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    app_cfg = cfg or load_config(config_path)
    d_dir = Path(data_dir or app_cfg.system.data_dir)
    ledger_path = d_dir / "ledger.db"
    shadow_path = d_dir / "shadow_ledger.db"
    cfg_hash = app_cfg.config_hash()
    rule_ver = app_cfg.framework.rule_version
    enabled_mkts = sorted(app_cfg.enabled_markets_list())

    expected_by_market, calendar_errors = _resolve_expected_windows(app_cfg, as_of=as_of)
    eff_ashare_date = str(target_ashare_date or expected_by_market.get(Market.A_SHARE.value) or "")
    if eff_ashare_date and Market.A_SHARE.value in enabled_mkts and target_ashare_date:
        expected_by_market[Market.A_SHARE.value] = eff_ashare_date

    # Strictly forbid creating an empty ledger.db when ledger_path does not exist!
    if not ledger_path.exists():
        ashare_audit = _build_ashare_manifest_audit(
            app_cfg=app_cfg,
            d_dir=d_dir,
            target_a_date=eff_ashare_date,
            a_job=None,
        )
        report_missing = {
            "audited_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "audit_status": "INSUFFICIENT_EVIDENCE_MISSING_LEDGER",
            "ledger_exists": False,
            "readonly_verified": True,
            "config_identity": app_cfg.config_identity(),
            "expected_windows_by_market": expected_by_market,
            "calendar_errors": calendar_errors,
            "ashare_natural_refresh_audit": ashare_audit,
            "snapshot_replays_count": 0,
            "snapshot_replays": [],
            "market_window_audits": {},
            "verified_zero_diff_markets": [],
            "missing_g1_markets": enabled_mkts,
            "recovery_required": None,
            "recovery_audit_status": "INSUFFICIENT_EVIDENCE_MISSING_LEDGER",
            "recovery_runs_checked": 0,
            "recovery_orders_delta": None,
            "recovery_intents_delta": None,
            "recovery_zero_order_verified": False,
            "all_enabled_markets_g1_ready": False,
            "formal_g1_approved": False,
        }
        if out_path is not None:
            op = Path(out_path)
            op.parent.mkdir(parents=True, exist_ok=True)
            op.write_text(json.dumps(report_missing, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return report_missing

    ro_tables = _read_ledger_readonly_tables(ledger_path, cfg_hash=cfg_hash, rule_version=rule_ver)
    jobs_by_mkt_date = ro_tables["jobs_by_mkt_date"]
    latest_job_by_mkt = ro_tables["latest_job_by_mkt"]
    worker_runs = ro_tables["worker_runs"]
    orders_rows = ro_tables["orders_rows"]
    intents_rows = ro_tables["intents_rows"]

    if not eff_ashare_date and Market.A_SHARE.value in latest_job_by_mkt:
        eff_ashare_date = str(latest_job_by_mkt[Market.A_SHARE.value].get("target_close_date") or "")

    a_job = jobs_by_mkt_date.get((Market.A_SHARE.value, eff_ashare_date)) if eff_ashare_date else None
    ashare_audit = _build_ashare_manifest_audit(
        app_cfg=app_cfg,
        d_dir=d_dir,
        target_a_date=eff_ashare_date,
        a_job=a_job,
    )

    # 2. Replay all current-config frozen snapshots in an isolated temporary shadow DB (0 side effects on source DBs)
    batch_key = make_batch_id(app_cfg.system.environment, rule_ver, cfg_hash).replace(":", "_")
    snap_dir_batch = d_dir / "shadow_snapshots" / batch_key
    snap_dirs = (
        sorted(p.parent for p in snap_dir_batch.rglob("snapshot_meta.json"))
        if snap_dir_batch.exists()
        else []
    )

    replays: list[dict[str, Any]] = []
    replays_by_link: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="quant-f35-replay-") as td:
        tmp_shadow = Path(td) / "shadow_ledger.db"
        if shadow_path.exists():
            shutil.copy2(shadow_path, tmp_shadow)
        for sp in snap_dirs:
            meta = json.loads((sp / "snapshot_meta.json").read_text(encoding="utf-8"))
            rep = replay_frozen_window_snapshot(
                snapshot_dir=sp,
                shadow_db_path=tmp_shadow,
                ledger_db_path=ledger_path,
                data_dir=d_dir,
            )
            diff_list = rep.get("diffs") or []
            compared_rows = int(rep.get("compared_rows") or 0)
            missing_rows = int(rep.get("missing_rows") or 0)
            ok_zero = (
                rep.get("status") == "VERIFIED_ZERO_DIFF"
                and compared_rows > 0
                and len(diff_list) == 0
                and missing_rows == 0
                and str(meta.get("config_hash") or "") == cfg_hash
                and str(meta.get("rule_version") or "") == rule_ver
            )
            item = {
                "market": str(meta.get("market") or ""),
                "target_close_date": str(meta.get("target_close_date") or ""),
                "config_hash": str(meta.get("config_hash") or ""),
                "rule_version": str(meta.get("rule_version") or ""),
                "job_id": str(meta.get("job_id") or ""),
                "attempt_id": str(meta.get("attempt_id") or ""),
                "recovery_only": bool(meta.get("recovery_only")),
                "input_sha256": meta.get("input_sha256"),
                "replay_status": "REJECTED_ZERO_ROWS" if (rep.get("status") == "VERIFIED_ZERO_DIFF" and compared_rows <= 0) else rep.get("status"),
                "compared_rows": compared_rows,
                "missing_rows": missing_rows,
                "diff_count": len(diff_list),
                "zero_diff_verified": ok_zero,
            }
            replays.append(item)
            replays_by_link[(item["market"], item["target_close_date"], item["job_id"], item["attempt_id"])] = item

    # 3. Evaluate each enabled market strictly on its current expected close date + linked job/attempt/recovery
    market_audits: dict[str, dict[str, Any]] = {}
    verified_markets: set[str] = set()
    any_recovery_required = False
    any_recovery_insufficient = False
    any_order_or_intent_violation = False
    linked_recovery_run_ids: set[str] = set()
    total_rec_orders_delta = 0
    total_rec_intents_delta = 0

    # Also check ALL current-config recovery runs in worker_job_runs for any non-zero order/intent delta
    all_cfg_recovery_runs = [
        r
        for r in worker_runs
        if r.get("job_name") == "startup_recovery"
        or (
            r.get("job_name") == "a_share_post_close_sync"
            and (r.get("detail") or {}).get("branch") == "RECOVERY_BACKFILL_ZERO_ORDER"
        )
    ]
    for rr in all_cfg_recovery_runs:
        od = abs(int(rr.get("orders_delta") or 0))
        id_ = abs(int(rr.get("intents_delta") or 0))
        if od > 0 or id_ > 0:
            any_order_or_intent_violation = True
            total_rec_orders_delta += od
            total_rec_intents_delta += id_

    for mkt in enabled_mkts:
        exp_date = expected_by_market.get(mkt)
        if not exp_date:
            market_audits[mkt] = {
                "market": mkt,
                "expected_close_date": None,
                "status": "CALENDAR_OR_EXPECTED_WINDOW_UNAVAILABLE",
                "calendar_error": calendar_errors.get(mkt),
                "window_verified": False,
                "recovery_required": False,
                "recovery_status": "INSUFFICIENT_EVIDENCE",
            }
            continue

        job = jobs_by_mkt_date.get((mkt, exp_date))
        older_ok = next(
            (
                r
                for r in replays
                if r["market"] == mkt and r["target_close_date"] != exp_date and r["zero_diff_verified"]
            ),
            None,
        )
        if job is None:
            market_audits[mkt] = {
                "market": mkt,
                "expected_close_date": exp_date,
                "status": "EXPECTED_WINDOW_MISSING_SCAN_JOB",
                "older_snapshot_ignored": older_ok["target_close_date"] if older_ok else None,
                "window_verified": False,
                "recovery_required": False,
                "recovery_status": "INSUFFICIENT_EVIDENCE",
            }
            continue

        job_id = str(job.get("job_id") or "")
        latest_att_id = str(job.get("latest_attempt_id") or "")
        job_cfg_ok = str(job.get("config_hash") or "") == cfg_hash and str(job.get("rule_version") or "") == rule_ver
        job_completed = str(job.get("status") or "") == "COMPLETED" and bool(job.get("is_complete_coverage"))

        attempts = [
            a
            for a in (job.get("attempts") or [])
            if (not a.get("config_hash") or str(a.get("config_hash")) == cfg_hash)
            and (not a.get("rule_version") or str(a.get("rule_version")) == rule_ver)
        ]
        first_attempts = [a for a in attempts if not a.get("recovery_only")]
        rec_attempts = [a for a in attempts if a.get("recovery_only")]

        matched_rep = replays_by_link.get((mkt, exp_date, job_id, latest_att_id))
        mkt_rec_required = bool(rec_attempts) or bool(job.get("recovery_only")) or bool(
            matched_rep and matched_rep.get("recovery_only")
        )

        mkt_rec_status = "NOT_APPLICABLE"
        mkt_linked_runs: list[str] = []
        if mkt_rec_required:
            any_recovery_required = True
            target_rec_atts = rec_attempts or [{"attempt_id": latest_att_id, "started_at": None, "finished_at": None}]
            all_atts_linked = True
            for ratt in target_rec_atts:
                ratt_id = str(ratt.get("attempt_id") or "")
                matched_wruns = _match_worker_recovery_runs(
                    market=mkt,
                    expected_date=exp_date,
                    job_id=job_id,
                    attempt_id=ratt_id,
                    worker_runs=worker_runs,
                )
                win_orders = _count_orders_or_intents_in_window(
                    orders_rows,
                    market=mkt,
                    started_at=ratt.get("started_at"),
                    finished_at=ratt.get("finished_at"),
                )
                win_intents = _count_orders_or_intents_in_window(
                    intents_rows,
                    market=mkt,
                    started_at=ratt.get("started_at"),
                    finished_at=ratt.get("finished_at"),
                )
                if win_orders > 0 or win_intents > 0:
                    any_order_or_intent_violation = True
                    total_rec_orders_delta += win_orders
                    total_rec_intents_delta += win_intents
                if not matched_wruns:
                    all_atts_linked = False
                else:
                    for wr in matched_wruns:
                        w_id = str(wr["run_id"])
                        mkt_linked_runs.append(w_id)
                        if w_id not in linked_recovery_run_ids:
                            linked_recovery_run_ids.add(w_id)
                            od = abs(int(wr.get("orders_delta") or 0))
                            id_ = abs(int(wr.get("intents_delta") or 0))
                            if od > 0 or id_ > 0:
                                any_order_or_intent_violation = True

            if any_order_or_intent_violation:
                mkt_rec_status = "VIOLATION_NONZERO_ORDER_OR_INTENT"
            elif not all_atts_linked:
                mkt_rec_status = "INSUFFICIENT_EVIDENCE"
                any_recovery_insufficient = True
            else:
                mkt_rec_status = "VERIFIED_ZERO_ORDER"

        ashare_extra_ok = True
        ashare_block_reason = ""
        if mkt == Market.A_SHARE.value and app_cfg.markets[Market.A_SHARE].universe.dynamic_full_market:
            if not ashare_audit["authoritative_ready"]:
                ashare_extra_ok = False
                ashare_block_reason = f"ASHARE_UNIVERSE_NOT_AUTHORITATIVE:{ashare_audit['authoritative_reason']}"
            elif (
                matched_rep is not None
                and ashare_audit["authoritative_union_count"] is not None
                and matched_rep["compared_rows"] != ashare_audit["authoritative_union_count"]
            ):
                ashare_extra_ok = False
                ashare_block_reason = (
                    f"ASHARE_COMPARED_ROWS_MISMATCH:{matched_rep['compared_rows']}!={ashare_audit['authoritative_union_count']}"
                )

        reasons_fail: list[str] = []
        if not job_cfg_ok:
            reasons_fail.append("JOB_CONFIG_OR_RULE_MISMATCH")
        if not job_completed:
            reasons_fail.append(f"CURRENT_WINDOW_NOT_COMPLETED:{job.get('status')}:{job.get('end_reason')}")
        if matched_rep is None:
            reasons_fail.append("MISSING_LINKED_FROZEN_SNAPSHOT_FOR_LATEST_ATTEMPT")
        elif not matched_rep["zero_diff_verified"]:
            reasons_fail.append(f"REPLAY_NOT_ZERO_DIFF:{matched_rep['replay_status']}")
        if not ashare_extra_ok:
            reasons_fail.append(ashare_block_reason)
        if mkt_rec_status in {"INSUFFICIENT_EVIDENCE", "VIOLATION_NONZERO_ORDER_OR_INTENT"}:
            reasons_fail.append(f"RECOVERY_EVIDENCE_{mkt_rec_status}")

        win_ok = len(reasons_fail) == 0
        if win_ok:
            verified_markets.add(mkt)

        market_audits[mkt] = {
            "market": mkt,
            "expected_close_date": exp_date,
            "job_id": job_id,
            "latest_attempt_id": latest_att_id,
            "job_status": job.get("status"),
            "is_complete_coverage": bool(job.get("is_complete_coverage")),
            "first_scan_attempts_count": len(first_attempts),
            "readonly_recovery_attempts_count": len(rec_attempts),
            "older_snapshot_ignored": older_ok["target_close_date"] if (older_ok and not win_ok) else None,
            "linked_snapshot": matched_rep,
            "recovery_required": mkt_rec_required,
            "recovery_status": mkt_rec_status,
            "linked_worker_recovery_run_ids": sorted(set(mkt_linked_runs)),
            "window_verified": win_ok,
            "block_reasons": reasons_fail,
        }

    missing_g1_mkts = sorted(set(enabled_mkts) - verified_markets)

    if any_order_or_intent_violation:
        recovery_audit_status = "VIOLATION_NONZERO_ORDER_OR_INTENT"
        recovery_zero_order_verified: bool | None = False
        recovery_gate_ok = False
    elif any_recovery_required:
        if any_recovery_insufficient or len(linked_recovery_run_ids) == 0:
            recovery_audit_status = "INSUFFICIENT_EVIDENCE"
            recovery_zero_order_verified = False
            recovery_gate_ok = False
        else:
            recovery_audit_status = "VERIFIED_ZERO_ORDER"
            recovery_zero_order_verified = True
            recovery_gate_ok = True
    else:
        if len(missing_g1_mkts) == 0:
            recovery_audit_status = "NOT_APPLICABLE"
            recovery_zero_order_verified = None
            recovery_gate_ok = True
        else:
            recovery_audit_status = "INSUFFICIENT_EVIDENCE"
            recovery_zero_order_verified = False
            recovery_gate_ok = False

    all_g1_ready = (
        len(enabled_mkts) > 0
        and len(missing_g1_mkts) == 0
        and recovery_gate_ok
        and (Market.A_SHARE.value not in enabled_mkts or ashare_audit["authoritative_ready"])
    )

    report = {
        "audited_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "audit_status": "READY_FOR_G1_HUMAN_REVIEW" if all_g1_ready else "BLOCKED_OR_INCOMPLETE",
        "ledger_exists": True,
        "readonly_verified": True,
        "config_identity": app_cfg.config_identity(),
        "expected_windows_by_market": expected_by_market,
        "calendar_errors": calendar_errors,
        "ashare_natural_refresh_audit": ashare_audit,
        "snapshot_replays_count": len(replays),
        "snapshot_replays": replays,
        "market_window_audits": market_audits,
        "verified_zero_diff_markets": sorted(verified_markets),
        "missing_g1_markets": missing_g1_mkts,
        "recovery_required": any_recovery_required,
        "recovery_audit_status": recovery_audit_status,
        "recovery_runs_checked": len(linked_recovery_run_ids),
        "recovery_orders_delta": total_rec_orders_delta if any_recovery_required or any_order_or_intent_violation else None,
        "recovery_intents_delta": total_rec_intents_delta if any_recovery_required or any_order_or_intent_violation else None,
        "recovery_zero_order_verified": recovery_zero_order_verified,
        "all_enabled_markets_g1_ready": all_g1_ready,
        "formal_g1_approved": False,
    }
    if out_path is not None:
        op = Path(out_path)
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report
