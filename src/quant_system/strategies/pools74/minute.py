"""7.31: closed-minute entry, risk reservations and protected-exit comparisons.

These independent virtual accounts have no write access to an exchange or the OMS.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from math import fsum, isfinite

from quant_system.backtest.shared_pool import RULES, Position

from . import budgets, channels, depth, permits
from .minute_order import Intent, Reserve, match, receipt, replay
from .minute_tape import Bar, require, same
from .swaps import MARKETS, B, addition_quantity

VERSION = "7.31"
REGIMES = ("IW", "IF", "JW", "JF")
CLOCKS = ("D2", "K2", "S0", "S1", "S2")
PLANS = {regime + clock: "wait" for regime in REGIMES for clock in CLOCKS}
DEFINITIONS = {k: (65000.0, depth.ALLOWED["U"]) for k in PLANS}
BTC = B, "BTC"


def reservation(orders, quotes, cost):
    risk = []
    fees = []
    gross = []
    for k, qty, _, signal in orders:
        if signal is not None and qty > 0:
            value = qty * quotes[k].opening
            gross.append(value)
            fees.append(value * RULES[k[0]].cost * cost)
            risk.append(qty * signal.atr * RULES[k[0]].width)
    return Reserve(sum(gross), sum(fees), sum(risk), len(gross))


def stop_quantity(held, previous, observed, step, minimum):
    # Quantity held already belongs to the book. A float round-off in subtracting
    # a prior sale must not strand the last decimal lot.
    require(
        all(
            type(v) in (int, float) and isfinite(v) and v > 0
            for v in (held, step, minimum)
        )
        and all(isfinite(v) and v >= 0 for v in (previous, observed)),
        "Invalid protective lot",
    )
    lots = round(held / step)
    same(lots * step, held, tol=1e-10)
    low = max(1, round(minimum / step))
    same(low * step, minimum, tol=1e-10)

    def size(known, available):
        n = min(available, round(addition_quantity(known * 0.01, step) / step))
        if 0 < lots - n < low:
            n = lots - low
        return n if n >= low else 0

    request = size(previous, lots)
    done = size(observed, request)
    return request * step, done * step


class MinutePool(budgets.BudgetPool):
    def __init__(self, role, cost=1):
        require(role in PLANS, "Unknown minute book")
        super().__init__(("W" if role[0] == "I" else "J") + role[-1], cost)
        self.role = role
        self.attempts = {"K": 1, "S": 5, "D": 0}[role[2]]
        self.tickets = []
        self.pending_stop = None
        self.minute_source = None

    def process(self, date, hour, prior, quotes, volume, *, btc_estimated=False):
        if hour == 1:
            prior = {
                k: s.select(self.role[1]) if k[0] == B else s for k, s in prior.items()
            }
        super().process(date, hour, prior, quotes, volume, btc_estimated=btc_estimated)

    def _clock(self, date, q):
        require(self.minute_source is not None, "Missing minute input")
        data = self.minute_source(date, self.hour, q)
        at = datetime.fromisoformat(date).replace(hour=self.hour, tzinfo=UTC)
        require(data.start_ms == int(at.timestamp()) * 1000, "Stale minute hour")
        return data

    def _register(self, s, q):
        p = self.positions.get(BTC)
        if (
            self.halt
            or BTC in self.blocked
            or self.pending_stop
            or not q.volume
            or s.atr <= 0
            or s.cap <= 0
        ):
            return None
        if p and (
            not self._qualifies(p, s, q.opening) or p.side * (q.opening - p.stop) <= 0
        ):
            return None
        side = p.side if p else s.direction(self.plan)
        if not side or (q.opening - s.close) * side > s.atr:
            return None
        args = {}
        if p:
            stop = side * max(p.stop * side, p.entry * side + p.stage * p.distance)
            limit = p.initial * (2 if self.probe else 1)
            args = {
                "held": p.qty,
                "held_stop": p.stop,
                "prior_net": p.cycle_net,
                "stage": p.stage + 1,
                "limit": min(limit, p.last_add) if p.stage else limit,
                "hurdle": p.entry + side * (p.stage + 1) * p.distance,
                "raised_stop": stop,
            }
        i = Intent(
            side,
            self.equity,
            self.gross - (p.gross if p else 0.0),
            sum(z.risk for z in self.positions.values() if z is not p),
            0.03 if p else (0.03 if s.direct else 0.015) * self.btc_k,
            RULES[B].cost * self.cost,
            s.cap,
            s.atr,
            s.close,
            q.opening,
            q.step,
            q.minimum,
            q.min_value,
            **args,
        )
        return i if i.quantity(q.opening) > 0 else None

    def _check_entry(self):
        gross = self.gross
        risk = sum(z.risk for z in self.positions.values())
        btc = self.positions[BTC].gross if BTC in self.positions else 0.0
        require(
            self.equity > 0
            and gross <= 0.98 * self.equity + 1e-6
            and risk <= 0.08 * self.equity + 1e-6
            and btc <= 0.9 * self.equity + 1e-6,
            "Confirmed order exceeds risk limit",
        )
        self.events[-1].update(risk=risk, btc=btc)

    def _settle(self, date, intent, held, prior, tape):
        rows = tape.bars[: 1 + self.attempts]
        result = match(intent, held, rows, tape.tick, self.attempts)
        self.tickets.append(
            {
                "date": date,
                "intent": asdict(intent),
                "reserve": asdict(held),
                "tick": tape.tick,
                "minutes": [asdict(r) for r in rows],
                "result": result,
            }
        )
        self.tickets[-1]["digest"] = receipt(self.tickets[-1])
        qty, px = result["qty"], result["price"]
        if qty:
            if intent.stage:
                self.mark(BTC, px)
                p = self.positions[BTC]
                require(
                    p.cycle_net > qty * px * intent.fee
                    and p.side * (result["stop"] - p.stop) >= -1e-9,
                    "Non-profitable receipt",
                )
                p.stage += 1
                p.stop = result["stop"]
                p.qty += qty
                p.last_add = qty
            else:
                self.probe = not prior.direct
                self.confirmed = False
                p = Position(
                    *BTC, intent.side, qty, qty, px, 3 * intent.atr, result["stop"], px
                )
                self.positions[BTC] = p
            self._fill(date, p, "add" if intent.stage else "open", qty)
            minute = max(x["at"] for x in result["parts"] if x["qty"]) + 1
            self.events[-1].update(phase="minute_end", minute=minute)
            self._check_entry()
        seen = len(result["parts"])
        if BTC in self.positions:
            # The single-attempt model leaves a missed add marked at the
            # previous close. A successful receipt marks at its minute close.
            end = 1 if self.role[2] == "K" and not qty else seen + 1
            usable = [r.close for r in rows[:end] if r.base > 0]
            if usable:
                self.mark(BTC, usable[-1])
        # A new protective order cannot be triggered by an earlier low/high.
        # For a pre-existing order, any overlap while submitting was rejected.
        return 1 + seen if qty else 0

    def _protect(self, date, q, tape, offset):
        p = self.positions[BTC]
        if self.pending_stop is None:
            first = next(
                (j for j in range(offset, 60) if tape.bars[j].hit(p.side, p.stop)), None
            )
            if first is None:
                return
            bar = tape.bars[first]
            reason = (
                "gap" if first == 0 and (bar.opening - p.stop) * p.side <= 0 else "stop"
            )
            self.pending_stop = {
                "reason": reason,
                "base": bar.base,
                "trigger_bar": asdict(bar),
                "last_bar": asdict(bar),
                "since": self.stamp * 60 + first,
                "stop": p.stop,
            }
            p.pending = True
            self.blocked.add(BTC)
            self.trim = 0.0
            offset = first + 1
        stop = self.pending_stop
        for j in range(offset, 60):
            bar = tape.bars[j]
            lag = stop["base"]
            requested, qty = stop_quantity(p.qty, lag, bar.base, q.step, q.minimum)
            stop["base"] = bar.base
            prior_bar = stop["last_bar"]
            stop["last_bar"] = asdict(bar)
            if qty <= 0:
                continue
            self.mark(BTC, bar.close)
            if qty >= p.qty - 1e-10:
                self.exit(date, BTC, stop["reason"])
                self.pending_stop = None
            else:
                p.qty -= qty
                self._fill(date, p, "trim", qty)
            self.events[-1].update(
                phase="protection",
                minute=j + 1,
                triggered=stop["since"],
                protective_price=stop["stop"],
                trigger_bar=stop["trigger_bar"],
                prior_bar=prior_bar,
                trade_bar=stop["last_bar"],
                prior_base=lag,
                base=bar.base,
                requested=requested,
                lot=q.step,
                minimum=q.minimum,
            )
            if not self.pending_stop:
                return

    def _orders(self, date, hour, prior, quotes, volume):
        if not self.attempts:
            super()._orders(date, hour, prior, quotes, volume)
            return
        queue = list(self.positions.items())
        if hour == 1:
            # Same daily market priority as Pool._allocate, including after restore.
            queue.sort(key=lambda item: MARKETS.index(item[0][0]))
        for key, p in queue:
            q = quotes[key]
            if key == BTC:
                if self.pending_stop:
                    continue
                if (
                    hour == 1
                    and self.probe
                    and prior[key].direct == p.side
                    and not p.pending
                ):
                    self.confirmed = True
            if not q.volume:
                continue
            if hour >= 1 and (self.halt or p.pending):
                self.exit(date, key, "halt" if self.halt else "signal")
            elif (q.opening - p.stop) * p.side <= 0:
                if key != BTC:
                    self.exit(date, key, "gap")
            elif hour >= 1 and key == BTC and self.trim:
                self._trim(date, p, q)
        requests = list(self._sales(quotes, volume))
        ticket = None
        if hour == 1 and not self.halt:
            if BTC in quotes:
                ticket = self._register(prior[BTC], quotes[BTC])
            requests.extend(self._bids(prior, quotes, volume))
        tape = None
        offset = 0
        if ticket:
            held = reservation(requests, quotes, self.cost)
            if ticket.stage:
                # Reserve as before, but never release a competing order before
                # a pending profitable addition. The exit queue is unaffected.
                requests = [item for item in requests if item[3] is None]
            tape = self._clock(date, quotes[BTC])
            offset = self._settle(date, ticket, held, prior[BTC], tape)
        p = self.positions.get(BTC)
        if p:
            q = quotes[BTC]
            touched = q.volume and (
                q.low <= p.stop if p.side == 1 else q.high >= p.stop
            )
            if self.pending_stop or touched:
                self._protect(date, q, tape or self._clock(date, q), offset)
        for item in requests:
            old = len(self.events)
            self._confirm(date, quotes, volume, *item)
            if item[3] is not None and len(self.events) > old:
                self._check_entry()

    def dump(self):
        return dict(
            super().dump(),
            clock=self.role[2],
            tickets=self.tickets.copy(),
            pending_stop=None
            if self.pending_stop is None
            else self.pending_stop.copy(),
        )

    @classmethod
    def restore(cls, record):
        a = super().restore(record)
        require(
            a.role[2] == record["clock"] and isinstance(record["tickets"], list),
            "Changed clock",
        )
        a.tickets = record["tickets"].copy()
        pending = record["pending_stop"]
        if pending is not None:
            require(
                a.attempts
                and BTC in a.positions
                and a.positions[BTC].pending
                and pending["reason"] in ("stop", "gap")
                and type(pending["since"]) is int
                and 0 < pending["since"] < (a.stamp + 1) * 60
                and isfinite(pending["base"])
                and pending["base"] >= 0
                and isfinite(pending["stop"]),
                "Missing stop remainder",
            )
            pos = a.positions[BTC]
            same(pending["base"], Bar(**pending["last_bar"]).base)
            require(
                Bar(**pending["trigger_bar"]).hit(pos.side, pending["stop"])
                and pos.side * (pos.stop - pending["stop"]) >= -1e-9,
                "Lost trigger",
            )
            a.pending_stop = pending.copy()
        return a


def reconcile(a, events):
    meta = channels.reconcile(a, events)
    bills = []
    conflicts = 0
    registered = 0.0
    received = 0.0
    days = set()
    add_days = set()
    for ticket in a.tickets:
        require(a.attempts and ticket["date"] not in days, "Duplicate minute ticket")
        days.add(ticket["date"])
        i = Intent(**ticket["intent"])
        expected = {0.015 * a.btc_k, 0.03 * a.btc_k} if not i.stage else {0.03}
        require(
            i.rate in expected and i.stage <= a.levels and i.fee == RULES[B].cost,
            "Changed risk or fee convention",
        )
        r = replay(ticket, a.attempts)
        if i.stage:
            add_days.add(ticket["date"])
            conflicts += ticket["reserve"]["count"]
        if r["qty"]:
            bills.append((ticket["date"], i, r))
        registered += r["registered"]
        received += r["qty"]
    entries = []
    protections = 0
    inventory = 0.0
    last_minute = 0
    trigger = None
    for event in events:
        if event["action"] in ("open", "add") and a.attempts:
            eq = event["equity"]
            require(
                0 <= event["gross"] <= 0.98 * eq + 1e-6
                and 0 <= event["risk"] <= 0.08 * eq + 1e-6
                and 0 <= event["btc"] <= 0.9 * eq + 1e-6,
                "Unfunded entry",
            )
            if event["market"] == B:
                entries.append(event)
            else:
                require(event["date"] not in add_days, "Concurrent entry")
        if event.get("phase") == "protection":
            at = (
                depth.hour_number(event["date"], event["hour"]) * 60
                + event["minute"]
                - 1
            )
            requested = event["requested"]
            hit, lag, current = (
                Bar(**event[key]) for key in ("trigger_bar", "prior_bar", "trade_bar")
            )
            same(lag.base, event["prior_base"])
            same(current.base, event["base"])
            same(current.close, event["price"])
            asked, filled = stop_quantity(
                inventory, lag.base, current.base, event["lot"], event["minimum"]
            )
            same(asked, requested)
            same(filled, event["quantity"])
            require(
                type(event["minute"]) is int
                and type(event["triggered"]) is int
                and (
                    event["triggered"] >= last_minute
                    if trigger is None
                    else trigger == event["triggered"]
                )
                and at > last_minute
                and hit.hit(event["side"], event["protective_price"]),
                "Unverifiable protection chronology",
            )
            trigger = event["triggered"] if event["action"] == "trim" else None
            last_minute = at
            require(
                a.attempts
                and event["market"] == B
                and event["action"] in ("stop", "gap", "trim")
                and 1 <= event["minute"] <= 60
                and event["triggered"] < at
                and 0 < event["quantity"] <= requested + 1e-9
                and requested <= 0.01 * event["prior_base"] + 1e-9
                and event["quantity"] <= 0.01 * event["base"] + 1e-9,
                "Impossible stop receipt",
            )
            protections += event["action"] != "trim"
        elif a.attempts and event["market"] == B:
            require(
                event["action"] not in ("stop", "gap"), "Missing protective receipt"
            )
        if event["market"] == B and a.attempts:
            if event["action"] in ("open", "add"):
                last_minute = (
                    depth.hour_number(event["date"], event["hour"]) * 60
                    + event["minute"]
                    - 1
                )
                inventory += event["quantity"]
            else:
                inventory -= event["quantity"]
                if abs(inventory) < 1e-10:
                    inventory = 0.0
    if trigger is not None:
        require(
            a.pending_stop is not None and trigger == a.pending_stop["since"],
            "Lost remainder",
        )
    require(len(entries) == len(bills), "Missing BTC child orders")
    for event, (day, i, r) in zip(entries, bills, strict=True):
        receipt = max(x["at"] for x in r["parts"] if x["qty"]) + 1
        require(
            day == event["date"]
            and event["hour"] == 1
            and receipt == event["minute"]
            and event["phase"] == "minute_end"
            and event["side"] == i.side
            and event["stage"] == i.stage,
            "Misdated BTC execution",
        )
        same(event["quantity"], r["qty"])
        same(event["price"], r["price"])
        same(event["stop"], r["stop"])
    return dict(
        **meta,
        registered=registered,
        received=received,
        orders=len(a.tickets),
        completed=len(bills),
        full=sum(r["status"] == "full" for _, _, r in bills),
        conflicts=conflicts,
        children=sum(len(r["result"]["parts"]) for r in a.tickets),
        protected=protections,
        pending_stop=a.pending_stop is not None,
        gross_pct=100 * a.gross / a.equity,
        risk_pct=100 * fsum(p.risk for p in a.positions.values()) / a.equity,
        open_net=fsum(p.cycle_net for p in a.positions.values()),
    )


def summary(record):
    checked = depth.checked_summary(
        record, VERSION, PLANS, MinutePool, reconcile, definitions=DEFINITIONS
    )
    start = datetime.fromisoformat(record["start"])
    end = datetime.fromisoformat(record["cursor"])
    for account in record["accounts"]:
        previous = start
        for ticket in account["tickets"]:
            at = datetime.fromisoformat(ticket["date"]).replace(hour=1, tzinfo=UTC)
            require(
                previous <= at < end and ticket["date"] == at.date().isoformat(),
                "Stale order",
            )
            previous = at
    return permits.check_signals(record, checked, PLANS)
