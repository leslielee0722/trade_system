"""2027 Cross-Year Exchange Calendar Boundary & Per-Market Fault Isolation Tests.

Verifies the real-world `exchange-calendars==4.13.4` XSHG coverage boundary (last_session=2026-12-31,
upstream issue #672):
1. Beyond 2026-12-31 (including ordinary weekdays like Mon 2027-01-04), A_SHARE NEVER silently falls
   back to generic weekdays — it fails closed with `CalendarCoverageError` / `PAUSED_CALENDAR_UNAVAILABLE`.
2. When A_SHARE calendar is unavailable, ONLY A_SHARE scanning is paused; BTC scheduled scanning,
   startup recovery backfill, coverage summary, and continuous 30-day v3.0-shadow sync run normally!
3. Pausing A_SHARE due to calendar unavailability preserves A_SHARE sub-account equity in total
   portfolio valuation so zero phantom drawdown is introduced.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quant_system.core.config import load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.market_clock import CalendarCoverageError, calendar_status, latest_bar, try_latest_bar
from quant_system.live.scan_jobs import ScanJobCoordinator
from quant_system.live.scanner import LiveSignalScanner
from quant_system.live.shadow_runner import ShadowObservationStore, make_batch_id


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


def test_2027_xshg_calendar_out_of_bounds_forbids_weekday_fallback() -> None:
    # 2027-01-01 (Friday) and 2027-01-04 (Monday - ordinary weekday!) MUST BOTH raise CalendarCoverageError for A_SHARE
    for ts_str, expected_btc_bar in [
        ("2027-01-01T08:00:00Z", "2026-12-31"),
        ("2027-01-04T08:00:00Z", "2027-01-03"),
        ("2027-01-05T08:00:00Z", "2027-01-04"),
    ]:
        now = pd.Timestamp(ts_str)
        with pytest.raises(CalendarCoverageError) as exc_info:
            latest_bar(Market.A_SHARE, Timeframe.D1, now)
        assert exc_info.value.market == Market.A_SHARE
        assert exc_info.value.last_trusted_date == "2026-12-31"

        bar_a, err_a = try_latest_bar(Market.A_SHARE, Timeframe.D1, now)
        assert bar_a is None and isinstance(err_a, CalendarCoverageError)

        st_a = calendar_status(Market.A_SHARE, now)
        assert st_a["covered"] is False
        assert st_a["last_trusted_date"] == "2026-12-31"
        assert st_a["latest_completed_bar"] is None

        # Meanwhile BTC 24x7 calendar continues seamlessly across New Year!
        btc_bar = latest_bar(Market.BTC, Timeframe.D1, now)
        assert str(btc_bar.date()) == expected_btc_bar
        st_btc = calendar_status(Market.BTC, now)
        assert st_btc["covered"] is True
        assert st_btc["latest_completed_bar"] == expected_btc_bar


def test_2027_cross_year_scan_coordinator_pauses_only_a_share_while_btc_and_shadow_continue(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = True
    cfg.markets[Market.BTC].enabled = True
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = False

    wh = DataWarehouse(tmp_path / "data_store")
    wh.save_ohlcv(Market.BTC, "BTC/USDT", _make_btc_bars("2027-01-03"), Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    now_jan4 = pd.Timestamp("2027-01-04T08:00:00Z")  # Monday 16:00 CST — after A-share normal close!
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: now_jan4)

    # 1. Scheduled multi-market scan MUST pause ONLY A_SHARE and complete BTC cleanly!
    res = coord.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False, as_of=now_jan4)
    assert "A_SHARE" in res["paused_calendar_markets"]
    assert res["paused_calendar_markets"]["A_SHARE"]["status"] == "PAUSED_CALENDAR_UNAVAILABLE"
    assert res["paused_calendar_markets"]["A_SHARE"]["last_trusted_date"] == "2026-12-31"
    assert "A_SHARE" not in res["job_ids"]

    assert "BTC" in res["job_ids"]
    assert res["persisted_jobs"]["BTC"]["status"] == "COMPLETED"
    assert res["persisted_jobs"]["BTC"]["target_close_date"] == "2027-01-03"
    assert bool(res["persisted_jobs"]["BTC"]["is_complete_coverage"]) is True

    # Zero phantom drawdown: A_SHARE initial capital remains counted in portfolio equity!
    assert res["portfolio_risk"]["current_drawdown_pct"] == 0.0
    assert res["portfolio_risk"]["portfolio_equity_base"] >= cfg.markets[Market.A_SHARE].initial_capital

    # Deduplicated warning alert recorded for A_SHARE calendar expiry
    cal_alerts = [a for a in ledger.list_alerts(limit=20) if a.get("alert_type") == "CALENDAR_COVERAGE_EXCEEDED"]
    assert len(cal_alerts) == 1 and cal_alerts[0]["market"] == "A_SHARE"

    # 2. Coverage summary MUST succeed and expose A_SHARE pause alongside BTC completion
    cov = coord.coverage_summary(as_of=now_jan4)
    assert cov["markets"]["A_SHARE"]["status"] == "PAUSED_CALENDAR_UNAVAILABLE"
    assert cov["markets"]["A_SHARE"]["calendar_covered"] is False
    assert cov["markets"]["BTC"]["latest_job"]["status"] == "COMPLETED"
    assert cov["markets"]["BTC"]["missing_or_incomplete_expected"] is False

    # 3. Next day (2027-01-05): Startup recovery recovers missed BTC 2027-01-04 while A_SHARE stays paused!
    wh.save_ohlcv(Market.BTC, "BTC/USDT", _make_btc_bars("2027-01-04"), Timeframe.D1)
    now_jan5 = pd.Timestamp("2027-01-05T08:00:00Z")
    coord_next = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: now_jan5)
    rec = coord_next.recover_on_startup(refresh=False, as_of=now_jan5, push_webhooks=False)
    assert "BTC" in rec.get("recovered_markets", [])
    assert "A_SHARE" not in rec.get("recovered_markets", [])

    # 4. Isolated shadow sync & daily report: BTC 2027-01-03 & 2027-01-04 recorded cleanly (100% coverage),
    # while A_SHARE honestly shows CALENDAR_UNKNOWN & denominator_known=False (NEVER fakes 100%)!
    shadow = ShadowObservationStore(tmp_path / "data_store" / "shadow_ledger.db")
    bid = make_batch_id(cfg.system.environment, cfg.framework.rule_version, cfg.config_hash())
    sync_res = shadow.sync_from_ledger_readonly(
        tmp_path / "data_store" / "ledger.db",
        environment=cfg.system.environment,
        active_rule_version=cfg.framework.rule_version,
        active_config_hash=cfg.config_hash(),
    )
    assert sync_res["synced_windows"] == 2  # BTC 2027-01-03 & BTC 2027-01-04

    rep = shadow.build_daily_report(
        enabled_markets=["A_SHARE", "BTC"],
        disabled_markets=["US_STOCK"],
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        batch_id=bid,
        observation_start_date="2027-01-03",
        as_of_utc="2027-01-05T08:00:00Z",
    )
    assert rep["markets"]["BTC"]["expected_windows"] == 2
    assert rep["markets"]["BTC"]["still_missing"] == 0
    assert rep["markets"]["BTC"]["final_coverage_rate_pct"] == pytest.approx(100.0)
    assert rep["markets"]["A_SHARE"]["denominator_known"] is False
    assert rep["markets"]["A_SHARE"]["on_time_rate_pct"] is None
    assert rep["markets"]["A_SHARE"]["calendar_unknown"] >= 1


def test_2027_cross_year_direct_scanner_and_a_share_only_request(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.markets[Market.A_SHARE].enabled = True
    cfg.markets[Market.BTC].enabled = True
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = False

    wh = DataWarehouse(tmp_path / "data_store")
    wh.save_ohlcv(Market.BTC, "BTC/USDT", _make_btc_bars("2027-01-03"), Timeframe.D1)
    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    now_jan4 = pd.Timestamp("2027-01-04T08:00:00Z")

    # Direct scanner call MUST isolate A_SHARE and still complete BTC
    out = scanner.scan_all(refresh=False, push_webhooks=False, as_of=now_jan4)
    assert out["market_coverage"]["A_SHARE"]["status"] == "PAUSED_CALENDAR_UNAVAILABLE"
    assert out["market_coverage"]["BTC"]["is_complete_coverage"] is True
    assert "BTC" in out["regimes"]
    assert "A_SHARE" not in out["regimes"]

    # Requesting ONLY A_SHARE returns clean paused response with 0 jobs created (never crashes!)
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: now_jan4)
    a_only = coord.run_scan(markets=[Market.A_SHARE], refresh=False, push_webhooks=False, as_of=now_jan4)
    assert a_only["job_ids"] == {}
    assert a_only["paused_calendar_markets"]["A_SHARE"]["status"] == "PAUSED_CALENDAR_UNAVAILABLE"
