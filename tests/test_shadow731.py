"""Synthetic clocks only. No network, venue keys, external data or writes."""

from dataclasses import replace
from typing import ClassVar

import pytest
from test_shadow714 import (
    DT,
    T0,
    SyntheticTape,
    channel_data,
    clone,
    synthetic_data,
    view,
)
from test_shadow723 import history, simulate

from quant_system.strategies.pools74 import forward
from quant_system.strategies.pools74 import minute as m
from quant_system.strategies.pools74 import minute_tape as mt
from quant_system.strategies.pools74.swaps import B, Quote


def bar(px=100.0, base=13000.0):
    return mt.Bar(px, px + 0.05, px - 0.05, px, base, base * px)


class Tape(SyntheticTape):
    calls: ClassVar[list] = []

    def minute_hour(self, at, through, q):
        assert at + DT <= through
        self.calls.append(at)
        return mt.MinuteHour(int(at.timestamp()) * 1000, 0.01, (bar(q.opening),) * 60)


class Broken(Tape):
    def minute_hour(self, at, through, q):
        raise ValueError("Unconfirmed minute")


def step(i, state=None, source=Tape, daily=history):
    return forward.advance(
        None,
        None,
        T0 + i * DT,
        state,
        history=synthetic_data,
        feed=source,
        channel_history=channel_data,
        permit_history=daily,
    )


def books(state):
    return {a["id"]: a for a in view(state)["minute_study"]["books"]}


def test_activation_no_backfill_or_cross_study_trades():
    old = simulate(4, simulate(0))
    initial = clone(old)
    new = step(4.25, old)
    assert new["minute_study"]["start"] == (T0 + 4.25 * DT).isoformat()
    assert all(clone(new[k]) == v for k, v in initial.items())
    assert clone(old) == initial
    assert list(books(new)) == list(m.PLANS)
    assert all(a["equity"] == 65000 and not a["orders"] for a in books(new).values())
    later = step(55, new)
    assert all(e["date"] > "2026-10-07" for e in later["minute_study"]["fills"])
    assert step(55, later) is later
    assert clone(later) == clone(step(55, clone(step(29, new))))


def test_prior_roster_and_capacity_matched_signals():
    Tape.calls.clear()
    state = step(55, step(0))
    data = books(state)
    assert len(data) == 20
    assert len(set(Tape.calls)) == len(Tape.calls) > 0
    prior = {a["id"]: a for a in view(state)["permit_study"]["books"]}
    for role in m.REGIMES:
        for k in ("equity", "closed", "adds", "fills", "fees", "funding"):
            assert data[role + "D2"][k] == prior[role][k]
        for clock in m.CLOCKS:
            a = data[role + clock]
            assert a["first"] + a["second"] == a["adds"]
            assert a["closed"] + a["open_net"] == pytest.approx(a["equity"] - 65000)
            assert a["btc"] + a["us"] + a["commodity"] == pytest.approx(
                a["equity"] - 65000
            )
            assert 0 <= a["received"] <= a["registered"] + 1e-9
            assert a["orders"] >= a["completed"] >= a["full"] >= 0
            if clock.startswith("S"):
                assert a["adds"] <= int(clock[1])
        assert data[role + "S0"]["adds"] == 0
        assert data[role + "S1"]["second"] == 0
        assert data[role + "S2"]["first"] > 0
    assert data["IWS2"]["equity"] != data["JWS2"]["equity"]


def test_incomplete_minute_keeps_previous_and_catches_up_independently():
    initial = step(0)
    baseline = clone(initial)
    failed = step(2, initial, Broken)
    assert (
        failed["minute_error"]
        and clone(failed["minute_study"]) == baseline["minute_study"]
    )
    assert "minute_study" not in view(failed) and view(failed)["minute_error"]
    assert view(failed)["permit_study"]["books"]
    assert clone(initial) == baseline
    assert clone(step(5, clone(failed))) == clone(step(5, initial))
    missing = step(2, initial, SyntheticTape)
    assert missing["minute_error"] and not missing["permit_error"]


