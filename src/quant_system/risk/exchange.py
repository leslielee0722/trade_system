"""Risk limits for a single OKX account. Do not use virtual equity from other markets."""

import hashlib
import json
import math
from datetime import datetime, timezone

from quant_system.core.models import Market


def account_drawdown(ledger, creds, equity):
    if not math.isfinite(equity) or equity <= 0:
        raise ValueError("OKX 权益不可用，禁止增加风险")
    key = (
        "okx_peak:"
        + hashlib.sha256(f"{creds.simulated}/{creds.api_key}".encode()).hexdigest()
    )
    now = datetime.now(timezone.utc).isoformat()
    with ledger._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute(
            "SELECT value_json FROM app_kv WHERE key=?", (key,)
        ).fetchone()
        peak = max(float(json.loads(previous[0])) if previous else 0, equity)
        if not previous or peak > float(json.loads(previous[0])):
            db.execute(
                "INSERT OR REPLACE INTO app_kv VALUES (?,?,?)",
                (key, json.dumps(peak), now),
            )
    return 1 - equity / peak


def check_account(config, ledger, creds, equity, market, symbol, direction, added_loss):
    """Amounts in USD, after a successful position and protective-order reconciliation."""
    fw = config.framework
    dd = account_drawdown(ledger, creds, equity)
    halt = (
        fw.tony_account_halt_drawdown_pct
        if fw.tony_canonical_mode
        else fw.drawdown_halt_pct
    )
    if dd >= halt:
        raise ValueError("OKX 账户独立回撤达到暂停线，禁止新增风险")
    if not math.isfinite(added_loss) or added_loss <= 0:
        raise ValueError("止损损失估算无效")
    if ledger.list_pending_oms_orders():
        raise ValueError("存在未确认的交易所委托")
    total = idea = same_side = added_loss
    for pos in ledger.list_positions(status="OPEN"):
        m = Market(pos["market"])
        if m == Market.A_SHARE:
            continue
        mark = pos["avg_entry_price"]
        sign = 1 if pos["direction"] == "LONG" else -1
        mc = config.markets[m]
        loss = pos["quantity"] * (
            max(0, sign * (mark - pos["current_stop_price"]))
            + 2 * mark * (mc.commission_rate + mc.slippage_bps / 10000)
        )
        total += loss
        if m == market and pos["symbol"] == symbol:
            idea += loss
        if m == market and pos["direction"] == direction.value:
            same_side += loss
    if (
        added_loss > equity * fw.max_sub_account_trade_risk_pct
        or idea > equity * fw.idea_max_risk_pct
    ):
        raise ValueError("本单超过 OKX 账户单笔或单标的风险限额")
    if total > equity * fw.max_portfolio_risk_pct:
        raise ValueError("超过 OKX 账户累计风险上限")
    if (
        market == Market.US_STOCK
        and fw.enable_correlated_us_cap
        and same_side > equity * fw.max_correlated_us_risk_pct
    ):
        raise ValueError("超过 OKX 美股同向风险上限")
