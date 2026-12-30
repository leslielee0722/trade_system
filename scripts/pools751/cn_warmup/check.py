"""Check the exported evidence independently of private research modules."""

from pathlib import Path
import pandas as pd
import numpy as np

doc = Path("交易思路/回测报告/2026-12-30-继续探索51/A股预热")
out = Path("reports/pools751/cn_warmup")


def load(path):
    return pd.read_csv(path, parse_dates=["date"]).set_index("date")


equity = load(doc / "equity.csv")
signals = load(doc / "signals.csv")
z = load(out / "index_check.csv")
assert len(z) == 1458 and z.index.is_unique and z.index.is_monotonic_increasing
assert z.index[244:].equals(equity.index)
assert equity.index.year.min() == 2012 and equity.index.year.max() == 2016
ends = equity.groupby(equity.index.to_period("M")).tail(1).index[:-1]
assert ends.equals(signals.index) and len(ends) == 59
for col in ["official", "tencent"]:
    prev = z[col].shift(1)
    mean = z[col].shift(2).rolling(120).mean()
    assert mean.loc[ends].notna().all()
    assert (prev > mean).loc[ends].equals(signals.allow)
assert signals.allow.sum() == 34
v = pd.read_csv(doc / "verdict.csv").query("rule=='top16'").set_index("cost")
a = pd.read_csv(doc / "accounts.csv").set_index(["name", "cost"])
for c in [1, 2]:
    p = equity[[f"base_{c}", f"gate_{c}"]]
    annual = p.groupby(p.index.year).last()
    annual = annual / annual.shift().fillna(200000) - 1
    y = annual.iloc[:, 1].idxmax()
    dd = (1 - p / p.cummax().clip(lower=200000)).max() * 100
    gain = (p.iloc[-1] / 200000 - 1) * 100
    cycles = pd.read_csv(doc / f"cycles_{c}.csv")
    np.testing.assert_allclose(
        cycles.loc[cycles.reason.ne("open"), "net"].sum(),
        a.loc[("gate", c), "stock_closed"],
    )
    for j, n in enumerate(["base", "gate"]):
        row = a.loc[(n, c)]
        np.testing.assert_allclose(
            [gain.iloc[j], dd.iloc[j], row.stock_closed + row.fund_closed],
            [row.return_pct, row.dd, row.closed],
        )
    np.testing.assert_allclose(
        [
            gain.diff().iloc[-1],
            dd.diff().iloc[-1],
            a.loc[("gate", c), "closed"] - a.loc[("base", c), "closed"],
            (annual.iloc[:, 1] > annual.iloc[:, 0]).sum(),
            y,
            (annual.drop(y) + 1).prod().diff().iloc[-1] * 100,
        ],
        v.loc[
            c, ["delta_pp", "dd_delta_pp", "closed_delta", "wins", "best", "ex_best_pp"]
        ].astype(float),
    )
    assert not v.loc[c, "passed"] and gain.iloc[1] < gain.iloc[0]
print("两档主检复核一致")
