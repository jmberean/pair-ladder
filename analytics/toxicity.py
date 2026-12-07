"""E7 toxicity signal evaluation pipeline (docs/plan_v2.md section 11 E7).

Evaluates whether strictly causal microstructure signals observed before a Polymarket US
maker fill predict 5-second and to-settlement maker markouts (and 1s / 30s diagnostics),
and whether skipping the worst adverse tail out of sample improves remaining-fill markout
by at least +0.1c/contract (the E7 decision rule).

Data sources used:
  - Polymarket US recorded data: Time & Sales (`tns`), settled `markets`, stream `trades`,
    `books`, and `raw_ws` (for `stats.sharesTraded` hidden-fill steps).
  - Coinbase Advanced Trade public data (`data/signals/coinbase/`): `BTC-USD` spot and
    `BIP-20DEC30-CDE` perp trades and ticker.

Important data conventions:
  - On Coinbase market_trades, `side` is the resting (maker) order's side:
    `side == "SELL"` means the taker BOUGHT (bullish, +1);
    `side == "BUY"` means the taker SOLD (bearish, -1).
  - On Polymarket US, every fill is in Up terms (`taker_buys_up == True` means taker
    bought Up / maker sold Up; `taker_buys_up == False` means taker sold Up / maker
    bought Up).
  - Every directional signal is aligned with the maker's fill side via
    `adverse = taker_sign * raw_bullish_signal` (where `taker_sign = +1` if
    `taker_buys_up` else `-1`), so positive values always predict NEGATIVE maker markout.
  - Strict causality: every signal uses only events with local receive time
    `recv_ms < fill_ms - lead_ms`, and for same-venue PM-US events also requires
    exchange time strictly earlier than the fill timestamp.
"""

from __future__ import annotations

import bisect
import gzip
import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl
from scipy.stats import norm

from census.us_data import day_bounds, load_prints
from census.us_sides import infer_sides
from recorder import tns as tns_mod
from recorder.store import Store

CB_SPOT_PRODUCT = "BTC-USD"
CB_PERP_PRODUCT = "BIP-20DEC30-CDE"

E7_THRESHOLD_C = 0.10
BOOK_MAX_AGE_MS = 2000
MARKOUT_BOOK_MAX_AGE_MS = 5000
TICKER_MAX_AGE_MS = 60_000

WINDOWS_PER_DAY = {"btc-5m": 288, "btc-15m": 96}


@dataclass(frozen=True)
class SignalSpec:
    name: str
    family: str
    directional: bool
    description: str


SIGNAL_SPECS: tuple[SignalSpec, ...] = (
    SignalSpec(
        "cb_spot_flow_1s",
        "cb_spot",
        True,
        "Coinbase BTC-USD signed taker imbalance over trailing 1s",
    ),
    SignalSpec(
        "cb_spot_flow_5s",
        "cb_spot",
        True,
        "Coinbase BTC-USD signed taker imbalance over trailing 5s",
    ),
    SignalSpec(
        "cb_spot_vol_1s",
        "cb_spot",
        True,
        "Coinbase BTC-USD signed log1p taker BTC volume over trailing 1s",
    ),
    SignalSpec(
        "cb_spot_vol_5s",
        "cb_spot",
        True,
        "Coinbase BTC-USD signed log1p taker BTC volume over trailing 5s",
    ),
    SignalSpec(
        "cb_perp_flow_1s",
        "cb_perp",
        True,
        "Coinbase BIP-20DEC30-CDE signed taker imbalance over trailing 1s",
    ),
    SignalSpec(
        "cb_perp_flow_5s",
        "cb_perp",
        True,
        "Coinbase BIP-20DEC30-CDE signed taker imbalance over trailing 5s",
    ),
    SignalSpec(
        "cb_perp_vol_5s",
        "cb_perp",
        True,
        "Coinbase BIP-20DEC30-CDE signed log1p taker contract volume over trailing 5s",
    ),
    SignalSpec(
        "perp_spot_basis_chg_5s",
        "cb_perp",
        True,
        "Coinbase perp-vs-spot mid basis change (bps) over trailing 5s",
    ),
    SignalSpec(
        "pm_trade_imb_1s",
        "pm_flow",
        True,
        "Polymarket US stream-trade signed imbalance over trailing 1s",
    ),
    SignalSpec(
        "pm_trade_imb_5s",
        "pm_flow",
        True,
        "Polymarket US stream-trade signed imbalance over trailing 5s",
    ),
    SignalSpec(
        "book_spread",
        "book_state",
        False,
        "Polymarket US top-of-book spread in cents (undirected)",
    ),
    SignalSpec(
        "book_touch_imb",
        "book_state",
        True,
        "Polymarket US top-of-book depth imbalance (bid_sz - ask_sz)/(bid_sz + ask_sz)",
    ),
    SignalSpec(
        "hidden_fill_5s",
        "hidden_fills",
        True,
        "Polymarket US hidden-fill signed imbalance over trailing 5s",
    ),
    SignalSpec(
        "hidden_fill_vol_5s",
        "hidden_fills",
        True,
        "Polymarket US hidden-fill signed log1p volume over trailing 5s",
    ),
)

SIGNAL_BY_NAME: dict[str, SignalSpec] = {s.name: s for s in SIGNAL_SPECS}
DIRECTIONAL_SIGNALS: tuple[str, ...] = tuple(s.name for s in SIGNAL_SPECS if s.directional)
ALL_SIGNALS: tuple[str, ...] = tuple(s.name for s in SIGNAL_SPECS)


# ---- Coinbase parsing & maker-side inversion ---------------------------------------------


def coinbase_taker_sign(side: str | None) -> float | None:
    """Invert Coinbase maker `side` into signed taker aggression (+1 buy, -1 sell).

    On Coinbase Advanced Trade `market_trades`, `side` is the resting (maker) order's
    side: "SELL" means a resting ask was lifted (taker bought -> +1.0); "BUY" means a
    resting bid was hit (taker sold -> -1.0). Unknown values return None.
    """
    if side == "SELL":
        return 1.0
    if side == "BUY":
        return -1.0
    return None


def prepare_coinbase_trades(cb_trades: pl.DataFrame) -> pl.DataFrame:
    """Attach `taker_sign` (+1.0 taker buy, -1.0 taker sell) using maker-side inversion."""
    if cb_trades.is_empty():
        return pl.DataFrame(
            schema={
                "recv_ms": pl.Int64,
                "ts_ns": pl.Int64,
                "product": pl.String,
                "size": pl.Float64,
                "taker_sign": pl.Float64,
            }
        )
    if "side" in cb_trades.columns:
        sign_expr = (
            pl.when(pl.col("side") == "SELL")
            .then(1.0)
            .when(pl.col("side") == "BUY")
            .then(-1.0)
            .otherwise(None)
        )
    elif "taker_buys" in cb_trades.columns:
        sign_expr = (
            pl.when(pl.col("taker_buys") == True)  # noqa: E712
            .then(1.0)
            .when(pl.col("taker_buys") == False)  # noqa: E712
            .then(-1.0)
            .otherwise(None)
        )
    else:
        raise ValueError("Coinbase trades frame must have 'side' or 'taker_buys'")

    cols = ["recv_ms", "product", "size", "taker_sign"]
    if "ts_ns" in cb_trades.columns:
        cols.insert(1, "ts_ns")
    return (
        cb_trades.with_columns(
            recv_ms=pl.col("recv_ms").cast(pl.Int64),
            size=pl.col("size").cast(pl.Float64),
            taker_sign=sign_expr.cast(pl.Float64),
        )
        .filter(
            pl.col("recv_ms").is_not_null()
            & pl.col("size").is_not_null()
            & (pl.col("size") > 0)
            & pl.col("taker_sign").is_not_null()
        )
        .select(cols)
        .sort("recv_ms")
    )


# ---- Hidden-fill step detection (matching scripts/hidden_fills.py) -----------------------


def _iso_ns(s: str | None) -> int | None:
    if not s:
        return None
    head, _, frac = s.rstrip("Z").partition(".")
    sec = int(datetime.fromisoformat(head + "+00:00").timestamp())
    return sec * 10**9 + int((frac + "000000000")[:9])


def _level_px(level: dict) -> float:
    return float(level["px"]["value"])


def touch_dir(a: tuple, b: tuple) -> float | None:
    """Signed touch change between consecutive book frames (scripts/hidden_fills.py).

    Frame tuple: (recv_ms, shares, set_ns, best_bid, bid_qty, best_ask, ask_qty).
    Returns +1.0 if ask shrank or moved up (buying Up), -1.0 if bid shrank or moved down
    (selling Up), or None if undetermined.
    """
    if a[5] is not None and (b[5] is None or b[5] > a[5] or (b[5] == a[5] and b[6] < a[6])):
        return 1.0
    if a[3] is not None and (b[3] is None or b[3] < a[3] or (b[3] == a[3] and b[4] < a[4])):
        return -1.0
    return None


