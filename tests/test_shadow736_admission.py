"""Deterministic unit cases for the submission-only admission gate."""

from types import SimpleNamespace as NS

import pytest

from quant_system.strategies.pools74.admission import admit

B = ("BTC01", "BTC")
A = ("US01", "A")
C = ("CM01", "C")
RULE = {k[0]: NS(width=1.0, cost=0.001) for k in (A, C)}
SIGNAL = NS(atr=1.0)


def trial(coin=89.0, heat=0.0, *, cost=1, orders=None, quotes=None):
    if quotes is None:
        quotes = {k: NS(opening=2.0) for k in (B, A, C)}
    if orders is None:
        orders = [(A, 1.0, 2.0, SIGNAL), (C, 1.0, 2.0, SIGNAL)]
    return admit(orders, quotes, {B: NS(gross=coin, risk=heat)}, 100.0, cost, RULE)


def test_passive_excess_and_cumulative_fee_excess():
    ok, log = trial(90.1)
    assert not ok and [r["reasons"] for r in log] == ["btc_prior"] * 2
    ok, log = trial(89.997)
    assert ok == {A} and log[1]["reasons"] == "btc_fee"
    assert log[1]["prior_fees"] == 0.002 and log[1]["btc_room"] == pytest.approx(
        -0.0006
    )
    ok, log = trial(89.997, cost=2)
    assert not ok and log[1]["prior_fees"] == 0


def test_heat_and_gross_include_actual_holdings_and_allowed_siblings():
    ok, log = trial(89.0, 6.0)
    assert ok == {A} and log[1]["reasons"] == "risk"
    orders = [(A, 3.0, 6.0, SIGNAL), (C, 1.5, 3.0, SIGNAL)]
    ok, log = trial(89.0, orders=orders)
    assert ok == {A} and log[1]["reasons"] == "gross"
    assert log[1]["gross_room"] == pytest.approx(-0.98 * 0.009)
    assert orders[1][1] == 1.5


def test_future_unobservable_and_immutable():
    base = trial(89.997)
    for v in [0.0, 100.0, float("nan")]:
        quotes = {
            k: NS(opening=2.0, low=v, high=v, volume=v, close=v, turnover=v, vwap=v)
            for k in (B, A, C)
        }
        assert trial(89.997, quotes=quotes) == base

    class Price:
        opening = 2.0

        def __getattr__(self, name):
            raise AssertionError(name)

    assert trial(89.997, quotes={k: Price() for k in (B, A, C)}) == base


def test_missing_quotes_do_not_release_held_risk_or_filter_exits():
    orders = [(B, 2.0, 0.0, None), (A, 1.0, 2.0, SIGNAL), (C, 1.0, 2.0, SIGNAL)]
    for v in [None, float("nan"), 0.0, -1.0]:
        prices = {B: NS(opening=2.0), A: NS(opening=v), C: NS(opening=2.0)}
        ok, log = trial(orders=orders, quotes=prices)
        assert ok == {C} and len(log) == 2 and log[0]["reasons"] == "missing_bid"
        del prices[B]
        ok, log = trial(orders=orders, quotes=prices)
        assert not ok and log[1]["reasons"] == "missing_held"
        assert log[1]["gross"] == 89.0
    assert orders[0] == (B, 2.0, 0.0, None)


def test_invalid_duplicate_and_foreign_bids():
    with pytest.raises(ValueError):
        trial(orders=[(A, 1.0, 2.0, SIGNAL)] * 2)
    with pytest.raises(ValueError):
        trial(orders=[(B, 1.0, 2.0, SIGNAL)])
    with pytest.raises(ValueError):
        trial(heat=float("nan"))


def test_legacy_passive_excursion_preserves_tight_room_witness():
    # Original OKX 2017-01-01 JW, 2026-09-14 funded long, first rejected US bid.
    # Synthetic non-BTC proxy carries the full residual gross and book heat.
    q = 1.5719
    mark = 76772.1
    equity = 134073.09806708753
    account = {
        B: NS(gross=q * mark, risk=0.0),
        C: NS(gross=3157.1222, risk=5046.0361336046353),
    }
    prices = {B: NS(opening=mark), C: NS(opening=1.0), A: NS(opening=77.19)}
    orders = [(A, 2.12, 163.6428, SIGNAL)]
    accepted, log = admit(orders, prices, account, equity, 1, RULE)
    first = log[0]
    assert not accepted and first["reasons"] == "btc_prior"
    assert equity * 0.90 - first["btc"] == pytest.approx(-12.275729621236678)
    assert first["btc_room"] == pytest.approx(-12.275729621236678 - 0.9 * 0.1636428)
    assert first["risk_room"] > 0 and first["gross_room"] > 0
