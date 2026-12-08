"""W6 Audit: Scan raw logs, captures, manifests, probes, and WS archives for secret/auth leaks."""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

PATTERNS: dict[str, re.Pattern[str]] = {
    "x_pm_header": re.compile(r"x-pm-(access-key|timestamp|signature)", re.I),
    "authorization": re.compile(r'"?authorization"?\s*[:=]', re.I),
    "idempotency_key": re.compile(r"idempotency-key", re.I),
    "signature_word": re.compile(r"signature", re.I),
    "secret_word": re.compile(r"secret", re.I),
    "private_key": re.compile(r"private[_-]?key|BEGIN [A-Z ]*PRIVATE KEY", re.I),
    "keychain_word": re.compile(r"keychain|key_id_service|secret_service", re.I),
    "access_or_api_key": re.compile(r"(access|api)[_-]?key|key[_-]?id", re.I),
    "b64_32_64_blob": re.compile(
        r"(?<![A-Za-z0-9+/=_-])(?:[A-Za-z0-9+/]{43}=|[A-Za-z0-9+/]{86}==)(?![A-Za-z0-9+/=_-])"
    ),
    "bearer_or_jwt": re.compile(
        r"Bearer\s+[A-Za-z0-9._-]+|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    ),
    "redacted_marker": re.compile(r"\[redacted\]"),
}

PREFILTER_KW = re.compile(
    rb"x-pm-|authoriz|idempotency|signature|secret|private[_-]?key|PRIVATE KEY"
    rb"|keychain|key_id_service|(?:access|api)[_-]?key|key[_-]?id"
    rb"|Bearer\s|eyJ|\[redacted\]",
    re.I,
)


def _has_candidate(buf: bytes) -> bool:
    return b'="' in buf or b'=\\"' in buf or bool(PREFILTER_KW.search(buf))


def iter_target_files() -> list[tuple[str, Path]]:
    targets: list[tuple[str, Path]] = []
    groups = [
        ("live_raw_venue", ROOT / "data/live_us/live/raw", "venue_*.jsonl"),
        ("live_raw_private", ROOT / "data/live_us/live/raw", "private_*.jsonl"),
        ("live_events", ROOT / "data/live_us/live", "events_*.jsonl"),
        ("live_other", ROOT / "data/live_us/live", "*.json*"),
        ("paper_all", ROOT / "data/live_us/paper", "*"),
        ("probes", ROOT / "data/live_us/probes", "*.json"),
        ("us_runs", ROOT / "data/us/runs", "*.json"),
        ("us_raw_ws", ROOT / "data/us/raw_ws", "*.jsonl.gz"),
        ("text_logs", ROOT / "data/logs", "*.log"),
    ]
    seen: set[Path] = set()
    for group, base, pat in groups:
        if not base.exists():
            continue
        it = base.rglob(pat) if group in ("paper_all", "us_raw_ws") else base.glob(pat)
        for p in sorted(it):
            if not p.is_file():
                continue
            rp = p.resolve()
            if rp in seen:
                continue
            seen.add(rp)
            targets.append((group, p))
    return targets


def _scan_stream(f) -> tuple[int, int, Counter[str], dict[str, list[tuple[int, str]]]]:
    lines = 0
    nbytes = 0
    counts: Counter[str] = Counter()
    samples: dict[str, list[tuple[int, str]]] = {}
    chunk_size = 4 * 1024 * 1024

    while True:
        chunk = f.read(chunk_size)
        if not chunk:
            break
        if not chunk.endswith(b"\n"):
            rest = f.readline()
            if rest:
                chunk += rest
        nbytes += len(chunk)
        chunk_lines = chunk.count(b"\n")
        if not chunk.endswith(b"\n"):
            chunk_lines += 1
        if _has_candidate(chunk):
            for idx, raw in enumerate(chunk.splitlines(), 1):
                if not _has_candidate(raw):
                    continue
                lineno = lines + idx
                line = raw.decode("utf-8", errors="replace")
                for name, rx in PATTERNS.items():
                    for m in rx.finditer(line):
                        counts[name] += 1
                        lst = samples.setdefault(name, [])
                        if len(lst) < 5:
                            ctx_lo = max(0, m.start() - 40)
                            ctx_hi = min(len(line), m.end() + 80)
                            lst.append((lineno, line[ctx_lo:ctx_hi].strip()))
        lines += chunk_lines
    return lines, nbytes, counts, samples


def scan_one(item: tuple[str, Path]) -> tuple[str, str, int, int, Counter[str], dict[str, list[tuple[int, str]]]]:
    group, p = item
    if p.suffix == ".gz":
        proc = subprocess.Popen(["gzip", "-dc", str(p)], stdout=subprocess.PIPE)
        assert proc.stdout is not None
        try:
            lines, nbytes, counts, samples = _scan_stream(proc.stdout)
        finally:
            proc.stdout.close()
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(f"gzip -dc failed on {p} with rc={rc}")
    else:
        with open(p, "rb") as f:
            lines, nbytes, counts, samples = _scan_stream(f)
    return group, str(p.relative_to(ROOT)), lines, nbytes, counts, samples


def main() -> None:
    targets = iter_target_files()
    group_files: Counter[str] = Counter()
    group_lines: Counter[str] = Counter()
    group_bytes: Counter[str] = Counter()
    group_hits: dict[str, Counter[str]] = {}
    all_samples: dict[str, list[tuple[str, int, str]]] = {}

    workers = min(8, os.cpu_count() or 4)
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for group, rel, lines, nbytes, counts, samples in ex.map(scan_one, targets):
            group_files[group] += 1
            group_lines[group] += lines
            group_bytes[group] += nbytes
            gh = group_hits.setdefault(group, Counter())
            gh.update(counts)
            for name, lst in samples.items():
                out = all_samples.setdefault(f"{group}:{name}", [])
                for lineno, ctx in lst:
                    if len(out) < 5:
                        out.append((rel, lineno, ctx))

    print(f"Total unique files scanned: {len(targets)}")
    print(f"Total lines scanned: {sum(group_lines.values()):,}")
    print(f"Total bytes scanned (uncompressed): {sum(group_bytes.values()):,}")
    print("\n--- Per-group summary ---")
    for g in sorted(group_files):
        hits = dict(group_hits.get(g, {}))
        print(
            f"  {g:18s}: files={group_files[g]:3d}  lines={group_lines[g]:9,d}"
            f"  bytes={group_bytes[g]:11,d}  hits={hits}"
        )

    print("\n--- Sample matches (up to 5 per group:pattern) ---")
    for key in sorted(all_samples):
        print(f"[{key}]")
        for rel, lineno, ctx in all_samples[key]:
            print(f"  {rel}:{lineno}: {ctx}")


if __name__ == "__main__":
    main()
