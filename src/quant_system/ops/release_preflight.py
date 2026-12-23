"""Pre-Release & Formal-Shadow Admission Preflight Check (P0-3 / T38 / T43 / T44).

Simultaneously audits:
1. Active configuration identity (`environment`, `rule_version`, `config_hash`, `enabled_markets`, `deployment_commit`).
2. Per-market data quality & source purity (`load_authoritative_a_share_universe_for_date` for A_SHARE;
   `build_contract_verification_table` for OKX SWAP markets `US_STOCK`, `COMMODITY`, `BTC`).
3. Controlled G1 evidence coverage (`reports/evidence/decision_parity.json` exact config match & full enabled-market set).
4. Archived formal batch & rollback lineage (forbidding reuse of prior 2-market progress or diagnostic window backfill).
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

import pandas as pd

from quant_system.core.config import AppConfig
from quant_system.core.models import Market, Timeframe, is_okx_swap_market
from quant_system.data.a_share_universe import load_authoritative_a_share_universe_for_date
from quant_system.data.contract_catalog import build_contract_verification_table
from quant_system.live.market_clock import calendar_status, try_latest_bar
from quant_system.ops.evidence_loader import validate_controlled_g1_evidence


def _open_ro(path: Path) -> sqlite3.Connection | None:
    if not path.exists() or not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def evaluate_release_preflight(
    cfg: AppConfig,
    *,
    data_dir: str | Path | None = None,
    reports_dir: str | Path | None = None,
    evidence_dir: str | Path | None = None,
    deployment_commit: str = "local",
    as_of_utc: str | None = None,
    venue: str = "okx",
) -> dict[str, Any]:
    """Strictly read-only release & G1 preflight evaluator across all enabled markets."""
    if as_of_utc:
        ts_in = pd.Timestamp(as_of_utc)
        now_utc = ts_in.tz_convert("UTC") if ts_in.tzinfo else ts_in.tz_localize("UTC")
    else:
        now_utc = pd.Timestamp(datetime.now(timezone.utc))
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    eff_data = Path(data_dir) if data_dir is not None else Path(cfg.system.data_dir)
    eff_rep = Path(reports_dir) if reports_dir is not None else Path(cfg.system.reports_dir)
    eff_ev = Path(evidence_dir) if evidence_dir is not None else (eff_rep / "evidence")

    rv = cfg.framework.rule_version
    ch = cfg.config_hash()
    env = cfg.system.environment
    enabled_markets = sorted(m.value for m, mc in cfg.markets.items() if mc.enabled)
    disabled_markets = sorted(m.value for m, mc in cfg.markets.items() if not mc.enabled)

    # 1. Controlled G1 evidence validation
    g1_ev = validate_controlled_g1_evidence(
        cfg,
        reports_dir=eff_rep,
        evidence_dir=eff_ev,
        as_of_utc=now_iso,
    )
    g1_data = g1_ev.get("data") if isinstance(g1_ev.get("data"), dict) else {}
    g1_markets_raw = g1_data.get("markets") if isinstance(g1_data.get("markets"), dict) else {}

    # 2. Contract verification table across OKX SWAP markets
    contract_table = build_contract_verification_table(
        cfg,
        data_dir=eff_data,
        as_of_utc=now_iso,
        venue=venue,
    )

    # 3. Per-market data quality, latest scan attempt, and G1 isolation evaluation
    ledger_conn = _open_ro(eff_data / "ledger.db")
    latest_attempts_by_market: dict[str, dict[str, Any]] = {}
    rollback_runtime_history: dict[str, Any] = {}
    if ledger_conn is not None:
        try:
            tables = {str(r[0]) for r in ledger_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "scan_jobs" in tables:
                for m_str in enabled_markets:
                    row = ledger_conn.execute(
                        """
                        SELECT job_id, market, target_close_date, status, end_reason,
                               is_complete_coverage, latest_attempt_id, rule_version, config_hash, completed_at
                        FROM scan_jobs
                        WHERE market = ? AND rule_version = ? AND config_hash = ?
                        ORDER BY target_close_date DESC, updated_at DESC LIMIT 1
                        """,
                        (m_str, rv, ch),
                    ).fetchone()
                    if row is not None:
                        latest_attempts_by_market[m_str] = dict(row)
            if "app_kv" in tables:
                rv_row = ledger_conn.execute(
                    "SELECT value_json FROM app_kv WHERE key = 'runtime_version'"
                ).fetchone()
                if rv_row is not None:
                    rollback_runtime_history = json.loads(str(rv_row[0] or "{}"))
        except Exception:
            pass
        finally:
            ledger_conn.close()

    per_market_checks: dict[str, dict[str, Any]] = {}
    all_markets_data_ready = bool(enabled_markets)
    for m_str in enabled_markets:
        m_enum = Market(m_str)
        mc = cfg.markets[m_enum]
        cal = calendar_status(m_enum, now_utc)
        bar_ts, cal_err = try_latest_bar(m_enum, Timeframe.D1, now_utc)
        target_close = str(bar_ts.date()) if bar_ts is not None else ""
        reasons: list[str] = []
        source_summary: dict[str, Any] = {}

        if cal_err is not None or not cal.get("covered", False):
            reasons.append(f"交易日历未覆盖: {cal.get('last_trusted_date')}")

        if m_enum == Market.A_SHARE:
            if mc.universe.dynamic_full_market and target_close:
                auth = load_authoritative_a_share_universe_for_date(
                    eff_data,
                    target_close,
                    static_symbols=list(mc.universe.all_symbols),
                    check_running=False,
                )
                source_summary = {
                    "kind": "A_SHARE_DYNAMIC_UNIVERSE",
                    "target_close_date": target_close,
                    "ready": bool(auth.get("ready")),
                    "reason": auth.get("reason"),
                    "detail": auth.get("detail"),
                    "eligible_count": len(auth.get("eligible_symbols") or []) if auth.get("ready") else None,
                    "upstream_integrity": (auth.get("manifest") or {}).get("upstream_integrity") if isinstance(auth.get("manifest"), dict) else None,
                }
                if not auth.get("ready"):
                    reasons.append(f"A股动态池未就绪: {auth.get('reason')} ({auth.get('detail')})")
            else:
                source_summary = {"kind": "A_SHARE_STATIC_UNIVERSE", "ready": True}
        elif is_okx_swap_market(m_enum):
            cm_sum = contract_table["markets"].get(m_str, {})
            source_summary = {
                "kind": "OKX_PERPETUAL_SWAP_CATALOG",
                **cm_sum,
            }
            if not cm_sum.get("admission_parity_eligible", False):
                reasons.extend(cm_sum.get("blocking_reasons") or ["合约行情或时钟未就绪"])

        g1_mkt_entry = g1_markets_raw.get(m_str) if (g1_ev.get("status") == "OK" and isinstance(g1_markets_raw, dict)) else None
        g1_covered = bool(g1_mkt_entry and g1_mkt_entry.get("verified") is True)
        data_ready = len(reasons) == 0
        if not data_ready:
            all_markets_data_ready = False

        per_market_checks[m_str] = {
            "market": m_str,
            "enabled": True,
            "calendar": cal,
            "target_close_date": target_close or None,
            "data_and_source_ready": data_ready,
            "g1_evidence_covered_for_current_config": g1_covered,
            "latest_scan_job": latest_attempts_by_market.get(m_str),
            "source_summary": source_summary,
            "blocking_reasons": reasons,
            "verdict": (
                "G1_READY_AND_COVERED"
                if (data_ready and g1_covered)
                else ("DATA_READY_AWAITING_NEW_G1_EVIDENCE" if data_ready else "DIAGNOSTIC_ONLY_DATA_OR_CLOCK_BLOCKED")
            ),
        }

    # 4. Archived formal batches & strict anti-reuse / anti-backfill boundary
    active_formal_batch: dict[str, Any] | None = None
    archived_formal_batches: list[dict[str, Any]] = []
    shadow_conn = _open_ro(eff_data / "shadow_ledger.db")
    if shadow_conn is not None:
        try:
            stables = {str(r[0]) for r in shadow_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "shadow_batches" in stables:
                b_rows = shadow_conn.execute(
                    """
                    SELECT batch_id, batch_kind, environment, rule_version, config_hash,
                           start_date, enabled_markets_json, g1_approved_at_utc, g1_evidence_sha256,
                           g1_evidence_expires_at_utc, is_active, created_at
                    FROM shadow_batches
                    WHERE batch_kind = 'FORMAL_SHADOW'
                    ORDER BY created_at DESC
                    """
                ).fetchall()
                for br in b_rows:
                    bd = dict(br)
                    bd["enabled_markets"] = json.loads(str(bd.pop("enabled_markets_json", "[]") or "[]"))
                    bd["is_active"] = bool(int(bd.get("is_active") or 0))
                    if (
                        bd.get("environment") == env
                        and bd.get("rule_version") == rv
                        and bd.get("config_hash") == ch
                        and bd["is_active"]
                    ):
                        active_formal_batch = bd
                    else:
                        archived_formal_batches.append(bd)
        except Exception:
            pass
        finally:
            shadow_conn.close()

    g1_all_passed = bool(g1_ev.get("valid")) and all_markets_data_ready
    ready_subset = sorted(m for m, info in per_market_checks.items() if info["data_and_source_ready"])
    blocked_subset = sorted(m for m, info in per_market_checks.items() if not info["data_and_source_ready"])

    return {
        "generated_at_utc": now_iso,
        "config_identity": {
            "environment": env,
            "rule_version": rv,
            "config_hash": ch,
            "deployment_commit": deployment_commit,
            "enabled_markets": enabled_markets,
            "disabled_markets": disabled_markets,
        },
        "operating_mode": (
            "FORMAL_SHADOW_ACTIVE"
            if (g1_all_passed and active_formal_batch is not None)
            else ("READY_TO_START_NEW_FORMAL_BATCH" if g1_all_passed else "DIAGNOSTIC_COLLECTION_ONLY")
        ),
        "g1_evidence": {
            "status": g1_ev.get("status"),
            "valid": bool(g1_ev.get("valid")),
            "sha256": g1_ev.get("sha256"),
            "verified_at_utc": g1_ev.get("verified_at_utc"),
            "expires_at_utc": g1_ev.get("expires_at_utc"),
            "days_remaining": g1_ev.get("days_remaining"),
            "reason": g1_ev.get("reason"),
            "evidence_config_hash": g1_data.get("config_hash"),
            "evidence_markets": sorted(g1_markets_raw.keys()) if isinstance(g1_markets_raw, dict) else [],
            "missing_enabled_markets": [
                m for m in enabled_markets if m not in (g1_markets_raw if isinstance(g1_markets_raw, dict) else {})
            ],
        },
        "all_enabled_markets_data_ready": all_markets_data_ready,
        "formal_shadow_admission_ready": g1_all_passed,
        "markets": per_market_checks,
        "batch_lineage": {
            "active_formal_batch_for_current_config": active_formal_batch,
            "archived_formal_batches": archived_formal_batches,
            "reuse_prior_batch_progress_forbidden": True,
            "backfill_diagnostic_into_30d_forbidden": True,
            "rollback_runtime_reference": rollback_runtime_history,
        },
        "isolation_and_reg1_evaluation": {
            "data_ready_markets": ready_subset,
            "blocked_markets": blocked_subset,
            "option_a_full_four_market_reg1": (
                "待全部启用市场均具备纯合约行情/一致时钟及当日权威截面后，生成覆盖全部启用市场的新 decision_parity.json 并启动新正式批次"
            ),
            "option_b_isolate_unverified_markets": (
                f"若需先行恢复已就绪市场 ({', '.join(ready_subset) or '无'}) 的正式观察，需在配置中显式停用尚未完成核验的市场 "
                f"({', '.join(blocked_subset) or '无'}) 并以该明确范围生成对应 config_hash 的新 G1 证据"
            ),
        },
    }
