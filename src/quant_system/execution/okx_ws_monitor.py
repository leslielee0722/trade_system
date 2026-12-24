"""OKX v5 Authenticated Private WebSocket Event Listener (`orders`, `orders-algo`, `positions`).

Eliminates the 2-minute REST polling blind spot on stop-loss triggers, partial fills, and ADL events by
immediately invoking an order/position reconciliation callback whenever an authenticated event arrives,
while keeping the 2-minute REST `ops.watch` loop active as an independent safety fallback.
"""

from __future__ import annotations

import asyncio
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
    """OKX v5 `/ws/v5/private` channels (`orders`, `positions`; note `orders-algo` lives on `/ws/v5/business`)."""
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


class OKXPrivateWSMonitor:
    """Background daemon thread listening to OKX v5 Private WebSocket events with auto-reconnect."""

    def __init__(
        self,
        creds_loader: Callable[[], OKXCredentials],
        on_private_event: Callable[[str, dict[str, Any]], None],
        *,
        min_callback_interval_sec: float = 2.0,
    ) -> None:
        self._creds_loader = creds_loader
        self._on_event = on_private_event
        self._min_interval = min_callback_interval_sec
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_callback_mono = 0.0
        self._state: dict[str, Any] = {
            "enabled": False,
            "connected": False,
            "authenticated": False,
            "business_authenticated": False,
            "auth_state": "UNCONFIGURED",
            "simulated": True,
            "events_received": 0,
            "last_event_at_utc": None,
            "last_channel": None,
            "reconnect_count": 0,
            "last_notice": None,
            "last_error": None,
        }

    def status(self) -> dict[str, Any]:
        return dict(self._state)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._state["enabled"] = True
        self._thread = threading.Thread(target=self._run_thread, name="okx-private-ws", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._state["enabled"] = False
        self._state["connected"] = False
        self._state["authenticated"] = False
        self._state["auth_state"] = "DISCONNECTED"

    def handle_raw_message(self, raw: str) -> str:
        """Parse an incoming OKX WS text frame and trigger debounced reconciliation on actionable data."""
        if raw == "pong":
            return "PONG"
        msg = json.loads(raw)
        if msg.get("event") == "notice":
            self._state["last_notice"] = f"{msg.get('code')}: {msg.get('msg')}"
            return "NOTICE"
        if msg.get("event") == "login":
            ok = str(msg.get("code", "0")) == "0"
            self._state["authenticated"] = ok
            if ok:
                self._state["auth_state"] = "AUTHENTICATED"
                self._state["last_error"] = None
            else:
                self._state["auth_state"] = "AUTH_FAILED"
                self._state["last_error"] = f"WS login failed ({msg.get('code')}): {msg.get('msg')}"
            return "LOGIN_OK" if ok else "LOGIN_FAILED"
        if msg.get("event") in {"subscribe", "error"}:
            if msg.get("event") == "error":
                self._state["last_error"] = f"WS error ({msg.get('code')}): {msg.get('msg')}"
            return str(msg.get("event")).upper()

        arg = msg.get("arg") or {}
        channel = str(arg.get("channel") or "")
        data = msg.get("data")
        if channel in {"orders", "orders-algo", "positions"} and isinstance(data, list) and data:
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._state["events_received"] = int(self._state.get("events_received", 0)) + 1
            self._state["last_event_at_utc"] = now_iso
            self._state["last_channel"] = channel
            mono = time.monotonic()
            if mono - self._last_callback_mono >= self._min_interval:
                self._last_callback_mono = mono
                try:
                    self._on_event(channel, msg)
                except Exception as exc:
                    logger.warning("OKX WS event callback error: %s", exc)
            return f"DATA:{channel}"
        return "IGNORED"

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._async_loop())
        except Exception as exc:
            self._state["last_error"] = f"{type(exc).__name__}: {exc}"
            self._state["connected"] = False

    async def _stream_endpoint(
        self,
        *,
        is_business: bool,
    ) -> None:
        import websockets

        backoff = 2.0
        while not self._stop_event.is_set():
            creds = self._creds_loader()
            self._state["simulated"] = creds.simulated
            if not creds.is_configured:
                if not is_business:
                    self._state["connected"] = False
                    self._state["authenticated"] = False
                    self._state["auth_state"] = "UNCONFIGURED"
                else:
                    self._state["business_authenticated"] = False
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
                if not is_business:
                    self._state["auth_state"] = "CONNECTING"
                async with websockets.connect(url, ping_interval=None, close_timeout=5) as ws:
                    if not is_business:
                        self._state["connected"] = True
                    await ws.send(json.dumps(build_ws_login_payload(creds)))
                    handshake_deadline = time.monotonic() + 10.0
                    login_result = "TIMEOUT"
                    while time.monotonic() < handshake_deadline:
                        rem = max(0.2, handshake_deadline - time.monotonic())
                        login_raw = await asyncio.wait_for(ws.recv(), timeout=rem)
                        if is_business:
                            if login_raw == "pong":
                                continue
                            p_msg = json.loads(str(login_raw))
                            if p_msg.get("event") == "notice":
                                continue
                            if p_msg.get("event") == "login":
                                ok_b = str(p_msg.get("code", "0")) == "0"
                                self._state["business_authenticated"] = ok_b
                                login_result = "LOGIN_OK" if ok_b else "LOGIN_FAILED"
                                break
                        else:
                            res_tag = self.handle_raw_message(str(login_raw))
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
                                self.handle_raw_message(str(frame))
                            except asyncio.TimeoutError:
                                await ws.send("ping")
                    elif not is_business:
                        if login_result == "TIMEOUT":
                            self._state["last_error"] = "WS login handshake timeout"
                        self._state["auth_state"] = "AUTH_FAILED"
            except Exception as exc:
                if not is_business:
                    self._state["last_error"] = f"{type(exc).__name__}: {exc}"
                    self._state["auth_state"] = "DISCONNECTED"
            finally:
                if is_business:
                    self._state["business_authenticated"] = False
                else:
                    self._state["connected"] = False
                    self._state["authenticated"] = False

            if not self._stop_event.is_set() and not login_succeeded:
                if not is_business:
                    self._state["reconnect_count"] = int(self._state.get("reconnect_count", 0)) + 1
                await asyncio.sleep(15.0)
            elif not self._stop_event.is_set():
                if not is_business:
                    self._state["reconnect_count"] = int(self._state.get("reconnect_count", 0)) + 1
                await asyncio.sleep(min(backoff, 60.0))
                backoff = min(backoff * 1.8, 60.0)

    async def _async_loop(self) -> None:
        await asyncio.gather(
            self._stream_endpoint(is_business=False),
            self._stream_endpoint(is_business=True),
        )
