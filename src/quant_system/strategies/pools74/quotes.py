"""Read-only input boundary for the 7.4 forward simulation."""

from __future__ import annotations

import math
import re
import time
from decimal import Decimal, InvalidOperation

import numpy as np
import pandas as pd
import requests

from quant_system.core.models import Market

from .liquidity import turnover
from .swaps import MA, B, C, Quote, U, signal

# Ratios, and adjusted extremes on the mixed-unit day, from the audited event tapes.
# Values before the event are expressed in present-day contract units.
SPLITS = {
    "CRWD": ("2026-07-02", 4.0, 215.63, 185.0),
    "SNDK": ("2026-11-20", 8.0, 94.5625, 78.31),
    "CYPH": ("2026-12-11", 0.1, 11.802, 9.8053),
}
HOUR_MS = 3600000


def normalized(history, symbol, day, window):
    d = history.loc[: pd.Timestamp(day)].tail(window).copy()
    if d.empty or d.index[-1] != pd.Timestamp(day):
        raise ValueError("Missing closed daily bar")
    if not d.bar_source.eq("okx:swap").all() or not d.index.equals(
        pd.date_range(end=day, periods=len(d))
    ):
        raise ValueError("Unconfirmed or non-native daily history")
    columns = ["open", "high", "low", "close"]
    d[columns] = d[columns].astype(float)
    if symbol in SPLITS:
        when, ratio, high, low = SPLITS[symbol]
        cut = pd.Timestamp(when)
        if cut in d.index:
            raw = float(d.at[cut, "open"]) / float(d.at[cut, "close"])
            if abs(raw / ratio - 1) < 0.40:
                d.loc[d.index < cut, columns] /= ratio
                d.at[cut, "open"] /= ratio
                d.at[cut, "high"] = high
                d.at[cut, "low"] = low
    # Unknown unit changes cannot be silently interpreted as a price breakthrough.
    change = d.close / d.close.shift()
    if not change.iloc[1:].between(0.35, 2.8).all():
        raise ValueError("Unexpected price scale change")
    return d


def daily(
    data_dir, cfg, day, tape=None, *, monthly=False, derive=signal, previous_btc=False
):
    records = {}
    for market, kind in ((U, Market.US_STOCK), (C, Market.COMMODITY), (B, Market.BTC)):
        for code in cfg.markets[kind].universe.all_symbols:
            sym = code.split("/")[0]
            if not re.fullmatch("[A-Z0-9]+", sym) or code not in (sym, "BTC/USDT"):
                raise ValueError("Unsupported instrument")
            file = (
                data_dir
                / kind.value.lower()
                / "1d"
                / (code.replace("/", "_") + ".parquet")
            )
            cached = pd.read_parquet(file)
            if (
                tape is not None
                and not cached.empty
                and cached.index.max() < pd.Timestamp(day)
            ):
                cached = tape.complete(cached, sym, day)
            d = normalized(
                cached,
                sym,
                day,
                MA[market][0]
                + int((monthly and market == C) or (previous_btc and market == B)),
            )
            one = derive(market, sym, d)
            if one:
                if one.key in records:
                    raise ValueError("Duplicate daily symbol")
                records[one.key] = one
    if not all(any(k[0] == m for k in records) for m in (U, C, B)):
        raise ValueError("At least one market is not ready")
    return records


class TapeGap(ValueError):
    """Incomplete hourly evidence. A later hour may no longer be required."""


def bars(rows, begin, end, *, mark=False):
    result = {}
    for row in rows:
        ts = int(row[0])
        if not begin <= ts < end:
            continue
        if (
            len(row) < (6 if mark else 9)
            or str(row[-1]) != "1"
            or ts % HOUR_MS
            or ts in result
        ):
            raise ValueError("Duplicate or unfinished hour")
        result[ts] = list(map(float, row[1:5] if mark else row[1:6]))
        if not all(math.isfinite(z) for z in result[ts]) or min(result[ts][:4]) <= 0:
            raise ValueError("Missing trade or mark")
    if set(result) != set(range(begin, end, HOUR_MS)):
        raise TapeGap("Incomplete hourly tape")
    return result


