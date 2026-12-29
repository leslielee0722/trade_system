"""Offline 7.8 W factorial check. No order, account or network input to the model.

PYTHONPATH=src .venv/bin/python scripts/verify_combo78.py SOURCE --output reports/combo78/result.csv
Default: both venues, ten starts, two costs and eight portfolios at 1% participation.
Pass --mark open for the legacy hourly mark convention.
"""

from __future__ import annotations

import argparse
import json
from hashlib import sha256
from itertools import product
from pathlib import Path

import numpy as np
import pandas as pd
from verify_depth77 import (
    PERIODS,
    REPORT,
    STARTS,
    Archive,
    B,
    history,
    hourly,
    restore,
    verify,
)

from quant_system.strategies.pools74.swaps import C

STUDY = REPORT.parent / "2026-12-29-收益来源复核/跨品类联合"
CACHE = Path("reports/pools78/combo")
EXTRA = (
    "2022-04-01",
    "2023-01-01",
    "2024-01-01",
    "2025-01-01",
    "2025-07-01",
    "2026-04-01",
)
ROLES = ("OCU", "HCU", "OMU", "HMU", "OCO", "HCO", "OMO", "HMO")
BTC = B, "BTC"
EPS = 1e-6


def label(role):
    return ("WU_BCU" if role.endswith("U") else "WO_BC") + "_normal_" + role[:2]


def snapshot(inputs, venues, starts, dest):
    # Pin the research cache on first reading. It is outside the earlier 7.6
    # manifest. No archived event is fed into the simulation.
    paths = [STUDY / name for name in ("复验输入.json", "复验总表.csv")]
    paths.extend(
        CACHE / (v + "_" + s) / (name + ".parquet")
        for v, s, name in product(
            venues, starts, ("daily", "cycles", "fills", "attempts")
        )
    )
    values = {
        str(p): sha256((inputs.source / p).read_bytes()).hexdigest() for p in paths
    }
    content = "".join(f"{h}  {k}\n" for k, h in sorted(values.items()))
    if dest.exists() and dest.read_text() != content:
        raise ValueError("Reference cache changed")
    dest.write_text(content)
    inputs.lock.update(values)
    archive = json.loads(inputs.file(paths[0]).read_text())
    for key, value in archive["panels"].items():
        if inputs.lock.get(key) != value:
            raise ValueError(("Different market history", key))


def signal_checks(inputs, venue, history):
    # Independent of swaps.signal(): use only the valid daily rows through
    # the signal close, and calculate the prior extreme without that close.
    reports = []
    for tag in ("btc", "cm"):
        path = PERIODS / "panels/test" / (venue + "_" + tag)
        info = json.loads(inputs.file(path / "info.json").read_text())

        def read(key, path=path):
            return np.load(
                inputs.file(path / (key + ".npy")), mmap_mode="r", allow_pickle=False
            )

        px, offsets, days, valid = map(read, ("px", "offsets", "day", "valid"))
        dates = pd.DatetimeIndex(read("dates"))
        for idx, symbol in enumerate(info["symbols"]):
            a, b = offsets[idx : idx + 2]
            rows = a + np.flatnonzero(valid[a:b])
            stamps = dates[days[rows]]
            key = info["market"], symbol
            for index, day in enumerate(stamps):
                sig = history.get(day, {}).get(key)
                if sig is None:
                    continue
                line = 0.0
                count = 0
                closes = px[rows[max(index - 90, 0) : index + 1], 3]
                if tag == "btc":
                    last = px[rows[index - 10 : index]]
                    going_up = sig.strength > 0 and sig.close > max(last[:, 1])
                    going_down = sig.strength < 0 and sig.close < min(last[:, 2])
                    expected = 0 if sig.direct else int(going_up) - int(going_down)
                    if expected != sig.early:
                        raise ValueError(("BTC probe", day, expected, sig))
                    if expected:
                        line = max(last[:, 1]) if expected > 0 else min(last[:, 2])
                elif (
                    day.day <= 7
                    and day.weekday() == 2
                    and len(closes) == 91
                    and min(closes) > 0
                ):
                    count = sum(
                        int(x > y) - int(x < y)
                        for x, y in zip(closes[1:], closes[:-1], strict=True)
                    )
                    if count * (closes[-1] - sum(closes[1:]) / 90) <= 0:
                        count = 0
                if line != sig.probe_line or count != sig.vote:
                    raise ValueError(("OHLC signal", day, key, line, count, sig))
                if count or line:
                    reports.append(
                        {
                            "venue": venue,
                            "day": day,
                            "market": key[0],
                            "symbol": symbol,
                            "close": sig.close,
                            "direct": sig.direct,
                            "early": sig.early,
                            "probe_line": line,
                            "vote": count,
                        }
                    )
    if not any(x["vote"] for x in reports) or not any(x["probe_line"] for x in reports):
        raise ValueError(("Missing additional signals", venue))
    return reports


