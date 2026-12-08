"""Read-only OpenAI-compatible subagent runner targeting local llama-server."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_URL = "http://127.0.0.1:8080/v1"
SKIP_PARTS = frozenset(
    {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "data", "reports"}
)

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files under a workspace directory (skips .git, .venv, data).",
            "parameters": {
                "type": "object",
                "properties": {
                    "dir_path": {
                        "type": "string",
                        "description": "Directory relative to repo root (default '.').",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "Glob pattern (default '*').",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a line range (max 250 lines) from a file inside the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path relative to repo root."},
                    "start_line": {"type": "integer", "description": "1-based start line."},
                    "end_line": {"type": "integer", "description": "1-based inclusive end line."},
                },
                "required": ["path", "start_line", "end_line"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep_text",
            "description": "Search for a literal substring in a workspace file or directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "File or directory path relative to repo root.",
                    },
                    "needle": {"type": "string", "description": "Literal text to search for."},
                },
                "required": ["path", "needle"],
            },
        },
    },
]


def _skipped(parts: tuple[str, ...]) -> bool:
    return any(part in SKIP_PARTS for part in parts)


def _has_symlink(rel: str) -> bool:
    """True if any step of `rel` from the repo root is a symlink (the path as written)."""
    cur = ROOT
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _safe_path(rel: str) -> Path:
    """A path the tools may read: inside the repo root, not through a symlink, and not under a
    skipped directory (data/, .git/ ...). The skip list applies to direct paths too (audit W6-2)."""
    if _has_symlink(rel):
        raise ValueError(f"path goes through a symlink: {rel}")
    p = (ROOT / rel).resolve()
    if ROOT not in p.parents and p != ROOT:
        raise ValueError(f"path escapes workspace: {rel}")
    if _skipped(p.relative_to(ROOT).parts):
        raise ValueError(f"path is in a skipped directory: {rel}")
    return p


def _iter_files(base: Path) -> list[Path]:
    """Regular files under `base`, which _safe_path has already checked. Walks do not follow
    symlinks (files or directories), skip the skip list, and leave out any file whose real path
    is outside the repo root (audit W6-1)."""
    if base.is_file():
        return [base]
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = [d for d in dirnames
                       if d not in SKIP_PARTS and not (here / d).is_symlink()]
        for name in filenames:
            item = here / name
            if item.is_symlink() or not item.is_file():
                continue
            real = item.resolve()
            if ROOT not in real.parents or _skipped(real.relative_to(ROOT).parts):
                continue
            out.append(item)
    return sorted(out)


def _loopback_url(url: str) -> str:
    """The base URL, if it names a loopback host: the subagent talks to a local llama-server
    only (audit W6-2). Raises ValueError otherwise."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"--url must be http or https, got {url!r}")
    host = parts.hostname or ""
    if host != "localhost":
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ValueError(f"--url must name a loopback host (127.0.0.1, ::1 or localhost), "
                             f"got {host!r}")
    return url.rstrip("/")


def _truncate(text: str, limit: int = 12000) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n... [truncated {len(text) - limit} chars]"


def run_tool(name: str, args: dict) -> str:
    """Execute one read-only workspace inspection tool call safely."""
    try:
        if name == "list_files":
            base = _safe_path(str(args.get("dir_path") or "."))
            pattern = str(args.get("pattern") or "*")
            matches = [
                str(p.relative_to(ROOT))
                for p in _iter_files(base)
                if p.match(pattern) or p.name == pattern
            ]
            if len(matches) > 100:
                matches = [*matches[:100], f"... ({len(matches) - 100} more)"]
            return "\n".join(matches) or "(no files matched)"

        if name == "read_file":
            p = _safe_path(str(args["path"]))
            lines = p.read_text(errors="replace").splitlines()
            s = max(1, int(args.get("start_line", 1)))
            e = min(len(lines), int(args.get("end_line", s + 199)), s + 249)
            body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
            header = f"[lines {s}-{e} of {len(lines)}]\n" if lines else "[empty file]"
            return _truncate(header + body)

        if name == "grep_text":
            base = _safe_path(str(args["path"]))
            needle = str(args["needle"])
            hits: list[str] = []
            for p in _iter_files(base):
                rel = p.relative_to(ROOT)
                for idx, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
                    if needle in line:
                        hits.append(f"{rel}:{idx}: {line}")
                        if len(hits) >= 50:
                            hits.append("... (truncated at 50 matches)")
                            return _truncate("\n".join(hits))
            return "\n".join(hits) or "(no matches)"

        return f"unknown tool: {name}"
    except Exception as exc:
        return f"tool error: {exc!r}"


