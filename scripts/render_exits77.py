"""Validate and render a portable, read-only comparison from published aggregates."""

from __future__ import annotations

import argparse
import calendar
import csv
import json
from datetime import date
from itertools import product
from math import isclose, isfinite
from pathlib import Path

BASE = (
    Path(__file__).resolve().parents[1]
    / "交易思路/回测报告/2026-12-29-限量前向与退出对照"
)
TEMPLATE = Path(__file__).with_name("exits77.html")
PAGE = "双池退出对照.html"
STARTS = ("2017-01-01", "2022-03-01", "2023-12-25", "2026-01-01")
END = date(2026, 12, 25)
KEY = ["source", "start", "btc", "cost", "mode", "arm", "cn", "fx"]
DIM = (
    ("okx", "binance"),
    STARTS,
    "WF",
    "12",
    ("normal", "tight"),
    ("BC", "BCU"),
    ("strict", "mix"),
    ("fixed", "daily"),
)
FIELDS = [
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
    "spot_start",
    "spot_end",
    "cash_fx",
    "triggers",
    "fills",
    "btc_adds",
    "fees",
    "funding",
    "estimated_events",
    "mean_gross_pct",
    "BTC01",
    "CM01",
    "US01",
]


def require(ok, msg):
    if not ok:
        raise ValueError(str(msg))


def same(a, b):
    require(isclose(a, b, rel_tol=1e-10, abs_tol=1e-6), (a, b))


def read(p):
    with p.open(newline="", encoding="utf8") as fh:
        yield from csv.DictReader(fh)


def key(r):
    return "/".join(r[k] for k in KEY)


def paths(base):
    groups = {}
    by_id = {}
    for row in read(base / "组合退出.csv"):
        uid = int(row["id"])
        group = groups.setdefault(key(row), {})
        name = row["rule"]
        require(uid not in by_id and name not in group and name in {"O", "N", "A"}, uid)
        x = {k: float(row[k]) for k in FIELDS}
        require(all(map(isfinite, x.values())), uid)
        require(
            all(
                x[k] >= 0 and x[k].is_integer()
                for k in ("triggers", "fills", "btc_adds", "estimated_events")
            ),
            uid,
        )
        require(
            x["cash"] > 0
            and x["ending"] > 0
            and 0 <= x["dd_pct"] <= 100
            and 0 <= x["off_dd"] <= 100,
            uid,
        )
        start = date.fromisoformat(row["start"])
        days = (END - start).days + 1
        same(int(row["days"]), days)
        same(x["cash"], 200000 + 65000 * x["spot_start"])
        same(x["ending"], x["cn_ending"] + x["spot_end"] * x["off_ending"])
        same(x["cash_fx"], 65000 * (x["spot_end"] - x["spot_start"]))
        same(x["off_ending"], 65000 + x["off_closed"] + x["off_open"])
        same(x["off_ending"] - 65000, x["BTC01"] + x["CM01"] + x["US01"])
        same(x["off_pct"], (x["off_ending"] / 65000 - 1) * 100)
        same(x["net_pct"], (x["ending"] / x["cash"] - 1) * 100)
        same(x["annual_pct"], ((x["ending"] / x["cash"]) ** (365.25 / days) - 1) * 100)
        require(start <= date.fromisoformat(row["trough"]) <= END, uid)
        if row["fx"] == "fixed":
            same(x["spot_start"], 7.2)
            same(x["spot_end"], 7.2)
        if row["arm"] == "BC":
            same(x["US01"], 0)
        if name == "O":
            same(x["triggers"], 0)
        x.update(id=uid, trough=row["trough"], months=[], years=[])
        by_id[uid] = (start, x, key(row), name)
        group[name] = x
    require(set(groups) == {"/".join(c) for c in product(*DIM)}, "Missing group")
    require(set(by_id) == set(range(1, 1537)), "Missing path")
    for k, g in groups.items():
        require(set(g) == set("ONA"), k)
        for r in g.values():
            for field in ("cash", "cn_ending", "spot_start", "spot_end"):
                same(r[field], g["O"][field])
    return groups, by_id


def periods(base, by_id):
    for row in read(base / "月末估值.csv"):
        uid = int(row["id"])
        start, x, _, _ = by_id[uid]
        elapsed = start.month - 1 + len(x["months"])
        y, m = start.year + elapsed // 12, elapsed % 12 + 1
        last = min(END, date(y, m, calendar.monthrange(y, m)[1]))
        cents = int(row["cents"])
        require(
            (y, m) <= (END.year, END.month)
            and row["date"] == last.isoformat()
            and cents > 0,
            uid,
        )
        x["months"].append(cents)
    for row in read(base / "年度拆分.csv"):
        uid = int(row["id"])
        start, x, _, _ = by_id[uid]
        year = start.year + len(x["years"])
        first = max(start, date(year, 1, 1))
        last = min(END, date(year, 12, 31))
        require(
            year <= END.year
            and year == int(row["year"])
            and row["first"] == first.isoformat()
            and row["last"] == last.isoformat(),
            uid,
        )
        a, b = float(row["principal"]), float(row["ending"])
        same(a, x["cash"] if not x["years"] else x["years"][-1][-1])
        gain, ret, drop = map(float, (row["change"], row["net_pct"], row["dd_pct"]))
        same(b - a, gain)
        same((b / a - 1) * 100, ret)
        require(
            0 <= drop <= x["dd_pct"] + 1e-6
            and abs(x["months"][(year - start.year) * 12 + 12 - start.month] / 100 - b)
            <= 0.00501,
            uid,
        )
        x["years"].append([year, gain, ret, drop, b])
    for uid, (start, x, _, _) in by_id.items():
        require(
            len(x["months"]) == (END.year - start.year) * 12 + 13 - start.month, uid
        )
        require(len(x["years"]) == END.year - start.year + 1, uid)
        same(x["years"][-1][-1], x["ending"])


def parse(base=BASE):
    groups, by_id = paths(base)
    periods(base, by_id)
    seen = set()
    for row in read(base / "退出差额.csv"):
        key_a = key(row)
        g = groups[key_a]
        label, ref = row["rule"], row["reference"]
        a, b = g[label], g[ref]
        pair = (key_a, label + ref)
        require(pair not in seen and pair[1] in {"AO", "NO", "AN"}, pair)
        seen.add(pair)
        require(int(row["id"]) == a["id"] and int(row["ref_id"]) == b["id"], pair)
        for c, f in [
            ("cny", "ending"),
            ("points", "net_pct"),
            ("delta_dd", "dd_pct"),
            ("off_profit", "off_ending"),
            ("off_points", "off_pct"),
            *[
                (k, k)
                for k in [
                    "off_dd",
                    "off_closed",
                    "off_open",
                    "btc_adds",
                    "fees",
                    "funding",
                    "BTC01",
                    "CM01",
                    "US01",
                ]
            ],
        ]:
            same(float(row[c]), a[f] - b[f])
    require(len(seen) == 1536, "Missing comparison")
    return groups


def render(base=BASE):
    data = json.dumps(
        parse(base), allow_nan=False, separators=(",", ":"), sort_keys=True
    )
    source = TEMPLATE.read_text(encoding="utf8")
    require(source.count("__ARCHIVE77__") == 1 and "<" not in data, "Invalid page data")
    return source.replace("__ARCHIVE77__", data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    target = BASE / PAGE
    content = render()
    if args.check:
        require(content == target.read_text(encoding="utf8"), "Report is stale")
    else:
        target.write_text(content, encoding="utf8")
    print("512 groups, 1536 accounts, 7680 years, 87168 month ends")
