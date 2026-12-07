"""Secret handling for every venue and capture write (no headers, no key material on disk).

`redact` blanks values under secret-looking keys; `Scrubber` removes registered secret values
(the access key ID, the request signatures) from any text. Used by the venue client before it
hands a record to its I/O log, and by the durable capture before it writes a line.
"""

from __future__ import annotations

import collections
import copy
import re
import threading
from typing import Any

# Config and record keys whose values are never written (secrets and the Keychain layout).
SECRET_KEY = re.compile(
    r"(?i)(token_?(id|value|secret)|secret|password|passwd|credential|signature|authoriz"
    r"|access[_-]?key|key[_-]?id|api[_-]?key|keychain)"
)
REDACTED = "[redacted]"


class Scrubber:
    """Removes registered secret values from any text before it is written."""

    def __init__(self, max_signatures: int = 256) -> None:
        self._values: set[str] = set()
        self._sigs: collections.deque[str] = collections.deque(maxlen=max_signatures)
        self._lock = threading.Lock()

    def add(self, value: object) -> None:
        s = str(value or "").strip()
        if len(s) >= 6:
            with self._lock:
                self._values.add(s)

    def add_signature(self, value: object) -> None:
        """A request signature: kept for the last `max_signatures` requests."""
        s = str(value or "").strip()
        if len(s) < 16:
            return
        with self._lock:
            if s in self._values:
                return
            if len(self._sigs) == self._sigs.maxlen:
                self._values.discard(self._sigs[0])
            self._sigs.append(s)
            self._values.add(s)

    def text(self, s: str) -> str:
        with self._lock:
            vals = sorted(self._values, key=len, reverse=True)
        for v in vals:
            if v in s:
                s = s.replace(v, REDACTED)
        return s


def redact(obj: Any) -> Any:
    """A copy with every value under a secret-looking key replaced."""
    if isinstance(obj, dict):
        return {k: (REDACTED if SECRET_KEY.search(str(k)) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [redact(v) for v in obj]
    return obj


def redact_config(cfg: dict) -> dict:
    """The effective config for the manifest: no Keychain layout, no credentials."""
    return redact(copy.deepcopy(cfg))
