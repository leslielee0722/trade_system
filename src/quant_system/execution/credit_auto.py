"""Execute AS01 in ptrade only. SQLite positions mirror fills for scanner exits and sizing."""

from __future__ import annotations

import math
import re
from dataclasses import asdict
from pathlib import Path

import pandas as pd

from quant_system._vendor.ptrade import service, store
from quant_system._vendor.ptrade.config import load_config
from quant_system._vendor.ptrade.datasource import DataUnavailable
from quant_system._vendor.ptrade.engine import Engine, OrderRequest
from quant_system.core.models import ConvictionTier, Direction, Market, Timeframe
from quant_system.data.pit_a_share import round_cn_order_shares
from quant_system.execution.credit_quotes import SessionQuotes
from quant_system.live.market_clock import latest_bar, session_close_utc
from quant_system.risk.pre_trade import PreTradeRiskGate

MARKET = Market.A_SHARE


def trading_window(now):
    """Opening attempts only on the following session. Monitor exits outside that window too."""
    local = now.tz_convert("Asia/Shanghai")
    hm = local.strftime("%H:%M")
    if not ("09:31" <= hm < "11:30" or "13:01" <= hm < "14:57"):
        return None
    day = str(local.date())
    try:
        session_close_utc(MARKET, day)
    except ValueError:
        return None
    return day, hm < "09:46"


def candidates(ledger, target):
    jobs = ledger.list_scan_jobs(market=MARKET.value, limit=1)
    if not jobs:
        return []
    job = jobs[0]
    if (
        job["target_close_date"] != target
        or job["status"] != "COMPLETED"
        or not job["is_complete_coverage"]
        or job["recovery_only"]
        or job["trigger_type"] not in ("SCHEDULED", "POST_CLOSE")
        or job["config_hash"] != ledger.config.config_hash()
        or job["rule_version"] != ledger.config.framework.rule_version
    ):
        return []
    result = []
    for row in ledger.list_scan_symbol_results(job["latest_attempt_id"]):
        s = row.get("signal") or {}
        if (
            row["status"] == "SIGNAL_APPROVED"
            and s.get("approved") is True
            and not s.get("expired")
            and not s.get("block_reason")
            and s.get("market") == MARKET.value
            and s.get("symbol") == row["symbol"]
            and s.get("direction") == "LONG"
            and s.get("signal_date") == target
            and s.get("timeframe") == "1D"
            and re.fullmatch(r"[01356]\d{5}\.(SH|SZ)", row["symbol"])
        ):
            result.append({**s, "attempt_id": job["latest_attempt_id"]})
    return result


