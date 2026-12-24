"""Read-only recording of the engine's leg objects, with flat-to-flat attribution."""

from dataclasses import asdict
from pathlib import Path
from sys import _getframe
from unittest.mock import patch

import pandas as pd

from quant_system.backtest import framework_engine


def leg_key(leg):
    return (
        leg.market.value,
        leg.symbol,
        leg.direction.value,
        pd.Timestamp(leg.entry_time),
        leg.is_addon,
    )


def trade_key(trade):
    return (
        trade.asset_class,
        trade.symbol,
        trade.direction,
        pd.Timestamp(trade.entry_time),
        trade.add_on_flag,
    )


def record_run(engine, *, capture_funding=False, **kwargs):
    opened = []
    leg_class = framework_engine._OpenLeg

    class FundingObservedLeg(leg_class):
        def __setattr__(self, name, value):
            if name == "funding_or_borrow_cost" and "funding_events" in vars(self):
                caller = _getframe(1)
                if (
                    caller.f_code
                    is not framework_engine.FrameworkPortfolioBacktester.run.__code__
                ):
                    raise RuntimeError("Unexpected funding update outside engine")
                context = caller.f_locals
                if context.get("lg") is not self:
                    raise RuntimeError("Unexpected funding update context")
                self.funding_events.append(
                    (
                        context["ts"],
                        context["signed_rate"] is not None,
                        value - self.funding_or_borrow_cost,
                    )
                )
            super().__setattr__(name, value)

    def observe(**fields):
        leg = FundingObservedLeg(**fields) if capture_funding else leg_class(**fields)
        if capture_funding:
            leg.funding_events = []
        opened.append(leg)
        return leg

    with patch.object(framework_engine, "_OpenLeg", new=observe):
        result = engine.run(**kwargs)
    trades = {trade_key(trade): trade for trade in result.trades}
    if len(trades) != len(result.trades) or len(
        {leg_key(leg) for leg in opened}
    ) != len(opened):
        raise RuntimeError("Ambiguous leg identifier")
    if set(trades) - {leg_key(leg) for leg in opened}:
        raise RuntimeError("Close without observed opening")
    return result, opened, trades


def funding_coverage(directory, run_name, opened, trades):
    detail = []
    for leg in opened:
        events = leg.funding_events
        archive = [delta for _, archived, delta in events if archived]
        proxy = [delta for _, archived, delta in events if not archived]
        if abs(sum(archive) + sum(proxy) - leg.funding_or_borrow_cost) > 1e-8:
            raise RuntimeError("Funding observations do not match engine accrual")
        detail.append(
            {
                "symbol": leg.symbol,
                "direction": leg.direction.value,
                "entry": leg.entry_time,
                "addon": leg.is_addon,
                "closed": leg_key(leg) in trades,
                "first_funding_day": events[0][0] if events else None,
                "last_funding_day": events[-1][0] if events else None,
                "archived_leg_days": len(archive),
                "fixed_proxy_leg_days": len(proxy),
                "archived_funding_net": sum(archive),
                "fixed_proxy_funding": sum(proxy),
                "archived_funding_debits": sum(
                    amount for amount in archive if amount > 0
                ),
                "archived_funding_rebates": -sum(
                    amount for amount in archive if amount < 0
                ),
            }
        )
    table = pd.DataFrame(detail)
    table.to_csv(directory / f"{run_name}_funding.csv", index=False)
    totals = {}
    for scope, subset in (
        ("all", table),
        ("closed", table[table.closed]),
        ("open", table[~table.closed]),
    ):
        archive_days = int(subset.archived_leg_days.sum())
        proxy_days = int(subset.fixed_proxy_leg_days.sum())
        total = archive_days + proxy_days
        totals.update(
            {
                f"{scope}_archived_leg_days": archive_days,
                f"{scope}_fixed_proxy_leg_days": proxy_days,
                f"{scope}_fixed_proxy_share_pct": round(proxy_days / total * 100, 2)
                if total
                else None,
                f"{scope}_archived_funding_net": round(
                    float(subset.archived_funding_net.sum()), 2
                ),
                f"{scope}_fixed_proxy_funding": round(
                    float(subset.fixed_proxy_funding.sum()), 2
                ),
                f"{scope}_archived_funding_debits": round(
                    float(subset.archived_funding_debits.sum()), 2
                ),
                f"{scope}_archived_funding_rebates": round(
                    float(subset.archived_funding_rebates.sum()), 2
                ),
            }
        )
    return totals


