"""Verify exchange-side protection in contracts, never in underlying units."""

from decimal import Decimal, InvalidOperation


def positive(value) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return Decimal(0)
    return number if number.is_finite() and number > 0 else Decimal(0)


def protected_contracts(
    position: dict, orders: list[dict], planned_stop: float
) -> Decimal:
    """Only count distinct, active closing orders at least as tight as the ledger stop."""
    long = position["direction"] == "LONG"
    side = "sell" if long else "buy"
    pos_side = position.get("pos_side", "net")
    target = positive(planned_stop)
    mark = positive(position.get("mark_price"))
    required = positive(position["contracts"])
    seen = set()
    covered = Decimal(0)
    for order in orders:
        oid = order.get("algoId")
        if not oid or oid in seen or order.get("instId") != position["inst_id"]:
            continue
        if order.get("side") != side or order.get("posSide", "net") != pos_side:
            continue
        if position.get("mgn_mode") and order.get("tdMode") != position["mgn_mode"]:
            continue
        if pos_side == "net" and str(order.get("reduceOnly", "")).lower() != "true":
            continue
        if order.get("state") != "live" or order.get("ordType") not in {
            "conditional",
            "oco",
        }:
            continue
        stop = positive(order.get("slTriggerPx"))
        if not stop or not target or not mark:
            continue
        if not (target <= stop < mark if long else mark < stop <= target):
            continue
        seen.add(oid)
        if positive(order.get("closeFraction")) == 1:
            return required
        covered += positive(order.get("sz"))
    return min(covered, required)
