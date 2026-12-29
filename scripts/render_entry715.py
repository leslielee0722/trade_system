"""Validate paired replays and package an offline, self-contained comparison."""

from __future__ import annotations

import argparse
import calendar
import csv
import json
from datetime import date, timedelta
from itertools import product
from math import isclose, isfinite
from pathlib import Path
from statistics import median

BASE = (
    Path(__file__).resolve().parents[1]
    / "交易思路/回测报告/2026-12-29-滚仓与首仓敏感性"
)
PREV = BASE.parent / "2026-12-29-跨场所与滚仓稳定性"
TEMPLATE = Path(__file__).with_name("entry715.html")
PAGE = "滚仓与首仓敏感性.html"
STARTS = ("2017-01-01", "2022-03-01", "2023-12-25", "2026-01-01")
END = "2026-12-25"
VENUES = ("okx", "binance", "bybit", "bingx")
ARMS = ("B", "BC", "BCU")
PLANS = ("Z", "L", "W", "K")
PAIRS = ("W-L", "L-Z", "W-Z", "K-W", "K-L")
GAPS = {
    (v, d, a, c)
    for v, d, a, c in product(
        VENUES, ("2022-03-01", "2025-05-01", "2026-01-01"), ARMS, "12"
    )
    if (a == "B" or v in VENUES[:2]) and (v != "bingx" or d != "2022-03-01")
}
LEVELS = {"Z": 0, "L": 1, "W": 2, "K": 2}
MARKETS = ("BTC01", "CM01", "US01")
SEED = 65000.0
BASE_CNY = 668000.0
EPS = 1e-6
FX = 7.2


def require(test, context):
    if not test:
        raise ValueError(str(context))


def same(a, b):
    require(isclose(a, b, abs_tol=1e-5, rel_tol=1e-12), (a, b))


def value(x):
    y = float(x)
    require(isfinite(y), "Invalid amount")
    return y


def read(home, table):
    with (home / (table + ".csv")).open(encoding="utf-8", newline="") as f:
        yield from csv.DictReader(f)


def fields(row, names):
    return {k: value(row[k]) for k in names}


def packed(d):
    return {k: round(v, 6) if isinstance(v, float) else v for k, v in d.items()}


def day(x):
    dt = date.fromisoformat(x)
    require(dt.isoformat() == x, x)
    return dt


def span(start):
    return (day(END) - day(start)).days + 1


def gapkey(r):
    k = (r["source"], r["start"], r["arm"], r["cost"])
    require(k in GAPS, k)
    return "/".join(k)


