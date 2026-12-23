"""A-Share Point-in-Time (PIT) Raw/Adjusted Factor Lineage & Board Price-Limit Tradability Rules."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


def a_share_price_limit_pct(symbol: str, *, name: str = "") -> float:
    """Return statutory daily price-limit ratio for an A-share ticker."""
    nm = (name or "").upper()
    if "ST" in nm:
        return 0.05
    code = symbol.strip().upper().split(".")[0]
    if code.startswith(("300", "301", "688", "689")):
        return 0.20
    if code.startswith(("8", "43", "92")):
        return 0.30
    return 0.10


def min_lot_for_cn_symbol(symbol: str) -> int:
    """STAR Market (688*) requires minimum 200 shares; Main/ChiNext/ETFs require 100-share lots."""
    code = symbol.strip().upper().split(".")[0]
    if code.startswith(("688", "689")):
        return 200
    return 100


def round_cn_order_shares(symbol: str, raw_qty: float) -> int:
    """Floor raw share quantity to valid A-share board order units.

    - Main board / ChiNext / ETFs: integer multiples of 100 shares.
    - STAR Market (688*): minimum 200 shares; kept at 100-share clean lots >= 200 for broker compatibility.
    """
    if not np.isfinite(raw_qty) or raw_qty <= 0:
        return 0
    min_lot = min_lot_for_cn_symbol(symbol)
    if raw_qty < min_lot:
        return 0
    return int((int(raw_qty) // 100) * 100)


def is_limit_up_unbuyable(
    prev_close: float,
    open_px: float,
    high_px: float,
    low_px: float,
    symbol: str,
    *,
    name: str = "",
    tolerance: float = 0.0018,
) -> bool:
    """Detect A-share limit-up open where a morning market/limit buy cannot realistically fill.

    When open_px is already at the daily upper limit AND low_px never dipped meaningfully below open_px
    (one-word limit-up board), long entry must be rejected (`LIMIT_UP_UNBUYABLE`).
    """
    if prev_close <= 0 or open_px <= 0:
        return False
    lim = a_share_price_limit_pct(symbol, name=name)
    limit_up_px = round(prev_close * (1.0 + lim), 2)
    at_limit_open = open_px >= limit_up_px * (1.0 - tolerance)
    never_opened_board = low_px >= limit_up_px * (1.0 - tolerance) and abs(high_px - low_px) <= max(0.01, open_px * 0.002)
    return bool(at_limit_open and never_opened_board)


def is_one_word_limit_down_unsellable(
    prev_close: float,
    open_px: float,
    high_px: float,
    low_px: float,
    symbol: str,
    *,
    name: str = "",
    tolerance: float = 0.0018,
) -> bool:
    """Detect A-share one-word limit-down lock where long holders cannot sell until a subsequent bar opens."""
    if prev_close <= 0 or open_px <= 0:
        return False
    lim = a_share_price_limit_pct(symbol, name=name)
    limit_dn_px = round(prev_close * (1.0 - lim), 2)
    at_limit_dn = high_px <= limit_dn_px * (1.0 + tolerance)
    locked = abs(high_px - low_px) <= max(0.01, open_px * 0.002)
    return bool(at_limit_dn and locked)


def derive_pit_raw_and_adj_factor(raw_df: pd.DataFrame, qfq_df: pd.DataFrame) -> pd.DataFrame:
    """Combine unadjusted `raw_ohlcv` with `qfq` bars to persist `raw_open`, `raw_close`, and `adj_factor`."""
    if qfq_df is None or qfq_df.empty:
        return qfq_df
    out = qfq_df.copy()
    if raw_df is None or raw_df.empty:
        if "raw_close" not in out.columns:
            out["raw_open"] = out["open"].astype(float)
            out["raw_close"] = out["close"].astype(float)
            out["adj_factor"] = 1.0
        return out

    common = out.index.intersection(raw_df.index)
    out["raw_open"] = out["open"].astype(float)
    out["raw_close"] = out["close"].astype(float)
    out["adj_factor"] = 1.0
    if not common.empty:
        r_open = raw_df.loc[common, "open"].astype(float)
        r_close = raw_df.loc[common, "close"].astype(float)
        out.loc[common, "raw_open"] = r_open
        out.loc[common, "raw_close"] = r_close
        out.loc[common, "adj_factor"] = np.where(r_close > 0, out.loc[common, "close"].astype(float) / r_close, 1.0)
    return out


def audit_and_record_qfq_revision(
    existing_df: pd.DataFrame | None,
    incoming_df: pd.DataFrame | None,
    *,
    symbol: str,
    data_dir: str | Path,
    rel_tol: float = 0.0025,
) -> dict[str, Any]:
    """Detect corporate-action `qfq` historical revisions on overlapping bars and log immutable PIT lineage."""
    if existing_df is None or existing_df.empty or incoming_df is None or incoming_df.empty:
        return {"revised": False, "overlapping_bars": 0, "changed_bars": 0}

    overlap = existing_df.index.intersection(incoming_df.index)
    if len(overlap) <= 1:
        return {"revised": False, "overlapping_bars": len(overlap), "changed_bars": 0}

    # Exclude the latest bar (which might still have been refreshing intraday)
    hist_idx = overlap[:-1]
    old_c = existing_df.loc[hist_idx, "close"].astype(float)
    new_c = incoming_df.loc[hist_idx, "close"].astype(float)
    rel_diff = (new_c - old_c).abs() / old_c.replace(0.0, np.nan)
    changed = rel_diff[rel_diff > rel_tol].dropna()
    if changed.empty:
        return {"revised": False, "overlapping_bars": len(hist_idx), "changed_bars": 0}

    record = {
        "detected_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "symbol": symbol,
        "overlapping_bars": int(len(hist_idx)),
        "changed_bars": int(len(changed)),
        "max_rel_shift": round(float(changed.max()), 6),
        "sample_date": str(changed.index[-1])[:10],
        "old_close_sample": round(float(old_c.loc[changed.index[-1]]), 4),
        "new_close_sample": round(float(new_c.loc[changed.index[-1]]), 4),
    }
    try:
        log_path = Path(data_dir) / "pit_revisions.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return {"revised": True, **record}
