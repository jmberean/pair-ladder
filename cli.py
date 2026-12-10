"""pl: command-line entry point for the research pipeline.

  pl backfill --product btc-5m --start 2026-11-29T16:25 --end 2026-11-30T16:25
  pl census   --product btc-5m --start 2026-11-29T16:25 --end 2026-11-30T16:25
  pl coverage --product btc-5m --start ... --end ...
  pl record-books --product btc-5m [--duration 3600]
  pl record-brti [--duration 3600]
  pl stream-brti [--duration 3600]
  pl validate-brti [--table brti_proxy_ws]
  pl us-check [--public]           Polymarket US: read-only account and market check
  pl us-probe --live               Polymarket US: post-only order lifecycle probes
  pl us-maker --live [--duration]  Polymarket US: $10-capped plumbing maker on BTC 5m
  pl us-live --live [--duration] [--skip-doc-check]  the plan's live maker ($10 guard) + dashboard
  pl check-docs [--approve] [--state PATH]  venue docs and notices check (plan 7.2, cron)
  pl us-paper [--duration] [--ui-port] [--latency-ms]  the live app on a paper venue (no orders)
  pl us-record [--duration] [--check]  Polymarket US: record Up/Down prints and books
  pl us-tns [--day D | --start D --end D | --last N]  daily Time & Sales (all fills)
  pl us-settle --start D --end D   settled market records for Time & Sales windows
  pl us-match --day D [--product]  Time & Sales vs recorded prints: coverage, sides
  pl us-census --product btc-5m --start ... --end ...  E2 on Polymarket US
  pl us-e3 --day D [--product] [--latency-ms]  back-of-queue phantom maker (E3)
  pl record-signals [--duration]   Coinbase spot/perp trades and ticker, Kalshi 15m book
  pl us-latency --date D           E4 latency report from the raw log
  pl fit-blend [--product btc-5m]  fit the model-to-market blend (7.3) on US history
  pl e10-replay [--venue all|intl|us] [--product P]  E10 rule-change monitor replay
  pl fit-vol [--horizons 60,300,900] [--wf-train-days 5] [--no-live]  E6 vol comparison
  pl e5-proxy [--json PATH]        E5 proxy K/close & Kalman nowcast evaluation
  pl us-toxicity [--date D] [--product btc-5m] [--lead-ms 0]  E7 causal toxicity signals
  pl us-e3-audit --day D [--product btc-5m] [--mode both|bias|sweep]  E2 bias & E3 sweep
  pl rate-budget [--date D] [--bench-n 10000]  E1/B6 rate budget, E4 spans, Q14 stalls
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from config import loader

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from metadata.monitor import DocPageMonitor, NoticesDiff, PageDiff


def _ts(s: str) -> int:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--env", default="research")
    p.add_argument("--product", default="btc-5m")
    p.add_argument("--start", required=True, help="UTC ISO time, inclusive (window start)")
    p.add_argument("--end", required=True, help="UTC ISO time, exclusive (window start)")
    p.add_argument("-v", "--verbose", action="store_true")


def _day_ranges(start: int, end: int) -> list[tuple[int, int]]:
    """Split [start, end) at UTC midnights, newest day first."""
    out = []
    hi = end
    while hi > start:
        lo = max(start, (hi - 1) // 86400 * 86400)
        out.append((lo, hi))
        hi = lo
    return out


def cmd_backfill(a: argparse.Namespace, cfg: dict) -> int:
    from recorder.backfill import backfill
    from recorder.store import Store
    from venues.pm_intl_ro.client import HttpSettings, IntlReadOnlyClient

    prod = loader.product(cfg, a.product)
    store = Store(cfg["data"]["root"], prod.name)
    failed = 0

    async def go() -> None:
        nonlocal failed
        async with IntlReadOnlyClient(HttpSettings.from_config(cfg)) as c:
            for lo, hi in _day_ranges(_ts(a.start), _ts(a.end)):
                rep = await backfill(c, store, prod, lo, hi, refetch=a.refetch)
                day = datetime.fromtimestamp(lo, UTC).strftime("%Y-%m-%d")
                print(f"{day}: {rep.summary()}", flush=True)
                for ws, err in sorted(rep.failed.items()):
                    print(f"  failed {ws}: {err}", flush=True)
                failed += len(rep.failed)
            print(c.stats_summary(), flush=True)

    asyncio.run(go())
    return 1 if failed else 0


def cmd_record_books(a: argparse.Namespace, cfg: dict) -> int:
    from recorder.books import BookRecorder
    from recorder.store import Store
    from venues.pm_intl_ro.client import HttpSettings, IntlReadOnlyClient

    prod = loader.product(cfg, a.product)
    store = Store(cfg["data"]["root"], prod.name)

    async def go():
        async with IntlReadOnlyClient(HttpSettings.from_config(cfg)) as c:
            st = await BookRecorder(c, store, prod, cfg["books"]).run(a.duration)
            print(st, flush=True)
            print(c.stats_summary(), flush=True)

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(go())
    return 0


def cmd_record_brti(a: argparse.Namespace, cfg: dict) -> int:
    from index.recorder import BrtiRecorder, summarize
    from recorder.store import Store

    store = Store(cfg["data"]["root"], "btc-usd", venue="index")
    rec = BrtiRecorder(cfg, store)
    rows: list[dict] = []
    orig_flush = rec.flush

    def flush_keep() -> None:
        rows.extend(rec.rows)
        orig_flush()

    rec.flush = flush_keep  # type: ignore[method-assign]
    with contextlib.suppress(KeyboardInterrupt):
        st = asyncio.run(rec.run(a.duration))
        print(st)
    if rows:
        import polars as pl

        print(summarize(pl.DataFrame(rows, infer_schema_length=None), list(rec.sources)))
    return 0


def cmd_stream_brti(a: argparse.Namespace, cfg: dict) -> int:
    import json as _json

    from index.stream_recorder import StreamRecorder
    from recorder.store import Store

    rec = StreamRecorder(cfg, Store(cfg["data"]["root"], "btc-usd", venue="index"),
                         sample_ms=a.sample_ms, nowcast_ms=a.nowcast_ms)
    with contextlib.suppress(KeyboardInterrupt):
        st = asyncio.run(rec.run(a.duration))
        print(st)
    for name, h in (rec.last_health or rec.health()).items():
        print(f"  {name:<10} {_json.dumps(h)}")
    return 0


def cmd_validate_brti(a: argparse.Namespace, cfg: dict) -> int:
    import polars as pl

    from index.validate import (
        compare,
        diagnose,
        fetch_rtis,
        format_diagnosis,
        format_stats,
        parse_rtis,
    )
    from recorder.store import Store

    store = Store(cfg["data"]["root"], "btc-usd", venue="index")
    if a.reference:
        rtis = pl.read_parquet(a.reference)
    elif a.page_file:
        rtis = parse_rtis(Path(a.page_file).read_text())
    else:
        rtis = fetch_rtis(cfg["http"]["user_agent"])
        out = store.base / "brti_reference" / f"{rtis['ts'][0]}_{rtis['ts'][-1]}.parquet"
        out.parent.mkdir(parents=True, exist_ok=True)
        rtis.write_parquet(out)  # keep every reference pull; the page only holds an hour
        print(f"saved {rtis.height} reference prints to {out}")
    proxy = store.scan(a.table).collect()
    lo, hi = rtis["ts"].min(), rtis["ts"].max()
    print(f"reference {rtis.height} prints, {lo} to {hi}")
    proxy = proxy.filter(pl.col("calc_ms").is_between((lo - 5) * 1000, (hi + 5) * 1000))
    stats = compare(proxy, rtis)
    print(format_stats(stats))
    if stats:
        best = min(stats, key=lambda s: s.sd_bp)
        print(format_diagnosis(diagnose(proxy, rtis, best.offset_s)))
    return 0


def cmd_census(a: argparse.Namespace, cfg: dict) -> int:
    from census.maker_census import CensusParams
    from census.report import format_result, to_json
    from recorder.store import Store

    prod = loader.product(cfg, a.product)
    store = Store(cfg["data"]["root"], prod.name)
    s, e = _ts(a.start), _ts(a.end)
    import numpy as np
    import polars as pl

    from census.maker_census import census_cells, prepare_markets, run_census_cells
    from census.wallets import day_ranges, wallet_split_chunked

    params = CensusParams.from_config(cfg)
    markets = store.load("markets", s, e)
    expected = len(prod.window_starts(s, e))
    pm = prepare_markets(markets.filter(pl.col("up_won").is_not_null()))
    # Fills are reduced to per-window bucket totals one UTC day at a time, so a month
    # of fills is never held in memory at once.
    cells = []
    for lo, hi in day_ranges(s, e):
        mk_day = pm.filter(pl.col("window_start").is_between(lo, hi - 1))
        if mk_day.height:
            cells.append(census_cells(mk_day, store.load("trades_taker", lo, hi), prod, params))
    res = run_census_cells(pm, pl.concat(cells), prod, params)
    if not a.no_wallets:
        rng = np.random.default_rng(params.bootstrap_seed + 1)
        for r in res.regimes:
            r.wallets, r.maker_minus_taker_pnl = wallet_split_chunked(
                store.load, pm.filter(pl.col("regime") == r.regime), prod, params, rng)
    resolved = sum(r.n_windows for r in res.regimes)
    print(f"Coverage: {resolved} resolved windows of {expected} in range\n")
    print(format_result(res))
    if a.json:
        Path(a.json).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json).write_text(to_json(res))
        print(f"JSON written to {a.json}")
    return 0


def cmd_coverage(a: argparse.Namespace, cfg: dict) -> int:
    from recorder.store import Store

    prod = loader.product(cfg, a.product)
    store = Store(cfg["data"]["root"], prod.name)
    wins = prod.window_starts(_ts(a.start), _ts(a.end))
    missing = [w for w in wins if not store.has_window(w)]
    print(f"{len(wins) - len(missing)}/{len(wins)} windows present")
    for w in missing[:50]:
        print("  missing", datetime.fromtimestamp(w, UTC).isoformat(), w)
    return 0 if not missing else 1


def _us_client(cfg: dict, keyed: bool, *, io_log=None, scrubber=None):
    from risk.guard import Caps, Guard
    from venues.pm_us.auth import load_signer
    from venues.pm_us.client import UsClient, UsSettings

    guard = Guard(Caps.from_config(cfg), cfg["us"]["short_price_convention"])
    signer = load_signer(cfg) if keyed else None
    return UsClient(UsSettings.from_config(cfg), signer, guard.check, io_log=io_log,
                    scrubber=scrubber, guard_release=guard.release,
                    kill_check=guard.killed), guard


def cmd_fit_blend(a: argparse.Namespace, cfg: dict) -> int:
    """Plan 7.3 blend on settled windows: rebuilt index, Time & Sales prices, outcomes."""
    import numpy as np
    import polars as pl

    from model.blend_fit import FitConfig, build_samples, load_averages, load_index, report
    from recorder import tns
    from recorder.us_settle import load_markets
    from strategy.live.params import LiveParams

    root = Path(cfg["record"]["data_root"])
    lp = LiveParams.from_config(cfg)
    fc = FitConfig(sigma_floor_bp=lp.sigma_floor_bp, sigma_cap_bp=lp.sigma_cap_bp,
                   ret_s=lp.sigma_return_s, halflife_s=lp.sigma_halflife_s,
                   band_lo=lp.min_abs_moneyness, band_hi=lp.max_abs_moneyness)
    t0, x = load_index(root, a.product.split("-")[0])
    ref_files = sorted((root / "index" / "btc-usd" / "brti_reference").glob("*.parquet"))
    if ref_files and a.product.startswith("btc"):
        ref = pl.concat([pl.read_parquet(f) for f in ref_files]).unique("ts").sort("ts")
        ref = ref.filter((pl.col("ts") >= t0 + 3600) & (pl.col("ts") < t0 + x.size))
        if ref.height:
            idx = ref["ts"].to_numpy() - t0
            err = (x[idx] - ref["brti"].to_numpy()) / ref["brti"].to_numpy() * 1e4
            print(f"index rebuild vs {ref.height} BRTI prints: sd {err.std():.3f} bp, "
                  f"p99 |err| {np.percentile(np.abs(err), 99):.3f} bp")
    # causal by default (Dec 8): each sample's index uses averages up to its own second only
    avg = (None if getattr(a, "two_sided", False)
           else load_averages(root, a.product.split("-")[0])[1])
    df = build_samples(load_markets(root, a.product), tns.load(root, a.product), t0, x, fc,
                       avg=avg)
    if df.is_empty():
        raise SystemExit("no samples: need settled windows, Time & Sales and the series")
    r = report(df, fc, reps=a.reps)
    fa, fb = r["fit_all"], r["fit_band"]
    print(f"{r['samples']} samples, {r['windows']} windows, days {r['days'][0]} to "
          f"{r['days'][-1]}; band {r['band_samples']} samples, {r['band_windows']} windows")
    print(f"z scale (Phi(c z)): c = {r['z_scale']:.3f}")
    for name, f in (("all", fa), ("band", fb)):
        print(f"{name:>4}: w {f['w']:.3f} [{f['w_ci'][0]:.3f}, {f['w_ci'][1]:.3f}]  "
              f"free a {f['a']:+.3f} b1 {f['b1']:.3f} [{f['b1_ci'][0]:.3f}, "
              f"{f['b1_ci'][1]:.3f}] b2 {f['b2']:.3f} [{f['b2_ci'][0]:.3f}, "
              f"{f['b2_ci'][1]:.3f}]")
    print("two-piece w (tau <= 60 s, tau > 60 s): all "
          f"{r['two_piece_all'][0]:.3f}, {r['two_piece_all'][1]:.3f}; band "
          f"{r['two_piece_band'][0]:.3f}, {r['two_piece_band'][1]:.3f}")
    for name in ("oos_all", "oos_band"):
        print(f"{name} (leave-one-day-out, log loss vs market, window-clustered 95%):")
        for row in r[name]:
            print(f"  {row['method']:<16} {row['log_loss']:.5f}  {row['vs_market']:+.5f} "
                  f"[{row['lo']:+.5f}, {row['hi']:+.5f}]")
    print("calibration, max |gap| pp over deciles with n >= 200:",
          json.dumps(r["calibration_max_gap_pp"]))
    print(f"b1 reliably above 0 in the band: {r['b1_reliable_in_band']} -> live "
          f"model_weight {r['live_model_weight']}")
    if a.json:
        Path(a.json).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json).write_text(json.dumps(r, indent=2, default=float))
    return 0


def cmd_us_check(a: argparse.Namespace, cfg: dict) -> int:
    import json

    from venues.pm_us.probe import check

    async def go() -> dict:
        client, _ = _us_client(cfg, keyed=not a.public)
        async with client:
            return await check(client, cfg["maker"]["asset"], cfg["maker"]["horizon"])

    print(json.dumps(asyncio.run(go()), indent=2, default=str))
    return 0


def cmd_us_probe(a: argparse.Namespace, cfg: dict) -> int:
    from venues.pm_us.probe import probe

    if not a.live:
        print("us-probe places real (post-only, far from the touch) orders on Polymarket US."
              "\nRe-run with --live to proceed.")
        return 2
    if why := _account_lock(cfg):
        print(f"us-probe not started: {why}")
        return 2

    async def go():
        client, guard = _us_client(cfg, keyed=True)
        async with client:
            return await probe(client, guard, cfg, Path(cfg["data_root"]) / "probes")

    rep = asyncio.run(go())
    print(f"market {rep.market}")
    for st in rep.steps:
        mark = {True: "ok  ", False: "FAIL", None: "--  "}[st.ok]
        ms = f"{st.ms:7.1f} ms" if st.ms is not None else " " * 10
        print(f"  {mark} {ms}  {st.name}")
    for k in ("abort", "good_till_date", "post_only_honoured", "short_price_convention",
              "ws_error", "ws_heartbeats"):
        if k in rep.findings:
            print(f"  {k}: {rep.findings[k]}")
    print(f"  ws messages: {len(rep.findings.get('ws_messages', []))}; report saved under "
          f"{cfg['data_root']}/probes/")
    return 0 if all(st.ok is not False for st in rep.steps) else 1


def cmd_us_maker(a: argparse.Namespace, cfg: dict) -> int:
    import json

    from strategy.mvp_maker import EventLog, Maker, MakerParams

    if not a.live:
        print("us-maker quotes real money on Polymarket US (hard cap: "
              f"${cfg['guard']['max_loss_usd']:.2f} worst case). Re-run with --live.")
        return 2
    if why := _account_lock(cfg):
        print(f"us-maker not started: {why}")
        return 2

    async def go() -> dict:
        client, guard = _us_client(cfg, keyed=True)
        async with client:
            m = Maker(client, guard, MakerParams.from_config(cfg),
                      cfg["us"]["short_price_convention"], EventLog(Path(cfg["data_root"])))
            return await m.run(a.duration)

    with contextlib.suppress(KeyboardInterrupt):
        print(json.dumps(asyncio.run(go()), indent=2))
    return 0


# ---- venue docs and notices check (plan 7.2) -----------------------------------------------

DOC_STATE_FILE = "docs_monitor.json"
DOC_CHECK_UA = "metadata-monitor/1.0"   # generic client name: no project details in requests


def doc_state_path(cfg: dict) -> Path:
    return Path(cfg["data_root"]) / DOC_STATE_FILE


def fetch_doc_pages(pages: Mapping[str, str], *, timeout_s: float = 15.0,
                    pause_s: float = 1.0, transport=None) -> tuple[dict[str, str], dict[str, str]]:
    """GET each configured page once, one at a time, pausing between requests.

    Returns (bodies, errors) keyed by page name. A failed page is an error, not a change.
    """
    import httpx

    bodies: dict[str, str] = {}
    errors: dict[str, str] = {}
    kw: dict = {"timeout": timeout_s, "follow_redirects": True,
                "headers": {"User-Agent": DOC_CHECK_UA}}
    if transport is not None:
        kw["transport"] = transport
    with httpx.Client(**kw) as http:
        for i, (name, url) in enumerate(pages.items()):
            if i and pause_s > 0:
                time.sleep(pause_s)
            try:
                resp = http.get(url)
                resp.raise_for_status()
                bodies[name] = resp.text
            except httpx.HTTPError as e:
                errors[name] = f"{type(e).__name__}: {e}"
    return bodies, errors


def load_doc_monitor(path: Path) -> DocPageMonitor:
    """The stored DocPageMonitor (its baselines and notices baseline), or a fresh one."""
    from metadata.monitor import US_DOC_PAGES, DocPageMonitor

    if path.exists():
        mon = DocPageMonitor.from_dict(json.loads(path.read_text()))
    else:
        mon = DocPageMonitor()
    mon.pages = dict(US_DOC_PAGES)   # the configured pages, not whatever an older file holds
    return mon


def save_doc_monitor(mon: DocPageMonitor, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(mon.to_dict(), indent=2, default=str))
    tmp.replace(path)


@dataclass
class DocCheck:
    """One docs and notices check.

    `changed` and `notices` are what differs from the approved baseline. `accepted` means they
    were approved in this run (`--approve`), so they are reported but no longer pending. A page
    that could not be fetched is in `errors`: it was not verified, so the check is not ok.
    """
    changed: dict[str, PageDiff]
    notices: NoticesDiff | None
    errors: dict[str, str]
    first_run: list[str]
    approved: list[str]
    accepted: bool
    # --approve was asked for while a page could not be fetched: nothing was approved.
    refused: bool = False

    @property
    def pending(self) -> bool:
        """A change, or a page with no approved baseline yet, that nobody has approved."""
        return bool((self.changed or self.notices is not None or self.first_run)
                    and not self.accepted)

    @property
    def ok(self) -> bool:
        return not self.pending and not self.errors

    @property
    def exit_code(self) -> int:
        """0 ok, 1 a change or a new baseline awaiting --approve, 2 a page could not be checked
        (including a refused --approve)."""
        if self.refused:
            return 2
        if self.pending:
            return 1
        return 2 if self.errors else 0


def run_doc_check(state_path: Path, *, approve: bool = False,
                  fetch: Callable | None = None,
                  monitor: DocPageMonitor | None = None) -> DocCheck:
    """Fetch the venue's doc and notices pages, diff them against the stored baselines, save state.

    Used by `pl check-docs` and as the pre-flight of `pl us-live`. A page with no stored baseline
    records one and is not a change. A changed page stays pending, and is reported on every run,
    until it is approved (`approve=True`). `fetch(pages) -> (bodies, errors)` and `monitor` can be
    injected; by default the live pages are fetched.
    """
    mon = monitor if monitor is not None else load_doc_monitor(state_path)
    bodies, errors = (fetch or fetch_doc_pages)(mon.pages)
    first_run = sorted(n for n in bodies if mon.baseline_snapshot(n) is None)
    notices_first = not mon.has_notices_baseline and "notices" in bodies
    for name, body in bodies.items():
        url = mon.pages.get(name)
        if name == "notices":
            mon.check_notices(body, url=url)
        mon.check_page(name, body, url=url)
    changed = mon.pending_page_diffs()
    notices = mon.pending_notices_diff()

    # Approval is all or nothing: with a page unverified, the approved set is not touched
    # (Gemini audit #20).
    refused = approve and bool(errors)
    accepted = approve and not errors
    approved: list[str] = []
    if accepted:
        for name, body in bodies.items():
            mon.approve_page(name, body, url=mon.pages.get(name))
            approved.append(name)
        if "notices" in bodies:
            mon.approve_notices(bodies["notices"])
    else:
        # A first-run baseline nobody approved is not kept: the next check sees it as new again.
        mon.discard_unapproved(first_run, notices=notices_first)
    save_doc_monitor(mon, state_path)
    return DocCheck(changed=changed, notices=notices, errors=dict(errors),
                    first_run=first_run, approved=sorted(approved), accepted=accepted,
                    refused=refused)


def format_doc_check(rep: DocCheck, *, max_diff_lines: int = 60) -> list[str]:
    verb = "ACCEPTED" if rep.accepted else "CHANGED"
    lines: list[str] = []
    for name, err in sorted(rep.errors.items()):
        lines.append(f"  FETCH FAILED {name}: {err}")
    for name, pd in sorted(rep.changed.items()):
        lines.append(f"  {verb} {name}  {pd.url}")
        body = list(pd.diff_lines)
        lines += [f"    {ln}" for ln in body[:max_diff_lines]]
        if len(body) > max_diff_lines:
            lines.append(f"    ... {len(body) - max_diff_lines} more diff lines")
    nd = rep.notices
    if nd is not None:
        lines.append(f"  {verb} exchange notices: +{len(nd.added)} -{len(nd.removed)}, "
                     f"maintenance added {len(nd.maintenance_added)}")
        for n in nd.added:
            lines.append(f"    + {'[MAINTENANCE] ' if n.is_maintenance else ''}{n.title}")
        for n in nd.removed:
            lines.append(f"    - {n.title}")
    if rep.first_run and not rep.accepted:
        lines.append("  new baseline, needs --approve (no approved version yet): "
                     + ", ".join(rep.first_run))
    if rep.approved:
        lines.append("  approved as baseline: " + ", ".join(rep.approved))
    if rep.refused:
        lines.append("  APPROVE REFUSED: a page could not be fetched, so nothing was approved")
    if rep.ok:
        lines.append("  OK: no doc page differs from its approved version")
    elif rep.pending:
        lines.append("  PENDING: review the changes above, then `pl check-docs --approve`")
    if rep.errors:
        lines.append("  NOT VERIFIED: a page could not be fetched; the check is not complete")
    return lines


def doc_preflight(cfg: dict, *, skip: bool) -> bool:
    """Pre-flight for `pl us-live`: False (do not start) while a page differs or is unverified."""
    if skip:
        print("doc check skipped (--skip-doc-check)")
        return True
    rep = run_doc_check(doc_state_path(cfg))
    for ln in format_doc_check(rep):
        print(ln)
    if rep.ok:
        return True
    print("us-live not started: review the pages above, then `pl check-docs --approve`, "
          "or start with --skip-doc-check")
    return False


def cmd_check_docs(a: argparse.Namespace, cfg: dict) -> int:
    path = Path(a.state) if a.state else doc_state_path(cfg)
    rep = run_doc_check(path, approve=a.approve)
    print(f"venue docs and notices check, state {path}")
    for ln in format_doc_check(rep):
        print(ln)
    return rep.exit_code


def _rebate_expired(p) -> bool:
    """Refuse to start once `taker_rebate_end` has passed while `taker_rebate` is still > 0 (M4)."""
    if p.taker_rebate > 0 and not p.rebate_active(time.time()):
        print(
            f"taker_rebate ({p.taker_rebate:g}) is still set past taker_rebate_end "
            f"({p.taker_rebate_end}); set taker_rebate = 0 or update taker_rebate_end"
        )
        return True
    return False


def _open_day_anchor(run_dir: Path):
    """Load and validate the persistent day anchor; fail closed on AnchorError (B2)."""
    from ledger.export import trading_day
    from risk.anchor import AnchorError, DayAnchor

    anchor = DayAnchor(run_dir / "day_anchor.json")
    try:
        anchor.get(trading_day(time.time()))
    except AnchorError as e:
        print(f"day anchor error ({anchor.path}): {e}")
        return None
    return anchor


def _run_info(cfg: dict, run_dir: Path, guard, *, environment: str | None = None) -> dict:
    """Build manifest metadata for live or paper runs without leaking secrets."""
    import dataclasses

    from strategy.live.capture import run_identity
    from venues.pm_us.sanitize import redact_config

    info = {
        "identity": run_identity(Path(__file__).resolve().parent),
        "config": redact_config(cfg),
        "data_root": str(run_dir),
        "guard": dataclasses.asdict(guard.caps),
    }
    if environment is not None:
        info["environment"] = environment
    return info


@contextlib.contextmanager
def _sigterm_stop(app) -> Iterator[None]:
    """Install a SIGTERM handler that triggers LiveApp's clean shutdown path (M17)."""
    loop = asyncio.get_running_loop()

    def on_sigterm() -> None:
        app.exit_reason = app.exit_reason or "terminated (SIGTERM)"
        app.stop_request = True

    with contextlib.suppress(NotImplementedError, RuntimeError):
        loop.add_signal_handler(signal.SIGTERM, on_sigterm)
    try:
        yield
    finally:
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.remove_signal_handler(signal.SIGTERM)


