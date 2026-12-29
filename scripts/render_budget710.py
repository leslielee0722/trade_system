"""Validate and render a portable, read-only comparison from published aggregates."""

from __future__ import annotations

import argparse
import calendar
import csv
import json
from datetime import date
from hashlib import sha256
from itertools import product
from math import isclose, isfinite
from pathlib import Path

BASE = (
    Path(__file__).resolve().parents[1]
    / "交易思路/回测报告/2026-12-29-首级预算与成交步长"
)
TEMPLATE = Path(__file__).with_name("budget710.html")
PAGE = "双池首级预算.html"
STARTS = ("2017-01-01", "2022-03-01", "2023-12-25", "2026-01-01")
END = date(2026, 12, 25)
KEY = ["source", "start", "cost", "cn", "fx"]
DIM = (
    ("okx", "binance"),
    STARTS,
    "12",
    ("strict", "mix", "dividend", "R"),
    ("fixed", "daily"),
)
PLANS = ("W", "A", "H", "R", "VA", "D", "DA", "DR", "P", "E", "BC", "BCX")
PAIRS = {(x, "W") for x in PLANS if x != "W"} | {
    ("H", "A"),
    ("BCX", "BC"),
    ("DA", "A"),
    ("DR", "R"),
    ("DA", "D"),
    ("DR", "D"),
}
CURRENCY = [
    "cash",
    "ending",
    "net_pct",
    "annual_pct",
    "dd_pct",
    "vol",
    "spot_start",
    "spot_end",
    "cash_fx",
    "cn_ending",
]
OFF = [
    "off_vol",
    "off_dd",
    "off_ending",
    "off_pct",
    "off_closed",
    "off_open",
    "reserve",
    "btc_adds",
    "fees",
    "funding",
    "estimated_events",
    "halt",
    "BTC01",
    "CM01",
    "US01",
]
FIELDS = CURRENCY + OFF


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


def numbers(row, fields):
    x = {f: float(row[f]) for f in fields}
    require(all(map(isfinite, x.values())), fields)
    return x


def paths(base):
    groups, by_id = {}, {}
    for row in read(base / "总权益.csv"):
        k, uid, p = key(row), int(row["id"]), row["plan"]
        g = groups.setdefault(k, {})
        require(uid not in by_id and p in PLANS and p not in g, k)
        x = numbers(row, FIELDS)
        start = date.fromisoformat(row["start"])
        days = (END - start).days + 1
        require(
            days == int(row["days"])
            and start <= date.fromisoformat(row["trough"]) <= END,
            uid,
        )
        require(
            min(
                x[i]
                for i in (
                    "cash",
                    "ending",
                    "cn_ending",
                    "spot_start",
                    "spot_end",
                    "off_ending",
                    "vol",
                    "off_vol",
                )
            )
            > 0,
            uid,
        )
        require(
            0 <= x["dd_pct"] < 100 and 0 <= x["off_dd"] < 100 and x["halt"] in (0, 1),
            uid,
        )
        same(x["reserve"], 1142.578125 if p == "VA" else 0)
        same(x["cash"], 200000 + 65000 * x["spot_start"])
        same(x["ending"], x["cn_ending"] + x["off_ending"] * x["spot_end"])
        same(x["cash_fx"], (x["spot_end"] - x["spot_start"]) * 65000)
        same(x["off_ending"], 65000 + x["off_closed"] + x["off_open"])
        same(x["off_ending"] - 65000, x["BTC01"] + x["CM01"] + x["US01"])
        same(x["off_pct"], 100 * (x["off_ending"] / 65000 - 1))
        same(x["net_pct"], 100 * (x["ending"] / x["cash"] - 1))
        same(x["annual_pct"], 100 * ((x["ending"] / x["cash"]) ** (365.25 / days) - 1))
        if row["fx"] == "fixed":
            same(x["spot_start"], 7.2)
            same(x["spot_end"], 7.2)
        if p == "BC":
            same(x["US01"], 0)
        for f in ("estimated_events", "btc_adds"):
            require(x[f] >= 0 and x[f].is_integer(), uid)
        x.update(id=uid, trough=row["trough"], months=[], years=[])
        by_id[uid] = (start, x, k, p)
        g[p] = x
    require(set(groups) == {"/".join(d) for d in product(*DIM)}, "Dimensions")
    require(set(by_id) == set(range(1, 1537)), "Missing portfolio")
    for k, g in groups.items():
        require(set(g) == set(PLANS), k)
        src, start, cost, cn, fx = k.split("/")
        for p, x in g.items():
            same(
                x["cn_ending"],
                groups[f"okx/{start}/{cost}/{cn}/fixed"]["W"]["cn_ending"],
            )
            for f in ("cash", "spot_start", "spot_end"):
                same(x[f], groups[f"okx/{start}/1/mix/{fx}"]["W"][f])
            for f in OFF:
                same(x[f], groups[f"{src}/{start}/{cost}/mix/fixed"][p][f])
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
        # The complete daily path must contain every month-end peak and loss.
        # Allow for rounding to the nearest cent in either direction.
        peak = x["cash"]
        for cents in x["months"]:
            value = cents / 100
            peak = max(peak, value)
            require(value + 0.011 >= peak * (1 - x["dd_pct"] / 100), uid)
    # An altered intermediate month may pass both year-end and drawdown checks.
    # Pin all displayed cents to the audited daily archive, ignoring CRLF.
    raw = (base / "月末估值.csv").read_bytes().replace(b"\r\n", b"\n")
    require(
        sha256(raw).hexdigest()
        == "262081f15c21050a4b83bec5043870ecdc06edc24c0e0c8bc59c6052ecda2c22",
        "Monthly series changed",
    )


