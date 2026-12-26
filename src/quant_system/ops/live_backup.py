"""Inventory and validate every manual-live ledger, including rotated account keys."""

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

REQUIRED = {
    "positions",
    "oms_orders",
    "strategy_intents",
    "order_fills",
    "live_confirmations",
    "app_kv",
    "exchange_closures",
}


def books(data_dir: Path) -> dict[str, Path]:
    root = data_dir / "okx_manual"
    if root.is_symlink():
        raise ValueError("实盘账户目录不能是链接")
    if not root.exists():
        return {}
    result = {}
    for account in sorted(root.iterdir()):
        db = account / "ledger.db"
        if (
            not re.fullmatch(r"[0-9a-f]{12}", account.name)
            or account.is_symlink()
            or not db.is_file()
            or db.is_symlink()
        ):
            raise ValueError("实盘账本缺失或目录结构异常")
        result[account.name] = db
    return result


def has_exposure(db):
    """Any unresolved ticket, OMS request or position forbids a silent handover."""
    return bool(
        (
            db.execute("SELECT 1 FROM positions WHERE status='OPEN' LIMIT 1").fetchone()
            or db.execute("""SELECT 1 FROM oms_orders WHERE state NOT IN
            ('CANCELED','REJECTED','FILLED','PARTIALLY_FILLED_CANCELED') LIMIT 1""").fetchone()
            or db.execute("""SELECT 1 FROM strategy_intents WHERE state IN
            ('SENDING','TIMEOUT_QUERY_FIRST','UNKNOWN_FROZEN','SUBMITTED') LIMIT 1""").fetchone()
            or db.execute("""SELECT 1 FROM live_confirmations c
            LEFT JOIN oms_orders o ON o.cl_ord_id=c.result
            LEFT JOIN exchange_closures x ON x.position_id=json_extract(c.payload,'$.order.position_id')
            WHERE c.state IN ('SENDING','VERIFYING','UNKNOWN','REDUCE_SUBMITTED')
            AND (x.event_key IS NULL OR json_extract(c.payload,'$.version')=2)
            AND (o.state IS NULL OR o.state NOT IN
            ('FILLED','CANCELED','REJECTED','PARTIALLY_FILLED_CANCELED')) LIMIT 1""").fetchone()
        )
    )


def has_active_books(data_dir):
    for path in books(Path(data_dir)).values():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            db.execute("BEGIN")
            if has_exposure(db):
                return True
    return False


def release_snapshot(data_dir):
    """Called under the dispatch lock before maintenance. Omit key fingerprints from logs."""
    if has_active_books(data_dir):
        raise ValueError("实盘存在持仓或未决交易，不能中断核对")
    result = {}
    for account, path in books(Path(data_dir)).items():
        inventory = _inventory(path)
        immutable = {
            k: inventory[k]
            for k in (
                "oms_orders",
                "positions",
                "order_fills",
                "live_confirmations",
                "strategy_intents",
                "exchange_closures",
            )
        }
        if any(v["rows"] for v in immutable.values()):
            result[account] = immutable
    return hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()


def _inventory(path: Path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if (
            db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()
            or not REQUIRED <= tables
        ):
            raise ValueError("实盘账本缺表或完整性错误")
        if db.execute(
            "SELECT 1 FROM oms_orders WHERE simulated!=0 OR simulated IS NULL LIMIT 1"
        ).fetchone():
            raise ValueError("实盘账本混入其他账户环境")
        result = {}
        for table in sorted(tables):
            if table.startswith("sqlite_"):
                continue
            if not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", table):
                raise ValueError("实盘账本数据表名称异常")
            where = "WHERE state != 'PREVIEW'" if table == "live_confirmations" else ""
            if table == "auth_sessions":
                where = "WHERE 0"
            if table == "app_kv":
                # Monitoring freshness is not transferable to the restored host.
                where = "WHERE key != 'live_monitor'"
            rows = db.execute(f"SELECT * FROM {table} {where} ORDER BY rowid")
            digest = hashlib.sha256()
            count = 0
            for row in rows:
                digest.update(json.dumps(row, ensure_ascii=False, allow_nan=False).encode() + b"\n")
                count += 1
            result[table] = {"rows": count, "digest": digest.hexdigest()}
        return result


def snapshot_live(data_dir: Path, target: Path, backup_sqlite):
    inventory = {}
    origins = books(data_dir)
    for account, source in origins.items():
        path = target / "okx_manual" / account / "ledger.db"
        path.parent.mkdir(mode=0o700, parents=True)
        backup_sqlite(source, path)
        with closing(sqlite3.connect(path)) as db:
            # A restored preview or a cached successful heartbeat must never authorize an order.
            db.execute("PRAGMA secure_delete=ON")
            db.execute("DELETE FROM live_confirmations WHERE state='PREVIEW'")
            db.execute("DELETE FROM app_kv WHERE key='live_monitor'")
            db.commit()
        inventory[account] = _inventory(path)
    if origins != books(data_dir):
        raise ValueError("备份过程中实盘账户清单变化，请重试")
    (target / "live_manifest.json").write_text(json.dumps(inventory, sort_keys=True))
    return len(inventory)


def verify_live(restored: Path, source: Path | None):
    manifest = restored / "live_manifest.json"
    expected = json.loads(manifest.read_text()) if manifest.exists() else {}
    actual = books(restored)
    if set(expected) != set(actual):
        return False, len(actual)
    for key, path in actual.items():
        if _inventory(path) != expected[key]:
            return False, len(actual)
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if (
                db.execute("SELECT 1 FROM auth_sessions LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM live_confirmations WHERE state='PREVIEW' LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM app_kv WHERE key='live_monitor'").fetchone()
            ):
                return False, len(actual)
    if source is not None:
        snapshot = {k: _inventory(db) for k, db in books(source).items()}
        if snapshot != expected:
            return False, len(actual)
    return True, len(actual)
