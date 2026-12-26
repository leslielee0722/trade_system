"""Verify trading controls on an isolated restore. Never open a trading service here."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Fixed names only. A directory containing a valid but unrelated SQLite DB is not a recovery.
ESSENTIAL = frozenset(
    {
        "positions",
        "app_kv",
        "market_accounts",
        "oms_orders",
        "strategy_intents",
        "order_fills",
    }
)
PRIMARY = (
    *sorted(ESSENTIAL),
    "worker_job_runs",
    "paper_decisions",
    "exchange_closures",
    "account_cashflows",
)
SHADOW = ("shadow_windows", "shadow_batches")
AUTOMATION = ("okx_auto", "credit_auto", "okx_auto_config")


def table_digests(db: sqlite3.Connection, tables: tuple[str, ...]) -> dict[str, str]:
    """Compare values as well as counts when given a same-instant reference."""
    result = {}
    for name in tables:
        if name not in PRIMARY and name not in SHADOW:
            raise ValueError("未知的恢复核对表")
        rows = db.execute(f"SELECT * FROM {name} ORDER BY rowid")
        digest = hashlib.sha256()
        digest.update(repr(tuple(col[0] for col in rows.description)).encode())
        for row in rows:
            digest.update(repr(tuple(row)).encode() + b"\n")
        result[name] = digest.hexdigest()
    return result


def _record(db, key):
    row = db.execute("SELECT value_json FROM app_kv WHERE key=?", (key,)).fetchone()
    if row is None:
        return {}
    value = json.loads(row[0])
    if not isinstance(value, dict):
        raise TypeError("无效的交易控制记录")
    return value


def _empty_sessions(db, tables):
    return (
        "auth_sessions" not in tables
        or db.execute("SELECT 1 FROM auth_sessions LIMIT 1").fetchone() is None
    )


def _empty_live_authorizations(db, tables):
    if (
        "live_confirmations" in tables
        and db.execute(
            "SELECT 1 FROM live_confirmations WHERE state='PREVIEW' LIMIT 1"
        ).fetchone()
    ):
        return False
    return (
        db.execute("SELECT 1 FROM app_kv WHERE key='live_monitor'").fetchone() is None
    )


def rehearse_controls(copy: Path) -> dict[str, Any]:
    """Only for the disposable working copy, after checking the original snapshot.

    The archive keeps account configuration for audit. An old archive with any
    session rows stays ineligible even after they are removed in this rehearsal.
    """
    result = {
        "auth_sessions_empty": False,
        "live_authorizations_empty": False,
        "auto_trading_forced_off": False,
        "new_orders_blocked": False,
        "controls_verified": False,
    }
    if not copy.is_file() or copy.is_symlink() or copy.stat().st_nlink != 1:
        return result
    uri = copy.resolve().as_uri()
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    try:
        with closing(sqlite3.connect(uri + "?mode=rw", uri=True)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if (
                not ESSENTIAL <= tables
                or db.execute("PRAGMA foreign_key_check").fetchone()
            ):
                return result
            result["auth_sessions_empty"] = _empty_sessions(db, tables)
            result["live_authorizations_empty"] = _empty_live_authorizations(db, tables)
            if "live_confirmations" in tables:
                db.execute("DELETE FROM live_confirmations WHERE state='PREVIEW'")
            db.execute("DELETE FROM app_kv WHERE key='live_monitor'")
            if "auth_sessions" in tables:
                db.execute("DELETE FROM auth_sessions")
            for key in (*AUTOMATION, "kill_switch"):
                value = _record(db, key)
                if key == "kill_switch":
                    value.update(active=True, mode="BLOCK_NEW_ORDERS", updated_at=stamp)
                    if not value.get("reason"):
                        value["reason"] = "隔离恢复演练"
                else:
                    if "enabled" in value and type(value["enabled"]) is not bool:
                        raise ValueError("自动交易开关无效")
                    value["enabled"] = False
                db.execute(
                    """INSERT INTO app_kv(key,value_json,updated_at) VALUES (?,?,?)
                    ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at""",
                    (
                        key,
                        json.dumps(value, ensure_ascii=False, allow_nan=False),
                        stamp,
                    ),
                )
        # Reopen the committed copy without write access. A successful UPDATE is not evidence of the final state.
        with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            result["auto_trading_forced_off"] = all(
                _record(db, k).get("enabled") is False for k in AUTOMATION
            )
            lock = _record(db, "kill_switch")
            result["new_orders_blocked"] = (
                lock.get("active") is True and lock.get("mode") == "BLOCK_NEW_ORDERS"
            )
            result["controls_verified"] = (
                result["auth_sessions_empty"]
                and _empty_sessions(db, tables)
                and result["live_authorizations_empty"]
                and _empty_live_authorizations(db, tables)
                and result["auto_trading_forced_off"]
                and result["new_orders_blocked"]
                and db.execute("PRAGMA foreign_key_check").fetchone() is None
            )
    except (sqlite3.DatabaseError, TypeError, ValueError, OverflowError):
        return result
    return result
