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
# Frozen OKX /api/v5/public/instruments SWAP listTime (UTC, sampled 2026-12-23 across live & simulated).
# No account credentials or network requests are required to reproduce these cutoffs.
LISTED: dict[str, dict[str, str | None]] = {
    "okx": {
        # US_STOCK ETFs & Equities (100 verified OKX *-USDT-SWAP contracts: 60 core + 40 liquid 2026 survey contracts)
        "SPY": "2026-03-04", "QQQ": "2026-03-04", "IWM": "2026-04-10", "SMH": "2026-06-18",
        "SOXX": "2026-11-18", "XLE": "2026-05-11", "XLF": "2026-11-18", "XLV": "2026-11-06",
        "TLT": "2026-10-14", "NVDA": "2026-03-04", "AAPL": "2026-03-04", "MSFT": "2026-03-04",
        "GOOGL": "2026-03-04", "AMZN": "2026-02-26", "META": "2026-03-04", "TSLA": "2026-02-25",
        "AVGO": "2026-04-29", "AMD": "2026-03-11", "TSM": "2026-03-11", "ASML": "2026-06-03",
        "ARM": "2026-04-29", "MU": "2026-03-04", "AMAT": "2026-05-28", "LRCX": "2026-06-23",
        "KLAC": "2026-06-23", "QCOM": "2026-05-19", "MRVL": "2026-05-12", "INTC": "2026-02-26",
        "SNDK": "2026-03-04", "WDC": "2026-05-12", "DELL": "2026-05-28", "SMCI": "2026-06-24",
        "VRT": "2026-05-28", "ORCL": "2026-03-11", "CRM": "2026-07-30", "ADBE": "2026-06-03",
        "NOW": "2026-06-02", "PLTR": "2026-02-26", "CRWD": "2026-05-26", "PANW": "2026-10-22",
        "SNOW": "2026-07-17", "DDOG": "2026-09-03", "NET": "2026-08-12", "SHOP": "2026-08-06",
        "NFLX": "2026-03-11", "COIN": "2026-02-26", "MSTR": "2026-02-25", "HOOD": "2026-02-25",
        "COST": "2026-04-27", "WMT": "2026-08-27", "DIS": "2026-11-30", "JPM": "2026-10-16",
        "GS": "2026-10-16", "V": "2026-10-16", "BRKB": "2026-08-06", "LLY": "2026-04-27",
        "UNH": "2026-07-06", "CEG": "2026-10-27", "VST": "2026-10-22", "XOM": "2026-09-10",
        "AAOI": "2026-05-26", "ABBV": "2026-10-22", "ADI": "2026-11-02", "AGPU": "2026-11-24",
        "APP": "2026-07-17", "ASTS": "2026-06-02", "AXTI": "2026-06-16", "BB": "2026-06-01",
        "BE": "2026-05-27", "BMNR": "2026-04-27", "BWET": "2026-10-02", "CBRS": "2026-05-15",
        "COHR": "2026-05-13", "CRCL": "2026-02-26", "CRDO": "2026-06-11", "CRML": "2026-10-20",
        "CRWV": "2026-04-10", "CYPH": "2026-09-23", "DJT": "2026-11-24", "DRAM": "2026-05-08",
        "EWY": "2026-03-11", "FLY": "2026-07-27", "GLW": "2026-05-18", "INTW": "2026-07-30",
        "IONQ": "2026-09-03", "IREN": "2026-06-08", "JD": "2026-11-25", "KSTR": "2026-09-23",
        "LITE": "2026-05-08", "MARA": "2026-08-27", "MP": "2026-10-20", "MRNA": "2026-08-21",
        "NBIS": "2026-05-19", "ONDS": "2026-06-16", "POET": "2026-06-16", "PURR": "2026-08-21",
        "QNT": "2026-06-05", "RKLB": "2026-05-12", "STRC": "2026-06-29", "USAR": "2026-04-27",
        # COMMODITY SWAPs (8 contracts)
        "XAU": "2025-04-09", "XAG": "2026-01-28", "XPT": "2026-02-02", "XPD": "2026-02-02",
        "XCU": "2026-03-04", "CL": "2026-03-04", "BZ": "2026-03-24", "NG": "2026-03-10",
    },
    "demo": {
        # US_STOCK ETFs & Equities on OKX Simulated Trading (None = not listed on Demo -> entry_eligible=False)
        "SPY": "2026-04-08", "QQQ": "2026-08-25", "IWM": "2026-08-28", "SMH": None,
        "SOXX": None, "XLE": None, "XLF": None, "XLV": None, "TLT": None,
        "NVDA": "2026-04-08", "AAPL": "2026-11-02", "MSFT": "2026-04-08", "GOOGL": "2026-04-08",
        "AMZN": None, "META": None, "TSLA": "2026-02-23", "AVGO": None,
        "AMD": "2026-08-26", "TSM": "2026-08-27", "ASML": "2026-09-02", "ARM": None,
        "MU": "2026-08-13", "AMAT": None, "LRCX": None, "KLAC": None,
        "QCOM": None, "MRVL": "2026-07-13", "INTC": None, "SNDK": None,
        "WDC": None, "DELL": "2026-08-31", "SMCI": None, "VRT": None,
        "ORCL": "2026-07-16", "CRM": None, "ADBE": "2026-06-03", "NOW": "2026-06-18",
        "PLTR": "2026-04-08", "CRWD": "2026-09-03", "PANW": None, "SNOW": None,
        "DDOG": None, "NET": None, "SHOP": None, "NFLX": None,
        "COIN": None, "MSTR": None, "HOOD": "2026-04-20", "COST": "2026-09-21",
        "WMT": None, "DIS": None, "JPM": None, "GS": None,
        "V": None, "BRKB": None, "LLY": "2026-08-31", "UNH": None,
        "CEG": None, "VST": None, "XOM": None,
        "AAOI": "2026-07-13", "ABBV": None, "ADI": None, "AGPU": None,
        "APP": None, "ASTS": "2026-06-04", "AXTI": None, "BB": None,
        "BE": None, "BMNR": "2026-11-18", "BWET": None, "CBRS": None,
        "COHR": None, "CRCL": "2026-04-08", "CRDO": None, "CRML": None,
        "CRWV": "2026-04-28", "CYPH": None, "DJT": None, "DRAM": None,
        "EWY": None, "FLY": None, "GLW": None, "INTW": None,
        "IONQ": None, "IREN": None, "JD": None, "KSTR": None,
        "LITE": None, "MARA": None, "MP": None, "MRNA": None,
        "NBIS": None, "ONDS": None, "POET": None, "PURR": "2026-10-01",
        "QNT": None, "RKLB": None, "STRC": None, "USAR": None,
        # COMMODITY SWAPs on OKX Simulated Trading
        "XAU": "2025-12-31", "XAG": "2026-01-30", "XPT": None, "XPD": None,
        "XCU": "2026-07-02", "CL": "2026-05-14", "BZ": "2026-06-03", "NG": "2026-07-15",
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
            if market in {Market.US_STOCK, Market.COMMODITY} and venue != "stock":
                if sym not in LISTED[venue]:
                    raise ValueError(f"{sym} 缺少合约上市日期，不能纳入该次研究")
                raw_cut = LISTED[venue][sym]
                if raw_cut is None:
                    e = e.assign(entry_eligible=False)
                else:
                    cutoff = raw_cut if len(raw_cut) >= 10 else f"2026-{raw_cut}"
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
