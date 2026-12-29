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
    Path(__file__).resolve().parents[1] / "交易思路/回测报告/2026-12-29-滚仓与资金效率"
)
TEMPLATE = Path(__file__).with_name("rolling79.html")
PAGE = "双池滚仓归因.html"
STARTS = ("2017-01-01", "2022-03-01", "2023-12-25", "2026-01-01")
END = date(2026, 12, 25)
KEY = ["source", "start", "cost", "arm", "plan", "cn", "fx"]
DIM = (
    ("okx", "binance"),
    STARTS,
    "12",
    ("BC", "BCU"),
    ("OC", "HC", "OM", "HM"),
    ("strict", "mix", "dividend"),
    ("fixed", "daily"),
)
FIELDS = [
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
    "off_vol",
    "off_dd",
    "off_ending",
    "off_pct",
    "off_closed",
    "off_open",
    "flat",
    "mean_gross_pct",
    "max_live_pct",
    "share",
    "reserve",
    "btc_adds",
    "fees",
    "funding",
    "estimated_events",
    "active_dd",
    "halt",
    "BTC01",
    "US01",
    "CM01",
]
LAYER = ["initial", "first_add", "second_add", "firsts", "seconds", "trims"]
LEVELS = {"Z", "L", "W"}
RESERVE = {"V1", "V2"}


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
    groups, by_id = {}, {}
    for r in read(base / "总权益.csv"):
        k = key(r)
        g = groups.setdefault(k, {})
        tier = r["tier"]
        uid = int(r["id"])
        require(tier not in g and uid not in by_id, k)
        name = r["plan"]
        full = tier in LEVELS
        x = {f: float(r[f]) for f in FIELDS + (LAYER if full else [])}
        require(all(map(isfinite, x.values())), uid)
        start = date.fromisoformat(r["start"])
        days = (END - start).days + 1
        require(
            days == int(r["days"]) and start <= date.fromisoformat(r["trough"]) <= END,
            uid,
        )
        require(
            0 < x["share"] <= 1
            and x["reserve"] >= 0
            and x["cash"] > 0
            and x["ending"] > 0,
            uid,
        )
        require(
            0 <= x["dd_pct"] <= 100
            and 0 <= x["off_dd"] <= 100
            and min(x["vol"], x["off_vol"]) > 0,
            uid,
        )
        require(0 <= x["flat"] <= days and x["halt"] in (0, 1), uid)
        same(x["reserve"], (1 - x["share"]) * 65000)
        same(x["cash"], 200000 + 65000 * x["spot_start"])
        same(x["ending"], x["cn_ending"] + x["off_ending"] * x["spot_end"])
        same(x["cash_fx"], (x["spot_end"] - x["spot_start"]) * 65000)
        same(x["off_ending"], 65000 + x["off_closed"] + x["off_open"])
        same(x["off_ending"] - 65000, x["BTC01"] + x["CM01"] + x["US01"])
        same(x["off_pct"], 100 * (x["off_ending"] / 65000 - 1))
        same(x["net_pct"], 100 * (x["ending"] / x["cash"] - 1))
        same(x["annual_pct"], 100 * ((x["ending"] / x["cash"]) ** (365.25 / days) - 1))
        if r["fx"] == "fixed":
            same(x["spot_start"], 7.2)
            same(x["spot_end"], 7.2)
        if r["arm"] == "BC":
            same(x["US01"], 0)
        ints = ["btc_adds", "estimated_events", "flat"]
        if full:
            ints += ["firsts", "seconds", "trims"]
            require(x["seconds"] <= x["firsts"], uid)
            same(x["btc_adds"], x["firsts"] + x["seconds"])
            same(x["BTC01"], x["initial"] + x["first_add"] + x["second_add"])
            same(x["share"], 1)
            if name.startswith("O"):
                same(x["trims"], 0)
            if tier != "W":
                same(x["seconds"], 0)
                same(x["second_add"], 0)
            if tier == "Z":
                same(x["firsts"], 0)
                same(x["first_add"], 0)
        else:
            require(all(not r[col] for col in LAYER), uid)
        require(all(x[v] >= 0 and x[v].is_integer() for v in ints), uid)
        x.update(id=uid, trough=r["trough"], months=[], years=[])
        by_id[uid] = (start, x, k, tier)
        g[tier] = x
    require(
        set(groups) == {"/".join(c) for c in product(*DIM)}, "Incomplete dimensions"
    )
    require(set(by_id) == set(range(1, 2689)), "Missing portfolio")
    for k, g in groups.items():
        require(set(g) == (LEVELS | (RESERVE if k.split("/")[4] == "OC" else set())), k)
        for x in g.values():
            for col in ("cash", "cn_ending", "spot_start", "spot_end"):
                same(g["Z"][col], x[col])
        # Neither the domestic sleeve nor its reporting currency can change
        # a single offshore position, payment or cost. Check all six copies.
        prefix, cn, _ = k.rsplit("/", 2)
        for tier, x in g.items():
            original = groups[prefix + "/mix/fixed"][tier]
            for f in FIELDS[FIELDS.index("off_vol") :] + (
                LAYER if tier in LEVELS else []
            ):
                same(x[f], original[f])
            same(
                x["cn_ending"], groups[prefix + "/" + cn + "/fixed"][tier]["cn_ending"]
            )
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
        == "d3c805cafa0db99647086ba3a31ab59200cb55b87adadf295baebf749a957bec",
        "Monthly series changed",
    )


