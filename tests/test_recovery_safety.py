"""Rehearsal evidence comes from a throwaway copy, never the active trading account."""

from __future__ import annotations

import json
import runpy
import sqlite3
import tarfile
from contextlib import closing
from io import BytesIO
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from test_round3_reliability import backup_worker as backup_worker  # noqa: PLC0414 - pytest fixture

from quant_system.ops import dr_rehearsal
from quant_system.ops.offsite_backup import (
    create_encrypted_state_bundle,
    verify_encrypted_backup_restore,
)


def prepare(worker):
    ledger = worker.ledger
    ledger.set_credit_enabled(True)
    ledger.save_okx_auto_config({"enabled": True, "max_daily_orders": 2})
    with ledger._connect() as db:
        db.execute(
            "INSERT INTO app_kv VALUES ('okx_auto_config', ?, 'now')",
            ('{"enabled":true}',),
        )
    token = ledger.create_auth_session("operator", "demo-only")
    return ledger, token


def snapshot(worker, tmp_path):
    key = Fernet.generate_key()
    folder = tmp_path / "snapshot"
    source = Path(worker.cfg.system.data_dir)
    out = create_encrypted_state_bundle(
        data_dir=source, backup_dir=folder, encrypt_key=key.decode()
    )
    return source, folder / out["encrypted_file"], key


def modified(tmp_path, original, key, mutate):
    temp = tmp_path / "copy"
    with tarfile.open(
        fileobj=BytesIO(Fernet(key).decrypt(original.read_bytes())), mode="r:gz"
    ) as tf:
        tf.extractall(temp, filter="data")
    with closing(sqlite3.connect(temp / "ledger.db")) as db:
        db.executescript(mutate)
    buf = BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path in sorted(temp.iterdir()):
            tf.add(path, arcname=path.name)
    dest = tmp_path / "legacy.enc"
    dest.write_bytes(Fernet(key).encrypt(buf.getvalue()))
    return dest


def test_release_snapshot_scrubs_sessions_but_preserves_trading_records(
    backup_worker, tmp_path
):
    ledger, token = prepare(backup_worker)
    path = tmp_path / "pre-release.db"
    save = runpy.run_path(
        str(Path(__file__).parents[1] / "scripts" / "backup_ledger.py")
    )["backup"]
    entry = save(Path(ledger.db_path), path)
    assert entry["sha256"] == dr_rehearsal.sha256_file(path)
    assert not path.stat().st_mode & 0o077
    with closing(sqlite3.connect(path)) as snapshot:
        assert not snapshot.execute("SELECT 1 FROM auth_sessions").fetchone()
        assert snapshot.execute(
            "SELECT json_extract(value_json, '$.enabled') FROM app_kv WHERE key='okx_auto'"
        ).fetchone() == (1,)
    assert ledger.verify_auth_session(token, "demo-only")
    assert ledger.get_okx_auto_config()["enabled"] and ledger.credit_enabled()


def test_isolated_rehearsal_reads_back_real_switches_before_reporting_success(
    backup_worker, tmp_path, monkeypatch
):
    ledger, token = prepare(backup_worker)
    path = tmp_path / "release.db"
    with closing(sqlite3.connect(path)) as snap, closing(ledger._connect()) as db:
        db.backup(snap)
        snap.execute("DELETE FROM auth_sessions")
        snap.commit()
    before = dr_rehearsal.sha256_file(path)
    # Inspect the actual file before the standard temporary directory is cleaned up.
    original = dr_rehearsal.tempfile.TemporaryDirectory.cleanup
    observed = {}

    def inspect(self):
        dest = Path(self.name) / "ledger.db"
        if dest.is_file() and Path(self.name).name.startswith("qsys_dr_"):
            with closing(sqlite3.connect(dest)) as db:
                observed.update(
                    {
                        k: json.loads(v)
                        for k, v in db.execute("SELECT key,value_json FROM app_kv")
                    }
                )
        original(self)

    monkeypatch.setattr(dr_rehearsal.tempfile.TemporaryDirectory, "cleanup", inspect)
    result = dr_rehearsal.rehearse_isolated_restore(backup_path=path)
    assert result["verified"] and result["auto_trading_forced_off"]
    assert all(
        observed[k]["enabled"] is False
        for k in ("okx_auto", "credit_auto", "okx_auto_config")
    )
    assert observed["okx_auto"]["max_daily_orders"] == 2
    assert (
        observed["kill_switch"]["active"]
        and observed["kill_switch"]["mode"] == "BLOCK_NEW_ORDERS"
    )
    assert result["new_orders_blocked"] and result["auth_sessions_empty"]
    assert dr_rehearsal.sha256_file(path) == before
    assert ledger.verify_auth_session(token, "demo-only")
    assert ledger.credit_enabled() and ledger.get_okx_auto_config()["enabled"]
    assert not ledger.get_kill_switch()["active"]


