"""Offline acceptance tests for the live discipline workflow."""

from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest
import yaml
from fastapi.testclient import TestClient

from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.live import ledger as ledger_module
from quant_system.live.discipline import (
    big_winners,
    closes,
    evidence,
    portfolio_exposure,
)
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scanner import LiveSignalScanner
from quant_system.risk.pre_trade import PreTradeRiskGate

BTC = Market.BTC
SYMBOL = "BTC/USDT"
PLAN = {"reason": "区间突破", "invalidation": "跌回区间", "exit_rule": "MA20"}


@pytest.fixture
def ledger(tmp_path):
    cfg = load_config("config/default.yaml")
    cfg.risk.cooldown_bars = 5  # Explicitly exercise loss-streak cooldown countdown logic
    return PortfolioLedger(tmp_path / "paper.db", cfg)


def open_trade(ledger):
    return ledger.open_manual_position(
        BTC, SYMBOL, Direction.LONG, 100, 1, 95, plan=PLAN
    )["position_id"]


def account(ledger):
    return next(a for a in ledger.get_market_accounts() if a["market"] == BTC.value)


def can_add(ledger):
    return (
        PreTradeRiskGate(ledger.config, ledger)
        .check_order(
            BTC,
            "BTC-USDT-SWAP",
            Direction.LONG,
            0.1,
            1,
            95,
            105,
            symbol=SYMBOL,
            is_addon=True,
        )
        .passed
    )


def test_loss_lock_counts_only_distinct_completed_bars_and_survives_restart(
    ledger, monkeypatch
):
    monkeypatch.setattr(ledger_module, "_utc_now_iso", lambda: "2025-01-01T00:00:00Z")
    for _ in range(3):
        pid = open_trade(ledger)
        ledger.close_manual_position(pid, 97, close_ratio=0.5)
        assert not account(ledger)["cooldown_until"]
        ledger.close_manual_position(pid, 96)
    assert not can_add(ledger)
    ledger = PortfolioLedger(ledger.db_path, ledger.config)
    stamps = [f"2025-01-01T{h:02}:00:00Z" for h in range(0, 24, 4)]
    monkeypatch.setattr(ledger_module, "_utc_now_iso", lambda: "2025-01-01T19:59:59Z")
    for _ in range(2):
        ledger.advance_cooldown(BTC, stamps * 2)
        assert account(ledger)["loss_bars_left"] == 1
    ledger.activate_manual_cooldown(BTC, 1)
    monkeypatch.setattr(ledger_module, "_utc_now_iso", lambda: "2025-01-01T20:00:00Z")
    ledger.advance_cooldown(BTC, stamps)
    assert account(ledger)["loss_bars_left"] == 0
    assert not can_add(ledger)
    monkeypatch.setattr(ledger_module, "_utc_now_iso", lambda: "2999-01-01T00:00:00Z")
    ledger.advance_cooldown(BTC, [])
    assert can_add(ledger)


def test_exchange_close_conventions():
    dates = ["2025-01-06", "2025-07-07"]
    assert closes(dates, Market.US_STOCK, Timeframe.D1).hour.tolist() == [21, 20]
    assert closes(dates, Market.A_SHARE, Timeframe.D1).hour.tolist() == [7, 7]
    assert closes(dates, BTC, Timeframe.H4).hour.tolist() == [4, 4]


def test_exit_flag_survives_partial_close_and_blocks_add_only(ledger):
    pid = open_trade(ledger)
    ledger.flag_exit(pid, "触及止损")
    ledger.update_position_stop(pid, 96)
    ledger.close_manual_position(pid, 96, close_ratio=0.5)
    assert ledger.pending_exits()[0]["position_id"] == pid
    assert not can_add(ledger)
    ledger.close_manual_position(pid, 95)
    assert not ledger.pending_exits()
    assert can_add(ledger)


def test_plan_survives_add_and_review_rejects_open_trade(tmp_path, monkeypatch):
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    cfg = load_config("config/v2.8_frozen.yaml")
    cfg.system.data_dir = str(tmp_path)
    config = tmp_path / "test.yaml"
    config.write_text(yaml.safe_dump(cfg.model_dump(mode="json")))
    client = TestClient(
        create_app(config, enable_scheduler=False, env_path=tmp_path / "empty.env")
    )
    payload = {
        "market": "BTC",
        "symbol": SYMBOL,
        "direction": "LONG",
        "entry_price": 100,
        "quantity": 1,
        "stop_price": 95,
        "plan": PLAN,
    }
    pid = client.post("/api/positions", json=payload).json()["position_id"]
    url = f"/api/positions/{pid}/review"
    review = {"label": "规则违规", "lesson": "下次先确认再加仓"}
    assert client.put(url, json=review).status_code == 404
    book = PortfolioLedger(tmp_path / "ledger.db", cfg)
    book.pyramid_add_position(pid, 110, 0.25, new_stop_price=103)
    book.close_manual_position(pid, 115)
    assert client.put(url, json={**review, "lesson": "  "}).status_code == 422
    assert client.put(url, json=review).status_code == 200
    trade = client.get("/api/positions?status=CLOSED").json()[0]
    assert trade["plan"]["initial_entry"] == 100
    assert trade["plan"]["risk_amount"] == 5
    assert trade["plan"]["reason"] == PLAN["reason"]
    assert trade["realized_pnl"] > 0
    assert trade["review"]["label"] == "规则违规"


