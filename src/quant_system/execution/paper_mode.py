"""Arm the four paper markets without reviving a manual pause or a risk halt."""

import json
from dataclasses import replace
from pathlib import Path

from quant_system._vendor.ptrade import core, service, store
from quant_system._vendor.ptrade.config import AccountConfig, load_config
from quant_system.core.models import Market
from quant_system.live.ledger import _utc_now_iso


def enable_paper_markets(ledger, creds, *, resume=False):
    config = ledger.config
    if config.system.environment != "paper" or not creds.simulated:
        raise ValueError("只允许在模拟环境启用自动交易")
    if (
        ledger.get_kill_switch()["active"]
        or ledger.get_safe_mode()["safe_mode"]
        or ledger.get_scan_drain()["active"]
        or ledger.credit_in_doubt()
    ):
        raise ValueError("风险锁生效或存在待核对交易，未恢复模拟自动交易")
    enabled = [
        m.value
        for m in (Market.BTC, Market.US_STOCK, Market.COMMODITY)
        if m in config.markets and config.markets[m].enabled
    ]
    changes = {}
    if Market.A_SHARE in config.markets and config.markets[Market.A_SHARE].enabled:
        account = replace(
            load_config(str(Path(config.system.data_dir) / "credit_paper")),
            account=AccountConfig(
                initial_cash=config.markets[Market.A_SHARE].initial_capital
            ),
        )
        with store.state_lock(account):
            if store.read_state(account) is None:
                if Path(store.ledger_path(account)).exists():
                    raise ValueError("A 股账户缺失，已保留原流水")
                store.save_state(account, core.new_state(account), source="quant-paper")
            if not service.consistency(account)["consistent"]:
                raise ValueError("A 股模拟账户与流水不一致")
            changes["credit_auto"] = {"enabled": True}
    if enabled and creds.is_configured:
        changes["okx_auto"] = {"enabled": True, "allowed_markets": enabled}
    with ledger._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for key, patch in changes.items():
            row = conn.execute(
                "SELECT value_json FROM app_kv WHERE key=?", (key,)
            ).fetchone()
            current = json.loads(row[0]) if row else {}
            # Expand earlier market subsets, but leave an explicit pause in place.
            if not resume and "enabled" in current and current["enabled"] is not True:
                continue
            if all(current.get(k) == v for k, v in patch.items()):
                continue
            conn.execute(
                "INSERT OR REPLACE INTO app_kv VALUES (?,?,?)",
                (key, json.dumps({**current, **patch}), _utc_now_iso()),
            )
    return {
        "credit": ledger.credit_enabled(),
        "okx": ledger.get_okx_auto_config()["enabled"],
        "configured": creds.is_configured,
        "markets": enabled,
    }
