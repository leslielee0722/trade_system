"""Comprehensive M1 (T01, T02, T03) fault-injection, recovery, parity & legacy audit tests.

Covers all acceptance criteria from docs/development_roadmap.md Section 3:
- T01: Schema v5->v6 additive migration & rollback compatibility, 09:37 clock-controlled interruption,
  all 6 injected per-symbol outcomes (timeout, warmup, suspended, stale, storage error, no-signal),
  unknown denominator when universe fails to load, 14-IPO warmup isolation, read-only job/coverage APIs.
- T02: Startup recovery (never started, mid-download, pre-rank, post-signal, double restart),
  dual-process lease exclusivity, stale-worker fencing token rejection, max-retries EXHAUSTED,
  zero-order recovery boundary, bit-exact parity vs uninterrupted scan, and release drain handoff.
- T03: BTC legacy stop-loss economics & post-close false-alarm audit, conflicting UI liquidation notice
  kept as PENDING_VERIFICATION ("待核实"), NVDA separate protection vs exit completion + dual MA20/MA30
  recomputation, pending_exit preservation across migration, and append-only ledger_adjustments.
"""

from __future__ import annotations

from pathlib import Path
import sqlite3
from unittest.mock import Mock

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
import yaml

from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.data.a_share_universe import AShareUniverseManager
from quant_system.data.store import DataWarehouse
from quant_system.execution.legacy_audit import (
    ExitClassification,
    audit_btc_legacy_position,
    audit_nvda_legacy_position,
    render_legacy_audit_markdown,
)
from quant_system.live.ledger import (
    PortfolioLedger,
    SCHEMA_VERSION,
    ScanDrainActiveError,
    ScanLeaseBusyError,
    ScanLeaseLostError,
)
from quant_system.live.scan_jobs import ScanJobCoordinator
from quant_system.live.scanner import (
    LiveSignalScanner,
    SCAN_STATUS_DOWNLOAD_TIMEOUT,
    SCAN_STATUS_NO_SIGNAL,
    SCAN_STATUS_SIGNAL_APPROVED,
    SCAN_STATUS_SIGNAL_EXPIRED,
    SCAN_STATUS_STALE_DATA,
    SCAN_STATUS_STORAGE_ERROR,
    SCAN_STATUS_SUSPENDED,
    SCAN_STATUS_WARMUP_INSUFFICIENT,
)


def _bars(n: int = 260, end: str = "2026-12-22", base: float = 100.0, breakout: bool = False, suspended_last: bool = False) -> pd.DataFrame:
    dates = pd.bdate_range(end=end, periods=n)
    if breakout:
        early = np.linspace(base * 0.65, base * 0.85, max(10, n - 80)) + np.sin(np.linspace(0, 20, max(10, n - 80))) * (base * 0.06)
        trend = np.linspace(base * 0.86, base * 0.99, 54)
        squeeze = np.full(25, base * 0.995) + np.sin(np.linspace(0, 4, 25)) * (base * 0.0008)
        close = np.concatenate([early, trend, squeeze, np.array([base * 1.06])])[-n:]
    else:
        close = np.linspace(base * 0.85, base, n)
    vol = np.full(n, 2_000_000.0)
    df = pd.DataFrame(
        {
            "open": close * 0.998,
            "high": close * 1.005,
            "low": close * 0.994,
            "close": close,
            "volume": vol,
            "turnover": close * vol,
        },
        index=pd.DatetimeIndex(dates, name="timestamp"),
    )
    if breakout:
        df.iloc[-1, df.columns.get_loc("open")] = base * 0.995
        df.iloc[-1, df.columns.get_loc("low")] = base * 0.992
        df.iloc[-1, df.columns.get_loc("high")] = base * 1.062
        df.iloc[-1, df.columns.get_loc("close")] = base * 1.060
        df.iloc[-1, df.columns.get_loc("volume")] = 4_500_000.0
    if suspended_last:
        df.iloc[-1, df.columns.get_loc("volume")] = 0.0
        df.iloc[-1, df.columns.get_loc("open")] = 0.0
    return df


