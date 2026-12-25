"""Tests for OKX v5 adapter: HMAC signing, demo trading header, symbol resolution, 5x cap, and .env secrets."""

from __future__ import annotations

from pathlib import Path

import pytest
import pandas as pd

from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market
from quant_system.data.store import DataWarehouse
from quant_system.execution.base import OrderAck
from quant_system.execution.okx_adapter import (
    EnvSecretStore,
    OKXCredentials,
    OKXExecutionAdapter,
    resolve_okx_inst_id,
)
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scanner import LiveSignalScanner


def test_okx_signature_and_demo_headers() -> None:
    creds = OKXCredentials(
        api_key="test-key-12345678",
        api_secret="super-secret",
        passphrase="my-passphrase",
        simulated=True,
        proxy_url="http://127.0.0.1:7890",
    )
    adapter = OKXExecutionAdapter(creds)
    sig = adapter.build_signature("super-secret", "2026-12-17T08:00:00.000Z", "GET", "/api/v5/account/balance", "")
    assert isinstance(sig, str) and len(sig) > 20

    headers = adapter._headers("GET", "/api/v5/account/balance", auth=True)
    assert headers["x-simulated-trading"] == "1"
    assert headers["OK-ACCESS-KEY"] == "test-key-12345678"
    assert headers["OK-ACCESS-PASSPHRASE"] == "my-passphrase"
    assert adapter._proxies() == {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}


def test_okx_symbol_resolution_btc_commodity_and_us_stocks_swap_only() -> None:
    avail = {"BTC-USDT-SWAP", "XAU-USDT-SWAP", "CL-USDT-SWAP", "NVDA-USDT-SWAP", "XAAPL-USDT-SWAP"}
    assert resolve_okx_inst_id(Market.BTC, "BTC/USDT", "SWAP", avail) == "BTC-USDT-SWAP"
    assert resolve_okx_inst_id(Market.COMMODITY, "XAU", "SWAP", avail) == "XAU-USDT-SWAP"
    assert resolve_okx_inst_id(Market.COMMODITY, "CL", "SWAP", avail) == "CL-USDT-SWAP"
    assert resolve_okx_inst_id(Market.US_STOCK, "NVDA", "SWAP", avail) == "NVDA-USDT-SWAP"
    assert resolve_okx_inst_id(Market.US_STOCK, "AAPL", "SWAP", avail) == "XAAPL-USDT-SWAP"
    for m, sym in [(Market.BTC, "BTC/USDT"), (Market.COMMODITY, "XAU"), (Market.US_STOCK, "NVDA")]:
        with pytest.raises(ValueError, match="SWAP"):
            resolve_okx_inst_id(m, sym, "SPOT", avail)


def test_okx_enforces_15x_leverage_ceiling_and_mandatory_stop() -> None:
    creds = OKXCredentials(api_key="k", api_secret="s", passphrase="p", simulated=True)
    adapter = OKXExecutionAdapter(creds)

    with pytest.raises(ValueError, match="超过硬上限"):
        adapter.place_confirmed_order("BTC-USDT-SWAP", Direction.LONG, 0.1, stop_loss_price=75000.0, leverage=16.0)

    with pytest.raises(ValueError, match="止损价必须为正数"):
        adapter.place_confirmed_order("BTC-USDT-SWAP", Direction.LONG, 0.1, stop_loss_price=0.0, leverage=2.0)


def test_env_secret_store_roundtrip_and_masking(tmp_path: Path) -> None:
    store = EnvSecretStore(tmp_path / ".env")
    saved = store.save_okx(
        {
            "api_key": "abcd1234efgh5678",
            "api_secret": "sec_val",
            "passphrase": "pass_val",
            "simulated": True,
            "proxy_url": "http://127.0.0.1:7890",
            "td_mode": "isolated",
        }
    )
    assert saved.is_configured
    assert saved.simulated is True
    assert saved.td_mode == "isolated"
    masked = saved.masked_summary()
    assert masked["api_key_masked"] == "abcd****5678"
    assert "sec_val" not in str(masked)

    # Updating proxy without re-entering secrets preserves existing secrets!
    saved2 = store.save_okx({"api_key": "", "api_secret": "", "passphrase": "", "proxy_url": "http://127.0.0.1:7897"})
    assert saved2.api_key == "abcd1234efgh5678"
    assert saved2.api_secret == "sec_val"
    assert saved2.proxy_url == "http://127.0.0.1:7897"


