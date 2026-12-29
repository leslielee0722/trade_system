"""Verified Shanghai close fallback for a missing current session only.

The onshore diagnostic needs the composite, while the active scanner follows
the CSI 300. Never substitute an index for another index or a Shenzhen stock.
"""

from __future__ import annotations

import logging
import math
import re
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from quant_system.core.models import Market, Timeframe
from quant_system.live.market_clock import _extended_schedule, latest_bar

CN = Market.A_SHARE
INDICES = {"000001.SH", "000300.SH"}
EQUITY = re.compile(r"6[0-9]{5}\.SH")
FIELDS = ["open", "high", "low", "close", "volume", "turnover"]
URL = "https://yunhq.sse.com.cn:32042/v1/sh1/dayk/"
logger = logging.getLogger(__name__)


def _parse(payload, symbol, target):
    if symbol not in INDICES and not EQUITY.fullmatch(symbol):
        raise ValueError("Not a supported Shanghai instrument")
    if payload.get("code") != symbol[:6] or not isinstance(payload.get("kline"), list):
        raise ValueError("Unexpected exchange symbol")
    rows = payload["kline"]
    if (
        not rows
        or len(rows) > 1200
        or any(not isinstance(row, list) or len(row) != 7 for row in rows)
    ):
        raise ValueError("Invalid exchange frame")
    dates = pd.to_datetime([str(x[0]) for x in rows], format="%Y%m%d", errors="raise")
    if dates.has_duplicates or not dates.is_monotonic_increasing:
        raise ValueError("Duplicated or unordered exchange bars")
    t = pd.DataFrame([x[1:] for x in rows], columns=FIELDS, index=dates, dtype=float)
    t.index.name = "timestamp"
    t = t.loc[:target]
    if (
        t.empty
        or t.index[-1] != target
        or not np.isfinite(t.to_numpy()).all()
        or (t <= 0).any().any()
    ):
        raise ValueError("Missing or invalid exchange prices")
    if (t.low > t[["open", "close"]].min(axis=1)).any() or (
        t.high < t[["open", "close"]].max(axis=1)
    ).any():
        raise ValueError("Invalid exchange daily range")
    if symbol in INDICES:
        # The index feed uses lots. Mainland single names already report shares.
        t["volume"] *= 100.0
        t["bar_source"] = "index:sse:dayk"
    else:
        t["bar_source"] = "stock:sse:snapshot-confirmed"
    return t


def exchange_bars(symbol, target, *, count=200, now=None):
    if symbol not in INDICES and not EQUITY.fullmatch(symbol):
        raise ValueError("Unsupported SSE symbol")
    now = pd.Timestamp.now(tz="UTC") if now is None else now
    if target != latest_bar(CN, Timeframe.D1, now) or not 6 <= count <= 1200:
        raise ValueError("Only the latest completed trading session is eligible")
    response = requests.get(
        URL + symbol[:6],
        params={
            "select": "date,open,high,low,close,volume,amount",
            "begin": -count - 1,
            "end": -1,
        },
        headers={"Referer": "https://www.sse.com.cn/", "User-Agent": "Mozilla/5.0"},
        timeout=(4, 8),
        allow_redirects=False,
    )
    response.raise_for_status()
    if response.status_code != 200:
        raise ValueError("Non-final exchange response")
    return _parse(response.json(), symbol, target)


def _window(target, count):
    sessions = _extended_schedule(CN)[0].index
    j = sessions.get_loc(target) + 1
    if j < count:
        raise ValueError("Incomplete trading calendar")
    return sessions[j - count : j]


def benchmark(target, primary, *, count, now):
    """Use a complete, single-source history only when Tencent returned empty or late."""
    if not primary.empty:
        if not primary.index.is_monotonic_increasing or not primary.index.is_unique:
            raise ValueError("Invalid primary index")
        if primary.index[-1] >= target:
            return primary
    frame = exchange_bars("000001.SH", target, count=min(count + 1, 1200), now=now)
    required = _window(target, count)
    # During the next open session SSE may include one provisional row.
    if not frame.index[-count:].equals(required):
        raise ValueError("SSE benchmark has missing sessions")
    if not primary.empty:
        overlap = primary.index.intersection(required)[-5:]
        if len(overlap) < 5 or not np.allclose(
            primary.loc[overlap, "close"],
            frame.loc[overlap, "close"],
            atol=0.01,
            rtol=0,
        ):
            raise ValueError("Shanghai benchmark mismatch")
    return frame.loc[required]


