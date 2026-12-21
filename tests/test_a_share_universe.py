"""Unit tests for the dynamic full A-share universe screener, incremental history append, and streaming scan."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant_system.api.server import create_app
from quant_system.core.config import UniverseConfig, load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.a_share_universe import (
    AShareUniverseManager,
    _sina_symbol_to_canonical,
    filter_a_share_universe,
)
from quant_system.data.store import DataWarehouse
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scanner import LiveSignalScanner


def _make_sample_snapshot() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"symbol": "600519.SH", "code": "600519", "name": "贵州茅台", "exchange": "SH", "open": 1500.0, "high": 1520.0, "low": 1495.0, "close": 1515.0, "prev_close": 1500.0, "volume": 3000000.0, "amount": 4.5e9, "mktcap_yi": 19000.0, "float_mktcap_yi": 19000.0, "change_pct": 1.0, "turnover_pct": 0.2, "pe": 22.0, "pb": 8.0, "trade_date": "2026-12-21"},
            {"symbol": "002475.SZ", "code": "002475", "name": "立讯精密", "exchange": "SZ", "open": 40.0, "high": 42.0, "low": 39.8, "close": 41.8, "prev_close": 40.0, "volume": 80000000.0, "amount": 3.2e9, "mktcap_yi": 3000.0, "float_mktcap_yi": 2900.0, "change_pct": 4.5, "turnover_pct": 1.1, "pe": 25.0, "pb": 4.0, "trade_date": "2026-12-21"},
            {"symbol": "000001.SZ", "code": "000001", "name": "*ST退市测试", "exchange": "SZ", "open": 2.0, "high": 2.1, "low": 1.9, "close": 2.0, "prev_close": 2.0, "volume": 50000000.0, "amount": 1.0e8, "mktcap_yi": 60.0, "float_mktcap_yi": 55.0, "change_pct": 0.0, "turnover_pct": 2.0, "pe": -5.0, "pb": 0.8, "trade_date": "2026-12-21"},
            {"symbol": "920000.BJ", "code": "920000", "name": "北交所测试", "exchange": "BJ", "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "prev_close": 10.0, "volume": 10000000.0, "amount": 1.0e8, "mktcap_yi": 50.0, "float_mktcap_yi": 40.0, "change_pct": 2.0, "turnover_pct": 1.5, "pe": 15.0, "pb": 1.5, "trade_date": "2026-12-21"},
            {"symbol": "300999.SZ", "code": "300999", "name": "小微僵尸股", "exchange": "SZ", "open": 8.0, "high": 8.1, "low": 7.9, "close": 8.0, "prev_close": 8.0, "volume": 1000000.0, "amount": 8.0e6, "mktcap_yi": 18.0, "float_mktcap_yi": 15.0, "change_pct": 0.0, "turnover_pct": 0.5, "pe": 30.0, "pb": 2.0, "trade_date": "2026-12-21"},
            {"symbol": "601999.SH", "code": "601999", "name": "低成交股", "exchange": "SH", "open": 12.0, "high": 12.1, "low": 11.9, "close": 12.0, "prev_close": 12.0, "volume": 2000000.0, "amount": 2.4e7, "mktcap_yi": 60.0, "float_mktcap_yi": 50.0, "change_pct": 0.0, "turnover_pct": 0.4, "pe": 14.0, "pb": 1.2, "trade_date": "2026-12-21"},
            {"symbol": "600888.SH", "code": "600888", "name": "停牌股", "exchange": "SH", "open": 0.0, "high": 0.0, "low": 0.0, "close": 15.0, "prev_close": 15.0, "volume": 0.0, "amount": 0.0, "mktcap_yi": 100.0, "float_mktcap_yi": 90.0, "change_pct": 0.0, "turnover_pct": 0.0, "pe": 18.0, "pb": 2.0, "trade_date": "2026-12-21"},
        ]
    )


def _make_daily_bars(n: int = 260, end: str = "2026-12-18", base_close: float = 1500.0, breakout: bool = False) -> pd.DataFrame:
    dates = pd.bdate_range(end=end, periods=n)
    if breakout:
        # Wide early volatility -> steady uptrend above MA60 -> 25-bar ultra-tight squeeze -> clean 20-bar breakout
        early = np.linspace(base_close * 0.65, base_close * 0.85, n - 80) + np.sin(np.linspace(0, 24, n - 80)) * (base_close * 0.07)
        trend = np.linspace(base_close * 0.86, base_close * 0.99, 54)
        squeeze = np.full(25, base_close * 0.995) + np.sin(np.linspace(0, 4, 25)) * (base_close * 0.0008)
        close = np.concatenate([early, trend, squeeze, np.array([base_close * 1.05])])
    else:
        close = np.linspace(base_close * 0.80, base_close, n)
    df = pd.DataFrame(
        {
            "open": close * 0.998,
            "high": close * 1.005,
            "low": close * 0.994,
            "close": close,
            "volume": np.full(n, 2_000_000.0),
            "turnover": close * 2_000_000.0,
        },
        index=pd.DatetimeIndex(dates, name="timestamp"),
    )
    if breakout:
        df.iloc[-1, df.columns.get_loc("open")] = base_close * 0.995
        df.iloc[-1, df.columns.get_loc("low")] = base_close * 0.992
        df.iloc[-1, df.columns.get_loc("high")] = base_close * 1.052
        df.iloc[-1, df.columns.get_loc("close")] = base_close * 1.050
        df.iloc[-1, df.columns.get_loc("volume")] = 4_000_000.0
    return df


def test_filter_a_share_universe_enforces_garbage_stock_exclusions() -> None:
    assert _sina_symbol_to_canonical("sh600519") == "600519.SH"
    assert _sina_symbol_to_canonical("sz002475") == "002475.SZ"
    assert _sina_symbol_to_canonical("bj920000") == "920000.BJ"

    u_cfg = UniverseConfig(
        dynamic_full_market=True,
        exclude_st=True,
        exclude_bse=True,
        min_float_mktcap_yi=30.0,
        min_daily_amount_wan=5000.0,
    )
    eligible, stats = filter_a_share_universe(_make_sample_snapshot(), u_cfg)
    assert list(eligible["symbol"]) == ["600519.SH", "002475.SZ"]
    assert stats["total_raw"] == 7
    assert stats["excluded_bse"] == 1
    assert stats["excluded_st_delist"] == 1
    assert stats["excluded_suspended"] == 1
    assert stats["excluded_low_mktcap"] == 1
    assert stats["excluded_low_liquidity"] == 1
    assert stats["eligible"] == 2


def test_a_share_universe_incremental_append_and_ex_dividend_refresh(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    wh = DataWarehouse(cfg.system.data_dir)
    mgr = AShareUniverseManager(cfg, wh)

    # Pre-seed 600519.SH with matching prev_close=1500.0 (eligible for zero-HTTP incremental append)
    wh.save_ohlcv(Market.A_SHARE, "600519.SH", _make_daily_bars(150, end="2026-12-18", base_close=1500.0), Timeframe.D1)
    # Pre-seed 002475.SZ with mismatched prev_close=35.0 vs snapshot prev_close=40.0 (ex-dividend/split -> forces qfq refresh)
    wh.save_ohlcv(Market.A_SHARE, "002475.SZ", _make_daily_bars(150, end="2026-12-18", base_close=35.0), Timeframe.D1)

    fetched_syms: list[str] = []

    def fake_kline(symbol: str, bars: int = 360) -> pd.DataFrame:
        fetched_syms.append(symbol)
        if symbol == "000300.SH":
            return _make_daily_bars(5, end="2026-12-21", base_close=4000.0)
        return _make_daily_bars(155, end="2026-12-21", base_close=41.8)

    res = mgr.refresh_and_sync(
        snapshot_fetcher=_make_sample_snapshot,
        kline_fetcher=fake_kline,
        max_workers=2,
    )
    assert res["status"] == "COMPLETED"
    assert res["eligible_count"] == 2
    assert res["incremental_appended"] == 1
    assert res["qfq_refreshed"] == 1
    assert "600519.SH" not in fetched_syms  # Appended incrementally without extra HTTP!
    assert "002475.SZ" in fetched_syms      # Re-fetched full qfq due to prev_close discontinuity!

    df_600519 = pd.read_parquet(wh._parquet_path(Market.A_SHARE, "600519.SH", Timeframe.D1))
    assert pd.Timestamp("2026-12-21") in df_600519.index
    assert float(df_600519.loc[pd.Timestamp("2026-12-21"), "close"]) == pytest.approx(1515.0)


def test_streaming_scanner_discovers_dynamic_a_share_stock_and_exposes_api(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.BTC].enabled = False
    cfg.markets[Market.A_SHARE].universe.etfs = ["510300.SH"]
    cfg.markets[Market.A_SHARE].universe.watchlist = ["600519.SH"]
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = True

    wh = DataWarehouse(cfg.system.data_dir)
    # Seed benchmark + core symbols + 1 dynamic stock (002475.SZ) NOT in static YAML watchlist
    wh.save_ohlcv(Market.A_SHARE, "000300.SH", _make_daily_bars(280, end="2026-12-18", base_close=4000.0), Timeframe.D1)
    wh.save_ohlcv(Market.A_SHARE, "510300.SH", _make_daily_bars(280, end="2026-12-18", base_close=4.0), Timeframe.D1)
    wh.save_ohlcv(Market.A_SHARE, "600519.SH", _make_daily_bars(280, end="2026-12-18", base_close=1500.0), Timeframe.D1)
    wh.save_ohlcv(Market.A_SHARE, "002475.SZ", _make_daily_bars(280, end="2026-12-18", base_close=40.0, breakout=True), Timeframe.D1)

    mgr = AShareUniverseManager(cfg, wh)
    eligible, _ = filter_a_share_universe(_make_sample_snapshot(), cfg.markets[Market.A_SHARE].universe)
    eligible.to_parquet(mgr.universe_path, index=False)

    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    scan = scanner.scan_all(refresh=False, lookback_days=360, push_webhooks=False)

    assert scan["a_share_scan_stats"]["dynamic_enabled"] is True
    assert scan["a_share_scan_stats"]["scanned_symbols"] >= 3
    sigs = {s["symbol"]: s for s in scan["entry_signals"]}
    assert "002475.SZ" in sigs
    assert sigs["002475.SZ"]["symbol_name"] == "立讯精密"

    # Also verify /api/a-share/universe search endpoint
    cfg_path = tmp_path / "cfg.yaml"
    import yaml
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    app = create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env")
    client = TestClient(app)
    r = client.get("/api/a-share/universe?q=立讯")
    assert r.status_code == 200
    body = r.json()
    assert body["eligible_count"] == 2
    assert len(body["items"]) == 1
    assert body["items"][0]["symbol"] == "002475.SZ"
