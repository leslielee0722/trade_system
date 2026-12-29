"""Independently exercise calendar, entry pairing, split ledgers and offline replay."""

import csv
import runpy
from pathlib import Path

import pytest

REPORT = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/render_entry715.py")
)
BASE = REPORT["BASE"]
PREV = REPORT["PREV"]


def test_offline_is_reproducible():
    text = REPORT["render"]()
    assert (BASE / REPORT["PAGE"]).read_text(encoding="utf8") == text
    assert "default-src 'none'" in text and "__ARCHIVE715__" not in text
    assert all(
        x not in text for x in ["fetch(", "XMLHttpRequest", "<script src=", "<iframe"]
    )


def test_scope_and_direction_of_gaps_and_cash_ledgers():
    arc = REPORT["parse"]()
    groups = arc["gap"]
    assert len(groups) == 46
    assert len({v[0] for g in groups.values() for v in g["pairs"]["W-L"]["hits"]}) == 48
    assert sum(g["pairs"]["L-Z"]["up"] for g in groups.values()) == 1030
    assert sum(g["pairs"]["L-Z"]["both"] for g in groups.values()) == 996
    assert sum(g["pairs"]["W-L"]["up"] for g in groups.values()) == 826
    assert sum(g["pairs"]["W-L"]["both"] for g in groups.values()) == 822
    assert "bingx/2022-03-01/B/1" not in groups
    assert "bybit/2025-05-01/BC/1" not in groups
    pair = groups["okx/2025-05-01/BCU/1"]["pairs"]["W-L"]
    assert pair["profit"] == pytest.approx(-1800.64, abs=0.005)
    assert pair["up"] == 1 and pair["n"] == 18
    assert len(arc["p14"]) == 16 and len(arc["p15"]) == 32
    assert arc["p14"]["okx/2023-12-25/ALL/1"]["pairs"]["TF_U-U"][
        "profit"
    ] == pytest.approx(48792, abs=1)
    assert arc["p15"]["okx/2023-12-25/BCU/1"]["pairs"]["VC-OC"][
        "profit"
    ] == pytest.approx(95.84, abs=0.005)


@pytest.mark.parametrize(
    ("table", "column", "invalid"),
    [
        ("原账账户", "ending", "65000"),
        ("原账账户", "profit", "inf"),
        ("原账日末", "date", "2026-01-01"),
        ("原账日末", "L", "0.1"),
        ("逐日漏单影响", "up", "99"),
        ("漏单逐日", "alt_hit", "False"),
        ("漏单逐日", "origin", "1999-07-01"),
        ("漏单逐日", "realized", "nan"),
        ("总权益", "closed_cny", "0"),
        ("月末估值", "cn_gain", "1000000"),
        ("月末估值", "date", "2017-01-30"),
        ("同日差额", "ex_best", "1234"),
    ],
)
def test_corrupted_join_or_return_fails_closed(tmp_path, table, column, invalid):
    is_portfolio = table in ("总权益", "月末估值", "同日差额")
    source = PREV if is_portfolio else BASE
    for f in source.glob("*.csv"):
        if f.stem != table:
            (tmp_path / f.name).symlink_to(f)
    with (source / (table + ".csv")).open(encoding="utf-8", newline="") as f:
        header, row = f.readline(), f.readline()
        rest = f.read()
    names = next(csv.reader([header]))
    cells = next(csv.reader([row]))
    assert cells[names.index(column)] != invalid
    cells[names.index(column)] = invalid
    with (tmp_path / (table + ".csv")).open("w", encoding="utf-8", newline="") as f:
        f.write(header)
        csv.writer(f).writerow(cells)
        f.write(rest)
    with pytest.raises(ValueError):
        if is_portfolio:
            REPORT["portfolios"](tmp_path, False)
        else:
            REPORT["gap_data"](tmp_path)
