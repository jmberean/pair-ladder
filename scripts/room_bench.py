# ruff: noqa: E501
"""Test bench for the brainstorm room (v3): run a room's candidates in the backtester, by itself.

A candidate is a set of knob overrides on the CURRENT live posture: `params` (LiveParams fields the
sim honours) and `config` (BacktestConfig fields). Nothing else is accepted, so a room can test any
idea the existing knobs express without the lead, and can't run code. Ideas that need new code go
to the lead's queue instead.

The baseline is what live runs now: `[live]` from config/live_us.toml, with the sim-side switches
that share a name with a LiveParams field (flatten_at_s, close_ramp_c, lock_win_c, ...) copied
across, plus the taker fee our key pays. Each variant is paired with the baseline window by window.

Pre-registered rule (fixed here, not by the room; a candidate may only make it stricter):
  explore (Dec 7): paired mean diff >= 0c AND win share on the windows both arms traded >= the
  baseline's on those same windows, AND a material change: mean diff >= +0.3c OR win share +2 points
  or more (a no-op can't pass), AND the variant's own mean P&L per window > 0c.
  confirm (Dec 8 and every later day with Time & Sales): the same on the pooled confirm days, AND the
  1-hour block-bootstrap 95% lower bound of the paired mean diff > -1c (Gemini audit #5: moving
  blocks of 12 windows within each day, replacing the day-block bootstrap; the iid window interval
  is still shown).
  PROMOTE = explore PASS and confirm PASS. A confirm PASS after an explore FAIL is not a promotion
  (audit #28).
  Operational parity is the default (audit #25): live_cadence on, queue_credit off, unless a spec's
  base_config says otherwise.

    uv run python scripts/room_bench.py --spec room/bench_spec.json --out room/   [--knobs]
    uv run python scripts/room_bench.py --knobs        # print the knob catalogue the room sees
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import json
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from backtest.sim import BacktestConfig  # noqa: E402
from strategy.live.params import LiveParams  # noqa: E402

EXPLORE = ["2026-12-07"]
FEE = {"api_taker_theta": 0.11, "taker_rebate": 0.0}
MAX_VARIANTS = 8
MATERIAL_C, MATERIAL_PP = 0.3, 2.0     # smallest change worth passing: +0.3c a window or +2 win points
# Never a room's to change: limits, kill switches, the guard, venue plumbing. The sim ignores most
# of them anyway; refusing them keeps a room from "finding" P&L by loosening risk.
FORBIDDEN = re.compile(r"(loss|_usd$|kill|guard|halt|limit|max_open|stop_usd|session_stop|clock|"
                       r"reconcile|gtd|rate|balance|ledger|k\d|watchdog|breaker|losing_|reject|streak|"
                       r"stale|taker_theta|taker_rebate|fee)")
# Operational parity (audit #25): the defaults for ship decisions. A spec's base_config can override.
BENCH_BASE_CONFIG = {"live_cadence": True, "queue_credit": False}
# What the bench still does not model, printed with every result (audit #25).
APPROXIMATIONS = (
    "not modelled: the $10 guard (per-order and window caps) and the session loss stop; "
    "K is the venue's K known from the window's first second unless `k_stamp_delay_s` is set "
    "(our proxy opening average is not used for K); the sim's K-mismatch veto is off unless "
    "`k_match_veto` is set; fills come from recorded prints that miss part of the tape.")
CONFIG_OK = {"k_stamp_delay_s", "k_match_veto", "reduce_outside_band", "reduce_outside_band_losing_only", "reduce_to_close",
             "reduce_to_close_stop_s", "late_open_gate_s", "reduce_wider_c", "close_inside_c",
             "close_ramp_c", "min_spread_c", "flatten_at_s", "lock_win_c", "lock_flat_after_s",
             "spot_cancel_first", "use_exit_manager", "lock_mark", "stop_loss_c", "add_gate_loss_c",
             "open_z_gate", "lock_release_z", "lock_release_min_s", "open_only",
             "flatten_hold_absz", "flatten_hold_maxq", "fav_extra_c", "delta_cap_c",
             "ramp_losing_only", "ramp_losing_until_s", "add_block_toward_k", "add_cooldown_s", "far_back_c", "far_back_deadband_c",
             "live_cadence", "queue_credit", "delta_cap_src"}


def confirm_days() -> list[str]:
    """Dec 8 onward, every day whose Time & Sales has landed (the sim needs it for fills)."""
    tns = ROOT / "data/us/btc-5m/tns"
    days = sorted(p.name.split("=")[1] for p in tns.glob("date=*"))
    return [d for d in days if d >= "2026-12-08"]


def sim_param_names() -> set[str]:
    """LiveParams fields the backtester actually reads (`p.<name>` in the sim and the strategy
    modules it calls)."""
    names = {f.name for f in dataclasses.fields(LiveParams)}
    used: set[str] = set()
    for f in ("backtest/sim.py", "strategy/live/quoter.py", "strategy/live/risk.py",
              "strategy/live/fair.py", "strategy/live/exits.py"):
        src = (ROOT / f).read_text()
        used |= set(re.findall(r"\b(?:p|params|self\.p)\.([a-z_][a-z0-9_]*)", src))
    return {n for n in names & used if not FORBIDDEN.search(n)}


def _comments(path: Path, cls: str) -> dict[str, str]:
    """Field -> the comment lines just above it (or trailing it) in a dataclass's source."""
    lines = path.read_text().splitlines()
    tree = ast.parse("\n".join(lines))
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls:
            for st in node.body:
                if isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name):
                    i, buf = st.lineno - 2, []
                    while i >= 0 and lines[i].strip().startswith("#"):
                        buf.insert(0, lines[i].strip().lstrip("# "))
                        i -= 1
                    tail = lines[st.lineno - 1].split("#", 1)
                    if len(tail) > 1:
                        buf.append(tail[1].strip())
                    out[st.target.id] = " ".join(buf)[:240]
    return out


