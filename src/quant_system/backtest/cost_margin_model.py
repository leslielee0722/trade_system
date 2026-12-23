"""Explicit Execution Cost Breakdown & Tiered Margin Stress Model (T11).

Separates:
- signal_price, first_executable_quote, simulated_fill_price
- embedded slippage vs explicit fees, stamp duty, funding, borrow cost, and FX conversion
- Per-product tiered maintenance margin rules + 6 stress paths (normal stop, opening gap,
  stop failure, missing quote -> INDETERMINATE, fill delay, multi-position simultaneous stress)
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class CostBreakdown:
    symbol: str
    currency: str
    base_currency: str
    fx_rate: Decimal
    signal_price: Decimal
    first_executable_quote: Decimal
    simulated_fill_price: Decimal
    quantity: Decimal
    contract_multiplier: Decimal
    embedded_slippage_ccy: Decimal
    explicit_commission_ccy: Decimal
    explicit_stamp_duty_ccy: Decimal
    explicit_funding_ccy: Decimal
    explicit_borrow_ccy: Decimal
    total_explicit_costs_ccy: Decimal
    total_all_in_costs_base: Decimal


def compute_cost_breakdown(
    *,
    symbol: str,
    direction: str,
    currency: str,
    base_currency: str,
    fx_rate: Any,
    signal_price: Any,
    first_executable_quote: Any,
    simulated_fill_price: Any,
    quantity: Any,
    contract_multiplier: Any = "1",
    commission_rate: Any = "0.0005",
    stamp_duty_rate: Any = "0",
    funding_cost_ccy: Any = "0",
    borrow_cost_ccy: Any = "0",
) -> CostBreakdown:
    """Separate embedded fill slippage from explicit fees/funding/borrow without double-counting."""
    fx = Decimal(str(fx_rate))
    sig_p = Decimal(str(signal_price))
    exec_q = Decimal(str(first_executable_quote))
    fill_p = Decimal(str(simulated_fill_price))
    qty = Decimal(str(quantity))
    mult = Decimal(str(contract_multiplier))
    notional = fill_p * qty * mult

    # Adverse fill deviation vs first executable quote is already embedded in fill_p
    sign = Decimal("1") if direction.upper() == "LONG" else Decimal("-1")
    embedded_slip = max(Decimal("0"), sign * (fill_p - exec_q) * qty * mult)
    comm = notional * Decimal(str(commission_rate))
    stamp = notional * Decimal(str(stamp_duty_rate))
    fund = Decimal(str(funding_cost_ccy))
    borrow = Decimal(str(borrow_cost_ccy))
    explicit_total = comm + stamp + abs(fund) + abs(borrow)
    all_in_base = (embedded_slip + explicit_total) * fx
    return CostBreakdown(
        symbol=symbol,
        currency=currency,
        base_currency=base_currency,
        fx_rate=fx,
        signal_price=sig_p,
        first_executable_quote=exec_q,
        simulated_fill_price=fill_p,
        quantity=qty,
        contract_multiplier=mult,
        embedded_slippage_ccy=embedded_slip,
        explicit_commission_ccy=comm,
        explicit_stamp_duty_ccy=stamp,
        explicit_funding_ccy=fund,
        explicit_borrow_ccy=borrow,
        total_explicit_costs_ccy=explicit_total,
        total_all_in_costs_base=all_in_base,
    )


@dataclass(frozen=True)
class MarginTier:
    max_notional_usd: float
    mmr: float  # maintenance margin rate (e.g. 0.004 = 0.4%)
    max_leverage: float


@dataclass(frozen=True)
class MarginRuleSnapshot:
    inst_id: str
    effective_date: str
    account_mode: str  # "isolated" | "cross"
    contract_multiplier: float
    taker_fee_rate: float
    tiers: tuple[MarginTier, ...]

    def mmr_for_notional(self, notional_usd: float) -> float:
        for t in self.tiers:
            if notional_usd <= t.max_notional_usd:
                return t.mmr
        return self.tiers[-1].mmr


def evaluate_margin_stress_scenarios(
    *,
    rule: MarginRuleSnapshot,
    positions: list[dict[str, Any]],
    equity_usd: float,
    price_bars: list[dict[str, Any]],
    stop_loss_prices: dict[str, float],
    fill_delay_adverse_pct: float = 0.005,
) -> dict[str, dict[str, Any]]:
    """Evaluate 6 stress scenarios with tiered MMR; missing quotes are marked INDETERMINATE (never safe!)."""
    scenarios = {
        "normal_stop": {"min_buffer_pct": None, "first_breach_time": None, "breach_points": 0, "indeterminate_points": 0},
        "opening_gap": {"min_buffer_pct": None, "first_breach_time": None, "breach_points": 0, "indeterminate_points": 0},
        "stop_failed": {"min_buffer_pct": None, "first_breach_time": None, "breach_points": 0, "indeterminate_points": 0},
        "missing_quote": {"min_buffer_pct": None, "first_breach_time": None, "breach_points": 0, "indeterminate_points": 0},
        "fill_delay": {"min_buffer_pct": None, "first_breach_time": None, "breach_points": 0, "indeterminate_points": 0},
        "multi_position_stress": {"min_buffer_pct": None, "first_breach_time": None, "breach_points": 0, "indeterminate_points": 0},
    }

    def _update(sc: str, ts: str, buf_pct: float | None) -> None:
        s = scenarios[sc]
        if buf_pct is None:
            s["indeterminate_points"] += 1
            return
        if s["min_buffer_pct"] is None or buf_pct < s["min_buffer_pct"]:
            s["min_buffer_pct"] = round(buf_pct, 4)
        if buf_pct < 0:
            s["breach_points"] += 1
            if s["first_breach_time"] is None:
                s["first_breach_time"] = ts

    for bar in price_bars:
        ts = str(bar["time"])
        if bar.get("missing_quote") or bar.get("open") is None or bar.get("low") is None or bar.get("high") is None:
            _update("missing_quote", ts, None)
            continue

        o_px = float(bar["open"])
        h_px = float(bar["high"])
        l_px = float(bar["low"])
        tot_entry_notional = 0.0
        tot_maint = 0.0
        tot_upnl_worst = 0.0

        for pos in positions:
            inst = pos["inst_id"]
            direction = str(pos["direction"]).upper()
            qty = float(pos["quantity"])
            entry = float(pos["entry_price"])
            margin = float(pos.get("margin_usd", equity_usd))
            notional = entry * qty * rule.contract_multiplier
            mmr = rule.mmr_for_notional(notional)
            maint_req = notional * (mmr + rule.taker_fee_rate)
            sl = stop_loss_prices.get(inst)

            def _buf(mark: float) -> float:
                upnl = ((mark - entry) if direction == "LONG" else (entry - mark)) * qty * rule.contract_multiplier
                return ((margin + upnl - maint_req) / max(notional, 1e-9)) * 100.0

            worst = l_px if direction == "LONG" else h_px
            # 1. Opening gap
            _update("opening_gap", ts, _buf(o_px))
            # 2. Normal stop (capped at stop price unless open already gapped past stop)
            if sl is not None:
                eff_sl = min(o_px, sl) if direction == "LONG" else max(o_px, sl)
                stop_path_px = max(worst, eff_sl) if direction == "LONG" else min(worst, eff_sl)
                _update("normal_stop", ts, _buf(stop_path_px))
                # 5. Fill delay past stop
                delayed_px = eff_sl * (1.0 - fill_delay_adverse_pct) if direction == "LONG" else eff_sl * (1.0 + fill_delay_adverse_pct)
                _update("fill_delay", ts, _buf(delayed_px))
            else:
                _update("normal_stop", ts, _buf(worst))
                _update("fill_delay", ts, _buf(worst))
            # 3. Stop failed (full adverse intrabar extreme)
            _update("stop_failed", ts, _buf(worst))

            tot_entry_notional += notional
            tot_maint += maint_req
            tot_upnl_worst += ((worst - entry) if direction == "LONG" else (entry - worst)) * qty * rule.contract_multiplier

        # 6. Multi-position simultaneous cross-account worst-case stress
        if tot_entry_notional > 0:
            multi_buf = ((equity_usd + tot_upnl_worst - tot_maint) / tot_entry_notional) * 100.0
            _update("multi_position_stress", ts, multi_buf)

    return scenarios
