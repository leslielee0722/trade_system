"""Strictly Read-Only Readiness Evidence Loader (T18).

Shared identically by FastAPI `GET /api/readiness/report` and CLI `qsys readiness-report`.
Guarantees:
- ZERO database creation, ZERO schema migration, ZERO config mutation, ZERO trading/alert side effects.
- Every gate input is backed by verifiable files or read-only SQLite rows (never hardcoded True).
- Explicit commit / rule_version / config_hash / observation batch binding and expiry checks.
- Independent legacy open-issues checklist (never infers cleared purely from safe_mode/pending_exits).
- Disabled markets yield `NOT_APPLICABLE`; empty enabled-market set rejects overall acceptance.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any

import pandas as pd

from quant_system.core.config import AppConfig
from quant_system.core.models import Market
from quant_system.live.market_clock import calendar_status
from quant_system.live.shadow_runner import ShadowObservationStore


def _utc_now(as_of_utc: str | None = None) -> datetime:
    if as_of_utc:
        return pd.Timestamp(as_of_utc).tz_convert("UTC").to_pydatetime() if pd.Timestamp(as_of_utc).tzinfo else pd.Timestamp(as_of_utc, tz="UTC").to_pydatetime()
    return datetime.now(timezone.utc)


def _open_sqlite_ro(path: Path) -> sqlite3.Connection | None:
    if not path.exists() or not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _read_json_safe(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.exists() or not path.is_file():
        return None, f"missing:{path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None, f"corrupt_non_object:{path}"
        return data, None
    except Exception as exc:
        return None, f"corrupt_json:{path} ({type(exc).__name__})"


def _strict_bool(val: Any) -> bool:
    """T38: Accept ONLY genuine JSON boolean True. Rejects 'false', 'true', '1', 1, None, etc."""
    return isinstance(val, bool) and val is True


def _is_pseudo_bool(val: Any) -> bool:
    """Detect non-boolean truthy/string values masquerading as booleans (e.g. 'false', '0', 'true', 1)."""
    return val is not None and not isinstance(val, bool)


def _validate_timestamp(
    ts_iso: str | None,
    *,
    now: datetime,
    max_age_days: int,
    max_future_minutes: float = 5.0,
) -> tuple[bool, str]:
    """T38: Reject missing, unparseable, expired, OR future timestamps (> now + 5 min)."""
    if not ts_iso or not isinstance(ts_iso, str):
        return False, "MISSING_TIMESTAMP"
    try:
        dt = pd.Timestamp(ts_iso)
        dt_utc = dt.tz_convert("UTC") if dt.tzinfo else dt.tz_localize("UTC")
        delta_sec = (pd.Timestamp(now) - dt_utc).total_seconds()
        if delta_sec < -(max_future_minutes * 60.0):
            return False, "FUTURE_TIMESTAMP"
        if (delta_sec / 86400.0) > max_age_days:
            return False, "EXPIRED"
        return True, "OK"
    except Exception:
        return False, "INVALID_TIMESTAMP"


def _is_expired(ts_iso: str | None, *, now: datetime, max_age_days: int) -> bool:
    ok, _ = _validate_timestamp(ts_iso, now=now, max_age_days=max_age_days)
    return not ok


def validate_controlled_g1_evidence(
    cfg: AppConfig,
    *,
    reports_dir: str | Path | None = None,
    evidence_dir: str | Path | None = None,
    as_of_utc: str | None = None,
    max_evidence_age_days: int = 30,
) -> dict[str, Any]:
    """F22: Single shared strictly read-only validator for controlled `reports/evidence/decision_parity.json`.

    Used identically by `load_readiness_evidence`, `GET /api/shadow/report`, `forward-review`, and CLI.
    Explicitly distinguishes `MISSING`, `CORRUPT`, `EXPIRED`, `FUTURE_TIMESTAMP`, `VERSION_MISMATCH`,
    `INVALID_CONTENT`, and `OK`. Never creates files or auto-renews expired evidence.
    """
    now = _utc_now(as_of_utc)
    r_dir = Path(reports_dir) if reports_dir is not None else Path(cfg.system.reports_dir)
    e_dir = Path(evidence_dir) if evidence_dir is not None else (r_dir / "evidence")
    p = e_dir / "decision_parity.json"
    rule_version = cfg.framework.rule_version
    config_hash = cfg.config_hash()
    enabled_markets = sorted(m.value for m, mc in cfg.markets.items() if mc.enabled)

    base_out: dict[str, Any] = {
        "status": "MISSING",
        "valid": False,
        "sha256": None,
        "verified_at_utc": None,
        "expires_at_utc": None,
        "days_remaining": None,
        "expiring_soon": False,
        "expired": False,
        "ttl_days": int(max_evidence_age_days),
        "auto_renewal_forbidden": True,
        "reason": f"受控目录缺少 G1 证据文件 {p.name}",
        "path": str(p),
        "data": None,
    }
    if not p.exists() or not p.is_file():
        return base_out

    try:
        raw_bytes = p.read_bytes()
        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        data = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(data, dict):
            return {
                **base_out,
                "status": "CORRUPT",
                "sha256": sha256_hex,
                "reason": f"受控 G1 证据文件非 JSON 对象（损坏或不可读）: {p.name}",
            }
    except Exception as exc:
        return {
            **base_out,
            "status": "CORRUPT",
            "reason": f"受控 G1 证据文件损坏或不可读 ({type(exc).__name__}): {p.name}",
        }

    base_out["sha256"] = sha256_hex
    base_out["data"] = data

    ts = data.get("verified_at_utc") or data.get("generated_at_utc") or data.get("captured_at_utc")
    ts_ok, ts_err = _validate_timestamp(ts, now=now, max_age_days=max_evidence_age_days)
    if ts:
        try:
            _v_dt = pd.Timestamp(str(ts))
            _v_utc = _v_dt.tz_convert("UTC") if _v_dt.tzinfo else _v_dt.tz_localize("UTC")
            _exp_utc = _v_utc + pd.Timedelta(days=int(max_evidence_age_days))
            if data.get("expires_at_utc"):
                _ex_dt = pd.Timestamp(str(data["expires_at_utc"]))
                _ex_utc = _ex_dt.tz_convert("UTC") if _ex_dt.tzinfo else _ex_dt.tz_localize("UTC")
                _exp_utc = min(_exp_utc, _ex_utc)
            _rem_days = round((_exp_utc - pd.Timestamp(now)).total_seconds() / 86400.0, 2)
            base_out.update(
                {
                    "verified_at_utc": _v_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "expires_at_utc": _exp_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "days_remaining": _rem_days,
                    "expiring_soon": _rem_days <= 5.0,
                    "expired": _rem_days < 0.0,
                }
            )
        except Exception:
            pass

    if not ts_ok:
        if ts_err == "FUTURE_TIMESTAMP":
            return {
                **base_out,
                "status": "FUTURE_TIMESTAMP",
                "reason": f"受控 G1 证据时间戳晚于当前时间 (>5分钟): {p.name}",
            }
        return {
            **base_out,
            "status": "EXPIRED",
            "expired": True,
            "reason": f"受控 G1 证据时间戳缺失或已过期 (> {max_evidence_age_days} 天，禁止自动续期): {p.name}",
        }

    exp_explicit = data.get("expires_at_utc")
    if exp_explicit:
        try:
            exp_dt = pd.Timestamp(str(exp_explicit))
            exp_utc = exp_dt.tz_convert("UTC") if exp_dt.tzinfo else exp_dt.tz_localize("UTC")
            if pd.Timestamp(now) > exp_utc:
                return {
                    **base_out,
                    "status": "EXPIRED",
                    "expired": True,
                    "reason": f"受控 G1 证据已超过显式有效期 {exp_explicit}（禁止自动续期）: {p.name}",
                }
        except Exception:
            return {
                **base_out,
                "status": "EXPIRED",
                "expired": True,
                "reason": f"受控 G1 证据 expires_at_utc 格式非法: {p.name}",
            }

    ev_rv = str(data.get("rule_version", ""))
    ev_ch = str(data.get("config_hash", ""))
    if ev_rv != rule_version or ev_ch != config_hash:
        return {
            **base_out,
            "status": "VERSION_MISMATCH",
            "reason": f"受控 G1 证据版本不匹配 ({ev_rv}/{ev_ch} != {rule_version}/{config_hash}): {p.name}",
        }

    dec_verified_raw = data.get("verified")
    dec_err_parts: list[str] = []
    if not enabled_markets:
        dec_err_parts.append("启用市场列表为空")
    elif _is_pseudo_bool(dec_verified_raw):
        dec_err_parts.append(f"决策比对字段类型非法 (verified={dec_verified_raw!r})")
    elif not _strict_bool(dec_verified_raw):
        dec_err_parts.append("决策一致性比对未通过 (verified!=true)")
    else:
        raw_mkts = data.get("markets")
        per_market_entries: dict[str, dict[str, Any]] = {}
        if isinstance(raw_mkts, dict) and raw_mkts:
            for mk, mv in raw_mkts.items():
                if isinstance(mv, dict):
                    per_market_entries[str(mk)] = mv
        elif isinstance(data.get("market"), str) and data.get("market"):
            per_market_entries[str(data["market"])] = data

        missing_mkts = [m for m in enabled_markets if m not in per_market_entries]
        if missing_mkts:
            dec_err_parts.append(f"决策一致性证据缺少启用市场: {', '.join(missing_mkts)}")
        else:
            for m in enabled_markets:
                me = per_market_entries[m]
                if not _strict_bool(me.get("verified")):
                    dec_err_parts.append(f"{m} 决策一致性未通过")
                    continue
                if str(me.get("observed_source", data.get("observed_source", ""))) != "LIVE_SCANNER_COMMITTED":
                    dec_err_parts.append(f"{m} 观测来源非真实扫描器提交 (observed_source 非 LIVE_SCANNER_COMMITTED)")
                if not str(me.get("attempt_id", data.get("attempt_id", ""))).strip():
                    dec_err_parts.append(f"{m} 缺少任务尝试号 attempt_id")
                if len(str(me.get("input_sha256", data.get("input_sha256", ""))).strip()) < 16:
                    dec_err_parts.append(f"{m} 缺少冻结输入摘要 input_sha256")
                if me.get("proxy_contaminated") is True or me.get("contract_source_verified") is False:
                    dec_err_parts.append(f"{m} 使用了股票/期货代理行情或合约来源未核实，禁止计作合约 G1 证据")
                if me.get("clock_consistent") is False:
                    dec_err_parts.append(f"{m} 扫描时钟与合约收盘边界不一致，禁止计作合约 G1 证据")
                if me.get("upstream_universe_verified") is False:
                    dec_err_parts.append(f"{m} 上游名单分页或截面交易日校验未通过")
                exp_r = me.get("expected_rows")
                obs_r = me.get("observed_rows")
                cmp_r = me.get("compared_rows")
                mis_r = me.get("missing_rows", 0)
                unexp = me.get("unexplained_mismatches")
                for fname, val in (
                    ("expected_rows", exp_r),
                    ("observed_rows", obs_r),
                    ("compared_rows", cmp_r),
                    ("missing_rows", mis_r),
                    ("unexplained_mismatches", unexp),
                ):
                    if not isinstance(val, int) or isinstance(val, bool):
                        dec_err_parts.append(f"{m} 字段 {fname} 类型非法")
                        break
                else:
                    if exp_r <= 0 or obs_r != exp_r or cmp_r != exp_r or mis_r != 0 or unexp != 0:
                        dec_err_parts.append(
                            f"{m} 样本或比对未对齐 (expected={exp_r}, observed={obs_r}, compared={cmp_r}, missing={mis_r}, diffs={unexp})"
                        )

    if dec_err_parts:
        return {
            **base_out,
            "status": "INVALID_CONTENT",
            "reason": "; ".join(dec_err_parts),
        }

    return {
        **base_out,
        "status": "OK",
        "valid": True,
        "reason": "",
    }


def load_readiness_evidence(
    cfg: AppConfig,
    *,
    data_dir: str | Path | None = None,
    reports_dir: str | Path | None = None,
    evidence_dir: str | Path | None = None,
    deployment_commit: str | None = None,
    as_of_utc: str | None = None,
    max_evidence_age_days: int = 30,
) -> dict[str, Any]:
    """Load all readiness inputs strictly read-only from disk without creating or migrating any DB."""
    now = _utc_now(as_of_utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    d_dir = Path(data_dir) if data_dir is not None else Path(cfg.system.data_dir)
    r_dir = Path(reports_dir) if reports_dir is not None else Path(cfg.system.reports_dir)
    e_dir = Path(evidence_dir) if evidence_dir is not None else (r_dir / "evidence")

    rule_version = cfg.framework.rule_version
    config_hash = cfg.config_hash()
    environment = cfg.system.environment
    enabled_markets = sorted(m.value for m, mc in cfg.markets.items() if mc.enabled)
    disabled_markets = sorted(m.value for m, mc in cfg.markets.items() if not mc.enabled)

    ledger_path = d_dir / "ledger.db"
    shadow_path = d_dir / "shadow_ledger.db"
    missing_evidence: list[str] = []
    corrupt_evidence: list[str] = []
    stale_evidence: list[str] = []

    # 1. Strictly read-only inspection of ledger.db (NEVER creates or migrates!)
    ledger_exists = ledger_path.exists() and ledger_path.is_file()
    ledger_corrupt = False
    auto_enabled: bool | None = None
    open_discrepancies_count: int | None = None
    pending_exits_count = 0
    safe_mode_active = False
    pending_adjustments: list[dict[str, Any]] = []
    alert_delivery_verified_db = False

    if not ledger_exists:
        missing_evidence.append(str(ledger_path))
    else:
        conn = _open_sqlite_ro(ledger_path)
        if conn is None:
            ledger_corrupt = True
            corrupt_evidence.append(str(ledger_path))
        else:
            try:
                tables = {
                    str(r[0])
                    for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "app_kv" in tables:
                    kv = {
                        str(r[0]): str(r[1])
                        for r in conn.execute("SELECT key, value_json FROM app_kv").fetchall()
                    }
                    auto_cfg = json.loads(kv.get("okx_auto") or kv.get("okx_auto_config") or "{}")
                    auto_enabled = bool(auto_cfg.get("enabled", False))
                    safe_cfg = json.loads(kv.get("safe_mode") or "{}")
                    safe_mode_active = bool(safe_cfg.get("safe_mode", False))
                    wh_cfg = json.loads(kv.get("webhook_config") or "{}")
                    if wh_cfg.get("enabled") and wh_cfg.get("delivery_verified"):
                        alert_delivery_verified_db = True
                if "positions" in tables:
                    pending_exits_count = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM positions WHERE status='OPEN' AND pending_exit IS NOT NULL AND TRIM(pending_exit) != ''"
                        ).fetchone()[0]
                    )
                if "reconciliation_discrepancies" in tables:
                    open_discrepancies_count = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM reconciliation_discrepancies WHERE status='OPEN'"
                        ).fetchone()[0]
                    )
                else:
                    open_discrepancies_count = 0
                if "ledger_adjustments" in tables:
                    pending_adjustments = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT adjustment_id, position_id, symbol, status, reason FROM ledger_adjustments WHERE status = 'PENDING_VERIFICATION'"
                        ).fetchall()
                    ]
                if "alerts" in tables:
                    cols = {
                        str(r[1])
                        for r in conn.execute("PRAGMA table_info(alerts)").fetchall()
                    }
                    if "delivery_verified" in cols:
                        dv_cnt = int(
                            conn.execute(
                                "SELECT COUNT(*) FROM alerts WHERE delivery_verified = 1"
                            ).fetchone()[0]
                        )
                        if dv_cnt > 0:
                            alert_delivery_verified_db = True
            except Exception as exc:
                ledger_corrupt = True
                corrupt_evidence.append(f"{ledger_path}:{type(exc).__name__}")
            finally:
                conn.close()

    # 2. Strictly read-only inspection of controlled G1 evidence + shadow_ledger.db (F22 unified path!)
    g1_ev = validate_controlled_g1_evidence(
        cfg,
        reports_dir=r_dir,
        evidence_dir=e_dir,
        as_of_utc=now_iso,
        max_evidence_age_days=max_evidence_age_days,
    )
    actual_g1_sha256: str | None = g1_ev.get("sha256")

    shadow_db_independent = shadow_path.resolve() != ledger_path.resolve()
    shadow_report = ShadowObservationStore.inspect_readonly(
        shadow_path,
        enabled_markets=enabled_markets,
        disabled_markets=disabled_markets,
        environment=environment,
        rule_version=rule_version,
        config_hash=config_hash,
        as_of_utc=now_iso,
        ledger_db_path=ledger_path,
        expected_g1_evidence_sha256=actual_g1_sha256,
        controlled_g1_evidence=g1_ev,
    )
    if not shadow_report.get("db_exists"):
        missing_evidence.append(str(shadow_path))
    elif shadow_report.get("db_corrupt"):
        corrupt_evidence.append(str(shadow_path))

    # 3. Calendar coverage for enabled markets (live verified check, never hardcoded True)
    clock_statuses: dict[str, dict[str, Any]] = {}
    clock_ok = bool(enabled_markets)
    now_ts = pd.Timestamp(now)
    for m_str in enabled_markets:
        cs = calendar_status(Market(m_str), now_ts)
        clock_statuses[m_str] = cs
        if not cs.get("covered", False):
            clock_ok = False

    # 4. Verifiable JSON evidence artifacts under `evidence_dir` (and fallback controlled locations)
    def _load_bound_evidence(filename: str, *, require_config_match: bool = False, require_commit_match: bool = False) -> dict[str, Any]:
        p = e_dir / filename
        data, err = _read_json_safe(p)
        if err:
            if err.startswith("missing:"):
                missing_evidence.append(str(p))
                return {"status": "MISSING", "path": str(p), "reason": f"缺少证据文件 {p.name}", "data": None}
            corrupt_evidence.append(str(p))
            return {"status": "CORRUPT", "path": str(p), "reason": f"证据文件损坏 {p.name}", "data": None}
        assert data is not None
        ts = data.get("verified_at_utc") or data.get("generated_at_utc") or data.get("rehearsed_at_utc") or data.get("captured_at_utc")
        ts_ok, ts_err = _validate_timestamp(ts, now=now, max_age_days=max_evidence_age_days)
        if not ts_ok:
            if ts_err == "FUTURE_TIMESTAMP":
                corrupt_evidence.append(f"future_ts:{p}")
                return {"status": "FUTURE_TIMESTAMP", "path": str(p), "reason": f"证据时间戳晚于当前时间 (>5分钟): {p.name}", "data": data}
            stale_evidence.append(str(p))
            return {"status": "EXPIRED", "path": str(p), "reason": f"证据时间戳缺失或已过期 (> {max_evidence_age_days} 天，禁止自动续期): {p.name}", "data": data}
        # P0-1: Also enforce explicit `expires_at_utc` if present (strictest of verified_at + 30d and expires_at_utc)
        exp_explicit = data.get("expires_at_utc")
        if exp_explicit:
            try:
                exp_dt = pd.Timestamp(str(exp_explicit))
                exp_utc = exp_dt.tz_convert("UTC") if exp_dt.tzinfo else exp_dt.tz_localize("UTC")
                if pd.Timestamp(now) > exp_utc:
                    stale_evidence.append(str(p))
                    return {"status": "EXPIRED", "path": str(p), "reason": f"证据已超过显式有效期 {exp_explicit}（禁止自动续期）: {p.name}", "data": data}
            except Exception:
                stale_evidence.append(str(p))
                return {"status": "EXPIRED", "path": str(p), "reason": f"证据 expires_at_utc 格式非法: {p.name}", "data": data}
        if require_config_match:
            ev_rv = str(data.get("rule_version", ""))
            ev_ch = str(data.get("config_hash", ""))
            if ev_rv != rule_version or ev_ch != config_hash:
                return {
                    "status": "VERSION_MISMATCH",
                    "path": str(p),
                    "reason": f"证据版本不匹配 ({ev_rv}/{ev_ch} != {rule_version}/{config_hash}): {p.name}",
                    "data": data,
                }
        if require_commit_match and deployment_commit and deployment_commit != "local":
            ev_commit = str(data.get("commit", ""))
            if not ev_commit or not (ev_commit.startswith(deployment_commit[:7]) or deployment_commit.startswith(ev_commit[:7])):
                return {
                    "status": "VERSION_MISMATCH",
                    "path": str(p),
                    "reason": f"测试证据提交号不匹配 ({ev_commit} != {deployment_commit}): {p.name}",
                    "data": data,
                }
        return {"status": "OK", "path": str(p), "reason": "", "data": data}

    ev_decision = _load_bound_evidence("decision_parity.json", require_config_match=True)
    ev_exec_safety = _load_bound_evidence("execution_safety.json", require_commit_match=True)
    ev_alert = _load_bound_evidence("alert_delivery.json")
    ev_dr = _load_bound_evidence("dr_rehearsal.json")
    ev_legacy = _load_bound_evidence("legacy_issues.json")
    ev_markets = _load_bound_evidence("market_verdicts.json", require_config_match=True)
    ev_auth = _load_bound_evidence("authorizations.json", require_config_match=True)

    # Evaluate decision_parity.json strictly across ALL enabled markets (P0-1 / T38:
    # partial single-market evidence such as BTC-only MUST NOT pass multi-market G1!)
    dec_data = ev_decision["data"] or {}
    dec_verified_raw = dec_data.get("verified")
    dec_err_parts: list[str] = []
    if ev_decision["status"] != "OK":
        dec_err_parts.append(ev_decision["reason"])
    elif _is_pseudo_bool(dec_verified_raw):
        dec_err_parts.append(f"决策比对字段类型非法 (verified={dec_verified_raw!r})")
    elif not _strict_bool(dec_verified_raw):
        dec_err_parts.append("决策一致性比对未通过 (verified!=true)")
    else:
        raw_mkts = dec_data.get("markets")
        per_market_entries: dict[str, dict[str, Any]] = {}
        if isinstance(raw_mkts, dict) and raw_mkts:
            for mk, mv in raw_mkts.items():
                if isinstance(mv, dict):
                    per_market_entries[str(mk)] = mv
        elif isinstance(dec_data.get("market"), str) and dec_data.get("market"):
            per_market_entries[str(dec_data["market"])] = dec_data

        missing_mkts = [m for m in enabled_markets if m not in per_market_entries]
        if missing_mkts:
            dec_err_parts.append(f"决策一致性证据缺少启用市场: {', '.join(missing_mkts)}")
        else:
            for m in enabled_markets:
                me = per_market_entries[m]
                m_ver = me.get("verified")
                if not _strict_bool(m_ver):
                    dec_err_parts.append(f"{m} 决策一致性未通过")
                    continue
                if str(me.get("observed_source", dec_data.get("observed_source", ""))) != "LIVE_SCANNER_COMMITTED":
                    dec_err_parts.append(f"{m} 观测来源非真实扫描器提交 (observed_source 非 LIVE_SCANNER_COMMITTED)")
                if not str(me.get("attempt_id", dec_data.get("attempt_id", ""))).strip():
                    dec_err_parts.append(f"{m} 缺少任务尝试号 attempt_id")
                if len(str(me.get("input_sha256", dec_data.get("input_sha256", ""))).strip()) < 16:
                    dec_err_parts.append(f"{m} 缺少冻结输入摘要 input_sha256")
                exp_r = me.get("expected_rows")
                obs_r = me.get("observed_rows")
                cmp_r = me.get("compared_rows")
                mis_r = me.get("missing_rows", 0)
                unexp = me.get("unexplained_mismatches")
                for fname, val in (("expected_rows", exp_r), ("observed_rows", obs_r), ("compared_rows", cmp_r), ("missing_rows", mis_r), ("unexplained_mismatches", unexp)):
                    if not isinstance(val, int) or isinstance(val, bool):
                        dec_err_parts.append(f"{m} 字段 {fname} 类型非法")
                        break
                else:
                    if exp_r <= 0 or obs_r != exp_r or cmp_r != exp_r or mis_r != 0 or unexp != 0:
                        dec_err_parts.append(
                            f"{m} 样本或比对未对齐 (expected={exp_r}, observed={obs_r}, compared={cmp_r}, missing={mis_r}, diffs={unexp})"
                        )
    decision_reproducible = (ev_decision["status"] == "OK") and (len(enabled_markets) > 0) and (len(dec_err_parts) == 0)
    decision_reason = "; ".join(dec_err_parts) if not decision_reproducible else ""

    # P0-1: Compute explicit 30-day G1 evidence expiry telemetry (NEVER auto-renewed!)
    dec_expiry_info: dict[str, Any] = {
        "verified_at_utc": None,
        "expires_at_utc": None,
        "days_remaining": None,
        "expiring_soon": False,
        "expired": ev_decision["status"] == "EXPIRED",
        "ttl_days": int(max_evidence_age_days),
        "auto_renewal_forbidden": True,
    }
    if ev_decision["data"]:
        _v_ts = ev_decision["data"].get("verified_at_utc") or ev_decision["data"].get("generated_at_utc")
        if _v_ts:
            try:
                _v_dt = pd.Timestamp(str(_v_ts))
                _v_utc = _v_dt.tz_convert("UTC") if _v_dt.tzinfo else _v_dt.tz_localize("UTC")
                _exp_utc = _v_utc + pd.Timedelta(days=int(max_evidence_age_days))
                if ev_decision["data"].get("expires_at_utc"):
                    _ex_dt = pd.Timestamp(str(ev_decision["data"]["expires_at_utc"]))
                    _ex_utc = _ex_dt.tz_convert("UTC") if _ex_dt.tzinfo else _ex_dt.tz_localize("UTC")
                    _exp_utc = min(_exp_utc, _ex_utc)
                _rem_days = round((_exp_utc - pd.Timestamp(now)).total_seconds() / 86400.0, 2)
                dec_expiry_info.update(
                    {
                        "verified_at_utc": _v_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "expires_at_utc": _exp_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "days_remaining": _rem_days,
                        "expiring_soon": _rem_days <= 5.0,
                        "expired": _rem_days < 0.0,
                    }
                )
            except Exception:
                pass

    execution_write_isolated = (
        shadow_db_independent
        and ledger_exists
        and not ledger_corrupt
        and (auto_enabled is False)
        and bool(shadow_report.get("execution_write_isolated", False))
    )
    if not ledger_exists:
        iso_reason = f"缺少主账本 {ledger_path.name}，无法核实自动交易关闭与执行隔离"
    elif ledger_corrupt:
        iso_reason = f"主账本损坏: {ledger_path.name}"
    elif auto_enabled is not False:
        iso_reason = "自动交易开关未关闭，影子阶段不满足只读隔离要求"
    elif not shadow_db_independent:
        iso_reason = "影子库与主账本路径重合"
    else:
        iso_reason = ""

    # Independent legacy open-issues checklist (T18 + T38: empty `items` MUST NOT pass as cleared!)
    legacy_open_items: list[str] = []
    if ev_legacy["status"] != "OK":
        legacy_open_items.append(f"缺少独立旧单疑点核验清单 ({ev_legacy['reason']})")
    else:
        raw_items = (ev_legacy["data"] or {}).get("items")
        if not isinstance(raw_items, list) or len(raw_items) == 0:
            legacy_open_items.append("独立旧单疑点核验清单 items 为空或格式非法，不得视为已清零 (INSUFFICIENT_EVIDENCE)")
        else:
            for item in raw_items:
                if not isinstance(item, dict):
                    legacy_open_items.append("旧单疑点核验清单存在非法条目")
                    continue
                st = str(item.get("status", "PENDING_VERIFICATION")).upper()
                if st not in {"RESOLVED", "CLOSED_VERIFIED"}:
                    legacy_open_items.append(f"{item.get('id', 'LEGACY')}:{item.get('title', '未命名疑点')} [{st}]")
    if pending_exits_count > 0:
        legacy_open_items.append(f"主账本存在 {pending_exits_count} 笔未完结待退出持仓")
    if safe_mode_active:
        legacy_open_items.append("版本安全锁仍处于激活状态")
    for adj in pending_adjustments:
        legacy_open_items.append(f"待核实调账 {adj.get('adjustment_id')} ({adj.get('symbol')})")

    exec_data = ev_exec_safety["data"] or {}
    duplicate_and_protection_passed = (
        ev_exec_safety["status"] == "OK"
        and _strict_bool(exec_data.get("duplicate_order_tests_passed"))
        and _strict_bool(exec_data.get("protection_recheck_tests_passed"))
    )
    exec_safety_reason = (
        ""
        if duplicate_and_protection_passed
        else (ev_exec_safety["reason"] or "重复委托与成交后保护复核测试未通过或字段非布尔值")
    )

    alert_data = ev_alert["data"] or {}
    alert_delivery_verified = (
        ev_alert["status"] == "OK"
        and _strict_bool(alert_data.get("external_delivery_confirmed"))
    ) or (
        ev_alert["status"] == "OK"
        and alert_delivery_verified_db
        and _strict_bool(alert_data.get("delivery_verified"))
    )
    alert_reason = (
        ""
        if alert_delivery_verified
        else (ev_alert["reason"] or "外部告警通道尚未经真实送达与人工确认核验")
    )

    dr_data = ev_dr["data"] or {}
    dr_rehearsal_verified = (
        ev_dr["status"] == "OK"
        and _strict_bool(dr_data.get("verified"))
        and _strict_bool(dr_data.get("off_host_verified"))
    )
    dr_reason = (
        ""
        if dr_rehearsal_verified
        else (
            ev_dr["reason"]
            or (
                "仅完成同机隔离冷恢复，尚未完成独立异机恢复演练"
                if (ev_dr["status"] == "OK" and _strict_bool(dr_data.get("verified")))
                else "缺少可复核的恢复演练证据"
            )
        )
    )

    # T38: Strict authorization checks — reject pseudo-booleans, revoked authorizations, and expired authorizations!
    auth_data = (ev_auth["data"] or {}) if ev_auth["status"] == "OK" else {}
    auth_revoked = (
        auth_data.get("revoked") is True
        or str(auth_data.get("revoked", "")).strip().lower() in {"true", "1", "yes"}
    )
    auth_expired = False
    exp_at = auth_data.get("expires_at_utc")
    if exp_at is not None:
        try:
            exp_ts = pd.Timestamp(str(exp_at))
            exp_utc = exp_ts.tz_convert("UTC") if exp_ts.tzinfo else exp_ts.tz_localize("UTC")
            if pd.Timestamp(now) >= exp_utc:
                auth_expired = True
        except Exception:
            auth_expired = True
    auth_valid_envelope = (ev_auth["status"] == "OK") and (not auth_revoked) and (not auth_expired)
    demo_authorized = auth_valid_envelope and _strict_bool(auth_data.get("demo_execution_authorized"))
    real_funds_authorized = auth_valid_envelope and _strict_bool(auth_data.get("real_funds_authorized"))

    # Per-market validation artifacts (version/config bound)
    market_validations: dict[str, dict[str, Any]] = {}
    mv_raw = (ev_markets["data"] or {}).get("markets") if ev_markets["status"] == "OK" else {}
    if not isinstance(mv_raw, dict):
        mv_raw = {}
    for m_str in sorted(m.value for m in cfg.markets.keys()):
        if m_str in disabled_markets:
            market_validations[m_str] = {
                "enabled": False,
                "status_override": "NOT_APPLICABLE",
                "reason": "该市场当前已停用，不纳入本次验收分母",
                "evidence_ref": "config/default.yaml",
            }
            continue
        m_ev = mv_raw.get(m_str)
        if not isinstance(m_ev, dict):
            market_validations[m_str] = {
                "enabled": True,
                "verdict": "INSUFFICIENT_EVIDENCE",
                "reason": ev_markets["reason"] or f"缺少 {m_str} 对应当前版本 ({rule_version}/{config_hash}) 的分市场验证证据",
                "evidence_ref": ev_markets["path"],
                "demo_cycles_verified": False,
            }
        else:
            m_clean = dict(m_ev)
            m_clean["demo_cycles_verified"] = _strict_bool(m_ev.get("demo_cycles_verified"))
            market_validations[m_str] = {
                "enabled": True,
                **m_clean,
                "evidence_ref": str(m_ev.get("evidence_ref") or ev_markets["path"]),
            }

    return {
        "loaded_at_utc": now_iso,
        "environment": environment,
        "rule_version": rule_version,
        "config_hash": config_hash,
        "deployment_commit": deployment_commit or "unknown",
        "enabled_markets": enabled_markets,
        "disabled_markets": disabled_markets,
        "ledger_exists": ledger_exists,
        "ledger_corrupt": ledger_corrupt,
        "shadow_db_exists": bool(shadow_report.get("db_exists", False)),
        "shadow_db_independent": shadow_db_independent,
        "decision_reproducible": decision_reproducible,
        "decision_reason": decision_reason,
        "clock_inputs_traceable": clock_ok,
        "clock_statuses": clock_statuses,
        "execution_write_isolated": execution_write_isolated,
        "execution_isolation_reason": iso_reason,
        "legacy_open_items": legacy_open_items,
        "legacy_audit_blocks_release": bool(legacy_open_items),
        "open_discrepancies_count": open_discrepancies_count if open_discrepancies_count is not None else -1,
        "duplicate_and_protection_tests_passed": duplicate_and_protection_passed,
        "exec_safety_reason": exec_safety_reason,
        "alert_delivery_verified": alert_delivery_verified,
        "alert_reason": alert_reason,
        "dr_rehearsal_recorded": dr_rehearsal_verified,
        "dr_reason": dr_reason,
        "shadow_report": shadow_report,
        "shadow_acceptance_met": bool(shadow_report.get("shadow_acceptance_met", False)) and decision_reproducible,
        "shadow_blocking_reasons": list(shadow_report.get("acceptance_blocking_reasons") or []),
        "decision_evidence_expiry": dec_expiry_info,
        "demo_execution_authorized": demo_authorized,
        "real_funds_authorized": real_funds_authorized,
        "market_validations": market_validations,
        "evidence_inventory": {
            "missing": sorted(set(missing_evidence)),
            "corrupt": sorted(set(corrupt_evidence)),
            "expired": sorted(set(stale_evidence)),
            "files": {
                "decision_parity": ev_decision["status"],
                "execution_safety": ev_exec_safety["status"],
                "alert_delivery": ev_alert["status"],
                "dr_rehearsal": ev_dr["status"],
                "legacy_issues": ev_legacy["status"],
                "market_verdicts": ev_markets["status"],
                "authorizations": ev_auth["status"],
            },
        },
    }
