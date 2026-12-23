"""Daily WeChat Closing Digest Reporter (P2): wealth, regimes, policy polarity, reconciliation, and data health."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from quant_system.core.config import AppConfig
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import NotificationDispatcher


class DailyDigestReporter:
    """Formats and dispatches a concise daily portfolio & health report to WeChat."""

    def __init__(self, config: AppConfig, ledger: PortfolioLedger) -> None:
        self.config = config
        self.ledger = ledger

    def build_digest(
        self,
        global_summary: dict[str, Any],
        regimes: dict[str, Any],
        quality_audit: dict[str, Any],
        reconcile_report: dict[str, Any] | None,
        open_positions_count: int,
        actionable_signals_count: int,
    ) -> tuple[str, str]:
        date_str = datetime.now().strftime("%Y-%m-%d")
        ks = self.ledger.get_kill_switch()
        title = f"量化系统每日复盘日报 | {date_str}"

        regime_lines = []
        for m in ("A_SHARE", "US_STOCK", "COMMODITY", "BTC"):
            r = regimes.get(m)
            if not r:
                continue
            regime_lines.append(
                f"  - **{m}**: `{r['regime']}` (ER={r['efficiency_ratio']}, 政策=`{r.get('policy_polarity_zh', '中性')}`)"
            )

        rec_str = reconcile_report.get("summary", "未执行") if reconcile_report else "未执行对账"
        dq_str = f"`{quality_audit.get('overall_status', 'UNKNOWN')}` (健康 {quality_audit.get('healthy_count', 0)}/{quality_audit.get('total_symbols', 0)})"
        warnings = []
        if ks.get("active"):
            warnings.append("已开启急停")
        if self.ledger.get_safe_mode().get("safe_mode"):
            warnings.append("安全模式")
        if not self.ledger.get_okx_auto_config()["enabled"]:
            warnings.append("自动交易关闭")
        if self.ledger.pending_exits():
            warnings.append("存在待处理退出")
        if not self.ledger.get_webhook_config()["enabled"]:
            warnings.append("通知关闭")
        if not reconcile_report or reconcile_report.get("status") != "MATCHED":
            warnings.append("对账未通过")
        else:
            try:
                checked = datetime.fromisoformat(reconcile_report["checked_at"].replace("Z","+00:00"))
                if not 0 <= (datetime.now(checked.tzinfo)-checked).total_seconds() <= 360:
                    warnings.append("对账过期")
            except (ValueError,KeyError,TypeError):
                warnings.append("对账时间未知")
        if quality_audit.get("overall_status")!="HEALTHY" or global_summary.get("gap_count"):
            warnings.append("行情需要核实")
        ks_str = " · ".join(warnings) or "运行正常"

        exits = self.ledger.pending_exits()
        pending = "、".join(f"{x['symbol']} {x['pending_exit']}" for x in exits) or "无"
        body = (
            f"- **OKX 账户权益折算**: `¥{global_summary.get('total_wealth_cny', 0):,.2f}` "
            f"(未实现盈亏 `${global_summary.get('okx_demo_unrealized_pnl_usd', 0):+,.2f}`)\n"
            f"- **持仓 / 规则通过信号**: `{open_positions_count}` 在途持仓 / `{actionable_signals_count}` 规则通过信号\n"
            f"- **等待观察 / 数据缺口**　{global_summary.get('watch_count', 0)} / {global_summary.get('gap_count', 0)}\n"
            f"- **本地仍未平仓的退出提示**　{pending}\n"
            f"- **三市场大势与政策**:\n" + "\n".join(regime_lines) + "\n"
            f"- **本地 vs OKX 对账**: {rec_str}\n"
            f"- **数据质量健康**: {dq_str}\n"
            f"- **系统状态**: {ks_str}"
        )
        return title, body

    def send_digest(
        self,
        global_summary: dict[str, Any],
        regimes: dict[str, Any],
        quality_audit: dict[str, Any],
        reconcile_report: dict[str, Any] | None,
        open_positions_count: int,
        actionable_signals_count: int,
        force: bool = True,
    ) -> dict[str, Any]:
        title, body = self.build_digest(
            global_summary, regimes, quality_audit, reconcile_report, open_positions_count, actionable_signals_count
        )
        dispatcher = NotificationDispatcher(self.ledger.get_webhook_config())
        delivered = dispatcher.dispatch(title, body, level="INFO", force=force, is_battle_report=True)
        alert = self.ledger.record_alert(
            market="GLOBAL",
            symbol="DAILY_DIGEST",
            alert_type="DAILY_DIGEST",
            severity="INFO",
            title=title,
            message=body,
            delivered_channels=delivered,
        )
        return {"title": title, "body": body, "delivered_channels": delivered, "alert_id": alert["alert_id"]}

    def send_battle_report(
        self,
        *,
        slot_label: str,
        playbook: dict[str, Any],
        reconcile_report: dict[str, Any] | None = None,
        fx_status: dict[str, Any] | None = None,
        funding_status: dict[str, Any] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Dispatch concise twice-daily trader battle card (`08:10` 1Dutc Close & `15:25` A-Share Post-Close)."""
        date_str = datetime.now().strftime("%Y-%m-%d")
        counts = playbook.get("counts") or {}
        title = f"YC_Trading 极简作战卡 ({slot_label}) | {date_str}"

        exits_txt = (
            "、".join(f"{x['symbol']}({x['action_reason']})" for x in (playbook.get("must_exit") or [])[:4])
            or "无待平仓"
        )
        be_txt = (
            "、".join(f"{x['symbol']}→保本{x['recommended_stop']}" for x in (playbook.get("move_to_breakeven") or [])[:4])
            or "无待推保本"
        )
        cands = playbook.get("top_new_candidates") or []
        cand_txt = (
            "；".join(
                f"{c['symbol']}{c['name']}({c['industry']}·限追≤{c['max_chase_open_price']}·{c['suggested_lot_qty']:g}股/张)"
                for c in cands[:4]
            )
            or "无新开仓信号（安心空仓/持仓等待）"
        )
        rec_st = (reconcile_report or {}).get("status") or "UNVERIFIED"
        fx_usd = ((fx_status or {}).get("rates") or {}).get("USD", self.config.fx_to_base("USD"))
        fund_cnt = (funding_status or {}).get("archived_contracts", 0)

        body = (
            f"- **1. 必卖/离场 (`{counts.get('must_exit', 0)}`)**: {exits_txt}\n"
            f"- **2. 待推+{playbook.get('breakeven_trigger_r', 2.5):g}R保本 (`{counts.get('move_to_breakeven', 0)}`)**: {be_txt}\n"
            f"- **3. 新开仓候选 (`{counts.get('top_new_candidates', 0)}`)**: {cand_txt}\n"
            f"- **4. 对账与底座**: 对账 `{rec_st}` · 汇率 `USD/CNY={fx_usd}` · 资金费归档 `{fund_cnt}` 合约 · 规则 `{playbook.get('rule_version')}`"
        )
        dispatcher = NotificationDispatcher(self.ledger.get_webhook_config())
        delivered = dispatcher.dispatch(title, body, level="INFO", force=force, is_battle_report=True)
        alert = self.ledger.record_alert(
            market="GLOBAL",
            symbol="BATTLE_REPORT",
            alert_type="BATTLE_REPORT",
            severity="INFO",
            title=title,
            message=body,
            delivered_channels=delivered,
        )
        return {"title": title, "body": body, "delivered_channels": delivered, "alert_id": alert["alert_id"]}