def base() -> tuple[LiveParams, BacktestConfig]:
    """The live posture as the bench runs it (see run_job)."""
    import sim_sweep_20261208 as sw
    p = replace(sw.base_params(), **FEE)
    return p, replace(BacktestConfig(params=p), **{k: getattr(p, k) for k in SHARED},
                      **BENCH_BASE_CONFIG)


def knob_catalogue() -> str:
    p, cfg = base()
    pc = _comments(ROOT / "strategy/live/params.py", "LiveParams")
    cc = _comments(ROOT / "backtest/sim.py", "BacktestConfig")
    rows = ["## Knobs the test bench accepts (value now in live in brackets)", "",
            "`params` (LiveParams, read by the sim):"]
    for n in sorted(sim_param_names()):
        rows.append(f"- `{n}` [{getattr(p, n)!r}] {pc.get(n, '')}".rstrip())
    rows += ["", "`config` (backtester switches; same-named ones mirror live):"]
    for n in sorted(CONFIG_OK):
        rows.append(f"- `{n}` [{getattr(cfg, n)!r}] {cc.get(n, '')}".rstrip())
    return "\n".join(rows)


def normalize(spec) -> dict:
    """Accept the shapes models actually write: a bare list of candidates; a candidate with
    `overrides` (or params/config) and no `variants`; a variant with flat `overrides`. Flat
    overrides are split by name: backtester switches to `config`, the rest to `params`."""
    if isinstance(spec, list):
        spec = {"candidates": spec}
    out = []
    for i, c in enumerate(spec.get("candidates") or []):
        if not isinstance(c, dict):
            continue
        c = dict(c)
        c.setdefault("id", f"C{i + 1}")
        if not c.get("variants"):
            c["variants"] = {"a": {k: c[k] for k in ("params", "config", "overrides") if k in c}}
        vs = {}
        for vn, v in (c["variants"] or {}).items():
            v = dict(v or {})
            ov = v.pop("overrides", None) or {}
            pv, cv = dict(v.get("params") or {}), dict(v.get("config") or {})
            for k, val in ov.items():
                (cv if k in CONFIG_OK else pv)[k] = val
            for k in list(pv):           # a switch filed under params belongs to config
                if k in CONFIG_OK and k not in sim_param_names():
                    cv[k] = pv.pop(k)
            vs[str(vn)] = {"params": pv, "config": cv}
        c["variants"] = vs
        out.append(c)
    return {"candidates": out}


