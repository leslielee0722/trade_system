"""Verify the four extra funding exits independently of the original 10 roles.

PYTHONPATH=src .venv/bin/python scripts/verify_carry77.py SOURCE --output reports/depth77/carry.csv
Requires the daily, fill, cycle and request files of the local carrycost study.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from itertools import product
from pathlib import Path

import pandas as pd
from verify_depth77 import (
    DAY,
    END,
    MARKETS,
    REPORT,
    STARTS,
    Archive,
    B,
    compare_frame,
    history,
    verify,
)

CACHE = Path("reports/pools77/carrycost")
STUDY = REPORT.parent / "2026-12-29-双池执行改进/资金费"
ROLES = {
    "NU": "WU_BCU_normal_N",
    "NO": "WO_BC_normal_N",
    "DU": "FU_BCU_normal_N",
    "DO": "FO_BC_normal_N",
}
BTC = (B, "BTC")
TRIGGER_FIELDS = [
    "cycle",
    "origin",
    "date",
    "expected",
    "side",
    "quantity",
    "mark",
    "net",
    "native",
    "entered",
    "line",
    "exit_day",
    "exit_reason",
    "cycle_net",
]


@dataclass(frozen=True)
class Study:
    cache: Path
    report: Path
    roles: dict[str, str]
    exits: str
    fields: list[str]
    observe: Callable


def snapshot(source, venues, dest, spec):
    # The research Parquet cache is external to the 7.6 SHA256SUMS. Record
    # its local hashes once and reject subsequent drift on the same output.
    paths = [spec.report / (spec.exits + ".csv"), spec.report / "复验总表.csv"]
    for v, start, name in product(
        venues, STARTS, ("daily", "cycles", "fills", "attempts")
    ):
        paths.append(spec.cache / (v + "_" + start) / (name + ".parquet"))
    extra = {
        str(p): sha256((source.source / p).read_bytes()).hexdigest() for p in paths
    }
    text = "".join(f"{digest}  {name}\n" for name, digest in sorted(extra.items()))
    if dest.exists():
        if dest.read_text() != text:
            raise ValueError("Local study archive changed")
    else:
        dest.write_text(text)
    source.lock.update(extra)


def instrument(engine, bars, decisions):
    # Observation state survives JSON restores but never drives the model.
    # Only the raw proxy marker is passed to process().
    date = None
    cycle = 0
    running = None
    due = None

    class Audited(engine):
        def process(self, day, hour, prior, quotes, volume):
            nonlocal cycle, running, due, date
            if hour == 0:
                date = pd.Timestamp(day)
            btc = bars.get(date, {}).get(BTC)
            estimated = bool(btc is not None and btc.tape[hour, 6] > 0)
            before = self.positions.get(BTC)
            if before is not None:
                running["paid"] += quotes[BTC].funding * before.side * before.qty
                if estimated:
                    running["proxy"] = True
                else:
                    running["native"] += quotes[BTC].funding * before.side * before.qty
            n = len(self.events)
            super().process(day, hour, prior, quotes, volume, btc_estimated=estimated)
            for event in self.events[n:]:
                kind = event["action"]
                if kind == "open":
                    cycle += 1
                if event["market"] != B:
                    continue
                if kind == "open":
                    running = {
                        "cycle": cycle,
                        "origin": day,
                        "entered": 0.0,
                        "native": 0.0,
                        "paid": 0.0,
                        "proxy": False,
                    }
                if kind in ("open", "add"):
                    running["entered"] += event["quantity"] * event["price"]
                elif kind != "trim":
                    if due is not None:
                        if before is None or day != due["expected"]:
                            raise ValueError(("Deferred funding exit", day, due))
                        due.update(
                            exit_day=day,
                            exit_reason=kind,
                            cycle_net=before.cycle_net,
                            exit_hour=hour,
                        )
                        decisions.append(due)
                        due = None
                    running = None

            if running and (
                abs(self.entered - running["entered"]) > 1e-6
                or abs(self.paid - running["paid"]) > 1e-6
                or self.estimated != running["proxy"]
            ):
                raise ValueError(
                    (
                        "Carry monitor drift",
                        date,
                        hour,
                        running,
                        self.entered,
                        self.paid,
                        self.estimated,
                    )
                )
            if not running and (self.entered or self.paid or self.estimated):
                raise ValueError("Carry survived a completed cycle")

        def close(self, signals):
            nonlocal due
            p = self.positions.get(BTC)
            if p is not None:
                s = signals[BTC]
                ordinary = (
                    p.pending
                    or p.side * (s.close - p.stop) <= 0
                    or p.side * (s.close - s.exit_line) < 0
                )
            count = self.fee_signals
            super().close(signals)
            if p is None or ordinary or self.halt or str(date.date()) == END:
                return
            cutoff = running["entered"] * 0.0022
            expected = (
                not running["proxy"]
                and running["native"] > cutoff + 1e-9
                and p.cycle_net <= 0
            )
            if bool(p.pending) != expected or self.fee_signals - count != int(expected):
                raise ValueError(
                    (
                        "Unexpected funding decision",
                        date,
                        running,
                        p.pending,
                        p.cycle_net,
                    )
                )
            if expected:
                if due is not None:
                    raise ValueError("Repeated exit")
                due = running | {
                    "date": str(date.date()),
                    "expected": str((date + DAY).date()),
                    "mark": p.mark,
                    "side": p.side,
                    "quantity": p.qty,
                    "net": p.cycle_net,
                    "line": cutoff,
                }

    return Audited


def study(source, engine, venue, mark, changes, actions, spec):
    frames = history(source, venue)
    rows = []
    for start, role, cost in product(reversed(STARTS), spec.roles, (1, 2)):
        sample = venue + "_" + start
        variant = spec.roles[role]
        decisions = []
        cls = spec.observe(engine, frames[1], decisions)
        try:
            row = verify(
                cls,
                source,
                frames,
                venue,
                start,
                role,
                cost,
                mark,
                changes,
                target=(spec.cache / sample, variant),
            )
        except Exception as error:
            raise RuntimeError((venue, start, role, cost)) from error
        row.update(sample=sample, triggers=len(decisions))
        actions.extend(
            q | {"sample": sample, "variant": variant, "role": role, "cost": cost}
            for q in decisions
        )
        rows.append(row)
        print(sample, role, cost, row["fills"], row["triggers"], flush=True)
    return rows


def compare_reference(source, table, actions, spec):
    keys = ["sample", "variant", "cost"]

    def ref(name, order):
        z = pd.read_csv(source.file(spec.report / (name + ".csv")))
        return (
            z[z.variant.isin(spec.roles.values()) & z["sample"].isin(table["sample"])]
            .sort_values(order)
            .reset_index(drop=True)
        )

    base = ref("复验总表", keys)
    dates = keys + ["date"]
    exits = ref(spec.exits, dates)
    observed = actions.sort_values(dates).reset_index(drop=True)
    paths = table.sort_values(keys).reset_index(drop=True)
    if (
        len(base) != len(table)
        or len(exits) != len(actions)
        or paths.duplicated(keys).any()
        or observed.duplicated(dates).any()
    ):
        raise ValueError("Missing or duplicated study path")
    error = compare_frame(
        "study summary",
        base,
        paths,
        keys + ["days", "fills", "adds", "triggers"],
        ["ending", "realized", "open_net", "fees", "funding", "dd_pct", *MARKETS],
    )
    exact = ["cycle", "origin", "date", "expected", "side", "exit_day", "exit_reason"]
    err = compare_frame(
        "study signal",
        exits,
        observed,
        keys + exact,
        [k for k in spec.fields if k not in exact],
    )
    return error, err


def run(spec, description):
    from quant_system.strategies.pools74.depth import DepthPool

    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("source", type=Path)
    parser.add_argument("--venue", choices=["okx", "binance", "both"], default="both")
    parser.add_argument("--mark", choices=["close", "open"], default="close")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    venues = ("okx", "binance") if args.venue == "both" else (args.venue,)
    dest = args.output
    dest.parent.mkdir(parents=True, exist_ok=True)
    source = Archive(args.source)
    snapshot(source, venues, dest.with_suffix(".archive.sha256"), spec)
    rows, changes, actions = [], [], []
    for venue in venues:
        rows.extend(study(source, DepthPool, venue, args.mark, changes, actions, spec))
    paths = pd.DataFrame(rows)
    decisions = pd.DataFrame(actions)
    summary_err, decision_err = compare_reference(source, paths, decisions, spec)
    paths.to_csv(dest, index=False)
    decisions.to_csv(dest.with_suffix(".exits.csv"), index=False)
    pd.DataFrame(
        changes,
        columns=[
            "venue",
            "window",
            "role",
            "cost",
            "date",
            "hour",
            "symbol",
            "action",
            "inactive",
            "equity_gap",
            "gross_gap",
            "held_qty",
            "prior_open",
            "prior_close",
            "calculated",
        ],
    ).to_csv(dest.with_suffix(".marks.csv"), index=False)
    dest.with_suffix(".sha256").write_text(
        "".join(f"{v}  {k}\n" for k, v in sorted(source.used.items()))
    )
    print(
        "paths,days,fills,triggers,path_error,summary_error,decision_error",
        len(paths),
        paths.days.sum(),
        paths.fills.sum(),
        paths.triggers.sum(),
        paths.max_error.max(),
        summary_err,
        decision_err,
    )


def main():
    run(Study(CACHE, STUDY, ROLES, "退出安排", TRIGGER_FIELDS, instrument), __doc__)


if __name__ == "__main__":
    main()
