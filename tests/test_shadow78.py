"""Synthetic daily/hourly sequences only. No network and no trading gateway."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from quant_system.live import pools74
from quant_system.strategies.pools74 import combo, depth, forward, quotes
from quant_system.strategies.pools74.swaps import B, C, Quote, Signal, U, signal

D = datetime(2026, 10, 8, tzinfo=UTC)
T = timedelta(hours=1)
BTC = Signal(B, "BTC", 100.0, 2.0, 1e8, 5.0, 85.0, 0, 1, 99.0)
CM = Signal(C, "XAU", 100.0, 2.0, 1e8, 1.4, 80.0, 0, 0, 0.0, 7)
US = Signal(U, "TEST", 100.0, 2.0, 1e8, 3.0, 78.0, 1)
LOTS = (100000.0, 100000.0, 100.0)


def clone(x):
    return json.loads(json.dumps(x, allow_nan=False))


def trade(p=100, qty=300, fee=0, step=0.1, minimum=0.1):
    return Quote(p, p + 1, p - 1, p, qty, step, minimum, fee)


def at(account, s, *, offset=0, hour=1, quote=None):
    account.process(
        (D + offset * 24 * T).date().isoformat(),
        hour,
        {s.key: s},
        {s.key: quote or trade()},
        {s.key: LOTS},
    )


def bars(n, side=1, last="2026-10-07"):
    idx = pd.date_range(end=last, periods=n)
    z = 300 + np.arange(n, dtype=float) * side
    return pd.DataFrame(
        {
            "open": z,
            "close": z,
            "high": z + 0.25,
            "low": z - 0.25,
            "turnover": 1.0e8,
            "bar_source": "okx:swap",
        },
        index=idx,
    )


@pytest.mark.parametrize("side", [1, -1])
def test_vote_and_probe_only_use_known_observations(side):
    frame = bars(91, side)
    s = signal(C, "GOLD", frame)
    assert s.vote == side * 90
    assert combo.ticket(s).direct == side
    assert signal(C, "GOLD", frame.iloc[1:]).vote == 0
    assert signal(C, "GOLD", bars(91, side, "2026-10-14")).vote == 0
    assert signal(C, "GOLD", bars(91, side, "2026-10-06")).vote == 0
    frame = bars(120, side)
    # A distant high/low weakens the 40-day break, without changing the prior 10 sessions.
    extreme = "high" if side == 1 else "low"
    frame.loc[frame.index[-15], extreme] = 700 if side == 1 else 50
    s = signal(B, "BTC", frame)
    assert s.early == side and not s.direct
    assert s.probe_line == frame[extreme].iloc[-2]
    assert not s.vote
    frame.loc[frame.index[-1], extreme] = 800 if side == 1 else 20
    assert signal(B, "BTC", frame).probe_line == s.probe_line


def test_independent_91_day_feed_and_old_window_unchanged(tmp_path, monkeypatch):
    cfg = SimpleNamespace(
        markets={
            k: SimpleNamespace(universe=SimpleNamespace(all_symbols=[v]))
            for k, v in (
                (quotes.Market.BTC, "BTC/USDT"),
                (quotes.Market.COMMODITY, "GOLD"),
                (quotes.Market.US_STOCK, "TEST"),
            )
        }
    )
    frame = bars(120)
    monkeypatch.setattr(pd, "read_parquet", lambda *_: frame)
    day = frame.index[-1].date()
    old = quotes.daily(tmp_path, cfg, day)
    new = quotes.daily(tmp_path, cfg, day, monthly=True)
    assert old[C, "GOLD"].vote == 0
    assert new[C, "GOLD"].vote == 90
    assert old == {k: replace(v, vote=0) for k, v in new.items()}


@pytest.mark.parametrize("role", combo.ROLES)
def test_accounts_only_use_enabled_variants(role):
    b = combo.ComboPool(role)
    inputs = {s.key: s for s in (BTC, CM, US)}
    b.process(
        "2026-10-08", 1, inputs, {k: trade() for k in inputs}, {k: LOTS for k in inputs}
    )
    assert (CM.key in b.positions) == (role[1] == "M")
    assert (US.key in b.positions) == (role[2] == "U")
    assert BTC.key in b.positions and b.probe and b.levels == 2
    assert b.cm_opens == int(role[1] == "M") and b.probe_cuts == 0
    assert b.probe_line == (99 if role[0] == "H" else 0)
    assert b.gross <= 65000 * 0.98 + 1e-6
    assert combo.ComboPool.restore(clone(b.dump())).dump() == b.dump()


@pytest.mark.parametrize("side", [1, -1])
def test_probe_trim_only_on_next_open_and_at_most_once(side):
    s = replace(
        BTC,
        early=side,
        probe_line=100 - side,
        strength=side * 5.0,
        exit_line=100 - side * 15,
    )
    a = combo.ComboPool("HCU")
    at(a, s)
    before = a.positions[s.key].qty
    failed = replace(s, close=100 - side * 2, early=0, probe_line=0.0)
    a.close({s.key: failed})
    assert a.cut_pending and a.trim == before / 2 and a.positions[s.key].qty == before
    a = combo.ComboPool.restore(clone(a.dump()))
    at(a, failed, offset=1, hour=0, quote=trade(100 - side * 2))
    assert a.positions[s.key].qty == before
    at(a, failed, offset=1, quote=trade(100 - side * 2, fee=0.01))
    assert a.carry == pytest.approx(before * 0.01 * side)
    assert a.events[-1]["probe_cut"] is True and a.probe_cuts == 1 and not a.cut_pending
    after = a.positions[s.key].qty
    assert before / 2 - 1e-8 <= after < before / 2 + 0.10001
    a.close({s.key: failed})
    assert not a.cut_pending and not a.trim
    at(a, failed, offset=2, quote=trade(100 - side * 2))
    assert a.probe_cuts == 1 and a.positions[s.key].qty == after
    assert combo.ComboPool.restore(clone(a.dump())).reduced


@pytest.mark.parametrize(
    "s",
    [
        replace(BTC, close=100),
        replace(BTC, close=99.5),
        replace(BTC, close=98, direct=1),
        replace(BTC, close=84),
    ],
)
def test_no_extra_cut_on_profitable_unfailed_confirmed_or_pending(s):
    a = combo.ComboPool("HMO")
    at(a, BTC)
    a.close({s.key: s})
    assert not a.cut_pending and a.probe_cuts == 0


def test_overnight_gap_closes_before_trial_reduction():
    a = combo.ComboPool("HCO")
    at(a, BTC)
    bad = replace(BTC, close=98, early=0)
    a.close({BTC.key: bad})
    assert a.cut_pending
    at(a, bad, offset=1, quote=trade(60))
    assert not a.positions and a.events[-1]["action"] == "gap"
    assert not a.probe_cuts and not a.cut_pending and not a.trim and a.probe_line == 0


def test_unfilled_timed_cut_does_not_silently_move_to_later_hour():
    a = combo.ComboPool("HCO")
    at(a, BTC)
    bad = replace(BTC, close=98, early=0)
    a.close({BTC.key: bad})
    at(a, bad, offset=1, quote=trade(98, qty=0))
    at(a, bad, offset=1, hour=2, quote=trade(98))
    assert not a.cut_pending and not a.trim and not a.probe_cuts
    a.close({BTC.key: bad})
    assert a.cut_pending


@pytest.mark.parametrize("value", [-1, True, 8.5, 91])
def test_monthly_vote_sanity(value):
    with pytest.raises(ValueError):
        combo.ticket(replace(CM, vote=value))


class Tape:
    def read(self, symbol, at, through):
        return trade()

    def capacity(self, symbol, at):
        return LOTS

    def close(self):
        pass


def advance(i, state=None, *, asset=CM):
    return forward.advance(
        None,
        None,
        D + T * i,
        state,
        feed=Tape,
        history=lambda *_: {s.key: s for s in (asset, BTC, US)},
    )


def present(swaps):
    now = datetime.fromisoformat(swaps["cursor"])
    return pools74._public(
        {"pools": {"swaps": swaps, "cn": None}, "failed": [], "as_of": now.isoformat()},
        "demo",
        now,
    )


def test_new_study_migrates_flat_without_affecting_three_earlier_studies():
    old = {k: v for k, v in advance(3, advance(0)).items() if not k.startswith("combo")}
    before = clone(old)
    new = advance(3, old)
    assert old == before
    for k, v in before.items():
        assert new[k] == v
    a = new["combo_study"]
    assert not a["fills"] and a["start"] == a["cursor"]
    assert [x["role"] for x in a["accounts"]] == list(combo.ROLES)
    x = advance(27, clone(new))
    y = advance(27, advance(24, new))
    assert clone(x) == clone(y)
    assert advance(27, x) is x
    s = present(x)
    assert s["status"] == "ready" and s["combo_study"]["version"] == "7.8"
    assert len(s["depth_study"]["books"]) == len(depth.ROLES)
    for b in s["combo_study"]["books"]:
        assert b["cm_opens"] == int(b["id"][1] == "M") and not b["probe_cuts"]
        assert "positions" not in b and "signals" not in b
    assert not any(e["market"] == C for e in x["depth_study"]["fills"])


def test_combo_failure_preserves_prior_and_cannot_delay_other_books():
    start = advance(0, asset=replace(CM, vote=102))
    v = advance(3, start)
    assert v["combo_error"] and v["combo_study"] is start["combo_study"]
    assert not v["depth_error"] and v["depth_study"]["cursor"] == v["cursor"]
    assert present(v)["combo_error"] and "combo_study" not in present(v)
    assert present(v)["depth_study"]["version"] == "7.7"


@pytest.mark.parametrize(
    "damage",
    [
        "flag",
        "count",
        "cut",
        "level",
        "version",
        "balance",
        "cursor",
        "missing",
        "extra",
    ],
)
def test_invalid_state_does_not_invent_profit(damage):
    x = deepcopy(advance(3, advance(0)))
    a = x["combo_study"]["accounts"][1]
    if damage == "flag":
        a["cut_pending"] = 1
    if damage == "count":
        a["cm_opens"] += 1
    if damage == "cut":
        a["probe_cuts"] += 1
    if damage == "level":
        a["probe_line"] += 1
    if damage == "version":
        x["combo_study"]["version"] = "7.7"
    if damage == "balance":
        a["pnl"][B] += 1200
    if damage == "cursor":
        x["combo_study"]["cursor"] = D.isoformat()
    if damage == "missing":
        x["combo_study"]["accounts"].pop()
    if damage == "extra":
        x["combo_study"]["accounts"].append(deepcopy(a))
    v = present(x)
    assert v.get("combo_error") and "combo_study" not in v
    assert v["depth_study"] and v["us_study"] and v["books"]


def test_combo_archive_offline_and_reconciled():
    from pathlib import Path
    from runpy import run_path

    script = run_path(str(Path(__file__).parents[1] / "scripts/render_comparison78.py"))
    page = (script["BASE"] / script["PAGE"]).read_text(encoding="utf8")
    assert page == script["render"]()
    assert "connect-src 'none'" in page and "fetch(" not in page
    assert "2012—2016" in page and "反复研究" in page
    payload = json.loads(
        page.split('type="application/json" id="archive">', 1)[1].split("</script>", 1)[
            0
        ]
    )
    groups = payload["data"]
    assert len(groups) == 512
    assert sum(len(x["months"]) for g in groups.values() for x in g.values()) == 87168
    assert sum(len(x["years"]) for g in groups.values() for x in g.values()) == 7680
    k = "okx/2023-12-25/W/1/normal/BCU"
    g = groups[k + "/mix/fixed"]
    assert g["HM"]["ending"] - g["OC"]["ending"] == pytest.approx(
        31137.230417, abs=1e-5
    )
    assert g["HM"]["trims"] == 13 and g["HM"]["btc_adds"] == g["OC"]["btc_adds"] == 17
    assert set(groups[k.replace("/W/", "/F/") + "/mix/fixed"]) == {"OC", "OM"}
    assert len(payload["stress"]) == 64
    s = payload["stress"][k]
    assert s["hourly"]["HM"]["queue_max"] == 49
    assert s["after_drop"] == pytest.approx(1745.908748, abs=1e-5)
    assert "hourly" not in payload["stress"][k.replace("normal", "tight")]


@pytest.mark.parametrize(
    "name,column",
    [
        ("组合权益", "off_closed"),
        ("年度拆分", "change"),
        ("月末估值", "cents"),
        ("成对分解", "points"),
        ("时间压力", "profit"),
        ("境外盘中", "funding"),
    ],
)
def test_combo_archive_rejects_inconsistent_figures(tmp_path, name, column):
    from pathlib import Path
    from runpy import run_path
    from shutil import copyfile

    script = run_path(str(Path(__file__).parents[1] / "scripts/render_comparison78.py"))
    for f in ("组合权益", "年度拆分", "月末估值", "成对分解", "时间压力", "境外盘中"):
        source = script["BASE"] / (f + ".csv")
        target = tmp_path / source.name
        if f != name:
            copyfile(source, target)
            continue
        lines = source.read_text(encoding="utf8").splitlines()
        j = lines[0].split(",").index(column)
        i = next(
            i
            for i, line in enumerate(lines)
            if i and (name != "时间压力" or "2017-01-01" in line)
        )
        row = lines[i].split(",")
        row[j] = "9999999999999"
        lines[i] = ",".join(row)
        target.write_text("\n".join(lines) + "\n", encoding="utf8")
    with pytest.raises(ValueError):
        script["parse"](tmp_path)