def detect_hidden_fill_steps(
    frames_by_slug: dict[str, list[tuple]],
    prints_by_slug: dict[str, list[tuple]],
) -> pl.DataFrame:
    """Detect hidden-fill steps from raw book frames and stream prints.

    A hidden fill step occurs between consecutive frames `a`, `b` when:
      - `b.shares - a.shares > 1e-9` and both carry `lastTradeSetTime` (`set_ns`),
      - NO stream print falls in `(a.set_ns, b.set_ns]`,
      - `touch_dir(a, b)` gives a clear direction (+1.0 Up buy, -1.0 Up sell).

    Returns DataFrame[slug, recv_ms, set_ns, qty, direction].
    """
    rows: list[dict] = []
    for slug, fr_raw in frames_by_slug.items():
        if len(fr_raw) < 2:
            continue
        fr = sorted(fr_raw)
        pr = sorted(prints_by_slug.get(slug, []))
        pt = [p[0] for p in pr]
        for i in range(1, len(fr)):
            a, b = fr[i - 1], fr[i]
            d = b[1] - a[1]
            if d <= 1e-9 or a[2] is None or b[2] is None:
                continue
            inside = pr[bisect.bisect_right(pt, a[2]) : bisect.bisect_right(pt, b[2])]
            if inside:
                continue
            direction = touch_dir(a, b)
            if direction is None:
                continue
            rows.append(
                {
                    "slug": slug,
                    "recv_ms": int(b[0]),
                    "set_ns": int(b[2]),
                    "qty": float(d),
                    "direction": float(direction),
                }
            )
    schema = {
        "slug": pl.String,
        "recv_ms": pl.Int64,
        "set_ns": pl.Int64,
        "qty": pl.Float64,
        "direction": pl.Float64,
    }
    return (
        pl.DataFrame(rows, schema=schema).sort("recv_ms")
        if rows
        else pl.DataFrame(schema=schema)
    )


def load_raw_ws_hidden_fills(
    root: Path, days: list[str], product: str
) -> pl.DataFrame:
    """Parse `data/us/raw_ws/date=YYYY-MM-DD/*.jsonl.gz` and return hidden fill steps."""
    slug_needle = {"btc-5m": "btc-updown-5m", "btc-15m": "btc-updown-15m"}.get(product)
    if slug_needle is None:
        raise ValueError(f"unsupported product for raw_ws hidden fills: {product}")
    frames: dict[str, list[tuple]] = defaultdict(list)
    prints: dict[str, list[tuple]] = defaultdict(list)
    for day in days:
        day_dir = Path(root) / "us" / "raw_ws" / f"date={day}"
        if not day_dir.exists():
            continue
        for f in sorted(day_dir.glob("*.jsonl.gz")):
            try:
                with gzip.open(f, "rt") as fh:
                    for line in fh:
                        try:
                            r = json.loads(line)
                        except json.JSONDecodeError:
                            break
                        m = r.get("msg")
                        if not isinstance(m, dict):
                            continue
                        if "marketData" in m:
                            md = m["marketData"]
                            slug = md.get("marketSlug", "")
                            if slug_needle not in slug:
                                continue
                            s = md.get("stats") or {}
                            if "sharesTraded" not in s:
                                continue
                            bids, offs = md.get("bids") or [], md.get("offers") or []
                            bb = max(bids, key=_level_px) if bids else None
                            ba = min(offs, key=_level_px) if offs else None
                            frames[slug].append(
                                (
                                    int(r["recv_ms"]),
                                    float(s["sharesTraded"]),
                                    _iso_ns(s.get("lastTradeSetTime")),
                                    _level_px(bb) if bb else None,
                                    float(bb["qty"]) if bb else 0.0,
                                    _level_px(ba) if ba else None,
                                    float(ba["qty"]) if ba else 0.0,
                                )
                            )
                        elif "trade" in m:
                            t = m["trade"]
                            slug = t.get("marketSlug", "")
                            if slug_needle not in slug:
                                continue
                            t_ns = _iso_ns(t.get("tradeTime"))
                            if t_ns is None:
                                continue
                            prints[slug].append(
                                (t_ns, int(r["recv_ms"]), float(t["quantity"]["value"]))
                            )
            except (EOFError, FileNotFoundError):
                continue
    return detect_hidden_fill_steps(frames, prints)


# ---- Strictly causal signal builders -----------------------------------------------------


