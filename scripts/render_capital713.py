"""Validate the historical bridge and render a self-contained research page."""

from __future__ import annotations

import argparse
import calendar
import csv
import json
from datetime import date, timedelta
from math import isclose, isfinite
from pathlib import Path

BASE = (
    Path(__file__).resolve().parents[1] / "交易思路/回测报告/2026-12-29-共池与分账对照"
)
PREV = BASE.parent / "2026-12-29-四市场候选复核"
TEMPLATE = Path(__file__).with_name("capital713.html")
PAGE = "双池收益对照.html"
STARTS = ("2017-01-01", "2022-03-01", "2023-12-25", "2026-01-01")
OLD = "2023-12-18"
END = "2026-12-25"
PRIOR = {"RAW", "FIX", "VER", "CN"}
PLANS = {"B15", "B65", "S", "U", "O", "P", "K", "V"}
CASH = 668000.0
FX = 7.2
MARKETS = ("BTC01", "CM01", "US01")
CANDIDATES = {
    "P": "probe",
    "A": "all",
    "R": "tail",
    "US": "cash",
    "UV": "swap",
    "T": "match",
    "E": "fund",
    "L": "native",
    "Z": "skip",
}
VALID = {"D": "U", "DB": "O", "ZB": "B65"}
KEYS = {
    (v, s, c)
    for v in ("okx", "binance")
    for s in STARTS + ((OLD,) if v == "okx" else ())
    for c in "12"
}


def require(flag, context):
    if not flag:
        raise ValueError(str(context))


def number(x):
    value = float(x)
    require(isfinite(value), "Nonfinite field")
    return value


def same(x, y, tol=0.00001):
    require(isclose(x, y, rel_tol=1e-12, abs_tol=tol), (x, y))


def read(root, file):
    with (root / (file + ".csv")).open(encoding="utf8", newline="") as src:
        yield from csv.DictReader(src)


def key(r):
    k = (r["source"], r["start"], r["cost"])
    require(k in KEYS, k)
    return "/".join(k)


def last(start):
    return "2026-12-18" if start == OLD else END


def metric(r, code, new):
    start = r["start"]
    end = last(start)
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    require(int(r["days"]) == days, code)
    same(number(r["initial" if new else "cash"]), CASH)
    fields = ["ending", "net_pct", "annual_pct", "dd_pct", "cn_ending", "off_ending"]
    a = {f: number(r[f]) for f in fields}
    a["off_dd_pct"] = number(r["off_dd_pct" if new else "off_dd"])
    require(
        start <= r["trough"] <= end
        and 0 <= a["dd_pct"] < 100
        and 0 <= a["off_dd_pct"] < 100,
        code,
    )
    same(a["ending"], a["cn_ending"] + FX * a["off_ending"])
    same(a["net_pct"], (a["ending"] / CASH - 1) * 100)
    same(a["annual_pct"], ((a["ending"] / CASH) ** (365.25 / days) - 1) * 100)
    a["trough"] = r["trough"]
    if new:
        require(r["end"] == end, code)
        a["off_day_vol_pct"] = number(r["off_day_vol_pct"])
        require(a["off_day_vol_pct"] >= 0, code)
    if code not in PRIOR:
        for f in ["off_closed", "off_open", "fees", "funding", "cn_closed", *MARKETS]:
            a[f] = number(r[f])
        a["adds"] = int(number(r["adds" if new else "btc_adds"]))
        same(a["off_closed"] + a["off_open"], a["off_ending"] - 65000)
        same(sum(a[m] for m in MARKETS), a["off_ending"] - 65000)
        a["closed_cny"] = a["cn_closed"] + FX * a["off_closed"]
        a["open_cny"] = a["ending"] - CASH - a["closed_cny"]
        if new:
            a["active_seed"] = number(r["active_seed"])
            same(
                a["active_seed"],
                {"B15": 15000, "P": 15000, "K": 20588.04, "V": 33168.98}.get(
                    code, 65000
                ),
            )
            same(a["closed_cny"], number(r["closed_cny"]))
            same(a["open_cny"], number(r["open_cny"]))
        if code in ("B15", "B65", "O"):
            same(a["US01"], 0)
        if code in ("B15", "B65"):
            same(a["CM01"], 0)
    return {**a, "months": [], "years": []}