def validate(spec: dict) -> tuple[list[tuple[str, str, dict, dict]], list[str]]:
    """(cid, variant, params, config) jobs, and the reasons anything was refused."""
    spec = normalize(spec)
    ok_p, jobs, refused = sim_param_names(), [], []
    p0, _ = base()
    for c in spec.get("candidates", []):
        cid = str(c.get("id", "?"))
        for vname, v in (c.get("variants") or {}).items():
            pv, cv = dict(v.get("params") or {}), dict(v.get("config") or {})
            bad = [k for k in pv if k not in ok_p] + [k for k in cv if k not in CONFIG_OK]
            if bad:
                refused.append(f"{cid}/{vname}: knob(s) not allowed: {', '.join(bad)}")
                continue
            try:      # types must match the field's current type
                for k, val in pv.items():
                    cur = getattr(p0, k)
                    if isinstance(cur, bool) != isinstance(val, bool) or not isinstance(val, (int, float, str, bool)):
                        raise TypeError(k)
            except TypeError as e:
                refused.append(f"{cid}/{vname}: bad value for {e}")
                continue
            jobs.append((cid, f"{cid}:{vname}", pv, cv))
    if len(jobs) > MAX_VARIANTS:
        refused += [f"{j[1]}: over the {MAX_VARIANTS}-variant budget" for j in jobs[MAX_VARIANTS:]]
        jobs = jobs[:MAX_VARIANTS]
    return jobs, refused


SHARED = ("close_inside_c", "close_ramp_c", "flatten_at_s", "lock_flat_after_s", "lock_win_c",
          "reduce_outside_band", "spot_cancel_first", "delta_cap_c", "delta_cap_src")


def run_job(args) -> dict:
    """One (day, variant): params = [live] + fee + the room's params; the sim switches that share a
    name with a live param follow the final params (so live's lock and ramp are in the base), then
    the room's config overrides."""
    day, name, pv, cv, *rest = args
    cv = {**(rest[0] if rest else {}), **cv}      # the spec's base_config, then the variant's
    import sim_sweep_20261208 as sw
    # A switch that exists on both sides (e.g. reduce_outside_band) is read from either by the
    # sim, so a config override must reach the params too, or it is silently ignored.
    pv = {**pv, **{k: v for k, v in cv.items() if k in SHARED}}
    p = replace(sw.base_params(), **FEE, **pv)
    sw.VARIANTS[name] = ({**FEE, **pv}, {**{k: getattr(p, k) for k in SHARED}, **cv})
    r = sw.run_one(day, name, None)
    return {"day": day, "name": name, "w": {w["slug"]: (w["pnl"], w["fills"]) for w in r["per_window"]}}


BLOCK_WINDOWS = 12      # Gemini audit #5: 12 five-minute windows = 1 hour per moving block


