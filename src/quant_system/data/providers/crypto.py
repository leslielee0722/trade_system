"""Crypto (BTC) data provider: direct OKX v5 public candles via curl_cffi (4H/1D multi-year) with CCXT & yfinance fallback."""

from __future__ import annotations

import logging
import os
import time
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

OKX_BAR_MAP = {
    Timeframe.H1: "1H",
    Timeframe.H4: "4H",
    Timeframe.D1: "1Dutc",
    Timeframe.W1: "1Wutc",
}


@provider_registry.register("crypto_ccxt")
class CryptoCCXTProvider(DataProvider):
    market = Market.BTC

    def __init__(self, exchanges: list[str] | None = None) -> None:
        self.exchanges = exchanges or ["okx", "binance", "bybit", "kraken"]

    def _fetch_via_okx_direct(
        self,
        symbol: str,
        start_dt: pd.Timestamp,
        end_dt: pd.Timestamp,
        timeframe: Timeframe,
    ) -> pd.DataFrame:
        """Fetch authentic OKX BTC-USDT-SWAP OHLCV directly via curl_cffi (fast, zero proxy required)."""
        from curl_cffi import requests as cffi_requests

        base = symbol.upper().replace("/", "-")
        inst_id = f"{base}-SWAP" if not base.endswith("-SWAP") else base
        bar = OKX_BAR_MAP.get(timeframe, "4H")
        start_ms = int(start_dt.timestamp() * 1000)
        end_ms = int(end_dt.timestamp() * 1000)

        proxy = os.environ.get("OKX_PROXY_URL") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
        proxies = {"http": proxy, "https": proxy} if proxy else None
        session = cffi_requests.Session(impersonate="chrome")

        rows: list[list[float]] = []
        # 1) Grab latest candles first (/market/candles returns up to 300 most recent bars)
        after_ms: int | None = None
        try:
            r0 = session.get(
                "https://www.okx.com/api/v5/market/candles",
                params={"instId": inst_id, "bar": bar, "limit": "300"},
                proxies=proxies,
                timeout=12,
            )
            payload0 = r0.json()
            batch0 = payload0.get("data", []) if payload0.get("code") == "0" else []
            for item in batch0:
                # OKX candle: [ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]
                ts_val = int(item[0])
                if len(item) >= 9 and str(item[8]) == "0":
                    # Skip unclosed live bar for deterministic close-confirmed signals
                    continue
                rows.append([ts_val, float(item[1]), float(item[2]), float(item[3]), float(item[4]), float(item[5]), float(item[7])])
            if batch0:
                after_ms = int(batch0[-1][0])
        except Exception as exc:
            logger.warning("OKX /market/candles failed for %s %s: %s", inst_id, bar, exc)

        # 2) Paginate backwards through /market/history-candles (100 bars/page) until reaching start_ms
        max_pages = 180 if timeframe == Timeframe.H4 else 40
        for _ in range(max_pages):
            if after_ms is not None and after_ms <= start_ms:
                break
            params: dict[str, str] = {"instId": inst_id, "bar": bar, "limit": "100"}
            if after_ms is not None:
                params["after"] = str(after_ms)
            try:
                resp = session.get(
                    "https://www.okx.com/api/v5/market/history-candles",
                    params=params,
                    proxies=proxies,
                    timeout=12,
                )
                payload = resp.json()
                if payload.get("code") != "0":
                    break
                batch = payload.get("data", [])
                if not batch:
                    break
                for item in batch:
                    ts_val = int(item[0])
                    rows.append(
                        [
                            ts_val,
                            float(item[1]),
                            float(item[2]),
                            float(item[3]),
                            float(item[4]),
                            float(item[5]),
                            float(item[7]) if len(item) > 7 else float(item[4]) * float(item[5]),
                        ]
                    )
                oldest_ts = int(batch[-1][0])
                if after_ms is not None and oldest_ts >= after_ms:
                    break
                after_ms = oldest_ts
                if oldest_ts <= start_ms:
                    break
                time.sleep(0.06)  # Respect OKX 20 req/2s public rate limit
            except Exception as exc:
                logger.warning("OKX history-candles page failed at after=%s: %s", after_ms, exc)
                break

        if not rows:
            return normalize_ohlcv(pd.DataFrame())

        df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "turnover"])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True).dt.tz_localize(None)
        df = normalize_ohlcv(df)
        return df.loc[(df.index >= start_dt) & (df.index <= end_dt)]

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
        opts: dict[str, object] = {"enableRateLimit": True, "timeout": 12000}
        proxy = os.environ.get("OKX_PROXY_URL") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
        if proxy:
            opts["proxies"] = {"http": proxy, "https": proxy}
        ex = ex_cls(opts)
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

        # 1) Primary: Direct OKX v5 public candles (authentic BTC-USDT-SWAP 4H/1D multi-year data)
        try:
            okx_df = self._fetch_via_okx_direct(symbol, start_dt, end_dt, timeframe)
            if not okx_df.empty:
                okx_df = okx_df.assign(bar_source="okx:swap")
            if not okx_df.empty and okx_df.index.min() <= start_dt + pd.Timedelta(days=30):
                return okx_df
        except Exception as exc:
            logger.warning("Direct OKX candles failed for %s (%s): %s", symbol, timeframe.value, exc)
            okx_df = normalize_ohlcv(pd.DataFrame())

        # 2) Secondary: CCXT exchanges
        ccxt_df = okx_df
        if ccxt_df.empty:
            for ex_id in self.exchanges:
                try:
                    df = self._fetch_via_exchange(ex_id, symbol, start_ms, end_ms, tf_str)
                    if not df.empty:
                        ccxt_df = df.assign(bar_source=f"ccxt:{ex_id}:spot")
                        break
                except Exception as exc:
                    logger.warning("CCXT %s failed for %s: %s", ex_id, symbol, exc)

        if not ccxt_df.empty and ccxt_df.index.min() <= start_dt + pd.Timedelta(days=30):
            return ccxt_df

        # 3) Backfill daily history via yfinance if needed (4H yfinance caps at 730d)
        if timeframe == Timeframe.D1:
            try:
                yf_df = self._fetch_yfinance(symbol, start_dt, end_dt, timeframe)
                if not yf_df.empty:
                    yf_df = yf_df.assign(bar_source="yfinance:spot-usd")
                    if not ccxt_df.empty:
                        supplementary = yf_df.loc[~yf_df.index.isin(ccxt_df.index)]
                        merged = normalize_ohlcv(pd.concat([supplementary, ccxt_df]))
                        return merged.loc[(merged.index >= start_dt) & (merged.index <= end_dt)]
                    return yf_df.loc[(yf_df.index >= start_dt) & (yf_df.index <= end_dt)]
            except Exception as exc:
                logger.warning("yfinance crypto backfill failed for %s: %s", symbol, exc)

        return ccxt_df
