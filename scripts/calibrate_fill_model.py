"""Calibrate the offline fill model against our own live quote orders (2026-12-07).

Population: quote orders (participateDontInitiate, cpc-btc-updown-5m-* slugs) from the venue
log, minus venue checks (ids in events_<day>.jsonl), minus orders the venue rejected, minus the
flatten taker orders. An order is live from send_t + 0.035 s until the earliest of its cancel
send + 0.065 s, its goodTillTime, and its window end.

Fill rule (as scripts/r7_maker_postures.py:simulate): a T&S print strictly through our price,
or prints at our price whose summed quantity exceeds the queue ahead Q. Q is the displayed size
at our level in the last book frame at or before the live time (0 if our price improves the
best). Pessimistic: Q is fixed. Optimistic: Q also falls by half of each displayed-size drop
between frames that T&S volume at our price does not explain. A third credit level (1.0, the
full drop) is reported as a diagnostic only.

Actual fill: the venue's FILL or PARTIAL_FILL execution in the private log, or a fills-file
record for the order. The one fill the app booked as a ghost (order "?") is matched to its order
by the venue execution, since the private log names the order.

  uv run python scripts/calibrate_fill_model.py
"""

from __future__ import annotations

import bisect
import datetime as dt
import json
import re
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

import polars as pl

DAY = "2026-12-07"
PREFIX = "cpc-btc-updown-5m-"
VENUE = Path(f"data/live_us/live/raw/venue_{DAY}.jsonl")
PRIVATE = Path(f"data/live_us/live/raw/private_{DAY}.jsonl")
FILLS = Path(f"data/live_us/live/fills_{DAY}.jsonl")
EVENTS = Path(f"data/live_us/live/events_{DAY}.jsonl")
BOOKS = "data/us/btc-5m/books/**/*.parquet"
TNS = f"data/us/btc-5m/tns/date={DAY}/*.parquet"
OUT = Path(f"reports/fill_model_calibration_{DAY.replace('-', '')}.json")

LIVE_S, CANCEL_S, WINDOW_S, MARKOUT_MS = 0.035, 0.065, 300, 30_000
UTC = dt.UTC
TAPE_END = dt.datetime(2026, 12, 7, 22, 0, tzinfo=UTC).timestamp()
BID_INTENTS = {"ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_SHORT"}
EPS = 1e-9
SLUG_RE = re.compile(r"-(\d{4})-(\d{2})-(\d{2})-(\d{2})(\d{2})z$")


