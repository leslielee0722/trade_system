"""Synthetic exchange and archived snapshot data. Never contact a market."""

from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import pandas as pd
import pytest

from quant_system.core.models import Market, Timeframe
from quant_system.data import a_share_universe as universe
from quant_system.data import sse_close as sse
from quant_system.data.store import DataWarehouse

NOW = pd.Timestamp("2026-12-29 07:35:00+00:00")
DAY = pd.Timestamp("2026-12-29")
SYMBOL = "603256.SH"
INDEX = "000300.SH"


def response(symbol, n=200):
    days = sse._window(DAY, n)
    rows = [
        [int(day.strftime("%Y%m%d")), 10, 10.2, 9.8, 10, 2500, 25000] for day in days
    ]
    return {"code": symbol[:6], "kline": rows}


def quotes(monkeypatch, symbol, raw):
    requested = []

    def get(url, **params):
        requested.append(url)
        assert url.endswith("/" + symbol[:6])
        assert params["allow_redirects"] is False
        assert params["params"]["end"] == -1
        return SimpleNamespace(
            status_code=200, json=lambda: raw, raise_for_status=lambda: None
        )

    monkeypatch.setattr(sse.requests, "get", get)
    return requested


@pytest.mark.parametrize(
    "symbol", ["000001.SZ", "000300.SZ", "510300.SH", "123456.BJ", "../000300.SH"]
)
def test_no_wrong_exchange_or_etf(symbol):
    with pytest.raises(ValueError):
        sse.exchange_bars(symbol, DAY, now=NOW)


@pytest.mark.parametrize(
    "problem",
    [
        "wrong",
        "duplicate",
        "unsorted",
        "invalid",
        "late",
        "volume",
        "nan",
        "shape",
        "missing",
    ],
)
def test_exchange_validation(problem):
    payload = response(INDEX, 6)
    t = payload["kline"]
    if problem == "wrong":
        payload["code"] = "000001"
    elif problem == "duplicate":
        t.append(t[-1])
    elif problem == "unsorted":
        t[0], t[1] = t[1], t[0]
    elif problem == "invalid":
        t[-1][4] = 12
    elif problem == "late":
        t.pop()
    elif problem == "volume":
        t[-1][5] = 0
    elif problem == "nan":
        t[-1][2] = float("nan")
    elif problem == "shape":
        t[-1].pop()
    elif problem == "missing":
        payload.pop("kline")
    with pytest.raises(ValueError):
        sse._parse(payload, INDEX, DAY)


def test_fresh_session_must_be_closed_and_uses_only_valid_lookback(monkeypatch):
    code = "000001.SH"
    raw = response(code)
    raw["kline"].append([20261230, 20, 21, 19, 20, 2500, 50000])
    calls = quotes(monkeypatch, code, raw)
    with pytest.raises(ValueError):
        sse.exchange_bars(code, DAY, now=NOW - pd.Timedelta(hours=1))
    assert not calls
    result = sse.benchmark(DAY, pd.DataFrame(), count=200, now=NOW)
    assert (
        result.close.iloc[-1] == 10 and result.index[-1] == DAY and len(result) == 200
    )
    assert result.volume.iloc[-1] == 250000 and len(calls) == 1
    assert sse.benchmark(DAY, result, count=200, now=NOW) is result and len(calls) == 1
    partial = result.iloc[:-1].copy()
    assert len(sse.benchmark(DAY, partial, count=200, now=NOW)) == 200
    partial.iloc[-1, partial.columns.get_loc("close")] = 10.5
    with pytest.raises(ValueError, match="mismatch"):
        sse.benchmark(DAY, partial, count=200, now=NOW)
    raw["kline"].pop(20)
    with pytest.raises(ValueError, match="missing"):
        sse.benchmark(DAY, pd.DataFrame(), count=200, now=NOW)


def stamp(root, monkeypatch, *, previous=10.0, symbol=SYMBOL, **replace):
    folder = root / "a_share" / "universe_snapshots" / "2026-12-29"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "raw_snapshot.parquet"
    raw = {
        "symbol": symbol,
        "trade_date": "2026-12-29",
        "prev_close": previous,
        "open": 10,
        "high": 10.2,
        "low": 9.8,
        "close": 10,
        "amount": 25000,
        "volume": 2500,
    }
    raw.update(replace)
    pd.DataFrame([raw]).to_parquet(path)
    status = {
        "ready": True,
        "eligible_symbols": [SYMBOL],
        "raw_sha256": sha256(path.read_bytes()).hexdigest(),
    }
    monkeypatch.setattr(
        universe,
        "load_authoritative_a_share_universe_for_date",
        lambda root, day: status,
    )
    return status


