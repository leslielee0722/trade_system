"""Capital-attribution isolation, deterministic restart and synthetic mutations."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from quant_system.live import pools74
from quant_system.strategies.pools74 import capital, forward
from quant_system.strategies.pools74.swaps import B, C, Quote, Signal, U

T0 = datetime(2026, 10, 7, tzinfo=UTC)
DT = timedelta(hours=1)
KEYS = {B: "BTC", C: "XAU", U: "DEMO"}


def synthetic_data(_root, _cfg, day):
    n = (day - T0.date()).days
    close = 100.0 if n < 0 else 108.0 if n == 0 else 116.0 if n == 1 else 105.0
    return {
        (m, s): Signal(
            m, s, close, 2.0, 1e8, 3.0, 130.0 if n >= 2 else 75.0, 1 if n < 2 else 0
        )
        for m, s in KEYS.items()
    }


class SyntheticTape:
    def read(self, sym, at, through):
        px = self.price(at)
        return Quote(
            px,
            px + 1,
            px - 1,
            px,
            1000.0,
            0.001,
            0.001,
            0.02 if at.hour in (0, 8, 16) else 0.0,
        )

    def price(self, at):
        day = (at.date() - T0.date()).days
        return (
            100.0
            if day == 0 and at.hour < 2
            else 108.0
            if day == 0 or (day == 1 and at.hour < 2)
            else 116.0
            if day == 1 or (day == 2 and at.hour < 2)
            else 105.0
        )

    def capacity(self, sym, at):
        return 1e8, 1e8, self.price(at)

    def close(self):
        pass


def step(i, old=None):
    return forward.advance(
        None, None, T0 + i * DT, old, history=synthetic_data, feed=SyntheticTape
    )


def view(s, failed=()):
    now = datetime.fromisoformat(s["cursor"])
    return pools74._public(
        {"pools": {"cn": None, "swaps": s}, "failed": failed, "as_of": s["cursor"]},
        "no-orders",
        now,
    )


def clone(x):
    return json.loads(json.dumps(x, allow_nan=False))


def test_synchronized_activation_preserves_older_histories():
    prev = {k: v for k, v in step(4, step(0)).items() if not k.startswith("capital_")}
    before = clone(prev)
    cur = step(4.4, prev)
    assert clone(prev) == before
    assert all(clone(cur[k]) == v for k, v in before.items())
    new = cur["capital_study"]
    assert new["start"] > new["cursor"] and not new["fills"] and not new["nav"]
    assert all(x["equity"] == 65000.0 for x in view(cur)["capital_study"]["books"])
    later = step(80, cur)
    assert all(x["date"] > "2026-10-07" for x in later["capital_study"]["fills"])
    assert clone(later) == clone(step(80, clone(step(40, cur))))
    assert step(80, later) is later


def test_signal_and_pnl_segregation_and_scaling():
    result = step(3, step(0))
    s = result["capital_study"]
    assert not result["capital_error"] and len(s["accounts"]) == 7
    books = {a["role"]: a for a in s["accounts"]}
    for k, (initial, allowed) in capital.DEFINITIONS.items():
        assert books[k]["initial"] == initial
        assert {p["market"] for p in books[k]["positions"]} == set(allowed)
        assert {e["market"] for e in s["fills"] if e["plan"] == k} == set(allowed)
        assert all(v == 0 for m, v in books[k]["pnl"].items() if m not in allowed)
    for k, w in (("U", "WU"), ("O", "WO"), ("B65", "WB")):
        control = next(a for a in result["depth_study"]["accounts"] if a["role"] == w)
        for field in ("pnl", "fees", "carry", "positions", "peak", "halt"):
            assert control[field] == books[k][field]
    sizes = {
        r: next(p["qty"] for p in books[r]["positions"] if p["market"] == B)
        for r in ("P", "B15", "U", "B65")
    }
    assert sizes["P"] == sizes["B15"] < sizes["U"] == sizes["B65"]
    assert view(result)["capital_study"]["days"] == 0


def test_open_and_closed_cycle_accounting():
    start = step(0)
    mid = step(28, start)
    assert not mid["capital_error"]
    open_summary = view(mid)["capital_study"]
    assert any(b["adds"] and b["open_net"] for b in open_summary["books"])
    finish = step(81, clone(mid))
    projected = view(finish)["capital_study"]
    assert not any(
        f in projected for f in ("accounts", "nav", "signals", "positions", "fills")
    )
    assert clone(projected) == clone(view(step(81, start))["capital_study"])
    out = {b["id"]: b for b in projected["books"]}
    assert list(out) == ["U", "S", "O", "B65", "P"]
    for code, b in out.items():
        assert b["cycles"] > 0 and b["funding"] > 0 and b["fees"] > 0
        assert b["open_net"] == pytest.approx(0, abs=1e-6)
        assert b["equity"] == pytest.approx(65000 + b["closed"])
        assert b["closed"] == pytest.approx(b["btc"] + b["commodity"] + b["us"])
        assert b["idle"] == (50000 if code == "P" else 0)
        assert b["adds"] > 0
    assert projected["difference"] == pytest.approx(
        out["U"]["equity"] - out["S"]["equity"]
    )
    assert projected["difference"] == pytest.approx(
        sum(projected[k] for k in ("btc_scale", "commodity_step", "us_step"))
    )
    assert projected["difference"] == pytest.approx(projected["closed_difference"])
    assert not out["O"]["us"] and not out["B65"]["commodity"]


def test_split_drawdown_from_total_path_and_idle_capital():
    result = step(81, step(0))["capital_study"]
    summary = capital.summary(result)
    books = {b["id"]: b for b in summary["books"]}
    for key, roles in capital.ACCOUNTS.items():
        peak = 65000
        worst = 0
        for day in result["nav"]:
            x = sum(day[r] for r in roles) + (50000 if key == "P" else 0)
            peak = max(peak, x)
            worst = max(worst, 100 * (1 - x / peak))
        assert books[key]["dd_pct"] == pytest.approx(worst)
    assert books["P"]["dd_pct"] < books["U"]["dd_pct"]


@pytest.mark.parametrize(
    "field",
    [
        "clock",
        "version",
        "seed",
        "cash",
        "fake_hedge",
        "realized",
        "role",
        "unit",
        "missing",
        "foreign",
        "empty",
        "fee",
        "pnl",
        "stage",
        "halt",
        "cost",
        "loss",
    ],
)
def test_damage_cannot_create_a_published_difference(field):
    s = deepcopy(step(81, step(0)))
    a = s["capital_study"]
    r = a["accounts"][0]
    if field == "clock":
        a["cursor"] = T0.isoformat()
    if field == "version":
        a["version"] = "7.7"
    if field == "seed":
        r["initial"] += 1
    if field == "cash":
        r["peak"] += 1
    if field == "fake_hedge":
        r["pnl"][U] = 1
    if field == "realized":
        next(e for e in a["fills"] if "completed_net" in e)["completed_net"] += 1
    if field == "role":
        r["role"] = "P"
    if field == "unit":
        a["fills"][0]["quantity"] *= 1.1
    if field == "missing":
        a["nav"].pop()
    if field == "foreign":
        a["fills"][0]["market"] = C
    if field == "empty":
        a["accounts"].pop()
    if field == "fee":
        r["fees"] += 1
    if field == "pnl":
        r["pnl"][B] += 1
    if field == "stage":
        next(e for e in a["fills"] if e["action"] == "add")["stage"] = 0
    if field == "halt":
        r["halt"] = "false"
    if field == "cost":
        r["cost"] = True
    if field == "loss":
        a["nav"][0]["U"] = -50
    v = view(s)
    assert v["capital_error"] and "capital_study" not in v
    assert v["depth_study"] and v["combo_study"] and v["books"]


def test_failure_isolated_and_prior_state_retained(monkeypatch):
    last = step(2, step(0))
    prior = clone(last["capital_study"])

    def fail(*args, **kwargs):
        raise ValueError("Missing turnover")

    with monkeypatch.context() as m:
        m.setattr(capital.CapitalPool, "process", fail)
        paused = step(29, last)
    assert paused["capital_error"] and clone(paused["capital_study"]) == prior
    assert paused["cursor"] == paused["depth_study"]["cursor"]
    assert "capital_study" not in view(paused)
    recovered = step(29, clone(paused))
    assert not recovered["capital_error"]
    assert clone(recovered["capital_study"]) == clone(step(29, last)["capital_study"])
    assert "capital_study" not in view(recovered, failed=["swaps"])
