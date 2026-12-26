"""Manual A-share paper trades only. No broker credentials or live execution adapters."""

from __future__ import annotations

import logging
import math
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from quant_system._vendor.ptrade import core, service, store
from quant_system._vendor.ptrade.config import AccountConfig, load_config
from quant_system._vendor.ptrade.datasource import DataUnavailable
from quant_system._vendor.ptrade.engine import Engine, OrderRequest
from quant_system.core.models import Market
from quant_system.execution.credit_quotes import CreditQuotes
from quant_system.execution.okx_adapter import resolve_okx_inst_id

log = logging.getLogger(__name__)


class Automation(BaseModel):
    enabled: bool


class Revision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str = Field(max_length=64)


class PaperOrder(Revision):
    code: str = Field(pattern=r"^[01356][0-9]{5}$")
    side: core.Side
    qty: int = Field(strict=True, gt=0, le=10_000_000)


def build_credit_router(data_dir: Path, cash: float, kill_switch, ledger=None):
    router = APIRouter(prefix="/api/credit-paper")
    cfg = replace(
        load_config(str(data_dir / "credit_paper")),
        account=AccountConfig(initial_cash=cash),
    )

    @router.get("/automation")
    def automation(
        venue: Literal["AS01", "OKX"] | None = None,
        q: Annotated[str, Query(max_length=64)] = "",
        market: Market | None = None,
    ):
        query = q.strip().upper()
        symbols = ()
        if market:
            expected = "AS01" if market == Market.A_SHARE else "OKX"
            if not query or (venue and venue != expected):
                raise HTTPException(422, "信号标的或模拟账户不匹配")
            venue = expected
            aliases = {query}
            if market != Market.A_SHARE:
                contract = resolve_okx_inst_id(market, query)
                aliases.add(contract)
                if market == Market.US_STOCK and not query.endswith("-SWAP"):
                    aliases.add("X" + contract)
            symbols = tuple(sorted(aliases))
        limit = 60
        records = ledger.paper_records(
            limit + 1, venue=venue, query=query, symbols=symbols, market=market,
        )
        return {"enabled": ledger.credit_enabled(), "records": records[:limit], "has_more": len(records) > limit}

    @router.put("/automation")
    def configure(req: Automation):
        with store.state_lock(cfg):
            if req.enabled:
                if (
                    ledger.config.system.environment != "paper"
                    or kill_switch().get("active")
                    or ledger.get_safe_mode().get("safe_mode")
                    or ledger.get_scan_drain().get("active")
                    or not ledger.config.markets[Market.A_SHARE].enabled
                ):
                    raise HTTPException(409, "当前环境或风险锁不允许开启 A 股自动模拟")
                state = store.read_state(cfg)
                if state is None:
                    raise HTTPException(409, "请先创建模拟账户")
                check(state)
                if ledger.credit_in_doubt():
                    raise HTTPException(409, "存在待核对的模拟委托")
            ledger.set_credit_enabled(req.enabled)
            return automation(venue="AS01")

    def check(state, expected=None):
        audit = service.consistency(cfg)
        if not audit["consistent"]:
            raise HTTPException(409, "模拟账户与流水不一致，已暂停操作，请核对账本")
        revision = f"{state.trade_date}:{audit['ledger_lines']}"
        if expected is not None and expected != revision:
            raise HTTPException(409, "账户已更新，请刷新后核对，勿重复提交")
        return revision

    def snapshot(state):
        return {
            **service.state_summary(state),
            "initialized": True,
            "revision": check(state),
            "orders": service.read_ledger_rows(cfg)[-15:][::-1],
            "blocked": bool(kill_switch().get("active")),
        }

    @router.get("")
    def status():
        with store.state_lock(cfg):
            state = store.read_state(cfg)
            if state is None:
                if Path(store.ledger_path(cfg)).exists():
                    raise HTTPException(409, "模拟账户文件缺失，已保留原流水")
                return {"initialized": False, "cash": cfg.account.initial_cash}
            return snapshot(state)

    @router.post("/init")
    def initialize():
        with store.state_lock(cfg):
            if (
                store.read_state(cfg) is not None
                or Path(store.ledger_path(cfg)).exists()
            ):
                raise HTTPException(409, "已有模拟账户或流水，禁止覆盖")
            state = core.new_state(cfg)
            store.save_state(cfg, state, source="quant-paper")
            return snapshot(state)

    def guard(state, req):
        if state is None:
            raise HTTPException(409, "请先创建模拟账户")
        check(state, req.revision)
        if (
            ledger
            and isinstance(req, PaperOrder)
            and (
                ledger.credit_in_doubt()
                or any(
                    p["symbol"].split(".")[0] == req.code
                    and p["plan"].get("credit_order_id")
                    for p in ledger.list_positions(status="OPEN", market=Market.A_SHARE)
                )
            )
        ):
            raise HTTPException(409, "该仓位由策略管理或正在对账，禁止混入手工委托")
        if (
            isinstance(req, PaperOrder)
            and req.side in (core.Side.BUY, core.Side.MARGIN_BUY, core.Side.SHORT_SELL)
            and kill_switch().get("active")
        ):
            raise HTTPException(409, "系统已熔断，仅允许减仓或偿还")

    def execute(req):
        with store.state_lock(cfg):
            guard(store.read_state(cfg), req)
        order = req if isinstance(req, PaperOrder) else None
        ds = CreditQuotes(cfg, offline=False)
        try:
            today = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
            day = today if order else ds.latest_trade_date()
            if not day or day > today or not ds.is_trade_date(day):
                raise HTTPException(409, "当前没有可用的交易日")
            service.prewarm_before_write(
                cfg,
                ds,
                day,
                (order.code,) if order else (),
                side=order.side.value if order else None,
            )

            if order:
                quote = ds.live_quote(order.code, require_today=True)
                if quote["asof"] != today or quote["stale"]:
                    raise HTTPException(409, "行情已过期，无法模拟成交")

                if order.side == core.Side.SHORT_SELL:
                    rows = ds.spot([order.code])
                    mv = rows.iloc[0].get("float_mv") if len(rows) == 1 else None
                    if mv is None or not math.isfinite(float(mv)) or float(mv) <= 0:
                        raise HTTPException(409, "缺少流通市值，无法核验模拟券源上限")

            def update(state):
                guard(state, req)
                if day < state.trade_date:
                    raise HTTPException(409, "账户日期已超过最近收盘日，请在收盘后结算")
                engine = Engine(cfg, ds, state)
                engine.roll_to(day)
                if order:
                    engine.submit(
                        OrderRequest(
                            order.code, order.side.value, order.qty, "live", day
                        )
                    )
                return engine.state

            with store.state_lock(cfg):
                state = store.locked_update(cfg, update, source="quant-paper")
                return snapshot(state)
        except HTTPException:
            raise
        except (DataUnavailable, ValueError, OSError, RuntimeError) as exc:
            log.warning("Credit paper operation failed: %s", type(exc).__name__)
            raise HTTPException(
                503, "模拟处理未完成，请刷新核对流水和行情后再操作"
            ) from exc

    @router.post("/order")
    def submit(req: PaperOrder):
        return execute(req)

    @router.post("/settle")
    def settle(req: Revision):
        return execute(req)

    return router
