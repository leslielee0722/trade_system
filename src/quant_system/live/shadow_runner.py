"""Isolated Shadow Runner & Daily Shadow Observation Reporter (T15).

Uses a strictly separate SQLite shadow DB (`shadow_ledger.db`) with ZERO write permissions
to live execution adapters or trading ledgers.

Records per-day / per-market:
- Expected window, on-time completion vs delayed recovery (preserves original delay!),
  still-missing, warmup-insufficient, valid signals, risk-rejected, expired, duplicate intents
- First executable quote/price & offline-replay diff audit
- Progress toward minimum suggested observation window (30 calendar days, >=20 A-share & >=20 US trading days,
  >=1 planned restart drill, >=1 isolated disconnect drill).
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any
import uuid


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS shadow_windows (
                    window_id TEXT PRIMARY KEY,
                    observed_date TEXT NOT NULL,
                    market TEXT NOT NULL,
                    target_close_date TEXT NOT NULL,
                    on_time INTEGER NOT NULL DEFAULT 1,
                    delayed_recovered INTEGER NOT NULL DEFAULT 0,
                    still_missing INTEGER NOT NULL DEFAULT 0,
                    warmup_insufficient_count INTEGER NOT NULL DEFAULT 0,
                    valid_signals_count INTEGER NOT NULL DEFAULT 0,
                    risk_rejected_count INTEGER NOT NULL DEFAULT 0,
                    expired_signals_count INTEGER NOT NULL DEFAULT 0,
                    duplicate_intents_count INTEGER NOT NULL DEFAULT 0,
                    replay_diffs_count INTEGER NOT NULL DEFAULT 0,
                    recorded_at TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    UNIQUE(market, target_close_date)
                );

                CREATE TABLE IF NOT EXISTS shadow_intents (
                    shadow_intent_id TEXT PRIMARY KEY,
                    observed_date TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    signal_price REAL NOT NULL,
                    first_executable_time_utc TEXT,
                    first_executable_price REAL,
                    risk_decision TEXT NOT NULL,
                    missing_reason TEXT NOT NULL DEFAULT '',
                    recorded_at TEXT NOT NULL,
                    UNIQUE(market, symbol, observed_date, direction)
                );

                CREATE TABLE IF NOT EXISTS shadow_drills (
                    drill_id TEXT PRIMARY KEY,
                    drill_type TEXT NOT NULL,
                    executed_at TEXT NOT NULL,
                    passed INTEGER NOT NULL,
                    notes TEXT NOT NULL DEFAULT ''
                );
                """
            )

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
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record a shadow window; recovery preserves the original `on_time=0` delay fact."""
        now = _utc_now()
        wid = f"shw_{market}_{target_close_date}"
        with self._connect() as conn:
            prev = conn.execute(
                "SELECT on_time FROM shadow_windows WHERE market = ? AND target_close_date = ?",
                (market, target_close_date),
            ).fetchone()
            # Never erase an original delay when a later recovery succeeds!
            eff_on_time = int(prev["on_time"]) if (prev is not None and int(prev["on_time"]) == 0) else int(on_time)
            eff_delayed = int(delayed_recovered or (prev is not None and int(prev["on_time"]) == 0 and not still_missing))
            conn.execute(
                """
                INSERT OR REPLACE INTO shadow_windows (
                    window_id, observed_date, market, target_close_date, on_time, delayed_recovered,
                    still_missing, warmup_insufficient_count, valid_signals_count, risk_rejected_count,
                    expired_signals_count, duplicate_intents_count, replay_diffs_count, recorded_at, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    wid, observed_date, market, target_close_date, eff_on_time, eff_delayed,
                    int(still_missing), int(warmup_insufficient_count), int(valid_signals_count),
                    int(risk_rejected_count), int(expired_signals_count), int(duplicate_intents_count),
                    int(replay_diffs_count), now, json.dumps(detail or {}, ensure_ascii=False),
                ),
            )
        return {"window_id": wid, "market": market, "target_close_date": target_close_date, "on_time": bool(eff_on_time), "delayed_recovered": bool(eff_delayed)}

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
        risk_decision: str = "APPROVED_SHADOW_ONLY",
        missing_reason: str = "",
    ) -> bool:
        """Record what order WOULD have been issued (strictly non-executable, idempotent)."""
        sid = f"shi_{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO shadow_intents (
                    shadow_intent_id, observed_date, market, symbol, direction, signal_price,
                    first_executable_time_utc, first_executable_price, risk_decision, missing_reason, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid, observed_date, market, symbol, direction.upper(), float(signal_price),
                    first_executable_time_utc, first_executable_price, risk_decision, missing_reason, _utc_now(),
                ),
            )
            return cur.rowcount == 1

    def record_drill(self, drill_type: str, *, passed: bool, notes: str = "") -> dict[str, Any]:
        did = f"drl_{uuid.uuid4().hex[:10]}"
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO shadow_drills (drill_id, drill_type, executed_at, passed, notes) VALUES (?, ?, ?, ?, ?)",
                (did, drill_type.upper(), now, int(passed), notes),
            )
        return {"drill_id": did, "drill_type": drill_type.upper(), "executed_at": now, "passed": passed}

    def sync_from_ledger_readonly(self, ledger_db_path: str | Path) -> dict[str, Any]:
        """Strictly read-only sync from `ledger.db` scan_jobs into isolated `shadow_ledger.db`.

        Opens `ledger.db` via SQLite `mode=ro` URI so writes to live ledger are impossible.
        Preserves original delay when a job completed via `RECOVERY` (`on_time=False, delayed_recovered=True`).
        """
        src = Path(ledger_db_path)
        if not src.exists():
            return {"synced_windows": 0, "synced_intents": 0, "source_missing": True}

        ro_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=5.0)
        ro_conn.row_factory = sqlite3.Row
        try:
            tables = {
                str(r[0])
                for r in ro_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "scan_jobs" not in tables:
                return {"synced_windows": 0, "synced_intents": 0, "source_missing": False}
            jobs = [
                dict(r)
                for r in ro_conn.execute(
                    "SELECT * FROM scan_jobs ORDER BY target_close_date ASC, market ASC"
                ).fetchall()
            ]
            synced_windows = 0
            synced_intents = 0
            for j in jobs:
                status = str(j.get("status", ""))
                if status in ("PENDING", "RUNNING"):
                    continue
                market = str(j["market"])
                target_close = str(j["target_close_date"])
                observed_date = str(j.get("completed_at") or j.get("updated_at") or _utc_now())[:10]
                trigger = str(j.get("trigger_type", "SCHEDULED")).upper()
                is_recovery = trigger == "RECOVERY" or bool(j.get("recovery_only"))
                completed = status == "COMPLETED" and bool(j.get("is_complete_coverage"))
                summary = json.loads(str(j.get("summary_json") or "{}"))
                counts = summary.get("status_counts") or {}
                self.record_window(
                    observed_date=observed_date,
                    market=market,
                    target_close_date=target_close,
                    on_time=(completed and not is_recovery),
                    delayed_recovered=(completed and is_recovery),
                    still_missing=(not completed),
                    warmup_insufficient_count=int(counts.get("WARMUP_INSUFFICIENT", 0)),
                    valid_signals_count=int(counts.get("SIGNAL_APPROVED", 0)),
                    risk_rejected_count=int(counts.get("SIGNAL_BLOCKED", 0)),
                    expired_signals_count=int(counts.get("SIGNAL_EXPIRED", 0)),
                    detail={
                        "job_id": j.get("job_id"),
                        "trigger_type": trigger,
                        "status": status,
                        "universe_count": j.get("universe_count"),
                        "universe_known": bool(j.get("universe_known")),
                        "rule_version": j.get("rule_version"),
                        "config_hash": j.get("config_hash"),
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
                        inserted = self.record_shadow_intent(
                            observed_date=target_close,
                            market=market,
                            symbol=str(sr["symbol"]),
                            direction=str(sig.get("direction", "LONG")),
                            signal_price=float(sig.get("entry_price") or sig.get("close") or 0.0),
                            risk_decision=str(sr["status"]),
                            missing_reason=str(sr["detail"] or ""),
                        )
                        if inserted:
                            synced_intents += 1
        finally:
            ro_conn.close()

        return {
            "synced_windows": synced_windows,
            "synced_intents": synced_intents,
            "source_missing": False,
        }

    def build_daily_report(
        self,
        *,
        min_calendar_days: int = 30,
        min_a_share_days: int = 20,
        min_us_days: int = 20,
    ) -> dict[str, Any]:
        """Build per-market shadow report separating on-time rate vs final coverage rate."""
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM shadow_windows ORDER BY target_close_date ASC").fetchall()]
            drills = [dict(r) for r in conn.execute("SELECT * FROM shadow_drills ORDER BY executed_at DESC").fetchall()]
            intents_n = int(conn.execute("SELECT COUNT(*) FROM shadow_intents").fetchone()[0])

        by_mkt: dict[str, list[dict[str, Any]]] = {}
        all_dates: set[str] = set()
        for r in rows:
            by_mkt.setdefault(str(r["market"]), []).append(r)
            all_dates.add(str(r["observed_date"]))

        markets_summary: dict[str, dict[str, Any]] = {}
        unexplained_missing = 0
        duplicate_intents = 0
        replay_diffs = 0

        for m, m_rows in sorted(by_mkt.items()):
            tot = len(m_rows)
            on_time = sum(1 for x in m_rows if int(x["on_time"]) == 1)
            delayed = sum(1 for x in m_rows if int(x["delayed_recovered"]) == 1)
            missing = sum(1 for x in m_rows if int(x["still_missing"]) == 1)
            covered = tot - missing
            unexplained_missing += missing
            duplicate_intents += sum(int(x["duplicate_intents_count"]) for x in m_rows)
            replay_diffs += sum(int(x["replay_diffs_count"]) for x in m_rows)
            markets_summary[m] = {
                "expected_windows": tot,
                "on_time_completed": on_time,
                "delayed_recovered": delayed,
                "still_missing": missing,
                "on_time_rate_pct": round(on_time / max(tot, 1) * 100.0, 2),
                "final_coverage_rate_pct": round(covered / max(tot, 1) * 100.0, 2),
                "warmup_insufficient_total": sum(int(x["warmup_insufficient_count"]) for x in m_rows),
                "valid_signals": sum(int(x["valid_signals_count"]) for x in m_rows),
                "risk_rejected": sum(int(x["risk_rejected_count"]) for x in m_rows),
                "expired_signals": sum(int(x["expired_signals_count"]) for x in m_rows),
                "duplicate_intents": sum(int(x["duplicate_intents_count"]) for x in m_rows),
                "replay_diffs": sum(int(x["replay_diffs_count"]) for x in m_rows),
            }

        calendar_days = len(all_dates)
        a_days = len(by_mkt.get("A_SHARE", []))
        us_days = len(by_mkt.get("US_STOCK", []))
        has_restart_drill = any(d["drill_type"] == "PLANNED_RESTART" and int(d["passed"]) == 1 for d in drills)
        has_disconnect_drill = any(d["drill_type"] == "ISOLATED_DISCONNECT" and int(d["passed"]) == 1 for d in drills)

        window_met = (
            calendar_days >= min_calendar_days
            and a_days >= min_a_share_days
            and us_days >= min_us_days
            and has_restart_drill
            and has_disconnect_drill
            and unexplained_missing == 0
            and duplicate_intents == 0
            and replay_diffs == 0
        )

        return {
            "generated_at_utc": _utc_now(),
            "execution_write_isolated": True,
            "shadow_intents_recorded": intents_n,
            "observation_progress": {
                "calendar_days": calendar_days,
                "required_calendar_days": min_calendar_days,
                "a_share_trading_days": a_days,
                "required_a_share_days": min_a_share_days,
                "us_trading_days": us_days,
                "required_us_days": min_us_days,
                "planned_restart_drill_passed": has_restart_drill,
                "isolated_disconnect_drill_passed": has_disconnect_drill,
            },
            "integrity": {
                "unexplained_missing": unexplained_missing,
                "duplicate_intents": duplicate_intents,
                "replay_diffs": replay_diffs,
            },
            "shadow_acceptance_met": window_met,
            "markets": markets_summary,
        }