class _FakeOKXAdapter(OKXExecutionAdapter):
    def __init__(self, creds: OKXCredentials) -> None:
        super().__init__(creds)
        self.placed_orders: list[dict] = []

    def get_account_balance(self) -> dict:
        return {"simulated": self.creds.simulated, "total_eq_usd": 20000.0, "details": []}

    def get_open_positions(self) -> list[dict]:
        return []

    def discover_instruments(self, watchlist: list[str] | None = None) -> dict:
        return {
            "spot_count": 2,
            "swap_count": 2,
            "mapped_watchlist": [
                {"symbol": "BTC/USDT", "market": "BTC", "swap_inst_id": "BTC-USDT-SWAP", "spot_inst_id": "BTC-USDT", "tradable_on_okx": True},
                {"symbol": "NVDA", "market": "US_STOCK", "swap_inst_id": "NVDA-USDT-SWAP", "spot_inst_id": "XNVDA-USDT", "tradable_on_okx": True},
            ],
        }

    def place_confirmed_order(self, **kwargs) -> OrderAck:
        self.placed_orders.append(kwargs)
        return OrderAck(order_id=f"DEMO-{len(self.placed_orders)}", status="SUBMITTED", message="ok")

    def get_order_detail(self, inst_id: str, ord_id: str | None = None, cl_ord_id: str | None = None) -> dict:
        last = self.placed_orders[-1] if self.placed_orders else {}
        return {
            "order_id": ord_id or "DEMO-1",
            "cl_ord_id": cl_ord_id or "",
            "state": "filled",
            "avg_px": 50000.0,
            "acc_fill_sz": float(last.get("size", 1.0)),
            "fee": 0.45,
        }

    def get_instrument_spec(self, inst_id: str) -> dict[str, float]:
        if inst_id == "BTC-USDT-SWAP":
            return {"ct_val": 0.01, "lot_sz": 0.01, "min_sz": 0.01}
        return {"ct_val": 1.0, "lot_sz": 0.01, "min_sz": 0.01}

    def get_ticker_price(self, inst_id: str) -> float | None:
        return 50000.0

    def get_pending_algo_orders(self, inst_id: str | None = None, ord_type: str = "conditional") -> list[dict]:
        return [
            {
                "instId": o["inst_id"],
                "algoId": f"SL-{idx + 1}",
                "sz": str(o["size"]),
                "side": "sell" if o["direction"].value == "LONG" else "buy",
                "posSide": "long" if o["direction"].value == "LONG" else "short",
                "tdMode": self.creds.td_mode,
                "state": "live",
                "ordType": "conditional",
                "reduceOnly": True,
                "slTriggerPx": str(o["stop_loss_price"]),
            }
            for idx, o in enumerate(self.placed_orders)
            if inst_id is None or o["inst_id"] == inst_id
        ]