def test_new_opportunity_only_changes_alternate():
    def alternate(root, cfg, day):
        q = history(root, cfg, day)
        q[m.BTC] = replace(q[m.BTC], direct=0, previous_side=-1, previous_z=2.0)
        return q

    a = books(step(2, step(0, daily=alternate), daily=alternate))
    assert all(a[r + "S2"]["orders"] == int(r[1] == "F") for r in m.REGIMES)


@pytest.fixture(scope="module")
def snapshot():
    return clone(step(26, step(0)))


@pytest.mark.parametrize(
    "kind",
    [
        "version",
        "role",
        "risk",
        "qty",
        "duplicate",
        "fee",
        "clock",
        "epoch",
        "direction",
        "level",
        "result",
        "tick",
        "date",
        "nav",
    ],
)
def test_changed_orders_do_not_replace_the_record(kind, snapshot):
    state = clone(snapshot)
    saved = state["minute_study"]
    row = saved["accounts"][4]
    order = row["tickets"][0]
    if kind == "version":
        saved["version"] = "7.23"
    elif kind == "role":
        row["role"] = "JWS2"
    elif kind == "risk":
        row["btc_k"] = 1.5
    elif kind == "qty":
        order["result"]["parts"][0]["qty"] += 1
    elif kind == "duplicate":
        row["tickets"].append(order)
    elif kind == "fee":
        order["intent"]["fee"] *= 2
    elif kind == "clock":
        row["clock"] = "K"
    elif kind == "epoch":
        order["date"] = "2026-09-30"
    elif kind == "direction":
        order["intent"]["side"] *= -1
    elif kind == "level":
        row["levels"] = 0
    elif kind == "result":
        order["result"]["qty"] += 0.1
    elif kind == "tick":
        order["tick"] = 0
    elif kind == "date":
        next(
            e for e in saved["fills"] if e["market"] == B and e["plan"] == row["role"]
        )["minute"] = 0
    else:
        saved["nav"][0]["IWS2"] += 10
    with pytest.raises(ValueError):
        m.summary(saved)
    assert view(state)["minute_error"] and "minute_study" not in view(state)
    newer = step(27, state)
    assert newer["minute_error"] and newer["minute_study"] == saved
    assert not newer["permit_error"]


def prices():
    start = int(T0.timestamp() * 1000)
    q = Quote(100.0, 100.1, 99.9, 100.0, 6000.0, 0.0001, 0.0001)
    specs = {
        "instId": mt.PAIR,
        "ctType": "linear",
        "ctValCcy": "BTC",
        "settleCcy": "USDT",
        "tickSz": "0.1",
        "ctVal": "0.01",
        "lotSz": "0.01",
        "minSz": "0.01",
        "state": "live",
    }
    rows = [
        [start + i * 60000, 100, 100.1, 99.9, 100, 100, 1, 100, 1] for i in range(60)
    ]
    return rows, start, q, specs, (6000.0, 100.0)


@pytest.mark.parametrize(
    "kind",
    [
        "valid",
        "short",
        "duplicate",
        "ahead",
        "shifted",
        "amount",
        "base",
        "tick",
        "volume",
        "pair",
        "unknown",
        "zero",
        "unconfirmed",
        "price",
        "gap",
    ],
)
def test_parse_complete_minutes_only(kind):
    rows, t, q, spec, cap = prices()
    if kind == "valid":
        x = mt.parse_prices(rows[::-1], t, q, spec, cap)
        assert len(x.bars) == 60 and x.bars[12].base == 1 and x.start_ms == t
        return
    if kind == "short":
        rows.pop()
    if kind == "duplicate":
        rows[-1] = rows[0]
    if kind == "ahead":
        rows[-1][0] += 60000
    if kind == "shifted":
        rows[-1][0] += 1
    if kind == "amount":
        rows[4][7] = 1000.0
    if kind == "base":
        rows[0][6] = 100
    if kind == "tick":
        rows[5][4] = 100.01
    if kind == "volume":
        q = replace(q, volume=6001.0)
    if kind == "pair":
        spec["instId"] = "other"
    if kind == "unknown":
        cap = None
    if kind == "zero":
        rows[3][5] = float("nan")
    if kind == "unconfirmed":
        rows[1][-1] = "0"
    if kind == "price":
        q = replace(q, high=100.2)
    if kind == "gap":
        spec["lotSz"] = "0.1"
    with pytest.raises(ValueError):
        mt.parse_prices(rows, t, q, spec, cap)


