"""Repeat the strict swap controls at nearby risks and record realized funding coverage."""

import json
from pathlib import Path

import pandas as pd
from run_swaps import ARCHIVE, WINDOWS, read_inputs, run_case

from quant_system.core.config import load_config
from quant_system.core.models import Market

ROOT = Path(__file__).resolve().parent
SENSITIVITY = (
    (Market.BTC, "2020-07-01", 0.02),
    (Market.BTC, "2020-07-01", 0.025),
    (Market.US_STOCK, "2026-02-25", 0.0085),
    (Market.COMMODITY, "2025-04-09", 0.01),
)


def main():
    base = load_config("config/default.yaml")
    specs = json.loads((ARCHIVE / "specs.json").read_text())
    bars, funding, _ = read_inputs(base, specs)
    specifications = [
        ("sensitivity", SENSITIVITY),
        (
            "funding_coverage",
            tuple(
                (market, start, None)
                for market, starts in WINDOWS.items()
                for start in starts
            ),
        ),
    ]
    funding_note = {
        "denominator": "Every actual funding accrual iteration for a held leg on a UTC daily candle, including zero net archived rates. Each leg counts separately and unclosed legs are reported separately.",
        "archived_vs_proxy": "Archived day's signed aggregate is used when present. Otherwise the engine applies the configured positive fixed proxy. Coverage is counted from the actual engine branch used, including opening or closing day only when the engine accrued funding on it.",
        "debits_and_rebates": "Each resulting daily delta is recorded after 1x or 2x stress. Under 2x positive archived net debits double and archived daily net rebates do not. This makes no claim about actual intraday position or exact settlement notional.",
    }
    for category, inputs in specifications:
        output = ROOT / category
        output.mkdir(exist_ok=True)
        (output / "funding_method.json").write_text(
            json.dumps(funding_note, indent=2) + "\n"
        )
        rows = []
        for market, start, risk in inputs:
            for mode in ("NONE", "PYR2"):
                for cost in (1, 2):
                    row, _ = run_case(
                        base,
                        market,
                        bars[market],
                        specs,
                        funding,
                        start,
                        mode,
                        cost,
                        output=output,
                        risk=risk,
                        capture_funding=True,
                        save_detailed=category == "sensitivity",
                    )
                    rows.append(row)
        (output / "summary.json").write_text(
            json.dumps(rows, ensure_ascii=False, indent=2) + "\n"
        )
        pd.DataFrame(rows).to_csv(output / "summary.csv", index=False)


if __name__ == "__main__":
    main()