def test_okx_demo_auto_trader_blocks_live_and_deduplicates_demo(tmp_path: Path) -> None:
    cfg = load_config()
    wh = DataWarehouse(tmp_path / "data")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    scanner = LiveSignalScanner(cfg, wh, ledger)

    fake_scan = {
        "persisted_jobs": {"BTC": {
            "market": "BTC", "status": "COMPLETED", "is_complete_coverage": True,
            "recovery_only": False, "config_hash": cfg.config_hash(),
            "rule_version": cfg.framework.rule_version,
        }},
        "entry_signals": [
            {
                "market": "BTC",
                "symbol": "BTC/USDT",
                "signal_date": str((pd.Timestamp.now(tz="UTC").normalize()-pd.Timedelta(days=1)).date()),
                "direction": "LONG",
                "strategy": "TREND_BREAKOUT",
                "conviction_tier": "HIGH",
                "conviction_score": 82.0,
                "entry_price": 50000.0,
                "stop_price": 48000.0,
                "target_price": 62000.0,
                "suggested_leverage": 2.0,
                "approved": True,
                "reason": "KAMA trend long",
            }
        ]
    }

    # 1. LIVE MODE HARD LOCK -> MUST refuse to execute!
    live_adapter = _FakeOKXAdapter(OKXCredentials("k", "s", "p", simulated=False))
    live_trader = OKXDemoAutoTrader(cfg, wh, ledger, scanner, live_adapter)
    res_live = live_trader.run_cycle(scan_result=fake_scan, push_webhooks=False)
    assert res_live["status"] == "BLOCKED_LIVE_MODE"
    assert len(live_adapter.placed_orders) == 0

    # 2. DEMO EXECUTION -> sends 1 order with mandatory stop-loss, mirrors to local ledger, and 2nd run deduplicates!
    demo_adapter = _FakeOKXAdapter(OKXCredentials("k", "s", "p", simulated=True))
    demo_trader = OKXDemoAutoTrader(cfg, wh, ledger, scanner, demo_adapter)
    res_exec1 = demo_trader.run_cycle(scan_result=fake_scan, push_webhooks=False)
    assert res_exec1["status"] == "EXECUTED_OK"
    assert res_exec1["orders_sent"] == 1
    assert len(demo_adapter.placed_orders) == 1
    assert demo_adapter.placed_orders[0]["stop_loss_price"] == 48000.0
    # Verify mirrored directly into local SQLite positions ledger
    open_pos = ledger.list_positions(status="OPEN")
    assert len(open_pos) == 1
    assert open_pos[0]["symbol"] == "BTC/USDT"

    # Contract face-value conversion check (e.g. BTC ctVal=0.01, AAPL ctVal=100)
    assert OKXExecutionAdapter.convert_base_qty_to_okx_sz(0.10, ct_val=0.01, lot_sz=0.01, min_sz=0.01) == 10.0
    assert OKXExecutionAdapter.convert_base_qty_to_okx_sz(50.0, ct_val=100.0, lot_sz=1.0, min_sz=1.0) == 0.0

    res_exec2 = demo_trader.run_cycle(scan_result=fake_scan, push_webhooks=False)
    assert res_exec2["orders_sent"] == 0
    assert len(demo_adapter.placed_orders) == 1