def periods(folder, ids, new):
    for by_month, file in [(True, "月末估值"), (False, "年度拆分")]:
        for r in read(folder, file):
            if r["id"] not in ids:
                require(not new, r["id"])
                continue
            k, code, x = ids[r["id"]]
            start = date.fromisoformat(k.split("/")[1])
            end = date.fromisoformat(last(str(start)))
            if new:
                require(key(r) == k and code == r["plan"], k)
            if by_month:
                offset = start.month - 1 + len(x["months"])
                y, m = start.year + offset // 12, offset % 12 + 1
                expect = min(end, date(y, m, calendar.monthrange(y, m)[1]))
                require(
                    r["date"] == expect.isoformat()
                    and (y, m) == (expect.year, expect.month),
                    r,
                )
                if new:
                    value = number(r["ending"])
                    prev = x["months"][-1] / 100 if x["months"] else CASH
                    same(value - prev, number(r["profit"]), 0.00501)
                    same(
                        number(r["profit"]),
                        number(r["cn_gain"]) + FX * number(r["off_gain"]),
                    )
                    cents = round(value * 100)
                else:
                    cents = int(r["cents"])
                require(cents > 0, r)
                x["months"].append(cents)
            else:
                year = int(r["period" if new else "year"])
                require(year == start.year + len(x["years"]) and year <= end.year, r)
                prev = x["years"][-1][1] if x["years"] else CASH
                value = number(r["ending"])
                change = number(r["profit" if new else "change"])
                same(value - prev, change)
                same(100 * change / prev, number(r["ret_pct" if new else "net_pct"]))
                if new:
                    same(change, number(r["cn_gain"]) + FX * number(r["off_gain"]))
                j = (
                    (year - start.year) * 12
                    + (end.month if year == end.year else 12)
                    - start.month
                )
                same(value, x["months"][j] / 100, 0.00501)
                x["years"].append([year, value, 100 * change / prev, change])
    for k, code, x in ids.values():
        start = date.fromisoformat(k.split("/")[1])
        end = date.fromisoformat(last(str(start)))
        require(
            len(x["months"])
            == (end.year - start.year) * 12 + end.month - start.month + 1
            and len(x["years"]) == end.year - start.year + 1,
            (code, k),
        )
        same(x["months"][-1] / 100, x["ending"], 0.00501)
        same(x["years"][-1][1], x["ending"])


def parse(base=BASE, prior=PREV):
    data = {"/".join(k): {} for k in KEYS}
    ids = {}
    for r in read(base, "总权益"):
        k = key(r)
        code = r["plan"]
        require(code not in data[k] and r["id"] not in ids, k)
        a = metric(r, code, True)
        data[k][code] = a
        ids[r["id"]] = (k, code, a)
    for k, g in data.items():
        require(set(g) == (PLANS | PRIOR if OLD in k else PLANS), k)
        for c in PLANS:
            same(g[c]["cn_ending"], g["S"]["cn_ending"])
        if OLD in k:
            same(g["RAW"]["off_ending"], g["FIX"]["off_ending"])
            same(g["FIX"]["cn_ending"], g["VER"]["cn_ending"])
            same(g["VER"]["off_ending"], g["CN"]["off_ending"])
            same(g["CN"]["cn_ending"], g["S"]["cn_ending"])
    periods(base, ids, True)
    trace(base, data)
    crosscheck(base, data)
    alternatives(prior, data)
    return {"data": data, "btc": btc(base, data)}


def trace(base, data):
    books = {}
    for r in read(base, "三年对照"):
        require(
            r["window"] in ("old", "three") and r["cost"] in ("1", "2"), r["window"]
        )
        start = OLD if r["window"] == "old" else "2023-12-25"
        k = "/".join(("okx", start, r["cost"]))
        end = last(start)
        count = books.get(k, 0)
        require(
            r["date"]
            == (date.fromisoformat(start) + timedelta(days=count)).isoformat(),
            k,
        )
        require(r["date"] <= end, k)
        for c in PRIOR | PLANS:
            if c not in data[k]:
                require(not r[c], c)
                continue
            value = number(r[c])
            require(value > 0, c)
            x = data[k][c]
            peak = max(x.get("peak", CASH), value)
            x["peak"] = peak
            x["dd"] = max(x.get("dd", 0.0), 100 * (1 - value / peak))
            x.setdefault("daily", []).append(round(value * 100))
            d = date.fromisoformat(r["date"])
            if r["date"] == end or (d + timedelta(days=1)).day == 1:
                i = (d.year - int(start[:4])) * 12 + d.month - 12
                same(value, x["months"][i] / 100, 0.00501)
        books[k] = count + 1
    require(len(books) == 4 and set(books.values()) == {1097}, "Daily histories")
    for k in books:
        for x in data[k].values():
            same(x.pop("dd"), x["dd_pct"])
            del x["peak"]
            same(x["daily"][-1] / 100, x["ending"], 0.00501)


