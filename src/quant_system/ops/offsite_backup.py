"""Encrypted full-state backup bundler (`ledger.db` + `shadow_ledger.db` + `okx_funding/`) & pluggable offsite sync."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import requests

from quant_system._vendor.ptrade import store as paper_store
from quant_system._vendor.ptrade.config import load_config as load_paper_config
from quant_system.ops.live_backup import snapshot_live, verify_live
from quant_system.ops.restore_safety import (
    ESSENTIAL,
    PRIMARY,
    SHADOW,
    rehearse_controls,
    table_digests,
)


def _bundle_dir(override=None) -> Path:
    return Path(override or os.environ.get("QUANT_BACKUP_DIR") or Path.home() / "backups" / "quant_bundles")


def _credit_snapshot(root: Path) -> dict[str, str]:
    """Validate the ptrade checkpoint under its account lock. Never include lock or temp files."""
    # ptrade returns absolute paths even when the worker runs with data_dir="data_store".
    root = root.resolve()
    cfg = load_paper_config(str(root))
    files = [Path(fn(cfg)) for fn in (paper_store.state_path, paper_store.ledger_path, paper_store.audit_path)]
    if not any(p.exists() for p in files):
        return {}
    if any(p.is_symlink() for p in files) or not paper_store.check_ledger_state_consistency(cfg)["consistent"]:
        raise ValueError("A 股模拟账户与流水不一致，禁止将备份标为成功")
    if paper_store.read_state(cfg) is None:
        raise ValueError("A 股模拟账户快照缺失")
    return {str(p.relative_to(root)): _sha256_file(p) for p in files if p.is_file()}


def _credit_required(db_path: Path) -> bool:
    """Missing account files cannot count as an unused account after AS01 activation."""
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "app_kv" in tables:
            row = db.execute("SELECT value_json FROM app_kv WHERE key='credit_auto'").fetchone()
            if row and json.loads(row[0]).get("enabled") is True:
                return True
        return "paper_decisions" in tables and db.execute(
            "SELECT 1 FROM paper_decisions WHERE venue='AS01' AND status='filled' LIMIT 1"
        ).fetchone() is not None


def _publish(path: Path, payload: bytes) -> None:
    """Only expose complete private files, even on disk-full errors."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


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
            if "auth_sessions" in tbls:
                # A restore must never revive a revoked operator session.
                copy.execute("PRAGMA secure_delete=ON")
                copy.execute("DELETE FROM auth_sessions")
                copy.commit()
                if copy.execute("SELECT 1 FROM auth_sessions LIMIT 1").fetchone():
                    raise RuntimeError("备份仍含登录记录")
            if copy.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("账本存在无效关联")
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
    """Snapshot `ledger.db`, `shadow_ledger.db`, `okx_funding/`, and `pit_revisions.jsonl`, encrypt before publication and optionally sync offsite."""
    d_dir = Path(data_dir)
    b_dir = _bundle_dir(backup_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:10]
    eff_key = (encrypt_key or os.environ.get("QUANT_BACKUP_FERNET_KEY") or "").strip()
    if not eff_key:
        raise ValueError("缺少 QUANT_BACKUP_FERNET_KEY，未生成明文备份")
    from cryptography.fernet import Fernet
    cipher = Fernet(eff_key.encode("utf-8"))
    b_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=b_dir, prefix=".stage-") as stg_raw:
        stg = Path(stg_raw)
        included: list[str] = []
        positions_count = 0
        shadow_windows_count = 0

        ledger_src = d_dir / "ledger.db"
        if not ledger_src.is_file():
            raise FileNotFoundError("未找到主账本 ledger.db")
        # AS01 holds this same lock from the intent through both account commits.
        paper_root = d_dir / "credit_paper"
        with paper_store.state_lock(str(paper_root)):
            credit_hashes = _credit_snapshot(paper_root)
            positions_count = _safe_sqlite_copy(ledger_src, stg / "ledger.db")
            if not credit_hashes and _credit_required(stg / "ledger.db"):
                raise ValueError("主账本已启用或使用 AS01，但 A 股模拟账户文件缺失")
            included.append("ledger.db")
            for rel in credit_hashes:
                target = stg / "credit_paper" / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(paper_root / rel, target)
                included.append("credit_paper/" + rel)
        (stg / "credit_manifest.json").write_text(json.dumps(credit_hashes), encoding="utf-8")

        live_count = snapshot_live(d_dir, stg, _safe_sqlite_copy)
        if live_count:
            included.append("okx_manual/")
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

        tar_path = stg / f"quant-state-{stamp}.tar.gz"
        entries = sorted(stg.iterdir())
        with tarfile.open(tar_path, "w:gz") as tf:
            for item in entries:
                tf.add(item, arcname=item.name)
        tar_sha = _sha256_file(tar_path)
        upload_artifact = b_dir / (tar_path.name + ".enc")
        _publish(upload_artifact, cipher.encrypt(tar_path.read_bytes()))
        encrypted_name = upload_artifact.name
        encrypted_sha = _sha256_file(upload_artifact)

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
        offsite_error = type(exc).__name__

    entry = {
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bundle_file": encrypted_name,
        "bundle_size_bytes": upload_artifact.stat().st_size,
        "credit_paper_included": bool(credit_hashes),
        "live_ledger_count": live_count,
        "bundle_sha256": encrypted_sha,
        "plaintext_sha256": tar_sha,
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
    _publish(manifest_path, (json.dumps(history[:60], ensure_ascii=False, indent=2) + "\n").encode())
    return entry


def get_backup_status(
    backup_dir: str | Path | None = None, *, now_dt: datetime | None = None, verify_checksum: bool = False
) -> dict[str, Any]:
    """Read-only inspection of local & offsite encrypted bundle backup status."""
    b_dir = _bundle_dir(backup_dir)
    mpath = b_dir / "bundle_manifest.json"
    legacy_mpath = Path.home() / "backups" / "manifest.json"
    latest_bundle = None
    if mpath.exists():
        try:
            items = json.loads(mpath.read_text(encoding="utf-8"))
            if isinstance(items, list) and items and isinstance(items[0], dict):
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
    available = False
    fresh = False
    age_hours = None
    checksum_ok = False if verify_checksum else None
    if isinstance(latest_bundle, dict):
        try:
            name = latest_bundle["encrypted_file"]
            stamp = datetime.fromisoformat(latest_bundle["created_at_utc"].replace("Z", "+00:00"))
            age_hours = ((now_dt or datetime.now(timezone.utc)) - stamp).total_seconds() / 3600
            fresh = 0 <= age_hours <= 26
            available = (
                isinstance(name, str) and Path(name).name == name and name.endswith(".enc")
                and not (b_dir / name).is_symlink() and (b_dir / name).is_file()
                and (b_dir / name).stat().st_size > 0
            )
            if available and verify_checksum:
                checksum_ok = _sha256_file(b_dir / name) == latest_bundle.get("encrypted_sha256")
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            pass
    return {
        "encrypted_file_present": available,
        "checksum_ok": checksum_ok,
        "age_hours": age_hours,
        "fresh": fresh,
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
            seen = set()
            for member in tf.getmembers():
                member_dest = (extract_dir / member.name).resolve()
                if member_dest in seen:
                    raise ValueError("备份内含重复路径")
                seen.add(member_dest)
                if not member_dest.is_relative_to(extract_dir.resolve()) or not (member.isdir() or member.isfile()):
                    raise ValueError(f"Unsafe tar member path rejected: {member.name}")
            tf.extractall(extract_dir, filter="data")

        credit_manifest = extract_dir / "credit_manifest.json"
        credit_hashes = json.loads(credit_manifest.read_text()) if credit_manifest.exists() else {}
        credit_restored = _credit_snapshot(extract_dir / "credit_paper")
        credit_ok = credit_restored == credit_hashes
        if not credit_restored and (extract_dir / "ledger.db").is_file():
            credit_ok = credit_ok and not _credit_required(extract_dir / "ledger.db")
        if source_data_dir is not None:
            paper_root = Path(source_data_dir) / "credit_paper"
            if paper_root.is_dir():
                with paper_store.state_lock(str(paper_root)):
                    credit_ok = credit_ok and _credit_snapshot(paper_root) == credit_restored
            elif credit_restored:
                credit_ok = False

        restored_files = sorted(p.name for p in extract_dir.iterdir())
        sqlite_checks: dict[str, Any] = {}
        row_parity: dict[str, dict[str, Any]] = {}

        for db_name, tables in (("ledger.db", PRIMARY), ("shadow_ledger.db", SHADOW)):
            r_db = extract_dir / db_name
            source = Path(source_data_dir) / db_name if source_data_dir is not None else None
            if source is not None and r_db.is_file() != source.is_file():
                row_parity[db_name] = {"exact_match": False, "error": "DATABASE_MISSING"}
            if not r_db.is_file():
                continue
            with closing(sqlite3.connect(r_db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                ic = conn.execute("PRAGMA integrity_check").fetchall()
                existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                included = tuple(t for t in tables if t in existing)
                required = ESSENTIAL if db_name == "ledger.db" else set(SHADOW)
                counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in included}
                sqlite_checks[db_name] = {
                    "integrity_ok": (
                        ic == [("ok",)] and required <= existing
                        and conn.execute("PRAGMA foreign_key_check").fetchone() is None
                    ),
                    "table_counts": counts,
                }
                if source is None or not source.is_file():
                    continue
                restored = table_digests(conn, included)
            with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro", uri=True)) as sconn:
                sconn.execute("BEGIN")
                current = {r[0] for r in sconn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                relevant = tuple(t for t in tables if t in current)
                s_counts = {t: sconn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in relevant}
                reference = table_digests(sconn, relevant)
            row_parity[db_name] = {
                "source_counts": s_counts,
                "restored_counts": counts,
                "changed_tables": [t for t in tables if restored.get(t) != reference.get(t)],
                "exact_match": s_counts == counts and restored == reference,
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
        if source_data_dir is not None:
            source_names = {p.name for p in (Path(source_data_dir) / "okx_funding").glob("*.parquet")}
            funding_parity_ok = source_names == {p.name for p in funding_files_restored}
        if funding_files_restored:
            import numpy as np
            import pandas as pd

            from quant_system.data.funding_archiver import COLUMNS as archive_columns

            for fp in funding_files_restored:
                fdf = pd.read_parquet(fp)
                cols_set = set(fdf.columns)
                has_req = required_funding_cols.issubset(cols_set)
                # Production files encode the contract in the filename. Keep the older
                # embedded-contract format readable for previous backup batches.
                if set(archive_columns).issubset(cols_set):
                    ms = fdf["funding_time_ms"]
                    ts = pd.to_datetime(ms, unit="ms", utc=True, errors="coerce").dt.tz_localize(None)
                    has_req = bool(
                        fp.stem.endswith("-SWAP") and pd.api.types.is_integer_dtype(ms)
                        and ms.is_unique and ts.notna().all()
                        and ts.eq(fdf["timestamp"]).fillna(False).all()
                        and ts.dt.normalize().eq(fdf["date"]).fillna(False).all()
                        and pd.api.types.is_numeric_dtype(fdf["rate"])
                        and fdf["rate"].notna().all() and np.isfinite(fdf["rate"]).all()
                    )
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
        live_ok, live_count = verify_live(
            extract_dir, Path(source_data_dir) if source_data_dir is not None else None
        )
        # Compare the original data before applying any controls to the disposable copy.
        controls = rehearse_controls(extract_dir / "ledger.db")
        all_sqlite_ok = (
            controls["controls_verified"]
            and "ledger.db" in sqlite_checks
            and credit_ok
            and live_ok
            and all(v["integrity_ok"] for v in sqlite_checks.values())
        )
        all_parity_ok = (all(v["exact_match"] for v in row_parity.values()) if row_parity else True) and funding_parity_ok

        return {
            "verified_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "bundle_file": b_path.name,
            "bundle_sha256": _sha256_file(b_path),
            "decrypted_fernet": decrypted,
            **controls,
            "credit_paper_verified": bool(credit_restored) and credit_ok,
            "live_ledger_count": live_count,
            "live_ledgers_verified": bool(live_count) and live_ok,
            "restored_entries": restored_files,
            "sqlite_integrity": sqlite_checks,
            "row_parity": row_parity,
            "funding_parquet_files_count": len(funding_files_restored),
            "funding_total_rows": funding_total_rows,
            "funding_schema_verified": funding_schema_ok,
            "funding_archive_verified": funding_archive_verified,
            "funding_files": funding_files_summary,
            "restore_integrity_verified": all_sqlite_ok and all_parity_ok and funding_archive_verified,
            "environment_scope": "SECOND_INDEPENDENT_HOST"
            if second_independent_host
            else "SAME_HOST_ISOLATED_TEMPDIR",
            "second_independent_host_verified": bool(second_independent_host),
            "dr_gate_passed": bool(
                second_independent_host and decrypted and all_sqlite_ok and all_parity_ok and funding_archive_verified
            ),
        }
