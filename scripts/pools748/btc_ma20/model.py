"""Change only the BTC exit line during the original daily close handler."""

from contextlib import contextmanager
from pathlib import Path

import numpy as np

from scripts.pools74.offshore import execution
from scripts.pools74.offshore.panels import EXIT, B, m, move
from scripts.pools76.joint import check

ROOT = Path("交易思路/回测报告/2026-12-30-继续探索48/BTC退出")
CODE = Path("scripts/pools748/btc_ma20")
OUT = Path("reports/pools748/btc_ma20")


def line20(panel):
    d = panel.d
    check(
        d.fits and len(d.symbols) == 1 and str(d.dates[-1].date()) == "2016-12-31",
        "Fit BTC",
    )
    valid = np.flatnonzero(d.valid)
    days = np.asarray(d.day)[valid]
    lo = max(0, d.dates.searchsorted("2012-01-01") - 1)
    idx = valid[max(0, days.searchsorted(lo) - 180) :]
    close = panel.x[idx, m.CL]
    np.testing.assert_array_equal(move(close, 40), panel.ma[40][idx])
    line = np.full(len(panel.x), np.nan)
    line[idx] = move(close, 20)
    return line


@contextmanager
def observe(candidate, events):
    original = execution.at_close
    calls = set()
    line = None

    def at_close(book, date, panel, i, *, daily=False):
        nonlocal line
        if panel.market != B or i is None:
            return original(book, date, panel, i, daily=daily)
        check(not daily and date not in calls and panel.d.dates[i] == date, "BTC clock")
        calls.add(date)
        check(EXIT[panel.k][book.modes[B]] == 40, "Exit line")
        if line is None:
            line = line20(panel)
        base = panel.ma[40]
        for key, p in book.positions.items():
            if p.market != B or key in book.frozen:
                continue
            row = panel.row(i, p.symbol)
            if row < 0 or not panel.d.valid[row]:
                continue
            close = panel.x[row, m.CL]
            a = (close - base[row]) * p.side < 0
            b = (close - line[row]) * p.side < 0
            protected = bool(p.pending or (close - p.stop) * p.side <= 0)
            if a or b:
                events.append(
                    {
                        "date": date,
                        "side": p.side,
                        "close": close,
                        "ma40": base[row],
                        "ma20": line[row],
                        "stop": p.stop,
                        "protected": protected,
                        "delayed": a and not b and not protected,
                        "earlier": b and not a and not protected,
                    }
                )
        try:
            if candidate:
                panel.ma[40] = line
            original(book, date, panel, i, daily=daily)
        finally:
            panel.ma[40] = base

    execution.at_close = at_close
    try:
        yield calls
    finally:
        execution.at_close = original
