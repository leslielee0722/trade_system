"""Reproducibility, price-source tracking, and margin-stress regressions."""

from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant_system.api.server import create_app
from quant_system.backtest.archive import compare_cache, publish, replay, run_directory
from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.inputs import load_inputs
from quant_system.backtest.margin import MarginProbe
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.data.providers.crypto import CryptoCCXTProvider
from quant_system.data.store import DataWarehouse

BTC = Market.BTC
SYMBOL = "BTC/USDT"
KEY = (BTC, SYMBOL)


def leg(side=Direction.LONG, margin=10, stop=96, symbol=SYMBOL):
    sign = 1 if side == Direction.LONG else -1
    return SimpleNamespace(
        direction=side,
        margin_used=margin,
        current_stop=stop,
        entry_price=100,
        symbol=symbol,
        quantity=1.0,
        contract_multiplier=1.0,
        funding_or_borrow_cost=0.0,
        unrealized_pnl=lambda price: sign * (price - 100),
    )


def check(positions, bars, opening=False, free=0):
    probe = MarginProbe(load_config())
    market = next(iter(positions))[0]
    probe.check(
        pd.Timestamp("2026-03-06"), positions, bars, {market: free}, opening=opening
    )
    return probe.scenarios


@pytest.mark.parametrize(
    "side,stop,bar",
    [(Direction.LONG, 96, (100, 91, 101)), (Direction.SHORT, 104, (100, 99, 110))],
)
def test_stop_protects_before_extreme_but_missed_stop_can_breach(side, stop, bar):
    cross, isolated, five, ten, fifteen = check(
        {KEY: [leg(side, stop=stop)]}, {KEY: bar}, free=90
    )
    assert cross.failed_stop == 0
    assert isolated.before_stop == 0 and isolated.failed_stop == 1
    assert five.failed_stop == 0 and ten.failed_stop == 1
    assert fifteen.before_stop == 1 and fifteen.failed_stop == 0
    assert ten.worst["buffer_pct"] < 0


def test_gap_checked_before_exit_and_isolated_adds_share_margin():
    cross, isolated, *_ = check(
        {KEY: [leg(), leg()]}, {KEY: (90, 85, 200)}, opening=True, free=50
    )
    assert cross.gap == 0 and isolated.gap == 1
    assert isolated.worst["buffer"] == pytest.approx(-180 * 0.0305)
    assert isolated.samples == 1 and isolated.before_stop == 0
    assert isolated.worst["phase"] == "gap"


def test_cross_aggregates_positions_and_marks_missing_quotes():
    m = Market.US_STOCK
    a, b = (m, "NVDA"), (m, "AMD")
    positions = {a: [leg(symbol="NVDA")], b: [leg(symbol="AMD")]}
    quotes = {a: (100, 90, 105), b: (100, 90, 105)}
    cross, isolated, *_ = check(positions, quotes, free=6)
    assert cross.samples == 1 and cross.failed_stop == 1
    assert isolated.samples == 2 and isolated.failed_stop == 2
    cross, isolated, *_ = check(positions, {a: quotes[a]})
    assert cross.samples == 0 and cross.incomplete == 1
    assert isolated.samples == 1 and isolated.incomplete == 1


def test_funding_and_spot_exclusion():
    pos = leg(margin=5)
    pos.funding_or_borrow_cost = 2
    assert check({KEY: [pos]}, {KEY: (100, 100, 100)}, opening=True)[1].gap == 1
    a = (Market.A_SHARE, "510300.SH")
    assert all(not s.samples for s in check({a: [pos]}, {a: (100, 1, 110)}))


def history():
    idx = pd.date_range("2025-04-01", "2026-03-06", name="timestamp")
    close = pd.Series(range(100, 100 + len(idx)), index=idx, dtype=float)
    return pd.DataFrame(
        dict(
            open=close,
            high=close + 1,
            low=close - 1,
            close=close,
            volume=100.0,
            turnover=100 * close,
        )
    )


