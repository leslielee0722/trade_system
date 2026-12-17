"""Live multi-market scanner: evaluates regimes, monitors open manual positions, and detects fresh signals."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pandas as pd

import quant_system.strategies  # noqa: F401
from quant_system.core.config import AppConfig
from quant_system.core.models import ConvictionTier, Direction, Market, PositionStage
from quant_system.core.registry import strategy_registry
from quant_system.data.store import DataWarehouse
from quant_system.indicators.core import atr, kama, relative_strength
from quant_system.indicators.patterns import detect_climax_acceleration
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import NotificationDispatcher
from quant_system.policy.retriever import PolicyRetriever
from quant_system.regime.market_regime import MarketRegimeEngine
from quant_system.risk.sizer import VolatilityPositionSizer
from quant_system.scoring.conviction import ConvictionScorer
from quant_system.strategies.addons import AddonTriggerEngine


class LiveSignalScanner:
    """Scans A-share, US Stock, and BTC for fresh signals, regime states, and open-position risk alerts."""

    def __init__(
        self,
        config: AppConfig,
        warehouse: DataWarehouse,
        ledger: PortfolioLedger,
        policy_retriever: PolicyRetriever | None = None,
    ) -> None:
        self.config = config
        self.warehouse = warehouse
        self.ledger = ledger
        self.policy_retriever = policy_retriever or PolicyRetriever()
        self.regime_engine = MarketRegimeEngine(config.regime)
        self.scorer = ConvictionScorer(config.scoring)
        self.sizer = VolatilityPositionSizer(config.risk, config.scoring)
        self.addon_engine = AddonTriggerEngine()

    def refresh_policies(self, markets: list[Market] | None = None, push_webhooks: bool = True) -> dict[str, Any]:
        """Retrieve latest online policy news, classify POSITIVE/NEUTRAL/NEGATIVE, and auto-update AUTO markets."""
        targets = markets or [m for m, mc in self.config.markets.items() if mc.enabled]
        dispatcher = NotificationDispatcher(self.ledger.get_webhook_config())
        assessments = self.policy_retriever.fetch_all_markets(targets)
        today_str = datetime.now().strftime("%Y-%m-%d")

        for m, ass in assessments.items():
            prev_s, new_s, changed = self.ledger.save_policy_assessment(ass)
            if changed:
                sev = "HIGH" if ass.polarity.value == "POSITIVE" else ("WARNING" if ass.polarity.value == "NEGATIVE" else "INFO")
                self._emit_alert(
                    dispatcher,
                    push_webhooks,
                    f"POLICY_SHIFT:{m.value}:{today_str}:{new_s}",
                    m.value,
                    self.config.markets[m].benchmark,
                    "POLICY_SHIFT",
                    sev,
                    f"政策极性切换 | {m.value}: {ass.polarity_zh} ({ass.score:+.2f})",
                    (
                        f"- **政策状态变更**: `{prev_s}` → `{new_s}`（{ass.polarity_zh}，置信度 `{ass.confidence:.0%}`）\n"
                        f"- **摘要**: {ass.summary_reason}\n"
                        f"- **自动驱动**: 当前处于 `AUTO` 自动模式，系统已实时同步调整大势与仓位系数。"
                    ),
                    {"market": m.value, "prev": prev_s, "new": new_s, "score": ass.score},
                )
        return self.ledger.get_policy_assessments()

    def scan_all(self, refresh: bool = False, lookback_days: int = 420, push_webhooks: bool = True) -> dict[str, Any]:
        end_dt = pd.Timestamp.now().normalize()
        start_dt = end_dt - pd.Timedelta(days=lookback_days)
        macro_df = self.warehouse.load_macro(start=start_dt, end=end_dt, refresh=refresh)

        # Auto-refresh online policy intelligence on refresh scan or when no policy snapshot exists yet
        policy_cache = self.ledger.get_policy_assessments()
        if refresh or not policy_cache:
            policy_cache = self.refresh_policies(push_webhooks=push_webhooks)

        dispatcher = NotificationDispatcher(self.ledger.get_webhook_config())
        accounts = {a["market"]: a for a in self.ledger.get_market_accounts()}
        open_positions = self.ledger.list_positions(status="OPEN")

        regime_summary: dict[str, Any] = {}
        entry_signals: list[dict[str, Any]] = []
        position_monitors: list[dict[str, Any]] = []
        new_alerts: list[dict[str, Any]] = []

        for m, m_cfg in self.config.markets.items():
            if not m_cfg.enabled:
                continue
            bm_df = self.warehouse.load_ohlcv(m, m_cfg.benchmark, start=start_dt, end=end_dt, refresh=refresh)
            if bm_df.empty:
                continue

            policy_stance = self.ledger.get_policy_stance(m)
            policy_mode = self.ledger.get_policy_mode(m)
            p_ass = policy_cache.get(m.value, {})
            regime_map = self.regime_engine.compute_series(m, bm_df, macro_df=macro_df, policy_stance=policy_stance)
            last_ts = bm_df.index[-1]
            cur_regime = regime_map[last_ts]
            regime_summary[m.value] = {
                "market": m.value,
                "benchmark": m_cfg.benchmark,
                "as_of": str(last_ts.date()),
                "benchmark_close": round(float(bm_df["close"].iloc[-1]), 2),
                "regime": cur_regime.regime.value,
                "weekly_above_ma20": cur_regime.weekly_above_ma20,
                "dow_trend": cur_regime.dow_trend,
                "efficiency_ratio": round(cur_regime.efficiency_ratio, 3),
                "adx": round(cur_regime.adx, 1),
                "deviation_200d_pct": round(cur_regime.deviation_200d * 100.0, 2),
                "valuation_size_mult": round(cur_regime.valuation_size_mult, 2),
                "macro_score": round(cur_regime.macro_score, 3),
                "policy_stance": policy_stance.value,
                "policy_mode": policy_mode,
                "policy_polarity_zh": p_ass.get("polarity_zh", "中性"),
                "policy_score": p_ass.get("score", 0.0),
                "policy_confidence": p_ass.get("confidence", 0.0),
                "policy_summary": p_ass.get("summary_reason", ""),
                "notes": cur_regime.notes,
                "routed_strategies": m_cfg.enabled_strategies or self.config.strategies.enabled_list,
            }

            # Load market symbols
            strat_names = m_cfg.enabled_strategies or self.config.strategies.enabled_list
            strategies = [
                strategy_registry.create(name, params=self.config.strategies.params.get(name, {}))
                for name in strat_names
            ]
            acct = accounts.get(m.value, {})
            active_cash = float(acct.get("active_cash", m_cfg.initial_capital))
            m_open = [p for p in open_positions if p["market"] == m.value]
            open_syms = {p["symbol"] for p in m_open}
            in_cooldown = bool(acct.get("cooldown_until"))

            # Preload OHLCV for universe + any manually opened symbols
            symbols_to_load = list(dict.fromkeys(m_cfg.universe.all_symbols + list(open_syms)))
            ohlcv_cache: dict[str, pd.DataFrame] = {}
            for sym in symbols_to_load:
                df = self.warehouse.load_ohlcv(m, sym, start=start_dt, end=end_dt, refresh=refresh)
                if not df.empty and len(df) >= 60:
                    ohlcv_cache[sym] = df

            # Estimate current active equity for sizing
            active_equity = active_cash
            for p in m_open:
                px = float(ohlcv_cache[p["symbol"]]["close"].iloc[-1]) if p["symbol"] in ohlcv_cache else float(p["avg_entry_price"])
                upnl = (px - float(p["avg_entry_price"])) * float(p["quantity"]) if p["direction"] == "LONG" else (float(p["avg_entry_price"]) - px) * float(p["quantity"])
                active_equity += float(p["margin_used"]) + upnl

            # 1. Monitor open manual positions (stop breach, breakeven, trailing stop, climax, 3-day, pyramid add-on)
            for p in m_open:
                sym = p["symbol"]
                if sym not in ohlcv_cache:
                    continue
                df = ohlcv_cache[sym]
                last_bar = df.iloc[-1]
                bar_date = str(df.index[-1].date())
                mark = float(last_bar["close"])
                cur_atr = float(atr(df, 14).iloc[-1])
                cur_kama = float(kama(df["close"], 10, 2, 30).iloc[-1])
                climax_df = detect_climax_acceleration(
                    df,
                    deviation_ma20_pct=self.config.risk.climax_deviation_ma20_pct,
                    roc_atr_mult=self.config.risk.climax_roc_atr_mult,
                )
                climax_up = bool(climax_df["climax_up"].iloc[-1])
                climax_down = bool(climax_df["climax_down"].iloc[-1])

                direction = Direction(p["direction"])
                avg_entry = float(p["avg_entry_price"])
                qty = float(p["quantity"])
                cur_stop = float(p["current_stop_price"])
                init_stop = float(p["initial_stop_price"])
                entry_atr = max(float(p["entry_atr"]), cur_atr, 1e-6)
                upnl = (mark - avg_entry) * qty if direction == Direction.LONG else (avg_entry - mark) * qty
                u_atr = ((mark - avg_entry) / entry_atr) if direction == Direction.LONG else ((avg_entry - mark) / entry_atr)
                risk_unit = max(abs(avg_entry - init_stop), 1e-6)
                u_r = ((mark - avg_entry) / risk_unit) if direction == Direction.LONG else ((avg_entry - mark) / risk_unit)

                entry_dt = pd.Timestamp(p["entry_time"]).tz_localize(None) if pd.Timestamp(p["entry_time"]).tzinfo else pd.Timestamp(p["entry_time"])
                days_held = max(0, (pd.Timestamp.now() - entry_dt).days)
                liq_price = self.sizer.estimate_liquidation_price(
                    avg_entry, direction, float(p["leverage"]), m_cfg.maintenance_margin_rate
                )

                # Suggested trailing stop
                high_since = max(float(p["highest_price"]), float(df["high"].tail(max(1, days_held + 1)).max()))
                low_since = min(float(p["lowest_price"]), float(df["low"].tail(max(1, days_held + 1)).min()))
                if direction == Direction.LONG:
                    suggested_trail = min(high_since - self.config.risk.trailing_atr_mult * cur_atr, cur_kama - cur_atr)
                    stop_breached = float(last_bar["low"]) <= cur_stop or mark <= cur_stop
                    be_price = avg_entry * (1.0 + self.config.risk.breakeven_buffer_pct)
                else:
                    suggested_trail = max(low_since + self.config.risk.trailing_atr_mult * cur_atr, cur_kama + cur_atr)
                    stop_breached = float(last_bar["high"]) >= cur_stop or mark >= cur_stop
                    be_price = avg_entry * (1.0 - self.config.risk.breakeven_buffer_pct)

                status_flags: list[str] = []
                if stop_breached:
                    status_flags.append("STOP_BREACH")
                    alert = self._emit_alert(
                        dispatcher, push_webhooks, f"STOP:{p['position_id']}:{bar_date}",
                        m.value, sym, "STOP_BREACH", "CRITICAL",
                        f"止损触发警报 | {sym} ({direction.value})",
                        f"- **最新价**: `{mark:.4f}` 已触及动态止损 `{cur_stop:.4f}`\n- **浮盈亏**: `{upnl:+.2f}` ({u_r:+.2f}R)\n- **建议**: 严格执行风控宪法，第一时间平仓离场。",
                        {"position_id": p["position_id"], "mark": mark, "stop": cur_stop},
                    )
                    if alert:
                        new_alerts.append(alert)

                if not int(p["breakeven_activated"]) and u_atr >= self.config.risk.breakeven_trigger_atr:
                    status_flags.append("BREAKEVEN_READY")
                    alert = self._emit_alert(
                        dispatcher, push_webhooks, f"BE:{p['position_id']}:{bar_date}",
                        m.value, sym, "BREAKEVEN_READY", "HIGH",
                        f"保本推损提示 | {sym}",
                        f"- 浮盈已达 `{u_atr:.2f} ATR`（`{u_r:+.2f}R`），脱离成本区。\n- **建议将止损上移至保本位**: `{be_price:.4f}`（Tony 免费彩票原则）。",
                        {"position_id": p["position_id"], "suggested_be_stop": round(be_price, 4)},
                    )
                    if alert:
                        new_alerts.append(alert)

                if (direction == Direction.LONG and climax_up) or (direction == Direction.SHORT and climax_down):
                    if not int(p["climax_trimmed"]) and u_atr >= 2.0:
                        status_flags.append("CLIMAX_WARNING")
                        alert = self._emit_alert(
                            dispatcher, push_webhooks, f"CLIMAX:{p['position_id']}:{bar_date}",
                            m.value, sym, "CLIMAX_WARNING", "WARNING",
                            f"加速赶顶预警 | {sym}",
                            f"- 检测到缓慢上涨后突然加速（乖离与涨速进入极端区）。\n- **建议**: 先落袋 `{self.config.risk.climax_trim_ratio:.0%}` 利润，并将剩余仓位止损收紧至 `1.5 ATR`。",
                            {"position_id": p["position_id"], "mark": mark},
                        )
                        if alert:
                            new_alerts.append(alert)

                # Check High-tier floating profit pyramiding trigger
                if p["conviction_tier"] == "HIGH" and upnl > 0 and u_atr >= self.config.risk.pyramiding_min_profit_atr:
                    addon_prep = self.addon_engine.prepare(df)
                    addon_sig = self.addon_engine.check_bar(sym, df, addon_prep, len(df) - 1, direction)
                    if addon_sig:
                        status_flags.append(f"ADDON:{addon_sig.trigger_name}")
                        alert = self._emit_alert(
                            dispatcher, push_webhooks, f"ADDON:{p['position_id']}:{bar_date}",
                            m.value, sym, "ADDON_SIGNAL", "HIGH",
                            f"浮盈加码确认 | {sym} ({addon_sig.trigger_name})",
                            f"- 触发加仓信号: `{addon_sig.reason}`\n- 当前浮盈 `{u_atr:.2f} ATR`，单次加仓不超过底仓 1 倍，新增止损参考 `{addon_sig.stop_price:.4f}`。",
                            {"position_id": p["position_id"], "trigger": addon_sig.trigger_name, "stop": round(addon_sig.stop_price, 4)},
                        )
                        if alert:
                            new_alerts.append(alert)

                position_monitors.append(
                    {
                        **p,
                        "mark_price": round(mark, 4),
                        "unrealized_pnl": round(upnl, 2),
                        "unrealized_r": round(u_r, 2),
                        "unrealized_atr": round(u_atr, 2),
                        "days_held": days_held,
                        "liquidation_price": round(liq_price, 4) if liq_price else None,
                        "suggested_breakeven_stop": round(be_price, 4),
                        "suggested_trailing_stop": round(suggested_trail, 4),
                        "status_flags": status_flags,
                    }
                )

            # 2. Scan fresh entry signals (last 3 bars so user sees actionable recent breakouts)
            for sym, df in ohlcv_cache.items():
                if sym in open_syms:
                    continue
                recent_cutoff = df.index[-min(3, len(df))]
                rs_val = float(relative_strength(df["close"], bm_df["close"], 60).iloc[-1])

                recent_hits = []
                for strat in strategies:
                    prep = strat.prepare(df)
                    sigs = strat.generate_signals(m, sym, df, prep)
                    for ts, sig in sigs.items():
                        if ts >= recent_cutoff and cur_regime.allows_direction(sig.direction, m_cfg.allow_short):
                            recent_hits.append((ts, sig))

                if not recent_hits:
                    continue
                # Pick latest bar's best signal
                latest_ts = max(h[0] for h in recent_hits)
                same_bar = [h[1] for h in recent_hits if h[0] == latest_ts]
                primary = max(same_bar, key=lambda s: s.pattern_quality)
                confluences = [s.strategy_name for s in same_bar if s.direction == primary.direction]

                conv = self.scorer.score(primary, cur_regime, relative_strength=rs_val, confluence_strategies=confluences)
                plan = self.sizer.size_initial_entry(
                    market_cfg=m_cfg,
                    tier=conv.tier,
                    direction=primary.direction,
                    entry_price=primary.entry_price,
                    stop_price=primary.stop_price,
                    active_equity=active_equity,
                    free_cash=active_cash,
                    initial_capital=float(acct.get("initial_capital", m_cfg.initial_capital)),
                    regime=cur_regime,
                )

                sig_item = {
                    "market": m.value,
                    "symbol": sym,
                    "signal_date": str(latest_ts.date()),
                    "direction": primary.direction.value,
                    "timeframe": primary.timeframe.value,
                    "strategy": primary.strategy_name,
                    "supporting_strategies": conv.supporting_strategies,
                    "conviction_tier": conv.tier.value,
                    "conviction_score": conv.total,
                    "score_breakdown": conv.breakdown,
                    "entry_price": round(primary.entry_price, 4),
                    "stop_price": round(primary.stop_price, 4),
                    "target_price": round(primary.target_price, 4) if primary.target_price else None,
                    "expected_rr": round(primary.expected_rr, 2),
                    "suggested_qty": round(plan.quantity, 4) if plan.approved else 0.0,
                    "suggested_margin": round(plan.margin_required, 2) if plan.approved else 0.0,
                    "suggested_leverage": round(plan.leverage, 2) if plan.approved else 1.0,
                    "approved": plan.approved and not in_cooldown,
                    "block_reason": "COOLDOWN_ACTIVE" if in_cooldown else ("" if plan.approved else plan.reason),
                    "reason": primary.reason,
                }
                entry_signals.append(sig_item)

                # Push webhook only for approved MEDIUM / HIGH signals from the latest trading bar
                if sig_item["approved"] and conv.tier in {ConvictionTier.MEDIUM, ConvictionTier.HIGH} and latest_ts == df.index[-1]:
                    lvl = "HIGH" if conv.tier == ConvictionTier.HIGH else "INFO"
                    alert = self._emit_alert(
                        dispatcher, push_webhooks, f"ENTRY:{m.value}:{sym}:{latest_ts.date()}:{primary.direction.value}",
                        m.value, sym, "ENTRY_SIGNAL", lvl,
                        f"[{conv.tier.value}级 {conv.total:.0f}分] {m.value} {sym} {primary.direction.value} 信号",
                        (
                            f"- **策略**: `{', '.join(conv.supporting_strategies)}` ({primary.reason})\n"
                            f"- **参考入场**: `{primary.entry_price:.4f}` | **初始止损**: `{primary.stop_price:.4f}` | **盈亏比**: `{primary.expected_rr:.1f}:1`\n"
                            f"- **建议仓位**: 数量 `{plan.quantity:.4f}` | 保证金 `{plan.margin_required:,.2f} {m_cfg.currency}` | 杠杆 `{plan.leverage:.2f}x`\n"
                            f"- **大势环境**: `{cur_regime.regime.value}` (ER={cur_regime.efficiency_ratio:.2f}, 政策={policy_stance.value})"
                        ),
                        sig_item,
                    )
                    if alert:
                        new_alerts.append(alert)

        entry_signals.sort(key=lambda x: (x["approved"], x["conviction_score"]), reverse=True)
        return {
            "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "regimes": regime_summary,
            "entry_signals": entry_signals,
            "position_monitors": position_monitors,
            "new_alerts_count": len(new_alerts),
            "accounts": self.ledger.get_market_accounts(),
        }

    def _emit_alert(
        self,
        dispatcher: NotificationDispatcher,
        push_webhooks: bool,
        dedup_key: str,
        market: str,
        symbol: str,
        alert_type: str,
        severity: str,
        title: str,
        message: str,
        detail: dict[str, Any],
    ) -> dict[str, Any] | None:
        if self.ledger.has_alert_dedup(dedup_key):
            return None
        delivered = dispatcher.dispatch(title, message, level=severity) if push_webhooks else []
        return self.ledger.record_alert(
            market=market,
            symbol=symbol,
            alert_type=alert_type,
            severity=severity,
            title=title,
            message=message,
            detail=detail,
            delivered_channels=delivered,
            dedup_key=dedup_key,
        )
