"""US Cash Equity Execution Adapter (Alpaca Markets Paper & Live REST v2) for zero-funding US01 LONG-only trend execution.

Addresses the structural perpetual-swap headwind (long funding drag + lost cash dividends) identified in US01 vs US02 research.
Defaults strictly to Paper mode (`ALPACA_PAPER=true`) and refuses unconfigured or SHORT orders on US01.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import math
import os
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from quant_system.core.models import Direction, Market
from quant_system.core.registry import execution_registry
from quant_system.execution.base import ExecutionAdapter, OrderAck, OrderIntent

ALPACA_PAPER_URL = "https://paper-api.alpaca.markets"
ALPACA_LIVE_URL = "https://api.alpaca.markets"


@dataclass
class AlpacaCredentials:
    api_key: str = ""
    api_secret: str = ""
    paper: bool = True
    proxy_url: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key.strip() and self.api_secret.strip())

    @property
    def base_url(self) -> str:
        return ALPACA_PAPER_URL if self.paper else ALPACA_LIVE_URL

    def masked_summary(self) -> dict[str, Any]:
        k = self.api_key.strip()
        masked = f"{k[:4]}****{k[-4:]}" if len(k) >= 8 else ("****" if k else "")
        return {
            "broker": "alpaca_us_cash",
            "configured": self.is_configured,
            "api_key_masked": masked,
            "paper": self.paper,
            "base_url": self.base_url,
            "zero_funding_cash_equity": True,
        }


def load_alpaca_credentials(env_path: str | Path = ".env") -> AlpacaCredentials:
    p = Path(env_path)
    file_map: dict[str, str] = {}
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            file_map[k.strip()] = v.strip().strip('"').strip("'")

    def _get(key: str, default: str = "") -> str:
        return file_map.get(key) or os.environ.get(key) or default

    paper_raw = _get("ALPACA_PAPER", "true").lower()
    return AlpacaCredentials(
        api_key=_get("ALPACA_API_KEY"),
        api_secret=_get("ALPACA_API_SECRET"),
        paper=paper_raw not in {"0", "false", "no", "live"},
        proxy_url=_get("ALPACA_PROXY_URL") or _get("OKX_PROXY_URL"),
    )


def make_alpaca_client_order_id(symbol: str, direction: str, nonce: str) -> str:
    digest = hashlib.sha256(f"US01:{symbol}:{direction}:{nonce}".encode("utf-8")).hexdigest()[:18].upper()
    return f"YCUS01_{digest}"


@execution_registry.register("alpaca_us_cash")
class AlpacaUSCashAdapter(ExecutionAdapter):
    """Zero-funding US Cash Equity Adapter for US01 LONG-only strategy with mandatory stop-loss attachment."""

    def __init__(
        self,
        creds: AlpacaCredentials | None = None,
        *,
        timeout: float = 10.0,
        session: requests.Session | None = None,
        allow_live: bool = False,
    ) -> None:
        self.creds = creds or load_alpaca_credentials()
        self.timeout = timeout
        self._session = session
        self.allow_live = allow_live

    def _headers(self) -> dict[str, str]:
        if not self.creds.is_configured:
            raise ValueError("美股现金券商 (Alpaca) API 密钥尚未配置")
        if not self.creds.paper and not self.allow_live:
            raise ValueError("实盘硬锁拦截：美股现金适配器默认仅允许 Paper 模拟账户，实盘需显式独立授权")
        return {
            "APCA-API-KEY-ID": self.creds.api_key.strip(),
            "APCA-API-SECRET-KEY": self.creds.api_secret.strip(),
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request(self, method: str, path: str, *, json_body: dict[str, Any] | None = None) -> Any:
        headers = self._headers()
        url = f"{self.creds.base_url}{path}"
        proxies = {"http": self.creds.proxy_url, "https": self.creds.proxy_url} if self.creds.proxy_url else None
        sess = self._session or requests
        resp = sess.request(method.upper(), url, headers=headers, json=json_body, timeout=self.timeout, proxies=proxies)
        if resp.status_code >= 400:
            raise RuntimeError(f"Alpaca API error ({resp.status_code}): {resp.text[:240]}")
        return resp.json() if resp.text else {}

    def get_account_summary(self) -> dict[str, Any]:
        acct = self._request("GET", "/v2/account")
        return {
            "account_id": acct.get("id"),
            "status": acct.get("status"),
            "currency": acct.get("currency", "USD"),
            "equity_usd": float(acct.get("equity") or 0.0),
            "cash_usd": float(acct.get("cash") or 0.0),
            "buying_power_usd": float(acct.get("buying_power") or 0.0),
            "paper": self.creds.paper,
        }

    def get_open_positions(self) -> list[dict[str, Any]]:
        rows = self._request("GET", "/v2/positions")
        if not isinstance(rows, list):
            return []
        out: list[dict[str, Any]] = []
        for r in rows:
            qty = float(r.get("qty") or 0.0)
            if abs(qty) <= 1e-9:
                continue
            out.append(
                {
                    "symbol": str(r.get("symbol") or "").upper(),
                    "direction": "LONG" if qty > 0 else "SHORT",
                    "quantity": abs(qty),
                    "avg_price": float(r.get("avg_entry_price") or 0.0),
                    "mark_price": float(r.get("current_price") or 0.0),
                    "unrealized_pnl": float(r.get("unrealized_pl") or 0.0),
                }
            )
        return out

    def submit_cash_order_with_stop(
        self,
        *,
        symbol: str,
        quantity: float,
        stop_loss_price: float,
        limit_price: float | None = None,
        idempotency_nonce: str = "",
    ) -> OrderAck:
        """Submit a LONG-only US cash equity order with mandatory OTO/bracket stop-loss protection."""
        sym = symbol.strip().upper().replace("-USDT-SWAP", "").replace(".US", "")
        if quantity <= 0 or not math.isfinite(quantity):
            raise ValueError("美股现金买入数量必须 > 0")
        if stop_loss_price <= 0 or not math.isfinite(stop_loss_price):
            raise ValueError("美股现金订单必须附带有效保护止损价 (> 0)")
        if limit_price is not None and stop_loss_price >= limit_price:
            raise ValueError(f"做多止损价 ({stop_loss_price}) 必须低于限价 ({limit_price})")

        cl_id = make_alpaca_client_order_id(sym, "LONG", idempotency_nonce or datetime.now(timezone.utc).strftime("%Y%m%d"))
        whole_qty = int(math.floor(quantity))
        if whole_qty <= 0:
            raise ValueError("美股附带保护止损单要求至少 1 股整数股")

        payload: dict[str, Any] = {
            "symbol": sym,
            "qty": str(whole_qty),
            "side": "buy",
            "type": "limit" if (limit_price and limit_price > 0) else "market",
            "time_in_force": "day",
            "client_order_id": cl_id,
            "order_class": "oto",
            "stop_loss": {"stop_price": f"{round(stop_loss_price, 2):.2f}"},
        }
        if limit_price and limit_price > 0:
            payload["limit_price"] = f"{round(limit_price, 2):.2f}"

        res = self._request("POST", "/v2/orders", json_body=payload)
        st = str(res.get("status") or "accepted").upper()
        mapped_status = "FILLED" if st == "FILLED" else ("REJECTED" if st in {"REJECTED", "CANCELED"} else "SUBMITTED")
        return OrderAck(
            order_id=str(res.get("id") or cl_id),
            status=mapped_status,
            filled_price=float(res["filled_avg_price"]) if res.get("filled_avg_price") else None,
            filled_qty=float(res.get("filled_qty") or 0.0),
            message=f"Alpaca {'Paper' if self.creds.paper else 'Live'} {sym} qty={whole_qty} SL={stop_loss_price:.2f}",
        )

    def submit_order(self, intent: OrderIntent) -> OrderAck:
        if intent.market != Market.US_STOCK:
            raise ValueError(f"AlpacaUSCashAdapter 仅支持 US_STOCK（收到 {intent.market.value}）")
        if intent.direction != Direction.LONG:
            raise ValueError("US01 美股现金策略严格只做多 (LONG-only)，拒绝做空委托")
        if not intent.stop_price or intent.stop_price <= 0:
            raise ValueError("US01 美股订单必须携带有效止损价")
        if not self.creds.is_configured:
            return OrderAck(
                order_id=f"DRAFT-US01-{intent.symbol}-{int(pd.Timestamp(intent.timestamp).timestamp())}",
                status="DRAFT_MANUAL",
                message="Alpaca 密钥未配置，已转为人工确认草稿单",
            )
        return self.submit_cash_order_with_stop(
            symbol=intent.symbol,
            quantity=intent.quantity,
            stop_loss_price=intent.stop_price,
            limit_price=intent.limit_price,
            idempotency_nonce=f"{intent.timestamp.isoformat()}:{intent.reason}",
        )