def test_winner_share_excludes_adds_and_losses(ledger):
    def trade(r, pnl, add=False):
        return SimpleNamespace(
            add_on_flag=add, r_multiple=r, realized_pnl=pnl, currency="USD"
        )

    rows = big_winners(
        [trade(5, 30), trade(1, 10), trade(-2, -5), trade(10, 60, True)], ledger.config
    )
    assert [row["count"] for row in rows] == [1, 1, 0]
    assert rows[0]["sample"] == 3
    assert rows[0]["profit_share_pct"] == 75
    assert big_winners([], ledger.config)[0]["profit_share_pct"] is None


def test_breakout_evidence_uses_previous_atr_and_is_descriptive():
    bars = pd.DataFrame(
        {"open": [99, 100], "high": [100, 102], "low": [98, 99], "close": [99, 100.5]}
    )
    ind = pd.DataFrame({"atr14": [2, 50], "hh20": [99, 100], "ll20": [98, 98]})
    sig = SimpleNamespace(
        timestamp=1,
        direction=Direction.LONG,
        module="TREND_BREAKOUT",
        setup_type="BREAKOUT",
        volatility_regime="HIGH_VOL",
    )
    assert evidence(sig, bars, ind) == {
        "breakout_atr": 0.25,
        "counterpoints": ["上影线偏长", "突破幅度较小", "波动偏高"],
    }


def test_missing_mark_is_not_silently_treated_as_flat(ledger):
    pid = open_trade(ledger)
    cfg = ledger.config
    assert portfolio_exposure(ledger, cfg, None, BTC, SYMBOL)[3]
    snap = {"position_monitors": [{"position_id": pid, "mark_price": 105}]}
    equity, risk, idea, missing = portfolio_exposure(ledger, cfg, snap, BTC, SYMBOL)
    assert equity > 0 and not missing
    assert risk == idea == 5 * cfg.fx_to_base(cfg.markets[BTC].currency)


def series(index):
    prices = np.linspace(100, 130, len(index))
    return pd.DataFrame(
        {
            "open": prices - 0.2,
            "high": prices + 1,
            "low": prices - 1,
            "close": prices,
            "volume": 1000,
        },
        index=index,
    )


def test_watch_only_completed_bars_no_budget_or_alerts(ledger):
    cfg = ledger.config
    cfg.framework.execution_timeframes["BTC"] = "4H"
    for m, market in cfg.markets.items():
        market.enabled = m == BTC
    today = pd.Timestamp.now(tz="UTC").tz_localize(None)
    daily = series(pd.date_range(end=today.normalize(), periods=180))
    intraday = series(pd.date_range(end=today.floor("4h"), periods=180, freq="4h"))
    intraday.iloc[-1] = [130, 155, 90, 150, 9000]
    wh = Mock()
    wh.load_ohlcv.side_effect = lambda *args, timeframe, **kw: (
        daily if timeframe == Timeframe.D1 else intraday
    )
    scanner = LiveSignalScanner(cfg, wh, ledger, policy_retriever=Mock())
    scanner.refresh_policies = Mock(return_value={})
    scan = scanner.scan_all(push_webhooks=False)
    assert scan["watchlist"]
    assert all(w["as_of"] == str(intraday.index[-2]) for w in scan["watchlist"])
    assert scan["entry_signals"] == []
    assert scan["portfolio_risk"]["reserved_total_risk_pct"] == 0
    assert not ledger.list_alerts()
    pid = open_trade(ledger)
    intraday.iloc[-1] = [130, 155, 90, 94, 9000]
    snap = scanner.scan_all(push_webhooks=False)
    assert snap["position_monitors"][0]["mark_price"] == 94
    assert ledger.pending_exits()[0]["position_id"] == pid


def test_pending_order_keeps_plan_and_reserves_only_remaining_contracts(ledger):
    import json

    row = ledger.create_oms_order(
        "demo1",
        BTC.value,
        SYMBOL,
        "BTC-USDT-SWAP",
        "LONG",
        "limit",
        4,
        95,
        1,
        True,
        ref_price=100,
        ct_val=0.1,
        plan=PLAN,
    )
    assert json.loads(row["plan_json"]) == PLAN
    ledger.update_oms_order(
        "demo1", "PARTIALLY_FILLED", filled_sz=1, avg_fill_price=100
    )
    assert not can_add(ledger)
    _, risk, idea, missing = portfolio_exposure(
        ledger, ledger.config, None, BTC, SYMBOL
    )
    assert not missing
    assert idea == risk == pytest.approx(3 * 0.1 * 5 * ledger.config.fx_to_base("USDT"))
    ledger.update_oms_order("demo1", "PARTIALLY_FILLED_CANCELED")
    assert not ledger.list_pending_oms_orders()


def test_legacy_text_lock_remains_until_explicit_review(ledger):
    with ledger._connect() as db:
        db.execute(
            "UPDATE market_accounts SET cooldown_until='LEGACY' WHERE market='BTC'"
        )
    book = PortfolioLedger(ledger.db_path, ledger.config)
    book.advance_cooldown(BTC, [])
    assert not can_add(book)
    book.reset_cooldown(BTC)
    assert can_add(book)