def _make_cfg(
    tmp_path: Path,
    *,
    a_share: bool = True,
    us_stock: bool = True,
    commodity: bool = False,
    btc: bool = False,
    dynamic_a: bool = False,
):
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = a_share
    cfg.markets[Market.US_STOCK].enabled = us_stock
    if Market.COMMODITY in cfg.markets:
        cfg.markets[Market.COMMODITY].enabled = commodity
    cfg.markets[Market.BTC].enabled = btc
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = dynamic_a
    cfg.markets[Market.A_SHARE].universe.etfs = ["510300.SH"]
    cfg.markets[Market.A_SHARE].universe.watchlist = ["600519.SH"]
    cfg.markets[Market.US_STOCK].universe.etfs = ["SPY"]
    cfg.markets[Market.US_STOCK].universe.watchlist = ["NVDA", "MSFT", "AAPL"]
    return cfg


def test_t01_schema_v5_upgrade_preserves_legacy_rows_and_pending_exit(tmp_path: Path) -> None:
    """Upgrading a v5 ledger copy to v6 keeps all existing positions/pending_exit/orders intact & rollback-readable."""
    cfg = _make_cfg(tmp_path, a_share=False, us_stock=True, btc=True)
    db_path = tmp_path / "ledger.db"
    # Seed a v5-like legacy database (when US_STOCK short was allowed) without v6 tables
    legacy_cfg = _make_cfg(tmp_path, a_share=False, us_stock=True, btc=True)
    legacy_cfg.markets[Market.US_STOCK].allow_short = True
    ledger1 = PortfolioLedger(db_path, legacy_cfg)
    pos = ledger1.open_manual_position(Market.US_STOCK, "NVDA", Direction.SHORT, 138.8862, 0.78, 157.26)
    ledger1.flag_exit(pos["position_id"], "旧版 MA20 收盘离场 · 2026-12-18")
    with sqlite3.connect(db_path) as conn:
        conn.execute("DROP TABLE scan_jobs")
        conn.execute("DROP TABLE scan_attempts")
        conn.execute("DROP TABLE scan_symbol_results")
        conn.execute("DROP TABLE ledger_adjustments")
        conn.execute("UPDATE app_kv SET value_json = '{\"version\": 5}' WHERE key = 'schema_version'")
        before = conn.execute(
            "SELECT position_id, status, quantity, current_stop_price, pending_exit FROM positions ORDER BY position_id"
        ).fetchall()

    # Re-open with v6 ledger -> additive migration runs automatically
    ledger2 = PortfolioLedger(db_path, cfg)
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        after = conn.execute(
            "SELECT position_id, status, quantity, current_stop_price, pending_exit FROM positions ORDER BY position_id"
        ).fetchall()
        ver = conn.execute("SELECT value_json FROM app_kv WHERE key = 'schema_version'").fetchone()[0]
    assert before == after
    assert after[0][4] == "旧版 MA20 收盘离场 · 2026-12-18"
    assert str(SCHEMA_VERSION) in ver
    assert ledger2.list_scan_jobs() == []


class _OfflineNoopProvider:
    def fetch_ohlcv(self, symbol: str, start, end, timeframe: Timeframe) -> pd.DataFrame:
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume", "turnover"])


