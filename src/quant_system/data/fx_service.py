"""Automatic daily FX snapshot service (`USD/CNY`, `USDT/CNY`) with offline fallback & sanity bounds."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

import requests

from quant_system.core.config import AppConfig

FX_SANITY_MIN = 5.50
FX_SANITY_MAX = 9.50
FX_KV_KEY = "fx_rates_snapshot"


def _fetch_public_usd_cny(timeout: float = 8.0, proxy_url: str | None = None) -> tuple[float, str]:
    """Fetch spot USD/CNY from public reference feeds with strict sanity bounds."""
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    urls = [
        ("open.er-api", "https://open.er-api.com/v6/latest/USD"),
        ("frankfurter", "https://api.frankfurter.dev/v1/latest?base=USD&symbols=CNY"),
    ]
    last_err: Exception | None = None
    for name, url in urls:
        try:
            resp = requests.get(url, timeout=timeout, proxies=proxies)
            resp.raise_for_status()
            payload = resp.json()
            rates = payload.get("rates") or {}
            cny = float(rates.get("CNY") or 0.0)
            if FX_SANITY_MIN <= cny <= FX_SANITY_MAX:
                return round(cny, 4), name
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"All FX feeds unavailable: {last_err}")


def refresh_fx_rates_snapshot(
    ledger: Any,
    config: AppConfig,
    *,
    fetcher: Any = None,
    proxy_url: str | None = None,
) -> dict[str, Any]:
    """Refresh and persist `USD/CNY` & `USDT/CNY` FX snapshot into `ledger.db` (`app_kv`)."""
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    fallback_usd = float(config.system.fx_rates.get("USD", 7.20))
    try:
        if fetcher is not None:
            usd_cny, source = fetcher()
            usd_cny = float(usd_cny)
            if not (FX_SANITY_MIN <= usd_cny <= FX_SANITY_MAX):
                raise ValueError(f"FX rate {usd_cny} outside sanity range [{FX_SANITY_MIN}, {FX_SANITY_MAX}]")
        else:
            usd_cny, source = _fetch_public_usd_cny(proxy_url=proxy_url)
        snap = {
            "rates": {"CNY": 1.0, "USD": round(usd_cny, 4), "USDT": round(usd_cny, 4)},
            "source": source,
            "fallback_used": False,
            "updated_at_utc": now_iso,
        }
    except Exception as exc:
        # Preserve prior valid snapshot if available, else fall back to config static rates
        prev = get_fx_snapshot_status(config, ledger)
        if prev.get("has_persisted_snapshot") and not prev.get("fallback_used"):
            snap = {
                "rates": prev["rates"],
                "source": f"{prev.get('source', 'cached')}:retained_on_error",
                "fallback_used": False,
                "last_error": str(exc),
                "updated_at_utc": prev.get("updated_at_utc") or now_iso,
            }
        else:
            snap = {
                "rates": {
                    "CNY": 1.0,
                    "USD": fallback_usd,
                    "USDT": float(config.system.fx_rates.get("USDT", fallback_usd)),
                },
                "source": "config_static_fallback",
                "fallback_used": True,
                "last_error": str(exc),
                "updated_at_utc": now_iso,
            }

    if ledger is not None and hasattr(ledger, "_connect"):
        with ledger._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES (?, ?, ?)",
                (FX_KV_KEY, json.dumps(snap, ensure_ascii=False), now_iso),
            )
    return snap


def get_fx_snapshot_status(config: AppConfig, ledger: Any = None) -> dict[str, Any]:
    """Read persisted FX snapshot from `ledger.db` without writing, falling back to config rates."""
    default_rates = {
        "CNY": 1.0,
        "USD": float(config.system.fx_rates.get("USD", 7.20)),
        "USDT": float(config.system.fx_rates.get("USDT", 7.20)),
    }
    if ledger is not None and hasattr(ledger, "_connect"):
        try:
            with ledger._connect() as conn:
                row = conn.execute("SELECT value_json FROM app_kv WHERE key = ?", (FX_KV_KEY,)).fetchone()
            if row and row[0]:
                data = json.loads(row[0])
                rates = data.get("rates") or {}
                usd = float(rates.get("USD", default_rates["USD"]))
                usdt = float(rates.get("USDT", usd))
                if FX_SANITY_MIN <= usd <= FX_SANITY_MAX:
                    return {
                        "has_persisted_snapshot": True,
                        "rates": {"CNY": 1.0, "USD": usd, "USDT": usdt},
                        "source": data.get("source", "persisted"),
                        "fallback_used": bool(data.get("fallback_used", False)),
                        "updated_at_utc": data.get("updated_at_utc"),
                    }
        except Exception:
            pass
    return {
        "has_persisted_snapshot": False,
        "rates": default_rates,
        "source": "config_default",
        "fallback_used": True,
        "updated_at_utc": None,
    }


def resolve_fx_to_base(currency: str, config: AppConfig, ledger: Any = None) -> float:
    """Resolve live currency -> base currency rate from persisted snapshot (with config fallback)."""
    ccy = (currency or "CNY").strip().upper()
    if ccy == config.system.base_currency.upper():
        return 1.0
    status = get_fx_snapshot_status(config, ledger)
    return float(status["rates"].get(ccy, config.fx_to_base(ccy)))
