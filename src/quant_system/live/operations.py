"""Independent health, scan and protection tracking for the single-worker deployment."""

from datetime import datetime, timezone
from threading import Lock, RLock

from quant_system.execution.okx_adapter import OKXExecutionAdapter
from quant_system.execution.oms import PositionReconciler
from quant_system.risk.exchange import account_drawdown


def now():
    return datetime.now(timezone.utc).isoformat()


class Operations:
    def __init__(self, cfg, ledger, env):
        self.cfg = cfg
        self.ledger = ledger
        self.env = env
        self.execution = RLock()
        self.scanning = Lock()
        self.research = Lock()
        self.scan_status = {"state": "WAITING"}
        self.monitor = {"state": "WAITING"}

    def scan(self, scanner_or_runner, **kwargs):
        if not self.scanning.acquire(blocking=False):
            raise BlockingIOError("已有扫描任务，请等待本轮结束")
        self.scan_status = {**self.scan_status, "state": "RUNNING", "started_at": now()}
        try:
            result = (
                scanner_or_runner.scan_all(**kwargs)
                if hasattr(scanner_or_runner, "scan_all")
                else scanner_or_runner(**kwargs)
            )
            self.scan_status = {
                "state": "DEGRADED" if result.get("data_gaps") else "OK",
                "completed_at": now(),
                "gaps": len(result.get("data_gaps", [])),
                "candidates": len(result.get("entry_signals", [])),
                "trigger_type": result.get("trigger_type", "MANUAL"),
                "recovery_only": bool(result.get("recovery_only", False)),
                "job_ids": result.get("job_ids", {}),
            }
            return result
        except Exception as exc:
            self.scan_status = {
                "state": "FAILED",
                "failed_at": now(),
                "error": type(exc).__name__,
            }
            raise
        finally:
            self.scanning.release()

    def watch(self):
        with self.execution:
            creds = self.env.load_okx()
            if not creds.is_configured or self.cfg.system.environment == "research":
                self.monitor = {"state": "DISABLED", "checked_at": now()}
                return
            try:
                adapter = OKXExecutionAdapter(creds)
                rec = PositionReconciler(self.cfg, self.ledger, adapter).reconcile(
                    push_wechat=True
                )
                drawdown = account_drawdown(
                    self.ledger,
                    creds,
                    float(adapter.get_account_balance()["total_eq_usd"]),
                )
                fw = self.cfg.framework
                limit = (
                    fw.tony_account_halt_drawdown_pct
                    if fw.tony_canonical_mode
                    else fw.drawdown_halt_pct
                )
                blocked = drawdown >= limit
                if blocked:
                    self.ledger.save_okx_auto_config({"enabled": False})
                self.monitor = {
                    "state": "RISK_BLOCK" if blocked else rec["status"],
                    "checked_at": now(),
                    "drawdown_pct": round(100 * drawdown, 3),
                    "simulated": creds.simulated,
                }
            except Exception as exc:
                self.monitor = {
                    "state": "UNKNOWN",
                    "checked_at": now(),
                    "error": type(exc).__name__,
                }
                self.ledger.save_okx_auto_config({"enabled": False})

    def summary(self):
        return {
            "scan": self.scan_status,
            "monitor": self.monitor,
            "research_running": self.research.locked(),
            "notifications": self.ledger.get_webhook_config()["enabled"],
        }
