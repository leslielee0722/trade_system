"""Operator-only OKX desk. No scheduler, shared paper orders or credential fallback."""

from __future__ import annotations

import json
import math
import os
import secrets
import time
from decimal import Decimal
from pathlib import Path
from typing import Literal

import pandas as pd
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from quant_system.api.security import ROLE_OPERATOR
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.execution.okx_adapter import (
    OKXCredentials,
    OKXExecutionAdapter,
    resolve_okx_inst_id,
)
from quant_system.execution.oms import OrderManagementSystem, PositionReconciler
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.market_clock import current_signal, is_session_open
from quant_system.risk.account_risk import key_version_fingerprint
from quant_system.risk.allocator import excessive_gap
from quant_system.risk.pre_trade import PreTradeRiskGate

MARKETS = (Market.BTC, Market.US_STOCK, Market.COMMODITY)
TTL = 60


class Preview(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    action: Literal["OPEN", "CLOSE"]
    market: Literal["BTC", "US_STOCK", "COMMODITY"]
    symbol: str = Field(min_length=1, max_length=64)
    direction: Direction
    attempt_id: str = Field(default="", max_length=128)
    size: float | None = Field(default=None, gt=0)


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: str = Field(min_length=32, max_length=96)


class Confirmation(Ticket):
    confirmation: Literal["确认实盘下单"]


def require(condition, message):
    if not condition:
        raise HTTPException(409, message)


def live_credentials(store):
    values = store._read_map()

    def get(name):
        key = "OKX_LIVE_" + name
        return (values.get(key) or os.environ.get(key) or "").strip()

    creds = OKXCredentials(
        get("API_KEY"),
        get("API_SECRET"),
        get("PASSPHRASE"),
        simulated=False,
        td_mode="isolated",
        max_leverage=1,
    )
    if not creds.is_configured or creds.api_key == store.load_okx().api_key:
        return None
    return creds


def live_book(cfg, creds):
    # Independent, stricter risk profile. Never promote or edit the worker's paper config.
    profile = cfg.model_copy(deep=True)
    profile.system.environment = "live"
    folder = (
        Path(cfg.system.data_dir)
        / "okx_manual"
        / key_version_fingerprint(creds.api_key)
    )
    profile.system.data_dir = str(folder)
    if Market.A_SHARE in profile.markets:
        profile.markets[Market.A_SHARE].enabled = False
    fw = profile.framework
    fw.initial_risk_pct = min(fw.initial_risk_pct, 0.015)
    fw.market_initial_risk_pct = {
        m: min(v, 0.015) for m, v in fw.market_initial_risk_pct.items()
    }
    fw.max_portfolio_risk_pct = min(fw.max_portfolio_risk_pct, 0.10)
    fw.drawdown_halt_pct = min(fw.drawdown_halt_pct, 0.25)
    profile.assert_exchange_allowed(simulated=False)
    book = PortfolioLedger(folder / "ledger.db", profile)
    with book._connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS live_confirmations (
            ticket TEXT PRIMARY KEY, owner TEXT NOT NULL, expires REAL NOT NULL,
            payload TEXT NOT NULL, state TEXT NOT NULL, result TEXT)""")
    return book


def candidates(ledger):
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
            s = row.get("signal") or {}
            if (
                row["status"] != "SIGNAL_APPROVED"
                or s.get("approved") is not True
                or s.get("conviction_tier") not in live_tiers
                or s.get("expired")
                or s.get("block_reason")
                or s.get("market") != market.value
                or s.get("symbol") != row["symbol"]
                or s.get("direction") not in ("LONG", "SHORT")
                or not s.get("confirmed_at")
                or not s.get("signal_date")
                or not s.get("stop_price")
                or s.get("timeframe")
                != cfg.framework.execution_timeframes.get(market.value, "1D")
                or not current_signal(s, market, Timeframe(s["timeframe"]))
            ):
                continue
            confirmed = pd.to_datetime(s["confirmed_at"], utc=True, errors="coerce")
            now = pd.Timestamp.now(tz="UTC")
            if pd.isna(confirmed) or confirmed > now:
                continue
            if market in {
                Market.BTC,
                Market.COMMODITY,
            } and now >= confirmed + pd.Timedelta(s["timeframe"].replace("H", "h")):
                continue
            yield {**s, "attempt_id": job["latest_attempt_id"]}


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


def pending_closes(book):
    with book._connect() as conn:
        rows = conn.execute("""SELECT p.position_id FROM live_confirmations c
            JOIN positions p ON p.position_id=json_extract(c.payload,'$.order.position_id')
            WHERE p.status='OPEN' AND c.state IN ('SENDING','REDUCE_SUBMITTED','UNKNOWN')""")
        return {r[0] for r in rows}


def check_open(source, book, adapter, req, previous=None):
    market = Market(req.market)
    fw = book.config.framework
    require(
        not source.get_scan_drain()["active"]
        and not source.get_safe_mode()["safe_mode"]
        and not source.get_kill_switch()["active"]
        and not book.get_kill_switch()["active"]
        and not source.get_market_halt(market)["active"],
        "系统风险锁生效，禁止新增实盘仓位",
    )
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
        signal and req.symbol in book.config.markets[market].universe.all_symbols,
        "该信号已失效、扫描不完整或不在交易池，请刷新",
    )
    last_exit = book.last_exits().get((req.market, req.symbol, req.direction.value))
    require(
        not last_exit
        or pd.to_datetime(last_exit, utc=True)
        < pd.to_datetime(signal["confirmed_at"], utc=True),
        "已平仓，请等待新的同向信号",
    )
    require(
        req.direction == Direction.LONG or book.config.markets[market].allow_short,
        "该市场禁止做空",
    )
    require(
        not any(
            p["symbol"] == req.symbol
            for p in book.list_positions(status="OPEN", market=market)
        ),
        "本标的已有实盘持仓，请核对后再操作",
    )
    require(
        len(book.list_positions(status="OPEN", market=market))
        < book.config.markets[market].max_open_positions,
        "该市场已达持仓上限",
    )
    if market == Market.US_STOCK and fw.enforce_us_swap_liquidity_hours:
        require(
            is_session_open(market, pd.Timestamp.now(tz="UTC")), "美股非主力交易时段"
        )
    inst = matched_contract(adapter, market, req.symbol)
    require(
        adapter.get_pending_orders() == [] and not book.list_pending_oms_orders(),
        "存在待确认委托，请先对账",
    )
    report = PositionReconciler(book.config, book, adapter).reconcile(
        push_wechat=False, manual_live=True
    )
    require(
        report["status"] == "MATCHED" and report.get("simulated") is False,
        "实盘对账未通过，禁止新开仓",
    )
    require(
        not any(p["inst_id"] == inst for p in adapter.get_open_positions()),
        "已有同合约持仓，禁止重复开仓",
    )
    require(
        not book.pending_exits() and not pending_closes(book), "有待退出仓位，请先核对"
    )
    balance = adapter.get_account_balance()
    require(balance.get("simulated") is False, "账户环境不匹配")
    equity = positive(balance["total_eq_usd"])
    available = positive(
        next((r["avail_bal"] for r in balance["details"] if r["ccy"] == "USDT"), 0)
    )
    drawdown = book.update_global_hwm(equity)["drawdown_pct"]
    require(drawdown < fw.drawdown_halt_pct * 100, "实盘账户触发回撤限制")
    spec = adapter.get_instrument_spec(inst)
    ct, lot, minimum = [positive(spec[k]) for k in ("ct_val", "lot_sz", "min_sz")]
    tick = spec["tick_sz_str"]
    top = adapter.get_orderbook_top(inst, depth=5)
    require(
        top and 0 <= float(top["spread_bps"]) <= fw.max_orderbook_spread_bps,
        "盘口缺失或价差过大",
    )
    require(
        top.get("ts") and -5 <= time.time() - float(top["ts"]) / 1000 <= 30,
        "盘口时间缺失或过期，请重新预检",
    )
    long = req.direction == Direction.LONG
    price = positive(top["ask1" if long else "bid1"])
    require(
        not excessive_gap(
            req.direction,
            price,
            positive(signal["entry_price"]),
            float(signal.get("signal_atr") or 0),
            fw.max_entry_gap_atr_for(market),
        ),
        "价格跳空超过策略限制",
    )
    limit = (
        previous["limit"]
        if previous
        else OKXExecutionAdapter.compute_protected_limit_price(
            req.direction,
            price,
            slippage_bps=fw.protected_limit_slippage_bps,
            tick_sz_str=tick,
        )
    )
    stop = positive(
        OKXExecutionAdapter.format_to_step(positive(signal["stop_price"]), tick)
    )
    require(
        (stop < price <= limit) if long else (stop > price >= limit),
        "报价已越过限价或止损，请重新预检",
    )
    size = req.size if req.size is not None else minimum
    require(
        size >= minimum and Decimal(str(size)) % Decimal(str(lot)) == 0,
        "数量不符合最小张数或步长",
    )
    notional = ct * size * max(price, limit)
    require(notional <= available, "逐仓 1 倍所需资金超过可用 USDT")
    settings = book.config.markets[market]
    friction = 2 * notional * (settings.commission_rate + settings.slippage_bps / 10000)
    loss = ct * size * abs(limit - stop) + friction
    budget = min(fw.initial_risk_pct_for(market), fw.idea_max_risk_pct)
    if signal.get("risk_budget_pct") is not None:
        budget = min(budget, positive(signal["risk_budget_pct"]) / 100)
    require(loss <= equity * budget, "超过实盘单笔风险上限")
    positions = book.list_positions(status="OPEN")
    risk = sum(
        abs(float(p["avg_entry_price"]) - float(p["current_stop_price"]))
        * float(p["quantity"])
        for p in positions
    )
    require(loss + risk <= equity * fw.max_portfolio_risk_pct, "超过实盘组合风险上限")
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
    return {
        "inst_id": inst,
        "size": size,
        "price": price,
        "stop": stop,
        "limit": limit,
        "ct": ct,
        "notional": round(notional, 4),
        "loss": round(loss, 4),
        "signal_date": signal["signal_date"],
        "strategy": signal.get("strategy", ""),
        "reason": signal.get("reason", ""),
    }


def check_close(book, adapter, req):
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
    inst = matched_contract(adapter, Market(req.market), req.symbol)
    positions = [p for p in adapter.get_open_positions() if p["inst_id"] == inst]
    require(
        len(positions) == 1 and positions[0]["direction"] == req.direction.value,
        "持仓已变化或存在多笔同合约仓位",
    )
    p = positions[0]
    ct = positive(adapter.get_instrument_spec(inst)["ct_val"])
    require(
        math.isclose(
            positive(p["quantity"]) * ct, positive(owned[0]["quantity"]), abs_tol=1e-8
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
        "size": positive(p["quantity"]),
        "price": positive(p["mark_price"]),
        "pos_side": p["pos_side"],
        "mgn_mode": p["mgn_mode"],
    }


def build_live_router(source, store, exclusive, adapter_factory=None):
    router = APIRouter(prefix="/api/manual-live")

    def context(request):
        if getattr(request.state, "authenticated_role", None) != ROLE_OPERATOR:
            raise HTTPException(403, "实盘需启用登录并使用操作员账户")
        require(
            source.config.system.environment == "paper" and store.load_okx().simulated,
            "仅支持从独立的模拟环境进入实盘确认页",
        )
        creds = live_credentials(store)
        require(creds, "未配置独立 OKX 实盘密钥，模拟盘仍可使用")
        book = live_book(source.config, creds)
        adapter = (adapter_factory or OKXExecutionAdapter)(creds)
        require(adapter.creds.simulated is False, "实盘通道不匹配")
        return book, adapter, request.state.authenticated_user

    @router.get("")
    def overview(request: Request):
        configured = live_credentials(store) is not None
        signals = [
            {
                k: s.get(k)
                for k in (
                    "market",
                    "symbol",
                    "direction",
                    "attempt_id",
                    "signal_date",
                    "confirmed_at",
                    "entry_price",
                    "stop_price",
                    "strategy",
                    "reason",
                )
            }
            for s in candidates(source)
        ]
        info = {
            "configured": configured,
            "signals": signals,
            "positions": [],
            "closures": [],
            "orders": [],
            "confirmations": [],
            "operator": getattr(request.state, "authenticated_role", None)
            == ROLE_OPERATOR,
        }
        if not configured or not info["operator"]:
            return info
        book, adapter, _ = context(request)
        info["account"] = adapter.creds.masked_summary()["api_key_masked"]
        positions = book.list_positions(status="OPEN")
        closing = pending_closes(book)
        for position in positions:
            position["closing"] = position["position_id"] in closing
        reserved = {
            (p["market"], p["symbol"])
            for p in positions + book.list_pending_oms_orders()
        }
        exits = book.last_exits()

        def offered(signal):
            key = (signal["market"], signal["symbol"])
            closed = exits.get((*key, signal["direction"]))
            return key not in reserved and (
                not closed
                or pd.to_datetime(closed, utc=True)
                < pd.to_datetime(signal["confirmed_at"], utc=True)
            )

        info["signals"] = [s for s in signals if offered(s)]
        with book._connect() as conn:
            rows = conn.execute("""SELECT c.payload,c.state, x.event_key AS settled, o.state AS order_state
                FROM live_confirmations c LEFT JOIN exchange_closures x
                ON x.position_id=json_extract(c.payload, '$.order.position_id')
                LEFT JOIN oms_orders o ON o.cl_ord_id=c.result
                WHERE c.state != 'PREVIEW' ORDER BY c.rowid DESC LIMIT 20""").fetchall()
            closures = conn.execute("""SELECT p.symbol,p.direction,p.exit_time,p.exit_price,p.exit_reason,p.realized_pnl
                FROM exchange_closures x JOIN positions p ON x.position_id=p.position_id
                WHERE p.status='CLOSED' ORDER BY p.exit_time DESC LIMIT 20""").fetchall()
        info.update(
            positions=positions,
            closures=[dict(row) for row in closures],
            orders=book.list_oms_orders(limit=20),
            confirmations=[
                {
                    **json.loads(row["payload"])["order"],
                    "state": "CLOSED"
                    if row["settled"]
                    and row["state"] in {"REDUCE_SUBMITTED", "UNKNOWN"}
                    else (
                        row["order_state"]
                        if row["state"]
                        in {
                            "PENDING_RECONCILIATION",
                            "PARTIALLY_FILLED",
                            "UNKNOWN_NEED_CHECK",
                            "UNKNOWN",
                        }
                        and row["order_state"]
                        else row["state"]
                    ),
                }
                for row in rows
            ],
            reconcile=book.get_last_reconcile_report(),
            blocked=book.get_kill_switch()["active"]
            or source.get_kill_switch()["active"],
        )
        return info

    @router.post("/reconcile")
    @exclusive
    def reconcile(request: Request):
        book, adapter, _ = context(request)
        try:
            report = PositionReconciler(book.config, book, adapter).reconcile(
                push_wechat=False, manual_live=True
            )
            issues = {d["type"] for d in report["discrepancies"]}
            if issues == {"PENDING_ORDER"} or (
                report["status"] == "MATCHED" and pending_closes(book)
            ):
                return {"status": "PENDING_RECONCILIATION"}
            return {"status": report["status"]}
        except Exception as exc:
            raise HTTPException(502, "实盘对账失败，请到 OKX 核对持仓与止损") from exc

    @router.post("/preview")
    @exclusive
    def preview(req: Preview, request: Request):
        book, adapter, owner = context(request)
        try:
            order = (
                check_open(source, book, adapter, req)
                if req.action == "OPEN"
                else check_close(book, adapter, req)
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                502, "无法核实实盘行情、账户或保护单，请稍后重新预检"
            ) from exc
        order.update(
            action=req.action,
            direction=req.direction.value,
            symbol=req.symbol,
            market=req.market,
        )
        payload = {
            "order": order,
            "input": req.model_dump(mode="json"),
            "config": source.config.config_hash(),
        }
        ticket = secrets.token_urlsafe(32)
        expires = time.time() + TTL
        with book._connect() as conn:
            conn.execute(
                "DELETE FROM live_confirmations WHERE state='PREVIEW' AND expires < ?",
                (time.time(),),
            )
            conn.execute(
                "INSERT INTO live_confirmations VALUES (?,?,?,?,'PREVIEW',NULL)",
                (ticket, owner, expires, json.dumps(payload, allow_nan=False)),
            )
        return dict(ticket=ticket, expires=expires, **order)

    @router.post("/cancel")
    @exclusive
    def cancel(req: Ticket, request: Request):
        book, _, owner = context(request)
        with book._connect() as conn:
            deleted = conn.execute(
                "DELETE FROM live_confirmations WHERE ticket=? AND owner=? AND state='PREVIEW'",
                (req.ticket, owner),
            ).rowcount
            require(deleted == 1, "未找到可取消的预检，请核对实盘记录")
        return {"status": "CANCELED"}

    @router.post("/confirm")
    @exclusive
    def confirm(req: Confirmation, request: Request):
        book, adapter, owner = context(request)
        with book._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM live_confirmations WHERE ticket=? AND owner=?",
                (req.ticket, owner),
            ).fetchone()
            require(
                row and row["state"] == "PREVIEW" and row["expires"] > time.time(),
                "预检已过期或已处理，请核对记录",
            )
            payload = json.loads(row["payload"])
            order = payload["order"]
            require(
                payload["config"] == source.config.config_hash(),
                "配置已变化，请重新预检",
            )
            require(
                not conn.execute(
                    "SELECT 1 FROM live_confirmations WHERE state='SENDING'"
                ).fetchone(),
                "上一笔实盘委托尚在处理中，请先核对",
            )
            payload["order"]["confirmed_at"] = time.time()
            conn.execute(
                "UPDATE live_confirmations SET state='SENDING',payload=? WHERE ticket=?",
                (json.dumps(payload), req.ticket),
            )
        original = Preview(**payload["input"])
        submitted = False
        intent = None
        state = "BLOCKED"
        result = {}
        try:
            check = (
                check_open(source, book, adapter, original, order)
                if original.action == "OPEN"
                else check_close(book, adapter, original)
            )
            require(
                all(
                    order[k] == check[k]
                    for k in check
                    if k not in {"price", "notional", "loss"}
                ),
                "实盘预检内容已变化，请重新确认",
            )
            require(
                row["expires"] > time.time()
                and live_credentials(store) == adapter.creds,
                "预检已过期或账户已变化，请重新确认",
            )
            oms = OrderManagementSystem(book.config, book, adapter)
            submitted = True
            if original.action == "OPEN":
                require(
                    not source.get_kill_switch()["active"]
                    and not source.get_safe_mode()["safe_mode"]
                    and not source.get_scan_drain()["active"],
                    "风险锁生效，禁止实盘开仓",
                )
                intent = f"live:{order['inst_id']}:{order['signal_date']}:{original.direction.value}"
                result = oms.submit_okx_order(
                    market=Market(original.market),
                    symbol=original.symbol,
                    inst_id=order["inst_id"],
                    direction=original.direction,
                    size=order["size"],
                    leverage=1,
                    order_type="limit",
                    ref_price=check["price"],
                    limit_price=order["limit"],
                    stop_loss_price=order["stop"],
                    ct_val=order["ct"],
                    source="MANUAL_OKX",
                    strategy_name=order["strategy"],
                    plan={
                        "signal_date": order["signal_date"],
                        "reason": order["reason"],
                    },
                    intent_id=intent,
                    verify_live_risk_and_protection=True,
                    operator_authorized=True,
                )
            else:
                result = oms.submit_reduce_order(
                    inst_id=order["inst_id"],
                    direction=original.direction,
                    requested_qty=order["size"],
                    mgn_mode=order["mgn_mode"],
                    pos_side=order["pos_side"],
                )
            state = result["status"]
            return {
                "status": state,
                "cl_ord_id": result.get("cl_ord_id"),
                "protection": result.get("protection_check"),
            }
        except HTTPException:
            raise
        except Exception as exc:
            state = "UNKNOWN" if submitted else "BLOCKED"
            raise HTTPException(
                409,
                "实盘结果待核实，请先核对委托与持仓，切勿重复下单"
                if submitted
                else "实盘复核失败，未提交",
            ) from exc
        finally:
            with book._connect() as conn:
                client_id = result.get("cl_ord_id")
                if intent and not client_id:
                    linked = conn.execute(
                        "SELECT cl_ord_id FROM strategy_intents WHERE intent_id=?",
                        (intent,),
                    ).fetchone()
                    if linked:
                        client_id = linked["cl_ord_id"]
                conn.execute(
                    "UPDATE live_confirmations SET state=?, result=? WHERE ticket=?",
                    (state, client_id, req.ticket),
                )

    return router
