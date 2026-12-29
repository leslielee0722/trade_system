"""Paired BTC breakout and rolling exposure; synthetic tapes only."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from quant_system.live import pools74
from quant_system.strategies.pools74 import channels as ch
from quant_system.strategies.pools74 import forward
from quant_system.strategies.pools74.swaps import B, C, Quote, Signal, U, signal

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


def channel_data(root, cfg, day):
    records = synthetic_data(root, cfg, day)
    base = records[B, "BTC"]
    edge = base.close - 1 if base.direct else base.close
    records[B, "BTC"] = ch.ChannelSignal(
        **vars(base), edge10=edge, edge40=edge, traded=True
    )
    return records


def step(i, old=None, reader=channel_data):
    return forward.advance(
        None,
        None,
        T0 + i * DT,
        old,
        history=synthetic_data,
        feed=SyntheticTape,
        channel_history=reader,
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


@pytest.mark.parametrize("side", [-1, 1])
@pytest.mark.parametrize(("n", "code"), [(5, 0), (20, 1), (100, 2)])
def test_prior_bounds_and_strict_equality(side, n, code):
    history = pd.DataFrame(
        {"open": 100.0, "high": 130.0, "low": 70.0, "close": 100.0, "turnover": 1000.0},
        index=pd.date_range("2020-01-01", periods=121),
    )
    history.iloc[-n - 1, 3] = history.iloc[-1, 3] = 100.0 + side * 5
    c = ch.derive(B, "BTC", history)
    assert c.code(False) == 0 and c.code(True) == code * side
    assert c.alternative().direct == (side if code == 2 else 0)
    assert c.alternative().early == (side if code == 1 else 0)
    assert ch.decode(vars(c)) == c
    assert ch.derive(U, "X", history) == signal(U, "X", history)
    assert ch.derive(B, "BTC", history.iloc[:119]) is None
    assert replace(c, traded=False).code(True) == 0
    assert replace(c, cap=0).code(True) == 0
    with pytest.raises(ValueError):
        replace(c, edge10=0.0)
    with pytest.raises(ValueError):
        replace(c, edge10=c.edge40 + side * 5.0)
    with pytest.raises(ValueError):
        replace(c, direct=-side)


def test_fresh_start_and_restarts_match_all_old_controls():
    old = step(4, step(0, reader=None), reader=None)
    assert "channel_study" not in old
    before = clone(old)
    cur = step(4.5, old)
    assert clone(old) == before
    assert all(clone(cur[k]) == v for k, v in before.items())
    assert not cur["channel_study"]["fills"]
    assert {b["equity"] for b in view(cur)["channel_study"]["books"]} == {65000}
    later = step(81, cur)
    assert not later["channel_error"]
    assert all(e["date"] > "2026-10-07" for e in later["channel_study"]["fills"])
    assert clone(step(81, clone(step(30, cur)))) == clone(later)
    assert step(81, later) is later


def test_original_does_not_depend_on_new_signals_and_accounts_remain_separate():
    s = step(81, step(0))
    assert not s["channel_error"]
    book = view(s)["channel_study"]
    rows = {a["id"]: a for a in book["books"]}
    assert list(rows) == list(ch.PLANS)
    assert book["days"] == 3 and not book["disagreements"]
    assert not {"nav", "positions", "signals", "accounts", "fills"}.intersection(book)
    controls = {b["id"]: b for b in view(s)["depth_study"]["books"]}
    for code, b in rows.items():
        assert b["closed"] == pytest.approx(b["equity"] - 65000)
        assert b["closed"] == pytest.approx(b["btc"] + b["us"] + b["commodity"])
        assert b["first"] + b["second"] == b["adds"]
        assert b["first"] == int(code[0] != "Z")
        # The synthetic first add consumes all available room.
        assert b["second"] == 0
        assert b["cycles"] == {"B": 1, "O": 2, "U": 3}[code[-1]]
        assert b["dd_pct"] >= 0
        if code[-1] == "B":
            assert b["commodity"] == 0 and b["us"] == 0
        if code[-1] == "O":
            assert b["us"] == 0
        key = {"Z": "W0", "L": "W1", "W": "W", "TF": "W"}[code[:-1]] + code[-1]
        if key in controls:
            for name in [
                "equity",
                "fees",
                "closed",
                "funding",
                "dd_pct",
                "adds",
                "waiting",
            ]:
                assert b[name] == pytest.approx(controls[key][name])
    assert clone(s) == clone(step(81, clone(step(31, step(0)))))


def test_only_close_account_fetches_and_uses_a_close_only_trigger():
    def data(root, cfg, day):
        v = channel_data(root, cfg, day)
        v[B, "BTC"] = replace(v[B, "BTC"], direct=0)
        return v

    result = step(25, step(0, reader=data), reader=data)
    d = result["channel_study"]
    assert not result["channel_error"]
    assert view(result)["channel_study"]["disagreements"] == 1
    active = [f["plan"] for f in d["fills"] if f["market"] == B]
    assert sorted(active) == ["TFB", "TFO", "TFU"]
    assert all(f["hour"] == 1 for f in d["fills"] if f["market"] == B)
    assert any(f["market"] == B for f in result["capital_study"]["fills"])


def test_unavailable_branch_has_no_influence_on_older_branches():
    start = step(2, step(0))
    baseline = clone(start)

    def unavailable(*_):
        raise ValueError("Test only")

    partial = step(41, start, unavailable)
    assert (
        partial["channel_error"]
        and clone(partial["channel_study"]) == baseline["channel_study"]
    )
    assert view(partial)["capital_study"] and view(partial)["channel_error"]
    assert clone(start) == baseline
    assert clone(step(81, partial)) == clone(step(81, start))


@pytest.mark.parametrize(
    "key",
    [
        "version",
        "clock",
        "history",
        "week",
        "fake",
        "side",
        "edge",
        "cap",
        "stage",
        "leg",
        "foreign",
        "fee",
        "roster",
        "double",
        "pnl",
        "closed",
        "missing",
    ],
)
def test_reject_unpaired_or_changed_data(key):
    v = clone(step(81, step(0)))
    d = v["channel_study"]
    acct = d["accounts"][0]
    nav = d["nav"]
    obs = next(x for x in d["signals"] if x["market"] == B)
    if key == "version":
        d["version"] = "7.13"
    if key == "clock":
        d["cursor"] = T0.isoformat()
    if key == "history":
        nav.clear()
    if key == "week":
        d["signal_day"] = "1999-01-01"
    if key == "fake":
        nav[-1]["alternative"] = 1
    if key == "side":
        nav[0]["original"] = -1
    if key == "edge":
        obs["edge40"] = -1
    if key == "cap":
        obs["cap"] = -10
    if key == "stage":
        acct["levels"] = 2
    if key == "leg":
        next(e for e in d["fills"] if e["action"] == "add")["stage"] = 0
    if key == "foreign":
        next(e for e in d["fills"] if e["plan"] == "WB")["market"] = C
    if key == "fee":
        d["fills"][0]["fee"] += 1
    if key == "roster":
        d["accounts"].reverse()
    if key == "double":
        d["signals"].append(dict(obs))
    if key == "pnl":
        acct["pnl"][B] += 1.0
    if key == "closed":
        next(e for e in d["fills"] if "completed_net" in e)["completed_net"] += 10
    if key == "missing":
        d["signals"].remove(obs)
    public = view(v)
    assert "channel_study" not in public and public["channel_error"]
    assert public["depth_study"] and public["capital_study"] and public["books"]


def test_second_add_fills_only_for_two_level_roles_with_capacity():
    def smaller(root, cfg, day):
        data = channel_data(root, cfg, day)
        data[B, "BTC"] = replace(data[B, "BTC"], cap=6000.0)
        return data

    result = step(81, step(0, reader=smaller), reader=smaller)
    assert not result["channel_error"]
    for r in view(result)["channel_study"]["books"]:
        assert r["second"] == int(r["id"][0] in "WT")
        assert r["first"] == int(not r["id"].startswith("Z"))
        assert r["closed"] == pytest.approx(r["equity"] - 65000)
