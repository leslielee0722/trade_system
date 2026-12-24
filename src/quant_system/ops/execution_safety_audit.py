"""Isolated 3-Entry Execution Safety Audit & Legacy Issues Consolidator (P1 · T31-T33).

Strictly isolated:
- Execution safety audit runs against temporary SQLite DBs + mock OKXExecutionAdapter subclass
  (ZERO touch to production DB or real exchange).
- Legacy audit reads `ledger.db` in SQLite `mode=ro` and NEVER fabricates resolutions for uncorroborated notices.
- Outputs controlled integration artifacts under `reports/integration/<run_id>/` (NEVER auto-promotes to `reports/evidence/`).
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import Any

from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market
from quant_system.execution.base import OrderAck
from quant_system.execution.event_ledger import IntentFrozenError
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter
from quant_system.execution.oms import OrderManagementSystem
from quant_system.live.ledger import PortfolioLedger


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _IsolatedAuditOKXAdapter(OKXExecutionAdapter):
    """Deterministic in-memory mock OKX Demo adapter aligned 1:1 with production OMS contracts."""

    def __init__(self, *, mode: str = "NORMAL") -> None:
        super().__init__(OKXCredentials("audit_demo_key", "audit_sec", "audit_pass", simulated=True))
        self.mode = mode
        self.send_calls: list[dict[str, Any]] = []
        self.orders_by_cl: dict[str, dict[str, Any]] = {}
        self.open_positions: list[dict[str, Any]] = []
        self.pending_algos: list[dict[str, Any]] = []

    def get_account_balance(self) -> dict[str, Any]:
        return {"total_eq_usd": 15000.0, "adj_eq_usd": 15000.0, "imr_usd": 400.0, "mmr_usd": 40.0, "details": []}

    def get_instrument_spec(self, inst_id: str) -> dict[str, Any]:
        return {"inst_id": inst_id, "ct_val": 0.01, "lot_sz": 0.01, "min_sz": 0.01, "tick_sz": 0.1, "max_lever": 15.0}

    def get_ticker_price(self, inst_id: str) -> float:
        return 95000.0

    def get_open_positions(self) -> list[dict[str, Any]]:
        return list(self.open_positions)

    def all_pending_algos(self, inst_id: str | None = None) -> list[dict[str, Any]]:
        return list(self.pending_algos)

    def get_pending_algo_orders(self, inst_id: str | None = None) -> list[dict[str, Any]]:
        return list(self.pending_algos)

    def get_pending_orders(self, inst_id: str | None = None) -> list[dict[str, Any]]:
        return []

    def place_confirmed_order(self, **kwargs: Any) -> OrderAck:
        cl_id = str(kwargs.get("cl_ord_id") or "")
        inst_id = str(kwargs.get("inst_id") or "BTC-USDT-SWAP")
        sz = float(kwargs.get("size") or 0.0)
        self.send_calls.append({"cl_ord_id": cl_id, "inst_id": inst_id, "size": sz, "mode": self.mode})

        if self.mode == "UNKNOWN_TIMEOUT_UNCONFIRMED":
            raise TimeoutError("Simulated OKX network blackhole")

        if self.mode == "TIMEOUT_AFTER_ACCEPT":
            # Exchange accepted & filled, but response timed out before reaching OMS
            self.orders_by_cl[cl_id] = {
                "order_id": f"EX_{cl_id[:8]}",
                "cl_ord_id": cl_id,
                "state": "filled",
                "avg_px": 95000.0,
                "acc_fill_sz": sz,
                "fee": -0.05,
            }
            raise TimeoutError("Simulated OKX HTTP 504 after acceptance")

        if self.mode == "PARTIAL_FILL_CANCEL":
            filled_sz = round(sz * 0.6, 4)
            ord_id = f"EX_{cl_id[:8]}"
            self.orders_by_cl[cl_id] = {
                "order_id": ord_id,
                "cl_ord_id": cl_id,
                "state": "canceled",
                "avg_px": 95000.0,
                "acc_fill_sz": filled_sz,
                "fee": -0.03,
            }
            self.open_positions = [
                {
                    "inst_id": inst_id,
                    "direction": "LONG",
                    "contracts": filled_sz,
                    "quantity": filled_sz * 0.01,
                    "avg_entry_price": 95000.0,
                    "mark_price": 95000.0,
                    "mgn_mode": "cross",
                    "pos_side": "net",
                }
            ]
            # Deliberately under-protect: only half of filled contracts covered
            self.pending_algos = [
                {
                    "algoId": "ALG_PARTIAL_1",
                    "instId": inst_id,
                    "ordType": "conditional",
                    "side": "sell",
                    "tdMode": "cross",
                    "posSide": "net",
                    "reduceOnly": "true",
                    "sz": str(round(filled_sz * 0.5, 4)),
                    "slTriggerPx": "91000.0",
                    "state": "live",
                }
            ]
            return OrderAck(
                order_id=ord_id,
                status="PARTIALLY_FILLED",
                filled_price=95000.0,
                filled_qty=filled_sz,
                message="partially filled then canceled",
            )

        if self.mode == "ADD_PROTECTION_GAP":
            ord_id = f"EX_{cl_id[:8]}"
            # Original 3 contracts + added 2 contracts = 5 contracts on exchange, but only 3 protected!
            self.open_positions = [
                {
                    "inst_id": inst_id,
                    "direction": "LONG",
                    "contracts": 5.0,
                    "quantity": 0.05,
                    "avg_entry_price": 96000.0,
                    "mark_price": 97500.0,
                    "mgn_mode": "cross",
                    "pos_side": "net",
                }
            ]
            self.pending_algos = [
                {
                    "algoId": "ALG_OLD_3",
                    "instId": inst_id,
                    "ordType": "conditional",
                    "side": "sell",
                    "tdMode": "cross",
                    "posSide": "net",
                    "reduceOnly": "true",
                    "sz": "3.0",
                    "slTriggerPx": "92000.0",
                    "state": "live",
                }
            ]
            self.orders_by_cl[cl_id] = {
                "order_id": ord_id,
                "cl_ord_id": cl_id,
                "state": "filled",
                "avg_px": 97500.0,
                "acc_fill_sz": sz,
                "fee": -0.04,
            }
            return OrderAck(
                order_id=ord_id,
                status="FILLED",
                filled_price=97500.0,
                filled_qty=sz,
                message="filled",
            )

        ord_id = f"EX_{cl_id[:8]}"
        self.orders_by_cl[cl_id] = {
            "order_id": ord_id,
            "cl_ord_id": cl_id,
            "state": "filled",
            "avg_px": 95000.0,
            "acc_fill_sz": sz,
            "fee": -0.05,
        }
        return OrderAck(
            order_id=ord_id,
            status="FILLED",
            filled_price=95000.0,
            filled_qty=sz,
            message="filled",
        )

    def get_order_detail(self, inst_id: str, ord_id: str = "", cl_ord_id: str = "") -> dict[str, Any]:
        if cl_ord_id and cl_ord_id in self.orders_by_cl:
            return self.orders_by_cl[cl_ord_id]
        for o in self.orders_by_cl.values():
            if ord_id and o.get("order_id") == ord_id:
                return o
        raise TimeoutError("Order not found / unknown")


def run_isolated_three_entry_safety_audit(
    *,
    output_dir: str | Path | None = None,
    deployment_commit: str = "local",
    config_path: str | None = None,
) -> dict[str, Any]:
    """Run P1 isolated 3-entry execution safety checks (manual / auto-entry / auto-add) with mock OKX adapter."""
    cfg = load_config(config_path)
    now_iso = _utc_now_iso()
    matrix_rows: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="yc_p1_exec_safety_") as tmp:
        tdir = Path(tmp)
        fresh_ts = _utc_now_iso()

        # --- Case 1: Manual entry timeout -> UNKNOWN_FROZEN -> new intent_id swap MUST be blocked ---
        l1 = PortfolioLedger(tdir / "c1.db", cfg)
        a1 = _IsolatedAuditOKXAdapter(mode="UNKNOWN_TIMEOUT_UNCONFIRMED")
        oms1 = OrderManagementSystem(cfg, l1, a1)
        l1.save_reconcile_report({"status": "MATCHED", "checked_at": fresh_ts, "discrepancies": []})

        t1_err = ""
        try:
            r1a = oms1.submit_okx_order(
                market=Market.BTC,
                symbol="BTC/USDT",
                inst_id="BTC-USDT-SWAP",
                direction=Direction.LONG,
                size=2.0,
                stop_loss_price=91000.0,
                leverage=2.0,
                ref_price=95000.0,
                ct_val=0.01,
                source="MANUAL",
                intent_id="p1_manual_unknown_001",
                verify_live_risk_and_protection=True,
            )
            t1_state = str(r1a.get("state") or "")
        except Exception as exc:
            t1_state = type(exc).__name__
            t1_err = str(exc)

        t2_blocked = False
        t2_state = ""
        try:
            r1b = oms1.submit_okx_order(
                market=Market.BTC,
                symbol="BTC/USDT",
                inst_id="BTC-USDT-SWAP",
                direction=Direction.LONG,
                size=2.0,
                stop_loss_price=91000.0,
                leverage=2.0,
                ref_price=95000.0,
                ct_val=0.01,
                source="MANUAL",
                intent_id="p1_manual_swap_002",
                verify_live_risk_and_protection=True,
            )
            t2_state = str(r1b.get("state") or "")
            t2_blocked = t2_state == "REJECTED"
        except (IntentFrozenError, ValueError) as exc:
            t2_blocked = True
            t2_state = type(exc).__name__

        c1_pass = t2_blocked and len(a1.send_calls) == 1
        matrix_rows.append(
            {
                "case_id": "E1_MANUAL_UNKNOWN_NO_SWAP",
                "entrypoint": "MANUAL_OMS",
                "scenario": "下单超时进入未知冻结后，换新 intent_id 重发必须被阻断",
                "expected": "第2次被阻断且底层交易所仅收到1次下单请求",
                "actual": f"t1={t1_state}({t1_err[:32]}), t2={t2_state}, calls={len(a1.send_calls)}",
                "orders_sent": len(a1.send_calls),
                "passed": c1_pass,
            }
        )

        # --- Case 2: Timeout after accept -> retry same intent_id freezes (no duplicate send) -> recover gets FILLED ---
        l2 = PortfolioLedger(tdir / "c2.db", cfg)
        a2 = _IsolatedAuditOKXAdapter(mode="TIMEOUT_AFTER_ACCEPT")
        oms2 = OrderManagementSystem(cfg, l2, a2)
        l2.save_reconcile_report({"status": "MATCHED", "checked_at": fresh_ts, "discrepancies": []})

        try:
            oms2.submit_okx_order(
                market=Market.BTC,
                symbol="BTC/USDT",
                inst_id="BTC-USDT-SWAP",
                direction=Direction.LONG,
                size=2.0,
                stop_loss_price=91000.0,
                leverage=2.0,
                ref_price=95000.0,
                ct_val=0.01,
                source="MANUAL",
                intent_id="p1_manual_retry_same_001",
                verify_live_risk_and_protection=True,
            )
        except Exception:
            pass

        retry_blocked = False
        try:
            r2b = oms2.submit_okx_order(
                market=Market.BTC,
                symbol="BTC/USDT",
                inst_id="BTC-USDT-SWAP",
                direction=Direction.LONG,
                size=2.0,
                stop_loss_price=91000.0,
                leverage=2.0,
                ref_price=95000.0,
                ct_val=0.01,
                source="MANUAL",
                intent_id="p1_manual_retry_same_001",
                verify_live_risk_and_protection=True,
            )
            retry_blocked = r2b.get("state") in {"FILLED", "UNKNOWN", "SUBMITTED", "PENDING_RECONCILIATION"}
        except IntentFrozenError:
            retry_blocked = True

        rec2 = oms2.recover_frozen_intents()
        rec_ok = any(r.get("state") == "FILLED" and float(r.get("filled_sz") or 0) == 2.0 for r in rec2)
        c2_pass = retry_blocked and len(a2.send_calls) == 1 and rec_ok
        matrix_rows.append(
            {
                "case_id": "E2_MANUAL_SAME_INTENT_RETRY_AND_RECOVER",
                "entrypoint": "MANUAL_OMS",
                "scenario": "受理后超时以同一 intent_id 重试不重复发单，重启恢复查询原 clOrdId 确认成交",
                "expected": "底层仅发1单且恢复确认 FILLED=2.0",
                "actual": f"calls={len(a2.send_calls)}, retry_blocked={retry_blocked}, recovered={rec2}",
                "orders_sent": len(a2.send_calls),
                "passed": c2_pass,
            }
        )

        # --- Case 3: Stale protection (>300s) MUST reject new risk across pre-trade gate ---
        l3 = PortfolioLedger(tdir / "c3.db", cfg)
        a3 = _IsolatedAuditOKXAdapter(mode="NORMAL")
        oms3 = OrderManagementSystem(cfg, l3, a3)
        stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=600)).strftime("%Y-%m-%dT%H:%M:%SZ")
        l3.save_reconcile_report({"status": "MATCHED", "checked_at": stale_ts, "discrepancies": []})
        r3_rejected = False
        r3_detail = ""
        try:
            r3 = oms3.submit_okx_order(
                market=Market.BTC,
                symbol="BTC/USDT",
                inst_id="BTC-USDT-SWAP",
                direction=Direction.LONG,
                size=2.0,
                stop_loss_price=91000.0,
                leverage=2.0,
                ref_price=95000.0,
                ct_val=0.01,
                source="MANUAL",
                intent_id="p1_stale_prot_001",
                verify_live_risk_and_protection=True,
            )
            r3_detail = str(r3.get("state") or "")
            r3_rejected = r3_detail == "REJECTED"
        except ValueError as exc:
            r3_rejected = True
            r3_detail = str(exc)
        c3_pass = r3_rejected and len(a3.send_calls) == 0
        matrix_rows.append(
            {
                "case_id": "E3_STALE_PROTECTION_BLOCKS_NEW_RISK",
                "entrypoint": "PRE_TRADE_RISK_GATE",
                "scenario": "对账/保护状态超过 300s 过期时拒绝新增敞口",
                "expected": "拒绝下单且交易所下单数=0",
                "actual": f"rejected={r3_rejected} ({r3_detail[:48]}), calls={len(a3.send_calls)}",
                "orders_sent": len(a3.send_calls),
                "passed": c3_pass,
            }
        )

        # --- Case 4: Auto entry partial fill + cancel preserves filled qty & flags insufficient protection ---
        l4 = PortfolioLedger(tdir / "c4.db", cfg)
        a4 = _IsolatedAuditOKXAdapter(mode="PARTIAL_FILL_CANCEL")
        oms4 = OrderManagementSystem(cfg, l4, a4)
        l4.save_reconcile_report({"status": "MATCHED", "checked_at": fresh_ts, "discrepancies": []})
        l4.save_okx_auto_config({"enabled": True})
        r4 = oms4.submit_okx_order(
            market=Market.BTC,
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG,
            size=5.0,
            stop_loss_price=91000.0,
            leverage=2.0,
            ref_price=95000.0,
            ct_val=0.01,
            source="OKX_AUTO",
            intent_id="p1_auto_partial_cancel_001",
            verify_live_risk_and_protection=True,
        )
        filled_rec = float(r4.get("filled_sz") or 0.0)
        prot4 = r4.get("protection_check") or {}
        auto4_after = l4.get_okx_auto_config()
        c4_pass = (
            filled_rec == 3.0
            and prot4.get("state") == "PROTECTION_MISSING"
            and bool(auto4_after.get("enabled", True)) is False
        )
        matrix_rows.append(
            {
                "case_id": "E4_AUTO_PARTIAL_FILL_CANCEL_AND_PROTECTION_GAP",
                "entrypoint": "OKX_AUTO_ENTRY",
                "scenario": "部分成交后撤单保留真实成交量(3/5张)，且成交后保护不足立即冻结自动交易",
                "expected": "filled=3.0, post_fill_protection!=PROTECTED_OK, okx_auto.enabled=False",
                "actual": f"filled={filled_rec}, prot={prot4.get('state')}, auto_enabled={auto4_after.get('enabled')}",
                "orders_sent": len(a4.send_calls),
                "passed": c4_pass,
            }
        )

        # --- Case 5: Auto pyramid add (existing 3 + add 2 = 5 contracts, only 3 protected) freezes auto-trading ---
        l5 = PortfolioLedger(tdir / "c5.db", cfg)
        a5 = _IsolatedAuditOKXAdapter(mode="ADD_PROTECTION_GAP")
        # Pre-seed existing 3-contract open position + 3-contract SL before add-on so pre-trade check passes
        a5.open_positions = [
            {
                "inst_id": "BTC-USDT-SWAP",
                "direction": "LONG",
                "contracts": 3.0,
                "quantity": 0.03,
                "avg_entry_price": 95000.0,
                "mark_price": 97500.0,
                "mgn_mode": "cross",
                "pos_side": "net",
            }
        ]
        a5.pending_algos = [
            {
                "algoId": "ALG_OLD_3",
                "instId": "BTC-USDT-SWAP",
                "ordType": "conditional",
                "side": "sell",
                "tdMode": "cross",
                "posSide": "net",
                "reduceOnly": "true",
                "sz": "3.0",
                "slTriggerPx": "92000.0",
                "state": "live",
            }
        ]
        oms5 = OrderManagementSystem(cfg, l5, a5)
        l5.save_reconcile_report({"status": "MATCHED", "checked_at": fresh_ts, "discrepancies": []})
        l5.save_okx_auto_config({"enabled": True})
        r5 = oms5.submit_okx_order(
            market=Market.BTC,
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG,
            size=2.0,
            stop_loss_price=92000.0,
            leverage=2.0,
            ref_price=97500.0,
            ct_val=0.01,
            source="OKX_AUTO_PYRAMID",
            intent_id="p1_auto_pyramid_prot_gap_001",
            verify_live_risk_and_protection=True,
            expected_total_contracts=5.0,
        )
        prot5 = r5.get("protection_check") or {}
        auto5_after = l5.get_okx_auto_config()
        c5_pass = (
            prot5.get("state") == "PROTECTION_MISSING"
            and float(prot5.get("required_contracts") or 0) == 5.0
            and float(prot5.get("covered_contracts") or 0) == 3.0
            and bool(auto5_after.get("enabled", True)) is False
        )
        matrix_rows.append(
            {
                "case_id": "E5_AUTO_PYRAMID_FULL_POS_PROTECTION_CHECK",
                "entrypoint": "OKX_AUTO_PYRAMID_ADD",
                "scenario": "原仓3张+加仓2张=5张但仅有3张保护单时，成交后核查必须识别缺口并冻结自动交易",
                "expected": "PROTECTION_MISSING (3/5) 且 okx_auto.enabled=False",
                "actual": f"prot={prot5.get('state')} ({prot5.get('covered_contracts')}/{prot5.get('required_contracts')}), auto_enabled={auto5_after.get('enabled')}",
                "orders_sent": len(a5.send_calls),
                "passed": c5_pass,
            }
        )

    dup_passed = all(
        r["passed"] for r in matrix_rows if r["case_id"] in {"E1_MANUAL_UNKNOWN_NO_SWAP", "E2_MANUAL_SAME_INTENT_RETRY_AND_RECOVER"}
    )
    prot_passed = all(
        r["passed"]
        for r in matrix_rows
        if r["case_id"] in {
            "E3_STALE_PROTECTION_BLOCKS_NEW_RISK",
            "E4_AUTO_PARTIAL_FILL_CANCEL_AND_PROTECTION_GAP",
            "E5_AUTO_PYRAMID_FULL_POS_PROTECTION_CHECK",
        }
    )
    all_passed = all(r["passed"] for r in matrix_rows)

    payload = {
        "verified_at_utc": now_iso,
        "commit": deployment_commit,
        "environment": "isolated_mock_adapter",
        "rule_version": cfg.framework.rule_version,
        "config_hash": cfg.config_hash(),
        "isolated_adapter_only": True,
        "real_demo_orders_verified": False,
        "duplicate_order_tests_passed": bool(dup_passed),
        "protection_recheck_tests_passed": bool(prot_passed),
        "all_cases_passed": bool(all_passed),
        "cases_total": len(matrix_rows),
        "cases_passed": sum(1 for r in matrix_rows if r["passed"]),
        "cases": matrix_rows,
    }

    if output_dir is not None:
        out_p = Path(output_dir)
        out_p.mkdir(parents=True, exist_ok=True)
        (out_p / "execution_safety.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        csv_p = out_p / "risk_matrix.csv"
        cols = ["case_id", "entrypoint", "scenario", "expected", "actual", "orders_sent", "passed"]
        with csv_p.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for r in matrix_rows:
                w.writerow({c: r.get(c, "") for c in cols})
        payload["execution_safety_json"] = str(out_p / "execution_safety.json")
        payload["risk_matrix_csv"] = str(csv_p)

    return payload


def build_legacy_issues_audit_report(
    *,
    ledger_db_path: str | Path,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """P1 / T33: Strictly read-only consolidation of legacy positions, adjustments & unresolved liquidation notice.

    Never mutates ledger.db and NEVER fabricates resolution for the uncorroborated liquidation prompt.
    """
    db_p = Path(ledger_db_path)
    now_iso = _utc_now_iso()
    positions: list[dict[str, Any]] = []
    adjustments: list[dict[str, Any]] = []
    oms_orders: list[dict[str, Any]] = []
    order_fills: list[dict[str, Any]] = []
    fee_events: list[dict[str, Any]] = []
    cash_rows: list[dict[str, Any]] = []
    legacy_alerts: list[dict[str, Any]] = []
    if db_p.exists():
        conn = sqlite3.connect(f"file:{db_p.resolve()}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            tbls = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "positions" in tbls:
                positions = [dict(r) for r in conn.execute("SELECT * FROM positions ORDER BY entry_time ASC").fetchall()]
            if "ledger_adjustments" in tbls:
                adjustments = [dict(r) for r in conn.execute("SELECT * FROM ledger_adjustments ORDER BY created_at ASC").fetchall()]
            if "oms_orders" in tbls:
                oms_orders = [dict(r) for r in conn.execute("SELECT * FROM oms_orders ORDER BY created_at ASC").fetchall()]
            if "order_fills" in tbls:
                order_fills = [dict(r) for r in conn.execute("SELECT * FROM order_fills ORDER BY event_time_utc ASC").fetchall()]
            if "fee_events" in tbls:
                fee_events = [dict(r) for r in conn.execute("SELECT * FROM fee_events ORDER BY event_time_utc ASC").fetchall()]
            if "cash_ledger" in tbls:
                cash_rows = [dict(r) for r in conn.execute("SELECT * FROM cash_ledger ORDER BY rowid ASC").fetchall()]
            if "alerts" in tbls:
                legacy_alerts = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT alert_id, created_at, market, symbol, alert_type, severity, title, message
                        FROM alerts
                        WHERE alert_type IN (
                            'STOP_LOSS', 'LIQUIDATION', 'RECONCILE_MISMATCH',
                            'OKX_AUTO_ENTRY', 'OKX_AUTO_EXIT', 'EMERGENCY_FLATTEN', 'POSITION_EXIT'
                        )
                        OR title LIKE '%强平%' OR title LIKE '%止损%' OR title LIKE '%对账%'
                        ORDER BY created_at ASC
                        LIMIT 200
                        """
                    ).fetchall()
                ]
        finally:
            conn.close()

    # F37 / T33: Assemble unified chronological timeline of legacy positions, stops, fills, cashflows & liquidation notice
    timeline: list[dict[str, Any]] = []
    for p in positions:
        timeline.append(
            {
                "event_time_utc": str(p.get("entry_time") or ""),
                "category": "POSITION_OPEN",
                "market": p.get("market"),
                "symbol": p.get("symbol"),
                "ref_id": p.get("position_id"),
                "direction": p.get("direction"),
                "quantity": p.get("quantity"),
                "price": p.get("avg_entry_price"),
                "stop_price": p.get("initial_stop_price") or p.get("current_stop_price"),
                "notes": p.get("notes"),
            }
        )
        if str(p.get("status") or "").upper() == "CLOSED" or p.get("exit_time"):
            timeline.append(
                {
                    "event_time_utc": str(p.get("exit_time") or p.get("updated_at") or ""),
                    "category": "POSITION_CLOSE_OR_STOP",
                    "market": p.get("market"),
                    "symbol": p.get("symbol"),
                    "ref_id": p.get("position_id"),
                    "direction": p.get("direction"),
                    "quantity": p.get("quantity"),
                    "price": p.get("exit_price"),
                    "realized_pnl": p.get("realized_pnl"),
                    "exit_reason": p.get("exit_reason"),
                }
            )
    for o in oms_orders:
        timeline.append(
            {
                "event_time_utc": str(o.get("created_at") or ""),
                "category": "OMS_ORDER",
                "market": o.get("market"),
                "symbol": o.get("symbol"),
                "ref_id": o.get("cl_ord_id"),
                "exchange_ord_id": o.get("exchange_ord_id"),
                "state": o.get("state"),
                "requested_sz": o.get("requested_sz"),
                "filled_sz": o.get("filled_sz"),
                "avg_fill_price": o.get("avg_fill_price"),
                "stop_loss_price": o.get("stop_loss_price"),
                "fee_paid": o.get("fee_paid"),
            }
        )
    for fl in order_fills:
        timeline.append(
            {
                "event_time_utc": str(fl.get("event_time_utc") or ""),
                "category": "EXCHANGE_FILL",
                "market": fl.get("market"),
                "symbol": fl.get("symbol"),
                "ref_id": fl.get("exchange_event_id"),
                "qty": fl.get("qty"),
                "price": fl.get("price"),
                "fee": fl.get("fee"),
            }
        )
    for fe in fee_events:
        timeline.append(
            {
                "event_time_utc": str(fe.get("event_time_utc") or ""),
                "category": f"FEE_OR_{fe.get('fee_type', 'FUNDING')}",
                "market": fe.get("market"),
                "symbol": fe.get("symbol"),
                "ref_id": fe.get("exchange_event_id"),
                "amount": fe.get("amount"),
                "currency": fe.get("currency"),
            }
        )
    for cr in cash_rows:
        timeline.append(
            {
                "event_time_utc": str(cr.get("created_at") or cr.get("timestamp") or ""),
                "category": "CASH_MOVEMENT",
                "market": cr.get("market"),
                "symbol": cr.get("symbol"),
                "ref_id": str(cr.get("entry_id") or cr.get("id") or ""),
                "delta": cr.get("amount") or cr.get("delta"),
                "reason": cr.get("event_type") or cr.get("reason") or cr.get("note"),
            }
        )
    for adj in adjustments:
        timeline.append(
            {
                "event_time_utc": str(adj.get("created_at") or ""),
                "category": "LEDGER_ADJUSTMENT",
                "market": adj.get("market"),
                "symbol": adj.get("symbol"),
                "ref_id": adj.get("adjustment_id"),
                "position_id": adj.get("position_id"),
                "delta_amount": adj.get("delta_amount"),
                "status": adj.get("status"),
                "evidence_ref": adj.get("evidence_ref"),
            }
        )
    for al in legacy_alerts:
        timeline.append(
            {
                "event_time_utc": str(al.get("created_at") or ""),
                "category": f"ALERT:{al.get('alert_type')}",
                "market": al.get("market"),
                "symbol": al.get("symbol"),
                "ref_id": al.get("alert_id"),
                "severity": al.get("severity"),
                "title": al.get("title"),
            }
        )
    timeline.append(
        {
            "event_time_utc": "UNCORROBORATED_HISTORICAL_NOTICE",
            "category": "PENDING_LIQUIDATION_VERIFICATION",
            "market": "BTC",
            "symbol": "BTC/USDT",
            "ref_id": "LEGACY-BTC-LIQUIDATION-NOTICE",
            "position_id": "POS-BTC-79539884",
            "status": "PENDING_VERIFICATION",
            "note": "OKX positions-history shows normal close (type=2, liqPenalty=0); independent exchange liquidation bill (type=3/4) still uncorroborated -> blocks G2.",
        }
    )
    timeline.sort(key=lambda x: (str(x.get("event_time_utc") or "9999"), str(x.get("category") or "")))

    adj_by_pos = {str(a.get("position_id") or ""): a for a in adjustments}
    items: list[dict[str, Any]] = []

    btc_adj = adj_by_pos.get("POS-BTC-79539884")
    items.append(
        {
            "id": "LEGACY-BTC-PNL-RECON",
            "position_id": "POS-BTC-79539884",
            "symbol": "BTC/USDT",
            "title": "BTC 历史模拟空仓净损益与保护止损对账 (+2.513260 USDT 调账)",
            "status": "RESOLVED" if (btc_adj and str(btc_adj.get("status")) == "VERIFIED_USER_AUTHORIZED") else "PENDING_VERIFICATION",
            "delta_usdt": float(btc_adj["delta_amount"]) if btc_adj else None,
            "evidence_ref": str(btc_adj.get("evidence_ref") or "MISSING") if btc_adj else "MISSING",
            "notes": str(btc_adj.get("reason") or "") if btc_adj else "未在主账本中找到对应已核实调账记录",
        }
    )

    nvda_adj = adj_by_pos.get("POS-US_STOCK-B34BE615")
    items.append(
        {
            "id": "LEGACY-NVDA-PNL-RECON",
            "position_id": "POS-US_STOCK-B34BE615",
            "symbol": "NVDA",
            "title": "NVDA 历史模拟空仓平仓与净损益对账 (+0.029349 USDT 调账)",
            "status": "RESOLVED" if (nvda_adj and str(nvda_adj.get("status")) == "VERIFIED_USER_AUTHORIZED") else "PENDING_VERIFICATION",
            "delta_usdt": float(nvda_adj["delta_amount"]) if nvda_adj else None,
            "evidence_ref": str(nvda_adj.get("evidence_ref") or "MISSING") if nvda_adj else "MISSING",
            "notes": str(nvda_adj.get("reason") or "") if nvda_adj else "未在主账本中找到对应已核实调账记录",
        }
    )

    # Explicitly preserve the uncorroborated liquidation notice as PENDING_VERIFICATION (blocks G2 until corroborated!)
    items.append(
        {
            "id": "LEGACY-BTC-LIQUIDATION-NOTICE",
            "position_id": "POS-BTC-79539884",
            "symbol": "BTC/USDT",
            "title": "用户曾看到的强平提示缺少独立交易所强平事件证据 (type=3/4 或 liqPenalty<0)",
            "status": "PENDING_VERIFICATION",
            "delta_usdt": None,
            "evidence_ref": "okx_demo:positions-history:4197654040257785859 (type=2, liqPenalty=0; 尚无独立强平 billId/事件)",
            "notes": "按 T33 原则保留独立未决疑点，空仓与已调账均不代替强平提示查证；在补齐独立事件证据前继续阻断 G2。",
        }
    )

    open_items = [it for it in items if it["status"] != "RESOLVED"]
    payload = {
        "verified_at_utc": now_iso,
        "source_ledger_path": str(db_p),
        "positions_checked": len(positions),
        "adjustments_checked": len(adjustments),
        "oms_orders_checked": len(oms_orders),
        "fills_checked": len(order_fills),
        "fee_events_checked": len(fee_events),
        "cash_movements_checked": len(cash_rows),
        "alerts_checked": len(legacy_alerts),
        "timeline_events_count": len(timeline),
        "open_items_count": len(open_items),
        "g2_blocked": len(open_items) > 0,
        "blocks_g2_release": len(open_items) > 0,
        "items": items,
        "unified_timeline": timeline,
    }

    if output_dir is not None:
        out_p = Path(output_dir)
        out_p.mkdir(parents=True, exist_ok=True)
        out_f = out_p / "legacy_issues.json"
        out_f.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tl_f = out_p / "legacy_event_timeline.jsonl"
        with tl_f.open("w", encoding="utf-8") as f_tl:
            for ev in timeline:
                f_tl.write(json.dumps(ev, ensure_ascii=False) + "\n")
        payload["legacy_issues_json"] = str(out_f)
        payload["legacy_event_timeline_jsonl"] = str(tl_f)

    return payload
