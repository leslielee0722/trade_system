"""SYS46 quiet_60_breadth. Close-only research signals, next-open paper fills.

The CNY sleeve uses the scanner's verified, dated universe and full raw snapshot.
Cash is never shared. There is no verified loan feed, so sell-short candidates
are recorded as blocked. No file writes, credentials or execution gateway.
"""

from __future__ import annotations

import re
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from math import ceil, floor, fsum, isclose, isfinite
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from quant_system.core.models import Market, Timeframe
from quant_system.data.a_share_universe import (
    fetch_tencent_fqkline,
    load_authoritative_a_share_universe_for_date,
)
from quant_system.data.pit_a_share import a_share_price_limit_pct, round_cn_order_shares
from quant_system.data.sse_close import benchmark
from quant_system.live.market_clock import (
    _extended_schedule,
    latest_bar,
    session_close_utc,
)

INITIAL = 200_000.0
CN = Market.A_SHARE
# Same five-session phase as the study (1998-01-05 was day zero).
ANCHOR, ORDINAL = pd.Timestamp("2026-12-25"), 7023
SYMBOL = re.compile(r"^(?:6\d{5}\.SH|[03]\d{5}\.SZ)$")
TAX, COMMISSION, SLIP, TICK = 0.0005, 0.00025, 0.0005, 0.01


def _universe(root, date):
    status = load_authoritative_a_share_universe_for_date(root, date)
    if not status["ready"]:
        raise ValueError("沪深截面未就绪 " + date)
    path = root / "a_share" / "universe_snapshots" / date / "raw_snapshot.parquet"
    # Verify precisely the bytes we consume, even if a refresh just replaced the file.
    payload = path.read_bytes()
    if sha256(payload).hexdigest() != status["raw_sha256"]:
        raise ValueError("沪深截面已变更")
    raw = pd.read_parquet(BytesIO(payload))
    if (
        raw.symbol.duplicated().any()
        or not raw.trade_date.astype(str).str[:10].eq(date).all()
    ):
        raise ValueError("沪深报价重复或错日")
    symbols = {s for s in status["eligible_symbols"] if SYMBOL.fullmatch(s)}
    if not symbols or not symbols.issubset(set(raw.symbol)):
        raise ValueError("沪深候选资格不完整")
    bars = {
        r.symbol: r
        for r in raw.itertuples(index=False)
        if SYMBOL.fullmatch(r.symbol)
        and all(
            isfinite(x) and x > 0 for x in (r.open, r.close, r.high, r.low, r.volume)
        )
        and r.high >= max(r.open, r.close) >= min(r.open, r.close) >= r.low
    }
    return symbols, bars, status["raw_sha256"]


def _history(root, bar, day):
    """Stream one symbol. Exclude the current session and all later bars.

    Normalize qfq history to today's known raw reference. Use the same-day
    archived raw row for today's close even if the history file updates later.
    """
    path = root / "a_share" / "1d" / (bar.symbol.replace(".", "_") + ".parquet")
    if not path.is_file() or not (isfinite(bar.prev_close) and bar.prev_close > 0):
        return None
    with pq.ParquetFile(path) as f:
        table = f.read(
            columns=["timestamp", "high", "low", "close", "volume", "turnover"],
            use_threads=False,
        )
    dates = table["timestamp"].to_numpy().astype("datetime64[D]")
    vals = np.column_stack(
        [table[k].to_numpy() for k in ("high", "low", "close", "volume", "turnover")]
    )
    mask = (dates < day) & np.isfinite(vals).all(axis=1) & (vals[:, :4] > 0).all(axis=1)
    prior = np.flatnonzero(mask)[-120:]
    if len(prior) < 120:
        return None
    dates = dates[prior]
    if np.any(dates[1:] <= dates[:-1]):
        return None
    hi, lo, cl, _, amount = vals[prior].T
    scale = bar.prev_close / cl[-1]
    close = np.r_[cl * scale, bar.close]
    high = np.r_[np.maximum(hi, cl) * scale, bar.high]
    low = np.r_[np.minimum(lo, cl) * scale, bar.low]
    tr = np.maximum(high[1:], close[:-1]) - np.minimum(low[1:], close[:-1])
    dollar = float(np.median(np.r_[amount[-19:], bar.amount]))
    return dates, close, high, tr, dollar


def _tradable(bar):
    name = str(bar.name).upper()
    return (
        not any(part in name for part in ("ST", "退", "PT"))
        and isfinite(bar.prev_close)
        and bar.prev_close > 0
    )


