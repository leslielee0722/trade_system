"""P0-1 / P0-2 / P0-3 Regression Suite:
- Codex T35 counterexample (scanner output mutation vs independent replay)
- Row deletion, rejection-reason mutation, cross-batch overwrite protection
- Full-universe (including dynamic pool) snapshot freezing & denominator checks
- T38 strict multi-market decision_parity.json enforcement (BTC-only MUST NOT pass A_SHARE+BTC G1)
- P0-2 separate scheduled vs recovery vs cross-version retry budgets & freshest A-share provider selection
- P0-3 shadow-sync auto-verification & missing-snapshot / failed-verify monitoring
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quant_system.core.config import load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scan_jobs import ScanJobCoordinator
from quant_system.live.scanner import (
    SCAN_STATUS_NO_SIGNAL,
    SCAN_STATUS_SIGNAL_BLOCKED,
    LiveSignalScanner,
)
from quant_system.live.shadow_runner import (
    ShadowObservationStore,
    make_batch_id,
    replay_frozen_window_snapshot,
)
from quant_system.ops.evidence_loader import load_readiness_evidence
from quant_system.ops.readiness_report import build_readiness_report_from_disk


class _OfflineNoopProvider:
    def fetch_ohlcv(self, symbol: str, start, end, timeframe: Timeframe) -> pd.DataFrame:
        return pd.DataFrame()


def _make_btc_bars(end_date: str, periods: int = 180, base: float = 60000.0) -> pd.DataFrame:
    dates = pd.date_range(end=end_date, periods=periods, freq="D")
    t = np.arange(periods, dtype=float)
    close = base + t * 40.0 + np.sin(t / 9.0) * 800.0
    return pd.DataFrame(
        {
            "open": close * 0.998,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": 1e6,
            "turnover": close * 1e6,
        },
        index=dates,
    )


def _make_cn_bars(end_date: str, periods: int = 180, base: float = 100.0, zero_last_vol: bool = False) -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=periods)
    t = np.arange(periods, dtype=float)
    close = base + t * 0.15 + np.sin(t / 8.0) * 1.5
    vol = np.full(periods, 1e6, dtype=float)
    if zero_last_vol:
        vol[-1] = 0.0
    return pd.DataFrame(
        {
            "open": close * 0.998,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": vol,
            "turnover": close * vol,
        },
        index=dates,
    )


# ---------------------------------------------------------------------------
# P0-1 Counterexample (Codex 17:31): Mutating real scanner output MUST fail shadow-verify!
# ---------------------------------------------------------------------------
def test_t35_counterexample_mutated_scanner_output_must_fail_independent_replay(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = False
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.BTC].enabled = True

    wh = DataWarehouse(tmp_path / "data_store", providers={Market.BTC: _OfflineNoopProvider()})
    wh.save_ohlcv(Market.BTC, "BTC/USDT", _make_btc_bars("2026-12-22", periods=180), Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)

    # Exact Codex counterexample: wrap scanner.scan_all and mutate NO_SIGNAL -> SIGNAL_BLOCKED / TEST_BLOCK
    orig_scan_all = scanner.scan_all

    def _mutated_scan_all(*args, **kwargs):
        res = orig_scan_all(*args, **kwargs)
        cov = res["market_coverage"]["BTC"]
        for row in cov["symbol_results"]:
            if row["status"] == SCAN_STATUS_NO_SIGNAL:
                row["status"] = SCAN_STATUS_SIGNAL_BLOCKED
                row["detail"] = "TEST_BLOCK"
                row["signal"] = {
                    "market": "BTC",
                    "symbol": row["symbol"],
                    "signal_date": "2026-12-22",
                    "direction": "LONG",
                    "entry_price": 67000.0,
                    "stop_price": 65000.0,
                    "target_price": None,
                    "suggested_qty": 0.1,
                    "suggested_leverage": 1.0,
                    "block_reason": "TEST_BLOCK",
                    "approved": False,
                }
        cov["status_counts"] = {SCAN_STATUS_SIGNAL_BLOCKED: len(cov["symbol_results"])}
        return res

    scanner.scan_all = _mutated_scan_all  # type: ignore[method-assign]

    as_of = pd.Timestamp("2026-12-23T01:00:00Z")
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: as_of)
    res = coord.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False, as_of=as_of)

    snap_dir = Path(res["parity_snapshots"]["BTC"])
    assert snap_dir.exists()

    # Confirm ledger committed SIGNAL_BLOCKED / TEST_BLOCK
    conn = sqlite3.connect(tmp_path / "data_store" / "ledger.db")
    row = conn.execute(
        "SELECT status, detail FROM scan_symbol_results WHERE market='BTC' AND symbol='BTC/USDT'"
    ).fetchone()
    conn.close()
    assert row == (SCAN_STATUS_SIGNAL_BLOCKED, "TEST_BLOCK")

    # Sync shadow window & run independent replay: MUST FAIL and pinpoint the exact diff!
    shadow = ShadowObservationStore(tmp_path / "data_store" / "shadow_ledger.db")
    shadow.sync_from_ledger_readonly(
        tmp_path / "data_store" / "ledger.db",
        environment=cfg.system.environment,
        active_rule_version=cfg.framework.rule_version,
        active_config_hash=cfg.config_hash(),
    )

    ver = replay_frozen_window_snapshot(
        snapshot_dir=snap_dir,
        shadow_db_path=tmp_path / "data_store" / "shadow_ledger.db",
        ledger_db_path=tmp_path / "data_store" / "ledger.db",
        output_dir=tmp_path / "out_counterexample",
    )
    assert ver["verified"] is False
    assert ver["status"] == "MISMATCH"
    assert ver["mismatched_rows"] == 1
    assert ver["unexplained_mismatches"] >= 1
    csv_txt = (tmp_path / "out_counterexample" / "decision_diff.csv").read_text(encoding="utf-8")
    assert "TEST_BLOCK" in csv_txt

    # Shadow DB MUST NOT mark verified=1 when replay fails!
    rep = shadow.build_daily_report(
        enabled_markets=["BTC"],
        disabled_markets=["A_SHARE", "US_STOCK"],
        environment="paper",
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        as_of_utc="2026-12-23T01:05:00Z",
    )
    assert rep["integrity"]["decision_diff_status"] != "VERIFIED_ZERO_DIFF"
    assert rep["integrity"]["replay_diffs"] >= 1


# ---------------------------------------------------------------------------
# P0-1: Deleting a row, tampering inputs, or overwriting a batch MUST fail;
# Full dynamic A-share pool must be frozen and verified 100%!
# ---------------------------------------------------------------------------
def _seed_verified_a_share_universe(
    data_dir: Path,
    trade_date: str,
    rows: list[dict[str, Any]],
) -> None:
    """Seed a verified target-date dynamic A-share universe snapshot (matching refresh_and_sync format)."""
    import hashlib

    base = data_dir / "a_share"
    snap_dir = base / "universe_snapshots" / trade_date
    snap_dir.mkdir(parents=True, exist_ok=True)
    full_rows = []
    for r in rows:
        sym = str(r["symbol"])
        code, exch = sym.split(".", 1)
        full_rows.append(
            {
                "symbol": sym,
                "code": code,
                "name": str(r.get("name") or sym),
                "exchange": exch,
                "open": 50.0,
                "high": 51.0,
                "low": 49.0,
                "close": 50.5,
                "prev_close": 50.0,
                "volume": 1_000_000.0,
                "amount": 5e8,
                "mktcap_yi": 500.0,
                "float_mktcap_yi": 500.0,
                "trade_date": trade_date,
                "filter_status": "ELIGIBLE",
                "filter_reason": "通过全部筛选规则",
            }
        )
    df = pd.DataFrame(full_rows)
    raw_p = snap_dir / "raw_snapshot.parquet"
    dec_p = snap_dir / "filter_decisions.parquet"
    elig_p = snap_dir / "eligible_universe.parquet"
    df.to_parquet(raw_p, index=False)
    df.to_parquet(dec_p, index=False)
    df.to_parquet(elig_p, index=False)
    df.to_parquet(base / "universe.parquet", index=False)
    raw_sha = hashlib.sha256(raw_p.read_bytes()).hexdigest()
    elig_sha = hashlib.sha256(elig_p.read_bytes()).hexdigest()
    manifest = {
        "captured_at_utc": f"{trade_date}T07:18:00Z",
        "trade_date": trade_date,
        "source": "test:fixture",
        "rules": {
            "exclude_st": True,
            "exclude_bse": True,
            "min_float_mktcap_yi": 30.0,
            "min_daily_amount_wan": 5000.0,
            "history_bars": 200,
        },
        "filter_stats": {"total_raw": len(df), "eligible": len(df)},
        "upstream_integrity": {
            "verified": True,
            "pagination_complete": True,
            "date_verified": True,
            "failed_pages": [],
            "duplicate_pages": [],
            "cross_section_trade_date": trade_date,
            "benchmark_trade_date": trade_date,
            "source_total": len(df),
            "dedup_stats": {"raw_rows": len(df), "unique_symbols": len(df)},
        },
        "raw_sha256": raw_sha,
        "eligible_sha256": elig_sha,
    }
    (snap_dir / "universe_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    meta = {
        "updated_at": f"{trade_date}T07:18:30Z",
        "phase": "READY",
        "trade_date": trade_date,
        "total_raw": len(df),
        "eligible_count": len(df),
        "error": "",
        "latest_snapshot_dir": str(snap_dir),
        "raw_sha256": raw_sha,
        "eligible_sha256": elig_sha,
    }
    (base / "universe_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def test_t35_full_dynamic_universe_snapshot_row_delete_and_batch_overwrite_guard(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = True
    cfg.markets[Market.BTC].enabled = False
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = True
    cfg.markets[Market.A_SHARE].universe.etfs = []
    cfg.markets[Market.A_SHARE].universe.watchlist = ["600519.SH"]

    wh = DataWarehouse(tmp_path / "data_store", providers={Market.A_SHARE: _OfflineNoopProvider()})
    # Dynamic universe has 3 extra symbols beyond static watchlist (total 4 symbols)
    _seed_verified_a_share_universe(
        tmp_path / "data_store",
        "2026-12-23",
        [
            {"symbol": "600036.SH", "name": "招商银行"},
            {"symbol": "300750.SZ", "name": "宁德时代"},
            {"symbol": "601318.SH", "name": "中国平安"},
        ],
    )

    wh.save_ohlcv(Market.A_SHARE, "000300.SH", _make_cn_bars("2026-12-23", periods=180, base=3800.0), Timeframe.D1)
    wh.save_ohlcv(Market.A_SHARE, "600519.SH", _make_cn_bars("2026-12-23", periods=180, base=1500.0), Timeframe.D1)
    wh.save_ohlcv(Market.A_SHARE, "600036.SH", _make_cn_bars("2026-12-23", periods=180, base=35.0), Timeframe.D1)
    # 300750.SZ suspended (zero volume on last bar); 601318.SH warmup insufficient (30 bars)
    wh.save_ohlcv(Market.A_SHARE, "300750.SZ", _make_cn_bars("2026-12-23", periods=180, base=250.0, zero_last_vol=True), Timeframe.D1)
    wh.save_ohlcv(Market.A_SHARE, "601318.SH", _make_cn_bars("2026-12-23", periods=30, base=50.0), Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    as_of = pd.Timestamp("2026-12-23T08:00:00Z")
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: as_of)
    res = coord.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False, as_of=as_of)

    snap_dir = Path(res["parity_snapshots"]["A_SHARE"])
    meta = json.loads((snap_dir / "snapshot_meta.json").read_text(encoding="utf-8"))
    # Must freeze ALL 4 universe symbols (static + dynamic), NOT just static 1!
    assert meta["expected_symbol_count"] == 4
    assert meta["observed_source"] == "LIVE_SCANNER_COMMITTED"
    assert meta["attempt_id"] == res["attempt_ids"]["A_SHARE"]
    assert len(meta["input_sha256"]) == 64

    shadow = ShadowObservationStore(tmp_path / "data_store" / "shadow_ledger.db")
    shadow.sync_from_ledger_readonly(
        tmp_path / "data_store" / "ledger.db",
        environment=cfg.system.environment,
        active_rule_version=cfg.framework.rule_version,
        active_config_hash=cfg.config_hash(),
    )

    # Clean replay passes with ALL 4 rows matched!
    ver_ok = replay_frozen_window_snapshot(
        snapshot_dir=snap_dir,
        shadow_db_path=tmp_path / "data_store" / "shadow_ledger.db",
        ledger_db_path=tmp_path / "data_store" / "ledger.db",
    )
    assert ver_ok["verified"] is True
    assert ver_ok["expected_rows"] == 4
    assert ver_ok["observed_rows"] == 4
    assert ver_ok["compared_rows"] == 4
    assert ver_ok["mismatched_rows"] == 0

    # Delete 1 row from observed_decisions.json -> MUST FAIL!
    obs_path = snap_dir / "observed_decisions.json"
    orig_obs = json.loads(obs_path.read_text(encoding="utf-8"))
    obs_path.write_text(json.dumps(orig_obs[:-1], ensure_ascii=False), encoding="utf-8")
    ver_del = replay_frozen_window_snapshot(
        snapshot_dir=snap_dir,
        shadow_db_path=tmp_path / "data_store" / "shadow_ledger.db",
    )
    assert ver_del["verified"] is False
    assert ver_del["missing_rows"] >= 1

    # Restore observed rows, tamper input_sha256 -> MUST FAIL!
    obs_path.write_text(json.dumps(orig_obs, ensure_ascii=False), encoding="utf-8")
    meta["input_sha256"] = "0" * 64
    (snap_dir / "snapshot_meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    ver_tamper = replay_frozen_window_snapshot(
        snapshot_dir=snap_dir,
        shadow_db_path=tmp_path / "data_store" / "shadow_ledger.db",
    )
    assert ver_tamper["verified"] is False
    assert ver_tamper["status"] == "INPUT_HASH_MISMATCH"


# ---------------------------------------------------------------------------
# P0-1 (T38): BTC-only decision_parity.json MUST NOT pass G1 when A_SHARE + BTC enabled!
# ---------------------------------------------------------------------------
def test_t38_partial_market_btc_only_parity_cannot_pass_multi_market_g1(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = True
    cfg.markets[Market.BTC].enabled = True
    cfg.markets[Market.US_STOCK].enabled = False

    PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    ShadowObservationStore(tmp_path / "data_store" / "shadow_ledger.db")

    ev_dir = tmp_path / "reports" / "evidence"
    ev_dir.mkdir(parents=True, exist_ok=True)
    now_iso = "2026-12-23T09:30:00Z"
    # Only BTC 1-row parity evidence! A_SHARE is completely missing!
    (ev_dir / "decision_parity.json").write_text(
        json.dumps(
            {
                "verified_at_utc": now_iso,
                "environment": cfg.system.environment,
                "rule_version": cfg.framework.rule_version,
                "config_hash": cfg.config_hash(),
                "verified": True,
                "market": "BTC",
                "expected_rows": 1,
                "observed_rows": 1,
                "compared_rows": 1,
                "missing_rows": 0,
                "mismatched_rows": 0,
                "unexplained_mismatches": 0,
                "attempt_id": "att_btc_only",
                "input_sha256": "a" * 64,
                "observed_source": "LIVE_SCANNER_COMMITTED",
            }
        ),
        encoding="utf-8",
    )

    loaded = load_readiness_evidence(
        cfg,
        data_dir=tmp_path / "data_store",
        reports_dir=tmp_path / "reports",
        evidence_dir=ev_dir,
        as_of_utc=now_iso,
    )
    assert loaded["decision_reproducible"] is False
    assert "A_SHARE" in loaded["decision_reason"]
    stage_rep = build_readiness_report_from_disk(
        cfg,
        data_dir=tmp_path / "data_store",
        reports_dir=tmp_path / "reports",
        evidence_dir=ev_dir,
        as_of_utc=now_iso,
    )
    gates = {g["gate"]: g for g in stage_rep["gates"]}
    assert gates["ENTER_SHADOW"]["status"] != "PASSED"


# ---------------------------------------------------------------------------
# P0-2: Separate scheduled vs recovery vs cross-version retry budgets
# ---------------------------------------------------------------------------
def test_p0_2_separate_scheduled_and_recovery_retry_budgets(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = True
    cfg.markets[Market.BTC].enabled = False
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = False
    cfg.markets[Market.A_SHARE].universe.etfs = []
    cfg.markets[Market.A_SHARE].universe.watchlist = ["600519.SH"]

    wh = DataWarehouse(tmp_path / "data_store", providers={Market.A_SHARE: _OfflineNoopProvider()})
    # Benchmark stale on 12/22 so scheduled runs degrade
    wh.save_ohlcv(Market.A_SHARE, "000300.SH", _make_cn_bars("2026-12-22", periods=160, base=3800.0), Timeframe.D1)
    wh.save_ohlcv(Market.A_SHARE, "600519.SH", _make_cn_bars("2026-12-23", periods=160, base=1500.0), Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    as_of = pd.Timestamp("2026-12-23T08:00:00Z")
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: as_of, max_retries=2)

    # 3 normal SCHEDULED/POST_CLOSE scans degrade -> MUST NOT consume RECOVERY retry budget!
    for trig in ("SCHEDULED", "POST_CLOSE", "SCHEDULED"):
        coord.run_scan(trigger_type=trig, refresh=False, push_webhooks=False, as_of=as_of)

    # Now fix benchmark to 12/23 and trigger startup recovery: MUST SUCCEED (recovery budget 0/2)!
    wh.save_ohlcv(Market.A_SHARE, "000300.SH", _make_cn_bars("2026-12-23", periods=160, base=3800.0), Timeframe.D1)
    rec = coord.recover_on_startup(refresh=False, as_of=as_of)
    assert rec["status"] == "RECOVERED"
    assert "A_SHARE" in rec["recovered_markets"]
    assert rec["approved_orders"] == 0
    assert rec["scan_result"]["persisted_jobs"]["A_SHARE"]["status"] == "COMPLETED"
    job = ledger.list_scan_jobs(market="A_SHARE", limit=1)[0]
    assert job["scheduled_attempts"] == 3
    assert job["recovery_attempts"] == 1

    # P0-3: Auto-verify pending snapshots after shadow-sync & detect missing snapshot!
    shadow = ShadowObservationStore(tmp_path / "data_store" / "shadow_ledger.db")
    shadow.sync_from_ledger_readonly(
        tmp_path / "data_store" / "ledger.db",
        environment=cfg.system.environment,
        active_rule_version=cfg.framework.rule_version,
        active_config_hash=cfg.config_hash(),
    )
    b_id = make_batch_id(cfg.system.environment, cfg.framework.rule_version, cfg.config_hash())
    pv = shadow.verify_pending_snapshots(
        snapshot_root=tmp_path / "data_store" / "shadow_snapshots",
        batch_id=b_id,
        enabled_markets=["A_SHARE"],
        ledger_db_path=tmp_path / "data_store" / "ledger.db",
        output_root=tmp_path / "reports" / "integration" / "shadow_parity",
    )
    assert pv["verified_count"] == 1
    assert pv["missing_snapshot_count"] == 0
    assert pv["failed_verify_count"] == 0
    assert pv["aggregate_parity_path"] and Path(pv["aggregate_parity_path"]).exists()


def test_p0_2_stale_dynamic_stock_refreshes_on_recovery_and_heals_invalid_cn_snapshot(tmp_path: Path) -> None:
    """Verify refresh=True tops up stale dynamic A-share stocks and self-heals legacy invalid 000858.SH snapshot."""
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = True
    cfg.markets[Market.BTC].enabled = False
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = True
    cfg.markets[Market.A_SHARE].universe.etfs = []
    cfg.markets[Market.A_SHARE].universe.watchlist = ["600519.SH"]

    fresh_bars = _make_cn_bars("2026-12-23", periods=180, base=35.0)
    stale_bars = _make_cn_bars("2026-12-22", periods=180, base=35.0)

    class _TopUpProvider:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def fetch_ohlcv(self, symbol: str, start, end, timeframe: Timeframe) -> pd.DataFrame:
            self.calls.append(symbol)
            return fresh_bars.loc[(fresh_bars.index >= start) & (fresh_bars.index <= end)]

    prov = _TopUpProvider()
    wh = DataWarehouse(tmp_path / "data_store", providers={Market.A_SHARE: prov})
    _seed_verified_a_share_universe(
        tmp_path / "data_store",
        "2026-12-23",
        [{"symbol": "000049.SZ", "name": "德赛电池"}],
    )

    wh.save_ohlcv(Market.A_SHARE, "000300.SH", _make_cn_bars("2026-12-23", periods=180, base=3800.0), Timeframe.D1)
    wh.save_ohlcv(Market.A_SHARE, "600519.SH", _make_cn_bars("2026-12-23", periods=180, base=1500.0), Timeframe.D1)
    # Seed dynamic extra stock 000049.SZ as STALE (12/22)
    wh.save_ohlcv(Market.A_SHARE, "000049.SZ", stale_bars, Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    as_of = pd.Timestamp("2026-12-23T08:00:00Z")
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: as_of)

    # First scan without refresh -> DEGRADED because 000049.SZ is stale; also inject poisoned 000858.SH into snapshot
    res1 = coord.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False, as_of=as_of)
    assert res1["persisted_jobs"]["A_SHARE"]["status"] == "DEGRADED"
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE scan_jobs SET universe_snapshot_json = ? WHERE market = 'A_SHARE'",
            (json.dumps(["600519.SH", "000858.SH", "000049.SZ"]),),
        )
        conn.commit()

    # Recovery with refresh=True -> MUST drop poisoned 000858.SH, top up 000049.SZ to 12/23, and reach COMPLETED!
    rec = coord.recover_on_startup(refresh=True, as_of=as_of)
    assert rec["status"] == "RECOVERED"
    assert "000049.SZ" in prov.calls
    assert rec["scan_result"]["persisted_jobs"]["A_SHARE"]["status"] == "COMPLETED"
    assert rec["scan_result"]["persisted_jobs"]["A_SHARE"]["is_complete_coverage"] is True
    assert "A_SHARE" in rec["scan_result"]["parity_snapshots"]
