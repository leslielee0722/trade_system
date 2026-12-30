"""One frozen regime-conditioned cross-market allocation experiment."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from scripts.pools727.transfer.study import lock, sha, verify
from scripts.pools74.offshore.execution import Simulation
from scripts.pools74.offshore.panels import B, FIXED, inventory, load_panels, m
from scripts.pools76.joint import check, close
from scripts.pools74.offshore.portfolio import Portfolio

CODE = Path("scripts/pools745/portfolio")
ROOT = Path("交易思路/回测报告/2026-12-30-继续探索45/共享资金")
OUT = Path("reports/pools745/portfolio")
REFERENCE = Path("交易思路/回测报告/2026-12-30-独立趋势与收益来源/商品独立信号")
TRAIN_START, TRAIN_END = "2012-01-01", "2016-12-31"
TEST_START, TEST_END = "2017-01-01", "2026-12-25"
RISK_ON = {"BTC01": 1.20, "CM01": 0.90, "US01": 0.90}
RISK_OFF = {"BTC01": 1.00, "CM01": 1.00, "US01": 1.00}


def training_lock() -> Path:
    files = [
        ROOT / "事前约定.md",
        CODE / "study.py",
        Path("scripts/pools74/offshore/execution.py"),
        Path("scripts/pools74/offshore/panels.py"),
        Path("scripts/pools74/offshore/portfolio.py"),
        Path("src/quant_system/backtest/shared_pool.py"),
        Path("src/quant_system/backtest/horizon/market.py"),
        Path("交易思路/回测报告/2026-12-30-下一轮策略研究/README.md"),
        Path("交易思路/回测报告/2026-12-30-下一轮策略研究/共享资金/README.md"),
        Path("交易思路/回测报告/2026-12-30-继续探索44/README.md"),
        Path("交易思路/回测报告/2026-12-30-继续探索44/商品/README.md"),
        REFERENCE / "SYS46训练账户.csv",
        REFERENCE / "SYS46训练同日权益.csv",
        REFERENCE / "SYS46训练输入.json",
        REFERENCE / "SYS46训练锁.json",
    ]
    verify(REFERENCE / "SYS46训练输入.json")
    verify(REFERENCE / "SYS46训练锁.json")
    files.extend(Path(path) for path in inventory(["train"]))
    path = ROOT / "训练输入锁.json"
    lock(path, {str(file): sha(file) for file in files})
    verify(path)
    return path


def btc_regime(panel) -> np.ndarray:
    """For each execution date, use only valid BTC closes before that date."""
    if len(panel.d.symbols) != 1:
        raise ValueError("Expected the frozen single BTC proxy series")
    symbol = 0
    lo, hi = panel.d.offsets[symbol : symbol + 2]
    rows = lo + np.flatnonzero(panel.d.valid[lo:hi])
    days = np.asarray(panel.d.day[rows], dtype=int)
    closes = np.asarray(panel.x[rows, m.CL], dtype=float)
    means = pd.Series(closes).rolling(120, min_periods=120).mean().to_numpy()
    state = np.zeros(len(panel.d.dates), dtype=bool)
    for day in range(len(state)):
        pos = int(np.searchsorted(days, day, side="left") - 1)
        if pos >= 119 and np.isfinite(means[pos]):
            state[day] = closes[pos] > means[pos]
    return state


class RegimePortfolio(Portfolio):
    """Apply one fixed risk-weight tilt only during a prior-day BTC up regime."""

    def __init__(self, case, cost, settings=None):
        super().__init__(case, cost, settings)
        self.risk_weights = RISK_OFF

    def order_risk(self, market):
        return super().order_risk(market) * self.risk_weights[market]


class RegimeSimulation(Simulation):
    account_type = RegimePortfolio

    def __init__(self, panels, start, end):
        super().__init__(panels, start, end)
        self.state = btc_regime(panels[B])

    def allocate(self, book, date, ids, markets, hour):
        day = ids[B]
        book.risk_weights = RISK_ON if day is not None and self.state[day] else RISK_OFF
        return super().allocate(book, date, ids, markets, hour)


def replay(label: str, start: str, end: str, candidate: bool, cost: int):
    panels = load_panels(label, start, end)
    sim = RegimeSimulation(panels, start, end) if candidate else Simulation(panels, start, end)
    stats, book, daily = sim.run(FIXED, cost)
    fills = pd.DataFrame(book.events)
    cycles = pd.DataFrame(book.cycles(pd.Timestamp(end)))
    realized = float(cycles.loc[cycles.closed, "net"].sum()) if not cycles.empty else 0.0
    open_net = float(cycles.loc[~cycles.closed, "net"].sum()) if not cycles.empty else 0.0
    close(realized, stats["realized"])
    close(open_net, stats["open_net"])
    close(stats["ending"] - 65000, realized + open_net)
    return stats, daily, fills, cycles, (sim.state if candidate else None)


def gate(summary: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for cost in (1, 2):
        base = summary[(summary.cost == cost) & summary.plan.eq("baseline")].iloc[0]
        candidate = summary[(summary.cost == cost) & summary.plan.eq("regime_tilt")].iloc[0]
        tests = {
            "net_profit_higher": candidate.ending > base.ending + 1e-7,
            "closed_net_higher": candidate.realized > base.realized + 1e-7,
            "drawdown_within_1pp": candidate.dd_pct <= base.dd_pct + 1.0 + 1e-9,
            "no_halt": not bool(candidate.halt),
        }
        rows.append({
            "cost": cost,
            "baseline_net_pct": base.net_pct,
            "candidate_net_pct": candidate.net_pct,
            "net_delta_pp": candidate.net_pct - base.net_pct,
            "baseline_realized": base.realized,
            "candidate_realized": candidate.realized,
            "realized_delta": candidate.realized - base.realized,
            "baseline_dd_pct": base.dd_pct,
            "candidate_dd_pct": candidate.dd_pct,
            "dd_delta_pp": candidate.dd_pct - base.dd_pct,
            "baseline_halt": bool(base.halt),
            "candidate_halt": bool(candidate.halt),
            **tests,
            "all_pass": all(tests.values()),
        })
    return pd.DataFrame(rows)


def reconcile(summary, daily, cycles):
    check(not summary.empty and not daily.empty, "empty result")
    key = ["plan", "cost", "date"]
    check(not daily.duplicated(key).any(), "duplicate daily equity")
    for row in summary.itertuples():
        frame = daily[daily.plan.eq(row.plan) & daily.cost.eq(row.cost)].sort_values("date")
        ledger = cycles[cycles.plan.eq(row.plan) & cycles.cost.eq(row.cost)]
        check(len(frame) == len(pd.date_range(row.start, row.end)), ("daily coverage", row))
        close(float(frame.equity.iloc[-1]), float(row.ending))
        close(float(ledger.loc[ledger.closed, "net"].sum()), float(row.realized))
        close(float(ledger.loc[~ledger.closed, "net"].sum()), float(row.open_net))


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(parents=True, exist_ok=True)
    locked = training_lock()
    summaries, dailies, fills_all, cycles_all, states = [], [], [], [], []
    for cost in (1, 2):
        for plan, candidate in (("baseline", False), ("regime_tilt", True)):
            stats, daily, fills, cycles, state = replay(
                "train", TRAIN_START, TRAIN_END, candidate, cost
            )
            stats.update(plan=plan, window="train", source="continuous_proxy")
            summaries.append(stats)
            dailies.append(daily.assign(plan=plan, window="train", source="continuous_proxy", cost=cost))
            fills_all.append(fills.assign(plan=plan, window="train", source="continuous_proxy", cost=cost))
            cycles_all.append(cycles.assign(plan=plan, window="train", source="continuous_proxy", cost=cost))
            if state is not None:
                panel = load_panels("train", TRAIN_START, TRAIN_END)[B]
                states.append(pd.DataFrame({"date": panel.d.dates, "btc_above_ma120_prior": state}).query("date >= @TRAIN_START and date <= @TRAIN_END"))
    summary = pd.DataFrame(summaries)
    daily = pd.concat(dailies, ignore_index=True)
    fills = pd.concat(fills_all, ignore_index=True)
    cycles = pd.concat(cycles_all, ignore_index=True)
    state_frame = states[0].drop_duplicates("date")
    state_frame.to_csv(ROOT / "BTC状态.csv", index=False)
    state_frame.to_csv(OUT / "BTC状态.csv", index=False)
    reconcile(summary, daily, cycles)

    official = pd.read_csv(REFERENCE / "SYS46训练账户.csv")
    base = summary[summary.plan.eq("baseline")].set_index("cost")
    reference = official[
        official.start.eq(TRAIN_START)
        & official.end.eq(TRAIN_END)
        & official.display_plan.eq("C1")
    ].set_index("cost")
    parity = []
    for cost in (1, 2):
        for field in ("ending", "net_pct", "dd_pct", "realized", "open_net", "fees", "funding"):
            delta = float(base.loc[cost, field]) - float(reference.loc[cost, field])
            parity.append({"cost": cost, "field": field, "current": base.loc[cost, field], "official": reference.loc[cost, field], "delta": delta})
            close(float(base.loc[cost, field]), float(reference.loc[cost, field]))
    parity_frame = pd.DataFrame(parity)
    decision = gate(summary)
    summary.to_csv(ROOT / "训练账户.csv", index=False, float_format="%.14g")
    daily.to_parquet(ROOT / "训练日账.parquet", index=False, compression="zstd")
    fills.to_parquet(ROOT / "训练成交.parquet", index=False, compression="zstd")
    cycles.to_parquet(ROOT / "训练交易周期.parquet", index=False, compression="zstd")
    parity_frame.to_csv(ROOT / "SYS46基线复算.csv", index=False, float_format="%.14g")
    decision.to_csv(ROOT / "训练晋级门槛.csv", index=False, float_format="%.14g")
    summary.to_csv(OUT / "训练账户.csv", index=False, float_format="%.14g")
    daily.to_parquet(OUT / "训练日账.parquet", index=False, compression="zstd")
    fills.to_parquet(OUT / "训练成交.parquet", index=False, compression="zstd")
    cycles.to_parquet(OUT / "训练交易周期.parquet", index=False, compression="zstd")
    parity_frame.to_csv(OUT / "SYS46基线复算.csv", index=False, float_format="%.14g")
    decision.to_csv(OUT / "训练晋级门槛.csv", index=False, float_format="%.14g")
    passed = bool(decision.all_pass.all())
    outcome = {
        "candidate": "BTC close above prior 120 valid-close SMA => weights 1.20/0.90/0.90; otherwise 1/1/1",
        "training_window": [TRAIN_START, TRAIN_END],
        "training_source": "continuous futures and BTC price proxies; fit panels only",
        "baseline": "SYS46 U1C1B0BF, 65000 USDT",
        "gate_passed": passed,
        "validation_accessed": False,
        "validation_status": "eligible for one sealed validation run" if passed else "not run because training gate failed",
        "decision_rows": decision.to_dict(orient="records"),
        "limitation": "Early BTC history and continuous commodity/US series are proxies, not native perpetual records.",
    }
    (ROOT / "训练结论.json").write_text(pd.Series(outcome).to_json(force_ascii=False, indent=2), encoding="utf-8")
    for path in [ROOT / "训练结论.json", ROOT / "训练账户.csv", ROOT / "训练日账.parquet", ROOT / "训练成交.parquet", ROOT / "训练交易周期.parquet", ROOT / "训练晋级门槛.csv", ROOT / "SYS46基线复算.csv", ROOT / "BTC状态.csv"]:
        (OUT / path.name).write_bytes(path.read_bytes())
    verify(locked)
    output_files = [locked, ROOT / "训练结论.json", ROOT / "训练账户.csv", ROOT / "训练日账.parquet", ROOT / "训练成交.parquet", ROOT / "训练交易周期.parquet", ROOT / "训练晋级门槛.csv", ROOT / "SYS46基线复算.csv", ROOT / "BTC状态.csv", *[OUT / name for name in ("训练结论.json", "训练账户.csv", "训练日账.parquet", "训练成交.parquet", "训练交易周期.parquet", "训练晋级门槛.csv", "SYS46基线复算.csv", "BTC状态.csv")]]
    lock(ROOT / "训练结果锁.json", {str(path): sha(path) for path in output_files})
    verify(ROOT / "训练结果锁.json")
    print(summary[["cost", "plan", "net_pct", "realized", "open_net", "dd_pct", "fees", "funding", "halt", "adds"]].to_string(index=False))
    print(decision.to_string(index=False))
    print(f"validation_accessed=False; training_gate_passed={passed}")


if __name__ == "__main__":
    main()
