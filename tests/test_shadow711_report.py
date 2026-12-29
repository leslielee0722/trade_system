"""Synthetic mutations and production archive checks for report 7.11."""

import csv
import runpy
import shutil
from pathlib import Path

import pytest

MOD = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/render_execution711.py")
)
BASE = MOD["BASE"]
KEY = "okx/2023-12-25/1/O/fixed"


@pytest.fixture(scope="module")
def archive():
    return MOD["parse"]()


def test_report_is_portable_and_reproducible():
    page = MOD["render"]()
    assert page == (BASE / MOD["PAGE"]).read_text(encoding="utf8")
    assert "connect-src 'none'" in page and "__ARCHIVE711__" not in page


def test_cross_run_boundaries(archive):
    groups = archive["data"]
    assert len(groups) == 64
    records = [r for t in groups.values() for r in t.values()]
    assert len(records) == 1472
    assert sum(len(b["months"]) for b in records) == 77344
    assert sum(len(b["years"]) for b in records) == 6880
    a = groups[KEY]
    assert a["O"]["ending"] - a["U"]["ending"] == pytest.approx(7961.9844)
    assert a["M"]["ending"] - a["U"]["ending"] == pytest.approx(-1573.8620)
    assert a["O"]["btc_adds"] == a["U"]["btc_adds"] == 17
    for k, q in groups.items():
        src, start, cost, _cn, _fx = k.split("/")
        partial = src == "okx" and start in ("2017-01-01", "2022-03-01")
        assert len(q) == (14 if partial else 26)
        assert ("M" not in q) == partial
        assert ("C5B" not in q) == partial
        data = archive["minute"][f"{src}/{start}/{cost}"]
        assert all(("gap" in t) == partial for t in data.values())
        assert q["O"]["US01"] == q["ZB"]["CM01"] == 0
        assert (
            q["U"]["off_ending"]
            == groups[f"{src}/{start}/{cost}/O/fixed"]["U"]["off_ending"]
        )


def test_order_invariance_and_realized_profit(archive):
    for k, v in archive["margin"].items():
        g = archive["data"][k + "/O/fixed"]
        assert v["us_avg"] + v["cm_avg"] == pytest.approx(
            g["U"]["off_ending"] - g["ZB"]["off_ending"]
        )
        assert v["us_avg_closed"] + v["cm_avg_closed"] == pytest.approx(
            g["U"]["off_closed"] - g["ZB"]["off_closed"]
        )
        assert v["us_avg_ex_last"] == pytest.approx(0)
        assert v["us_avg"] < 0
        assert v["cm_avg"] > 0 if k.startswith("okx") else v["cm_avg"] < 0


@pytest.mark.parametrize(
    ("name", "field", "value"),
    [
        ("总权益", "plan", "M"),
        ("总权益", "days", "0"),
        ("总权益", "off_ending", "nan"),
        ("总权益", "BTC01", "0"),
        ("总权益", "cn_closed", "0"),
        ("总权益", "spot_start", "7.9"),
        ("月末估值", "cents", "64816882"),
        ("年度拆分", "net_pct", "0"),
        ("方案差额", "off_open", "9999"),
        ("平均边际", "us_avg_ex_last", "1.25"),
        ("平均边际", "F_O_net", "0"),
        ("年度边际", "cm_only", "99"),
        ("沪深跳空", "O_profit", "777"),
        ("逐分缺口", "date", "2028-12-01"),
        ("逐分分项", "btc_other", "0"),
        ("逐分分项", "pieces", "99999"),
        ("逐分分项", "fill_fraction", "1.03"),
    ],
)
def test_reject_corrupt_account_in_synthetic_copy(tmp_path, name, field, value):
    for f in BASE.glob("*.csv"):
        shutil.copyfile(f, tmp_path / f.name)
    file = tmp_path / (name + ".csv")
    with file.open(encoding="utf8", newline="") as src:
        rows = list(csv.DictReader(src))
    row = rows[2] if name == "沪深跳空" else rows[0]
    assert field in row and row[field] != value
    row[field] = value
    with file.open("w", encoding="utf8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(row))
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises((ValueError, KeyError)):
        MOD["parse"](tmp_path)