class CreditAuto:
    def __init__(self, ledger, clock=None):
        self.ledger = ledger
        self.cfg = ledger.config
        self.clock = clock or (lambda: pd.Timestamp.now(tz="UTC"))
        self.paper = load_config(str(Path(self.cfg.system.data_dir) / "credit_paper"))
        self.ds = SessionQuotes(self.paper, self.clock)

    def armed(self):
        return (
            self.cfg.system.environment == "paper"
            and self.cfg.markets[MARKET].enabled
            and self.ledger.credit_enabled()
            and not self.ledger.get_scan_drain()["active"]
        )

    def protect(self, scan):
        """Act only on the scanner's confirmed breakeven instruction, never on a recovery scan."""
        job = scan.get("persisted_jobs", {}).get(MARKET.value, {})
        if (
            scan.get("recovery_only")
            or not job.get("is_complete_coverage")
            or job.get("status") != "COMPLETED"
            or not self.armed()
        ):
            return
        for row in scan.get("position_monitors", []):
            if row.get("market") != MARKET.value or "BREAKEVEN_READY" not in row.get(
                "status_flags", []
            ):
                continue
            p = self.ledger.get_position(row["position_id"])
            stop = float(row["suggested_breakeven_stop"])
            if (
                p
                and p["status"] == "OPEN"
                and p["plan"].get("credit_order_id")
                and not p["pending_exit"]
                and p["current_stop_price"] < stop < row["mark_price"]
            ):
                self.ledger.update_position_stop(
                    p["position_id"], stop, mark_breakeven=True
                )
                self.ledger.paper_record(
                    "AS01:BE:" + p["position_id"],
                    "AS01",
                    p["symbol"],
                    "MOVE_STOP",
                    "updated",
                    f"保本止损上调至 {stop}",
                    {"position_id": p["position_id"]},
                )

    def run(self):
        if not self.armed():
            return "DISABLED"
        now = self.clock()
        window = trading_window(now)
        if not window:
            return "CLOSED"
        day, opening = window
        target = str(latest_bar(MARKET, Timeframe.D1, now).date())
        planned = candidates(self.ledger, target) if opening else []
        owned = [
            p
            for p in self.ledger.list_positions(status="OPEN", market=MARKET)
            if p["plan"].get("credit_order_id")
        ]
        if not owned and not planned:
            return "NO_ACTION"
        if not self.ds.is_trade_date(day):
            raise ValueError("交易日历不一致")
        symbols = {item["symbol"] for item in owned + planned}
        state = store.read_state(self.paper)
        if state:
            for code, position in state.positions.items():
                if position.is_active:
                    symbols.add(code)
        self.ds.prepare(symbols)
        missing = []
        for items, selling in ((owned, True), (planned, False)):
            for item in items:
                if missing and not selling:
                    break
                try:
                    self.execute(day, item, selling=selling)
                except DataUnavailable:
                    if self.ledger.credit_in_doubt():
                        raise
                    sym = item["symbol"]
                    missing.append(sym)
                    self.ledger.paper_record(
                        f"AS01:DATA:{sym}:{now.floor('5min')}",
                        "AS01",
                        sym,
                        "sell" if selling else "buy",
                        "skipped",
                        "行情缺失，未执行",
                        {} if selling else {"signal_date": item.get("signal_date")},
                    )
        if missing:
            raise RuntimeError("无法核验模拟行情 " + ", ".join(missing))
        return "CHECKED"

    def execute(self, day, item, *, selling):
        sym = item["symbol"]
        code = sym.split(".")[0]
        side = "sell" if selling else "buy"
        key = (
            f"AS01:EXIT:{item['position_id']}:{self.clock().floor('5min')}"
            if selling
            else f"AS01:ENTRY:{sym}:{item['signal_date']}"
        )
        detail = {"position_id": item["position_id"]} if selling else {"signal": item}

        def skip(reason):
            self.ledger.paper_record(key, "AS01", sym, side, "skipped", reason, detail)

        with store.state_lock(self.paper):
            window = trading_window(self.clock())
            if (
                not self.armed()
                or not window
                or window[0] != day
                or (not selling and not window[1])
            ):
                return
            if (
                self.ledger.credit_in_doubt()
                or not service.consistency(self.paper)["consistent"]
            ):
                raise RuntimeError("模拟流水待核对，禁止重发")
            state = store.read_state(self.paper)
            if state is None or state.trade_date > day:
                raise ValueError("模拟账户缺失或日期异常")
            live = self.ds.live_quote(code, require_today=True)
            px = float(live["quote"]["last"])
            if live["stale"] or live["asof"] != day or not math.isfinite(px) or px <= 0:
                raise DataUnavailable("当日行情无效")
            detail["quote"] = px
            engine = Engine(self.paper, self.ds, state)
            state = engine.roll_to(day)
            held = state.positions.get(code)
            position_id = None
            if selling:
                position_id = item["position_id"]
                p = self.ledger.get_position(position_id)
                if not p or p["status"] != "OPEN":
                    return
                qty = int(p["quantity"])
                if not held or held.long_qty != qty:
                    raise RuntimeError("托管持仓与模拟账本不符")
                reason = p.get("pending_exit")
                if px <= p["current_stop_price"]:
                    reason = reason or "触及保护止损"
                if (
                    self.ledger.get_market_halt(MARKET)["mode"]
                    == "EMERGENCY_FLATTEN_MARKET"
                    or self.ledger.get_kill_switch()["mode"] == "EMERGENCY_FLATTEN"
                ):
                    reason = "风控退出"
                if not reason:
                    store.save_state(self.paper, state, source="AS01")
                    return
                self.ledger.flag_exit(position_id, reason)
                detail["exit_reason"] = reason
                if held.long_available < qty:
                    return skip("T+1 尚未解冻，保留退出指令")
            else:
                if (
                    held
                    and held.is_active
                    or any(
                        p["symbol"] == sym
                        for p in self.ledger.list_positions("OPEN", MARKET)
                    )
                ):
                    return skip("已有仓位，不重复建仓")
                if any(
                    p["market"] == MARKET.value for p in self.ledger.pending_exits()
                ):
                    return skip("有未完成的退出")
                stop, ref, atr = (
                    float(item[k]) for k in ("stop_price", "entry_price", "signal_atr")
                )
                if not all(
                    math.isfinite(v) and v > 0 for v in (stop, ref, atr)
                ) or not stop < min(px, ref):
                    return skip("价格或止损无效")
                if px > ref + self.cfg.framework.max_entry_gap_atr_for(MARKET) * atr:
                    return skip("超过策略追价上限")
                suggested = float(item["suggested_qty"])
                budget = min(
                    suggested * (ref - stop),
                    state.net_assets * self.cfg.framework.initial_risk_pct_for(MARKET),
                )
                cash = next(
                    a["active_cash"]
                    for a in self.ledger.get_market_accounts()
                    if a["market"] == MARKET.value
                )
                cap = min(
                    cash,
                    state.available_cash,
                    state.net_assets * self.paper.risk.max_position_pct,
                )
                qty = round_cn_order_shares(
                    sym, min(suggested, budget / (px - stop), cap / px)
                )
                if not qty:
                    return skip("风险预算不足一手")
                gate = PreTradeRiskGate(self.cfg, self.ledger).check_order(
                    market=MARKET,
                    symbol=sym,
                    inst_id=sym,
                    direction=Direction.LONG,
                    size=qty,
                    leverage=1,
                    stop_loss_price=stop,
                    ref_price=px,
                )
                if not gate.passed:
                    return skip(gate.reason)
                tier = ConvictionTier(item["conviction_tier"])
            # Commit the intent before either of the two independent stores. An interrupted
            # write is intentionally left SUBMITTING: reconcile before ever trying again.
            if not self.ledger.paper_record(
                key, "AS01", sym, side, "SUBMITTING", "待核对", detail
            ):
                return
            order = engine.submit(OrderRequest(code, side, qty, "live", day))
            store.save_state(self.paper, engine.state, source="AS01")
            if order.status == "filled":
                if order.qty != qty or order.price != px:
                    raise RuntimeError("模拟回报与风控快照不一致")
                if selling:
                    self.ledger.close_manual_position(position_id, px, reason)
                else:
                    pos = self.ledger.open_manual_position(
                        MARKET,
                        sym,
                        Direction.LONG,
                        px,
                        qty,
                        stop,
                        conviction_tier=tier,
                        conviction_score=item["conviction_score"],
                        strategy_name=item["strategy"],
                        entry_atr=atr,
                        notes="AS01 自动模拟",
                        plan={
                            "credit_order_id": order.order_id,
                            "signal_date": item["signal_date"],
                            "reason": item["reason"],
                            "attempt_id": item["attempt_id"],
                        },
                    )
                    position_id = pos["position_id"]
            self.ledger.finish_credit_order(key, asdict(order), position_id)
