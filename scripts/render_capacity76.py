"""Assemble a standalone dashboard from the published 7.6 CSV records."""

from __future__ import annotations

import argparse
import csv
import json
from datetime import date
from itertools import product
from math import isclose, isfinite
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "交易思路/回测报告/2026-12-29-成交容量核查"
PAGE = "双池成交容量.html"
STARTS = ("2017-01-01", "2022-03-01", "2023-12-25", "2026-01-01")
DIMENSIONS = (
    ("okx", "binance"),
    STARTS,
    ("W", "F"),
    ("1", "2"),
    ("normal", "tight"),
    ("strict", "mix", "repo"),
    ("fixed", "daily"),
    ("B", "BC", "BU", "BCU"),
)
KEY = ["source", "start", "btc", "cost", "mode", "cn", "fx", "arm"]
MEASURES = [
    "cash",
    "ending",
    "net_pct",
    "annual_pct",
    "dd_pct",
    "cn_ending",
    "off_ending",
    "off_pct",
    "off_dd",
    "off_closed",
    "off_open",
    "fees",
    "funding",
    "btc_adds",
    "peak_wait_pct",
    "cm_wait",
    "us_wait",
    "BTC01",
    "CM01",
    "US01",
    "prior_pct",
    "delta_pp",
    "spot_start",
    "spot_end",
    "cash_fx",
    "fills",
]


def require(ok, msg):
    if not ok:
        raise ValueError(str(msg))


def indexed(path):
    with path.open(encoding="utf-8", newline="") as data:
        rows = {}
        for row in csv.DictReader(data):
            k = tuple(row[f] for f in KEY)
            require(k not in rows, k)
            rows[k] = row
    require(set(rows) == set(product(*DIMENSIONS)), path.name)
    return rows


def parse(base=BASE):
    values = indexed(base / "组合容量.csv")
    points = indexed(base / "月末估值.csv")
    result = {}
    for key, r in sorted(values.items()):
        dates = points[key]
        months = [int(n) for n in dates["cents"].split()]
        start = date.fromisoformat(r["start"])
        n = 12 * (2026 - start.year) + 13 - start.month
        require(len(months) == int(dates["observations"]) == n and min(months) > 0, key)
        m = {k: float(r[k]) if r[k] else None for k in MEASURES}
        require(all(isfinite(x) for x in m.values() if x is not None), key)
        for name in MEASURES:
            if m[name] is None:
                require(
                    (
                        name in ("prior_pct", "delta_pp")
                        and (r["arm"] != "BCU" or r["cn"] == "repo")
                    )
                    or (name == "us_wait" and "U" not in r["arm"])
                    or (name == "cm_wait" and "C" not in r["arm"]),
                    name,
                )
        require(
            bool(m["prior_pct"] is None) == (r["arm"] != "BCU" or r["cn"] == "repo"),
            key,
        )
        for a, b in (
            (m["cash"], 200000 + 65000 * m["spot_start"]),
            (m["ending"], m["cn_ending"] + m["off_ending"] * m["spot_end"]),
            (m["off_ending"] - 65000, m["off_closed"] + m["off_open"]),
            (m["off_ending"] - 65000, m["BTC01"] + m["CM01"] + m["US01"]),
            (m["net_pct"], 100 * (m["ending"] / m["cash"] - 1)),
        ):
            require(isclose(a, b, rel_tol=0, abs_tol=1e-6), (key, a, b))
        require(abs(m["ending"] - months[-1] / 100) <= 0.00501, key)
        require(r["halt"] == "False" and 0 <= m["dd_pct"] < 100, key)
        result["|".join(key)] = {**m, "trough": r["trough"], "months": months}
    return result


def render(base=BASE):
    data = parse(base)
    template = Path(__file__).with_name("capacity76.html").read_text()
    require(template.count("%%DATA%%") == 1, "template")
    payload = json.dumps(
        data, ensure_ascii=True, allow_nan=False, separators=(",", ":")
    ).replace("<", r"\u003c")
    return template.replace("%%DATA%%", payload)


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--check", action="store_true")
    flag = args.parse_args()
    source = render()
    dest = BASE / PAGE
    if flag.check:
        require(dest.read_text() == source, "Unexpected dashboard content")
    else:
        dest.write_text(source)
    print("7.6 / 1,536 account paths compared /", len(source.encode()), "bytes")
