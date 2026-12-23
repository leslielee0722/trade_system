"""Determine the last completed trading session, independently of cached quotes (T06 hardened)."""

from functools import lru_cache
from typing import Any

import exchange_calendars as xc
import pandas as pd

from quant_system.core.models import Market, Timeframe


class CalendarCoverageError(ValueError):
    """Raised when current date exceeds verified exchange calendar coverage (forbids silent BDay fallback)."""

    def __init__(self, market: Market, last_trusted_date: str) -> None:
        self.market = market
        self.last_trusted_date = last_trusted_date
        super().__init__(
            f"{market.value} 交易日历覆盖已超出最后可信日期 {last_trusted_date}，禁止按普通工作日静默放行"
        )


@lru_cache(maxsize=2)
def calendar(market: Market):
    return xc.get_calendar("XNYS" if market == Market.US_STOCK else "XSHG")


def last_trusted_session(market: Market) -> str | None:
    if market == Market.BTC:
        return None
    return str(calendar(market).last_session.date())


def latest_bar(market: Market, tf: Timeframe, now: pd.Timestamp) -> pd.Timestamp:
    utc = now.tz_convert("UTC") if now.tzinfo else now.tz_localize("UTC")
    if market == Market.BTC:
        freq = "4h" if tf == Timeframe.H4 else "24h"
        return (utc.floor(freq) - pd.Timedelta(freq)).tz_localize(None)
    cal = calendar(market)
    local = utc.tz_convert(cal.tz).tz_localize(None)
    if local.normalize() > cal.last_session:
        # T06 hard requirement: NEVER fall back to ordinary weekdays beyond verified calendar coverage!
        raise CalendarCoverageError(market, str(cal.last_session.date()))
    closes = cal.schedule["close"]
    idx = closes.searchsorted(utc, side="right") - 1
    if idx < 0:
        raise ValueError("无法取得交易日历")
    return closes.index[idx]


def session_close_utc(market: Market, session_date: str) -> pd.Timestamp:
    """Return exact exchange close UTC timestamp for a session (captures US DST & early closes)."""
    if market == Market.BTC:
        return pd.Timestamp(session_date, tz="UTC") + pd.Timedelta(days=1)
    cal = calendar(market)
    day = pd.Timestamp(session_date).normalize()
    if day > cal.last_session:
        raise CalendarCoverageError(market, str(cal.last_session.date()))
    if day not in cal.schedule.index:
        raise ValueError(f"{market.value} {session_date} 非交易日")
    return pd.Timestamp(cal.schedule.loc[day, "close"]).tz_convert("UTC")


def calendar_status(market: Market, now: pd.Timestamp) -> dict[str, Any]:
    utc = now.tz_convert("UTC") if now.tzinfo else now.tz_localize("UTC")
    if market == Market.BTC:
        return {
            "market": market.value,
            "covered": True,
            "last_trusted_date": None,
            "latest_completed_bar": str(latest_bar(market, Timeframe.D1, utc).date()),
        }
    cal = calendar(market)
    last_str = str(cal.last_session.date())
    try:
        bar = latest_bar(market, Timeframe.D1, utc)
        return {
            "market": market.value,
            "covered": True,
            "last_trusted_date": last_str,
            "latest_completed_bar": str(bar.date()),
        }
    except CalendarCoverageError:
        return {
            "market": market.value,
            "covered": False,
            "last_trusted_date": last_str,
            "latest_completed_bar": None,
        }


def current_signal(signal, market, tf):
    try:
        stamp = pd.Timestamp(signal["signal_date"])
        if stamp.tzinfo:
            stamp = stamp.tz_convert("UTC").tz_localize(None)
        return stamp == latest_bar(market, tf, pd.Timestamp.now(tz="UTC"))
    except (KeyError, ValueError, TypeError):
        return False
