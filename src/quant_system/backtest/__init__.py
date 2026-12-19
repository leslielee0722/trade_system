"""Multi-timeframe backtest & validation research engine (v2.1)."""

from quant_system.backtest.framework_engine import (
    FrameworkBacktestResult,
    FrameworkPortfolioBacktester,
    FrameworkSummary,
)
from quant_system.backtest.framework_research import (
    FrameworkResearchReport,
    export_trades_csv,
    run_framework_research,
    run_parameter_plateau_scan,
    run_variant_comparison,
)

__all__ = [
    "FrameworkBacktestResult",
    "FrameworkPortfolioBacktester",
    "FrameworkResearchReport",
    "FrameworkSummary",
    "export_trades_csv",
    "run_framework_research",
    "run_parameter_plateau_scan",
    "run_variant_comparison",
]
