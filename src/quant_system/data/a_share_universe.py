"""Full A-Share Dynamic Universe Screener & Incremental Daily History Engine.

Architecture:
1. Batch-fetch all ~5,500 A-share snapshots from Sina (`hs_a`, ~15s) with name, OHLCV, float market cap, and turnover.
2. Apply strict garbage-stock exclusions (ST/*ST/退市, BSE, suspended, float market cap < 30亿, daily amount < 5000万).
3. Maintain local Parquet daily bars in `data_store/a_share/1d/`:
   - Post-close incremental append (~10-15s): if existing history is fresh and `prev_close` matches last stored close
     within 0.5% (no ex-dividend/split), append today's bar directly from Sina snapshot with zero extra HTTP calls.
   - Resumable concurrent backfill / corporate-action refresh: fetch `qfq` forward-adjusted daily OHLCV from Tencent
     `web.ifzq.gtimg.cn/appstock/app/fqkline/get` (~0.2s/stock across worker pool).
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from quant_system.core.config import AppConfig, UniverseConfig
from quant_system.core.models import Market, Timeframe
from quant_system.data.providers.base import normalize_ohlcv
from quant_system.data.store import DataWarehouse

logger = logging.getLogger(__name__)

SINA_COUNT_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeStockCount"
SINA_LIST_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Referer": "https://finance.sina.com.cn/",
}

_SYNC_LOCK = threading.Lock()
_SYNC_STATE: dict[str, Any] = {
    "running": False,
    "phase": "IDLE",
    "started_at": None,
    "completed_at": None,
    "total_raw": 0,
    "eligible_count": 0,
    "synced_count": 0,
    "backfill_total": 0,
    "backfill_done": 0,
    "incremental_appended": 0,
    "qfq_refreshed": 0,
    "failed_count": 0,
    "error": "",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sina_symbol_to_canonical(sina_sym: str) -> str:
    """Convert 'sh600519' -> '600519.SH', 'sz000001' -> '000001.SZ', 'bj920000' -> '920000.BJ'."""
    s = str(sina_sym or "").strip().lower()
    if len(s) >= 8 and s[:2] in {"sh", "sz", "bj"}:
        return f"{s[2:]}.{s[:2].upper()}"
    return s.upper()


def _canonical_to_tx_symbol(symbol: str) -> str:
    """Convert '600519.SH' -> 'sh600519'."""
    if "." in symbol:
        code, exch = symbol.split(".", 1)
        return f"{exch.strip().lower()}{code.strip()}"
    code = symbol.strip()
    exch = "sh" if code.startswith(("5", "6", "9")) else "sz"
    return f"{exch}{code}"


def _safe_float(val: Any) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _atomic_write_parquet(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        df.to_parquet(tmp, index=False)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def fetch_sina_full_snapshot(page_size: int = 80, max_workers: int = 4, timeout: float = 12.0) -> pd.DataFrame:
    """Fetch all A-share market snapshot rows from Sina (`hs_a`)."""
    session = requests.Session()
    session.headers.update(_HEADERS)

    cnt_resp = session.get(SINA_COUNT_URL, params={"node": "hs_a"}, timeout=timeout)
    cnt_resp.raise_for_status()
    total_count = int(str(cnt_resp.text).strip().strip('"'))
    if total_count <= 0:
        raise RuntimeError(f"Sina returned invalid A-share stock count: {cnt_resp.text}")

    total_pages = math.ceil(total_count / page_size)

    def _fetch_page(page: int) -> list[dict[str, Any]]:
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                resp = session.get(
                    SINA_LIST_URL,
                    params={
                        "page": str(page),
                        "num": str(page_size),
                        "sort": "symbol",
                        "asc": "1",
                        "node": "hs_a",
                    },
                    timeout=timeout,
                )
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, list):
                    return data
                return []
            except Exception as exc:
                last_exc = exc
                time.sleep(0.35 * (attempt + 1))
        logger.warning("Sina snapshot page %d/%d failed after retries: %s", page, total_pages, last_exc)
        return []

    rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_fetch_page, p) for p in range(1, total_pages + 1)]
        for fut in as_completed(futures):
            rows.extend(fut.result())

    if not rows:
        raise RuntimeError("Sina full A-share snapshot returned 0 rows")

    # Determine China local trade date (CST = UTC+8)
    now_cst = pd.Timestamp.now(tz="Asia/Shanghai")
    # If fetched on weekend or before 09:30, trade date falls back cleanly when Tencent/bar confirms
    trade_date_str = now_cst.strftime("%Y-%m-%d")

    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in rows:
        raw_sym = str(r.get("symbol") or "").strip().lower()
        sym = _sina_symbol_to_canonical(raw_sym)
        if not sym or sym in seen:
            continue
        seen.add(sym)
        parsed.append(
            {
                "symbol": sym,
                "code": str(r.get("code") or sym.split(".")[0]).strip(),
                "name": str(r.get("name") or "").strip(),
                "exchange": raw_sym[:2].upper() if len(raw_sym) >= 2 else "",
                "open": _safe_float(r.get("open")),
                "high": _safe_float(r.get("high")),
                "low": _safe_float(r.get("low")),
                "close": _safe_float(r.get("trade")),
                "prev_close": _safe_float(r.get("settlement")),
                "volume": _safe_float(r.get("volume")),
                "amount": _safe_float(r.get("amount")),
                "mktcap_yi": round(_safe_float(r.get("mktcap")) / 10000.0, 2),
                "float_mktcap_yi": round(_safe_float(r.get("nmc")) / 10000.0, 2),
                "change_pct": round(_safe_float(r.get("changepercent")), 2),
                "turnover_pct": round(_safe_float(r.get("turnoverratio")), 3),
                "pe": round(_safe_float(r.get("per")), 2),
                "pb": round(_safe_float(r.get("pb")), 2),
                "ticktime": str(r.get("ticktime") or ""),
                "trade_date": trade_date_str,
            }
        )
    df = pd.DataFrame(parsed).sort_values("symbol").reset_index(drop=True)
    return df


def filter_a_share_universe(
    raw_df: pd.DataFrame,
    u_cfg: UniverseConfig,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Apply garbage-stock and liquidity exclusions aligned with user's '绝不染指垃圾股' discipline."""
    if raw_df is None or raw_df.empty:
        return pd.DataFrame(), {"total_raw": 0, "eligible": 0}

    df = raw_df.copy()
    stats: dict[str, int] = {"total_raw": len(df)}

    if u_cfg.exclude_bse:
        bse_mask = df["symbol"].str.endswith(".BJ") | df["exchange"].eq("BJ") | df["code"].str.startswith(("4", "8", "9"))
        stats["excluded_bse"] = int(bse_mask.sum())
        df = df.loc[~bse_mask]
    else:
        stats["excluded_bse"] = 0

    if u_cfg.exclude_st:
        name_u = df["name"].astype(str).str.upper()
        st_mask = name_u.str.contains("ST", na=False) | name_u.str.contains("退", na=False) | name_u.str.contains("PT", na=False)
        stats["excluded_st_delist"] = int(st_mask.sum())
        df = df.loc[~st_mask]
    else:
        stats["excluded_st_delist"] = 0

    susp_mask = (df["close"] <= 0) | (df["open"] <= 0) | (df["volume"] <= 0)
    stats["excluded_suspended"] = int(susp_mask.sum())
    df = df.loc[~susp_mask]

    if u_cfg.min_float_mktcap_yi > 0:
        cap_mask = df["float_mktcap_yi"] < u_cfg.min_float_mktcap_yi
        stats["excluded_low_mktcap"] = int(cap_mask.sum())
        df = df.loc[~cap_mask]
    else:
        stats["excluded_low_mktcap"] = 0

    if u_cfg.min_daily_amount_wan > 0:
        min_amt_cny = u_cfg.min_daily_amount_wan * 10000.0
        amt_mask = df["amount"] < min_amt_cny
        stats["excluded_low_liquidity"] = int(amt_mask.sum())
        df = df.loc[~amt_mask]
    else:
        stats["excluded_low_liquidity"] = 0

    df = df.sort_values("float_mktcap_yi", ascending=False).reset_index(drop=True)
    stats["eligible"] = len(df)
    return df, stats


