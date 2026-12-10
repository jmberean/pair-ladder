# ruff: noqa: E501  (the render section prints long report lines by design)
"""Report on one live run (docs/pilot_runbook.md): rebuilt from the run's files.

    uv run python scripts/pilot_report.py                  # the latest live run
    uv run python scripts/pilot_report.py --run <run_id> [--json out.json]
    uv run python scripts/pilot_report.py --root data/live_us/paper   # a paper run

--root is the run directory: data/live_us/live (default) or data/live_us/paper. It reads the
manifest, summary, events, raw venue and private frames, fills, shadow quotes, decisions, KPI
rows, model, competition and hot path there, and the ledger the manifest names
(<root>/../ledger/<environment>.jsonl). KPIs are recomputed here with strategy/live/kpi.py, the
same functions the app uses, with window-clustered 95% intervals. Gates are printed beside the
plan's thresholds: pass or fail only when the sample is large enough; insufficient-n below it.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strategy.live import kpi  # noqa: E402

try:
    import orjson
except ImportError:  # the report still runs on the standard library
    orjson = None

STREAMS = (
    "events",
    "raw/venue",
    "raw/private",
    "fills",
    "shadow",
    "decisions",
    "kpi",
    "model",
    "competition",
    "hot",
)
DEFAULT_DATA = ROOT / "data" / "live_us"
DEFAULT_ROOT = DEFAULT_DATA / "live"


# ---- loading ------------------------------------------------------------------------------

P5_HALF_WIDTH_C = 0.3   # plan 12 Phase 5 net gate: interval half-width target, cents

def loads(text: str | bytes):
    """orjson when it is installed (the same values as json, and faster on the raw logs), else
    json. orjson refuses NaN and Infinity literals, which the app's json writer can emit, so a
    line orjson rejects is read by json, as before."""
    if orjson is not None:
        try:
            return orjson.loads(text)
        except ValueError:
            pass
    return json.loads(text)


def _jsonl(path: Path) -> list[dict]:
    out = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(loads(line))
            except json.JSONDecodeError:
                out.append({"kind": "unreadable_line", "raw": line[:200]})
    return out


def latest_run(live: Path) -> str:
    runs = sorted(p.stem.removeprefix("manifest_") for p in live.glob("manifest_*.json"))
    if not runs:
        raise SystemExit(f"no manifest in {live}: nothing to report")
    return runs[-1]


def load_run(root: Path, run_id: str | None) -> dict:
    """One run from its directory `root` (data/live_us/live or data/live_us/paper)."""
    live = root
    run_id = run_id or latest_run(live)
    manifest_path = live / f"manifest_{run_id}.json"
    if not manifest_path.exists():
        raise SystemExit(f"no manifest {manifest_path}")
    man = loads(manifest_path.read_text(encoding="utf-8"))
    summ_path = live / f"summary_{run_id}.json"
    summary = loads(summ_path.read_text(encoding="utf-8")) if summ_path.exists() else None
    streams: dict[str, list[dict]] = {s: [] for s in STREAMS}
    for s in STREAMS:
        for path in sorted(live.glob(f"{s}_*.jsonl")):
            if path.parent != live:
                continue
            streams[s] += [r for r in _jsonl(path) if r.get("run") == run_id]
    for path in sorted(live.glob("raw/*_*.jsonl")):
        name = path.name.split("_")[0]
        if f"raw/{name}" in streams:
            streams[f"raw/{name}"] += [r for r in _jsonl(path) if r.get("run") == run_id]
    # the ledger file is named by the environment the run wrote (live_us, or paper)
    env = man.get("environment") or "live_us"
    ledger_path = live.parent / "ledger" / f"{env}.jsonl"
    ledger = _jsonl(ledger_path) if ledger_path.exists() else []
    return {
        "run_id": run_id,
        "manifest": man,
        "summary": summary,
        "streams": streams,
        "ledger": ledger,
        "params": man.get("params", {}),
        "live": live,
        "root": str(live),
        "environment": env,
    }


# ---- derived records ----------------------------------------------------------------------
def _ev(run: dict, kind: str) -> list[dict]:
    return [r for r in run["streams"]["events"] if r.get("kind") == kind]


def _no_mid(mark: dict) -> bool:
    """A mark the app could not take because the book had no mid (one-sided): it has no value."""
    return mark.get("reason") == "no_mid" or mark.get("cents") is None


# the shadow ladder slot the counterfactual edge is read on: anchor | offset | size (contracts)
LADDER_SLOT = "touch|k0|size 1"


def _slot(shadow: dict) -> str:
    return f"{shadow['anchor']}|k{shadow['offset']}|size {shadow['size']:g}"


def fills_of(run: dict, dropped: Counter | None = None,
             missing: Counter | None = None) -> list[dict]:
    """Fill rows with their timely markouts (mark rows joined by fill id).

    A mark taken late (kpi.mark_timely: its lag past the horizon, or a book frame older than 1 s
    at t + h) would be measured from a different time than its horizon names, so it is dropped
    and counted in `dropped` by horizon (audit B3). Ghost fills keep their marks here; valid_marks
    takes them out of every table. A no-mid mark (no value, reason "no_mid") is not a late mark:
    it is counted in `missing` by horizon for each fill that has no usable mark at that horizon
    (audit W7-4). Runs before the app wrote them have no such rows."""
    marks: dict[str, dict[str, dict]] = defaultdict(dict)
    nomid: dict[str, set[str]] = defaultdict(set)
    for r in run["streams"]["fills"]:
        if r.get("kind") == "mark":
            if _no_mid(r):
                nomid[r["id"]].add(str(r["h"]))
            else:
                marks[r["id"]][r["h"]] = r
    out = []
    for r in run["streams"]["fills"]:
        if r.get("kind") != "fill":
            continue
        kept: dict[str, float] = {}
        for h, m in marks.get(r["fid"], {}).items():
            if kpi.is_ghost(r) or kpi.mark_timely(
                h, m.get("lag_s"), at_h=m.get("at_h"), mid_age_s=m.get("mid_age_s")
            ):
                kept[h] = m["cents"]
            elif dropped is not None:
                dropped[h] += 1
        if missing is not None:
            for h in nomid.get(r["fid"], ()):
                if h not in kept:
                    missing[h] += 1
        out.append({**r, "marks": kept})
    return out


def ledger_rows_of(run: dict) -> list[dict] | None:
    """The ledger rows written while this run was up. Ledger rows carry no run id, so they are
    taken by time: from the manifest's start to the summary's end. A run with no summary (it did
    not stop cleanly) ends at its last event. None if the run has no start time."""
    start = run["manifest"].get("started")
    if start is None:
        return None
    end = (run["summary"] or {}).get("ended")
    if end is None:
        ts = [r["t"] for r in run["streams"]["events"] if isinstance(r.get("t"), int | float)]
        end = max(ts, default=start)
    return [
        r for r in run["ledger"]
        if isinstance(r.get("local_ts"), int | float) and start <= r["local_ts"] <= end
    ]


def _app_field(run: dict, key: str):
    """A field the app writes into the summary (top level, or under its kpis) or its last rolling
    kpi row. None for runs written before the app wrote it."""
    summ = run["summary"] or {}
    for src in (summ, summ.get("kpis") or {}, rolling_of(run) or {}):
        if isinstance(src, dict) and src.get(key) is not None:
            return src[key]
    return None


def windows_of(run: dict) -> list[dict]:
    return [r for r in run["streams"]["kpi"] if r.get("kind") == "window"]


def rolling_of(run: dict) -> dict | None:
    rows = [r for r in run["streams"]["kpi"] if r.get("kind") == "rolling"]
    return rows[-1] if rows else None


def shadow_of(run: dict, missing: Counter | None = None) -> list[dict]:
    """Join shadow fills with their mark values and count missing marks by horizon.

    A shadow ID can be shared by partial fills of the same ladder slot. Count each recorded
    ID and horizon once when its fill exists and the stream has no value for that pair.
    """
    marks: dict[str, dict[str, float]] = defaultdict(dict)
    nomid: dict[str, set[str]] = defaultdict(set)
    for r in run["streams"]["shadow"]:
        if r.get("kind") == "mark":
            if _no_mid(r):
                nomid[r["id"]].add(str(r["h"]))
            else:
                marks[r["id"]][str(r["h"])] = r["cents"]
    out = []
    for r in run["streams"]["shadow"]:
        if r.get("kind") == "shadow_fill":
            sid = r["sid"]
            kept = marks.get(sid, {})
            if missing is not None:
                missing.update(nomid.pop(sid, set()) - kept.keys())
            out.append({**r, "marks": kept})
    return out


def quote_time(run: dict) -> dict:
    """Seconds with a resting quote and seconds not quoting, by reason, from decision rows.

    A decision row holds until the next one (rows are written on change, or each second)."""
    rows = sorted(run["streams"]["decisions"], key=lambda r: r["t"])
    by: Counter = Counter()
    for a, b in zip(rows, rows[1:], strict=False):
        by[a.get("key") or "other"] += min(b["t"] - a["t"], 5.0)
    return dict(by)


# ---- sections -----------------------------------------------------------------------------
def _f(x, nd=3):
    if x is None:
        return "-"
    if isinstance(x, float):
        return f"{x:.{nd}f}"
    return str(x)


def _ci(d: dict, nd: int = 3) -> str:
    if d.get("value") is None:
        return "-"
    lo, hi = d.get("lo"), d.get("hi")
    ci = "" if lo is None else f" [{lo:.{nd}f}, {hi:.{nd}f}]"
    return f"{d['value']:.{nd}f}{ci} (n={d.get('n_clusters')} windows)"


# ---- traded windows (incl. those unsettled at shutdown) -----------------------------------
def outcome_of(window_start: float, product_dirs: list[Path] | None = None) -> bool | None:
    """Up won? for the window starting at `window_start`, from the US recorder's settled record
    (data/us/<product>/markets/date=D/<start>.parquet). None if not recorded or not resolved."""
    from datetime import UTC, datetime

    import polars as pl

    ws = int(window_start)
    day = datetime.fromtimestamp(ws, UTC).strftime("%Y-%m-%d")
    for d in product_dirs or [ROOT / "data" / "us" / "btc-5m" / "markets"]:
        f = d / f"date={day}" / f"{ws}.parquet"
        if not f.exists():
            continue
        try:
            df = pl.read_parquet(f, columns=["up_won", "status"])
        except Exception:
            continue
        for row in df.iter_rows(named=True):
            if row["up_won"] is not None and "RESOLVED" in str(row["status"] or ""):
                return bool(row["up_won"])
    return None


def window_pnl(fills: list[dict], up_won: bool, taker_rebate: float) -> float:
    """The app's window_result P&L (strategy/live/app.py `_settlements`), from fill rows:
    sum of qty * (up - price) for a bid and qty * (price - up) for an ask, less the taker fee
    net of the rebate on exits. Ghost fills count, as in the app."""
    up = 1.0 if up_won else 0.0
    pnl = 0.0
    for f in fills:
        pnl += f["qty"] * ((up - f["price"]) if f["side"] == "bid" else (f["price"] - up))
        if f.get("exit"):
            pnl -= float(f.get("fee_gross_est") or 0.0) * (1.0 - taker_rebate)
    return pnl


def traded_windows(run: dict, outcome=outcome_of) -> dict:
    """Every window with a fill in this run, scored. The app's `window_result` where it wrote one;
    otherwise (the window was still unsettled when the run stopped) the same P&L rebuilt from the
    fill rows and the recorded outcome. Carried windows (a position from an earlier run) stay out,
    as in the app. Win share and means are over windows scored either way."""
    res = {r["slug"]: r for r in _ev(run, "window_result")}
    by_slug: dict[str, list[dict]] = defaultdict(list)
    for r in run["streams"]["fills"]:
        if r.get("kind") == "fill" and r.get("slug"):
            by_slug[r["slug"]].append(r)
    rebate = float(run["params"].get("taker_rebate", 0.0) or 0.0)
    rows = []
    for slug in sorted(set(by_slug) | set(res)):
        r = res.get(slug)
        if r is not None:
            if r.get("carried"):
                continue
            rows.append({"slug": slug, "pnl": float(r["pnl"]), "source": "app"})
            continue
        fl = by_slug[slug]
        ws = next((f.get("window_start") for f in fl if f.get("window_start")), None)
        up = outcome(ws) if ws is not None else None
        if up is None:
            rows.append({"slug": slug, "pnl": None, "source": "unscored"})
        else:
            rows.append({"slug": slug, "pnl": round(window_pnl(fl, up, rebate), 4),
                         "source": "offline"})
    scored = [x["pnl"] for x in rows if x["pnl"] is not None]
    wins = [x for x in scored if x > 1e-9]
    losses = [x for x in scored if x < -1e-9]
    n = len(scored)
    return {
        "rows": rows,
        "n": n,
        "n_app": sum(x["source"] == "app" for x in rows),
        "n_offline": sum(x["source"] == "offline" for x in rows),
        "n_unscored": sum(x["source"] == "unscored" for x in rows),
        "win_share": None if not n else round(len(wins) / n, 4),
        "mean_c": None if not n else round(100 * sum(scored) / n, 3),
        "total_usd": round(sum(scored), 4),
        "avg_win_c": None if not wins else round(100 * sum(wins) / len(wins), 3),
        "avg_loss_c": None if not losses else round(100 * sum(losses) / len(losses), 3),
    }


def build(run: dict) -> dict:
    p = run["params"]
    man = run["manifest"]
    dropped: Counter = Counter()
    missing: Counter = Counter()
    every = fills_of(run, dropped, missing)
    ghosts = [f for f in every if kpi.is_ghost(f)]  # kill switch 9: outside every KPI (M14)
    fills = [f for f in every if not kpi.is_ghost(f)]
    wins = windows_of(run)
    # A post-only cross reported on a private frame (source private_ws) came back with a 200, so
    # its create is already in `placed`; only the HTTP 4xx crosses add attempts (2026-12-08).
    postonly_http = [r for r in _ev(run, "postonly_reject") if r.get("source") != "private_ws"]
    attempts = len(_ev(run, "placed")) + len(_ev(run, "rejected")) + len(postonly_http)
    placed = _ev(run, "placed")
    contracts = sum(f["qty"] for f in fills)
    qt = quote_time(run)
    drows = sorted(run["streams"]["decisions"], key=lambda r: r["t"])
    inv = kpi.time_weighted(
        [
            (min(b["t"] - a["t"], 5.0), abs(a.get("q") or 0.0))
            for a, b in zip(drows, drows[1:], strict=False)
        ]
    )
    s_e = [r["s_e_bp"] for r in drows if r.get("s_e_bp") is not None]
    quote_s = qt.get("quoting", 0.0)
    live_s = sum(qt.values())
    quoted_w = [w for w in wins if w.get("quote_s", 0) > 0]
    fill_w = [w for w in wins if w.get("fills", 0) > 0]
    tfill = kpi.fill_rate(len(fills), quote_s, len(quoted_w), len(fill_w))
    # markouts (real fills), with window-clustered intervals
    mdict = [
        {
            "slug": f["slug"],
            "qty": f["qty"],
            "side": f["side"],
            "exit": f.get("exit"),
            "marks": f["marks"],
            "t_to_close": f.get("t_to_close"),
            "t_src": f.get("t_src"),
            "ghost": f.get("ghost"),
        }
        for f in fills
    ]
    mk = kpi.markout_table(mdict)
    mk_side = kpi.markout_table(mdict, by=lambda f: f["side"])
    mk_ttc = kpi.markout_table(mdict, by=lambda f: kpi.ttc_bucket(f["t_to_close"]))
    fx = kpi.exit_share(mdict)
    # estimated-time fills: their 1 s and 5 s marks, shown apart and not comparable (audit B3)
    est_rows = [m for m in mdict if m["t_src"] == "estimated"]
    mk_est = kpi.markout_table(est_rows, marks=kpi.estimated_marks)
    # per-contract P&L with the ghosts taken out of each window (M14)
    wins_x = kpi.windows_ex_ghosts(wins, every)
    net_c = kpi.per_contract_cents(wins_x)
    ghost = {
        "n": len(ghosts),
        "contracts": round(sum(f["qty"] for f in ghosts), 3),
        "windows": len({f["slug"] for f in ghosts}),
        # the ghosts' P&L at their assumed price, inside the app's window net (not in KPIs)
        "pnl_in_app_net_usd": round(
            sum(float(w.get("net_usd", 0.0)) for w in wins)
            - sum(float(w.get("net_usd", 0.0)) for w in wins_x),
            4,
        ),
    }
    # calibration: window close probability against the outcome
    pairs = [
        (w["slug"], w["p_close"], 1 if w["up_won"] else 0)
        for w in wins
        if w.get("p_close") is not None
    ]
    mpairs = [
        (w["slug"], w["mid_close"], 1 if w["up_won"] else 0)
        for w in wins
        if w.get("mid_close") is not None
    ]
    cal = {"fair": kpi.score_prob(pairs), "mid": kpi.score_prob(mpairs), "n": len(pairs)}
    # K and close accuracy (B4, E5): K error vs venue K; close average vs next window's K
    kerr = [w["k_err_bp"] for w in wins if w.get("k_err_bp") is not None]
    k_by_slug = {r["slug"]: r["k"] for r in _ev(run, "k") if r.get("k") is not None}
    slug_by_start = {r["start"]: r["slug"] for r in _ev(run, "window") if r.get("start")}
    close_err = []
    for w in wins:
        nxt_k = k_by_slug.get(slug_by_start.get(w.get("end")))  # the next window's K
        ours = w.get("close_ours")
        if ours is not None and nxt_k:
            close_err.append((nxt_k - ours) / nxt_k * 1e4)
    # ack latency
    venue = run["streams"]["raw/venue"]
    acks = [
        r["ms"]
        for r in venue
        if r.get("method") == "POST"
        and r.get("path") == "/v1/orders"
        and r.get("status") is not None
        and r["status"] < 400
    ]
    ack_ms = {
        "n": len(acks),
        "p50": kpi.pctl(acks, 0.5),
        "p95": kpi.pctl(acks, 0.95),
        "p99": kpi.pctl(acks, 0.99),
    }
    cancel_ms = [r["cancel_ms"] for r in _ev(run, "canceled") if r.get("cancel_ms") is not None]
    # rejects
    rej = Counter()
    for r in venue:
        if (
            r.get("method") == "POST"
            and r.get("path") == "/v1/orders"
            and r.get("status", 0) >= 400
        ):
            body = r.get("resp") or ""
            pdi = bool((r.get("body") or {}).get("participateDontInitiate"))
            rej[(r["status"], pdi, body[:160])] += 1
    cand = sum(1 for r in _ev(run, "rejected") if r.get("post_only_candidate"))
    rx = re.compile(p.get("postonly_reject_re", "cross|participat|post.?only"), re.I)
    matched = sum(v for (s, pdi, body), v in rej.items() if pdi and rx.search(body))
    # post-only crosses: the HTTP 4xx ones and the ones a private frame reported after a 200
    # (source private_ws, Dec 8: 34 of them, never counted before)
    postonly_total = len(_ev(run, "postonly_reject"))
    matched += sum(1 for r in _ev(run, "postonly_reject")
                   if r.get("source") == "private_ws" and rx.search(r.get("body") or ""))
    genuine = len(_ev(run, "rejected"))
    # fees, rebates and P&L three ways
    app_net = sum(w.get("net_usd", 0.0) for w in wins)
    fee = sum(w.get("fee_usd", 0.0) for w in wins)
    rebate = sum(w.get("rebate_usd", 0.0) for w in wins)
    # the run's own ledger cash: the rows written during the run, not the whole file (which
    # holds every later run too, W7-2). No expected-cash baseline means no ledger was attached.
    ledger_rows = ledger_rows_of(run)
    ledger_start = man.get("start", {}).get("ledger_expected_cash")
    ledger_delta = None if ledger_start is None or ledger_rows is None else sum(
        float(r.get("cash_usd", 0.0)) for r in ledger_rows)
    venue_delta = None if not run["summary"] else run["summary"].get("venue_delta_usd")
    tol = p.get("balance_tol_usd", 0.02)
    unexplained = len(_ev(run, "position_mismatch"))
    kill_trips = [r for r in _ev(run, "kill_switch") if r.get("state") in ("tripped", "latched")]
    # VERIFY answers
    verify = verify_items(run, rx)
    # shadow edge and counterfactual cost
    shadow_missing: Counter = Counter()
    sh = shadow_of(run, shadow_missing)
    shd = [
        {
            "slug": s["slug"],
            "qty": s["qty"],
            "marks": s["marks"],
            "anchor": s["anchor"],
            "side": s["side"],
            "offset": s["offset"],
            "size": s["size"],
            "blocked": s["blocked"],
        }
        for s in sh
    ]
    shadow_curve = kpi.markout_table(shd, by=_slot)
    blocked = kpi.markout_table(shd, by=lambda f: f["blocked"])
    # the counterfactual edge is read on one ladder slot only (W2-15): the touch quote, offset 0,
    # one contract. Summing every slot's size and distance gives a USD figure that is not an edge.
    blocked_cost = {}
    for reason in sorted({f["blocked"] for f in shd}):
        rows = [f for f in shd if f["blocked"] == reason and _slot(f) == LADDER_SLOT
                and "settle" in f["marks"]]
        qty = sum(f["qty"] for f in rows)
        pnl = sum(f["qty"] * f["marks"]["settle"] for f in rows)
        blocked_cost[reason] = {
            "slot": LADDER_SLOT,
            "fills": len(rows),
            "contracts": round(qty, 3),
            "settle_c_per_contract": None if not qty else round(pnl / qty, 3),
            "edge_usd": round(pnl / 100, 4),
        }
    # regime split by realized volatility (windows with a value)
    vols = [
        w["regime"]["realized_vol_bp"]
        for w in wins
        if w.get("regime") and w["regime"].get("realized_vol_bp") is not None
    ]
    med = statistics.median(vols) if vols else None
    regime = {"median_vol_bp": med, "split": {}}
    if med is not None:
        for name, pred in (("low vol", lambda v: v <= med), ("high vol", lambda v: v > med)):
            ws = [
                w
                for w in wins
                if w.get("regime")
                and w["regime"].get("realized_vol_bp") is not None
                and pred(w["regime"]["realized_vol_bp"])
            ]
            regime["split"][name] = {
                "windows": len(ws),
                "net_usd": round(sum(w.get("net_usd", 0) for w in ws), 4),
            }
    # model vs market: lead-lag between spot, mid and p_fair
    series = defaultdict(list)
    for r in sorted(run["streams"]["model"], key=lambda x: x["t"]):
        if r.get("kind") == "series":
            series[r["slug"]].append(r)
    spot_mid, spot_pf = [], []
    for rows in series.values():
        a = [r.get("spot_cb") for r in rows]
        m = [r.get("mid") for r in rows]
        pf = [r.get("p_fair") for r in rows]
        ok = [
            i
            for i in range(len(rows))
            if a[i] is not None and m[i] is not None and pf[i] is not None
        ]
        if len(ok) >= 3:
            spot_mid.append(([a[i] for i in ok], [m[i] for i in ok]))
            spot_pf.append(([a[i] for i in ok], [pf[i] for i in ok]))
    lead = {
        "spot_to_mid": kpi.lead_lag(spot_mid) if spot_mid else {},
        "spot_to_p_fair": kpi.lead_lag(spot_pf) if spot_pf else {},
    }
    # hot path
    order_hot = [r for r in run["streams"]["hot"] if r.get("kind") == "order"]
    lag_rows = [r for r in run["streams"]["hot"] if r.get("kind") == "lag"]
    hot = {}
    for key in ("book_to_decision_ms", "decision_to_send_ms", "sent_to_ack_ms"):
        xs = [r[key] for r in order_hot if r.get(key) is not None]
        hot[key] = {
            "n": len(xs),
            "p50": kpi.pctl(xs, 0.5),
            "p95": kpi.pctl(xs, 0.95),
            "p99": kpi.pctl(xs, 0.99),
        }
    hot["loop_lag_ms_p99_median_per_minute"] = statistics.median(
        [r["loop_lag_ms_p99"] for r in lag_rows if r.get("loop_lag_ms_p99") is not None] or [0.0]
    )
    hot["ws_lag_ms_p99_median_per_minute"] = statistics.median(
        [r["ws_lag_ms_p99"] for r in lag_rows if r.get("ws_lag_ms_p99") is not None] or [0.0]
    )
    # fields the app writes from its own counters: each is None for a run that predates it
    stats = (run["summary"] or {}).get("stats") or {}
    two_s = _app_field(run, "two_sided_s")
    two_up = _app_field(run, "two_sided_uptime")
    nomid_seen = "marks_no_mid" in stats or any(
        r.get("kind") == "mark" and _no_mid(r) for r in run["streams"]["fills"]
    )
    marks_missing = None if not nomid_seen else {
        **{str(h): 0 for h in kpi.HORIZONS}, **dict(missing)}
    shadow_nomid_seen = any(
        r.get("kind") == "mark" and _no_mid(r) for r in run["streams"]["shadow"]
    )
    shadow_marks_missing = None if not shadow_nomid_seen else {
        **{str(h): 0 for h in kpi.HORIZONS}, **dict(shadow_missing)}
    comp = [r for r in run["streams"]["competition"] if r.get("kind") == "penny"]
    roll = rolling_of(run) or {}
    cap = roll.get("capital", {})
    capture = (run["summary"] or {}).get("capture")
    gates = gate_rows(
        run,
        dict(
            n_windows=len(wins),
            n_fills=len(fills),
            net=net_c,
            mk5=mk.get("5"),
            fx=fx,
            unexplained=unexplained,
            app_net=app_net,
            worst=min((w.get("net_usd", 0.0) for w in wins), default=None),
            ack=ack_ms,
            kerr=kerr,
            close_err=close_err,
            cal=cal,
            genuine_rate=(genuine / attempts) if attempts else None,
            postonly_rate=(postonly_total / attempts) if attempts else None,
            attempts=attempts,
            ledger_delta=ledger_delta,
            venue_delta=venue_delta,
            fee=fee,
            rebate=rebate,
            tol=tol,
            kill_trips=kill_trips,
        ),
    )
    return {
        "run_id": run["run_id"],
        "environment": run["environment"],
        "root": run["root"],
        "manifest": man,
        "summary": run["summary"],
        "identity": man.get("identity", {}),
        "caps": man.get("guard_caps"),
        "convention": man.get("convention"),
        "orders": {
            "attempts": attempts,
            "placed": len(placed),
            "canceled": len(_ev(run, "canceled")),
            "rejected": len(_ev(run, "rejected")),
            "postonly_rejected": postonly_total,
            "postonly_candidates": cand,
            "guard_blocked": len(_ev(run, "guard_blocked")),
            "fills": len(fills),
            "contracts": round(contracts, 3),
        },
        "fill_rate": tfill,
        "quote_s": round(quote_s, 1),
        "live_s": round(live_s, 1),
        "uptime": None if live_s <= 0 else quote_s / live_s,
        "two_sided_s": two_s,
        "two_sided_uptime": two_up,
        "cooldown_skips": stats.get("cooldown_skips"),
        "marks_missing_no_mid": marks_missing,
        "inventory_abs_q": inv,
        "s_e_bp": {
            "n": len(s_e),
            "p50": kpi.pctl(s_e, 0.5),
            "p95": kpi.pctl(s_e, 0.95),
            "max": max(s_e, default=None),
        },
        "no_quote_s": {k: round(v, 1) for k, v in sorted(qt.items()) if k != "quoting"},
        "markout_c": mk,
        "markout_estimated_c": mk_est,
        "estimated_fills": {"n": len(est_rows)},
        "ghost_fills": ghost,
        "marks_dropped_late": dict(sorted(dropped.items())),
        "markout_side": mk_side,
        "markout_ttc": mk_ttc,
        "f_exit": fx,
        "net_c": net_c,
        "calibration": cal,
        "lead_lag": lead,
        "k_err_bp": {
            "n": len(kerr),
            "mean": sum(kerr) / len(kerr) if kerr else None,
            "sd": statistics.pstdev(kerr) if len(kerr) >= 2 else None,
        },
        "close_err_bp": {
            "n": len(close_err),
            "sd": statistics.pstdev(close_err) if len(close_err) >= 2 else None,
        },
        "ack_ms": ack_ms,
        "cancel_ms_p50": kpi.pctl(cancel_ms, 0.5),
        "cancel_ms_p95": kpi.pctl(cancel_ms, 0.95),
        "cancel_races": sum(1 for f in fills if f.get("cancel_race")),
        "queue": {
            "at_quote_p50": kpi.pctl([f.get("queue_at_quote") for f in fills], 0.5),
            "at_fill_p50": kpi.pctl([f.get("queue_at_fill") for f in fills], 0.5),
            "time_to_fill_s_p50": kpi.pctl([f.get("time_to_fill_s") for f in fills], 0.5),
        },
        "rejects": [
            {"status": s, "post_only": pdi, "count": v, "body": b}
            for (s, pdi, b), v in rej.most_common(12)
        ],
        "postonly_text_match": {"matched": matched, "total": postonly_total},
        "pnl": {
            "app_window_net_usd": round(app_net, 4),
            "ledger_delta_usd": ledger_delta,
            "venue_delta_usd": venue_delta,
            "fee_usd": round(fee, 4),
            "rebate_usd": round(rebate, 4),
            "tol_usd": tol,
        },
        "kill_trips": kill_trips,
        "breakers": _ev(run, "breaker"),
        "halts": len(_ev(run, "kill_switch")),
        "verify": verify,
        "shadow_curve": shadow_curve,
        "shadow_marks_missing_no_mid": shadow_marks_missing,
        "blocked_markout": blocked,
        "blocked_cost": blocked_cost,
        "regime": regime,
        "hot": hot,
        "competition": {"penny_events": len(comp), **(roll.get("competition") or {})},
        "capital": cap,
        "capture": capture,
        "crash": _ev(run, "crash"),
        "unknown_state": _ev(run, "unknown_state"),
        "gates": gates,
        "windows": len(wins),
        "traded": traded_windows(run),
        "fills_n": len(fills),
        "features": {"fills": len(fills), "shadow": len(shd)},
    }


def _horizon_key(h: str) -> tuple:
    """Numeric horizons in order, then the settlement mark."""
    return (0, int(h), "") if h.isdigit() else (1, 0, h)


def _private_postonly_texts(run: dict, rx) -> Counter:
    """The venue's text for each order a private frame reports rejected as a post-only cross
    (the execution beside the REJECTED order record, Dec 8 raw log), once per order id. Other
    rejections are not post-only and are left out."""
    seen: set[tuple[str, str]] = set()

    def walk(obj) -> None:
        if isinstance(obj, dict):
            o = obj.get("order")
            if isinstance(o, dict) and str(o.get("state") or "").endswith("REJECTED"):
                for holder in (obj, o):
                    text = str(holder.get("text") or "")
                    reason = str(holder.get("orderRejectReason") or "")
                    if rx.search(text) or reason == "ORD_REJECT_REASON_EXCHANGE_OPTION":
                        seen.add((str(o.get("id")), (text or reason)[:200]))
                        break
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for x in obj:
                walk(x)

    for r in run["streams"]["raw/private"]:
        with contextlib.suppress(Exception):
            walk(loads(r.get("raw", "")))
    return Counter(text for _, text in seen)


def verify_items(run: dict, rx) -> dict:
    """Answers the wire can settle: the VERIFY list in docs/mvp_live_us.md."""
    out: dict = {}
    venue = run["streams"]["raw/venue"]
    # post-only reject text: the HTTP 4xx ones, and the ones on private frames after a 200
    texts = Counter(
        ((r.get("resp") or "")[:200])
        for r in venue
        if r.get("path") == "/v1/orders"
        and r.get("status", 0) >= 400
        and (r.get("body") or {}).get("participateDontInitiate")
    )
    texts.update(_private_postonly_texts(run, rx))
    out["postonly_reject_texts"] = texts.most_common(5)
    out["postonly_regex"] = {
        "regex": run["params"].get("postonly_reject_re"),
        "all_match": bool(texts) and all(rx.search(t) for t in texts),
    }
    # fee and rebate field names (responses and private frames)
    fee_keys: dict[str, object] = {}

    def walk(obj, path=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                p2 = f"{path}.{k}" if path else k
                if re.search(r"fee|rebate|commission", k, re.I) and not isinstance(v, dict | list):
                    fee_keys.setdefault(p2, v)
                walk(v, p2)
        elif isinstance(obj, list):
            for x in obj[:20]:
                walk(x, path)

    for r in venue:
        body = r.get("body") if isinstance(r.get("body"), dict) else None
        with contextlib.suppress(Exception):
            walk(loads(r["resp"]) if r.get("resp") else None)
        if body is not None:
            walk(body)
    for r in run["streams"]["raw/private"]:
        with contextlib.suppress(Exception):
            walk(loads(r.get("raw", "")))
    out["fee_fields_seen"] = {k: v for k, v in list(fee_keys.items())[:20]}
    # does the venue's cash balance hold back resting bids? Settled once by the app's K11
    # classifier (audit 3.3), which logs balance_reserves_classified. Comparing balance snapshots
    # here was wrong: fills and settlements between two reads move the balance too (M13).
    classed = _ev(run, "balance_reserves_classified")
    if classed:
        c = classed[-1]
        out["balance_reserves_resting"] = {
            "verdict": "reserves" if c.get("reserves") else "does not reserve",
            "reserves": bool(c.get("reserves")),
            "diff": c.get("diff"),
            "reserved": c.get("reserved"),
            "t": c.get("t"),
            "events": len(classed),
        }
    else:
        out["balance_reserves_resting"] = {
            "verdict": "not settled",
            "reserves": None,
            "diff": None,
            "reserved": None,
            "t": None,
            "events": 0,
        }
    # good-till-date expiry and the short convention, from the venue checks
    checks = _ev(run, "venue_check")
    out["venue_checks"] = [
        {
            "check": (c.get("result") or {}).get("check"),
            "ok": (c.get("result") or {}).get("ok"),
            "convention": (c.get("result") or {}).get("convention"),
            "gone_after_gtt_s": (c.get("result") or {}).get("gone_after_gtt_s"),
            "state": (c.get("result") or {}).get("state"),
            "why": (c.get("result") or {}).get("why"),
        }
        for c in checks
    ]
    out["orders_expired_seen"] = sum(
        1 for r in _ev(run, "order_gone") if "EXPIRED" in str(r.get("state"))
    )
    # netPositionDecimal sign: only short positions (negative) are checked (M13). Long and flat
    # positions are not evidence about the sign convention, so they are not counted.
    signs = Counter()
    for r in venue:
        if r.get("path") == "/v1/portfolio/positions" and r.get("resp"):
            with contextlib.suppress(Exception):
                for pos in (loads(r["resp"]).get("positions") or {}).values():
                    net = pos.get("netPositionDecimal")
                    if net not in (None, "") and float(net) < 0:
                        signs["negative"] += 1
    out["net_position_sign_seen"] = dict(signs)
    return out


def p5_net_status(value: float | None, lo: float | None, hi: float | None) -> str:
    """Plan 12 Phase 5 net gate as a power target (Dec 8, W7-7): no data without a value;
    insufficient-n until the 95% interval exists and its half-width is at most P5_HALF_WIDTH_C;
    then pass if the lower bound is above 0, else fail."""
    if value is None:
        return "no data"
    if lo is None or hi is None or (hi - lo) / 2 > P5_HALF_WIDTH_C + 1e-12:
        return "insufficient-n"
    return "pass" if lo > 0 else "fail"


def gate_rows(run: dict, m: dict) -> list[dict]:
    """The plan's gates beside their thresholds (plan 12 Phase 5 and 13, and the B4 rule)."""
    l_w = float(run.get("params", {}).get("l_w_usd", 25.0))
    rows = []

    def add(gid, name, value, ci, n, min_n, threshold, passed, note="", manual=False):
        """manual: a human check with no number to test. Otherwise kpi.status decides: pass or
        fail when the sample is large enough, insufficient-n below it, no data if empty."""
        status = "manual" if manual else kpi.status(value, n, min_n, passed)
        rows.append(
            {
                "id": gid,
                "gate": name,
                "value": value,
                "ci": ci,
                "n": n,
                "min_n": min_n,
                "threshold": threshold,
                "status": status,
                "note": note,
            }
        )

    net = m["net"]
    lo, hi = net.get("lo"), net.get("hi")
    # Plan 12 Phase 5, restated Dec 8 as a power target (round 8 audit W7-7, user decision): run
    # until the window-clustered 95% interval's half-width is at most P5_HALF_WIDTH_C, then pass
    # if its lower bound is above 0. A wider interval is insufficient-n whatever the window count.
    half = None if lo is None or hi is None else (hi - lo) / 2
    add(
        "P5.net",
        "net per contract (c), 95% lower bound",
        net.get("value"),
        None if lo is None else round(lo, 3),
        m["n_windows"],
        0,
        f"interval half-width <= {P5_HALF_WIDTH_C}c, then lower bound > 0",
        None if net.get("value") is None else (lo is not None and lo > 0),
        note="" if half is None else f"half-width {half:.3f}c",
    )
    rows[-1]["status"] = p5_net_status(net.get("value"), lo, hi)
    mk5 = m["mk5"]
    add(
        "P5.mk5",
        "5 s markout (c per contract)",
        mk5.get("value"),
        None if mk5.get("lo") is None else round(mk5["lo"], 3),
        mk5.get("n_clusters"),
        3000,
        "no worse than paper by 0.3c (needs a paper run)",
        None,
        note="manual: compare with pl us-paper on the same windows",
        manual=True,
    )
    add(
        "P5.fexit",
        "f_exit (contracts exited as taker)",
        m["fx"].get("value"),
        None,
        m["n_fills"],
        200,
        "<= 10%",
        None if m["fx"].get("value") is None else m["fx"]["value"] <= 0.10,
    )
    add(
        "P5.worst",
        "worst window net P&L (USD)",
        m["worst"],
        None,
        m["n_windows"],
        0,
        f"> -${l_w:g} (L_w, this run's config)",
        None if m["worst"] is None else m["worst"] > -l_w,
    )
    add(
        "P5.unrec",
        "unreconciled position mismatches",
        m["unexplained"],
        None,
        None,
        0,
        "zero",
        m["unexplained"] == 0,
    )
    add(
        "P5.balance",
        "unexplained balance changes (kill 11)",
        sum(1 for k in m["kill_trips"] if k.get("name") == "k11_balance"),
        None,
        None,
        0,
        "zero (kill criterion 9)",
        not any(k.get("name") == "k11_balance" for k in m["kill_trips"]),
    )
    add(
        "P5.drills",
        "kill-switch drills",
        None,
        None,
        None,
        0,
        "passed (run and record them)",
        None,
        note="manual",
        manual=True,
    )
    add(
        "P5.e10",
        "E10 rule-change replay",
        None,
        None,
        None,
        0,
        "passed",
        None,
        note="manual: pl e10-replay",
        manual=True,
    )
    a = m["ack"]
    add(
        "K7.ack95",
        "ack latency p95 (s), E4 baseline",
        None if a["p95"] is None else a["p95"] / 1000,
        None,
        a["n"],
        200,
        "<= 0.15 s (E4 p95)",
        None if a["p95"] is None else a["p95"] / 1000 <= 0.15,
    )
    add(
        "K7.ack99",
        "ack latency p99 (s), kill 7 at 3x",
        None if a["p99"] is None else a["p99"] / 1000,
        None,
        a["n"],
        200,
        "<= 0.45 s (3 x 0.15 s)",
        None if a["p99"] is None else a["p99"] / 1000 <= 0.45,
    )
    add(
        "K6.genuine",
        "genuine order error rate",
        m["genuine_rate"],
        None,
        m["attempts"],
        20,
        "<= 5% (kill 6)",
        None if m["genuine_rate"] is None else m["genuine_rate"] <= 0.05,
    )
    add(
        "K6.postonly",
        "post-only reject rate",
        m["postonly_rate"],
        None,
        m["attempts"],
        20,
        "<= 50% (post-only breaker)",
        None if m["postonly_rate"] is None else m["postonly_rate"] <= 0.5,
    )
    kerr = m["kerr"]
    sd = statistics.pstdev(kerr) if len(kerr) >= 2 else None
    add(
        "B4.K",
        "K vs venue K: error sd (bp)",
        None if sd is None else round(sd, 3),
        None,
        len(kerr),
        30,
        "<= 0.5 bp",
        None if sd is None else sd <= 0.5,
    )
    ce = m["close_err"]
    csd = statistics.pstdev(ce) if len(ce) >= 2 else None
    add(
        "E5.close",
        "close average vs next K: error sd (bp)",
        None if csd is None else round(csd, 3),
        None,
        len(ce),
        30,
        "<= 0.5 bp (B4)",
        None if csd is None else csd <= 0.5,
    )
    cal = m["cal"]
    fl = cal["fair"]["log_loss"].get("value")
    ml = cal["mid"]["log_loss"].get("value")
    add(
        "P2.logloss",
        "model log loss vs mid log loss",
        fl,
        None,
        cal["n"],
        3000,
        "no worse than mid",
        None if fl is None or ml is None else fl <= ml,
        note=f"mid {_f(ml)}",
    )
    gap_lv = (
        None
        if m["ledger_delta"] is None or m["venue_delta"] is None
        else round(m["ledger_delta"] - m["venue_delta"], 4)
    )
    add(
        "P1.fees",
        "P&L: ledger vs venue balance (USD gap)",
        gap_lv,
        None,
        m["n_fills"],
        0,
        "within tolerance + estimated rebates",
        None if gap_lv is None else abs(gap_lv) <= m["tol"] + m["rebate"],
        # The app counts settled windows only, so a window open at the stop shows here as a
        # gap, not an error (audit W7-3).
        note="app (realised, settled windows only) minus ledger: "
        + _f(None if m["ledger_delta"] is None else round(m["app_net"] - m["ledger_delta"], 4), 4),
    )
    return rows


