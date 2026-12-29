"""Build the self-contained risk and budget comparison. Only public tables are inputs."""

from __future__ import annotations

import argparse
import calendar
import csv
import json
from datetime import date, timedelta
from itertools import product
from math import isclose, isfinite, log
from pathlib import Path

BASE = (
    Path(__file__).resolve().parents[1]
    / "交易思路/回测报告/2026-12-29-风险预算与滚仓归因"
)
TEMPLATE = Path(__file__).with_name("budgets718.html")
PAGE = "风险预算与滚仓归因.html"
GROUPS = ("okx", "binance")
STARTS = ("2017-01-01", "2022-03-01", "2023-12-25", "2026-01-01")
END = "2026-12-25"
SWITCHES = {"W": "P011", "B": "P311", "N": "P001", "J": "P301"}
BASELINE = {"0": "Z", "1": "L", "2": "base"}
DILUTIONS = ("J2W2", "B2W2", "N2W2", "J2B2", "J1W1", "J0W0", "J2J0", "W2W0")
CODES = [p + k for p, k in product(SWITCHES, BASELINE)]
CNY = 668000
USD = 65000
FX = 7.2
SPAN = tuple(product(GROUPS, STARTS, "12"))
PREV = {
    "2026-12-29-趋势效率与资金使用": ("BU", "BE", "QV", "AE", "CE"),
    "2026-12-29-新仓与盈利留存": ("H", "S", "YV", "UI", "CG"),
}


def need(cond, what):
    if not cond:
        raise ValueError(str(what))


def equal(a, b):
    need(isclose(a, b, abs_tol=0.00001, rel_tol=1e-11), (a, b))


def num(v):
    a = float(v)
    need(isfinite(a), "Non-finite number")
    return a


def get(row, cols):
    return {k: num(row[k]) for k in cols.split()}


def read(base, name):
    with (base / (name + ".csv")).open(encoding="utf-8", newline="") as f:
        yield from csv.DictReader(f)


def group(row):
    return (row["source"], row["start"], row["cost"])


def name(key):
    return "/".join(key)


def unique(rows, fields, expected):
    result = {}
    for row in rows:
        k = tuple(row[s] for s in fields.split())
        need(k not in result, ("Duplicate", k))
        result[k] = row
    need(set(result) == set(expected), ("Incomplete evidence", fields, len(result)))
    return result


def span(start):
    day, end = date.fromisoformat(start), date.fromisoformat(END)
    while day <= end:
        day = min(end, day.replace(day=calendar.monthrange(day.year, day.month)[1]))
        yield day.isoformat()
        day += timedelta(days=1)


def check_fit(base):
    codes = ["P" + u + v + w for u, v, w in product("0123", "012", "012")]
    starts = [f"{y}-01-01" for y in range(2012, 2016)]
    accounts = unique(
        read(base, "训练账户"), "choice start cost", product(codes, starts, "12")
    )
    ranking = unique(read(base, "训练排序"), "choice", ((z,) for z in codes))
    main = {}
    for (t, d, _), r in accounts.items():
        need(
            r["source"] == "train"
            and r["label"] == "base"
            and r["end"] == "2016-12-31"
            and r["levels"] == "W"
            and r["halt"] in ("True", "False"),
            "Contaminated training data",
        )
        equal(num(r["profit"]), num(r["ending"]) - USD)
        for k, i, grid in zip(
            ("btc_k", "cm_k", "us_k"),
            t[1:],
            ((1, 7 / 6, 4 / 3, 1.5), (0.5, 1, 1.5), (0.5, 1, 1.5)),
            strict=True,
        ):
            equal(num(r[k]), grid[int(i)])

    def score(k, d):
        a, b = [num(accounts[k, d, c]["ending"]) for c in "12"]
        return (2 * log(a / USD) + log(b / USD)) / 3

    for t in codes:
        m = ranking[t,]
        value = score(t, starts[0])
        minimum = min(score(t, d) - score("P011", d) for d in starts)
        halt = any(
            accounts[t, d, c]["halt"] == "True"
            and (d == starts[0] or accounts["P011", d, c]["halt"] != "True")
            for d, c in product(starts, "12")
        )
        need(m["qualified"] == str(not halt), "Qualification drift")
        equal(value, num(m["score"]))
        equal(minimum, num(m["minimum"]))
        if not halt:
            main[t] = value, minimum
    need(
        max(main, key=lambda k: main[k][0]) == "P301"
        and max(main, key=lambda k: main[k][1]) == "P301",
        "Selection changed",
    )


