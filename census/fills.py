"""Fill records in Up terms (one contract, quoted in Up terms; CLAUDE.md).

Buying Down at d is selling Up at 1 - d. For any fill record:
    p_up = price           if outcome is Up else 1 - price
    q_up = +size if (BUY and Up) or (SELL and Down) else -size   (that party long Up)
    pnl  = q_up * (pay_up - p_up)                               (gross, to resolution)
"""

from __future__ import annotations

import json

import polars as pl

KEY = ["transaction_hash", "proxy_wallet", "token_id", "side", "size", "price"]


def up_terms(trades: pl.DataFrame) -> pl.DataFrame:
    is_up = pl.col("outcome") == "Up"
    bad = trades.filter(~pl.col("outcome").is_in(["Up", "Down"]) |
                        ~pl.col("side").is_in(["BUY", "SELL"]))
    if bad.height:
        raise ValueError(f"{bad.height} trades with unknown outcome or side")
    return trades.with_columns(
        p_up=pl.when(is_up).then(pl.col("price")).otherwise(1 - pl.col("price")),
        q_up=pl.when((pl.col("side") == "BUY") == is_up)
        .then(pl.col("size"))
        .otherwise(-pl.col("size")),
    )


def split_maker_records(all_: pl.DataFrame, taker: pl.DataFrame) -> pl.DataFrame:
    """Maker records = all records minus taker records, as a multiset on KEY.

    The taker_only=false feed has no maker/taker flag. Each taker record should appear
    in the full feed; a taker record that does not is an error.
    """
    a = all_.with_columns(_occ=pl.int_range(pl.len()).over(KEY))
    t = taker.group_by(KEY).agg(_n_taker=pl.len())
    a = a.join(t, on=KEY, how="left").with_columns(pl.col("_n_taker").fill_null(0))
    unmatched = t.join(all_.select(KEY).unique(), on=KEY, how="anti")
    if unmatched.height:
        raise ValueError(f"{unmatched.height} taker records missing from the full feed")
    short = a.group_by(KEY).agg(pl.len().alias("_n_all"), pl.first("_n_taker"))
    short = short.filter(pl.col("_n_all") < pl.col("_n_taker"))
    if short.height:
        raise ValueError(f"{short.height} taker keys occur more often than in the full feed")
    return a.filter(pl.col("_occ") >= pl.col("_n_taker")).drop("_occ", "_n_taker")


def fee_params(markets: pl.DataFrame) -> pl.DataFrame:
    """Fee rate and exponent per window, read from market metadata (never hard-coded)."""
    rows = []
    for ws, fs in markets.select("window_start", "fee_schedule").iter_rows():
        d = json.loads(fs) if fs else None
        if not d:
            rows.append({"window_start": ws, "fee_rate": 0.0, "fee_exponent": 1.0})
            continue
        if not d.get("takerOnly", False):
            raise ValueError(f"window {ws}: fee schedule is not taker-only: {d}")
        rows.append({"window_start": ws, "fee_rate": float(d["rate"]),
                     "fee_exponent": float(d.get("exponent", 1))})
    return pl.DataFrame(rows, schema={"window_start": pl.Int64, "fee_rate": pl.Float64,
                                      "fee_exponent": pl.Float64})


def with_outcome_pnl(trades: pl.DataFrame, markets: pl.DataFrame) -> pl.DataFrame:
    """Attach pay_up from the market record and the record holder's gross P&L."""
    m = markets.select("window_start", "regime", pay_up=pl.col("up_won").cast(pl.Float64))
    df = up_terms(trades).join(m, on="window_start", how="inner", validate="m:1")
    return df.with_columns(pnl=pl.col("q_up") * (pl.col("pay_up") - pl.col("p_up")))
