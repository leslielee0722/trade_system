"""Crypto (BTC) data provider powered by CCXT with automatic yfinance full-history backfill."""

from __future__ import annotations

import logging
from datetime import datetime

import pandas as pd

from quant_system.core.models import Market, Timeframe
from quant_system.core.registry import provider_registry
from quant_system.data.providers.base import DataProvider, normalize_ohlcv

logger = logging.getLogger(__name__)

TF_MAP = {
    Timeframe.H1: "1h",
    Timeframe.H4: "4h",
    Timeframe.D1: "1d",
    Timeframe.W1: "1w",
}


@provider_registry.register("crypto_ccxt")
class CryptoCCXTProvider(DataProvider):
    market = Market.BTC

    def __init__(self, exchanges: list[str] | None = None) -> None:
        self.exchanges = exchanges or ["okx", "binance", "bybit", "kraken"]

    def _fetch_via_exchange(
        self,
        exchange_id: str,
        symbol: str,
        start_ms: int,
        end_ms: int,
        tf_str: str,
    ) -> pd.DataFrame:
        import ccxt

        ex_cls = getattr(ccxt, exchange_id)
        ex = ex_cls({"enableRateLimit": True, "timeout": 12000})
        all_rows: list[list[float]] = []
        since = start_ms
        limit = 500
        query_sym = "BTC/USD" if exchange_id == "kraken" and symbol == "BTC/USDT" else symbol

        for _ in range(40):
            batch = ex.fetch_ohlcv(query_sym, timeframe=tf_str, since=since, limit=limit)
            if not batch:
                break
            all_rows.extend(batch)
            last_ts = int(batch[-1][0])
            if last_ts >= end_ms or len(batch) < 2:
                break
            next_since = last_ts + 1
            if next_since <= since:
                break
            since = next_since

        if not all_rows:
            return normalize_ohlcv(pd.DataFrame())
        df = pd.DataFrame(all_rows, columns=["timestamp", "open", "high", "low", "close", "volume"])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
        df["turnover"] = df["close"] * df["volume"]
        df = normalize_ohlcv(df)
        return df.loc[(df.index >= pd.Timestamp(start_ms, unit="ms")) & (df.index <= pd.Timestamp(end_ms, unit="ms"))]

    def _fetch_yfinance(self, symbol: str, start_dt: pd.Timestamp, end_dt: pd.Timestamp, timeframe: Timeframe) -> pd.DataFrame:
        import yfinance as yf

        yf_sym = symbol.replace("/USDT", "-USD").replace("/", "-")
        interval = "1d" if timeframe == Timeframe.D1 else "60m"
        df = yf.download(
            yf_sym,
            start=start_dt.strftime("%Y-%m-%d"),
            end=(end_dt + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
            interval=interval,
            auto_adjust=True,
            progress=False,
        )
        return normalize_ohlcv(df)

    def fetch_ohlcv(
        self,
        symbol: str,
        start: str | datetime,
        end: str | datetime | None = None,
        timeframe: Timeframe = Timeframe.D1,
    ) -> pd.DataFrame:
        start_dt = pd.Timestamp(start)
        end_dt = pd.Timestamp(end) if end is not None else pd.Timestamp.now()
        start_ms = int(start_dt.timestamp() * 1000)
        end_ms = int(end_dt.timestamp() * 1000)
        tf_str = TF_MAP.get(timeframe, "1d")

        ccxt_df = normalize_ohlcv(pd.DataFrame())
        for ex_id in self.exchanges:
            try:
                df = self._fetch_via_exchange(ex_id, symbol, start_ms, end_ms, tf_str)
                if not df.empty:
                    ccxt_df = df
                    break
            except Exception as exc:
                logger.warning("CCXT %s failed for %s: %s", ex_id, symbol, exc)

        # If CCXT returned complete history covering requested start, use it directly
        if not ccxt_df.empty and ccxt_df.index.min() <= start_dt + pd.Timedelta(days=30):
            return ccxt_df

        # Otherwise backfill earlier daily history cleanly via yfinance BTC-USD (e.g. Kraken caps at 720 bars)
        try:
            yf_df = self._fetch_yfinance(symbol, start_dt, end_dt, timeframe)
            if not yf_df.empty:
                if not ccxt_df.empty:
                    # Prefer CCXT for the most recent range, yfinance for historical backfill
                    merged = normalize_ohlcv(pd.concat([yf_df, ccxt_df]))
                    return merged.loc[(merged.index >= start_dt) & (merged.index <= end_dt)]
                return yf_df
        except Exception as exc:
            logger.error("Crypto fallback yfinance failed for %s: %s", symbol, exc)

        return ccxt_df
