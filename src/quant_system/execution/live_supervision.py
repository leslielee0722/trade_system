"""Read-only exchange monitoring. Never submit, cancel or replace live orders here."""

from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime, timezone

from quant_system.execution.live_account import (
    AccountBlocked,
    LiveLimits,
    access_warning,
    account_lock,
    checked_account,
    daily_risk,
    drawdown_lock,
    event,
    get_state,
    live_book,
    live_credentials,
    own_funds,
    save_state,
    venue_pending,
)
from quant_system.execution.live_receipts import check_receipt
from quant_system.execution.okx_adapter import OKXExecutionAdapter
from quant_system.execution.oms import PositionReconciler
from quant_system.execution.settlement import FORCED_EXIT_LOCKS


def recover_interrupted(book):
    """Under the inter-process lock only. VERIFYING never crossed the transport boundary."""
    with book._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT * FROM live_confirmations WHERE state IN ('VERIFYING','SENDING')"
        ).fetchall()
        for row in rows:
            client = row["result"]
            state = "UNKNOWN"
            if row["state"] == "VERIFYING":
                # Only the first POST /trade/order moves this record into SENDING.
                order = conn.execute(
                    "SELECT state FROM oms_orders WHERE cl_ord_id=?", (client,)
                ).fetchone()
                if not order or order["state"] == "CREATED":
                    now = datetime.now(timezone.utc).isoformat()
                    conn.execute(
                        "UPDATE oms_orders SET state='REJECTED',updated_at=?,error_msg='未发送，进程中断' "
                        "WHERE cl_ord_id=? AND state='CREATED' AND simulated=0",
                        (now, client),
                    )
                    conn.execute(
                        "UPDATE strategy_intents SET state='REJECTED', updated_at=? "
                        "WHERE cl_ord_id=? AND state='SENDING'",
                        (now, client),
                    )
                    state = "BLOCKED"
            conn.execute("UPDATE live_confirmations SET state=? WHERE ticket=?", (state, row["ticket"]))
            conn.execute(
                "INSERT INTO live_events(recorded_at,name,actor,client_id,detail) VALUES(?,?,?,?,?)",
                (time.time(), state, "RECOVERY", client, "{}"),
            )


def refresh_closes(book, adapter):
    """A cancel with zero fills needs proof. A flat account alone never settles a position."""
    with book._connect() as conn:
        rows = conn.execute("""SELECT c.* FROM live_confirmations c
            JOIN positions p ON p.position_id=json_extract(c.payload,'$.order.position_id')
            WHERE (p.status='OPEN' OR json_extract(c.payload,'$.version')=2)
            AND c.state IN ('REDUCE_SUBMITTED','UNKNOWN') AND c.result IS NOT NULL""").fetchall()
    for row in rows:
        payload = json.loads(row["payload"])
        order = payload["order"]
        client = row["result"]
        if order.get("receipt_state") == "filled":
            continue
        try:
            detail = adapter.get_order_detail(order["inst_id"], cl_ord_id=client)
            exchange = check_receipt(
                {**order, "cl_ord_id": client, "order_type": "market", "requested_sz": order["size"]},
                detail,
                closing=True,
            )
        except Exception:
            continue
        qty = float(detail["acc_fill_sz"])
        if qty < order.get("filled_sz", 0):
            continue
        state = row["state"]
        if detail["state"] in {"canceled", "mmp_canceled"} and not qty:
            state = "CANCELED"
        elif qty:
            state = "REDUCE_SUBMITTED"
        order.update(
            exchange_ord_id=exchange,
            filled_sz=qty,
            avg_fill_price=detail["avg_px"],
            fee_paid=detail["fee"],
            receipt_state=detail["state"],
        )
        with book._connect() as conn:
            conn.execute(
                "UPDATE live_confirmations SET state=?,payload=? WHERE ticket=?",
                (state, json.dumps(payload, allow_nan=False), row["ticket"]),
            )


