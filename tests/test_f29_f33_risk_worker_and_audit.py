"""Comprehensive Regression Suite for F29–F33 & Master Plan Next-Round Items 1–4.

Covers:
1. F29: Config identity split (`config_hash`, `strategy_params_hash`, `app_ops_hash`), frozen historical
   configs (`v2.8`, `v3.0`, `v3.1`) vs active `v3.2`, release.sh dual-service/drain checks & deploy_revision.sh CI gate.
2. F30: Unified risk evaluation across Backtest, DecisionKernel, LiveSignalScanner, PreTradeRiskGate & OKX check_account;
   single-market 35% halt isolation (other OKX markets stay active) vs shared-margin insufficiency & account-level stop;
   exports `risk_matrix.csv`.
3. F31: Worker `SAFE_MODE_VERSION_MISMATCH` + `EMERGENCY_FLATTEN` coincidence, scan lease conflict + emergency flatten,
   add-on network disconnect + partial fill + cancel interleaving + full-position stop replacement + old-stop cancel timeout;
   exports `order_timeline.jsonl` and liquidation audit diff (`liquidation_audit_diff.json`).
4. F32: Fresh `STOPPED` heartbeat MUST report `healthy=False`; config/market mismatch MUST report `healthy=False`;
   direct tests on `QuantBackgroundWorker` registered scheduler callbacks (first post-close scan, degraded pre-refresh
   zero-order backfill, completed window non-overwrite, pagination gap failure alerting, startup recovery).
5. F33: Complete holding cycle aggregation (`aggregate_complete_holding_cycles`), strict rejection of legacy bars
   without `bar_source == 'okx:swap'`, and `1x` vs `2x` trade divergence explanation (`explain_1x_vs_2x_trade_divergence`).
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from quant_system.backtest.v32_audit import (
    aggregate_complete_holding_cycles,
    explain_1x_vs_2x_trade_divergence,
    load_pure_contract_vs_proxy_bars,
)
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, StandardTradeLog, Timeframe
from quant_system.data.providers import DataProvider
from quant_system.data.store import DataWarehouse
from quant_system.execution.event_ledger import IntentFrozenError
from quant_system.ops.execution_safety_audit import build_legacy_issues_audit_report
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter, OrderAck
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.oms import OrderManagementSystem
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scan_jobs import ScanLeaseBusyError
from quant_system.live.scanner import LiveSignalScanner
from quant_system.live.worker import QuantBackgroundWorker, read_worker_heartbeat
from quant_system.ops.release_preflight import evaluate_release_preflight
from quant_system.risk.exchange import check_account
from quant_system.risk.pre_trade import PreTradeRiskGate
from quant_system.risk.unified_account_risk import (
    detect_okx_margin_isolation_mode,
    evaluate_unified_account_and_market_risk,
)
from quant_system.strategies.decision_kernel import decide_bar_portfolio


class _NoopProvider(DataProvider):
    def fetch_ohlcv(self, symbol: str, start: Any, end: Any = None, timeframe: Timeframe = Timeframe.D1) -> pd.DataFrame:
        return pd.DataFrame()


def _synth_breakout_bars(periods: int = 130, end_date: str = "2026-12-22", base: float = 100.0, source: str = "okx:swap") -> pd.DataFrame:
    idx = pd.date_range(end=end_date, periods=periods, freq="D")
    p1 = np.linspace(base, base * 1.25, periods - 25)
    p2 = np.full(24, base * 1.252)
    p3 = np.array([base * 1.31])
    close = np.concatenate([p1, p2, p3])
    open_px = np.r_[close[0], close[:-1]]
    vol = np.full(periods, 100_000.0)
    vol[-1] = 240_000.0
    df = pd.DataFrame(
        {
            "open": open_px,
            "high": np.maximum(open_px, close) * 1.005,
            "low": np.minimum(open_px, close) * 0.995,
            "close": close,
            "volume": vol,
            "turnover": close * vol,
        },
        index=idx,
    )
    if source:
        df["bar_source"] = source
    return df


class _IsolatedFakeOKXAdapter(OKXExecutionAdapter):
    """Deterministic in-memory OKX Demo fake supporting partial fills, timeouts, market-scoped positions & stop delays."""

    def __init__(self) -> None:
        super().__init__(OKXCredentials(api_key="demo_k", api_secret="demo_s", passphrase="demo_p", simulated=True, td_mode="cross"))
        self.equity_usd = 50_000.0
        self.avail_eq_usd = 40_000.0
        self.positions: list[dict[str, Any]] = []
        self.regular_orders: dict[str, dict[str, Any]] = {}
        self.algo_orders: list[dict[str, Any]] = []
        self.fail_submit_timeout = False
        self.fail_cancel_old_algo = False
        self.submit_calls: list[dict[str, Any]] = []
        self.closed_inst_ids: list[str] = []
        self._seq = 1000

    def get_account_pos_mode(self) -> str:
        return "net_mode"

    def get_account_balance(self) -> dict[str, Any]:
        return {
            "simulated": True,
            "total_eq_usd": self.equity_usd,
            "adj_eq_usd": self.equity_usd,
            "avail_eq_usd": self.avail_eq_usd,
            "imr_usd": max(0.0, self.equity_usd - self.avail_eq_usd),
            "mmr_usd": 500.0,
            "details": [{"ccy": "USDT", "eq": self.equity_usd, "avail_bal": self.avail_eq_usd, "eq_usd": self.equity_usd, "upl": 0.0}],
        }

    def get_open_positions(self) -> list[dict[str, Any]]:
        return [dict(p) for p in self.positions if float(p.get("quantity", 0)) > 0]

    def get_instrument_spec(self, inst_id: str) -> dict[str, Any]:
        return {
            "ct_val": 1.0,
            "lot_sz": 1.0,
            "min_sz": 1.0,
            "tick_sz": 0.01,
            "tick_sz_str": "0.01",
            "lot_sz_str": "1",
            "max_lever": 5.0,
        }

    def discover_instruments(self, symbols: list[str]) -> dict[str, Any]:
        mapped = []
        for s in symbols:
            base = s.split("/")[0].upper()
            mapped.append({"symbol": s, "swap_inst_id": f"{base}-USDT-SWAP", "tradable_on_okx": True})
        return {"spot_count": 0, "swap_count": len(mapped), "mapped_watchlist": mapped}

    def get_ticker_price(self, inst_id: str) -> float | None:
        for p in self.positions:
            if p["inst_id"] == inst_id:
                return float(p.get("mark_price", p["avg_px"]))
        return 100.0

    def get_orderbook_top(self, inst_id: str, depth: int = 5) -> dict[str, Any] | None:
        px = self.get_ticker_price(inst_id) or 100.0
        return {"inst_id": inst_id, "bid1": px * 0.9998, "ask1": px * 1.0002, "mid": px, "spread_bps": 4.0}

    def get_pending_orders(self, inst_id: str | None = None) -> list[dict]:
        rows = [r for r in self.regular_orders.values() if r.get("state") in {"live", "partially_filled"}]
        return [r for r in rows if not inst_id or r.get("instId") == inst_id]

    def get_pending_algo_orders(self, inst_id: str | None = None) -> list[dict]:
        return [r for r in self.algo_orders if r.get("state") == "live" and (not inst_id or r.get("instId") == inst_id)]

    def all_pending_algos(self, inst_id: str | None = None) -> list[dict]:
        return self.get_pending_algo_orders(inst_id)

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
        cl_ord_id: str | None = None,
    ) -> OrderAck:
        self._seq += 1
        ord_id = f"ORD{self._seq}"
        cid = cl_ord_id or f"CID{self._seq}"
        self.submit_calls.append({"inst_id": inst_id, "cl_ord_id": cid, "size": size, "stop_loss_price": stop_loss_price})
        if self.fail_submit_timeout:
            # Simulate exchange receiving order & partially filling 2 contracts before client cancel/timeout!
            part_sz = min(2.0, float(size))
            self.regular_orders[cid] = {
                "ordId": ord_id,
                "clOrdId": cid,
                "instId": inst_id,
                "state": "canceled",
                "avgPx": "110.0",
                "accFillSz": str(part_sz),
                "fee": "-0.11",
            }
            matched = [p for p in self.positions if p["inst_id"] == inst_id and p["direction"] == direction.value]
            if matched:
                old_q = float(matched[0]["quantity"])
                old_p = float(matched[0]["avg_px"])
                new_q = old_q + part_sz
                matched[0]["avg_px"] = round((old_p * old_q + 110.0 * part_sz) / new_q, 4)
                matched[0]["quantity"] = new_q
            else:
                self.positions.append({
                    "inst_id": inst_id, "direction": direction.value, "quantity": part_sz,
                    "avg_px": 110.0, "mark_price": 110.0, "mgn_mode": "cross", "pos_side": "net",
                    "margin": 110.0 * part_sz / max(leverage, 1.0), "leverage": leverage, "upl": 0.0,
                })
            raise TimeoutError("Simulated network disconnect right after order submission")

        self.regular_orders[cid] = {
            "ordId": ord_id, "clOrdId": cid, "instId": inst_id,
            "state": "filled", "avgPx": "100.0", "accFillSz": str(size), "fee": "-0.10",
        }
        self.positions.append({
            "inst_id": inst_id, "direction": direction.value, "quantity": float(size),
            "avg_px": 100.0, "mark_price": 100.0, "mgn_mode": "cross", "pos_side": "net",
            "margin": 100.0 * float(size) / max(leverage, 1.0), "leverage": leverage, "upl": 0.0,
        })
        self.algo_orders.append({
            "algoId": f"ALG{self._seq}", "algoClOrdId": f"QSL{self._seq}", "instId": inst_id,
            "side": "sell" if direction == Direction.LONG else "buy", "posSide": "net", "tdMode": "cross",
            "state": "live", "ordType": "conditional", "sz": str(int(size)), "slTriggerPx": f"{stop_loss_price:.2f}",
            "reduceOnly": "true",
        })
        return OrderAck(order_id=ord_id, status="SUBMITTED", message="ok")

    def get_order_detail(self, inst_id: str, ord_id: str | None = None, cl_ord_id: str | None = None) -> dict[str, Any]:
        row = self.regular_orders.get(str(cl_ord_id or "")) or {}
        if not row and ord_id:
            row = next((r for r in self.regular_orders.values() if r.get("ordId") == ord_id), {})
        if not row:
            raise RuntimeError(f"Order not found: {cl_ord_id or ord_id}")
        return {
            "ord_id": str(row["ordId"]),
            "cl_ord_id": str(row["clOrdId"]),
            "state": str(row["state"]).lower(),
            "avg_px": float(row["avgPx"]),
            "acc_fill_sz": float(row["accFillSz"]),
            "fee": abs(float(row["fee"])),
            "raw": row,
        }

    def _request(self, method: str, path: str, params: dict | None = None, body_obj: Any = None, auth: bool = False) -> dict[str, Any]:
        if path == "/api/v5/trade/order-algo" and method == "POST":
            self._seq += 1
            aid = f"ALG{self._seq}"
            self.algo_orders.append({
                "algoId": aid,
                "algoClOrdId": body_obj.get("algoClOrdId", f"QSL{self._seq}"),
                "instId": body_obj["instId"],
                "side": body_obj["side"],
                "posSide": body_obj.get("posSide", "net"),
                "tdMode": body_obj.get("tdMode", "cross"),
                "state": "live",
                "ordType": body_obj.get("ordType", "conditional"),
                "sz": str(body_obj["sz"]),
                "slTriggerPx": str(body_obj["slTriggerPx"]),
                "reduceOnly": "true" if body_obj.get("reduceOnly") else "false",
            })
            return {"code": "0", "data": [{"algoId": aid, "sCode": "0"}]}
        if path == "/api/v5/trade/cancel-algos" and method == "POST":
            if self.fail_cancel_old_algo:
                raise TimeoutError("Simulated cancel-algos network delay/timeout (old stop still live)")
            ids = {b["algoId"] for b in body_obj}
            for a in self.algo_orders:
                if a["algoId"] in ids:
                    a["state"] = "canceled"
            return {"code": "0", "data": [{"algoId": i, "sCode": "0"} for i in ids]}
        if path == "/api/v5/trade/cancel-batch-orders" and method == "POST":
            ids = {b["ordId"] for b in body_obj}
            for r in self.regular_orders.values():
                if r["ordId"] in ids:
                    r["state"] = "canceled"
            return {"code": "0", "data": [{"ordId": i, "sCode": "0"} for i in ids]}
        raise NotImplementedError(f"Unmocked {method} {path}")

    def close_okx_position(self, inst_id: str, mgn_mode: str = "cross", pos_side: str | None = None) -> dict[str, Any]:
        self.closed_inst_ids.append(inst_id)
        self.positions = [p for p in self.positions if p["inst_id"] != inst_id]
        for a in self.algo_orders:
            if a["instId"] == inst_id:
                a["state"] = "canceled"
        return {"code": "0", "data": [{"instId": inst_id}]}


def test_f29_config_digest_split_and_release_script_gates(tmp_path: Path) -> None:
    c28 = load_config("config/v2.8_frozen.yaml")
    c30 = load_config("config/v3.0_four_market_frozen.yaml")
    c31 = load_config("config/v3.1_four_market_frozen.yaml")
    c32 = load_config("config/default.yaml")

    assert c28.config_hash() == "fb03ac7a636e"
    assert c30.config_hash() == "44795980d817"
    assert c32.config_hash() == "449732e13321"
    assert c32.framework.max_positions_per_industry == 3
    assert c32.framework.enforce_cn_limit_locks is True

    # Path change alters app_ops_hash WITHOUT altering strategy_params_hash!
    c32_alt_dir = c32.model_copy(deep=True)
    c32_alt_dir.system.data_dir = str(tmp_path / "other_data")
    assert c32_alt_dir.strategy_params_hash() == c32.strategy_params_hash()
    assert c32_alt_dir.app_ops_hash() != c32.app_ops_hash()

    # Strategy param change alters strategy_params_hash WITHOUT altering app_ops_hash!
    c32_alt_risk = c32.model_copy(deep=True)
    c32_alt_risk.framework.market_initial_risk_pct["BTC"] = 0.0200
    assert c32_alt_risk.strategy_params_hash() != c32.strategy_params_hash()
    assert c32_alt_risk.app_ops_hash() == c32.app_ops_hash()

    # Preflight exposes full config_identity & honest SHARED_OKX_MARGIN disclosure
    pf = evaluate_release_preflight(c32, data_dir=tmp_path / "ds", reports_dir=tmp_path / "rep", deployment_commit="abc123456789")
    assert pf["config_identity"]["strategy_params_hash"] == c32.strategy_params_hash()
    assert pf["config_identity"]["app_ops_hash"] == c32.app_ops_hash()
    assert pf["margin_isolation"]["mode"] == "SHARED_OKX_MARGIN"
    assert pf["margin_isolation"]["real_exchange_margin_isolated"] is False

    # Verify release.sh checks BOTH services & aborts on drain failure, and deploy_revision.sh checks GitHub CI
    rel_sh = Path("scripts/release.sh").read_text(encoding="utf-8")
    dep_sh = Path("scripts/deploy_revision.sh").read_text(encoding="utf-8")
    assert "CRITICAL: Release drain failed" in rel_sh
    assert "worker-health" in rel_sh
    assert "IMAGE_IDENTITY_JSON:" in rel_sh
    assert "Backend Pytest & Frontend Build" in dep_sh


def test_f30_unified_risk_parity_single_market_halt_vs_shared_margin_and_export(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "ds")
    cfg.system.reports_dir = str(tmp_path / "rep")
    wh = DataWarehouse(cfg.system.data_dir, providers={m: _NoopProvider() for m in cfg.markets})
    for m, sym in ((Market.BTC, "BTC/USDT"), (Market.COMMODITY, "XAU"), (Market.US_STOCK, "NVDA"), (Market.US_STOCK, "SPY")):
        wh.save_ohlcv(m, sym, _synth_breakout_bars(130, "2026-12-22", base=100.0), Timeframe.D1)
    cfg.markets[Market.A_SHARE].enabled = False
    cfg.markets[Market.US_STOCK].universe.etfs = ["SPY"]
    cfg.markets[Market.US_STOCK].universe.watchlist = ["NVDA"]
    cfg.markets[Market.COMMODITY].universe.watchlist = ["XAU"]

    ledger = PortfolioLedger(tmp_path / "ds" / "ledger.db", cfg)
    # Establish HWM on US_STOCK = 30,000, then drop US_STOCK sub-account equity to 18,000 (-40% >= 35% halt!)
    ledger.update_market_equity_hwm(Market.US_STOCK, 30_000.0)
    with ledger._connect() as conn:
        conn.execute("UPDATE market_accounts SET active_cash = 18000.0 WHERE market = 'US_STOCK'")

    scanner = LiveSignalScanner(cfg, wh, ledger)
    scan_res = scanner.scan_all(refresh=False, push_webhooks=False, as_of=pd.Timestamp("2026-12-23T12:00:00Z"))

    # 1. Global kill switch MUST NOT fire when only US_STOCK sub-account breached -35%; BTC & COMMODITY remain active!
    assert ledger.get_kill_switch()["active"] is False
    assert ledger.get_market_halt(Market.US_STOCK)["active"] is True
    assert ledger.get_market_halt(Market.BTC)["active"] is False
    assert ledger.get_market_halt(Market.COMMODITY)["active"] is False

    sigs_by_mkt = {s["market"]: s for s in scan_res["entry_signals"]}
    assert sigs_by_mkt["US_STOCK"]["approved"] is False
    assert sigs_by_mkt["US_STOCK"]["block_code"] == "MARKET_RISK_HALT"
    assert sigs_by_mkt["BTC"]["approved"] is True
    assert sigs_by_mkt["COMMODITY"]["approved"] is True

    # 2. DecisionKernel, PreTradeRiskGate & check_account MUST produce the EXACT same per-market & shared-margin decisions!
    gate = PreTradeRiskGate(cfg, ledger)
    creds = OKXCredentials(api_key="demo_k", simulated=True)
    dk_us = decide_bar_portfolio(
        config=cfg, market=Market.US_STOCK, visible_bars={"NVDA": _synth_breakout_bars(130, "2026-12-22")},
        benchmark_bars=_synth_breakout_bars(130, "2026-12-22"), global_equity_base=400_000.0,
        free_cash_ccy=18_000.0, market_dd_ratio=0.40,
    )
    assert dk_us[0].action == "BLOCKED" and dk_us[0].block_reason == "MARKET_RISK_HALT"
    assert not gate.check_order(Market.US_STOCK, "NVDA-USDT-SWAP", Direction.LONG, 1.0, 2.0, 110.0, ref_price=130.0).passed
    assert gate.check_order(Market.BTC, "BTC-USDT-SWAP", Direction.LONG, 1.0, 2.0, 110.0, ref_price=130.0).passed
    with pytest.raises(ValueError, match="MARKET_RISK_HALT"):
        check_account(cfg, ledger, creds, 50_000.0, Market.US_STOCK, "NVDA", Direction.LONG, 100.0)
    check_account(cfg, ledger, creds, 50_000.0, Market.BTC, "BTC/USDT", Direction.LONG, 100.0, avail_eq_usd=40_000.0)

    # 3. Market-scoped emergency flatten ONLY closes US_STOCK on OKX, preserving BTC & COMMODITY positions!
    fake_okx = _IsolatedFakeOKXAdapter()
    fake_okx.positions = [
        {"inst_id": "NVDA-USDT-SWAP", "direction": "LONG", "quantity": 5.0, "avg_px": 130.0, "mark_price": 110.0, "mgn_mode": "cross", "pos_side": "net"},
        {"inst_id": "BTC-USDT-SWAP", "direction": "LONG", "quantity": 2.0, "avg_px": 90000.0, "mark_price": 92000.0, "mgn_mode": "cross", "pos_side": "net"},
    ]
    ledger.set_market_halt(Market.US_STOCK, True, "US -40% DD", mode="EMERGENCY_FLATTEN_MARKET")
    trader = OKXDemoAutoTrader(cfg, wh, ledger, scanner, fake_okx)
    m_flat = trader.process_emergency_reductions(push_webhooks=False)
    assert m_flat is not None and m_flat["status"] == "MARKET_FLATTEN_CONFIRMED"
    assert fake_okx.closed_inst_ids == ["NVDA-USDT-SWAP"]
    assert [p["inst_id"] for p in fake_okx.get_open_positions()] == ["BTC-USDT-SWAP"]
    assert ledger.get_market_halt(Market.US_STOCK)["mode"] == "BLOCK_MARKET_NEW_ORDERS"

    # 4. Export risk_matrix.csv across scenarios for Item 2 audit
    scenarios = [
        ("US_SUBACCOUNT_40PCT_DD", Market.US_STOCK, "OPEN", 0.40, 0.05, 0.05, 50000.0, 40000.0, 100.0),
        ("BTC_SIBLING_HEALTHY", Market.BTC, "OPEN", 0.02, 0.05, 0.05, 50000.0, 40000.0, 100.0),
        ("SHARED_MARGIN_12PCT_FREE", Market.BTC, "OPEN", 0.02, 0.05, 0.05, 50000.0, 6000.0, 100.0),
        ("OKX_ACCOUNT_36PCT_DD", Market.COMMODITY, "OPEN", 0.05, 0.10, 0.36, 32000.0, 25000.0, 100.0),
        ("EMERGENCY_REDUCE_UNDER_HALT", Market.US_STOCK, "REDUCE", 0.40, 0.40, 0.40, 30000.0, 1000.0, 0.0),
    ]
    matrix_rows = []
    for name, mk, act, m_dd, g_dd, okx_dd, eq, free_m, add_r in scenarios:
        v = evaluate_unified_account_and_market_risk(
            config=cfg, market=mk, action=act, market_dd_ratio=m_dd, global_dd_ratio=g_dd,
            okx_account_dd_ratio=okx_dd, shared_okx_equity_usd=eq, shared_okx_free_margin_usd=free_m, added_risk_usd=add_r,
        )
        matrix_rows.append({"scenario": name, "market": mk.value, "action": act, "allowed": v.allowed, "block_code": v.block_code, "scope": v.scope, "isolation": v.margin_isolation_mode})
    assert matrix_rows[0]["allowed"] is False and matrix_rows[0]["block_code"] == "MARKET_RISK_HALT"
    assert matrix_rows[1]["allowed"] is True
    assert matrix_rows[2]["allowed"] is False and matrix_rows[2]["block_code"] == "SHARED_MARGIN_INSUFFICIENT"
    assert matrix_rows[3]["allowed"] is False and matrix_rows[3]["block_code"] == "OKX_ACCOUNT_RISK_HALT"
    assert matrix_rows[4]["allowed"] is True

    out_csv = tmp_path / "risk_matrix.csv"
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(matrix_rows[0].keys()))
        w.writeheader()
        w.writerows(matrix_rows)
    assert out_csv.is_file()


def test_f31_worker_safe_mode_and_lease_busy_emergency_flatten_plus_partial_fill_stop_recovery(tmp_path: Path) -> None:
    import yaml

    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "ds")
    cfg.system.reports_dir = str(tmp_path / "rep")
    for m in cfg.markets:
        cfg.markets[m].enabled = m == Market.BTC
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("OKX_API_KEY=demo_k\nOKX_API_SECRET=demo_s\nOKX_PASSPHRASE=demo_p\nOKX_SIMULATED=true\n", encoding="utf-8")

    worker = QuantBackgroundWorker(config_path=cfg_file, env_path=env_file)
    fake_okx = _IsolatedFakeOKXAdapter()
    worker._make_adapter = lambda _creds: fake_okx  # type: ignore[method-assign]

    # --- Scenario 1: SAFE_MODE_VERSION_MISMATCH + EMERGENCY_FLATTEN coinciding ---
    worker.ledger.open_manual_position(Market.BTC, "BTC/USDT", Direction.LONG, 90000.0, 0.10, 86000.0, leverage=2.0)
    worker.ledger.check_and_record_runtime_version(rule_version="v3.0-old", config_hash="oldhash00000")
    sm = worker.ledger.check_and_record_runtime_version(rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash())
    assert sm["safe_mode"] is True

    fake_okx.positions = [{"inst_id": "BTC-USDT-SWAP", "direction": "LONG", "quantity": 3.0, "avg_px": 100.0, "mark_price": 98.0, "mgn_mode": "cross", "pos_side": "net"}]
    worker.ledger.set_kill_switch(True, "账户级急停强平测试", mode="EMERGENCY_FLATTEN")

    # Even when scan_coordinator raises ScanLeaseBusyError AND safe_mode=True, worker MUST execute emergency flatten!
    worker.scan_coordinator.run_scan = lambda **_kw: (_ for _ in ()).throw(ScanLeaseBusyError("lease busy"))  # type: ignore[method-assign]
    j_rec = worker.run_scheduled_scan(trigger_type="SCHEDULED")
    assert j_rec["status"] == "SKIPPED_LEASE_BUSY"
    assert fake_okx.get_open_positions() == []
    # Because local ledger still has an unlinked manual position (rec_status=MISMATCH), mode stays EMERGENCY_FLATTEN until reconciled!
    assert worker.ledger.get_kill_switch()["mode"] == "EMERGENCY_FLATTEN"
    for p in worker.ledger.list_positions("OPEN"):
        worker.ledger.close_manual_position(p["position_id"], 90000.0, "RECONCILED_CLOSURE")
    j_rec2 = worker.run_scheduled_scan(trigger_type="SCHEDULED")
    assert j_rec2["status"] == "SKIPPED_LEASE_BUSY"
    assert worker.ledger.get_kill_switch()["mode"] == "BLOCK_NEW_ORDERS"
    # Safe mode remains active so new risk-increasing cycles are still blocked!
    trader = OKXDemoAutoTrader(cfg, worker.warehouse, worker.ledger, worker.scanner, fake_okx)
    assert trader.run_cycle(push_webhooks=False)["status"] == "SAFE_MODE_VERSION_MISMATCH"

    # --- Scenario 2: Add-on disconnect + partial fill (2/4) + cancel + stop replacement + old-stop cancel timeout ---
    worker.ledger.acknowledge_safe_mode(rule_version=cfg.framework.rule_version, config_hash=cfg.config_hash())
    worker.ledger.set_kill_switch(False)
    for p in worker.ledger.list_positions("OPEN"):
        worker.ledger.close_manual_position(p["position_id"], 91000.0, "RESET")

    fake_okx2 = _IsolatedFakeOKXAdapter()
    oms = OrderManagementSystem(cfg, worker.ledger, fake_okx2)
    worker.ledger.save_reconcile_report({"checked_at": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "MATCHED", "exchange_open_count": 0})

    # Open initial 3-contract BTC position
    r_open = oms.submit_okx_order(
        market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP", direction=Direction.LONG,
        size=3.0, stop_loss_price=92.0, leverage=2.0, ref_price=100.0, ct_val=1.0,
        source="OKX_AUTO_ENTRY", intent_id="intent:btc:open:1", verify_live_risk_and_protection=True,
    )
    assert r_open["status"] == "FILLED" and r_open["filled_sz"] == 3.0
    pos_open = worker.ledger.list_positions("OPEN")[0]
    assert pos_open["quantity"] == 3.0

    # Inject network disconnect on 1-contract (<= 50% of 3 = 1.5 -> let's submit 1.5 rounded to 1 or initial=4, add=2!)
    # Wait: initial=3 -> 50% cap = 1.5 contracts; let's test add size=1.0? No, fake_okx partial fills min(2, size), so let's open initial=4 -> add=2, or test initial=6 -> add=3 (partial fill 2 of 3 + cancel)!
    for p in worker.ledger.list_positions("OPEN"):
        worker.ledger.close_manual_position(p["position_id"], 101.0, "RESET2")
    fake_okx2.positions.clear()
    fake_okx2.algo_orders.clear()
    worker.ledger.save_reconcile_report({"checked_at": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "MATCHED", "exchange_open_count": 0})

    oms.submit_okx_order(
        market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP", direction=Direction.LONG,
        size=6.0, stop_loss_price=92.0, leverage=2.0, ref_price=100.0, ct_val=1.0,
        source="OKX_AUTO_ENTRY", intent_id="intent:btc:open:6", verify_live_risk_and_protection=True,
    )
    worker.ledger.save_reconcile_report({"checked_at": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ"), "status": "MATCHED", "exchange_open_count": 1})

    # Submit 3-contract ADD_ON (50% of 6) -> disconnects mid-flight after 2 contracts fill & remaining 1 cancels!
    fake_okx2.fail_submit_timeout = True
    with pytest.raises(TimeoutError):
        oms.submit_okx_order(
            market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP", direction=Direction.LONG,
            size=3.0, stop_loss_price=101.0, leverage=2.0, ref_price=110.0, ct_val=1.0,
            source="OKX_AUTO_PYRAMID", mirror_to_ledger=False, intent_id="intent:btc:add1",
            verify_live_risk_and_protection=True, defer_post_fill_protection_check=True,
        )
    submits_before_recovery = len(fake_okx2.submit_calls)

    # Swapping to a new intent_id on the frozen instrument MUST be blocked with zero exchange calls!
    with pytest.raises(IntentFrozenError):
        oms.submit_okx_order(
            market=Market.BTC, symbol="BTC/USDT", inst_id="BTC-USDT-SWAP", direction=Direction.LONG,
            size=1.0, stop_loss_price=101.0, leverage=2.0, ref_price=110.0, ct_val=1.0,
            source="OKX_AUTO_PYRAMID", mirror_to_ledger=False, intent_id="intent:btc:add1_bypass",
        )
    assert len(fake_okx2.submit_calls) == submits_before_recovery

    # Recover while old-stop cancel times out: NEW 8-contract stop MUST stay live (never retired early!),
    # local position updates to 6 + 2 = 8 contracts, and PROTECTION_OVER freezes new risk!
    fake_okx2.fail_submit_timeout = False
    fake_okx2.fail_cancel_old_algo = True
    rec1 = oms.recover_frozen_intents()
    rec2 = oms.recover_frozen_intents()  # Idempotent replay #2
    assert len(fake_okx2.submit_calls) == submits_before_recovery  # ZERO duplicate order sent
    assert rec1[0]["state"] == "PARTIALLY_FILLED_CANCELED" and rec1[0]["filled_sz"] == 2.0
    assert rec2 == []
    pos_after = worker.ledger.list_positions("OPEN")[0]
    assert pos_after["quantity"] == pytest.approx(8.0)
    live_stops = fake_okx2.get_pending_algo_orders("BTC-USDT-SWAP")
    assert any(a["sz"] == "8" and float(a["slTriggerPx"]) == pytest.approx(101.0) for a in live_stops)
    assert worker.ledger.get_kill_switch()["active"] is True

    # Export order_timeline.jsonl & liquidation audit diff (preserving PENDING_VERIFICATION)
    timeline_path = tmp_path / "order_timeline.jsonl"
    with worker.ledger._connect() as conn:
        intents = [dict(r) for r in conn.execute("SELECT * FROM strategy_intents ORDER BY updated_at").fetchall()]
    timeline_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in intents) + "\n", encoding="utf-8")
    assert timeline_path.is_file() and len(intents) >= 2

    worker.ledger.record_alert(
        market="BTC", symbol="BTC-USDT-SWAP", alert_type="LIQUIDATION_WARNING", severity="CRITICAL",
        title="历史强平提示样本", message="Unlinked user-reported liquidation alert",
    )
    leg_audit = build_legacy_issues_audit_report(ledger_db_path=worker.ledger.db_path, output_dir=tmp_path / "leg_audit")
    assert any(it.get("status") == "PENDING_VERIFICATION" for it in leg_audit.get("issues", leg_audit.get("items", [])))


def test_f32_worker_stopped_heartbeat_false_and_registered_scheduler_callbacks(tmp_path: Path) -> None:
    import yaml

    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "ds")
    cfg.system.reports_dir = str(tmp_path / "rep")
    cfg_file = tmp_path / "cfg.yaml"
    cfg_file.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("OKX_SIMULATED=true\n", encoding="utf-8")

    worker = QuantBackgroundWorker(config_path=cfg_file, env_path=env_file)

    # 1. Fresh RUNNING heartbeat -> healthy=True; fresh STOPPED heartbeat -> MUST return healthy=False!
    worker.write_heartbeat("RUNNING")
    hb_run = read_worker_heartbeat(worker.ledger)
    assert hb_run["healthy"] is True and hb_run["axes"]["process_running"] is True

    worker.write_heartbeat("STOPPED")
    hb_stop = read_worker_heartbeat(worker.ledger)
    assert hb_stop["healthy"] is False
    assert "WORKER_STOPPED" in hb_stop["health_reason"]
    assert hb_stop["axes"]["process_running"] is False

    # 2. Config hash mismatch -> MUST return healthy=False!
    worker.write_heartbeat("RUNNING")
    hb_mis = read_worker_heartbeat(worker.ledger, expected_config_hash="deadbeef0000")
    assert hb_mis["healthy"] is False and "CONFIG_OR_MARKETS_MISMATCH" in hb_mis["health_reason"]

    # 3. Exercise actual registered scheduler callbacks on QuantBackgroundWorker
    sched = worker.register_scheduled_jobs()
    post_close_cb = sched.get_job("a_share_post_close_sync").func

    # 3a. Missing pagination page / incomplete universe refresh -> recorded as FAILED + coalesced alert + healthy=False!
    worker.scanner.a_share_universe.refresh_and_sync = lambda **_kw: {"status": "FAILED", "reason": "PAGE_2_TIMEOUT"}  # type: ignore[method-assign]
    r_fail = post_close_cb()
    assert r_fail["status"] == "FAILED" and r_fail["orders_delta"] == 0 and r_fail["intents_delta"] == 0
    hb_after_fail = read_worker_heartbeat(worker.ledger)
    assert hb_after_fail["healthy"] is False and "a_share_post_close_sync" in hb_after_fail["failed_critical_jobs"]

    # 3b. Existing degraded pre-refresh attempt -> routes to read-only recovery backfill (0 orders, 0 intents) & clears failure!
    calls: list[str] = []
    worker.scanner.a_share_universe.refresh_and_sync = lambda **_kw: {"status": "COMPLETED"}  # type: ignore[method-assign]
    worker.scan_coordinator.expected_windows_with_status = lambda _now: ({Market.A_SHARE: ("", "2026-12-24")}, {})  # type: ignore[method-assign]
    worker.ledger.list_scan_jobs = lambda **_kw: [{"target_close_date": "2026-12-24", "status": "DEGRADED", "is_complete_coverage": False}]  # type: ignore[method-assign]
    worker.scan_coordinator.recover_on_startup = lambda **_kw: (calls.append("RECOVER") or {"status": "RECOVERED", "recovered_markets": ["A_SHARE"]})  # type: ignore[method-assign]
    r_rec = post_close_cb()
    assert r_rec["status"] == "COMPLETED" and r_rec["detail"]["branch"] == "RECOVERY_BACKFILL_ZERO_ORDER"
    assert calls == ["RECOVER"] and r_rec["orders_delta"] == 0 and r_rec["intents_delta"] == 0

    # 3c. Already COMPLETED window -> preserved without overwriting or re-running!
    calls.clear()
    worker.ledger.list_scan_jobs = lambda **_kw: [{"target_close_date": "2026-12-24", "status": "COMPLETED", "is_complete_coverage": True}]  # type: ignore[method-assign]
    r_pres = post_close_cb()
    assert r_pres["status"] == "COMPLETED" and r_pres["detail"]["branch"] == "ALREADY_COMPLETED_PRESERVED"
    assert calls == []

    # 3d. First post-close scan when no prior attempt exists -> routes to POST_CLOSE scheduled scan!
    worker.ledger.list_scan_jobs = lambda **_kw: []  # type: ignore[method-assign]
    worker.scan_coordinator.run_scan = lambda **kw: (calls.append(str(kw.get("trigger_type"))) or {"data_gaps": [], "job_ids": {"A_SHARE": "job1"}, "attempt_ids": {"A_SHARE": "att1"}})  # type: ignore[method-assign]
    r_first = post_close_cb()
    assert r_first["status"] == "COMPLETED" and r_first["detail"]["branch"] == "FIRST_POST_CLOSE_SCAN"
    assert calls == ["POST_CLOSE"]
    assert read_worker_heartbeat(worker.ledger)["healthy"] is True


def test_f33_complete_holding_cycles_pure_source_filter_and_1x_2x_divergence(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    wh = DataWarehouse(tmp_path / "ds", providers={m: _NoopProvider() for m in cfg.markets})
    # Save one legacy bar file WITHOUT bar_source (must be rejected as pure contract!) and one pure okx:swap file
    wh.save_ohlcv(Market.US_STOCK, "AAPL", _synth_breakout_bars(80, "2026-12-22", source=""), Timeframe.D1)
    wh.save_ohlcv(Market.BTC, "BTC/USDT", _synth_breakout_bars(80, "2026-12-22", source="okx:swap"), Timeframe.D1)

    pure_data, rep = load_pure_contract_vs_proxy_bars(cfg, tmp_path / "ds")
    assert "AAPL" not in pure_data[Market.US_STOCK]
    assert rep["US_STOCK"]["had_prelisting_proxy_rows_stripped"] == 1
    assert "BTC/USDT" in pure_data[Market.BTC]

    # Merge initial + 2 add-on legs into 1 complete cycle, plus 1 separate losing cycle
    def _mk_log(tid: str, mod: str, add: bool, ent: str, ext: str, qty: float, pnl: float) -> StandardTradeLog:
        return StandardTradeLog(
            trade_id=tid, symbol="BTC/USDT", asset_class="BTC", module=mod, direction="LONG",
            signal_time=ent, entry_time=ent, entry_price=100.0, initial_stop=90.0, target_price=None,
            atr_at_entry=5.0, initial_risk_pct=3.0, add_on_flag=add, add_on_price=112.0 if add else None,
            exit_time=ext, exit_price=130.0, exit_reason="TAKE_PROFIT", quantity=qty, contract_multiplier=1.0,
            fees=1.0, funding_or_borrow_cost=0.5, slippage=0.5, realized_pnl=pnl, r_multiple=2.0,
            equity_before=15000.0, equity_after=15000.0 + pnl, trend_state="LONG_ONLY", market_regime="BULL",
            rule_version="v3.2-okx-rolling",
        )

    t1 = [
        _mk_log("1", "TREND_BREAKOUT", False, "2026-03-01", "2026-03-20", 4.0, 400.0),
        _mk_log("2", "TONY_PYRAMID_ADD1", True, "2026-03-05", "2026-03-20", 2.0, 150.0),
        _mk_log("3", "TONY_PYRAMID_ADD2", True, "2026-03-10", "2026-03-20", 1.0, 50.0),
        _mk_log("4", "TREND_BREAKOUT", False, "2026-04-02", "2026-04-05", 4.0, -120.0),
    ]
    agg = aggregate_complete_holding_cycles(t1, initial_capital=15000.0)
    assert agg["leg_count"] == 4 and agg["addon_leg_count"] == 2
    assert agg["complete_cycle_count"] == 2
    assert agg["initial_legs_net_pnl"] == 280.0 and agg["addon_legs_net_pnl"] == 200.0

    # 2x cost shrinks losing trade #4 qty from 4.0 -> 3.0 (-80 vs -120) and skips another losing trade -> explains 2x > 1x!
    t2 = [
        _mk_log("1", "TREND_BREAKOUT", False, "2026-03-01", "2026-03-20", 3.9, 385.0),
        _mk_log("2", "TONY_PYRAMID_ADD1", True, "2026-03-05", "2026-03-20", 1.9, 140.0),
        _mk_log("3", "TONY_PYRAMID_ADD2", True, "2026-03-10", "2026-03-20", 0.9, 44.0),
        _mk_log("4", "TREND_BREAKOUT", False, "2026-04-02", "2026-04-05", 3.0, -80.0),
    ]
    div_df, div_sum = explain_1x_vs_2x_trade_divergence(t1, t2)
    assert div_sum["closed_net_pnl_2x"] > div_sum["closed_net_pnl_1x"]
    assert not div_df.empty
