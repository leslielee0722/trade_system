"""Automated Data Quality Validation & Data Lineage tracking (P1)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4

import pandas as pd

from quant_system.core.models import Market
from quant_system.data.provenance import digest, encode


@dataclass
class DataQualityReport:
    market: str
    symbol: str
    status: str  # "HEALTHY" / "WARNING" / "CRITICAL"
    bars_count: int
    start_date: str
    end_date: str
    stale_days: int
    missing_gap_count: int
    duplicate_timestamps: int
    zero_volume_bars: int
    extreme_jump_bars: int
    invalid_ohlc_bars: int
    issues: list[str] = field(default_factory=list)


class DataQualityValidator:
    """Checks OHLCV series for missing gaps, duplicates, stale feeds, price anomalies, and bad OHLC geometry."""

    def validate_dataframe(
        self,
        market: Market,
        symbol: str,
        df: pd.DataFrame,
        as_of: pd.Timestamp | None = None,
    ) -> DataQualityReport:
        now_ts = (as_of or pd.Timestamp.now()).normalize()
        if df is None or df.empty:
            return DataQualityReport(
                market=market.value,
                symbol=symbol,
                status="CRITICAL",
                bars_count=0,
                start_date="-",
                end_date="-",
                stale_days=999,
                missing_gap_count=0,
                duplicate_timestamps=0,
                zero_volume_bars=0,
                extreme_jump_bars=0,
                invalid_ohlc_bars=0,
                issues=["数据为空或未成功拉取"],
            )

        idx = df.index
        dup_count = int(idx.duplicated().sum())
        clean = df[~idx.duplicated(keep="last")].sort_index()
        start_str = str(clean.index.min().date())
        end_ts = clean.index.max()
        end_str = str(end_ts.date())
        stale_days = max(0, int((now_ts - end_ts.normalize()).days))

        # Gap detection: >10 calendar days for A-share (Chinese New Year), >6 for US, >3 for 24x7 BTC
        max_gap = 12 if market == Market.A_SHARE else (6 if market == Market.US_STOCK else 3)
        diffs = clean.index.to_series().diff().dt.days.fillna(0)
        missing_gaps = int((diffs > max_gap).sum())

        # Invalid OHLC geometry or non-positive prices
        invalid_ohlc = int(
            (
                (clean["close"] <= 0)
                | (clean["open"] <= 0)
                | (clean["high"] < clean["low"])
                | (clean["high"] < clean["close"])
                | (clean["low"] > clean["close"])
            ).sum()
        )

        # Extreme single-day price jumps (>35% for A-share/US, >55% for BTC) -> possible unadjusted split or corrupt tick
        jump_limit = 0.55 if market == Market.BTC else 0.35
        abs_ret = clean["close"].pct_change().abs().fillna(0.0)
        extreme_jumps = int((abs_ret > jump_limit).sum())

        # Zero volume bars (exclude indices where volume can sometimes be 0)
        zero_vol = int((clean["volume"].fillna(0.0) <= 0).sum())

        issues: list[str] = []
        status = "HEALTHY"

        if invalid_ohlc > 0:
            issues.append(f"存在 {invalid_ohlc} 根异常 OHLC 几何/负价格K线")
            status = "CRITICAL"
        if dup_count > 0:
            issues.append(f"存在 {dup_count} 条重复时间戳")
            status = "WARNING" if status == "HEALTHY" else status
        if stale_days > (5 if market != Market.BTC else 2):
            issues.append(f"数据滞后 {stale_days} 天（最新日期 {end_str}）")
            status = "WARNING" if status == "HEALTHY" else status
        if missing_gaps > 0:
            issues.append(f"存在 {missing_gaps} 处超 {max_gap} 天交易日断档")
            status = "WARNING" if status == "HEALTHY" else status
        if extreme_jumps > 0:
            issues.append(f"存在 {extreme_jumps} 根单日异动 >{jump_limit * 100:.0f}%（请核查复权/拆股）")
            status = "WARNING" if status == "HEALTHY" else status
        if zero_vol > max(5, int(len(clean) * 0.05)):
            issues.append(f"存在 {zero_vol} 根零成交量K线")
            status = "WARNING" if status == "HEALTHY" else status

        return DataQualityReport(
            market=market.value,
            symbol=symbol,
            status=status,
            bars_count=len(clean),
            start_date=start_str,
            end_date=end_str,
            stale_days=stale_days,
            missing_gap_count=missing_gaps,
            duplicate_timestamps=dup_count,
            zero_volume_bars=zero_vol,
            extreme_jump_bars=extreme_jumps,
            invalid_ohlc_bars=invalid_ohlc,
            issues=issues,
        )


_lineage_lock = RLock()


class DataLineageStore:
    """Lightweight JSON lineage log recording source, fetch timestamp, row count, and content checksum."""

    def __init__(self, lineage_path: str | Path) -> None:
        self.path = Path(lineage_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def record(self, market: Market, symbol: str, source: str, df: pd.DataFrame) -> dict[str, Any]:
        key = f"{market.value}:{symbol}"
        checksum = ""
        if not df.empty:
            checksum = digest(encode(df))
        entry = {
            "market": market.value,
            "symbol": symbol,
            "source": source,
            "fetched_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "bars": len(df),
            "date_min": str(df.index.min().date()) if not df.empty else "-",
            "date_max": str(df.index.max().date()) if not df.empty else "-",
            "version_hash": checksum,
        }
        with _lineage_lock:
            data = self._load()
            data[key] = entry
            temp = self.path.with_suffix(f".{uuid4().hex}.tmp")
            try:
                temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                temp.replace(self.path)
            finally:
                temp.unlink(missing_ok=True)
        return entry

    def list_all(self) -> list[dict[str, Any]]:
        return list(self._load().values())
