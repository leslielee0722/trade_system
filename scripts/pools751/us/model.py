"""Filter U1 tickets at signal close, leaving ranking and execution untouched."""

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.pools74.offshore.panels import U, lag, m, move
from scripts.pools76.joint import check

ROOT = Path("交易思路/回测报告/2026-12-30-继续探索51/美股信号")
CODE = Path("scripts/pools751/us")
OUT = Path("reports/pools751/us")


def screen(panel):
    d = panel.d
    check(
        d.market == U
        and d.fits
        and d.source == "members"
        and str(d.dates[-1].date()) <= "2016-12-31",
        "Training only",
    )
    days = np.asarray(d.day)
    start = max(0, d.dates.searchsorted("2012-01-01") - 1)
    now = np.full(len(panel.x), np.nan)
    past = now.copy()
    for a, b in zip(d.offsets[:-1], d.offsets[1:]):
        idx = a + np.flatnonzero(d.valid[a:b])
        idx = idx[max(0, days[idx].searchsorted(start) - 180) :]
        check(np.all(np.diff(days[idx]) > 0), "Stock clock")
        now[idx] = move(panel.x[idx, m.CL], 60)
        past[idx] = lag(now[idx], 20)
    kept = {}
    rows = []
    for i, group in sorted(panel.signals[1].items()):
        for t in group:
            j = t.row
            price = panel.x[j, m.CL]
            check(days[j] == i and t.side == 1 and price > now[j], "U1")
            retain = now[j] > past[j]
            if retain:
                kept.setdefault(i, []).append(t)
            rows.append(
                {
                    "signal": d.dates[i],
                    "symbol": t.symbol,
                    "close": price,
                    "ma60": now[j],
                    "prior": past[j],
                    "keep": retain,
                }
            )
    audit = pd.DataFrame(rows)
    check(0 < audit.keep.sum() < len(audit), "No useful signal")
    return kept, audit
