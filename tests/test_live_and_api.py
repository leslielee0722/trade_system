"""Tests for SQLite PortfolioLedger guardrails, Webhook formatters, and FastAPI endpoints."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.core.models import ConvictionTier, Direction, Market, PolicyStance
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import ServerChanNotifier


def test_ledger_enforces_constitutional_guardrails(tmp_path: Path) -> None:
    cfg = load_config()
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)

    # 1. A-share SHORT strictly forbidden
    with pytest.raises(ValueError, match="forbids SHORT"):
        ledger.open_manual_position(Market.A_SHARE, "510300.SH", Direction.SHORT, 4.0, 1000.0, 4.2)

    # 2. Exceeding 5x leverage cap forbidden
    with pytest.raises(ValueError, match="exceeds"):
        ledger.open_manual_position(Market.BTC, "BTC/USDT", Direction.LONG, 80000.0, 0.1, 75000.0, leverage=10.0)

    # 3. Valid open + FORBID averaging down (浮亏加仓)
    pos = ledger.open_manual_position(
        Market.BTC, "BTC/USDT", Direction.LONG, 80000.0, 0.1, 76000.0, leverage=2.0, conviction_tier=ConvictionTier.HIGH
    )
    with pytest.raises(ValueError, match="NEVER add to a losing position"):
        ledger.pyramid_add_position(pos["position_id"], add_price=78000.0, add_quantity=0.05)

    # 4. Floating-profit pyramid add succeeds & enforces <= 1x base quantity
    with pytest.raises(ValueError, match="1.0x initial base quantity"):
        ledger.pyramid_add_position(pos["position_id"], add_price=84000.0, add_quantity=0.15)
    added = ledger.pyramid_add_position(pos["position_id"], add_price=84000.0, add_quantity=0.08, new_stop_price=80200.0)
    assert added["adds_count"] == 1
    assert added["stage"] == "CONFIRMED"
    assert abs(added["current_stop_price"] - 80200.0) < 1e-6

    # 5. Monotonic trailing stop cannot move backward
    with pytest.raises(ValueError, match="cannot be lowered"):
        ledger.update_position_stop(pos["position_id"], 79000.0)

    # 6. Policy switch & Profit Vault skim
    acct = ledger.set_policy_stance(Market.A_SHARE, PolicyStance.TAILWIND)
    assert acct["policy_switch"] == "TAILWIND"
    skimmed = ledger.skim_to_vault(Market.A_SHARE, 20000.0)
    assert abs(skimmed["vault_locked"] - 20000.0) < 1e-6

    # 7. Three consecutive losses trigger cooldown
    for i in range(3):
        p = ledger.open_manual_position(Market.US_STOCK, f"TEST{i}", Direction.LONG, 100.0, 10.0, 95.0)
        ledger.close_manual_position(p["position_id"], exit_price=95.0, exit_reason="INITIAL_STOP")
    us_acct = next(a for a in ledger.get_market_accounts() if a["market"] == "US_STOCK")
    assert us_acct["cooldown_until"] is not None


def test_wechat_notifier_and_fastapi_health() -> None:
    sc = ServerChanNotifier("SCT123456")
    assert sc.endpoint() == "https://sctapi.ftqq.com/SCT123456.send"

    app = create_app(enable_scheduler=False)
    client = TestClient(app)
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert "A_SHARE" in body["markets"]
    assert "s3_kama_adaptive" in body["registered_strategies"]

    wh = client.get("/api/webhooks")
    assert wh.status_code == 200
    wh_keys = set(wh.json().keys())
    assert {"enabled", "wecom_url", "serverchan_key", "pushplus_token", "scan_interval_minutes"} <= wh_keys
    assert "feishu_url" not in wh_keys and "dingtalk_url" not in wh_keys