def instrument(engine, bars, mark, stats, decisions):
    """Observe fills and exercise JSON restart after BTC decisions, before the next hour."""
    at = origin = due = None
    threshold = 0.0
    cut = False

    class Watched(engine):
        def process(self, day, hour, prior, quotes, volume):
            nonlocal at, origin, threshold, cut, due
            if hour == 0:
                at = pd.Timestamp(day)
            if hour == 1:
                # The depth verifier requests conventional signals and positions.
                # M can also need a quote with no 30-day breakout.
                more = {
                    k
                    for k, s in prior.items()
                    if k[0] == C and s.vote and k not in quotes
                }
                if more:
                    extra, size = hourly(
                        bars[at], self.positions, more, hour, self.cost, mark
                    )
                    quotes.update(extra)
                    volume.update(size)
            offset = len(self.events)
            prev = self.probe_cuts
            super().process(day, hour, prior, quotes, volume)
            inc = self.probe_cuts - prev
            if inc not in (0, 1):
                raise ValueError("Probe counter")
            for e in self.events[offset:]:
                if e["market"] == C and e["action"] == "open":
                    stats["cm_opens"] += 1
                    s = prior[C, e["symbol"]]
                    vote = s.vote if self.role[1] == "M" else s.direct
                    if hour != 1 or e["side"] * vote <= 0:
                        raise ValueError(("CM entry", day, e, s))
                if e["market"] != B:
                    continue
                if e["action"] == "open":
                    threshold = prior[BTC].probe_line
                    cut = False
                    origin = day
                elif e["action"] == "trim" and inc:
                    if (
                        self.role[0] != "H"
                        or threshold <= 0
                        or cut
                        or not due
                        or hour != 1
                        or day != due["expected"]
                        or e["stage"]
                        or abs(due["target"] - e["quantity"]) > 1e-9
                    ):
                        raise ValueError(("Wrong cut", day, hour, due, e))
                    decisions.append(
                        {
                            **due,
                            "day": day,
                            "quantity": e["quantity"],
                            "price": e["price"],
                        }
                    )
                    due = None
                    cut = True
                    inc = 0
                elif e["action"] not in ("add", "trim"):
                    due = None
                    origin = None
                    threshold = 0.0
            if (
                inc
                or self.cm_opens != stats["cm_opens"]
                or self.probe_cuts != len(decisions)
            ):
                raise ValueError(
                    (
                        "Execution counts",
                        day,
                        hour,
                        stats,
                        self.cm_opens,
                        self.probe_cuts,
                    )
                )

        def close(self, signals):
            nonlocal due
            p = self.positions.get(BTC)
            if due:
                raise ValueError(("Unresolved reduction", due))
            super().close(signals)
            if p is None:
                return
            if (
                self.role[0] == "H"
                and threshold
                and not (cut or self.confirmed or p.pending or p.stage or self.halt)
            ):
                s = signals[BTC]
                if (
                    s.direct != p.side
                    and p.side * (s.close - threshold) <= 0
                    and p.side * (s.close - p.entry) < 0
                ):
                    step, minimum, _ = bars[at][BTC].lot[23]
                    target = np.floor(p.qty / (2 * step) + 1e-10) * step
                    if min(target, p.qty - target) >= minimum - 1e-12:
                        due = {
                            "origin": origin,
                            "signal": at.date().isoformat(),
                            "expected": (at + pd.Timedelta(days=1)).date().isoformat(),
                            "line": threshold,
                            "side": p.side,
                            "close": s.close,
                            "entry": p.entry,
                            "before": p.qty,
                            "target": target,
                        }
            if due or (origin == str(at.date()) and threshold):
                # Resume from the serialized object. No trading state is kept by
                # the observer. Month ends and partial sales also restore in 7.7.
                resumed = restore(self)
                self.__dict__.clear()
                self.__dict__.update(vars(resumed))
                stats["probe_restores"] += 1
                stats["pending_restores"] += int(bool(due))

    return Watched