def comparisons(base, groups):
    seen = set()
    for row in read(base / "滚仓差额.csv"):
        k = key(row)
        a, b = row["tier"], row["ref"]
        pair = k, a, b
        require(
            pair not in seen
            and (a, b) in {("W", "L"), ("W", "Z"), ("L", "Z"), ("V2", "V1")},
            pair,
        )
        seen.add(pair)
        x, y = groups[k][a], groups[k][b]
        require((int(row["id"]), int(row["ref_id"])) == (x["id"], y["id"]), pair)
        for f, g in (
            ("cny", "ending"),
            ("points", "net_pct"),
            ("dd_delta", "dd_pct"),
            ("profit", "off_ending"),
            ("closed", "off_closed"),
            ("open", "off_open"),
            ("off_dd", "off_dd"),
            ("vol_delta", "off_vol"),
            ("BTC01", "BTC01"),
            ("CM01", "CM01"),
            ("US01", "US01"),
        ):
            same(float(row[f]), x[g] - y[g])
        if a in LEVELS:
            for field in LAYER[:3]:
                same(float(row[field]), x[field] - y[field])
            direct = (x["first_add"] if b == "Z" else 0) + x["second_add"]
            same(float(row["direct"]), direct)
            same(float(row["rest"]), float(row["profit"]) - direct)
        else:
            require(not any(row[v] for v in [*LAYER[:3], "direct", "rest"]), k)
    require(len(seen) == 2496, "Missing pairs")


def hourly(base, groups):
    out = {}
    for row in read(base / "持仓波动.csv"):
        t = row["plan"]
        if t not in LEVELS | RESERVE:
            continue
        k = "/".join(row[n] for n in KEY[:4])
        g = out.setdefault(k, {})
        require(t not in g, k)
        ref = groups[k + "/OC/mix/fixed"][t]
        x = {
            f: float(row[f])
            for f in (
                "day_dd",
                "hour_dd",
                "price_stress_dd",
                "mark_stress_dd",
                "queue_max",
            )
        }
        require(all(isfinite(v) and v >= 0 for v in x.values()), k)
        same(x["day_dd"], ref["off_dd"])
        require(x["hour_dd"] + 1e-6 >= x["day_dd"], k)
        g[t] = x
    require(
        len(out) == 32 and all(set(a) == LEVELS | RESERVE for a in out.values()),
        "Missing risk test",
    )
    return out


