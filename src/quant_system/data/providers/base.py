"""Abstract base DataProvider interface and OHLCV normalization utilities."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

import pandas as pd

from quant_system.core.models import Market, Timeframe

STANDARD_OHLCV_COLS = ["open", "high", "low", "close", "volume", "turnover"]


def normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
    """Ensure OHLCV DataFrame has clean DatetimeIndex and standard numeric columns."""
    if df is None or df.empty:
        return pd.DataFrame(columns=STANDARD_OHLCV_COLS)

    out = df.copy()
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = [str(c[0]).lower() for c in out.columns]
    else:
        out.columns = [str(c).lower().strip() for c in out.columns]

    rename_map = {
        "日期": "timestamp",
        "时间": "timestamp",
        "date": "timestamp",
        "datetime": "timestamp",
        "开盘": "open",
        "最高": "high",
        "最低": "low",
        "收盘": "close",
        "成交量": "volume",
        "成交额": "turnover",
        "amount": "turnover",
    }
    out = out.rename(columns=rename_map)

    if "timestamp" in out.columns:
        out["timestamp"] = pd.to_datetime(out["timestamp"])
        out = out.set_index("timestamp")
    elif not isinstance(out.index, pd.DatetimeIndex):
        out.index = pd.to_datetime(out.index)

    if out.index.tz is not None:
        out.index = out.index.tz_convert("UTC").tz_localize(None)
    out.index.name = "timestamp"

    for col in ["open", "high", "low", "close", "volume"]:
        if col not in out.columns:
            out[col] = 0.0
        out[col] = pd.to_numeric(out[col], errors="coerce")

    if "turnover" not in out.columns:
        out["turnover"] = out["close"] * out["volume"]
    else:
        out["turnover"] = pd.to_numeric(out["turnover"], errors="coerce").fillna(
            out["close"] * out["volume"]
        )

    columns = STANDARD_OHLCV_COLS
    if "bar_source" in out:
        out["bar_source"] = out["bar_source"].fillna("unknown")
        columns = [*columns, "bar_source"]
    out = out[columns].dropna(subset=["open", "high", "low", "close"])
    out = out[~out.index.duplicated(keep="last")].sort_index()
    # Guard against corrupt zero/negative prices
    out = out[(out["close"] > 0) & (out["high"] >= out["low"])]
    return out


class DataProvider(ABC):
    """Unified interface for all market data providers (free open-source or paid/broker)."""

    market: Market

    @abstractmethod
    def fetch_ohlcv(
        self,
        symbol: str,
        start: str | datetime,
        end: str | datetime | None = None,
        timeframe: Timeframe = Timeframe.D1,
    ) -> pd.DataFrame:
        raise NotImplementedError

    def fetch_funding_rates(
        self,
        symbol: str,
        start: str | datetime,
        end: str | datetime | None = None,
    ) -> pd.Series:
        """Optional historical funding rate series (primarily for crypto perpetuals)."""
        return pd.Series(dtype=float)

    def fetch_security_meta(self, symbol: str) -> dict[str, object]:
        """Optional fundamental metadata for screener filtering."""
        return {"symbol": symbol}
