"""SQLite-backed persistent ledger for manual positions, policy switches, Profit Vault, and alert logs."""

from __future__ import annotations

import hashlib
import json
import math
from contextlib import nullcontext
import secrets
import sqlite3
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from quant_system.core.config import AppConfig
from quant_system.core.models import ConvictionTier, Direction, Market, PolicyStance, PositionStage
from quant_system.policy.models import MarketPolicyAssessment
from quant_system.execution.settlement import FORCED_EXIT_LOCKS


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SCHEMA_VERSION = 7
CRITICAL_WORKER_JOBS = ("startup_recovery", "protect", "live_scan", "a_share_post_close_sync", "credit_auto")


class ScanLeaseBusyError(RuntimeError):
    """Raised when another active process/attempt currently holds a valid lease for the scan window."""


class ScanLeaseLostError(RuntimeError):
    """Raised when a worker attempts to heartbeat or commit after losing its execution lease."""


class ScanDrainActiveError(RuntimeError):
    """Raised when new scan job claims are paused for a release drain."""


class PortfolioLedger:
    """Manages persistent live/paper state in SQLite (WAL mode) for manual & automated trading."""

    def __init__(self, db_path: str | Path, config: AppConfig, *, read_only: bool = False) -> None:
        self.db_path = Path(db_path)
        self.config = config
        self.read_only = read_only
        if read_only:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._seed_defaults()

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            conn = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            return conn
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "PRAGMA synchronous=FULL"
            if self.config.system.environment == "live"
            else "PRAGMA synchronous=NORMAL"
        )
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS paper_decisions (
                    event_key TEXT PRIMARY KEY, venue TEXT NOT NULL, created_at TEXT NOT NULL,
                    symbol TEXT NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL,
                    reason TEXT NOT NULL, detail_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS paper_recent ON paper_decisions(created_at);
                CREATE INDEX IF NOT EXISTS paper_venue_recent ON paper_decisions(venue, created_at);
                CREATE TABLE IF NOT EXISTS exchange_closures (
                    event_key TEXT PRIMARY KEY,
                    position_id TEXT NOT NULL UNIQUE,
                    evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS market_accounts (
                    market TEXT PRIMARY KEY,
                    currency TEXT NOT NULL,
                    initial_capital REAL NOT NULL,
                    active_cash REAL NOT NULL,
                    vault_locked REAL NOT NULL DEFAULT 0.0,
                    policy_switch TEXT NOT NULL DEFAULT 'NEUTRAL',
                    policy_mode TEXT NOT NULL DEFAULT 'AUTO',
                    consecutive_losses INTEGER NOT NULL DEFAULT 0,
                    cooldown_until TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS policy_snapshots (
                    market TEXT PRIMARY KEY,
                    assessment_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS positions (
                    position_id TEXT PRIMARY KEY,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    timeframe TEXT NOT NULL DEFAULT '1D',
                    strategy_name TEXT NOT NULL DEFAULT 'manual',
                    conviction_tier TEXT NOT NULL DEFAULT 'MEDIUM',
                    conviction_score REAL NOT NULL DEFAULT 70.0,
                    stage TEXT NOT NULL DEFAULT 'PROBE',
                    entry_time TEXT NOT NULL,
                    avg_entry_price REAL NOT NULL,
                    quantity REAL NOT NULL,
                    initial_quantity REAL NOT NULL,
                    margin_used REAL NOT NULL,
                    leverage REAL NOT NULL DEFAULT 1.0,
                    initial_stop_price REAL NOT NULL,
                    current_stop_price REAL NOT NULL,
                    highest_price REAL NOT NULL,
                    lowest_price REAL NOT NULL,
                    entry_atr REAL NOT NULL DEFAULT 0.0,
                    adds_count INTEGER NOT NULL DEFAULT 0,
                    breakeven_activated INTEGER NOT NULL DEFAULT 0,
                    climax_trimmed INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    exit_time TEXT,
                    exit_price REAL,
                    exit_reason TEXT,
                    realized_pnl REAL NOT NULL DEFAULT 0.0,
                    notes TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    alert_id TEXT PRIMARY KEY,
                    dedup_key TEXT,
                    created_at TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    alert_type TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'INFO',
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    delivered_channels TEXT NOT NULL DEFAULT '[]',
                    acknowledged INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS app_kv (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS oms_orders (
                    cl_ord_id TEXT PRIMARY KEY,
                    exchange_ord_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    inst_id TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    requested_sz REAL NOT NULL,
                    filled_sz REAL NOT NULL DEFAULT 0.0,
                    avg_fill_price REAL NOT NULL DEFAULT 0.0,
                    stop_loss_price REAL NOT NULL DEFAULT 0.0,
                    leverage REAL NOT NULL DEFAULT 1.0,
                    fee_paid REAL NOT NULL DEFAULT 0.0,
                    state TEXT NOT NULL DEFAULT 'CREATED',
                    simulated INTEGER NOT NULL DEFAULT 1,
                    source TEXT NOT NULL DEFAULT 'MANUAL',
                    error_msg TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    pw_fingerprint TEXT NOT NULL,
                    client_ip TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS equity_snapshots (
                    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recorded_at TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    equity REAL NOT NULL,
                    high_water_mark REAL NOT NULL,
                    drawdown_pct REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS scan_jobs (
                    job_id TEXT PRIMARY KEY,
                    market TEXT NOT NULL,
                    target_close_date TEXT NOT NULL,
                    scheduled_at TEXT NOT NULL,
                    rule_version TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    trigger_type TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    universe_known INTEGER NOT NULL DEFAULT 0,
                    universe_count INTEGER,
                    universe_snapshot_hash TEXT NOT NULL DEFAULT '',
                    universe_snapshot_json TEXT NOT NULL DEFAULT '[]',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 3,
                    lease_owner TEXT,
                    lease_token TEXT,
                    lease_expires_at TEXT,
                    heartbeat_at TEXT,
                    started_at TEXT,
                    completed_at TEXT,
                    end_reason TEXT NOT NULL DEFAULT '',
                    recovery_only INTEGER NOT NULL DEFAULT 0,
                    is_complete_coverage INTEGER NOT NULL DEFAULT 0,
                    latest_attempt_id TEXT,
                    summary_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL,
                    UNIQUE(market, target_close_date)
                );

                CREATE TABLE IF NOT EXISTS scan_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    attempt_no INTEGER NOT NULL,
                    trigger_type TEXT NOT NULL,
                    recovery_only INTEGER NOT NULL DEFAULT 0,
                    rule_version TEXT NOT NULL DEFAULT '',
                    config_hash TEXT NOT NULL DEFAULT '',
                    version_superseded INTEGER NOT NULL DEFAULT 0,
                    lease_owner TEXT NOT NULL,
                    lease_token TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    heartbeat_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL DEFAULT 'RUNNING',
                    end_reason TEXT NOT NULL DEFAULT '',
                    summary_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS scan_symbol_results (
                    attempt_id TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    status TEXT NOT NULL,
                    bar_count INTEGER NOT NULL DEFAULT 0,
                    last_bar_date TEXT,
                    detail TEXT NOT NULL DEFAULT '',
                    rank_index INTEGER,
                    signal_json TEXT,
                    PRIMARY KEY (attempt_id, market, symbol)
                );

                CREATE TABLE IF NOT EXISTS ledger_adjustments (
                    adjustment_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    position_id TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    adjustment_type TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    delta_amount REAL NOT NULL DEFAULT 0.0,
                    reason TEXT NOT NULL,
                    evidence_ref TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'PENDING_VERIFICATION',
                    detail_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS strategy_intents (
                    intent_id TEXT PRIMARY KEY,
                    environment TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    inst_id TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    action_type TEXT NOT NULL DEFAULT 'OPEN',
                    cl_ord_id TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL DEFAULT 'CREATED',
                    frozen_reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS order_fills (
                    fill_id TEXT PRIMARY KEY,
                    environment TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    exchange_event_id TEXT NOT NULL,
                    intent_id TEXT,
                    cycle_id TEXT,
                    cl_ord_id TEXT,
                    exchange_ord_id TEXT,
                    inst_id TEXT NOT NULL,
                    side TEXT NOT NULL,
                    qty_dec TEXT NOT NULL,
                    price_dec TEXT NOT NULL,
                    fee_dec TEXT NOT NULL DEFAULT '0',
                    currency TEXT NOT NULL DEFAULT 'USDT',
                    event_time_utc TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    UNIQUE(environment, account_id, exchange_event_id)
                );

                CREATE TABLE IF NOT EXISTS fee_events (
                    fee_id TEXT PRIMARY KEY,
                    environment TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    exchange_event_id TEXT NOT NULL,
                    cycle_id TEXT,
                    inst_id TEXT NOT NULL,
                    fee_type TEXT NOT NULL,
                    amount_dec TEXT NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'USDT',
                    event_time_utc TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    UNIQUE(environment, account_id, exchange_event_id)
                );

                CREATE TABLE IF NOT EXISTS position_cycles (
                    cycle_id TEXT PRIMARY KEY,
                    environment TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    inst_id TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    open_qty_dec TEXT NOT NULL DEFAULT '0',
                    max_qty_dec TEXT NOT NULL DEFAULT '0',
                    avg_entry_dec TEXT NOT NULL DEFAULT '0',
                    realized_pnl_dec TEXT NOT NULL DEFAULT '0',
                    total_fees_dec TEXT NOT NULL DEFAULT '0',
                    total_funding_dec TEXT NOT NULL DEFAULT '0',
                    currency TEXT NOT NULL DEFAULT 'USDT',
                    opened_at TEXT NOT NULL,
                    closed_at TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reconciliation_discrepancies (
                    disc_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    environment TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    cycle_id TEXT,
                    symbol TEXT NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'USDT',
                    expected_amount TEXT NOT NULL,
                    actual_amount TEXT NOT NULL,
                    diff_amount TEXT NOT NULL,
                    tolerance TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    detail_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS account_cashflows (
                    cf_id TEXT PRIMARY KEY,
                    recorded_at TEXT NOT NULL,
                    environment TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    key_version TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    amount_dec TEXT NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'USDT',
                    continuity_verified INTEGER NOT NULL DEFAULT 1,
                    note TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS config_audit_log (
                    change_id TEXT PRIMARY KEY,
                    changed_at TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'OPERATOR',
                    scope TEXT NOT NULL DEFAULT 'PERSISTENT',
                    old_hash TEXT NOT NULL,
                    new_hash TEXT NOT NULL,
                    diff_json TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    rolled_back_from TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_scan_jobs_market_close
                    ON scan_jobs(market, target_close_date DESC);
                CREATE INDEX IF NOT EXISTS idx_scan_attempts_job
                    ON scan_attempts(job_id, attempt_no DESC);
                CREATE INDEX IF NOT EXISTS idx_scan_symbol_results_job_status
                    ON scan_symbol_results(job_id, status);
                CREATE INDEX IF NOT EXISTS idx_ledger_adjustments_pos
                    ON ledger_adjustments(position_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_order_fills_cycle
                    ON order_fills(cycle_id, event_time_utc);
                CREATE INDEX IF NOT EXISTS idx_position_cycles_open
                    ON position_cycles(environment, account_id, inst_id, status);
                CREATE INDEX IF NOT EXISTS idx_cashflows_acct
                    ON account_cashflows(environment, account_id, recorded_at DESC);
                """
            )
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(market_accounts)").fetchall()]
            for field in ("loss_since", "loss_bars_left", "manual_until"):
                if field not in cols:
                    kind = "INTEGER" if field == "loss_bars_left" else "TEXT"
                    conn.execute(f"ALTER TABLE market_accounts ADD COLUMN {field} {kind}")
            pos_cols = {r["name"] for r in conn.execute("PRAGMA table_info(positions)")}
            for field in ("plan_json", "review_json", "pending_exit"):
                if field not in pos_cols:
                    conn.execute(f"ALTER TABLE positions ADD COLUMN {field} TEXT")
            if "policy_mode" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN policy_mode TEXT NOT NULL DEFAULT 'AUTO'")
            if "high_water_mark" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN high_water_mark REAL NOT NULL DEFAULT 0.0")
            if "last_equity" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN last_equity REAL NOT NULL DEFAULT 0.0")
            if "drawdown_pct" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN drawdown_pct REAL NOT NULL DEFAULT 0.0")
            if "daily_start_equity" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN daily_start_equity REAL NOT NULL DEFAULT 0.0")
            if "last_equity_update_at" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN last_equity_update_at TEXT")
            # Backfill HWM for existing rows where high_water_mark == 0
            conn.execute(
                """
                UPDATE market_accounts
                SET high_water_mark = MAX(initial_capital, active_cash + vault_locked),
                    last_equity = active_cash + vault_locked,
                    daily_start_equity = CASE WHEN daily_start_equity <= 0 THEN active_cash + vault_locked ELSE daily_start_equity END
                WHERE high_water_mark <= 0
                """
            )
            cols_oms = [r["name"] for r in conn.execute("PRAGMA table_info(oms_orders)").fetchall()]
            if "mirror_position_id" not in cols_oms:
                conn.execute("ALTER TABLE oms_orders ADD COLUMN mirror_position_id TEXT")
            if "mirror_entry" not in cols_oms:
                conn.execute("ALTER TABLE oms_orders ADD COLUMN mirror_entry INTEGER NOT NULL DEFAULT 0")
            if "plan_json" not in cols_oms:
                conn.execute("ALTER TABLE oms_orders ADD COLUMN plan_json TEXT")
            if "ref_price" not in cols_oms:
                conn.execute("ALTER TABLE oms_orders ADD COLUMN ref_price REAL NOT NULL DEFAULT 0.0")
            if "ct_val" not in cols_oms:
                conn.execute("ALTER TABLE oms_orders ADD COLUMN ct_val REAL NOT NULL DEFAULT 1.0")
            cols_alerts = [r["name"] for r in conn.execute("PRAGMA table_info(alerts)").fetchall()]
            if "resolved" not in cols_alerts:
                conn.execute("ALTER TABLE alerts ADD COLUMN resolved INTEGER NOT NULL DEFAULT 0")
            if "resolved_at" not in cols_alerts:
                conn.execute("ALTER TABLE alerts ADD COLUMN resolved_at TEXT")
            for col_name, col_def in (
                ("first_seen_at", "TEXT"),
                ("last_seen_at", "TEXT"),
                ("occurrence_count", "INTEGER NOT NULL DEFAULT 1"),
                ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
                ("acknowledged_at", "TEXT"),
                ("recovered_at", "TEXT"),
                ("silenced_until", "TEXT"),
                ("delivery_verified", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in cols_alerts:
                    conn.execute(f"ALTER TABLE alerts ADD COLUMN {col_name} {col_def}")
            cols_attempts = [r["name"] for r in conn.execute("PRAGMA table_info(scan_attempts)").fetchall()]
            for col_name, col_def in (
                ("rule_version", "TEXT NOT NULL DEFAULT ''"),
                ("config_hash", "TEXT NOT NULL DEFAULT ''"),
                ("version_superseded", "INTEGER NOT NULL DEFAULT 0"),
                ("universe_refresh_transition", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col_name not in cols_attempts:
                    conn.execute(f"ALTER TABLE scan_attempts ADD COLUMN {col_name} {col_def}")
            cols_jobs = [r["name"] for r in conn.execute("PRAGMA table_info(scan_jobs)").fetchall()]
            if "universe_refresh_ready" not in cols_jobs:
                conn.execute("ALTER TABLE scan_jobs ADD COLUMN universe_refresh_ready INTEGER NOT NULL DEFAULT 1")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS worker_job_runs (
                    run_id TEXT PRIMARY KEY,
                    job_name TEXT NOT NULL,
                    trigger_source TEXT NOT NULL DEFAULT 'SCHEDULED',
                    started_at_utc TEXT NOT NULL,
                    finished_at_utc TEXT,
                    status TEXT NOT NULL,
                    attempt_id TEXT,
                    orders_delta INTEGER NOT NULL DEFAULT 0,
                    intents_delta INTEGER NOT NULL DEFAULT 0,
                    error_detail TEXT NOT NULL DEFAULT '',
                    rule_version TEXT NOT NULL DEFAULT '',
                    config_hash TEXT NOT NULL DEFAULT '',
                    deployment_commit TEXT NOT NULL DEFAULT 'local',
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    fault_key TEXT NOT NULL DEFAULT '',
                    severity_grade TEXT NOT NULL DEFAULT 'OK',
                    resolved INTEGER NOT NULL DEFAULT 1,
                    resolved_by_run_id TEXT,
                    resolved_at_utc TEXT,
                    resolves_run_id TEXT
                )
                """
            )
            cols_wjr = [r["name"] for r in conn.execute("PRAGMA table_info(worker_job_runs)").fetchall()]
            for col_name, col_def in (
                ("fault_key", "TEXT NOT NULL DEFAULT ''"),
                ("severity_grade", "TEXT NOT NULL DEFAULT 'OK'"),
                ("resolved", "INTEGER NOT NULL DEFAULT 1"),
                ("resolved_by_run_id", "TEXT"),
                ("resolved_at_utc", "TEXT"),
                ("resolves_run_id", "TEXT"),
            ):
                if col_name not in cols_wjr:
                    conn.execute(f"ALTER TABLE worker_job_runs ADD COLUMN {col_name} {col_def}")
            # Backfill legacy degraded/failed/lease-busy rows that predate fault_key / resolved tracking
            conn.execute(
                """
                UPDATE worker_job_runs
                SET fault_key = CASE
                        WHEN status = 'SKIPPED_LEASE_BUSY' THEN 'WORKER_LEASE_CONTENTION:' || job_name
                        ELSE 'WORKER_JOB:' || job_name
                    END,
                    severity_grade = CASE
                        WHEN status = 'SKIPPED_LEASE_BUSY' THEN 'TRANSIENT_LEASE_BUSY'
                        WHEN status = 'FAILED' AND job_name IN ('startup_recovery', 'protect', 'live_scan', 'a_share_post_close_sync') THEN 'FAILED_CRITICAL'
                        WHEN status = 'DEGRADED' AND job_name IN ('startup_recovery', 'protect', 'live_scan', 'a_share_post_close_sync') THEN 'DEGRADED_CRITICAL'
                        WHEN status = 'FAILED' THEN 'FAILED_AUX'
                        ELSE 'DEGRADED_AUX'
                    END,
                    resolved = CASE
                        WHEN EXISTS (
                            SELECT 1 FROM worker_job_runs newer
                            WHERE newer.job_name = worker_job_runs.job_name
                              AND newer.status = 'COMPLETED'
                              AND newer.rowid > worker_job_runs.rowid
                        ) THEN 1
                        ELSE 0
                    END
                WHERE status IN ('DEGRADED', 'FAILED', 'SKIPPED_LEASE_BUSY')
                  AND fault_key = ''
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_worker_job_runs_name_time ON worker_job_runs(job_name, started_at_utc DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_worker_job_runs_unresolved ON worker_job_runs(resolved, fault_key)"
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('schema_version', ?, ?)",
                (json.dumps({"version": SCHEMA_VERSION}), _utc_now_iso()),
            )

    def _seed_defaults(self) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            for m, m_cfg in self.config.markets.items():
                conn.execute(
                    """
                    INSERT OR IGNORE INTO market_accounts
                    (market, currency, initial_capital, active_cash, vault_locked, policy_switch, consecutive_losses, updated_at)
                    VALUES (?, ?, ?, ?, 0.0, ?, 0, ?)
                    """,
                    (m.value, m_cfg.currency, m_cfg.initial_capital, m_cfg.initial_capital, m_cfg.policy_switch.value, now),
                )
            conn.execute(
                """
                INSERT OR IGNORE INTO app_kv (key, value_json, updated_at)
                VALUES ('webhooks', ?, ?)
                """,
                (
                    json.dumps(
                        {
                            "enabled": False,
                            "wecom_url": "",
                            "serverchan_key": "",
                            "pushplus_token": "",
                            "scan_interval_minutes": 60,
                        }
                    ),
                    now,
                ),
            )

    # --- Market Account & Policy Switch ---

    def get_market_accounts(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM market_accounts ORDER BY market").fetchall()
        return [dict(r) for r in rows]

    def advance_cooldown(self, market: Market, completed_utc: list[str]) -> None:
        """Recompute remaining bars from the start, never count scans as bars."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM market_accounts WHERE market=?", (market.value,)).fetchone()
            if not row or not row["cooldown_until"]:
                return
            start, manual = row["loss_since"], row["manual_until"]
            if not start and not manual:
                return  # unversioned legacy locks require explicit review
            if manual and manual <= now:
                manual = None
            count = len({ts for ts in completed_utc if start and start < ts <= now})
            left = max(0, self.config.risk.cooldown_bars - count) if start else 0
            reason = f"连亏冷静期 · 剩余 {left} 根" if left else None
            conn.execute(
                "UPDATE market_accounts SET loss_since=?,loss_bars_left=?,manual_until=?,cooldown_until=? WHERE market=?",
                (start if left else None, left, manual, manual or reason, market.value),
            )

    def get_policy_stance(self, market: Market) -> PolicyStance:
        with self._connect() as conn:
            row = conn.execute("SELECT policy_switch FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        if row and row["policy_switch"]:
            return PolicyStance(row["policy_switch"])
        return self.config.markets[market].policy_switch

    def get_policy_mode(self, market: Market) -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT policy_mode FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return str(row["policy_mode"]) if row and row["policy_mode"] else "AUTO"

    def set_policy_stance(self, market: Market, stance: PolicyStance, mode: str = "MANUAL") -> dict[str, Any]:
        now = _utc_now_iso()
        mode_clean = "AUTO" if mode.upper() == "AUTO" else "MANUAL"
        with self._connect() as conn:
            conn.execute(
                "UPDATE market_accounts SET policy_switch = ?, policy_mode = ?, updated_at = ? WHERE market = ?",
                (stance.value, mode_clean, now, market.value),
            )
            row = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return dict(row)

    def set_policy_mode_auto(self, market: Market) -> dict[str, Any]:
        """Switch market policy back to AUTO and sync stance from latest stored policy assessment."""
        now = _utc_now_iso()
        assessments = self.get_policy_assessments()
        auto_stance = assessments.get(market.value, {}).get("stance", PolicyStance.NEUTRAL.value)
        with self._connect() as conn:
            conn.execute(
                "UPDATE market_accounts SET policy_mode = 'AUTO', policy_switch = ?, updated_at = ? WHERE market = ?",
                (auto_stance, now, market.value),
            )
            row = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return dict(row)

    def save_policy_assessment(self, assessment: MarketPolicyAssessment) -> tuple[str, str, bool]:
        """Persist assessment JSON; if market is in AUTO mode, auto-update policy_switch."""
        now = _utc_now_iso()
        payload = asdict(assessment)
        payload["market"] = assessment.market.value
        payload["polarity"] = assessment.polarity.value
        payload["stance"] = assessment.stance.value
        for it in payload.get("items", []):
            it["market"] = assessment.market.value
            it["polarity"] = it["polarity"].value if hasattr(it["polarity"], "value") else str(it["polarity"])

        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO policy_snapshots (market, assessment_json, updated_at) VALUES (?, ?, ?)",
                (assessment.market.value, json.dumps(payload, ensure_ascii=False), now),
            )
            acct = conn.execute(
                "SELECT policy_switch, policy_mode FROM market_accounts WHERE market = ?",
                (assessment.market.value,),
            ).fetchone()
            prev_stance = str(acct["policy_switch"]) if acct else PolicyStance.NEUTRAL.value
            mode = str(acct["policy_mode"]) if acct and acct["policy_mode"] else "AUTO"
            new_stance = assessment.stance.value
            changed = False
            if mode == "AUTO":
                changed = prev_stance != new_stance
                conn.execute(
                    "UPDATE market_accounts SET policy_switch = ?, updated_at = ? WHERE market = ?",
                    (new_stance, now, assessment.market.value),
                )
        return prev_stance, new_stance, changed

    def get_policy_assessments(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT market, assessment_json FROM policy_snapshots").fetchall()
        return {str(r["market"]): json.loads(r["assessment_json"]) for r in rows}

    def activate_manual_cooldown(self, market: Market, days: int = 14) -> dict[str, Any]:
        """Old Demon's active cooldown lock (e.g., 3/7/14 days: close-only, no new openings)."""
        if days <= 0 or days > 90:
            raise ValueError("Cooldown days must be between 1 and 90")
        now = _utc_now_iso()
        until_dt = datetime.now(timezone.utc) + timedelta(days=days)
        tag = until_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._connect() as conn:
            conn.execute(
                "UPDATE market_accounts SET cooldown_until = ?, manual_until = ?, updated_at = ? WHERE market = ?",
                (tag, tag, now, market.value),
            )
            row = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return dict(row)

    def reset_cooldown(self, market: Market) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE market_accounts SET consecutive_losses = 0, cooldown_until = NULL, loss_since=NULL, manual_until=NULL, loss_bars_left=NULL, updated_at = ? WHERE market = ?",
                (now, market.value),
            )
            row = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return dict(row)

    def skim_to_vault(self, market: Market, amount: float) -> dict[str, Any]:
        if amount <= 0:
            raise ValueError("Vault skim amount must be positive")
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
            if not row:
                raise KeyError(f"Unknown market {market.value}")
            skim = min(float(amount), float(row["active_cash"]))
            conn.execute(
                "UPDATE market_accounts SET active_cash = active_cash - ?, vault_locked = vault_locked + ?, updated_at = ? WHERE market = ?",
                (skim, skim, now, market.value),
            )
            updated = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return dict(updated)

    # --- Manual Position Tracking ---

    def list_positions(self, status: str | None = None, market: Market | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM positions WHERE 1=1"
        params: list[Any] = []
        if status:
            query += " AND status = ?"
            params.append(status.upper())
        if market:
            query += " AND market = ?"
            params.append(market.value)
        query += " ORDER BY entry_time DESC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        positions = []
        for row in rows:
            item = dict(row)
            item["plan"] = json.loads(item.pop("plan_json") or "{}")
            item["review"] = json.loads(item.pop("review_json") or "null")
            positions.append(item)
        return positions

    def last_exits(self) -> dict[tuple[str, str, str], str]:
        with self._connect() as conn:
            return {(m, sym, side): ts for m, sym, side, ts in conn.execute(
                "SELECT market, symbol, direction, MAX(exit_time) FROM positions "
                "WHERE status='CLOSED' AND exit_time IS NOT NULL GROUP BY market, symbol, direction"
            )}

    def flag_exit(self, position_id: str, reason: str) -> None:
        """Keep exit intent visible until the entire position closes, independent of alert acknowledgement."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE positions SET pending_exit=? WHERE position_id=? AND status='OPEN' AND pending_exit IS NULL",
                (reason, position_id),
            )

    def pending_exits(self) -> list[dict[str, str]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT position_id,market,symbol,pending_exit FROM positions WHERE status='OPEN' AND pending_exit IS NOT NULL"
            )]

    def review_closed(self, position_id: str, label: str, lesson: str) -> dict[str, str]:
        entry = {"label": label, "lesson": lesson, "updated_at": _utc_now_iso()}
        with self._connect() as conn:
            cur = conn.execute("UPDATE positions SET review_json=? WHERE position_id=? AND status='CLOSED'",
                               (json.dumps(entry, ensure_ascii=False), position_id))
            if not cur.rowcount:
                raise KeyError("只允许复盘已平仓记录")
        return entry

    def open_manual_position(
        self,
        market: Market,
        symbol: str,
        direction: Direction,
        entry_price: float,
        quantity: float,
        stop_price: float,
        leverage: float = 1.0,
        conviction_tier: ConvictionTier = ConvictionTier.MEDIUM,
        conviction_score: float = 70.0,
        strategy_name: str = "manual",
        timeframe: str = "1D",
        entry_atr: float = 0.0,
        notes: str = "",
        plan: dict[str, str] | None = None,
        _transaction: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        m_cfg = self.config.markets[market]
        if direction == Direction.SHORT and not m_cfg.allow_short:
            raise ValueError(f"{market.value} strictly forbids SHORT positions")
        if leverage > m_cfg.max_leverage:
            raise ValueError(f"Leverage {leverage}x exceeds {market.value} ceiling {m_cfg.max_leverage}x")
        if entry_price <= 0 or quantity <= 0:
            raise ValueError("entry_price and quantity must be positive")
        if direction == Direction.LONG and stop_price >= entry_price:
            raise ValueError("LONG stop_price must be strictly below entry_price")
        if direction == Direction.SHORT and stop_price <= entry_price:
            raise ValueError("SHORT stop_price must be strictly above entry_price")

        notional = entry_price * quantity
        margin_used = notional / max(1.0, leverage)
        pos_id = f"POS-{market.value}-{uuid.uuid4().hex[:8].upper()}"
        now = _utc_now_iso()
        est_atr = entry_atr if entry_atr > 0 else abs(entry_price - stop_price) / 2.0

        with (nullcontext(_transaction) if _transaction else self._connect()) as conn:
            if _transaction is None:
                conn.execute("BEGIN IMMEDIATE")
                self._check_market_slot(conn, market, symbol)
            acct = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
            if acct and float(acct["active_cash"]) < margin_used:
                raise ValueError(
                    f"Insufficient free cash in {market.value}: need {margin_used:,.2f}, have {float(acct['active_cash']):,.2f}"
                )
            conn.execute(
                "UPDATE market_accounts SET active_cash = active_cash - ?, updated_at = ? WHERE market = ?",
                (margin_used, now, market.value),
            )
            conn.execute(
                """
                INSERT INTO positions (
                    position_id, market, symbol, direction, timeframe, strategy_name,
                    conviction_tier, conviction_score, stage, entry_time, avg_entry_price,
                    quantity, initial_quantity, margin_used, leverage,
                    initial_stop_price, current_stop_price, highest_price, lowest_price,
                    entry_atr, adds_count, breakeven_activated, climax_trimmed, status, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 'OPEN', ?)
                """,
                (
                    pos_id,
                    market.value,
                    symbol,
                    direction.value,
                    timeframe,
                    strategy_name,
                    conviction_tier.value,
                    conviction_score,
                    PositionStage.PROBE.value,
                    now,
                    entry_price,
                    quantity,
                    quantity,
                    margin_used,
                    leverage,
                    stop_price,
                    stop_price,
                    entry_price,
                    entry_price,
                    est_atr,
                    notes,
                ),
            )
            snapshot = {
                **(plan or {}), "initial_entry": entry_price, "initial_stop": stop_price,
                "risk_amount": abs(entry_price-stop_price)*quantity,
                "exit_mode": self.config.framework.exit_mode, "version": self.config.framework.rule_version,
            }
            conn.execute("UPDATE positions SET plan_json=? WHERE position_id=?",
                         (json.dumps(snapshot, ensure_ascii=False), pos_id))
            row = conn.execute("SELECT * FROM positions WHERE position_id = ?", (pos_id,)).fetchone()
        return dict(row)

    def get_position(self, position_id: str | dict[str, Any]) -> dict[str, Any] | None:
        pid = str(position_id.get("position_id") if isinstance(position_id, dict) else position_id)
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM positions WHERE position_id = ?", (pid,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["plan"] = json.loads(d["plan_json"]) if d.get("plan_json") else {}
        return d

    def pyramid_add_position(
        self,
        position_id: str,
        add_price: float,
        add_quantity: float,
        new_stop_price: float | None = None,
    ) -> dict[str, Any]:
        """Floating-profit pyramiding add-on (constitutional rule: strictly blocks averaging down!)."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM positions WHERE position_id = ? AND status = 'OPEN'", (position_id,)).fetchone()
            if not row:
                raise KeyError(f"Open position {position_id} not found")

            direction = Direction(row["direction"])
            avg_entry = float(row["avg_entry_price"])
            in_profit = (add_price > avg_entry) if direction == Direction.LONG else (add_price < avg_entry)
            if not in_profit:
                raise ValueError("Constitutional violation: NEVER add to a losing position (严禁浮亏摊平)")

            adds_count = int(row["adds_count"])
            max_adds, ratios = self.config.framework.pyramiding_rules_for(row["market"])
            if adds_count >= max_adds:
                raise ValueError(f"Tony 正金字塔护栏（{row['market']}）：已达该市场最大加仓次数 ({max_adds} 次封顶)")

            init_qty = float(row["initial_quantity"])
            step_ratio = float(ratios[adds_count]) if adds_count < len(ratios) else float(self.config.risk.pyramiding_max_add_ratio)
            if add_quantity > init_qty * step_ratio + 1e-9:
                raise ValueError(
                    f"Tony 正金字塔护栏（第 {adds_count + 1} 次加仓）：单次加仓数量不得超过首仓的 {step_ratio:.2f}x（当前上限 {init_qty * step_ratio:.4f}）"
                )

            market = Market(row["market"])
            m_cfg = self.config.markets[market]
            cur_qty = float(row["quantity"])
            new_qty = cur_qty + add_quantity
            new_avg = (avg_entry * cur_qty + add_price * add_quantity) / new_qty
            extra_margin = min(
                float(row["margin_used"]),
                (add_price * add_quantity) / max(1.0, min(m_cfg.max_leverage, 3.0)),
            )
            acct = conn.execute("SELECT active_cash FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
            extra_margin = min(extra_margin, max(0.0, float(acct["active_cash"]) * 0.95))
            new_margin = float(row["margin_used"]) + extra_margin
            # Cost-basis leverage (note: since add_price is strictly in floating profit, mark-to-market effective
            # leverage including unrealized profit is strictly LOWER than cost-basis leverage!)
            new_lev = (new_qty * new_avg) / max(new_margin, 1e-6)
            if new_lev > m_cfg.max_leverage + 1e-6:
                raise ValueError(f"Resulting leverage {new_lev:.2f}x exceeds market cap {m_cfg.max_leverage}x")

            cur_stop = float(row["current_stop_price"])
            final_stop = cur_stop
            if new_stop_price is not None:
                if direction == Direction.LONG and new_stop_price > cur_stop:
                    final_stop = new_stop_price
                elif direction == Direction.SHORT and new_stop_price < cur_stop:
                    final_stop = new_stop_price

            conn.execute(
                "UPDATE market_accounts SET active_cash = active_cash - ?, updated_at = ? WHERE market = ?",
                (extra_margin, now, market.value),
            )
            conn.execute(
                """
                UPDATE positions
                SET avg_entry_price = ?, quantity = ?, margin_used = ?, leverage = ?,
                    current_stop_price = ?, adds_count = adds_count + 1, stage = 'CONFIRMED'
                WHERE position_id = ?
                """,
                (new_avg, new_qty, new_margin, new_lev, final_stop, position_id),
            )
            updated = conn.execute("SELECT * FROM positions WHERE position_id = ?", (position_id,)).fetchone()
        return dict(updated)

    def update_position_stop(self, position_id: str, new_stop_price: float, mark_breakeven: bool = False) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM positions WHERE position_id = ? AND status = 'OPEN'", (position_id,)).fetchone()
            if not row:
                raise KeyError(f"Open position {position_id} not found")
            direction = Direction(row["direction"])
            cur_stop = float(row["current_stop_price"])
            # Monotonic ratchet guardrail: stop-loss should not widen risk
            if direction == Direction.LONG and new_stop_price < cur_stop:
                raise ValueError("Stop-loss cannot be lowered on a LONG position (动态止损只进不退)")
            if direction == Direction.SHORT and new_stop_price > cur_stop:
                raise ValueError("Stop-loss cannot be raised on a SHORT position (动态止损只进不退)")
            stage = PositionStage.CONFIRMED.value if mark_breakeven else row["stage"]
            be = 1 if (mark_breakeven or int(row["breakeven_activated"]) == 1) else 0
            conn.execute(
                "UPDATE positions SET current_stop_price = ?, breakeven_activated = ?, stage = ? WHERE position_id = ?",
                (new_stop_price, be, stage, position_id),
            )
            updated = conn.execute("SELECT * FROM positions WHERE position_id = ?", (position_id,)).fetchone()
        return dict(updated)

    def linked_entry(self, position_id):
        with self._connect() as conn:
            rows=conn.execute("SELECT * FROM oms_orders WHERE mirror_position_id=? AND mirror_entry=1", (position_id,)).fetchall()
        return dict(rows[0]) if len(rows)==1 else None

    def _record_live_exit(self, conn, receipt) -> None:
        """Persist proof, position changes and any entry freeze in one SQLite transaction."""
        stamp = datetime.now(timezone.utc).timestamp()
        detail = {"position_id": receipt.position_id, "reason": receipt.reason}
        conn.execute(
            "INSERT INTO live_events(recorded_at,name,actor,detail) VALUES(?, 'CLOSED', 'RECONCILE', ?)",
            (stamp, json.dumps(detail)),
        )
        reason = FORCED_EXIT_LOCKS.get(receipt.reason)
        if reason:
            # Rotate the generation even when the operator had already paused entries.
            # An earlier confirmation to resume must not clear this new incident.
            self._write_kill_switch(conn, True, reason, "BLOCK_NEW_ORDERS", incident=receipt.reason)
            conn.execute(
                "INSERT INTO live_events(recorded_at,name,actor,detail) VALUES(?, 'FROZEN', 'RECONCILE', ?)",
                (stamp, json.dumps({"reasons": [receipt.reason], "position_id": receipt.position_id})),
            )

    def apply_closure(self, receipt):
        return self.close_manual_position(receipt.position_id,receipt.price,receipt.reason,_receipt=receipt)

    def close_manual_position(
        self,
        position_id: str,
        exit_price: float,
        exit_reason: str = "MANUAL_EXIT",
        close_ratio: float = 1.0,
        *, _receipt=None,
    ) -> dict[str, Any]:
        if exit_price <= 0 or not (0.0 < close_ratio <= 1.0):
            raise ValueError("Invalid exit_price or close_ratio")
        now = _receipt.closed_at if _receipt else _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if _receipt and conn.execute("SELECT 1 FROM exchange_closures WHERE event_key=? OR position_id=?",(_receipt.key,position_id)).fetchone():
                return {}
            row = conn.execute("SELECT * FROM positions WHERE position_id = ? AND status = 'OPEN'", (position_id,)).fetchone()
            if not row:
                raise KeyError(f"Open position {position_id} not found")

            direction = Direction(row["direction"])
            qty = float(row["quantity"])
            avg_entry = float(row["avg_entry_price"])
            margin_used = float(row["margin_used"])
            close_qty = qty * close_ratio
            release_margin = margin_used * close_ratio
            pnl = (exit_price - avg_entry) * close_qty if direction == Direction.LONG else (avg_entry - exit_price) * close_qty
            if _receipt:
                if row["adds_count"] or row["realized_pnl"] or qty != _receipt.quantity:
                    raise ValueError("对账期间仓位已变化")
                conn.execute("INSERT INTO exchange_closures VALUES(?,?,?)",(_receipt.key,position_id,json.dumps(_receipt.evidence())))
                if self.config.system.environment == "live":
                    self._record_live_exit(conn, _receipt)
                pnl=_receipt.net
            market = row["market"]
            m_cfg = self.config.markets.get(Market(market))
            if m_cfg is not None and m_cfg.t_plus_one and exit_reason != "RISK_HALT":
                entry_day = str(row["entry_time"])[:10]
                today_day = now[:10]
                if entry_day == today_day:
                    raise ValueError(f"A股 T+1 限制：{row['symbol']} 当日 ({entry_day}) 开仓，严禁当日平仓卖出！")

            conn.execute(
                "UPDATE market_accounts SET active_cash = active_cash + ?, updated_at = ? WHERE market = ?",
                (release_margin + pnl, now, market),
            )

            if close_ratio == 1:
                total_realized = float(row["realized_pnl"]) + pnl
                conn.execute(
                    """
                    UPDATE positions
                    SET status = 'CLOSED', pending_exit = NULL, exit_time = ?, exit_price = ?, exit_reason = ?,
                        realized_pnl = ?, quantity = 0.0, margin_used = 0.0
                    WHERE position_id = ?
                    """,
                    (now, exit_price, exit_reason, total_realized, position_id),
                )
                # Update consecutive loss counter & cooldown guardrail
                if total_realized < 0:
                    acct = conn.execute("SELECT consecutive_losses FROM market_accounts WHERE market = ?", (market,)).fetchone()
                    new_losses = int(acct["consecutive_losses"]) + 1
                    if new_losses >= self.config.risk.max_consecutive_losses:
                        conn.execute(
                            "UPDATE market_accounts SET consecutive_losses=0, cooldown_until=?, loss_since=?, loss_bars_left=?, updated_at=? WHERE market=?",
                            (f"连亏冷静期 · 剩余 {self.config.risk.cooldown_bars} 根", now, self.config.risk.cooldown_bars, now, market),
                        )
                    else:
                        conn.execute(
                            "UPDATE market_accounts SET consecutive_losses = ?, updated_at = ? WHERE market = ?",
                            (new_losses, now, market),
                        )
                elif total_realized > 0:
                    conn.execute(
                        "UPDATE market_accounts SET consecutive_losses = 0, updated_at = ? WHERE market = ?",
                        (now, market),
                    )
            else:
                conn.execute(
                    """
                    UPDATE positions
                    SET quantity = ?, margin_used = ?, realized_pnl = realized_pnl + ?,
                        climax_trimmed = 1, stage = 'CLIMAX_TRIMMED'
                    WHERE position_id = ?
                    """,
                    (qty - close_qty, margin_used - release_margin, pnl, position_id),
                )
            updated = conn.execute("SELECT * FROM positions WHERE position_id = ?", (position_id,)).fetchone()
        return dict(updated)

    # --- Alerts & Webhooks ---

    def get_webhook_config(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'webhooks'").fetchone()
        raw = json.loads(row["value_json"]) if row else {}
        return {
            "enabled": bool(raw.get("enabled", False)),
            "wecom_url": str(raw.get("wecom_url", "")),
            "serverchan_key": str(raw.get("serverchan_key", "")),
            "pushplus_token": str(raw.get("pushplus_token", "")),
            "scan_interval_minutes": int(raw.get("scan_interval_minutes", 60)),
            "quiet_routine_noise": bool(raw.get("quiet_routine_noise", True)),
        }

    def save_webhook_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now_iso()
        cur = self.get_webhook_config()
        for k in ("enabled", "wecom_url", "serverchan_key", "pushplus_token", "scan_interval_minutes", "quiet_routine_noise"):
            if k in payload:
                cur[k] = payload[k]
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('webhooks', ?, ?)",
                (json.dumps(cur), now),
            )
        return cur

    def has_alert_dedup(self, dedup_key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM alerts WHERE dedup_key = ? LIMIT 1", (dedup_key,)).fetchone()
        return row is not None

    def record_alert(
        self,
        market: str,
        symbol: str,
        alert_type: str,
        severity: str,
        title: str,
        message: str,
        detail: dict[str, Any] | None = None,
        delivered_channels: list[str] | None = None,
        dedup_key: str | None = None,
    ) -> dict[str, Any]:
        alert_id = f"ALT-{uuid.uuid4().hex[:8].upper()}"
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO alerts (
                    alert_id, dedup_key, created_at, market, symbol, alert_type,
                    severity, title, message, detail_json, delivered_channels, acknowledged
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    alert_id,
                    dedup_key,
                    now,
                    market,
                    symbol,
                    alert_type,
                    severity,
                    title,
                    message,
                    json.dumps(detail or {}, ensure_ascii=False, default=str),
                    json.dumps(delivered_channels or []),
                ),
            )
            row = conn.execute("SELECT * FROM alerts WHERE alert_id = ?", (alert_id,)).fetchone()
        return self._format_alert(row)

    def count_alerts_since(self, date_prefix_utc: str, alert_prefix: str = "OKX_AUTO_") -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM alerts WHERE created_at >= ? AND alert_type LIKE ?",
                (date_prefix_utc, f"{alert_prefix}%"),
            ).fetchone()
        return int(row["c"]) if row else 0

    def credit_enabled(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key='credit_auto'").fetchone()
        return bool(row and json.loads(row[0]).get("enabled") is True)

    def set_credit_enabled(self, enabled: bool) -> None:
        with self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO app_kv VALUES ('credit_auto',?,?)",
                         (json.dumps({"enabled": enabled}), _utc_now_iso()))

    def credit_in_doubt(self) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM paper_decisions WHERE venue='AS01' AND status='SUBMITTING' LIMIT 1").fetchone() is not None

    def paper_record(self, key, venue, symbol, action, status, reason, detail) -> bool:
        with self._connect() as conn:
            return bool(conn.execute(
                "INSERT OR IGNORE INTO paper_decisions VALUES (?,?,?,?,?,?,?,?)",
                (key, venue, _utc_now_iso(), symbol, action, status, reason, json.dumps(detail, ensure_ascii=False)),
            ).rowcount)

    def finish_credit_order(self, key, order, position_id):
        with self._connect() as conn:
            conn.execute("""UPDATE paper_decisions SET status=?, reason=?,
                            detail_json=json_set(detail_json,'$.order',json(?),'$.position_id',?)
                            WHERE event_key=? AND status='SUBMITTING'""",
                         (order["status"], order["reason"], json.dumps(order), position_id, key))

    def paper_records(
        self, limit=60, *, venue: str | None = None, query: str = "",
        symbols: tuple[str, ...] = (), market: Market | None = None,
    ):
        """Filter the full ledger before limiting, including legacy contract names."""
        where = []
        args: list[Any] = []
        if venue:
            where.append("venue = ?")
            args.append(venue)
        if symbols:
            where.append("symbol COLLATE NOCASE IN (" + ",".join("?" for _ in symbols) + ")")
            args.extend(symbols)
            if market:
                # Newer OKX entries carry the originating signal. Reject ambiguous aliases
                # (e.g. XABC as a ticker in its own right) whenever that evidence exists.
                where.append("COALESCE(json_extract(detail_json, '$.market'), ?) = ?")
                args.extend((market.value, market.value))
                where.append("COALESCE(json_extract(detail_json, '$.signal_symbol'), ?) = ? COLLATE NOCASE")
                args.extend((query, query))
        elif query:
            where.append("instr(upper(symbol), upper(?)) > 0")
            args.append(query)
        sql = "SELECT * FROM paper_decisions"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._connect() as conn:
            rows = conn.execute(sql + " ORDER BY created_at DESC, rowid DESC LIMIT ?", (*args, limit)).fetchall()
        records = [dict(row) for row in rows]
        for record in records:
            record["detail"] = json.loads(record.pop("detail_json"))
        return records

    def get_okx_auto_config(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'okx_auto'").fetchone()
        raw = json.loads(row["value_json"]) if row else {}
        return {
            "enabled": bool(raw.get("enabled", False)),
            "min_tier": str(raw.get("min_tier", "MEDIUM")),
            "max_positions": int(raw.get("max_positions", 4)),
            "max_daily_orders": int(raw.get("max_daily_orders", 4)),
            "max_leverage": min(15.0, float(raw.get("max_leverage", 15.0))),
            "risk_per_trade_pct": float(raw.get("risk_per_trade_pct", min(0.030, max([self.config.framework.initial_risk_pct, *self.config.framework.market_initial_risk_pct.values()])))),
            "auto_pyramiding": bool(raw.get("auto_pyramiding", True)),
            "allowed_markets": list(raw.get("allowed_markets", ["BTC", "US_STOCK", "COMMODITY"])),
            "last_run_at": raw.get("last_run_at"),
            "last_summary": str(raw.get("last_summary", "")),
        }

    def save_okx_auto_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now_iso()
        cur = self.get_okx_auto_config()
        allowed_keys = {
            "enabled", "min_tier", "max_positions", "max_daily_orders",
            "max_leverage", "risk_per_trade_pct", "auto_pyramiding", "allowed_markets",
            "last_run_at", "last_summary",
        }
        for k in allowed_keys:
            if k in payload and payload[k] is not None:
                cur[k] = payload[k]
        cur["max_leverage"] = min(15.0, max(1.0, float(cur["max_leverage"])))
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('okx_auto', ?, ?)",
                (json.dumps(cur, ensure_ascii=False), now),
            )
        return cur

    # --- Persistent High Water Mark, Safe Mode Version Guard & Two-State Kill Switch ---

    def update_market_equity_hwm(self, market: Market, current_equity: float) -> dict[str, Any]:
        """P0-7: Persist market equity, monotonic High Water Mark, and drawdown across restarts."""
        now = _utc_now_iso()
        today = now[:10]
        with self._connect() as conn:
            row = conn.execute(
                "SELECT initial_capital, high_water_mark, daily_start_equity, last_equity_update_at FROM market_accounts WHERE market = ?",
                (market.value,),
            ).fetchone()
            if not row:
                return {"high_water_mark": current_equity, "drawdown_pct": 0.0}
            old_hwm = max(float(row["high_water_mark"] or 0.0), float(row["initial_capital"] or 0.0))
            new_hwm = max(old_hwm, float(current_equity))
            dd_pct = max(0.0, (1.0 - float(current_equity) / max(new_hwm, 1e-9)) * 100.0)
            last_upd = str(row["last_equity_update_at"] or "")
            daily_start = float(row["daily_start_equity"] or 0.0)
            if daily_start <= 0 or last_upd[:10] != today:
                daily_start = float(current_equity)
            conn.execute(
                """
                UPDATE market_accounts
                SET last_equity = ?, high_water_mark = ?, drawdown_pct = ?,
                    daily_start_equity = ?, last_equity_update_at = ?, updated_at = ?
                WHERE market = ?
                """,
                (float(current_equity), new_hwm, round(dd_pct, 4), daily_start, now, now, market.value),
            )
            conn.execute(
                """
                INSERT INTO equity_snapshots (recorded_at, scope, equity, high_water_mark, drawdown_pct)
                VALUES (?, ?, ?, ?, ?)
                """,
                (now, market.value, round(float(current_equity), 2), round(new_hwm, 2), round(dd_pct, 4)),
            )
        return {"equity": round(current_equity, 2), "high_water_mark": round(new_hwm, 2), "drawdown_pct": round(dd_pct, 4)}

    def update_global_hwm(
        self, current_global_equity_base: float, *, minimum_hwm: float = 0.0
    ) -> dict[str, Any]:
        """P0-7: Persist consolidated global High Water Mark in app_kv + equity_snapshots."""
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'global_hwm'").fetchone()
            prev = json.loads(row["value_json"]) if row else {}
            old_hwm = float(prev.get("high_water_mark", 0.0))
            new_hwm = max(old_hwm, minimum_hwm, float(current_global_equity_base), 1e-9)
            dd_pct = max(0.0, (1.0 - float(current_global_equity_base) / new_hwm) * 100.0)
            payload = {
                "equity": float(current_global_equity_base)
                if self.config.system.environment == "live"
                else round(float(current_global_equity_base), 2),
                "high_water_mark": new_hwm if self.config.system.environment == "live" else round(new_hwm, 2),
                "drawdown_pct": dd_pct if self.config.system.environment == "live" else round(dd_pct, 4),
                "updated_at": now,
            }
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('global_hwm', ?, ?)",
                (json.dumps(payload), now),
            )
            conn.execute(
                "INSERT INTO equity_snapshots (recorded_at, scope, equity, high_water_mark, drawdown_pct) VALUES (?, 'GLOBAL', ?, ?, ?)",
                (now, payload["equity"], payload["high_water_mark"], payload["drawdown_pct"]),
            )
        return payload

    def get_global_hwm(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'global_hwm'").fetchone()
        if not row:
            return {"equity": 0.0, "high_water_mark": 0.0, "drawdown_pct": 0.0, "updated_at": None}
        return json.loads(row["value_json"])

    def check_and_record_runtime_version(
        self,
        *,
        rule_version: str,
        config_hash: str,
        deployment_commit: str = "local",
    ) -> dict[str, Any]:
        """P0-1: Detect strategy/config version drift on startup and enter SAFE_MODE_VERSION_MISMATCH if drifted."""
        now = _utc_now_iso()
        current_meta = {
            "rule_version": rule_version,
            "config_hash": config_hash,
            "schema_version": SCHEMA_VERSION,
            "deployment_commit": deployment_commit,
            "environment": self.config.system.environment,
            "updated_at": now,
        }
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'runtime_version'").fetchone()
            open_cnt = int(conn.execute("SELECT COUNT(*) FROM positions WHERE status = 'OPEN'").fetchone()[0])

        if not row:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('runtime_version', ?, ?)",
                    (json.dumps(current_meta, ensure_ascii=False), now),
                )
            return {"status": "OK", "safe_mode": False, "reason": "", "current": current_meta, "previous": None}

        prev_meta = json.loads(row["value_json"])
        version_drifted = (
            prev_meta.get("rule_version") != rule_version
            or (open_cnt > 0 and prev_meta.get("config_hash") != config_hash)
        )
        if version_drifted:
            reason = (
                f"SAFE_MODE_VERSION_MISMATCH: 检测到策略或配置版本漂移 "
                f"(DB: {prev_meta.get('rule_version')}/{prev_meta.get('config_hash')} -> "
                f"Code: {rule_version}/{config_hash}, 在途持仓={open_cnt})，已自动暂停自动交易，请对账确认后解锁！"
            )
            safe_payload = {
                "status": "SAFE_MODE_VERSION_MISMATCH",
                "safe_mode": True,
                "reason": reason,
                "previous": prev_meta,
                "current": current_meta,
                "updated_at": now,
            }
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('safe_mode', ?, ?)",
                    (json.dumps(safe_payload, ensure_ascii=False), now),
                )
            self.save_okx_auto_config({"enabled": False})
            self.record_alert(
                market="GLOBAL",
                symbol="VERSION_GUARD",
                alert_type="SAFE_MODE_VERSION_MISMATCH",
                severity="CRITICAL",
                title="⚠️ 启动检测到版本漂移，已进入安全模式 (SAFE_MODE_VERSION_MISMATCH)",
                message=reason,
                detail={"previous": prev_meta, "current": current_meta},
            )
            return safe_payload

        # Update commit/hash cleanly when no drift
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('runtime_version', ?, ?)",
                (json.dumps(current_meta, ensure_ascii=False), now),
            )
        return self.get_safe_mode()

    def get_safe_mode(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'safe_mode'").fetchone()
        if not row:
            return {"status": "OK", "safe_mode": False, "reason": ""}
        return json.loads(row["value_json"])

    def acknowledge_safe_mode(self, *, rule_version: str, config_hash: str, deployment_commit: str = "local") -> dict[str, Any]:
        """Explicitly acknowledge version migration after reconciliation and clear SAFE_MODE."""
        now = _utc_now_iso()
        meta = {
            "rule_version": rule_version,
            "config_hash": config_hash,
            "schema_version": SCHEMA_VERSION,
            "deployment_commit": deployment_commit,
            "environment": self.config.system.environment,
            "updated_at": now,
        }
        cleared = {"status": "OK", "safe_mode": False, "reason": "", "acknowledged_at": now, "current": meta}
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('runtime_version', ?, ?)",
                (json.dumps(meta, ensure_ascii=False), now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('safe_mode', ?, ?)",
                (json.dumps(cleared, ensure_ascii=False), now),
            )
        return cleared

    def get_kill_switch(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'kill_switch'").fetchone()
        if not row:
            return {"active": False, "mode": "NONE", "reason": "", "updated_at": None}
        raw = json.loads(row["value_json"])
        raw.setdefault("mode", "BLOCK_NEW_ORDERS" if raw.get("active") else "NONE")
        return raw

    def _write_kill_switch(
        self, conn, active: bool, reason: str, mode: str | None, *, incident: str | None = None
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        resolved_mode = mode if mode else ("BLOCK_NEW_ORDERS" if active else "NONE")
        if resolved_mode not in {"NONE", "BLOCK_NEW_ORDERS", "EMERGENCY_FLATTEN"}:
            resolved_mode = "BLOCK_NEW_ORDERS" if active else "NONE"
        payload = {"active": bool(active), "mode": resolved_mode, "reason": reason.strip(), "updated_at": now}
        if self.config.system.environment == "live":
            payload["lock_id"] = uuid.uuid4().hex
            if active and not incident:
                # A repeated manual pause must not hide an unresolved forced exit.
                prior = conn.execute(
                    """SELECT json_extract(value_json,'$.incident') FROM app_kv
                       WHERE key='kill_switch' AND json_valid(value_json)
                         AND json_extract(value_json,'$.active')=1"""
                ).fetchone()
                incident = prior[0] if prior else None
            if incident in FORCED_EXIT_LOCKS:
                payload.update(incident=incident, reason=FORCED_EXIT_LOCKS[incident])
        conn.execute(
            "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('kill_switch', ?, ?)",
            (json.dumps(payload, ensure_ascii=False), now),
        )
        if active:
            # Missing means disabled. A damaged automation record must not prevent a freeze.
            conn.execute(
                """UPDATE app_kv SET value_json=json_set(value_json,'$.enabled',json('false')),
                   updated_at=? WHERE key='okx_auto' AND json_valid(value_json)""",
                (now,),
            )
        return payload

    def set_kill_switch(self, active: bool, reason: str = "", mode: str | None = None) -> dict[str, Any]:
        """P0-3: Two-state Kill Switch supporting BLOCK_NEW_ORDERS vs EMERGENCY_FLATTEN."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            payload = self._write_kill_switch(conn, active, reason, mode)
        return payload

    # --- Per-Market Sub-Account Circuit Breaker & Worker Job Ledger (F30 / F32) ---

    def get_market_halt(self, market: Market | str) -> dict[str, Any]:
        m_key = market.value if isinstance(market, Market) else str(market).upper()
        kv_key = f"market_halt:{m_key}"
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = ?", (kv_key,)).fetchone()
        if not row:
            return {"market": m_key, "active": False, "mode": "NONE", "reason": "", "updated_at": None}
        data = json.loads(row["value_json"])
        data.setdefault("market", m_key)
        data.setdefault("mode", "BLOCK_MARKET_NEW_ORDERS" if data.get("active") else "NONE")
        return data

    def get_market_halts(self) -> dict[str, dict[str, Any]]:
        return {m.value: self.get_market_halt(m) for m in self.config.markets}

    def set_market_halt(
        self,
        market: Market | str,
        active: bool,
        reason: str = "",
        mode: str | None = None,
    ) -> dict[str, Any]:
        """F30: Per-market independent sub-account halt (never flattens or halts healthy sibling markets)."""
        now = _utc_now_iso()
        m_key = market.value if isinstance(market, Market) else str(market).upper()
        resolved_mode = mode if mode else ("BLOCK_MARKET_NEW_ORDERS" if active else "NONE")
        if resolved_mode not in {"NONE", "BLOCK_MARKET_NEW_ORDERS", "EMERGENCY_FLATTEN_MARKET"}:
            resolved_mode = "BLOCK_MARKET_NEW_ORDERS" if active else "NONE"
        payload = {
            "market": m_key,
            "active": bool(active),
            "mode": resolved_mode,
            "reason": reason.strip(),
            "updated_at": now,
        }
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES (?, ?, ?)",
                (f"market_halt:{m_key}", json.dumps(payload, ensure_ascii=False), now),
            )
        return payload

    def count_oms_orders_and_intents(self) -> tuple[int, int]:
        with self._connect() as conn:
            orders_cnt = int(conn.execute("SELECT COUNT(*) FROM oms_orders").fetchone()[0])
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            intents_cnt = (
                int(conn.execute("SELECT COUNT(*) FROM strategy_intents").fetchone()[0])
                if "strategy_intents" in tables
                else 0
            )
        return orders_cnt, intents_cnt

    def record_worker_job_run(
        self,
        *,
        run_id: str,
        job_name: str,
        trigger_source: str,
        started_at_utc: str,
        finished_at_utc: str | None,
        status: str,
        attempt_id: str | None = None,
        orders_delta: int = 0,
        intents_delta: int = 0,
        error_detail: str = "",
        rule_version: str = "",
        config_hash: str = "",
        deployment_commit: str = "local",
        detail: dict[str, Any] | None = None,
        fault_key: str | None = None,
        severity_grade: str | None = None,
        resolved: bool | None = None,
        resolves_fault_keys: list[str] | None = None,
    ) -> dict[str, Any]:
        critical_jobs = CRITICAL_WORKER_JOBS
        st_up = str(status or "UNKNOWN").upper()
        if fault_key is None:
            if st_up == "COMPLETED":
                eff_fk = ""
            elif st_up == "SKIPPED_LEASE_BUSY":
                eff_fk = f"WORKER_LEASE_CONTENTION:{job_name}"
            else:
                eff_fk = f"WORKER_JOB:{job_name}"
        else:
            eff_fk = fault_key

        if severity_grade is None:
            if st_up == "COMPLETED":
                eff_grade = "OK"
            elif st_up == "SKIPPED_LEASE_BUSY":
                eff_grade = "TRANSIENT_LEASE_BUSY"
            elif st_up == "FAILED":
                eff_grade = "FAILED_CRITICAL" if job_name in critical_jobs else "FAILED_AUX"
            elif st_up == "DEGRADED":
                eff_grade = "DEGRADED_CRITICAL" if job_name in critical_jobs else "DEGRADED_AUX"
            else:
                eff_grade = st_up
        else:
            eff_grade = severity_grade

        eff_resolved = int(st_up == "COMPLETED") if resolved is None else int(bool(resolved))
        if resolves_fault_keys is None:
            target_fks: list[str] = (
                [f"WORKER_JOB:{job_name}", f"WORKER_LEASE_CONTENTION:{job_name}"] if st_up == "COMPLETED" else []
            )
        else:
            target_fks = list(resolves_fault_keys)

        closed_ids: list[str] = []
        res_ts = finished_at_utc or started_at_utc
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if target_fks:
                placeholders = ",".join("?" for _ in target_fks)
                open_rows = conn.execute(
                    f"SELECT run_id FROM worker_job_runs WHERE resolved = 0 AND fault_key IN ({placeholders}) ORDER BY rowid ASC",
                    tuple(target_fks),
                ).fetchall()
                closed_ids = [str(r["run_id"]) for r in open_rows if str(r["run_id"]) != run_id]
                if closed_ids:
                    id_ph = ",".join("?" for _ in closed_ids)
                    conn.execute(
                        f"""
                        UPDATE worker_job_runs
                        SET resolved = 1, resolved_by_run_id = ?, resolved_at_utc = ?
                        WHERE run_id IN ({id_ph})
                        """,
                        (run_id, res_ts, *closed_ids),
                    )

            resolves_str = ",".join(closed_ids) if closed_ids else None
            payload = {
                "run_id": run_id,
                "job_name": job_name,
                "trigger_source": trigger_source,
                "started_at_utc": started_at_utc,
                "finished_at_utc": finished_at_utc,
                "status": st_up,
                "attempt_id": attempt_id,
                "orders_delta": int(orders_delta),
                "intents_delta": int(intents_delta),
                "error_detail": str(error_detail or "")[:500],
                "rule_version": rule_version or self.config.framework.rule_version,
                "config_hash": config_hash or self.config.config_hash(),
                "deployment_commit": deployment_commit,
                "detail": detail or {},
                "fault_key": eff_fk,
                "severity_grade": eff_grade,
                "resolved": bool(eff_resolved),
                "resolved_by_run_id": None,
                "resolved_at_utc": None,
                "resolves_run_id": resolves_str,
            }
            conn.execute(
                """
                INSERT OR REPLACE INTO worker_job_runs (
                    run_id, job_name, trigger_source, started_at_utc, finished_at_utc,
                    status, attempt_id, orders_delta, intents_delta, error_detail,
                    rule_version, config_hash, deployment_commit, detail_json,
                    fault_key, severity_grade, resolved, resolved_by_run_id, resolved_at_utc, resolves_run_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["run_id"],
                    payload["job_name"],
                    payload["trigger_source"],
                    payload["started_at_utc"],
                    payload["finished_at_utc"],
                    payload["status"],
                    payload["attempt_id"],
                    payload["orders_delta"],
                    payload["intents_delta"],
                    payload["error_detail"],
                    payload["rule_version"],
                    payload["config_hash"],
                    payload["deployment_commit"],
                    json.dumps(payload["detail"], ensure_ascii=False),
                    payload["fault_key"],
                    payload["severity_grade"],
                    int(payload["resolved"]),
                    payload["resolved_by_run_id"],
                    payload["resolved_at_utc"],
                    payload["resolves_run_id"],
                ),
            )
        return payload

    def list_worker_job_runs(self, job_name: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if job_name:
                rows = conn.execute(
                    "SELECT * FROM worker_job_runs WHERE job_name = ? ORDER BY started_at_utc DESC, rowid DESC LIMIT ?",
                    (job_name, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM worker_job_runs ORDER BY started_at_utc DESC, rowid DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d.pop("detail_json", "{}") or "{}")
            d["resolved"] = bool(int(d.get("resolved", 1)))
            out.append(d)
        return out

    def list_unresolved_worker_job_runs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM worker_job_runs WHERE resolved = 0 ORDER BY started_at_utc ASC, rowid ASC"
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d.pop("detail_json", "{}") or "{}")
            d["resolved"] = False
            out.append(d)
        return out

    def latest_worker_job_status_map(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT w.*,
                           ROW_NUMBER() OVER (PARTITION BY job_name ORDER BY started_at_utc DESC, rowid DESC) AS rn
                    FROM worker_job_runs w
                ) ranked
                WHERE rn = 1
                """
            ).fetchall()
        res: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            d.pop("rn", None)
            d["detail"] = json.loads(d.pop("detail_json", "{}") or "{}")
            d["resolved"] = bool(int(d.get("resolved", 1)))
            res[str(d["job_name"])] = d
        return res

    def _check_market_slot(self, conn: sqlite3.Connection, market: Market, symbol: str, inst_id: str = "") -> None:
        """Caller holds a write transaction to serialize local and exchange reservations."""
        pending = conn.execute(
            "SELECT inst_id, symbol, market FROM oms_orders WHERE state IN "
            "('CREATED','SUBMITTED','PARTIALLY_FILLED','PENDING_RECONCILIATION','UNKNOWN_NEED_CHECK')"
        ).fetchall()
        occupied = {r[0].upper() for r in conn.execute(
            "SELECT DISTINCT symbol FROM positions WHERE market=? AND status='OPEN'", (market.value,)
        )}
        for row in pending:
            if inst_id and inst_id.upper() == row["inst_id"].upper():
                raise ValueError("该合约已有待确认委托")
            if row["market"] == market.value:
                if symbol.upper() == row["symbol"].upper():
                    raise ValueError("该标的已有待确认委托")
                occupied.add(row["symbol"].upper())
        if symbol.upper() not in occupied and len(occupied) >= self.config.markets[market].max_open_positions:
            raise ValueError("市场持仓名额已满（含待成交委托）")

    def create_oms_order(
        self,
        cl_ord_id: str,
        market: str,
        symbol: str,
        inst_id: str,
        direction: str,
        order_type: str,
        requested_sz: float,
        stop_loss_price: float,
        leverage: float,
        simulated: bool,
        source: str = "MANUAL",
        ref_price: float = 0.0,
        ct_val: float = 1.0,
        plan: dict[str, str] | None = None,
        mirror_entry: bool = False,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM oms_orders WHERE inst_id=? AND state NOT IN ('FILLED','CANCELED','REJECTED','PARTIALLY_FILLED_CANCELED')", (inst_id,)).fetchone():
                raise ValueError("同一合约已有未完成委托，请先对账")
            self._check_market_slot(conn, Market(market), symbol, inst_id)
            conn.execute(
                """
                INSERT INTO oms_orders (
                    cl_ord_id, created_at, updated_at, market, symbol, inst_id,
                    direction, order_type, requested_sz, stop_loss_price, leverage,
                    state, simulated, source, ref_price, ct_val, plan_json, mirror_entry
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', ?, ?, ?, ?, ?, ?)
                """,
                (
                    cl_ord_id, now, now, market, symbol, inst_id,
                    direction, order_type, requested_sz, stop_loss_price, leverage,
                    1 if simulated else 0, source, float(ref_price or 0.0), float(ct_val or 1.0),
                    json.dumps(plan, ensure_ascii=False) if plan else None, int(mirror_entry),
                ),
            )
            row = conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id = ?", (cl_ord_id,)).fetchone()
        return dict(row)

    def update_oms_order(
        self,
        cl_ord_id: str,
        state: str,
        exchange_ord_id: str | None = None,
        filled_sz: float | None = None,
        avg_fill_price: float | None = None,
        fee_paid: float | None = None,
        error_msg: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id = ?", (cl_ord_id,)).fetchone()
            if not cur:
                raise KeyError(f"OMS order {cl_ord_id} not found")
            if cur["state"] in {"FILLED", "CANCELED", "PARTIALLY_FILLED_CANCELED", "REJECTED"}:
                return dict(cur)
            if cur["filled_sz"] and (state == "SUBMITTED" or (filled_sz is not None and filled_sz < cur["filled_sz"])):
                return dict(cur)
            conn.execute(
                """
                UPDATE oms_orders
                SET state = ?, updated_at = ?,
                    exchange_ord_id = COALESCE(?, exchange_ord_id),
                    filled_sz = COALESCE(?, filled_sz),
                    avg_fill_price = COALESCE(?, avg_fill_price),
                    fee_paid = COALESCE(?, fee_paid),
                    error_msg = COALESCE(?, error_msg)
                WHERE cl_ord_id = ?
                """,
                (state, now, exchange_ord_id, filled_sz, avg_fill_price, fee_paid, error_msg, cl_ord_id),
            )
            row = conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id = ?", (cl_ord_id,)).fetchone()
        return dict(row)

    def settle_entry(self, cl_ord_id: str, state: str, filled: float, price: float, fee: float,
                     *, strategy_name: str = "okx_oms", conviction_tier: ConvictionTier = ConvictionTier.MEDIUM,
                     conviction_score: float = 70.0,
                     _transaction: sqlite3.Connection | None = None) -> dict[str, Any]:
        """Apply cumulative exchange fills and ledger updates atomically, including after restart."""
        with (nullcontext(_transaction) if _transaction else self._connect()) as conn:
            if _transaction is None:
                conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id=?", (cl_ord_id,)).fetchone()
            if not row or not row["mirror_entry"]:
                raise ValueError("委托未关联首仓")
            if row["state"] in {"FILLED", "CANCELED", "PARTIALLY_FILLED_CANCELED", "REJECTED"}:
                return dict(row)
            if not all(math.isfinite(v) for v in (filled, price, fee)) or not row["filled_sz"] <= filled <= row["requested_sz"]:
                raise ValueError("交易所累计成交量异常")
            if state == "FILLED" and not math.isclose(filled, row["requested_sz"]):
                raise ValueError("成交终态与委托数量不一致")
            pid = row["mirror_position_id"]
            if filled > row["filled_sz"]:
                qty = filled * row["ct_val"]
                if price <= 0 or qty <= 0:
                    raise ValueError("委托成交价或数量无效")
                if not pid:
                    position = self.open_manual_position(
                        Market(row["market"]), row["symbol"], Direction(row["direction"]), price, qty,
                        row["stop_loss_price"], leverage=row["leverage"], strategy_name=strategy_name,
                        conviction_tier=conviction_tier, conviction_score=conviction_score,
                        notes=f"[OMS:{row['source']}] clOrdId={cl_ord_id}", plan=json.loads(row["plan_json"] or "{}"),
                        _transaction=conn,
                    )
                    pid = position["position_id"]
                else:
                    pos = conn.execute("SELECT * FROM positions WHERE position_id=? AND status='OPEN'", (pid,)).fetchone()
                    if not pos or pos["adds_count"] or not math.isclose(pos["quantity"], row["filled_sz"] * row["ct_val"]):
                        raise ValueError("部分成交后本地持仓已变化，请复核")
                    margin = price * qty / row["leverage"]
                    diff = margin - pos["margin_used"]
                    updated = conn.execute(
                        "UPDATE market_accounts SET active_cash=active_cash-? WHERE market=? AND active_cash>=?",
                        (diff, row["market"], diff),
                    )
                    if not updated.rowcount:
                        raise ValueError("本地可用资金不足，请核对成交")
                    plan = json.loads(pos["plan_json"])
                    plan.update(initial_entry=price, risk_amount=qty * abs(price-row["stop_loss_price"]))
                    conn.execute(
                        "UPDATE positions SET quantity=?,initial_quantity=?,avg_entry_price=?,margin_used=?,plan_json=? "
                        "WHERE position_id=?", (qty, qty, price, margin, json.dumps(plan, ensure_ascii=False), pid),
                    )
            elif filled > 0 and not math.isclose(price, row["avg_fill_price"]):
                raise ValueError("相同成交量的均价变化，请复核")
            conn.execute(
                "UPDATE oms_orders SET state=?,filled_sz=?,avg_fill_price=?,fee_paid=?,mirror_position_id=?,updated_at=? "
                "WHERE cl_ord_id=?", (state, filled, price, fee, pid, _utc_now_iso(), cl_ord_id),
            )
            return dict(conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id=?", (cl_ord_id,)).fetchone())

    def get_oms_order(self, cl_ord_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id = ?", (cl_ord_id,)).fetchone()
        return dict(row) if row else None

    def has_recent_duplicate_oms_order(self, inst_id: str, direction: str, requested_sz: float, window_seconds: int = 60) -> bool:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=window_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM oms_orders
                WHERE inst_id = ? AND direction = ? AND ABS(requested_sz - ?) < 1e-6
                  AND created_at >= ? AND state IN ('CREATED', 'SUBMITTED', 'PARTIALLY_FILLED', 'FILLED')
                LIMIT 1
                """,
                (inst_id, direction, requested_sz, cutoff),
            ).fetchone()
        return row is not None

    def list_oms_orders(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM oms_orders ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def list_pending_oms_orders(self) -> list[dict[str, Any]]:
        """P0-4: Return all OMS orders awaiting exchange fill/reconciliation confirmation."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM oms_orders
                WHERE state IN ('CREATED', 'SUBMITTED', 'PARTIALLY_FILLED', 'PENDING_RECONCILIATION', 'UNKNOWN_NEED_CHECK')
                ORDER BY created_at DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def has_pending_reconciliation_order(self, inst_id_or_symbol: str) -> bool:
        """P0-4: True if symbol/inst_id has an unconfirmed order requiring reconciliation before new orders."""
        key = inst_id_or_symbol.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM oms_orders
                WHERE (UPPER(inst_id) = ? OR UPPER(symbol) = ?)
                  AND state IN ('CREATED', 'SUBMITTED', 'PARTIALLY_FILLED', 'PENDING_RECONCILIATION', 'UNKNOWN_NEED_CHECK')
                LIMIT 1
                """,
                (key, key),
            ).fetchone()
        return row is not None

    def save_reconcile_report(self, report: dict[str, Any]) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('last_reconcile', ?, ?)",
                (json.dumps(report, ensure_ascii=False), now),
            )

    def get_last_reconcile_report(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'last_reconcile'").fetchone()
        return json.loads(row["value_json"]) if row else None

    # --- Server-Side Hashed Auth Sessions (Zero Raw Tokens on Disk) ---

    @staticmethod
    def _hash_token(raw_token: str) -> str:
        return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    def create_auth_session(
        self,
        username: str,
        pw_fingerprint: str,
        client_ip: str = "",
        ttl_seconds: int = 43200,
    ) -> str:
        """Create a cryptographically random session token; persist only its SHA-256 hash."""
        raw_token = secrets.token_urlsafe(32)
        token_hash = self._hash_token(raw_token)
        now_ts = datetime.now(timezone.utc).timestamp()
        exp_ts = now_ts + max(300, ttl_seconds)
        with self._connect() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (now_ts,))
            conn.execute(
                """
                INSERT INTO auth_sessions (token_hash, username, pw_fingerprint, client_ip, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (token_hash, username, pw_fingerprint, client_ip, now_ts, exp_ts),
            )
        return raw_token

    def verify_auth_session(self, raw_token: str, expected_pw_fingerprint: str) -> dict[str, Any] | None:
        if not raw_token or len(raw_token) < 16:
            return None
        token_hash = self._hash_token(raw_token)
        now_ts = datetime.now(timezone.utc).timestamp()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT token_hash, username, pw_fingerprint, expires_at FROM auth_sessions WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if not row:
                return None
            if float(row["expires_at"]) <= now_ts or not secrets.compare_digest(
                str(row["pw_fingerprint"]), expected_pw_fingerprint
            ):
                conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))
                return None
        return {"username": str(row["username"]), "expires_at": float(row["expires_at"])}

    def revoke_auth_session(self, raw_token: str) -> None:
        if not raw_token:
            return
        token_hash = self._hash_token(raw_token)
        with self._connect() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))

    def revoke_all_auth_sessions(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM auth_sessions")

    def list_alerts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM alerts ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._format_alert(r) for r in rows]

    def acknowledge_alert(self, alert_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute("UPDATE alerts SET acknowledged = 1 WHERE alert_id = ?", (alert_id,))
            row = conn.execute("SELECT * FROM alerts WHERE alert_id = ?", (alert_id,)).fetchone()
        if not row:
            raise KeyError(f"Alert {alert_id} not found")
        return self._format_alert(row)

    def resolve_alert(self, alert_id: str) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE alerts SET acknowledged = 1, resolved = 1, resolved_at = ? WHERE alert_id = ?",
                (now, alert_id),
            )
            row = conn.execute("SELECT * FROM alerts WHERE alert_id = ?", (alert_id,)).fetchone()
        if not row:
            raise KeyError(f"Alert {alert_id} not found")
        return self._format_alert(row)

    def save_flatten_report(self, report: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now_iso()
        payload = {**report, "saved_at": now}
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('last_flatten_report', ?, ?)",
                (json.dumps(payload, ensure_ascii=False, default=str), now),
            )
        return payload

    def get_last_flatten_report(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'last_flatten_report'").fetchone()
        if not row:
            return None
        return json.loads(row["value_json"])

    @staticmethod
    def _format_alert(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["detail"] = json.loads(d.pop("detail_json", "{}"))
        d["delivered_channels"] = json.loads(d.get("delivered_channels", "[]"))
        d["resolved"] = int(d.get("resolved") or 0)
        return d

    # --- T01 / T02: Persistent Scan Jobs, Leases, Coverage & Drain ---

    def _connect_immediate(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def get_scan_drain(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'scan_drain'").fetchone()
        if not row:
            return {"active": False, "reason": "", "updated_at": None}
        return json.loads(row["value_json"])

    def set_scan_drain(self, active: bool, reason: str = "", *, now_iso: str | None = None) -> dict[str, Any]:
        ts = now_iso or _utc_now_iso()
        payload = {"active": bool(active), "reason": reason, "updated_at": ts}
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('scan_drain', ?, ?)",
                (json.dumps(payload, ensure_ascii=False), ts),
            )
        return payload

    def get_auto_recovery_config(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'auto_recovery'").fetchone()
        if not row:
            return {"enabled": True, "reason": "", "updated_at": None}
        return json.loads(row["value_json"])

    def set_auto_recovery_enabled(self, enabled: bool, reason: str = "", *, now_iso: str | None = None) -> dict[str, Any]:
        ts = now_iso or _utc_now_iso()
        payload = {"enabled": bool(enabled), "reason": reason, "updated_at": ts}
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('auto_recovery', ?, ?)",
                (json.dumps(payload, ensure_ascii=False), ts),
            )
        return payload

    def claim_scan_job(
        self,
        *,
        market: str,
        target_close_date: str,
        scheduled_at: str,
        rule_version: str,
        config_hash: str,
        trigger_type: str,
        lease_owner: str,
        now_iso: str,
        lease_ttl_seconds: int = 300,
        recovery_only: bool = False,
        max_retries: int = 3,
        universe_known: bool = False,
        universe_symbols: list[str] | None = None,
        allow_rerun_completed: bool = False,
        allow_universe_refresh_transition: bool = False,
    ) -> dict[str, Any] | None:
        """Atomically create or claim a scan window with TTL fencing lease.

        Returns claim dict `{job_id, attempt_id, attempt_no, lease_token, lease_expires_at, frozen_symbols}`
        or `None` when a recovery job is already completed or exhausted.
        Raises `ScanDrainActiveError` if release drain is active, or `ScanLeaseBusyError` if another live lease holds it.
        """
        now_dt = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
        expires_iso = (now_dt + timedelta(seconds=max(1, int(lease_ttl_seconds)))).strftime("%Y-%m-%dT%H:%M:%SZ")
        lease_token = uuid.uuid4().hex
        attempt_id = f"att_{uuid.uuid4().hex[:16]}"
        snap_syms = list(dict.fromkeys(universe_symbols or []))
        snap_json = json.dumps(snap_syms, ensure_ascii=False)
        snap_hash = hashlib.sha256(snap_json.encode("utf-8")).hexdigest()[:16] if universe_known else ""
        uni_count = len(snap_syms) if universe_known else None

        conn = self._connect_immediate()
        try:
            conn.execute("BEGIN IMMEDIATE")
            drain_row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'scan_drain'").fetchone()
            if drain_row:
                drain = json.loads(drain_row["value_json"])
                if drain.get("active"):
                    conn.rollback()
                    raise ScanDrainActiveError(f"发布排水中，禁止领取新扫描任务 ({drain.get('reason', '')})")

            row = conn.execute(
                "SELECT * FROM scan_jobs WHERE market = ? AND target_close_date = ?",
                (market, target_close_date),
            ).fetchone()

            universe_repair_diff: dict[str, Any] | None = None
            universe_refresh_transition = False
            pre_refresh_frozen_symbols: list[str] | None = None
            if row is None:
                job_id = f"scan_{market}_{target_close_date}_{uuid.uuid4().hex[:8]}"
                attempt_no = 1
                version_changed = False
                conn.execute(
                    """
                    INSERT INTO scan_jobs (
                        job_id, market, target_close_date, scheduled_at, rule_version, config_hash,
                        trigger_type, status, universe_known, universe_count, universe_snapshot_hash,
                        universe_snapshot_json, universe_refresh_ready, attempt_count, max_retries,
                        lease_owner, lease_token, lease_expires_at, heartbeat_at, started_at,
                        completed_at, end_reason, recovery_only, is_complete_coverage,
                        latest_attempt_id, summary_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?, ?, 1, 1, ?, ?, ?, ?, ?, ?, NULL, '', ?, 0, ?, '{}', ?)
                    """,
                    (
                        job_id, market, target_close_date, scheduled_at, rule_version, config_hash,
                        trigger_type, int(universe_known), uni_count, snap_hash, snap_json,
                        int(max_retries), lease_owner, lease_token, expires_iso, now_iso, now_iso,
                        int(recovery_only), attempt_id, now_iso,
                    ),
                )
                frozen = snap_syms if universe_known else None
            else:
                job_id = str(row["job_id"])
                status = str(row["status"])
                existing_exp = str(row["lease_expires_at"] or "")
                version_changed = (
                    str(row["config_hash"] or "") != str(config_hash)
                    or str(row["rule_version"] or "") != str(rule_version)
                )
                if status == "RUNNING" and existing_exp > now_iso:
                    conn.rollback()
                    raise ScanLeaseBusyError(
                        f"{market} {target_close_date} 正在由 {row['lease_owner']} 执行中（租约至 {existing_exp}）"
                    )
                if status == "RUNNING" and existing_exp <= now_iso:
                    # Reclaim orphaned crashed attempt before creating a fresh attempt
                    if row["latest_attempt_id"]:
                        conn.execute(
                            """
                            UPDATE scan_attempts
                            SET status = 'INTERRUPTED', finished_at = ?, end_reason = 'LEASE_EXPIRED_RECLAIMED'
                            WHERE attempt_id = ? AND status = 'RUNNING'
                            """,
                            (now_iso, row["latest_attempt_id"]),
                        )
                elif (
                    status == "COMPLETED"
                    and int(row["is_complete_coverage"] or 0) == 1
                    and not allow_rerun_completed
                    and not version_changed
                ):
                    conn.commit()
                    return None

                attempt_cnt = int(row["attempt_count"] or 0)
                eff_max = int(row["max_retries"] or max_retries)
                # P0-2: Separate RECOVERY retry budget from normal SCHEDULED/POST_CLOSE scans and old versions!
                same_ver_rec_row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM scan_attempts
                    WHERE job_id = ? AND recovery_only = 1 AND trigger_type != 'SESSION_REVIEW'
                      AND (config_hash = ? OR config_hash = '')
                      AND (rule_version = ? OR rule_version = '')
                    """,
                    (job_id, config_hash, rule_version),
                ).fetchone()
                same_ver_rec_cnt = int(same_ver_rec_row["cnt"]) if same_ver_rec_row else 0
                already_complete = status == "COMPLETED" and int(row["is_complete_coverage"] or 0) == 1
                if (
                    recovery_only
                    and not allow_rerun_completed
                    and not version_changed
                    and not already_complete
                    and same_ver_rec_cnt >= eff_max
                ):
                    conn.execute(
                        """
                        UPDATE scan_jobs
                        SET status = 'EXHAUSTED', end_reason = 'MAX_RETRIES_EXCEEDED', updated_at = ?
                        WHERE job_id = ? AND NOT (status = 'COMPLETED' AND is_complete_coverage = 1)
                        """,
                        (now_iso, job_id),
                    )
                    conn.commit()
                    return None

                attempt_no = attempt_cnt + 1
                # P0-2 / T34: ALWAYS preserve original frozen candidate snapshot on same-version retries!
                # If a legacy invalid CN exchange suffix (e.g. 000858.SH) is present, repair ONLY that
                # symbol in-place instead of reloading the entire pool (forbids silent pool swap!).
                from quant_system.data.a_share_universe import repair_invalid_cn_symbols_in_place

                prev_frozen = json.loads(row["universe_snapshot_json"] or "[]") if int(row["universe_known"] or 0) else []
                prev_uni_ready = int(row["universe_refresh_ready"] if "universe_refresh_ready" in row.keys() else 1)
                prev_end_reason = str(row["end_reason"] or "")
                was_pre_refresh = (
                    prev_uni_ready == 0
                    or prev_end_reason.startswith("UNIVERSE_REFRESH_")
                    or prev_end_reason == "UNIVERSE_SNAPSHOT_INVALID"
                )
                # F23 / P0-1: Only when the prior attempt ran BEFORE target_close_date dynamic pool
                # finished refreshing (universe_refresh_ready=0) AND the target-date pool is now verified
                # ready, allow a one-time transition to the authoritative target-date universe while
                # preserving the pre-refresh attempt untouched. Once a target-date-verified pool is locked
                # (universe_refresh_ready=1), unexpected same-version swaps remain strictly blocked!
                if was_pre_refresh and allow_universe_refresh_transition and not version_changed:
                    universe_refresh_transition = True
                    pre_refresh_frozen_symbols = list(prev_frozen)
                    keep_known = False
                else:
                    keep_known = bool(int(row["universe_known"] or 0)) and not version_changed
                universe_repair_diff: dict[str, Any] | None = None
                if keep_known:
                    if market == "A_SHARE" and prev_frozen:
                        repaired_frozen, repair_diff = repair_invalid_cn_symbols_in_place(prev_frozen)
                        if repair_diff.get("changed"):
                            frozen = repaired_frozen
                            upd_known = 1
                            upd_count = len(repaired_frozen)
                            upd_json = json.dumps(repaired_frozen, ensure_ascii=False)
                            upd_hash = hashlib.sha256(upd_json.encode("utf-8")).hexdigest()[:16]
                            universe_repair_diff = repair_diff
                        else:
                            frozen = prev_frozen
                            upd_known = 1
                            upd_count = row["universe_count"]
                            upd_hash = row["universe_snapshot_hash"]
                            upd_json = row["universe_snapshot_json"]
                    else:
                        frozen = prev_frozen
                        upd_known = 1
                        upd_count = row["universe_count"]
                        upd_hash = row["universe_snapshot_hash"]
                        upd_json = row["universe_snapshot_json"]
                else:
                    frozen = snap_syms if universe_known else None
                    upd_known = int(universe_known)
                    upd_count = uni_count
                    upd_hash = snap_hash
                    upd_json = snap_json

                conn.execute(
                    """
                    UPDATE scan_jobs
                    SET rule_version = ?, config_hash = ?, trigger_type = ?, status = 'RUNNING',
                        universe_known = ?, universe_count = ?, universe_snapshot_hash = ?,
                        universe_snapshot_json = ?, attempt_count = ?, lease_owner = ?,
                        lease_token = ?, lease_expires_at = ?, heartbeat_at = ?,
                        started_at = COALESCE(started_at, ?), end_reason = '',
                        recovery_only = ?, latest_attempt_id = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        rule_version, config_hash, trigger_type, upd_known, upd_count, upd_hash, upd_json,
                        attempt_no, lease_owner, lease_token, expires_iso, now_iso, now_iso,
                        int(recovery_only), attempt_id, now_iso, job_id,
                    ),
                )

            init_payload: dict[str, Any] = {}
            if universe_repair_diff:
                init_payload["universe_repair_diff"] = universe_repair_diff
            if universe_refresh_transition:
                init_payload["universe_refresh_transition"] = True
                init_payload["pre_refresh_frozen_symbols"] = pre_refresh_frozen_symbols or []
            init_summary = json.dumps(init_payload, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO scan_attempts (
                    attempt_id, job_id, attempt_no, trigger_type, recovery_only,
                    rule_version, config_hash, version_superseded, universe_refresh_transition,
                    lease_owner, lease_token, started_at, heartbeat_at, status, end_reason, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RUNNING', '', ?)
                """,
                (
                    attempt_id, job_id, attempt_no, trigger_type, int(recovery_only),
                    rule_version, config_hash, int(version_changed), int(universe_refresh_transition),
                    lease_owner, lease_token, now_iso, now_iso, init_summary,
                ),
            )
            conn.commit()
            return {
                "job_id": job_id,
                "attempt_id": attempt_id,
                "attempt_no": attempt_no,
                "market": market,
                "target_close_date": target_close_date,
                "lease_owner": lease_owner,
                "lease_token": lease_token,
                "lease_expires_at": expires_iso,
                "recovery_only": recovery_only,
                "frozen_symbols": frozen,
                "universe_repair_diff": universe_repair_diff,
                "universe_refresh_transition": universe_refresh_transition,
                "pre_refresh_frozen_symbols": pre_refresh_frozen_symbols,
            }
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def heartbeat_scan_attempt(
        self,
        *,
        job_id: str,
        attempt_id: str,
        lease_token: str,
        now_iso: str,
        lease_ttl_seconds: int = 300,
    ) -> str:
        """Renew execution lease only if caller still holds the active fencing token."""
        now_dt = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
        expires_iso = (now_dt + timedelta(seconds=max(1, int(lease_ttl_seconds)))).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn = self._connect_immediate()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, lease_token, lease_expires_at FROM scan_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) != "RUNNING"
                or str(row["lease_token"] or "") != lease_token
                or str(row["lease_expires_at"] or "") <= now_iso
            ):
                conn.execute(
                    """
                    UPDATE scan_attempts
                    SET status = 'LEASE_LOST', finished_at = ?, end_reason = 'LEASE_LOST_ON_HEARTBEAT'
                    WHERE attempt_id = ? AND status = 'RUNNING'
                    """,
                    (now_iso, attempt_id),
                )
                conn.commit()
                raise ScanLeaseLostError(f"扫描任务 {job_id} 执行权已失效，禁止继续提交")

            conn.execute(
                "UPDATE scan_jobs SET heartbeat_at = ?, lease_expires_at = ?, updated_at = ? WHERE job_id = ?",
                (now_iso, expires_iso, now_iso, job_id),
            )
            conn.execute(
                "UPDATE scan_attempts SET heartbeat_at = ? WHERE attempt_id = ?",
                (now_iso, attempt_id),
            )
            conn.commit()
            return expires_iso
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def commit_scan_attempt(
        self,
        *,
        job_id: str,
        attempt_id: str,
        lease_token: str,
        now_iso: str,
        status: str,
        end_reason: str,
        universe_known: bool,
        universe_symbols: list[str] | None,
        symbol_results: list[dict[str, Any]],
        is_complete_coverage: bool,
        summary: dict[str, Any],
        universe_refresh_ready: bool = True,
    ) -> dict[str, Any]:
        """Atomically persist symbol coverage results and finalize attempt iff lease token is still valid."""
        snap_syms = list(dict.fromkeys(universe_symbols or []))
        snap_json = json.dumps(snap_syms, ensure_ascii=False)
        snap_hash = hashlib.sha256(snap_json.encode("utf-8")).hexdigest()[:16] if universe_known else ""
        uni_count = len(snap_syms) if universe_known else None
        if not universe_known or not universe_refresh_ready:
            is_complete_coverage = False

        conn = self._connect_immediate()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT market, status, lease_token, lease_expires_at,
                       universe_known, universe_snapshot_json, universe_snapshot_hash, universe_count,
                       universe_refresh_ready
                FROM scan_jobs WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
            att_row = conn.execute(
                "SELECT version_superseded, universe_refresh_transition, summary_json FROM scan_attempts WHERE attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) != "RUNNING"
                or str(row["lease_token"] or "") != lease_token
                or str(row["lease_expires_at"] or "") <= now_iso
            ):
                conn.execute(
                    """
                    UPDATE scan_attempts
                    SET status = 'LEASE_LOST', finished_at = ?, end_reason = 'LEASE_LOST_ON_COMMIT'
                    WHERE attempt_id = ? AND status = 'RUNNING'
                    """,
                    (now_iso, attempt_id),
                )
                conn.commit()
                raise ScanLeaseLostError(f"旧进程失去任务 {job_id} 执行权，已拒绝提交结果")

            if universe_known and status in {"COMPLETED", "DEGRADED"}:
                result_syms = {str(r["symbol"]) for r in symbol_results}
                if len(symbol_results) != len(result_syms) or result_syms != set(snap_syms):
                    conn.rollback()
                    raise ValueError(
                        f"覆盖明细与冻结候选池不一致: expected={len(snap_syms)}, got={len(result_syms)} (unique={len(result_syms)})"
                    )

            # P0-2 / T34 + F23: Forbid treating an unexpected same-version universe pool swap as filling gaps!
            # Only an authorized post-refresh transition from a pre-refresh diagnostic attempt
            # (`universe_refresh_transition=1` and `universe_refresh_ready=True`) may replace the stale pool.
            eff_summary = dict(summary or {})
            eff_status = status if universe_refresh_ready else "DEGRADED"
            eff_end_reason = end_reason
            eff_complete = is_complete_coverage and universe_refresh_ready
            keep_job_uni_json = snap_json
            keep_job_uni_hash = snap_hash
            keep_job_uni_count = uni_count
            keep_job_uni_known = int(universe_known)
            keep_job_uni_ready = int(bool(universe_refresh_ready))
            ver_sup = bool(int(att_row["version_superseded"] or 0)) if att_row is not None else False
            uni_trans = bool(int(att_row["universe_refresh_transition"] or 0)) if att_row is not None else False
            prev_uni_ready = int(row["universe_refresh_ready"] if "universe_refresh_ready" in row.keys() else 1)

            if uni_trans and universe_refresh_ready and att_row is not None:
                att_init = json.loads(att_row["summary_json"] or "{}")
                pre_syms = list(att_init.get("pre_refresh_frozen_symbols") or [])
                if pre_syms:
                    eff_summary["universe_diff"] = {
                        "changed": set(pre_syms) != set(snap_syms),
                        "change_reason": "TARGET_DATE_UNIVERSE_REFRESH_COMPLETED",
                        "prev_count": len(pre_syms),
                        "next_count": len(snap_syms),
                        "common_count": len(set(pre_syms) & set(snap_syms)),
                        "removed_symbols": sorted(set(pre_syms) - set(snap_syms)),
                        "added_symbols": sorted(set(snap_syms) - set(pre_syms)),
                        "pool_swap_detected": False,
                        "pool_swap_blocks_completion": False,
                    }
            elif int(row["universe_known"] or 0) == 1 and prev_uni_ready == 1 and universe_known and not ver_sup and not uni_trans:
                prev_frozen_syms = json.loads(row["universe_snapshot_json"] or "[]")
                unexp_rem = sorted(set(prev_frozen_syms) - set(snap_syms))
                unexp_add = sorted(set(snap_syms) - set(prev_frozen_syms))
                if unexp_rem or unexp_add:
                    eff_complete = False
                    eff_status = "DEGRADED"
                    eff_end_reason = f"UNEXPECTED_UNIVERSE_SWAP:rem={len(unexp_rem)},add={len(unexp_add)}"
                    eff_summary["universe_diff"] = {
                        "pool_swap_detected": True,
                        "pool_swap_blocks_completion": True,
                        "common_count": len(set(prev_frozen_syms) & set(snap_syms)),
                        "unexpected_removals": unexp_rem,
                        "unexpected_additions": unexp_add,
                    }
                    # Preserve original frozen universe snapshot on scan_jobs (never let swap overwrite it!)
                    keep_job_uni_json = str(row["universe_snapshot_json"] or "[]")
                    keep_job_uni_hash = str(row["universe_snapshot_hash"] or "")
                    keep_job_uni_count = row["universe_count"]
                    keep_job_uni_known = 1
                    keep_job_uni_ready = 1

            market = str(row["market"])
            if symbol_results:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO scan_symbol_results (
                        attempt_id, job_id, market, symbol, status, bar_count,
                        last_bar_date, detail, rank_index, signal_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            attempt_id,
                            job_id,
                            market,
                            str(r["symbol"]),
                            str(r["status"]),
                            int(r.get("bar_count") or 0),
                            r.get("last_bar_date"),
                            str(r.get("detail") or ""),
                            r.get("rank_index"),
                            json.dumps(r["signal"], ensure_ascii=False, default=str) if r.get("signal") is not None else None,
                        )
                        for r in symbol_results
                    ],
                )

            summary_str = json.dumps(eff_summary, ensure_ascii=False, default=str)
            completed_at = now_iso if eff_status in {"COMPLETED", "DEGRADED"} else None
            conn.execute(
                """
                UPDATE scan_attempts
                SET status = ?, finished_at = ?, heartbeat_at = ?, end_reason = ?, summary_json = ?
                WHERE attempt_id = ?
                """,
                (eff_status, now_iso, now_iso, eff_end_reason, summary_str, attempt_id),
            )
            conn.execute(
                """
                UPDATE scan_jobs
                SET status = ?, universe_known = ?, universe_count = ?, universe_snapshot_hash = ?,
                    universe_snapshot_json = ?, universe_refresh_ready = ?, heartbeat_at = ?,
                    completed_at = COALESCE(?, completed_at), end_reason = ?,
                    is_complete_coverage = ?, latest_attempt_id = ?, summary_json = ?,
                    lease_token = NULL, lease_expires_at = NULL, updated_at = ?
                WHERE job_id = ?
                """,
                (
                    eff_status, keep_job_uni_known, keep_job_uni_count, keep_job_uni_hash, keep_job_uni_json,
                    keep_job_uni_ready, now_iso, completed_at, eff_end_reason, int(eff_complete), attempt_id,
                    summary_str, now_iso, job_id,
                ),
            )
            conn.commit()
            return self._get_scan_job_with_conn(conn, job_id)
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def interrupt_stale_scan_jobs(
        self,
        *,
        now_iso: str,
        reason: str = "LEASE_EXPIRED_ON_STARTUP",
        force_all_running: bool = False,
    ) -> list[dict[str, Any]]:
        """Mark expired (or all in-flight during release drain) RUNNING scan jobs as INTERRUPTED."""
        conn = self._connect_immediate()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if force_all_running:
                rows = conn.execute("SELECT * FROM scan_jobs WHERE status = 'RUNNING'").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM scan_jobs WHERE status = 'RUNNING' AND COALESCE(lease_expires_at, '') <= ?",
                    (now_iso,),
                ).fetchall()
            interrupted: list[dict[str, Any]] = []
            for r in rows:
                jid = str(r["job_id"])
                aid = r["latest_attempt_id"]
                if aid:
                    conn.execute(
                        """
                        UPDATE scan_attempts
                        SET status = 'INTERRUPTED', finished_at = ?, end_reason = ?
                        WHERE attempt_id = ? AND status = 'RUNNING'
                        """,
                        (now_iso, reason, aid),
                    )
                conn.execute(
                    """
                    UPDATE scan_jobs
                    SET status = 'INTERRUPTED', end_reason = ?, lease_token = NULL,
                        lease_expires_at = NULL, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (reason, now_iso, jid),
                )
                interrupted.append(
                    {
                        "job_id": jid,
                        "market": str(r["market"]),
                        "target_close_date": str(r["target_close_date"]),
                        "attempt_id": aid,
                        "reason": reason,
                    }
                )
            conn.commit()
            return interrupted
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _get_scan_job_with_conn(self, conn: sqlite3.Connection, job_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM scan_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if not row:
            raise KeyError(f"Scan job {job_id} not found")
        d = dict(row)
        d["universe_known"] = bool(int(d.get("universe_known") or 0))
        d["universe_refresh_ready"] = bool(int(d.get("universe_refresh_ready", 1)))
        d["recovery_only"] = bool(int(d.get("recovery_only") or 0))
        d["is_complete_coverage"] = bool(int(d.get("is_complete_coverage") or 0))
        d["summary"] = json.loads(d.pop("summary_json", "{}") or "{}")
        raw_uni = d.pop("universe_snapshot_json", None)
        d["universe_symbols"] = json.loads(raw_uni or "[]") if d["universe_known"] else []
        attempts = [
            {
                **dict(a),
                "recovery_only": bool(int(a["recovery_only"] or 0)),
                "summary": json.loads(a["summary_json"] or "{}"),
            }
            for a in conn.execute(
                "SELECT * FROM scan_attempts WHERE job_id = ? ORDER BY attempt_no DESC",
                (job_id,),
            ).fetchall()
        ]
        for a in attempts:
            a.pop("summary_json", None)
        d["attempts"] = attempts
        cur_ch = str(d.get("config_hash") or "")
        cur_rv = str(d.get("rule_version") or "")
        d["scheduled_attempts"] = sum(1 for a in attempts if not a.get("recovery_only"))
        d["session_reviews"] = sum(1 for a in attempts if a.get("trigger_type") == "SESSION_REVIEW")
        d["recovery_attempts"] = sum(
            1
            for a in attempts
            if a.get("recovery_only")
            and a.get("trigger_type") != "SESSION_REVIEW"
            and (not a.get("config_hash") or a.get("config_hash") == cur_ch)
            and (not a.get("rule_version") or a.get("rule_version") == cur_rv)
        )
        d["version_recovery_attempts"] = sum(1 for a in attempts if int(a.get("version_superseded") or 0) == 1)
        latest_aid = d.get("latest_attempt_id")
        counts: dict[str, int] = {}
        gaps: list[dict[str, Any]] = []
        if latest_aid:
            for cr in conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM scan_symbol_results WHERE attempt_id = ? GROUP BY status",
                (latest_aid,),
            ).fetchall():
                counts[str(cr["status"])] = int(cr["cnt"])
            for gr in conn.execute(
                """
                SELECT symbol, status, bar_count, last_bar_date, detail
                FROM scan_symbol_results
                WHERE attempt_id = ? AND status NOT IN ('NO_SIGNAL', 'SIGNAL_APPROVED', 'SIGNAL_BLOCKED', 'SIGNAL_EXPIRED', 'OPEN_POSITION')
                ORDER BY status, symbol
                LIMIT 200
                """,
                (latest_aid,),
            ).fetchall():
                gaps.append(dict(gr))
        d["status_counts"] = counts
        d["classified_total"] = sum(counts.values())
        d["gap_symbols"] = gaps
        return d

    def get_scan_job(self, job_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            return self._get_scan_job_with_conn(conn, job_id)

    def list_scan_jobs(
        self,
        *,
        market: str | None = None,
        status: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if market:
            clauses.append("market = ?")
            params.append(market)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT job_id FROM scan_jobs {where} ORDER BY target_close_date DESC, updated_at DESC LIMIT ?",
                (*params, max(1, min(int(limit), 200))),
            ).fetchall()
            return [self._get_scan_job_with_conn(conn, str(r["job_id"])) for r in rows]

    def list_scan_symbol_results(self, attempt_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM scan_symbol_results WHERE attempt_id = ? ORDER BY COALESCE(rank_index, 999999), symbol",
                (attempt_id,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["signal"] = json.loads(d.pop("signal_json")) if d.get("signal_json") else None
            out.append(d)
        return out

    def get_scan_coverage_summary(self, expected_by_market: dict[str, str] | None = None) -> dict[str, Any]:
        """Read-only per-market last successful close date, active/unfinished jobs, and coverage gaps."""
        expected_map = expected_by_market or {}
        markets = sorted(set([m.value for m, mc in self.config.markets.items() if mc.enabled] + list(expected_map.keys())))
        out: dict[str, Any] = {}
        with self._connect() as conn:
            for m_key in markets:
                last_ok = conn.execute(
                    """
                    SELECT job_id, target_close_date, completed_at, universe_count, is_complete_coverage
                    FROM scan_jobs
                    WHERE market = ? AND status = 'COMPLETED' AND is_complete_coverage = 1
                    ORDER BY target_close_date DESC LIMIT 1
                    """,
                    (m_key,),
                ).fetchone()
                latest = conn.execute(
                    "SELECT job_id FROM scan_jobs WHERE market = ? ORDER BY target_close_date DESC, updated_at DESC LIMIT 1",
                    (m_key,),
                ).fetchone()
                unfinished = [
                    dict(u)
                    for u in conn.execute(
                        """
                        SELECT job_id, target_close_date, status, attempt_count, end_reason, updated_at
                        FROM scan_jobs
                        WHERE market = ? AND status IN ('PENDING', 'RUNNING', 'INTERRUPTED', 'FAILED', 'DEGRADED', 'EXHAUSTED')
                        ORDER BY target_close_date DESC LIMIT 10
                        """,
                        (m_key,),
                    ).fetchall()
                ]
                latest_detail = self._get_scan_job_with_conn(conn, str(latest["job_id"])) if latest else None
                exp_close = expected_map.get(m_key)
                missing_expected = False
                if exp_close:
                    exp_row = conn.execute(
                        "SELECT status, is_complete_coverage FROM scan_jobs WHERE market = ? AND target_close_date = ?",
                        (m_key, exp_close),
                    ).fetchone()
                    missing_expected = (exp_row is None) or (
                        str(exp_row["status"]) != "COMPLETED" or int(exp_row["is_complete_coverage"] or 0) != 1
                    )
                out[m_key] = {
                    "market": m_key,
                    "expected_close_date": exp_close,
                    "last_successful_close_date": str(last_ok["target_close_date"]) if last_ok else None,
                    "last_successful_at": str(last_ok["completed_at"]) if last_ok else None,
                    "missing_or_incomplete_expected": missing_expected,
                    "latest_job": latest_detail,
                    "unfinished_jobs": unfinished,
                }
        return {
            "drain": self.get_scan_drain(),
            "auto_recovery": self.get_auto_recovery_config(),
            "markets": out,
        }

    # --- T03: Append-Only Ledger Adjustment Records (Never Overwrite Original Orders/Positions) ---

    def record_ledger_adjustment(
        self,
        *,
        position_id: str,
        market: str,
        symbol: str,
        adjustment_type: str,
        currency: str,
        delta_amount: float,
        reason: str,
        evidence_ref: str = "",
        status: str = "PENDING_VERIFICATION",
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        adj_id = f"adj_{uuid.uuid4().hex[:14]}"
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ledger_adjustments (
                    adjustment_id, created_at, position_id, market, symbol,
                    adjustment_type, currency, delta_amount, reason, evidence_ref, status, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    adj_id, now, position_id, market, symbol, adjustment_type,
                    currency, float(delta_amount), reason, evidence_ref, status,
                    json.dumps(detail or {}, ensure_ascii=False, default=str),
                ),
            )
            row = conn.execute("SELECT * FROM ledger_adjustments WHERE adjustment_id = ?", (adj_id,)).fetchone()
        d = dict(row)
        d["detail"] = json.loads(d.pop("detail_json", "{}"))
        return d

    def list_ledger_adjustments(self, position_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if position_id:
                rows = conn.execute(
                    "SELECT * FROM ledger_adjustments WHERE position_id = ? ORDER BY created_at DESC",
                    (position_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM ledger_adjustments ORDER BY created_at DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d.pop("detail_json", "{}"))
            out.append(d)
        return out