@pytest.mark.parametrize(
    "failure",
    [
        "ok",
        "price",
        "volume",
        "rebase",
        "digest",
        "unverified",
        "symbol",
        "gap",
        "date",
        "stale_prev",
        "amount",
        "history",
    ],
)
def test_stock_needs_verified_raw_and_continuous_quotes(tmp_path, monkeypatch, failure):
    payload = response(SYMBOL, 10)
    prices = sse._parse(payload, SYMBOL, DAY)
    old = prices.iloc[:-1].copy()
    bad = {
        "price": {"close": 10.01},
        "volume": {"volume": 2501},
        "amount": {"amount": 25003},
        "date": {"trade_date": "2026-12-28"},
        "rebase": {"previous": 10.01},
        "symbol": {"symbol": "600000.SH"},
    }
    status = stamp(tmp_path, monkeypatch, **bad.get(failure, {}))
    if failure == "digest":
        status["raw_sha256"] = "broken"
    if failure == "unverified":
        status["ready"] = False
    if failure == "stale_prev":
        old = old.iloc[:-1]
    if failure == "gap":
        payload["kline"].pop(-3)
    if failure == "history":
        payload["kline"][-2][2] = 11.0
    quotes(monkeypatch, SYMBOL, payload)
    raw = deepcopy(old)
    blank = pd.DataFrame()
    actual = sse.extend_close(tmp_path, SYMBOL, DAY, old, blank, now=NOW)
    if failure != "ok":
        assert actual is blank
    else:
        assert len(actual) == 1 and actual.index[-1] == DAY
        assert actual.volume.iloc[0] == 2500
        assert actual.bar_source.iloc[0] == "stock:sse:snapshot-confirmed"
    pd.testing.assert_frame_equal(raw, old)


def test_index_stale_refuses_different_history_or_calendar(monkeypatch, tmp_path):
    payload = response(INDEX, 6)
    d = sse._parse(payload, INDEX, DAY)
    old = d.iloc[:-1].copy()
    calls = quotes(monkeypatch, INDEX, payload)
    empty = pd.DataFrame()
    assert sse.extend_close(tmp_path, INDEX, DAY, old, d, now=NOW) is d
    assert sse.extend_close(tmp_path, INDEX, DAY, d, empty, now=NOW) is empty
    assert (
        sse.extend_close(
            tmp_path, INDEX, DAY - pd.Timedelta(days=1), old, empty, now=NOW
        )
        is empty
    )
    assert len(calls) == 0
    old["close"] -= 0.002
    good = sse.extend_close(tmp_path, INDEX, DAY, old, empty, now=NOW)
    assert good.iloc[-1].volume == 250000
    old["close"] -= 0.03
    assert sse.extend_close(tmp_path, INDEX, DAY, old, empty, now=NOW) is empty


def test_warehouse_preserves_existing_bars_and_never_fetches_in_research(
    tmp_path, monkeypatch
):
    payload = response(INDEX, 12)
    full = sse._parse(payload, INDEX, DAY)
    old = full.iloc[:-1].copy()
    old["bar_source"] = "index:previous"
    wh = DataWarehouse(tmp_path)
    wh.save_ohlcv(Market.A_SHARE, INDEX, old, Timeframe.D1)
    monkeypatch.setattr(
        wh.providers[Market.A_SHARE], "fetch_ohlcv", lambda **kwargs: pd.DataFrame()
    )
    calls = quotes(monkeypatch, INDEX, payload)
    real = sse.extend_close
    monkeypatch.setattr(sse, "extend_close", lambda *args: real(*args, now=NOW))
    prior = wh.load_ohlcv(Market.A_SHARE, INDEX, old.index[0], DAY, refresh=False)
    assert len(prior) == 11 and not calls
    new = wh.load_ohlcv(Market.A_SHARE, INDEX, old.index[0], DAY, refresh=True)
    assert len(calls) == 1 and len(new) == 12
    assert list(new.bar_source) == ["index:previous"] * 11 + ["index:sse:dayk"]
    again = wh.load_ohlcv(Market.A_SHARE, INDEX, old.index[0], DAY, refresh=True)
    pd.testing.assert_frame_equal(new, again)
    assert len(calls) == 1
