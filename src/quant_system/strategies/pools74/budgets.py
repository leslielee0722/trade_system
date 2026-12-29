"""7.18: four mutually exclusive entry budgets crossed with three BTC roll limits.

This study only consumes the closed public tape used by the baseline. All capital,
exits, fills and P&L are private to each hypothetical path.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from math import isfinite

from . import channels, depth
from .swaps import B, C, Signal

VERSION = "7.18"
# BTC seed and commodity entry risk multipliers. US risk never changes.
WEIGHTS = {"W": (1.0, 1.0), "B": (1.5, 1.0), "N": (1.0, 0.5), "J": (1.5, 0.5)}
PLANS = {f"{p}{level}": "wait" for level in (2, 1, 0) for p in WEIGHTS}
DEFINITIONS = {k: (65000.0, depth.ALLOWED["U"]) for k in PLANS}


class BudgetPool(depth.DepthPool):
    def __init__(self, role, cost=1):
        if role not in PLANS or type(cost) is not int or cost not in (1, 2):
            raise ValueError("Unknown budget study definition")
        super().__init__("WU", cost)
        self.role = role
        self.levels = int(role[1])
        self.btc_k, self.cm_k = WEIGHTS[role[0]]

    def order_risk(self, market):
        original = super().order_risk(market)
        # On an add the BTC position already exists. Only scale the first fill.
        if market == B and not any(k[0] == B for k in self.positions):
            return original * self.btc_k
        return original

    def _entry_risk(self, market, equity):
        budget = super()._entry_risk(market, equity)
        return budget * self.cm_k if market == C else budget

    def _fill(self, date, p, action, qty):
        if p.market not in self.enabled or p.stage > self.levels:
            raise ValueError("Unstudied allocation")
        super()._fill(date, p, action, qty)
        if action in depth.EXIT:
            self.events[-1]["completed_net"] = p.cycle_net

    def dump(self):
        return dict(
            super().dump(), levels=self.levels, btc_k=self.btc_k, cm_k=self.cm_k
        )

    @classmethod
    def restore(cls, record):
        a = super().restore(record)
        if (
            any(
                type(record[k]) not in (int, float) or record[k] != getattr(a, k)
                for k in ("btc_k", "cm_k")
            )
            or type(record["levels"]) is not int
            or record["levels"] != a.levels
            or any(type(record[k]) is not bool for k in ("halt", "probe", "confirmed"))
            or any(k[0] not in a.enabled for k in a.blocked)
            or not all(isfinite(v) for v in (*a.pnl.values(), a.fees, a.carry, a.trim))
        ):
            raise ValueError("Budget snapshot changed")
        return a


def summary(record):
    result = depth.checked_summary(
        record, VERSION, PLANS, BudgetPool, channels.reconcile, definitions=DEFINITIONS
    )
    prev = datetime.fromisoformat(record["cursor"]).date() - timedelta(days=1)
    signals = [Signal(**r) for r in record["signals"]]
    if (
        record["signal_day"] != prev.isoformat()
        or not signals
        or len(signals) != len({s.key for s in signals})
        or any(s.market not in depth.ALLOWED["U"] for s in signals)
        or any(set(d) != {"date", *PLANS} for d in record["nav"])
    ):
        raise ValueError("Inconsistent budget history")
    return {**result, "days": len(record["nav"]), "signal_day": record["signal_day"]}