def gap_data(base):
    out = {"/".join(k): {"rows": {}, "pairs": {}, "nav": []} for k in sorted(GAPS)}
    for r in read(base, "原账账户"):
        g = out[gapkey(r)]
        p = r["plan"]
        require(
            p in PLANS
            and p not in g["rows"]
            and int(r["days"]) == span(r["start"])
            and r["end"] == END,
            p,
        )
        t = fields(
            r,
            (
                "profit",
                "ending",
                "realized",
                "open_net",
                "dd_pct",
                "net_pct",
                "fees",
                "funding",
                "btc_adds",
                "second",
                "cycles",
                *MARKETS,
            ),
        )
        same(t["ending"], SEED + t["profit"])
        same(t["net_pct"], 100 * t["profit"] / SEED)
        same(t["profit"], sum(t[m] for m in MARKETS))
        same(t["profit"], t["realized"] + t["open_net"])
        require(
            0 <= t["dd_pct"] < 100
            and t["fees"] >= 0
            and r["halt"] == "False"
            and int(r["levels"]) == LEVELS[p],
            p,
        )
        require(
            0 <= 2 * t["second"] <= t["btc_adds"]
            and (p != "Z" or not t["btc_adds"])
            and (p != "L" or not t["second"]),
            p,
        )
        if r["arm"] != "BCU":
            same(t["US01"], 0)
        if r["arm"] == "B":
            same(t["CM01"], 0)
        g["rows"][p] = t
    for r in read(base, "原账日末"):
        batch = out[gapkey(r)]["nav"]
        require(
            (day(r["date"]) - day(r["start"])).days == len(batch),
            "Out-of-order BTC day",
        )
        batch.append([value(r[k]) for k in PLANS])
    for key, g in out.items():
        require(len(g["rows"]) == 4 and len(g["nav"]) == span(key.split("/")[1]), key)
        for i, k in enumerate(PLANS):
            dd = 0.0
            peak = SEED
            for d in g["nav"]:
                require(d[i] > 0, key)
                peak = max(peak, d[i])
                dd = max(dd, 100 * (1 - d[i] / peak))
            same(dd, g["rows"][k]["dd_pct"])
            same(g["nav"][-1][i], g["rows"][k]["ending"])
        g["nav"] = [[round(z, 4) for z in row] for row in g["nav"]]
    for r in read(base, "逐日漏单影响"):
        g = out[gapkey(r)]
        c = r["compare"]
        require(c in PAIRS and c not in g["pairs"], c)
        x, y = [g["rows"][p] for p in c.split("-")]
        s = fields(
            r,
            (
                "profit",
                "closed",
                "unfinished",
                "dd_pp",
                "n",
                "up",
                "both",
                "up_without_btc",
                "worst_amount",
                "median",
                "best_amount",
                "worst_closed",
                "reversed",
                "lag_days",
                "behind",
                *MARKETS,
            ),
        )
        for i, j in [
            ("profit", "profit"),
            ("closed", "realized"),
            ("unfinished", "open_net"),
            ("dd_pp", "dd_pct"),
            *((m, m) for m in MARKETS),
        ]:
            same(s[i], x[j] - y[j])
        g["pairs"][c] = {**s, "worst_origin": r["worst_origin"], "hits": []}
    for r in read(base, "漏单逐日"):
        k, c = gapkey(r), r["compare"]
        require(c in out[k]["pairs"], k)
        summary = out[k]["pairs"][c]
        row = fields(r, ("profit", "realized", "open_net", "dd_pct", "swing", *MARKETS))
        same(summary["profit"], value(r["base_net"]))
        same(summary["closed"], value(r["base_closed"]))
        same(row["profit"], summary["profit"] + row["swing"])
        same(row["profit"], row["realized"] + row["open_net"])
        same(row["profit"], sum(row[z] for z in MARKETS))
        day(r["origin"])
        require(
            r["start"] <= r["origin"] <= END
            and r["side"] in ("1", "-1")
            and r["alt_hit"] == r["ref_hit"] == "True",
            "Missing paired entry",
        )
        for x in ["alt_next", "ref_next"]:
            if r[x]:
                require(day(r["origin"]) < day(r[x]) <= day(END), x)
        require(r["both_next_day"] in ("True", "False"), "Reentry field")
        summary["hits"].append(
            [
                r["origin"],
                int(r["side"]),
                *(row[z] for z in ("profit", "realized", "dd_pct", *MARKETS)),
                r["alt_next"],
                r["ref_next"],
                r["both_next_day"] == "True",
            ]
        )
    total = 0
    for g in out.values():
        require(set(g["pairs"]) == set(PAIRS), "Missing comparison")
        stamps = None
        for s in g["pairs"].values():
            h = s["hits"]
            h.sort(key=lambda q: (q[0], q[1]))
            now = {(r[0], r[1]) for r in h}
            require(
                (stamps is None or stamps == now)
                and len(now) == len(h) == s["n"]
                and len(h) > 0,
                "Unpaired date or direction",
            )
            stamps = now
            x = [r[2] for r in h]
            same(min(x), s["worst_amount"])
            same(max(x), s["best_amount"])
            same(median(x), s["median"])
            same(min(r[3] for r in h), s["worst_closed"])
            require(
                s["worst_origin"] in {r[0] for r in h if abs(r[2] - min(x)) < EPS},
                "Worst origin",
            )
            require(
                s["up"] == sum(v > EPS for v in x)
                and s["both"] == sum(min(q[2:4]) > EPS for q in h),
                "Sign count mismatch",
            )
            require(
                s["up_without_btc"] == sum(q[2] > EPS and q[5] <= EPS for q in h),
                "Wrong attribution",
            )
            total += len(h)
            s["hits"] = [[*q[:2], *(round(v, 6) for v in q[2:8]), *q[8:]] for q in h]
        g["rows"] = {k: packed(v) for k, v in g["rows"].items()}
        g["pairs"] = {k: packed(v) for k, v in g["pairs"].items()}
    require(len(out) == 46 and total == 5150, "Missing date")
    return out


def month_days(start):
    d = day(start)
    while d <= day(END):
        d = min(d.replace(day=calendar.monthrange(d.year, d.month)[1]), day(END))
        yield d.isoformat()
        d += timedelta(days=1)


