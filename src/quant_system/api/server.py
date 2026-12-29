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
from functools import wraps
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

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

from quant_system import __version__
from quant_system.api.routers import build_ops_and_infra_router, build_playbook_and_strategy_router
from quant_system.api.security import (
    ROLE_OPERATOR,
    ROLE_READONLY,
    check_csrf_origin,
    check_role_permission,
)
from quant_system.backtest.archive import compare_cache, run_directory
from quant_system.backtest.framework_research import run_framework_research
from quant_system.backtest.inputs import Venue, load_inputs
from quant_system.core.asset_master import AssetMasterRegistry, classify_okx_inst_market
from quant_system.core.config import AppConfig, load_config
from quant_system.core.config_audit import ConfigAuditManager
from quant_system.core.models import (
    ConvictionTier,
    Direction,
    Market,
    PolicyStance,
    Timeframe,
    is_okx_swap_market,
)
from quant_system.data.store import DataWarehouse
from quant_system.execution.event_ledger import ReplayableExecutionLedger
from quant_system.execution.legacy_audit import (
    audit_btc_legacy_position,
    audit_nvda_legacy_position,
)
from quant_system.api.live_overview import dashboard_live
from quant_system.execution.okx_adapter import (
    EnvSecretStore,
    OKXExecutionAdapter,
    resolve_okx_inst_id,
)
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.oms import OrderManagementSystem, PositionReconciler
from quant_system.live.daily_digest import DailyDigestReporter
from quant_system.live.discipline import big_winners, portfolio_exposure
from quant_system.live.ledger import (
    PortfolioLedger,
    ScanDrainActiveError,
    ScanLeaseBusyError,
    ScanLeaseLostError,
)
from quant_system.data.contract_catalog import executable_signal
from quant_system.live.notifiers import NotificationDispatcher
from quant_system.live.operations import Operations
from quant_system.live.scan_jobs import ScanJobCoordinator
from quant_system.live.scanner import LiveSignalScanner
from quant_system.live.shadow_runner import ShadowObservationStore
from quant_system.live.watchdog import ExternalWatchdog
from quant_system.ops.dr_rehearsal import check_reports_capacity
from quant_system.regime.ma60_filter import compute_daily_direction_series
from quant_system.risk.exchange import check_account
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
    quiet_routine_noise: bool = True


class ScanReq(BaseModel):
    refresh: bool = False
    push_webhooks: bool = False


class ResearchRunReq(BaseModel):
    venue: Venue = "okx"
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
    simulated: bool = True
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
    intent_id: str | None = None
    request_id: str | None = None


