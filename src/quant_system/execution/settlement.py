"""Conservative reconciliation of fully closed, OMS-linked positions."""

import json
import math
import time
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime

from quant_system.execution.live_bills import ForcedBill, verify_close_bills


# OKX history.type describes the *last* reduction. liqPenalty is cumulative.
# A final ordinary close cannot erase an earlier forced reduction.
FORCED_EXIT_LOCKS = {
    "EXCHANGE_LIQUIDATION": "交易所发生强平，请核实仓位历史、成交和保护单",
    "EXCHANGE_LIQUIDATION_PENALTY": "仓位历史存在强平罚金，请核实此前的减仓及保护单",
    "EXCHANGE_ADL": "交易所发生自动减仓，请核实仓位历史、成交和保护单",
}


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
    gross: float = 0.0
    settled: float = 0.0
    entry_order_id: str = ""
    entry_client_id: str = ""
    entry_trade_ids: tuple[str, ...] = ()
    exit_order_ids: tuple[str, ...] = ()
    exit_trade_ids: tuple[str, ...] = ()
    exit_client_ids: tuple[str, ...] = ()
    bill_ids: tuple[str, ...] = ()

    def evidence(self):
        return asdict(self)


def live_entry_proof(order, fills):
    """Bind the exact original FOK fills. posId alone can survive a close and reopen."""
    if (
        not order
        or order["state"] != "FILLED"
        or order["source"] != "MANUAL_OKX"
        or order["simulated"]
        or not order["exchange_ord_id"]
        or not order["cl_ord_id"]
    ):
        return None
    pos_side = json.loads(order.get("plan_json") or "{}").get("pos_side")
    qty = float(order["filled_sz"])
    if not fills or qty <= 0 or pos_side not in {"net", order["direction"].lower()}:
        return None
    side = "buy" if order["direction"] == "LONG" else "sell"
    if any(
        not f.get("tradeId")
        or not f.get("fillTime")
        or not float(f["fillSz"]) > 0
        or f.get("instId") != order["inst_id"]
        or f.get("ordId") != order["exchange_ord_id"]
        or f.get("clOrdId") != order["cl_ord_id"]
        or f.get("feeCcy") != "USDT"
        or f.get("posSide") != pos_side
        or f.get("side") != side
        or f.get("instType") != "SWAP"
        or not float(f.get("fillPx") or 0) > 0
        for f in fills
    ):
        return None
    ids = sorted(str(f["tradeId"]) for f in fills)
    times = [int(f["fillTime"]) for f in fills]
    # An entry is FOK and must be sent within the 60s confirmation window.
    # Allow 5s of venue/local skew and one second of ledger timestamp precision.
    created = datetime.fromisoformat(order["created_at"]).timestamp() * 1000
    if (
        len(set(ids)) != len(fills)
        or min(times) < created - 5000
        or max(times) > min(created + 66000, time.time() * 1000 + 5000)
        or not math.isclose(sum(float(f["fillSz"]) for f in fills), qty, rel_tol=1e-10)
    ):
        return None
    vwap = sum(float(f["fillSz"]) * float(f["fillPx"]) for f in fills) / qty
    if not math.isclose(vwap, order["avg_fill_price"], rel_tol=1e-7) or not math.isclose(
        -sum(float(f["fee"]) for f in fills), order["fee_paid"], abs_tol=1e-7
    ):
        return None
    fields = (
        "instId",
        "instType",
        "posSide",
        "side",
        "ordId",
        "tradeId",
        "clOrdId",
        "fillTime",
        "fillPx",
        "fillSz",
        "fee",
        "feeCcy",
    )
    return {
        "pos_side": pos_side,
        "opened": min(times),
        "ids": ids,
        "fills": [{key: str(f[key]) for key in fields} for f in fills],
    }


def owned_live_position(ledger, adapter, entry, position):
    from quant_system.execution.live_account import get_state, save_state

    try:
        if (
            not entry
            or entry["simulated"]
            or entry["source"] != "MANUAL_OKX"
            or entry["state"] != "FILLED"
            or adapter.creds.simulated
            # A partially liquidated position may have been topped up outside the desk.
            # Even if its size and average now match, it is not the untouched original.
            or float(position.get("liquidation_penalty") or 0) != 0
            or not position.get("venue_position_id")
            or position["inst_id"] != entry["inst_id"]
            or position["direction"] != entry["direction"]
            or not math.isclose(position["avg_price"], entry["avg_fill_price"], rel_tol=1e-7)
            or float(position["quantity"]) != float(entry["filled_sz"])
        ):
            return False
        key = "live_position:" + entry["cl_ord_id"]
        binding = get_state(ledger, key)
        proof = live_entry_proof(
            entry,
            binding["fills"]
            if binding
            else adapter.get_entry_fills(entry["inst_id"], entry["exchange_ord_id"]),
        )
        if (
            not proof
            or proof["pos_side"] != position["pos_side"]
            or proof["opened"] != int(position["opened_at_ms"])
        ):
            return False
        if binding:
            return binding["venue_position_id"] == position["venue_position_id"]
        save_state(ledger, key, {**proof, "venue_position_id": position["venue_position_id"]})
        return True
    except Exception:
        return False