async def _serve_app(
    app, port: int, *, run_id: str, run_dir: Path, no_browser: bool, duration: float | None
) -> dict:
    """Run the dashboard and LiveApp event loop under clean SIGTERM handling."""
    import webbrowser

    from strategy.live.ui import Dashboard

    ui = Dashboard(app, port=port)
    with _sigterm_stop(app):
        try:
            await ui.start()
            url = f"http://127.0.0.1:{port}/"
            print(f"run {run_id}: records under {run_dir}", flush=True)
            print(f"dashboard: {url}", flush=True)
            if not no_browser:
                webbrowser.open(url)
            return await app.run(duration)
        finally:
            await ui.close()


def _run_capture(go, capture, run_dir: Path, run_id: str, anchor, report_flag: str) -> int:
    """Run `go()` under DurableLog capture, failing closed on AnchorError."""
    from risk.anchor import AnchorError

    rc = 0
    try:
        with contextlib.suppress(KeyboardInterrupt):
            result = asyncio.run(go())
            print(json.dumps(result, indent=2, default=str))
    except AnchorError as e:
        print(f"day anchor error ({anchor.path}): {e}")
        rc = 2
    finally:
        capture.close()
        print(f"summary: {run_dir / f'summary_{run_id}.json'}")
        print(f"report: uv run python scripts/pilot_report.py {report_flag}")
    return rc if rc else (0 if capture.failed is None else 1)


