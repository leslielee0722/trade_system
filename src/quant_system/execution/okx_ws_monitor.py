"""OKX v5 Dual-Endpoint Authenticated WebSocket Event Listener (`/ws/v5/private` + `/ws/v5/business`).

F37 / T31–T33 / T39 hardening:
- Independently tracks the two OKX v5 port-443 endpoints:
  - `private` (`/ws/v5/private`): `orders`, `positions`
  - `business` (`/ws/v5/business`): `orders-algo` (conditional / stop-loss algo triggers)
- Records per-endpoint login status, explicit `event="subscribe"` channel acknowledgements,
  subscription rejections (`event="error"`), `last_heartbeat_at_utc`, `reconnect_count`, and `last_reconnect_result`.
- Marks the affected endpoint and overall WebSocket state `DEGRADED` whenever any required channel
  (`orders`, `positions`, or `orders-algo`) is rejected, unsubscribed, or disconnected — NEVER inferring
  `orders-algo` readiness from `private` login alone.
- Deduplicates duplicate order/fill/algo/position pushes across reconnects so identical fills/triggers
  are processed strictly once, while keeping 2-minute REST `ops.watch` reconciliation active independently.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import datetime, timezone
import json
import logging
import threading
import time
from typing import Any, Callable

from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter

logger = logging.getLogger(__name__)

OKX_WS_PRIVATE_LIVE = "wss://ws.okx.com/ws/v5/private"
OKX_WS_PRIVATE_DEMO = "wss://wspap.okx.com/ws/v5/private"
OKX_WS_BUSINESS_LIVE = "wss://ws.okx.com/ws/v5/business"
OKX_WS_BUSINESS_DEMO = "wss://wspap.okx.com/ws/v5/business"

PRIVATE_REQUIRED_CHANNELS = ("orders", "positions")
BUSINESS_REQUIRED_CHANNELS = ("orders-algo",)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_ws_login_payload(creds: OKXCredentials, *, timestamp_sec: int | None = None) -> dict[str, Any]:
    """Construct OKX v5 WebSocket HMAC-SHA256 login frame (`timestamp + 'GET' + '/users/self/verify'`)."""
    ts = str(int(timestamp_sec if timestamp_sec is not None else time.time()))
    sign = OKXExecutionAdapter.build_signature(creds.api_secret, ts, "GET", "/users/self/verify", "")
    return {
        "op": "login",
        "args": [
            {
                "apiKey": creds.api_key.strip(),
                "passphrase": creds.passphrase.strip(),
                "timestamp": ts,
                "sign": sign,
            }
        ],
    }


def build_ws_subscribe_payload() -> dict[str, Any]:
    """OKX v5 `/ws/v5/private` channels (`orders`, `positions`; `orders-algo` lives on `/ws/v5/business`)."""
    return {
        "op": "subscribe",
        "args": [
            {"channel": "orders", "instType": "SWAP"},
            {"channel": "positions", "instType": "SWAP"},
        ],
    }


def build_ws_business_subscribe_payload() -> dict[str, Any]:
    """OKX v5 `/ws/v5/business` channel for conditional / stop-loss algo order pushes (`orders-algo`)."""
    return {
        "op": "subscribe",
        "args": [
            {"channel": "orders-algo", "instType": "SWAP"},
        ],
    }


def _make_endpoint_record(endpoint_key: str, required_channels: tuple[str, ...]) -> dict[str, Any]:
    return {
        "endpoint": "/ws/v5/business" if endpoint_key == "business" else "/ws/v5/private",
        "connected": False,
        "logged_in": False,
        "required_channels": list(required_channels),
        "subscribed_channels": [],
        "rejected_channels": {},
        "channel_state": "UNCONFIGURED",
        "last_login_at_utc": None,
        "last_heartbeat_at_utc": None,
        "last_event_at_utc": None,
        "events_received": 0,
        "reconnect_count": 0,
        "last_reconnect_result": None,
        "last_error": None,
    }


def _canonical_event_key(channel: str, item: dict[str, Any]) -> str:
    if channel == "orders":
        oid = str(item.get("ordId") or item.get("clOrdId") or "")
        tid = str(item.get("tradeId") or item.get("fillTime") or "")
        acc = str(item.get("accFillSz") or item.get("fillSz") or "0")
        st = str(item.get("state") or "")
        ut = str(item.get("uTime") or "")
        return f"orders:{oid}:{tid}:{acc}:{st}:{ut}"
    if channel == "orders-algo":
        aid = str(item.get("algoId") or item.get("algoClOrdId") or "")
        st = str(item.get("state") or "")
        asz = str(item.get("actualSz") or item.get("sz") or "")
        ut = str(item.get("uTime") or item.get("triggerTime") or "")
        return f"orders-algo:{aid}:{st}:{asz}:{ut}"
    if channel == "positions":
        inst = str(item.get("instId") or "")
        pside = str(item.get("posSide") or "net")
        pos = str(item.get("pos") or "0")
        avg = str(item.get("avgPx") or "")
        ut = str(item.get("uTime") or "")
        return f"positions:{inst}:{pside}:{pos}:{avg}:{ut}"
    return f"{channel}:{json.dumps(item, sort_keys=True, ensure_ascii=False)}"


class OKXPrivateWSMonitor:
    """Background daemon thread listening to OKX v5 Private & Business WebSocket events with auto-reconnect."""

    def __init__(
        self,
        creds_loader: Callable[[], OKXCredentials],
        on_private_event: Callable[[str, dict[str, Any]], None],
        *,
        min_callback_interval_sec: float = 2.0,
        max_dedup_keys: int = 2048,
    ) -> None:
        self._creds_loader = creds_loader
        self._on_event = on_private_event
        self._min_interval = min_callback_interval_sec
        self._max_dedup_keys = max(64, int(max_dedup_keys))
        self._seen_events: OrderedDict[str, str] = OrderedDict()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_callback_mono = 0.0
        self._endpoints: dict[str, dict[str, Any]] = {
            "private": _make_endpoint_record("private", PRIVATE_REQUIRED_CHANNELS),
            "business": _make_endpoint_record("business", BUSINESS_REQUIRED_CHANNELS),
        }
        self._state: dict[str, Any] = {
            "enabled": False,
            "simulated": True,
            "events_received": 0,
            "unique_events_processed": 0,
            "duplicate_events_dropped": 0,
            "last_event_at_utc": None,
            "last_channel": None,
            "last_notice": None,
            "last_error": None,
        }
        self._recompute_aggregate_state()

    def _recompute_endpoint_channel_state(self, ep: dict[str, Any]) -> None:
        req = set(ep["required_channels"])
        sub = set(ep["subscribed_channels"])
        rej = ep["rejected_channels"]
        if rej:
            ep["channel_state"] = "DEGRADED"
        elif ep["logged_in"]:
            if req.issubset(sub):
                ep["channel_state"] = "READY"
            else:
                ep["channel_state"] = "LOGGED_IN_AWAITING_SUB"
        elif ep["channel_state"] not in {"UNCONFIGURED", "CONNECTING", "AUTH_FAILED", "DEGRADED", "DISCONNECTED"}:
            ep["channel_state"] = "DISCONNECTED"

    def _recompute_aggregate_state(self) -> None:
        priv = self._endpoints["private"]
        biz = self._endpoints["business"]
        self._recompute_endpoint_channel_state(priv)
        self._recompute_endpoint_channel_state(biz)

        priv_ready = priv["channel_state"] == "READY"
        biz_ready = biz["channel_state"] == "READY"
        all_ready = priv_ready and biz_ready

        any_rejected = bool(priv["rejected_channels"] or biz["rejected_channels"])
        priv_fault = priv["channel_state"] in {"DEGRADED", "AUTH_FAILED", "DISCONNECTED"}
        biz_fault = biz["channel_state"] in {"DEGRADED", "AUTH_FAILED", "DISCONNECTED"}

        if all_ready:
            ws_health = "READY_ALL_SUBSCRIBED"
            degraded = False
        elif any_rejected or (priv_ready and not biz_ready) or (biz_ready and not priv_ready):
            degraded = True
            if not biz_ready and (biz["rejected_channels"] or priv["logged_in"] or biz_fault):
                ws_health = "DEGRADED_ALGO_CHANNEL"
            elif not priv_ready and (priv["rejected_channels"] or biz["logged_in"] or priv_fault):
                ws_health = "DEGRADED_PRIVATE_CHANNEL"
            else:
                ws_health = "DEGRADED"
        elif priv["logged_in"] or biz["logged_in"]:
            if biz["channel_state"] in {"AUTH_FAILED", "DISCONNECTED"}:
                ws_health = "DEGRADED_ALGO_CHANNEL"
                degraded = True
            elif priv["channel_state"] in {"AUTH_FAILED", "DISCONNECTED"}:
                ws_health = "DEGRADED_PRIVATE_CHANNEL"
                degraded = True
            else:
                ws_health = "AWAITING_SUBSCRIPTIONS"
                degraded = False
        elif priv["channel_state"] == "AUTH_FAILED" or biz["channel_state"] == "AUTH_FAILED":
            ws_health = "AUTH_FAILED"
            degraded = True
        elif priv["channel_state"] == "CONNECTING" or biz["channel_state"] == "CONNECTING":
            ws_health = "CONNECTING"
            degraded = False
        elif priv["channel_state"] == "UNCONFIGURED" and biz["channel_state"] == "UNCONFIGURED":
            ws_health = "UNCONFIGURED"
            degraded = False
        else:
            ws_health = "DISCONNECTED"
            degraded = bool(self._state.get("enabled"))

        self._state.update(
            {
                "connected": bool(priv["connected"] or biz["connected"]),
                "private_connected": bool(priv["connected"]),
                "business_connected": bool(biz["connected"]),
                "private_logged_in": bool(priv["logged_in"]),
                "business_logged_in": bool(biz["logged_in"]),
                "business_authenticated": biz_ready,
                "private_channels_ready": priv_ready,
                "algo_channel_ready": biz_ready,
                "all_channels_ready": all_ready,
                # Top-level `authenticated` strictly requires BOTH endpoints logged in AND all channels subscribed without rejection!
                "authenticated": all_ready,
                "degraded": degraded,
                "ws_health_state": ws_health,
                "auth_state": ws_health,
                "reconnect_count": int(priv["reconnect_count"]) + int(biz["reconnect_count"]),
                "connections": {
                    "private": {
                        **priv,
                        "subscribed_channels": list(priv["subscribed_channels"]),
                        "rejected_channels": dict(priv["rejected_channels"]),
                    },
                    "business": {
                        **biz,
                        "subscribed_channels": list(biz["subscribed_channels"]),
                        "rejected_channels": dict(biz["rejected_channels"]),
                    },
                },
            }
        )

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._recompute_aggregate_state()
            return json.loads(json.dumps(self._state))

    def mark_endpoint_disconnected(self, endpoint: str, reason: str = "DISCONNECTED") -> dict[str, Any]:
        """Explicitly mark `private` or `business` disconnected (clears active login/subscriptions & degrades)."""
        ep_key = "business" if endpoint == "business" else "private"
        with self._lock:
            ep = self._endpoints[ep_key]
            ep["connected"] = False
            ep["logged_in"] = False
            ep["subscribed_channels"] = []
            ep["channel_state"] = "DISCONNECTED"
            ep["last_error"] = reason
            ep["reconnect_count"] = int(ep["reconnect_count"]) + 1
            ep["last_reconnect_result"] = f"DISCONNECTED:{reason}"
            self._state["last_error"] = f"{ep_key}: {reason}"
            self._recompute_aggregate_state()
            return json.loads(json.dumps(self._state))

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        with self._lock:
            self._state["enabled"] = True
            self._recompute_aggregate_state()
        self._thread = threading.Thread(target=self._run_thread, name="okx-private-ws", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            self._state["enabled"] = False
            for ep in self._endpoints.values():
                ep["connected"] = False
                ep["logged_in"] = False
                ep["subscribed_channels"] = []
                ep["channel_state"] = "DISCONNECTED"
            self._recompute_aggregate_state()

    def _infer_channel_endpoint(self, channel: str, default_ep: str) -> str:
        if channel == "orders-algo":
            return "business"
        if channel in {"orders", "positions"}:
            return "private"
        return "business" if default_ep == "business" else "private"

    def handle_raw_message(self, raw: str, *, endpoint: str = "private") -> str:
        """Parse an incoming OKX WS text frame on `private` or `business`, updating per-channel state & deduping fills."""
        ep_key = "business" if endpoint == "business" else "private"
        now_iso = _utc_now_iso()

        if raw == "pong":
            with self._lock:
                self._endpoints[ep_key]["last_heartbeat_at_utc"] = now_iso
                self._recompute_aggregate_state()
            return "PONG"

        msg = json.loads(raw)
        ev = msg.get("event")

        if ev == "notice":
            with self._lock:
                self._endpoints[ep_key]["last_heartbeat_at_utc"] = now_iso
                self._state["last_notice"] = f"{msg.get('code')}: {msg.get('msg')}"
                self._recompute_aggregate_state()
            return "NOTICE"

        if ev == "login":
            ok = str(msg.get("code", "0")) == "0"
            with self._lock:
                ep = self._endpoints[ep_key]
                ep["connected"] = True
                ep["logged_in"] = ok
                ep["last_heartbeat_at_utc"] = now_iso
                if ok:
                    ep["last_login_at_utc"] = now_iso
                    ep["subscribed_channels"] = []
                    ep["rejected_channels"] = {}
                    ep["last_error"] = None
                    ep["channel_state"] = "LOGGED_IN_AWAITING_SUB"
                    if ep["reconnect_count"] > 0:
                        ep["last_reconnect_result"] = "RECONNECTED_AWAITING_SUB"
                else:
                    err_s = f"WS login failed ({msg.get('code')}): {msg.get('msg')}"
                    ep["channel_state"] = "AUTH_FAILED"
                    ep["last_error"] = err_s
                    if ep["reconnect_count"] > 0:
                        ep["last_reconnect_result"] = "AUTH_FAILED"
                    self._state["last_error"] = f"{ep_key}: {err_s}"
                self._recompute_aggregate_state()
            return "LOGIN_OK" if ok else "LOGIN_FAILED"

        if ev == "subscribe":
            arg = msg.get("arg") or {}
            ch = str(arg.get("channel") or "").strip()
            target_ep_key = self._infer_channel_endpoint(ch, ep_key)
            with self._lock:
                ep = self._endpoints[target_ep_key]
                ep["last_heartbeat_at_utc"] = now_iso
                if ch and ch not in ep["subscribed_channels"]:
                    ep["subscribed_channels"].append(ch)
                    ep["subscribed_channels"].sort()
                ep["rejected_channels"].pop(ch, None)
                self._recompute_endpoint_channel_state(ep)
                if ep["channel_state"] == "READY" and ep["reconnect_count"] > 0:
                    ep["last_reconnect_result"] = "RECONNECTED_AND_SUBSCRIBED"
                self._recompute_aggregate_state()
            return f"SUBSCRIBED:{ch}" if ch else "SUBSCRIBE"

        if ev == "error":
            err_code = str(msg.get("code") or "")
            err_msg = str(msg.get("msg") or "")
            err_full = f"WS error ({err_code}): {err_msg}"
            arg = msg.get("arg") or {}
            mentioned_ch = str(arg.get("channel") or "").strip()
            if not mentioned_ch:
                for candidate in ("orders-algo", "positions", "orders"):
                    if f"channel:{candidate}" in err_msg or candidate in err_msg:
                        mentioned_ch = candidate
                        break
            target_ep_key = self._infer_channel_endpoint(mentioned_ch, ep_key) if mentioned_ch else ep_key
            with self._lock:
                ep = self._endpoints[target_ep_key]
                ep["last_heartbeat_at_utc"] = now_iso
                ep["last_error"] = err_full
                if mentioned_ch:
                    ep["rejected_channels"][mentioned_ch] = f"{err_code}: {err_msg}"
                    if mentioned_ch in ep["subscribed_channels"]:
                        ep["subscribed_channels"].remove(mentioned_ch)
                else:
                    ep["rejected_channels"]["_endpoint"] = f"{err_code}: {err_msg}"
                ep["channel_state"] = "DEGRADED"
                if ep["reconnect_count"] > 0:
                    ep["last_reconnect_result"] = f"SUBSCRIBE_REJECTED:{err_code}"
                self._state["last_error"] = err_full
                self._recompute_aggregate_state()
            return "ERROR"

        arg = msg.get("arg") or {}
        channel = str(arg.get("channel") or "")
        data = msg.get("data")
        if channel in {"orders", "orders-algo", "positions"} and isinstance(data, list) and data:
            target_ep_key = self._infer_channel_endpoint(channel, ep_key)
            fresh_items: list[dict[str, Any]] = []
            should_invoke = False
            with self._lock:
                ep = self._endpoints[target_ep_key]
                ep["last_heartbeat_at_utc"] = now_iso
                ep["last_event_at_utc"] = now_iso
                ep["events_received"] = int(ep["events_received"]) + 1
                self._state["events_received"] = int(self._state.get("events_received", 0)) + 1
                self._state["last_event_at_utc"] = now_iso
                self._state["last_channel"] = channel

                for item in data:
                    if not isinstance(item, dict):
                        continue
                    ekey = _canonical_event_key(channel, item)
                    if ekey in self._seen_events:
                        self._state["duplicate_events_dropped"] = int(self._state.get("duplicate_events_dropped", 0)) + 1
                    else:
                        self._seen_events[ekey] = now_iso
                        while len(self._seen_events) > self._max_dedup_keys:
                            self._seen_events.popitem(last=False)
                        fresh_items.append(item)

                if not fresh_items:
                    self._recompute_aggregate_state()
                    return f"DUPLICATE:{channel}"

                self._state["unique_events_processed"] = int(self._state.get("unique_events_processed", 0)) + len(fresh_items)
                self._recompute_aggregate_state()
                mono = time.monotonic()
                if mono - self._last_callback_mono >= self._min_interval:
                    self._last_callback_mono = mono
                    should_invoke = True

            if should_invoke:
                dedup_msg = {**msg, "data": fresh_items}
                try:
                    self._on_event(channel, dedup_msg)
                except Exception as exc:
                    logger.warning("OKX WS event callback error (%s): %s", channel, exc)
            return f"DATA:{channel}"
        return "IGNORED"

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._async_loop())
        except Exception as exc:
            with self._lock:
                self._state["last_error"] = f"{type(exc).__name__}: {exc}"
                for ep in self._endpoints.values():
                    ep["connected"] = False
                self._recompute_aggregate_state()

    async def _stream_endpoint(
        self,
        *,
        is_business: bool,
    ) -> None:
        import websockets

        ep_key = "business" if is_business else "private"
        backoff = 2.0
        while not self._stop_event.is_set():
            creds = self._creds_loader()
            with self._lock:
                self._state["simulated"] = creds.simulated
            if not creds.is_configured:
                with self._lock:
                    ep = self._endpoints[ep_key]
                    ep["connected"] = False
                    ep["logged_in"] = False
                    ep["subscribed_channels"] = []
                    ep["channel_state"] = "UNCONFIGURED"
                    self._recompute_aggregate_state()
                await asyncio.sleep(10.0)
                continue

            if is_business:
                url = OKX_WS_BUSINESS_DEMO if creds.simulated else OKX_WS_BUSINESS_LIVE
                sub_payload = build_ws_business_subscribe_payload()
            else:
                url = OKX_WS_PRIVATE_DEMO if creds.simulated else OKX_WS_PRIVATE_LIVE
                sub_payload = build_ws_subscribe_payload()

            login_succeeded = False
            try:
                with self._lock:
                    self._endpoints[ep_key]["channel_state"] = "CONNECTING"
                    self._recompute_aggregate_state()
                async with websockets.connect(url, ping_interval=None, close_timeout=5) as ws:
                    with self._lock:
                        self._endpoints[ep_key]["connected"] = True
                        self._recompute_aggregate_state()
                    await ws.send(json.dumps(build_ws_login_payload(creds)))
                    handshake_deadline = time.monotonic() + 10.0
                    login_result = "TIMEOUT"
                    while time.monotonic() < handshake_deadline:
                        rem = max(0.2, handshake_deadline - time.monotonic())
                        login_raw = await asyncio.wait_for(ws.recv(), timeout=rem)
                        res_tag = self.handle_raw_message(str(login_raw), endpoint=ep_key)
                        if res_tag in {"NOTICE", "PONG"}:
                            continue
                        login_result = res_tag
                        break
                    if login_result == "LOGIN_OK":
                        login_succeeded = True
                        backoff = 2.0
                        await ws.send(json.dumps(sub_payload))
                        while not self._stop_event.is_set():
                            try:
                                frame = await asyncio.wait_for(ws.recv(), timeout=20.0)
                                self.handle_raw_message(str(frame), endpoint=ep_key)
                            except asyncio.TimeoutError:
                                await ws.send("ping")
                    else:
                        with self._lock:
                            ep = self._endpoints[ep_key]
                            if login_result == "TIMEOUT":
                                ep["last_error"] = f"{ep_key} WS login handshake timeout"
                                self._state["last_error"] = ep["last_error"]
                            ep["channel_state"] = "AUTH_FAILED"
                            self._recompute_aggregate_state()
            except Exception as exc:
                with self._lock:
                    ep = self._endpoints[ep_key]
                    ep["last_error"] = f"{type(exc).__name__}: {exc}"
                    ep["channel_state"] = "DISCONNECTED"
                    self._state["last_error"] = f"{ep_key}: {ep['last_error']}"
                    self._recompute_aggregate_state()
            finally:
                with self._lock:
                    ep = self._endpoints[ep_key]
                    ep["connected"] = False
                    ep["logged_in"] = False
                    ep["subscribed_channels"] = []
                    if ep["channel_state"] not in {"AUTH_FAILED", "DEGRADED", "UNCONFIGURED"}:
                        ep["channel_state"] = "DISCONNECTED"
                    self._recompute_aggregate_state()

            if not self._stop_event.is_set() and not login_succeeded:
                with self._lock:
                    ep = self._endpoints[ep_key]
                    ep["reconnect_count"] = int(ep["reconnect_count"]) + 1
                    ep["last_reconnect_result"] = "RETRY_AFTER_AUTH_FAILURE"
                    self._recompute_aggregate_state()
                await asyncio.sleep(15.0)
            elif not self._stop_event.is_set():
                with self._lock:
                    ep = self._endpoints[ep_key]
                    ep["reconnect_count"] = int(ep["reconnect_count"]) + 1
                    ep["last_reconnect_result"] = "RETRY_AFTER_DISCONNECT"
                    self._recompute_aggregate_state()
                await asyncio.sleep(min(backoff, 60.0))
                backoff = min(backoff * 1.8, 60.0)

    async def _async_loop(self) -> None:
        await asyncio.gather(
            self._stream_endpoint(is_business=False),
            self._stream_endpoint(is_business=True),
        )
