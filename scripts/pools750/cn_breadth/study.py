"""Fit only. Run as a module from the repository root."""

from pathlib import Path
import pandas as pd
import numpy as np
import scripts.pools739.cnactive.study as q
from scripts.pools745.cn.screen import snapshot
from scripts.pools735.cnportfolio.engine import SEED
from unittest.mock import patch

out = Path("reports/pools750/cn_breadth")
with patch.object(q, "save", lambda *a: None):
    x, v, plan, grid, actions, ratio, ctr, *_ = q.data("fit")
days = pd.DatetimeIndex(ctr.date.unique()).sort_values()
assert (
    len(days) == 1214
    and x.panel.fits
    and days[-1] == x.dates[-1] == pd.Timestamp("2016-12-30")
)
first, last = x.dates.get_indexer(days[[0, -1]])
assert x.dates[first : last + 1].equals(days) and days[0] == pd.Timestamp("2012-01-04")
a = pd.read_csv(
    out / "csindex.csv", parse_dates=["日期"], dtype={"指数代码": str}
).set_index("日期")
b = pd.read_csv(out / "tencent.csv", parse_dates=["date"]).set_index("date")
assert (
    a["指数代码"].eq("000985").all()
    and a.index[1:].equals(days)
    and a.index[0] == pd.Timestamp("2012-01-01")
    and b.index.equals(days)
)
z = pd.DataFrame({"official": a.loc[days, "收盘"], "tencent": b.close}, index=days)
z["difference"] = z.official - z.tencent
assert (
    z.difference.abs().max() < 0.010001
    and z.difference.ne(0).sum() == 38
    and z.official.gt(0).all()
)
for file, col, k in [("csindex", "收盘", "official"), ("tencent", "close", "tencent")]:
    ref = pd.read_csv(
        out / "source" / (file + "_full_fit.csv"), parse_dates=["dt"]
    ).set_index("dt")
    assert ref.index.equals(days) and ref[col].eq(z[k]).all()
z["prev"] = z.official.shift(1)
z["mean120"] = z.official.shift(2).rolling(120).mean()
z["allow"] = z.prev > z.mean120
assert z.mean120.isna().sum() == 121
z.to_csv(out / "index_check.csv")
flags = q.p.data.states(ratio, "20_rebound_fast", days)
stats = []
navs = {}


def simulate(name, ranks, cost):
    d, s, f, r, b, h = q.run(
        x, ranks, first, last, plan, cost, days, grid, actions, flags, "R", None
    )
    assert days.equals(pd.DatetimeIndex(d.date))
    if name == "M":
        old = pd.read_parquet(
            q.CACHE / "fit/daily.parquet",
            filters=[("mode", "==", "M"), ("cost", "==", cost)],
        )
        pd.testing.assert_frame_equal(
            old[d.columns].reset_index(drop=True),
            d.reset_index(drop=True),
            check_dtype=False,
            check_exact=True,
        )
    loc = out / f"{name}_{cost}"
    loc.mkdir(exist_ok=True)
    for k, g in dict(s, daily=d, etf=f, rights=r, limits=b, diagnostic=h).items():
        g.to_parquet(loc / (k + ".parquet"), index=False)
    navs[name, cost] = d.set_index("date").equity
    stats.append(
        dict(
            name=name,
            cost=cost,
            return_pct=100 * (d.equity.iloc[-1] / SEED - 1),
            stock_closed=d.stock_closed.iloc[-1],
            fund_closed=d.fund_closed.iloc[-1],
            **q.stats(d),
        )
    )


for c in [1, 2]:
    simulate("M", v["M"], c)

ends = days[np.flatnonzero(days[:-1].to_period("M") != days[1:].to_period("M"))]
assert len(ends) == 59
picks = pd.read_csv(
    "reports/pools745/cn/训练候选持仓.csv", parse_dates=["signal_date"]
).query("rule=='M_12-1_top16'")
assert pd.DatetimeIndex(picks.signal_date.unique()).equals(ends)
idx = {s: i for i, s in enumerate(x.panel.symbols)}
base, gate = {}, {}
for t, g in picks.groupby("signal_date"):
    i = x.dates.get_loc(t)
    key = (i, plan.family, plan.recover)
    chosen = [idx[s] for s in g.symbol]
    assert g["slot"].tolist() == list(range(1, 17))
    pool, order, _ = snapshot(x.panel, i)
    assert order[:16] == chosen
    base[key] = order[:16]
    if z.allow[t]:
        gate[key] = chosen
picks.join(z, on="signal_date").to_csv(out / "signals.csv", index=False)
for c in [1, 2]:
    for k, ranks in [("base", base), ("gate", gate)]:
        simulate(k, (ranks, v["M"][1]), c)
assert (z.allow == (z.tencent.shift(1) > z.tencent.shift(2).rolling(120).mean())).all()
an = []
verdict = []
for label, rank, dates in [
    ("top16", base, ends),
    ("M", v["M"][0], pd.DatetimeIndex([x.dates[k[0]] for k in v["M"][0]])),
]:
    for cost in [1, 2]:
        if label == "M":
            simulate(
                "M_filtered",
                ({k: u for k, u in rank.items() if z.allow[x.dates[k[0]]]}, v["M"][1]),
                cost,
            )
        keys = ["M", "M_filtered"] if label == "M" else ["base", "gate"]
        pair = pd.DataFrame({k: navs[k, cost] for k in keys})
        assert pair.notna().all().all()
        year = pair.groupby(pair.index.year).last()
        annual = 100 * (year / year.shift().fillna(SEED) - 1)
        annual.columns = ["base", "filtered"]
        assert list(annual.index) == list(range(2012, 2017))
        best = annual.filtered.idxmax()
        drop = ((1 + annual.drop(best) / 100).prod() - 1) * 100
        an.append(annual.assign(rule=label, cost=cost))
        a1, a2 = [
            next(s for s in stats if s["name"] == k and s["cost"] == cost) for k in keys
        ]
        rec = dict(
            rule=label,
            cost=cost,
            months=len(dates),
            paired=z.loc[dates].mean120.count(),
            allowed=z.loc[dates].allow.sum(),
            delta_pp=a2["return_pct"] - a1["return_pct"],
            closed_delta=a2["closed"] - a1["closed"],
            dd_delta_pp=a2["dd"] - a1["dd"],
            wins=(annual.filtered > annual.base).sum(),
            best=best,
            ex_best_pp=drop.filtered - drop.base,
        )
        rec["passed"] = (
            rec["paired"] >= 0.9 * len(dates)
            and rec["delta_pp"] > 0
            and rec["closed_delta"] > 0
            and rec["dd_delta_pp"] <= 0
            and rec["wins"] >= 4
            and rec["ex_best_pp"] > 0
        )
        verdict.append(rec)
pd.concat(an).to_csv(out / "annual.csv", index_label="year")
pd.DataFrame(verdict).to_csv(out / "verdict.csv", index=False)
pd.DataFrame(stats).to_csv(out / "accounts.csv", index=False)
