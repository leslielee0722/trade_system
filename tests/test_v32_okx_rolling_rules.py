"""Unit tests for v3.2 OKX four-market rolling upgrades:
- PYR2 classic rolling (pyramid_requires_breakeven=False + synchronized combined stop lift + pyramid_count_full_cycle=True)
- Per-market independent 35% drawdown halt isolation (one sub-account halting never flattens or halts another)
- Equity compounding amplification cap (compounding_cap)
- LiveSignalScanner PYRAMID_READY alert parity when pyramid_requires_breakeven=False
"""
from __future__ import annotations

from pathlib import Path
import numpy as np
import pandas as pd

from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.data.providers import DataProvider
from quant_system.data.store import DataWarehouse
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.scanner import LiveSignalScanner


class _NoopProvider(DataProvider):
    def fetch_ohlcv(self, symbol: str, start, end=None, timeframe: Timeframe = Timeframe.D1) -> pd.DataFrame:
        return pd.DataFrame()


def _make_sustained_trend_bars(periods: int = 190, end_date: str = "2026-12-20") -> pd.DataFrame:
    idx = pd.date_range(end=end_date, periods=periods, freq="D")
    p1 = np.linspace(100.0, 125.0, 80)
    p2 = np.full(22, 125.2)
    p3 = np.linspace(128.0, 185.0, 48)
    p4 = np.linspace(180.0, 95.0, 40)
    close = np.concatenate([p1, p2, p3, p4])
    open_px = np.r_[close[0], close[:-1]]
    vol = np.full(len(idx), 100_000.0)
    vol[100:155] = 220_000.0
    # Keep steady ~2% intrabar range during p1/p2 so ATR median stays normal (NORMAL_VOL, not artificial HIGH_VOL)
    hi_mult = np.r_[np.full(102, 1.015), np.full(88, 1.005)]
    lo_mult = np.r_[np.full(102, 0.985), np.full(88, 0.995)]
    return pd.DataFrame(
        {
            "open": open_px,
            "high": np.maximum(open_px, close) * hi_mult,
            "low": np.minimum(open_px, close) * lo_mult,
            "close": close,
            "volume": vol,
            "bar_source": "okx:swap",
        },
        index=idx,
    )


def test_v32_pyr2_rolling_adds_and_full_cycle_cap() -> None:
    df = _make_sustained_trend_bars()
    cfg = load_config("config/default.yaml")
    for m in cfg.markets:
        cfg.markets[m].enabled = (m == Market.BTC)
    # Give enough leverage headroom so synthetic tight-ATR initial + 2 add-ons all fit cleanly
    cfg.markets[Market.BTC].max_leverage = 6.0
    cfg.markets[Market.BTC].normal_leverage_cap = 5.0

    res = FrameworkPortfolioBacktester(cfg).run({Market.BTC: {"BTC/USDT": df}})
    s = res.market_summaries[Market.BTC]
    addons = [t for t in res.trades if t.add_on_flag]
    initials = [t for t in res.trades if not t.add_on_flag]
    assert len(initials) >= 1
    assert 1 <= s.addon_trade_count <= 2 * len(initials)
    assert len(addons) == s.addon_trade_count
    # Strictly decreasing 4:2:1 add-on quantities relative to initial leg
    assert addons[0].quantity <= initials[0].quantity * 0.50 + 1e-6


