"""Time- and unit-checked, closed public BTC-USDT-SWAP minutes. No private routes."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from math import fsum, isclose, isfinite

from .quotes import HOUR_MS

MINUTE = 60_000
PAIR = "BTC-USDT-SWAP"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def same(x, y, *, tol=1e-7):
    require(
        isclose(x, y, abs_tol=tol, rel_tol=2e-11), "Inconsistent minute observations"
    )


def price_at(price, tick, up):
    raw = Decimal(str(price)) / Decimal(str(tick))
    rounded = raw.to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)
    return float(rounded * Decimal(str(tick)))


def corridor(price, tick):
    p = Decimal(str(price))
    lo = price_at(p * Decimal("0.9989"), tick, True)
    hi = price_at(p * Decimal("1.0011"), tick, False)
    require(0 < lo < price < hi, "No open limit corridor")
    return lo, hi


@dataclass(frozen=True, slots=True)
class Bar:
    opening: float
    high: float
    low: float
    close: float
    base: float
    turnover: float | None

    def __post_init__(self):
        require(
            all(
                isfinite(v) and v > 0
                for v in (self.opening, self.low, self.high, self.close)
            )
            and self.low
            <= min(self.opening, self.close)
            <= max(self.opening, self.close)
            <= self.high
            and isfinite(self.base)
            and self.base >= 0,
            "Invalid minute price or volume",
        )
        if self.turnover is not None:
            require(
                isfinite(self.turnover)
                and self.turnover >= 0
                and (self.base > 0) == (self.turnover > 0)
                and self.low * self.base - 0.01
                <= self.turnover
                <= self.high * self.base + 0.01,
                "Inconsistent quote turnover",
            )

    def hit(self, side, stop):
        return self.base > 0 and (self.low <= stop if side == 1 else self.high >= stop)

    def supported(self, lo, hi):
        # Conservative lower bound on volume strictly inside the limit corridor.
        # A crossing of both bounds cannot locate any trade in between.
        h, l, v = self.high, self.low, self.base
        if not v or h <= lo or l >= hi:
            return 0.0
        if lo < l and h < hi:
            return v
        if (l <= lo and h >= hi) or self.turnover is None:
            return 0.0
        if h >= hi:
            bound = (hi * v - self.turnover - 0.01) / (hi - l)
        else:
            bound = (self.turnover - lo * v - 0.01) / (h - lo)
        return min(v, max(0.0, bound))

    def worst(self, side, lo, hi, tick):
        t = Decimal(str(tick))
        return (
            min(self.high, float(Decimal(str(hi)) - t))
            if side == 1
            else max(self.low, float(Decimal(str(lo)) + t))
        )


@dataclass(frozen=True, slots=True)
class MinuteHour:
    start_ms: int
    tick: float
    bars: tuple[Bar, ...]

    def __post_init__(self):
        require(
            type(self.start_ms) is int
            and self.start_ms % HOUR_MS == 0
            and len(self.bars) == 60
            and isfinite(self.tick)
            and self.tick > 0,
            "Unexpected minute window",
        )


def parse_prices(rows, stamp, quote, spec, capacity):
    """Validate the whole clock separately. Execution sees only each successive bar."""
    require(
        spec["instId"] == PAIR
        and spec["ctType"] == "linear"
        and spec["ctValCcy"] == "BTC"
        and spec["settleCcy"] == "USDT"
        and spec["state"] == "live",
        "Wrong contract",
    )
    tick, scale, lot, minimum = (
        float(spec[n]) for n in ("tickSz", "ctVal", "lotSz", "minSz")
    )
    require(
        all(isfinite(v) and v > 0 for v in (tick, scale, lot, minimum)),
        "Invalid contract",
    )
    same(scale * lot, quote.step, tol=1e-12)
    same(scale * minimum, quote.minimum, tol=1e-12)
    seq = {}
    for r in rows:
        require(
            len(r) == 9
            and str(r[8]) == "1"
            and all(type(v) in (int, float, str) for v in r),
            "Unconfirmed or missing minute",
        )
        ts = int(str(r[0]))
        require(
            stamp <= ts < stamp + HOUR_MS and ts % MINUTE == 0 and ts not in seq,
            "Future, duplicate or shifted bar",
        )
        o, h, l, c, contracts, base, amount = map(float, r[1:8])
        require(isfinite(contracts) and contracts >= 0, "Invalid contract volume")
        same(contracts * scale, base, tol=1e-10)
        for px in (o, h, l, c):
            require(isfinite(px) and px > 0, "Invalid tick")
            same(round(px / tick) * tick, px, tol=1e-9)
        seq[ts] = Bar(o, h, l, c, base, amount)
    require(len(seq) == 60, "Missing minute")
    bars = tuple(seq[k] for k in sorted(seq))
    active = [r for r in bars if r.base > 0]
    require(
        bool(active) and quote.volume > 0 and capacity is not None,
        "Missing hourly volume",
    )
    for x, y in zip(
        (
            active[0].opening,
            max(r.high for r in active),
            min(r.low for r in active),
            active[-1].close,
        ),
        (quote.opening, quote.high, quote.low, quote.close),
        strict=True,
    ):
        same(x, y)
    turnover, average = capacity
    require(
        isfinite(average) and average > 0 and isfinite(turnover) and turnover > 0,
        "Unconfirmed BTC turnover",
    )
    base = fsum(v.base for v in active)
    same(base, quote.volume * scale)
    same(base, turnover / average)
    same(fsum(v.turnover for v in active), turnover, tol=0.01)
    return MinuteHour(stamp, tick, bars)


def verified_hour(tape, at, through, quote):
    stamp = int(at.timestamp()) * 1000
    end = stamp + HOUR_MS
    require(
        at.tzinfo is not None
        and through.tzinfo is not None
        and not at.microsecond
        and stamp % HOUR_MS == 0
        and end <= int(through.timestamp()) * 1000,
        "Open or misaligned hour",
    )
    rows = tape.get(
        "market/history-candles", instId=PAIR, bar="1m", after=end, limit=60
    )
    return parse_prices(
        rows, stamp, quote, tape.specs[PAIR], tape.depth_bars.get(("BTC", stamp))
    )
