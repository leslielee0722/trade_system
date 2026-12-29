"""Validate the isolated dashboard, pairings, time direction and released data."""

import importlib
from pathlib import Path

import pytest


@pytest.fixture
def report(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return importlib.import_module("scripts.render_minute731")


def test_dash_is_current_offline_and_read_only(report):
    html = report.render()
    assert html == (report.BASE / report.PAGE).read_text(encoding="utf-8")
    assert "default-src 'none'" in html and 'value="JW" selected' in html
    for t in [
        "__ARCHIVE731__",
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
        "五年代理训练选中 JW",
        "分钟执行与盈利滚仓",
        "累计收益",
        "参考价",
        "未完周期",
        "不代表新交易胜率",
    ]:
        assert t in html


def test_each_historical_account_and_resampled_pair(report):
    data = report.load_data()["groups"]
    assert len(data) == 16
    for k, g in data.items():
        assert g["days"][-1] == "2026-12-25"
        assert len(g["rows"]) == 20 and len(g["bands"]) == 57
        for p, q in g["rows"].items():
            assert len(q["series"]) == len(g["days"])
            assert q["series"][-1] == pytest.approx(q["ending"], abs=0.001, rel=0.0)
            assert ("cut" in q) == ("2026-" not in k)
            assert q["registered"] >= q["received"] - 1e-8
            assert (q["registered"] > 0) == ("D2" not in p)
    z = data["okx/2023-12-25/1"]
    assert z["rows"]["JWS2"]["ending"] == pytest.approx(995781.65, abs=0.01)
    assert z["rows"]["JFS2"]["ending"] == pytest.approx(1145719.54, abs=0.01)
    assert z["bands"]["JWS2-JWS1-90"][1] < 0
    assert z["bands"]["JFS2-JFS1-90"][1] > 0
    assert z["rows"]["JFS2"]["mark_delta"] == pytest.approx(-0.12509, abs=0.001)


@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("执行账户", "closed"),
        ("总权益", "ending"),
        ("区间压力", "relative_annual_pct"),
        ("估值差异", "fees_difference"),
        ("月末估值", "ending"),
    ],
)
def test_mismatches_stop_export(report, monkeypatch, name, field):
    original = report.read

    def invalid(base, n):
        changed = False
        for r in original(base, n):
            if n == name and not changed and r["plan"] == "JFS2":
                r[field] = str(float(r[field]) + 1.0)
                changed = True
            yield r

    monkeypatch.setattr(report, "read", invalid)
    with pytest.raises(ValueError):
        report.load_data()
