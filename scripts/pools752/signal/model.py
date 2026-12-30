from dataclasses import replace

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.pools74.offshore.panels import U, m
from scripts.pools76.joint import check

ROOT = Path("交易思路/回测报告/2026-12-30-继续探索52/境外信号")
CODE = Path("scripts/pools752/signal")
OUT = Path("reports/pools752/signal")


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
    score = np.full(len(panel.x), np.nan)
    for a, b in zip(d.offsets[:-1], d.offsets[1:]):
        idx = a + np.flatnonzero(d.valid[a:b])
        idx = idx[max(0, days[idx].searchsorted(start) - 180):]
        if len(idx) < 60:
            continue
        check(np.all(np.diff(days[idx]) > 0), "Stock clock")
        p = panel.x[idx, m.CL].astype(float)
        path = np.convolve(abs(np.diff(p)), np.ones(59), mode="valid")
        delta = p[59:] - p[:-59]
        score[idx[59:]] = delta / p[:-59] * abs(delta) / np.where(path > 0, path, 1)
    ranked, rows = {}, []
    for i, group in sorted(panel.signals[1].items()):
        ordered = sorted(group, key=lambda t: -score[t.row])
        ranked[i] = []
        for old, t in zip(group, ordered):
            check(days[t.row] == i and np.isfinite(score[t.row]), "clock or score")
            ranked[i].append(replace(t, rank=old.rank))
            rows.append(dict(signal=d.dates[i], symbol=t.symbol, score=score[t.row],
                             prior=t.rank, assigned=old.rank, changed=t.rank != old.rank))
    return ranked, pd.DataFrame(rows)
