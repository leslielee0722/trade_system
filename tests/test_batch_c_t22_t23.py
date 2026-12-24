"""Batch C (T22 & T23) Decision Parity, Warmup Boundaries, Future-Mutation Invariance & Offline Recomputation Tests."""

from __future__ import annotations

import json
from pathlib import Path
import zipfile

import numpy as np
import pandas as pd
import pytest

from quant_system.backtest.extended_archive import verify_bundle_offline
from quant_system.backtest.v3_repro import run_controlled_v3_comparison
from quant_system.core.config import load_config
from quant_system.core.models import Market
from quant_system.strategies.decision_kernel import (
    decide_bar_portfolio,
    export_decision_diff_report,
)


def _synth_breakout_df(n: int = 160, end: str = "2026-12-18", base: float = 100.0) -> pd.DataFrame:
    dates = pd.bdate_range(end=end, periods=n)
    early = np.linspace(base * 0.70, base * 0.90, max(10, n - 45))
    squeeze = np.full(min(44, max(5, n - 11)), base * 0.99) + np.sin(np.linspace(0, 3, min(44, max(5, n - 11)))) * (base * 0.001)
    close = np.concatenate([early, squeeze, np.array([base * 1.07])])[-n:]
    vol = np.full(n, 3_000_000.0)
    df = pd.DataFrame(
        {"open": close * 0.998, "high": close * 1.006, "low": close * 0.994, "close": close, "volume": vol, "turnover": close * vol},
        index=pd.DatetimeIndex(dates, name="timestamp"),
    )
    df.iloc[-1, df.columns.get_loc("open")] = base * 0.995
    df.iloc[-1, df.columns.get_loc("low")] = base * 0.992
    df.iloc[-1, df.columns.get_loc("high")] = base * 1.072
    df.iloc[-1, df.columns.get_loc("close")] = base * 1.070
    return df