def block_bootstrap_means(by_day: list[np.ndarray], rng, n_boot: int = 2000,
                          block: int = BLOCK_WINDOWS) -> np.ndarray:
    """Moving-block bootstrap of the mean of paired window differences (Gemini audit #5).

    Each day is resampled on its own: its windows are cut into circular blocks of `block` windows
    (wrapping at the day's end), the blocks are drawn with replacement and cut back to the day's
    length, then the days are concatenated and averaged. Serial dependence inside a session is
    kept within a block. The days are not resampled, so this interval holds within-day dependence
    only: day-to-day variation in the mean is NOT in it. With few days that is a real limit, since
    a variant that wins one day and loses another is judged on within-day noise alone.
    """
    out = np.empty(n_boot)
    for b in range(n_boot):
        parts = []
        for d in by_day:
            n = len(d)
            if n == 0:
                continue
            L = min(block, n)
            k = -(-n // L)                                   # blocks needed to cover the day
            starts = rng.integers(0, n, k)
            idx = (starts[:, None] + np.arange(L)[None, :]) % n
            parts.append(d[idx.ravel()[:n]])
        out[b] = np.concatenate(parts).mean()
    return out


def score(days: list[str], res: dict, name: str, rng) -> dict:
    keys = [(d, s) for d in days for s in res.get((d, "base"), {}) if s in res.get((d, name), {})]
    if not keys:
        return {"n": 0}
    b = np.array([res[(d, "base")][s][0] for d, s in keys])
    v = np.array([res[(d, name)][s][0] for d, s in keys])
    fb = np.array([res[(d, "base")][s][1] for d, s in keys])
    fv = np.array([res[(d, name)][s][1] for d, s in keys])
    diff = v - b
    bs = [diff[rng.integers(0, len(diff), len(diff))].mean() for _ in range(2000)]
    # Legacy day-block bootstrap: resamples whole days. Kept under dlo_c/dhi_c so old bench.json
    # readers keep their meaning; with one or two days it has zero or three possible means, so it
    # no longer gates anything (Gemini audit #5).
    day_of = np.array([d for d, s_ in keys])
    uniq = sorted(set(day_of.tolist()))
    day_diffs = [diff[day_of == u] for u in uniq]
    dbs = []
    for _ in range(2000):
        pick = rng.integers(0, len(day_diffs), len(day_diffs))
        dbs.append(np.concatenate([day_diffs[i] for i in pick]).mean())
    # Block interval (Gemini audit #5): 1 h moving blocks within each day. Windows are put in time
    # order inside each day (slugs embed the window's start), so a block is a real hour.
    by_day = []
    for u in uniq:
        idx = sorted(np.flatnonzero(day_of == u), key=lambda i: keys[i][1])
        by_day.append(diff[idx])
    bbs = block_bootstrap_means(by_day, rng)
    win = lambda p, f: float(np.mean(p[f > 0] > 0)) if (f > 0).any() else float("nan")  # noqa: E731
    blo, bhi = 100 * np.percentile(bbs, 2.5), 100 * np.percentile(bbs, 97.5)
    return {"n": len(keys), "mean_c": 100 * v.mean(), "base_mean_c": 100 * b.mean(),
            "diff_c": 100 * diff.mean(), "lo_c": 100 * np.percentile(bs, 2.5), "hi_c": 100 * np.percentile(bs, 97.5),
            "dlo_c": 100 * np.percentile(dbs, 2.5), "dhi_c": 100 * np.percentile(dbs, 97.5),
            "blo_c": blo, "bhi_c": bhi, "block_windows": BLOCK_WINDOWS,
            "days": len(uniq),
            "win": win(v, fv), "base_win": win(b, fb), "traded": int((fv > 0).sum()), "sd": float(v.std()),
            "base_traded": int((fb > 0).sum()),
            # paired: windows both arms traded (sim audit, Dec 9: own-denominator win shares can
            # flatter a variant that trades fewer windows)
            "both": int(((fv > 0) & (fb > 0)).sum()),
            "win_both": float(np.mean(v[(fv > 0) & (fb > 0)] > 0)) if ((fv > 0) & (fb > 0)).any() else float("nan"),
            "base_win_both": float(np.mean(b[(fv > 0) & (fb > 0)] > 0)) if ((fv > 0) & (fb > 0)).any() else float("nan")}


def passes(s: dict, confirm: bool, extra: dict) -> bool:
    """The pre-registered rule. The win share is taken on the windows both arms traded (audit
    #29: own-denominator shares reward abstaining from the hard windows), and a PASS also needs
    the variant's own mean above 0c (a less negative loss is not a gain)."""
    if not s.get("n"):
        return False
    gain = s["win_both"] - s["base_win_both"]
    ok = (s["diff_c"] >= max(0.0, extra.get("min_mean_diff_c", 0.0))
          and gain >= max(0.0, extra.get("min_win_gain_pp", 0.0)) / 100
          and (s["diff_c"] >= MATERIAL_C or gain >= MATERIAL_PP / 100)
          and s["mean_c"] > 0)
    if confirm:
        # Gemini audit #5: the confirm gate is the 1 h block bootstrap's lower bound. A block
        # interval is wider than the iid one on serially dependent windows, so this is stricter.
        ok = ok and s["blo_c"] > -1.0
    return bool(ok)


def promoted(row: dict) -> bool:
    """PROMOTE: explore AND confirm pass (audit #28). A confirm PASS on its own never promotes."""
    return bool(row.get("explore_pass")) and bool(row.get("confirm_pass"))


def run(spec: dict, out: Path, jobs_n: int) -> dict:
    confirm_all = bool(spec.get("confirm_all")) if isinstance(spec, dict) else False
    # `base_config`: backtester switches applied to the base AND every variant (e.g. the sim
    # fidelity switches live_cadence / queue_credit), so a comparison changes one thing.
    # Operational parity is the default (audit #25); a spec's base_config overrides it explicitly.
    base_cfg = {**BENCH_BASE_CONFIG,
                **{k: v for k, v in ((spec.get("base_config") or {}) if isinstance(spec, dict) else {}).items()
                   if k in CONFIG_OK}}
    spec = normalize(spec)
    spec["confirm_all"] = confirm_all
    jobs, refused = validate(spec)
    kill = {str(c.get("id")): c.get("kill") or {} for c in spec.get("candidates", [])}
    res: dict = {}
    t0 = time.time()

    def batch(days, names):
        todo = [(d, "base", {}, {}, base_cfg) for d in days if (d, "base") not in res]
        todo += [(d, n, pv, cv, base_cfg) for d in days for (_, n, pv, cv) in jobs if n in names]
        with ProcessPoolExecutor(jobs_n) as ex:
            for r in ex.map(run_job, todo):
                res[(r["day"], r["name"])] = r["w"]

    names = [j[1] for j in jobs]
    batch(EXPLORE, names)
    out_rows = []
    for cid, name, pv, cv in jobs:
        s = score(EXPLORE, res, name, np.random.default_rng(7))
        out_rows.append({"candidate": cid, "variant": name, "params": pv, "config": cv,
                         "explore": s, "explore_pass": passes(s, False, kill.get(cid, {}))})
    cdays = confirm_days()
    # `"confirm_all": true` in the spec runs confirm for every variant: diagnostics only. Promotion
    # still needs an explore PASS (audit #28), so a confirm PASS alone never promotes.
    go = [r["variant"] for r in out_rows if r["explore_pass"] or spec.get("confirm_all")]
    if go and cdays:
        batch(cdays, go)
    for r in out_rows:
        r["promote"] = False
        if r["variant"] in go and cdays:
            s = score(cdays, res, r["variant"], np.random.default_rng(7))
            r["confirm"], r["confirm_pass"] = s, passes(s, True, kill.get(r["candidate"], {}))
            r["per_day"] = {d: score([d], res, r["variant"], np.random.default_rng(7)) for d in cdays}
        r["promote"] = promoted(r)
    doc = {"explore_days": EXPLORE, "confirm_days": cdays, "refused": refused, "rows": out_rows,
           "confirm_all": confirm_all, "approximations": APPROXIMATIONS, "block_windows": BLOCK_WINDOWS,
           "base_config": {**BENCH_BASE_CONFIG, **base_cfg},
           "secs": round(time.time() - t0), "rule": __doc__.split("Pre-registered rule")[1].split("\n\n")[0]}
    out.mkdir(parents=True, exist_ok=True)
    (out / "bench.json").write_text(json.dumps(doc, indent=1, default=float))
    (out / "tests.md").write_text(to_md(doc))
    return doc


def to_md(doc: dict) -> str:
    f = lambda s, k, d=1: "—" if not s or s.get(k) is None else f"{s[k]:+.{d}f}"  # noqa: E731
    bc = doc.get("base_config", {})
    L = [f"# Bench results (explore {', '.join(doc['explore_days'])}; confirm {', '.join(doc['confirm_days']) or 'none yet'})", "",
         f"Sim base config: {json.dumps(bc, sort_keys=True)} (operational parity unless a spec overrides it).",
         f"Approximations still in the output: {doc.get('approximations', APPROXIMATIONS)}", "",
         "Paired with the current live posture window by window. Rule: explore needs mean diff >= 0, win share "
         "on the windows both arms traded >= base's on those windows, a material change (+0.3c or +2 win points), "
         "and the variant's own mean above 0c; confirm also needs the 1 h block-bootstrap lower bound > -1c "
         f"(moving blocks of {BLOCK_WINDOWS} windows within each day; Gemini audit #5). "
         "PROMOTE needs explore PASS and confirm PASS. The iid window interval is shown, and the block one "
         "gates confirm.", ""]
    if doc.get("confirm_all"):
        L += ["(confirm_all: confirm columns are diagnostics; only PROMOTE counts.)", ""]
    for r in doc["rows"]:
        e = r["explore"]
        L.append(f"- **{r['variant']}** {json.dumps(r['params'] | r['config'])}: explore diff {f(e, 'diff_c')}c "
                 f"[window {f(e, 'lo_c')}, {f(e, 'hi_c')}; block {f(e, 'blo_c')}, {f(e, 'bhi_c')}], "
                 f"mean {f(e, 'mean_c', 2)}c, win {100 * e.get('win', float('nan')):.0f}% vs base "
                 f"{100 * e.get('base_win', float('nan')):.0f}% ({e.get('traded', 0)} vs {e.get('base_traded', 0)} traded; "
                 f"on the {e.get('both', 0)} both traded {100 * e.get('win_both', float('nan')):.0f}% vs "
                 f"{100 * e.get('base_win_both', float('nan')):.0f}%) → "
                 f"{'PASS' if r['explore_pass'] else 'FAIL'}")
        if "confirm" in r:
            c = r["confirm"]
            L.append(f"  confirm diff {f(c, 'diff_c')}c [window {f(c, 'lo_c')}, {f(c, 'hi_c')}; block {f(c, 'blo_c')}, "
                     f"{f(c, 'bhi_c')}], win {100 * c['win']:.0f}% vs "
                     f"{100 * c['base_win']:.0f}% ({c['traded']} vs {c['base_traded']} traded; both {100 * c['win_both']:.0f}% vs "
                     f"{100 * c['base_win_both']:.0f}%), mean {f(c, 'mean_c', 2)}c → {'PASS' if r['confirm_pass'] else 'FAIL'}; per day: " +
                     "; ".join(f"{d[5:]} {f(s, 'diff_c')}c/{100 * s['win']:.0f}%" for d, s in r["per_day"].items() if s.get("n")))
        L.append(f"  → {'PROMOTE' if r.get('promote') else 'no promotion'}")
    if doc["refused"]:
        L += ["", "Refused (not run):"] + [f"- {x}" for x in doc["refused"]]
    L += ["", f"({doc['secs']} s)"]
    return "\n".join(L) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--spec")
    ap.add_argument("--out")
    ap.add_argument("--jobs", type=int, default=5)
    ap.add_argument("--knobs", action="store_true")
    a = ap.parse_args()
    if a.knobs:
        print(knob_catalogue())
        return
    doc = run(json.loads(Path(a.spec).read_text()), Path(a.out), a.jobs)
    print(to_md(doc))


if __name__ == "__main__":
    main()
