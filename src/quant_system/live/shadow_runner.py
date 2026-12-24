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
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
from typing import Any
import uuid

import pandas as pd

from quant_system.core.models import Market
from quant_system.live.market_clock import expected_sessions, session_close_utc


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_batch_id(environment: str = "paper", rule_version: str = "", config_hash: str = "") -> str:
    if not rule_version and not config_hash:
        return "default"
    return f"{environment}:{rule_version}:{config_hash}"


def make_formal_batch_id(
    environment: str,
    rule_version: str,
    config_hash: str,
    g1_approved_at_utc: str,
    evidence_sha256: str,
    seq: int = 1,
) -> str:
    """Create a deterministic, independent formal observation batch ID anchored to G1 approval."""
    ts = pd.Timestamp(g1_approved_at_utc)
    ts_utc = ts.tz_convert("UTC") if ts.tzinfo else ts.tz_localize("UTC")
    stamp = ts_utc.strftime("%Y%m%dT%H%M%SZ")
    short_sha = str(evidence_sha256).strip()[:8] or "nohash"
    base = f"formal:{environment}:{rule_version}:{config_hash}:{stamp}_{short_sha}"
    return base if seq <= 1 else f"{base}_r{seq}"


def window_expected_close_utc(market: Market, target_close_date: str) -> pd.Timestamp | None:
    """Resolve the authoritative exchange close UTC timestamp for `(market, target_close_date)`."""
    try:
        return session_close_utc(market, target_close_date)
    except Exception:
        try:
            exp = expected_sessions(market, target_close_date, target_close_date)
            if exp["sessions"] and exp["sessions"][0].get("expected_close_utc"):
                return pd.Timestamp(exp["sessions"][0]["expected_close_utc"]).tz_convert("UTC")
        except Exception:
            pass
    return None


def window_belongs_to_formal_batch(
    market: Market,
    target_close_date: str,
    g1_approved_at_utc: str,
) -> bool:
    """A window belongs to a G1-anchored formal batch iff its actual due close is at/after G1 approval."""
    if not g1_approved_at_utc:
        return False
    close_utc = window_expected_close_utc(market, target_close_date)
    if close_utc is None:
        return False
    anchor = pd.Timestamp(g1_approved_at_utc)
    anchor_utc = anchor.tz_convert("UTC") if anchor.tzinfo else anchor.tz_localize("UTC")
    return bool(close_utc >= anchor_utc)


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


