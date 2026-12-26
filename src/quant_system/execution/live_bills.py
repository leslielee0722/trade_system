"""One independent OKX account-bill chain per ordinary manual USDT swap exit."""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any


class ForcedBill(ValueError):
    """Bill evidence contradicts a normal complete exit. Do not attribute a client order."""


def _amount(row, field, *, positive=False):
    raw = row[field]
    if type(raw) not in (str, int, float):
        raise ValueError(field)
    v = float(raw)
    if not math.isfinite(v) or (positive and v <= 0):
        raise ValueError(field)
    return v


def _identifier(row: dict, field: str) -> str:
    v = row[field]
    if not isinstance(v, str) or not v.strip() or v != v.strip():
        raise ValueError(field)
    return v


def _require_equal(actual, expected, *, rel_tol=1e-9, abs_tol=0):
    if not math.isclose(actual, expected, rel_tol=rel_tol, abs_tol=abs_tol):
        raise ValueError("账单与仓位记录不符")


def verify_close_bills(
    order: dict, receipt, rows: list[dict[str, Any]], opened_ms: int, *, margin_mode="isolated"
) -> dict[str, tuple[str, ...]]:
    """Require every fill, quantity, cost and exit identifier; never return account balances."""
    if not isinstance(rows, list) or not rows or receipt.reason != "EXCHANGE_CLOSE":
        raise ValueError("缺少普通全平的账户账单")
    closed_ms = round(datetime.fromisoformat(receipt.closed_at).timestamp() * 1000)
    long = order["direction"] == "LONG"
    opening, closing = ("3", "5") if long else ("4", "6")
    seen, trades, exit_orders, exit_clients = set(), set(), set(), set()
    legs = {opening: [], closing: []}
    charges, funding = [], []
    for row in rows:
        bill = _identifier(row, "billId")
        kind, sub = row["type"], row["subType"]
        if (
            bill in seen
            or row["instType"] != "SWAP"
            or row["instId"] != order["inst_id"]
            or row["ccy"] != "USDT"
            or not opened_ms - 5000 <= int(row["ts"]) <= closed_ms + 30000
        ):
            raise ValueError("账户账单重复或不属于本次持仓")
        seen.add(bill)
        if kind in {"5", "9"} or sub in {
            "100",
            "101",
            "102",
            "103",
            "104",
            "105",
            "106",
            "107",
            "110",
            "111",
            "125",
            "126",
            "127",
            "128",
        }:
            raise ForcedBill("账单含强平或自动减仓，需核实完整仓位历史")
        if kind == "8" and sub in {"173", "174"}:
            funding.append(_amount(row, "pnl"))
            continue
        if kind != "2" or sub not in legs or row.get("mgnMode") != margin_mode:
            raise ValueError("账单含其他交易或持仓模式不符")
        trade = _identifier(row, "tradeId")
        oid = _identifier(row, "ordId")
        if trade in trades or not opened_ms <= int(row["fillTime"]) <= closed_ms + 5000:
            raise ValueError("账单成交编号重复或时间不符")
        trades.add(trade)
        if sub == opening:
            if oid != receipt.entry_order_id or row.get("clOrdId") != receipt.entry_client_id:
                raise ValueError("开仓账单不属于原委托")
        else:
            if oid == receipt.entry_order_id:
                raise ValueError("平仓账单不能重用开仓委托")
            exit_orders.add(oid)
            # An exchange-triggered stop may have no client id. It can prove a close,
            # but it can never validate an unrelated manual confirmation.
            client = row.get("clOrdId") or ""
            if not isinstance(client, str):
                raise ValueError("平仓账单客户单号无效")
            exit_clients.add(client)
        legs[sub].append(row)
        charges.append(_amount(row, "fee"))
    for code, price in ((opening, order["avg_fill_price"]), (closing, receipt.price)):
        fills = legs[code]
        qty = math.fsum(_amount(b, "sz", positive=True) for b in fills)
        if not fills:
            raise ValueError("开仓或平仓账单不完整")
        _require_equal(qty, order["filled_sz"], rel_tol=1e-10)
        value = math.fsum(_amount(b, "sz") * _amount(b, "px", positive=True) for b in fills)
        _require_equal(value / qty, price, rel_tol=1e-7)
    if {b["tradeId"] for b in legs[opening]} != set(receipt.entry_trade_ids):
        raise ValueError("开仓账单与原始成交编号不符")
    _require_equal(math.fsum(_amount(b, "fee") for b in legs[opening]), -order["fee_paid"], abs_tol=1e-7)
    _require_equal(math.fsum(_amount(b, "pnl") for b in legs[closing]), receipt.gross, abs_tol=1e-6)
    _require_equal(math.fsum(charges), receipt.fee, abs_tol=1e-7)
    _require_equal(math.fsum(funding), receipt.funding, abs_tol=1e-7)
    return {
        "bill_ids": tuple(sorted(seen)),
        "exit_order_ids": tuple(sorted(exit_orders)),
        "exit_trade_ids": tuple(sorted(b["tradeId"] for b in legs[closing])),
        "exit_client_ids": tuple(sorted(exit_clients)),
    }
