"""OKX v5 API adapter for BTC & OKX US-stock (tokenized spot / equity perpetuals).

Security & Risk Guardrails:
- Credentials are stored ONLY in local `.env` (gitignored), never exposed in plain text to the frontend.
- Defaults strictly to OKX Simulated/Demo Trading (`x-simulated-trading: 1`).
- Enforces configured leverage ceilings and mandatory exchange-side stop-loss (`attachAlgoOrds`) on entries.
- Supports configurable HTTP/HTTPS/SOCKS proxy for mainland networks.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import json
import logging
import math
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import requests
try:
    from curl_cffi import requests as http_client
except ImportError:  # pragma: no cover
    http_client = requests  # type: ignore[assignment]

from quant_system.core.asset_master import classify_okx_inst_market
from quant_system.core.models import Direction, Market, is_okx_swap_market
from quant_system.core.registry import execution_registry
from quant_system.execution.base import ExecutionAdapter, OrderAck, OrderIntent
from quant_system.execution.live_authority import LiveBlocked, OrderRejected, attached_stop_id, live_headers

logger = logging.getLogger(__name__)

OKX_BASE_URL = "https://www.okx.com"

# Only explicit validation/risk rejections. In particular a duplicate client ID or
# an unfamiliar error might correspond to an accepted order. Never retry it.
LIVE_DEFINITE_REJECTIONS = {"51000", "51001", "51004", "51008", "51020", "51121", "51131"}


@dataclass(repr=False)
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
            "proxy_url": "********" if self.proxy_url else "",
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
            with self.env_path.open("r", encoding="utf-8") as f:
                fcntl.flock(f, fcntl.LOCK_SH)
                lines = f.read().splitlines()
            for line in lines:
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
        cur = {}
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
                if (
                    len(val.splitlines()) > 1
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in val)
                    or val != val.strip('"').strip("'")
                ):
                    raise ValueError("配置项只能为单行")
                if field_name != "proxy_url" or val != "********":
                    cur[env_key] = val
        if "simulated" in updates and updates["simulated"] is not None:
            cur["OKX_SIMULATED"] = "true" if bool(updates["simulated"]) else "false"

        # This path is bind-mounted as a file. Preserve its inode and all non-paper lines.
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
        with os.fdopen(os.open(self.env_path, flags, 0o600), "r+", encoding="utf-8", newline="") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            original = f.read()
            unchanged = []
            live_key = os.environ.get("OKX_LIVE_API_KEY", "").strip()
            for line in original.splitlines(keepends=True):
                key, sep, value = line.partition("=")
                if sep and key.strip() == "OKX_LIVE_API_KEY":
                    live_key = value.strip().strip('"').strip("'")
                if not sep or key.strip() not in cur:
                    unchanged.append(line)
            if live_key and cur.get("OKX_API_KEY") == live_key:
                raise ValueError("模拟盘与实盘必须使用不同的密钥")
            merged = "".join(unchanged)
            if merged and not merged.endswith("\n"):
                merged += "\n"
            merged += "".join(f"{k}={v}\n" for k, v in sorted(cur.items()))
            os.fchmod(f.fileno(), 0o600)
            f.seek(0)
            f.write(merged)
            f.truncate()
            f.flush()
            os.fsync(f.fileno())
        return self.load_okx()


def resolve_okx_inst_id(
    market: Market,
    symbol: str,
    inst_type: str = "SWAP",
    available_ids: set[str] | None = None,
) -> str:
    """Map internal symbol ('BTC/USDT', 'XAU', 'CL', 'NVDA', 'SPY') strictly to OKX v5 SWAP instId.

    Enforces SWAP-only contract trading across BTC, COMMODITY, and US_STOCK (rejects SPOT).
    """
    if market == Market.A_SHARE or not is_okx_swap_market(market):
        raise ValueError(f"OKX 通道不支持市场 {market.value}")
    if inst_type.strip().upper() != "SWAP":
        raise ValueError("大宗商品、美股、BTC 在 OKX 仅允许进行永续合约交易 (SWAP)，禁止现货映射")

    sym = symbol.strip().upper()
    if sym.endswith("-SWAP"):
        return sym
    if sym.endswith("-USDT") and not sym.endswith("-SWAP"):
        sym = sym[:-5]

    if market in {Market.BTC, Market.COMMODITY} or "/" in sym:
        base = sym.replace("/USDT", "").replace("-USDT", "").replace("/USD", "")
        return f"{base}-USDT-SWAP"

    # US Stock perpetual swaps on OKX (e.g. 'NVDA-USDT-SWAP' or 'XNVDA-USDT-SWAP')
    base = sym.replace(".US", "")
    candidates = [f"{base}-USDT-SWAP", f"X{base}-USDT-SWAP"]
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
        self._live_http = None

    @contextmanager
    def live_connection(self):
        """Reuse TLS within a single protected operation. Never share credentials across requests."""
        if self.creds.simulated or self._live_http is not None:
            raise LiveBlocked("实盘访问上下文异常")
        with http_client.Session() as session:
            session.trust_env = False
            self._live_http = session
            try:
                yield
            finally:
                self._live_http = None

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
        dispatch_headers = {}
        if not self.creds.simulated and method.upper() != "GET":
            if query:
                raise LiveBlocked("实盘写入不接受额外参数")
            dispatch_headers = live_headers(self, method, path, body_obj, auth)
        # Sign only after the last live checks. Their network latency must not age the signature.
        headers = self._headers(method, request_path, body_str, auth=auth)
        headers.update(dispatch_headers)
        client = self._live_http if self._live_http is not None else http_client
        resp = client.request(
            method=method.upper(),
            url=url,
            headers=headers,
            data=body_str if body_str else None,
            proxies=self._proxies(),
            timeout=self.timeout,
            allow_redirects=False,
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
            reason = f"OKX API error ({data.get('code', resp.status_code)}): {detail}"
            if path == "/api/v5/trade/order" and method == "POST" and str(data.get("code")) == "1":
                # A timeout or malformed response does not prove a rejection.
                items = data.get("data")
                if self.creds.simulated or (
                    resp.status_code == 200
                    and isinstance(items, list)
                    and len(items) == 1
                    and str(items[0].get("sCode", "")) in LIVE_DEFINITE_REJECTIONS
                    and not items[0].get("ordId")
                    and items[0].get("clOrdId") == body_obj.get("clOrdId")
                ):
                    raise OrderRejected(reason if self.creds.simulated else "OKX 拒绝实盘委托")

            raise RuntimeError(reason)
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
        """Query OKX SWAP perpetual contracts and map BTC + Commodity + US Stock symbols available to this account."""
        swap = self._request("GET", "/api/v5/public/instruments", params={"instType": "SWAP"}).get("data", [])
        live_swaps = [x for x in swap if str(x.get("state", "live")).lower() == "live"]
        swap_ids = {str(x["instId"]) for x in live_swaps if x.get("instId")}
        commodity_catalog = sorted(
            str(x["instId"]) for x in live_swaps if str(x.get("instCategory", "")) == "4"
        )
        equity_catalog = sorted(
            str(x["instId"]) for x in live_swaps if str(x.get("instCategory", "")) == "3"
        )
        targets = watchlist or [
            "BTC/USDT", "XAU", "XAG", "CL", "BZ", "NG", "XCU", "XPT", "XPD",
            "SPY", "QQQ", "NVDA", "AAPL", "MSFT", "AMZN", "META", "TSLA", "GOOGL", "AMD",
        ]
        mapped: list[dict[str, Any]] = []

        for sym in targets:
            m, _ = classify_okx_inst_market(sym)
            swap_id = resolve_okx_inst_id(m, sym, "SWAP", swap_ids)
            mapped.append(
                {
                    "symbol": sym,
                    "market": m.value,
                    "swap_inst_id": swap_id if swap_id in swap_ids else None,
                    "spot_inst_id": None,
                    "tradable_on_okx": swap_id in swap_ids,
                }
            )
        return {
            "spot_count": 0,
            "swap_count": len(live_swaps),
            "commodity_swap_count": len(commodity_catalog),
            "equity_swap_count": len(equity_catalog),
            "commodity_swaps": commodity_catalog,
            "mapped_watchlist": mapped,
        }

    def invalidate_spec(self, inst_id: str) -> None:
        self._spec_cache.pop(inst_id, None)

    def get_instrument_spec(self, inst_id: str) -> dict[str, Any]:
        """Fetch contract face value (ctVal), lot size (lotSz), min size (minSz), tickSz, and max lever from OKX."""
        if inst_id in self._spec_cache:
            return self._spec_cache[inst_id]
        itype = "SWAP" if inst_id.upper().endswith("-SWAP") else "SPOT"
        res = self._request("GET", "/api/v5/public/instruments", params={"instType": itype, "instId": inst_id})
        row = res["data"][0] if res.get("data") else {}
        required = ["tickSz", "lotSz", "minSz"]
        if itype == "SWAP":
            required.extend(["ctVal", "lever"])
        if row.get("instId", inst_id) != inst_id or any(
            not row.get(k) or not math.isfinite(float(row[k])) or float(row[k]) <= 0 for k in required
        ):
            raise ValueError(f"{inst_id} 合约规格缺失或无效")
        tick_str = str(row["tickSz"])
        lot_str = str(row["lotSz"])
        spec = {
            "ct_val": float(row["ctVal"]) if itype == "SWAP" else 1.0,
            "lot_sz": float(lot_str),
            "min_sz": float(row["minSz"]),
            "tick_sz": float(tick_str),
            "tick_sz_str": tick_str,
            "lot_sz_str": lot_str,
            "max_lever": float(row.get("lever", 15.0) or 15.0),
            "inst_id": row.get("instId"),
            "inst_type": row.get("instType"),
            "category": str(row.get("instCategory") or ""),
            "inst_family": row.get("instFamily"),
            "fee_group": str(row.get("groupId") or ""),
            "state": row.get("state"),
            "settle_ccy": row.get("settleCcy"),
            "ct_type": row.get("ctType"),
            "ct_mult": row.get("ctMult"),
            "ct_val_ccy": row.get("ctValCcy"),
            "max_limit": row.get("maxLmtSz"),
            "max_market": row.get("maxMktSz"),
            "max_stop": row.get("maxStopSz"),
        }
        self._spec_cache[inst_id] = spec
        return spec

    @staticmethod
    def format_to_step(value: float, step_str: str, rounding: str = ROUND_HALF_UP) -> str:
        """Quantize a float strictly onto an OKX tickSz / lotSz step string without float artifacts."""
        step = Decimal(str(step_str or "0.01"))
        if not step.is_finite() or step <= 0:
            raise ValueError("无效的价格或数量步长")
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

    def get_orderbook_top(self, inst_id: str, depth: int = 5) -> dict[str, Any] | None:
        """Fetch top-N bid/ask book levels and compute spread_bps & top-of-book depth for slippage protection."""
        # If a test double overrides `get_ticker_price` without overriding `_request` or `get_orderbook_top`,
        # do not make unmocked live network calls to OKX public books.
        if (
            type(self) is not OKXExecutionAdapter
            and type(self).get_orderbook_top is OKXExecutionAdapter.get_orderbook_top
            and type(self)._request is OKXExecutionAdapter._request
        ):
            return None
        try:
            res = self._request("GET", "/api/v5/market/books", params={"instId": inst_id, "sz": str(max(1, depth))})
            row = res["data"][0] if res.get("data") else {}
            bids = row.get("bids") or []
            asks = row.get("asks") or []
            if not bids or not asks:
                return None
            bid1 = float(bids[0][0])
            ask1 = float(asks[0][0])
            if bid1 <= 0 or ask1 <= 0 or ask1 < bid1:
                return None
            mid = 0.5 * (bid1 + ask1)
            spread_bps = ((ask1 - bid1) / mid) * 10000.0 if mid > 0 else 0.0
            bid_contracts = sum(float(b[1]) for b in bids[:depth] if len(b) >= 2)
            ask_contracts = sum(float(a[1]) for a in asks[:depth] if len(a) >= 2)
            return {
                "inst_id": inst_id,
                "bid1": bid1,
                "ask1": ask1,
                "mid": round(mid, 6),
                "spread_bps": round(spread_bps, 2),
                "bids": [(float(px), float(sz)) for px, sz, *_ in bids[:depth]],
                "asks": [(float(px), float(sz)) for px, sz, *_ in asks[:depth]],
                "bid_depth_contracts": round(bid_contracts, 4),
                "ask_depth_contracts": round(ask_contracts, 4),
                "ts": row.get("ts"),
            }
        except Exception:
            return None

    @classmethod
    def compute_protected_limit_price(
        cls,
        direction: Direction,
        ref_or_touch_price: float,
        *,
        slippage_bps: float = 15.0,
        tick_sz_str: str = "0.01",
    ) -> float:
        """Compute marketable limit collar price capped at `slippage_bps` from touch/reference price."""
        collar = max(0.0, float(slippage_bps)) / 10000.0
        raw = ref_or_touch_price * (1.0 + collar) if direction == Direction.LONG else ref_or_touch_price * (1.0 - collar)
        rounding = ROUND_DOWN if direction == Direction.LONG else ROUND_HALF_UP
        return float(cls.format_to_step(max(raw, 1e-8), tick_sz_str or "0.01", rounding=rounding))

    def get_live_account(self) -> dict[str, Any]:
        """Read the exact trading identity. Do not send the raw UID or permissions to the UI."""
        rows = self._request("GET", "/api/v5/account/config", auth=True).get("data")
        if not isinstance(rows, list) or len(rows) != 1:
            raise ValueError("无法确认 OKX 账户")
        row = rows[0]
        mode = row.get("posMode")
        uid = str(row.get("uid") or "").strip()
        if self.creds.simulated or not uid or mode not in {"net_mode", "long_short_mode"}:
            raise ValueError("无法确认实盘身份或持仓模式")
        self._pos_mode_cache = mode
        return {
            "account": hashlib.sha256(uid.encode()).hexdigest(),
            "mode": mode,
            "permission": str(row.get("perm") or ""),
            "level": str(row.get("acctLv") or ""),
            "auto_loan": row.get("autoLoan"),
            "role": str(row.get("roleType") or ""),
        }

    def live_entry_terms(self, inst_id: str, direction: Direction, limit: float) -> dict[str, float]:
        """Account eligibility, isolated 1x directional buying power and actual fee tier."""
        if (
            self.creds.simulated
            or self.creds.td_mode != "isolated"
            or direction not in (Direction.LONG, Direction.SHORT)
        ):
            raise LiveBlocked("无法核实实盘账户规格")

        def single(path, params):
            rows = self._request("GET", "/api/v5/account/" + path, params=params, auth=True).get("data")
            if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                raise LiveBlocked("当前实盘账户的合约、费率或可交易额度无法核实")
            return rows[0]

        spec = self.get_instrument_spec(inst_id)
        item = single("instruments", {"instType": "SWAP", "instId": inst_id})
        if (
            item.get("instId") != inst_id
            or item.get("instType") != "SWAP"
            or item.get("state") != "live"
            or item.get("settleCcy") != "USDT"
            or item.get("ctType") != "linear"
            or item.get("instFamily") != inst_id.removesuffix("-SWAP")
            or item["instFamily"] != spec["inst_family"]
            or item.get("ctValCcy") != spec["ct_val_ccy"]
            or str(item.get("instCategory")) != spec["category"]
            or any(
                Decimal(str(item.get(key) or 0)) != Decimal(str(spec[normalized]))
                for key, normalized in (
                    ("ctVal", "ct_val"),
                    ("lotSz", "lot_sz"),
                    ("minSz", "min_sz"),
                    ("tickSz", "tick_sz_str"),
                    ("ctMult", "ct_mult"),
                )
            )
        ):
            raise LiveBlocked("该账户不可交易此合约，或合约规格与公开目录不一致")
        group = spec["fee_group"]
        if not group.isdigit() or (item.get("groupId") not in (None, "") and str(item["groupId"]) != group):
            raise LiveBlocked("实盘合约费率组未核实")
        fees = single("trade-fee", {"instType": "SWAP", "groupId": group})
        tiers = [r for r in fees.get("feeGroup", []) if str(r.get("groupId")) == group]
        if fees.get("instType") != "SWAP" or len(tiers) != 1 or tiers[0].get("taker") in (None, ""):
            raise LiveBlocked("无法确定该合约的实盘吃单费率")
        rate = float(tiers[0]["taker"])
        cap = single(
            "max-size",
            {
                "instId": inst_id,
                "tdMode": "isolated",
                "leverage": "1",
                "px": self.format_to_step(limit, spec["tick_sz_str"]),
            },
        )
        available = float(cap.get("maxBuy" if direction == Direction.LONG else "maxSell") or 0)
        if (
            cap.get("instId") != inst_id
            or not math.isfinite(rate)
            or abs(rate) >= 1
            or not math.isfinite(available)
            or available <= 0
        ):
            raise LiveBlocked("当前方向无可开张数或账户额度异常")
        return {"max_contracts": available, "taker_cost": max(0, -rate)}

    def get_mark_quote(self, inst_id: str) -> dict[str, float]:
        rows = self._request(
            "GET", "/api/v5/public/mark-price", params={"instType": "SWAP", "instId": inst_id}
        ).get("data")
        if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("instId") != inst_id:
            raise ValueError("标记价格与合约不匹配")
        return {"price": float(rows[0]["markPx"]), "ts": float(rows[0]["ts"])}

    def get_account_pos_mode(self) -> str:
        """Query & cache OKX account position mode ('long_short_mode' vs 'net_mode')."""
        if self._pos_mode_cache:
            return self._pos_mode_cache
        res = self._request("GET", "/api/v5/account/config", auth=True)
        row = res["data"][0] if res.get("data") else {}
        mode = row.get("posMode")
        if mode not in {"long_short_mode", "net_mode"}:
            raise ValueError("无法确认账户持仓模式")
        self._pos_mode_cache = mode
        return mode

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
        if not self.creds.simulated and (not isinstance(res.get("data"), list) or len(res["data"]) != 1):
            raise ValueError("实盘余额回报缺失或不唯一")
        entry = res["data"][0] if res.get("data") else {}

        def value(row, key, precision):
            amount = float(row.get(key) or 0)
            if self.creds.simulated:
                return round(amount, precision)
            if not math.isfinite(amount):
                raise ValueError("实盘账户金额无效")
            return amount

        details = []
        for d in entry.get("details", []):
            eq = float(d.get("eq") or 0)
            if not self.creds.simulated and not math.isfinite(eq):
                raise ValueError("实盘币种权益无效")
            # A zero-equity currency can still have a liability. Keep all live rows.
            if eq > 1e-6 or not self.creds.simulated:
                details.append(
                    {
                        "ccy": d.get("ccy", ""),
                        "eq": round(eq, 6) if self.creds.simulated else eq,
                        "avail_bal": value(d, "availBal", 6),
                        "eq_usd": value(d, "eqUsd", 2),
                        **(
                            {}
                            if self.creds.simulated
                            else {
                                "cash_bal": value(d, "cashBal", 6),
                                "liability": None if d.get("liab") in ("", None) else value(d, "liab", 6),
                                "borrow_frozen": value(d, "borrowFroz", 6),
                                "strategy_equity": value(d, "stgyEq", 6),
                            }
                        ),
                        "upl": round(float(d.get("upl", 0.0) or 0.0), 2),
                    }
                )
        return {
            "simulated": self.creds.simulated,
            "total_eq_usd": value(entry, "totalEq", 2),
            "adj_eq_usd": round(float(entry.get("adjEq", 0.0) or 0.0), 2),
            "imr_usd": round(float(entry.get("imr", 0.0) or 0.0), 2),
            "mmr_usd": round(float(entry.get("mmr", 0.0) or 0.0), 2),
            "details": details,
        }

    def get_open_positions(self) -> list[dict[str, Any]]:
        res = self._request("GET", "/api/v5/account/positions", auth=True)
        out: list[dict[str, Any]] = []
        if not isinstance(res.get("data"), list):
            raise RuntimeError("OKX 持仓列表无效")
        for p in res["data"]:
            pos_sz = float(p["pos"])
            if pos_sz == 0 or (self.creds.simulated and abs(pos_sz) <= 1e-12):
                continue
            pos_side = str(p.get("posSide", "net")).lower()
            if not self.creds.simulated and (
                not math.isfinite(pos_sz)
                or p.get("posSide") not in {"long", "short", "net"}
                or (pos_side != "net" and pos_sz < 0)
                or p.get("instType") != "SWAP"
                or any(
                    not math.isfinite(float(p.get(field) or 0))
                    for field in ("markPx", "avgPx", "liqPx", "lever", "liqPenalty")
                )
                or not p.get("instId")
                or p.get("mgnMode") not in {"cross", "isolated"}
            ):
                raise ValueError("交易所持仓信息不完整")
            direction = "LONG" if (pos_side == "long" or (pos_side == "net" and pos_sz > 0)) else "SHORT"
            out.append(
                {
                    "inst_id": p.get("instId", ""),
                    "inst_type": p.get("instType", ""),
                    "direction": direction,
                    "pos_side": pos_side,
                    "quantity": abs(pos_sz),
                    "avg_price": float(p.get("avgPx") or 0),
                    "mark_price": float(p.get("markPx") or 0),
                    "liquidation_price": float(p["liqPx"]) if p.get("liqPx") else None,
                    "liquidation_penalty": float(p.get("liqPenalty") or 0),
                    "venue_position_id": str(p.get("posId") or ""),
                    "opened_at_ms": str(p.get("cTime") or ""),
                    "leverage": float(p.get("lever") or (1 if self.creds.simulated else 0)),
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
        if not is_swap:
            raise ValueError(f"风控宪法拦截：大宗商品、美股与 BTC 在 OKX 仅允许进行永续合约交易 (SWAP)，已拒绝现货委托 ({inst_id})")
        mode = td_mode or self.creds.td_mode

        spec = self.get_instrument_spec(inst_id)
        tick_sz_str, lot_sz_str = spec["tick_sz_str"], spec["lot_sz_str"]
        inst_max_lever = float(spec["max_lever"])

        pos_side: str | None = None
        if is_swap:
            pos_mode = self.get_account_pos_mode()
            if pos_mode == "long_short_mode":
                pos_side = "long" if direction == Direction.LONG else "short"


        # Validate SL/TP against live price for market orders so stale signal bars don't trigger cryptic OKX errors
        eff_tp = take_profit_price
        if order_type.lower() == "market":
            live_px = self.get_ticker_price(inst_id)
            if not live_px or not math.isfinite(live_px) or live_px <= 0:
                raise ValueError("无法核实最新行情")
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
            "slTriggerPxType": "last" if self.creds.simulated else "mark",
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
            algo["attachAlgoClOrdId"] = (
                "QSL" + uuid.uuid4().hex[:26] if self.creds.simulated else attached_stop_id(cl_ord_id)
            )
        if order_type.lower() in {"limit", "fok"} and limit_price:
            body["px"] = self.format_to_step(limit_price, tick_sz_str, ROUND_HALF_UP)

        if is_swap:
            try:
                lev = self.set_leverage(
                    inst_id, leverage, mgn_mode=mode, pos_side=pos_side, inst_max_lever=inst_max_lever
                )
            except Exception as exc:
                if self.creds.simulated or isinstance(exc, LiveBlocked):
                    raise
                raise LiveBlocked("逐仓杠杆设置未能确认，未发送开仓委托") from exc
            if not self.creds.simulated:
                rows = lev.get("data")
                if (
                    not isinstance(rows, list)
                    or len(rows) != 1
                    or rows[0].get("instId") != inst_id
                    or rows[0].get("mgnMode") != "isolated"
                    or str(rows[0].get("lever")) not in {"1", "1.0"}
                    or (pos_side and rows[0].get("posSide") != pos_side)
                ):
                    raise LiveBlocked("逐仓 1 倍未获确认，未发送开仓委托")
        res = self._request("POST", "/api/v5/trade/order", body_obj=body, auth=True)
        row = res["data"][0] if res.get("data") else {}
        if not self.creds.simulated and (len(res.get("data") or []) != 1 or row.get("clOrdId") != cl_ord_id):
            raise RuntimeError("无法确认实盘委托回报")
        if row.get("sCode") is None:
            raise RuntimeError("下单回报缺失，请查询原委托")
        if str(row["sCode"]) != "0":
            if not self.creds.simulated and (
                row.get("ordId") or str(row.get("sCode")) not in LIVE_DEFINITE_REJECTIONS
            ):
                raise RuntimeError("实盘委托结果待核对")
            if not self.creds.simulated:
                raise OrderRejected("交易所拒绝了实盘委托")
            raise OrderRejected(f"OKX 下单被拒 ({row.get('sCode')}): {row.get('sMsg')}")
        if not row.get("ordId"):
            raise RuntimeError("缺少交易所委托编号，请查询原委托")
        return OrderAck(
            order_id=str(row["ordId"]),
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
        if not self.creds.simulated and (not isinstance(res.get("data"), list) or len(res["data"]) != 1):
            raise ValueError("实盘回报缺失或不唯一")
        row = res["data"][0] if res.get("data") else {}
        return {
            "ord_id": str(row.get("ordId", "")),
            "cl_ord_id": str(row.get("clOrdId", "")),
            "state": str(row.get("state", "unknown")).lower(),
            "avg_px": float(row.get("avgPx", 0.0) or 0.0),
            "acc_fill_sz": float(row.get("accFillSz", 0.0) or 0.0),
            # Paid costs are positive in the order ledger, rebates negative. History
            # retains the exchange convention (fee deducted is a negative cash flow).
            "fee": (
                abs(float(row.get("fee", 0.0) or 0.0))
                if self.creds.simulated
                else -float(row.get("fee", 0.0) or 0.0)
            ),
            "raw": row,
        }

    def get_entry_fills(self, inst_id: str, order_id: str) -> list[dict]:
        params = {"instType": "SWAP", "instId": inst_id, "ordId": order_id, "limit": "100"}
        for endpoint in ("fills", "fills-history"):
            rows = self._request("GET", "/api/v5/trade/" + endpoint, params=params, auth=True).get("data")
            if not isinstance(rows, list):
                raise ValueError("开仓成交明细不可用")
            if rows:
                return rows
        return []

    def get_exit_bills(self, inst_id: str, opened_ms: int, closed_ms: int) -> list[dict]:
        """Read the bounded position window, without caching balances or accepting a truncated page."""
        if not inst_id.endswith("-USDT-SWAP") or not 0 < opened_ms <= closed_ms:
            raise ValueError("账单查询范围异常")
        params = {
            "instType": "SWAP", "instId": inst_id, "limit": "100",
            "begin": str(opened_ms - 5000), "end": str(closed_ms + 30000),
        }
        rows, seen = [], set()
        for _ in range(8):
            page = self._request(
                "GET", "/api/v5/account/bills-archive", params=dict(params), auth=True
            ).get("data")
            if not isinstance(page, list) or len(page) > 100:
                raise ValueError("实盘账单查询失败")
            for row in page:
                key = row.get("billId")
                if not isinstance(key, str) or not key.isdigit() or key in seen:
                    raise ValueError("实盘账单分页重复或缺号")
                seen.add(key)
                rows.append(row)
            if len(page) < 100:
                return rows
            params["after"] = page[-1]["billId"]
        raise ValueError("实盘账单过多，需单独核实完整性")

    def get_exit_evidence(self, inst_id: str, order_id: str):
        fills=self._request("GET","/api/v5/trade/fills-history",
            params={"instType":"SWAP","instId":inst_id,"ordId":order_id},auth=True)["data"]
        history=self._request("GET","/api/v5/account/positions-history",
            params={"instType":"SWAP","instId":inst_id},auth=True)["data"]
        return fills,history

    def close_okx_position(
        self,
        inst_id: str,
        mgn_mode: str = "cross",
        pos_side: str | None = None,
        *,
        requested_qty: float | None = None,
        direction: Direction | None = None,
        client_id: str | None = None,
    ) -> dict[str, Any]:
        if not self.creds.simulated:
            # Size-bounded close. Never cancel existing protection or close a larger position.
            if (
                not client_id
                or not requested_qty
                or not direction
                or mgn_mode != "isolated"
                or pos_side not in {"net", direction.value.lower()}
            ):
                raise LiveBlocked("实盘平仓参数不完整")
            spec = self.get_instrument_spec(inst_id)
            payload = {
                "instId": inst_id,
                "tdMode": "isolated",
                "clOrdId": client_id,
                "ordType": "market",
                "side": "sell" if direction == Direction.LONG else "buy",
                "sz": self.format_to_step(requested_qty, spec["lot_sz_str"], ROUND_DOWN),
            }
            if pos_side == "net":
                payload["reduceOnly"] = True
            else:
                payload["posSide"] = pos_side
            res = self._request("POST", "/api/v5/trade/order", body_obj=payload, auth=True)
            rows = res.get("data")
            if (
                isinstance(rows, list)
                and len(rows) == 1
                and rows[0].get("clOrdId") == client_id
                and str(rows[0].get("sCode")) in LIVE_DEFINITE_REJECTIONS
                and not rows[0].get("ordId")
            ):
                raise OrderRejected("交易所拒绝了实盘平仓")
            if (
                not isinstance(rows, list)
                or len(rows) != 1
                or rows[0].get("clOrdId") != client_id
                or str(rows[0].get("sCode")) != "0"
                or not rows[0].get("ordId")
            ):
                raise RuntimeError("平仓受理状态待核实")
            return res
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

        Verify replacement before retiring managed stops. Never cancel unrelated orders.
        """
        if total_size <= 0 or new_stop_loss_price <= 0:
            raise ValueError("全仓止损数量与止损价必须为正数")

        is_swap = inst_id.upper().endswith("-SWAP")
        mode = mgn_mode or (self.creds.td_mode if is_swap else "cash")
        eff_pos_side = pos_side
        if is_swap and not eff_pos_side and self.get_account_pos_mode() == "long_short_mode":
            eff_pos_side = "long" if direction == Direction.LONG else "short"

        spec = self.get_instrument_spec(inst_id)
        tick_sz_str = spec["tick_sz_str"]
        lot_sz_str = spec["lot_sz_str"]
        def verify_position():
            matches = [p for p in self.get_open_positions() if p["inst_id"] == inst_id
                       and p["direction"] == direction.value and p["mgn_mode"] == mode
                       and p["pos_side"] == (eff_pos_side or "net")]
            if len(matches) != 1 or Decimal(str(matches[0]["quantity"])) != Decimal(str(total_size)):
                raise RuntimeError("交易所持仓与全仓保护数量不符，保留原止损")

        verify_position()
        previous = self.get_pending_algo_orders(inst_id)
        close_side = "sell" if direction == Direction.LONG else "buy"
        old = [r for r in previous if r.get("instId") == inst_id and r.get("side") == close_side
               and r.get("posSide", "net") == (eff_pos_side or "net") and r.get("tdMode") == mode
               and str(r.get("algoClOrdId", "")).startswith("QSL") and r.get("algoId") and r.get("slTriggerPx")]
        sl_str = self.format_to_step(new_stop_loss_price, tick_sz_str, ROUND_HALF_UP)
        sz_str = self.format_to_step(total_size, lot_sz_str, ROUND_DOWN)
        if Decimal(sz_str) <= 0 or Decimal(sz_str) != Decimal(str(total_size)) or Decimal(sl_str) <= 0:
            raise ValueError("保护数量或止损价格不符合合约步长")
        for stop in old:
            prior = Decimal(stop["slTriggerPx"])
            if (Decimal(sl_str) < prior if direction == Direction.LONG else Decimal(sl_str) > prior):
                raise ValueError("已有保护止损禁止放宽")
        body: dict[str, Any] = {
            "algoClOrdId": "QSL" + uuid.uuid4().hex[:26],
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
        if not row.get("algoId") or str(row.get("sCode")) != "0":
            raise RuntimeError("新止损未获确认，保留原保护")
        active = self.get_pending_algo_orders(inst_id)
        if not any(r.get("algoId") == row["algoId"] and r.get("state") == "live"
                   and r.get("instId") == inst_id and r.get("side") == close_side
                   and r.get("posSide", "net") == (eff_pos_side or "net") and r.get("tdMode") == mode
                   and ((eff_pos_side or "net") != "net" or str(r.get("reduceOnly")).lower() == "true")
                   and Decimal(r["sz"]) == Decimal(sz_str) and Decimal(r["slTriggerPx"]) == Decimal(sl_str)
                   for r in active):
            raise RuntimeError("未查到足量新保护，保留原保护并复核")
        verify_position()
        canceled_ids = self._cancel_batches(old, algo=True)
        if canceled_ids and any(r["algoId"] in canceled_ids for r in self.get_pending_algo_orders(inst_id)):
            raise RuntimeError("原保护仍在场，请复核")
        return {
            "algo_id": str(row.get("algoId", "")),
            "inst_id": inst_id,
            "stop_loss_price": sl_str,
            "total_size": sz_str,
            "canceled_algos": canceled_ids,
        }

    def _pending_pages(self, inst_id: str | None, kind: str | None = None) -> list[dict]:
        if not self.creds.is_configured:
            raise RuntimeError("未配置 OKX")
        path = "/api/v5/trade/orders-algo-pending" if kind else "/api/v5/trade/orders-pending"
        id_key = "algoId" if kind else "ordId"
        params = {"limit": "100"}
        if inst_id:
            params["instId"] = inst_id
        if kind:
            params["ordType"] = kind
        rows = []
        seen = set()
        while True:
            page = self._request("GET", path, params=dict(params), auth=True).get("data")
            if not isinstance(page, list):
                raise RuntimeError("无法确认委托列表")
            for row in page:
                if not row.get(id_key) or not row.get("instId") or row[id_key] in seen:
                    raise RuntimeError("委托分页数据缺失或重复")
                seen.add(row[id_key])
                rows.append(row)
            if len(page) < 100:
                return rows
            params["after"] = page[-1][id_key]

    def get_pending_orders(self, inst_id: str | None = None) -> list[dict]:
        return self._pending_pages(inst_id)

    def get_pending_algo_orders(self, inst_id: str | None = None) -> list[dict]:
        if not self.creds.simulated:
            # OKX permits this combination. Leave room for the final check and post-fill audit.
            return self._pending_pages(inst_id, "conditional,oco")
        return [row for kind in ("conditional", "oco") for row in self._pending_pages(inst_id, kind)]

    def all_pending_algos(self, inst_id: str | None = None) -> list[dict]:
        kinds = ("trigger", "move_order_stop", "iceberg", "twap", "chase", "smart_iceberg")
        return self.get_pending_algo_orders(inst_id) + [
            row for kind in kinds for row in self._pending_pages(inst_id, kind)
        ]

    def _cancel_batches(self, rows: list[dict], *, algo: bool) -> list[str]:
        key = "algoId" if algo else "ordId"
        path = "/api/v5/trade/cancel-algos" if algo else "/api/v5/trade/cancel-batch-orders"
        limit = 10 if algo else 20
        accepted = []
        for i in range(0, len(rows), limit):
            batch = [{"instId": row["instId"], key: row[key]} for row in rows[i:i+limit]]
            response = self._request("POST", path, body_obj=batch, auth=True)
            successes = {r[key] for r in response["data"] if str(r.get("sCode")) == "0"}
            if successes != {r[key] for r in batch}:
                raise RuntimeError("撤单回报不完整或存在失败")
            accepted.extend(row[key] for row in batch)
        return accepted

    def cancel_all_pending_orders(self, inst_id: str | None = None, *, preserve_protection: bool = False) -> dict:
        regular = self.get_pending_orders(inst_id)
        algos = self.all_pending_algos(inst_id)
        if preserve_protection:
            def opens_risk(row):
                if str(row.get("reduceOnly")).lower() == "true" or row.get("closeFraction") == "1":
                    return False
                return (row.get("posSide"), row.get("side")) not in {("long", "sell"), ("short", "buy")}
            regular = [r for r in regular if opens_risk(r)]
            algos = [r for r in algos if opens_risk(r)]
        return {"canceled_regular": self._cancel_batches(regular, algo=False),
                "canceled_algos": self._cancel_batches(algos, algo=True)}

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
