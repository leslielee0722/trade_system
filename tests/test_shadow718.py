"""Synthetic closed-hour and restart tests for the entry budget experiment."""

import json
from dataclasses import replace
from math import isclose

import pytest
from test_shadow714 import DT, T0, SyntheticTape, clone, step, synthetic_data, view

from quant_system.strategies.pools74 import budgets as bd
from quant_system.strategies.pools74 import forward
from quant_system.strategies.pools74.swaps import B, C, U


def test_no_backfill_or_changes_to_existing_books():
    past = step(4, step(0))
    for k in ("budget_study", "budget_error"):
        past.pop(k)
    baseline = clone(past)
    cur = step(4.5, past)
    assert clone(past) == baseline
    assert {k: clone(cur[k]) for k in baseline} == baseline
    data = cur["budget_study"]
    assert data["start"] == (T0 + DT * 4.5).isoformat()
    assert not data["fills"]
    assert list(bd.PLANS) == [b["id"] for b in view(cur)["budget_study"]["books"]]
    fresh = step(81, cur)
    assert all(e["date"] > "2026-10-07" for e in fresh["budget_study"]["fills"])
    assert step(81, fresh) is fresh
    assert clone(fresh) == clone(step(81, clone(step(30, cur))))


def test_fixed_risk_factors_do_not_change_add_on_budget():
    for code in bd.PLANS:
        b = bd.BudgetPool(code)
        k = 1.5 if code[0] in "BJ" else 1.0
        j = 0.5 if code[0] in "NJ" else 1.0
        assert b.order_risk(B) == pytest.approx(k * 1950)
        assert b._entry_risk(C, 50000) == j * 500
        assert b._entry_risk(U, 50000) == 250
        b.probe = True
        assert b.order_risk(B) == pytest.approx(k * 975)
        b.probe = False
        assert b.enter(
            "2026-10-07", (B, "BTC"), 1, 100.0, 100.0, 2.0, 1e8, 0.001, 0.001, 0.0
        )
        assert b.order_risk(B) == pytest.approx(0.03 * b.equity)
        assert b.levels == int(code[-1])


def test_external_only_projection_and_original_matching():
    data = step(81, step(0))
    assert not data["budget_error"]
    public = view(data)
    report = public["budget_study"]
    assert not set(report).intersection(
        {"nav", "fills", "positions", "signals", "accounts"}
    )
    assert report["days"] == 3 and report["version"] == "7.18"
    assert report["initial"] == 65000 and len(report["books"]) == 12
    controls = {row["id"]: row for row in public["depth_study"]["books"]}
    for b in report["books"]:
        k = b["id"]
        assert b["cycles"] == 3
        assert isclose(
            b["btc"] + b["us"] + b["commodity"], b["equity"] - 65000, abs_tol=1e-7
        )
        assert isclose(b["closed"], b["equity"] - 65000, abs_tol=1e-7)
        assert b["first"] + b["second"] == b["adds"] <= int(k[-1])
        if k[0] == "W":
            ref = controls[{"2": "WU", "1": "W1U", "0": "W0U"}[k[-1]]]
            for field in (
                "adds",
                "fees",
                "equity",
                "closed",
                "dd_pct",
                "fills",
                "funding",
            ):
                assert b[field] == pytest.approx(ref[field])
    assert clone(data) == clone(step(81, clone(step(38, step(0)))))
    assert json.dumps(report, allow_nan=False)


def test_only_profitable_qualified_positions_can_add():
    def history(root, cfg, day):
        rows = synthetic_data(root, cfg, day)
        rows[B, "BTC"] = replace(rows[B, "BTC"], cap=6000.0)
        return rows

    def simulate(i, prev=None):
        return forward.advance(
            None, None, T0 + i * DT, prev, history=history, feed=SyntheticTape
        )

    d = view(simulate(81, simulate(0)))["budget_study"]
    for b in d["books"]:
        assert b["adds"] == int(b["id"][-1])
        assert b["first"] == int(b["adds"] > 0)
        assert b["second"] == int(b["adds"] == 2)


@pytest.mark.parametrize(
    "field",
    [
        "seed",
        "commodity",
        "levels",
        "history",
        "order",
        "rate",
        "foreign",
        "position",
        "close",
        "version",
        "time",
        "duplicate",
        "signal",
        "missing",
        "increment",
    ],
)
def test_damage_is_quarantined_without_reseeding_or_affecting_prior_accounts(field):
    s = clone(step(81, step(0)))
    d = s["budget_study"]
    a = d["accounts"][0]
    if field == "seed":
        a["btc_k"] = 1.5
    if field == "commodity":
        a["cm_k"] = True
    if field == "levels":
        a["levels"] = 0
    if field == "history":
        d["nav"][0]["junk"] = 0
    if field == "order":
        d["accounts"].reverse()
    if field == "rate":
        a["cost"] = 2
    if field == "foreign":
        d["fills"][0]["plan"] = "WU"
    if field == "position":
        a["pnl"][B] += 100.0
    if field == "close":
        next(e for e in d["fills"] if "completed_net" in e)["completed_net"] += 3
    if field == "version":
        d["version"] = "7.14"
    if field == "time":
        d["cursor"] = T0.isoformat()
    if field == "duplicate":
        d["signals"].append(d["signals"][0])
    if field == "signal":
        d["signal_day"] = "2011-01-01"
    if field == "missing":
        s["budget_study"] = None
    if field == "increment":
        next(e for e in d["fills"] if e["action"] == "add")["stage"] = 2
    public = view(s)
    assert public["budget_error"] and "budget_study" not in public
    assert public["depth_study"] and public["channel_study"] and public["capital_study"]
    current = step(82, s)
    assert current["budget_error"] and current["budget_study"] == s["budget_study"]
    assert current["cursor"] != s["cursor"]


@pytest.mark.parametrize("role", ["X0", "P301", "J3", "J", "UU"])
def test_deny_unknown_variants(role):
    with pytest.raises(ValueError):
        bd.BudgetPool(role)
