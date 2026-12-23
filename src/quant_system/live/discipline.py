"""Read-only setup observations. None of these values is an execution signal."""

from __future__ import annotations

from zoneinfo import ZoneInfo

from quant_system.live.market_clock import calendar

import pandas as pd

from quant_system.core.models import Market, Timeframe


def closes(index, market, tf):
    """UTC completion times for daily exchange dates or UTC 24x7 swap bar opens."""
    dates = pd.DatetimeIndex(index)
    if market in {Market.BTC, Market.COMMODITY} or tf == Timeframe.H4:
        utc = dates.tz_localize("UTC") if dates.tz is None else dates.tz_convert("UTC")
        return utc + pd.Timedelta(hours=4 if tf == Timeframe.H4 else 24)
    zone, hour = (
        ("Asia/Shanghai", 15) if market == Market.A_SHARE else ("America/New_York", 16)
    )
    local = dates.tz_localize(None).normalize() + pd.Timedelta(hours=hour)
    regular=local.tz_localize(ZoneInfo(zone)).tz_convert("UTC")
    if market == Market.US_STOCK:
        actual = calendar(market).schedule["close"].reindex(dates.tz_localize(None).normalize())
        return pd.DatetimeIndex(actual.where(actual.notna(), regular))
    return regular


def bar_closes(df: pd.DataFrame, market: Market, tf: Timeframe) -> pd.DatetimeIndex:
    """F28 source-aware bar completion UTC timestamps: OKX `1Dutc` swap bars NEVER close before `D + 24h UTC`."""
    base_closes = closes(df.index, market, tf)
    if df.empty or "bar_source" not in df.columns or market in {Market.BTC, Market.COMMODITY} or tf == Timeframe.H4:
        return base_closes
    is_swap = df["bar_source"].fillna("").astype(str).str.strip().str.lower().isin({"okx:swap", "ccxt:okx_swap"})
    if not is_swap.any():
        return base_closes
    idx_utc = pd.DatetimeIndex(df.index)
    idx_utc = idx_utc.tz_localize("UTC") if idx_utc.tz is None else idx_utc.tz_convert("UTC")
    swap_closes = idx_utc + pd.Timedelta(hours=24)
    return pd.DatetimeIndex(swap_closes.where(is_swap.to_numpy(), base_closes))


def observations(market, symbol, tf, bars, daily, ind, aligned, fw, allow_short):
    """Only prior extremes / fully elapsed weeks. Never consume subsequent bars."""
    side = str(aligned.direction_state.iloc[-1])
    short = side == "SHORT_ONLY"
    if side != "LONG_ONLY" and not (short and allow_short):
        return []
    sign = -1 if short else 1
    price = float(bars.close.iloc[-1])
    unit = float(ind.atr14.iloc[-1])
    if not (price > 0 and unit > 0):
        return []
    result = []

    def watch(kind, level, condition, invalid):
        gap = sign * (level - price) / unit
        if 0 <= gap <= 2:
            result.append(
                {
                    "market": market.value,
                    "symbol": symbol,
                    "timeframe": tf.value,
                    "side": "空" if short else "多",
                    "kind": kind,
                    "level": round(level, 5),
                    "distance_atr": round(gap, 2),
                    "stage": "READY" if gap <= 0.5 else "WATCH",
                    "waiting_for": condition,
                    "invalidation": invalid,
                    "as_of": str(bars.index[-1]),
                    "next_check": "下根执行 K 线收盘",
                    "version": fw.rule_version,
                }
            )

    action = "跌破" if short else "突破"
    level = float((ind.ll20 if short else ind.hh20).iloc[-1])
    contracted = ind.bb_width.iloc[-6:-1].le(ind.bb_q25.iloc[-6:-1]).all()
    watch(
        "区间收缩" if contracted else "区间前沿",
        level,
        f"收盘{action}前 {fw.breakout_lookback} 根极值并复核策略条件",
        "方向失效或区间更新",
    )
    support = float(ind.ema21.iloc[-1])
    if sign * (level - price) >= 2 * unit and abs(price - support) <= unit:
        swing = float(bars.low.tail(5).min() if short else bars.high.tail(5).max())
        watch(
            "趋势回调",
            swing,
            f"收盘{action}近 5 根局部极值并确认支撑阻力",
            "趋势失效或离开回调区",
        )
    weeks = daily.index.to_period("W-SUN")
    prev = daily.loc[weeks < bars.index[-1].to_period("W-SUN")]
    by_week = prev.groupby(prev.index.to_period("W-SUN"))
    extrema = by_week.low.min() if short else by_week.high.max()
    if len(extrema) >= 12:
        key = extrema.tail(12).min() if short else extrema.tail(12).max()
        watch(
            "周线关键位",
            float(key),
            f"等待周收盘{action}此前 12 周极值",
            "方向失效或周线更新",
        )
    return result


