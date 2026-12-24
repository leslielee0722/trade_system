"""Verification suite for Commodity market addition, 60-symbol US Stock expansion, and OKX SWAP-only Long/Short rules."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant_system.api.server import create_app
from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.inputs import LISTED
from quant_system.core.asset_master import (
    COMMODITY_SPECS,
    AssetMasterRegistry,
    classify_okx_inst_market,
)
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, Timeframe, is_okx_swap_market
from quant_system.data.store import DataWarehouse
from quant_system.execution.okx_adapter import (
    OKXCredentials,
    OKXExecutionAdapter,
    resolve_okx_inst_id,
)
from quant_system.execution.oms import PositionReconciler
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.market_clock import calendar_status, expected_sessions


def test_default_config_enables_commodity_and_expanded_us_stock_okx_swap_long_short() -> None:
    # F29: Verify frozen v3.0 (60 US + 8 Commodity bidirectional) AND frozen v3.1 (Commodity paused) AND active v3.2 (69 US + 7 Commodity ex-NG)
    cfg_v30 = load_config("config/v3.0_four_market_frozen.yaml")
    assert cfg_v30.markets[Market.COMMODITY].enabled is True
    assert cfg_v30.markets[Market.COMMODITY].allow_short is True
    assert set(cfg_v30.markets[Market.COMMODITY].universe.all_symbols) == {"XAU", "XAG", "XPT", "XPD", "XCU", "CL", "BZ", "NG"}
    assert len(cfg_v30.markets[Market.US_STOCK].universe.all_symbols) == 60

    cfg_v31 = load_config("config/v3.1_four_market_frozen.yaml")
    assert cfg_v31.markets[Market.COMMODITY].enabled is False
    assert cfg_v31.markets[Market.US_STOCK].allow_short is False
    assert len(cfg_v31.markets[Market.US_STOCK].universe.all_symbols) == 60

    cfg = load_config("config/default.yaml")

    assert Market.COMMODITY in cfg.markets
    cmdty = cfg.markets[Market.COMMODITY]
    # v3.2: CM01 enabled on 7 OKX swaps (ex-NG +36.4%/yr long funding drag), 55d long-only + 4:2:1 rolling
    assert cmdty.enabled is True
    assert cmdty.allow_short is False
    assert cmdty.currency == "USDT"
    assert set(cmdty.universe.all_symbols) == {"XAU", "XAG", "XPT", "XPD", "XCU", "CL", "BZ"}
    assert len(cmdty.universe.all_symbols) == 7

    us = cfg.markets[Market.US_STOCK]
    assert us.enabled is True
    # v3.2: US 69 strictly non-leveraged liquid OKX *-USDT-SWAP contracts, long-only + 4:2:1 rolling
    assert us.allow_short is False
    assert us.currency == "USDT"
    assert len(us.universe.all_symbols) == 69
    assert {"SPY", "QQQ", "SOXX", "NVDA", "AAPL", "MSFT", "TSLA", "AVGO", "PLTR", "COIN"}.issubset(
        set(us.universe.all_symbols)
    )

    btc = cfg.markets[Market.BTC]
    assert btc.enabled is True
    assert btc.allow_short is True
    assert btc.currency == "USDT"

    cn = cfg.markets[Market.A_SHARE]
    assert cn.enabled is True
    assert cn.allow_short is False
    assert cn.currency == "CNY"

    # Frozen historical release hash must remain bit-exact
    frozen = load_config("config/v2.8_frozen.yaml")
    assert frozen.config_hash() == "fb03ac7a636e"


def test_okx_cutoffs_and_asset_master_swap_only_mappings() -> None:
    cfg = load_config("config/default.yaml")
    reg = AssetMasterRegistry(cfg)

    for sym in cfg.markets[Market.COMMODITY].universe.all_symbols:
        assert sym in COMMODITY_SPECS
        assert sym in LISTED["okx"]
        assert sym in LISTED["demo"]
        spec = reg.get_by_symbol(Market.COMMODITY, sym)
        assert spec is not None
        assert spec.okx_swap_id == f"{sym}-USDT-SWAP"
        assert spec.okx_spot_id is None
        assert classify_okx_inst_market(f"{sym}-USDT-SWAP", cfg) == (Market.COMMODITY, sym)
        assert resolve_okx_inst_id(Market.COMMODITY, sym, "SWAP") == f"{sym}-USDT-SWAP"

    for sym in cfg.markets[Market.US_STOCK].universe.all_symbols:
        assert sym in LISTED["okx"]
        assert sym in LISTED["demo"]
        spec = reg.get_by_symbol(Market.US_STOCK, sym)
        assert spec is not None
        assert spec.okx_swap_id == f"{sym}-USDT-SWAP"
        assert spec.okx_spot_id is None
        assert classify_okx_inst_market(f"{sym}-USDT-SWAP", cfg) == (Market.US_STOCK, sym)
        assert resolve_okx_inst_id(Market.US_STOCK, sym, "SWAP") == f"{sym}-USDT-SWAP"

    btc_spec = reg.get_by_symbol(Market.BTC, "BTC/USDT")
    assert btc_spec is not None
    assert btc_spec.okx_swap_id == "BTC-USDT-SWAP"
    assert btc_spec.okx_spot_id is None
    assert classify_okx_inst_market("BTC-USDT-SWAP", cfg) == (Market.BTC, "BTC/USDT")

    # Reject SPOT across all three OKX markets and reject A_SHARE on OKX
    for m, s in [
        (Market.COMMODITY, "XAU"),
        (Market.US_STOCK, "NVDA"),
        (Market.BTC, "BTC/USDT"),
    ]:
        assert is_okx_swap_market(m) is True
        with pytest.raises(ValueError, match="SWAP"):
            resolve_okx_inst_id(m, s, "SPOT")

    assert is_okx_swap_market(Market.A_SHARE) is False
    with pytest.raises(ValueError):
        resolve_okx_inst_id(Market.A_SHARE, "600519.SH", "SWAP")

    # Commodity 1Dutc perpetual swaps trade 24x7 on OKX (including weekends)
    cal = calendar_status(Market.COMMODITY, pd.Timestamp("2026-12-20T12:00:00Z"))
    assert cal["covered"] is True
    assert cal["sources"] == ["24x7-UTC"]
    exp = expected_sessions(Market.COMMODITY, "2026-12-19", "2026-12-20", pd.Timestamp("2026-12-21T02:00:00Z"))
    assert len(exp["sessions"]) == 2


def test_okx_adapter_enforces_swap_only_and_supports_long_short(monkeypatch: pytest.MonkeyPatch) -> None:
    creds = OKXCredentials(
        api_key="demo-key-1234",
        api_secret="demo-secret-5678",
        passphrase="demo-pass",
        simulated=True,
        td_mode="cross",
        max_leverage=15.0,
    )
    adapter = OKXExecutionAdapter(creds)

    # Spot inst_id must be rejected before any network call
    for bad_inst in ["BTC-USDT", "XAU-USDT", "NVDA-USDT", "XNVDA-USDT"]:
        with pytest.raises(ValueError, match="SWAP"):
            adapter.place_confirmed_order(
                inst_id=bad_inst,
                direction=Direction.LONG,
                size=1.0,
                stop_loss_price=90.0,
                leverage=2.0,
            )

    submitted_payloads: list[dict[str, Any]] = []

    def fake_request(
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body_obj: dict[str, Any] | None = None,
        auth: bool = False,
    ) -> dict[str, Any]:
        if path == "/api/v5/public/instruments":
            inst_id = (params or {}).get("instId", "XAU-USDT-SWAP")
            return {
                "code": "0",
                "data": [
                    {
                        "instId": inst_id,
                        "instType": "SWAP",
                        "state": "live",
                        "tickSz": "0.1",
                        "lotSz": "1",
                        "minSz": "1",
                        "ctVal": "0.001",
                        "lever": "20",
                    }
                ],
            }
        if path == "/api/v5/account/config":
            return {"code": "0", "data": [{"posMode": "net_mode"}]}
        if path == "/api/v5/market/ticker":
            return {"code": "0", "data": [{"last": "2600.0"}]}
        if path == "/api/v5/account/set-leverage":
            return {"code": "0", "data": [{"lever": "3"}]}
        if path == "/api/v5/trade/order" and method == "POST":
            assert body_obj is not None
            submitted_payloads.append(body_obj)
            return {"code": "0", "data": [{"ordId": f"ord-{len(submitted_payloads)}", "sCode": "0", "sMsg": ""}]}
        if path == "/api/v5/trade/order" and method == "GET":
            return {
                "code": "0",
                "data": [
                    {
                        "state": "filled",
                        "accFillSz": "10",
                        "avgPx": "2600.0",
                        "fee": "-0.13",
                    }
                ],
            }
        raise AssertionError(f"Unexpected path {method} {path}")

    monkeypatch.setattr(adapter, "_request", fake_request)

    for inst_id in ["XAU-USDT-SWAP", "NVDA-USDT-SWAP", "BTC-USDT-SWAP"]:
        ack_long = adapter.place_confirmed_order(
            inst_id=inst_id,
            direction=Direction.LONG,
            size=10.0,
            stop_loss_price=2500.0,
            leverage=3.0,
        )
        assert ack_long.status in {"SUBMITTED", "FILLED"}
        assert submitted_payloads[-1]["instId"] == inst_id
        assert submitted_payloads[-1]["side"] == "buy"

        ack_short = adapter.place_confirmed_order(
            inst_id=inst_id,
            direction=Direction.SHORT,
            size=10.0,
            stop_loss_price=2700.0,
            leverage=3.0,
        )
        assert ack_short.status in {"SUBMITTED", "FILLED"}
        assert submitted_payloads[-1]["instId"] == inst_id
        assert submitted_payloads[-1]["side"] == "sell"


def test_api_order_preview_and_reconciler_support_commodity_and_us_swap_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml

    for key in ("DASHBOARD_USER", "DASHBOARD_PASSWORD", "REQUIRE_DASHBOARD_AUTH"):
        monkeypatch.delenv(key, raising=False)

    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    env_path = tmp_path / ".env"
    env_path.write_text("OKX_SIMULATED=true\n", encoding="utf-8")

    app = create_app(config_path=cfg_path, enable_scheduler=False, env_path=env_path)
    client = TestClient(app)

    # Reject SPOT preview requests across COMMODITY, US_STOCK, and BTC with HTTP 422
    for m_val, sym, bad_inst in [
        ("COMMODITY", "XAU", "XAU-USDT"),
        ("US_STOCK", "NVDA", "NVDA-USDT"),
        ("BTC", "BTC/USDT", "BTC-USDT"),
    ]:
        r_spot = client.post(
            "/api/okx/order-preview",
            json={
                "market": m_val,
                "symbol": sym,
                "inst_id": bad_inst,
                "inst_type": "SPOT",
                "direction": "LONG",
                "desired_contracts": 1.0,
                "stop_loss_price": 100.0,
                "leverage": 2.0,
            },
        )
        assert r_spot.status_code == 422

    # PositionReconciler must reconcile BTC + US_STOCK + COMMODITY positions while ignoring A_SHARE
    cfg_rec = cfg.model_copy(deep=True)
    cfg_rec.markets[Market.COMMODITY].enabled = True
    cfg_rec.markets[Market.COMMODITY].allow_short = True
    cfg_rec.markets[Market.US_STOCK].allow_short = True
    ledger = PortfolioLedger(tmp_path / "rec.db", cfg_rec)
    for m, sym, d, entry, stop in [
        (Market.COMMODITY, "XAU", Direction.SHORT, 2650.0, 2710.0),
        (Market.US_STOCK, "NVDA", Direction.SHORT, 140.0, 148.0),
        (Market.A_SHARE, "600519.SH", Direction.LONG, 1500.0, 1420.0),
    ]:
        ledger.open_manual_position(
            market=m,
            symbol=sym,
            direction=d,
            entry_price=entry,
            quantity=1.0,
            stop_price=stop,
            leverage=2.0 if m != Market.A_SHARE else 1.0,
        )

    class StubOKXAdapter:
        creds = OKXCredentials("k1234567", "s1234567", "p1234567", simulated=True)

        def get_open_positions(self) -> list[dict[str, Any]]:
            return [
                {
                    "inst_id": "XAU-USDT-SWAP",
                    "direction": "SHORT",
                    "quantity": 1000.0,
                    "avg_price": 2650.0,
                    "mark_price": 2630.0,
                    "leverage": 2.0,
                },
                {
                    "inst_id": "NVDA-USDT-SWAP",
                    "direction": "SHORT",
                    "quantity": 1.0,
                    "avg_price": 140.0,
                    "mark_price": 138.0,
                    "leverage": 2.0,
                },
            ]

        def get_instrument_spec(self, inst_id: str) -> dict[str, Any]:
            if inst_id == "XAU-USDT-SWAP":
                return {"ct_val": 0.001, "lot_sz": 1.0, "min_sz": 1.0, "tick_sz": 0.1}
            return {"ct_val": 1.0, "lot_sz": 0.01, "min_sz": 0.01, "tick_sz": 0.01}

        def get_pending_algo_orders(self) -> list[dict[str, Any]]:
            return [
                {
                    "instId": "XAU-USDT-SWAP",
                    "algoId": "sl-xau",
                    "side": "buy",
                    "sz": "1000",
                    "reduceOnly": True,
                    "state": "live",
                    "ordType": "conditional",
                    "slTriggerPx": "2710.0",
                },
                {
                    "instId": "NVDA-USDT-SWAP",
                    "algoId": "sl-nvda",
                    "side": "buy",
                    "sz": "1",
                    "reduceOnly": True,
                    "state": "live",
                    "ordType": "conditional",
                    "slTriggerPx": "148.0",
                },
            ]

    rec = PositionReconciler(cfg, ledger, StubOKXAdapter())  # type: ignore[arg-type]
    res = rec.reconcile(push_wechat=False)
    assert res["status"] == "MATCHED"
    assert res["matched_count"] == 2


def test_backtester_executes_both_long_and_short_on_commodity_and_us_stock(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data")
    cfg.markets[Market.A_SHARE].enabled = False
    cfg.markets[Market.BTC].enabled = False
    cfg.markets[Market.COMMODITY].enabled = True
    cfg.markets[Market.COMMODITY].allow_short = True
    cfg.framework.market_breakout_lookback["COMMODITY"] = 20
    cfg.markets[Market.US_STOCK].enabled = True
    cfg.markets[Market.US_STOCK].allow_short = True
    cfg.markets[Market.COMMODITY].universe.etfs = []
    cfg.markets[Market.COMMODITY].universe.watchlist = ["XAU"]
    cfg.markets[Market.COMMODITY].benchmark = "XAU"
    cfg.markets[Market.US_STOCK].universe.etfs = []
    cfg.markets[Market.US_STOCK].universe.watchlist = ["NVDA"]
    cfg.markets[Market.US_STOCK].benchmark = "NVDA"

    idx = pd.date_range("2025-01-01", periods=300, freq="D")
    # Phase 1 (0..139): smooth uptrend above MA60 with flat 20-bar consolidation then breakout + rally
    p1_base = np.linspace(100.0, 150.0, 95)
    p1_box = np.full(22, 150.5)
    p1_rally = np.linspace(154.0, 195.0, 23)
    # Phase 2 (140..299): smooth downtrend below MA60 with flat 20-bar consolidation, breakdown + drop, then bounce to close SHORT
    p2_drop = np.linspace(190.0, 115.0, 95)
    p2_box = np.full(22, 114.5)
    p2_plunge = np.linspace(111.0, 78.0, 23)
    p2_bounce = np.linspace(80.0, 112.0, 20)
    close = np.concatenate([p1_base, p1_box, p1_rally, p2_drop, p2_box, p2_plunge, p2_bounce])
    vol = np.full(len(idx), 50_000.0)
    # Volume expansion on breakout & breakdown bars for US_STOCK volume confirmation
    vol[117:122] = 120_000.0
    vol[257:262] = 120_000.0
    open_px = np.r_[close[0], close[:-1]]
    df = pd.DataFrame(
        {
            "open": open_px,
            "high": np.maximum(open_px, close) * 1.006,
            "low": np.minimum(open_px, close) * 0.994,
            "close": close,
            "volume": vol,
        },
        index=idx,
    )

    bt = FrameworkPortfolioBacktester(cfg)
    res = bt.run(
        daily_data={
            Market.COMMODITY: {"XAU": df},
            Market.US_STOCK: {"NVDA": df},
        }
    )
    dirs_by_market: dict[str, set[str]] = {}
    for t in res.trades:
        dirs_by_market.setdefault(str(t.asset_class), set()).add(str(t.direction))

    assert dirs_by_market.get("COMMODITY") == {"LONG", "SHORT"}
    assert dirs_by_market.get("US_STOCK") == {"LONG", "SHORT"}
    assert all(t.funding_or_borrow_cost > 0 for t in res.trades if t.bars_held >= 1)
    group_map = {g["group"]: g["trades"] for g in res.grouped_stats}
    for bucket in (
        "美股合约 · 多头 (US LONG)",
        "美股合约 · 空头 (US SHORT)",
        "大宗商品合约 · 多头 (1D LONG)",
        "大宗商品合约 · 空头 (1D SHORT)",
    ):
        assert group_map.get(bucket, 0) >= 1
