"""Training ledger checks and concentration diagnostics."""
import numpy as np
import pandas as pd
from scripts.pools751.roll.study import ROOT, OUT, verify, check, close, lock, sha


def main():
    verify(ROOT / "训练输入锁.json")
    verify(ROOT / "训练结果锁.json")
    fills = pd.read_parquet(OUT / "训练成交.parquet")
    cycles = pd.read_parquet(OUT / "训练交易周期.parquet")
    days = pd.read_parquet(OUT / "训练日账.parquet")
    summary = pd.read_csv(ROOT / "训练账户.csv")
    adds = pd.read_csv(ROOT / "追加限额.csv")
    joined = pd.read_csv(ROOT / "追加变化.csv")
    check(joined.change.notna().all(), "unmatched additions")
    check((adds.net > 0).all(), "loss at fill")
    check((np.minimum(adds.side * (adds.price - adds.entry),
                      adds.side * (adds.prior - adds.entry)) >= adds.stage * adds.distance - 1e-9).all(),
          "trigger")
    checks = []
    for row in summary.itertuples():
        d, f, c, a = [x[(x.plan == row.plan) & (x.cost == row.cost)]
                      for x in (days, fills, cycles, adds)]
        close((1 - d.equity / d.equity.cummax().clip(lower=65000)).max() * 100, row.dd_pct)
        close(f.fee.sum(), row.fees)
        close(f.fee, f.quantity * f.price.abs() * f.market.map(
            {"BTC01": .0011, "US01": .001, "CM01": .001}) * row.cost)
        scale = .5 if row.plan == "baseline" else .6
        first = a[a.stage == 1].set_index("cycle").quantity
        expected = np.where(a.stage == 1, scale * a.initial,
                            np.minimum(scale * .5 * a.initial, a.cycle.map(first)))
        close(expected, a.size_limit)
        raw = a[["size_limit", "risk_limit", "liquidity", "cash", "exposure"]].min(axis=1)
        check(((raw >= a.quantity - 1e-9) & (raw < a.quantity + a.step + 1e-9)).all(), "rounding")
        pairs = joined[joined.cost == row.cost]
        checks.append(dict(plan=row.plan, cost=row.cost, days=len(d), fills=len(f),
                           closed=len(c[c.closed]), unfinished=len(c[~c.closed]),
                           first=len(first), second=len(a)-len(first),
                           increased=(pairs.change > 0).sum(), decreased=(pairs.change < 0).sum(),
                           **a.binding.value_counts().to_dict()))
    pairs = cycles.query("adds > 0 and closed").pivot(
        index=["cost", "start", "symbol", "side"], columns="plan", values="net").reset_index()
    check(not pairs.isna().any().any(), "unmatched completed rolls")
    pairs["delta"] = pairs.larger_cap - pairs.baseline
    case = fills.query("cost == 1 and cycle == 48")
    results = {"训练核查": pd.DataFrame(checks).fillna(0),
               "已平滚仓对照": pairs, "案例": case}
    files = [Path("scripts/pools751/roll/audit.py"), ROOT / "训练结果锁.json"]
    for name, frame in results.items():
        path = ROOT / (name + ".csv")
        frame.to_csv(path, index=False)
        files.append(path)
    lock(ROOT / "核查锁.json", {str(p): sha(p) for p in files})
    verify(ROOT / "核查锁.json")
    print(results["训练核查"].to_string(index=False))


if __name__ == "__main__":
    from pathlib import Path
    main()
