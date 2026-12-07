"""Phase 3 event-driven backtester (plan_v2.md section 7.10)."""

from backtest.sim import (
    BacktestConfig,
    BacktestFill,
    BacktestSummary,
    LatencyModel,
    SimIndexFeed,
    WindowResult,
    load_dec6_dataset,
    run_dec6_comparison,
    simulate_window,
    summarize_backtest,
)

__all__ = [
    "BacktestConfig",
    "BacktestFill",
    "BacktestSummary",
    "LatencyModel",
    "SimIndexFeed",
    "WindowResult",
    "load_dec6_dataset",
    "run_dec6_comparison",
    "simulate_window",
    "summarize_backtest",
]
