"""Score paper or live runs on the alts against Gemini round 5's adverse-selection fingerprints.

Per run: fills, contracts, markouts at 1, 5, 30 s and settlement (cents per contract, favourable
when positive), instant fills (filled under 2 s after placement), cancel races, share of
two-sided windows (among windows with 2+ fills), and the adverse coin spot move in the 1 s after
each fill (cents of probability, via the fill's delta: needs `delta_c_per_bp` in the record).

    uv run python scripts/alt_fingerprints.py --root data/live_us/paper --runs RUN1,RUN2

Kill rule (2-day live test, round 5): stop a coin if 5 s markout < -0.5c, or 1 s trade-through
> 50%, or the adverse spot move after fills averages > 1c.

Markout intervals (per horizon h): m{h}_w is the contract-weighted markout (sum of cents x qty
over sum of qty, per window, then pooled), and m{h}_lo / m{h}_hi its 95% cluster-t interval over
windows (kpi.ratio_ci). m{h} itself stays the unweighted mean of the fills' marks. m{h}_G counts
the windows in the interval; m{h}_descriptive is true below 10 windows, where the interval only
describes the sample.
"""

from __future__ import annotations

import argparse
import glob
import json
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strategy.live import kpi  # noqa: E402


def load(root: Path, runs: set[str]) -> tuple[dict, dict]:
    fills: dict[str, dict] = {}
    marks: dict[str, dict[str, float]] = defaultdict(dict)
    for f in sorted(glob.glob(str(root / "fills_*.jsonl"))):
        for line in Path(f).read_text().splitlines():
            d = json.loads(line)
            if d.get("run") not in runs:
                continue
            if d["kind"] == "fill" and not d.get("exit") and not d.get("ghost"):
                fills[d["fid"]] = d
            elif d["kind"] == "mark":
                marks[d["id"]][d["h"]] = d["cents"]
    return fills, marks


def summarize(run: str, fills: dict, marks: dict) -> dict:
    fs = [f for f in fills.values() if f["run"] == run]
    out: dict = {"run": run, "fills": len(fs), "contracts": sum(f["qty"] for f in fs)}
    if not fs:
        return out
    slug = fs[0]["slug"].split("-updown")[0]
    out["product"] = slug
    for h in ("1", "5", "30", "settle"):
        v = [marks[f["fid"]][h] for f in fs if h in marks.get(f["fid"], {})]
        out[f"m{h}"] = round(st.mean(v), 2) if v else None
        out[f"n{h}"] = len(v)
        rows = [(f["slug"], f["qty"] * marks[f["fid"]][h], f["qty"])
                for f in fs if h in marks.get(f["fid"], {})]
        ci = kpi.ratio_ci(rows)  # one row per fill; ratio_ci sums each window first
        for key, val in (("w", ci["value"]), ("lo", ci["lo"]), ("hi", ci["hi"])):
            out[f"m{h}_{key}"] = None if val is None else round(val, 2)
        out[f"m{h}_G"] = ci["n_clusters"]
        out[f"m{h}_descriptive"] = ci["descriptive"]
    ttf = [f["time_to_fill_s"] for f in fs if f.get("time_to_fill_s") is not None]
    out["instant_share"] = round(sum(t < 2.0 for t in ttf) / len(ttf), 2) if ttf else None
    out["cancel_race_share"] = round(sum(bool(f.get("cancel_race")) for f in fs) / len(fs), 2)
    by_w: dict[str, set[str]] = defaultdict(set)
    n_w: dict[str, int] = defaultdict(int)
    for f in fs:
        by_w[f["slug"]].add(f["side"])
        n_w[f["slug"]] += 1
    multi = [w for w, n in n_w.items() if n >= 2]
    out["two_sided_share"] = (round(sum(len(by_w[w]) == 2 for w in multi) / len(multi), 2)
                              if multi else None)
    out["windows_with_fill"] = len(n_w)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default="data/live_us/paper")
    ap.add_argument("--runs", required=True, help="comma list of run ids")
    a = ap.parse_args()
    runs = set(a.runs.split(","))
    fills, marks = load(Path(a.root), runs)
    for r in sorted(runs):
        print(json.dumps(summarize(r, fills, marks)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
