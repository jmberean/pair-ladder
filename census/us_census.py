"""Maker census on Polymarket US (plan E2) from complete fills.

Fills come from the daily Time & Sales file (every fill, no side), sides from
census/us_sides.py (exact where the retail stream printed the fill, inferred
elsewhere), outcomes and window times from settled market records. The buckets,
bootstrap and E2 rule are the international census's own (census/maker_census.py).

On top of the shared report:
  - E2 target split by side source: stream (exact) vs inferred. If the hypothesis
    holds (the stream omits fills between two direct-access parties), the inferred
    part is the professional flow the stream hides.
  - E2 target with a day-cluster bootstrap (consecutive windows are not independent).
  - Maker markouts at fixed horizons (default 5, 30 and 60 s), a lower-variance read
    than P&L to settlement. The price at t+h is the last trade at or before t+h; at or
    after the window's end it is the settlement value.

Fee programs that are not in market metadata (the 70% API taker rebate through
2026-12-31) are added by hand as regime boundaries ([census_us] fee_programs), so a
census never pools across them.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl

from census.maker_census import (
    CensusParams,
    census_cells,
    prepare_markets,
    run_census_cells,
    target_filter,
)
from census.stats import RatioStat, ratio_stat
from census.us_sides import Calibration, calibrate, infer_sides
from config.loader import Product
from recorder.store import TRADE_SCHEMA

_MONTHS = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b")
_TIME = re.compile(r"\d{1,2}(:\d{2})?\s*(AM|PM|am|pm)")


def description_template(desc: str) -> str:
    """The rule text of a window's description with its dates and times removed, so
    windows share a regime unless the rule wording itself changes."""
    s = _TIME.sub("TIME", desc or "")
    return _MONTHS.sub("MON", re.sub(r"\d+", "#", s))


MIN_DAYS_FOR_DAY_CLUSTERS = 5


@dataclass(frozen=True)
class FeeProgram:
    start: int   # epoch s, first window start it applies to
    label: str


def fee_programs(cfg: dict) -> list[FeeProgram]:
    out = []
    for p in cfg.get("census_us", {}).get("fee_programs", []):
        dt = datetime.fromisoformat(p["start"].replace("Z", "+00:00"))
        out.append(FeeProgram(int(dt.timestamp()), p["label"]))
    return sorted(out, key=lambda p: p.start)


def program_at(ws: int, programs: list[FeeProgram]) -> str:
    label = "none"
    for p in programs:
        if ws >= p.start:
            label = p.label
    return label


def us_markets_frame(markets: pl.DataFrame, programs: list[FeeProgram]) -> pl.DataFrame:
    """Settled US market records in the international census's market shape."""
    rows = []
    for r in markets.iter_rows(named=True):
        raw = json.loads(r["raw"]) if r.get("raw") else {}
        a = raw.get("assetPriceTerms") or {}
        rows.append({
            "window_start": int(r["window_start"]),
            "slug": r["slug"],
            "up_won": r["up_won"],
            "fee_schedule": json.dumps({"rate": r["fee_coefficient"], "exponent": 1,
                                        "takerOnly": True}),
            "fee_type": "pmus_theta_p(1-p);program=" + program_at(int(r["window_start"]),
                                                                    programs),
            "min_size": r["min_qty"],
            "crypto_market_config": json.dumps({"tick": r["tick"],
                                                "horizon": a.get("horizon"),
                                                "index": r.get("index_symbol")}),
            "resolution_source": r.get("index_symbol"),
            "description_sha256": hashlib.sha256(
                description_template(raw.get("description", "")).encode()).hexdigest(),
            "window_end": int(r["window_end"]),
        })
    return pl.DataFrame(rows)


def taker_frame(fills: pl.DataFrame) -> pl.DataFrame:
    """Sided fills as taker records in the international trade schema (Up terms)."""
    df = fills.filter(pl.col("taker_buys_up").is_not_null())
    return df.select(
        transaction_hash=pl.col("slug") + ":" + pl.col("seq").cast(pl.String),
        proxy_wallet=pl.lit(None, dtype=pl.String),
        token_id=pl.col("slug"),
        outcome=pl.lit("Up"),
        outcome_index=pl.lit(0, dtype=pl.Int8),
        side=pl.when(pl.col("taker_buys_up")).then(pl.lit("BUY")).otherwise(pl.lit("SELL")),
        price=pl.col("price"),
        size=pl.col("qty"),
        timestamp=pl.col("ts_ns") // 1_000_000_000,
        window_start=pl.col("window_start"),
    ).cast(TRADE_SCHEMA)


