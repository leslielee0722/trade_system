"""Exercise real backup, restore and ptrade storage with isolated synthetic state."""

from __future__ import annotations

import hashlib
import json
import tarfile
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from cryptography.fernet import Fernet, InvalidToken
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_credit_paper import BASE, TODAY, Clock, Quotes, order

from quant_system.api import credit_paper
from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.data.providers import a_share
from quant_system.live.worker import QuantBackgroundWorker
from quant_system.live.watchdog import ExternalWatchdog
from quant_system.ops.offsite_backup import (
    create_encrypted_state_bundle,
    verify_encrypted_backup_restore,
)

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config/default.yaml"
CREDIT_FILES = ("state.json", "ledger.jsonl", "state_audit.jsonl")


@pytest.fixture
def backup_worker(tmp_path, monkeypatch):
    for key in (
        "QUANT_BACKUP_FERNET_KEY",
        "QUANT_OFFSITE_BACKUP_DIR",
        "QUANT_OFFSITE_PUT_URL",
        "QUANT_OFFSITE_RCLONE_TARGET",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("QUANT_BACKUP_DIR", str(tmp_path / "backups"))

    cfg = load_config(DEFAULT_CONFIG)
    data_dir = tmp_path / "data"
    cfg.system.data_dir = str(data_dir)
    cfg.system.reports_dir = str(tmp_path / "reports")
    config = tmp_path / "backup.json"
    config.write_text(cfg.model_dump_json())
    worker = QuantBackgroundWorker(config_path=config, env_path=tmp_path / ".env")

    monkeypatch.setattr(Clock, "day", TODAY)
    monkeypatch.setattr(credit_paper, "datetime", Clock)
    monkeypatch.setattr(
        credit_paper, "CreditQuotes", lambda *_args, **_kwargs: Quotes()
    )
    app = FastAPI()
    app.include_router(
        credit_paper.build_credit_router(
            data_dir, 200_000, worker.ledger.get_kill_switch, worker.ledger
        )
    )
    with TestClient(app) as client:
        response = client.post(BASE + "/init")
        assert response.status_code == 200
        record = order(client, "buy", response.json()["revision"])
        assert record.status_code == 200, record.text
        (opened,) = record.json()["orders"]
        assert opened["status"] == "filled"
        assert opened["qty"] == 100

    funding = data_dir / "okx_funding"
    funding.mkdir()
    pd.DataFrame(
        {
            "inst_id": ["BTC-USDT-SWAP"],
            "funding_time_ms": [1798156800000],
            "funding_time_utc": [pd.Timestamp("2026-12-25", tz="UTC")],
            "funding_rate": [0.0001],
        }
    ).to_parquet(funding / "synthetic.parquet", index=False)
    return worker


@pytest.mark.parametrize("relative_root", [False, True])
def test_encrypted_backup_restores_ptrade_trade_and_checks_source(
    backup_worker, tmp_path, monkeypatch, relative_root
):
    data = Path(backup_worker.cfg.system.data_dir)
    if relative_root:
        monkeypatch.chdir(data.parent)
        data = Path(data.name)
    destination = tmp_path / "backups"
    key = Fernet.generate_key()
    backup = create_encrypted_state_bundle(
        data_dir=data, backup_dir=destination, encrypt_key=key.decode()
    )
    artifact = destination / backup["encrypted_file"]
    assert artifact.name.endswith(".enc")
    assert {p.name for p in destination.iterdir()} == {
        artifact.name,
        "bundle_manifest.json",
    }
    assert artifact.stat().st_mode & 0o077 == 0
    assert (
        backup["encrypted_sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()
    )
    assert backup["offsite_status"] == "LOCAL_VERIFIED_OFFSITE_UNCONFIGURED"
    plain = Fernet(key).decrypt(artifact.read_bytes())
    assert hashlib.sha256(plain).hexdigest() == backup["plaintext_sha256"]
    with tarfile.open(fileobj=BytesIO(plain), mode="r:gz") as archive:
        for filename in CREDIT_FILES:
            path = f"credit_paper/data/{filename}"
            assert archive.extractfile(path).read() == (data / path).read_bytes()
        (trade,) = (
            archive.extractfile("credit_paper/data/ledger.jsonl").read().splitlines()
        )
        assert json.loads(trade)["status"] == "filled"
        assert not any("/." in name for name in archive.getnames())

    result = verify_encrypted_backup_restore(
        bundle_path=artifact, encrypt_key=key.decode(), source_data_dir=data
    )
    assert result["decrypted_fernet"]
    assert result["credit_paper_verified"]
    assert result["sqlite_integrity"]["ledger.db"]["integrity_ok"]
    assert result["restore_integrity_verified"]
    assert not result["dr_gate_passed"]

    # Audit bytes can change without changing the state checkpoint's fill count.
    audit = data / "credit_paper/data/state_audit.jsonl"
    first_line = audit.read_bytes().splitlines(keepends=True)[0]
    with audit.open("ab") as out:
        out.write(first_line)
    result = verify_encrypted_backup_restore(
        bundle_path=artifact, encrypt_key=key.decode(), source_data_dir=data
    )
    assert not result["credit_paper_verified"]
    assert not result["restore_integrity_verified"]


@pytest.mark.parametrize("defect", [None, "date", "rate", "duplicate", "missing_file"])
def test_restore_production_funding_files(backup_worker, tmp_path, defect):
    from quant_system.data.funding_archiver import merge_funding_frames

    data = Path(backup_worker.cfg.system.data_dir)
    funding = data / "okx_funding"
    incoming = pd.DataFrame({"funding_time_ms": [1798156800000], "rate": [-0.0001]})
    incoming["timestamp"] = pd.to_datetime(incoming["funding_time_ms"], unit="ms")
    incoming["date"] = incoming["timestamp"].dt.normalize()
    df = merge_funding_frames(pd.DataFrame(), incoming)
    if defect == "date":
        df["date"] += pd.Timedelta(days=1)
    elif defect == "rate":
        df["rate"] = float("inf")
    elif defect == "duplicate":
        df = pd.concat([df, df], ignore_index=True)
    df.to_parquet(funding / "BTC-USDT-SWAP.parquet", index=False)
    key = Fernet.generate_key().decode()
    dest = tmp_path / "bundles"
    bundle = create_encrypted_state_bundle(data_dir=data, backup_dir=dest, encrypt_key=key)
    if defect == "missing_file":
        df.to_parquet(funding / "ETH-USDT-SWAP.parquet", index=False)
    result = verify_encrypted_backup_restore(
        bundle_path=dest / bundle["encrypted_file"], encrypt_key=key, source_data_dir=data
    )
    assert result["funding_archive_verified"] is (defect is None)
    assert result["restore_integrity_verified"] is (defect is None)


def test_watchdog_encrypted_bundle_integrity_and_recovery(backup_worker, tmp_path, monkeypatch):
    wd = ExternalWatchdog(backup_worker.ledger)
    directory = tmp_path / "backups"
    directory.mkdir()
    (directory / "recent.db").write_bytes(b"legacy snapshot")
    now = datetime.now(timezone.utc)
    assert wd._backup_health(now)[1] == "MISSING_BUNDLE"
    monkeypatch.setenv("QUANT_BACKUP_FERNET_KEY", Fernet.generate_key().decode())
    run = backup_worker.run_backup_job()
    assert run["status"] == "COMPLETED"
    manifest = directory / "bundle_manifest.json"
    entry = json.loads(manifest.read_text())[0]
    when = datetime.fromisoformat(entry["created_at_utc"].replace("Z", "+00:00"))
    assert wd._backup_health(when + timedelta(hours=26))[1] == "OK"
    for delta in (timedelta(hours=26, seconds=1), timedelta(seconds=-1)):
        assert wd._backup_health(when + delta)[1] == "STALE_OR_FUTURE"
    archive = directory / entry["encrypted_file"]
    original = archive.read_bytes()
    archive.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    assert wd._backup_health(when)[1] == "CHECKSUM_MISMATCH"
    archive.write_bytes(original)
    for overrides, expected in [
        ({"credit_paper_included": False}, "MISSING_CREDIT_ACCOUNT"),
        ({"offsite_status": "OFFSITE_SYNC_FAILED"}, "OFFSITE_SYNC_FAILED"),
        ({"encrypted_file": "../untrusted.enc"}, "MISSING_BUNDLE"),
    ]:
        manifest.write_text(json.dumps([{**entry, **overrides}]))
        assert wd._backup_health(when)[1] == expected
    manifest.write_text("malformed")
    assert wd._backup_health(when)[1] == "MISSING_BUNDLE"
    manifest.write_text(json.dumps([entry]))
    assert wd._backup_health(when)[1] == "OK"
    monkeypatch.delenv("QUANT_BACKUP_FERNET_KEY")
    assert backup_worker.run_backup_job()["status"] == "FAILED"
    assert wd._backup_health(when)[1] == "JOB_FAILED"


def test_watchdog_storage_faults_coalesce_and_clear(backup_worker, monkeypatch):
    wd = ExternalWatchdog(backup_worker.ledger)
    disk = SimpleNamespace(used=81, free=9, total=100)
    monkeypatch.setattr("quant_system.live.watchdog.shutil.disk_usage", lambda _: disk)
    def check(record=True):
        return wd.inspect(enforce_block_on_stale_protection=False, record_operational_alerts=record)

    def alerts():
        with wd.ledger._connect() as db:
            return [tuple(r) for r in db.execute(
                "SELECT dedup_key, occurrence_count, resolved FROM alerts "
                "WHERE dedup_key IN ('WATCHDOG:BACKUP','WATCHDOG:DISK') ORDER BY dedup_key"
            )]

    assert check(False)["disk_used_pct"] == 90
    assert not alerts()
    assert check()["backup_status"] == "MISSING_BUNDLE"
    assert check()["disk_warning"]
    assert alerts() == [("WATCHDOG:BACKUP", 2, 0), ("WATCHDOG:DISK", 2, 0)]
    disk.free = 19
    monkeypatch.setenv("QUANT_BACKUP_FERNET_KEY", Fernet.generate_key().decode())
    assert backup_worker.run_backup_job()["status"] == "COMPLETED"
    assert check()["backup_status"] == "OK"
    assert alerts() == [("WATCHDOG:BACKUP", 2, 1), ("WATCHDOG:DISK", 2, 1)]


def test_watchdog_distinguishes_history_from_missing_current_scans(backup_worker, monkeypatch):
    ledger = backup_worker.ledger
    cfg = ledger.config
    wd = ExternalWatchdog(ledger)
    now = datetime(2026, 12, 25, 9, 30, tzinfo=timezone.utc)

    def inspect():
        return wd.inspect(now_dt=now, enforce_block_on_stale_protection=False, record_operational_alerts=True)

    def seed(market, day, complete):
        with ledger._connect() as db:
            db.execute(
                "INSERT INTO scan_jobs(job_id,market,target_close_date,scheduled_at,rule_version,"
                "config_hash,trigger_type,status,is_complete_coverage,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (market + day, market, day, now.isoformat(), cfg.framework.rule_version, cfg.config_hash(),
                 "SCHEDULED", "COMPLETED" if complete else "DEGRADED", int(complete), now.isoformat()),
            )

    missing = inspect()
    assert not missing["axes"]["market_data_fresh"]
    assert missing["scan_unfinished_count"] == 0
    assert "A_SHARE:2026-12-25:OVERDUE_NO_JOB" in missing["scan_gaps"]
    seed("A_SHARE", "2026-12-23", False)
    for market, info in missing["scan_current"].items():
        seed(market, info["expected_close_date"], True)
    recovered = inspect()
    assert recovered["axes"]["market_data_fresh"]
    assert recovered["scan_history_incomplete_count"] == 1
    assert recovered["scan_history_incomplete_recent"][0]["target_close_date"] == "2026-12-23"
    with ledger._connect() as db:
        assert db.execute("SELECT resolved FROM alerts WHERE dedup_key='WATCHDOG:SCAN_COVERAGE'").fetchone()[0] == 1
        db.execute("UPDATE scan_jobs SET is_complete_coverage=0 WHERE job_id='A_SHARE2026-12-25'")
    incomplete = inspect()
    assert not incomplete["axes"]["market_data_fresh"] and incomplete["scan_gaps"]
    assert incomplete["scan_history_incomplete_count"] == 1
    monkeypatch.setattr(ledger, "get_scan_coverage_summary", lambda **kw: 1 / 0)
    failed = inspect()
    assert not failed["scan_coverage_verified"] and not failed["axes"]["market_data_fresh"]
    assert failed["scan_history_incomplete_count"] is None


def test_watchdog_legacy_snapshot_excludes_wal(backup_worker, tmp_path, monkeypatch):
    monkeypatch.delenv("QUANT_BACKUP_DIR")
    wd = ExternalWatchdog(backup_worker.ledger)
    now = datetime.now(timezone.utc)
    assert wd._backup_health(now)[1] == "NOT_MONITORED"
    wd = ExternalWatchdog(backup_worker.ledger, backup_dir=tmp_path)
    (tmp_path / "backup.db-wal").write_bytes(b"active")
    assert wd._backup_health(now)[1] == "MISSING_SNAPSHOT"
    (tmp_path / "backup.db.enc").write_bytes(b"legacy")
    assert wd._backup_health(datetime.now(timezone.utc) + timedelta(seconds=1))[1] == "OK"


def test_encrypted_backup_blocks_diverged_paper_ledger(backup_worker, tmp_path):
    data = Path(backup_worker.cfg.system.data_dir)
    trade_file = data / "credit_paper/data/ledger.jsonl"
    (line,) = trade_file.read_bytes().splitlines(keepends=True)
    with trade_file.open("ab") as out:
        out.write(line)
    destination = tmp_path / "backups"
    with pytest.raises(ValueError, match="模拟账户与流水不一致"):
        create_encrypted_state_bundle(
            data_dir=data,
            backup_dir=destination,
            encrypt_key=Fernet.generate_key().decode(),
        )
    assert not list(destination.iterdir())


def test_worker_backup_requires_key_and_keeps_only_ciphertext(
    backup_worker, tmp_path, monkeypatch
):
    data = Path(backup_worker.cfg.system.data_dir)
    destination = tmp_path / "backups"
    failed = backup_worker.run_backup_job()
    assert failed["status"] == "FAILED", failed
    assert "QUANT_BACKUP_FERNET_KEY" in failed["error_detail"]
    assert failed["orders_delta"] == failed["intents_delta"] == 0
    assert not list(destination.glob("*"))

    key = Fernet.generate_key()
    monkeypatch.setenv("QUANT_BACKUP_FERNET_KEY", key.decode())
    completed = backup_worker.run_backup_job()
    assert completed["status"] == "COMPLETED", completed
    assert completed["orders_delta"] == completed["intents_delta"] == 0
    artifact = destination / completed["detail"]["encrypted_file"]
    assert artifact.parent == destination
    assert {p.name for p in destination.iterdir()} == {
        artifact.name,
        "bundle_manifest.json",
    }
    with pytest.raises(InvalidToken):
        verify_encrypted_backup_restore(
            bundle_path=artifact, encrypt_key=Fernet.generate_key().decode()
        )
    result = verify_encrypted_backup_restore(bundle_path=artifact)
    assert result["credit_paper_verified"]
    assert result["restore_integrity_verified"]

    # A completed backup run is logged after its own SQLite snapshot.
    compared = verify_encrypted_backup_restore(
        bundle_path=artifact, source_data_dir=data
    )
    assert compared["credit_paper_verified"]
    assert not compared["restore_integrity_verified"]
    parity = compared["row_parity"]["ledger.db"]
    source = dict(parity["source_counts"])
    restored = parity["restored_counts"]
    assert source.pop("worker_job_runs") == restored["worker_job_runs"] + 1
    assert source == {
        key: value for key, value in restored.items() if key != "worker_job_runs"
    }


ETF = "sh510300"
PREVIOUS = "2026-12-24"
TARGET = "2026-12-25"
AFTER_CLOSE = pd.Timestamp(TARGET + " 15:20", tz="Asia/Shanghai")


@pytest.fixture
def etf_tail(monkeypatch):
    long_table = pd.DataFrame(
        {
            "open": [4.0, 4.006],
            "close": [4.001, 4.006],
            "high": [4.015, 4.015],
            "low": [3.99, 3.992],
            "volume": [208_000.0, 209_000.0],
            "turnover": [832_000.0, 836_000.0],
            "bar_source": ["etf:tencent:qfq", "etf:tencent:qfq"],
        },
        index=pd.DatetimeIndex(["2026-12-23", PREVIOUS], name="timestamp"),
    )
    rows = [
        [PREVIOUS, "4.006", "4.006", "4.015", "3.992", "2090", {}, "1.0", "84"],
        [TARGET, "4.002", "3.978", "4.026", "3.978", "1000", {}, "1.0", "40"],
    ]
    response = {"data": {ETF: {"qfqday": rows}}}
    requests_seen = []

    def get(url, params, timeout):
        assert url == a_share.ETF_RECENT_URL
        assert params == {"param": f"{ETF},day,,,10,qfq"}
        assert timeout == (3, 6)
        requests_seen.append(params)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: response)

    monkeypatch.setattr(a_share.requests, "get", get)
    return long_table, rows, response, requests_seen


