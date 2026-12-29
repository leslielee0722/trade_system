"""Offline checks for all public evidence used in the budget comparison."""

import runpy
from pathlib import Path

import pytest

R = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/render_budgets718.py")
)


def test_render_round_trip_and_content_security():
    html = R["render"]()
    assert html == (R["BASE"] / R["PAGE"]).read_text(encoding="utf-8")
    assert "default-src 'none'" in html and "__ARCHIVE718__" not in html
    assert all(
        x not in html
        for x in (
            "fetch(",
            "XMLHttpRequest",
            "<script src=",
            "<iframe",
            "https://",
            "http://",
        )
    )
    assert "等风险复核" in html and "错月与压力" in html


def test_heldout_aggregate_and_nested_adds():
    x = R["payload"]()
    assert len(x["groups"]) == 16
    t = [p for g in x["months"].values() for p in g]
    assert len(t) == 176
    assert sum(r["profit"] > 1e-6 for r in t) == 174
    assert sum(min(r["profit"], r["realized"]) > 1e-6 for r in t) == 173
    assert sum(r["dd_pct"] > 1e-6 for r in t) == 168
    g = x["groups"]["okx/2023-12-25/1"]
    a, b = g["books"]["J2"], g["books"]["W2"]
    assert a["ending"] - b["ending"] == pytest.approx(55283.22, abs=0.01)
    assert (a["first"], a["second"]) == (b["first"], b["second"]) == (11, 6)
    assert g["matched"]["J2W2"]["std"]["diff"] == pytest.approx(884.40, abs=0.01)
    assert g["matched"]["J2W2"]["dd"]["diff"] == pytest.approx(-3680.45, abs=0.01)
    assert (
        sum(
            b["changed_fills"] > 0
            for g in x["groups"].values()
            for b in g["books"].values()
        )
        == 23
    )
    for group in x["groups"].values():
        for p in ("W", "N", "B", "J"):
            assert group["books"][p + "0"]["adds"] == 0
            assert group["books"][p + "1"]["second"] == 0


@pytest.mark.parametrize(
    ("table", "field", "replacement"),
    [
        ("训练账户", "end", "2025-10-11"),
        ("训练排序", "score", "NaN"),
        ("总权益", "off_ending", "5"),
        ("月末估值", "date", "2010-01-01"),
        ("等风险拆解", "base_weight", "2"),
        ("风险区间", "dd", "99"),
        ("前向复演", "close_delta", "5000"),
        ("原生账户", "profit", "nan"),
        ("共池差额", "realized", "-200000"),
    ],
)
def test_mismatched_tables(monkeypatch, table, field, replacement):
    original = R["read"]

    def altered(base, n):
        for row in original(base, n):
            if n == table:
                row[field] = replacement
            yield row

    monkeypatch.setitem(R["payload"].__globals__, "read", altered)
    with pytest.raises(ValueError):
        R["payload"]()