def check_total(inputs, row):
    ref = pd.read_csv(inputs.file(STUDY / "复验总表.csv"))
    group = ref[
        (ref.source == row["venue"])
        & (ref.start == row["window"])
        & (ref.variant == row["variant"])
        & (ref.cost == row["cost"])
    ]
    if len(group) != 1:
        raise ValueError(("Scenario count", len(group)))
    target = group.iloc[0]
    for key, field in [
        ("days", "days"),
        ("fills", "fills"),
        ("adds", "btc_adds"),
        ("cm_opens", "CM01_opens"),
        ("probe_cuts", "trims"),
    ]:
        if target[field] != row[key]:
            raise ValueError(("Account count", key, row[key], target[field]))
    fields = [
        "ending",
        "dd_pct",
        "fees",
        "funding",
        "realized",
        "open_net",
        "BTC01",
        "CM01",
        "US01",
    ]
    delta = np.abs(target[fields].to_numpy(float) - np.array([row[k] for k in fields]))
    if not np.isfinite(delta).all() or delta.max() > EPS:
        raise ValueError(("Account summary", row["variant"], delta))
    row["summary_error"] = delta.max()


def run(venue, starts, mark, source, engine):
    frames = history(source, venue)
    signals = signal_checks(source, venue, frames[0])
    results, marks, cuts = [], [], []
    for start, role, cost in product(reversed(starts), ROLES, (1, 2)):
        variant = label(role)
        stats = {"probe_restores": 0, "cm_opens": 0, "pending_restores": 0}
        decisions = []
        watched = instrument(engine, frames[1], mark, stats, decisions)
        try:
            row = verify(
                watched,
                source,
                frames,
                venue,
                start,
                role,
                cost,
                mark,
                marks,
                target=(CACHE / (venue + "_" + start), variant),
            )
            row.update(**stats, probe_cuts=len(decisions), main=start in STARTS)
            row["restores"] += stats["probe_restores"]
            check_total(source, row)
        except Exception as e:
            raise RuntimeError((venue, start, role, cost, mark)) from e
        results.append(row)
        cuts.extend(
            dict(venue=venue, window=start, role=role, cost=cost, **d)
            for d in decisions
        )
        if role == ROLES[-1] and cost == 2:
            print(venue, mark, start, len(results), flush=True)
    return results, marks, cuts, signals


def main():
    from quant_system.strategies.pools74.combo import ComboPool

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--venue", choices=("both", "okx", "binance"), default="both")
    parser.add_argument(
        "--main", action="store_true", help="Only the original four starts."
    )
    parser.add_argument("--mark", choices=("open", "close"), default="close")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    inputs = Archive(args.source)
    out = args.output
    out.parent.mkdir(exist_ok=True, parents=True)
    starts = STARTS if args.main else STARTS + EXTRA
    venues = ["okx", "binance"] if args.venue == "both" else [args.venue]
    snapshot(inputs, venues, starts, out.with_suffix(".reference.sha256"))
    rows, marks, cuts, signals = [], [], [], []
    for v in venues:
        a, b, c, d = run(v, starts, args.mark, inputs, ComboPool)
        rows.extend(a)
        marks.extend(b)
        cuts.extend(c)
        signals.extend(d)
    df = pd.DataFrame(rows)
    if (
        len(df) != len(starts) * len(venues) * 16
        or df.duplicated(["venue", "window", "role", "cost"]).any()
    ):
        raise ValueError("Incomplete matrix")
    df.to_csv(out, index=False)
    pd.DataFrame(cuts).to_csv(out.with_suffix(".cuts.csv"), index=False)
    pd.DataFrame(signals).to_csv(out.with_suffix(".signals.csv"), index=False)
    pd.DataFrame(
        marks,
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
    ).to_csv(out.with_suffix(".marks.csv"), index=False)
    out.with_suffix(".sha256").write_text(
        "".join(f"{h}  {k}\n" for k, h in sorted(inputs.used.items()))
    )
    print(
        len(df),
        df.days.sum(),
        df.fills.sum(),
        df.restores.sum(),
        df.probe_cuts.sum(),
        df.max_error.max(),
    )


if __name__ == "__main__":
    main()
