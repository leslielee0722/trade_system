"""Local Parquet + DuckDB data warehouse for fast cached multi-market backtesting."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import duckdb
import pandas as pd

from quant_system.core.models import Market, Timeframe
from quant_system.data.providers import (
    AShareAkShareProvider,
    CryptoCCXTProvider,
    DataProvider,
    MacroLiquidityProvider,
    USStockYFinanceProvider,
    normalize_ohlcv,
)

logger = logging.getLogger(__name__)


def _safe_symbol(symbol: str) -> str:
    return symbol.replace("/", "_").replace(".", "_").replace("^", "_")


class DataWarehouse:
    """Manages local Parquet caches and incremental fetching across A-share, US, BTC, and Macro."""

    def __init__(
        self,
        data_dir: str | Path = "data_store",
        providers: dict[Market, DataProvider] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.providers: dict[Market, DataProvider] = providers or {
            Market.A_SHARE: AShareAkShareProvider(),
            Market.US_STOCK: USStockYFinanceProvider(),
            Market.BTC: CryptoCCXTProvider(),
        }
        self.macro_provider = MacroLiquidityProvider()

    def _parquet_path(self, market: Market, symbol: str, timeframe: Timeframe) -> Path:
        folder = self.data_dir / market.value.lower() / timeframe.value.lower()
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{_safe_symbol(symbol)}.parquet"

    def save_ohlcv(self, market: Market, symbol: str, df: pd.DataFrame, timeframe: Timeframe = Timeframe.D1) -> Path:
        norm = normalize_ohlcv(df)
        path = self._parquet_path(market, symbol, timeframe)
        norm.to_parquet(path)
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
        if path.exists() and not refresh:
            try:
                cached = normalize_ohlcv(pd.read_parquet(path))
                if not cached.empty:
                    covers_start = cached.index.min() <= start_dt + pd.Timedelta(days=10)
                    covers_end = cached.index.max() >= end_dt - pd.Timedelta(days=5)
                    if covers_start and covers_end:
                        return cached.loc[(cached.index >= start_dt) & (cached.index <= end_dt)]
            except Exception as exc:
                logger.warning("Cache read failed for %s: %s", path, exc)

        provider = self.providers[market]
        fetched = provider.fetch_ohlcv(symbol=symbol, start=start_dt, end=end_dt, timeframe=timeframe)
        if not fetched.empty:
            merged = normalize_ohlcv(pd.concat([cached, fetched])) if not cached.empty else fetched
            merged.to_parquet(path)
            return merged.loc[(merged.index >= start_dt) & (merged.index <= end_dt)]
        if not cached.empty:
            return cached.loc[(cached.index >= start_dt) & (cached.index <= end_dt)]
        return normalize_ohlcv(pd.DataFrame())

    def load_macro(
        self,
        start: str | datetime,
        end: str | datetime | None = None,
        refresh: bool = False,
    ) -> pd.DataFrame:
        start_dt = pd.Timestamp(start)
        end_dt = pd.Timestamp(end) if end is not None else pd.Timestamp.now().normalize()
        folder = self.data_dir / "macro"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "macro_liquidity.parquet"

        if path.exists() and not refresh:
            try:
                cached = pd.read_parquet(path)
                if not cached.empty and cached.index.min() <= start_dt + pd.Timedelta(days=10) and cached.index.max() >= end_dt - pd.Timedelta(days=5):
                    return cached.loc[(cached.index >= start_dt) & (cached.index <= end_dt)]
            except Exception:
                pass

        df = self.macro_provider.fetch_macro_frame(start=start_dt, end=end_dt)
        if not df.empty:
            df.to_parquet(path)
        return df

    def query_sql(self, sql: str) -> pd.DataFrame:
        """Run ad-hoc DuckDB analytical SQL directly over cached Parquet files."""
        return duckdb.sql(sql).df()