# ---- rendering ----------------------------------------------------------------------------
def render(r: dict) -> str:
    L: list[str] = []
    w = L.append
    m = r["manifest"]
    w(
        f"RUN {r['run_id']}  environment {r['environment']}  convention={r['convention']}  exit={(r['summary'] or {}).get('exit_reason', 'NO SUMMARY (run did not stop cleanly)')}"
    )
    w(f"root: {r['root']}")
    ident = r["identity"]
    w(
        f"code: commit {ident.get('git_commit')} dirty={ident.get('git_dirty')} "
        f"(tracked {ident.get('tracked_changes')}, untracked {ident.get('untracked_files')})"
    )
    w(f"caps: {r['caps']}")
    w(
        f"start: cash {m.get('start', {}).get('cash')}  clock {m.get('start', {}).get('clock_offset_ms')} ms  "
        f"open orders at start {len(m.get('start', {}).get('open_orders', []))}"
    )
    o = r["orders"]
    w("\n== ORDERS AND FILLS")
    w(
        f"attempts {o['attempts']}  placed {o['placed']}  canceled {o['canceled']}  rejected "
        f"{o['rejected']}  post-only rejects {o['postonly_rejected']} (candidates {o['postonly_candidates']})"
        f"  guard-blocked {o['guard_blocked']}"
    )
    w(
        f"fills {o['fills']}  contracts {o['contracts']}  fills per quote-minute "
        f"{_f(r['fill_rate']['per_quote_minute'])}  windows quoted {r['fill_rate']['windows_quoted']}"
        f"  with a fill {r['fill_rate']['windows_with_fill']}  quoting uptime {_f(r['uptime'])}"
        f"  two-sided uptime {_f(r['two_sided_uptime'])}"
    )
    w(f"cooldown skips (requote cooldown, not 429s): {_f(r['cooldown_skips'])}")
    g = r["ghost_fills"]
    w(
        f"ghost fills (kill switch 9: venue fill we did not see, assumed price and time; in no "
        f"markout or per-contract KPI): {g['n']} fills, {g['contracts']} contracts, {g['windows']} "
        f"windows; P&L inside the app's window net {g['pnl_in_app_net_usd']} USD"
    )
    tw = r.get("traded") or {}
    if tw:
        w(
            f"traded windows {tw['n']} scored (app {tw['n_app']}, rebuilt after the stop "
            f"{tw['n_offline']}, unscored {tw['n_unscored']})  win share {_f(tw['win_share'])}  "
            f"mean {_f(tw['mean_c'])} c/window  total {tw['total_usd']} USD  "
            f"avg win {_f(tw['avg_win_c'])} c  avg loss {_f(tw['avg_loss_c'])} c"
        )
    w(
        f"windows settled {r['windows']}  queue at quote (p50) {_f(r['queue']['at_quote_p50'])}  "
        f"at fill (p50) {_f(r['queue']['at_fill_p50'])}  time to fill p50 {_f(r['queue']['time_to_fill_s_p50'])} s  "
        f"cancel races {r['cancel_races']}"
    )
    w("\n== LATENCY (ack = create response; cancel = cancel response)")
    a = r["ack_ms"]
    w(f"ack ms p50 {_f(a['p50'], 1)}  p95 {_f(a['p95'], 1)}  p99 {_f(a['p99'], 1)}  n {a['n']}")
    w(f"cancel ms p50 {_f(r['cancel_ms_p50'], 1)}  p95 {_f(r['cancel_ms_p95'], 1)}")
    h = r["hot"]
    for k in ("book_to_decision_ms", "decision_to_send_ms", "sent_to_ack_ms"):
        w(
            f"hot {k}: p50 {_f(h[k]['p50'], 2)} p95 {_f(h[k]['p95'], 2)} p99 {_f(h[k]['p99'], 2)} n {h[k]['n']}"
        )
    w(
        f"event loop lag p99 (median of minutes) {_f(h['loop_lag_ms_p99_median_per_minute'], 2)} ms; "
        f"WS transact-to-receipt p99 (median of minutes) {_f(h['ws_lag_ms_p99_median_per_minute'], 2)} ms"
    )
    w("\n== REJECTS (raw venue responses to POST /v1/orders, with the venue's text)")
    for x in r["rejects"]:
        w(f"  {x['count']:>3} x HTTP {x['status']} post_only={x['post_only']}: {x['body']}")
    w(
        f"post-only text matches postonly_reject_re: {r['postonly_text_match']['matched']} of "
        f"{r['postonly_text_match']['total']} participate-flag rejects"
    )
    w("\n== P&L THREE WAYS (USD)")
    p_ = r["pnl"]
    w(f"app (window net, fees and rebates estimated): {p_['app_window_net_usd']}")
    w(
        f"ledger (sum of ledger cash this run): {_f(p_['ledger_delta_usd'], 4)}  "
        f"gap app-ledger {_f(None if p_['ledger_delta_usd'] is None else round(p_['app_window_net_usd'] - p_['ledger_delta_usd'], 4), 4)}"
    )
    w(
        f"venue balance change: {_f(p_['venue_delta_usd'], 4)}  (tolerance {p_['tol_usd']} + rebates; "
        f"fees {p_['fee_usd']}, rebates {p_['rebate_usd']})"
    )
    w("\n== MARKOUTS (cents per contract, window-clustered 95% interval; + is favourable)")
    for hk, v in r["markout_c"].items():
        w(f"  {hk:>6}: {_ci(v)}  fills {v.get('n_fills')}")
    w(
        f"  marks dropped as late (lag past the horizon, or book older than 1 s at t+h): "
        f"{r['marks_dropped_late'] or 'none'}"
    )
    mm = r["marks_missing_no_mid"]
    for hk in (sorted(mm, key=_horizon_key) if mm is not None else ("1", "5", "30", "60")):
        n = "-" if mm is None else mm[hk]
        label = "settle" if hk == "settle" else f"{hk} s"
        w(f"  {label} marks missing (no mid): {n}")
    est = r["estimated_fills"]["n"]
    w(
        f"  estimated-time fills: {est} (time is the midpoint of a reconcile interval). Their 1 s "
        f"and 5 s marks are NOT in the table above and NOT comparable with it:"
    )
    for hk in ("1", "5"):
        v = r["markout_estimated_c"].get(hk, {})
        w(f"    {hk} s, estimated-time fills only: {_ci(v)}  fills {v.get('n_fills')}")
    for side, v in r["markout_side"].items():
        w(f"  side {side}: 5 s {_ci(v.get('5', {}))}")
    for b_, v in r["markout_ttc"].items():
        w(f"  time to close {b_}: 5 s {_ci(v.get('5', {}))}")
    w(f"f_exit (taker share of contracts): {_ci(r['f_exit'], 3)}")
    w(f"net P&L per contract (c): {_ci(r['net_c'], 3)}")
    w("\n== KILL SWITCHES, BREAKERS AND TIME NOT QUOTING")
    for k in r["kill_trips"]:
        w(f"  TRIP {k.get('t')}: {k.get('name')} {k.get('state')}: {k.get('reason')}")
    for b_ in r["breakers"]:
        w(f"  breaker: {b_.get('why')}")
    w(f"  not quoting, seconds by reason: {r['no_quote_s']}")
    w(f"  quoting seconds {r['quote_s']} of live {r['live_s']}")
    inv = r["inventory_abs_q"]
    w(
        f"  inventory |q| (time-weighted): mean {_f(inv.get('mean'))} max {_f(inv.get('max'))} contracts"
    )
    se = r["s_e_bp"]
    w(
        f"  nowcast residual sd s_e (bp, limit 0.5): p50 {_f(se['p50'])} p95 {_f(se['p95'])} max {_f(se['max'])} (n {se['n']})"
    )
    w("\n== VERIFY ANSWERS (from the wire)")
    v = r["verify"]
    w(f"  post-only reject text: {v['postonly_reject_texts'] or 'none seen'}")
    w(f"  post-only regex: {v['postonly_regex']}")
    w(f"  fee and rebate fields seen: {v['fee_fields_seen'] or 'none'}")
    br = v["balance_reserves_resting"]
    w(
        f"  balance reserves resting bids: {br['verdict']}"
        + (
            ""
            if br["verdict"] == "not settled"
            else f" (diff {br['diff']} USD, reserved {br['reserved']} USD; "
            f"{br['events']} classification event(s))"
        )
    )
    w(
        f"  good-till-date expiry and convention checks: {v['venue_checks'] or 'no venue checks ran'}"
    )
    w(f"  orders seen expiring (EXPIRED): {v['orders_expired_seen']}")
    w(f"  netPositionDecimal sign seen: {v['net_position_sign_seen'] or 'none'}")
    w("\n== SHADOW LADDER (hypothetical quotes; markouts in c per contract)")
    for k, x in r["shadow_curve"].items():
        w(f"  {k:>22}: 5 s {_ci(x.get('5', {}))}  settle {_ci(x.get('settle', {}))}")
    mm = r.get("shadow_marks_missing_no_mid")
    horizons = sorted(mm, key=_horizon_key) if mm is not None else map(str, kpi.HORIZONS)
    for hk in horizons:
        n = "-" if mm is None else mm[hk]
        label = "settle" if hk == "settle" else f"{hk} s"
        w(f"  {label} shadow marks missing (no mid): {n}")
    w(f"  counterfactual edge of each blocking reason, ladder slot {LADDER_SLOT} only "
      f"(cost = -edge if positive):")
    for reason, x in r["blocked_cost"].items():
        w(
            f"    {reason:>40}: fills {x['fills']} contracts {x['contracts']} settle "
            f"{_f(x['settle_c_per_contract'], 3)} c, USD {x['edge_usd']}"
        )
    w("\n== COMPETITORS, MODEL, REGIME, CAPITAL")
    c = r["competition"]
    w(
        f"  pennied events {c.get('penny_events')}; pennied share {_f(c.get('pennied_share'))}; "
        f"alone at our price share {_f(c.get('alone_share'))}; pennied after ms p50 {_f(c.get('pen_after_ms_p50'), 1)}"
    )
    w(
        f"  requote after spot move ms p50 {_f(c.get('requote_ms_p50'), 1)} p95 {_f(c.get('requote_ms_p95'), 1)}; "
        f"touch changes {c.get('touch_changes')}; levels p50 bid {_f(c.get('levels_bid_p50'))} ask {_f(c.get('levels_ask_p50'))}"
    )
    ll = r["lead_lag"]
    w(
        f"  lead-lag spot->mid (corr of 1 s changes, lag k: mid moves k s after spot): "
        f"{ {k: _f(x) for k, x in ll['spot_to_mid'].items()} }"
    )
    w(
        f"  lead-lag spot->p_fair: {{ {', '.join(f'{k}: {_f(x)}' for k, x in ll['spot_to_p_fair'].items())} }}"
    )
    cal = r["calibration"]
    w(
        f"  p_fair vs outcome (n {cal['n']}): Brier {_ci(cal['fair']['brier'])}  log loss {_ci(cal['fair']['log_loss'])}"
    )
    w(f"  mid vs outcome: Brier {_ci(cal['mid']['brier'])}  log loss {_ci(cal['mid']['log_loss'])}")
    w(
        f"  K error vs venue K (bp): n {r['k_err_bp']['n']} mean {_f(r['k_err_bp']['mean'])} sd {_f(r['k_err_bp']['sd'])}; "
        f"close average vs next K sd {_f(r['close_err_bp']['sd'])} bp (n {r['close_err_bp']['n']})"
    )
    rg = r["regime"]
    w(
        f"  regime: median realized vol {_f(rg['median_vol_bp'])} bp/s; net USD by vol: {rg['split']}"
    )
    cp = r["capital"]
    w(
        f"  capital: share of $10 cap mean {_f(cp.get('share_mean'))} max {_f(cp.get('share_max'))}; "
        f"P&L per dollar-hour {_f(cp.get('pnl_per_dollar_hour'), 5)}"
    )
    w(
        f"  features: {r['features']['fills']} fill rows, {r['features']['shadow']} shadow fill rows; "
        f"perp basis and E7 signals join from `pl record-signals` by time"
    )
    w("\n== CAPTURE HEALTH")
    cap = r["capture"] or {}
    w(f"  failed {cap.get('failed')}  dropped {cap.get('dropped')}  records {cap.get('records')}")
    w(f"  crash events {len(r['crash'])}; unknown order state events {len(r['unknown_state'])}")
    w("\n== GATES (plan 12 Phase 5, 13 and B4; pass or fail only where n is enough)")
    w(f"  {'gate':<11}{'value':>12} {'n':>6} {'min n':>6}  {'status':<16} threshold")
    for g in r["gates"]:
        val = g["value"]
        vs = "-" if val is None else (f"{val:.4f}" if isinstance(val, float) else str(val))
        w(
            f"  {g['id']:<11}{vs:>12} {_f(g['n'], 0):>6} {g['min_n']:>6}  {g['status']:<16} "
            f"{g['threshold']}  {g['gate']}{'  [' + g['note'] + ']' if g['note'] else ''}"
        )
    w(
        "  small samples: a $10 pilot has few windows. Intervals are wide; read the n before any value."
    )
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--run", help="run id (default: the latest manifest)")
    ap.add_argument(
        "--root",
        default=str(DEFAULT_ROOT),
        help="run directory: data/live_us/live (default) or data/live_us/paper",
    )
    ap.add_argument("--json", help="write the report as JSON")
    a = ap.parse_args(argv)
    run = load_run(Path(a.root), a.run)
    rep = build(run)
    print(render(rep))
    if a.json:
        Path(a.json).write_text(json.dumps(rep, indent=2, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