def fetch_tencent_fqkline(symbol: str, bars: int = 360, timeout: float = 10.0) -> pd.DataFrame:
    """Fetch forward-adjusted (`qfq`) daily OHLCV directly from Tencent fqkline API.

    Tencent bar layout: `[date, open, close, high, low, volume_lots, ...]`.
    Volume is converted from lots (手) to shares (×100) to match AkShare/Sina conventions.
    """
    tx_sym = _canonical_to_tx_symbol(symbol)
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            resp = requests.get(
                TENCENT_KLINE_URL,
                params={"param": f"{tx_sym},day,,,{max(bars, 160)},qfq"},
                headers={"User-Agent": _HEADERS["User-Agent"]},
                timeout=timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
            node = (payload.get("data") or {}).get(tx_sym) or {}
            raw_bars = node.get("qfqday") or node.get("day") or []
            if not raw_bars:
                return normalize_ohlcv(pd.DataFrame())
            records = []
            for row in raw_bars:
                if not isinstance(row, list) or len(row) < 6:
                    continue
                d_str = str(row[0])
                o_px = _safe_float(row[1])
                c_px = _safe_float(row[2])
                h_px = _safe_float(row[3])
                l_px = _safe_float(row[4])
                vol_shares = _safe_float(row[5]) * 100.0
                if o_px <= 0 or c_px <= 0 or h_px <= 0 or l_px <= 0:
                    continue
                records.append(
                    {
                        "date": d_str,
                        "open": o_px,
                        "high": h_px,
                        "low": l_px,
                        "close": c_px,
                        "volume": vol_shares,
                        "amount": vol_shares * c_px,
                    }
                )
            return normalize_ohlcv(pd.DataFrame(records))
        except Exception as exc:
            last_exc = exc
            time.sleep(0.3 * (attempt + 1))
    logger.debug("Tencent fqkline failed for %s: %s", symbol, last_exc)
    return normalize_ohlcv(pd.DataFrame())


class AShareUniverseManager:
    """Manages the dynamic full A-share candidate pool, local metadata, and incremental daily history."""

    def __init__(self, config: AppConfig, warehouse: DataWarehouse) -> None:
        self.config = config
        self.warehouse = warehouse
        self.base_dir = Path(config.system.data_dir) / "a_share"
        self.universe_path = self.base_dir / "universe.parquet"
        self.meta_path = self.base_dir / "universe_meta.json"

    @property
    def u_cfg(self) -> UniverseConfig:
        return self.config.markets[Market.A_SHARE].universe

    def load_universe_df(self) -> pd.DataFrame:
        if not self.universe_path.exists():
            return pd.DataFrame()
        try:
            return pd.read_parquet(self.universe_path)
        except Exception as exc:
            logger.warning("Failed reading A-share universe parquet: %s", exc)
            return pd.DataFrame()

    def load_eligible_symbols(self) -> list[str]:
        if not self.u_cfg.dynamic_full_market:
            return []
        df = self.load_universe_df()
        if df.empty or "symbol" not in df.columns:
            return []
        return [str(s) for s in df["symbol"].dropna().tolist()]

    def load_symbol_names(self) -> dict[str, str]:
        df = self.load_universe_df()
        if df.empty or "symbol" not in df.columns or "name" not in df.columns:
            return {}
        return {str(r["symbol"]): str(r["name"]) for _, r in df[["symbol", "name"]].iterrows()}

    def count_synced_files(self, eligible_symbols: list[str] | None = None) -> int:
        syms = eligible_symbols if eligible_symbols is not None else self.load_eligible_symbols()
        if not syms:
            return 0
        d1_dir = self.base_dir / "1d"
        if not d1_dir.exists():
            return 0
        existing = {p.name for p in d1_dir.glob("*.parquet")}
        return sum(1 for s in syms if (s.replace(".", "_").replace("/", "_") + ".parquet") in existing)

    def get_status(self) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        if self.meta_path.exists():
            try:
                meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        eligible_syms = self.load_eligible_symbols()
        synced_now = self.count_synced_files(eligible_syms) if not _SYNC_STATE["running"] else _SYNC_STATE["synced_count"]
        return {
            "enabled": self.u_cfg.dynamic_full_market,
            "running": bool(_SYNC_STATE["running"]),
            "phase": _SYNC_STATE["phase"] if _SYNC_STATE["running"] else meta.get("phase", "READY" if eligible_syms else "NOT_INITIALIZED"),
            "updated_at": meta.get("updated_at"),
            "trade_date": meta.get("trade_date"),
            "total_raw": int(_SYNC_STATE["total_raw"] if _SYNC_STATE["running"] else meta.get("total_raw", 0)),
            "eligible_count": int(_SYNC_STATE["eligible_count"] if _SYNC_STATE["running"] else (len(eligible_syms) or meta.get("eligible_count", 0))),
            "synced_count": int(synced_now),
            "backfill_total": int(_SYNC_STATE["backfill_total"] if _SYNC_STATE["running"] else meta.get("backfill_total", 0)),
            "backfill_done": int(_SYNC_STATE["backfill_done"] if _SYNC_STATE["running"] else meta.get("backfill_done", 0)),
            "incremental_appended": int(_SYNC_STATE["incremental_appended"] if _SYNC_STATE["running"] else meta.get("incremental_appended", 0)),
            "qfq_refreshed": int(_SYNC_STATE["qfq_refreshed"] if _SYNC_STATE["running"] else meta.get("qfq_refreshed", 0)),
            "failed_count": int(_SYNC_STATE["failed_count"] if _SYNC_STATE["running"] else meta.get("failed_count", 0)),
            "filter_stats": meta.get("filter_stats", {}),
            "rules": {
                "exclude_st": self.u_cfg.exclude_st,
                "exclude_bse": self.u_cfg.exclude_bse,
                "min_float_mktcap_yi": self.u_cfg.min_float_mktcap_yi,
                "min_daily_amount_wan": self.u_cfg.min_daily_amount_wan,
                "history_bars": self.u_cfg.history_bars,
            },
            "error": _SYNC_STATE["error"] or meta.get("error", ""),
        }

    def _save_meta(self, extra: dict[str, Any] | None = None) -> None:
        payload = {
            "updated_at": _utc_now_iso(),
            "phase": _SYNC_STATE["phase"],
            "total_raw": _SYNC_STATE["total_raw"],
            "eligible_count": _SYNC_STATE["eligible_count"],
            "synced_count": _SYNC_STATE["synced_count"],
            "backfill_total": _SYNC_STATE["backfill_total"],
            "backfill_done": _SYNC_STATE["backfill_done"],
            "incremental_appended": _SYNC_STATE["incremental_appended"],
            "qfq_refreshed": _SYNC_STATE["qfq_refreshed"],
            "failed_count": _SYNC_STATE["failed_count"],
            "error": _SYNC_STATE["error"],
        }
        if extra:
            payload.update(extra)
        _atomic_write_json(self.meta_path, payload)

    def refresh_and_sync(
        self,
        *,
        force_full_history: bool = False,
        max_workers: int = 10,
        snapshot_fetcher=None,
        kline_fetcher=None,
    ) -> dict[str, Any]:
        """Run full-market Sina snapshot, filter garbage stocks, append fresh bars, and backfill missing history."""
        if not _SYNC_LOCK.acquire(blocking=False):
            return {"status": "ALREADY_RUNNING", **self.get_status()}

        snap_fn = snapshot_fetcher or fetch_sina_full_snapshot
        kline_fn = kline_fetcher or fetch_tencent_fqkline
        filter_stats: dict[str, int] = {}
        trade_date: str | None = None

        try:
            _SYNC_STATE.update(
                {
                    "running": True,
                    "phase": "FETCHING_SNAPSHOT",
                    "started_at": _utc_now_iso(),
                    "completed_at": None,
                    "total_raw": 0,
                    "eligible_count": 0,
                    "synced_count": 0,
                    "backfill_total": 0,
                    "backfill_done": 0,
                    "incremental_appended": 0,
                    "qfq_refreshed": 0,
                    "failed_count": 0,
                    "error": "",
                }
            )
            raw_df = snap_fn()
            eligible_df, filter_stats = filter_a_share_universe(raw_df, self.u_cfg)
            if not eligible_df.empty and "trade_date" in eligible_df.columns:
                trade_date = str(eligible_df["trade_date"].iloc[0])

            _atomic_write_parquet(self.universe_path, eligible_df)
            _SYNC_STATE["total_raw"] = int(filter_stats.get("total_raw", 0))
            _SYNC_STATE["eligible_count"] = len(eligible_df)
            _SYNC_STATE["phase"] = "CLASSIFYING_INCREMENTAL"
            self._save_meta({"filter_stats": filter_stats, "trade_date": trade_date})

            # Determine authoritative latest trading date from A-share benchmark via Tencent
            ref_trade_ts: pd.Timestamp | None = None
            try:
                bench_df = kline_fn(self.config.markets[Market.A_SHARE].benchmark, bars=5)
                if not bench_df.empty:
                    ref_trade_ts = pd.Timestamp(bench_df.index[-1]).normalize()
                    trade_date = ref_trade_ts.strftime("%Y-%m-%d")
            except Exception:
                ref_trade_ts = pd.Timestamp(trade_date).normalize() if trade_date else None

            backfill_queue: list[str] = []
            already_ready = 0
            appended = 0
            qfq_refresh_cnt = 0

            for _, row in eligible_df.iterrows():
                sym = str(row["symbol"])
                p = self.warehouse._parquet_path(Market.A_SHARE, sym, Timeframe.D1)
                if force_full_history or not p.exists():
                    backfill_queue.append(sym)
                    continue
                try:
                    existing = pd.read_parquet(p)
                except Exception:
                    backfill_queue.append(sym)
                    continue

                if existing.empty or len(existing) < 120:
                    backfill_queue.append(sym)
                    continue

                last_ts = pd.Timestamp(existing.index[-1]).normalize()
                last_close = float(existing["close"].iloc[-1])
                snap_prev = float(row["prev_close"])
                snap_close = float(row["close"])
                snap_open = float(row["open"])
                snap_high = float(row["high"])
                snap_low = float(row["low"])
                snap_vol = float(row["volume"])
                snap_amt = float(row["amount"])

                if ref_trade_ts is None:
                    already_ready += 1
                    continue

                gap_days = (ref_trade_ts - last_ts).days
                # Already up to date on today's trading bar
                if gap_days <= 0:
                    # Still verify no ex-dividend discontinuity if today is trading day
                    if snap_prev > 0 and len(existing) >= 2:
                        prev_stored = float(existing["close"].iloc[-2])
                        if prev_stored > 0 and abs(snap_prev - prev_stored) / prev_stored > 0.008:
                            qfq_refresh_cnt += 1
                            backfill_queue.append(sym)
                            continue
                    already_ready += 1
                    continue

                # Check if clean single-day incremental append is valid (no ex-dividend/split & small calendar gap)
                no_corp_action = (
                    snap_prev > 0
                    and last_close > 0
                    and abs(snap_prev - last_close) / last_close <= 0.006
                )
                if gap_days <= 5 and no_corp_action and snap_close > 0 and snap_open > 0:
                    new_row = pd.DataFrame(
                        [
                            {
                                "open": snap_open,
                                "high": max(snap_high, snap_open, snap_close),
                                "low": min(snap_low, snap_open, snap_close),
                                "close": snap_close,
                                "volume": snap_vol,
                                "turnover": snap_amt,
                                "bar_source": "sina:snapshot" if snapshot_fetcher is None else "custom:snapshot",
                            }
                        ],
                        index=pd.DatetimeIndex([ref_trade_ts], name="timestamp"),
                    )
                    merged = pd.concat([existing, new_row])
                    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
                    self.warehouse.save_ohlcv(Market.A_SHARE, sym, merged, Timeframe.D1)
                    appended += 1
                    already_ready += 1
                else:
                    if not no_corp_action and gap_days <= 5:
                        qfq_refresh_cnt += 1
                    backfill_queue.append(sym)

            _SYNC_STATE["synced_count"] = already_ready
            _SYNC_STATE["incremental_appended"] = appended
            _SYNC_STATE["qfq_refreshed"] = qfq_refresh_cnt
            _SYNC_STATE["backfill_total"] = len(backfill_queue)
            _SYNC_STATE["phase"] = "BACKFILLING_HISTORY" if backfill_queue else "READY"
            self._save_meta({"filter_stats": filter_stats, "trade_date": trade_date})

            if backfill_queue:
                bars_req = max(int(self.u_cfg.history_bars), 200)

                def _fetch_and_save(sym: str) -> bool:
                    df = kline_fn(sym, bars=bars_req)
                    if df is None or df.empty:
                        return False
                    if "bar_source" not in df:
                        df = df.assign(bar_source="tencent:history" if kline_fetcher is None else "custom:history")
                    self.warehouse.save_ohlcv(Market.A_SHARE, sym, df, Timeframe.D1)
                    return True

                done_cnt = 0
                ok_cnt = 0
                fail_cnt = 0
                with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
                    fut_map = {pool.submit(_fetch_and_save, s): s for s in backfill_queue}
                    for fut in as_completed(fut_map):
                        done_cnt += 1
                        try:
                            if fut.result():
                                ok_cnt += 1
                            else:
                                fail_cnt += 1
                        except Exception:
                            fail_cnt += 1
                        _SYNC_STATE["backfill_done"] = done_cnt
                        _SYNC_STATE["synced_count"] = already_ready + ok_cnt
                        _SYNC_STATE["failed_count"] = fail_cnt
                        if done_cnt % 100 == 0 or done_cnt == len(backfill_queue):
                            self._save_meta({"filter_stats": filter_stats, "trade_date": trade_date})

            _SYNC_STATE["phase"] = "READY"
            _SYNC_STATE["completed_at"] = _utc_now_iso()
            self._save_meta({"filter_stats": filter_stats, "trade_date": trade_date})
            logger.info(
                "A-share full universe sync complete: raw=%d eligible=%d synced=%d appended=%d backfill=%d failed=%d",
                _SYNC_STATE["total_raw"],
                _SYNC_STATE["eligible_count"],
                _SYNC_STATE["synced_count"],
                _SYNC_STATE["incremental_appended"],
                _SYNC_STATE["backfill_total"],
                _SYNC_STATE["failed_count"],
            )
            return {"status": "COMPLETED", **self.get_status()}
        except Exception as exc:
            _SYNC_STATE["phase"] = "ERROR"
            _SYNC_STATE["error"] = str(exc)
            self._save_meta({"filter_stats": filter_stats, "trade_date": trade_date})
            logger.error("A-share full universe sync failed: %s", exc)
            return {"status": "FAILED", "error": str(exc), **self.get_status()}
        finally:
            _SYNC_STATE["running"] = False
            _SYNC_LOCK.release()

    def start_background_sync(self, *, force_full_history: bool = False, max_workers: int = 10) -> dict[str, Any]:
        """Launch non-blocking background thread to refresh & sync the full A-share pool."""
        if _SYNC_STATE["running"]:
            return {"status": "ALREADY_RUNNING", **self.get_status()}
        t = threading.Thread(
            target=self.refresh_and_sync,
            kwargs={"force_full_history": force_full_history, "max_workers": max_workers},
            name="a-share-universe-sync",
            daemon=True,
        )
        t.start()
        return {"status": "STARTED", **self.get_status()}
