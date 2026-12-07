"""Dec 6 Phase 3 rerun: the 17-config comparison table and the exit-guard sweep, as markdown.

    uv run python -m backtest.rerun            # both tables to stdout
    uv run python -m backtest.rerun --sweep    # only the exit_buffer x exit_min_qty sweep

The comparison is `backtest.sim.run_dec6_comparison` (same windows, seeds and bootstrap as
the first run in docs/results/phase3_backtest_first_run.md). The sweep varies `[live]`
exit_buffer and exit_min_qty on the $10 preset and the Phase 5 preset at the configured
150 ms latency; every other parameter is the preset's.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path

from backtest.sim import (
    BacktestConfig,
    BacktestSummary,
    LatencyModel,
    _live10_params,
    _phase5_params,
    load_dec6_dataset,
    run_dataset,
    run_dec6_comparison,
)

HEADER = (
    "| Strategy | Fills | Ctr/win | Peak abs q | Net edge (95% CI) | RT/pair | LO % | "
    "LO win % | Exit % (f_exit) | Fee drag | Race % | Race edge | Quote up % | "
    "Reject-breaker time | Any-breaker time | PO Rej |\n"
    "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"
)


def breaker_shares(s: BacktestSummary) -> tuple[float, float]:
    """(share of window time under a reject-type breaker, under any breaker)."""
    any_b = sum(v for k, v in s.reason_time_share.items() if k.startswith("breaker:"))
    rej = sum(v for k, v in s.reason_time_share.items()
              if k.startswith("breaker: reject rate") or k.startswith("breaker: post-only"))
    return rej, any_b


def table_row(name: str, s: BacktestSummary) -> str:
    ne = s.net_edge
    rej, any_b = breaker_shares(s)
    return (
        f"| `{name}` | {s.fills:,} | {s.per_window_contracts:,.1f} | {s.peak_abs_q:.0f} | "
        f"**{ne.edge_c:+.2f}c [{ne.lo_c:+.2f}, {ne.hi_c:+.2f}]** | "
        f"{s.round_trip_capture_per_pair.edge_c:+.2f}c | {s.leftover_share:.1%} | "
        f"{s.leftover_win_rate.edge_c:.1f}% | {s.exit_volume_share:.1%} | "
        f"{s.exit_fee_drag.edge_c:.2f}c | {s.cancel_race_fill_share:.1%} | "
        f"{s.cancel_race_edge.edge_c:+.2f}c | {s.quote_uptime_share:.1%} | "
        f"{rej:.1%} | {any_b:.1%} | {s.post_only_rejects} |"
    )


def comparison_markdown(results: dict[str, BacktestSummary]) -> str:
    windows = next(iter(results.values())).windows if results else 0
    lines = [f"windows: {windows}", "", HEADER]
    lines += [table_row(name, s) for name, s in results.items()]
    return "\n".join(lines) + "\n"


def exit_guard_sweep_markdown(root: Path = Path("data")) -> str:
    """exit_buffer x exit_min_qty at 150 ms, on the $10 and the Phase 5 presets."""
    ds = load_dec6_dataset(root)
    lat = LatencyModel(order_latency_ms=150, cancel_latency_ms=150)
    out: list[str] = []
    for label, preset in (("$10 live (q_max=10, size=1)", _live10_params()),
                          ("Phase 5 (q_max=50, size=10)", _phase5_params())):
        out += [f"### {label}, 150 ms", "", HEADER]
        base = BacktestConfig(
            params=replace(preset, model_weight=0.0),
            latency=lat,
            spot_cancel_first=True,
        )
        for buf in (0.0, 0.005, 0.01, 0.02):
            for min_q in (0.0, 3.0, 5.0):
                cfg = replace(base, params=replace(base.params, exit_buffer=buf,
                                                   exit_min_qty=min_q))
                out.append(table_row(f"buf={buf:.3f} minq={min_q:g}",
                                     run_dataset(ds, cfg)))
        out.append("")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", type=Path, default=Path("data"))
    ap.add_argument("--sweep", action="store_true", help="only the exit guard sweep")
    args = ap.parse_args(argv)
    if not args.sweep:
        print(comparison_markdown(run_dec6_comparison(args.root)))
    print(exit_guard_sweep_markdown(args.root))


if __name__ == "__main__":
    main()
