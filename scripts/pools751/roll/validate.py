"""Frozen two-cost SYS46 comparison on three separate historical windows."""
from pathlib import Path
import pandas as pd
from scripts.pools751.roll.study import (
    ROOT, OUT, FIXED, check, close, gate, inventory, load_panels, lock,
    reconcile, sha, simulation, verify,
)
from scripts.pools74.offshore.panels import ROOT as REF, LAST


def main():
    names = ["训练输入锁.json", "训练结果锁.json", "核查锁.json"]
    for name in names:
        verify(ROOT / name)
    verify(ROOT / "验证结果锁.json")
    train = pd.read_csv(ROOT / "训练晋级门槛.csv")
    check(list(train.cost) == [1, 2] and train.all_pass.all(), "training failed")
    sources = ["proxy", "okx", "binance"]
    start = "2017-01-01"
    files = [ROOT / n for n in names + ["训练报告.md", "验证约定.md",
                                        "验证输入锁.json", "验证结果锁.json",
                                        "验证复算约定.md"]]
    files.extend([Path("scripts/pools751/roll/validate.py"), REF / "固定复验.csv",
                  Path("src/quant_system/backtest/horizon/perpetual.py")])
    frozen = ROOT / "验证输入锁-复算.json"
    lock(frozen, {**inventory(sources), **{str(p): sha(p) for p in files}})
    verify(frozen)
    ref = pd.read_csv(REF / "固定复验.csv")
    stats, fills, days, ledgers, decisions, parity = [], [], [], [], [], []
    for source in sources:
        for plan, multiplier in [("baseline", 1), ("larger_cap", 1.2)]:
            for cost in [1, 2]:
                panels = load_panels(source, start, LAST)
                row, book, daily = simulation(multiplier)(panels, start, LAST).run(FIXED, cost)
                tag = dict(plan=plan, cost=cost, source=source)
                close(row["ending"] - 65000, row["realized"] + row["open_net"])
                close(row["dd_pct"], (1 - daily.equity / daily.equity.cummax().clip(lower=65000)).max()*100)
                if plan == "baseline":
                    official = ref[(ref.case == FIXED) & (ref.cost == cost) &
                                   (ref["sample"] == source) & (ref.variant == "regular")].squeeze()
                    for field in ("ending", "realized", "open_net", "fees", "funding", "dd_pct"):
                        close(row[field], official[field])
                        parity.append(dict(**tag, field=field, delta=row[field]-official[field]))
                f = pd.DataFrame(book.events)
                a = f[f.action.eq("add")]
                check(set(a.market) == {"BTC01"} and (a.net > 0).all()
                      and min(b["pre_net"] for b in book.bounds) > 0, "add constraints")
                close(f.fee.sum(), row["fees"])
                stats.append({**row, **tag, "best_share_pct": 100*row["best"]/row["realized"],
                              **{k+"_first": v for k,v in f.groupby("market").date.min().items()}})
                fills.append(f.assign(**tag))
                days.append(daily.assign(**tag))
                ledgers.append(pd.DataFrame(book.cycles(pd.Timestamp(LAST))).assign(**tag))
                print(source, cost, plan, row["ending"], flush=True)
                del panels
        summary = pd.DataFrame(stats[-4:])
        reconcile(summary, pd.concat(days[-4:]), pd.concat(ledgers[-4:]))
        decisions.append(gate(summary.replace({"plan": {"larger_cap": "regime_tilt"}})).assign(source=source))
    outputs = [frozen]
    for name, df in [("验证账户", pd.DataFrame(stats)), ("验证对照", pd.concat(decisions)),
                     ("验证基线复算", pd.DataFrame(parity))]:
        path = ROOT / (name + "-复算.csv")
        df.to_csv(path, index=False, float_format="%.8f")
        outputs.append(path)
    for name, frames in [("验证日账", days), ("验证成交", fills), ("验证周期", ledgers)]:
        path = OUT / (name + "-复算.parquet")
        frame = pd.concat(frames, ignore_index=True)
        if name == "验证日账":
            columns = frame.select_dtypes(include="floating").columns
            frame.loc[:, columns] = frame.loc[:, columns].round(8)
        frame.to_parquet(path, index=False, compression="zstd")
        outputs.append(path)
    verify(frozen)
    result_lock = ROOT / "验证结果锁-复算.json"
    lock(result_lock, {str(p): sha(p) for p in outputs})
    verify(result_lock)


if __name__ == "__main__":
    main()
