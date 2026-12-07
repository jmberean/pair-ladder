"""Taker side for every Polymarket US fill (docs/mvp_live_us.md).

The daily Time & Sales file has every fill but no side. The retail trade stream has the
side but misses 32 to 43% of volume. So each Time & Sales fill gets:

  stream  the side of the matching print (exact). Matching is a multiset join on
          (slug, ms, price, qty); a second pass allows +-1 ms for prints recorded
          before trade times were parsed exactly.
  group   fills of one market at the same nanosecond are treated as one aggressor
          order (ASSUMPTION: two independent orders do not match in the same ns), so a
          stream side covers the whole group.
  quote   quote rule against the last recorded book at or before the fill: at or
          above the ask = taker bought Up, at or below the bid = sold, else by mid.
  tick    volume-weighted price of the group against the previous group's (zero tick
          carries the last side). Order-independent within a group.
  sweep   last against first price within a group. DIAGNOSTIC ONLY: on Kalshi's
          identical contract (40 windows, 2.26M fills with known taker side) it was
          right on 42% of fills, because rows sharing a timestamp are not listed in
          execution order. The tick rule was right on 93% of fills (85.5% of contracts).
          (Kalshi API data may only be used for trading on Kalshi; these one-off scores
          are superseded by scoring on Polymarket US stream-sided prints, `calibrate`.
          Dec 6 on US prints: quote 95.0% / 98.9% of groups (5m / 15m), tick
          77.4% / 76.3%, sweep about 50%.)

`taker_buys_up` is the stream side when there is one, else quote, else tick
(`side_source` says which). `calibrate` scores each inference on
groups with a stream side; those groups are not a random sample (hypothesis: the stream
shows fills with a retail-side order), so treat the scores as a guide.
"""

from __future__ import annotations

from dataclasses import dataclass

import polars as pl

BOOK_MAX_AGE_MS = 2000  # quote rule only with a book at most this old


def _round(df: pl.DataFrame) -> pl.DataFrame:
    return df.with_columns(px4=(pl.col("price") * 10_000).round().cast(pl.Int64),
                           q4=(pl.col("qty") * 10_000).round().cast(pl.Int64))


