"""Strict, side-effect free checks for live OKX evidence."""

from __future__ import annotations

import json
import math
from decimal import Decimal

from quant_system.execution.live_authority import attached_stop_id


def check_receipt(order: dict, detail: dict, *, closing=False) -> str:
    client = order["cl_ord_id"]
    exchange = detail.get("ord_id") or detail.get("order_id")
    if not exchange or not client or detail.get("cl_ord_id") != client:
        raise ValueError("实盘回报缺少匹配的客户单号或交易所单号")
    if order.get("exchange_ord_id") and order["exchange_ord_id"] != exchange:
        raise ValueError("实盘委托编号不一致")
    raw = detail.get("raw")
    long = order["direction"] == "LONG"
    if not isinstance(raw, dict):
        raise ValueError("缺少交易所原始回报")
    if closing and exchange == order.get("entry_exchange_ord_id"):
        raise ValueError("平仓回报不能复用开仓委托编号")
    expected = {
        "instId": order["inst_id"],
        "clOrdId": client,
        "ordId": exchange,
        "tdMode": "isolated",
        "side": "buy" if long != closing else "sell",
        "ordType": order["order_type"],
    }
    if any(raw.get(k) != v for k, v in expected.items()):
        raise ValueError("实盘回报与合约、方向、模式或委托类型不符")
    if Decimal(str(raw.get("sz") or 0)) != Decimal(str(order["requested_sz"])):
        raise ValueError("实盘回报与原始张数不符")
    pos_side = raw.get("posSide")
    expected_side = order.get("pos_side") or json.loads(order.get("plan_json") or "{}").get("pos_side")
    if pos_side not in {"net", order["direction"].lower()} or (
        expected_side and pos_side != expected_side
    ):
        raise ValueError("实盘回报持仓方向不符")
    if closing and pos_side == "net" and str(raw.get("reduceOnly")).lower() != "true":
        raise ValueError("净持仓平仓回报缺少只减仓证明")
    if not closing and str(raw.get("reduceOnly")).lower() == "true":
        raise ValueError("开仓回报被标记为只减仓")
    if raw.get("accFillSz") in ("", None):
        raise ValueError("缺少累计成交量")
    if not closing and Decimal(str(raw.get("px") or 0)) != Decimal(str(order["ref_price"])):
        raise ValueError("交易所限价与确认限价不符")
    size = float(detail["acc_fill_sz"])
    avg = float(detail["avg_px"])
    fee = float(detail["fee"])
    if not all(math.isfinite(v) for v in (size, avg, fee)) or not 0 <= size <= order["requested_sz"]:
        raise ValueError("实盘成交数量、费用或均价异常")
    if (
        raw.get("state") != detail["state"]
        or float(raw["accFillSz"]) != size
        or float(raw.get("avgPx") or 0) != avg
        or -float(raw.get("fee") or 0) != fee
    ):
        raise ValueError("原始回报与解析的状态、数量、均价或费用不一致")
    if size > 0:
        if avg <= 0 or raw.get("fee") in ("", None) or raw.get("feeCcy") != "USDT":
            raise ValueError("实盘成交缺少均价或 USDT 费用")
        if not closing and (
            (long and avg > order["ref_price"]) or (not long and avg < order["ref_price"])
        ):
            raise ValueError("实盘成交价突破限价")
    state = detail["state"]
    if order["order_type"] == "fok" and (
        state == "partially_filled" or (state in {"canceled", "mmp_canceled"} and size)
    ):
        raise ValueError("全部成交或取消委托出现矛盾回报，必须核对交易所记录")
    if state == "filled" and size != order["requested_sz"]:
        raise ValueError("成交终态数量不符")
    if (state == "partially_filled" and not 0 < size < order["requested_sz"]) or (
        state == "live" and size
    ):
        raise ValueError("回报状态与累计成交量矛盾")
    if state not in {"filled", "partially_filled", "live", "canceled", "mmp_canceled"}:
        raise ValueError("未知委托状态")
    return exchange


def unsafe_position(pos: dict, stop: float) -> str:
    if float(pos.get("liquidation_penalty") or 0) != 0:
        return "实盘仓位有强平罚金或罚金数据异常，请核实原始持仓"
    if (
        pos.get("inst_type", "SWAP") != "SWAP"
        or pos.get("direction") not in {"LONG", "SHORT"}
        or pos.get("mgn_mode") != "isolated"
        or float(pos.get("leverage") or 0) != 1
        or pos.get("pos_side") not in {"net", str(pos.get("direction")).lower()}
    ):
        return "持仓模式或杠杆与逐仓 1 倍不符"
    mark = float(pos.get("mark_price") or 0)
    if not math.isfinite(mark) or mark <= 0 or not math.isfinite(stop) or stop <= 0:
        return "标记价格或止损价格无效"
    long = pos["direction"] == "LONG"
    if (long and mark <= stop) or (not long and mark >= stop):
        return "标记价已触及或越过计划止损"
    # At 1x the venue may legitimately omit a liquidation estimate. Never invent one.
    if pos.get("liquidation_price") not in ("", None):
        liq = float(pos["liquidation_price"])
        if not math.isfinite(liq) or liq < 0:
            return "预估强平价无效"
        if liq and ((stop - liq if long else liq - stop) <= 0.01 * mark):
            return "止损与预估强平价之间缺少 1% 标记价缓冲"
    return ""


def is_market_stop(algo: dict) -> bool:
    return (
        algo.get("slTriggerPxType") == "mark"
        and str(algo.get("slOrdPx")) == "-1"
        and str(algo.get("failCode") or "0") == "0"
        and algo.get("actualSz") in ("", None, "0", 0)
    )


def is_linked_stop(algo: dict, client: str | None, planned_stop: float) -> bool:
    """Only the unique stop approved with this entry may account for coverage."""
    try:
        return bool(
            client
            and is_market_stop(algo)
            and algo.get("algoId")
            and algo.get("ordType") == "conditional"
            and algo.get("algoClOrdId") == attached_stop_id(client)
            and Decimal(str(algo["slTriggerPx"])) == Decimal(str(planned_stop))
            and not any(
                algo.get(k) not in (None, "", 0, "0")
                for k in ("tpTriggerPx", "tpTriggerRatio", "slTriggerRatio", "tpOrdPx")
            )
        )
    except (KeyError, ValueError, ArithmeticError, TypeError):
        return False
