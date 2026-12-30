"""Training-only A-share rank-hysteresis screen. No validation panel is loaded."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.backtest.horizon.market import CL, DOLLAR, MAYBUY, OP

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIT_END = pd.Timestamp("2016-12-30")
START = pd.Timestamp("2012-01-01")
LOOKBACK, SKIP = 252, 21
MIN_DAYS, MIN_TURNOVER = 189, 5_000_000.0
SEATS, EXIT_RANK = 16, 32
OUT = Path("reports/pools745/cn")
RULE = Path("交易思路/回测报告/2026-12-30-继续探索45/A股/事前约定.md")


def check(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_training_panel():
    # This branch explicitly loads the sealed fit panel only.
    import scripts.pools739.cnactive.study as p739

    p739.save = lambda *_args, **_kwargs: None
    loaded = p739.data("fit")
    panel = loaded[0].panel
    check(panel.fits, "expected training panel")
    check(panel.dates[-1] <= FIT_END, "training panel crosses cutoff")
    return panel


def month_ends(dates: pd.DatetimeIndex) -> np.ndarray:
    periods = dates.to_period("M")
    return np.flatnonzero(np.r_[periods[1:] != periods[:-1], True])


def valid_at(panel, indexes):
    good = indexes >= 0
    return good & panel.valid[np.maximum(indexes, 0)]


def field_at(panel, indexes, field):
    return panel.data.px[np.maximum(indexes, 0), field]


def snapshot(panel, signal_i):
    address, px = panel.data.address, panel.data.px
    window = address[signal_i - LOOKBACK : signal_i - SKIP + 1]
    valid = valid_at(panel, window)
    close = field_at(panel, window, CL)
    count = valid.sum(axis=0)
    endpoints = np.isfinite(close[0]) & np.isfinite(close[-1]) & (close[0] > 0)
    momentum = close[-1] / np.where(close[0] > 0, close[0], 1.0) - 1.0

    row = address[signal_i]
    good = valid_at(panel, row)
    safe = np.maximum(row, 0)
    turnover = px[safe, DOLLAR]
    buyable = px[safe, MAYBUY] > 0
    eligible = (
        good & endpoints & (count >= MIN_DAYS) & np.isfinite(turnover)
        & (turnover >= MIN_TURNOVER) & buyable & np.isfinite(momentum)
    )
    order = sorted(np.flatnonzero(eligible).tolist(),
                   key=lambda j: (-momentum[j], panel.symbols[j]))
    rank = np.full(len(panel.symbols), np.inf)
    if order:
        rank[np.asarray(order, dtype=int)] = np.arange(1, len(order) + 1)
    return eligible, order, rank


def forward_month(dates, signal_i, final_i):
    entry_i = signal_i + 1
    if entry_i > final_i:
        return None
    next_month = dates[signal_i].to_period("M") + 1
    days = np.flatnonzero(
        (dates.to_period("M") == next_month) & (np.arange(len(dates)) <= final_i)
    )
    if not len(days):
        return None
    exit_i = int(days[-1])
    if dates[exit_i].to_period("M") != next_month:
        return None
    return entry_i, exit_i


def priced_return(panel, names, entry_i, exit_i):
    address = panel.data.address
    entry_rows, exit_rows = address[entry_i], address[exit_i]
    entry_ok = valid_at(panel, entry_rows)
    exit_ok = valid_at(panel, exit_rows)
    entry_open = field_at(panel, entry_rows, OP)
    exit_close = field_at(panel, exit_rows, CL)
    buyable = panel.data.px[np.maximum(entry_rows, 0), MAYBUY] > 0
    priced = [
        j for j in names
        if entry_ok[j] and exit_ok[j] and buyable[j]
        and np.isfinite(entry_open[j]) and entry_open[j] > 0
        and np.isfinite(exit_close[j]) and exit_close[j] > 0
    ]
    values = [exit_close[j] / entry_open[j] - 1.0 for j in priced]
    return (float(np.mean(values) * 100) if values else np.nan), len(priced), priced


def run(panel):
    dates = panel.dates
    final_i = int(dates.searchsorted(FIT_END, side="right") - 1)
    check(final_i >= 0 and dates[final_i] <= FIT_END, "fit endpoint")
    ends = month_ends(dates[: final_i + 1])
    prev_m, prev_h = [], []
    rows, picks = [], []

    for raw_i in ends:
        signal_i = int(raw_i)
        signal_day = dates[signal_i]
        if signal_day < START:
            continue
        fwd = forward_month(dates, signal_i, final_i)
        if fwd is None:
            continue
        eligible, order, rank = snapshot(panel, signal_i)
        baseline = order[:SEATS]
        kept = [j for j in prev_h if eligible[j] and rank[j] <= EXIT_RANK]
        candidate = (kept + [j for j in baseline if j not in kept])[:SEATS]
        entry_i, exit_i = fwd

        m_ret, m_n, m_priced = priced_return(panel, baseline, entry_i, exit_i)
        h_ret, h_n, h_priced = priced_return(panel, candidate, entry_i, exit_i)
        m_turn = (len(set(baseline) - set(prev_m)) / SEATS) * 100 if prev_m else 100.0
        h_turn = (len(set(candidate) - set(prev_h)) / SEATS) * 100 if prev_h else 100.0
        rows.append({
            "signal_date": signal_day.date().isoformat(),
            "entry_date": dates[entry_i].date().isoformat(),
            "exit_date": dates[exit_i].date().isoformat(),
            "year": signal_day.year,
            "M_return_pct": m_ret,
            "H_return_pct": h_ret,
            "M_priced": m_n,
            "H_priced": h_n,
            "M_turnover_pct": m_turn,
            "H_turnover_pct": h_turn,
            "spread_pp": h_ret - m_ret,
            "common_15_of_16": m_n >= 15 and h_n >= 15,
        })
        for label, chosen, priced in (
            ("M_12-1_top16", baseline, set(m_priced)),
            ("H_rank32_hysteresis", candidate, set(h_priced)),
        ):
            for slot, j in enumerate(chosen, 1):
                picks.append({
                    "signal_date": signal_day.date().isoformat(),
                    "entry_date": dates[entry_i].date().isoformat(),
                    "exit_date": dates[exit_i].date().isoformat(),
                    "rule": label,
                    "slot": slot,
                    "symbol": panel.symbols[j],
                    "current_momentum_rank": int(rank[j]),
                    "retained_from_prior_month": j in (prev_h if label.startswith("H") else prev_m),
                    "priced_at_both_ends": j in priced,
                })
        prev_m, prev_h = baseline, candidate

    detail = pd.DataFrame(rows)
    check(not detail.empty, "no training months")
    check(detail.exit_date.str[:4].astype(int).max() <= 2016, "post-fit exit generated")
    scored = detail[detail.common_15_of_16].copy()
    annual = scored.groupby("year", as_index=False).agg(
        months=("spread_pp", "size"),
        M_mean_pct=("M_return_pct", "mean"),
        H_mean_pct=("H_return_pct", "mean"),
        spread_pp=("spread_pp", "mean"),
        M_turnover_pct=("M_turnover_pct", "mean"),
        H_turnover_pct=("H_turnover_pct", "mean"),
    )
    wins = int((annual.spread_pp > 1e-9).sum())
    mean_spread = float(scored.spread_pp.mean())
    m_turn, h_turn = float(scored.M_turnover_pct.mean()), float(scored.H_turnover_pct.mean())
    coverage = float(detail.common_15_of_16.mean())
    passed = bool(
        len(scored) >= 55
        and annual.year.tolist() == [2012, 2013, 2014, 2015, 2016]
        and wins >= 4
        and mean_spread >= 0.50
        and scored.H_return_pct.mean() > 0
        and coverage >= 0.90
        and h_turn <= m_turn * 0.80
    )
    decision = {
        "study": "7.45 A-share rank-32 hysteresis screen",
        "training_only": True,
        "panel_last_date": dates[final_i].date().isoformat(),
        "holdout_loaded_or_computed": False,
        "holdout_read": False,
        "scheduled_months": int(len(detail)),
        "common_valid_months": int(len(scored)),
        "coverage": coverage,
        "years_beat_12_1": wins,
        "mean_monthly_spread_pp": mean_spread,
        "candidate_mean_monthly_return_pct": float(scored.H_return_pct.mean()),
        "baseline_mean_rank_turnover_pct": m_turn,
        "candidate_mean_rank_turnover_pct": h_turn,
        "turnover_reduction_pct": (m_turn - h_turn) / m_turn * 100 if m_turn else 0.0,
        "train_pass": passed,
        "candidate_stopped": not passed,
        "account_replay_allowed": passed,
    }
    return detail, annual, pd.DataFrame(picks), decision


def main():
    panel = load_training_panel()
    detail, annual, picks, decision = run(panel)
    OUT.mkdir(parents=True, exist_ok=True)
    detail.to_csv(OUT / "训练月度比较.csv", index=False, float_format="%.10g")
    annual.to_csv(OUT / "训练年度.csv", index=False, float_format="%.10g")
    picks.to_csv(OUT / "训练候选持仓.csv", index=False, float_format="%.10g")
    (OUT / "训练判定.json").write_text(
        json.dumps(decision, ensure_ascii=False, indent=2) + "\n"
    )
    lock_paths = [
        RULE,
        Path("scripts/pools745/cn/screen.py"),
        Path("scripts/pools739/cnactive/study.py"),
        Path("scripts/pools739/cnactive/rank.py"),
        Path("交易思路/回测报告/2026-12-30-新仓与增量回报/沪深有效资金/训练输入.json"),
        Path("交易思路/回测报告/2026-12-30-新仓与增量回报/沪深有效资金/训练锁.json"),
    ]
    lock = {str(path): digest(path) for path in lock_paths}
    (OUT / "训练输入锁.json").write_text(
        json.dumps(lock, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    )
    print(annual.to_string(index=False))
    print(json.dumps(decision, ensure_ascii=False))


if __name__ == "__main__":
    main()