def run_subagent(
    task: str,
    *,
    base_url: str,
    model: str | None,
    max_steps: int,
    max_tokens: int,
    timeout_s: float,
    show_reasoning: bool,
    json_out: bool,
) -> int:
    """Run an OpenAI-compatible multi-step tool loop against llama-server."""
    try:
        with httpx.Client(timeout=timeout_s) as client:
            if model is None:
                models = client.get(f"{base_url}/models").json()
                data = models.get("data") or []
                if not data:
                    print(f"error: no models returned by {base_url}/models", file=sys.stderr)
                    return 2
                model_id = str(data[0]["id"])
            else:
                model_id = model

            if not json_out:
                print(f"Model: {model_id}", flush=True)

            messages: list[dict] = [
                {
                    "role": "system",
                    "content": (
                        "You are a focused read-only subagent inspecting the pair-ladder "
                        "repository. Always inspect files using the tools before making claims; "
                        "cite exact file paths and 1-based line numbers you directly read, and "
                        "check surrounding try/except/finally blocks cleanly."
                    ),
                },
                {"role": "user", "content": task},
            ]

            t_start = time.monotonic()
            for step in range(1, max_steps + 1):
                t0 = time.monotonic()
                resp = client.post(
                    f"{base_url}/chat/completions",
                    json={
                        "model": model_id,
                        "messages": messages,
                        "tools": TOOLS,
                        "max_tokens": max_tokens,
                    },
                )
                resp.raise_for_status()
                payload = resp.json()
                dt = time.monotonic() - t0
                usage = payload.get("usage") or {}
                choice = payload["choices"][0]
                msg = choice["message"]
                finish = choice.get("finish_reason")
                if not json_out:
                    print(
                        f"[step {step}] {dt:.2f}s finish={finish} "
                        f"prompt_tok={usage.get('prompt_tokens')} "
                        f"comp_tok={usage.get('completion_tokens')}",
                        flush=True,
                    )
                messages.append(msg)
                tool_calls = msg.get("tool_calls") or []
                if not tool_calls:
                    elapsed = round(time.monotonic() - t_start, 2)
                    content = msg.get("content") or ""
                    reasoning = msg.get("reasoning_content") or ""
                    if json_out:
                        print(
                            json.dumps(
                                {
                                    "model": model_id,
                                    "steps": step,
                                    "elapsed_s": elapsed,
                                    "finish_reason": finish,
                                    "content": content,
                                    "reasoning_chars": len(reasoning),
                                },
                                indent=2,
                            )
                        )
                    else:
                        if show_reasoning and reasoning:
                            print(f"--- reasoning ({len(reasoning)} chars) ---")
                            print(reasoning)
                        print("--- subagent response ---")
                        print(content)
                        print(f"Total elapsed: {elapsed:.2f}s")
                    return 0

                for tc in tool_calls:
                    fn = tc["function"]["name"]
                    raw_args = tc["function"]["arguments"]
                    try:
                        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        if not isinstance(args, dict):
                            raise ValueError("tool arguments must be a JSON object")
                    except Exception as exc:
                        out = f"argument parse error: {exc!r}"
                        args_desc = str(raw_args)[:120]
                    else:
                        out = run_tool(fn, args)
                        args_desc = repr(args)
                    if not json_out:
                        print(f"  -> {fn}({args_desc})", flush=True)
                    messages.append({"role": "tool", "tool_call_id": tc["id"], "content": out})

            print(f"Stopped after max_steps={max_steps} without final answer.", file=sys.stderr)
            return 1
    except httpx.ConnectError as exc:
        print(
            f"error: could not connect to llama-server at {base_url} ({exc!r}). "
            "Ensure llama-server is running and BypassSandbox is enabled if sandboxed.",
            file=sys.stderr,
        )
        return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", required=True, help="Task prompt (use '-' to read stdin).")
    parser.add_argument("--url", default=DEFAULT_URL,
                        help=f"OpenAI base URL, loopback only ({DEFAULT_URL}).")
    parser.add_argument("--model", default=None, help="Explicit model ID (default: first /models).")
    parser.add_argument("--max-steps", type=int, default=16, help="Max tool/assistant turns.")
    parser.add_argument("--max-tokens", type=int, default=4096, help="Max completion tokens/step.")
    parser.add_argument("--timeout", type=float, default=120.0, help="HTTP timeout in seconds.")
    parser.add_argument("--show-reasoning", action="store_true", help="Print reasoning_content.")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary only.")
    ns = parser.parse_args(argv)
    task = sys.stdin.read().strip() if ns.task == "-" else ns.task
    if not task:
        print("error: empty --task prompt", file=sys.stderr)
        return 2
    try:
        base_url = _loopback_url(ns.url)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return run_subagent(
        task,
        base_url=base_url,
        model=ns.model,
        max_steps=ns.max_steps,
        max_tokens=ns.max_tokens,
        timeout_s=ns.timeout,
        show_reasoning=ns.show_reasoning,
        json_out=ns.json,
    )


if __name__ == "__main__":
    raise SystemExit(main())
