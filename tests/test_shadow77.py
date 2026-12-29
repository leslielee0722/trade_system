"""Synthetic execution tests only. No account or API credentials are involved."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from quant_system.live import pools74 as service
from quant_system.strategies.pools74 import forward
from quant_system.strategies.pools74.depth import ROLES, DepthPool, summary
from quant_system.strategies.pools74.quotes import HOUR_MS, PublicTape
from quant_system.strategies.pools74.swaps import B, C, Quote, Signal, U

DAY = "2026-12-29"
D = datetime.fromisoformat(DAY).replace(tzinfo=UTC)
T = timedelta(hours=1)
H = HOUR_MS
BTC = Signal(B, "BTC", 100.0, 2.0, 1e9, 5.0, 90.0, 1)
STOCK = Signal(U, "US", 100.0, 2.0, 1e9, 3.0, 90.0, 1)
GOLD = Signal(C, "GOLD", 100.0, 2.0, 1e9, -4.0, 110.0, -1)
LOTS = (100000.0, 100000.0, 100.0)


def trade(
    price=100.0,
    low=99,
    high=101,
    close=None,
    charge=0.0,
    volume=100.0,
    step=0.1,
    minimum=0.1,
):
    return Quote(
        price,
        max(price, high),
        min(price, low),
        close or price,
        volume,
        step,
        minimum,
        charge,
    )


def tick(a, s, *, hour=1, date=DAY, quote=None, volume=LOTS):
    a.process(date, hour, {s.key: s}, {s.key: quote or trade()}, {s.key: volume})


def serialized(v):
    return json.loads(json.dumps(v, allow_nan=False))


@pytest.mark.parametrize("role", ROLES)
def test_alternatives_share_one_budget_but_never_positions(role):
    b = DepthPool(role)
    prior = {s.key: s for s in (STOCK, GOLD, BTC)}
    b.process(
        DAY,
        1,
        prior,
        {k: trade() for k in prior},
        {k: LOTS for k in prior if k[0] != B},
    )
    assert b.start == 65_000 and set(b.pnl) == {C, U, B}
    assert b.gross < 0.98 * b.equity and b.equity == pytest.approx(b.start - b.fees)
    assert BTC.key in b.positions and (STOCK.key in b.positions) == role.endswith("U")
    assert (GOLD.key in b.positions) == (not role.endswith("B"))
    if GOLD.key in b.positions:
        assert b.positions[GOLD.key].side == -1
    assert serialized(DepthPool.restore(serialized(b.dump())).dump()) == serialized(
        b.dump()
    )


@pytest.mark.parametrize("role,stages", [("WU", 2), ("FU", 1), ("W1U", 1), ("W0U", 0)])
def test_add_count_and_profits_are_the_only_treatment(role, stages):
    a = DepthPool(role)
    for i, p in enumerate((100.0, 112.0, 124.0)):
        tick(
            a,
            replace(BTC, close=p, direct=1, atr=4.0),
            date=(D + i * 24 * T).date().isoformat(),
            quote=trade(p, p - 1, p + 1),
        )
    assert a.positions[BTC.key].stage == stages
    assert len([e for e in a.events if e["action"] == "add"]) == stages
    assert a.positions[BTC.key].cycle_net > 0


def test_both_hourly_amounts_and_open_reservation_are_binding():
    a = DepthPool("WU")
    tick(a, STOCK, volume=(100000, 41000, 100))
    assert a.positions[STOCK.key].qty == pytest.approx(4.1)
    assert a.events[-1]["requested"] == 10.0
    b = DepthPool("WU")
    tick(b, STOCK, volume=(100000, 1e8, 101))
    assert b.events[-1]["price"] == 101
    assert b.positions[STOCK.key].qty == pytest.approx(9.9)
    assert b.gross < 1000 and b.events[-1]["budget"] == 1000
    c = DepthPool("WU")
    tick(c, STOCK, volume=(5, 1e8, 101))
    assert not c.positions and not c.events
    assert not c.waiting


def test_no_use_of_final_turnover_to_move_reservations_to_lower_rank():
    signals = [replace(STOCK, symbol=str(i), strength=10 - i) for i in range(5)]
    prior = {s.key: s for s in signals}
    specs = {k: LOTS for k in prior}
    specs[signals[0].key] = (100000, 0, 0)
    q = {k: trade() for k in prior}
    q[signals[0].key] = trade(volume=0.0)
    a = DepthPool("WU")
    a.process(DAY, 1, prior, q, specs)
    assert set(a.positions) == {s.key for s in signals[1:4]}


@pytest.mark.parametrize("s,low,high", [(STOCK, 95, 101), (GOLD, 99, 106)])
def test_intrabar_stop_waits_and_exit_fees_apply_to_each_slice(s, low, high):
    a = DepthPool("WU", cost=2)
    tick(a, s, quote=trade(low=low, high=high))
    assert len(a.events) == 1 and a.positions[s.key].pending
    assert a.waiting[s.key][1] == "stop" and a.longest_hours == 0
    tick(a, s, hour=2, quote=trade(charge=0.01 * s.direct), volume=(1e5, 2e4, 100))
    assert a.positions[s.key].qty == 8 and a.partial_fills == 1
    assert a.longest_hours == 1 and a.carry == pytest.approx(0.2)
    assert a.events[-1]["action"] == "trim" and a.events[-1]["reason"] == "stop"
    b = DepthPool.restore(serialized(a.dump()))
    tick(
        b, s, hour=3, quote=trade(charge=-0.01 * s.direct, volume=0), volume=(2e4, 0, 0)
    )
    assert b.carry == pytest.approx(0.12) and b.gross == 800
    tick(b, s, hour=4, volume=(0, 1e5, 100))
    assert b.longest_hours == 3 and b.partial_fills == 1 and not b.events
    tick(b, s, hour=5)
    assert not b.positions and not b.waiting and b.longest_hours == 4
    assert b.fees == pytest.approx(4) and b.equity == pytest.approx(65000 - 4 - 0.12)
    assert b.events[-1]["action"] == "stop"


def test_opening_gap_exits_can_only_settle_at_the_actual_average():
    a = DepthPool("WU")
    tick(a, STOCK)
    tick(a, STOCK, hour=2, quote=trade(90, 85, 95), volume=(1e6, 1e6, 87.25))
    assert not a.positions and a.events[-1]["price"] == 87.25
    assert a.events[-1]["action"] == "gap" and a.longest_hours == 1
    a.close({})
    assert a.max_drawdown == pytest.approx((65000 - a.equity) / 650)
    prior = a.max_drawdown
    a.close({})
    assert a.max_drawdown == prior


def test_pending_exit_does_not_release_seat_for_an_entry():
    a = DepthPool("WU")
    prior = {s.key: s for s in [replace(GOLD, symbol=str(i)) for i in range(3)]}
    quotes = {k: trade() for k in prior}
    volume = {k: LOTS for k in prior}
    a.process(DAY, 1, prior, quotes, volume)
    assert len(a.positions) == 2
    first = next(iter(a.positions))
    a.positions[first].pending = True
    a.process("2026-12-30", 1, prior, quotes, volume)
    assert len(a.positions) == 1
    assert a.events[-1]["action"] == "signal"


@pytest.mark.parametrize(
    "bad", [(float("nan"), 2, 100), (-1, 100, 100), (50, 500, 150), (123, 0, 50)]
)
def test_invalid_hourly_input_cannot_create_an_order(bad):
    b = DepthPool("WU")
    with pytest.raises(ValueError):
        tick(b, STOCK, volume=bad)
    assert not b.events


def test_two_adjacent_public_hours_and_zero_are_distinguished_from_missing():
    a = PublicTape()
    base = int(D.timestamp() * 1000)
    bar = lambda s: [s, "100", "101", "99", "100", "10", "100", "10000", "1"]
    try:
        a.trade_bars([bar(base)], "US", base, base + H)
        with pytest.raises(ValueError):
            a.capacity("US", D)
        empty = [base + H, "100", "100", "100", "100", "0", "0", "0", "1"]
        a.trade_bars([empty, bar(base)], "US", base + H, base + 2 * H)
        assert a.capacity("US", D + T) == (10000.0, 0.0, 0.0)
        a.trade_bars([bar(base + 2 * H), empty], "US", base + 2 * H, base + 3 * H)
        assert a.capacity("US", D + 2 * T) == (0.0, 10000.0, 100.0)
        a.trade_bars([bar(base + H)], "US", base + H, base + 2 * H)
        with pytest.raises(ValueError):
            a.capacity("US", D + T)
    finally:
        a.close()


class Tape:
    failed = False

    def read(self, symbol, at, through):
        return trade(charge=0.1 if at.hour in (4, 8) else 0.0)

    def capacity(self, symbol, at):
        if self.failed:
            raise ValueError("Missing previous hour")
        return LOTS

    def close(self):
        pass


def advance(hours, old=None, feed=Tape):
    return forward.advance(
        None,
        None,
        D + hours * T,
        old,
        feed=feed,
        history=lambda *_: {s.key: s for s in (STOCK, GOLD, BTC)},
    )


def publish(result):
    now = datetime.fromisoformat(result["cursor"])
    return service._public(
        {
            "as_of": now.isoformat(),
            "pools": {"cn": None, "swaps": result},
            "failed": [],
        },
        "test",
        now,
    )


def test_new_observation_starts_flat_preserves_legacy_and_does_not_backfill():
    class Legacy:
        read = Tape.read
        close = Tape.close

    old = advance(3, advance(0, feed=Legacy), feed=Legacy)
    assert "depth_study" not in old and old["fills"]
    original = deepcopy(old)
    now = advance(3.5, old)
    assert old == original
    assert now["fills"] == old["fills"] and now["us_study"] == old["us_study"]
    assert now["depth_study"]["fills"] == []
    display = publish(now)["depth_study"]
    assert (
        display["start"] == (D + 3.5 * T).isoformat()
        and display["as_of"] == (D + 3 * T).isoformat()
    )
    assert len(display["books"]) == 18 and all(
        t["equity"] == 65000 and t["adds"] == 0 for t in display["books"]
    )
    assert not advance(25, now)["depth_study"]["fills"]
    assert advance(26, now)["depth_study"]["fills"]


def test_replay_restart_is_deterministic_and_safe_for_repeated_calls():
    base = advance(0)
    full = advance(50, serialized(base))
    incremental = base
    for h in range(1, 51):
        incremental = advance(h, serialized(incremental))
    assert serialized(incremental) == serialized(full)
    assert advance(50, full) is full
    info = publish(full)["depth_study"]
    assert (
        info["initial"] == 65000 and info["limit_pct"] == 1 and info["version"] == "7.7"
    )
    accounts = {v["id"]: v for v in info["books"]}
    assert set(accounts) == set(ROLES)
    assert accounts["WU"]["fills"] == 3 and accounts["WB"]["fills"] == 1
    assert accounts["WU"]["closed"] == pytest.approx(0)
    assert all("positions" not in x and "symbols" not in x for x in info["books"])
    assert "queue" not in info and "signals" not in info


def test_missing_market_amount_deferred_without_erasing_prior_or_double_charging():
    class Broken(Tape):
        failed = True

    start = advance(0)
    prior = advance(3, start)
    original = deepcopy(prior)
    broken = advance(9, prior, Broken)
    assert prior == original
    assert broken["depth_error"] and broken["depth_study"] == prior["depth_study"]
    assert broken["cursor"] == (D + 9 * T).isoformat()
    assert broken["us_study"]["cursor"] == broken["cursor"]
    info = publish(broken)
    assert info["depth_error"] and "depth_study" not in info
    assert info["us_study"] and info["liquidity"]
    assert serialized(advance(9, broken)) == serialized(advance(9, start))


@pytest.mark.parametrize(
    "mode",
    [
        "queue",
        "role",
        "fees",
        "unknown",
        "size",
        "old",
        "duplicate",
        "version",
        "levels",
    ],
)
def test_malformed_or_stale_capped_data_never_replaces_earlier_studies(mode):
    result = advance(3, advance(0))
    study = result["depth_study"]
    account = study["accounts"][0]
    event = next(f for f in study["fills"] if f["market"] == C)
    if mode == "queue":
        account["queue"] = [[U, "notheld", 1, "stop"]]
    elif mode == "role":
        account["role"] = "WO"
    elif mode == "fees":
        account["fees"] += 0.1
    elif mode == "unknown":
        event["prior_turnover"] = 0
    elif mode == "size":
        event["quantity"] *= 2
    elif mode == "old":
        event["date"] = "2026-12-28"
    elif mode == "duplicate":
        study["fills"].append(dict(event))
    elif mode == "version":
        study["version"] = "7.6"
    else:
        account["positions"][0]["stage"] = 3
    with pytest.raises(ValueError):
        summary(study)
    info = publish(result)
    assert info["depth_error"] and "depth_study" not in info
    assert len(info["books"]) == 3 and len(info["us_study"]["pairs"]) == 2
    assert len(info["liquidity"]["books"]) == 7


def test_delayed_zero_volume_queues_from_due_hour_and_does_not_leave_dust():
    a = DepthPool("WU")
    spec = replace(STOCK, exit_line=105.0)

    def step(day, hour, metrics=LOTS):
        tick(
            a,
            spec,
            date=day,
            hour=hour,
            quote=trade(step=1, minimum=2, volume=100 if metrics[1] else 0),
            volume=metrics,
        )

    step(DAY, 1)
    a.close({spec.key: spec})
    tomorrow = "2026-12-30"
    step(tomorrow, 0)
    assert not a.waiting
    step(tomorrow, 1, (100000, 0, 0))
    step(tomorrow, 2, (0, 0, 0))
    assert a.longest_hours == 2 and spec.key in a.waiting
    step(tomorrow, 3, (0, 100000, 100))
    step(tomorrow, 4, (100000, 90000, 100))
    assert a.longest_hours == 4 and a.positions[spec.key].qty == 2
    assert a.events[-1]["quantity"] == 8
    step(tomorrow, 5)
    assert not a.positions and a.longest_hours == 5


@pytest.mark.parametrize(
    "role,treated",
    [
        ("WU", False),
        ("WO", False),
        ("NU", True),
        ("NO", True),
        ("FU", False),
        ("DO", True),
        ("DU", True),
    ],
)
def test_expensive_losing_btc_has_no_same_close_exit(role, treated):
    b = DepthPool(role)
    tick(b, BTC, quote=trade(charge=5))
    assert b.carry == 0 and b.paid == 0
    tick(b, BTC, hour=2, quote=trade(charge=0.23))
    assert not b.positions[BTC.key].pending
    b.close({BTC.key: BTC})
    assert b.positions[BTC.key].pending == treated and b.fee_signals == int(treated)
    a = DepthPool.restore(serialized(b.dump()))
    tick(a, BTC, hour=0, date="2026-12-30", quote=trade(charge=0.01))
    assert BTC.key in a.positions
    tick(a, BTC, hour=1, date="2026-12-30")
    assert (BTC.key not in a.positions) == treated
    if treated:
        assert a.events[-1]["action"] == "signal" and a.entered == a.paid == 0
        tick(a, BTC, hour=0, date="2026-12-31")
        tick(a, BTC, hour=1, date="2026-12-31")
        assert a.entered > 0 and a.paid == 0 and a.fee_signals == 1


@pytest.mark.parametrize(
    "expense,earned,mark,estimated",
    [
        (0.22, 0.0, 100.0, False),
        (0.19, 0.0, 100.0, False),
        (0.39, 0.19, 100.0, False),
        (0.32, 0.0, 102.0, False),
        (0.32, 0.0, 100.0, True),
    ],
)
def test_funding_gate_uses_net_unscaled_fees_and_never_estimates(
    expense, earned, mark, estimated
):
    a = DepthPool("NU", cost=2)
    tick(a, BTC)
    a.process(
        DAY,
        2,
        {BTC.key: BTC},
        {BTC.key: trade(charge=expense)},
        {},
        btc_estimated=estimated,
    )
    tick(a, BTC, hour=3, quote=trade(charge=-earned))
    a.close({BTC.key: replace(BTC, close=mark)})
    p = a.positions[BTC.key]
    assert a.paid == pytest.approx((expense - earned) * p.qty)
    assert a.carry == pytest.approx((2 * expense - earned) * p.qty)
    assert not a.fee_signals and not p.pending
    assert a.estimated is estimated


def test_add_to_denominator_partial_trim_does_not_reset_and_short_sign():
    b = DepthPool("NU")
    s = replace(BTC, atr=4.0, direct=-1, strength=-4.0, exit_line=110.0)
    tick(b, s)
    base = b.entered
    second = replace(s, close=88.0)
    tick(b, second, date="2026-12-30", quote=trade(88, 87, 89))
    assert b.entered == pytest.approx(base + b.events[1]["quantity"] * 88)
    entered = b.entered
    b.trim = 10.0
    before = b.positions[s.key].qty
    tick(b, second, date="2026-12-30", hour=2, quote=trade(88, 87, 89, charge=-0.5))
    assert b.entered == entered and b.paid == pytest.approx(0.5 * before)
    assert b.positions[s.key].qty < before
    b.close({s.key: second})
    assert b.positions[s.key].cycle_net > 0 and b.fee_signals == 0


def test_settled_interval_survives_invalid_volume_without_authorizing_old_gap():
    origin = int(D.timestamp() * 1000)
    inst = "US-USDT-SWAP"
    tick = 0
    wrong = set()
    omitted = set()

    class Native(PublicTape):
        def units(self, *args):
            return 0.1, 0.1

        def get(self, route, **params):
            if route == "public/funding-rate-history":
                return [
                    {
                        "instId": inst,
                        "fundingTime": origin + i * H,
                        "realizedRate": "0.001",
                    }
                    for i in (16, 8, 0, -4, -8)
                    if origin + i * H < params["after"] and i not in omitted
                ]
            if route == "public/funding-rate":
                due = 8 + tick // 8 * 8
                return [
                    {
                        "instId": inst,
                        "fundingTime": origin + due * H,
                        "nextFundingTime": origin + (due + 8) * H,
                        "ts": origin + tick * H + 1000,
                        "settState": "settled",
                        "settFundingRate": "0.001",
                        "fundingRate": "0.999",
                    }
                ]
            assert route.startswith("market/")
            return [
                [
                    origin + i * H,
                    100,
                    101,
                    99,
                    100,
                    1000,
                    1000,
                    0 if tick in wrong and i == 4 else 100000,
                    1,
                ]
                for i in range(tick)
                if origin + i * H < params["after"]
            ][::-1][: params["limit"]]

    def update(prior):
        return forward.advance(
            None,
            None,
            D + tick * T,
            serialized(prior),
            feed=Native,
            history=lambda *_: {STOCK.key: STOCK},
        )

    a = None
    for tick in range(5):
        a = update(a)
    tick = 5
    ok = update(a)
    wrong.add(5)
    bad = update(a)
    assert bad["depth_error"] and bad["depth_study"] == a["depth_study"]
    proofs = bad["depth_evidence"]
    assert len(proofs) == 1 and proofs[0]["begin"] == origin + 4 * H
    assert "fundingRate" not in proofs[0]["proof"]
    tick = 9
    omitted.add(8)
    with pytest.raises(ValueError):
        update(bad)
    omitted.clear()
    held = deepcopy(bad)
    held["depth_evidence"][0]["begin"] += H
    assert update(held)["depth_error"]
    assert update(dict(bad, depth_evidence=[]))["depth_error"]
    replay = update(bad)
    assert not replay["depth_error"] and "depth_evidence" not in replay
    assert serialized(replay) == serialized(update(ok))
    for f in replay["depth_study"]["accounts"]:
        if f["role"].endswith("U"):
            assert f["carry"] == pytest.approx(f["positions"][0]["qty"] * 0.1)


@pytest.mark.parametrize("role", ["AU", "AO", "TU", "TO"])
def test_timed_rule_counts_utc_dates_and_preserves_protection(role):
    a = DepthPool(role)
    tick(a, BTC)
    for i in range(9):
        day = (D + i * 24 * T).date().isoformat()
        a.process(day, 23, {BTC.key: BTC}, {BTC.key: trade()}, {}, btc_estimated=True)
        a.close({BTC.key: BTC})
        assert a.positions[BTC.key].pending == (i == 8)
        assert a.time_signals == int(i == 8) and not a.fee_signals
        a = DepthPool.restore(serialized(a.dump()))
    tick(a, BTC, date="2027-01-07", hour=0, quote=trade(90, 88, 91))
    assert a.events[-1]["action"] == "gap"
    assert not a.positions and a.entered_day == 0
    tick(a, BTC, date="2027-01-07", hour=1)
    assert not a.positions


def test_profitable_timer_does_not_reset_on_add_or_reduce_and_ignores_expense_trigger():
    a = DepthPool("AU")
    tick(a, BTC)
    day = a.entered_day
    tick(a, replace(BTC, close=107.0), date="2027-01-02", quote=trade(107, 106, 108))
    assert a.entered_day == day and a.events[-1]["action"] == "add"
    tick(a, BTC, date="2027-01-06", hour=23, quote=trade(108, 107, 109, charge=0.3))
    a.close({BTC.key: replace(BTC, close=108.0)})
    assert not a.positions[BTC.key].pending and a.time_signals == 0
    tick(a, BTC, date="2027-01-07", hour=23, quote=trade(102, 101, 103))
    a.close({BTC.key: replace(BTC, close=102.0)})
    assert a.time_signals == 1 and a.entered_day == day


@pytest.mark.parametrize(
    "damage", ["balance", "open", "peak", "nav", "day", "basis", "charge", "rules"]
)
def test_inconsistent_balances_suspend_only_the_new_projection(damage):
    state = advance(28, advance(0))
    record = state["depth_study"]
    a = record["accounts"][0]
    if damage == "balance":
        a["pnl"][B] += 1
    elif damage == "open":
        a["positions"][0]["qty"] += 1
    elif damage == "peak":
        a["max_drawdown"] += 5
    elif damage == "nav":
        record["nav"] = []
    elif damage == "day":
        next(q for q in record["accounts"] if q["role"] == "AU")["entered_day"] -= 1
    elif damage == "basis":
        next(q for q in record["accounts"] if q["role"] == "NU")["entered"] += 1
    elif damage == "charge":
        a["carry"] += 1
    else:
        a["time_signals"] = 1
    assert publish(state)["depth_error"] is True
    assert publish(state)["status"] == "ready" and publish(state)["us_study"]


def test_scheduled_exit_and_trade_are_distinct_on_the_dashboard():
    class Flat(Tape):
        def read(self, symbol, at, through):
            return trade()

    def play(h, old=None):
        return forward.advance(
            None, None, D + h * T, old, feed=Flat, history=lambda *_: {BTC.key: BTC}
        )

    armed = play(24 * 9, play(0))
    taken = play(24 * 9 + 2, serialized(armed))
    for result, actual in [(armed, False), (taken, True)]:
        projection = publish(result)["depth_study"]["books"]
        assert len(projection) == 18
        for book in projection:
            if book["id"].startswith(("A", "T")):
                assert book["time_signals"] == 1
                assert book["fills"] == 1 + int(actual)
                assert book["closed"] < 0 if actual else abs(book["closed"]) < 1e-7
            else:
                assert "time_signals" not in book and book["fills"] == 1
                assert abs(book["closed"]) < 1e-7


def test_exit_archive_reproducible_and_offline():
    from pathlib import Path
    from runpy import run_path

    script = run_path(str(Path(__file__).parents[1] / "scripts/render_exits77.py"))
    page = (script["BASE"] / script["PAGE"]).read_text(encoding="utf8")
    assert script["render"]() == page
    payload = json.loads(
        page.split('type="application/json" id="archive">', 1)[1].split("</script>", 1)[
            0
        ]
    )
    assert len(payload) == 512
    assert all(set(g) == set("ONA") for g in payload.values())
    assert sum(len(x["months"]) for g in payload.values() for x in g.values()) == 87168
    assert sum(len(x["years"]) for g in payload.values() for x in g.values()) == 7680
    assert "connect-src 'none'" in page and "fetch(" not in page
    assert "五年训练没通过" in page
    k = "okx/2023-12-25/W/1/normal/BCU/mix/fixed"
    summary = payload[k]
    assert (summary["A"]["ending"] - summary["O"]["ending"]) == pytest.approx(
        26448.320014, abs=0.0001
    )
    assert summary["O"]["btc_adds"] == summary["A"]["btc_adds"] == 17
    assert (
        payload[k.replace("2023-12-25", "2026-01-01")]["A"]["off_closed"]
        < payload[k.replace("2023-12-25", "2026-01-01")]["O"]["off_closed"]
    )


def test_exit_archive_detects_financial_inconsistency(tmp_path):
    from pathlib import Path
    from runpy import run_path

    script = run_path(str(Path(__file__).parents[1] / "scripts/render_exits77.py"))
    infile = script["BASE"] / "组合退出.csv"
    lines = infile.read_text(encoding="utf8").splitlines()
    first = lines[1].split(",")
    first[lines[0].split(",").index("cash")] = "9999999"
    (tmp_path / infile.name).write_text(
        lines[0] + "\n" + ",".join(first) + "\n", encoding="utf8"
    )
    with pytest.raises(ValueError):
        script["paths"](tmp_path)
