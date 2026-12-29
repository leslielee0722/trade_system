"""Synthetic inputs, including equality, unknown trend and one-sided triggers."""

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from test_shadow714 import (
    DT,
    T0,
    SyntheticTape,
    channel_data,
    clone,
    step,
    synthetic_data,
    view,
)

from quant_system.strategies.pools74 import forward
from quant_system.strategies.pools74 import permits as pt
from quant_system.strategies.pools74.swaps import B, C, signal


def history(root, cfg, day):
    data = synthetic_data(root, cfg, day)
    x = data[B, "BTC"]
    data[B, "BTC"] = pt.PermitSignal(
        **vars(x), previous_side=1, previous_z=0.0, traded=True
    )
    return data


def simulate(i, state=None, reader=history):
    return forward.advance(
        None,
        None,
        T0 + i * DT,
        state,
        history=synthetic_data,
        feed=SyntheticTape,
        channel_history=channel_data,
        permit_history=reader,
    )


@pytest.mark.parametrize("side", [-1, 1])
@pytest.mark.parametrize(
    ("z", "prev", "level"),
    [
        (0.5, 0.0, 0),
        (0.51, 0.5, 1),
        (1.5, 0.5, 1),
        (1.51, 1.5, 2),
        (2.0, 1.6, 0),
        (2.0, 0.0, 2),
    ],
)
def test_direction_and_strict_cross(side, z, prev, level):
    s = pt.PermitSignal(
        B,
        "BTC",
        100 + 2 * z * side,
        2.0,
        1e6,
        side,
        100.0,
        0,
        previous_side=side,
        previous_z=prev * side,
        traded=True,
    )
    assert s.code(True) == level * side
    assert s.code(False) == 0
    for clock in "WABF":
        one = s.select(clock)
        assert one.direct == (side if clock in "BF" and level == 2 else 0)
        assert one.early == (side if not one.direct and clock in "AF" and level else 0)
    assert not replace(s, traded=False).code(True)
    assert not replace(s, cap=0.0).code(True)
    assert not replace(s, atr=0.0).code(True)


@pytest.mark.parametrize("direction", [-1, 1])
def test_permission_requires_a_known_preceding_direction(direction):
    s = pt.PermitSignal(
        B,
        "BTC",
        100 + direction * 4.0,
        2.0,
        1e6,
        direction,
        100.0,
        0,
        previous_side=None,
        previous_z=direction * 2.0,
        traded=True,
    )
    assert not s.shift and not s.code(True)
    assert replace(s, previous_side=direction).code(True) == 0
    for last in (-direction, 0):
        f = replace(s, previous_side=last)
        assert f.shift and f.code(True) == 2 * direction
        assert f.select("A").early == direction
        assert f.select("B").direct == direction
    assert (
        replace(s, previous_side=direction, direct=direction).select("B").early
        == direction
    )


def test_previous_120th_close_matters_and_old_ledger_does_not_change():
    x = np.r_[np.full(81, 107.0), np.full(38, 90.0), 100.0, 102.0]
    d = pd.DataFrame(
        {"open": x, "high": x + 1, "low": x - 1, "close": x, "turnover": 10000.0},
        index=pd.date_range("2020-01-01", periods=len(x)),
    )
    s = pt.derive(B, "BTC", d)
    assert s.previous_side == -1 and s.side == 1 and s.previous_z > 1.5
    assert s.code(True) == 2
    assert pt.derive(B, "BTC", d.iloc[1:]).code(True) == 0
    assert pt.derive(B, "BTC", d.iloc[2:]) is None
    assert pt.derive(C, "XAU", d) == signal(C, "XAU", d)
    assert pt.decode(vars(s)) == s
    d.iloc[0, 1] = 0
    with pytest.raises(ValueError):
        pt.derive(B, "BTC", d)


def test_no_historical_fills_or_impact_on_older_snapshots():
    past = step(4, step(0))
    unchanged = clone(past)
    updated = simulate(4.5, past)
    assert clone(past) == unchanged
    assert {k: clone(updated[k]) for k in unchanged} == unchanged
    data = updated["permit_study"]
    assert data["start"] == (T0 + 4.5 * DT).isoformat()
    assert not data["fills"] and len(data["accounts"]) == 8
    end = simulate(85, updated)
    assert all(t["date"] > "2026-10-07" for t in end["permit_study"]["fills"])
    assert simulate(85, end) is end
    assert clone(simulate(85, clone(simulate(29, updated)))) == clone(end)
    assert list(pt.PLANS) == [r["id"] for r in view(end)["permit_study"]["books"]]


def test_budget_and_signal_attribution_with_real_clock():
    start = simulate(0)
    state = simulate(55, start)
    a = view(state)
    budgets = {b["id"]: b for b in a["budget_study"]["books"]}
    books = {b["id"]: b for b in a["permit_study"]["books"]}
    for new, old in [("IW", "W2"), ("JW", "J2")]:
        for k in [
            "equity",
            "closed",
            "btc",
            "us",
            "commodity",
            "adds",
            "fees",
            "funding",
            "fills",
        ]:
            assert books[new][k] == budgets[old][k]
    assert books["IW"]["equity"] != books["JW"]["equity"]


def test_only_new_opportunity_loads_hour_one():
    def alternate(root, cfg, day):
        q = history(root, cfg, day)
        q[B, "BTC"] = replace(q[B, "BTC"], direct=0, previous_side=-1, previous_z=2.0)
        return q

    a = simulate(2, simulate(0, reader=alternate), alternate)
    f = a["permit_study"]["fills"]
    opened = {t["plan"] for t in f if t["market"] == B and t["action"] == "open"}
    assert opened == {r for r in pt.PLANS if r[1] != "W"}
    assert not any(t["market"] == B and t["plan"][1] == "W" for t in f)


@pytest.mark.parametrize(
    "kind",
    [
        "rate",
        "levels",
        "role",
        "clock",
        "date",
        "duplicate",
        "direction",
        "history",
        "version",
        "qty",
        "nav",
    ],
)
def test_bad_transition_is_quarantined(kind):
    s = clone(simulate(49, simulate(0)))
    h = s["permit_study"]
    row = h["accounts"][0]
    if kind == "rate":
        row["btc_k"] = 1.6
    if kind == "levels":
        row["levels"] = 1
    if kind == "role":
        row["role"] = "IF"
    if kind == "clock":
        row["entry_clock"] = "B"
    if kind == "date":
        h["signal_day"] = "1999-01-01"
    if kind == "duplicate":
        h["signals"].append(h["signals"][0])
    if kind == "direction":
        next(r for r in h["signals"] if r["market"] == B)["previous_side"] = True
    if kind == "history":
        h["nav"][0]["changed"] = "false"
    if kind == "version":
        h["version"] = "7.22"
    if kind == "qty":
        h["fills"][0]["quantity"] = -1
    if kind == "nav":
        h["nav"][-1]["original"] = 99
    a = view(s)
    assert a["permit_error"] and "permit_study" not in a and "budget_study" in a
    x = simulate(52, s)
    assert x["permit_error"] and x["permit_study"] == h
    assert x["cursor"] > h["cursor"] and x["budget_study"]["cursor"] == x["cursor"]
