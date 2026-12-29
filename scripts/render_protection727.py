"""Generate the public offline execution and pyramiding study from immutable CSV files."""

from __future__ import annotations

import argparse
import json
from datetime import date
from itertools import product
from pathlib import Path
from statistics import median

if __package__:
    from . import render_budgets718 as core
else:
    import render_budgets718 as core

BASE = (
    Path(__file__).resolve().parents[1]
    / "交易思路/回测报告/2026-12-29-保护成交与日内风险"
)
TEMPLATE = Path(__file__).with_name("protection727.html")
PAGE = "盈利追加与成交压力.html"
read, need, equal, unique, num = core.read, core.need, core.equal, core.unique, core.num
ROLES = ("IW", "IF", "JW", "JF")
QUOTES = ("K", "S5")
LEVELS = {"Z": "0", "L": "1", "W": "2"}
CODE = {
    r + t + s + LEVELS[n]: (r, t, s, n)
    for r, t, s, n in product(ROLES, QUOTES, "UV", LEVELS)
}
KEY = "source start cost "
FLAGS = "plan timing exit_mode levels"
AUX = (
    "V",
    "TV",
    "WV",
    "ZV",
    "AV",
    "JV",
    "TJV",
    "ABCU",
    "AB",
    "ABC",
    "ABU",
    "MBCU",
    "MBC",
    "MBU",
    "MB",
)


def require_grid(items):
    return [(*g, p) for g, p in product(core.SPAN, items)]


def subset(row, fields):
    return {k: round(num(row[k]), 7) for k in fields.split()}


def validate_period(r):
    need(r["end"] == core.END and r["arm"] == "BCU", "Wrong horizon")
    days = (date.fromisoformat(core.END) - date.fromisoformat(r["start"])).days + 1
    equal(num(r["days"]), days)
    equal(num(r["initial"]), core.CNY)
    equal(num(r["ending"]), num(r["cn_ending"]) + num(r["off_ending"]) * core.FX)
    equal(num(r["ending"]) - core.CNY, num(r["closed_cny"]) + num(r["open_cny"]))
    equal(num(r["closed_cny"]), num(r["cn_closed"]) + core.FX * num(r["off_closed"]))
    equal(num(r["cn_ending"]), 200000 + num(r["cn_open"]) + num(r["cn_closed"]))
    equal(num(r["off_ending"]), core.USD + num(r["off_open"]) + num(r["off_closed"]))
    equal(
        num(r["off_ending"]) - core.USD,
        sum(num(r[c]) for c in ("BTC01", "CM01", "US01")),
    )
    equal(
        num(r["off_closed"]),
        sum(num(r[c + "_closed"]) for c in ("BTC01", "CM01", "US01")),
    )
    equal(num(r["net_pct"]), 100 * (num(r["ending"]) / core.CNY - 1))
    equal(
        num(r["annual_pct"]),
        100 * ((num(r["ending"]) / core.CNY) ** (365.25 / days) - 1),
    )
    need(
        all(0 <= num(r[c]) < 100 for c in ["dd_pct", "off_dd_pct", "cn_dd_pct"]),
        "Drawdown",
    )
    need(r["start"] <= r["trough"] <= core.END, "Trough")
    need(
        r["off_halt"] in ("True", "False") and r["cn_halt"] in ("True", "False"),
        "Halt flag",
    )


def month_ends(base, items, by_row, account):
    idx = {r["id"]: k for k, r in items.items() if k[-1] in CODE}
    need(len(idx) == len(CODE) * len(core.SPAN), "Repeated series id")
    labels = {k: list(core.span(k[1])) for k in core.SPAN}
    cumulative = {k: [200000, core.USD, core.CNY] for k in idx}
    samples = {k: [] for k in idx}
    for v in read(base, "月末估值"):
        if v["plan"] not in CODE:
            continue
        rid = v["id"]
        k = idx[rid]
        ds = labels[k[:3]]
        j = len(samples[rid])
        need(
            k == core.group(v) + (v["plan"],)
            and j < len(ds)
            and v["date"] == ds[j]
            and v["period"] == v["date"][:7],
            "Unpaired date",
        )
        cn, off, nav = cumulative[rid]
        cn += num(v["cn_gain"])
        off += num(v["off_gain"])
        equal(nav + num(v["profit"]), num(v["ending"]))
        equal(num(v["ret_pct"]), num(v["profit"]) * 100 / nav)
        equal(cn + core.FX * off, num(v["ending"]))
        cumulative[rid] = cn, off, num(v["ending"])
        samples[rid].append(round(num(v["ending"]), 3))
        if v["date"] == "2025-12-31":
            a = account[(*k[:3], *CODE[k[-1]])]
            equal(off - core.USD, num(a["to2025"]))
            by_row[k]["cut"] = round(num(v["ending"]), 5)
            by_row[k]["off25"] = round(off - core.USD, 5)
            by_row[k]["closed25"] = round(num(a["closed25"]), 5)
    for rid, k in idx.items():
        t = items[k]
        ds = labels[k[:3]]
        need(len(samples[rid]) == len(ds), "Missing month")
        need(("cut" in by_row[k]) == (k[1] < "2026"), "Ineligible partial year")
        for name, x in zip(
            ("cn_ending", "off_ending", "ending"), cumulative[rid], strict=True
        ):
            equal(num(t[name]), x)
        by_row[k]["series"] = samples[rid]
    return labels