class FundingGap(ValueError):
    """An expected settlement is absent from the realized tape."""


class MissingSettlement(FundingGap):
    def __init__(self, stamp):
        self.stamp = stamp
        super().__init__("Funding window incomplete")


def current_interval(events, live, inst, end):
    """Verify the current active interval only. Never use a forecast as a payment."""
    if len(live) != 1:
        raise FundingGap("Unverified funding schedule")
    row = live[0]
    due, nxt, stamp = (
        int(row["fundingTime"]),
        int(row["nextFundingTime"]),
        int(row["ts"]),
    )
    last = due - (nxt - due)
    actual = [
        e for e in events if e["instId"] == inst and int(e["fundingTime"]) >= last
    ]
    if (
        row["instId"] != inst
        or row["settState"] != "settled"
        or not last < end <= stamp < min(due, end + HOUR_MS)
        or nxt - due not in {2 * HOUR_MS, 4 * HOUR_MS, 8 * HOUR_MS}
        or due % (nxt - due)
        or len(actual) != 1
        or int(actual[0]["fundingTime"]) != last
        or not math.isfinite(float(row["settFundingRate"]))
        or Decimal(row["settFundingRate"]) != Decimal(actual[0]["realizedRate"])
    ):
        raise FundingGap("Inconsistent funding schedule")
    return last, due


def funding(rows, inst, begin, end, *, interval=None, prior_window=None, receipts=()):
    due = {}
    prior = []
    for row in rows:
        stamp = int(row["fundingTime"])
        if stamp < begin and row["instId"] == inst:
            prior.append(stamp)
        if not begin <= stamp < end:
            continue
        rate = float(row["realizedRate"])
        if (
            stamp % HOUR_MS
            or stamp in due
            or row["instId"] != inst
            or not math.isfinite(rate)
        ):
            raise ValueError("Duplicate or invalid funding")
        due[stamp] = rate
    # Infer a shorter cadence only from preceding settlements, never future payments.
    last = sorted(prior)[-2:]
    cadence = last[-1] - last[-2] if len(last) == 2 else 8 * HOUR_MS
    if cadence not in {h * HOUR_MS for h in (1, 2, 4, 8)}:
        raise ValueError("Unverified funding cadence")
    previous = last[-1] if last else None
    for ts in range(begin, end, HOUR_MS):
        if ts in due:
            if previous is not None:
                cadence = ts - previous
                if cadence not in {h * HOUR_MS for h in (1, 2, 4, 8)}:
                    raise ValueError("Unexpected funding interval")
            previous = ts
            continue
        expected = ts % (8 * HOUR_MS) == 0 or (
            previous is not None and ts - previous >= cadence
        )
        # A confirmed current interval never justifies skipping an earlier gap.
        covered = any(
            proof is not None and previous == proof[0] and previous < ts < proof[1]
            for proof in (prior_window, interval)
        )
        # Only reuse a span that was fully reconciled before an independent
        # turnover check failed. Never skip a settlement or an earlier hole.
        if (
            expected
            and not covered
            and not any(
                first <= ts and previous == last and last < ts < due_at
                for first, last, due_at in receipts
            )
        ):
            raise MissingSettlement(ts)
    return due


