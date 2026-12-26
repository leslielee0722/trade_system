"""Shared live preview and final preflight checks. No exchange writes."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

import pandas as pd
from fastapi import HTTPException

from quant_system.core.models import Direction, Market, Timeframe
from quant_system.data.contract_catalog import (
    executable_signal,
    is_verified_okx_swap_source,
)
from quant_system.execution.live_account import (
    AccountBlocked,
    checked_account,
    daily_risk,
    drawdown_lock,
    event,
    holdings_verified,
    monitor_fresh,
    own_funds,
    venue_pending,
)
from quant_system.execution.live_supervision import reconcile_live
from quant_system.execution.okx_adapter import (
    OKXExecutionAdapter,
    resolve_okx_inst_id,
)
from quant_system.execution.oms import PositionReconciler
from quant_system.execution.settlement import owned_live_position
from quant_system.live.market_clock import is_session_open
from quant_system.risk.allocator import excessive_gap
from quant_system.risk.pre_trade import PreTradeRiskGate

MARKETS = (Market.BTC, Market.US_STOCK, Market.COMMODITY)
QUOTE_MAX_AGE = 10


def require(condition, message):
    if not condition:
        raise HTTPException(409, message)


class SignalUnavailable(AccountBlocked):
    """Block new risk without hiding existing positions or their exit path."""


def candidates(ledger):
    # Materialize the complete set before permitting any choice from it.
    try:
        return list(_current_signals(ledger))
    except (sqlite3.Error, ValueError, KeyError, TypeError, OverflowError, AttributeError) as exc:
        raise SignalUnavailable("实盘信号数据无法核实，已暂停开仓。仍可核对持仓和平仓") from exc


def _current_signals(ledger):
    """Read the latest durable scan, including scans published by a separate worker."""
    cfg = ledger.config
    minimum = ledger.get_okx_auto_config()["min_tier"]
    live_tiers = {"MEDIUM", "HIGH"} if minimum in {"LOW", "MEDIUM"} else {"HIGH"}
    for market in MARKETS:
        if not cfg.markets.get(market) or not cfg.markets[market].enabled:
            continue
        jobs = ledger.list_scan_jobs(market=market.value, limit=1)
        if not jobs:
            continue
        job = jobs[0]
        if (
            job["status"] != "COMPLETED"
            or not job["is_complete_coverage"]
            or job["recovery_only"]
            or job["config_hash"] != cfg.config_hash()
            or job["rule_version"] != cfg.framework.rule_version
        ):
            continue
        for row in ledger.list_scan_symbol_results(job["latest_attempt_id"]):
            if row["status"] != "SIGNAL_APPROVED":
                continue
            s = row.get("signal") or {}
            if (
                row["market"] != market.value
                or row["job_id"] != job["job_id"]
                or row["attempt_id"] != job["latest_attempt_id"]
                or not isinstance(s, dict)
                or not isinstance(s.get("symbol"), str)
                or not s.get("symbol")
                or not isinstance(s.get("signal_date"), str)
                or not isinstance(s.get("confirmed_at"), str)
                or any(
                    s.get(k) is not None and not isinstance(s.get(k), str) for k in ("strategy", "reason")
                )
                or any(
                    type(s.get(k)) not in (int, float) or not math.isfinite(s[k]) or s[k] <= 0
                    for k in ("entry_price", "stop_price", "signal_atr")
                )
                or (
                    s.get("timeframe") == "1D"
                    and not job["target_close_date"] == row.get("last_bar_date") == s["signal_date"]
                )
            ):
                raise ValueError("inconsistent scan evidence")
            if (
                s.get("approved") is not True
                or s.get("conviction_tier") not in live_tiers
                or s.get("expired")
                or s.get("block_reason")
                or s.get("market") != market.value
                or s.get("symbol") != row["symbol"]
                or s.get("direction") not in ("LONG", "SHORT")
                or not is_verified_okx_swap_source(s.get("bar_source"))
                or not is_verified_okx_swap_source(s.get("benchmark_bar_source"))
                or not s.get("confirmed_at")
                or not s.get("signal_date")
                or not s.get("stop_price")
                or s.get("timeframe") != cfg.framework.execution_timeframes.get(market.value, "1D")
                or not executable_signal(s, market, Timeframe(s["timeframe"]))
            ):
                continue
            confirmed = pd.to_datetime(s["confirmed_at"], utc=True, errors="coerce")
            now = pd.Timestamp.now(tz="UTC")
            period = pd.Timedelta(s["timeframe"].replace("H", "h"))
            bar = pd.to_datetime(s["signal_date"], utc=True, errors="coerce")
            if (
                pd.isna(confirmed)
                or pd.isna(bar)
                or confirmed != bar + period
                or confirmed > now
                or now >= confirmed + period
            ):
                continue
            yield {
                **s,
                "attempt_id": job["latest_attempt_id"],
                "signal_revision": hashlib.sha256(
                    json.dumps(s, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
                ).hexdigest(),
                "signal_deadline": (confirmed + period).timestamp(),
            }


def positive(value):
    number = float(value)
    require(math.isfinite(number) and number > 0, "账户、行情或合约规格异常")
    return number


def matched_contract(adapter, market, symbol):
    result = adapter.discover_instruments([symbol])
    ids = {
        row["swap_inst_id"]
        for row in result["mapped_watchlist"]
        if row.get("symbol") == symbol and row.get("swap_inst_id")
    }
    inst = resolve_okx_inst_id(market, symbol, "SWAP", ids)
    require(
        inst in ids and inst.endswith("-USDT-SWAP"),
        "OKX 未提供该标的的可交易 USDT 永续合约",
    )
    return inst


def verify_open_locks(source, book, market):
    require(
        not source.get_scan_drain()["active"]
        and not source.get_safe_mode()["safe_mode"]
        and not source.get_kill_switch()["active"]
        and not book.get_kill_switch()["active"]
        and not source.get_market_halt(market)["active"]
        and not book.get_safe_mode()["safe_mode"]
        and not book.get_market_halt(market)["active"],
        "系统风险锁生效，禁止新增实盘仓位",
    )
    require(monitor_fresh(book, source), "实盘后台核对未就绪或超过 120 秒，禁止新增仓位")
    require(holdings_verified(book), "实盘仓位变化后尚未完成保护核对，禁止新增仓位")


def fresh_timestamp(ts):
    stamp = positive(ts) / 1000
    require(-2 <= time.time() - stamp <= QUOTE_MAX_AGE, "行情时钟偏差过大或已过期，请重新预检")
    return stamp


def check_depth(top, long, size, limit):
    levels = top.get("asks" if long else "bids")
    require(isinstance(levels, list) and levels, "盘口深度未能核实")
    prices = [positive(x[0]) for x in levels]
    require(len(prices) == len(set(prices)), "盘口档位重复，无法核实可成交张数")
    sizes = [positive(x[1]) for x in levels]
    require(
        prices[0] == top["ask1" if long else "bid1"] and prices == sorted(prices, reverse=not long),
        "盘口档位异常",
    )
    depth = sum(q for px, q in zip(prices, sizes) if (px <= limit if long else px >= limit))
    require(depth >= size, "限价范围内可见深度不足，禁止发送")
    return depth


def verify_contract(spec, market, inst):
    require(
        spec.get("inst_id") == inst
        and spec.get("state") == "live"
        and spec.get("inst_type") == "SWAP"
        and spec.get("settle_ccy") == "USDT"
        and spec.get("ct_type") == "linear"
        and spec.get("ct_val_ccy") == inst.split("-")[0]
        and positive(spec.get("ct_mult")) == 1
        and spec.get("category")
        == {Market.BTC: "1", Market.US_STOCK: "3", Market.COMMODITY: "4"}[market],
        "合约、交易类别或面值币种与策略不一致",
    )


def market_restriction(source, book, signal, positions):
    """Local eligibility only. Preview still requires a fresh, private exchange check."""
    market = Market(signal["market"])
    settings = book.config.markets[market]
    if signal["symbol"] not in settings.universe.all_symbols:
        return "该标的不在交易池"
    if signal["direction"] != Direction.LONG.value and not settings.allow_short:
        return "该市场禁止做空"
    if source.get_market_halt(market)["active"] or book.get_market_halt(market)["active"]:
        return "市场风险锁生效"
    if sum(p["market"] == market.value for p in positions) >= settings.max_open_positions:
        return "该市场已达持仓上限"
    if market == Market.US_STOCK and book.config.framework.enforce_us_swap_liquidity_hours:
        if not is_session_open(market, pd.Timestamp.now(tz="UTC")):
            return "美股非主力交易时段"
    return ""


def check_open(source, book, adapter, req, limits, previous=None, *, before_dispatch=None):
    market = Market(req.market)
    fw = book.config.framework
    verify_open_locks(source, book, market)
    checked = checked_account(book, adapter, trading=True, opening=True)
    signal = next(
        (
            s
            for s in candidates(source)
            if (s["market"], s["symbol"], s["direction"], s["attempt_id"])
            == (req.market, req.symbol, req.direction.value, req.attempt_id)
        ),
        None,
    )
    require(
        signal,
        "该信号已失效、扫描不完整或不在交易池，请刷新",
    )
    last_exit = book.last_exits().get((req.market, req.symbol, req.direction.value))
    require(
        not last_exit
        or pd.to_datetime(last_exit, utc=True) < pd.to_datetime(signal["confirmed_at"], utc=True),
        "已平仓，请等待新的同向信号",
    )
    existing = book.list_positions(status="OPEN", market=market)
    restriction = market_restriction(source, book, signal, existing)
    require(not restriction, restriction)
    require(
        not any(p["symbol"] == req.symbol for p in existing),
        "本标的已有实盘持仓，请核对后再操作",
    )
    if before_dispatch:
        inst = previous["inst_id"]
        adapter.invalidate_spec(inst)
        report = PositionReconciler(book.config, book, adapter).reconcile(
            push_wechat=False, manual_live=True, before_dispatch=before_dispatch
        )
        require(adapter.get_pending_orders() == [], "委托状态已变化，请核实在途订单")
    else:
        inst = matched_contract(adapter, market, req.symbol)
        report = reconcile_live(book, adapter, account_verified=True)
    require(
        report["status"] == "MATCHED" and report.get("simulated") is False, "实盘对账未通过，禁止新开仓"
    )
    require(not book.pending_exits() and not venue_pending(book), "有待退出或未决委托，请先核对")
    require(
        not any(p["inst_id"] == inst for p in adapter.get_open_positions()),
        "已有同合约持仓，禁止重复开仓",
    )
    balance = adapter.get_account_balance()
    wallet, available = own_funds(balance, checked)
    equity = positive(balance["total_eq_usd"])
    # Other currencies and a depegged USDT cannot enlarge the risk budget.
    risk_fx_usd = max(1.0, positive(wallet["eq_usd"] / wallet["eq"]))
    risk_equity = min(equity, wallet["eq_usd"])
    daily = daily_risk(book, equity)
    # The last check runs after the OMS has reserved exactly one entry for this ticket.
    reserved = 0
    if before_dispatch:
        created = book.get_oms_order(before_dispatch)["created_at"]
        require(
            created[:10] == daily["day"] and daily["day"] == previous["risk_day"],
            "实盘风险日已切换，请重新预检",
        )
        reserved = 1
    require(daily["entries"] - reserved < limits.max_daily_entries, "已达今日实盘开仓笔数上限")
    if problem := drawdown_lock(book, daily, limits):
        book.set_kill_switch(True, problem, mode="BLOCK_NEW_ORDERS")
        event(book, "FROZEN", "SYSTEM", reasons=["DRAWDOWN"])
        raise AccountBlocked(problem)
    spec = adapter.get_instrument_spec(inst)
    verify_contract(spec, market, inst)
    ct, lot, minimum = [positive(spec[k]) for k in ("ct_val", "lot_sz", "min_sz")]
    pos_side = "net" if checked["mode"] == "net_mode" else req.direction.value.lower()
    mark_quote = adapter.get_mark_quote(inst)
    mark = positive(mark_quote["price"])
    mark_at = fresh_timestamp(mark_quote["ts"])
    tick = spec["tick_sz_str"]
    top = adapter.get_orderbook_top(inst, depth=5)
    require(
        top and 0 <= float(top["spread_bps"]) <= fw.max_orderbook_spread_bps,
        "盘口缺失或价差过大",
    )
    quoted_at = min(mark_at, fresh_timestamp(top.get("ts")))
    bid, ask = positive(top["bid1"]), positive(top["ask1"])
    require(0 <= (ask - bid) * 20000 / (bid + ask) <= fw.max_orderbook_spread_bps, "实盘买卖价差过大")
    long = req.direction == Direction.LONG
    price = positive(top["ask1" if long else "bid1"])
    collar = Decimal(str(fw.protected_limit_slippage_bps)) / 10000
    require(collar.is_finite() and 0 <= collar <= 1, "交易滑点配置异常")
    raw_limit = Decimal(str(price)) * (1 + collar if long else 1 - collar)
    current_limit = positive(
        OKXExecutionAdapter.format_to_step(raw_limit, tick, ROUND_FLOOR if long else ROUND_CEILING)
    )
    limit = previous["limit"] if previous else current_limit
    require(
        not excessive_gap(
            req.direction,
            limit,
            positive(signal["entry_price"]),
            positive(signal.get("signal_atr")),
            fw.max_entry_gap_atr_for(market),
        ),
        "限价已超过策略允许的跳空范围",
    )
    stop = positive(
        OKXExecutionAdapter.format_to_step(
            positive(signal["stop_price"]), tick, ROUND_CEILING if long else ROUND_FLOOR
        )
    )
    require(
        (stop < min(mark, bid) and price <= limit)
        if long
        else (stop > max(mark, ask) and price >= limit),
        "报价已越过限价或止损，请重新预检",
    )
    size = req.size if req.size is not None else minimum
    require(
        size >= minimum and Decimal(str(size)) % Decimal(str(lot)) == 0,
        "数量不符合最小张数或步长",
    )
    require(
        size
        <= min(positive(spec["max_limit"]), positive(spec["max_market"]), positive(spec["max_stop"])),
        "超出限价、止损或市价平仓张数上限",
    )
    depth = check_depth(top, long, size, limit)
    terms = adapter.live_entry_terms(inst, req.direction, limit)
    require(size <= positive(terms["max_contracts"]), "超过 OKX 当前账户此方向可开张数")
    # Include the higher trigger for shorts when estimating the maximum nominal exposure.
    notional = ct * size * max(price, limit, mark, stop)
    require(notional <= limits.max_notional_usdt, "超过实盘单笔名义金额上限")
    local = next((a for a in book.get_market_accounts() if a["market"] == req.market), None)
    require(local and notional <= float(local["active_cash"]), "本市场账本可用额度不足")
    settings = book.config.markets[market]
    # Budget for both legs including a possible higher short stop price.
    fee_rate = max(0.0005, settings.commission_rate, terms["taker_cost"])
    friction = 2 * notional * (fee_rate + max(5, settings.slippage_bps) / 10000)
    require(notional + friction <= available, "逐仓 1 倍所需资金及成本超过可用 USDT")
    loss = ct * size * abs(limit - stop) + friction
    require(loss <= limits.max_loss_usdt, "超过实盘单笔预计损失上限")
    if previous:
        require(
            loss <= previous["loss"] and notional <= previous["notional"],
            "开仓金额或风险增加，请重新核对",
        )
    budget = min(fw.initial_risk_pct_for(market), fw.idea_max_risk_pct)
    if signal.get("risk_budget_pct") is not None:
        budget = min(budget, positive(signal["risk_budget_pct"]) / 100)
    unit_cap = risk_equity * budget / risk_fx_usd
    require(loss <= unit_cap, "超过实盘单笔风险上限")
    positions = book.list_positions(status="OPEN")
    marks = {x["inst_id"]: positive(x["mark_price"]) for x in report["coverage"]}
    exposure = sum(
        positive(p["quantity"]) * marks[book.linked_entry(p["position_id"])["inst_id"]] for p in positions
    )
    require(notional + exposure <= limits.max_total_usdt, "超过实盘总敞口上限")
    # Drawdown starts from current equity, including unrealized profit which can be lost.
    risk = 0
    for p in positions:
        current = marks[book.linked_entry(p["position_id"])["inst_id"]]
        existing_stop = positive(p["current_stop_price"])
        existing_market = book.config.markets[Market(p["market"])]
        plan = json.loads(book.linked_entry(p["position_id"]).get("plan_json") or "{}")
        exit_rate = (
            max(0.0005, fee_rate, existing_market.commission_rate, float(plan.get("fee_rate", 0)))
            + max(5, existing_market.slippage_bps) / 10000
        )
        risk += (abs(current - existing_stop) + max(current, existing_stop) * exit_rate) * positive(
            p["quantity"]
        )
    portfolio_room = risk_equity * fw.max_portfolio_risk_pct / risk_fx_usd - risk
    daily_room = (equity - daily["peak"] * (1 - limits.max_daily_drawdown_pct / 100)) / risk_fx_usd - risk
    high = positive(book.get_global_hwm()["high_water_mark"])
    lifetime_room = (equity - high * (1 - fw.drawdown_halt_pct)) / risk_fx_usd - risk
    require(loss <= portfolio_room, "超过实盘组合风险上限")
    require(loss <= daily_room, "预计损失超出剩余日内回撤额度")
    require(loss <= lifetime_room, "预计损失超出剩余累计回撤额度")
    loss_cap = min(unit_cap, limits.max_loss_usdt, portfolio_room, daily_room, lifetime_room)
    if before_dispatch:
        # The same reservation already passed the OMS gate. It must not self-conflict.
        serial = previous["attempt_serial"]
    else:
        gate = PreTradeRiskGate(book.config, book).check_order(
            market=market,
            symbol=req.symbol,
            inst_id=inst,
            direction=req.direction,
            size=size,
            leverage=1,
            stop_loss_price=stop,
            ref_price=price,
            limit_price=limit,
            ct_val=ct,
            check_exchange_env=True,
            simulated=False,
        )
        require(gate.passed, gate.reason)
        with book._connect() as conn:
            serial = conn.execute(
                "SELECT COUNT(*) FROM strategy_intents WHERE inst_id=? AND environment='live'", (inst,)
            ).fetchone()[0]
    return {
        "inst_id": inst,
        "attempt_serial": serial,
        "risk_day": daily["day"],
        "size": size,
        "price": price,
        "stop": stop,
        "limit": limit,
        "ct": ct,
        "notional": math.ceil(notional * 1e6) / 1e6,
        "loss": math.ceil(loss * 1e6) / 1e6,
        "mark": mark,
        "quoted_at": quoted_at,
        "depth": depth,
        "pos_side": pos_side,
        "friction": friction,
        "fee_rate": fee_rate,
        "max_contracts": terms["max_contracts"],
        "tick": tick,
        "lot": lot,
        "min_size": minimum,
        "exposure": exposure,
        "risk": risk,
        "equity": equity,
        "available": available,
        "loss_cap": loss_cap,
        "risk_fx_usd": risk_fx_usd,
        "risk_equity": risk_equity,
        "conviction_tier": signal["conviction_tier"],
        "conviction_score": float(signal.get("conviction_score") or 0),
        "signal_date": signal["signal_date"],
        "signal_deadline": signal["signal_deadline"],
        "signal_revision": signal["signal_revision"],
        "strategy": signal.get("strategy", ""),
        "reason": signal.get("reason", ""),
    }


def check_close(book, adapter, req):
    require(req.size is None, "仅支持核实后的整仓平仓，不接受自定义张数")
    identity = checked_account(book, adapter, trading=True)
    owned = [
        p
        for p in book.list_positions(status="OPEN")
        if p["market"] == req.market
        and p["symbol"] == req.symbol
        and p["direction"] == req.direction.value
    ]
    require(len(owned) == 1, "仅允许平掉本实盘账本已确认的仓位")
    position_id = owned[0]["position_id"]
    with book._connect() as conn:
        previous = conn.execute(
            """SELECT 1 FROM live_confirmations
            WHERE state IN ('REDUCE_SUBMITTED','UNKNOWN') AND
            json_extract(payload, '$.order.position_id')=?""",
            (position_id,),
        ).fetchone()
    require(not previous, "该仓位已有平仓请求，请先在 OKX 核实最终状态")
    entry = book.linked_entry(position_id)
    require(
        entry and entry["source"] == "MANUAL_OKX" and not entry["simulated"], "平仓缺少原实盘开仓记录"
    )
    inst = entry["inst_id"]
    positions = [p for p in adapter.get_open_positions() if p["inst_id"] == inst]
    require(
        len(positions) == 1 and positions[0]["direction"] == req.direction.value,
        "持仓已变化或存在多笔同合约仓位",
    )
    p = positions[0]
    require(
        owned_live_position(book, adapter, entry, p), "实盘仓位与原始成交不符，请先核对开仓时间与编号"
    )
    spec = adapter.get_instrument_spec(inst)
    ct = positive(spec["ct_val"])
    require(
        spec["inst_id"] == inst
        and spec["inst_type"] == "SWAP"
        and spec["settle_ccy"] == "USDT"
        and p.get("inst_type") == "SWAP"
        and inst.endswith("-USDT-SWAP"),
        "平仓合约与原始合约不符",
    )
    require(
        ct == entry["ct_val"]
        and p.get("pos_side")
        == ("net" if identity["mode"] == "net_mode" else req.direction.value.lower()),
        "合约面值或持仓模式变化，请核对",
    )
    require(positive(p["quantity"]) <= positive(spec["max_market"]), "超过市场单上限，请在 OKX 核实")
    require(
        positive(p["quantity"]) == positive(entry["filled_sz"])
        and math.isclose(
            positive(p["quantity"]) * ct, positive(owned[0]["quantity"]), rel_tol=1e-12, abs_tol=0
        ),
        "交易所与账本持仓数量不一致，请先对账",
    )
    require(
        p["mgn_mode"] == "isolated" and adapter.get_pending_orders(inst) == [],
        "请先核对持仓模式和在途委托",
    )
    return {
        "inst_id": inst,
        "position_id": position_id,
        "entry_exchange_ord_id": entry["exchange_ord_id"],
        "size": positive(p["quantity"]),
        "price": positive(p["mark_price"]),
        "pos_side": p["pos_side"],
        "mgn_mode": p["mgn_mode"],
        "ct": ct,
        "notional": ct * p["quantity"] * p["mark_price"],
    }
