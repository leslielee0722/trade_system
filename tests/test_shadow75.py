"""Forward-only paired measurements with deterministic, locally constructed inputs."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from quant_system.live import pools74 as service
from quant_system.strategies.pools74 import forward, paired, quotes
from quant_system.strategies.pools74.swaps import B, C, Pool, Quote, Signal, U

D = datetime(2026, 12, 29, tzinfo=UTC)
T = timedelta(hours=1)
H = quotes.HOUR_MS


def history(*_):
    us = Signal(U, "AA", 100, 2, 1e7, 10, 91, 1)
    btc = Signal(B, "BTC", 100, 2, 1e7, 4, 91, 1)
    cm = Signal(C, "GOLD", 100, 2, 1e7, 5, 91, 1)
    return {s.key: s for s in (us, btc, cm)}


def bar(price=100, funding=0):
    return Quote(price, price + 0.1, price - 0.1, price, 1, 0.01, 0.01, funding)


class Feed:
    def read(self, symbol, at, through):
        assert at < through
        px = 100
        if symbol == "AA":
            px = {2: 103, 3: 95}.get(at.hour, 100)
        return bar(px, 0.1 if at.hour == 3 else 0.0)

    def close(self):
        pass


def advance(at, previous=None):
    return forward.advance(None, None, at, previous, history=history, feed=Feed)


def public(record, now):
    return service._public(
        {
            "as_of": now.isoformat(),
            "pools": {"cn": None, "swaps": record},
            "failed": [],
        },
        "v3",
        now,
    )


def test_paired_effect_includes_live_marks_and_separates_closed_cycles():
    state = advance(D + T * 3, advance(D))
    assert not state["study_error"]
    pairs = state["us_study"]
    assert {t["role"] for t in pairs["accounts"]} == {"WU", "WO", "FU", "FO"}
    assert {e["plan"] for e in pairs["fills"] if e["market"] == U} == {"FU", "WU"}
    each = paired.summary(pairs)
    assert each["start"] == D.isoformat() and each["as_of"] == (D + T * 3).isoformat()
    assert each["initial"] == 65000 and each["currency"] == "USDT"
    for row in each["pairs"]:
        assert (row["us_opens"], row["us_closed"]) == (1, 0)
        assert row["closed"] == pytest.approx(0)
        assert row["us_direct"] > 0 and row["net"] > 0
        assert row["net"] == pytest.approx(row["with_us"] - row["without_us"])
        assert row["net"] == pytest.approx(
            row["us_direct"] + row["btc_change"] + row["commodity_change"]
        )
    current = advance(D + 4 * T, state)
    after = public(current, D + 4 * T)
    assert len(after["books"]) == 3
    for row in after["us_study"]["pairs"]:
        assert row["closed"] == pytest.approx(row["us_direct"]) and row["us_direct"] < 0
        assert row["us_opens"] == row["us_closed"] == 1
    assert not any(
        k in str(after["us_study"])
        for k in ("fees", "carry", "positions", "last_fills", "AA")
    )
    assert not state["study_error"] and paired.summary(pairs) == each


def test_upgrade_keeps_old_positions_and_starts_both_new_arms_flat():
    old = advance(D + T * 3, advance(D))
    del old["us_study"], old["study_error"]
    before = deepcopy(old)
    now = D + 3 * T + timedelta(minutes=18)
    migrated = advance(now, old)
    assert before == old and len(old["fills"]) == 9
    for key, value in before.items():
        assert migrated[key] == value
    trial = migrated["us_study"]
    assert (
        trial["start"] == now.isoformat() and trial["cursor"] == (D + T * 3).isoformat()
    )
    assert not trial["fills"] and not trial["nav"]
    assert all(not a["positions"] for a in trial["accounts"])
    assert advance(now, migrated) is migrated
    late = advance(D + 25 * T, migrated)
    assert not late["us_study"]["fills"]
    final = advance(D + 26 * T, json.loads(json.dumps(late)))
    assert all(e["date"] == "2026-12-30" for e in final["us_study"]["fills"])
    assert final == advance(D + 26 * T, migrated)


def test_trial_failure_isolated_without_mutating_or_reinitializing_accounts():
    state = advance(D + T * 3, advance(D))
    state["us_study"]["accounts"][1]["role"] = "WU"
    before = deepcopy(state)
    result = advance(D + 4 * T, state)
    assert state == before and result["us_study"] == before["us_study"]
    assert result["study_error"] and result["cursor"] == (D + T * 4).isoformat()
    view = public(result, D + T * 4)
    assert view["status"] == "partial" and "us_study" not in view
    assert "美股对照" in view["message"] and len(view["books"]) == 3
    assert advance(D + 5 * T, result)["study_error"]


def test_study_does_not_hide_us_inventory_in_cash_arm():
    trial = advance(D + 2 * T, advance(D))["us_study"]
    trial["accounts"][1]["pnl"][U] = 0.1
    with pytest.raises(ValueError, match="matched"):
        paired.summary(trial)


@pytest.mark.parametrize("side", [1, -1])
@pytest.mark.parametrize("after_carry,expected", [(-31, 0), (0, 0), (5, 0), (50, 1)])
def test_price_hurdle_cannot_override_negative_net_after_the_add_fee(
    side, after_carry, expected
):
    p = Pool("wait")
    s = Signal(B, "BTC", 100, 1, 10000, 2 * side, 90, side)
    p.process("2026-12-10", 1, {s.key: s}, {s.key: bar()})
    pos = p.positions[s.key]
    assert pos.qty == 100
    starting = (pos.stop, pos.qty, pos.last_add)
    carry = (310 - 11 - after_carry) / pos.qty
    new = replace(s, close=100 + 3.1 * side)
    p.process("2026-12-11", 1, {s.key: new}, {s.key: bar(new.close, carry * side)})
    assert pos.stage == expected
    if expected:
        assert pos.cycle_net > 0 and p.events[-1]["action"] == "add"
    else:
        assert (pos.stop, pos.qty, pos.last_add) == starting
        assert pos.cycle_net == pytest.approx(after_carry)
        assert len(p.events) == 1


def event(hour):
    return {
        "instId": "BTC-USDT-SWAP",
        "fundingTime": str(hour * H),
        "realizedRate": "-0.0003",
    }


def current():
    return {
        **event(8),
        "nextFundingTime": str(H * 16),
        "ts": str(5 * H + 1),
        "settState": "settled",
        "settFundingRate": "-0.000300",
        "fundingRate": "0.08000",
    }


def test_live_schedule_covers_only_an_outstanding_interval():
    rows = [event(i) for i in (-8, -4, 0)]
    inst = rows[0]["instId"]
    with pytest.raises(quotes.FundingGap):
        quotes.funding(rows, inst, H, H * 5)
    window = quotes.current_interval(rows, [current()], inst, H * 5)
    assert window == (0, 8 * H)
    assert quotes.funding(rows, inst, H, H * 5, interval=window) == {}
    # A later schedule cannot waive a past gap or skip a mandatory settlement.
    with pytest.raises(quotes.FundingGap):
        quotes.funding(rows, inst, H, H * 9, interval=window)
    with pytest.raises(quotes.FundingGap):
        quotes.funding(
            rows + [event(8), event(16)], inst, H, H * 17, interval=(16 * H, 24 * H)
        )


@pytest.mark.parametrize(
    "override",
    [
        {"instId": "wrong"},
        {"ts": str(H * 4)},
        {"ts": str(H * 7)},
        {"settState": "processing"},
        {"settFundingRate": "0.0003"},
        {"nextFundingTime": str(H * 12)},
        {"nextFundingTime": str(H * 24)},
    ],
)
def test_funding_change_requires_same_instrument_recent_clock_and_final_rate(override):
    with pytest.raises(quotes.FundingGap):
        quotes.current_interval(
            [event(0)], [dict(current(), **override)], "BTC-USDT-SWAP", 5 * H
        )


def test_confirm_live_interval_does_not_charge_forecast(monkeypatch):
    feed = quotes.PublicTape()
    first = datetime(1970, 1, 1, 4, tzinfo=UTC)
    calls = []

    def get(route, **params):
        calls.append(route)
        if route == "public/funding-rate-history":
            return [event(i) for i in (-8, -4, 0)]
        if route == "public/funding-rate":
            return [current()]
        assert "candles" in route
        return [[H * 4, 100, 101, 99, 100, 1, 1, 1, "1"]]

    monkeypatch.setattr(feed, "get", get)
    monkeypatch.setattr(feed, "units", lambda s: (0.01, 0.01))
    try:
        assert feed.read("BTC", first, first + T).funding == 0
        assert calls.count("public/funding-rate") == 1
    finally:
        feed.close()


@pytest.mark.parametrize("catch_up", [False, True])
def test_verified_window_survives_hourly_restart_but_never_suppresses_payment(catch_up):
    """The live schedule has advanced by 08:00. At 09:00 the 08:00 flow is due."""
    origin = int(D.timestamp()) * 1000
    inst = "BTC-USDT-SWAP"
    omit = set()
    lookups = []

    def evo(*_):
        signal = Signal(B, "BTC", 100, 2, 1e7, 3, 80, 1)
        return {signal.key: signal}

    class LiveTape(quotes.PublicTape):
        def units(self, symbol):
            return 0.01, 0.01

        def get(self, route, **params):
            if route == "public/funding-rate-history":
                hours = [k for k in (16, 8, 0, -4, -8) if k < tick and k not in omit]
                return [
                    {
                        "instId": inst,
                        "fundingTime": str(origin + k * H),
                        "realizedRate": "0.001",
                    }
                    for k in hours
                ]
            if route == "public/funding-rate":
                lookups.append(tick)
                due = 8 + tick // 8 * 8
                return [
                    {
                        "instId": inst,
                        "fundingTime": str(origin + due * H),
                        "nextFundingTime": str(origin + (due + 8) * H),
                        "ts": str(origin + tick * H + 1000),
                        "settState": "settled",
                        "settFundingRate": "0.001",
                        "fundingRate": "0.999",
                    }
                ]
            return [
                [origin + i * H, 100, 101, 99, 100, 1, 1, 1, "1"] for i in range(tick)
            ]

    def step(previous):
        return forward.advance(
            None,
            None,
            D + tick * T,
            json.loads(json.dumps(previous)),
            history=evo,
            feed=LiveTape,
        )

    prior = None
    for tick in range(18):
        if catch_up and 5 < tick < 9:
            continue
        if tick == 9:
            omit.add(8)
            with pytest.raises(quotes.FundingGap):
                step(prior)
            omit.clear()
        prior = step(prior)
        assert not prior["study_error"]
        if 5 <= tick < 8:
            assert len(prior["funding_windows"]) == 1
            assert "fundingRate" not in prior["funding_windows"][0]
        if tick >= 8:
            assert not prior["funding_windows"]
        if tick >= 2:
            for account in prior["accounts"] + prior["us_study"]["accounts"]:
                qty = account["positions"][0]["qty"]
                assert account["carry"] == pytest.approx(
                    qty * 0.1 * ((tick > 8) + (tick > 16))
                )
    assert lookups == [5, 9]


def test_previous_hourly_series_reverts_to_two_hours_without_skipping_real_flows(
    monkeypatch,
):
    origin = datetime(1970, 1, 1, tzinfo=UTC)

    def get(route, **kwargs):
        if route == "public/funding-rate-history":
            return [event(i) for i in (-2, -1, 0, 2) if i < tick]
        if route == "public/funding-rate":
            assert tick == 1
            return [
                dict(
                    current(),
                    fundingTime=str(2 * H),
                    nextFundingTime=str(4 * H),
                    ts=str(H + 1),
                )
            ]
        return [[(tick - 1) * H, 100, 101, 99, 100, 1, 1, 1, "1"]]

    prior = []
    for tick, amount in enumerate((-0.03, 0, -0.03), start=1):
        tape = quotes.PublicTape()
        tape.remember(prior)
        monkeypatch.setattr(tape, "get", get)
        monkeypatch.setattr(tape, "units", lambda s: (0.01, 0.01))
        try:
            end = origin + tick * T
            assert tape.read("BTC", end - T, end).funding == pytest.approx(amount)
            prior = tape.outstanding(end)
            assert len(prior) == int(tick == 1)
        finally:
            tape.close()
