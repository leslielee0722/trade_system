"""Closed-hour, restartable simulation. No exchange orders, no shared OMS state."""

from __future__ import annotations

import logging
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from functools import cache
from math import isclose

from . import (
    allocation,
    budgets,
    capital,
    channels,
    combo,
    depth,
    minute,
    paired,
    permits,
)
from .quotes import PublicTape, daily
from .swaps import LABELS, NAMES, B, C, Pool, Signal, U

HOUR = timedelta(hours=1)
logger = logging.getLogger(__name__)


def status(pool, signals, cursor, start):
    candidates = []
    next_open = cursor.replace(hour=1)
    can_enter = next_open >= max(cursor, start)
    for key, s in signals.items():
        held = pool.positions.get(key)
        side = held.side if held else s.direction(pool.plan)
        if not side:
            continue
        action = "watch"
        if held:
            reason = f"持有，模拟保护价 {held.stop:.6g}"
            if held.pending or pool.halt:
                action, reason = "exit", "等待可成交时段退出"
            elif s.market == B and pool.trim:
                action, reason = "trim", "日终风险超过 10%，等待减仓"
            elif (
                s.market == B and pool.probe and not pool.confirmed and s.direct != side
            ):
                reason = "试仓中，40 日突破确认前禁止追加"
            elif can_enter and pool._qualifies(held, s, s.close):
                action, reason = "add", "已有浮盈，待次日开盘复核风险与资金"
        elif pool.halt or key in pool.blocked:
            action, reason = "blocked", "账户暂停或当日已退出、减仓"
        elif not can_enter:
            reason = "本日入场时点已过，仅观察，不补单"
        else:
            reason = {
                B: "40 日突破" if s.direct else "10 日试仓",
                C: "30 日突破",
                U: "重回 10 日均线",
            }[s.market]
            reason += "，待成交量、跳空与共池额度复核"
        candidates.append(
            {
                "market": NAMES[s.market],
                "symbol": s.symbol,
                "side": "LONG" if side == 1 else "SHORT",
                "action": action,
                "reason": reason,
            }
        )
    return {
        "id": pool.plan,
        "label": LABELS[pool.plan],
        "currency": "USDT",
        "initial": pool.start,
        "equity": pool.equity,
        "drawdown_pct": 100 * max(0, 1 - pool.equity / pool.peak),
        "gross_pct": 100 * pool.gross / pool.equity,
        "halted": pool.halt,
        "as_of": cursor.isoformat(),
        "positions": len(pool.positions),
        "signals": candidates,
    }


def advance(
    data_dir,
    cfg,
    now,
    previous=None,
    *,
    history=None,
    feed=PublicTape,
    channel_history=None,
    permit_history=None,
):
    """Start flat and skip every pre-activation opportunity. Replay only missing closed hours."""
    if now.tzinfo is None:
        raise ValueError("Timezone required")
    now = now.astimezone(UTC)
    tape = feed()
    days = {}

    def get_day(day, *, monthly=False):
        # Only the new monthly strategy needs a 91st observation. Never extend
        # the required history of any already running comparison.
        extended = monthly and not history and day.weekday() == 2 and day.day <= 7
        key = day, extended
        if key not in days:
            if history:
                days[key] = history(data_dir, cfg, day)
            elif extended:
                days[key] = daily(data_dir, cfg, day, tape, monthly=True)
                if (day, False) in days:
                    old = days[day, False]
                    if set(old) != set(days[key]) or any(
                        old[k] != replace(v, vote=0) for k, v in days[key].items()
                    ):
                        raise ValueError("Changed daily history across comparisons")
            else:
                days[key] = daily(data_dir, cfg, day, tape)
        return days[key]

    def variant_day(day, reader, derive, extra=False):
        if reader:
            return reader(data_dir, cfg, day)
        observed = daily(
            data_dir,
            cfg,
            day,
            tape,
            derive=derive,
            **({"previous_btc": True} if extra else {}),
        )
        original = days.get((day, False))
        if original is not None and (
            set(original) != set(observed)
            or any(
                any(getattr(observed[k], f) != v for f, v in vars(prev).items())
                for k, prev in original.items()
            )
        ):
            raise ValueError("Inconsistent history across comparison and primary")
        return observed

    try:
        main = _advance(now, previous, tape, get_day, matched=False)
        prior = previous.get("us_study") if previous else None
        try:
            if (
                previous
                and "us_study" in previous
                and prior is None
                and not previous.get("study_error")
            ):
                raise ValueError("Missing comparison")
            comparison = _advance(now, prior, tape, get_day, matched=True)
            paired.summary(comparison)
        except Exception as exc:  # noqa: BLE001 - a new comparison cannot reset or stall the primary books
            logger.warning("US comparison deferred (%s)", type(exc).__name__)
            comparison = dict(main, us_study=prior, study_error=True)
        else:
            if (
                main is previous
                and comparison is prior
                and not previous.get("study_error")
            ):
                comparison = previous
            else:
                comparison = dict(main, us_study=comparison, study_error=False)
        for branch in ("depth", "combo", "capital", "budget"):
            comparison = _study(branch, now, comparison, previous, tape, get_day)
        if not history or channel_history or (previous and "channel_study" in previous):
            comparison = _study(
                "channel",
                now,
                comparison,
                previous,
                tape,
                lambda d: variant_day(d, channel_history, channels.derive),
            )

        @cache
        def permit_day(day):
            return variant_day(day, permit_history, permits.derive, True)

        if not history or permit_history or (previous and "permit_study" in previous):
            comparison = _study(
                "permit",
                now,
                comparison,
                previous,
                tape,
                permit_day,
            )

        @cache
        def minute_hour(at, through, quote):
            return tape.minute_hour(at, through, quote)

        for branch in ("minute", "allocation"):
            if ((not history or permit_history) and hasattr(tape, "minute_hour")) or (
                previous and branch + "_study" in previous
            ):
                comparison = _study(
                    branch, now, comparison, previous, tape, permit_day, minute_hour
                )
        return comparison
    finally:
        tape.close()


