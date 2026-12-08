"""Plain-text census report and a JSON dump for later analysis."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime

from census.maker_census import CensusResult, RegimeCensus
from census.stats import RatioStat


def _t(ts: int) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M")


def _row(label: str, s: RatioStat) -> str:
    return (f"  {label:<14} {s.shares / 1e6:>8.2f}M {s.edge_c:>+8.2f} {s.t:>7.2f} "
            f"  [{s.lo_c:>+6.2f}, {s.hi_c:>+6.2f}]")


def _table(title: str, rows: list[tuple[str, RatioStat]]) -> list[str]:
    head = f"  {'bucket':<14} {'shares':>9} {'c/share':>8} {'t':>7}   95% cluster bootstrap"
    return [title, head, *(_row(lab, s) for lab, s in rows), ""]


CONTEXT_NOTE = " - CONTEXT ONLY, the gate is Polymarket US data"


def _pct(num: float, den: float) -> float:
    """100 x num / den, NaN when nothing traded (e.g. --sides exact on days without books)."""
    return 100 * num / den if den else float("nan")


def format_regime(r: RegimeCensus, product: str, e2_note: str = CONTEXT_NOTE) -> str:
    o, w = r.overall, r.window_pnl
    L = [
        f"=== {product} regime {r.regime}: windows {_t(r.first_window)} to "
        f"{_t(r.last_window)} UTC ===",
        "Rules: " + ", ".join(f"{k}={v}" for k, v in r.rules.items() if k != "description_sha256")
        + f", description_sha256={r.rules['description_sha256'][:12]}",
        "",
        f"Windows {r.n_windows}; Up won {r.up_wins}",
        f"Taker notional ${r.taker_notional:,.0f} (${r.taker_notional / r.n_windows:,.0f} per "
        f"window); taker fills {r.taker_fills:,} ({r.taker_fills / r.n_windows:,.0f} per window)",
        f"Maker gross P&L at resolution ${o.pnl:+,.0f} = {o.edge_c:+.2f}c/share "
        f"({_pct(o.pnl, r.taker_notional):+.2f}% of notional)",
        f"Per window: mean ${w.mean:+,.0f}, sd ${w.sd:,.0f}, t {w.t:.2f}; "
        f"per-share clustered t {o.t:.2f}, 95% [{o.lo_c:+.2f}, {o.hi_c:+.2f}]c",
        f"Estimated taker fees ${r.est_taker_fees:,.0f} "
        f"({_pct(r.est_taker_fees, o.shares):.2f}c/share), from market fee schedule",
    ]
    if r.maker_minus_taker_pnl is not None:
        L.append(f"Reconciliation (maker records minus -taker): ${r.maker_minus_taker_pnl:+.2f}")
    L.append("")
    L += _table("Maker edge by seconds into window", r.by_time)
    L += _table("Maker edge by |p - 0.5|", r.by_moneyness)
    L += _table("Maker edge by window start hour (UTC)", r.by_hour)

    e = r.e2
    L += [
        f"E2 target buckets (p 0.2-0.8, inside window, >15 s left){e2_note}:",
        _row("target", e.stat),
        f"  rule says: {e.decision} ({'; '.join(e.reasons)})",
        "",
    ]
    if r.blocks:
        L += _table("E2 target buckets by 7-day block (label: block start UTC, +windows)",
                    r.blocks)
        L += [f"  positive blocks: {r.blocks_positive} of {len(r.blocks)} (phase 1b wants "
              "at least 3 of 4)", ""]
    if r.e8_pre is not None:
        L += ["E8 pre-window bucket:", _row("pre", r.e8_pre), ""]
    if r.wallets is not None:
        ws = r.wallets
        L += [
            f"Maker wallets: {ws.n_wallets:,}. Top {len(ws.top)} by shares (whole sample):",
            *(f"  {w[:10]}...  {s / 1e6:>6.2f}M  {e:+.2f}c" for w, s, e in ws.top),
            "In target buckets:",
            _row(f"top {len(ws.top)}", ws.top_stat),
            _row("rest", ws.rest_stat),
            "  E2 concentration flag (top positive, rest losing): "
            + ("YES" if ws.concentrated else "no"),
            "",
        ]
    return "\n".join(L)


def format_result(res: CensusResult, e2_note: str = CONTEXT_NOTE) -> str:
    parts = []
    if len(res.regimes) > 1:
        parts.append(f"NOTE: {len(res.regimes)} rule regimes in range; reported separately, "
                     "never pooled.")
    for c in res.rule_changes:
        parts.append(f"Rule change at {_t(c['window_start'])} ({c['slug']}): "
                     + ", ".join(c["diff"]))
    parts += [format_regime(r, res.product, e2_note) for r in res.regimes]
    return "\n".join(parts)


def to_json(res: CensusResult) -> str:
    return json.dumps(dataclasses.asdict(res), indent=2, default=str)
