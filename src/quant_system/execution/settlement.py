"""Conservative reconciliation of fully closed, OMS-linked positions."""

import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class Closure:
    key: str
    position_id: str
    quantity: float
    price: float
    closed_at: str
    net: float
    fee: float
    funding: float
    penalty: float
    reason: str

    def evidence(self):
        return asdict(self)


def match_closure(position, order, fills, history, *, manual_live=False):
    """Require a unique exchange lifecycle and an independently matched opening fill.
    Never infer a close from an empty positions response. Complex/partial cases remain frozen.
    """
    if not order or order["state"] != "FILLED":
        return None
    if manual_live:
        if order["simulated"] != 0 or order.get("source") != "MANUAL_OKX":
            return None
    elif not order["simulated"]:
        return None
    if (
        position["adds_count"]
        or position["realized_pnl"]
        or position["quantity"] != position["initial_quantity"]
    ):
        return None
    if (
        order["mirror_position_id"] != position["position_id"]
        or order["direction"] != position["direction"]
    ):
        return None
    inst = order["inst_id"]
    if not inst.endswith("-USDT-SWAP") or not order["exchange_ord_id"]:
        return None
    qty = order["filled_sz"]
    if not math.isclose(qty * order["ct_val"], position["quantity"]):
        return None
    entries = [
        f
        for f in fills
        if f["instId"] == inst and f["ordId"] == order["exchange_ord_id"]
    ]
    if not entries or len({f["tradeId"] for f in entries}) != len(entries):
        return None
    side = "buy" if position["direction"] == "LONG" else "sell"
    if any(f["side"] != side for f in entries) or not math.isclose(
        sum(float(f["fillSz"]) for f in entries), qty
    ):
        return None
    opened = min(int(f["ts"]) for f in entries)
    matches = [
        r
        for r in history
        if r["instId"] == inst
        and r["direction"] == position["direction"].lower()
        and int(r["cTime"]) == opened
        and r.get("posId")
        and r["type"] in {"2", "3", "6"}
    ]
    if len(matches) != 1:
        return None
    r = matches[0]
    if not math.isclose(float(r["openMaxPos"]), qty) or not math.isclose(
        float(r["closeTotalPos"]), qty
    ):
        return None
    if not math.isclose(
        float(r["openAvgPx"]), position["avg_entry_price"], rel_tol=1e-7
    ):
        return None
    price, net, fee, funding, penalty = (
        float(r[k])
        for k in ["closeAvgPx", "realizedPnl", "fee", "fundingFee", "liqPenalty"]
    )
    if price <= 0 or not all(
        math.isfinite(v) for v in (price, net, fee, funding, penalty)
    ):
        return None
    if not math.isclose(
        float(r["pnl"]) + fee + funding + penalty + float(r.get("settledPnl") or 0),
        net,
        abs_tol=1e-6,
    ):
        return None
    if int(r["uTime"]) < opened:
        return None
    reason = {"2": "EXCHANGE_CLOSE", "3": "EXCHANGE_LIQUIDATION", "6": "EXCHANGE_ADL"}[
        r["type"]
    ]
    closed = datetime.fromtimestamp(int(r["uTime"]) / 1000, UTC).isoformat()
    return Closure(
        f"{'live' if manual_live else 'demo'}:{inst}:{r['posId']}:{opened}",
        position["position_id"],
        position["quantity"],
        price,
        closed,
        net,
        fee,
        funding,
        penalty,
        reason,
    )


def recover_closures(ledger, adapter, positions, exchange, *, manual_live=False):
    if manual_live:
        if adapter.creds.simulated or ledger.config.system.environment != "live":
            return []
    elif not adapter.creds.simulated:
        return []
    if ledger.list_pending_oms_orders():
        return []
    known = {r["inst_id"] for r in exchange}
    receipts = []
    for pos in positions:
        row = ledger.linked_entry(pos["position_id"])
        if (
            not row
            or row["simulated"] != int(adapter.creds.simulated)
            or row["inst_id"] in known
        ):
            continue
        if manual_live and row["source"] != "MANUAL_OKX":
            continue
        try:
            fills, history = adapter.get_exit_evidence(
                row["inst_id"], row["exchange_ord_id"]
            )
            match = match_closure(pos, row, fills, history, manual_live=manual_live)
            if match and ledger.apply_closure(match):
                receipts.append(match.evidence())
        except (
            ValueError,
            KeyError,
            TypeError,
            ArithmeticError,
            RuntimeError,
            OSError,
        ):
            # Missing/ambiguous exchange evidence flows to MISSING_IN_EXCHANGE.
            continue
    return receipts
