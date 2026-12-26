"""End-to-end synthetic checks across the NYSE and continuous OKX session boundary."""

import pandas as pd
import pytest
from test_paper_e2e import _make_daily_bars, _worker

from quant_system.api.manual_live import candidates
from quant_system.core.models import Market, Timeframe
from quant_system.data.contract_catalog import (
    evaluate_close_boundaries,
    executable_signal,
    us_session_review,
)
from quant_system.live.market_clock import current_signal
from quant_system.live.worker import evaluate_calendar_scan_obligations

US = Market.US_STOCK
THURSDAY = "2026-12-24"
WEEKEND = pd.Timestamp("2026-12-26 06:00Z")


def _seed(tmp_path, *, fault=None, mixed=False):
    worker, _ = _worker(tmp_path, US)
    config = worker.cfg
    watch = config.markets[US].universe
    watch.etfs = ["SPY"]
    watch.watchlist = ["NVDA"]
    for code in ("SPY", "NVDA"):
        df = _make_daily_bars(280, end=THURSDAY, base_close=100 / 1.05, breakout=code == "NVDA")
        df.index = pd.date_range(end=THURSDAY, periods=len(df), name="timestamp")
        df["turnover"] = df.close * df.volume
        df["bar_source"] = "okx:swap"
        # This additional 24-hour candle does not advance the reference stock session.
        holiday = df.iloc[-1].copy()
        holiday["close"] = holiday["high"] = 5000.0
        df.loc[pd.Timestamp("2026-12-25")] = holiday
        if fault == "missing" and code == "NVDA" or fault == "benchmark" and code == "SPY":
            df = df.drop(index=pd.Timestamp(THURSDAY))
        if fault in {"proxy", "unknown"} and code == "NVDA":
            df.loc[pd.Timestamp(THURSDAY), "bar_source"] = (
                "yfinance:stock" if fault == "proxy" else "unverified"
            )
        worker.warehouse.save_ohlcv(US, code, df, Timeframe.D1)
    if mixed:
        config.markets[Market.BTC].enabled = True
        df = _make_daily_bars(280, end="2026-12-25", base_close=50000 / 1.05, breakout=True)
        df.index = pd.date_range(end="2026-12-25", periods=len(df), name="timestamp")
        df["turnover"] = df.close * df.volume
        df["bar_source"] = "okx:swap"
        worker.warehouse.save_ohlcv(Market.BTC, "BTC/USDT", df, Timeframe.D1)
    return worker


def scan(worker, when=WEEKEND):
    return worker.scan_coordinator.run_scan(
        trigger_type="SCHEDULED", as_of=when, refresh=False, lookback_days=260, push_webhooks=False
    )


def test_christmas_audit_does_not_overwrite_live_eligibility_or_contaminate_btc(tmp_path):
    worker = _seed(tmp_path, mixed=True)
    before = scan(worker, pd.Timestamp("2026-12-25 08:00Z"))
    initial = before["persisted_jobs"]["US_STOCK"]
    assert initial["status"] == "COMPLETED" and not initial["recovery_only"]
    assert any(s["approved"] and s["symbol"] == "NVDA" for s in before["entry_signals"])
    for _ in range(2):
        result = scan(worker)
        job = result["persisted_jobs"]["US_STOCK"]
        assert job["target_close_date"] == THURSDAY
        assert job["is_complete_coverage"] and job["status"] == "COMPLETED", (
            job["end_reason"],
            result["data_gaps"],
        )
        assert job["recovery_only"] and job["end_reason"] == "SESSION_REVIEW_ONLY"
        assert "US_STOCK" not in result["parity_snapshots"]
        audit = result["market_coverage"]["US_STOCK"]["contract_source_audit"]
        assert audit["review_only"] and audit["clock"]["clock_consistent"]
        assert not audit["execution_clock"]["clock_consistent"]
        assert audit["execution_clock"]["latest_okx_1dutc_bar_date"] == "2026-12-25"
        us = [s for s in result["entry_signals"] if s["market"] == "US_STOCK"]
        assert us and all(
            s["expired"] and not s["approved"] and s["block_code"] == "SESSION_REVIEW_ONLY" for s in us
        )
        assert not any(s["market"] == "US_STOCK" for s in candidates(worker.ledger))
        btc = result["persisted_jobs"]["BTC"]
        assert (
            btc["is_complete_coverage"]
            and not btc["recovery_only"]
            and btc["target_close_date"] == "2026-12-25"
        )
        assert any(s["market"] == "BTC" and s["approved"] for s in result["entry_signals"])
        assert not result["data_gaps"]
    assert job["recovery_attempts"] == 0 and job["session_reviews"] == 2
    coverage = evaluate_calendar_scan_obligations(
        worker.ledger, ["US_STOCK", "BTC"], now_utc=WEEKEND.to_pydatetime()
    )
    assert coverage["coverage_verified"] and not coverage["gaps"]
    assert not worker.ledger.list_oms_orders()


@pytest.mark.parametrize("fault", ["missing", "benchmark", "proxy", "unknown"])
def test_holiday_never_excuses_missing_or_unverified_bar(tmp_path, fault):
    worker = _seed(tmp_path, fault=fault)
    result = scan(worker)
    job = result["persisted_jobs"]["US_STOCK"]
    assert job["status"] == "DEGRADED" and not job["is_complete_coverage"]
    assert result["data_gaps"] and not any(s["approved"] for s in result["entry_signals"])
    assert evaluate_calendar_scan_obligations(
        worker.ledger, ["US_STOCK"], now_utc=WEEKEND.to_pydatetime()
    )["gaps"]