class OKXCloseReq(BaseModel):
    simulated: bool = True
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
    has_explicit_intent_id: bool = False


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
    min_tier: Literal["LOW","MEDIUM","HIGH"] = "MEDIUM"
    max_positions: int = Field(default=6, ge=1, le=20)
    max_daily_orders: int = Field(default=6, ge=1, le=30)
    max_leverage: float = Field(default=15.0, ge=1.0, le=15.0)
    risk_per_trade_pct: float = Field(default=0.0300, ge=0.001, le=0.030)
    auto_pyramiding: bool = True
    allowed_markets: list[str] = Field(default_factory=lambda: ["BTC", "US_STOCK", "COMMODITY"])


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
  <title>安全登录 · YC 量化终端</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      min-height: 100vh; min-height: 100dvh; display: grid; place-items: center;
      background: #fff; color: #11243f; padding: 18px;
      font: 14px/1.55 -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
    }
    .box { width: min(100%, 398px); padding: clamp(20px, 6vw, 36px); border-radius: 12px;
      border: 1px solid #dce3ed; box-shadow: 0 12px 44px #11243f0d; }
    .brand { display: flex; gap: 10px; align-items: center; font-weight: 650; font-size: 18px; }
    h1 { margin: 26px 0 6px; font-size: 22px; font-weight: 650; }
    p { color: #53657c; margin-bottom: 22px; }
    label { display: block; font-weight: 550; margin-bottom: 6px; }
    input, button { width: 100%; min-height: 44px; border-radius: 6px; font: inherit; }
    input { padding: 9px 12px; margin-bottom: 16px; background: white;
      color: #11243f; font-size: 16px; border: 1px solid #b7c5d7; }
    input:focus, button:focus-visible { outline: 3px solid #d1e3ff; border-color: #1454c4; }
    button { border: 0; cursor: pointer; margin-top: 6px; background: #1454c4; color: white; font-weight: 600; }
    button:hover { background: #0e419b; }
    button:disabled { opacity: 0.65; cursor: wait; }
    .err { display: none; margin-top: 14px; padding: 10px 12px; border-radius: 6px;
      background: #fff1f1; color: #ba2938; font-size: 13px; overflow-wrap: anywhere; }
    .foot { margin-top: 18px; font-size: 12px; color: #53657c; text-align: center; }
  </style>
</head>
<body>
  <main class="box">
    <div class="brand"><svg aria-hidden="true" width="34" height="34" viewBox="0 0 34 34" fill="none">
  <rect width="34" height="34" rx="8" fill="#1454c4"/>
  <path d="M6 10l9 10v7m0-7 12-14" stroke="white" stroke-width="3.3" stroke-linejoin="round"/>
  <path d="m20 21 7-8v11" stroke="#8ee0fb" stroke-width="3" stroke-linejoin="round"/>
</svg>量化终端</div>
    <h1>私有系统安全登录</h1>
    <p>登录后查看账户、信号和研究报告。</p>
    <form id="f" autocomplete="on">
      <label for="u">用户名</label>
      <input id="u" name="username" type="text" required autocomplete="username" autofocus />
      <label for="p">密码</label>
      <input id="p" name="password" type="password" required autocomplete="current-password" />
      <button id="b" type="submit">验证并登录</button>
      <div id="e" class="err" role="alert"></div>
    </form>
    <div class="foot">连续验证失败将暂时锁定。</div>
  </main>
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
    if config_path is None and env_path is not None and not enable_scheduler:
        cfg.system.data_dir=str(Path(env_path).parent/"data_store")
        cfg.system.reports_dir=str(Path(env_path).parent/"reports")
    warehouse = DataWarehouse(data_dir=cfg.system.data_dir)
    ledger = PortfolioLedger(db_path=Path(cfg.system.data_dir) / "ledger.db", config=cfg)
    event_ledger = ReplayableExecutionLedger(ledger)
    config_auditor = ConfigAuditManager(ledger)
    watchdog = ExternalWatchdog(ledger)
    scanner = LiveSignalScanner(cfg, warehouse, ledger)
    scan_coordinator = ScanJobCoordinator(cfg, warehouse, ledger, scanner)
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

    ops=Operations(cfg,ledger,env_store)

    def exclusive(lock):
        def decorate(fn):
            @wraps(fn)
            def call(*args,**kwargs):
                if not lock.acquire(blocking=False):
                    raise HTTPException(409,"已有操作正在处理，请稍后重试")
                try:
                    return fn(*args,**kwargs)
                finally:
                    lock.release()
            return call
        return decorate

    def scan_once(*, trigger_type: str = "MANUAL", recovery_only: bool = False, **kwargs):
        try:
            return ops.scan(
                scan_coordinator.run_scan,
                trigger_type=trigger_type,
                recovery_only=recovery_only,
                **kwargs,
            )
        except (BlockingIOError, ScanLeaseBusyError, ScanDrainActiveError) as exc:
            raise HTTPException(409, str(exc)) from exc
        except ScanLeaseLostError as exc:
            raise HTTPException(409, str(exc)) from exc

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

    def _run_scheduled_scan(trigger_type: str = "SCHEDULED") -> None:
        try:
            scan_res = scan_once(trigger_type=trigger_type, refresh=True, push_webhooks=True)
            state["last_scan"] = scan_res
            logger.info("Scheduled live scan (%s) completed.", trigger_type)
            with ops.execution:
                _execute_scan(scan_res)
        except Exception as exc:
            logger.error("Scheduled live scan (%s) failed: %s", trigger_type, type(exc).__name__)

    def _run_startup_recovery() -> None:
        try:
            rec = scan_coordinator.recover_on_startup(refresh=True, push_webhooks=False)
            if rec.get("scan_result"):
                state["last_scan"] = rec["scan_result"]
            logger.info("Startup scan recovery status=%s recovered=%s", rec.get("status"), rec.get("recovered_markets"))
        except Exception as exc:
            logger.error("Startup scan recovery failed: %s", type(exc).__name__)

    def _execute_scan(scan_res):
        creds = env_store.load_okx()
        ks = ledger.get_kill_switch()
        if not scan_res:
            return
        # T02 hard execution boundary: recovery backfill runs NEVER enter the order queue!
        if scan_res.get("recovery_only"):
            logger.info("Recovery-only scan completed: skipping automated execution queue.")
            return
        if cfg.system.environment == "paper" and ledger.credit_enabled():
            CreditAuto(ledger).protect(scan_res)

        # P0-3: Independent EMERGENCY_FLATTEN MUST run BEFORE Kill Switch early return!
        if ks.get("active") and ks.get("mode") == "EMERGENCY_FLATTEN":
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


    def _run_daily_digest(force: bool = False) -> dict[str, Any]:
        scan = state["last_scan"] or scan_once(refresh=False, push_webhooks=False)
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

    eff_enable_scheduler = (
        False
        if os.environ.get("QUANT_ENABLE_SCHEDULER", "1").strip().lower() in {"0", "false", "no"}
        else enable_scheduler
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if eff_enable_scheduler:
            import threading

            sched = BackgroundScheduler()
            if cfg.system.environment == "paper":
                try:
                    enable_paper_markets(ledger, env_store.load_okx())
                except Exception as exc:
                    logger.warning("模拟账户未自动初始化，请检查风险锁与账本 (%s)", type(exc).__name__)
                from quant_system.execution.live_supervision import watch_live_account

                def monitor_confirmed_orders():
                    try:
                        watch_live_account(ledger, env_store)
                    except Exception as exc:
                        logger.error("实盘只读巡检失败 (%s)", type(exc).__name__)

                sched.add_job(
                    monitor_confirmed_orders,
                    "interval",
                    seconds=45,
                    id="manual_live_watch",
                    max_instances=1,
                    coalesce=True,
                    next_run_time=datetime.now(timezone.utc),
                )
                sched.add_job(
                    lambda: CreditAuto(ledger).run(), "cron", day_of_week="mon-fri", hour="9-11,13-14",
                    minute="1-56/5", timezone="Asia/Shanghai", id="credit_auto",
                    max_instances=1, coalesce=True, replace_existing=True,
                )
            interval_min = int(ledger.get_webhook_config().get("scan_interval_minutes", 60))
            sched.add_job(_run_scheduled_scan, "interval", minutes=max(5, interval_min), id="live_scan")
            if cfg.markets[Market.A_SHARE].enabled and cfg.markets[Market.A_SHARE].universe.dynamic_full_market:
                def _run_a_share_post_close() -> None:
                    try:
                        sync_res = a_share_universe.refresh_and_sync(force_full_history=False)
                        if sync_res.get("status") != "COMPLETED":
                            logger.warning(
                                "Scheduled A-share post-close refresh did not complete (%s); skipping post-close completion scan",
                                sync_res.get("status"),
                            )
                            return
                        # F23 / P0-1: If an earlier interval scan already ran pre-refresh (DEGRADED /
                        # UNIVERSE_REFRESH_PENDING), complete coverage via read-only recovery backfill
                        # (zero order emission); otherwise run the normal first POST_CLOSE scan.
                        now_utc = pd.Timestamp.now(tz="UTC")
                        expected_wins, _ = scan_coordinator.expected_windows_with_status(now_utc)
                        a_win = expected_wins.get(Market.A_SHARE)
                        has_pre_refresh_attempt = False
                        if a_win is not None:
                            _, a_close = a_win
                            recent_a = ledger.list_scan_jobs(market=Market.A_SHARE.value, limit=3)
                            match_a = next((j for j in recent_a if j["target_close_date"] == a_close), None)
                            if match_a is not None and not match_a.get("is_complete_coverage"):
                                has_pre_refresh_attempt = True
                        if has_pre_refresh_attempt:
                            scan_coordinator.recover_on_startup(refresh=True, push_webhooks=False)
                        else:
                            _run_scheduled_scan(trigger_type="POST_CLOSE")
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
            sched.add_job(ops.watch,"interval",minutes=2,id="protect",max_instances=1,
                          coalesce=True,next_run_time=datetime.now(timezone.utc))
            from quant_system.data.funding_archiver import archive_funding_rates, configured_okx_inst_ids
            from quant_system.data.fx_service import refresh_fx_rates_snapshot

            sched.add_job(
                lambda: archive_funding_rates(
                    out_dir=Path(cfg.system.data_dir) / "okx_funding",
                    inst_ids=configured_okx_inst_ids(cfg),
                    proxy_url=env_store.load_okx().proxy_url or None,
                ),
                "cron",
                hour=0,
                minute=15,
                timezone="UTC",
                id="archive_okx_funding",
            )
            sched.add_job(
                lambda: refresh_fx_rates_snapshot(ledger, cfg, proxy_url=env_store.load_okx().proxy_url or None),
                "cron",
                hour=0,
                minute=20,
                timezone="UTC",
                id="refresh_fx_rates",
            )
            sched.start()
            state["scheduler"] = sched
            # T02: Check interrupted / missed scan windows asynchronously on startup (zero-order recovery only)
            threading.Thread(target=_run_startup_recovery, name="scan-startup-recovery", daemon=True).start()
        yield
        if state["scheduler"] is not None:
            state["scheduler"].shutdown(wait=False)

    env_file_map = env_store._read_map()
    dashboard_password = (os.environ.get("DASHBOARD_PASSWORD") or env_file_map.get("DASHBOARD_PASSWORD") or "").strip()
    if os.environ.get("REQUIRE_DASHBOARD_AUTH")=="1" and dashboard_password in ("","change_me_to_a_strong_password"):
        raise RuntimeError("云端看板需要独立登录密码")
    dashboard_user = (os.environ.get("DASHBOARD_USER") or env_file_map.get("DASHBOARD_USER") or "admin").strip() or "admin"
    readonly_user = (os.environ.get("DASHBOARD_READONLY_USER") or env_file_map.get("DASHBOARD_READONLY_USER") or "").strip()
    readonly_password = (os.environ.get("DASHBOARD_READONLY_PASSWORD") or env_file_map.get("DASHBOARD_READONLY_PASSWORD") or "").strip()
    auth_max_failures = max(3, int(os.environ.get("AUTH_MAX_FAILURES") or env_file_map.get("AUTH_MAX_FAILURES") or "5"))
    auth_lockout_seconds = max(60, int(os.environ.get("AUTH_LOCKOUT_SECONDS") or env_file_map.get("AUTH_LOCKOUT_SECONDS") or "900"))
    session_ttl_seconds = max(600, int(os.environ.get("AUTH_SESSION_TTL_SECONDS") or env_file_map.get("AUTH_SESSION_TTL_SECONDS") or "43200"))
    pw_fingerprint = hashlib.sha256(f"{dashboard_user}:{dashboard_password}".encode("utf-8")).hexdigest()[:16] if dashboard_password else ""

    app = FastAPI(
        title="私有量化交易系统 API",
        version=__version__,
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

    def _user_role(username: str | None) -> str:
        if readonly_user and username == readonly_user and readonly_user != dashboard_user:
            return ROLE_READONLY
        return ROLE_OPERATOR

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
        # 2) HTTP Basic Auth (API/script compatibility, supports OPERATOR & READONLY roles)
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                req_user, _, req_pass = decoded.partition(":")
                if secrets.compare_digest(req_user, dashboard_user) and secrets.compare_digest(req_pass, dashboard_password):
                    return True, dashboard_user
                if (
                    readonly_user
                    and readonly_user != dashboard_user
                    and readonly_password
                    and secrets.compare_digest(req_user, readonly_user)
                    and secrets.compare_digest(req_pass, readonly_password)
                ):
                    return True, readonly_user
            except Exception:
                return False, None
        return False, None

    @app.middleware("http")
    async def _security_headers_middleware(request: Request, call_next: Any):
        if request.method in {"POST","PUT","DELETE","PATCH"}:
            origin=request.headers.get("origin")
            if origin and origin != f"{'https' if _is_https_request(request) else 'http'}://{request.headers.get('host')}" and origin not in cors_origins:
                return JSONResponse(status_code=403,content={"detail":"请求来源与看板不符"})
            csrf_ok, csrf_reason = check_csrf_origin(
                method=request.method,
                origin=origin if origin not in cors_origins else None,
                referer=request.headers.get("referer"),
                host=request.headers.get("host"),
            )
            if not csrf_ok:
                return JSONResponse(status_code=403, content={"detail": csrf_reason})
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

            role = _user_role(authed_user)
            allowed, role_reason = check_role_permission(role, request.method, path)
            if not allowed:
                return JSONResponse(status_code=403, content={"detail": role_reason})

            request.state.authenticated_user = authed_user
            request.state.authenticated_role = role
            if path.startswith("/api/manual-live"):
                # A stale browser session must never fall back to a Basic header after logout.
                raw = request.cookies.get(SESSION_COOKIE_NAME, "")

                def still_operator():
                    if role != ROLE_OPERATOR or authed_user != dashboard_user:
                        return False
                    if raw:
                        session = ledger.verify_auth_session(raw, pw_fingerprint)
                        return bool(session and session.get("username") == authed_user)
                    return _authenticate_request(request) == (True, authed_user)

                request.state.still_operator = still_operator
                if request.method == "POST":
                    if dashboard_password == "change_me_to_a_strong_password":
                        return JSONResponse(status_code=403, content={"detail": "请先更换看板示例密码"})
                    expected_origin = (
                        f"{'https' if _is_https_request(request) else 'http'}://{request.headers.get('host')}"
                    )
                    if (
                        request.headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}
                        or request.headers.get("origin", expected_origin) != expected_origin
                    ):
                        return JSONResponse(status_code=403, content={"detail": "请从当前看板确认实盘操作"})
                    deployed = os.getenv("REQUIRE_DASHBOARD_AUTH") == "1" or os.getenv(
                        "DEPLOYMENT_COMMIT", "local"
                    ) not in {"", "local"}
                    if deployed and path.rstrip("/").endswith(("/preview", "/confirm", "/resume")):
                        if not _is_https_request(request):
                            return JSONResponse(
                                status_code=403, content={"detail": "请从 HTTPS 看板确认实盘操作"}
                            )
                        if not raw or not still_operator():
                            return JSONResponse(
                                status_code=403, content={"detail": "请在看板登录后逐笔确认实盘操作"}
                            )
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
        else [] if dashboard_password else [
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

        # 2. Reconcile status & freshness (stale after 5 minutes)
        rec_status = str((rec or {}).get("status") or "NEVER_RUN")
        rec_checked_at = (rec or {}).get("checked_at")
        rec_stale = False
        rec_age_minutes: int | None = None
        if rec_checked_at:
            try:
                ts = datetime.fromisoformat(str(rec_checked_at).replace("Z", "+00:00"))
                age_sec = (datetime.now(timezone.utc) - ts).total_seconds()
                rec_age_minutes = max(0, int(age_sec // 60))
                if age_sec < 0 or age_sec > 300:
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
        if ledger.pending_exits():
            okx_blocks.append("存在待处理的退出，禁止增加风险")
        if ops.monitor["state"] in {"UNKNOWN","RISK_BLOCK"}:
            okx_blocks.append("账户核对异常或触发账户回撤限制")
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
            is_okx_market = is_okx_swap_market(m_name)
            if is_okx_market and okx_funds["connected"]:
                m_okx_pos = [
                    p for p in okx_positions
                    if classify_okx_inst_market(str(p.get("inst_id", "")), cfg)[0].value == m_name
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
            "version": __version__,
            "rule_version": cfg.framework.rule_version,
            "config_hash": cfg.config_hash(),
            "strategy_params_hash": cfg.strategy_params_hash(),
            "app_ops_hash": cfg.app_ops_hash(),
            "deployment_commit": deploy_commit,
            "environment": cfg.system.environment,
            "safe_mode": ledger.get_safe_mode(),
            "markets": cfg.enabled_markets_list(),
            "disabled_markets": cfg.disabled_markets_list(),
            "active_modules": ["TREND_BREAKOUT", "TONY_PYRAMID_ADDON"] if cfg.framework.enable_pyramiding else ["TREND_BREAKOUT"],
        }

    @app.get("/api/system-logic")
    def get_system_logic() -> dict[str, Any]:
        """Return live, config-synced YC_Trading v3.2 OKX four-market rolling rulebook."""
        fw = cfg.framework
        markets_matrix: list[dict[str, Any]] = []

        for m, mc in cfg.markets.items():
            exec_tf = fw.execution_timeframes.get(m.value, "1D")
            m_max_adds, _ = fw.pyramiding_rules_for(m)
            m_mods = ["TREND_BREAKOUT", "TONY_PYRAMID_ADDON"] if (fw.enable_pyramiding and m_max_adds > 0) else ["TREND_BREAKOUT"]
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
                    "short_min_tier": "日线MA60空头" if mc.allow_short else "严格只做多",
                    "t_plus_one": mc.t_plus_one,
                    "price_limit_pct": mc.price_limit_pct,
                    "maintenance_margin_rate": mc.maintenance_margin_rate,
                    "routed_strategies": m_mods,
                }
            )

        as_risk = fw.initial_risk_pct_for(Market.A_SHARE) * 100
        us_risk = fw.initial_risk_pct_for(Market.US_STOCK) * 100
        cm_risk = fw.initial_risk_pct_for(Market.COMMODITY) * 100
        btc_risk = fw.initial_risk_pct_for(Market.BTC) * 100
        us_cnt = len(cfg.markets[Market.US_STOCK].universe.all_symbols)
        cm_cnt = len(cfg.markets[Market.COMMODITY].universe.all_symbols)

        strategies_meta = [
            {
                "id": "TREND_BREAKOUT",
                "title": "核心入场 · 四市场独立子账户趋势突破（日线 MA60 统一方向锚）",
                "origin": f"YC_Trading {fw.rule_version} 主引擎（四市场完全独立 · 统一顺势突破框架）",
                "logic": (
                    f"日线 MA{fw.direction_ma_period} 确认主方向后执行区间突破入场：A 股（沪深300 MA60总闸门 + S7强度排序 + 20日 ≥{fw.volume_confirm_mult}×放量突破 + 0.5 ATR防追高 + 同行业≤{fw.max_positions_per_industry or 3}席）；"
                    f"OKX 美股永续（{us_cnt} 只非杠杆活跃合约，20日放量突破，严格只做多）；"
                    f"OKX 大宗商品永续（{cm_cnt} 只去天然气合约，{fw.breakout_lookback_for(Market.COMMODITY)}日突破，严格只做多）；"
                    f"OKX BTC 永续（20日多空双向突破），全部收盘确认、下一根开盘执行。"
                ),
                "stop_rule": (
                    f"固定 {fw.initial_stop_atr_mult:g} × ATR({fw.atr_period}) 初始硬止损 + "
                    f"MA{fw.pullback_ma_period} 收盘破位趋势跟踪 + 单腿 +{fw.breakeven_trigger_r:g}R 含往返费用与资金费缓冲保本 + 依据消失退出。"
                ),
                "active_markets": ["A_SHARE", "US_STOCK", "COMMODITY", "BTC"],
                "status": "ACTIVE",
            },
            {
                "id": "HIGH_CONVICTION_SIZING",
                "title": "核心独立定仓 · 四子账户独立风险预算（高确定性 2x / 分市场高波调节）",
                "origin": "独立子账户以损定仓 + 自然线性净值复利（关闭超线性峰值放大）",
                "logic": (
                    f"各市场严格按自身子账户权益独立定仓：A股 {as_risk:.2f}%（高波 0.5x）、美股 {us_risk:.2f}%（HV=1.0）、"
                    f"大宗商品 {cm_risk:.2f}%（高波 0.5x）、BTC {btc_risk:.2f}%（HV=1.0）；综合评分 ≥ {fw.high_conviction_score_threshold:.0f} 分触发 A级 {fw.high_conviction_risk_mult:g}x 重仓。"
                ),
                "stop_rule": (
                    f"各子账户独立执行 {fw.dd_tier1_pct*100:.0f}%→{fw.dd_tier1_mult:.2f}x、{fw.dd_tier2_pct*100:.0f}%→{fw.dd_tier2_mult:.2f}x 阶梯降档与 {fw.drawdown_halt_pct*100:.0f}% 独立熔断（互不波及），并叠加 OKX 共享保证金 25% 总风险 / 20% 可用保证金率双门禁。"
                ),
                "active_markets": ["A_SHARE", "US_STOCK", "COMMODITY", "BTC"],
                "status": "ACTIVE",
            },
            {
                "id": "TONY_PYRAMID_ADDON",
                "title": "核心滚仓 · PYR2 经典正金字塔 4:2:1（三大 OKX 永续市场启用）",
                "origin": "浮盈确认递减加仓 + 加仓同步抬升全仓止损至综合保本+成本位",
                "logic": (
                    f"三大 OKX 市场（美股、大宗、BTC）首仓浮盈达 +{fw.pyramid_trigger_r_steps[0]:g}R 且再次顺势突破时开②仓（≤50%首仓），"
                    f"达 +{fw.pyramid_trigger_r_steps[1]:g}R 开③仓（≤25%首仓），整轮周期严格限加 2 次（4:2:1 递减）；A股 1x 现金市场保持 0 加仓首仓轮动。"
                ),
                "stop_rule": "单腿未加仓时维持 +2.5R 保本防早震出；每次加仓成交瞬间同步将全仓所有分腿止损抬升至「合并均价 + 往返成本缓冲」（保留 ≥1.25 ATR 波动空间）。",
                "active_markets": [mk.value for mk in (Market.A_SHARE, Market.US_STOCK, Market.COMMODITY, Market.BTC) if fw.pyramiding_rules_for(mk)[0] > 0] if fw.enable_pyramiding else [],
                "status": "ACTIVE" if fw.enable_pyramiding else "TOGGLED_OFF",
            },
        ]

        indicator_roles = [
            {"indicator": f"MA{fw.direction_ma_period} (日线)", "role": "四市场统一方向锚：连续2日站上=LONG_ONLY，跌破=SHORT_ONLY（A股/美股/大宗只做多，BTC双向），近20日穿越≥3次=NO_TRADE"},
            {"indicator": f"MA{fw.pullback_ma_period} (日线)", "role": "四市场统一主趋势跟踪离场线（收盘破位下一根开盘离场，吃透右尾大趋势）"},
            {"indicator": f"ATR({fw.atr_period})", "role": f"唯一波动率标尺：{fw.initial_stop_atr_mult:g}×ATR 初始止损、A股 0.5 ATR / 三大OKX市场 1.0 ATR 跳空拒单、独立子账户以损定仓"},
            {"indicator": f"20 / {fw.breakout_lookback_for(Market.COMMODITY)} 日区间突破", "role": f"A股/美股/BTC 采用 20 日突破，大宗商品采用 {fw.breakout_lookback_for(Market.COMMODITY)} 日中长周期突破（比较区间严格不含当日）"},
            {"indicator": "独立子账户权益 & 真实资金费", "role": f"四子账户完全独立定仓（AS {as_risk:.2f}% / US {us_risk:.2f}% / CM {cm_risk:.2f}% / BTC {btc_risk:.2f}%）、逐期正负资金费归档核算与 {fw.dd_tier1_pct*100:.0f}%/{fw.dd_tier2_pct*100:.0f}%/{fw.drawdown_halt_pct*100:.0f}% 独立回撤防爆"},
        ]

        return {
            "framework_config": fw.model_dump(),
            "indicator_roles": indicator_roles,
            "philosophy": {
                "core_motto": "四市场完全独立 · 统一顺势突破方向：日线 MA60 定大势，区间突破入场，三大 OKX 永续市场 4:2:1 浮盈滚仓同步抬全仓止损，A 股 10 席现金轮动，子账户 20%/28%/35% 独立控险",
                "constitution": [
                    {
                        "title": "1. 四市场完全独立子账户，统一顺势突破框架",
                        "detail": f"A股、美股、大宗商品、BTC 各自独立核算本金、风险预算与回撤熔断（位级零交叉干扰），共用日线 MA{fw.direction_ma_period} 方向 + 区间突破 + MA{fw.pullback_ma_period} 跟踪退出。",
                    },
                    {
                        "title": "2. 分市场实证独立风险预算 + 自然线性复利",
                        "detail": f"A股 {as_risk:.2f}%（10席）、美股 {us_risk:.2f}%（8席）、大宗 {cm_risk:.2f}%（4席）、BTC {btc_risk:.2f}%（1席）；随子账户净值自然线性复利，拒绝净值高点超线性放大风险比例。",
                    },
                    {
                        "title": "3. PYR2 经典正金字塔 4:2:1 浮盈滚仓（US2 / CM2 / BTC2 · AS0）",
                        "detail": "三大 OKX 永续市场在 +1.25R 加首仓 50%、+2.50R 再加首仓 25%（整轮限加 2 次），加仓同步将全仓止损抬升至合并均价+费用缓冲；单腿未加仓维持 +2.5R 保本；A股保持 0 加仓。",
                    },
                    {
                        "title": f"4. 子账户独立三档回撤防爆（{fw.dd_tier1_pct*100:.0f}% / {fw.dd_tier2_pct*100:.0f}% / {fw.drawdown_halt_pct*100:.0f}%）",
                        "detail": f"单市场回撤达 {fw.dd_tier1_pct*100:.0f}% 降仓至 {fw.dd_tier1_mult:.2f}x；达 {fw.dd_tier2_pct*100:.0f}% 降至 {fw.dd_tier2_mult:.2f}x 且仅放行 A 级信号；触及 {fw.drawdown_halt_pct*100:.0f}% 仅熔断平仓该子账户，绝不波及其他市场。",
                    },
                    {
                        "title": "5. 严防未来函数、一字板与跳空滑点拒单",
                        "detail": "所有信号收盘确认、下一根开盘执行；A股严格执行 0.5 ATR 防追高、同行业≤3席与一字涨跌停门禁；三大 OKX 市场执行 1.0 ATR 跳空保护。",
                    },
                    {
                        "title": "6. 三大品类统一 OKX 永续合约 (SWAP) + 全仓 3x 零强平纪律",
                        "detail": (
                            f"大宗商品（{cm_cnt} 个去天然气永续，常规 {cfg.markets[Market.COMMODITY].normal_leverage_cap:.0f}x 纯多头）、"
                            f"美股（{us_cnt} 个非杠杆活跃永续，常规 {cfg.markets[Market.US_STOCK].normal_leverage_cap:.0f}x 纯多头）"
                            f"与 BTC（最高 {cfg.markets[Market.BTC].max_leverage:.0f}x 双向多空）全部在 OKX 仅通过 *-USDT-SWAP 交易，"
                            "进场即托管交易所硬止损，共享保证金池受 25% 总风险与 20% 可用保证金率双门禁保护；自动交易物理锁死在 OKX 虚拟盘且默认关闭。"
                        ),
                    },
                ],
            },
            "pipeline_layers": [
                {"layer": "部件 1", "name": "统一方向过滤器", "summary": f"日线 MA{fw.direction_ma_period} 连续 2 日确认 + 近 20 日穿越 ≥ 3 次强制 NO_TRADE（A股叠加沪深300总闸门）。"},
                {"layer": "部件 2", "name": "分市场突破入场 & 独立定仓", "summary": f"A股/美股/BTC 20日突破、大宗 {fw.breakout_lookback_for(Market.COMMODITY)}日突破；按各子账户独立权益定仓（{as_risk:.2f}% / {us_risk:.2f}% / {cm_risk:.2f}% / {btc_risk:.2f}%）。"},
                {"layer": "部件 3", "name": "PYR2 经典 4:2:1 滚仓", "summary": f"三大 OKX 永续市场在 +{fw.pyramid_trigger_r_steps[0]:g}R / +{fw.pyramid_trigger_r_steps[1]:g}R 递减加仓 50% / 25%（整轮限2次）并同步上移全仓止损；A股保持 10 席首仓轮动。"},
                {"layer": "部件 4", "name": "MA30 趋势跟踪与 +2.5R 含费保本", "summary": f"{fw.initial_stop_atr_mult:g}×ATR 初始止损 + 单腿 +{fw.breakeven_trigger_r:g}R 含成本与资金费缓冲保本 + MA{fw.pullback_ma_period} 收盘破位离场。"},
                {"layer": "部件 5", "name": "独立子账户熔断 & 共享保证金门禁", "summary": f"分市场独立 {fw.dd_tier1_pct*100:.0f}%/{fw.dd_tier2_pct*100:.0f}% 降档与 {fw.drawdown_halt_pct*100:.0f}% 隔离熔断 + OKX 共享保证金 25% 总风险 / 20% 可用保证金率底线。"},
                {"layer": "部件 6", "name": "统一日线执行与 OKX 止损托管", "summary": "四市场统一 1D 日线执行 + OKX *-USDT-SWAP 真实合约步长对齐/同步改挂全仓止损单 + 逐期正负资金费归档与完整持仓周期审计。"},
            ],
            "markets_matrix": markets_matrix,
            "strategies_catalog": strategies_meta,
            "addon_triggers": [
                {"name": "前提一 · 首仓脱离成本区且顺势再突破 (PYR2)", "rule": "日线 MA60 方向未翻转且非 HIGH_VOL 异常高波；首仓达 +1.25R 且顺势再突破开②仓（≤50%），达 +2.50R 开③仓（≤25%）；单腿未加仓时保本维持 +2.5R 防止首仓被提前震出"},
                {"name": "前提二 · 加仓成交同步抬升全仓合并止损", "rule": "加②仓将全仓所有分腿止损同步上移至「合并均价 + 往返费用缓冲」；加③仓抬升至合并均价上方 +0.30R 锁定正利润（受 1.25 ATR 最小波动空间约束，OKX 端自动撤旧挂新）"},
                {"name": "前提三 · 分市场严格 4:2:1 递减与整轮限次 (AS0 / US2 / CM2 / BTC2)", "rule": "三大 OKX 永续市场（美股/大宗/BTC）整轮首仓至全平严格限加 2 次（pyramid_count_full_cycle=true），张数按 4:2:1 递减；A股 1x 现金市场关闭加仓（0 次）专注首仓轮动"},
            ],
            "scoring": {
                "weights": {
                    "initial_risk_pct": round(btc_risk, 2),
                    "addon_risk_pct": round(fw.addon_risk_pct * 100, 2),
                    "idea_max_risk_pct": round(fw.idea_max_risk_pct * 100, 2),
                    "portfolio_cap_pct": round(fw.max_portfolio_risk_pct * 100, 2),
                    "drawdown_halt_pct": round(fw.drawdown_halt_pct * 100, 1),
                },
                "tiers": [
                    {"tier": "A级 · 高确定性重仓 (HIGH)", "score_range": f"≥ {fw.high_conviction_score_threshold:.0f} 分 (低波起爆)", "trade_enabled": True, "probe_fraction_pct": 57, "target_position_pct": round(us_risk * fw.high_conviction_risk_mult, 2), "max_leverage": cfg.markets[Market.BTC].max_leverage, "risk_per_trade_pct": round(us_risk * fw.high_conviction_risk_mult, 2), "allow_pyramiding": fw.enable_pyramiding},
                    {"tier": "B级 · 标准趋势仓 (MEDIUM)", "score_range": "正常低波突破", "trade_enabled": True, "probe_fraction_pct": 57, "target_position_pct": round(us_risk, 2), "max_leverage": cfg.markets[Market.BTC].max_leverage, "risk_per_trade_pct": round(us_risk, 2), "allow_pyramiding": fw.enable_pyramiding},
                    {"tier": "防守级 · 高波调节 (LOW)", "score_range": "HIGH_VOL 高波状态 (AS/CM 0.5x, US/BTC 1.0x)", "trade_enabled": True, "probe_fraction_pct": 50, "target_position_pct": round(as_risk * 0.5, 2), "max_leverage": cfg.markets[Market.BTC].normal_leverage_cap, "risk_per_trade_pct": round(as_risk * 0.5, 2), "allow_pyramiding": False},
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
                "cooldown_bars": cfg.risk.cooldown_bars,
                "vault_trigger_gain_pct": round(cfg.risk.vault_trigger_gain_pct * 100, 0),
                "vault_skim_ratio_pct": round(cfg.risk.vault_skim_ratio * 100, 0),
                "enable_three_day_rule": False,
                "equity_leverage_tiers": [
                    {"min_multiple": 1.0, "leverage_cap": cfg.markets[Market.BTC].max_leverage},
                    {"min_multiple": 3.0, "leverage_cap": 3.0},
                    {"min_multiple": 10.0, "leverage_cap": 3.0},
                    {"min_multiple": 30.0, "leverage_cap": 1.0},
                ],
            },
            "evolution_history": [
                {
                    "round": fw.rule_version,
                    "change": f"四市场独立子账户 + OKX 永续全池普查（美股{us_cnt}只非杠杆合约/大宗{cm_cnt}只去NG 55d纯多/BTC双向）+ PYR2 4:2:1 浮盈滚仓 + 20%/28%/35% 独立熔断与共享保证金双门禁。",
                    "global_return": "AS +169.6% | US +530.5%(纯OKX +5.2%) | CM +40.7%(纯OKX +3.2%) | BTC +324.4%",
                    "max_dd": "AS -21.2% | US -30.0% | CM -26.0% | BTC -24.1%",
                    "sharpe": "1.10 / 1.15 / 0.40 / 1.03",
                    "pf": "全仓 3x 强平 0 次",
                    "takeaway": "多年窗口含上市前价格代理；当前维持 RESEARCH_AND_SHADOW_ONLY 只读影子核验，自动下单关闭。",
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

    def _build_state_payload(request: Request, scan: dict[str, Any] | None, *, force_okx_refresh: bool = False) -> dict[str, Any]:
        accounts = ledger.get_market_accounts()
        okx_funds = _fetch_okx_demo_funds(force=force_okx_refresh)
        global_acct = _compute_global_summary({"accounts": accounts}, force_okx_refresh=False)
        perm = _evaluate_execution_permission(okx_funds, scan)
        creds = env_store.load_okx()
        from quant_system.live.worker import read_worker_heartbeat

        worker_hb = read_worker_heartbeat(
            ledger,
            expected_config_hash=cfg.config_hash(),
            expected_commit=deploy_commit,
            expected_markets=cfg.enabled_markets_list(),
        )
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
            "webhooks": redact_hooks(ledger.get_webhook_config()),
            "operations": ops.summary(),
            "worker_health": worker_hb,
            "manual_live_monitor": dashboard_live(
                ledger, env_store, operator=getattr(request.state, "authenticated_role", None) == ROLE_OPERATOR
            ),
            "scan_coverage": scan_coordinator.coverage_summary(),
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
                "version": __version__,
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
    def get_snapshot(request: Request, refresh_okx: bool = Query(default=False)) -> dict[str, Any]:
        """Strictly read-only status snapshot for polling & initial render (NEVER runs a scan or pushes alerts)."""
        return _build_state_payload(request, state["last_scan"], force_okx_refresh=refresh_okx)

    @app.get("/api/dashboard")
    def get_dashboard(
        request: Request,
        refresh: bool = Query(default=False),
        scan: bool = Query(default=False),
    ) -> dict[str, Any]:
        """Strictly read-only dashboard snapshot (T17/T26: GET never triggers scans or mutates storage)."""
        return _build_state_payload(request, state["last_scan"], force_okx_refresh=False)

    @app.get("/api/framework/config")
    def get_framework_config() -> dict[str, Any]:
        return cfg.framework.model_dump()

    @app.put("/api/framework/config")
    @exclusive(ops.execution)
    @exclusive(ops.scanning)
    @exclusive(ops.research)
    def update_framework_config(req: FrameworkConfigReq) -> dict[str, Any]:
        if req.exit_mode not in {"FIXED_2R", "MA20_TRAILING"}:
            raise HTTPException(status_code=400, detail="exit_mode 必须为 FIXED_2R 或 MA20_TRAILING")
        nonlocal cfg_hash
        config_auditor.apply_persistent_change(
            cfg=cfg,
            updates={
                "exit_mode": req.exit_mode,
                "enable_pyramiding": req.enable_pyramiding,
                "enable_correlated_us_cap": req.enable_correlated_us_cap,
                "enable_us_volume_confirm": req.enable_us_volume_confirm,
                "max_entry_gap_atr": req.max_entry_gap_atr,
            },
            operator=dashboard_user,
            role=ROLE_OPERATOR,
            reason="API_PUT_FRAMEWORK_CONFIG",
        )
        state["last_scan"] = None
        cfg_hash = cfg.config_hash()
        ledger.check_and_record_runtime_version(rule_version=cfg.framework.rule_version, config_hash=cfg_hash, deployment_commit=deploy_commit)
        return cfg.framework.model_dump()

    @app.get("/api/config/audit")
    def get_config_audit(limit: int = Query(default=30, ge=1, le=200)) -> dict[str, Any]:
        return {"changes": config_auditor.list_changes(limit=limit), "config_hash": cfg.config_hash()}

    @app.get("/api/execution/cycles")
    def get_execution_cycles() -> dict[str, Any]:
        snap = event_ledger.snapshot_summary()
        return {
            "intents_count": snap.intents_count,
            "fills_count": snap.fills_count,
            "fee_events_count": snap.fee_events_count,
            "discrepancies_count": snap.discrepancies_count,
            "cycles": snap.cycles,
            "discrepancies": event_ledger.list_discrepancies(),
        }

    @app.get("/api/ops/watchdog")
    def get_ops_watchdog() -> dict[str, Any]:
        return watchdog.inspect(enforce_block_on_stale_protection=False)

    @app.get("/api/ops/capacity")
    def get_ops_capacity(warn_mb: float = Query(default=500.0, ge=10.0)) -> dict[str, Any]:
        return check_reports_capacity(Path(cfg.system.reports_dir), warn_mb=warn_mb)

    from quant_system.api.routers.pools74 import build_pools74_router

    app.include_router(build_pools74_router(cfg))

    @app.get("/api/shadow/report")
    def get_shadow_report(as_of_utc: str | None = Query(default=None)) -> dict[str, Any]:
        from quant_system.ops.evidence_loader import validate_controlled_g1_evidence

        enabled_m = sorted(m.value for m, mc in cfg.markets.items() if mc.enabled)
        disabled_m = sorted(m.value for m, mc in cfg.markets.items() if not mc.enabled)
        g1_ev = validate_controlled_g1_evidence(
            cfg,
            reports_dir=Path(cfg.system.reports_dir),
            as_of_utc=as_of_utc,
        )
        return ShadowObservationStore.inspect_readonly(
            Path(cfg.system.data_dir) / "shadow_ledger.db",
            enabled_markets=enabled_m,
            disabled_markets=disabled_m,
            environment=cfg.system.environment,
            rule_version=cfg.framework.rule_version,
            config_hash=cfg.config_hash(),
            as_of_utc=as_of_utc,
            ledger_db_path=Path(cfg.system.data_dir) / "ledger.db",
            expected_g1_evidence_sha256=g1_ev.get("sha256"),
            controlled_g1_evidence=g1_ev,
        )

    @app.get("/api/readiness/report")
    def get_readiness_report() -> dict[str, Any]:
        from quant_system.ops.readiness_report import build_readiness_report_from_disk

        return build_readiness_report_from_disk(
            cfg,
            data_dir=Path(cfg.system.data_dir),
            reports_dir=Path(cfg.system.reports_dir),
            deployment_commit=deploy_commit,
        )

    # --- P0/P1/P2 Institutional Control Endpoints ---

    @app.get("/api/kill-switch")
    def get_kill_switch() -> dict[str, Any]:
        return ledger.get_kill_switch()

    @app.get("/api/safe-mode")
    def get_safe_mode() -> dict[str, Any]:
        return ledger.get_safe_mode()

    @app.post("/api/safe-mode/ack")
    @exclusive(ops.execution)
    def acknowledge_safe_mode() -> dict[str, Any]:
        if ledger.pending_exits() or ledger.list_pending_oms_orders():
            raise HTTPException(409,"请先核实待退出仓位及未确认委托")
        adapter=_okx_adapter()
        if adapter.creds.is_configured and PositionReconciler(cfg,ledger,adapter).reconcile(push_wechat=False)["status"]!="MATCHED":
            raise HTTPException(409,"交易所对账未通过")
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
    @exclusive(ops.execution)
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
        state["last_scan"] = scan_once(trigger_type="MANUAL", refresh=req.refresh, push_webhooks=req.push_webhooks)
        return {
            "status": "ok",
            "scanned_at": state["last_scan"]["scanned_at"],
            "signals_found": len(state["last_scan"]["entry_signals"]),
            "new_alerts": state["last_scan"]["new_alerts_count"],
            "job_ids": state["last_scan"].get("job_ids", {}),
            "attempt_ids": state["last_scan"].get("attempt_ids", {}),
        }

    @app.get("/api/scan/jobs")
    def list_scan_jobs(
        market: str | None = Query(default=None),
        status: str | None = Query(default=None),
        limit: int = Query(default=30, ge=1, le=200),
    ) -> dict[str, Any]:
        """Read-only persisted scan jobs, attempts, and unfinished/interrupted audit history (T01)."""
        return {
            "jobs": ledger.list_scan_jobs(market=market, status=status, limit=limit),
            "coverage": scan_coordinator.coverage_summary(),
        }

    @app.get("/api/scan/jobs/{job_id}")
    def get_scan_job_detail(
        job_id: str,
        include_symbols: bool = Query(default=False),
    ) -> dict[str, Any]:
        """Read-only scan job detail including per-symbol classification breakdown (T01)."""
        try:
            job = ledger.get_scan_job(job_id)
        except KeyError as exc:
            raise HTTPException(404, f"扫描任务 {job_id} 不存在") from exc
        if include_symbols and job.get("latest_attempt_id"):
            job["symbol_results"] = ledger.list_scan_symbol_results(str(job["latest_attempt_id"]))
        return job

    @app.get("/api/scan/coverage")
    def get_scan_coverage() -> dict[str, Any]:
        """Read-only per-market last successful close date, expected window, and coverage gaps (T01)."""
        return scan_coordinator.coverage_summary()

    @app.get("/api/audit/legacy-positions")
    def get_legacy_positions_audit() -> dict[str, Any]:
        """Strictly read-only T03 audit view of legacy positions, MA20/MA30 comparison & ledger adjustments."""
        all_pos = ledger.list_positions(status=None)
        oms_orders = ledger.list_oms_orders(limit=200)
        alerts = ledger.list_alerts(limit=200)
        adjustments = ledger.list_ledger_adjustments()
        out_items: list[dict[str, Any]] = []
        for pos in all_pos:
            sym = str(pos.get("symbol", ""))
            if sym == "BTC/USDT":
                out_items.append(
                    audit_btc_legacy_position(
                        position=pos,
                        oms_orders=oms_orders,
                        alerts=alerts,
                        fills=[],
                        algo_history=[],
                        pos_history=[],
                        evidence_source="local_ledger_readonly",
                    )
                )
            elif sym == "NVDA":
                end_d = pd.Timestamp.now().normalize() + pd.Timedelta(days=1)
                start_d = end_d - pd.Timedelta(days=180)
                nvda_df = warehouse.load_ohlcv(Market.US_STOCK, "NVDA", start=start_d, end=end_d, timeframe=Timeframe.D1, refresh=False)
                out_items.append(
                    audit_nvda_legacy_position(
                        position=pos,
                        oms_orders=oms_orders,
                        alerts=alerts,
                        open_exchange_positions=[],
                        pending_algo_orders=[],
                        daily_bars=nvda_df,
                        evidence_source="local_ledger_readonly",
                    )
                )
        return {
            "audited_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "environment": cfg.system.environment,
            "rule_version": cfg.framework.rule_version,
            "blocks_release": any(i.get("blocks_release") for i in out_items),
            "positions": out_items,
            "adjustments": adjustments,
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
        tz_label = "UTC" if market in {Market.BTC, Market.COMMODITY} else ("Asia/Shanghai" if market == Market.A_SHARE else "America/New_York")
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
        if not signal or not signal.get("confirmed_at") or not executable_signal(signal,market,Timeframe(signal["timeframe"])):
            raise HTTPException(status_code=400, detail="原信号已失效，请重新扫描")
        confirmed = pd.to_datetime(signal["confirmed_at"], utc=True)
        last_exit = ledger.last_exits().get(key)
        if last_exit and confirmed <= pd.to_datetime(last_exit, utc=True):
            raise HTTPException(status_code=400, detail="已平仓，请等待新的同向信号")
        if market in {Market.BTC, Market.COMMODITY}:
            duration = pd.Timedelta(hours=4 if signal["timeframe"] == "4H" else 24)
            if pd.Timestamp.now(tz="UTC") >= confirmed + duration:
                raise HTTPException(status_code=400, detail="信号已跨执行周期，请重新扫描")
        return signal

    @app.post("/api/positions")
    @exclusive(ops.execution)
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
    @exclusive(ops.execution)
    def pyramid_add(position_id: str, req: PyramidAddReq) -> dict[str, Any]:
        if (ledger.get_position(position_id) or {}).get("plan", {}).get("credit_order_id"):
            raise HTTPException(409, "策略托管仓位，禁止单独修改本地镜像")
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
    @exclusive(ops.execution)
    def update_stop(position_id: str, req: UpdateStopReq) -> dict[str, Any]:
        if (ledger.get_position(position_id) or {}).get("plan", {}).get("credit_order_id"):
            raise HTTPException(409, "策略托管仓位，禁止单独修改本地镜像")
        try:
            return ledger.update_position_stop(position_id, req.new_stop_price, req.mark_breakeven)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/positions/{position_id}/close")
    @exclusive(ops.execution)
    def close_position(position_id: str, req: ClosePositionReq) -> dict[str, Any]:
        if (ledger.get_position(position_id) or {}).get("plan", {}).get("credit_order_id"):
            raise HTTPException(409, "策略托管仓位，禁止单独修改本地镜像")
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

    def redact_hooks(config):
        return {k:("********" if k in {"wecom_url","serverchan_key","pushplus_token"} and v else v) for k,v in config.items()}

    @app.get("/api/webhooks")
    def get_webhooks() -> dict[str, Any]:
        return redact_hooks(ledger.get_webhook_config())

    @app.put("/api/webhooks")
    def save_webhooks(req: WebhookConfigReq) -> dict[str, Any]:
        updates={k:v for k,v in req.model_dump().items() if v!="********"}
        if updates.get("wecom_url"):
            url=urlsplit(req.wecom_url)
            if url.scheme!="https" or url.netloc!="qyapi.weixin.qq.com" or url.path!="/cgi-bin/webhook/send":
                raise HTTPException(422,"请使用企业微信官方机器人地址")
        saved = redact_hooks(ledger.save_webhook_config(updates))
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
    @exclusive(ops.execution)
    def save_okx_config(req: OKXConfigReq) -> dict[str, Any]:
        if not req.simulated:
            raise HTTPException(409, "模拟盘配置不能切换为实盘，请使用独立的 OKX 实盘确认页")
        previous=env_store.load_okx()
        if (req.simulated!=previous.simulated or req.api_key and req.api_key!=previous.api_key) and (
            any(p["market"]!="A_SHARE" for p in ledger.list_positions(status="OPEN")) or ledger.list_pending_oms_orders()):
            raise HTTPException(409,"仍有在途仓位或委托，禁止切换交易账户")
        try:
            creds = env_store.save_okx(req.model_dump())
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        # First-time paper setup follows the worker defaults. Replacing a key
        # still requires a fresh reconciliation before the operator resumes.
        if not previous.is_configured and creds.is_configured and cfg.system.environment == "paper":
            try:
                enable_paper_markets(ledger, creds)
            except ValueError:
                ledger.save_okx_auto_config({"enabled": False})
        else:
            ledger.save_okx_auto_config({"enabled": False})
        ledger.save_reconcile_report({"status":"NEVER_RUN","summary":"配置已修改，请重新对账","discrepancies":[]})
        ops.monitor={"state":"WAITING"}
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

    def validate_instrument(req):
        if req.market == Market.A_SHARE or not is_okx_swap_market(req.market):
            raise HTTPException(422, "A 股不在 OKX 交易；大宗商品、美股、BTC 统一在 OKX 进行合约交易")
        if req.inst_type.strip().upper() != "SWAP":
            raise HTTPException(422, "大宗商品、美股、BTC 在 OKX 仅允许进行永续合约交易 (SWAP)，已禁止现货委托")
        if req.symbol not in cfg.markets[req.market].universe.all_symbols:
            raise HTTPException(422, "标的不在当前 OKX 永续合约交易池")
        inst = (req.inst_id or resolve_okx_inst_id(req.market, req.symbol, "SWAP")).strip().upper()
        base = req.symbol.split("/")[0].upper().replace(".US", "")
        bases = {base} if req.market in {Market.BTC, Market.COMMODITY} else {base, "X" + base}
        if not inst.endswith("-USDT-SWAP") or inst not in {b + "-USDT-SWAP" for b in bases}:
            raise HTTPException(422, "市场、标的和 OKX 永续合约 (SWAP) 不匹配")
        return inst

    @app.post("/api/okx/order-preview")
    def preview_okx_order(req: OKXOrderPreviewReq) -> dict[str, Any]:
        """Authoritative server-side contract spec conversion, risk estimation & execution-permission preview."""
        adapter = _okx_adapter()
        inst_id = validate_instrument(req)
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
                check_duplicate=(not req.has_explicit_intent_id),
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
        if scenario_loss_usd>0 and okx_eq_usd>0:
            try:
                check_account(cfg,ledger,adapter.creds,okx_eq_usd,req.market,req.symbol,req.direction,scenario_loss_usd)
            except ValueError as exc:
                blocking.append(str(exc))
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
    @exclusive(ops.execution)
    def update_okx_exchange_stop(req: OKXUpdateStopReq) -> dict[str, Any]:
        """Explicitly update the OKX EXCHANGE protective stop-loss algo order (distinct from local ledger stop edit)."""
        adapter = _okx_adapter()
        if not adapter.creds.simulated:
            raise HTTPException(409, "禁止在模拟通道改动实盘保护单")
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
                market=classify_okx_inst_market(req.inst_id, cfg)[0].value,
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
    @exclusive(ops.execution)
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
        watchlist = list(
            dict.fromkeys(
                ["BTC/USDT"]
                + (cfg.markets[Market.COMMODITY].universe.all_symbols if Market.COMMODITY in cfg.markets else [])
                + (cfg.markets[Market.US_STOCK].universe.all_symbols if Market.US_STOCK in cfg.markets else [])
            )
        )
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
    @exclusive(ops.execution)
    def place_okx_order(req: OKXOrderReq, request: Request) -> dict[str, Any]:
        adapter = _okx_adapter()
        if not adapter.creds.simulated:
            raise HTTPException(409, "实盘必须从独立确认页逐笔预检与确认")
        if req.simulated!=adapter.creds.simulated:
            raise HTTPException(409,"账户环境已变化，请重新预览")
        # Server-side re-check: block OKX risk-increasing orders when reconcile has explicit discrepancy or unknown protection
        last_rec = ledger.get_last_reconcile_report()
        if last_rec and str(last_rec.get("status", "")) in {"MISMATCH", "UNKNOWN"}:
            raise HTTPException(
                status_code=400,
                detail=f"对账状态异常 ({last_rec.get('status')})，已禁止向 OKX 账户增加新风险，请先完成对账修复！",
            )
        inst_id = validate_instrument(req)
        # T31: Early idempotency, payload-conflict & frozen-instrument check BEFORE preview/reconcile
        oms = OrderManagementSystem(cfg, ledger, adapter)
        env_id, acct_id = oms._account_env_id()
        role = getattr(request.state, "authenticated_role", ROLE_OPERATOR)
        eff_intent_id = (
            (req.intent_id or req.request_id or "").strip()
            or f"manual:{env_id}:{acct_id}:{inst_id}:{req.direction.value}:{req.size:.6f}:{req.stop_loss_price:.4f}:{(req.plan.signal_date if req.plan else None) or datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M')}"
        )
        frozen_inst = oms.event_ledger.list_frozen_intents(environment=env_id, account_id=acct_id, inst_id=inst_id)
        if frozen_inst:
            f0 = frozen_inst[0]
            raise HTTPException(
                status_code=409,
                detail=f"标的 {inst_id} 存在未决冻结意图 {f0['intent_id']} ({f0['cl_ord_id']} · {f0['state']})，必须先按原编号查询核对，严禁重复或换号发单",
            )
        with ledger._connect() as _c:
            oms.event_ledger._ensure_payload_hash_column(_c)
            prev_intent = _c.execute("SELECT * FROM strategy_intents WHERE intent_id = ?", (eff_intent_id,)).fetchone()
        if prev_intent is not None:
            new_fp = oms.event_ledger.payload_fingerprint(
                market=req.market.value, symbol=req.symbol, inst_id=inst_id,
                direction=req.direction.value, action_type="OPEN",
                size=req.size, stop_loss_price=req.stop_loss_price,
            )
            old_fp = str(prev_intent["payload_hash"] or "")
            if old_fp and old_fp != new_fp:
                raise HTTPException(status_code=409, detail=f"意图 {eff_intent_id} 关键字段冲突（数量/方向/标的/止损不一致），已拒绝发送")
            if str(prev_intent["state"]) != "CREATED":
                existing_oms = ledger.get_oms_order(str(prev_intent["cl_ord_id"]))
                return {
                    "status": "IDEMPOTENT_REPLAY",
                    "intent_id": eff_intent_id,
                    "cl_ord_id": str(prev_intent["cl_ord_id"]),
                    "order": existing_oms or dict(prev_intent),
                    "message": f"幂等拦截：意图 {eff_intent_id} ({prev_intent['cl_ord_id']}) 已在途或已处理",
                }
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
        has_explicit_iid = bool((req.intent_id or req.request_id or "").strip())
        preview = preview_okx_order(OKXOrderPreviewReq(
            market=req.market, symbol=req.symbol, inst_id=inst_id, inst_type=req.inst_type,
            direction=req.direction, desired_contracts=req.size, stop_loss_price=req.stop_loss_price,
            leverage=req.leverage, order_type=req.order_type, limit_price=req.limit_price,
            strategy_stop_price=strategy.get("stop_price"), strategy_qty=strategy.get("suggested_qty"),
            has_explicit_intent_id=has_explicit_iid,
        ))
        if not preview["can_submit"]:
            raise HTTPException(status_code=400, detail=" / ".join(preview["blocking_reasons"]))
        if abs(preview["contracts"] - req.size) > 1e-9:
            raise HTTPException(status_code=400, detail="数量不符合合约步长，请重新预览")
        if preview["strategy_diff"] and not req.plan.override_reason:
            raise HTTPException(status_code=400, detail="请说明偏离策略的原因")
        ref_px, ct_val = preview["quote_price"], preview["ct_val"]

        from quant_system.execution.event_ledger import IntentFrozenError, IntentPayloadConflictError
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
                intent_id=eff_intent_id,
                verify_live_risk_and_protection=True,
                operator_authorized=(role == ROLE_OPERATOR),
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
        except (IntentFrozenError, IntentPayloadConflictError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/okx/close")
    @exclusive(ops.execution)
    def close_okx_pos(req: OKXCloseReq) -> dict[str, Any]:
        adapter = _okx_adapter()
        if not adapter.creds.simulated:
            raise HTTPException(409, "实盘平仓必须从独立确认页逐笔预检与确认")
        if req.simulated!=adapter.creds.simulated:
            raise HTTPException(409,"账户环境已变化，请核实持仓")
        try:
            cfg.assert_exchange_allowed(simulated=adapter.creds.simulated)
            res = adapter.close_okx_position(req.inst_id, mgn_mode=req.mgn_mode, pos_side=req.pos_side)
            state["okx_funds_cache"] = None
            return {"status": "PENDING_RECONCILIATION", "inst_id": req.inst_id, "simulated": adapter.creds.simulated, "raw": res.get("data", [])}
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
    @exclusive(ops.execution)
    def save_okx_auto(req: OKXAutoConfigReq) -> dict[str, Any]:
        creds = env_store.load_okx()
        if req.enabled and not creds.simulated:
            raise HTTPException(
                status_code=400,
                detail="安全硬锁拦截：当前为 OKX 实盘模式，严禁开启全自动交易！请先切回「模拟盘 Demo」。",
            )
        if req.enabled:
            if ledger.get_safe_mode().get("safe_mode") or ledger.get_kill_switch().get("active") or ledger.pending_exits():
                raise HTTPException(409,"当前存在安全锁或未处理退出，无法启用自动交易")
            ops.watch()
            if ops.monitor["state"]!="MATCHED":
                raise HTTPException(409,"账户或保护单未核实，无法启用自动交易")
        saved = ledger.save_okx_auto_config(req.model_dump())
        return {"simulated_allowed": creds.simulated, "okx_configured": creds.is_configured, "config": saved}

    @app.post("/api/okx/auto/run")
    @exclusive(ops.execution)
    def run_okx_auto(req: OKXAutoRunReq) -> dict[str, Any]:
        adapter = _okx_adapter()
        if not adapter.creds.simulated:
            raise HTTPException(
                status_code=400,
                detail="安全硬锁拦截：自动交易仅限 OKX 官方模拟盘 (simulated=true)，实盘严禁自动执行！",
            )
        scan_res = scan_once(refresh=req.refresh, push_webhooks=False)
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
            "margin_stress": bl.margin_stress,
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

    def research_file(run_id,filename):
        try:
            path=run_directory(cfg.system.reports_dir,run_id)/filename
        except ValueError as exc:
            raise HTTPException(404,"研究编号无效") from exc
        if not path.is_file():
            raise HTTPException(404,"研究文件不存在")
        return path

    @app.get("/api/research/replay.zip")
    def download_replay(run_id:str)->FileResponse:
        return FileResponse(research_file(run_id,"replay.zip"),filename=f"replay-{run_id}.zip",media_type="application/zip")

    @app.get("/api/research/check-inputs")
    @exclusive(ops.research)
    def check_inputs(run_id:str):
        report=get_latest_research()
        if report.get("experiment_record",{}).get("run_id")!=run_id or "series" not in report.get("inputs",{}):
            raise HTTPException(409,"报告已更新或缺少行情摘要，请刷新页面")
        return compare_cache(warehouse,report["inputs"])

    @app.get("/api/research/trades.csv")
    def download_trades_csv(run_id:str|None=None) -> FileResponse:
        if run_id is None and research_cache_path.exists():
            rec=get_latest_research().get("experiment_record",{})
            if rec.get("replay"):
                run_id=rec["run_id"]
        csv_path = research_file(run_id,"trades.csv") if run_id is not None else Path(cfg.system.reports_dir) / "framework_trades.csv"
        if not csv_path.exists():
            raise HTTPException(status_code=404, detail="尚未生成交易日志 CSV，请先运行一次研究回测。")
        return FileResponse(path=str(csv_path), filename="framework_trades_30fields.csv", media_type="text/csv")

    @app.get("/api/contracts/audit")
    def get_contracts_audit(venue: str = "okx", as_of_utc: str | None = None) -> dict[str, Any]:
        """P0-2 / F28: Strictly read-only contract verification table separating equity/futures proxy vs OKX SWAP."""
        from quant_system.data.contract_catalog import build_contract_verification_table

        eff_venue = "demo" if str(venue).strip().lower() == "demo" else "okx"
        return build_contract_verification_table(
            cfg,
            data_dir=cfg.system.data_dir,
            as_of_utc=as_of_utc,
            venue=eff_venue,
        )

    @app.get("/api/ops/release-preflight")
    def get_release_preflight(venue: str = "okx", as_of_utc: str | None = None) -> dict[str, Any]:
        """P0-3 / T38 / T43: Strictly read-only pre-release config, market data purity, G1 coverage & batch check."""
        from quant_system.ops.release_preflight import evaluate_release_preflight

        eff_venue = "demo" if str(venue).strip().lower() == "demo" else "okx"
        return evaluate_release_preflight(
            cfg,
            data_dir=cfg.system.data_dir,
            reports_dir=cfg.system.reports_dir,
            deployment_commit=deploy_commit,
            as_of_utc=as_of_utc,
            venue=eff_venue,
        )

    @app.get("/api/research/latest")
    def get_latest_research() -> dict[str, Any]:
        if research_cache_path.exists():
            cached = json.loads(research_cache_path.read_text(encoding="utf-8"))
            cached["experiments_history"] = _load_experiments_history()
            return cached
        raise HTTPException(404, "暂无回测缓存，请手动运行研究")

    @app.post("/api/research/run")
    @exclusive(ops.research)
    def run_research(req: ResearchRunReq) -> dict[str, Any]:
        import copy

        run_cfg = copy.deepcopy(cfg)
        if req.exit_mode in {"FIXED_2R", "MA20_TRAILING"}:
            run_cfg.framework.exit_mode = req.exit_mode

        try:
            inputs=load_inputs(run_cfg,warehouse,req.start,req.end,req.refresh,req.venue)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        report = run_framework_research(
            run_cfg, inputs.daily, inputs.execution, eval_start=req.start, eval_end=req.end, benchmark_data=inputs.benchmarks, inputs=inputs
        )
        payload = _serialize_framework_research(report, req.start, req.end)
        payload.update(inputs=inputs.manifest, config_hash=run_cfg.config_hash(), deployment_commit=deploy_commit)
        research_cache_path.parent.mkdir(parents=True, exist_ok=True)
        temp=research_cache_path.with_suffix(".tmp")
        temp.write_text(json.dumps(payload, default=str, ensure_ascii=False,allow_nan=False), encoding="utf-8")
        temp.replace(research_cache_path)
        return payload

    from quant_system.api.credit_paper import build_credit_router
    from quant_system.api.manual_live import build_live_router
    from quant_system.execution.credit_auto import CreditAuto
    from quant_system.execution.paper_mode import enable_paper_markets

    # Live API and paper protection never wait on one another's network I/O.
    from threading import Lock

    app.include_router(build_live_router(ledger, env_store, exclusive(Lock())))

    @app.post("/api/paper/enable-all")
    @exclusive(ops.execution)
    def enable_all_paper():
        creds = env_store.load_okx()
        if creds.simulated and creds.is_configured and cfg.system.environment == "paper":
            if ledger.pending_exits() or ledger.list_pending_oms_orders():
                raise HTTPException(409, "请先核实待退出持仓与未决模拟委托")
            ops.watch()
            if ops.monitor["state"] != "MATCHED":
                raise HTTPException(409, "模拟账户或保护单尚未核实，无法恢复自动交易")
        try:
            return enable_paper_markets(ledger, creds, resume=True)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    app.include_router(
        build_credit_router(
            Path(cfg.system.data_dir),
            cfg.markets[Market.A_SHARE].initial_capital,
            ledger.get_kill_switch,
            ledger,
        )
    )

    # Mount domain-modularized routers (Playbook, Attribution, Strategy Ledger, Worker/Funding/FX/Backup Infra)
    def _latest_scan_for_playbook() -> dict[str, Any] | None:
        return state.get("last_scan")

    app.include_router(
        build_playbook_and_strategy_router(
            cfg=cfg,
            warehouse=warehouse,
            ledger=ledger,
            risk_gate=risk_gate,
            get_latest_scan=_latest_scan_for_playbook,
            execution_lock=ops.execution,
        )
    )
    app.include_router(
        build_ops_and_infra_router(
            cfg=cfg,
            ledger=ledger,
            env_store=env_store,
            in_process_scheduler_enabled=eff_enable_scheduler,
        )
    )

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


def __getattr__(name: str):
    # Keep the legacy ASGI import usable without opening an account on ordinary imports.
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)
