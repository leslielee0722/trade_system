"""Offline 7.9 historical aggregates, including tampered synthetic copies."""

from __future__ import annotations

import csv
import runpy
import shutil
from pathlib import Path

import pytest

MOD = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts" / "render_rolling79.py")
)
BASE = MOD["BASE"]
KEY = "okx/2023-12-25/1/BCU/OC/mix/fixed"


@pytest.fixture(scope="module")
def archive():
    return MOD["parse"]()


def test_published_document_is_reproducible():
    s = MOD["render"]()
    assert s == (BASE / MOD["PAGE"]).read_text(encoding="utf8")
    assert "connect-src 'none'" in s
    assert "__ARCHIVE79__" not in s


def test_complete_periods_and_reserve(archive):
    data = archive["data"]
    books = [x for g in data.values() for x in g.values()]
    assert len(data) == 768
    assert len(books) == 2688
    assert sum(len(x["months"]) for x in books) == 152544
    assert sum(len(x["years"]) for x in books) == 13440
    assert len(archive["hourly"]) == 32
    assert len(archive["concentration"]) == 16
    assert sum(len(g) == 5 for g in data.values()) == 192
    assert set(data[KEY.replace("/OC/", "/HM/")]) == {"Z", "L", "W"}


def test_direct_lot_and_account_differences_do_not_double_count(archive):
    g = archive["data"][KEY]
    a, b = g["L"], g["W"]
    assert b["firsts"] == 11 and b["seconds"] == 6
    assert b["second_add"] == pytest.approx(5097.3647, abs=1e-4)
    diff = b["off_ending"] - a["off_ending"]
    assert diff == pytest.approx(3078.2992, abs=1e-4)
    assert diff - b["second_add"] == pytest.approx(-2019.0655, abs=1e-4)
    assert b["ending"] - g["Z"]["ending"] == pytest.approx(136601.21, abs=0.005)
    assert g["V2"]["ending"] < g["V1"]["ending"]
    assert g["V2"]["off_closed"] > g["V1"]["off_closed"]
    assert sum(1 for t in g if "initial" in g[t]) == 3


def test_withholding_one_addition_changes_other_signals(archive):
    q = archive["concentration"]["okx/2023-12-25/1"]
    assert q["base"] > 0 > q["august"]["remaining"]
    assert q["full"] > q["august"]["partial"] > 0
    assert q["OC"]["cycle"][0] > 0 > q["OC"]["year"][0]
    assert q["august"]["partial"] - q["one"] == pytest.approx(q["august"]["remaining"])


@pytest.mark.parametrize(
    ("filename", "field", "bad"),
    [
        ("总权益", "off_open", "nan"),
        ("总权益", "initial", "99999"),
        ("总权益", "funding", "777777"),
        ("总权益", "off_ending", "0"),
        ("总权益", "cn_ending", "-1"),
        ("月末估值", "cents", "1"),
        ("年度拆分", "principal", "1"),
        ("滚仓差额", "cny", "0.12345"),
        ("持仓波动", "day_dd", "444.5"),
        ("账户撤销", "baseline", "0.023"),
        ("信号撤销", "min_profit", "-999"),
        ("逐轮变化", "partial", "1.25"),
    ],
)
def test_reject_inconsistent_ledger(tmp_path, filename, field, bad):
    names = (
        "总权益",
        "滚仓差额",
        "月末估值",
        "年度拆分",
        "持仓波动",
        "账户撤销",
        "信号撤销",
        "逐轮变化",
    )
    for name in names:
        f = BASE / (name + ".csv")
        if name != filename:
            shutil.copyfile(f, tmp_path / f.name)
            continue
        with (
            f.open(newline="", encoding="utf8") as src,
            (tmp_path / f.name).open("w", newline="", encoding="utf8") as dst,
        ):
            r = csv.reader(src)
            header = next(r)
            first = next(r)
            first[header.index(field)] = bad
            w = csv.writer(dst, lineterminator="\n")
            w.writerows([header, first])
            w.writerows(r)
    with pytest.raises(ValueError):
        MOD["parse"](tmp_path)


def test_two_tier_reference_agrees_with_78_published_book(archive):
    records = BASE.parent / "2026-12-29-首仓与商品前向对照" / "组合权益.csv"
    matched = 0
    for row in MOD["read"](records):
        if row["btc"] != "W" or row["mode"] != "normal":
            continue
        ref = archive["data"][MOD["key"](row)]["W"]
        for name in [
            "cash",
            "ending",
            "annual_pct",
            "dd_pct",
            "off_closed",
            "off_open",
            "fees",
            "funding",
            "BTC01",
            "US01",
            "CM01",
        ]:
            assert float(row[name]) == pytest.approx(ref[name], rel=1e-9, abs=1e-6)
        assert row["trough"] == ref["trough"]
        matched += 1
    assert matched == 512