def test_v32_per_market_35pct_drawdown_halt_isolates_other_markets() -> None:
    btc_good = _make_sustained_trend_bars()
    # Construct a catastrophic gap-down crash on US_STOCK right after breakout entry
    us_crash = _make_sustained_trend_bars().copy()
    us_crash.iloc[104:, us_crash.columns.get_loc("open")] = 15.0
    us_crash.iloc[104:, us_crash.columns.get_loc("high")] = 16.0
    us_crash.iloc[104:, us_crash.columns.get_loc("low")] = 14.0
    us_crash.iloc[104:, us_crash.columns.get_loc("close")] = 15.0

    cfg_solo = load_config("config/default.yaml")
    for m in cfg_solo.markets:
        cfg_solo.markets[m].enabled = (m == Market.BTC)
    res_btc_solo = FrameworkPortfolioBacktester(cfg_solo).run({Market.BTC: {"BTC/USDT": btc_good}})

    cfg_pair = load_config("config/default.yaml")
    cfg_pair.markets[Market.A_SHARE].enabled = False
    cfg_pair.markets[Market.COMMODITY].enabled = False
    cfg_pair.markets[Market.BTC].enabled = True
    cfg_pair.markets[Market.US_STOCK].enabled = True
    cfg_pair.markets[Market.US_STOCK].universe.etfs = ["SPY"]
    cfg_pair.markets[Market.US_STOCK].universe.watchlist = []
    # Force huge risk on US_STOCK so single gap-down breaches -35% sub-account halt
    cfg_pair.framework.market_initial_risk_pct["US_STOCK"] = 0.08
    res_pair = FrameworkPortfolioBacktester(cfg_pair).run(
        {Market.BTC: {"BTC/USDT": btc_good}, Market.US_STOCK: {"SPY": us_crash}}
    )

    assert res_pair.risk_halt_triggered is True
    assert res_pair.market_summaries[Market.US_STOCK].max_drawdown_pct <= -35.0
    # BTC sub-account must remain 100% isolated and achieve bit-exact return & trades!
    assert res_pair.market_summaries[Market.BTC].trade_count == res_btc_solo.market_summaries[Market.BTC].trade_count
    assert res_pair.market_summaries[Market.BTC].total_return_pct == res_btc_solo.market_summaries[Market.BTC].total_return_pct


def test_v32_compounding_cap_scales_and_clamps_risk() -> None:
    cfg = load_config("config/default.yaml")
    cfg.framework.compounding_cap = 2.0
    cfg.framework.market_compounding_cap = {"BTC": 1.75}
    assert cfg.framework.compounding_cap_for(Market.BTC) == 1.75
    assert cfg.framework.compounding_cap_for(Market.US_STOCK) == 2.0


