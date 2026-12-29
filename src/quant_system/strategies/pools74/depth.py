"""Independent, capacity-constrained shadow books. No trading gateway access.

BTC retains the original timing. Commodity and US orders are reserved at the open,
then confirmed at the end of a completed hour and never filled retroactively.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date as Day
from math import floor, fsum, isclose, isfinite

from quant_system.backtest.shared_pool import RULES, Position

from .swaps import B, C, Pool, U

RATE = 0.01
FEE_ROLES = ("NU", "NO", "DU", "DO")
TIME_ROLES = ("AU", "AO", "TU", "TO")
ROLES = (
    "WU",
    "WO",
    "FU",
    "FO",
    "WB",
    "FB",
    "W1U",
    "W1O",
    "W0U",
    "W0O",
    *FEE_ROLES,
    *TIME_ROLES,
)
PLANS = {role: "wait" if role[0] in ("W", "N", "A") else "once" for role in ROLES}
CHARGE_LINE = 0.0022
ALLOWED = {"B": (B,), "O": (B, C), "U": (B, C, U)}
EXIT = {"halt", "signal", "gap", "stop"}


def rounded(amount, step):
    return floor(amount / step + 1e-10) * step


def hour_number(date, hour):
    return Day.fromisoformat(str(date)[:10]).toordinal() * 24 + hour


def confirmed(qty, budget, q, current, average, entering):
    if qty <= 0 or current <= 0 or average <= 0:
        return 0.0
    val = rounded(min(qty, budget / average, current * RATE / average), q.step)
    if (
        val <= 0
        or val < q.minimum - 1e-10
        or entering
        and val * average < q.min_value - 1e-10
    ):
        return 0.0
    return min(val, qty)


class DepthPool(Pool):
    """Same initial 65,000 USDT for every alternative use of the capital."""

    def __init__(self, role, cost=1):
        if role not in ROLES:
            raise ValueError("Invalid capacity book")
        super().__init__(PLANS[role], cost)
        self.role = role
        self.enabled = ALLOWED[role[-1]]
        self.levels = (
            int(role[1]) if len(role) == 3 else (2 if self.plan == "wait" else 1)
        )
        self.waiting = {}
        self.unpriced = set()
        self.longest_hours = 0
        self.partial_fills = 0
        self.max_drawdown = 0.0
        self.stamp = 0
        self.fee_signals = 0
        self.time_signals = 0
        self.entered_day = 0
        self.entered = 0.0
        self.paid = 0.0
        self.estimated = False

    def _fill(self, date, p, action, qty):
        super()._fill(date, p, action, qty)
        if p.market != B:
            return
        if self.role in TIME_ROLES:
            if action == "open":
                self.entered_day = hour_number(date, 0) // 24
            elif action not in ("add", "trim"):
                self.entered_day = 0
        if self.role not in FEE_ROLES:
            return
        if action == "open":
            self.entered = self.paid = 0.0
            self.estimated = False
        if action in ("open", "add"):
            self.entered += qty * p.mark
        elif action != "trim":
            self.entered = self.paid = 0.0
            self.estimated = False

    def _qualifies(self, p, s, price):
        return p.stage < self.levels and super()._qualifies(p, s, price)

    def _queue(self, key, reason, stamp, *, quoted=True):
        if key[0] not in (C, U) or reason not in EXIT:
            raise ValueError("Invalid exit")
        # Track time from first eligibility. Preserve market priority by
        # inserting into the executable queue only on the first price.
        if not quoted and key not in self.waiting:
            self.unpriced.add(key)
        elif quoted and key in self.unpriced:
            self.unpriced.remove(key)
            self.waiting[key] = self.waiting.pop(key)
        self.waiting.setdefault(key, (stamp, reason))
        self.positions[key].pending = True
        self.blocked.add(key)

    def exit(self, date, key, reason):
        if key[0] == B:
            super().exit(date, key, reason)
        else:
            self._queue(key, reason, self.stamp)

    def _entry_risk(self, market, equity):
        """Cash at risk on a non-BTC reservation before the pool-wide cap."""
        return 0.02 * equity / RULES[market].seats

    def _bids(self, prior, quotes, volume):
        """Use only prior signals, prior turnover and opening quotes for reservations."""
        seats = {
            k: RULES[k].seats - sum(p.market == k for p in self.positions.values())
            for k in self.enabled
        }
        equity = self.equity
        gross = self.gross
        risk = sum(p.risk for p in self.positions.values())
        ranked = sorted(
            (-s.strength * s.direct, k)
            for k, s in prior.items()
            if s.direct and k[0] != B and k[0] in self.enabled
        )
        for _, key in ranked:
            m = key[0]
            if key in self.positions or key in self.blocked or seats[m] <= 0:
                continue
            s = prior[key]
            q = quotes[key]
            if s.direct not in (-1, 1) or (m == U and s.direct != 1):
                raise ValueError("Invalid side")
            rule = RULES[m]
            price = q.opening
            distance = rule.width * s.atr
            if (
                price <= distance
                or distance <= 0
                or s.direct * (price - s.close) > s.atr
            ):
                continue
            fee = rule.cost * self.cost
            budget = min(self._entry_risk(m, equity), 0.08 * equity - risk)
            available = min(
                volume[key][0] * RATE,
                s.cap,
                min(0.98 * equity - gross, rule.name_cap * equity) / (1 + fee),
                budget * price / (distance + 2 * fee * price),
            )
            qty = rounded(max(0.0, available) / price, q.step)
            if qty < q.minimum or qty * price < q.min_value:
                continue
            value = price * qty
            seats[m] -= 1
            gross += value
            equity -= value * fee
            risk += distance * qty
            yield key, qty, value, s

    def _sales(self, quotes, volume):
        for key in self.waiting:
            if key in self.unpriced:
                continue
            q = quotes[key]
            budget = volume[key][0] * RATE
            qty = rounded(min(self.positions[key].qty, budget / q.opening), q.step)
            yield key, qty, budget, None

    def _confirm(self, date, quotes, volume, key, qty, budget, signal):
        q = quotes[key]
        previous, current, vwap = volume[key]
        size = confirmed(qty, budget, q, current, vwap, signal is not None)
        if signal is None:
            since, reason = self.waiting[key]
            # Keep a tradable residual. A 9-unit partial exit from 10 with a
            # minimum of 2 would otherwise leave a position that can never close.
            remain = self.positions[key].qty - size
            if 1e-10 < remain < q.minimum - 1e-10:
                size = rounded(max(0.0, self.positions[key].qty - q.minimum), q.step)
                if size < q.minimum - 1e-10:
                    size = 0.0
            self.longest_hours = max(self.longest_hours, self.stamp + 1 - since)
        else:
            reason = "open"
        if size <= 0:
            return
        if signal is not None:
            distance = RULES[key[0]].width * signal.atr
            side = signal.direct
            if key in self.positions or distance >= vwap:
                raise ValueError("Invalid reserved entry")
            p = Position(
                *key, side, size, size, vwap, distance, vwap - side * distance, vwap
            )
            self.positions[key] = p
            self._fill(date, p, "open", size)
        else:
            p = self.positions[key]
            self.mark(key, vwap)
            if size >= p.qty - 1e-10:
                del self.waiting[key]
                super().exit(date, key, reason)
            else:
                p.qty -= size
                self._fill(date, p, "trim", size)
                self.partial_fills += 1
                self.blocked.add(key)
        self.events[-1].update(
            phase="hour_end",
            reason=reason,
            requested=qty,
            budget=budget,
            prior_turnover=previous,
            hour_turnover_usdt=current,
        )

    def process(self, date, hour, prior, quotes, volume, *, btc_estimated=False):
        if type(hour) is not int or not 0 <= hour < 24:
            raise ValueError("Invalid hour")
        self.hour = hour
        self.stamp = hour_number(date, hour)
        if hour == 0:
            self.blocked.clear()
        # Never use BTC volume here. The independent legacy comparison observes it.
        required = {k for k in self.positions if k[0] != B}
        if hour == 1 and not self.halt:
            required.update(
                k
                for k, s in prior.items()
                if k[0] != B and k[0] in self.enabled and s.direct
            )
        for k in required:
            _, current, average = volume[k]
            q = quotes[k]
            if (
                not all(isfinite(v) and v >= 0 for v in volume[k])
                or (
                    current > 0
                    and (
                        not q.volume
                        or not q.low * (1 - 1e-5) <= average <= q.high * (1 + 1e-5)
                    )
                )
                or (current == 0 and average != 0)
            ):
                raise ValueError("Invalid turnover or unit price")
        for key, p in self.positions.items():
            q = quotes[key]
            rate = q.funding * p.side
            self.fund(key, rate * self.cost if rate > 0 else rate)
            if key[0] == B and self.role in FEE_ROLES:
                # Treatment uses actual net settled fees, never stressed amounts.
                self.paid += p.qty * rate
                self.estimated = self.estimated or bool(btc_estimated)
            # Active orders still enter the original market-priority queue.
            # A zero-volume hour must count as waiting even without a fill.
            if not q.volume and hour >= 1 and key[0] != B and (self.halt or p.pending):
                self._queue(
                    key, "halt" if self.halt else "signal", self.stamp, quoted=False
                )
            if key in self.unpriced:
                self.longest_hours = max(
                    self.longest_hours, self.stamp + 1 - self.waiting[key][0]
                )
            if q.volume:
                self.mark(key, q.opening)
        self._orders(date, hour, prior, quotes, volume)
        for key, p in self.positions.items():
            q = quotes[key]
            if (
                p.market != B
                and key not in self.waiting
                and q.volume
                and (q.low if p.side == 1 else q.high) * p.side <= p.stop * p.side
            ):
                self._queue(key, "stop", self.stamp + 1)
            self.mark(key, q.close)
        self.check()

    def _orders(self, date, hour, prior, quotes, volume):
        if hour == 1:
            # Complete BTC orders first. Other held positions remain encumbered
            # even if they are scheduled to exit in this same hour.
            main = {
                k: (s if k[0] == B else replace(s, direct=0, early=0))
                for k, s in prior.items()
                if k[0] == B or k in self.positions
            }
            self._allocate(date, main, quotes)
        else:
            for key, p in list(self.positions.items()):
                q = quotes[key]
                if not q.volume:
                    continue
                if hour >= 1 and (self.halt or p.pending):
                    self.exit(date, key, "halt" if self.halt else "signal")
                elif (q.opening - p.stop) * p.side <= 0:
                    self.exit(date, key, "gap")
                elif hour > 1 and p.market == B and self.trim:
                    self._trim(date, p, q)
        requests = list(self._sales(quotes, volume))
        if hour == 1 and not self.halt:
            requests.extend(self._bids(prior, quotes, volume))
        # An intrahour BTC stop cannot free opening capital retrospectively.
        for key, p in list(self.positions.items()):
            q = quotes[key]
            if (
                p.market == B
                and q.volume
                and (q.low if p.side == 1 else q.high) * p.side <= p.stop * p.side
            ):
                self.mark(key, p.stop)
                self.exit(date, key, "stop")
        for req in requests:
            self._confirm(date, quotes, volume, *req)

    def close(self, signals):
        super().close(signals)
        # Apply after normal exits/stops. There is no same-close fill. A gap or
        # stop can still protect the position before the next opening pass.
        for p in self.positions.values():
            if self.halt or p.market != B or p.pending or p.cycle_net > 0:
                continue
            if (
                self.role in FEE_ROLES
                and not self.estimated
                and self.entered > 0
                and self.paid > self.entered * CHARGE_LINE + 1e-9
            ):
                p.pending = True
                self.fee_signals += 1
            # Prespecified time-only control. Adding never resets the clock.
            elif (
                self.role in TIME_ROLES
                and self.entered_day > 0
                and self.stamp // 24 - self.entered_day >= 8
            ):
                p.pending = True
                self.time_signals += 1
        self.max_drawdown = max(self.max_drawdown, 100 * (1 - self.equity / self.peak))

    def dump(self):
        return dict(
            super().dump(),
            role=self.role,
            longest_hours=self.longest_hours,
            partial_fills=self.partial_fills,
            max_drawdown=self.max_drawdown,
            fee_signals=self.fee_signals,
            time_signals=self.time_signals,
            entered_day=self.entered_day,
            stamp=self.stamp,
            entered=self.entered,
            paid=self.paid,
            estimated=self.estimated,
            queue=[[*k, *v] for k, v in self.waiting.items()],
            unpriced=sorted(self.unpriced),
        )

    @classmethod
    def restore(cls, record):
        ob = super().restore(dict(record, plan=record["role"]))
        if record["plan"] != ob.plan:
            raise ValueError("Changed BTC policy")
        for m, s, t, why in record["queue"]:
            k = m, s
            if (
                m not in (C, U)
                or k in ob.waiting
                or k not in ob.positions
                or not ob.positions[k].pending
                or type(t) is not int
                or t <= 0
                or why not in EXIT
            ):
                raise ValueError("Invalid exit queue")
            ob.waiting[k] = (t, why)
        ob.unpriced = {tuple(k) for k in record["unpriced"]}
        if not ob.unpriced.issubset(ob.waiting):
            raise ValueError("Invalid unpriced exits")
        for k in [
            "longest_hours",
            "partial_fills",
            "fee_signals",
            "time_signals",
            "entered_day",
            "stamp",
        ]:
            if type(record[k]) is not int or record[k] < 0:
                raise ValueError("Invalid queue statistics")
            setattr(ob, k, record[k])
        if ob.role in TIME_ROLES and any(k[0] == B for k in ob.positions):
            if not 0 < ob.entered_day <= ob.stamp // 24:
                raise ValueError("Invalid BTC opening day")
        elif ob.entered_day or (ob.role not in TIME_ROLES and ob.time_signals):
            raise ValueError("Unexpected time exit data")
        ob.entered = record["entered"]
        ob.paid = record["paid"]
        ob.estimated = record["estimated"]
        active = ob.role in FEE_ROLES and any(k[0] == B for k in ob.positions)
        if (
            not isfinite(ob.entered)
            or not isfinite(ob.paid)
            or type(ob.estimated) is not bool
            or (active and ob.entered <= 0)
            or (not active and (ob.entered != 0 or ob.paid != 0 or ob.estimated))
            or (ob.role not in FEE_ROLES and ob.fee_signals)
        ):
            raise ValueError("Invalid BTC charge evidence")
        ob.max_drawdown = record["max_drawdown"]
        if (
            not 0 <= ob.max_drawdown < 100
            or any(
                p.market not in ob.enabled
                or p.stage > (ob.levels if p.market == B else 0)
                for p in ob.positions.values()
            )
            or any(ob.pnl[k] != 0 for k in ob.pnl if k not in ob.enabled)
        ):
            raise ValueError("Invalid capacity exposure")
        return ob


def _verify_account(a, transactions, nav):
    """Rebuild signed inventory, cash flows and daily peak from immutable records."""
    positions = {}
    cash = []
    entered = 0.0
    first = 0
    cycles = 0
    last = None
    for f in transactions:
        key = f["market"], f["symbol"]
        side, qty, action = f["side"], f["quantity"], f["action"]
        at = f["date"], f["hour"]
        if (
            last is not None
            and at < last
            or side not in (-1, 1)
            or (key[0] == U and side < 0)
        ):
            raise ValueError("Inconsistent execution order")
        last = at
        if not isclose(
            f["fee"], qty * f["price"] * RULES[key[0]].cost, abs_tol=1e-7, rel_tol=1e-12
        ):
            raise ValueError("Changed simulated fee")
        size = positions.get(key, 0.0)
        if action == "open":
            if size != 0 or f["stage"] != 0:
                raise ValueError("Repeated opening")
            if key[0] == B:
                first = hour_number(f["date"], 0) // 24
                entered = 0.0
                cycles += 1
        elif size * side <= 0:
            raise ValueError("Unknown exposure")
        delta = side * qty
        if action in ("open", "add"):
            if key[0] == B:
                entered += qty * f["price"]
            positions[key] = size + delta
        else:
            if action == "trim" and qty < abs(size):
                positions[key] = size - delta
            elif action in EXIT and isclose(delta, size, abs_tol=1e-8, rel_tol=1e-12):
                positions.pop(key)
                if key[0] == B:
                    first = 0
                    entered = 0.0
            else:
                raise ValueError("Invalid closing quantity")
            delta = -delta
        cash.append(-delta * f["price"] - f["fee"])
    if set(positions) != set(a.positions) or a.fee_signals + a.time_signals > cycles:
        raise ValueError("Inconsistent inventory")
    if a.role in FEE_ROLES and not isclose(
        entered, a.entered, abs_tol=1e-6, rel_tol=1e-12
    ):
        raise ValueError("Changed funding basis")
    if a.role in TIME_ROLES and a.entered_day != first:
        raise ValueError("Changed holding period")
    for key, p in a.positions.items():
        if not isclose(
            positions[key], p.qty * p.side, abs_tol=1e-8, rel_tol=1e-12
        ) or not isfinite(p.cycle_net):
            raise ValueError("Changed balance")
        cash.append(p.qty * p.side * p.mark)
    net = fsum(cash) - a.carry
    if not isclose(net, a.equity - a.start, abs_tol=1e-6, rel_tol=1e-11):
        raise ValueError("Unreconciled total net amount")
    peak = a.start
    drawdown = 0.0
    for day in nav:
        mark = day[a.role]
        if not isfinite(mark) or mark <= 0:
            raise ValueError("Invalid end-of-day value")
        peak = max(peak, mark)
        drawdown = max(drawdown, 100 * (1 - mark / peak))
    if not isclose(peak, a.peak, abs_tol=1e-6, rel_tol=1e-12) or not isclose(
        drawdown, a.max_drawdown, abs_tol=1e-8
    ):
        raise ValueError("Unreconciled maximum drawdown")


def summary(record):
    return checked_summary(record, "7.7", ROLES, DepthPool)


def checked_summary(record, version, roles, factory, extra=None, *, definitions=None):
    """Only publish account aggregates after checking the underlying state."""
    from collections import defaultdict
    from datetime import datetime, timedelta

    cursor = datetime.fromisoformat(record["cursor"])
    start = datetime.fromisoformat(record["start"])
    if (
        cursor.tzinfo is None
        or start.tzinfo is None
        or cursor.minute
        or cursor.second
        or cursor.microsecond
        or start >= cursor + timedelta(hours=1)
        or record["version"] != version
    ):
        raise ValueError("Inconsistent depth study clock")
    n_days = (cursor.date() - start.date()).days
    if len(record["nav"]) != n_days or any(
        day["date"] != (start.date() + timedelta(days=i)).isoformat()
        for i, day in enumerate(record["nav"])
    ):
        raise ValueError("Missing daily checkpoint")
    stored = record["accounts"]
    if [a["role"] for a in stored] != list(roles):
        raise ValueError("Mismatched depth roster")
    groups = defaultdict(list)
    for event in record["fills"]:
        r = event["plan"]
        if r not in roles or event["market"] not in (
            ALLOWED[r[-1]] if definitions is None else definitions[r][1]
        ):
            raise ValueError("Unknown trade")
        groups[r].append(event)
    result = []
    for account in stored:
        a = factory.restore(account)
        if (
            a.cost != 1
            or a.start != (65000.0 if definitions is None else definitions[a.role][0])
            or a.stamp >= hour_number(cursor.date(), cursor.hour)
            or any(
                stamp > hour_number(cursor.date(), cursor.hour)
                for stamp, _ in a.waiting.values()
            )
        ):
            raise ValueError("Changed study definition or future exit")
        transactions = groups[a.role]
        partial = sum(e["action"] == "trim" and e["market"] != B for e in transactions)
        adds = sum(e["action"] == "add" for e in transactions)
        if (
            partial != a.partial_fills
            or (a.levels == 0 and adds)
            or not isclose(
                sum(e["fee"] for e in transactions), a.fees, rel_tol=1e-12, abs_tol=1e-6
            )
        ):
            raise ValueError("Capacity fill count or fee mismatch")
        seen = set()
        for f in transactions:
            key = f["market"], f["symbol"]
            if (
                type(f["hour"]) is not int
                or not 0 <= f["hour"] <= 23
                or not all(
                    isfinite(f[field]) and f[field] > 0
                    for field in ("quantity", "price", "fee")
                )
            ):
                raise ValueError("Invalid fill")
            stamp = datetime.fromisoformat(f["date"]).replace(
                hour=f["hour"], tzinfo=cursor.tzinfo
            )
            if not start <= stamp < cursor:
                raise ValueError("Pre-activation or unfinished fill")
            if f["market"] != B:
                if (
                    f["action"] == "add"
                    or f["phase"] != "hour_end"
                    or not all(
                        isfinite(f[v]) and f[v] > 0
                        for v in (
                            "requested",
                            "budget",
                            "prior_turnover",
                            "hour_turnover_usdt",
                        )
                    )
                    or (key, stamp) in seen
                    or f["quantity"] > f["requested"] + 1e-9
                    or f["quantity"] * f["price"]
                    > min(
                        f["budget"],
                        f["prior_turnover"] * RATE,
                        f["hour_turnover_usdt"] * RATE,
                    )
                    + 1e-6
                ):
                    raise ValueError("Insufficient hourly capacity")
                seen.add((key, stamp))
        _verify_account(a, transactions, record["nav"])
        open_net = sum(p.cycle_net for p in a.positions.values())
        result.append(
            {
                "id": a.role,
                **(extra(a, transactions) if extra else {}),
                **({"fee_signals": a.fee_signals} if a.role in FEE_ROLES else {}),
                **({"time_signals": a.time_signals} if a.role in TIME_ROLES else {}),
                "equity": a.equity,
                "closed": sum(a.pnl.values()) - open_net,
                "dd_pct": a.max_drawdown,
                "fees": a.fees,
                "funding": a.carry,
                "adds": adds,
                "fills": len(transactions),
                "waiting": len(a.waiting),
                "queued_usdt": sum(a.positions[k].gross for k in a.waiting),
                "longest_hours": a.longest_hours,
                "partial_fills": partial,
                "halted": a.halt,
            }
        )
    return {
        "version": version,
        "start": record["start"],
        "as_of": record["cursor"],
        "initial": 65000.0,
        "currency": "USDT",
        "limit_pct": RATE * 100,
        "books": result,
    }