def _overlay(base: dict, section: dict) -> dict:
    """`base` with `section` on top. The [live.ab] A/B block is tuned for BTC 5m: a section
    that sets its own settings (an alt coin's or a horizon's) drops it unless it sets its own
    `ab` (Gemini audit #13). A missing section changes nothing."""
    out = {**base, **section}
    if section and "ab" not in section:
        out.pop("ab", None)
    return out


def _asset_params(cfg: dict, asset: str, horizon: str | None = None):
    """LiveParams for `asset`: [live] as is for BTC; for an alt coin, [live] with [live_alt]
    on top and asset set. A horizon other than the block's own (e.g. "1h") adds
    [live_<horizon>] on top of that, if present, and sets the horizon. None (with a message)
    if the guard does not allow the coin's slugs."""
    from strategy.live.params import LiveParams
    from venues.pm_us.markets import SLUG_PREFIX, horizon_seconds

    live = dict(cfg.get("live", {}))
    if asset != "btc":
        prefix = SLUG_PREFIX[asset]
        if prefix not in cfg["guard"]["allowed_slug_prefixes"]:
            print(f"[guard] allowed_slug_prefixes does not include {prefix!r}: add it to "
                  f"quote {asset.upper()}")
            return None
        live = {**_overlay(live, cfg.get("live_alt", {})), "asset": asset}
    if horizon:
        horizon_seconds(horizon)   # refuses a horizon the window lookup cannot follow
        live = {**_overlay(live, cfg.get(f"live_{horizon}", {})), "horizon": horizon}
    if asset == "btc" and not horizon:
        return LiveParams.from_config(cfg)
    return LiveParams.from_config({**cfg, "live": live})


def _spot_feed(rcfg: dict, p):
    """The coin's Coinbase spot as the app's index feed (strategy/live/spot_feed.py)."""
    from strategy.live.spot_feed import SpotFeed

    ws = rcfg.get("signals", {}).get("coinbase_ws", "wss://advanced-trade-ws.coinbase.com")
    return SpotFeed(f"{p.asset.upper()}-USD", ws_url=ws, ret_s=p.sigma_return_s,
                    halflife_s=p.sigma_halflife_s)


_ACCOUNT_LOCK = None   # held for the life of a process that may send orders


