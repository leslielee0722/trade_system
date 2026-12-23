"""Staged Pre-Live Market Readiness & Go-Live Gate Evaluator (M5 · T16).

Strictly evaluates the 4 staged decision gates from docs/development_roadmap.md Section 7:
1. Enter Shadow Verification
2. Enter Executable Demo Verification
3. Submit Small Live Review
4. Pre-Live Real Funds Hard Lock (ALWAYS defaults to LOCKED / FAILED without explicit human authorization!)

Allowed statuses ONLY: `PASSED` | `FAILED` | `INSUFFICIENT_EVIDENCE` | `NOT_APPLICABLE`.
Generating or passing any report NEVER modifies config or enables automated trading.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any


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
) -> dict[str, Any]:
    """Generate staged gate & per-market readiness report (strictly read-only, never toggles trading)."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    mv = market_validations or {}

    # Gate 1: Enter Shadow Verification
    g1_ok = decision_reproducible and clock_inputs_traceable and execution_write_isolated and shadow_db_independent
    g1_reasons = []
    if not decision_reproducible:
        g1_reasons.append("决策不可离线复算")
    if not clock_inputs_traceable:
        g1_reasons.append("时钟或输入不可追溯")
    if not execution_write_isolated:
        g1_reasons.append("执行写权限未隔离")
    if not shadow_db_independent:
        g1_reasons.append("影子记录库未独立")
    gate1 = _row(
        gate="ENTER_SHADOW",
        market="PORTFOLIO",
        rule_version=rule_version,
        date_range=date_range,
        evidence_ref="tests/test_m1_scan_jobs_and_legacy_audit.py + tests/test_m3_pit_parity_validation.py",
        status=GateStatus.PASSED if g1_ok else GateStatus.FAILED,
        failure_reason="; ".join(g1_reasons),
        reviewer=reviewer,
    )

    # Gate 2: Enter Executable Demo Verification
    g2_reasons = []
    if legacy_audit_blocks_release:
        g2_reasons.append("旧仓与强平疑点尚未核清（BTC/NVDA 维持安全锁）")
    if open_discrepancies_count > 0:
        g2_reasons.append(f"存在 {open_discrepancies_count} 条未关闭账实差异")
    if not duplicate_and_protection_tests_passed:
        g2_reasons.append("重复执行或保护单测试未通过")
    if not alert_delivery_verified:
        g2_reasons.append("外部告警通道尚未经实际送达验证")
    if not dr_rehearsal_recorded:
        g2_reasons.append("缺少隔离恢复演练记录")
    if not shadow_acceptance_met:
        g2_reasons.append("30 个自然日影子观察窗口尚未达标")
    if not demo_execution_authorized:
        g2_reasons.append("尚未取得模拟执行明确授权")

    if not g1_ok:
        g2_status = GateStatus.FAILED
    elif not g2_reasons:
        g2_status = GateStatus.PASSED
    elif shadow_acceptance_met is False and not legacy_audit_blocks_release and open_discrepancies_count == 0:
        g2_status = GateStatus.INSUFFICIENT_EVIDENCE
    else:
        g2_status = GateStatus.FAILED
    gate2 = _row(
        gate="ENTER_DEMO_EXECUTION",
        market="PORTFOLIO",
        rule_version=rule_version,
        date_range=date_range,
        evidence_ref="reports/m1_t01_t03/t03_legacy_audit_report.md + shadow_report",
        status=g2_status,
        failure_reason="; ".join(g2_reasons),
        reviewer=reviewer,
    )

    # Gate 3: Per-Market Small Live Review
    per_market_decisions: dict[str, dict[str, Any]] = {}
    for m in ("A_SHARE", "BTC", "US_STOCK"):
        info = mv.get(m)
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
        if verdict == "CONTINUE_SHADOW" and g2_status == GateStatus.PASSED and not caveats:
            st = GateStatus.PASSED
            reason = ""
        elif verdict == "PAUSE":
            st = GateStatus.FAILED
            reason = str(info.get("reason", "策略成本后期望不稳定，暂停该市场"))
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
            evidence_ref=str(info.get("evidence_ref", "reports/release_eb85e49/replay.zip")),
            status=st,
            failure_reason=reason,
            reviewer=reviewer,
        )

    # Gate 4: Pre-Live Real Funds Hard Lock (ALWAYS stays LOCKED without explicit human authorization)
    all_markets_ok = all(d["status"] == GateStatus.PASSED.value for d in per_market_decisions.values())
    gate4 = _row(
        gate="PRE_LIVE_REAL_FUNDS",
        market="PORTFOLIO",
        rule_version=rule_version,
        date_range=date_range,
        evidence_ref="manual_human_signoff_required",
        status=GateStatus.PASSED if (real_funds_authorized and all_markets_ok and g2_status == GateStatus.PASSED) else GateStatus.FAILED,
        failure_reason=(
            ""
            if (real_funds_authorized and all_markets_ok and g2_status == GateStatus.PASSED)
            else "默认维持实盘硬锁：必须完成前置阶段、明确资金/亏损上限并取得人工独立授权"
        ),
        reviewer=reviewer,
    )

    return {
        "generated_at_utc": now_iso,
        "rule_version": rule_version,
        "date_range": date_range,
        "auto_modifies_config": False,
        "auto_enables_trading": False,
        "gates": [gate1, gate2, gate4],
        "markets": per_market_decisions,
        "overall_recommendation": (
            "READY_FOR_SHADOW_OBSERVATION"
            if gate1["status"] == GateStatus.PASSED.value and gate2["status"] != GateStatus.PASSED.value
            else ("READY_FOR_DEMO_EXECUTION" if gate2["status"] == GateStatus.PASSED.value and gate4["status"] != GateStatus.PASSED.value else "OFFLINE_RESEARCH_ONLY")
        ),
    }
