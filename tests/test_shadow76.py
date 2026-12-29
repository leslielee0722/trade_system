"""Synthetic tests for a read-only, per-simulation liquidity diagnostic."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from quant_system.live import pools74
from quant_system.strategies.pools74 import forward, liquidity
from quant_system.strategies.pools74.quotes import HOUR_MS, PublicTape
from quant_system.strategies.pools74.swaps import B, C, Signal, U

ORIGIN = datetime(2026, 12, 29, tzinfo=UTC)
T = timedelta(hours=1)
H = HOUR_MS


def fill(usd=100, denominator=10000, **kw):
    event = {
        "date": "2026-12-29",
        "plan": "wait",
        "hour": 1,
        "market": U,
        "symbol": "EXAMPLE",
        "price": 100.0,
        "quantity": usd / 100.0,
        "hour_turnover_usdt": denominator,
        "note": "not for publication",
    }
    return {**event, **kw}


def record(*events):
    return {"cursor": (ORIGIN + 5 * T).isoformat(), "fills": list(events)}


def history(*_):
    tests = (
        Signal(U, "EXAMPLE", 100, 2, 1e8, 5, 95, 1),
        Signal(C, "METAL", 100, 2, 1e8, 6, 95, -1),
        Signal(B, "BTC", 100, 2, 1e8, 9, 95, 1),
    )
    return {s.key: s for s in tests}


def test_counts_one_denominator_for_open_and_exit_in_same_hour():
    data = record(
        fill(6000, action="open"),
        fill(6000, action="stop"),
        fill(100, hour=2),
        fill(10000, hour=3),
        fill(1, market=C, symbol="METAL"),
        fill(1, plan="reference"),
    )
    before = deepcopy(data)
    view = liquidity.summary(data)
    assert data == before
    assert view["version"] == "7.6"
    first, second, third = view["books"]
    assert (first["fills"], first["hours"], first["missing"]) == (5, 4, 0)
    assert first["exceeds_hour"] == 1 and first["above_one_pct"] == 2
    assert first["worst"] == {
        "market": "US_STOCK",
        "symbol": "EXAMPLE",
        "at": (ORIGIN + T).isoformat(),
        "notional": 12000.0,
        "turnover": 10000.0,
        "share_pct": 120.0,
    }
    assert second["fills"] == 0 and second["worst"] is None
    assert third["hours"] == 1 and third["worst"]["share_pct"] == 0.01
    assert "note" not in str(view) and "quantity" not in str(view)


@pytest.mark.parametrize("value", [0, -1, None, float("nan"), float("inf"), True, "10"])
def test_invalid_or_mixed_observations_cannot_imply_capacity(value):
    old = fill()
    del old["hour_turnover_usdt"]
    data = record(
        old, fill(10, value, hour=2), fill(20, hour=3), fill(20, 20000, hour=3)
    )
    book = liquidity.summary(data)["books"][0]
    assert book["hours"] == book["missing"] == 3 and book["worst"] is None
    assert book["above_one_pct"] == book["exceeds_hour"] == 0
    json.dumps(book, allow_nan=False)


def test_same_notional_in_two_virtual_accounts_is_not_additive():
    data = record(fill(8000))
    data["us_study"] = record(fill(8000, plan="WU"), fill(8000, plan="FU"))
    view = liquidity.summary(data)
    assert len(view["books"]) == 7
    assert all(not b["exceeds_hour"] for b in view["books"])
    assert [b["id"] for b in view["books"] if b["fills"]] == ["wait", "WU", "FU"]
    data["study_error"] = True
    assert len(liquidity.summary(data)["books"]) == 3


def test_hour_published_amount_is_not_volume_or_rounded_quantity():
    row = [
        "1787965200000",
        "18.09",
        "18.09",
        "18.09",
        "18.09",
        "2",
        "0.2",
        "3.618",
        "1",
    ]
    assert liquidity.turnover(row) == 3.618
    assert liquidity.turnover(row[:-1] + ["0"]) is None
    for i, value in (
        (5, 0),
        (6, None),
        (6, 2),
        (7, ""),
        (7, "nan"),
        (7, 0),
        (7, True),
        (7, "inf"),
    ):
        changed = row.copy()
        changed[i] = value
        assert liquidity.turnover(changed) is None


def test_timestamp_guard_rejects_invalid_hours_and_inconsistent_accounts():
    for malformed in [
        fill(hour=-1),
        fill(hour=True),
        fill(hour=5),
        fill(date="2026-12-30"),
        fill(price=-1),
        fill(quantity=0),
    ]:
        with pytest.raises(ValueError):
            liquidity.summary(record(malformed))
    with pytest.raises(ValueError):
        liquidity.summary(dict(record(), cursor="2026-12-29T03:00:00"))
    with pytest.raises(ValueError):
        liquidity.summary(
            dict(record(), us_study=dict(record(), cursor=ORIGIN.isoformat()))
        )


class Tape(PublicTape):
    amount = "100"

    def units(self, symbol):
        return 0.01, 0.01

    def get(self, route, **params):
        if route == "public/funding-rate-history":
            return [
                {
                    "instId": params["instId"],
                    "fundingTime": str(int(ORIGIN.timestamp()) * 1000 - i * 8 * H),
                    "realizedRate": "0.001",
                }
                for i in (0, 1, 2)
            ]
        stamp = params["after"] - H
        if route == "market/history-mark-price-candles":
            return [[stamp, 100, 101, 99, 100, "1"]]
        assert route == "market/history-candles"
        return [[stamp, 100, 101, 99, 100, 10, 1, self.amount, "1"]]


def advance(now, prev=None, feed=Tape):
    return forward.advance(None, None, now, prev, feed=feed, history=history)


def test_capture_is_post_fill_only_and_legacy_stays_unknown():
    class Unknown(Tape):
        amount = ""

    now = ORIGIN + 2 * T
    original = advance(ORIGIN)
    v = advance(now, original)
    unknown = advance(now, original, Unknown)
    for a, b in [(v, unknown), (v["us_study"], unknown["us_study"])]:
        assert a["accounts"] == b["accounts"] and a["nav"] == b["nav"]
        assert len(a["fills"]) and len(a["fills"]) == len(b["fills"])
        for new, old in zip(a["fills"], b["fills"], strict=True):
            assert (
                old["hour_turnover_usdt"] is None and new["hour_turnover_usdt"] == 100
            )
            assert old == dict(new, hour_turnover_usdt=None)
            del old["hour_turnover_usdt"]
    state = {"as_of": now.isoformat(), "pools": {"cn": None, "swaps": v}, "failed": []}
    view = pools74._public(state, "execution", now)
    assert len(view["liquidity"]["books"]) == 7
    assert all(
        b["missing"] == 0 and b["exceeds_hour"] > 0 for b in view["liquidity"]["books"]
    )
    resumed = advance(now + T, unknown)
    assert all(
        b["missing"] == b["hours"] > 0 for b in liquidity.summary(resumed)["books"]
    )
    assert resumed["accounts"] == advance(now + T, v)["accounts"]
    v["fills"][0]["hour"] = 24
    partial = pools74._public(state, "execution", now)
    assert (
        "liquidity" not in partial
        and "容量" in partial["message"]
        and partial["books"] == view["books"]
    )


def test_held_quote_uses_real_trades_not_mark_bars_or_forecasts():
    feed = Tape()
    try:
        first = ORIGIN + T
        q = feed.read("EXAMPLE", first, first + T)
        assert q.volume == 10 and q.funding == 0
        assert feed.observed_turnover == {
            ("EXAMPLE", int(first.timestamp()) * 1000): 100.0
        }
    finally:
        feed.close()


def test_published_capacity_surface_matches_archived_numbers():
    from pathlib import Path
    from runpy import run_path

    root = Path(__file__).resolve().parents[1]
    script = run_path(str(root / "scripts/render_capacity76.py"))
    page = (script["BASE"] / script["PAGE"]).read_text()
    assert script["render"]() == page
    payload = json.loads(
        page.split('id="values" type="application/json">', 1)[1].split("</script>", 1)[
            0
        ]
    )
    assert len(payload) == 1536
    assert sum(len(row["months"]) for row in payload.values()) == 87168
    assert all(len(k.split("|")) == 8 for k in payload)
    assert "connect-src 'none'" in page
    assert "fetch(" not in page
