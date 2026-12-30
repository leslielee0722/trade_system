"""Forward simulation with synthetic, deterministic quotes and no trading adapter."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from test_paper_e2e import _worker

from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.core.models import Market
from quant_system.live import pools74 as service
from quant_system.strategies.pools74 import forward, onshore
from quant_system.strategies.pools74.quotes import (
    HOUR_MS,
    PublicTape,
    bars,
    funding,
    normalized,
)
from quant_system.strategies.pools74.swaps import B, C, Pool, Quote, Signal, U, signal

D = datetime(2026, 12, 29, tzinfo=UTC)
DAY = "2026-12-29"
S = Signal(B, "BTC", 100, 2, 1e8, 4, 90, 1)


def q(price=100, volume=1, fee=0):
    return Quote(price, price + 1, price - 1, price, volume, 0.01, 0.01, fee)


class FakeFeed:
    def read(self, sym, at, through):
        assert at < through and sym == "BTC"
        return q()

    def close(self):
        pass


def prices(last):
    frame = pd.DataFrame(index=pd.date_range(end=DAY, periods=120))
    frame["close"] = np.linspace(75, 99, 120)
    frame.iloc[-1, 0] = last
    frame["open"] = frame.close
    frame["high"] = frame.close + 1
    frame["low"] = frame.close - 1
    frame["turnover"] = 2e7
    frame["bar_source"] = "okx:swap"
    return frame


def history(*_):
    return {S.key: S}


def step(now, prev=None, feed=FakeFeed):
    return forward.advance(None, None, now, prev, history=history, feed=feed)


def test_prior_breakout_without_future_bar():
    d = prices(102)
    d.iloc[-23, d.columns.get_loc("high")] = 110
    d.loc[pd.Timestamp("2026-12-30")] = d.iloc[-1]
    d.iloc[-1, d.columns.get_loc("close")] = 1024
    frame = normalized(d, "BTC", DAY, 120)
    assert len(frame) == 120
    v = signal(B, "BTC", frame)
    assert v.direct == 0 and v.early == 1 and v.direction("once") == 0 and v.cap == 1e5
    assert signal(B, "BTC", frame.iloc[1:]) is None
    d.iloc[-3, d.columns.get_loc("bar_source")] = "other"
    with pytest.raises(ValueError):
        normalized(d, "BTC", DAY, 120)


@pytest.mark.parametrize("market,side", [(B, 1), (B, -1), (C, 1), (C, -1), (U, 1)])
def test_directional_triggers(market, side):
    d = prices(102 if side == 1 else 45)
    if market == U:
        d.iloc[-2] = [91, 91, 92, 90, 1e8, "okx:swap"]
    assert signal(market, "sample", d).direct == side


@pytest.mark.parametrize("side", [1, -1])
def test_probe_confirmation_and_no_losing_add(side):
    p = Pool("wait")
    s = replace(S, direct=0, early=side, strength=side * 3)
    k = s.key
    p.process(DAY, 1, {k: s}, {k: q()})
    first = p.positions[k]
    assert p.probe and not p.confirmed and first.qty * first.distance < 0.015 * p.start
    good = replace(s, close=100 + side * 7)
    p.process(DAY, 1, {k: good}, {k: q(good.close)})
    assert first.stage == 0
    full = replace(good, direct=side, early=0)
    p.process(DAY, 1, {k: full}, {k: q(100 - side)})
    assert first.stage == 0
    p.process(DAY, 1, {k: full}, {k: q(full.close)})
    assert p.confirmed and first.stage == 1 and first.stop == first.entry
    further = replace(full, close=100 + side * 13)
    p.process(DAY, 1, {k: further}, {k: q(further.close)})
    assert first.stage == 2 and (first.stop - first.entry) * side == 6
    assert p.gross <= 0.98 * p.equity
    assert [e["action"] for e in p.events] == ["open", "add", "add"]


@pytest.mark.parametrize(
    "side,rate,expected",
    [(1, 0.1, 0.2), (-1, 0.1, -0.1), (1, -0.1, -0.1), (-1, -0.1, 0.2)],
)
def test_funding_old_size_before_exit(side, rate, expected):
    s = replace(S, direct=side)
    p = Pool("once", 2)
    p.process(DAY, 1, {s.key: s}, {s.key: q(fee=rate)})
    assert p.carry == 0
    p.positions[s.key].pending = True
    qty = p.positions[s.key].qty
    p.process(DAY, 8, {s.key: s}, {s.key: q(fee=rate)})
    assert p.carry == pytest.approx(qty * expected) and not p.positions


def test_zero_volume_delays_exit_and_blocks_same_day_reentry():
    p = Pool("once")
    p.process(DAY, 1, history(), {S.key: q()})
    p.process(DAY, 2, history(), {S.key: q(88, 0)})
    assert p.positions
    p.process(DAY, 3, history(), {S.key: q(87)})
    assert (
        not p.positions
        and p.events[-1]["action"] == "gap"
        and p.events[-1]["price"] == 87
    )
    p.process(DAY, 1, history(), {S.key: q()})
    assert not p.positions


def test_restart_is_identical_and_skips_pre_activation_orders():
    late = step(D + timedelta(hours=1, minutes=1))
    after = step(D + timedelta(hours=2), late)
    assert not after["fills"] and all(b["positions"] == 0 for b in after["books"])
    early = step(D + timedelta(minutes=13))
    first = step(D + timedelta(hours=2), early)
    assert len(first["fills"]) == 3 and all(x["hour"] == 1 for x in first["fills"])
    prior = json.loads(json.dumps(first))
    end = D + timedelta(days=2, hours=4)
    res = step(end, prior)
    assert len(res["nav"]) == 2 and len(res["fills"]) == 3
    assert step(end, res) is res
    assert json.dumps(res, sort_keys=True) == json.dumps(
        step(end, early), sort_keys=True
    )
    assert json.dumps(first) == json.dumps(prior)
    with pytest.raises(ValueError):
        step(D, res)


def test_replay_failure_preserves_borrowed_input():
    class BadFeed(FakeFeed):
        def read(self, sym, at, through):
            if at.hour == 4:
                raise ValueError("missing")
            return q(101)

    state = step(D)
    before = deepcopy(state)
    with pytest.raises(ValueError, match="missing"):
        step(D + timedelta(hours=6), state, BadFeed)
    assert state == before
    state["accounts"].pop()
    with pytest.raises(ValueError, match="roster"):
        step(D + timedelta(hours=2), state)


def test_feed_missing_unconfirmed_or_duplicate_rejected():
    row = [0, 100, 101, 99, 100, 1, 1, 1, "1"]
    assert bars([row], 0, HOUR_MS)[0][0] == 100
    for invalid in ([], [row, row], [row[:-1] + ["0"]]):
        with pytest.raises(ValueError):
            bars(invalid, 0, HOUR_MS)
    event = {"instId": "test", "fundingTime": "0", "realizedRate": "-0.0001"}
    assert funding([event], "test", 0, HOUR_MS)[0] == -0.0001
    for invalid in ([], [event, event], [dict(event, instId="other")]):
        with pytest.raises(ValueError):
            funding(invalid, "test", 0, HOUR_MS)
    api = PublicTape()
    assert not api.session.trust_env
    with pytest.raises(ValueError, match="public"):
        api.get("trade/order")
    api.close()


def test_service_isolation_damage_and_recovery(tmp_path, monkeypatch):
    cfg = load_config()
    cfg.system.data_dir = str(tmp_path)
    original = step(D)
    cn = deepcopy(original["books"][0])
    cn.update(
        id="cn",
        currency="CNY",
        equity=200000,
        initial=200000,
        signals=[],
        extra="private",
    )
    stats = {"universe": 123, "history": 110, "denied_missing_borrow": 2}

    def ashare(*_):
        return {"date": DAY, "book": cn, "days": [stats], "cash": "internal"}

    def error(*_):
        raise ValueError("internal")

    monkeypatch.setattr(forward, "advance", lambda *_: original)
    monkeypatch.setattr(onshore, "advance", ashare)
    assert service.snapshot(cfg, D)["status"] == "waiting"
    result = service.refresh(cfg, D)
    assert result == service.snapshot(cfg, D)
    assert result["status"] == "ready" and len(result["books"]) == 4
    assert "internal" not in str(result) and "private" not in str(result)
    assert not (tmp_path / "ledger.db").exists()
    assert service.snapshot(cfg, D + timedelta(minutes=46))["status"] == "stale"
    monkeypatch.setattr(onshore, "advance", error)
    partial = service.refresh(cfg, D)
    assert partial["status"] == "partial" and partial["books"] == result["books"]
    monkeypatch.setattr(forward, "advance", error)
    assert service.refresh(cfg, D)["status"] == "error"
    target = tmp_path / "pools74" / service.STATE
    target.write_bytes(target.read_bytes().replace(b"65000", b"60000"))
    with pytest.raises(ValueError):
        service.refresh(cfg, D)
    assert service.snapshot(cfg, D)["status"] == "error"
    target.unlink()
    with pytest.raises(ValueError):
        service.refresh(cfg, D)


def test_schedule_is_opt_in_and_private_env_not_inherited(tmp_path, monkeypatch):
    worker, path = _worker(tmp_path, Market.BTC)
    monkeypatch.delenv("QUANT_POOLS74_SHADOW", raising=False)
    assert worker.register_scheduled_jobs().get_job("pools74_shadow") is None
    monkeypatch.setenv("QUANT_POOLS74_SHADOW", "1")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "fixture")
    monkeypatch.setenv("QUANT_ENV_FILE", "private")
    job = worker.register_scheduled_jobs().get_job("pools74_shadow")
    assert job.max_instances == 1 and job.coalesce
    calls = []

    def launch(args, **opts):
        calls.append((args, opts))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(service.subprocess, "run", launch)
    job.func(*job.args)
    args, kw = calls[0]
    assert args[1:] == ["-m", "quant_system.live.pools74", str(path)]
    assert "DASHBOARD_PASSWORD" not in kw["env"] and "QUANT_ENV_FILE" not in kw["env"]
    assert not worker.ledger.list_oms_orders()


def test_publications_require_dashboard_auth_and_only_serve_archived_files(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DASHBOARD_USER", "operator")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "synthetic")
    app = create_app(env_path=tmp_path / ".env", enable_scheduler=False)
    path = "/api/strategy/pools74"
    auth = ("operator", "synthetic")
    with TestClient(app) as c:
        for suffix in (
            "",
            "/report",
            "/年度.csv",
            "/report75",
            "/report76",
            "/report77",
            "/report78",
            "/report79",
            "/report710",
            "/report711",
            "/report713",
            "/report715",
            "/report718",
            "/report723",
            "/report727",
            "/report731",
            "/report736",
            "/archive751",
            "/archive752",
        ):
            assert c.get(path + suffix).status_code == 401
        view = c.get(path, auth=auth)
        assert view.json()["mode"] == "shadow" and view.json()["status"] == "waiting"
        assert "no-store" in view.headers["cache-control"]
        chart = c.get(path + "/report", auth=auth)
        assert chart.status_code == 200 and "双池趋势与滚仓" in chart.text
        new = c.get(path + "/report75", auth=auth)
        assert new.status_code == 200 and "7.5" in new.text and "滚仓" in new.text
        assert c.post(path + "/report75", auth=auth).status_code == 405
        cap = c.get(path + "/report76", auth=auth)
        assert cap.status_code == 200 and "双池成交容量 · 7.6" in cap.text
        assert "%%DATA%%" not in cap.text and "BCU" in cap.text
        assert c.post(path + "/report76", auth=auth).status_code == 405
        exit_view = c.get(path + "/report77", auth=auth)
        assert exit_view.status_code == 200 and "双池退出对照 · 7.7" in exit_view.text
        assert "__ARCHIVE77__" not in exit_view.text and "日末" in exit_view.text
        assert c.post(path + "/report77", auth=auth).status_code == 405
        combo = c.get(path + "/report78", auth=auth)
        assert combo.status_code == 200 and "双池联合对照 · 7.8" in combo.text
        assert "__ARCHIVE78__" not in combo.text and "日末" in combo.text
        assert c.post(path + "/report78", auth=auth).status_code == 405
        ladder = c.get(path + "/report79", auth=auth)
        assert ladder.status_code == 200 and "双池滚仓归因 · 7.9" in ladder.text
        assert "__ARCHIVE79__" not in ladder.text and "日末" in ladder.text
        assert c.post(path + "/report79", auth=auth).status_code == 405
        budget = c.get(path + "/report710", auth=auth)
        assert budget.status_code == 200 and "首级预算与成交步长 · 7.10" in budget.text
        assert "__ARCHIVE710__" not in budget.text and "日末" in budget.text
        assert c.post(path + "/report710", auth=auth).status_code == 405
        timing = c.get(path + "/report711", auth=auth)
        assert timing.status_code == 200 and "成交时点与资金占用 · 7.11" in timing.text
        assert "__ARCHIVE711__" not in timing.text and "平均贡献" in timing.text
        assert c.post(path + "/report711", auth=auth).status_code == 405
        capital = c.get(path + "/report713", auth=auth)
        assert capital.status_code == 200 and "共池与分账对照 · 7.13" in capital.text
        assert "__ARCHIVE713__" not in capital.text and "收益来源" in capital.text
        assert c.post(path + "/report713", auth=auth).status_code == 405
        entry = c.get(path + "/report715", auth=auth)
        assert entry.status_code == 200 and "滚仓与首仓敏感性 · 7.15" in entry.text
        assert "__ARCHIVE715__" not in entry.text and "漏掉一笔" in entry.text
        assert c.post(path + "/report715", auth=auth).status_code == 405
        risk = c.get(path + "/report718", auth=auth)
        assert risk.status_code == 200 and "风险预算与滚仓归因 · 7.18" in risk.text
        assert "__ARCHIVE718__" not in risk.text and "等风险" in risk.text
        assert c.post(path + "/report718", auth=auth).status_code == 405
        permits = c.get(path + "/report723", auth=auth)
        assert permits.status_code == 200 and "趋势启动和确认 · 7.23" in permits.text
        assert "__ARCHIVE723__" not in permits.text and "方向许可" in permits.text
        assert c.post(path + "/report723", auth=auth).status_code == 405
        layered = c.get(path + "/report727", auth=auth)
        assert (
            layered.status_code == 200 and "盈利追加与成交压力 · 7.27" in layered.text
        )
        assert "__ARCHIVE727__" not in layered.text and "盈利追加" in layered.text
        assert c.post(path + "/report727", auth=auth).status_code == 405
        minute = c.get(path + "/report731", auth=auth)
        assert minute.status_code == 200 and "分钟执行与盈利滚仓 · 7.31" in minute.text
        assert "__ARCHIVE731__" not in minute.text and "增益区间" in minute.text
        assert c.post(path + "/report731", auth=auth).status_code == 405
        pool = c.get(path + "/report736", auth=auth)
        assert pool.status_code == 200 and "三市共池与新仓准入 · 7.36" in pool.text
        assert "__ARCHIVE736__" not in pool.text and "持有途中" in pool.text
        assert c.post(path + "/report736", auth=auth).status_code == 405
        archive = c.get(path + "/archive751", auth=auth)
        assert archive.status_code == 200 and "多品类并行训练与滚仓验证" in archive.text
        assert c.post(path + "/archive751", auth=auth).status_code == 405
        newest = c.get(path + "/archive752", auth=auth)
        assert newest.status_code == 200 and "单因素收益研究与停机归因" in newest.text
        assert c.post(path + "/archive752", auth=auth).status_code == 405
        links = re.findall('href="([^"]+)"', chart.text)
        assert len(links) == 6
        for link in links:
            assert c.get(path + "/" + link, auth=auth).status_code == 200
        assert c.get(path + "/other.csv", auth=auth).status_code == 404
        assert c.post(path, auth=auth).status_code in (404, 405)


def test_daily_hourly_mismatch_aborts_close():
    class Divergent(FakeFeed):
        def read(self, sym, at, through):
            return q(105) if at.hour == 23 else q()

    prev = step(D)
    with pytest.raises(ValueError, match="disagree"):
        step(D + timedelta(days=1), prev, Divergent)
    assert not prev["fills"] and not prev["nav"]


def test_intra_hour_settlement_and_skipped_shorter_cadence():
    def event(hour):
        return {
            "instId": "test",
            "fundingTime": str(int(hour * HOUR_MS)),
            "realizedRate": "0.01",
        }

    with pytest.raises(ValueError):
        funding([event(1), event(1.25)], "test", HOUR_MS, 2 * HOUR_MS)
    with pytest.raises(ValueError):
        funding([event(0), event(2)], "test", 3 * HOUR_MS, 5 * HOUR_MS)
    assert funding(
        [event(0), event(2), event(4)], "test", 3 * HOUR_MS, 5 * HOUR_MS
    ) == {4 * HOUR_MS: 0.01}


def test_delayed_cache_uses_only_closed_native_daily(monkeypatch):
    api = PublicTape()
    d = prices(100).iloc[:-1]
    data = [[int(D.timestamp() * 1000), 100, 101, 99, 100, 12, 4, 10000, "1"]]

    def quote(route, **kwargs):
        assert route == "market/history-candles" and kwargs["bar"] == "1Dutc"
        assert kwargs["after"] == int((D + timedelta(days=1)).timestamp() * 1000)
        return data

    monkeypatch.setattr(api, "get", quote)
    fresh = api.complete(d, "BTC", DAY)
    assert len(d) == 119 and len(fresh) == 120 and fresh.turnover.iloc[-1] == 10000
    data[0][-1] = "0"
    with pytest.raises(ValueError):
        api.complete(d, "BTC", DAY)
    api.close()
