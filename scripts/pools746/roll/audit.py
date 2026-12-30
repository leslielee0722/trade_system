"""Post-run identity and add-size checks on frozen training ledgers."""
import pandas as pd

from scripts.pools746.roll.study import ROOT, OUT, verify

if __name__ == "__main__":
    verify(ROOT / "训练结果锁.json")
    for name in ("训练日账", "训练交易周期", "训练成交"):
        data = pd.read_parquet(OUT / (name + ".parquet"))
        for cost, frame in data.groupby("cost"):
            a, b = [x.drop(columns="plan").reset_index(drop=True)
                    for _, x in frame.groupby("plan")]
            pd.testing.assert_frame_equal(a, b, check_exact=True)
            print(name, cost, len(a), "identical")
    base = data[data.plan.eq("baseline")]
    adds = base[base.action.eq("add")].merge(
        base.loc[base.action.eq("open"), ["cost", "cycle", "quantity"]],
        on=["cost", "cycle"], validate="many_to_one", suffixes=("", "_initial"),
    )
    adds["ratio"] = adds.quantity / adds.quantity_initial
    print(adds.groupby(["cost", "stage"]).ratio.agg(["size", "median", "max"]))
