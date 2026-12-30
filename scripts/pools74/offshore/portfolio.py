"""One fully funded settlement currency, position-based collateral and staged entries."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from math import isfinite

from quant_system.backtest.shared_pool import RULES, Book, Position
from scripts.pools74.offshore.panels import MARKETS, B, Ticket, code, m


@dataclass(frozen=True)
class Settings:
    slot: int = 1
    hard: bool = True
    multiplier: float = 1.0
    roll_limit: int = 2
    stale_loss: float = 0.0
    fee_mode: str = "actual"
    exclude: str = ""
    skip_key: tuple = ()

    def __post_init__(self):
        if (
            self.slot not in range(24)
            or self.roll_limit not in (0, 1, 2)
            or not 0 < self.multiplier <= 2
        ):
            raise ValueError("Invalid execution schedule")
        if (
            not 0 <= self.stale_loss <= 1
            or self.fee_mode not in ("actual", "no_credit")
            or self.exclude not in ("", *MARKETS)
        ):
            raise ValueError("Invalid stress")


class SignedPosition(Position):
    @property
    def gross(self):
        return self.qty * abs(self.mark)


class Portfolio(Book):
    def __init__(self, case, cost, settings=Settings()):
        super().__init__(list(MARKETS), cost)
        self.signed_keys = set()
        self.case = case
        self.modes = dict(zip(MARKETS, code(case), strict=True))
        self.roll, self.sizing = case[-2:]
        self.settings = settings
        self.scale = 1.0
        self.halted_at = None
        self.rejections = Counter()
        self.done = []
        self.current = {}
        self.frozen = set()
        self.blocked = set()
        self.n_ideas = self.opens = self.adds = self.fallback_count = (
            self.missing_hrs
        ) = 0
        self.fallback_paid = 0.0
        self.most_gross = 0.0
        self.most_risk = 0.0
        self.slot = 0
        self.phase = ""

    def permits_short(self, market):
        return (
            market == B
            or (market == "CM01" and self.modes[market] != 0)
            or (market == "US01" and self.modes[market] == 3)
        )

    def order_risk(self, market):
        return (
            super().order_risk(market)
            * self.settings.multiplier
            * self.scale
            / RULES[market].seats
        )

    def can_add(self, p):
        return (
            self.roll != "X"
            and (self.roll != "B" or p.market == B)
            and p.stage < self.settings.roll_limit
        )

    def qualifies(self, p, price, close):
        hurdle = (p.stage + 1) * p.distance * (1.5 if self.roll == "L" else 1.0)
        return min(p.side * (price - p.entry), p.side * (close - p.entry)) >= hurdle

    def mark(self, key, price):
        if price > 0 or key not in self.signed_keys or not isfinite(price):
            return super().mark(key, price)
        p = self.positions[key]
        change = (price - p.mark) * p.side * p.qty
        self.pnl[p.market] += change
        p.cycle_net += change
        p.mark = price

    def _fill(self, date, p, action, qty):
        if p.mark < 0 and (p.market, p.symbol) in self.signed_keys:
            fee_position = replace(p, mark=-p.mark)
            super()._fill(date, fee_position, action, qty)
            self.events[-1]["price"] = p.mark
            p.cycle_net = fee_position.cycle_net
        else:
            super()._fill(date, p, action, qty)
        if action == "open" and (p.market, p.symbol) in self.signed_keys:
            self.positions[p.market, p.symbol] = SignedPosition(**vars(p))
        e = self.events[-1]
        key = p.market, p.symbol
        if action == "open":
            self.opens += 1
            self.current[key] = {
                "cycle": self.opens,
                "market": p.market,
                "symbol": p.symbol,
                "side": p.side,
                "start": date,
                "entry": p.entry,
                "distance": p.distance,
            }
        if action == "add":
            self.adds += 1
        risk = sum(pos.risk for pos in self.positions.values())
        e.update(
            hour=self.slot,
            phase=self.phase,
            cycle=self.current[key]["cycle"],
            stage=p.stage,
            stop=p.stop,
            distance=p.distance,
            net=p.cycle_net,
            risk=risk,
        )
        if action in {"open", "add"}:
            self.most_gross = max(self.most_gross, e["gross"] / e["equity"])
            self.most_risk = max(self.most_risk, risk / e["equity"])

    def exit(self, date, key, reason):
        p = self.positions[key]
        super().exit(date, key, reason)
        self.blocked.add(key)
        info = self.current.pop(key)
        self.done.append(
            dict(
                info,
                end=date,
                days=(date - info["start"]).days,
                adds=p.stage,
                closed=True,
                reason=reason,
                net=p.cycle_net,
            )
        )

    def cycles(self, date):
        return self.done + [
            dict(
                self.current[key],
                end=date,
                days=(date - self.current[key]["start"]).days,
                adds=p.stage,
                closed=False,
                reason="unquoted" if key in self.frozen else "open",
                net=p.cycle_net,
            )
            for key, p in self.positions.items()
        ]

    def expire(self, date, key, value):
        p = self.positions[key]
        if not isfinite(value):
            # No sale, no cash release. Keep last valuation and report the amount at risk.
            self.frozen.add(key)
            self.rejections["unpriced_removal"] += 1
            if self.settings.stale_loss > 0:
                self.mark(
                    key, p.mark * max(1e-10, 1 - p.side * self.settings.stale_loss)
                )
            return
        self.mark(key, value)
        self.exit(date, key, "expiry")

    def close_day(self, date):
        super().settle()
        if self.halt and self.halted_at is None:
            self.halted_at = date
        self.scale = (
            1.0
            if self.sizing == "F"
            else max(0.25, 1 - (1 - self.equity / self.peak) / 0.25)
        )

    def settle_charge(self, panel, row, key, start, end):
        """Charge for every event in [start,end), including the old quantity at execution."""
        if start >= end:
            return
        p = self.positions[key]
        due = panel.dues[p.side, self.cost]
        price = due[row, end] - due[row, start]
        if self.settings.fee_mode == "no_credit":
            paid = panel.h[row, start:end]
            price = self.cost * (
                sum(
                    max(0, p.side * q)
                    for col in (m.FUND, m.CREDIT)
                    for q in paid[:, col]
                )
                + paid[:, m.PROXY].sum()
            )
        fallback = panel.h[row, start:end, m.PROXY]
        if fallback.any():
            self.fallback_count += int((fallback != 0).sum())
            self.fallback_paid += float(fallback.sum() * p.qty * self.cost)
        if price:
            self.fund(key, float(price))

    def order(self, date, ticket: Ticket, panel, price, row):
        key = ticket.key
        prev = panel.x[ticket.row]
        if (
            self.halt
            or key in self.blocked
            or key in self.frozen
            or self.settings.exclude == key[0]
        ):
            return False
        if (str(date.date()), *key) == self.settings.skip_key and not ticket.addon:
            self.rejections["skipped_trade"] += 1
            return False
        if ticket.addon:
            p = self.positions.get(key)
            if not p or not self.can_add(p) or not self.qualifies(p, price, prev[m.CL]):
                return False
        if not (price > 0 and isfinite(price)):
            self.rejections["missing_price"] += 1
            return False
        if not prev[m.READY]:
            raise AssertionError("Used unavailable signal")
        terms = panel.asset[panel.lookup[key[1]]]
        factor = panel.x[row, m.FAC]
        if row in panel.splits:
            change_hour, ratio = panel.splits[row]
            if self.slot == change_hour:
                self.rejections["action_hour"] += 1
                return False
            factor = ratio if self.slot > change_hour else 1.0
        self.n_ideas += 1
        ok = super().enter(
            date,
            key,
            ticket.side,
            price,
            prev[m.CL],
            prev[m.ATR],
            prev[m.CAP],
            terms[m.STEP] / factor,
            terms[m.MINIMUM] / factor,
            terms[m.MINVALUE],
            addon=ticket.addon,
        )
        if not ok:
            self.rejections["not_filled"] += 1
        else:
            self.events[-1].update(
                signal=panel.d.dates[panel.d.day[ticket.row]],
                quote_date=panel.d.dates[panel.d.day[row]],
                rank=ticket.rank,
                step=terms[m.STEP] / factor,
                prior=prev[m.CL],
                atr=prev[m.ATR],
            )
        return ok
