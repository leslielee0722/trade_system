"""Encrypted full-state backup bundler (`ledger.db` + `shadow_ledger.db` + `okx_funding/`) & pluggable offsite sync."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from typing import Any

import requests


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_sqlite_copy(src: Path, dst: Path) -> int:
    with closing(sqlite3.connect(f"file:{src.resolve()}?mode=ro", uri=True, timeout=5.0)) as db:
        with closing(sqlite3.connect(str(dst))) as copy:
            db.backup(copy, pages=128)
            copy.execute("PRAGMA journal_mode=DELETE")
            if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError(f"SQLite integrity_check failed for {src.name}")
            tbls = {r[0] for r in copy.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "positions" in tbls:
                return int(copy.execute("SELECT COUNT(*) FROM positions").fetchone()[0])
            if "shadow_windows" in tbls:
                return int(copy.execute("SELECT COUNT(*) FROM shadow_windows").fetchone()[0])
            return 0


def create_encrypted_state_bundle(
    *,
    data_dir: str | Path = "data_store",
    backup_dir: str | Path | None = None,
    encrypt_key: str | None = None,
    offsite_copy_dir: str | Path | None = None,
    offsite_put_url: str | None = None,
    offsite_rclone_target: str | None = None,
) -> dict[str, Any]:
    """Snapshot `ledger.db`, `shadow_ledger.db`, `okx_funding/`, and `pit_revisions.jsonl`, optionally encrypt & sync offsite."""
    d_dir = Path(data_dir)
    b_dir = Path(backup_dir) if backup_dir is not None else (Path.home() / "backups" / "quant_bundles")
    b_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    with tempfile.TemporaryDirectory(dir=b_dir, prefix=".stage-") as stg_raw:
        stg = Path(stg_raw)
        included: list[str] = []
        positions_count = 0
        shadow_windows_count = 0

        ledger_src = d_dir / "ledger.db"
        if ledger_src.exists():
            positions_count = _safe_sqlite_copy(ledger_src, stg / "ledger.db")
            included.append("ledger.db")

        shadow_src = d_dir / "shadow_ledger.db"
        if shadow_src.exists():
            shadow_windows_count = _safe_sqlite_copy(shadow_src, stg / "shadow_ledger.db")
            included.append("shadow_ledger.db")

        funding_src = d_dir / "okx_funding"
        if funding_src.is_dir():
            shutil.copytree(funding_src, stg / "okx_funding")
            included.append("okx_funding/")

        pit_src = d_dir / "pit_revisions.jsonl"
        if pit_src.exists():
            shutil.copy2(pit_src, stg / "pit_revisions.jsonl")
            included.append("pit_revisions.jsonl")

        tar_path = b_dir / f"quant-state-{stamp}.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tf:
            for item in sorted(stg.iterdir()):
                tf.add(item, arcname=item.name)

    tar_sha = _sha256_file(tar_path)
    eff_key = (encrypt_key or os.environ.get("QUANT_BACKUP_FERNET_KEY") or "").strip()
    upload_artifact = tar_path
    encrypted_name: str | None = None
    encrypted_sha: str | None = None

    if eff_key:
        from cryptography.fernet import Fernet

        enc_path = Path(str(tar_path) + ".enc")
        enc_path.write_bytes(Fernet(eff_key.encode("utf-8")).encrypt(tar_path.read_bytes()))
        try:
            os.chmod(enc_path, 0o600)
        except OSError:
            pass
        encrypted_name = enc_path.name
        encrypted_sha = _sha256_file(enc_path)
        upload_artifact = enc_path

    # Offsite synchronization hooks (COS/S3 presigned PUT, rclone remote, or mounted offsite directory)
    eff_copy_dir = offsite_copy_dir or os.environ.get("QUANT_OFFSITE_BACKUP_DIR")
    eff_put_url = (offsite_put_url or os.environ.get("QUANT_OFFSITE_PUT_URL") or "").strip()
    eff_rclone = (offsite_rclone_target or os.environ.get("QUANT_OFFSITE_RCLONE_TARGET") or "").strip()

    offsite_status = "LOCAL_VERIFIED_OFFSITE_UNCONFIGURED"
    offsite_target_desc = ""
    offsite_error = ""

    try:
        if eff_copy_dir:
            dest_dir = Path(eff_copy_dir)
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_file = dest_dir / upload_artifact.name
            shutil.copy2(upload_artifact, dest_file)
            if _sha256_file(dest_file) != _sha256_file(upload_artifact):
                raise RuntimeError("Offsite copy SHA-256 mismatch")
            offsite_status = "OFFSITE_SYNCED"
            offsite_target_desc = f"dir:{dest_dir}"
        elif eff_put_url:
            with upload_artifact.open("rb") as f_up:
                resp = requests.put(eff_put_url, data=f_up, timeout=30)
                resp.raise_for_status()
            offsite_status = "OFFSITE_SYNCED"
            offsite_target_desc = "https_object_storage_put"
        elif eff_rclone:
            subprocess.run(["rclone", "copy", str(upload_artifact), eff_rclone], check=True, timeout=60)
            offsite_status = "OFFSITE_SYNCED"
            offsite_target_desc = f"rclone:{eff_rclone}"
    except Exception as exc:
        offsite_status = "OFFSITE_SYNC_FAILED"
        offsite_error = f"{type(exc).__name__}: {exc}"

    entry = {
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bundle_file": tar_path.name,
        "bundle_size_bytes": tar_path.stat().st_size,
        "bundle_sha256": tar_sha,
        "included": included,
        "positions_count": positions_count,
        "shadow_windows_count": shadow_windows_count,
        "encrypted": bool(encrypted_name),
        "encrypted_file": encrypted_name,
        "encrypted_sha256": encrypted_sha,
        "offsite_status": offsite_status,
        "offsite_target": offsite_target_desc,
        "offsite_error": offsite_error,
    }
    manifest_path = b_dir / "bundle_manifest.json"
    history: list[dict[str, Any]] = []
    if manifest_path.exists():
        try:
            history = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            history = []
    history.insert(0, entry)
    manifest_path.write_text(json.dumps(history[:60], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return entry


def get_backup_status(backup_dir: str | Path | None = None) -> dict[str, Any]:
    """Read-only inspection of local & offsite encrypted bundle backup status."""
    b_dir = Path(backup_dir) if backup_dir is not None else (Path.home() / "backups" / "quant_bundles")
    mpath = b_dir / "bundle_manifest.json"
    legacy_mpath = Path.home() / "backups" / "manifest.json"
    latest_bundle = None
    if mpath.exists():
        try:
            items = json.loads(mpath.read_text(encoding="utf-8"))
            if items:
                latest_bundle = items[0]
        except Exception:
            latest_bundle = None
    latest_legacy = None
    if legacy_mpath.exists():
        try:
            items_l = json.loads(legacy_mpath.read_text(encoding="utf-8"))
            if items_l:
                latest_legacy = items_l[0]
        except Exception:
            latest_legacy = None
    return {
        "bundle_backup_dir": str(b_dir),
        "latest_bundle": latest_bundle,
        "latest_pre_release_snapshot": latest_legacy,
        "offsite_configured": bool(
            os.environ.get("QUANT_OFFSITE_BACKUP_DIR")
            or os.environ.get("QUANT_OFFSITE_PUT_URL")
            or os.environ.get("QUANT_OFFSITE_RCLONE_TARGET")
        ),
        "encryption_configured": bool((os.environ.get("QUANT_BACKUP_FERNET_KEY") or "").strip()),
    }


def verify_encrypted_backup_restore(
    *,
    bundle_path: str | Path,
    encrypt_key: str | None = None,
    source_data_dir: str | Path | None = None,
    second_independent_host: bool = False,
) -> dict[str, Any]:
    """Decrypt & restore a state bundle into an isolated clean directory and verify SQLite & Parquet parity.

    Honesty rule (T40): unless `second_independent_host=True` is independently verified on a separate host,
    `dr_gate_passed` MUST remain `False` (`SAME_HOST_ISOLATED_TEMPDIR`).
    """
    b_path = Path(bundle_path)
    if not b_path.exists():
        raise FileNotFoundError(f"Backup bundle not found: {b_path}")

    with tempfile.TemporaryDirectory(prefix="quant-dr-restore-") as tmp_raw:
        tmp_dir = Path(tmp_raw)
        tar_target = b_path
        decrypted = False
        if b_path.name.endswith(".enc"):
            eff_key = (encrypt_key or os.environ.get("QUANT_BACKUP_FERNET_KEY") or "").strip()
            if not eff_key:
                raise ValueError("Encrypted bundle (.enc) requires `encrypt_key` or `QUANT_BACKUP_FERNET_KEY`")
            from cryptography.fernet import Fernet

            raw_bytes = Fernet(eff_key.encode("utf-8")).decrypt(b_path.read_bytes())
            tar_target = tmp_dir / "decrypted.tar.gz"
            tar_target.write_bytes(raw_bytes)
            decrypted = True

        extract_dir = tmp_dir / "restored"
        extract_dir.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tar_target, "r:gz") as tf:
            for member in tf.getmembers():
                member_dest = (extract_dir / member.name).resolve()
                if not str(member_dest).startswith(str(extract_dir.resolve())):
                    raise ValueError(f"Unsafe tar member path rejected: {member.name}")
            tf.extractall(extract_dir, filter="data")

        restored_files = sorted(p.name for p in extract_dir.iterdir())
        sqlite_checks: dict[str, Any] = {}
        row_parity: dict[str, dict[str, Any]] = {}

        for db_name, tables in (
            ("ledger.db", ("positions", "oms_orders", "strategy_intents", "worker_job_runs")),
            ("shadow_ledger.db", ("shadow_windows", "shadow_batches")),
        ):
            r_db = extract_dir / db_name
            if not r_db.exists():
                continue
            with closing(sqlite3.connect(f"file:{r_db.resolve()}?mode=ro", uri=True)) as conn:
                ic = conn.execute("PRAGMA integrity_check").fetchall()
                existing_tbls = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                counts = {
                    t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
                    for t in tables
                    if t in existing_tbls
                }
            sqlite_checks[db_name] = {
                "integrity_ok": ic == [("ok",)],
                "table_counts": counts,
            }
            if source_data_dir is not None and (Path(source_data_dir) / db_name).exists():
                s_db = Path(source_data_dir) / db_name
                with closing(sqlite3.connect(f"file:{s_db.resolve()}?mode=ro", uri=True)) as sconn:
                    s_tbls = {r[0] for r in sconn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    s_counts = {
                        t: int(sconn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
                        for t in tables
                        if t in s_tbls
                    }
                row_parity[db_name] = {
                    "source_counts": s_counts,
                    "restored_counts": counts,
                    "exact_match": s_counts == counts,
                }

        funding_dir_restored = extract_dir / "okx_funding"
        funding_files_restored = (
            sorted(p for p in funding_dir_restored.glob("*.parquet"))
            if funding_dir_restored.is_dir()
            else []
        )
        required_funding_cols = {"inst_id", "funding_time_ms", "funding_time_utc", "funding_rate"}
        funding_total_rows = 0
        funding_schema_ok = True
        funding_parity_ok = True
        funding_files_summary: dict[str, dict[str, Any]] = {}
        if funding_files_restored:
            import pandas as pd

            for fp in funding_files_restored:
                fdf = pd.read_parquet(fp)
                cols_set = set(fdf.columns)
                has_req = required_funding_cols.issubset(cols_set)
                rows_n = int(len(fdf))
                funding_total_rows += rows_n
                if not has_req or rows_n <= 0:
                    funding_schema_ok = False
                src_match = True
                if source_data_dir is not None:
                    src_fp = Path(source_data_dir) / "okx_funding" / fp.name
                    if src_fp.exists():
                        src_match = _sha256_file(src_fp) == _sha256_file(fp)
                        if not src_match:
                            funding_parity_ok = False
                funding_files_summary[fp.name] = {
                    "rows": rows_n,
                    "schema_valid": has_req,
                    "sha256_match": src_match,
                }
        else:
            funding_schema_ok = False

        funding_archive_verified = (
            len(funding_files_restored) > 0
            and funding_total_rows > 0
            and funding_schema_ok
            and funding_parity_ok
        )
        all_sqlite_ok = bool(sqlite_checks) and all(v["integrity_ok"] for v in sqlite_checks.values())
        all_parity_ok = (all(v["exact_match"] for v in row_parity.values()) if row_parity else True) and funding_parity_ok

        return {
            "verified_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "bundle_file": b_path.name,
            "bundle_sha256": _sha256_file(b_path),
            "decrypted_fernet": decrypted,
            "restored_entries": restored_files,
            "sqlite_integrity": sqlite_checks,
            "row_parity": row_parity,
            "funding_parquet_files_count": len(funding_files_restored),
            "funding_total_rows": funding_total_rows,
            "funding_schema_verified": funding_schema_ok,
            "funding_archive_verified": funding_archive_verified,
            "funding_files": funding_files_summary,
            "restore_integrity_verified": all_sqlite_ok and all_parity_ok and funding_archive_verified,
            "environment_scope": "SECOND_INDEPENDENT_HOST" if second_independent_host else "SAME_HOST_ISOLATED_TEMPDIR",
            "second_independent_host_verified": bool(second_independent_host),
            "dr_gate_passed": bool(second_independent_host and all_sqlite_ok and all_parity_ok and funding_archive_verified),
        }
