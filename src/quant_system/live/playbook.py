"""Trader Action Playbook (`今日待执行动作清单`), 3-Part Position Attribution & Formal Strategy Ledger Service."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant_system.core.config import AppConfig
from quant_system.core.industry_map import resolve_symbol_industry
from quant_system.core.models import Direction, Market, Timeframe, is_okx_swap_market
from quant_system.data.funding_archiver import compute_position_accrued_funding
from quant_system.data.pit_a_share import min_lot_for_cn_symbol, round_cn_order_shares
from quant_system.data.store import DataWarehouse
from quant_system.live.discipline import closes
from quant_system.live.ledger import PortfolioLedger
from quant_system.regime.ma60_filter import align_daily_direction_to_execution, compute_daily_direction_series
from quant_system.strategies.decision_kernel import compute_breakeven_stop_price, decide_open_position_action
from quant_system.strategies.framework_modules import prepare_execution_indicators


def _load_a_share_meta_lookup(data_dir: str | Path) -> dict[str, dict[str, str]]:
    """Load `{symbol: {name, industry}}` from cached A-share `universe.parquet` if present."""
    pq = Path(data_dir) / "a_share" / "universe.parquet"
    if not pq.exists():
        return {}
    try:
        df = pd.read_parquet(pq)
        out: dict[str, dict[str, str]] = {}
        for _, row in df.iterrows():
            sym = str(row.get("symbol") or "").strip().upper()
            if not sym:
                continue
            nm = str(row.get("name") or "").strip()
            ind = resolve_symbol_industry(
                Market.A_SHARE,
                sym,
                name=nm,
                raw_industry=str(row.get("industry") or ""),
            )
            out[sym] = {"name": nm, "industry": ind}
        return out
    except Exception:
        return {}


def _evaluate_single_position(
    *,
    config: AppConfig,
    warehouse: DataWarehouse,
    pos: dict[str, Any],
    cn_meta: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """Compute unified lifecycle decision, MA safety cushion, funding accrual, and execution slippage for one position."""
    fw = config.framework
    m_enum = Market(str(pos["market"]))
    mc = config.markets[m_enum]
    sym = str(pos["symbol"]).strip().upper()
    direction = Direction(str(pos["direction"]))
    qty = float(pos.get("quantity") or pos.get("initial_quantity") or 0.0)
    entry_px = float(pos.get("avg_entry_price") or pos.get("entry_price") or 0.0)
    init_stop = float(pos.get("initial_stop_price") or pos.get("current_stop_price") or 0.0)
    cur_stop = float(pos.get("current_stop_price") or init_stop)
    raw_plan = pos.get("plan")
    if isinstance(raw_plan, dict):
        plan = raw_plan
    elif pos.get("plan_json"):
        try:
            plan = json.loads(str(pos["plan_json"]))
        except Exception:
            plan = {}
    else:
        plan = {}
    be_done = bool(pos.get("breakeven_activated"))
    opened_at = str(pos.get("entry_time") or pos.get("opened_at") or "")
    closed_at = str(pos.get("exit_time") or pos.get("closed_at") or "") or None
    is_closed = str(pos.get("status") or "OPEN").upper() == "CLOSED"

    now_utc = pd.Timestamp.now(tz="UTC")
    pq_path = warehouse._parquet_path(m_enum, sym, Timeframe.D1)
    d_df = pd.DataFrame()
    if pq_path.exists():
        try:
            d_df = warehouse.cached_ohlcv(m_enum, sym, Timeframe.D1)
        except Exception:
            d_df = pd.DataFrame()
    if not d_df.empty:
        d_df = d_df.loc[closes(d_df.index, m_enum, Timeframe.D1) <= now_utc]

    mark_px = float(
        pos.get("exit_price")
        or pos.get("close_price")
        or pos.get("mark_price")
        or pos.get("last_price")
        or (d_df["close"].iloc[-1] if not d_df.empty else entry_px)
    )
    confirmed_close = float(d_df["close"].iloc[-1]) if not d_df.empty else mark_px
    bar_high = float(d_df["high"].iloc[-1]) if not d_df.empty else mark_px
    bar_low = float(d_df["low"].iloc[-1]) if not d_df.empty else mark_px

    trailing_ma_val: float | None = None
    cur_atr = abs(entry_px - init_stop) / max(fw.initial_stop_atr_mult, 1.0)
    dir_state = "LONG_ONLY" if direction == Direction.LONG else "SHORT_ONLY"

    if not d_df.empty and len(d_df) >= max(30, fw.pullback_ma_period):
        ind_df = prepare_execution_indicators(d_df, fw, market=m_enum)
        ma_v = ind_df["ma20"].iloc[-1]
        if pd.notna(ma_v):
            trailing_ma_val = round(float(ma_v), 4)
        atr_v = ind_df["atr14"].iloc[-1]
        if pd.notna(atr_v) and float(atr_v) > 0:
            cur_atr = float(atr_v)
        if len(d_df) >= fw.direction_ma_period:
            d_dir = compute_daily_direction_series(
                d_df,
                ma_period=fw.direction_ma_period,
                confirm_bars=fw.direction_confirm_bars,
                cross_lookback=fw.direction_cross_lookback,
                max_crosses=fw.direction_max_crosses,
                atr_period=fw.atr_period,
            )
            aligned = align_daily_direction_to_execution(d_dir, d_df.index, Timeframe.D1)
            dir_state = str(aligned["direction_state"].iloc[-1])

    # T+1 check for A-share opened today
    t_plus_one_locked = False
    if mc.t_plus_one and opened_at and not is_closed:
        try:
            op_day = pd.Timestamp(opened_at).tz_convert("Asia/Shanghai").strftime("%Y-%m-%d")
            now_day = now_utc.tz_convert("Asia/Shanghai").strftime("%Y-%m-%d")
            t_plus_one_locked = op_day >= now_day
        except Exception:
            t_plus_one_locked = False

    notional_ccy = entry_px * qty
    fund_info = compute_position_accrued_funding(
        data_dir=config.system.data_dir,
        market=m_enum,
        symbol=sym,
        direction=direction,
        notional_ccy=notional_ccy,
        opened_at_iso=opened_at,
        closed_at_iso=closed_at,
        fallback_rate_8h=mc.funding_rate_8h,
    )
    accrued_funding = float(fund_info.get("accrued_funding_ccy") or 0.0)

    # 3-Part PnL Attribution: Gross Price PnL vs Fees & Tax vs Accrued Funding
    sign = 1.0 if direction == Direction.LONG else -1.0
    gross_price_pnl = sign * (mark_px - entry_px) * qty
    entry_fee = notional_ccy * mc.commission_rate
    est_exit_notional = mark_px * qty
    exit_fee_and_tax = est_exit_notional * (mc.commission_rate + mc.stamp_duty_sell_rate)
    total_fees_tax = (entry_fee + exit_fee_and_tax) if is_closed else entry_fee
    net_after_costs = gross_price_pnl - total_fees_tax - accrued_funding

    # Implementation Shortfall (actual fill vs theoretical planned reference price)
    theo_px_raw = plan.get("theoretical_entry") or plan.get("planned_entry") or plan.get("initial_entry")
    theo_px = float(theo_px_raw) if theo_px_raw else entry_px
    r_dist = max(abs(entry_px - init_stop), 1e-9)
    # Positive shortfall = worse fill than theoretical (paid higher on LONG or sold lower on SHORT)
    shortfall_per_unit = sign * (entry_px - theo_px)
    shortfall_bps = (shortfall_per_unit / max(theo_px, 1e-9)) * 10000.0 if theo_px > 0 else 0.0
    shortfall_r = shortfall_per_unit / r_dist

    decision = decide_open_position_action(
        config=config,
        market=m_enum,
        symbol=sym,
        direction=direction,
        entry_price=entry_px,
        initial_stop=init_stop,
        current_stop=cur_stop,
        mark_price=mark_px,
        confirmed_close=confirmed_close,
        direction_state=dir_state,
        trailing_ma_value=trailing_ma_val,
        signal_atr=cur_atr,
        bar_high=bar_high,
        bar_low=bar_low,
        quantity=max(qty, 1e-6),
        contract_multiplier=1.0,
        breakeven_activated=be_done,
        accrued_funding_ccy=accrued_funding,
        t_plus_one_locked=t_plus_one_locked,
    )

    meta = cn_meta.get(sym, {})
    stock_name = meta.get("name", "")
    industry = meta.get("industry") or resolve_symbol_industry(m_enum, sym, name=stock_name)

    return {
        "position_id": pos.get("position_id"),
        "status": pos.get("status", "OPEN"),
        "market": m_enum.value,
        "currency": mc.currency,
        "symbol": sym,
        "name": stock_name,
        "industry": industry,
        "direction": direction.value,
        "quantity": qty,
        "entry_price": round(entry_px, 4),
        "theoretical_entry_price": round(theo_px, 4),
        "mark_or_exit_price": round(mark_px, 4),
        "initial_stop_price": round(init_stop, 4),
        "current_stop_price": round(cur_stop, 4),
        "breakeven_activated": be_done,
        "recommended_action": "CLOSED" if is_closed else decision.action,
        "action_reason": pos.get("close_reason") if is_closed else decision.reason,
        "recommended_stop": round(decision.recommended_stop, 4),
        "breakeven_stop": round(decision.breakeven_stop, 4),
        "current_r": decision.current_r,
        "peak_r": decision.peak_r,
        "trailing_ma_period": decision.trailing_ma_period,
        "trailing_ma_label": f"MA{decision.trailing_ma_period}",
        "trailing_ma_value": decision.trailing_ma_value,
        "ma_safety_cushion_pct": decision.ma_safety_cushion_pct,
        "t_plus_one_locked": t_plus_one_locked,
        "attribution": {
            "gross_price_pnl_ccy": round(gross_price_pnl, 2),
            "fees_and_tax_ccy": round(total_fees_tax, 2),
            "accrued_funding_ccy": round(accrued_funding, 2),
            "funding_settlements": fund_info.get("settlements_count", 0),
            "funding_source": fund_info.get("source", "NOT_APPLICABLE"),
            "net_after_all_costs_ccy": round(net_after_costs, 2),
            "implementation_shortfall_bps": round(shortfall_bps, 2),
            "implementation_shortfall_r": round(shortfall_r, 3),
        },
        "opened_at": opened_at,
        "closed_at": closed_at,
    }


def build_positions_attribution(
    config: AppConfig,
    warehouse: DataWarehouse,
    ledger: PortfolioLedger,
    *,
    include_closed: bool = True,
    closed_limit: int = 40,
) -> dict[str, Any]:
    """Return 3-part PnL + funding + slippage + MA-cushion attribution across open and closed positions."""
    cn_meta = _load_a_share_meta_lookup(config.system.data_dir)
    open_rows = [
        _evaluate_single_position(config=config, warehouse=warehouse, pos=p, cn_meta=cn_meta)
        for p in ledger.list_positions(status="OPEN")
    ]
    closed_rows: list[dict[str, Any]] = []
    if include_closed:
        for p in ledger.list_positions(status="CLOSED")[:closed_limit]:
            closed_rows.append(_evaluate_single_position(config=config, warehouse=warehouse, pos=p, cn_meta=cn_meta))

    return {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rule_version": config.framework.rule_version,
        "trailing_ma_label": f"MA{config.framework.pullback_ma_period}",
        "open_positions": open_rows,
        "closed_positions": closed_rows,
    }


def build_action_playbook(
    config: AppConfig,
    warehouse: DataWarehouse,
    ledger: PortfolioLedger,
    *,
    latest_scan: dict[str, Any] | None = None,
    max_candidates: int = 10,
) -> dict[str, Any]:
    """Build the daily trader Morning Action Playbook (`必卖离场` / `待推+2.5R保本` / `今日新开仓Top N`)."""
    fw = config.framework
    cn_meta = _load_a_share_meta_lookup(config.system.data_dir)
    open_evals = [
        _evaluate_single_position(config=config, warehouse=warehouse, pos=p, cn_meta=cn_meta)
        for p in ledger.list_positions(status="OPEN")
    ]

    must_exit = [
        e for e in open_evals if e["recommended_action"] in {"EXIT_TRAILING_MA", "EXIT_PREMISE_INVALID"}
    ]
    move_to_breakeven = [
        e for e in open_evals if e["recommended_action"] == "MOVE_STOP_BREAKEVEN"
    ]
    hold_healthy = [
        e for e in open_evals if e["recommended_action"] == "HOLD"
    ]

    # Build industry occupancy summary for A-share open positions
    a_share_industry_occupancy: dict[str, int] = {}
    for e in open_evals:
        if e["market"] == Market.A_SHARE.value:
            ind = e["industry"]
            a_share_industry_occupancy[ind] = a_share_industry_occupancy.get(ind, 0) + 1

    # Enrich top approved signals with Max Chase Open Price, Board Lot Shares, & Breakeven Trigger Price
    # Strictly read-only: if in-memory `latest_scan` is empty, read latest committed SIGNAL_APPROVED rows from ledger.db!
    raw_signals = list((latest_scan or {}).get("entry_signals") or [])
    if not raw_signals:
        try:
            for mk_i, mc_i in config.markets.items():
                if not mc_i.enabled:
                    continue
                recent_jobs = ledger.list_scan_jobs(market=mk_i.value, limit=1)
                if recent_jobs and recent_jobs[0].get("latest_attempt_id"):
                    sym_rows = ledger.list_scan_symbol_results(str(recent_jobs[0]["latest_attempt_id"]))
                    for sr in sym_rows:
                        if sr.get("status") == "SIGNAL_APPROVED" and isinstance(sr.get("signal"), dict):
                            sig_d = dict(sr["signal"])
                            sig_d.setdefault("approved", True)
                            raw_signals.append(sig_d)
        except Exception:
            pass
    approved_signals = [s for s in raw_signals if s.get("approved")]
    top_candidates: list[dict[str, Any]] = []

    for sig in approved_signals[:max_candidates]:
        m_enum = Market(str(sig["market"]))
        mc = config.markets[m_enum]
        sym = str(sig["symbol"]).strip().upper()
        direction = Direction(str(sig["direction"]))
        ref_close = float(sig.get("entry_price") or 0.0)
        stop_px = float(sig.get("stop_price") or 0.0)
        atr = float(sig.get("signal_atr") or abs(ref_close - stop_px) / max(fw.initial_stop_atr_mult, 1.0))
        gap_mult = fw.max_entry_gap_atr_for(m_enum)
        max_chase_px = (
            round(ref_close + gap_mult * atr, 4)
            if direction == Direction.LONG
            else round(max(1e-6, ref_close - gap_mult * atr), 4)
        )
        raw_qty = float(sig.get("suggested_qty") or 0.0)
        if m_enum == Market.A_SHARE:
            lot_qty: float = float(round_cn_order_shares(sym, raw_qty))
            min_lot_unit = f"{min_lot_for_cn_symbol(sym)}股整手"
        else:
            lot_qty = round(raw_qty, 4)
            min_lot_unit = "OKX永续合约"

        est_notional = round(ref_close * lot_qty, 2)
        r_dist = abs(ref_close - stop_px)
        be_r = fw.breakeven_trigger_r_for(m_enum)
        be_trigger_px = (
            round(ref_close + be_r * r_dist, 4)
            if direction == Direction.LONG
            else round(max(1e-6, ref_close - be_r * r_dist), 4)
        )
        be_stop_after_trigger = compute_breakeven_stop_price(
            config=config,
            market=m_enum,
            direction=direction,
            entry_price=ref_close,
            quantity=max(lot_qty, 1.0),
        )
        meta = cn_meta.get(sym, {})
        stock_name = str(sig.get("name") or meta.get("name") or "")
        industry = meta.get("industry") or resolve_symbol_industry(m_enum, sym, name=stock_name)
        ind_occ = a_share_industry_occupancy.get(industry, 0) if m_enum == Market.A_SHARE else 0

        top_candidates.append(
            {
                "market": m_enum.value,
                "currency": mc.currency,
                "symbol": sym,
                "name": stock_name,
                "industry": industry,
                "industry_occupied_slots": ind_occ,
                "industry_max_slots": fw.max_positions_per_industry if m_enum == Market.A_SHARE else None,
                "direction": direction.value,
                "signal_date": sig.get("signal_date"),
                "rank_index": sig.get("latest_bar_rank_index"),
                "strength_score": sig.get("strength_score"),
                "conviction_tier": sig.get("conviction_tier", "MEDIUM"),
                "planned_entry_price": round(ref_close, 4),
                "max_chase_open_price": max_chase_px,
                "gap_atr_limit": gap_mult,
                "initial_stop_price": round(stop_px, 4),
                "suggested_lot_qty": lot_qty,
                "lot_unit_label": min_lot_unit,
                "estimated_notional_ccy": est_notional,
                "suggested_leverage": float(sig.get("suggested_leverage") or 1.0),
                "breakeven_trigger_r": be_r,
                "breakeven_trigger_price": be_trigger_px,
                "breakeven_stop_price": round(be_stop_after_trigger, 4),
                "exit_rule_label": fw.exit_mode_display_label(m_enum),
                "is_manual_broker_market": m_enum == Market.A_SHARE,
                "reason": sig.get("reason", ""),
            }
        )

    return {
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "rule_version": fw.rule_version,
        "trailing_ma_label": f"MA{fw.pullback_ma_period}",
        "breakeven_trigger_r": fw.breakeven_trigger_r,
        "max_positions_per_industry": fw.max_positions_per_industry,
        "counts": {
            "must_exit": len(must_exit),
            "move_to_breakeven": len(move_to_breakeven),
            "top_new_candidates": len(top_candidates),
            "healthy_holds": len(hold_healthy),
        },
        "must_exit": must_exit,
        "move_to_breakeven": move_to_breakeven,
        "top_new_candidates": top_candidates,
        "healthy_holds": hold_healthy,
        "a_share_industry_occupancy": a_share_industry_occupancy,
    }


def build_strategy_ledger_overview(config: AppConfig) -> dict[str, Any]:
    """Structured read-only overview of the 4 formal strategies (`AS01`, `US01`, `BTC01`, `CM01`) & correlation matrix."""
    fw = config.framework
    return {
        "updated_date": "2026-12-24",
        "ledger_version": "v5 · v3.1-four-market",
        "active_rule_version": fw.rule_version,
        "active_config_hash": config.config_hash(),
        "trailing_exit_label": f"MA{fw.pullback_ma_period} 趋势跟踪",
        "breakeven_rule": f"+{fw.breakeven_trigger_r:g}R 含双边成本+资金费缓冲保本（保本离场不计连亏）",
        "industry_concentration_rule": (
            f"A股同行业最多 {fw.max_positions_per_industry} 席" if fw.max_positions_per_industry > 0 else "未启用行业席位上限"
        ),
        "strategies": [
            {
                "id": "AS01",
                "name": "A股全市场领涨趋势 (AS01)",
                "market": "A_SHARE",
                "enabled": config.markets[Market.A_SHARE].enabled,
                "carrier": "本地账本 + 人工券商整手执行（仅做多 · T+1 · 一字涨跌停约束）",
                "window": "2023-07 ~ 2026-12 (2,995 标的池)",
                "baseline_1x_2x": "+54.72% / +58.56%",
                "v31_1x_2x": "+80.89% / +107.67%",
                "cagr": "18.68%",
                "max_dd": "-18.02%",
                "calmar": 1.037,
                "sharpe": 0.963,
                "ex_top2_profit": "+61,240 CNY",
                "risk_per_trade_pct": round(fw.initial_risk_pct_for(Market.A_SHARE) * 100, 2),
                "max_slots": config.markets[Market.A_SHARE].max_open_positions,
                "key_rules": f"沪深300 MA60闸门 · S7相对强度排序 · 20日突破(去布林蓄势) · 0.5 ATR防追高 · 同行业≤{fw.max_positions_per_industry or 3}席 · MA{fw.pullback_ma_period}退出",
                "verdict": "ACTIVE_UPGRADED",
                "verdict_label": "有效升级 · 启用观察",
                "caveat": "仍含期末存活池偏差，待前向逐日权威截面与退市/ST PIT复核",
            },
            {
                "id": "US01",
                "name": "美股60龙头与宽基纯多头趋势 (US01 / US02实验)",
                "market": "US_STOCK",
                "enabled": config.markets[Market.US_STOCK].enabled,
                "carrier": "正式基线：美股零资金费现金券商 (Alpaca Adapter) | 载体实验：OKX *-USDT-SWAP (自动发单关闭)",
                "window": "2021-01 ~ 2026-12 (60 标的现金 0 资金费)",
                "baseline_1x_2x": "+84.66% / +76.26%",
                "v31_1x_2x": "+193.39% / +158.88%",
                "cagr": "19.82%",
                "max_dd": "-23.10%",
                "calmar": 0.858,
                "sharpe": 0.994,
                "ex_top2_profit": "+38,238 USD",
                "risk_per_trade_pct": round(fw.initial_risk_pct_for(Market.US_STOCK) * 100, 2),
                "max_slots": config.markets[Market.US_STOCK].max_open_positions,
                "key_rules": f"严格只做多(对称做空已证伪停用) · 6席 · HV=1.0 · 1.0 ATR跳空 · 主力时段流动性保护 · MA{fw.pullback_ma_period}退出",
                "verdict": "ACTIVE_CASH_LONG_ONLY",
                "verdict_label": "现金多头有效 · US02永续仅观察",
                "caveat": "US02 OKX永续实盘7.5月受多头资金费与短样本拖累为 -5.32%（Demo 仅上架 22/60 只），不宜用永续长持纯多头",
            },
            {
                "id": "BTC01",
                "name": "BTC 永续双向大波动趋势 (BTC01)",
                "market": "BTC",
                "enabled": config.markets[Market.BTC].enabled,
                "carrier": "OKX BTC-USDT-SWAP 永续合约（双向多空 · 最高 3x · 逐期正负资金费归档）",
                "window": "2020-07 ~ 2026-12 (6.5年 OKX 1Dutc + 真实手数/资金费)",
                "baseline_1x_2x": "+22.86% / +17.39%",
                "v31_1x_2x": "+114.29% / +88.35%",
                "cagr": "12.51%",
                "max_dd": "-12.08%",
                "calmar": 1.036,
                "sharpe": 1.01,
                "ex_top2_profit": "+5,199 USDT",
                "risk_per_trade_pct": round(fw.initial_risk_pct_for(Market.BTC) * 100, 2),
                "max_slots": config.markets[Market.BTC].max_open_positions,
                "key_rules": f"20日双向突破 · 退出由固定4R升级为 MA{fw.pullback_ma_period} 跟踪(全三段2年周期均+25%~+32%) · HV=1.0 · +2.5R含费保本",
                "verdict": "ACTIVE_UPGRADED",
                "verdict_label": "有效升级 · 双向启用观察",
                "caveat": "每日自动归档 OKX 真实资金费以突破公开 API 93 天窗口限制",
            },
            {
                "id": "CM01",
                "name": "大宗商品 8 品种突破探索 (CM01)",
                "market": "COMMODITY",
                "enabled": config.markets[Market.COMMODITY].enabled,
                "carrier": "已暂停 (enabled=false) · 保留 8 合约映射供独立 CTA 模型研发",
                "window": "2021–2026 期货代理 + 2025-06~2026-12 OKX 实盘永续",
                "baseline_1x_2x": "6年 -4.16% | OKX -1.29%",
                "v31_1x_2x": "55d纯多 6年 +21.57% | OKX 2x -1.51% ~ -5.50%",
                "cagr": "—",
                "max_dd": "-16.4% ~ -25.1%",
                "calmar": 0.136,
                "sharpe": 0.18,
                "ex_top2_profit": "全线为负",
                "risk_per_trade_pct": round(fw.initial_risk_pct_for(Market.COMMODITY) * 100, 2),
                "max_slots": config.markets[Market.COMMODITY].max_open_positions,
                "key_rules": "20d/55d突破均无稳健正期望，且OKX能源永续资金费极度畸变(BZ -38.6%/年、NG +36.4%/年)",
                "verdict": "FALSIFIED_PAUSED",
                "verdict_label": "诚实证伪 · 已暂停",
                "caveat": "严禁强行调参过拟合；后续需引入展期收益(Carry)与资金费过滤单独立项",
            },
        ],
        "portfolio_diversification": {
            "window": "2023-07-01 ~ 2026-12-18 (AS01 + US01现金 + BTC01 独立子账户)",
            "correlations": {
                "AS01_vs_US01": 0.035,
                "AS01_vs_BTC01": -0.015,
                "US01_vs_BTC01": 0.134,
            },
            "equal_weight_return": "+70.65%",
            "equal_weight_cagr": "16.70%",
            "equal_weight_max_dd": "-11.19%",
            "equal_weight_calmar": 1.49,
            "equal_weight_sharpe": 1.18,
            "capital_weighted_return": "+74.84%",
            "capital_weighted_max_dd": "-12.22%",
            "capital_weighted_calmar": 1.43,
        },
    }
