"""Permanent CI regression suite for F24, F25, F26, F27, F28, and P0-3 Release Preflight.

All tests run 100% offline in isolated temp directories with zero live network,
zero real alerts, and zero exchange orders.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
import requests
import yaml

from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.a_share_universe import (
    SINA_COUNT_URL,
    SINA_HQ_BATCH_URL,
    SINA_LIST_URL,
    AShareUniverseManager,
    fetch_sina_full_snapshot,
    load_authoritative_a_share_universe_for_date,
)
from quant_system.data.contract_catalog import (
    build_contract_verification_table,
    evaluate_close_boundaries,
)
from quant_system.data.providers.base import DataProvider
from quant_system.data.providers.us_stock import USStockYFinanceProvider
from quant_system.data.store import DataWarehouse
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scan_jobs import ScanJobCoordinator
from quant_system.live.scanner import (
    SCAN_STATUS_DOWNLOAD_TIMEOUT,
    SCAN_STATUS_NO_SIGNAL,
    SCAN_STATUS_STALE_DATA,
    LiveSignalScanner,
)
from quant_system.live.shadow_runner import (
    ShadowObservationStore,
    replay_frozen_window_snapshot,
    save_frozen_window_snapshot,
)
from quant_system.ops.release_preflight import evaluate_release_preflight
from quant_system.strategies.decision_kernel import build_observed_decisions_from_scan


def _make_bars(end_date: str, periods: int = 180, base: float = 100.0, bar_source: str | None = None) -> pd.DataFrame:
    idx = pd.date_range(end=end_date, periods=periods, freq="D")
    close = np.linspace(base * 0.85, base, periods)
    df = pd.DataFrame(
        {
            "open": close * 0.998,
            "high": close * 1.006,
            "low": close * 0.994,
            "close": close,
            "volume": np.full(periods, 2_000_000.0),
            "turnover": close * 2_000_000.0,
        },
        index=pd.DatetimeIndex(idx, name="timestamp"),
    )
    if bar_source is not None:
        df["bar_source"] = bar_source
    return df


class _OfflineProvider(DataProvider):
    def __init__(self, market: Market, bars_map: dict[str, pd.DataFrame], *, fail_symbols: set[str] | None = None) -> None:
        self.market = market
        self._bars = bars_map
        self._fail = fail_symbols or set()

    def fetch_ohlcv(self, symbol: str, start: Any, end: Any = None, timeframe: Timeframe = Timeframe.D1) -> pd.DataFrame:
        if symbol in self._fail:
            raise TimeoutError(f"Simulated upstream timeout for {symbol}")
        df = self._bars.get(symbol, pd.DataFrame())
        if df.empty:
            return df
        s_dt = pd.Timestamp(start)
        e_dt = pd.Timestamp(end) if end is not None else df.index.max()
        return df.loc[(df.index >= s_dt) & (df.index <= e_dt)].copy()


class _MockHTTPResponse:
    def __init__(self, *, text: str = "", json_data: Any = None, status_code: int = 200) -> None:
        self.text = text
        self._json = json_data
        self.status_code = status_code

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> Any:
        return self._json


class _MockSinaSession:
    """Offline HTTP session driving the REAL `fetch_sina_full_snapshot` pagination & HQ date probe."""

    def __init__(
        self,
        *,
        total_count: int,
        pages: dict[int, list[dict[str, Any]] | Exception],
        hq_probe_lines: list[str] | Exception,
    ) -> None:
        self.headers: dict[str, str] = {}
        self.total_count = total_count
        self.pages = pages
        self.hq_probe_lines = hq_probe_lines
        self.page_calls: dict[int, int] = {}

    def get(self, url: str, params: dict[str, Any] | None = None, headers: Any = None, timeout: float = 10.0) -> _MockHTTPResponse:
        if url == SINA_COUNT_URL:
            return _MockHTTPResponse(text=f'"{self.total_count}"')
        if url == SINA_LIST_URL:
            p = int((params or {})["page"])
            self.page_calls[p] = self.page_calls.get(p, 0) + 1
            val = self.pages.get(p, [])
            if isinstance(val, Exception):
                raise val
            return _MockHTTPResponse(json_data=val)
        if url.startswith(SINA_HQ_BATCH_URL):
            if isinstance(self.hq_probe_lines, Exception):
                raise self.hq_probe_lines
            return _MockHTTPResponse(text="\n".join(self.hq_probe_lines))
        raise AssertionError(f"Unexpected URL in offline test: {url}")


def _sina_row(raw_sym: str, code: str, name: str, price: float = 40.0, nmc_wan: float = 80_000_000.0, amount: float = 2e9) -> dict[str, Any]:
    return {
        "symbol": raw_sym,
        "code": code,
        "name": name,
        "open": str(price * 0.995),
        "high": str(price * 1.01),
        "low": str(price * 0.99),
        "trade": str(price),
        "settlement": str(price * 0.998),
        "volume": "5000000",
        "amount": str(amount),
        "mktcap": str(nmc_wan),
        "nmc": str(nmc_wan),
        "changepercent": "0.2",
        "turnoverratio": "1.1",
        "per": "12.0",
        "pb": "1.5",
        "ticktime": "15:00:00",
    }


# ===========================================================================
# F24: Actual registered 15:18 `a_share_post_close_sync` callback verification
# ===========================================================================


def test_f24_registered_1518_post_close_callback_branches_and_zero_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for k in ("DASHBOARD_USER", "DASHBOARD_PASSWORD", "REQUIRE_DASHBOARD_AUTH"):
        monkeypatch.delenv(k, raising=False)

    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = True
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = True
    cfg.markets[Market.BTC].enabled = False
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.COMMODITY].enabled = False
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")

    captured_jobs: dict[str, Any] = {}

    def _fake_add_job(self, func, *args, **kwargs):
        job_id = kwargs.get("id") or f"job_{len(captured_jobs)}"
        captured_jobs[job_id] = func
        return None

    import threading as _real_threading

    _OrigThread = _real_threading.Thread

    def _selective_thread(*args, **kwargs):
        if kwargs.get("name") == "scan-startup-recovery":
            class _SkipStartupThread:
                def start(self) -> None:
                    return None
            return _SkipStartupThread()
        return _OrigThread(*args, **kwargs)

    calls = {"post_close_scan": 0, "readonly_recovery": 0}
    refresh_outcomes = [{"status": "COMPLETED"}, {"status": "COMPLETED"}, {"status": "FAILED"}]

    def _mock_run_scan(*args, **kwargs):
        calls["post_close_scan"] += 1
        return {"data_gaps": [], "entry_signals": [], "job_ids": {}}

    def _mock_recover(*args, **kwargs):
        calls["readonly_recovery"] += 1
        return {"status": "RECOVERED", "approved_orders": 0}

    with (
        patch("apscheduler.schedulers.background.BackgroundScheduler.add_job", _fake_add_job),
        patch("apscheduler.schedulers.background.BackgroundScheduler.start", lambda self: None),
        patch("apscheduler.schedulers.background.BackgroundScheduler.shutdown", lambda self, wait=False: None),
        patch("threading.Thread", _selective_thread),
        patch(
            "quant_system.data.a_share_universe.AShareUniverseManager.refresh_and_sync",
            side_effect=lambda *a, **kw: refresh_outcomes.pop(0),
        ),
        patch(
            "quant_system.live.scan_jobs.ScanJobCoordinator.expected_windows_with_status",
            return_value=({Market.A_SHARE: (pd.Timestamp("2026-12-24"), "2026-12-24")}, {}),
        ),
        patch("quant_system.live.scan_jobs.ScanJobCoordinator.run_scan", _mock_run_scan),
        patch("quant_system.live.scan_jobs.ScanJobCoordinator.recover_on_startup", _mock_recover),
    ):
        app = create_app(config_path=cfg_path, enable_scheduler=True, env_path=tmp_path / ".env")
        with TestClient(app):
            assert "a_share_post_close_sync" in captured_jobs
            cb = captured_jobs["a_share_post_close_sync"]

            # 1. No existing target-date scan job -> calls normal POST_CLOSE scan ONCE (1 / 0)
            cb()
            assert calls == {"post_close_scan": 1, "readonly_recovery": 0}

            # 2. Seed an incomplete pre-refresh scan job for 2026-12-24 -> calls read-only recovery ONCE (0 / 1)
            ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
            cl = ledger.claim_scan_job(
                market="A_SHARE",
                target_close_date="2026-12-24",
                scheduled_at="2026-12-24T07:05:00Z",
                rule_version=cfg.framework.rule_version,
                config_hash=cfg.config_hash(),
                trigger_type="SCHEDULED",
                lease_owner="worker-1505",
                now_iso="2026-12-24T07:05:00Z",
                universe_known=True,
                universe_symbols=["600519.SH"],
            )
            assert cl is not None
            ledger.commit_scan_attempt(
                job_id=cl["job_id"],
                attempt_id=cl["attempt_id"],
                lease_token=cl["lease_token"],
                now_iso="2026-12-24T07:05:10Z",
                status="DEGRADED",
                end_reason="UNIVERSE_REFRESH_PENDING",
                universe_known=True,
                universe_symbols=["600519.SH"],
                symbol_results=[{"symbol": "600519.SH", "status": "NO_SIGNAL", "bar_count": 180, "last_bar_date": "2026-12-24", "detail": "ok", "rank_index": None, "signal": None}],
                is_complete_coverage=False,
                summary={},
                universe_refresh_ready=False,
            )
            cb()
            assert calls == {"post_close_scan": 1, "readonly_recovery": 1}

            # 3. Refresh failure -> triggers NEITHER branch
            cb()
            assert calls == {"post_close_scan": 1, "readonly_recovery": 1}


# ===========================================================================
# F25 & F26: Real pagination missing/duplicate page & cross-section date gates
# ===========================================================================


def test_f25_f26_pagination_missing_page_duplicate_page_and_stale_date_blocked_end_to_end(
    tmp_path: Path,
) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = True
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = True
    cfg.markets[Market.A_SHARE].universe.etfs = []
    cfg.markets[Market.A_SHARE].universe.watchlist = ["600519.SH"]
    cfg.markets[Market.BTC].enabled = False
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.COMMODITY].enabled = False

    bars_1224 = {
        "000300.SH": _make_bars("2026-12-24", periods=180, base=3900.0),
        "600519.SH": _make_bars("2026-12-24", periods=180, base=1500.0),
        "600036.SH": _make_bars("2026-12-24", periods=180, base=36.0),
        "601318.SH": _make_bars("2026-12-24", periods=180, base=52.0),
    }
    wh = DataWarehouse(tmp_path / "data_store", providers={Market.A_SHARE: _OfflineProvider(Market.A_SHARE, bars_1224)})
    for sym, df in bars_1224.items():
        wh.save_ohlcv(Market.A_SHARE, sym, df, Timeframe.D1)

    mgr = AShareUniverseManager(cfg, wh)

    def _kline_until(dt_str: str):
        return lambda sym, bars=200: bars_1224[sym].loc[bars_1224[sym].index <= pd.Timestamp(dt_str)].copy()

    # Step 0: Seed valid 2026-12-23 dynamic pool = [600036.SH] via REAL pagination parser
    sess_1223 = _MockSinaSession(
        total_count=1,
        pages={1: [_sina_row("sh600036", "600036", "招商银行", 36.0)]},
        hq_probe_lines=[
            'var hq_str_sh000300="沪深300,3900,3890,3905,3910,3880,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-23,15:00:00,00";',
            'var hq_str_sh600036="招商银行,36,35.9,36.0,36.2,35.8,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-23,15:00:00,00";',
        ],
    )
    r_1223 = mgr.refresh_and_sync(
        max_workers=1,
        snapshot_fetcher=lambda: fetch_sina_full_snapshot(page_size=1, max_workers=1, session=sess_1223, retry_sleep_base=0.0),
        kline_fetcher=_kline_until("2026-12-23"),
    )
    assert r_1223["status"] == "COMPLETED"
    assert mgr.load_eligible_symbols() == ["600036.SH"]
    for sym, df in bars_1224.items():
        wh.save_ohlcv(Market.A_SHARE, sym, df, Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    t_1224 = pd.Timestamp("2026-12-24T07:20:00Z")
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: t_1224)

    # -----------------------------------------------------------------------
    # F25 Case A: Page 2 exhausts retries (TimeoutError) -> MUST FAIL & block!
    # -----------------------------------------------------------------------
    sess_missing_page = _MockSinaSession(
        total_count=2,
        pages={
            1: [_sina_row("sh600036", "600036", "招商银行", 36.2)],
            2: requests.Timeout("page 2 timeout"),
        },
        hq_probe_lines=[
            'var hq_str_sh600036="招商银行,36,35.9,36.2,36.5,35.8,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-24,15:00:00,00";',
        ],
    )
    r_f25 = mgr.refresh_and_sync(
        max_workers=1,
        snapshot_fetcher=lambda: fetch_sina_full_snapshot(
            page_size=1, max_workers=1, session=sess_missing_page, max_page_attempts=2, retry_sleep_base=0.0
        ),
        kline_fetcher=_kline_until("2026-12-24"),
    )
    assert sess_missing_page.page_calls[2] == 2  # Retried twice
    assert r_f25["status"] == "FAILED"
    assert r_f25["failure_code"] == "UPSTREAM_MISSING_PAGES"
    assert Path(r_f25["diagnostic_dir"]).exists()
    # Authoritative 2026-12-24 snapshot MUST NOT exist; previous 2026-12-23 pool preserved!
    assert not (tmp_path / "data_store" / "a_share" / "universe_snapshots" / "2026-12-24").exists()
    assert mgr.load_eligible_symbols() == ["600036.SH"]
    auth_f25 = load_authoritative_a_share_universe_for_date(tmp_path / "data_store", "2026-12-24", static_symbols=["600519.SH"])
    assert auth_f25["ready"] is False
    assert auth_f25["reason"] == "UNIVERSE_REFRESH_FAILED"

    scan_f25 = coord.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False, as_of=t_1224)
    assert scan_f25["persisted_jobs"]["A_SHARE"]["status"] == "DEGRADED"
    assert scan_f25["persisted_jobs"]["A_SHARE"]["is_complete_coverage"] is False
    assert "A_SHARE" not in scan_f25["parity_snapshots"]

    # -----------------------------------------------------------------------
    # F25 Case B: Duplicate page (page 2 repeats page 1) -> MUST FAIL!
    # -----------------------------------------------------------------------
    sess_dup_page = _MockSinaSession(
        total_count=2,
        pages={
            1: [_sina_row("sh600036", "600036", "招商银行", 36.2)],
            2: [_sina_row("sh600036", "600036", "招商银行", 36.2)],
        },
        hq_probe_lines=[
            'var hq_str_sh600036="招商银行,36,35.9,36.2,36.5,35.8,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-24,15:00:00,00";',
        ],
    )
    r_dup = mgr.refresh_and_sync(
        max_workers=1,
        snapshot_fetcher=lambda: fetch_sina_full_snapshot(
            page_size=1, max_workers=1, session=sess_dup_page, max_page_attempts=1, retry_sleep_base=0.0
        ),
        kline_fetcher=_kline_until("2026-12-24"),
    )
    assert r_dup["status"] == "FAILED"
    assert r_dup["failure_code"] == "UPSTREAM_DUPLICATE_PAGES"

    # -----------------------------------------------------------------------
    # F26 Case A: Stale cross-section (2026-12-23) while benchmark is 2026-12-24 -> MUST FAIL!
    # -----------------------------------------------------------------------
    sess_stale_dt = _MockSinaSession(
        total_count=2,
        pages={
            1: [_sina_row("sh600036", "600036", "招商银行", 36.2)],
            2: [_sina_row("sh601318", "601318", "中国平安", 52.5)],
        },
        hq_probe_lines=[
            'var hq_str_sh600036="招商银行,36,35.9,36.2,36.5,35.8,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-23,15:00:00,00";',
            'var hq_str_sh601318="中国平安,52,51.9,52.5,52.8,51.8,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-23,15:00:00,00";',
        ],
    )
    r_f26 = mgr.refresh_and_sync(
        max_workers=1,
        snapshot_fetcher=lambda: fetch_sina_full_snapshot(
            page_size=1, max_workers=1, session=sess_stale_dt, max_page_attempts=1, retry_sleep_base=0.0
        ),
        kline_fetcher=_kline_until("2026-12-24"),
    )
    assert r_f26["status"] == "FAILED"
    assert r_f26["failure_code"] == "CROSS_SECTION_BENCHMARK_DATE_MISMATCH"
    assert not (tmp_path / "data_store" / "a_share" / "universe_snapshots" / "2026-12-24").exists()

    # F26 Case B: Mixed cross-section dates (2026-12-23 & 2026-12-24) -> MUST FAIL!
    sess_mixed_dt = _MockSinaSession(
        total_count=2,
        pages={
            1: [_sina_row("sh600036", "600036", "招商银行", 36.2)],
            2: [_sina_row("sh601318", "601318", "中国平安", 52.5)],
        },
        hq_probe_lines=[
            'var hq_str_sh600036="招商银行,36,35.9,36.2,36.5,35.8,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-23,15:00:00,00";',
            'var hq_str_sh601318="中国平安,52,51.9,52.5,52.8,51.8,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-24,15:00:00,00";',
        ],
    )
    r_mix = mgr.refresh_and_sync(
        max_workers=1,
        snapshot_fetcher=lambda: fetch_sina_full_snapshot(
            page_size=1, max_workers=1, session=sess_mixed_dt, max_page_attempts=1, retry_sleep_base=0.0
        ),
        kline_fetcher=_kline_until("2026-12-24"),
    )
    assert r_mix["status"] == "FAILED"
    assert r_mix["failure_code"] in {"CROSS_SECTION_DATE_UNVERIFIABLE", "CROSS_SECTION_MIXED_DATES"}

    # -----------------------------------------------------------------------
    # Complete & date-verified 2-page refresh succeeds -> read-only recovery & 3/3 replay pass!
    # -----------------------------------------------------------------------
    sess_ok = _MockSinaSession(
        total_count=2,
        pages={
            1: [_sina_row("sh600036", "600036", "招商银行", 36.2)],
            2: [_sina_row("sh601318", "601318", "中国平安", 52.5)],
        },
        hq_probe_lines=[
            'var hq_str_sh600036="招商银行,36,35.9,36.2,36.5,35.8,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-24,15:00:00,00";',
            'var hq_str_sh601318="中国平安,52,51.9,52.5,52.8,51.8,0,0,100,200,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-24,15:00:00,00";',
        ],
    )
    r_ok = mgr.refresh_and_sync(
        max_workers=1,
        snapshot_fetcher=lambda: fetch_sina_full_snapshot(
            page_size=1, max_workers=1, session=sess_ok, max_page_attempts=1, retry_sleep_base=0.0
        ),
        kline_fetcher=_kline_until("2026-12-24"),
    )
    assert r_ok["status"] == "COMPLETED"
    for sym, df in bars_1224.items():
        wh.save_ohlcv(Market.A_SHARE, sym, df, Timeframe.D1)

    rec = coord.recover_on_startup(refresh=False, as_of=t_1224)
    assert rec["status"] == "RECOVERED"
    assert rec["approved_orders"] == 0
    snap_dir = Path(rec["scan_result"]["parity_snapshots"]["A_SHARE"])
    shadow_db = tmp_path / "data_store" / "shadow_ledger.db"
    ShadowObservationStore(shadow_db)
    ver_ok = replay_frozen_window_snapshot(
        snapshot_dir=snap_dir,
        shadow_db_path=shadow_db,
        ledger_db_path=ledger.db_path,
        data_dir=tmp_path / "data_store",
    )
    assert ver_ok["verified"] is True
    assert ver_ok["compared_rows"] == 3


# ===========================================================================
# F27: Single dynamic stock missing-file timeout & stale-bar refresh timeout
# ===========================================================================


def test_f27_dynamic_stock_missing_and_stale_timeout_degrades_gracefully_preserving_other_results(
    tmp_path: Path,
) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = True
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = True
    cfg.markets[Market.A_SHARE].universe.etfs = []
    cfg.markets[Market.A_SHARE].universe.watchlist = ["600519.SH"]
    cfg.markets[Market.BTC].enabled = False
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.COMMODITY].enabled = False

    bars_map = {
        "000300.SH": _make_bars("2026-12-24", periods=180, base=3900.0),
        "600519.SH": _make_bars("2026-12-24", periods=180, base=1500.0),
        "600036.SH": _make_bars("2026-12-24", periods=180, base=36.0),
        "601318.SH": _make_bars("2026-12-24", periods=180, base=52.0),
        "600030.SH": _make_bars("2026-12-24", periods=180, base=28.0),
    }
    prov = _OfflineProvider(Market.A_SHARE, bars_map, fail_symbols={"601318.SH", "600030.SH"})
    wh = DataWarehouse(tmp_path / "data_store", providers={Market.A_SHARE: prov})
    for sym, df in bars_map.items():
        wh.save_ohlcv(Market.A_SHARE, sym, df, Timeframe.D1)

    mgr = AShareUniverseManager(cfg, wh)
    raw_df = pd.DataFrame(
        [
            {"symbol": "600036.SH", "code": "600036", "name": "招商银行", "exchange": "SH", "open": 36.0, "high": 36.5, "low": 35.8, "close": 36.2, "prev_close": 36.0, "volume": 5e6, "amount": 2e9, "mktcap_yi": 8000.0, "float_mktcap_yi": 8000.0, "trade_date": "2026-12-24"},
            {"symbol": "601318.SH", "code": "601318", "name": "中国平安", "exchange": "SH", "open": 52.0, "high": 52.5, "low": 51.8, "close": 52.2, "prev_close": 52.0, "volume": 5e6, "amount": 2e9, "mktcap_yi": 9000.0, "float_mktcap_yi": 9000.0, "trade_date": "2026-12-24"},
            {"symbol": "600030.SH", "code": "600030", "name": "中信证券", "exchange": "SH", "open": 28.0, "high": 28.5, "low": 27.8, "close": 28.2, "prev_close": 28.0, "volume": 5e6, "amount": 2e9, "mktcap_yi": 4000.0, "float_mktcap_yi": 4000.0, "trade_date": "2026-12-24"},
        ]
    )
    r_sync = mgr.refresh_and_sync(
        max_workers=1,
        snapshot_fetcher=lambda: raw_df,
        kline_fetcher=lambda sym, bars=200: bars_map[sym],
    )
    assert r_sync["status"] == "COMPLETED"

    # Inject F27 Case 1: missing parquet file on disk + TimeoutError on refresh (`601318.SH`)
    wh._parquet_path(Market.A_SHARE, "601318.SH", Timeframe.D1).unlink()
    # Inject F27 Case 2: stale parquet file (`2026-12-23`) + TimeoutError on refresh (`600030.SH`)
    wh.save_ohlcv(Market.A_SHARE, "600030.SH", _make_bars("2026-12-23", periods=180, base=28.0), Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: pd.Timestamp("2026-12-24T07:25:00Z"))
    res = coord.run_scan(trigger_type="SCHEDULED", refresh=True, push_webhooks=False, as_of=pd.Timestamp("2026-12-24T07:25:00Z"))

    job = res["persisted_jobs"]["A_SHARE"]
    assert job["status"] == "DEGRADED"
    assert job["end_reason"] == "DATA_GAPS:2"
    assert job["is_complete_coverage"] is False
    by_sym = {r["symbol"]: r["status"] for r in res["market_coverage"]["A_SHARE"]["symbol_results"]}
    assert by_sym["600519.SH"] == SCAN_STATUS_NO_SIGNAL
    assert by_sym["600036.SH"] == SCAN_STATUS_NO_SIGNAL
    assert by_sym["601318.SH"] == SCAN_STATUS_DOWNLOAD_TIMEOUT
    assert by_sym["600030.SH"] == SCAN_STATUS_STALE_DATA


# ===========================================================================
# F28 & P0-3: Contract verification table, proxy rejection, dual clock & preflight
# ===========================================================================


def test_f28_contract_vs_proxy_stale_fallback_dual_clock_and_p0_3_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. F28 Provider check: stale non-empty equity proxy (Dec 21 when querying Dec 22) MUST NOT block swap fetch
    prov_hybrid = USStockYFinanceProvider(source_mode="equity_first_with_swap_fallback")
    stale_eq = _make_bars("2026-12-21", periods=10, base=135.0, bar_source="yfinance:adjusted")
    fresh_swap = _make_bars("2026-12-22", periods=10, base=138.0, bar_source="okx:swap")
    monkeypatch.setattr(prov_hybrid, "fetch_equity_proxy_ohlcv", lambda *a, **kw: stale_eq)
    monkeypatch.setattr(prov_hybrid, "_fetch_okx_swap", lambda *a, **kw: fresh_swap)
    got_hybrid = prov_hybrid.fetch_ohlcv("NVDA", "2026-12-13", "2026-12-22", Timeframe.D1)
    assert str(got_hybrid.index[-1].date()) == "2026-12-22"
    assert set(got_hybrid["bar_source"]) == {"okx:swap"}

    # Default provider (`contract_only`) NEVER calls yfinance at all
    prov_default = USStockYFinanceProvider()
    monkeypatch.setattr(
        prov_default,
        "fetch_equity_proxy_ohlcv",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("contract_only called yfinance!")),
    )
    monkeypatch.setattr(prov_default, "_fetch_okx_swap", lambda *a, **kw: fresh_swap)
    got_pure = prov_default.fetch_ohlcv("NVDA", "2026-12-13", "2026-12-22", Timeframe.D1)
    assert set(got_pure["bar_source"]) == {"okx:swap"}

    # 2. DataWarehouse self-healing: refreshing pure okx:swap purges legacy yfinance:adjusted rows
    wh_heal = DataWarehouse(tmp_path / "heal_store", providers={Market.US_STOCK: prov_default})
    wh_heal.save_ohlcv(Market.US_STOCK, "NVDA", stale_eq, Timeframe.D1)
    healed = wh_heal.load_ohlcv(Market.US_STOCK, "NVDA", "2026-12-01", "2026-12-22", Timeframe.D1, refresh=True)
    assert set(healed["bar_source"]) == {"okx:swap"}

    # 3. Stock proxy in US_STOCK cache is rejected by scanner, contract table, and replay!
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = False
    cfg.markets[Market.BTC].enabled = False
    cfg.markets[Market.COMMODITY].enabled = True
    cfg.markets[Market.COMMODITY].universe.watchlist = ["XAU"]
    cfg.markets[Market.COMMODITY].benchmark = "XAU"
    cfg.markets[Market.US_STOCK].enabled = True
    cfg.markets[Market.US_STOCK].universe.etfs = ["SPY"]
    cfg.markets[Market.US_STOCK].universe.watchlist = ["NVDA", "DIS"]
    cfg.markets[Market.US_STOCK].benchmark = "SPY"

    wh = DataWarehouse(
        tmp_path / "data_store",
        providers={
            Market.US_STOCK: _OfflineProvider(Market.US_STOCK, {}),
            Market.COMMODITY: _OfflineProvider(Market.COMMODITY, {}),
        },
    )
    # Seed stock proxy on SPY & NVDA, short contract warmup (23 bars) on DIS, and full contract bars on XAU
    wh.save_ohlcv(Market.US_STOCK, "SPY", _make_bars("2026-12-22", periods=300, base=590.0, bar_source="yfinance:adjusted"), Timeframe.D1)
    wh.save_ohlcv(Market.US_STOCK, "NVDA", _make_bars("2026-12-22", periods=300, base=140.0, bar_source="yfinance:adjusted"), Timeframe.D1)
    wh.save_ohlcv(Market.US_STOCK, "DIS", _make_bars("2026-12-22", periods=23, base=110.0, bar_source="okx:swap"), Timeframe.D1)
    wh.save_ohlcv(Market.COMMODITY, "XAU", _make_bars("2026-12-22", periods=300, base=2650.0, bar_source="okx:swap"), Timeframe.D1)

    t_post_utc = pd.Timestamp("2026-12-23T01:30:00Z")
    ct_proxy = build_contract_verification_table(cfg, data_dir=tmp_path / "data_store", as_of_utc=t_post_utc, venue="demo")
    by_sym_ct = {r["symbol"]: r for r in ct_proxy["contracts"]}
    assert by_sym_ct["NVDA"]["verification_status"] == "PROXY_ONLY_UNVERIFIED"
    assert by_sym_ct["NVDA"]["offline_proxy_research_only"] is True
    assert by_sym_ct["DIS"]["verification_status"] == "VENUE_UNLISTED"  # DIS is None on OKX Demo!
    assert by_sym_ct["XAU"]["verification_status"] == "CONFIRMED_CONTRACT_READY"
    assert ct_proxy["markets"]["US_STOCK"]["admission_parity_eligible"] is False
    assert ct_proxy["markets"]["COMMODITY"]["admission_parity_eligible"] is True

    ct_live_venue = build_contract_verification_table(cfg, data_dir=tmp_path / "data_store", as_of_utc=t_post_utc, venue="okx")
    by_sym_live = {r["symbol"]: r for r in ct_live_venue["contracts"]}
    assert by_sym_live["DIS"]["verification_status"] == "CONTRACT_WARMUP_INSUFFICIENT"

    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: t_post_utc)
    scan_proxy = coord.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False, as_of=t_post_utc)
    assert scan_proxy["persisted_jobs"]["US_STOCK"]["status"] == "DEGRADED"
    assert "US_STOCK" not in scan_proxy["parity_snapshots"]
    assert scan_proxy["persisted_jobs"]["COMMODITY"]["status"] == "COMPLETED"
    assert "COMMODITY" in scan_proxy["parity_snapshots"]

    # Adversarial replay test: forging a frozen snapshot with yfinance:adjusted bars MUST fail!
    obs_forged = build_observed_decisions_from_scan(
        config=cfg,
        market=Market.US_STOCK,
        target_close_date="2026-12-22",
        symbol_results=[
            {"symbol": "SPY", "status": "NO_SIGNAL", "bar_count": 180, "last_bar_date": "2026-12-22", "direction_state": "LONG_ONLY", "detail": "ok", "rank_index": None, "signal": None},
            {"symbol": "NVDA", "status": "NO_SIGNAL", "bar_count": 180, "last_bar_date": "2026-12-22", "direction_state": "LONG_ONLY", "detail": "ok", "rank_index": None, "signal": None},
            {"symbol": "DIS", "status": "WARMUP_INSUFFICIENT", "bar_count": 23, "last_bar_date": "2026-12-22", "direction_state": "NO_TRADE", "detail": "short", "rank_index": None, "signal": None},
        ],
    )
    forged_snap = save_frozen_window_snapshot(
        snapshot_root=tmp_path / "data_store" / "shadow_snapshots",
        config=cfg,
        market=Market.US_STOCK,
        target_close_date="2026-12-22",
        visible_bars={
            "SPY": _make_bars("2026-12-22", periods=180, base=590.0, bar_source="yfinance:adjusted"),
            "NVDA": _make_bars("2026-12-22", periods=180, base=140.0, bar_source="yfinance:adjusted"),
            "DIS": _make_bars("2026-12-22", periods=23, base=110.0, bar_source="okx:swap"),
        },
        benchmark_bars=_make_bars("2026-12-22", periods=180, base=590.0, bar_source="yfinance:adjusted"),
        observed_decisions=obs_forged,
        global_equity_base=500000.0,
        free_cash_ccy=30000.0,
        job_id="forged_job",
        attempt_id="forged_att",
        expected_symbol_count=3,
        observed_source="LIVE_SCANNER_COMMITTED",
    )
    shadow_db = tmp_path / "data_store" / "shadow_ledger.db"
    ShadowObservationStore(shadow_db)
    rep_forged = replay_frozen_window_snapshot(
        snapshot_dir=forged_snap,
        shadow_db_path=shadow_db,
        data_dir=tmp_path / "data_store",
    )
    assert rep_forged["verified"] is False
    assert rep_forged["status"] == "PROXY_DATA_FORBIDDEN_FOR_CONTRACT_PARITY"

    # 4. Dual close-boundary test: replace SPY & NVDA with pure `okx:swap` bars, then test at 22:00 UTC Dec 22
    # (after XNYS 21:00 UTC close, BEFORE OKX 1Dutc 00:00 UTC Dec 23 close!) -> MUST degrade & wait!
    wh.save_ohlcv(Market.US_STOCK, "SPY", _make_bars("2026-12-22", periods=300, base=590.0, bar_source="okx:swap"), Timeframe.D1)
    wh.save_ohlcv(Market.US_STOCK, "NVDA", _make_bars("2026-12-22", periods=300, base=140.0, bar_source="okx:swap"), Timeframe.D1)

    t_dual_gap = pd.Timestamp("2026-12-22T22:00:00Z")  # 06:00 CST Dec 23
    cb_gap = evaluate_close_boundaries(Market.US_STOCK, "2026-12-22", t_dual_gap)
    assert cb_gap["reference_closed"] is True
    assert cb_gap["okx_1dutc_confirmed"] is False
    assert cb_gap["in_dual_boundary_gap"] is True
    assert cb_gap["clock_consistent"] is False

    coord_gap = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: t_dual_gap)
    scan_gap = coord_gap.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False, as_of=t_dual_gap)
    assert scan_gap["persisted_jobs"]["US_STOCK"]["status"] == "DEGRADED"
    assert "US_STOCK" not in scan_gap["parity_snapshots"]

    # After 00:00 UTC Dec 23 (01:35 UTC = 09:35 CST), OKX 1Dutc 2026-12-22 IS confirmed -> COMPLETED & replayed!
    t_aligned = pd.Timestamp("2026-12-23T01:35:00Z")
    coord_ok = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: t_aligned)
    rec_us = coord_ok.recover_on_startup(refresh=False, as_of=t_aligned)
    assert rec_us["status"] == "RECOVERED"
    assert rec_us["scan_result"]["persisted_jobs"]["US_STOCK"]["status"] == "COMPLETED"
    us_snap = Path(rec_us["scan_result"]["parity_snapshots"]["US_STOCK"])
    ver_us = replay_frozen_window_snapshot(
        snapshot_dir=us_snap,
        shadow_db_path=shadow_db,
        ledger_db_path=ledger.db_path,
        data_dir=tmp_path / "data_store",
    )
    assert ver_us["verified"] is True
    assert ver_us["compared_rows"] == 3

    # 5. P0-3 Release Preflight: archived old 2-market batch & mismatched G1 evidence stay isolated in DIAGNOSTIC mode
    ev_dir = tmp_path / "reports" / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    (ev_dir / "decision_parity.json").write_text(
        json.dumps(
            {
                "verified": True,
                "verified_at_utc": "2026-12-23T01:00:00Z",
                "environment": "paper",
                "rule_version": cfg.framework.rule_version,
                "config_hash": "baa84b13b7ef",  # archived 2-market config hash
                "observed_source": "LIVE_SCANNER_COMMITTED",
                "markets": {"A_SHARE": {"verified": True}, "BTC": {"verified": True}},
            }
        ),
        encoding="utf-8",
    )
    sh_store = ShadowObservationStore(shadow_db)
    sh_store.start_formal_batch(
        environment="paper",
        rule_version=cfg.framework.rule_version,
        config_hash="baa84b13b7ef",
        enabled_markets=["A_SHARE", "BTC"],
        g1_approved_at_utc="2026-12-23T01:00:00Z",
        g1_evidence_sha256=hashlib.sha256((ev_dir / "decision_parity.json").read_bytes()).hexdigest(),
        g1_evidence_verified_at_utc="2026-12-23T01:00:00Z",
    )

    pre_old = evaluate_release_preflight(
        cfg,
        data_dir=tmp_path / "data_store",
        reports_dir=tmp_path / "reports",
        as_of_utc="2026-12-23T01:40:00Z",
    )
    assert pre_old["operating_mode"] == "DIAGNOSTIC_COLLECTION_ONLY"
    assert pre_old["formal_shadow_admission_ready"] is False
    assert pre_old["g1_evidence"]["status"] == "VERSION_MISMATCH"
    assert len(pre_old["batch_lineage"]["archived_formal_batches"]) == 1
    assert pre_old["batch_lineage"]["active_formal_batch_for_current_config"] is None
    assert pre_old["batch_lineage"]["reuse_prior_batch_progress_forbidden"] is True

    # Write matching new G1 evidence covering ALL enabled markets (COMMODITY + US_STOCK) -> READY_TO_START_NEW_FORMAL_BATCH!
    (ev_dir / "decision_parity.json").write_text(
        json.dumps(
            {
                "verified": True,
                "verified_at_utc": "2026-12-23T01:38:00Z",
                "environment": cfg.system.environment,
                "rule_version": cfg.framework.rule_version,
                "config_hash": cfg.config_hash(),
                "observed_source": "LIVE_SCANNER_COMMITTED",
                "markets": {
                    "COMMODITY": {
                        "verified": True,
                        "observed_source": "LIVE_SCANNER_COMMITTED",
                        "attempt_id": "att_cmdty",
                        "input_sha256": "a" * 64,
                        "expected_rows": 1,
                        "observed_rows": 1,
                        "compared_rows": 1,
                        "missing_rows": 0,
                        "unexplained_mismatches": 0,
                        "contract_source_verified": True,
                        "clock_consistent": True,
                    },
                    "US_STOCK": {
                        "verified": True,
                        "observed_source": "LIVE_SCANNER_COMMITTED",
                        "attempt_id": "att_us",
                        "input_sha256": "b" * 64,
                        "expected_rows": 3,
                        "observed_rows": 3,
                        "compared_rows": 3,
                        "missing_rows": 0,
                        "unexplained_mismatches": 0,
                        "contract_source_verified": True,
                        "clock_consistent": True,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    pre_new = evaluate_release_preflight(
        cfg,
        data_dir=tmp_path / "data_store",
        reports_dir=tmp_path / "reports",
        as_of_utc="2026-12-23T01:40:00Z",
    )
    assert pre_new["formal_shadow_admission_ready"] is True
    assert pre_new["operating_mode"] == "READY_TO_START_NEW_FORMAL_BATCH"

    # Cold-interpreter import order check (guards against circular imports when importing contract_catalog first)
    import subprocess
    import sys

    for mod in ("quant_system.data.contract_catalog", "quant_system.ops.release_preflight"):
        proc = subprocess.run([sys.executable, "-c", f"import {mod}"], capture_output=True, text=True, timeout=10)
        assert proc.returncode == 0, proc.stderr


def test_recovery_rerun_never_clobbers_completed_job_to_exhausted(tmp_path: Path) -> None:
    """Explicit recovery rerun after prior exhausted retries must proceed and never clobber COMPLETED to EXHAUSTED."""
    cfg = load_config()
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    ledger = PortfolioLedger(db_path=tmp_path / "data_store" / "ledger.db", config=cfg)

    # Simulate 3 failed recovery attempts followed by 1 successful completion on attempt 4
    for idx in range(1, 4):
        claim = ledger.claim_scan_job(
            market="US_STOCK",
            target_close_date="2026-12-22",
            scheduled_at=f"2026-12-23T16:1{idx}:00Z",
            rule_version="v3.0-shadow",
            config_hash="44795980d817",
            trigger_type="RECOVERY",
            lease_owner="w1",
            now_iso=f"2026-12-23T16:1{idx}:00Z",
            recovery_only=True,
            max_retries=3,
            universe_known=True,
            universe_symbols=["AAPL", "NVDA"],
        )
        assert claim is not None
        ledger.commit_scan_attempt(
            job_id=claim["job_id"],
            attempt_id=claim["attempt_id"],
            lease_token=claim["lease_token"],
            now_iso=f"2026-12-23T16:1{idx}:30Z",
            status="DEGRADED",
            end_reason="DATA_GAPS:2",
            universe_known=True,
            universe_symbols=["AAPL", "NVDA"],
            symbol_results=[
                {"symbol": "AAPL", "status": "STALE_DATA", "bar_count": 200, "last_bar_date": "2026-12-21", "detail": "stale", "rank_index": None, "signal": None},
                {"symbol": "NVDA", "status": "STALE_DATA", "bar_count": 200, "last_bar_date": "2026-12-21", "detail": "stale", "rank_index": None, "signal": None},
            ],
            is_complete_coverage=False,
            summary={"fault_count": 2},
        )

    # Normal scheduled scan (recovery_only=False) succeeds on attempt 4
    claim4 = ledger.claim_scan_job(
        market="US_STOCK",
        target_close_date="2026-12-22",
        scheduled_at="2026-12-23T17:00:00Z",
        rule_version="v3.0-shadow",
        config_hash="44795980d817",
        trigger_type="SCHEDULED",
        lease_owner="w1",
        now_iso="2026-12-23T17:00:00Z",
        recovery_only=False,
        max_retries=3,
        universe_known=True,
        universe_symbols=["AAPL", "NVDA"],
    )
    assert claim4 is not None
    ledger.commit_scan_attempt(
        job_id=claim4["job_id"],
        attempt_id=claim4["attempt_id"],
        lease_token=claim4["lease_token"],
        now_iso="2026-12-23T17:01:00Z",
        status="COMPLETED",
        end_reason="OK",
        universe_known=True,
        universe_symbols=["AAPL", "NVDA"],
        symbol_results=[
            {"symbol": "AAPL", "status": "NO_SIGNAL", "bar_count": 200, "last_bar_date": "2026-12-22", "detail": "ok", "rank_index": None, "signal": None},
            {"symbol": "NVDA", "status": "NO_SIGNAL", "bar_count": 200, "last_bar_date": "2026-12-22", "detail": "ok", "rank_index": None, "signal": None},
        ],
        is_complete_coverage=True,
        summary={"fault_count": 0},
    )

    # Automatic recovery (allow_rerun_completed=False) returns None WITHOUT clobbering COMPLETED -> EXHAUSTED
    auto_rec = ledger.claim_scan_job(
        market="US_STOCK",
        target_close_date="2026-12-22",
        scheduled_at="2026-12-23T17:05:00Z",
        rule_version="v3.0-shadow",
        config_hash="44795980d817",
        trigger_type="RECOVERY",
        lease_owner="w1",
        now_iso="2026-12-23T17:05:00Z",
        recovery_only=True,
        max_retries=3,
        allow_rerun_completed=False,
    )
    assert auto_rec is None
    job_after_auto = ledger.list_scan_jobs(market="US_STOCK", limit=1)[0]
    assert job_after_auto["status"] == "COMPLETED"
    assert job_after_auto["is_complete_coverage"] == 1

    # Explicit operator recovery rerun (allow_rerun_completed=True) succeeds instead of clobbering to EXHAUSTED
    rerun_claim = ledger.claim_scan_job(
        market="US_STOCK",
        target_close_date="2026-12-22",
        scheduled_at="2026-12-23T17:10:00Z",
        rule_version="v3.0-shadow",
        config_hash="44795980d817",
        trigger_type="RECOVERY",
        lease_owner="w1",
        now_iso="2026-12-23T17:10:00Z",
        recovery_only=True,
        max_retries=3,
        allow_rerun_completed=True,
    )
    assert rerun_claim is not None
    assert rerun_claim["attempt_no"] == 5