def _scan(root, day, sessions, index, eligible, bars, holdings, weekly):
    """Only close-time decisions use today's liquidity screen or benchmark."""
    idx_close = index[day]
    index_ma = np.mean([index[k] for k in sessions[-120:]])
    count = above = covered = stale = 0
    entries = []
    atrs = {}
    tails = {}
    for sym in sorted(eligible | set(holdings)):
        bar = bars.get(sym)
        if not bar or (sym not in holdings and bar.float_mktcap_yi < 50):
            continue
        history = _history(root, bar, day)
        if history is None:
            continue
        dates, close, high, tr, dollar = history
        # Today's raw previous close only rebases the immediately preceding
        # trading session. Otherwise a missing move can look like low volatility.
        if dates[-1] != sessions[-2]:
            stale += int(sym in eligible)
            continue
        if sym in holdings and not holdings[sym].get("closes"):
            # A new position needs an independent tail for future days on
            # which it may no longer be in the scanner's eligible list.
            holdings[sym]["closes"] = close[-61:-1].tolist()
            holdings[sym]["ranges"] = tr[-15:-1].tolist()
        if sym not in eligible:
            continue
        covered += 1
        atr = float(tr[-14:].mean())
        changes = close[1:] / close[:-1] - 1
        if not (
            _tradable(bar)
            and atr > 0
            and dollar >= 30e6
            and bar.amount > 0
            and bar.float_mktcap_yi >= 50
            and dates[1] >= sessions[-145]
            and np.abs(changes).max() <= 0.25
        ):
            continue
        count += 1
        atrs[sym] = (atr, dollar * 0.005)
        bullish = bool(bar.close > close[-120:].mean())
        above += int(bullish)
        base = index.get(dates[-63])
        if base is None or sym in holdings:
            continue
        relative = bar.close / close[-64] - idx_close / base
        if bullish and weekly and relative > 0 and bar.close >= 0.9 * high[:-1].max():
            score = float(changes[-63:].std())
            if score > 0:
                entries.append((1, score, sym))
                tails[sym] = _tail(close, tr)
        if relative < 0 and bar.close < close[-120:].mean() and bar.close < bar.open:
            ma = close[-21:-1].mean()
            if bar.prev_close < ma <= bar.high and bar.close < ma:
                entries.append((-1, float(relative), sym))
    if covered == 0:
        raise ValueError("沪深缺少可复核的历史报价")
    gate = 0
    if count >= 100:
        if idx_close > index_ma and 100 * above >= 55 * count:
            gate = 1
        elif idx_close < index_ma and 100 * above <= 45 * count:
            gate = -1
    ranked = sorted(
        ((score, sym) for side, score, sym in entries if side == gate),
        key=lambda x: (x[0], sha256(f"{day}|{x[1]}".encode()).digest()),
    )
    quality = {
        "universe": len(eligible),
        "history": covered,
        "stale_history": stale,
        "liquid": count,
        "above": above,
        "gate": gate,
        "weekly": weekly,
        "index_close": idx_close,
    }
    return quality, atrs, [sym for _, sym in ranked], tails


def _tail(close, tr):
    # Save only the signal day's verified lookbacks, never a later daily file.
    return {"closes": close[-60:].tolist(), "ranges": tr[-14:].tolist()}


def _check_tail(order):
    tail = order["tail"]
    if (
        order["add"]
        or len(tail["closes"]) != 60
        or len(tail["ranges"]) != 14
        or not all(isfinite(x) and x > 0 for x in tail["closes"])
        or not all(isfinite(x) and x >= 0 for x in tail["ranges"])
        or not isclose(tail["closes"][-1], order["close"], abs_tol=1e-8)
        or not isclose(fsum(tail["ranges"]) / 14, order["atr"], abs_tol=1e-8)
    ):
        raise ValueError("沪深候选历史与信号不符")


def _fill(bar, buy):
    ref = bar.prev_close
    if not isfinite(ref) or ref <= 0 or (buy and not _tradable(bar)):
        return None
    limit = a_share_price_limit_pct(bar.symbol, name=bar.name)
    lower, upper = (floor(ref * (1 + x) * 100 + 0.5000001) for x in (-limit, limit))
    if not lower <= bar.open * 100 + 1e-7 <= upper + 2e-7:
        return None
    ticks = (
        ceil(bar.open * (1 + SLIP) * 100 - 1e-10)
        if buy
        else floor(bar.open * (1 - SLIP) * 100 + 1e-10)
    )
    if (buy and ticks >= upper) or (not buy and ticks <= lower):
        return None
    return ticks / 100


