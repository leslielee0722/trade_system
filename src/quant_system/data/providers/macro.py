"""Macro liquidity data provider: DXY, US10Y yield, and BTC Spot ETF flow proxy."""

from __future__ import annotations

import logging
from datetime import datetime

import numpy as np
import pandas as pd

from quant_system.data.providers.base import normalize_ohlcv

logger = logging.getLogger(__name__)


class MacroLiquidityProvider:
    """Computes lookahead-free macro liquidity score in [-1.0, +1.0].

    Intuition (from user's core constitution):
    - Falling DXY (dollar index below its MA50 / negative 20d slope) -> liquidity tailwind (+).
    - Falling/stable US10Y yield (^TNX below MA50) -> liquidity tailwind (+).
    - Positive BTC ETF volume-weighted momentum (IBIT when available, else neutral 0) -> tailwind (+).
    """

    def fetch_macro_frame(
        self,
        start: str | datetime,
        end: str | datetime | None = None,
    ) -> pd.DataFrame:
        import yfinance as yf

        start_dt = pd.Timestamp(start)
        end_dt = pd.Timestamp(end) if end is not None else pd.Timestamp.now()
        # Fetch slightly earlier to warm up 50-day moving averages
        warm_start = (start_dt - pd.Timedelta(days=100)).strftime("%Y-%m-%d")
        end_str = (end_dt + pd.Timedelta(days=1)).strftime("%Y-%m-%d")

        series_map: dict[str, pd.Series] = {}
        for name, ticker in [("dxy", "DX-Y.NYB"), ("us10y", "^TNX"), ("ibit", "IBIT")]:
            try:
                raw = yf.download(
                    ticker,
                    start=warm_start,
                    end=end_str,
                    interval="1d",
                    auto_adjust=True,
                    progress=False,
                )
                norm = normalize_ohlcv(raw)
                if not norm.empty:
                    series_map[name] = norm["close"]
                    if name == "ibit":
                        series_map["ibit_vol"] = norm["volume"]
            except Exception as exc:
                logger.warning("Macro fetch failed for %s (%s): %s", name, ticker, exc)

        if not series_map:
            return pd.DataFrame(columns=["dxy", "us10y", "macro_score"])

        df = pd.DataFrame(series_map).sort_index().ffill()
        scores = pd.Series(0.0, index=df.index)
        weights_total = pd.Series(0.0, index=df.index)

        if "dxy" in df.columns:
            dxy_ma = df["dxy"].rolling(50, min_periods=20).mean()
            # Lower DXY relative to MA50 => positive score
            dxy_sig = np.clip(-((df["dxy"] - dxy_ma) / dxy_ma) * 15.0, -1.0, 1.0)
            valid = dxy_sig.notna()
            scores.loc[valid] += 0.45 * dxy_sig.loc[valid]
            weights_total.loc[valid] += 0.45

        if "us10y" in df.columns:
            y_ma = df["us10y"].rolling(50, min_periods=20).mean()
            y_sig = np.clip(-((df["us10y"] - y_ma) / y_ma) * 8.0, -1.0, 1.0)
            valid = y_sig.notna()
            scores.loc[valid] += 0.35 * y_sig.loc[valid]
            weights_total.loc[valid] += 0.35

        if "ibit" in df.columns and "ibit_vol" in df.columns:
            ret_10 = df["ibit"].pct_change(10)
            vol_ratio = df["ibit_vol"] / df["ibit_vol"].rolling(20, min_periods=5).mean()
            etf_sig = np.clip(ret_10 * np.minimum(vol_ratio, 2.0) * 5.0, -1.0, 1.0)
            valid = etf_sig.notna()
            scores.loc[valid] += 0.20 * etf_sig.loc[valid]
            weights_total.loc[valid] += 0.20

        df["macro_score"] = np.where(weights_total > 0, scores / weights_total, 0.0)
        # Shift by 1 day to eliminate any same-day lookahead bias
        df["macro_score"] = df["macro_score"].shift(1).fillna(0.0)
        return df.loc[(df.index >= start_dt) & (df.index <= end_dt)]