def _account_lock(cfg: dict) -> str | None:
    """One order-sending process per account (Codex audit #11, Dec 9): each process has its own
    in-memory guard, so two could each spend the same $10 budget. An exclusive, non-blocking
    flock on data/live_us/live/.account.lock, released when the process exits. Returns why it
    can't start, or None."""
    import fcntl
    global _ACCOUNT_LOCK
    path = Path(cfg["data_root"]) / "live" / ".account.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")  # noqa: SIM115 - held open for the process's life on purpose
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return f"another order-sending process holds {path}: stop it first"
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    _ACCOUNT_LOCK = fh
    return None


def cmd_us_live(a: argparse.Namespace, cfg: dict) -> int:
    """The plan's live maker on BTC 5m under the $10 guard, with a local dashboard.

    Every run writes its record under data/live_us/live/: a manifest at start, the raw venue
    I/O and private-socket frames, decisions, fills with features, shadow quotes, competitor
    and model streams, rolling and per-window KPIs, and a summary at stop (docs/pilot_runbook.md).
    """
    from recorder.store import Store
    from strategy.live.app import LiveApp
    from strategy.live.capture import CaptureError, DurableLog, new_run_id
    from strategy.live.index_feed import IndexFeed
    from venues.pm_us.books import VenueBooks
    from venues.pm_us.sanitize import Scrubber
    from venues.pm_us.ws import MarketStream, PrivateFeed

    if not a.live:
        print("us-live quotes real money on Polymarket US (hard cap: "
              f"${cfg['guard']['max_loss_usd']:.2f} worst case). Re-run with --live.")
        return 2
    kill = Path(cfg["guard"]["kill_file"])
    if kill.exists():
        print(f"kill file {kill} exists: remove it to start")
        return 2
    if why := _account_lock(cfg):
        print(f"us-live not started: {why}")
        return 2
    p = _asset_params(cfg, getattr(a, "asset", "btc"), getattr(a, "horizon", None))
    if p is None or _rebate_expired(p):
        return 2
    if getattr(a, "fast_nowcast", None):
        import dataclasses
        p = dataclasses.replace(p, fast_nowcast=a.fast_nowcast)
    live_dir = Path(cfg["data_root"]) / "live"
    anchor = _open_day_anchor(live_dir)
    if anchor is None:
        return 2
    if not doc_preflight(cfg, skip=a.skip_doc_check):
        return 2
    rcfg = loader.load("research")
    run_id = new_run_id()
    scrub = Scrubber()
    capture = DurableLog(live_dir, run_id, scrubber=scrub)
    holder: dict = {}

    def venue_io(rec: dict) -> None:
        # The client's I/O log. A failed write is recorded by the capture, and the app stops
        # on its next tick (capture.failed); it is not raised into the order path.
        with contextlib.suppress(CaptureError):
            capture.write("raw/venue", {"kind": "venue", **rec}, sync=rec.get("method") != "GET")

    def private_frame(t: float, raw: str) -> None:
        with contextlib.suppress(CaptureError):
            capture.write("raw/private", {"kind": "frame", "raw": raw}, sync=True, t=t)
        if (app := holder.get("app")) is not None:
            app.on_private_frame(t, raw)

    def market_frame(recv_ms: int, msg: dict) -> None:
        books.on_frame(recv_ms, msg)
        if (app := holder.get("app")) is not None:
            app.on_market_frame(recv_ms, msg)

    async def go() -> dict:
        client, guard = _us_client(cfg, keyed=True, io_log=venue_io, scrubber=scrub)
        scrub.add(client.signer.key_id)
        stream = MarketStream(cfg["us"]["ws_base"], client.signer, market_frame,
                              lambda t, ev: capture("ws", ws=ev))
        private = PrivateFeed(cfg["us"]["ws_base"], client.signer, private_frame,
                              lambda t, ev: capture("private_ws", ws=ev))
        feed = (IndexFeed(rcfg, Store(rcfg["data"]["root"], "btc-usd-live", venue="index"),
                          nowcast_ms=20, ret_s=p.sigma_return_s, halflife_s=p.sigma_halflife_s)
                if p.asset == "btc" else _spot_feed(rcfg, p))
        run_info = {**_run_info(cfg, live_dir, guard), "doc_check_skipped": bool(a.skip_doc_check)}
        async with client:
            from ledger.store import Ledger
            ledger = Ledger(Path(cfg["data_root"]) / "ledger")
            app = LiveApp(client, guard, p, cfg["us"]["short_price_convention"], capture,
                          feed, books, stream, ledger=ledger, capture=capture, private=private,
                          run_info=run_info, anchor=anchor)
            app.flatten_on_stop = bool(getattr(a, "flatten_on_stop", False))
            holder["app"] = app
            return await _serve_app(
                app, a.ui_port, run_id=run_id, run_dir=live_dir,
                no_browser=a.no_browser, duration=a.duration,
            )

    books = VenueBooks()
    return _run_capture(go, capture, live_dir, run_id, anchor, f"--run {run_id}")


def cmd_us_paper(a: argparse.Namespace, cfg: dict) -> int:
    """Shadow trading: the plan's live app on PaperClient. No order reaches the venue; the
    Keychain key goes to the markets stream only (PaperClient holds no credentials)."""
    import dataclasses

    from recorder.store import Store
    from risk.guard import Caps, Guard
    from strategy.live.app import LiveApp
    from strategy.live.capture import CaptureError, DurableLog, new_run_id
    from strategy.live.index_feed import IndexFeed
    from venues.pm_us.auth import CredentialError, load_signer
    from venues.pm_us.client import UsClient, UsSettings
    from venues.pm_us.paper import PaperBooks, PaperClient
    from venues.pm_us.sanitize import Scrubber
    from venues.pm_us.ws import MarketStream

    conv = cfg["us"]["short_price_convention"]
    truth = conv if conv in ("yes", "no") else a.venue_convention
    paper_dir = Path(cfg["data_root"]) / "paper"
    paper_kill = paper_dir / "KILL"
    if paper_kill.exists():
        print(f"kill file {paper_kill} exists: remove it to start")
        return 2
    p = _asset_params(cfg, getattr(a, "asset", "btc"), getattr(a, "horizon", None))
    if p is None or _rebate_expired(p):
        return 2
    if getattr(a, "fast_nowcast", None):
        p = dataclasses.replace(p, fast_nowcast=a.fast_nowcast)
    if getattr(a, "step_inside", False):
        # The A/B block does not apply to the step-inside arm unless [live_step] sets its own.
        p = dataclasses.replace(p, **{"ab": (), **cfg.get("live_step", {})})
        print(f"step-inside mode: {cfg.get('live_step')}")
    if getattr(a, "ab", None):
        extra = dict(p.ab)
        for kv in a.ab:
            k, _, v = kv.partition("=")
            val = {"true": True, "false": False}.get(v.strip().lower())
            extra[k.strip()] = val if val is not None else float(v)
        p = dataclasses.replace(p, ab=tuple(sorted(extra.items())))   # validated in __post_init__
        print(f"paper A/B arm B overrides: {dict(p.ab)}")
    anchor = _open_day_anchor(paper_dir)
    if anchor is None:
        return 2
    try:
        signer = load_signer(cfg)
    except CredentialError as e:
        print("us-paper needs the Polymarket US read key for the markets stream (the key "
              f"pl us-record uses); it cannot start without it. {e}")
        return 2
    rcfg = loader.load("research")
    caps = dataclasses.replace(Caps.from_config(cfg), kill_file=paper_kill)
    guard = Guard(caps, conv)
    run_id = new_run_id()
    scrub = Scrubber()
    if key_id := getattr(signer, "key_id", None):
        scrub.add(key_id)
    capture = DurableLog(paper_dir, run_id, scrubber=scrub)
    holder: dict = {}
    source = "config" if conv in ("yes", "no") else "--venue-convention"
    print(f"paper run, no orders reach Polymarket US: venue short convention {truth} "
          f"({source}), round trip {a.latency_ms:g} ms, start cash ${a.start_cash:.2f}",
          flush=True)

    def private_frame(t: float, msg: dict) -> None:
        raw = json.dumps(msg, default=str)
        with contextlib.suppress(CaptureError):
            capture.write("raw/private", {"kind": "frame", "raw": raw}, sync=True, t=t)
        if (app := holder.get("app")) is not None:
            app.on_private_frame(t, raw)

    async def go() -> dict:
        paper = PaperClient(UsClient(UsSettings.from_config(cfg)), guard.check,
                            convention=truth, latency_ms=a.latency_ms, start_cash=a.start_cash,
                            theta=p.api_taker_theta, rebate=p.taker_rebate, events=capture)
        paper._listeners.append(private_frame)
        books = PaperBooks(paper)

        def market_frame(recv_ms: int, msg: dict) -> None:
            books.on_frame(recv_ms, msg)
            if (app := holder.get("app")) is not None:
                app.on_market_frame(recv_ms, msg)

        stream = MarketStream(cfg["us"]["ws_base"], signer, market_frame,
                              lambda t, ev: capture("ws", ws=ev))
        feed = (IndexFeed(rcfg, Store(rcfg["data"]["root"], "btc-usd-paper", venue="index"),
                          nowcast_ms=20, ret_s=p.sigma_return_s, halflife_s=p.sigma_halflife_s)
                if p.asset == "btc" else _spot_feed(rcfg, p))
        run_info = _run_info(cfg, paper_dir, guard, environment="paper")
        async with paper:
            from ledger.store import Ledger
            # shadow fills never reach the live ledger
            ledger = Ledger(Path(cfg["data_root"]) / "ledger", environment="paper")
            app = LiveApp(paper, guard, p, conv, capture, feed, books, stream, ledger=ledger,
                          capture=capture, run_info=run_info, anchor=anchor, environment="paper")
            app.flatten_on_stop = bool(getattr(a, "flatten_on_stop", False))
            holder["app"] = app
            return await _serve_app(
                app, a.ui_port, run_id=run_id, run_dir=paper_dir,
                no_browser=a.no_browser, duration=a.duration,
            )

    return _run_capture(
        go, capture, paper_dir, run_id, anchor, f"--root {paper_dir} --run {run_id}"
    )