def _account(s):
    gross = fsum(p["qty"] * p["mark"] for p in s["holdings"].values())
    risk = fsum(
        p["qty"] * max(0, p["mark"] - p["stop"]) for p in s["holdings"].values()
    )
    return s["cash"] + gross, gross, risk


def _check(s):
    nav, gross, _ = _account(s)
    if not (
        isfinite(nav)
        and nav > 0
        and 0 <= s["cash"] <= nav
        and len(s["holdings"]) <= 10
        and isfinite(s["peak"])
        and s["peak"] >= max(nav, INITIAL) - 1e-5
        and isinstance(s["halted"], bool)
    ):
        raise ValueError("沪深账户余额不符")
    basis = 0.0
    for sym, p in s["holdings"].items():
        if (
            not SYMBOL.fullmatch(sym)
            or p["adds"] not in (0, 1, 2)
            or not all(
                isfinite(p[k]) and p[k] > 0
                for k in (
                    "qty",
                    "mark",
                    "initial",
                    "dist",
                    "stop",
                    "basis",
                    "initial_qty",
                    "best",
                    "fees",
                )
            )
            or p["last"] > s["date"]
            or len(p["closes"]) != 60
            or len(p["ranges"]) != 14
            or not all(isfinite(x) and x > 0 for x in p["closes"])
            or not all(isfinite(x) and x >= 0 for x in p["ranges"])
            or (s["halted"] and not p["exit"])
        ):
            raise ValueError("沪深持仓状态不符")
        basis += p["basis"] + p["fees"]
    if not isclose(
        nav, INITIAL + s["realized"] + gross - basis, abs_tol=1e-5, rel_tol=0
    ):
        raise ValueError("沪深损益核对失败")
    flows, fees = [], []
    for f in s["fills"]:
        if (
            not SYMBOL.fullmatch(f["symbol"])
            or f["action"] not in ("open", "add", "exit")
            or f["date"] > s["date"]
            or not all(isfinite(f[k]) and f[k] > 0 for k in ("qty", "price", "fee"))
        ):
            raise ValueError("沪深成交记录不符")
        sign = 1 if f["action"] == "exit" else -1
        flows.append(sign * f["qty"] * f["price"] - f["fee"])
        fees.append(f["fee"])
    if not isclose(
        s["cash"], INITIAL + fsum(flows), abs_tol=1e-5, rel_tol=0
    ) or not isclose(s["fees"], fsum(fees), abs_tol=1e-5, rel_tol=0):
        raise ValueError("沪深成交与现金账不符")
    seen = set()
    for order in s["queue"]:
        sym = order["symbol"]
        if (
            s["halted"]
            or sym in seen
            or not SYMBOL.fullmatch(sym)
            or order["add"] is not (sym in s["holdings"])
            or not all(
                isfinite(order[k]) and order[k] > 0 for k in ("atr", "close", "cap")
            )
        ):
            raise ValueError("沪深待核信号不符")
        if "tail" in order:
            _check_tail(order)
        seen.add(sym)
    if (
        s["book"]["id"] != "cn"
        or s["book"]["currency"] != "CNY"
        or s["book"]["initial"] != INITIAL
        or s["book"]["as_of"] != session_close_utc(CN, s["date"]).isoformat()
        or s["book"]["halted"] != s["halted"]
        or s["book"]["positions"] != len(s["holdings"])
        or not isclose(s["book"]["equity"], nav, abs_tol=1e-5, rel_tol=0)
        or not isclose(s["book"]["gross_pct"], 100 * gross / nav, abs_tol=1e-8)
        or not isclose(
            s["book"]["drawdown_pct"], 100 * (1 - nav / s["peak"]), abs_tol=1e-8
        )
        or not s["days"]
        or s["days"][-1]["date"] != s["date"]
        or s["days"][-1]["orders_pending"] != len(s["queue"])
    ):
        raise ValueError("沪深展示账与总账不符")


def _rebase(p, ref):
    """Same total-return approximation as research. No spendable dividend is invented."""
    if ref <= 0 or not isfinite(ref) or p["mark"] == ref:
        return
    factor = ref / p["mark"]
    for k in ("mark", "initial", "dist", "stop", "best"):
        p[k] *= factor
    for k in ("qty", "initial_qty"):
        p[k] /= factor
    for k in ("closes", "ranges"):
        p[k] = [x * factor for x in p[k]]