def monthly(base, rows):
    active = {r["id"]: (key, r) for key, r in rows.items()}
    series = {k: [] for k in active}
    for s in read(base, "月末估值"):
        i = s["id"]
        need(i in active, "Unknown account")
        key, r = active[i]
        need(
            (*group(s), s["plan"]) == key and s["arm"] == "BCU" and s["end"] == END,
            "Changed sleeve",
        )
        last = series[i][-1][1] if series[i] else CNY
        end = num(s["ending"])
        equal(end - last, num(s["profit"]))
        equal(end - last, num(s["cn_gain"]) + FX * num(s["off_gain"]))
        equal(end, last * (1 + num(s["ret_pct"]) / 100))
        series[i].append([s["date"], end])
    for i, (key, r) in active.items():
        need(list(span(key[1])) == [x[0] for x in series[i]], "Incomplete months")
        equal(series[i][-1][1], num(r["ending"]))
    return series


def records(base):
    out = {
        name(k): {"books": {}, "matched": {}, "prior": {}, "stress": {}} for k in SPAN
    }
    rows = unique(
        read(base, "总权益"),
        "source start cost plan",
        ((*k, p) for k, p in product(SPAN, (*CODES, "O", "V", "CW", "CJ"))),
    )
    series = monthly(base, rows)
    ref = unique(
        read(base, "前向复演"),
        "source start cost role",
        ((*k, p) for k, p in product(SPAN, CODES)),
    )
    risk = unique(read(base, "风险区间"), "source start cost plan", ref.keys())
    archive = unique(
        (x for x in read(base, "原生账户") if x["label"] in BASELINE.values()),
        "source start cost choice label",
        ((*k, p, z) for k, p, z in product(SPAN, SWITCHES.values(), BASELINE.values())),
    )
    for k, p in product(SPAN, CODES):
        r = rows[*k, p]
        need(
            r["arm"] == "BCU" and r["end"] == END and r["cn"] == "V" and r["off"] == p,
            "Mismatched plan",
        )
        a = get(
            r,
            "net_pct annual_pct dd_pct closed_cny open_cny ending cn_ending off_ending off_closed off_open off_dd_pct gross_pct fees funding first second adds BTC01 CM01 US01 off_fills",
        )
        equal(a["ending"], CNY + a["closed_cny"] + a["open_cny"])
        equal(a["ending"], a["cn_ending"] + FX * a["off_ending"])
        equal(a["ending"], CNY * (1 + a["net_pct"] / 100))
        equal(a["off_ending"], USD + sum(a[t] for t in ["BTC01", "CM01", "US01"]))
        equal(a["off_ending"], USD + a["off_closed"] + a["off_open"])
        equal(a["cn_ending"], num(rows[*k, "V"]["cn_ending"]))
        equal(a["adds"], a["first"] + a["second"])
        need(p[1] != "0" or not a["adds"], "Unexpected roll")
        need(p[1] == "2" or not a["second"], "Unexpected second roll")
        history = archive[*k, SWITCHES[p[0]], BASELINE[p[1]]]
        equal(num(history["profit"]), a["off_ending"] - USD)
        need(history["end"] == END and history["arm"] == "BCU", "Wrong market coverage")
        for field, src in [
            ("off_ending", "ending"),
            ("off_closed", "realized"),
            ("off_dd_pct", "dd_pct"),
            ("off_open", "open_net"),
            ("off_fills", "fills"),
            ("first", "first"),
            ("second", "second"),
        ]:
            equal(a[field], num(history[src]))
        x = ref[*k, p]
        for f in ("day_err", "fill_err", "position_err"):
            need(0 <= num(x[f]) < 1e-6, "Failed historical comparison")
        equal(num(x["profit"]), a["off_ending"] - USD)
        equal(num(x["closed"]), a["off_closed"])
        equal(num(x["forward_profit"]), num(x["profit"]) + num(x["close_delta"]))
        a.update(
            get(x, "close_delta forward_profit forward_closed forward_dd changed_fills")
        )
        v = risk[*k, p]
        a.update(get(v, "worst_day_pct es05_pct worst_21_pct to_june"))
        a.update({n: v[n] for n in ("peak", "low", "recovery", "worst_day")})
        a["to_2025"] = num(v["to_2025"]) if v["to_2025"] else None
        equal(a["off_dd_pct"], num(v["dd"]))
        a["month"] = series[r["id"]]
        out[name(k)]["books"][p] = a

    matched = unique(
        read(base, "等风险拆解"),
        "source start cost plan base match",
        (
            (*k, p[:2], p[2:], z)
            for k, p, z in product(SPAN, DILUTIONS, ("gross", "std", "dd"))
        ),
    )
    for (*parts, a, b, m), r in matched.items():
        tag = out[name(parts)]
        v = get(r, "risk weight base_weight profit base_profit diff closed_diff")
        for code, w, pf, pre in [
            (a, v["weight"], "profit", ""),
            (b, v["base_weight"], "base_profit", "base_"),
        ]:
            need(0 <= w <= 1, "Extra capital")
            equal(w * (tag["books"][code]["off_ending"] - USD), v[pf])
            equal(v["risk"], num(r[pre + ("vol" if m == "std" else m)]))
        equal(v["profit"] - v["base_profit"], v["diff"])
        equal(
            v["closed_diff"],
            v["weight"] * tag["books"][a]["off_closed"]
            - v["base_weight"] * tag["books"][b]["off_closed"],
        )
        tag["matched"].setdefault(a + b, {})[m] = v

    for folder, plans in PREV.items():
        prev = unique(
            (
                x
                for x in read(base.parent / folder, "总权益")
                if x["arm"] == "BCU" and x["plan"] in (*plans, "V")
            ),
            "source start cost plan",
            ((*k, p) for k, p in product(SPAN, (*plans, "V"))),
        )
        for k in SPAN:
            tag = out[name(k)]
            equal(tag["books"]["W2"]["ending"], num(prev[*k, "V"]["ending"]))
            for p in plans:
                tag["prior"][p] = get(prev[*k, p], "net_pct dd_pct closed_cny")
    return out


