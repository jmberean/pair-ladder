"""Clock offset against an NTP server (Phase 1 gate: clock offset p99 under 5 ms).

Uses macOS/BSD `sntp`, which prints "+0.000818 +/- 0.008100 host addr". The offset is
how far the local clock is behind (+) or ahead (-) of the server, in seconds.
"""

from __future__ import annotations

import re
import subprocess

_LINE = re.compile(r"^([+-]\d+\.\d+)\s+\+/-\s+(\d+\.\d+)\s")


def parse_sntp(out: str) -> tuple[float, float] | None:
    """(offset_ms, error_ms) from sntp output, or None."""
    for line in out.splitlines():
        m = _LINE.match(line.strip())
        if m:
            return float(m.group(1)) * 1000, float(m.group(2)) * 1000
    return None


def ntp_offset(server: str = "time.apple.com", timeout_s: float = 10.0
               ) -> tuple[float, float] | None:
    try:
        r = subprocess.run(["sntp", server], capture_output=True, text=True,
                           timeout=timeout_s, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_sntp(r.stdout + r.stderr)
