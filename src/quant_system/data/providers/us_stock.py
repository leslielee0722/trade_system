"""US stock & ETF data provider powered by yfinance."""

from __future__ import annotations

import logging
from datetime import datetime

import pandas as pd

from quant_system.core.models import Market, Timeframe
from quant_system.core.registry import provider_registry
from quant_system.data.providers.base import DataProvider, normalize_ohlcv

logger = logging.getLogger(__name__)


@provider_registry.register("us_stock_yfinance")
class USStockYFinanceProvider(DataProvider):
    market = Market.US_STOCK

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
        try:
            df = yf.download(
                symbol,
                start=start_dt.strftime("%Y-%m-%d"),
                end=(end_dt + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
                interval=interval,
                auto_adjust=True,
                progress=False,
            )
            return normalize_ohlcv(df).assign(bar_source="yfinance:adjusted")
        except Exception as exc:
            logger.error("yfinance failed for US symbol %s: %s", symbol, exc)
            return normalize_ohlcv(pd.DataFrame())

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
