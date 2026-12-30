"""Frozen training replay for the 7.45 same-day BTC re-entry candidate."""

import json
from itertools import product
from pathlib import Path

import pandas as pd

from scripts.pools714.btcvenue.fetch import sha
from scripts.pools723.confirm import study as baseline
from scripts.pools739.first import model as archive
from scripts.pools76.joint import check

from .model import passes, same_day_reentry, validate_candidate_events


START, END = "2012-01-01", "2016-12-31"
ROOT = Path("交易思路/回测报告/2026-12-30-继续探索45/BTC")
CODE = Path("scripts/pools745/btc")


def lock(name, paths):
    contents = json.dumps(
        {str(path): sha(path) for path in paths},
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
    ) + "\n"
    target = ROOT / (name + ".json")
    if target.exists():
        check(target.read_text() == contents, "Lock mismatch: " + name)
    else:
        target.write_text(contents)


def verify_lock(name):
    data = json.loads((ROOT / (name + ".json")).read_text())
    for path, digest in data.items():
        check(sha(Path(path)) == digest, "Changed input: " + path)


def exact_row(actual, expected):
    check(len(actual) == len(expected) == 1, "Account control row")
    actual = actual.reset_index(drop=True)
    expected = expected.reset_index(drop=True)
    for column in actual.columns:
        if pd.api.types.is_numeric_dtype(expected[column]):
            pd.testing.assert_series_equal(
                pd.to_numeric(actual[column]),
                pd.to_numeric(expected[column]),
                check_dtype=False,
                check_exact=False,
                rtol=0,
                atol=1e-9,
            )
        else:
            pd.testing.assert_series_equal(
                actual[column].astype(str),
                expected[column].astype(str),
                check_dtype=False,
                check_exact=True,
            )


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    archive.validate("训练锁")
    prior_dir = archive.OUT / f"train_{START}_{END}"
    inputs = [
        ROOT / "事前约定.md",
        CODE / "model.py",
        CODE / "train.py",
        archive.ROOT / "训练锁.json",
        archive.ROOT / "训练账户.csv",
        baseline.CODE / "study.py",
        Path("scripts/pools718/joint/engine.py"),
        Path("scripts/pools718/joint/replay.py"),
        Path("scripts/pools74/offshore/execution.py"),
        Path("scripts/pools74/offshore/portfolio.py"),
        *prior_dir.glob("*.parquet"),
    ]
    lock("训练输入锁", inputs)
    verify_lock("训练输入锁")

    reference = baseline.reference(prior_dir)
    prior_accounts = pd.read_csv(archive.ROOT / "训练账户.csv", float_precision="round_trip")
    batch, sim = baseline.build("train", START, END)
    baseline.install(sim)

    accounts, decisions, event_rows = [], [], []
    ledgers = {name: [] for name in ("daily", "fills", "cycles")}
    for plan, cost in product(("W", "F"), (1, 2)):
        pair = {}
        for policy in ("control", "same_day_reentry"):
            events = []
            sim.plan = plan
            sim.stress = "base"
            if policy == "control":
                result, _, _ = baseline.simulate(
                    batch,
                    sim,
                    "P301",
                    cost,
                    levels="W",
                    label="base_W_" + plan,
                )
            else:
                with same_day_reentry(sim, events):
                    result, _, _ = baseline.simulate(
                        batch,
                        sim,
                        "P301",
                        cost,
                        levels="W",
                        label="reentry_W_" + plan,
                    )
                validate_candidate_events(events)

            z = batch.pairs[-1][1]
            fills, cycles = z["fills"], z["cycles"]
            btc = cycles[cycles.market.eq("BTC01")]
            result.update(
                plan="J" + plan,
                policy=policy,
                cost=cost,
                reentry_attempts=len(events),
                reentry_filled=sum(row["reopened"] for row in events),
                btc_seeds=int(
                    ((fills.market == "BTC01") & (fills.action == "open")).sum()
                ),
                btc_adds=int(
                    ((fills.market == "BTC01") & (fills.action == "add")).sum()
                ),
                btc_cycles=len(btc),
                btc_closed=int(btc.closed.sum()),
                btc_realized=float(btc.loc[btc.closed, "net"].sum()),
                btc_open_net=float(btc.loc[~btc.closed, "net"].sum()),
            )
            for side, name in ((1, "long"), (-1, "short")):
                group = btc[btc.side.eq(side)]
                result[name + "_cycles"] = len(group)
                result[name + "_realized"] = float(group.loc[group.closed, "net"].sum())
                result[name + "_open_net"] = float(group.loc[~group.closed, "net"].sum())

            if policy == "control":
                baseline.match(z, reference, result["variant"], cost)
                old = prior_accounts[
                    (prior_accounts.start == START)
                    & (prior_accounts.plan == result["plan"])
                    & (prior_accounts.cost == cost)
                ]
                exact_row(pd.DataFrame([result])[old.columns], old)
            pair[policy] = result
            accounts.append(result)
            if events:
                event_rows.append(
                    pd.DataFrame(events).assign(plan="J" + plan, cost=cost)
                )
            for name in ledgers:
                ledgers[name].append(
                    z[name].assign(plan="J" + plan, cost=cost, policy=policy)
                )

        control = pair["control"]
        candidate = pair["same_day_reentry"]
        delta_net = candidate["profit"] - control["profit"]
        delta_closed = candidate["realized"] - control["realized"]
        delta_dd = candidate["dd_pct"] - control["dd_pct"]
        decisions.append(
            {
                "plan": "J" + plan,
                "cost": cost,
                "control_net": control["profit"],
                "candidate_net": candidate["profit"],
                "delta_net": delta_net,
                "control_closed": control["realized"],
                "candidate_closed": candidate["realized"],
                "delta_closed": delta_closed,
                "control_open_net": control["open_net"],
                "candidate_open_net": candidate["open_net"],
                "control_dd_pct": control["dd_pct"],
                "candidate_dd_pct": candidate["dd_pct"],
                "delta_dd_pct": delta_dd,
                "control_halt": control["halt"],
                "candidate_halt": candidate["halt"],
                "new_halt": bool(candidate["halt"] and not control["halt"]),
                "reentry_attempts": candidate["reentry_attempts"],
                "reentry_filled": candidate["reentry_filled"],
                "passed": passes(
                    delta_net,
                    delta_closed,
                    delta_dd,
                    bool(candidate["halt"] and not control["halt"]),
                ),
            }
        )

    account_frame = pd.DataFrame(accounts)
    decision_frame = pd.DataFrame(decisions)
    check(len(decision_frame) == 4, "Train pair coverage")
    check(set(decision_frame.cost) == {1, 2}, "Cost pair coverage")
    check(len(event_rows) > 0, "Candidate did not encounter a same-day ticket")

    account_frame.to_csv(ROOT / "训练账户.csv", index=False, float_format="%.17g")
    decision_frame.to_csv(ROOT / "训练判定.csv", index=False, float_format="%.17g")
    pd.concat(event_rows, ignore_index=True).to_csv(
        ROOT / "训练同日重入.csv", index=False, float_format="%.17g"
    )
    for name, target in (
        ("daily", "训练逐日净值.parquet"),
        ("fills", "训练成交.parquet"),
        ("cycles", "训练周期.parquet"),
    ):
        pd.concat(ledgers[name], ignore_index=True).to_parquet(
            ROOT / target, index=False, compression="zstd"
        )
    lock(
        "训练输出锁",
        [
            ROOT / "训练账户.csv",
            ROOT / "训练判定.csv",
            ROOT / "训练同日重入.csv",
            ROOT / "训练逐日净值.parquet",
            ROOT / "训练成交.parquet",
            ROOT / "训练周期.parquet",
        ],
    )
    display = [
        "plan",
        "cost",
        "policy",
        "profit",
        "realized",
        "open_net",
        "dd_pct",
        "halt",
        "btc_realized",
        "btc_open_net",
        "reentry_attempts",
        "reentry_filled",
    ]
    print(account_frame[display].to_string(index=False))
    print(decision_frame.to_string(index=False))
    if not decision_frame.passed.all():
        print("STOP: training gate failed; validation data was not opened or computed.")
    else:
        print("TRAIN PASS: native validation may be run once under the frozen protocol.")


if __name__ == "__main__":
    main()
