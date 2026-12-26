"""Determine the last completed trading session, independently of cached quotes (T06 hardened)."""

from functools import lru_cache
from pathlib import Path
from typing import Any

import exchange_calendars as xc
import pandas as pd
import yaml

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


def _calendar_override_dir() -> Path:
    # Works both from repo checkout and installed package under /app
    for base in (Path.cwd(), Path(__file__).resolve().parents[3]):
        cand = base / "config" / "calendars"
        if cand.is_dir():
            return cand
    return Path("config/calendars")


@lru_cache(maxsize=4)
def _extended_schedule(market: Market) -> tuple[pd.Series, pd.Timestamp, str, list[str]]:
    """Combine verified `exchange-calendars` schedule with any audited YAML calendar extensions
    (e.g. `config/calendars/xshg_2027.yaml`). NEVER extrapolates beyond the explicit `last_trusted_date`."""
    cal = calendar(market)
    closes = cal.schedule["close"].copy()
    last_sess = cal.last_session
    tz_name = str(cal.tz)
    sources: list[str] = [f"exchange-calendars:{xc.__version__}"]

    if market == Market.A_SHARE:
        cal_dir = _calendar_override_dir()
        if cal_dir.is_dir():
            for ypath in sorted(cal_dir.glob("xshg_*.yaml")):
                try:
                    raw = yaml.safe_load(ypath.read_text(encoding="utf-8")) or {}
                    if str(raw.get("exchange", "")).upper() != "XSHG":
                        continue
                    ext_first = pd.Timestamp(str(raw["first_trusted_date"])).normalize()
                    ext_last = pd.Timestamp(str(raw["last_trusted_date"])).normalize()
                    if ext_last <= last_sess:
                        continue
                    close_hhmm = str(raw.get("session_close_local", "15:00"))
                    hh, mm = (int(x) for x in close_hhmm.split(":", 1))
                    closed_set = {pd.Timestamp(str(d)).normalize() for d in (raw.get("closed_weekdays") or [])}
                    start_add = max(ext_first, last_sess + pd.Timedelta(days=1))
                    new_rows: dict[pd.Timestamp, pd.Timestamp] = {}
                    for day in pd.date_range(start_add, ext_last, freq="D"):
                        if day.weekday() >= 5 or day in closed_set:
                            continue
                        local_close = pd.Timestamp(
                            year=day.year, month=day.month, day=day.day, hour=hh, minute=mm, tz=tz_name
                        )
                        new_rows[day] = local_close.tz_convert("UTC")
                    if new_rows:
                        ext_series = pd.Series(new_rows, name="close")
                        closes = pd.concat([closes, ext_series]).sort_index()
                        closes = closes[~closes.index.duplicated(keep="last")]
                    last_sess = max(last_sess, ext_last)
                    sources.append(f"{ypath.name}:{raw.get('source', 'verified')}")
                except Exception:
                    continue
    return closes, last_sess, tz_name, sources


_UTC_24X7_MARKETS = frozenset({Market.BTC, Market.COMMODITY})


def last_trusted_session(market: Market) -> str | None:
    if market in _UTC_24X7_MARKETS:
        return None
    _, last_sess, _, _ = _extended_schedule(market)
    return str(last_sess.date())


def latest_bar(market: Market, tf: Timeframe, now: pd.Timestamp) -> pd.Timestamp:
    utc = now.tz_convert("UTC") if now.tzinfo else now.tz_localize("UTC")
    if market in _UTC_24X7_MARKETS:
        freq = "4h" if tf == Timeframe.H4 else "24h"
        return (utc.floor(freq) - pd.Timedelta(freq)).tz_localize(None)
    closes, last_sess, tz_name, _ = _extended_schedule(market)
    local = utc.tz_convert(tz_name).tz_localize(None)
    if local.normalize() > last_sess:
        # T06 / P0-2 hard requirement: NEVER fall back to ordinary weekdays beyond verified calendar coverage!
        raise CalendarCoverageError(market, str(last_sess.date()))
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
    if market in _UTC_24X7_MARKETS:
        return pd.Timestamp(session_date, tz="UTC") + pd.Timedelta(days=1)
    closes, last_sess, _, _ = _extended_schedule(market)
    day = pd.Timestamp(session_date).normalize()
    if day > last_sess:
        raise CalendarCoverageError(market, str(last_sess.date()))
    if day not in closes.index:
        raise ValueError(f"{market.value} {session_date} 非交易日")
    return pd.Timestamp(closes.loc[day]).tz_convert("UTC")


