"""Production OKX signed historical funding-rate archiver & position accrued-funding calculator.

Persists per-contract Parquet files under `<data_dir>/okx_funding/<INST_ID>.parquet`, deduplicated by
`funding_time_ms`, overcoming OKX's ~93-day public API retention window over time.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
from typing import Any
import uuid

import pandas as pd
import requests

from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Direction, Market, is_okx_swap_market

OKX_FUNDING_URL = "https://www.okx.com/api/v5/public/funding-rate-history"
COLUMNS = ["funding_time_ms", "timestamp", "date", "rate"]


def _okx_fetch_page(
    session: requests.Session,
    inst_id: str,
    after: str | None = None,
    timeout: float = 12.0,
) -> list[dict[str, Any]]:
    params: dict[str, str] = {"instId": inst_id, "limit": "100"}
    if after is not None:
        params["after"] = after
    for attempt in range(4):
        try:
            resp = session.get(OKX_FUNDING_URL, params=params, timeout=timeout)
            resp.raise_for_status()
            payload = resp.json()
            if str(payload.get("code")) != "0":
                raise ValueError(f"OKX code={payload.get('code')} msg={payload.get('msg')}")
            return list(payload.get("data") or [])
        except Exception:
            if attempt == 3:
                raise
            time.sleep(0.6 * (attempt + 1))
    return []


def fetch_contract_funding(
    session: requests.Session,
    inst_id: str,
    *,
    since_ms: int | None = None,
    max_pages: int = 12,
) -> pd.DataFrame:
    """Fetch recent signed funding settlements for `inst_id` down to `since_ms` (if provided)."""
    rows: dict[int, float] = {}
    after: str | None = None
    for _ in range(max_pages):
        batch = _okx_fetch_page(session, inst_id, after=after)
        if not batch:
            break
        oldest: int | None = None
        for item in batch:
            ft = int(item["fundingTime"])
            raw_rate = item.get("realizedRate")
            if raw_rate is None or str(raw_rate).strip() == "":
                raw_rate = item.get("fundingRate") or "0"
            rows[ft] = float(raw_rate)
            if oldest is None or ft < oldest:
                oldest = ft
        if oldest is None or (since_ms is not None and oldest <= since_ms) or (after is not None and str(oldest) == after):
            break
        after = str(oldest)
        time.sleep(0.05)

    if not rows:
        return pd.DataFrame(columns=COLUMNS)
    df = pd.DataFrame(sorted(rows.items()), columns=["funding_time_ms", "rate"])
    df["timestamp"] = pd.to_datetime(df["funding_time_ms"], unit="ms", utc=True).dt.tz_localize(None)
    df["date"] = df["timestamp"].dt.normalize()
    return df[COLUMNS]


def merge_funding_frames(existing: pd.DataFrame, incoming: pd.DataFrame) -> pd.DataFrame:
    """Pure, idempotent merge deduplicated on `funding_time_ms` (incoming overrides overlapping timestamps)."""
    frames = [f[COLUMNS] for f in (existing, incoming) if f is not None and not f.empty]
    if not frames:
        return pd.DataFrame(columns=COLUMNS)
    merged = pd.concat(frames, ignore_index=True)
    merged["funding_time_ms"] = merged["funding_time_ms"].astype("int64")
    merged["rate"] = merged["rate"].astype("float64")
    merged["timestamp"] = pd.to_datetime(merged["funding_time_ms"], unit="ms", utc=True).dt.tz_localize(None)
    merged["date"] = merged["timestamp"].dt.normalize()
    merged = (
        merged.drop_duplicates(subset=["funding_time_ms"], keep="last")
        .sort_values("funding_time_ms")
        .reset_index(drop=True)
    )
    return merged[COLUMNS]


def _atomic_write_parquet(df: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp.{uuid.uuid4().hex[:8]}.parquet")
    df.to_parquet(tmp, index=False)
    tmp.replace(path)


def configured_okx_inst_ids(config_or_path: AppConfig | str | Path = "config/default.yaml") -> list[str]:
    cfg = config_or_path if isinstance(config_or_path, AppConfig) else load_config(config_or_path)
    out: list[str] = []
    for market in (Market.BTC, Market.COMMODITY, Market.US_STOCK):
        mc = cfg.markets.get(market)
        if mc is None:
            continue
        for sym in mc.universe.all_symbols:
            inst = f"{sym.split('/')[0]}-USDT-SWAP"
            if inst not in out:
                out.append(inst)
    return out


def archive_funding_rates(
    *,
    config_path: str | Path = "config/default.yaml",
    out_dir: str | Path = "data_store/okx_funding",
    seed_dir: str | Path | None = None,
    inst_ids: list[str] | None = None,
    fetcher: Any = None,
    proxy_url: str | None = None,
) -> dict[str, Any]:
    """Incrementally archive signed funding rates for all configured OKX swap contracts."""
    target_dir = Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    seed_path = Path(seed_dir) if seed_dir is not None else None
    targets = list(inst_ids) if inst_ids is not None else configured_okx_inst_ids(config_path)

    manifest: dict[str, Any] = {
        "archived_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config_path": str(config_path),
        "contract_count": len(targets),
        "errors": {},
        "contracts": {},
    }

    session: requests.Session | None = None
    if fetcher is None:
        session = requests.Session()
        if proxy_url:
            session.proxies = {"http": proxy_url, "https": proxy_url}
    try:
        for inst_id in targets:
            pq_path = target_dir / f"{inst_id}.parquet"
            existing = pd.read_parquet(pq_path) if pq_path.exists() else pd.DataFrame(columns=COLUMNS)
            if seed_path is not None and (seed_path / f"{inst_id}.parquet").exists():
                seed_df = pd.read_parquet(seed_path / f"{inst_id}.parquet")
                existing = merge_funding_frames(existing, seed_df)

            since_ms = (int(existing["funding_time_ms"].max()) - 86_400_000) if not existing.empty else None
            try:
                incoming = (
                    fetcher(inst_id, since_ms)
                    if fetcher is not None
                    else fetch_contract_funding(session, inst_id, since_ms=since_ms)  # type: ignore[arg-type]
                )
                merged = merge_funding_frames(existing, incoming)
                if not merged.empty:
                    _atomic_write_parquet(merged, pq_path)
                daily = merged.groupby("date")["rate"].sum() if not merged.empty else pd.Series(dtype=float)
                manifest["contracts"][inst_id] = {
                    "records": int(len(merged)),
                    "days": int(len(daily)),
                    "first_date": str(daily.index[0].date()) if not daily.empty else None,
                    "last_date": str(daily.index[-1].date()) if not daily.empty else None,
                    "mean_daily_bps": round(float(daily.mean() * 10000.0), 3) if not daily.empty else 0.0,
                    "annualized_pct": round(float(daily.mean() * 365.25 * 100.0), 2) if not daily.empty else 0.0,
                    "pct_positive_days": round(float((daily > 0).mean() * 100.0), 1) if not daily.empty else 0.0,
                    "sha256": hashlib.sha256(pq_path.read_bytes()).hexdigest()[:16] if pq_path.exists() else "",
                }
            except Exception as exc:
                manifest["errors"][inst_id] = f"{type(exc).__name__}: {exc}"
    finally:
        if session is not None:
            session.close()

    manifest_path = target_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def get_funding_archive_status(data_dir: str | Path) -> dict[str, Any]:
    """Read-only status summary of `<data_dir>/okx_funding/manifest.json`."""
    fdir = Path(data_dir) / "okx_funding"
    mpath = fdir / "manifest.json"
    if not mpath.exists():
        return {
            "initialized": False,
            "archived_at_utc": None,
            "contract_count": 0,
            "archived_contracts": 0,
            "error_count": 0,
            "earliest_date": None,
            "latest_date": None,
        }
    try:
        m = json.loads(mpath.read_text(encoding="utf-8"))
        contracts = m.get("contracts") or {}
        first_dates = [v["first_date"] for v in contracts.values() if v.get("first_date")]
        last_dates = [v["last_date"] for v in contracts.values() if v.get("last_date")]
        return {
            "initialized": True,
            "archived_at_utc": m.get("archived_at_utc"),
            "contract_count": int(m.get("contract_count") or len(contracts)),
            "archived_contracts": len(contracts),
            "error_count": len(m.get("errors") or {}),
            "earliest_date": min(first_dates) if first_dates else None,
            "latest_date": max(last_dates) if last_dates else None,
        }
    except Exception as exc:
        return {
            "initialized": False,
            "error": str(exc),
            "contract_count": 0,
            "archived_contracts": 0,
        }


def compute_position_accrued_funding(
    *,
    data_dir: str | Path,
    market: Market,
    symbol: str,
    direction: Direction | str,
    notional_ccy: float,
    opened_at_iso: str | None,
    closed_at_iso: str | None = None,
    fallback_rate_8h: float = 0.0001,
) -> dict[str, Any]:
    """Calculate signed accrued funding cost (>0 means paid, <0 means received) for an OKX SWAP position."""
    if not is_okx_swap_market(market) or notional_ccy <= 0 or not opened_at_iso:
        return {"accrued_funding_ccy": 0.0, "settlements_count": 0, "source": "NOT_APPLICABLE"}

    try:
        t0 = pd.Timestamp(opened_at_iso)
        t0_utc = t0.tz_convert("UTC") if t0.tzinfo else t0.tz_localize("UTC")
        t1 = pd.Timestamp(closed_at_iso) if closed_at_iso else pd.Timestamp(datetime.now(timezone.utc))
        t1_utc = t1.tz_convert("UTC") if t1.tzinfo else t1.tz_localize("UTC")
    except Exception:
        return {"accrued_funding_ccy": 0.0, "settlements_count": 0, "source": "INVALID_TIMESTAMP"}

    if t1_utc <= t0_utc:
        return {"accrued_funding_ccy": 0.0, "settlements_count": 0, "source": "ZERO_DURATION"}

    dir_val = direction.value if isinstance(direction, Direction) else str(direction).upper()
    sign = 1.0 if dir_val == "LONG" else -1.0
    inst_id = f"{symbol.strip().upper().split('/')[0].replace('-USDT-SWAP', '')}-USDT-SWAP"
    pq_path = Path(data_dir) / "okx_funding" / f"{inst_id}.parquet"

    if pq_path.exists():
        try:
            df = pd.read_parquet(pq_path)
            if not df.empty and "funding_time_ms" in df.columns:
                t0_ms = int(t0_utc.timestamp() * 1000)
                t1_ms = int(t1_utc.timestamp() * 1000)
                sub = df.loc[(df["funding_time_ms"] > t0_ms) & (df["funding_time_ms"] <= t1_ms)]
                net_rate = float(sub["rate"].sum()) * sign
                return {
                    "accrued_funding_ccy": round(notional_ccy * net_rate, 4),
                    "settlements_count": int(len(sub)),
                    "net_rate_bps": round(net_rate * 10000.0, 2),
                    "source": "OKX_ARCHIVED_REAL",
                }
        except Exception:
            pass

    # Fallback estimate when archive file is not yet populated for that contract
    periods_8h = max(0.0, (t1_utc - t0_utc).total_seconds() / (8.0 * 3600.0))
    est_rate = periods_8h * fallback_rate_8h * sign
    return {
        "accrued_funding_ccy": round(notional_ccy * est_rate, 4),
        "settlements_count": int(periods_8h),
        "net_rate_bps": round(est_rate * 10000.0, 2),
        "source": "ESTIMATED_PROXY",
    }
