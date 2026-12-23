"""Staged Pre-Live Market Readiness & Go-Live Gate Evaluator (M5 · T16 + T18 Hardened).

Strictly evaluates the 4 staged decision gates from docs/v3_integration_plan.md & docs/development_roadmap.md:
1. ENTER_SHADOW — offline reproducibility, clock traceability, read-only execution isolation, independent shadow DB
2. ENTER_DEMO_EXECUTION — legacy open issues cleared, zero discrepancies, T20/T21 execution safety, T19 shadow acceptance, T24 verified alert delivery, T25 off-host DR, explicit demo authorization
3. SUBMIT_SMALL_LIVE_REVIEW (per market) — splits "continue shadow" from "demo execution verified"; disabled markets are NOT_APPLICABLE; empty enabled-market set fails overall acceptance
4. PRE_LIVE_REAL_FUNDS — hard-locked by default without explicit human authorization

Allowed statuses ONLY: `PASSED` | `FAILED` | `INSUFFICIENT_EVIDENCE` | `NOT_APPLICABLE`.
Generating or passing any report NEVER modifies config, creates DBs, or enables automated trading.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from quant_system.core.config import AppConfig


class GateStatus(str, Enum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"
    NOT_APPLICABLE = "NOT_APPLICABLE"


def _row(
    *,
    gate: str,
    market: str,
    rule_version: str,
    date_range: str,
    evidence_ref: str,
    status: GateStatus,
    failure_reason: str = "",
    reviewer: str = "UNREVIEWED",
) -> dict[str, Any]:
    return {
        "gate": gate,
        "market": market,
        "rule_version": rule_version,
        "date_range": date_range,
        "evidence_ref": evidence_ref,
        "status": status.value,
        "failure_reason": failure_reason,
        "reviewer": reviewer,
    }


def evaluate_readiness_report(
    *,
    rule_version: str,
    date_range: str,
    decision_reproducible: bool,
    clock_inputs_traceable: bool,
    execution_write_isolated: bool,
    shadow_db_independent: bool,
    legacy_audit_blocks_release: bool,
    open_discrepancies_count: int,
    duplicate_and_protection_tests_passed: bool,
    alert_delivery_verified: bool,
    dr_rehearsal_recorded: bool,
    shadow_acceptance_met: bool,
    demo_execution_authorized: bool = False,
    market_validations: dict[str, dict[str, Any]] | None = None,
    real_funds_authorized: bool = False,
    reviewer: str = "AUTOMATED_PRECHECK",
    enabled_markets: list[str] | None = None,
    config_hash: str = "",
    environment: str = "paper",
    legacy_open_items: list[str] | None = None,
    evidence_inventory: dict[str, Any] | None = None,
    condition_reasons: dict[str, str] | None = None,
    as_of_utc: str | None = None,
) -> dict[str, Any]:
    """Generate staged gate & per-market readiness report (strictly read-only, never toggles trading)."""
    now_iso = as_of_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    mv = market_validations or {}
    reasons_map = condition_reasons or {}
    inv = evidence_inventory or {"missing": [], "corrupt": [], "expired": [], "files": {}}

    all_markets = sorted(set(["A_SHARE", "BTC", "US_STOCK"]) | set(mv.keys()) | set(enabled_markets or []))
    eff_enabled = list(enabled_markets) if enabled_markets is not None else [
        m for m in all_markets if mv.get(m, {}).get("enabled", True) is not False and mv.get(m, {}).get("status_override") != "NOT_APPLICABLE"
    ]
    empty_enabled_markets = len(eff_enabled) == 0

    # Helper to distinguish hard failure vs missing/stale/mismatch evidence
    files_map = inv.get("files") or {}
    has_corrupt = bool(inv.get("corrupt"))

    # --- Gate 1: ENTER_SHADOW ---
    g1_hard_fail: list[str] = []
    g1_insufficient: list[str] = []
    if empty_enabled_markets:
        g1_hard_fail.append("启用市场集合为空，拒绝整体验收")
    if has_corrupt:
        g1_hard_fail.append(f"存在损坏证据或数据库: {', '.join(inv['corrupt'])}")
    if not clock_inputs_traceable:
        g1_hard_fail.append("时钟或交易日历覆盖不可追溯")
    if not shadow_db_independent:
        g1_hard_fail.append("影子记录库未独立")
    if not execution_write_isolated:
        r_iso = reasons_map.get("execution_isolation") or "执行写权限未隔离"
        if "缺少主账本" in r_iso:
            g1_insufficient.append(r_iso)
        else:
            g1_hard_fail.append(r_iso)
    if not decision_reproducible:
        r_dec = reasons_map.get("decision") or "决策不可离线复算"
        if files_map.get("decision_parity") in {"MISSING", "EXPIRED", "VERSION_MISMATCH"}:
            g1_insufficient.append(r_dec)
        else:
            g1_hard_fail.append(r_dec)

    if g1_hard_fail:
        g1_status = GateStatus.FAILED
    elif g1_insufficient:
        g1_status = GateStatus.INSUFFICIENT_EVIDENCE
    else:
        g1_status = GateStatus.PASSED

    gate1 = _row(
        gate="ENTER_SHADOW",
        market="PORTFOLIO",
        rule_version=rule_version,
        date_range=date_range,
        evidence_ref=str(reasons_map.get("decision_ref") or "reports/evidence/decision_parity.json"),
        status=g1_status,
        failure_reason="; ".join(g1_hard_fail + g1_insufficient),
        reviewer=reviewer,
    )

    # --- Gate 2: ENTER_DEMO_EXECUTION ---
    g2_hard_fail: list[str] = []
    g2_insufficient: list[str] = []
    if empty_enabled_markets:
        g2_hard_fail.append("启用市场集合为空，拒绝整体验收")
    if open_discrepancies_count < 0:
        g2_insufficient.append("主账本缺失或不可读，无法核实账实差异")
    elif open_discrepancies_count > 0:
        g2_hard_fail.append(f"存在 {open_discrepancies_count} 条未关闭账实差异")
    if legacy_audit_blocks_release:
        items = legacy_open_items or ["旧仓与强平疑点尚未核清（维持阻断）"]
        if any("缺少独立旧单疑点核验清单" in x for x in items) and len(items) == 1:
            g2_insufficient.extend(items)
        else:
            g2_hard_fail.extend(items)
    if not duplicate_and_protection_tests_passed:
        r_es = reasons_map.get("exec_safety") or "重复执行或保护单测试未通过"
        if files_map.get("execution_safety") in {"MISSING", "EXPIRED", "VERSION_MISMATCH"}:
            g2_insufficient.append(r_es)
        else:
            g2_hard_fail.append(r_es)
    if not alert_delivery_verified:
        g2_insufficient.append(reasons_map.get("alert") or "外部告警通道尚未经实际送达验证")
    if not dr_rehearsal_recorded:
        g2_insufficient.append(reasons_map.get("dr") or "缺少异机恢复演练记录")
    if not shadow_acceptance_met:
        g2_insufficient.append(reasons_map.get("shadow") or "30 个自然日影子观察窗口或演练证据尚未达标")
    if not demo_execution_authorized:
        g2_insufficient.append("尚未取得模拟执行明确授权")

    if g1_status == GateStatus.FAILED or g2_hard_fail:
        g2_status = GateStatus.FAILED
    elif g1_status != GateStatus.PASSED or g2_insufficient:
        g2_status = GateStatus.INSUFFICIENT_EVIDENCE
    else:
        g2_status = GateStatus.PASSED

    gate2 = _row(
        gate="ENTER_DEMO_EXECUTION",
        market="PORTFOLIO",
        rule_version=rule_version,
        date_range=date_range,
        evidence_ref="reports/evidence/legacy_issues.json + shadow_report",
        status=g2_status,
        failure_reason="; ".join(g2_hard_fail + g2_insufficient),
        reviewer=reviewer,
    )

    # --- Gate 3: Per-Market SUBMIT_SMALL_LIVE_REVIEW ---
    # Explicitly splits "CONTINUE_SHADOW" (Stage 1/2 reference) from full demo execution verification!
    per_market_decisions: dict[str, dict[str, Any]] = {}
    for m in all_markets:
        info = mv.get(m)
        is_disabled = (
            (enabled_markets is not None and m not in eff_enabled)
            or (isinstance(info, dict) and (info.get("enabled") is False or info.get("status_override") == "NOT_APPLICABLE"))
        )
        if is_disabled:
            per_market_decisions[m] = _row(
                gate="SUBMIT_SMALL_LIVE_REVIEW",
                market=m,
                rule_version=rule_version,
                date_range=date_range,
                evidence_ref=str((info or {}).get("evidence_ref", "config/default.yaml")),
                status=GateStatus.NOT_APPLICABLE,
                failure_reason=str((info or {}).get("reason") or "该市场已停用（NOT_APPLICABLE），不影响其他启用市场"),
                reviewer=reviewer,
            )
            continue

        if not info:
            per_market_decisions[m] = _row(
                gate="SUBMIT_SMALL_LIVE_REVIEW",
                market=m,
                rule_version=rule_version,
                date_range=date_range,
                evidence_ref="N/A",
                status=GateStatus.INSUFFICIENT_EVIDENCE,
                failure_reason="缺少该市场的完整分市场验证报告",
                reviewer=reviewer,
            )
            continue

        verdict = str(info.get("verdict", "INSUFFICIENT_EVIDENCE"))
        caveats = list(info.get("caveats", []))
        demo_cycles_verified = bool(info.get("demo_cycles_verified", False))
        cost_verified = bool(info.get("cost_and_liquidity_verified", False))
        open_issues = list(info.get("open_issues", []))

        if verdict == "PAUSE":
            st = GateStatus.FAILED
            reason = str(info.get("reason", "策略成本后期望不稳定，暂停该市场"))
        elif verdict == "CONTINUE_SHADOW":
            # CONTINUE_SHADOW alone NEVER satisfies SUBMIT_SMALL_LIVE_REVIEW!
            missing_demo_parts: list[str] = []
            if g2_status != GateStatus.PASSED:
                missing_demo_parts.append("前置模拟执行阶段未通过")
            if not demo_cycles_verified:
                missing_demo_parts.append("仅完成影子阶段研究初筛(CONTINUE_SHADOW)，缺少该市场完整模拟成交周期核验")
            if not cost_verified:
                missing_demo_parts.append("缺少该市场产品、成本与流动性模拟核验")
            if caveats:
                missing_demo_parts.extend(caveats)
            if open_issues:
                missing_demo_parts.extend(open_issues)
            if not missing_demo_parts:
                st = GateStatus.PASSED
                reason = ""
            else:
                st = GateStatus.INSUFFICIENT_EVIDENCE
                reason = "; ".join(p for p in missing_demo_parts if p)
        else:
            st = GateStatus.INSUFFICIENT_EVIDENCE
            parts = [str(info.get("reason", ""))] + caveats
            if g2_status != GateStatus.PASSED:
                parts.append("前置模拟执行阶段未通过")
            reason = "; ".join(p for p in parts if p)

        per_market_decisions[m] = _row(
            gate="SUBMIT_SMALL_LIVE_REVIEW",
            market=m,
            rule_version=rule_version,
            date_range=date_range,
            evidence_ref=str(info.get("evidence_ref", "N/A")),
            status=st,
            failure_reason=reason,
            reviewer=reviewer,
        )

    # --- Gate 4: PRE_LIVE_REAL_FUNDS (hard-locked by default) ---
    enabled_market_rows = [per_market_decisions[m] for m in eff_enabled if m in per_market_decisions]
    all_enabled_markets_ok = (not empty_enabled_markets) and all(
        d["status"] == GateStatus.PASSED.value for d in enabled_market_rows
    )
    gate4 = _row(
        gate="PRE_LIVE_REAL_FUNDS",
        market="PORTFOLIO",
        rule_version=rule_version,
        date_range=date_range,
        evidence_ref="manual_human_signoff_required",
        status=GateStatus.PASSED if (real_funds_authorized and all_enabled_markets_ok and g2_status == GateStatus.PASSED) else GateStatus.FAILED,
        failure_reason=(
            ""
            if (real_funds_authorized and all_enabled_markets_ok and g2_status == GateStatus.PASSED)
            else "默认维持实盘硬锁：必须完成前置阶段、明确资金/亏损上限并取得人工独立授权"
        ),
        reviewer=reviewer,
    )

    if empty_enabled_markets or g1_status != GateStatus.PASSED:
        rec = "OFFLINE_RESEARCH_ONLY"
    elif g2_status != GateStatus.PASSED:
        rec = "READY_FOR_SHADOW_OBSERVATION"
    elif gate4["status"] != GateStatus.PASSED.value:
        rec = "READY_FOR_DEMO_EXECUTION"
    else:
        rec = "ELIGIBLE_FOR_HUMAN_LIVE_SIGNOFF"

    return {
        "generated_at_utc": now_iso,
        "environment": environment,
        "rule_version": rule_version,
        "config_hash": config_hash,
        "date_range": date_range,
        "enabled_markets": eff_enabled,
        "auto_modifies_config": False,
        "auto_enables_trading": False,
        "gates": [gate1, gate2, gate4],
        "markets": per_market_decisions,
        "evidence_inventory": inv,
        "overall_recommendation": rec,
    }


def build_readiness_report_from_disk(
    cfg: AppConfig,
    *,
    data_dir: str | Path | None = None,
    reports_dir: str | Path | None = None,
    evidence_dir: str | Path | None = None,
    deployment_commit: str | None = None,
    as_of_utc: str | None = None,
    reviewer: str = "UNIFIED_READONLY_LOADER",
) -> dict[str, Any]:
    """Single shared read-only entrypoint for BOTH FastAPI and CLI `readiness-report` (T18)."""
    from quant_system.ops.evidence_loader import load_readiness_evidence

    ev = load_readiness_evidence(
        cfg,
        data_dir=data_dir,
        reports_dir=reports_dir,
        evidence_dir=evidence_dir,
        deployment_commit=deployment_commit,
        as_of_utc=as_of_utc,
    )
    return evaluate_readiness_report(
        rule_version=ev["rule_version"],
        config_hash=ev["config_hash"],
        environment=ev["environment"],
        date_range="forward_observation",
        enabled_markets=ev["enabled_markets"],
        decision_reproducible=ev["decision_reproducible"],
        clock_inputs_traceable=ev["clock_inputs_traceable"],
        execution_write_isolated=ev["execution_write_isolated"],
        shadow_db_independent=ev["shadow_db_independent"],
        legacy_audit_blocks_release=ev["legacy_audit_blocks_release"],
        legacy_open_items=ev["legacy_open_items"],
        open_discrepancies_count=ev["open_discrepancies_count"],
        duplicate_and_protection_tests_passed=ev["duplicate_and_protection_tests_passed"],
        alert_delivery_verified=ev["alert_delivery_verified"],
        dr_rehearsal_recorded=ev["dr_rehearsal_recorded"],
        shadow_acceptance_met=ev["shadow_acceptance_met"],
        demo_execution_authorized=ev["demo_execution_authorized"],
        market_validations=ev["market_validations"],
        real_funds_authorized=ev["real_funds_authorized"],
        evidence_inventory=ev["evidence_inventory"],
        condition_reasons={
            "decision": ev["decision_reason"],
            "execution_isolation": ev["execution_isolation_reason"],
            "exec_safety": ev["exec_safety_reason"],
            "alert": ev["alert_reason"],
            "dr": ev["dr_reason"],
            "shadow": "; ".join(ev.get("shadow_blocking_reasons") or []),
        },
        reviewer=reviewer,
        as_of_utc=ev["loaded_at_utc"],
    )