def test_mixed_btc_sources_survive_refresh_and_legacy_cache(tmp_path, monkeypatch):
    rows = history()
    provider = CryptoCCXTProvider()
    monkeypatch.setattr(
        provider, "_fetch_via_okx_direct", lambda *args: rows.iloc[-10:]
    )
    monkeypatch.setattr(
        provider, "_fetch_yfinance", lambda *args: rows.iloc[1:].assign(close=9)
    )
    wh = DataWarehouse(tmp_path, {BTC: provider})
    wh.save_ohlcv(BTC, SYMBOL, rows.iloc[:1])
    wh.load_ohlcv(BTC, SYMBOL, rows.index[0], rows.index[-1], refresh=True)
    result = wh.cached_ohlcv(BTC, SYMBOL, Timeframe.D1)
    assert result.bar_source.iloc[0] == "unknown"
    assert result.bar_source.iloc[1] == "yfinance:spot-usd"
    assert (result.bar_source.iloc[-10:] == "okx:swap").all()
    assert result.close.iloc[-1] == rows.close.iloc[-1]


@pytest.fixture
def sample(tmp_path):
    cfg = load_config()
    for m, mc in cfg.markets.items():
        mc.enabled = m == BTC
    cfg.system.reports_dir = str(tmp_path / "reports")
    wh = DataWarehouse(tmp_path / "data_store", {BTC: Mock()})
    wh.save_ohlcv(*KEY, history().assign(bar_source="okx:swap"))
    inputs = load_inputs(cfg, wh, "2026-01-01", "2026-03-06")
    return cfg, wh, inputs


def test_compare_reads_only_window_and_detects_one_modified_high(sample):
    cfg, wh, inputs = sample
    series = inputs.manifest
    assert not compare_cache(wh, series)["changed"]
    bars = wh.cached_ohlcv(*KEY, Timeframe.D1)
    bars.loc[bars.index[0], "close"] = 101  # outside 270-day warmup
    wh.save_ohlcv(*KEY, bars)
    assert not compare_cache(wh, series)["changed"]
    bars.loc[bars.index[-3], "high"] += 0.0001
    wh.save_ohlcv(*KEY, bars)
    assert compare_cache(wh, series)["changed"][0]["reason"] == "prices"
    assert (
        series["data_hash"]
        != load_inputs(cfg, wh, "2026-01-01", "2026-03-06").manifest["data_hash"]
    )
    wh.providers[BTC].fetch_ohlcv.assert_not_called()


def test_source_change_and_missing_cache_are_not_price_changes(sample):
    _, wh, inputs = sample
    wh.save_ohlcv(*KEY, history().assign(bar_source="other"))
    assert compare_cache(wh, inputs.manifest)["changed"][0]["reason"] == "source"
    wh._parquet_path(*KEY, Timeframe.D1).unlink()
    assert compare_cache(wh, inputs.manifest)["changed"][0]["reason"] == "missing"
    wh.providers[BTC].fetch_ohlcv.assert_not_called()


def test_offline_replay_and_tampering(sample, tmp_path, monkeypatch):
    cfg, wh, inputs = sample
    record = {"run_id": "a" * 32, "git_commit": "test"}
    result = FrameworkPortfolioBacktester(cfg).run(
        inputs.daily,
        inputs.execution,
        eval_start="2026-01-01",
        eval_end="2026-03-06",
        benchmark_data=inputs.benchmarks,
        margin_stress=True,
    )
    publish(cfg, inputs, result, record)
    path = run_directory(cfg.system.reports_dir, record["run_id"]) / "replay.zip"
    monkeypatch.setattr(
        DataWarehouse, "load_ohlcv", Mock(side_effect=AssertionError("network access"))
    )
    assert replay(path)["verified"]
    for target in ("trades.csv", "bars/0000.csv"):
        bad = tmp_path / "bad.zip"
        with ZipFile(path) as valid, ZipFile(bad, "w") as altered:
            for name in valid.namelist():
                altered.writestr(
                    name, valid.read(name) + (b"!" if name == target else b"")
                )
        with pytest.raises(ValueError):
            replay(bad)


def test_downloads_are_private_and_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "only-test")
    monkeypatch.setenv("DASHBOARD_USER", "test")
    client = TestClient(create_app(enable_scheduler=False, env_path=tmp_path / ".env"))
    for endpoint in ["trades.csv", "replay.zip", "check-inputs"]:
        assert client.get(f"/api/research/{endpoint}?run_id=test").status_code == 401
    client.auth = ("test", "only-test")
    for endpoint in ["trades.csv", "replay.zip"]:
        assert (
            client.get(
                f"/api/research/{endpoint}", params={"run_id": "../"}
            ).status_code
            == 404
        )
