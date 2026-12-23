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


def try_latest_bar(
    market: Market,
    tf: Timeframe,
    now: pd.Timestamp,
) -> tuple[pd.Timestamp | None, CalendarCoverageError | None]:
    """Per-market safe wrapper around `latest_bar` that isolates `CalendarCoverageError`
    without EVER substituting ordinary weekdays for a missing exchange calendar."""
    try:
        return latest_bar(market, tf, now), None
    except CalendarCoverageError as exc:
        return None, exc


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


def expected_sessions(
    market: Market,
    start_date: str,
    end_date: str,
    now_utc: pd.Timestamp | None = None,
    *,
    grace_minutes: int = 45,
) -> dict[str, Any]:
    """Independently enumerate expected trading sessions from the verified exchange calendar.

    Never relies on scan_jobs existence. Flags `calendar_covered=False` and `CALENDAR_UNKNOWN`
    whenever the requested range or `now_utc` exceeds verified calendar coverage.
    """
    utc_now = (
        (now_utc.tz_convert("UTC") if now_utc.tzinfo else now_utc.tz_localize("UTC"))
        if now_utc is not None
        else pd.Timestamp.now(tz="UTC")
    )
    start_ts = pd.Timestamp(start_date).normalize()
    end_ts = pd.Timestamp(end_date).normalize()
    if end_ts < start_ts:
        return {
            "market": market.value,
            "calendar_covered": True,
            "last_trusted_date": last_trusted_session(market),
            "sessions": [],
        }

    sessions: list[dict[str, Any]] = []
    if market == Market.BTC:
        for d in pd.date_range(start_ts, end_ts, freq="D"):
            close_utc = pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)
            deadline_utc = close_utc + pd.Timedelta(minutes=grace_minutes)
            sessions.append(
                {
                    "target_close_date": d.strftime("%Y-%m-%d"),
                    "expected_close_utc": close_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "deadline_utc": deadline_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "due": bool(utc_now >= close_utc),
                    "past_deadline": bool(utc_now >= deadline_utc),
                    "calendar_status": "DUE" if utc_now >= close_utc else "NOT_DUE",
                }
            )
        return {
            "market": market.value,
            "calendar_covered": True,
            "last_trusted_date": None,
            "sessions": sessions,
        }

    cal = calendar(market)
    last_sess = cal.last_session
    covered = end_ts <= last_sess
    clamped_end = min(end_ts, last_sess)
    if start_ts <= clamped_end:
        sched = cal.schedule.loc[(cal.schedule.index >= start_ts) & (cal.schedule.index <= clamped_end)]
        for idx, row in sched.iterrows():
            close_utc = pd.Timestamp(row["close"]).tz_convert("UTC")
            deadline_utc = close_utc + pd.Timedelta(minutes=grace_minutes)
            sessions.append(
                {
                    "target_close_date": idx.strftime("%Y-%m-%d"),
                    "expected_close_utc": close_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "deadline_utc": deadline_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "due": bool(utc_now >= close_utc),
                    "past_deadline": bool(utc_now >= deadline_utc),
                    "calendar_status": "DUE" if utc_now >= close_utc else "NOT_DUE",
                }
            )
    if not covered:
        unknown_start = max(start_ts, last_sess + pd.Timedelta(days=1))
        for d in pd.date_range(unknown_start, end_ts, freq="D"):
            sessions.append(
                {
                    "target_close_date": d.strftime("%Y-%m-%d"),
                    "expected_close_utc": None,
                    "deadline_utc": None,
                    "due": True,
                    "past_deadline": True,
                    "calendar_status": "CALENDAR_UNKNOWN",
                }
            )
    return {
        "market": market.value,
        "calendar_covered": covered,
        "last_trusted_date": str(last_sess.date()),
        "sessions": sessions,
    }
