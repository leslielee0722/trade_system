"""Unit tests for OKX incremental funding archiver and v3.1 vs v3.0 read-only shadow comparator."""

from __future__ import annotations

from pathlib import Path
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from archive_okx_funding import COLUMNS, archive_funding_rates, merge_funding_frames  # noqa: E402
from shadow_compare_v31 import run_shadow_comparison  # noqa: E402

from quant_system.core.models import Market, Timeframe  # noqa: E402
from quant_system.data.store import DataWarehouse  # noqa: E402


def test_funding_archive_idempotent_dedup_and_manifest(tmp_path: Path) -> None:
    batch1 = pd.DataFrame(
        {
            "funding_time_ms": [1700006400000, 1700035200000],
            "rate": [0.0001, -0.0002],
        }
    )
    batch1["timestamp"] = pd.to_datetime(batch1["funding_time_ms"], unit="ms", utc=True).dt.tz_localize(None)
    batch1["date"] = batch1["timestamp"].dt.normalize()
    batch1 = batch1[COLUMNS]

    batch2 = pd.DataFrame(
        {
            "funding_time_ms": [1700035200000, 1700064000000],
            "rate": [-0.00015, 0.0003],
        }
    )
    batch2["timestamp"] = pd.to_datetime(batch2["funding_time_ms"], unit="ms", utc=True).dt.tz_localize(None)
    batch2["date"] = batch2["timestamp"].dt.normalize()
    batch2 = batch2[COLUMNS]

    merged = merge_funding_frames(batch1, batch2)
    assert len(merged) == 3
    assert float(merged.loc[merged["funding_time_ms"] == 1700035200000, "rate"].iloc[0]) == -0.00015

    calls: list[tuple[str, int | None]] = []

    def stub_fetcher(inst_id: str, since_ms: int | None) -> pd.DataFrame:
        calls.append((inst_id, since_ms))
        return batch1 if since_ms is None else batch2

    out_dir = tmp_path / "okx_funding"
    m1 = archive_funding_rates(out_dir=out_dir, inst_ids=["BTC-USDT-SWAP"], fetcher=stub_fetcher)
    assert m1["contracts"]["BTC-USDT-SWAP"]["records"] == 2
    assert m1["errors"] == {}

    m2 = archive_funding_rates(out_dir=out_dir, inst_ids=["BTC-USDT-SWAP"], fetcher=stub_fetcher)
    assert m2["contracts"]["BTC-USDT-SWAP"]["records"] == 3
    assert len(calls) == 2 and calls[0][1] is None and calls[1][1] is not None


def test_shadow_compare_v31_vs_v30_readonly_export(tmp_path: Path) -> None:
    wh = DataWarehouse(tmp_path / "data_store")
    idx = pd.date_range("2025-06-01", periods=150, freq="D")
    close = np.concatenate([np.linspace(100.0, 140.0, 128), np.full(21, 140.2), [145.0]])
    open_px = np.r_[close[0], close[:-1]]
    df = pd.DataFrame(
        {
            "open": open_px,
            "high": np.maximum(open_px, close) * 1.005,
            "low": np.minimum(open_px, close) * 0.995,
            "close": close,
            "volume": np.r_[np.full(149, 50_000.0), [120_000.0]],
        },
        index=idx,
    )
    wh.save_ohlcv(Market.BTC, "BTC/USDT", df, Timeframe.D1)

    out_dir = tmp_path / "shadow_out"
    res = run_shadow_comparison(
        v31_config_path="config/v3.1_four_market_frozen.yaml",
        data_dir=tmp_path / "data_store",
        out_dir=out_dir,
        markets=[Market.BTC],
    )
    assert res["read_only"] is True
    assert res["v31_rule_version"] == "v3.1-four-market"
    assert res["v30_rule_version"] == "v3.0-shadow"
    assert res["markets"]["BTC"]["v31_enters"] == 1
    assert (out_dir / "decision_diff.csv").exists()
    assert (out_dir / "summary.json").exists()
    assert (out_dir / "README.md").exists()

    # Also verify active default v3.2-okx-rolling comparator runs cleanly
    res_v32 = run_shadow_comparison(
        v31_config_path="config/default.yaml",
        data_dir=tmp_path / "data_store",
        out_dir=tmp_path / "shadow_out_v32",
        markets=[Market.BTC],
    )
    assert res_v32["v31_rule_version"] == "v3.2-okx-rolling"
    assert res_v32["markets"]["BTC"]["v31_enters"] == 1
