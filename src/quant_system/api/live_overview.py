"""Operator-only, read-only projection. Excludes raw account data and unused tickets."""

from __future__ import annotations

import json

import pandas as pd

from quant_system.api.live_checks import (
    SignalUnavailable,
    candidates,
    market_restriction,
)
from quant_system.execution.live_account import (
    AccountBlocked,
    LiveLimits,
    dashboard_watch,
    drawdown_lock,
    face_matches,
    get_state,
    holdings_verified,
    live_book,
    live_credentials,
    monitor_fresh,
    risk_snapshot,
    venue_pending,
)


def projected(data, *fields):
    return {key: data[key] for key in fields if key in data}


def pending_closes(book):
    with book._connect() as conn:
        rows = conn.execute("""SELECT p.position_id FROM live_confirmations c
            JOIN positions p ON p.position_id=json_extract(c.payload,'$.order.position_id')
            WHERE p.status='OPEN' AND c.state IN ('SENDING','REDUCE_SUBMITTED','UNKNOWN')""")
        return {r[0] for r in rows}


def entry_controls(source, book, info, limits):
    monitor = get_state(book, "live_monitor")
    info["monitor"] = projected(monitor, "at", "issues", "status")
    info["monitor_fresh"] = monitor_fresh(book, source)
    if monitor.get("access"):
        info["blockers"].append(monitor["access"])
    try:
        daily = risk_snapshot(book)
        info["daily"] = daily
        if limits:
            if daily["entries"] >= limits.max_daily_entries:
                info["blockers"].append("已达今日实盘开仓笔数上限")
            if reason := drawdown_lock(book, daily, limits):
                info["blockers"].append(reason)
    except AccountBlocked as exc:
        info["blockers"].append(str(exc))
    info["lock"] = book.get_kill_switch()
    if info["lock"]["active"]:
        info["blockers"].append(info["lock"]["reason"] or "已禁止实盘新开仓")
    if (
        source.get_kill_switch()["active"]
        or source.get_safe_mode()["safe_mode"]
        or source.get_scan_drain()["active"]
    ):
        info["blockers"].append("系统风险锁或发布维护中")
    if not info["monitor_fresh"]:
        info["blockers"].append("后台巡检异常或已过期，请核对账户保护")
    if book.list_pending_oms_orders() or venue_pending(book):
        info["blockers"].append("有未决实盘委托，等待核对结果")
    if not holdings_verified(book):
        info["blockers"].append("当前仓位仍待完整对账，请核对实盘与保护单")
    if book.pending_exits():
        info["blockers"].append("已有待退出仓位，请先核对")


def offered_signals(source, book, signals, positions):
    reserved = {(p["market"], p["symbol"]) for p in positions + book.list_pending_oms_orders()}
    exits = book.last_exits()

    def offered(signal):
        key = (signal["market"], signal["symbol"])
        closed = exits.get((*key, signal["direction"]))
        return key not in reserved and (
            not closed
            or pd.to_datetime(closed, utc=True) < pd.to_datetime(signal["confirmed_at"], utc=True)
        )

    return [
        {**s, "restriction": market_restriction(source, book, s, positions)}
        for s in signals
        if offered(s)
    ]


def dashboard_live(source, store, *, operator):
    """Never query the exchange, issue tickets, disclose symbols or expose balances here."""
    state = dashboard_watch(source, store, operator=operator)
    if not operator or state["status"] != "MATCHED":
        return state
    try:
        if source.config.system.environment != "paper" or not store.load_okx().simulated:
            return {"status": "ENVIRONMENT_BLOCKED"}
        creds = live_credentials(store)
        if not creds:
            return {"status": "WAITING"}
        book = live_book(source.config, creds, read_only=True)
        info = {"blockers": []}
        entry_controls(source, book, info, LiveLimits.read(store))
        if info["blockers"]:
            return state
        signals = offered_signals(source, book, candidates(source), book.list_positions(status="OPEN"))
        count = sum(not signal["restriction"] for signal in signals)
        if count:
            state["candidate_count"] = count
    except SignalUnavailable:
        return {"status": "SIGNAL_UNAVAILABLE"}
    except AccountBlocked:
        return {"status": "ACCESS_BLOCKED"}
    except Exception:
        # Failure to verify real access or parse a scan must not take down the paper dashboard.
        return {"status": "UNKNOWN"}
    return state