def cmd_us_record(a: argparse.Namespace, cfg: dict) -> int:
    import dataclasses
    import json

    from recorder.us_stream import RecordParams, UsRecorder
    from venues.pm_us.auth import load_signer
    from venues.pm_us.client import UsClient, UsSettings

    p = RecordParams.from_config(cfg)
    if a.horizons:
        p = dataclasses.replace(p, horizons=tuple(a.horizons.split(",")))
    if a.assets:
        p = dataclasses.replace(p, assets=tuple(a.assets.split(",")))
    settings = UsSettings.from_config(cfg)

    async def go() -> dict:
        async with UsClient(settings) as client:  # public REST only; no order path
            rec = UsRecorder(client, None if a.check else load_signer(cfg), p,
                             settings.ws_base)
            return await (rec.check() if a.check else rec.run(a.duration))

    try:
        print(json.dumps(asyncio.run(go()), indent=2, default=str))
    except KeyboardInterrupt:
        print(f"stopped; run summary under {p.data_root}/us/runs/")
    return 0


def _us_products(cfg: dict, arg: str | None) -> list[str]:
    if arg:
        return arg.split(",")
    r = cfg["record"]
    assets = r.get("assets") or [r["asset"]]
    return [f"{a}-{h}" for a in assets for h in r["horizons"]]


def cmd_us_tns(a: argparse.Namespace, cfg: dict) -> int:
    import httpx

    from recorder import tns

    root = Path(cfg["record"]["data_root"])
    prods = _us_products(cfg, a.products)
    with httpx.Client(headers={"User-Agent": cfg["tns"]["user_agent"]},
                      timeout=60.0) as c:
        man = tns.fetch_manifest(c)
        days = tns.select_days(man, a.start or a.day, a.end or a.day, a.last)
        if not days:
            print("no matching Time & Sales files; latest is", man[-1]["filename"])
            return 1
        for e in days:
            r = tns.download_day(c, e, root, prods, refetch=a.refetch)
            if r.skipped:
                print(f"{e['filename']}: up to date")
            else:
                print(f"{e['filename']}: {r.lines:,} lines; "
                      + ", ".join(f"{k} {v:,}" for k, v in r.rows.items()), flush=True)
    return 0


def cmd_us_settle(a: argparse.Namespace, cfg: dict) -> int:
    import dataclasses

    from recorder import tns
    from recorder.us_settle import settle
    from venues.pm_us.client import UsClient, UsSettings

    root = Path(cfg["record"]["data_root"])
    slugs = {}
    for prod in _us_products(cfg, a.products):
        df = tns.load(root, prod, a.start, a.end)
        slugs[prod] = set(df["slug"].unique().to_list()) if df.height else set()
        print(f"{prod}: {len(slugs[prod])} windows in Time & Sales")
    s = dataclasses.replace(UsSettings.from_config(cfg), requests_per_second=a.rps)

    async def go():
        async with UsClient(s) as c:
            return await settle(c, root, slugs)

    rep = asyncio.run(go())
    print(dataclasses.asdict(rep))
    return 0 if not rep.errors else 1


def cmd_us_match(a: argparse.Namespace, cfg: dict) -> int:
    import dataclasses

    import polars as pl

    from census.us_data import day_loader
    from census.us_sides import calibrate, infer_sides, party_test
    from recorder.us_settle import load_markets

    root = Path(cfg["record"]["data_root"])
    tns, prints, books = day_loader(root, a.product)(a.day)
    if prints.is_empty():
        print("no recorded prints for that trading day")
        return 1
    lo, hi = int(prints["trade_ms"].min()), int(prints["trade_ms"].max())
    # only windows recorded start to finish count towards coverage
    mk = load_markets(root, a.product)
    full = mk.filter((pl.col("window_start") * 1000 >= lo)
                     & (pl.col("window_end") * 1000 <= hi)) if mk.height else mk
    t = tns.filter(pl.col("slug").is_in(full["slug"].to_list())) if full.height else tns.head(0)
    if t.is_empty():
        print("no settled window recorded start to finish in Time & Sales yet")
        return 1
    df = infer_sides(t, prints, books)
    cal, party = calibrate(df), party_test(df)
    per_w = df.group_by("slug").agg(q=pl.col("qty").sum(), qs=pl.col("qty").filter(
        pl.col("side_stream").is_not_null()).sum()).with_columns(cov=pl.col("qs") / pl.col("q"))
    print(f"{a.product} trading day {a.day}: {full.height} windows recorded start to finish, "
          f"{df.height:,} fills")
    print(f"stream coverage per window: min {per_w['cov'].min():.3f} "
          f"median {per_w['cov'].median():.3f} max {per_w['cov'].max():.3f}")
    print(json.dumps({"calibration": dataclasses.asdict(cal),
                      "party_test": dataclasses.asdict(party)}, indent=2, default=str))
    return 0


def cmd_us_census(a: argparse.Namespace, cfg: dict) -> int:
    from census import us_census
    from census.maker_census import CensusParams
    from census.report import format_result, to_json
    from census.us_data import day_loader
    from recorder.us_settle import load_markets

    rcfg = loader.load("research")
    prod = loader.product(rcfg, a.product)
    params = CensusParams.from_config(rcfg)
    root = Path(cfg["record"]["data_root"])
    horizons = tuple(int(h) for h in cfg["census_us"]["markout_s"])
    out = us_census.run(day_loader(root, a.product), load_markets(root, a.product), prod,
                        params, us_census.fee_programs(cfg), _ts(a.start), _ts(a.end),
                        horizons, drop_sources=("tick",) if a.sides == "exact" else ())
    if a.sides == "exact":
        print("sides: stream and quote rule only; tick-rule sides dropped (counted unsided)")
    note = (" - Polymarket US; sides partly INFERRED, see side sources below"
            if out.side_qty.get("stream", 0) < sum(out.side_qty.values()) else
            " - Polymarket US")
    print(format_result(out.result, note))
    print(us_census.format_extras(out))
    if a.json:
        Path(a.json).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json).write_text(to_json(out.result))
        print(f"JSON written to {a.json}")
    return 0


def cmd_us_e3(a: argparse.Namespace, cfg: dict) -> int:
    import dataclasses

    import numpy as np
    import polars as pl

    from census.maker_census import CensusParams
    from census.queue_sim import SimParams, fills_frame, simulate_window, summarize
    from census.stats import ratio_stat
    from census.us_census import window_extras
    from census.us_data import day_bounds, load_books, load_prints
    from census.us_sides import infer_sides
    from recorder import tns
    from recorder.us_settle import load_markets

    rcfg = loader.load("research")
    params = CensusParams.from_config(rcfg)
    prod = loader.product(rcfg, a.product)
    root = Path(cfg["record"]["data_root"])
    lo, hi = day_bounds(a.day)
    books = load_books(root, a.product, lo, hi, levels=True)
    if books.is_empty():
        print("no recorded books for that trading day")
        return 1
    mk = load_markets(root, a.product)
    cov = books.group_by("slug").agg(b0=pl.col("server_ms").min(), b1=pl.col("server_ms").max())
    win = mk.join(cov, on="slug").filter(
        (pl.col("b0") <= pl.col("window_start") * 1000 + 5000)
        & (pl.col("b1") >= pl.col("window_end") * 1000 - 20000))
    t = tns.load(root, a.product, a.day, a.day)
    t = t.filter(pl.col("slug").is_in(win["slug"].to_list()))
    if win.is_empty() or t.is_empty():
        print("no settled window with recorded books from start to end and Time & Sales")
        return 1
    sided = infer_sides(t, load_prints(root, a.product, lo, hi), books)
    sp = SimParams(size=a.size, latency_ms=a.latency_ms)
    sims = []
    for r in win.iter_rows(named=True):
        sims += simulate_window(books.filter(pl.col("slug") == r["slug"]),
                                sided.filter(pl.col("slug") == r["slug"]),
                                r["window_start"], r["window_end"], sp)
    res = summarize(fills_frame(sims), win, params.bootstrap_reps, params.bootstrap_seed)
    allm = window_extras(sided.join(win.select("slug", "window_start", "window_end", "up_won"),
                                    on="slug"), prod, params, ())
    full = win.select("window_start").join(allm, on="window_start", how="left").fill_null(0)
    ref = ratio_stat(full["pnl_tgt"].to_numpy(), full["q_tgt"].to_numpy(),
                     reps=params.bootstrap_reps, rng=np.random.default_rng(params.bootstrap_seed))
    print(f"{a.product} trading day {a.day}: {res.windows} windows with books start to end; "
          f"latency {sp.latency_ms} ms, size {sp.size}")
    print(f"  back-of-queue phantom: {res.fills} fills, {res.contracts:,.2f} contracts "
          f"({res.per_window_contracts:.1f}/window), edge {res.edge.edge_c:+.2f}c "
          f"[{res.edge.lo_c:+.2f}, {res.edge.hi_c:+.2f}]")
    print(f"  all makers, E2 target, same windows: edge {ref.edge_c:+.2f}c "
          f"[{ref.lo_c:+.2f}, {ref.hi_c:+.2f}]")
    if a.json:
        Path(a.json).write_text(json.dumps({"e3": dataclasses.asdict(res),
                                            "all_makers": dataclasses.asdict(ref)},
                                           default=str, indent=2))
    return 0


def cmd_record_signals(a: argparse.Namespace, cfg: dict) -> int:
    import httpx

    from recorder.signals import SignalParams, SignalRecorder

    p = SignalParams.from_config(cfg)

    async def go() -> dict:
        async with httpx.AsyncClient(headers={"User-Agent": p.user_agent},
                                     timeout=10.0) as h:
            return await SignalRecorder(p, h).run(a.duration)

    try:
        print(json.dumps(asyncio.run(go()), indent=2))
    except KeyboardInterrupt:
        print("stopped")
    return 0


