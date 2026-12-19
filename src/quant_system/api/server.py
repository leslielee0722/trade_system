"""FastAPI application: dashboard, K-line chart overlay, manual ledger, webhooks, backtest & ablation APIs."""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import os
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import quant_system.strategies  # noqa: F401
from quant_system.backtest.framework_research import run_framework_research
from quant_system.backtest.research import export_markdown_report, run_full_research
from quant_system.core.asset_master import AssetMasterRegistry
from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import ConvictionTier, Direction, Market, PolicyStance, Timeframe
from quant_system.core.registry import strategy_registry
from quant_system.data.store import DataWarehouse
from quant_system.execution.okx_adapter import EnvSecretStore, OKXExecutionAdapter, resolve_okx_inst_id
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.oms import OrderManagementSystem, PositionReconciler
from quant_system.indicators.core import atr, efficiency_ratio, kama, sma, vegas_tunnel
from quant_system.live.daily_digest import DailyDigestReporter
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import NotificationDispatcher
from quant_system.live.scanner import LiveSignalScanner
from quant_system.regime.ma60_filter import align_daily_direction_to_execution, compute_daily_direction_series
from quant_system.strategies.framework_modules import scan_series_signals

logger = logging.getLogger(__name__)


# --- Request Schemas ---

class OpenPositionReq(BaseModel):
    market: Market
    symbol: str
    direction: Direction
    entry_price: float
    quantity: float
    stop_price: float
    leverage: float = 1.0
    conviction_tier: ConvictionTier = ConvictionTier.MEDIUM
    conviction_score: float = 70.0
    strategy_name: str = "manual"
    timeframe: str = "1D"
    notes: str = ""


class PyramidAddReq(BaseModel):
    add_price: float
    add_quantity: float
    new_stop_price: float | None = None


class UpdateStopReq(BaseModel):
    new_stop_price: float
    mark_breakeven: bool = False


class ClosePositionReq(BaseModel):
    exit_price: float
    exit_reason: str = "MANUAL_EXIT"
    close_ratio: float = Field(default=1.0, gt=0.0, le=1.0)


class PolicyReq(BaseModel):
    policy_switch: PolicyStance | None = None
    policy_mode: str = "MANUAL"  # "AUTO" or "MANUAL"


class PolicyRefreshReq(BaseModel):
    market: Market | None = None
    push_webhooks: bool = False


class VaultSkimReq(BaseModel):
    amount: float = Field(..., gt=0.0)


class CooldownLockReq(BaseModel):
    days: int = Field(default=14, ge=1, le=90)


class WebhookConfigReq(BaseModel):
    enabled: bool = False
    wecom_url: str = ""
    serverchan_key: str = ""
    pushplus_token: str = ""
    scan_interval_minutes: int = Field(default=60, ge=5, le=1440)


class ScanReq(BaseModel):
    refresh: bool = False
    push_webhooks: bool = False


class ResearchRunReq(BaseModel):
    start: str = "2021-01-01"
    end: str = "2026-12-01"
    refresh: bool = False
    exit_mode: str | None = None          # Optional override: "FIXED_2R" or "MA20_TRAILING"
    enable_module_b: bool | None = None   # Optional override for Module B


class FrameworkConfigReq(BaseModel):
    enable_module_a: bool = True
    enable_module_b: bool = False
    exit_mode: str = "FIXED_2R"           # "FIXED_2R" or "MA20_TRAILING"
    enable_pyramiding: bool = True
    enable_correlated_us_cap: bool = True
    enable_us_volume_confirm: bool = True
    max_entry_gap_atr: float = Field(default=0.5, ge=0.0, le=3.0)


class OKXConfigReq(BaseModel):
    api_key: str | None = None
    api_secret: str | None = None
    passphrase: str | None = None
    simulated: bool = True
    proxy_url: str = ""
    td_mode: str = "cross"


class OKXOrderReq(BaseModel):
    market: Market
    symbol: str
    inst_id: str | None = None
    inst_type: str = "SWAP"  # "SWAP" or "SPOT"
    direction: Direction
    size: float = Field(..., gt=0.0)
    stop_loss_price: float = Field(..., gt=0.0)
    take_profit_price: float | None = None
    leverage: float = Field(default=1.0, ge=1.0, le=10.0)
    order_type: str = "market"
    limit_price: float | None = None


class OKXCloseReq(BaseModel):
    inst_id: str
    mgn_mode: str = "cross"
    pos_side: str | None = None


class OKXAutoConfigReq(BaseModel):
    enabled: bool = False
    min_tier: str = "MEDIUM"
    max_positions: int = Field(default=4, ge=1, le=10)
    max_daily_orders: int = Field(default=4, ge=1, le=20)
    max_leverage: float = Field(default=10.0, ge=1.0, le=10.0)
    risk_per_trade_pct: float = Field(default=0.0080, ge=0.001, le=0.025)
    auto_pyramiding: bool = True
    allowed_markets: list[str] = Field(default_factory=lambda: ["BTC", "US_STOCK"])


class OKXAutoRunReq(BaseModel):
    refresh: bool = False
    push_webhooks: bool = True


class KillSwitchReq(BaseModel):
    active: bool
    reason: str = ""


class DailyDigestReq(BaseModel):
    force: bool = True


class LoginReq(BaseModel):
    username: str
    password: str


SESSION_COOKIE_NAME = "qsys_session"