def comparisons(base, groups):
    seen = set()
    for row in read(base / "方案差额.csv"):
        k, p, q = key(row), row["plan"], row["base"]
        pair = k, p, q
        require(pair not in seen and (p, q) in PAIRS, pair)
        seen.add(pair)
        a, b = groups[k][p], groups[k][q]
        require((int(row["id"]), int(row["base_id"])) == (a["id"], b["id"]), pair)
        for field in [
            "ending",
            "net_pct",
            "annual_pct",
            "dd_pct",
            "vol",
            "off_ending",
            "off_vol",
            "off_dd",
            "off_closed",
            "off_open",
            "fees",
            "funding",
            "btc_adds",
            "BTC01",
            "CM01",
            "US01",
        ]:
            same(float(row[field]), a[field] - b[field])
    require(len(seen) == 2176, "Missing comparison")


def scoped(row):
    return "/".join(row[k] for k in KEY[:3])


def hourly(base, groups):
    out = {}
    for row in read(base / "风险对照.csv"):
        k, p = scoped(row), row["version"]
        t = out.setdefault(k, {})
        require(p in {"A", "W"} and p not in t, k)
        x = numbers(
            row,
            (
                "day_dd",
                "hour_dd",
                "price_stress_dd",
                "mark_stress_dd",
                "risk8_any_hours",
                "queue_max",
            ),
        )
        require(min(x.values()) >= 0 and x["hour_dd"] + 1e-6 >= x["day_dd"], k)
        same(x["day_dd"], groups[k + "/mix/fixed"][p]["off_dd"])
        require(
            x["risk8_any_hours"].is_integer()
            and x["risk8_any_hours"]
            <= 24 * ((END - date.fromisoformat(row["start"])).days + 1),
            k,
        )
        t[p] = x
    require(
        len(out) == 16 and all(set(t) == {"W", "A"} for t in out.values()), "Risk pairs"
    )
    return out


