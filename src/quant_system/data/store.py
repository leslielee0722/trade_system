"""Local Parquet + DuckDB data warehouse for fast cached multi-market backtesting & live scanning."""

from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

from quant_system.core.models import Market, Timeframe
from quant_system.data.providers import (
    AShareAkShareProvider,
    CommodityOKXSwapProvider,
    CryptoCCXTProvider,
    DataProvider,
    USStockYFinanceProvider,
    normalize_ohlcv,
)
from quant_system.data.pit_a_share import audit_and_record_qfq_revision
from quant_system.data.quality import DataLineageStore, DataQualityReport, DataQualityValidator

logger = logging.getLogger(__name__)


def _safe_symbol(symbol: str) -> str:
    return symbol.replace("/", "_").replace(".", "_").replace("^", "_")


class DataWarehouse:
    """Manages local Parquet caches and incremental fetching across A-share, US Stock, and BTC."""

    def __init__(
        self,
        data_dir: str | Path = "data_store",
        providers: dict[Market, DataProvider] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        default_providers: dict[Market, DataProvider] = {
            Market.A_SHARE: AShareAkShareProvider(),
            Market.US_STOCK: USStockYFinanceProvider(),
            Market.COMMODITY: CommodityOKXSwapProvider(),
            Market.BTC: CryptoCCXTProvider(),
        }
        if providers is not None:
            default_providers.update(providers)
        self.providers: dict[Market, DataProvider] = default_providers
        self.lineage = DataLineageStore(self.data_dir / "lineage.json")
        self.validator = DataQualityValidator()

    def _parquet_path(self, market: Market, symbol: str, timeframe: Timeframe) -> Path:
        folder = self.data_dir / market.value.lower() / timeframe.value.lower()
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{_safe_symbol(symbol)}.parquet"

    def cached_ohlcv(self,market,symbol,timeframe):
        path=self.data_dir/market.value.lower()/timeframe.value.lower()/f"{_safe_symbol(symbol)}.parquet"
        return normalize_ohlcv(pd.read_parquet(path))

    def _atomic_write_parquet(self, df: pd.DataFrame, path: Path) -> None:
        """P1-10: Write Parquet atomically via per-write unique tmp file + os.replace (thread-safe)."""
        tmp_path = path.with_suffix(f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}.parquet")
        df.to_parquet(tmp_path)
        os.replace(tmp_path, path)

    def save_ohlcv(self, market: Market, symbol: str, df: pd.DataFrame, timeframe: Timeframe = Timeframe.D1) -> Path:
        norm = normalize_ohlcv(df)
        path = self._parquet_path(market, symbol, timeframe)
        self._atomic_write_parquet(norm, path)
        return path

    def load_ohlcv(
        self,
        market: Market,
        symbol: str,
        start: str | datetime,
        end: str | datetime | None = None,
        timeframe: Timeframe = Timeframe.D1,
        refresh: bool = False,
    ) -> pd.DataFrame:
        start_dt = pd.Timestamp(start)
        end_dt = pd.Timestamp(end) if end is not None else pd.Timestamp.now().normalize()
        path = self._parquet_path(market, symbol, timeframe)

        cached = pd.DataFrame()
        if path.exists():
            try:
                cached = normalize_ohlcv(pd.read_parquet(path))
                if not cached.empty and not refresh:
                    covers_start = cached.index.min() <= start_dt + pd.Timedelta(days=10)
                    covers_end = cached.index.max() >= end_dt - pd.Timedelta(days=5)
                    if covers_start and covers_end:
                        return cached.loc[(cached.index >= start_dt) & (cached.index <= end_dt)]
            except Exception as exc:
                logger.warning("Cache read failed for %s: %s", path, exc)

        provider = self.providers[market]
        fetched = provider.fetch_ohlcv(symbol=symbol, start=start_dt, end=end_dt, timeframe=timeframe)
        if (
            refresh and market == Market.A_SHARE and timeframe == Timeframe.D1
            and type(provider) is AShareAkShareProvider
        ):
            from quant_system.data.sse_close import extend_close

            fetched = extend_close(self.data_dir, symbol, end_dt, cached, fetched)
        if not fetched.empty:
            if not cached.empty:
                if market == Market.A_SHARE and timeframe == Timeframe.D1:
                    audit_and_record_qfq_revision(
                        cached,
                        fetched,
                        symbol=symbol,
                        data_dir=self.data_dir,
                    )
                # F28: If refreshing pure OKX SWAP bars, purge any legacy yfinance stock/futures proxy rows from cache!
                cached_clean = cached
                if (
                    market in {Market.US_STOCK, Market.COMMODITY, Market.BTC}
                    and "bar_source" in fetched.columns
                    and "bar_source" in cached.columns
                    and fetched["bar_source"].astype(str).str.lower().eq("okx:swap").all()
                ):
                    cached_clean = cached.loc[
                        ~cached["bar_source"].fillna("").astype(str).str.lower().str.startswith("yfinance:")
                    ]
                # Merge old history with refreshed bars; refreshed rows override overlapping timestamps
                combined = pd.concat([cached_clean, fetched])
                combined = combined[~combined.index.duplicated(keep="last")].sort_index()
                merged = normalize_ohlcv(combined)
            else:
                merged = normalize_ohlcv(fetched)
            self._atomic_write_parquet(merged, path)
            self.lineage.record(market, symbol, type(provider).__name__, merged)
            return merged.loc[(merged.index >= start_dt) & (merged.index <= end_dt)]
        if not cached.empty:
            return cached.loc[(cached.index >= start_dt) & (cached.index <= end_dt)]
        return normalize_ohlcv(pd.DataFrame())

    def query_sql(self, sql: str) -> pd.DataFrame:
        """Run ad-hoc DuckDB analytical SQL directly over cached Parquet files."""
        return duckdb.sql(sql).df()

    def run_quality_audit(self, market_symbols: dict[Market, list[str]]) -> dict[str, Any]:
        """Audit cached Parquet files across all markets and return health summary + per-symbol reports."""
        reports: list[DataQualityReport] = []
        for m, syms in market_symbols.items():
            for sym in syms:
                path = self._parquet_path(m, sym, Timeframe.D1)
                df = normalize_ohlcv(pd.read_parquet(path)) if path.exists() else pd.DataFrame()
                reports.append(self.validator.validate_dataframe(m, sym, df))
        healthy = sum(1 for r in reports if r.status == "HEALTHY")
        warn = sum(1 for r in reports if r.status == "WARNING")
        crit = sum(1 for r in reports if r.status == "CRITICAL")
        overall = "CRITICAL" if crit > 0 else ("WARNING" if warn > 0 else "HEALTHY")
        return {
            "overall_status": overall,
            "total_symbols": len(reports),
            "healthy_count": healthy,
            "warning_count": warn,
            "critical_count": crit,
            "checked_at": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
            "reports": [r.__dict__ for r in reports],
            "lineage": self.lineage.list_all(),
        }
