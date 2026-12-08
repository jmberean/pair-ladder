"""W6 audit: file modes on data/, which account-data files other local users could read, and
whether git tracks or would ignore anything secret-like.

Reads metadata and counts only; it does not print file contents. Run:
uv run python scripts/audit_r8/w6_c_perms_git.py
"""

from __future__ import annotations

import collections
import re
import stat
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DATA = REPO / "data"
ACCOUNT_NAMES = re.compile(r"^(venue_|private_|fills_|decisions_|shadow_|kpi_|events_|hot_|"
                           r"model_|competition_|manifest_|summary_|day_anchor)")


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True,
                          text=True).stdout


def modes() -> None:
    home = Path("/Users/john")
    print("1. directory modes on the path to data/ (other staff-group users can traverse "
          "a 750 home):")
    for p in (home, REPO, DATA):
        if p.exists():
            print(f"   {oct(stat.S_IMODE(p.stat().st_mode))} {p}")
    files = [p for p in DATA.rglob("*") if p.is_file() and p.suffix != ".parquet"]
    by_mode = collections.Counter(oct(stat.S_IMODE(p.stat().st_mode)) for p in files)
    owners = collections.Counter(p.stat().st_uid for p in files)
    print(f"2. non-parquet files under data/: {len(files)}; modes {dict(by_mode)}; "
          f"owner uids {dict(owners)}")
    world = [p for p in files if p.stat().st_mode & stat.S_IROTH]
    acct = [p for p in world if ACCOUNT_NAMES.match(p.name)]
    print(f"   world-readable (o+r): {len(world)}; of which account-data names: {len(acct)}")
    by_dir = collections.Counter(str(p.parent.relative_to(REPO)) for p in acct)
    for d, n in by_dir.most_common(6):
        print(f"     {n:>4} in {d}")
    anchors = [p for p in files if p.name == "day_anchor.json"]
    modes_seen = sorted({oct(stat.S_IMODE(p.stat().st_mode)) for p in anchors})
    print(f"   day_anchor.json modes: {modes_seen}")
    venue = DATA / "live_us/live/raw"
    if venue.exists():
        for p in sorted(venue.glob("venue_*.jsonl")):
            n = 0
            with open(p, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "/v1/account/balances" in line:
                        n += 1
            print(f"   {p.name}: lines with account balance responses: {n} (contents not shown)")


def git_checks() -> None:
    print("\n3. git: tracked files whose names look secret-like")
    tracked = git("ls-files").splitlines()
    pat = re.compile(r"(\.env|\.pem|\.key$|\.p8|\.p12|\.pfx|secret|credential|token|keychain|"
                     r"id_rsa|id_ed25519)", re.I)
    hits = [t for t in tracked if pat.search(t)]
    print(f"   tracked: {len(tracked)} files; secret-like names: {hits or 'none'}")
    print(f"   tracked under data/ or reports/: "
          f"{sum(1 for t in tracked if t.startswith(('data/', 'reports/')))}")
    hist = git("log", "--all", "--diff-filter=A", "--name-only", "--format=")
    hh = sorted({h for h in hist.splitlines() if pat.search(h)})
    print(f"   ever added in history (secret-like names): {hh or 'none'}")
    pem = git("log", "--all", "-G", "BEGIN [A-Z ]*PRIVATE KEY", "--oneline").strip()
    print(f"   commits whose diff adds a PEM private key block: {len(pem.splitlines())}")
    print("\n4. .gitignore coverage of names a secret would take")
    names = ("data/x.jsonl", "reports/x.json", ".env", ".env.local", "api.secret", "x.pem",
             "id.key", "credentials.json", "secrets.toml", ".claude/settings.local.json")
    for name in names:
        r = subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", name])
        print(f"   {'ignored' if r.returncode == 0 else 'NOT ignored':<12} {name}")


if __name__ == "__main__":
    modes()
    git_checks()
