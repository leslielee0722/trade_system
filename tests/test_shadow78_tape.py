"""Offline regression tests for shared hourly quotes and independent catch-up."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from quant_system.strategies.pools74 import combo, depth, forward, quotes
from quant_system.strategies.pools74.swaps import B, C, Signal

DAY = datetime(2026, 12, 3, tzinfo=UTC)  # first Thursday, after monthly selection
HOUR = timedelta(hours=1)
BASE = int(DAY.timestamp()) * 1000
TRADE = "market/history-candles"
MARK = "market/history-mark-price-candles"
BTC = Signal(B, "BTC", 100.0, 2.0, 1e9, 5.0, 90.0, 1)
MONTHLY = Signal(C, "XAU", 100.0, 2.0, 1e9, 5.0, 90.0, 0, vote=8)


def ms(hour):
    return BASE + hour * quotes.HOUR_MS


class LocalTape(quotes.PublicTape):
    """Only the data source is synthetic. Use real parsing, caches and funding."""

    def __init__(self, *, gap=None, stop=False, conflict=None, hourly=False):
        super().__init__()
        self.gap = gap
        self.stop = stop
        self.conflict = conflict
        self.hourly = hourly
        self.reads = 0

    def units(self, symbol):
        return 0.1, 0.1

    def get(self, route, **p):
        revised = self.reads > 1
        if route == "public/funding-rate":
            assert self.hourly
            if not revised:
                return []
            return [
                {
                    "instId": p["instId"],
                    "fundingTime": ms(8),
                    "nextFundingTime": ms(16),
                    "ts": ms(1),
                    "settState": "settled",
                    "settFundingRate": "0.0002"
                    if self.conflict == ("rate", 0)
                    else "0.0001",
                }
            ]
        end = (p["after"] - BASE) // quotes.HOUR_MS
        if route == "public/funding-rate-history":
            return [
                {
                    "instId": p["instId"],
                    "fundingTime": ms(h),
                    "realizedRate": "0.0002"
                    if revised and self.conflict == ("rate", h)
                    else "0.0001",
                }
                for h in ((0, -1, -2) if self.hourly else (8, 0, -8, -16))
                if h < end
            ]
        assert route in (TRADE, MARK) and p["bar"] == "1H"
        if route == TRADE and p["limit"] > 2:
            self.reads += 1
        rows = []
        # Ascending rows put the conflict last to expose premature cache writes.
        for h in range(end - p["limit"], end):
            if self.gap == (route, h):
                continue
            changed = self.reads > 1 and self.conflict == (route, h)
            low = 90.0 if self.stop and h == 2 else 99.0
            row = [str(ms(h)), 100.0, 101.0, low, 100.0]
            if changed:
                row[2] = 105.0
                row[4 if route == TRADE else 1] = 105.0
            if route == TRADE:
                row.extend([100.0, 100.0, 10000.0])
            rows.append([*row, "1"])
        return rows

    def snapshot(self):
        return deepcopy(
            (
                self.cache,
                self.entry_quotes,
                self.observed_turnover,
                self.depth_bars,
                self.windows,
                self.retry_evidence,
            )
        )


def advance(hour, previous=None, *, signals=(BTC,), tape=LocalTape, **kwargs):
    return forward.advance(
        None,
        None,
        DAY + hour * HOUR,
        previous,
        history=lambda *_: {s.key: s for s in signals},
        feed=lambda: tape(**kwargs),
    )


@pytest.mark.parametrize("route", [TRADE, MARK])
def test_missing_after_stop_does_not_block_batch_but_held_gap_is_fatal(route):
    opened = advance(2, advance(0))
    prior = deepcopy(opened)
    gap = (route, 3)
    closed = advance(3, opened, stop=True, gap=gap)
    sequential = advance(4, closed, stop=True, gap=gap)
    batched = advance(4, opened, stop=True, gap=gap)
    assert batched == sequential == advance(4, opened, stop=True)
    assert not batched["depth_error"] and not batched["combo_error"]
    assert len(depth.summary(batched["depth_study"])["books"]) == 18
    assert len(combo.summary(batched["combo_study"])["books"]) == 8
    for book in (
        batched,
        batched["us_study"],
        batched["depth_study"],
        batched["combo_study"],
    ):
        assert all(not a["positions"] for a in book["accounts"])
        assert book["fills"][-1]["action"] == "stop"
        assert book["fills"][-1]["hour"] == 2
    with pytest.raises(ValueError, match="Incomplete hourly tape"):
        advance(4, opened, gap=gap)
    with pytest.raises(ValueError, match="Incomplete hourly tape"):
        advance(4, opened, gap=(route, 2), stop=True)
    assert opened == prior


@pytest.mark.parametrize("source", [TRADE, MARK, "rate"])
def test_rejected_overlap_leaves_no_partial_quotes_or_turnover(source):
    tape = LocalTape(conflict=(source, 8))
    try:
        end = DAY + 9 * HOUR
        settled = tape.read("BTC", DAY + 8 * HOUR, end)
        assert settled.funding == pytest.approx(0.01)
        before = tape.snapshot()
        with pytest.raises(ValueError, match="Conflicting settled quote"):
            tape.read("BTC", DAY + 6 * HOUR, end)
        assert tape.snapshot() == before
        assert tape.read("BTC", DAY + 8 * HOUR, end) == settled
    finally:
        tape.close()


def test_rejected_settlement_must_not_become_retry_evidence():
    tape = LocalTape(conflict=("rate", 0), hourly=True)
    try:
        tape.read("BTC", DAY, DAY + HOUR)
        before = tape.snapshot()
        assert not tape.windows
        with pytest.raises(ValueError, match="Conflicting settled quote"):
            tape.read("BTC", DAY - HOUR, DAY + HOUR)
        assert tape.checked_windows(DAY) == []
        assert tape.snapshot() == before
    finally:
        tape.close()


@pytest.mark.parametrize("branch,other", [("depth", "combo"), ("combo", "depth")])
@pytest.mark.parametrize("source,hour", [(TRADE, 3), ("rate", 8)])
def test_only_lagging_branch_defers_then_replays_once(branch, other, source, hour):
    old = advance(2, advance(0))
    current = advance(hour, old)
    expected = advance(hour + 1, current)
    key = branch + "_study"
    previous = {**current, key: old[key], branch + "_error": True}
    failed = advance(hour + 1, previous, conflict=(source, hour))
    assert failed[branch + "_error"] and failed[key] == old[key]
    assert not failed[other + "_error"]
    for name in ("cursor", "accounts", "us_study", other + "_study"):
        assert failed[name] == expected[name]
    assert advance(hour + 1, failed) == expected


def test_missing_monthly_only_mark_defers_78_without_invalidating_77():
    start = advance(0, signals=(MONTHLY,))
    opened = advance(2, start, signals=(MONTHLY,))
    assert not opened["fills"] and not opened["depth_study"]["fills"]
    assert {e["plan"] for e in opened["combo_study"]["fills"]} == {
        "OMU",
        "HMU",
        "OMO",
        "HMO",
    }
    bad = advance(4, opened, gap=(MARK, 3))
    good = advance(4, opened)
    assert bad["combo_error"] and bad["combo_study"] == opened["combo_study"]
    assert not bad["depth_error"] and bad["depth_study"] == good["depth_study"]
    assert advance(4, bad) == good


def test_bad_entry_quote_leaves_no_turnover_conflict_for_later_branch():
    class BadEntry(LocalTape):
        broken = True

        def get(self, route, **p):
            rows = super().get(route, **p)
            if self.broken and route == TRADE:
                rows[-1][2] = 98.0  # below both the opening price and low
            return rows

    tape = BadEntry()
    try:
        before = tape.snapshot()
        with pytest.raises(ValueError, match="Invalid hourly quote"):
            tape.entry_quote("XAU", DAY, DAY + HOUR)
        assert tape.snapshot() == before
        tape.broken = False
        tape.entry_quote("XAU", DAY, DAY + HOUR)
        assert tape.capacity("XAU", DAY) == (10000.0, 10000.0, 100.0)
    finally:
        tape.close()


def test_consistent_overlap_can_still_save_a_new_confirmed_interval():
    tape = LocalTape(hourly=True)
    try:
        tape.read("BTC", DAY, DAY + HOUR)
        assert not tape.windows
        tape.read("BTC", DAY - HOUR, DAY + HOUR)
        receipts = tape.checked_windows(DAY)
        assert len(receipts) == 1
        assert receipts[0]["proof"]["settFundingRate"] == "0.0001"
    finally:
        tape.close()


class MissingPayment(LocalTape):
    windows_requested = 0

    def get(self, route, **p):
        if route == "public/funding-rate":
            self.windows_requested += 1
            return []
        rows = super().get(route, **p)
        if route == "public/funding-rate-history":
            return [row for row in rows if row["fundingTime"] != ms(8)]
        return rows


def test_unverified_funding_does_not_commit_trade_or_mark_cache():
    tape = MissingPayment()
    try:
        before = tape.snapshot()
        with pytest.raises(quotes.FundingGap):
            tape.read("BTC", DAY + 8 * HOUR, DAY + 9 * HOUR)
        assert before == tape.snapshot()
    finally:
        tape.close()


def test_funding_missing_while_held_is_rejected_without_mutating_accounts():
    opened = advance(2, advance(0))
    before = deepcopy(opened)
    with pytest.raises(quotes.FundingGap):
        advance(9, opened, tape=MissingPayment)
    assert opened == before


def test_missing_payment_after_exit_does_not_block_replay():
    opened = advance(2, advance(0))
    closed = advance(3, opened, stop=True, tape=MissingPayment)
    assert closed["fills"][-1]["action"] == "stop"
    assert closed["fills"][-1]["hour"] == 2
    batched = advance(9, opened, stop=True, tape=MissingPayment)
    assert batched == advance(9, closed, tape=MissingPayment)
    assert batched == advance(9, opened, stop=True)
    assert not batched["depth_error"] and not batched["combo_error"]


def test_later_missing_settlement_only_caches_the_verified_prefix():
    tape = MissingPayment()
    try:
        end = DAY + 9 * HOUR
        tape.read("BTC", DAY + 2 * HOUR, end)
        expected = {("BTC", ms(h)) for h in range(2, 8)}
        assert set(tape.cache) == set(tape.observed_turnover) == expected
        assert ("BTC", ms(8)) not in tape.depth_bars
        assert tape.windows_requested == 0
        before = tape.snapshot()
        with pytest.raises(quotes.FundingGap):
            tape.read("BTC", DAY + 8 * HOUR, end)
        assert tape.snapshot() == before
        assert tape.windows_requested == 1
    finally:
        tape.close()
