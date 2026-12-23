"""Isolated Shadow Runner & Daily Shadow Observation Reporter (T15 + T19 Hardened).

Uses a strictly separate SQLite shadow DB (`shadow_ledger.db`) with ZERO write permissions
to live execution adapters or trading ledgers.

T19 Guarantees:
- Strictly read-only `inspect_readonly()` NEVER creates or migrates missing DB files.
- Independently enumerates expected windows from active config + verified trading calendar
  (`market_clock.expected_sessions`) so missed full days (no job ever created) are ALWAYS flagged.
- Unknown calendar coverage sets `denominator_known=False` and `on_time_rate_pct=None` (never fakes 100%).
- Isolates records by `(batch_id, environment, rule_version, config_hash, market, target_close_date)`;
  legacy rows are preserved separately and never mixed into a new version's observation batch.
- Disabled markets (e.g. US_STOCK when paused) return `NOT_APPLICABLE` and never block enabled markets.
- Records first executable quote/source/conditions (or explicit `quote_missing_reason`) and separates
  `UNVERIFIED` decision diffs from verified zero-diff windows.
- Drills require linked chronological evidence (`fault_started_at <= detected_at <= recovered_at`,
  `backfill_job_id`, `orders_emitted == 0`); a bare `--record-drill` name/note NEVER passes a drill.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3
from typing import Any
import uuid

import pandas as pd

from quant_system.core.models import Market
from quant_system.live.market_clock import expected_sessions


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_batch_id(environment: str = "paper", rule_version: str = "", config_hash: str = "") -> str:
    if not rule_version and not config_hash:
        return "default"
    return f"{environment}:{rule_version}:{config_hash}"


def _verify_drill_evidence(
    *,
    passed: bool,
    fault_started_at: str | None,
    detected_at: str | None,
    recovered_at: str | None,
    backfill_job_id: str | None,
    orders_emitted: int | None,
) -> tuple[bool, str]:
    if not passed:
        return False, "演练标记为未通过"
    if not (fault_started_at and detected_at and recovered_at):
        return False, "缺少完整故障时间线 (fault_started_at/detected_at/recovered_at)"
    if not backfill_job_id or not str(backfill_job_id).strip():
        return False, "缺少关联补扫/恢复任务编号 (backfill_job_id)"
    if orders_emitted is None or int(orders_emitted) != 0:
        return False, f"演练期间委托计数非零或缺失 (orders_emitted={orders_emitted})"
    try:
        t0 = pd.Timestamp(fault_started_at)
        t1 = pd.Timestamp(detected_at)
        t2 = pd.Timestamp(recovered_at)
        t0 = t0.tz_convert("UTC") if t0.tzinfo else t0.tz_localize("UTC")
        t1 = t1.tz_convert("UTC") if t1.tzinfo else t1.tz_localize("UTC")
        t2 = t2.tz_convert("UTC") if t2.tzinfo else t2.tz_localize("UTC")
        if not (t0 <= t1 <= t2):
            return False, "故障时间线顺序非法 (要求 fault_started_at <= detected_at <= recovered_at)"
    except Exception:
        return False, "故障时间戳格式无法解析"
    return True, "OK"


class ShadowObservationStore:
    """Strictly isolated read-only-execution shadow observation database."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_schema(self) -> None:
        # Backup before additive v1 -> v2 schema migration if an existing DB lacks `batch_id`
        needs_backup = False
        if self.db_path.exists() and self.db_path.stat().st_size > 0:
            try:
                with sqlite3.connect(self.db_path, timeout=3.0) as chk:
                    tbls = {str(r[0]) for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    if "shadow_windows" in tbls:
                        cols = {str(r[1]) for r in chk.execute("PRAGMA table_info(shadow_windows)").fetchall()}
                        if "batch_id" not in cols:
                            needs_backup = True
            except sqlite3.Error:
                needs_backup = False
        if needs_backup:
            bak = self.db_path.with_suffix(f".pre_t19_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.bak")
            if not bak.exists():
                shutil.copyfile(self.db_path, bak)

        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS shadow_batches (
                    batch_id TEXT PRIMARY KEY,
                    environment TEXT NOT NULL DEFAULT '',
                    rule_version TEXT NOT NULL DEFAULT '',
                    config_hash TEXT NOT NULL DEFAULT '',
                    start_date TEXT NOT NULL,
                    enabled_markets_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS shadow_windows (
                    window_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL DEFAULT 'LEGACY_UNATTRIBUTED',
                    environment TEXT NOT NULL DEFAULT '',
                    rule_version TEXT NOT NULL DEFAULT '',
                    config_hash TEXT NOT NULL DEFAULT '',
                    observed_date TEXT NOT NULL,
                    market TEXT NOT NULL,
                    target_close_date TEXT NOT NULL,
                    event_time_utc TEXT NOT NULL DEFAULT '',
                    first_seen_at TEXT NOT NULL DEFAULT '',
                    recovered_at TEXT,
                    on_time INTEGER NOT NULL DEFAULT 1,
                    delayed_recovered INTEGER NOT NULL DEFAULT 0,
                    still_missing INTEGER NOT NULL DEFAULT 0,
                    warmup_insufficient_count INTEGER NOT NULL DEFAULT 0,
                    valid_signals_count INTEGER NOT NULL DEFAULT 0,
                    risk_rejected_count INTEGER NOT NULL DEFAULT 0,
                    expired_signals_count INTEGER NOT NULL DEFAULT 0,
                    duplicate_intents_count INTEGER NOT NULL DEFAULT 0,
                    replay_diffs_count INTEGER NOT NULL DEFAULT 0,
                    decision_diff_verified INTEGER NOT NULL DEFAULT 0,
                    recorded_at TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    UNIQUE(batch_id, market, target_close_date)
                );

                CREATE TABLE IF NOT EXISTS shadow_intents (
                    shadow_intent_id TEXT PRIMARY KEY,
                    window_id TEXT NOT NULL DEFAULT '',
                    batch_id TEXT NOT NULL DEFAULT 'LEGACY_UNATTRIBUTED',
                    environment TEXT NOT NULL DEFAULT '',
                    rule_version TEXT NOT NULL DEFAULT '',
                    config_hash TEXT NOT NULL DEFAULT '',
                    observed_date TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    signal_price REAL NOT NULL,
                    first_executable_time_utc TEXT,
                    first_executable_price REAL,
                    quote_source TEXT NOT NULL DEFAULT '',
                    quote_conditions TEXT NOT NULL DEFAULT '',
                    risk_decision TEXT NOT NULL,
                    missing_reason TEXT NOT NULL DEFAULT '',
                    decision_diff_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
                    recorded_at TEXT NOT NULL,
                    UNIQUE(batch_id, market, symbol, observed_date, direction)
                );

                CREATE TABLE IF NOT EXISTS shadow_drills (
                    drill_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL DEFAULT 'LEGACY_UNATTRIBUTED',
                    drill_type TEXT NOT NULL,
                    executed_at TEXT NOT NULL,
                    passed INTEGER NOT NULL,
                    fault_started_at TEXT,
                    detected_at TEXT,
                    recovered_at TEXT,
                    backfill_job_id TEXT,
                    orders_emitted INTEGER,
                    evidence_verified INTEGER NOT NULL DEFAULT 0,
                    verification_reason TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT ''
                );
                """
            )
            # Additive column migration for pre-T19 DBs (preserves all legacy rows under LEGACY_UNATTRIBUTED!)
            self._ensure_columns(
                conn,
                "shadow_windows",
                {
                    "batch_id": "TEXT NOT NULL DEFAULT 'LEGACY_UNATTRIBUTED'",
                    "environment": "TEXT NOT NULL DEFAULT ''",
                    "rule_version": "TEXT NOT NULL DEFAULT ''",
                    "config_hash": "TEXT NOT NULL DEFAULT ''",
                    "event_time_utc": "TEXT NOT NULL DEFAULT ''",
                    "first_seen_at": "TEXT NOT NULL DEFAULT ''",
                    "recovered_at": "TEXT",
                    "decision_diff_verified": "INTEGER NOT NULL DEFAULT 0",
                },
            )
            self._ensure_columns(
                conn,
                "shadow_intents",
                {
                    "window_id": "TEXT NOT NULL DEFAULT ''",
                    "batch_id": "TEXT NOT NULL DEFAULT 'LEGACY_UNATTRIBUTED'",
                    "environment": "TEXT NOT NULL DEFAULT ''",
                    "rule_version": "TEXT NOT NULL DEFAULT ''",
                    "config_hash": "TEXT NOT NULL DEFAULT ''",
                    "quote_source": "TEXT NOT NULL DEFAULT ''",
                    "quote_conditions": "TEXT NOT NULL DEFAULT ''",
                    "decision_diff_status": "TEXT NOT NULL DEFAULT 'UNVERIFIED'",
                },
            )
            self._ensure_columns(
                conn,
                "shadow_drills",
                {
                    "batch_id": "TEXT NOT NULL DEFAULT 'LEGACY_UNATTRIBUTED'",
                    "fault_started_at": "TEXT",
                    "detected_at": "TEXT",
                    "recovered_at": "TEXT",
                    "backfill_job_id": "TEXT",
                    "orders_emitted": "INTEGER",
                    "evidence_verified": "INTEGER NOT NULL DEFAULT 0",
                    "verification_reason": "TEXT NOT NULL DEFAULT ''",
                },
            )

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection, table: str, additions: dict[str, str]) -> None:
        existing = {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for col, ddl in additions.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    def register_batch(
        self,
        *,
        batch_id: str | None = None,
        environment: str = "paper",
        rule_version: str = "",
        config_hash: str = "",
        start_date: str,
        enabled_markets: list[str] | None = None,
    ) -> dict[str, Any]:
        """Persist observation batch metadata & earliest start_date so 0-record batches still flag missed sessions (T30)."""
        now = _utc_now()
        eff_batch = batch_id or make_batch_id(environment, rule_version, config_hash)
        en_json = json.dumps(sorted(enabled_markets or []), ensure_ascii=False)
        with self._connect() as conn:
            prev = conn.execute(
                "SELECT start_date, enabled_markets_json, created_at FROM shadow_batches WHERE batch_id = ?",
                (eff_batch,),
            ).fetchone()
            eff_start = min(str(prev["start_date"]), start_date) if prev is not None and prev["start_date"] else start_date
            created_at = str(prev["created_at"]) if prev is not None else now
            if prev is not None and not enabled_markets:
                en_json = str(prev["enabled_markets_json"] or "[]")
            conn.execute(
                """
                INSERT OR REPLACE INTO shadow_batches (
                    batch_id, environment, rule_version, config_hash,
                    start_date, enabled_markets_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (eff_batch, environment, rule_version, config_hash, eff_start, en_json, created_at, now),
            )
        return {
            "batch_id": eff_batch,
            "environment": environment,
            "rule_version": rule_version,
            "config_hash": config_hash,
            "start_date": eff_start,
            "enabled_markets": json.loads(en_json),
        }

    def record_window(
        self,
        *,
        observed_date: str,
        market: str,
        target_close_date: str,
        on_time: bool,
        delayed_recovered: bool = False,
        still_missing: bool = False,
        warmup_insufficient_count: int = 0,
        valid_signals_count: int = 0,
        risk_rejected_count: int = 0,
        expired_signals_count: int = 0,
        duplicate_intents_count: int = 0,
        replay_diffs_count: int = 0,
        decision_diff_verified: bool = False,
        batch_id: str | None = None,
        environment: str = "paper",
        rule_version: str = "",
        config_hash: str = "",
        event_time_utc: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a version-isolated shadow window; recovery preserves the original `on_time=0` delay fact."""
        now = _utc_now()
        eff_batch = batch_id or make_batch_id(environment, rule_version, config_hash)
        wid = f"shw_{eff_batch}_{market}_{target_close_date}"
        ev_utc = event_time_utc or now
        with self._connect() as conn:
            prev = conn.execute(
                "SELECT window_id, on_time, first_seen_at, decision_diff_verified FROM shadow_windows WHERE batch_id = ? AND market = ? AND target_close_date = ?",
                (eff_batch, market, target_close_date),
            ).fetchone()
            # Never erase an original delay when a later recovery succeeds!
            eff_on_time = int(prev["on_time"]) if (prev is not None and int(prev["on_time"]) == 0) else int(on_time)
            eff_delayed = int(delayed_recovered or (prev is not None and int(prev["on_time"]) == 0 and not still_missing))
            first_seen = str(prev["first_seen_at"]) if (prev is not None and prev["first_seen_at"]) else ev_utc
            recovered_at = ev_utc if eff_delayed else None
            eff_diff_verified = int(decision_diff_verified or (prev is not None and int(prev["decision_diff_verified"]) == 1))
            if prev is not None:
                wid = str(prev["window_id"])
            conn.execute(
                """
                INSERT OR REPLACE INTO shadow_windows (
                    window_id, batch_id, environment, rule_version, config_hash,
                    observed_date, market, target_close_date, event_time_utc, first_seen_at, recovered_at,
                    on_time, delayed_recovered, still_missing, warmup_insufficient_count,
                    valid_signals_count, risk_rejected_count, expired_signals_count,
                    duplicate_intents_count, replay_diffs_count, decision_diff_verified, recorded_at, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    wid, eff_batch, environment, rule_version, config_hash,
                    observed_date, market, target_close_date, ev_utc, first_seen, recovered_at,
                    eff_on_time, eff_delayed, int(still_missing), int(warmup_insufficient_count),
                    int(valid_signals_count), int(risk_rejected_count), int(expired_signals_count),
                    int(duplicate_intents_count), int(replay_diffs_count), eff_diff_verified,
                    now, json.dumps(detail or {}, ensure_ascii=False),
                ),
            )
            # Ensure batch start_date is persisted monotonically (earliest target_close_date)
            prev_b = conn.execute("SELECT start_date FROM shadow_batches WHERE batch_id = ?", (eff_batch,)).fetchone()
            if prev_b is None:
                conn.execute(
                    """
                    INSERT INTO shadow_batches (
                        batch_id, environment, rule_version, config_hash,
                        start_date, enabled_markets_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, '[]', ?, ?)
                    """,
                    (eff_batch, environment, rule_version, config_hash, target_close_date, now, now),
                )
            elif str(target_close_date) < str(prev_b["start_date"]):
                conn.execute(
                    "UPDATE shadow_batches SET start_date = ?, updated_at = ? WHERE batch_id = ?",
                    (target_close_date, now, eff_batch),
                )
        return {
            "window_id": wid,
            "batch_id": eff_batch,
            "market": market,
            "target_close_date": target_close_date,
            "on_time": bool(eff_on_time),
            "delayed_recovered": bool(eff_delayed),
            "first_seen_at": first_seen,
            "recovered_at": recovered_at,
            "decision_diff_verified": bool(eff_diff_verified),
        }

    def record_shadow_intent(
        self,
        *,
        observed_date: str,
        market: str,
        symbol: str,
        direction: str,
        signal_price: float,
        first_executable_time_utc: str | None = None,
        first_executable_price: float | None = None,
        quote_source: str = "",
        quote_conditions: str = "",
        risk_decision: str = "APPROVED_SHADOW_ONLY",
        missing_reason: str = "",
        decision_diff_status: str = "UNVERIFIED",
        batch_id: str | None = None,
        environment: str = "paper",
        rule_version: str = "",
        config_hash: str = "",
        window_id: str = "",
    ) -> bool:
        """Record what order WOULD have been issued (strictly non-executable, idempotent per batch)."""
        sid = f"shi_{uuid.uuid4().hex[:12]}"
        eff_batch = batch_id or make_batch_id(environment, rule_version, config_hash)
        eff_wid = window_id or f"shw_{eff_batch}_{market}_{observed_date}"
        eff_missing = missing_reason
        if first_executable_price is None and not eff_missing:
            eff_missing = "NO_EXECUTABLE_QUOTE_RECORDED"
        with self._connect() as conn:
            # Handle legacy pre-T19 unique index on (market, symbol, observed_date, direction) cleanly
            existing = conn.execute(
                """
                SELECT shadow_intent_id FROM shadow_intents
                WHERE batch_id = ? AND market = ? AND symbol = ? AND observed_date = ? AND direction = ?
                """,
                (eff_batch, market, symbol, observed_date, direction.upper()),
            ).fetchone()
            if existing is not None:
                return False
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO shadow_intents (
                    shadow_intent_id, window_id, batch_id, environment, rule_version, config_hash,
                    observed_date, market, symbol, direction, signal_price,
                    first_executable_time_utc, first_executable_price, quote_source, quote_conditions,
                    risk_decision, missing_reason, decision_diff_status, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid, eff_wid, eff_batch, environment, rule_version, config_hash,
                    observed_date, market, symbol, direction.upper(), float(signal_price),
                    first_executable_time_utc, first_executable_price, quote_source, quote_conditions,
                    risk_decision, eff_missing, decision_diff_status, _utc_now(),
                ),
            )
            return cur.rowcount == 1

    def record_drill(
        self,
        drill_type: str,
        *,
        passed: bool,
        notes: str = "",
        batch_id: str = "default",
        fault_started_at: str | None = None,
        detected_at: str | None = None,
        recovered_at: str | None = None,
        backfill_job_id: str | None = None,
        orders_emitted: int | None = None,
    ) -> dict[str, Any]:
        """Record a drill; T19 requires linked chronological evidence + backfill_job_id + 0 orders to verify."""
        did = f"drl_{uuid.uuid4().hex[:10]}"
        now = _utc_now()
        ev_ok, ev_reason = _verify_drill_evidence(
            passed=passed,
            fault_started_at=fault_started_at,
            detected_at=detected_at,
            recovered_at=recovered_at,
            backfill_job_id=backfill_job_id,
            orders_emitted=orders_emitted,
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO shadow_drills (
                    drill_id, batch_id, drill_type, executed_at, passed,
                    fault_started_at, detected_at, recovered_at, backfill_job_id,
                    orders_emitted, evidence_verified, verification_reason, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    did, batch_id, drill_type.upper(), now, int(passed),
                    fault_started_at, detected_at, recovered_at, backfill_job_id,
                    orders_emitted, int(ev_ok), ev_reason, notes,
                ),
            )
        return {
            "drill_id": did,
            "batch_id": batch_id,
            "drill_type": drill_type.upper(),
            "executed_at": now,
            "passed": passed,
            "evidence_verified": ev_ok,
            "verification_reason": ev_reason,
        }

    def sync_from_ledger_readonly(
        self,
        ledger_db_path: str | Path,
        *,
        environment: str = "paper",
        active_rule_version: str | None = None,
        active_config_hash: str | None = None,
        grace_minutes: int = 45,
    ) -> dict[str, Any]:
        """Strictly read-only sync from `ledger.db` scan_jobs into isolated `shadow_ledger.db`.

        Opens `ledger.db` via SQLite `mode=ro` URI so writes to live ledger are impossible.
        Isolates every window by its own `(environment, rule_version, config_hash)` batch so
        older versions never contaminate the active observation batch!
        """
        src = Path(ledger_db_path)
        if not src.exists():
            return {"synced_windows": 0, "synced_intents": 0, "skipped_other_version": 0, "source_missing": True}

        ro_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=5.0)
        ro_conn.row_factory = sqlite3.Row
        try:
            tables = {
                str(r[0])
                for r in ro_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "scan_jobs" not in tables:
                return {"synced_windows": 0, "synced_intents": 0, "skipped_other_version": 0, "source_missing": False}
            jobs = [
                dict(r)
                for r in ro_conn.execute(
                    "SELECT * FROM scan_jobs ORDER BY target_close_date ASC, market ASC"
                ).fetchall()
            ]
            synced_windows = 0
            synced_intents = 0
            skipped_other = 0
            for j in jobs:
                status = str(j.get("status", ""))
                if status in ("PENDING", "RUNNING"):
                    continue
                market = str(j["market"])
                target_close = str(j["target_close_date"])
                job_rv = str(j.get("rule_version") or "")
                job_ch = str(j.get("config_hash") or "")
                job_batch = make_batch_id(environment, job_rv, job_ch) if (job_rv or job_ch) else "LEGACY_UNATTRIBUTED"
                if active_rule_version and active_config_hash and (job_rv != active_rule_version or job_ch != active_config_hash):
                    skipped_other += 1
                event_ts = str(j.get("completed_at") or j.get("updated_at") or _utc_now())
                observed_date = target_close
                trigger = str(j.get("trigger_type", "SCHEDULED")).upper()
                is_recovery = trigger == "RECOVERY" or bool(j.get("recovery_only"))
                completed = status == "COMPLETED" and bool(j.get("is_complete_coverage"))

                # Judge timeliness against scheduled calendar close + grace window when available
                past_deadline = is_recovery
                if completed and not is_recovery:
                    try:
                        exp = expected_sessions(Market(market), target_close, target_close, pd.Timestamp(event_ts), grace_minutes=grace_minutes)
                        if exp["sessions"]:
                            dl = exp["sessions"][0].get("deadline_utc")
                            if dl and pd.Timestamp(event_ts) > pd.Timestamp(dl):
                                past_deadline = True
                    except Exception:
                        pass

                summary = json.loads(str(j.get("summary_json") or "{}"))
                counts = summary.get("status_counts") or {}
                rec = self.record_window(
                    observed_date=observed_date,
                    market=market,
                    target_close_date=target_close,
                    on_time=(completed and not past_deadline),
                    delayed_recovered=(completed and past_deadline),
                    still_missing=(not completed),
                    warmup_insufficient_count=int(counts.get("WARMUP_INSUFFICIENT", 0)),
                    valid_signals_count=int(counts.get("SIGNAL_APPROVED", 0)),
                    risk_rejected_count=int(counts.get("SIGNAL_BLOCKED", 0)),
                    expired_signals_count=int(counts.get("SIGNAL_EXPIRED", 0)),
                    decision_diff_verified=False,  # Must be verified by independent decision replay (T22)!
                    batch_id=job_batch,
                    environment=environment,
                    rule_version=job_rv,
                    config_hash=job_ch,
                    event_time_utc=event_ts,
                    detail={
                        "job_id": j.get("job_id"),
                        "trigger_type": trigger,
                        "status": status,
                        "universe_count": j.get("universe_count"),
                        "universe_known": bool(j.get("universe_known")),
                        "rule_version": job_rv,
                        "config_hash": job_ch,
                    },
                )
                synced_windows += 1

                att_id = j.get("latest_attempt_id")
                if att_id and "scan_symbol_results" in tables:
                    sig_rows = ro_conn.execute(
                        """
                        SELECT symbol, status, signal_json, detail
                        FROM scan_symbol_results
                        WHERE attempt_id = ? AND status IN ('SIGNAL_APPROVED', 'SIGNAL_BLOCKED', 'SIGNAL_EXPIRED')
                        """,
                        (att_id,),
                    ).fetchall()
                    for sr in sig_rows:
                        sig = json.loads(str(sr["signal_json"] or "{}"))
                        fq_px = sig.get("first_executable_price")
                        fq_ts = sig.get("first_executable_time_utc")
                        q_src = str(sig.get("quote_source") or "")
                        q_cond = str(sig.get("quote_conditions") or "")
                        m_reason = str(sr["detail"] or "")
                        if fq_px is None and not m_reason:
                            m_reason = "NO_EXECUTABLE_QUOTE_AT_SYNC"
                        inserted = self.record_shadow_intent(
                            observed_date=target_close,
                            market=market,
                            symbol=str(sr["symbol"]),
                            direction=str(sig.get("direction", "LONG")),
                            signal_price=float(sig.get("entry_price") or sig.get("close") or 0.0),
                            first_executable_time_utc=fq_ts,
                            first_executable_price=float(fq_px) if fq_px is not None else None,
                            quote_source=q_src,
                            quote_conditions=q_cond,
                            risk_decision=str(sr["status"]),
                            missing_reason=m_reason,
                            decision_diff_status="UNVERIFIED",
                            batch_id=job_batch,
                            environment=environment,
                            rule_version=job_rv,
                            config_hash=job_ch,
                            window_id=rec["window_id"],
                        )
                        if inserted:
                            synced_intents += 1
        finally:
            ro_conn.close()

        return {
            "synced_windows": synced_windows,
            "synced_intents": synced_intents,
            "skipped_other_version": skipped_other,
            "source_missing": False,
        }

    @classmethod
    def inspect_readonly(
        cls,
        db_path: str | Path,
        *,
        enabled_markets: list[str] | None = None,
        disabled_markets: list[str] | None = None,
        environment: str = "paper",
        rule_version: str = "",
        config_hash: str = "",
        batch_id: str | None = None,
        observation_start_date: str | None = None,
        as_of_utc: str | None = None,
        min_calendar_days: int = 30,
        min_a_share_days: int = 20,
        min_us_days: int = 20,
        min_btc_days: int = 30,
    ) -> dict[str, Any]:
        """Strictly read-only shadow report inspection (NEVER creates or migrates missing DB)."""
        p = Path(db_path)
        now_iso = as_of_utc or _utc_now()
        eff_batch = batch_id or make_batch_id(environment, rule_version, config_hash)
        en = list(enabled_markets) if enabled_markets is not None else ["A_SHARE", "BTC", "US_STOCK"]
        dis = list(disabled_markets) if disabled_markets is not None else []

        if not p.exists() or not p.is_file():
            return _assemble_report(
                rows=[],
                legacy_rows=[],
                drills=[],
                intents_rows=[],
                db_exists=False,
                db_corrupt=False,
                enabled_markets=en,
                disabled_markets=dis,
                batch_id=eff_batch,
                environment=environment,
                rule_version=rule_version,
                config_hash=config_hash,
                observation_start_date=observation_start_date,
                as_of_utc=now_iso,
                min_calendar_days=min_calendar_days,
                min_a_share_days=min_a_share_days,
                min_us_days=min_us_days,
                min_btc_days=min_btc_days,
            )

        try:
            conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3.0)
            conn.row_factory = sqlite3.Row
        except sqlite3.Error:
            return _assemble_report(
                rows=[],
                legacy_rows=[],
                drills=[],
                intents_rows=[],
                db_exists=True,
                db_corrupt=True,
                enabled_markets=en,
                disabled_markets=dis,
                batch_id=eff_batch,
                environment=environment,
                rule_version=rule_version,
                config_hash=config_hash,
                observation_start_date=observation_start_date,
                as_of_utc=now_iso,
                min_calendar_days=min_calendar_days,
                min_a_share_days=min_a_share_days,
                min_us_days=min_us_days,
                min_btc_days=min_btc_days,
            )

        try:
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            all_rows = [dict(r) for r in conn.execute("SELECT * FROM shadow_windows ORDER BY target_close_date ASC").fetchall()] if "shadow_windows" in tables else []
            all_drills = [dict(r) for r in conn.execute("SELECT * FROM shadow_drills ORDER BY executed_at DESC").fetchall()] if "shadow_drills" in tables else []
            all_intents = [dict(r) for r in conn.execute("SELECT * FROM shadow_intents ORDER BY observed_date ASC").fetchall()] if "shadow_intents" in tables else []
            persisted_start_date: str | None = None
            if "shadow_batches" in tables:
                b_row = conn.execute("SELECT start_date FROM shadow_batches WHERE batch_id = ?", (eff_batch,)).fetchone()
                if b_row is not None and b_row["start_date"]:
                    persisted_start_date = str(b_row["start_date"])
        except sqlite3.Error:
            return _assemble_report(
                rows=[],
                legacy_rows=[],
                drills=[],
                intents_rows=[],
                db_exists=True,
                db_corrupt=True,
                enabled_markets=en,
                disabled_markets=dis,
                batch_id=eff_batch,
                environment=environment,
                rule_version=rule_version,
                config_hash=config_hash,
                observation_start_date=observation_start_date,
                as_of_utc=now_iso,
                min_calendar_days=min_calendar_days,
                min_a_share_days=min_a_share_days,
                min_us_days=min_us_days,
                min_btc_days=min_btc_days,
            )
        finally:
            conn.close()

        # Separate active-batch rows from legacy/other-version rows (NEVER mix versions!)
        if eff_batch == "default" and not rule_version and not config_hash:
            active_rows = all_rows
            legacy_rows: list[dict[str, Any]] = []
            active_drills = all_drills
            active_intents = all_intents
        else:
            active_rows = [r for r in all_rows if str(r.get("batch_id") or "LEGACY_UNATTRIBUTED") == eff_batch]
            legacy_rows = [r for r in all_rows if str(r.get("batch_id") or "LEGACY_UNATTRIBUTED") != eff_batch]
            active_drills = [d for d in all_drills if str(d.get("batch_id") or "LEGACY_UNATTRIBUTED") in {eff_batch, "default"} and str(d.get("batch_id") or "") == eff_batch]
            active_intents = [i for i in all_intents if str(i.get("batch_id") or "LEGACY_UNATTRIBUTED") == eff_batch]

        return _assemble_report(
            rows=active_rows,
            legacy_rows=legacy_rows,
            drills=active_drills,
            intents_rows=active_intents,
            db_exists=True,
            db_corrupt=False,
            enabled_markets=en,
            disabled_markets=dis,
            batch_id=eff_batch,
            environment=environment,
            rule_version=rule_version,
            config_hash=config_hash,
            observation_start_date=observation_start_date,
            persisted_start_date=persisted_start_date,
            as_of_utc=now_iso,
            min_calendar_days=min_calendar_days,
            min_a_share_days=min_a_share_days,
            min_us_days=min_us_days,
            min_btc_days=min_btc_days,
        )

    def build_daily_report(
        self,
        *,
        enabled_markets: list[str] | None = None,
        disabled_markets: list[str] | None = None,
        environment: str = "paper",
        rule_version: str = "",
        config_hash: str = "",
        batch_id: str | None = None,
        observation_start_date: str | None = None,
        as_of_utc: str | None = None,
        min_calendar_days: int = 30,
        min_a_share_days: int = 20,
        min_us_days: int = 20,
        min_btc_days: int = 30,
    ) -> dict[str, Any]:
        """Build per-market shadow report with independent calendar denominator & batch isolation."""
        return self.inspect_readonly(
            self.db_path,
            enabled_markets=enabled_markets,
            disabled_markets=disabled_markets,
            environment=environment,
            rule_version=rule_version,
            config_hash=config_hash,
            batch_id=batch_id,
            observation_start_date=observation_start_date,
            as_of_utc=as_of_utc,
            min_calendar_days=min_calendar_days,
            min_a_share_days=min_a_share_days,
            min_us_days=min_us_days,
            min_btc_days=min_btc_days,
        )

    def verify_window_decision_parity(
        self,
        *,
        config: Any,
        market: Market,
        target_close_date: str,
        observed_decisions: list[Any],
        visible_bars: dict[str, pd.DataFrame],
        benchmark_bars: pd.DataFrame | None = None,
        global_equity_base: float = 500000.0,
        free_cash_ccy: float = 200000.0,
        open_symbols: set[str] | None = None,
        open_risk_base: float = 0.0,
        next_bar_opens: dict[str, float] | None = None,
        global_dd_ratio: float = 0.0,
        market_dd_ratio: float = 0.0,
        batch_id: str | None = None,
        environment: str | None = None,
        rule_version: str | None = None,
        config_hash: str | None = None,
        output_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """T35: Independently replay `decide_bar_portfolio` on frozen window inputs, diff against observed
        decisions (refusing empty sets), write back `decision_diff_verified` & `replay_diffs_count`
        into `shadow_ledger.db`, and optionally export `decision_diff.csv` + `decision_parity.json`."""
        from quant_system.strategies.decision_kernel import (
            compare_decision_sets,
            decide_bar_portfolio,
            export_decision_diff_report,
        )

        eff_env = environment or config.system.environment
        eff_rv = rule_version or config.framework.rule_version
        eff_ch = config_hash or config.config_hash()
        eff_batch = batch_id or make_batch_id(eff_env, eff_rv, eff_ch)
        now_iso = _utc_now()

        expected_decisions = decide_bar_portfolio(
            config=config,
            market=market,
            visible_bars=visible_bars,
            benchmark_bars=benchmark_bars,
            global_equity_base=global_equity_base,
            free_cash_ccy=free_cash_ccy,
            open_symbols=open_symbols,
            open_risk_base=open_risk_base,
            next_bar_opens=next_bar_opens,
            global_dd_ratio=global_dd_ratio,
            market_dd_ratio=market_dd_ratio,
        )

        if output_dir is not None:
            out_p = Path(output_dir)
            out_p.mkdir(parents=True, exist_ok=True)
            diff_res = export_decision_diff_report(
                expected_decisions,
                observed_decisions,
                output_csv=out_p / "decision_diff.csv",
            )
            diffs_cnt = int(diff_res["unexplained_mismatches"])
            compared_rows = int(diff_res["compared_rows"])
            missing_rows = int(diff_res["missing_rows"])
            mismatched_rows = int(diff_res["mismatched_rows"])
            csv_path: str | None = str(diff_res["csv_path"])
        else:
            diffs = compare_decision_sets(expected_decisions, observed_decisions)
            all_keys = sorted(
                {(d.market, d.bar_date, d.symbol) for d in expected_decisions}
                | {(d.market, d.bar_date, d.symbol) for d in observed_decisions}
            )
            compared_rows = len(all_keys)
            diffs_cnt = len(diffs)
            missing_rows = sum(1 for d in diffs if d["category"] == "MISSING_ROW")
            mismatched_rows = diffs_cnt - missing_rows
            csv_path = None

        # Refuse empty observed or expected sets as verified!
        verified = (
            len(expected_decisions) > 0
            and len(observed_decisions) > 0
            and compared_rows > 0
            and diffs_cnt == 0
        )
        status_label = "VERIFIED_ZERO_DIFF" if verified else ("EMPTY_COMPARISON_SET" if compared_rows == 0 or not observed_decisions else "MISMATCH")

        # Write back into shadow_windows & shadow_intents for this exact (batch_id, market, target_close_date)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE shadow_windows
                SET decision_diff_verified = ?, replay_diffs_count = ?
                WHERE batch_id = ? AND market = ? AND target_close_date = ?
                """,
                (1 if verified else 0, diffs_cnt, eff_batch, market.value, target_close_date),
            )
            conn.execute(
                """
                UPDATE shadow_intents
                SET decision_diff_status = ?
                WHERE batch_id = ? AND market = ? AND observed_date = ?
                """,
                (status_label, eff_batch, market.value, target_close_date),
            )

        parity_payload = {
            "verified": verified,
            "status": status_label,
            "verified_at_utc": now_iso,
            "environment": eff_env,
            "rule_version": eff_rv,
            "config_hash": eff_ch,
            "batch_id": eff_batch,
            "market": market.value,
            "target_close_date": target_close_date,
            "expected_rows": len(expected_decisions),
            "observed_rows": len(observed_decisions),
            "compared_rows": compared_rows,
            "missing_rows": missing_rows,
            "mismatched_rows": mismatched_rows,
            "unexplained_mismatches": diffs_cnt,
            "decision_diff_csv": csv_path,
        }
        if output_dir is not None:
            (Path(output_dir) / "decision_parity.json").write_text(
                json.dumps(parity_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        return parity_payload

    def export_artifacts(
        self,
        output_dir: str | Path,
        *,
        enabled_markets: list[str] | None = None,
        disabled_markets: list[str] | None = None,
        environment: str = "paper",
        rule_version: str = "",
        config_hash: str = "",
        batch_id: str | None = None,
        observation_start_date: str | None = None,
        as_of_utc: str | None = None,
    ) -> dict[str, str]:
        """Deliver T19 `shadow_windows.csv`, `intent_diff.csv`, and `drills.json`."""
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        rep = self.build_daily_report(
            enabled_markets=enabled_markets,
            disabled_markets=disabled_markets,
            environment=environment,
            rule_version=rule_version,
            config_hash=config_hash,
            batch_id=batch_id,
            observation_start_date=observation_start_date,
            as_of_utc=as_of_utc,
        )
        win_csv = out / "shadow_windows.csv"
        with win_csv.open("w", encoding="utf-8", newline="") as f:
            cols = [
                "batch_id", "market", "target_close_date", "expected_close_utc",
                "status", "on_time", "delayed_recovered", "still_missing",
                "decision_diff_verified", "replay_diffs_count", "first_seen_at", "recovered_at",
            ]
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for row in rep.get("window_timeline", []):
                w.writerow({c: row.get(c, "") for c in cols})

        int_csv = out / "intent_diff.csv"
        with int_csv.open("w", encoding="utf-8", newline="") as f:
            cols = [
                "shadow_intent_id", "window_id", "batch_id", "observed_date", "market",
                "symbol", "direction", "signal_price", "first_executable_time_utc",
                "first_executable_price", "quote_source", "quote_conditions",
                "risk_decision", "missing_reason", "decision_diff_status",
            ]
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for row in rep.get("intents", []):
                w.writerow({c: row.get(c, "") for c in cols})

        drills_json = out / "drills.json"
        drills_json.write_text(
            json.dumps(
                {
                    "generated_at_utc": rep["generated_at_utc"],
                    "batch_id": rep["batch_id"],
                    "drills": rep.get("drills", []),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return {
            "shadow_windows_csv": str(win_csv),
            "intent_diff_csv": str(int_csv),
            "drills_json": str(drills_json),
        }


def _assemble_report(
    *,
    rows: list[dict[str, Any]],
    legacy_rows: list[dict[str, Any]],
    drills: list[dict[str, Any]],
    intents_rows: list[dict[str, Any]],
    db_exists: bool,
    db_corrupt: bool,
    enabled_markets: list[str],
    disabled_markets: list[str],
    batch_id: str,
    environment: str,
    rule_version: str,
    config_hash: str,
    observation_start_date: str | None,
    as_of_utc: str,
    min_calendar_days: int,
    min_a_share_days: int,
    min_us_days: int,
    min_btc_days: int,
    persisted_start_date: str | None = None,
) -> dict[str, Any]:
    now_ts = pd.Timestamp(as_of_utc)
    now_ts = now_ts.tz_convert("UTC") if now_ts.tzinfo else now_ts.tz_localize("UTC")

    by_mkt_date: dict[str, dict[str, dict[str, Any]]] = {}
    all_target_dates: list[str] = []
    for r in rows:
        m = str(r["market"])
        d = str(r["target_close_date"])
        by_mkt_date.setdefault(m, {})[d] = r
        if m in enabled_markets:
            all_target_dates.append(d)

    if observation_start_date:
        start_d: str | None = observation_start_date
    elif persisted_start_date and all_target_dates:
        start_d = min(persisted_start_date, min(all_target_dates))
    elif persisted_start_date:
        start_d = persisted_start_date
    elif all_target_dates:
        start_d = min(all_target_dates)
    else:
        start_d = None

    # T30: ALWAYS extend calendar enumeration through `now_ts` UTC date whenever `start_d` is known,
    # so consecutive tail missed scans after the last recorded window are NEVER hidden!
    end_d_candidates = list(all_target_dates)
    if start_d:
        end_d_candidates.append(now_ts.strftime("%Y-%m-%d"))
    end_d = max(end_d_candidates) if end_d_candidates else None

    markets_summary: dict[str, dict[str, Any]] = {}
    window_timeline: list[dict[str, Any]] = []
    unexplained_missing = 0
    duplicate_intents = 0
    replay_diffs = 0
    unverified_diff_windows = 0
    calendar_unknown_windows = 0
    covered_calendar_dates: set[str] = set()

    for m in sorted(set(enabled_markets) | set(disabled_markets)):
        if m in disabled_markets and m not in enabled_markets:
            markets_summary[m] = {
                "status": "NOT_APPLICABLE",
                "enabled": False,
                "required_windows": 0,
                "expected_windows": 0,
                "on_time_completed": 0,
                "delayed_recovered": 0,
                "still_missing": 0,
                "calendar_unknown": 0,
                "not_due": 0,
                "denominator_known": True,
                "on_time_rate_pct": None,
                "final_coverage_rate_pct": None,
                "decision_diff_verified_windows": 0,
                "decision_diff_unverified_windows": 0,
                "warmup_insufficient_total": 0,
                "valid_signals": 0,
                "risk_rejected": 0,
                "expired_signals": 0,
                "duplicate_intents": 0,
                "replay_diffs": 0,
            }
            continue

        m_rec = by_mkt_date.get(m, {})
        if start_d is None or end_d is None:
            markets_summary[m] = {
                "status": "INSUFFICIENT_EVIDENCE",
                "enabled": True,
                "required_windows": min_a_share_days if m == "A_SHARE" else (min_us_days if m == "US_STOCK" else min_btc_days),
                "expected_windows": 0,
                "on_time_completed": 0,
                "delayed_recovered": 0,
                "still_missing": 0,
                "calendar_unknown": 0,
                "not_due": 0,
                "denominator_known": False,
                "on_time_rate_pct": None,
                "final_coverage_rate_pct": None,
                "decision_diff_verified_windows": 0,
                "decision_diff_unverified_windows": 0,
                "warmup_insufficient_total": 0,
                "valid_signals": 0,
                "risk_rejected": 0,
                "expired_signals": 0,
                "duplicate_intents": 0,
                "replay_diffs": 0,
            }
            continue

        exp = expected_sessions(Market(m), start_d, end_d, now_ts)
        cal_covered = bool(exp["calendar_covered"])
        on_time_cnt = 0
        delayed_cnt = 0
        missing_cnt = 0
        unknown_cnt = 0
        not_due_cnt = 0
        due_cnt = 0
        diff_verified_cnt = 0
        diff_unverified_cnt = 0

        seen_dates: set[str] = set()
        for s in exp["sessions"]:
            d_str = str(s["target_close_date"])
            seen_dates.add(d_str)
            cal_st = str(s["calendar_status"])
            rec = m_rec.get(d_str)
            if cal_st == "CALENDAR_UNKNOWN":
                unknown_cnt += 1
                calendar_unknown_windows += 1
                window_timeline.append(
                    {
                        "batch_id": batch_id,
                        "market": m,
                        "target_close_date": d_str,
                        "expected_close_utc": "",
                        "status": "CALENDAR_UNKNOWN",
                        "on_time": 0,
                        "delayed_recovered": 0,
                        "still_missing": 1,
                        "decision_diff_verified": 0,
                        "replay_diffs_count": 0,
                        "first_seen_at": "",
                        "recovered_at": "",
                    }
                )
                continue
            if cal_st == "NOT_DUE" and rec is None:
                not_due_cnt += 1
                window_timeline.append(
                    {
                        "batch_id": batch_id,
                        "market": m,
                        "target_close_date": d_str,
                        "expected_close_utc": s.get("expected_close_utc", ""),
                        "status": "NOT_DUE",
                        "on_time": 0,
                        "delayed_recovered": 0,
                        "still_missing": 0,
                        "decision_diff_verified": 0,
                        "replay_diffs_count": 0,
                        "first_seen_at": "",
                        "recovered_at": "",
                    }
                )
                continue

            due_cnt += 1
            if rec is None:
                # Expected window NEVER created a job -> MUST count as STILL_MISSING!
                missing_cnt += 1
                unexplained_missing += 1
                window_timeline.append(
                    {
                        "batch_id": batch_id,
                        "market": m,
                        "target_close_date": d_str,
                        "expected_close_utc": s.get("expected_close_utc", ""),
                        "status": "STILL_MISSING",
                        "on_time": 0,
                        "delayed_recovered": 0,
                        "still_missing": 1,
                        "decision_diff_verified": 0,
                        "replay_diffs_count": 0,
                        "first_seen_at": "",
                        "recovered_at": "",
                    }
                )
            else:
                is_miss = int(rec.get("still_missing", 0)) == 1
                is_ot = int(rec.get("on_time", 0)) == 1
                is_del = int(rec.get("delayed_recovered", 0)) == 1
                is_dv = int(rec.get("decision_diff_verified", 0)) == 1
                if is_miss:
                    missing_cnt += 1
                    unexplained_missing += 1
                    st_lbl = "STILL_MISSING"
                elif is_ot:
                    on_time_cnt += 1
                    covered_calendar_dates.add(d_str)
                    st_lbl = "ON_TIME"
                else:
                    delayed_cnt += 1
                    covered_calendar_dates.add(d_str)
                    st_lbl = "DELAYED_RECOVERED"
                if not is_miss:
                    if is_dv:
                        diff_verified_cnt += 1
                    else:
                        diff_unverified_cnt += 1
                        unverified_diff_windows += 1
                duplicate_intents += int(rec.get("duplicate_intents_count", 0))
                replay_diffs += int(rec.get("replay_diffs_count", 0))
                window_timeline.append(
                    {
                        "batch_id": batch_id,
                        "market": m,
                        "target_close_date": d_str,
                        "expected_close_utc": s.get("expected_close_utc", ""),
                        "status": st_lbl,
                        "on_time": int(is_ot),
                        "delayed_recovered": int(is_del),
                        "still_missing": int(is_miss),
                        "decision_diff_verified": int(is_dv),
                        "replay_diffs_count": int(rec.get("replay_diffs_count", 0)),
                        "first_seen_at": str(rec.get("first_seen_at") or ""),
                        "recovered_at": str(rec.get("recovered_at") or ""),
                    }
                )

        m_rows = list(m_rec.values())
        denom_known = cal_covered and due_cnt > 0
        covered_cnt = on_time_cnt + delayed_cnt
        markets_summary[m] = {
            "status": "ACTIVE",
            "enabled": True,
            "required_windows": min_a_share_days if m == "A_SHARE" else (min_us_days if m == "US_STOCK" else min_btc_days),
            "expected_windows": due_cnt,
            "on_time_completed": on_time_cnt,
            "delayed_recovered": delayed_cnt,
            "still_missing": missing_cnt,
            "calendar_unknown": unknown_cnt,
            "not_due": not_due_cnt,
            "denominator_known": denom_known,
            "on_time_rate_pct": round(on_time_cnt / due_cnt * 100.0, 2) if denom_known else None,
            "final_coverage_rate_pct": round(covered_cnt / due_cnt * 100.0, 2) if denom_known else None,
            "decision_diff_verified_windows": diff_verified_cnt,
            "decision_diff_unverified_windows": diff_unverified_cnt,
            "warmup_insufficient_total": sum(int(x.get("warmup_insufficient_count", 0)) for x in m_rows),
            "valid_signals": sum(int(x.get("valid_signals_count", 0)) for x in m_rows),
            "risk_rejected": sum(int(x.get("risk_rejected_count", 0)) for x in m_rows),
            "expired_signals": sum(int(x.get("expired_signals_count", 0)) for x in m_rows),
            "duplicate_intents": sum(int(x.get("duplicate_intents_count", 0)) for x in m_rows),
            "replay_diffs": sum(int(x.get("replay_diffs_count", 0)) for x in m_rows),
        }

    # Contiguous calendar span check (30 non-contiguous days with missing gaps MUST NOT pass!)
    calendar_days = len(covered_calendar_dates)
    if start_d and end_d:
        span_days = int((pd.Timestamp(end_d) - pd.Timestamp(start_d)).days) + 1
    else:
        span_days = 0
    contiguous_ok = (span_days >= min_calendar_days) and (unexplained_missing == 0) and (calendar_unknown_windows == 0)

    # Drills MUST have `evidence_verified == 1` (bare name/notes NEVER pass!)
    has_restart_drill = any(
        str(d.get("drill_type")).upper() == "PLANNED_RESTART" and int(d.get("passed", 0)) == 1 and int(d.get("evidence_verified", 0)) == 1
        for d in drills
    )
    has_disconnect_drill = any(
        str(d.get("drill_type")).upper() == "ISOLATED_DISCONNECT" and int(d.get("passed", 0)) == 1 and int(d.get("evidence_verified", 0)) == 1
        for d in drills
    )

    enabled_requirements_met = bool(enabled_markets)
    for m in enabled_markets:
        ms = markets_summary.get(m, {})
        req = int(ms.get("required_windows", 20))
        completed_m = int(ms.get("on_time_completed", 0)) + int(ms.get("delayed_recovered", 0))
        if not ms.get("denominator_known") or completed_m < req:
            enabled_requirements_met = False

    decision_diff_status = (
        "UNVERIFIED"
        if (not rows or unverified_diff_windows > 0)
        else ("MISMATCH" if replay_diffs > 0 else "VERIFIED_ZERO_DIFF")
    )

    window_met = (
        db_exists
        and not db_corrupt
        and bool(enabled_markets)
        and contiguous_ok
        and enabled_requirements_met
        and has_restart_drill
        and has_disconnect_drill
        and unexplained_missing == 0
        and calendar_unknown_windows == 0
        and duplicate_intents == 0
        and replay_diffs == 0
        and decision_diff_status == "VERIFIED_ZERO_DIFF"
    )

    a_completed = int(markets_summary.get("A_SHARE", {}).get("on_time_completed", 0)) + int(markets_summary.get("A_SHARE", {}).get("delayed_recovered", 0))
    us_completed = int(markets_summary.get("US_STOCK", {}).get("on_time_completed", 0)) + int(markets_summary.get("US_STOCK", {}).get("delayed_recovered", 0))
    btc_completed = int(markets_summary.get("BTC", {}).get("on_time_completed", 0)) + int(markets_summary.get("BTC", {}).get("delayed_recovered", 0))

    return {
        "generated_at_utc": as_of_utc,
        "db_exists": db_exists,
        "db_corrupt": db_corrupt,
        "batch_id": batch_id,
        "environment": environment,
        "rule_version": rule_version,
        "config_hash": config_hash,
        "enabled_markets": enabled_markets,
        "disabled_markets": disabled_markets,
        "execution_write_isolated": True,
        "shadow_intents_recorded": len(intents_rows),
        "legacy_unattributed_windows_count": len(legacy_rows),
        "observation_progress": {
            "observation_start_date": start_d,
            "observation_end_date": end_d,
            "calendar_days": calendar_days,
            "calendar_span_days": span_days,
            "contiguous_window_met": contiguous_ok,
            "required_calendar_days": min_calendar_days,
            "a_share_trading_days": a_completed,
            "required_a_share_days": min_a_share_days if "A_SHARE" in enabled_markets else 0,
            "us_trading_days": us_completed,
            "required_us_days": min_us_days if "US_STOCK" in enabled_markets else 0,
            "btc_daily_windows": btc_completed,
            "required_btc_days": min_btc_days if "BTC" in enabled_markets else 0,
            "planned_restart_drill_passed": has_restart_drill,
            "isolated_disconnect_drill_passed": has_disconnect_drill,
        },
        "integrity": {
            "unexplained_missing": unexplained_missing,
            "calendar_unknown_windows": calendar_unknown_windows,
            "duplicate_intents": duplicate_intents,
            "replay_diffs": replay_diffs,
            "unverified_decision_diff_windows": unverified_diff_windows,
            "decision_diff_status": decision_diff_status,
        },
        "shadow_acceptance_met": window_met,
        "markets": markets_summary,
        "window_timeline": window_timeline,
        "intents": intents_rows,
        "drills": drills,
    }


def save_frozen_window_snapshot(
    *,
    snapshot_root: str | Path,
    config: Any,
    market: Market,
    target_close_date: str,
    visible_bars: dict[str, pd.DataFrame],
    benchmark_bars: pd.DataFrame | None,
    observed_decisions: list[Any],
    global_equity_base: float,
    free_cash_ccy: float,
    open_symbols: set[str] | None = None,
    open_risk_base: float = 0.0,
    global_dd_ratio: float = 0.0,
    market_dd_ratio: float = 0.0,
) -> Path:
    """P0-3: Freeze exact scan inputs + full BarDecision stream to disk for independent-process replay."""
    from dataclasses import asdict

    env = config.system.environment
    rv = config.framework.rule_version
    ch = config.config_hash()
    batch_id = make_batch_id(env, rv, ch)
    safe_batch = batch_id.replace(":", "_")
    snap_dir = Path(snapshot_root) / safe_batch / market.value / target_close_date
    bars_dir = snap_dir / "bars"
    bars_dir.mkdir(parents=True, exist_ok=True)

    saved_syms: list[str] = []
    for sym, df in sorted(visible_bars.items()):
        fname = sym.replace("/", "__").replace(".", "_") + ".parquet"
        df.to_parquet(bars_dir / fname)
        saved_syms.append(sym)
    has_bm = False
    if benchmark_bars is not None and not benchmark_bars.empty:
        benchmark_bars.to_parquet(snap_dir / "benchmark.parquet")
        has_bm = True

    obs_rows = [asdict(d) for d in observed_decisions]
    (snap_dir / "observed_decisions.json").write_text(
        json.dumps(obs_rows, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    meta = {
        "captured_at_utc": _utc_now(),
        "environment": env,
        "rule_version": rv,
        "config_hash": ch,
        "batch_id": batch_id,
        "market": market.value,
        "target_close_date": target_close_date,
        "symbols": saved_syms,
        "has_benchmark": has_bm,
        "global_equity_base": float(global_equity_base),
        "free_cash_ccy": float(free_cash_ccy),
        "open_symbols": sorted(open_symbols or set()),
        "open_risk_base": float(open_risk_base),
        "global_dd_ratio": float(global_dd_ratio),
        "market_dd_ratio": float(market_dd_ratio),
        "config_payload": config.model_dump(mode="json"),
    }
    (snap_dir / "snapshot_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return snap_dir


def replay_frozen_window_snapshot(
    *,
    snapshot_dir: str | Path,
    shadow_db_path: str | Path,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """P0-3: Independent-process replay of a frozen scan snapshot -> diff -> write back to shadow_ledger.db."""
    from quant_system.core.config import AppConfig
    from quant_system.strategies.decision_kernel import BarDecision

    sdir = Path(snapshot_dir)
    meta = json.loads((sdir / "snapshot_meta.json").read_text(encoding="utf-8"))
    cfg = AppConfig.model_validate(meta["config_payload"])
    if cfg.config_hash() != meta.get("config_hash"):
        raise ValueError(f"快照配置摘要不匹配: {cfg.config_hash()} != {meta.get('config_hash')}")

    market = Market(meta["market"])
    target_close_date = str(meta["target_close_date"])
    bars_dir = sdir / "bars"
    vis_bars: dict[str, pd.DataFrame] = {}
    for sym in meta.get("symbols", []):
        fname = sym.replace("/", "__").replace(".", "_") + ".parquet"
        p = bars_dir / fname
        if p.exists():
            df = pd.read_parquet(p)
            df.index = pd.DatetimeIndex(df.index)
            vis_bars[sym] = df
    bm_path = sdir / "benchmark.parquet"
    bm_df = None
    if meta.get("has_benchmark") and bm_path.exists():
        bm_df = pd.read_parquet(bm_path)
        bm_df.index = pd.DatetimeIndex(bm_df.index)

    raw_obs = json.loads((sdir / "observed_decisions.json").read_text(encoding="utf-8"))
    observed_decisions = [BarDecision(**row) for row in raw_obs]

    shadow = ShadowObservationStore(shadow_db_path)
    return shadow.verify_window_decision_parity(
        config=cfg,
        market=market,
        target_close_date=target_close_date,
        observed_decisions=observed_decisions,
        visible_bars=vis_bars,
        benchmark_bars=bm_df,
        global_equity_base=float(meta.get("global_equity_base", 500000.0)),
        free_cash_ccy=float(meta.get("free_cash_ccy", 200000.0)),
        open_symbols=set(meta.get("open_symbols") or []),
        open_risk_base=float(meta.get("open_risk_base", 0.0)),
        global_dd_ratio=float(meta.get("global_dd_ratio", 0.0)),
        market_dd_ratio=float(meta.get("market_dd_ratio", 0.0)),
        batch_id=str(meta["batch_id"]),
        environment=str(meta["environment"]),
        rule_version=str(meta["rule_version"]),
        config_hash=str(meta["config_hash"]),
        output_dir=output_dir,
    )
