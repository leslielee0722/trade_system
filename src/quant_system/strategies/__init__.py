"""Core trading strategy modules (v2.1): Per-Market Breakout + High-Conviction + Tony 4:2:1 Pyramid Rolling."""

from quant_system.strategies.framework_modules import (
    FrameworkEntrySignal,
    detect_framework_signals_at_bar,
    detect_tony_pyramid_signal,
    prepare_execution_indicators,
    scan_series_signals,
)

__all__ = [
    "FrameworkEntrySignal",
    "detect_framework_signals_at_bar",
    "detect_tony_pyramid_signal",
    "prepare_execution_indicators",
    "scan_series_signals",
]