def cmd_us_latency(a: argparse.Namespace, cfg: dict) -> int:
    import dataclasses

    from analytics.latency import from_raw, rest_rtt
    from venues.pm_us.markets import updown_windows

    root = Path(cfg["record"]["data_root"])
    rep = from_raw(root, a.date, a.book_every)
    if not a.no_rest:
        from venues.pm_us.client import UsClient, UsSettings

        async def listing() -> list[dict]:
            async with UsClient(UsSettings.from_config(cfg)) as c:
                return await c.markets(categories="crypto", active=True, closed=False)

        ws = updown_windows(asyncio.run(listing()), "btc", "5m")
        slug = ws[0].slug if ws else None
        if slug:
            rep.rest_rtt_ms = rest_rtt(f"{cfg['us']['gateway_base']}/v1/markets/{slug}/book",
                                       user_agent=cfg["us"]["user_agent"])
    print(json.dumps(dataclasses.asdict(rep), indent=2))
    return 0


def _data_root(cfg: dict) -> Path:
    if "data" in cfg and "root" in cfg["data"]:
        return Path(cfg["data"]["root"])
    if "record" in cfg and "data_root" in cfg["record"]:
        return Path(cfg["record"]["data_root"])
    return Path("data")


def _to_jsonable(obj: object) -> object:
    import dataclasses

    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        out: dict[str, object] = {}
        for f in dataclasses.fields(obj):
            val = getattr(obj, f.name)
            if type(val).__name__ == "DataFrame":
                continue
            out[f.name] = _to_jsonable(val)
        return out
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    if isinstance(obj, Path):
        return str(obj)
    return obj


def _write_json(path: str | None, payload: object) -> None:
    if not path:
        return
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2, default=str))
    print(f"JSON written to {out}")


def cmd_e10_replay(a: argparse.Namespace, cfg: dict) -> int:
    from metadata.monitor import load_recorded_markets, replay_e10

    root = _data_root(cfg)
    venues = ("intl", "us") if a.venue == "all" else (a.venue,)
    explicit = [p.strip() for p in a.product.split(",") if p.strip()] if a.product else None

    results = []
    for venue in venues:
        if explicit is not None:
            prods = explicit
        else:
            vdir = root / venue
            prods = (
                sorted(
                    p.name
                    for p in vdir.iterdir()
                    if p.is_dir() and (p / "markets").is_dir()
                )
                if vdir.is_dir()
                else []
            )
        for prod in prods:
            markets = load_recorded_markets(root, venue, prod)
            if not markets:
                continue
            res = replay_e10(markets, venue=venue, product=prod)
            results.append(res)
            print(
                f"[{res.venue}:{res.product}] windows={res.windows_replayed:,} "
                f"regimes={res.regimes_seen} detections={len(res.detections)} "
                f"max_lag={res.max_lag_windows} passed={res.passed}"
            )
            for det in res.detections:
                print(
                    f"  idx={det.window_index} slug={det.slug} "
                    f"{det.old_regime_id}->{det.new_regime_id} "
                    f"fields={sorted(det.diff)} paused={det.paused_immediately}"
                )

    if not results:
        print("no recorded markets found for the requested venue/product")
        return 1
    _write_json(a.json, _to_jsonable(results))
    return 0 if all(r.passed for r in results) else 1


def cmd_fit_vol(a: argparse.Namespace, cfg: dict) -> int:
    from model.volatility import (
        EvalConfig,
        evaluate_live_consistency,
        evaluate_models,
        load_settlement_series,
    )

    root = _data_root(cfg)
    horizons = tuple(int(h.strip()) for h in a.horizons.split(",") if h.strip())
    ecfg = EvalConfig(horizons=horizons, wf_min_train_days=a.wf_train_days)
    t0, avg, x = load_settlement_series(root, "btc")
    res = evaluate_models(t0, avg, x, cfg=ecfg)

    print(
        f"E6 volatility benchmark: {res['n_seconds']:,} s "
        f"({res['start_utc']} .. {res['end_utc']}), "
        f"weekday={res['weekday_sigma_bp']:.3f} bp, "
        f"weekend={res['weekend_sigma_bp']:.3f} bp"
    )
    for mode, by_h in res["runs"].items():
        for h in horizons:
            if h not in by_h:
                continue
            hr = by_h[h]
            print(f"\n{mode} H={h}s ({hr['n_windows']} windows, {hr['n_days']} days):")
            ranked = sorted(hr["results"], key=lambda r: r["qlike_open"])
            shown: list[dict] = list(ranked[:10])
            seen = {r["model"] for r in shown}
            for base_name in ("ewma_1s_hl300", "ewma_5s_hl300"):
                if base_name not in seen:
                    for r in ranked:
                        if r["model"] == base_name:
                            shown.append(r)
                            seen.add(base_name)
                            break
            for r in shown:
                print(
                    f"  {r['model']:<24} ql_open={r['qlike_open']:.4f} "
                    f"({r['pct_open']:+5.2f}% [{r['pct_open_day_lo']:+5.2f}, "
                    f"{r['pct_open_day_hi']:+5.2f}])  "
                    f"ql_rv5={r['qlike_rv5']:.4f} ({r['pct_rv5']:+5.2f}%)  "
                    f"days={r['days_won_open']}/{r['n_days']}"
                )

    out: dict[str, object] = dict(res)
    if not a.no_live:
        live_h = 300 if 300 in horizons else horizons[0]
        live = evaluate_live_consistency(root, t0, avg, x, horizon_s=live_h, cfg=ecfg)
        out["live_consistency"] = live
        if live:
            print(f"\nLive stream consistency (H={live_h}s):")
            for stream_name, info in live.items():
                print(
                    f"  {stream_name}: {info['n_windows']} windows, "
                    f"realized_rv5={info['realized_rv5_bp']:.3f} bp"
                )
                for mname, mstats in info["models"].items():
                    print(
                        f"    {mname:<18} ql_open={mstats['qlike_open']:.4f} "
                        f"({mstats['pct_open']:+5.2f}%)  ql_rv5={mstats['qlike_rv5']:.4f}"
                    )

    _write_json(a.json, _to_jsonable(out))
    return 0


def cmd_e5_proxy(a: argparse.Namespace, cfg: dict) -> int:
    from analytics.e5_proxy import format_report, run_e5_analysis

    root = _data_root(cfg)
    res = run_e5_analysis(root)
    print(format_report(res))
    _write_json(a.json, _to_jsonable(res))
    return 0


def cmd_us_toxicity(a: argparse.Namespace, cfg: dict) -> int:
    from analytics.toxicity import format_report, run_e7_study

    root = _data_root(cfg)
    if a.date:
        days = [d.strip() for d in a.date.split(",") if d.strip()]
    else:
        cb_dir = root / "signals" / "coinbase" / "trades"
        days = (
            sorted(
                p.name.removeprefix("date=")
                for p in cb_dir.glob("date=*")
                if p.is_dir()
            )
            if cb_dir.is_dir()
            else []
        )
    if not days:
        print("no Coinbase signal dates found; pass --date YYYY-MM-DD")
        return 1

    rep, _ = run_e7_study(root, a.product, days, lead_ms=a.lead_ms)
    print(format_report(rep))
    _write_json(a.json, rep.to_dict())
    return 0 if rep.n_fills > 0 else 1


def cmd_us_e3_audit(a: argparse.Namespace, cfg: dict) -> int:
    import polars as pl

    from census.e3_analysis import compare_side_modes, run_e3_sweep
    from census.maker_census import CensusParams
    from census.us_data import day_bounds, load_books, load_prints
    from census.us_sides import infer_sides
    from recorder import tns
    from recorder.us_settle import load_markets

    rcfg = loader.load("research")
    params = CensusParams.from_config(rcfg)
    prod = loader.product(rcfg, a.product)
    root = _data_root(cfg)
    lo, hi = day_bounds(a.day)
    books = load_books(root, a.product, lo, hi, levels=True)
    if books.is_empty():
        print("no recorded books for that trading day")
        return 1
    mk = load_markets(root, a.product)
    cov = books.group_by("slug").agg(
        b0=pl.col("server_ms").min(), b1=pl.col("server_ms").max()
    )
    win = mk.join(cov, on="slug").filter(
        (pl.col("b0") <= pl.col("window_start") * 1000 + 5000)
        & (pl.col("b1") >= pl.col("window_end") * 1000 - 20000)
    )
    t = tns.load(root, a.product, a.day, a.day)
    t = t.filter(pl.col("slug").is_in(win["slug"].to_list()))
    if win.is_empty() or t.is_empty():
        print("no settled window with recorded books from start to end and Time & Sales")
        return 1
    sided = infer_sides(t, load_prints(root, a.product, lo, hi), books)
    print(
        f"{a.product} trading day {a.day}: {win.height} full-book windows, "
        f"{sided.height:,} fills (mode={a.mode})"
    )

    out: dict[str, object] = {
        "product": a.product,
        "day": a.day,
        "mode": a.mode,
        "windows": win.height,
        "fills": sided.height,
    }

    if a.mode in ("both", "bias"):
        bias = compare_side_modes(
            sided,
            win,
            prod,
            params,
            reps=params.bootstrap_reps,
            seed=params.bootstrap_seed,
        )
        out["bias"] = _to_jsonable(bias)
        print("\n--- E2 Tick-vs-Quote Side Bias ---")
        for scope, comp in bias.items():
            print(
                f"  [{scope}] fills={comp.fills:,} contracts={comp.contracts:,.0f} "
                f"quote_cov={comp.quote_covered_share:.1%}"
            )
            for mname, mm in comp.modes.items():
                st = mm.settlement
                print(
                    f"    {mname:<14} settle={st.edge_c:+.2f}c "
                    f"[{st.lo_c:+.2f}, {st.hi_c:+.2f}]"
                )
            for pb in comp.biases:
                st = pb.settlement_bias
                print(
                    f"    bias {pb.candidate} - {pb.reference}: {st.edge_c:+.2f}c "
                    f"[{st.lo_c:+.2f}, {st.hi_c:+.2f}]"
                )

    if a.mode in ("both", "sweep"):
        sweep = run_e3_sweep(
            books,
            sided,
            win,
            reps=params.bootstrap_reps,
            seed=params.bootstrap_seed,
        )
        out["sweep"] = _to_jsonable(sweep)
        print("\n--- E3 FIFO Attribution & Sensitivity Sweep ---")
        for row in sweep:
            at = row.attribution
            qcap = "inf" if row.q_max is None else f"{row.q_max:g}"
            print(
                f"  lat={row.latency_ms:3d}ms size={row.size:4g} qmax={qcap:<4} "
                f"max|q|={row.max_abs_q:5.1f}  fills={at.fills:4d} "
                f"({at.per_window_contracts:5.1f}/w)  "
                f"edge={at.total_edge.edge_c:+.2f}c "
                f"[{at.total_edge.lo_c:+.2f}, {at.total_edge.hi_c:+.2f}]  "
                f"rt={at.round_trip_contrib.edge_c:+.2f}c "
                f"lo={at.leftover_contrib.edge_c:+.2f}c "
                f"id_err={at.max_identity_error:.1e}"
            )

    _write_json(a.json, out)
    return 0


