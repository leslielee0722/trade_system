"""Reproducible research bundles. Replay never reads credentials or updates the live warehouse."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

import pandas as pd

from quant_system.backtest.inputs import load_inputs
from quant_system.core.config import AppConfig
from quant_system.core.models import Market, Timeframe
from quant_system.data.provenance import canonical_json, capture, digest


def run_directory(folder, run_id):
    if not isinstance(run_id, str) or not re.fullmatch("[0-9a-f]{32}", run_id):
        raise ValueError("无效的研究编号")
    return Path(folder) / "research_runs" / run_id


def publish(cfg, inputs, result, record):
    from quant_system.backtest.framework_research import export_trades_csv

    folder = Path(cfg.system.reports_dir)
    destination = run_directory(folder, record["run_id"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as scratch:
        stage = Path(scratch) / "bundle"
        stage.mkdir(mode=0o700)
        trades = export_trades_csv(result.trades, stage / "trades.csv").read_bytes()
        meta = {
            "format": 1,
            "inputs": inputs.manifest,
            "config": cfg.model_dump(mode="json"),
            "commit": record["git_commit"],
            "config_hash": cfg.config_hash(),
            "trades_sha256": digest(trades),
            "final_equity": result.global_summary.final_equity,
            "margin_stress": result.margin_stress,
        }
        with ZipFile(stage / "replay.zip", "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", canonical_json(meta))
            archive.writestr("trades.csv", trades)
            for key, raw in inputs.frames.items():
                archive.writestr(inputs.manifest["series"][key]["file"], raw)
        stage.rename(destination)
    record.update(
        data_hash=inputs.manifest["data_hash"],
        venue=inputs.manifest["venue"],
        trades_sha256=meta["trades_sha256"],
        replay=True,
    )


class FrozenBars:
    def __init__(self, archive, manifest):
        self.archive = archive
        self.manifest = manifest

    def load_ohlcv(self, market, symbol, *, timeframe, **kwargs):
        key = f"{market.value}/{symbol}/{timeframe.value}"
        info = self.manifest["series"][key]
        raw = self.archive.read(info["file"])
        if digest(raw) != info["sha256"]:
            raise ValueError(f"{key} 行情校验失败")
        df = pd.read_csv(io.BytesIO(raw), dtype=str)
        df.index = pd.to_datetime(df.pop("timestamp_ns").astype("int64"), unit="ns")
        df = df.astype("float64")
        df.index.name = "timestamp"
        ranges = info["source_ranges"]
        labels = []
        for n, (start, source) in enumerate(ranges):
            end = ranges[n + 1][0] if n + 1 < len(ranges) else len(df)
            if start != len(labels) or not start < end <= len(df):
                raise ValueError("行情来源区间无效")
            labels.extend([source] * (end - start))
        df["bar_source"] = labels
        return df


def replay(bundle):
    from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
    from quant_system.backtest.framework_research import export_trades_csv

    try:
        with ZipFile(bundle) as archive:
            files = archive.infolist()
            if (
                len(files) > 500
                or sum(f.file_size for f in files) > 256 * 1024**2
                or len(set(archive.namelist())) != len(files)
            ):
                raise ValueError("复现包体积超限或文件重复")
            meta = json.loads(archive.read("manifest.json"))
            cfg = AppConfig.model_validate(meta["config"])
            if meta["format"] != 1 or cfg.config_hash() != meta["config_hash"]:
                raise ValueError("配置或文件版本不匹配")
            m = meta["inputs"]
            inputs = load_inputs(
                cfg,
                FrozenBars(archive, m),
                m["start"],
                m["end"],
                venue=m["venue"],
                as_of=m["as_of"],
            )
            if (
                inputs.manifest != m
                or digest(archive.read("trades.csv")) != meta["trades_sha256"]
            ):
                raise ValueError("行情、上市范围或成交表发生变化")
    except (KeyError, BadZipFile, TypeError, IndexError) as exc:
        raise ValueError("复现包不完整") from exc
    result = FrameworkPortfolioBacktester(cfg).run(
        inputs.daily,
        inputs.execution,
        eval_start=m["start"],
        eval_end=m["end"],
        benchmark_data=inputs.benchmarks,
        margin_stress=True,
    )
    with TemporaryDirectory() as tmp:
        sha = digest(
            export_trades_csv(result.trades, Path(tmp) / "trades.csv").read_bytes()
        )
    if (
        sha != meta["trades_sha256"]
        or result.global_summary.final_equity != meta["final_equity"]
        or result.margin_stress != meta["margin_stress"]
    ):
        raise ValueError("复现失败，请核对代码版本和依赖")
    return {
        "verified": True,
        "commit": meta["commit"],
        "data_hash": m["data_hash"],
        "trades_sha256": sha,
        "trades": len(result.trades),
        "final_equity": meta["final_equity"],
    }


def compare_cache(warehouse, manifest):
    """Compare only the recorded window, never trigger provider requests."""
    changed = []
    for key, info in manifest["series"].items():
        m, sym, tf = (
            Market(info["market"]),
            info["symbol"],
            Timeframe(info["timeframe"]),
        )
        try:
            df = warehouse.cached_ohlcv(m, sym, tf)
            df = df.loc[manifest["since"] : info["last"]]
            current, _ = capture(df, m, sym, tf)
            reason = (
                "prices"
                if current["sha256"] != info["sha256"]
                else "source"
                if current["source_ranges"] != info["source_ranges"]
                else None
            )
        except (OSError, ValueError, KeyError, TypeError):
            reason = "missing"
        if reason:
            changed.append({"key": key, "reason": reason})
    return {
        "data_hash": manifest["data_hash"],
        "checked": len(manifest["series"]),
        "changed": changed,
    }
