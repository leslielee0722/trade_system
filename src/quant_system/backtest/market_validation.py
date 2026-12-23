"""Per-Market Strategy Validation Suite (E1–E5), Cycle-Merged Concentration & Block Bootstrap CI (T12).

Implements:
- E1: Cycle-merged (initial + add-on + partial exit -> flat) PnL, ExTop1/ExTop2 concentration
  (marks concentration N/A & FAIL whenever realized net PnL <= 0), separate unrealized PnL.
- E2–E5 structured attribution & standalone vs leave-one-market-out contribution helpers.
- Chronological Dev / Validation / Holdout split + stationary block bootstrap 95% CI on net expectancy R.
- Per-market decision verdict: `CONTINUE_SHADOW` | `PAUSE` | `INSUFFICIENT_EVIDENCE`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass(frozen=True)
class MergedCycle:
    cycle_key: str
    market: str
    symbol: str
    direction: str
    entry_time: str
    exit_time: str
    legs_count: int
    has_addon: bool
    net_pnl_base: float
    total_costs_base: float
    initial_risk_base: float
    r_multiple: float


def merge_trades_into_cycles(trades: list[dict[str, Any]]) -> list[MergedCycle]:
    """Merge multi-leg (initial + pyramid add-on) trade logs sharing overlapping holding windows into complete cycles."""
    by_sym: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for t in trades:
        by_sym.setdefault((str(t["asset_class"]), str(t["symbol"])), []).append(t)

    cycles: list[MergedCycle] = []
    for (mkt, sym), rows in sorted(by_sym.items()):
        rows_sorted = sorted(rows, key=lambda r: (str(r["entry_time"]), str(r["exit_time"])))
        cur_group: list[dict[str, Any]] = []
        cur_max_exit = ""
        for r in rows_sorted:
            ent = str(r["entry_time"])
            ext = str(r["exit_time"])
            if cur_group and ent <= cur_max_exit and str(r["direction"]) == str(cur_group[0]["direction"]):
                cur_group.append(r)
                if ext > cur_max_exit:
                    cur_max_exit = ext
            else:
                if cur_group:
                    cycles.append(_build_cycle(mkt, sym, len(cycles) + 1, cur_group))
                cur_group = [r]
                cur_max_exit = ext
        if cur_group:
            cycles.append(_build_cycle(mkt, sym, len(cycles) + 1, cur_group))
    return sorted(cycles, key=lambda c: c.exit_time)


def _build_cycle(mkt: str, sym: str, seq: int, group: list[dict[str, Any]]) -> MergedCycle:
    net_pnl = sum(float(x.get("realized_pnl_base", x.get("realized_pnl", 0.0))) for x in group)
    costs = sum(
        float(x.get("fees", 0.0)) + float(x.get("slippage", 0.0)) + float(x.get("funding_or_borrow_cost", 0.0))
        for x in group
    )
    init_leg = group[0]
    init_r_base = max(
        abs(float(init_leg.get("entry_price", 0.0)) - float(init_leg.get("initial_stop", 0.0)))
        * float(init_leg.get("quantity", 0.0))
        * float(init_leg.get("contract_multiplier", 1.0))
        * float(init_leg.get("fx_rate", 1.0)),
        1e-9,
    )
    r_mult = net_pnl / init_r_base if init_r_base > 1e-6 else float(init_leg.get("r_multiple", 0.0))
    return MergedCycle(
        cycle_key=f"CYC-{mkt}-{sym}-{seq:04d}",
        market=mkt,
        symbol=sym,
        direction=str(init_leg.get("direction", "LONG")),
        entry_time=min(str(x["entry_time"]) for x in group),
        exit_time=max(str(x["exit_time"]) for x in group),
        legs_count=len(group),
        has_addon=any(bool(x.get("add_on_flag")) for x in group) or len(group) > 1,
        net_pnl_base=round(net_pnl, 4),
        total_costs_base=round(costs, 4),
        initial_risk_base=round(init_r_base, 4),
        r_multiple=round(r_mult, 4),
    )


def evaluate_e1_concentration(
    cycles: list[MergedCycle],
    *,
    unrealized_pnl_base: float = 0.0,
    max_top2_share_pct: float = 65.0,
    min_cycles: int = 30,
) -> dict[str, Any]:
    """E1: Cycle-merged concentration test (net PnL <= 0 => N/A & FAIL, never divides by negative)."""
    pnls = sorted([c.net_pnl_base for c in cycles], reverse=True)
    realized_net = round(sum(pnls), 4)
    n = len(cycles)
    if realized_net <= 0 or n == 0:
        return {
            "cycles_count": n,
            "realized_net_pnl_base": realized_net,
            "unrealized_pnl_base": round(unrealized_pnl_base, 4),
            "top1_share_pct": None,
            "top2_share_pct": None,
            "ex_top1_pnl_base": round(sum(pnls[1:]), 4) if n >= 1 else 0.0,
            "ex_top2_pnl_base": round(sum(pnls[2:]), 4) if n >= 2 else 0.0,
            "applicable": False,
            "passed": False,
            "reason": "已平仓净收益非正，集中度指标不适用且不通过",
        }
    top1 = pnls[0] / realized_net * 100.0
    top2 = sum(pnls[:2]) / realized_net * 100.0
    passed = (n >= min_cycles) and (top2 < max_top2_share_pct)
    return {
        "cycles_count": n,
        "realized_net_pnl_base": realized_net,
        "unrealized_pnl_base": round(unrealized_pnl_base, 4),
        "top1_share_pct": round(top1, 2),
        "top2_share_pct": round(top2, 2),
        "ex_top1_pnl_base": round(sum(pnls[1:]), 4),
        "ex_top2_pnl_base": round(sum(pnls[2:]), 4),
        "applicable": True,
        "passed": passed,
        "reason": "通过" if passed else f"样本数({n}<{min_cycles})或前2大盈利占比({top2:.1f}%>={max_top2_share_pct:.0f}%)未达标",
    }


def block_bootstrap_expectancy_ci(
    r_values: list[float],
    *,
    block_size: int = 5,
    n_resamples: int = 1000,
    seed: int = 42,
) -> dict[str, Any]:
    """Contiguous block bootstrap 95% confidence interval for net expectancy R."""
    arr = np.asarray(r_values, dtype=float)
    n = len(arr)
    if n == 0:
        return {
            "sample_size": 0,
            "mean_r": None,
            "ci95_low": None,
            "ci95_high": None,
            "ci95_lower_positive": False,
            "block_size": block_size,
            "n_resamples": n_resamples,
            "seed": seed,
        }
    rng = np.random.default_rng(seed)
    blk = max(1, min(int(block_size), n))
    n_blocks = int(np.ceil(n / blk))
    means = np.empty(n_resamples, dtype=float)
    for k in range(n_resamples):
        starts = rng.integers(0, n, size=n_blocks)
        idx = np.concatenate([(s + np.arange(blk)) % n for s in starts])[:n]
        means[k] = float(np.mean(arr[idx]))
    lo = float(np.percentile(means, 2.5))
    hi = float(np.percentile(means, 97.5))
    return {
        "sample_size": n,
        "mean_r": round(float(np.mean(arr)), 4),
        "ci95_low": round(lo, 4),
        "ci95_high": round(hi, 4),
        "ci95_lower_positive": lo > 0.0,
        "block_size": blk,
        "n_resamples": n_resamples,
        "seed": seed,
    }


def evaluate_directional_breakdown(cycles: list[MergedCycle]) -> dict[str, dict[str, Any]]:
    """T37: Separate LONG vs SHORT cycle performance (especially critical for BTC attribution)."""
    out: dict[str, dict[str, Any]] = {}
    for direction in ("LONG", "SHORT"):
        sub = [c for c in cycles if str(c.direction).upper() == direction]
        n = len(sub)
        wins = [c for c in sub if c.net_pnl_base > 0]
        net = sum(c.net_pnl_base for c in sub)
        avg_r = float(np.mean([c.r_multiple for c in sub])) if n > 0 else 0.0
        out[direction] = {
            "cycles_count": n,
            "win_rate_pct": round(len(wins) / n * 100.0, 2) if n > 0 else 0.0,
            "net_pnl_base": round(net, 2),
            "avg_r": round(avg_r, 4),
        }
    return out


def evaluate_leave_one_market_out(cycles: list[MergedCycle]) -> dict[str, Any]:
    """T37: Quantify standalone market net PnL and leave-one-market-out portfolio net PnL."""
    total_pnl = round(sum(c.net_pnl_base for c in cycles), 2)
    markets = sorted({c.market for c in cycles})
    per_market: dict[str, dict[str, Any]] = {}
    for m in markets:
        m_sub = [c for c in cycles if c.market == m]
        ex_sub = [c for c in cycles if c.market != m]
        m_pnl = round(sum(c.net_pnl_base for c in m_sub), 2)
        ex_pnl = round(sum(c.net_pnl_base for c in ex_sub), 2)
        per_market[m] = {
            "standalone_cycles": len(m_sub),
            "standalone_net_pnl_base": m_pnl,
            "portfolio_without_market_cycles": len(ex_sub),
            "portfolio_without_market_net_pnl_base": ex_pnl,
            "marginal_contribution_base": round(total_pnl - ex_pnl, 2),
        }
    return {
        "portfolio_total_cycles": len(cycles),
        "portfolio_total_net_pnl_base": total_pnl,
        "by_market": per_market,
    }


def evaluate_market_verdict(
    *,
    market: str,
    cycles: list[MergedCycle],
    stress_2x_net_pnl: float,
    min_cycles: int = 30,
    seed: int = 42,
) -> dict[str, Any]:
    """Produce per-market validation verdict: CONTINUE_SHADOW | PAUSE | INSUFFICIENT_EVIDENCE."""
    e1 = evaluate_e1_concentration(cycles, min_cycles=min_cycles)
    ci = block_bootstrap_expectancy_ci([c.r_multiple for c in cycles], seed=seed)
    dir_split = evaluate_directional_breakdown(cycles)
    n = len(cycles)
    wins = [c.net_pnl_base for c in cycles if c.net_pnl_base > 0]
    losses = [c.net_pnl_base for c in cycles if c.net_pnl_base < 0]
    wr = (len(wins) / n * 100.0) if n > 0 else 0.0

    if n < min_cycles:
        verdict = "INSUFFICIENT_EVIDENCE"
        reason = f"完整持仓周期仅 {n} 个（初筛门槛 {min_cycles}），样本不足以判定有效性，暂缓实盘评审"
    elif e1["realized_net_pnl_base"] <= 0 or stress_2x_net_pnl <= 0 or not ci["ci95_lower_positive"]:
        verdict = "PAUSE"
        reason = (
            f"净收益={e1['realized_net_pnl_base']:+.2f}、2x成本净收益={stress_2x_net_pnl:+.2f}、"
            f"95%置信下界={ci['ci95_low']}，成本后期望不稳定，建议暂停该市场"
        )
    elif not e1["passed"]:
        verdict = "INSUFFICIENT_EVIDENCE"
        reason = f"收益集中度未通过（前2大占 {e1['top2_share_pct']}%），继续影子取样观察"
    else:
        verdict = "CONTINUE_SHADOW"
        reason = f"完整周期 {n} 个、集中度通过、2x成本为正且期望 95% 区间下界 {ci['ci95_low']:+.3f}R > 0，可进入影子验证"

    return {
        "market": market,
        "verdict": verdict,
        "reason": reason,
        "cycles_count": n,
        "win_rate_pct": round(wr, 2),
        "avg_win_base": round(float(np.mean(wins)), 2) if wins else 0.0,
        "avg_loss_base": round(float(np.mean(losses)), 2) if losses else 0.0,
        "concentration_e1": e1,
        "expectancy_ci": ci,
        "directional_breakdown": dir_split,
        "stress_2x_net_pnl": round(stress_2x_net_pnl, 2),
    }