def crosscheck(base, data):
    seen = set()
    for r in read(base, "分账与共池"):
        k = key(r)
        require(k not in seen, k)
        seen.add(k)
        g = data[k]
        u, s, o, b = [g[c] for c in ("U", "S", "O", "B65")]
        same(number(r["delta"]), u["off_ending"] - s["off_ending"])
        same(number(r["closed"]), u["off_closed"] - s["off_closed"])
        same(number(r["btc_scale"]), b["BTC01"] - s["BTC01"])
        same(number(r["cm_step"]), o["off_ending"] - b["off_ending"] - s["CM01"])
        same(number(r["us_step"]), u["off_ending"] - o["off_ending"] - s["US01"])
        same(
            sum(number(r[c]) for c in ("btc_scale", "cm_step", "us_step")),
            number(r["delta"]),
        )
    require(seen == set(data), "Missing capital bridge")
    seen = set()
    for r in read(base, "前向引擎复核"):
        k, role = key(r), r["role"]
        require(
            (k, role) not in seen
            and role in ("B15", "C20", "U30", "B65", "U", "O", "P"),
            k,
        )
        seen.add((k, role))
        require(
            max(number(r[c]) for c in ("day_err", "fill_err", "position_err")) <= 1e-6
            and int(r["fills"]) > 0,
            k,
        )
        same(number(r["profit"]), number(r["closed"]) + number(r["open_net"]))
        if role in ("C20", "U30"):
            same(number(r["profit"]), data[k]["S"]["CM01" if role == "C20" else "US01"])
        else:
            same(number(r["profit"]), data[k][role]["off_ending"] - 65000)
            same(number(r["closed"]), data[k][role]["off_closed"])
    require(len(seen) == 126, "Incomplete engine replay")


def alternatives(folder, data):
    ids = {}
    for r in read(folder, "总权益"):
        if r["fx"] != "fixed":
            continue
        plan = r["plan"]
        if r["cn"] == "R" and plan == "D":
            code = "ashare"
        elif r["cn"] == "O" and plan in CANDIDATES.keys() | VALID.keys():
            code = CANDIDATES.get(plan, plan)
        else:
            continue
        k = key(r)
        require(code not in data[k] and r["id"] not in ids, k)
        a = metric(r, code, False)
        data[k][code] = a
        ids[r["id"]] = (k, code, a)
    periods(folder, ids, False)
    for k, g in data.items():
        if OLD in k:
            continue
        for name, other in VALID.items():
            x, y = g.pop(name), g[other]
            same(x["ending"], y["ending"])
            same(x["off_closed"], y["off_closed"])
            same(x["dd_pct"], y["dd_pct"])
            require(
                len(x["months"]) == len(y["months"])
                and all(
                    abs(a - b) <= 1
                    for a, b in zip(x["months"], y["months"], strict=True)
                ),
                k,
            )
        require(set(g) == PLANS | set(CANDIDATES.values()) | {"ashare"}, k)


def btc(base, data):
    result = {}
    for r in read(base, "BTC账户"):
        if r["window"] != "old" or r["capital"] != "15000":
            continue
        require(
            r["method"] in ("W", "V", "R")
            and r["roll"] in ("0", "2")
            and r["cost"] in ("1", "2"),
            r,
        )
        name = r["method"] + r["roll"]
        result.setdefault(r["cost"], {})
        require(name not in result[r["cost"]], name)
        x = {
            k: number(r[k])
            for k in (
                "net_pct",
                "dd_pct",
                "realized",
                "unfinished",
                "adds",
                "closed_ex_best",
            )
        }
        same(x["realized"] + x["unfinished"], number(r["profit"]), 0.01)
        if name == "W2":
            same(number(r["profit"]), data[f"okx/{OLD}/" + r["cost"]]["S"]["BTC01"])
        result[r["cost"]][name] = x
    require(
        len(result) == 2 and all(len(v) == 6 for v in result.values()),
        "BTC counterpart",
    )
    return result


def render(base=BASE):
    encoded = json.dumps(
        parse(base), allow_nan=False, separators=(",", ":"), sort_keys=True
    )
    source = TEMPLATE.read_text(encoding="utf8")
    require(
        source.count("__ARCHIVE713__") == 1 and "<" not in encoded, "Invalid page data"
    )
    return source.replace("__ARCHIVE713__", encoded)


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
    print(
        "18 matched groups, 152 capital paths, 160 candidate comparisons, 126 engine replays"
    )
