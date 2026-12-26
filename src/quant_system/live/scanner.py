"""Live multi-market scanner strictly aligned with YC_Trading v2.1 Core Architecture.

- Pure Daily MA60 direction filter (LONG_ONLY / SHORT_ONLY / NO_TRADE)
- Multi-timeframe execution: A-Share & US Stock on 1D, BTC on 4H (zero-lookahead daily alignment)
- Per-Market Trend Breakout + High-Conviction 2x Heavy / High-Vol 0.5x Defense sizing
- Master Tony Positive Pyramid 4:2:1 Rolling + Synced Full-Position Stop-Loss Lift
- Tiered drawdown throttle (10% -> 0.60x, 15% -> 0.35x, 25% -> RISK_HALT)
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
import logging
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

SCAN_STATUS_SIGNAL_APPROVED = "SIGNAL_APPROVED"
SCAN_STATUS_SIGNAL_BLOCKED = "SIGNAL_BLOCKED"
SCAN_STATUS_SIGNAL_EXPIRED = "SIGNAL_EXPIRED"
SCAN_STATUS_NO_SIGNAL = "NO_SIGNAL"
SCAN_STATUS_OPEN_POSITION = "OPEN_POSITION"
SCAN_STATUS_WARMUP_INSUFFICIENT = "WARMUP_INSUFFICIENT"
SCAN_STATUS_SUSPENDED = "SUSPENDED"
SCAN_STATUS_STALE_DATA = "STALE_DATA"
SCAN_STATUS_BENCHMARK_STALE = "BENCHMARK_STALE"
SCAN_STATUS_DOWNLOAD_TIMEOUT = "DOWNLOAD_TIMEOUT"
SCAN_STATUS_STORAGE_ERROR = "STORAGE_ERROR"
SCAN_STATUS_NOT_EVALUATED = "NOT_EVALUATED"

SCAN_FAULT_STATUSES = {
    SCAN_STATUS_DOWNLOAD_TIMEOUT,
    SCAN_STATUS_STALE_DATA,
    SCAN_STATUS_BENCHMARK_STALE,
    SCAN_STATUS_STORAGE_ERROR,
    SCAN_STATUS_NOT_EVALUATED,
}


def _is_suspended_bar(df: pd.DataFrame) -> bool:
    if df.empty:
        return False
    row = df.iloc[-1]
    try:
        vol = float(row.get("volume", 0.0) or 0.0)
        op = float(row.get("open", 0.0) or 0.0)
        cl = float(row.get("close", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False
    return vol <= 0.0 or op <= 0.0 or cl <= 0.0

from quant_system.core.asset_master import AssetMasterRegistry
from quant_system.core.config import AppConfig
from quant_system.core.models import Direction, DirectionState, Market, Timeframe, is_okx_swap_market
from quant_system.data.a_share_universe import AShareUniverseManager
from quant_system.data.contract_catalog import (
    evaluate_close_boundaries,
    is_proxy_bar_source,
    is_verified_okx_swap_source,
    us_session_review,
)
from quant_system.data.providers.base import normalize_ohlcv
from quant_system.data.store import DataWarehouse
from quant_system.live.discipline import bar_closes, closes, evidence, observations
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.market_clock import try_latest_bar
from quant_system.live.notifiers import NotificationDispatcher
from quant_system.policy.retriever import PolicyRetriever
from quant_system.regime.ma60_filter import (
    align_daily_direction_to_execution,
    compute_daily_direction_series,
)
from quant_system.risk.allocator import RiskReservationBook, allocation_priority, strategy_leverage_cap
from quant_system.risk.unified_account_risk import (
    detect_okx_margin_isolation_mode,
    evaluate_unified_account_and_market_risk,
)
from quant_system.strategies.decision_kernel import compute_last_direction_state
from quant_system.strategies.framework_modules import (
    compute_a_share_strength,
    compute_signal_stop,
    detect_framework_signals_at_bar,
    detect_tony_pyramid_signal,
    prepare_execution_indicators,
)


class LiveSignalScanner:
    """Scans A-share (1D), US Stock (1D), and BTC (4H) under Framework v1.0 mechanical rules."""

    def __init__(
        self,
        config: AppConfig,
        warehouse: DataWarehouse,
        ledger: PortfolioLedger,
        policy_retriever: PolicyRetriever | None = None,
    ) -> None:
        self.config = config
        self.fw = config.framework
        self.warehouse = warehouse
        self.ledger = ledger
        self.assets = AssetMasterRegistry(config)
        self.policy_retriever = policy_retriever or PolicyRetriever()
        self.a_share_universe = AShareUniverseManager(config, warehouse)

    def _exec_tf(self, market: Market) -> Timeframe:
        raw = self.fw.execution_timeframes.get(market.value, "1D").upper()
        return Timeframe.H4 if raw == "4H" else Timeframe.D1

    def refresh_policies(self, markets: list[Market] | None = None, push_webhooks: bool = True) -> dict[str, Any]:
        """Retrieve latest online policy news as informational context (does NOT override pure MA60 direction)."""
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
                    f"政策情报更新 | {m.value}: {ass.polarity_zh} ({ass.score:+.2f})",
                    (
                        f"- **政策情绪参考**: `{prev_s}` → `{new_s}`（{ass.polarity_zh}，置信度 `{ass.confidence:.0%}`）\n"
                        f"- **摘要**: {ass.summary_reason}\n"
                        f"- **说明**: 方向判定严格以日线 MA60 为准，政策情报作为宏观参考。"
                    ),
                    {"market": m.value, "prev": prev_s, "new": new_s, "score": ass.score},
                )
        return self.ledger.get_policy_assessments()

    def scan_all(
        self,
        refresh: bool = False,
        lookback_days: int = 360,
        push_webhooks: bool = True,
        *,
        as_of: pd.Timestamp | None = None,
        markets: list[Market] | None = None,
        recovery_only: bool = False,
        frozen_universes: dict[Market, list[str]] | None = None,
        heartbeat_cb: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        fw = self.fw
        as_of = pd.Timestamp.now(tz="UTC") if as_of is None else as_of.tz_convert("UTC")
        end_dt = as_of.tz_convert("Asia/Shanghai").tz_localize(None).normalize() + pd.Timedelta(days=1)
        start_dt = end_dt - pd.Timedelta(days=lookback_days)
        target_markets = {
            m for m, mc in self.config.markets.items() if mc.enabled and (markets is None or m in markets)
        }
        eff_push = push_webhooks and not recovery_only

        policy_cache = self.ledger.get_policy_assessments()
        if refresh:
            try:
                policy_cache = self.refresh_policies(push_webhooks=eff_push)
            except Exception:
                policy_cache = self.ledger.get_policy_assessments()

        dispatcher = NotificationDispatcher(self.ledger.get_webhook_config())
        accounts = {a["market"]: a for a in self.ledger.get_market_accounts()}
        open_positions = self.ledger.list_positions(status="OPEN")
        ks = self.ledger.get_kill_switch()

        # Precompute consolidated global equity & open portfolio risk across ALL markets (Sec. 11.3)
        global_init_base = 0.0
        global_eq_base = 0.0
        market_dd_pct_map: dict[Market, float] = {}
        market_eq_ccy: dict[Market, float] = {}
        market_init_ccy: dict[Market, float] = {}
        market_open_risk_base: dict[Market, float] = {}
        market_pending_risk_base: dict[Market, float] = dict.fromkeys(self.config.markets, 0.0)
        independent = bool(fw.per_market_independent_sizing)
        global_hwm_base = 0.0
        current_open_risk_base = 0.0
        us_long_risk_base = 0.0
        us_short_risk_base = 0.0

        watchlist = []
        gaps = []
        a_share_scanned_count = 0
        a_bench_gate_open = True
        a_bench_dir_state = ""
        expected: dict[Market, pd.Timestamp] = {}
        calendar_paused: dict[Market, dict[str, Any]] = {}
        for m, mc in self.config.markets.items():
            if not mc.enabled:
                continue
            bar_ts, cal_err = try_latest_bar(m, self._exec_tf(m), as_of)
            if cal_err is not None or bar_ts is None:
                calendar_paused[m] = {
                    "market": m.value,
                    "status": "PAUSED_CALENDAR_UNAVAILABLE",
                    "calendar_covered": False,
                    "last_trusted_date": cal_err.last_trusted_date if cal_err else None,
                    "reason": str(cal_err) if cal_err else f"{m.value} 交易日历不可用",
                    "is_complete_coverage": False,
                    "universe_known": False,
                    "universe_symbols": [],
                    "symbol_results": [],
                    "status_counts": {},
                    "fault_count": 0,
                }
            else:
                expected[m] = bar_ts
        session_reviews = {}
        if Market.US_STOCK in expected and self._exec_tf(Market.US_STOCK) == Timeframe.D1:
            review = us_session_review(str(expected[Market.US_STOCK].date()), as_of)
            if review:
                session_reviews[Market.US_STOCK] = review
        skipped_dynamic = 0
        last_closed = self.ledger.last_exits()
        load_errors: dict[tuple[Market, str], tuple[str, str]] = {}
        market_coverage: dict[str, dict[str, Any]] = {m.value: info for m, info in calendar_paused.items()}

        # Preload data per market/symbol
        live_bars = {}
        daily_cache: dict[tuple[Market, str], pd.DataFrame] = {}
        exec_cache: dict[tuple[Market, str], pd.DataFrame] = {}
        dir_cache: dict[tuple[Market, str], pd.DataFrame] = {}

        for m, m_cfg in self.config.markets.items():
            if not m_cfg.enabled or m in calendar_paused:
                # Disabled or calendar-paused markets do not scan for new entries, but their existing
                # sub-account cash/positions remain part of total portfolio equity (no phantom drawdown).
                if m in calendar_paused and m in target_markets:
                    gaps.append(calendar_paused[m]["reason"])
                acct = accounts.get(m.value, {})
                fx = self.config.fx_to_base(m_cfg.currency)
                init_cap = float(acct.get("initial_capital", m_cfg.initial_capital))
                m_eq = float(acct.get("active_cash", init_cap)) + float(acct.get("vault_locked", 0.0))
                for p in open_positions:
                    if p["market"] == m.value:
                        m_eq += float(p.get("margin_used", 0.0))
                global_init_base += init_cap * fx
                global_eq_base += m_eq * fx
                m_hwm_rec = self.ledger.update_market_equity_hwm(m, m_eq)
                market_dd_pct_map[m] = float(m_hwm_rec.get("drawdown_pct", 0.0))
                continue
            tf = self._exec_tf(m)
            m_open = [p for p in open_positions if p["market"] == m.value]
            open_syms = {p["symbol"] for p in m_open}
            in_target = m in target_markets
            proxy_rejected_syms: list[str] = []
            syms = (
                list(dict.fromkeys([m_cfg.benchmark] + m_cfg.universe.all_symbols + list(open_syms)))
                if in_target
                else list(dict.fromkeys([m_cfg.benchmark] + list(open_syms)))
            )

            for sym in syms:
                if heartbeat_cb is not None:
                    heartbeat_cb()
                try:
                    d_df = self.warehouse.load_ohlcv(m, sym, start=start_dt, end=end_dt, timeframe=Timeframe.D1, refresh=(refresh and in_target))
                except Exception as exc:
                    err_status = (
                        SCAN_STATUS_STORAGE_ERROR
                        if isinstance(exc, (ValueError, KeyError))
                        else SCAN_STATUS_DOWNLOAD_TIMEOUT
                    )
                    load_errors[(m, sym)] = (err_status, f"日线加载失败 ({type(exc).__name__})")
                    if in_target:
                        gaps.append(f"{m.value} {sym} 日线加载失败 ({type(exc).__name__})")
                    continue
                if sym in open_syms and not d_df.empty and tf == Timeframe.D1:
                    live_bars[(m, sym)] = d_df.iloc[-1]
                # F28: Enforce source-aware completion boundaries (okx:swap 1Dutc closes at D+24h UTC)
                # and strictly reject equity/futures proxy rows (yfinance:*) on OKX SWAP markets!
                if not d_df.empty and is_okx_swap_market(m) and "bar_source" in d_df.columns:
                    proxy_mask = d_df["bar_source"].map(is_proxy_bar_source)
                    if proxy_mask.any():
                        d_df = d_df.loc[~proxy_mask]
                        if d_df.empty:
                            proxy_rejected_syms.append(sym)
                            load_errors[(m, sym)] = (
                                SCAN_STATUS_STALE_DATA,
                                "仅存在股票/期货代理行情(yfinance)，缺少已确认okx:swap合约行情，禁止计入合约扫描",
                            )
                            if in_target:
                                gaps.append(f"{m.value} {sym} 仅存在代理行情(yfinance)，缺少已确认okx:swap合约行情")
                            continue
                if not d_df.empty:
                    d_df = d_df.loc[bar_closes(d_df, m, Timeframe.D1) <= as_of]
                if m in session_reviews:
                    # Preserve live_bars above for mark-to-market. Review no candle newer
                    # than the verified reference session and never substitute a proxy.
                    if not d_df.empty:
                        d_df = d_df.loc[d_df.index <= expected[m]]
                    if (
                        d_df.empty
                        or d_df.index[-1] != expected[m]
                        or not d_df.index.is_unique
                        or not d_df.index.is_monotonic_increasing
                        or "bar_source" not in d_df
                        or not is_verified_okx_swap_source(d_df.iloc[-1]["bar_source"])
                    ):
                        detail = f"缺少 {expected[m].date()} 的已确认 OKX 合约日线"
                        load_errors[(m, sym)] = (SCAN_STATUS_STALE_DATA, detail)
                        if in_target:
                            gaps.append(f"{m.value} {sym} {detail}")
                        continue
                if d_df.empty:
                    dual_gap = (
                        is_okx_swap_market(m)
                        and m in expected
                        and evaluate_close_boundaries(m, str(expected[m].date()), as_of)["in_dual_boundary_gap"]
                    )
                    dtl = (
                        "美股现金日历已收盘，但 OKX 1Dutc 合约日线需至 00:00 UTC 收盘确认 (DUAL_CLOCK_PENDING_UTC_CLOSE)"
                        if dual_gap
                        else "日线缺失"
                    )
                    load_errors[(m, sym)] = (SCAN_STATUS_STALE_DATA if dual_gap else SCAN_STATUS_DOWNLOAD_TIMEOUT, dtl)
                    if in_target:
                        gaps.append(f"{m.value} {sym} {dtl}")
                    continue
                try:
                    e_df = self.warehouse.load_ohlcv(m, sym, start=start_dt, end=end_dt, timeframe=tf, refresh=(refresh and in_target)) if tf == Timeframe.H4 else d_df
                except Exception as exc:
                    err_status = (
                        SCAN_STATUS_STORAGE_ERROR
                        if isinstance(exc, (ValueError, KeyError))
                        else SCAN_STATUS_DOWNLOAD_TIMEOUT
                    )
                    load_errors[(m, sym)] = (err_status, f"执行行情加载失败 ({type(exc).__name__})")
                    if in_target:
                        gaps.append(f"{m.value} {sym} 执行行情加载失败 ({type(exc).__name__})")
                    continue
                if e_df.empty:
                    load_errors[(m, sym)] = (SCAN_STATUS_DOWNLOAD_TIMEOUT, f"{tf.value} 行情缺失")
                    if in_target:
                        gaps.append(f"{m.value} {sym} {tf.value} 缺失")
                    continue
                if tf == Timeframe.H4:
                    if sym in open_syms:
                        live_bars[(m, sym)] = e_df.iloc[-1]
                    if is_okx_swap_market(m) and "bar_source" in e_df.columns:
                        e_df = e_df.loc[~e_df["bar_source"].map(is_proxy_bar_source)]
                    e_df = e_df.loc[bar_closes(e_df, m, tf) <= as_of]
                if e_df.empty:
                    load_errors[(m, sym)] = (SCAN_STATUS_STALE_DATA, f"{tf.value} 无已收盘K线")
                    continue
                if len(e_df) < 60 or len(d_df) < fw.direction_ma_period:
                    load_errors[(m, sym)] = (
                        SCAN_STATUS_WARMUP_INSUFFICIENT,
                        f"历史K线 {len(e_df)} 根，不足预热要求 {max(60, fw.direction_ma_period)} 根",
                    )
                if e_df.index[-1] != expected[m]:
                    if in_target:
                        gaps.append(f"{m.value} {sym} {tf.value} 行情滞后，应为 {expected[m]}，实际 {e_df.index[-1]}")
                daily_cache[(m, sym)] = d_df
                exec_cache[(m, sym)] = e_df
                dir_cache[(m, sym)] = compute_daily_direction_series(
                    d_df,
                    ma_period=fw.direction_ma_period,
                    confirm_bars=fw.direction_confirm_bars,
                    cross_lookback=fw.direction_cross_lookback,
                    max_crosses=fw.direction_max_crosses,
                    atr_period=fw.atr_period,
                )

            benchmark = exec_cache.get((m, m_cfg.benchmark))
            completed = closes(benchmark.index, m, tf) if benchmark is not None else []
            self.ledger.advance_cooldown(m, [t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in completed])
            acct = accounts.get(m.value, {})
            fx = self.config.fx_to_base(m_cfg.currency)
            init_cap = float(acct.get("initial_capital", m_cfg.initial_capital))
            active_cash = float(acct.get("active_cash", init_cap))
            vault_locked = float(acct.get("vault_locked", 0.0))
            m_eq = active_cash + vault_locked
            for p in m_open:
                px = float(live_bars.get((m, p["symbol"]), {}).get("close", p["avg_entry_price"]))
                avg_e = float(p["avg_entry_price"])
                qty = float(p["quantity"])
                cur_stop = float(p["current_stop_price"])
                upnl = (px - avg_e) * qty if p["direction"] == "LONG" else (avg_e - px) * qty
                m_eq += float(p["margin_used"]) + upnl

                # Open risk to current_stop (0 once at breakeven or better)
                risk_dist = max(0.0, avg_e - cur_stop) if p["direction"] == "LONG" else max(0.0, cur_stop - avg_e)
                r_base = risk_dist * qty * fx
                current_open_risk_base += r_base
                market_open_risk_base[m] = market_open_risk_base.get(m, 0.0) + r_base
                if m == Market.US_STOCK:
                    if p["direction"] == "LONG":
                        us_long_risk_base += r_base
                    else:
                        us_short_risk_base += r_base

            global_init_base += init_cap * fx
            global_eq_base += m_eq * fx
            market_eq_ccy[m] = m_eq
            market_init_ccy[m] = init_cap
            # Track per-market HWM strictly for per-market diagnostics & optional v3.0 per-market DD throttling (NEVER summed into portfolio HWM!)
            m_hwm_rec = self.ledger.update_market_equity_hwm(m, m_eq)
            market_dd_pct_map[m] = float(m_hwm_rec.get("drawdown_pct", 0.0))

        # P0-7 / F30 FIXED: Portfolio HWM tracks contemporaneous total equity; per-market independent mode halts ONLY the breached market!
        global_hwm_rec = self.ledger.update_global_hwm(global_eq_base)
        global_hwm_base = max(float(global_hwm_rec["high_water_mark"]), global_eq_base, 1.0)
        current_dd_pct = max(0.0, (1.0 - global_eq_base / global_hwm_base) * 100.0)
        halt_dd_threshold = fw.tony_account_halt_drawdown_pct if fw.tony_canonical_mode else fw.drawdown_halt_pct
        acct_halt_threshold = fw.account_halt_drawdown_pct if (independent and fw.account_halt_drawdown_pct > 0) else (0.0 if independent else halt_dd_threshold)
        dd_halt_triggered = (acct_halt_threshold > 0) and ((current_dd_pct / 100.0) >= acct_halt_threshold)

        # F30: Per-market sub-account drawdown halt (never flattens or halts healthy sibling markets!)
        if independent:
            for m_chk, m_dd_pct in market_dd_pct_map.items():
                if (m_dd_pct / 100.0) >= halt_dd_threshold:
                    cur_mh = self.ledger.get_market_halt(m_chk)
                    if not cur_mh.get("active") or cur_mh.get("mode") not in {"EMERGENCY_FLATTEN_MARKET", "BLOCK_MARKET_NEW_ORDERS"}:
                        armed_m = (
                            self.ledger.get_okx_auto_config()["enabled"]
                            and not self.ledger.get_safe_mode().get("safe_mode")
                            and is_okx_swap_market(m_chk)
                        )
                        m_mode = "EMERGENCY_FLATTEN_MARKET" if armed_m else "BLOCK_MARKET_NEW_ORDERS"
                        self.ledger.set_market_halt(
                            m_chk,
                            True,
                            f"{m_chk.value} 独立子账户回撤警戒线触发 ({m_dd_pct:.2f}% >= {halt_dd_threshold*100:.0f}%) — {m_mode}",
                            mode=m_mode,
                        )
                        self._emit_alert(
                            dispatcher,
                            push_webhooks,
                            f"MARKET_RISK_HALT:{m_chk.value}:{datetime.now().strftime('%Y-%m-%d')}",
                            m_chk.value,
                            m_chk.value,
                            "MARKET_RISK_HALT",
                            "CRITICAL",
                            f"🔴 触发 {m_chk.value} 单市场 {halt_dd_threshold*100:.0f}% 子账户熔断 ({m_mode})",
                            f"- **子账户回撤**: `-{m_dd_pct:.2f}%`（阈值 `-{halt_dd_threshold*100:.0f}%`）\n- **隔离动作**: 仅阻断 `{m_chk.value}` 新增风险，不影响其余健康市场。",
                            {"market": m_chk.value, "drawdown_pct": round(m_dd_pct, 2), "mode": m_mode},
                        )

        market_halts_map = self.ledger.get_market_halts()
        portfolio_dd_mult = 1.0
        if dd_halt_triggered:
            portfolio_dd_mult = 0.0
        elif fw.enable_tiered_dd_throttle:
            if (current_dd_pct / 100.0) >= fw.dd_tier2_pct:
                portfolio_dd_mult = fw.dd_tier2_mult
            elif (current_dd_pct / 100.0) >= fw.dd_tier1_pct:
                portfolio_dd_mult = fw.dd_tier1_mult
        if dd_halt_triggered and (not ks.get("active", False) or ks.get("mode") != "EMERGENCY_FLATTEN"):
            # A local paper drawdown must never enable exchange writes on a monitoring-only account.
            armed = self.ledger.get_okx_auto_config()["enabled"] and not self.ledger.get_safe_mode().get("safe_mode")
            mode = "EMERGENCY_FLATTEN" if armed else "BLOCK_NEW_ORDERS"
            self.ledger.set_kill_switch(
                True,
                f"回撤警戒线触发 ({current_dd_pct:.2f}% >= {halt_dd_threshold*100:.0f}%) — {mode}",
                mode=mode,
            )
            self.ledger.save_okx_auto_config({"enabled": False})
            ks = self.ledger.get_kill_switch()
            self._emit_alert(
                dispatcher,
                push_webhooks,
                f"RISK_HALT:{datetime.now().strftime('%Y-%m-%d')}",
                "GLOBAL",
                "PORTFOLIO",
                "RISK_HALT",
                "CRITICAL",
                f"🔴 触发 {halt_dd_threshold*100:.0f}% 回撤强平警戒线 ({mode})",
                f"- **当前全局回撤**: `-{current_dd_pct:.2f}%`（阈值 `-{halt_dd_threshold*100:.0f}%`）\n- **系统动作**: 已锁定新开仓，当前模式 {mode}，请核实交易所仓位。",
                {"drawdown_pct": round(current_dd_pct, 2), "mode": mode},
            )

        # P0-5 FIXED: Include unconfirmed OMS orders using stored ref_price + ct_val + remaining size!
        pending_order_risk_base = 0.0
        pending_orders = self.ledger.list_pending_oms_orders()
        occupied = {m: {p["symbol"] for p in [*open_positions, *pending_orders] if p["market"] == m.value}
                    for m in self.config.markets}
        slots = {}
        for m, mc in self.config.markets.items():
            if mc.enabled:
                held = {p["symbol"] for p in open_positions if p["market"] == m.value}
                slots[m.value] = {"held": len(held), "pending": len(occupied[m]-held), "reserved": 0,
                                  "limit": mc.max_open_positions}
        pending_margin = dict.fromkeys(self.config.markets, 0.0)
        candidates = []
        for po in pending_orders:
            pm = Market(po["market"]) if po["market"] in {x.value for x in Market} else Market.BTC
            p_fx = self.config.fx_to_base(self.config.markets[pm].currency)
            p_ref = float(po.get("avg_fill_price") or po.get("ref_price") or 0.0)
            p_sl = float(po.get("stop_loss_price") or 0.0)
            p_ct = float(po.get("ct_val") or 1.0)
            rem_sz = max(0.0, float(po.get("requested_sz") or 0.0) - float(po.get("filled_sz") or 0.0))
            if p_ref > 0 and p_sl > 0 and rem_sz > 0:
                remaining_risk = abs(p_ref - p_sl) * rem_sz * p_ct * p_fx
                pending_order_risk_base += remaining_risk
                market_pending_risk_base[pm] = market_pending_risk_base.get(pm, 0.0) + remaining_risk
                pending_margin[pm] += p_ref * rem_sz * p_ct / max(float(po["leverage"]), 1)
                if pm == Market.US_STOCK:
                    if po["direction"] == "LONG":
                        us_long_risk_base += remaining_risk
                    else:
                        us_short_risk_base += remaining_risk

        risk_book = RiskReservationBook(
            total_equity_base=global_eq_base,
            max_portfolio_risk_pct=fw.max_portfolio_risk_pct,
            max_correlated_us_risk_pct=fw.max_correlated_us_risk_pct,
            enable_correlated_us_cap=fw.enable_correlated_us_cap,
            open_position_risk_base=current_open_risk_base,
            pending_order_risk_base=pending_order_risk_base,
            us_long_risk_base=us_long_risk_base,
            us_short_risk_base=us_short_risk_base,
        )
        # Fully independent sub-accounts: each market reserves risk against its OWN equity and open/pending risk.
        market_books: dict[Market, RiskReservationBook] = {}
        if independent:
            for m_b, mc_b in self.config.markets.items():
                if not mc_b.enabled:
                    continue
                fx_b = self.config.fx_to_base(mc_b.currency)
                market_books[m_b] = RiskReservationBook(
                    total_equity_base=max(market_eq_ccy.get(m_b, mc_b.initial_capital), 0.0) * fx_b,
                    max_portfolio_risk_pct=fw.max_portfolio_risk_pct,
                    max_correlated_us_risk_pct=fw.max_correlated_us_risk_pct,
                    enable_correlated_us_cap=fw.enable_correlated_us_cap,
                    open_position_risk_base=market_open_risk_base.get(m_b, 0.0),
                    pending_order_risk_base=market_pending_risk_base.get(m_b, 0.0),
                    us_long_risk_base=us_long_risk_base if m_b == Market.US_STOCK else 0.0,
                    us_short_risk_base=us_short_risk_base if m_b == Market.US_STOCK else 0.0,
                )

        current_open_risk_pct = risk_book.total_committed_risk_pct
        us_long_risk_pct = (us_long_risk_base / max(global_eq_base, 1e-9)) * 100.0
        us_short_risk_pct = (us_short_risk_base / max(global_eq_base, 1e-9)) * 100.0

        accounts = {a["market"]: a for a in self.ledger.get_market_accounts()}
        regime_summary: dict[str, Any] = {}
        entry_signals: list[dict[str, Any]] = []
        position_monitors: list[dict[str, Any]] = []
        new_alerts: list[dict[str, Any]] = []

        active_modules = ["TREND_BREAKOUT", "TONY_PYRAMID_ADDON"] if fw.enable_pyramiding else ["TREND_BREAKOUT"]

        symbol_outcomes: dict[Market, dict[str, dict[str, Any]]] = {}
        universe_meta: dict[Market, dict[str, Any]] = {}

        def _resolve_frozen_universe(
            m: Market, m_cfg: Any, target_close_str: str
        ) -> tuple[bool, list[str], dict[str, str], dict[str, Any]]:
            core = list(m_cfg.universe.all_symbols)
            default_ready = {
                "ready": True,
                "reason": "OK",
                "trade_date": target_close_str,
                "manifest": None,
                "raw_sha256": None,
                "eligible_sha256": None,
                "eligible_symbols": None,
            }
            if m == Market.A_SHARE and m_cfg.universe.dynamic_full_market:
                readiness = self.a_share_universe.check_target_date_readiness(target_close_str)
                if frozen_universes is not None and m in frozen_universes:
                    names = (
                        dict(readiness.get("symbol_names") or {})
                        if readiness.get("ready")
                        else self.a_share_universe.load_symbol_names()
                    )
                    if not readiness.get("ready"):
                        gaps.append(str(readiness.get("detail") or f"A_SHARE {target_close_str} 动态池尚未刷新完成"))
                    return True, list(dict.fromkeys(frozen_universes[m])), names, readiness
                if readiness.get("ready"):
                    extra = list(readiness.get("eligible_symbols") or [])
                    names = dict(readiness.get("symbol_names") or {})
                    return True, list(dict.fromkeys(core + extra)), names, readiness
                # F23 / P0-1: Target-date dynamic universe refresh is pending/running/failed ->
                # retain diagnostic scan using existing universe.parquet if readable, NEVER mark complete!
                gaps.append(str(readiness.get("detail") or f"A_SHARE {target_close_str} 动态池尚未刷新完成"))
                try:
                    if not self.a_share_universe.universe_path.exists():
                        gaps.append("A_SHARE 动态候选池文件缺失（分母未知，禁止显示全覆盖）")
                        return False, core, {}, readiness
                    uni_df = pd.read_parquet(self.a_share_universe.universe_path)
                    if uni_df.empty or "symbol" not in uni_df.columns:
                        gaps.append("A_SHARE 动态候选池为空或结构异常（分母未知，禁止显示全覆盖）")
                        return False, core, {}, readiness
                    extra = [str(s) for s in uni_df["symbol"].dropna().tolist()]
                    if not extra:
                        gaps.append("A_SHARE 动态候选池为空（分母未知，禁止显示全覆盖）")
                        return False, core, {}, readiness
                    names = (
                        {str(r["symbol"]): str(r["name"]) for _, r in uni_df[["symbol", "name"]].iterrows()}
                        if "name" in uni_df.columns
                        else {}
                    )
                    return True, list(dict.fromkeys(core + extra)), names, readiness
                except Exception as exc:
                    gaps.append(f"A_SHARE 动态候选池加载失败 ({type(exc).__name__}，分母未知，禁止显示全覆盖)")
                    return False, core, {}, readiness
            if frozen_universes is not None and m in frozen_universes:
                names = self.a_share_universe.load_symbol_names() if m == Market.A_SHARE else {}
                return True, list(dict.fromkeys(frozen_universes[m])), names, default_ready
            return True, list(dict.fromkeys(core)), {}, default_ready

        for m, m_cfg in self.config.markets.items():
            if not m_cfg.enabled or m not in target_markets or m in calendar_paused:
                continue
            tf = self._exec_tf(m)
            target_close_str = str(expected[m].date()) if tf == Timeframe.D1 else expected[m].isoformat()
            uni_known, scan_syms, sym_names, uni_readiness = _resolve_frozen_universe(m, m_cfg, target_close_str)
            universe_meta[m] = {
                "universe_known": uni_known,
                "universe_symbols": list(scan_syms) if uni_known else None,
                "universe_count": len(scan_syms) if uni_known else None,
                "target_close_date": target_close_str,
                "benchmark_fresh": False,
                "universe_refresh_ready": bool(uni_readiness.get("ready", True)),
                "universe_refresh_reason": str(uni_readiness.get("reason") or "OK"),
                "universe_trade_date": uni_readiness.get("trade_date"),
                "universe_readiness": uni_readiness,
            }
            outcomes = symbol_outcomes.setdefault(m, {})

            bm_df = daily_cache.get((m, m_cfg.benchmark))
            bm_dir = dir_cache.get((m, m_cfg.benchmark))
            if bm_df is None or bm_df.empty or bm_dir is None or bm_dir.empty:
                bm_err_status, bm_err_detail = load_errors.get(
                    (m, m_cfg.benchmark), (SCAN_STATUS_DOWNLOAD_TIMEOUT, "基准行情缺失或加载失败")
                )
                for sym in scan_syms:
                    outcomes[sym] = {
                        "symbol": sym,
                        "status": bm_err_status,
                        "bar_count": 0,
                        "last_bar_date": None,
                        "detail": f"基准 {m_cfg.benchmark} {bm_err_detail}",
                        "rank_index": None,
                        "signal": None,
                    }
                continue

            d_expected, d_cal_err = try_latest_bar(m, Timeframe.D1, as_of)
            benchmark_fresh = (d_cal_err is None and d_expected is not None and bm_df.index[-1] == d_expected)
            universe_meta[m]["benchmark_fresh"] = benchmark_fresh
            last_row = bm_dir.iloc[-1]
            dir_state = str(last_row["direction_state"])
            policy_stance = self.ledger.get_policy_stance(m)
            policy_mode = self.ledger.get_policy_mode(m)
            p_ass = policy_cache.get(m.value, {})

            regime_summary[m.value] = {
                "market": m.value,
                "benchmark": m_cfg.benchmark,
                "as_of": str(bm_dir.index[-1].date()),
                "benchmark_close": round(float(last_row["close"]), 2),
                "direction_state": dir_state,
                "daily_ma60": round(float(last_row["ma60"]), 2) if pd.notna(last_row["ma60"]) else None,
                "cross_count_20": int(last_row["cross_count_20"]),
                "execution_timeframe": tf.value,
                "regime": str(last_row["market_regime"]),
                "volatility_regime": str(last_row["volatility_regime"]),
                "weekly_above_ma20": dir_state == DirectionState.LONG_ONLY.value,
                "dow_trend": "UP" if dir_state == DirectionState.LONG_ONLY.value else ("DOWN" if dir_state == DirectionState.SHORT_ONLY.value else "RANGE"),
                "efficiency_ratio": round(float(last_row["atr_pct"]) * 10.0, 3),
                "adx": 0.0,
                "deviation_200d_pct": 0.0,
                "valuation_size_mult": 1.0,
                "macro_score": 0.0,
                "policy_stance": policy_stance.value,
                "policy_mode": policy_mode,
                "policy_polarity_zh": p_ass.get("polarity_zh", "中性"),
                "policy_score": p_ass.get("score", 0.0),
                "policy_confidence": p_ass.get("confidence", 0.0),
                "policy_summary": p_ass.get("summary_reason", ""),
                "notes": f"日线 MA60={float(last_row['ma60']):.2f} · 近20日穿越 {int(last_row['cross_count_20'])} 次 · 执行周期 {tf.value}",
                "routed_strategies": active_modules,
            }

            acct = accounts.get(m.value, {})
            fx = self.config.fx_to_base(m_cfg.currency)
            m_open = [p for p in open_positions if p["market"] == m.value]
            open_syms = {p["symbol"] for p in m_open}

            # 1. Monitor open positions on execution timeframe (Sec. 9 & 10)
            for p in m_open:
                sym = p["symbol"]
                e_df = exec_cache.get((m, sym))
                d_dir = dir_cache.get((m, sym))
                if e_df is None or e_df.empty or d_dir is None or d_dir.empty:
                    continue

                ind_df = prepare_execution_indicators(e_df, fw, market=m)
                aligned = align_daily_direction_to_execution(d_dir, e_df.index, tf)
                last_bar = live_bars.get((m, sym), e_df.iloc[-1])
                confirmed_close = float(e_df.close.iloc[-1])
                bar_key = str(last_bar.name)
                mark = float(last_bar["close"])
                cur_atr = float(ind_df["atr14"].iloc[-1]) if pd.notna(ind_df["atr14"].iloc[-1]) else max(float(p["entry_atr"]), 1e-6)
                cur_ma20 = float(ind_df["ma20"].iloc[-1]) if pd.notna(ind_df["ma20"].iloc[-1]) else mark
                sym_dir_state = str(aligned["direction_state"].iloc[-1])

                direction = Direction(p["direction"])
                avg_entry = float(p["avg_entry_price"])
                qty = float(p["quantity"])
                cur_stop = float(p["current_stop_price"])
                init_stop = float(p["initial_stop_price"])
                first_entry = float((p.get("plan") or {}).get("initial_entry", avg_entry))
                risk_unit = max(abs(first_entry - init_stop), 1e-6)
                eff_exit_mode = fw.exit_mode_for(m)
                eff_tp_r = fw.fixed_tp_r_mult_for(m)
                tp_2r = first_entry + (1 if direction == Direction.LONG else -1) * eff_tp_r * risk_unit
                upnl = (mark - avg_entry) * qty if direction == Direction.LONG else (avg_entry - mark) * qty
                u_r = (mark - first_entry if direction == Direction.LONG else first_entry - mark) / risk_unit
                u_atr = ((mark - avg_entry) / max(cur_atr, 1e-6)) if direction == Direction.LONG else ((avg_entry - mark) / max(cur_atr, 1e-6))

                entry_dt = pd.Timestamp(p["entry_time"]).tz_localize(None) if pd.Timestamp(p["entry_time"]).tzinfo else pd.Timestamp(p["entry_time"])
                days_held = max(0, (pd.Timestamp.now() - entry_dt).days)
                entry_utc = pd.to_datetime(p["entry_time"], utc=True)
                completed = closes(e_df.index, m, tf)
                bars_held = int((completed > entry_utc).sum())

                expected_dir = DirectionState.LONG_ONLY.value if direction == Direction.LONG else DirectionState.SHORT_ONLY.value
                # A bar can include a pre-entry extreme. Use only the current mark in that case.
                bar_end = closes([last_bar.name], m, tf)[0]
                bar_start = bar_end - pd.Timedelta(hours=4 if tf == Timeframe.H4 else 24)
                if entry_utc > bar_start:
                    stop_ref = mark
                else:
                    stop_ref = float(last_bar["low" if direction == Direction.LONG else "high"])
                stop_breached = bar_end > entry_utc and (stop_ref <= cur_stop if direction == Direction.LONG else stop_ref >= cur_stop)
                tp_hit = (
                    (bar_end > entry_utc and eff_exit_mode == "FIXED_2R" and ((direction == Direction.LONG and mark >= tp_2r) or (direction == Direction.SHORT and mark <= tp_2r)))
                )
                stale_position = m in session_reviews or e_df.index[-1] != expected[m]
                premise_invalid = bars_held > 0 and sym_dir_state != expected_dir
                time_stop_due = fw.enable_time_stop and bars_held >= fw.time_stop_bars and u_r < fw.breakeven_trigger_r_for(m) and not int(p["breakeven_activated"])
                ma20_trail_exit = bars_held > 0 and eff_exit_mode == "MA20_TRAILING" and (
                    (direction == Direction.LONG and confirmed_close < cur_ma20) or (direction == Direction.SHORT and confirmed_close > cur_ma20)
                )

                status_flags: list[str] = []
                if stale_position:
                    status_flags.append("STALE")
                    stop_breached = premise_invalid = ma20_trail_exit = time_stop_due = tp_hit = False
                if stop_breached or premise_invalid or ma20_trail_exit or time_stop_due or tp_hit:
                    reason = ("触及保护止损" if stop_breached else "方向失效" if premise_invalid else
                              f"MA{fw.pullback_ma_period} 收盘离场" if ma20_trail_exit else "时间止损" if time_stop_due else "达到目标")
                    self.ledger.flag_exit(p["position_id"], f"{reason} · {bar_key}")
                    p["pending_exit"] = p.get("pending_exit") or reason
                if stop_breached:
                    status_flags.append("STOP_LOSS" if not int(p["breakeven_activated"]) else "BREAKEVEN")
                    alert = self._emit_alert(
                        dispatcher, push_webhooks, f"STOP:{p['position_id']}:{bar_key}",
                        m.value, sym, "STOP_BREACH", "CRITICAL",
                        f"止损触发警报 | {sym} ({direction.value})",
                        f"- **最新价**: `{mark:.4f}` 已触及止损 `{cur_stop:.4f}`\n- **浮盈亏**: `{upnl:+.2f}` (`{u_r:+.2f}R`)",
                        {"position_id": p["position_id"], "mark": mark, "stop": cur_stop},
                    )
                    if alert:
                        new_alerts.append(alert)

                if tp_hit:
                    status_flags.append("TAKE_PROFIT_2R")
                if premise_invalid:
                    status_flags.append("PREMISE_INVALIDATED")
                    alert = self._emit_alert(
                        dispatcher, push_webhooks, f"PREMISE:{p['position_id']}:{bar_key}",
                        m.value, sym, "PREMISE_INVALIDATED", "WARNING",
                        f"依据消失退出提示 | {sym} (日线 MA60 变为 {sym_dir_state})",
                        f"- **进场依据消失**: 日线 MA60 方向已切换为 `{sym_dir_state}`，按文档第 9.3 节在下一根开盘退出。",
                        {"position_id": p["position_id"], "direction_state": sym_dir_state},
                    )
                    if alert:
                        new_alerts.append(alert)

                if time_stop_due:
                    status_flags.append("TIME_STOP")
                if ma20_trail_exit:
                    status_flags.append("MA20_TRAILING_EXIT")

                be_buf = 0.0
                if fw.breakeven_include_cost_buffer:
                    be_buf = avg_entry * (2.0 * m_cfg.commission_rate + m_cfg.stamp_duty_sell_rate + 2.0 * m_cfg.slippage_bps / 10000.0) * fw.breakeven_cost_buffer_mult
                be_stop = avg_entry + be_buf if direction == Direction.LONG else avg_entry - be_buf

                if not stale_position and not int(p["breakeven_activated"]) and u_r >= fw.breakeven_trigger_r_for(m):
                    status_flags.append("BREAKEVEN_READY")
                    alert = self._emit_alert(
                        dispatcher, push_webhooks, f"BE:{p['position_id']}:{bar_key}",
                        m.value, sym, "BREAKEVEN_READY", "HIGH",
                        f"保本推损提示 (+{fw.breakeven_trigger_r_for(m):g}R) | {sym}",
                        f"- 浮盈已达 `{u_r:+.2f}R`，将止损推至成本价加往返费用缓冲 `{be_stop:.4f}`。",
                        {"position_id": p["position_id"], "suggested_be_stop": round(be_stop, 4)},
                    )
                    if alert:
                        new_alerts.append(alert)

                # Tony 3-Premise Pyramid Add-on check (per-market max_adds/ratios + synced stop lift!)
                adds_cnt = int(p["adds_count"])
                eff_max_adds, eff_pyr_ratios = fw.pyramiding_rules_for(m)
                req_add_r = (
                    fw.pyramid_trigger_r_steps[adds_cnt]
                    if adds_cnt < len(fw.pyramid_trigger_r_steps)
                    else float(adds_cnt + 1)
                )
                if (
                    not stale_position and fw.enable_pyramiding
                    and adds_cnt < eff_max_adds
                    and (not fw.pyramid_requires_breakeven or int(p["breakeven_activated"]) == 1)
                    and not p.get("pending_exit")
                    and not acct.get("cooldown_until") and upnl > 0
                    and u_r >= req_add_r
                    and not premise_invalid
                ):
                    peak_px = float(e_df["high"].tail(15).max()) if direction == Direction.LONG else float(e_df["low"].tail(15).min())
                    re_sig = (
                        detect_tony_pyramid_signal(
                            i=len(e_df) - 1,
                            market=m,
                            symbol=sym,
                            timeframe=tf,
                            direction=direction,
                            add_index=adds_cnt,
                            prev_entry_price=avg_entry,
                            peak_since_prev=peak_px,
                            exec_df=e_df,
                            ind_df=ind_df,
                            aligned_dir_df=aligned,
                            fw=fw,
                        )
                        if fw.enable_tony_pyramid
                        else detect_framework_signals_at_bar(
                            len(e_df) - 1, m, sym, tf, m_cfg.allow_short, e_df, ind_df, aligned, fw
                        )
                    )
                    if re_sig is not None and re_sig.direction == direction:
                        ratio = eff_pyr_ratios[adds_cnt] if adds_cnt < len(eff_pyr_ratios) else (0.5 ** (adds_cnt + 1))
                        step_lbl = "②50%加仓+利润兜底" if adds_cnt == 0 else "③25%加速再加+锁盈"
                        status_flags.append(f"TONY_PYRAMID_READY:{step_lbl}")
                        alert = self._emit_alert(
                            dispatcher, push_webhooks, f"PYR:{p['position_id']}:STEP{adds_cnt + 1}:{bar_key}",
                            m.value, sym, "PYRAMID_READY", "HIGH",
                            f"浮盈滚仓提示 ({step_lbl}) | {sym}",
                            f"- 首仓浮盈已达 `{u_r:+.2f}R`（门槛 `+{req_add_r:g}R`），建议按首仓 `{ratio*100:.0f}%` 递减加仓并同步上移全仓止损至综合保本+费用位。",
                            {"position_id": p["position_id"], "add_step": adds_cnt + 1, "qty_ratio": ratio},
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
                        "bars_held": bars_held,
                        "target_2r_price": round(tp_2r, 4) if eff_exit_mode == "FIXED_2R" else None,
                        "daily_direction": sym_dir_state,
                        "liquidation_price": None,
                        "suggested_breakeven_stop": round(be_stop, 4),
                        "suggested_trailing_stop": round(cur_ma20, 4),
                        "status_flags": status_flags,
                    }
                )

            # 2. Scan fresh entry signals (last 3 execution bars)
            # For A-share with dynamic_full_market enabled, stream all cached eligible stocks one-by-one
            # (zero HTTP requests during scan, <20MB peak extra RAM, exact MA60 pre-filter skips downtrends).
            core_sym_set = set(m_cfg.universe.all_symbols)
            a_share_cutoff: pd.Timestamp | None = None
            a_bench_state: dict[pd.Timestamp, str] = {}
            a_bench_ret60: dict[pd.Timestamp, float] = {}
            if m == Market.A_SHARE:
                a_bench_state = {idx.normalize(): str(v) for idx, v in bm_dir["direction_state"].items()}
                bm_r60 = bm_df["close"].astype(float) / bm_df["close"].astype(float).shift(60) - 1.0
                a_bench_ret60 = {idx.normalize(): (0.0 if pd.isna(v) else float(v)) for idx, v in bm_r60.items()}
                a_bench_dir_state = dir_state
                a_bench_gate_open = benchmark_fresh and (dir_state == DirectionState.LONG_ONLY.value or not fw.enable_a_share_benchmark_gate)
            if m == Market.A_SHARE and m_cfg.universe.dynamic_full_market:
                now_cst = as_of.tz_convert("Asia/Shanghai")
                a_share_cutoff = (
                    now_cst.normalize() if now_cst.hour >= 15 else (now_cst.normalize() - pd.Timedelta(days=1))
                ).tz_localize(None)

            req_warmup = max(60, fw.bb_width_window) if (m == Market.A_SHARE and fw.market_bb_width_quantile.get("A_SHARE", fw.bb_width_quantile) < 0.999) else max(60, fw.direction_ma_period)

            for sym_idx, sym in enumerate(scan_syms):
                if heartbeat_cb is not None and (sym_idx % 200 == 0):
                    heartbeat_cb()
                if sym in open_syms:
                    e_open = exec_cache.get((m, sym))
                    outcomes[sym] = {
                        "symbol": sym,
                        "status": SCAN_STATUS_OPEN_POSITION,
                        "bar_count": int(len(e_open)) if e_open is not None else 0,
                        "last_bar_date": str(e_open.index[-1].date()) if e_open is not None and not e_open.empty else None,
                        "detail": "已有持仓，转入持仓监控",
                        "rank_index": None,
                        "signal": None,
                    }
                    continue
                is_dynamic_extra = m == Market.A_SHARE and sym not in core_sym_set
                if is_dynamic_extra:
                    p_path = self.warehouse._parquet_path(Market.A_SHARE, sym, Timeframe.D1)
                    if not p_path.exists() and refresh:
                        try:
                            self.warehouse.load_ohlcv(
                                Market.A_SHARE,
                                sym,
                                start=start_dt,
                                end=end_dt,
                                timeframe=Timeframe.D1,
                                refresh=True,
                            )
                            if heartbeat_cb is not None:
                                heartbeat_cb()
                        except Exception as miss_exc:
                            logger.debug("Dynamic missing-file fetch failed for %s: %s", sym, miss_exc)
                    if not p_path.exists():
                        skipped_dynamic += 1
                        outcomes[sym] = {
                            "symbol": sym,
                            "status": SCAN_STATUS_DOWNLOAD_TIMEOUT,
                            "bar_count": 0,
                            "last_bar_date": None,
                            "detail": "动态缓存文件缺失",
                            "rank_index": None,
                            "signal": None,
                        }
                        continue
                    try:
                        raw_d = pd.read_parquet(p_path)
                    except Exception as exc:
                        skipped_dynamic += 1
                        outcomes[sym] = {
                            "symbol": sym,
                            "status": SCAN_STATUS_STORAGE_ERROR,
                            "bar_count": 0,
                            "last_bar_date": None,
                            "detail": f"Parquet 读取失败 ({type(exc).__name__})",
                            "rank_index": None,
                            "signal": None,
                        }
                        continue
                    if raw_d.empty:
                        skipped_dynamic += 1
                        outcomes[sym] = {
                            "symbol": sym,
                            "status": SCAN_STATUS_DOWNLOAD_TIMEOUT,
                            "bar_count": 0,
                            "last_bar_date": None,
                            "detail": "行情文件为空",
                            "rank_index": None,
                            "signal": None,
                        }
                        continue
                    if not isinstance(raw_d.index, pd.DatetimeIndex):
                        raw_d = normalize_ohlcv(raw_d)
                    upper_dt = min(end_dt, a_share_cutoff) if a_share_cutoff is not None else end_dt
                    d_df_cur = raw_d.loc[(raw_d.index >= start_dt) & (raw_d.index <= upper_dt)]
                    bar_cnt = int(len(d_df_cur))
                    last_dt_str = str(d_df_cur.index[-1].date()) if bar_cnt > 0 else None
                    if bar_cnt < req_warmup:
                        skipped_dynamic += 1
                        outcomes[sym] = {
                            "symbol": sym,
                            "status": SCAN_STATUS_WARMUP_INSUFFICIENT,
                            "bar_count": bar_cnt,
                            "last_bar_date": last_dt_str,
                            "detail": f"仅有 {bar_cnt} 根日线，不足预热门槛 {req_warmup} 根",
                            "rank_index": None,
                            "signal": None,
                        }
                        continue
                    if _is_suspended_bar(d_df_cur):
                        outcomes[sym] = {
                            "symbol": sym,
                            "status": SCAN_STATUS_SUSPENDED,
                            "bar_count": bar_cnt,
                            "last_bar_date": last_dt_str,
                            "detail": "目标交易日停牌或零成交",
                            "rank_index": None,
                            "signal": None,
                        }
                        continue
                    if d_df_cur.index[-1] != expected[m]:
                        if refresh and d_df_cur.index[-1] < expected[m]:
                            try:
                                refreshed_df = self.warehouse.load_ohlcv(
                                    Market.A_SHARE,
                                    sym,
                                    start=expected[m] - pd.Timedelta(days=15),
                                    end=end_dt,
                                    timeframe=Timeframe.D1,
                                    refresh=True,
                                )
                                if not refreshed_df.empty:
                                    raw_d2 = pd.read_parquet(p_path)
                                    if not isinstance(raw_d2.index, pd.DatetimeIndex):
                                        raw_d2 = normalize_ohlcv(raw_d2)
                                    d_df_cur = raw_d2.loc[(raw_d2.index >= start_dt) & (raw_d2.index <= upper_dt)]
                                    bar_cnt = int(len(d_df_cur))
                                    last_dt_str = str(d_df_cur.index[-1].date()) if bar_cnt > 0 else None
                                    if heartbeat_cb is not None:
                                        heartbeat_cb()
                            except Exception as ref_exc:
                                logger.debug("Dynamic stale top-up failed for %s: %s", sym, ref_exc)
                    if d_df_cur.index[-1] != expected[m]:
                        skipped_dynamic += 1
                        outcomes[sym] = {
                            "symbol": sym,
                            "status": SCAN_STATUS_STALE_DATA,
                            "bar_count": bar_cnt,
                            "last_bar_date": last_dt_str,
                            "detail": f"行情滞后，应为 {expected[m].date()}，实际 {last_dt_str}",
                            "rank_index": None,
                            "signal": None,
                        }
                        continue
                    a_share_scanned_count += 1
                    # Exact zero-loss fast pre-filter for long-only A-share:
                    # if close <= MA60 on all 3 most recent bars, LONG_ONLY is mathematically impossible.
                    if not m_cfg.allow_short:
                        c_arr = d_df_cur["close"].to_numpy(dtype=float, copy=False)
                        p_ma = fw.direction_ma_period
                        if len(c_arr) < p_ma + 2:
                            outcomes[sym] = {
                                "symbol": sym,
                                "status": SCAN_STATUS_WARMUP_INSUFFICIENT,
                                "bar_count": bar_cnt,
                                "last_bar_date": last_dt_str,
                                "detail": f"仅有 {bar_cnt} 根日线，不足 MA{p_ma} 预热",
                                "rank_index": None,
                                "signal": None,
                            }
                            continue
                        if (
                            c_arr[-1] <= c_arr[-p_ma:].mean()
                            and c_arr[-2] <= c_arr[-p_ma - 1 : -1].mean()
                            and c_arr[-3] <= c_arr[-p_ma - 2 : -2].mean()
                        ):
                            fast_dir = compute_last_direction_state(
                                d_df_cur,
                                ma_period=fw.direction_ma_period,
                                confirm_bars=fw.direction_confirm_bars,
                                cross_lookback=fw.direction_cross_lookback,
                                max_crosses=fw.direction_max_crosses,
                            )
                            outcomes[sym] = {
                                "symbol": sym,
                                "status": SCAN_STATUS_NO_SIGNAL,
                                "bar_count": bar_cnt,
                                "last_bar_date": last_dt_str,
                                "direction_state": fast_dir,
                                "detail": "近3日收盘均未站上MA60，无多头信号",
                                "rank_index": None,
                                "signal": None,
                            }
                            continue
                    e_df = d_df_cur
                    d_dir = compute_daily_direction_series(
                        d_df_cur,
                        ma_period=fw.direction_ma_period,
                        confirm_bars=fw.direction_confirm_bars,
                        cross_lookback=fw.direction_cross_lookback,
                        max_crosses=fw.direction_max_crosses,
                        atr_period=fw.atr_period,
                    )
                else:
                    e_df = exec_cache.get((m, sym))
                    d_df_cur = daily_cache.get((m, sym))
                    d_dir = dir_cache.get((m, sym))
                    if e_df is None or d_df_cur is None or d_dir is None or d_dir.empty:
                        err_st, err_dtl = load_errors.get((m, sym), (SCAN_STATUS_DOWNLOAD_TIMEOUT, "行情加载失败"))
                        outcomes[sym] = {
                            "symbol": sym,
                            "status": err_st,
                            "bar_count": int(len(e_df)) if e_df is not None else 0,
                            "last_bar_date": str(e_df.index[-1].date()) if e_df is not None and not e_df.empty else None,
                            "detail": err_dtl,
                            "rank_index": None,
                            "signal": None,
                        }
                        continue
                    bar_cnt = int(len(e_df))
                    last_dt_str = str(e_df.index[-1].date()) if tf == Timeframe.D1 else e_df.index[-1].isoformat()
                    if bar_cnt < max(60, fw.direction_ma_period):
                        outcomes[sym] = {
                            "symbol": sym,
                            "status": SCAN_STATUS_WARMUP_INSUFFICIENT,
                            "bar_count": bar_cnt,
                            "last_bar_date": last_dt_str,
                            "detail": f"仅有 {bar_cnt} 根K线，不足预热门槛 {max(60, fw.direction_ma_period)} 根",
                            "rank_index": None,
                            "signal": None,
                        }
                        continue
                    if _is_suspended_bar(e_df):
                        outcomes[sym] = {
                            "symbol": sym,
                            "status": SCAN_STATUS_SUSPENDED,
                            "bar_count": bar_cnt,
                            "last_bar_date": last_dt_str,
                            "detail": "目标交易日停牌或零成交",
                            "rank_index": None,
                            "signal": None,
                        }
                        continue
                    if m == Market.A_SHARE:
                        a_share_scanned_count += 1

                bar_cnt = int(len(e_df))
                last_dt_str = str(e_df.index[-1].date()) if tf == Timeframe.D1 else e_df.index[-1].isoformat()
                ind_df = prepare_execution_indicators(e_df, fw, market=m)
                aligned = align_daily_direction_to_execution(d_dir, e_df.index, tf)
                last_dir_state = str(aligned["direction_state"].iloc[-1]) if not aligned.empty else DirectionState.NO_TRADE.value

                recent_hits: list[tuple[int, Any]] = []
                start_i = max(0, len(e_df) - 3)
                for i in range(start_i, len(e_df)):
                    sig = detect_framework_signals_at_bar(i, m, sym, tf, m_cfg.allow_short, e_df, ind_df, aligned, fw)
                    if sig is not None:
                        recent_hits.append((i, sig))

                symbol_stale = e_df.index[-1] != expected[m]
                benchmark_stale = not benchmark_fresh
                stale = benchmark_stale or symbol_stale
                bm_last_str = str(bm_df.index[-1].date()) if not bm_df.empty else "未知"
                exp_dt_str = str(expected[m].date()) if tf == Timeframe.D1 else expected[m].isoformat()
                if (
                    m not in session_reviews
                    and not stale
                    and (not recent_hits or recent_hits[-1][1].timestamp != e_df.index[-1])
                ):
                    obs_rows = observations(m, sym, tf, e_df, d_df_cur, ind_df, aligned, fw, m_cfg.allow_short)
                    if sym_names.get(sym):
                        for ob in obs_rows:
                            ob["symbol_name"] = sym_names[sym]
                    watchlist.extend(obs_rows)
                if not recent_hits:
                    if symbol_stale:
                        out_st = SCAN_STATUS_STALE_DATA
                        out_dtl = f"标的行情滞后（应为 {exp_dt_str}，实际 {last_dt_str}）"
                    elif benchmark_stale:
                        out_st = SCAN_STATUS_BENCHMARK_STALE
                        out_dtl = f"基准 {m_cfg.benchmark} 滞后（应为 {exp_dt_str}，基准实际 {bm_last_str}；本标的行情已更新至 {last_dt_str}）"
                    else:
                        out_st = SCAN_STATUS_NO_SIGNAL
                        out_dtl = "数据完整，未触发入场信号"
                    outcomes[sym] = {
                        "symbol": sym,
                        "status": out_st,
                        "bar_count": bar_cnt,
                        "last_bar_date": last_dt_str,
                        "direction_state": last_dir_state,
                        "detail": out_dtl,
                        "rank_index": None,
                        "signal": None,
                    }
                    continue
                sig_idx, sig = recent_hits[-1]
                if m == Market.A_SHARE and not fw.tony_canonical_mode and fw.enable_a_share_strength_ranking:
                    s_score, rs60_pct, turn_yi = compute_a_share_strength(
                        e_df, sig_idx, a_bench_ret60.get(sig.timestamp.normalize(), 0.0)
                    )
                    sig = replace(sig, strength_score=s_score, rs60_pct=rs60_pct, turnover_yi=turn_yi)
                entry_ref = sig.signal_close
                # P0-2: Consume the single authoritative stop_price from the strategy signal!
                if sig.stop_price > 0 and sig.stop_distance > 0:
                    stop_px = sig.stop_price
                    stop_dist = sig.stop_distance
                else:
                    s_res = compute_signal_stop(
                        direction=sig.direction,
                        entry_price=entry_ref,
                        signal_bar_low=sig.signal_bar_low,
                        signal_bar_high=sig.signal_bar_high,
                        signal_atr=sig.signal_atr,
                        fw=fw,
                        module=sig.module,
                    )
                    if s_res is None:
                        outcomes[sym] = {
                            "symbol": sym,
                            "status": SCAN_STATUS_NO_SIGNAL,
                            "bar_count": bar_cnt,
                            "last_bar_date": last_dt_str,
                            "detail": "止损距离超限或无效，放弃信号",
                            "rank_index": None,
                            "signal": None,
                        }
                        continue
                    stop_px, stop_dist = s_res
                eff_exit_mode_sig = fw.exit_mode_for(m)
                eff_tp_r_sig = fw.fixed_tp_r_mult_for(m)
                target_px = (
                    (entry_ref + eff_tp_r_sig * stop_dist if sig.direction == Direction.LONG else entry_ref - eff_tp_r_sig * stop_dist)
                    if eff_exit_mode_sig == "FIXED_2R"
                    else None
                )

                # Tiered drawdown anti-blowup throttle + High-Conviction heavy sizing
                eff_dd_pct = market_dd_pct_map.get(m, current_dd_pct) if fw.per_market_dd_throttle else current_dd_pct
                dd_ratio = eff_dd_pct / 100.0
                dd_mult = 1.0
                allow_heavy = True
                dd_block = ""
                if fw.enable_tiered_dd_throttle:
                    if dd_ratio >= fw.dd_tier2_pct:
                        # Only require HIGH-conviction filter when conviction sizing is enabled (prevents Tony permanent deadlock!)
                        if fw.enable_conviction_sizing and sig.conviction_tier != "HIGH":
                            dd_block = f"DD_TIER2_DEFENSE (-{eff_dd_pct:.1f}% 仅允许A级重仓信号修复)"
                        dd_mult = fw.dd_tier2_mult
                        allow_heavy = False
                    elif dd_ratio >= fw.dd_tier1_pct:
                        dd_mult = fw.dd_tier1_mult
                        allow_heavy = False

                conv_mult = sig.risk_multiplier if (fw.enable_conviction_sizing and allow_heavy) else (0.5 if sig.conviction_tier == "LOW" else 1.0)
                eff_risk_pct = fw.initial_risk_pct_for(m) * conv_mult * dd_mult
                comp_cap = fw.compounding_cap_for(m)
                if comp_cap > 1.0 and market_init_ccy.get(m, 0.0) > 0:
                    eff_risk_pct *= min(comp_cap, max(1.0, market_eq_ccy.get(m, 0.0) / market_init_ccy[m]))

                slip_rate = m_cfg.slippage_bps / 10000.0
                est_unit_cost = entry_ref * (2.0 * m_cfg.commission_rate + m_cfg.stamp_duty_sell_rate + 2.0 * slip_rate)
                m_cash = float(acct.get("active_cash", m_cfg.initial_capital))
                sizing_eq_base = (max(market_eq_ccy.get(m, m_cash), 0.0) * fx) if independent else global_eq_base
                risk_budget_base = sizing_eq_base * eff_risk_pct
                risk_budget_base = min(risk_budget_base, m_cash * fx * fw.max_sub_account_trade_risk_pct, sizing_eq_base * fw.idea_max_risk_pct)
                risk_budget_ccy = risk_budget_base / max(fx, 1e-9)
                raw_qty = risk_budget_ccy / max(stop_dist + est_unit_cost, 1e-9)

                lev_cap = strategy_leverage_cap(m, m_cfg, fw, sig.conviction_tier == "HIGH" and allow_heavy)
                max_notional = m_cash * lev_cap * 0.90
                raw_qty = min(raw_qty, max_notional / max(entry_ref, 1e-9))
                qty = self.assets.round_lot_quantity(m, sym, raw_qty)

                actual_risk_base = stop_dist * qty * fx
                est_cost_base = est_unit_cost * qty * fx
                actual_risk_pct = ((actual_risk_base + est_cost_base) / max(sizing_eq_base, 1e-9)) * 100.0
                notional = entry_ref * qty
                lev = round(min(lev_cap, max(1.0, notional / max(m_cash * 0.85, 1e-6))), 2) if notional > m_cash else 1.0
                margin_req = notional / max(lev, 1.0)

                block_reason = ""
                block_code = ""
                is_expired_sig = False
                signal_bar = e_df.loc[[sig.timestamp]]
                confirmed_at = bar_closes(signal_bar, m, tf)[0]
                last_exit = last_closed.get((m.value, sym, sig.direction.value))
                if m in session_reviews:
                    is_expired_sig = True
                    block_reason = "交易日历与最新合约日线不同步，仅复核上个共同收盘日，禁止入单"
                    block_code = "SESSION_REVIEW_ONLY"
                elif recovery_only:
                    is_expired_sig = True
                    block_reason = "补扫恢复任务仅记录决策，信号已过期禁止入单"
                    block_code = "RECOVERY_ONLY_EXPIRED"
                elif not universe_meta.get(m, {}).get("universe_refresh_ready", True):
                    u_reason = str(universe_meta.get(m, {}).get("universe_refresh_reason") or "UNIVERSE_REFRESH_PENDING")
                    block_reason = f"当日动态候选池尚未刷新完成（{u_reason}），仅保留诊断结果，禁止发单"
                    block_code = u_reason
                elif symbol_stale:
                    block_reason = f"标的行情滞后（应为 {exp_dt_str}，实际 {last_dt_str}），请刷新后重新扫描"
                    block_code = "STALE_DATA"
                elif benchmark_stale:
                    block_reason = f"基准 {m_cfg.benchmark} 行情滞后（应为 {exp_dt_str}，基准实际 {bm_last_str}），暂停新增风险"
                    block_code = "BENCHMARK_STALE"
                elif sig.timestamp != e_df.index[-1]:
                    is_expired_sig = True
                    block_reason = "历史信号仅供复盘"
                    block_code = "HISTORICAL_EXPIRED"
                elif last_exit and confirmed_at <= pd.to_datetime(last_exit, utc=True):
                    block_reason = "平仓后需等待新的同向信号"
                    block_code = "POST_EXIT_COOLDOWN"
                elif acct.get("cooldown_until"):
                    block_reason = "冷静期内禁止开仓和加仓"
                    block_code = "ACCOUNT_COOLDOWN"
                else:
                    sm_cur = self.ledger.get_safe_mode()
                    mh_cur = market_halts_map.get(m.value) or {"active": False, "reason": ""}
                    u_verdict = evaluate_unified_account_and_market_risk(
                        config=self.config,
                        market=m,
                        action="OPEN",
                        market_dd_ratio=market_dd_pct_map.get(m, 0.0) / 100.0,
                        global_dd_ratio=current_dd_pct / 100.0,
                        market_halt_active=bool(mh_cur.get("active", False)),
                        market_halt_reason=str(mh_cur.get("reason") or ""),
                        account_kill_switch_active=bool(ks.get("active", False)),
                        account_kill_switch_reason="PORTFOLIO_RISK_HALT" if dd_halt_triggered else "KILL_SWITCH_OR_RISK_HALT",
                        safe_mode_active=bool(sm_cur.get("safe_mode", False)),
                        safe_mode_reason="SAFE_MODE_VERSION_MISMATCH",
                    )
                    if not u_verdict.allowed:
                        block_code = "PORTFOLIO_RISK_HALT" if (u_verdict.block_code == "KILL_SWITCH_OR_RISK_HALT" and dd_halt_triggered) else u_verdict.block_code
                        block_reason = block_code if block_code in {"SAFE_MODE_VERSION_MISMATCH", "KILL_SWITCH_OR_RISK_HALT", "PORTFOLIO_RISK_HALT"} else u_verdict.block_reason
                if not block_reason:
                    if dd_block:
                        block_reason = dd_block
                        block_code = "DD_TIER2_DEFENSE"
                    elif (
                        m == Market.A_SHARE
                        and not fw.tony_canonical_mode
                        and fw.enable_a_share_benchmark_gate
                        and a_bench_state.get(sig.timestamp.normalize()) != DirectionState.LONG_ONLY.value
                    ):
                        bm_st = a_bench_state.get(sig.timestamp.normalize(), "UNKNOWN")
                        block_reason = f"A股大盘总闸门拦截（沪深300={bm_st}，非MA60多头）"
                        block_code = "A_SHARE_BENCHMARK_GATE"
                    elif qty <= 0:
                        block_reason = "QTY_BELOW_MIN_LOT"
                        block_code = "QTY_BELOW_MIN_LOT"
                sig_item = {
                    **evidence(sig, e_df, ind_df),
                    "market": m.value,
                    "symbol": sym,
                    "symbol_name": sym_names.get(sym, ""),
                    "signal_date": str(sig.timestamp) if tf == Timeframe.H4 else str(sig.timestamp.date()),
                    "direction": sig.direction.value,
                    "direction_state": last_dir_state,
                    "timeframe": tf.value,
                    "strategy": sig.module,
                    "setup_type": sig.setup_type,
                    "strategy_version": sig.strategy_version or fw.rule_version,
                    "supporting_strategies": [sig.module],
                    "conviction_tier": sig.conviction_tier,
                    "conviction_score": sig.conviction_score,
                    "strength_score": round(sig.strength_score, 2)
                    if sig.strength_score is not None
                    else None,
                    "rs60_pct": sig.rs60_pct,
                    "turnover_yi": sig.turnover_yi,
                    "risk_multiplier": round(conv_mult * dd_mult, 2),
                    "risk_budget_pct": round(actual_risk_pct, 3),
                    "reserved_portfolio_risk_pct": round(risk_book.total_committed_risk_pct, 3),
                    "score_breakdown": {
                        "conviction_score": sig.conviction_score,
                        "conviction_mult": round(conv_mult, 2),
                        "dd_throttle_mult": round(dd_mult, 2),
                        "initial_risk_pct": round(actual_risk_pct, 3),
                        "atr14": round(sig.signal_atr, 4),
                    },
                    "entry_price": round(entry_ref, 4),
                    "stop_price": round(stop_px, 4),
                    "stop_distance": round(stop_dist, 4),
                    "target_price": round(target_px, 4) if target_px is not None else None,
                    "signal_bar_low": round(sig.signal_bar_low, 4),
                    "signal_bar_high": round(sig.signal_bar_high, 4),
                    "signal_atr": round(sig.signal_atr, 4),
                    "expected_rr": round(eff_tp_r_sig, 2) if eff_exit_mode_sig == "FIXED_2R" else 0.0,
                    "suggested_qty": round(qty, 4),
                    "suggested_margin": round(margin_req, 2),
                    "suggested_leverage": lev,
                    "approved": False,
                    "expired": is_expired_sig,
                    "confirmed_at": confirmed_at.isoformat(),
                    "bar_source": str(signal_bar.iloc[0].get("bar_source", "")),
                    "benchmark_bar_source": str(bm_df.iloc[-1].get("bar_source", "")),
                    "block_reason": block_reason,
                    "block_code": block_code,
                    "reason": sig.reason,
                }
                candidates.append((sig, sig_item, actual_risk_base, est_cost_base, allow_heavy, margin_req, sig.timestamp == e_df.index[-1], bar_cnt, last_dt_str, symbol_stale, benchmark_stale))

        free_cash = {m: float(accounts.get(m.value, {}).get("active_cash", 0)) - pending_margin[m] for m in self.config.markets}
        market_rank_seq: dict[Market, int] = {}
        latest_bar_rank_seq: dict[Market, int] = {}
        for sig, sig_item, risk, costs, allow_heavy, margin, is_latest_bar, bar_cnt, last_dt_str, sig_sym_stale, sig_bm_stale in sorted(candidates, key=lambda c: allocation_priority(c[0])):
            m, sym, tf = sig.market, sig.symbol, sig.timeframe
            market_rank_seq[m] = market_rank_seq.get(m, 0) + 1
            rank_idx = market_rank_seq[m]
            sig_item["rank_index"] = rank_idx
            if is_latest_bar:
                latest_bar_rank_seq[m] = latest_bar_rank_seq.get(m, 0) + 1
                sig_item["latest_bar_rank_index"] = latest_bar_rank_seq[m]
            if not sig_item["block_reason"]:
                if sym in occupied[m]:
                    sig_item["block_reason"] = "该标的已有持仓或未完成委托"
                    sig_item["block_code"] = "ALREADY_OCCUPIED"
                elif len(occupied[m]) >= self.config.markets[m].max_open_positions:
                    sig_item["block_reason"] = "已达市场持仓名额上限（含预留）"
                    sig_item["block_code"] = "MARKET_SLOT_CAP"
                elif margin > free_cash[m]:
                    sig_item["block_reason"] = "可用保证金不足（含预留）"
                    sig_item["block_code"] = "INSUFFICIENT_MARGIN"
                else:
                    book = market_books.get(m, risk_book) if independent else risk_book
                    alloc = book.try_reserve(
                        market=m, symbol=sym, direction=sig.direction, risk_base=risk, estimated_cost_base=costs,
                        high_conviction_boost=(sig.conviction_tier == "HIGH" and allow_heavy),
                    )
                    if alloc.approved:
                        occupied[m].add(sym)
                        slots[m.value]["reserved"] += 1
                        free_cash[m] -= margin
                    else:
                        sig_item["block_reason"] = alloc.reason
                        sig_item["block_code"] = alloc.reason
            sig_item["reserved_portfolio_risk_pct"] = round((market_books.get(m, risk_book) if independent else risk_book).total_committed_risk_pct, 3)
            sig_item["approved"] = (not sig_item["block_reason"]) and (not recovery_only)
            entry_signals.append(sig_item)
            if sig_sym_stale:
                out_status = SCAN_STATUS_STALE_DATA
            elif sig_bm_stale:
                out_status = SCAN_STATUS_BENCHMARK_STALE
            elif sig_item["approved"]:
                out_status = SCAN_STATUS_SIGNAL_APPROVED
            elif sig_item.get("expired") or recovery_only:
                out_status = SCAN_STATUS_SIGNAL_EXPIRED
            else:
                out_status = SCAN_STATUS_SIGNAL_BLOCKED
            symbol_outcomes.setdefault(m, {})[sym] = {
                "symbol": sym,
                "status": out_status,
                "bar_count": bar_cnt,
                "last_bar_date": last_dt_str,
                "direction_state": sig_item["direction_state"],
                "detail": sig_item["block_reason"] or sig_item["reason"],
                "rank_index": rank_idx,
                "signal": sig_item,
            }
            if sig_item["approved"] and is_latest_bar and not recovery_only:
                target_px, entry_ref, stop_px = sig_item["target_price"], sig_item["entry_price"], sig_item["stop_price"]
                qty, lev = sig_item["suggested_qty"], sig_item["suggested_leverage"]
                tp_str = f"{target_px:.4f}" if target_px is not None else f"MA{fw.pullback_ma_period}收盘破位跟踪"
                alert = self._emit_alert(
                    dispatcher,
                    eff_push,
                    f"FW_ENTRY:{m.value}:{sym}:{sig.timestamp}:{sig.direction.value}",
                    m.value,
                    sym,
                    "ENTRY_SIGNAL",
                    "HIGH",
                    f"[{sig.module}] {m.value} {sym} {sig.direction.value} ({tf.value})",
                    (
                        f"- **触发规则**: {sig.reason}\n"
                        f"- **参考价**: `{entry_ref:.4f}` | **2×ATR止损**: `{stop_px:.4f}` | **止盈目标**: `{tp_str}`\n"
                        f"- **风险定仓 ({fw.initial_risk_pct*100:.2f}%)**: 数量 `{qty}` | 杠杆 `{lev}x` | 当前组合总风险 `{current_open_risk_pct:.2f}% / {fw.max_portfolio_risk_pct*100:.1f}%`"
                    ),
                    sig_item,
                )
                if alert:
                    new_alerts.append(alert)

        # Build exact per-market coverage summaries (distinguishing warmup/suspended vs real data faults!)
        a_fault_skips = 0
        a_warmup_skips = 0
        a_suspended_skips = 0
        for m in sorted(target_markets, key=lambda x: x.value):
            if m in calendar_paused:
                continue
            meta = universe_meta.get(m, {"universe_known": False, "universe_symbols": None, "universe_count": None, "target_close_date": "", "benchmark_fresh": False})
            out_map = symbol_outcomes.get(m, {})
            results_list = list(out_map.values())
            counts: dict[str, int] = {}
            for r in results_list:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
            fault_cnt = sum(counts.get(st, 0) for st in SCAN_FAULT_STATUSES)
            uni_refresh_ready = bool(meta.get("universe_refresh_ready", True))
            uni_refresh_reason = str(meta.get("universe_refresh_reason") or "OK")
            uni_readiness = meta.get("universe_readiness") or {}
            clock_audit = (
                evaluate_close_boundaries(m, meta["target_close_date"], as_of)
                if (is_okx_swap_market(m) and meta.get("target_close_date"))
                else None
            )
            review = session_reviews.get(m) or {}
            clock_audit = review.get("clock", clock_audit)
            clock_ok = True if clock_audit is None else bool(clock_audit.get("clock_consistent", True))
            is_complete = (
                bool(meta["universe_known"])
                and uni_refresh_ready
                and bool(meta["benchmark_fresh"])
                and fault_cnt == 0
                and clock_ok
            )
            market_coverage[m.value] = {
                "market": m.value,
                "target_close_date": meta["target_close_date"],
                "universe_known": bool(meta["universe_known"]),
                "universe_count": meta["universe_count"],
                "universe_symbols": meta["universe_symbols"],
                "universe_refresh_ready": uni_refresh_ready,
                "universe_refresh_reason": uni_refresh_reason,
                "universe_trade_date": meta.get("universe_trade_date"),
                "universe_raw_sha256": uni_readiness.get("raw_sha256"),
                "universe_eligible_sha256": uni_readiness.get("eligible_sha256"),
                "universe_source_manifest": uni_readiness.get("manifest"),
                "universe_eligible_symbols": uni_readiness.get("eligible_symbols"),
                "benchmark_fresh": bool(meta["benchmark_fresh"]),
                "clock_consistent": clock_ok,
                "contract_source_audit": {
                    "is_swap_market": is_okx_swap_market(m),
                    "signal_price_source": "okx:swap" if is_okx_swap_market(m) else "exchange_bar",
                    "execution_contract_source": "okx:swap" if is_okx_swap_market(m) else "local_ledger",
                    "clock": clock_audit,
                    **review,
                },
                "is_complete_coverage": is_complete,
                "fault_count": fault_cnt,
                "status_counts": counts,
                "classified_total": len(results_list),
                "symbol_results": results_list,
            }
            if m == Market.A_SHARE:
                a_fault_skips = fault_cnt
                a_warmup_skips = counts.get(SCAN_STATUS_WARMUP_INSUFFICIENT, 0)
                a_suspended_skips = counts.get(SCAN_STATUS_SUSPENDED, 0)

        if a_fault_skips > 0:
            gaps.append(f"A 股存在 {a_fault_skips} 只数据故障/滞后标的（已与 {a_warmup_skips} 只预热不足、{a_suspended_skips} 只停牌分列）")
        entry_signals.sort(key=lambda x: not x["approved"])

        # Bound A-share full-market payload size so UI polling stays snappy while keeping ALL approved signals
        a_u_cfg = self.config.markets[Market.A_SHARE].universe
        a_share_total_signals = sum(1 for x in entry_signals if x["market"] == Market.A_SHARE.value)
        if a_u_cfg.dynamic_full_market:
            max_sig = max(10, int(a_u_cfg.max_entry_signals))
            kept_signals = []
            a_seen = 0
            for item in entry_signals:
                if item["market"] == Market.A_SHARE.value:
                    if item["approved"] or a_seen < max_sig:
                        kept_signals.append(item)
                        a_seen += 1
                else:
                    kept_signals.append(item)
            entry_signals = kept_signals

            max_obs = max(10, int(a_u_cfg.max_watchlist_observations))
            non_a_obs = [w for w in watchlist if w.get("market") != Market.A_SHARE.value]
            a_obs = sorted(
                [w for w in watchlist if w.get("market") == Market.A_SHARE.value],
                key=lambda x: x["distance_atr"],
            )[:max_obs]
            watchlist = non_a_obs + a_obs

        a_cov = market_coverage.get(Market.A_SHARE.value, {})
        return {
            "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "recovery_only": recovery_only,
            "regimes": regime_summary,
            "entry_signals": entry_signals,
            "watchlist": sorted(watchlist, key=lambda x: x["distance_atr"]),
            "data_gaps": gaps,
            "market_coverage": market_coverage,
            "paused_calendar_markets": {m.value: info for m, info in calendar_paused.items()},
            "parity_context": {
                "global_equity_base": round(global_eq_base, 4),
                "open_risk_base": round(current_open_risk_base, 4),
                "market_open_risk_base": {mk.value: round(val, 4) for mk, val in market_open_risk_base.items()},
                "global_dd_ratio": round(current_dd_pct / 100.0, 6),
                "market_dd_ratios": {mk.value: round(val / 100.0, 6) for mk, val in market_dd_pct_map.items()},
                "market_equity_by_market": {mk.value: round(val, 4) for mk, val in market_eq_ccy.items()},
                "free_cash_by_market": {mk.value: round(float(accounts.get(mk.value, {}).get("active_cash", self.config.markets[mk].initial_capital)), 4) for mk in self.config.markets},
                "open_symbols_by_market": {mk.value: sorted({p["symbol"] for p in open_positions if p["market"] == mk.value}) for mk in self.config.markets},
                "safe_mode_active": bool(self.ledger.get_safe_mode().get("safe_mode", False)),
                "kill_switch_active": bool(ks.get("active", False)),
                "market_halts_active": {mk_k: bool(mh_v.get("active", False)) for mk_k, mh_v in market_halts_map.items()},
            },
            "position_monitors": position_monitors,
            "new_alerts_count": len(new_alerts),
            "accounts": self.ledger.get_market_accounts(),
            "market_equity": {mk.value: round(v, 2) for mk, v in market_eq_ccy.items()},
            "a_share_scan_stats": {
                "dynamic_enabled": a_u_cfg.dynamic_full_market,
                "universe_known": a_cov.get("universe_known", not a_u_cfg.dynamic_full_market),
                "universe_count": a_cov.get("universe_count"),
                "skipped_symbols": skipped_dynamic,
                "fault_symbols": a_fault_skips,
                "warmup_insufficient_symbols": a_warmup_skips,
                "suspended_symbols": a_suspended_skips,
                "scanned_symbols": a_share_scanned_count if Market.A_SHARE in target_markets else 0,
                "total_signals_found": a_share_total_signals,
                "benchmark_gate_enabled": fw.enable_a_share_benchmark_gate,
                "benchmark_gate_open": a_bench_gate_open,
                "benchmark_direction_state": a_bench_dir_state,
                "strength_ranking_enabled": fw.enable_a_share_strength_ranking,
            },
            "portfolio_risk": {
                "rule_version": fw.rule_version,
                "exit_mode": fw.exit_mode,
                "market_slots": slots,
                "portfolio_equity_base": global_eq_base,
                "current_open_risk_pct": round(current_open_risk_pct, 3),
                "reserved_total_risk_pct": round(risk_book.total_committed_risk_pct, 3),
                "available_risk_pct": round(risk_book.available_risk_pct, 3),
                "max_portfolio_risk_pct": round(fw.max_portfolio_risk_pct * 100.0, 2),
                "us_long_risk_pct": round(us_long_risk_pct, 3),
                "us_short_risk_pct": round(us_short_risk_pct, 3),
                "max_correlated_us_risk_pct": round(fw.max_correlated_us_risk_pct * 100.0, 2),
                "current_drawdown_pct": round(current_dd_pct, 2),
                "global_high_water_mark": round(global_hwm_base, 2),
                "drawdown_halt_pct": round(fw.drawdown_halt_pct * 100.0, 1),
                "dd_throttle_mult": round(portfolio_dd_mult, 2),
                "dd_tier": (
                    "HALT"
                    if dd_halt_triggered
                    else (
                        "TIER2_DEFENSE"
                        if (fw.enable_tiered_dd_throttle and current_dd_pct >= fw.dd_tier2_pct * 100.0)
                        else (
                            "TIER1_DEFENSE"
                            if (fw.enable_tiered_dd_throttle and current_dd_pct >= fw.dd_tier1_pct * 100.0)
                            else "NORMAL"
                        )
                    )
                ),
                "risk_halt_triggered": dd_halt_triggered,
                "market_drawdowns_pct": {k.value: round(v, 2) for k, v in market_dd_pct_map.items()},
                "market_halts": self.ledger.get_market_halts(),
                "margin_isolation": detect_okx_margin_isolation_mode(self.config),
                "initial_risk_pct": round(fw.initial_risk_pct * 100.0, 2),
                "addon_risk_pct": round(fw.addon_risk_pct * 100.0, 2),
                "idea_max_risk_pct": round(fw.idea_max_risk_pct * 100.0, 2),
            },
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