def test_etf_tail_appends_only_confirmed_qfq_with_native_price_precision(etf_tail):
    history, rows, _, requests_seen = etf_tail
    extended = a_share._extend_etf_tail(
        history, ETF, pd.Timestamp(TARGET), now=AFTER_CLOSE
    )
    assert len(requests_seen) == 1
    assert list(extended.index.strftime("%Y-%m-%d")) == ["2026-12-23", PREVIOUS, TARGET]
    pd.testing.assert_frame_equal(extended.iloc[:-1], history)
    actual = extended.iloc[-1]
    assert list(actual[["open", "close", "high", "low"]]) == [
        4.002,
        3.978,
        4.026,
        3.978,
    ]
    assert actual["volume"] == 100 * float(rows[-1][5])
    assert actual["turnover"] == 10_000 * float(rows[-1][8])
    assert actual["bar_source"] == "etf:tencent:qfq:recent"


@pytest.mark.parametrize(
    "condition", ["session-open", "requested-end", "history-gap", "already-fresh"]
)
def test_etf_tail_skips_unneeded_or_unconfirmed_request(etf_tail, condition):
    history, _, _, requests_seen = etf_tail
    end = pd.Timestamp(TARGET)
    now = AFTER_CLOSE
    if condition == "session-open":
        now = pd.Timestamp(TARGET + " 14:59", tz="Asia/Shanghai")
    elif condition == "requested-end":
        end = pd.Timestamp(PREVIOUS)
    elif condition == "history-gap":
        history = history.iloc[:-1]
    elif condition == "already-fresh":
        history.index = pd.DatetimeIndex([PREVIOUS, TARGET], name=history.index.name)
    actual = a_share._extend_etf_tail(history, ETF, end, now=now)
    pd.testing.assert_frame_equal(actual, history)
    assert not requests_seen