def _minute_reader(tape, at, through, quotes, minute_hour=None):
    # Both groups of independent alternatives observe a single immutable, closed hour.
    # Do not fetch again during a partial replay or consult another symbol.
    @cache
    def load():
        return (minute_hour or tape.minute_hour)(at, through, quotes[minute.BTC])

    def read(day, hour, quote):
        if (day, hour, quote) != (at.date().isoformat(), at.hour, quotes[minute.BTC]):
            raise ValueError("Minute clock mismatch")
        return load()

    return read


def _study(branch, now, state, previous, tape, get_day, minute_hour=None):
    old = previous or {}
    name = branch + "_study"
    error = branch + "_error"
    evidence = branch + "_evidence"
    saved = old.get(name)
    if not hasattr(tape, "capacity") or (
        branch in ("minute", "allocation") and not hasattr(tape, "minute_hour")
    ):
        if name in old:
            return {**state, name: saved, error: True, evidence: old.get(evidence, [])}
        return state
    experiment = {
        "depth": depth,
        "combo": combo,
        "capital": capital,
        "channel": channels,
        "budget": budgets,
        "permit": permits,
        "minute": minute,
        "allocation": allocation,
    }[branch]
    paired_entries = branch == "combo"
    try:
        if name in old and saved is None and not old.get(error):
            raise ValueError("Missing comparison record")
        if isinstance(tape, PublicTape):
            tape.retry_evidence = old.get(evidence, []) if old.get(error) else []
        reader = (lambda d: get_day(d, monthly=True)) if paired_entries else get_day
        latest = _advance(
            now,
            saved,
            tape,
            reader,
            matched=True,
            limited=True,
            combined=paired_entries,
            attribution=branch == "capital",
            channel=branch == "channel",
            budget=branch == "budget",
            permit=branch in ("permit", "minute", "allocation"),
            staged=branch in ("minute", "allocation"),
            allocated=branch == "allocation",
            minute_hour=minute_hour,
        )
        experiment.summary(latest)
    except Exception as exc:  # noqa: BLE001 - restore each group independently
        logger.warning("%s study deferred (%s)", branch, type(exc).__name__)
        failed = {**state, name: saved, error: True}
        if isinstance(tape, PublicTape) and saved:
            try:
                failed[evidence] = tape.checked_windows(
                    datetime.fromisoformat(saved["cursor"])
                )
            except (KeyError, TypeError, ValueError, OverflowError):
                failed[evidence] = tape.retry_evidence
        return failed
    if state is previous and latest is saved and not old.get(error):
        return previous
    result = {**state, name: latest, error: False}
    result.pop(evidence, None)
    return result


