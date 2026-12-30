"""2012–2016 only. Exact controls against the 7.39 archive before comparison."""

import json
from itertools import product
from pathlib import Path

import pandas as pd

from scripts.pools74.offshore.panels import B
from scripts.pools723.confirm import study as baseline
from scripts.pools739.first import model as archive

from .model import CODE, OUT, ROOT, U, check, screen

START, END = "2012-01-01", "2016-12-31"


def lock(name, paths):
    contents = (
        json.dumps(baseline.digest(paths), ensure_ascii=False, sort_keys=True, indent=2)
        + "\n"
    )
    target = ROOT / (name + ".json")
    if target.exists():
        check(target.read_text() == contents, "Lock mismatch: " + name)
    else:
        target.write_text(contents)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    archive.validate("训练锁")
    prev = archive.OUT / f"train_{START}_{END}"
    paths = [
        ROOT / "事前约定.md",
        CODE / "model.py",
        CODE / "train.py",
        archive.ROOT / "训练锁.json",
        archive.ROOT / "训练账户.csv",
        baseline.CODE / "study.py",
        Path("scripts/pools718/joint/engine.py"),
        Path("scripts/pools74/offshore/execution.py"),
        Path("scripts/pools739/first/model.py"),
        Path("scripts/pools74/offshore/panels.py"),
        Path("scripts/pools74/offshore/portfolio.py"),
        Path("scripts/pools718/joint/replay.py"),
        *(
            p
            for source in ("members", "continuous", "stamp")
            for p in (Path("reports/v35_periods/panels/fit") / source).glob("*")
            if p.is_file()
        ),
        *prev.glob("*.parquet"),
    ]
    lock("训练输入锁", paths)
    ref = baseline.reference(prev)
    prior = pd.read_csv(archive.ROOT / "训练账户.csv", float_precision="round_trip")
    batch, sim = baseline.build("train", START, END)
    baseline.install(sim)
    sim.policy, sim.stress = "J", "base"
    accounts, comparisons = [], []
    ledgers = {"daily": [], "fills": [], "cycles": []}
    controls, annual = {}, []
    for candidate in (False, True):
        lock("训练输入锁", paths)
        if candidate:
            panel = batch.views["U"]
            panel.signals[1], audit = screen(panel)
            print(audit.changed.value_counts())
        for plan, cost in product(("W", "F"), (1, 2)):
            sim.plan = plan
            kind = "smooth" if candidate else "control"
            r, z, _ = baseline.simulate(
                batch,
                sim,
                "P301",
                cost,
                levels="W",
                label=("smooth_W_" if candidate else "base_W_") + plan,
            )
            c = z["cycles"]
            us = c[c.market.eq(U)]
            r.update(
                plan="J" + plan,
                btc_seeds=int(
                    ((z["fills"].market == B) & (z["fills"].action == "open")).sum()
                ),
            )
            if not candidate:
                baseline.match(z, ref, r["variant"], cost)
                old = prior[
                    (prior.start == START)
                    & (prior.plan == r["plan"])
                    & (prior.cost == cost)
                ]
                actual = pd.DataFrame([r])[old.columns]
                expected = old.reset_index(drop=True)
                for column in actual.columns:
                    if pd.api.types.is_datetime64_any_dtype(actual[column]):
                        actual[column] = actual[column].dt.strftime("%Y-%m-%d")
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
                control = r
            r.update(
                policy=kind, us_profit=us.net.sum(), us_realized=us[us.closed].net.sum()
            )
            check(abs(r["US01"] - r["us_profit"]) < 1e-6, "US ledger")
            accounts.append(r)
            for key, frames in ledgers.items():
                frames.append(z[key].assign(plan=r["plan"], cost=cost, policy=kind))
            d = z["daily"]
            check(
                str(d.date.min().date()) == START and str(d.date.max().date()) == END,
                "dates",
            )
            ends = d.groupby(d.date.dt.year).equity.last()
            years = ends - ends.shift(fill_value=65000)
            check(len(years) == 5 and abs(years.sum() - r["profit"]) < 1e-7, "years")
            if not candidate:
                controls[plan, cost] = r, years
                continue
            control, orig = controls[plan, cost]
            check(r["profit"] != control["profit"], "No change")
            gains = years - orig
            for year in gains.index:
                annual.append(
                    {
                        "plan": r["plan"],
                        "cost": cost,
                        "year": year,
                        "base": orig[year],
                        "smooth": years[year],
                        "delta": gains[year],
                    }
                )
            profit, closed, dd = [
                r[k] - control[k] for k in ("profit", "realized", "dd_pct")
            ]
            wins = int((gains > 0).sum())
            comparisons.append(
                {
                    "plan": r["plan"],
                    "cost": cost,
                    "delta_profit": profit,
                    "delta_realized": closed,
                    "delta_dd_pct": dd,
                    "halt": r["halt"],
                    "wins": wins,
                    "passed": profit > 0
                    and closed > 0
                    and dd <= 1
                    and not r["halt"]
                    and wins >= 4,
                }
            )
    result = pd.DataFrame(comparisons)
    cycles = pd.concat(ledgers["cycles"], ignore_index=True)
    base = cycles.query(
        "plan=='JW' and cost==2 and policy=='control' and market==@U"
    ).sort_values("start")
    dates = panel.d.dates
    base["signal"] = dates[dates.searchsorted(base.start) - 1]
    alt = cycles.query("plan=='JW' and cost==2 and policy=='smooth' and market==@U")
    removed = base.merge(alt[["symbol","start"]], how="left", on=["symbol","start"], indicator=True).query("_merge=='left_only'").drop(columns="_merge")
    example = removed.merge(audit, on=["symbol","signal"]).head(1)
    check(len(example) == 1, "No blocked trade")
    audit.to_parquet(OUT / "信号.parquet", index=False)
    files = [OUT / "信号.parquet", ROOT / "训练输入锁.json"]
    for name, table in (
        ("训练账户", pd.DataFrame(accounts)),
        ("训练判定", result),
        ("年度", pd.DataFrame(annual)),
        (
            "信号年度",
            audit.groupby(audit.signal.dt.year)
            .agg(
                total=("changed", "size"),
                changed=("changed", "sum"),
                available=("score", "count"),
            )
            .reset_index(),
        ),
        ("案例", example),
        (
            "成本",
            pd.DataFrame(accounts)[
                ["plan", "cost", "policy", "fees", "funding", "exit_fee", "fills"]
            ],
        ),
    ):
        files.append(ROOT / (name + ".csv"))
        table.to_csv(files[-1], index=False, float_format="%.17g")
    for key, name in (
        ("daily", "训练逐日净值"),
        ("cycles", "训练周期"),
        ("fills", "训练成交"),
    ):
        files.append(OUT / (name + ".parquet"))
        pd.concat(ledgers[key], ignore_index=True).to_parquet(
            files[-1], index=False, compression="zstd"
        )
    lock("训练输入锁", paths)
    lock("训练输出锁", files)
    print(result.to_string(index=False))
    print(
        pd.DataFrame(accounts)[
            [
                "plan",
                "cost",
                "policy",
                "profit",
                "realized",
                "open_net",
                "dd_pct",
                "halt",
                "us_profit",
                "us_realized",
                "fees",
            ]
        ].to_string(index=False)
    )


if __name__ == "__main__":
    main()