@pytest.mark.parametrize(
    "defect",
    [
        "unadjusted-only",
        "previous-close-mismatch",
        "future-date",
        "duplicate-date",
        "wrong-low",
        "zero-volume",
        "missing-turnover",
        "out-of-range-turnover",
        "nonfinite-turnover",
    ],
)
def test_etf_tail_preserves_qfq_history_when_short_window_is_inconsistent(
    etf_tail, defect
):
    history, rows, response, requests_seen = etf_tail
    if defect == "unadjusted-only":
        response["data"][ETF]["day"] = response["data"][ETF].pop("qfqday")
    elif defect == "previous-close-mismatch":
        rows[0][2] = "4.005"
    elif defect == "future-date":
        rows[-1][0] = "2026-12-28"
    elif defect == "duplicate-date":
        rows.append(list(rows[-1]))
    elif defect == "wrong-low":
        rows[-1][4] = "4.05"
    elif defect == "zero-volume":
        rows[-1][5] = "0"
    elif defect == "missing-turnover":
        del rows[-1][8:]
    elif defect == "out-of-range-turnover":
        rows[-1][8] = "50"
    elif defect == "nonfinite-turnover":
        rows[-1][8] = "NaN"

    actual = a_share._extend_etf_tail(
        history, ETF, pd.Timestamp(TARGET), now=AFTER_CLOSE
    )
    assert len(requests_seen) == 1
    pd.testing.assert_frame_equal(actual, history)