def test_t01_all_six_injected_outcomes_and_unknown_universe_denominator(tmp_path: Path) -> None:
    """Inject timeout, warmup-insufficient, suspended, stale, storage-error & no-signal; verify exact 1-to-1 classification."""
    cfg = _make_cfg(tmp_path, a_share=True, us_stock=True, btc=False, dynamic_a=True)
    wh = DataWarehouse(
        cfg.system.data_dir,
        providers={Market.A_SHARE: _OfflineNoopProvider(), Market.US_STOCK: _OfflineNoopProvider()},
    )
    clock_now = pd.Timestamp("2026-12-23T01:37:00Z")  # 09:37 CST (latest completed close = 2026-12-22 for both)

    # Seed US_STOCK: SPY fresh (NO_SIGNAL), NVDA fresh breakout, MSFT stale, AAPL download timeout
    wh.save_ohlcv(Market.US_STOCK, "SPY", _bars(260, end="2026-12-22", base=500.0), Timeframe.D1)
    wh.save_ohlcv(Market.US_STOCK, "NVDA", _bars(260, end="2026-12-22", base=140.0, breakout=True), Timeframe.D1)
    wh.save_ohlcv(Market.US_STOCK, "MSFT", _bars(260, end="2026-12-18", base=420.0), Timeframe.D1)  # stale!
    # Intercept load_ohlcv for AAPL to inject TimeoutError
    orig_load = wh.load_ohlcv

    def flaky_load(market, symbol, *args, **kwargs):
        if market == Market.US_STOCK and symbol == "AAPL":
            raise TimeoutError("simulated upstream timeout at 09:37")
        return orig_load(market, symbol, *args, **kwargs)

    wh.load_ohlcv = flaky_load  # type: ignore[method-assign]

    # Seed A_SHARE with benchmark + core + dynamic universe covering ALL outcomes + 14 IPO warmup stocks
    wh.save_ohlcv(Market.A_SHARE, "000300.SH", _bars(260, end="2026-12-22", base=4000.0), Timeframe.D1)
    wh.save_ohlcv(Market.A_SHARE, "510300.SH", _bars(260, end="2026-12-22", base=4.0), Timeframe.D1)
    wh.save_ohlcv(Market.A_SHARE, "600519.SH", _bars(260, end="2026-12-22", base=1500.0), Timeframe.D1)

    dyn_rows = []
    # 14 newly listed IPOs with 11..50 bars (< 60-bar MA60 warmup in v3.1, reproducing release_eb85e49!)
    for idx in range(14):
        sym = f"301{idx:03d}.SZ"
        wh.save_ohlcv(Market.A_SHARE, sym, _bars(11 + idx * 3, end="2026-12-22", base=25.0), Timeframe.D1)
        dyn_rows.append({"symbol": sym, "name": f"次新股{idx}"})
    # 1 suspended stock
    wh.save_ohlcv(Market.A_SHARE, "000100.SZ", _bars(260, end="2026-12-22", base=10.0, suspended_last=True), Timeframe.D1)
    dyn_rows.append({"symbol": "000100.SZ", "name": "停牌测试"})
    # 1 stale stock
    wh.save_ohlcv(Market.A_SHARE, "000101.SZ", _bars(260, end="2026-12-18", base=12.0), Timeframe.D1)
    dyn_rows.append({"symbol": "000101.SZ", "name": "过期测试"})
    # 1 corrupted parquet (storage error)
    corrupt_path = wh._parquet_path(Market.A_SHARE, "000102.SZ", Timeframe.D1)
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_bytes(b"NOT_A_VALID_PARQUET")
    dyn_rows.append({"symbol": "000102.SZ", "name": "损坏文件"})
    # 1 missing dynamic file (download timeout / missing)
    dyn_rows.append({"symbol": "000103.SZ", "name": "缺失文件"})
    # 1 genuine clean no-signal stock
    wh.save_ohlcv(Market.A_SHARE, "000104.SZ", _bars(260, end="2026-12-22", base=18.0), Timeframe.D1)
    dyn_rows.append({"symbol": "000104.SZ", "name": "正常无信号"})

    mgr = AShareUniverseManager(cfg, wh)
    pd.DataFrame(dyn_rows).to_parquet(mgr.universe_path, index=False)

    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: clock_now)

    res = coord.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False)
    a_job = ledger.get_scan_job(res["job_ids"]["A_SHARE"])
    us_job = ledger.get_scan_job(res["job_ids"]["US_STOCK"])

    # Invariant: EVERY candidate has exact 1 classification & sum == frozen universe_count!
    assert a_job["universe_known"] is True
    assert a_job["universe_count"] == 2 + len(dyn_rows)  # 2 core + 19 dynamic = 21
    assert a_job["classified_total"] == a_job["universe_count"]
    assert sum(a_job["status_counts"].values()) == a_job["universe_count"]
    assert a_job["status_counts"][SCAN_STATUS_WARMUP_INSUFFICIENT] == 14
    assert a_job["status_counts"][SCAN_STATUS_SUSPENDED] == 1
    assert a_job["status_counts"][SCAN_STATUS_STALE_DATA] == 1
    assert a_job["status_counts"][SCAN_STATUS_STORAGE_ERROR] == 1
    assert a_job["status_counts"][SCAN_STATUS_DOWNLOAD_TIMEOUT] == 1
    assert a_job["status_counts"][SCAN_STATUS_NO_SIGNAL] == 3  # 510300, 600519, 000104
    assert a_job["is_complete_coverage"] is False  # 3 real faults (stale, storage, timeout)

    assert us_job["universe_known"] is True
    assert us_job["universe_count"] == 4
    assert us_job["classified_total"] == 4
    assert us_job["status_counts"][SCAN_STATUS_DOWNLOAD_TIMEOUT] == 1  # AAPL
    assert us_job["status_counts"][SCAN_STATUS_STALE_DATA] == 1        # MSFT
    assert us_job["status_counts"][SCAN_STATUS_NO_SIGNAL] == 1         # SPY
    assert us_job["status_counts"][SCAN_STATUS_SIGNAL_APPROVED] == 1   # NVDA

    # Now remove universe.parquet -> denominator MUST be unknown and NEVER claim full coverage!
    mgr.universe_path.unlink()
    clock_next = pd.Timestamp("2026-12-24T01:37:00Z")
    coord2 = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: clock_next)
    res_unknown = coord2.run_scan(trigger_type="MANUAL", markets=[Market.A_SHARE], refresh=False, push_webhooks=False)
    unk_job = ledger.get_scan_job(res_unknown["job_ids"]["A_SHARE"])
    assert unk_job["universe_known"] is False
    assert unk_job["universe_count"] is None
    assert unk_job["is_complete_coverage"] is False
    assert unk_job["end_reason"] == "UNIVERSE_LOAD_FAILED"


