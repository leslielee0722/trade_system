"""Codex Review P0-1, P0-3, P0-4 & P1 End-to-End Verification Tests."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner
import yaml

from quant_system.api.server import create_app
from quant_system.backtest.v3_repro import run_controlled_v3_comparison
from quant_system.cli import app as cli_app
from quant_system.core.config import load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter, OrderAck
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scan_jobs import ScanJobCoordinator
from quant_system.live.scanner import (
    SCAN_STATUS_BENCHMARK_STALE,
    SCAN_STATUS_STALE_DATA,
    SCAN_STATUS_SUSPENDED,
    SCAN_STATUS_WARMUP_INSUFFICIENT,
    LiveSignalScanner,
)
from quant_system.live.shadow_runner import ShadowObservationStore, make_batch_id


def _make_bars(end_date: str, periods: int = 160, base: float = 100.0, zero_last_vol: bool = False) -> pd.DataFrame:
    dates = pd.bdate_range(end=end_date, periods=periods)
    t = np.arange(periods, dtype=float)
    close = base + t * 0.25 + np.sin(t / 7.0) * 2.0
    vol = np.full(periods, 1e6, dtype=float)
    if zero_last_vol:
        vol[-1] = 0.0
    return pd.DataFrame(
        {"open": close * 0.998, "high": close * 1.01, "low": close * 0.99, "close": close, "volume": vol, "turnover": close * vol},
        index=dates,
    )


# ---------------------------------------------------------------------------
# P0-1: Separate BENCHMARK_STALE vs STALE_DATA + Post-Drain Old-Config Recovery
# ---------------------------------------------------------------------------
class _OfflineNoopProvider:
    def fetch_ohlcv(self, symbol: str, start, end, timeframe: Timeframe) -> pd.DataFrame:
        return pd.DataFrame()


def test_p0_1_benchmark_stale_separated_from_symbol_stale_and_post_drain_version_recovery(
    tmp_path: Path,
) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = True
    cfg.markets[Market.BTC].enabled = False
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.A_SHARE].universe.dynamic_full_market = False
    cfg.markets[Market.A_SHARE].universe.etfs = []
    cfg.markets[Market.A_SHARE].universe.watchlist = ["600519.SH", "600036.SH", "300750.SZ", "601318.SH"]

    wh = DataWarehouse(tmp_path / "data_store", providers={Market.A_SHARE: _OfflineNoopProvider()})
    # Benchmark ends on 2026-12-22 (STALE for 2026-12-23 close!)
    wh.save_ohlcv(Market.A_SHARE, "000300.SH", _make_bars("2026-12-22", periods=160, base=3800.0), Timeframe.D1)
    # 600519.SH is UP-TO-DATE (2026-12-23) -> MUST be BENCHMARK_STALE, NOT STALE_DATA!
    wh.save_ohlcv(Market.A_SHARE, "600519.SH", _make_bars("2026-12-23", periods=160, base=1500.0), Timeframe.D1)
    # 600036.SH is stale (2026-12-22) -> MUST be STALE_DATA!
    wh.save_ohlcv(Market.A_SHARE, "600036.SH", _make_bars("2026-12-22", periods=160, base=35.0), Timeframe.D1)
    # 300750.SZ is suspended (volume=0 on 2026-12-23) -> MUST be SUSPENDED!
    wh.save_ohlcv(Market.A_SHARE, "300750.SZ", _make_bars("2026-12-23", periods=160, base=250.0, zero_last_vol=True), Timeframe.D1)
    # 601318.SH has only 30 bars -> MUST be WARMUP_INSUFFICIENT!
    wh.save_ohlcv(Market.A_SHARE, "601318.SH", _make_bars("2026-12-23", periods=30, base=50.0), Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    as_of_dec23 = pd.Timestamp("2026-12-23T08:00:00Z")
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: as_of_dec23)

    res = coord.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False, as_of=as_of_dec23)
    cov = res["market_coverage"]["A_SHARE"]
    by_sym = {r["symbol"]: r for r in cov["symbol_results"]}
    assert sum(cov["status_counts"].values()) == 4  # Exact mutually exclusive conservation
    assert by_sym["600519.SH"]["status"] == SCAN_STATUS_BENCHMARK_STALE
    assert "000300.SH" in by_sym["600519.SH"]["detail"] and "2026-12-23" in by_sym["600519.SH"]["detail"]
    assert by_sym["600036.SH"]["status"] == SCAN_STATUS_STALE_DATA
    assert by_sym["300750.SZ"]["status"] == SCAN_STATUS_SUSPENDED
    assert by_sym["601318.SH"]["status"] == SCAN_STATUS_WARMUP_INSUFFICIENT
    # Benchmark stale MUST block all new risk (0 approved signals) and mark job DEGRADED!
    assert all(not s["approved"] for s in res["entry_signals"])
    assert res["persisted_jobs"]["A_SHARE"]["status"] == "DEGRADED"

    # Now fix benchmark & stale stock to 2026-12-23, simulate release drain clear -> automatic zero-order recovery!
    wh.save_ohlcv(Market.A_SHARE, "000300.SH", _make_bars("2026-12-23", periods=160, base=3800.0), Timeframe.D1)
    wh.save_ohlcv(Market.A_SHARE, "600036.SH", _make_bars("2026-12-23", periods=160, base=35.0), Timeframe.D1)
    coord.start_release_drain(reason="RELEASE_TEST", wait_seconds=1.0)
    assert coord.recover_on_startup(refresh=False, as_of=as_of_dec23)["status"] == "DRAIN_ACTIVE"

    clear_out = coord.finish_release_drain(trigger_recovery=True, refresh=False)
    assert clear_out["recovery"]["status"] == "RECOVERED"
    assert clear_out["recovery"]["approved_orders"] == 0  # Strictly zero orders on recovery!
    assert clear_out["recovery"]["scan_result"]["persisted_jobs"]["A_SHARE"]["status"] == "COMPLETED"

    # Also prove that a previously COMPLETED window from an OLD config_hash with attempt_count=6
    # (>= max_retries) is re-run under the current config_hash on post-drain recovery!
    with ledger._connect() as conn:
        conn.execute(
            "UPDATE scan_jobs SET config_hash='old_cfg_deadbeef', attempt_count=6 WHERE market='A_SHARE'"
        )
        conn.commit()
    rec_ver = coord.recover_on_startup(refresh=False, as_of=as_of_dec23)
    assert rec_ver["status"] == "RECOVERED"
    assert "A_SHARE" in rec_ver["version_superseded_markets"]
    assert rec_ver["approved_orders"] == 0
    jobs_after = ledger.list_scan_jobs(market="A_SHARE", limit=5)
    assert jobs_after[0]["config_hash"] == cfg.config_hash()
    assert jobs_after[0]["status"] == "COMPLETED"
    assert jobs_after[0]["is_complete_coverage"] is True


# ---------------------------------------------------------------------------
# P0-3: Real Scan Frozen Snapshot -> Independent CLI `qsys shadow-verify`
# ---------------------------------------------------------------------------
def test_p0_3_real_scan_frozen_snapshot_independent_cli_replay_and_tamper_rejection(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = False
    cfg.markets[Market.BTC].enabled = True
    cfg.markets[Market.US_STOCK].enabled = False
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")

    wh = DataWarehouse(tmp_path / "data_store")
    dates = pd.date_range("2026-06-01", "2026-12-22", freq="D")
    t = np.arange(len(dates), dtype=float)
    close = 65000.0 + t * 120.0
    btc_df = pd.DataFrame(
        {"open": close * 0.998, "high": close * 1.01, "low": close * 0.99, "close": close, "volume": 1e5, "turnover": close * 1e5},
        index=dates,
    )
    wh.save_ohlcv(Market.BTC, "BTC/USDT", btc_df, Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)
    as_of = pd.Timestamp("2026-12-23T05:00:00Z")
    coord = ScanJobCoordinator(cfg, wh, ledger, scanner, clock=lambda: as_of)
    res = coord.run_scan(trigger_type="SCHEDULED", refresh=False, push_webhooks=False, as_of=as_of)

    snap_dir = Path(res["parity_snapshots"]["BTC"])
    assert (snap_dir / "snapshot_meta.json").exists()
    assert (snap_dir / "observed_decisions.json").exists()

    # Sync shadow_ledger.db from ledger.db first
    shadow = ShadowObservationStore(tmp_path / "data_store" / "shadow_ledger.db")
    shadow.sync_from_ledger_readonly(
        tmp_path / "data_store" / "ledger.db",
        environment=cfg.system.environment,
        active_rule_version=cfg.framework.rule_version,
        active_config_hash=cfg.config_hash(),
    )

    # Run independent CLI `qsys shadow-verify`
    runner = CliRunner()
    out_ev = tmp_path / "parity_out"
    v_res = runner.invoke(
        cli_app,
        ["shadow-verify", "--snapshot-dir", str(snap_dir), "--output-dir", str(out_ev), "--config-path", str(cfg_path)],
    )
    assert v_res.exit_code == 0, v_res.output
    v_json = json.loads(v_res.stdout)
    assert v_json["verified"] is True and v_json["compared_rows"] >= 1
    assert (out_ev / "decision_diff.csv").exists()
    assert (out_ev / "decision_parity.json").exists()

    # Shadow report now shows VERIFIED_ZERO_DIFF written back!
    bid = make_batch_id(cfg.system.environment, cfg.framework.rule_version, cfg.config_hash())
    rep = shadow.build_daily_report(
        enabled_markets=["BTC"], disabled_markets=["A_SHARE", "US_STOCK"],
        environment=cfg.system.environment, rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(), batch_id=bid, as_of_utc="2026-12-23T05:00:00Z",
    )
    assert rep["integrity"]["decision_diff_status"] == "VERIFIED_ZERO_DIFF"

    # Tamper observed_decisions.json (change block_reason) -> independent CLI MUST fail with exit_code=1!
    obs = json.loads((snap_dir / "observed_decisions.json").read_text(encoding="utf-8"))
    obs[0]["block_reason"] = "FORGED_BLOCK"
    (snap_dir / "observed_decisions.json").write_text(json.dumps(obs), encoding="utf-8")
    v_bad = runner.invoke(
        cli_app,
        ["shadow-verify", "--snapshot-dir", str(snap_dir), "--config-path", str(cfg_path)],
    )
    assert v_bad.exit_code == 1
    assert json.loads(v_bad.stdout)["verified"] is False


# ---------------------------------------------------------------------------
# P0-4: Same-Minute Distinct Intents vs Cross-Minute Retry Idempotency
# ---------------------------------------------------------------------------
class _StubOKX(OKXExecutionAdapter):
    def __init__(self) -> None:
        super().__init__(OKXCredentials("k", "s", "p", simulated=True))
        self.placed: list[dict] = []
        self.open_qty = 0.0

    def get_account_balance(self) -> dict:
        return {"total_eq_usd": 10000.0, "adj_eq_usd": 10000.0, "imr_usd": 200.0, "mmr_usd": 10.0, "details": []}

    def get_open_positions(self) -> list[dict]:
        if self.open_qty <= 0:
            return []
        return [{
            "inst_id": "BTC-USDT-SWAP", "inst_type": "SWAP", "direction": "LONG", "pos_side": "long",
            "quantity": self.open_qty, "avg_price": 100.0, "mark_price": 100.0, "leverage": 1.0,
            "margin_usd": 100.0, "unrealized_pnl": 0.0, "mgn_mode": "cross",
        }]

    def discover_instruments(self, watchlist=None) -> dict:
        return {"spot_count": 1, "swap_count": 1, "mapped_watchlist": [{"symbol": "BTC/USDT", "market": "BTC", "swap_inst_id": "BTC-USDT-SWAP", "spot_inst_id": "BTC-USDT", "tradable_on_okx": True}]}

    def get_instrument_spec(self, inst_id: str) -> dict:
        return {"ct_val": 0.01, "lot_sz": 0.01, "min_sz": 0.01, "tick_sz": 0.1, "tick_sz_str": "0.1"}

    def get_ticker_price(self, inst_id: str) -> float:
        return 100.0

    def place_confirmed_order(self, **kwargs) -> OrderAck:
        self.placed.append(kwargs)
        self.open_qty += float(kwargs["size"])
        return OrderAck(order_id=f"O-{len(self.placed)}", status="SUBMITTED", message="ok")

    def get_order_detail(self, inst_id: str, ord_id=None, cl_ord_id=None) -> dict:
        last = self.placed[-1]
        return {"order_id": ord_id, "cl_ord_id": cl_ord_id or "", "state": "filled", "avg_px": 100.0, "acc_fill_sz": float(last["size"]), "fee": 0.05}

    def get_pending_algo_orders(self, inst_id=None) -> list[dict]:
        if self.open_qty <= 0:
            return []
        return [{
            "instId": "BTC-USDT-SWAP", "algoId": "SL-1", "sz": str(self.open_qty), "side": "sell",
            "posSide": "long", "tdMode": "cross", "state": "live", "ordType": "conditional",
            "reduceOnly": True, "slTriggerPx": "95.0",
        }]


def test_p0_4_same_minute_distinct_intents_and_retry_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("DASHBOARD_USER", "DASHBOARD_PASSWORD", "REQUIRE_DASHBOARD_AUTH"):
        monkeypatch.delenv(k, raising=False)
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg.markets[Market.A_SHARE].enabled = False
    cfg.markets[Market.US_STOCK].enabled = False
    cfg.markets[Market.BTC].enabled = True
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("OKX_API_KEY=k\nOKX_API_SECRET=s\nOKX_PASSPHRASE=p\nOKX_SIMULATED=true\n", encoding="utf-8")
    # Seed monotonically rising BTC/USDT 1D bars ending at ~100.0 (strictly above MA20, no exit trigger)
    wh = DataWarehouse(tmp_path / "data_store", providers={Market.BTC: _OfflineNoopProvider()})
    btc_dates = pd.date_range(end="2026-12-23", periods=400, freq="D")
    btc_close = np.linspace(80.0, 100.0, 400)
    btc_df = pd.DataFrame(
        {"open": btc_close * 0.999, "high": btc_close * 1.005, "low": btc_close * 0.995, "close": btc_close, "volume": 1e6, "turnover": btc_close * 1e6},
        index=btc_dates,
    )
    wh.save_ohlcv(Market.BTC, "BTC/USDT", btc_df, Timeframe.D1)

    stub = _StubOKX()
    with patch("quant_system.api.server.OKXExecutionAdapter", return_value=stub):
        client = TestClient(create_app(config_path=cfg_path, enable_scheduler=False, env_path=env_file))
        base_payload = {
            "simulated": True, "market": "BTC", "symbol": "BTC/USDT", "inst_id": "BTC-USDT-SWAP",
            "inst_type": "SWAP", "direction": "LONG", "size": 1.0, "stop_loss_price": 95.0,
            "leverage": 1.0, "order_type": "market",
            "plan": {"reason": "breakout", "invalidation": "sl 95", "exit_rule": "MA20_TRAILING", "override_reason": "manual"},
        }
        # 1. First confirmation with explicit intent_id
        r1 = client.post("/api/okx/order", json={**base_payload, "intent_id": "ui_confirm_A"})
        assert r1.status_code == 200 and r1.json()["status"] == "FILLED"
        assert len(stub.placed) == 1

        # 2. Retry SAME intent_id -> IDEMPOTENT_REPLAY, 0 extra exchange sends!
        r1_retry = client.post("/api/okx/order", json={**base_payload, "intent_id": "ui_confirm_A"})
        assert r1_retry.status_code == 200 and r1_retry.json()["status"] == "IDEMPOTENT_REPLAY"
        assert len(stub.placed) == 1

        # Refresh scan state so the open BTC position has a live mark price for portfolio_exposure
        sc = client.post("/api/scan", json={"refresh": False, "push_webhooks": False})
        assert sc.status_code == 200

        # 3. Second INDEPENDENT confirmation in the SAME minute with a NEW intent_id -> succeeds cleanly!
        r2 = client.post("/api/okx/order", json={**base_payload, "intent_id": "ui_confirm_B"})
        assert r2.status_code == 200, r2.text
        assert r2.json()["status"] == "FILLED"
        assert r2.json()["cl_ord_id"] != r1.json()["cl_ord_id"]
        assert len(stub.placed) == 2


# ---------------------------------------------------------------------------
# P1: `v3_repro.py` resolves real DEPLOYMENT_COMMIT when `.git` is absent
# ---------------------------------------------------------------------------
def test_p1_v3_repro_uses_deployment_commit_env_when_no_git_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEPLOYMENT_COMMIT", "6dffda08aca4")
    syn_root = tmp_path / "container_app"
    (syn_root / "config").mkdir(parents=True)
    cfg = load_config("config/default.yaml")
    (syn_root / "config" / "default.yaml").write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    a_dir = syn_root / "data_store" / "a_share" / "1d"
    btc_dir = syn_root / "data_store" / "btc" / "1d"
    a_dir.mkdir(parents=True)
    btc_dir.mkdir(parents=True)

    df = _make_bars("2026-06-30", periods=320, base=100.0)
    df.to_parquet(a_dir / "000300_SH.parquet")
    for sym in cfg.markets[Market.A_SHARE].universe.all_symbols:
        df.to_parquet(a_dir / f"{sym.replace('.', '_')}.parquet")
    df_b = _make_bars("2026-06-30", periods=320, base=60000.0)
    df_b.to_parquet(btc_dir / "BTC_USDT.parquet")

    out = tmp_path / "out_p1"
    res = run_controlled_v3_comparison(
        root_dir=syn_root, output_dir=out, eval_start="2025-06-01", eval_end="2026-06-30",
        use_static_a_share_pool=True, strict_universe=True, seed=42,
    )
    assert res["inputs_manifest"]["git_commit"] == "6dffda08aca4"
    assert res["bundle_verification"]["run_id"] == "T23-DEPLOYED-6dffda08aca4"