def verify_closed_requests(book):
    """A venue stop can beat a manual close. Never attribute the exit to an unproven request."""
    conflicts = []
    with book._connect() as conn:
        rows = conn.execute("""SELECT c.payload,c.ticket,c.result,c.state,x.evidence FROM live_confirmations c
            JOIN exchange_closures x ON x.position_id=json_extract(c.payload,'$.order.position_id')
            WHERE c.state IN ('UNKNOWN','REDUCE_SUBMITTED','CANCELED') AND json_extract(c.payload,'$.version')=2""").fetchall()
        for row in rows:
            order = json.loads(row["payload"])["order"]
            receipt = order.get("receipt_state")
            if receipt not in {"filled", "canceled", "mmp_canceled"}:
                continue
            history = json.loads(row["evidence"])
            if (
                row["state"] == "CANCELED"
                and order.get("exchange_ord_id") not in (history.get("exit_order_ids") or [])
                and row["result"] not in (history.get("exit_client_ids") or [])
            ):
                # A zero-fill cancellation is consistent with a different stop or manual exit.
                continue
            entry = conn.execute(
                """SELECT exchange_ord_id,fee_paid,filled_sz FROM oms_orders
                                WHERE mirror_position_id=? AND simulated=0 AND source='MANUAL_OKX'""",
                (order["position_id"],),
            ).fetchall()
            if (
                len(entry) != 1
                or receipt != "filled"
                or history["reason"] != "EXCHANGE_CLOSE"
                or history.get("penalty") != 0
                or history.get("exit_order_ids") != [order.get("exchange_ord_id")]
                or history.get("exit_client_ids") != [row["result"]]
                or not history.get("exit_trade_ids")
                or history["entry_order_id"] != entry[0]["exchange_ord_id"]
                or order["entry_exchange_ord_id"] != entry[0]["exchange_ord_id"]
                or datetime.fromisoformat(history["closed_at"]).timestamp() < order["confirmed_at"] - 5
                or order["filled_sz"] != entry[0]["filled_sz"]
                or not math.isclose(order["avg_fill_price"], history["price"], rel_tol=1e-7)
                or not math.isclose(
                    -order["fee_paid"] - entry[0]["fee_paid"], history["fee"], abs_tol=1e-7
                )
            ):
                conflicts.append(
                    {
                        "type": "CLOSE_RECEIPT_MISMATCH",
                        "symbol": order["symbol"],
                        "detail": "手工平仓回报与仓位历史不符，请核对止损和成交明细",
                    }
                )
                continue
            updated = conn.execute(
                """UPDATE live_confirmations SET state='CLOSED' WHERE ticket=?
                                   AND state IN ('UNKNOWN','REDUCE_SUBMITTED')""",
                (row["ticket"],),
            )
            if updated.rowcount:
                conn.execute(
                    """INSERT INTO live_events(recorded_at,name,actor,client_id,detail)
                               VALUES(?, 'CLOSE_VERIFIED', 'RECONCILE', ?, '{}')""",
                    (time.time(), row["result"]),
                )
    return conflicts