def concentration(base, groups):
    # These scenarios isolate one second-tier action, then replay both accounts.
    # Only BCU was tested. Changing the domestic book or FX does not affect USDT.
    out = {}
    for v, start, fee in product(*DIM[:3]):
        k = f"{v}/{start}/{fee}"
        ref, trial = (groups[k + f"/BCU/{p}/mix/fixed"] for p in ("OC", "HM"))
        obj = {"OC": {}, "HM": {}}
        for suffix, field in (("", "off_ending"), ("_closed", "off_closed")):
            for plan, book in (("OC", ref), ("HM", trial)):
                obj[plan]["baseline" + suffix] = book["W"][field] - book["L"][field]
            obj["full" + suffix] = trial["W"][field] - ref["W"][field]
            obj["one" + suffix] = trial["L"][field] - ref["L"][field]
            obj["base" + suffix] = obj["full" + suffix] - obj["one" + suffix]
        out[k] = obj

    def account(r):
        return out["/".join(r[k] for k in KEY[:3])]

    def number(row, field):
        val = float(row[field])
        require(isfinite(val), field)
        return val

    for row in read(base / "账户撤销.csv"):
        plan, kind = row["plan"], row["kind"]
        obj = account(row)[plan]
        require(kind in {"cycle", "year"} and kind not in obj, row["start"])
        for label in ("baseline", "baseline_closed"):
            same(number(row, label), obj[label])
        obj[kind] = [number(row, f) for f in ("min_profit", "min_realized")]
        same(obj[kind][0], obj["baseline"] - number(row, "impact"))
    for row in read(base / "逐轮变化.csv"):
        obj = account(row)
        kind, name = row["kind"], row["scenario"]
        require(kind in ("cycle", "year"), name)
        values = obj.setdefault(kind, {})
        require(name not in values, name)
        data = {}
        for suffix in ("", "_closed"):
            for label in ("base", "full", "one"):
                f = label + suffix
                same(number(row, f), obj[f])
            for label in ("remaining", "partial"):
                f = label + suffix
                data[f] = number(row, f)
            same(
                data["remaining" + suffix],
                data["partial" + suffix] - obj["one" + suffix],
            )
            same(
                obj["base" + suffix] - data["remaining" + suffix],
                number(row, "impact" + suffix),
            )
        same(number(row, "impact"), number(row, "direct") + number(row, "residual"))
        same(number(row, "impact"), sum(number(row, f) for f in ("btc", "cm", "us")))
        values[name] = data
    for row in read(base / "信号撤销.csv"):
        obj, kind = account(row), row["kind"]
        vals = obj.pop(kind)
        require(len(vals) == int(row["scenarios"]), kind)
        for field, label in (("base", "baseline"), ("base_closed", "baseline_closed")):
            same(obj[field], number(row, label))
        for col, field in (
            ("min_profit", "remaining"),
            ("min_realized", "remaining_closed"),
            ("min_partial", "partial"),
            ("min_partial_closed", "partial_closed"),
        ):
            same(number(row, col), min(v[field] for v in vals.values()))
        if kind == "cycle":
            obj["august"] = vals["2026-08-20L"]
        obj["min_" + kind] = number(row, "min_profit")
    for obj in out.values():
        require(
            all({"cycle", "year"} <= obj[p].keys() for p in ("OC", "HM")),
            "Missing account deletion",
        )
        require(
            {"august", "min_cycle", "min_year"} <= obj.keys(), "Missing signal deletion"
        )
    return out


def parse(base=BASE):
    data, ids = paths(base)
    periods(base, ids)
    comparisons(base, data)
    return {
        "data": data,
        "hourly": hourly(base, data),
        "concentration": concentration(base, data),
    }


def render(base=BASE):
    data = json.dumps(
        parse(base), allow_nan=False, separators=(",", ":"), sort_keys=True
    )
    source = TEMPLATE.read_text(encoding="utf8")
    require(source.count("__ARCHIVE79__") == 1 and "<" not in data, "Invalid page data")
    return source.replace("__ARCHIVE79__", data)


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
    print("768 groups, 2688 portfolios, 2496 pairs, 13440 years, 152544 month ends")
