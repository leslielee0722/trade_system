"""End-to-end synthetic multi-market backtest & Kaufman research pipeline tests."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.backtest.engine import PortfolioBacktester
from quant_system.backtest.research import run_full_research
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market


def _synthetic_cycle(n: int = 750, start_price: float = 100.0, seed: int = 7) -> pd.DataFrame:
    """Create realistic multi-regime OHLCV: consolidation -> bull wave -> climax -> bear wave -> recovery."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2021-01-04", periods=n)
    rets = np.zeros(n)
    rets[:120] = rng.normal(0.0002, 0.008, 120)          # sideways
    rets[120:320] = rng.normal(0.0038, 0.012, 200)       # bull trend
    rets[320:340] = rng.normal(0.014, 0.020, 20)         # climax
    rets[340:520] = rng.normal(-0.0035, 0.014, 180)      # bear trend
    rets[520:600] = rng.normal(0.0001, 0.007, 80)        # base building
    rets[600:] = rng.normal(0.0035, 0.011, n - 600)      # second bull wave

    close = start_price * np.cumprod(1.0 + rets)
    open_ = np.r_[start_price, close[:-1]] * (1.0 + rng.normal(0.0, 0.002, n))
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.005, 0.004, n)))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.005, 0.004, n)))
    vol = rng.uniform(5e5, 2e6, n)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": vol, "turnover": close * vol},
        index=idx,
    )


def test_full_three_market_backtest_and_research_pipeline() -> None:
    cfg = load_config()
    a_bm = _synthetic_cycle(750, 4000.0, seed=1)
    us_bm = _synthetic_cycle(750, 400.0, seed=2)
    btc_bm = _synthetic_cycle(750, 30000.0, seed=3)

    market_data = {
        Market.A_SHARE: {"510300.SH": _synthetic_cycle(750, 4.0, seed=11), "600519.SH": _synthetic_cycle(750, 1500.0, seed=12)},
        Market.US_STOCK: {"SPY": us_bm, "NVDA": _synthetic_cycle(750, 200.0, seed=22)},
        Market.BTC: {"BTC/USDT": btc_bm},
    }
    benchmarks = {Market.A_SHARE: a_bm, Market.US_STOCK: us_bm, Market.BTC: btc_bm}

    pb = PortfolioBacktester(cfg)
    res = pb.run(market_data, benchmarks, eval_start="2021-10-01")

    assert len(res.market_results) == 3
    assert not res.global_equity_curve.empty
    # A-share MUST NEVER execute a SHORT trade
    for t in res.market_results[Market.A_SHARE].trades:
        assert t.direction == Direction.LONG
        assert t.peak_leverage <= 1.0 + 1e-6

    # US & BTC peak leverage MUST NEVER exceed 10.0x
    for m in [Market.US_STOCK, Market.BTC]:
        for t in res.market_results[m].trades:
            assert t.peak_leverage <= 10.0 + 1e-6

    # Run full research suite (Leaderboard + Ablation + Walk-Forward + Tier Validation)
    report = run_full_research(cfg, market_data, benchmarks, eval_start="2021-10-01")
    assert len(report.strategy_leaderboard) == len(cfg.strategies.enabled_list) + 2
    assert len(report.ablation_table) == 10
    assert not report.tier_validation_table.empty
