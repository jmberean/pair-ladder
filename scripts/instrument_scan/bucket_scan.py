"""Market-bucket scan on the two full Time & Sales days (all Polymarket US markets).

Inputs: data/scan/tns_fills/<day>.parquet (tns_ingest.py); per-market metadata fetched by
fetch_slugs.py (data/scan/slug_meta/*.json); settled BTC records in data/us/btc-*/markets.

Bucket: crypto up/down by horizon (5m, 15m, 1h, 1d), crypto price ladders, and everything else
by slug family (aec game winner, asc spread, tsc total, astatc player prop, atc soccer winner)
and league token. Every fill is classified from its slug; metadata coverage is reported per
bucket (fee, tick, times and outcomes come from fetched records where present).

Per fill: tick-rule taker side (sign of the last non-zero price change in the market; the maker
takes the opposite side). Tick-rule maker markouts at 1, 5 and 30 min against the last print at
or before t+h, or the settlement value once t+h is past the window end (when known). Maker P&L
at settlement from the long-side outcome. Roll spread per market. Jump exposure: a fill within
5 s before a 3c+ print-to-print move in the same market. In-play share: after gameStartTime.

Outcomes: BTC up/down from settled records ('record'); other crypto up/down windows from a
final-print proxy (last print in the window at 0.90 or more, or 0.10 or less; 'proxy'), only
for windows that ended inside the sample; sports from outcomePrices when fetched.
Clusters: game for sports, market otherwise. CIs: cluster-t of census/stats.py. Sides are
TICK-RULE (biased). Markouts are per contract from prints, not book mids.

Usage: uv run python -W ignore scripts/instrument_scan/bucket_scan.py [--out CSV]
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import polars as pl

from census.stats import cluster_t_ratio

ROOT = Path(__file__).resolve().parents[2]
FILLS = ROOT / "data" / "scan" / "tns_fills"
META = ROOT / "data" / "scan" / "slug_meta"
OUT = ROOT / "data" / "scan" / "out"
DATA = ROOT / "data" / "us"
DAYS = ["20261206", "20261207"]  # file names; each covers 17:00 ET previous day to 17:00 ET
NS = 1_000_000_000
HORIZONS_S = [5, 30, 60, 300, 1800]
JUMP = 0.03
PRE_JUMP_NS = 5 * NS
HORIZON_S = {"5m": 300, "15m": 900, "1h": 3600, "1d": 86400}
SPORTS_FAMILIES = {"aec": "game-winner", "asc": "spread", "tsc": "total",
                   "astatc": "player-prop", "atc": "soccer-winner", "aadc": "other-sports",
                   "aqc": "other-sports", "tec": "other-sports"}
FAM_RE = re.compile(r"^([a-z]+)-([a-z0-9]+)")
GAME_RE = re.compile(r"^((?:aec|asc|tsc|astatc|atc|tec|aadc|aqc)-[a-z0-9]+-[a-z0-9]+-[a-z0-9]+"
                     r"-\d{4}-\d{2}-\d{2})")
WIN_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})-(\d{4}|\d{2})z$")
UPDOWN_RE = re.compile(r"^cpc[a-z]*-[a-z]+-updown-(\d+[mhd])")


def _ns(s: str | None) -> int | None:
    if not s:
        return None
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * NS)


def _window_from_slug(slug: str) -> tuple[int | None, int | None]:
    """Start and end (ns) of an up/down window from its slug date and HHMMz or HHz token."""
    m_h = UPDOWN_RE.match(slug)
    m = WIN_RE.search(slug)
    if not m_h or not m or m_h.group(1) not in HORIZON_S:
        return None, None
    y, mo, d, t = m.groups()
    hh, mm = (int(t[:2]), int(t[2:])) if len(t) == 4 else (int(t), 0)
    s = int(datetime(int(y), int(mo), int(d), hh, mm, tzinfo=timezone.utc).timestamp()) * NS
    return s, s + HORIZON_S[m_h.group(1)] * NS


def load_meta() -> tuple[pl.DataFrame, pl.DataFrame]:
    rows = []
    for fp in sorted(META.glob("*.json")):
        j = json.loads(fp.read_text())
        m = j.get("market", j)
        try:
            op = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
        except (ValueError, TypeError):
            op = []
        resolved = m.get("status") == "MARKET_STATUS_RESOLVED"
        y = op[0] if (resolved and len(op) == 2 and set(op) <= {0.0, 1.0}) else None
        rows.append({
            "slug": fp.stem, "m_category": m.get("category") or None,
            "m_mtype": m.get("marketType") or None,
            "m_smt": m.get("sportsMarketTypeV2") or m.get("sportsMarketType") or None,
            "m_status": m.get("status") or None,
            "start_ns": _ns(m.get("startDate")), "end_ns": _ns(m.get("endDate")),
            "game_start_ns": _ns(m.get("gameStartTime")),
            "tick": float(m["orderPriceMinTickSize"]) if m.get("orderPriceMinTickSize") else None,
            "fee_coef": float(m["feeCoefficient"]) if m.get("feeCoefficient") else None,
            "m_y": y,
        })
    meta = pl.DataFrame(rows, infer_schema_length=None)
    btc = (pl.scan_parquet(str(DATA / "btc-*" / "markets" / "*" / "*.parquet"))
           .select("slug", "window_start", "window_end", "up_won", "tick", "fee_coefficient")
           .collect().unique("slug", keep="last"))
    btc = btc.select(
        "slug",
        (pl.col("window_start") * NS).alias("b_start"),
        (pl.col("window_end") * NS).alias("b_end"),
        pl.col("up_won").cast(pl.Float64).alias("b_y"),
        pl.col("tick").alias("b_tick"), pl.col("fee_coefficient").alias("b_fee"))
    return meta, btc


def classify(f: pl.DataFrame) -> pl.DataFrame:
    fam = f["slug"].map_elements(lambda s: (FAM_RE.match(s).group(1) if FAM_RE.match(s) else "?"),
                                 return_dtype=pl.String).alias("fam")
    lg = f["slug"].map_elements(lambda s: (FAM_RE.match(s).group(2) if FAM_RE.match(s) else "?"),
                                return_dtype=pl.String).alias("league")
    f = f.with_columns(fam, lg)
    h = pl.col("slug").str.extract(r"^cpc[a-z]*-[a-z]+-updown-(\d+[mhd])", 1)
    is_cpc = pl.col("slug").str.starts_with("cpc")
    is_cd = pl.col("slug").str.starts_with("crossd-")
    is_sp = pl.col("fam").is_in(list(SPORTS_FAMILIES))
    cat = (pl.when(is_cpc).then(pl.lit("crypto")).when(is_cd).then(pl.lit("hashed-crossd"))
           .when(is_sp).then(pl.lit("sports")).otherwise(pl.lit("other")))
    asset = pl.col("slug").str.extract(r"^cpc[a-z]*-([a-z]+)-", 1)
    sub = (pl.when(is_cpc & h.is_not_null()).then(pl.lit("updown-") + h + pl.lit("-") + asset)
           .when(is_cpc).then(pl.lit("ladder-") + asset)
           .when(is_cd).then(pl.lit("hashed"))
           .when(is_sp).then(pl.col("fam").replace_strict(SPORTS_FAMILIES, default="other-sports")
                             + pl.lit("/") + pl.col("league"))
           .otherwise(pl.col("fam") + pl.lit("/") + pl.col("league")))
    return f.with_columns(cat.alias("cat"), sub.alias("sub"))


def game_key(slug: str) -> str:
    if slug.startswith("cpc") or slug.startswith("crossd-"):
        return slug
    m = GAME_RE.match(slug)
    return m.group(1) if m else slug


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT / "bucket_summary.csv"))
    ap.add_argument("--min-fills", type=int, default=20, help="fills needed for a bucket row")
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)

    f = pl.concat([pl.read_parquet(FILLS / f"{d}.parquet") for d in DAYS]).sort(["slug", "ts_ns"])
    sample_end_ns = int(f["ts_ns"].max())
    meta, btc = load_meta()
    f = classify(f)
    f = f.join(meta, on="slug", how="left").join(btc, on="slug", how="left")
    win = [_window_from_slug(s) for s in f["slug"].unique().to_list()]
    sw = pl.DataFrame({"slug": f["slug"].unique().to_list(),
                       "s_start": [w[0] for w in win], "s_end": [w[1] for w in win]},
                      schema={"slug": pl.String, "s_start": pl.Int64, "s_end": pl.Int64})
    f = f.join(sw, on="slug", how="left")
    f = f.with_columns(
        pl.coalesce("end_ns", "b_end", "s_end").alias("end_ns"),
        pl.coalesce("start_ns", "b_start", "s_start").alias("start_ns"),
        pl.coalesce("tick", "b_tick").alias("tick"),
        pl.coalesce("fee_coef", "b_fee").alias("fee_coef"),
        pl.coalesce("m_y", "b_y").alias("y"),
    ).with_columns(
        pl.when(pl.col("y").is_not_null()).then(pl.lit("record")).otherwise(None).alias("y_src"),
        pl.col("m_category").is_not_null().alias("m_has"),
    )
    # final-print proxy outcome for crypto windows without a settled record
    lastp = (f.filter(pl.col("cat") == "crypto").sort("ts_ns").group_by("slug")
             .agg(pl.col("price").last().alias("lp"), pl.col("end_ns").first().alias("e")))
    lastp = lastp.with_columns(
        pl.when(pl.col("lp") >= 0.9).then(1.0).when(pl.col("lp") <= 0.1).then(0.0)
        .otherwise(None).alias("py"),
        ((pl.col("e").is_not_null()) & (pl.col("e") <= sample_end_ns)).alias("ended"))
    f = f.join(lastp.select("slug", "py", "ended"), on="slug", how="left")
    use_proxy = pl.col("y").is_null() & pl.col("py").is_not_null() & pl.col("ended").fill_null(False)
    f = f.with_columns(
        pl.when(use_proxy).then(pl.col("py")).otherwise(pl.col("y")).alias("y"),
        pl.when(use_proxy).then(pl.lit("proxy")).otherwise(pl.col("y_src")).alias("y_src"),
    )
    f = f.with_columns(pl.col("slug").map_elements(game_key, return_dtype=pl.String)
                       .alias("cluster"))

    # --- prints: price change, tick-rule taker sign (last non-zero change), maker sign
    f = f.sort(["slug", "ts_ns"])
    f = f.with_columns((pl.col("price") - pl.col("price").shift(1).over("slug")).alias("dp"))
    f = f.with_columns(
        pl.when(pl.col("dp") > 1e-9).then(1).when(pl.col("dp") < -1e-9).then(-1)
        .otherwise(None).alias("tick_sign"))
    f = f.with_columns(pl.col("tick_sign").fill_null(strategy="forward").over("slug"))
    f = f.with_columns((-pl.col("tick_sign")).alias("maker_sign"))

    # --- Roll spread per market (prices in $; reported in cents)
    f = f.with_columns(pl.col("dp").shift(1).over("slug").alias("dp_lag"))
    roll = (f.filter(pl.col("dp").is_not_null() & pl.col("dp_lag").is_not_null())
            .group_by("slug").agg(
                pl.len().alias("n_chg"),
                ((pl.col("dp") * pl.col("dp_lag")).mean()
                 - pl.col("dp").mean() * pl.col("dp_lag").mean()).alias("cov1")))
    roll = roll.with_columns(
        pl.when(pl.col("cov1") < 0).then(2 * (-pl.col("cov1")).sqrt() * 100)
        .otherwise(0.0).alias("roll_c"))
    f = f.join(roll.select("slug", "roll_c", "n_chg"), on="slug", how="left")

    # --- markouts: last print at or before t+h; settlement value once t+h is past the end
    f = f.with_row_index("rid")
    right = f.select("slug", pl.col("ts_ns").alias("target"), pl.col("price").alias("pq")).sort("target")
    for h in HORIZONS_S:
        left = (f.select("rid", "slug", "end_ns", "y", (pl.col("ts_ns") + h * NS).alias("target"))
                .sort("target"))
        j = left.join_asof(right, on="target", by="slug", strategy="backward")
        j = j.sort("rid").select("rid", pl.col("pq").alias(f"p{h}"))
        f = f.join(j, on="rid", how="left").sort(["slug", "ts_ns"])
        past_end = pl.col("end_ns").is_not_null() & (pl.col("ts_ns") + h * NS >= pl.col("end_ns"))
        p_h = pl.when(past_end & pl.col("y").is_not_null()).then(pl.col("y")).otherwise(pl.col(f"p{h}"))
        f = f.with_columns((pl.col("maker_sign") * (p_h - pl.col("price"))).alias(f"mk{h}"))
    f = f.with_columns((pl.col("maker_sign") * (pl.col("y") - pl.col("price"))).alias("settle_pnl"))

    # --- jump exposure: a 3c+ print-to-print move within 5 s after the fill, same market
    jumps = (f.filter((pl.col("dp").abs() >= JUMP) & pl.col("dp_lag").is_not_null())
             .select("slug", pl.col("ts_ns").alias("jump_ts")).sort("jump_ts"))
    nxt = (f.select("rid", "slug", "ts_ns").sort("ts_ns").join_asof(
        jumps, left_on="ts_ns", right_on="jump_ts", by="slug", strategy="forward")
        .sort("rid").select("rid", "jump_ts"))
    f = f.join(nxt, on="rid", how="left").sort(["slug", "ts_ns"])
    f = f.with_columns(
        ((pl.col("jump_ts") - pl.col("ts_ns")) <= PRE_JUMP_NS).fill_null(False).alias("pre_jump"),
        (pl.col("game_start_ns").is_not_null() & (pl.col("ts_ns") > pl.col("game_start_ns")))
        .fill_null(False).alias("in_play"),
    )
    f.drop("rid").write_parquet(OUT / "fills_annotated.parquet", compression="zstd")

    # --- bucket table (two trading days)
    days = 2.0
    rows = []
    for (cat, sub), g in f.group_by(["cat", "sub"]):
        if g.height < a.min_fills:
            continue
        nots = float(g["notional"].sum())
        tk = g["tick"].drop_nulls()
        fc = sorted(g["fee_coef"].drop_nulls().unique().to_list())
        row = {
            "cat": cat, "sub": sub, "markets": g["slug"].n_unique(),
            "games": g["cluster"].n_unique(), "usd_per_day": nots / days,
            "fills": g.height, "fills_per_hour": g.height / (24 * days),
            "contracts_per_fill_med": float(g["qty"].median()),
            "share_fills_le10": float((g["qty"] <= 10).mean()),
            "share_usd_fills_ge100": float(g.filter(pl.col("qty") >= 100)["notional"].sum()) / nots,
            "share_fills_p_le10_or_ge90": float(((g["price"] <= 0.1) | (g["price"] >= 0.9)).mean()),
            "meta_share_usd": float(g.filter(pl.col("m_has") | pl.col("tick").is_not_null())
                                    ["notional"].sum()) / nots,
            "tick_med": float(tk.median()) if tk.len() else None,
            "fee_coef": "/".join(f"{x:.4f}" for x in fc) if fc else None,
            "share_pre_jump_5s": float(g.filter(pl.col("pre_jump"))["notional"].sum()) / nots,
            "share_in_play": (float(g.filter(pl.col("in_play"))["notional"].sum()) / nots
                              if g["game_start_ns"].drop_nulls().len() else None),
            "outcome_share_usd": float(g.filter(pl.col("y").is_not_null())["notional"].sum()) / nots,
            "proxy_outcome_share_usd": float(g.filter(pl.col("y_src") == "proxy")["notional"].sum()) / nots,
        }
        life = (g.select((pl.col("end_ns") - pl.col("start_ns")).alias("l")).drop_nulls()["l"]
                / (3600 * NS))
        row["life_h_med"] = float(life.median()) if life.len() else None
        rk = g.group_by("slug").agg(pl.col("roll_c").first(), pl.len().alias("n"))
        rk = rk.filter(pl.col("n") >= a.min_fills)
        row["roll_c_med"] = float(rk["roll_c"].median()) if rk.height else None
        row["markets_roll"] = rk.height
        row["roll_zero_share"] = float((rk["roll_c"] == 0).mean()) if rk.height else None
        valid = g.filter(pl.col("maker_sign").is_not_null())
        for h in HORIZONS_S + ["settle"]:
            col = f"mk{h}" if h != "settle" else "settle_pnl"
            v = valid.filter(pl.col(col).is_not_null())
            if v.height < 2:
                row[f"mk_{h}_c"] = row[f"mk_{h}_lo"] = row[f"mk_{h}_hi"] = None
                row[f"mk_{h}_n"], row[f"mk_{h}_games"] = 0, 0
                continue
            cl = (v.with_columns((pl.col(col) * pl.col("qty")).alias("num"))
                  .group_by("cluster").agg(pl.col("num").sum(), pl.col("qty").sum()))
            th, lo, hi, _ = cluster_t_ratio(cl["num"].to_numpy(), cl["qty"].to_numpy())
            row[f"mk_{h}_c"], row[f"mk_{h}_lo"], row[f"mk_{h}_hi"] = 100 * th, 100 * lo, 100 * hi
            row[f"mk_{h}_n"], row[f"mk_{h}_games"] = v.height, cl.height
        rows.append(row)
    out = pl.DataFrame(rows, infer_schema_length=None).sort(["cat", "usd_per_day"], descending=[False, True])
    out.write_csv(a.out)
    with pl.Config(tbl_rows=300, tbl_cols=40, tbl_width_chars=300, float_precision=2):
        print(out.select("cat", "sub", "markets", "usd_per_day", "fills_per_hour",
                         "contracts_per_fill_med", "share_fills_le10", "roll_c_med", "tick_med",
                         "fee_coef", "meta_share_usd", "share_pre_jump_5s", "share_in_play",
                         "life_h_med"))
        print(out.select("cat", "sub", "mk_60_c", "mk_300_c", "mk_1800_c", "mk_settle_c",
                         "mk_settle_lo", "mk_settle_hi", "mk_settle_n", "mk_settle_games",
                         "outcome_share_usd", "proxy_outcome_share_usd"))
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