@pytest.mark.parametrize(
    "defect", ["old_session", "missing_tables", "malformed_setting", "changed_on_save"]
)
def test_single_database_rehearsal_refuses_unsafe_copies(
    backup_worker, tmp_path, defect
):
    ledger, token = prepare(backup_worker)
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as snap, closing(ledger._connect()) as db:
        if defect != "missing_tables":
            db.backup(snap)
            if defect != "old_session":
                snap.execute("DELETE FROM auth_sessions")
            if defect == "malformed_setting":
                snap.execute(
                    "UPDATE app_kv SET value_json='[]' WHERE key='credit_auto'"
                )
            if defect == "changed_on_save":
                snap.executescript("""
                    CREATE TRIGGER stuck AFTER UPDATE OF value_json ON app_kv WHEN NEW.key='credit_auto'
                    BEGIN UPDATE app_kv SET value_json='{"enabled":true}' WHERE key='credit_auto'; END;
                """)
            snap.commit()
    before = dr_rehearsal.sha256_file(path)
    result = dr_rehearsal.rehearse_isolated_restore(backup_path=path)
    assert not result["verified"]
    if defect == "old_session":
        assert result["auth_sessions_empty"] is False
    assert dr_rehearsal.sha256_file(path) == before
    assert ledger.verify_auth_session(token, "demo-only")


@pytest.mark.parametrize(
    "defect", ["old_session", "malformed_setting", "missing_orders", "orphan_row"]
)
def test_encrypted_archive_does_not_grant_recovery_for_bad_primary(
    backup_worker, tmp_path, defect
):
    ledger, token = prepare(backup_worker)
    _, original, key = snapshot(backup_worker, tmp_path)
    sql = {
        "old_session": "INSERT INTO auth_sessions VALUES ('test','name','old','',1,2);",
        "malformed_setting": "UPDATE app_kv SET value_json='null' WHERE key='okx_auto';",
        "missing_orders": "DROP TABLE oms_orders;",
        "orphan_row": """CREATE TABLE missing_ref (i INTEGER PRIMARY KEY);
            CREATE TABLE broken_child (parent INTEGER REFERENCES missing_ref(i));
            INSERT INTO broken_child VALUES (1);""",
    }[defect]
    artifact = modified(tmp_path, original, key, sql)
    before = dr_rehearsal.sha256_file(artifact)
    check = verify_encrypted_backup_restore(
        bundle_path=artifact, encrypt_key=key.decode(), second_independent_host=True
    )
    assert check["decrypted_fernet"]
    assert not check["dr_gate_passed"] and not check["restore_integrity_verified"]
    if defect == "old_session":
        assert not check["auth_sessions_empty"]
    assert dr_rehearsal.sha256_file(artifact) == before
    assert ledger.verify_auth_session(token, "demo-only")


