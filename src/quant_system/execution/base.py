"""Pluggable execution & notification adapter interfaces (reserved for Phase 2 live / semi-auto)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

from quant_system.core.models import Direction, Market


@dataclass
class OrderIntent:
    timestamp: datetime
    market: Market
    symbol: str
    direction: Direction
    quantity: float
    order_type: str  # "MARKET" / "LIMIT"
    limit_price: float | None = None
    stop_price: float | None = None
    leverage: float = 1.0
    reason: str = ""


@dataclass
class OrderAck:
    order_id: str
    status: str  # "DRAFT_MANUAL" / "SUBMITTED" / "FILLED" / "REJECTED"
    filled_price: float | None = None
    filled_qty: float = 0.0
    message: str = ""


class ExecutionAdapter(ABC):
    """Future hook for broker/exchange APIs (IBKR, Futu, QMT, Binance, OKX)."""

    @abstractmethod
    def submit_order(self, intent: OrderIntent) -> OrderAck:
        raise NotImplementedError


class ManualSignalAdapter(ExecutionAdapter):
    """Phase 1 default: converts automated intents into human-confirmed order drafts."""

    def submit_order(self, intent: OrderIntent) -> OrderAck:
        return OrderAck(
            order_id=f"DRAFT-{intent.symbol}-{int(intent.timestamp.timestamp())}",
            status="DRAFT_MANUAL",
            message=f"Manual confirmation required: {intent.direction.value} {intent.symbol} qty={intent.quantity:.4f}",
        )


class Notifier(ABC):
    """Phase 2 hook for Feishu / DingTalk / WeCom Webhook alerts."""

    @abstractmethod
    def send_card(self, title: str, markdown_body: str, level: str = "INFO") -> bool:
        raise NotImplementedError
