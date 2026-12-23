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
