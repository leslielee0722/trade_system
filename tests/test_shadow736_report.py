"""Validate the isolated dashboard, pairings, time direction and released data."""

import importlib
from pathlib import Path

import pytest


@pytest.fixture
def report(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return importlib.import_module("scripts.render_allocation736")


def test_dash_is_current_offline_and_read_only(report):
    html = report.render()
    assert html == (report.BASE / report.PAGE).read_text(encoding="utf-8")
    assert "default-src 'none'" in html and 'value="JW" selected' in html
    for t in [
        "__ARCHIVE736__",
        "__REPORT_STYLE__",
        "<iframe",
        "<script src=",
        "fetch(",
        "XMLHttpRequest",
        "http://",
        "https://",
    ]:
        assert t not in html
    for t in [
        "三市共池与新仓准入",
        "被动越线",
        "完整已平",
        "未完周期",
        "加入品类后的累计差额",
        "暂停美股",
    ]:
        assert t in html


def test_simulated_histories_and_outcomes(report):
    data = report.load_data()["groups"]
    assert len(data) == 16
    totals = []
    for k, g in data.items():
        assert g["days"][-1] == "2026-12-25"
        assert len(g["rows"]) == 32
        for p, q in g["rows"].items():
            totals.append(q)
            assert len(q["series"]) == len(g["days"])
            assert q["series"][-1] == pytest.approx(q["ending"], abs=0.001, rel=0.0)
            assert ("cut" in q) == ("2026-" not in k)
            assert q["registered"] >= q["received"] > 0
            assert q["passive"] + q["fee_count"] == q["blocked"]
            assert q["peak_entry_btc"] <= 0.9
            assert q["peak_entry_gross"] <= 0.98
            assert q["peak_entry_risk"] <= 0.08
            if q["recovered"]:
                assert p.endswith("_BU")
            if p.endswith(("_BCU", "_BU")):
                other = g["rows"][p[:-1]]
                assert q["ending"] < other["ending"]
                assert q["closed_cny"] < other["closed_cny"]
                assert q.get("cut") == other.get("cut")
    assert sum(q["recovered"] for q in totals) == 91
    assert sum(q["blocked"] for q in totals) == 1474
    assert sum(q["shadow"] for q in totals) == 265
    z = data["okx/2023-12-25/1"]["rows"]
    assert z["BOJW_BCU"]["ending"] == pytest.approx(995781.65, abs=0.01)
    assert z["BOJF_BCU"]["ending"] == pytest.approx(1145719.54, abs=0.01)
    assert z["BOJF_BC"]["ending"] == pytest.approx(1159170.29, abs=0.01)


@pytest.mark.parametrize(
    ("name", "field", "plan"),
    [
        ("逐户核对", "blocked", "JF"),
        ("发布复核OKX", "ending", "JF"),
        ("持仓尾部", "active_hours", "JF"),
        ("分钟账户", "peak_entry_gross", "JF"),
        ("总权益", "ending", "BOJF_BCU"),
        ("月末估值", "ending", "BOJF_BCU"),
    ],
)
def test_mismatches_stop_export(report, monkeypatch, name, field, plan):
    original = report.read

    def invalid(base, n):
        changed = False
        for r in original(base, n):
            if n == name and not changed and r["plan"] == plan:
                r[field] = str(float(r[field]) + 1.0)
                changed = True
            yield r

    monkeypatch.setattr(report, "read", invalid)
    with pytest.raises(ValueError):
        report.load_data()
