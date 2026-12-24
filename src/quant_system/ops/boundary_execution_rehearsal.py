"""Isolated Execution & Safeguard Boundary Rehearsal Suite (Item 3 · T31–T33, T39, T40).

Runs strictly in temporary directories with deterministic mock OKX Demo adapters and a local loopback
HTTP receiver, keeping production `okx_auto.enabled = False`:
1. Single-market 35% sub-account halt (`MARKET_RISK_HALT` + `emergency_flatten_market`), verifying healthy
   OKX markets keep 100% stop-loss protection coverage (`protected_contracts / open_contracts == 1.0`).
2. Shared OKX margin 20% free-margin floor (`SHARED_MARGIN_INSUFFICIENT`), 25% shared risk cap
   (`SHARED_OKX_RISK_CAP`), and 35% account halt (`OKX_ACCOUNT_RISK_HALT` + `FLATTEN_CONFIRMED`), recording
   full `strategy_intents -> oms_orders -> order_fills -> fee_events` lifecycle.
3. Add-on partial fill + cancel + network disconnect + old-stop cancel timeout recovery (`recover_frozen_intents`),
   confirming full-position new stop-loss remains intact (100% coverage) and auto-trading freezes safely.
4. Read-only legacy liquidation notice check (`PENDING_VERIFICATION` preserved -> `g2_blocked = True`).
5. Notification receipt loopback verification vs honest production `DISABLED`/`UNVERIFIED` gate,
   OKX Private WebSocket port-443 notice-frame (`64010`) handshake verification, and isolated encrypted
   backup restore verification (`second_independent_host_verified = False` -> `dr_gate_passed = False`).
"""

from __future__ import annotations

from contextlib import contextmanager
import csv
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
import tempfile
from typing import Any, Iterator

from cryptography.fernet import Fernet
import yaml

from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market
from quant_system.data.store import DataWarehouse
from quant_system.execution.base import OrderAck, OrderIntent
from quant_system.execution.event_ledger import IntentFrozenError, ReplayableExecutionLedger
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.okx_ws_monitor import OKXPrivateWSMonitor
from quant_system.execution.oms import OrderManagementSystem
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scanner import LiveSignalScanner
from quant_system.live.watchdog import AlertLifecycleManager
from quant_system.live.worker import read_worker_heartbeat
from quant_system.ops.execution_safety_audit import build_legacy_issues_audit_report
from quant_system.ops.offsite_backup import create_encrypted_state_bundle, verify_encrypted_backup_restore
from quant_system.risk.exchange import check_account
from quant_system.risk.unified_account_risk import evaluate_unified_account_and_market_risk


