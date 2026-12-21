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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from quant_system.backtest.framework_research import run_framework_research
from quant_system.core.asset_master import AssetMasterRegistry
from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import (
    ConvictionTier,
    Direction,
    Market,
    PolicyStance,
    Timeframe,
)
from quant_system.data.a_share_universe import AShareUniverseManager
from quant_system.data.store import DataWarehouse
from quant_system.execution.okx_adapter import (
    EnvSecretStore,
    OKXExecutionAdapter,
    resolve_okx_inst_id,
)
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.oms import OrderManagementSystem, PositionReconciler
from quant_system.live.daily_digest import DailyDigestReporter
from quant_system.live.discipline import big_winners, portfolio_exposure
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import NotificationDispatcher
from quant_system.live.scanner import LiveSignalScanner
from quant_system.regime.ma60_filter import compute_daily_direction_series
from quant_system.risk.pre_trade import PreTradeRiskGate
from quant_system.strategies.framework_modules import scan_series_signals

logger = logging.getLogger(__name__)


# --- Request Schemas ---

class TradePlan(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    reason: str = Field(min_length=1, max_length=500)
    invalidation: str = Field(min_length=1, max_length=500)
    exit_rule: str = Field(min_length=1, max_length=500)
    override_reason: str = Field(default="", max_length=500)
    signal_date: str = Field(default="", max_length=60)


class ReviewReq(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    label: Literal["计划内损失", "按计划执行", "执行偏差", "规则违规", "待核实"]
    lesson: str = Field(min_length=1, max_length=1000)


class OpenPositionReq(BaseModel):
    plan: TradePlan | None = None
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
    exit_mode: str | None = None          # Optional override: "MA20_TRAILING" or "FIXED_2R"


class FrameworkConfigReq(BaseModel):
    exit_mode: str = "MA20_TRAILING"      # "MA20_TRAILING" or "FIXED_2R"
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
    plan: TradePlan | None = None
    market: Market
    symbol: str
    inst_id: str | None = None
    inst_type: str = "SWAP"  # "SWAP" or "SPOT"
    direction: Direction
    size: float = Field(..., gt=0.0)
    stop_loss_price: float = Field(..., gt=0.0)
    take_profit_price: float | None = None
    leverage: float = Field(default=1.0, ge=1.0, le=15.0)
    order_type: str = "market"
    limit_price: float | None = None


class OKXCloseReq(BaseModel):
    inst_id: str
    mgn_mode: str = "cross"
    pos_side: str | None = None


class OKXOrderPreviewReq(BaseModel):
    market: Market
    symbol: str
    inst_id: str | None = None
    inst_type: str = "SWAP"
    direction: Direction
    desired_base_qty: float | None = Field(default=None, ge=0.0)
    desired_contracts: float | None = Field(default=None, ge=0.0)
    stop_loss_price: float = Field(..., gt=0.0)
    leverage: float = Field(default=2.0, ge=1.0, le=15.0)
    order_type: str = "market"
    limit_price: float | None = None
    strategy_entry_price: float | None = None
    strategy_stop_price: float | None = None
    strategy_qty: float | None = None


class OKXUpdateStopReq(BaseModel):
    simulated: bool = True
    inst_id: str
    direction: Direction
    size: float = Field(..., gt=0.0)
    new_stop_price: float = Field(..., gt=0.0)
    mgn_mode: str = "cross"
    pos_side: str | None = None


class EmergencyFlattenReq(BaseModel):
    reason: str = "手动触发紧急平仓"
    push_webhooks: bool = False


class OKXAutoConfigReq(BaseModel):
    enabled: bool = False
    min_tier: str = "MEDIUM"
    max_positions: int = Field(default=4, ge=1, le=10)
    max_daily_orders: int = Field(default=4, ge=1, le=20)
    max_leverage: float = Field(default=15.0, ge=1.0, le=15.0)
    risk_per_trade_pct: float = Field(default=0.0080, ge=0.001, le=0.025)
    auto_pyramiding: bool = True
    allowed_markets: list[str] = Field(default_factory=lambda: ["BTC", "US_STOCK"])


class OKXAutoRunReq(BaseModel):
    refresh: bool = False
    push_webhooks: bool = True


class KillSwitchReq(BaseModel):
    active: bool
    reason: str = ""
    mode: str | None = None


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
    a_share_universe = scanner.a_share_universe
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
    risk_gate = PreTradeRiskGate(cfg, ledger)

    # P0-1: Startup version & config drift guard (auto-enters SAFE_MODE_VERSION_MISMATCH on drift)
    deploy_commit = (os.environ.get("DEPLOYMENT_COMMIT") or "").strip() or "local"
    if deploy_commit == "local":
        try:
            import subprocess
            deploy_commit = subprocess.check_output(
                ["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL, timeout=2
            ).decode().strip()
        except Exception:
            deploy_commit = "local"
    cfg_hash = cfg.config_hash()
    ledger.check_and_record_runtime_version(
        rule_version=cfg.framework.rule_version,
        config_hash=cfg_hash,
        deployment_commit=deploy_commit,
    )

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
            creds = env_store.load_okx()
            if creds.is_configured and ledger.list_pending_oms_orders():
                PositionReconciler(cfg, ledger, OKXExecutionAdapter(creds)).recover_pending_entries()
            scan_res = scanner.scan_all(refresh=True, push_webhooks=True)
            state["last_scan"] = scan_res
            logger.info("Scheduled live scan completed.")
            ks = ledger.get_kill_switch()
            p_risk = scan_res.get("portfolio_risk", {})

            # P0-3: Independent EMERGENCY_FLATTEN MUST run BEFORE Kill Switch early return!
            if (ks.get("active") and ks.get("mode") == "EMERGENCY_FLATTEN") or p_risk.get("risk_halt_triggered"):
                if creds.simulated and creds.is_configured:
                    adapter = OKXExecutionAdapter(creds)
                    trader = OKXDemoAutoTrader(cfg, warehouse, ledger, scanner, adapter)
                    flat_res = trader.emergency_flatten_all(
                        ks.get("reason") or "触发回撤强平警戒线",
                        push_webhooks=True,
                    )
                    logger.warning("Independent emergency flatten completed: %s", flat_res.get("message"))
                return

            # P0-1: Block automated execution in SAFE_MODE_VERSION_MISMATCH
            if ledger.get_safe_mode().get("safe_mode"):
                logger.warning("SAFE_MODE_VERSION_MISMATCH active: skipping scheduled OKX Demo Auto-Trader.")
                return

            # Respect BLOCK_NEW_ORDERS Kill Switch before any automated execution
            if ks.get("active", False):
                logger.warning("Global Kill Switch active: skipping scheduled OKX Demo Auto-Trader.")
                return

            auto_cfg = ledger.get_okx_auto_config()
            if creds.simulated and auto_cfg.get("enabled", False):
                adapter = OKXExecutionAdapter(creds)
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
        global_acct["watch_count"] = len(scan.get("watchlist", []))
        global_acct["gap_count"] = len(scan.get("data_gaps", []))
        open_count = len(ledger.list_positions("OPEN"))
        act_count = sum(1 for s in scan.get("entry_signals", []) if s.get("approved"))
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
            if cfg.markets[Market.A_SHARE].enabled and cfg.markets[Market.A_SHARE].universe.dynamic_full_market:
                def _run_a_share_post_close() -> None:
                    try:
                        a_share_universe.refresh_and_sync(force_full_history=False)
                        _run_scheduled_scan()
                    except Exception as exc:
                        logger.warning("Scheduled A-share post-close sync failed: %s", exc)

                sched.add_job(
                    _run_a_share_post_close,
                    "cron",
                    day_of_week="mon-fri",
                    hour=15,
                    minute=18,
                    timezone="Asia/Shanghai",
                    id="a_share_post_close_sync",
                )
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
            "status": "DISCONNECTED",
            "total_eq_usd": 0.0,
            "avail_usd": 0.0,
            "margin_used_usd": 0.0,
            "unrealized_pnl_usd": 0.0,
            "positions": [],
            "synced_at": None,
            "last_valid_at": state.get("okx_last_valid_at"),
            "error": "",
        }
        creds = env_store.load_okx()
        if not creds.is_configured:
            empty["simulated"] = creds.simulated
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
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            state["okx_last_valid_at"] = now_iso
            data = {
                "connected": True,
                "simulated": creds.simulated,
                "source": "OKX_DEMO" if creds.simulated else "OKX_LIVE",
                "status": "CONNECTED_DEMO" if creds.simulated else "CONNECTED_LIVE",
                "total_eq_usd": total_eq,
                "avail_usd": avail,
                "margin_used_usd": imr,
                "unrealized_pnl_usd": upl,
                "positions": positions,
                "synced_at": now_iso,
                "last_valid_at": now_iso,
                "error": "",
            }
        except Exception as exc:
            logger.warning("Failed to fetch OKX funds for dashboard: %s", exc)
            data = {
                **empty,
                "simulated": creds.simulated,
                "source": "OKX_SYNC_FAILED",
                "status": "SYNC_FAILED",
                "error": str(exc)[:160],
            }

        state["okx_funds_cache"] = {"ts": now_mono, "data": data}
        return data

    def _evaluate_execution_permission(
        okx_funds: dict[str, Any],
        scan_data: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Split readiness strictly into Channel Connection, Reconcile Freshness, Scan Status & Execution Permission."""
        creds = env_store.load_okx()
        ks = ledger.get_kill_switch()
        sm = ledger.get_safe_mode()
        rec = ledger.get_last_reconcile_report()
        pending_oms = ledger.list_pending_oms_orders()
        pr = (scan_data or {}).get("portfolio_risk") or {}

        # 1. Channel connection
        if not creds.is_configured:
            ch_status = "DISCONNECTED"
            ch_label = "未配置 OKX 密钥"
        elif okx_funds.get("connected"):
            ch_status = "CONNECTED_DEMO" if creds.simulated else "CONNECTED_LIVE"
            ch_label = "OKX 模拟盘已连接" if creds.simulated else "OKX 实盘已连接"
        else:
            ch_status = "SYNC_FAILED"
            ch_label = f"OKX 同步失败: {okx_funds.get('error') or '请求异常'}"

        # 2. Reconcile status & freshness (stale if > 6 hours old)
        rec_status = str((rec or {}).get("status") or "NEVER_RUN")
        rec_checked_at = (rec or {}).get("checked_at")
        rec_stale = False
        rec_age_minutes: int | None = None
        if rec_checked_at:
            try:
                ts = datetime.fromisoformat(str(rec_checked_at).replace("Z", "+00:00"))
                age_sec = (datetime.now(timezone.utc) - ts).total_seconds()
                rec_age_minutes = max(0, int(age_sec // 60))
                if age_sec > 6 * 3600:
                    rec_stale = True
            except Exception:
                rec_stale = True

        if rec_status in {"MATCHED", "MISMATCH"} and (not rec_checked_at or (rec or {}).get("simulated") != creds.simulated):
            rec_stale = True
        effective_rec_status = "STALE" if rec_status == "MATCHED" and rec_stale else rec_status

        # 3. Blocking reasons for local ledger vs OKX exchange risk-increasing orders
        common_blocks: list[str] = []
        if sm.get("safe_mode"):
            common_blocks.append(f"安全模式锁定 ({sm.get('status')}): {sm.get('reason') or '需对账后人工确认解锁'}")
        if ks.get("active"):
            ks_mode = ks.get("mode", "BLOCK_NEW_ORDERS")
            common_blocks.append(f"全局急停激活 ({ks_mode}): {ks.get('reason') or '已禁止新开仓'}")
        if pr.get("risk_halt_triggered"):
            common_blocks.append(f"触发全局回撤停机线 (-{pr.get('current_drawdown_pct', 0):.2f}%)")

        okx_blocks = list(common_blocks)
        if ch_status == "DISCONNECTED":
            okx_blocks.append("OKX API 密钥未配置，无法向交易所下单")
        elif ch_status == "SYNC_FAILED":
            okx_blocks.append(f"OKX 通道同步失败（最后有效时间: {okx_funds.get('last_valid_at') or '无'}）")
        if creds.is_configured:
            if rec and rec.get("simulated") != creds.simulated:
                okx_blocks.append("账户环境已切换，请重新对账")
            if effective_rec_status == "MISMATCH":
                okx_blocks.append("本地与 OKX 持仓/止损对账存在差异 (MISMATCH)，禁止向该账户增仓")
            elif effective_rec_status == "UNKNOWN":
                okx_blocks.append("最近一次 OKX 保护单核验超时/未知 (UNKNOWN)，请先重查对账")
            elif effective_rec_status == "NEVER_RUN":
                okx_blocks.append("尚未执行首次 OKX 持仓与保护单对账")
            elif effective_rec_status == "STALE":
                okx_blocks.append(f"最近一次对账已过期（{rec_age_minutes} 分钟前），请先重新对账")
            elif effective_rec_status != "MATCHED":
                okx_blocks.append("尚未取得有效对账结果")
        if pending_oms:
            okx_blocks.append(f"存在 {len(pending_oms)} 笔待确认委托 (PENDING_RECONCILIATION)")

        return {
            "channel_status": ch_status,
            "channel_label": ch_label,
            "channel_synced_at": okx_funds.get("synced_at"),
            "channel_last_valid_at": okx_funds.get("last_valid_at"),
            "channel_error": okx_funds.get("error", ""),
            "environment": "demo" if creds.simulated else "live",
            "scan_status": "READY" if scan_data is not None else "NO_SCAN_YET",
            "reconcile_status": effective_rec_status,
            "reconcile_raw_status": rec_status,
            "reconcile_checked_at": rec_checked_at,
            "reconcile_age_minutes": rec_age_minutes,
            "reconcile_stale": rec_stale,
            "pending_oms_count": len(pending_oms),
            "local_ledger_allowed": len(common_blocks) == 0,
            "okx_execution_allowed": len(okx_blocks) == 0,
            "execution_allowed": len(okx_blocks) == 0,
            "blocking_reasons": okx_blocks,
            "local_blocking_reasons": common_blocks,
        }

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
        unrealized_pct = round((upl_usd / base_before_upl) * 100.0, 2) if (okx_funds["connected"] and base_before_upl > 1e-6) else None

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
                        "initial_capital": None,
                        "active_cash": round(avail_usd, 2),
                        "vault_locked": 0.0,
                        "margin_in_positions": m_margin,
                        "unrealized_pnl": m_upl,
                        "active_equity": round(total_eq_usd, 2),
                        "total_wealth": round(total_eq_usd, 2),
                        "total_wealth_cny": total_wealth_cny,
                        "return_pct": None,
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
            "okx_status": okx_funds.get("status", "DISCONNECTED"),
            "okx_synced_at": okx_funds.get("synced_at"),
            "okx_last_valid_at": okx_funds.get("last_valid_at"),
            "okx_demo_connected": okx_funds["connected"],
            "okx_demo_total_eq_usd": round(total_eq_usd, 2),
            "okx_demo_avail_usd": round(avail_usd, 2),
            "okx_demo_margin_used_usd": round(margin_usd, 2),
            "okx_demo_unrealized_pnl_usd": round(upl_usd, 2),
            "okx_demo_error": okx_funds["error"],
            "okx_positions": okx_positions if okx_funds["connected"] else [],
            "initial_capital_cny": None,
            "active_equity_cny": total_wealth_cny,
            "vault_locked_cny": 0.0,
            "total_wealth_cny": total_wealth_cny,
            "total_return_pct": None,
            "unrealized_return_pct": unrealized_pct,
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
            "version": "2.7.0",
            "rule_version": cfg.framework.rule_version,
            "config_hash": cfg.config_hash(),
            "deployment_commit": deploy_commit,
            "environment": cfg.system.environment,
            "safe_mode": ledger.get_safe_mode(),
            "markets": [m.value for m, mc in cfg.markets.items() if mc.enabled],
            "active_modules": ["TREND_BREAKOUT", "TONY_PYRAMID_ADDON"] if cfg.framework.enable_pyramiding else ["TREND_BREAKOUT"],
        }

    @app.get("/api/system-logic")
    def get_system_logic() -> dict[str, Any]:
        """Return live, config-synced YC_Trading v2.1 core rulebook."""
        fw = cfg.framework
        markets_matrix: list[dict[str, Any]] = []
        active_mods = ["TREND_BREAKOUT", "TONY_PYRAMID_ADDON"] if fw.enable_pyramiding else ["TREND_BREAKOUT"]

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
                "id": "TREND_BREAKOUT",
                "title": "核心入场 · 分市场趋势突破（日线 MA60 顺势）",
                "origin": "YC_Trading v2.4 主引擎（只赚趋势、不碰震荡）",
                "logic": f"日线 MA{fw.direction_ma_period} 确认主方向后执行日线 20 周期突破入场：A 股保持严苛蓄势收敛（BBWidth ≤ 120日 20%分位持续 ≥ 5根 + 突破20日高点 + ≥{fw.volume_confirm_mult}×放量）；美股科技龙头（{fw.execution_timeframes.get('US_STOCK', '1D')} 仅做多）与 BTC（{fw.execution_timeframes.get('BTC', '1D')} 多空双向）直接采用高效 20 周期趋势突破，下一根开盘执行。",
                "stop_rule": f"固定 {fw.initial_stop_atr_mult:g} × ATR({fw.atr_period}) 初始硬止损 + {f'MA{fw.pullback_ma_period} 收盘破位趋势跟踪（让中长线利润奔跑）' if fw.exit_mode == 'MA20_TRAILING' else f'固定 {fw.fixed_tp_r_mult:g}R 止盈'} + 依据消失退出（{'10根时间止损已关闭，避免洗出慢趋势' if not fw.enable_time_stop else f'{fw.time_stop_bars}根时间止损'}）。",
                "active_markets": ["A_SHARE", "US_STOCK", "BTC"],
                "status": "ACTIVE",
            },
            {
                "id": "HIGH_CONVICTION_SIZING",
                "title": "核心分级定仓 · A级高确定性 2x 重仓 / 高波 0.5x 防守",
                "origin": "无前视偏差客观结构评分模型（遇到大机会果断重仓）",
                "logic": f"低波起爆(LOW_VOL) + 60周期大级别突破 / 日线MA60早期启动(≤10%) + 均线零缠绕，综合评分 ≥ {fw.high_conviction_score_threshold:.0f} 分触发 A级 {fw.high_conviction_risk_mult:g}x 重仓（单笔风险 {fw.initial_risk_pct * fw.high_conviction_risk_mult * 100:.2f}%）；B级标准 {fw.initial_risk_pct * 100:.2f}%；HIGH_VOL 高波乱市自动减半至 0.5x 试探防插针。",
                "stop_rule": "同样严格受 2×ATR 交易所硬止损、组合总风险上限与三档阶梯回撤降仓约束。",
                "active_markets": ["A_SHARE", "US_STOCK", "BTC"],
                "status": "ACTIVE",
            },
            {
                "id": "TONY_PYRAMID_ADDON",
                "title": "核心滚仓 · 法师 Tony 正金字塔 4:2:1（同步上移全仓止损）",
                "origin": "HH/HL 纯价格结构接力与加速 + 滚仓三大铁律",
                "logic": f"趋势明确后，首仓浮盈达 +{fw.pyramid_trigger_r_steps[0]:g}R 在 HL/LH 顺势回调企稳接力点或 10 周期加速点开②仓（≤50%首仓），达 +{fw.pyramid_trigger_r_steps[1]:g}R 加速开③仓（≤25%首仓），三仓张数严格呈 4:2:1（57.1% / 28.6% / 14.3%）递减。",
                "stop_rule": "每次加仓强制同步抬升全仓合并止损：②仓触发「止损上移① · 利润兜底（不伤本金）」；③仓触发「止损上移② · 锁定盈利」；OKX 端自动撤销旧止损并重挂全仓合并新止损单。",
                "active_markets": ["A_SHARE", "US_STOCK", "BTC"] if fw.enable_pyramiding else [],
                "status": "ACTIVE" if fw.enable_pyramiding else "TOGGLED_OFF",
            },
        ]

        indicator_roles = [
            {"indicator": f"MA{fw.direction_ma_period} (日线)", "role": "唯一方向过滤器：连续2日站上=LONG_ONLY，跌破=SHORT_ONLY，近20日穿越≥3次=NO_TRADE"},
            {"indicator": f"MA{fw.pullback_ma_period} (执行周期)", "role": "主趋势跟踪离场线（收盘破位平仓，让利润奔跑）及 Tony 滚仓回调接力锚"},
            {"indicator": f"ATR({fw.atr_period})", "role": f"唯一波动率标尺：{fw.initial_stop_atr_mult:g}×ATR 初始止损、{fw.max_entry_gap_atr} ATR 跳空拒单、风险定仓与高低波状态切分"},
            {"indicator": f"{fw.breakout_lookback}/{60} 周期高低点 (+A股BBWidth)", "role": "核心趋势突破入场（A股叠加 BBWidth 120日20%分位收敛≥5根防震荡）与 60 周期大级别突破高确定性加分"},
            {"indicator": "成交量 (美股/A股) & 账户权益", "role": f"股票放量确认(≥{fw.volume_confirm_mult}×20均量)；全局风险定仓({fw.initial_risk_pct*100:.2f}%起)、{fw.max_portfolio_risk_pct*100:.0f}%总风险上限与 10/15/25% 阶梯回撤防爆"},
        ]

        return {
            "framework_config": fw.model_dump(),
            "indicator_roles": indicator_roles,
            "philosophy": {
                "core_motto": "只赚趋势的钱，不赚震荡的钱：日线 MA60 定方向，突破顺势入场，高概率大机会果断 2x 重仓，法师 Tony 正金字塔 4:2:1 滚仓同步抬止损，三档阶梯降仓永不爆仓",
                "constitution": [
                    {
                        "title": "1. 极简纯净：一指标一职责，彻底剔除噪音策略",
                        "detail": f"全系统仅保留日线 MA{fw.direction_ma_period}（方向）、执行周期 MA{fw.pullback_ma_period}（趋势跟踪）、ATR({fw.atr_period})（止损与波动率）与高低点突破结构；已永久删除所有历史冗余策略与多指标重复计票。",
                    },
                    {
                        "title": "2. 亏小钱、赚大钱 + 高确定性果断重仓",
                        "detail": f"常态首仓以损定仓 {fw.initial_risk_pct*100:.2f}%；遇低波大级别突破/早期起爆（≥{fw.high_conviction_score_threshold:.0f}分）自动 {fw.high_conviction_risk_mult:g}x 重仓至 {fw.initial_risk_pct*fw.high_conviction_risk_mult*100:.2f}%；高波乱市自动减半至 0.5x 防插针；全组合风险上限 {fw.max_portfolio_risk_pct*100:.0f}%（美股同向 ≤ {fw.max_correlated_us_risk_pct*100:.1f}%）。",
                    },
                    {
                        "title": "3. 法师 Tony 正金字塔 4:2:1 滚仓三大铁律",
                        "detail": "前提一：日线方向未破且价格结构创 HH/HL 回调接力或加速突破才加仓；前提二：每次加仓同步抬升全仓止损（①利润兜底不伤本金 / ②锁定正利润）；前提三：张数严格按 4:2:1（57.1% / 28.6% / 14.3%）递减，严禁浮亏摊平。",
                    },
                    {
                        "title": "4. 三档阶梯回撤防爆护城河（10% / 15% / 25%）",
                        "detail": f"回撤达 {fw.dd_tier1_pct*100:.0f}% 自动降仓至 {fw.dd_tier1_mult:.2f}x 并暂停重仓；回撤达 {fw.dd_tier2_pct*100:.0f}% 降至 {fw.dd_tier2_mult:.2f}x 且仅放行 A 级机会修复净值；触及 {fw.drawdown_halt_pct*100:.0f}% 触发 RISK_HALT 强平停机。",
                    },
                    {
                        "title": "5. 严防未来函数与跳空滑点拒单",
                        "detail": f"所有信号均采用收盘确认、下一根 K 线开盘执行；BTC 4H 严格读取前一日已收盘日线 MA60；开盘不利跳空超过 {fw.max_entry_gap_atr} ATR 自动拒单。",
                    },
                    {
                        "title": "6. 交易所托管止损 · 实盘物理隔离",
                        "detail": f"OKX 进场即托管交易所硬止损，滚仓确认全仓新止损后再撤旧保护；仅交易 BTC（最高 {cfg.markets[Market.BTC].max_leverage:.0f}x 多空）与 OKX 13 只主流美股科技龙头（最高 {cfg.markets[Market.US_STOCK].max_leverage:.0f}x 仅做多）；自动交易物理锁死在 OKX 模拟盘。",
                    },
                ],
            },
            "pipeline_layers": [
                {"layer": "部件 1", "name": "方向过滤器", "summary": f"日线 MA{fw.direction_ma_period} 连续 2 日确认 + 近 20 日穿越 ≥ 3 次强制 NO_TRADE（严防震荡磨损）。"},
                {"layer": "部件 2", "name": "核心突破入场 & 高确定性分级", "summary": f"A股蓄势收敛突破 / 美股科技与 BTC 20周期突破；客观评分 ≥{fw.high_conviction_score_threshold:.0f} 分自动 {fw.high_conviction_risk_mult:g}x 重仓，高波乱市 0.5x 防守。"},
                {"layer": "部件 3", "name": "法师 Tony 4:2:1 滚仓", "summary": f"+{fw.pyramid_trigger_r_steps[0]:g}R / +{fw.pyramid_trigger_r_steps[1]:g}R 利润垫下捕捉 HH/HL 回调接力与加速突破，按 4:2:1 递减加仓并同步抬升全仓止损。"},
                {"layer": "部件 4", "name": "趋势跟踪与机械离场", "summary": f"{fw.initial_stop_atr_mult:g}×ATR 初始止损 + {f'MA{fw.pullback_ma_period} 收盘破位跟踪（吃透中长线主升浪）' if fw.exit_mode == 'MA20_TRAILING' else f'固定 {fw.fixed_tp_r_mult:g}R 止盈'} + 依据消失退出。"},
                {"layer": "部件 5", "name": "三档阶梯降仓风控", "summary": f"组合风险 ≤ {fw.max_portfolio_risk_pct*100:.0f}% + 美股同向 ≤ {fw.max_correlated_us_risk_pct*100:.1f}% + 10%/15% 阶梯降仓 + {fw.drawdown_halt_pct*100:.0f}% RISK_HALT 强平。"},
                {"layer": "部件 6", "name": "统一日线执行与 OKX 托管", "summary": f"A股 {fw.execution_timeframes.get('A_SHARE', '1D')} / 美股 {fw.execution_timeframes.get('US_STOCK', '1D')} / BTC {fw.execution_timeframes.get('BTC', '1D')} + OKX 双向持仓/步长对齐/同步移止损托管 + 30 字段标准交易日志 + 防过拟合高原验证。"},
            ],
            "markets_matrix": markets_matrix,
            "strategies_catalog": strategies_meta,
            "addon_triggers": [
                {"name": "前提一 · 趋势明确 + HH/HL 结构延续才加", "rule": "日线 MA60 方向从未翻转，且价格创出更高高点(HH)/更低低点(LL)后，在顺势回调企稳接力点(HL/LH)或10周期趋势加速点才触发；首仓需先达 +1.25R 开②仓、+2.50R 趋势加速开③仓（高波乱市禁止滚仓）"},
                {"name": "前提二 · 每次加仓同步上移全仓止损", "rule": "加②仓触发「止损上移① · 利润兜底」将全仓止损同步抬升至合并成本保本位（不伤本金）；加③仓触发「止损上移② · 锁定盈利」将全仓止损抬升至合并均价上方锁死正利润（OKX 端自动撤旧止损并重挂覆盖全仓合并张数的新止损单）"},
                {"name": "前提三 · 分市场正金字塔严格递减 (A1/US1/BTC2)", "rule": "A股与美股最多加仓 1 次（首仓 + ≤50% 浮盈加仓，规避高位二次摩擦回吐）；BTC 保留完整 2 次 4:2:1（①57.1% → ②28.6% → ③14.3%），全链路代码硬锁，物理杜绝倒金字塔摊薄"},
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
                    {"tier": "A级 · 高确定性重仓 (HIGH)", "score_range": f"≥ {fw.high_conviction_score_threshold:.0f} 分 (低波起爆)", "trade_enabled": True, "probe_fraction_pct": 57, "target_position_pct": round(fw.initial_risk_pct * fw.high_conviction_risk_mult * 100, 2), "max_leverage": cfg.markets[Market.BTC].max_leverage, "risk_per_trade_pct": round(fw.initial_risk_pct * fw.high_conviction_risk_mult * 100, 2), "allow_pyramiding": fw.enable_pyramiding},
                    {"tier": "B级 · 标准趋势仓 (MEDIUM)", "score_range": "正常低波突破", "trade_enabled": True, "probe_fraction_pct": 57, "target_position_pct": round(fw.initial_risk_pct * 100, 2), "max_leverage": cfg.markets[Market.BTC].max_leverage, "risk_per_trade_pct": round(fw.initial_risk_pct * 100, 2), "allow_pyramiding": fw.enable_pyramiding},
                    {"tier": "防守级 · 高波减半 (LOW)", "score_range": "HIGH_VOL 高波防插针", "trade_enabled": True, "probe_fraction_pct": 50, "target_position_pct": round(fw.initial_risk_pct * 0.5 * 100, 2), "max_leverage": cfg.markets[Market.BTC].normal_leverage_cap, "risk_per_trade_pct": round(fw.initial_risk_pct * 0.5 * 100, 2), "allow_pyramiding": False},
                ],
            },
            "risk_params": {
                "breakeven_trigger_atr": fw.breakeven_trigger_r,
                "trailing_atr_mult": fw.initial_stop_atr_mult,
                "trailing_stop_mode": fw.exit_mode,
                "pyramiding_min_profit_atr": fw.pyramid_trigger_r_steps[0] if fw.pyramid_trigger_r_steps else 1.25,
                "pyramiding_max_adds": fw.max_adds,
                "pyramiding_market_rules": fw.market_pyramiding,
                "pyramiding_max_add_ratio": fw.pyramid_qty_ratios[0] if fw.pyramid_qty_ratios else 0.50,
                "pyramiding_cap_at_initial_leverage": True,
                "climax_trim_ratio_pct": 0,
                "climax_tight_atr_mult": fw.initial_stop_atr_mult,
                "high_amplitude_threshold_crypto_pct": 0,
                "high_amplitude_threshold_equity_pct": 0,
                "high_amplitude_leverage_mult": 0.5,
                "max_consecutive_losses": cfg.risk.max_consecutive_losses,
                "cooldown_bars": fw.time_stop_bars,
                "vault_trigger_gain_pct": round(cfg.risk.vault_trigger_gain_pct * 100, 0),
                "vault_skim_ratio_pct": round(cfg.risk.vault_skim_ratio * 100, 0),
                "enable_three_day_rule": False,
                "equity_leverage_tiers": [
                    {"min_multiple": 1.0, "leverage_cap": cfg.markets[Market.BTC].max_leverage},
                    {"min_multiple": 3.0, "leverage_cap": 5.0},
                    {"min_multiple": 10.0, "leverage_cap": 3.0},
                    {"min_multiple": 30.0, "leverage_cap": 1.0},
                ],
            },
            "evolution_history": [
                {
                    "round": "v1.1 稳健突破校准",
                    "change": "剔除高频回调与美股做空，采用收敛突破 + MA20 跟踪",
                    "global_return": "+40.7% (年化 +5.9%)",
                    "max_dd": "-9.1%",
                    "sharpe": "0.66",
                    "pf": "1.78 (盈亏比 3.85:1)",
                    "takeaway": "低回撤高盈亏比，但长期空仓导致年化偏低",
                },
                {
                    "round": "v2.0 高确定性重仓复利",
                    "change": "OKX 13只主流美股科技龙头 + 纯BTC + 分市场突破 + A级2.0x重仓/高波0.5x防守 + 10/15/25%阶梯降仓",
                    "global_return": "+150.7% (年化 +16.8%)",
                    "max_dd": "-14.0%",
                    "sharpe": "0.91 (卡玛 1.20)",
                    "pf": "1.66 (盈亏比 3.08:1)",
                    "takeaway": "大幅提升资金利用率，但尚缺正金字塔全仓同步移止损机制",
                },
                {
                    "round": "v2.1 法师Tony正金字塔滚仓",
                    "change": "融合 HH/HL 纯价格结构接力与加速 + 4:2:1(57%/29%/14%) 严格递减滚仓 + 加仓同步上移全仓止损，并清空废弃旧策略",
                    "global_return": "+149.6% (年化 +16.7%)",
                    "max_dd": "-13.8%",
                    "sharpe": "0.89 (卡玛 1.21)",
                    "pf": "1.65 (赔率 2.93:1)",
                    "takeaway": "10根时间止损仍会过早洗出慢趋势；手工加仓与止损替换异常需进一步硬锁",
                },
                {
                    "round": "v2.2 Tony原典深度融合",
                    "change": "关闭10根时间止损让慢趋势奔跑 + 独立TonyCanonicalStrategy对照 + 4:2:1手工/自动双重硬锁 + 交易想法累计风险封顶 + 加仓①保本手续费滑点缓冲 + OKX止损同步失败自动急停冻结",
                    "global_return": "+155.2% (年化 +17.1%)",
                    "max_dd": "-14.8%",
                    "sharpe": "0.90 (卡玛 1.15)",
                    "pf": "1.64 ~ 1.70 (赔率 3.39~3.51:1)",
                    "takeaway": "OOS收益跃升至 +114.8%，2倍交易摩擦抗压收益达 +113.5%，策略骨架基本定型",
                },
                {
                    "round": "v2.3 执行安全、分市场加仓与交易纪律升级",
                    "change": "四态紧急强平复查 + 撤单残余成交保留 + 同时间点组合HWM + 止损对账严校 + 正式启用 A1/US1/BTC2 分市场加仓 + 6页终端界面改版与观察池/交易计划/平仓复盘闭环",
                    "global_return": "+157.2% (2x摩擦 +122.2% / OOS +117.5%)",
                    "max_dd": "-14.8% (2x摩擦 -14.7%)",
                    "sharpe": "0.91 (2x摩擦 0.80)",
                    "pf": "67 CI + 9 专项验收全绿",
                    "takeaway": "BTC 4H MA20 离场平均持仓仅 2.3 天偏向短波段，需通过高原测试验证拉长至日线中长线周期",
                },
                {
                    "round": "v2.4 全日线 1D + MA30 长持升级",
                    "change": "经 44 轮 MA25~MA35 四维高原实证，三市场统一日线 1D 20日突破买点 + MA30 趋势跟踪长持离场（保留 A1/US1/BTC2 正金字塔）",
                    "global_return": "+199.1% (2x摩擦 +142.5% / OOS +139.0%)",
                    "max_dd": "-12.0% (2x摩擦 -13.3% / OOS -11.7%)",
                    "sharpe": "1.02 (2x摩擦 0.87 / OOS 1.44)",
                    "pf": "卡玛 1.69 (OOS 2.92 · 交易减35%)",
                    "takeaway": "在 1x、2x 摩擦、IS 与 OOS 四维全面夺冠；BTC 从 2.3 天短波段拉长至 15.8 天中线，美股收益翻倍至 +383.4%",
                },
                {
                    "round": "v2.5 Tony+肥宅反例全量审计 & 15x 杠杆上限（旧回测口径）",
                    "change": "完成 120 组四维消融（证伪剔除 ATR 收敛、假突破快撤、分层早退、过热拦加仓、5 档过早降仓、BTC 关空头）；BTC 与美股硬杠杆上限提至 15x（解耦常态定仓杠杆护栏 + OKX 合约实时限幅）；回测引擎固化 6 大趋势验收指标",
                    "global_return": "+199.1% (2x摩擦 +142.5% / OOS +139.0%)",
                    "max_dd": "-12.0% (2x摩擦 -13.3% / 强平未模拟)",
                    "sharpe": "1.02 (2x摩擦 0.87 / OOS 1.44)",
                    "pf": "去Top5 +85.4% · 加仓净赚 +72k · BTC大趋势 10/12",
                    "takeaway": "以实证守住极简趋势骨架，放开 BTC/美股 15x 杠杆上限同时防止低波窄止损叠出高额融资利息",
                },
                {
                    "round": "v2.6 组合分配与执行安全",
                    "change": "统一评分排序、市场持仓名额上限、3连亏5K线冷静期、严格2%想法/4%子账户风控、OKX张数级止损覆盖与先建后撤保护、OMS累计成交原子结算",
                    "global_return": "+110.2% (2x摩擦 +72.6% / OOS +81.2%)",
                    "max_dd": "-10.2% (2x摩擦 -11.5% / 强平未模拟)",
                    "sharpe": "1.00 (OOS 1.35 · 卡玛 2.17)",
                    "pf": "单笔期望 +0.55R (OOS +0.66R) · 组合峰值总杠杆 1.50x",
                    "takeaway": "彻底对齐回测与实盘风控口径，回撤压至 -10.2% 且期望提升至 +0.55R。",
                },
                {
                    "round": "v2.7 A股全市场海选 + 沪深300闸门 + S7强度主排序（当前上线）",
                    "change": "A股纳入全市场 3,016 只合规活跃股（剔除 ST/退市/北交所/小微/低流）；新增沪深300 MA60 多头总闸门（熊市空仓防守、存量仓位照常跟踪）；多标的突破竞争时启用 S7 强度主排序（3.0*clip(RS60,-0.3,1.5) + 0.5*log10(成交额亿元)），回测与实盘100%同源",
                    "global_return": "A股3年全市场 +78.05% (2x摩擦 +75.61% · 沪深300 +17.85%)",
                    "max_dd": "A股 -18.32% (2x摩擦 -18.12% · 沪深300 -22.95%)",
                    "sharpe": "0.99 (2x摩擦 0.99 · 卡玛 1.17)",
                    "pf": "4.04 (2x摩擦 4.09 · 唯一去Top5正收益 +1.0% / +0.8%)",
                    "takeaway": "2x成本下仅微降 2.44%，2026熊市逆势 +16.0%/+14.0%；剔除放量追高(H4/F1-F3)过拟合陷阱，聚焦机构强势领涨主线。",
                },
            ],
        }

    @app.get("/api/universe")
    def get_universe() -> dict[str, Any]:
        active_mods = ["TREND_BREAKOUT", "TONY_PYRAMID_ADDON"] if cfg.framework.enable_pyramiding else ["TREND_BREAKOUT"]
        out: dict[str, Any] = {}
        for m, mc in cfg.markets.items():
            out[m.value] = {
                "benchmark": mc.benchmark,
                "currency": mc.currency,
                "allow_short": mc.allow_short,
                "max_leverage": mc.max_leverage,
                "routed_strategies": active_mods,
                "symbols": list(dict.fromkeys([mc.benchmark] + mc.universe.all_symbols)),
                "dynamic_full_market": mc.universe.dynamic_full_market,
            }
        return out

    @app.get("/api/a-share/universe")
    def get_a_share_universe(
        q: str = Query(default="", max_length=32),
        limit: int = Query(default=60, ge=1, le=200),
    ) -> dict[str, Any]:
        status = a_share_universe.get_status()
        df = a_share_universe.load_universe_df()
        items: list[dict[str, Any]] = []
        if not df.empty:
            view = df
            term = q.strip().upper()
            if term:
                mask = (
                    view["symbol"].astype(str).str.upper().str.contains(term, regex=False)
                    | view["code"].astype(str).str.upper().str.contains(term, regex=False)
                    | view["name"].astype(str).str.upper().str.contains(term, regex=False)
                )
                view = view.loc[mask]
            cols = [c for c in ["symbol", "code", "name", "close", "change_pct", "float_mktcap_yi", "amount", "turnover_pct", "pe", "pb"] if c in view.columns]
            items = view[cols].head(limit).to_dict(orient="records")
        return {**status, "items": items}

    @app.post("/api/a-share/sync")
    def sync_a_share_universe(force_full_history: bool = Query(default=False)) -> dict[str, Any]:
        if not cfg.markets[Market.A_SHARE].universe.dynamic_full_market:
            raise HTTPException(status_code=400, detail="当前配置未开启全市场 A 股海选池")
        return a_share_universe.start_background_sync(force_full_history=force_full_history)

    # --- Dashboard, Read-Only Snapshot & Live Scanner ---

    def _build_state_payload(scan: dict[str, Any] | None, *, force_okx_refresh: bool = False) -> dict[str, Any]:
        accounts = ledger.get_market_accounts()
        okx_funds = _fetch_okx_demo_funds(force=force_okx_refresh)
        global_acct = _compute_global_summary({"accounts": accounts}, force_okx_refresh=False)
        perm = _evaluate_execution_permission(okx_funds, scan)
        creds = env_store.load_okx()
        return {
            "has_scan": scan is not None,
            "scanned_at": scan["scanned_at"] if scan is not None else "",
            "a_share_universe": a_share_universe.get_status(),
            "a_share_scan_stats": (scan or {}).get("a_share_scan_stats"),
            "global": global_acct,
            "regimes": scan["regimes"] if scan is not None else {},
            "pending_exits": ledger.pending_exits(),
            "watchlist": (scan or {}).get("watchlist", []),
            "data_gaps": (scan or {}).get("data_gaps", []),
            "entry_signals": scan["entry_signals"] if scan is not None else [],
            "position_monitors": scan["position_monitors"] if scan is not None else [],
            "alerts": ledger.list_alerts(limit=50),
            "webhooks": ledger.get_webhook_config(),
            "kill_switch": ledger.get_kill_switch(),
            "safe_mode": ledger.get_safe_mode(),
            "last_reconcile": ledger.get_last_reconcile_report(),
            "last_flatten": ledger.get_last_flatten_report(),
            "execution_permission": perm,
            "portfolio_risk": (scan.get("portfolio_risk", {}) if scan is not None else {}),
            "framework_config": cfg.framework.model_dump(),
            "okx_config": creds.masked_summary(),
            "okx_auto": ledger.get_okx_auto_config(),
            "oms_orders": ledger.list_oms_orders(limit=40),
            "pending_oms": ledger.list_pending_oms_orders(),
            "runtime_meta": {
                "version": "2.6.0",
                "rule_version": cfg.framework.rule_version,
                "config_hash": cfg.config_hash(),
                "deployment_commit": deploy_commit,
                "environment": cfg.system.environment,
            },
            "scoring_tiers": {
                "low_max": 50.0,
                "medium_max": cfg.framework.high_conviction_score_threshold,
            },
        }

    @app.get("/api/snapshot")
    def get_snapshot(refresh_okx: bool = Query(default=False)) -> dict[str, Any]:
        """Strictly read-only status snapshot for polling & initial render (NEVER runs a scan or pushes alerts)."""
        return _build_state_payload(state["last_scan"], force_okx_refresh=refresh_okx)

    @app.get("/api/dashboard")
    def get_dashboard(
        refresh: bool = Query(default=False),
        scan: bool = Query(default=True),
    ) -> dict[str, Any]:
        if scan or (state["last_scan"] is None and refresh):
            state["last_scan"] = scanner.scan_all(refresh=refresh, push_webhooks=False)
        return _build_state_payload(state["last_scan"], force_okx_refresh=refresh)

    @app.get("/api/framework/config")
    def get_framework_config() -> dict[str, Any]:
        return cfg.framework.model_dump()

    @app.put("/api/framework/config")
    def update_framework_config(req: FrameworkConfigReq) -> dict[str, Any]:
        if req.exit_mode not in {"FIXED_2R", "MA20_TRAILING"}:
            raise HTTPException(status_code=400, detail="exit_mode 必须为 FIXED_2R 或 MA20_TRAILING")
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

    @app.get("/api/safe-mode")
    def get_safe_mode() -> dict[str, Any]:
        return ledger.get_safe_mode()

    @app.post("/api/safe-mode/ack")
    def acknowledge_safe_mode() -> dict[str, Any]:
        return ledger.acknowledge_safe_mode(
            rule_version=cfg.framework.rule_version,
            config_hash=cfg_hash,
            deployment_commit=deploy_commit,
        )

    @app.post("/api/kill-switch")
    def set_kill_switch(req: KillSwitchReq) -> dict[str, Any]:
        ks = ledger.set_kill_switch(req.active, req.reason, mode=req.mode)
        if req.active:
            ledger.save_okx_auto_config({"enabled": False})
        ledger.record_alert(
            market="GLOBAL",
            symbol="KILL_SWITCH",
            alert_type="KILL_SWITCH",
            severity="CRITICAL" if req.active else "INFO",
            title="🔴 全局禁止新开仓已激活（不平已有仓）" if req.active else "🟢 全局新开仓限制已解除",
            message=f"- **模式**: `{ks.get('mode', 'NONE')}`\n- **原因**: {ks.get('reason', '')}",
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
            # P0-2: Consume the single authoritative stop_price from the strategy signal!
            stop_px = sig.stop_price if sig.stop_price > 0 else (
                sig.signal_close - fw.initial_stop_atr_mult * sig.signal_atr
                if is_long
                else sig.signal_close + fw.initial_stop_atr_mult * sig.signal_atr
            )
            tier_tag = "A级" if sig.conviction_tier == "HIGH" else ""
            markers.append(
                {
                    "time": _fmt_time(sig.timestamp),
                    "position": "belowBar" if is_long else "aboveBar",
                    "color": "#10b981" if is_long else "#ef4444",
                    "shape": "arrowUp" if is_long else "arrowDown",
                    "text": f"{tier_tag}突破{'多' if is_long else '空'}",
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
            price_lines.append({
                "price": float(p["avg_entry_price"]),
                "color": "#38bdf8",
                "title": f"已确认均价 ({p['direction']})",
                "style": "solid",
                "kind": "confirmed",
            })
            price_lines.append({
                "price": float(p["current_stop_price"]),
                "color": "#f59e0b",
                "title": "生效保护止损",
                "style": "solid",
                "kind": "confirmed",
            })
            init_r = abs(float(p["avg_entry_price"]) - float(p["initial_stop_price"]))
            if init_r > 0 and fw.exit_mode == "FIXED_2R":
                tp_px = (
                    float(p["avg_entry_price"]) + fw.fixed_tp_r_mult * init_r
                    if p["direction"] == "LONG"
                    else float(p["avg_entry_price"]) - fw.fixed_tp_r_mult * init_r
                )
                price_lines.append({
                    "price": round(tp_px, 4),
                    "color": "#10b981",
                    "title": f"计划目标 ({fw.fixed_tp_r_mult:g}R)",
                    "style": "dashed",
                    "kind": "planned",
                })
        # Also draw planned stop line for the latest strategy signal (dashed)
        if fw_sigs:
            last_sig = fw_sigs[-1]
            if last_sig.timestamp >= cutoff:
                s_stop = last_sig.stop_price if last_sig.stop_price > 0 else (
                    last_sig.signal_close - fw.initial_stop_atr_mult * last_sig.signal_atr
                    if last_sig.direction == Direction.LONG
                    else last_sig.signal_close + fw.initial_stop_atr_mult * last_sig.signal_atr
                )
                price_lines.append({
                    "price": round(float(last_sig.signal_close), 4),
                    "color": "#94a3b8",
                    "title": f"计划参考价 ({last_sig.direction.value})",
                    "style": "dashed",
                    "kind": "planned",
                })
                price_lines.append({
                    "price": round(float(s_stop), 4),
                    "color": "#ef4444",
                    "title": "计划止损线",
                    "style": "dashed",
                    "kind": "planned",
                })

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
                    "atr": _clean_float(ind_df.loc[ts, "atr14"]),
                }
            )

        active_mods = ["TREND_BREAKOUT", "TONY_PYRAMID_ADDON"] if fw.enable_pyramiding else ["TREND_BREAKOUT"]
        tz_label = "UTC" if market == Market.BTC else ("Asia/Shanghai" if market == Market.A_SHARE else "America/New_York")
        return {
            "market": market.value,
            "symbol": symbol,
            "timeframe": exec_tf.value,
            "trail_ma_period": fw.pullback_ma_period,
            "timezone": tz_label,
            "last_bar_time": str(tail_df.index[-1]),
            "bar_count": len(candles),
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

    def _validate_signal(plan: TradePlan | None, market: Market, symbol: str, direction: Direction) -> dict[str, Any]:
        if not plan or not plan.signal_date:
            return {}
        key = (market.value, symbol, direction.value)
        signal = next((s for s in (state["last_scan"] or {}).get("entry_signals", [])
                       if (s["market"], s["symbol"], s["direction"]) == key
                       and s["signal_date"] == plan.signal_date and s["approved"]), None)
        if not signal or not signal.get("confirmed_at"):
            raise HTTPException(status_code=400, detail="原信号已失效，请重新扫描")
        confirmed = pd.to_datetime(signal["confirmed_at"], utc=True)
        last_exit = ledger.last_exits().get(key)
        if last_exit and confirmed <= pd.to_datetime(last_exit, utc=True):
            raise HTTPException(status_code=400, detail="已平仓，请等待新的同向信号")
        if market == Market.BTC:
            duration = pd.Timedelta(hours=4 if signal["timeframe"] == "4H" else 24)
            if pd.Timestamp.now(tz="UTC") >= confirmed + duration:
                raise HTTPException(status_code=400, detail="信号已跨执行周期，请重新扫描")
        return signal

    @app.post("/api/positions")
    def open_position(req: OpenPositionReq) -> dict[str, Any]:
        _validate_signal(req.plan, req.market, req.symbol, req.direction)
        # P0-6: Route manual open through the EXACT same PreTradeRiskGate as automated orders!
        gate = risk_gate.check_order(
            market=req.market,
            inst_id=req.symbol,
            symbol=req.symbol,
            direction=req.direction,
            size=req.quantity,
            leverage=req.leverage,
            stop_loss_price=req.stop_price,
            ref_price=req.entry_price,
            is_addon=False,
            check_exchange_env=False,
            check_duplicate=False,
        )
        if not gate.passed:
            raise HTTPException(status_code=400, detail=gate.reason)
        try:
            return ledger.open_manual_position(
                plan=req.plan.model_dump() if req.plan else None,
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

    @app.put("/api/positions/{position_id}/review")
    def review_position(position_id: str, req: ReviewReq) -> dict[str, str]:
        try:
            return ledger.review_closed(position_id, req.label, req.lesson)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=exc.args[0]) from exc

    @app.post("/api/positions/{position_id}/add")
    def pyramid_add(position_id: str, req: PyramidAddReq) -> dict[str, Any]:
        # P0-6: Route manual pyramid add through PreTradeRiskGate (Safe Mode, Kill Switch, Pending Rec Lock, Stop Geometry)!
        open_pos = next((p for p in ledger.list_positions(status="OPEN") if p["position_id"] == position_id), None)
        if open_pos is None:
            raise HTTPException(status_code=404, detail=f"Open position {position_id} not found")
        eff_stop = req.new_stop_price if req.new_stop_price is not None else float(open_pos["current_stop_price"])
        gate = risk_gate.check_order(
            market=Market(open_pos["market"]),
            inst_id=str(open_pos["symbol"]),
            symbol=str(open_pos["symbol"]),
            direction=Direction(open_pos["direction"]),
            size=req.add_quantity,
            leverage=float(open_pos["leverage"]),
            stop_loss_price=eff_stop,
            ref_price=req.add_price,
            is_addon=True,
            check_exchange_env=False,
            check_duplicate=False,
        )
        if not gate.passed:
            raise HTTPException(status_code=400, detail=gate.reason)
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

    @app.post("/api/alerts/{alert_id}/resolve")
    def resolve_alert(alert_id: str) -> dict[str, Any]:
        try:
            return ledger.resolve_alert(alert_id)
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
        clean_id = inst_id.strip().upper()
        px = adapter.get_ticker_price(clean_id)
        if px is None:
            raise HTTPException(status_code=502, detail=f"无法获取 {clean_id} 实时行情价")
        return {
            "inst_id": clean_id,
            "last": px,
            "quoted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "environment": "demo" if adapter.creds.simulated else "live",
        }

    @app.post("/api/okx/order-preview")
    def preview_okx_order(req: OKXOrderPreviewReq) -> dict[str, Any]:
        """Authoritative server-side contract spec conversion, risk estimation & execution-permission preview."""
        adapter = _okx_adapter()
        inst_id = (req.inst_id or resolve_okx_inst_id(req.market, req.symbol, req.inst_type)).strip().upper()
        is_swap = inst_id.endswith("-SWAP") or req.inst_type.upper() == "SWAP"
        env_label = "demo" if adapter.creds.simulated else "live"
        okx_funds = _fetch_okx_demo_funds(force=False)
        perm = _evaluate_execution_permission(okx_funds, state["last_scan"])

        blocking: list[str] = list(perm["blocking_reasons"])
        warnings: list[str] = []

        # 1. Fetch instrument spec from OKX (NEVER hardcode ct_val!)
        spec_ok = False
        spec: dict[str, Any] = {}
        try:
            spec = adapter.get_instrument_spec(inst_id)
            spec_ok = True
        except Exception as exc:
            blocking.append(f"无法获取 {inst_id} 合约规格（面值/步长）: {exc}")

        ct_val = float(spec.get("ct_val", 1.0)) if (spec_ok and is_swap) else 1.0
        ct_val_ccy = str(spec.get("ct_val_ccy", req.symbol.split("/")[0])) if is_swap else req.symbol.split("/")[0]
        lot_sz = float(spec.get("lot_sz", 0.0)) if spec_ok else 0.0
        min_sz = float(spec.get("min_sz", 0.0)) if spec_ok else 0.0
        tick_sz = float(spec.get("tick_sz", 0.0)) if spec_ok else 0.0
        inst_max_lever = float(spec.get("max_lever", cfg.markets[req.market].max_leverage)) if spec_ok else cfg.markets[req.market].max_leverage

        # 2. Fetch real-time quote price
        quote_price: float | None = None
        quoted_at: str | None = None
        try:
            quote_price = adapter.get_ticker_price(inst_id)
            if quote_price and quote_price > 0:
                quoted_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            quote_price = None

        if quote_price is None or quote_price <= 0:
            blocking.append(f"无法获取 {inst_id} 实时行情价，禁止提交")

        entry_ref = float(req.limit_price) if (req.order_type.lower() == "limit" and req.limit_price and req.limit_price > 0) else float(quote_price or 0.0)

        # 3. Validate direction vs stop price
        if entry_ref > 0:
            if req.direction == Direction.LONG and req.stop_loss_price >= entry_ref:
                blocking.append(f"做多止损价 ({req.stop_loss_price}) 必须低于入场参考价 ({entry_ref})")
            elif req.direction == Direction.SHORT and req.stop_loss_price <= entry_ref:
                blocking.append(f"做空止损价 ({req.stop_loss_price}) 必须高于入场参考价 ({entry_ref})")

        # 4. Convert desired base quantity -> exact OKX contract size (or validate direct contracts) — NEVER pad 0 to 0.01!
        contracts = 0.0
        base_qty = 0.0
        if spec_ok:
            if req.desired_contracts is not None:
                raw_sz = float(req.desired_contracts)
                if raw_sz <= 0:
                    blocking.append("下单数量必须大于 0")
                elif lot_sz > 0:
                    contracts = float(adapter.format_to_step(raw_sz, str(spec.get("lot_sz_str", lot_sz))))
                    if contracts < min_sz or contracts <= 0:
                        blocking.append(f"下单数量 ({raw_sz}) 低于交易所最小步长/最小张数 ({min_sz})")
                else:
                    contracts = raw_sz
                base_qty = contracts * ct_val if is_swap else contracts
            elif req.desired_base_qty is not None:
                if req.desired_base_qty <= 0:
                    blocking.append("建议资产数量为 0，无法生成有效委托")
                else:
                    if is_swap:
                        contracts = adapter.convert_base_qty_to_okx_sz(
                            req.desired_base_qty,
                            ct_val=ct_val,
                            lot_sz=float(lot_sz or 0.01),
                            min_sz=float(min_sz or 0.01),
                        )
                        if contracts <= 0:
                            blocking.append(
                                f"建议资产数量 ({req.desired_base_qty:g} {ct_val_ccy}) 折算后低于最小下单张数 {min_sz} 张（每张={ct_val:g} {ct_val_ccy}）"
                            )
                        base_qty = contracts * ct_val
                    else:
                        contracts = float(adapter.format_to_step(req.desired_base_qty, str(spec.get("lot_sz_str", lot_sz or "0.0001"))))
                        if contracts < min_sz or contracts <= 0:
                            blocking.append(f"现货数量 ({req.desired_base_qty:g}) 低于最小步长 {min_sz}")
                        base_qty = contracts
            else:
                blocking.append("请填写下单张数或资产数量")

        # 5. PreTradeRiskGate check when we have valid size & price
        if contracts > 0 and entry_ref > 0 and quote_price and quote_price > 0:
            gate = risk_gate.check_order(
                market=req.market,
                inst_id=inst_id,
                symbol=req.symbol,
                direction=req.direction,
                size=contracts,
                leverage=req.leverage,
                stop_loss_price=req.stop_loss_price,
                ref_price=quote_price,
                limit_price=req.limit_price,
                ct_val=ct_val,
            )
            if not gate.passed:
                blocking.append(f"事前风控拦截: {gate.reason}")

        # 6. Margin, fee/slippage assumption & stop-loss scenario estimation (explicitly NOT guaranteed max loss!)
        m_cfg = cfg.markets[req.market]
        fx = cfg.fx_to_base(m_cfg.currency)
        notional_usd = base_qty * entry_ref if (base_qty > 0 and entry_ref > 0) else 0.0
        est_margin_usd = notional_usd / max(1.0, min(req.leverage, inst_max_lever)) if notional_usd > 0 else 0.0
        cost_rate = 2.0 * (m_cfg.commission_rate + m_cfg.slippage_bps / 10000.0)
        est_cost_usd = notional_usd * cost_rate
        stop_dist = abs(entry_ref - req.stop_loss_price) if entry_ref > 0 else 0.0
        scenario_loss_usd = base_qty * stop_dist + est_cost_usd if (base_qty > 0 and stop_dist > 0) else 0.0
        scenario_loss_cny = scenario_loss_usd * fx

        denom_cny, committed, idea, missing = portfolio_exposure(ledger, cfg, state["last_scan"], req.market, req.symbol)
        if missing or denom_cny <= 0:
            blocking.append("组合估值或待成交风险不完整，请刷新扫描并对账")
        okx_eq_usd = float(okx_funds.get("total_eq_usd", 0.0)) if okx_funds.get("connected") else 0.0
        if okx_eq_usd <= 0:
            blocking.append("OKX 账户权益不可用")
        okx_pct = 100 * scenario_loss_usd / okx_eq_usd if okx_eq_usd > 0 else 0.0
        added_risk_pct = 100 * scenario_loss_cny / denom_cny if denom_cny > 0 else 0.0
        post_risk_pct = 100 * (committed + scenario_loss_cny) / denom_cny if denom_cny > 0 else 0.0
        if okx_pct > 100 * cfg.framework.max_sub_account_trade_risk_pct:
            blocking.append("本单止损情景损失超过 OKX 子账户风险上限")
        if idea + scenario_loss_cny > denom_cny * cfg.framework.idea_max_risk_pct:
            blocking.append("同一标的累计风险超过单一交易想法上限")
        if post_risk_pct > 100 * cfg.framework.max_portfolio_risk_pct:
            blocking.append("下单后组合风险超过上限")
        if req.order_type == "market" and req.limit_price is not None:
            blocking.append("市价单不能指定限价")
        if req.order_type not in {"market", "limit"} or (req.order_type == "limit" and not (req.limit_price and req.limit_price > 0)):
            blocking.append("订单类型或限价无效")

        # 7. Strategy override diff (if user modified strategy-recommended stop or qty)
        strategy_diff: list[str] = []
        if req.strategy_stop_price and abs(req.stop_loss_price - req.strategy_stop_price) / max(req.strategy_stop_price, 1e-6) > 0.001:
            strategy_diff.append(f"止损价已手工修改：{req.strategy_stop_price:g} → {req.stop_loss_price:g}")
        if req.strategy_qty and base_qty > 0 and abs(base_qty - req.strategy_qty) / max(req.strategy_qty, 1e-6) > 0.05:
            strategy_diff.append(f"折合资产量与策略建议存在差异：建议 {req.strategy_qty:g} vs 当前 {base_qty:g}")
        if req.leverage > inst_max_lever:
            blocking.append(f"杠杆 {req.leverage}x 超过 {inst_id} 交易所上限 {inst_max_lever}x")
        if okx_funds.get("connected") and est_margin_usd > float(okx_funds.get("avail_usd", 0.0)):
            blocking.append(f"预计保证金 ${est_margin_usd:.2f} 高于当前可用保证金 ${float(okx_funds.get('avail_usd', 0.0)):.2f}")

        # Deduplicate blocking reasons cleanly
        dedup_blocking = list(dict.fromkeys(blocking))
        return {
            "inst_id": inst_id,
            "inst_type": "SWAP" if is_swap else "SPOT",
            "environment": env_label,
            "spec_ok": spec_ok,
            "ct_val": ct_val,
            "ct_val_ccy": ct_val_ccy,
            "lot_sz": lot_sz,
            "min_sz": min_sz,
            "tick_sz": tick_sz,
            "inst_max_lever": inst_max_lever,
            "unit_label": f"张（1张 = {ct_val:g} {ct_val_ccy}）" if is_swap else f"{ct_val_ccy}（现货）",
            "contracts": round(contracts, 6),
            "base_qty": round(base_qty, 6),
            "quote_price": quote_price,
            "quoted_at": quoted_at,
            "entry_ref": round(entry_ref, 4),
            "notional_usd": round(notional_usd, 2),
            "estimated_margin_usd": round(est_margin_usd, 2),
            "cost_assumption_pct": round(cost_rate * 100.0, 3),
            "estimated_fee_slippage_usd": round(est_cost_usd, 2),
            "scenario_stop_loss_usd": round(scenario_loss_usd, 2),
            "scenario_stop_loss_cny": round(scenario_loss_cny, 2),
            "okx_added_risk_pct": round(okx_pct, 3),
            "stress_loss_usd": round(scenario_loss_usd + 0.5 * base_qty * stop_dist, 2),
            "added_risk_pct": round(added_risk_pct, 3),
            "post_order_portfolio_risk_pct": round(post_risk_pct, 3),
            "strategy_diff": strategy_diff,
            "warnings": warnings,
            "can_submit": len(dedup_blocking) == 0,
            "blocking_reasons": dedup_blocking,
        }

    @app.post("/api/okx/positions/stop")
    def update_okx_exchange_stop(req: OKXUpdateStopReq) -> dict[str, Any]:
        """Explicitly update the OKX EXCHANGE protective stop-loss algo order (distinct from local ledger stop edit)."""
        adapter = _okx_adapter()
        if not adapter.creds.is_configured:
            raise HTTPException(status_code=400, detail="OKX API 密钥未配置，无法修改交易所保护单")
        if req.simulated != adapter.creds.simulated:
            raise HTTPException(status_code=409, detail="账户环境已变化，请刷新并重新确认")
        try:
            cfg.assert_exchange_allowed(simulated=adapter.creds.simulated)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            res = adapter.replace_position_stop_loss(
                inst_id=req.inst_id.strip().upper(),
                direction=req.direction,
                total_size=req.size,
                new_stop_loss_price=req.new_stop_price,
                mgn_mode=req.mgn_mode,
                pos_side=req.pos_side,
            )
            ledger.record_alert(
                market="BTC" if req.inst_id.upper().startswith("BTC-") else "US_STOCK",
                symbol=req.inst_id.upper(),
                alert_type="EXCHANGE_STOP_UPDATED",
                severity="INFO",
                title=f"交易所保护止损已更新 | {req.inst_id.upper()}",
                message=f"- 方向: `{req.direction.value}` | 张数: `{req.size}` | 新交易所止损价: `{req.new_stop_price}`",
            )
            return {"status": "UPDATED", "inst_id": req.inst_id.upper(), "new_stop_price": res["stop_loss_price"], "result": res}
        except Exception as exc:
            ledger.save_okx_auto_config({"enabled": False})
            ledger.save_reconcile_report({
                "checked_at": datetime.now(timezone.utc).isoformat(), "status": "UNKNOWN",
                "simulated": adapter.creds.simulated, "matched_count": 0, "discrepancies": [],
                "auto_trading_paused": True, "summary": "保护单修改未确认，请重新对账",
            })
            raise HTTPException(status_code=502, detail=f"修改 OKX 交易所保护止损未确认，请重新对账。{exc}") from exc

    @app.post("/api/okx/emergency-flatten")
    def trigger_emergency_flatten(req: EmergencyFlattenReq) -> dict[str, Any]:
        """Dedicated emergency flatten handler (distinct from BLOCK_NEW_ORDERS kill switch)."""
        adapter = _okx_adapter()
        trader = OKXDemoAutoTrader(cfg, warehouse, ledger, scanner, adapter)
        res = trader.emergency_flatten_all(req.reason, push_webhooks=req.push_webhooks)
        saved = ledger.save_flatten_report(res)
        state["okx_funds_cache"] = None
        return saved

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
        # Server-side re-check: block OKX risk-increasing orders when reconcile has explicit discrepancy or unknown protection
        last_rec = ledger.get_last_reconcile_report()
        if last_rec and str(last_rec.get("status", "")) in {"MISMATCH", "UNKNOWN"}:
            raise HTTPException(
                status_code=400,
                detail=f"对账状态异常 ({last_rec.get('status')})，已禁止向 OKX 账户增加新风险，请先完成对账修复！",
            )
        inst_id = req.inst_id or resolve_okx_inst_id(req.market, req.symbol, req.inst_type)
        # Always fetch independent live market price for fat-finger limit deviation check (NEVER substitute limit_price!)
        try:
            ref_px = adapter.get_ticker_price(inst_id)
        except Exception:
            ref_px = None
        if not ref_px or ref_px <= 0:
            raise HTTPException(status_code=502, detail=f"无法获取 {inst_id} 实时参考市价，拒绝提交")
        if req.limit_price and abs(req.limit_price - ref_px) / ref_px > risk_gate.max_price_deviation_pct:
            raise HTTPException(status_code=400, detail="限价偏离实时市价超过胖手指上限")
        if not req.plan:
            raise HTTPException(status_code=400, detail="请填写入场理由、失效条件及退出规则")
        strategy = _validate_signal(req.plan, req.market, req.symbol, req.direction)
        verified = PositionReconciler(cfg, ledger, adapter).reconcile(push_wechat=False)
        if verified["status"] != "MATCHED":
            raise HTTPException(status_code=400, detail="提交前对账未通过，禁止扩大风险")
        _fetch_okx_demo_funds(force=True)
        preview = preview_okx_order(OKXOrderPreviewReq(
            market=req.market, symbol=req.symbol, inst_id=inst_id, inst_type=req.inst_type,
            direction=req.direction, desired_contracts=req.size, stop_loss_price=req.stop_loss_price,
            leverage=req.leverage, order_type=req.order_type, limit_price=req.limit_price,
            strategy_stop_price=strategy.get("stop_price"), strategy_qty=strategy.get("suggested_qty"),
        ))
        if not preview["can_submit"]:
            raise HTTPException(status_code=400, detail=" / ".join(preview["blocking_reasons"]))
        if abs(preview["contracts"] - req.size) > 1e-9:
            raise HTTPException(status_code=400, detail="数量不符合合约步长，请重新预览")
        if preview["strategy_diff"] and not req.plan.override_reason:
            raise HTTPException(status_code=400, detail="请说明偏离策略的原因")
        ref_px, ct_val = preview["quote_price"], preview["ct_val"]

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
                plan=req.plan.model_dump(),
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
                "gross_leverage": round(float(r.get("gross_leverage", 0)), 4),
                "net_leverage": round(float(r.get("net_leverage", 0)), 4),
                "open_risk_pct": round(float(r.get("open_risk_pct", 0.0)), 3),
                "drawdown_pct": round(float(r.get("drawdown_pct", 0.0)), 2),
            }
            for ts, r in eq.iterrows()
        ]
        per_market_curves: dict[str, list[dict[str, Any]]] = {}
        per_market_summaries: list[dict[str, Any]] = []
        for m, ms in bl.market_summaries.items():
            per_market_summaries.append({
                **asdict(ms), "max_open_positions": cfg.markets[m].max_open_positions,
                "peak_open_symbols": int(bl.market_curves[m]["open_symbols"].max()) if m in bl.market_curves else 0,
            })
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
        gs_dict["max_adds_by_market"] = {
            m.value: cfg.framework.pyramiding_rules_for(m)[0] if cfg.framework.enable_pyramiding else 0
            for m in bl.market_summaries
        }
        gs_dict["peak_gross_date"] = str(eq["gross_leverage"].idxmax().date()) if not eq.empty else None
        gs_dict["peak_abs_net"] = round(float(eq["net_leverage"].abs().max()), 3) if not eq.empty else None
        # Backwards-compatible aliases for existing UI KPI cards
        gs_dict["vault_locked"] = 0.0
        gs_dict["final_total_wealth"] = gs.final_equity
        gs_dict["wear_pct_of_initial"] = round(gs.total_costs / max(gs.initial_capital, 1.0) * 100.0, 2)

        # Compute last trade exit time & longest flat/halted streak for auditability
        last_exit_time = max((str(t.exit_time) for t in bl.trades), default=None)
        longest_flat_days = 0
        if not eq.empty:
            if last_exit_time:
                try:
                    last_ts = pd.Timestamp(last_exit_time).normalize()
                    longest_flat_days = max(0, int((eq.index[-1] - last_ts).days))
                except Exception:
                    longest_flat_days = 0
            else:
                longest_flat_days = max(0, int((eq.index[-1] - eq.index[0]).days))

        return {
            "start": start,
            "end": end,
            "rule_version": bl.rule_version,
            "big_winners": big_winners(bl.trades, cfg),
            "exit_mode": bl.exit_mode,
            "insufficient_data": len(trades_dicts) == 0,
            "last_trade_exit_time": last_exit_time,
            "longest_flat_days": longest_flat_days,
            "risk_halt_time": str(bl.risk_halt_time) if getattr(bl, "risk_halt_time", None) else None,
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

        warm_start = (pd.Timestamp(req.start) - pd.Timedelta(days=150)).strftime("%Y-%m-%d")
        daily_data: dict[Market, dict[str, pd.DataFrame]] = {}
        exec_data: dict[Market, dict[str, pd.DataFrame]] = {}
        benchmark_data: dict[Market, pd.DataFrame] = {}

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
            if mc.benchmark:
                bm_df = warehouse.load_ohlcv(m, mc.benchmark, start=warm_start, end=req.end, timeframe=Timeframe.D1, refresh=req.refresh)
                if not bm_df.empty:
                    benchmark_data[m] = bm_df

        report = run_framework_research(
            run_cfg, daily_data, exec_data, eval_start=req.start, eval_end=req.end, benchmark_data=benchmark_data
        )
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