def reconcile_live(book, adapter, *, account_verified=False):
    """Called with account_lock held. Only GETs are allowed by the transport."""
    if not account_verified:
        checked_account(book, adapter)
    refresh_closes(book, adapter)
    report = PositionReconciler(book.config, book, adapter).reconcile(push_wechat=False, manual_live=True)
    findings = report["discrepancies"]
    findings.extend(verify_closed_requests(book))
    for settled in report.get("settled", []):
        if reason := FORCED_EXIT_LOCKS.get(settled["reason"]):
            findings.append({"type": settled["reason"], "detail": reason})
    pending = venue_pending(book)
    seen = {o["cl_ord_id"] for o in book.list_pending_oms_orders()}
    for row in pending:
        if row["result"] not in seen:
            findings.append({"type": "PENDING_ORDER", "detail": "实盘确认结果未决，请核对交易所回报"})
    normal = adapter.get_pending_orders()
    if not isinstance(normal, list):
        raise AccountBlocked("无法确认实盘在途委托")
    for o in normal:
        if o.get("clOrdId") not in seen:
            findings.append({"type": "UNTRACKED_ORDER", "detail": "交易所存在其他活动委托"})
            break
    if findings and report["status"] == "MATCHED":
        report.update(status="MISMATCH", summary="实盘尚有未决委托或未核验的条件单")
    if findings and {d["type"] for d in findings} == {"PENDING_ORDER"}:
        report.update(status="PENDING_RECONCILIATION", summary="实盘委托尚待交易所回报")
    if report["status"] == "MATCHED":
        report["summary"] = "实盘仓位与保护单核对一致"
    elif report["status"] in {"MISMATCH", "UNKNOWN"}:
        report["summary"] = "实盘核对未通过，请到 OKX 核对持仓、委托和止损"
        last = book.get_last_reconcile_report() or {}
        reason_codes = [d["type"] for d in findings] or ["QUERY_UNAVAILABLE"]
        if (
            last.get("status") != report["status"]
            or [d["type"] for d in last.get("discrepancies", [])] != reason_codes
        ):
            book.record_alert(
                market="OKX",
                symbol="LIVE",
                alert_type="LIVE_RECONCILE",
                severity="CRITICAL",
                title=report["summary"],
                message=" / ".join(reason_codes),
                detail={"issues": reason_codes},
            )
    if report["status"] in {"UNKNOWN", "MISMATCH"} and not book.get_kill_switch()["active"]:
        book.set_kill_switch(True, "实盘仓位、委托或止损核对未通过", mode="BLOCK_NEW_ORDERS")
        event(book, "FROZEN", "MONITOR", reasons=[d["type"] for d in findings])
    report["auto_trading_paused"] = True
    book.save_reconcile_report(report)
    return report


def watch_live_account(source, store, *, adapter_factory=None):
    """Worker path. Do not initialize a live database or make a request with missing credentials."""
    creds = live_credentials(store)
    if not creds:
        from quant_system.ops.live_backup import has_active_books

        if has_active_books(source.config.system.data_dir):
            return {"status": "ORPHANED_BOOK"}
        return {"status": "NOT_CONFIGURED"}
    if source.config.system.environment != "paper" or not store.load_okx().simulated:
        return {"status": "ENVIRONMENT_BLOCKED"}
    book = live_book(source.config, creds)
    adapter = (adapter_factory or OKXExecutionAdapter)(creds)
    try:
        with account_lock(book), adapter.live_connection():
            start = time.time()
            try:
                recover_interrupted(book)
                identity = checked_account(book, adapter)
                report = reconcile_live(book, adapter, account_verified=True)
                balance = adapter.get_account_balance()
                if balance.get("simulated") is not False:
                    raise AccountBlocked("实盘余额环境不符")
                equity = float(balance["total_eq_usd"])
                daily = daily_risk(book, equity)
                problem = drawdown_lock(book, daily, LiveLimits.read(store))
                if problem and not book.get_kill_switch()["active"]:
                    book.set_kill_switch(True, problem, mode="BLOCK_NEW_ORDERS")
                    event(book, "FROZEN", "MONITOR", reasons=["DRAWDOWN"])
                # Entry restrictions never suppress supervision or confirmation to exit.
                restriction = access_warning(identity)
                if not restriction:
                    try:
                        own_funds(balance, identity)
                    except AccountBlocked as exc:
                        restriction = str(exc)
                state = {
                    "status": report["status"],
                    "at": start,
                    "access": restriction,
                    "issues": [d["type"] for d in report["discrepancies"]],
                }
            except Exception:
                state = {"status": "UNKNOWN", "at": start, "issues": ["QUERY_UNAVAILABLE"]}
                if (
                    book.list_positions(status="OPEN")
                    or book.list_pending_oms_orders()
                    or venue_pending(book)
                ):
                    if not book.get_kill_switch()["active"]:
                        book.set_kill_switch(True, "实盘巡检失联，必须重新对账", mode="BLOCK_NEW_ORDERS")
            state.update(
                commit=os.getenv("DEPLOYMENT_COMMIT", "local"), config=source.config.config_hash()
            )
            old = get_state(book, "live_monitor")
            save_state(book, "live_monitor", state)
            if any(old.get(k) != state.get(k) for k in ("status", "issues", "access")):
                event(book, "MONITOR", "WORKER", **state)
            return state
    except AccountBlocked:
        return {"status": "BUSY"}
