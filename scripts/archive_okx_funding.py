"""Idempotent incremental archiver CLI for OKX signed historical funding rates (delegates to `quant_system.data.funding_archiver`)."""

from __future__ import annotations

import argparse
from pathlib import Path

from quant_system.data.funding_archiver import (
    COLUMNS,
    OKX_FUNDING_URL,
    archive_funding_rates,
    configured_okx_inst_ids,
    fetch_contract_funding,
    merge_funding_frames,
)

__all__ = [
    "COLUMNS",
    "OKX_FUNDING_URL",
    "archive_funding_rates",
    "configured_okx_inst_ids",
    "fetch_contract_funding",
    "merge_funding_frames",
    "main",
]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config/default.yaml")
    parser.add_argument("--out", default="data_store/okx_funding")
    parser.add_argument("--seed", default="reports/four_market_study_20261224/cache/okx_funding")
    args = parser.parse_args()
    seed = args.seed if Path(args.seed).exists() else None
    res = archive_funding_rates(config_path=args.config, out_dir=args.out, seed_dir=seed)
    ok = len(res["contracts"])
    errs = len(res["errors"])
    print(f"Archived OKX funding: {ok}/{res['contract_count']} contracts, errors={errs}, manifest={Path(args.out)/'manifest.json'}")
    if errs:
        for k, v in res["errors"].items():
            print(f"  ERROR {k}: {v}")


if __name__ == "__main__":
    main()
