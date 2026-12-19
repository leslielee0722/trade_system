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
        for m in ("A_SHARE", "US_STOCK", "BTC"):
            r = regimes.get(m)
            if not r:
                continue
            regime_lines.append(
                f"  - **{m}**: `{r['regime']}` (ER={r['efficiency_ratio']}, 政策=`{r.get('policy_polarity_zh', '中性')}`)"
            )

        rec_str = reconcile_report.get("summary", "未执行") if reconcile_report else "未执行对账"
        dq_str = f"`{quality_audit.get('overall_status', 'UNKNOWN')}` (健康 {quality_audit.get('healthy_count', 0)}/{quality_audit.get('total_symbols', 0)})"
        ks_str = "🔴 已开启急停" if ks.get("active") else "🟢 正常运行"

        exits = self.ledger.pending_exits()
        pending = "、".join(f"{x['symbol']} {x['pending_exit']}" for x in exits) or "无"
        body = (
            f"- **全局总财富**: `¥{global_summary.get('total_wealth_cny', 0):,.2f}` "
            f"(累计 `{global_summary.get('total_return_pct', 0):+.2f}%` | 金库锁利 `¥{global_summary.get('vault_locked_cny', 0):,.2f}`)\n"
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
        delivered = dispatcher.dispatch(title, body, level="INFO", force=force)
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
