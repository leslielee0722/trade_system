"""Historical aggregates are linked to same-day paths, not selectable future series."""

import csv
import runpy
import shutil
from pathlib import Path

import pytest

REPORT = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/render_capital713.py")
)
BASE = REPORT["BASE"]
PREV = REPORT["PREV"]


def test_static_report_fully_reproduces_and_is_offline():
    content = REPORT["render"]()
    assert (BASE / REPORT["PAGE"]).read_text(encoding="utf8") == content
    assert "__ARCHIVE713__" not in content and "connect-src 'none'" in content
    assert "fetch(" not in content and "XMLHttpRequest" not in content


def test_equal_initial_capital_and_window_boundaries():
    report = REPORT["parse"]()
    groups = report["data"]
    assert len(groups) == 18
    assert sum(map(len, groups.values())) == 312
    g = groups["okx/2023-12-18/1"]
    assert "binance/2023-12-18/1" not in groups
    assert set(g) == REPORT["PLANS"] | REPORT["PRIOR"]
    assert all(len(x["daily"]) == 1097 for x in g.values())
    assert g["RAW"]["net_pct"] == pytest.approx(63.67288473)
    assert g["VER"]["net_pct"] == pytest.approx(16.798358)
    assert g["U"]["ending"] - g["S"]["ending"] == pytest.approx(203440.107)
    assert g["O"]["off_closed"] > g["U"]["off_closed"] > g["S"]["off_closed"]
    assert g["P"]["off_closed"] < g["S"]["off_closed"]
    assert g["K"]["off_day_vol_pct"] > g["S"]["off_day_vol_pct"]
    assert g["P"]["active_seed"] == g["B15"]["active_seed"] == 15000
    assert g["B65"]["off_ending"] > g["S"]["off_ending"]
    assert g["VER"].get("closed_cny") is None
    b = report["btc"]["1"]
    assert b["V2"]["net_pct"] > b["W2"]["net_pct"] > b["W0"]["net_pct"]
    assert b["V2"]["realized"] < b["W2"]["realized"]
    assert b["V2"]["unfinished"] > b["W2"]["unfinished"]
    assert b["V0"]["net_pct"] > b["V2"]["net_pct"]
    for k, r in groups.items():
        if "2023-12-18" in k:
            continue
        assert not r.keys() & REPORT["PRIOR"]
        assert r["ashare"]["off_ending"] == pytest.approx(r["U"]["off_ending"])
        assert r["probe"]["cn_ending"] == pytest.approx(r["U"]["cn_ending"])
        assert r["O"]["off_ending"] > r["cash"]["off_ending"] > r["U"]["off_ending"]


@pytest.mark.parametrize(
    ("name", "field", "value"),
    [
        ("总权益", "initial", "668001"),
        ("总权益", "dd_pct", "9.8"),
        ("总权益", "net_pct", "1"),
        ("总权益", "off_ending", "nan"),
        ("三年对照", "date", "2023-12-19"),
        ("三年对照", "RAW", "400000"),
        ("三年对照", "U", "nan"),
        ("月末估值", "profit", "-1"),
        ("年度拆分", "ending", "1"),
        ("分账与共池", "btc_scale", "1099"),
        ("分账与共池", "us_step", "0"),
        ("前向引擎复核", "day_err", "0.05"),
        ("BTC账户", "profit", "1"),
    ],
)
def test_refuse_mixed_or_changed_records(name, field, value, tmp_path):
    for p in BASE.glob("*.csv"):
        shutil.copy(p, tmp_path / p.name)
    item = tmp_path / (name + ".csv")
    with item.open(encoding="utf8", newline="") as f:
        rows = list(csv.DictReader(f))
    rows[0][field] = value
    with item.open("w", encoding="utf8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(ValueError):
        REPORT["parse"](tmp_path, PREV)