def evidence(signal, bars, ind):
    i = bars.index.get_loc(signal.timestamp)
    row = bars.iloc[i]
    long = signal.direction.value == "LONG"
    width = row.high - row.low
    wick = (
        row.high - max(row.open, row.close)
        if long
        else min(row.open, row.close) - row.low
    )
    warnings = []
    if width > 0 and wick / width >= 0.4:
        warnings.append("上影线偏长" if long else "下影线偏长")
    distance = None
    if signal.setup_type == "BREAKOUT" and i > 0 and ind.atr14.iloc[i - 1] > 0:
        high, low = (
            (ind.tony_prior_high, ind.tony_prior_low)
            if signal.module == "TONY_CANONICAL"
            else (ind.hh20, ind.ll20)
        )
        move = row.close - high.iloc[i] if long else low.iloc[i] - row.close
        if pd.notna(move):
            distance = round(float(move / ind.atr14.iloc[i - 1]), 3)
            if distance <= 0.25:
                warnings.append("突破幅度较小")
    if signal.volatility_regime == "HIGH_VOL":
        warnings.append("波动偏高")
    return {"breakout_atr": distance, "counterpoints": warnings}


def big_winners(trades, config):
    initial = [t for t in trades if not t.add_on_flag]

    def positive(group):
        return sum(
            max(0, t.realized_pnl) * config.fx_to_base(t.currency) for t in group
        )

    total = positive(initial)
    result = []
    for threshold in (3, 5, 10):
        hits = [t for t in initial if t.r_multiple >= threshold]
        result.append(
            {
                "threshold": threshold,
                "count": len(hits),
                "sample": len(initial),
                "profit_share_pct": round(positive(hits) / total * 100, 2)
                if total
                else None,
            }
        )
    return result


def portfolio_exposure(ledger, cfg, scan, market, symbol):
    """Reprice current ledger quantities with the latest scanned marks, in base currency."""
    marks = {
        p["position_id"]: p["mark_price"]
        for p in (scan or {}).get("position_monitors", [])
    }
    equity = sum(
        (a["active_cash"] + a["vault_locked"])
        * cfg.fx_to_base(cfg.markets[Market(a["market"])].currency)
        for a in ledger.get_market_accounts()
        if cfg.markets[Market(a["market"])].enabled
    )
    risk = idea = 0.0
    missing = False
    for p in ledger.list_positions(status="OPEN"):
        m = Market(p["market"])
        if not cfg.markets[m].enabled:
            continue
        fx = cfg.fx_to_base(cfg.markets[m].currency)
        entry = p["avg_entry_price"]
        sign = 1 if p["direction"] == "LONG" else -1
        mark = marks.get(p["position_id"])
        if not mark:
            missing = True
            mark = entry
        equity += (p["margin_used"] + sign * (mark - entry) * p["quantity"]) * fx
        loss = max(0, sign * (entry - p["current_stop_price"])) * p["quantity"] * fx
        risk += loss
        if m == market and p["symbol"].upper() == symbol.upper():
            idea += loss
    for order in ledger.list_pending_oms_orders():
        m = Market(order["market"])
        ref = order.get("avg_fill_price") or order.get("ref_price")
        stop = order.get("stop_loss_price")
        remainder = max(0, order["requested_sz"] - (order.get("filled_sz") or 0))
        if not (ref and stop and order.get("ct_val")):
            missing = True
            continue
        loss = (
            abs(ref - stop)
            * remainder
            * order["ct_val"]
            * cfg.fx_to_base(cfg.markets[m].currency)
        )
        risk += loss
        if m == market and order["symbol"].upper() == symbol.upper():
            idea += loss
    return equity, risk, idea, missing
