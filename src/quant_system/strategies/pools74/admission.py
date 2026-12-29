"""Pure pre-trade check for the frozen pool's ranked non-BTC requests."""

from math import isfinite


def admit(orders, quotes, positions, equity, cost, rules, btc=("BTC01", "BTC")):
    """Return the allowed entry keys and per-bid audit. Keep orders for BTC reservations.

    Use after _bids but before reservation/matching. Only the opening field of
    a quote is used. No volume, hour turnover or closing data is an input.
    Never use the resulting set to filter exits or change the size of a bid.
    """

    def priced(k):
        q = quotes.get(k)
        value = getattr(q, "opening", None)
        return value is not None and isfinite(value) and value > 0

    gross = sum(p.gross for p in positions.values())
    risk = sum(p.risk for p in positions.values())
    coin = positions[btc].gross if btc in positions else 0.0
    if not all(
        isfinite(v) and v >= 0 for v in (gross, risk, coin, cost)
    ) or not isfinite(equity):
        raise ValueError("Invalid account exposure")
    stale = "|".join(sorted("/".join(k) for k in positions if not priced(k)))
    allowed, seen, audit = set(), set(), []
    fees = added = heat = 0.0
    for key, qty, _, signal in orders:
        if signal is None:
            continue
        if key == btc or key in seen or key in positions:
            raise ValueError("Expected distinct non-BTC bids")
        seen.add(key)
        rule = rules[key[0]]
        if (
            not all(isfinite(x) and x > 0 for x in (qty, signal.atr, rule.width))
            or not isfinite(rule.cost)
            or rule.cost < 0
        ):
            raise ValueError("Invalid bid")
        reasons = ["missing_held"] if stale else []
        valid = priced(key)
        if not valid:
            reasons.append("missing_bid")
        opening = quotes[key].opening if valid else None
        # Missing bids fail closed. Report prior headroom without assigning a
        # hypothetical fill or fee; they cannot consume admitted batch exposure.
        value = opening * qty if valid else 0.0
        fee = value * rule.cost * cost
        increase = qty * signal.atr * rule.width
        net = equity - (fees + fee)
        b = 0.90 * net - coin
        g = 0.98 * net - (gross + added + value)
        r = 0.08 * net - (risk + heat + increase)
        if not all(isfinite(x) for x in (net, b, g, r)):
            raise ValueError("Invalid projection")
        if net <= 0:
            reasons.append("equity")
        if b < 0:
            reasons.append("btc_prior" if 0.90 * equity < coin else "btc_fee")
        if valid and g < 0:
            reasons.append("gross")
        if valid and r < 0:
            reasons.append("risk")
        audit.append(
            {
                "market": key[0],
                "symbol": key[1],
                "rank": len(audit) + 1,
                "allowed": not reasons,
                "reasons": "|".join(reasons),
                "missing": stale,
                "equity": equity,
                "btc": coin,
                "gross": gross,
                "risk": risk,
                "prior_fees": fees,
                "prior_gross": added,
                "prior_risk": heat,
                "requested": qty,
                "opening": opening,
                "value": value if valid else None,
                "fee": fee if valid else None,
                "increase": increase,
                "net": net if valid else None,
                "btc_room": b if valid else None,
                "gross_room": g if valid else None,
                "risk_room": r if valid else None,
            }
        )
        if not reasons:
            fees += fee
            added += value
            heat += increase
            allowed.add(key)
    return allowed, audit
