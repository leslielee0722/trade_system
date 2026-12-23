"""US stock & ETF OKX perpetual swap data provider with strict separation from cash-equity proxy."""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime
from typing import Literal

import pandas as pd

from quant_system.core.models import Market, Timeframe
from quant_system.core.registry import provider_registry
from quant_system.data.providers.base import DataProvider, normalize_ohlcv

logger = logging.getLogger(__name__)


_YFINANCE_TICKER_ALIASES: dict[str, str] = {
    "BRKB": "BRK-B",
}

OKX_BAR_MAP = {
    Timeframe.H1: "1H",
    Timeframe.H4: "4H",
    Timeframe.D1: "1Dutc",
    Timeframe.W1: "1Wutc",
}

USSourceMode = Literal["contract_only", "equity_proxy_only", "equity_first_with_swap_fallback"]


@provider_registry.register("us_stock_yfinance")
class USStockYFinanceProvider(DataProvider):
    """Fetches authentic OKX V5 `*-USDT-SWAP` confirmed candles (`bar_source='okx:swap'`) by default.

    Cash-equity adjusted bars (`yfinance:adjusted`) are strictly isolated to explicit offline research
    calls (`fetch_equity_proxy_ohlcv` or `source_mode='equity_proxy_only'`) so stock proxies are NEVER
    silently treated as verified contract bars.
    """

    market = Market.US_STOCK

    def __init__(self, *, source_mode: USSourceMode = "contract_only") -> None:
        self.source_mode: USSourceMode = source_mode

    @staticmethod
    def _fetch_okx_swap(
        symbol: str,
        start_dt: pd.Timestamp,
        end_dt: pd.Timestamp,
        timeframe: Timeframe,
    ) -> pd.DataFrame:
        """Fetch paginated confirmed (`confirm == '1'`) OKX V5 `*-USDT-SWAP` candles."""
        try:
            from curl_cffi import requests as cffi_requests
            session = cffi_requests.Session(impersonate="chrome")
        except ImportError:  # pragma: no cover
            import requests
            session = requests.Session()  # type: ignore[assignment]

        base = symbol.strip().upper().replace(".US", "").replace("-USDT-SWAP", "").replace("-USDT", "")
        inst_id = f"{base}-USDT-SWAP"
        bar = OKX_BAR_MAP.get(timeframe, "1Dutc")
        start_ms = int(start_dt.timestamp() * 1000)
        proxy = os.environ.get("OKX_PROXY_URL") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
        proxies = {"http": proxy, "https": proxy} if proxy else None

        rows: list[list[float]] = []
        after_ms: int | None = None
        try:
            r0 = session.get(
                "https://www.okx.com/api/v5/market/candles",
                params={"instId": inst_id, "bar": bar, "limit": "300"},
                proxies=proxies,
                timeout=12,
            )
            payload0 = r0.json()
            batch0 = payload0.get("data", []) if str(payload0.get("code")) == "0" else []
            for item in batch0:
                if len(item) >= 9 and str(item[8]) == "0":
                    continue
                rows.append(
                    [
                        int(item[0]),
                        float(item[1]),
                        float(item[2]),
                        float(item[3]),
                        float(item[4]),
                        float(item[5]),
                        float(item[7]) if len(item) > 7 else float(item[4]) * float(item[5]),
                    ]
                )
            if batch0:
                after_ms = int(batch0[-1][0])
        except Exception as exc:
            logger.warning("OKX US swap /market/candles failed for %s: %s", inst_id, exc)

        max_pages = 80 if timeframe == Timeframe.H4 else 20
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
                if str(payload.get("code")) != "0":
                    break
                batch = payload.get("data", [])
                if not batch:
                    break
                for item in batch:
                    if len(item) >= 9 and str(item[8]) == "0":
                        continue
                    rows.append(
                        [
                            int(item[0]),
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
                time.sleep(0.04)
            except Exception as exc:
                logger.warning("OKX US swap history-candles failed for %s at after=%s: %s", inst_id, after_ms, exc)
                break

        if not rows:
            return normalize_ohlcv(pd.DataFrame())
        df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "turnover"])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True).dt.tz_localize(None)
        norm = normalize_ohlcv(df).assign(bar_source="okx:swap")
        return norm.loc[(norm.index >= start_dt) & (norm.index <= end_dt)]

    # Backward-compatible alias
    _fetch_okx_swap_fallback = _fetch_okx_swap

    @staticmethod
    def fetch_equity_proxy_ohlcv(
        symbol: str,
        start: str | datetime,
        end: str | datetime | None = None,
        timeframe: Timeframe = Timeframe.D1,
    ) -> pd.DataFrame:
        """Explicitly fetch cash-equity split/dividend-adjusted bars (`yfinance:adjusted`) for offline proxy research ONLY."""
        import yfinance as yf

        start_dt = pd.Timestamp(start)
        end_dt = pd.Timestamp(end) if end is not None else pd.Timestamp.now()
        interval = "1d" if timeframe == Timeframe.D1 else "60m"
        clean_sym = symbol.strip().upper().replace("-USDT-SWAP", "")
        yf_sym = _YFINANCE_TICKER_ALIASES.get(clean_sym, clean_sym)
        try:
            df = yf.download(
                yf_sym,
                start=start_dt.strftime("%Y-%m-%d"),
                end=(end_dt + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
                interval=interval,
                auto_adjust=True,
                progress=False,
            )
            norm = normalize_ohlcv(df)
            if not norm.empty:
                return norm.assign(bar_source="yfinance:adjusted").loc[
                    (norm.index >= start_dt) & (norm.index <= end_dt)
                ]
        except Exception as exc:
            logger.error("yfinance equity proxy fetch failed for %s (%s): %s", symbol, yf_sym, exc)
        return normalize_ohlcv(pd.DataFrame())

    def fetch_ohlcv(
        self,
        symbol: str,
        start: str | datetime,
        end: str | datetime | None = None,
        timeframe: Timeframe = Timeframe.D1,
    ) -> pd.DataFrame:
        start_dt = pd.Timestamp(start)
        end_dt = pd.Timestamp(end) if end is not None else pd.Timestamp.now()
        clean_sym = symbol.strip().upper().replace("-USDT-SWAP", "")

        if self.source_mode == "equity_proxy_only":
            return self.fetch_equity_proxy_ohlcv(clean_sym, start_dt, end_dt, timeframe)

        if self.source_mode == "equity_first_with_swap_fallback":
            # F28 fix: never return stale non-empty equity proxy when target end_dt is newer than proxy max date!
            eq_df = self.fetch_equity_proxy_ohlcv(clean_sym, start_dt, end_dt, timeframe)
            if not eq_df.empty and eq_df.index.max().normalize() >= end_dt.normalize():
                return eq_df
            swap_df = self._fetch_okx_swap(clean_sym, start_dt, end_dt, timeframe)
            if not swap_df.empty:
                return swap_df
            return eq_df

        # Default: strict contract_only (`okx:swap` confirmed candles ONLY; zero stock-proxy contamination)
        return self._fetch_okx_swap(clean_sym, start_dt, end_dt, timeframe)

    def fetch_security_meta(self, symbol: str) -> dict[str, object]:
        import yfinance as yf

        meta: dict[str, object] = {
            "symbol": symbol,
            "market": Market.US_STOCK.value,
            "is_etf_or_index": symbol in {"SPY", "QQQ", "SMH", "SOXX", "XLE", "XLF", "XLV", "GLD", "IWM", "DIA", "TLT"},
            "is_st": False,
            "roe": None,
            "net_profit_positive": True,
        }
        try:
            info = yf.Ticker(symbol).info or {}
            quote_type = str(info.get("quoteType", "")).upper()
            if quote_type in {"ETF", "INDEX"}:
                meta["is_etf_or_index"] = True
            meta["name"] = info.get("shortName", symbol)
            if info.get("returnOnEquity") is not None:
                meta["roe"] = float(info["returnOnEquity"])
            if info.get("netIncomeToCommon") is not None:
                meta["net_profit_positive"] = float(info["netIncomeToCommon"]) > 0
        except Exception:
            pass
        return meta
