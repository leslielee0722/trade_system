"""Clock diagnostics outside the deterministic replay. Fixtures are synthetic."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from quant_system.live import pools74 as service
from quant_system.strategies.pools74 import depth, forward, observation, onshore
from quant_system.strategies.pools74.swaps import B

BASE = datetime(2026, 12, 29, tzinfo=UTC)
NOW = BASE + timedelta(hours=2, minutes=3, seconds=9)
ADD = {"plan": "WU", "market": B, "action": "add", "date": "2026-12-29", "hour": 1}
OTHERS = [{**ADD, "action": "open"}, {**ADD, "plan": "WO"}, {**ADD, "market": "other"}]


def snapshot(now, fills):
    cursor = now.replace(minute=0, second=0, microsecond=0).isoformat()
    book = {"start": BASE.isoformat(), "cursor": cursor, "fills": fills}
    swaps = {
        "depth_study": book,
        "cursor": cursor,
        "books": [],
        "signals": [],
        "signal_day": "2026-12-28",
    }
    return {
        "as_of": now.isoformat(),
        "pools": {"swaps": swaps, "cn": None},
        "failed": [],
    }


def test_no_backfill_and_idempotent():
    old = snapshot(BASE + timedelta(hours=1), OTHERS)
    new = snapshot(NOW, [*OTHERS, ADD])
    swaps = new["pools"]["swaps"]
    assert observation.observe(None, swaps, NOW) == []
    assert observation.report(new) is None
    before = deepcopy(swaps)
    new["add_observations"] = observation.observe(old, swaps, NOW)
    assert new["add_observations"] == [{"index": 3, "as_of": NOW.isoformat()}]
    assert (
        observation.observe(new, swaps, NOW + timedelta(minutes=4))
        == new["add_observations"]
    )
    assert swaps == before
    assert observation.report(new) == {
        "role": "WU",
        "count": 1,
        "signal_close": BASE.isoformat(),
        "modeled_open": (BASE + timedelta(hours=1)).isoformat(),
        "bar_close": (BASE + timedelta(hours=2)).isoformat(),
        "refresh_cutoff": NOW.isoformat(),
        "after_close_seconds": 189,
        "max_after_close_seconds": 189,
    }


def test_catchup_and_failure():
    old = snapshot(BASE, [])
    until = NOW + timedelta(days=1)
    new = snapshot(until, [ADD, {**ADD, "date": "2026-12-30"}])
    swaps = new["pools"]["swaps"]
    assert observation.observe(old, {**swaps, "depth_error": True}, until) == []
    new["add_observations"] = observation.observe(old, swaps, until)
    result = observation.report(new)
    assert (
        result["count"],
        result["after_close_seconds"],
        result["max_after_close_seconds"],
    ) == (2, 189, 86589)
    with pytest.raises(ValueError):
        observation.observe(old, swaps, BASE)


@pytest.mark.parametrize(
    "index,as_of",
    [(0, NOW), (-1, NOW), (3, BASE), (3, NOW + timedelta(hours=2)), (True, NOW)],
)
def test_bad_stamp_does_not_hide_other_books(index, as_of, monkeypatch):
    new = snapshot(NOW, [*OTHERS, ADD])
    new["add_observations"] = [{"index": index, "as_of": as_of.isoformat()}]
    monkeypatch.setattr(depth, "summary", lambda _: {"books": ["WU"]})
    view = service._public(new, "test", NOW)
    assert "add_observation" not in view
    assert view["depth_study"] == {"books": ["WU"]}
    assert "时点暂不可核对" in view["message"]


def test_refresh_preserves_actual_cutoff_on_disk(monkeypatch, tmp_path):
    cfg = SimpleNamespace(
        system=SimpleNamespace(data_dir=str(tmp_path)),
        framework=SimpleNamespace(rule_version="test"),
    )

    def advance(_root, _cfg, at, _prior):
        return snapshot(at, [] if at < NOW else [ADD])["pools"]["swaps"]

    monkeypatch.setattr(forward, "advance", advance)
    monkeypatch.setattr(onshore, "advance", lambda *_: None)
    monkeypatch.setattr(depth, "summary", lambda _: {"books": ["WU"]})
    assert "add_observation" not in service.refresh(cfg, BASE)
    result = service.refresh(cfg, NOW)
    assert result == service.snapshot(cfg, NOW)
    assert "3 分 9 秒" in result["message"]
    assert result["add_observation"]["count"] == 1
    second = service.refresh(cfg, NOW + timedelta(minutes=1))
    assert result["add_observation"] == second["add_observation"]
    assert "index" not in second["add_observation"]
