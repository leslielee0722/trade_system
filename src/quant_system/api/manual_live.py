"""Operator-only OKX desk. No scheduler, shared paper orders or credential fallback."""

from __future__ import annotations

import json
import os
import secrets
import time
from functools import wraps
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from quant_system.api.live_checks import (
    QUOTE_MAX_AGE,
    SignalUnavailable,
    candidates,
    check_close,
    check_open,
    positive,
    require,
    verify_open_locks,
)
from quant_system.api.live_overview import account_overview
from quant_system.api.security import ROLE_OPERATOR
from quant_system.core.models import Direction, Market
from quant_system.execution.live_account import (
    AccountBlocked,
    LiveLimits,
    account_lock,
    checked_account,
    daily_risk,
    event,
    live_book,
    live_credentials,
    manual_release_window,
    monitor_fresh,
    own_funds,
    ticket_digest,
    venue_pending,
)
from quant_system.execution.live_authority import (
    LiveBlocked,
    LivePermit,
    OrderRejected,
    confirmed_submission,
)
from quant_system.execution.live_supervision import reconcile_live, recover_interrupted
from quant_system.execution.okx_adapter import (
    OKXExecutionAdapter,
)
from quant_system.execution.oms import OrderManagementSystem

TTL = 60


class LiveRoute(APIRoute):
    """FastAPI validation errors otherwise echo inputs, including confirmation credentials."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                raise HTTPException(422, "实盘请求格式错误，请核对市场、张数和确认信息") from exc

        return handle


class Preview(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    action: Literal["OPEN", "CLOSE"]
    market: Literal["BTC", "US_STOCK", "COMMODITY"]
    symbol: str = Field(min_length=1, max_length=64)
    direction: Direction
    attempt_id: str = Field(default="", max_length=128)
    size: float | None = Field(default=None, gt=0, strict=True)


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket: str = Field(min_length=32, max_length=96)


class Reopen(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: Literal["恢复实盘开仓"]
    lock_id: str = Field(min_length=1, max_length=96)


class Confirmation(Ticket):
    confirmation: Literal["确认实盘下单"]


def build_live_router(source, store, exclusive, adapter_factory=None):
    router = APIRouter(prefix="/api/manual-live", route_class=LiveRoute)

    def context(request, *, read_only=False):
        if getattr(request.state, "authenticated_role", None) != ROLE_OPERATOR:
            raise HTTPException(403, "实盘需启用登录并使用操作员账户")
        require(
            source.config.system.environment == "paper" and store.load_okx().simulated,
            "仅支持从独立的模拟环境进入实盘确认页",
        )
        creds = live_credentials(store)
        require(creds, "未配置独立 OKX 实盘密钥，模拟盘仍可使用")
        book = live_book(source.config, creds, read_only=read_only)
        adapter = (adapter_factory or OKXExecutionAdapter)(creds)
        require(adapter.creds.simulated is False, "实盘通道不匹配")
        return book, adapter, request.state.authenticated_user

    def locked(fn):
        @wraps(fn)
        def call(*args, **kwargs):
            request = kwargs["request"]
            try:
                with manual_release_window(source.db_path.parent):
                    account = context(request)
                    with account_lock(account[0]), account[1].live_connection():
                        request.state.live_account = account
                        recover_interrupted(account[0])
                        return fn(*args, **kwargs)
            except AccountBlocked as exc:
                raise HTTPException(409, str(exc)) from exc

        return call

    def scoped_ticket(request, ticket):
        session = request.cookies.get("qsys_session") or "direct"
        return ticket_digest(session + "|" + ticket)

    @router.get("")
    def overview(request: Request):
        configured = live_credentials(store) is not None
        blockers = []
        try:
            current = candidates(source)
        except SignalUnavailable as exc:
            current = []
            blockers.append(str(exc))
        signals = [
            {
                k: s.get(k)
                for k in (
                    "market",
                    "symbol",
                    "direction",
                    "attempt_id",
                    "signal_date",
                    "signal_deadline",
                    "confirmed_at",
                    "entry_price",
                    "stop_price",
                    "strategy",
                    "reason",
                )
            }
            for s in current
        ]
        info = {
            "configured": configured,
            "signals": signals,
            "positions": [],
            "closures": [],
            "orders": [],
            "confirmations": [],
            "operator": getattr(request.state, "authenticated_role", None) == ROLE_OPERATOR,
        }
        info.update(server_time=time.time(), monitor_required=True, events=[], blockers=blockers)
        try:
            limits = LiveLimits.read(store)
            info["limits"] = limits.public()
        except AccountBlocked as exc:
            limits = None
            info["blockers"].append(str(exc))
        if not configured or not info["operator"]:
            return info
        book, adapter, _ = context(request, read_only=True)
        return account_overview(source, book, adapter, info, limits)

    @router.post("/pause")
    def pause(request: Request):
        # Never wait on a network operation to stop a new order.
        book, _, owner = context(request)
        book.set_kill_switch(True, "操作员已禁止实盘新开仓", mode="BLOCK_NEW_ORDERS")
        with book._connect() as conn:
            conn.execute(
                "DELETE FROM live_confirmations WHERE state='PREVIEW' AND json_extract(payload,'$.order.action')='OPEN'"
            )
        event(book, "PAUSED", owner)
        return {"status": "PAUSED"}

    @router.post("/resume")
    @exclusive
    @locked
    def resume(req: Reopen, request: Request):
        book, adapter, owner = request.state.live_account
        require(book.get_kill_switch().get("lock_id") == req.lock_id, "风险锁已变化，请重新核对")
        try:
            limits = LiveLimits.read(store)
            identity = checked_account(book, adapter, trading=True, opening=True)
            report = reconcile_live(book, adapter, account_verified=True)
            require(
                report["status"] == "MATCHED" and not venue_pending(book) and not book.pending_exits(),
                "仍有未决实盘风险，请先核对",
            )
            balance = adapter.get_account_balance()
            own_funds(balance, identity)
            equity = positive(balance["total_eq_usd"])
            risk = daily_risk(book, equity)
            dd = book.get_global_hwm()
            require(
                risk["drawdown_pct"] < limits.max_daily_drawdown_pct
                and dd["drawdown_pct"] < book.config.framework.drawdown_halt_pct * 100,
                "账户仍在回撤限制内，不能解除风险锁",
            )
            require(
                not source.get_kill_switch()["active"]
                and not source.get_safe_mode()["safe_mode"]
                and not source.get_scan_drain()["active"]
                and not book.get_safe_mode()["safe_mode"]
                and (monitor_fresh(book, source))
                and live_credentials(store) == adapter.creds,
                "系统限制或巡检异常，请先核查",
            )
            with book._connect() as conn:
                updated = conn.execute(
                    """UPDATE app_kv SET value_json=json_set(value_json,
                        '$.active',json('false'),'$.mode','NONE','$.reason','','$.incident',NULL,
                        '$.updated_at',strftime('%Y-%m-%dT%H:%M:%SZ','now')),
                        updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
                        WHERE key='kill_switch' AND json_extract(value_json,'$.active')=1
                        AND json_extract(value_json,'$.lock_id')=?""",
                    (req.lock_id,),
                )
                require(updated.rowcount == 1, "风险锁已变化，请重新核对")
                conn.execute(
                    "DELETE FROM live_confirmations WHERE state='PREVIEW' AND json_extract(payload,'$.order.action')='OPEN'"
                )
            event(book, "RESUMED", owner)
            return {"status": "RESUMED"}
        except (HTTPException, AccountBlocked):
            raise
        except Exception as exc:
            raise HTTPException(502, "无法核实实盘账户，不解除风险锁") from exc

    @router.post("/reconcile")
    @exclusive
    @locked
    def reconcile(request: Request):
        book, adapter, owner = request.state.live_account
        try:
            report = reconcile_live(book, adapter)
            event(book, "RECONCILED", owner, status=report["status"])
            return {"status": report["status"]}
        except AccountBlocked:
            raise
        except Exception as exc:
            book.set_kill_switch(True, "实盘对账失联，请核查 OKX 账户")
            raise HTTPException(502, "实盘对账失败，请到 OKX 核对持仓与止损") from exc

    @router.post("/preview")
    @exclusive
    @locked
    def preview(req: Preview, request: Request):
        book, adapter, owner = request.state.live_account
        try:
            limits = LiveLimits.read(store) if req.action == "OPEN" else None
            order = (
                check_open(source, book, adapter, req, limits)
                if limits
                else check_close(book, adapter, req)
            )
        except LiveBlocked as exc:
            event(book, "PREVIEW_BLOCKED", owner, action=req.action, market=req.market)
            raise HTTPException(409, str(exc)) from exc
        except (HTTPException, AccountBlocked):
            event(book, "PREVIEW_BLOCKED", owner, action=req.action, market=req.market)
            raise
        except Exception as exc:
            event(book, "PREVIEW_UNAVAILABLE", owner, action=req.action, market=req.market)
            raise HTTPException(502, "无法核实实盘行情、账户或保护单，请稍后重新预检") from exc
        order.update(
            action=req.action, direction=req.direction.value, symbol=req.symbol, market=req.market
        )
        require(live_credentials(store) == adapter.creds, "账户已变化，请重新预检")
        payload = {
            "order": order,
            "input": req.model_dump(mode="json"),
            "config": source.config.config_hash(),
            "limits": limits.public() if limits else None,
            "version": 2,
            "commit": os.getenv("DEPLOYMENT_COMMIT", "local"),
        }
        ticket = secrets.token_urlsafe(32)
        now = time.time()
        expires = now + TTL
        if req.action == "OPEN":
            expires = min(expires, order["signal_deadline"])
            require(expires > now, "信号已过期，请刷新")
        with book._connect() as conn:
            conn.execute("DELETE FROM live_confirmations WHERE state='PREVIEW' AND expires < ?", (now,))
            conn.execute(
                "INSERT INTO live_confirmations VALUES (?,?,?,?,'PREVIEW',NULL)",
                (scoped_ticket(request, ticket), owner, expires, json.dumps(payload, allow_nan=False)),
            )
        event(book, "PREVIEW", owner, action=req.action, market=req.market, symbol=req.symbol)
        return dict(
            ticket=ticket,
            expires=expires,
            server_time=now,
            attempt_id=req.attempt_id,
            account=adapter.creds.masked_summary()["api_key_masked"],
            **order,
        )

    @router.post("/cancel")
    @exclusive
    def cancel(req: Ticket, request: Request):
        book, _, owner = context(request)
        with book._connect() as conn:
            deleted = conn.execute(
                "DELETE FROM live_confirmations WHERE ticket=? AND owner=? AND state='PREVIEW'",
                (scoped_ticket(request, req.ticket), owner),
            ).rowcount
            require(deleted == 1, "未找到可取消的预检，请核对实盘记录")
        event(book, "PREVIEW_CANCELED", owner)
        return {"status": "CANCELED"}

    @router.post("/confirm")
    @exclusive
    @locked
    def confirm(req: Confirmation, request: Request):
        book, adapter, owner = request.state.live_account
        key = scoped_ticket(request, req.ticket)
        oms = OrderManagementSystem(book.config, book, adapter)
        with book._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM live_confirmations WHERE ticket=? AND owner=?", (key, owner)
            ).fetchone()
            require(
                row and row["state"] == "PREVIEW" and row["expires"] > time.time(),
                "预检已过期或已处理，请核对记录",
            )
            payload = json.loads(row["payload"])
            order = payload["order"]
            require(
                payload.get("version") == 2
                and payload["config"] == source.config.config_hash()
                and payload.get("commit") == os.getenv("DEPLOYMENT_COMMIT", "local"),
                "配置已变化，请重新预检",
            )
            original = Preview(**payload["input"])
            opening = original.action == "OPEN"
            intent = None
            if opening:
                intent = f"live:{order['inst_id']}:{order['signal_date']}:{original.direction.value}:{order['attempt_serial']}:{key[:16]}"
                env, account = oms._account_env_id()
                client = oms.event_ledger.deterministic_cl_ord_id(env, account, intent)
            else:
                client = "QSC" + secrets.token_hex(12)
            order["confirmed_at"] = time.time()
            conn.execute(
                "UPDATE live_confirmations SET state='VERIFYING',payload=?,result=? WHERE ticket=?",
                (json.dumps(payload), client, key),
            )
        state = "BLOCKED"
        permit = None
        result = {}
        try:
            limits = LiveLimits.read(store) if opening else None
            require(not opening or payload["limits"] == limits.public(), "实盘限额已变化，请重新预检")
            check = (
                check_open(source, book, adapter, original, limits, order)
                if opening
                else check_close(book, adapter, original)
            )
            changing = {
                "price",
                "notional",
                "loss",
                "mark",
                "quoted_at",
                "depth",
                "friction",
                "max_contracts",
                "exposure",
                "risk",
                "equity",
                "available",
                "loss_cap",
                "risk_fx_usd",
                "risk_equity",
            }
            require(
                all(order[k] == v for k, v in check.items() if k not in changing),
                "实盘预检内容已变化，请重新确认",
            )
            deadline = (
                min(row["expires"], check["quoted_at"] + QUOTE_MAX_AGE) if opening else row["expires"]
            )

            def check_local():
                if not request.state.still_operator():
                    raise LiveBlocked("操作员登录已失效，请重新登录")
                if (
                    time.time() >= deadline
                    or live_credentials(store) != adapter.creds
                    or not store.load_okx().simulated
                    or source.config.system.environment != "paper"
                    or source.config.config_hash() != payload["config"]
                ):
                    raise LiveBlocked("预检过期或账户已变更，请重新预检")
                if opening:
                    try:
                        verify_open_locks(source, book, Market(original.market))
                        if not any(
                            (s["market"], s["symbol"], s["direction"], s["attempt_id"])
                            == (
                                original.market,
                                original.symbol,
                                original.direction.value,
                                original.attempt_id,
                            )
                            and s["signal_revision"] == order.get("signal_revision")
                            for s in candidates(source)
                        ):
                            raise LiveBlocked("扫描信号已变化，请重新预检")
                        if LiveLimits.read(store).public() != payload["limits"]:
                            raise LiveBlocked("限额发生变化，请重新预检")
                    except (HTTPException, AccountBlocked) as exc:
                        raise LiveBlocked("风险限制已变化，禁止实盘开仓") from exc

            def recheck():
                check_local()
                if not opening and permit is not None:
                    try:
                        final_close = check_close(book, adapter, original)
                        require(
                            all(order[k] == v for k, v in final_close.items() if k not in changing),
                            "平仓请求已失效",
                        )
                        check_local()
                    except Exception as exc:
                        raise LiveBlocked("发送前持仓或权限已变化，未提交平仓") from exc
                if opening and permit is not None and permit.leverage_sent:
                    try:
                        event(book, "LEVERAGE_CONFIRMED", owner, client, mode="isolated", leverage=1)
                        final = check_open(
                            source, book, adapter, original, limits, order, before_dispatch=client
                        )
                        require(
                            all(order[k] == v for k, v in final.items() if k not in changing),
                            "发送前核实的实盘参数已变化",
                        )
                        require(time.time() < final["quoted_at"] + QUOTE_MAX_AGE, "发送前行情过期")
                    except (HTTPException, AccountBlocked) as exc:
                        raise LiveBlocked("发送前账户、行情或风险限制已变化，未发出委托") from exc
                    except Exception as exc:
                        raise LiveBlocked("发送前实盘状态无法核实，未发出委托") from exc
                    # A pause or logout may have arrived while waiting on the final GETs.
                    check_local()

            def mark_sending():
                # Commit the client id and dispatch boundary before the only permitted order POST.
                with book._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if opening:
                        freeze = conn.execute(
                            "SELECT value_json FROM app_kv WHERE key='kill_switch'"
                        ).fetchone()
                        if freeze and json.loads(freeze[0]).get("active"):
                            raise LiveBlocked("实盘风险锁已生效")
                    sent = conn.execute(
                        """UPDATE live_confirmations SET state='SENDING'
                        WHERE ticket=? AND state='VERIFYING' AND result=? AND expires>?""",
                        (key, client, time.time()),
                    )
                    if sent.rowcount != 1 or time.time() >= deadline:
                        raise LiveBlocked("确认已失效，未发送委托")
                    conn.execute(
                        "INSERT INTO live_events(recorded_at,name,actor,client_id,detail) VALUES(?,?,?,?,?)",
                        (time.time(), "DISPATCH", owner, client, "{}"),
                    )

            recheck()
            permit = LivePermit(adapter, order, client, deadline, recheck, mark_sending)
            with confirmed_submission(permit):
                if opening:
                    result = oms.submit_okx_order(
                        market=Market(original.market),
                        symbol=original.symbol,
                        inst_id=order["inst_id"],
                        direction=original.direction,
                        size=order["size"],
                        leverage=1,
                        order_type="fok",
                        ref_price=check["price"],
                        limit_price=order["limit"],
                        stop_loss_price=order["stop"],
                        ct_val=order["ct"],
                        source="MANUAL_OKX",
                        strategy_name=order["strategy"],
                        plan={
                            k: order[k]
                            for k in (
                                "signal_date",
                                "reason",
                                "strategy",
                                "conviction_tier",
                                "conviction_score",
                                "pos_side",
                                "fee_rate",
                            )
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
                        client_id=client,
                    )
            state = result["status"]
            if result.get("order_id"):
                order["exchange_ord_id"] = result["order_id"]
            return {"status": state, "cl_ord_id": client, "protection": result.get("protection_check")}
        except (HTTPException, AccountBlocked):
            raise
        except LiveBlocked as exc:
            raise HTTPException(409, str(exc)) from exc
        except OrderRejected as exc:
            state = "REJECTED"
            raise HTTPException(409, "交易所拒绝了委托，请核对记录再操作") from exc
        except Exception as exc:
            recorded = book.get_oms_order(client) if opening else None
            # A transport timeout is ambiguous. A failed pre-flight with no wire attempt isn't.
            submitted = bool(
                (permit and permit.dispatched)
                or (recorded and recorded["state"] not in {"CREATED", "REJECTED"})
            )
            state = "UNKNOWN" if submitted else "BLOCKED"
            raise HTTPException(
                409,
                "实盘结果待核实，请先核对委托与持仓，切勿重复下单"
                if submitted
                else "实盘复核失败，未提交",
            ) from exc
        finally:
            with book._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if state == "BLOCKED" and opening:
                    conn.execute(
                        """UPDATE oms_orders SET state='REJECTED', error_msg='发送前风控或复核阻断',
                                      updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
                                      WHERE cl_ord_id=? AND state='CREATED' AND simulated=0""",
                        (client,),
                    )
                    conn.execute(
                        """UPDATE strategy_intents SET state='REJECTED', frozen_reason='before_dispatch',
                                      updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
                                      WHERE cl_ord_id=? AND state='SENDING'""",
                        (client,),
                    )
                conn.execute(
                    "UPDATE live_confirmations SET state=?, payload=? WHERE ticket=?",
                    (state, json.dumps(payload, allow_nan=False), key),
                )
                conn.execute(
                    "INSERT INTO live_events(recorded_at,name,actor,client_id,detail) VALUES(?,?,?,?,?)",
                    (time.time(), state, owner, client, json.dumps({"action": order["action"]})),
                )

    return router
