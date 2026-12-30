"""SYS46 training only. Tilt risk on eligible additions, never on entries."""
from pathlib import Path

import pandas as pd

from scripts.pools745.portfolio.study import (
    FIXED, REFERENCE, RISK_ON, TRAIN_END, TRAIN_START, Portfolio, Simulation,
    check, close, gate, inventory, load_panels, lock, reconcile, sha, verify,
)

ROOT = Path("交易思路/回测报告/2026-12-30-继续探索46/滚仓分配")
OUT = Path("reports/pools746/roll")


class AddBook(Portfolio):
    adding = False

    def order(self, date, ticket, panel, price, row):
        self.adding = ticket.addon
        try:
            return super().order(date, ticket, panel, price, row)
        finally:
            self.adding = False

    def order_risk(self, market):
        return super().order_risk(market) * (RISK_ON[market] if self.adding else 1.0)


class AddSim(Simulation):
    account_type = AddBook


def reference(name):
    df = pd.read_csv(REFERENCE / name)
    return df[df.start.eq(TRAIN_START) & df.end.eq(TRAIN_END)]


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    files = [
        ROOT / "事前约定.md", Path("scripts/pools746/roll/study.py"),
        Path("scripts/pools745/portfolio/study.py"),
        Path("src/quant_system/backtest/shared_pool.py"),
        Path("src/quant_system/backtest/horizon/market.py"),
        REFERENCE / "SYS46训练账户.csv", REFERENCE / "SYS46训练同日权益.csv",
        *Path("scripts/pools74/offshore").glob("*.py"),
    ]
    frozen = ROOT / "训练输入锁.json"
    lock(frozen, {**inventory(["train"]), **{str(p): sha(p) for p in files}})
    verify(frozen)
    official = reference("SYS46训练账户.csv").query("display_plan == 'C1'").set_index("cost")
    equity = reference("SYS46训练同日权益.csv")
    stats, days, fills, cycles, parity = [], [], [], [], []
    for plan, engine in (("baseline", Simulation), ("add_tilt", AddSim)):
        for cost in (1, 2):
            panels = load_panels("train", TRAIN_START, TRAIN_END)
            row, book, daily = engine(panels, TRAIN_START, TRAIN_END).run(FIXED, cost)
            close(row["ending"] - 65000, row["realized"] + row["open_net"])
            if plan == "baseline":
                for field in ("ending", "net_pct", "dd_pct", "realized", "open_net", "fees", "funding"):
                    value = official.loc[cost, field]
                    close(row[field], value)
                    parity.append((cost, field, abs(row[field] - value)))
                ref = equity[equity.cost.eq(cost)].sort_values("date")
                check(list(pd.to_datetime(ref.date)) == list(daily.date), "date mismatch")
                delta = daily.equity.to_numpy() - ref.C1.to_numpy()
                close(delta, 0)
                parity.append((cost, "daily_equity", abs(delta).max()))
                print("baseline matched", cost, flush=True)
            tag = dict(plan=plan, cost=cost)
            stats.append({**row, **tag})
            days.append(daily.assign(**tag))
            fills.append(pd.DataFrame(book.events).assign(**tag))
            cycles.append(pd.DataFrame(book.cycles(pd.Timestamp(TRAIN_END))).assign(**tag))
            del panels

    summary = pd.DataFrame(stats)
    daily, trades, ledger = [pd.concat(x, ignore_index=True) for x in (days, fills, cycles)]
    reconcile(summary, daily, ledger)
    check(set(trades.loc[trades.action.eq("add"), "market"]) == {"BTC01"}, "roll eligibility")
    # The original gate identifies its candidate by this literal label.
    decision = gate(summary.replace({"plan": {"add_tilt": "regime_tilt"}}))
    outputs = [frozen]
    for name, df in [
        ("训练账户", summary), ("训练晋级门槛", decision),
        ("SYS46基线复算", pd.DataFrame(parity, columns=["cost", "field", "max_abs_delta"])),
    ]:
        path = ROOT / (name + ".csv")
        df.to_csv(path, index=False)
        outputs.append(path)
    for name, df in [("训练日账", daily), ("训练成交", trades), ("训练交易周期", ledger)]:
        path = OUT / (name + ".parquet")
        df.to_parquet(path, index=False, compression="zstd")
        outputs.append(path)
    verify(frozen)
    lock(ROOT / "训练结果锁.json", {str(p): sha(p) for p in outputs})
    verify(ROOT / "训练结果锁.json")
    print(decision.to_string(index=False))


if __name__ == "__main__":
    main()