_LOGIN_PAGE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <meta name="robots" content="noindex,nofollow,noarchive" />
  <title>访问验证 · 安全登录</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      min-height: 100vh; display: flex; align-items: center; justify-content: center;
      background: #060911; color: #e2e8f0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    }
    .box {
      width: 100%; max-width: 380px; padding: 32px 28px; border-radius: 14px;
      background: #0d1322; border: 1px solid #1e293b;
      box-shadow: 0 20px 50px rgba(0,0,0,0.55);
    }
    .icon {
      width: 42px; height: 42px; border-radius: 10px; margin-bottom: 16px;
      background: linear-gradient(135deg,#0284c7,#2563eb);
      display: flex; align-items: center; justify-content: center;
      font-weight: 800; font-size: 16px; color: #fff;
    }
    h1 { font-size: 19px; font-weight: 700; margin-bottom: 6px; color: #f8fafc; }
    p { font-size: 12.5px; color: #94a3b8; margin-bottom: 22px; line-height: 1.5; }
    label { display: block; font-size: 12px; color: #cbd5e1; margin-bottom: 6px; }
    input {
      width: 100%; padding: 10px 12px; margin-bottom: 14px; border-radius: 8px;
      border: 1px solid #25324a; background: #070b14; color: #f8fafc; font-size: 14px;
      outline: none;
    }
    input:focus { border-color: #38bdf8; }
    button {
      width: 100%; padding: 11px; border: 0; border-radius: 8px; cursor: pointer;
      background: #0284c7; color: #fff; font-size: 14px; font-weight: 600;
    }
    button:hover { background: #0369a1; }
    button:disabled { opacity: 0.6; cursor: not-allowed; }
    .err {
      display: none; margin-top: 14px; padding: 10px 12px; border-radius: 8px;
      background: rgba(239,68,68,0.12); border: 1px solid #7f1d1d; color: #fca5a5;
      font-size: 12.5px; line-height: 1.4;
    }
    .foot { margin-top: 18px; font-size: 11px; color: #64748b; text-align: center; }
  </style>
</head>
<body>
  <div class="box">
    <div class="icon">🔒</div>
    <h1>私有系统安全登录</h1>
    <p>本系统受访问控制保护。未经身份验证无法查看任何页面、资产或数据。</p>
    <form id="f" autocomplete="on">
      <label for="u">用户名</label>
      <input id="u" name="username" type="text" required autocomplete="username" autofocus />
      <label for="p">密码</label>
      <input id="p" name="password" type="password" required autocomplete="current-password" />
      <button id="b" type="submit">验证并登录</button>
      <div id="e" class="err"></div>
    </form>
    <div class="foot">HttpOnly 会话保护 · 失败超限自动锁定 · 12 小时自动过期</div>
  </div>
  <script>
    const f = document.getElementById("f"), b = document.getElementById("b"), e = document.getElementById("e");
    f.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      e.style.display = "none";
      b.disabled = true; b.textContent = "验证中...";
      try {
        const res = await fetch("/api/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "same-origin",
          body: JSON.stringify({
            username: document.getElementById("u").value.trim(),
            password: document.getElementById("p").value
          })
        });
        if (res.ok) {
          window.location.replace("/");
          return;
        }
        const data = await res.json().catch(() => ({}));
        e.textContent = data.detail || "用户名或密码错误";
        e.style.display = "block";
      } catch (_) {
        e.textContent = "网络请求失败，请稍后重试";
        e.style.display = "block";
      } finally {
        b.disabled = false; b.textContent = "验证并登录";
      }
    });
  </script>
</body>
</html>
"""


# --- App Factory ---

def create_app(
    config_path: str | Path | None = None,
    enable_scheduler: bool = True,
    env_path: str | Path | None = None,
) -> FastAPI:
    cfg: AppConfig = load_config(config_path)
    warehouse = DataWarehouse(data_dir=cfg.system.data_dir)
    ledger = PortfolioLedger(db_path=Path(cfg.system.data_dir) / "ledger.db", config=cfg)
    scanner = LiveSignalScanner(cfg, warehouse, ledger)
    asset_registry = AssetMasterRegistry(cfg)
    digest_reporter = DailyDigestReporter(cfg, ledger)
    if env_path is not None:
        resolved_env_path = Path(env_path)
    elif os.environ.get("QUANT_ENV_FILE"):
        resolved_env_path = Path(os.environ["QUANT_ENV_FILE"])
    else:
        repo_root = Path(__file__).resolve().parents[3]
        resolved_env_path = repo_root / ".env" if (repo_root / "pyproject.toml").exists() else Path.cwd() / ".env"
    env_store = EnvSecretStore(resolved_env_path)
    research_cache_path = Path(cfg.system.reports_dir) / "research_cache.json"
    experiments_log_path = Path(cfg.system.reports_dir) / "experiments_log.json"

    state: dict[str, Any] = {"last_scan": None, "scheduler": None, "okx_funds_cache": None}

    def _market_symbols_map() -> dict[Market, list[str]]:
        return {
            m: list(dict.fromkeys([mc.benchmark] + mc.universe.all_symbols))
            for m, mc in cfg.markets.items()
            if mc.enabled
        }

    def _load_experiments_history() -> list[dict[str, Any]]:
        if not experiments_log_path.exists():
            return []
        try:
            return json.loads(experiments_log_path.read_text(encoding="utf-8"))
        except Exception:
            return []

    def _run_scheduled_scan() -> None:
        try:
            scan_res = scanner.scan_all(refresh=True, push_webhooks=True)
            state["last_scan"] = scan_res
            logger.info("Scheduled live scan completed.")
            # Respect Global Kill Switch before any automated execution
            if ledger.get_kill_switch().get("active", False):
                logger.warning("Global Kill Switch active: skipping scheduled OKX Demo Auto-Trader.")
                return
            creds = env_store.load_okx()
            auto_cfg = ledger.get_okx_auto_config()
            if creds.simulated and auto_cfg.get("enabled", False):
                adapter = OKXExecutionAdapter(creds)
                # Mandatory Pre-Trade Reconciliation check: halt auto-trading on local vs OKX mismatch
                if creds.is_configured:
                    rec = PositionReconciler(cfg, ledger, adapter).reconcile(push_wechat=True)
                    if rec.get("status") == "MISMATCH":
                        logger.warning("Reconciliation mismatch detected: halting OKX Demo Auto-Trader.")
                        return
                trader = OKXDemoAutoTrader(cfg, warehouse, ledger, scanner, adapter)
                auto_res = trader.run_cycle(scan_result=scan_res, push_webhooks=True)
                logger.info("Scheduled OKX Demo Auto-Trader result: %s", auto_res.get("message"))
        except Exception as exc:
            logger.error("Scheduled live scan failed: %s", exc)

    def _run_daily_digest(force: bool = False) -> dict[str, Any]:
        scan = state["last_scan"] or scanner.scan_all(refresh=False, push_webhooks=False)
        state["last_scan"] = scan
        global_acct = _compute_global_summary(scan)
        dq = warehouse.run_quality_audit(_market_symbols_map())
        rec = ledger.get_last_reconcile_report()
        open_count = len(scan.get("position_monitors", []))
        act_count = sum(1 for s in scan.get("entry_signals", []) if s.get("actionable"))
        return digest_reporter.send_digest(
            global_summary=global_acct,
            regimes=scan.get("regimes", {}),
            quality_audit=dq,
            reconcile_report=rec,
            open_positions_count=open_count,
            actionable_signals_count=act_count,
            force=force,
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_scheduler:
            sched = BackgroundScheduler()
            interval_min = int(ledger.get_webhook_config().get("scan_interval_minutes", 60))
            sched.add_job(_run_scheduled_scan, "interval", minutes=max(5, interval_min), id="live_scan")
            sched.add_job(
                lambda: _run_daily_digest(force=False),
                "cron",
                hour=15,
                minute=30,
                timezone="Asia/Shanghai",
                id="daily_digest",
            )
            sched.start()
            state["scheduler"] = sched
        yield
        if state["scheduler"] is not None:
            state["scheduler"].shutdown(wait=False)

    env_file_map = env_store._read_map()
    dashboard_password = (os.environ.get("DASHBOARD_PASSWORD") or env_file_map.get("DASHBOARD_PASSWORD") or "").strip()
    dashboard_user = (os.environ.get("DASHBOARD_USER") or env_file_map.get("DASHBOARD_USER") or "admin").strip() or "admin"
    auth_max_failures = max(3, int(os.environ.get("AUTH_MAX_FAILURES") or env_file_map.get("AUTH_MAX_FAILURES") or "5"))
    auth_lockout_seconds = max(60, int(os.environ.get("AUTH_LOCKOUT_SECONDS") or env_file_map.get("AUTH_LOCKOUT_SECONDS") or "900"))
    session_ttl_seconds = max(600, int(os.environ.get("AUTH_SESSION_TTL_SECONDS") or env_file_map.get("AUTH_SESSION_TTL_SECONDS") or "43200"))
    pw_fingerprint = hashlib.sha256(f"{dashboard_user}:{dashboard_password}".encode("utf-8")).hexdigest()[:16] if dashboard_password else ""

    app = FastAPI(
        title="私有量化交易系统 API",
        version="0.2.0",
        lifespan=lifespan,
        docs_url=None if dashboard_password else "/docs",
        redoc_url=None if dashboard_password else "/redoc",
        openapi_url=None if dashboard_password else "/openapi.json",
    )

    def _is_trusted_proxy(host: str) -> bool:
        try:
            ip = ipaddress.ip_address(host)
            return ip.is_loopback or ip.is_private
        except ValueError:
            return False

    def _client_ip(request: Request) -> str:
        peer = request.client.host if request.client else "unknown"
        if _is_trusted_proxy(peer):
            real_ip = (request.headers.get("X-Real-IP") or "").strip()
            if real_ip:
                return real_ip
            xff = (request.headers.get("X-Forwarded-For") or "").strip()
            if xff:
                return xff.split(",")[0].strip()
        return peer

    def _is_https_request(request: Request) -> bool:
        if request.url.scheme == "https":
            return True
        peer = request.client.host if request.client else ""
        if _is_trusted_proxy(peer):
            return (request.headers.get("X-Forwarded-Proto") or "").lower() == "https"
        return False

    failed_attempts: dict[str, deque[float]] = {}
    locked_until: dict[str, float] = {}

    def _check_ip_lockout(client_ip: str) -> int:
        now = time.monotonic()
        lock_exp = locked_until.get(client_ip, 0.0)
        if lock_exp > now:
            return max(1, int(lock_exp - now))
        if lock_exp:
            locked_until.pop(client_ip, None)
        return 0

    def _record_auth_failure(client_ip: str) -> int:
        now = time.monotonic()
        window = failed_attempts.setdefault(client_ip, deque())
        cutoff = now - 600.0
        while window and window[0] < cutoff:
            window.popleft()
        window.append(now)
        if len(window) >= auth_max_failures:
            locked_until[client_ip] = now + auth_lockout_seconds
            failed_attempts.pop(client_ip, None)
            logger.warning(
                "Auth lockout triggered for IP %s (%d failed attempts, locked %ds).",
                client_ip,
                auth_max_failures,
                auth_lockout_seconds,
            )
            return auth_lockout_seconds
        return 0

    def _authenticate_request(request: Request) -> tuple[bool, str | None]:
        """Verify either HttpOnly server-backed session cookie or HTTP Basic Auth header."""
        if not dashboard_password:
            return True, dashboard_user
        # 1) HttpOnly Session Cookie
        raw_cookie = request.cookies.get(SESSION_COOKIE_NAME, "")
        if raw_cookie:
            sess = ledger.verify_auth_session(raw_cookie, pw_fingerprint)
            if sess is not None:
                return True, sess["username"]
        # 2) HTTP Basic Auth (API/script compatibility)
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                req_user, _, req_pass = decoded.partition(":")
                if secrets.compare_digest(req_user, dashboard_user) and secrets.compare_digest(req_pass, dashboard_password):
                    return True, dashboard_user
            except Exception:
                return False, None
        return False, None

    @app.middleware("http")
    async def _security_headers_middleware(request: Request, call_next: Any):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow, noarchive")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
        )
        # Never allow browser/proxy caching of protected HTML, JS bundles, or API payloads
        if dashboard_password or request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
            response.headers["Pragma"] = "no-cache"
        return response

    if dashboard_password:
        logger.info(
            "Strict Zero-Leak Auth Gate enabled (Session Cookie + Basic Auth, user=%s, max_failures=%d, lockout=%ds, ttl=%ds).",
            dashboard_user,
            auth_max_failures,
            auth_lockout_seconds,
            session_ttl_seconds,
        )

        PUBLIC_UNAUTH_PATHS = {"/api/health", "/login", "/robots.txt", "/api/auth/login", "/api/auth/status", "/api/auth/logout"}

        @app.middleware("http")
        async def _auth_gate_middleware(request: Request, call_next: Any):
            if request.method == "OPTIONS":
                return await call_next(request)

            path = request.url.path
            if path in PUBLIC_UNAUTH_PATHS:
                return await call_next(request)

            client_ip = _client_ip(request)
            retry_after = _check_ip_lockout(client_ip)
            if retry_after > 0:
                return JSONResponse(
                    status_code=429,
                    content={"detail": f"Too many failed login attempts. Retry after {retry_after}s."},
                    headers={"Retry-After": str(retry_after)},
                )

            authorized, authed_user = _authenticate_request(request)
            if not authorized:
                auth_header = request.headers.get("Authorization", "")
                if auth_header:
                    lock_sec = _record_auth_failure(client_ip)
                    if lock_sec > 0:
                        return JSONResponse(
                            status_code=429,
                            content={"detail": f"Too many failed login attempts. Retry after {lock_sec}s."},
                            headers={"Retry-After": str(lock_sec)},
                        )

                # Browser page navigation to root -> clean redirect to zero-leak /login page (zero dashboard HTML/JS exposed!)
                accept = (request.headers.get("Accept") or "").lower()
                if request.method == "GET" and path == "/" and "text/html" in accept and not auth_header:
                    return RedirectResponse(url="/login", status_code=302)

                headers = {"WWW-Authenticate": 'Basic realm="Quant System Dashboard"'} if path.startswith("/api/") else {}
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication required"},
                    headers=headers,
                )

            request.state.authenticated_user = authed_user
            failed_attempts.pop(client_ip, None)
            return await call_next(request)

    @app.get("/robots.txt", include_in_schema=False)
    def robots_txt() -> PlainTextResponse:
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    @app.get("/login", include_in_schema=False)
    def login_page(request: Request):
        if not dashboard_password:
            return RedirectResponse(url="/", status_code=302)
        ok, _ = _authenticate_request(request)
        if ok:
            return RedirectResponse(url="/", status_code=302)
        return HTMLResponse(content=_LOGIN_PAGE_HTML, status_code=200)

    @app.get("/api/auth/status")
    def auth_status(request: Request) -> dict[str, Any]:
        if not dashboard_password:
            return {"auth_enabled": False, "authenticated": True, "username": dashboard_user}
        ok, user = _authenticate_request(request)
        return {"auth_enabled": True, "authenticated": ok, "username": user if ok else None}

    @app.post("/api/auth/login")
    def auth_login(req: LoginReq, request: Request) -> JSONResponse:
        if not dashboard_password:
            return JSONResponse({"status": "ok", "username": dashboard_user})
        client_ip = _client_ip(request)
        retry_after = _check_ip_lockout(client_ip)
        if retry_after > 0:
            return JSONResponse(
                status_code=429,
                content={"detail": f"登录失败次数过多，请 {retry_after} 秒后再试。"},
                headers={"Retry-After": str(retry_after)},
            )
        valid = secrets.compare_digest(req.username.strip(), dashboard_user) and secrets.compare_digest(
            req.password, dashboard_password
        )
        if not valid:
            lock_sec = _record_auth_failure(client_ip)
            if lock_sec > 0:
                return JSONResponse(
                    status_code=429,
                    content={"detail": f"登录失败次数过多，已锁定 {lock_sec} 秒。"},
                    headers={"Retry-After": str(lock_sec)},
                )
            return JSONResponse(status_code=401, content={"detail": "用户名或密码错误"})

        failed_attempts.pop(client_ip, None)
        token = ledger.create_auth_session(
            username=dashboard_user,
            pw_fingerprint=pw_fingerprint,
            client_ip=client_ip,
            ttl_seconds=session_ttl_seconds,
        )
        resp = JSONResponse({"status": "ok", "username": dashboard_user})
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=session_ttl_seconds,
            httponly=True,
            secure=_is_https_request(request),
            samesite="strict",
            path="/",
        )
        return resp

    @app.post("/api/auth/logout")
    def auth_logout(request: Request) -> JSONResponse:
        raw_cookie = request.cookies.get(SESSION_COOKIE_NAME, "")
        if raw_cookie:
            ledger.revoke_auth_session(raw_cookie)
        resp = JSONResponse({"status": "logged_out"})
        resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/", httponly=True, samesite="strict")
        return resp

    @app.post("/api/auth/logout-all")
    def auth_logout_all() -> JSONResponse:
        ledger.revoke_all_auth_sessions()
        resp = JSONResponse({"status": "all_sessions_revoked"})
        resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/", httponly=True, samesite="strict")
        return resp

    raw_cors = (os.environ.get("CORS_ALLOW_ORIGINS") or env_file_map.get("CORS_ALLOW_ORIGINS") or "").strip()
    cors_origins = (
        [o.strip() for o in raw_cors.split(",") if o.strip()]
        if raw_cors
        else [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ]
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

    def _fetch_okx_demo_funds(force: bool = False) -> dict[str, Any]:
        """Fetch live OKX Demo (Simulated) funds as the primary dashboard source of truth; returns 0 when unavailable."""
        now_mono = time.monotonic()
        cached = state.get("okx_funds_cache")
        if not force and cached is not None and (now_mono - cached["ts"]) < 30.0:
            return cached["data"]

        empty = {
            "connected": False,
            "simulated": True,
            "source": "OKX_DEMO_DISCONNECTED",
            "total_eq_usd": 0.0,
            "avail_usd": 0.0,
            "margin_used_usd": 0.0,
            "unrealized_pnl_usd": 0.0,
            "positions": [],
            "error": "",
        }
        creds = env_store.load_okx()
        if not creds.simulated or not creds.is_configured:
            if not creds.simulated:
                empty["simulated"] = False
                empty["error"] = "当前未处于 OKX 模拟盘模式"
            state["okx_funds_cache"] = {"ts": now_mono, "data": empty}
            return empty

        try:
            adapter = OKXExecutionAdapter(creds)
            bal = adapter.get_account_balance()
            positions = adapter.get_open_positions()
            total_eq = round(float(bal.get("total_eq_usd", 0.0)), 2)
            imr = round(float(bal.get("imr_usd", 0.0)), 2)
            # Prefer explicit USDT avail_bal if present, else total_eq - imr
            usdt_detail = next((d for d in bal.get("details", []) if str(d.get("ccy", "")).upper() == "USDT"), None)
            avail = round(float(usdt_detail["avail_bal"]), 2) if usdt_detail else round(max(0.0, total_eq - imr), 2)
            upl = round(sum(float(p.get("unrealized_pnl", 0.0)) for p in positions), 2)
            data = {
                "connected": True,
                "simulated": True,
                "source": "OKX_DEMO",
                "total_eq_usd": total_eq,
                "avail_usd": avail,
                "margin_used_usd": imr,
                "unrealized_pnl_usd": upl,
                "positions": positions,
                "error": "",
            }
        except Exception as exc:
            logger.warning("Failed to fetch OKX Demo funds for dashboard (defaulting to 0): %s", exc)
            data = {**empty, "error": str(exc)[:160]}

        state["okx_funds_cache"] = {"ts": now_mono, "data": data}
        return data

    def _compute_global_summary(scan_data: dict[str, Any], force_okx_refresh: bool = False) -> dict[str, Any]:
        accounts = scan_data["accounts"]
        okx_funds = _fetch_okx_demo_funds(force=force_okx_refresh)
        fx_usd = cfg.fx_to_base("USDT")

        total_eq_usd = float(okx_funds["total_eq_usd"]) if okx_funds["connected"] else 0.0
        avail_usd = float(okx_funds["avail_usd"]) if okx_funds["connected"] else 0.0
        margin_usd = float(okx_funds["margin_used_usd"]) if okx_funds["connected"] else 0.0
        upl_usd = float(okx_funds["unrealized_pnl_usd"]) if okx_funds["connected"] else 0.0
        okx_positions = okx_funds.get("positions", [])

        total_wealth_cny = round(total_eq_usd * fx_usd, 2)
        base_before_upl = total_eq_usd - upl_usd
        total_ret_pct = round((upl_usd / base_before_upl) * 100.0, 2) if (okx_funds["connected"] and base_before_upl > 1e-6) else 0.0

        enriched_accounts: list[dict[str, Any]] = []
        for acct in accounts:
            m_name = acct["market"]
            is_okx_market = m_name in {"BTC", "US_STOCK"}
            if is_okx_market and okx_funds["connected"]:
                m_okx_pos = [
                    p for p in okx_positions
                    if (m_name == "BTC" and str(p.get("inst_id", "")).upper().startswith("BTC-"))
                    or (m_name == "US_STOCK" and not str(p.get("inst_id", "")).upper().startswith("BTC-"))
                ]
                m_margin = round(sum(float(p.get("margin_usd", 0.0)) for p in m_okx_pos), 2)
                m_upl = round(sum(float(p.get("unrealized_pnl", 0.0)) for p in m_okx_pos), 2)
                enriched_accounts.append(
                    {
                        **acct,
                        "currency": "USDT",
                        "initial_capital": round(total_eq_usd, 2),
                        "active_cash": round(avail_usd, 2),
                        "vault_locked": 0.0,
                        "margin_in_positions": m_margin,
                        "unrealized_pnl": m_upl,
                        "active_equity": round(total_eq_usd, 2),
                        "total_wealth": round(total_eq_usd, 2),
                        "total_wealth_cny": total_wealth_cny,
                        "return_pct": total_ret_pct,
                        "open_positions_count": len(m_okx_pos),
                        "max_leverage": cfg.markets[Market(m_name)].max_leverage,
                        "allow_short": cfg.markets[Market(m_name)].allow_short,
                        "funds_source": "OKX_DEMO_SHARED",
                    }
                )
            else:
                # No OKX Demo balance (or A-share not on OKX Demo) -> strictly show 0
                enriched_accounts.append(
                    {
                        **acct,
                        "initial_capital": 0.0,
                        "active_cash": 0.0,
                        "vault_locked": 0.0,
                        "margin_in_positions": 0.0,
                        "unrealized_pnl": 0.0,
                        "active_equity": 0.0,
                        "total_wealth": 0.0,
                        "total_wealth_cny": 0.0,
                        "return_pct": 0.0,
                        "open_positions_count": 0,
                        "max_leverage": cfg.markets[Market(m_name)].max_leverage,
                        "allow_short": cfg.markets[Market(m_name)].allow_short,
                        "funds_source": "ZERO_UNCONNECTED",
                    }
                )

        return {
            "base_currency": cfg.system.base_currency,
            "funds_source": okx_funds["source"],
            "okx_demo_connected": okx_funds["connected"],
            "okx_demo_total_eq_usd": round(total_eq_usd, 2),
            "okx_demo_avail_usd": round(avail_usd, 2),
            "okx_demo_margin_used_usd": round(margin_usd, 2),
            "okx_demo_unrealized_pnl_usd": round(upl_usd, 2),
            "okx_demo_error": okx_funds["error"],
            "initial_capital_cny": total_wealth_cny,
            "active_equity_cny": total_wealth_cny,
            "vault_locked_cny": 0.0,
            "total_wealth_cny": total_wealth_cny,
            "total_return_pct": total_ret_pct,
            "accounts": enriched_accounts,
        }

    # --- Health & Config ---

    @app.get("/api/health")
    def health(request: Request) -> dict[str, Any]:
        # When auth is enabled and caller is unauthenticated, leak ZERO internal metadata (only status=ok for Docker healthcheck)
        if dashboard_password:
            ok, _ = _authenticate_request(request)
            if not ok:
                return {"status": "ok"}
        return {
            "status": "ok",
            "version": "0.2.0",
            "markets": [m.value for m, mc in cfg.markets.items() if mc.enabled],
            "registered_strategies": strategy_registry.list_names(),
        }

    @app.get("/api/system-logic")
    def get_system_logic() -> dict[str, Any]:
        """Return live, config-synced Framework v1.0 rulebook (docs/trading_system_framework.md)."""
        fw = cfg.framework
        markets_matrix: list[dict[str, Any]] = []
        active_mods = []
        if fw.enable_module_a:
            active_mods.append("MODULE_A_PULLBACK")
        if fw.enable_module_b:
            active_mods.append("MODULE_B_CONTRACTION_BREAKOUT")

        for m, mc in cfg.markets.items():
            exec_tf = fw.execution_timeframes.get(m.value, "1D")
            markets_matrix.append(
                {
                    "market": m.value,
                    "currency": mc.currency,
                    "initial_capital": mc.initial_capital,
                    "benchmark": mc.benchmark,
                    "execution_timeframe": exec_tf,
                    "allow_short": mc.allow_short,
                    "normal_leverage_cap": mc.normal_leverage_cap,
                    "max_leverage": mc.max_leverage,
                    "short_min_tier": "日线MA60空头" if mc.allow_short else "禁止做空",
                    "t_plus_one": mc.t_plus_one,
                    "price_limit_pct": mc.price_limit_pct,
                    "maintenance_margin_rate": mc.maintenance_margin_rate,
                    "routed_strategies": active_mods,
                }
            )

        strategies_meta = [
            {
                "id": "MODULE_A_PULLBACK",
                "title": "模块 A · MA20 趋势回调（第一版主模块）",
                "origin": "trading_system_framework.md §7 (法师 Tony)",
                "logic": f"日线 MA{fw.direction_ma_period} 确认方向后，执行周期内最低价触及 MA{fw.pullback_ma_period} 且收盘重回上方做多（空头镜像），下一根 K 线开盘执行。",
                "stop_rule": f"固定 {fw.initial_stop_atr_mult} × ATR({fw.atr_period}) 初始止损 + {fw.fixed_tp_r_mult}R 固定止盈（或第二版 MA20 破位跟踪）+ 依据消失/10根K线时间止损。",
                "active_markets": ["A_SHARE", "US_STOCK", "BTC"] if fw.enable_module_a else [],
                "status": "ACTIVE" if fw.enable_module_a else "TOGGLED_OFF",
            },
            {
                "id": "MODULE_B_CONTRACTION_BREAKOUT",
                "title": "模块 B · BBWidth 收敛突破（独立扩展模块）",
                "origin": "trading_system_framework.md §8 (肥宅比特币)",
                "logic": f"BBWidth ≤ 过去 {fw.bb_width_window} 根 {int(fw.bb_width_quantile*100)}% 分位数持续 ≥ {fw.bb_min_squeeze_bars} 根，收盘突破前 {fw.breakout_lookback} 根高/低点（美股/A股可选成交量 ≥ {fw.volume_confirm_mult}×20均量）。",
                "stop_rule": f"与模块 A 共享同一套 {fw.initial_stop_atr_mult}×ATR 止损、{fw.fixed_tp_r_mult}R 止盈与 3% 组合风险上限。",
                "active_markets": ["A_SHARE", "US_STOCK", "BTC"] if fw.enable_module_b else [],
                "status": "ACTIVE" if fw.enable_module_b else "TOGGLED_OFF",
            },
            {
                "id": "archived_legacy_plugins",
                "title": "归档对比插件库 · S1 / S2 Vegas / S3 KAMA / S4 / S5 / S6",
                "origin": "历史多策略系统（已按文档「一指标一职责、防同源计票」原则归档）",
                "logic": "保留完整源码于插件注册表供研究消融对比，主交易引擎不再叠加旧策略或五维重复打分。",
                "stop_rule": "仅用于历史回测对比。",
                "active_markets": [],
                "status": "PRUNED_ARCHIVED",
            },
        ]

        indicator_roles = [
            {"indicator": f"MA{fw.direction_ma_period} (日线)", "role": "唯一方向过滤器：连续2日收盘站上=LONG_ONLY，跌破=SHORT_ONLY，近20日穿越≥3次=NO_TRADE"},
            {"indicator": f"MA{fw.pullback_ma_period} (执行周期)", "role": "模块 A 趋势回调入场（及第二版趋势跟踪收盘离场）"},
            {"indicator": f"ATR({fw.atr_period})", "role": f"唯一波动率标尺：{fw.initial_stop_atr_mult}×ATR 固定初始止损、{fw.max_entry_gap_atr} ATR 跳空拒单与风险定仓"},
            {"indicator": f"BBWidth ({fw.bb_width_window}根/{int(fw.bb_width_quantile*100)}%分位)", "role": "模块 B 波动率收敛状态识别（持续≥5根）"},
            {"indicator": f"{fw.breakout_lookback} 周期最高/最低价", "role": "模块 B 价格突破触发"},
            {"indicator": "成交量 (美股/A股可选)", "role": f"模块 B 放量确认（≥{fw.volume_confirm_mult}×20均量），BTC 第一版不强制"},
            {"indicator": "账户权益", "role": f"0.45%+0.30%=0.75% 风险定仓、3% 组合风险上限与 15% 回撤强平"},
        ]

        return {
            "framework_config": fw.model_dump(),
            "indicator_roles": indicator_roles,
            "philosophy": {
                "core_motto": "顺势筛选方向，等待回调或收敛突破，先用 0.45% 风险试仓，+1R 保本后盈利加仓 0.30%，错误立即止损，15% 回撤强平复核",
                "constitution": [
                    {
                        "title": "1. 一指标一职责，拒绝同源指标重复计票",
                        "detail": f"日线 MA{fw.direction_ma_period} 只管方向，执行周期 MA{fw.pullback_ma_period} 只管回调，ATR({fw.atr_period}) 只管止损与仓位；不引入 RSI/MACD 或多因子叠加评分。",
                    },
                    {
                        "title": "2. 严格的账户硬约束：0.75% / 3% / 15%",
                        "detail": f"单个想法总风险 ≤ {fw.idea_max_risk_pct*100:.2f}%（首仓 {fw.initial_risk_pct*100:.2f}% + 最多1次浮盈加仓 {fw.addon_risk_pct*100:.2f}%）；全组合同时在途风险 ≤ {fw.max_portfolio_risk_pct*100:.1f}%（美股同向高相关 ≤ {fw.max_correlated_us_risk_pct*100:.1f}%）；从高点回撤 ≥ {fw.drawdown_halt_pct*100:.0f}% 强制全平停机 (RISK_HALT)。",
                    },
                    {
                        "title": "3. 严防未来函数与跳空滑点拒单",
                        "detail": f"所有动态信号均采用收盘确认、下一根 K 线开盘执行；BTC 4H 严格读取前一日已收盘日线 MA60；开盘不利跳空超过 {fw.max_entry_gap_atr} ATR 自动拒单。",
                    },
                    {
                        "title": "4. 三类机械退出 + +1R 自动保本",
                        "detail": f"固定 {fw.initial_stop_atr_mult}×ATR 止损 + {'固定 2R 止盈 (OCO)' if fw.exit_mode == 'FIXED_2R' else 'MA20 收盘破位趋势跟踪'} + 依据消失退出（日线方向翻转或收盘破信号K线高低点）+ 连续 {fw.time_stop_bars} 根未达 +1R 时间止损；盈利达 +{fw.breakeven_trigger_r:.0f}R 止损推至成本价且绝不回退。",
                    },
                    {
                        "title": "5. 严禁浮亏摊平与临场篡改规则",
                        "detail": f"默认持仓动作 = 什么都不做。加仓必须同时满足：首仓达 +1R、已推保本、方向未翻转、再次触发入场规则且组合总风险 ≤ {fw.max_portfolio_risk_pct*100:.1f}%。",
                    },
                    {
                        "title": "6. 交易所托管止损 · 实盘物理隔离",
                        "detail": f"OKX 进场即托管交易所硬止损；杠杆按以损定仓自然派生（美股封顶 {cfg.markets[Market.US_STOCK].max_leverage:.0f}x / BTC 封顶 {cfg.markets[Market.BTC].max_leverage:.0f}x）；自动交易仅限 OKX 官方模拟盘，实盘永需人工二次确认。",
                    },
                ],
            },
            "pipeline_layers": [
                {"layer": "部件 1", "name": "方向过滤器", "summary": f"日线 MA{fw.direction_ma_period} 连续 2 日确认 + 近 20 日穿越 ≥ 3 次强制 NO_TRADE（严防震荡磨损）。"},
                {"layer": "部件 2", "name": "入场规则", "summary": "模块 B（BBWidth 120周期20%分位收敛≥5根 + 20周期突破，主模块）与模块 A（MA20 回调，可选对比）。"},
                {"layer": "部件 3", "name": "离场规则", "summary": f"{fw.initial_stop_atr_mult:g}×ATR 初始止损 + {'固定 2R 止盈' if fw.exit_mode == 'FIXED_2R' else 'MA20 收盘跟踪（让利润奔跑）'} + 方向翻转/破信号K线依据消失 + {fw.time_stop_bars} 根未达 +1R 时间止损。"},
                {"layer": "部件 4", "name": "持仓状态机", "summary": f"FLAT → PENDING_ENTRY → INITIAL_POSITION ({fw.initial_risk_pct*100:.2f}%) → BREAKEVEN_POSITION (+{fw.breakeven_trigger_r:g}R保本) → PYRAMID_POSITION (单次 {fw.addon_risk_pct*100:.2f}% 浮盈加仓)。"},
                {"layer": "部件 5", "name": "资金与组合风控", "summary": f"向下取整风险定仓 + 全组合同时风险 ≤ {fw.max_portfolio_risk_pct*100:.1f}% + 美股同向 ≤ {fw.max_correlated_us_risk_pct*100:.1f}% + {fw.drawdown_halt_pct*100:.0f}% 回撤全平 RISK_HALT。"},
                {"layer": "部件 6", "name": "执行周期与复盘", "summary": "A股/美股 1D、BTC 4H + OKX 双向持仓/步长对齐托管 + 30 字段标准交易日志 + 7 枚举退出码 + 参数平台防过拟合扫描。"},
            ],
            "markets_matrix": markets_matrix,
            "strategies_catalog": strategies_meta,
            "addon_triggers": [
                {"name": "前提一 · 趋势明确 + HH/HL 结构延续才加", "rule": "日线 MA60 方向从未翻转，且价格创出更高高点(HH)/更低低点(LL)后，在顺势回调企稳接力点(HL/LH)或10周期趋势加速点才触发；首仓需先达 +1.25R 开②仓、+2.50R 趋势加速开③仓（高波乱市禁止滚仓）"},
                {"name": "前提二 · 每次加仓同步上移全仓止损", "rule": "加②仓触发「止损上移① · 利润兜底」将全仓止损同步抬升至合并成本保本位（不伤本金）；加③仓触发「止损上移② · 锁定盈利」将全仓止损抬升至合并均价上方锁死正利润（OKX 端自动撤旧止损并重挂覆盖全仓合并张数的新止损单）"},
                {"name": "前提三 · 正金字塔 4:2:1 严格递减", "rule": "①首仓最重(57.1%) → ②浮盈加仓≤50%首仓(28.6%) → ③加速再加≤25%首仓(14.3%)，代码层硬锁张数递减且最多加仓 2 次，物理杜绝倒金字塔摊薄"},
            ],
            "scoring": {
                "weights": {
                    "initial_risk_pct": round(fw.initial_risk_pct * 100, 2),
                    "addon_risk_pct": round(fw.addon_risk_pct * 100, 2),
                    "idea_max_risk_pct": round(fw.idea_max_risk_pct * 100, 2),
                    "portfolio_cap_pct": round(fw.max_portfolio_risk_pct * 100, 2),
                    "drawdown_halt_pct": round(fw.drawdown_halt_pct * 100, 1),
                },
                "tiers": [
                    {"tier": "首仓 (INITIAL)", "score_range": "首次触发", "trade_enabled": True, "probe_fraction_pct": 67, "target_position_pct": round(fw.initial_risk_pct * 100, 2), "max_leverage": cfg.markets[Market.BTC].max_leverage, "risk_per_trade_pct": round(fw.initial_risk_pct * 100, 2), "allow_pyramiding": True},
                    {"tier": "加仓 (PYRAMID)", "score_range": "+1R保本后再触发", "trade_enabled": fw.enable_pyramiding, "probe_fraction_pct": 33, "target_position_pct": round(fw.addon_risk_pct * 100, 2), "max_leverage": cfg.markets[Market.BTC].max_leverage, "risk_per_trade_pct": round(fw.addon_risk_pct * 100, 2), "allow_pyramiding": False},
                    {"tier": "合计上限 (IDEA)", "score_range": "单想法封顶", "trade_enabled": True, "probe_fraction_pct": 100, "target_position_pct": round(fw.idea_max_risk_pct * 100, 2), "max_leverage": cfg.markets[Market.BTC].max_leverage, "risk_per_trade_pct": round(fw.idea_max_risk_pct * 100, 2), "allow_pyramiding": False},
                ],
            },
            "risk_params": {
                "breakeven_trigger_atr": fw.breakeven_trigger_r,
                "trailing_atr_mult": fw.initial_stop_atr_mult,
                "trailing_stop_mode": fw.exit_mode,
                "pyramiding_min_profit_atr": fw.breakeven_trigger_r,
                "pyramiding_max_adds": fw.max_adds,
                "pyramiding_max_add_ratio": round(fw.addon_risk_pct / max(fw.initial_risk_pct, 1e-6), 2),
                "pyramiding_cap_at_initial_leverage": True,
                "climax_trim_ratio_pct": 0,
                "climax_tight_atr_mult": fw.initial_stop_atr_mult,
                "high_amplitude_threshold_crypto_pct": 0,
                "high_amplitude_threshold_equity_pct": 0,
                "high_amplitude_leverage_mult": 1.0,
                "max_consecutive_losses": 0,
                "cooldown_bars": fw.time_stop_bars,
                "vault_trigger_gain_pct": round(cfg.risk.vault_trigger_gain_pct * 100, 0),
                "vault_skim_ratio_pct": round(cfg.risk.vault_skim_ratio * 100, 0),
                "enable_three_day_rule": False,
                "equity_leverage_tiers": [
                    {"min_multiple": 1.0, "leverage_cap": 3.0},
                    {"min_multiple": 10.0, "leverage_cap": 2.0},
                    {"min_multiple": 30.0, "leverage_cap": 1.0},
                ],
            },
            "evolution_history": [
                {
                    "round": "Framework v1.0 基准",
                    "change": "日线 MA60 + 模块A(MA20回调) + 固定2R + 0.45%/0.30%/3% 风控",
                    "global_return": "-9.6% (触发停机)",
                    "max_dd": "-15.0%",
                    "sharpe": "-0.35",
                    "pf": "0.79",
                    "takeaway": "模块A高频回踩磨损 + 美股做空拖累 + 2R过早封顶",
                },
                {
                    "round": "Framework v1.1 稳健校准",
                    "change": "模块B严苛压缩(q20/5根) + MA20跟踪 + 美股顺势做多 + 0.80%/0.40%/5%",
                    "global_return": "+40.7% (年化 +5.9%)",
                    "max_dd": "-9.1%",
                    "sharpe": "0.66",
                    "pf": "1.78 (盈亏比 3.85:1)",
                    "takeaway": "低回撤高盈亏比，但 77% 空仓导致年化偏低",
                },
                {
                    "round": "Framework v2.0 重仓复利版",
                    "change": "OKX 13只主流美股科技龙头 + 纯BTC + 分市场突破 + A级低波大机会2.0x重仓/高波0.5x防插针 + 10/15/25%三档阶梯降仓",
                    "global_return": "+150.7% (年化 +16.8%)",
                    "max_dd": "-14.0%",
                    "sharpe": "0.91 (卡玛 1.20)",
                    "pf": "1.66 (盈亏比 3.08:1)",
                    "takeaway": "旧单次加仓未做全仓同步止损上移与张数递减硬锁",
                },
                {
                    "round": "Framework v2.1 法师Tony正金字塔滚仓 (当前上线)",
                    "change": "融合 HH/HL 纯价格结构接力与加速 + 4:2:1(57%/29%/14%) 严格递减滚仓 + 加仓同步上移全仓止损(①利润兜底/②锁定盈利)",
                    "global_return": "+149.5% (年化 +16.7% · OKX专属 +17.7%/年)",
                    "max_dd": "-13.8%",
                    "sharpe": "0.89 (卡玛 1.21)",
                    "pf": "1.65 (OKX盈亏比 3.08:1)",
                    "takeaway": "卡玛创新高 1.21、回撤更低(-13.8%)、加仓期望升至 +0.40R~+0.56R、蒙特卡洛 100% 盈利、OKX端真同步移止损",
                },
            ],
        }

    @app.get("/api/universe")
    def get_universe() -> dict[str, Any]:
        out: dict[str, Any] = {}
        for m, mc in cfg.markets.items():
            out[m.value] = {
                "benchmark": mc.benchmark,
                "currency": mc.currency,
                "allow_short": mc.allow_short,
                "max_leverage": mc.max_leverage,
                "routed_strategies": mc.enabled_strategies or cfg.strategies.enabled_list,
                "symbols": list(dict.fromkeys([mc.benchmark] + mc.universe.all_symbols)),
            }
        return out

    # --- Dashboard & Live Scanner ---

    @app.get("/api/dashboard")
    def get_dashboard(refresh: bool = Query(default=False)) -> dict[str, Any]:
        if state["last_scan"] is None or refresh:
            state["last_scan"] = scanner.scan_all(refresh=refresh, push_webhooks=False)
        else:
            # Always sync latest manual positions/accounts cleanly
            state["last_scan"] = scanner.scan_all(refresh=False, push_webhooks=False)
        scan = state["last_scan"]
        global_acct = _compute_global_summary(scan, force_okx_refresh=refresh)
        return {
            "scanned_at": scan["scanned_at"],
            "global": global_acct,
            "regimes": scan["regimes"],
            "entry_signals": scan["entry_signals"],
            "position_monitors": scan["position_monitors"],
            "alerts": ledger.list_alerts(limit=30),
            "webhooks": ledger.get_webhook_config(),
            "kill_switch": ledger.get_kill_switch(),
            "last_reconcile": ledger.get_last_reconcile_report(),
            "portfolio_risk": scan.get("portfolio_risk", {}),
            "framework_config": cfg.framework.model_dump(),
            "scoring_tiers": {
                "low_max": cfg.scoring.tiers.low_max,
                "medium_max": cfg.scoring.tiers.medium_max,
            },
        }

    @app.get("/api/framework/config")
    def get_framework_config() -> dict[str, Any]:
        return cfg.framework.model_dump()

    @app.put("/api/framework/config")
    def update_framework_config(req: FrameworkConfigReq) -> dict[str, Any]:
        if req.exit_mode not in {"FIXED_2R", "MA20_TRAILING"}:
            raise HTTPException(status_code=400, detail="exit_mode 必须为 FIXED_2R 或 MA20_TRAILING")
        cfg.framework.enable_module_a = req.enable_module_a
        cfg.framework.enable_module_b = req.enable_module_b
        cfg.framework.exit_mode = req.exit_mode
        cfg.framework.enable_pyramiding = req.enable_pyramiding
        cfg.framework.enable_correlated_us_cap = req.enable_correlated_us_cap
        cfg.framework.enable_us_volume_confirm = req.enable_us_volume_confirm
        cfg.framework.max_entry_gap_atr = req.max_entry_gap_atr
        state["last_scan"] = None
        return cfg.framework.model_dump()

    # --- P0/P1/P2 Institutional Control Endpoints ---

    @app.get("/api/kill-switch")
    def get_kill_switch() -> dict[str, Any]:
        return ledger.get_kill_switch()

    @app.post("/api/kill-switch")
    def set_kill_switch(req: KillSwitchReq) -> dict[str, Any]:
        ks = ledger.set_kill_switch(req.active, req.reason)
        if req.active:
            ledger.save_okx_auto_config({"enabled": False})
        ledger.record_alert(
            market="GLOBAL",
            symbol="KILL_SWITCH",
            alert_type="KILL_SWITCH",
            severity="CRITICAL" if req.active else "INFO",
            title="🔴 全局紧急停机开关已激活" if req.active else "🟢 全局紧急停机已解除",
            message=f"- **状态**: `{'STOPPED' if req.active else 'ACTIVE'}`\n- **原因**: {ks.get('reason', '')}",
        )
        return ks

    @app.get("/api/assets")
    def list_asset_master() -> dict[str, Any]:
        items = asset_registry.list_all()
        return {"total": len(items), "assets": items}

    @app.get("/api/data-quality")
    def get_data_quality() -> dict[str, Any]:
        return warehouse.run_quality_audit(_market_symbols_map())

    @app.get("/api/oms/orders")
    def list_oms_orders(limit: int = Query(default=40, ge=1, le=200)) -> list[dict[str, Any]]:
        return ledger.list_oms_orders(limit=limit)

    @app.get("/api/okx/reconcile")
    def get_last_reconcile() -> dict[str, Any]:
        rep = ledger.get_last_reconcile_report()
        if rep is None:
            return {
                "checked_at": None,
                "status": "NEVER_RUN",
                "matched_count": 0,
                "discrepancies": [],
                "auto_trading_paused": False,
                "summary": "尚未执行本地 vs OKX 持仓对账",
            }
        return rep

    @app.post("/api/okx/reconcile")
    def run_reconcile() -> dict[str, Any]:
        try:
            reconciler = PositionReconciler(cfg, ledger, _okx_adapter())
            return reconciler.reconcile(push_wechat=True)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"OKX 持仓对账失败: {exc}") from exc

    @app.post("/api/digest/send")
    def send_daily_digest(req: DailyDigestReq) -> dict[str, Any]:
        return _run_daily_digest(force=req.force)

    @app.post("/api/scan")
    def trigger_scan(req: ScanReq) -> dict[str, Any]:
        state["last_scan"] = scanner.scan_all(refresh=req.refresh, push_webhooks=req.push_webhooks)
        return {
            "status": "ok",
            "scanned_at": state["last_scan"]["scanned_at"],
            "signals_found": len(state["last_scan"]["entry_signals"]),
            "new_alerts": state["last_scan"]["new_alerts_count"],
        }

    # --- K-Line & Overlay Chart API (TradingView Lightweight Charts) ---

    @app.get("/api/chart/{market}/{symbol:path}")
    def get_chart(
        market: Market,
        symbol: str,
        bars: int = Query(default=360, ge=60, le=1800),
        timeframe: str | None = Query(default=None),
        refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        fw = cfg.framework
        tf_str = (timeframe or fw.execution_timeframes.get(market.value, "1D")).upper()
        exec_tf = Timeframe.H4 if tf_str == "4H" else Timeframe.D1
        end_dt = pd.Timestamp.now().normalize() + pd.Timedelta(days=1)
        days_needed = int(bars / 6 + 180) if exec_tf == Timeframe.H4 else int(bars * 1.7 + 260)
        start_dt = end_dt - pd.Timedelta(days=max(days_needed, 220))

        d_df = warehouse.load_ohlcv(market, symbol, start=start_dt, end=end_dt, timeframe=Timeframe.D1, refresh=refresh)
        e_df = (
            warehouse.load_ohlcv(market, symbol, start=start_dt, end=end_dt, timeframe=Timeframe.H4, refresh=refresh)
            if exec_tf == Timeframe.H4
            else d_df
        )
        if e_df.empty:
            e_df = d_df
            exec_tf = Timeframe.D1
        if e_df.empty:
            raise HTTPException(status_code=404, detail=f"No OHLCV data found for {market.value}:{symbol}")

        m_cfg = cfg.markets[market]
        d_dir = compute_daily_direction_series(
            d_df,
            ma_period=fw.direction_ma_period,
            confirm_bars=fw.direction_confirm_bars,
            cross_lookback=fw.direction_cross_lookback,
            max_crosses=fw.direction_max_crosses,
            atr_period=fw.atr_period,
        )
        ind_df, aligned, fw_sigs = scan_series_signals(
            market=market,
            symbol=symbol,
            timeframe=exec_tf,
            allow_short=m_cfg.allow_short,
            exec_df=e_df,
            daily_dir_df=d_dir,
            fw=fw,
        )

        kama_s = kama(e_df["close"], 10, 2, 30)
        er_s = efficiency_ratio(e_df["close"], 20)
        vt = vegas_tunnel(e_df["close"], 144, 169, 12)

        tail_df = e_df.tail(bars)
        cutoff = tail_df.index[0]
        is_intraday = exec_tf == Timeframe.H4

        def _fmt_time(ts: pd.Timestamp) -> int | str:
            return int(ts.timestamp()) if is_intraday else ts.strftime("%Y-%m-%d")

        markers: list[dict[str, Any]] = []
        for sig in fw_sigs:
            if sig.timestamp < cutoff:
                continue
            is_long = sig.direction == Direction.LONG
            stop_px = sig.signal_close - fw.initial_stop_atr_mult * sig.signal_atr if is_long else sig.signal_close + fw.initial_stop_atr_mult * sig.signal_atr
            mod_tag = "A回调" if sig.module == "MODULE_A_PULLBACK" else "B突破"
            markers.append(
                {
                    "time": _fmt_time(sig.timestamp),
                    "position": "belowBar" if is_long else "aboveBar",
                    "color": "#10b981" if is_long else "#ef4444",
                    "shape": "arrowUp" if is_long else "arrowDown",
                    "text": f"{mod_tag}{'多' if is_long else '空'}",
                    "strategy": sig.module,
                    "price": round(sig.signal_close, 4),
                    "stop": round(stop_px, 4),
                    "reason": sig.reason,
                }
            )
        markers.sort(key=lambda x: x["time"])

        open_pos = [p for p in ledger.list_positions(status="OPEN", market=market) if p["symbol"] == symbol]
        price_lines: list[dict[str, Any]] = []
        for p in open_pos:
            price_lines.append({"price": float(p["avg_entry_price"]), "color": "#38bdf8", "title": f"持仓均价 ({p['direction']})"})
            price_lines.append({"price": float(p["current_stop_price"]), "color": "#f59e0b", "title": "当前止损"})

        candles = []
        indicators = []
        for ts, row in tail_df.iterrows():
            t_val = _fmt_time(ts)
            candles.append(
                {
                    "time": t_val,
                    "open": round(float(row["open"]), 4),
                    "high": round(float(row["high"]), 4),
                    "low": round(float(row["low"]), 4),
                    "close": round(float(row["close"]), 4),
                    "volume": round(float(row["volume"]), 2),
                }
            )
            indicators.append(
                {
                    "time": t_val,
                    "ma20": _clean_float(ind_df.loc[ts, "ma20"]),
                    "ma60": _clean_float(aligned.loc[ts, "daily_ma60"]),
                    "kama": _clean_float(kama_s.loc[ts]),
                    "vegas_fast": _clean_float(vt.loc[ts, "ema_fast"]),
                    "vegas_slow": _clean_float(vt.loc[ts, "ema_slow"]),
                    "er": _clean_float(er_s.loc[ts]),
                    "atr": _clean_float(ind_df.loc[ts, "atr14"]),
                }
            )

        active_mods = ([ "MODULE_A_PULLBACK" ] if fw.enable_module_a else []) + ([ "MODULE_B_CONTRACTION_BREAKOUT" ] if fw.enable_module_b else [])
        return {
            "market": market.value,
            "symbol": symbol,
            "timeframe": exec_tf.value,
            "direction_state": str(aligned["direction_state"].iloc[-1]),
            "routed_strategies": active_mods,
            "candles": candles,
            "indicators": indicators,
            "markers": markers,
            "price_lines": price_lines,
        }

    # --- Manual Position & Risk Lifecycle CRUD ---

    @app.get("/api/positions")
    def list_positions(status: str | None = None, market: Market | None = None) -> list[dict[str, Any]]:
        return ledger.list_positions(status=status, market=market)

    @app.post("/api/positions")
    def open_position(req: OpenPositionReq) -> dict[str, Any]:
        ks = ledger.get_kill_switch()
        if ks.get("active", False):
            raise HTTPException(
                status_code=400,
                detail=f"全局急停开关已激活（{ks.get('reason', '紧急停机')}），禁止开新仓！请先解除急停。",
            )
        try:
            return ledger.open_manual_position(
                market=req.market,
                symbol=req.symbol,
                direction=req.direction,
                entry_price=req.entry_price,
                quantity=req.quantity,
                stop_price=req.stop_price,
                leverage=req.leverage,
                conviction_tier=req.conviction_tier,
                conviction_score=req.conviction_score,
                strategy_name=req.strategy_name,
                timeframe=req.timeframe,
                notes=req.notes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/positions/{position_id}/add")
    def pyramid_add(position_id: str, req: PyramidAddReq) -> dict[str, Any]:
        try:
            return ledger.pyramid_add_position(position_id, req.add_price, req.add_quantity, req.new_stop_price)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/api/positions/{position_id}/stop")
    def update_stop(position_id: str, req: UpdateStopReq) -> dict[str, Any]:
        try:
            return ledger.update_position_stop(position_id, req.new_stop_price, req.mark_breakeven)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/positions/{position_id}/close")
    def close_position(position_id: str, req: ClosePositionReq) -> dict[str, Any]:
        try:
            return ledger.close_manual_position(position_id, req.exit_price, req.exit_reason, req.close_ratio)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # --- Market Policy Switch, Online Policy Intel, Profit Vault & Cooldown ---

    @app.get("/api/policy")
    def get_policy_intel(refresh: bool = Query(default=False)) -> dict[str, Any]:
        assessments = ledger.get_policy_assessments()
        if refresh or not assessments:
            assessments = scanner.refresh_policies(push_webhooks=False)
        accounts = {a["market"]: a for a in ledger.get_market_accounts()}
        return {
            "assessments": assessments,
            "modes": {m: accounts.get(m, {}).get("policy_mode", "AUTO") for m in accounts},
            "active_stances": {m: accounts.get(m, {}).get("policy_switch", "NEUTRAL") for m in accounts},
        }

    @app.post("/api/policy/refresh")
    def refresh_policy_intel(req: PolicyRefreshReq) -> dict[str, Any]:
        targets = [req.market] if req.market else None
        assessments = scanner.refresh_policies(markets=targets, push_webhooks=req.push_webhooks)
        state["last_scan"] = None
        accounts = {a["market"]: a for a in ledger.get_market_accounts()}
        return {
            "assessments": assessments,
            "modes": {m: accounts.get(m, {}).get("policy_mode", "AUTO") for m in accounts},
            "active_stances": {m: accounts.get(m, {}).get("policy_switch", "NEUTRAL") for m in accounts},
        }

    @app.post("/api/accounts/{market}/policy")
    def set_policy(market: Market, req: PolicyReq) -> dict[str, Any]:
        if req.policy_mode.upper() == "AUTO":
            updated = ledger.set_policy_mode_auto(market)
        else:
            stance = req.policy_switch or PolicyStance.NEUTRAL
            updated = ledger.set_policy_stance(market, stance, mode="MANUAL")
        state["last_scan"] = None
        return updated

    @app.post("/api/accounts/{market}/vault-skim")
    def skim_vault(market: Market, req: VaultSkimReq) -> dict[str, Any]:
        try:
            return ledger.skim_to_vault(market, req.amount)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/accounts/{market}/cooldown")
    def lock_cooldown(market: Market, req: CooldownLockReq) -> dict[str, Any]:
        try:
            updated = ledger.activate_manual_cooldown(market, days=req.days)
            state["last_scan"] = None
            return updated
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/accounts/{market}/reset-cooldown")
    def reset_cooldown(market: Market) -> dict[str, Any]:
        updated = ledger.reset_cooldown(market)
        state["last_scan"] = None
        return updated

    # --- Alerts & Webhooks ---

    @app.get("/api/alerts")
    def list_alerts(limit: int = Query(default=50, ge=1, le=200)) -> list[dict[str, Any]]:
        return ledger.list_alerts(limit=limit)

    @app.post("/api/alerts/{alert_id}/ack")
    def ack_alert(alert_id: str) -> dict[str, Any]:
        try:
            return ledger.acknowledge_alert(alert_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/webhooks")
    def get_webhooks() -> dict[str, Any]:
        return ledger.get_webhook_config()

    @app.put("/api/webhooks")
    def save_webhooks(req: WebhookConfigReq) -> dict[str, Any]:
        saved = ledger.save_webhook_config(req.model_dump())
        if state["scheduler"] is not None:
            try:
                state["scheduler"].reschedule_job("live_scan", trigger="interval", minutes=req.scan_interval_minutes)
            except Exception:
                pass
        return saved

    @app.post("/api/webhooks/test")
    def test_webhooks() -> dict[str, Any]:
        wh_cfg = ledger.get_webhook_config()
        dispatcher = NotificationDispatcher(wh_cfg)
        delivered = dispatcher.dispatch(
            title="量化系统微信推送测试",
            markdown_body="- **状态**: 微信推送通道配置正常\n- **监控市场**: A股 / 美股 / BTC\n- **原则**: 只做趋势不做震荡，亏小钱赚大钱。",
            level="HIGH",
            force=True,
        )
        return {"delivered_channels": delivered, "success": len(delivered) > 0}

    # --- OKX v5 Exchange Integration (BTC + OKX US Stocks) ---

    def _okx_adapter() -> OKXExecutionAdapter:
        creds = env_store.load_okx()
        return OKXExecutionAdapter(creds)

    @app.get("/api/okx/config")
    def get_okx_config() -> dict[str, Any]:
        return env_store.load_okx().masked_summary()

    @app.put("/api/okx/config")
    def save_okx_config(req: OKXConfigReq) -> dict[str, Any]:
        creds = env_store.save_okx(req.model_dump())
        state["okx_funds_cache"] = None
        # Safety interlock: switching to LIVE mode automatically disables demo auto-trading!
        if not creds.simulated:
            ledger.save_okx_auto_config({"enabled": False})
        return creds.masked_summary()

    @app.post("/api/okx/test")
    def test_okx() -> dict[str, Any]:
        try:
            return _okx_adapter().test_connectivity()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"OKX 连接失败（若在国内网络请先填写代理地址如 http://127.0.0.1:7890）: {exc}") from exc

    @app.get("/api/okx/ticker")
    def get_okx_ticker(inst_id: str = Query(..., min_length=3)) -> dict[str, Any]:
        adapter = _okx_adapter()
        px = adapter.get_ticker_price(inst_id.strip().upper())
        if px is None:
            raise HTTPException(status_code=502, detail=f"无法获取 {inst_id} 实时行情价")
        return {"inst_id": inst_id.strip().upper(), "last": px}

    @app.get("/api/okx/sync")
    def sync_okx() -> dict[str, Any]:
        adapter = _okx_adapter()
        watchlist = ["BTC/USDT"] + cfg.markets[Market.US_STOCK].universe.all_symbols
        try:
            instruments = adapter.discover_instruments(watchlist=watchlist)
            funding = adapter.get_funding_rate("BTC-USDT-SWAP")
            balance = adapter.get_account_balance() if adapter.creds.is_configured else None
            positions = adapter.get_open_positions() if adapter.creds.is_configured else []
            return {
                "simulated": adapter.creds.simulated,
                "configured": adapter.creds.is_configured,
                "balance": balance,
                "positions": positions,
                "funding": funding,
                "instruments": instruments,
            }
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"OKX 同步失败: {exc}") from exc

    @app.post("/api/okx/order")
    def place_okx_order(req: OKXOrderReq) -> dict[str, Any]:
        adapter = _okx_adapter()
        inst_id = req.inst_id or resolve_okx_inst_id(req.market, req.symbol, req.inst_type)
        ref_px = req.limit_price
        if not ref_px:
            ref_px = adapter.get_ticker_price(inst_id)
        if not ref_px:
            try:
                df_ref = warehouse.load_ohlcv(
                    req.market,
                    req.symbol,
                    start=(pd.Timestamp.now() - pd.Timedelta(days=15)).strftime("%Y-%m-%d"),
                    refresh=False,
                )
                if not df_ref.empty:
                    ref_px = float(df_ref["close"].iloc[-1])
            except Exception:
                ref_px = None
        ct_val = 1.0
        try:
            ct_val = float(adapter.get_instrument_spec(inst_id)["ct_val"])
        except Exception:
            ct_val = 1.0

        oms = OrderManagementSystem(cfg, ledger, adapter)
        try:
            res = oms.submit_okx_order(
                market=req.market,
                symbol=req.symbol,
                inst_id=inst_id,
                direction=req.direction,
                size=req.size,
                stop_loss_price=req.stop_loss_price,
                leverage=req.leverage,
                order_type=req.order_type,
                limit_price=req.limit_price,
                take_profit_price=req.take_profit_price,
                ref_price=ref_px,
                ct_val=ct_val,
                source="MANUAL_OKX",
                strategy_name="okx_confirmed",
                mirror_to_ledger=True,
            )
            ledger.record_alert(
                market=req.market.value,
                symbol=inst_id,
                alert_type="OKX_ORDER",
                severity="HIGH",
                title=f"OKX {'模拟盘' if adapter.creds.simulated else '实盘'}下单 | {inst_id} {req.direction.value}",
                message=(
                    f"- 订单号: `{res.get('order_id')}` (clOrdId=`{res.get('cl_ord_id')}`)\n"
                    f"- 状态: `{res.get('status')}` | 数量: `{req.size}` | 成交均价: `{res.get('avg_fill_price')}` | 杠杆: `{req.leverage}x` | 止损: `{req.stop_loss_price}`"
                ),
                detail={"order_id": res.get("order_id"), "cl_ord_id": res.get("cl_ord_id"), "inst_id": inst_id, "simulated": adapter.creds.simulated},
            )
            state["okx_funds_cache"] = None
            return res
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/okx/close")
    def close_okx_pos(req: OKXCloseReq) -> dict[str, Any]:
        adapter = _okx_adapter()
        try:
            res = adapter.close_okx_position(req.inst_id, mgn_mode=req.mgn_mode, pos_side=req.pos_side)
            state["okx_funds_cache"] = None
            return {"status": "CLOSED", "inst_id": req.inst_id, "simulated": adapter.creds.simulated, "raw": res.get("data", [])}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/okx/auto")
    def get_okx_auto() -> dict[str, Any]:
        creds = env_store.load_okx()
        auto_cfg = ledger.get_okx_auto_config()
        recent_logs = [a for a in ledger.list_alerts(limit=50) if str(a.get("alert_type", "")).startswith("OKX_AUTO_")]
        return {
            "simulated_allowed": creds.simulated,
            "okx_configured": creds.is_configured,
            "config": auto_cfg,
            "recent_logs": recent_logs[:20],
        }

    @app.put("/api/okx/auto")
    def save_okx_auto(req: OKXAutoConfigReq) -> dict[str, Any]:
        creds = env_store.load_okx()
        if req.enabled and not creds.simulated:
            raise HTTPException(
                status_code=400,
                detail="安全硬锁拦截：当前为 OKX 实盘模式，严禁开启全自动交易！请先切回「模拟盘 Demo」。",
            )
        saved = ledger.save_okx_auto_config(req.model_dump())
        return {"simulated_allowed": creds.simulated, "okx_configured": creds.is_configured, "config": saved}

    @app.post("/api/okx/auto/run")
    def run_okx_auto(req: OKXAutoRunReq) -> dict[str, Any]:
        adapter = _okx_adapter()
        if not adapter.creds.simulated:
            raise HTTPException(
                status_code=400,
                detail="安全硬锁拦截：自动交易仅限 OKX 官方模拟盘 (simulated=true)，实盘严禁自动执行！",
            )
        scan_res = scanner.scan_all(refresh=req.refresh, push_webhooks=False)
        state["last_scan"] = scan_res
        trader = OKXDemoAutoTrader(cfg, warehouse, ledger, scanner, adapter)
        state["okx_funds_cache"] = None
        return trader.run_cycle(scan_result=scan_res, push_webhooks=req.push_webhooks)

    # --- Research, Backtest & Framework v1.0 Validation Lab API ---

    def _serialize_framework_research(report: Any, start: str, end: str) -> dict[str, Any]:
        bl = report.baseline
        gs = bl.global_summary
        eq = bl.equity_curve
        eq_points = [
            {
                "time": ts.strftime("%Y-%m-%d"),
                "total_wealth": round(float(r["total_wealth"]), 2),
                "active_equity": round(float(r["active_equity"]), 2),
                "vault_balance": round(float(r["vault_balance"]), 2),
                "open_risk_pct": round(float(r.get("open_risk_pct", 0.0)), 3),
                "drawdown_pct": round(float(r.get("drawdown_pct", 0.0)), 2),
            }
            for ts, r in eq.iterrows()
        ]
        per_market_curves: dict[str, list[dict[str, Any]]] = {}
        per_market_summaries: list[dict[str, Any]] = []
        for m, ms in bl.market_summaries.items():
            per_market_summaries.append(asdict(ms))
            if m in bl.market_curves:
                per_market_curves[m.value] = [
                    {"time": ts.strftime("%Y-%m-%d"), "total_wealth": round(float(r["total_wealth"]), 2)}
                    for ts, r in bl.market_curves[m].iterrows()
                ]

        # Standard 30-field trades (latest 60 for UI table; full set downloadable via /api/research/trades.csv)
        trades_dicts = [asdict(t) for t in bl.trades]
        top_reviews = [
            {
                "trade_id": t["trade_id"],
                "symbol": t["symbol"],
                "market": t["asset_class"],
                "strategy_name": t["module"],
                "conviction_tier": "加仓" if t["add_on_flag"] else "首仓",
                "r_multiple": t["r_multiple"],
                "net_pnl": t["realized_pnl"],
                "exit_reason": t["exit_reason"],
                "direction": t["direction"],
                "entry_time": t["entry_time"],
                "exit_time": t["exit_time"],
            }
            for t in sorted(trades_dicts, key=lambda x: abs(float(x.get("r_multiple", 0.0))), reverse=True)[:50]
        ]

        gs_dict = asdict(gs)
        # Backwards-compatible aliases for existing UI KPI cards
        gs_dict["vault_locked"] = 0.0
        gs_dict["final_total_wealth"] = gs.final_equity
        gs_dict["wear_pct_of_initial"] = round(gs.total_costs / max(gs.initial_capital, 1.0) * 100.0, 2)

        return {
            "start": start,
            "end": end,
            "rule_version": bl.rule_version,
            "exit_mode": bl.exit_mode,
            "global_summary": gs_dict,
            "market_summaries": per_market_summaries,
            "global_equity_curve": eq_points,
            "market_curves": per_market_curves,
            "grouped_stats": bl.grouped_stats,
            "variant_comparison": report.variant_comparison,
            "parameter_plateau": report.parameter_plateau,
            "pass_checklist": report.pass_checklist,
            "strategy_leaderboard": report.variant_comparison,
            "tier_validation": bl.grouped_stats,
            "ablation_table": report.variant_comparison,
            "walk_forward": report.walk_forward,
            "stress_tests": report.stress_tests,
            "monte_carlo": report.monte_carlo,
            "experiment_record": report.experiment_record,
            "experiments_history": _load_experiments_history(),
            "correlation_matrix": (
                bl.correlation_matrix.reset_index().rename(columns={"index": "Market"}).to_dict(orient="records")
                if not bl.correlation_matrix.empty
                else []
            ),
            "reviews": top_reviews,
            "trades_count": len(trades_dicts),
            "trades_sample": trades_dicts[-60:][::-1],
        }

    @app.get("/api/research/trades.csv")
    def download_trades_csv() -> FileResponse:
        csv_path = Path(cfg.system.reports_dir) / "framework_trades.csv"
        if not csv_path.exists():
            raise HTTPException(status_code=404, detail="尚未生成交易日志 CSV，请先运行一次研究回测。")
        return FileResponse(path=str(csv_path), filename="framework_trades_30fields.csv", media_type="text/csv")

    @app.get("/api/research/latest")
    def get_latest_research() -> dict[str, Any]:
        if research_cache_path.exists():
            cached = json.loads(research_cache_path.read_text(encoding="utf-8"))
            cached["experiments_history"] = _load_experiments_history()
            return cached
        return run_research(ResearchRunReq(start="2021-01-01", end="2026-12-01", refresh=False))

    @app.post("/api/research/run")
    def run_research(req: ResearchRunReq) -> dict[str, Any]:
        import copy

        run_cfg = copy.deepcopy(cfg)
        if req.exit_mode in {"FIXED_2R", "MA20_TRAILING"}:
            run_cfg.framework.exit_mode = req.exit_mode
        if req.enable_module_b is not None:
            run_cfg.framework.enable_module_b = req.enable_module_b

        warm_start = (pd.Timestamp(req.start) - pd.Timedelta(days=150)).strftime("%Y-%m-%d")
        daily_data: dict[Market, dict[str, pd.DataFrame]] = {}
        exec_data: dict[Market, dict[str, pd.DataFrame]] = {}

        for m, mc in run_cfg.markets.items():
            if not mc.enabled:
                continue
            tf = Timeframe.H4 if run_cfg.framework.execution_timeframes.get(m.value, "1D").upper() == "4H" else Timeframe.D1
            d_map: dict[str, pd.DataFrame] = {}
            e_map: dict[str, pd.DataFrame] = {}
            for sym in mc.universe.all_symbols:
                d_df = warehouse.load_ohlcv(m, sym, start=warm_start, end=req.end, timeframe=Timeframe.D1, refresh=req.refresh)
                e_df = (
                    warehouse.load_ohlcv(m, sym, start=warm_start, end=req.end, timeframe=Timeframe.H4, refresh=req.refresh)
                    if tf == Timeframe.H4
                    else d_df
                )
                if not d_df.empty and not e_df.empty:
                    d_map[sym] = d_df
                    e_map[sym] = e_df
            daily_data[m] = d_map
            exec_data[m] = e_map

        report = run_framework_research(run_cfg, daily_data, exec_data, eval_start=req.start, eval_end=req.end)
        payload = _serialize_framework_research(report, req.start, req.end)
        research_cache_path.parent.mkdir(parents=True, exist_ok=True)
        research_cache_path.write_text(json.dumps(payload, default=str, ensure_ascii=False), encoding="utf-8")
        return payload

    # Serve production frontend build if present
    frontend_dist = Path(__file__).resolve().parents[3] / "web" / "dist"
    if frontend_dist.exists():
        app.mount("/", StaticFiles(directory=str(frontend_dist), html=True), name="static")

    return app


def _clean_float(val: Any) -> float | None:
    if val is None:
        return None
    f = float(val)
    if np.isnan(f) or np.isinf(f):
        return None
    return round(f, 4)


app = create_app()