def trailing_signed_flow(
    event_recv_ms: np.ndarray,
    signed_vol: np.ndarray,
    abs_vol: np.ndarray,
    query_cutoff_ms: np.ndarray,
    window_ms: int,
    *,
    event_exch_ns: np.ndarray | None = None,
    query_exch_ns: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Strictly causal trailing-window imbalance and signed volume.

    Includes events satisfying:
      `query_cutoff_ms - window_ms <= event_recv_ms < query_cutoff_ms`
    and, when `event_exch_ns` and `query_exch_ns` are supplied, ALSO:
      `event_exch_ns < query_exch_ns`.

    Events must be sorted ascending by `event_recv_ms`.
    Returns `(imbalance, signed_volume)` arrays matching `query_cutoff_ms`.
    """
    n_q = len(query_cutoff_ms)
    if n_q == 0:
        return np.empty(0, dtype=float), np.empty(0, dtype=float)
    n_e = len(event_recv_ms)
    if n_e == 0:
        return np.zeros(n_q, dtype=float), np.zeros(n_q, dtype=float)

    ev_ms = np.asarray(event_recv_ms, dtype=np.int64)
    sv = np.asarray(signed_vol, dtype=float)
    av = np.asarray(abs_vol, dtype=float)
    q_ms = np.asarray(query_cutoff_ms, dtype=np.int64)

    # Prefix sums for O(log N) range sum queries
    cs_s = np.empty(n_e + 1, dtype=float)
    cs_a = np.empty(n_e + 1, dtype=float)
    cs_s[0] = 0.0
    cs_a[0] = 0.0
    np.cumsum(sv, out=cs_s[1:])
    np.cumsum(av, out=cs_a[1:])

    hi = np.searchsorted(ev_ms, q_ms, side="left")
    lo = np.searchsorted(ev_ms, q_ms - window_ms, side="left")

    sum_s = cs_s[hi] - cs_s[lo]
    sum_a = cs_a[hi] - cs_a[lo]

    if event_exch_ns is not None and query_exch_ns is not None:
        ev_ns = np.asarray(event_exch_ns, dtype=np.int64)
        q_ns = np.asarray(query_exch_ns, dtype=np.int64)
        # Guard against rare clock-offset cases where an event with recv_ms < cutoff
        # still had exchange timestamp >= fill exchange timestamp.
        # Compute running prefix max of event_exch_ns to skip clean queries in O(1).
        prefix_max_ns = np.maximum.accumulate(ev_ns)
        need_check = np.nonzero((hi > lo) & (prefix_max_ns[np.maximum(hi - 1, 0)] >= q_ns))[0]
        for idx in need_check:
            a_i, b_i = int(lo[idx]), int(hi[idx])
            mask = ev_ns[a_i:b_i] < q_ns[idx]
            if not np.all(mask):
                sum_s[idx] = float(sv[a_i:b_i][mask].sum())
                sum_a[idx] = float(av[a_i:b_i][mask].sum())

    imb = np.where(sum_a > 0.0, sum_s / np.where(sum_a > 0.0, sum_a, 1.0), 0.0)
    return imb, sum_s


def causal_perp_spot_basis_chg(
    cb_ticker: pl.DataFrame,
    query_cutoff_ms: np.ndarray,
    *,
    window_ms: int = 5000,
    max_age_ms: int = TICKER_MAX_AGE_MS,
) -> np.ndarray:
    """Strictly causal trailing change in perp-vs-spot mid basis (bps).

    `basis_bps(t) = (perp_mid(t) - spot_mid(t)) / spot_mid(t) * 10_000`, using only
    ticker frames with `recv_ms < t` (at `t = query_cutoff_ms` and `t - window_ms`).
    Returns NaN if either product is missing or older than `max_age_ms`.
    """
    n_q = len(query_cutoff_ms)
    out = np.full(n_q, np.nan, dtype=float)
    if n_q == 0 or cb_ticker.is_empty():
        return out

    def _extract(prod: str) -> tuple[np.ndarray, np.ndarray]:
        sub = (
            cb_ticker.filter(
                (pl.col("product") == prod)
                & pl.col("recv_ms").is_not_null()
                & pl.col("best_bid").is_not_null()
                & pl.col("best_ask").is_not_null()
                & (pl.col("best_bid") > 0)
                & (pl.col("best_ask") > 0)
            )
            .with_columns(mid=(pl.col("best_bid") + pl.col("best_ask")) / 2.0)
            .sort("recv_ms")
        )
        return sub["recv_ms"].to_numpy().astype(np.int64), sub["mid"].to_numpy().astype(float)

    s_ms, s_mid = _extract(CB_SPOT_PRODUCT)
    p_ms, p_mid = _extract(CB_PERP_PRODUCT)
    if len(s_ms) == 0 or len(p_ms) == 0:
        return out

    q_now = np.asarray(query_cutoff_ms, dtype=np.int64)
    q_prev = q_now - window_ms

    def _lookup(t_arr: np.ndarray, m_arr: np.ndarray, q_arr: np.ndarray) -> np.ndarray:
        idx = np.searchsorted(t_arr, q_arr, side="left") - 1
        ok = idx >= 0
        safe_idx = np.where(ok, idx, 0)
        age_ok = ok & ((q_arr - t_arr[safe_idx]) <= max_age_ms)
        return np.where(age_ok, m_arr[safe_idx], np.nan)

    s_now = _lookup(s_ms, s_mid, q_now)
    s_old = _lookup(s_ms, s_mid, q_prev)
    p_now = _lookup(p_ms, p_mid, q_now)
    p_old = _lookup(p_ms, p_mid, q_prev)

    basis_now = (p_now - s_now) / s_now * 10_000.0
    basis_old = (p_old - s_old) / s_old * 10_000.0
    return basis_now - basis_old


def _signed_log1p(x: np.ndarray) -> np.ndarray:
    """Monotonic odd compression `sign(x) * log1p(|x|)` for heavy-tailed signed volume."""
    a = np.asarray(x, dtype=float)
    return np.sign(a) * np.log1p(np.abs(a))


def align_adverse(
    raw_signal: np.ndarray, taker_buys_up: np.ndarray, *, directional: bool = True
) -> np.ndarray:
    """Align a bullish-signed signal with maker fill exposure.

    If `taker_buys_up == True` (maker sold Up), bullish (+) is adverse (+).
    If `taker_buys_up == False` (maker bought Up), bearish (-) is adverse (+).
    Non-directional signals (e.g. spread) are returned unchanged.
    """
    arr = np.asarray(raw_signal, dtype=float)
    if not directional:
        return arr.copy()
    taker_sign = np.where(np.asarray(taker_buys_up, dtype=bool), 1.0, -1.0)
    return taker_sign * arr


# ---- Markouts & feature table construction -----------------------------------------------


def compute_book_markouts(
    fills: pl.DataFrame,
    books: pl.DataFrame,
    *,
    horizons: tuple[int, ...] = (1, 5, 30),
    max_age_ms: int = MARKOUT_BOOK_MAX_AGE_MS,
) -> pl.DataFrame:
    """Attach maker markouts (cents/contract) at each horizon and to settlement.

    - `mo_settle_c = maker_sign * (up_won - price) * 100`
    - `mo_{h}s_c = maker_sign * (p_ref(fill_ms + h*1000) - price) * 100`, where `p_ref`
      is the latest open book mid with `server_ms <= t + h*1000` (within `max_age_ms`),
      or `up_won` once `t + h*1000 >= window_end * 1000`.
    """
    if fills.is_empty():
        extra = [pl.lit(None, dtype=pl.Float64).alias("mo_settle_c")]
        extra += [pl.lit(None, dtype=pl.Float64).alias(f"mo_{h}s_c") for h in horizons]
        return fills.with_columns(extra)

    maker_sign = pl.when(pl.col("taker_buys_up")).then(-1.0).otherwise(1.0)
    out = fills.with_columns(
        _row_id=pl.int_range(pl.len()),
        mo_settle_c=(maker_sign * (pl.col("up_won").cast(pl.Float64) - pl.col("price")) * 100.0),
    )

    if books.is_empty():
        return out.with_columns(
            [
                pl.when(pl.col("fill_ms") + h * 1000 >= pl.col("window_end") * 1000)
                .then(pl.col("mo_settle_c"))
                .otherwise(None)
                .alias(f"mo_{h}s_c")
                for h in horizons
            ]
        ).drop("_row_id")

    b_mid = (
        books.filter(
            pl.col("server_ms").is_not_null()
            & pl.col("best_bid").is_not_null()
            & pl.col("best_ask").is_not_null()
        )
        .select(
            "slug",
            pl.col("server_ms").cast(pl.Int64),
            _mid=((pl.col("best_bid") + pl.col("best_ask")) / 2.0),
        )
        .sort("server_ms")
    )

    for h in horizons:
        tgt_col = f"_tgt_{h}"
        out = out.with_columns((pl.col("fill_ms") + h * 1000).alias(tgt_col)).sort(tgt_col)
        out = out.join_asof(
            b_mid.rename({"server_ms": "_srv_h", "_mid": "_mid_h"}),
            left_on=tgt_col,
            right_on="_srv_h",
            by="slug",
            strategy="backward",
            check_sortedness=False,
        )
        ended = pl.col(tgt_col) >= pl.col("window_end") * 1000
        fresh = pl.col("_srv_h").is_not_null() & (
            (pl.col(tgt_col) - pl.col("_srv_h")) <= max_age_ms
        )
        p_ref = (
            pl.when(ended)
            .then(pl.col("up_won").cast(pl.Float64))
            .when(fresh)
            .then(pl.col("_mid_h"))
            .otherwise(None)
        )
        m_sign = pl.when(pl.col("taker_buys_up")).then(-1.0).otherwise(1.0)
        out = out.with_columns(
            (m_sign * (p_ref - pl.col("price")) * 100.0).alias(f"mo_{h}s_c")
        ).drop(tgt_col, "_srv_h", "_mid_h")

    return out.sort("_row_id").drop("_row_id")


def build_feature_table(
    fills: pl.DataFrame,
    books: pl.DataFrame,
    pm_prints: pl.DataFrame,
    cb_trades: pl.DataFrame,
    cb_ticker: pl.DataFrame,
    hidden_steps: pl.DataFrame,
    *,
    lead_ms: int = 0,
    e2_only: bool = True,
    max_abs_moneyness: float = 0.30,
    min_seconds_left: float = 15.0,
    book_max_age_ms: int = BOOK_MAX_AGE_MS,
    horizons: tuple[int, ...] = (1, 5, 30),
    require_cb_overlap: bool = True,
) -> pl.DataFrame:
    """Build strictly causal E7 signal + markout feature table for sided fills.

    `fills` columns required:
      slug, window_start, window_end, up_won, ts_ns, price, qty, taker_buys_up
      (optional: side_source).
    """
    if fills.is_empty():
        return pl.DataFrame()

    df = fills.filter(
        pl.col("taker_buys_up").is_not_null()
        & pl.col("up_won").is_not_null()
        & pl.col("qty").is_not_null()
        & (pl.col("qty") > 0)
    ).with_columns(
        ts_ns=pl.col("ts_ns").cast(pl.Int64),
        fill_ms=(pl.col("ts_ns").cast(pl.Int64) // 1_000_000),
    )
    if "side_source" not in df.columns:
        df = df.with_columns(side_source=pl.lit("unknown"))

    # Restrict to overlap where Coinbase signals are live (with 5s warmup)
    cb_tr = prepare_coinbase_trades(cb_trades)
    if require_cb_overlap and not cb_tr.is_empty():
        cb_min = int(cb_tr["recv_ms"].min()) + 5000
        cb_max = int(cb_tr["recv_ms"].max())
        df = df.filter((pl.col("fill_ms") - lead_ms >= cb_min) & (pl.col("fill_ms") <= cb_max))

    if df.is_empty():
        return pl.DataFrame()

    # Join strictly causal venue book: recv_ms < fill_ms - lead_ms AND server_ms < fill_ms
    b_open = books
    if not b_open.is_empty() and "state" in b_open.columns:
        b_open = b_open.filter(pl.col("state") == "MARKET_STATE_OPEN")
    b_clean = (
        b_open.filter(
            pl.col("recv_ms").is_not_null()
            & pl.col("server_ms").is_not_null()
            & pl.col("best_bid").is_not_null()
            & pl.col("best_ask").is_not_null()
        )
        .select(
            "slug",
            b_recv_ms=pl.col("recv_ms").cast(pl.Int64),
            b_server_ms=pl.col("server_ms").cast(pl.Int64),
            best_bid=pl.col("best_bid").cast(pl.Float64),
            best_ask=pl.col("best_ask").cast(pl.Float64),
            bid_size=pl.col("bid_size").cast(pl.Float64)
            if "bid_size" in b_open.columns
            else pl.lit(0.0),
            ask_size=pl.col("ask_size").cast(pl.Float64)
            if "ask_size" in b_open.columns
            else pl.lit(0.0),
        )
        .with_columns(b_join_ms=pl.col("b_recv_ms") + 1)
        .sort("b_join_ms")
    )

    df = df.with_columns(cutoff_ms=pl.col("fill_ms") - lead_ms).sort("cutoff_ms")
    if not b_clean.is_empty():
        df = df.join_asof(
            b_clean,
            left_on="cutoff_ms",
            right_on="b_join_ms",
            by="slug",
            strategy="backward",
            check_sortedness=False,
        ).drop("b_join_ms")
    else:
        df = df.with_columns(
            b_recv_ms=pl.lit(None, dtype=pl.Int64),
            b_server_ms=pl.lit(None, dtype=pl.Int64),
            best_bid=pl.lit(None, dtype=pl.Float64),
            best_ask=pl.lit(None, dtype=pl.Float64),
            bid_size=pl.lit(None, dtype=pl.Float64),
            ask_size=pl.lit(None, dtype=pl.Float64),
        )

    df = df.with_columns(
        book_age_ms=pl.col("cutoff_ms") - pl.col("b_recv_ms"),
        mid=(pl.col("best_bid") + pl.col("best_ask")) / 2.0,
        time_left_s=(
            pl.col("window_end").cast(pl.Float64) - pl.col("fill_ms").cast(pl.Float64) / 1000.0
        ),
    ).filter(
        pl.col("b_recv_ms").is_not_null()
        & (pl.col("book_age_ms") >= 1)
        & (pl.col("book_age_ms") <= book_max_age_ms)
        & (pl.col("b_server_ms") < pl.col("fill_ms"))
    )

    if e2_only:
        df = df.filter(
            ((pl.col("mid") - 0.5).abs() < max_abs_moneyness)
            & (pl.col("time_left_s") > min_seconds_left)
            & (pl.col("fill_ms") >= pl.col("window_start") * 1000)
        )

    if df.is_empty():
        return pl.DataFrame()

    df = df.sort("window_start", "ts_ns")
    n = df.height
    cutoff_ms = df["cutoff_ms"].to_numpy().astype(np.int64)
    fill_ns = df["ts_ns"].to_numpy().astype(np.int64)
    taker_buys_up = df["taker_buys_up"].to_numpy().astype(bool)
    slugs = df["slug"].to_numpy()

    # 1. Coinbase BTC-USD spot flow (1s, 5s)
    spot_tr = cb_tr.filter(pl.col("product") == CB_SPOT_PRODUCT).sort("recv_ms")
    s_recv = spot_tr["recv_ms"].to_numpy().astype(np.int64)
    s_sz = spot_tr["size"].to_numpy().astype(float)
    s_sv = s_sz * spot_tr["taker_sign"].to_numpy().astype(float)
    raw_cb_spot_flow_1s, raw_cb_spot_vol_1s = trailing_signed_flow(
        s_recv, s_sv, s_sz, cutoff_ms, 1000
    )
    raw_cb_spot_flow_5s, raw_cb_spot_vol_5s = trailing_signed_flow(
        s_recv, s_sv, s_sz, cutoff_ms, 5000
    )

    # 2. Coinbase BIP-20DEC30-CDE perp flow (1s, 5s) + perp-spot basis change (5s)
    perp_tr = cb_tr.filter(pl.col("product") == CB_PERP_PRODUCT).sort("recv_ms")
    p_recv = perp_tr["recv_ms"].to_numpy().astype(np.int64)
    p_sz = perp_tr["size"].to_numpy().astype(float)
    p_sv = p_sz * perp_tr["taker_sign"].to_numpy().astype(float)
    raw_cb_perp_flow_1s, _ = trailing_signed_flow(p_recv, p_sv, p_sz, cutoff_ms, 1000)
    raw_cb_perp_flow_5s, raw_cb_perp_vol_5s = trailing_signed_flow(
        p_recv, p_sv, p_sz, cutoff_ms, 5000
    )
    raw_basis_chg_5s = causal_perp_spot_basis_chg(cb_ticker, cutoff_ms, window_ms=5000)

    # 3. Polymarket US stream-trade signed imbalance (1s, 5s) — per slug, strictly causal
    raw_pm_imb_1s = np.zeros(n, dtype=float)
    raw_pm_imb_5s = np.zeros(n, dtype=float)
    if not pm_prints.is_empty():
        pr_clean = pm_prints.filter(
            pl.col("recv_ms").is_not_null()
            & pl.col("taker_buys_up").is_not_null()
            & pl.col("qty").is_not_null()
            & (pl.col("qty") > 0)
        )
        t_ns_col = (
            pl.coalesce(
                pl.col("trade_ns").cast(pl.Int64),
                pl.col("trade_ms").cast(pl.Int64) * 1_000_000,
            )
            if "trade_ns" in pr_clean.columns
            else pl.col("trade_ms").cast(pl.Int64) * 1_000_000
        )
        pr_clean = pr_clean.with_columns(
            recv_ms=pl.col("recv_ms").cast(pl.Int64),
            exch_ns=t_ns_col,
            sign=pl.when(pl.col("taker_buys_up")).then(1.0).otherwise(-1.0),
            qty=pl.col("qty").cast(pl.Float64),
        ).sort("recv_ms")
        pr_by_slug = {k[0]: v for k, v in pr_clean.partition_by("slug", as_dict=True).items()}
        for sl in np.unique(slugs):
            sub_pr = pr_by_slug.get(str(sl))
            if sub_pr is None or sub_pr.is_empty():
                continue
            idx = np.nonzero(slugs == sl)[0]
            ev_r = sub_pr["recv_ms"].to_numpy().astype(np.int64)
            ev_n = sub_pr["exch_ns"].to_numpy().astype(np.int64)
            av = sub_pr["qty"].to_numpy().astype(float)
            sv = av * sub_pr["sign"].to_numpy().astype(float)
            raw_pm_imb_1s[idx], _ = trailing_signed_flow(
                ev_r, sv, av, cutoff_ms[idx], 1000, event_exch_ns=ev_n, query_exch_ns=fill_ns[idx]
            )
            raw_pm_imb_5s[idx], _ = trailing_signed_flow(
                ev_r, sv, av, cutoff_ms[idx], 5000, event_exch_ns=ev_n, query_exch_ns=fill_ns[idx]
            )

    # 4. Venue book spread (cents) & top-of-book depth imbalance
    best_bid = df["best_bid"].to_numpy().astype(float)
    best_ask = df["best_ask"].to_numpy().astype(float)
    bid_sz = df["bid_size"].fill_null(0.0).to_numpy().astype(float)
    ask_sz = df["ask_size"].fill_null(0.0).to_numpy().astype(float)
    raw_book_spread = (best_ask - best_bid) * 100.0
    tot_sz = bid_sz + ask_sz
    raw_book_touch_imb = np.where(
        tot_sz > 0.0, (bid_sz - ask_sz) / np.where(tot_sz > 0.0, tot_sz, 1.0), 0.0
    )

    # 5. Hidden-fill flow (5s) — per slug, strictly causal
    raw_hf_imb_5s = np.zeros(n, dtype=float)
    raw_hf_vol_5s = np.zeros(n, dtype=float)
    if not hidden_steps.is_empty():
        hf_by_slug = {
            k[0]: v.sort("recv_ms")
            for k, v in hidden_steps.partition_by("slug", as_dict=True).items()
        }
        for sl in np.unique(slugs):
            sub_hf = hf_by_slug.get(str(sl))
            if sub_hf is None or sub_hf.is_empty():
                continue
            idx = np.nonzero(slugs == sl)[0]
            ev_r = sub_hf["recv_ms"].to_numpy().astype(np.int64)
            ev_n = sub_hf["set_ns"].to_numpy().astype(np.int64)
            av = sub_hf["qty"].to_numpy().astype(float)
            sv = av * sub_hf["direction"].to_numpy().astype(float)
            raw_hf_imb_5s[idx], raw_hf_vol_5s[idx] = trailing_signed_flow(
                ev_r, sv, av, cutoff_ms[idx], 5000, event_exch_ns=ev_n, query_exch_ns=fill_ns[idx]
            )

    raw_map = {
        "cb_spot_flow_1s": raw_cb_spot_flow_1s,
        "cb_spot_flow_5s": raw_cb_spot_flow_5s,
        "cb_spot_vol_1s": _signed_log1p(raw_cb_spot_vol_1s),
        "cb_spot_vol_5s": _signed_log1p(raw_cb_spot_vol_5s),
        "cb_perp_flow_1s": raw_cb_perp_flow_1s,
        "cb_perp_flow_5s": raw_cb_perp_flow_5s,
        "cb_perp_vol_5s": _signed_log1p(raw_cb_perp_vol_5s),
        "perp_spot_basis_chg_5s": raw_basis_chg_5s,
        "pm_trade_imb_1s": raw_pm_imb_1s,
        "pm_trade_imb_5s": raw_pm_imb_5s,
        "book_spread": raw_book_spread,
        "book_touch_imb": raw_book_touch_imb,
        "hidden_fill_5s": raw_hf_imb_5s,
        "hidden_fill_vol_5s": _signed_log1p(raw_hf_vol_5s),
    }

    aligned_cols = [
        pl.Series(
            name,
            align_adverse(
                raw_map[name], taker_buys_up, directional=SIGNAL_BY_NAME[name].directional
            ),
            dtype=pl.Float64,
        )
        for name in ALL_SIGNALS
    ]
    df = df.with_columns(aligned_cols)
    return compute_book_markouts(df, b_open, horizons=horizons)


# ---- Window-clustered inference & out-of-sample evaluation -------------------------------


@dataclass(frozen=True)
class UnivariateResult:
    signal: str
    family: str
    target: str
    n_fills: int
    n_windows: int
    contracts: float
    nonzero_share: float
    corr: float
    beta_raw: float
    beta_1sd: float
    se_1sd: float
    t_stat: float


def univariate_predictability(
    df: pl.DataFrame, signal: str, target: str
) -> UnivariateResult:
    """Contract-weighted univariate regression of `target` markout on `signal` with
    window-clustered (Liang-Zeger sandwich) standard errors."""
    spec = SIGNAL_BY_NAME[signal]
    sub = df.select("window_start", "qty", signal, target).filter(
        pl.col(signal).is_not_null()
        & pl.col(signal).is_not_nan()
        & pl.col(target).is_not_null()
        & pl.col(target).is_not_nan()
        & pl.col("qty").is_not_null()
        & (pl.col("qty") > 0)
    )
    nan = float("nan")
    if sub.is_empty():
        return UnivariateResult(
            signal, spec.family, target, 0, 0, 0.0, nan, nan, nan, nan, nan, nan
        )

    w = sub["qty"].to_numpy().astype(float)
    x = sub[signal].to_numpy().astype(float)
    y = sub[target].to_numpy().astype(float)
    win = sub["window_start"].to_numpy()
    uniq_w, inv = np.unique(win, return_inverse=True)
    g_count = len(uniq_w)
    w_sum = float(w.sum())
    nz_share = float(w[np.abs(x) > 1e-12].sum() / w_sum) if w_sum > 0 else nan

    mx = float(np.sum(w * x) / w_sum)
    my = float(np.sum(w * y) / w_sum)
    dx = x - mx
    dy = y - my
    vx = float(np.sum(w * dx * dx) / w_sum)
    vy = float(np.sum(w * dy * dy) / w_sum)
    if vx <= 1e-18 or g_count < 2:
        return UnivariateResult(
            signal, spec.family, target, sub.height, g_count, w_sum, nz_share,
            nan, nan, nan, nan, nan,
        )

    cov_xy = float(np.sum(w * dx * dy) / w_sum)
    sd_x = float(np.sqrt(vx))
    corr = cov_xy / float(np.sqrt(vx * vy)) if vy > 1e-18 else nan
    beta_raw = cov_xy / vx
    beta_1sd = beta_raw * sd_x

    # Standardized design matrix Z = [1, (x - mx) / sd_x] -> Z^T W Z = diag(w_sum, w_sum)
    z = dx / sd_x
    resid = dy - beta_1sd * z
    # Liang-Zeger sandwich SE on cluster scores u_g = sum_{i in g} w_i * resid_i * z_i
    u_g = np.bincount(inv, weights=w * resid * z, minlength=g_count)
    se_sandwich = float(np.sqrt(g_count / (g_count - 1) * np.sum(u_g * u_g)) / w_sum)

    # Guard against single-cluster high-leverage sandwich SE collapse using fast
    # window-clustered bootstrap over per-window sufficient statistics.
    qw = np.bincount(inv, weights=w, minlength=g_count)
    wx = np.bincount(inv, weights=w * x, minlength=g_count)
    wy = np.bincount(inv, weights=w * y, minlength=g_count)
    wxx = np.bincount(inv, weights=w * x * x, minlength=g_count)
    wxy = np.bincount(inv, weights=w * x * y, minlength=g_count)
    rng = np.random.default_rng(42)
    b_idx = rng.integers(0, g_count, size=(1000, g_count))
    bw = qw[b_idx].sum(axis=1)
    bmx = wx[b_idx].sum(axis=1) / bw
    bmy = wy[b_idx].sum(axis=1) / bw
    bvx = wxx[b_idx].sum(axis=1) / bw - bmx * bmx
    bcov = wxy[b_idx].sum(axis=1) / bw - bmx * bmy
    ok = bvx > 1e-18
    se_boot = (
        float(np.std(bcov[ok] / np.sqrt(bvx[ok]), ddof=1))
        if int(ok.sum()) >= 20
        else se_sandwich
    )
    se_1sd = max(se_sandwich, se_boot)
    t_stat = beta_1sd / se_1sd if se_1sd > 0 else nan

    return UnivariateResult(
        signal=signal,
        family=spec.family,
        target=target,
        n_fills=sub.height,
        n_windows=g_count,
        contracts=w_sum,
        nonzero_share=nz_share,
        corr=float(corr),
        beta_raw=float(beta_raw),
        beta_1sd=float(beta_1sd),
        se_1sd=se_1sd,
        t_stat=float(t_stat),
    )


def weighted_quantile(values: np.ndarray, weights: np.ndarray, q: float) -> float:
    """Contract-weighted quantile in [0, 1]."""
    v = np.asarray(values, dtype=float)
    w = np.asarray(weights, dtype=float)
    ok = np.isfinite(v) & np.isfinite(w) & (w > 0)
    if not np.any(ok):
        return float("nan")
    v, w = v[ok], w[ok]
    order = np.argsort(v, kind="mergesort")
    v, w = v[order], w[order]
    cdf = np.cumsum(w) / np.sum(w)
    return float(v[min(int(np.searchsorted(cdf, q, side="left")), len(v) - 1)])


def chronological_window_folds(
    window_starts: np.ndarray, n_folds: int = 5
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Split unique chronological windows into contiguous non-overlapping folds.

    Returns list of (train_windows, test_windows).
    """
    uniq = np.sort(np.unique(window_starts))
    n_w = len(uniq)
    if n_w < 2:
        return []
    k = min(max(2, n_folds), n_w)
    blocks = np.array_split(uniq, k)
    folds = []
    for i in range(k):
        test_w = blocks[i]
        train_w = np.concatenate([blocks[j] for j in range(k) if j != i])
        folds.append((train_w, test_w))
    return folds


def paired_window_lift_bootstrap(
    window_starts: np.ndarray,
    qty: np.ndarray,
    markout_c: np.ndarray,
    keep_mask: np.ndarray,
    *,
    reps: int = 2000,
    seed: int = 42,
) -> dict[str, float]:
    """Paired window-clustered bootstrap for markout lift (kept_edge - base_edge, c/contract).

    Resampling windows once per draw pairs `kept` and `all` inside each window so shared
    window-outcome variance cancels properly.
    """
    win = np.asarray(window_starts)
    w = np.asarray(qty, dtype=float)
    y = np.asarray(markout_c, dtype=float)
    keep = np.asarray(keep_mask, dtype=bool)
    uniq_w, inv = np.unique(win, return_inverse=True)
    n_w = len(uniq_w)

    q_all = np.bincount(inv, weights=w, minlength=n_w)
    p_all = np.bincount(inv, weights=w * y, minlength=n_w)
    q_kept = np.bincount(inv, weights=np.where(keep, w, 0.0), minlength=n_w)
    p_kept = np.bincount(inv, weights=np.where(keep, w * y, 0.0), minlength=n_w)
    q_skip = q_all - q_kept
    p_skip = p_all - p_kept

    tot_all = float(q_all.sum())
    tot_kept = float(q_kept.sum())
    tot_skip = float(q_skip.sum())
    nan = float("nan")

    if tot_all <= 0 or tot_kept <= 0:
        return {
            "n_windows": float(n_w),
            "contracts_all": tot_all,
            "contracts_kept": tot_kept,
            "skipped_share": nan,
            "base_edge_c": nan,
            "kept_edge_c": nan,
            "skipped_edge_c": nan,
            "lift_c": nan,
            "se_lift_c": nan,
            "lo_c": nan,
            "hi_c": nan,
            "t_lift": nan,
        }

    base_edge = float(p_all.sum() / tot_all)
    kept_edge = float(p_kept.sum() / tot_kept)
    skip_edge = float(p_skip.sum() / tot_skip) if tot_skip > 0 else nan
    lift = kept_edge - base_edge

    # Delta-method paired window-clustered SE:
    # lift = P_kept/Q_kept - P_all/Q_all; linearized influence per window w is:
    #   psi_w = (p_kept_w - kept_edge * q_kept_w) / Q_kept - (p_all_w - base_edge * q_all_w) / Q_all
    if n_w >= 2:
        psi = (p_kept - kept_edge * q_kept) / tot_kept - (p_all - base_edge * q_all) / tot_all
        se_delta = float(np.sqrt(n_w / (n_w - 1) * np.sum(psi * psi)))
    else:
        se_delta = nan

    lo = hi = nan
    if n_w >= 2 and reps > 0:
        rng = np.random.default_rng(seed)
        idx = rng.integers(0, n_w, size=(reps, n_w))
        bs_qa = q_all[idx].sum(axis=1)
        bs_qk = q_kept[idx].sum(axis=1)
        ok = (bs_qa > 0) & (bs_qk > 0)
        if np.any(ok):
            bs_lift = (
                p_kept[idx].sum(axis=1)[ok] / bs_qk[ok]
                - p_all[idx].sum(axis=1)[ok] / bs_qa[ok]
            )
            lo, hi = (float(x) for x in np.percentile(bs_lift, [2.5, 97.5]))

    t_lift = lift / se_delta if (np.isfinite(se_delta) and se_delta > 0) else nan
    return {
        "n_windows": float(n_w),
        "contracts_all": tot_all,
        "contracts_kept": tot_kept,
        "skipped_share": float(1.0 - tot_kept / tot_all),
        "base_edge_c": base_edge,
        "kept_edge_c": kept_edge,
        "skipped_edge_c": skip_edge,
        "lift_c": lift,
        "se_lift_c": se_delta,
        "lo_c": lo,
        "hi_c": hi,
        "t_lift": float(t_lift),
    }


def power_windows_for_lift(
    se_lift_c: float,
    n_windows: int,
    *,
    target_lift_c: float = E7_THRESHOLD_C,
    alpha: float = 0.05,
    power: float = 0.80,
) -> float:
    """Windows required to detect `target_lift_c` (c/contract) at (alpha, power)."""
    if not np.isfinite(se_lift_c) or se_lift_c <= 0 or n_windows < 2 or target_lift_c <= 0:
        return float("nan")
    sigma_w = se_lift_c * np.sqrt(n_windows)
    z = float(norm.ppf(1.0 - alpha / 2.0) + norm.ppf(power))
    return float((z * sigma_w / target_lift_c) ** 2)


@dataclass(frozen=True)
class FilterResult:
    signal: str
    family: str
    target: str
    skip_target: float
    n_windows: int
    n_fills: int
    contracts_all: float
    contracts_kept: float
    skipped_share: float
    base_edge_c: float
    kept_edge_c: float
    skipped_edge_c: float
    lift_c: float
    se_lift_c: float
    lo_c: float
    hi_c: float
    t_lift: float
    passes_e7: bool
    windows_for_01c: float
    days_for_01c: float


def _make_filter_result(
    signal: str,
    family: str,
    target: str,
    skip_target: float,
    n_fills: int,
    stats: dict[str, float],
    windows_per_day: int,
) -> FilterResult:
    n_w = int(stats["n_windows"])
    w_req = power_windows_for_lift(stats["se_lift_c"], n_w)
    d_req = w_req / windows_per_day if np.isfinite(w_req) else float("nan")
    passes = bool(
        np.isfinite(stats["lift_c"])
        and np.isfinite(stats["lo_c"])
        and stats["lift_c"] >= E7_THRESHOLD_C
        and stats["lo_c"] > 0.0
    )
    return FilterResult(
        signal=signal,
        family=family,
        target=target,
        skip_target=skip_target,
        n_windows=n_w,
        n_fills=n_fills,
        contracts_all=stats["contracts_all"],
        contracts_kept=stats["contracts_kept"],
        skipped_share=stats["skipped_share"],
        base_edge_c=stats["base_edge_c"],
        kept_edge_c=stats["kept_edge_c"],
        skipped_edge_c=stats["skipped_edge_c"],
        lift_c=stats["lift_c"],
        se_lift_c=stats["se_lift_c"],
        lo_c=stats["lo_c"],
        hi_c=stats["hi_c"],
        t_lift=stats["t_lift"],
        passes_e7=passes,
        windows_for_01c=w_req,
        days_for_01c=d_req,
    )


def evaluate_signal_filter_oos(
    df: pl.DataFrame,
    signal: str,
    target: str,
    *,
    directional: bool | None = None,
    skip_frac: float = 0.20,
    n_folds: int = 5,
    bootstrap_reps: int = 2000,
    seed: int = 42,
    windows_per_day: int = 288,
) -> FilterResult:
    """Out-of-sample quoting filter test for a single signal via chronological window blocks.

    In each fold, the adverse quantile threshold (and orientation for non-directional
    signals like spread) is fitted ONLY on training windows, then applied to held-out
    windows: fills with `score > threshold` are skipped.
    """
    spec = SIGNAL_BY_NAME.get(signal)
    fam = spec.family if spec else "custom"
    is_dir = spec.directional if (directional is None and spec) else bool(directional)

    sub = df.select("window_start", "qty", signal, target).filter(
        pl.col(signal).is_not_null()
        & pl.col(signal).is_not_nan()
        & pl.col(target).is_not_null()
        & pl.col(target).is_not_nan()
        & pl.col("qty").is_not_null()
        & (pl.col("qty") > 0)
    )
    win = sub["window_start"].to_numpy()
    folds = chronological_window_folds(win, n_folds=n_folds)
    if not folds:
        empty = paired_window_lift_bootstrap(
            np.empty(0), np.empty(0), np.empty(0), np.empty(0, dtype=bool), reps=0
        )
        return _make_filter_result(signal, fam, target, skip_frac, 0, empty, windows_per_day)

    w = sub["qty"].to_numpy().astype(float)
    x = sub[signal].to_numpy().astype(float)
    y = sub[target].to_numpy().astype(float)
    keep_mask = np.ones(len(x), dtype=bool)

    for train_w, test_w in folds:
        tr = np.isin(win, train_w)
        te = np.isin(win, test_w)
        if not np.any(tr) or not np.any(te):
            continue
        sgn = 1.0
        if not is_dir:
            w_tr = w[tr]
            x_tr, y_tr = x[tr], y[tr]
            w_s = float(w_tr.sum())
            mx = float(np.sum(w_tr * x_tr) / w_s)
            my = float(np.sum(w_tr * y_tr) / w_s)
            cov = float(np.sum(w_tr * (x_tr - mx) * (y_tr - my)))
            # Positive score should predict NEGATIVE markout
            sgn = -1.0 if cov > 0 else 1.0
        sc_tr = sgn * x[tr]
        sc_te = sgn * x[te]
        tau = weighted_quantile(sc_tr, w[tr], 1.0 - skip_frac)
        if is_dir and tau <= 0.0:
            # Never skip zero/favorable values when a sparse signal has a mass at 0
            keep_mask[te] = sc_te <= 0.0
        else:
            # For bounded signals with a point mass at an upper cap (e.g. imb == +1.0),
            # choose strict `>` vs inclusive `>=` on the training fold to best match skip_frac.
            w_tr_tot = float(w[tr].sum())
            f_gt = float(w[tr][sc_tr > tau].sum() / w_tr_tot)
            f_ge = float(w[tr][sc_tr >= tau].sum() / w_tr_tot)
            if abs(f_ge - skip_frac) < abs(f_gt - skip_frac) and (not is_dir or tau > 0.0):
                keep_mask[te] = sc_te < tau
            else:
                keep_mask[te] = sc_te <= tau

    stats = paired_window_lift_bootstrap(
        win, w, y, keep_mask, reps=bootstrap_reps, seed=seed
    )
    return _make_filter_result(signal, fam, target, skip_frac, sub.height, stats, windows_per_day)


def _fit_weighted_ridge(
    X: np.ndarray, y: np.ndarray, w: np.ndarray, alpha_norm: float
) -> np.ndarray:
    """Weighted Ridge regression `(X^T W X + alpha * sum(w) * I) beta = X^T W y`."""
    p = X.shape[1]
    w_sum = float(np.sum(w))
    if w_sum <= 0 or p == 0:
        return np.zeros(p, dtype=float)
    Xw = X * w[:, None]
    gram = Xw.T @ X + (alpha_norm * w_sum) * np.eye(p, dtype=float)
    rhs = Xw.T @ y
    return np.linalg.solve(gram, rhs)


def evaluate_combined_filter_oos(
    df: pl.DataFrame,
    signals: tuple[str, ...] | list[str],
    target: str,
    *,
    method: str = "ridge",
    skip_frac: float = 0.20,
    ridge_alpha: float = 1.0,
    clip_z: float = 5.0,
    n_folds: int = 5,
    bootstrap_reps: int = 2000,
    seed: int = 42,
    windows_per_day: int = 288,
) -> FilterResult:
    """Out-of-sample quoting filter combining multiple toxicity signals.

    Methods:
      - "ridge": weighted L2-regularized linear model predicting adverse markout `-y`
        on standardized features (mean, SD, ridge weights, and skip quantile all fitted
        strictly on training windows).
      - "equal": equal-weight sum of standardized directional signals (zero fitted weights,
        threshold fitted on training windows).
    """
    sig_list = list(signals)
    name = f"combined_{method}"
    sub = df.select("window_start", "qty", target, *sig_list).filter(
        pl.col(target).is_not_null()
        & pl.col(target).is_not_nan()
        & pl.col("qty").is_not_null()
        & (pl.col("qty") > 0)
    )
    win = sub["window_start"].to_numpy()
    folds = chronological_window_folds(win, n_folds=n_folds)
    if not folds or not sig_list:
        empty = paired_window_lift_bootstrap(
            np.empty(0), np.empty(0), np.empty(0), np.empty(0, dtype=bool), reps=0
        )
        return _make_filter_result(name, "combined", target, skip_frac, 0, empty, windows_per_day)

    w = sub["qty"].to_numpy().astype(float)
    y = sub[target].to_numpy().astype(float)
    X_raw = np.column_stack([sub[s].to_numpy().astype(float) for s in sig_list])
    keep_mask = np.ones(len(y), dtype=bool)

    for train_w, test_w in folds:
        tr = np.isin(win, train_w)
        te = np.isin(win, test_w)
        if not np.any(tr) or not np.any(te):
            continue
        w_tr = w[tr]
        X_tr = np.zeros((int(tr.sum()), len(sig_list)), dtype=float)
        X_te = np.zeros((int(te.sum()), len(sig_list)), dtype=float)

        for j in range(len(sig_list)):
            col_tr = X_raw[tr, j]
            col_te = X_raw[te, j]
            fin = np.isfinite(col_tr)
            if not np.any(fin):
                continue
            wf = w_tr[fin]
            ws = float(wf.sum())
            mu = float(np.sum(wf * col_tr[fin]) / ws)
            var = float(np.sum(wf * (col_tr[fin] - mu) ** 2) / ws)
            sd = float(np.sqrt(var))
            if sd <= 1e-12:
                continue
            z_tr = np.where(fin, (col_tr - mu) / sd, 0.0)
            z_te = np.where(np.isfinite(col_te), (col_te - mu) / sd, 0.0)
            X_tr[:, j] = np.clip(z_tr, -clip_z, clip_z)
            X_te[:, j] = np.clip(z_te, -clip_z, clip_z)

        if method == "ridge":
            # Predict adverse loss (-y) centered on training mean
            my = float(np.sum(w_tr * y[tr]) / np.sum(w_tr))
            beta = _fit_weighted_ridge(X_tr, -(y[tr] - my), w_tr, alpha_norm=ridge_alpha)
            sc_tr = X_tr @ beta
            sc_te = X_te @ beta
        elif method == "equal":
            sc_tr = X_tr.mean(axis=1)
            sc_te = X_te.mean(axis=1)
        else:
            raise ValueError(f"unknown combined method: {method}")

        tau = weighted_quantile(sc_tr, w_tr, 1.0 - skip_frac)
        keep_mask[te] = sc_te <= tau

    stats = paired_window_lift_bootstrap(
        win, w, y, keep_mask, reps=bootstrap_reps, seed=seed
    )
    return _make_filter_result(
        name, "combined", target, skip_frac, sub.height, stats, windows_per_day
    )


# ---- Data loading & full E7 study runner -------------------------------------------------


def load_coinbase_signals(root: Path, days: list[str]) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Load Coinbase trades and ticker from `data/signals/coinbase/` only."""
    cb_root = Path(root) / "signals" / "coinbase"

    def _load(table: str) -> pl.DataFrame:
        files: list[Path] = []
        for d in days:
            files.extend(sorted((cb_root / table / f"date={d}").glob("*.parquet")))
        if not files:
            return pl.DataFrame()
        return pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed")

    return _load("trades"), _load("ticker")


def load_us_product_data(
    root: Path,
    product: str,
    days: list[str],
    *,
    stream_only: bool = False,
) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    """Load sided Polymarket US fills, recorded books, and stream prints for `days`."""
    lo_all = min(day_bounds(d)[0] for d in days)
    hi_all = max(day_bounds(d)[1] for d in days)
    # Include calendar UTC day tail for stream_only runs extending past 17:00 ET
    utc_hi = max(
        int(datetime.fromisoformat(d).replace(tzinfo=UTC).timestamp()) + 86400 for d in days
    )
    hi_load = max(hi_all, utc_hi)

    store = Store(root, product, venue="us")
    markets = store.load("markets", lo_all, hi_load).filter(pl.col("up_won").is_not_null())
    mk = markets.select("slug", "window_start", "window_end", "up_won")

    prints = load_prints(root, product, lo_all, hi_load)
    # Also retain recv_ms on prints by loading directly from Store if available
    try:
        pr_full = store.load("trades", lo_all, hi_load)
        if "taker_buys_up" not in pr_full.columns:
            pr_full = pr_full.with_columns(
                taker_buys_up=pl.when(pl.col("taker_side") == "ORDER_SIDE_BUY")
                .then(True)
                .when(pl.col("taker_side") == "ORDER_SIDE_SELL")
                .then(False)
                .otherwise(None)
            )
        else:
            pr_full = pr_full.with_columns(
                taker_buys_up=pl.coalesce(
                    pl.col("taker_buys_up").cast(pl.Boolean),
                    pl.when(pl.col("taker_side") == "ORDER_SIDE_BUY")
                    .then(True)
                    .when(pl.col("taker_side") == "ORDER_SIDE_SELL")
                    .then(False),
                )
            )
        prints_with_recv = pr_full
    except FileNotFoundError:
        prints_with_recv = prints

    try:
        books = store.load("books", lo_all, hi_load)
    except FileNotFoundError:
        books = pl.DataFrame()

    if stream_only:
        t_ns = (
            pl.coalesce(
                pl.col("trade_ns").cast(pl.Int64),
                pl.col("trade_ms").cast(pl.Int64) * 1_000_000,
            )
            if "trade_ns" in prints_with_recv.columns
            else pl.col("trade_ms").cast(pl.Int64) * 1_000_000
        )
        fills = (
            prints_with_recv.with_columns(
                ts_ns=t_ns,
                side_source=pl.lit("stream"),
            )
            .select("slug", "ts_ns", "price", "qty", "taker_buys_up", "side_source")
            .join(mk, on="slug", how="inner")
        )
        return fills, books, prints_with_recv

    tns_frames = [tns_mod.load(root, product, d, d) for d in days]
    non_empty = [t for t in tns_frames if not t.is_empty()]
    tns_all = pl.concat(non_empty) if non_empty else pl.DataFrame()
    if tns_all.is_empty():
        return pl.DataFrame(), books, prints_with_recv

    t = tns_all.join(mk, on="slug", how="inner")
    if t.is_empty():
        return pl.DataFrame(), books, prints_with_recv

    books_for_sides = (
        books.filter(pl.col("state") == "MARKET_STATE_OPEN").select(
            "slug", "server_ms", "best_bid", "best_ask"
        )
        if not books.is_empty()
        else None
    )
    sided = infer_sides(
        t.drop("window_start", "window_end", "up_won"), prints, books_for_sides
    ).join(mk, on="slug", how="left")
    return sided, books, prints_with_recv


@dataclass
class E7Report:
    product: str
    days: list[str]
    stream_only: bool
    lead_ms: int
    overlap_start_utc: str
    overlap_end_utc: str
    n_windows: int
    n_fills: int
    contracts: float
    side_source_contracts: dict[str, float]
    baseline_markouts_c: dict[str, dict[str, float]]
    univariate: list[UnivariateResult]
    filters: list[FilterResult]

    def to_dict(self) -> dict:
        return {
            "product": self.product,
            "days": self.days,
            "stream_only": self.stream_only,
            "lead_ms": self.lead_ms,
            "overlap_start_utc": self.overlap_start_utc,
            "overlap_end_utc": self.overlap_end_utc,
            "n_windows": self.n_windows,
            "n_fills": self.n_fills,
            "contracts": self.contracts,
            "side_source_contracts": self.side_source_contracts,
            "baseline_markouts_c": self.baseline_markouts_c,
            "univariate": [asdict(u) for u in self.univariate],
            "filters": [asdict(f) for f in self.filters],
        }


def _baseline_markout_summary(
    df: pl.DataFrame, target: str, *, reps: int = 2000, seed: int = 42
) -> dict[str, float]:
    sub = df.select("window_start", "qty", target).filter(
        pl.col(target).is_not_null() & pl.col(target).is_not_nan()
    )
    if sub.is_empty():
        return {"n_fills": 0, "n_windows": 0, "contracts": 0.0, "edge_c": float("nan")}
    win = sub["window_start"].to_numpy()
    w = sub["qty"].to_numpy().astype(float)
    y = sub[target].to_numpy().astype(float)
    uniq_w, inv = np.unique(win, return_inverse=True)
    n_w = len(uniq_w)
    qw = np.bincount(inv, weights=w, minlength=n_w)
    pw = np.bincount(inv, weights=w * y, minlength=n_w)
    q_tot = float(qw.sum())
    edge = float(pw.sum() / q_tot)
    se = (
        float(np.sqrt(n_w / (n_w - 1) * np.sum((pw - edge * qw) ** 2)) / q_tot)
        if n_w >= 2
        else float("nan")
    )
    lo = hi = float("nan")
    if n_w >= 2 and reps > 0:
        rng = np.random.default_rng(seed)
        idx = rng.integers(0, n_w, size=(reps, n_w))
        bq = qw[idx].sum(axis=1)
        ok = bq > 0
        if np.any(ok):
            boot = pw[idx].sum(axis=1)[ok] / bq[ok]
            lo, hi = (float(x) for x in np.percentile(boot, [2.5, 97.5]))
    return {
        "n_fills": sub.height,
        "n_windows": n_w,
        "contracts": q_tot,
        "edge_c": edge,
        "se_c": se,
        "lo_c": lo,
        "hi_c": hi,
    }


def run_e7_study(
    root: Path | str,
    product: str,
    days: list[str],
    *,
    lead_ms: int = 0,
    skip_fracs: tuple[float, ...] = (0.10, 0.20, 0.30),
    targets: tuple[str, ...] = ("mo_5s_c", "mo_settle_c", "mo_1s_c", "mo_30s_c"),
    filter_targets: tuple[str, ...] = ("mo_5s_c", "mo_settle_c"),
    n_folds: int = 5,
    bootstrap_reps: int = 2000,
    seed: int = 42,
    stream_only: bool = False,
    e2_only: bool = True,
) -> tuple[E7Report, pl.DataFrame]:
    """Run the full E7 toxicity evaluation on recorded data."""
    root_p = Path(root)
    cb_trades, cb_ticker = load_coinbase_signals(root_p, days)
    fills, books, prints = load_us_product_data(root_p, product, days, stream_only=stream_only)
    hidden = load_raw_ws_hidden_fills(root_p, days, product)

    feat = build_feature_table(
        fills,
        books,
        prints,
        cb_trades,
        cb_ticker,
        hidden,
        lead_ms=lead_ms,
        e2_only=e2_only,
    )
    if feat.is_empty():
        empty_rep = E7Report(
            product=product,
            days=list(days),
            stream_only=stream_only,
            lead_ms=lead_ms,
            overlap_start_utc="",
            overlap_end_utc="",
            n_windows=0,
            n_fills=0,
            contracts=0.0,
            side_source_contracts={},
            baseline_markouts_c={},
            univariate=[],
            filters=[],
        )
        return empty_rep, feat

    t_min = int(feat["fill_ms"].min())
    t_max = int(feat["fill_ms"].max())
    fmt = lambda ms: datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")  # noqa: E731
    src_counts = {
        str(k): float(v)
        for k, v in feat.group_by("side_source").agg(q=pl.col("qty").sum()).iter_rows()
    }
    baselines = {
        t: _baseline_markout_summary(feat, t, reps=bootstrap_reps, seed=seed)
        for t in targets
    }

    univ = [
        univariate_predictability(feat, sig, tgt)
        for tgt in targets
        for sig in ALL_SIGNALS
    ]

    wpd = WINDOWS_PER_DAY.get(product, 288)
    filts: list[FilterResult] = []
    for tgt in filter_targets:
        for sf in skip_fracs:
            for sig in ALL_SIGNALS:
                filts.append(
                    evaluate_signal_filter_oos(
                        feat,
                        sig,
                        tgt,
                        skip_frac=sf,
                        n_folds=n_folds,
                        bootstrap_reps=bootstrap_reps,
                        seed=seed,
                        windows_per_day=wpd,
                    )
                )
            filts.append(
                evaluate_combined_filter_oos(
                    feat,
                    DIRECTIONAL_SIGNALS,
                    tgt,
                    method="equal",
                    skip_frac=sf,
                    n_folds=n_folds,
                    bootstrap_reps=bootstrap_reps,
                    seed=seed,
                    windows_per_day=wpd,
                )
            )
            filts.append(
                evaluate_combined_filter_oos(
                    feat,
                    ALL_SIGNALS,
                    tgt,
                    method="ridge",
                    skip_frac=sf,
                    n_folds=n_folds,
                    bootstrap_reps=bootstrap_reps,
                    seed=seed,
                    windows_per_day=wpd,
                )
            )

    rep = E7Report(
        product=product,
        days=list(days),
        stream_only=stream_only,
        lead_ms=lead_ms,
        overlap_start_utc=fmt(t_min),
        overlap_end_utc=fmt(t_max),
        n_windows=int(feat["window_start"].n_unique()),
        n_fills=feat.height,
        contracts=float(feat["qty"].sum()),
        side_source_contracts=src_counts,
        baseline_markouts_c=baselines,
        univariate=univ,
        filters=filts,
    )
    return rep, feat


def format_report(rep: E7Report) -> str:
    """Compact terminal summary of an E7Report."""
    lines = [
        f"=== E7 Toxicity Signals: {rep.product} ({', '.join(rep.days)}) ===",
        f"Overlap: {rep.overlap_start_utc} .. {rep.overlap_end_utc} | "
        f"windows={rep.n_windows}, fills={rep.n_fills:,}, contracts={rep.contracts:,.0f}, "
        f"lead_ms={rep.lead_ms}, stream_only={rep.stream_only}",
    ]
    for tgt, st in rep.baseline_markouts_c.items():
        lines.append(
            f"  Baseline {tgt:<11}: {st['edge_c']:+.3f}c "
            f"[{st.get('lo_c', float('nan')):+.3f}, {st.get('hi_c', float('nan')):+.3f}] "
            f"(se={st.get('se_c', float('nan')):.3f}, n={st['n_fills']:,}, w={st['n_windows']})"
        )
    for tgt in ("mo_5s_c", "mo_settle_c"):
        lines.append(f"\n--- Univariate ({tgt}) ---")
        for u in rep.univariate:
            if u.target != tgt:
                continue
            lines.append(
                f"  {u.signal:<24} r={u.corr:+.4f}  b_1sd={u.beta_1sd:+.3f}c "
                f"(se={u.se_1sd:.3f}, t={u.t_stat:+.2f})  nz={u.nonzero_share:.1%}"
            )
        lines.append(f"\n--- OOS Filter lift @ 20% skip ({tgt}) ---")
        for f in rep.filters:
            if f.target != tgt or abs(f.skip_target - 0.20) > 1e-9:
                continue
            flag = "PASS" if f.passes_e7 else "no"
            lines.append(
                f"  {f.signal:<24} skip={f.skipped_share:5.1%}  "
                f"lift={f.lift_c:+.3f}c [{f.lo_c:+.3f}, {f.hi_c:+.3f}]  "
                f"se={f.se_lift_c:.3f}  t={f.t_lift:+.2f}  "
                f"w_0.1c={f.windows_for_01c:6.0f} ({f.days_for_01c:4.1f}d)  {flag}"
            )
    return "\n".join(lines)
