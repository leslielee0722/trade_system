"""7.36. Parallel shadow books: market access and fees before releasing new bids.

All books keep BTC profit pyramids. Reserves remain at their original amounts
until settlement, including when preflight or the existing add lock blocks a bid.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from math import isfinite
from types import SimpleNamespace

from quant_system.backtest.shared_pool import RULES

from . import depth, minute, permits
from .admission import admit
from .minute_order import receipt
from .minute_tape import require, same
from .swaps import B, C, U

VERSION = "7.36"
ARMS = {"BCU": (B, C, U), "BC": (B, C), "BU": (B, U), "B": (B,)}
PLANS = {f"{p}S2_{arm}": "wait" for p in minute.REGIMES for arm in ARMS}
DEFINITIONS = {k: (65_000.0, ARMS[k[5:]]) for k in PLANS}


class AllocationPool(minute.MinutePool):
    def __init__(self, role, cost=1):
        require(role in PLANS, "Unknown allocation comparison")
        super().__init__(role[:4], cost)
        self.role = role
        self.enabled = DEFINITIONS[role][1]
        self.batches = []
        self._admitted = set()

    def _orders(self, date, hour, prior, quotes, volume):
        self._day = date
        self._admitted.clear()
        super()._orders(date, hour, prior, quotes, volume)

    def _bids(self, prior, quotes, volume):
        bids = list(super()._bids(prior, quotes, volume))
        if not bids:
            return bids
        self._admitted, checks = admit(
            bids, quotes, self.positions, self.equity, self.cost, RULES
        )
        # Keep only the data which were knowable at reservation time.
        batch = {
            "date": self._day,
            "equity": self.equity,
            "holdings": [
                [m, s, p.gross, p.risk, quotes[m, s].opening]
                for (m, s), p in self.positions.items()
            ],
            "requests": [
                [k[0], k[1], q, quotes[k].opening, s.atr, s.direct, c["reasons"]]
                for (k, q, _, s), c in zip(bids, checks, strict=True)
            ],
        }
        batch["digest"] = receipt(batch)
        self.batches.append(batch)
        # The BTC parent must see all original reservations. Filtering now
        # would increase BTC size when a competitor fails admission.
        return bids

    def _confirm(self, date, quotes, volume, key, qty, budget, signal):
        if signal is not None and key not in self._admitted:
            return
        super()._confirm(date, quotes, volume, key, qty, budget, signal)

    def dump(self):
        return dict(super().dump(), batches=self.batches.copy())

    @classmethod
    def restore(cls, record):
        a = super().restore(record)
        require(type(record["batches"]) is list, "Missing allocation receipts")
        a.batches = record["batches"].copy()
        return a


def _rebuild(a, batch):
    require(
        batch["digest"] == receipt(batch) and batch["requests"], "Damaged bid receipt"
    )
    require(isfinite(batch["equity"]) and batch["equity"] > 0, "Bad starting equity")
    quotes = {}
    positions = {}
    for market, symbol, gross, risk, price in batch["holdings"]:
        k = market, symbol
        require(
            k not in positions
            and market in a.enabled
            and (market != B or k == minute.BTC)
            and all(isfinite(v) for v in (gross, risk, price))
            and gross > 0
            and risk >= 0
            and price > 0,
            "Invalid holding",
        )
        quotes[k] = SimpleNamespace(opening=price)
        positions[k] = SimpleNamespace(gross=gross, risk=risk)
    orders = []
    for market, symbol, qty, opening, atr, side, _reason in batch["requests"]:
        k = market, symbol
        require(
            market in a.enabled
            and market != B
            and k not in quotes
            and type(side) is int
            and (side == 1 or (market == C and side == -1))
            and isfinite(opening)
            and opening > 0,
            "Invalid proposed entry",
        )
        quotes[k] = SimpleNamespace(opening=opening)
        orders.append((k, qty, qty * opening, SimpleNamespace(atr=atr, direct=side)))
    _, checks = admit(orders, quotes, positions, batch["equity"], a.cost, RULES)
    for r, observed in zip(batch["requests"], checks, strict=True):
        require(observed["reasons"] == r[-1], "Admission changed")
    return orders, checks, asdict(minute.reservation(orders, quotes, a.cost))


def _reconcile(a, events):
    info = minute.reconcile(a, events)
    submitted = {}
    tickets = {t["date"]: t for t in a.tickets if t["reserve"]["count"]}
    seen = set()
    total = blocked = existing = fee = concurrent = 0
    latest = None
    for batch in a.batches:
        orders, checks, hold = _rebuild(a, batch)
        day = batch["date"]
        require(day not in seen, "Repeated daily assessment")
        seen.add(day)
        ticket = tickets.pop(day, None)
        if ticket:
            require(ticket["reserve"] == hold, "Incorrect BTC reservation")
            same(batch["equity"], ticket["intent"]["equity"])
        else:
            require(
                not any(t["date"] == day for t in a.tickets),
                "Missing concurrent reservation",
            )
        for (key, qty, budget, s), c in zip(orders, checks, strict=True):
            total += 1
            if ticket and ticket["intent"]["stage"]:
                concurrent += 1
            elif not c["allowed"]:
                blocked += 1
                reasons = c["reasons"].split("|")
                existing += int("btc_prior" in reasons)
                fee += int("btc_fee" in reasons)
                latest = day
            else:
                submitted[day, key] = (qty, budget, s.direct)
    require(
        not tickets and concurrent == info["conflicts"], "Missing proposal evidence"
    )
    opened = 0
    for event in events:
        if event["market"] == B or event["action"] != "open":
            continue
        key = event["market"], event["symbol"]
        request = submitted.pop((event["date"], key), None)
        require(
            request is not None and event["hour"] == 1 and request[2] == event["side"],
            "Unapproved entry",
        )
        same(event["requested"], request[0])
        same(event["budget"], request[1])
        opened += 1
    btc = a.positions.get(minute.BTC)
    return dict(
        **info,
        proposals=total,
        blocked_new=blocked,
        blocked_existing=existing,
        blocked_fees=fee,
        last_block=latest,
        opened=opened,
        btc_pct=100 * btc.gross / a.equity if btc else 0.0,
    )


def summary(record):
    checked = depth.checked_summary(
        record, VERSION, PLANS, AllocationPool, _reconcile, definitions=DEFINITIONS
    )
    start = datetime.fromisoformat(record["start"])
    end = datetime.fromisoformat(record["cursor"])
    require(start.utcoffset() == end.utcoffset() == UTC.utcoffset(None), "Expected UTC")
    for account in record["accounts"]:
        for receipts in (account["tickets"], account["batches"]):
            previous = None
            for evt in receipts:
                at = datetime.fromisoformat(evt["date"]).replace(hour=1, tzinfo=UTC)
                require(
                    start <= at < end
                    and evt["date"] == at.date().isoformat()
                    and (previous is None or previous < at),
                    "Invalid allocation clock",
                )
                previous = at
    return permits.check_signals(record, checked, PLANS)