def cmd_rate_budget(a: argparse.Namespace, cfg: dict) -> int:
    import dataclasses

    from analytics.rate_budget import (
        benchmark_internal_spans,
        run_b6_suite,
        scan_raw_ws,
    )

    root = _data_root(cfg)
    b6 = run_b6_suite(root)
    brti_n = min(250, max(1, a.bench_n))
    spans = benchmark_internal_spans(root, n=a.bench_n, brti_n=brti_n, day=a.date)
    raw = scan_raw_ws(root, day=a.date)

    print("=== Part A: E1/B6 Rate-Limit Budget (25 req/s, 40% cancel reserve) ===")
    for s in b6:
        st = s.stats
        print(
            f"  {s.name:<34} mean={st.mean_rps:5.2f} p99={st.p99_rps:4.0f} "
            f"max1s={st.max_1s_burst:2d} min_hr={st.min_headroom_pct:5.1f}% "
            f"defer={st.deferred_non_cancel:4d} ks8={st.ks8_triggered}"
        )

    print(f"\n=== Part B: E4 Internal Spans (n={a.bench_n:,}) ===")
    for sp in spans:
        print(
            f"  {sp.name:<26} p50={sp.p50_ms:6.3f}ms p95={sp.p95_ms:6.3f}ms "
            f"p99={sp.p99_ms:6.3f}ms max={sp.max_ms:6.3f}ms "
            f"target_ok={sp.passes_target} rust={sp.triggers_rust}"
        )

    print(f"\n=== Part C: E4 Raw-WS & Q14 Book Stalls ({raw.day}) ===")
    print(
        f"  files={raw.files_scanned} lines={raw.lines_parsed:,} "
        f"corrupt={raw.corrupt_lines_skipped} truncated={len(raw.truncated_files)}"
    )
    if raw.book_lag_ms:
        bl = raw.book_lag_ms
        print(
            f"  book_lag_ms:  p50={bl['p50']:.1f} p95={bl['p95']:.1f} "
            f"p99={bl['p99']:.1f} (n={bl['n']:,})"
        )
    if raw.print_lag_ms:
        plg = raw.print_lag_ms
        print(
            f"  print_lag_ms: p50={plg['p50']:.1f} p95={plg['p95']:.1f} "
            f"p99={plg['p99']:.1f} (n={plg['n']:,})"
        )
    print(
        f"  stalls (>={raw.stall_threshold_ms}ms): "
        f"system={len(raw.system_stalls)} slug={len(raw.slug_stalls)}  "
        f"disconnects={raw.lifecycle.disconnect_reasons}"
    )

    payload = {
        "b6_scenarios": [dataclasses.asdict(s) for s in b6],
        "e4_internal_spans": [
            {
                **dataclasses.asdict(sp),
                "passes_target": sp.passes_target,
                "triggers_rust": sp.triggers_rust,
            }
            for sp in spans
        ],
        "e4_raw_ws": {
            **{k: v for k, v in dataclasses.asdict(raw).items() if k != "slug_stalls"},
            "slug_stalls_count": len(raw.slug_stalls),
            "top_slug_stalls": [
                {"start_utc": e.start_utc, "end_utc": e.end_utc, **dataclasses.asdict(e)}
                for e in sorted(raw.slug_stalls, key=lambda x: -x.prints_during_stall)[:25]
            ],
            "system_stalls": [
                {"start_utc": e.start_utc, "end_utc": e.end_utc, **dataclasses.asdict(e)}
                for e in raw.system_stalls
            ],
        },
    }
    _write_json(a.json, payload)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="pl")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backfill", help="fetch resolved international windows into Parquet")
    _common(b)
    b.add_argument("--refetch", action="store_true")
    c = sub.add_parser("census", help="maker census from stored data")
    _common(c)
    c.add_argument("--no-wallets", action="store_true", help="skip maker-record wallet split")
    c.add_argument("--json", help="also write the full result as JSON here")
    rb = sub.add_parser("record-books", help="record live merged books (Ctrl-C to stop)")
    rb.add_argument("--env", default="research")
    rb.add_argument("--product", default="btc-5m")
    rb.add_argument("--duration", type=float, help="seconds to run (default: forever)")
    rb.add_argument("-v", "--verbose", action="store_true")
    rx = sub.add_parser("record-brti", help="record the BRTI proxy from constituent books")
    rx.add_argument("--env", default="research")
    rx.add_argument("--duration", type=float, help="seconds to run (default: forever)")
    rx.add_argument("-v", "--verbose", action="store_true")
    sb = sub.add_parser("stream-brti", help="BRTI proxy from streaming WebSocket books")
    sb.add_argument("--env", default="research")
    sb.add_argument("--duration", type=float, help="seconds to run (default: forever)")
    sb.add_argument("--sample-ms", type=int, default=200)
    sb.add_argument("--nowcast-ms", type=int, default=0,
                    help="also write a fast median-of-mids nowcast this often (0: off)")
    sb.add_argument("-v", "--verbose", action="store_true")
    vb = sub.add_parser("validate-brti", help="compare recorded proxy with published BRTI")
    vb.add_argument("--env", default="research")
    vb.add_argument("--page-file", help="saved BRTI page HTML instead of fetching")
    vb.add_argument("--reference", help="saved brti_reference Parquet instead of fetching")
    vb.add_argument("--table", default="brti_proxy",
                    help="brti_proxy (REST polling) or brti_proxy_ws (streaming)")
    vb.add_argument("-v", "--verbose", action="store_true")
    v = sub.add_parser("coverage", help="list windows missing from the store")
    _common(v)
    uc = sub.add_parser("us-check", help="Polymarket US read-only check")
    uc.add_argument("--env", default="live_us")
    uc.add_argument("--public", action="store_true", help="market data only, no key")
    uc.add_argument("-v", "--verbose", action="store_true")
    up = sub.add_parser("us-probe", help="Polymarket US post-only order lifecycle probes")
    up.add_argument("--env", default="live_us")
    up.add_argument("--live", action="store_true", help="required: places real orders")
    up.add_argument("-v", "--verbose", action="store_true")
    um = sub.add_parser("us-maker", help="Polymarket US $10-capped plumbing maker")
    um.add_argument("--env", default="live_us")
    um.add_argument("--live", action="store_true", help="required: trades real money")
    um.add_argument("--duration", type=float, help="seconds to run (default: until killed)")
    um.add_argument("-v", "--verbose", action="store_true")
    ul = sub.add_parser("us-live", help="the plan's live maker, $10 guard, with dashboard")
    ul.add_argument("--env", default="live_us")
    ul.add_argument("--live", action="store_true", help="required: trades real money")
    ul.add_argument("--duration", type=float, help="seconds to run (default: until stopped)")
    ul.add_argument("--ui-port", type=int, default=8765)
    ul.add_argument("--no-browser", action="store_true", help="do not open the dashboard")
    ul.add_argument("--flatten-on-stop", action="store_true",
                    help="at Ctrl-C, dashboard STOP or --duration, close the window's position "
                         "at the touch before the final cancel (never on a crash, a failed "
                         "check or the kill file)")
    ul.add_argument("--asset", choices=("btc", "eth", "sol", "xrp"), default="btc",
                    help="coin to quote; eth/sol/xrp use [live_alt] and the coin's Coinbase spot")
    ul.add_argument("--fast-nowcast", choices=("off", "shadow", "main"),
                    help="Coinbase Exchange + Binance.US fast ticks: off, shadow (logged only) "
                         "or main (drive the nowcast); default: [live] fast_nowcast")
    ul.add_argument("--horizon", choices=("5m", "15m", "1h"),
                    help="window length (default: the config's); 1h adds [live_1h]")
    ul.add_argument("--skip-doc-check", action="store_true",
                    help="start without the venue docs and notices pre-flight (plan 7.2)")
    ul.add_argument("-v", "--verbose", action="store_true")
    up_ = sub.add_parser("us-paper", help="the live app on a paper venue: no orders reach "
                                          "Polymarket US")
    up_.add_argument("--env", default="live_us")
    up_.add_argument("--duration", type=float, help="seconds to run (default: until stopped)")
    up_.add_argument("--ui-port", type=int, default=8766)
    up_.add_argument("--asset", choices=("btc", "eth", "sol", "xrp"), default="btc",
                     help="coin to quote; eth/sol/xrp use [live_alt] and the coin's Coinbase spot")
    up_.add_argument("--fast-nowcast", choices=("off", "shadow", "main"),
                    help="Coinbase Exchange + Binance.US fast ticks: off, shadow (logged only) "
                         "or main (drive the nowcast); default: [live] fast_nowcast")
    up_.add_argument("--horizon", choices=("5m", "15m", "1h"),
                    help="window length (default: the config's); 1h adds [live_1h]")
    up_.add_argument("--latency-ms", type=float, default=150.0,
                     help="simulated round trip of every order request (default 150, E4 p95)")
    up_.add_argument("--start-cash", type=float, default=10.0,
                     help="paper USD balance at the start")
    up_.add_argument("--venue-convention", choices=("yes", "no"), default="yes",
                     help="short price convention of the paper venue, used only while "
                          "[us] short_price_convention is unverified")
    up_.add_argument("--no-browser", action="store_true", help="do not open the dashboard")
    up_.add_argument("--step-inside", action="store_true",
                     help="quote one tick inside stale wide spreads ([live_step] on top)")
    up_.add_argument("--ab", action="append", default=[], metavar="KEY=VALUE",
                     help="paper only: add an A/B arm-B override (an AB_KEYS key; true/false "
                          "or a number), e.g. --ab reduce_outside_band=true")
    up_.add_argument("--flatten-on-stop", action="store_true",
                     help="as for us-live: close the window's position at an orderly stop")
    up_.add_argument("-v", "--verbose", action="store_true")
    cd = sub.add_parser("check-docs",
                        help="venue docs and notices check (plan 7.2); exit 1 on change")
    cd.add_argument("--env", default="live_us")
    cd.add_argument("--approve", action="store_true",
                    help="accept the current pages as the approved baseline")
    cd.add_argument("--state", help="state file (default: <data_root>/docs_monitor.json)")
    cd.add_argument("-v", "--verbose", action="store_true")
    ur = sub.add_parser("us-record", help="Polymarket US: record Up/Down prints and books")
    ur.add_argument("--env", default="live_us")
    ur.add_argument("--duration", type=float, help="seconds to run (default: until killed)")
    ur.add_argument("--horizons", help="comma list overriding [record] horizons, e.g. 5m,15m")
    ur.add_argument("--assets", help="comma list overriding [record] assets, e.g. btc,eth")
    ur.add_argument("--check", action="store_true",
                    help="public market lookup only: what would be recorded (no key)")
    ur.add_argument("-v", "--verbose", action="store_true")
    ut = sub.add_parser("us-tns", help="Polymarket US daily Time & Sales (every fill, no side)")
    ut.add_argument("--env", default="live_us")
    ut.add_argument("--day", help="trading day YYYY-MM-DD (default: latest file)")
    ut.add_argument("--start", help="first trading day YYYY-MM-DD")
    ut.add_argument("--end", help="last trading day YYYY-MM-DD")
    ut.add_argument("--last", type=int, help="the N most recent files")
    ut.add_argument("--products", help="comma list, e.g. btc-5m,btc-15m (default: [record])")
    ut.add_argument("--refetch", action="store_true")
    ut.add_argument("-v", "--verbose", action="store_true")
    us_ = sub.add_parser("us-settle", help="settled market records for Time & Sales windows")
    us_.add_argument("--env", default="live_us")
    us_.add_argument("--start", required=True, help="first trading day YYYY-MM-DD")
    us_.add_argument("--end", required=True, help="last trading day YYYY-MM-DD")
    us_.add_argument("--products", help="comma list (default: [record])")
    us_.add_argument("--rps", type=float, default=8.0, help="requests per second")
    us_.add_argument("-v", "--verbose", action="store_true")
    um_ = sub.add_parser("us-match", help="Time & Sales vs recorded prints for one day")
    um_.add_argument("--env", default="live_us")
    um_.add_argument("--day", required=True, help="trading day YYYY-MM-DD")
    um_.add_argument("--product", default="btc-5m")
    um_.add_argument("-v", "--verbose", action="store_true")
    uc_ = sub.add_parser("us-census", help="maker census (E2) on Polymarket US")
    uc_.add_argument("--env", default="live_us")
    uc_.add_argument("--product", default="btc-5m")
    uc_.add_argument("--start", required=True, help="UTC ISO time, inclusive (window start)")
    uc_.add_argument("--end", required=True, help="UTC ISO time, exclusive (window start)")
    uc_.add_argument("--json", help="also write the shared census result as JSON here")
    uc_.add_argument("--sides", choices=("all", "exact"), default="all",
                     help="exact: drop tick-rule sides (stream and quote rule only)")
    uc_.add_argument("-v", "--verbose", action="store_true")
    ue = sub.add_parser("us-e3", help="back-of-queue phantom maker on recorded books (E3)")
    ue.add_argument("--env", default="live_us")
    ue.add_argument("--day", required=True, help="trading day YYYY-MM-DD")
    ue.add_argument("--product", default="btc-5m")
    ue.add_argument("--latency-ms", type=int, default=250)
    ue.add_argument("--size", type=float, default=1.0)
    ue.add_argument("--json")
    ue.add_argument("-v", "--verbose", action="store_true")
    rs = sub.add_parser("record-signals",
                        help="Coinbase spot/perp trades and ticker, Kalshi 15m book")
    rs.add_argument("--env", default="research")
    rs.add_argument("--duration", type=float, help="seconds to run (default: forever)")
    rs.add_argument("-v", "--verbose", action="store_true")
    ulat = sub.add_parser("us-latency", help="E4 latency report from the raw log")
    ulat.add_argument("--env", default="live_us")
    ulat.add_argument("--date", required=True, help="UTC date YYYY-MM-DD of the raw log")
    ulat.add_argument("--book-every", type=int, default=10, help="sample every Nth book frame")
    ulat.add_argument("--no-rest", action="store_true", help="skip the live REST round trips")
    ulat.add_argument("-v", "--verbose", action="store_true")
    fb = sub.add_parser("fit-blend", help="fit the model-to-market blend (plan 7.3)")
    fb.add_argument("--env", default="live_us")
    fb.add_argument("--product", default="btc-5m")
    fb.add_argument("--reps", type=int, default=400, help="window bootstrap replicates")
    fb.add_argument("--json", help="also write the full report as JSON here")
    fb.add_argument("--two-sided", action="store_true",
                    help="rebuild the index from the whole series (pre-Dec 8; leaks later "
                         "averages into each sample)")
    fb.add_argument("-v", "--verbose", action="store_true")
    e10 = sub.add_parser("e10-replay",
                         help="replay recorded Intl/US markets through rule-change monitor (E10)")
    e10.add_argument("--env", default="research")
    e10.add_argument("--venue", choices=("all", "intl", "us"), default="all")
    e10.add_argument("--product", help="product or comma list (default: all recorded)")
    e10.add_argument("--json", help="also write the replay results as JSON here")
    e10.add_argument("-v", "--verbose", action="store_true")
    fv = sub.add_parser("fit-vol", help="E6 volatility model comparison on settlement series")
    fv.add_argument("--env", default="research")
    fv.add_argument("--horizons", default="60,300,900", help="comma list of horizons in seconds")
    fv.add_argument("--wf-train-days", type=int, default=5,
                    help="minimum training days for walk-forward CV")
    fv.add_argument("--no-live", action="store_true",
                    help="skip live streaming consistency evaluation")
    fv.add_argument("--json", help="also write the full report as JSON here")
    fv.add_argument("-v", "--verbose", action="store_true")
    e5 = sub.add_parser("e5-proxy",
                        help="E5 proxy K/close reproduction and Kalman nowcast evaluation")
    e5.add_argument("--env", default="research")
    e5.add_argument("--json", help="also write the full report as JSON here")
    e5.add_argument("-v", "--verbose", action="store_true")
    utx = sub.add_parser("us-toxicity",
                         help="E7 causal toxicity signal evaluation on Polymarket US")
    utx.add_argument("--env", default="live_us")
    utx.add_argument("--date", help="UTC date YYYY-MM-DD or comma list (default: all recorded)")
    utx.add_argument("--product", default="btc-5m")
    utx.add_argument("--lead-ms", type=int, default=0,
                     help="causal lead time before fill in milliseconds")
    utx.add_argument("--json", help="also write the full report as JSON here")
    utx.add_argument("-v", "--verbose", action="store_true")
    uea = sub.add_parser("us-e3-audit",
                         help="E2 tick-vs-quote bias audit and E3 FIFO attribution/sweep")
    uea.add_argument("--env", default="live_us")
    uea.add_argument("--day", required=True, help="trading day YYYY-MM-DD")
    uea.add_argument("--product", default="btc-5m")
    uea.add_argument("--mode", choices=("both", "bias", "sweep"), default="both")
    uea.add_argument("--json", help="also write the full report as JSON here")
    uea.add_argument("-v", "--verbose", action="store_true")
    rbud = sub.add_parser("rate-budget",
                          help="E1/B6 rate budget, E4 internal spans, and Q14 book-stall audit")
    rbud.add_argument("--env", default="live_us")
    rbud.add_argument("--date", default="2026-12-06", help="UTC date YYYY-MM-DD of the raw log")
    rbud.add_argument("--bench-n", type=int, default=10000,
                      help="iterations for internal span microbenchmarks")
    rbud.add_argument("--json", help="also write the full audit as JSON here")
    rbud.add_argument("-v", "--verbose", action="store_true")
    return ap


