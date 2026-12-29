"""Closed-hour, restartable simulation. No exchange orders, no shared OMS state."""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from math import isclose

from . import paired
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


def advance(data_dir, cfg, now, previous=None, *, history=None, feed=PublicTape):
    """Start flat and skip every pre-activation opportunity. Replay only missing closed hours."""
    if now.tzinfo is None:
        raise ValueError("Timezone required")
    now = now.astimezone(UTC)
    tape = feed()
    days = {}

    def get_day(day):
        if day not in days:
            days[day] = (
                history(data_dir, cfg, day)
                if history
                else daily(data_dir, cfg, day, tape)
            )
        return days[day]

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
            return dict(main, us_study=prior, study_error=True)
        if main is previous and comparison is prior and not previous.get("study_error"):
            return previous
        return dict(main, us_study=comparison, study_error=False)
    finally:
        tape.close()


def _advance(now, previous, tape, get_day, *, matched):
    roles = paired.ROLES if matched else {k: k for k in LABELS}
    through = now.replace(minute=0, second=0, microsecond=0)
    if previous is None:
        start, cursor = now, through
        signals = None
        pools = [Pool(plan) for plan in roles.values()]
        fills, nav = [], []
    else:
        start = datetime.fromisoformat(previous["start"])
        cursor = datetime.fromisoformat(previous["cursor"])
        if (
            start > now
            or cursor > through
            or cursor != cursor.replace(minute=0, second=0, microsecond=0)
            or start - cursor >= HOUR
        ):
            raise ValueError("Invalid clock")
        signals = {s.key: s for s in (Signal(**row) for row in previous["signals"])}
        if len(signals) != len(previous["signals"]) or not signals:
            raise ValueError("Duplicate or empty tape")
        pools = [Pool.restore(row) for row in previous["accounts"]]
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
                keys.update(k for k, s in signals.items() if s.direct or s.early)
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
            for role, p in zip(roles, pools, strict=True):
                eligible = signals
                if role in paired.NO_US:
                    eligible = {k: v for k, v in signals.items() if k[0] != U}
                p.process(day, cursor.hour, eligible, quotes)
                for event in p.events:
                    item = dict(plan=role, **event)
                    if isinstance(tape, PublicTape):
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
                    **{role: p.equity for role, p in zip(roles, pools, strict=True)},
                )
            )
        cursor += HOUR
    return {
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
