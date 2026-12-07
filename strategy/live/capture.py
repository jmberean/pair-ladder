"""Durable capture for live runs (the pilot; docs/pilot_runbook.md).

One run writes append-only JSONL streams under its root (data/live_us/live/): one file per
stream per UTC day, `<stream>_<day>.jsonl` (a stream may sit in a subfolder, e.g. raw/venue).
Each record carries `t` (wall clock) and `run` (the run id). Callers only enqueue: one writer
thread appends, flushes every record, and fsyncs the records marked `sync` (orders, fills,
settlements, kill switches; F_FULLFSYNC on macOS), so the trading path never waits on the disk.
A failed write sets `failed`; every later write raises CaptureError, so the app stops and
cancels everything instead of trading blind. Nothing is dropped silently: `dropped` counts
records lost after a failure and the summary reports it.

Secrets never reach a file. Callers pass sanitized objects (no headers, no key material),
and every line and JSON document is scrubbed against the registered secrets (the access key
ID and the request signatures) before it is written.
"""

from __future__ import annotations

import collections
import fcntl
import json
import os
import platform
import queue
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from venues.pm_us.sanitize import Scrubber

MAX_QUEUE = 200_000
# App event kinds that are high-volume or routine: flushed, not fsynced. Everything else is.
NON_SYNC_KINDS = frozenset(
    {"clock", "clock_probe_failed", "ws", "balance_pending", "blackout", "markout", "tick"}
)


class CaptureError(OSError):
    """A durable write failed. The app stops on it (cancel all); it is never swallowed."""


def _fsync(fd: int) -> None:
    try:
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)  # macOS: also flushes the drive's cache
    except (AttributeError, OSError):
        os.fsync(fd)


def new_run_id(now: float | None = None) -> str:
    t = time.time() if now is None else now
    return datetime.fromtimestamp(t, UTC).strftime("%Y%m%dT%H%M%SZ") + f"-{os.getpid()}"


def day_of(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%d")


class DurableLog:
    """Append-only JSONL streams written by one thread; see the module docstring."""

    def __init__(self, root: str | Path, run_id: str, *, scrubber: Scrubber | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id
        self.scrubber = scrubber or Scrubber()
        self.failed: str | None = None
        self.dropped = 0
        self.records: collections.Counter[str] = collections.Counter()
        self._closed = False
        self._q: queue.Queue = queue.Queue(MAX_QUEUE)
        self._files: dict[tuple[str, str], Any] = {}
        self._thread = threading.Thread(target=self._run, name="durable-log", daemon=True)
        self._thread.start()

    # ---- producer side (trading path: enqueue only) -----------------------------------------
    def __call__(self, kind: str, **data: Any) -> None:
        """The app's event callable (same shape as strategy.mvp_maker.EventLog)."""
        self.write("events", {"kind": kind, **data}, sync=kind not in NON_SYNC_KINDS)

    def write(
        self, stream: str, record: dict, *, sync: bool = False, t: float | None = None
    ) -> None:
        if self.failed is not None:
            raise CaptureError(f"capture failed earlier: {self.failed}")
        if self._closed:
            raise CaptureError("capture is closed")
        now = time.time() if t is None else float(t)
        line = json.dumps(
            {"t": now, "run": self.run_id, **record}, default=str, separators=(",", ":")
        )
        line = self.scrubber.text(line) + "\n"
        try:
            self._q.put_nowait((stream, day_of(now), line, sync))
        except queue.Full:
            self.failed = "capture queue full: the disk is not keeping up"
            raise CaptureError(self.failed) from None
        self.records[stream] += 1

    # ---- writer thread ------------------------------------------------------------------------
    def _run(self) -> None:
        while True:
            item = self._q.get()
            try:
                if item is None:
                    return
                if self.failed is None:
                    stream, day, line, sync = item
                    self._append(stream, day, line, sync)
                else:
                    self.dropped += 1
            except Exception as e:  # OSError and anything unexpected: the run must stop
                self.failed = f"{type(e).__name__}: {e}"
                self.dropped += 1
                print(
                    f"capture: write failed ({self.failed}); the run will stop",
                    file=sys.stderr,
                    flush=True,
                )
            finally:
                self._q.task_done()

    def _append(self, stream: str, day: str, line: str, sync: bool) -> None:
        key = (stream, day)
        f = self._files.get(key)
        if f is None:
            for old in [k for k in self._files if k[1] != day]:
                self._files.pop(old).close()
            path = self.root / f"{stream}_{day}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            f = self._files[key] = open(path, "a", encoding="utf-8")  # noqa: SIM115
        f.write(line)
        f.flush()
        if sync:
            _fsync(f.fileno())

    # ---- control ------------------------------------------------------------------------------
    def flush(self) -> None:
        """Block until every enqueued record is on disk (or the capture has failed)."""
        self._q.join()

    def write_json(self, name: str, obj: Any) -> Path:
        """An atomic JSON document (manifest, summary): temp file, fsync, rename. Raises OSError."""
        path = self.root / name
        tmp = path.with_name(path.name + ".tmp")
        data = self.scrubber.text(json.dumps(obj, default=str, indent=2, sort_keys=True)) + "\n"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            _fsync(f.fileno())
        os.replace(tmp, path)
        dfd = os.open(self.root, os.O_RDONLY)
        try:
            _fsync(dfd)
        finally:
            os.close(dfd)
        return path

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._q.put(None)
        self._thread.join(timeout=60)
        for f in self._files.values():
            f.close()
        self._files.clear()


# ---- manifest pieces -------------------------------------------------------------------------
def run_identity(repo: str | Path) -> dict:
    """Code version and environment for the manifest. Unknown pieces are None, not guessed."""

    def git(*args: str) -> str | None:
        try:
            r = subprocess.run(
                ["git", "-C", str(repo), *args],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout if r.returncode == 0 else None

    head = (git("rev-parse", "HEAD") or "").strip() or None
    status = git("status", "--porcelain")
    lines = [ln for ln in (status or "").splitlines() if ln.strip()]
    tracked = [ln for ln in lines if not ln.startswith("??")]
    pkgs: dict[str, str | None] = {}
    for name in ("httpx", "websockets", "cryptography", "polars", "numpy"):
        try:
            pkgs[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            pkgs[name] = None
    return {
        "git_commit": head,
        "git_dirty": None if status is None else bool(tracked),
        "tracked_changes": None if status is None else len(tracked),
        "untracked_files": None if status is None else len(lines) - len(tracked),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "packages": pkgs,
    }
