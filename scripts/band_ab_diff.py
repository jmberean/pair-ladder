"""Band A/B difference (arm B minus arm A, per traded window) with iid and run-block bootstraps,
and per-run arm means. Usage: uv run python scripts/band_ab_diff.py RUN [RUN ...]"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pilot_report as pr  # noqa: E402
from band_ab_readout import arm_of  # noqa: E402

ROOT = Path(__file__).resolve().parents[1] / "data" / "live_us" / "live"


def arm_rows(runs: list[str]) -> dict[str, tuple[list[float], list[float]]]:
    """Per run, the scored window P&L (USD) of arm A and arm B."""
    out = {}
    for rid in runs:
        run = pr.load_run(ROOT, rid)
        tw = pr.traded_windows(run)
        fills: dict[str, list[dict]] = {}
        for r in run["streams"]["fills"]:
            if r.get("kind") == "fill":
                fills.setdefault(r["slug"], []).append(r)
        am = arm_of(tw["rows"], fills)
        a = [r["pnl"] for r in tw["rows"] if r["pnl"] is not None and am.get(r["slug"]) == "A"]
        b = [r["pnl"] for r in tw["rows"] if r["pnl"] is not None and am.get(r["slug"]) == "B"]
        out[rid] = (a, b)
    return out


def q(x, p: float) -> float:
    return float(np.quantile(x, p)) * 100


def main(runs: list[str]) -> int:
    by = arm_rows(runs)
    a_all = np.array(sum((v[0] for v in by.values()), []))
    b_all = np.array(sum((v[1] for v in by.values()), []))
    rng = np.random.default_rng(11)
    d = b_all.mean() - a_all.mean()
    iid = [rng.choice(b_all, b_all.size).mean() - rng.choice(a_all, a_all.size).mean()
           for _ in range(5000)]
    print(f"diff B-A {d * 100:.2f}c  iid CI [{q(iid, .025):.2f}, {q(iid, .975):.2f}]")
    blk = []
    for _ in range(5000):
        pick = rng.choice(runs, len(runs))
        a = sum((by[r][0] for r in pick), [])
        b = sum((by[r][1] for r in pick), [])
        blk.append(np.mean(b) - np.mean(a))
    print(f"run-block CI [{q(blk, .025):.2f}, {q(blk, .975):.2f}]")
    for rid, (a, b) in by.items():
        print(rid, f"A n{len(a)} {np.mean(a) * 100:+.1f}c  B n{len(b)} {np.mean(b) * 100:+.1f}c")
    print("worst 3: A", np.sort(a_all)[:3] * 100, "B", np.sort(b_all)[:3] * 100)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