def portfolios(home, recent):
    keys = product(VENUES[:2], STARTS, ("BC", "BCU") if recent else ("ALL",), "12")
    out = {
        "/".join(k): {
            "rows": {},
            "pairs": {},
            "dates": list(month_days(k[1])),
            "nav": {},
        }
        for k in keys
    }
    ids = set()

    def group(r):
        key = "/".join(
            [r["source"], r["start"], r["arm"] if recent else "ALL", r["cost"]]
        )
        require(key in out and r["end"] == END, key)
        return out[key]

    metrics = (
        "net_pct",
        "dd_pct",
        "closed_cny",
        "open_cny",
        "cn_ending",
        "off_ending",
        "off_dd_pct",
        "cn_dd_pct",
        "cn_closed",
        "off_closed",
        "fees",
        "funding",
        *MARKETS,
    )
    for r in read(home, "总权益"):
        g = group(r)
        p = r["plan"]
        require(
            r["id"] not in ids
            and p not in g["rows"]
            and span(r["start"]) == int(r["days"]),
            p,
        )
        ids.add(r["id"])
        require(
            r["cn_halt"] in {"True", "False"} and r["off_halt"] in {"True", "False"}, p
        )
        same(value(r["initial"]), BASE_CNY)
        z = fields(r, (*metrics, "annual_pct", "ending", "adds"))
        same(z["ending"], BASE_CNY + z["closed_cny"] + z["open_cny"])
        same(z["ending"], z["cn_ending"] + FX * z["off_ending"])
        same(z["closed_cny"], z["cn_closed"] + FX * z["off_closed"])
        same(z["off_ending"], SEED + sum(z[m] for m in MARKETS))
        same(z["net_pct"], 100 * (z["ending"] / BASE_CNY - 1))
        require(0 <= z["dd_pct"] < 100 and z["fees"] >= 0, p)
        g["rows"][p] = {
            **z,
            "id": r["id"],
            "cn_halt": r["cn_halt"] == "True",
            "off_halt": r["off_halt"] == "True",
        }
        g["nav"][p] = []
    for r in read(home, "月末估值"):
        g = group(r)
        p = r["plan"]
        require(p in g["rows"] and g["rows"][p]["id"] == r["id"], p)
        seq = g["nav"][p]
        require(
            len(seq) < len(g["dates"])
            and r["date"] == g["dates"][len(seq)]
            and r["period"] == r["date"][:7],
            p,
        )
        x = fields(r, ("profit", "cn_gain", "off_gain", "ending", "ret_pct"))
        start = seq[-1] if seq else BASE_CNY
        same(x["ending"], start + x["profit"])
        same(x["profit"], x["cn_gain"] + FX * x["off_gain"])
        same(x["ret_pct"], 100 * x["profit"] / start)
        seq.append(x["ending"])
    for g in out.values():
        require(len(g["rows"]) == (19 if recent else 47), "Unexpected plan count")
        for p, seq in g["nav"].items():
            require(len(seq) == len(g["dates"]), p)
            same(seq[-1], g["rows"][p]["ending"])
    for r in read(home, "同日差额"):
        g = group(r)
        a, b = r["plan"], r["base"]
        c = a + "-" + b
        require(a != b and c not in g["pairs"] and a in g["rows"] and b in g["rows"], c)
        x = fields(
            r,
            (
                *metrics,
                "profit",
                "best",
                "worst",
                "ex_best",
                "positive",
                "negative",
                "lag_days",
                "behind",
                "max_giveback",
            ),
        )
        for m in metrics:
            same(x[m], g["rows"][a][m] - g["rows"][b][m])
        gaps = [u - v for u, v in zip(g["nav"][a], g["nav"][b], strict=True)]
        changes = [u - v for u, v in zip(gaps, [0, *gaps[:-1]], strict=True)]
        same(x["profit"], gaps[-1])
        same(x["best"], max(changes))
        same(x["worst"], min(changes))
        same(x["ex_best"], gaps[-1] - max(changes))
        require(
            sum(z > EPS for z in changes) == x["positive"]
            and sum(z < -EPS for z in changes) == x["negative"]
            and int(r["months"]) == len(gaps),
            "Month mismatch",
        )
        for side in ["best", "worst"]:
            label = r[side + "_month"]
            require(
                any(
                    d[:7] == label and abs(changes[i] - x[side]) < EPS
                    for i, d in enumerate(g["dates"])
                ),
                label,
            )
            x[side + "_month"] = label
        g["pairs"][c] = packed(x)
    template = next(iter(out.values()))
    for g in out.values():
        require(
            len(g["pairs"]) == (34 if recent else 73)
            and g["pairs"].keys() == template["pairs"].keys()
            and g["rows"].keys() == template["rows"].keys(),
            "Inconsistent set",
        )
        g["rows"] = {k: packed(r) for k, r in g["rows"].items()}
        g["nav"] = {k: [round(z, 5) for z in seq] for k, seq in g["nav"].items()}
    return out


def parse(base=BASE, prev=PREV):
    result = {
        "gap": gap_data(base),
        "p14": portfolios(prev, False),
        "p15": portfolios(base, True),
    }
    for k, g in result["p15"].items():
        v, d, arm, c = k.split("/")
        old = result["p14"][f"{v}/{d}/ALL/{c}"]
        match = "O" if arm == "BC" else "U"
        for z in ["ending", "closed_cny", "open_cny", "dd_pct", "fees", "funding"]:
            same(old["rows"][match][z], g["rows"]["OC"][z])
        for x, y in zip(old["nav"][match], g["nav"]["OC"], strict=True):
            same(x, y)
    return result


def render(base=BASE, prev=PREV):
    source = TEMPLATE.read_text(encoding="utf-8")
    data = json.dumps(
        parse(base, prev),
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    require("<" not in data and source.count("__ARCHIVE715__") == 1, "Unsafe payload")
    return source.replace("__ARCHIVE715__", data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    page = render()
    path = BASE / PAGE
    if args.check:
        require(path.read_text(encoding="utf-8") == page, "Refresh the report")
    else:
        path.write_text(page, encoding="utf-8")
    print(
        f"{len(page.encode()):,} bytes · 46 BTC groups · 5,150 pair replays · 1,360 portfolios"
    )


if __name__ == "__main__":
    main()
