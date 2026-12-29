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
    / "交易思路/回测报告/2026-12-29-首仓与商品前向对照"
)
TEMPLATE = Path(__file__).with_name("comparison78.html")
PAGE = "双池联合对照.html"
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
    "trims",
    "cm_opens",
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
    for row in read(base / "组合权益.csv"):
        uid = int(row["id"])
        group = groups.setdefault(key(row), {})
        name = row["plan"]
        require(
            uid not in by_id and name not in group and name in {"OC", "HC", "OM", "HM"},
            uid,
        )
        x = {k: float(row[k]) for k in FIELDS}
        require(all(map(isfinite, x.values())), uid)
        require(
            all(
                x[k] >= 0 and x[k].is_integer()
                for k in ("trims", "cm_opens", "fills", "btc_adds", "estimated_events")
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
        if name[0] == "O":
            same(x["trims"], 0)
        x.update(id=uid, trough=row["trough"], months=[], years=[])
        by_id[uid] = (start, x, key(row), name)
        group[name] = x
    require(set(groups) == {"/".join(c) for c in product(*DIM)}, "Missing group")
    require(set(by_id) == set(range(1, 1537)), "Missing path")
    for k, g in groups.items():
        require(
            set(g)
            == ({"OC", "OM", "HC", "HM"} if k.split("/")[2] == "W" else {"OC", "OM"}),
            k,
        )
        for r in g.values():
            for field in ("cash", "cn_ending", "spot_start", "spot_end"):
                same(r[field], g["OC"][field])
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
        == "a2bd1e8ac47f01dddc65a5c24e95116a3dd068dd53b9d3ce2c712330a70701d5",
        "Monthly series changed",
    )


def validate_pairs(base, groups):
    seen = set()
    for row in read(base / "成对分解.csv"):
        k = key(row)
        g = groups[k]
        label = "HM" if "HM" in g else "OM"
        require(k not in seen and row["compare"] == label, k)
        seen.add(k)
        a, b = g[label], g["OC"]
        require(int(row["id"]) == a["id"] and int(row["ref_id"]) == b["id"], k)
        for c, f in [
            ("cny", "ending"),
            ("points", "net_pct"),
            ("dd_delta", "dd_pct"),
            ("btc_change", "BTC01"),
            ("commodity", "CM01"),
            ("us", "US01"),
            ("closed", "off_closed"),
            ("remaining", "off_open"),
        ]:
            same(float(row[c]), a[f] - b[f])
        if label == "HM":
            h, m = g["HC"]["net_pct"] - b["net_pct"], g["OM"]["net_pct"] - b["net_pct"]
            same(float(row["half"]), h)
            same(float(row["monthly"]), m)
            same(float(row["interaction"]), a["net_pct"] - b["net_pct"] - h - m)
        else:
            require(not (row["half"] or row["monthly"] or row["interaction"]), k)
    require(seen == set(groups), "Missing comparison")


def offshore(row):
    return "/".join(row[k] for k in KEY[:6])


def numbers(row, fields):
    out = {key: float(row[key]) for key in fields.split()}
    require(all(map(isfinite, out.values())), "Invalid stress value")
    return out


def read_stress(base, groups):
    stress = {}
    for r in read(base / "时间压力.csv"):
        if r["start"] not in STARTS:
            continue
        k = offshore(r)
        require(k not in stress and r["btc"] == "W", k)
        g = groups[k + "/mix/fixed"]
        a, b = g["HM"], g["OC"]
        x = numbers(
            r,
            "profit closed dd_delta in2026 p05 p50 p95 wins reps block relative up_90 n_90 worst_90 best_90 less90",
        )
        same(a["off_ending"] - b["off_ending"], x["profit"])
        same(a["off_closed"] - b["off_closed"], x["closed"])
        same(a["off_dd"] - b["off_dd"], x["dd_delta"])
        same((a["off_ending"] / b["off_ending"] - 1) * 100, x["relative"])
        same(float(r["pre2026"] or 0) + x["in2026"], x["profit"])
        require(
            x["p05"] <= x["p50"] <= x["p95"] and 0 <= x["wins"] <= x["reps"] == 2000, k
        )
        require(x["block"] == 90 and 0 <= x["up_90"] <= x["n_90"], k)
        for name in ("best", "worst"):
            lo, hi = [date.fromisoformat(r[name + "_" + v]) for v in ("from", "to")]
            require(
                date.fromisoformat(r["start"]) <= lo <= hi <= END
                and (hi - lo).days == 89,
                k,
            )
            x[name + "_from"], x[name + "_to"] = lo.isoformat(), hi.isoformat()
        if r["mode"] == "normal":
            x.update(numbers(r, "after_drop drop_cl drop_dd drop_ok"))
        else:
            require(not r["after_drop"], k)
        stress[k] = x
    require(len(stress) == 64, "Missing stress tests")
    intraday = {}
    for r in read(base / "境外盘中.csv"):
        k = offshore(dict(r, btc="W", mode="normal"))
        g = groups[k + "/mix/fixed"]
        plan = r["plan"]
        require(
            k in stress
            and plan in ("OC", "HM")
            and plan not in intraday.setdefault(k, {}),
            k,
        )
        x = numbers(
            r,
            "day_dd hour_dd price_stress_dd mark_stress_dd hour_risk queue_max funding",
        )
        same(x["day_dd"], g[plan]["off_dd"])
        same(x["funding"], g[plan]["funding"])
        require(x["day_dd"] <= x["hour_dd"] + 1e-8 and x["queue_max"] >= 0, k)
        intraday[k][plan] = x
    require(
        len(intraday) == 32 and all(len(v) == 2 for v in intraday.values()),
        "Missing hourly rows",
    )
    for k, v in intraday.items():
        stress[k]["hourly"] = v
    return stress


def parse(base=BASE):
    groups, by_id = paths(base)
    periods(base, by_id)
    validate_pairs(base, groups)
    return {"data": groups, "stress": read_stress(base, groups)}


def render(base=BASE):
    data = json.dumps(
        parse(base), allow_nan=False, separators=(",", ":"), sort_keys=True
    )
    source = TEMPLATE.read_text(encoding="utf8")
    require(source.count("__ARCHIVE78__") == 1 and "<" not in data, "Invalid page data")
    return source.replace("__ARCHIVE78__", data)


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
