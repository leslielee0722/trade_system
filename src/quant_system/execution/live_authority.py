"""One synchronous, bounded OKX write scope created only after manual confirmation."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


class OrderRejected(RuntimeError):
    """No order was sent, or the exchange explicitly rejected it."""


class LiveBlocked(OrderRejected):
    """Submission stopped before the exchange order request."""


def _exact(actual, expected) -> bool:
    try:
        value = Decimal(str(actual))
        return value.is_finite() and value == Decimal(str(expected)) and value > 0
    except InvalidOperation:
        return False


def attached_stop_id(client_id: str) -> str:
    """The attached order is reported under this identifier after the parent fills."""
    if not client_id:
        raise LiveBlocked("实盘开仓必须有客户单号")
    return "SL" + client_id[:30]


@dataclass
class LivePermit:
    adapter: object
    order: dict
    client_id: str
    expires: float
    recheck: Callable[[], None]
    mark_sending: Callable[[], None]
    leverage_sent: bool = False
    dispatched: bool = False

    def authorize(self, path: str, body: dict) -> dict[str, str]:
        order = self.order
        opening = order["action"] == "OPEN"
        long = order["direction"] == "LONG"
        pos_side = order["pos_side"]
        side = "buy" if long == opening else "sell"
        common = {"instId": order["inst_id"]}
        if pos_side != "net":
            common["posSide"] = pos_side
        if self.dispatched or not isinstance(body, dict):
            raise LiveBlocked("本笔确认已使用或请求格式错误")
        if path == "/api/v5/account/set-leverage":
            if (
                not opening
                or self.leverage_sent
                or body != {**common, "lever": "1", "mgnMode": "isolated"}
            ):
                raise LiveBlocked("只允许为当前开仓设置一次逐仓 1 倍")
            self.recheck()
            if not time.time() < self.expires:
                raise LiveBlocked("实盘预检已过期")
            self.leverage_sent = True
            return {}
        if path != "/api/v5/trade/order" or opening != self.leverage_sent:
            raise LiveBlocked("实盘只允许本次逐笔确认的操作")
        expected = {
            **common,
            "tdMode": "isolated",
            "side": side,
            "clOrdId": self.client_id,
            "sz": body.get("sz"),
            "ordType": "fok" if opening else "market",
        }
        if not _exact(body.get("sz"), order["size"]):
            raise LiveBlocked("实盘数量与确认值不符")
        if opening:
            algos = body.get("attachAlgoOrds")
            if not isinstance(algos, list) or len(algos) != 1 or not isinstance(algos[0], dict):
                raise LiveBlocked("实盘开仓必须有唯一的随单止损")
            algo = algos[0]
            if not _exact(body.get("px"), order["limit"]) or not _exact(
                algo.get("slTriggerPx"), order["stop"]
            ):
                raise LiveBlocked("实盘限价或止损发生变化")
            expected.update(
                px=body["px"],
                attachAlgoOrds=[
                    {
                        "slTriggerPx": algo["slTriggerPx"],
                        "slOrdPx": "-1",
                        "slTriggerPxType": "mark",
                        "attachAlgoClOrdId": attached_stop_id(self.client_id),
                    }
                ],
            )
        elif pos_side == "net":
            expected["reduceOnly"] = True
        if body != expected:
            raise LiveBlocked("实盘委托与确认内容不一致")
        self.recheck()
        deadline = min(self.expires, time.time() + 5)
        if not time.time() < deadline:
            raise LiveBlocked("实盘预检或行情已过期")
        self.mark_sending()
        self.dispatched = True
        return {"expTime": str(int(deadline * 1000))}


_active: ContextVar[LivePermit | None] = ContextVar("manual_live_permit", default=None)


@contextmanager
def confirmed_submission(permit: LivePermit) -> Iterator[None]:
    if _active.get() is not None:
        raise LiveBlocked("已有实盘请求正在处理")
    token = _active.set(permit)
    try:
        yield
    finally:
        _active.reset(token)


def live_headers(adapter: object, method: str, path: str, body: dict, auth: bool) -> dict[str, str]:
    permit = _active.get()
    if not auth or method != "POST" or not permit or permit.adapter is not adapter:
        raise LiveBlocked("实盘写入必须通过独立确认页逐笔授权")
    return permit.authorize(path, body)