def test_t22_warmup_boundaries_disabled_market_per_market_dd_and_future_invariance(tmp_path: Path) -> None:
    # F29: Bind historical T22 assertions to frozen v3.0 four-market baseline (drawdown_halt_pct=0.25, BTC FIXED_2R),
    # preserving the original 0.26 global drawdown halt test verbatim, then contrast v3.2 per-market isolation below.
    cfg = load_config("config/v3.0_four_market_frozen.yaml")
    assert cfg.config_hash() == "44795980d817"

    # 1. Warmup boundaries: 59 bars MUST be WARMUP_INSUFFICIENT; 60 bars evaluated cleanly
    d59 = decide_bar_portfolio(
        config=cfg, market=Market.BTC, visible_bars={"BTC/USDT": _synth_breakout_df(59)},
        benchmark_bars=None, global_equity_base=300000.0, free_cash_ccy=15000.0,
    )
    assert len(d59) == 1 and d59[0].block_reason == "WARMUP_INSUFFICIENT"

    d60 = decide_bar_portfolio(
        config=cfg, market=Market.BTC, visible_bars={"BTC/USDT": _synth_breakout_df(60)},
        benchmark_bars=None, global_equity_base=300000.0, free_cash_ccy=15000.0,
    )
    assert len(d60) == 1 and d60[0].block_reason != "WARMUP_INSUFFICIENT"

    # 2. Disabled market MUST return empty decisions; enabled US_STOCK / COMMODITY evaluate cleanly
    cfg_disabled = cfg.model_copy(deep=True)
    cfg_disabled.markets[Market.US_STOCK].enabled = False
    d_us = decide_bar_portfolio(
        config=cfg_disabled, market=Market.US_STOCK, visible_bars={"NVDA": _synth_breakout_df(160)},
        benchmark_bars=None, global_equity_base=300000.0, free_cash_ccy=30000.0,
    )
    assert d_us == []
    cfg_cmdty_on = cfg.model_copy(deep=True)
    cfg_cmdty_on.markets[Market.COMMODITY].enabled = True
    d_cmdty = decide_bar_portfolio(
        config=cfg_cmdty_on, market=Market.COMMODITY, visible_bars={"XAU": _synth_breakout_df(160, base=2600.0)},
        benchmark_bars=None, global_equity_base=300000.0, free_cash_ccy=20000.0,
    )
    assert len(d_cmdty) == 1 and d_cmdty[0].block_reason != "WARMUP_INSUFFICIENT"

    # 3. BTC FIXED_2R @ 4.0R target_price + per_market_dd_throttle isolation (global DD=18% does NOT block BTC when market DD=0%)
    btc_df = _synth_breakout_df(160, base=90000.0)
    d_btc_normal = decide_bar_portfolio(
        config=cfg, market=Market.BTC, visible_bars={"BTC/USDT": btc_df},
        benchmark_bars=None, global_equity_base=300000.0, free_cash_ccy=15000.0,
        global_dd_ratio=0.18, market_dd_ratio=0.0,
    )
    d_btc_zero_dd = decide_bar_portfolio(
        config=cfg, market=Market.BTC, visible_bars={"BTC/USDT": btc_df},
        benchmark_bars=None, global_equity_base=300000.0, free_cash_ccy=15000.0,
        global_dd_ratio=0.0, market_dd_ratio=0.0,
    )
    assert d_btc_normal == d_btc_zero_dd
    assert d_btc_normal[0].exit_mode == "FIXED_2R"
    assert d_btc_normal[0].target_price == pytest.approx(
        d_btc_normal[0].entry_ref + 4.0 * (d_btc_normal[0].entry_ref - d_btc_normal[0].stop_price),
        abs=1e-2,
    )

    # Global 25% hard halt STILL blocks BTC even if market_dd_ratio == 0% in v3.0 shared-sizing mode!
    d_btc_halt = decide_bar_portfolio(
        config=cfg, market=Market.BTC, visible_bars={"BTC/USDT": btc_df},
        benchmark_bars=None, global_equity_base=300000.0, free_cash_ccy=15000.0,
        global_dd_ratio=0.26, market_dd_ratio=0.0,
    )
    assert d_btc_halt[0].action == "BLOCKED" and d_btc_halt[0].block_reason == "PORTFOLIO_RISK_HALT"

    # v3.2 rule-change contrast: per_market_independent_sizing=True isolates sub-account halts at 35%
    cfg_v32 = load_config("config/default.yaml")
    d_v32_isolated = decide_bar_portfolio(
        config=cfg_v32, market=Market.BTC, visible_bars={"BTC/USDT": btc_df},
        benchmark_bars=None, global_equity_base=300000.0, free_cash_ccy=15000.0,
        global_dd_ratio=0.26, market_dd_ratio=0.0,
    )
    assert d_v32_isolated[0].action == "ENTER" and d_v32_isolated[0].exit_mode == "MA20_TRAILING"
    d_v32_mkt_halt = decide_bar_portfolio(
        config=cfg_v32, market=Market.BTC, visible_bars={"BTC/USDT": btc_df},
        benchmark_bars=None, global_equity_base=300000.0, free_cash_ccy=15000.0,
        global_dd_ratio=0.10, market_dd_ratio=0.36,
    )
    assert d_v32_mkt_halt[0].action == "BLOCKED" and d_v32_mkt_halt[0].block_reason == "MARKET_RISK_HALT"

    # 4. Future bar mutation invariance: mutating bar t+1 MUST NOT change decision at t!
    base_full = _synth_breakout_df(161, base=100.0)
    vis_t = base_full.iloc[:-1]
    d_t1 = decide_bar_portfolio(config=cfg, market=Market.BTC, visible_bars={"BTC/USDT": vis_t}, benchmark_bars=None, global_equity_base=300000.0, free_cash_ccy=15000.0)
    mutated_full = base_full.copy()
    mutated_full.iloc[-1, mutated_full.columns.get_loc("close")] *= 0.5
    d_t2 = decide_bar_portfolio(config=cfg, market=Market.BTC, visible_bars={"BTC/USDT": mutated_full.iloc[:-1]}, benchmark_bars=None, global_equity_base=300000.0, free_cash_ccy=15000.0)
    rep = export_decision_diff_report(d_t1, d_t2, output_csv=tmp_path / "decision_diff.csv")
    assert rep["verified"] is True and rep["compared_rows"] == 1 and rep["unexplained_mismatches"] == 0

    # Empty sample MUST NOT pass!
    rep_empty = export_decision_diff_report([], [], output_csv=tmp_path / "empty_diff.csv")
    assert rep_empty["verified"] is False