def attribute(result, opened, trades, market, bars):
    cycles = []
    cycle_by_symbol = {}
    rows = []
    summary = result.market_summaries[market]
    cutoff = result.market_curves[market].index.max()
    for leg in opened:
        if leg.market != market:
            continue
        trade = trades.get(leg_key(leg))
        if not leg.is_addon:
            cycle = {
                "symbol": leg.symbol,
                "direction": leg.direction.value,
                "entry_time": leg.entry_time,
                "closed_legs": 0,
                "open_legs": 0,
                "closed_initial_pnl": 0.0,
                "closed_addon_pnl": 0.0,
                "open_mark_net_pnl": 0.0,
                "last_leg_exit_time": None,
            }
            cycles.append(cycle)
            cycle_by_symbol[leg.symbol] = cycle
        cycle = cycle_by_symbol[leg.symbol]
        if cycle["direction"] != leg.direction.value:
            raise RuntimeError("Opposing legs inside one holding cycle")
        row = {
            "symbol": leg.symbol,
            "direction": leg.direction.value,
            "is_addon": leg.is_addon,
            "add_step": leg.add_step,
            "cycle_entry_time": cycle["entry_time"],
            "entry_time": leg.entry_time,
            "entry_price": leg.entry_price,
            "quantity_base_units": leg.quantity,
            "entry_fee": leg.entry_fee,
            "entry_slippage": leg.entry_slippage_cost,
            "funding": leg.funding_or_borrow_cost,
            "exit_time": None,
            "realized_net_pnl": None,
            "mark_date": None,
            "mark_price": None,
            "open_mark_net_pnl": None,
        }
        if trade:
            pnl = trade.realized_pnl
            exit_time = pd.Timestamp(trade.exit_time)
            cycle["closed_legs"] += 1
            cycle["closed_addon_pnl" if leg.is_addon else "closed_initial_pnl"] += pnl
            cycle["last_leg_exit_time"] = max(
                cycle["last_leg_exit_time"] or exit_time, exit_time
            )
            row.update(exit_time=exit_time, realized_net_pnl=pnl)
        else:
            bar = bars[leg.symbol].loc[:cutoff].close
            pnl = (
                leg.unrealized_pnl(float(bar.iloc[-1]))
                - leg.entry_fee
                - leg.funding_or_borrow_cost
            )
            cycle["open_legs"] += 1
            cycle["open_mark_net_pnl"] += pnl
            row.update(
                mark_date=bar.index[-1],
                mark_price=float(bar.iloc[-1]),
                open_mark_net_pnl=pnl,
            )
        rows.append(row)
    for cycle in cycles:
        cycle["complete"] = cycle["open_legs"] == 0
        cycle["closed_net_pnl"] = (
            cycle["closed_initial_pnl"] + cycle["closed_addon_pnl"]
        )
    closed = [cycle for cycle in cycles if cycle["complete"]]
    incomplete = [cycle for cycle in cycles if not cycle["complete"]]
    ordered_pnl = sorted((cycle["closed_net_pnl"] for cycle in closed), reverse=True)
    complete_total = sum(ordered_pnl)
    top2 = sum(pnl for pnl in ordered_pnl[:2] if pnl > 0)
    if sum(cycle["open_legs"] for cycle in incomplete) != summary.open_legs:
        raise RuntimeError("Observed open legs do not match engine summary")
    if (
        abs(
            sum(cycle["open_mark_net_pnl"] for cycle in incomplete)
            - summary.open_net_pnl
        )
        > 0.011
    ):
        raise RuntimeError("Observed open PnL does not match engine summary")
    if (
        abs(sum(cycle["closed_net_pnl"] for cycle in cycles) - summary.closed_net_pnl)
        > 0.011
    ):
        raise RuntimeError("Recorded closed PnL does not match engine summary")
    statistics = {
        "complete_hold_cycles": len(closed),
        "incomplete_hold_cycles": len(incomplete),
        "closed_legs_in_incomplete_cycles": sum(
            cycle["closed_legs"] for cycle in incomplete
        ),
        "complete_cycles_net_pnl": round(complete_total, 2),
        "complete_cycles_initial_pnl": round(
            sum(cycle["closed_initial_pnl"] for cycle in closed), 2
        ),
        "complete_cycles_addon_pnl": round(
            sum(cycle["closed_addon_pnl"] for cycle in closed), 2
        ),
        "incomplete_cycles_closed_addon_pnl": round(
            sum(cycle["closed_addon_pnl"] for cycle in incomplete), 2
        ),
        "top2_complete_winner_pnl": round(top2, 2),
        "top2_complete_winner_share_pct": round(top2 / complete_total * 100, 2)
        if complete_total > 0
        else None,
        "complete_ex_top2_return_pct": round(
            (complete_total - top2) / summary.initial_capital * 100, 2
        ),
        "closed_funding": round(
            sum(row["funding"] for row in rows if row["exit_time"] is not None), 2
        ),
        "terminal_open_funding": round(
            sum(row["funding"] for row in rows if row["exit_time"] is None), 2
        ),
        "closed_commissions_and_taxes": round(
            sum(t.fees for t in result.trades if t.asset_class == market.value), 2
        ),
        "closed_slippage": round(
            sum(t.slippage for t in result.trades if t.asset_class == market.value), 2
        ),
    }
    return statistics, cycles, rows


def save_run(directory: Path, run_name: str, result, opened, trades, market, bars):
    statistics, cycles, legs = attribute(result, opened, trades, market, bars)
    pd.DataFrame(asdict(t) for t in result.trades).to_csv(
        directory / f"{run_name}_trades.csv", index=False
    )
    pd.DataFrame(legs).to_csv(directory / f"{run_name}_legs.csv", index=False)
    pd.DataFrame(cycles).to_csv(directory / f"{run_name}_cycles.csv", index=False)
    result.market_curves[market].to_csv(
        directory / f"{run_name}_equity.csv", index_label="date"
    )
    return statistics
