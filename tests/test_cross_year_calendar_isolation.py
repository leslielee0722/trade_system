"""Cross-Year Exchange Calendar Coverage (2027 Authoritative XSHG + 2028 Boundary Isolation + 14-Day Expiry Alert).

Verifies:
1. Authoritative 2027 XSHG extension (`config/calendars/xshg_2027.yaml`, based on State Council 2027 holiday
   notice 国办发明电〔2026〕10号 + SSE weekend-closed rules) accurately marks 2027 holidays CLOSED
   (Jan 1, Feb 5-12, Apr 5, May 3-5, Jun 9, Sep 15, Oct 1-7) and open trading days OPEN (Jan 4, Feb 15, Oct 8).
2. Within 14 days of `last_trusted_date` (`2027-12-31`), `calendar_status` sets `expiring_soon=True`
   and `ExternalWatchdog.inspect()` emits a coalesced `WATCHDOG_CALENDAR_EXPIRING` warning.
3. Beyond `2027-12-31` (e.g. Monday `2028-01-03`), A_SHARE strictly fails closed with `CalendarCoverageError`
   (NEVER substitutes generic weekdays!), pausing ONLY A_SHARE while BTC scheduled scanning, startup recovery,
   coverage summary, and continuous shadow observation proceed 100% uninterrupted.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quant_system.core.config import load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.market_clock import (
    CalendarCoverageError,
    calendar_status,
    latest_bar,
    session_close_utc,
    try_latest_bar,
)
from quant_system.live.scan_jobs import ScanJobCoordinator
from quant_system.live.scanner import LiveSignalScanner
from quant_system.live.shadow_runner import ShadowObservationStore, make_batch_id
from quant_system.live.watchdog import ExternalWatchdog


def _make_btc_bars(end_date: str, periods: int = 160) -> pd.DataFrame:
    dates = pd.date_range(end=end_date, periods=periods, freq="D")
    t = np.arange(periods, dtype=float)
    close = 70000.0 + t * 120.0 + np.sin(t / 8.0) * 1500.0
    return pd.DataFrame(
        {
            "open": close * 0.998,
            "high": close * 1.012,
            "low": close * 0.988,
            "close": close,
            "volume": 25000.0,
            "turnover": close * 25000.0,
        },
        index=dates,
    )


def test_2027_authoritative_xshg_holidays_and_open_days_and_expiry_warning(tmp_path: Path) -> None:
    # 1. 2027-01-01 (New Year) closed -> latest completed session is 2026-12-31
    assert str(latest_bar(Market.A_SHARE, Timeframe.D1, pd.Timestamp("2027-01-01T08:00:00Z")).date()) == "2026-12-31"
    # 2. 2027-01-04 (Mon after New Year, 16:00 CST) -> OPEN, latest_bar is 2027-01-04
    assert str(latest_bar(Market.A_SHARE, Timeframe.D1, pd.Timestamp("2027-01-04T08:00:00Z")).date()) == "2027-01-04"
    assert session_close_utc(Market.A_SHARE, "2027-01-04") == pd.Timestamp("2027-01-04T07:00:00Z")

    # 3. 2027 Spring Festival (Feb 5-13 closed, Feb 14 Sun closed -> Feb 15 Mon open)
    assert str(latest_bar(Market.A_SHARE, Timeframe.D1, pd.Timestamp("2027-02-08T08:00:00Z")).date()) == "2027-02-04"
    assert str(latest_bar(Market.A_SHARE, Timeframe.D1, pd.Timestamp("2027-02-14T08:00:00Z")).date()) == "2027-02-04"
    assert str(latest_bar(Market.A_SHARE, Timeframe.D1, pd.Timestamp("2027-02-15T08:00:00Z")).date()) == "2027-02-15"

    # 4. Labor Day (May 3-5 closed; adjusted working Sat May 8 MUST stay closed for SSE!) & National Day (Oct 1-7 closed)
    with pytest.raises(ValueError, match="非交易日"):
        session_close_utc(Market.A_SHARE, "2027-05-03")
    with pytest.raises(ValueError, match="非交易日"):
        session_close_utc(Market.A_SHARE, "2027-05-08")
    with pytest.raises(ValueError, match="非交易日"):
        session_close_utc(Market.A_SHARE, "2027-10-04")
    assert session_close_utc(Market.A_SHARE, "2027-10-08") == pd.Timestamp("2027-10-08T07:00:00Z")

    # 5. 14-day expiry early warning before 2027-12-31
    st_warn = calendar_status(Market.A_SHARE, pd.Timestamp("2027-12-20T08:00:00Z"), warn_days=14)
    assert st_warn["covered"] is True
    assert st_warn["last_trusted_date"] == "2027-12-31"
    assert st_warn["days_remaining"] == 11
    assert st_warn["expiring_soon"] is True

    cfg = load_config("config/default.yaml")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    wd = ExternalWatchdog(ledger)
    insp = wd.inspect(now_dt=datetime(2027, 12, 20, 8, 0, 0, tzinfo=timezone.utc), enforce_block_on_stale_protection=False)
    assert insp["calendar_warning"] is True
    assert insp["calendar_coverage"]["A_SHARE"]["expiring_soon"] is True
    assert any(a["alert_type"] == "WATCHDOG_CALENDAR_EXPIRING" for a in ledger.list_alerts(limit=10))


def test_2028_xshg_out_of_bounds_forbids_weekday_fallback_and_isolates_btc(tmp_path: Path) -> None:
    # Beyond 2027-12-31 (Monday 2028-01-03 is an ordinary weekday!) -> MUST raise CalendarCoverageError!
    now_2028 = pd.Timestamp("2028-01-03T08:00:00Z")
    with pytest.raises(CalendarCoverageError) as exc_info:
        latest_bar(Market.A_SHARE, Timeframe.D1, now_2028)
    assert exc_info.value.market == Market.A_SHARE
    assert exc_info.value.last_trusted_date == "2027-12-31"

    bar_a, err_a = try_latest_bar(Market.A_SHARE, Timeframe.D1, now_2028)
    assert bar_a is None and isinstance(err_a, CalendarCoverageError)
    assert str(latest_bar(Market.BTC, Timeframe.D1, now_2028).date()) == "2028-01-02"

    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = True
    cfg.markets[Market.BTC].enabled = True
    cfg.markets[Market.US_STOCK].enabled = False
    if Market.COMMODITY in cfg.markets:
        cfg.markets[Market.COMMODITY].enabled = False
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = False

    wh = DataWarehouse(tmp_path / "data_store")
    wh.save_ohlcv(Market.BTC, "BTC/USDT", _make_btc_bars("2028-01-02"), Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: now_2028)

    # 1. Scheduled multi-market scan pauses ONLY A_SHARE and completes BTC cleanly!
    res = coord.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False, as_of=now_2028)
    assert res["paused_calendar_markets"]["A_SHARE"]["status"] == "PAUSED_CALENDAR_UNAVAILABLE"
    assert res["paused_calendar_markets"]["A_SHARE"]["last_trusted_date"] == "2027-12-31"
    assert "A_SHARE" not in res["job_ids"]

    assert "BTC" in res["job_ids"]
    assert res["persisted_jobs"]["BTC"]["status"] == "COMPLETED"
    assert res["persisted_jobs"]["BTC"]["target_close_date"] == "2028-01-02"
    assert bool(res["persisted_jobs"]["BTC"]["is_complete_coverage"]) is True
    assert res["portfolio_risk"]["current_drawdown_pct"] == 0.0

    # 2. Coverage summary succeeds cleanly
    cov = coord.coverage_summary(as_of=now_2028)
    assert cov["markets"]["A_SHARE"]["status"] == "PAUSED_CALENDAR_UNAVAILABLE"
    assert cov["markets"]["BTC"]["latest_job"]["status"] == "COMPLETED"
    assert cov["markets"]["BTC"]["missing_or_incomplete_expected"] is False

    # 3. Next day startup recovery recovers BTC 2028-01-03 while A_SHARE remains paused
    wh.save_ohlcv(Market.BTC, "BTC/USDT", _make_btc_bars("2028-01-03"), Timeframe.D1)
    now_next = pd.Timestamp("2028-01-04T08:00:00Z")
    rec = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: now_next).recover_on_startup(
        refresh=False, as_of=now_next, push_webhooks=False
    )
    assert "BTC" in rec.get("recovered_markets", [])
    assert "A_SHARE" not in rec.get("recovered_markets", [])

    # 4. Shadow sync & report keep BTC 100% covered while A_SHARE honestly marks CALENDAR_UNKNOWN
    shadow = ShadowObservationStore(tmp_path / "data_store" / "shadow_ledger.db")
    bid = make_batch_id(cfg.system.environment, cfg.framework.rule_version, cfg.config_hash())
    sync_res = shadow.sync_from_ledger_readonly(
        tmp_path / "data_store" / "ledger.db",
        environment=cfg.system.environment,
        active_rule_version=cfg.framework.rule_version,
        active_config_hash=cfg.config_hash(),
    )
    assert sync_res["synced_windows"] == 2
    rep = shadow.build_daily_report(
        enabled_markets=["A_SHARE", "BTC"],
        disabled_markets=["US_STOCK"],
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        batch_id=bid,
        observation_start_date="2028-01-02",
        as_of_utc="2028-01-04T08:00:00Z",
    )
    assert rep["markets"]["BTC"]["expected_windows"] == 2
    assert rep["markets"]["BTC"]["still_missing"] == 0
    assert rep["markets"]["BTC"]["final_coverage_rate_pct"] == pytest.approx(100.0)
    assert rep["markets"]["A_SHARE"]["denominator_known"] is False
    assert rep["markets"]["A_SHARE"]["on_time_rate_pct"] is None
    assert rep["markets"]["A_SHARE"]["calendar_unknown"] >= 1
