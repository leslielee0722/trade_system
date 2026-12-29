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
    / "交易思路/回测报告/2026-12-29-成交时点与资金占用"
)
TEMPLATE = Path(__file__).with_name("execution711.html")
PAGE = "双池成交时点.html"
STARTS = ("2017-01-01", "2022-03-01", "2023-12-25", "2026-01-01")
END = date(2026, 12, 25)
KEY = ["source", "start", "cost", "cn", "fx"]
DIM = (
    ("okx", "binance"),
    STARTS,
    "12",
    ("O", "D"),
    ("fixed", "daily"),
)
COMMON = ("U", "O", "N", "F", "UT", "OT", "NT", "FT", "Z", "L", "ZB", "LB", "W", "WB")
TIMES = ("C0", "C5", "C15", "T5", "T15")
PLANS = COMMON + ("M", "MB") + tuple(p + q for p in TIMES for q in ("", "B"))
PAIRS = {
    (a + t, b + t)
    for a, b in (("U", "O"), ("F", "O"), ("N", "O"), ("F", "U"), ("N", "U"))
    for t in ("", "T")
}
PAIRS.update(
    {
        ("U", "Z"),
        ("O", "ZB"),
        ("Z", "ZB"),
        ("U", "ZB"),
        ("L", "U"),
        ("L", "Z"),
        ("LB", "O"),
        ("LB", "ZB"),
        ("M", "U"),
        ("MB", "O"),
        ("M", "MB"),
    }
)
PAIRS.update(
    {
        (a + t, b + t)
        for a, b in [(v, "W") for v in TIMES] + [("C5", "T5"), ("C15", "T15")]
        for t in ("", "B")
    }
)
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
    "cn_closed",
    "cn_dd",
]
OFF = [
    "off_vol",
    "off_dd",
    "off_ending",
    "off_pct",
    "off_closed",
    "off_open",
    "btc_adds",
    "fees",
    "funding",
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
        require(0 <= x["cn_dd"] < 100 and x["fees"] >= 0, uid)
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
        if p in ("O", "OT") or p.endswith("B"):
            same(x["US01"], 0)
        if p in ("Z", "ZB"):
            same(x["CM01"], 0)
        for f in ("btc_adds",):
            require(x[f] >= 0 and x[f].is_integer(), uid)
        x.update(id=uid, trough=row["trough"], months=[], years=[])
        by_id[uid] = (start, x, k, p)
        g[p] = x
    require(set(groups) == {"/".join(d) for d in product(*DIM)}, "Dimensions")
    require(set(by_id) == set(range(1, 1473)), "Missing portfolio")
    for k, g in groups.items():
        src, start, cost, cn, fx = k.split("/")
        require(
            set(g) == set(COMMON if (src == "okx" and start in STARTS[:2]) else PLANS),
            k,
        )
        for p, x in g.items():
            for f in ("cn_ending", "cn_closed", "cn_dd"):
                same(x[f], groups[f"okx/{start}/{cost}/{cn}/fixed"]["U"][f])
            for f in ("cash", "spot_start", "spot_end"):
                same(x[f], groups[f"okx/{start}/1/O/{fx}"]["W"][f])
            for f in OFF:
                same(x[f], groups[f"{src}/{start}/{cost}/O/fixed"][p][f])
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
        == "1f0d2d838d7a76ef774f189d7a54e182b4c6e8884b1732fc881026fef0685559",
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
    require(len(seen) == 1968, "Missing comparison")


def scoped(row):
    return "/".join(row[k] for k in KEY[:3])


def margin(x):
    u, o, z, b = x
    return {
        "total": u - b,
        "us_only": z - b,
        "us_last": u - o,
        "cm_only": o - b,
        "cm_last": u - z,
        "interaction": u - o - z + b,
        "us_avg": (u - o + z - b) / 2,
        "cm_avg": (u - z + o - b) / 2,
    }


def attribution(base, groups):
    yearly = {}
    for row in read(base / "年度边际.csv"):
        k = scoped(row)
        ys = yearly.setdefault(k, [])
        year = int(row["year"])
        require(year == int(row["start"][:4]) + len(ys) and year <= END.year, k)
        v = numbers(row, margin((0, 0, 0, 0)))
        for f, val in margin((v["total"], v["cm_only"], v["us_only"], 0)).items():
            same(v[f], val)
        ys.append(v)
    out = {}
    for row in read(base / "平均边际.csv"):
        k = scoped(row)
        g = groups[k + "/O/fixed"]
        require(
            k not in out
            and k in yearly
            and len(yearly[k]) == END.year - int(row["start"][:4]) + 1,
            k,
        )
        v = numbers(row, [name for name in row if name not in KEY[:3]])
        for suffix, field in (
            ("", "off_ending"),
            ("_closed", "off_closed"),
            ("_open", "off_open"),
        ):
            for f, value in margin(
                [g[p][field] for p in ("U", "O", "Z", "ZB")]
            ).items():
                if suffix and f in ("us_only", "cm_only"):
                    continue
                same(v[f + suffix], value)
                if not suffix:
                    series = [s[f] for s in yearly[k]]
                    same(sum(series), value)
                    if f not in ("us_only", "cm_only"):
                        same(v[f + "_last_year"], series[-1])
                        same(v[f + "_ex_last"], value - series[-1])
                        same(v[f + "_ex_best"], value - max(series))
        for left, right in (
            ("U", "O"),
            ("N", "O"),
            ("F", "O"),
            ("U", "Z"),
            ("O", "ZB"),
        ):
            for field in ("BTC01", "CM01", "US01", "net"):
                name = field if field != "net" else "off_ending"
                same(
                    v[left + "_" + right + "_" + field], g[left][name] - g[right][name]
                )
        out[k] = v
    require(len(yearly) == len(out) == 16, "Missing attribution")
    return out


def minute(base, groups):
    result = {}
    for row in read(base / "逐分分项.csv"):
        k = scoped(row)
        g = groups[k + "/O/fixed"]
        arm = row["arm"]
        plan, ref = ("M", "U") if arm == "BCU" else ("MB", "O")
        t = result.setdefault(k, {})
        require(arm in ("BCU", "BC") and arm not in t and plan in g, k)
        v = numbers(
            row,
            (
                "profit",
                "realized",
                "dd_pct",
                "price_part",
                "btc_other",
                "btc",
                "commodity",
                "stock",
                "count",
                "full",
                "pieces",
                "fill_fraction",
            ),
        )
        for out, f in (
            ("profit", "off_ending"),
            ("realized", "off_closed"),
            ("dd_pct", "off_dd"),
            ("btc", "BTC01"),
            ("commodity", "CM01"),
            ("stock", "US01"),
        ):
            same(v[out], g[plan][f] - g[ref][f])
        same(v["price_part"] + v["btc_other"], v["btc"])
        same(v["count"], g[plan]["btc_adds"])
        require(
            all(v[c].is_integer() for c in ("full", "count", "pieces"))
            and 0 <= v["full"] <= v["count"] <= v["pieces"] <= v["count"] * 5
            and 0 < v["fill_fraction"] <= 1,
            k,
        )
        t[arm] = v
    for row in read(base / "逐分缺口.csv"):
        k = scoped(row)
        g = groups[k + "/O/fixed"]
        t = result.setdefault(k, {})
        a = row["arm"]
        require(
            a not in t and "M" not in g and row["reason"] == "unverified_turnover", k
        )
        d = date.fromisoformat(row["date"])
        require(
            date.fromisoformat(row["start"])
            <= date.fromisoformat(row["origin"])
            <= d
            <= END,
            k,
        )
        t[a] = {"gap": d.isoformat()}
    require(
        len(result) == 16 and all(set(t) == {"BC", "BCU"} for t in result.values()),
        "Minute paths",
    )
    return result


def ashare(base, groups):
    data = {}
    for r in read(base / "沪深跳空.csv"):
        if r["window"] == "fit":
            continue
        s = r["start"] + "/" + r["cost"]
        require(s not in data, s)
        x = numbers(
            r,
            ("profit", "closed", "dd_pct", "O_attempts", "O_same_open", "D_same_open"),
        )
        for f, field in (
            ("profit", "cn_ending"),
            ("closed", "cn_closed"),
            ("dd_pct", "cn_dd"),
        ):
            values = []
            for mode in ("O", "D"):
                v = groups["okx/" + s + "/" + mode + "/fixed"]["U"][field]
                same(
                    float(r[mode + "_" + f]),
                    v - (200000 if field == "cn_ending" else 0),
                )
                values.append(v)
            same(values[1] - values[0], x[f])
        require(x["D_same_open"] == 0 and 0 <= x["O_same_open"] <= x["O_attempts"], s)
        data[s] = x
    require(len(data) == 8, "CN comparisons")
    return data


def parse(base=BASE):
    data, ids = paths(base)
    periods(base, ids)
    comparisons(base, data)
    return {
        "data": data,
        "margin": attribution(base, data),
        "minute": minute(base, data),
        "ashare": ashare(base, data),
    }


def render(base=BASE):
    data = json.dumps(
        parse(base), allow_nan=False, separators=(",", ":"), sort_keys=True
    )
    source = TEMPLATE.read_text(encoding="utf8")
    require(
        source.count("__ARCHIVE711__") == 1 and "<" not in data, "Invalid page data"
    )
    return source.replace("__ARCHIVE711__", data)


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
    print("64 groups, 1472 portfolios, 1968 pairs, 6880 years, 77344 month ends")
