"""Online SQLite backup including committed WAL transactions + SHA-256 manifest & optional encryption (T08). Compatible with Python 3.8."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def backup(source, target, *, encrypt_key_env: str | None = None):
    if target.resolve() == source.resolve():
        raise ValueError("Refusing to overwrite ledger")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".snapshot-")
    os.close(fd)
    tmp = Path(name)
    try:
        with closing(
            sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
        ) as db:
            with closing(sqlite3.connect(name)) as copy:
                db.backup(copy, pages=128)
                copy.execute("PRAGMA journal_mode=DELETE")
                # Only the temporary backup is modified. Never carry a revoked login to another host.
                tables = {row[0] for row in copy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                copy.execute("PRAGMA secure_delete=ON")
                if "auth_sessions" in tables:
                    copy.execute("DELETE FROM auth_sessions")
                if "live_confirmations" in tables:
                    copy.execute("DELETE FROM live_confirmations WHERE state='PREVIEW'")
                copy.execute("DELETE FROM app_kv WHERE key='live_monitor'")
                copy.commit()
                if (
                    ("auth_sessions" in tables and copy.execute("SELECT 1 FROM auth_sessions LIMIT 1").fetchone())
                    or ("live_confirmations" in tables and copy.execute(
                        "SELECT 1 FROM live_confirmations WHERE state='PREVIEW' LIMIT 1"
                    ).fetchone())
                    or copy.execute("SELECT 1 FROM app_kv WHERE key='live_monitor'").fetchone()
                ):
                    raise RuntimeError("Snapshot still contains operator authorizations")
                if copy.execute("PRAGMA foreign_key_check").fetchone():
                    raise RuntimeError("Invalid ledger references")
                if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RuntimeError("Invalid ledger snapshot")
                count = copy.execute("SELECT count(*) FROM positions").fetchone()[0]
                copy.execute("SELECT count(*) FROM app_kv").fetchone()
        tmp.replace(target)
        plain_sha = _sha256(target)
        manifest_entry = {
            "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "file": target.name,
            "size_bytes": target.stat().st_size,
            "sha256": plain_sha,
            "positions": count,
            "encrypted_file": None,
            "encrypted_sha256": None,
        }
        if encrypt_key_env:
            raw_key = (os.environ.get(encrypt_key_env) or "").strip()
            if not raw_key:
                raise RuntimeError(f"Encryption key env {encrypt_key_env} is not set")
            from cryptography.fernet import Fernet

            enc_target = Path(str(target) + ".enc")
            enc_target.write_bytes(Fernet(raw_key.encode("utf-8")).encrypt(target.read_bytes()))
            manifest_entry["encrypted_file"] = enc_target.name
            manifest_entry["encrypted_sha256"] = _sha256(enc_target)

        manifest_path = target.parent / "manifest.json"
        history = []
        if manifest_path.exists():
            try:
                history = json.loads(manifest_path.read_text(encoding="utf-8"))
            except Exception:
                history = []
        history.insert(0, manifest_entry)
        manifest_path.write_text(json.dumps(history[:100], ensure_ascii=False, indent=2), encoding="utf-8")
        print("verified", target.name, "positions", count, "sha256", plain_sha[:12])
        return manifest_entry
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, default=Path("data_store/ledger.db"))
    parser.add_argument("--target", type=Path)
    parser.add_argument("--encrypt-key-env", type=str, default=None)
    args = parser.parse_args()
    folder = Path.home() / "backups"
    backup(args.source, args.target or folder / f"ledger-{date.today()}.db", encrypt_key_env=args.encrypt_key_env)
    if not args.target:
        for path in folder.glob("ledger-????-??-??.db"):
            try:
                stamp = date.fromisoformat(path.stem[7:])
            except ValueError:
                continue
            if stamp < date.today() - timedelta(days=14):
                path.unlink()