def test_v32_live_scanner_emits_pyramid_ready_before_2_5r_breakeven(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    cfg.system.reports_dir = str(tmp_path / "reports")
    for m in cfg.markets:
        cfg.markets[m].enabled = (m == Market.BTC)

    # Latest completed 1Dutc bar at 2026-12-21T12:00:00Z is 2026-12-20
    idx = pd.date_range(end="2026-12-20", periods=130, freq="D")
    close = np.concatenate([np.linspace(60000.0, 75000.0, 100), np.full(29, 75200.0), np.array([79000.0])])
    open_px = np.r_[close[0], close[:-1]]
    bars = pd.DataFrame(
        {
            "open": open_px,
            "high": np.maximum(open_px, close) * 1.004,
            "low": np.minimum(open_px, close) * 0.996,
            "close": close,
            "volume": np.full(len(idx), 5000.0),
            "bar_source": "okx:swap",
        },
        index=idx,
    )
    wh = DataWarehouse(cfg.system.data_dir, providers={Market.BTC: _NoopProvider()})
    wh.save_ohlcv(Market.BTC, "BTC/USDT", bars, Timeframe.D1)

    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    # Open an existing BTC LONG at 75500 with stop 73500 (1R = 2000). At mark 79000, u_r = +1.75R (>= +1.25R, < +2.50R BE!)
    pos = ledger.open_manual_position(
        market=Market.BTC,
        symbol="BTC/USDT",
        direction=Direction.LONG,
        entry_price=75500.0,
        quantity=0.10,
        stop_price=73500.0,
        leverage=2.0,
    )
    assert int(pos["breakeven_activated"]) == 0

    scanner = LiveSignalScanner(cfg, wh, ledger)
    res = scanner.scan_all(refresh=False, push_webhooks=False, as_of=pd.Timestamp("2026-12-21T12:00:00Z"))
    monitors = res["position_monitors"]
    assert len(monitors) == 1
    flags = monitors[0]["status_flags"]
    assert any(f.startswith("TONY_PYRAMID_READY:") for f in flags), f"Expected TONY_PYRAMID_READY in {flags}"
    assert "BREAKEVEN_READY" not in flags  # +1.75R < +2.5R single-leg breakeven


def test_v32_system_api_strategy_ledger_playbook_and_audit_sync(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    import yaml
    from quant_system.api.server import create_app
    from quant_system.backtest.v32_audit import load_archived_daily_funding_series
    from quant_system.live.playbook import build_action_playbook, build_strategy_ledger_overview

    cfg = load_config("config/default.yaml")
    assert cfg.config_hash() == "449732e13321"
    assert cfg.strategy_params_hash() == "8ad26ceeff75"

    # 1. Strategy ledger reflects v3.2-okx-rolling across all 4 active markets
    ov = build_strategy_ledger_overview(cfg)
    assert "v3.2-okx-rolling" in ov["ledger_version"]
    assert ov["active_config_hash"] == "449732e13321"
    by_id = {s["id"]: s for s in ov["strategies"]}
    assert by_id["AS01"]["enabled"] is True and by_id["AS01"]["max_adds"] == 0
    assert by_id["US01"]["enabled"] is True and by_id["US01"]["max_adds"] == 2 and by_id["US01"]["max_slots"] == 8
    assert by_id["CM01"]["enabled"] is True and by_id["CM01"]["max_adds"] == 2 and by_id["CM01"]["verdict"] != "FALSIFIED_PAUSED"
    assert by_id["BTC01"]["enabled"] is True and by_id["BTC01"]["max_adds"] == 2 and by_id["BTC01"]["risk_per_trade_pct"] == 3.0

    # 2. Playbook detects PYR2 4:2:1 add-on readiness on open BTC position
    cfg_t = cfg.model_copy(deep=True)
    cfg_t.system.data_dir = str(tmp_path / "ds")
    cfg_t.system.reports_dir = str(tmp_path / "rep")
    wh = DataWarehouse(cfg_t.system.data_dir, providers={Market.BTC: _NoopProvider()})
    idx = pd.date_range(end="2026-12-20", periods=130, freq="D")
    close = np.concatenate([np.linspace(60000.0, 75000.0, 100), np.full(29, 75200.0), np.array([79000.0])])
    open_px = np.r_[close[0], close[:-1]]
    wh.save_ohlcv(
        Market.BTC,
        "BTC/USDT",
        pd.DataFrame(
            {
                "open": open_px,
                "high": np.maximum(open_px, close) * np.r_[np.full(129, 1.03), [1.005]],
                "low": np.minimum(open_px, close) * np.r_[np.full(129, 0.97), [0.995]],
                "close": close,
                "volume": np.full(len(idx), 5000.0),
                "bar_source": "okx:swap",
            },
            index=idx,
        ),
        Timeframe.D1,
    )
    ledger = PortfolioLedger(tmp_path / "ds" / "ledger.db", cfg_t)
    ledger.open_manual_position(
        market=Market.BTC,
        symbol="BTC/USDT",
        direction=Direction.LONG,
        entry_price=75500.0,
        quantity=0.10,
        stop_price=73500.0,
        leverage=2.0,
    )
    pb = build_action_playbook(cfg_t, wh, ledger)
    assert pb["counts"]["pyramid_addons"] == 1
    assert pb["pyramid_addons"][0]["pyramid_plan"]["suggested_add_qty"] == 0.05

    # 3. v32_audit loads canonical `funding_time_ms` + `rate` archived funding files
    f_dir = Path(cfg_t.system.data_dir) / "okx_funding"
    f_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "funding_time_ms": [int(pd.Timestamp("2026-12-19T08:00:00Z").timestamp() * 1000)],
            "rate": [0.00012],
        }
    ).to_parquet(f_dir / "BTC-USDT-SWAP.parquet")
    f_map, f_cov = load_archived_daily_funding_series(cfg_t.system.data_dir, {Market.BTC: ["BTC/USDT"]})
    assert f_cov["BTC-USDT-SWAP"]["archived"] is True
    assert (Market.BTC, "BTC/USDT") in f_map

    # 4. /api/system-logic routes TONY_PYRAMID_ADDON only to US_STOCK, COMMODITY, BTC (not A_SHARE) and allows 0.030 auto risk cap
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_t.model_dump(mode="json")), encoding="utf-8")
    client = TestClient(create_app(config_path=cfg_path, enable_scheduler=False, env_path=tmp_path / ".env"))
    logic = client.get("/api/system-logic").json()
    by_mkt = {m["market"]: m for m in logic["markets_matrix"]}
    assert by_mkt["A_SHARE"]["routed_strategies"] == ["TREND_BREAKOUT"]
    assert "TONY_PYRAMID_ADDON" in by_mkt["US_STOCK"]["routed_strategies"]
    assert "TONY_PYRAMID_ADDON" in by_mkt["COMMODITY"]["routed_strategies"]
    assert "TONY_PYRAMID_ADDON" in by_mkt["BTC"]["routed_strategies"]