def test_okx_auto_config_supports_15x_leverage_ceiling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient
    from quant_system.api.server import create_app

    for key in ("DASHBOARD_PASSWORD", "DASHBOARD_USER", "OKX_API_KEY", "OKX_API_SECRET", "OKX_PASSPHRASE"):
        monkeypatch.delenv(key, raising=False)

    app = create_app(enable_scheduler=False, env_path=tmp_path / ".env")
    client = TestClient(app)

    assert client.put("/api/okx/auto", json={"enabled": True}).status_code == 409
    res = client.put(
        "/api/okx/auto",
        json={
            "enabled": False,
            "min_tier": "MEDIUM",
            "max_positions": 4,
            "max_daily_orders": 4,
            "max_leverage": 15.0,
            "risk_per_trade_pct": 0.0045,
            "auto_pyramiding": True,
            "allowed_markets": ["BTC", "US_STOCK"],
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["config"]["max_leverage"] == 15.0
    assert body["config"]["risk_per_trade_pct"] == 0.0045

    res_too_high = client.put(
        "/api/okx/auto",
        json={
            "enabled": True,
            "max_leverage": 16.0,
            "risk_per_trade_pct": 0.0045,
        },
    )
    assert res_too_high.status_code == 422


def test_okx_long_short_mode_pos_side_and_tick_sz_precision(monkeypatch: pytest.MonkeyPatch) -> None:
    creds = OKXCredentials(api_key="k", api_secret="s", passphrase="p", simulated=True, td_mode="cross")
    adapter = OKXExecutionAdapter(creds)
    captured: list[tuple[str, str, dict | None]] = []

    def fake_request(method: str, path: str, params=None, body_obj=None, auth=False):
        captured.append((method, path, body_obj))
        if path == "/api/v5/public/instruments":
            return {"code": "0", "data": [{"ctVal": "0.01", "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.01", "lever": "5"}]}
        if path == "/api/v5/account/config":
            return {"code": "0", "data": [{"posMode": "long_short_mode"}]}
        if path == "/api/v5/market/ticker":
            return {"code": "0", "data": [{"last": "43875.6"}]}
        if path == "/api/v5/account/set-leverage":
            return {"code": "0", "data": [{"lever": body_obj["lever"]}]}
        if path == "/api/v5/trade/order":
            return {"code": "0", "data": [{"ordId": "ORD-999", "sCode": "0", "sMsg": ""}]}
        return {"code": "0", "data": []}

    monkeypatch.setattr(adapter, "_request", fake_request)

    ack = adapter.place_confirmed_order(
        inst_id="BTC-USDT-SWAP",
        direction=Direction.SHORT,
        size=0.653,
        stop_loss_price=46692.658,
        take_profit_price=40123.456,
        leverage=15.0,
        order_type="market",
        cl_ord_id="QSO123456",
    )
    assert ack.order_id == "ORD-999"

    lev_call = [b for _, p, b in captured if p == "/api/v5/account/set-leverage"][0]
    assert lev_call["lever"] == "5"  # clamped to instrument max lever 5x
    assert "posSide" not in lev_call  # cross mode must omit posSide

    ord_call = [b for _, p, b in captured if p == "/api/v5/trade/order"][0]
    assert ord_call["posSide"] == "short"
    assert ord_call["side"] == "sell"
    assert ord_call["sz"] == "0.65"
    assert ord_call["attachAlgoOrds"][0]["slTriggerPx"] == "46692.66"
    assert ord_call["attachAlgoOrds"][0]["tpTriggerPx"] == "40123.46"


def test_oms_retry_after_rejected_issues_fresh_cl_ord_id(tmp_path: Path) -> None:
    from quant_system.execution.oms import OrderManagementSystem

    cfg = load_config()
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)

    from quant_system.execution.okx_adapter import OrderRejected

    class _FlakyAdapter(_FakeOKXAdapter):
        def __init__(self, creds: OKXCredentials) -> None:
            super().__init__(creds)
            self.calls = 0

        def get_order_detail(self, *args, **kwargs):
            return {**super().get_order_detail(*args, **kwargs), "avg_px": 44000.0}

        def place_confirmed_order(self, **kwargs) -> OrderAck:
            self.calls += 1
            if self.calls == 1:
                raise OrderRejected("OKX API error (1): All operations failed | [51000] Parameter posSide error")
            return super().place_confirmed_order(**kwargs)

    ad = _FlakyAdapter(OKXCredentials("k", "s", "p", simulated=True))
    oms = OrderManagementSystem(cfg, ledger, ad)

    with pytest.raises(RuntimeError, match="51000"):
        oms.submit_okx_order(
            market=Market.BTC,
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            direction=Direction.SHORT,
            size=0.65,
            stop_loss_price=46692.66,
            leverage=1.0,
            ref_price=44000.0,
            ct_val=0.01, idempotency_nonce="SAME-NONCE",
        )

    # Second attempt with same nonce must succeed with a fresh clOrdId (no UNIQUE collision)
    res2 = oms.submit_okx_order(
        market=Market.BTC,
        symbol="BTC/USDT",
        inst_id="BTC-USDT-SWAP",
        direction=Direction.SHORT,
        size=0.65,
        stop_loss_price=46692.66,
        leverage=1.0,
        ref_price=44000.0,
        ct_val=0.01, idempotency_nonce="SAME-NONCE",
    )
    assert res2["status"] == "FILLED"


def test_okx_replace_position_stop_loss_cancels_old_and_sets_unified_sl(monkeypatch: pytest.MonkeyPatch) -> None:
    creds = OKXCredentials(api_key="k", api_secret="s", passphrase="p", simulated=True, td_mode="cross")
    adapter = OKXExecutionAdapter(creds)
    calls: list[tuple[str, str, object]] = []

    def fake_request(method: str, path: str, params=None, body_obj=None, auth=False):
        calls.append((method, path, body_obj))
        if path == "/api/v5/account/positions":
            return {"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "pos": "1.5", "posSide": "long", "mgnMode": "cross"}]}
        if path == "/api/v5/account/config":
            return {"code": "0", "data": [{"posMode": "long_short_mode"}]}
        if path == "/api/v5/public/instruments":
            return {"code": "0", "data": [{"ctVal": "0.01", "lotSz": "0.01", "minSz": "0.01", "tickSz": "0.01", "lever": "100"}]}
        if path == "/api/v5/trade/orders-algo-pending":
            if params and params.get("ordType") == "conditional":
                rows = []
                if not any(p.endswith("cancel-algos") for _, p, _ in calls):
                    rows.append({"algoId": "OLD-ALGO-1", "posSide": "long", "side": "sell",
                                 "instId": "BTC-USDT-SWAP", "tdMode": "cross", "slTriggerPx": "44000",
                                 "algoClOrdId": "QSL123"})
                for _, route, obj in calls:
                    if route.endswith("order-algo"):
                        rows.append({**obj, "algoId": "NEW-ALGO-2", "state": "live"})
                return {"code": "0", "data": rows}
            return {"code": "0", "data": []}
        if path == "/api/v5/trade/cancel-algos":
            return {"code": "0", "data": [{"algoId": "OLD-ALGO-1", "sCode": "0"}]}
        if path == "/api/v5/trade/order-algo":
            return {"code": "0", "data": [{"algoId": "NEW-ALGO-2", "sCode": "0"}]}
        return {"code": "0", "data": []}

    monkeypatch.setattr(adapter, "_request", fake_request)

    res = adapter.replace_position_stop_loss(
        inst_id="BTC-USDT-SWAP",
        direction=Direction.LONG,
        total_size=1.50,
        new_stop_loss_price=45123.456,
    )
    assert res["algo_id"] == "NEW-ALGO-2"
    assert res["canceled_algos"] == ["OLD-ALGO-1"]
    assert res["stop_loss_price"] == "45123.46"
    assert res["total_size"] == "1.5"

    algo_req = [b for _, p, b in calls if p == "/api/v5/trade/order-algo"][0]
    assert algo_req["side"] == "sell"
    assert algo_req["posSide"] == "long"
    assert algo_req["reduceOnly"] is True
    assert algo_req["slTriggerPx"] == "45123.46"


def test_v25_15x_leverage_ceiling_across_config_and_pre_trade_gate(tmp_path) -> None:
    from quant_system.core.config import load_config
    from quant_system.core.models import Market
    from quant_system.live.ledger import PortfolioLedger
    from quant_system.risk.pre_trade import PreTradeRiskGate

    cfg = load_config("config/v2.8_frozen.yaml")
    assert cfg.markets[Market.BTC].max_leverage == 15.0
    assert cfg.markets[Market.US_STOCK].max_leverage == 15.0
    assert cfg.markets[Market.A_SHARE].max_leverage == 1.0

    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    gate = PreTradeRiskGate(cfg, ledger)

    # BTC & US Stock allow up to 15x; 16x is rejected
    ok_btc = gate.check_order(
        market=Market.BTC, inst_id="BTC-USDT-SWAP", symbol="BTC/USDT", direction=Direction.LONG,
        size=0.01, leverage=15.0, stop_loss_price=76000.0, ref_price=80000.0,
    )
    assert ok_btc.passed, ok_btc.reason

    ok_us = gate.check_order(
        market=Market.US_STOCK, inst_id="NVDA-USDT-SWAP", symbol="NVDA", direction=Direction.LONG,
        size=1.0, leverage=15.0, stop_loss_price=110.0, ref_price=120.0,
    )
    assert ok_us.passed, ok_us.reason

    bad_btc = gate.check_order(
        market=Market.BTC, inst_id="BTC-USDT-SWAP", symbol="BTC/USDT", direction=Direction.LONG,
        size=0.01, leverage=16.0, stop_loss_price=76000.0, ref_price=80000.0,
    )
    assert not bad_btc.passed

    bad_cn = gate.check_order(
        market=Market.A_SHARE, inst_id="510300.SH", symbol="510300.SH", direction=Direction.LONG,
        size=100.0, leverage=2.0, stop_loss_price=3.8, ref_price=4.0,
    )
    assert not bad_cn.passed

    creds = OKXCredentials(api_key="k", api_secret="s", passphrase="p", simulated=True)
    assert creds.max_leverage == 15.0
    adapter = OKXExecutionAdapter(creds)
    with pytest.raises(ValueError, match="15.0x"):
        adapter.set_leverage("BTC-USDT-SWAP", 16.0)





