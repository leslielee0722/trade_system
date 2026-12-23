"""US stock & ETF data provider powered by yfinance."""

from __future__ import annotations

import logging
from datetime import datetime

import pandas as pd

from quant_system.core.models import Market, Timeframe
from quant_system.core.registry import provider_registry
from quant_system.data.providers.base import DataProvider, normalize_ohlcv

logger = logging.getLogger(__name__)


_YFINANCE_TICKER_ALIASES: dict[str, str] = {
    "BRKB": "BRK-B",
}


@provider_registry.register("us_stock_yfinance")
class USStockYFinanceProvider(DataProvider):
    market = Market.US_STOCK

    @staticmethod
    def _fetch_okx_swap_fallback(symbol: str, start_dt: pd.Timestamp, end_dt: pd.Timestamp, timeframe: Timeframe) -> pd.DataFrame:
        """Fallback to OKX v5 *-USDT-SWAP candles if Yahoo Finance is unreachable or rate-limited."""
        try:
            from curl_cffi import requests as cffi_requests
            session = cffi_requests.Session(impersonate="chrome")
        except ImportError:  # pragma: no cover
            import requests
            session = requests.Session()  # type: ignore[assignment]

        base = symbol.strip().upper().replace(".US", "").replace("-USDT-SWAP", "")
        inst_id = f"{base}-USDT-SWAP"
        bar = "1Dutc" if timeframe == Timeframe.D1 else "4H"
        try:
            r0 = session.get(
                "https://www.okx.com/api/v5/market/candles",
                params={"instId": inst_id, "bar": bar, "limit": "300"},
                timeout=10,
            )
            payload = r0.json()
            batch = payload.get("data", []) if str(payload.get("code")) == "0" else []
            rows = []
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
            if not rows:
                return normalize_ohlcv(pd.DataFrame())
            df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "turnover"])
            df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True).dt.tz_localize(None)
            if timeframe == Timeframe.D1:
                df = df.loc[df["timestamp"].dt.dayofweek < 5]
            norm = normalize_ohlcv(df).assign(bar_source="okx:swap")
            return norm.loc[(norm.index >= start_dt) & (norm.index <= end_dt)]
        except Exception as exc:
            logger.warning("OKX US swap fallback failed for %s: %s", inst_id, exc)
            return normalize_ohlcv(pd.DataFrame())

    def fetch_ohlcv(
        self,
        symbol: str,
        start: str | datetime,
        end: str | datetime | None = None,
        timeframe: Timeframe = Timeframe.D1,
    ) -> pd.DataFrame:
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
                return norm.assign(bar_source="yfinance:adjusted")
        except Exception as exc:
            logger.error("yfinance failed for US symbol %s (%s): %s", symbol, yf_sym, exc)
        return self._fetch_okx_swap_fallback(clean_sym, start_dt, end_dt, timeframe)

    def fetch_security_meta(self, symbol: str) -> dict[str, object]:
        import yfinance as yf

        meta: dict[str, object] = {
            "symbol": symbol,
            "market": Market.US_STOCK.value,
            "is_etf_or_index": symbol in {"SPY", "QQQ", "SMH", "XLE", "GLD", "IWM", "DIA", "TLT"},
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
