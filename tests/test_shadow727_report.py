"""Recalculate all public figures without live data or trading credentials."""

import importlib
from pathlib import Path

import pytest


@pytest.fixture
def report(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return importlib.import_module("scripts.render_protection727")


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
        "__ARCHIVE727__",
    ):
        assert text not in html
    assert "__REPORT_STYLE__" not in html
    for text in ("盈利追加与成交压力", "完整已平", "训练选中 JW", "未完周期", "次分钟"):
        assert text in html


def test_rolling_depth_and_realized_gains(report):
    data = report.load_data()
    assert len(data["groups"]) == 16
    assert len(report.CODE) == 48
    assert sum(i["paths"] for i in data["touch"]) == 344
    assert max(i["worst_bp"] for i in data["touch"]) == pytest.approx(580.7721681)
    for key, group in data["groups"].items():
        assert group["days"][-1] == "2026-12-25"
        for code in report.CODE:
            v = group["rows"][code]
            assert v["series"][-1] == pytest.approx(v["ending"], abs=0.001)
            assert ("cut" in v) == ("2026-" not in key)
    q = data["groups"]["okx/2023-12-25/1"]["rows"]
    assert [round(q["JFS5V" + d]["net_pct"], 2) for d in "012"] == [44.62, 57.62, 71.52]
    assert round(q["JFS5V2"]["closed_cny"]) == 328601
    assert round(q["JFS5V2"]["open_cny"]) == 149120
    assert round(q["JFKV2"]["net_pct"], 2) == 44.43
    assert (
        round(data["groups"]["okx/2023-12-25/2"]["rows"]["JFS5V2"]["net_pct"], 2)
        == 58.07
    )


@pytest.mark.parametrize(
    "name,col,invalid",
    [
        ("总权益", "cn_ending", "2000"),
        ("月末估值", "off_gain", "-1e8"),
        ("保护账户", "first", "-3"),
        ("逐笔复核", "net_error", "1"),
        ("追加汇总", "wins", "400"),
        ("触发小时", "worst_bp", "1000"),
        ("越界压力", "remaining", "0.1"),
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