def main(argv: list[str] | None = None) -> int:
    # files this process creates (account data, logs, the ledger) are owner-only (audit W6-10)
    os.umask(0o077)
    # the async commands run on uvloop when it is installed; the app runs the same without it
    try:
        import uvloop
    except ImportError:
        pass
    else:
        asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    ap = build_parser()
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO if getattr(a, "verbose", False) else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = loader.load(a.env)
    return {"backfill": cmd_backfill, "census": cmd_census, "coverage": cmd_coverage,
            "record-books": cmd_record_books, "record-brti": cmd_record_brti,
            "validate-brti": cmd_validate_brti, "stream-brti": cmd_stream_brti,
            "us-check": cmd_us_check, "us-probe": cmd_us_probe, "us-maker": cmd_us_maker,
            "us-live": cmd_us_live, "us-paper": cmd_us_paper, "check-docs": cmd_check_docs,
            "us-record": cmd_us_record, "us-tns": cmd_us_tns, "us-settle": cmd_us_settle,
            "us-match": cmd_us_match, "us-census": cmd_us_census, "us-e3": cmd_us_e3,
            "record-signals": cmd_record_signals, "us-latency": cmd_us_latency,
            "fit-blend": cmd_fit_blend, "e10-replay": cmd_e10_replay,
            "fit-vol": cmd_fit_vol, "e5-proxy": cmd_e5_proxy,
            "us-toxicity": cmd_us_toxicity, "us-e3-audit": cmd_us_e3_audit,
            "rate-budget": cmd_rate_budget}[a.cmd](a, cfg)


if __name__ == "__main__":
    sys.exit(main())
