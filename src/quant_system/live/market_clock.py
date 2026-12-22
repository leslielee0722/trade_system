"""Determine the last completed trading session, independently of cached quotes."""

from functools import lru_cache

import exchange_calendars as xc
import pandas as pd

from quant_system.core.models import Market, Timeframe


@lru_cache(maxsize=2)
def calendar(market: Market):
    return xc.get_calendar("XNYS" if market == Market.US_STOCK else "XSHG")


def latest_bar(market: Market, tf: Timeframe, now: pd.Timestamp) -> pd.Timestamp:
    utc = now.tz_convert("UTC")
    if market == Market.BTC:
        freq = "4h" if tf == Timeframe.H4 else "24h"
        return (utc.floor(freq) - pd.Timedelta(freq)).tz_localize(None)
    cal = calendar(market)
    local = utc.tz_convert(cal.tz).tz_localize(None)
    if local.normalize() > cal.last_session:
        # Holiday data is finite. After coverage ends, require a current weekday
        # bar rather than silently allowing Friday's data on a trading Monday.
        cutoff = 15 if market == Market.A_SHARE else 16
        day = local.normalize() - pd.Timedelta(days=int(local.hour < cutoff))
        return pd.offsets.BDay().rollback(day)
    closes = cal.schedule["close"]
    idx = closes.searchsorted(utc, side="right") - 1
    if idx < 0:
        raise ValueError("无法取得交易日历")
    return closes.index[idx]


def current_signal(signal, market, tf):
    try:
        stamp = pd.Timestamp(signal["signal_date"])
        if stamp.tzinfo:
            stamp = stamp.tz_convert("UTC").tz_localize(None)
        return stamp == latest_bar(market, tf, pd.Timestamp.now(tz="UTC"))
    except (KeyError, ValueError, TypeError):
        return False