def test_t02_0937_interruption_recovery_parity_lease_fencing_and_zero_orders(tmp_path: Path) -> None:
    """Replay 09:37 interruption, dual-process race, stale-worker fencing, double restart & exact parity vs clean scan."""
    t_0937 = pd.Timestamp("2026-12-23T01:37:00Z")
    t_0943 = pd.Timestamp("2026-12-23T01:43:00Z")  # after 5-min lease expires

    def _seed_market(root: Path):
        cfg = _make_cfg(root, a_share=False, us_stock=True, btc=False)
        wh = DataWarehouse(cfg.system.data_dir)
        wh.save_ohlcv(Market.US_STOCK, "SPY", _bars(260, end="2026-12-22", base=500.0), Timeframe.D1)
        wh.save_ohlcv(Market.US_STOCK, "NVDA", _bars(260, end="2026-12-22", base=140.0, breakout=True), Timeframe.D1)
        wh.save_ohlcv(Market.US_STOCK, "MSFT", _bars(260, end="2026-12-22", base=420.0, breakout=True), Timeframe.D1)
        wh.save_ohlcv(Market.US_STOCK, "AAPL", _bars(260, end="2026-12-22", base=230.0), Timeframe.D1)
        return cfg, wh

    # 1. Clean uninterrupted reference run
    cfg_ref, wh_ref = _seed_market(tmp_path / "clean")
    ledger_ref = PortfolioLedger(tmp_path / "clean" / "ledger.db", cfg_ref)
    coord_ref = ScanJobCoordinator(cfg_ref, wh_ref, ledger_ref, LiveSignalScanner(cfg_ref, wh_ref, ledger_ref), clock=lambda: t_0937)
    clean_res = coord_ref.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False)
    clean_order = [(s["symbol"], s["rank_index"], s["conviction_score"]) for s in clean_res["entry_signals"]]
    assert len(clean_order) == 2

    # 2. Interrupted run at 09:37: Worker A claims lease and crashes (container switch!)
    cfg, wh = _seed_market(tmp_path / "interrupted")
    ledger = PortfolioLedger(tmp_path / "interrupted" / "ledger.db", cfg)
    claim_a = ledger.claim_scan_job(
        market="US_STOCK",
        target_close_date="2026-12-22",
        scheduled_at="2026-12-23T01:37:00Z",
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        trigger_type="SCHEDULED",
        lease_owner="worker-old:1001",
        now_iso="2026-12-23T01:37:00Z",
        lease_ttl_seconds=300,
        universe_known=True,
        universe_symbols=["SPY", "NVDA", "MSFT", "AAPL"],
    )
    assert claim_a is not None

    # 2a. Concurrent Worker B before lease expiry is blocked (dual-process race / double-click!)
    with pytest.raises(ScanLeaseBusyError):
        ledger.claim_scan_job(
            market="US_STOCK",
            target_close_date="2026-12-22",
            scheduled_at="2026-12-23T01:38:00Z",
            rule_version=cfg.framework.rule_version,
            config_hash=cfg.config_hash(),
            trigger_type="MANUAL",
            lease_owner="worker-new:2002",
            now_iso="2026-12-23T01:38:00Z",
            lease_ttl_seconds=300,
        )

    # 2b. Restart after lease expiry -> unfinished job is visible, startup recovery reclaims & completes with ZERO orders!
    ledger_restarted = PortfolioLedger(tmp_path / "interrupted" / "ledger.db", cfg)
    cov_before = ledger_restarted.get_scan_coverage_summary({"US_STOCK": "2026-12-22"})
    assert cov_before["markets"]["US_STOCK"]["missing_or_incomplete_expected"] is True
    assert len(cov_before["markets"]["US_STOCK"]["unfinished_jobs"]) == 1

    coord_new = ScanJobCoordinator(
        cfg, wh, ledger_restarted, LiveSignalScanner(cfg, wh, ledger_restarted), clock=lambda: t_0943, worker_id="worker-new:2002"
    )
    rec1 = coord_new.recover_on_startup(refresh=False, push_webhooks=False)
    assert rec1["status"] == "RECOVERED"
    assert rec1["recovered_markets"] == ["US_STOCK"]
    assert rec1["approved_orders"] == 0  # HARD GUARANTEE: recovery produces ZERO executable orders!
    rec_signals = rec1["scan_result"]["entry_signals"]
    assert all(not s["approved"] and s["expired"] for s in rec_signals)
    # Exact symbol & rank parity with uninterrupted run!
    assert [(s["symbol"], s["rank_index"], s["conviction_score"]) for s in rec_signals] == clean_order

    job_after = ledger_restarted.get_scan_job(claim_a["job_id"])
    assert job_after["status"] == "COMPLETED"
    assert job_after["is_complete_coverage"] is True
    assert job_after["attempt_count"] == 2
    assert job_after["status_counts"][SCAN_STATUS_SIGNAL_EXPIRED] == 2
    assert any(a["status"] == "INTERRUPTED" for a in job_after["attempts"])

    # 2c. Old stalled Worker A wakes up and tries to heartbeat or commit -> MUST be fenced out!
    with pytest.raises(ScanLeaseLostError):
        ledger_restarted.heartbeat_scan_attempt(
            job_id=claim_a["job_id"],
            attempt_id=claim_a["attempt_id"],
            lease_token=claim_a["lease_token"],
            now_iso="2026-12-23T01:44:00Z",
        )
    with pytest.raises(ScanLeaseLostError):
        ledger_restarted.commit_scan_attempt(
            job_id=claim_a["job_id"],
            attempt_id=claim_a["attempt_id"],
            lease_token=claim_a["lease_token"],
            now_iso="2026-12-23T01:44:00Z",
            status="COMPLETED",
            end_reason="STALE_WRITE",
            universe_known=True,
            universe_symbols=["SPY", "NVDA", "MSFT", "AAPL"],
            symbol_results=[],
            is_complete_coverage=True,
            summary={},
        )

    # 2d. Second consecutive restart -> idempotent NO_RECOVERY_NEEDED, zero duplicate runs!
    rec2 = coord_new.recover_on_startup(refresh=False, push_webhooks=False)
    assert rec2["status"] == "NO_RECOVERY_NEEDED"
    assert ledger_restarted.get_scan_job(claim_a["job_id"])["attempt_count"] == 2