def match_closure(position, order, fills, history, *, manual_live=False, binding=None):
    """Require a unique exchange lifecycle and an independently matched opening fill.
    Never infer a close from an empty positions response. Complex/partial cases remain frozen.
    """
    if not order or (
        order["state"] != "FILLED" and not (manual_live and order["state"] == "PARTIALLY_FILLED_CANCELED")
    ):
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
    if manual_live:
        if fills == [] and binding:
            fills = binding["fills"]
        proof = live_entry_proof(order, fills)
        if not proof or (binding and proof["ids"] != binding["ids"]):
            return None
        pos_side, opened, entries = proof["pos_side"], proof["opened"], fills
    else:
        entries = [f for f in fills if f["instId"] == inst and f["ordId"] == order["exchange_ord_id"]]
        if not entries or len({f["tradeId"] for f in entries}) != len(entries):
            return None
        side = "buy" if position["direction"] == "LONG" else "sell"
        if any(f["side"] != side for f in entries) or not math.isclose(
            sum(float(f["fillSz"]) for f in entries), qty
        ):
            return None
        opened = min(int(f.get("fillTime") or f["ts"]) for f in entries)
    matches = [
        r
        for r in history
        if r["instId"] == inst
        and r["direction"] == position["direction"].lower()
        and int(r["cTime"]) == opened
        and r.get("posId")
        and (
            not binding
            or (binding["venue_position_id"] == str(r["posId"]) and binding["opened"] == opened)
        )
        and r["type"] in {"2", "3", "5"}
        and (
            not manual_live
            or (
                r.get("mgnMode") == "isolated"
                and r.get("instType") == "SWAP"
                and r.get("posSide") == pos_side
            )
        )
    ]
    if len(matches) != 1:
        return None
    r = matches[0]
    if not math.isclose(float(r["openMaxPos"]), qty) or not math.isclose(float(r["closeTotalPos"]), qty):
        return None
    if not math.isclose(float(r["openAvgPx"]), position["avg_entry_price"], rel_tol=1e-7):
        return None
    price, net, fee, funding, penalty = (
        float(r[k]) for k in ["closeAvgPx", "realizedPnl", "fee", "fundingFee", "liqPenalty"]
    )
    if price <= 0 or not all(math.isfinite(v) for v in (price, net, fee, funding, penalty)):
        return None
    if manual_live and (penalty > 0 or int(r["uTime"]) > time.time() * 1000 + 5000):
        return None
    gross, settled = float(r["pnl"]), float(r.get("settledPnl") or 0)
    if not math.isfinite(gross) or not math.isfinite(settled):
        return None
    if manual_live:
        # Only isolated, linear USDT swaps with a 1x contract multiplier are admitted.
        # The USDT difference between two rounded averages must be small.
        unit_qty = float(position["quantity"])
        entry = float(r["openAvgPx"])
        signed_qty = unit_qty if position["direction"] == "LONG" else -unit_qty
        tolerance = max(1e-6, max(entry, price) * unit_qty * 1e-7)
        if (
            settled != 0
            or (r["type"] == "2" and r.get("triggerPx") not in ("", None, "0", 0))
            or not math.isclose((price - entry) * signed_qty, gross, abs_tol=tolerance, rel_tol=0)
        ):
            return None
    if not math.isclose(
        gross + fee + funding + penalty + settled,
        net,
        abs_tol=1e-6,
    ):
        return None
    if opened <= 0 or int(r["uTime"]) < max(int(f.get("fillTime") or f["ts"]) for f in entries):
        return None
    reason = {"2": "EXCHANGE_CLOSE", "3": "EXCHANGE_LIQUIDATION", "5": "EXCHANGE_ADL"}[r["type"]]
    if manual_live and r["type"] == "2" and penalty < 0:
        reason = "EXCHANGE_LIQUIDATION_PENALTY"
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
        gross,
        settled,
        order["exchange_ord_id"],
        order.get("cl_ord_id") or "",
        tuple(str(f["tradeId"]) for f in entries),
    )


def recover_closures(ledger, adapter, positions, exchange, *, manual_live=False, issues=None):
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
        if not row or row["simulated"] != int(adapter.creds.simulated) or row["inst_id"] in known:
            continue
        if manual_live and row["source"] != "MANUAL_OKX":
            continue
        try:
            fills, history = adapter.get_exit_evidence(row["inst_id"], row["exchange_ord_id"])
            binding = None
            if manual_live:
                from quant_system.execution.live_account import get_state

                binding = get_state(ledger, "live_position:" + row["cl_ord_id"])
            match = match_closure(pos, row, fills, history, manual_live=manual_live, binding=binding)
            if manual_live and match and match.reason == "EXCHANGE_CLOSE":
                # An ordinary close needs independent bills. Never delay a forced-exit
                # lock while waiting for the bills endpoint to catch up.
                try:
                    opened = binding["opened"] if binding else min(int(f["fillTime"]) for f in fills)
                    closed = round(datetime.fromisoformat(match.closed_at).timestamp() * 1000)
                    bills = adapter.get_exit_bills(row["inst_id"], opened, closed)
                    match = replace(match, **verify_close_bills(row, match, bills, opened))
                except Exception as exc:
                    if issues is not None:
                        forced = isinstance(exc, ForcedBill)
                        issues.append({
                            "symbol": pos["symbol"],
                            "type": "UNEXPECTED_FORCED_BILL" if forced else "CLOSURE_BILLS_UNVERIFIED",
                            "detail": "账单含异常减仓，请立即核对 OKX" if forced else "退出账单不全或存在差异",
                        })
                    continue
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
