"""Verify the published training and validation evidence without market panels."""

from pathlib import Path
import hashlib
import json

import numpy as np
import pandas as pd


ROOT = Path("交易思路/回测报告/2026-12-30-继续探索51/共池滚仓")
OUT = Path("reports/pools751/roll")


def verify_lock(path: Path) -> None:
    entries = json.loads(path.read_text())
    for name, expected in entries.items():
        target = Path(name)
        if not target.is_file():
            raise FileNotFoundError(f"Archive entry missing from {path.name}: {name}")
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        if digest != expected:
            raise ValueError(f"Archive digest mismatch: {name}")


def main() -> None:
    for name in [
        "训练结果锁.json",
        "核查锁.json",
        "验证结果锁.json",
        "验证结果锁-复算.json",
    ]:
        verify_lock(ROOT / name)

    train = pd.read_csv(ROOT / "训练账户.csv")
    gate = pd.read_csv(ROOT / "训练晋级门槛.csv")
    if not gate.all_pass.all() or set(gate.cost) != {1, 2}:
        raise ValueError("The archived training gate is inconsistent")
    for row in train.itertuples():
        np.testing.assert_allclose(
            row.ending - 65000, row.realized + row.open_net, rtol=0, atol=1e-6
        )

    validation = pd.read_csv(ROOT / "验证账户-复算.csv")
    for source in ("proxy", "okx", "binance"):
        pair = validation[validation.source.eq(source)]
        if len(pair) != 4:
            raise ValueError(f"Incomplete validation window: {source}")
        for cost in (1, 2):
            rows = pair[pair.cost.eq(cost)].set_index("plan")
            base, candidate = rows.loc["baseline"], rows.loc["larger_cap"]
            if candidate.ending <= base.ending or candidate.realized <= base.realized:
                raise ValueError(f"Return comparison changed: {source}, cost {cost}")
            np.testing.assert_allclose(
                candidate.ending - 65000,
                candidate.realized + candidate.open_net,
                rtol=0,
                atol=2e-6,
            )

    proxy = validation[validation.source.eq("proxy")].set_index(["plan", "cost"])
    for cost in (1, 2):
        if not bool(proxy.loc[("baseline", cost), "halt"]):
            raise ValueError("Expected the archived proxy baseline halt")
        if not bool(proxy.loc[("larger_cap", cost), "halt"]):
            raise ValueError("Expected the archived proxy candidate halt")
        if proxy.loc[("larger_cap", cost), "halt_date"] >= proxy.loc[("baseline", cost), "halt_date"]:
            raise ValueError("The proxy candidate halt date changed")

    binance = validation.query("source == 'binance' and cost == 2").set_index("plan")
    if binance.loc["larger_cap", "without_best"] >= binance.loc["baseline", "without_best"]:
        raise ValueError("The Binance double-cost concentration finding changed")

    print("训练与验证档案校验通过，训练门槛通过，代理停机与 Binance 双费集中风险均复现。")


if __name__ == "__main__":
    main()
