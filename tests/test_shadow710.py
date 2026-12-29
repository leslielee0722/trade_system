"""Synthetic lot boundaries and book-level BTC addition regressions."""

from math import inf, nan, nextafter

import pytest

from quant_system.backtest.shared_pool import RULES, Position
from quant_system.strategies.pools74.combo import ComboPool
from quant_system.strategies.pools74.depth import DepthPool
from quant_system.strategies.pools74.swaps import (
    B,
    Pool,
    Quote,
    Signal,
    addition_quantity,
)


@pytest.mark.parametrize(
    "qty,step,target",
    [
        (0.6786, 0.0001, 0.6786),
        (0.3, 0.1, 0.3),
        (3e-4, 1e-4, 3e-4),
        (0.39, 0.05, 0.35),
        (nextafter(0.6786, 0), 0.0001, 0.6785),
        (nextafter(0.3, 0), 0.1, 0.2),
        (nextafter(0.1, 0), 0.1, 0.0),
        (nextafter(0.3, inf), 0.1, 0.3),
        (1.0e-9, 1.0e-9, 1.0e-9),
        (0, 0.25, 0),
        (-0.3, 0.1, 0),
        (100.001, 1, 100),
    ],
)
def test_decimal_floor(qty, step, target):
    actual = addition_quantity(qty, step)
    assert actual == target and 0 <= actual <= max(qty, 0)
    assert addition_quantity(actual, step) == actual


@pytest.mark.parametrize(
    "qty,step", [(inf, 1), (nan, 1), (1, nan), (1, inf), (1, 0), (1, -1)]
)
def test_invalid_values(qty, step):
    with pytest.raises(ValueError):
        addition_quantity(qty, step)


def setup_add(book, side, limit=0.6786, minimum=1e-4):
    price = 100 + side * 10
    p = Position(
        B,
        "BTC",
        side,
        1.6786,
        1,
        100,
        5,
        100,
        price,
        stage=1,
        last_add=limit,
        cycle_net=50,
    )
    book.positions[B, "BTC"] = p
    book.hour = 1
    s = Signal(B, "BTC", price, 2, 1e6, 3 * side, 98, side)
    q = Quote(price, price + 1, price - 1, price, 1e5, 0.0001, minimum)
    book._add("2026-12-29", p, s, q)
    return p


@pytest.mark.parametrize(
    "cls,role", [(Pool, "wait"), (DepthPool, "WU"), (ComboPool, "OCU")]
)
@pytest.mark.parametrize("cost", [1, 2])
@pytest.mark.parametrize("side", [1, -1])
def test_same_quantity_second_add(cls, role, cost, side):
    book = cls(role, cost)
    p = setup_add(book, side)
    assert p.stage == 2 and p.last_add == 0.6786
    assert p.stop == 100 + side * 5 and p.qty == pytest.approx(2.3572)
    assert len(book.events) == 1 and book.events[0]["quantity"] == 0.6786
    assert book.fees == pytest.approx(p.last_add * p.mark * cost * RULES[B].cost)
    assert p.cycle_net == pytest.approx(50 - book.fees)
    assert book.equity == pytest.approx(65000 - book.fees)


@pytest.mark.parametrize(
    "role,limit,minimum",
    [
        ("once", 0.6786, 0.0001),
        ("wait", 0.00009, 0.0001),
        ("wait", 0.6786, 0.6787),
    ],
)
def test_no_stop_or_stage_change_on_rejection(role, limit, minimum):
    book = Pool(role)
    p = setup_add(book, -1, limit, minimum)
    assert p.stage == 1 and p.stop == 100 and p.last_add == limit
    assert p.qty == 1.6786 and p.cycle_net == 50 and book.fees == 0
    assert not book.events
