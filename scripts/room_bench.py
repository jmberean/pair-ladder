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
  explore (Dec 7): paired mean diff >= 0c AND win share of traded windows >= baseline's, AND a
  material change: mean diff >= +0.3c OR win share +2 points or more (a no-op can't pass).
  confirm (Dec 8 and every later day with Time & Sales): the same on the pooled confirm days, AND the
  window-bootstrap 95% lower bound of the paired mean diff > -1c. Only explore passes go on to confirm.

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
CONFIG_OK = {"reduce_outside_band", "reduce_outside_band_losing_only", "reduce_to_close",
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
    return p, replace(BacktestConfig(params=p), **{k: getattr(p, k) for k in SHARED})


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
    win = lambda p, f: float(np.mean(p[f > 0] > 0)) if (f > 0).any() else float("nan")  # noqa: E731
    return {"n": len(keys), "mean_c": 100 * v.mean(), "base_mean_c": 100 * b.mean(),
            "diff_c": 100 * diff.mean(), "lo_c": 100 * np.percentile(bs, 2.5), "hi_c": 100 * np.percentile(bs, 97.5),
            "win": win(v, fv), "base_win": win(b, fb), "traded": int((fv > 0).sum()), "sd": float(v.std()),
            "base_traded": int((fb > 0).sum()),
            # paired: windows both arms traded (sim audit, Dec 9: own-denominator win shares can
            # flatter a variant that trades fewer windows)
            "both": int(((fv > 0) & (fb > 0)).sum()),
            "win_both": float(np.mean(v[(fv > 0) & (fb > 0)] > 0)) if ((fv > 0) & (fb > 0)).any() else float("nan"),
            "base_win_both": float(np.mean(b[(fv > 0) & (fb > 0)] > 0)) if ((fv > 0) & (fb > 0)).any() else float("nan")}


def passes(s: dict, confirm: bool, extra: dict) -> bool:
    if not s.get("n"):
        return False
    ok = s["diff_c"] >= max(0.0, extra.get("min_mean_diff_c", 0.0)) and \
        s["win"] >= s["base_win"] + max(0.0, extra.get("min_win_gain_pp", 0.0)) / 100 and \
        (s["diff_c"] >= MATERIAL_C or s["win"] >= s["base_win"] + MATERIAL_PP / 100)
    if confirm:
        ok = ok and s["lo_c"] > -1.0
    return bool(ok)


def run(spec: dict, out: Path, jobs_n: int) -> dict:
    confirm_all = bool(spec.get("confirm_all")) if isinstance(spec, dict) else False
    # `base_config`: backtester switches applied to the base AND every variant (e.g. the sim
    # fidelity switches live_cadence / queue_credit), so a comparison changes one thing.
    base_cfg = {k: v for k, v in ((spec.get("base_config") or {}) if isinstance(spec, dict) else {}).items()
                if k in CONFIG_OK}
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
    # `"confirm_all": true` in the spec runs confirm for every variant (the lead's diagnostics; the
    # pass/fail columns still apply the pre-registered rule).
    go = [r["variant"] for r in out_rows if r["explore_pass"] or spec.get("confirm_all")]
    if go and cdays:
        batch(cdays, go)
    for r in out_rows:
        if r["variant"] in go and cdays:
            s = score(cdays, res, r["variant"], np.random.default_rng(7))
            r["confirm"], r["confirm_pass"] = s, passes(s, True, kill.get(r["candidate"], {}))
            r["per_day"] = {d: score([d], res, r["variant"], np.random.default_rng(7)) for d in cdays}
    doc = {"explore_days": EXPLORE, "confirm_days": cdays, "refused": refused, "rows": out_rows,
           "secs": round(time.time() - t0), "rule": __doc__.split("Pre-registered rule")[1].split("\n\n")[0]}
    out.mkdir(parents=True, exist_ok=True)
    (out / "bench.json").write_text(json.dumps(doc, indent=1, default=float))
    (out / "tests.md").write_text(to_md(doc))
    return doc


def to_md(doc: dict) -> str:
    f = lambda s, k, d=1: "—" if not s or s.get(k) is None else f"{s[k]:+.{d}f}"  # noqa: E731
    L = [f"# Bench results (explore {', '.join(doc['explore_days'])}; confirm {', '.join(doc['confirm_days']) or 'none yet'})", "",
         "Paired with the current live posture window by window. Rule: explore needs mean diff >= 0 and win share >= base, "
         "and a material change (+0.3c or +2 win points); confirm also needs the bootstrap lower bound > -1c. "
         "The goal also needs the variant's own mean above 0c (shown as 'mean').", ""]
    for r in doc["rows"]:
        e = r["explore"]
        L.append(f"- **{r['variant']}** {json.dumps(r['params'] | r['config'])}: explore diff {f(e, 'diff_c')}c "
                 f"[{f(e, 'lo_c')}, {f(e, 'hi_c')}], win {100 * e.get('win', float('nan')):.0f}% vs base "
                 f"{100 * e.get('base_win', float('nan')):.0f}% ({e.get('traded', 0)} vs {e.get('base_traded', 0)} traded; "
                 f"on the {e.get('both', 0)} both traded {100 * e.get('win_both', float('nan')):.0f}% vs "
                 f"{100 * e.get('base_win_both', float('nan')):.0f}%) → "
                 f"{'PASS' if r['explore_pass'] else 'FAIL'}")
        if "confirm" in r:
            c = r["confirm"]
            L.append(f"  confirm diff {f(c, 'diff_c')}c [{f(c, 'lo_c')}, {f(c, 'hi_c')}], win {100 * c['win']:.0f}% vs "
                     f"{100 * c['base_win']:.0f}% ({c['traded']} vs {c['base_traded']} traded; both {100 * c['win_both']:.0f}% vs "
                     f"{100 * c['base_win_both']:.0f}%), mean {f(c, 'mean_c', 2)}c → {'PASS' if r['confirm_pass'] else 'FAIL'}; per day: " +
                     "; ".join(f"{d[5:]} {f(s, 'diff_c')}c/{100 * s['win']:.0f}%" for d, s in r["per_day"].items() if s.get("n")))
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