@pytest.mark.parametrize(
    "target,stamp,review,aligned",
    [
        ("2026-12-24", "2026-12-24 18:05Z", False, False),
        ("2026-12-24", "2026-12-25 00:00Z", False, True),
        ("2026-12-24", "2026-12-26 00:00Z", True, False),
        ("2026-12-24", "2026-12-28 16:00Z", True, False),
        ("2026-12-25", "2026-12-26 00:00Z", False, False),
        ("2026-12-23", "2026-12-25 05:00Z", False, False),
        ("2026-12-28", "2026-12-29 05:00Z", False, True),
        ("2026-07-02", "2026-07-02 21:00Z", False, False),
    ],
)
def test_exact_close_and_aligned_dates_required_even_for_previously_approved_signals(
    target, stamp, review, aligned, monkeypatch
):
    when = pd.Timestamp(stamp)

    class Clock(pd.Timestamp):
        @classmethod
        def now(cls, tz=None):
            return when.tz_convert(tz) if tz else when.tz_localize(None)

    monkeypatch.setattr(pd, "Timestamp", Clock)
    assert bool(us_session_review(target, when)) is review
    assert evaluate_close_boundaries(US, target, when)["clock_consistent"] is aligned
    if review:
        assert current_signal({"signal_date": target}, US, Timeframe.D1)
    assert executable_signal({"signal_date": target}, US, Timeframe.D1) is aligned


@pytest.mark.parametrize(
    "last_minutes,delay", [(None, 60), (5, 55), (59, 3), (100, 3), (60 * 24, 3), (-60, 60)]
)
def test_restart_keeps_scan_cadence_and_coalesces_only_current_window(tmp_path, last_minutes, delay):
    from quant_system.live.worker import first_scan_after_restart

    worker = _seed(tmp_path)
    if last_minutes is not None:
        started = (WEEKEND - pd.Timedelta(minutes=last_minutes)).isoformat()
        worker.ledger.record_worker_job_run(
            run_id="earlier",
            job_name="live_scan",
            trigger_source="SCHEDULED",
            started_at_utc=started,
            finished_at_utc=started,
            status="DEGRADED",
        )
    now = WEEKEND.to_pydatetime()
    assert first_scan_after_restart(worker.ledger, 60, now) == now + pd.Timedelta(minutes=delay)
    job = worker.register_scheduled_jobs().get_job("live_scan")
    assert job.max_instances == 1 and job.coalesce and job.misfire_grace_time == 120
    assert not worker.ledger.list_oms_orders()


def test_scheduled_audit_can_clear_a_real_gap_without_resetting_exhausted_recovery(tmp_path):
    worker = _seed(tmp_path)
    when = pd.Timestamp("2026-12-25 08:00Z")
    result = scan(worker, when)
    first = result["persisted_jobs"]["US_STOCK"]
    assert first["is_complete_coverage"] and first["status"] == "COMPLETED"
    for attempt in range(3):
        stamp = (WEEKEND - pd.Timedelta(minutes=10 - attempt)).strftime("%Y-%m-%dT%H:%M:%SZ")
        claim = worker.ledger.claim_scan_job(
            market="US_STOCK",
            target_close_date=THURSDAY,
            scheduled_at=stamp,
            rule_version=worker.cfg.framework.rule_version,
            config_hash=worker.cfg.config_hash(),
            trigger_type="RECOVERY",
            lease_owner="old-worker",
            now_iso=stamp,
            lease_ttl_seconds=60,
            recovery_only=True,
            allow_rerun_completed=True,
            max_retries=3,
            universe_known=True,
            universe_symbols=["SPY", "NVDA"],
        )
        worker.ledger.commit_scan_attempt(
            job_id=claim["job_id"],
            attempt_id=claim["attempt_id"],
            lease_token=claim["lease_token"],
            now_iso=stamp,
            status="DEGRADED",
            is_complete_coverage=False,
            end_reason="CONTRACT_CLOCK_UNALIGNED:NON_TRADING_DAY_DIVERGENCE_XNYS_VS_24X7_SWAP",
            universe_known=True,
            universe_symbols=["SPY", "NVDA"],
            symbol_results=[
                {"symbol": s, "status": "STALE_DATA", "bar_count": 260, "last_bar_date": "2026-12-25"}
                for s in ("SPY", "NVDA")
            ],
            summary={},
        )
    assert evaluate_calendar_scan_obligations(
        worker.ledger, ["US_STOCK"], now_utc=WEEKEND.to_pydatetime()
    )["gaps"]
    assert worker.ledger.list_scan_jobs(market="US_STOCK", limit=1)[0]["recovery_attempts"] == 3
    current = scan(worker)
    job = current["persisted_jobs"]["US_STOCK"]
    assert job["recovery_attempts"] == 3 and job["session_reviews"] == 1
    assert job["status"] == "COMPLETED" and job["is_complete_coverage"] and job["recovery_only"]
    assert not evaluate_calendar_scan_obligations(
        worker.ledger, ["US_STOCK"], now_utc=WEEKEND.to_pydatetime()
    )["gaps"]
    assert not any(s["approved"] for s in current["entry_signals"])
    assert not worker.ledger.list_oms_orders() and not list(candidates(worker.ledger))