def test_t02_release_drain_blocks_new_claims_and_max_retries_exhausts(tmp_path: Path) -> None:
    """Verify release drain halts new claims, marks in-flight interrupted, and retry limit sets EXHAUSTED."""
    cfg = _make_cfg(tmp_path, a_share=False, us_stock=True, btc=False)
    wh = DataWarehouse(cfg.system.data_dir)
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    now_ts = pd.Timestamp("2026-12-23T01:37:00Z")
    coord = ScanJobCoordinator(cfg, wh, ledger, LiveSignalScanner(cfg, wh, ledger), clock=lambda: now_ts, max_retries=2)

    # Simulate in-flight scan job during release switch
    claim = ledger.claim_scan_job(
        market="US_STOCK",
        target_close_date="2026-12-22",
        scheduled_at="2026-12-23T01:37:00Z",
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        trigger_type="SCHEDULED",
        lease_owner="worker-1",
        now_iso="2026-12-23T01:37:00Z",
    )
    assert claim is not None

    drain_res = coord.start_release_drain(reason="RELEASE_TEST", wait_seconds=0.0)
    assert drain_res["status"] == "DRAINED_WITH_INTERRUPT"
    assert len(drain_res["interrupted"]) == 1
    assert ledger.get_scan_job(claim["job_id"])["status"] == "INTERRUPTED"

    # During drain, claiming a new scan MUST fail cleanly
    with pytest.raises(ScanDrainActiveError):
        coord.run_scan(trigger_type="MANUAL", refresh=False)

    # Clear drain and force persistent missing data until retries exhausted
    coord.finish_release_drain()
    wh.load_ohlcv = Mock(side_effect=TimeoutError("persistent outage"))  # type: ignore[method-assign]
    r1 = coord.recover_on_startup(refresh=False)
    assert r1["status"] == "RECOVERED"  # recovery attempt #1 -> DEGRADED due to timeout
    r2 = coord.recover_on_startup(refresh=False)
    assert r2["status"] == "RECOVERED"  # recovery attempt #2 -> reaches max_retries=2 recovery budget
    r3 = coord.recover_on_startup(refresh=False)
    assert r3["status"] == "NO_RECOVERY_NEEDED"
    assert r3["exhausted_markets"] == ["US_STOCK"]
    assert any(a["alert_type"] == "SCAN_RECOVERY_EXHAUSTED" for a in ledger.list_alerts(limit=10))


