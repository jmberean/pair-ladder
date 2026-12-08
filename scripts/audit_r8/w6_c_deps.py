"""W6 audit: pinning and known-vulnerability check of the locked dependencies.

1. Confirms every direct dependency in pyproject.toml is pinned with "==", and that uv.lock is
   tracked by git.
2. Exports the lock to a requirements file in the scratchpad (uv export reads uv.lock only and
   installs nothing).
3. Runs pip-audit through uvx (a throwaway tool environment, not the project env) against that
   file. pip-audit queries the public vulnerability index; no venue or keyed service is contacted.
4. Prints the versions of the security-relevant packages.

Run: uv run python scripts/audit_r8/w6_c_deps.py
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OUT = Path("/private/tmp/claude-501/s/537343666011/scratchpad/w6_deps")
SECURITY = ["cryptography", "httpx", "httpcore", "h11", "websockets", "certifi", "idna",
            "anyio", "cffi", "pycparser", "pyarrow", "duckdb", "polars", "numpy", "scipy",
            "pytest"]


def pins() -> None:
    cfg = tomllib.loads((REPO / "pyproject.toml").read_text())
    deps = cfg["project"]["dependencies"]
    loose = [d for d in deps if "==" not in d]
    print(f"1. direct runtime deps: {len(deps)}; not pinned with ==: {loose or 'none'}")
    dev = cfg["dependency-groups"]["dev"]
    print(f"   dev group: {len(dev)}; not pinned: {[d for d in dev if '==' not in d] or 'none'}")
    tracked = subprocess.run(["git", "-C", str(REPO), "ls-files", "uv.lock", "pyproject.toml"],
                             capture_output=True, text=True).stdout.split()
    print(f"   tracked in git: {tracked}")


def export() -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    req = OUT / "req.txt"
    r = subprocess.run(["uv", "export", "--frozen", "--no-hashes", "--no-emit-project",
                        "--format", "requirements-txt", "-o", str(req)],
                       cwd=REPO, capture_output=True, text=True)
    print(f"2. uv export rc={r.returncode}; lines={len(req.read_text().splitlines())}")
    return req


def audit(req: Path) -> None:
    out = OUT / "pip_audit.json"
    r = subprocess.run(["uvx", "pip-audit", "-r", str(req), "--no-deps", "--disable-pip",
                        "--progress-spinner", "off", "-f", "json", "-o", str(out)],
                       capture_output=True, text=True, timeout=280)
    print(f"3. pip-audit rc={r.returncode} (1 = vulnerabilities found)")
    if not out.exists():
        print("   no report written:", r.stderr.strip()[-300:])
        return
    deps = json.loads(out.read_text()).get("dependencies", [])
    print(f"   packages checked: {len(deps)}")
    seen = set()
    for d in deps:
        for v in d.get("vulns", []):
            key = (d["name"], d["version"], v["id"])
            if key in seen:
                continue
            seen.add(key)
            aliases = [a for a in v.get("aliases", []) if a.startswith(("CVE", "GHSA"))]
            print(f"   {d['name']} {d['version']}: {v['id']} {aliases} fix {v.get('fix_versions')}")


def versions() -> None:
    text = (REPO / "uv.lock").read_text()
    print("4. locked versions of security-relevant packages (uv.lock):")
    for name in SECURITY:
        m = re.search(rf'\[\[package\]\]\nname = "{re.escape(name)}"\nversion = "([^"]+)"', text)
        print(f"   {name:<12} {m.group(1) if m else 'not in lock'}")
    for name in ("urllib3", "requests", "aiohttp", "pynacl", "uvloop"):
        if re.search(rf'name = "{name}"', text):
            print(f"   note: {name} is in the lock")
        else:
            print(f"   {name:<12} not in the lock")


if __name__ == "__main__":
    pins()
    req_file = export()
    audit(req_file)
    versions()