def with_markouts(fills: pl.DataFrame, horizons: tuple[int, ...]) -> pl.DataFrame:
    """Maker markout P&L ($) per fill at each horizon (columns mo_<h>)."""
    path = fills.select("slug", t=pl.col("ts_ns"), p_path=pl.col("price")).sort("t")
    out = fills.sort("ts_ns")
    maker_short = pl.col("taker_buys_up")
    for h in horizons:
        tgt = f"_t{h}"
        out = out.with_columns((pl.col("ts_ns") + h * 1_000_000_000).alias(tgt)).sort(tgt)
        out = out.join_asof(path.rename({"t": tgt, "p_path": f"_p{h}"}), on=tgt,
                            by="slug", strategy="backward", check_sortedness=False)
        ended = pl.col(tgt) >= pl.col("window_end") * 1_000_000_000
        P = pl.when(ended).then(pl.col("up_won").cast(pl.Float64)).otherwise(pl.col(f"_p{h}"))
        out = out.with_columns(pl.when(maker_short).then(pl.col("qty") * (pl.col("price") - P))
                               .otherwise(pl.col("qty") * (P - pl.col("price")))
                               .alias(f"mo_{h}")).drop(tgt, f"_p{h}")
    return out


def window_extras(fills: pl.DataFrame, product: Product, p: CensusParams,
                  horizons: tuple[int, ...]) -> pl.DataFrame:
    """Per window: E2-target maker P&L and contracts by side class, and markouts."""
    f = fills.filter(pl.col("taker_buys_up").is_not_null()).with_columns(
        sec=(pl.col("ts_ns") // 1_000_000_000 - pl.col("window_start")),
        p_up=pl.col("price"),
        maker_pnl=pl.when(pl.col("taker_buys_up"))
        .then(pl.col("qty") * (pl.col("price") - pl.col("up_won").cast(pl.Float64)))
        .otherwise(pl.col("qty") * (pl.col("up_won").cast(pl.Float64) - pl.col("price"))),
        cls=pl.when(pl.col("side_source") == "stream").then(pl.lit("stream"))
        .otherwise(pl.lit("inferred")),
    ).filter(target_filter(product, p))
    aggs = [pl.col("maker_pnl").filter(pl.col("cls") == c).sum().alias(f"pnl_{c}")
            for c in ("stream", "inferred")]
    aggs += [pl.col("qty").filter(pl.col("cls") == c).sum().alias(f"q_{c}")
             for c in ("stream", "inferred")]
    aggs += [pl.col(f"mo_{h}").sum().alias(f"mo_{h}") for h in horizons]
    aggs += [pl.col("maker_pnl").sum().alias("pnl_tgt"), pl.col("qty").sum().alias("q_tgt")]
    return f.group_by("window_start").agg(aggs)


@dataclass
class UsCensusOut:
    result: object                      # CensusResult
    calibration: Calibration | None
    split: dict[str, RatioStat]
    day_cluster: RatioStat | None
    markouts: dict[int, RatioStat]
    side_qty: dict[str, float]
    fills: int
    unsided_qty: float
    days: list[str]


def _stat(pnl: np.ndarray, q: np.ndarray, reps: int, rng) -> RatioStat:
    return ratio_stat(pnl, q, reps=reps, rng=rng)


def summarize(markets: pl.DataFrame, cells: pl.DataFrame, extras: pl.DataFrame,
              product: Product, p: CensusParams, horizons: tuple[int, ...]) -> dict:
    """Shared census plus the extra statistics, over the windows in `markets`."""
    pm = prepare_markets(markets.filter(pl.col("up_won").is_not_null()))
    res = run_census_cells(pm, cells, product, p)
    rng = np.random.default_rng(p.bootstrap_seed + 7)
    full = pm.select("window_start").join(extras, on="window_start", how="left").fill_null(0)
    split = {c: _stat(full[f"pnl_{c}"].to_numpy(), full[f"q_{c}"].to_numpy(),
                      p.bootstrap_reps, rng) for c in ("stream", "inferred")}
    mo = {h: _stat(full[f"mo_{h}"].to_numpy(), full["q_tgt"].to_numpy(), p.bootstrap_reps,
                   rng) for h in horizons}
    day = full.with_columns(day=pl.from_epoch("window_start", time_unit="s").dt.date()) \
        .group_by("day").agg(pl.col("pnl_tgt").sum(), pl.col("q_tgt").sum())
    dc = _stat(day["pnl_tgt"].to_numpy(), day["q_tgt"].to_numpy(), p.bootstrap_reps, rng) \
        if day.height >= MIN_DAYS_FOR_DAY_CLUSTERS else None
    return {"result": res, "split": split, "markouts": mo, "day_cluster": dc}


def trading_days(start: int, end: int) -> list[str]:
    """Trading days (17:00 to 17:00 ET, named by their end date) touching [start, end)."""
    from zoneinfo import ZoneInfo

    et = ZoneInfo("America/New_York")
    out = []
    t = datetime.fromtimestamp(start, UTC).astimezone(et)
    if t.hour >= 17:
        t += timedelta(days=1)
    d = t.date()
    last = datetime.fromtimestamp(end - 1, UTC).astimezone(et)
    last_d = (last + timedelta(days=1)).date() if last.hour >= 17 else last.date()
    while d <= last_d:
        out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def day_inputs(tns_day: pl.DataFrame, markets: pl.DataFrame, prints: pl.DataFrame,
               books: pl.DataFrame | None, horizons: tuple[int, ...]
               ) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Sided fills of one trading day joined to their settled windows, with markouts."""
    mk = markets.select("slug", "window_start", "window_end", "up_won")
    t = tns_day.join(mk, on="slug", how="inner")
    if t.is_empty():
        return t, t
    sided = infer_sides(t.drop("window_start", "window_end", "up_won"), prints, books)
    sided = sided.join(mk, on="slug", how="left")
    return with_markouts(sided, horizons), t


def run(load_day, markets_raw: pl.DataFrame, product: Product, p: CensusParams,
        programs: list[FeeProgram], start: int, end: int,
        horizons: tuple[int, ...] = (5, 30, 60),
        drop_sources: tuple[str, ...] = ()) -> UsCensusOut:
    """load_day(day) -> (tns, prints, books) for one trading day.

    `drop_sources` unsides fills whose side came from those inference sources (e.g. ("tick",):
    on thin, wide alt books the tick rule scored 56 to 70% on Dec 6, so only stream and quote
    sides should pass a gate). Dropped contracts are counted with the unsided ones."""
    mk_all = us_markets_frame(markets_raw.filter(pl.col("window_start").is_between(
        start, end - 1)), programs)
    if mk_all.is_empty():
        raise SystemExit("no settled windows in range: run pl us-settle first")
    cells, extras, sided_all_cal = [], [], []
    side_qty: dict[str, float] = {}
    fills = 0
    unsided = 0.0
    days = trading_days(start, end)
    pm_all = prepare_markets(mk_all)
    for day in days:
        tns, prints, books = load_day(day)
        if tns.is_empty():
            continue
        f, _ = day_inputs(tns, mk_all, prints, books, horizons)
        if f.is_empty():
            continue
        if drop_sources:
            f = f.with_columns(taker_buys_up=pl.when(pl.col("side_source").is_in(
                list(drop_sources))).then(None).otherwise(pl.col("taker_buys_up")))
        fills += f.height
        unsided += float(f.filter(pl.col("taker_buys_up").is_null())["qty"].sum())
        for k, v in f.group_by("side_source").agg(q=pl.col("qty").sum()).iter_rows():
            if k is not None:  # unsided contracts are counted in unsided_qty
                side_qty[k] = side_qty.get(k, 0.0) + float(v)
        if f["side_stream"].is_not_null().any():
            sided_all_cal.append(f.select("group", "qty", "side_stream", "group_stream",
                                          "stream_conflict", "quote", "sweep", "tick",
                                          "side_source").with_columns(
                group=pl.col("group") + len(sided_all_cal) * 10**12))
        mk_day = pm_all.filter(pl.col("slug").is_in(f["slug"].unique().to_list()))
        cells.append(census_cells(mk_day, taker_frame(f), product, p))
        extras.append(window_extras(f, product, p, horizons))
    if not cells:
        raise SystemExit("no Time & Sales fills for settled windows in range: "
                         "run pl us-tns first")
    s = summarize(mk_all, pl.concat(cells), pl.concat(extras), product, p, horizons)
    cal = calibrate(pl.concat(sided_all_cal)) if sided_all_cal else None
    return UsCensusOut(s["result"], cal, s["split"], s["day_cluster"], s["markouts"],
                       side_qty, fills, unsided, days)


def format_extras(o: UsCensusOut) -> str:
    def row(lab: str, st: RatioStat | None) -> str:
        if st is None:
            return f"  {lab:<26} n/a"
        return (f"  {lab:<26} {st.shares / 1e6:>8.2f}M {st.edge_c:>+8.2f}c  "
                f"[{st.lo_c:>+6.2f}, {st.hi_c:>+6.2f}]")
    tot = sum(o.side_qty.values()) or 1.0
    L = ["=== Polymarket US extras (E2 target buckets) ===",
         f"Fills {o.fills:,}; contracts by side source: "
         + ", ".join(f"{k} {v / tot:.1%}" for k, v in sorted(o.side_qty.items())),
         f"Contracts with no side (dropped): {o.unsided_qty:,.0f}",
         row("stream side (exact)", o.split.get("stream")),
         row("inferred side", o.split.get("inferred")),
         row(f"day clusters (>= {MIN_DAYS_FOR_DAY_CLUSTERS} days)", o.day_cluster)]
    L += [row(f"markout {h} s", st) for h, st in sorted(o.markouts.items())]
    if o.calibration:
        c = o.calibration
        L += ["Side inference scored on groups with a stream side:"]
        L += [f"  {m:<6} groups {n:>8,}  correct {a:.1%}" for m, (n, a) in c.accuracy.items()]
        L += [f"  stream-matched rows {c.qty_stream_row / max(c.qty, 1):.1%} of contracts; "
              f"groups with a stream side {c.qty_stream_group / max(c.qty, 1):.1%}; "
              f"partly printed groups {c.partial_groups:,} "
              f"({c.partial_qty_unmatched:,.0f} unprinted contracts); "
              f"side conflicts {c.conflicts}"]
    return "\n".join(L)