def _reverify_drill_against_ledger_and_batch(
    drill: dict[str, Any],
    *,
    batch_meta: dict[str, Any] | None,
    ledger_db_path: str | Path | None,
    rule_version: str = "",
    config_hash: str = "",
) -> tuple[bool, str, str]:
    """F18 + F20 + F21: Re-verify a drill against formal batch anchor, real scan_jobs/scan_attempts,
    oms_orders AND strategy_intents.

    Returns `(verified, reason, matched_attempt_id)`.
    """
    ok_basic, reason_basic = _verify_drill_evidence(
        passed=bool(int(drill.get("passed") or 0)),
        fault_started_at=drill.get("fault_started_at"),
        detected_at=drill.get("detected_at"),
        recovered_at=drill.get("recovered_at"),
        backfill_job_id=drill.get("backfill_job_id"),
        orders_emitted=drill.get("orders_emitted"),
    )
    if not ok_basic:
        return False, reason_basic, ""

    t0 = pd.Timestamp(str(drill["fault_started_at"]))
    t0_utc = t0.tz_convert("UTC") if t0.tzinfo else t0.tz_localize("UTC")
    t2 = pd.Timestamp(str(drill["recovered_at"]))
    t2_utc = t2.tz_convert("UTC") if t2.tzinfo else t2.tz_localize("UTC")
    job_id = str(drill["backfill_job_id"]).strip()
    req_attempt_id = str(drill.get("backfill_attempt_id") or "").strip()

    bmeta = batch_meta or {}
    g1_anchor_str = str(bmeta.get("g1_approved_at_utc") or "")
    g1_anchor_utc: pd.Timestamp | None = None
    if g1_anchor_str:
        try:
            _a = pd.Timestamp(g1_anchor_str)
            g1_anchor_utc = _a.tz_convert("UTC") if _a.tzinfo else _a.tz_localize("UTC")
            if t0_utc < g1_anchor_utc:
                return False, f"演练时间早于 G1 正式批次准入时间 ({t0_utc.strftime('%Y-%m-%dT%H:%M:%SZ')} < {g1_anchor_str})", ""
        except Exception:
            return False, "正式批次 G1 准入时间无法解析，无法核验演练", ""

    if ledger_db_path is None:
        return False, "缺少主账本 ledger.db 路径，无法核对演练恢复任务、委托与交易意图", ""
    lp = Path(ledger_db_path)
    if not lp.exists() or not lp.is_file():
        return False, f"主账本 {lp.name} 不存在，无法核对演练恢复任务、委托与交易意图", ""

    try:
        conn = sqlite3.connect(f"file:{lp.resolve()}?mode=ro", uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        return False, f"主账本无法只读打开 ({type(exc).__name__})", ""

    matched_attempt_id = ""
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "scan_jobs" not in tables or "scan_attempts" not in tables:
            return False, "主账本缺少 scan_jobs 或 scan_attempts 表，无法核对演练恢复任务", ""
        if "oms_orders" not in tables:
            return False, "主账本缺少 oms_orders 表，无法核对演练期间委托数", ""
        if "strategy_intents" not in tables:
            return False, "主账本缺少 strategy_intents 表，无法核对演练期间交易意图", ""

        jrow = conn.execute("SELECT * FROM scan_jobs WHERE job_id = ?", (job_id,)).fetchone()
        if jrow is None:
            return False, f"演练关联任务 {job_id} 在主账本 scan_jobs 中不存在（禁止虚构任务号）", ""
        if str(jrow["status"]) != "COMPLETED" or int(jrow["is_complete_coverage"] or 0) != 1:
            return False, f"演练关联任务 {job_id} 未完整成功 (status={jrow['status']}, complete={jrow['is_complete_coverage']})", ""
        eff_rv = rule_version or str(bmeta.get("rule_version") or "")
        eff_ch = config_hash or str(bmeta.get("config_hash") or "")
        if eff_rv and str(jrow["rule_version"] or "") != eff_rv:
            return False, f"演练关联任务规则版本不匹配 ({jrow['rule_version']} != {eff_rv})", ""
        if eff_ch and str(jrow["config_hash"] or "") != eff_ch:
            return False, f"演练关联任务配置摘要不匹配 ({jrow['config_hash']} != {eff_ch})", ""

        # F20: Match the exact completed recovery attempt coherent with [t0, t2] and >= g1_anchor
        arows = conn.execute(
            "SELECT * FROM scan_attempts WHERE job_id = ? ORDER BY attempt_no DESC",
            (job_id,),
        ).fetchall()
        for ar in arows:
            att_id = str(ar["attempt_id"] or "")
            if req_attempt_id and att_id != req_attempt_id:
                continue
            if str(ar["status"]) != "COMPLETED":
                continue
            is_rec = int(ar["recovery_only"] or 0) == 1 or str(ar["trigger_type"] or "").upper() == "RECOVERY"
            if not is_rec:
                continue
            fin_s = str(ar["finished_at"] or "")
            st_s = str(ar["started_at"] or "")
            if not fin_s:
                continue
            try:
                fin_dt = pd.Timestamp(fin_s)
                fin_utc = fin_dt.tz_convert("UTC") if fin_dt.tzinfo else fin_dt.tz_localize("UTC")
                st_dt = pd.Timestamp(st_s) if st_s else fin_utc
                st_utc = st_dt.tz_convert("UTC") if st_dt.tzinfo else st_dt.tz_localize("UTC")
            except Exception:
                continue
            if g1_anchor_utc is not None and st_utc < g1_anchor_utc:
                continue
            # Attempt must fall within this drill's fault window [t0 - 60s, t2 + 60s]
            if not (t0_utc - pd.Timedelta(seconds=60) <= st_utc <= t2_utc + pd.Timedelta(seconds=60)):
                continue
            if not (t0_utc - pd.Timedelta(seconds=60) <= fin_utc <= t2_utc + pd.Timedelta(seconds=60)):
                continue
            try:
                summ = json.loads(str(ar["summary_json"] or "{}"))
                if int(summ.get("signals_approved") or 0) != 0:
                    return False, f"演练恢复任务 {job_id}({att_id}) 存在非零获批信号 ({summ.get('signals_approved')})", ""
            except Exception:
                pass
            matched_attempt_id = att_id
            break
        if not matched_attempt_id:
            return False, f"演练任务 {job_id} 缺少与故障时间线匹配且 recovery_only=1 的已完成恢复尝试", ""

        # F21: Check BOTH oms_orders AND actual strategy_intents on inclusive window [t0, t2]
        t0_iso = t0_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        t2_iso = t2_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        oms_cnt = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM oms_orders
                WHERE (created_at >= ? AND created_at <= ?)
                   OR (updated_at >= ? AND updated_at <= ?)
                """,
                (t0_iso, t2_iso, t0_iso, t2_iso),
            ).fetchone()[0]
        )
        if oms_cnt > 0:
            return False, f"演练窗口 [{t0_iso}, {t2_iso}] 内主账本 oms_orders 存在 {oms_cnt} 笔委托", ""

        si_cnt = int(
            conn.execute(
                """
                SELECT COUNT(*) FROM strategy_intents
                WHERE (created_at >= ? AND created_at <= ?)
                   OR (updated_at >= ? AND updated_at <= ?)
                """,
                (t0_iso, t2_iso, t0_iso, t2_iso),
            ).fetchone()[0]
        )
        if si_cnt > 0:
            return False, f"演练窗口 [{t0_iso}, {t2_iso}] 内主账本 strategy_intents 存在 {si_cnt} 条交易意图（禁止演练期产生待发送意图）", ""
    except sqlite3.Error as exc:
        return False, f"复核演练主账本查询失败 ({type(exc).__name__})", ""
    finally:
        conn.close()

    return True, "OK", matched_attempt_id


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
                    batch_kind TEXT NOT NULL DEFAULT 'DIAGNOSTIC',
                    g1_approved_at_utc TEXT NOT NULL DEFAULT '',
                    g1_evidence_sha256 TEXT NOT NULL DEFAULT '',
                    g1_evidence_verified_at_utc TEXT NOT NULL DEFAULT '',
                    g1_evidence_expires_at_utc TEXT NOT NULL DEFAULT '',
                    deployment_commit TEXT NOT NULL DEFAULT '',
                    timezone TEXT NOT NULL DEFAULT 'UTC',
                    is_active INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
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
                    backfill_attempt_id TEXT NOT NULL DEFAULT '',
                    orders_emitted INTEGER,
                    evidence_verified INTEGER NOT NULL DEFAULT 0,
                    verification_reason TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT ''
                );
                """
            )
            # Additive column migration for pre-T19 & pre-P0-1 DBs (preserves all legacy rows!)
            self._ensure_columns(
                conn,
                "shadow_batches",
                {
                    "batch_kind": "TEXT NOT NULL DEFAULT 'DIAGNOSTIC'",
                    "g1_approved_at_utc": "TEXT NOT NULL DEFAULT ''",
                    "g1_evidence_sha256": "TEXT NOT NULL DEFAULT ''",
                    "g1_evidence_verified_at_utc": "TEXT NOT NULL DEFAULT ''",
                    "g1_evidence_expires_at_utc": "TEXT NOT NULL DEFAULT ''",
                    "deployment_commit": "TEXT NOT NULL DEFAULT ''",
                    "timezone": "TEXT NOT NULL DEFAULT 'UTC'",
                    "is_active": "INTEGER NOT NULL DEFAULT 0",
                    "notes": "TEXT NOT NULL DEFAULT ''",
                },
            )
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
                    "backfill_attempt_id": "TEXT NOT NULL DEFAULT ''",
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

    def start_formal_batch(
        self,
        *,
        environment: str,
        rule_version: str,
        config_hash: str,
        enabled_markets: list[str],
        g1_approved_at_utc: str,
        g1_evidence_sha256: str,
        g1_evidence_verified_at_utc: str,
        evidence_ttl_days: int = 30,
        deployment_commit: str = "",
        timezone_name: str = "UTC",
        batch_id: str | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        """P0-1 / T38 / T44: Anchor an independent FORMAL_SHADOW batch to G1 approval time & evidence digest.

        Supports re-initiating a fresh formal batch under the SAME `(environment, rule_version, config_hash)`
        while preserving all historical diagnostic & superseded batches intact.
        """
        if not enabled_markets:
            raise ValueError("启用市场列表不能为空，无法建立正式观察批次")
        sha_clean = str(g1_evidence_sha256 or "").strip()
        if len(sha_clean) < 16:
            raise ValueError("缺少合法的 G1 证据 SHA-256 摘要")
        app_ts = pd.Timestamp(g1_approved_at_utc)
        app_utc = app_ts.tz_convert("UTC") if app_ts.tzinfo else app_ts.tz_localize("UTC")
        ver_ts = pd.Timestamp(g1_evidence_verified_at_utc)
        ver_utc = ver_ts.tz_convert("UTC") if ver_ts.tzinfo else ver_ts.tz_localize("UTC")
        exp_utc = ver_utc + pd.Timedelta(days=int(evidence_ttl_days))
        if app_utc > exp_utc:
            raise ValueError(
                f"G1 证据已过期 (verified={ver_utc.strftime('%Y-%m-%dT%H:%M:%SZ')}, "
                f"expires={exp_utc.strftime('%Y-%m-%dT%H:%M:%SZ')})，禁止自动续期或立项"
            )
        app_iso = app_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        ver_iso = ver_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        exp_iso = exp_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        start_date = app_utc.strftime("%Y-%m-%d")
        en_sorted = sorted(set(str(m) for m in enabled_markets))
        en_json = json.dumps(en_sorted, ensure_ascii=False)
        now = _utc_now()

        with self._connect() as conn:
            if batch_id:
                eff_batch = str(batch_id).strip()
                if conn.execute("SELECT 1 FROM shadow_batches WHERE batch_id = ?", (eff_batch,)).fetchone() is not None:
                    raise ValueError(f"正式批次 {eff_batch} 已存在，请使用新批次编号避免覆盖历史批次")
            else:
                seq = 1
                while True:
                    cand = make_formal_batch_id(environment, rule_version, config_hash, app_iso, sha_clean, seq=seq)
                    if conn.execute("SELECT 1 FROM shadow_batches WHERE batch_id = ?", (cand,)).fetchone() is None:
                        eff_batch = cand
                        break
                    seq += 1

            # Deactivate any prior active formal batch for the same (env, rule_version, config_hash) without deleting it
            conn.execute(
                """
                UPDATE shadow_batches
                SET is_active = 0, updated_at = ?
                WHERE environment = ? AND rule_version = ? AND config_hash = ?
                  AND batch_kind = 'FORMAL_SHADOW' AND is_active = 1
                """,
                (now, environment, rule_version, config_hash),
            )
            conn.execute(
                """
                INSERT INTO shadow_batches (
                    batch_id, environment, rule_version, config_hash,
                    start_date, enabled_markets_json, batch_kind,
                    g1_approved_at_utc, g1_evidence_sha256, g1_evidence_verified_at_utc,
                    g1_evidence_expires_at_utc, deployment_commit, timezone,
                    is_active, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'FORMAL_SHADOW', ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    eff_batch, environment, rule_version, config_hash,
                    start_date, en_json,
                    app_iso, sha_clean, ver_iso, exp_iso,
                    str(deployment_commit or ""), str(timezone_name or "UTC"),
                    str(notes or ""), now, now,
                ),
            )

        return {
            "batch_id": eff_batch,
            "batch_kind": "FORMAL_SHADOW",
            "environment": environment,
            "rule_version": rule_version,
            "config_hash": config_hash,
            "start_date": start_date,
            "g1_approved_at_utc": app_iso,
            "g1_evidence_sha256": sha_clean,
            "g1_evidence_verified_at_utc": ver_iso,
            "g1_evidence_expires_at_utc": exp_iso,
            "deployment_commit": str(deployment_commit or ""),
            "timezone": str(timezone_name or "UTC"),
            "enabled_markets": en_sorted,
            "is_active": True,
            "notes": str(notes or ""),
        }

    def renew_formal_batch_evidence(
        self,
        *,
        batch_id: str,
        new_evidence_sha256: str,
        new_evidence_verified_at_utc: str,
        as_of_utc: str | None = None,
        evidence_ttl_days: int = 30,
        notes: str = "",
    ) -> dict[str, Any]:
        """Explicit human-invoked renewal BEFORE expiry using a newly verified decision_parity.json.

        Strictly forbids auto-renewal after expiry or reusing the same expired evidence digest.
        """
        now_ts = pd.Timestamp(as_of_utc) if as_of_utc else pd.Timestamp.now(tz="UTC")
        now_utc = now_ts.tz_convert("UTC") if now_ts.tzinfo else now_ts.tz_localize("UTC")
        new_ver = pd.Timestamp(new_evidence_verified_at_utc)
        new_ver_utc = new_ver.tz_convert("UTC") if new_ver.tzinfo else new_ver.tz_localize("UTC")
        new_exp_utc = new_ver_utc + pd.Timedelta(days=int(evidence_ttl_days))
        sha_clean = str(new_evidence_sha256 or "").strip()
        if len(sha_clean) < 16:
            raise ValueError("新证据 SHA-256 摘要非法")
        if now_utc > new_exp_utc:
            raise ValueError("新证据本身已过期，拒绝续期")

        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM shadow_batches WHERE batch_id = ? AND batch_kind = 'FORMAL_SHADOW'",
                (batch_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"未找到正式观察批次: {batch_id}")
            old_exp_str = str(row["g1_evidence_expires_at_utc"] or "")
            if old_exp_str:
                old_exp_ts = pd.Timestamp(old_exp_str)
                old_exp_utc = old_exp_ts.tz_convert("UTC") if old_exp_ts.tzinfo else old_exp_ts.tz_localize("UTC")
                if now_utc > old_exp_utc:
                    raise ValueError(
                        f"原批次证据已于 {old_exp_str} 过期，禁止自动或原地续期；请重新复核并立项新批次"
                    )
            old_ver_str = str(row["g1_evidence_verified_at_utc"] or "")
            if old_ver_str:
                old_ver_ts = pd.Timestamp(old_ver_str)
                old_ver_utc = old_ver_ts.tz_convert("UTC") if old_ver_ts.tzinfo else old_ver_ts.tz_localize("UTC")
                if new_ver_utc <= old_ver_utc:
                    raise ValueError("续期必须使用更新窗口的复核证据 (new verified_at_utc 必须晚于原证据)")

            new_ver_iso = new_ver_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            new_exp_iso = new_exp_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            merged_notes = f"{row['notes']}; renewed:{now_utc.strftime('%Y-%m-%dT%H:%M:%SZ')} {notes}".strip("; ")
            conn.execute(
                """
                UPDATE shadow_batches
                SET g1_evidence_sha256 = ?, g1_evidence_verified_at_utc = ?,
                    g1_evidence_expires_at_utc = ?, notes = ?, updated_at = ?
                WHERE batch_id = ?
                """,
                (sha_clean, new_ver_iso, new_exp_iso, merged_notes, _utc_now(), batch_id),
            )
        return {
            "batch_id": batch_id,
            "g1_evidence_sha256": sha_clean,
            "g1_evidence_verified_at_utc": new_ver_iso,
            "g1_evidence_expires_at_utc": new_exp_iso,
            "renewed_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    @classmethod
    def get_active_formal_batch_readonly(
        cls,
        db_path: str | Path,
        *,
        environment: str,
        rule_version: str,
        config_hash: str,
    ) -> dict[str, Any] | None:
        """Strictly read-only lookup of the active G1-anchored FORMAL_SHADOW batch (if any)."""
        p = Path(db_path)
        if not p.exists() or not p.is_file():
            return None
        try:
            conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3.0)
            conn.row_factory = sqlite3.Row
        except sqlite3.Error:
            return None
        try:
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "shadow_batches" not in tables:
                return None
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(shadow_batches)").fetchall()}
            if "batch_kind" not in cols or "is_active" not in cols:
                return None
            row = conn.execute(
                """
                SELECT * FROM shadow_batches
                WHERE environment = ? AND rule_version = ? AND config_hash = ?
                  AND batch_kind = 'FORMAL_SHADOW' AND is_active = 1
                ORDER BY created_at DESC LIMIT 1
                """,
                (environment, rule_version, config_hash),
            ).fetchone()
            return dict(row) if row is not None else None
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    @classmethod
    def resolve_target_batch_for_window_readonly(
        cls,
        db_path: str | Path,
        *,
        environment: str,
        rule_version: str,
        config_hash: str,
        market: Market,
        target_close_date: str,
    ) -> str:
        """Route a window to the active FORMAL_SHADOW batch iff its due close is >= G1 approval time."""
        formal = cls.get_active_formal_batch_readonly(
            db_path,
            environment=environment,
            rule_version=rule_version,
            config_hash=config_hash,
        )
        if formal is not None and formal.get("g1_approved_at_utc"):
            if window_belongs_to_formal_batch(market, target_close_date, str(formal["g1_approved_at_utc"])):
                return str(formal["batch_id"])
        return make_batch_id(environment, rule_version, config_hash)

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
            # Ensure diagnostic batch start_date is persisted monotonically; NEVER backdate a FORMAL_SHADOW batch!
            prev_b = conn.execute(
                "SELECT start_date, batch_kind FROM shadow_batches WHERE batch_id = ?",
                (eff_batch,),
            ).fetchone()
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
            elif str(prev_b["batch_kind"] or "DIAGNOSTIC") != "FORMAL_SHADOW" and str(target_close_date) < str(prev_b["start_date"]):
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
        backfill_attempt_id: str | None = None,
        orders_emitted: int | None = None,
        ledger_db_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Record a drill; F18/F20/F21 verifies timeline, formal batch anchor, attempt_id, oms_orders & strategy_intents."""
        did = f"drl_{uuid.uuid4().hex[:10]}"
        now = _utc_now()
        with self._connect() as conn:
            b_row = conn.execute("SELECT * FROM shadow_batches WHERE batch_id = ?", (batch_id,)).fetchone()
            b_meta = dict(b_row) if b_row is not None else None
        eff_ledger = ledger_db_path if ledger_db_path is not None else (self.db_path.parent / "ledger.db")
        ev_ok, ev_reason, matched_att = _reverify_drill_against_ledger_and_batch(
            {
                "passed": int(passed),
                "fault_started_at": fault_started_at,
                "detected_at": detected_at,
                "recovered_at": recovered_at,
                "backfill_job_id": backfill_job_id,
                "backfill_attempt_id": backfill_attempt_id or "",
                "orders_emitted": orders_emitted,
            },
            batch_meta=b_meta,
            ledger_db_path=eff_ledger,
            rule_version=str((b_meta or {}).get("rule_version") or ""),
            config_hash=str((b_meta or {}).get("config_hash") or ""),
        )
        eff_att = str(backfill_attempt_id or matched_att or "")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO shadow_drills (
                    drill_id, batch_id, drill_type, executed_at, passed,
                    fault_started_at, detected_at, recovered_at, backfill_job_id, backfill_attempt_id,
                    orders_emitted, evidence_verified, verification_reason, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    did, batch_id, drill_type.upper(), now, int(passed),
                    fault_started_at, detected_at, recovered_at, backfill_job_id, eff_att,
                    orders_emitted, int(ev_ok), ev_reason, notes,
                ),
            )
        return {
            "drill_id": did,
            "batch_id": batch_id,
            "drill_type": drill_type.upper(),
            "executed_at": now,
            "passed": passed,
            "backfill_attempt_id": eff_att,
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
                if job_rv or job_ch:
                    job_batch = self.resolve_target_batch_for_window_readonly(
                        self.db_path,
                        environment=environment,
                        rule_version=job_rv,
                        config_hash=job_ch,
                        market=Market(market),
                        target_close_date=target_close,
                    )
                else:
                    job_batch = "LEGACY_UNATTRIBUTED"
                if active_rule_version and active_config_hash and (job_rv != active_rule_version or job_ch != active_config_hash):
                    skipped_other += 1
                event_ts = str(j.get("completed_at") or j.get("updated_at") or _utc_now())
                started_ts = str(j.get("started_at") or "")
                observed_date = target_close
                trigger = str(j.get("trigger_type", "SCHEDULED")).upper()
                is_recovery = trigger == "RECOVERY" or bool(j.get("recovery_only"))
                completed = status == "COMPLETED" and bool(j.get("is_complete_coverage"))

                # Judge timeliness & exact delay seconds against scheduled calendar close + grace window
                past_deadline = is_recovery
                expected_close_iso = ""
                delay_seconds: float | None = None
                try:
                    exp = expected_sessions(Market(market), target_close, target_close, pd.Timestamp(event_ts), grace_minutes=grace_minutes)
                    if exp["sessions"]:
                        exp_c = exp["sessions"][0].get("expected_close_utc")
                        dl = exp["sessions"][0].get("deadline_utc")
                        if exp_c:
                            expected_close_iso = str(exp_c)
                            ev_dt = pd.Timestamp(event_ts)
                            ev_utc = ev_dt.tz_convert("UTC") if ev_dt.tzinfo else ev_dt.tz_localize("UTC")
                            delay_seconds = round((ev_utc - pd.Timestamp(exp_c)).total_seconds(), 1)
                        if completed and not is_recovery and dl and pd.Timestamp(event_ts) > pd.Timestamp(dl):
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
                        "attempt_id": j.get("latest_attempt_id"),
                        "trigger_type": trigger,
                        "recovery_only": bool(is_recovery),
                        "status": status,
                        "started_at": started_ts,
                        "completed_at": event_ts,
                        "expected_close_utc": expected_close_iso,
                        "delay_seconds": delay_seconds,
                        "universe_count": j.get("universe_count"),
                        "universe_known": bool(j.get("universe_known")),
                        "universe_snapshot_hash": j.get("universe_snapshot_hash"),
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
        ledger_db_path: str | Path | None = None,
        expected_g1_evidence_sha256: str | None = None,
        controlled_g1_evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Strictly read-only shadow report inspection (NEVER creates or migrates missing DB)."""
        p = Path(db_path)
        now_iso = as_of_utc or _utc_now()
        explicit_batch_id = batch_id
        eff_batch = batch_id or make_batch_id(environment, rule_version, config_hash)
        en = list(enabled_markets) if enabled_markets is not None else ["A_SHARE", "BTC", "US_STOCK"]
        dis = list(disabled_markets) if disabled_markets is not None else []
        eff_ledger = ledger_db_path if ledger_db_path is not None else (p.parent / "ledger.db")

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
                controlled_g1_evidence=controlled_g1_evidence,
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
            batch_meta: dict[str, Any] | None = None
            if "shadow_batches" in tables:
                b_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(shadow_batches)").fetchall()}
                if explicit_batch_id is None and (rule_version or config_hash) and "batch_kind" in b_cols and "is_active" in b_cols:
                    f_row = conn.execute(
                        """
                        SELECT * FROM shadow_batches
                        WHERE environment = ? AND rule_version = ? AND config_hash = ?
                          AND batch_kind = 'FORMAL_SHADOW' AND is_active = 1
                        ORDER BY created_at DESC LIMIT 1
                        """,
                        (environment, rule_version, config_hash),
                    ).fetchone()
                    if f_row is not None:
                        batch_meta = dict(f_row)
                        eff_batch = str(batch_meta["batch_id"])
                if batch_meta is None:
                    b_row = conn.execute("SELECT * FROM shadow_batches WHERE batch_id = ?", (eff_batch,)).fetchone()
                    if b_row is not None:
                        batch_meta = dict(b_row)
                if batch_meta is not None and batch_meta.get("start_date"):
                    persisted_start_date = str(batch_meta["start_date"])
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

        # Separate active-batch rows from pre-G1 diagnostic & other-version legacy rows (NEVER mix!)
        diag_batch_id = make_batch_id(environment, rule_version, config_hash)
        if eff_batch == "default" and not rule_version and not config_hash:
            active_rows = all_rows
            legacy_rows: list[dict[str, Any]] = []
            pre_g1_rows: list[dict[str, Any]] = []
            active_drills = all_drills
            active_intents = all_intents
        else:
            active_rows = [r for r in all_rows if str(r.get("batch_id") or "LEGACY_UNATTRIBUTED") == eff_batch]
            other_rows = [r for r in all_rows if str(r.get("batch_id") or "LEGACY_UNATTRIBUTED") != eff_batch]
            if batch_meta and str(batch_meta.get("batch_kind") or "DIAGNOSTIC") == "FORMAL_SHADOW":
                pre_g1_rows = [
                    r for r in other_rows
                    if str(r.get("batch_id") or "") == diag_batch_id
                    or (
                        str(r.get("environment") or "") == environment
                        and str(r.get("rule_version") or "") == rule_version
                        and str(r.get("config_hash") or "") == config_hash
                    )
                ]
                legacy_rows = [r for r in other_rows if r not in pre_g1_rows]
            else:
                pre_g1_rows = []
                legacy_rows = other_rows
            active_drills = [d for d in all_drills if str(d.get("batch_id") or "") == eff_batch]
            active_intents = [i for i in all_intents if str(i.get("batch_id") or "LEGACY_UNATTRIBUTED") == eff_batch]

        # F18 + F20 + F21: ALWAYS re-verify stored drills dynamically against real ledger.db & batch anchor!
        reverified_drills: list[dict[str, Any]] = []
        for d in active_drills:
            d_copy = dict(d)
            rt_ok, rt_reason, matched_att = _reverify_drill_against_ledger_and_batch(
                d_copy,
                batch_meta=batch_meta,
                ledger_db_path=eff_ledger,
                rule_version=rule_version,
                config_hash=config_hash,
            )
            d_copy["runtime_verified"] = rt_ok
            d_copy["runtime_verification_reason"] = rt_reason
            d_copy["matched_attempt_id"] = matched_att
            reverified_drills.append(d_copy)

        return _assemble_report(
            rows=active_rows,
            legacy_rows=legacy_rows,
            pre_g1_rows=pre_g1_rows,
            drills=reverified_drills,
            intents_rows=active_intents,
            db_exists=True,
            db_corrupt=False,
            enabled_markets=en,
            disabled_markets=dis,
            batch_id=eff_batch,
            batch_meta=batch_meta,
            environment=environment,
            rule_version=rule_version,
            config_hash=config_hash,
            observation_start_date=observation_start_date,
            persisted_start_date=persisted_start_date,
            expected_g1_evidence_sha256=expected_g1_evidence_sha256,
            controlled_g1_evidence=controlled_g1_evidence,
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
        ledger_db_path: str | Path | None = None,
        expected_g1_evidence_sha256: str | None = None,
        controlled_g1_evidence: dict[str, Any] | None = None,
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
            ledger_db_path=ledger_db_path,
            expected_g1_evidence_sha256=expected_g1_evidence_sha256,
            controlled_g1_evidence=controlled_g1_evidence,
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
        recovery_only: bool = False,
        market_equity_ccy: float | None = None,
        safe_mode_active: bool = False,
        kill_switch_active: bool = False,
        market_halt_active: bool = False,
        expected_symbol_count: int | None = None,
        attempt_id: str = "",
        job_id: str = "",
        input_sha256: str = "",
        observed_source: str = "LIVE_SCANNER_COMMITTED",
        batch_id: str | None = None,
        environment: str | None = None,
        rule_version: str | None = None,
        config_hash: str | None = None,
        output_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """T35: Independently replay `decide_bar_portfolio` on frozen window inputs, diff against observed
        decisions (refusing empty sets or incomplete denominators), write back `decision_diff_verified`
        & `replay_diffs_count` into `shadow_ledger.db`, and optionally export `decision_diff.csv` + `decision_parity.json`."""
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
            recovery_only=recovery_only,
            market_equity_ccy=market_equity_ccy,
            safe_mode_active=safe_mode_active,
            account_kill_switch_active=kill_switch_active,
            market_halt_active=market_halt_active,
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

        exp_denom = int(expected_symbol_count) if expected_symbol_count is not None else len(expected_decisions)
        denom_ok = (
            exp_denom > 0
            and len(expected_decisions) == exp_denom
            and len(observed_decisions) == exp_denom
            and compared_rows == exp_denom
        )

        # Refuse empty sets, incomplete denominators, or any mismatch as verified!
        verified = denom_ok and diffs_cnt == 0 and missing_rows == 0 and mismatched_rows == 0
        if verified:
            status_label = "VERIFIED_ZERO_DIFF"
        elif compared_rows == 0 or not observed_decisions:
            status_label = "EMPTY_COMPARISON_SET"
        elif not denom_ok and diffs_cnt == 0:
            status_label = "DENOMINATOR_MISMATCH"
        else:
            status_label = "MISMATCH"

        # Write back into shadow_windows & shadow_intents for this exact (batch_id, market, target_close_date)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE shadow_windows
                SET decision_diff_verified = ?, replay_diffs_count = ?
                WHERE batch_id = ? AND market = ? AND target_close_date = ?
                """,
                (1 if verified else 0, max(diffs_cnt, 0 if denom_ok else 1), eff_batch, market.value, target_close_date),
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
            "job_id": job_id,
            "attempt_id": attempt_id,
            "input_sha256": input_sha256,
            "observed_source": observed_source,
            "recovery_only": bool(recovery_only),
            "expected_rows": exp_denom,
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

    def verify_pending_snapshots(
        self,
        *,
        snapshot_root: str | Path,
        batch_id: str,
        enabled_markets: list[str],
        ledger_db_path: str | Path | None = None,
        output_root: str | Path | None = None,
        fallback_batch_id: str | None = None,
    ) -> dict[str, Any]:
        """P0-3: Auto-verify all unverified completed windows in the active batch against frozen snapshots,
        tracking missing snapshots and failed verifications explicitly."""
        safe_batch = batch_id.replace(":", "_")
        sroot = Path(snapshot_root) / safe_batch
        fb_root = (Path(snapshot_root) / fallback_batch_id.replace(":", "_")) if fallback_batch_id and fallback_batch_id != batch_id else None
        with self._connect() as conn:
            win_rows = conn.execute(
                """
                SELECT market, target_close_date, decision_diff_verified, replay_diffs_count, detail_json
                FROM shadow_windows
                WHERE batch_id = ? AND (on_time = 1 OR delayed_recovered = 1)
                ORDER BY market, target_close_date
                """,
                (batch_id,),
            ).fetchall()

        missing_snapshots: list[dict[str, str]] = []
        failed_verifications: list[dict[str, Any]] = []
        verified_windows: list[dict[str, Any]] = []
        latest_by_market: dict[str, dict[str, Any]] = {}
        eff_data_dir = Path(ledger_db_path).parent if ledger_db_path is not None else Path(snapshot_root).parent

        for row in win_rows:
            m_str = str(row["market"])
            if m_str not in enabled_markets:
                continue
            d_str = str(row["target_close_date"])
            win_dir = sroot / m_str / d_str
            # P0-2 (F23): Prefer the EXACT attempt_id recorded on the committed window before mtime fallback!
            rec_attempt_id = ""
            try:
                rec_detail = json.loads(str(row["detail_json"] or "{}"))
                rec_attempt_id = str(rec_detail.get("attempt_id") or "").strip()
            except Exception:
                rec_attempt_id = ""
            snap_dir: Path | None = None
            base_dirs = [win_dir] + ([fb_root / m_str / d_str] if fb_root is not None else [])
            if rec_attempt_id:
                for base_wdir in base_dirs:
                    exact_dir = base_wdir / rec_attempt_id
                    if exact_dir.is_dir() and (exact_dir / "snapshot_meta.json").exists():
                        snap_dir = exact_dir
                        break
            if snap_dir is None:
                for base_wdir in base_dirs:
                    if base_wdir.exists():
                        cand = sorted(
                            (p for p in base_wdir.iterdir() if p.is_dir() and (p / "snapshot_meta.json").exists()),
                            key=lambda p: p.stat().st_mtime,
                            reverse=True,
                        )
                        if cand:
                            snap_dir = cand[0]
                            break
                        if (base_wdir / "snapshot_meta.json").exists():
                            snap_dir = base_wdir
                            break
            if snap_dir is None:
                missing_snapshots.append({"market": m_str, "target_close_date": d_str, "expected_dir": str(win_dir)})
                continue

            out_dir = (Path(output_root) / safe_batch / m_str / d_str) if output_root is not None else None
            try:
                ver = replay_frozen_window_snapshot(
                    snapshot_dir=snap_dir,
                    shadow_db_path=self.db_path,
                    ledger_db_path=ledger_db_path,
                    output_dir=out_dir,
                    target_batch_id=batch_id,
                    data_dir=eff_data_dir,
                )
            except Exception as exc:
                failed_verifications.append(
                    {"market": m_str, "target_close_date": d_str, "snapshot_dir": str(snap_dir), "error": str(exc)}
                )
                continue

            if ver.get("verified") is True:
                verified_windows.append(ver)
                latest_by_market[m_str] = ver
            else:
                failed_verifications.append(
                    {
                        "market": m_str,
                        "target_close_date": d_str,
                        "snapshot_dir": str(snap_dir),
                        "status": ver.get("status"),
                        "mismatched_rows": ver.get("mismatched_rows"),
                        "missing_rows": ver.get("missing_rows"),
                    }
                )

        # Write controlled multi-market aggregate summary (never auto-promotes into reports/evidence!)
        agg_path: str | None = None
        if output_root is not None and latest_by_market:
            sample = next(iter(latest_by_market.values()))
            all_covered = all(m in latest_by_market for m in enabled_markets)
            agg_payload = {
                "verified_at_utc": _utc_now(),
                "environment": sample["environment"],
                "rule_version": sample["rule_version"],
                "config_hash": sample["config_hash"],
                "batch_id": batch_id,
                "verified": bool(all_covered and not failed_verifications and not missing_snapshots),
                "enabled_markets": sorted(enabled_markets),
                "covered_markets": sorted(latest_by_market.keys()),
                "missing_markets": sorted(set(enabled_markets) - set(latest_by_market.keys())),
                "observed_source": "LIVE_SCANNER_COMMITTED",
                "compared_rows": sum(int(v.get("compared_rows", 0)) for v in latest_by_market.values()),
                "expected_rows": sum(int(v.get("expected_rows", 0)) for v in latest_by_market.values()),
                "observed_rows": sum(int(v.get("observed_rows", 0)) for v in latest_by_market.values()),
                "missing_rows": sum(int(v.get("missing_rows", 0)) for v in latest_by_market.values()),
                "mismatched_rows": sum(int(v.get("mismatched_rows", 0)) for v in latest_by_market.values()),
                "unexplained_mismatches": sum(int(v.get("unexplained_mismatches", 0)) for v in latest_by_market.values()),
                "markets": latest_by_market,
            }
            agg_file = Path(output_root) / safe_batch / "decision_parity.json"
            agg_file.parent.mkdir(parents=True, exist_ok=True)
            agg_file.write_text(json.dumps(agg_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            agg_path = str(agg_file)

        return {
            "batch_id": batch_id,
            "verified_count": len(verified_windows),
            "missing_snapshot_count": len(missing_snapshots),
            "failed_verify_count": len(failed_verifications),
            "missing_snapshot_windows": missing_snapshots,
            "failed_verify_windows": failed_verifications,
            "verified_windows": [
                {
                    "market": v["market"],
                    "target_close_date": v["target_close_date"],
                    "expected_rows": v["expected_rows"],
                    "compared_rows": v["compared_rows"],
                    "attempt_id": v.get("attempt_id", ""),
                    "status": v["status"],
                }
                for v in verified_windows
            ],
            "aggregate_parity_path": agg_path,
        }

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
    pre_g1_rows: list[dict[str, Any]] | None = None,
    batch_meta: dict[str, Any] | None = None,
    expected_g1_evidence_sha256: str | None = None,
    controlled_g1_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now_ts = pd.Timestamp(as_of_utc)
    now_ts = now_ts.tz_convert("UTC") if now_ts.tzinfo else now_ts.tz_localize("UTC")

    bmeta = batch_meta or {}
    batch_kind = str(bmeta.get("batch_kind") or "DIAGNOSTIC")
    g1_approved_at_utc = str(bmeta.get("g1_approved_at_utc") or "")
    g1_evidence_sha256 = str(bmeta.get("g1_evidence_sha256") or "")
    g1_evidence_verified_at_utc = str(bmeta.get("g1_evidence_verified_at_utc") or "")
    g1_evidence_expires_at_utc = str(bmeta.get("g1_evidence_expires_at_utc") or "")
    batch_timezone = str(bmeta.get("timezone") or "UTC")
    batch_commit = str(bmeta.get("deployment_commit") or "")
    batch_is_active = bool(int(bmeta.get("is_active") or 0)) if bmeta else False
    batch_env = str(bmeta.get("environment") or "")
    batch_rv = str(bmeta.get("rule_version") or "")
    batch_ch = str(bmeta.get("config_hash") or "")
    try:
        batch_enabled_markets = sorted(json.loads(str(bmeta.get("enabled_markets_json") or "[]")))
    except Exception:
        batch_enabled_markets = []
    is_formal = batch_kind == "FORMAL_SHADOW" and bool(g1_approved_at_utc)

    g1_anchor_ts: pd.Timestamp | None = None
    if is_formal:
        _a = pd.Timestamp(g1_approved_at_utc)
        g1_anchor_ts = _a.tz_convert("UTC") if _a.tzinfo else _a.tz_localize("UTC")

    g1_evidence_expired = False
    g1_evidence_days_remaining: float | None = None
    if g1_evidence_expires_at_utc:
        try:
            _e = pd.Timestamp(g1_evidence_expires_at_utc)
            _e_utc = _e.tz_convert("UTC") if _e.tzinfo else _e.tz_localize("UTC")
            g1_evidence_days_remaining = round((_e_utc - now_ts).total_seconds() / 86400.0, 2)
            g1_evidence_expired = bool(now_ts > _e_utc)
        except Exception:
            g1_evidence_expired = True

    pre_g1_extra = list(pre_g1_rows or [])
    by_mkt_date: dict[str, dict[str, dict[str, Any]]] = {}
    all_target_dates: list[str] = []
    for r in rows:
        m = str(r["market"])
        d = str(r["target_close_date"])
        # Defense-in-depth for FORMAL_SHADOW: any window closing before G1 approval is NEVER counted!
        if is_formal and g1_anchor_ts is not None:
            try:
                if not window_belongs_to_formal_batch(Market(m), d, g1_approved_at_utc):
                    pre_g1_extra.append(r)
                    continue
            except Exception:
                pass
        by_mkt_date.setdefault(m, {})[d] = r
        if m in enabled_markets:
            all_target_dates.append(d)

    if observation_start_date:
        start_d: str | None = observation_start_date
    elif is_formal and g1_anchor_ts is not None:
        # Enumerate from 1 day prior to G1 UTC date so BTC/A-share sessions closing after g1_anchor_ts
        # (e.g. BTC target_close_date=12-23 whose close is 12-24T00:00Z) are always captured, then
        # filtered strictly by `expected_close_utc >= g1_anchor_ts`!
        start_d = (g1_anchor_ts - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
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
    all_due_target_dates: list[str] = []
    all_due_natural_dates: list[str] = []
    covered_natural_dates: set[str] = set()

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
            cal_st = str(s["calendar_status"])
            exp_close_s = str(s.get("expected_close_utc") or "")
            # P0-1: In FORMAL_SHADOW batches, strictly exclude sessions whose actual close is BEFORE g1_approved_at_utc!
            if is_formal and g1_anchor_ts is not None and exp_close_s:
                if pd.Timestamp(exp_close_s).tz_convert("UTC") < g1_anchor_ts:
                    continue
            seen_dates.add(d_str)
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
                        "trigger_type": "",
                        "universe_count": None,
                        "delay_seconds": None,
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
                        "expected_close_utc": exp_close_s,
                        "status": "NOT_DUE",
                        "on_time": 0,
                        "delayed_recovered": 0,
                        "still_missing": 0,
                        "decision_diff_verified": 0,
                        "replay_diffs_count": 0,
                        "first_seen_at": "",
                        "recovered_at": "",
                        "trigger_type": "",
                        "universe_count": None,
                        "delay_seconds": None,
                    }
                )
                continue

            due_cnt += 1
            all_due_target_dates.append(d_str)
            due_natural_cst = d_str
            if exp_close_s:
                try:
                    due_natural_cst = pd.Timestamp(exp_close_s).tz_convert("Asia/Shanghai").strftime("%Y-%m-%d")
                except Exception:
                    due_natural_cst = d_str
            all_due_natural_dates.append(due_natural_cst)
            if rec is None:
                # Expected window NEVER created a job -> MUST count as STILL_MISSING!
                missing_cnt += 1
                unexplained_missing += 1
                window_timeline.append(
                    {
                        "batch_id": batch_id,
                        "market": m,
                        "target_close_date": d_str,
                        "due_natural_date_cst": due_natural_cst,
                        "expected_close_utc": exp_close_s,
                        "status": "STILL_MISSING",
                        "on_time": 0,
                        "delayed_recovered": 0,
                        "still_missing": 1,
                        "decision_diff_verified": 0,
                        "replay_diffs_count": 0,
                        "first_seen_at": "",
                        "recovered_at": "",
                        "trigger_type": "",
                        "universe_count": None,
                        "delay_seconds": None,
                    }
                )
            else:
                is_miss = int(rec.get("still_missing", 0)) == 1
                is_ot = int(rec.get("on_time", 0)) == 1
                is_del = int(rec.get("delayed_recovered", 0)) == 1
                is_dv = int(rec.get("decision_diff_verified", 0)) == 1
                det = {}
                try:
                    det = json.loads(str(rec.get("detail_json") or "{}"))
                except Exception:
                    det = {}
                if is_miss:
                    missing_cnt += 1
                    unexplained_missing += 1
                    st_lbl = "STILL_MISSING"
                elif is_ot:
                    on_time_cnt += 1
                    covered_calendar_dates.add(d_str)
                    covered_natural_dates.add(due_natural_cst)
                    st_lbl = "ON_TIME"
                else:
                    delayed_cnt += 1
                    covered_calendar_dates.add(d_str)
                    covered_natural_dates.add(due_natural_cst)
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
                        "due_natural_date_cst": due_natural_cst,
                        "expected_close_utc": exp_close_s or str(det.get("expected_close_utc") or ""),
                        "status": st_lbl,
                        "on_time": int(is_ot),
                        "delayed_recovered": int(is_del),
                        "still_missing": int(is_miss),
                        "decision_diff_verified": int(is_dv),
                        "replay_diffs_count": int(rec.get("replay_diffs_count", 0)),
                        "first_seen_at": str(rec.get("first_seen_at") or ""),
                        "recovered_at": str(rec.get("recovered_at") or ""),
                        "trigger_type": str(det.get("trigger_type") or ""),
                        "started_at": str(det.get("started_at") or ""),
                        "completed_at": str(det.get("completed_at") or rec.get("event_time_utc") or ""),
                        "universe_count": det.get("universe_count"),
                        "delay_seconds": det.get("delay_seconds"),
                    }
                )

        m_rows = list(m_rec.values())
        denom_known = cal_covered and (due_cnt > 0 or is_formal)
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
            "on_time_rate_pct": round(on_time_cnt / due_cnt * 100.0, 2) if (cal_covered and due_cnt > 0) else None,
            "final_coverage_rate_pct": round(covered_cnt / due_cnt * 100.0, 2) if (cal_covered and due_cnt > 0) else None,
            "decision_diff_verified_windows": diff_verified_cnt,
            "decision_diff_unverified_windows": diff_unverified_cnt,
            "warmup_insufficient_total": sum(int(x.get("warmup_insufficient_count", 0)) for x in m_rows),
            "valid_signals": sum(int(x.get("valid_signals_count", 0)) for x in m_rows),
            "risk_rejected": sum(int(x.get("risk_rejected_count", 0)) for x in m_rows),
            "expired_signals": sum(int(x.get("expired_signals_count", 0)) for x in m_rows),
            "duplicate_intents": sum(int(x.get("duplicate_intents_count", 0)) for x in m_rows),
            "replay_diffs": sum(int(x.get("replay_diffs_count", 0)) for x in m_rows),
        }

    # F19: Strictly separate natural calendar days (from actual due close timestamps in Asia/Shanghai)
    # from target_close_date span (which mixes BTC T-1 target dates with A-share T target dates!).
    target_date_start = min(all_due_target_dates) if all_due_target_dates else None
    target_date_end = max(all_due_target_dates) if all_due_target_dates else None
    target_date_span_days = (
        int((pd.Timestamp(target_date_end) - pd.Timestamp(target_date_start)).days) + 1
        if (target_date_start and target_date_end)
        else 0
    )
    natural_start_date = min(all_due_natural_dates) if all_due_natural_dates else None
    natural_end_date = max(all_due_natural_dates) if all_due_natural_dates else None
    natural_calendar_span_days = (
        int((pd.Timestamp(natural_end_date) - pd.Timestamp(natural_start_date)).days) + 1
        if (natural_start_date and natural_end_date)
        else 0
    )
    natural_calendar_days_covered = len(covered_natural_dates)
    elapsed_natural_days_since_g1 = (
        round(max(0.0, (now_ts - g1_anchor_ts).total_seconds()) / 86400.0, 2)
        if (is_formal and g1_anchor_ts is not None)
        else None
    )

    if is_formal:
        eff_obs_start = natural_start_date
        eff_obs_end = natural_end_date
        span_days = natural_calendar_span_days
        calendar_days = natural_calendar_days_covered
    else:
        eff_obs_start = start_d
        eff_obs_end = end_d
        span_days = natural_calendar_span_days if all_due_natural_dates else (
            int((pd.Timestamp(end_d) - pd.Timestamp(start_d)).days) + 1 if (start_d and end_d) else 0
        )
        calendar_days = natural_calendar_days_covered if covered_natural_dates else len(covered_calendar_dates)
    contiguous_ok = (span_days >= min_calendar_days) and (unexplained_missing == 0) and (calendar_unknown_windows == 0)

    # F18 + F20: Drills MUST pass runtime ledger re-verification AND PLANNED_RESTART + ISOLATED_DISCONNECT
    # MUST be backed by two DISTINCT recovery attempts & non-overlapping fault events (no double-counting!).
    verified_restart_drills = [
        d for d in drills
        if str(d.get("drill_type")).upper() == "PLANNED_RESTART"
        and int(d.get("passed", 0)) == 1
        and bool(d.get("runtime_verified", False))
        and str(d.get("matched_attempt_id") or "").strip() != ""
    ]
    verified_disconnect_drills = [
        d for d in drills
        if str(d.get("drill_type")).upper() == "ISOLATED_DISCONNECT"
        and int(d.get("passed", 0)) == 1
        and bool(d.get("runtime_verified", False))
        and str(d.get("matched_attempt_id") or "").strip() != ""
    ]
    has_restart_drill = len(verified_restart_drills) > 0
    has_disconnect_drill = len(verified_disconnect_drills) > 0

    def _drills_are_distinct_events(r_d: dict[str, Any], dc_d: dict[str, Any]) -> bool:
        if str(r_d.get("matched_attempt_id") or "") == str(dc_d.get("matched_attempt_id") or ""):
            return False
        try:
            rt0 = pd.Timestamp(str(r_d["fault_started_at"]))
            rt2 = pd.Timestamp(str(r_d["recovered_at"]))
            dt0 = pd.Timestamp(str(dc_d["fault_started_at"]))
            dt2 = pd.Timestamp(str(dc_d["recovered_at"]))
            rt0 = rt0.tz_convert("UTC") if rt0.tzinfo else rt0.tz_localize("UTC")
            rt2 = rt2.tz_convert("UTC") if rt2.tzinfo else rt2.tz_localize("UTC")
            dt0 = dt0.tz_convert("UTC") if dt0.tzinfo else dt0.tz_localize("UTC")
            dt2 = dt2.tz_convert("UTC") if dt2.tzinfo else dt2.tz_localize("UTC")
            if rt0 <= dt2 and dt0 <= rt2:
                return False
        except Exception:
            return False
        return True

    distinct_drill_pair_met = any(
        _drills_are_distinct_events(r_d, dc_d)
        for r_d in verified_restart_drills
        for dc_d in verified_disconnect_drills
    )
    drill_duplicate_reuse_detected = has_restart_drill and has_disconnect_drill and (not distinct_drill_pair_met)

    enabled_requirements_met = bool(enabled_markets)
    shortfall_markets: list[str] = []
    for m in enabled_markets:
        ms = markets_summary.get(m, {})
        req = int(ms.get("required_windows", 20))
        completed_m = int(ms.get("on_time_completed", 0)) + int(ms.get("delayed_recovered", 0))
        if not ms.get("denominator_known") or completed_m < req:
            enabled_requirements_met = False
            shortfall_markets.append(f"{m}({completed_m}/{req})")

    completed_active_rows = [
        r for m_d in by_mkt_date.values() for r in m_d.values()
        if int(r.get("still_missing", 0)) == 0
    ]
    decision_diff_status = (
        "PENDING_FIRST_WINDOW"
        if (is_formal and not all_due_target_dates and not completed_active_rows)
        else (
            "UNVERIFIED"
            if (not completed_active_rows or unverified_diff_windows > 0)
            else ("MISMATCH" if replay_diffs > 0 else "VERIFIED_ZERO_DIFF")
        )
    )

    diagnostic_window_criteria_met = (
        db_exists
        and not db_corrupt
        and bool(enabled_markets)
        and contiguous_ok
        and enabled_requirements_met
        and unexplained_missing == 0
        and calendar_unknown_windows == 0
        and duplicate_intents == 0
        and replay_diffs == 0
        and decision_diff_status == "VERIFIED_ZERO_DIFF"
    )

    # F17 + F18 + F19: Formal acceptance for G2 requires active FORMAL_SHADOW batch, valid matching G1 evidence,
    # matching markets/config, full natural-day span, per-market minimums, zero gaps/diffs, AND ledger-verified drills!
    acceptance_blocking_reasons: list[str] = []
    if not db_exists:
        acceptance_blocking_reasons.append("影子记录库 shadow_ledger.db 缺失")
    if db_corrupt:
        acceptance_blocking_reasons.append("影子记录库 shadow_ledger.db 损坏")
    if not enabled_markets:
        acceptance_blocking_reasons.append("启用市场列表为空")
    if batch_kind != "FORMAL_SHADOW":
        acceptance_blocking_reasons.append(
            "当前仅为诊断批次(DIAGNOSTIC)，未固化 G1 独立正式观察批次，禁止向 G2 提交验收通过"
        )
    else:
        if not batch_is_active:
            acceptance_blocking_reasons.append(
                "当前查看的是历史非活跃正式批次(is_active=false)，仅当前启用的正式批次可提交 G2 验收"
            )
        if not g1_approved_at_utc or len(g1_evidence_sha256) < 16 or not g1_evidence_expires_at_utc:
            acceptance_blocking_reasons.append("正式批次缺少 G1 准入时间、证据摘要或有效期元数据")
        if g1_evidence_expired:
            acceptance_blocking_reasons.append(
                f"正式批次 G1 证据已于 {g1_evidence_expires_at_utc} 过期（禁止自动续期）"
            )
        # F22: Enforce unified controlled G1 evidence state (distinguish MISSING / CORRUPT / EXPIRED / MISMATCH!)
        if controlled_g1_evidence is not None:
            cg_status = str(controlled_g1_evidence.get("status") or "MISSING")
            cg_valid = bool(controlled_g1_evidence.get("valid", False))
            cg_sha = controlled_g1_evidence.get("sha256")
            if not cg_valid or cg_status != "OK":
                acceptance_blocking_reasons.append(
                    str(controlled_g1_evidence.get("reason") or f"受控 G1 证据校验未通过 ({cg_status})")
                )
            elif not cg_sha or str(cg_sha) != g1_evidence_sha256:
                acceptance_blocking_reasons.append(
                    "正式批次绑定的 G1 证据摘要与当前受控 decision_parity.json 不一致"
                )
        elif expected_g1_evidence_sha256 is not None:
            if g1_evidence_sha256 != expected_g1_evidence_sha256:
                acceptance_blocking_reasons.append(
                    "正式批次绑定的 G1 证据摘要与当前受控 decision_parity.json 不一致"
                )
        else:
            acceptance_blocking_reasons.append(
                "未提供受控目录 decision_parity.json 校验结果，无法确认当前受控 G1 证据有效"
            )
        if batch_enabled_markets and batch_enabled_markets != sorted(enabled_markets):
            acceptance_blocking_reasons.append(
                f"正式批次启用市场 {batch_enabled_markets} 与当前配置 {sorted(enabled_markets)} 不一致"
            )
        if (batch_env and batch_env != environment) or (batch_rv and batch_rv != rule_version) or (batch_ch and batch_ch != config_hash):
            acceptance_blocking_reasons.append(
                f"正式批次环境/版本/配置 ({batch_env}/{batch_rv}/{batch_ch}) 与当前运行态不一致"
            )

    if unexplained_missing > 0:
        acceptance_blocking_reasons.append(f"存在 {unexplained_missing} 个未解释漏扫窗口")
    if calendar_unknown_windows > 0:
        acceptance_blocking_reasons.append(f"存在 {calendar_unknown_windows} 个交易日历未知窗口")
    if span_days < min_calendar_days:
        acceptance_blocking_reasons.append(f"连续自然日跨度不足 ({span_days}/{min_calendar_days})")
    if shortfall_markets:
        acceptance_blocking_reasons.append(f"市场有效窗口不足: {', '.join(shortfall_markets)}")
    if duplicate_intents > 0:
        acceptance_blocking_reasons.append(f"存在 {duplicate_intents} 条重复影子意图")
    if replay_diffs > 0 or decision_diff_status != "VERIFIED_ZERO_DIFF":
        acceptance_blocking_reasons.append(f"决策一致性比对状态为 {decision_diff_status}（要求 VERIFIED_ZERO_DIFF）")
    if not has_restart_drill:
        rs_reasons = [
            str(d.get("runtime_verification_reason") or "")
            for d in drills
            if str(d.get("drill_type")).upper() == "PLANNED_RESTART"
        ]
        suffix = f"（最近记录未通过复核: {rs_reasons[0]}）" if rs_reasons else ""
        acceptance_blocking_reasons.append(f"缺少经主账本与正式批次复核通过的计划重启演练(PLANNED_RESTART){suffix}")
    if not has_disconnect_drill:
        dc_reasons = [
            str(d.get("runtime_verification_reason") or "")
            for d in drills
            if str(d.get("drill_type")).upper() == "ISOLATED_DISCONNECT"
        ]
        suffix = f"（最近记录未通过复核: {dc_reasons[0]}）" if dc_reasons else ""
        acceptance_blocking_reasons.append(f"缺少经主账本与正式批次复核通过的隔离断网演练(ISOLATED_DISCONNECT){suffix}")
    if drill_duplicate_reuse_detected:
        acceptance_blocking_reasons.append(
            "计划重启与隔离断网演练复用了同一次恢复尝试或重叠故障事件（禁止单次恢复重复计数）"
        )

    window_met = len(acceptance_blocking_reasons) == 0

    controlled_g1_summary: dict[str, Any] | None = None
    if controlled_g1_evidence is not None:
        controlled_g1_summary = {k: v for k, v in controlled_g1_evidence.items() if k != "data"}

    a_completed = int(markets_summary.get("A_SHARE", {}).get("on_time_completed", 0)) + int(markets_summary.get("A_SHARE", {}).get("delayed_recovered", 0))
    us_completed = int(markets_summary.get("US_STOCK", {}).get("on_time_completed", 0)) + int(markets_summary.get("US_STOCK", {}).get("delayed_recovered", 0))
    cm_completed = int(markets_summary.get("COMMODITY", {}).get("on_time_completed", 0)) + int(markets_summary.get("COMMODITY", {}).get("delayed_recovered", 0))
    btc_completed = int(markets_summary.get("BTC", {}).get("on_time_completed", 0)) + int(markets_summary.get("BTC", {}).get("delayed_recovered", 0))

    return {
        "generated_at_utc": as_of_utc,
        "db_exists": db_exists,
        "db_corrupt": db_corrupt,
        "batch_id": batch_id,
        "batch_kind": batch_kind,
        "batch_metadata": {
            "batch_id": batch_id,
            "batch_kind": batch_kind,
            "g1_approved_at_utc": g1_approved_at_utc or None,
            "g1_evidence_sha256": g1_evidence_sha256 or None,
            "g1_evidence_verified_at_utc": g1_evidence_verified_at_utc or None,
            "g1_evidence_expires_at_utc": g1_evidence_expires_at_utc or None,
            "g1_evidence_days_remaining": g1_evidence_days_remaining,
            "g1_evidence_expired": g1_evidence_expired,
            "auto_renewal_forbidden": True,
            "deployment_commit": batch_commit or None,
            "timezone": batch_timezone,
            "enabled_markets": batch_enabled_markets,
            "is_active": batch_is_active,
        },
        "environment": environment,
        "rule_version": rule_version,
        "config_hash": config_hash,
        "enabled_markets": enabled_markets,
        "disabled_markets": disabled_markets,
        "execution_write_isolated": True,
        "shadow_intents_recorded": len(intents_rows),
        "pre_g1_diagnostic_windows_count": len(pre_g1_extra),
        "legacy_unattributed_windows_count": len(legacy_rows),
        "observation_progress": {
            "observation_start_date": eff_obs_start,
            "observation_end_date": eff_obs_end,
            "formal_anchor_utc": g1_approved_at_utc or None,
            "calendar_days": calendar_days,
            "calendar_span_days": span_days,
            "natural_calendar_start_date": natural_start_date,
            "natural_calendar_end_date": natural_end_date,
            "natural_calendar_days_covered": natural_calendar_days_covered,
            "natural_calendar_span_days": natural_calendar_span_days,
            "elapsed_natural_days_since_g1": elapsed_natural_days_since_g1,
            "target_date_start": target_date_start,
            "target_date_end": target_date_end,
            "target_date_span_days": target_date_span_days,
            "contiguous_window_met": contiguous_ok,
            "required_calendar_days": min_calendar_days,
            "a_share_trading_days": a_completed,
            "required_a_share_days": min_a_share_days if "A_SHARE" in enabled_markets else 0,
            "us_trading_days": us_completed,
            "required_us_days": min_us_days if "US_STOCK" in enabled_markets else 0,
            "commodity_daily_windows": cm_completed,
            "required_commodity_days": min_btc_days if "COMMODITY" in enabled_markets else 0,
            "btc_daily_windows": btc_completed,
            "required_btc_days": min_btc_days if "BTC" in enabled_markets else 0,
            "planned_restart_drill_passed": has_restart_drill,
            "isolated_disconnect_drill_passed": has_disconnect_drill,
            "distinct_drill_pair_met": distinct_drill_pair_met,
        },
        "integrity": {
            "unexplained_missing": unexplained_missing,
            "calendar_unknown_windows": calendar_unknown_windows,
            "duplicate_intents": duplicate_intents,
            "replay_diffs": replay_diffs,
            "unverified_decision_diff_windows": unverified_diff_windows,
            "decision_diff_status": decision_diff_status,
        },
        "controlled_g1_evidence": controlled_g1_summary,
        "diagnostic_window_criteria_met": diagnostic_window_criteria_met,
        "acceptance_blocking_reasons": acceptance_blocking_reasons,
        "shadow_acceptance_met": window_met,
        "markets": markets_summary,
        "window_timeline": window_timeline,
        "intents": intents_rows,
        "drills": drills,
    }