def reconcile(r, a, control):
    need(
        a["end"] == core.END and a["arm"] == "BCU" and r["cn"] == "V", "Changed capital"
    )
    equal(num(a["ending"]), num(r["off_ending"]))
    equal(num(a["realized"]), num(r["off_closed"]))
    equal(num(a["dd_pct"]), num(r["off_dd_pct"]))
    need(a["halt"] == r["off_halt"], "Stop changed")
    for k in ("first", "second", "fees", "funding", "BTC01", "CM01", "US01"):
        equal(num(r[k]), num(a[k]))
    count = lambda k: int(a[k])
    need(
        0 <= count("second") <= count("first")
        and count("first") + count("second") == count("btc_adds"),
        "Additions",
    )
    need(
        (a["levels"] != "Z" or count("first") == 0)
        and (a["levels"] == "W" or count("second") == 0),
        "Depth",
    )
    need(
        max(abs(num(control[x])) for x in ("net_error", "gross_error")) < 1e-6,
        "Ledger drift",
    )
    equal(num(control["net"]), num(a["BTC01"]))
    return {
        **subset(
            r,
            "ending closed_cny open_cny net_pct annual_pct dd_pct off_ending off_closed off_dd_pct gross_pct fees funding first second BTC01 CM01 US01 cn_ending",
        ),
        "trough": r["trough"],
        "halt": r["cn_halt"] == "True" or r["off_halt"] == "True",
        "protected": count("protected"),
    }


def check_layers(base, rows):
    pairs = ["L-Z", "W-Z", "W-L"]
    tests = unique(
        read(base, "追加汇总"),
        "pair plan timing exit_mode",
        product(pairs, ROLES, QUOTES, "UV"),
    )
    for (pair, p, t, s), v in tests.items():
        i, j = pair.split("-")
        top, basekey = p + t + s + LEVELS[i], p + t + s + LEVELS[j]
        changes = []
        for gp in core.SPAN:
            a, b = rows[(*gp, top)], rows[(*gp, basekey)]
            changes.append(
                [a[c] - b[c] for c in ("off_ending", "off_closed", "off_dd_pct")]
            )
        equal(num(v["paths"]), len(changes))
        for d, col in enumerate(("wins", "realized_wins", "draws_deeper")):
            equal(num(v[col]), sum(c[d] > 1e-7 for c in changes))
        equal(num(v["median_gain"]), median(c[0] for c in changes))


def protection(base):
    hours = unique(
        read(base, "触发小时"),
        "source hit",
        {(r["source"], r["hit"]) for r in read(base, "越界压力")},
    )
    need(len(hours) == 17 and len({h[:10] for _, h in hours}) == 10, "Coverage")
    entries = list(read(base, "越界压力"))
    need(len(entries) == 344, "Repeated samples")
    for k, r in hours.items():
        q = [x for x in entries if (x["source"], x["hit"]) == k]
        equal(num(r["paths"]), len(q))
        equal(max(num(v["adverse_bp"]) for v in q), num(r["worst_bp"]))
        need(all(num(v["remaining"]) == 0 for v in q), "Unfinished stop")
    return [
        {"site": s, "time": t[:16], **subset(r, "paths worst_bp max_pressure_pct")}
        for (s, t), r in sorted(hours.items(), key=lambda item: item[0][1])
    ]


def load_data(base=BASE):
    fixed = set(CODE) | set(AUX)
    items = unique(
        (r for r in read(base, "总权益") if r["plan"] in fixed),
        KEY + "plan",
        require_grid(fixed),
    )
    expected = [gp + f for gp, f in product(core.SPAN, CODE.values())]
    ledgers = unique(read(base, "保护账户"), KEY + FLAGS, expected)
    controls = unique(read(base, "逐笔复核"), KEY + FLAGS, expected)
    rows = {}
    for k, r in items.items():
        validate_period(r)
        if k[-1] in CODE:
            idx = (*k[:3], *CODE[k[-1]])
            rows[k] = reconcile(r, ledgers[idx], controls[idx])
        else:
            rows[k] = subset(
                r,
                "net_pct dd_pct closed_cny cn_ending off_ending off_closed BTC01 CM01 US01",
            )
    months = month_ends(base, items, rows, ledgers)
    check_layers(base, rows)
    result = {}
    for gp in core.SPAN:
        q = {code: rows[(*gp, code)] for code in (*CODE, *AUX)}
        equal(q["ABCU"]["net_pct"], q["V"]["net_pct"])
        equal(q["AB"]["net_pct"], q["MB"]["net_pct"])
        result[core.name(gp)] = {"days": months[gp], "rows": q}
    return {"groups": result, "touch": protection(base)}


def render(base=BASE):
    template = TEMPLATE.read_text(encoding="utf8")
    need(template.count("__ARCHIVE727__") == 1, "Malformed template")
    source = TEMPLATE.with_name("permits723.html").read_text(encoding="utf8")
    style = source.split("<style>", 1)[1].split("</style>", 1)[0]
    need(template.count("__REPORT_STYLE__") == 1 and ":root" in style, "Missing style")
    template = template.replace("__REPORT_STYLE__", style.strip())
    data = json.dumps(
        load_data(base), separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return template.replace("__ARCHIVE727__", data.replace("<", "\\u003c"))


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
    print("Validated 7.27", len(html.encode("utf8")), "bytes")
