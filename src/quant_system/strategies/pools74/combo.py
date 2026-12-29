"""Frozen 7.8 comparison. All alternatives start flat and have no order interface."""

from __future__ import annotations

from dataclasses import replace
from math import floor, isfinite

from . import depth
from .swaps import B, C

ROLES = ("OCU", "HCU", "OMU", "HMU", "OCO", "HCO", "OMO", "HMO")
PLANS = dict.fromkeys(ROLES, "wait")


def ticket(s):
    """Monthly votes replace commodity entries only. Trend exits are untouched."""
    n = s.vote
    if type(n) is not int or abs(n) > 90 or (n and n * s.strength <= 0):
        raise ValueError("Invalid monthly votes")
    return replace(s, direct=(n > 0) - (n < 0), strength=float(n), early=0)


class ComboPool(depth.DepthPool):
    def __init__(self, role, cost=1):
        if role not in PLANS:
            raise ValueError("Unexpected combination")
        super().__init__("W" + role[-1], cost)
        self.role = role
        self.probe_line = 0.0
        self.cut_pending = False
        self.reduced = False
        self.probe_cuts = 0
        self.cm_opens = 0

    def _fill(self, date, p, action, qty):
        super()._fill(date, p, action, qty)
        if p.market == C and action == "open":
            self.cm_opens += 1
        if p.market != B:
            return
        if action == "open":
            self.events[-1]["probe_line"] = self.probe_line
        elif action == "trim" and self.cut_pending:
            self.events[-1]["probe_cut"] = True
            self.cut_pending = False
            self.reduced = True
            self.probe_cuts += 1
        elif action not in ("trim", "add"):
            self.reduced = self.cut_pending = False
            self.probe_line = 0.0

    def _trim(self, date, p, q):
        if not self.cut_pending:
            return super()._trim(date, p, q)
        # One attempt at UTC 01 after the signal. Both halves must be tradable.
        qty = floor(self.trim / q.step + 1e-10) * q.step
        self.trim = 0.0
        if (
            self.hour == 1
            and not p.stage
            and not self.confirmed
            and qty > 0
            and min(qty, p.qty - qty) >= q.minimum - 1e-10
            and min(qty, p.qty - qty) * q.opening >= q.min_value
        ):
            self.mark((B, p.symbol), q.opening)
            p.qty -= qty
            self._fill(date, p, "trim", qty)
            self.blocked.add((B, p.symbol))
        self.cut_pending = False

    def process(self, date, hour, prior, quotes, volume, *, btc_estimated=False):
        if hour == 1:
            if self.role[1] == "M":
                prior = {k: ticket(s) if k[0] == C else s for k, s in prior.items()}
            if self.role[0] == "H" and not any(k[0] == B for k in self.positions):
                for k, s in prior.items():
                    if k[0] == B and not s.direct and s.early:
                        if not (
                            0 < s.probe_line
                            and isfinite(s.probe_line)
                            and (s.close - s.probe_line) * s.early > 0
                        ):
                            raise ValueError("Missing trial threshold")
                        self.probe_line = s.probe_line
        super().process(date, hour, prior, quotes, volume, btc_estimated=btc_estimated)
        if not any(k[0] == B for k in self.positions):
            self.probe_line = 0.0
        if hour >= 1 and self.cut_pending:
            self.cut_pending = False
            self.trim = 0.0

    def close(self, signals):
        super().close(signals)
        self.cut_pending = False
        if (
            self.role[0] != "H"
            or self.halt
            or self.trim
            or self.reduced
            or not self.probe
            or self.confirmed
        ):
            return
        for key, p in self.positions.items():
            if p.market != B or p.stage or p.pending or signals[key].direct == p.side:
                continue
            if (
                p.side * (p.mark - self.probe_line) <= 0
                and p.side * (p.mark - p.entry) < 0
            ):
                self.trim = p.qty / 2
                self.cut_pending = True

    def dump(self):
        return dict(
            super().dump(),
            probe_line=self.probe_line,
            cut_pending=self.cut_pending,
            reduced=self.reduced,
            probe_cuts=self.probe_cuts,
            cm_opens=self.cm_opens,
        )

    @classmethod
    def restore(cls, record):
        a = super().restore(record)
        for name in ("probe_cuts", "cm_opens"):
            if type(record[name]) is not int or record[name] < 0:
                raise ValueError("Invalid signal count")
            setattr(a, name, record[name])
        for name in ("cut_pending", "reduced"):
            if type(record[name]) is not bool:
                raise ValueError("Invalid cut status")
            setattr(a, name, record[name])
        a.probe_line = record["probe_line"]
        held = [p for p in a.positions.values() if p.market == B]
        active = bool(held and a.probe and a.role[0] == "H")
        if (
            isinstance(a.probe_line, bool)
            or not isfinite(a.probe_line)
            or (a.probe_line <= 0 if active else a.probe_line != 0)
            or ((a.reduced or a.cut_pending) and not active)
            or (a.probe_cuts and a.role[0] != "H")
            or (a.reduced and not a.probe_cuts)
            or (
                a.cut_pending
                and (
                    a.reduced
                    or a.confirmed
                    or a.halt
                    or held[0].pending
                    or held[0].stage
                    or a.trim != held[0].qty / 2
                )
            )
        ):
            raise ValueError("Inconsistent probe position")
        return a


def details(a, events):
    cuts = opened = 0
    current = 0.0
    reduced = False
    for e in events:
        if e["market"] == C and e["action"] == "open":
            opened += 1
        if e.get("probe_cut") and (e["market"] != B or e["action"] != "trim"):
            raise ValueError("Invalid cut event")
        if e["market"] != B:
            continue
        if e["action"] == "open":
            current = e["probe_line"]
            if not isfinite(current) or (
                current <= 0 if a.role[0] == "H" and e["probe"] else current != 0
            ):
                raise ValueError("Changed breakout level")
            reduced = False
        elif e.get("probe_cut"):
            if (
                e["hour"] != 1
                or e["stage"]
                or e["probe_cut"] is not True
                or not current
                or reduced
            ):
                raise ValueError("Unverified cut")
            cuts += 1
            reduced = True
        elif e["action"] not in ("trim", "add"):
            current = 0.0
            reduced = False
    if (a.probe_cuts, a.cm_opens, a.probe_line, a.reduced) != (
        cuts,
        opened,
        current,
        reduced,
    ):
        raise ValueError("Changed event totals")
    return {"probe_cuts": cuts, "cm_opens": opened}


def summary(record):
    return depth.checked_summary(record, "7.8", ROLES, ComboPool, details)
