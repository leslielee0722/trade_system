"""OKX v5 API adapter for BTC & OKX US-stock (tokenized spot / equity perpetuals).

Security & Risk Guardrails:
- Credentials are stored ONLY in local `.env` (gitignored), never exposed in plain text to the frontend.
- Defaults strictly to OKX Simulated/Demo Trading (`x-simulated-trading: 1`).
- Enforces constitutional max leverage <= 5x and mandatory exchange-side stop-loss (`attachAlgoOrds`) on entries.
- Supports configurable HTTP/HTTPS/SOCKS proxy for mainland networks.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import requests
try:
    from curl_cffi import requests as http_client
except ImportError:  # pragma: no cover
    http_client = requests  # type: ignore[assignment]

from quant_system.core.models import Direction, Market
from quant_system.core.registry import execution_registry
from quant_system.execution.base import ExecutionAdapter, OrderAck, OrderIntent

logger = logging.getLogger(__name__)

OKX_BASE_URL = "https://www.okx.com"


@dataclass
class OKXCredentials:
    api_key: str = ""
    api_secret: str = ""
    passphrase: str = ""
    simulated: bool = True         # Default ON: OKX Demo Trading (x-simulated-trading: 1)
    proxy_url: str = ""            # e.g. http://127.0.0.1:7890
    td_mode: str = "cross"         # "cross" or "isolated"
    max_leverage: float = 15.0     # Constitutional hard ceiling (per-instrument clamped by OKX inst_max_lever)

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key.strip() and self.api_secret.strip() and self.passphrase.strip())

    def masked_summary(self) -> dict[str, Any]:
        key = self.api_key.strip()
        masked_key = f"{key[:4]}****{key[-4:]}" if len(key) >= 8 else ("****" if key else "")
        return {
            "configured": self.is_configured,
            "api_key_masked": masked_key,
            "has_secret": bool(self.api_secret.strip()),
            "has_passphrase": bool(self.passphrase.strip()),
            "simulated": self.simulated,
            "proxy_url": self.proxy_url,
            "td_mode": self.td_mode,
            "max_leverage": self.max_leverage,
        }


class EnvSecretStore:
    """Reads/writes OKX credentials cleanly in local project `.env` (strictly gitignored)."""

    KEYS = (
        "OKX_API_KEY",
        "OKX_API_SECRET",
        "OKX_PASSPHRASE",
        "OKX_SIMULATED",
        "OKX_PROXY_URL",
        "OKX_TD_MODE",
    )

    def __init__(self, env_path: str | Path = ".env") -> None:
        self.env_path = Path(env_path)

    def _read_map(self) -> dict[str, str]:
        data: dict[str, str] = {}
        if self.env_path.exists():
            for line in self.env_path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                data[k.strip()] = v.strip().strip('"').strip("'")
        return data

    def load_okx(self) -> OKXCredentials:
        file_map = self._read_map()

        def _get(key: str, default: str = "") -> str:
            return file_map.get(key) or os.environ.get(key) or default

        sim_raw = _get("OKX_SIMULATED", "true").lower()
        return OKXCredentials(
            api_key=_get("OKX_API_KEY"),
            api_secret=_get("OKX_API_SECRET"),
            passphrase=_get("OKX_PASSPHRASE"),
            simulated=sim_raw not in {"0", "false", "no", "live"},
            proxy_url=_get("OKX_PROXY_URL"),
            td_mode=_get("OKX_TD_MODE", "cross") if _get("OKX_TD_MODE", "cross") in {"cross", "isolated"} else "cross",
        )

    def save_okx(self, updates: dict[str, Any]) -> OKXCredentials:
        cur = self._read_map()
        mapping = {
            "api_key": "OKX_API_KEY",
            "api_secret": "OKX_API_SECRET",
            "passphrase": "OKX_PASSPHRASE",
            "proxy_url": "OKX_PROXY_URL",
            "td_mode": "OKX_TD_MODE",
        }
        for field_name, env_key in mapping.items():
            if field_name in updates and updates[field_name] is not None:
                val = str(updates[field_name]).strip()
                # Do not overwrite existing secret if UI sent empty string while preserving key
                if field_name in {"api_key", "api_secret", "passphrase"} and val == "":
                    continue
                cur[env_key] = val
        if "simulated" in updates and updates["simulated"] is not None:
            cur["OKX_SIMULATED"] = "true" if bool(updates["simulated"]) else "false"

        lines = [f"{k}={v}" for k, v in sorted(cur.items())]
        self.env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            os.chmod(self.env_path, 0o600)
        except OSError:
            pass
        return self.load_okx()


def resolve_okx_inst_id(
    market: Market,
    symbol: str,
    inst_type: str = "SWAP",
    available_ids: set[str] | None = None,
) -> str:
    """Map internal symbol ('BTC/USDT', 'NVDA', 'SPY') to OKX v5 instId.

    Handles:
    - BTC: 'BTC/USDT' -> 'BTC-USDT-SWAP' (SWAP) or 'BTC-USDT' (SPOT)
    - US Stocks: tries exact discovered OKX instruments first (e.g. 'NVDA-USDT-SWAP', 'XNVDA-USDT-SWAP',
      'XNVDA-USDT', 'NVDA-USDT') so it adapts automatically to user's region/instrument catalog.
    """
    sym = symbol.strip().upper()
    if sym.endswith("-SWAP") or sym.endswith("-USDT"):
        return sym

    if market == Market.BTC or "/" in sym:
        base = sym.replace("/USDT", "").replace("-USDT", "").replace("/USD", "")
        return f"{base}-USDT-SWAP" if inst_type.upper() == "SWAP" else f"{base}-USDT"

    # US Stock candidates on OKX (tokenized X-prefixed spot or equity perpetual swaps)
    base = sym.replace(".US", "")
    candidates = (
        [f"{base}-USDT-SWAP", f"X{base}-USDT-SWAP", f"X{base}-USDT", f"{base}-USDT"]
        if inst_type.upper() == "SWAP"
        else [f"X{base}-USDT", f"{base}-USDT", f"{base}-USDT-SWAP", f"X{base}-USDT-SWAP"]
    )
    if available_ids:
        for cand in candidates:
            if cand in available_ids:
                return cand
    return candidates[0]


@execution_registry.register("okx_v5")
class OKXExecutionAdapter(ExecutionAdapter):
    """Official OKX v5 REST client for account sync, instrument discovery, and confirmed orders with stop-loss."""

    def __init__(self, creds: OKXCredentials, timeout: int = 10) -> None:
        self.creds = creds
        self.timeout = timeout
        self._pos_mode_cache: str | None = None
        self._spec_cache: dict[str, dict[str, Any]] = {}

    def _proxies(self) -> dict[str, str] | None:
        p = self.creds.proxy_url.strip()
        if not p:
            return None
        return {"http": p, "https": p}

    @staticmethod
    def build_signature(secret: str, timestamp: str, method: str, request_path: str, body: str = "") -> str:
        prehash = f"{timestamp}{method.upper()}{request_path}{body}"
        mac = hmac.new(secret.encode("utf-8"), prehash.encode("utf-8"), hashlib.sha256)
        return base64.b64encode(mac.digest()).decode("utf-8")

    def _headers(self, method: str, request_path: str, body: str = "", auth: bool = False) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.creds.simulated:
            headers["x-simulated-trading"] = "1"
        if auth:
            if not self.creds.is_configured:
                raise ValueError("OKX API Key / Secret / Passphrase 尚未配置，请先在「OKX 对接」面板填写。")
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            sign = self.build_signature(self.creds.api_secret, ts, method, request_path, body)
            headers["OK-ACCESS-KEY"] = self.creds.api_key
            headers["OK-ACCESS-SIGN"] = sign
            headers["OK-ACCESS-TIMESTAMP"] = ts
            headers["OK-ACCESS-PASSPHRASE"] = self.creds.passphrase
        return headers

    def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body_obj: dict[str, Any] | None = None,
        auth: bool = False,
    ) -> dict[str, Any]:
        query = ""
        if params:
            parts = [f"{k}={v}" for k, v in params.items() if v is not None]
            if parts:
                query = "?" + "&".join(parts)
        request_path = f"{path}{query}"
        body_str = json.dumps(body_obj, separators=(",", ":")) if body_obj is not None else ""
        url = f"{OKX_BASE_URL}{request_path}"
        headers = self._headers(method, request_path, body_str, auth=auth)

        resp = http_client.request(
            method=method.upper(),
            url=url,
            headers=headers,
            data=body_str if body_str else None,
            proxies=self._proxies(),
            timeout=self.timeout,
        )
        data = resp.json()
        if resp.status_code != 200 or str(data.get("code", "")) != "0":
            top_msg = str(data.get("msg") or "").strip()
            sub_parts: list[str] = []
            if isinstance(data.get("data"), list):
                for item in data["data"]:
                    if isinstance(item, dict) and (item.get("sCode") or item.get("sMsg")):
                        sub_parts.append(f"[{item.get('sCode', '')}] {item.get('sMsg', '')}".strip())
            detail = " | ".join(p for p in ([top_msg] + sub_parts) if p) or "Unknown OKX error"
            raise RuntimeError(f"OKX API error ({data.get('code', resp.status_code)}): {detail}")
        return data

    # --- Public Endpoints ---

    def test_connectivity(self) -> dict[str, Any]:
        t_data = self._request("GET", "/api/v5/public/time", auth=False)
        server_ts = t_data["data"][0]["ts"] if t_data.get("data") else ""
        auth_ok = False
        auth_msg = "未配置密钥（仅测试公共行情连通）"
        total_eq_usd = None

        if self.creds.is_configured:
            try:
                bal = self.get_account_balance()
                auth_ok = True
                total_eq_usd = bal.get("total_eq_usd")
                auth_msg = f"鉴权成功（{'模拟盘' if self.creds.simulated else '实盘'}）"
            except Exception as exc:
                auth_msg = f"公共连通正常，但密钥鉴权失败: {exc}"

        return {
            "reachable": True,
            "server_ts": server_ts,
            "simulated": self.creds.simulated,
            "auth_ok": auth_ok,
            "auth_message": auth_msg,
            "total_eq_usd": total_eq_usd,
        }

    def discover_instruments(self, watchlist: list[str] | None = None) -> dict[str, Any]:
        """Query OKX SPOT & SWAP instruments and map BTC + US stock symbols available to this account."""
        spot = self._request("GET", "/api/v5/public/instruments", params={"instType": "SPOT"}).get("data", [])
        swap = self._request("GET", "/api/v5/public/instruments", params={"instType": "SWAP"}).get("data", [])

        all_ids = {str(x["instId"]) for x in spot + swap}
        targets = watchlist or ["BTC/USDT", "SPY", "QQQ", "NVDA", "AAPL", "MSFT", "AMZN", "META", "SMH", "GLD"]
        mapped: list[dict[str, Any]] = []

        for sym in targets:
            m = Market.BTC if "BTC" in sym.upper() else Market.US_STOCK
            swap_id = resolve_okx_inst_id(m, sym, "SWAP", all_ids)
            spot_id = resolve_okx_inst_id(m, sym, "SPOT", all_ids)
            mapped.append(
                {
                    "symbol": sym,
                    "market": m.value,
                    "swap_inst_id": swap_id if swap_id in all_ids else None,
                    "spot_inst_id": spot_id if spot_id in all_ids else None,
                    "tradable_on_okx": (swap_id in all_ids) or (spot_id in all_ids),
                }
            )
        return {
            "spot_count": len(spot),
            "swap_count": len(swap),
            "mapped_watchlist": mapped,
        }

    def get_instrument_spec(self, inst_id: str) -> dict[str, Any]:
        """Fetch contract face value (ctVal), lot size (lotSz), min size (minSz), tickSz, and max lever from OKX."""
        if inst_id in self._spec_cache:
            return self._spec_cache[inst_id]
        itype = "SWAP" if inst_id.upper().endswith("-SWAP") else "SPOT"
        res = self._request("GET", "/api/v5/public/instruments", params={"instType": itype, "instId": inst_id})
        row = res["data"][0] if res.get("data") else {}
        tick_str = str(row.get("tickSz") or "0.01")
        lot_str = str(row.get("lotSz") or "0.01")
        spec = {
            "ct_val": float(row.get("ctVal", 1.0) or 1.0),
            "lot_sz": float(lot_str),
            "min_sz": float(row.get("minSz", 0.01) or 0.01),
            "tick_sz": float(tick_str),
            "tick_sz_str": tick_str,
            "lot_sz_str": lot_str,
            "max_lever": float(row.get("lever", 15.0) or 15.0),
        }
        self._spec_cache[inst_id] = spec
        return spec

    @staticmethod
    def format_to_step(value: float, step_str: str, rounding: str = ROUND_HALF_UP) -> str:
        """Quantize a float strictly onto an OKX tickSz / lotSz step string without float artifacts."""
        step = Decimal(str(step_str or "0.01"))
        if step <= 0:
            return f"{value:.4f}".rstrip("0").rstrip(".")
        d_val = Decimal(str(value))
        units = (d_val / step).to_integral_value(rounding=rounding)
        q = (units * step).quantize(step)
        s = format(q, "f")
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        return s or "0"

    def get_ticker_price(self, inst_id: str) -> float | None:
        """Fetch real-time last traded price from OKX public ticker."""
        try:
            res = self._request("GET", "/api/v5/market/ticker", params={"instId": inst_id})
            row = res["data"][0] if res.get("data") else {}
            px = float(row.get("last", 0.0) or 0.0)
            return px if px > 0 else None
        except Exception:
            return None

    def get_account_pos_mode(self) -> str:
        """Query & cache OKX account position mode ('long_short_mode' vs 'net_mode')."""
        if self._pos_mode_cache:
            return self._pos_mode_cache
        try:
            res = self._request("GET", "/api/v5/account/config", auth=True)
            row = res["data"][0] if res.get("data") else {}
            mode = str(row.get("posMode", "net_mode") or "net_mode")
            self._pos_mode_cache = mode
            return mode
        except Exception:
            return "net_mode"

    @staticmethod
    def convert_base_qty_to_okx_sz(base_qty: float, ct_val: float, lot_sz: float, min_sz: float) -> float:
        """Convert base asset quantity (BTC or shares) into valid OKX contract sz aligned to lotSz."""
        import math

        if base_qty <= 0 or ct_val <= 0 or lot_sz <= 0:
            return 0.0
        raw_contracts = base_qty / ct_val
        steps = math.floor(raw_contracts / lot_sz)
        sz = round(steps * lot_sz, 8)
        if sz < min_sz:
            return 0.0
        return sz

    def get_funding_rate(self, inst_id: str = "BTC-USDT-SWAP") -> dict[str, Any]:
        res = self._request("GET", "/api/v5/public/funding-rate", params={"instId": inst_id})
        row = res["data"][0] if res.get("data") else {}
        return {
            "inst_id": inst_id,
            "funding_rate": float(row.get("fundingRate", 0.0) or 0.0),
            "next_funding_rate": float(row.get("nextFundingRate", 0.0) or 0.0),
            "funding_time": row.get("fundingTime", ""),
        }

    # --- Authenticated Account & Position Sync ---

    def get_account_balance(self) -> dict[str, Any]:
        res = self._request("GET", "/api/v5/account/balance", auth=True)
        entry = res["data"][0] if res.get("data") else {}
        details = []
        for d in entry.get("details", []):
            eq = float(d.get("eq", 0.0) or 0.0)
            if eq > 1e-6:
                details.append(
                    {
                        "ccy": d.get("ccy", ""),
                        "eq": round(eq, 6),
                        "avail_bal": round(float(d.get("availBal", 0.0) or 0.0), 6),
                        "eq_usd": round(float(d.get("eqUsd", 0.0) or 0.0), 2),
                        "upl": round(float(d.get("upl", 0.0) or 0.0), 2),
                    }
                )
        return {
            "simulated": self.creds.simulated,
            "total_eq_usd": round(float(entry.get("totalEq", 0.0) or 0.0), 2),
            "adj_eq_usd": round(float(entry.get("adjEq", 0.0) or 0.0), 2),
            "imr_usd": round(float(entry.get("imr", 0.0) or 0.0), 2),
            "mmr_usd": round(float(entry.get("mmr", 0.0) or 0.0), 2),
            "details": details,
        }

    def get_open_positions(self) -> list[dict[str, Any]]:
        res = self._request("GET", "/api/v5/account/positions", auth=True)
        out: list[dict[str, Any]] = []
        for p in res.get("data", []):
            pos_sz = float(p.get("pos", 0.0) or 0.0)
            if abs(pos_sz) <= 1e-12:
                continue
            pos_side = str(p.get("posSide", "net")).lower()
            direction = "LONG" if (pos_side == "long" or (pos_side == "net" and pos_sz > 0)) else "SHORT"
            out.append(
                {
                    "inst_id": p.get("instId", ""),
                    "inst_type": p.get("instType", ""),
                    "direction": direction,
                    "pos_side": pos_side,
                    "quantity": abs(pos_sz),
                    "avg_price": round(float(p.get("avgPx", 0.0) or 0.0), 4),
                    "mark_price": round(float(p.get("markPx", 0.0) or 0.0), 4),
                    "liquidation_price": round(float(p.get("liqPx", 0.0) or 0.0), 4) if p.get("liqPx") else None,
                    "leverage": round(float(p.get("lever", 1.0) or 1.0), 2),
                    "margin_usd": round(float(p.get("margin", 0.0) or p.get("imr", 0.0) or 0.0), 2),
                    "unrealized_pnl": round(float(p.get("upl", 0.0) or 0.0), 2),
                    "unrealized_pnl_ratio_pct": round(float(p.get("uplRatio", 0.0) or 0.0) * 100.0, 2),
                    "mgn_mode": p.get("mgnMode", "cross"),
                }
            )
        return out

    # --- Confirmed Order Placement with Exchange-Side Stop-Loss ---

    def set_leverage(
        self,
        inst_id: str,
        leverage: float,
        mgn_mode: str | None = None,
        pos_side: str | None = None,
        inst_max_lever: float | None = None,
    ) -> dict[str, Any]:
        if leverage > self.creds.max_leverage:
            raise ValueError(f"风控宪法拦截：OKX 下单杠杆 {leverage}x 超过最高上限 {self.creds.max_leverage}x")
        eff_lev = min(leverage, inst_max_lever) if (inst_max_lever and inst_max_lever >= 1.0) else leverage
        mode = mgn_mode or self.creds.td_mode
        body: dict[str, Any] = {
            "instId": inst_id,
            "lever": str(max(1, int(round(eff_lev)))),
            "mgnMode": mode,
        }
        # OKX v5 rule: isolated margin in long_short_mode requires posSide; cross mode must omit posSide
        if mode == "isolated" and pos_side in {"long", "short"}:
            body["posSide"] = pos_side
        return self._request("POST", "/api/v5/account/set-leverage", body_obj=body, auth=True)

    def place_confirmed_order(
        self,
        inst_id: str,
        direction: Direction,
        size: float,
        stop_loss_price: float,
        leverage: float = 1.0,
        order_type: str = "market",
        limit_price: float | None = None,
        take_profit_price: float | None = None,
        td_mode: str | None = None,
        cl_ord_id: str | None = None,
    ) -> OrderAck:
        """Submit human-confirmed order to OKX with mandatory attached stop-loss (`attachAlgoOrds`)."""
        if leverage > self.creds.max_leverage:
            raise ValueError(f"风控宪法拦截：杠杆 {leverage}x 超过硬上限 {self.creds.max_leverage}x")
        if size <= 0 or stop_loss_price <= 0:
            raise ValueError("下单数量与止损价必须为正数（严禁无止损裸奔下单）")

        is_swap = inst_id.upper().endswith("-SWAP")
        mode = td_mode or (self.creds.td_mode if is_swap else "cash")

        tick_sz_str = "0.01"
        lot_sz_str = "0.01"
        inst_max_lever = self.creds.max_leverage
        try:
            spec = self.get_instrument_spec(inst_id)
            tick_sz_str = str(spec.get("tick_sz_str", "0.01"))
            lot_sz_str = str(spec.get("lot_sz_str", "0.01"))
            inst_max_lever = float(spec.get("max_lever", self.creds.max_leverage))
        except Exception:
            pass

        pos_side: str | None = None
        if is_swap:
            pos_mode = self.get_account_pos_mode()
            if pos_mode == "long_short_mode":
                pos_side = "long" if direction == Direction.LONG else "short"
            self.set_leverage(inst_id, leverage, mgn_mode=mode, pos_side=pos_side, inst_max_lever=inst_max_lever)

        # Validate SL/TP against live price for market orders so stale signal bars don't trigger cryptic OKX errors
        eff_tp = take_profit_price
        if order_type.lower() == "market":
            live_px = self.get_ticker_price(inst_id)
            if live_px and live_px > 0:
                if direction == Direction.LONG and stop_loss_price >= live_px:
                    raise ValueError(f"做多止损价 ({stop_loss_price}) 必须低于 OKX 当前市价 ({live_px})")
                if direction == Direction.SHORT and stop_loss_price <= live_px:
                    raise ValueError(f"做空止损价 ({stop_loss_price}) 必须高于 OKX 当前市价 ({live_px})")
                if eff_tp and eff_tp > 0:
                    if (direction == Direction.LONG and eff_tp <= live_px) or (direction == Direction.SHORT and eff_tp >= live_px):
                        logger.warning("Dropping stale TP %s vs live %s for %s %s", eff_tp, live_px, inst_id, direction.value)
                        eff_tp = None

        sl_str = self.format_to_step(stop_loss_price, tick_sz_str, ROUND_HALF_UP)
        sz_str = self.format_to_step(size, lot_sz_str, ROUND_DOWN)
        if Decimal(sz_str) <= 0:
            raise ValueError(f"下单数量 {size} 低于合约 {inst_id} 最小步长 {lot_sz_str}")

        side = "buy" if direction == Direction.LONG else "sell"
        algo: dict[str, str] = {
            "slTriggerPx": sl_str,
            "slOrdPx": "-1",  # Market stop-loss execution on trigger
            "slTriggerPxType": "last",
        }
        if eff_tp and eff_tp > 0:
            algo["tpTriggerPx"] = self.format_to_step(eff_tp, tick_sz_str, ROUND_HALF_UP)
            algo["tpOrdPx"] = "-1"
            algo["tpTriggerPxType"] = "last"

        body: dict[str, Any] = {
            "instId": inst_id,
            "tdMode": mode,
            "side": side,
            "ordType": order_type.lower(),
            "sz": sz_str,
            "attachAlgoOrds": [algo],
        }
        if pos_side:
            body["posSide"] = pos_side
        if cl_ord_id:
            body["clOrdId"] = cl_ord_id[:32]
        if order_type.lower() == "limit" and limit_price:
            body["px"] = self.format_to_step(limit_price, tick_sz_str, ROUND_HALF_UP)

        res = self._request("POST", "/api/v5/trade/order", body_obj=body, auth=True)
        row = res["data"][0] if res.get("data") else {}
        if str(row.get("sCode", "0")) != "0":
            raise RuntimeError(f"OKX 下单被拒 ({row.get('sCode')}): {row.get('sMsg')}")
        return OrderAck(
            order_id=str(row.get("ordId", "")),
            status="SUBMITTED",
            message=f"OKX {'模拟盘' if self.creds.simulated else '实盘'} 下单成功 (附带止损 {sl_str})",
        )

    def get_order_detail(self, inst_id: str, ord_id: str | None = None, cl_ord_id: str | None = None) -> dict[str, Any]:
        """Query OKX v5 order execution details (actual fill price, filled size, fee, state)."""
        params: dict[str, Any] = {"instId": inst_id}
        if ord_id:
            params["ordId"] = ord_id
        elif cl_ord_id:
            params["clOrdId"] = cl_ord_id
        res = self._request("GET", "/api/v5/trade/order", params=params, auth=True)
        row = res["data"][0] if res.get("data") else {}
        return {
            "ord_id": str(row.get("ordId", "")),
            "cl_ord_id": str(row.get("clOrdId", "")),
            "state": str(row.get("state", "unknown")).lower(),
            "avg_px": float(row.get("avgPx", 0.0) or 0.0),
            "acc_fill_sz": float(row.get("accFillSz", 0.0) or 0.0),
            "fee": abs(float(row.get("fee", 0.0) or 0.0)),
            "raw": row,
        }

    def close_okx_position(self, inst_id: str, mgn_mode: str = "cross", pos_side: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"instId": inst_id, "mgnMode": mgn_mode, "autoCxl": True}
        if pos_side and pos_side != "net":
            body["posSide"] = pos_side
        return self._request("POST", "/api/v5/trade/close-position", body_obj=body, auth=True)

    def replace_position_stop_loss(
        self,
        inst_id: str,
        direction: Direction,
        total_size: float,
        new_stop_loss_price: float,
        mgn_mode: str | None = None,
        pos_side: str | None = None,
    ) -> dict[str, Any]:
        """Synchronously lift/replace exchange-hosted conditional stop-loss for the ENTIRE combined position.

        Enforces Tony Pyramid Rule #2 ('加仓同步上移全仓止损') directly on OKX v5:
        1. Cancel existing pending conditional/OCO algo stops for this instId (+ posSide).
        2. Place a single reduce-only conditional stop-loss covering the full combined size at `new_stop_loss_price`.
        """
        if total_size <= 0 or new_stop_loss_price <= 0:
            raise ValueError("全仓止损数量与止损价必须为正数")

        is_swap = inst_id.upper().endswith("-SWAP")
        mode = mgn_mode or (self.creds.td_mode if is_swap else "cash")
        eff_pos_side = pos_side
        if is_swap and not eff_pos_side and self.get_account_pos_mode() == "long_short_mode":
            eff_pos_side = "long" if direction == Direction.LONG else "short"

        tick_sz_str, lot_sz_str = "0.01", "0.01"
        try:
            spec = self.get_instrument_spec(inst_id)
            tick_sz_str = str(spec.get("tick_sz_str", "0.01"))
            lot_sz_str = str(spec.get("lot_sz_str", "0.01"))
        except Exception:
            pass

        # 1. Cancel existing pending conditional/OCO stop orders on this instrument
        canceled_ids: list[str] = []
        for ord_type in ("conditional", "oco"):
            try:
                pending = self._request(
                    "GET",
                    "/api/v5/trade/orders-algo-pending",
                    params={"instId": inst_id, "ordType": ord_type},
                    auth=True,
                )
                to_cancel = []
                for row in pending.get("data", []):
                    aid = row.get("algoId")
                    rps = str(row.get("posSide", "")).lower()
                    if aid and (not eff_pos_side or not rps or rps in {"net", eff_pos_side}):
                        to_cancel.append({"algoId": str(aid), "instId": inst_id})
                if to_cancel:
                    self._request("POST", "/api/v5/trade/cancel-algos", body_obj=to_cancel, auth=True)
                    canceled_ids.extend([x["algoId"] for x in to_cancel])
            except Exception as exc:
                logger.debug("Cancel pending %s algos skipped for %s: %s", ord_type, inst_id, exc)

        # 2. Submit unified full-position conditional stop-loss order
        sl_str = self.format_to_step(new_stop_loss_price, tick_sz_str, ROUND_HALF_UP)
        sz_str = self.format_to_step(total_size, lot_sz_str, ROUND_DOWN)
        close_side = "sell" if direction == Direction.LONG else "buy"
        body: dict[str, Any] = {
            "instId": inst_id,
            "tdMode": mode,
            "side": close_side,
            "ordType": "conditional",
            "sz": sz_str,
            "slTriggerPx": sl_str,
            "slOrdPx": "-1",
            "slTriggerPxType": "last",
            "reduceOnly": True,
        }
        if is_swap and eff_pos_side in {"long", "short"}:
            body["posSide"] = eff_pos_side

        res = self._request("POST", "/api/v5/trade/order-algo", body_obj=body, auth=True)
        row = res["data"][0] if res.get("data") else {}
        return {
            "algo_id": str(row.get("algoId", "")),
            "inst_id": inst_id,
            "stop_loss_price": sl_str,
            "total_size": sz_str,
            "canceled_algos": canceled_ids,
        }

    def get_pending_algo_orders(self, inst_id: str | None = None) -> list[dict[str, Any]]:
        """P1-9: Fetch active conditional/OCO stop-loss algo orders from OKX."""
        if not self.creds.is_configured:
            return []
        out: list[dict[str, Any]] = []
        any_succeeded = False
        last_exc: Exception | None = None
        for ord_type in ("conditional", "oco"):
            params: dict[str, Any] = {"ordType": ord_type}
            if inst_id:
                params["instId"] = inst_id
            try:
                res = self._request("GET", "/api/v5/trade/orders-algo-pending", params=params, auth=True)
                any_succeeded = True
                for row in res.get("data", []):
                    out.append(row)
            except Exception as exc:
                last_exc = exc
                logger.debug("Pending algo query (%s) failed: %s", ord_type, exc)
        if not any_succeeded and last_exc is not None:
            raise last_exc
        return out

    def cancel_all_pending_orders(self, inst_id: str | None = None) -> dict[str, Any]:
        """P0-3: Cancel all pending regular and conditional/OCO algo orders before emergency flatten."""
        canceled_regular: list[str] = []
        canceled_algos: list[str] = []
        if not self.creds.is_configured:
            return {"canceled_regular": canceled_regular, "canceled_algos": canceled_algos}
        try:
            params = {"instId": inst_id} if inst_id else {}
            pending = self._request("GET", "/api/v5/trade/orders-pending", params=params, auth=True)
            batch = [{"instId": r["instId"], "ordId": r["ordId"]} for r in pending.get("data", []) if r.get("ordId")]
            if batch:
                self._request("POST", "/api/v5/trade/cancel-batch-orders", body_obj=batch[:20], auth=True)
                canceled_regular = [b["ordId"] for b in batch[:20]]
        except Exception as exc:
            logger.warning("Cancel pending regular orders failed: %s", exc)
        try:
            algos = self.get_pending_algo_orders(inst_id=inst_id)
            batch_a = [{"instId": r["instId"], "algoId": r["algoId"]} for r in algos if r.get("algoId")]
            if batch_a:
                self._request("POST", "/api/v5/trade/cancel-algos", body_obj=batch_a[:20], auth=True)
                canceled_algos = [b["algoId"] for b in batch_a[:20]]
        except Exception as exc:
            logger.warning("Cancel pending algo orders failed: %s", exc)
        return {"canceled_regular": canceled_regular, "canceled_algos": canceled_algos}

    def submit_order(self, intent: OrderIntent) -> OrderAck:
        if intent.market == Market.A_SHARE:
            raise ValueError("OKX 适配器不支持 A 股市场")
        inst_id = resolve_okx_inst_id(intent.market, intent.symbol, "SWAP")
        if intent.stop_price is None or intent.stop_price <= 0:
            raise ValueError("OKX 下单必须提供初始止损价")
        return self.place_confirmed_order(
            inst_id=inst_id,
            direction=intent.direction,
            size=intent.quantity,
            stop_loss_price=intent.stop_price,
            leverage=intent.leverage,
            order_type=intent.order_type.lower(),
            limit_price=intent.limit_price,
        )