def _verified_stock(root, symbol, target):
    from quant_system.data.a_share_universe import (
        load_authoritative_a_share_universe_for_date,
    )

    session = target.strftime("%Y-%m-%d")
    status = load_authoritative_a_share_universe_for_date(root, session)
    if not status["ready"] or symbol not in status["eligible_symbols"]:
        raise ValueError("Unverified A-share session")
    path = (
        Path(root) / "a_share" / "universe_snapshots" / session / "raw_snapshot.parquet"
    )
    data = path.read_bytes()
    if sha256(data).hexdigest() != status["raw_sha256"]:
        raise ValueError("Changed daily snapshot")
    t = pd.read_parquet(BytesIO(data))
    match = t[t.symbol == symbol]
    if len(match) != 1 or str(match.iloc[0].trade_date)[:10] != session:
        raise ValueError("Missing verified stock close")
    return match.iloc[0]


def confirmed_row(root, symbol, target, previous, feed):
    """Never splice unadjusted exchange history into a QFQ series across a rebase."""
    dates = _window(target, 6)
    required = dates[:-1]
    if not previous.index[-5:].equals(required) or not feed.index[-6:].equals(dates):
        raise ValueError("Missing prior session")
    is_index = symbol in INDICES
    if not is_index and not EQUITY.fullmatch(symbol):
        raise ValueError("Unexpected symbol")
    p = previous.iloc[-5:]
    f = feed.iloc[-6:-1]
    if not np.allclose(
        p[FIELDS[:4]], f[FIELDS[:4]], rtol=0, atol=0.01 if is_index else 1e-7
    ):
        raise ValueError("Inconsistent previous five prices")
    row = feed.iloc[-1]
    if not is_index:
        snap = _verified_stock(root, symbol, target)
        if not math.isclose(
            float(snap.prev_close), float(p.close.iloc[-1]), abs_tol=1e-7, rel_tol=0
        ):
            raise ValueError("Previous close implies a possible corporate action")
        for k in FIELDS:
            expected = float(snap["amount" if k == "turnover" else k])
            if not math.isclose(
                float(row[k]),
                expected,
                abs_tol=1.0 if k == "turnover" else 1e-7,
                rel_tol=0,
            ):
                raise ValueError("Exchange and session snapshots differ")
        if not row.low * row.volume - 1 <= row.turnover <= row.high * row.volume + 1:
            raise ValueError("Inconsistent volume units")
    return feed.iloc[-1:].copy()


def extend_close(root, symbol, end, cached, fetched, *, now=None):
    """On failure return the original data, leaving the normal stale-data guard intact."""
    if symbol not in INDICES and not EQUITY.fullmatch(symbol):
        return fetched
    try:
        now = pd.Timestamp.now(tz="UTC") if now is None else now
        target = latest_bar(CN, Timeframe.D1, now)
        if target > end or any(
            not d.empty and d.index[-1] >= target for d in (cached, fetched)
        ):
            return fetched
        if fetched.empty:
            valid = cached
        elif cached.empty:
            valid = fetched
        else:
            valid = pd.concat([cached, fetched])
            valid = valid[~valid.index.duplicated(keep="last")].sort_index()
        if len(valid) < 5 or valid.index[-1] != _window(target, 2)[0]:
            return fetched
        feed = exchange_bars(symbol, target, now=now)
        extra = confirmed_row(root, symbol, target, valid, feed)
        return extra if fetched.empty else pd.concat([fetched, extra])
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
        OverflowError,
        OSError,
        RuntimeError,
        requests.RequestException,
    ) as error:
        logger.warning(
            "SSE close unavailable for %s (%s)", symbol, type(error).__name__
        )
        return fetched
