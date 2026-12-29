"""Generate the offline 7.31 report. Only committed historical tables are read."""

from __future__ import annotations

import argparse
import json
from itertools import product
from pathlib import Path

if __package__:
    from . import render_protection727 as prior
else:
    import render_protection727 as prior

core = prior.core
read, need, equal, unique, num = core.read, core.need, core.equal, core.unique, core.num
BASE = (
    Path(__file__).resolve().parents[1]
    / "交易思路/回测报告/2026-12-30-分钟执行与盈利滚仓"
)
TEMPLATE = Path(__file__).with_name("minute731.html")
PAGE = "分钟执行与盈利滚仓.html"
CLOCKS = ("D2", "K2", "S0", "S1", "S2")
ROLES = prior.ROLES
CODE = tuple(x + y for x, y in product(ROLES, CLOCKS))
WINDOW = ("30", "90", "180")
KEY = "source start cost plan"
OLD = {
    "2026-12-29-追加预算和选股范围": [p + "S5" + e for p, e in product(ROLES, "OAR")],
    "2026-12-30-持仓调整与机会成本": [
        "G" + p + e for p, e in product(ROLES, ("O", "A", "T", "AT"))
    ],
    "2026-12-30-逐笔订单与收益边界": [
        *["Q" + p + e for p, e in product(ROLES, ("O", "AT"))],
        "ML",
        "MU",
        "MO",
        "TL",
        "TU",
        "TO",
        "LV",
        "V",
    ],
}


def old_runs(base):
    history = {s: {} for s in core.SPAN}
    for dirname, plans in OLD.items():
        source = base.parent / dirname
        table = unique(
            (r for r in read(source, "总权益") if r["plan"] in plans),
            KEY,
            prior.require_grid(plans),
        )
        for k, v in table.items():
            prior.validate_period(v)
            history[k[:3]][k[-1]] = prior.subset(v, "net_pct dd_pct closed_cny")
    return history


def account(t, r):
    for a, b in [
        ("off_ending", "equity"),
        ("off_closed", "closed"),
        ("off_fills", "fills"),
        ("off_dd_pct", "dd_pct"),
        ("BTC01", "btc"),
        ("CM01", "cm"),
        ("US01", "us"),
    ]:
        equal(num(t[a]), num(r[b]))
    for k in ("fees", "funding", "first", "second"):
        equal(num(t[k]), num(r[k]))
    need(r["halt"] == "False" and r["pending"] == "False", "Unresolved account")
    for k in ("risk", "gross", "btc"):
        equal(num(r["over_" + k]), 0)
    for k, lim in [("risk", 0.08), ("gross", 0.98), ("btc", 0.9)]:
        need(0 <= num(r["peak_entry_" + k]) <= lim + 1e-9, "Entry limit")
    equal(num(r["net"]) + 65000, num(r["equity"]))
    equal(num(r["full"]) + num(r["partial"]), num(r["completed"]))
    equal(num(r["unfilled"]) + num(r["completed"]), num(r["triggers"]))
    need(0 <= num(r["received"]) <= num(r["registered"]) + 1e-8, "BTC receipts")
    need(
        0 <= num(t["second"]) <= num(t["first"])
        and not (t["plan"].endswith("0") and num(t["first"]))
        and not (t["plan"].endswith("1") and num(t["second"])),
        "Layer",
    )
    equal(num(t["adds"]), num(t["first"]) + num(t["second"]))
    for market in ("btc", "cm", "us"):
        equal(num(r[market]), num(r[market + "_closed"]) + num(r[market + "_open_net"]))
    equal(num(r["fees"]), sum(num(r[k + "_fees"]) for k in ("btc", "cm", "us")))
    result = prior.subset(
        t,
        "ending net_pct annual_pct dd_pct off_dd_pct cn_dd_pct closed_cny open_cny off_ending cn_ending off_closed cn_closed BTC01 CM01 US01 BTC01_closed CM01_closed US01_closed gross_pct fees funding first second",
    )
    result.update(
        prior.subset(
            r,
            "registered received triggers completed full partial unfilled children protected conflicting peak_entry_risk peak_entry_gross",
        )
    )
    if t["plan"].endswith("D2"):
        equal(result["registered"], 0)
        equal(result["triggers"], 0)
    else:
        equal(num(r["fill_pct"]), 100 * num(r["received"]) / num(r["registered"]))
        result.update(prior.subset(r, "fill_pct"))
    return result


def series(base, items, books, records):
    labels = {k: list(core.span(k[1])) for k in core.SPAN}
    ids = {r["id"]: k for k, r in items.items() if k[-1] in CODE}
    need(len(ids) == len(CODE) * len(core.SPAN), "Missing series id")
    current = {k: (200000.0, 65000.0, 668000.0) for k in ids}
    for v in read(base, "月末估值"):
        if v["plan"] not in CODE:
            continue
        rid = v["id"]
        k = ids[rid]
        g = k[:3]
        pts = books[k].setdefault("series", [])
        need(
            core.group(v) == g
            and v["plan"] == k[-1]
            and len(pts) < len(labels[g])
            and labels[g][len(pts)] == v["date"],
            "Month mismatch",
        )
        cn, off, nav = current[rid]
        cn += num(v["cn_gain"])
        off += num(v["off_gain"])
        equal(nav + num(v["profit"]), num(v["ending"]))
        equal(num(v["ret_pct"]), 100 * num(v["profit"]) / nav)
        equal(cn + 7.2 * off, num(v["ending"]))
        current[rid] = (cn, off, num(v["ending"]))
        pts.append(round(num(v["ending"]), 3))
        if v["date"] == "2025-12-31":
            r = records[(*k, "close")]
            equal(off, num(r["through25"]))
            books[k]["cut"] = round(num(v["ending"]), 4)
            books[k]["closed25"] = round(num(r["closed25"]), 5)
    for rid, k in ids.items():
        need(
            len(books[k]["series"]) == len(labels[k[:3]])
            and ("cut" in books[k]) == (k[1] < "2026"),
            "Incomplete chart",
        )
        for name, value in zip(
            ("cn_ending", "off_ending", "ending"), current[rid], strict=True
        ):
            equal(num(items[k][name]), value)
    return labels