def is_session_open(
    market: Market,
    now: pd.Timestamp,
    *,
    pre_open_minutes: int = 15,
    post_close_minutes: int = 15,
) -> bool:
    """Check whether `now` falls within an active exchange trading session (plus liquid pre/post buffer)."""
    if market in _UTC_24X7_MARKETS:
        return True
    utc = now.tz_convert("UTC") if now.tzinfo else now.tz_localize("UTC")
    cal = calendar(market)
    sched = cal.schedule
    local_day = utc.tz_convert(str(cal.tz)).tz_localize(None).normalize()
    if local_day not in sched.index:
        return False
    row = sched.loc[local_day]
    open_utc = pd.Timestamp(row["open"]).tz_convert("UTC") - pd.Timedelta(minutes=max(0, pre_open_minutes))
    close_utc = pd.Timestamp(row["close"]).tz_convert("UTC") + pd.Timedelta(minutes=max(0, post_close_minutes))
    return bool(open_utc <= utc <= close_utc)


def calendar_status(market: Market, now: pd.Timestamp, *, warn_days: int = 14) -> dict[str, Any]:
    utc = now.tz_convert("UTC") if now.tzinfo else now.tz_localize("UTC")
    if market in _UTC_24X7_MARKETS:
        return {
            "market": market.value,
            "covered": True,
            "last_trusted_date": None,
            "days_remaining": None,
            "expiring_soon": False,
            "latest_completed_bar": str(latest_bar(market, Timeframe.D1, utc).date()),
            "sources": ["24x7-UTC"],
        }
    _, last_sess, tz_name, sources = _extended_schedule(market)
    last_str = str(last_sess.date())
    local_day = utc.tz_convert(tz_name).tz_localize(None).normalize()
    days_rem = int((last_sess - local_day).days)
    try:
        bar = latest_bar(market, Timeframe.D1, utc)
        return {
            "market": market.value,
            "covered": True,
            "last_trusted_date": last_str,
            "days_remaining": days_rem,
            "expiring_soon": days_rem <= warn_days,
            "latest_completed_bar": str(bar.date()),
            "sources": sources,
        }
    except CalendarCoverageError:
        return {
            "market": market.value,
            "covered": False,
            "last_trusted_date": last_str,
            "days_remaining": days_rem,
            "expiring_soon": True,
            "latest_completed_bar": None,
            "sources": sources,
        }


def current_signal(signal, market, tf):
    try:
        stamp = pd.Timestamp(signal["signal_date"])
        if stamp.tzinfo:
            stamp = stamp.tz_convert("UTC").tz_localize(None)
        now = pd.Timestamp.now(tz="UTC")
        if market == Market.US_STOCK and tf == Timeframe.D1:
            from quant_system.data.contract_catalog import evaluate_close_boundaries

            if not evaluate_close_boundaries(market, str(stamp.date()), now)["clock_consistent"]:
                return False
        return stamp == latest_bar(market, tf, now)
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
    if market in _UTC_24X7_MARKETS:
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

    closes, last_sess, _, _ = _extended_schedule(market)
    covered = end_ts <= last_sess
    clamped_end = min(end_ts, last_sess)
    if start_ts <= clamped_end:
        sub = closes.loc[(closes.index >= start_ts) & (closes.index <= clamped_end)]
        for idx, close_val in sub.items():
            close_utc = pd.Timestamp(close_val).tz_convert("UTC")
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
