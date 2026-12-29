"""Rebuild the offline market comparison using committed ledgers only."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from itertools import chain, product
from pathlib import Path

if __package__:
    from . import render_protection727 as prior
else:
    import render_protection727 as prior

core = prior.core
read, need, equal, unique, num = core.read, core.need, core.equal, core.unique, core.num
BASE = (
    Path(__file__).resolve().parents[1]
    / "交易思路/回测报告/2026-12-30-被动超限与新仓准入"
)
TEMPLATE = Path(__file__).with_name("allocation736.html")
PAGE = "被动超限与新仓准入.html"
ARMS = ("BCU", "BC", "BU", "B")
TRIALS = tuple(product("OH", prior.ROLES, ARMS))
CODE = tuple(f"B{v}{p}_{a}" for v, p, a in TRIALS)
EXTRA = (
    "O",
    "P",
    "V",
    "R",
    "N",
    "H",
    "F",
    "C",
    "E",
    "RJ",
    "HJ",
    "CJ",
    "FJ",
    "EJ",
    "RX",
    "HX",
    "CX",
    "FX",
    "MW",
    "MO",
    "MR",
    "MD",
    "TW",
    "TO",
    "TR",
    "TD",
)
KEY = "source start cost plan"
INDEX = "source start cost volume plan arm"
GRID = tuple((*s, *trial) for s, trial in product(core.SPAN, TRIALS))
OLD = {
    "2026-12-30-持有收益与市场参与": (
        "O",
        "K",
        "H",
        "BIN",
        "BIW",
        "MS",
        "MO",
        "TS",
        "TO",
    ),
    "2026-12-30-择时与可比风险": ("T", "F", "P", "D", "BCW", "BSW", "BCF", "BSF"),
    "2026-12-30-时钟与市场机会": (
        "B",
        "O",
        "BJF_B",
        "BJF_O",
        "BJW_B",
        "BJW_O",
        "MK",
        "MW",
    ),
}


def tag(k):
    return (*k[:3], "B" + k[3] + k[4] + "_" + k[5])


def records(base):
    gates = unique(read(base, "逐户核对"), INDEX, GRID)
    tail = unique(read(base, "持仓尾部"), INDEX, GRID)
    released = unique(
        chain(read(base, "发布复核OKX"), read(base, "发布复核Binance")), INDEX, GRID
    )
    minutes = unique(read(base, "分钟账户"), INDEX, GRID)
    old = {k for k, g in gates.items() if g["prior_status"] == "failed"}
    need(len(old) == 91 and all(k[-1] == "BU" for k in old), "Historical failure count")
    witness = unique(read(base, "旧拒绝逐笔"), INDEX, old)
    for r in witness.values():
        need(
            r["matched"] == "True"
            and r["allowed"] == r["submitted"] == "False"
            and num(r["max_error"]) == 0,
            "Prior failure not reproduced",
        )
    counts = Counter()
    dates = set()
    for r in read(base, "拦截与封锁"):
        k = tuple(r[z] for z in INDEX.split())
        need(
            k in gates and r["submitted"] == "False" and num(r["confirmed"]) == 0,
            "Blocked bid filled",
        )
        if r["shadow"] == "True":
            need(not r["reasons"], "Duplicate cause")
            counts[k, "shadow"] += 1
        else:
            dates.add((k[0], r["date"], r["symbol"]))
            reason = r["reasons"]
            need(
                k in old
                and reason in ("btc_fee", "btc_prior")
                and num(r["btc_room"]) < 0,
                "Unexplained decline",
            )
            counts[k, reason] += 1
    need(len(dates) == 60 and sum(counts.values()) == 1739, "Duplicate dates")
    result = {}
    for k, m in minutes.items():
        g, t, d = gates[k], tail[k], released[k]
        need(
            g["prior_status"] in {"failed", "complete"}
            and (g["exact"] == "True") == (k not in old),
            "Changed old path",
        )
        for f in ("profit", "closed", "open_net", "dd_pct"):
            equal(num(m[f]), num(g[f]))
        equal(num(m["profit"]), num(m["closed"]) + num(m["open_net"]))
        equal(num(m["equity"]), num(d["ending"]))
        for x, y in (
            ("restarts", "restores"),
            ("fills", "fills"),
            ("triggers", "tickets"),
            ("active_days", "days"),
        ):
            equal(num(m[x]), num(d[y]))
        prior_count = counts[k, "btc_prior"]
        fee_count = counts[k, "btc_fee"]
        equal(num(g["blocked"]), prior_count + fee_count)
        equal(num(g["shadow"]), counts[k, "shadow"])
        for f in ("orders", "blocked"):
            equal(num(g[f]), num(d[f]))
        need(
            num(g["orders"]) >= sum(num(g[e]) for e in ("blocked", "shadow", "fills")),
            "Impossible submissions",
        )
        need(m["halt"] == m["pending"] == "False", "Unresolved positions")
        equal(num(t["active_hours"]), num(m["active_hours"]))
        for name, limit in (("risk", 0.08), ("btc", 0.9), ("gross", 0.98)):
            need(
                0 <= num(m["peak_entry_" + name]) <= limit + 1e-9
                and 0
                <= num(t[name + "_hours"])
                <= num(t["tail_hours"])
                <= num(t["active_hours"]),
                "Exposure",
            )
        for name, s in (("cm", "C"), ("us", "U")):
            if s not in k[-1]:
                equal(num(m[name]), 0)
                equal(num(m[name + "_opens"]), 0)
        data = prior.subset(g, "orders blocked shadow fills")
        data.update(prior.subset(t, "tail_hours active_hours risk_peak"))
        for metric in ("btc", "gross"):
            peak = t[metric + "_peak"]
            need(bool(peak) == bool(num(t[metric + "_hours"])), "Missing crossing")
            data[metric + "_peak"] = round(num(peak), 7) if peak else None
        data.update(
            prior.subset(
                m,
                "peak_entry_risk peak_entry_gross peak_entry_btc cm_opens us_opens registered received triggers through25"
                if k[1] < "2026"
                else "peak_entry_risk peak_entry_gross peak_entry_btc cm_opens us_opens registered received triggers",
            )
        )
        data.update(passive=prior_count, fee_count=fee_count, recovered=k in old)
        result[tag(k)] = data
    for field, n in [
        ("passive", 1471),
        ("fee_count", 3),
        ("orders", 30759),
        ("shadow", 265),
    ]:
        equal(sum(d[field] for d in result.values()), n)
    return result, {tag(k): r for k, r in minutes.items()}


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
            r = records[k]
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


def checks(base, items):
    pairs = {("BCU", "BC"), ("BU", "B"), ("BC", "B"), ("BCU", "BU")}
    wanted = {
        (*s, "B" + v + p + "_" + a, "B" + v + p + "_" + b)
        for s, v, p, (a, b) in product(core.SPAN, "OH", prior.ROLES, pairs)
    }
    source = unique(
        (
            r
            for r in read(base, "同日差额")
            if (*core.group(r), r["plan"], r["base"]) in wanted
        ),
        KEY + " base",
        wanted,
    )
    for (*gp, left, right), row in source.items():
        a, b = (items[(*gp, c)] for c in (left, right))
        for f, v in [
            ("profit", "ending"),
            ("closed_cny", "closed_cny"),
            ("open_cny", "open_cny"),
            ("BTC01", "BTC01"),
            ("US01", "US01"),
            ("CM01", "CM01"),
        ]:
            equal(num(row[f]), num(a[v]) - num(b[v]))
        if left.endswith("U") and not right.endswith("U"):
            need(
                num(row["profit"]) < 0 and num(row["closed_cny"]) < 0,
                "Changed US contrast",
            )
            if gp[1] < "2026":
                equal(num(row["pre2026"]), 0)


def history(base):
    previous = {k: {} for k in core.SPAN}
    for i, (folder, plans) in enumerate(OLD.items(), 732):
        seen = set()
        for r in read(base.parent / folder, "总权益"):
            k = core.group(r)
            p = r["plan"]
            if p in plans:
                name = f"{i}-{p}"
                need(
                    name not in previous[k] and k in core.SPAN,
                    "Duplicate older control",
                )
                prior.validate_period(r)
                previous[k][name] = prior.subset(r, "net_pct dd_pct closed_cny")
                seen.add((*k, p))
        wanted = {
            k
            for k in prior.require_grid(plans)
            if not (k[1] == "2017-01-01" and k[-1] == "BIN")
        }
        need(seen == wanted, "Gap in earlier comparisons")
    return previous


def load_data(base=BASE):
    items = unique(read(base, "总权益"), KEY, prior.require_grid((*CODE, *EXTRA)))
    checks(base, items)
    rows, minute = records(base)
    earlier = history(base)
    for key, r in items.items():
        prior.validate_period(r)
        if key in rows:
            a = minute[key]
            for x, y in (
                ("off_ending", "equity"),
                ("off_closed", "closed"),
                ("off_dd_pct", "dd_pct"),
                ("fees", "fees"),
                ("funding", "funding"),
                ("first", "first"),
                ("second", "second"),
                ("off_fills", "fills"),
                ("BTC01", "btc"),
                ("CM01", "cm"),
                ("US01", "us"),
            ):
                equal(num(r[x]), num(a[y]))
            rows[key].update(
                prior.subset(
                    r,
                    "ending net_pct annual_pct dd_pct off_dd_pct closed_cny open_cny off_ending cn_ending off_closed BTC01 CM01 US01 BTC01_closed CM01_closed US01_closed gross_pct fees funding first second",
                )
            )
        else:
            earlier[key[:3]]["736-" + key[-1]] = prior.subset(
                r, "net_pct dd_pct closed_cny"
            )
    months = series(base, items, rows, minute)
    groups = {
        core.name(gp): {
            "rows": {p: rows[(*gp, p)] for p in CODE},
            "days": months[gp],
            "old": earlier[gp],
        }
        for gp in core.SPAN
    }
    return {"groups": groups}


def render(base=BASE):
    template = TEMPLATE.read_text(encoding="utf8")
    need(template.count("__ARCHIVE736__") == 1, "Malformed template")
    source = TEMPLATE.with_name("permits723.html").read_text(encoding="utf8")
    style = source.split("<style>", 1)[1].split("</style>", 1)[0]
    need(template.count("__REPORT_STYLE__") == 1 and ":root" in style, "Missing style")
    template = template.replace("__REPORT_STYLE__", style.strip())
    data = json.dumps(
        load_data(base), separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return template.replace("__ARCHIVE736__", data.replace("<", "\\u003c"))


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
    print("Validated 7.36", len(html.encode("utf8")), "bytes")
