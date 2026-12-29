"""Post-fill capacity observations. These values never enter order decisions."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, time
from math import fsum, isfinite

from .paired import ROLES
from .swaps import LABELS, NAMES


def turnover(row):
    """Quote-currency trades, not contracts, base units or mark-price volume."""
    try:
        if len(row) < 9 or str(row[-1]) != "1":
            return None
        high, low = float(row[2]), float(row[3])
        contracts, units, amount = (float(x) for x in row[5:8])
        if (
            any(isinstance(x, bool) for x in row[5:8])
            or not all(
                isfinite(x) and x > 0 for x in (high, low, contracts, units, amount)
            )
            or high < low
        ):
            return None
        # Allow publication rounding at the last decimal. Inconsistent units
        # yield an unknown reading, never an imputed volume or a trade veto.
        average = amount / units
        if not low * (1 - 1e-5) <= average <= high * (1 + 1e-5):
            return None
        return amount
    except (ValueError, TypeError, IndexError, OverflowError):
        return None


def _amount(value):
    return type(value) in (int, float) and isfinite(value) and value > 0


def _book(role, fills, cursor):
    groups = defaultdict(list)
    for fill in fills:
        hour = fill["hour"]
        if type(hour) is not int or not 0 <= hour <= 23:
            raise ValueError("Bad simulation hour")
        at = datetime.combine(date.fromisoformat(fill["date"]), time(hour), UTC)
        if at >= cursor:
            raise ValueError("Incomplete simulation hour")
        price, qty = fill["price"], fill["quantity"]
        if not _amount(price) or not _amount(qty) or not isfinite(price * qty):
            raise ValueError("Invalid simulation fill")
        key = at, NAMES[fill["market"]], fill["symbol"]
        groups[key].append((price * qty, fill.get("hour_turnover_usdt")))
    missing = warning = exceeded = 0
    worst = None
    for (at, market, symbol), parts in sorted(groups.items()):
        amount = parts[0][1]
        if not _amount(amount) or any(not _amount(v) or v != amount for _, v in parts):
            missing += 1
            continue
        gross = fsum(v for v, _ in parts)
        pct = 100.0 * gross / amount
        if not isfinite(pct):
            missing += 1
            continue
        warning += int(pct > 1.0 + 1e-10)
        exceeded += int(pct > 100.0 + 1e-10)
        if worst is None or pct > worst["share_pct"]:
            worst = {
                "market": market,
                "symbol": symbol,
                "at": at.isoformat(),
                "notional": gross,
                "turnover": amount,
                "share_pct": pct,
            }
    return {
        "id": role,
        "fills": len(fills),
        "hours": len(groups),
        "missing": missing,
        "above_one_pct": warning,
        "exceeds_hour": exceeded,
        "worst": worst,
    }


def summary(main):
    """One denominator per symbol-hour inside each independent paper book."""
    cursor = datetime.fromisoformat(main["cursor"])
    if cursor.tzinfo is None or cursor.minute or cursor.second or cursor.microsecond:
        raise ValueError("Invalid boundary")

    def collect(record, roles):
        grouped = {role: [] for role in roles}
        for fill in record["fills"]:
            grouped[fill["plan"]].append(fill)
        return [_book(k, v, cursor) for k, v in grouped.items()]

    books = collect(main, LABELS)
    study = main.get("us_study")
    if study and not main.get("study_error"):
        if datetime.fromisoformat(study["cursor"]) != cursor:
            raise ValueError("Misaligned observations")
        books.extend(collect(study, ROLES))
    return {"version": "7.6", "as_of": cursor.isoformat(), "books": books}