def _buy(s, order, bar, day):
    sym = bar.symbol
    position = s["holdings"].get(sym)
    nav, gross, risk = _account(s)
    add = position is not None
    if (
        add != order["add"]
        or nav <= 0.75 * s["peak"]
        or (not add and len(s["holdings"]) >= 10)
    ):
        return
    price = _fill(bar, True)
    if price is None:
        return
    atr = order["atr"] * bar.prev_close / order["close"]
    dist = 3 * atr
    if abs(bar.open - bar.prev_close) > atr or not 0 < dist < price:
        return
    ratio = 1.0
    room = 0.15 * nav
    if position:
        n = position["adds"]
        if (
            n >= 2
            or position["exit"]
            or bar.open - position["initial"] < (1.5, 2.5)[n] * position["dist"]
        ):
            return
        ratio = (0.5, 0.25)[n]
        room -= position["qty"] * bar.open
    budget = nav * 0.0035 * ratio * (0.5 if nav <= 0.85 * s["peak"] else 1)
    if not add:
        budget = min(budget, 0.04 * nav - risk)
    value = min(
        (s["cash"] - 5) / (1 + COMMISSION),
        room,
        nav - gross,
        order["cap"],
        budget * price / dist,
    )
    shares = value / price
    if position:
        shares = min(shares, position["initial_qty"] * ratio)
    qty = round_cn_order_shares(sym, shares)
    if not qty:
        return
    paid = qty * price
    fee = max(5.0, paid * COMMISSION)
    p = (
        position.copy()
        if position
        else {
            "initial": price,
            "initial_qty": qty,
            "dist": dist,
            "stop": price - dist,
            "best": price,
            "qty": 0,
            "basis": 0.0,
            "fees": 0.0,
            "adds": 0,
            "exit": "",
        }
    )
    p.update(
        qty=p["qty"] + qty,
        basis=p["basis"] + paid,
        fees=p["fees"] + fee,
        last=day,
        mark=bar.open,
    )
    if position:
        rate = TAX + COMMISSION
        protect = (p["basis"] + p["fees"] + 5 + p["qty"] * TICK * (1 + rate)) / (
            p["qty"] * (1 - rate) * (1 - SLIP)
        )
        p["stop"] = max(p["stop"], protect)
        if bar.open - p["stop"] < 0.25 * atr:
            return
        p["adds"] += 1
        risk -= position["qty"] * max(0, bar.open - position["stop"])
    after = nav - fee - qty * (price - bar.open)
    if (
        paid + fee > s["cash"]
        or gross + qty * bar.open > after
        or p["qty"] * bar.open > 0.15 * after
        or risk + p["qty"] * max(0, bar.open - p["stop"]) > 0.04 * after
    ):
        return
    if not add and "tail" in order:
        _check_tail(order)
        scale = bar.prev_close / order["close"]
        for key in ("closes", "ranges"):
            p[key] = [scale * x for x in order["tail"][key]]
    s["cash"] -= paid + fee
    s["holdings"][sym] = p
    _record(
        s,
        day,
        sym,
        "add" if add else "open",
        qty,
        price,
        fee,
        "盈利追加" if add else "每五日低波动排序",
    )


def _record(s, day, sym, action, qty, price, fee, reason):
    s["fees"] += fee
    s["fills"].append(
        {
            "date": day,
            "symbol": sym,
            "action": action,
            "qty": qty,
            "price": price,
            "fee": fee,
            "reason": reason,
        }
    )


def _open(s, bars, day):
    sold = set()
    for sym, p in list(s["holdings"].items()):
        bar = bars.get(sym)
        if not bar:
            continue
        _rebase(p, bar.prev_close)
        p["mark"] = bar.open
        if not p["exit"] and bar.open > p["stop"]:
            continue
        p["exit"] = p["exit"] or "跳空止损"
        if p["last"] >= day:
            raise ValueError("沪深尚未达到 T+1")
        price = _fill(bar, False)
        if price is None:
            continue
        value = p["qty"] * price
        fee = max(5.0, value * COMMISSION) + TAX * value
        s["cash"] += value - fee
        s["realized"] += value - fee - p["basis"] - p["fees"]
        _record(s, day, sym, "exit", p["qty"], price, fee, p["exit"])
        del s["holdings"][sym]
        sold.add(sym)
    if not s["halted"]:
        for order in s["queue"]:
            if not order["add"] and len(s["holdings"]) >= 10:
                break
            sym = order["symbol"]
            if sym in bars and sym not in sold:
                _buy(s, order, bars[sym], day)
    s["queue"] = []