def iso_unix(s: str) -> float:
    """ISO 8601 UTC stamp with up to nanosecond fraction, to unix seconds."""
    body, frac = s.rstrip("Z"), "0"
    if "." in body:
        body, frac = body.split(".")
    base = dt.datetime.strptime(body, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    return base.timestamp() + int((frac + "000000")[:6]) / 1e6


def slug_start(slug: str) -> float:
    y, mo, d, h, mi = (int(g) for g in SLUG_RE.search(slug).groups())
    return dt.datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp()


def key(px: float) -> float:
    return round(px, 4)


def load_venue() -> tuple[dict, dict]:
    orders: dict[str, dict[str, Any]] = {}
    cancels: dict[str, list[float]] = defaultdict(list)
    for line in VENUE.open():
        r = json.loads(line)
        if r.get("kind") != "venue":
            continue
        m, p = r["method"], r["path"]
        if m == "POST" and p == "/v1/orders":
            b = r.get("body") or {}
            slug = b.get("marketSlug", "")
            if not slug.startswith(PREFIX) or r.get("status") != 200:
                continue
            try:
                oid = json.loads(r["resp"]).get("id")
            except (TypeError, ValueError):
                continue
            if not oid:
                continue
            orders[oid] = dict(
                id=oid,
                run=r["run"],
                slug=slug,
                intent=b["intent"],
                side=1 if b["intent"] in BID_INTENTS else -1,
                price=float(b["price"]["value"]),
                qty=float(b["quantity"]),
                pdi=bool(b.get("participateDontInitiate")),
                gtd=iso_unix(b["goodTillTime"]) if b.get("goodTillTime") else None,
                send=float(r["send_t"]),
            )
        elif m == "POST" and re.fullmatch(r"/v1/order/[^/]+/cancel", p):
            cancels[p.split("/")[3]].append(float(r["send_t"]))
        elif m == "POST" and p == "/v1/orders/open/cancel":
            try:
                ids = json.loads(r["resp"]).get("canceledOrderIds") or []
            except (TypeError, ValueError):
                ids = []
            for oid in ids:
                cancels[oid].append(float(r["send_t"]))
    return orders, cancels


def load_checks() -> set[str]:
    """Order ids the venue-check routine placed (good-till-date and short convention legs)."""
    checks: set[str] = set()
    for line in EVENTS.open():
        r = json.loads(line)
        if r.get("kind") != "venue_check":
            continue
        res = r["result"]
        if res.get("order_id"):
            checks.add(res["order_id"])
        for leg in res.get("legs") or []:
            if leg.get("order_id"):
                checks.add(leg["order_id"])
    return checks


def load_fills() -> tuple[dict, dict]:
    fills: dict[str, list[dict]] = defaultdict(list)
    marks: dict[str, dict[str, float]] = defaultdict(dict)
    for line in FILLS.open():
        r = json.loads(line)
        if r["kind"] == "fill":
            fills[r["order"]].append(r)
        elif r["kind"] == "mark":
            marks[r["id"]][r["h"]] = r["cents"]
    return fills, marks


def load_private() -> tuple[dict, set, dict]:
    """Venue execution reports (deduplicated by execution id): fills, rejects, expiries."""
    fills: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    rejected: set[str] = set()
    expired: dict[str, float] = {}
    seen: set[str] = set()
    for line in PRIVATE.open():
        r = json.loads(line)
        if r.get("kind") != "frame":
            continue
        try:
            raw = json.loads(r["raw"])
        except (TypeError, ValueError):
            continue
        e = raw.get("orderSubscriptionUpdate", {}).get("execution")
        if not e or e.get("id") in seen:
            continue
        seen.add(e["id"])
        oid, typ = e["order"]["id"], e.get("type")
        if typ in ("EXECUTION_TYPE_FILL", "EXECUTION_TYPE_PARTIAL_FILL"):
            fills[oid].append(
                (iso_unix(e["transactTime"]), float(e["lastShares"]), float(e["lastPx"]["value"]))
            )
        elif typ == "EXECUTION_TYPE_EXPIRED":
            expired[oid] = iso_unix(e["transactTime"])
        elif typ == "EXECUTION_TYPE_REJECTED":
            rejected.add(oid)
    return fills, rejected, expired


def load_books(slugs: set[str]) -> dict[str, dict[str, Any]]:
    df = (
        pl.scan_parquet(BOOKS, extra_columns="ignore", missing_columns="insert")
        .filter((pl.col("state") == "MARKET_STATE_OPEN") & pl.col("slug").is_in(sorted(slugs)))
        .select("slug", "recv_ms", "best_bid", "best_ask", "bid_px", "bid_sz", "ask_px", "ask_sz")
        .sort("recv_ms")
        .collect()
    )
    out: dict[str, dict[str, Any]] = {}
    for (slug,), g in df.group_by("slug", maintain_order=True):
        frames = [
            dict(
                bb=r["best_bid"],
                ba=r["best_ask"],
                bmap={
                    key(p): s for p, s in zip(r["bid_px"] or [], r["bid_sz"] or [], strict=False)
                },
                amap={
                    key(p): s for p, s in zip(r["ask_px"] or [], r["ask_sz"] or [], strict=False)
                },
            )
            for r in g.iter_rows(named=True)
        ]
        out[slug] = dict(t=g["recv_ms"].to_list(), frames=frames)
    return out


def load_tape(slugs: set[str]) -> dict[str, dict[str, Any]]:
    df = (
        pl.read_parquet(TNS)
        .filter(pl.col("slug").is_in(sorted(slugs)))
        .with_columns((pl.col("ts_ns") // 1_000_000).alias("ms"))
        .sort("ms")
    )
    out = {}
    for (slug,), g in df.group_by("slug"):
        out[slug] = dict(t=g["ms"].to_list(), px=g["price"].to_list(), qty=g["qty"].to_list())
    return out


EMPTY_TAPE = dict(t=[], px=[], qty=[])


def level_size(fr: dict, side: int, P: float) -> float:
    """Displayed size at our price in one frame; 0 if our price improves the best."""
    if side > 0:
        if fr["bb"] is None or fr["bb"] + EPS < P:
            return 0.0
        return fr["bmap"].get(key(P), 0.0)
    if fr["ba"] is None or fr["ba"] - EPS > P:
        return 0.0
    return fr["amap"].get(key(P), 0.0)


def simulate(
    side: int, P: float, live_ms: int, end_ms: int, bk: dict, tp: dict, credit: float
) -> tuple[int | None, float | None]:
    """Return (fill_ms, Q0). credit = share of each unexplained displayed-size drop that
    moves us forward (0 pessimistic, 0.5 optimistic, 1.0 diagnostic)."""
    bt, frames = bk["t"], bk["frames"]
    k0 = bisect.bisect_right(bt, live_ms) - 1
    if k0 < 0:
        return None, None
    Q0 = level_size(frames[k0], side, P)
    Qcur, S_prev, vol_since, cum = Q0, Q0, 0.0, 0.0
    pt, ppx, pq = tp["t"], tp["px"], tp["qty"]
    j = bisect.bisect_right(pt, bt[k0])
    jend = bisect.bisect_right(pt, end_ms)
    k, kend = k0 + 1, bisect.bisect_right(bt, end_ms)
    while j < jend or k < kend:
        if j < jend and (k >= kend or pt[j] <= bt[k]):
            ms, px, q = pt[j], ppx[j], pq[j]
            at_p = abs(px - P) < EPS
            if ms >= live_ms:
                through = px < P - EPS if side > 0 else px > P + EPS
                if through:
                    return ms, Q0
                if at_p:
                    cum += q
                    if cum > Qcur + EPS:
                        return ms, Q0
            if at_p:
                vol_since += q
            j += 1
        else:
            S = level_size(frames[k], side, P)
            if credit > 0 and S_prev - S > 0:
                unexplained = max(0.0, (S_prev - S) - vol_since)
                Qcur = max(0.0, Qcur - credit * unexplained)
            vol_since, S_prev = 0.0, S
            k += 1
    return None, Q0


def as_of_mid(bk: dict, ms: int) -> float | None:
    i = bisect.bisect_right(bk["t"], ms) - 1
    if i < 0:
        return None
    fr = bk["frames"][i]
    if fr["bb"] is None or fr["ba"] is None:
        return None
    return (fr["bb"] + fr["ba"]) / 2


def markout_cents(side: int, P: float, mid: float | None) -> float | None:
    """Side-signed markout in cents: bid mid - P, ask P - mid."""
    return None if mid is None else side * (mid - P) * 100


def tape_text(tp: dict, side: int, P: float, live_ms: int, end_ms: int) -> str:
    lo, hi = bisect.bisect_left(tp["t"], live_ms), bisect.bisect_right(tp["t"], end_ms)
    at_n, at_qty, through_n = 0, 0.0, 0
    for i in range(lo, hi):
        px = tp["px"][i]
        if abs(px - P) < EPS:
            at_n += 1
            at_qty += tp["qty"][i]
        if (px < P - EPS) if side > 0 else (px > P + EPS):
            through_n += 1
    return f"prints_at_P={at_n} qty_at_P={at_qty:.2f} prints_through={through_n}"


def main() -> None:
    orders, cancels = load_venue()
    checks = load_checks()
    fills, marks = load_fills()
    p_fills, p_rejected, p_expired = load_private()

    excl = dict(venue_check=0, rejected=0, taker_flatten=0, after_tape=0, no_book=0, not_live=0)
    pop: dict[str, dict[str, Any]] = {}
    for oid, o in orders.items():
        if oid in checks:
            excl["venue_check"] += 1
        elif oid in p_rejected:
            excl["rejected"] += 1
        elif not o["pdi"]:
            excl["taker_flatten"] += 1
        else:
            pop[oid] = o
    taker_fill_recs = sum(len(fills.get(oid, [])) for oid in orders if not orders[oid]["pdi"])

    slugs = {o["slug"] for o in pop.values()}
    books = load_books(slugs)
    tape = load_tape(slugs)

    rows = []
    for oid, o in sorted(pop.items(), key=lambda kv: kv[1]["send"]):
        slug = o["slug"]
        cs = [c for c in cancels.get(oid, []) if c >= o["send"]]
        end_s = slug_start(slug) + WINDOW_S
        if cs:
            end_s = min(end_s, min(cs) + CANCEL_S)
        if o["gtd"] is not None:
            end_s = min(end_s, o["gtd"])
        if end_s > TAPE_END:
            excl["after_tape"] += 1
            continue
        live_s = o["send"] + LIVE_S
        if end_s <= live_s:
            excl["not_live"] += 1
            continue
        live_ms, end_ms = round(live_s * 1000), round(end_s * 1000)
        bk = books.get(slug)
        if bk is None or not bk["t"] or bk["t"][0] > live_ms:
            excl["no_book"] += 1
            continue
        tp = tape.get(slug, EMPTY_TAPE)  # a window with no prints simply has none
        P, side = o["price"], o["side"]
        pess_ms, Q0 = simulate(side, P, live_ms, end_ms, bk, tp, 0.0)
        opt_ms, _ = simulate(side, P, live_ms, end_ms, bk, tp, 0.5)
        full_ms, _ = simulate(side, P, live_ms, end_ms, bk, tp, 1.0)
        act_recs = fills.get(oid, [])
        act_priv = sorted(p_fills.get(oid, []))
        actual = bool(act_recs or act_priv)
        act_t = (
            act_priv[0][0] if act_priv else (min(r["t"] for r in act_recs) if act_recs else None)
        )
        # Does the T&S show our own fill: a print at our price within 100 ms of venue fill time?
        tape_shows = None
        if act_priv and tp["t"]:
            ms_f = act_priv[0][0] * 1000
            lo, hi = (
                bisect.bisect_left(tp["t"], ms_f - 100),
                bisect.bisect_right(tp["t"], ms_f + 100),
            )
            tape_shows = any(
                abs(tp["px"][i] - P) < EPS and tp["qty"][i] >= o["qty"] - EPS for i in range(lo, hi)
            )
        rows.append(
            dict(
                oid=oid,
                run=o["run"],
                slug=slug,
                side=side,
                P=P,
                live_ms=live_ms,
                end_ms=end_ms,
                Q0=Q0,
                actual=actual,
                act_t=act_t,
                act_fid=[r["fid"] for r in act_recs],
                sim_p=pess_ms is not None,
                sim_p_t=pess_ms,
                sim_o=opt_ms is not None,
                sim_o_t=opt_ms,
                sim_full=full_ms is not None,
                tape_shows=tape_shows,
                live_len_s=round((end_ms - live_ms) / 1000, 2),
            )
        )

    n = len(rows)
    act_n = sum(r["actual"] for r in rows)
    sim_p_n = sum(r["sim_p"] for r in rows)
    sim_o_n = sum(r["sim_o"] for r in rows)

    def confusion(field: str) -> dict[str, int]:
        c = dict(both=0, actual_only=0, sim_only=0, neither=0)
        for r in rows:
            a, s = r["actual"], r[field]
            c["both" if a and s else "actual_only" if a else "sim_only" if s else "neither"] += 1
        return c

    both = [r for r in rows if r["actual"] and r["sim_p"]]
    dt_venue = [r["act_t"] - r["sim_p_t"] / 1000 for r in both]
    dt_recs = [
        min(x["t"] for x in fills[r["oid"]]) - r["sim_p_t"] / 1000
        for r in both
        if fills.get(r["oid"])
    ]

    act_marks: list[float] = []
    act_book: list[float] = []
    for r in rows:
        if not r["actual"]:
            continue
        act_marks += [marks[f]["30"] for f in r["act_fid"] if "30" in marks.get(f, {})]
        if r["act_t"] is not None:
            mid = as_of_mid(books[r["slug"]], round(r["act_t"] * 1000) + MARKOUT_MS)
            mo = markout_cents(r["side"], r["P"], mid)
            if mo is not None:
                act_book.append(mo)
    sim_mo: list[float] = []
    sim_mo_o: list[float] = []
    for r in rows:
        for flag, tfield, bucket in (("sim_p", "sim_p_t", sim_mo), ("sim_o", "sim_o_t", sim_mo_o)):
            if r[flag]:
                mo = markout_cents(
                    r["side"], r["P"], as_of_mid(books[r["slug"]], r[tfield] + MARKOUT_MS)
                )
                if mo is not None:
                    bucket.append(mo)

    # Disagreements: 5 actual-only under the pessimistic rule, 5 sim-only under the optimistic.
    dis_act = [r for r in rows if r["actual"] and not r["sim_p"]][:5]
    dis_sim = [r for r in rows if r["sim_o"] and not r["actual"]][:5]
    disagree = []
    for r in dis_act + dis_sim:
        tp = tape.get(r["slug"], EMPTY_TAPE)
        disagree.append(
            dict(
                order=r["oid"],
                run=r["run"],
                slug=r["slug"],
                side="bid" if r["side"] > 0 else "ask",
                price=r["P"],
                Q0=r["Q0"],
                listed_as="actual_only (pessimistic miss)"
                if r in dis_act
                else "sim_only (optimistic only)",
                actual_t=r["act_t"],
                sim_opt_t=(r["sim_o_t"] / 1000) if r["sim_o_t"] else None,
                live_len_s=r["live_len_s"],
                tape=tape_text(tp, r["side"], r["P"], r["live_ms"], r["end_ms"]),
            )
        )

    per_run: dict[str, dict[str, int]] = defaultdict(
        lambda: dict(orders=0, actual=0, sim_pess=0, sim_opt=0)
    )
    for r in rows:
        d = per_run[r["run"]]
        d["orders"] += 1
        d["actual"] += int(r["actual"])
        d["sim_pess"] += int(r["sim_p"])
        d["sim_opt"] += int(r["sim_o"])

    # Spot-check material: three actual fills (first, middle, last) with the tape near them.
    spot = []
    act_rows = [r for r in rows if r["actual"] and r["act_t"] is not None]
    if act_rows:
        for idx in sorted({0, len(act_rows) // 2, len(act_rows) - 1}):
            r = act_rows[idx]
            tp = tape.get(r["slug"], EMPTY_TAPE)
            ms_f = round(r["act_t"] * 1000)
            lo, hi = (
                bisect.bisect_left(tp["t"], ms_f - 1000),
                bisect.bisect_right(tp["t"], ms_f + 1000),
            )
            near = [
                (tp["t"][i], tp["px"][i], tp["qty"][i])
                for i in range(lo, hi)
                if abs(tp["px"][i] - r["P"]) < EPS
            ]
            spot.append(
                dict(
                    order=r["oid"],
                    side=r["side"],
                    P=r["P"],
                    Q0=r["Q0"],
                    live_ms=r["live_ms"],
                    end_ms=r["end_ms"],
                    venue_fill_ms=ms_f,
                    sim_pess_fill_ms=r["sim_p_t"],
                    prints_at_P_within_1s=near[:15],
                )
            )

    exp_gap = [
        p_expired[o] - orders[o]["gtd"]
        for o in p_expired
        if orders.get(o, {}).get("gtd") is not None and o not in checks
    ]
    fill_ids = set(p_fills) | set(fills)
    result = dict(
        day=DAY,
        population=dict(
            quote_orders_considered=n,
            venue_check_orders=len(checks),
            excluded=excl,
            taker_flatten_fill_records_excluded=taker_fill_recs,
            fill_records_in_fills_file=sum(len(v) for v in fills.values()),
            orders_with_venue_fill=len(p_fills),
        ),
        counts=dict(
            actual_fills=act_n,
            sim_fills_pessimistic=sim_p_n,
            sim_fills_optimistic=sim_o_n,
            sim_fills_full_credit_diagnostic=sum(r["sim_full"] for r in rows),
            ratio_sim_over_actual_pessimistic=round(sim_p_n / act_n, 3) if act_n else None,
            ratio_sim_over_actual_optimistic=round(sim_o_n / act_n, 3) if act_n else None,
            actual_fills_tape_shows_own_print=sum(
                bool(r["tape_shows"]) for r in rows if r["actual"]
            ),
            actual_fills_checked_against_tape=sum(r["tape_shows"] is not None for r in rows),
        ),
        confusion_pessimistic=confusion("sim_p"),
        confusion_optimistic=confusion("sim_o"),
        fill_time_diff_s=dict(
            n_both=len(both),
            median_actual_minus_sim_venue_time=round(statistics.median(dt_venue), 3)
            if dt_venue
            else None,
            median_actual_minus_sim_fills_file_t=round(statistics.median(dt_recs), 3)
            if dt_recs
            else None,
        ),
        markout_30s_cents=dict(
            actual_mark_records_mean=round(statistics.mean(act_marks), 3) if act_marks else None,
            actual_mark_records_n=len(act_marks),
            actual_fills_book_mid_mean=round(statistics.mean(act_book), 3) if act_book else None,
            sim_pess_book_mid_mean=round(statistics.mean(sim_mo), 3) if sim_mo else None,
            sim_pess_n=len(sim_mo),
            sim_opt_book_mid_mean=round(statistics.mean(sim_mo_o), 3) if sim_mo_o else None,
        ),
        per_run=per_run,
        disagreements=disagree,
        spot_checks=spot,
        expiry_check=dict(
            venue_expired_quote_orders=len(exp_gap),
            median_expired_minus_gtd_s=round(statistics.median(exp_gap), 3) if exp_gap else None,
            fill_ids_seen=len(fill_ids),
        ),
    )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=1, default=str))
    print(json.dumps(result, indent=1, default=str))


if __name__ == "__main__":
    main()
