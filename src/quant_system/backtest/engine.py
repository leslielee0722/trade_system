"""Event-driven multi-market backtesting engine with isolated sub-accounts & unified portfolio roll-up."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

# Ensure strategies are imported & registered
import quant_system.strategies  # noqa: F401
from quant_system.backtest.market_rules import (
    apply_slippage,
    compute_daily_carry_cost,
    compute_trade_fee,
    is_limit_locked,
)
from quant_system.backtest.metrics import BacktestSummary, MarketBacktestResult, compute_metrics
from quant_system.core.config import AppConfig
from quant_system.core.models import (
    Direction,
    ExitReason,
    Market,
    Position,
    PositionStage,
    RegimeState,
    ReviewSnapshot,
    Signal,
    TradeRecord,
    Tranche,
)
from quant_system.core.registry import strategy_registry
from quant_system.indicators.core import atr, kama, relative_strength
from quant_system.indicators.patterns import detect_climax_acceleration
from quant_system.regime.market_regime import MarketRegimeEngine
from quant_system.risk.guardrails import RiskGuardrails
from quant_system.risk.lifecycle import PositionLifecycleManager
from quant_system.risk.sizer import VolatilityPositionSizer
from quant_system.risk.vault import ProfitVault
from quant_system.scoring.conviction import ConvictionScorer
from quant_system.strategies.addons import AddonTriggerEngine


@dataclass
class PortfolioBacktestResult:
    market_results: dict[Market, MarketBacktestResult]
    global_summary: BacktestSummary
    global_equity_curve: pd.DataFrame
    correlation_matrix: pd.DataFrame


class MarketBacktester:
    """Runs an isolated single-market sub-account simulation with realistic frictions and full guardrails."""

    def __init__(self, config: AppConfig, market: Market) -> None:
        self.config = config
        self.market = market
        self.market_cfg = config.markets[market]
        self.regime_engine = MarketRegimeEngine(config.regime)
        self.scorer = ConvictionScorer(config.scoring)
        self.sizer = VolatilityPositionSizer(config.risk, config.scoring)
        self.lifecycle = PositionLifecycleManager(config.risk)
        self.addon_engine = AddonTriggerEngine()

    def run(
        self,
        ohlcv_map: dict[str, pd.DataFrame],
        benchmark_df: pd.DataFrame,
        macro_df: pd.DataFrame | None = None,
        enabled_strategies: list[str] | None = None,
        eval_start: str | pd.Timestamp | None = None,
    ) -> MarketBacktestResult:
        if enabled_strategies is not None:
            strat_names = enabled_strategies
        elif self.market_cfg.enabled_strategies is not None:
            strat_names = self.market_cfg.enabled_strategies
        else:
            strat_names = self.config.strategies.enabled_list
        strategies = [
            strategy_registry.create(name, params=self.config.strategies.params.get(name, {}))
            for name in strat_names
        ]

        # 1. Precompute regime state series on market benchmark
        regime_series = self.regime_engine.compute_series(
            market=self.market,
            benchmark_df=benchmark_df,
            macro_df=macro_df,
            policy_stance=self.market_cfg.policy_switch,
        )

        # 2. Precompute per-symbol indicators, addon triggers, and strategy signals
        sym_aux: dict[str, pd.DataFrame] = {}
        sym_addons: dict[str, pd.DataFrame] = {}
        sym_signals: dict[str, dict[pd.Timestamp, list[Signal]]] = {}
        sym_index_pos: dict[str, dict[pd.Timestamp, int]] = {}

        for sym, df in ohlcv_map.items():
            if df.empty or len(df) < 60:
                continue
            aux = pd.DataFrame(index=df.index)
            aux["atr"] = atr(df, 14)
            aux["kama"] = kama(df["close"], er_period=10, fast_sc=2, slow_sc=30)
            aux["rs"] = relative_strength(df["close"], benchmark_df["close"], lookback=60)
            climax = detect_climax_acceleration(
                df,
                deviation_ma20_pct=self.config.risk.climax_deviation_ma20_pct,
                roc_atr_mult=self.config.risk.climax_roc_atr_mult,
            )
            aux["climax_up"] = climax["climax_up"]
            aux["climax_down"] = climax["climax_down"]
            sym_aux[sym] = aux
            sym_addons[sym] = self.addon_engine.prepare(df)
            sym_index_pos[sym] = {ts: idx for idx, ts in enumerate(df.index)}

            sig_by_ts: dict[pd.Timestamp, list[Signal]] = {}
            for strat in strategies:
                prepared = strat.prepare(df)
                generated = strat.generate_signals(self.market, sym, df, prepared)
                for ts, sig in generated.items():
                    sig_by_ts.setdefault(ts, []).append(sig)
            sym_signals[sym] = sig_by_ts

        # Build unified trading calendar for this market
        all_dates = sorted(set(benchmark_df.index).union(*(df.index for df in ohlcv_map.values() if not df.empty)))
        if eval_start is not None:
            eval_ts = pd.Timestamp(eval_start)
            all_dates = [d for d in all_dates if d >= eval_ts]
        if not all_dates:
            empty_curve = pd.DataFrame(columns=["active_equity", "vault_balance", "total_wealth", "open_positions", "exposure_notional", "regime"])
            summary = compute_metrics(self.market.value, self.market_cfg.currency, self.market_cfg.initial_capital, empty_curve, [])
            return MarketBacktestResult(self.market, summary, empty_curve, [], [])

        # Account state
        initial_cap = self.market_cfg.initial_capital
        free_cash = initial_cap
        positions: dict[str, Position] = {}
        trades: list[TradeRecord] = []
        reviews: list[ReviewSnapshot] = []
        guardrails = RiskGuardrails(self.config.risk)
        vault = ProfitVault(self.config.risk, initial_capital=initial_cap)
        last_close_map: dict[str, float] = {}
        trade_seq = 0
        equity_rows: list[dict[str, Any]] = []

        # Helper to calculate current mark-to-market active equity
        def current_active_equity() -> float:
            pos_val = 0.0
            for sym, p in positions.items():
                px = last_close_map.get(sym, p.avg_entry_price)
                pos_val += p.margin_used + p.unrealized_pnl(px)
            return free_cash + pos_val

        last_regime: RegimeState | None = None

        for ts in all_dates:
            guardrails.on_new_bar()
            if ts in regime_series:
                last_regime = regime_series[ts]
            if last_regime is None:
                continue

            # Update latest known close for each symbol present today
            for sym, df in ohlcv_map.items():
                if ts in sym_index_pos.get(sym, {}):
                    idx = sym_index_pos[sym][ts]
                    last_close_map[sym] = float(df["close"].iloc[idx])

            # --- Step A: Manage existing open positions ---
            closed_syms: list[str] = []
            for sym, pos in list(positions.items()):
                if ts not in sym_index_pos.get(sym, {}):
                    continue
                df = ohlcv_map[sym]
                idx = sym_index_pos[sym][ts]
                row = df.iloc[idx]
                aux_row = sym_aux[sym].iloc[idx]
                prev_close = float(df["close"].iloc[idx - 1]) if idx > 0 else float(row["open"])

                # Accrue daily carry cost (margin interest / BTC funding)
                carry = compute_daily_carry_cost(pos, float(row["close"]), self.market_cfg)
                pos.funding_paid += carry
                free_cash -= carry

                # T+1 and A-share limit-down check
                same_day = ts.date() == pos.entry_time.date()
                can_sell_today = not (self.market_cfg.t_plus_one and same_day)
                exit_side = "SELL" if pos.direction == Direction.LONG else "BUY"
                if can_sell_today and is_limit_locked(
                    float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]), prev_close, self.market_cfg, exit_side
                ):
                    can_sell_today = False

                liq_price = self.sizer.estimate_liquidation_price(
                    pos.avg_entry_price, pos.direction, pos.leverage, self.market_cfg.maintenance_margin_rate
                )
                decision = self.lifecycle.evaluate_bar(
                    pos=pos,
                    bar_open=float(row["open"]),
                    bar_high=float(row["high"]),
                    bar_low=float(row["low"]),
                    bar_close=float(row["close"]),
                    cur_atr=float(aux_row["atr"]),
                    cur_kama=float(aux_row["kama"]),
                    climax_up=bool(aux_row["climax_up"]),
                    climax_down=bool(aux_row["climax_down"]),
                    liquidation_price=liq_price,
                    can_sell_today=can_sell_today,
                )

                if decision.action == "PARTIAL_TRIM" and decision.exit_price is not None:
                    trim_qty = pos.quantity * decision.trim_ratio
                    fill_px = apply_slippage(decision.exit_price, exit_side, self.market_cfg.slippage_bps)
                    trim_notional = trim_qty * fill_px
                    fee = compute_trade_fee(trim_notional, exit_side, self.market_cfg)
                    gross = (
                        (fill_px - pos.avg_entry_price) * trim_qty
                        if pos.direction == Direction.LONG
                        else (pos.avg_entry_price - fill_px) * trim_qty
                    )
                    released_margin = pos.margin_used * decision.trim_ratio
                    pos.quantity -= trim_qty
                    pos.margin_used -= released_margin
                    pos.notional = pos.quantity * fill_px
                    pos.realized_pnl += gross
                    pos.fees_paid += fee
                    free_cash += released_margin + gross - fee

                elif decision.action == "EXIT_ALL" and decision.exit_price is not None and decision.exit_reason is not None:
                    fill_px = apply_slippage(decision.exit_price, exit_side, self.market_cfg.slippage_bps)
                    if decision.exit_reason == ExitReason.LIQUIDATION:
                        # Liquidation wipes out position margin
                        gross = -pos.margin_used
                        fee = compute_trade_fee(pos.quantity * fill_px, exit_side, self.market_cfg)
                    else:
                        gross = (
                            (fill_px - pos.avg_entry_price) * pos.quantity
                            if pos.direction == Direction.LONG
                            else (pos.avg_entry_price - fill_px) * pos.quantity
                        )
                        fee = compute_trade_fee(pos.quantity * fill_px, exit_side, self.market_cfg)

                    total_gross = pos.realized_pnl + gross
                    total_fees = pos.fees_paid + fee
                    total_funding = pos.funding_paid
                    net_pnl = total_gross - total_fees - total_funding
                    free_cash += max(0.0, pos.margin_used + gross - fee)

                    # Compute R-multiple relative to initial planned stop risk
                    init_risk_dollars = max(
                        abs(pos.tranches[0].entry_price - pos.initial_stop_price) * pos.initial_quantity,
                        1e-6,
                    )
                    r_mult = net_pnl / init_risk_dollars
                    peak_margin = max(sum(t.margin_used for t in pos.tranches), 1e-6)
                    peak_lev = float(pos.metadata.get("peak_leverage", pos.leverage))

                    trade_seq += 1
                    tid = f"{self.market.value}-{trade_seq:04d}"
                    tr = TradeRecord(
                        trade_id=tid,
                        market=self.market,
                        symbol=sym,
                        direction=pos.direction,
                        timeframe=pos.timeframe,
                        strategy_name=pos.strategy_name,
                        conviction_tier=pos.conviction.tier,
                        conviction_score=pos.conviction.total,
                        score_breakdown=pos.conviction.breakdown,
                        entry_time=pos.entry_time,
                        exit_time=ts.to_pydatetime(),
                        avg_entry_price=round(pos.avg_entry_price, 4),
                        exit_price=round(fill_px, 4),
                        max_quantity=round(float(pos.metadata.get("max_quantity", pos.initial_quantity)), 6),
                        peak_leverage=round(peak_lev, 2),
                        adds_count=pos.adds_count,
                        gross_pnl=round(total_gross, 2),
                        fees=round(total_fees, 2),
                        funding_and_interest=round(total_funding, 2),
                        net_pnl=round(net_pnl, 2),
                        return_on_margin=round(net_pnl / peak_margin * 100.0, 2),
                        r_multiple=round(r_mult, 3),
                        bars_held=pos.bars_held,
                        exit_reason=decision.exit_reason,
                        notes=decision.note,
                    )
                    trades.append(tr)
                    guardrails.record_trade_outcome(net_pnl)

                    # Save compact review snapshot (比特皇复盘心法)
                    ctx_slice = df.iloc[max(0, idx - 10) : idx + 1][["open", "high", "low", "close", "volume"]]
                    reviews.append(
                        ReviewSnapshot(
                            trade_id=tid,
                            market=self.market,
                            symbol=sym,
                            strategy_name=pos.strategy_name,
                            conviction_tier=pos.conviction.tier,
                            conviction_score=pos.conviction.total,
                            entry_time=pos.entry_time,
                            exit_time=ts.to_pydatetime(),
                            r_multiple=tr.r_multiple,
                            net_pnl=tr.net_pnl,
                            exit_reason=decision.exit_reason,
                            regime_at_entry=str(pos.metadata.get("regime_at_entry", "")),
                            er_at_entry=float(pos.metadata.get("er_at_entry", 0.0)),
                            context_bars=[
                                {"t": str(k.date()), "o": round(float(v["open"]), 4), "h": round(float(v["high"]), 4), "l": round(float(v["low"]), 4), "c": round(float(v["close"]), 4)}
                                for k, v in ctx_slice.iterrows()
                            ],
                            tags=[pos.conviction.tier.value, pos.strategy_name, decision.exit_reason.value],
                        )
                    )
                    closed_syms.append(sym)

            for sym in closed_syms:
                positions.pop(sym, None)

            # Try Tony's "提半留半" profit vault skimming after closes free cash
            if closed_syms:
                skimmed = vault.try_skim(ts.to_pydatetime(), current_active_equity(), free_cash)
                free_cash -= skimmed

            # --- Step B: Pyramiding Add-on Check (HIGH tier floating profit only!) ---
            for sym, pos in list(positions.items()):
                if ts not in sym_index_pos.get(sym, {}):
                    continue
                if pos.stage == PositionStage.CLIMAX_TRIMMED:
                    continue
                if not last_regime.allows_direction(pos.direction, self.market_cfg.allow_short):
                    continue

                df = ohlcv_map[sym]
                idx = sym_index_pos[sym][ts]
                row = df.iloc[idx]
                prev_close = float(df["close"].iloc[idx - 1]) if idx > 0 else float(row["open"])
                entry_side = "BUY" if pos.direction == Direction.LONG else "SELL"
                if is_limit_locked(
                    float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]), prev_close, self.market_cfg, entry_side
                ):
                    continue

                addon_sig = self.addon_engine.check_bar(sym, df, sym_addons[sym], idx, pos.direction)
                if self.config.risk.require_addon_confirmation and addon_sig is None:
                    continue
                add_px_raw = addon_sig.price if addon_sig is not None else float(row["close"])
                add_stop = addon_sig.stop_price if addon_sig is not None else pos.stop_price

                plan = self.sizer.size_pyramiding_add(
                    position=pos,
                    market_cfg=self.market_cfg,
                    add_price=add_px_raw,
                    add_stop_price=add_stop,
                    active_equity=current_active_equity(),
                    free_cash=free_cash,
                    initial_capital=initial_cap,
                )
                if plan.approved:
                    fill_px = apply_slippage(add_px_raw, entry_side, self.market_cfg.slippage_bps)
                    fee = compute_trade_fee(plan.quantity * fill_px, entry_side, self.market_cfg)
                    if plan.margin_required + fee <= free_cash:
                        new_qty = pos.quantity + plan.quantity
                        pos.avg_entry_price = (pos.avg_entry_price * pos.quantity + fill_px * plan.quantity) / new_qty
                        pos.quantity = new_qty
                        pos.margin_used += plan.margin_required
                        pos.notional = pos.quantity * fill_px
                        pos.leverage = pos.notional / max(pos.margin_used, 1e-6)
                        pos.adds_count += 1
                        pos.stage = PositionStage.CONFIRMED
                        pos.fees_paid += fee
                        free_cash -= plan.margin_required + fee
                        pos.metadata["peak_leverage"] = max(float(pos.metadata.get("peak_leverage", 1.0)), pos.leverage)
                        pos.metadata["max_quantity"] = max(float(pos.metadata.get("max_quantity", 0.0)), pos.quantity)
                        pos.tranches.append(
                            Tranche(
                                entry_time=ts.to_pydatetime(),
                                entry_price=fill_px,
                                quantity=plan.quantity,
                                notional=plan.quantity * fill_px,
                                margin_used=plan.margin_required,
                                stop_price=add_stop,
                                is_probe=False,
                                trigger_name=addon_sig.trigger_name if addon_sig else "profit_pyramid",
                            )
                        )
                        # Ratchet combined protective stop upward so add-on stays protected
                        if pos.direction == Direction.LONG and add_stop > pos.stop_price and add_stop < fill_px:
                            pos.stop_price = max(pos.stop_price, min(add_stop, pos.avg_entry_price * 1.002))
                        elif pos.direction == Direction.SHORT and add_stop < pos.stop_price and add_stop > fill_px:
                            pos.stop_price = min(pos.stop_price, max(add_stop, pos.avg_entry_price * 0.998))

            # --- Step C: Scan New Entry Candidates (Ranked by Conviction Score) ---
            max_pos_limit = min(self.config.risk.max_open_positions_per_market, self.market_cfg.max_open_positions)
            if guardrails.can_open_new_position() and len(positions) < max_pos_limit:
                scored_candidates: list[tuple[float, str, Signal, Any]] = []
                for sym, sig_dict in sym_signals.items():
                    if sym in positions or ts not in sig_dict:
                        continue
                    sigs = sig_dict[ts]
                    # Filter strictly by Market Regime Constitution (no chop, no counter-trend, no A-share short)
                    allowed = [s for s in sigs if last_regime.allows_direction(s.direction, self.market_cfg.allow_short)]
                    if not allowed:
                        continue

                    # Pick dominant direction & primary signal with highest pattern quality
                    primary = max(allowed, key=lambda s: s.pattern_quality)
                    same_dir_strats = [s.strategy_name for s in allowed if s.direction == primary.direction]
                    idx = sym_index_pos[sym][ts]
                    rs_val = float(sym_aux[sym]["rs"].iloc[idx])

                    conv = self.scorer.score(
                        primary_signal=primary,
                        regime=last_regime,
                        relative_strength=rs_val,
                        confluence_strategies=same_dir_strats,
                    )
                    scored_candidates.append((conv.total, sym, primary, conv))

                # Highest conviction opportunities get capital priority first!
                scored_candidates.sort(key=lambda x: x[0], reverse=True)

                for _, sym, sig, conv in scored_candidates:
                    if len(positions) >= max_pos_limit:
                        break
                    # Check total portfolio margin exposure cap
                    act_eq = current_active_equity()
                    used_margin = sum(p.margin_used for p in positions.values())
                    if used_margin >= act_eq * self.config.risk.max_total_portfolio_exposure:
                        break

                    df = ohlcv_map[sym]
                    idx = sym_index_pos[sym][ts]
                    row = df.iloc[idx]
                    prev_close = float(df["close"].iloc[idx - 1]) if idx > 0 else float(row["open"])
                    entry_side = "BUY" if sig.direction == Direction.LONG else "SELL"
                    if is_limit_locked(
                        float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]), prev_close, self.market_cfg, entry_side
                    ):
                        continue

                    bar_amp = (float(row["high"]) - float(row["low"])) / max(float(row["close"]), 1e-9)
                    plan = self.sizer.size_initial_entry(
                        market_cfg=self.market_cfg,
                        tier=conv.tier,
                        direction=sig.direction,
                        entry_price=sig.entry_price,
                        stop_price=sig.stop_price,
                        active_equity=act_eq,
                        free_cash=free_cash,
                        initial_capital=initial_cap,
                        regime=last_regime,
                        retry_multiplier=guardrails.retry_size_multiplier(),
                        bar_amplitude_pct=bar_amp,
                    )
                    if not plan.approved:
                        continue

                    fill_px = apply_slippage(sig.entry_price, entry_side, self.market_cfg.slippage_bps)
                    fee = compute_trade_fee(plan.quantity * fill_px, entry_side, self.market_cfg)
                    if plan.margin_required + fee > free_cash:
                        continue

                    free_cash -= plan.margin_required + fee
                    cur_atr = float(sym_aux[sym]["atr"].iloc[idx])
                    pos_id = f"{self.market.value}-{sym}-{ts.strftime('%Y%m%d')}"
                    tranche = Tranche(
                        entry_time=ts.to_pydatetime(),
                        entry_price=fill_px,
                        quantity=plan.quantity,
                        notional=plan.quantity * fill_px,
                        margin_used=plan.margin_required,
                        stop_price=sig.stop_price,
                        is_probe=True,
                        trigger_name=sig.strategy_name,
                    )
                    positions[sym] = Position(
                        position_id=pos_id,
                        market=self.market,
                        symbol=sym,
                        direction=sig.direction,
                        timeframe=sig.timeframe,
                        strategy_name=sig.strategy_name,
                        conviction=conv,
                        stage=PositionStage.PROBE,
                        entry_time=ts.to_pydatetime(),
                        avg_entry_price=fill_px,
                        quantity=plan.quantity,
                        initial_quantity=plan.quantity,
                        notional=plan.quantity * fill_px,
                        margin_used=plan.margin_required,
                        leverage=plan.leverage,
                        stop_price=sig.stop_price,
                        initial_stop_price=sig.stop_price,
                        highest_price=fill_px,
                        lowest_price=fill_px,
                        entry_atr=max(cur_atr, 1e-6),
                        fees_paid=fee,
                        tranches=[tranche],
                        metadata={
                            "peak_leverage": plan.leverage,
                            "max_quantity": plan.quantity,
                            "regime_at_entry": last_regime.regime.value,
                            "er_at_entry": round(last_regime.efficiency_ratio, 3),
                        },
                    )

            # Record daily snapshot
            act_eq = current_active_equity()
            exp_notional = sum(p.quantity * last_close_map.get(s, p.avg_entry_price) for s, p in positions.items())
            equity_rows.append(
                {
                    "timestamp": ts,
                    "active_equity": act_eq,
                    "vault_balance": vault.locked_balance,
                    "total_wealth": act_eq + vault.locked_balance,
                    "open_positions": len(positions),
                    "exposure_notional": exp_notional,
                    "regime": last_regime.regime.value,
                }
            )

        # Force-close any remaining open positions at final bar for clean accounting
        if positions:
            final_ts = all_dates[-1]
            for sym, pos in list(positions.items()):
                px = last_close_map.get(sym, pos.avg_entry_price)
                exit_side = "SELL" if pos.direction == Direction.LONG else "BUY"
                fill_px = apply_slippage(px, exit_side, self.market_cfg.slippage_bps)
                gross = (
                    (fill_px - pos.avg_entry_price) * pos.quantity
                    if pos.direction == Direction.LONG
                    else (pos.avg_entry_price - fill_px) * pos.quantity
                )
                fee = compute_trade_fee(pos.quantity * fill_px, exit_side, self.market_cfg)
                total_gross = pos.realized_pnl + gross
                total_fees = pos.fees_paid + fee
                net_pnl = total_gross - total_fees - pos.funding_paid
                init_risk = max(abs(pos.tranches[0].entry_price - pos.initial_stop_price) * pos.initial_quantity, 1e-6)
                peak_margin = max(sum(t.margin_used for t in pos.tranches), 1e-6)
                trade_seq += 1
                trades.append(
                    TradeRecord(
                        trade_id=f"{self.market.value}-{trade_seq:04d}",
                        market=self.market,
                        symbol=sym,
                        direction=pos.direction,
                        timeframe=pos.timeframe,
                        strategy_name=pos.strategy_name,
                        conviction_tier=pos.conviction.tier,
                        conviction_score=pos.conviction.total,
                        score_breakdown=pos.conviction.breakdown,
                        entry_time=pos.entry_time,
                        exit_time=final_ts.to_pydatetime(),
                        avg_entry_price=round(pos.avg_entry_price, 4),
                        exit_price=round(fill_px, 4),
                        max_quantity=round(float(pos.metadata.get("max_quantity", pos.initial_quantity)), 6),
                        peak_leverage=round(float(pos.metadata.get("peak_leverage", pos.leverage)), 2),
                        adds_count=pos.adds_count,
                        gross_pnl=round(total_gross, 2),
                        fees=round(total_fees, 2),
                        funding_and_interest=round(pos.funding_paid, 2),
                        net_pnl=round(net_pnl, 2),
                        return_on_margin=round(net_pnl / peak_margin * 100.0, 2),
                        r_multiple=round(net_pnl / init_risk, 3),
                        bars_held=pos.bars_held,
                        exit_reason=ExitReason.END_OF_BACKTEST,
                        notes="Marked to market at end of backtest",
                    )
                )

        eq_df = pd.DataFrame(equity_rows).set_index("timestamp")
        periods = 365 if self.market == Market.BTC else 252
        summary = compute_metrics(
            market_label=self.market.value,
            currency=self.market_cfg.currency,
            initial_capital=initial_cap,
            equity_curve=eq_df,
            trades=trades,
            cooldown_triggers=guardrails.cooldown_triggers,
            periods_per_year=periods,
        )
        return MarketBacktestResult(self.market, summary, eq_df, trades, reviews)


class PortfolioBacktester:
    """Runs isolated sub-accounts across A-share, US Stock, and BTC, then aggregates global wealth in base currency."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def run(
        self,
        market_data: dict[Market, dict[str, pd.DataFrame]],
        benchmarks: dict[Market, pd.DataFrame],
        macro_df: pd.DataFrame | None = None,
        enabled_strategies: list[str] | None = None,
        eval_start: str | pd.Timestamp | None = None,
    ) -> PortfolioBacktestResult:
        results: dict[Market, MarketBacktestResult] = {}
        for m, m_cfg in self.config.markets.items():
            if not m_cfg.enabled or m not in market_data or m not in benchmarks:
                continue
            bt = MarketBacktester(self.config, m)
            results[m] = bt.run(
                ohlcv_map=market_data[m],
                benchmark_df=benchmarks[m],
                macro_df=macro_df,
                enabled_strategies=enabled_strategies,
                eval_start=eval_start,
            )

        # Combine into base currency (CNY) global curve
        all_idx = sorted(set().union(*(r.equity_curve.index for r in results.values() if not r.equity_curve.empty)))
        if not all_idx:
            empty_df = pd.DataFrame(columns=["active_equity", "vault_balance", "total_wealth", "open_positions"])
            gs = compute_metrics("GLOBAL_PORTFOLIO", self.config.system.base_currency, 1.0, empty_df, [])
            return PortfolioBacktestResult(results, gs, empty_df, pd.DataFrame())

        idx = pd.DatetimeIndex(all_idx, name="timestamp")
        global_active = pd.Series(0.0, index=idx)
        global_vault = pd.Series(0.0, index=idx)
        global_open = pd.Series(0.0, index=idx)
        ret_cols: dict[str, pd.Series] = {}
        total_init_base = 0.0
        all_trades: list[TradeRecord] = []
        total_cooldowns = 0

        for m, res in results.items():
            fx = self.config.fx_to_base(self.config.markets[m].currency)
            total_init_base += self.config.markets[m].initial_capital * fx
            if res.equity_curve.empty:
                continue
            aligned = res.equity_curve.reindex(idx).ffill().bfill()
            global_active += aligned["active_equity"] * fx
            global_vault += aligned["vault_balance"] * fx
            global_open += aligned["open_positions"]
            ret_cols[m.value] = aligned["total_wealth"].pct_change().fillna(0.0)
            all_trades.extend(res.trades)
            total_cooldowns += res.summary.cooldown_triggers

        global_curve = pd.DataFrame(
            {
                "active_equity": global_active,
                "vault_balance": global_vault,
                "total_wealth": global_active + global_vault,
                "open_positions": global_open,
            },
            index=idx,
        )
        corr = pd.DataFrame(ret_cols).corr().round(3) if len(ret_cols) > 1 else pd.DataFrame()
        global_summary = compute_metrics(
            market_label="GLOBAL_PORTFOLIO",
            currency=self.config.system.base_currency,
            initial_capital=total_init_base,
            equity_curve=global_curve,
            trades=all_trades,
            cooldown_triggers=total_cooldowns,
            periods_per_year=252,
        )
        return PortfolioBacktestResult(results, global_summary, global_curve, corr)