def _close(p, bar, allow_add):
    # An entry-day stop schedules the next tradable opening. Never exit retroactively.
    closes, ranges = p["closes"], p["ranges"]
    ranges.append(max(bar.high, closes[-1]) - min(bar.low, closes[-1]))
    ranges.pop(0)
    prior_below = closes[-1] < sum(closes) / 60
    closes.append(bar.close)
    closes.pop(0)
    ma = sum(closes) / 60
    if bar.low <= p["stop"]:
        p["exit"] = p["exit"] or "日内触及止损"
    if bar.close < ma and prior_below:
        p["exit"] = p["exit"] or "连续两日低于 60 日均线"
    p["mark"] = bar.close
    p["best"] = max(p["best"], bar.close)
    p["stop"] = max(p["stop"], p["best"] - 6 * sum(ranges) / 14)
    n = p["adds"]
    return (
        allow_add
        and not p["exit"]
        and n < 2
        and bar.close > ma
        and bar.close - p["initial"] >= (1.5, 2.5)[n] * p["dist"]
    )


def _signal(symbol, action, reason, side="LONG"):
    return {
        "market": "A_SHARE",
        "symbol": symbol,
        "action": action,
        "side": side,
        "reason": reason,
    }


def _session(s, root, t, sessions, index, weekly):
    day = str(t.date())
    eligible, bars, digest = _universe(root, day)
    start = len(s["fills"])
    # Upgrade a pre-7.5.1 queue only from the then-verified raw snapshot.
    # A legacy entry without a recoverable tail still uses the existing
    # strict prior-session reconstruction in _scan, never a stale series.
    legacy = [o for o in s["queue"] if not o["add"] and "tail" not in o]
    if legacy:
        _, prior_bars, earlier_digest = _universe(root, s["date"])
        if earlier_digest != s["days"][-1]["raw_sha256"]:
            raise ValueError("沪深候选原始截面已变更")
        for order in legacy:
            old = prior_bars[order["symbol"]]
            history = _history(root, old, sessions[-2])
            if history is not None and history[0][-1] == sessions[-3]:
                order["tail"] = _tail(history[1], history[3])
                _check_tail(order)
    _open(s, bars, day)
    quality, atrs, ranked, tails = _scan(
        root,
        t.to_datetime64().astype("datetime64[D]"),
        sessions,
        index,
        eligible,
        bars,
        s["holdings"],
        weekly,
    )
    signals = [
        _signal(
            r["symbol"],
            r["action"],
            f"{r['reason']}，模拟成交 {r['qty']:g} 股，均价 {r['price']:.2f} 元",
        )
        for r in s["fills"][start:]
    ]
    add = []
    for sym, p in sorted(s["holdings"].items()):
        if "closes" not in p:
            raise ValueError("新持仓缺少历史报价")
        if sym not in bars:
            signals.append(_signal(sym, "blocked", "暂停成交或缺少报价，保留原估值"))
            continue
        if _close(p, bars[sym], quality["gate"] == 1 and sym in atrs):
            add.append(sym)
        if p["exit"]:
            signals.append(_signal(sym, "watch", p["exit"] + "，等待可成交开盘"))
    nav, gross, risk = _account(s)
    s["peak"] = max(s["peak"], nav)
    dd = 100 * (1 - nav / s["peak"])
    s["halted"] = s["halted"] or dd >= 25
    if s["halted"]:
        for p in s["holdings"].values():
            p["exit"] = p["exit"] or "触发 25% 停机"
    elif quality["gate"] == 1:
        for sym in add + ranked:
            atr, cap = atrs[sym]
            s["queue"].append(
                {
                    "symbol": sym,
                    "add": sym in add,
                    "atr": atr,
                    "cap": cap,
                    "close": bars[sym].close,
                    **({} if sym in add else {"tail": tails[sym]}),
                }
            )
        signals.extend(
            _signal(
                o["symbol"],
                "watch",
                "盈利追加待开盘复核" if o["add"] else "低波动候选待开盘复核",
            )
            for o in s["queue"][:10]
        )
    denied = (
        len(ranked)
        if quality["gate"] == -1 and len(s["holdings"]) < 10 and not s["halted"]
        else 0
    )
    signals.extend(
        _signal(sym, "blocked", "反弹失败，缺少可核验券源", "SHORT")
        for sym in ranked[: min(denied, 10)]
    )
    s["book"] = {
        "id": "cn",
        "label": "沪深低波动近高点",
        "currency": "CNY",
        "initial": INITIAL,
        "equity": nav,
        "drawdown_pct": dd,
        "gross_pct": 100 * gross / nav,
        "halted": s["halted"],
        "as_of": session_close_utc(CN, day).isoformat(),
        "positions": len(s["holdings"]),
        "signals": signals,
    }
    if max(denied, len(s["queue"])) > 10:
        s["book"]["notice"] = (
            f"共 {max(denied, len(s['queue']))} 个候选，展示排名前 10 位"
        )
    s["date"] = day
    s["days"].append(
        {
            "date": day,
            "equity": nav,
            "cash": s["cash"],
            "risk": risk,
            "denied_missing_borrow": denied,
            "raw_sha256": digest,
            "orders_pending": len(s["queue"]),
            **quality,
        }
    )
    _check(s)