def test_worker_vault_key_and_status_endpoint_are_usable_without_exposing_key(
    backup_worker, tmp_path
):
    key = Fernet.generate_key().decode()
    env_path = tmp_path / ".env"
    env_path.write_text("QUANT_BACKUP_FERNET_KEY=" + key + "\n", encoding="utf-8")
    completed = backup_worker.run_backup_job()
    assert completed["status"] == "COMPLETED", completed
    app = create_app(
        tmp_path / "backup.json", enable_scheduler=False, env_path=env_path
    )
    with TestClient(app) as client:
        response = client.get("/api/ops/backup-status")
    assert response.status_code == 200, response.text
    status = response.json()
    assert status["encryption_configured"] is True
    assert status["encrypted_file_present"] is True
    assert status["checksum_ok"] is True
    assert status["fresh"] is True
    assert status["last_job_status"] == "COMPLETED"
    assert status["credit_account_present"] is True
    assert status["latest_bundle"]["credit_paper_included"] is True
    assert (
        status["latest_bundle"]["encrypted_file"]
        == completed["detail"]["encrypted_file"]
    )
    assert key not in response.text


def test_failed_offsite_backup_degrades_worker_but_keeps_ciphertext(
    backup_worker, tmp_path, monkeypatch
):
    key = Fernet.generate_key().decode()
    invalid_target = tmp_path / "existing-regular-file"
    invalid_target.write_text("not a directory")
    monkeypatch.setenv("QUANT_BACKUP_FERNET_KEY", key)
    monkeypatch.setenv("QUANT_OFFSITE_BACKUP_DIR", str(invalid_target))
    job = backup_worker.run_backup_job()
    assert job["status"] == "DEGRADED", job
    assert job["detail"]["offsite_status"] == "OFFSITE_SYNC_FAILED"
    b_dir = tmp_path / "backups"
    artifact = b_dir / job["detail"]["encrypted_file"]
    assert {p.name for p in b_dir.iterdir()} == {artifact.name, "bundle_manifest.json"}
    assert verify_encrypted_backup_restore(bundle_path=artifact, encrypt_key=key)[
        "credit_paper_verified"
    ]
    assert invalid_target.read_text() == "not a directory"


