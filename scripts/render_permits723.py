"""Build and independently check the 7.23 self-contained entry comparison."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from itertools import chain, product
from math import log
from pathlib import Path

if __package__:
    from . import render_budgets718 as audit
else:
    import render_budgets718 as audit

BASE = (
    Path(__file__).resolve().parents[1] / "交易思路/回测报告/2026-12-29-趋势启动和确认"
)
TEMPLATE = Path(__file__).with_name("permits723.html")
PAGE = "趋势启动和确认.html"
CNY, USD, FX, END = audit.CNY, audit.USD, audit.FX, audit.END
SPAN = audit.SPAN
read, unique, need, equal, num = (
    audit.read,
    audit.unique,
    audit.need,
    audit.equal,
    audit.num,
)
KEY = "source start cost "
ROLES = tuple(a + b for a, b in product("IJ", "WABF"))
PLANS = tuple(a + b for a, b in product(ROLES, "210"))
FOUR = ("IW", "IF", "JW", "JF")
CLOCKS = ("D", "P1", "M1", "M5", "S1", "K")
PAIRS = ("IF-IW", "JF-JW", "JF-IF", "JF-IW", "JW-IW")
TRAIN = [f"{y}-01-01" for y in range(2012, 2016)]
PREV = {
    "2026-12-29-首仓调额与盈利追加": ("BD", "BQ", "RV"),
    "2026-12-29-前单盈亏与共同持仓": ("BX", "BP", "BN"),
    "2026-12-29-四市场入场反证": ("BD", "BC", "CT", "UH"),
    "2026-12-29-方向许可与持仓周转": ("BC", "BF", "CV", "UR"),
}


def cols(row, names):
    return {k: round(num(row[k]), 6) for k in names.split()}


def expected(*sets):
    return {s + t for s in SPAN for t in product(*sets)}


def choose(base):
    rows = unique(
        read(base, "训练账户"),
        "plan start cost depth",
        product(ROLES, TRAIN, "12", "012"),
    )
    rank = unique(read(base, "训练排序"), "plan", ((p,) for p in ROLES))
    for r in rows.values():
        need(
            r["source"] == "train"
            and r["end"] == "2016-12-31"
            and r["stress"] == "base"
            and r["halt"] in ("True", "False"),
            "Training boundary",
        )
        equal(num(r["profit"]), num(r["ending"]) - USD)
        equal(num(r["profit"]), num(r["realized"]) + num(r["open_net"]))
    result = {}
    for plan in ROLES:
        r = rank[plan,]
        delta, closed, profits = [], [], []
        stops = 0
        for start, c in product(TRAIN, "12"):
            now = rows[plan, start, c, "2"]
            old = rows["IW", start, c, "2"]
            if start == TRAIN[0]:
                delta.append(num(now["ending"]) - num(old["ending"]))
                closed.append(num(now["realized"]) - num(old["realized"]))
                profits.append(num(now["profit"]))
            stops += now["halt"] == "True" and (
                start == TRAIN[0] or old["halt"] != "True"
            )
        eligible = not stops and min(delta) > 1e-6 and min(closed) > 1e-6
        need(str(eligible) == r["eligible"], "Eligibility")
        equal(num(r["halts"]), stops)
        equal(num(r["min_profit"]), min(delta))
        equal(num(r["min_closed"]), min(closed))
        equal(num(r["normal"]), profits[0])
        equal(num(r["double"]), profits[1])
        equal(
            num(r["score"]),
            sum(
                w * log(1 + x / USD)
                for w, x in zip((2 / 3, 1 / 3), profits, strict=True)
            ),
        )
        result[plan] = {**cols(r, "score normal double"), "ok": eligible}
    winner = max(
        (p for p in ROLES if result[p]["ok"]), key=lambda p: result[p]["score"]
    )
    need(winner == "JW", "Training choice")
    return result


def accounts(base):
    rows = unique(
        (r for r in read(base, "总权益") if r["plan"] in PLANS),
        KEY + "plan",
        expected(PLANS),
    )
    ids = {r["id"]: k for k, r in rows.items()}
    need(len(ids) == len(rows), "Duplicate monthly id")
    ms = defaultdict(dict)
    for r in read(base, "月末估值"):
        if r["plan"] not in PLANS:
            continue
        k = ids[r["id"]]
        need(
            audit.group(r) + (r["plan"],) == k and r["date"] not in ms[k], "Mixed month"
        )
        need(r["date"][:7] == r["period"] and r["end"] == END, "Bad month")
        equal(num(r["cn_gain"]) + FX * num(r["off_gain"]), num(r["profit"]))
        ms[k][r["date"]] = r
    risk = unique(
        (r for r in read(base, "持仓风险") if r["stress"] == "base"),
        KEY + "plan levels",
        expected(ROLES, "WLZ"),
    )
    for k, r in rows.items():
        q = r["plan"]
        gp = k[:3]
        need(
            r["end"] == END and r["cn"] == "V" and r["off"] == q and r["arm"] == "BCU",
            "Wrong sleeve",
        )
        equal(num(r["initial"]), CNY)
        cn, off = num(r["cn_ending"]), num(r["off_ending"])
        equal(cn, 200000 + num(r["cn_closed"]) + num(r["cn_open"]))
        equal(off, USD + num(r["off_closed"]) + num(r["off_open"]))
        equal(sum(num(r[x]) for x in ("BTC01", "CM01", "US01")), off - USD)
        equal(cn + FX * off, num(r["ending"]))
        equal(num(r["ending"]) - CNY, num(r["closed_cny"]) + num(r["open_cny"]))
        equal(num(r["closed_cny"]), num(r["cn_closed"]) + FX * num(r["off_closed"]))
        equal(100 * (num(r["ending"]) / CNY - 1), num(r["net_pct"]))
        equal(num(r["first"]) + num(r["second"]), num(r["adds"]))
        need(
            0 <= num(r["second"]) <= num(r["first"])
            and (q[2] == "2" or num(r["second"]) == 0)
            and (q[2] != "0" or num(r["first"]) == 0),
            "Pyramid level",
        )
        b = risk[gp + (q[:2], "ZLW"[int(q[2])])]
        need(
            num(b["entry_breaches"]) == 0
            and num(b["max_entry_risk"]) <= 8 + 1e-7
            and num(b["max_entry_gross"]) <= 98 + 1e-7,
            "Entry risk",
        )
        dates = list(audit.span(k[1]))
        need(sorted(ms[k]) == dates, "Missing or extra month")
        prev = CNY
        series = []
        for d in dates:
            m = ms[k][d]
            equal(prev + num(m["profit"]), num(m["ending"]))
            equal(num(m["ret_pct"]), 100 * num(m["profit"]) / prev)
            prev = num(m["ending"])
            series.append(round(prev, 3))
        equal(prev, num(r["ending"]))
        fields = "ending net_pct annual_pct dd_pct closed_cny open_cny off_closed off_open off_ending off_dd_pct gross_pct fees funding first second off_fills BTC01 CM01 US01 cn_ending cn_dd_pct"
        yield (
            gp,
            q,
            dates,
            {
                **cols(r, fields),
                **cols(b, "max_entry_risk max_daily_risk risk_days"),
                "trough": r["trough"],
                "halt": r["off_halt"] == "True" or r["cn_halt"] == "True",
                "months": series,
            },
        )


def execution(base, groups):
    mixed = unique(read(base, "分钟组合"), KEY + "plan timing", expected(FOUR, CLOCKS))
    rows = unique(
        chain(read(base, "分钟账户"), read(base, "双分钟账户")),
        KEY + "plan timing",
        expected(FOUR, CLOCKS),
    )
    pairs = unique(
        chain(
            read(base, "分钟策略差额"),
            ({**r, "timing": "K"} for r in read(base, "双分钟策略差额")),
        ),
        KEY + "pair timing",
        expected(PAIRS, CLOCKS),
    )
    for k, r in rows.items():
        gp = k[:3]
        p, t = k[3:]
        equal(num(r["profit"]), num(r["ending"]) - USD)
        equal(num(r["profit"]), num(r["realized"]) + num(r["open_net"]))
        equal(num(r["profit"]), sum(num(r[x]) for x in ("BTC01", "CM01", "US01")))
        need(r["end"] == END and r["levels"] == "W", "Wrong execution span")
        v = mixed[k]
        z = groups[gp]["plans"][p + "2"]
        equal(z["cn_ending"] + num(r["ending"]) * FX, num(v["ending"]))
        equal(num(v["ending"]) - CNY, num(v["closed_cny"]) + num(v["open_cny"]))
        equal(
            num(v["closed_cny"]),
            z["closed_cny"] + (num(r["realized"]) - z["off_closed"]) * FX,
        )
        equal(num(v["net_pct"]), 100 * (num(v["ending"]) / CNY - 1))
        need(v["end"] == END and 0 <= num(v["dd_pct"]) < 100, "Invalid daily series")
        if t == "D":
            equal(num(v["dd_pct"]), z["dd_pct"])
            equal(z["off_ending"], num(r["ending"]))
            equal(z["off_closed"], num(r["realized"]))
        groups[gp]["fills"][p + t] = {
            **cols(r, "profit realized dd_pct first second tickets orders"),
            "combined": cols(v, "net_pct annual_pct dd_pct closed_cny"),
            "halt": r["halt"] == "True",
        }
    for k, d in pairs.items():
        a, b = k[3].split("-")
        for c in [
            "profit",
            "realized",
            "open_net",
            "dd_pct",
            "BTC01",
            "CM01",
            "US01",
            "fees",
            "funding",
            "first",
            "second",
        ]:
            equal(
                num(d[c]),
                num(rows[k[:3] + (a, k[4])][c]) - num(rows[k[:3] + (b, k[4])][c]),
            )
    for c, value in zip(("tickets", "above1", "above5"), (3948, 993, 114), strict=True):
        equal(sum(num(r[c]) for k, r in rows.items() if k[-1] == "D"), value)


def detail(base, groups):
    r = unique(
        (
            r
            for r in read(base, "等风险比较")
            if r["mode"] == "primary" and r["plan"] == "JF" and r["base"] == "IW"
        ),
        KEY + "match",
        expected(("dd", "std", "gross")),
    )
    for k, row in r.items():
        for role, prefix in (("JF2", ""), ("IW2", "base_")):
            q = groups[k[:3]]["plans"][role]
            w = num(row[prefix + "weight"])
            need(0 < w <= 1, "Borrowed cash")
            equal((q["off_ending"] - USD) * w, num(row[prefix + "profit"]))
        equal(num(row["profit"]) - num(row["base_profit"]), num(row["diff"]))
        groups[k[:3]]["equal"][k[-1]] = cols(row, "diff closed_diff weight base_weight")
    rolls = unique(
        (r for r in read(base, "追加贡献") if r["mode"] == "primary"),
        KEY + "plan",
        expected(ROLES),
    )
    for k, row in rolls.items():
        a, b, c = [groups[k[:3]]["plans"][k[3] + j]["off_ending"] for j in "012"]
        for n, t in zip(
            ("profit", "no_add", "first", "second", "total"),
            (c - USD, a - USD, b - a, c - b, c - a),
            strict=True,
        ):
            equal(num(row[n]), t)
    links = unique(
        (
            r
            for r in read(base, "两步归因")
            if r["mode"] == "primary"
            and r["stress"] == "base"
            and r["depth"] == "2"
            and r["metric"] == "profit"
        ),
        KEY + "budget",
        expected(("I", "J", "both")),
    )
    for k, r in links.items():
        plans = groups[k[:3]]["plans"]
        roles = (
            ["IW", "IF", "JW", "JF"] if k[-1] == "both" else [k[-1] + x for x in "WABF"]
        )
        w, a, b, f = (plans[t + "2"]["off_ending"] for t in roles)
        equal(num(r["seed"]), (a - w + f - b) / 2)
        equal(num(r["direct"]), (b - w + f - a) / 2)
        equal(num(r["total"]), f - w)
        groups[k[:3]]["parts"][k[-1]] = cols(r, "seed direct")
    risks = unique(
        (r for r in read(base, "风险日期") if r["mode"] == "primary"),
        KEY + "plan",
        expected(ROLES),
    )
    replays = unique(read(base, "前向复演"), KEY + "role", expected(ROLES))
    for k, r in risks.items():
        z = groups[k[:3]]["plans"][k[-1] + "2"]
        tr = replays[k]
        equal(num(r["dd"]), z["off_dd_pct"])
        equal(num(tr["profit"]), z["off_ending"] - USD)
        equal(num(tr["closed"]), z["off_closed"])
        equal(num(tr["fills"]), z["off_fills"])
        equal(num(tr["forward_profit"]) - num(tr["profit"]), num(tr["close_delta"]))
        need(
            num(tr["position_err"]) == 0
            and max(num(tr["day_err"]), num(tr["fill_err"])) < 1e-6,
            "Unreconciled replay",
        )
        z.update(
            cols(r, "worst_day_pct worst_21_pct"),
            worst=r["worst_day"],
            timing=num(tr["close_delta"]),
        )
    for j, (folder, codes) in enumerate(PREV.items(), 19):
        old = unique(
            (
                r
                for r in read(base.parent / folder, "总权益")
                if r["plan"] in ("V", *codes) and r["arm"] == "BCU"
            ),
            KEY + "plan",
            expected(("V", *codes)),
        )
        for k, r in old.items():
            if k[3] == "V":
                equal(num(r["ending"]), groups[k[:3]]["plans"]["IW2"]["ending"])
            else:
                groups[k[:3]]["old"][str(j) + k[3]] = cols(r, "net_pct dd_pct")


def stresses(base, groups):
    q = [
        r
        for r in read(base, "同池差额")
        if r["plan"] == "JF" and r["base"] == "IW" and r["depth"] == "2"
    ]
    stressed = unique(
        (r for r in q if r["mode"] == "primary"),
        KEY + "stress",
        expected(("base", "tail", "summer", "thin")),
    )
    for k, r in stressed.items():
        g = groups[k[:3]]
        if k[3] == "base":
            for z, n in (
                ("off_ending", "profit"),
                ("off_closed", "realized"),
                ("off_dd_pct", "dd_pct"),
            ):
                equal(g["plans"]["JF2"][z] - g["plans"]["IW2"][z], num(r[n]))
        g["checks"][k[3]] = cols(r, "profit realized dd_pct")
    starts = [f"{2020 + i // 12}-{1 + i % 12:02d}-01" for i in range(4, 48)]
    months = unique(
        (r for r in q if r["mode"] == "month"),
        KEY.strip(),
        product(audit.GROUPS, starts, "12"),
    )
    proxy = unique(
        (r for r in q if r["mode"] == "proxy"),
        "start end cost",
        (
            (a, b, c)
            for a, b in (
                ("2017-01-01", "2021-12-31"),
                ("2017-01-01", END),
                ("2022-01-01", END),
                ("2023-12-25", END),
            )
            for c in "12"
        ),
    )
    for r in [*months.values(), *proxy.values(), *stressed.values()]:
        equal(num(r["profit"]), num(r["realized"]) + num(r["open_net"]))
        equal(num(r["profit"]), sum(num(r[c]) for c in ("BTC01", "CM01", "US01")))
        need(
            (r["both"] == "True") == (min(num(r["profit"]), num(r["realized"])) > 1e-6),
            "Joint improvements",
        )
    for site, c in product(audit.GROUPS, "12"):
        data = [cols(months[site, s, c], "profit realized dd_pct") for s in starts]
        for start in audit.STARTS:
            groups[site, start, c]["months"] = {
                "positive": sum(min(r["profit"], r["realized"]) > 0 for r in data),
                "worse": sum(r["dd_pct"] > 0 for r in data),
                "min": min(r["profit"] for r in data),
            }
    extra = [
        r
        for r in read(base, "异所单币")
        if r["cut"] == "full" and r["pair"] == "FW" and r["slot"] == "1"
    ]
    stats = [sum(int(r[k]) for r in extra) for k in ("n", "win", "complete")]
    need(stats == [26, 24, 20], "Other-site coverage")
    return {"/".join(k): cols(r, "profit realized dd_pct") for k, r in proxy.items()}


def load_data(base=BASE):
    groups = {
        k: {v: {} for v in ("plans", "fills", "parts", "equal", "checks", "old")}
        for k in SPAN
    }
    for k, p, ds, q in accounts(base):
        groups[k]["plans"][p] = q
        groups[k]["dates"] = ds
    execution(base, groups)
    detail(base, groups)
    proxy = stresses(base, groups)
    return {
        "train": choose(base),
        "groups": {audit.name(k): v for k, v in groups.items()},
        "proxy": proxy,
    }


def render(base=BASE):
    template = TEMPLATE.read_text(encoding="utf8")
    need(template.count("__ARCHIVE723__") == 1, "Missing report data")
    data = json.dumps(
        load_data(base), ensure_ascii=True, separators=(",", ":"), allow_nan=False
    )
    return template.replace("__ARCHIVE723__", data.replace("<", "\\u003c"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    result = render()
    if parser.parse_args().check:
        need((BASE / PAGE).read_text(encoding="utf8") == result, "Changed report")
    else:
        (BASE / PAGE).write_text(result, encoding="utf8")
    print("Validated 7.23", len(result.encode("utf8")), "bytes")