def account_overview(source, book, adapter, info, limits):
    signals = info["signals"]
    info["account"] = adapter.creds.masked_summary()["api_key_masked"]
    if not book.db_path.exists():
        info["blockers"].append("等待首次后台巡检，实盘暂不可开仓")
        info.update(
            blocked=True, lock={"active": False}, monitor_fresh=False, reconcile={"discrepancies": []}
        )
        return info
    positions = book.list_positions(status="OPEN")
    closing = pending_closes(book)
    report = book.get_last_reconcile_report() or {}
    coverage = {row["inst_id"]: row for row in report.get("coverage", [])}
    entry_controls(source, book, info, limits)
    with book._connect() as conn:
        info["events"] = [
            dict(r)
            for r in conn.execute(
                "SELECT recorded_at,name,client_id FROM live_events ORDER BY id DESC LIMIT 30"
            )
        ]
    for position in positions:
        position["closing"] = position["position_id"] in closing
        entry = book.linked_entry(position["position_id"])
        if entry:
            position["inst_id"] = entry["inst_id"]
            position["contracts"] = entry["filled_sz"]
            proof = coverage.get(entry["inst_id"])
            if proof and proof.get("position_id") == position["position_id"]:
                position["protection"] = {
                    **proof,
                    "verified": proof.get("verified") is True and face_matches(position, entry, proof),
                }
    info["signals"] = offered_signals(source, book, signals, positions)
    with book._connect() as conn:
        rows = conn.execute("""SELECT c.payload,c.state, c.result AS client_id, x.event_key AS settled, o.state AS order_state
            FROM live_confirmations c LEFT JOIN exchange_closures x
            ON x.position_id=json_extract(c.payload, '$.order.position_id')
            LEFT JOIN oms_orders o ON o.cl_ord_id=c.result
            WHERE c.state != 'PREVIEW' ORDER BY c.rowid DESC LIMIT 20""").fetchall()
        closures = conn.execute("""SELECT p.symbol,p.direction,p.exit_time,p.exit_price,p.exit_reason,p.realized_pnl,
            json_extract(x.evidence, '$.gross') AS gross,json_extract(x.evidence, '$.settled') AS settled,
            json_extract(x.evidence, '$.entry_order_id') AS entry_order_id,
            json_extract(x.evidence, '$.entry_trade_ids') AS entry_trade_ids,
            json_extract(x.evidence, '$.exit_order_ids') AS exit_order_ids,
            json_extract(x.evidence, '$.exit_trade_ids') AS exit_trade_ids,
            json_array_length(x.evidence, '$.bill_ids') AS bill_count,
            json_extract(x.evidence, '$.fee') AS fee,json_extract(x.evidence, '$.funding') AS funding,
            json_extract(x.evidence, '$.penalty') AS penalty
            FROM exchange_closures x JOIN positions p ON x.position_id=p.position_id
            WHERE p.status='CLOSED' ORDER BY p.exit_time DESC LIMIT 20""").fetchall()
    info.update(
        positions=[
            projected(
                p,
                "market",
                "symbol",
                "direction",
                "position_id",
                "entry_time",
                "quantity",
                "avg_entry_price",
                "current_stop_price",
                "closing",
                "inst_id",
                "contracts",
                "protection",
            )
            for p in positions
        ],
        closures=[
            {
                **dict(row),
                **{k: json.loads(row[k] or "[]") for k in ("entry_trade_ids", "exit_order_ids", "exit_trade_ids")},
            }
            for row in closures
        ],
        orders=[
            projected(
                o,
                "cl_ord_id",
                "exchange_ord_id",
                "state",
                "created_at",
                "updated_at",
                "market",
                "symbol",
                "inst_id",
                "direction",
                "requested_sz",
                "filled_sz",
                "avg_fill_price",
                "fee_paid",
                "stop_loss_price",
                "simulated",
                "order_type",
            )
            for o in book.list_oms_orders(limit=20)
        ],
        confirmations=[
            {
                **projected(
                    json.loads(row["payload"])["order"],
                    "market",
                    "symbol",
                    "direction",
                    "action",
                    "inst_id",
                    "size",
                    "confirmed_at",
                    "limit",
                    "stop",
                    "loss",
                    "receipt_state",
                    "exchange_ord_id",
                    "filled_sz",
                    "avg_fill_price",
                    "fee_paid",
                ),
                "client_id": row["client_id"],
                "state": "CLOSE_UNVERIFIED"
                if row["settled"] and row["state"] in {"REDUCE_SUBMITTED", "UNKNOWN"}
                else (
                    row["order_state"]
                    if row["state"]
                    in {
                        "PENDING_RECONCILIATION",
                        "PARTIALLY_FILLED",
                        "UNKNOWN_NEED_CHECK",
                        "UNKNOWN",
                    }
                    and row["order_state"]
                    else row["state"]
                ),
            }
            for row in rows
        ],
        reconcile={
            **projected(report, "status", "checked_at", "matched_count"),
            "discrepancies": [
                projected(issue, "type", "symbol") for issue in report.get("discrepancies", [])
            ],
        },
        blocked=bool(info["blockers"]),
        blockers=list(dict.fromkeys(info["blockers"])),
    )
    return info
