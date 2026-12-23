"""A single validated research universe for CLI and web, with independent price history and eligibility."""

from dataclasses import dataclass
from datetime import date
from typing import Literal

import pandas as pd

from quant_system.core.config import AppConfig
from quant_system.core.models import Market, Timeframe
from quant_system.data.provenance import capture, fingerprint, prices
from quant_system.data.store import DataWarehouse
from quant_system.live.discipline import closes
from quant_system.live.market_clock import latest_bar

Venue = Literal["okx", "demo", "stock"]
# Frozen OKX /api/v5/public/instruments SWAP listTime (UTC, sampled 2026-12-22).
# No account credentials or network requests are required to reproduce these cutoffs.
LISTED = {
    "okx": {
        "AAPL": "03-04",
        "AMD": "03-11",
        "CRWD": "05-26",
        "GOOGL": "03-04",
        "MSFT": "03-04",
        "MU": "03-04",
        "NVDA": "03-04",
        "ORCL": "03-11",
        "PLTR": "02-26",
        "QQQ": "03-04",
        "SPY": "03-04",
        "TSLA": "02-25",
        "TSM": "03-11",
    },
    "demo": {
        "AAPL": "11-02",
        "AMD": "08-26",
        "CRWD": "09-03",
        "GOOGL": "04-08",
        "MSFT": "04-08",
        "MU": "08-13",
        "NVDA": "04-08",
        "ORCL": "07-16",
        "PLTR": "04-08",
        "QQQ": "08-25",
        "SPY": "04-08",
        "TSLA": "02-23",
        "TSM": "08-27",
    },
}


@dataclass
class ResearchInputs:
    daily: dict
    execution: dict
    benchmarks: dict
    manifest: dict
    frames: dict[str, bytes]


def load_inputs(
    cfg: AppConfig,
    warehouse: DataWarehouse,
    start: str,
    end: str,
    refresh: bool = False,
    venue: Venue = "okx",
    *,
    as_of: str | None = None,
) -> ResearchInputs:
    if venue not in (*LISTED, "stock") or date.fromisoformat(end) < date.fromisoformat(
        start
    ):
        raise ValueError("请检查研究时间范围及市场口径")
    since = (pd.Timestamp(start) - pd.Timedelta(days=270)).date().isoformat()
    now = pd.Timestamp(as_of).tz_convert("UTC") if as_of else pd.Timestamp.now(tz="UTC")
    until = pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1)
    if until.normalize() > now.normalize() + pd.Timedelta(days=1):
        raise ValueError("研究结束日不可晚于今天")
    now = min(now, until)
    daily, execution, benchmarks = {}, {}, {}
    frames = {}
    series = {}
    manifest = {
        "start": start,
        "end": end,
        "since": since,
        "as_of": now.isoformat(),
        "series": series,
        "venue": venue,
        "scope": "静态研究池",
        "symbols": {},
        "listings_as_of": "2026-12-22",
    }
    for market, mc in sorted(cfg.markets.items(), key=lambda item: item[0].value):
        if not mc.enabled:
            continue
        daily[market], execution[market] = {}, {}
        tf = Timeframe(cfg.framework.execution_timeframes.get(market.value, "1D"))

        def bars(symbol, period):
            df = warehouse.load_ohlcv(
                market, symbol, start=since, end=end, timeframe=period, refresh=refresh
            )
            if not df.empty:
                df = df.loc[closes(df.index, market, period) <= now]
            if (
                df.empty
                or df.index[-1] < pd.Timestamp(start)
                or df.index[-1] != latest_bar(market, period, now)
            ):
                raise ValueError(f"{symbol} 研究期末行情不完整，请刷新数据或调整结束日")
            if (
                df.index < pd.Timestamp(start)
            ).sum() < cfg.framework.direction_ma_period:
                raise ValueError(f"{symbol} 缺少足够的预热行情，请先补充数据")
            key = f"{market.value}/{symbol}/{period.value}"
            info, frames[key] = capture(df, market, symbol, period)
            series[key] = {**info, "file": f"bars/{len(series):04d}.csv"}
            return prices(df)

        for sym in dict.fromkeys([mc.benchmark, *mc.universe.all_symbols]):
            day = bars(sym, Timeframe.D1)
            if sym == mc.benchmark:
                benchmarks[market] = day
            if sym not in mc.universe.all_symbols:
                continue
            e = day if tf == Timeframe.D1 else bars(sym, tf)
            cutoff = None
            if market == Market.US_STOCK and venue != "stock":
                if sym not in LISTED[venue]:
                    raise ValueError(f"{sym} 缺少合约上市日期，不能纳入该次研究")
                cutoff = "2026-" + LISTED[venue][sym]
                e = e.assign(entry_eligible=e.index >= pd.Timestamp(cutoff))
            daily[market][sym] = day
            execution[market][sym] = e
            manifest["symbols"][sym] = {
                "bars": len(e),
                "first": str(e.index[0]),
                "last": str(e.index[-1]),
                "listed": cutoff,
            }
        if market == Market.A_SHARE and cfg.framework.enable_a_share_benchmark_gate:
            bm = benchmarks[market]
            trading_days = pd.DatetimeIndex(
                sorted(
                    {
                        dt
                        for d in daily[market].values()
                        for dt in d.index
                        if dt >= pd.Timestamp(start)
                    }
                )
            )
            if (
                trading_days.empty
                or not trading_days.isin(bm.index).all()
                or (bm.index < trading_days[0]).sum()
                < cfg.framework.direction_ma_period
            ):
                raise ValueError("沪深 300 基准不完整或预热不足，无法核实大盘过滤")
    manifest["data_hash"] = fingerprint(series)
    return ResearchInputs(daily, execution, benchmarks, manifest, frames)