def stress(base, out):
    months = {}
    for r in read(base, "共池差额"):
        if r["base"] != "W" or r["plan"] != "J":
            continue
        value = get(r, "profit realized dd_pct")
        mode = r["mode"]
        if mode == "month":
            y, mo = int(r["start"][:4]), int(r["start"][5:7])
            end = date(y + 3, mo, 1) - timedelta(days=1)
            need(r["end"] == end.isoformat(), "Not a 36 month window")
            value.update(get(r, "year1 year2 year3"))
            equal(value["profit"], value["year3"])
            months.setdefault(r["source"] + "/" + r["cost"], []).append(
                {"start": r["start"], "end": r["end"], **value}
            )
        elif mode in ("primary", "interval"):
            groupdata = out[name(group(r))]
            label = r["label"]
            need(label not in groupdata["stress"], "Duplicate stress")
            groupdata["stress"][label] = value
            if label in BASELINE.values():
                level = {v: k for k, v in BASELINE.items()}[label]
                books = groupdata["books"]
                equal(
                    value["profit"],
                    books["J" + level]["off_ending"] - books["W" + level]["off_ending"],
                )
                equal(
                    value["realized"],
                    books["J" + level]["off_closed"] - books["W" + level]["off_closed"],
                )
    need(
        set(months) == {g + "/" + c for g, c in product(GROUPS, "12")}, "Venue coverage"
    )
    expected = [f"{2020 + (m + 4) // 12}-{(m + 4) % 12 + 1:02d}-01" for m in range(44)]
    for panel in months.values():
        panel.sort(key=lambda item: item["start"])
        need([v["start"] for v in panel] == expected, "Month sequence")
    for v in out.values():
        need(
            set(v["stress"])
            == {
                "base",
                "L",
                "Z",
                "thinW",
                "thinL",
                "thinZ",
                "drop_BTC01",
                "drop_CM01",
                "trend",
                "august",
            },
            "Incomplete stress",
        )
    return months


def payload(base=BASE):
    check_fit(base)
    out = records(base)
    months = stress(base, out)
    return {"groups": out, "months": months}


def render(base=BASE):
    raw = json.dumps(
        payload(base), ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).replace("<", r"\u003c")
    text = TEMPLATE.read_text(encoding="utf-8")
    need(text.count("__ARCHIVE718__") == 1, "Broken template")
    return text.replace("__ARCHIVE718__", raw)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    html = render()
    if args.check:
        need((BASE / PAGE).read_text(encoding="utf8") == html, "Changed dashboard")
    else:
        (BASE / PAGE).write_text(html, encoding="utf8")
    print("Validated 7.18", len(html.encode("utf8")), "bytes")
