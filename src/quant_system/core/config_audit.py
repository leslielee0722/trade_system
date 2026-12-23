"""Persistent vs Transient Configuration Change Audit, Rollback & Open-Position Rule Lock (T07)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any
import uuid

from quant_system.core.config import AppConfig
from quant_system.live.ledger import PortfolioLedger


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_config_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, dict[str, Any]]:
    diff: dict[str, dict[str, Any]] = {}
    keys = sorted(set(before.keys()) | set(after.keys()))
    for k in keys:
        if before.get(k) != after.get(k):
            diff[k] = {"before": before.get(k), "after": after.get(k)}
    return diff


class ConfigAuditManager:
    """Records persistent vs transient config changes with full diff, operator, version & rollback trail."""

    def __init__(self, ledger: PortfolioLedger) -> None:
        self.ledger = ledger

    def apply_persistent_change(
        self,
        *,
        cfg: AppConfig,
        updates: dict[str, Any],
        operator: str,
        role: str,
        reason: str = "",
        rolled_back_from: str | None = None,
    ) -> dict[str, Any]:
        """Apply framework updates with audit trail; keeps safety lock active if open positions exist."""
        before_dump = cfg.framework.model_dump()
        old_hash = cfg.config_hash()

        for k, v in updates.items():
            if not hasattr(cfg.framework, k):
                raise ValueError(f"未知配置字段: {k}")
            setattr(cfg.framework, k, v)

        after_dump = cfg.framework.model_dump()
        new_hash = cfg.config_hash()
        diff = compute_config_diff(before_dump, after_dump)
        change_id = f"cfg_{uuid.uuid4().hex[:12]}"
        now = _utc_now()

        with self.ledger._connect() as conn:
            conn.execute(
                """
                INSERT INTO config_audit_log (
                    change_id, changed_at, operator, role, scope,
                    old_hash, new_hash, diff_json, reason, rolled_back_from
                ) VALUES (?, ?, ?, ?, 'PERSISTENT', ?, ?, ?, ?, ?)
                """,
                (change_id, now, operator, role, old_hash, new_hash, json.dumps(diff, ensure_ascii=False), reason, rolled_back_from),
            )
            # Persist active effective overrides in app_kv so restart reflects real effective values
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('effective_framework_overrides', ?, ?)",
                (json.dumps({k: after_dump[k] for k in diff.keys()}, ensure_ascii=False), now),
            )

        open_positions = self.ledger.list_positions(status="OPEN")
        lock_triggered = False
        if diff and open_positions:
            lock_triggered = True
            self.ledger.set_kill_switch(
                True,
                f"持仓期间规则变更 ({change_id}: {list(diff.keys())})，保持锁定直至核实",
                mode="BLOCK_NEW_ORDERS",
            )

        return {
            "change_id": change_id,
            "changed_at": now,
            "operator": operator,
            "role": role,
            "scope": "PERSISTENT",
            "old_hash": old_hash,
            "new_hash": new_hash,
            "diff": diff,
            "open_positions_locked": lock_triggered,
            "rolled_back_from": rolled_back_from,
        }

    def rollback_change(
        self,
        *,
        cfg: AppConfig,
        change_id: str,
        operator: str,
        role: str,
        reason: str = "ROLLBACK",
    ) -> dict[str, Any]:
        with self.ledger._connect() as conn:
            row = conn.execute("SELECT * FROM config_audit_log WHERE change_id = ?", (change_id,)).fetchone()
        if not row:
            raise KeyError(f"配置变更记录 {change_id} 不存在")
        diff = json.loads(row["diff_json"])
        revert_updates = {k: v["before"] for k, v in diff.items()}
        return self.apply_persistent_change(
            cfg=cfg,
            updates=revert_updates,
            operator=operator,
            role=role,
            reason=reason,
            rolled_back_from=change_id,
        )

    def list_changes(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.ledger._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM config_audit_log ORDER BY changed_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["diff"] = json.loads(d.pop("diff_json", "{}"))
            out.append(d)
        return out