def _advance(
    now,
    previous,
    tape,
    get_day,
    *,
    matched,
    limited=False,
    combined=False,
    attribution=False,
    channel=False,
    budget=False,
    permit=False,
    staged=False,
    allocated=False,
    minute_hour=None,
):
    roles = paired.ROLES if matched else {k: k for k in LABELS}
    factory = Pool
    version = "7.8" if combined else "7.7"
    if limited:
        roles = combo.PLANS if combined else depth.PLANS
        factory = combo.ComboPool if combined else depth.DepthPool
        if attribution:
            version, roles, factory = (
                capital.VERSION,
                capital.PLANS,
                capital.CapitalPool,
            )
        if channel:
            version, roles, factory = (
                channels.VERSION,
                channels.PLANS,
                channels.ChannelPool,
            )
        if budget:
            version, roles, factory = budgets.VERSION, budgets.PLANS, budgets.BudgetPool
        if permit:
            version, roles, factory = permits.VERSION, permits.PLANS, permits.PermitPool
        if allocated:
            version, roles, factory = (
                allocation.VERSION,
                allocation.PLANS,
                allocation.AllocationPool,
            )
        elif staged:
            version, roles, factory = minute.VERSION, minute.PLANS, minute.MinutePool
    through = now.replace(minute=0, second=0, microsecond=0)
    if previous is None:
        start, cursor = now, through
        signals = None
        pools = (
            [factory(role) for role in roles]
            if limited
            else [Pool(plan) for plan in roles.values()]
        )
        fills, nav = [], []
    else:
        if channel:
            channels.summary(previous)
        if budget:
            budgets.summary(previous)
        if allocated:
            allocation.summary(previous)
        elif staged:
            minute.summary(previous)
        elif permit:
            permits.summary(previous)
        start = datetime.fromisoformat(previous["start"])
        cursor = datetime.fromisoformat(previous["cursor"])
        if (
            start > now
            or cursor > through
            or cursor != cursor.replace(minute=0, second=0, microsecond=0)
            or start - cursor >= HOUR
        ):
            raise ValueError("Invalid clock")

        def decode(row):
            if permit:
                return permits.decode(row)
            if channel:
                return channels.decode(row)
            return Signal(**row)

        signals = {s.key: s for s in map(decode, previous["signals"])}
        if len(signals) != len(previous["signals"]) or not signals:
            raise ValueError("Duplicate or empty tape")
        if limited and previous["version"] != version:
            raise ValueError("Unexpected capacity version")
        pools = [factory.restore(row) for row in previous["accounts"]]
        if matched and [row.get("role") for row in previous["accounts"]] != list(roles):
            raise ValueError("Comparison roster changed")
        if [p.plan for p in pools] != list(roles.values()) or any(
            p.cost != 1 for p in pools
        ):
            raise ValueError("Account roster changed")
        fills, nav = list(previous["fills"]), list(previous["nav"])
        if cursor == through:
            return previous
        if isinstance(tape, PublicTape):
            tape.remember(previous.get("funding_windows", []))
    if signals is None:
        signals = get_day(cursor.date() - timedelta(days=1))
    while cursor < through:
        quotes = {}
        day = cursor.date().isoformat()
        if cursor >= start:
            held = set().union(*(p.positions for p in pools))
            keys = held.copy()
            if cursor.hour == 1:
                keys.update(
                    k
                    for k, s in signals.items()
                    if s.direct
                    or s.early
                    or (combined and k[0] == C and s.vote)
                    or ((channel or permit) and k[0] == B and s.code(True))
                )
            for k in sorted(keys):
                if k not in held and isinstance(tape, PublicTape):
                    quotes[k] = tape.entry_quote(k[1], cursor, through)
                else:
                    quotes[k] = tape.read(k[1], cursor, through)
            if any(
                not 0.35 <= q.opening / signals[k].close <= 2.8
                or not 0.35 <= q.close / signals[k].close <= 2.8
                for k, q in quotes.items()
            ):
                raise ValueError("Unverified price scale")
            if limited:
                volumes = {k: tape.capacity(k[1], cursor) for k in keys if k[0] != B}
            if staged:
                minute_reader = _minute_reader(
                    tape, cursor, through, quotes, minute_hour
                )
            for role, p in zip(roles, pools, strict=True):
                if staged:
                    p.minute_source = minute_reader
                eligible = signals
                if role in paired.NO_US:
                    eligible = {k: v for k, v in signals.items() if k[0] != U}
                if limited:
                    p.process(day, cursor.hour, eligible, quotes, volumes)
                else:
                    p.process(day, cursor.hour, eligible, quotes)
                for event in p.events:
                    item = dict(plan=role, **event)
                    if (
                        isinstance(tape, PublicTape)
                        and "hour_turnover_usdt" not in item
                    ):
                        key = event["symbol"], int(cursor.timestamp()) * 1000
                        item["hour_turnover_usdt"] = tape.observed_turnover.get(key)
                    fills.append(item)
                p.events.clear()
        if cursor.hour == 23:
            signals = get_day(cursor.date())
            for p in pools:
                if any(
                    not isclose(
                        quotes[k].close,
                        signals[k].close,
                        rel_tol=1e-9,
                        abs_tol=1e-10,
                    )
                    for k in p.positions
                ):
                    raise ValueError("Hourly and daily closes disagree")
                p.close(signals)
                p.blocked.clear()
            nav.append(
                dict(
                    date=day,
                    **(channels.observation(signals) if channel else {}),
                    **(permits.observation(signals) if permit else {}),
                    **{role: p.equity for role, p in zip(roles, pools, strict=True)},
                )
            )
        cursor += HOUR
    return {
        **({"version": version} if limited else {}),
        "start": start.isoformat(),
        "cursor": cursor.isoformat(),
        "signal_day": (cursor.date() - timedelta(days=1)).isoformat(),
        "funding_windows": tape.outstanding(through)
        if isinstance(tape, PublicTape)
        else [],
        "accounts": [
            dict(p.dump(), role=key) if matched else p.dump()
            for key, p in zip(roles, pools, strict=True)
        ],
        "signals": [asdict(s) for s in signals.values()],
        "fills": fills,
        "nav": nav,
        "books": [] if matched else [status(p, signals, cursor, start) for p in pools],
    }
