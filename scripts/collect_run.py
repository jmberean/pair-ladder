"""Gather one run's records into a folder of its own: data/live_us/runs/<env>/<run>/.

The app writes shared day files (events_<day>.jsonl, raw/venue_<day>.jsonl, ...) so a
crash never loses a run's rows. This copies out only the rows of one run (by `run`
field; ledger rows by time, since the ledger carries no run id), plus the manifest,
summary and the pilot report (text and JSON). Read-only on the sources; rerunning
rewrites the folder.

    uv run python scripts/collect_run.py                      # latest live run
    uv run python scripts/collect_run.py --run 20261207T151029Z-99286
    uv run python scripts/collect_run.py --root data/live_us/paper
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import pilot_report  # noqa: E402

LEDGERS = {"live": "live_us.jsonl", "paper": "paper.jsonl"}


def latest_run(root: Path) -> str:
    ms = sorted(root.glob("manifest_*.json"), key=lambda p: p.stat().st_mtime)
    if not ms:
        raise SystemExit(f"no manifest under {root}")
    return ms[-1].stem.removeprefix("manifest_")


def copy_rows(src: Path, dst: Path, run: str) -> int:
    """Append the rows of `src` whose `run` is this run; return how many."""
    n = 0
    tag = f'"run":"{run}"'
    with src.open(encoding="utf-8", errors="replace") as f, dst.open("a", encoding="utf-8") as out:
        for line in f:
            if tag not in line and run not in line:
                continue
            try:
                if json.loads(line).get("run") != run:
                    continue
            except ValueError:
                continue
            out.write(line)
            n += 1
    return n


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", help="run id (default: the latest manifest)")
    ap.add_argument("--root", default="data/live_us/live",
                    help="data/live_us/live (default) or data/live_us/paper")
    ap.add_argument("--out", default="data/live_us/runs", help="parent of the run folders")
    a = ap.parse_args(argv)
    root = Path(a.root)
    env = root.name
    run = a.run or latest_run(root)
    dest = Path(a.out) / env / run
    if dest.exists():
        shutil.rmtree(dest)
    (dest / "raw").mkdir(parents=True)

    counts: dict[str, int] = {}
    for name in (f"manifest_{run}.json", f"summary_{run}.json"):
        if (root / name).exists():
            shutil.copy2(root / name, dest / (name.split("_")[0] + ".json"))
            counts[name.split("_")[0]] = 1
    manifest = json.loads((root / f"manifest_{run}.json").read_text())
    summary_p = root / f"summary_{run}.json"
    summary = json.loads(summary_p.read_text()) if summary_p.exists() else {}
    t0 = float(manifest.get("started") or 0)
    t1 = float(summary.get("ended") or 9e12)

    for src in sorted(list(root.glob("*_*.jsonl")) + list((root / "raw").glob("*_*.jsonl"))):
        stream = src.relative_to(root).as_posix().rsplit("_", 1)[0]   # e.g. events, raw/venue
        n = copy_rows(src, dest / f"{stream}.jsonl", run)
        counts[stream] = counts.get(stream, 0) + n
    for stream, n in list(counts.items()):
        p = dest / f"{stream}.jsonl"
        if n == 0 and p.exists():
            p.unlink()

    ledger = root.parent / "ledger" / LEDGERS.get(env, "")
    if ledger.is_file():
        n = 0
        with ledger.open() as f, (dest / "ledger.jsonl").open("w") as out:
            for line in f:
                try:
                    ts = float(json.loads(line).get("local_ts") or 0)
                except ValueError:
                    continue
                if t0 <= ts <= t1 + 5:
                    out.write(line)
                    n += 1
        counts["ledger"] = n

    buf = io.StringIO()
    try:
        rep = pilot_report.build(pilot_report.load_run(root, run))
        with contextlib.redirect_stdout(buf):
            print(pilot_report.render(rep))
        (dest / "report.txt").write_text(buf.getvalue(), encoding="utf-8")
        (dest / "report.json").write_text(json.dumps(rep, indent=2, default=str),
                                          encoding="utf-8")
    except Exception as e:   # the rows are still worth keeping without a report
        (dest / "report_error.txt").write_text(repr(e), encoding="utf-8")
        print(f"report failed: {e!r}", file=sys.stderr)

    (dest / "index.json").write_text(json.dumps(
        {"run": run, "env": env, "started": t0, "ended": summary.get("ended"),
         "exit_reason": summary.get("exit_reason"), "rows": counts}, indent=2))
    print(dest)
    for k, v in sorted(counts.items()):
        print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