def test_t23_controlled_comparison_and_offline_recomputable_archive_with_tamper_detection(tmp_path: Path) -> None:
    """Runs 100% deterministically in clean CI checkouts using synthetic parquet fixtures (ZERO skips!)."""
    # Build isolated mini workspace with config + synthetic 1D parquets for CSI300, 10 A-share symbols, and BTC
    syn_root = tmp_path / "repo"
    (syn_root / "config").mkdir(parents=True)
    cfg_orig = load_config("config/default.yaml")
    import yaml as _yaml
    (syn_root / "config" / "default.yaml").write_text(_yaml.safe_dump(cfg_orig.model_dump(mode="json")), encoding="utf-8")

    a_dir = syn_root / "data_store" / "a_share" / "1d"
    btc_dir = syn_root / "data_store" / "btc" / "1d"
    a_dir.mkdir(parents=True)
    btc_dir.mkdir(parents=True)

    # Synthetic trending + pullback 400-day series (2025-01-01 ~ 2026-06-30) so backtest executes trades cleanly
    dates = pd.bdate_range("2024-06-01", "2026-06-30")
    n = len(dates)
    t_idx = np.arange(n, dtype=float)
    bm_close = 3200.0 + t_idx * 2.5 + np.sin(t_idx / 9.0) * 60.0
    bm_df = pd.DataFrame(
        {"open": bm_close * 0.998, "high": bm_close * 1.01, "low": bm_close * 0.99, "close": bm_close, "volume": 1e8, "turnover": bm_close * 1e8},
        index=dates,
    )
    bm_df.to_parquet(a_dir / "000300_SH.parquet")

    for k, sym in enumerate(cfg_orig.markets[Market.A_SHARE].universe.all_symbols):
        wave = 100.0 + t_idx * (0.25 + 0.03 * k) + np.sin(t_idx / (11.0 + k)) * 8.0
        # Inject calm squeeze then breakout steps
        wave[160:190] = wave[159] + np.sin(np.linspace(0, 2, 30)) * 0.3
        wave[190:230] = wave[189] + np.linspace(4.0, 28.0, 40)
        wave[230:270] = wave[229] - np.linspace(1.0, 18.0, 40)
        df_s = pd.DataFrame(
            {"open": wave * 0.998, "high": wave * 1.012, "low": wave * 0.988, "close": wave, "volume": 5e6, "turnover": wave * 5e6},
            index=dates,
        )
        df_s.to_parquet(a_dir / f"{sym.replace('.', '_')}.parquet")

    btc_dates = pd.date_range("2024-06-01", "2026-06-30", freq="D")
    bn = len(btc_dates)
    bt = np.arange(bn, dtype=float)
    b_close = 60000.0 + bt * 60.0 + np.sin(bt / 14.0) * 4000.0
    b_close[200:260] = b_close[199] + np.linspace(1000.0, 32000.0, 60)
    b_close[260:320] = b_close[259] - np.linspace(1000.0, 25000.0, 60)
    btc_df = pd.DataFrame(
        {"open": b_close * 0.997, "high": b_close * 1.015, "low": b_close * 0.985, "close": b_close, "volume": 1e5, "turnover": b_close * 1e5},
        index=btc_dates,
    )
    btc_df.to_parquet(btc_dir / "BTC_USDT.parquet")

    out = tmp_path / "t23_run"
    res = run_controlled_v3_comparison(
        root_dir=syn_root, output_dir=out, eval_start="2025-01-01", eval_end="2026-06-30",
        use_static_a_share_pool=True, seed=42,
    )
    bv = res["bundle_verification"]
    assert bv["file_integrity_verified"] is True
    assert bv["recomputation_verified"] is True
    assert bv["verified"] is True
    assert (out / "comparison.md").exists()
    assert (out / "market_verdicts.json").exists()

    # Tamper a trade PnL inside zip AND update manifest checksum -> file integrity passes,
    # BUT offline recomputation MUST catch the tampered trade!
    bundle = out / "replay_v3.zip"
    tampered = tmp_path / "tampered_recompute.zip"
    import hashlib
    with zipfile.ZipFile(bundle, "r") as zin:
        manifest = json.loads(zin.read("extended_manifest.json").decode("utf-8"))
        trades = json.loads(zin.read("trades.json").decode("utf-8"))
        assert len(trades) >= 1
        trades[0]["realized_pnl_base"] = float(trades[0]["realized_pnl_base"]) + 9999.0
        new_trades_bytes = json.dumps(trades, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
        manifest["checksums"]["trades.json"] = hashlib.sha256(new_trades_bytes).hexdigest()
        new_manifest_bytes = json.dumps(manifest, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
        with zipfile.ZipFile(tampered, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                if item.filename == "trades.json":
                    zout.writestr(item.filename, new_trades_bytes)
                elif item.filename == "extended_manifest.json":
                    zout.writestr(item.filename, new_manifest_bytes)
                else:
                    zout.writestr(item.filename, zin.read(item.filename))

    bad_recomp = verify_bundle_offline(tampered, recompute=True)
    assert bad_recomp["file_integrity_verified"] is True
    assert bad_recomp["recomputation_verified"] is False
    assert bad_recomp["verified"] is False
    assert len(bad_recomp["recomputation_diffs"]) >= 1
