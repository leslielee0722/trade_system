"""A-share data provider powered by AkShare (Sina/Tencent primary -> Eastmoney -> yfinance fallback)."""

from __future__ import annotations

import logging
from datetime import datetime

import pandas as pd

from quant_system.core.models import Market, Timeframe
from quant_system.core.registry import provider_registry
from quant_system.data.providers.base import DataProvider, normalize_ohlcv

logger = logging.getLogger(__name__)

A_SHARE_INDEX_PREFIXES = ("000300", "000001", "000905", "399001", "399006")
A_SHARE_ETF_PREFIXES = ("51", "56", "58", "15", "16")


def _split_cn_symbol(symbol: str) -> tuple[str, str]:
    """Convert '600519.SH' -> ('600519', 'sh')."""
    if "." in symbol:
        code, exch = symbol.split(".", 1)
        return code.strip(), exch.strip().lower()
    code = symbol.strip()
    exch = "sh" if code.startswith(("5", "6", "9")) else "sz"
    return code, exch


def _to_yf_cn_symbol(symbol: str) -> str:
    code, exch = _split_cn_symbol(symbol)
    suffix = "SS" if exch == "sh" else "SZ"
    return f"{code}.{suffix}"


def _clean_cn_turnover(df: pd.DataFrame) -> pd.DataFrame:
    """In Tencent/Sina stock data, 'amount' is CNY turnover while 'turnover' is turnover rate."""
    if df is None or df.empty:
        return df
    out = df.copy()
    if "amount" in out.columns and "turnover" in out.columns:
        out = out.drop(columns=["turnover"])
    return out


@provider_registry.register("a_share_akshare")
class AShareAkShareProvider(DataProvider):
    market = Market.A_SHARE

    def fetch_ohlcv(
        self,
        symbol: str,
        start: str | datetime,
        end: str | datetime | None = None,
        timeframe: Timeframe = Timeframe.D1,
    ) -> pd.DataFrame:
        start_dt = pd.Timestamp(start)
        end_dt = pd.Timestamp(end) if end is not None else pd.Timestamp.now()
        start_str = start_dt.strftime("%Y%m%d")
        end_str = end_dt.strftime("%Y%m%d")
        code, exch = _split_cn_symbol(symbol)
        prefixed = f"{exch}{code}"

        try:
            import akshare as ak

            if timeframe == Timeframe.D1:
                # 1. Index
                if code in A_SHARE_INDEX_PREFIXES:
                    for source, fn in zip(
                        ("index:sina", "index:tencent", "index:eastmoney"),
                        [
                            lambda: ak.index_zh_daily_sina(symbol=prefixed),
                            lambda: ak.index_zh_daily_tx(symbol=prefixed),
                            lambda: ak.index_zh_daily_em(
                                symbol=prefixed, start_date=start_str, end_date=end_str
                            ),
                        ],
                        strict=True,
                    ):
                        try:
                            raw = fn()
                            norm = normalize_ohlcv(_clean_cn_turnover(raw))
                            if not norm.empty:
                                return norm.assign(bar_source=source).loc[
                                    (norm.index >= start_dt) & (norm.index <= end_dt)
                                ]
                        except Exception as exc:
                            logger.debug("Index source failed for %s: %s", symbol, exc)

                # 2. ETF
                elif code.startswith(A_SHARE_ETF_PREFIXES):
                    for source, fn in zip(
                        ("etf:sina", "etf:eastmoney:qfq"),
                        [
                            lambda: ak.fund_etf_hist_sina(symbol=prefixed),
                            lambda: ak.fund_etf_hist_em(
                                symbol=code,
                                period="daily",
                                start_date=start_str,
                                end_date=end_str,
                                adjust="qfq",
                            ),
                        ],
                        strict=True,
                    ):
                        try:
                            raw = fn()
                            norm = normalize_ohlcv(_clean_cn_turnover(raw))
                            if not norm.empty:
                                return norm.assign(bar_source=source).loc[
                                    (norm.index >= start_dt) & (norm.index <= end_dt)
                                ]
                        except Exception as exc:
                            logger.debug("ETF source failed for %s: %s", symbol, exc)

                # 3. Individual A-share stock (qfq forward adjusted)
                else:
                    for source, fn in zip(
                        ("stock:tencent:qfq", "stock:sina:qfq", "stock:eastmoney:qfq"),
                        [
                            lambda: ak.stock_zh_a_hist_tx(
                                symbol=prefixed,
                                start_date=start_str,
                                end_date=end_str,
                                adjust="qfq",
                            ),
                            lambda: ak.stock_zh_a_hist_sina(
                                symbol=prefixed,
                                start_date=start_str,
                                end_date=end_str,
                                adjust="qfq",
                            ),
                            lambda: ak.stock_zh_a_hist_em(
                                symbol=code,
                                period="daily",
                                start_date=start_str,
                                end_date=end_str,
                                adjust="qfq",
                            ),
                        ],
                        strict=True,
                    ):
                        try:
                            raw = fn()
                            norm = normalize_ohlcv(_clean_cn_turnover(raw))
                            if not norm.empty:
                                return norm.assign(bar_source=source).loc[
                                    (norm.index >= start_dt) & (norm.index <= end_dt)
                                ]
                        except Exception as exc:
                            logger.debug("Stock source failed for %s: %s", symbol, exc)

            elif timeframe == Timeframe.H1:
                raw = ak.stock_zh_a_hist_min_sina(
                    symbol=prefixed, period="60", adjust="qfq"
                )
                norm = normalize_ohlcv(_clean_cn_turnover(raw))
                return norm.assign(bar_source="stock:sina:qfq").loc[
                    (norm.index >= start_dt) & (norm.index <= end_dt)
                ]
        except Exception as exc:
            logger.warning(
                "AkShare failed for %s (%s); falling back to yfinance.", symbol, exc
            )

        # Fallback: yfinance
        try:
            import yfinance as yf

            yf_sym = _to_yf_cn_symbol(symbol)
            interval = "1d" if timeframe == Timeframe.D1 else "60m"
            df = yf.download(
                yf_sym,
                start=start_dt.strftime("%Y-%m-%d"),
                end=(end_dt + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
                interval=interval,
                auto_adjust=True,
                progress=False,
            )
            return normalize_ohlcv(df).assign(bar_source="yfinance:adjusted")
        except Exception as exc:
            logger.error(
                "Fallback yfinance also failed for A-share %s: %s", symbol, exc
            )
            return normalize_ohlcv(pd.DataFrame())

    def fetch_security_meta(self, symbol: str) -> dict[str, object]:
        code, _ = _split_cn_symbol(symbol)
        is_etf_or_index = code in A_SHARE_INDEX_PREFIXES or code.startswith(
            A_SHARE_ETF_PREFIXES
        )
        meta: dict[str, object] = {
            "symbol": symbol,
            "market": Market.A_SHARE.value,
            "is_etf_or_index": is_etf_or_index,
            "is_st": False,
            "roe": None,
            "net_profit_positive": True,
        }
        if is_etf_or_index:
            return meta
        try:
            import akshare as ak

            info = ak.stock_individual_info_em(symbol=code)
            if info is not None and not info.empty:
                kv = dict(zip(info.iloc[:, 0], info.iloc[:, 1]))
                name = str(kv.get("股票简称", ""))
                meta["name"] = name
                meta["is_st"] = "ST" in name.upper()
        except Exception:
            pass
        return meta
