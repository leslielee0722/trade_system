"""FastAPI Router: Morning Action Playbook (`今日待执行动作清单`), One-Click Plan-to-Position, Attribution & Strategy Ledger."""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from quant_system.core.config import AppConfig
from quant_system.core.models import ConvictionTier, Direction, Market
from quant_system.data.pit_a_share import round_cn_order_shares
from quant_system.data.store import DataWarehouse
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.playbook import (
    build_action_playbook,
    build_positions_attribution,
    build_strategy_ledger_overview,
)
from quant_system.risk.pre_trade import PreTradeRiskGate


class PlaybookRecordFillReq(BaseModel):
    market: Market = Market.A_SHARE
    symbol: str
    direction: Direction = Direction.LONG
    actual_fill_price: float = Field(gt=0)
    planned_entry_price: float = Field(gt=0)
    max_chase_open_price: float | None = None
    quantity: float = Field(gt=0)
    stop_price: float = Field(gt=0)
    conviction_tier: ConvictionTier = ConvictionTier.MEDIUM
    conviction_score: float = 65.0
    strategy_name: str = "AS01_v3.2"
    reason: str = ""
    allow_chase_override: bool = False


def build_playbook_and_strategy_router(
    *,
    cfg: AppConfig,
    warehouse: DataWarehouse,
    ledger: PortfolioLedger,
    risk_gate: PreTradeRiskGate,
    get_latest_scan: Callable[[], dict[str, Any] | None],
    execution_lock: Any,
) -> APIRouter:
    router = APIRouter(tags=["playbook-and-strategy"])

    @router.get("/api/playbook/today")
    def get_today_playbook(max_candidates: int = Query(default=10, ge=1, le=30)) -> dict[str, Any]:
        """Strictly read-only Morning Action Playbook (`必卖离场` / `待推+2.5R保本` / `今日新开仓Top N`)."""
        return build_action_playbook(
            cfg,
            warehouse,
            ledger,
            latest_scan=get_latest_scan(),
            max_candidates=max_candidates,
        )

    @router.post("/api/playbook/record-fill")
    def record_playbook_fill(req: PlaybookRecordFillReq) -> dict[str, Any]:
        """One-click convert an approved Morning Playbook signal into a risk-gated local ledger position."""
        with execution_lock:
            if (
                not req.allow_chase_override
                and req.max_chase_open_price is not None
                and req.max_chase_open_price > 0
            ):
                if req.direction == Direction.LONG and req.actual_fill_price > req.max_chase_open_price + 1e-6:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"追高保护拦截：实际成交价 {req.actual_fill_price} 超过最高允许追高价 "
                            f"{req.max_chase_open_price}（昨收+{cfg.framework.max_entry_gap_atr_for(req.market):g}×ATR）"
                        ),
                    )
                if req.direction == Direction.SHORT and req.actual_fill_price < req.max_chase_open_price - 1e-6:
                    raise HTTPException(
                        status_code=400,
                        detail=f"跳空保护拦截：实际做空价 {req.actual_fill_price} 低于允许下限 {req.max_chase_open_price}",
                    )

            eff_qty = float(round_cn_order_shares(req.symbol, req.quantity)) if req.market == Market.A_SHARE else float(req.quantity)
            if eff_qty <= 0:
                raise HTTPException(status_code=400, detail=f"{req.symbol} 数量不足最小整手要求（主板100股/科创板200股）")

            gate = risk_gate.check_order(
                market=req.market,
                inst_id=req.symbol,
                symbol=req.symbol,
                direction=req.direction,
                size=eff_qty,
                leverage=1.0,
                stop_loss_price=req.stop_price,
                ref_price=req.actual_fill_price,
                is_addon=False,
                check_exchange_env=False,
                check_duplicate=False,
            )
            if not gate.passed:
                raise HTTPException(status_code=400, detail=gate.reason)

            plan = {
                "reason": req.reason or f"作战清单按计划建仓 ({req.strategy_name})",
                "theoretical_entry": str(req.planned_entry_price),
                "initial_entry": str(req.actual_fill_price),
                "initial_stop": str(req.stop_price),
                "invalidation": f"跌破保护止损 {req.stop_price} 或收盘跌破 MA{cfg.framework.pullback_ma_period}",
            }
            try:
                return ledger.open_manual_position(
                    plan=plan,
                    market=req.market,
                    symbol=req.symbol.strip().upper(),
                    direction=req.direction,
                    entry_price=req.actual_fill_price,
                    quantity=eff_qty,
                    stop_price=req.stop_price,
                    leverage=1.0,
                    conviction_tier=req.conviction_tier,
                    conviction_score=req.conviction_score,
                    strategy_name=req.strategy_name,
                    timeframe="1D",
                    notes=f"Playbook一键转持仓 (理论参考价 {req.planned_entry_price})",
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/positions/attribution")
    def get_positions_attribution(include_closed: bool = Query(default=True)) -> dict[str, Any]:
        """Read-only 3-part PnL attribution (Price vs Fees/Tax vs Accrued Funding + Slippage + MA cushion)."""
        return build_positions_attribution(cfg, warehouse, ledger, include_closed=include_closed)

    @router.get("/api/strategy-ledger")
    def get_strategy_ledger() -> dict[str, Any]:
        """Read-only structured Strategy Ledger (`AS01 / US01 / BTC01 / CM01`) & cross-market correlation matrix."""
        return build_strategy_ledger_overview(cfg)

    return router
