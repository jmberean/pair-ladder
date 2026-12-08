"""W6 audit: scan every non-parquet file under data/ for credential material, reporting shapes only.

Credential material would look like: an X-PM-* auth header name, an Idempotency-Key header, an
Authorization or cookie field, a PEM private-key block, or a base64 token of the length an
Ed25519 signature (64 bytes, 86 chars + "==") or seed/public key (32 bytes, 43 chars + "=")
has, as a JSON string value. The scan never prints a matched value. For base64 hits it prints
the JSON key name and the decoded length, and it counts repeats by a salted hash (a repeated
32-byte token across lines would be a key that leaked; a signature never repeats).

Output: per file group, lines scanned, hits by class, key names, and the file and line number
of each header-name hit. [redacted] markers are counted too (scrubber activity).

Parquet (binary, column-compressed) is not scanned; .gz files are read through gzip -dc.
Run: uv run python scripts/audit_r8/w6_c_log_scan.py [--gz] [--limit-mb N]
"""

from __future__ import annotations

import gzip
import hashlib
import base64
import binascii
import collections
import os
import re
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DATA = REPO / "data"
SALT = os.urandom(16)

HEADER = re.compile(rb"(?i)x-pm-(access-key|timestamp|signature)")
IDEM = re.compile(rb"(?i)idempotency[-_]?key")
AUTH = re.compile(rb'"(authorization|proxy-authorization|cookie|set-cookie)"\s*:')
PEM = re.compile(rb"BEGIN [A-Z ]*PRIVATE KEY")
SIG_JSON = re.compile(rb'"([A-Za-z_0-9.\-]{1,40})":"([A-Za-z0-9+/]{86}==)"')
KEY_JSON = re.compile(rb'"([A-Za-z_0-9.\-]{1,40})":"([A-Za-z0-9+/]{43}=)"')
BARE86 = re.compile(rb"[A-Za-z0-9+/]{86}==")
REDACT = re.compile(rb"\[redacted\]")
COMBINED = re.compile(
    rb'x-pm-(?:access-key|timestamp|signature)|idempotency[-_]?key|"(?:authorization|proxy-authorization|cookie|set-cookie)"\s*:'
    rb"|BEGIN [A-Z ]*PRIVATE KEY|\[redacted\]|[A-Za-z0-9+/]{86}==|[A-Za-z0-9+/]{43}=",
    re.I,
)


def group_of(p: Path) -> str:
    rel = p.relative_to(DATA).parts
    return rel[0] if rel else "?"


def iter_targets(include_gz: bool) -> list[Path]:
    out = []
    for p in sorted(DATA.rglob("*")):
        if not p.is_file() or p.suffix == ".parquet":
            continue
        if p.suffix == ".gz" and not include_gz:
            continue
        out.append(p)
    return out


def scan(path: str) -> dict:
    p = Path(path)
    res = {"file": str(p.relative_to(REPO)), "lines": 0, "bytes": 0,
           "classes": collections.Counter(), "key_names": collections.Counter(),
           "decoded_len": collections.Counter(), "repeats": collections.Counter(),
           "header_hits": [], "error": None}
    opener = gzip.open if p.suffix == ".gz" else open
    try:
        with opener(p, "rb") as f:
            for lineno, raw in enumerate(f, 1):
                res["lines"] += 1
                res["bytes"] += len(raw)
                if not COMBINED.search(raw):
                    continue
                for m in HEADER.finditer(raw):
                    res["classes"]["x_pm_header"] += 1
                    if len(res["header_hits"]) < 20:
                        res["header_hits"].append((lineno, m.group(0).decode()))
                for _ in IDEM.finditer(raw):
                    res["classes"]["idempotency_key"] += 1
                for _ in AUTH.finditer(raw):
                    res["classes"]["auth_field"] += 1
                for _ in PEM.finditer(raw):
                    res["classes"]["pem_private_key"] += 1
                for _ in REDACT.finditer(raw):
                    res["classes"]["redacted_marker"] += 1
                for m in SIG_JSON.finditer(raw):
                    _count_b64(res, m.group(1), m.group(2), "sig64")
                for m in KEY_JSON.finditer(raw):
                    _count_b64(res, m.group(1), m.group(2), "key32")
                for m in BARE86.finditer(raw):
                    res["classes"]["bare_86eq_token"] += 1
    except (OSError, EOFError, gzip.BadGzipFile) as e:
        res["error"] = type(e).__name__
    return res


def _count_b64(res: dict, key: bytes, blob: bytes, shape: str) -> None:
    try:
        n = len(base64.b64decode(blob, validate=True))
    except binascii.Error:
        n = -1
    res["classes"][f"b64_{shape}_json_value"] += 1
    res["key_names"][f"{key.decode()}|{shape}|{n}B"] += 1
    digest = hashlib.sha256(SALT + blob).hexdigest()[:12]   # counted, never printed
    res["repeats"][digest] += 1


def main() -> None:
    include_gz = "--gz" in sys.argv
    limit_mb = None
    if "--limit-mb" in sys.argv:
        limit_mb = float(sys.argv[sys.argv.index("--limit-mb") + 1])
    targets = iter_targets(include_gz)
    if limit_mb is not None:
        targets = [t for t in targets if t.stat().st_size <= limit_mb * 1e6]
    print(f"targets: {len(targets)} files (gz {'included' if include_gz else 'skipped'}); "
          f"parquet not scanned")
    totals = collections.Counter()
    by_group: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    group_files: collections.Counter = collections.Counter()
    key_names: collections.Counter = collections.Counter()
    repeats: collections.Counter = collections.Counter()
    header_rows = []
    errors = []
    lines_total = bytes_total = 0
    workers = min(8, os.cpu_count() or 4)
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for r in ex.map(scan, [str(t) for t in targets], chunksize=4):
            g = "/".join(r["file"].split("/")[1:3])
            group_files[g] += 1
            lines_total += r["lines"]
            bytes_total += r["bytes"]
            by_group[g].update(r["classes"])
            totals.update(r["classes"])
            key_names.update(r["key_names"])
            repeats.update(r["repeats"])
            for ln, name in r["header_hits"]:
                header_rows.append((r["file"], ln, name))
            if r["error"]:
                errors.append((r["file"], r["error"]))
    print(f"lines scanned: {lines_total:,}; bytes: {bytes_total / 1e9:.2f} GB")
    print("\nhits by data group (files / class counts):")
    for g in sorted(group_files):
        cls = dict(by_group[g]) if by_group[g] else "none"
        print(f"  {g:<12} files={group_files[g]:<5} {cls}")
    print("\nTOTAL hits by class:", dict(totals) if totals else "none")
    print("\nJSON key names carrying base64 token shapes (name | shape | decoded bytes: count):")
    for k, n in key_names.most_common(20):
        print(f"  {k}: {n}")
    if not key_names:
        print("  none")
    rep = sorted(repeats.values(), reverse=True)
    print(f"\ndistinct base64 token values: {len(repeats)}; values seen more than once: "
          f"{sum(1 for v in rep if v > 1)}; max repeats of one value: {rep[0] if rep else 0}")
    print("\nheader-name hits (file, line, header name); values are not read out:")
    for row in header_rows[:40]:
        print(f"  {row[0]}:{row[1]} {row[2]}")
    if not header_rows:
        print("  none")
    if errors:
        print("\nread errors:", errors[:10])


if __name__ == "__main__":
    main()
