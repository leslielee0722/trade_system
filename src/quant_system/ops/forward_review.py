"""Forward Observation & Per-Market Review Report Generator (T28).

Strictly read-only: NEVER mutates config, DBs, or trading switches.
Forbids masking an individual market failure with consolidated portfolio profitability.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
from pathlib import Path
from typing import Any

from quant_system.core.config import AppConfig
from quant_system.live.shadow_runner import ShadowObservationStore
from quant_system.ops.readiness_report import build_readiness_report_from_disk


def render_forward_review_markdown(
    cfg: AppConfig,
    *,
    data_dir: str | Path | None = None,
    reports_dir: str | Path | None = None,
    evidence_dir: str | Path | None = None,
    deployment_commit: str | None = None,
    as_of_utc: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build T28 `forward_review.md` and structured JSON payload strictly read-only."""
    d_dir = Path(data_dir) if data_dir is not None else Path(cfg.system.data_dir)
    r_dir = Path(reports_dir) if reports_dir is not None else Path(cfg.system.reports_dir)
    now_iso = as_of_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    readiness = build_readiness_report_from_disk(
        cfg,
        data_dir=d_dir,
        reports_dir=r_dir,
        evidence_dir=evidence_dir,
        deployment_commit=deployment_commit,
        as_of_utc=now_iso,
    )
    from quant_system.ops.evidence_loader import validate_controlled_g1_evidence

    en_m = sorted(m.value for m, mc in cfg.markets.items() if mc.enabled)
    dis_m = sorted(m.value for m, mc in cfg.markets.items() if not mc.enabled)
    g1_ev = validate_controlled_g1_evidence(
        cfg,
        reports_dir=r_dir,
        evidence_dir=evidence_dir,
        as_of_utc=now_iso,
    )
    shadow = ShadowObservationStore.inspect_readonly(
        d_dir / "shadow_ledger.db",
        enabled_markets=en_m,
        disabled_markets=dis_m,
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        as_of_utc=now_iso,
        ledger_db_path=d_dir / "ledger.db",
        expected_g1_evidence_sha256=g1_ev.get("sha256"),
        controlled_g1_evidence=g1_ev,
    )

    prog = shadow["observation_progress"]
    integ = shadow["integrity"]
    bmeta = shadow.get("batch_metadata") or {}
    lines = [
        "# T28 分市场前向观察与模拟准入评审报告",
        "",
        f"- 评审时间 (UTC): `{now_iso}` | 环境: `{cfg.system.environment}` | 提交: `{deployment_commit or 'local'}`",
        f"- 生效规则: `{cfg.framework.rule_version}` | 配置摘要: `{cfg.config_hash()}`",
        f"- 总体建议: **`{readiness['overall_recommendation']}`**（`auto_modifies_config=False`, `auto_enables_trading=False`）",
        "",
        "## 一、阶段门禁状态",
        "",
        "| 阶段 | 状态 | 证据引用 | 阻断或缺失项 |",
        "|---|---|---|---|",
    ]
    for g in readiness["gates"]:
        lines.append(f"| `{g['gate']}` | `{g['status']}` | `{g['evidence_ref']}` | {g['failure_reason'] or '无'} |")

    cm_prog_str = (
        "已停用 (NOT_APPLICABLE)"
        if "COMMODITY" in dis_m
        else f"{prog.get('commodity_daily_windows', 0)} / {prog.get('required_commodity_days', 0)}"
    )
    us_prog_str = (
        "已停用 (NOT_APPLICABLE)"
        if "US_STOCK" in dis_m
        else f"{prog['us_trading_days']} / {prog['required_us_days']}"
    )
    lines.extend([
        "",
        "## 二、影子观察窗口进度（严格按当前版本与 G1 准入批次隔离）",
        "",
        f"- 批次 ID: `{shadow['batch_id']}` | 批次类型: `{bmeta.get('batch_kind', 'DIAGNOSTIC')}` | G1 获准时间(UTC): `{bmeta.get('g1_approved_at_utc') or '未固化'}`",
        f"- G1 证据摘要: `{(bmeta.get('g1_evidence_sha256') or '无')[:16]}` | 证据有效期至: `{bmeta.get('g1_evidence_expires_at_utc') or '默认30天'}`（剩余 `{bmeta.get('g1_evidence_days_remaining')}` 天，过期=`{bmeta.get('g1_evidence_expired', False)}`，禁止自动续期）",
        f"- 准入前诊断窗口（不计入本批、不阻断本批）: `{shadow.get('pre_g1_diagnostic_windows_count', 0)}` | 旧版未归属窗口: `{shadow['legacy_unattributed_windows_count']}`",
        f"- 连续自然日跨度(按实际收盘日): `{prog.get('natural_calendar_span_days', prog['calendar_span_days'])} / {prog['required_calendar_days']}`（自然日覆盖 `{prog.get('natural_calendar_days_covered', prog['calendar_days'])}` 天 | 目标交易日跨度 `{prog.get('target_date_span_days', 0)}` 天）",
        (
            f"- A 股有效交易日: `{prog['a_share_trading_days']} / {prog['required_a_share_days']}`"
            f" | BTC 日线窗口: `{prog['btc_daily_windows']} / {prog['required_btc_days']}`"
            f" | 大宗商品窗口: `{cm_prog_str}`"
            f" | 美股: `{us_prog_str}`"
        ),
        f"- 演练核验(主账本联动复核): 计划重启=`{prog['planned_restart_drill_passed']}` | 隔离断网=`{prog['isolated_disconnect_drill_passed']}`",
        f"- 正式验收结论: `shadow_acceptance_met={shadow['shadow_acceptance_met']}` | 阻断原因: `{'; '.join(shadow.get('acceptance_blocking_reasons') or []) or '无'}`",
        f"- 完整性: 未解释缺失=`{integ['unexplained_missing']}` | 日历未知=`{integ['calendar_unknown_windows']}` | 重复意图=`{integ['duplicate_intents']}` | 决策比对状态=`{integ['decision_diff_status']}`",
        "",
        "## 三、逐市场独立评审结论（严禁用组合总盈利抵消单市场失败）",
        "",
        "| 市场 | 影子覆盖状态 | 准入判定 | 依据与下一次复核条件 |",
        "|---|---|---|---|",
    ])
    for m_key in sorted(readiness["markets"].keys()):
        mr = readiness["markets"][m_key]
        ms = shadow["markets"].get(m_key, {})
        cov_str = (
            "NOT_APPLICABLE"
            if ms.get("status") == "NOT_APPLICABLE"
            else f"按时={ms.get('on_time_rate_pct')}% / 最终={ms.get('final_coverage_rate_pct')}% (缺={ms.get('still_missing', 0)})"
        )
        lines.append(f"| `{m_key}` | {cov_str} | `{mr['status']}` | {mr['failure_reason'] or '满足复核条件'} |")

    lines.extend([
        "",
        "## 四、未决证据清单",
        "",
        f"- 缺失文件: `{readiness['evidence_inventory'].get('missing', [])}`",
        f"- 损坏文件: `{readiness['evidence_inventory'].get('corrupt', [])}`",
        f"- 过期文件: `{readiness['evidence_inventory'].get('expired', [])}`",
    ])
    return "\n".join(lines) + "\n", {"readiness": readiness, "shadow": shadow}
