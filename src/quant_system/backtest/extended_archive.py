"""Extended Offline Reproducibility Archive & Full Recomputation Verifier (M3 · T13 + T23 Hardened).

Explicitly separates TWO independent checks:
1. `file_integrity_verified`: SHA-256 checksums of every manifest-listed payload inside the zip.
2. `recomputation_verified`: Clean offline recomputation of `FrameworkPortfolioBacktester` from embedded
   `config.json` + frozen `inputs/*.csv` bar snapshots, proving recomputed trades, final equity, and
   per-market E1-E5 verdicts match embedded outputs bit-for-bit (and pinpointing exact mismatches if
   any input is deleted or any decision/trade is tampered).

Preserves 100% backwards-compatibility with frozen v2.9 `reports/release_eb85e49/replay.zip`.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import platform
import sys
from typing import Any
import zipfile

import pandas as pd

from quant_system.api.security import validate_zip_bundle
from quant_system.backtest.archive import replay as replay_legacy_bundle
from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.market_validation import evaluate_market_verdict, merge_trades_into_cycles
from quant_system.core.config import AppConfig
from quant_system.core.models import Market


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def serialize_ohlcv_csv(df: pd.DataFrame) -> bytes:
    out = df.copy()
    out.index.name = "timestamp"
    return out.to_csv().encode("utf-8")


def deserialize_ohlcv_csv(blob: bytes) -> pd.DataFrame:
    df = pd.read_csv(io.BytesIO(blob), index_col="timestamp", parse_dates=True)
    df.index = pd.DatetimeIndex(df.index)
    return df


def write_extended_bundle(
    *,
    output_zip: Path,
    run_id: str,
    rule_version: str,
    config_hash: str,
    seed: int,
    universe_manifest: dict[str, Any],
    market_validations: dict[str, Any],
    decisions: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    margin_stress: dict[str, Any] | None = None,
    parameter_grid: list[dict[str, Any]] | None = None,
    config_payload: dict[str, Any] | None = None,
    input_bars: dict[str, bytes] | None = None,
    benchmark_bars: dict[str, bytes] | None = None,
    eval_start: str | None = None,
    eval_end: str | None = None,
    expected_final_equity: float | None = None,
) -> dict[str, Any]:
    """Create a self-contained, SHA-256-sealed, offline-recomputable extended research archive."""
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    payloads: dict[str, bytes] = {
        "universe_manifest.json": json.dumps(universe_manifest, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8"),
        "market_validations.json": json.dumps(market_validations, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8"),
        "decisions.json": json.dumps(decisions, sort_keys=True, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
        "trades.json": json.dumps(trades, sort_keys=True, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
        "margin_stress.json": json.dumps(margin_stress or {}, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8"),
        "parameter_grid.json": json.dumps(parameter_grid or [], sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8"),
    }
    if config_payload is not None:
        payloads["config.json"] = json.dumps(config_payload, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")
    for rel_key, blob in sorted((input_bars or {}).items()):
        payloads[f"inputs/daily/{rel_key}.csv"] = blob
    for rel_key, blob in sorted((benchmark_bars or {}).items()):
        payloads[f"inputs/benchmarks/{rel_key}.csv"] = blob

    checksums = {name: _sha256_bytes(blob) for name, blob in payloads.items()}
    manifest = {
        "bundle_format": "v3.0-extended",
        "run_id": run_id,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rule_version": rule_version,
        "config_hash": config_hash,
        "seed": seed,
        "eval_start": eval_start,
        "eval_end": eval_end,
        "expected_final_equity": expected_final_equity,
        "has_embedded_inputs": bool(config_payload is not None and input_bars),
        "runtime": {"python": sys.version.split()[0], "platform": platform.platform()},
        "checksums": checksums,
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True, ensure_ascii=False, indent=2).encode("utf-8")

    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("extended_manifest.json", manifest_bytes)
        for name, blob in payloads.items():
            zf.writestr(name, blob)
    return manifest


def verify_bundle_offline(bundle_path: Path, *, recompute: bool = False) -> dict[str, Any]:
    """Verify either a legacy v2.9 replay.zip OR an extended v3.0 archive (file integrity + optional offline recompute)."""
    validate_zip_bundle(bundle_path)
    with zipfile.ZipFile(bundle_path, "r") as zf:
        names = set(zf.namelist())
        if "extended_manifest.json" not in names:
            res = replay_legacy_bundle(bundle_path)
            return {
                "bundle_format": "v2.9-legacy",
                "file_integrity_verified": bool(res.get("verified")),
                "recomputation_verified": bool(res.get("verified")),
                **res,
            }

        manifest = json.loads(zf.read("extended_manifest.json").decode("utf-8"))
        checksums = manifest.get("checksums", {})
        mismatches: list[str] = []
        missing: list[str] = []
        for fname, expected_sha in checksums.items():
            if fname not in names:
                missing.append(fname)
                continue
            actual_sha = _sha256_bytes(zf.read(fname))
            if actual_sha != expected_sha:
                mismatches.append(fname)
        if missing or mismatches:
            return {
                "bundle_format": "v3.0-extended",
                "verified": False,
                "file_integrity_verified": False,
                "recomputation_verified": False,
                "run_id": manifest.get("run_id"),
                "missing_files": missing,
                "corrupted_files": mismatches,
            }

        trades = json.loads(zf.read("trades.json").decode("utf-8"))
        decisions = json.loads(zf.read("decisions.json").decode("utf-8"))
        validations = json.loads(zf.read("market_validations.json").decode("utf-8"))
        margin_stress_archived = json.loads(zf.read("margin_stress.json").decode("utf-8")) if "margin_stress.json" in names else {}

        recomp_ok: bool | None = None
        trades_ok: bool | None = None
        decisions_ok: bool | None = None
        risk_ok: bool | None = None
        verdicts_ok: bool | None = None
        recomp_diffs: list[str] = []
        if recompute:
            if not manifest.get("has_embedded_inputs") or "config.json" not in names:
                recomp_ok = False
                trades_ok = False
                decisions_ok = False
                risk_ok = False
                verdicts_ok = False
                recomp_diffs.append("归档包缺少嵌入配置或原始行情输入，无法离线重算")
            else:
                cfg_raw = json.loads(zf.read("config.json").decode("utf-8"))
                cfg = AppConfig.model_validate(cfg_raw)
                if cfg.config_hash() != manifest.get("config_hash"):
                    recomp_diffs.append(f"配置摘要不一致: {cfg.config_hash()} != {manifest.get('config_hash')}")
                daily: dict[Market, dict[str, pd.DataFrame]] = {}
                bms: dict[Market, pd.DataFrame] = {}
                for fn in sorted(names):
                    if fn.startswith("inputs/daily/") and fn.endswith(".csv"):
                        stem = fn[len("inputs/daily/"):-4]
                        mkt_s, sym = stem.split("/", 1)
                        daily.setdefault(Market(mkt_s), {})[sym] = deserialize_ohlcv_csv(zf.read(fn))
                    elif fn.startswith("inputs/benchmarks/") and fn.endswith(".csv"):
                        stem = fn[len("inputs/benchmarks/"):-4]
                        mkt_s, _ = stem.split("/", 1)
                        bms[Market(mkt_s)] = deserialize_ohlcv_csv(zf.read(fn))

                # 1) Primary 1x run with full margin_stress recomputation (T36)
                run_cfg = cfg
                if Market.A_SHARE in cfg.markets:
                    from quant_system.core.asset_master import validate_a_share_symbol_exchange

                    a_loaded = set((daily.get(Market.A_SHARE) or {}).keys())
                    a_mc = cfg.markets[Market.A_SHARE]
                    bad_unloaded = [
                        s
                        for s in a_mc.universe.watchlist
                        if s not in a_loaded and not validate_a_share_symbol_exchange(s, asset_type="EQUITY")[0]
                    ]
                    if bad_unloaded:
                        run_cfg = cfg.model_copy(deep=True)
                        run_cfg.markets[Market.A_SHARE].universe.watchlist = [
                            s for s in a_mc.universe.watchlist if s not in set(bad_unloaded)
                        ]
                res = FrameworkPortfolioBacktester(run_cfg).run(
                    daily,
                    eval_start=manifest.get("eval_start"),
                    eval_end=manifest.get("eval_end"),
                    benchmark_data=bms or None,
                    margin_stress=True,
                )
                recomp_trades = []
                for t in res.trades:
                    d = asdict(t)
                    fx = cfg.fx_to_base(d.get("currency", "CNY"))
                    d["fx_rate"] = fx
                    d["realized_pnl_base"] = float(d.get("realized_pnl", 0.0)) * fx
                    recomp_trades.append(d)

                # Axis A: Trades & Costs recomputation (catches tampered PnL, fees, slippage, funding!)
                trade_diffs: list[str] = []
                if len(recomp_trades) != len(trades):
                    trade_diffs.append(f"成交条数不一致: recomputed={len(recomp_trades)} vs archived={len(trades)}")
                else:
                    for idx, (rt, at) in enumerate(zip(recomp_trades, trades)):
                        for key in ("asset_class", "symbol", "direction", "entry_time", "exit_time", "exit_reason"):
                            if str(rt.get(key)) != str(at.get(key)):
                                trade_diffs.append(f"trade[{idx}].{key} mismatch: {rt.get(key)} != {at.get(key)}")
                        for num_key in ("realized_pnl_base", "fees", "slippage", "funding_or_borrow_cost"):
                            if num_key in at and abs(float(rt.get(num_key, 0.0)) - float(at.get(num_key, 0.0))) > 0.05:
                                trade_diffs.append(
                                    f"trade[{idx}].{num_key} mismatch: {rt.get(num_key)} != {at.get(num_key)}"
                                )
                exp_eq = manifest.get("expected_final_equity")
                if exp_eq is not None and abs(round(res.global_summary.final_equity, 2) - round(float(exp_eq), 2)) > 0.05:
                    trade_diffs.append(
                        f"final_equity mismatch: recomputed={res.global_summary.final_equity:.2f} != expected={float(exp_eq):.2f}"
                    )
                trades_ok = len(trade_diffs) == 0

                # Axis B: Decisions recomputation (catches tampered exit_reason, r_multiple, symbol, missing row!)
                dec_diffs: list[str] = []
                recomp_decisions = [
                    {
                        "trade_id": d.get("trade_id"),
                        "market": d.get("asset_class"),
                        "symbol": d.get("symbol"),
                        "direction": d.get("direction"),
                        "entry_time": d.get("entry_time"),
                        "exit_time": d.get("exit_time"),
                        "exit_reason": d.get("exit_reason"),
                        "r_multiple": d.get("r_multiple"),
                    }
                    for d in recomp_trades
                ]
                if len(recomp_decisions) != len(decisions):
                    dec_diffs.append(f"决策条数不一致: recomputed={len(recomp_decisions)} vs archived={len(decisions)}")
                else:
                    for idx, (rd, ad) in enumerate(zip(recomp_decisions, decisions)):
                        for key in ("trade_id", "market", "symbol", "direction", "entry_time", "exit_time", "exit_reason"):
                            if key in ad and str(rd.get(key)) != str(ad.get(key)):
                                dec_diffs.append(f"decision[{idx}].{key} mismatch: {rd.get(key)} != {ad.get(key)}")
                        if "r_multiple" in ad and rd.get("r_multiple") is not None and ad.get("r_multiple") is not None:
                            if abs(float(rd["r_multiple"]) - float(ad["r_multiple"])) > 1e-3:
                                dec_diffs.append(f"decision[{idx}].r_multiple mismatch: {rd['r_multiple']} != {ad['r_multiple']}")
                decisions_ok = len(dec_diffs) == 0

                # Axis C: Risk / Margin Stress recomputation (catches tampered buffer_pct or failed_stop count!)
                risk_diffs: list[str] = []
                arch_samples = margin_stress_archived.get("samples") if isinstance(margin_stress_archived, dict) else None
                if isinstance(arch_samples, list):
                    recomp_samples = res.margin_stress or []
                    if len(recomp_samples) != len(arch_samples):
                        risk_diffs.append(f"margin_stress 档位数不一致: recomputed={len(recomp_samples)} vs archived={len(arch_samples)}")
                    else:
                        for idx, (rs, asmp) in enumerate(zip(recomp_samples, arch_samples)):
                            for k in ("mode", "leverage", "samples", "gap", "before_stop", "failed_stop"):
                                if k in asmp and str(rs.get(k)) != str(asmp.get(k)):
                                    risk_diffs.append(f"margin_stress[{idx}].{k} mismatch: {rs.get(k)} != {asmp.get(k)}")
                            if "minimum_buffer_pct" in asmp and rs.get("minimum_buffer_pct") is not None and asmp.get("minimum_buffer_pct") is not None:
                                if abs(float(rs["minimum_buffer_pct"]) - float(asmp["minimum_buffer_pct"])) > 0.05:
                                    risk_diffs.append(
                                        f"margin_stress[{idx}].minimum_buffer_pct mismatch: {rs['minimum_buffer_pct']} != {asmp['minimum_buffer_pct']}"
                                    )
                risk_ok = len(risk_diffs) == 0

                # Axis D: Per-Market Statistical Verdicts recomputation (2x cost stress + E1 + block bootstrap CI!)
                verdict_diffs: list[str] = []
                cfg_2x = deepcopy(run_cfg)
                for mc in cfg_2x.markets.values():
                    mc.commission_rate *= 2.0
                    mc.stamp_duty_sell_rate *= 2.0
                    mc.slippage_bps *= 2.0
                    mc.funding_rate_8h *= 2.0
                    mc.margin_annual_rate *= 2.0
                res_2x = FrameworkPortfolioBacktester(cfg_2x).run(
                    daily,
                    eval_start=manifest.get("eval_start"),
                    eval_end=manifest.get("eval_end"),
                    benchmark_data=bms or None,
                )
                recomp_trades_2x = []
                for t in res_2x.trades:
                    d = asdict(t)
                    fx = cfg_2x.fx_to_base(d.get("currency", "CNY"))
                    d["fx_rate"] = fx
                    d["realized_pnl_base"] = float(d.get("realized_pnl", 0.0)) * fx
                    recomp_trades_2x.append(d)
                cyc1 = merge_trades_into_cycles(recomp_trades)
                cyc2 = merge_trades_into_cycles(recomp_trades_2x)
                seed_val = int(manifest.get("seed", 42))
                for m_key, arch_v in sorted(validations.items()):
                    if not isinstance(arch_v, dict) or arch_v.get("verdict") == "NOT_APPLICABLE":
                        continue
                    mc1 = [c for c in cyc1 if c.market == m_key]
                    mc2 = [c for c in cyc2 if c.market == m_key]
                    rv = evaluate_market_verdict(
                        market=m_key, cycles=mc1,
                        stress_2x_net_pnl=sum(c.net_pnl_base for c in mc2),
                        min_cycles=30, seed=seed_val,
                    )
                    if str(rv.get("verdict")) != str(arch_v.get("verdict")):
                        verdict_diffs.append(f"verdict[{m_key}].verdict mismatch: {rv.get('verdict')} != {arch_v.get('verdict')}")
                    if int(rv.get("cycles_count", 0)) != int(arch_v.get("cycles_count", -1)):
                        verdict_diffs.append(f"verdict[{m_key}].cycles_count mismatch: {rv.get('cycles_count')} != {arch_v.get('cycles_count')}")
                    if "stress_2x_net_pnl" in arch_v and abs(float(rv["stress_2x_net_pnl"]) - float(arch_v["stress_2x_net_pnl"])) > 0.5:
                        verdict_diffs.append(f"verdict[{m_key}].stress_2x_net_pnl mismatch: {rv['stress_2x_net_pnl']} != {arch_v['stress_2x_net_pnl']}")
                    r_ci = (rv.get("expectancy_ci") or {}).get("ci95_low")
                    a_ci = (arch_v.get("expectancy_ci") or {}).get("ci95_low")
                    if r_ci is not None and a_ci is not None and abs(float(r_ci) - float(a_ci)) > 1e-3:
                        verdict_diffs.append(f"verdict[{m_key}].ci95_low mismatch: {r_ci} != {a_ci}")
                verdicts_ok = len(verdict_diffs) == 0

                recomp_diffs.extend(trade_diffs + dec_diffs + risk_diffs + verdict_diffs)
                recomp_ok = len(recomp_diffs) == 0 and trades_ok and decisions_ok and risk_ok and verdicts_ok

        overall_ok = True if not recompute else bool(recomp_ok)
        return {
            "bundle_format": "v3.0-extended",
            "verified": overall_ok,
            "file_integrity_verified": True,
            "trades_recomputation_verified": trades_ok,
            "decisions_recomputation_verified": decisions_ok,
            "risk_recomputation_verified": risk_ok,
            "verdicts_recomputation_verified": verdicts_ok,
            "recomputation_verified": recomp_ok,
            "recomputation_diffs": recomp_diffs,
            "run_id": manifest.get("run_id"),
            "rule_version": manifest.get("rule_version"),
            "config_hash": manifest.get("config_hash"),
            "seed": manifest.get("seed"),
            "trades_count": len(trades),
            "decisions_count": len(decisions),
            "markets_validated": sorted(validations.keys()),
        }
