"""7.47 BTC addition caps. Run only as a standalone training process."""
import inspect
import json
import textwrap
from itertools import product
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from quant_system.backtest.shared_pool import Book
from scripts.pools745.btc import train as old
from scripts.pools745.btc.train import START, END, baseline, check, sha

ROOT = Path("交易思路/回测报告/2026-12-30-继续探索47/BTC追加")
OUT = Path("reports/pools747/btc_addsize")
TABLES = dict(fills="训练成交", daily="训练逐日净值", cycles="训练周期")


def revised():
    # Exact substitution in a private function copy, preserving all other limits.
    source = textwrap.dedent(inspect.getsource(Book.enter))
    key = "p.initial / (2 ** (p.stage + 1))"
    check(source.count(key) == 1, "Unexpected sizing function")
    replacement = f'(p.initial * (0.70, 0.45)[p.stage] if market == "BTC01" else {key})'
    scope = {}
    exec(source.replace(key, replacement), Book.enter.__globals__, scope)
    return scope["enter"]


def lock(name, files):
    path = ROOT / (name + ".json")
    data = json.dumps({str(p): sha(p) for p in files}, ensure_ascii=False, sort_keys=True, indent=2)
    if path.exists():
        check(path.read_text() == data, "Changed " + name)
    else:
        path.write_text(data)


def main():
    old.verify_lock("训练输入锁")
    old.verify_lock("训练输出锁")
    inputs = [ROOT / "事前约定.md", Path("scripts/pools747/btc_addsize/train.py"),
              Path(inspect.getfile(Book)).resolve().relative_to(Path.cwd()),
              old.ROOT / "训练输入锁.json", old.ROOT / "训练输出锁.json",
              Path("scripts/pools74/offshore/panels.py"),
              *(p for k in ("members", "continuous", "stamp")
                for p in (Path("reports/v35_periods/panels/fit") / k).glob("*") if p.is_file())]
    lock("训练输入锁", inputs)
    ref = {k: pd.read_parquet(old.ROOT / (v + ".parquet")) for k,v in TABLES.items()}
    batch, sim = baseline.build("train", START, END)
    baseline.install(sim)
    sim.policy, sim.stress = "J", "base"
    candidate = revised()
    accounts, decisions = [], []
    frames = {k: [] for k in TABLES}
    for plan, cost in product("WF", (1, 2)):
        sim.plan = plan
        for policy, function in [("control", Book.enter), ("expanded", candidate)]:
            label = ("base" if policy == "control" else policy) + "_W_" + plan
            with patch.object(Book, "enter", function):
                row, _, _ = baseline.simulate(batch, sim, "P301", cost, levels="W", label=label)
            z = batch.pairs[-1][1]
            row.update(policy=policy, plan="J"+plan)
            for k in TABLES:
                table = z[k].assign(plan=row["plan"], cost=cost, policy=policy)
                if policy == "control":
                    expected = ref[k][ref[k].plan.eq(row["plan"]) & ref[k].cost.eq(cost) & ref[k].policy.eq("control")]
                    baseline.exact(table, expected)
                frames[k].append(table)
            f = z["fills"]
            btc = f[f.market.eq("BTC01")]
            seeds = btc[btc.action.eq("open")].set_index("cycle").quantity
            prev = seeds
            for stage, cap in enumerate((.5,.25) if policy == "control" else (.7,.45),1):
                adds = btc[btc.action.eq("add") & btc.stage.eq(stage)].set_index("cycle").quantity
                ratio = adds / seeds.loc[adds.index]
                check((ratio <= cap + 1e-12).all() and (adds <= prev.loc[adds.index]+1e-12).all(), "Add cap")
                row[f"max_ratio_{stage}"] = ratio.max()
                row[f"above_old_{stage}"] = int((ratio > .5**stage + 1e-12).sum())
                prev = adds
            accounts.append(row)
            if policy == "control":
                control = row
        a,b,d = [row[k]-control[k] for k in ("profit","realized","dd_pct")]
        halt = bool(row["halt"] or control["halt"])
        decisions.append(dict(plan=row["plan"],cost=cost,delta_profit=a,delta_realized=b,delta_dd_pct=d,
                              halt=halt,passed=a>0 and b>0 and d<=1 and not halt))
        print(decisions[-1],flush=True)
    lock("训练输入锁", inputs)
    outputs = [ROOT / "训练输入锁.json"]
    for name, rows in [("训练账户",accounts),("训练判定",decisions)]:
        outputs.append(ROOT / (name+".csv"))
        pd.DataFrame(rows).to_csv(outputs[-1],index=False,float_format="%.17g")
    for k,v in TABLES.items():
        outputs.append(OUT / (v+".parquet"))
        pd.concat(frames[k],ignore_index=True).to_parquet(outputs[-1],index=False,compression="zstd")
    lock("训练输出锁", outputs)


if __name__ == "__main__":
    main()
