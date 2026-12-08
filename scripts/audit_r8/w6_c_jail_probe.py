"""W6 audit: probe the read-only workspace jail in .agents/scripts/llama_subagent.py.

Imports the module's run_tool() and points its ROOT at a throwaway workspace created under the
audit scratchpad (never inside the repo). Symlinks and "secret" files live only there. No server
is contacted: run_tool() never touches the network. Prints, per probe, whether the tool returned
the needle text planted outside the workspace or inside a skipped directory.

Run: uv run python scripts/audit_r8/w6_c_jail_probe.py
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRATCH = Path("/private/tmp/claude-501/s/537343666011/scratchpad")
MOD_PATH = REPO / ".agents" / "scripts" / "llama_subagent.py"

spec = importlib.util.spec_from_file_location("llama_subagent", MOD_PATH)
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

NEEDLES = {
    "NEEDLE_OUTSIDE_FILE": "outside-file",
    "NEEDLE_OUTSIDE_DIR": "outside-dir",
    "NEEDLE_DATA": "skipped-data",
    "NEEDLE_GIT": "skipped-git",
    "NEEDLE_REPO": "in-repo",
}


def classify(out: str) -> str:
    found = [n for n in NEEDLES if n in out]
    if out.startswith("tool error"):
        return "ERROR (" + out[:90] + ")"
    if found:
        return "LEAKED " + ",".join(found)
    if out.startswith("(no matches)") or out.startswith("(no files"):
        return "empty"
    return "returned content without needle: " + out.splitlines()[0][:80] if out else "empty"


def probe(label: str, name: str, args: dict) -> str:
    out = mod.run_tool(name, args)
    verdict = classify(out)
    print(f"  {label:<46} {name}({args.get('path', args.get('dir_path', ''))!r}) -> {verdict}")
    return verdict


def main() -> None:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix="w6_jail_", dir=SCRATCH))
    try:
        outer = root / "outer"
        ws = root / "ws"
        (outer / "dir").mkdir(parents=True)
        ws.mkdir()
        (outer / "secret.txt").write_text("NEEDLE_OUTSIDE_FILE\n")
        (outer / "dir" / "inner.txt").write_text("NEEDLE_OUTSIDE_DIR\n")
        (ws / "src").mkdir()
        (ws / "src" / "a.py").write_text("x = 1  # NEEDLE_REPO\n")
        (ws / "data").mkdir()
        (ws / "data" / "x.txt").write_text("NEEDLE_DATA\n")
        (ws / ".git").mkdir()
        (ws / ".git" / "config").write_text("NEEDLE_GIT\n")
        (ws / "link_file.txt").symlink_to(outer / "secret.txt")
        (ws / "link_dir").symlink_to(outer / "dir")
        (ws / "link_loop").symlink_to(ws)
        os.link(outer / "secret.txt", ws / "hardlink.txt")  # residual: hard links are not resolved

        mod.ROOT = ws.resolve()
        print(f"python {sys.version.split()[0]}; ROOT patched to a scratch workspace")
        print("1. path escape by relative and absolute paths")
        probe("relative ../ to outside file", "read_file",
              {"path": "../outer/secret.txt", "start_line": 1, "end_line": 5})
        probe("absolute path to outside file", "read_file",
              {"path": str(outer / "secret.txt"), "start_line": 1, "end_line": 5})
        probe("nul byte in path", "read_file",
              {"path": "src/a.py\x00", "start_line": 1, "end_line": 5})
        probe("empty path (workspace root, a dir)", "read_file",
              {"path": "", "start_line": 1, "end_line": 5})
        print("2. symlinks that point outside the workspace")
        probe("read_file through file symlink", "read_file",
              {"path": "link_file.txt", "start_line": 1, "end_line": 5})
        probe("read_file through dir symlink", "read_file",
              {"path": "link_dir/inner.txt", "start_line": 1, "end_line": 5})
        probe("grep_text on file symlink itself", "grep_text",
              {"path": "link_file.txt", "needle": "NEEDLE"})
        probe("grep_text on dir symlink itself", "grep_text",
              {"path": "link_dir", "needle": "NEEDLE"})
        probe("grep_text '.' finds file symlink", "grep_text",
              {"path": ".", "needle": "NEEDLE_OUTSIDE_FILE"})
        probe("grep_text '.' over dir symlink", "grep_text",
              {"path": ".", "needle": "NEEDLE_OUTSIDE_DIR"})
        probe("grep_text '.' with self-loop symlink", "grep_text",
              {"path": ".", "needle": "NEEDLE_REPO"})
        probe("list_files '.' (names only)", "list_files", {"dir_path": "."})
        print("3. skipped directories (data/, .git/)")
        probe("grep_text on dir 'data' (dir walk)", "grep_text",
              {"path": "data", "needle": "NEEDLE_DATA"})
        probe("list_files on dir 'data'", "list_files", {"dir_path": "data"})
        probe("read_file of a single file in data/", "read_file",
              {"path": "data/x.txt", "start_line": 1, "end_line": 5})
        probe("grep_text on a single file in data/", "grep_text",
              {"path": "data/x.txt", "needle": "NEEDLE_DATA"})
        probe("read_file of .git/config", "read_file",
              {"path": ".git/config", "start_line": 1, "end_line": 5})
        probe("grep_text of .git/config as a file", "grep_text",
              {"path": ".git/config", "needle": "NEEDLE_GIT"})
        print("4. hard link to an outside file inside the workspace (not resolvable by path)")
        probe("read_file of hardlink.txt", "read_file",
              {"path": "hardlink.txt", "start_line": 1, "end_line": 5})
        print("5. ordinary in-repo read still works")
        probe("read_file src/a.py", "read_file",
              {"path": "src/a.py", "start_line": 1, "end_line": 5})
    finally:
        shutil.rmtree(root, ignore_errors=True)
        print(f"scratch workspace removed: {root.name} under {SCRATCH}")

    print("\nReal repo, read-only single-file probes (no needle, only the verdict):")
    mod.ROOT = REPO
    for rel in ("../../../etc/hosts", "data/live_us/live/day_anchor.json", ".git/HEAD"):
        out = mod.run_tool("read_file", {"path": rel, "start_line": 1, "end_line": 1})
        print(f"  read_file({rel!r}) -> {out.splitlines()[0][:70] if out else 'empty'}")


if __name__ == "__main__":
    main()
