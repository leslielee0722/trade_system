"""No account gateways. Act on a closed hour and reconcile independent paper snapshots."""

import pytest
from test_shadow714 import DT, T0, clone, view
from test_shadow731 import Broken, Tape, step

from quant_system.backtest.shared_pool import Position
from quant_system.strategies.pools74 import allocation as a
from quant_system.strategies.pools74.minute_order import receipt
from quant_system.strategies.pools74.swaps import Quote, Signal


def public(state):
    return {r["id"]: r for r in view(state)["allocation_study"]["books"]}


def test_separate_roster_resumes_without_relabeling_old_data():
    prior = clone(step(27, step(0)))
    prior.pop("allocation_study")
    prior.pop("allocation_error")
    original = clone(prior)
    now = step(27.20, prior)
    assert original == prior
    assert {k: clone(now[k]) for k in prior} == original
    data = now["allocation_study"]
    assert data["start"] == (T0 + 27.2 * DT).isoformat()
    assert all(
        x["equity"] == 65000 and not x["proposals"] and not x["fills"]
        for x in public(now).values()
    )
    assert set(public(now)) == set(a.PLANS)
    later = step(80, now)
    assert clone(later) == clone(step(80, clone(step(48, now))))
    assert all(e["date"] > "2026-10-08" for e in later["allocation_study"]["fills"])
    assert step(80, later) is later


def test_full_tape_account_matches_old_group_and_disabled_markets_cannot_fill():
    Tape.calls.clear()
    s = step(99, step(0))
    assert len(set(Tape.calls)) == len(Tape.calls) > 0
    full = public(s)
    old = {v["id"]: v for v in view(s)["minute_study"]["books"]}
    assert len(full) == 16
    for key, r in full.items():
        arm = key.split("_")[1]
        assert r["proposals"] >= r["blocked_new"] + r["conflicts"] + r["opened"]
        assert r["btc"] + r["commodity"] + r["us"] == pytest.approx(r["equity"] - 65000)
        if arm == "BCU":
            original = old[key[:4]]
            for k in set(original) - {"id"}:
                assert r[k] == original[k]
        if "U" not in arm:
            assert r["us"] == 0
        if "C" not in arm:
            assert r["commodity"] == 0
        if arm == "B":
            assert r["proposals"] == 0 and r["btc_pct"] == pytest.approx(r["gross_pct"])
    assert any(x["us"] != 0 for x in full.values())
    for e in s["allocation_study"]["fills"]:
        assert e["market"] in a.DEFINITIONS[e["plan"]][1]


def test_data_gap_retains_comparison_without_reset_or_partial_install():
    base = step(0)
    before = clone(base)
    fail = step(2, base, Broken)
    assert clone(base) == before
    assert fail["allocation_error"]
    assert clone(fail["allocation_study"]) == before["allocation_study"]
    assert "allocation_study" not in view(fail)
    assert view(fail)["permit_study"]["books"]
    assert clone(step(6, clone(fail))) == clone(step(6, base))


@pytest.mark.parametrize(
    "change",
    [
        "day",
        "truncated",
        "amount",
        "reason",
        "fake",
        "clock",
        "disabled",
        "version",
        "missing",
    ],
)
def test_corrupt_comparison_does_not_mask_earlier_studies(change):
    s = clone(step(29, step(0)))
    block = s["allocation_study"]
    account = block["accounts"][0]
    batch = account["batches"][0]
    if change == "day":
        batch["date"] = "2026-10-01"
        batch["digest"] = receipt(batch)
    elif change == "truncated":
        account["batches"] = []
    elif change == "amount":
        batch["requests"][0][2] *= 1.02
        batch["digest"] = receipt(batch)
    elif change == "reason":
        batch["requests"][0][-1] = "btc_prior"
        batch["digest"] = receipt(batch)
    elif change == "fake":
        batch["equity"] += 1
    elif change == "clock":
        block["cursor"] = "2026-10-08T03:11:00+00:00"
    elif change == "disabled":
        nxt = block["accounts"][3]
        nxt["pnl"][a.U] = 300
    elif change == "missing":
        del account["batches"]
    else:
        block["version"] = "7.31"
    frozen = clone(block)
    result = view(s)
    assert result["allocation_error"] and "allocation_study" not in result
    assert len(result["minute_study"]["books"]) == 20
    future = step(60, s)
    assert future["allocation_error"] and clone(future["allocation_study"]) == frozen
    assert future["minute_study"]["cursor"] == (T0 + 60 * DT).isoformat()


@pytest.mark.parametrize(
    "held,expected", [(586.0, "btc_prior"), (584.99, "btc_fee"), (580.0, "")]
)
def test_precheck_can_block_a_new_bid_without_preventing_protective_sale(
    held, expected
):
    p = a.AllocationPool("JFS2_BCU")
    coin = a.minute.BTC
    target = a.U, "NEW"
    sale = a.C, "OLD"
    p.positions[coin] = Position(*coin, 1, held, held, 100, 2, 99.0, 100)
    p.positions[sale] = Position(*sale, 1, 1.0, 1.0, 100, 2, 98.0, 100)
    p.positions[sale].pending = True
    q = Quote(100.0, 100.5, 99.5, 100.0, 1e6, 0.01, 0.01)
    quotes = {coin: q, target: q, sale: q}
    volumes = {sale: (1e8, 1e8, 100.0), target: (1e8, 1e8, 100.0)}
    # No BTC registration on this bar. Exits never buy room for new orders.
    non = {target: Signal(*target, 100.0, 1.0, 1e6, 1.0, 90.0, 1)}
    p.hour = 1
    p.stamp = 10000
    p._register = lambda *unused: None
    p._orders(
        "2026-10-12",
        1,
        {**non, coin: Signal(*coin, 100.0, 1.0, 1e6, 0.0, 100.0, 0)},
        quotes,
        volumes,
    )
    assert p.batches[0]["requests"][0][-1] == expected
    assert (target in p.positions) == (not expected)
    assert sale not in p.positions and p.positions[coin].qty == held
    assert p.events[0]["symbol"] == "OLD"
    assert p._admitted == ({target} if not expected else set())