def test_t01_read_only_api_endpoints(tmp_path: Path, monkeypatch) -> None:
    """Verify /api/scan/jobs, /api/scan/jobs/{id}, /api/scan/coverage, and /api/audit/legacy-positions."""
    for key in ("DASHBOARD_USER", "DASHBOARD_PASSWORD", "REQUIRE_DASHBOARD_AUTH"):
        monkeypatch.delenv(key, raising=False)
    cfg = _make_cfg(tmp_path, a_share=False, us_stock=True, btc=False)
    wh = DataWarehouse(cfg.system.data_dir)
    wh.save_ohlcv(Market.US_STOCK, "SPY", _bars(260, end="2026-12-22", base=500.0), Timeframe.D1)
    wh.save_ohlcv(Market.US_STOCK, "NVDA", _bars(260, end="2026-12-22", base=140.0), Timeframe.D1)
    wh.save_ohlcv(Market.US_STOCK, "MSFT", _bars(260, end="2026-12-22", base=420.0), Timeframe.D1)
    wh.save_ohlcv(Market.US_STOCK, "AAPL", _bars(260, end="2026-12-22", base=230.0), Timeframe.D1)

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    app = create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env")
    client = TestClient(app)

    r_scan = client.post("/api/scan", json={"refresh": False, "push_webhooks": False})
    assert r_scan.status_code == 200
    job_id = r_scan.json()["job_ids"]["US_STOCK"]

    r_jobs = client.get("/api/scan/jobs?market=US_STOCK")
    assert r_jobs.status_code == 200
    assert r_jobs.json()["jobs"][0]["job_id"] == job_id

    r_detail = client.get(f"/api/scan/jobs/{job_id}?include_symbols=true")
    assert r_detail.status_code == 200
    body = r_detail.json()
    assert body["universe_known"] is True
    assert body["universe_count"] == 4
    assert len(body["symbol_results"]) == 4

    r_cov = client.get("/api/scan/coverage")
    assert r_cov.status_code == 200
    assert "US_STOCK" in r_cov.json()["markets"]

    r_aud = client.get("/api/audit/legacy-positions")
    assert r_aud.status_code == 200
    assert "positions" in r_aud.json()


