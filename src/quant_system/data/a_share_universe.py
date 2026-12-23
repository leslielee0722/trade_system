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

import csv
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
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
from quant_system.core.industry_map import resolve_symbol_industry
from quant_system.core.models import Market, Timeframe
from quant_system.data.providers.base import normalize_ohlcv
from quant_system.data.store import DataWarehouse

logger = logging.getLogger(__name__)

SINA_COUNT_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeStockCount"
SINA_LIST_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
SINA_HQ_BATCH_URL = "https://hq.sinajs.cn/list="
TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
_HQ_DATE_TIME_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2}),(\d{2}:\d{2}:\d{2})\b")
_ISO_DATE_PREFIX_RE = re.compile(r"^(20\d{2}-\d{2}-\d{2})")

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


def _extract_row_explicit_trade_date(row: dict[str, Any]) -> tuple[str, str]:
    """Extract explicit YYYY-MM-DD and timestamp from a raw snapshot row if provided by upstream."""
    for field in ("trade_date", "hq_date", "date"):
        raw_v = str(row.get(field) or "").strip()
        m = _ISO_DATE_PREFIX_RE.match(raw_v)
        if m:
            return m.group(1), raw_v
    raw_tt = str(row.get("ticktime") or "").strip()
    m_tt = _ISO_DATE_PREFIX_RE.match(raw_tt)
    if m_tt:
        return m_tt.group(1), raw_tt
    raw_ts = row.get("f124") or row.get("trade_ts")
    if raw_ts is not None:
        try:
            ts_int = int(float(raw_ts))
            if ts_int > 946684800:
                dt_cst = pd.Timestamp(ts_int, unit="s", tz="UTC").tz_convert("Asia/Shanghai")
                return dt_cst.strftime("%Y-%m-%d"), dt_cst.strftime("%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            pass
    return "", raw_tt


def _probe_sina_provider_trade_dates(
    session: requests.Session,
    raw_sina_symbols: list[str],
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Probe Sina `hq.sinajs.cn/list=...` across sampled active symbols to obtain authentic provider trade dates.

    Never fabricates `datetime.now()` when upstream omits YYYY-MM-DD.
    """
    candidates = [s for s in dict.fromkeys(raw_sina_symbols) if s.startswith(("sh", "sz", "bj"))]
    if not candidates:
        return {
            "probed": False,
            "dates": [],
            "samples": [],
            "error": "NO_ACTIVE_SYMBOLS_TO_PROBE",
        }
    step = max(1, len(candidates) // 20)
    sampled = candidates[::step][:24]
    if candidates[-1] not in sampled:
        sampled.append(candidates[-1])
    if "sh000300" not in sampled:
        sampled.insert(0, "sh000300")
    url = f"{SINA_HQ_BATCH_URL}{','.join(sampled)}"
    try:
        resp = session.get(url, headers={**_HEADERS, "Referer": "https://finance.sina.com.cn"}, timeout=timeout)
        resp.raise_for_status()
        text = resp.text
    except Exception as exc:
        return {
            "probed": True,
            "dates": [],
            "samples": [],
            "error": f"HQ_BATCH_PROBE_FAILED:{type(exc).__name__}",
        }

    found_dates: set[str] = set()
    samples: list[dict[str, str]] = []
    for line in text.splitlines():
        line_s = line.strip()
        if not line_s:
            continue
        m_dt = _HQ_DATE_TIME_RE.search(line_s)
        if not m_dt:
            continue
        sym_part = line_s.split("=", 1)[0].replace("var hq_str_", "").strip()
        d_str, t_str = m_dt.group(1), m_dt.group(2)
        if sym_part != "sh000300":
            found_dates.add(d_str)
        samples.append({"symbol": _sina_symbol_to_canonical(sym_part), "trade_date": d_str, "trade_time": t_str})

    if not found_dates:
        return {
            "probed": True,
            "dates": [],
            "samples": samples[:10],
            "error": "HQ_BATCH_NO_PARSEABLE_DATE",
        }
    return {
        "probed": True,
        "dates": sorted(found_dates),
        "samples": samples[:10],
        "error": "",
    }


def fetch_sina_full_snapshot(
    page_size: int = 80,
    max_workers: int = 4,
    timeout: float = 12.0,
    *,
    session: requests.Session | None = None,
    max_page_attempts: int = 3,
    retry_sleep_base: float = 0.35,
) -> pd.DataFrame:
    """Fetch all A-share market snapshot rows from Sina (`hs_a`) with F25 pagination & F26 provider-date audit."""
    sess = session if session is not None else requests.Session()
    if hasattr(sess, "headers") and isinstance(sess.headers, dict):
        for hk, hv in _HEADERS.items():
            sess.headers.setdefault(hk, hv)

    cnt_resp = sess.get(SINA_COUNT_URL, params={"node": "hs_a"}, timeout=timeout)
    cnt_resp.raise_for_status()
    total_count = int(str(cnt_resp.text).strip().strip('"'))
    if total_count <= 0:
        raise RuntimeError(f"Sina returned invalid A-share stock count: {cnt_resp.text}")

    total_pages = math.ceil(total_count / page_size)

    def _fetch_page(page: int) -> dict[str, Any]:
        last_exc: Exception | None = None
        attempts_used = 0
        for attempt in range(max(1, int(max_page_attempts))):
            attempts_used = attempt + 1
            try:
                resp = sess.get(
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
                if not isinstance(data, list):
                    return {
                        "page": page,
                        "status": "INVALID_PAYLOAD",
                        "attempts": attempts_used,
                        "rows": [],
                        "error": f"non_list_payload:{type(data).__name__}",
                    }
                if len(data) == 0:
                    return {
                        "page": page,
                        "status": "EMPTY",
                        "attempts": attempts_used,
                        "rows": [],
                        "error": "empty_page",
                    }
                return {
                    "page": page,
                    "status": "OK",
                    "attempts": attempts_used,
                    "rows": data,
                    "error": "",
                }
            except Exception as exc:
                last_exc = exc
                if retry_sleep_base > 0 and attempt + 1 < max(1, int(max_page_attempts)):
                    time.sleep(retry_sleep_base * (attempt + 1))
        err_msg = f"{type(last_exc).__name__}: {last_exc}" if last_exc is not None else "exhausted"
        logger.warning("Sina snapshot page %d/%d failed after %d retries: %s", page, total_pages, attempts_used, err_msg)
        return {
            "page": page,
            "status": "FAILED",
            "attempts": attempts_used,
            "rows": [],
            "error": err_msg,
        }

    page_outcomes: dict[int, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        fut_to_page = {pool.submit(_fetch_page, p): p for p in range(1, total_pages + 1)}
        for fut in as_completed(fut_to_page):
            p_num = fut_to_page[fut]
            page_outcomes[p_num] = fut.result()

    rows: list[dict[str, Any]] = []
    per_page_results: list[dict[str, Any]] = []
    failed_pages: list[int] = []
    duplicate_pages: list[int] = []
    seen_page_syms: set[str] = set()

    for p_num in range(1, total_pages + 1):
        p_out = page_outcomes[p_num]
        p_rows = p_out["rows"]
        p_status = str(p_out["status"])
        p_syms = [
            _sina_symbol_to_canonical(str(r.get("symbol") or "").strip().lower())
            for r in p_rows
            if str(r.get("symbol") or "").strip()
        ]
        p_sym_set = set(p_syms)
        if p_status != "OK" or not p_rows:
            failed_pages.append(p_num)
        elif p_sym_set and p_sym_set.issubset(seen_page_syms):
            p_status = "DUPLICATE_PAGE"
            duplicate_pages.append(p_num)
        else:
            seen_page_syms.update(p_sym_set)
        rows.extend(p_rows)
        per_page_results.append(
            {
                "page": p_num,
                "status": p_status,
                "attempts": int(p_out["attempts"]),
                "row_count": len(p_rows),
                "unique_in_page": len(p_sym_set),
                "first_symbol": p_syms[0] if p_syms else "",
                "last_symbol": p_syms[-1] if p_syms else "",
                "error": str(p_out["error"] or ""),
            }
        )

    # F26: Extract authentic provider trade dates (never fabricate datetime.now()!)
    row_explicit_dates: list[str] = []
    active_raw_syms: list[str] = []
    for r in rows:
        raw_sym = str(r.get("symbol") or "").strip().lower()
        d_exp, _ = _extract_row_explicit_trade_date(r)
        row_explicit_dates.append(d_exp)
        if (_safe_float(r.get("amount")) > 0 or _safe_float(r.get("volume")) > 0) and raw_sym:
            active_raw_syms.append(raw_sym)

    explicit_non_empty = [d for d in row_explicit_dates if d]
    probe_meta: dict[str, Any] = {"probed": False, "dates": [], "samples": [], "error": ""}
    inferred_date = ""
    date_source = "none"
    date_verified = False
    date_error = ""

    if rows and len(explicit_non_empty) == len(rows):
        uniq_exp = sorted(set(explicit_non_empty))
        date_source = "row_explicit"
        date_verified = len(uniq_exp) == 1
        if not date_verified:
            date_error = f"CROSS_SECTION_MIXED_DATES:{uniq_exp}"
    elif rows and explicit_non_empty:
        # Partial explicit dates -> mixed/incomplete row timestamps
        date_source = "row_explicit_partial"
        date_verified = False
        date_error = "CROSS_SECTION_PARTIAL_OR_MIXED_DATES"
    elif rows:
        probe_meta = _probe_sina_provider_trade_dates(
            sess,
            active_raw_syms or [str(r.get("symbol") or "").strip().lower() for r in rows],
            timeout=timeout,
        )
        date_source = "sina:hq_batch_probe"
        probed_dates = list(probe_meta.get("dates") or [])
        if len(probed_dates) == 1:
            inferred_date = probed_dates[0]
            date_verified = True
        elif len(probed_dates) > 1:
            date_verified = False
            date_error = f"CROSS_SECTION_MIXED_DATES:{probed_dates}"
        else:
            date_verified = False
            date_error = str(probe_meta.get("error") or "PROVIDER_TRADE_DATE_UNVERIFIABLE")
    else:
        date_error = "EMPTY_CROSS_SECTION"

    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    duplicate_rows = 0
    for idx_r, r in enumerate(rows):
        raw_sym = str(r.get("symbol") or "").strip().lower()
        sym = _sina_symbol_to_canonical(raw_sym)
        if not sym:
            continue
        if sym in seen:
            duplicate_rows += 1
            continue
        seen.add(sym)
        row_dt = row_explicit_dates[idx_r] or inferred_date
        _, row_time_raw = _extract_row_explicit_trade_date(r)
        parsed.append(
            {
                "symbol": sym,
                "code": str(r.get("code") or sym.split(".")[0]).strip(),
                "name": str(r.get("name") or "").strip(),
                "industry": resolve_symbol_industry(
                    Market.A_SHARE,
                    sym,
                    name=str(r.get("name") or "").strip(),
                    raw_industry=str(r.get("industry") or r.get("sector") or ""),
                ),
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
                "ticktime": str(r.get("ticktime") or row_time_raw or ""),
                "provider_trade_time": f"{row_dt} {r.get('ticktime') or ''}".strip() if row_dt else str(r.get("ticktime") or ""),
                "trade_date": row_dt,
            }
        )

    if parsed:
        df = pd.DataFrame(parsed).sort_values("symbol").reset_index(drop=True)
    else:
        df = pd.DataFrame(
            columns=[
                "symbol", "code", "name", "exchange", "open", "high", "low", "close",
                "prev_close", "volume", "amount", "mktcap_yi", "float_mktcap_yi",
                "change_pct", "turnover_pct", "pe", "pb", "ticktime", "provider_trade_time", "trade_date",
            ]
        )

    unique_cnt = len(df)
    raw_cnt = len(rows)
    pagination_complete = (
        len(failed_pages) == 0
        and len(duplicate_pages) == 0
        and raw_cnt >= total_count
        and unique_cnt >= total_count
    )
    provider_dates = sorted({str(d).strip() for d in df["trade_date"].tolist() if str(d).strip()}) if not df.empty else list(probe_meta.get("dates") or [])
    df.attrs["upstream_audit"] = {
        "captured_at_utc": _utc_now_iso(),
        "source": "sina:hs_a",
        "source_total": int(total_count),
        "page_size": int(page_size),
        "expected_pages": int(total_pages),
        "fetched_pages": sum(1 for p in per_page_results if p["status"] == "OK"),
        "failed_pages": failed_pages,
        "duplicate_pages": duplicate_pages,
        "per_page_results": per_page_results,
        "dedup_stats": {
            "raw_rows": int(raw_cnt),
            "unique_symbols": int(unique_cnt),
            "duplicate_rows": int(duplicate_rows),
            "missing_vs_source_total": max(0, int(total_count) - int(unique_cnt)),
        },
        "pagination_complete": bool(pagination_complete),
        "date_source": date_source,
        "date_verified": bool(date_verified),
        "date_error": date_error,
        "provider_trade_dates": provider_dates,
        "provider_time_samples": list(probe_meta.get("samples") or []),
    }
    return df


def validate_cross_section_upstream_integrity(
    raw_df: pd.DataFrame,
    *,
    benchmark_trade_date: str | None,
    target_trade_date: str | None = None,
) -> dict[str, Any]:
    """F25 + F26 gate: validate pagination completeness, deduplication vs source_total, and authentic trade_date."""
    raw_audit = dict((getattr(raw_df, "attrs", {}) or {}).get("upstream_audit") or {})
    has_explicit_audit = bool(raw_audit)
    row_cnt = int(len(raw_df)) if raw_df is not None else 0
    uniq_syms = (
        int(raw_df["symbol"].dropna().astype(str).nunique())
        if raw_df is not None and not raw_df.empty and "symbol" in raw_df.columns
        else 0
    )
    dup_in_df = max(0, row_cnt - uniq_syms)

    source_total = int(raw_audit.get("source_total") if has_explicit_audit else uniq_syms)
    expected_pages = int(raw_audit.get("expected_pages") if has_explicit_audit else (1 if row_cnt > 0 else 0))
    fetched_pages = int(raw_audit.get("fetched_pages") if has_explicit_audit else (1 if row_cnt > 0 else 0))
    failed_pages = [int(x) for x in (raw_audit.get("failed_pages") or [])]
    duplicate_pages = [int(x) for x in (raw_audit.get("duplicate_pages") or [])]
    per_page_results = list(raw_audit.get("per_page_results") or [])
    dedup_stats = dict(
        raw_audit.get("dedup_stats")
        or {
            "raw_rows": row_cnt,
            "unique_symbols": uniq_syms,
            "duplicate_rows": dup_in_df,
            "missing_vs_source_total": max(0, source_total - uniq_syms),
        }
    )

    missing_date_rows = row_cnt
    row_dates: list[str] = []
    provider_time_samples = list(raw_audit.get("provider_time_samples") or [])
    if raw_df is not None and not raw_df.empty and "trade_date" in raw_df.columns:
        cleaned_dates = [str(v or "").strip() for v in raw_df["trade_date"].tolist()]
        valid_dates = [d for d in cleaned_dates if _ISO_DATE_PREFIX_RE.match(d)]
        missing_date_rows = row_cnt - len(valid_dates)
        row_dates = sorted({d[:10] for d in valid_dates})
        if not provider_time_samples:
            sample_df = raw_df.head(5)
            for _, sr in sample_df.iterrows():
                provider_time_samples.append(
                    {
                        "symbol": str(sr.get("symbol") or ""),
                        "trade_date": str(sr.get("trade_date") or ""),
                        "trade_time": str(sr.get("ticktime") or sr.get("provider_trade_time") or ""),
                    }
                )

    provider_dates = sorted(set(row_dates) | {str(d) for d in (raw_audit.get("provider_trade_dates") or []) if str(d)})
    pagination_complete = (
        row_cnt > 0
        and source_total > 0
        and len(failed_pages) == 0
        and len(duplicate_pages) == 0
        and int(dedup_stats.get("raw_rows", 0)) >= source_total
        and int(dedup_stats.get("unique_symbols", 0)) >= source_total
        and uniq_syms == int(dedup_stats.get("unique_symbols", uniq_syms))
    )
    if has_explicit_audit and not bool(raw_audit.get("pagination_complete", True)):
        pagination_complete = False

    cross_section_date = row_dates[0] if (len(row_dates) == 1 and missing_date_rows == 0) else ""
    bench_dt = str(benchmark_trade_date or "").strip()
    tgt_dt = str(target_trade_date or bench_dt or "").strip()

    failure_code = ""
    failure_detail = ""
    date_verified = False

    if row_cnt == 0:
        failure_code = "UPSTREAM_EMPTY_SNAPSHOT"
        failure_detail = f"原始截面为空 (failed_pages={failed_pages}, error={raw_audit.get('date_error') or '0 rows'})"
    elif failed_pages:
        failure_code = "UPSTREAM_MISSING_PAGES"
        failure_detail = f"分页采集缺页或重试耗尽: failed_pages={failed_pages} / expected_pages={expected_pages}"
    elif duplicate_pages:
        failure_code = "UPSTREAM_DUPLICATE_PAGES"
        failure_detail = f"分页采集检测到重复页: duplicate_pages={duplicate_pages}"
    elif not pagination_complete:
        failure_code = "UPSTREAM_COUNT_INCOMPLETE"
        failure_detail = (
            f"采集标的数不完整: unique={uniq_syms}, raw={dedup_stats.get('raw_rows')}, source_total={source_total}"
        )
    elif (has_explicit_audit and not bool(raw_audit.get("date_verified", False))) or missing_date_rows > 0 or not row_dates:
        failure_code = "CROSS_SECTION_DATE_UNVERIFIABLE"
        failure_detail = (
            f"提供方截面交易日期缺失或不可核实 (missing_rows={missing_date_rows}, audit_err={raw_audit.get('date_error') or 'missing_trade_date'})"
        )
    elif len(row_dates) > 1 or len(provider_dates) > 1:
        failure_code = "CROSS_SECTION_MIXED_DATES"
        failure_detail = f"原始截面包含混合交易日期: {provider_dates}"
    elif not bench_dt:
        failure_code = "BENCHMARK_DATE_UNVERIFIABLE"
        failure_detail = f"基准指数最新交易日缺失，禁止直接放行截面日期 {cross_section_date}"
    elif cross_section_date != bench_dt:
        failure_code = "CROSS_SECTION_BENCHMARK_DATE_MISMATCH"
        failure_detail = f"原始截面日期({cross_section_date})与基准行情日期({bench_dt})不一致，禁止用基准日期替代截面日期"
    elif tgt_dt and cross_section_date != tgt_dt:
        failure_code = "CROSS_SECTION_TARGET_DATE_MISMATCH"
        failure_detail = f"原始截面日期({cross_section_date})与目标交易日({tgt_dt})不一致"
    else:
        date_verified = True

    verified = bool(pagination_complete and date_verified and not failure_code)
    return {
        "verified": verified,
        "pagination_complete": bool(pagination_complete),
        "date_verified": bool(date_verified),
        "failure_code": failure_code or "OK",
        "failure_detail": failure_detail or "OK",
        "source": str(raw_audit.get("source") or "custom:snapshot"),
        "date_source": str(raw_audit.get("date_source") or "dataframe:trade_date"),
        "source_total": source_total,
        "expected_pages": expected_pages,
        "fetched_pages": fetched_pages,
        "failed_pages": failed_pages,
        "duplicate_pages": duplicate_pages,
        "per_page_results": per_page_results,
        "dedup_stats": dedup_stats,
        "missing_date_rows": missing_date_rows,
        "provider_trade_dates": provider_dates,
        "provider_time_samples": provider_time_samples,
        "cross_section_trade_date": cross_section_date or None,
        "benchmark_trade_date": bench_dt or None,
        "target_trade_date": tgt_dt or None,
    }


_CN_INDEX_CODES = frozenset({"000300", "000001", "000905", "000016", "000852"})


def normalize_cn_exchange_symbol(symbol: str) -> tuple[str, str | None]:
    """Detect & correct obvious CN exchange suffix mismatches (e.g. 000858.SH -> 000858.SZ).

    Returns `(normalized_symbol, repair_reason_or_None)`.
    """
    s = str(symbol or "").strip().upper()
    if "." not in s:
        return s, None
    c_part, e_part = s.split(".", 1)
    if e_part == "SH" and c_part.startswith(("000", "001", "002", "003", "300", "301")) and c_part not in _CN_INDEX_CODES:
        return f"{c_part}.SZ", "INVALID_CN_EXCHANGE_SUFFIX"
    if e_part == "SZ" and c_part.startswith(("600", "601", "603", "605", "688", "689")):
        return f"{c_part}.SH", "INVALID_CN_EXCHANGE_SUFFIX"
    return s, None


def repair_invalid_cn_symbols_in_place(symbols: list[str]) -> tuple[list[str], dict[str, Any]]:
    """Repair invalid CN exchange suffixes IN PLACE without reloading or swapping any other symbols.

    Preserves the exact original universe order and explicitly records every repair mapping,
    deduplication, and zero unexpected changes.
    """
    orig = list(dict.fromkeys(str(s) for s in symbols))
    orig_set = set(orig)
    repaired_list: list[str] = []
    seen: set[str] = set()
    mappings: list[dict[str, Any]] = []
    removed: list[str] = []
    added: list[str] = []

    for s in orig:
        norm, reason = normalize_cn_exchange_symbol(s)
        if reason is not None and norm != s:
            already_present = norm in orig_set
            mappings.append(
                {
                    "from": s,
                    "to": norm,
                    "reason": reason,
                    "deduplicated": already_present,
                }
            )
            removed.append(s)
            if not already_present:
                added.append(norm)
            if norm not in seen:
                repaired_list.append(norm)
                seen.add(norm)
        else:
            if s not in seen:
                repaired_list.append(s)
                seen.add(s)

    common = sorted(orig_set & set(repaired_list))
    diff = {
        "changed": bool(mappings),
        "change_reason": "IN_PLACE_INVALID_CN_SUFFIX_REPAIR" if mappings else "UNCHANGED",
        "prev_count": len(orig),
        "next_count": len(repaired_list),
        "common_count": len(common),
        "removed_count": len(removed),
        "added_count": len(added),
        "removed_symbols": sorted(removed),
        "added_symbols": sorted(added),
        "repaired_mappings": mappings,
        "unexpected_removals": [],
        "unexpected_additions": [],
        "unexpected_change_count": 0,
        "pool_swap_detected": False,
    }
    return repaired_list, diff


def filter_a_share_universe_detailed(
    raw_df: pd.DataFrame,
    u_cfg: UniverseConfig,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, int]]:
    """Apply garbage-stock and liquidity exclusions and classify EVERY raw symbol with mutually exclusive reasons."""
    if raw_df is None or raw_df.empty:
        empty_dec = pd.DataFrame(
            columns=["symbol", "name", "trade_date", "filter_status", "filter_reason", "close", "volume", "amount", "float_mktcap_yi"]
        )
        return pd.DataFrame(), empty_dec, {"total_raw": 0, "eligible": 0}

    df = raw_df.copy()
    stats: dict[str, int] = {"total_raw": len(df)}

    status = pd.Series("ELIGIBLE", index=df.index, dtype="object")
    reason = pd.Series("通过全部筛选规则", index=df.index, dtype="object")

    if u_cfg.exclude_bse:
        bse_mask = (status == "ELIGIBLE") & (
            df["symbol"].str.endswith(".BJ") | df["exchange"].eq("BJ") | df["code"].str.startswith(("4", "8", "9"))
        )
        stats["excluded_bse"] = int(bse_mask.sum())
        status.loc[bse_mask] = "EXCLUDED_BSE"
        reason.loc[bse_mask] = "北交所标的（exclude_bse=true）"
    else:
        stats["excluded_bse"] = 0

    if u_cfg.exclude_st:
        name_u = df["name"].astype(str).str.upper()
        st_mask = (status == "ELIGIBLE") & (
            name_u.str.contains("ST", na=False) | name_u.str.contains("退", na=False) | name_u.str.contains("PT", na=False)
        )
        stats["excluded_st_delist"] = int(st_mask.sum())
        status.loc[st_mask] = "EXCLUDED_ST_DELIST"
        reason.loc[st_mask] = "ST/*ST/退市风险警示标的（exclude_st=true）"
    else:
        stats["excluded_st_delist"] = 0

    susp_mask = (status == "ELIGIBLE") & ((df["close"] <= 0) | (df["open"] <= 0) | (df["volume"] <= 0))
    stats["excluded_suspended"] = int(susp_mask.sum())
    status.loc[susp_mask] = "EXCLUDED_SUSPENDED"
    reason.loc[susp_mask] = "当日停牌或零成交（close/open/volume <= 0）"

    if u_cfg.min_float_mktcap_yi > 0:
        cap_mask = (status == "ELIGIBLE") & (df["float_mktcap_yi"] < u_cfg.min_float_mktcap_yi)
        stats["excluded_low_mktcap"] = int(cap_mask.sum())
        status.loc[cap_mask] = "EXCLUDED_LOW_MKTCAP"
        reason.loc[cap_mask] = f"流通市值低于门槛 {u_cfg.min_float_mktcap_yi} 亿元"
    else:
        stats["excluded_low_mktcap"] = 0

    if u_cfg.min_daily_amount_wan > 0:
        min_amt_cny = u_cfg.min_daily_amount_wan * 10000.0
        amt_mask = (status == "ELIGIBLE") & (df["amount"] < min_amt_cny)
        stats["excluded_low_liquidity"] = int(amt_mask.sum())
        status.loc[amt_mask] = "EXCLUDED_LOW_LIQUIDITY"
        reason.loc[amt_mask] = f"日成交额低于门槛 {u_cfg.min_daily_amount_wan} 万元"
    else:
        stats["excluded_low_liquidity"] = 0

    decisions_df = df[
        [c for c in ["symbol", "code", "name", "exchange", "trade_date", "open", "close", "volume", "amount", "float_mktcap_yi"] if c in df.columns]
    ].copy()
    decisions_df["filter_status"] = status.values
    decisions_df["filter_reason"] = reason.values
    decisions_df = decisions_df.sort_values("symbol").reset_index(drop=True)

    elig_df = df.loc[status == "ELIGIBLE"].sort_values("float_mktcap_yi", ascending=False).reset_index(drop=True)
    stats["eligible"] = len(elig_df)
    return elig_df, decisions_df, stats


def filter_a_share_universe(
    raw_df: pd.DataFrame,
    u_cfg: UniverseConfig,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Apply garbage-stock and liquidity exclusions aligned with user's '绝不染指垃圾股' discipline."""
    elig_df, _decisions_df, stats = filter_a_share_universe_detailed(raw_df, u_cfg)
    return elig_df, stats


def compute_universe_diff(
    prev_symbols: list[str],
    next_symbols: list[str],
    *,
    decisions_df: pd.DataFrame | None = None,
    change_reason: str = "UNIVERSE_REFRESH",
) -> dict[str, Any]:
    """Compare two candidate pools, explain each removal/addition from raw filter decisions, and isolate unexpected changes."""
    prev_set = set(str(s) for s in prev_symbols)
    next_set = set(str(s) for s in next_symbols)
    common = sorted(prev_set & next_set)
    removed = sorted(prev_set - next_set)
    added = sorted(next_set - prev_set)

    dec_map: dict[str, dict[str, Any]] = {}
    if decisions_df is not None and not decisions_df.empty and "symbol" in decisions_df.columns:
        for _, r in decisions_df.iterrows():
            dec_map[str(r["symbol"])] = {
                "filter_status": str(r.get("filter_status") or ""),
                "filter_reason": str(r.get("filter_reason") or ""),
                "close": _safe_float(r.get("close")),
                "volume": _safe_float(r.get("volume")),
                "amount": _safe_float(r.get("amount")),
                "float_mktcap_yi": _safe_float(r.get("float_mktcap_yi")),
            }

    removed_details: list[dict[str, Any]] = []
    removed_reason_counts: dict[str, int] = {}
    unexpected_removals: list[str] = []
    for s in removed:
        norm, norm_reason = normalize_cn_exchange_symbol(s)
        if norm_reason is not None and norm != s:
            cat = "INVALID_CN_EXCHANGE_SUFFIX"
            dtl = f"错误交易所后缀 {s} -> {norm}"
            verifiable = True
            unexpected = False
        elif s in dec_map and dec_map[s]["filter_status"] != "ELIGIBLE":
            cat = dec_map[s]["filter_status"]
            dtl = dec_map[s]["filter_reason"]
            verifiable = True
            unexpected = False
        elif decisions_df is not None and not decisions_df.empty:
            cat = "MISSING_FROM_RAW_SNAPSHOT"
            dtl = "未出现在当日全市场原始行情截面（可能退市或数据源遗漏）"
            verifiable = False
            unexpected = True
        else:
            cat = "UNVERIFIABLE_MISSING_RAW_SNAPSHOT"
            dtl = "缺少当日原始行情截面与筛选决策表，无法核实移出原因"
            verifiable = False
            unexpected = True
        removed_reason_counts[cat] = removed_reason_counts.get(cat, 0) + 1
        if unexpected:
            unexpected_removals.append(s)
        removed_details.append(
            {
                "symbol": s,
                "reason_category": cat,
                "reason_detail": dtl,
                "verifiable": verifiable,
                "unexpected": unexpected,
            }
        )

    added_details: list[dict[str, Any]] = []
    added_reason_counts: dict[str, int] = {}
    unexpected_additions: list[str] = []
    for s in added:
        if s in dec_map and dec_map[s]["filter_status"] == "ELIGIBLE":
            cat = "NEWLY_ELIGIBLE_IN_SNAPSHOT"
            dtl = (
                f"当日通过筛选（流通市值={dec_map[s]['float_mktcap_yi']:.2f}亿，"
                f"成交额={dec_map[s]['amount'] / 1e4:.1f}万）"
            )
            verifiable = True
            unexpected = False
        else:
            cat = "UNVERIFIABLE_ADDITION"
            dtl = "未在当日原始筛选表确认入选依据"
            verifiable = False
            unexpected = True
        added_reason_counts[cat] = added_reason_counts.get(cat, 0) + 1
        if unexpected:
            unexpected_additions.append(s)
        added_details.append(
            {
                "symbol": s,
                "reason_category": cat,
                "reason_detail": dtl,
                "verifiable": verifiable,
                "unexpected": unexpected,
            }
        )

    return {
        "change_reason": change_reason,
        "prev_count": len(prev_set),
        "next_count": len(next_set),
        "common_count": len(common),
        "removed_count": len(removed),
        "added_count": len(added),
        "removed_reason_counts": removed_reason_counts,
        "added_reason_counts": added_reason_counts,
        "unexpected_removals": unexpected_removals,
        "unexpected_additions": unexpected_additions,
        "unexpected_change_count": len(unexpected_removals) + len(unexpected_additions),
        "removed_details": removed_details,
        "added_details": added_details,
    }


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


def load_authoritative_a_share_universe_for_date(
    data_dir: str | Path,
    target_close_date: str,
    *,
    static_symbols: list[str] | None = None,
    check_running: bool = True,
) -> dict[str, Any]:
    """P0-1 / P0-2 (F23): Strictly verify that A-share dynamic universe refresh for `target_close_date`
    completed cleanly with archived raw snapshot, filter decisions, rules, trade date & SHA-256 digests.

    Returns a structured verdict dict including `ready`, `reason`, `eligible_symbols`, `authoritative_union`,
    and `manifest`. Never silently accepts a stale prior-day `universe.parquet` as ready for `target_close_date`.
    """
    base_dir = Path(data_dir) / "a_share"
    meta_path = base_dir / "universe_meta.json"
    snap_dir = base_dir / "universe_snapshots" / str(target_close_date)
    static_clean = list(dict.fromkeys(str(s) for s in (static_symbols or [])))

    meta: dict[str, Any] = {}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}

    if check_running and bool(_SYNC_STATE.get("running")):
        return {
            "ready": False,
            "running": True,
            "reason": "UNIVERSE_REFRESH_RUNNING",
            "detail": f"A股动态候选池正在刷新中（phase={_SYNC_STATE.get('phase')}），禁止将旧池认作当日完整覆盖",
            "target_close_date": str(target_close_date),
            "trade_date": meta.get("trade_date"),
            "phase": str(_SYNC_STATE.get("phase") or "RUNNING"),
            "snapshot_dir": str(snap_dir),
            "eligible_symbols": None,
            "authoritative_union": None,
            "symbol_names": {},
            "manifest": None,
        }

    meta_phase = str(meta.get("phase") or "")
    meta_error = str(meta.get("error") or "")
    meta_trade_date = str(meta.get("trade_date") or "")
    meta_failed_target = str(meta.get("failed_target_date") or "")
    if (meta_phase == "ERROR" or bool(meta_error)) and (
        not snap_dir.exists()
        or meta_failed_target == str(target_close_date)
        or meta_trade_date == str(target_close_date)
    ):
        return {
            "ready": False,
            "running": False,
            "reason": "UNIVERSE_REFRESH_FAILED",
            "detail": f"A股动态候选池刷新失败（error={meta_error or 'ERROR'}），禁止将旧池或残缺截面认作当日完整覆盖",
            "target_close_date": str(target_close_date),
            "trade_date": meta_trade_date or None,
            "phase": meta_phase or "ERROR",
            "snapshot_dir": str(snap_dir),
            "eligible_symbols": None,
            "authoritative_union": None,
            "symbol_names": {},
            "manifest": None,
        }

    if meta_trade_date == str(target_close_date) and meta_phase and meta_phase != "READY":
        return {
            "ready": False,
            "running": False,
            "reason": "UNIVERSE_REFRESH_PENDING",
            "detail": f"A股动态候选池当日刷新未达到 READY 状态（phase={meta_phase}）",
            "target_close_date": str(target_close_date),
            "trade_date": meta_trade_date,
            "phase": meta_phase,
            "snapshot_dir": str(snap_dir),
            "eligible_symbols": None,
            "authoritative_union": None,
            "symbol_names": {},
            "manifest": None,
        }

    manifest_path = snap_dir / "universe_manifest.json"
    raw_path = snap_dir / "raw_snapshot.parquet"
    dec_path = snap_dir / "filter_decisions.parquet"
    elig_path = snap_dir / "eligible_universe.parquet"

    if not snap_dir.exists() or not manifest_path.exists():
        return {
            "ready": False,
            "running": False,
            "reason": "UNIVERSE_REFRESH_PENDING",
            "detail": (
                f"缺少 {target_close_date} 当日动态候选池刷新快照"
                f"（当前 universe_meta.trade_date={meta_trade_date or 'NONE'}），等待当日动态池刷新完成"
            ),
            "target_close_date": str(target_close_date),
            "trade_date": meta_trade_date or None,
            "phase": meta_phase or "NOT_INITIALIZED",
            "snapshot_dir": str(snap_dir),
            "eligible_symbols": None,
            "authoritative_union": None,
            "symbol_names": {},
            "manifest": None,
        }

    if not (raw_path.exists() and dec_path.exists() and elig_path.exists()):
        return {
            "ready": False,
            "running": False,
            "reason": "UNIVERSE_SNAPSHOT_INVALID",
            "detail": f"{target_close_date} 动态池快照缺少原始截面/筛选记录/入选清单文件",
            "target_close_date": str(target_close_date),
            "trade_date": meta_trade_date or None,
            "phase": meta_phase or "INVALID",
            "snapshot_dir": str(snap_dir),
            "eligible_symbols": None,
            "authoritative_union": None,
            "symbol_names": {},
            "manifest": None,
        }

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if str(manifest.get("trade_date") or "") != str(target_close_date):
            return {
                "ready": False,
                "running": False,
                "reason": "UNIVERSE_SNAPSHOT_INVALID",
                "detail": f"动态池清单 trade_date={manifest.get('trade_date')} 与目标交易日 {target_close_date} 不一致",
                "target_close_date": str(target_close_date),
                "trade_date": str(manifest.get("trade_date") or "") or None,
                "phase": meta_phase or "INVALID",
                "snapshot_dir": str(snap_dir),
                "eligible_symbols": None,
                "authoritative_union": None,
                "symbol_names": {},
                "manifest": manifest,
            }
        actual_raw_sha = hashlib.sha256(raw_path.read_bytes()).hexdigest()
        actual_elig_sha = hashlib.sha256(elig_path.read_bytes()).hexdigest()
        exp_raw_sha = str(manifest.get("raw_sha256") or "")
        exp_elig_sha = str(manifest.get("eligible_sha256") or "")
        if not exp_raw_sha or not exp_elig_sha or actual_raw_sha != exp_raw_sha or actual_elig_sha != exp_elig_sha:
            return {
                "ready": False,
                "running": False,
                "reason": "UNIVERSE_SNAPSHOT_INVALID",
                "detail": f"{target_close_date} 动态池快照 SHA-256 摘要校验失败",
                "target_close_date": str(target_close_date),
                "trade_date": str(target_close_date),
                "phase": meta_phase or "INVALID",
                "snapshot_dir": str(snap_dir),
                "eligible_symbols": None,
                "authoritative_union": None,
                "symbol_names": {},
                "manifest": manifest,
            }
        if not isinstance(manifest.get("rules"), dict):
            return {
                "ready": False,
                "running": False,
                "reason": "UNIVERSE_SNAPSHOT_INVALID",
                "detail": f"{target_close_date} 动态池清单缺少筛选规则 rules",
                "target_close_date": str(target_close_date),
                "trade_date": str(target_close_date),
                "phase": meta_phase or "INVALID",
                "snapshot_dir": str(snap_dir),
                "eligible_symbols": None,
                "authoritative_union": None,
                "symbol_names": {},
                "manifest": manifest,
            }
        # F25 + F26: Verify upstream pagination completeness & authentic cross-section trade date!
        upstream = manifest.get("upstream_integrity")
        if not isinstance(upstream, dict):
            return {
                "ready": False,
                "running": False,
                "reason": "UPSTREAM_UNIVERSE_INCOMPLETE",
                "detail": f"{target_close_date} 动态池清单缺少 upstream_integrity 分页与日期核验元数据",
                "target_close_date": str(target_close_date),
                "trade_date": str(target_close_date),
                "phase": meta_phase or "INVALID",
                "snapshot_dir": str(snap_dir),
                "eligible_symbols": None,
                "authoritative_union": None,
                "symbol_names": {},
                "manifest": manifest,
            }
        if (
            upstream.get("verified") is not True
            or upstream.get("pagination_complete") is not True
            or upstream.get("date_verified") is not True
            or bool(upstream.get("failed_pages"))
            or bool(upstream.get("duplicate_pages"))
        ):
            return {
                "ready": False,
                "running": False,
                "reason": "UPSTREAM_UNIVERSE_INCOMPLETE",
                "detail": (
                    f"{target_close_date} 动态池上游分页或日期校验未通过: "
                    f"{upstream.get('failure_code')} ({upstream.get('failure_detail')})"
                ),
                "target_close_date": str(target_close_date),
                "trade_date": str(upstream.get("cross_section_trade_date") or "") or None,
                "phase": meta_phase or "INVALID",
                "snapshot_dir": str(snap_dir),
                "eligible_symbols": None,
                "authoritative_union": None,
                "symbol_names": {},
                "manifest": manifest,
            }
        cs_dt = str(upstream.get("cross_section_trade_date") or "")
        bm_dt = str(upstream.get("benchmark_trade_date") or "")
        if cs_dt != str(target_close_date) or bm_dt != str(target_close_date):
            return {
                "ready": False,
                "running": False,
                "reason": "UPSTREAM_CROSS_SECTION_DATE_MISMATCH",
                "detail": (
                    f"{target_close_date} 动态池截面日期({cs_dt})或基准日期({bm_dt})与目标交易日不一致"
                ),
                "target_close_date": str(target_close_date),
                "trade_date": cs_dt or None,
                "phase": meta_phase or "INVALID",
                "snapshot_dir": str(snap_dir),
                "eligible_symbols": None,
                "authoritative_union": None,
                "symbol_names": {},
                "manifest": manifest,
            }
        raw_df_disk = pd.read_parquet(raw_path)
        src_tot = int(upstream.get("source_total") or 0)
        dedup_meta = upstream.get("dedup_stats") or {}
        if (
            raw_df_disk.empty
            or src_tot <= 0
            or int(dedup_meta.get("raw_rows") or 0) < src_tot
            or int(dedup_meta.get("unique_symbols") or 0) < src_tot
            or len(raw_df_disk) != int(dedup_meta.get("unique_symbols") or -1)
        ):
            return {
                "ready": False,
                "running": False,
                "reason": "UPSTREAM_UNIVERSE_INCOMPLETE",
                "detail": (
                    f"{target_close_date} 原始截面行数({len(raw_df_disk)})与源端总数({src_tot})/去重统计不一致"
                ),
                "target_close_date": str(target_close_date),
                "trade_date": cs_dt,
                "phase": meta_phase or "INVALID",
                "snapshot_dir": str(snap_dir),
                "eligible_symbols": None,
                "authoritative_union": None,
                "symbol_names": {},
                "manifest": manifest,
            }
        if "trade_date" not in raw_df_disk.columns:
            return {
                "ready": False,
                "running": False,
                "reason": "UPSTREAM_CROSS_SECTION_DATE_MISMATCH",
                "detail": f"{target_close_date} 原始截面缺少 trade_date 列",
                "target_close_date": str(target_close_date),
                "trade_date": cs_dt,
                "phase": meta_phase or "INVALID",
                "snapshot_dir": str(snap_dir),
                "eligible_symbols": None,
                "authoritative_union": None,
                "symbol_names": {},
                "manifest": manifest,
            }
        disk_dates = sorted({str(v or "").strip()[:10] for v in raw_df_disk["trade_date"].tolist()})
        if disk_dates != [str(target_close_date)]:
            return {
                "ready": False,
                "running": False,
                "reason": "UPSTREAM_CROSS_SECTION_DATE_MISMATCH",
                "detail": f"{target_close_date} 原始截面包含旧日或混合日期: {disk_dates}",
                "target_close_date": str(target_close_date),
                "trade_date": cs_dt,
                "phase": meta_phase or "INVALID",
                "snapshot_dir": str(snap_dir),
                "eligible_symbols": None,
                "authoritative_union": None,
                "symbol_names": {},
                "manifest": manifest,
            }
        elig_df = pd.read_parquet(elig_path)
        if elig_df.empty or "symbol" not in elig_df.columns:
            return {
                "ready": False,
                "running": False,
                "reason": "UNIVERSE_SNAPSHOT_INVALID",
                "detail": f"{target_close_date} 动态池入选清单为空或缺少 symbol 列",
                "target_close_date": str(target_close_date),
                "trade_date": str(target_close_date),
                "phase": meta_phase or "INVALID",
                "snapshot_dir": str(snap_dir),
                "eligible_symbols": None,
                "authoritative_union": None,
                "symbol_names": {},
                "manifest": manifest,
            }
        elig_syms = list(dict.fromkeys(str(s) for s in elig_df["symbol"].dropna().tolist()))
        names = (
            {str(r["symbol"]): str(r["name"]) for _, r in elig_df[["symbol", "name"]].iterrows()}
            if "name" in elig_df.columns
            else {}
        )
        union_syms = list(dict.fromkeys(static_clean + elig_syms))
    except Exception as exc:
        return {
            "ready": False,
            "running": False,
            "reason": "UNIVERSE_SNAPSHOT_INVALID",
            "detail": f"{target_close_date} 动态池快照读取失败: {type(exc).__name__}",
            "target_close_date": str(target_close_date),
            "trade_date": meta_trade_date or None,
            "phase": meta_phase or "INVALID",
            "snapshot_dir": str(snap_dir),
            "eligible_symbols": None,
            "authoritative_union": None,
            "symbol_names": {},
            "manifest": None,
        }

    return {
        "ready": True,
        "running": False,
        "reason": "OK",
        "detail": "OK",
        "target_close_date": str(target_close_date),
        "trade_date": str(target_close_date),
        "phase": "READY",
        "snapshot_dir": str(snap_dir),
        "manifest_path": str(manifest_path),
        "eligible_path": str(elig_path),
        "raw_sha256": actual_raw_sha,
        "eligible_sha256": actual_elig_sha,
        "eligible_symbols": elig_syms,
        "authoritative_union": union_syms,
        "symbol_names": names,
        "manifest": manifest,
    }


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

    def check_target_date_readiness(self, target_close_date: str) -> dict[str, Any]:
        """Verify whether A-share dynamic universe refresh for `target_close_date` has completed cleanly."""
        return load_authoritative_a_share_universe_for_date(
            self.config.system.data_dir,
            target_close_date,
            static_symbols=list(self.u_cfg.all_symbols),
            check_running=True,
        )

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
        target_trade_date: str | None = None,
    ) -> dict[str, Any]:
        """Run full-market Sina snapshot, enforce F25/F26 pagination & trade-date gates, and sync daily history."""
        if not _SYNC_LOCK.acquire(blocking=False):
            return {"status": "ALREADY_RUNNING", **self.get_status()}

        snap_fn = snapshot_fetcher or fetch_sina_full_snapshot
        kline_fn = kline_fetcher or fetch_tencent_fqkline
        filter_stats: dict[str, int] = {}
        prev_meta: dict[str, Any] = {}
        if self.meta_path.exists():
            try:
                prev_meta = json.loads(self.meta_path.read_text(encoding="utf-8"))
            except Exception:
                prev_meta = {}
        prev_valid_trade_date: str | None = str(prev_meta.get("trade_date") or "") or None
        trade_date: str | None = prev_valid_trade_date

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
            prev_eligible_syms = self.load_eligible_symbols()
            raw_df = snap_fn()
            eligible_df, decisions_df, filter_stats = filter_a_share_universe_detailed(raw_df, self.u_cfg)

            # Determine authoritative latest trading date from A-share benchmark (NEVER substitute it onto cross-section!)
            ref_trade_ts: pd.Timestamp | None = None
            benchmark_date: str | None = None
            try:
                bench_df = kline_fn(self.config.markets[Market.A_SHARE].benchmark, bars=5)
                if bench_df is not None and not bench_df.empty:
                    ref_trade_ts = pd.Timestamp(bench_df.index[-1]).normalize()
                    benchmark_date = ref_trade_ts.strftime("%Y-%m-%d")
            except Exception as bench_exc:
                logger.warning("Failed fetching A-share benchmark date during universe refresh: %s", bench_exc)

            upstream_integrity = validate_cross_section_upstream_integrity(
                raw_df,
                benchmark_trade_date=benchmark_date,
                target_trade_date=target_trade_date,
            )
            if not upstream_integrity["verified"]:
                diag_bucket = str(
                    target_trade_date
                    or benchmark_date
                    or upstream_integrity.get("cross_section_trade_date")
                    or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                )
                diag_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
                diag_dir = self.base_dir / "universe_diagnostics" / diag_bucket / diag_id
                diag_dir.mkdir(parents=True, exist_ok=True)
                if raw_df is not None and not raw_df.empty:
                    _atomic_write_parquet(diag_dir / "raw_diagnostic.parquet", raw_df)
                if decisions_df is not None and not decisions_df.empty:
                    _atomic_write_parquet(diag_dir / "filter_decisions_diagnostic.parquet", decisions_df)
                diag_manifest = {
                    "captured_at_utc": _utc_now_iso(),
                    "diagnostic_only": True,
                    "authoritative_promoted": False,
                    "previous_valid_trade_date_preserved": prev_valid_trade_date,
                    "target_trade_date": diag_bucket,
                    "failure_code": upstream_integrity["failure_code"],
                    "failure_detail": upstream_integrity["failure_detail"],
                    "filter_stats": filter_stats,
                    "upstream_integrity": upstream_integrity,
                }
                _atomic_write_json(diag_dir / "diagnostic_manifest.json", diag_manifest)

                err_summary = f"{upstream_integrity['failure_code']}: {upstream_integrity['failure_detail']}"
                _SYNC_STATE["phase"] = "ERROR"
                _SYNC_STATE["error"] = err_summary
                _SYNC_STATE["total_raw"] = int(filter_stats.get("total_raw", 0))
                _SYNC_STATE["eligible_count"] = len(prev_eligible_syms)
                self._save_meta(
                    {
                        "trade_date": prev_valid_trade_date,
                        "failed_target_date": diag_bucket,
                        "upstream_integrity_ok": False,
                        "upstream_failure_code": upstream_integrity["failure_code"],
                        "latest_diagnostic_dir": str(diag_dir),
                        "filter_stats": prev_meta.get("filter_stats", filter_stats),
                    }
                )
                logger.warning("A-share universe refresh rejected by F25/F26 gate (%s); saved diagnostic to %s", err_summary, diag_dir)
                return {
                    "status": "FAILED",
                    "failure_code": upstream_integrity["failure_code"],
                    "error": err_summary,
                    "diagnostic_dir": str(diag_dir),
                    "upstream_integrity": upstream_integrity,
                    **self.get_status(),
                }

            # Verified: cross-section trade date is authentic, single-date, complete, and matches benchmark!
            snap_trade_date = str(upstream_integrity["cross_section_trade_date"])
            trade_date = snap_trade_date
            if ref_trade_ts is None:
                ref_trade_ts = pd.Timestamp(snap_trade_date).normalize()

            # P0-1 / P0-2 / T34: Persist immutable raw cross-section, filter decisions, rules & upstream_integrity
            snap_dir = self.base_dir / "universe_snapshots" / snap_trade_date
            snap_dir.mkdir(parents=True, exist_ok=True)
            raw_snap_path = snap_dir / "raw_snapshot.parquet"
            dec_snap_path = snap_dir / "filter_decisions.parquet"
            elig_snap_path = snap_dir / "eligible_universe.parquet"
            _atomic_write_parquet(raw_snap_path, raw_df)
            _atomic_write_parquet(dec_snap_path, decisions_df)
            _atomic_write_parquet(elig_snap_path, eligible_df)

            next_eligible_syms = [str(s) for s in eligible_df["symbol"].tolist()] if not eligible_df.empty else []
            diff_vs_prev = compute_universe_diff(
                prev_eligible_syms,
                next_eligible_syms,
                decisions_df=decisions_df,
                change_reason="DAILY_UNIVERSE_REFRESH" if prev_eligible_syms else "INITIAL_UNIVERSE_BUILD",
            )
            raw_sha = hashlib.sha256(raw_snap_path.read_bytes()).hexdigest()
            elig_sha = hashlib.sha256(elig_snap_path.read_bytes()).hexdigest()
            manifest_payload = {
                "captured_at_utc": _utc_now_iso(),
                "trade_date": snap_trade_date,
                "source": "sina:hs_a" if snapshot_fetcher is None else "custom:snapshot",
                "rules": {
                    "exclude_st": self.u_cfg.exclude_st,
                    "exclude_bse": self.u_cfg.exclude_bse,
                    "min_float_mktcap_yi": self.u_cfg.min_float_mktcap_yi,
                    "min_daily_amount_wan": self.u_cfg.min_daily_amount_wan,
                    "history_bars": self.u_cfg.history_bars,
                },
                "upstream_integrity": upstream_integrity,
                "filter_stats": filter_stats,
                "raw_sha256": raw_sha,
                "eligible_sha256": elig_sha,
                "diff_vs_previous": {
                    k: v for k, v in diff_vs_prev.items() if k not in {"removed_details", "added_details"}
                },
                "removed_details": diff_vs_prev["removed_details"],
                "added_details": diff_vs_prev["added_details"],
            }
            _atomic_write_json(snap_dir / "universe_manifest.json", manifest_payload)

            _atomic_write_parquet(self.universe_path, eligible_df)
            _SYNC_STATE["total_raw"] = int(filter_stats.get("total_raw", 0))
            _SYNC_STATE["eligible_count"] = len(eligible_df)
            _SYNC_STATE["phase"] = "CLASSIFYING_INCREMENTAL"
            self._save_meta(
                {
                    "filter_stats": filter_stats,
                    "trade_date": trade_date,
                    "failed_target_date": None,
                    "upstream_integrity_ok": True,
                    "upstream_failure_code": None,
                    "latest_snapshot_dir": str(snap_dir),
                    "diff_vs_previous": manifest_payload["diff_vs_previous"],
                }
            )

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
            self._save_meta(
                {
                    "filter_stats": filter_stats,
                    "trade_date": trade_date,
                    "latest_snapshot_dir": str(snap_dir),
                    "raw_sha256": raw_sha,
                    "eligible_sha256": elig_sha,
                    "completed_at": _SYNC_STATE["completed_at"],
                    "diff_vs_previous": manifest_payload["diff_vs_previous"],
                }
            )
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