def test_no_incomplete_hour_query_or_private_routes():
    rows, t, q, spec, cap = prices()

    class Source:
        specs: ClassVar[dict] = {mt.PAIR: spec}
        depth_bars: ClassVar[dict] = {("BTC", t): cap}
        calls = 0

        def get(self, path, **kwargs):
            assert path == "market/history-candles"
            assert kwargs == {
                "instId": mt.PAIR,
                "bar": "1m",
                "after": t + 3600000,
                "limit": 60,
            }
            self.calls += 1
            return rows

    s = Source()
    with pytest.raises(ValueError):
        mt.verified_hour(s, T0, T0 + 0.99 * DT, q)
    assert s.calls == 0
    mt.verified_hour(s, T0, T0 + DT, q)
    assert s.calls == 1


def test_tail_risk_waits_for_volume_across_hours():
    class Crash(Tape):
        def read(self, sym, at, through):
            if sym != "BTC" or at < T0 + 2 * DT:
                return super().read(sym, at, through)
            if at == T0 + 2 * DT:
                return Quote(100.0, 100.05, 88.95, 89.0, 1000.0, 0.001, 0.001)
            return Quote(89.0, 89.05, 88.95, 89.0, 1000.0, 0.001, 0.001)

        def minute_hour(self, at, through, q):
            bars = super().minute_hour(at, through, q)
            if at == T0 + 2 * DT:
                return replace(bars, bars=bars.bars[:-1] + (bar(89.0, 10),))
            if at == T0 + 3 * DT:
                return replace(bars, bars=(bar(89.0, 10),) * 60)
            return bars

    s0 = step(2, step(0, source=Crash), Crash)
    assert not books(s0)["IWS2"]["pending_stop"]
    s1 = step(3, s0, Crash)
    assert books(s1)["IWS2"]["pending_stop"]
    assert all(e.get("phase") != "protection" for e in s1["minute_study"]["fills"])
    s2 = step(4, clone(s1), Crash)
    assert books(s2)["IWS2"]["pending_stop"]
    fills = [
        e
        for e in s2["minute_study"]["fills"]
        if e["plan"] == "IWS2" and e.get("phase") == "protection"
    ]
    assert len(fills) == 60 and fills[0]["minute"] == 1 and fills[0]["hour"] == 3
    assert all(
        e["action"] == "trim" and e["quantity"] <= 0.1 and e["price"] == 89
        for e in fills
    )
    s3 = step(5, clone(s2), Crash)
    end = books(s3)["IWS2"]
    assert not end["pending_stop"] and end["protected"] == 1
    assert clone(s3) == clone(step(5, s0, Crash))
    assert end["btc"] < books(s3)["IWD2"]["btc"]
    for item in ("base", "since", "stop", "reason"):
        bad = clone(s1)
        bad["minute_study"]["accounts"][4]["pending_stop"][item] = -1
        assert view(bad)["minute_error"]
    for key in ("triggered", "lot", "base", "requested", "price", "minute"):
        bad = clone(s2)
        event = next(
            e for e in bad["minute_study"]["fills"] if e.get("phase") == "protection"
        )
        event[key] = 0
        assert view(bad)["minute_error"]