def test_t03_legacy_btc_and_nvda_readonly_audit_and_append_only_adjustments(tmp_path: Path) -> None:
    """Verify exact BTC PnL/false-alarm/conflict audit, NVDA MA20 vs MA30 & protection separation, and append-only adjustments."""
    cfg = _make_cfg(tmp_path, a_share=False, us_stock=True, btc=True)
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)

    # Reconstruct exact BTC legacy facts from audit_20261222_ba7350c
    btc_pos = {
        "position_id": "pos_btc_legacy",
        "market": "BTC",
        "symbol": "BTC/USDT",
        "direction": "SHORT",
        "quantity": 0.0054,
        "avg_entry_price": 44046.2185,
        "current_stop_price": 46692.66,
        "status": "CLOSED",
        "exit_time": "2026-12-19T16:02:33Z",  # 2026-12-20 00:02:33 CST
        "exit_price": 47199.90,
        "exit_reason": "MANUAL_CLOSE",
        "realized_pnl": -17.02988,
    }
    btc_oms = [
        {
            "cl_ord_id": "QS_BTC_01",
            "exchange_ord_id": "31234567890",
            "mirror_position_id": "pos_btc_legacy",
            "inst_id": "BTC-USDT-SWAP",
            "simulated": 1,
            "created_at": "2026-12-18T13:57:18Z",
        }
    ]
    btc_alerts = [
        {"alert_id": "a1", "symbol": "BTC/USDT", "alert_type": "RECONCILE_MISMATCH", "created_at": "2026-12-19T02:20:58Z", "title": "对账差异"},
        {"alert_id": "a2", "symbol": "BTC/USDT", "alert_type": "STOP_BREACH", "created_at": "2026-12-19T04:20:00Z", "title": "止损警报1"},
        {"alert_id": "a3", "symbol": "BTC/USDT", "alert_type": "STOP_BREACH", "created_at": "2026-12-19T11:04:00Z", "title": "止损警报2"},
    ]
    ex_close_ms = int(pd.Timestamp("2026-12-19T01:29:17Z").timestamp() * 1000)  # 09:29:17 CST
    ex_open_ms = int(pd.Timestamp("2026-12-18T13:57:18Z").timestamp() * 1000)
    btc_audit = audit_btc_legacy_position(
        position=btc_pos,
        oms_orders=btc_oms,
        alerts=btc_alerts,
        fills=[{"instId": "BTC-USDT-SWAP", "ordId": "31234567899", "category": "normal", "clOrdId": ""}],
        algo_history=[{"instId": "BTC-USDT-SWAP", "algoId": "alg_btc_sl", "state": "effective", "actualSide": "sl", "actualSz": "0.54"}],
        pos_history=[
            {
                "instId": "BTC-USDT-SWAP",
                "posId": "pos_ex_btc_1",
                "direction": "short",
                "type": "2",
                "cTime": str(ex_open_ms),
                "uTime": str(ex_close_ms),
                "openAvgPx": "44046.2185",
                "closeAvgPx": "46698.22",
                "pnl": "-14.320808",
                "fee": "-0.245009984",
                "fundingFee": "0.04919805",
                "liqPenalty": "0",
                "realizedPnl": "-14.516619934",
            }
        ],
        external_liquidation_notice={"detail": "用户界面曾见强平提示，尚无对应 posId/ordId", "evidence_ref": "user_ui_report"},
    )
    assert btc_audit["classification"] == ExitClassification.PROTECTION_STOP_LOSS.value
    assert btc_audit["economics"]["exchange_net_pnl_usdt"] == pytest.approx(-14.516619934, abs=1e-7)
    assert btc_audit["economics"]["ledger_minus_exchange_usdt"] == pytest.approx(-2.513260066, abs=1e-6)
    assert btc_audit["post_close_window"]["post_close_alerts_count"] == 3
    assert btc_audit["post_close_window"]["delay_minutes"] == pytest.approx(873.27, abs=0.2)
    # Conflicting external liquidation notice MUST stay as "待核实" and block release!
    assert btc_audit["unmatched_evidence"][0]["status"] == "待核实"
    assert btc_audit["blocks_release"] is True

    # Append-only adjustment does not overwrite original position
    adj = ledger.record_ledger_adjustment(
        position_id="pos_btc_legacy",
        market="BTC",
        symbol="BTC/USDT",
        adjustment_type="RECONCILE_PNL_DIFF",
        currency="USDT",
        delta_amount=2.51326,
        reason="BTC 交易所止损净损益 (-14.51662) 与本地手工结清 (-17.02988) 差额待核实",
        evidence_ref="okx_demo:positions-history:pos_ex_btc_1",
    )
    assert adj["status"] == "PENDING_VERIFICATION"
    assert len(ledger.list_ledger_adjustments("pos_btc_legacy")) == 1

    # Reconstruct exact NVDA legacy short facts (MA20=139.31 vs MA30=147.63, close=141.22 -> diverge!)
    nvda_closes = np.concatenate([np.full(20, 165.0), np.full(19, 139.21), np.array([141.22])])
    nvda_df = pd.DataFrame(
        {"open": nvda_closes, "high": nvda_closes * 1.01, "low": nvda_closes * 0.99, "close": nvda_closes, "volume": 1e6},
        index=pd.bdate_range(end="2026-12-18", periods=len(nvda_closes)),
    )
    nvda_pos = {
        "position_id": "pos_nvda_legacy",
        "market": "US_STOCK",
        "symbol": "NVDA",
        "direction": "SHORT",
        "quantity": 0.78,
        "avg_entry_price": 138.8862,
        "current_stop_price": 157.26,
        "status": "OPEN",
        "entry_time": "2026-12-18T19:20:57Z",
        "pending_exit": "MA20 收盘离场 · 2026-12-18",
    }
    nvda_audit = audit_nvda_legacy_position(
        position=nvda_pos,
        oms_orders=[{"cl_ord_id": "QS_NVDA_01", "exchange_ord_id": "419830562424", "mirror_position_id": "pos_nvda_legacy", "inst_id": "NVDA-USDT-SWAP", "simulated": 1, "created_at": "2026-12-18T19:20:57Z"}],
        alerts=[],
        open_exchange_positions=[{"inst_id": "NVDA-USDT-SWAP", "direction": "SHORT", "pos_side": "net", "mgn_mode": "cross", "contracts": "0.78", "mark_price": 141.22}],
        pending_algo_orders=[{"instId": "NVDA-USDT-SWAP", "algoId": "alg_nvda_oco", "state": "live", "side": "buy", "posSide": "net", "tdMode": "cross", "reduceOnly": "true", "ordType": "oco", "sz": "0.78", "slTriggerPx": "157.26"}],
        daily_bars=nvda_df,
    )
    assert nvda_audit["protection_verified"] is True
    assert nvda_audit["protected_contracts"] == pytest.approx(0.78)
    assert nvda_audit["exit_completed"] is False  # Protection OK != Exit Completed!
    assert nvda_audit["pending_exit_preserved"] == "MA20 收盘离场 · 2026-12-18"
    assert nvda_audit["rule_comparison"]["old_rule_exit_triggered"] is True
    assert nvda_audit["rule_comparison"]["new_rule_exit_triggered"] is False
    assert nvda_audit["rule_comparison"]["rules_diverge"] is True
    assert nvda_audit["blocks_release"] is True

    md = render_legacy_audit_markdown(
        {
            "audited_at_utc": "2026-12-23T02:00:00Z",
            "environment": "demo",
            "rule_version": "v2.8-execution",
            "blocks_release": True,
            "positions": [btc_audit, nvda_audit],
        }
    )
    assert "待核实" in md
    assert "PROTECTION_STOP_LOSS" in md
    assert "旧 MA20" in md and "新 MA30" in md
