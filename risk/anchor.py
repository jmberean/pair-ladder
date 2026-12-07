"""Persistent day anchor for the loss budget (audit B2).

The guard measures loss from an anchor cash, the balance at the start of the trading day.
If a restart took its anchor from the current balance, a run that lost $9.50 would hand the
next run a fresh $10. This file keeps the day's anchor across restarts. `ensure` writes it
once per day; only an operator's `reset`, which needs a note, changes it.

Fail closed: a file that exists but cannot be read as an anchor raises AnchorError, and the
caller refuses to start. A missing file means there is no anchor yet.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import tempfile
from pathlib import Path
from typing import Any

HISTORY_MAX = 60


class AnchorError(RuntimeError):
    pass


class DayAnchor:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def get(self, day: str) -> float | None:
        """The anchor cash for `day` if the file holds that day, else None."""
        cur = self._load()
        if cur is None or cur["day"] != day:
            return None
        return float(cur["anchor_cash"])

    def ensure(self, day: str, cash: float, *, now: float, run_id: str = "") -> float:
        """The day's anchor: the stored one if the file holds `day` (never overwritten, so a
        restart keeps the first run's anchor), else `cash`, written as the new anchor."""
        _check_inputs(day, cash, now)
        cur = self._load()
        if cur is not None and cur["day"] == day:
            return float(cur["anchor_cash"])
        self._write(day, cash, now, run_id, "", cur)
        return float(cash)

    def reset(self, day: str, cash: float, *, now: float, note: str, run_id: str = "") -> float:
        """An operator re-anchor (after a deposit, say). The note says why and is required.
        The replaced record moves to history."""
        _check_inputs(day, cash, now)
        if not isinstance(note, str) or not note.strip():
            raise ValueError("reset needs a non-empty note saying why the anchor changed")
        cur = self._load()
        self._write(day, cash, now, run_id, note.strip(), cur)
        return float(cash)

    def _load(self) -> dict[str, Any] | None:
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as e:
            raise AnchorError(f"cannot read anchor file {self.path}: {e}") from e
        try:
            data = json.loads(raw)
        except ValueError as e:  # JSONDecodeError and UnicodeDecodeError both
            raise AnchorError(f"anchor file {self.path} is not valid JSON: {e}") from e
        return _validate(data, self.path)

    def _write(self, day: str, cash: float, now: float, run_id: str, note: str,
               cur: dict[str, Any] | None) -> None:
        history: list[dict[str, Any]] = []
        if cur is not None:
            history = list(cur["history"])
            history.append({k: v for k, v in cur.items() if k != "history"})
        record = {
            "day": day,
            "anchor_cash": float(cash),
            "set_at": float(now),
            "run_id": run_id,
            "note": note,
            "history": history[-HISTORY_MAX:],
        }
        text = json.dumps(record, indent=2, sort_keys=True, allow_nan=False) + "\n"
        _atomic_write(self.path, text)


def _check_inputs(day: str, cash: float, now: float) -> None:
    if not isinstance(day, str) or not day:
        raise ValueError("day must be a non-empty string")
    if not _is_cash(cash):
        raise ValueError(f"anchor cash {cash!r} must be a finite non-negative number")
    if not isinstance(now, (int, float)) or isinstance(now, bool) or not math.isfinite(now):
        raise ValueError(f"now {now!r} must be a finite epoch time in seconds")


def _is_cash(x: Any) -> bool:
    return (isinstance(x, (int, float)) and not isinstance(x, bool)
            and math.isfinite(x) and x >= 0)


def _validate(data: Any, path: Path) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise AnchorError(f"anchor file {path} does not hold a JSON object")
    day = data.get("day")
    if not isinstance(day, str) or not day:
        raise AnchorError(f"anchor file {path}: day {day!r} is not a day string")
    if not _is_cash(data.get("anchor_cash")):
        raise AnchorError(f"anchor file {path}: anchor_cash {data.get('anchor_cash')!r} is not "
                          "a finite non-negative number")
    history = data.get("history", [])
    if not isinstance(history, list):
        raise AnchorError(f"anchor file {path}: history is not a list")
    for rec in history:
        if (not isinstance(rec, dict) or not isinstance(rec.get("day"), str)
                or not _is_cash(rec.get("anchor_cash"))):
            raise AnchorError(f"anchor file {path}: a history entry is malformed")
    return {**data, "history": history}


def _atomic_write(path: Path, text: str) -> None:
    """Temp file in the same directory, fsync, then os.replace; the directory is fsynced
    after the rename. A failure leaves the old file in place and no temp file behind."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
        _fsync_dir(path.parent)
    except OSError as e:
        raise AnchorError(f"cannot write anchor file {path}: {e}") from e


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