def match_stream(tns: pl.DataFrame, prints: pl.DataFrame) -> pl.DataFrame:
    """tns plus side_stream (bool or null). prints need slug, price, qty,
    taker_buys_up and trade_ns (or trade_ms)."""
    if prints.is_empty():
        return tns.with_columns(side_stream=pl.lit(None, dtype=pl.Boolean),
                                maker_known=pl.lit(None, dtype=pl.Boolean),
                                taker_known=pl.lit(None, dtype=pl.Boolean))
    key = ["slug", "ms", "px4", "q4"]
    left = _round(tns).with_columns(ms=pl.col("ts_ns") // 1_000_000,
                                    _row=pl.int_range(pl.len()))
    ms = pl.col("trade_ms")
    if "trade_ns" in prints.columns:
        ms = pl.coalesce(pl.col("trade_ns") // 1_000_000, pl.col("trade_ms"))
    unspec = "ORDER_ACTION_UNSPECIFIED"
    extra = []
    for who in ("maker", "taker"):
        col = f"{who}_action"
        expr = (pl.col(col).is_not_null() & (pl.col(col) != unspec)) if col in prints.columns \
            else pl.lit(None, dtype=pl.Boolean)
        extra.append(expr.alias(f"{who}_known"))
    right = (_round(prints.with_columns(ms=ms))
             .select("slug", "ms", "px4", "q4", "taker_buys_up", *extra)
             .with_columns(_prow=pl.int_range(pl.len())))
    lu, ru, found = left.select(*key, "_row"), right, []
    for d in (0, -1, 1):  # exact, then +-1 ms
        if lu.is_empty() or ru.is_empty():
            break
        r = ru.with_columns(ms=pl.col("ms") + d)
        occ = pl.int_range(pl.len()).over(key)
        j = (lu.with_columns(_occ=occ)
             .join(r.with_columns(_occ=occ), on=[*key, "_occ"], how="inner")
             .select("_row", "_prow", "taker_buys_up", "maker_known", "taker_known"))
        found.append(j)
        lu = lu.join(j, on="_row", how="anti")
        ru = ru.join(j, on="_prow", how="anti")
    m = pl.concat(found).select("_row", "maker_known", "taker_known",
                                side_stream="taker_buys_up")
    return left.join(m, on="_row", how="left").drop("_row", "px4", "q4", "ms")


def infer_sides(tns: pl.DataFrame, prints: pl.DataFrame,
                books: pl.DataFrame | None = None) -> pl.DataFrame:
    """Every Time & Sales fill with stream, quote, sweep and tick sides and the final
    taker_buys_up. books need slug, server_ms, best_bid, best_ask."""
    df = match_stream(tns, prints).sort("slug", "ts_ns", "seq")
    new = ((pl.col("ts_ns") != pl.col("ts_ns").shift(1))
           | (pl.col("slug") != pl.col("slug").shift(1))).fill_null(True)
    df = df.with_columns(group=new.cast(pl.Int64).cum_sum())
    g = df.group_by("group", maintain_order=True).agg(
        slug=pl.first("slug"), ts_ns=pl.first("ts_ns"),
        first_px=pl.first("price"), last_px=pl.last("price"),
        vwap=(pl.col("price") * pl.col("qty")).sum() / pl.col("qty").sum(),
        stream_buy=(pl.col("side_stream") == True).sum(),  # noqa: E712
        stream_sell=(pl.col("side_stream") == False).sum(),  # noqa: E712
    ).sort("slug", "ts_ns")
    g = g.with_columns(
        group_stream=pl.when(pl.col("stream_buy") > pl.col("stream_sell")).then(True)
        .when(pl.col("stream_sell") > pl.col("stream_buy")).then(False)
        .otherwise(None),
        stream_conflict=(pl.col("stream_buy") > 0) & (pl.col("stream_sell") > 0),
        sweep=pl.when(pl.col("last_px") > pl.col("first_px")).then(True)
        .when(pl.col("last_px") < pl.col("first_px")).then(False).otherwise(None),
        _prev=pl.col("vwap").shift(1).over("slug"),
    ).with_columns(
        tick=pl.when(pl.col("vwap") > pl.col("_prev") + 1e-9).then(True)
        .when(pl.col("vwap") < pl.col("_prev") - 1e-9).then(False).otherwise(None),
    ).with_columns(tick=pl.col("tick").forward_fill().over("slug")).drop("_prev")
    if books is not None and not books.is_empty():
        b = (books.select("slug", "server_ms", "best_bid", "best_ask")
             .filter(pl.col("server_ms").is_not_null()).sort("server_ms"))
        g = g.with_columns(ms=pl.col("ts_ns") // 1_000_000).sort("ms")
        # the book in force just before the fill: strictly earlier server time
        g = g.join_asof(b.with_columns(server_ms=pl.col("server_ms") + 1),
                        left_on="ms", right_on="server_ms", by="slug", strategy="backward",
                        check_sortedness=False)
        fresh = (pl.col("ms") - pl.col("server_ms") + 1) <= BOOK_MAX_AGE_MS
        mid = (pl.col("best_bid") + pl.col("best_ask")) / 2
        px = pl.col("first_px")
        g = g.with_columns(quote=pl.when(~fresh | pl.col("best_bid").is_null()
                                         | pl.col("best_ask").is_null()).then(None)
                           .when(px >= pl.col("best_ask")).then(True)
                           .when(px <= pl.col("best_bid")).then(False)
                           .when(px > mid).then(True).when(px < mid).then(False)
                           .otherwise(None)).drop("ms", "server_ms", "best_bid", "best_ask")
    else:
        g = g.with_columns(quote=pl.lit(None, dtype=pl.Boolean))
    g = g.with_columns(
        taker_buys_up=pl.coalesce("group_stream", "quote", "tick"),
        side_source=pl.when(pl.col("group_stream").is_not_null()).then(pl.lit("stream"))
        .when(pl.col("quote").is_not_null()).then(pl.lit("quote"))
        .when(pl.col("tick").is_not_null()).then(pl.lit("tick")).otherwise(None),
    )
    keep = ["group", "group_stream", "stream_conflict", "quote", "sweep", "tick",
            "taker_buys_up", "side_source"]
    return df.join(g.select(keep), on="group", how="left").sort("slug", "ts_ns", "seq")


@dataclass
class Calibration:
    fills: int
    qty: float
    qty_stream_row: float        # Time & Sales quantity matched to a print
    qty_stream_group: float      # quantity in groups with any matched print
    partial_groups: int          # groups with some rows matched and some not
    partial_qty_unmatched: float
    conflicts: int
    accuracy: dict[str, tuple[int, float]]  # method -> (groups scored, share correct)
    source_qty: dict[str, float]


def calibrate(df: pl.DataFrame) -> Calibration:
    g = df.group_by("group").agg(
        qty=pl.col("qty").sum(),
        rows=pl.len(),
        matched_rows=pl.col("side_stream").is_not_null().sum(),
        matched_qty=pl.col("qty").filter(pl.col("side_stream").is_not_null()).sum(),
        truth=pl.first("group_stream"), conflict=pl.first("stream_conflict"),
        quote=pl.first("quote"), sweep=pl.first("sweep"), tick=pl.first("tick"))
    acc = {}
    scored = g.filter(pl.col("truth").is_not_null())
    for m in ("quote", "sweep", "tick"):
        s = scored.filter(pl.col(m).is_not_null())
        acc[m] = (s.height, float((s[m] == s["truth"]).mean()) if s.height else float("nan"))
    partial = g.filter((pl.col("matched_rows") > 0) & (pl.col("matched_rows") < pl.col("rows")))
    src = df.group_by("side_source").agg(q=pl.col("qty").sum())
    return Calibration(
        fills=df.height, qty=float(df["qty"].sum()),
        qty_stream_row=float(df.filter(pl.col("side_stream").is_not_null())["qty"].sum()),
        qty_stream_group=float(df.filter(pl.col("group_stream").is_not_null())["qty"].sum()),
        partial_groups=partial.height,
        partial_qty_unmatched=float((partial["qty"] - partial["matched_qty"]).sum()),
        conflicts=int(g["conflict"].sum() or 0),
        accuracy=acc,
        source_qty={str(k): float(v) for k, v in src.iter_rows()},
    )


@dataclass
class PartyTest:
    """Hypothesis A: the stream prints a fill only if one party is a retail-API or app
    order (its action is known). Then, in a partly printed group (one aggressor order),
    the taker must be non-retail and every printed fill must have a retail maker."""
    partial_groups: int
    partial_printed_fills: int
    partial_taker_unknown_maker_known: float
    full_groups_multi: int
    full_multi_taker_known: float
    printed_both_unknown: int


def party_test(df: pl.DataFrame) -> PartyTest:
    g = df.group_by("group").agg(rows=pl.len(),
                                 printed=pl.col("side_stream").is_not_null().sum())
    d = df.join(g, on="group")
    printed = d.filter(pl.col("side_stream").is_not_null())
    part = printed.filter(pl.col("printed") < pl.col("rows"))
    full = printed.filter((pl.col("printed") == pl.col("rows")) & (pl.col("rows") > 1))
    pg = g.filter((pl.col("printed") > 0) & (pl.col("printed") < pl.col("rows"))).height
    fg = g.filter((pl.col("printed") == pl.col("rows")) & (pl.col("rows") > 1)).height

    def share(x: pl.DataFrame, expr: pl.Expr) -> float:
        return float(x.select(expr.mean()).item()) if x.height else float("nan")

    return PartyTest(
        partial_groups=pg, partial_printed_fills=part.height,
        partial_taker_unknown_maker_known=share(
            part, (~pl.col("taker_known") & pl.col("maker_known")).cast(pl.Float64)),
        full_groups_multi=fg,
        full_multi_taker_known=share(full, pl.col("taker_known").cast(pl.Float64)),
        printed_both_unknown=printed.filter(~pl.col("taker_known") & ~pl.col("maker_known"))
        .height,
    )