def _compute_snapshot_input_sha256(
    *,
    config_hash: str,
    batch_id: str,
    market: str,
    target_close_date: str,
    universe_snapshot_hash: str,
    parity_context: dict[str, Any],
    bars_file: Path | None,
    bars_dir: Path | None,
    benchmark_file: Path | None,
) -> str:
    h = hashlib.sha256()
    header = json.dumps(
        {
            "config_hash": config_hash,
            "batch_id": batch_id,
            "market": market,
            "target_close_date": target_close_date,
            "universe_snapshot_hash": universe_snapshot_hash,
            "parity_context": parity_context,
        },
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    h.update(header)
    if benchmark_file is not None and benchmark_file.exists():
        h.update(b"BENCHMARK:")
        h.update(benchmark_file.read_bytes())
    if bars_file is not None and bars_file.exists():
        h.update(b"CONSOLIDATED_BARS:")
        h.update(bars_file.read_bytes())
    elif bars_dir is not None and bars_dir.exists():
        for p in sorted(bars_dir.glob("*.parquet")):
            h.update(p.name.encode("utf-8"))
            h.update(p.read_bytes())
    return h.hexdigest()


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
    recovery_only: bool = False,
    market_equity_ccy: float | None = None,
    safe_mode_active: bool = False,
    kill_switch_active: bool = False,
    market_halt_active: bool = False,
    job_id: str = "",
    attempt_id: str = "",
    universe_snapshot_hash: str = "",
    expected_symbol_count: int | None = None,
    observed_source: str = "LIVE_SCANNER_COMMITTED",
    batch_id: str | None = None,
    universe_manifest: dict[str, Any] | None = None,
    universe_diff: dict[str, Any] | None = None,
) -> Path:
    """P0-1 / P0-3: Immutably freeze FULL scan inputs + REAL committed scanner decisions to disk."""
    from dataclasses import asdict

    env = config.system.environment
    rv = config.framework.rule_version
    ch = config.config_hash()
    eff_batch = batch_id or make_batch_id(env, rv, ch)
    safe_batch = eff_batch.replace(":", "_")
    eff_attempt = attempt_id.strip() or f"att_{uuid.uuid4().hex[:12]}"
    snap_dir = Path(snapshot_root) / safe_batch / market.value / target_close_date / eff_attempt
    if (snap_dir / "snapshot_meta.json").exists():
        existing_meta = json.loads((snap_dir / "snapshot_meta.json").read_text(encoding="utf-8"))
        if existing_meta.get("batch_id") != eff_batch or existing_meta.get("attempt_id") != eff_attempt:
            raise ValueError(f"禁止覆盖已有快照目录: {snap_dir}")
    snap_dir.mkdir(parents=True, exist_ok=True)

    # Consolidate all visible bars into ONE fast compressed parquet for full-universe (~2,904 stocks) scalability!
    saved_syms: list[str] = []
    frames: list[pd.DataFrame] = []
    keep_cols = ["open", "high", "low", "close", "volume", "turnover"]
    for sym, df in sorted(visible_bars.items()):
        saved_syms.append(sym)
        if df is None or df.empty:
            continue
        sub = df.copy()
        for col in keep_cols:
            if col not in sub.columns:
                sub[col] = 0.0
        sub = sub[keep_cols].copy()
        sub.insert(0, "bar_ts", pd.DatetimeIndex(sub.index).tz_localize(None))
        sub.insert(0, "symbol", sym)
        frames.append(sub.reset_index(drop=True))
    bars_file = snap_dir / "visible_bars.parquet"
    if frames:
        pd.concat(frames, ignore_index=True).to_parquet(bars_file, index=False)
    else:
        pd.DataFrame(columns=["symbol", "bar_ts", *keep_cols]).to_parquet(bars_file, index=False)

    bm_file = snap_dir / "benchmark.parquet"
    has_bm = False
    if benchmark_bars is not None and not benchmark_bars.empty:
        benchmark_bars.to_parquet(bm_file)
        has_bm = True

    obs_rows = [asdict(d) for d in observed_decisions]
    (snap_dir / "observed_decisions.json").write_text(
        json.dumps(obs_rows, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    parity_ctx: dict[str, Any] = {
        "global_equity_base": float(global_equity_base),
        "free_cash_ccy": float(free_cash_ccy),
        "open_symbols": sorted(open_symbols or set()),
        "open_risk_base": float(open_risk_base),
        "global_dd_ratio": float(global_dd_ratio),
        "market_dd_ratio": float(market_dd_ratio),
        "recovery_only": bool(recovery_only),
    }
    if market_equity_ccy is not None:
        parity_ctx["market_equity_ccy"] = float(market_equity_ccy)
    if safe_mode_active:
        parity_ctx["safe_mode_active"] = True
    if kill_switch_active:
        parity_ctx["kill_switch_active"] = True
    if market_halt_active:
        parity_ctx["market_halt_active"] = True
    input_sha256 = _compute_snapshot_input_sha256(
        config_hash=ch,
        batch_id=eff_batch,
        market=market.value,
        target_close_date=target_close_date,
        universe_snapshot_hash=universe_snapshot_hash,
        parity_context=parity_ctx,
        bars_file=bars_file,
        bars_dir=None,
        benchmark_file=bm_file if has_bm else None,
    )
    if universe_manifest is not None:
        (snap_dir / "universe_manifest.json").write_text(
            json.dumps(universe_manifest, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    if universe_diff is not None:
        (snap_dir / "universe_diff.json").write_text(
            json.dumps(universe_diff, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    meta = {
        "snapshot_version": "2.0",
        "captured_at_utc": _utc_now(),
        "observed_source": observed_source,
        "environment": env,
        "rule_version": rv,
        "config_hash": ch,
        "batch_id": eff_batch,
        "market": market.value,
        "target_close_date": target_close_date,
        "job_id": job_id,
        "attempt_id": eff_attempt,
        "universe_snapshot_hash": universe_snapshot_hash,
        "expected_symbol_count": int(expected_symbol_count if expected_symbol_count is not None else len(saved_syms)),
        "bars_format": "consolidated_parquet",
        "input_sha256": input_sha256,
        "symbols": saved_syms,
        "has_benchmark": has_bm,
        "has_universe_manifest": universe_manifest is not None,
        "has_universe_diff": universe_diff is not None,
        **parity_ctx,
        "config_payload": config.model_dump(mode="json"),
    }
    (snap_dir / "snapshot_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return snap_dir


def replay_frozen_window_snapshot(
    *,
    snapshot_dir: str | Path,
    shadow_db_path: str | Path,
    ledger_db_path: str | Path | None = None,
    output_dir: str | Path | None = None,
    target_batch_id: str | None = None,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """P0-1 / P0-3 / F23: Independent-process replay of a frozen scan snapshot -> integrity, exact
    symbol-set parity (authoritative target-date universe ∪ static vs ledger vs snapshot) -> diff -> write back."""
    from quant_system.core.config import AppConfig
    from quant_system.data.a_share_universe import load_authoritative_a_share_universe_for_date
    from quant_system.strategies.decision_kernel import BarDecision

    sdir = Path(snapshot_dir)
    meta = json.loads((sdir / "snapshot_meta.json").read_text(encoding="utf-8"))
    cfg = AppConfig.model_validate(meta["config_payload"])
    if cfg.config_hash() != meta.get("config_hash"):
        raise ValueError(f"快照配置摘要不匹配: {cfg.config_hash()} != {meta.get('config_hash')}")

    market = Market(meta["market"])
    target_close_date = str(meta["target_close_date"])
    snap_batch = str(meta["batch_id"])
    eff_batch = str(target_batch_id or snap_batch)
    attempt_id = str(meta.get("attempt_id", ""))
    job_id = str(meta.get("job_id", ""))
    obs_source = str(meta.get("observed_source", ""))
    exp_sym_count = int(meta.get("expected_symbol_count", len(meta.get("symbols", []))))
    bars_file = sdir / "visible_bars.parquet"
    bars_dir = sdir / "bars"
    bm_path = sdir / "benchmark.parquet"
    if data_dir is not None:
        eff_data_dir = Path(data_dir)
    elif ledger_db_path is not None:
        eff_data_dir = Path(ledger_db_path).parent
    elif len(sdir.parents) >= 5 and sdir.parents[3].name == "shadow_snapshots":
        eff_data_dir = sdir.parents[4]
    else:
        eff_data_dir = Path(cfg.system.data_dir)

    def _fail_payload(
        status: str,
        detail: str,
        *,
        obs_cnt: int = 0,
        universe_check: dict[str, Any] | None = None,
        unexplained_cnt: int = 1,
    ) -> dict[str, Any]:
        shadow = ShadowObservationStore(shadow_db_path)
        with shadow._connect() as conn:
            conn.execute(
                """
                UPDATE shadow_windows
                SET decision_diff_verified = 0, replay_diffs_count = MAX(replay_diffs_count, ?)
                WHERE batch_id = ? AND market = ? AND target_close_date = ?
                """,
                (max(1, int(unexplained_cnt)), eff_batch, market.value, target_close_date),
            )
        payload: dict[str, Any] = {
            "verified": False,
            "status": status,
            "detail": detail,
            "verified_at_utc": _utc_now(),
            "environment": str(meta["environment"]),
            "rule_version": str(meta["rule_version"]),
            "config_hash": str(meta["config_hash"]),
            "batch_id": eff_batch,
            "market": market.value,
            "target_close_date": target_close_date,
            "job_id": job_id,
            "attempt_id": attempt_id,
            "input_sha256": str(meta.get("input_sha256", "")),
            "observed_source": obs_source,
            "expected_rows": exp_sym_count,
            "observed_rows": obs_cnt,
            "compared_rows": 0,
            "missing_rows": exp_sym_count,
            "mismatched_rows": 0,
            "unexplained_mismatches": max(1, int(unexplained_cnt)),
            "decision_diff_csv": None,
        }
        if universe_check is not None:
            payload["universe_check"] = universe_check
        if output_dir is not None:
            out_p = Path(output_dir)
            out_p.mkdir(parents=True, exist_ok=True)
            (out_p / "decision_parity.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return payload

    # 1. Refuse non-scanner-committed snapshots (blocks self-comparison!)
    if obs_source != "LIVE_SCANNER_COMMITTED":
        return _fail_payload("UNTRUSTED_OBSERVED_SOURCE", f"快照观测来源非法: {obs_source!r}")

    # 2. Verify cryptographic input hash to reject tampered bars/benchmark/context
    expected_sha = str(meta.get("input_sha256", ""))
    parity_ctx = {
        "global_equity_base": float(meta.get("global_equity_base", 500000.0)),
        "free_cash_ccy": float(meta.get("free_cash_ccy", 200000.0)),
        "open_symbols": sorted(meta.get("open_symbols") or []),
        "open_risk_base": float(meta.get("open_risk_base", 0.0)),
        "global_dd_ratio": float(meta.get("global_dd_ratio", 0.0)),
        "market_dd_ratio": float(meta.get("market_dd_ratio", 0.0)),
        "recovery_only": bool(meta.get("recovery_only", False)),
    }
    for opt_k in ("market_equity_ccy", "safe_mode_active", "kill_switch_active", "market_halt_active"):
        if opt_k in meta:
            parity_ctx[opt_k] = meta[opt_k]
    actual_sha = _compute_snapshot_input_sha256(
        config_hash=str(meta["config_hash"]),
        batch_id=snap_batch,
        market=market.value,
        target_close_date=target_close_date,
        universe_snapshot_hash=str(meta.get("universe_snapshot_hash", "")),
        parity_context=parity_ctx,
        bars_file=bars_file if bars_file.exists() else None,
        bars_dir=bars_dir if (not bars_file.exists() and bars_dir.exists()) else None,
        benchmark_file=bm_path if (meta.get("has_benchmark") and bm_path.exists()) else None,
    )
    if not expected_sha or actual_sha != expected_sha:
        return _fail_payload("INPUT_HASH_MISMATCH", f"冻结输入摘要不匹配: expected={expected_sha[:12]} actual={actual_sha[:12]}")

    # 3. Load frozen bars (consolidated parquet or legacy per-symbol parquets)
    vis_bars: dict[str, pd.DataFrame] = {}
    if bars_file.exists():
        all_df = pd.read_parquet(bars_file)
        if not all_df.empty:
            for sym, grp in all_df.groupby("symbol", sort=False):
                sub = grp.drop(columns=["symbol"]).copy()
                sub.index = pd.DatetimeIndex(sub.pop("bar_ts"))
                vis_bars[str(sym)] = sub.sort_index()
        for sym in meta.get("symbols", []):
            vis_bars.setdefault(str(sym), pd.DataFrame(columns=["open", "high", "low", "close", "volume", "turnover"]))
    else:
        for sym in meta.get("symbols", []):
            fname = sym.replace("/", "__").replace(".", "_") + ".parquet"
            p = bars_dir / fname
            if p.exists():
                df = pd.read_parquet(p)
                df.index = pd.DatetimeIndex(df.index)
                vis_bars[sym] = df
            else:
                vis_bars[sym] = pd.DataFrame(columns=["open", "high", "low", "close", "volume", "turnover"])

    bm_df = None
    if meta.get("has_benchmark") and bm_path.exists():
        bm_df = pd.read_parquet(bm_path)
        bm_df.index = pd.DatetimeIndex(bm_df.index)

    raw_obs = json.loads((sdir / "observed_decisions.json").read_text(encoding="utf-8"))
    observed_decisions = [BarDecision(**row) for row in raw_obs]
    obs_sym_list = [str(d.symbol) for d in observed_decisions]
    obs_sym_set = set(obs_sym_list)
    bars_sym_set = set(vis_bars.keys())

    if len(obs_sym_list) != len(obs_sym_set):
        return _fail_payload(
            "DUPLICATE_OBSERVED_SYMBOLS",
            f"快照 observed_decisions 存在重复标的 ({len(obs_sym_list)} vs unique {len(obs_sym_set)})",
            obs_cnt=len(observed_decisions),
        )

    # 4a. Check attempt-bound universe_manifest.json inside snapshot dir (if present)
    from quant_system.core.models import is_okx_swap_market
    from quant_system.data.contract_catalog import summarize_visible_bars_contract_purity

    if is_okx_swap_market(market):
        purity = summarize_visible_bars_contract_purity(
            market,
            vis_bars,
            target_close_date=target_close_date,
        )
        if not purity["contract_pure"]:
            return _fail_payload(
                "PROXY_DATA_FORBIDDEN_FOR_CONTRACT_PARITY",
                (
                    f"{market.value} 冻结输入包含股票/期货代理行情，禁止计作合约准入验证: "
                    f"proxy_symbols={purity['proxy_contaminated_symbols'][:10]}"
                ),
                obs_cnt=len(observed_decisions),
            )
        if bm_df is not None and not bm_df.empty and "bar_source" in bm_df.columns:
            from quant_system.data.contract_catalog import is_proxy_bar_source
            if bm_df["bar_source"].fillna("").astype(str).map(is_proxy_bar_source).any():
                return _fail_payload(
                    "PROXY_DATA_FORBIDDEN_FOR_CONTRACT_PARITY",
                    f"{market.value} 基准行情包含股票/期货代理来源，禁止计作合约准入验证",
                    obs_cnt=len(observed_decisions),
                )

    snap_manifest_path = sdir / "universe_manifest.json"
    if snap_manifest_path.exists():
        try:
            snap_man = json.loads(snap_manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            return _fail_payload(
                "UNIVERSE_MANIFEST_CORRUPT",
                f"快照内 universe_manifest.json 无法解析: {type(exc).__name__}",
                obs_cnt=len(observed_decisions),
            )
        csa = snap_man.get("contract_source_audit")
        if isinstance(csa, dict) and is_okx_swap_market(market):
            clk = csa.get("clock")
            if isinstance(clk, dict) and clk.get("clock_consistent") is False:
                return _fail_payload(
                    "CONTRACT_SESSION_CLOCK_MISMATCH",
                    f"{market.value} 扫描时钟与 OKX 1Dutc 合约收盘边界不一致: {clk.get('clock_status')}",
                    obs_cnt=len(observed_decisions),
                )
            fb_pur = csa.get("frozen_bars_purity")
            if isinstance(fb_pur, dict) and fb_pur.get("contract_pure") is False:
                return _fail_payload(
                    "PROXY_DATA_FORBIDDEN_FOR_CONTRACT_PARITY",
                    f"{market.value} 快照清单标记存在代理行情污染: {fb_pur.get('proxy_contaminated_symbols')}",
                    obs_cnt=len(observed_decisions),
                )
        man_att = str(snap_man.get("attempt_id") or "")
        if man_att and attempt_id and man_att != attempt_id:
            return _fail_payload(
                "UNIVERSE_MANIFEST_ATTEMPT_MISMATCH",
                f"快照清单 attempt_id({man_att}) 与快照元数据 attempt_id({attempt_id}) 不一致",
                obs_cnt=len(observed_decisions),
            )
        src_up = snap_man.get("source_upstream_integrity")
        if src_up is not None:
            if (
                not isinstance(src_up, dict)
                or src_up.get("verified") is not True
                or src_up.get("pagination_complete") is not True
                or src_up.get("date_verified") is not True
                or bool(src_up.get("failed_pages"))
                or bool(src_up.get("duplicate_pages"))
                or str(src_up.get("cross_section_trade_date") or "") != target_close_date
                or str(src_up.get("benchmark_trade_date") or "") != target_close_date
            ):
                return _fail_payload(
                    "UPSTREAM_UNIVERSE_INCOMPLETE",
                    f"快照清单上游完整性或截面日期校验未通过: {src_up}",
                    obs_cnt=len(observed_decisions),
                )
        if isinstance(snap_man.get("scanned_symbols"), list):
            man_syms = {str(s) for s in snap_man["scanned_symbols"]}
            if man_syms != obs_sym_set:
                miss_m = sorted(man_syms - obs_sym_set)
                extra_m = sorted(obs_sym_set - man_syms)
                return _fail_payload(
                    "UNIVERSE_SET_MISMATCH",
                    f"快照清单 scanned_symbols 与观测集合不一致 (missing={miss_m[:10]}, extra={extra_m[:10]})",
                    obs_cnt=len(observed_decisions),
                    universe_check={
                        "verified": False,
                        "source": "SNAPSHOT_MANIFEST_VS_OBSERVED",
                        "missing_from_scan": miss_m,
                        "extra_in_scan": extra_m,
                        "equal_count_replacement": len(man_syms) == len(obs_sym_set) and bool(miss_m or extra_m),
                    },
                    unexplained_cnt=len(miss_m) + len(extra_m),
                )

    # 4b. Read-only exact symbol-set & decision cross-check against committed scan_symbol_results in ledger.db
    ledger_sym_set: set[str] | None = None
    if ledger_db_path is not None and attempt_id and Path(ledger_db_path).exists():
        lconn = sqlite3.connect(f"file:{Path(ledger_db_path).resolve()}?mode=ro", uri=True)
        lconn.row_factory = sqlite3.Row
        try:
            lrows = lconn.execute(
                "SELECT symbol, status, detail FROM scan_symbol_results WHERE attempt_id = ? AND market = ?",
                (attempt_id, market.value),
            ).fetchall()
        finally:
            lconn.close()
        if not lrows:
            return _fail_payload(
                "LEDGER_ATTEMPT_MISSING",
                f"主账本 scan_symbol_results 中不存在尝试 {attempt_id} ({market.value}) 的逐标的记录",
                obs_cnt=len(observed_decisions),
            )
        ledger_sym_set = {str(lr["symbol"]) for lr in lrows}
        if ledger_sym_set != obs_sym_set or ledger_sym_set != bars_sym_set:
            miss_l = sorted(ledger_sym_set - obs_sym_set)
            extra_l = sorted(obs_sym_set - ledger_sym_set)
            miss_lb = sorted(ledger_sym_set - bars_sym_set)
            extra_lb = sorted(bars_sym_set - ledger_sym_set)
            return _fail_payload(
                "UNIVERSE_SET_MISMATCH",
                f"主账本 scan_symbol_results 集合与快照不一致 (missing={miss_l[:10]}, extra={extra_l[:10]})",
                obs_cnt=len(observed_decisions),
                universe_check={
                    "verified": False,
                    "source": "LEDGER_VS_SNAPSHOT",
                    "ledger_count": len(ledger_sym_set),
                    "scanned_count": len(obs_sym_set),
                    "missing_from_scan": miss_l,
                    "extra_in_scan": extra_l,
                    "missing_from_bars": miss_lb,
                    "extra_in_bars": extra_lb,
                    "equal_count_replacement": len(ledger_sym_set) == len(obs_sym_set) and bool(miss_l or extra_l),
                },
                unexplained_cnt=max(1, len(miss_l) + len(extra_l) + len(miss_lb) + len(extra_lb)),
            )
        obs_map = {d.symbol: d for d in observed_decisions}
        for lr in lrows:
            sym = str(lr["symbol"])
            st = str(lr["status"])
            ob = obs_map[sym]
            if st == "SIGNAL_APPROVED" and ob.action != "ENTER":
                return _fail_payload("LEDGER_SNAPSHOT_MISMATCH", f"{sym} 账本为 SIGNAL_APPROVED 但快照为 {ob.action}", obs_cnt=len(observed_decisions))
            if st == "SIGNAL_BLOCKED" and ob.action != "BLOCKED":
                return _fail_payload("LEDGER_SNAPSHOT_MISMATCH", f"{sym} 账本为 SIGNAL_BLOCKED 但快照为 {ob.action}", obs_cnt=len(observed_decisions))
            if st == "NO_SIGNAL" and ob.action != "NO_SIGNAL":
                return _fail_payload("LEDGER_SNAPSHOT_MISMATCH", f"{sym} 账本为 NO_SIGNAL 但快照为 {ob.action}", obs_cnt=len(observed_decisions))

    # 4c. P0-2 (F23): Independent exact symbol-set equality against authoritative target-date A-share union!
    # Catches additions, removals, AND equal-count replacements (e.g. swapping 600036.SH -> 601318.SH).
    universe_check: dict[str, Any] = {
        "verified": True,
        "market": market.value,
        "target_close_date": target_close_date,
        "scanned_count": len(obs_sym_set),
        "missing_from_scan": [],
        "extra_in_scan": [],
        "equal_count_replacement": False,
    }
    if market == Market.A_SHARE and cfg.markets[Market.A_SHARE].universe.dynamic_full_market:
        auth = load_authoritative_a_share_universe_for_date(
            eff_data_dir,
            target_close_date,
            static_symbols=list(cfg.markets[Market.A_SHARE].universe.all_symbols),
            check_running=False,
        )
        if not auth.get("ready"):
            return _fail_payload(
                str(auth.get("reason") or "UNIVERSE_REFRESH_PENDING"),
                str(auth.get("detail") or f"无法核验 {target_close_date} A 股权威动态池"),
                obs_cnt=len(observed_decisions),
                universe_check={
                    "verified": False,
                    "reason": auth.get("reason"),
                    "detail": auth.get("detail"),
                    "authoritative_trade_date": auth.get("trade_date"),
                    "scanned_count": len(obs_sym_set),
                },
            )
        auth_union_set = set(auth["authoritative_union"] or [])
        missing_from_scan = sorted(auth_union_set - obs_sym_set)
        extra_in_scan = sorted(obs_sym_set - auth_union_set)
        missing_from_bars = sorted(auth_union_set - bars_sym_set)
        extra_in_bars = sorted(bars_sym_set - auth_union_set)
        missing_from_ledger = sorted(auth_union_set - ledger_sym_set) if ledger_sym_set is not None else []
        extra_in_ledger = sorted(ledger_sym_set - auth_union_set) if ledger_sym_set is not None else []
        eq_swap = len(auth_union_set) == len(obs_sym_set) and bool(missing_from_scan or extra_in_scan)
        universe_check = {
            "verified": not (
                missing_from_scan
                or extra_in_scan
                or missing_from_bars
                or extra_in_bars
                or missing_from_ledger
                or extra_in_ledger
            ),
            "source": "AUTHORITATIVE_TARGET_DATE_UNION",
            "authoritative_trade_date": target_close_date,
            "authoritative_count": len(auth_union_set),
            "scanned_count": len(obs_sym_set),
            "eligible_sha256": auth.get("eligible_sha256"),
            "missing_from_scan": missing_from_scan,
            "extra_in_scan": extra_in_scan,
            "missing_from_bars": missing_from_bars,
            "extra_in_bars": extra_in_bars,
            "missing_from_ledger": missing_from_ledger,
            "extra_in_ledger": extra_in_ledger,
            "equal_count_replacement": eq_swap,
        }
        if not universe_check["verified"]:
            diff_total = (
                len(missing_from_scan)
                + len(extra_in_scan)
                + len(missing_from_bars)
                + len(extra_in_bars)
                + len(missing_from_ledger)
                + len(extra_in_ledger)
            )
            return _fail_payload(
                "UNIVERSE_SET_MISMATCH",
                (
                    f"当日权威名单并集({len(auth_union_set)})与实际扫描/复算集合({len(obs_sym_set)})存在逐代码差异: "
                    f"missing={missing_from_scan[:10]}, extra={extra_in_scan[:10]}"
                ),
                obs_cnt=len(observed_decisions),
                universe_check=universe_check,
                unexplained_cnt=max(1, diff_total),
            )

    shadow = ShadowObservationStore(shadow_db_path)
    res = shadow.verify_window_decision_parity(
        config=cfg,
        market=market,
        target_close_date=target_close_date,
        observed_decisions=observed_decisions,
        visible_bars=vis_bars,
        benchmark_bars=bm_df,
        global_equity_base=parity_ctx["global_equity_base"],
        free_cash_ccy=parity_ctx["free_cash_ccy"],
        open_symbols=set(parity_ctx["open_symbols"]),
        open_risk_base=parity_ctx["open_risk_base"],
        global_dd_ratio=parity_ctx["global_dd_ratio"],
        market_dd_ratio=parity_ctx["market_dd_ratio"],
        recovery_only=parity_ctx["recovery_only"],
        market_equity_ccy=parity_ctx.get("market_equity_ccy"),
        safe_mode_active=bool(parity_ctx.get("safe_mode_active", False)),
        kill_switch_active=bool(parity_ctx.get("kill_switch_active", False)),
        market_halt_active=bool(parity_ctx.get("market_halt_active", False)),
        expected_symbol_count=exp_sym_count,
        attempt_id=attempt_id,
        job_id=job_id,
        input_sha256=actual_sha,
        observed_source=obs_source,
        batch_id=eff_batch,
        environment=str(meta["environment"]),
        rule_version=str(meta["rule_version"]),
        config_hash=str(meta["config_hash"]),
        output_dir=output_dir,
    )
    res["universe_check"] = universe_check
    if output_dir is not None:
        (Path(output_dir) / "decision_parity.json").write_text(
            json.dumps(res, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return res
