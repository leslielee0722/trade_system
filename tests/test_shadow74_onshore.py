"""Synthetic daily tape only. No network or brokerage access."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from quant_system.strategies.pools74 import onshore as cn

START = "2026-12-29"
NEXT = "2026-12-30"
LAST = "2026-12-31"
AFTER = "2027-01-04"


def at(day, clock="07:00"):
    return datetime.fromisoformat(f"{day}T{clock}:00+00:00")


@pytest.fixture
def tape(tmp_path, monkeypatch):
    sessions = cn._extended_schedule(cn.CN)[0].index
    sessions = sessions[sessions <= AFTER][-200:]
    symbols = [f"60{i:04}.SH" for i in range(105)]
    history = tmp_path / "a_share" / "1d"
    history.mkdir(parents=True)
    eligible = {}
    digests = {}
    calls = []
    benchmark = pd.DataFrame(
        {"close": np.linspace(3000, 3200, len(sessions))}, index=sessions
    )

    def fetch(symbol, bars, timeout):
        assert (symbol, bars, timeout) == ("000001.SH", 200, 4)
        calls.append(symbol)
        return benchmark

    def authority(root, date):
        assert root == tmp_path
        return {
            "ready": date in eligible,
            "eligible_symbols": eligible.get(date),
            "raw_sha256": digests.get(date),
        }

    def snapshot(day, *, exclude=(), **fields):
        path = (
            tmp_path / "a_share" / "universe_snapshots" / day / "raw_snapshot.parquet"
        )
        path.parent.mkdir(exist_ok=True, parents=True)
        values = {
            "symbol": symbols,
            "name": "样本",
            "trade_date": day,
            "prev_close": 10.0,
            "open": 10.0,
            "high": 10.1,
            "low": 9.9,
            "close": 10.0,
            "volume": 6e6,
            "amount": 60e6,
            "float_mktcap_yi": 80.0,
        }
        values.update(fields)
        pd.DataFrame(values).to_parquet(path, index=False)
        eligible[day] = [sym for sym in symbols if sym not in exclude]
        digests[day] = sha256(path.read_bytes()).hexdigest()

    def prepare(*, bear=False):
        days = sessions[sessions < START]
        # Include unrelated post-cutoff rows to detect accidental look-ahead.
        cl = np.r_[
            np.linspace(10, 8.02, len(days))
            if bear
            else np.linspace(8, 9.98, len(days)),
            [10, 10, 10, 99999],
        ]
        frame = pd.DataFrame(
            {
                "close": cl,
                "low": cl - 0.1,
                "high": cl + 0.1,
                "volume": 6e6,
                "turnover": 60e6,
            },
            index=sessions.rename("timestamp"),
        )
        sample = history / "sample.parquet"
        frame.to_parquet(sample)
        for sym in symbols:
            (history / (sym.replace(".", "_") + ".parquet")).hardlink_to(sample)
        if bear:
            benchmark["close"] = np.linspace(3200, 3000, len(sessions))
            snapshot(START, open=8.05, high=8.5, low=7.9, close=8.0, prev_close=8.02)
        else:
            snapshot(START, prev_close=9.98)
        return cn.advance(tmp_path, at(START), None)

    monkeypatch.setattr(cn, "load_authoritative_a_share_universe_for_date", authority)
    monkeypatch.setattr(cn, "fetch_tencent_fqkline", fetch)
    return SimpleNamespace(
        root=tmp_path,
        prepare=prepare,
        snapshot=snapshot,
        benchmark=benchmark,
        symbols=symbols,
        calls=calls,
        digests=digests,
    )


def test_cold_start_and_same_session_do_not_trade_or_fetch(tape):
    s = tape.prepare()
    assert s["date"] == START
    assert s["cash"] == 200_000 and not s["fills"]
    assert s["book"]["as_of"] == START + "T07:00:00+00:00"
    assert s["book"]["positions"] == 0 and s["book"]["gross_pct"] == 0
    assert s["days"][0]["weekly"] and s["days"][0]["gate"] == 1
    assert len(s["queue"]) == 105
    assert {m["action"] for m in s["book"]["signals"]} == {"watch"}
    assert cn.advance(tape.root, at(NEXT, "06:59"), s) is s
    assert len(tape.calls) == 1
    assert json.loads(json.dumps(s, allow_nan=False)) == s


def test_bearish_short_orders_need_verified_inventory(tape):
    s = tape.prepare(bear=True)
    assert s["days"][0]["gate"] == -1
    assert s["days"][0]["denied_missing_borrow"] == 105
    assert {(m["action"], m["side"]) for m in s["book"]["signals"]} == {
        ("blocked", "SHORT")
    }
    assert not s["queue"]
    tape.snapshot(NEXT, prev_close=8.0, open=8.0, high=8.1, low=7.9, close=8.0)
    updated = cn.advance(tape.root, at(NEXT), s)
    assert not updated["fills"] and updated["cash"] == cn.INITIAL


def test_missing_sessions_fail_atomically_and_replay_in_order(tape):
    s = tape.prepare()
    old = deepcopy(s)
    tape.snapshot(NEXT)
    tape.snapshot(AFTER)
    with pytest.raises(ValueError, match=LAST):
        cn.advance(tape.root, at(AFTER), s)
    assert old == s
    tape.snapshot(LAST)
    multiple = cn.advance(tape.root, at(AFTER), s)
    one = s
    for day in (NEXT, LAST, AFTER):
        one = cn.advance(
            tape.root,
            at(day),
            json.loads(json.dumps(one, sort_keys=True, allow_nan=False)),
        )
    assert [d["date"] for d in multiple["days"]] == [START, NEXT, LAST, AFTER]
    assert multiple == one
    assert multiple["book"]["positions"] == 10
    assert multiple["days"][1]["risk"] <= 0.04 * multiple["book"]["equity"]
    assert all(
        f["date"] == NEXT and f["price"] == 10.01 and f["fee"] == 5
        for f in multiple["fills"]
    )
    assert multiple["book"]["equity"] == pytest.approx(
        cn.INITIAL - sum(f["qty"] * 0.01 + 5 for f in multiple["fills"])
    )


def test_entry_day_stop_lower_lock_then_exit_dropped_symbols(tape):
    s = tape.prepare()
    expected = [o["symbol"] for o in s["queue"][:10]]
    tape.snapshot(NEXT, low=9.2, exclude=expected)
    opened = cn.advance(tape.root, at(NEXT), s)
    assert set(opened["holdings"]) == set(expected)
    assert all(p["exit"] == "日内触及止损" for p in opened["holdings"].values())
    tape.snapshot(LAST, open=9.0, high=9.0, low=9.0, close=9.0, exclude=expected)
    locked = cn.advance(tape.root, at(LAST), opened)
    assert locked["fills"] == opened["fills"]
    tape.snapshot(
        AFTER,
        open=9.05,
        high=9.1,
        low=8.95,
        close=9.0,
        prev_close=9.0,
        exclude=expected,
    )
    closed = cn.advance(tape.root, at(AFTER), locked)
    assert not closed["holdings"]
    exits = [f for f in closed["fills"] if f["action"] == "exit"]
    assert len(exits) == 10
    assert all(f["date"] == AFTER and f["price"] == 9.04 for f in exits)
    assert closed["realized"] == pytest.approx(
        sum(f["qty"] * (9.04 - 10.01) for f in exits) - closed["fees"]
    )
    assert closed["cash"] == pytest.approx(cn.INITIAL + closed["realized"])


def test_rejects_incomplete_data_or_clock(tape):
    s = tape.prepare()
    tape.snapshot(NEXT)
    with pytest.raises(ValueError, match="时区"):
        cn.advance(tape.root, at(NEXT).replace(tzinfo=None), s)
    with pytest.raises(ValueError, match="交易日错误"):
        cn.advance(tape.root, at("2026-12-28"), s)
    tape.digests[NEXT] = "bad_digest"
    with pytest.raises(ValueError, match="已变更"):
        cn.advance(tape.root, at(NEXT), s)
    tape.benchmark.loc[pd.Timestamp(NEXT), "close"] = np.nan
    with pytest.raises(ValueError, match="上证综指"):
        cn.advance(tape.root, at(NEXT), s)


@pytest.mark.parametrize(
    ("symbol", "price", "buy", "fill"),
    [
        ("600000.SH", 11, True, None),
        ("600000.SH", 9, False, None),
        ("300001.SZ", 11, True, 11.01),
        ("688001.SH", 8, False, None),
    ],
)
def test_exchange_bands(symbol, price, buy, fill):
    bar = SimpleNamespace(symbol=symbol, prev_close=10.0, open=price, name="样本")
    assert cn._fill(bar, buy) == fill


def test_pyramid_only_on_strength_and_protect_paid_costs(tape):
    s = tape.prepare()
    sym = s["queue"][0]["symbol"]

    def enter(day, px, add):
        order = {"symbol": sym, "add": add, "cap": 300_000, "atr": 0.30, "close": px}
        bar = SimpleNamespace(symbol=sym, open=px, prev_close=px, name="样本")
        if sym in s["holdings"]:
            s["holdings"][sym]["mark"] = px
        cn._buy(s, order, bar, day)
        return s["holdings"][sym]

    first = enter(NEXT, 10.0, False)
    assert first["qty"] == 700
    assert enter(LAST, 9.99, True) == first
    second = enter(LAST, 11.5, True)
    assert second["qty"] == 1000 and second["adds"] == 1
    third = enter(AFTER, 12.50, True)
    assert third["qty"] == 1100 and third["adds"] == 2
    assert third["stop"] > second["stop"] > first["stop"]
    assert third["stop"] * third["qty"] > third["basis"] + third["fees"]
    assert len(s["fills"]) == 3


@pytest.mark.parametrize(
    ("clock", "eligible"), [("01:29", True), ("01:30", False), ("06:00", False)]
)
def test_first_start_cannot_retroactively_trade_passed_open(tape, clock, eligible):
    tape.prepare()
    boot = cn.advance(tape.root, at(NEXT, clock), None)
    assert boot["date"] == START
    assert bool(boot["queue"]) == eligible
    if not eligible:
        assert "启动前" in boot["book"]["notice"]
        assert boot["days"][-1]["skipped_before_start"] == 105
        assert {s["action"] for s in boot["book"]["signals"]} == {"blocked"}
    tape.snapshot(NEXT)
    updated = cn.advance(tape.root, at(NEXT), boot)
    assert bool(updated["fills"]) == eligible


def test_no_substitute_business_days_at_holidays_or_outside_calendar(tape):
    tape.prepare()
    tape.snapshot(LAST)
    first = cn.advance(tape.root, at("2027-01-01"), None)
    assert first["date"] == LAST and "notice" not in first["book"]
    assert cn.advance(tape.root, at(AFTER, "01:29"), first) is first
    during = cn.advance(tape.root, at(AFTER, "01:30"), None)
    assert "启动前" in during["book"]["notice"]
    from quant_system.live.market_clock import CalendarCoverageError

    last_trusted = cn._extended_schedule(cn.CN)[1]
    with pytest.raises(CalendarCoverageError):
        cn.advance(
            tape.root, at(str((last_trusted + pd.Timedelta(days=1)).date())), first
        )


def test_refuses_tampered_cash_fills_positions_or_queue(tape):
    s = tape.prepare()
    broken = deepcopy(s)
    broken["queue"][0]["atr"] = 0
    with pytest.raises(ValueError, match="待核信号"):
        cn.advance(tape.root, at(START), broken)
    tape.snapshot(NEXT)
    updated = cn.advance(tape.root, at(NEXT), s)
    for mutate in ("cash", "fills", "book", "holdings"):
        broken = deepcopy(updated)
        if mutate == "cash":
            broken["cash"] += 100
        elif mutate == "fills":
            broken["fills"][0]["fee"] += 1
        elif mutate == "book":
            broken["book"]["equity"] += 500
        else:
            next(iter(broken["holdings"].values()))["closes"][0] = float("nan")
        with pytest.raises(ValueError):
            cn.advance(tape.root, at(NEXT), broken)


def test_drawdown_throttles_risk_then_freezes_and_lowers_exposure(tape):
    s = tape.prepare()
    tape.snapshot(NEXT)
    tape.snapshot(LAST)
    tape.snapshot(AFTER)
    normal = cn.advance(tape.root, at(NEXT), s)
    # Simulate a previously recorded peak above the present NAV. All holdings
    # stay flat so the only drift comes from fees and adverse execution.
    s["peak"] = cn.INITIAL / 0.84
    s["book"]["drawdown_pct"] = 16.0
    scaled = cn.advance(tape.root, at(NEXT), s)
    assert scaled["fills"][0]["qty"] < normal["fills"][0]["qty"]
    scaled["peak"] = scaled["book"]["equity"] / 0.74
    scaled["book"]["drawdown_pct"] = 26.0
    stopped = cn.advance(tape.root, at(LAST), scaled)
    assert stopped["halted"] and not stopped["queue"]
    assert all("停机" in p["exit"] for p in stopped["holdings"].values())
    flat = cn.advance(tape.root, at(AFTER), stopped)
    assert flat["halted"] and not flat["holdings"]
    assert flat["book"]["gross_pct"] == 0


def test_rebase_is_cash_neutral_and_suspension_preserves_mark(tape):
    s = tape.prepare()
    tape.snapshot(NEXT)
    opened = cn.advance(tape.root, at(NEXT), s)
    sym = next(iter(opened["holdings"]))
    volume = [0 if x == sym else 6e6 for x in tape.symbols]
    tape.snapshot(LAST, volume=volume)
    paused = cn.advance(tape.root, at(LAST), opened)
    assert paused["holdings"][sym] == opened["holdings"][sym]
    assert any(
        event["symbol"] == sym and event["action"] == "blocked"
        for event in paused["book"]["signals"]
    )
    tape.snapshot(AFTER, prev_close=5.0, open=5.0, high=5.05, low=4.95, close=5.0)
    after = cn.advance(tape.root, at(AFTER), paused)
    assert after["cash"] == opened["cash"]
    assert after["fills"] == opened["fills"]
    assert after["book"]["equity"] == opened["book"]["equity"]
    assert after["holdings"][sym]["qty"] == opened["holdings"][sym]["qty"] * 2
    assert after["holdings"][sym]["stop"] == opened["holdings"][sym]["stop"] / 2


def test_no_history_does_not_advance_the_clock(tape):
    tape.snapshot(START)
    with pytest.raises(ValueError, match="历史报价"):
        cn.advance(tape.root, at(START), None)


def test_missing_last_session_cannot_create_a_low_volatility_entry(tape):
    state = tape.prepare()
    sym = state["queue"][0]["symbol"]
    path = tape.root / "a_share" / "1d" / (sym.replace(".", "_") + ".parquet")
    history = pd.read_parquet(path)
    path.unlink()
    history.drop(pd.Timestamp("2026-12-28")).to_parquet(path)
    actual = cn.advance(tape.root, at(START), None)
    quality = actual["days"][-1]
    assert quality["stale_history"] == 1 and quality["history"] == 104
    assert sym not in {q["symbol"] for q in actual["queue"]}


def test_missing_yesterday_still_protects_held_position(tape):
    state = tape.prepare()
    tape.snapshot(NEXT)
    opened = cn.advance(tape.root, at(NEXT), state)
    sym = next(iter(opened["holdings"]))
    path = tape.root / "a_share" / "1d" / (sym.replace(".", "_") + ".parquet")
    history = pd.read_parquet(path)
    path.unlink()
    history.drop(pd.Timestamp(NEXT)).to_parquet(path)
    tape.snapshot(LAST, low=9.1)
    updated = cn.advance(tape.root, at(LAST), opened)
    assert updated["days"][-1]["stale_history"] == 1
    assert updated["holdings"][sym]["exit"] == "日内触及止损"
    assert sym not in {q["symbol"] for q in updated["queue"]}


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("scale", [1.0, 0.5])
def test_pending_candidate_survives_day_file_lag_and_rebases(tape, legacy, scale):
    s = tape.prepare()
    sym = s["queue"][0]["symbol"]
    if legacy:
        for o in s["queue"]:
            del o["tail"]
    old = deepcopy(s)
    tape.snapshot(
        NEXT,
        close=10 * scale,
        open=10 * scale,
        high=10.10 * scale,
        low=9.90 * scale,
        prev_close=10 * scale,
    )
    expected = cn.advance(tape.root, at(NEXT), s)
    path = tape.root / "a_share" / "1d" / (sym.replace(".", "_") + ".parquet")
    h = pd.read_parquet(path)
    path.unlink()
    h.drop(pd.Timestamp(START)).to_parquet(path)
    actual = cn.advance(tape.root, at(NEXT), s)
    assert actual["holdings"][sym] == expected["holdings"][sym]
    assert actual["fills"] == expected["fills"]
    assert actual["days"][-1]["stale_history"] == 1
    assert actual["holdings"][sym]["closes"][-2:] == [10 * scale, 10 * scale]
    assert not any(o["symbol"] == sym for o in actual["queue"])
    assert s == old


@pytest.mark.parametrize("field", ["closes", "ranges"])
def test_pending_tail_must_match_signal_day(tape, field):
    st = tape.prepare()
    st["queue"][0]["tail"][field][-1] += 1
    with pytest.raises(ValueError, match="候选历史"):
        cn.advance(tape.root, at(START), st)


def test_old_queue_cannot_reconstruct_from_revised_snapshot(tape):
    st = tape.prepare()
    del st["queue"][0]["tail"]
    tape.snapshot(NEXT)
    tape.snapshot(START, high=11)
    with pytest.raises(ValueError, match="候选原始截面"):
        cn.advance(tape.root, at(NEXT), st)