def evidence(base, groups):
    checks = {}
    for file, p, field, signal in [
        ("首级差额", "A", "version", "A"),
        ("保护复验", "H", "pair", "H-W"),
        ("首级差额", "R", "version", "R"),
    ]:
        for row in read(base / (file + ".csv")):
            if (
                row["arm"] != "BCU"
                or row[field] != signal
                or row["start"] not in STARTS
            ):
                continue
            k = scoped(row)
            g = groups[k + "/mix/fixed"]
            v = checks.setdefault(k, {})
            require(p not in v, k)
            for a, b in (
                ("profit", "off_ending"),
                ("realized", "off_closed"),
                ("open_net", "off_open"),
                ("dd_pct", "off_dd"),
            ):
                same(float(row[a]), g[p][b] - g["W"][b])
            v[p] = numbers(row, ("minimum", "minimum_closed")) if p != "R" else {}
    for row in read(base / "步长影响.csv"):
        if row["arm"] != "BCU" or row["start"] not in STARTS:
            continue
        k, old = scoped(row), row["version"]
        p = {"W": "D", "A": "DA", "R": "DR"}[old]
        g = groups[k + "/mix/fixed"]
        require(p not in checks[k], k)
        x = numbers(row, ["profit", "realized", "tick_changes", "max_daily_gap"])
        same(x["profit"], g[p]["off_ending"] - g[old]["off_ending"])
        same(x["realized"], g[p]["off_closed"] - g[old]["off_closed"])
        require(
            x["tick_changes"].is_integer()
            and x["tick_changes"] >= 0
            and x["max_daily_gap"] >= 0,
            k,
        )
        x["first_tick"] = (
            date.fromisoformat(row["first_tick"]).isoformat()
            if row["first_tick"]
            else ""
        )
        require(bool(x["first_tick"]) == bool(x["tick_changes"]), k)
        checks[k][p] = x
    require(
        len(checks) == 16
        and all(set(g) == {"A", "H", "R", "D", "DA", "DR"} for g in checks.values()),
        "Missing checks",
    )
    return checks


def training(base):
    training = {}
    for file, p, field, signal in [
        ("训练差额", "A", "version", "A"),
        ("保护训练", "H", "pair", "H-W"),
        ("训练差额", "R", "version", "R"),
    ]:
        for row in read(base / (file + ".csv")):
            if row["start"] != "2012-01-01" or row[field] != signal:
                continue
            k = row["arm"] + "/" + row["cost"]
            t = training.setdefault(k, {})
            require(p not in t, k)
            x = numbers(row, ["profit", "realized", "dd_pct", "open_net"])
            same(x["profit"], x["realized"] + x["open_net"])
            if p != "R":
                require(min(x["profit"], x["realized"]) <= 0, "Training status changed")
            t[p] = x
    require(
        set(training) == {"BC/1", "BC/2", "BCU/1", "BCU/2"}
        and all(set(t) == {"A", "H", "R"} for t in training.values()),
        "Training pairs",
    )
    return training


def frictions(base, groups):
    paths = {}
    for row in read(base / "延迟复验.csv"):
        if row["arm"] != "BCU":
            continue
        k, p = scoped(row), row["pair"]
        v = paths.setdefault(k, {})
        require(p not in v, k)
        x = numbers(row, ("profit", "realized", "open_net", "dd_pct"))
        same(x["profit"], x["realized"] + x["open_net"])
        v[p] = x
    for row in read(base / "报价影响.csv"):
        if row["arm"] != "BCU" or row["version"] != "W" or row["start"] not in STARTS:
            continue
        k, p = scoped(row), row["method"]
        require(p not in paths[k], k)
        x = numbers(row, ("profit", "realized", "open_net", "direct", "rest"))
        same(x["profit"], x["realized"] + x["open_net"])
        same(x["profit"], x["direct"] + x["rest"])
        paths[k][p] = x
    require(len(paths) == 16, "Incomplete friction analysis")
    for k, v in paths.items():
        require(set(v) == {"A1-W1", "A2-A1", "W2-W1", "A2-W2", "F", "T"}, k)
        g = groups[k + "/mix/fixed"]
        for f in v["F"]:
            same(v["F"][f], v["T"][f])
        for f, field in (
            ("profit", "off_ending"),
            ("realized", "off_closed"),
            ("open_net", "off_open"),
            ("dd_pct", "off_dd"),
        ):
            same(v["A1-W1"][f], g["A"][field] - g["W"][field])
            same(v["A2-W2"][f], v["A1-W1"][f] + v["A2-A1"][f] - v["W2-W1"][f])
    return paths


def parse(base=BASE):
    data, ids = paths(base)
    periods(base, ids)
    comparisons(base, data)
    return {
        "data": data,
        "hourly": hourly(base, data),
        "checks": evidence(base, data),
        "training": training(base),
        "frictions": frictions(base, data),
    }


def render(base=BASE):
    data = json.dumps(
        parse(base), allow_nan=False, separators=(",", ":"), sort_keys=True
    )
    source = TEMPLATE.read_text(encoding="utf8")
    require(
        source.count("__ARCHIVE710__") == 1 and "<" not in data, "Invalid page data"
    )
    return source.replace("__ARCHIVE710__", data)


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
    print("128 groups, 1536 portfolios, 2176 pairs, 7680 years, 87168 month ends")