def test_current_bundle_rehearsal_is_scoped_and_checks_same_count_changes(
    backup_worker, tmp_path
):
    ledger, token = prepare(backup_worker)
    source, artifact, key = snapshot(backup_worker, tmp_path)
    before = dr_rehearsal.sha256_file(artifact)

    def check():
        return verify_encrypted_backup_restore(
            bundle_path=artifact, encrypt_key=key.decode(), source_data_dir=source
        )

    original = check()
    assert original["restore_integrity_verified"] and not original["dr_gate_passed"]
    assert (
        original["auto_trading_forced_off"]
        and original["new_orders_blocked"]
        and original["auth_sessions_empty"]
    )
    assert ledger.get_okx_auto_config()["enabled"] and ledger.credit_enabled()
    assert ledger.verify_auth_session(token, "demo-only")
    with ledger._connect() as db:
        assert (
            db.execute("UPDATE market_accounts SET active_cash=active_cash-1").rowcount
            > 0
        )
    mismatch = check()
    assert not mismatch["restore_integrity_verified"]
    assert "market_accounts" in mismatch["row_parity"]["ledger.db"]["changed_tables"]
    assert dr_rehearsal.sha256_file(artifact) == before


@pytest.mark.parametrize("kind", ["PREVIEW", "live_monitor"])
def test_orphan_live_authority_is_not_recoverable_but_pending_receipts_survive(
    backup_worker, tmp_path, kind
):
    ledger = backup_worker.ledger
    old = tmp_path / "previous.db"
    with closing(ledger._connect()) as db, closing(sqlite3.connect(old)) as out:
        db.backup(out)
        out.execute(
            "CREATE TABLE live_confirmations(ticket TEXT PRIMARY KEY, state TEXT NOT NULL)"
        )
        out.execute("INSERT INTO live_confirmations VALUES ('reserved', 'SENDING')")
        if kind == "PREVIEW":
            out.execute(
                "INSERT INTO live_confirmations VALUES ('never-submitted', 'PREVIEW')"
            )
        else:
            out.execute("INSERT INTO app_kv VALUES ('live_monitor', '{}', 'now')")
        out.commit()
    before = dr_rehearsal.sha256_file(old)
    result = dr_rehearsal.rehearse_isolated_restore(backup_path=old)
    assert not result["verified"] and not result["live_authorizations_empty"]
    clean = tmp_path / "sanitized.db"
    save = runpy.run_path(
        str(Path(__file__).parents[1] / "scripts" / "backup_ledger.py")
    )["backup"]
    save(old, clean)
    with closing(sqlite3.connect(clean)) as db:
        assert db.execute("SELECT ticket,state FROM live_confirmations").fetchall() == [
            ("reserved", "SENDING")
        ]
        assert not db.execute(
            "SELECT 1 FROM app_kv WHERE key='live_monitor'"
        ).fetchone()
    assert dr_rehearsal.sha256_file(old) == before
    assert dr_rehearsal.rehearse_isolated_restore(backup_path=clean)[
        "live_authorizations_empty"
    ]


def test_a_copy_with_a_lost_shadow_database_cannot_match_the_source(
    backup_worker, tmp_path
):
    from quant_system.live.shadow_runner import ShadowObservationStore

    source, artifact, key = snapshot(backup_worker, tmp_path)
    ShadowObservationStore(source / "shadow_ledger.db")
    result = verify_encrypted_backup_restore(
        bundle_path=artifact, encrypt_key=key.decode(), source_data_dir=source
    )
    assert not result["restore_integrity_verified"]
    assert result["row_parity"]["shadow_ledger.db"]["error"] == "DATABASE_MISSING"


def test_unencrypted_archive_never_confirms_cross_host_recovery(
    backup_worker, tmp_path
):
    _, artifact, key = snapshot(backup_worker, tmp_path)
    plain = tmp_path / "old.tar.gz"
    plain.write_bytes(Fernet(key).decrypt(artifact.read_bytes()))
    result = verify_encrypted_backup_restore(
        bundle_path=plain, second_independent_host=True
    )
    assert result["restore_integrity_verified"] and not result["dr_gate_passed"]
