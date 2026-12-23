"""Commodity perpetual swap data provider: direct OKX v5 *-USDT-SWAP candles with Yahoo Finance futures pre-listing stitch."""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime

import pandas as pd

from quant_system.core.asset_master import COMMODITY_SPECS
from quant_system.core.models import Market, Timeframe
from quant_system.core.registry import provider_registry
from quant_system.data.providers.base import DataProvider, normalize_ohlcv

logger = logging.getLogger(__name__)

OKX_BAR_MAP = {
    Timeframe.H1: "1H",
    Timeframe.H4: "4H",
    Timeframe.D1: "1Dutc",
    Timeframe.W1: "1Wutc",
}


@provider_registry.register("commodity_okx_swap")
class CommodityOKXSwapProvider(DataProvider):
    """Fetches authentic OKX Commodity *-USDT-SWAP candles (XAU, XAG, XPT, XPD, XCU, CL, BZ, NG).

    Defaults to `allow_prelisting_proxy=False` so live/shadow data_store remains 100% pure `okx:swap`
    (zero Yahoo Finance futures proxy mixed in); offline multi-year research may explicitly pass
    `allow_prelisting_proxy=True`.
    """

    market = Market.COMMODITY

    def __init__(self, *, allow_prelisting_proxy: bool = False) -> None:
        self.allow_prelisting_proxy = allow_prelisting_proxy

    @staticmethod
    def _to_inst_id(symbol: str) -> tuple[str, str]:
        base = symbol.strip().upper().replace("/USDT", "").replace("-USDT-SWAP", "").replace("-USDT", "")
        return base, f"{base}-USDT-SWAP"

    def _fetch_okx_swap(
        self,
        inst_id: str,
        start_dt: pd.Timestamp,
        end_dt: pd.Timestamp,
        timeframe: Timeframe,
    ) -> pd.DataFrame:
        try:
            from curl_cffi import requests as cffi_requests
            session = cffi_requests.Session(impersonate="chrome")
        except ImportError:  # pragma: no cover
            import requests
            session = requests.Session()  # type: ignore[assignment]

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
                ts_val = int(item[0])
                if len(item) >= 9 and str(item[8]) == "0":
                    continue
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
            if batch0:
                after_ms = int(batch0[-1][0])
        except Exception as exc:
            logger.warning("OKX commodity /market/candles failed for %s %s: %s", inst_id, bar, exc)

        max_pages = 80 if timeframe == Timeframe.H4 else 25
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
                time.sleep(0.05)
            except Exception as exc:
                logger.warning("OKX commodity history-candles failed for %s at after=%s: %s", inst_id, after_ms, exc)
                break

        if not rows:
            return normalize_ohlcv(pd.DataFrame())
        df = pd.DataFrame(rows, columns=["timestamp", "open", "high", "low", "close", "volume", "turnover"])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True).dt.tz_localize(None)
        norm = normalize_ohlcv(df).assign(bar_source="okx:swap")
        return norm.loc[(norm.index >= start_dt) & (norm.index <= end_dt)]

    def _fetch_yfinance_futures(
        self,
        base: str,
        start_dt: pd.Timestamp,
        end_dt: pd.Timestamp,
        timeframe: Timeframe,
    ) -> pd.DataFrame:
        yf_ticker = str(COMMODITY_SPECS.get(base, {}).get("yfinance_ticker") or "")
        if not yf_ticker:
            return normalize_ohlcv(pd.DataFrame())
        try:
            import yfinance as yf

            interval = "1d" if timeframe == Timeframe.D1 else "60m"
            raw = yf.download(
                yf_ticker,
                start=start_dt.strftime("%Y-%m-%d"),
                end=(end_dt + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
                interval=interval,
                auto_adjust=True,
                progress=False,
            )
            if raw is None or raw.empty:
                return normalize_ohlcv(pd.DataFrame())
            norm = normalize_ohlcv(raw).assign(bar_source=f"yfinance:{yf_ticker}")
            return norm.loc[(norm.index >= start_dt) & (norm.index <= end_dt)]
        except Exception as exc:
            logger.warning("yfinance commodity fallback failed for %s (%s): %s", base, yf_ticker, exc)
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
        base, inst_id = self._to_inst_id(symbol)

        okx_df = self._fetch_okx_swap(inst_id, start_dt, end_dt, timeframe)
        if not okx_df.empty:
            if self.allow_prelisting_proxy:
                earliest_okx = okx_df.index.min()
                if timeframe == Timeframe.D1 and earliest_okx > start_dt + pd.Timedelta(days=15):
                    pre_df = self._fetch_yfinance_futures(base, start_dt, earliest_okx - pd.Timedelta(days=1), timeframe)
                    if not pre_df.empty:
                        pre_df = pre_df.loc[pre_df.index < earliest_okx]
                        if not pre_df.empty:
                            combined = pd.concat([pre_df, okx_df])
                            combined = combined[~combined.index.duplicated(keep="last")].sort_index()
                            return combined
            return okx_df

        if self.allow_prelisting_proxy:
            return self._fetch_yfinance_futures(base, start_dt, end_dt, timeframe)
        return normalize_ohlcv(pd.DataFrame())