def test_backup_rejects_armed_as01_if_paper_account_files_are_missing(
    backup_worker, tmp_path
):
    backup_worker.ledger.set_credit_enabled(True)
    data = Path(backup_worker.cfg.system.data_dir)
    for filename in CREDIT_FILES:
        (data / "credit_paper/data" / filename).unlink()
    b_dir = tmp_path / "backups"
    with pytest.raises(ValueError, match="模拟账户文件缺失"):
        create_encrypted_state_bundle(
            data_dir=data,
            backup_dir=b_dir,
            encrypt_key=Fernet.generate_key().decode(),
        )
    assert not list(b_dir.iterdir())


def test_failed_credit_auto_is_critical_until_worker_job_recovers(
    backup_worker, monkeypatch
):
    from quant_system.live.worker import CreditAuto, read_worker_heartbeat

    def fail(_self):
        raise OSError("synthetic quote acquisition failure")

    backup_worker.ledger.set_credit_enabled(True)
    monkeypatch.setattr(CreditAuto, "run", fail)
    failed = backup_worker.run_credit_auto()
    assert failed["status"] == "FAILED", failed
    backup_worker.write_heartbeat()
    pulse = read_worker_heartbeat(backup_worker.ledger)
    assert "credit_auto" in pulse["failed_critical_jobs"]
    assert not pulse["healthy"]

    monkeypatch.setattr(CreditAuto, "run", lambda _self: "NO_ACTION")
    recovered = backup_worker.run_credit_auto()
    assert recovered["status"] == "COMPLETED", recovered
    backup_worker.write_heartbeat()
    pulse = read_worker_heartbeat(backup_worker.ledger)
    assert "credit_auto" not in pulse["failed_critical_jobs"]
