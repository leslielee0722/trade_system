"""7.52 fit only. Run from root."""

from pathlib import Path
from unittest.mock import patch
import hashlib
import pandas as pd
import numpy as np
import scripts.pools739.cnactive.study as q
from scripts.pools745.cn.screen import snapshot, CL, field_at, valid_at
from scripts.pools735.cnportfolio.engine import SEED

doc = Path("交易思路/回测报告/2026-12-30-继续探索52/A股")
out = Path("reports/pools752/ashare")
assert (
    hashlib.sha256((doc / "事前约定.md").read_bytes()).hexdigest()
    == "17e8ac9f91098c16a74a64e51c90fb3132c3ff44160c76e86cad672fc29d90f4"
)
with patch.object(q, "save", lambda *a: None):
    x, v, plan, grid, actions, ratio, ctr, *_ = q.data("fit")
days = pd.DatetimeIndex(ctr.date.unique()).sort_values()
assert x.panel.fits and days[-1] == x.dates[-1] == pd.Timestamp("2016-12-30")
first, last = x.dates.get_indexer(days[[0, -1]])
assert (
    len(days) == 1214
    and days[0] == pd.Timestamp("2012-01-04")
    and x.dates[first : last + 1].equals(days)
)
flags = q.p.data.states(ratio, "20_rebound_fast", days)
ends = days[np.flatnonzero(days[:-1].to_period("M") != days[1:].to_period("M"))]
assert len(ends) == 59
p = x.panel
base, high, signals = {}, {}, []
for t in ends:
    i = x.dates.get_loc(t)
    assert i >= 252
    key = (i, plan.family, plan.recover)
    _, order, _ = snapshot(p, i)
    window = p.data.address[i - 252 : i - 20]
    close = field_at(p, window, CL)
    peak = np.where(valid_at(p, window), close, -np.inf).max(axis=0)
    score = close[-1] / np.where(peak > 0, peak, 1)
    assert np.isfinite(score[order]).all() and (peak[order] > 0).all()
    base[key] = order[:16]
    high[key] = sorted(order, key=lambda j: -score[j])[:16]
    for slot, (a, b) in enumerate(zip(base[key], high[key]), 1):
        signals.append([t, slot, p.symbols[a], p.symbols[b], score[b]])
pd.DataFrame(signals, columns=["date", "slot", "base", "high", "score"]).to_csv(
    out / "signals.csv", index=False
)
paired = sum(len(base[k]) == len(high[k]) == 16 for k in base)
stats, annual, verdict = [], [], []
nav = {}
for c in (1, 2):
    for name, rank in [("base", base), ("high", high)]:
        d, s, *_ = q.run(
            x,
            (rank, v["M"][1]),
            first,
            last,
            plan,
            c,
            days,
            grid,
            actions,
            flags,
            "R",
            None,
        )
        assert days.equals(pd.DatetimeIndex(d.date))
        if name == "base":
            old = pd.read_parquet(f"reports/pools750/cn_breadth/base_{c}/daily.parquet")
            pd.testing.assert_frame_equal(
                old, d.reset_index(drop=True), check_exact=True
            )
        s["cycles"].to_csv(out / f"{name}_{c}.csv", index=False)
        d.to_parquet(out / f"{name}_{c}.parquet")
        nav[name, c] = d.set_index("date").equity
        stats.append(
            dict(
                name=name,
                cost=c,
                return_pct=100 * (d.equity.iloc[-1] / SEED - 1),
                stock_closed=d.stock_closed.iloc[-1],
                fund_closed=d.fund_closed.iloc[-1],
                **q.stats(d),
            )
        )
    pair = pd.DataFrame({k: nav[k, c] for k in ("base", "high")})
    year = pair.groupby(pair.index.year).last()
    a = 100 * (year / year.shift().fillna(SEED) - 1)
    annual.append(a.assign(cost=c))
    best = a.high.idxmax()
    drop = ((1 + a.drop(best) / 100).prod() - 1) * 100
    b, h = stats[-2:]
    delta = h["return_pct"] - b["return_pct"]
    closed = h["closed"] - b["closed"]
    dd = h["dd"] - b["dd"]
    wins = (a.high > a.base).sum()
    ex = drop.high - drop.base
    passed = (
        paired >= 0.9 * 59
        and delta > 0
        and closed > 0
        and dd <= 0
        and wins >= 4
        and ex > 0
    )
    verdict.append(
        dict(
            cost=c,
            paired=paired,
            delta_pp=delta,
            closed_delta=closed,
            dd_delta_pp=dd,
            wins=wins,
            best=best,
            ex_best_pp=ex,
            passed=passed,
        )
    )
pd.DataFrame(stats).to_csv(doc / "accounts.csv", index=False)
pd.concat(annual).to_csv(doc / "annual.csv", index_label="year")
pd.DataFrame(verdict).to_csv(doc / "verdict.csv", index=False)
