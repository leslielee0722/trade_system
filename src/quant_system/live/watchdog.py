"""Out-of-Process Independent Watchdog, 4-Axis Health Separation & Alert Lifecycle (T06).

Observes from outside the trading loop:
- Service reachability, last successful reconcile age (>5 min => expired & blocks new risk)
- Scan gaps, disk usage, latest backup freshness, and optional TLS certificate expiry
- Separates 4 axes: service_reachable, market_data_fresh, protection_valid, notification_delivered
- Coalesces identical ongoing faults, tracks retry/ack/recovery/silence, and marks unverified external
  channels explicitly as `UNVERIFIED` until an actual delivery receipt succeeds.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
from typing import Any
import uuid

import pandas as pd
import requests

from quant_system.live.ledger import PortfolioLedger
from quant_system.live.market_clock import calendar_status
from quant_system.ops.offsite_backup import get_backup_status


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        s = str(ts).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def check_tls_cert_days(hostname: str, port: int = 443, timeout: float = 3.0) -> float | None:
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((hostname, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=hostname) as ssock:
                cert = ssock.getpeercert()
        not_after = cert.get("notAfter")
        if not not_after:
            return None
        exp = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        return round((exp - _utc_now()).total_seconds() / 86400.0, 1)
    except Exception:
        return None


class AlertLifecycleManager:
    """Coalesces identical faults, tracks first_seen/retry/ack/recovery/silence, and verifies webhook receipts."""

    def __init__(self, ledger: PortfolioLedger) -> None:
        self.ledger = ledger

    def report_fault(
        self,
        *,
        fault_key: str,
        market: str,
        symbol: str,
        alert_type: str,
        severity: str,
        title: str,
        message: str,
        webhook_url: str | None = None,
        now_dt: datetime | None = None,
    ) -> dict[str, Any]:
        now = now_dt or _utc_now()
        now_s = _iso(now)

        with self.ledger._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM alerts WHERE dedup_key = ? AND resolved = 0 ORDER BY created_at DESC LIMIT 1",
                (fault_key,),
            ).fetchone()

            if existing is not None:
                silenced = _parse_iso(existing["silenced_until"])
                occ = int(existing["occurrence_count"] or 1) + 1
                conn.execute(
                    "UPDATE alerts SET last_seen_at = ?, occurrence_count = ?, message = ? WHERE alert_id = ?",
                    (now_s, occ, message, existing["alert_id"]),
                )
                return {
                    "alert_id": str(existing["alert_id"]),
                    "coalesced": True,
                    "occurrence_count": occ,
                    "silenced": bool(silenced and silenced > now),
                    "delivery_status": "VERIFIED" if int(existing["delivery_verified"] or 0) else "UNVERIFIED",
                }

        delivery_verified = False
        retry_count = 0
        delivered_channels: list[str] = []
        if webhook_url:
            for attempt in range(2):
                retry_count = attempt
                try:
                    r = requests.post(
                        webhook_url,
                        json={"fault_key": fault_key, "severity": severity, "title": title, "message": message, "time_utc": now_s},
                        timeout=3.0,
                    )
                    if 200 <= r.status_code < 300:
                        delivery_verified = True
                        delivered_channels.append("webhook_verified")
                        break
                except Exception:
                    continue

        alert_id = f"ALT-{uuid.uuid4().hex[:10].upper()}"
        with self.ledger._connect() as conn:
            conn.execute(
                """
                INSERT INTO alerts (
                    alert_id, dedup_key, created_at, market, symbol, alert_type, severity,
                    title, message, detail_json, delivered_channels, acknowledged, resolved,
                    first_seen_at, last_seen_at, occurrence_count, retry_count, delivery_verified
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, 1, ?, ?)
                """,
                (
                    alert_id, fault_key, now_s, market, symbol, alert_type, severity,
                    title, message, json.dumps({"fault_key": fault_key}), json.dumps(delivered_channels),
                    now_s, now_s, retry_count, int(delivery_verified),
                ),
            )
        return {
            "alert_id": alert_id,
            "coalesced": False,
            "occurrence_count": 1,
            "retry_count": retry_count,
            "delivery_verified": delivery_verified,
            "delivery_status": "VERIFIED" if delivery_verified else "UNVERIFIED",
        }

    def silence_fault(self, alert_id: str, *, minutes: int = 60, now_dt: datetime | None = None) -> str:
        until = _iso((now_dt or _utc_now()) + timedelta(minutes=minutes))
        with self.ledger._connect() as conn:
            conn.execute("UPDATE alerts SET silenced_until = ? WHERE alert_id = ?", (until, alert_id))
        return until

    def record_recovery(
        self,
        *,
        fault_key: str,
        webhook_url: str | None = None,
        now_dt: datetime | None = None,
        resolved_by_run_id: str | None = None,
    ) -> dict[str, Any] | None:
        now = now_dt or _utc_now()
        now_s = _iso(now)
        with self.ledger._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM alerts WHERE dedup_key = ? AND resolved = 0 ORDER BY created_at DESC LIMIT 1",
                (fault_key,),
            ).fetchone()
            if existing is None:
                return None
            first_s = str(existing["first_seen_at"] or existing["created_at"] or now_s)
            first_dt = _parse_iso(first_s)
            orig_latency = round(max(0.0, (now - first_dt).total_seconds()), 1) if first_dt is not None else 0.0
            try:
                det = json.loads(existing["detail_json"] or "{}")
            except Exception:
                det = {}
            det["original_first_seen_at"] = first_s
            det["original_latency_seconds"] = orig_latency
            if resolved_by_run_id:
                det["resolved_by_run_id"] = resolved_by_run_id
            conn.execute(
                "UPDATE alerts SET resolved = 1, resolved_at = ?, recovered_at = ?, detail_json = ? WHERE alert_id = ?",
                (now_s, now_s, json.dumps(det, ensure_ascii=False), existing["alert_id"]),
            )
        delivered = False
        if webhook_url:
            try:
                r = requests.post(
                    webhook_url,
                    json={
                        "fault_key": fault_key,
                        "event": "RECOVERED",
                        "recovered_at": now_s,
                        "original_latency_seconds": orig_latency,
                        "resolved_by_run_id": resolved_by_run_id,
                    },
                    timeout=3.0,
                )
                delivered = 200 <= r.status_code < 300
            except Exception:
                delivered = False
        return {
            "alert_id": str(existing["alert_id"]),
            "fault_key": fault_key,
            "first_seen_at": first_s,
            "recovered_at": now_s,
            "original_latency_seconds": orig_latency,
            "resolved_by_run_id": resolved_by_run_id,
            "recovery_notified": delivered,
        }


class ExternalWatchdog:
    """Independent observer checking service, data freshness, 5-min protection TTL, backups & disk."""

    def __init__(
        self,
        ledger: PortfolioLedger,
        *,
        health_url: str | None = None,
        backup_dir: Path | None = None,
        protection_max_age_seconds: float = 300.0,
        backup_max_age_hours: float = 36.0,
        disk_warn_pct: float = 85.0,
        tls_host: str | None = None,
    ) -> None:
        self.ledger = ledger
        self.health_url = health_url
        self.backup_dir = backup_dir
        self.protection_max_age_seconds = protection_max_age_seconds
        self.backup_max_age_hours = backup_max_age_hours
        self.disk_warn_pct = disk_warn_pct
        self.tls_host = tls_host
        self.alerts = AlertLifecycleManager(ledger)

    def _backup_health(self, now: datetime) -> tuple[float | None, str]:
        configured = os.environ.get("QUANT_BACKUP_DIR")
        directory = self.backup_dir or (Path(configured) if configured else None)
        if directory is None:
            return None, "NOT_MONITORED"
        if (configured and directory == Path(configured)) or (directory / "bundle_manifest.json").exists():
            info = get_backup_status(directory, now_dt=now, verify_checksum=True)
            entry = info["latest_bundle"] or {}
            age = info["age_hours"]
            if not info["encrypted_file_present"]:
                return age, "MISSING_BUNDLE"
            if not info["checksum_ok"]:
                return age, "CHECKSUM_MISMATCH"
            if not info["fresh"]:
                return age, "STALE_OR_FUTURE"
            if (self.ledger.db_path.parent / "credit_paper/data/state.json").is_file() and not entry.get("credit_paper_included"):
                return age, "MISSING_CREDIT_ACCOUNT"
            jobs = self.ledger.list_worker_job_runs(job_name="daily_encrypted_backup", limit=1)
            if jobs and jobs[0]["status"] == "FAILED":
                return age, "JOB_FAILED"
            if entry.get("offsite_status") == "OFFSITE_SYNC_FAILED":
                return age, "OFFSITE_SYNC_FAILED"
            return age, "OK"
        # Explicit legacy SQLite directories must not treat WAL or temporary files as snapshots.
        try:
            stamp = max(
                (p.stat().st_mtime for p in directory.glob("*.db*")
                 if p.name.endswith((".db", ".db.enc")) and not p.is_symlink()
                 and p.is_file() and p.stat().st_size > 0),
                default=None,
            )
        except OSError:
            stamp = None
        if stamp is None:
            return None, "MISSING_SNAPSHOT"
        age = (now - datetime.fromtimestamp(stamp, timezone.utc)).total_seconds() / 3600
        return age, "OK" if 0 <= age <= self.backup_max_age_hours else "STALE_OR_FUTURE"

    def inspect(
        self,
        *,
        now_dt: datetime | None = None,
        webhook_url: str | None = None,
        enforce_block_on_stale_protection: bool = True,
        record_operational_alerts: bool = False,
    ) -> dict[str, Any]:
        now = now_dt or _utc_now()
        now_s = _iso(now)

        # 1. Service reachability
        service_reachable: bool | None = None
        if self.health_url:
            try:
                r = requests.get(self.health_url, timeout=3.0)
                service_reachable = r.status_code == 200
            except Exception:
                service_reachable = False

        # 2. Protection validity (strict 5-minute TTL!)
        rec = self.ledger.get_last_reconcile_report()
        prot_valid = False
        prot_reason = "NEVER_RUN"
        prot_age: float | None = None
        if rec and rec.get("status") == "MATCHED":
            chk = _parse_iso(rec.get("checked_at"))
            if chk is not None:
                prot_age = (now - chk).total_seconds()
                if 0 <= prot_age <= self.protection_max_age_seconds:
                    prot_valid = True
                    prot_reason = "FRESH_MATCHED"
                else:
                    prot_reason = f"EXPIRED ({prot_age:.0f}s > {self.protection_max_age_seconds:.0f}s)"
            else:
                prot_reason = "INVALID_TIMESTAMP"
        elif rec:
            prot_reason = str(rec.get("status"))

        blocks_new_risk = not prot_valid
        if blocks_new_risk and enforce_block_on_stale_protection:
            # Automatically disable auto-trading & record coalesced fault without clearing safety locks
            self.ledger.save_okx_auto_config({"enabled": False})
            self.alerts.report_fault(
                fault_key="WATCHDOG:PROTECTION_STALE",
                market="GLOBAL",
                symbol="PROTECTION",
                alert_type="WATCHDOG_PROTECTION_STALE",
                severity="CRITICAL",
                title="保护监控过期或异常 — 已阻断新增风险",
                message=f"对账/保护状态: `{prot_reason}`（上限 {self.protection_max_age_seconds:.0f}s），自动交易已关闭。",
                webhook_url=webhook_url,
                now_dt=now,
            )
        elif prot_valid:
            self.alerts.record_recovery(fault_key="WATCHDOG:PROTECTION_STALE", webhook_url=webhook_url, now_dt=now)

        # 3. Scan coverage / market data freshness
        # The worker also imports this module for AlertLifecycleManager.
        from quant_system.live.worker import evaluate_calendar_scan_obligations

        enabled = self.ledger.config.enabled_markets_list()
        due = evaluate_calendar_scan_obligations(self.ledger, enabled, now_utc=now)
        current = due["markets"]
        coverage_verified = bool(enabled) and due["coverage_verified"] and set(current) == set(enabled)
        market_data_fresh = coverage_verified and not due["gaps"] and all(
            m["obligation_state"] == "COMPLETE" for m in current.values()
        )
        # Keep old incomplete jobs visible even after the next session succeeds.
        unfinished_cnt = None
        historical = None
        if coverage_verified:
            with self.ledger._connect() as conn:
                unfinished = [
                    dict(row) for row in conn.execute(
                        "SELECT market, target_close_date, status FROM scan_jobs "
                        "WHERE status != 'COMPLETED' OR is_complete_coverage != 1 "
                        "ORDER BY target_close_date DESC, market"
                    ) if row["market"] in current
                ]
            unfinished_cnt = len(unfinished)
            historical = [
                j for j in unfinished
                if j["target_close_date"] < (current[j["market"]].get("expected_close_date") or "")
            ]

        # 4. Disk & backup freshness
        disk_usage = shutil.disk_usage(self.ledger.db_path.parent)
        # Match df's denominator, excluding blocks reserved for the host administrator.
        disk_pct = round(disk_usage.used / max(disk_usage.used + disk_usage.free, 1) * 100.0, 2)
        backup_age_hours, backup_status = self._backup_health(now)
        if record_operational_alerts:
            checks = [("DISK", disk_pct >= self.disk_warn_pct, "交易系统磁盘空间不足",
                       f"已使用 {disk_pct}%，剩余 {disk_usage.free / 2**30:.1f} GiB")]
            if backup_status != "NOT_MONITORED":
                checks.append(("BACKUP", backup_status != "OK", "账本备份巡检异常", backup_status))
            if enabled and (market_data_fresh or not coverage_verified or due["gaps"]):
                checks.append(("SCAN_COVERAGE", not market_data_fresh, "当前市场扫描未完成",
                               "、".join(due["gaps"]) or "扫描覆盖暂无法核实"))
            for kind, failed, title, message in checks:
                key = f"WATCHDOG:{kind}"
                if failed:
                    self.alerts.report_fault(
                        fault_key=key, market="GLOBAL", symbol=kind, alert_type=f"WATCHDOG_{kind}",
                        severity="HIGH", title=title, message=message, now_dt=now, webhook_url=webhook_url,
                    )
                else:
                    self.alerts.record_recovery(fault_key=key, now_dt=now, webhook_url=webhook_url)

        # 5. Notification channel verification status (explicitly UNVERIFIED unless receipt confirmed!)
        wh_cfg = self.ledger.get_webhook_config()
        notif_status = "DISABLED"
        if webhook_url:
            notif_status = "CONFIGURED_LOCAL_RECEIVER"
        elif wh_cfg.get("enabled"):
            notif_status = "UNVERIFIED_EXTERNAL"

        tls_days = check_tls_cert_days(self.tls_host) if self.tls_host else None

        # 6. P0-2 Exchange calendar coverage & expiry early warning (<= 14 days remaining or out-of-bounds)
        cal_statuses: dict[str, dict[str, Any]] = {}
        cal_warning = False
        now_ts = pd.Timestamp(now)
        for m_enum, mc in self.ledger.config.markets.items():
            if not mc.enabled:
                continue
            cs = calendar_status(m_enum, now_ts, warn_days=14)
            cal_statuses[m_enum.value] = cs
            if (not cs.get("covered", True)) or cs.get("expiring_soon", False):
                cal_warning = True
                self.alerts.report_fault(
                    fault_key=f"WATCHDOG:CALENDAR_EXPIRING:{m_enum.value}",
                    market=m_enum.value,
                    symbol=mc.benchmark or m_enum.value,
                    alert_type="WATCHDOG_CALENDAR_EXPIRING",
                    severity="WARNING",
                    title=f"{m_enum.value} 交易所日历即将到期或已越界",
                    message=(
                        f"市场 `{m_enum.value}` 最后可信交易日 `{cs.get('last_trusted_date')}`，"
                        f"剩余 `{cs.get('days_remaining')}` 天，covered=`{cs.get('covered')}`；请及时核实并更新权威日历。"
                    ),
                    webhook_url=webhook_url,
                    now_dt=now,
                )

        # 7. P0-3 Shadow snapshot & parity writeback monitoring (supports active FORMAL_SHADOW batch)
        shadow_parity_mon: dict[str, Any] = {
            "active_batch_id": None,
            "missing_snapshot_windows": [],
            "failed_verify_windows": [],
            "unverified_windows": [],
            "parity_warning": False,
        }
        try:
            import sqlite3 as _sq
            from quant_system.live.shadow_runner import ShadowObservationStore, make_batch_id

            s_db = self.ledger.db_path.parent / "shadow_ledger.db"
            s_root = self.ledger.db_path.parent / "shadow_snapshots"
            if s_db.exists():
                env_s = self.ledger.config.system.environment
                rv_s = self.ledger.config.framework.rule_version
                ch_s = self.ledger.config.config_hash()
                formal_b = ShadowObservationStore.get_active_formal_batch_readonly(
                    s_db, environment=env_s, rule_version=rv_s, config_hash=ch_s
                )
                ver_b_id = make_batch_id(env_s, rv_s, ch_s)
                b_id = str(formal_b["batch_id"]) if formal_b is not None else ver_b_id
                shadow_parity_mon["active_batch_id"] = b_id
                safe_b = b_id.replace(":", "_")
                safe_ver = ver_b_id.replace(":", "_")
                en_m = {m.value for m, mc in self.ledger.config.markets.items() if mc.enabled}
                sconn = _sq.connect(f"file:{s_db.resolve()}?mode=ro", uri=True)
                sconn.row_factory = _sq.Row
                try:
                    wrows = sconn.execute(
                        """
                        SELECT market, target_close_date, decision_diff_verified, replay_diffs_count
                        FROM shadow_windows
                        WHERE batch_id = ? AND (on_time = 1 OR delayed_recovered = 1)
                        """,
                        (b_id,),
                    ).fetchall()
                finally:
                    sconn.close()
                for wr in wrows:
                    mk = str(wr["market"])
                    if mk not in en_m:
                        continue
                    dt_s = str(wr["target_close_date"])
                    has_snap = False
                    for sb in {safe_b, safe_ver}:
                        wdir = s_root / sb / mk / dt_s
                        if (wdir / "snapshot_meta.json").exists() or (
                            wdir.exists() and any((p / "snapshot_meta.json").exists() for p in wdir.iterdir() if p.is_dir())
                        ):
                            has_snap = True
                            break
                    if not has_snap:
                        shadow_parity_mon["missing_snapshot_windows"].append(f"{mk}:{dt_s}")
                    if int(wr["replay_diffs_count"] or 0) > 0:
                        shadow_parity_mon["failed_verify_windows"].append(f"{mk}:{dt_s}")
                    elif int(wr["decision_diff_verified"] or 0) == 0:
                        shadow_parity_mon["unverified_windows"].append(f"{mk}:{dt_s}")
                if shadow_parity_mon["missing_snapshot_windows"] or shadow_parity_mon["failed_verify_windows"]:
                    shadow_parity_mon["parity_warning"] = True
                    self.alerts.report_fault(
                        fault_key="WATCHDOG:PARITY_MISSING_OR_FAILED",
                        market="GLOBAL",
                        symbol="SHADOW_PARITY",
                        alert_type="WATCHDOG_PARITY_MISSING_OR_FAILED",
                        severity="WARNING",
                        title="影子快照缺失或独立复算失败",
                        message=(
                            f"缺失快照={shadow_parity_mon['missing_snapshot_windows']}，"
                            f"复算差异={shadow_parity_mon['failed_verify_windows']}。"
                        ),
                        webhook_url=webhook_url,
                        now_dt=now,
                    )
        except Exception:
            pass

        # 8. P0-1 G1 decision_parity.json 30-day expiry warning (<= 5 days remaining or expired, NEVER auto-renews)
        evidence_expiry: dict[str, Any] = {
            "exists": False,
            "verified_at_utc": None,
            "expires_at_utc": None,
            "days_remaining": None,
            "expiring_soon": False,
            "expired": False,
            "auto_renewal_forbidden": True,
        }
        try:
            ev_path = Path(self.ledger.config.system.reports_dir) / "evidence" / "decision_parity.json"
            if ev_path.exists():
                evidence_expiry["exists"] = True
                ev_obj = json.loads(ev_path.read_text(encoding="utf-8"))
                v_ts = ev_obj.get("verified_at_utc") or ev_obj.get("generated_at_utc")
                if v_ts:
                    v_dt = _parse_iso(str(v_ts))
                    if v_dt is not None:
                        exp_dt = v_dt + timedelta(days=30)
                        if ev_obj.get("expires_at_utc"):
                            ex2 = _parse_iso(str(ev_obj["expires_at_utc"]))
                            if ex2 is not None:
                                exp_dt = min(exp_dt, ex2)
                        rem_d = round((exp_dt - now).total_seconds() / 86400.0, 2)
                        evidence_expiry.update(
                            {
                                "verified_at_utc": _iso(v_dt),
                                "expires_at_utc": _iso(exp_dt),
                                "days_remaining": rem_d,
                                "expiring_soon": rem_d <= 5.0,
                                "expired": rem_d < 0.0,
                            }
                        )
                        if rem_d <= 5.0:
                            self.alerts.report_fault(
                                fault_key="WATCHDOG:EVIDENCE_EXPIRING",
                                market="GLOBAL",
                                symbol="G1_EVIDENCE",
                                alert_type="WATCHDOG_EVIDENCE_EXPIRING",
                                severity="WARNING" if rem_d >= 0.0 else "CRITICAL",
                                title="G1 决策一致性证据即将到期或已过期（禁止自动续期）",
                                message=f"decision_parity.json 有效期至 `{_iso(exp_dt)}`（剩余 `{rem_d}` 天），请在新窗口复核并人工续期。",
                                webhook_url=webhook_url,
                                now_dt=now,
                            )
        except Exception:
            pass

        return {
            "checked_at": now_s,
            "axes": {
                "service_reachable": service_reachable,
                "market_data_fresh": market_data_fresh,
                "protection_valid": prot_valid,
                "notification_delivered": notif_status,
            },
            "protection": {
                "valid": prot_valid,
                "reason": prot_reason,
                "age_seconds": round(prot_age, 1) if prot_age is not None else None,
                "blocks_new_risk": blocks_new_risk,
            },
            "scan_unfinished_count": unfinished_cnt,
            "scan_current": current,
            "scan_gaps": due["gaps"],
            "scan_coverage_verified": coverage_verified,
            "scan_history_incomplete_count": len(historical) if historical is not None else None,
            "scan_history_incomplete_recent": historical[:10] if historical is not None else None,
            "calendar_coverage": cal_statuses,
            "calendar_warning": cal_warning,
            "shadow_parity": shadow_parity_mon,
            "evidence_expiry": evidence_expiry,
            "evidence_expiry_warning": bool(evidence_expiry["expiring_soon"] or evidence_expiry["expired"]),
            "disk_used_pct": disk_pct,
            "disk_warning": disk_pct >= self.disk_warn_pct,
            "backup_age_hours": round(backup_age_hours, 2) if backup_age_hours is not None else None,
            "backup_status": backup_status,
            "backup_stale": None if backup_status == "NOT_MONITORED" else (
                backup_age_hours is None or backup_status in {"STALE_OR_FUTURE", "MISSING_BUNDLE", "MISSING_SNAPSHOT"}
            ),
            "tls_days_remaining": tls_days,
        }
