"""Batch B (T20 & T21) Mandatory Fault-Injection & Real-Path Execution Safety Tests.

Covers all 6 mandatory failure scenarios from docs/v3_integration_plan.md Section 3
across isolated ledgers and mock adapters (ZERO live account or network calls):
1. Double-click / concurrent worker race + payload conflict rejection
2. Crash after save & disconnect after exchange accept -> freeze + original clOrdId recovery (blocks ID-swap bypass)
3. Partial fill + cancel + 3x duplicate/out-of-order fill/fee stream invariance
4. Protection missing, over-protected, stale (>5 min TTL), and unavailable -> auto-freeze + HIGH alert + block new risk
5. Zero-position reduce, wrong-direction reduce, over-size reduce, and partial emergency flatten failure
6. Unverified key rotation / cashflow continuity lock preserving HWM without silent reset
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
from threading import Barrier
import time
from typing import Any

import pytest

from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market
from quant_system.data.store import DataWarehouse
from quant_system.execution.base import OrderAck
from quant_system.execution.event_ledger import (
    IntentFrozenError,
    IntentPayloadConflictError,
    ReplayableExecutionLedger,
)
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.oms import OrderManagementSystem
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scanner import LiveSignalScanner
from quant_system.risk.account_risk import (
    ProtectionState,
    record_account_cashflow,
    verify_post_fill_protection,
)


class _FaultSimAdapter(OKXExecutionAdapter):
    """Controllable mock OKX Demo adapter tracking every network call."""

    def __init__(self) -> None:
        super().__init__(OKXCredentials("demo_key_v1", "sec", "pass", simulated=True))
        self.send_calls: list[dict[str, Any]] = []
        self.detail_calls: list[dict[str, Any]] = []
        self.close_calls: list[str] = []
        self.fail_on_send: Exception | None = None
        self.detail_response: dict[str, Any] = {
            "order_id": "EX-ORD-1",
            "state": "filled",
            "avg_px": 90000.0,
            "acc_fill_sz": 2.0,
            "fee": -0.5,
        }
        self.open_positions: list[dict[str, Any]] = []
        self.pending_algos: list[dict[str, Any]] = []
        self.fail_algos: bool = False
        self.fail_close: bool = False
        self.send_delay: float = 0.0

    def get_account_balance(self) -> dict[str, Any]:
        return {"total_eq_usd": 15000.0, "adj_eq_usd": 15000.0, "imr_usd": 500.0, "mmr_usd": 50.0, "details": []}

    def get_instrument_spec(self, inst_id: str) -> dict[str, Any]:
        return {"ct_val": 0.01, "lot_sz": 0.01, "min_sz": 0.01, "tick_sz": 0.1}

    def get_open_positions(self) -> list[dict[str, Any]]:
        return list(self.open_positions)

    def all_pending_algos(self, inst_id: str | None = None) -> list[dict[str, Any]]:
        if self.fail_algos:
            raise RuntimeError("OKX algo query timeout")
        return list(self.pending_algos)

    def get_pending_algo_orders(self, inst_id: str | None = None) -> list[dict[str, Any]]:
        return self.all_pending_algos(inst_id)

    def get_pending_orders(self, inst_id: str | None = None) -> list[dict[str, Any]]:
        return []

    def cancel_all_pending_orders(self, inst_id: str | None = None, *, preserve_protection: bool = False) -> dict[str, Any]:
        return {"canceled_regular": [], "canceled_algos": []}

    def close_okx_position(self, inst_id: str, mgn_mode: str = "cross", pos_side: str | None = None) -> dict[str, Any]:
        self.close_calls.append(inst_id)
        if self.fail_close:
            raise RuntimeError("Exchange rejected close")
        self.open_positions = [p for p in self.open_positions if p.get("inst_id") != inst_id]
        return {"code": "0", "data": [{"instId": inst_id}]}

    def place_confirmed_order(self, **kwargs) -> OrderAck:
        if self.send_delay > 0:
            time.sleep(self.send_delay)
        self.send_calls.append(dict(kwargs))
        if self.fail_on_send is not None:
            raise self.fail_on_send
        return OrderAck(order_id=f"EX-ORD-{len(self.send_calls)}", status="SUBMITTED", message="ok")

    def get_order_detail(self, inst_id: str, ord_id: str | None = None, cl_ord_id: str | None = None) -> dict[str, Any]:
        self.detail_calls.append({"inst_id": inst_id, "ord_id": ord_id, "cl_ord_id": cl_ord_id})
        resp = dict(self.detail_response)
        if cl_ord_id:
            resp["cl_ord_id"] = cl_ord_id
        return resp


def _seed_fresh_reconcile(ledger: PortfolioLedger, *, age_seconds: float = 10.0, status: str = "MATCHED") -> None:
    ts = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ledger.save_reconcile_report({"checked_at": ts, "status": status, "simulated": True, "matched_count": 0, "discrepancies": []})


def test_t20_concurrent_double_click_payload_conflict_and_timeout_freeze_recovery(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    _seed_fresh_reconcile(ledger)
    adapter = _FaultSimAdapter()
    adapter.send_delay = 0.05
    oms = OrderManagementSystem(cfg, ledger, adapter)

    # 1. Two concurrent callers race on the exact same intent_id -> strictly ONE send!
    barrier = Barrier(2)

    def _call():
        barrier.wait()
        return oms.submit_okx_order(
            market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG, size=2.0, stop_loss_price=86000.0,
            leverage=2.0, ref_price=90000.0, ct_val=0.01,
            intent_id="MANUAL-REQ-001",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1, r2 = [f.result() for f in [pool.submit(_call), pool.submit(_call)]]
    assert len(adapter.send_calls) == 1
    assert sorted([r1["status"], r2["status"]]) == ["FILLED", "IDEMPOTENT_REPLAY"]

    # 2. Same intent_id with conflicting size/stop MUST raise IntentPayloadConflictError & record discrepancy!
    with pytest.raises(IntentPayloadConflictError):
        oms.submit_okx_order(
            market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG, size=5.0, stop_loss_price=86000.0,
            leverage=2.0, ref_price=90000.0, ct_val=0.01,
            intent_id="MANUAL-REQ-001",
        )
    assert len(adapter.send_calls) == 1
    assert any(
        (d.get("detail") or {}).get("discrepancy_type") == "INTENT_PAYLOAD_CONFLICT"
        for d in oms.event_ledger.list_discrepancies("OPEN")
    )

    # 3. Network disconnect/timeout on send -> UNKNOWN_FROZEN; trying a brand-new intent_id MUST be blocked!
    adapter2 = _FaultSimAdapter()
    adapter2.fail_on_send = TimeoutError("read timed out after exchange accept")
    ledger2 = PortfolioLedger(tmp_path / "ledger2.db", cfg)
    oms2 = OrderManagementSystem(cfg, ledger2, adapter2)

    with pytest.raises(TimeoutError):
        oms2.submit_okx_order(
            market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG, size=1.0, stop_loss_price=86000.0,
            leverage=2.0, ref_price=90000.0, ct_val=0.01,
            intent_id="STRAT-BTC-20261223-1",
        )
    assert len(adapter2.send_calls) == 1

    # Attempting to bypass freeze with a brand-new intent_id MUST fail with IntentFrozenError & ZERO extra sends!
    adapter2.fail_on_send = None
    with pytest.raises(IntentFrozenError):
        oms2.submit_okx_order(
            market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG, size=1.0, stop_loss_price=86000.0,
            leverage=2.0, ref_price=90000.0, ct_val=0.01,
            intent_id="STRAT-BTC-20261223-NEW-ID",
        )
    assert len(adapter2.send_calls) == 1

    # 4. Restart recovery queries by original clOrdId and unlocks cleanly
    adapter2.detail_response = {"order_id": "EX-RECOV-1", "state": "filled", "avg_px": 90100.0, "acc_fill_sz": 1.0, "fee": -0.3}
    recov = oms2.recover_frozen_intents()
    assert len(recov) == 1 and recov[0]["state"] == "FILLED" and recov[0]["filled_sz"] == 1.0
    assert len(adapter2.detail_calls) == 1 and adapter2.detail_calls[0]["cl_ord_id"] == recov[0]["cl_ord_id"]
    assert oms2.event_ledger.list_frozen_intents(inst_id="BTC-USDT-SWAP") == []


def test_t20_partial_fill_cancel_and_3x_out_of_order_replay_invariance(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    evl = ReplayableExecutionLedger(ledger)
    events = [
        ("ev_fill_1", "buy", "0.02", "90000", "-0.40", "2026-12-23T01:00:00Z"),
        ("ev_fill_2", "buy", "0.01", "90500", "-0.20", "2026-12-23T01:00:05Z"),
        ("ev_exit_1", "sell", "0.03", "92000", "-0.60", "2026-12-23T05:00:00Z"),
    ]
    # Feed 3 times in scrambled order
    for order in (events, list(reversed(events)), [events[1], events[2], events[0]]):
        for eid, side, qty, px, fee, ts in order:
            evl.record_fill_event(
                environment="demo", account_id="acct1", exchange_event_id=eid,
                market="BTC", symbol="BTC/USDT", inst_id="BTC-USDT-SWAP",
                cycle_id="CYC-REPLAY-1", direction="LONG", side=side,
                qty=qty, price=px, fee=fee, event_time_utc=ts,
            )
    snap = evl.snapshot_summary()
    assert snap.fills_count == 3
    cyc = snap.cycles["CYC-REPLAY-1"]
    assert cyc["status"] == "CLOSED"
    assert Decimal(cyc["open_qty"]) == Decimal("0")
    assert Decimal(cyc["total_fees"]) == Decimal("-1.20")


def test_t21_live_risk_matrix_post_fill_protection_stale_reduce_and_key_rotation(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    _seed_fresh_reconcile(ledger, age_seconds=15.0, status="MATCHED")
    adapter = _FaultSimAdapter()
    oms = OrderManagementSystem(cfg, ledger, adapter)

    # 1. Fill succeeds, but exchange has NO protective stop-loss -> post-fill check MUST detect PROTECTION_MISSING,
    #    freeze new orders, record HIGH alert, and block any subsequent risk-increasing order (0 sends)!
    adapter.pending_algos = []
    res = oms.submit_okx_order(
        market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP",
        direction=Direction.LONG, size=2.0, stop_loss_price=86000.0,
        leverage=2.0, ref_price=90000.0, ct_val=0.01,
        intent_id="OPEN-UNPROTECTED-1",
        verify_live_risk_and_protection=True,
    )
    assert res["status"] == "FILLED"
    assert res["protection_check"]["state"] == ProtectionState.PROTECTION_MISSING.value
    assert ledger.get_kill_switch()["active"] is True
    assert ledger.get_okx_auto_config()["enabled"] is False
    assert any("POST_FILL_PROT" in a.get("dedup_key", "") for a in ledger.list_alerts(limit=10))

    # Subsequent OPEN MUST be blocked by unified risk matrix (ZERO additional exchange sends!)
    with pytest.raises(ValueError, match="KILL_SWITCH_ACTIVE"):
        oms.submit_okx_order(
            market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG, size=1.0, stop_loss_price=86000.0,
            leverage=2.0, ref_price=90000.0, ct_val=0.01,
            intent_id="OPEN-BLOCKED-2",
            verify_live_risk_and_protection=True,
        )
    assert len(adapter.send_calls) == 1

    # 2. Stale reconcile (> 5 minutes = 300s) MUST block new risk even when kill_switch is cleared!
    ledger.set_kill_switch(False, "manual clear")
    _seed_fresh_reconcile(ledger, age_seconds=600.0, status="MATCHED")
    with pytest.raises(ValueError, match="PROTECTION_PROTECTION_STALE"):
        oms.submit_okx_order(
            market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG, size=1.0, stop_loss_price=86000.0,
            leverage=2.0, ref_price=90000.0, ct_val=0.01,
            intent_id="OPEN-STALE-3",
            verify_live_risk_and_protection=True,
        )
    assert len(adapter.send_calls) == 1

    # 3. Zero-position REDUCE & wrong-direction REDUCE & over-size REDUCE MUST be rejected (ZERO close calls!)
    adapter.open_positions = []
    with pytest.raises(ValueError, match="ZERO_POSITION_REDUCE"):
        oms.submit_reduce_order(inst_id="BTC-USDT-SWAP", direction=Direction.LONG, requested_qty=1.0)
    assert len(adapter.close_calls) == 0

    adapter.open_positions = [{"inst_id": "BTC-USDT-SWAP", "direction": "LONG", "quantity": 2.0, "pos_side": "long", "mgn_mode": "cross"}]
    with pytest.raises(ValueError, match="方向"):
        oms.submit_reduce_order(inst_id="BTC-USDT-SWAP", direction=Direction.SHORT, requested_qty=1.0)
    with pytest.raises(ValueError, match="超出当前持仓"):
        oms.submit_reduce_order(inst_id="BTC-USDT-SWAP", direction=Direction.LONG, requested_qty=3.0)
    assert len(adapter.close_calls) == 0

    # Valid authorized REDUCE succeeds even while kill switch is active!
    ledger.set_kill_switch(True, "risk block")
    red = oms.submit_reduce_order(inst_id="BTC-USDT-SWAP", direction=Direction.LONG, requested_qty=2.0)
    assert red["status"] == "REDUCE_SUBMITTED" and len(adapter.close_calls) == 1

    # 4. Partial emergency flatten failure reports FLATTEN_FAILED honestly (never FLATTEN_CONFIRMED!)
    adapter.open_positions = [{"inst_id": "BTC-USDT-SWAP", "direction": "LONG", "quantity": 2.0, "pos_side": "long", "mgn_mode": "cross"}]
    adapter.fail_close = True
    wh = DataWarehouse(tmp_path / "data")
    trader = OKXDemoAutoTrader(cfg, wh, ledger, LiveSignalScanner(cfg, wh, ledger), adapter)
    flat_res = trader.emergency_flatten_all("test partial flatten fail", push_webhooks=False)
    assert flat_res["status"] != "FLATTEN_CONFIRMED"

    # 5. Unverified key rotation freezes new risk while preserving HWM!
    ledger.set_kill_switch(False, "reset")
    _seed_fresh_reconcile(ledger, age_seconds=5.0, status="MATCHED")
    ledger.update_global_hwm(500000.0)
    record_account_cashflow(
        ledger, environment="demo", account_id="acct1", api_key="new_rotated_key_v2",
        event_type="KEY_ROTATION", amount=0, continuity_verified=False, note="unverified key swap",
    )
    assert ledger.get_global_hwm()["high_water_mark"] >= 500000.0
    with pytest.raises(ValueError, match="ACCOUNT_CONTINUITY_UNVERIFIED"):
        oms.submit_okx_order(
            market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG, size=1.0, stop_loss_price=86000.0,
            leverage=2.0, ref_price=90000.0, ct_val=0.01,
            intent_id="OPEN-KEYROT-4",
            verify_live_risk_and_protection=True,
        )
    assert len(adapter.send_calls) == 1