def test_protection_gap_minimum_and_no_rounding_dust():
    assert m.stop_quantity(0.009, 0.6, 0.3, 0.001, 0.004) == pytest.approx((0.005, 0))
    assert m.stop_quantity(0.009, 0.6, 0.6, 0.001, 0.004) == pytest.approx(
        (0.005, 0.005)
    )
    assert m.stop_quantity(0.004, 1, 1, 0.001, 0.004) == pytest.approx((0.004, 0.004))
    assert m.stop_quantity(0.1, 0, 10, 0.001, 0.001) == (0, 0)
    with pytest.raises(ValueError):
        m.stop_quantity(0.0099, 1.0, 1.0, 0.001, 0.004)


@pytest.mark.parametrize("side", [1, -1])
def test_attempts_are_causal_and_capped(side):
    i = m.Intent(
        side, 65000.0, 0.0, 0.0, 0.03, 0.001, 1e8, 2.0, 100.0, 100.0, 0.001, 0.001, 0.0
    )
    bars = [bar(base=b) for b in (90, 20, 80, 40, 1, 50)]
    r = m.match(i, m.Reserve(), bars, 0.01, 5)
    assert r["qty"] == pytest.approx(0.20 + 0.20 + 0.40 + 0.01 + 0.01)
    assert r["price"] == pytest.approx(100 + side * 0.05)
    assert r["status"] == "partial"
    for j, p in enumerate(r["parts"], start=1):
        assert p["at"] == j
        assert p["qty"] <= p["wanted"] <= bars[j - 1].base * 0.01 + 1e-9
        assert p["qty"] <= bars[j].base * 0.01 + 1e-9
        assert p["gross"] <= 0.98 * p["eq"] and p["risk"] <= 0.08 * p["eq"]
        assert p["btc"] <= 0.9 * p["eq"]
    k = m.match(i, m.Reserve(), bars[:2], 0.01, 1)
    assert k["parts"] == r["parts"][:1]
    altered = m.match(i, m.Reserve(), [bars[0], bar(base=80)] + bars[2:], 0.01, 5)
    assert altered["parts"][0]["wanted"] == k["parts"][0]["wanted"]
    assert altered["parts"][0]["qty"] != k["qty"]
    assert not m.match(i, m.Reserve(), [bar(base=0), bar()], 0.01, 1)["qty"]
    assert (
        not m.match(i, m.Reserve(63500.0, 90.0, 5000.0, 1), [bar(), bar()], 0.01, 1)[
            "qty"
        ]
        > 2
    )
    gap = mt.Bar(100, 110, 90, 100, 100, 10000.0)
    with pytest.raises(ValueError, match="Simultaneous"):
        m.match(
            i, m.Reserve(), [bar(base=10), bar(), gap, bar(), bar(), bar()], 0.01, 5
        )
    with pytest.raises(ValueError, match="Ambiguous"):
        m.match(
            i,
            m.Reserve(),
            [
                bar(),
                replace(
                    gap, low=90 if side > 0 else 99.95, high=110 if side < 0 else 100.05
                ),
            ],
            0.01,
            1,
        )


def test_lower_bound_never_exceeds_known_eligible_quantity():
    from itertools import combinations_with_replacement

    for trades in combinations_with_replacement((98, 99, 99.5, 100, 101, 102), 5):
        x = mt.Bar(
            trades[0], trades[-1], trades[0], trades[-1], 5.0, float(sum(trades))
        )
        actual = sum(99 < p < 101 for p in trades)
        assert 0 <= x.supported(99, 101) <= actual + 1e-9
        assert replace(x, turnover=None).supported(99, 101) <= x.supported(99, 101)
    assert mt.corridor(100.0, 0.1) == (99.9, 100.1)


def test_acknowledgement_fails_for_a_changed_input_even_if_size_unchanged(snapshot):
    raw = clone(snapshot["minute_study"])
    ticket = raw["accounts"][4]["tickets"][0]
    ticket["intent"]["cap"] += 0.01
    with pytest.raises(ValueError, match="evidence"):
        m.summary(raw)
