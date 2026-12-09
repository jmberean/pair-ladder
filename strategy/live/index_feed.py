"""In-process BRTI proxy for the live maker (plan 7.3 nowcast, 7.1 staleness).

Runs the streaming proxy (7 constituent exchanges, 200 ms grid; it also records, like
`pl stream-brti`) and keeps:
  prints      proxy value at each whole second: the settlement grid's prints
  i_hat       incremental nowcast (default: beta = 1, no basis term) or E5 3-state Kalman
              nowcast (`use_kalman_nowcast=True`, `model/nowcast.py`)
  sigma       per-second log volatility: EWMA of overlapping `ret_s`-second returns, or E6
              online 5s HAR-RV (`vol_model="har5"`, 1m/5m/30m/6h `har5_lin_qlike` with
              warmup fallback to EWMA 5s until 30 min of 5s returns are available)
  residuals   e = print - i_hat just before it, in bp (quote rule: |e| < 1 bp on the last
              3, s_e < 0.5 bp)
  E4 offload  `run()` uses `sample_async()`, which snapshots books on the event loop,
              offloads the ~10.6 ms `BrtiProxy.compute()` to a worker thread via
              `asyncio.to_thread`, and applies results back on the event loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import statistics
import time
from collections import deque
from collections.abc import Iterable

import polars as pl

from index.stream_recorder import StreamRecorder, StreamStats
from index.ws_feeds import run_deep_supplement, run_feed, snapshot_all
from model.nowcast import IndexNowcaster, NowcastParams
from model.volatility import DEFAULT_HAR_WINDOWS, HarFit
from recorder.store import Store
from strategy.live.fast_ticks import FastTicks

# E6 winning 5s linear-QLIKE HAR-RV (H = 300 s, BTC 5m; docs/results/e6_volatility_model.md).
HAR5_300S_FIT = HarFit(
    intercept=1.01e-9,
    weights=(0.241, 0.294, 0.428, 0.053),
    windows_s=DEFAULT_HAR_WINDOWS,  # (60, 300, 1800, 21600)
    ret_s=5,
    mode="linear_qlike",
)
HAR_WARMUP_S = 1800    # fall back to EWMA 5s until 30 min of 5s returns exist
HAR_MIN_KEEP_S = 22000  # retain > 6 h (21600 s) of prints for the 6 h HAR window
# Warm start from the recorded proxy (W2-8, W3-4, W3-5; lead's decision, 2026-12-08). Cold, the
# EWMA is noisy for about 3 min (ratio to warm sigma 0.68 at +60 s) and HAR never activates in
# a 30 min run. Recorded prints seed volatility and supply the proxy's historical price grid.
SEED_SPAN_S = 2100          # 35 min: HAR needs 30 min of 5 s returns, plus a margin
SEED_MIN_COVERAGE = 0.9     # share of the span's whole seconds that must be recorded
# The last recorded print must be under this old at the first live print. `stream-brti` flushes
# every 60 s (`flush_s`), so on disk its newest print is 0 to ~65 s old at our first print: the
# first limit, 5 s, refused the seed in the Dec 8 paper smoke (17 s, coverage 0.992). A gap this
# short only drops a few returns; K's grid is then incomplete and falls back (`_fair_k`).
SEED_MAX_AGE_S = 90.0


class IndexFeed(StreamRecorder):
    def __init__(self, cfg: dict, store: Store, *, nowcast_ms: int = 20, ret_s: int = 5,
                 halflife_s: float = 300.0, keep_s: int = 1800,
                 vol_model: str = "ewma", use_kalman_nowcast: bool = False) -> None:
        super().__init__(cfg, store, sample_ms=200, nowcast_ms=nowcast_ms)
        if vol_model not in ("ewma", "har5"):
            raise ValueError(f"unknown vol_model {vol_model!r}; expected 'ewma' or 'har5'")
        self.prints: dict[int, float] = {}
        self.ret_s, self.halflife_s = ret_s, halflife_s
        self.vol_model = vol_model
        self.keep_s = max(keep_s, HAR_MIN_KEEP_S) if vol_model == "har5" else keep_s
        self.var_ewma: float | None = None
        self.var_har: float | None = None
        self._har_fit: HarFit = HAR5_300S_FIT
        self._har_deques: dict[int, deque[tuple[int, float]]] = {
            w: deque() for w in self._har_fit.windows_s
        }
        self._har_sums: dict[int, float] = {w: 0.0 for w in self._har_fit.windows_s}
        self.n_ret = 0
        self.resid_bp: deque[float] = deque(maxlen=120)
        self.now_val: float | None = None
        self.now_t: float | None = None
        self.now_hist: deque[tuple[float, float]] = deque(maxlen=2000)
        # Coinbase spot mid on the 200 ms grid (a constituent's book), for spot features
        self.spot_hist: deque[tuple[float, float]] = deque(maxlen=600)
        self._now_at_print: float | None = None
        self.last_print_t: int | None = None
        self.use_kalman_nowcast = bool(use_kalman_nowcast)
        self.nowcaster: IndexNowcaster | None = (
            IndexNowcaster(NowcastParams(calibrated=True)) if self.use_kalman_nowcast else None
        )
        # Warm start (see SEED_SPAN_S): the recorded prints waiting for the first live print,
        # the decision once it arrives, and why nothing was loaded (for the `vol_seeded` event).
        # Shadow composite nowcast (round 8 replays Q2): logged, never quoted on.
        self.shadow_weights: dict[str, float] = {}
        self.shadow_nc: IndexNowcaster | None = None
        self.shadow_val: float | None = None
        self._seed_prints: list[tuple[int, float]] | None = None
        self._seed_error: str | None = None
        self.seed_report: dict | None = None
        # Fast ticks (Coinbase Exchange, Binance.US; Dec 9): off, shadow (the composite replaces
        # the shadow composite: logged, never quoted on) or main (the composite drives i_hat and
        # the median becomes the shadow).
        self.fast: FastTicks | None = None
        self.fast_main = False
        self.fast_val: float | None = None

    def configure(self, *, vol_model: str | None = None,
                  use_kalman_nowcast: bool | None = None,
                  shadow_weights: dict[str, float] | None = None,
                  fast_nowcast: str | None = None) -> None:
        """Apply optional live vol/nowcast settings after construction. `fast_nowcast`: "off",
        "shadow" or "main" (see `fast`)."""
        if fast_nowcast is not None:
            if fast_nowcast not in ("off", "shadow", "main"):
                raise ValueError(f"fast_nowcast must be off, shadow or main: {fast_nowcast!r}")
            self.fast = None if fast_nowcast == "off" else (self.fast or FastTicks())
            self.fast_main = fast_nowcast == "main"
            if self.fast is not None and self.shadow_nc is None:
                self.shadow_nc = IndexNowcaster(NowcastParams(calibrated=True))
        if shadow_weights is not None and not shadow_weights:   # an empty set turns it off
            self.shadow_weights, self.shadow_nc, self.shadow_val = {}, None, None
        if shadow_weights:
            ws = list(shadow_weights.values())
            if any(not math.isfinite(w) or w < 0 for w in ws) or sum(ws) <= 0:
                raise ValueError(f"nowcast_shadow_weights must be >= 0 with a positive sum: "
                                 f"{shadow_weights}")
            unknown = set(shadow_weights) - set(self.books)
            if unknown:
                raise ValueError(f"nowcast_shadow_weights: unknown venues {sorted(unknown)}")
            self.shadow_weights = dict(shadow_weights)
            self.shadow_nc = IndexNowcaster(NowcastParams(calibrated=True))
        if vol_model is not None:
            if vol_model not in ("ewma", "har5"):
                raise ValueError(f"unknown vol_model {vol_model!r}; expected 'ewma' or 'har5'")
            self.vol_model = vol_model
            if vol_model == "har5":
                self.keep_s = max(self.keep_s, HAR_MIN_KEEP_S)
        if use_kalman_nowcast is not None:
            if use_kalman_nowcast and self.nowcaster is None:
                self.use_kalman_nowcast = True
                self.nowcaster = IndexNowcaster(NowcastParams(calibrated=True))
            elif not use_kalman_nowcast:
                self.use_kalman_nowcast = False
                self.nowcaster = None

    @property
    def har_active(self) -> bool:
        return self.vol_model == "har5" and self.var_har is not None

    # ---- hooks into StreamRecorder --------------------------------------------------------
    def sample(self, t: float) -> None:
        super().sample(t)
        v = self.rows[-1]["value"] if self.rows else None
        if v is not None and abs(t - round(t)) < 1e-6:
            self.on_print(int(round(t)), float(v))

    async def sample_async(self, t: float) -> None:
        """Snapshot books on the event loop, run BRTI proxy in a thread, apply back on loop."""
        t0 = time.perf_counter()
        snap = snapshot_all(self.books, t, self.keep_within)
        ages = {
            name: (int((t - lb.as_of) * 1000) if lb.as_of else None)
            for name, lb in self.books.items()
        }
        res = await asyncio.to_thread(self.proxy.compute, snap, t)
        row = {
            "calc_ms": int(round(t * 1000)),
            "value": res.value, "raw": res.raw, "n_used": len(res.used),
            "used": ",".join(res.used), "excluded": json.dumps(res.excluded, sort_keys=True),
            "cap": res.cap, "spacing": res.spacing, "utilized_depth": res.utilized_depth,
            "n_points": res.n_points,
        }
        for name, b in snap.items():
            row[f"{name}_mid"] = b.mid if b is not None else None
            row[f"{name}_age_ms"] = ages.get(name)
        self.rows.append(row)
        cb = snap.get("coinbase")
        fast_cb = (self.fast.fresh("coinbase_exch", t)
                   if self.fast is not None and self.fast_main else None)
        if fast_cb is not None:      # main: Coinbase spot from the faster Exchange ticker
            self.spot_hist.append((t, fast_cb))
        elif cb is not None and cb.mid is not None:
            self.spot_hist.append((t, float(cb.mid)))
        self.stats.published += res.value is not None
        self.stats.failures += res.value is None
        if row["calc_ms"] % (self.snapshot_every_s * 1000) == 0:
            for name, b in snap.items():
                if b is not None:
                    self.snaps.append({
                        "calc_ms": row["calc_ms"], "exchange": name,
                        "bid_px": b.bids[:, 0].tolist(), "bid_sz": b.bids[:, 1].tolist(),
                        "ask_px": b.asks[:, 0].tolist(), "ask_sz": b.asks[:, 1].tolist(),
                    })
        ms = (time.perf_counter() - t0) * 1000
        self.stats.max_compute_ms = max(self.stats.max_compute_ms, ms)
        self._compute_ms.append(ms)
        if res.value is not None and abs(t - round(t)) < 1e-6:
            self.on_print(int(round(t)), float(res.value))

    async def run(self, duration_s: float | None = None, warmup_s: float = 5.0) -> StreamStats:
        stop = asyncio.Event()
        tasks = [asyncio.create_task(run_feed(s, self.books[s.name], self.ua, stop))
                 for s in self.specs]
        tasks += [asyncio.create_task(run_deep_supplement(self.books[n], url, parse,
                                                          self.deep_interval, self.ua, stop))
                  for n, (url, parse) in self.deep.items()]
        if self.fast is not None:
            tasks += self.fast.tasks(stop)
        try:
            await asyncio.sleep(warmup_s)
            if self.seed_report is None and self._seed_prints is None and self.last_print_t is None:
                # Read after the warmup so it doesn't consume the seed's freshness budget.
                # Keep Parquet I/O off the loop and fall back to a cold start on read failure.
                try:
                    recorded = await asyncio.to_thread(self.load_recorded, time.time())
                    self.arm_seed(recorded)
                except Exception as e:  # noqa: BLE001 - the feed must run whatever the files hold
                    self.arm_seed([], error=f"{type(e).__name__}: {e}")
            if self.nowcast_ms > 0:
                tasks.append(asyncio.create_task(self._nowcast_loop(stop)))
            start = time.time()
            step = self.sample_ms
            next_ms = (int(time.time() * 1000) // step + 1) * step
            last_flush = time.time()
            while duration_s is None or time.time() - start < duration_s:
                await asyncio.sleep(max(0.0, next_ms / 1000 - time.time()))
                await self.sample_async(next_ms / 1000)
                self.stats.ticks += 1
                if time.time() - last_flush >= self.flush_every_s:
                    self.flush()
                    last_flush = time.time()
                next_ms += step
                if time.time() * 1000 > next_ms:  # fell behind: skip, never burst
                    self.stats.late_ticks += 1
                    next_ms = (int(time.time() * 1000) // step + 1) * step
            self.last_health = self.health()
            if self._compute_ms:
                c = sorted(self._compute_ms)
                self.stats.compute_ms_p50 = round(c[len(c) // 2], 3)
                self.stats.compute_ms_p95 = round(c[int(len(c) * 0.95)], 3)
        finally:
            stop.set()
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            self.flush()
        return self.stats

    def nowcast(self, t: float) -> dict | None:
        row = super().nowcast(t)
        if row is None:
            return None
        median = float(row["nowcast"])
        if self.fast is not None:
            self.fast_val = self.fast.composite(t, median)
            row["fast_nowcast"] = self.fast_val
            main = self.fast_val if self.fast_main and self.fast_val is not None else median
            shadow = median if self.fast_main else self.fast_val
            self.on_nowcast(t, main)
            if self.shadow_nc is not None and shadow is not None:
                self.shadow_val = shadow
                self.shadow_nc.on_spot(t, shadow)
            return row
        self.on_nowcast(t, median)
        if self.shadow_nc is not None:
            comp = self.composite(row)
            if comp is not None:
                self.shadow_val = comp
                self.shadow_nc.on_spot(t, comp)
        return row

    async def _nowcast_loop(self, stop: asyncio.Event) -> None:
        """As StreamRecorder's, but a fast tick also counts as a change."""
        last = -1
        while not stop.is_set():
            await asyncio.sleep(self.nowcast_ms / 1000)
            total = sum(lb.updates for lb in self.books.values())
            total += self.fast.updates if self.fast is not None else 0
            if total == last:
                continue
            last = total
            row = self.nowcast(time.time())
            if row is not None:
                self.now_rows.append(row)
                self.stats.nowcasts += 1

    def composite(self, row: dict) -> float | None:
        """Weighted mean of the fresh mids in a nowcast row, weights renormalised over the
        venues present (a stale venue drops out), as `scripts/round8_replays/r8_common.py`."""
        num = den = 0.0
        for name, w in self.shadow_weights.items():
            m = row.get(f"{name}_mid")
            if m is not None and w > 0:
                num += w * m
                den += w
        return num / den if den > 0 else None

    # ---- state updates (separate so tests can drive them) ---------------------------------
    def on_nowcast(self, t: float, v: float) -> None:
        self.now_val, self.now_t = v, t
        self.now_hist.append((t, v))
        if self.nowcaster is not None:
            self.nowcaster.on_spot(t, v)

    def _update_har(self, s: int, x: float) -> None:
        for w in self._har_fit.windows_s:
            dq = self._har_deques[w]
            dq.append((s, x))
            self._har_sums[w] += x
            cutoff = s - (w - self.ret_s)
            while dq and dq[0][0] < cutoff:
                _, old_x = dq.popleft()
                self._har_sums[w] -= old_x
            if self.n_ret % 3600 == 0:
                self._har_sums[w] = sum(val for _, val in dq)
            elif self._har_sums[w] < 0.0:
                self._har_sums[w] = 0.0
        dq_warm = self._har_deques[HAR_WARMUP_S]
        min_span = HAR_WARMUP_S - self.ret_s
        min_count = int(0.9 * (HAR_WARMUP_S - self.ret_s + 1))
        if (
            len(dq_warm) >= min_count
            and dq_warm[-1][0] - dq_warm[0][0] >= min_span
            and all(self._har_deques[w] for w in self._har_fit.windows_s)
        ):
            rvs = [self._har_sums[w] / len(self._har_deques[w]) for w in self._har_fit.windows_s]
            v = self._har_fit.intercept + sum(
                wt * rv for wt, rv in zip(self._har_fit.weights, rvs, strict=True)
            )
            self.var_har = max(v, self._har_fit.feature_floor)
        else:
            self.var_har = None

    def on_print(self, s: int, v: float) -> None:
        if self._seed_prints is not None:
            self._settle_seed(s)
        if self.shadow_nc is not None:
            sh_spot = self.shadow_val if self.shadow_nc.spot is None else None
            self.shadow_nc.on_print(float(s), v, spot=sh_spot)
        if self.nowcaster is not None:
            spot_arg = (
                self.now_val if (self.nowcaster.spot is None and self.now_val is not None) else None
            )
            res = self.nowcaster.on_print(float(s), v, spot=spot_arg)
            if res.e_bp is not None:
                self.resid_bp.append(res.e_bp)
        else:
            ih = self.i_hat()
            if ih is not None:
                self.resid_bp.append((v - ih) / v * 1e4)
        prev = self.prints.get(s - self.ret_s)
        if prev:
            self._add_return(s, prev, v)
        self.prints[s] = v
        self.last_print_t = s
        self._now_at_print = self.now_val
        if s % 60 == 0:
            for k in [k for k in self.prints if k < s - self.keep_s]:
                del self.prints[k]

    def _add_return(self, s: int, prev: float, v: float) -> None:
        """One `ret_s` return into the EWMA variance and the HAR state. Live prints and seeded
        prints take this same path, so a seeded EWMA is the offline `ewma_variance`."""
        r = math.log(v / prev)
        a = 1.0 - 0.5 ** (1.0 / self.halflife_s)
        x = r * r / self.ret_s
        self.var_ewma = x if self.var_ewma is None else (1 - a) * self.var_ewma + a * x
        self.n_ret += 1
        if self.vol_model == "har5":
            self._update_har(s, x)

    # ---- warm start from the recorded proxy (W2-8, W3-4, W3-5, 2026-12-08) -------------------
    def seed(self, prints: Iterable[tuple[int, float]]) -> int:
        """Load recorded whole-second prints into the prints, the EWMA variance and the HAR
        state. Not the nowcaster, the residuals, the last print or the spot clock: seeded prints
        are the proxy's own history, not live data, so staleness and the nowcast never see them.
        Seconds already printed live are kept. Returns the number of returns added."""
        added = 0
        for s, v in sorted((int(t), float(x)) for t, x in prints):
            if s in self.prints:
                continue
            prev = self.prints.get(s - self.ret_s)
            if prev:
                self._add_return(s, prev, v)
                added += 1
            self.prints[s] = v
        if self.prints:
            last = max(self.prints)
            for k in [k for k in self.prints if k < last - self.keep_s]:
                del self.prints[k]
        return added

    def load_recorded(self, now: float) -> list[tuple[int, float]]:
        """Whole-second prints of the recorded proxy (`brti_proxy_ws`, table of the same data root
        this feed's store sits in: `<root>/index/<product>`) in the SEED_SPAN_S seconds before
        `now`, oldest first. Read with the pipeline's own Store reader. Empty when none exist."""
        store = Store(self.store.base.parent.parent, "btc-usd", venue="index")
        lo, hi = int(now) - SEED_SPAN_S - 10, int(now) + 1
        try:
            lf = store.scan("brti_proxy_ws", start_ts=lo, end_ts=hi)
        except FileNotFoundError:
            return []
        df = (
            lf.filter((pl.col("calc_ms") % 1000 == 0) & pl.col("value").is_not_null()
                      & (pl.col("calc_ms") >= lo * 1000) & (pl.col("calc_ms") < hi * 1000))
            .select("calc_ms", "value").sort("calc_ms", maintain_order=True).collect()
        )
        return [(int(ms) // 1000, float(v)) for ms, v in df.iter_rows()]

    def arm_seed(self, recorded: Iterable[tuple[int, float]], error: str | None = None) -> None:
        """Hold the recorded prints until the first live print decides whether to seed. Too late
        once a live print has come: then the cold start stands, and the report says so."""
        if self.last_print_t is not None or self.seed_report is not None:
            if self.seed_report is None:
                self.seed_report = {"seeded": False, "reason": "loaded after the first live print"}
            return
        self._seed_error = error
        # Flushes from overlapping recorder sessions can contain the same second.
        # Count it once and keep the last valid observation.
        by_second = {}
        for t, v in recorded:
            price = float(v)
            if math.isfinite(price) and price > 0.0:
                by_second[int(t)] = price
        self._seed_prints = sorted(by_second.items())

    def _settle_seed(self, s: int) -> None:
        """At the first live print `s`: seed only when the recorded proxy covers at least
        SEED_MIN_COVERAGE of the span's seconds and its last print is under SEED_MAX_AGE_S old
        at `s`. The report (`vol_seeded`) is kept either way."""
        prints, self._seed_prints = self._seed_prints or [], None
        span = [(t, v) for t, v in prints if s - SEED_SPAN_S <= t < s]
        before = [t for t, _ in prints if t < s]
        age = float(s - max(before)) if before else None
        cov = len(span) / SEED_SPAN_S
        ok = cov >= SEED_MIN_COVERAGE and age is not None and age < SEED_MAX_AGE_S
        if ok:
            self.seed(span)
        self.seed_report = {
            "seeded": ok, "coverage": round(cov, 4), "prints": len(span),
            "span_s": SEED_SPAN_S, "last_age_s": None if age is None else round(age, 3),
            "returns": self.n_ret, "har_active": self.har_active, "first_live_s": s,
            **({"reason": self._seed_error} if self._seed_error and not span else {}),
        }

    # ---- reads ------------------------------------------------------------------------------
    def print_at(self, t: float) -> float | None:
        return self.prints.get(int(round(t)))

    def i_hat(self) -> float | None:
        if self.nowcaster is not None:
            return self.nowcaster.predict(spot=self.now_val, t=self.now_t)
        if self.last_print_t is None:
            return None
        v = self.prints[self.last_print_t]
        if self.now_val is None or self._now_at_print is None:
            return v
        return v + (self.now_val - self._now_at_print)

    def sigma(self, floor_bp: float, cap_bp: float) -> float:
        """Per-second log volatility, clipped to [floor, cap] bp."""
        var = self.var_har if self.har_active else self.var_ewma
        bp = 1e4 * math.sqrt(var) if var else floor_bp
        return min(max(bp, floor_bp), cap_bp) * 1e-4

    def s_e_bp(self) -> float | None:
        if self.nowcaster is not None:
            return self.nowcaster.s_e_bp()
        r = list(self.resid_bp)[-60:]
        return statistics.pstdev(r) if len(r) >= 10 else None

    def shadow_s_e_bp(self) -> float | None:
        """s_e of the shadow composite nowcast; None when it is off or not yet fitted."""
        return self.shadow_nc.s_e_bp() if self.shadow_nc is not None else None

    def shadow_resid_bp(self) -> float | None:
        """The shadow composite's residual at the last print, bp."""
        if self.shadow_nc is None:
            return None
        r = self.shadow_nc.last_residuals_bp(1)
        return r[-1] if r else None

    def last_resid_bp(self, n: int = 3) -> list[float]:
        if self.nowcaster is not None:
            return list(self.nowcaster.last_residuals_bp(n))
        return list(self.resid_bp)[-n:]

    def mean_prints(self, last: float, n: int = 60) -> float | None:
        """Mean of the n prints ending at `last` (K or the closing average), if all exist."""
        vals = [self.prints.get(int(round(last)) - i) for i in range(n)]
        return None if any(v is None for v in vals) else sum(vals) / n

    def spot_mid(self) -> float | None:
        return self.spot_hist[-1][1] if self.spot_hist else None

    def spot_move_bp(self, now: float, window_s: float) -> float | None:
        """Coinbase spot mid change over the last `window_s` seconds, in bp."""
        if not self.spot_hist:
            return None
        old = next((v for t, v in self.spot_hist if t >= now - window_s), None)
        return None if old is None else (self.spot_hist[-1][1] - old) / old * 1e4

    def move_bp(self, now: float, window_s: float) -> float | None:
        """Nowcast change over the last `window_s` seconds, in bp."""
        if self.now_val is None:
            return None
        old = next((v for t, v in self.now_hist if t >= now - window_s), None)
        return None if old is None else (self.now_val - old) / old * 1e4

    def staleness(self, now: float, index_max_s: float, spot_max_s: float) -> str | None:
        if self.last_print_t is None or now - self.last_print_t > index_max_s:
            return "index print stale"
        if self.now_t is None or now - self.now_t > spot_max_s:
            return "spot nowcast stale"
        return None
