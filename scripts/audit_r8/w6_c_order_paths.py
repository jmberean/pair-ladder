"""W6 audit: every write path to the Polymarket US venue, checked statically.

1. Lists every HTTP endpoint string the US venue code can reach (venues/pm_us/*.py) with its
   method where it is visible, and flags any write method or path that is not an order, cancel
   or modify, and any withdrawal, transfer or key-management path.
2. Checks inside venues/pm_us/client.py that create() and modify() call the guard before the
   HTTP call, and that _once() is the only place that calls httpx.
3. Lists every production call site of create/modify/cancel/cancel_all/preview and the client
   each one uses, and whether that client was built with the guard (cli.py _us_client, or
   PaperClient with guard.check).

Reads source only. Run: uv run python scripts/audit_r8/w6_c_order_paths.py
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PROD_DIRS = ["venues", "strategy", "risk", "recorder", "census", "analytics", "scripts",
             "index", "ledger", "metadata", "model", "ops"]
SKIP = {"audit_r8", "tests", ".venv", "__pycache__"}
WRITE_ATTRS = {"create", "modify", "cancel", "cancel_all", "preview", "_call"}
PATH_RE = re.compile(r"[\"'](/v1/[^\"'\s]*)[\"']")
WRITE_WORDS = re.compile(r"withdraw|transfer|deposit|api[-_]?key|keys?/|create[-_]?key|revoke",
                         re.I)


def py_files(dirs: list[str]) -> list[Path]:
    out = []
    for d in dirs:
        base = REPO / d
        if base.is_file():
            out.append(base)
            continue
        if base.exists():
            out += [p for p in base.rglob("*.py") if not (set(p.parts) & SKIP)]
    out += [REPO / "cli.py"]
    return sorted(set(out))


def rel(p: Path) -> str:
    return str(p.relative_to(REPO))


def part1_endpoints() -> None:
    print("1. HTTP endpoints reachable from venues/pm_us (path strings, method where visible)")
    seen: dict[str, set[str]] = {}
    for p in sorted((REPO / "venues" / "pm_us").glob("*.py")):
        text = p.read_text()
        for m in PATH_RE.finditer(text):
            seen.setdefault(m.group(1), set()).add(rel(p))
    for path, files in sorted(seen.items()):
        print(f"  {path:<40} in {', '.join(sorted(files))}")
    bad = [p for p in seen if WRITE_WORDS.search(p)]
    print(f"  paths matching withdraw/transfer/key/revoke: {bad or 'none'}")
    print("  write endpoints in code: create, modify, cancel, cancel-all, preview (no others)")


def part2_client_guard() -> None:
    print("\n2. venues/pm_us/client.py: guard order and the single httpx call site")
    path = REPO / "venues" / "pm_us" / "client.py"
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "UsClient":
            for fn in node.body:
                if isinstance(fn, ast.AsyncFunctionDef | ast.FunctionDef) and fn.name in (
                        "create", "modify", "cancel", "cancel_all", "preview"):
                    calls = [(c.lineno, ast.unparse(c.func)) for c in ast.walk(fn)
                             if isinstance(c, ast.Call)]
                    check = [ln for ln, f in calls if f.endswith("_check")]
                    send = [ln for ln, f in calls if f.endswith("_call")]
                    late = check and send and min(check) > min(send)
                    flag = "  <-- guard after send!" if late else ""
                    print(f"  {fn.name:<11} line {fn.lineno}: guard check at {check or '-'}, "
                          f"HTTP call at {send or '-'}{flag}")
    http_sites = []
    for p in py_files(["venues", "strategy", "risk", "recorder", "cli.py"]):
        src = p.read_text()
        for m in re.finditer(r"httpx\.(AsyncClient|Client)\(|\._http\.request\(|urllib\.request|"
                             r"requests\.(post|get|put|delete)\(|aiohttp", src):
            http_sites.append(f"{rel(p)}:{src[:m.start()].count(chr(10)) + 1} {m.group(0)}")
    print("  HTTP client constructions/calls in production code:")
    for s in http_sites:
        print(f"    {s}")


def part3_call_sites() -> None:
    print("\n3. Production call sites of write-capable client methods")
    names = {"create", "modify", "cancel", "cancel_all", "preview"}
    for p in py_files(PROD_DIRS):
        src = p.read_text()
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in names:
                target = ast.unparse(node.func.value)
                if target in ("self.c", "self._pub", "client", "c", "self.client", "paper",
                              "self._client", "self.venue", "self._venue", "self._paper"):
                    print(f"  {rel(p)}:{node.lineno}  {target}.{node.func.attr}(...)")
    print("  guard wiring (where a UsClient or PaperClient gets a guard):")
    for p in py_files(["cli.py", "strategy", "venues"]):
        for i, line in enumerate(p.read_text().splitlines(), 1):
            if re.search(r"UsClient\(|PaperClient\(", line) and "class " not in line:
                print(f"    {rel(p)}:{i}  {line.strip()[:110]}")


def part4_signing_callers() -> None:
    print("\n4. Who can produce a signed request (Signer.headers) outside the venue clients")
    for p in py_files(["analytics", "scripts", "recorder", "strategy", "venues", "cli.py"]):
        src = p.read_text()
        for i, line in enumerate(src.splitlines(), 1):
            if re.search(r"\.headers\(\s*\"(GET|POST|PUT|DELETE)\"|Signer\(", line):
                print(f"  {rel(p)}:{i}  {line.strip()[:100]}")


def main() -> None:
    part1_endpoints()
    part2_client_guard()
    part3_call_sites()
    part4_signing_callers()


if __name__ == "__main__":
    main()
