"""Calendar blackouts (plan 7.6 and 7.7): venue maintenance, scheduled releases, missing windows.

Pure functions of the clock; New York wall time comes from zoneinfo.

- Maintenance: Thursday 06:00 to 08:00 America/New_York. The venue cancels every order then,
  so quoting stops `maintenance_lead_s` (10 min) before the start and resumes at the end.
- Macro: a configured list of release datetimes (8:30 ET CPI and NFP, 2:00 PM ET FOMC).
  Quoting stops `macro_blackout_s` either side of each one.
- Next window: a window whose successor is not listed `next_window_lead_s` before it ends
  is paused until the successor is found. Windows that would overlap scheduled maintenance
  are not listed, so a missing next window is the signal.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo


def parse_hhmm(s: str) -> time:
    try:
        return datetime.strptime(s, "%H:%M").time()
    except (TypeError, ValueError) as e:
        raise ValueError(f"expected HH:MM, got {s!r}") from e


def macro_epochs(events, tz: ZoneInfo) -> tuple[tuple[float, str], ...]:
    """(epoch seconds, label) per configured ISO datetime; naive ones are read in `tz`."""
    out = []
    for s in events:
        try:
            t = datetime.fromisoformat(str(s))
        except ValueError as e:
            raise ValueError(f"macro event {s!r}: expected an ISO datetime") from e
        if t.tzinfo is None:
            t = t.replace(tzinfo=tz)
        out.append((t.timestamp(), str(s)))
    return tuple(sorted(out))


@dataclass(frozen=True)
class Schedule:
    tz: ZoneInfo
    weekday: int                   # Monday = 0; Thursday = 3
    start: time
    end: time
    maintenance_lead_s: float
    macro: tuple[tuple[float, str], ...]
    macro_blackout_s: float
    next_window_lead_s: float

    @classmethod
    def from_params(cls, p) -> Schedule:
        """Build from anything with the `calendar_*`, `maintenance_*`, `macro_*` fields
        (LiveParams). Raises ValueError on a bad zone, time or event."""
        try:
            tz = ZoneInfo(p.calendar_tz)
        except (KeyError, ValueError) as e:       # ZoneInfoNotFoundError is a KeyError
            raise ValueError(f"unknown calendar_tz {p.calendar_tz!r}") from e
        if not 0 <= int(p.maintenance_weekday) <= 6:
            raise ValueError(f"maintenance_weekday must be 0..6, got {p.maintenance_weekday}")
        start, end = parse_hhmm(p.maintenance_start), parse_hhmm(p.maintenance_end)
        if end <= start:
            raise ValueError("maintenance_end must be after maintenance_start")
        if p.maintenance_lead_s < 0 or p.macro_blackout_s < 0 or p.next_window_lead_s < 0:
            raise ValueError("calendar leads and blackouts must be >= 0")
        return cls(tz, int(p.maintenance_weekday), start, end, float(p.maintenance_lead_s),
                   macro_epochs(p.macro_events, tz), float(p.macro_blackout_s),
                   float(p.next_window_lead_s))

    def maintenance(self, now: float) -> str | None:
        local = datetime.fromtimestamp(now, self.tz)
        for k in (-1, 0, 1):
            d = (local + timedelta(days=k)).date()
            if d.weekday() != self.weekday:
                continue
            s = datetime.combine(d, self.start, tzinfo=self.tz).timestamp()
            e = datetime.combine(d, self.end, tzinfo=self.tz).timestamp()
            if s - self.maintenance_lead_s <= now < e:
                return (f"venue maintenance {d:%a %d %b} {self.start:%H:%M}-"
                        f"{self.end:%H:%M} {self.tz.key}")
        return None

    def macro_release(self, now: float) -> str | None:
        for t, label in self.macro:
            if t - self.macro_blackout_s <= now <= t + self.macro_blackout_s:
                return f"macro release {label}"
        return None

    def next_window(self, now: float, window_end: float, next_start: float | None) -> str | None:
        """Reason to pause, or None. Applies from `next_window_lead_s` before the window ends."""
        if now < window_end - self.next_window_lead_s:
            return None
        if next_start is not None and abs(next_start - window_end) < 1e-6:
            return None
        return (f"next window not listed, {max(window_end - now, 0.0):.0f} s "
                "before this one ends")