def audit_scan_attempt_universe_diff(
    *,
    ledger_db_path: str | Path,
    attempt_a_id: str,
    attempt_b_id: str,
    data_dir: str | Path,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """P0-2 / T34: Forensically audit universe changes between two scan attempts (strictly read-only).

    Explains every removed and added symbol using archived raw cross-section/filter_decisions (when available),
    invalid CN exchange rules, current universe parquet, and local 1d bar files. Marks symbols as
    `UNVERIFIABLE_MISSING_RAW_SNAPSHOT` whenever historical raw data is insufficient and NEVER treats
    a same-version pool swap as filling stale data gaps.
    """
    db_p = Path(ledger_db_path)
    d_dir = Path(data_dir)
    a_dir = d_dir / "a_share"

    conn = sqlite3.connect(f"file:{db_p.resolve()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        att_a = conn.execute("SELECT * FROM scan_attempts WHERE attempt_id = ?", (attempt_a_id,)).fetchone()
        att_b = conn.execute("SELECT * FROM scan_attempts WHERE attempt_id = ?", (attempt_b_id,)).fetchone()
        if att_a is None or att_b is None:
            raise ValueError(f"未找到指定尝试记录: attempt_a={attempt_a_id}, attempt_b={attempt_b_id}")
        att_a_d = dict(att_a)
        att_b_d = dict(att_b)
        job_row = conn.execute("SELECT * FROM scan_jobs WHERE job_id = ?", (att_a_d["job_id"],)).fetchone()
        target_close = str(job_row["target_close_date"]) if job_row is not None else ""

        s1 = {
            str(r["symbol"]): {
                "status": str(r["status"]),
                "last_bar_date": str(r["last_bar_date"] or ""),
                "detail": str(r["detail"] or ""),
            }
            for r in conn.execute(
                "SELECT symbol, status, last_bar_date, detail FROM scan_symbol_results WHERE attempt_id = ?",
                (attempt_a_id,),
            ).fetchall()
        }
        s2 = {
            str(r["symbol"]): {
                "status": str(r["status"]),
                "last_bar_date": str(r["last_bar_date"] or ""),
                "detail": str(r["detail"] or ""),
            }
            for r in conn.execute(
                "SELECT symbol, status, last_bar_date, detail FROM scan_symbol_results WHERE attempt_id = ?",
                (attempt_b_id,),
            ).fetchall()
        }
    finally:
        conn.close()

    common = sorted(set(s1) & set(s2))
    removed = sorted(set(s1) - set(s2))
    added = sorted(set(s2) - set(s1))

    # Load archived raw filter_decisions for target_close if available
    dec_map: dict[str, dict[str, Any]] = {}
    raw_snap_available = False
    snap_dec_path = a_dir / "universe_snapshots" / target_close / "filter_decisions.parquet"
    if target_close and snap_dec_path.exists():
        try:
            ddf = pd.read_parquet(snap_dec_path)
            raw_snap_available = not ddf.empty
            for _, r in ddf.iterrows():
                dec_map[str(r["symbol"])] = {
                    "filter_status": str(r.get("filter_status") or ""),
                    "filter_reason": str(r.get("filter_reason") or ""),
                    "close": _safe_float(r.get("close")),
                    "volume": _safe_float(r.get("volume")),
                    "amount": _safe_float(r.get("amount")),
                    "float_mktcap_yi": _safe_float(r.get("float_mktcap_yi")),
                }
        except Exception:
            raw_snap_available = False

    # Load current universe.parquet for added-symbol metrics
    u_map: dict[str, dict[str, Any]] = {}
    u_pq = a_dir / "universe.parquet"
    if u_pq.exists():
        try:
            udf = pd.read_parquet(u_pq)
            for _, r in udf.iterrows():
                u_map[str(r["symbol"])] = {
                    "name": str(r.get("name") or ""),
                    "trade_date": str(r.get("trade_date") or ""),
                    "close": _safe_float(r.get("close")),
                    "amount": _safe_float(r.get("amount")),
                    "float_mktcap_yi": _safe_float(r.get("float_mktcap_yi")),
                }
        except Exception:
            pass

    same_version = (
        str(att_a_d.get("rule_version") or "") == str(att_b_d.get("rule_version") or "")
        and str(att_a_d.get("config_hash") or "") == str(att_b_d.get("config_hash") or "")
    )
    d1_dir = a_dir / "1d"

    def _local_1d_last_date(sym: str) -> str:
        p = d1_dir / f"{sym.replace('.', '_').replace('/', '_')}.parquet"
        if not p.exists():
            return ""
        try:
            df = pd.read_parquet(p)
            if df.empty:
                return ""
            if isinstance(df.index, pd.DatetimeIndex):
                return str(df.index[-1].date())
            if "date" in df.columns:
                return str(df["date"].iloc[-1])
            return str(df.index[-1])[:10]
        except Exception:
            return ""

    diff_rows: list[dict[str, Any]] = []
    reason_counts: dict[str, int] = {}
    unverifiable_cnt = 0
    unexpected_cnt = 0
    repaired_mappings: list[dict[str, Any]] = []

    for sym in removed:
        a_info = s1[sym]
        loc_last = _local_1d_last_date(sym)
        norm, norm_reason = normalize_cn_exchange_symbol(sym)
        if norm_reason is not None and norm != sym:
            cat = "INVALID_CN_EXCHANGE_SUFFIX_REMOVED"
            dtl = f"错误交易所后缀 {sym}（正确代码 {norm} {'已在池中' if norm in s2 else '已替换入池'}）；原尝试状态={a_info['status']}"
            verifiable = True
            unexpected = False
            repaired_mappings.append({"from": sym, "to": norm, "deduplicated": norm in s1 and norm in s2})
        elif sym in dec_map and dec_map[sym]["filter_status"] != "ELIGIBLE":
            cat = dec_map[sym]["filter_status"]
            dtl = f"当日原始截面触发筛选规则: {dec_map[sym]['filter_reason']}（原尝试状态={a_info['status']}）"
            verifiable = True
            unexpected = same_version
        else:
            cat = "UNVERIFIABLE_MISSING_RAW_SNAPSHOT"
            dtl = (
                f"缺少 {target_close} 原始行情截面，无法区分停牌/低流动性/低市值/ST；"
                f"原尝试状态={a_info['status']}(last_bar={a_info['last_bar_date']}), "
                f"本地1d最后日期={loc_last or 'MISSING'}, 当前池在册={sym in u_map}"
            )
            verifiable = False
            unexpected = True

        reason_counts[f"REMOVED:{cat}"] = reason_counts.get(f"REMOVED:{cat}", 0) + 1
        if not verifiable:
            unverifiable_cnt += 1
        if unexpected:
            unexpected_cnt += 1
        diff_rows.append(
            {
                "symbol": sym,
                "change_type": "REMOVED",
                "att_a_status": a_info["status"],
                "att_a_last_bar_date": a_info["last_bar_date"],
                "att_b_status": "",
                "att_b_last_bar_date": "",
                "local_1d_last_date": loc_last,
                "in_current_universe": sym in u_map,
                "reason_category": cat,
                "reason_detail": dtl,
                "verifiable": verifiable,
                "unexpected_change": unexpected,
            }
        )

    for sym in added:
        b_info = s2[sym]
        loc_last = _local_1d_last_date(sym)
        u_info = u_map.get(sym)
        if sym in dec_map and dec_map[sym]["filter_status"] == "ELIGIBLE":
            cat = "NEWLY_ELIGIBLE_FROM_FULL_RELOAD" if same_version else "NEWLY_ELIGIBLE_IN_SNAPSHOT"
            dtl = (
                f"在 {target_close} 原始截面通过筛选（流通市值={dec_map[sym]['float_mktcap_yi']:.2f}亿，"
                f"成交额={dec_map[sym]['amount']/1e4:.1f}万）；新尝试状态={b_info['status']}"
            )
            verifiable = True
            unexpected = same_version
        elif u_info is not None:
            cat = "UNVERIFIABLE_PRIOR_EXCLUSION_FULL_RELOAD"
            dtl = (
                f"同版本整池重载带入（当前池在册：流通市值={u_info['float_mktcap_yi']:.2f}亿，"
                f"成交额={u_info['amount']/1e4:.1f}万，新尝试状态={b_info['status']}）；"
                f"缺少前一日原始截面，无法核实原尝试排除原因"
            )
            verifiable = False
            unexpected = True
        else:
            cat = "UNVERIFIABLE_MISSING_RAW_SNAPSHOT"
            dtl = f"缺少原始筛选截面且不在当前池中（新尝试状态={b_info['status']}）"
            verifiable = False
            unexpected = True

        reason_counts[f"ADDED:{cat}"] = reason_counts.get(f"ADDED:{cat}", 0) + 1
        if not verifiable:
            unverifiable_cnt += 1
        if unexpected:
            unexpected_cnt += 1
        diff_rows.append(
            {
                "symbol": sym,
                "change_type": "ADDED",
                "att_a_status": "",
                "att_a_last_bar_date": "",
                "att_b_status": b_info["status"],
                "att_b_last_bar_date": b_info["last_bar_date"],
                "local_1d_last_date": loc_last,
                "in_current_universe": sym in u_map,
                "reason_category": cat,
                "reason_detail": dtl,
                "verifiable": verifiable,
                "unexpected_change": unexpected,
            }
        )

    pool_swap_detected = same_version and unexpected_cnt > 0
    manifest = {
        "generated_at_utc": _utc_now_iso(),
        "job_id": att_a_d["job_id"],
        "target_close_date": target_close,
        "attempt_a": {
            "attempt_id": attempt_a_id,
            "attempt_no": att_a_d.get("attempt_no"),
            "started_at": att_a_d.get("started_at"),
            "status": att_a_d.get("status"),
            "end_reason": att_a_d.get("end_reason"),
            "rule_version": att_a_d.get("rule_version"),
            "config_hash": att_a_d.get("config_hash"),
            "symbol_count": len(s1),
        },
        "attempt_b": {
            "attempt_id": attempt_b_id,
            "attempt_no": att_b_d.get("attempt_no"),
            "started_at": att_b_d.get("started_at"),
            "status": att_b_d.get("status"),
            "end_reason": att_b_d.get("end_reason"),
            "rule_version": att_b_d.get("rule_version"),
            "config_hash": att_b_d.get("config_hash"),
            "symbol_count": len(s2),
        },
        "same_version": same_version,
        "raw_snapshot_available": raw_snap_available,
        "counts": {
            "common": len(common),
            "removed": len(removed),
            "added": len(added),
            "unverifiable": unverifiable_cnt,
            "unexpected_changes": unexpected_cnt,
        },
        "repaired_mappings": repaired_mappings,
        "reason_counts": reason_counts,
        "pool_swap_detected": pool_swap_detected,
        "pool_swap_blocks_completion": pool_swap_detected,
        "conclusion": (
            "检测到同版本整池重载导致的意外换池，禁止将该次换池视为补齐原有缺口；"
            "新代码已改为仅原地修正错误交易所后缀，并在同版本重试发生意外换池时强制阻断完成状态。"
            if pool_swap_detected
            else "两次尝试候选名单差异均可由预期规则或版本切换解释。"
        ),
    }

    if output_dir is not None:
        out_p = Path(output_dir)
        out_p.mkdir(parents=True, exist_ok=True)
        csv_p = out_p / "universe_diff.csv"
        cols = [
            "symbol", "change_type", "att_a_status", "att_a_last_bar_date",
            "att_b_status", "att_b_last_bar_date", "local_1d_last_date",
            "in_current_universe", "reason_category", "reason_detail",
            "verifiable", "unexpected_change",
        ]
        with csv_p.open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for r in diff_rows:
                w.writerow({c: r.get(c, "") for c in cols})
        man_p = out_p / "inputs_manifest.json"
        man_p.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        manifest["universe_diff_csv"] = str(csv_p)
        manifest["inputs_manifest_json"] = str(man_p)

    return manifest
