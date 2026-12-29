"""Check the 8-day BTC exit against the independently recorded A study.

PYTHONPATH=src .venv/bin/python scripts/verify_time77.py SOURCE --output reports/depth77/time.csv
The observer never drives the account. Its proxy flag is a reporting field only.
"""

from pathlib import Path

import pandas as pd
from verify_carry77 import BTC, Study, run
from verify_depth77 import DAY, END, REPORT, B

ROLES = {
    "AU": "WU_BCU_normal_A",
    "AO": "WO_BC_normal_A",
    "TU": "FU_BCU_normal_A",
    "TO": "FO_BC_normal_A",
}
FIELDS = [
    "cycle",
    "origin",
    "date",
    "expected",
    "side",
    "quantity",
    "mark",
    "net",
    "estimated",
    "stage",
    "exit_day",
    "exit_reason",
    "cycle_net",
]


def instrument(engine, bars, decisions):
    date = None
    cycle = origin_cycle = 0
    origin = None
    proxy = False
    due = None

    class Timed(engine):
        def process(self, day, hour, prior, quotes, volume):
            nonlocal date, cycle, origin_cycle, origin, proxy, due
            if hour == 0:
                date = pd.Timestamp(day)
            before = self.positions.get(BTC)
            if before is not None and bars[date][BTC].tape[hour, 6] > 0:
                proxy = True
            n = len(self.events)
            super().process(day, hour, prior, quotes, volume)
            for event in self.events[n:]:
                kind = event["action"]
                if kind == "open":
                    cycle += 1
                if event["market"] != B:
                    continue
                if kind == "open":
                    origin = date
                    origin_cycle = cycle
                    proxy = False
                elif kind not in ("add", "trim"):
                    if due is not None:
                        if (
                            day != due["expected"]
                            or before is None
                            or hour > 1
                            or (kind == "signal" and hour != 1)
                        ):
                            raise ValueError(("Wrong timed exit", due, day, hour))
                        due.update(
                            exit_day=day,
                            exit_hour=hour,
                            exit_reason=kind,
                            cycle_net=before.cycle_net,
                        )
                        decisions.append(due)
                        due = None
                    origin = None
                    proxy = False
            if self.stamp != date.toordinal() * 24 + hour:
                raise ValueError(("Incorrect UTC stamp", day, hour))
            if (
                self.entered_day != (origin.toordinal() if origin is not None else 0)
                or self.fee_signals
                or self.estimated
                or self.paid
                or self.entered
            ):
                raise ValueError(
                    ("Timer state drift", day, hour, origin, self.entered_day)
                )

        def close(self, signals):
            nonlocal due
            p = self.positions.get(BTC)
            if due is not None:
                raise ValueError(("Outstanding timed exit", date, due))
            ordinary = False
            if p is not None:
                s = signals[BTC]
                ordinary = (
                    p.pending
                    or p.side * (s.close - p.stop) <= 0
                    or p.side * (s.close - s.exit_line) < 0
                )
            super().close(signals)
            age = (date - origin).days if origin is not None else 0
            timed = bool(
                p is not None
                and not ordinary
                and not self.halt
                and age >= 8
                and p.cycle_net <= 0
            )
            if self.time_signals != len(decisions) + int(timed) or (
                p is not None and bool(p.pending) != (ordinary or timed)
            ):
                raise ValueError(
                    ("Unexpected decision", date, origin, self.time_signals, timed)
                )
            # A terminal close may prepare tomorrow's simulation but the
            # research record includes only decisions with a successor day.
            if timed and str(date.date()) != END:
                due = {
                    "cycle": origin_cycle,
                    "origin": str(origin.date()),
                    "date": str(date.date()),
                    "expected": str((date + DAY).date()),
                    "age": age,
                    "side": p.side,
                    "quantity": p.qty,
                    "net": p.cycle_net,
                    "mark": p.mark,
                    "estimated": proxy,
                    "stage": p.stage,
                }

    return Timed


def main():
    spec = Study(
        Path("reports/pools77/losingtime"),
        REPORT.parent / "2026-12-29-双池执行改进/限时退出",
        ROLES,
        "复验退出",
        FIELDS,
        instrument,
    )
    run(spec, __doc__)


if __name__ == "__main__":
    main()
