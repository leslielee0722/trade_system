"""Recalculate all public figures without live data or trading credentials."""

import importlib
from pathlib import Path

import pytest


@pytest.fixture
def report(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return importlib.import_module("scripts.render_permits723")


def test_published_page_is_current_and_self_contained(report):
    html = report.render()
    assert html == (report.BASE / report.PAGE).read_text(encoding="utf-8")
    assert "default-src 'none'" in html
    for text in (
        "fetch(",
        "XMLHttpRequest",
        "<iframe",
        "<script src=",
        "http://",
        "https://",
        "__ARCHIVE723__",
    ):
        assert text not in html
    assert all(
        x in html
        for x in ("分钟成交", "月末权益", "训练选择 JW", "等风险口径", "方向许可")
    )


def test_real_paths_use_fixed_boundaries(report):
    payload = report.load_data()
    assert len(payload["groups"]) == 16
    assert len(payload["proxy"]) == 8
    assert sum(g["months"]["positive"] for g in payload["groups"].values()) == 176 * 4
    assert sum(g["months"]["worse"] for g in payload["groups"].values()) == 133 * 4
    g = payload["groups"]["okx/2023-12-25/1"]
    assert len(g["plans"]) == len(g["fills"]) == 24
    assert g["dates"][-1] == "2026-12-25"
    assert len(g["dates"]) == 37
    assert round(g["plans"]["JF2"]["net_pct"], 2) == 75.95
    assert (
        round(g["fills"]["JFK"]["profit"] - g["fills"]["IWK"]["profit"], 2) == 4732.14
    )
    assert payload["train"]["JF"]["ok"]
    assert payload["train"]["JF"]["score"] < payload["train"]["JW"]["score"]
    assert (
        sum(
            t["fills"]["JFK"]["profit"] > t["fills"]["JWK"]["profit"]
            for t in payload["groups"].values()
        )
        == 11
    )


@pytest.mark.parametrize(
    "name,col,invalid",
    [
        ("训练账户", "end", "2017-01-01"),
        ("训练排序", "normal", "0"),
        ("前向复演", "position_err", "0.01"),
        ("双分钟策略差额", "profit", "-500"),
        ("分钟账户", "realized", "NaN"),
        ("持仓风险", "max_entry_risk", "8.01"),
        ("月末估值", "off_gain", "-125000"),
    ],
)
def test_tampering_is_detected(report, monkeypatch, name, col, invalid):
    read = report.read

    def changed(base, table):
        for r in read(base, table):
            if name == table:
                r[col] = invalid
            yield r

    monkeypatch.setattr(report, "read", changed)
    with pytest.raises(ValueError):
        report.load_data()