def _start(s, now, calendar, i):
    # Boot may occur during the session following the last settled close.
    # The simulated auction cannot be used if it predates activation.
    s["started_at"] = now.tz_convert("UTC").isoformat()
    if i + 1 < len(calendar):
        opening = calendar[i + 1].tz_localize("Asia/Shanghai") + pd.Timedelta(
            hours=9, minutes=30
        )
        if now < opening:
            return
        reason = "首次启动时已到下一交易日开盘，跳过启动前的开盘机会"
    else:
        reason = "尚无下一交易日的可信日历，暂停安排开盘模拟"
    s["book"]["notice"] = reason
    for signal in s["book"]["signals"]:
        if signal["action"] == "watch":
            signal.update(action="blocked", reason=reason)
    s["days"][-1]["skipped_before_start"] = len(s["queue"])
    s["days"][-1]["orders_pending"] = 0
    s["queue"] = []


def advance(data_dir: Path, now: datetime, previous: dict | None) -> dict:
    """Return a complete new JSON state, or the old state on an already settled day.

    Each missing session requires its own authenticated snapshot. A failure
    discards the entire attempted update, never settling a later day over a gap.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("沪深观察时刻需要时区")
    end = latest_bar(CN, Timeframe.D1, pd.Timestamp(now))
    calendar = _extended_schedule(CN)[0].index
    if previous is None:
        s = {
            "cash": INITIAL,
            "peak": INITIAL,
            "realized": 0.0,
            "fees": 0.0,
            "halted": False,
            "holdings": {},
            "queue": [],
            "days": [],
            "fills": [],
        }
        days = [end]
    else:
        _check(previous)
        last = pd.Timestamp(previous["date"])
        if last not in calendar or last > end:
            raise ValueError("沪深模拟交易日错误")
        if last == end:
            return previous
        days = calendar[(calendar > last) & (calendar <= end)]
        s = deepcopy(previous)
    # No exchange or broker calls. The only remote read is the public index.
    count = max(200, len(days) + 150)
    series = benchmark(
        end,
        fetch_tencent_fqkline("000001.SH", bars=count, timeout=4),
        count=count,
        now=pd.Timestamp(now),
    )
    if (
        series.empty
        or not series.index.is_monotonic_increasing
        or series.index.has_duplicates
    ):
        raise ValueError("上证综指历史数据不可用")
    dates = calendar.to_numpy(dtype="datetime64[D]")
    index = {
        k: float(v)
        for k, v in zip(
            series.index.to_numpy(dtype="datetime64[D]"), series.close, strict=True
        )
        if k <= dates[calendar.get_loc(end)] and isfinite(v) and v > 0
    }
    anchor = calendar.get_loc(ANCHOR)
    for t in days:
        i = calendar.get_loc(t)
        if i < 144 or not all(k in index for k in dates[i - 119 : i + 1]):
            raise ValueError("上证综指缺少已完成交易日")
        _session(
            s, Path(data_dir), t, dates[: i + 1], index, (i - anchor + ORDINAL) % 5 == 0
        )
    if previous is None:
        _start(s, pd.Timestamp(now), calendar, calendar.get_loc(end))
        _check(s)
    return s