def uncertainty(base, items):
    pairs = [(r + "S2", r + c) for r, c in product(ROLES, ("S0", "S1", "K2", "D2"))]
    pairs.extend([("JFS2", "JWS2"), ("JWS2", "IWS2"), ("IFS2", "IWS2")])
    grid = [(*gp, a, b, h) for gp, (a, b), h in product(core.SPAN, pairs, WINDOW)]
    t = unique(read(base, "区间压力"), KEY + " base block", grid)
    stats = {gp: {} for gp in core.SPAN}
    for key, r in t.items():
        gp = key[:3]
        p, b, h = key[3:]
        a = items[(*gp, p)]
        control = items[(*gp, b)]
        equal(num(r["days"]), num(a["days"]))
        equal(num(r["draws"]), 4096)
        equal(
            num(r["relative_annual_pct"]),
            100
            * (
                (num(a["ending"]) / num(control["ending"])) ** (365.25 / num(a["days"]))
                - 1
            ),
        )
        need(
            0 <= num(r["positive"]) + num(r["ties"]) <= 4096
            and num(r["lower_pct"]) <= num(r["median_pct"]) <= num(r["upper_pct"]),
            "Resample shape",
        )
        first, last = (
            prior.date.fromisoformat(r["strongest_" + q]) for q in ("from", "through")
        )
        need(
            (last - first).days + 1 == int(h)
            and gp[1] <= first.isoformat() <= last.isoformat() <= core.END,
            "Best block",
        )
        stats[gp][p + "-" + b + "-" + h] = [
            round(num(r[x]), 6)
            for x in (
                "relative_annual_pct",
                "lower_pct",
                "upper_pct",
                "relative_ex_best_block_pct",
                "positive",
            )
        ] + [first.isoformat(), last.isoformat()]
    return stats


def load_data(base=BASE):
    keys = [*CODE, *["P" + p for p in CODE], "O", "V"]
    grid = prior.require_grid(keys)
    items = unique(read(base, "总权益"), KEY, grid)
    standard = prior.require_grid(CODE)
    records = unique(
        read(base, "执行账户"),
        KEY + " mark",
        [(*gp, clock) for gp, clock in product(standard, ("open", "close"))],
    )
    marks = unique(read(base, "估值差异"), KEY, standard)
    for r in items.values():
        prior.validate_period(r)
    sums = {}
    for k in standard:
        old = items[(*k[:3], "P" + k[-1])]
        new = items[k]
        previous = records[(*k, "open")]
        now = records[(*k, "close")]
        prior_values = account(old, previous)
        equal(num(previous["prior_equity"]), num(previous["equity"]))
        equal(num(previous["equity"]), num(now["prior_equity"]))
        for f in ("fill_error", "day_error", "pos_error"):
            need(0 <= num(previous[f]) < 1e-6, "Unverified historical receipt")
        for f in ("equity", "closed", "fees", "funding", "btc", "cm", "us", "fills"):
            equal(num(now[f]) - num(previous[f]), num(marks[k][f + "_difference"]))
        row = account(new, now)
        row["prior_net_pct"] = prior_values["net_pct"]
        row["mark_delta"] = round(num(marks[k]["equity_difference"]), 6)
        sums[k] = row
    months = series(base, items, sums, records)
    bands = uncertainty(base, items)
    archive = old_runs(base)
    groups = {}
    for gp in core.SPAN:
        group = {p: sums[(*gp, p)] for p in CODE}
        for r in ROLES:
            equal(
                archive[gp]["G" + r + "O"]["net_pct"], group[r + "S2"]["prior_net_pct"]
            )
        groups[core.name(gp)] = {
            "days": months[gp],
            "rows": group,
            "old": archive[gp],
            "bands": bands[gp],
        }
    return {"groups": groups}


def render(base=BASE):
    template = TEMPLATE.read_text(encoding="utf8")
    need(template.count("__ARCHIVE731__") == 1, "Malformed template")
    source = TEMPLATE.with_name("permits723.html").read_text(encoding="utf8")
    style = source.split("<style>", 1)[1].split("</style>", 1)[0]
    need(template.count("__REPORT_STYLE__") == 1 and ":root" in style, "Missing style")
    template = template.replace("__REPORT_STYLE__", style.strip())
    data = json.dumps(
        load_data(base), separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return template.replace("__ARCHIVE731__", data.replace("<", "\\u003c"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    html = render()
    if args.check:
        need(
            (BASE / PAGE).read_text(encoding="utf8") == html,
            "Page differs from evidence",
        )
    else:
        (BASE / PAGE).write_text(html, encoding="utf8")
    print("Validated 7.31", len(html.encode("utf8")), "bytes")
