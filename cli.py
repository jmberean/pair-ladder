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
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from config import loader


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
                         sample_ms=a.sample_ms)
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


def _us_client(cfg: dict, keyed: bool):
    from risk.guard import Caps, Guard
    from venues.pm_us.auth import load_signer
    from venues.pm_us.client import UsClient, UsSettings

    guard = Guard(Caps.from_config(cfg), cfg["us"]["short_price_convention"])
    signer = load_signer(cfg) if keyed else None
    return UsClient(UsSettings.from_config(cfg), signer, guard.check), guard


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
    for k in ("abort", "post_only_honoured", "short_price_convention", "ws_error",
              "ws_heartbeats"):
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

    async def go() -> dict:
        client, guard = _us_client(cfg, keyed=True)
        async with client:
            m = Maker(client, guard, MakerParams.from_config(cfg),
                      cfg["us"]["short_price_convention"], EventLog(Path(cfg["data_root"])))
            return await m.run(a.duration)

    with contextlib.suppress(KeyboardInterrupt):
        print(json.dumps(asyncio.run(go()), indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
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
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = loader.load(a.env)
    return {"backfill": cmd_backfill, "census": cmd_census, "coverage": cmd_coverage,
            "record-books": cmd_record_books, "record-brti": cmd_record_brti,
            "validate-brti": cmd_validate_brti, "stream-brti": cmd_stream_brti,
            "us-check": cmd_us_check, "us-probe": cmd_us_probe, "us-maker": cmd_us_maker}[a.cmd](
        a, cfg)


if __name__ == "__main__":
    sys.exit(main())