class PublicTape:
    """Only public GET routes. Do not inherit authentication, cookies or proxy settings."""

    def __init__(self):
        self.session = requests.Session()
        self.session.trust_env = False
        self.specs = {}
        self.last = 0.0
        self.deadline = time.monotonic() + 135
        self.cache = {}
        self.entry_quotes = {}
        self.observed_turnover = {}
        self.depth_bars = {}
        self.windows = {}
        self.retry_evidence = []

    def remember(self, snapshots):
        # A new tape is created at every refresh. Keep only public evidence of
        # an already verified span, never the forecasted rate or future flows.
        for row in snapshots:
            key = (row["instId"], int(row["fundingTime"]))
            self.windows.setdefault(key, row.copy())

    def outstanding(self, through):
        cutoff = int(through.timestamp()) * 1000
        return [
            self.windows[key].copy() for key in sorted(self.windows) if key[1] > cutoff
        ]

    def checked_windows(self, cursor):
        """Persist only already reconciled public intervals on a failed depth pass."""
        floor_ms = int(cursor.timestamp()) * 1000
        proofs = {
            (a["proof"]["instId"], a["end"]): a
            for a in self.retry_evidence
            if int(a["proof"]["fundingTime"]) > floor_ms
        }
        for (inst, due), row in self.windows.items():
            boundary = int(row["ts"]) // HOUR_MS * HOUR_MS
            if due <= floor_ms or boundary <= floor_ms:
                continue
            symbol = inst.removesuffix("-USDT-SWAP")
            first = boundary
            while first > floor_ms and (symbol, first - HOUR_MS) in self.cache:
                first -= HOUR_MS
            if first < boundary:
                index = inst, boundary
                if index not in proofs or first < proofs[index]["begin"]:
                    proofs[index] = {
                        "begin": first,
                        "end": boundary,
                        "proof": row.copy(),
                    }
        return [proofs[k] for k in sorted(proofs)]

    def _receipt_spans(self, inst, events, begin, end):
        spans = []
        for item in self.retry_evidence:
            proof = item["proof"]
            first, boundary = item["begin"], item["end"]
            due = int(proof["fundingTime"])
            if proof["instId"] != inst or due <= begin or first >= end:
                continue
            if not (
                type(first) is int
                and type(boundary) is int
                and first % HOUR_MS == 0
                and first < boundary <= end
                and int(proof["ts"]) // HOUR_MS * HOUR_MS == boundary
            ):
                raise FundingGap("Invalid checked interval")
            earlier = [e for e in events if int(e["fundingTime"]) < boundary]
            last, target = current_interval(earlier, [proof], inst, boundary)
            spans.append((first, last, target))
        return spans

    def verified_previous(self, inst, events, begin):
        for key, row in sorted(self.windows.items()):
            if key[0] != inst or key[1] <= begin:
                continue
            # A proof obtained on a later replay must not certify an earlier gap.
            boundary = int(row["ts"]) // HOUR_MS * HOUR_MS
            if boundary > begin:
                continue
            earlier = [e for e in events if int(e["fundingTime"]) < boundary]
            return current_interval(earlier, [row], inst, boundary)
        return None

    def close(self):
        self.session.close()

    def get(self, route, **params):
        if route not in {
            "public/instruments",
            "market/history-candles",
            "market/history-mark-price-candles",
            "public/funding-rate-history",
            "public/funding-rate",
        }:
            raise ValueError("Not a public quote route")
        for attempt in range(2):
            if time.monotonic() >= self.deadline:
                raise TimeoutError("Public data refresh deadline")
            try:
                interval = 0.15 - (time.monotonic() - self.last)
                if interval > 0:
                    time.sleep(interval)
                self.last = time.monotonic()
                response = self.session.get(
                    "https://www.okx.com/api/v5/" + route,
                    params=params,
                    timeout=(4, 8),
                    allow_redirects=False,
                )
                response.raise_for_status()
                obj = response.json()
                if str(obj["code"]) != "0" or not isinstance(obj["data"], list):
                    raise ValueError("No public history")
                return obj["data"]
            except (requests.RequestException, ValueError):
                if attempt:
                    raise
                time.sleep(0.5)
        raise RuntimeError("Unreachable")

    def complete(self, cached, symbol, day):
        """Cover the short gap before the main scanner refreshes. Never write its store."""
        missing = pd.date_range(cached.index.max() + pd.Timedelta(days=1), day)
        if not 1 <= len(missing) <= 7:
            raise ValueError("Daily archive lag")
        end = int((pd.Timestamp(day) + pd.Timedelta(days=1)).value // 10**6)
        rows = self.get(
            "market/history-candles",
            instId=symbol + "-USDT-SWAP",
            bar="1Dutc",
            after=end,
            limit=len(missing),
        )
        extra = {}
        for row in rows:
            t = pd.Timestamp(int(row[0]), unit="ms")
            if len(row) < 9 or row[8] != "1" or t not in missing or t in extra:
                raise ValueError("Unconfirmed daily quote")
            extra[t] = [*map(float, row[1:5]), float(row[7]), "okx:swap"]
        if len(extra) != len(missing):
            raise ValueError("Incomplete daily archive")
        new = pd.DataFrame.from_dict(
            extra,
            orient="index",
            columns=["open", "high", "low", "close", "turnover", "bar_source"],
        )
        return pd.concat([cached, new.sort_index()])

    def units(self, symbol):
        if not self.specs:
            self.specs = {
                i["instId"]: i for i in self.get("public/instruments", instType="SWAP")
            }
        spec = self.specs[symbol + "-USDT-SWAP"]
        if (
            spec["state"] != "live"
            or spec["settleCcy"] != "USDT"
            or spec["ctType"] != "linear"
            or spec["ctValCcy"] != symbol
        ):
            raise ValueError("Contract terms unavailable")
        size = Decimal(spec["ctVal"])
        step, minimum = (float(size * Decimal(spec[k])) for k in ("lotSz", "minSz"))
        if not np.all(np.isfinite([step, minimum])) or min(step, minimum) <= 0:
            raise ValueError("Invalid trading unit")
        return step, minimum

    def confirm_window(self, inst, events, end):
        live = self.get("public/funding-rate", instId=inst)
        interval = current_interval(events, live, inst, end)
        kept = (
            "instId",
            "fundingTime",
            "nextFundingTime",
            "settState",
            "settFundingRate",
            "ts",
        )
        self.remember([{k: live[0][k] for k in kept}])
        return interval

    @staticmethod
    def _depth_row(row):
        # An exchange-confirmed hour with no trades is different from a missing
        # quote or contradictory volume. Unknown data delays the new study.
        amount = turnover(row)
        if amount is not None:
            return amount, amount / float(row[6])
        try:
            if (
                len(row) >= 9
                and str(row[-1]) == "1"
                and all(not isinstance(v, bool) and float(v) == 0 for v in row[5:8])
            ):
                return 0.0, 0.0
        except (TypeError, ValueError, OverflowError):
            pass
        return None

    def minute_hour(self, at, through, quote):
        """Consumed only by the independent 7.31 simulation."""
        from .minute_tape import verified_hour

        return verified_hour(self, at, through, quote)

    def capacity(self, symbol, at):
        stamp = int(at.timestamp()) * 1000
        previous = self.depth_bars.get((symbol, stamp - HOUR_MS))
        current = self.depth_bars.get((symbol, stamp))
        if stamp % HOUR_MS or previous is None or current is None:
            raise ValueError("Two confirmed, adjacent trade hours required")
        return previous[0], current[0], current[1]

    def trade_bars(self, rows, symbol, first, end):
        # Capture only published, completed trade bars already read by the
        # simulation. Do not request a second tape or condition a fill on it.
        parsed = bars(rows, first, end)
        for row in rows:
            stamp = int(row[0])
            if stamp not in parsed and stamp != first - HOUR_MS:
                continue
            key = symbol, stamp
            pair = self._depth_row(row)
            if key in self.depth_bars and self.depth_bars[key] != pair:
                pair = None
            self.depth_bars[key] = pair
            if stamp not in parsed:
                continue
            amount = turnover(row)
            if key in self.observed_turnover and self.observed_turnover[key] != amount:
                # A conflict is missing evidence, not a reason to block a price.
                amount = None
            self.observed_turnover[key] = amount
        return parsed

    def entry_quote(self, symbol, at, through):
        """Use the closed entry bar and its previous turnover, without any prior payments.

        Do not populate the settled cache. A separate account group may already
        hold this instrument and must reconcile its own realized payments.
        """
        first = int(at.timestamp() * 1000)
        end = first + HOUR_MS
        if first % HOUR_MS or end > int(through.timestamp() * 1000):
            raise ValueError("Invalid entry hour")
        key = symbol, first
        if key in self.cache:
            return self.cache[key]
        if key not in self.entry_quotes:
            step, minimum = self.units(symbol)
            rows = self.get(
                "market/history-candles",
                instId=symbol + "-USDT-SWAP",
                bar="1H",
                after=end,
                limit=2,
            )
            prices = bars(rows, first, end)[first]
            quote = Quote(*prices, step, minimum)
            self.trade_bars(rows, symbol, first, end)
            self.entry_quotes[key] = quote
        return self.entry_quotes[key]

    def read(self, symbol, at, through):
        first = int(at.timestamp()) * 1000
        if (symbol, first) in self.cache:
            return self.cache[symbol, first]
        end = min(first + 72 * HOUR_MS, int(through.timestamp()) * 1000)
        if first >= end or first % HOUR_MS or end % HOUR_MS:
            raise ValueError("Invalid hour boundary")
        try:
            return self._range(symbol, first, end, through)
        except TapeGap:
            # A stop can close the position before a later gap. Validate this
            # hour on its own. A missing current hour must still fail closed.
            if end == first + HOUR_MS:
                raise
            return self._range(symbol, first, first + HOUR_MS, through)

    def _range(self, symbol, first, end, through):
        # A provisional funding receipt belongs to this block only. Never let
        # a subsequent price / quantity conflict make it available on retry.
        prior = self.windows.copy()
        try:
            return self._reconcile(symbol, first, end, through)
        except Exception:
            self.windows = prior
            raise

    def _reconcile(self, symbol, first, end, through):
        inst = symbol + "-USDT-SWAP"
        step, minimum = self.units(symbol)
        params = {"instId": inst, "limit": 100, "after": end}
        rows = self.get("market/history-candles", bar="1H", **params)
        trades = bars(rows, first, end)
        marks = bars(
            self.get("market/history-mark-price-candles", bar="1H", **params),
            first,
            end,
            mark=True,
        )
        events = self.get("public/funding-rate-history", **params)
        if not events or not any(int(row["fundingTime"]) <= first for row in events):
            raise ValueError("Funding history unavailable")
        confirmed = self.verified_previous(inst, events, first)
        spans = self._receipt_spans(inst, events, first, end)
        try:
            rates = funding(
                events, inst, first, end, prior_window=confirmed, receipts=spans
            )
        except MissingSettlement as gap:
            if gap.stamp > first:
                # Prefetch ends before the first unverified payment. If the
                # account still holds at that hour it must request it again.
                end = gap.stamp
                trades = {t: row for t, row in trades.items() if t < end}
                interval = None
            else:
                interval = self.confirm_window(inst, events, end)
            rates = funding(
                events,
                inst,
                first,
                end,
                interval=interval,
                prior_window=confirmed,
                receipts=spans,
            )
        else:
            # A one-hour cadence may revert at an even hour. The next refresh
            # could already see the *following* settlement, so capture the
            # current span while it is independently observable.
            settled = {int(e["fundingTime"]) for e in events if e["instId"] == inst}
            if (
                end == int(through.timestamp()) * 1000
                and (end - HOUR_MS) % (2 * HOUR_MS) == 0
                and {end - HOUR_MS, end - 2 * HOUR_MS}.issubset(settled)
            ):
                try:
                    self.confirm_window(inst, events, end)
                except (
                    FundingGap,
                    ValueError,
                    KeyError,
                    TypeError,
                    InvalidOperation,
                    requests.RequestException,
                    TimeoutError,
                ):
                    # Every payment for the current window already reconciles.
                    # A later gap still requires evidence or stops the replay.
                    pass
        checked = {}
        for time_ms, prices in trades.items():
            entry = self.entry_quotes.get((symbol, time_ms))
            if entry is not None and entry != Quote(*prices, step, minimum):
                raise ValueError("Inconsistent trade bar in comparison")
            value = Quote(
                *prices, step, minimum, rates.get(time_ms, 0) * marks[time_ms][0]
            )
            key = (symbol, time_ms)
            if key in self.cache and self.cache[key] != value:
                raise ValueError("Conflicting settled quote")
            checked[key] = value
        # No partial writes on a late mismatch or a missing settlement.
        self.trade_bars(rows, symbol, first, end)
        self.cache.update(checked)
        return self.cache[symbol, first]
