"""YC_Trading v2.1 Multi-Timeframe Backtest Engine.

Implements:
- Daily MA60 pure direction filter (zero-lookahead alignment to 1D for A-share/US and 4H for BTC)
- Per-Market Trend Breakout entry + High-Conviction 2x Heavy / High-Vol 0.5x Defense sizing
- Master Tony 4:2:1 Positive Pyramid Rolling (HH/HL pullback relay + acceleration + synced full-position SL lift)
- 5-state lifecycle: FLAT -> PENDING_ENTRY -> INITIAL_POSITION -> BREAKEVEN_POSITION -> PYRAMID_POSITION
- Opening-gap slippage rejection (> 0.5 ATR adverse gap)
- 2x ATR fixed initial stop + MA20 close trailing exit (primary) or Fixed 2R TP
- +1R breakeven move, Premise Invalidated exit, 10-bar Time Stop
- Tiered drawdown throttle (10% -> 0.60x, 15% -> 0.35x, 25% -> RISK_HALT flatten)
- 30-field StandardTradeLog with exact 7 exit reason enums + grouped analytics
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import Any

import numpy as np
import pandas as pd

from quant_system.backtest.margin import MarginProbe
from quant_system.core.asset_master import AssetMasterRegistry
from quant_system.core.config import AppConfig, FrameworkConfig
from quant_system.core.industry_map import resolve_symbol_industry
from quant_system.core.models import (
    Direction,
    DirectionState,
    FrameworkExitReason,
    Market,
    StandardTradeLog,
    Timeframe,
)
from quant_system.data.pit_a_share import is_limit_up_unbuyable, is_one_word_limit_down_unsellable
from quant_system.regime.ma60_filter import (
    align_daily_direction_to_execution,
    compute_daily_direction_series,
)
from quant_system.risk.allocator import (
    allocation_priority,
    excessive_gap,
    strategy_leverage_cap,
)
from quant_system.strategies.framework_modules import (
    FrameworkEntrySignal,
    compute_a_share_strength,
    compute_signal_stop,
    detect_framework_signals_at_bar,
    detect_tony_pyramid_signal,
    prepare_execution_indicators,
)
from quant_system.strategies.tony_canonical import TonyCanonicalStrategy, can_add_on


@dataclass
class _OpenLeg:
    leg_id: str
    market: Market
    symbol: str
    module: str
    direction: Direction
    timeframe: Timeframe
    is_addon: bool
    signal_time: pd.Timestamp
    entry_time: pd.Timestamp
    entry_price: float
    initial_stop: float
    current_stop: float
    target_price: float | None
    signal_bar_low: float
    signal_bar_high: float
    atr_at_entry: float
    initial_risk_pct: float
    quantity: float
    contract_multiplier: float
    margin_used: float
    entry_fee: float
    entry_slippage_cost: float
    equity_before: float
    trend_state: str
    market_regime: str
    volatility_regime: str
    currency: str
    bars_held: int = 0
    reached_1r: bool = False
    breakeven_activated: bool = False
    direction_ever_flipped: bool = False
    funding_or_borrow_cost: float = 0.0
    pending_exit_reason: str | None = None
    peak_favorable_price: float = 0.0
    add_step: int = 0  # 0 = initial, 1 = Add#1 (②), 2 = Add#2 (③)

    def open_risk_ccy(self) -> float:
        """Max loss from entry/current risk to current_stop (0 once at breakeven or better)."""
        if self.direction == Direction.LONG:
            dist = max(0.0, self.entry_price - self.current_stop)
        else:
            dist = max(0.0, self.current_stop - self.entry_price)
        return dist * self.quantity * self.contract_multiplier

    def unrealized_pnl(self, mark_price: float) -> float:
        if self.direction == Direction.LONG:
            return (mark_price - self.entry_price) * self.quantity * self.contract_multiplier
        return (self.entry_price - mark_price) * self.quantity * self.contract_multiplier


@dataclass
class _PendingEntry:
    signal: FrameworkEntrySignal
    is_addon: bool
    risk_pct: float
    add_step: int = 0
    max_qty_cap: float | None = None
    structural_stop_ref: float | None = None


@dataclass
class FrameworkSummary:
    scope: str
    currency: str
    initial_capital: float
    final_equity: float
    total_return_pct: float
    cagr_pct: float
    max_drawdown_pct: float
    calmar_ratio: float
    sharpe_ratio: float
    trade_count: int
    win_rate_pct: float
    avg_win: float
    avg_loss: float
    payoff_ratio: float
    profit_factor: float
    expectancy_r: float
    max_consecutive_losses: int
    avg_holding_days: float
    turnover_ratio: float
    total_costs: float
    cost_pct_of_gross_profit: float
    long_pnl: float
    short_pnl: float
    rejected_gap_entries: int
    risk_halt_triggered: bool
    exit_reason_counts: dict[str, int] = field(default_factory=dict)
    # Sec. 7.2 Tony + BitFatty 6-category research diagnostics (backwards-compatible defaults)
    avg_loss_r: float = 0.0
    ex_top5_return_pct: float = 0.0
    r3_plus_count: int = 0
    r5_plus_count: int = 0
    r10_plus_count: int = 0
    addon_trade_count: int = 0
    addon_net_pnl: float = 0.0
    max_effective_leverage: float = 0.0
    max_single_leg_leverage: float = 0.0
    liquidation_count: int | None = None
    closed_net_pnl: float = 0.0
    open_net_pnl: float = 0.0
    open_legs: int = 0


@dataclass
class FrameworkBacktestResult:
    rule_version: str
    exit_mode: str
    global_summary: FrameworkSummary
    market_summaries: dict[Market, FrameworkSummary]
    grouped_stats: list[dict[str, Any]]
    trades: list[StandardTradeLog]
    equity_curve: pd.DataFrame
    market_curves: dict[Market, pd.DataFrame]
    correlation_matrix: pd.DataFrame
    rejected_gap_entries: int
    risk_halt_triggered: bool
    risk_halt_time: str | None
    margin_stress: list[dict] = field(default_factory=list)


class FrameworkPortfolioBacktester:
    """Strict event-driven multi-timeframe backtester adhering to docs/trading_system_framework.md."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.fw: FrameworkConfig = config.framework
        self.assets = AssetMasterRegistry(config)

    def _exec_tf(self, market: Market) -> Timeframe:
        raw = self.fw.execution_timeframes.get(market.value, "1D").upper()
        return Timeframe.H4 if raw == "4H" else Timeframe.D1

    def run(
        self,
        daily_data: dict[Market, dict[str, pd.DataFrame]],
        exec_data: dict[Market, dict[str, pd.DataFrame]] | None = None,
        eval_start: str | pd.Timestamp | None = None,
        eval_end: str | pd.Timestamp | None = None,
        benchmark_data: dict[Market, pd.DataFrame] | None = None,
        *,
        margin_stress: bool = False,
        funding_rates: dict[tuple[Market, str], pd.Series] | None = None,
        funding_cost_scale: float = 1.0,
        symbol_industries: dict[str, str] | None = None,
        symbol_names: dict[str, str] | None = None,
    ) -> FrameworkBacktestResult:
        """Run unified multi-market, multi-timeframe simulation.

        Parameters
        ----------
        daily_data: {Market: {symbol: 1D OHLCV DataFrame}}
        exec_data: Optional {Market: {symbol: execution TF OHLCV DataFrame}}; defaults to daily_data for 1D markets.
        """
        fw = self.fw
        exec_map = exec_data or daily_data
        eval_start_ts = pd.Timestamp(eval_start) if eval_start is not None else None
        eval_end_ts = pd.Timestamp(eval_end) if eval_end is not None else None

        # 1. Precompute daily MA60 direction & execution indicators per (market, symbol)
        prepared: dict[tuple[Market, str], dict[str, Any]] = {}
        all_ts_set: set[pd.Timestamp] = set()

        # Precompute A-share benchmark (000300.SH) MA60 regime gate & 60-day return for S7 parity
        a_bench_state: dict[pd.Timestamp, str] = {}
        a_bench_ret60: dict[pd.Timestamp, float] = {}
        a_mc = self.config.markets.get(Market.A_SHARE)
        if a_mc and a_mc.enabled:
            a_bm_df = (benchmark_data or {}).get(Market.A_SHARE)
            if a_bm_df is None or a_bm_df.empty:
                a_bm_df = daily_data.get(Market.A_SHARE, {}).get(a_mc.benchmark)
            if a_bm_df is not None and not a_bm_df.empty:
                a_bm_dir = compute_daily_direction_series(
                    a_bm_df,
                    ma_period=fw.direction_ma_period,
                    confirm_bars=fw.direction_confirm_bars,
                    cross_lookback=fw.direction_cross_lookback,
                    max_crosses=fw.direction_max_crosses,
                    atr_period=fw.atr_period,
                    exit_ma_period=fw.pullback_ma_period,
                )
                a_bench_state = {idx.normalize(): str(v) for idx, v in a_bm_dir["direction_state"].items()}
                bm_r60 = a_bm_df["close"].astype(float) / a_bm_df["close"].astype(float).shift(60) - 1.0
                a_bench_ret60 = {idx.normalize(): (0.0 if pd.isna(v) else float(v)) for idx, v in bm_r60.items()}

        for m, sym_dict in sorted(daily_data.items(), key=lambda item: item[0].value):
            mc = self.config.markets.get(m)
            if not mc or not mc.enabled:
                continue
            tf = self._exec_tf(m)
            for sym, d_df in sorted(sym_dict.items()):
                e_df = exec_map.get(m, {}).get(sym, d_df)
                if d_df is None or d_df.empty or e_df is None or e_df.empty:
                    continue
                d_dir = compute_daily_direction_series(
                    d_df,
                    ma_period=fw.direction_ma_period,
                    confirm_bars=fw.direction_confirm_bars,
                    cross_lookback=fw.direction_cross_lookback,
                    max_crosses=fw.direction_max_crosses,
                    atr_period=fw.atr_period,
                    exit_ma_period=fw.pullback_ma_period,
                )
                ind_df = prepare_execution_indicators(e_df, fw, market=m)
                aligned = align_daily_direction_to_execution(d_dir, e_df.index, tf)
                ts_to_idx = {ts: idx for idx, ts in enumerate(e_df.index)}

                # Standard breakout entries require a new high or low. Never prefilter
                # Tony or EMA pullback variants, which can enter inside the range.
                possible = None
                if not fw.tony_canonical_mode and not fw.enable_ema21_pullback_addon_entry:
                    possible = ((e_df.close > ind_df.hh20) | (e_df.close < ind_df.ll20)).to_numpy()
                prepared[(m, sym)] = {
                    "possible": possible,
                    "ohlc": e_df[["open", "low", "high", "close"]].to_numpy(dtype=float),
                    "market": m,
                    "symbol": sym,
                    "timeframe": tf,
                    "exec_df": e_df,
                    "ind_df": ind_df,
                    "aligned": aligned,
                    "ts_to_idx": ts_to_idx,
                }
                for ts in e_df.index:
                    if eval_start_ts is not None and ts < eval_start_ts:
                        continue
                    if eval_end_ts is not None and ts > eval_end_ts:
                        continue
                    all_ts_set.add(ts)

        timeline = sorted(all_ts_set)
        if not timeline:
            empty_sum = self._empty_summary("GLOBAL", self.config.system.base_currency, 0.0)
            return FrameworkBacktestResult(
                rule_version=fw.rule_version,
                exit_mode=fw.exit_mode,
                global_summary=empty_sum,
                market_summaries={},
                grouped_stats=[],
                trades=[],
                equity_curve=pd.DataFrame(),
                market_curves={},
                correlation_matrix=pd.DataFrame(),
                rejected_gap_entries=0,
                risk_halt_triggered=False,
                risk_halt_time=None,
            )

        # 2. Initialize market sub-accounts & consolidated global book
        market_cash: dict[Market, float] = {}
        market_init: dict[Market, float] = {}
        active_markets = sorted({k[0] for k in prepared.keys()}, key=lambda x: x.value)
        for m in active_markets:
            mc = self.config.markets[m]
            market_cash[m] = float(mc.initial_capital)
            market_init[m] = float(mc.initial_capital)

        init_global_base = sum(market_init[m] * self.config.fx_to_base(self.config.markets[m].currency) for m in active_markets)
        high_water_mark = init_global_base
        cur_dd_ratio = 0.0
        market_hwm: dict[Market, float] = {m: market_init[m] for m in active_markets}
        market_dd_ratio: dict[Market, float] = {m: 0.0 for m in active_markets}
        risk_halted = False
        risk_halt_time: str | None = None
        rejected_gap_entries = 0
        trade_seq = 0

        # Active state per (market, symbol)
        open_legs: dict[tuple[Market, str], list[_OpenLeg]] = {k: [] for k in prepared}
        pending_entries: dict[tuple[Market, str], _PendingEntry | None] = {k: None for k in prepared}
        last_close_price: dict[tuple[Market, str], float] = {}
        trades: list[StandardTradeLog] = []
        idea_pnl = dict.fromkeys(prepared, 0.0)
        adds_done = dict.fromkeys(prepared, 0)  # add-ons filled per idea (first entry -> fully flat)
        independent = bool(fw.per_market_independent_sizing)
        market_halted: dict[Market, bool] = {}
        losses = dict.fromkeys(active_markets, 0)
        cooldown = dict.fromkeys(active_markets, 0)
        lock_started = {}

        # Daily sampled equity snapshots (indexed by calendar date)
        daily_global_rows: dict[pd.Timestamp, dict[str, Any]] = {}
        daily_market_rows: dict[Market, dict[pd.Timestamp, dict[str, Any]]] = {m: {} for m in active_markets}

        def _market_equity_ccy(m: Market) -> float:
            eq = market_cash[m]
            for (mk, sym), legs in open_legs.items():
                if mk != m or not legs:
                    continue
                px = last_close_price.get((mk, sym), legs[0].entry_price)
                for lg in legs:
                    eq += lg.margin_used + lg.unrealized_pnl(px) - lg.funding_or_borrow_cost
            return eq

        def _global_equity_base() -> float:
            tot = 0.0
            for m in active_markets:
                fx = self.config.fx_to_base(self.config.markets[m].currency)
                tot += _market_equity_ccy(m) * fx
            return tot

        def _current_portfolio_risk_base() -> float:
            tot = 0.0
            for (mk, _sym), legs in open_legs.items():
                fx = self.config.fx_to_base(self.config.markets[mk].currency)
                for lg in legs:
                    tot += lg.open_risk_ccy() * fx
            return tot

        def _current_market_risk_base(mk_only: Market) -> float:
            tot = 0.0
            fx_m = self.config.fx_to_base(self.config.markets[mk_only].currency)
            for (mk, _sym), legs in open_legs.items():
                if mk != mk_only:
                    continue
                for lg in legs:
                    tot += lg.open_risk_ccy() * fx_m
            return tot

        def _current_us_direction_risk_base(direction: Direction) -> float:
            fx = self.config.fx_to_base(self.config.markets[Market.US_STOCK].currency) if Market.US_STOCK in self.config.markets else 7.2
            tot = 0.0
            for (mk, _sym), legs in open_legs.items():
                if mk != Market.US_STOCK:
                    continue
                for lg in legs:
                    if lg.direction == direction:
                        tot += lg.open_risk_ccy() * fx
            return tot

        def _close_leg(
            key: tuple[Market, str],
            leg: _OpenLeg,
            exit_ts: pd.Timestamp,
            raw_exit_price: float,
            exit_reason: str,
            exec_exception: str = "",
        ) -> None:
            nonlocal trade_seq
            m, sym = key
            mc = self.config.markets[m]
            slip_rate = mc.slippage_bps / 10000.0
            if leg.direction == Direction.LONG:
                fill_px = raw_exit_price * (1.0 - slip_rate)
                gross = (fill_px - leg.entry_price) * leg.quantity * leg.contract_multiplier
            else:
                fill_px = raw_exit_price * (1.0 + slip_rate)
                gross = (leg.entry_price - fill_px) * leg.quantity * leg.contract_multiplier

            exit_notional = fill_px * leg.quantity * leg.contract_multiplier
            exit_fee = exit_notional * (mc.commission_rate + (mc.stamp_duty_sell_rate if leg.direction == Direction.LONG else 0.0))
            exit_slip_cost = abs(fill_px - raw_exit_price) * leg.quantity * leg.contract_multiplier
            total_fees = leg.entry_fee + exit_fee
            total_slip = leg.entry_slippage_cost + exit_slip_cost
            net_pnl = gross - total_fees - leg.funding_or_borrow_cost

            market_cash[m] += leg.margin_used + gross - exit_fee - leg.funding_or_borrow_cost
            # The caller removes the closing leg after the loop. Do not double-count it.
            open_legs[key].remove(leg)
            idea_pnl[key] += net_pnl
            if not open_legs[key]:
                counts_as_loss = idea_pnl[key] < 0 and (
                    fw.breakeven_counts_as_loss or exit_reason != FrameworkExitReason.BREAKEVEN.value
                )
                eff_cooldown = fw.cooldown_bars_for(m, self.config.risk.cooldown_bars)
                if counts_as_loss:
                    losses[m] += 1
                    if eff_cooldown > 0 and losses[m] >= self.config.risk.max_consecutive_losses:
                        losses[m] = 0
                        cooldown[m] = eff_cooldown
                        lock_started[m] = exit_ts
                elif idea_pnl[key] > 0:
                    losses[m] = 0
                idea_pnl[key] = 0.0
                adds_done[key] = 0
            eq_after = _global_equity_base()

            init_risk_ccy = abs(leg.entry_price - leg.initial_stop) * leg.quantity * leg.contract_multiplier
            r_mult = net_pnl / max(init_risk_ccy, 1e-9)
            hold_days = max(0.0, (exit_ts - leg.entry_time).total_seconds() / 86400.0)

            trade_seq += 1
            trades.append(
                StandardTradeLog(
                    trade_id=f"T-{trade_seq:05d}",
                    symbol=sym,
                    asset_class=m.value,
                    module=leg.module,
                    direction=leg.direction.value,
                    signal_time=str(leg.signal_time),
                    entry_time=str(leg.entry_time),
                    entry_price=round(leg.entry_price, 4),
                    initial_stop=round(leg.initial_stop, 4),
                    target_price=round(leg.target_price, 4) if leg.target_price is not None else None,
                    atr_at_entry=round(leg.atr_at_entry, 4),
                    initial_risk_pct=round(leg.initial_risk_pct * 100.0, 4),
                    add_on_flag=leg.is_addon,
                    add_on_price=round(leg.entry_price, 4) if leg.is_addon else None,
                    exit_time=str(exit_ts),
                    exit_price=round(fill_px, 4),
                    exit_reason=exit_reason,
                    quantity=round(leg.quantity, 6),
                    contract_multiplier=leg.contract_multiplier,
                    fees=round(total_fees, 4),
                    funding_or_borrow_cost=round(leg.funding_or_borrow_cost, 4),
                    slippage=round(total_slip, 4),
                    realized_pnl=round(net_pnl, 4),
                    r_multiple=round(r_mult, 3),
                    equity_before=round(leg.equity_before, 2),
                    equity_after=round(eq_after, 2),
                    trend_state=leg.trend_state,
                    market_regime=leg.market_regime,
                    rule_version=fw.rule_version,
                    execution_exception=exec_exception,
                    bars_held=leg.bars_held,
                    holding_days=round(hold_days, 2),
                    volatility_regime=leg.volatility_regime,
                    notional_usd_or_cny=round(leg.entry_price * leg.quantity * leg.contract_multiplier, 2),
                    currency=leg.currency,
                )
            )

        probe = MarginProbe(self.config) if margin_stress else None

        # 3. Main chronological simulation loop
        for ts in timeline:
            # Find which symbols have a bar at `ts`
            step_keys = [k for k, p in prepared.items() if ts in p["ts_to_idx"]]
            if not step_keys:
                continue

            if probe:
                stress_bars = {k: tuple(prepared[k]["ohlc"][prepared[k]["ts_to_idx"][ts], :3]) for k in step_keys}
                probe.check(ts, open_legs, stress_bars, market_cash, opening=True)

            # --- PHASE A: Bar Open (Pending Exits first, then Pending Entries) ---
            for key in step_keys:
                if not open_legs[key]:
                    continue
                p = prepared[key]
                i = p["ts_to_idx"][ts]
                open_px = float(p["ohlc"][i, 0])
                m, sym = key
                mc = self.config.markets[m]

                # A1: Execute scheduled next-bar-open exits
                surviving: list[_OpenLeg] = []
                for lg in list(open_legs[key]):
                    if lg.pending_exit_reason is not None:
                        # Respect T+1 for A-share
                        if mc.t_plus_one and ts.normalize() <= lg.entry_time.normalize():
                            surviving.append(lg)
                        elif (
                            m == Market.A_SHARE
                            and fw.enforce_cn_limit_locks
                            and lg.direction == Direction.LONG
                            and i >= 1
                            and is_one_word_limit_down_unsellable(
                                float(p["ohlc"][i - 1, 3]),
                                open_px,
                                float(p["ohlc"][i, 2]),
                                float(p["ohlc"][i, 1]),
                                sym,
                                name=(symbol_names or {}).get(sym, ""),
                            )
                        ):
                            surviving.append(lg)
                        else:
                            _close_leg(key, lg, ts, open_px, lg.pending_exit_reason)
                    else:
                        surviving.append(lg)
                open_legs[key] = surviving

            # All exits in this opening batch release their slots before allocation.
            candidates = [k for k in step_keys if pending_entries[k] is not None]
            candidates.sort(key=lambda k: allocation_priority(pending_entries[k].signal))
            for key in candidates:
                p = prepared[key]
                i = p["ts_to_idx"][ts]
                open_px = float(p["exec_df"]["open"].iloc[i])
                m, sym = key
                mc = self.config.markets[m]
                pend = pending_entries[key]
                pending_entries[key] = None
                if pend is not None and not risk_halted and not market_halted.get(m):
                    if cooldown[m] or pend.is_addon != bool(open_legs[key]):
                        continue
                    if not pend.is_addon:
                        occupied = sum(1 for (market, _), legs in open_legs.items() if market == m and legs)
                        if occupied >= mc.max_open_positions:
                            continue
                        if m == Market.A_SHARE and fw.max_positions_per_industry > 0:
                            cand_ind = (symbol_industries or {}).get(sym) or resolve_symbol_industry(
                                m, sym, name=(symbol_names or {}).get(sym, "")
                            )
                            same_ind = sum(
                                1
                                for (mk_o, sym_o), legs_o in open_legs.items()
                                if mk_o == m
                                and legs_o
                                and (
                                    ((symbol_industries or {}).get(sym_o) or resolve_symbol_industry(m, sym_o, name=(symbol_names or {}).get(sym_o, "")))
                                    == cand_ind
                                )
                            )
                            if same_ind >= fw.max_positions_per_industry:
                                continue
                    sig = pend.signal
                    if (
                        m == Market.A_SHARE
                        and fw.enforce_cn_limit_locks
                        and sig.direction == Direction.LONG
                        and i >= 1
                        and is_limit_up_unbuyable(
                            float(p["ohlc"][i - 1, 3]),
                            open_px,
                            float(p["ohlc"][i, 2]),
                            float(p["ohlc"][i, 1]),
                            sym,
                            name=(symbol_names or {}).get(sym, ""),
                        )
                    ):
                        rejected_gap_entries += 1
                        continue
                    if excessive_gap(sig.direction, open_px, sig.signal_close, sig.signal_atr, fw.max_entry_gap_atr_for(m)):
                        rejected_gap_entries += 1
                        continue

                    slip_rate = mc.slippage_bps / 10000.0
                    entry_px = open_px * (1.0 + slip_rate) if sig.direction == Direction.LONG else open_px * (1.0 - slip_rate)
                    stop_res = compute_signal_stop(
                        direction=sig.direction,
                        entry_price=entry_px,
                        signal_bar_low=sig.signal_bar_low,
                        signal_bar_high=sig.signal_bar_high,
                        signal_atr=sig.signal_atr,
                        fw=fw,
                        module=sig.module,
                        is_addon=pend.is_addon,
                    )
                    if stop_res is None:
                        continue
                    init_stop, stop_dist = stop_res

                    target_px: float | None = None
                    eff_exit_mode = fw.exit_mode_for(m)
                    if eff_exit_mode == "FIXED_2R":
                        r_dist = abs(entry_px - init_stop)
                        eff_tp_r = fw.fixed_tp_r_mult_for(m)
                        target_px = entry_px + eff_tp_r * r_dist if sig.direction == Direction.LONG else entry_px - eff_tp_r * r_dist

                    # Tiered drawdown anti-blowup throttle + High-conviction heavy sizing ("高概率大机会果断重仓")
                    eff_dd_ratio = market_dd_ratio.get(m, cur_dd_ratio) if fw.per_market_dd_throttle else cur_dd_ratio
                    dd_mult = 1.0
                    allow_heavy = True
                    if fw.enable_tiered_dd_throttle:
                        if eff_dd_ratio >= fw.dd_tier2_pct:
                            # Tier 2 defense: require HIGH conviction ONLY when conviction sizing is enabled (prevents Tony permanent deadlock!)
                            if fw.enable_conviction_sizing and sig.conviction_tier != "HIGH" and not pend.is_addon:
                                continue
                            dd_mult = fw.dd_tier2_mult
                            allow_heavy = False
                        elif eff_dd_ratio >= fw.dd_tier1_pct:
                            # Tier 1 caution (10%~15% DD): cut risk to 0.60x and pause heavy sizing
                            dd_mult = fw.dd_tier1_mult
                            allow_heavy = False

                    conv_mult = sig.risk_multiplier if (fw.enable_conviction_sizing and allow_heavy) else 1.0
                    base_risk_pct = pend.risk_pct
                    if fw.tony_canonical_mode and not pend.is_addon:
                        base_risk_pct = min(base_risk_pct, fw.tony_trial_loss_cap_pct)
                    eff_risk_pct = base_risk_pct * conv_mult * dd_mult
                    comp_cap = fw.compounding_cap_for(m)
                    if comp_cap > 1.0 and market_init.get(m, 0.0) > 0:
                        eff_risk_pct *= min(comp_cap, max(1.0, _market_equity_ccy(m) / market_init[m]))

                    # Risk-based sizing formula (strictly floored + sub-account own-equity protection)
                    global_eq = _global_equity_base()
                    fx = self.config.fx_to_base(mc.currency)
                    sub_eq_ccy = max(_market_equity_ccy(m), 0.0)
                    sizing_eq_base = (sub_eq_ccy * fx) if fw.per_market_independent_sizing else global_eq
                    risk_budget_base = sizing_eq_base * eff_risk_pct
                    # Prevent small sub-account over-betting: cap per-trade risk at max_sub_account_trade_risk_pct of sub-account equity
                    max_sub_risk_base = sub_eq_ccy * fx * fw.max_sub_account_trade_risk_pct
                    risk_budget_base = min(risk_budget_base, max_sub_risk_base, sizing_eq_base * fw.idea_max_risk_pct)
                    risk_budget_ccy = risk_budget_base / max(fx, 1e-9)
                    contract_mult = 1.0
                    est_unit_cost = entry_px * (2.0 * mc.commission_rate + mc.stamp_duty_sell_rate + 2.0 * slip_rate)
                    denom = stop_dist * contract_mult + est_unit_cost
                    if denom <= 0:
                        continue
                    raw_qty = risk_budget_ccy / denom

                    max_lev = strategy_leverage_cap(m, mc, fw, sig.conviction_tier == "HIGH" and allow_heavy)
                    max_notional_by_lev = sub_eq_ccy * max_lev * 0.90
                    max_notional_by_cash = max(market_cash[m], 0.0) * max_lev * 0.95
                    cap_notional = min(max_notional_by_lev, max_notional_by_cash)
                    if fw.tony_canonical_mode and sig.module == "TONY_CANONICAL":
                        # Canonical trial position cap: at most 10% of account
                        # equity as isolated margin, with the configured
                        # leverage ceiling. Risk sizing remains the tighter cap
                        # whenever the structural stop is wider.
                        cap_notional = min(
                            cap_notional,
                            sub_eq_ccy * fw.tony_trial_margin_pct * max(mc.max_leverage, 1.0),
                        )
                    if cap_notional <= 0:
                        continue
                    raw_qty = min(raw_qty, cap_notional / max(entry_px * contract_mult, 1e-9))

                    # Tony Pyramid Rule #3 (HARD DECREASING PYRAMID): enforce qty_add <= ratio * qty_1 and < prev_qty!
                    if pend.is_addon and pend.max_qty_cap is not None:
                        raw_qty = min(raw_qty, pend.max_qty_cap)

                    # Floor strictly to AssetMaster lot_size (A-share 100 shares, US/BTC 0.01)
                    qty = self.assets.round_lot_quantity(m, sym, raw_qty)
                    if qty <= 0:
                        continue
                    if pend.is_addon and open_legs[key]:
                        # Never allow equal or larger add-on than previous leg (anti-inverted-pyramid lock!)
                        if qty >= open_legs[key][-1].quantity * 0.999:
                            qty = self.assets.round_lot_quantity(m, sym, open_legs[key][-1].quantity * 0.5)
                            if qty <= 0:
                                continue

                    actual_risk_base = abs(entry_px - init_stop) * qty * contract_mult * fx
                    # Idea-level cumulative reserved risk cap (does NOT silently release on breakeven lift)
                    if fw.enforce_idea_risk_cap and pend.is_addon and open_legs[key]:
                        used_idea_risk_pct = sum(x.initial_risk_pct for x in open_legs[key])
                        idea_cap = fw.idea_max_risk_pct
                        rem_idea_risk_base = max(0.0, (idea_cap - used_idea_risk_pct) * sizing_eq_base)
                        if rem_idea_risk_base <= 1e-6:
                            continue
                        if actual_risk_base > rem_idea_risk_base:
                            capped_qty = self.assets.round_lot_quantity(
                                m, sym, rem_idea_risk_base / max(abs(entry_px - init_stop) * contract_mult * fx, 1e-9)
                            )
                            if capped_qty <= 0:
                                continue
                            qty = capped_qty
                            actual_risk_base = abs(entry_px - init_stop) * qty * contract_mult * fx

                    # Portfolio simultaneous risk cap (scales slightly for verified HIGH conviction opportunities)
                    port_cap_mult = 1.25 if (sig.conviction_tier == "HIGH" and allow_heavy) else 1.0
                    open_risk_now = _current_market_risk_base(m) if independent else _current_portfolio_risk_base()
                    if open_risk_now + actual_risk_base > sizing_eq_base * fw.max_portfolio_risk_pct * port_cap_mult + 1e-6:
                        continue
                    # Optional correlated US same-direction risk cap
                    if (
                        m == Market.US_STOCK
                        and fw.enable_correlated_us_cap
                        and _current_us_direction_risk_base(sig.direction) + actual_risk_base
                        > sizing_eq_base * fw.max_correlated_us_risk_pct * port_cap_mult + 1e-6
                    ):
                        continue

                    notional = entry_px * qty * contract_mult
                    if fw.tony_canonical_mode and sig.module == "TONY_CANONICAL":
                        # The canonical profile explicitly models the source
                        # material's isolated 10x trial position.
                        eff_lev = max(max_lev, 1.0)
                    else:
                        eff_lev = min(max_lev, max(1.0, notional / max(market_cash[m] * 0.85, 1e-6))) if notional > market_cash[m] else 1.0
                    margin_needed = notional / max(eff_lev, 1.0)
                    entry_fee = notional * mc.commission_rate
                    if margin_needed + entry_fee > market_cash[m]:
                        continue

                    market_cash[m] -= margin_needed + entry_fee
                    entry_slip_cost = abs(entry_px - open_px) * qty * contract_mult

                    leg = _OpenLeg(
                        leg_id=f"{sym}-{ts.strftime('%Y%m%d%H%M')}-{'ADD' if pend.is_addon else 'INIT'}",
                        market=m,
                        symbol=sym,
                        module=sig.module,
                        direction=sig.direction,
                        timeframe=sig.timeframe,
                        is_addon=pend.is_addon,
                        signal_time=sig.timestamp,
                        entry_time=ts,
                        entry_price=entry_px,
                        initial_stop=init_stop,
                        current_stop=init_stop,
                        target_price=target_px,
                        signal_bar_low=sig.signal_bar_low,
                        signal_bar_high=sig.signal_bar_high,
                        atr_at_entry=sig.signal_atr,
                        initial_risk_pct=actual_risk_base / max(sizing_eq_base, 1e-9),
                        quantity=qty,
                        contract_multiplier=contract_mult,
                        margin_used=margin_needed,
                        entry_fee=entry_fee,
                        entry_slippage_cost=entry_slip_cost,
                        equity_before=global_eq,
                        trend_state=sig.trend_state,
                        market_regime=sig.market_regime,
                        volatility_regime=sig.volatility_regime,
                        currency=mc.currency,
                        peak_favorable_price=entry_px,
                        add_step=pend.add_step,
                    )
                    open_legs[key].append(leg)
                    if pend.is_addon:
                        adds_done[key] += 1

                    # Tony Pyramid Rule #2 (SYNCHRONIZED FULL-POSITION STOP-LIFT with breathing room):
                    # Add #1 (止损上移① · 利润兜底): lift ALL legs' stop to combined breakeven (zero principal loss),
                    #   always preserving >= 1.25 ATR breathing room below entry_px so normal noise never chokes the heavy initial leg!
                    # Add #2 (止损上移② · 锁定盈利): lift ALL legs' stop ABOVE combined average (lock guaranteed net profit),
                    #   also preserving >= 1.25 ATR breathing room.
                    if pend.is_addon and fw.pyramid_sync_stop_lift and len(open_legs[key]) >= 2:
                        all_legs = open_legs[key]
                        tot_q = sum(x.quantity for x in all_legs)
                        comb_avg = sum(x.entry_price * x.quantity for x in all_legs) / max(tot_q, 1e-9)
                        init_r_dist = max(abs(all_legs[0].entry_price - all_legs[0].initial_stop), sig.signal_atr)
                        cost_buf = comb_avg * (2.0 * mc.commission_rate + mc.stamp_duty_sell_rate + 2.0 * slip_rate) * fw.breakeven_cost_buffer_mult
                        if sig.direction == Direction.LONG:
                            max_allowed_stop = entry_px - 1.25 * sig.signal_atr
                            target_stop = (comb_avg + cost_buf) if pend.add_step == 1 else (comb_avg + 0.30 * init_r_dist)
                            unified_stop = min(target_stop, max_allowed_stop)
                            for x in all_legs:
                                if unified_stop > x.current_stop:
                                    x.current_stop = unified_stop
                                    x.breakeven_activated = True
                        else:
                            min_allowed_stop = entry_px + 1.25 * sig.signal_atr
                            target_stop = (comb_avg - cost_buf) if pend.add_step == 1 else (comb_avg - 0.30 * init_r_dist)
                            unified_stop = max(target_stop, min_allowed_stop)
                            for x in all_legs:
                                if unified_stop < x.current_stop:
                                    x.current_stop = unified_stop
                                    x.breakeven_activated = True

            if probe:
                probe.check(ts, open_legs, stress_bars, market_cash, opening=False)

            # --- PHASE B: Intrabar Exchange-Hosted Stop Loss & Fixed 2R Take Profit ---
            for key in step_keys:
                p = prepared[key]
                i = p["ts_to_idx"][ts]
                open_px, low_px, high_px, close_px = map(float, p["ohlc"][i])
                last_close_price[key] = close_px
                if not open_legs[key]:
                    continue
                m, sym = key
                mc = self.config.markets[m]

                surviving_b: list[_OpenLeg] = []
                for lg in list(open_legs[key]):
                    # Accrue holding cost (signed real funding if supplied, else fixed proxy)
                    notional_now = close_px * lg.quantity * lg.contract_multiplier
                    signed_rate: float | None = None
                    if funding_rates is not None:
                        fr_s = funding_rates.get(key)
                        if fr_s is not None:
                            day_ts = ts.normalize()
                            if day_ts in fr_s.index:
                                signed_rate = float(fr_s.loc[day_ts])
                    if signed_rate is not None:
                        # Positive rate: LONG pays (+cost), SHORT receives (-cost).
                        # Under stress (funding_cost_scale > 1), scale costs up without inflating rebates!
                        raw_cost = notional_now * (signed_rate if lg.direction == Direction.LONG else -signed_rate)
                        if funding_cost_scale > 1.0 and raw_cost > 0:
                            raw_cost *= funding_cost_scale
                        lg.funding_or_borrow_cost += raw_cost
                    elif mc.funding_rate_8h > 0:
                        step_fund = mc.funding_rate_8h * (0.5 if lg.timeframe == Timeframe.H4 else 3.0)
                        lg.funding_or_borrow_cost += notional_now * step_fund
                    elif m == Market.US_STOCK and mc.margin_annual_rate > 0:
                        if lg.direction == Direction.SHORT or notional_now > lg.margin_used:
                            borrowed = notional_now if lg.direction == Direction.SHORT else max(0.0, notional_now - lg.margin_used)
                            lg.funding_or_borrow_cost += borrowed * (mc.margin_annual_rate / 252.0)

                    # Respect T+1 for A-share
                    can_exit_today = not (mc.t_plus_one and ts.normalize() <= lg.entry_time.normalize())
                    if can_exit_today:
                        stop_hit = (low_px <= lg.current_stop) if lg.direction == Direction.LONG else (high_px >= lg.current_stop)
                        tp_hit = (
                            (lg.target_price is not None and high_px >= lg.target_price)
                            if lg.direction == Direction.LONG
                            else (lg.target_price is not None and low_px <= lg.target_price)
                        )
                        # Conservative tie-breaker: SL evaluated before TP if both touched in same bar
                        if stop_hit:
                            if (
                                m == Market.A_SHARE
                                and fw.enforce_cn_limit_locks
                                and lg.direction == Direction.LONG
                                and i >= 1
                                and is_one_word_limit_down_unsellable(
                                    float(p["ohlc"][i - 1, 3]),
                                    open_px,
                                    high_px,
                                    low_px,
                                    sym,
                                    name=(symbol_names or {}).get(sym, ""),
                                )
                            ):
                                lg.pending_exit_reason = lg.pending_exit_reason or (
                                    FrameworkExitReason.BREAKEVEN.value if lg.breakeven_activated else FrameworkExitReason.STOP_LOSS.value
                                )
                                surviving_b.append(lg)
                                continue
                            fill_ref = min(open_px, lg.current_stop) if lg.direction == Direction.LONG else max(open_px, lg.current_stop)
                            reason = FrameworkExitReason.BREAKEVEN.value if lg.breakeven_activated else FrameworkExitReason.STOP_LOSS.value
                            _close_leg(key, lg, ts, fill_ref, reason)
                            continue
                        if tp_hit and lg.target_price is not None:
                            fill_ref = max(open_px, lg.target_price) if lg.direction == Direction.LONG else min(open_px, lg.target_price)
                            _close_leg(key, lg, ts, fill_ref, FrameworkExitReason.TAKE_PROFIT.value)
                            continue

                    surviving_b.append(lg)
                open_legs[key] = surviving_b

            # --- PHASE C: Tiered Drawdown Tracking & Extreme Hard Halt Check ---
            global_eq_now = _global_equity_base()
            if global_eq_now > high_water_mark:
                high_water_mark = global_eq_now
            dd_now = 1.0 - (global_eq_now / max(high_water_mark, 1e-9))
            cur_dd_ratio = dd_now
            for m_dd in active_markets:
                m_eq_now = _market_equity_ccy(m_dd)
                if m_eq_now > market_hwm[m_dd]:
                    market_hwm[m_dd] = m_eq_now
                market_dd_ratio[m_dd] = max(0.0, 1.0 - (m_eq_now / max(market_hwm[m_dd], 1e-9)))

            halt_drawdown = fw.tony_account_halt_drawdown_pct if fw.tony_canonical_mode else fw.drawdown_halt_pct
            if independent:
                # Fully independent sub-accounts: each market halts on its OWN drawdown; no cross-market flattening.
                for m_h in active_markets:
                    if market_halted.get(m_h) or market_dd_ratio.get(m_h, 0.0) < halt_drawdown:
                        continue
                    market_halted[m_h] = True
                    risk_halt_time = risk_halt_time or str(ts)
                    for k_all, legs_all in open_legs.items():
                        if k_all[0] != m_h or not legs_all:
                            continue
                        px_flat = last_close_price.get(k_all, legs_all[0].entry_price)
                        for lg in list(legs_all):
                            _close_leg(k_all, lg, ts, px_flat, FrameworkExitReason.RISK_HALT.value, f"{m_h.value} {halt_drawdown*100:.0f}%子账户回撤强平停机")
                        open_legs[k_all] = []
                        pending_entries[k_all] = None
                global_eq_now = _global_equity_base()
            elif not risk_halted and dd_now >= halt_drawdown:
                risk_halted = True
                risk_halt_time = str(ts)
                # Flatten ALL open positions immediately with exit_reason = RISK_HALT
                for k_all, legs_all in open_legs.items():
                    if not legs_all:
                        continue
                    px_flat = last_close_price.get(k_all, legs_all[0].entry_price)
                    for lg in list(legs_all):
                        _close_leg(k_all, lg, ts, px_flat, FrameworkExitReason.RISK_HALT.value, f"{halt_drawdown*100:.0f}%极限回撤强平停机")
                    open_legs[k_all] = []
                    pending_entries[k_all] = None
                global_eq_now = _global_equity_base()

            # Count only completed market bars after the loss, never symbols or calendar days.
            for market in {key[0] for key in step_keys}:
                benchmark = (market, self.config.markets[market].benchmark)
                if cooldown[market] and lock_started[market] < ts and (benchmark not in prepared or benchmark in step_keys):
                    cooldown[market] -= 1

            # --- PHASE D: Bar Close Lifecycle Management & New Signal Detection ---
            if not risk_halted:
                for key in step_keys:
                    if market_halted.get(key[0]):
                        continue
                    p = prepared[key]
                    i = p["ts_to_idx"][ts]
                    if not open_legs[key] and p["possible"] is not None and not p["possible"][i]:
                        continue
                    bar = p["exec_df"].iloc[i]
                    ind = p["ind_df"].iloc[i]
                    high_px = float(bar["high"])
                    low_px = float(bar["low"])
                    close_px = float(bar["close"])
                    if fw.tony_canonical_mode:
                        trend_ma = p["ind_df"]["tony_trend_ma"].iloc[i]
                        t_state = TonyCanonicalStrategy.trend_state(
                            close_v=close_px,
                            trend_ma_v=float(trend_ma) if pd.notna(trend_ma) else np.nan,
                            atr_v=float(ind["atr14"]) if pd.notna(ind["atr14"]) else 0.0,
                            ma_crosses_10=int(ind.get("tony_ma_crosses_10", 0)),
                            max_crosses_10=fw.tony_ma_max_crosses_10,
                            deadzone_atr=fw.tony_ma_deadzone_atr,
                        )
                        dir_state = (
                            DirectionState.LONG_ONLY.value
                            if t_state == "TREND_LONG"
                            else DirectionState.SHORT_ONLY.value
                            if t_state == "TREND_SHORT"
                            else DirectionState.NO_TRADE.value
                        )
                        exit_ma_val = float(trend_ma) if pd.notna(trend_ma) else np.nan
                    else:
                        dir_state = str(p["aligned"]["direction_state"].iloc[i])
                        if fw.use_daily_exit_for_intraday and p["timeframe"] != Timeframe.D1:
                            exit_close_px = float(p["aligned"]["daily_close"].iloc[i]) if pd.notna(p["aligned"]["daily_close"].iloc[i]) else close_px
                            exit_ma_val = float(p["aligned"]["daily_exit_ma"].iloc[i]) if pd.notna(p["aligned"]["daily_exit_ma"].iloc[i]) else np.nan
                        else:
                            exit_close_px = close_px
                            exit_ma_val = float(ind["ma20"]) if pd.notna(ind["ma20"]) else np.nan
                    m, sym = key
                    mc = self.config.markets[m]

                    legs = open_legs[key]
                    if legs:
                        # Update each leg on bar close
                        for lg in legs:
                            lg.bars_held += 1
                            if lg.direction == Direction.LONG:
                                lg.peak_favorable_price = max(lg.peak_favorable_price, high_px)
                            else:
                                lg.peak_favorable_price = min(lg.peak_favorable_price, low_px) if lg.peak_favorable_price > 0 else low_px
                            r_dist = max(abs(lg.entry_price - lg.initial_stop), 1e-9)
                            favorable_r = (
                                (high_px - lg.entry_price) / r_dist
                                if lg.direction == Direction.LONG
                                else (lg.entry_price - low_px) / r_dist
                            )
                            eff_be_r = fw.breakeven_trigger_r_for(m)
                            if favorable_r >= eff_be_r:
                                lg.reached_1r = True
                                if not lg.breakeven_activated:
                                    # Move stop to breakeven (optionally covering round-trip fees, slippage & accrued funding; never widen!)
                                    be_buf = 0.0
                                    if fw.breakeven_include_cost_buffer:
                                        slip_r = mc.slippage_bps / 10000.0
                                        unit_fund = max(0.0, lg.funding_or_borrow_cost) / max(lg.quantity * lg.contract_multiplier, 1e-9)
                                        be_buf = (
                                            lg.entry_price
                                            * (2.0 * mc.commission_rate + mc.stamp_duty_sell_rate + 2.0 * slip_r)
                                            * fw.breakeven_cost_buffer_mult
                                            + unit_fund
                                        )
                                    if lg.direction == Direction.LONG:
                                        be_px = lg.entry_price + be_buf
                                        if be_px > lg.current_stop:
                                            lg.current_stop = be_px
                                            lg.breakeven_activated = True
                                    elif lg.direction == Direction.SHORT:
                                        be_px = lg.entry_price - be_buf
                                        if be_px < lg.current_stop:
                                            lg.current_stop = be_px
                                            lg.breakeven_activated = True

                            # Check direction flip
                            expected_dir = DirectionState.LONG_ONLY.value if lg.direction == Direction.LONG else DirectionState.SHORT_ONLY.value
                            if dir_state != expected_dir:
                                lg.direction_ever_flipped = True
                                lg.pending_exit_reason = FrameworkExitReason.PREMISE_INVALIDATED.value
                                continue

                            # Check signal bar break (Sec. 9.3)
                            if lg.direction == Direction.LONG and close_px < lg.signal_bar_low:
                                lg.pending_exit_reason = FrameworkExitReason.PREMISE_INVALIDATED.value
                                continue
                            if lg.direction == Direction.SHORT and close_px > lg.signal_bar_high:
                                lg.pending_exit_reason = FrameworkExitReason.PREMISE_INVALIDATED.value
                                continue

                            # Check 10-bar Time Stop (Sec. 9.3: 10 consecutive bars without +1R; optional toggle)
                            if fw.enable_time_stop and lg.bars_held >= fw.time_stop_bars and not lg.reached_1r:
                                lg.pending_exit_reason = FrameworkExitReason.TIME_STOP.value
                                continue

                            # Check Trend MA Close Trailing Exit (uses consistent tony_trend_ma in canonical mode!)
                            if fw.exit_mode_for(m) == "MA20_TRAILING" and not np.isnan(exit_ma_val):
                                trail_px = close_px if fw.tony_canonical_mode else exit_close_px
                                if lg.direction == Direction.LONG and trail_px < exit_ma_val:
                                    lg.pending_exit_reason = (
                                        FrameworkExitReason.TAKE_PROFIT.value if close_px > lg.entry_price else FrameworkExitReason.PREMISE_INVALIDATED.value
                                    )
                                    continue
                                if lg.direction == Direction.SHORT and trail_px > exit_ma_val:
                                    lg.pending_exit_reason = (
                                        FrameworkExitReason.TAKE_PROFIT.value if close_px < lg.entry_price else FrameworkExitReason.PREMISE_INVALIDATED.value
                                    )
                                    continue

                        # Check Pyramiding Add-on (supports optional per-market max_adds & ratios via fw.pyramiding_rules_for)
                        current_adds = adds_done.get(key, 0) if fw.pyramid_count_full_cycle else len(legs) - 1
                        eff_max_adds, eff_pyr_ratios = fw.pyramiding_rules_for(m)
                        if fw.enable_pyramiding and current_adds < eff_max_adds and len(legs) >= 1:
                            init_leg = legs[0]
                            last_leg = legs[-1]
                            init_r_dist = max(abs(init_leg.entry_price - init_leg.initial_stop), 1e-9)
                            cur_init_r = (
                                (close_px - init_leg.entry_price) / init_r_dist
                                if init_leg.direction == Direction.LONG
                                else (init_leg.entry_price - close_px) / init_r_dist
                            )
                            req_r = (
                                fw.pyramid_trigger_r_steps[current_adds]
                                if current_adds < len(fw.pyramid_trigger_r_steps)
                                else float(current_adds + 1)
                            )
                            qty_ratio = (
                                float(eff_pyr_ratios[current_adds])
                                if current_adds < len(eff_pyr_ratios)
                                else (0.5 ** (current_adds + 1))
                            )
                            all_healthy = all(not x.direction_ever_flipped and x.pending_exit_reason is None for x in legs)
                            v_reg_now = str(p["aligned"]["volatility_regime"].iloc[i])
                            global_eq_now_chk = _global_equity_base()
                            if independent:
                                risk_avail = _current_market_risk_base(m) < _market_equity_ccy(m) * self.config.fx_to_base(mc.currency) * fw.max_portfolio_risk_pct
                            else:
                                risk_avail = _current_portfolio_risk_base() < global_eq_now_chk * fw.max_portfolio_risk_pct
                            if can_add_on(
                                entry_price=init_leg.entry_price,
                                mark_price=close_px,
                                direction=init_leg.direction.value,
                                current_r=cur_init_r,
                                min_required_r=req_r,
                                stop_is_breakeven=(True if not fw.pyramid_requires_breakeven else bool(init_leg.reached_1r and init_leg.breakeven_activated)),
                                direction_is_valid=all_healthy,
                                structure_confirmed=not init_leg.is_addon,
                                portfolio_risk_available=risk_avail,
                                volatility_allowed=(v_reg_now != "HIGH_VOL"),
                            ):
                                if fw.enable_tony_pyramid:
                                    sig = detect_tony_pyramid_signal(
                                        i=i,
                                        market=m,
                                        symbol=sym,
                                        timeframe=p["timeframe"],
                                        direction=init_leg.direction,
                                        add_index=current_adds,
                                        prev_entry_price=last_leg.entry_price,
                                        peak_since_prev=last_leg.peak_favorable_price,
                                        exec_df=p["exec_df"],
                                        ind_df=p["ind_df"],
                                        aligned_dir_df=p["aligned"],
                                        fw=fw,
                                    )
                                else:
                                    sig = detect_framework_signals_at_bar(
                                        i, m, sym, p["timeframe"], mc.allow_short, p["exec_df"], p["ind_df"], p["aligned"], fw
                                    )
                                if sig is not None and sig.direction == init_leg.direction:
                                    # Compute recent structural Higher Low / Lower High for synced stop lift
                                    win_df = p["exec_df"].iloc[max(0, i - 8) : i + 1]
                                    struct_stop = (
                                        float(win_df["low"].min()) - 0.20 * sig.signal_atr
                                        if init_leg.direction == Direction.LONG
                                        else float(win_df["high"].max()) + 0.20 * sig.signal_atr
                                    )
                                    # Decreasing risk & strict decreasing qty cap relative to initial leg
                                    add_risk = fw.initial_risk_pct_for(m) * qty_ratio
                                    pending_entries[key] = _PendingEntry(
                                        signal=sig,
                                        is_addon=True,
                                        risk_pct=add_risk,
                                        add_step=current_adds + 1,
                                        max_qty_cap=init_leg.quantity * qty_ratio,
                                        structural_stop_ref=struct_stop,
                                    )
                    elif not cooldown[m] and bool(bar.get("entry_eligible", True)):
                        # FLAT -> look for new initial signal (Sec. 7 & 8)
                        if (
                            m == Market.A_SHARE
                            and not fw.tony_canonical_mode
                            and fw.enable_a_share_benchmark_gate
                            and a_bench_state.get(ts.normalize()) != DirectionState.LONG_ONLY.value
                        ):
                            continue
                        sig = detect_framework_signals_at_bar(
                            i, m, sym, p["timeframe"], mc.allow_short, p["exec_df"], p["ind_df"], p["aligned"], fw
                        )
                        if sig is not None:
                            if m == Market.A_SHARE and not fw.tony_canonical_mode and fw.enable_a_share_strength_ranking:
                                s_score, rs60_pct, turn_yi = compute_a_share_strength(
                                    p["exec_df"], i, a_bench_ret60.get(ts.normalize(), 0.0)
                                )
                                sig = replace(sig, strength_score=s_score, rs60_pct=rs60_pct, turnover_yi=turn_yi)
                            pending_entries[key] = _PendingEntry(
                                signal=sig,
                                is_addon=False,
                                risk_pct=fw.initial_risk_pct_for(m),
                            )

            # Record daily snapshot (latest timestamp of each calendar day overwrites)
            day_key = ts.normalize()
            open_risk_pct = (_current_portfolio_risk_base() / max(global_eq_now, 1e-9)) * 100.0
            gross = dict.fromkeys(active_markets, 0.0)
            net = dict.fromkeys(active_markets, 0.0)
            counts = dict.fromkeys(active_markets, 0)
            for key, legs in open_legs.items():
                if legs:
                    counts[key[0]] += 1
                for lg in legs:
                    notional = abs(last_close_price[key] * lg.quantity * lg.contract_multiplier)
                    gross[key[0]] += notional
                    net[key[0]] += notional if lg.direction == Direction.LONG else -notional
            gross_base = sum(gross[m] * self.config.fx_to_base(self.config.markets[m].currency) for m in active_markets)
            net_base = sum(net[m] * self.config.fx_to_base(self.config.markets[m].currency) for m in active_markets)
            daily_global_rows[day_key] = {
                "gross_leverage": gross_base / max(global_eq_now, 1e-9),
                "net_leverage": net_base / max(global_eq_now, 1e-9),
                "open_symbols": sum(counts.values()),
                "total_wealth": round(global_eq_now, 2),
                "active_equity": round(global_eq_now, 2),
                "vault_balance": 0.0,
                "open_risk_pct": round(open_risk_pct, 3),
                "drawdown_pct": round(-dd_now * 100.0, 2),
            }
            for m in active_markets:
                m_eq = _market_equity_ccy(m)
                daily_market_rows[m][day_key] = {
                    "total_wealth": round(m_eq, 2), "open_symbols": counts[m],
                    "gross_leverage": gross[m] / max(m_eq, 1e-9), "net_leverage": net[m] / max(m_eq, 1e-9),
                }

        # Build curves & summaries
        eq_df = pd.DataFrame.from_dict(daily_global_rows, orient="index").sort_index()
        m_curves = {m: pd.DataFrame.from_dict(rows, orient="index").sort_index() for m, rows in daily_market_rows.items() if rows}

        # Correlation matrix across markets
        ret_cols: dict[str, pd.Series] = {}
        for m, mc_df in m_curves.items():
            if len(mc_df) > 10:
                ret_cols[m.value] = mc_df["total_wealth"].pct_change().fillna(0.0)
        corr_df = pd.DataFrame(ret_cols).corr().round(3) if len(ret_cols) >= 2 else pd.DataFrame()

        global_summary = self._compute_summary(
            scope="GLOBAL",
            currency=self.config.system.base_currency,
            init_cap=init_global_base,
            eq_series=eq_df["total_wealth"],
            trades=trades,
            convert_to_base=True,
            rejected_gap_entries=rejected_gap_entries,
            risk_halt_triggered=(risk_halted or any(market_halted.values())),
        )

        # Reconcile the terminal NAV independently of the cash and margin ledger.
        # Open legs include paid entry fees and accrued funding, no hypothetical exit fee.
        def attribute(summary, market=None):
            legs = [leg for (m, _), rows in open_legs.items() if market is None or market == m for leg in rows]
            closed = sum(t.realized_pnl * (self.config.fx_to_base(t.currency) if market is None else 1)
                         for t in trades if market is None or t.asset_class == market.value)
            marked = sum((leg.unrealized_pnl(last_close_price[key]) - leg.entry_fee - leg.funding_or_borrow_cost)
                         * (self.config.fx_to_base(leg.currency) if market is None else 1)
                         for key, rows in open_legs.items() if market is None or key[0] == market for leg in rows)
            # CSV records use four decimals in the market currency.
            tolerance = 0.02 + sum(0.00005 * self.config.fx_to_base(t.currency) for t in trades)
            if abs(summary.initial_capital + closed + marked - summary.final_equity) > tolerance:
                raise ValueError(f"{summary.scope} 期末权益与持仓、成交记录不符")
            summary.closed_net_pnl=round(closed,2)
            summary.open_net_pnl=round(marked,2)
            summary.open_legs=len(legs)

        attribute(global_summary)
        global_summary.max_effective_leverage = round(float(eq_df.gross_leverage.max()), 3)
        market_summaries: dict[Market, FrameworkSummary] = {}
        for m in active_markets:
            m_trades = [t for t in trades if t.asset_class == m.value]
            market_summaries[m] = self._compute_summary(
                scope=m.value,
                currency=self.config.markets[m].currency,
                init_cap=market_init[m],
                eq_series=m_curves[m]["total_wealth"] if m in m_curves else pd.Series(dtype=float),
                trades=m_trades,
                convert_to_base=False,
                rejected_gap_entries=0,
                risk_halt_triggered=(risk_halted or any(market_halted.values())),
            )

            attribute(market_summaries[m],m)
            market_summaries[m].max_effective_leverage = round(float(m_curves[m].gross_leverage.max()), 3)

        grouped = self._build_grouped_stats(trades)
        return FrameworkBacktestResult(
            rule_version=fw.rule_version,
            exit_mode=fw.exit_mode,
            global_summary=global_summary,
            market_summaries=market_summaries,
            grouped_stats=grouped,
            trades=trades,
            equity_curve=eq_df,
            market_curves=m_curves,
            correlation_matrix=corr_df,
            rejected_gap_entries=rejected_gap_entries,
            risk_halt_triggered=(risk_halted or any(market_halted.values())),
            risk_halt_time=risk_halt_time,
            margin_stress=[asdict(s) for s in probe.scenarios] if probe else [],
        )

    def _compute_summary(
        self,
        scope: str,
        currency: str,
        init_cap: float,
        eq_series: pd.Series,
        trades: list[StandardTradeLog],
        convert_to_base: bool,
        rejected_gap_entries: int,
        risk_halt_triggered: bool,
    ) -> FrameworkSummary:
        if eq_series.empty or init_cap <= 0:
            return self._empty_summary(scope, currency, init_cap)

        final_eq = float(eq_series.iloc[-1])
        total_ret = (final_eq / init_cap - 1.0) * 100.0
        span_days = max(1, (eq_series.index[-1] - eq_series.index[0]).days)
        years = max(span_days / 365.25, 0.1)
        cagr = ((max(final_eq, 1.0) / init_cap) ** (1.0 / years) - 1.0) * 100.0

        peak = eq_series.cummax()
        dd = (eq_series - peak) / peak.replace(0, np.nan)
        max_dd = float(dd.min()) * 100.0 if not dd.empty else 0.0
        calmar = cagr / abs(max_dd) if max_dd < -1e-6 else 0.0

        rets = eq_series.pct_change().dropna()
        periods_per_year = 365.25 if len(rets) / span_days > 0.9 else 252
        sharpe = float((rets.mean() / rets.std()) * np.sqrt(periods_per_year)) if len(rets) > 2 and rets.std() > 1e-12 else 0.0

        def _fx(t: StandardTradeLog) -> float:
            return self.config.fx_to_base(t.currency) if convert_to_base else 1.0

        pnls = [t.realized_pnl * _fx(t) for t in trades]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p <= 0]
        win_rate = (len(wins) / len(pnls) * 100.0) if pnls else 0.0
        avg_win = float(np.mean(wins)) if wins else 0.0
        avg_loss = float(np.mean(losses)) if losses else 0.0
        payoff = (avg_win / abs(avg_loss)) if avg_loss < -1e-9 else 0.0
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        pf = gross_profit / gross_loss if gross_loss > 1e-9 else (99.0 if gross_profit > 0 else 0.0)
        exp_r = float(np.mean([t.r_multiple for t in trades])) if trades else 0.0

        # Max consecutive losses
        max_consec = 0
        cur_consec = 0
        for p in pnls:
            if p <= 0:
                cur_consec += 1
                max_consec = max(max_consec, cur_consec)
            else:
                cur_consec = 0

        avg_hold_days = float(np.mean([t.holding_days for t in trades])) if trades else 0.0
        total_notional = sum(t.notional_usd_or_cny * _fx(t) for t in trades)
        turnover = total_notional / max(init_cap, 1.0)
        total_costs = sum((t.fees + t.funding_or_borrow_cost + t.slippage) * _fx(t) for t in trades)
        cost_pct_gp = (total_costs / gross_profit * 100.0) if gross_profit > 1e-9 else 0.0

        long_pnl = sum(t.realized_pnl * _fx(t) for t in trades if t.direction == "LONG")
        short_pnl = sum(t.realized_pnl * _fx(t) for t in trades if t.direction == "SHORT")

        exit_counts: dict[str, int] = {}
        for t in trades:
            exit_counts[t.exit_reason] = exit_counts.get(t.exit_reason, 0) + 1

        # Sec. 7.2 6-category trend-following diagnostics
        loss_rs = [t.r_multiple for t in trades if t.r_multiple < 0]
        avg_loss_r = float(np.mean(loss_rs)) if loss_rs else 0.0
        top5_pnl = sum(sorted(pnls, reverse=True)[:5]) if pnls else 0.0
        ex_top5_ret = ((sum(pnls) - top5_pnl) / max(init_cap, 1.0)) * 100.0
        r3_cnt = sum(1 for t in trades if t.r_multiple >= 3.0)
        r5_cnt = sum(1 for t in trades if t.r_multiple >= 5.0)
        r10_cnt = sum(1 for t in trades if t.r_multiple >= 10.0)
        addon_trades = [t for t in trades if t.add_on_flag]
        addon_net = sum(t.realized_pnl * _fx(t) for t in addon_trades)
        max_eff_lev = max(
            (
                (t.notional_usd_or_cny * self.config.fx_to_base(t.currency)) / max(t.equity_before, 1.0)
                for t in trades
            ),
            default=0.0,
        )


        return FrameworkSummary(
            scope=scope,
            currency=currency,
            initial_capital=round(init_cap, 2),
            final_equity=round(final_eq, 2),
            total_return_pct=round(total_ret, 2),
            cagr_pct=round(cagr, 2),
            max_drawdown_pct=round(max_dd, 2),
            calmar_ratio=round(calmar, 3),
            sharpe_ratio=round(sharpe, 3),
            trade_count=len(trades),
            win_rate_pct=round(win_rate, 2),
            avg_win=round(avg_win, 2),
            avg_loss=round(avg_loss, 2),
            payoff_ratio=round(payoff, 2),
            profit_factor=round(pf, 2),
            expectancy_r=round(exp_r, 3),
            max_consecutive_losses=max_consec,
            avg_holding_days=round(avg_hold_days, 1),
            turnover_ratio=round(turnover, 2),
            total_costs=round(total_costs, 2),
            cost_pct_of_gross_profit=round(cost_pct_gp, 2),
            long_pnl=round(long_pnl, 2),
            short_pnl=round(short_pnl, 2),
            rejected_gap_entries=rejected_gap_entries,
            risk_halt_triggered=risk_halt_triggered,
            exit_reason_counts=exit_counts,
            avg_loss_r=round(avg_loss_r, 3),
            ex_top5_return_pct=round(ex_top5_ret, 2),
            r3_plus_count=r3_cnt,
            r5_plus_count=r5_cnt,
            r10_plus_count=r10_cnt,
            addon_trade_count=len(addon_trades),
            addon_net_pnl=round(addon_net, 2),
            max_single_leg_leverage=round(max_eff_lev, 3),
        )

    def _build_grouped_stats(self, trades: list[StandardTradeLog]) -> list[dict[str, Any]]:
        """Grouped performance attribution across markets, directions, pyramid legs, regimes, and volatility."""
        btc_tf = self.fw.execution_timeframes.get("BTC", "1D")
        cm_tf = self.fw.execution_timeframes.get("COMMODITY", "1D")
        groups: list[tuple[str, list[StandardTradeLog]]] = [
            ("美股合约 · 多头 (US LONG)", [t for t in trades if t.asset_class == "US_STOCK" and t.direction == "LONG"]),
            ("美股合约 · 空头 (US SHORT)", [t for t in trades if t.asset_class == "US_STOCK" and t.direction == "SHORT"]),
            (f"大宗商品合约 · 多头 ({cm_tf} LONG)", [t for t in trades if t.asset_class == "COMMODITY" and t.direction == "LONG"]),
            (f"大宗商品合约 · 空头 ({cm_tf} SHORT)", [t for t in trades if t.asset_class == "COMMODITY" and t.direction == "SHORT"]),
            (f"BTC合约 · 多头 ({btc_tf} LONG)", [t for t in trades if t.asset_class == "BTC" and t.direction == "LONG"]),
            (f"BTC合约 · 空头 ({btc_tf} SHORT)", [t for t in trades if t.asset_class == "BTC" and t.direction == "SHORT"]),
            ("A股 · 多头 (CN LONG)", [t for t in trades if t.asset_class == "A_SHARE" and t.direction == "LONG"]),
            (f"阶段 · ①首仓突破 ({self.fw.initial_risk_pct * 100:.2f}%)", [t for t in trades if not t.add_on_flag]),
            (f"阶段 · ②③Tony 4:2:1滚仓 ({self.fw.addon_risk_pct * 100:.2f}%)", [t for t in trades if t.add_on_flag]),
            ("市场状态 · 牛市 (BULL)", [t for t in trades if t.market_regime == "BULL"]),
            ("市场状态 · 熊市 (BEAR)", [t for t in trades if t.market_regime == "BEAR"]),
            ("波动率 · 高波动 (HIGH_VOL)", [t for t in trades if t.volatility_regime == "HIGH_VOL"]),
            ("波动率 · 低波动 (LOW_VOL)", [t for t in trades if t.volatility_regime == "LOW_VOL"]),
        ]

        rows: list[dict[str, Any]] = []
        for label, subset in groups:
            if not subset:
                rows.append(
                    {
                        "group": label,
                        "trades": 0,
                        "win_rate_pct": 0.0,
                        "avg_r": 0.0,
                        "payoff_ratio": 0.0,
                        "profit_factor": 0.0,
                        "net_pnl_cny": 0.0,
                        "avg_hold_days": 0.0,
                    }
                )
                continue
            pnls = [t.realized_pnl * self.config.fx_to_base(t.currency) for t in subset]
            wins = [p for p in pnls if p > 0]
            losses = [p for p in pnls if p <= 0]
            wr = len(wins) / len(pnls) * 100.0
            avg_w = float(np.mean(wins)) if wins else 0.0
            avg_l = float(np.mean(losses)) if losses else 0.0
            payoff = avg_w / abs(avg_l) if avg_l < -1e-9 else 0.0
            gp = sum(wins)
            gl = abs(sum(losses))
            pf = gp / gl if gl > 1e-9 else (99.0 if gp > 0 else 0.0)
            rows.append(
                {
                    "group": label,
                    "trades": len(subset),
                    "win_rate_pct": round(wr, 2),
                    "avg_r": round(float(np.mean([t.r_multiple for t in subset])), 3),
                    "payoff_ratio": round(payoff, 2),
                    "profit_factor": round(pf, 2),
                    "net_pnl_cny": round(sum(pnls), 2),
                    "avg_hold_days": round(float(np.mean([t.holding_days for t in subset])), 1),
                }
            )
        return rows

    @staticmethod
    def _empty_summary(scope: str, currency: str, init_cap: float) -> FrameworkSummary:
        return FrameworkSummary(
            scope=scope,
            currency=currency,
            initial_capital=round(init_cap, 2),
            final_equity=round(init_cap, 2),
            total_return_pct=0.0,
            cagr_pct=0.0,
            max_drawdown_pct=0.0,
            calmar_ratio=0.0,
            sharpe_ratio=0.0,
            trade_count=0,
            win_rate_pct=0.0,
            avg_win=0.0,
            avg_loss=0.0,
            payoff_ratio=0.0,
            profit_factor=0.0,
            expectancy_r=0.0,
            max_consecutive_losses=0,
            avg_holding_days=0.0,
            turnover_ratio=0.0,
            total_costs=0.0,
            cost_pct_of_gross_profit=0.0,
            long_pnl=0.0,
            short_pnl=0.0,
            rejected_gap_entries=0,
            risk_halt_triggered=False,
        )
