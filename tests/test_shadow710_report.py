"""Offline 7.10 historical aggregates, including tampered synthetic copies."""

from __future__ import annotations

import csv
import runpy
import shutil
from pathlib import Path

import pytest

MOD = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts" / "render_budget710.py")
)
BASE = MOD["BASE"]
KEY = "okx/2023-12-25/1/mix/fixed"


@pytest.fixture(scope="module")
def archive():
    return MOD["parse"]()


def test_published_document_is_reproducible():
    s = MOD["render"]()
    assert s == (BASE / MOD["PAGE"]).read_text(encoding="utf8")
    assert "connect-src 'none'" in s
    assert "__ARCHIVE710__" not in s


def test_all_periods_and_friction(archive):
    assert len(archive["data"]) == 128
    books = [b for g in archive["data"].values() for b in g.values()]
    assert len(books) == 1536
    assert sum(len(x["months"]) for x in books) == 87168
    assert sum(len(x["years"]) for x in books) == 7680
    assert (
        len(archive["frictions"])
        == len(archive["hourly"])
        == len(archive["checks"])
        == 16
    )
    g = archive["data"][KEY]
    assert g["A"]["ending"] - g["W"]["ending"] == pytest.approx(22823.57756)
    assert g["H"]["off_closed"] - g["A"]["off_closed"] == pytest.approx(1531.0558)
    assert g["VA"]["reserve"] == pytest.approx(1142.578125)
    assert g["D"]["months"] == g["W"]["months"]
    assert g["DR"]["ending"] != g["R"]["ending"]
    assert archive["hourly"]["okx/2023-12-25/1"]["A"]["risk8_any_hours"] == 2416
    assert archive["frictions"]["binance/2022-03-01/1"]["T"]["profit"] == pytest.approx(
        -656.267882
    )
    assert archive["checks"]["okx/2017-01-01/1"]["D"]["first_tick"] == "2023-10-25"
    for timing in archive["frictions"].values():
        for pair in ("W2-W1", "A2-A1"):
            assert max(timing[pair]["profit"], timing[pair]["realized"]) < 0


def test_historical_baseline(archive):
    count = 0
    for row in MOD["read"](BASE.parent / "2026-12-29-滚仓与资金效率" / "总权益.csv"):
        if (row["arm"], row["plan"], row["tier"]) != ("BCU", "OC", "W"):
            continue
        current = archive["data"][MOD["key"](row)]["W"]
        for field in MOD["FIELDS"]:
            assert current[field] == pytest.approx(float(row[field]), abs=1e-6)
        count += 1
    assert count == 96


@pytest.mark.parametrize(
    "filename,field,bad",
    [
        ("总权益", "off_open", "nan"),
        ("总权益", "btc_adds", "0.01"),
        ("总权益", "funding", "99999"),
        ("月末估值", "cents", "1"),
        ("年度拆分", "principal", "1"),
        ("方案差额", "off_closed", "0.000123"),
        ("风险对照", "day_dd", "100"),
        ("首级差额", "profit", "999"),
        ("保护复验", "realized", "-888"),
        ("步长影响", "profit", "inf"),
        ("训练差额", "profit", "8888"),
        ("保护训练", "open_net", "999"),
        ("延迟复验", "profit", "777"),
        ("报价影响", "direct", "100000"),
    ],
)
def test_tampered_aggregates(tmp_path, filename, field, bad):
    names = [
        "总权益",
        "月末估值",
        "年度拆分",
        "方案差额",
        "风险对照",
        "首级差额",
        "保护复验",
        "步长影响",
        "训练差额",
        "保护训练",
        "延迟复验",
        "报价影响",
    ]
    for name in names:
        f = BASE / (name + ".csv")
        if name != filename:
            shutil.copyfile(f, tmp_path / f.name)
            continue
        with (
            f.open(newline="", encoding="utf8") as src,
            (tmp_path / f.name).open("w", newline="", encoding="utf8") as dst,
        ):
            r = csv.DictReader(src)
            w = csv.DictWriter(dst, fieldnames=r.fieldnames, lineterminator="\n")
            w.writeheader()
            for row in r:
                row[field] = bad
                w.writerow(row)
    with pytest.raises(ValueError):
        MOD["parse"](tmp_path)
