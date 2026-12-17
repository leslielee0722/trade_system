"""FastAPI application: dashboard, K-line chart overlay, manual ledger, webhooks, backtest & ablation APIs."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import quant_system.strategies  # noqa: F401
from quant_system.backtest.research import export_markdown_report, run_full_research
from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import ConvictionTier, Direction, Market, PolicyStance, Timeframe
from quant_system.core.registry import strategy_registry
from quant_system.data.store import DataWarehouse
from quant_system.indicators.core import atr, efficiency_ratio, kama, sma, vegas_tunnel
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import NotificationDispatcher
from quant_system.live.scanner import LiveSignalScanner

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


# --- App Factory ---

def create_app(config_path: str | Path | None = None, enable_scheduler: bool = True) -> FastAPI:
    cfg: AppConfig = load_config(config_path)
    warehouse = DataWarehouse(data_dir=cfg.system.data_dir)
    ledger = PortfolioLedger(db_path=Path(cfg.system.data_dir) / "ledger.db", config=cfg)
    scanner = LiveSignalScanner(cfg, warehouse, ledger)
    research_cache_path = Path(cfg.system.reports_dir) / "research_cache.json"

    state: dict[str, Any] = {"last_scan": None, "scheduler": None}

    def _run_scheduled_scan() -> None:
        try:
            state["last_scan"] = scanner.scan_all(refresh=True, push_webhooks=True)
            logger.info("Scheduled live scan completed.")
        except Exception as exc:
            logger.error("Scheduled live scan failed: %s", exc)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if enable_scheduler:
            sched = BackgroundScheduler()
            interval_min = int(ledger.get_webhook_config().get("scan_interval_minutes", 60))
            sched.add_job(_run_scheduled_scan, "interval", minutes=max(5, interval_min), id="live_scan")
            sched.start()
            state["scheduler"] = sched
        yield
        if state["scheduler"] is not None:
            state["scheduler"].shutdown(wait=False)

    app = FastAPI(
        title="多市场自适应趋势量化交易系统 API",
        version="0.2.0",
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def _compute_global_summary(scan_data: dict[str, Any]) -> dict[str, Any]:
        accounts = scan_data["accounts"]
        monitors = scan_data["position_monitors"]
        total_init_cny = 0.0
        total_active_cny = 0.0
        total_vault_cny = 0.0
        enriched_accounts: list[dict[str, Any]] = []

        for acct in accounts:
            m_name = acct["market"]
            fx = cfg.fx_to_base(acct["currency"])
            m_pos = [p for p in monitors if p["market"] == m_name]
            margin_in_pos = sum(float(p["margin_used"]) for p in m_pos)
            unrealized = sum(float(p["unrealized_pnl"]) for p in m_pos)
            active_eq = float(acct["active_cash"]) + margin_in_pos + unrealized
            vault_bal = float(acct["vault_locked"])
            wealth = active_eq + vault_bal

            total_init_cny += float(acct["initial_capital"]) * fx
            total_active_cny += active_eq * fx
            total_vault_cny += vault_bal * fx

            enriched_accounts.append(
                {
                    **acct,
                    "margin_in_positions": round(margin_in_pos, 2),
                    "unrealized_pnl": round(unrealized, 2),
                    "active_equity": round(active_eq, 2),
                    "total_wealth": round(wealth, 2),
                    "total_wealth_cny": round(wealth * fx, 2),
                    "return_pct": round((wealth / max(float(acct["initial_capital"]), 1e-6) - 1.0) * 100.0, 2),
                    "open_positions_count": len(m_pos),
                    "max_leverage": cfg.markets[Market(m_name)].max_leverage,
                    "allow_short": cfg.markets[Market(m_name)].allow_short,
                }
            )

        total_wealth_cny = total_active_cny + total_vault_cny
        return {
            "base_currency": cfg.system.base_currency,
            "initial_capital_cny": round(total_init_cny, 2),
            "active_equity_cny": round(total_active_cny, 2),
            "vault_locked_cny": round(total_vault_cny, 2),
            "total_wealth_cny": round(total_wealth_cny, 2),
            "total_return_pct": round((total_wealth_cny / max(total_init_cny, 1e-6) - 1.0) * 100.0, 2),
            "accounts": enriched_accounts,
        }

    # --- Health & Config ---

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": "0.2.0",
            "markets": [m.value for m, mc in cfg.markets.items() if mc.enabled],
            "registered_strategies": strategy_registry.list_names(),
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
        global_acct = _compute_global_summary(scan)
        return {
            "scanned_at": scan["scanned_at"],
            "global": global_acct,
            "regimes": scan["regimes"],
            "entry_signals": scan["entry_signals"],
            "position_monitors": scan["position_monitors"],
            "alerts": ledger.list_alerts(limit=30),
            "webhooks": ledger.get_webhook_config(),
            "scoring_tiers": {
                "low_max": cfg.scoring.tiers.low_max,
                "medium_max": cfg.scoring.tiers.medium_max,
            },
        }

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
        refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        end_dt = pd.Timestamp.now().normalize()
        start_dt = end_dt - pd.Timedelta(days=int(bars * 1.7 + 260))
        df = warehouse.load_ohlcv(market, symbol, start=start_dt, end=end_dt, timeframe=Timeframe.D1, refresh=refresh)
        if df.empty:
            raise HTTPException(status_code=404, detail=f"No OHLCV data found for {market.value}:{symbol}")

        ma20 = sma(df["close"], 20)
        ma60 = sma(df["close"], 60)
        kama_s = kama(df["close"], 10, 2, 30)
        er_s = efficiency_ratio(df["close"], 20)
        atr_s = atr(df, 14)
        vt = vegas_tunnel(df["close"], 144, 169, 12)

        # Generate routed strategy markers over displayed window
        m_cfg = cfg.markets[market]
        strat_names = m_cfg.enabled_strategies or cfg.strategies.enabled_list
        markers: list[dict[str, Any]] = []
        tail_df = df.tail(bars)
        cutoff = tail_df.index[0]

        for s_name in strat_names:
            strat = strategy_registry.create(s_name, params=cfg.strategies.params.get(s_name, {}))
            prep = strat.prepare(df)
            sigs = strat.generate_signals(market, symbol, df, prep)
            for ts, sig in sigs.items():
                if ts < cutoff:
                    continue
                if sig.direction == Direction.SHORT and not m_cfg.allow_short:
                    continue
                is_long = sig.direction == Direction.LONG
                markers.append(
                    {
                        "time": ts.strftime("%Y-%m-%d"),
                        "position": "belowBar" if is_long else "aboveBar",
                        "color": "#10b981" if is_long else "#ef4444",
                        "shape": "arrowUp" if is_long else "arrowDown",
                        "text": f"{s_name.split('_')[0].upper()} {'多' if is_long else '空'}",
                        "strategy": s_name,
                        "price": round(sig.entry_price, 4),
                        "stop": round(sig.stop_price, 4),
                        "reason": sig.reason,
                    }
                )
        markers.sort(key=lambda x: x["time"])

        # Open manual position stop-loss & entry overlays
        open_pos = [p for p in ledger.list_positions(status="OPEN", market=market) if p["symbol"] == symbol]
        price_lines: list[dict[str, Any]] = []
        for p in open_pos:
            price_lines.append({"price": float(p["avg_entry_price"]), "color": "#38bdf8", "title": f"持仓均价 ({p['direction']})"})
            price_lines.append({"price": float(p["current_stop_price"]), "color": "#f59e0b", "title": "当前动态止损"})

        candles = []
        indicators = []
        for ts, row in tail_df.iterrows():
            t_str = ts.strftime("%Y-%m-%d")
            candles.append(
                {
                    "time": t_str,
                    "open": round(float(row["open"]), 4),
                    "high": round(float(row["high"]), 4),
                    "low": round(float(row["low"]), 4),
                    "close": round(float(row["close"]), 4),
                    "volume": round(float(row["volume"]), 2),
                }
            )
            indicators.append(
                {
                    "time": t_str,
                    "ma20": _clean_float(ma20.loc[ts]),
                    "ma60": _clean_float(ma60.loc[ts]),
                    "kama": _clean_float(kama_s.loc[ts]),
                    "vegas_fast": _clean_float(vt.loc[ts, "ema_fast"]),
                    "vegas_slow": _clean_float(vt.loc[ts, "ema_slow"]),
                    "er": _clean_float(er_s.loc[ts]),
                    "atr": _clean_float(atr_s.loc[ts]),
                }
            )

        return {
            "market": market.value,
            "symbol": symbol,
            "routed_strategies": strat_names,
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

    # --- Research, Backtest & Ablation Lab API ---

    def _serialize_research(report: Any, start: str, end: str) -> dict[str, Any]:
        gs = report.baseline.global_summary
        eq = report.baseline.global_equity_curve
        eq_points = [
            {
                "time": ts.strftime("%Y-%m-%d"),
                "total_wealth": round(float(r["total_wealth"]), 2),
                "active_equity": round(float(r["active_equity"]), 2),
                "vault_balance": round(float(r["vault_balance"]), 2),
            }
            for ts, r in eq.iterrows()
        ]
        per_market_curves: dict[str, list[dict[str, Any]]] = {}
        per_market_summaries: list[dict[str, Any]] = []
        for m, mr in report.baseline.market_results.items():
            per_market_summaries.append(asdict(mr.summary))
            per_market_curves[m.value] = [
                {
                    "time": ts.strftime("%Y-%m-%d"),
                    "total_wealth": round(float(r["total_wealth"]), 2),
                    "regime": str(r["regime"]),
                }
                for ts, r in mr.equity_curve.iterrows()
            ]
        all_reviews = [asdict(rv) for r in report.baseline.market_results.values() for rv in r.reviews]
        # Top 40 most instructive reviews (sorted by |r_multiple| desc + latest)
        top_reviews = sorted(all_reviews, key=lambda x: abs(float(x.get("r_multiple", 0.0))), reverse=True)[:40]

        return {
            "start": start,
            "end": end,
            "global_summary": asdict(gs),
            "market_summaries": per_market_summaries,
            "global_equity_curve": eq_points,
            "market_curves": per_market_curves,
            "strategy_leaderboard": report.strategy_leaderboard.to_dict(orient="records"),
            "tier_validation": report.tier_validation_table.to_dict(orient="records"),
            "ablation_table": report.ablation_table.to_dict(orient="records"),
            "walk_forward": report.walk_forward_table.to_dict(orient="records"),
            "correlation_matrix": (
                report.baseline.correlation_matrix.reset_index().rename(columns={"index": "Market"}).to_dict(orient="records")
                if not report.baseline.correlation_matrix.empty
                else []
            ),
            "reviews": top_reviews,
        }

    @app.get("/api/research/latest")
    def get_latest_research() -> dict[str, Any]:
        if research_cache_path.exists():
            return json.loads(research_cache_path.read_text(encoding="utf-8"))
        # Compute once from local Parquet cache and save for instant future loads
        return run_research(ResearchRunReq(start="2021-01-01", end="2026-12-01", refresh=False))

    @app.post("/api/research/run")
    def run_research(req: ResearchRunReq) -> dict[str, Any]:
        warm_start = (pd.Timestamp(req.start) - pd.Timedelta(days=365)).strftime("%Y-%m-%d")
        macro_df = warehouse.load_macro(start=warm_start, end=req.end, refresh=req.refresh)
        market_data: dict[Market, dict[str, pd.DataFrame]] = {}
        benchmarks: dict[Market, pd.DataFrame] = {}

        for m, mc in cfg.markets.items():
            if not mc.enabled:
                continue
            bm = warehouse.load_ohlcv(m, mc.benchmark, start=warm_start, end=req.end, refresh=req.refresh)
            if bm.empty:
                continue
            benchmarks[m] = bm
            sym_map: dict[str, pd.DataFrame] = {}
            for sym in mc.universe.all_symbols:
                df = warehouse.load_ohlcv(m, sym, start=warm_start, end=req.end, refresh=req.refresh)
                if not df.empty:
                    sym_map[sym] = df
            market_data[m] = sym_map

        report = run_full_research(cfg, market_data, benchmarks, macro_df, eval_start=req.start)
        export_markdown_report(report, Path(cfg.system.reports_dir) / "latest_research_report.md", req.start, req.end)
        payload = _serialize_research(report, req.start, req.end)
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