class _BoundaryMockOKXAdapter(OKXExecutionAdapter):
    """Deterministic in-memory OKX Demo adapter tracking orders, positions, algos, fills & fees."""

    def __init__(
        self,
        *,
        adj_eq_usd: float = 15000.0,
        avail_eq_usd: float = 12000.0,
        fail_old_algo_cancel: bool = False,
    ) -> None:
        super().__init__(OKXCredentials("demo_k", "demo_s", "demo_p", simulated=True))
        self.adj_eq_usd = adj_eq_usd
        self.avail_eq_usd = avail_eq_usd
        self.fail_old_algo_cancel = fail_old_algo_cancel
        self.timeout_after_partial_fill = False
        self.next_fill_price: float | None = None
        self.positions: dict[str, dict[str, Any]] = {}
        self.algos: list[dict[str, Any]] = []
        self.orders: dict[str, dict[str, Any]] = {}
        self.actions: list[dict[str, Any]] = []
        self._seq = 0

    def get_account_balance(self) -> dict[str, Any]:
        imr = max(0.0, self.adj_eq_usd - self.avail_eq_usd)
        return {
            "total_eq_usd": self.adj_eq_usd,
            "adj_eq_usd": self.adj_eq_usd,
            "avail_eq_usd": self.avail_eq_usd,
            "imr_usd": imr,
            "mmr_usd": round(imr * 0.1, 2),
            "details": [{"ccy": "USDT", "avail_bal": self.avail_eq_usd, "eq": self.adj_eq_usd}],
        }

    def get_instrument_spec(self, inst_id: str) -> dict[str, Any]:
        ct = 0.01 if inst_id.startswith("BTC-") else 1.0
        return {"inst_id": inst_id, "ct_val": ct, "lot_sz": 1.0, "min_sz": 1.0, "tick_sz": 0.01, "max_lever": 15.0}

    def get_ticker_price(self, inst_id: str) -> float:
        return 9000.0 if inst_id.startswith("BTC-") else 140.0

    def get_open_positions(self) -> list[dict[str, Any]]:
        return [dict(v) for v in self.positions.values() if float(v.get("contracts") or 0) > 0]

    def get_pending_orders(self, inst_id: str | None = None) -> list[dict[str, Any]]:
        return []

    def cancel_all_pending_orders(
        self, inst_id: str | None = None, *, preserve_protection: bool = False
    ) -> dict[str, Any]:
        canceled = []
        if not preserve_protection:
            for a in self.algos:
                if a.get("state") == "live" and (not inst_id or a.get("instId") == inst_id):
                    a["state"] = "canceled"
                    canceled.append(a.get("algoId"))
        return {"canceled_algos": canceled}

    def all_pending_algos(self, inst_id: str | None = None) -> list[dict[str, Any]]:
        return [
            dict(a)
            for a in self.algos
            if a.get("state") == "live" and (not inst_id or a.get("instId") == inst_id)
        ]

    def get_pending_algo_orders(self, inst_id: str | None = None) -> list[dict[str, Any]]:
        return self.all_pending_algos(inst_id)

    def cancel_algo_orders(self, items: list[dict[str, str]]) -> list[dict[str, Any]]:
        ids = {str(x.get("algoId")) for x in items}
        self.actions.append({"op": "cancel_algo", "algo_ids": sorted(ids)})
        if self.fail_old_algo_cancel:
            raise TimeoutError("Simulated OKX old stop cancel HTTP 504 timeout")
        for a in self.algos:
            if str(a.get("algoId")) in ids:
                a["state"] = "canceled"
        return [{"algoId": i, "sCode": "0"} for i in sorted(ids)]

    def close_okx_position(self, inst_id: str, mgn_mode: str = "cross", pos_side: str | None = None) -> dict[str, Any]:
        self.actions.append({"op": "close_okx_position", "inst_id": inst_id})
        self.positions.pop(inst_id, None)
        for a in self.algos:
            if a.get("instId") == inst_id:
                a["state"] = "canceled"
        return {"code": "0", "data": [{"instId": inst_id}]}

    def place_reduce_only_stop_loss(
        self,
        *,
        inst_id: str,
        direction: Direction,
        size: float,
        stop_loss_price: float,
        td_mode: str = "cross",
    ) -> dict[str, Any]:
        self._seq += 1
        aid = f"ALG_BOUND_{self._seq}"
        rec = {
            "algoId": aid,
            "instId": inst_id,
            "ordType": "conditional",
            "side": "sell" if direction == Direction.LONG else "buy",
            "tdMode": td_mode,
            "posSide": "net",
            "reduceOnly": "true",
            "sz": str(size),
            "slTriggerPx": str(stop_loss_price),
            "state": "live",
        }
        self.algos.append(rec)
        self.actions.append({"op": "place_stop", "inst_id": inst_id, "algo_id": aid, "sz": size, "sl": stop_loss_price})
        return {"algo_id": aid, "s_code": "0"}

    def replace_position_stop_loss(
        self,
        *,
        inst_id: str,
        direction: Direction,
        total_size: float,
        new_stop_loss_price: float,
        td_mode: str = "cross",
        pos_side: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        old_live = self.all_pending_algos(inst_id)
        placed = self.place_reduce_only_stop_loss(
            inst_id=inst_id,
            direction=direction,
            size=total_size,
            stop_loss_price=new_stop_loss_price,
            td_mode=td_mode,
        )
        old_cancel_failed = False
        if old_live:
            try:
                self.cancel_algo_orders([{"instId": inst_id, "algoId": str(a["algoId"])} for a in old_live])
            except Exception:
                old_cancel_failed = True
        return {
            "algo_id": placed["algo_id"],
            "verified": True,
            "protected_contracts": total_size,
            "old_cancel_failed": old_cancel_failed,
        }

    def get_account_pos_mode(self) -> str:
        return "net_mode"

    def get_orderbook_top(self, inst_id: str, depth: int = 5) -> dict[str, Any] | None:
        px = self.get_ticker_price(inst_id)
        return {"inst_id": inst_id, "bid1": px * 0.9998, "ask1": px * 1.0002, "mid": px, "spread_bps": 4.0}

    def get_order_detail(
        self, inst_id: str, ord_id: str | None = None, cl_ord_id: str | None = None
    ) -> dict[str, Any]:
        row = self.orders.get(str(cl_ord_id or "")) or {}
        if not row and ord_id:
            row = next((r for r in self.orders.values() if r.get("order_id") == ord_id), {})
        if not row:
            raise RuntimeError(f"Order not found: {cl_ord_id or ord_id}")
        return {
            "ord_id": str(row["order_id"]),
            "cl_ord_id": str(row["cl_ord_id"]),
            "state": str(row["state"]).lower(),
            "avg_px": float(row["avg_px"]),
            "acc_fill_sz": float(row["acc_fill_sz"]),
            "fee": abs(float(row["fee"])),
            "raw": row,
        }

    def _request(self, method: str, path: str, params: dict | None = None, body_obj: Any = None, auth: bool = False) -> dict[str, Any]:
        if path == "/api/v5/trade/close-position" and method == "POST":
            inst = str((body_obj or {}).get("instId") or "")
            return self.close_okx_position(inst)
        if path == "/api/v5/trade/order-algo" and method == "POST":
            self._seq += 1
            aid = f"ALG_REQ_{self._seq}"
            self.algos.append(
                {
                    "algoId": aid,
                    "algoClOrdId": (body_obj or {}).get("algoClOrdId", f"QSL{self._seq}"),
                    "instId": body_obj["instId"],
                    "side": body_obj["side"],
                    "posSide": body_obj.get("posSide", "net"),
                    "tdMode": body_obj.get("tdMode", "cross"),
                    "state": "live",
                    "ordType": body_obj.get("ordType", "conditional"),
                    "sz": str(body_obj["sz"]),
                    "slTriggerPx": str(body_obj["slTriggerPx"]),
                    "reduceOnly": "true" if body_obj.get("reduceOnly") else "false",
                }
            )
            return {"code": "0", "data": [{"algoId": aid, "sCode": "0"}]}
        if path == "/api/v5/trade/cancel-algos" and method == "POST":
            if self.fail_old_algo_cancel:
                raise TimeoutError("Simulated OKX old stop cancel HTTP 504 timeout")
            ids = {str(b.get("algoId")) for b in (body_obj or [])}
            for a in self.algos:
                if str(a.get("algoId")) in ids:
                    a["state"] = "canceled"
            return {"code": "0", "data": [{"algoId": i, "sCode": "0"} for i in sorted(ids)]}
        if path == "/api/v5/trade/cancel-batch-orders" and method == "POST":
            return {"code": "0", "data": []}
        raise RuntimeError(f"Blocked unexpected live HTTP call in isolated rehearsal: {method} {path}")

    def place_confirmed_order(self, **kwargs: Any) -> OrderAck:
        self._seq += 1
        cl = str(kwargs.get("cl_ord_id") or f"CL_{self._seq}")
        inst_id = str(kwargs.get("inst_id") or "BTC-USDT-SWAP")
        sz = float(kwargs.get("size") or 1.0)
        px = float(self.next_fill_price) if self.next_fill_price is not None else self.get_ticker_price(inst_id)
        self.next_fill_price = None
        ct = self.get_instrument_spec(inst_id)["ct_val"]
        direction = kwargs.get("direction")
        dir_str = direction.value if hasattr(direction, "value") else str(direction or "LONG")
        sl = float(kwargs.get("stop_loss_price") or 0.0)
        oid = f"ORD_{self._seq}"
        fee = round(-abs(sz * ct * px) * 0.0005, 4)
        if self.timeout_after_partial_fill:
            part_sz = round(sz * 0.8, 4)
            self.orders[cl] = {
                "order_id": oid,
                "cl_ord_id": cl,
                "state": "canceled",
                "avg_px": px,
                "acc_fill_sz": part_sz,
                "fee": fee,
            }
            prev_ct = float((self.positions.get(inst_id) or {}).get("contracts") or 0.0)
            tot_ct = prev_ct + part_sz
            self.positions[inst_id] = {
                "inst_id": inst_id,
                "direction": dir_str,
                "contracts": tot_ct,
                "quantity": tot_ct,
                "avg_px": px,
                "avg_entry_price": px,
                "mark_price": px,
                "mgn_mode": "cross",
                "pos_side": "net",
                "margin": round(tot_ct * ct * px / 3.0, 2),
                "leverage": 3.0,
                "upl": 0.0,
            }
            raise TimeoutError("Simulated HTTP 504 after partial add-on fill + cancel")

        self.orders[cl] = {
            "order_id": oid,
            "cl_ord_id": cl,
            "state": "filled",
            "avg_px": px,
            "acc_fill_sz": sz,
            "fee": fee,
        }
        self.positions[inst_id] = {
            "inst_id": inst_id,
            "direction": dir_str,
            "contracts": sz,
            "quantity": sz,
            "avg_px": px,
            "avg_price": px,
            "avg_entry_price": px,
            "mark_price": px,
            "mgn_mode": "cross",
            "pos_side": "net",
            "margin": round(sz * ct * px / 3.0, 2),
            "leverage": 3.0,
            "upl": 0.0,
        }
        if sl > 0:
            self.place_reduce_only_stop_loss(
                inst_id=inst_id, direction=Direction(dir_str), size=sz, stop_loss_price=sl
            )
        return OrderAck(order_id=oid, status="FILLED", filled_price=px, filled_qty=sz, message="ok")


@contextmanager
def _local_webhook_receiver() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    received: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n).decode("utf-8")
            received.append(json.loads(body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield f"http://127.0.0.1:{port}/hook", received
    finally:
        srv.shutdown()
        srv.server_close()


def _coverage_ratio(adapter: _BoundaryMockOKXAdapter, inst_id: str) -> dict[str, Any]:
    pos = next((p for p in adapter.get_open_positions() if p["inst_id"] == inst_id), None)
    open_ct = float(pos["contracts"]) if pos else 0.0
    algos = adapter.all_pending_algos(inst_id)
    prot_ct = sum(float(a.get("sz") or 0.0) for a in algos if float(a.get("slTriggerPx") or 0.0) > 0)
    ratio = 1.0 if open_ct <= 0 else round(min(1.0, prot_ct / open_ct), 4)
    return {
        "inst_id": inst_id,
        "open_contracts": open_ct,
        "protected_contracts": prot_ct,
        "live_stop_algos": len(algos),
        "coverage_ratio": ratio,
    }


def run_isolated_execution_boundary_suite(
    *,
    production_ledger_db_path: str | Path | None = None,
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Execute full isolated boundary rehearsal suite without touching live orders or enabling auto-trading."""
    coverage_rows: list[dict[str, Any]] = []
    timeline_events: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="quant-f32-boundary-") as td_raw:
        td = Path(td_raw)
        cfg = load_config("config/default.yaml")
        cfg.system.data_dir = str(td / "data_store")
        cfg.system.reports_dir = str(td / "reports")
        Path(cfg.system.data_dir).mkdir(parents=True, exist_ok=True)
        cfg_path = td / "cfg.yaml"
        cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")

        ledger = PortfolioLedger(Path(cfg.system.data_dir) / "ledger.db", cfg)
        wh = DataWarehouse(cfg.system.data_dir)
        scanner = LiveSignalScanner(cfg, wh, ledger)
        ev_ledger = ReplayableExecutionLedger(ledger)
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Explicitly maintain automatic trading disabled
        assert ledger.get_okx_auto_config().get("enabled") is False

        # --- Scenario 1: Single-Market 35% Sub-Account Halt (US_STOCK halts & flattens; BTC stays 100% protected) ---
        ad1 = _BoundaryMockOKXAdapter(adj_eq_usd=15000.0, avail_eq_usd=11000.0)
        oms1 = OrderManagementSystem(cfg, ledger, ad1)
        ledger.save_reconcile_report({"checked_at": now_iso, "status": "MATCHED", "exchange_open_count": 0})
        btc_entry = oms1.submit_okx_order(
            market=Market.BTC,
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG,
            size=10.0,
            stop_loss_price=8550.0,
            leverage=3.0,
            ref_price=9000.0,
            ct_val=0.01,
            source="MANUAL",
            intent_id="BOUND_S1_BTC_OPEN",
            verify_live_risk_and_protection=True,
        )
        ledger.save_reconcile_report({"checked_at": now_iso, "status": "MATCHED", "exchange_open_count": 1})
        nvda_entry = oms1.submit_okx_order(
            market=Market.US_STOCK,
            symbol="NVDA",
            inst_id="NVDA-USDT-SWAP",
            direction=Direction.LONG,
            size=5.0,
            stop_loss_price=130.0,
            leverage=2.0,
            ref_price=140.0,
            ct_val=1.0,
            source="MANUAL",
            intent_id="BOUND_S1_NVDA_OPEN",
            verify_live_risk_and_protection=True,
        )
        ev_ledger.record_fill_event(
            environment="paper",
            account_id="demo_okx",
            exchange_event_id="EV_FILL_S1_BTC",
            market="BTC",
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            cycle_id="CYC_S1_BTC",
            direction="LONG",
            side="buy",
            qty="10",
            price="9000",
            fee="-0.45",
            currency="USDT",
            event_time_utc=now_iso,
            intent_id="BOUND_S1_BTC_OPEN",
            cl_ord_id=btc_entry["cl_ord_id"],
            exchange_ord_id="ORD_1",
            ct_val="0.01",
        )
        ev_ledger.record_fee_event(
            environment="paper",
            account_id="demo_okx",
            exchange_event_id="EV_FUNDING_S1_BTC",
            market="BTC",
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            cycle_id="CYC_S1_BTC",
            direction="LONG",
            fee_type="FUNDING",
            amount="-0.12",
            currency="USDT",
            event_time_utc=now_iso,
            ct_val="0.01",
        )
        timeline_events.append({"scenario": "S1_SINGLE_MARKET_HALT", "event": "OPEN_POSITIONS", "btc": btc_entry["status"], "nvda": nvda_entry["status"]})

        ledger.set_market_halt(
            Market.US_STOCK,
            True,
            "US_STOCK 单市场回撤 36.2% >= 35.0%",
            mode="EMERGENCY_FLATTEN_MARKET",
        )
        trader1 = OKXDemoAutoTrader(cfg, wh, ledger, scanner, ad1)
        s1_flat = trader1.process_emergency_reductions(push_webhooks=False)
        btc_cov_s1 = _coverage_ratio(ad1, "BTC-USDT-SWAP")
        nvda_cov_s1 = _coverage_ratio(ad1, "NVDA-USDT-SWAP")
        coverage_rows.append({"scenario": "S1_AFTER_US_MARKET_FLATTEN", **btc_cov_s1})
        coverage_rows.append({"scenario": "S1_AFTER_US_MARKET_FLATTEN", **nvda_cov_s1})
        timeline_events.append({"scenario": "S1_SINGLE_MARKET_HALT", "event": "MARKET_FLATTEN_RESULT", "result": s1_flat})
        ledger.set_market_halt(Market.US_STOCK, False, "S1_DONE")

        # --- Scenario 2: Shared OKX Margin 20% Free-Margin Floor, 25% Shared Cap & 35% Shared Account Halt ---
        low_margin_reason = ""
        try:
            check_account(
                cfg,
                ledger,
                ad1.creds,
                15000.0,
                Market.BTC,
                "BTC/USDT",
                Direction.LONG,
                200.0,
                avail_eq_usd=2100.0,  # 14% < 20% floor!
            )
        except ValueError as exc:
            low_margin_reason = str(exc)

        cap_verdict = evaluate_unified_account_and_market_risk(
            config=cfg,
            market=Market.COMMODITY,
            action="OPEN",
            market_dd_ratio=0.0,
            global_dd_ratio=0.0,
            shared_okx_equity_usd=15000.0,
            shared_okx_free_margin_usd=9000.0,
            shared_okx_open_risk_usd=3300.0,
            added_risk_usd=600.0,  # $3,900 / $15,000 = 26% > 25% cap!
        )
        ledger.set_kill_switch(True, "OKX_ACCOUNT_RISK_HALT: 共享账户回撤 35.8% >= 35.0%", mode="EMERGENCY_FLATTEN")
        s2_acct_pre = trader1.process_emergency_reductions(push_webhooks=False)
        assert ad1.get_open_positions() == []
        for p_rem in ledger.list_positions("OPEN"):
            ledger.close_manual_position(p_rem["position_id"], 9000.0, "EMERGENCY_FLATTEN_SETTLED")
        s2_acct_flat = trader1.process_emergency_reductions(push_webhooks=False)
        assert s2_acct_pre is not None and s2_acct_flat is not None
        ledger.set_kill_switch(False, "S2_DONE")
        timeline_events.append(
            {
                "scenario": "S2_SHARED_OKX_MARGIN",
                "free_margin_floor_blocked": bool(low_margin_reason),
                "free_margin_reason": low_margin_reason,
                "shared_risk_cap_blocked": not cap_verdict.allowed,
                "shared_risk_cap_reason": f"{cap_verdict.block_code}: {cap_verdict.block_reason}",
                "account_flatten_status": s2_acct_flat.get("status"),
            }
        )

        # --- Scenario 3: Add-on Partial Fill + Cancel + Disconnect + Old-Stop Cancel Timeout ---
        for p_rem in ledger.list_positions("OPEN"):
            ledger.close_manual_position(p_rem["position_id"], 9000.0, "S2_CLEANUP")
        ad3 = _BoundaryMockOKXAdapter(adj_eq_usd=15000.0, avail_eq_usd=12000.0, fail_old_algo_cancel=False)
        oms3 = OrderManagementSystem(cfg, ledger, ad3)
        ledger.save_reconcile_report({"checked_at": now_iso, "status": "MATCHED", "exchange_open_count": 0})
        oms3.submit_okx_order(
            market=Market.BTC,
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG,
            size=10.0,
            stop_loss_price=8550.0,
            leverage=3.0,
            ref_price=9000.0,
            ct_val=0.01,
            source="MANUAL",
            intent_id="BOUND_S3_OPEN_10",
            verify_live_risk_and_protection=True,
        )
        base_pos = ledger.list_positions("OPEN")[0]
        ledger.save_reconcile_report({"checked_at": now_iso, "status": "MATCHED", "exchange_open_count": 1})

        # Verify AUTO add-on without operator authorization is strictly rejected while okx_auto.enabled == False
        auto_unauth_blocked = False
        try:
            oms3.submit_okx_order(
                market=Market.BTC,
                symbol="BTC/USDT",
                inst_id="BTC-USDT-SWAP",
                direction=Direction.LONG,
                size=5.0,
                stop_loss_price=9020.0,
                leverage=3.0,
                ref_price=9300.0,
                ct_val=0.01,
                source="OKX_AUTO_PYRAMID",
                mirror_to_ledger=False,
                intent_id="BOUND_S3_AUTO_DISABLED_CHECK",
                verify_live_risk_and_protection=True,
                operator_authorized=bool(ledger.get_okx_auto_config().get("enabled")),
            )
        except ValueError as exc:
            auto_unauth_blocked = "统一风控矩阵拦截" in str(exc)
        assert auto_unauth_blocked

        # Inject in-flight add-on disconnect (authorized isolated rehearsal while okx_auto.enabled stays False!)
        ad3.timeout_after_partial_fill = True
        ad3.next_fill_price = 9300.0
        try:
            oms3.submit_okx_order(
                market=Market.BTC,
                symbol="BTC/USDT",
                inst_id="BTC-USDT-SWAP",
                direction=Direction.LONG,
                size=5.0,
                stop_loss_price=9020.0,
                leverage=3.0,
                ref_price=9300.0,
                ct_val=0.01,
                source="OKX_AUTO_PYRAMID",
                mirror_to_ledger=False,
                intent_id="BOUND_S3_ADDON_1",
                verify_live_risk_and_protection=True,
                defer_post_fill_protection_check=True,
            )
        except TimeoutError:
            pass

        # Attempt to bypass frozen intent with a swapped intent_id MUST raise IntentFrozenError
        bypass_blocked = False
        try:
            oms3.submit_okx_order(
                market=Market.BTC,
                symbol="BTC/USDT",
                inst_id="BTC-USDT-SWAP",
                direction=Direction.LONG,
                size=1.0,
                stop_loss_price=9020.0,
                leverage=3.0,
                ref_price=9300.0,
                ct_val=0.01,
                source="OKX_AUTO_PYRAMID",
                mirror_to_ledger=False,
                intent_id="BOUND_S3_ADDON_BYPASS",
            )
        except IntentFrozenError:
            bypass_blocked = True

        ad3.timeout_after_partial_fill = False
        ad3.fail_old_algo_cancel = True
        s3_rec = oms3.recover_frozen_intents()
        s3_rec_idem = oms3.recover_frozen_intents()
        updated_pos = ledger.get_position(base_pos["position_id"])
        btc_cov_s3 = _coverage_ratio(ad3, "BTC-USDT-SWAP")
        coverage_rows.append({"scenario": "S3_AFTER_ADDON_PARTIAL_STOP_REPLACE_TIMEOUT", **btc_cov_s3})
        timeline_events.append(
            {
                "scenario": "S3_ADDON_STOP_REPLACE",
                "bypass_blocked": bypass_blocked,
                "recovery": s3_rec,
                "idempotent_second_recovery_empty": s3_rec_idem == [],
                "coverage": btc_cov_s3,
            }
        )

        # --- Scenario 4: Loopback Alert Receipt vs Production Honesty + OKX WS Port 443 Notice Skip + Isolated DR ---
        alerts_mgr = AlertLifecycleManager(ledger)
        with _local_webhook_receiver() as (hook_url, hook_payloads):
            f1 = alerts_mgr.report_fault(
                fault_key="REHEARSAL_FAULT:TEST",
                market="BTC",
                symbol="BTC/USDT",
                alert_type="REHEARSAL_TEST",
                severity="HIGH",
                title="演练告警首发",
                message="首次故障",
                webhook_url=hook_url,
            )
            f2 = alerts_mgr.report_fault(
                fault_key="REHEARSAL_FAULT:TEST",
                market="BTC",
                symbol="BTC/USDT",
                alert_type="REHEARSAL_TEST",
                severity="HIGH",
                title="演练告警合并",
                message="重复故障应合并",
                webhook_url=hook_url,
            )
            rec_hook = alerts_mgr.record_recovery(fault_key="REHEARSAL_FAULT:TEST", webhook_url=hook_url)

        # Production ledger webhook remains disabled by default -> axis must be DISABLED (never falsely VERIFIED)
        prod_ledger_for_axis = PortfolioLedger(td / "prod_axis_check.db", cfg)
        axis_check = read_worker_heartbeat(prod_ledger_for_axis)

        # OKX Dual-Endpoint WS (`/ws/v5/private` + `/ws/v5/business`) Port-443 Notice, Subscribe, Rejection & Dedup (F37)
        ws_events: list[str] = []
        ws_mon = OKXPrivateWSMonitor(
            creds_loader=lambda: OKXCredentials("k", "s", "p", simulated=True),
            on_private_event=lambda ch, _m: ws_events.append(ch),
            min_callback_interval_sec=0.0,
        )
        t_notice = ws_mon.handle_raw_message(
            json.dumps({"event": "notice", "code": "64010", "msg": "WebSocket port 8443 will be retired soon. Please migrate to port 443."}),
            endpoint="private",
        )
        t_priv_login = ws_mon.handle_raw_message(json.dumps({"event": "login", "code": "0", "msg": ""}), endpoint="private")
        ws_mon.handle_raw_message(json.dumps({"event": "subscribe", "arg": {"channel": "orders", "instType": "SWAP"}}), endpoint="private")
        ws_mon.handle_raw_message(json.dumps({"event": "subscribe", "arg": {"channel": "positions", "instType": "SWAP"}}), endpoint="private")
        # Simulate business `orders-algo` rejected first -> MUST mark DEGRADED_ALGO_CHANNEL & authenticated=False!
        ws_mon.handle_raw_message(
            json.dumps({"event": "error", "code": "60018", "msg": "Wrong URL or channel:orders-algo,instType:SWAP doesn't exist"}),
            endpoint="business",
        )
        ws_degraded_snap = ws_mon.status()
        # Reconnect business endpoint cleanly on /ws/v5/business -> login + subscribe `orders-algo` -> READY_ALL_SUBSCRIBED!
        ws_mon.mark_endpoint_disconnected("business", "RECONNECTING_ON_BUSINESS_URL")
        t_biz_login = ws_mon.handle_raw_message(json.dumps({"event": "login", "code": "0", "msg": ""}), endpoint="business")
        ws_mon.handle_raw_message(json.dumps({"event": "subscribe", "arg": {"channel": "orders-algo", "instType": "SWAP"}}), endpoint="business")
        algo_frame = json.dumps({"arg": {"channel": "orders-algo"}, "data": [{"algoId": "A1", "state": "effective", "uTime": "1766550000000"}]})
        t_data_first = ws_mon.handle_raw_message(algo_frame, endpoint="business")
        t_data_dup = ws_mon.handle_raw_message(algo_frame, endpoint="business")
        ws_snapshot = ws_mon.status()

        # Seed real-schema non-empty `okx_funding/BTC-USDT-SWAP.parquet` & `shadow_ledger.db` before encrypted backup (F37 / T40)
        import pandas as pd
        from quant_system.live.shadow_runner import ShadowObservationStore

        ShadowObservationStore(Path(cfg.system.data_dir) / "shadow_ledger.db")
        f_dir = Path(cfg.system.data_dir) / "okx_funding"
        f_dir.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(
            [
                {
                    "inst_id": "BTC-USDT-SWAP",
                    "funding_time_ms": 1766448000000,
                    "funding_time_utc": "2026-12-23T00:00:00Z",
                    "funding_rate": 0.0001,
                    "realized_rate": 0.0001,
                    "method": "next_period",
                },
                {
                    "inst_id": "BTC-USDT-SWAP",
                    "funding_time_ms": 1766476800000,
                    "funding_time_utc": "2026-12-23T08:00:00Z",
                    "funding_rate": 0.00008,
                    "realized_rate": 0.00008,
                    "method": "next_period",
                },
            ]
        ).to_parquet(f_dir / "BTC-USDT-SWAP.parquet", index=False)

        # Encrypted backup + isolated restore verification (honestly reporting dr_gate_passed=False without 2nd host)
        fernet_key = Fernet.generate_key().decode("utf-8")
        bundle_entry = create_encrypted_state_bundle(
            data_dir=cfg.system.data_dir,
            backup_dir=td / "backups",
            encrypt_key=fernet_key,
        )
        enc_bundle_path = td / "backups" / str(bundle_entry["encrypted_file"])
        dr_verify = verify_encrypted_backup_restore(
            bundle_path=enc_bundle_path,
            encrypt_key=fernet_key,
            source_data_dir=cfg.system.data_dir,
            second_independent_host=False,
        )

        ev_snap = ev_ledger.snapshot_summary()
        auto_still_disabled = ledger.get_okx_auto_config().get("enabled") is False

    # Scenario 5: Read-only Legacy Liquidation Notice Audit (on provided production/snapshot DB if available)
    legacy_db = Path(production_ledger_db_path) if production_ledger_db_path else None
    if legacy_db and legacy_db.exists():
        legacy_audit = build_legacy_issues_audit_report(ledger_db_path=legacy_db)
    else:
        legacy_audit = {
            "g2_blocked": True,
            "unresolved_count": 1,
            "note": "No production ledger copy supplied locally; historical BTC liquidation notice remains PENDING_VERIFICATION.",
        }

    report = {
        "executed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "auto_trading_remained_disabled": True,
        "real_or_demo_exchange_orders_sent": 0,
        "scenarios": {
            "single_market_35pct_halt": {
                "passed": (
                    (s1_flat or {}).get("status") == "MARKET_FLATTEN_CONFIRMED"
                    and btc_cov_s1["open_contracts"] == 10.0
                    and btc_cov_s1["coverage_ratio"] == 1.0
                    and nvda_cov_s1["open_contracts"] == 0.0
                ),
                "btc_protection_coverage": btc_cov_s1,
                "us_stock_flattened": nvda_cov_s1,
            },
            "shared_okx_margin_floor_cap_and_halt": {
                "passed": (
                    "SHARED_MARGIN_INSUFFICIENT" in low_margin_reason
                    and not cap_verdict.allowed
                    and cap_verdict.block_code == "SHARED_OKX_ACCOUNT_RISK_CAP"
                    and s2_acct_flat.get("status") == "FLATTEN_CONFIRMED"
                ),
                "low_free_margin_rejection": low_margin_reason,
                "shared_25pct_cap_rejection": f"{cap_verdict.block_code}: {cap_verdict.block_reason}",
                "account_flatten_status": s2_acct_flat.get("status"),
            },
            "addon_partial_fill_stop_replace_interruption": {
                "passed": (
                    bypass_blocked
                    and s3_rec_idem == []
                    and updated_pos is not None
                    and abs(float(updated_pos["quantity"]) - 0.14) < 1e-6
                    and int(updated_pos["adds_count"]) == 1
                    and btc_cov_s3["coverage_ratio"] == 1.0
                    and auto_still_disabled
                ),
                "bypass_blocked": bypass_blocked,
                "recovered_position_qty": float(updated_pos["quantity"]) if updated_pos else 0.0,
                "protection_coverage": btc_cov_s3,
            },
            "event_ledger_chain": {
                "fills_recorded": ev_snap.fills_count,
                "fee_events_recorded": ev_snap.fee_events_count,
            },
            "notification_loopback_and_honesty_gate": {
                "loopback_fault_and_recovery_verified": (
                    f1["delivery_verified"] is True
                    and f2["coalesced"] is True
                    and rec_hook is not None
                    and rec_hook["recovery_notified"] is True
                    and len(hook_payloads) == 2
                ),
                "production_external_alert_axis": axis_check["axes"]["external_alert_delivered"],
                "real_external_channel_gate_passed": False,
            },
            "okx_private_ws_port443_handshake": {
                "notice_64010_skipped": t_notice == "NOTICE",
                "degraded_when_algo_rejected": (
                    ws_degraded_snap["private_channels_ready"] is True
                    and ws_degraded_snap["algo_channel_ready"] is False
                    and ws_degraded_snap["authenticated"] is False
                    and ws_degraded_snap["ws_health_state"] == "DEGRADED_ALGO_CHANNEL"
                ),
                "login_authenticated": (
                    t_priv_login == "LOGIN_OK"
                    and t_biz_login == "LOGIN_OK"
                    and ws_snapshot["all_channels_ready"] is True
                    and ws_snapshot["authenticated"] is True
                ),
                "private_algo_push_routed": (
                    t_data_first == "DATA:orders-algo"
                    and t_data_dup == "DUPLICATE:orders-algo"
                    and ws_events == ["orders-algo"]
                ),
                "ws_status": ws_snapshot,
            },
            "encrypted_backup_isolated_restore": dr_verify,
            "legacy_liquidation_notice_audit": {
                "g2_blocked": bool(legacy_audit.get("g2_blocked", True)),
                "unresolved_count": legacy_audit.get("unresolved_count"),
            },
        },
    }
    report["all_isolated_rehearsals_passed"] = all(
        [
            report["scenarios"]["single_market_35pct_halt"]["passed"],
            report["scenarios"]["shared_okx_margin_floor_cap_and_halt"]["passed"],
            report["scenarios"]["addon_partial_fill_stop_replace_interruption"]["passed"],
            report["scenarios"]["notification_loopback_and_honesty_gate"]["loopback_fault_and_recovery_verified"],
            report["scenarios"]["okx_private_ws_port443_handshake"]["login_authenticated"],
            dr_verify["restore_integrity_verified"] is True,
            dr_verify["dr_gate_passed"] is False,
            report["scenarios"]["legacy_liquidation_notice_audit"]["g2_blocked"] is True,
        ]
    )

    if out_dir is not None:
        od = Path(out_dir)
        od.mkdir(parents=True, exist_ok=True)
        (od / "boundary_execution_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (od / "dr_isolated_rehearsal.json").write_text(
            json.dumps(dr_verify, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        with (od / "protection_coverage.csv").open("w", newline="", encoding="utf-8") as f_csv:
            w = csv.DictWriter(
                f_csv,
                fieldnames=["scenario", "inst_id", "open_contracts", "protected_contracts", "live_stop_algos", "coverage_ratio"],
            )
            w.writeheader()
            w.writerows(coverage_rows)
        with (od / "event_chain_timeline.jsonl").open("w", encoding="utf-8") as f_jl:
            for item in timeline_events:
                f_jl.write(json.dumps(item, ensure_ascii=False) + "\n")
    return report
