"""Injectable UTC clock and IANA timezone date utilities for nationwide DOS boundaries (D-03)."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Protocol
from zoneinfo import ZoneInfo, available_timezones

# Cache available IANA timezone identifiers once at import time for O(1) validation.
_AVAILABLE_TIMEZONES: frozenset[str] = frozenset(available_timezones())


class Clock(Protocol):
    """Abstract UTC clock allowing deterministic date/timezone testing."""

    def now_utc(self) -> datetime: ...


class SystemClock:
    """Production clock returning the current wall-clock UTC timestamp."""

    def now_utc(self) -> datetime:
        return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class FixedClock:
    """Deterministic clock pinned to a single timezone-aware timestamp for tests."""

    current_time: datetime

    def __post_init__(self) -> None:
        if self.current_time.tzinfo is None or self.current_time.utcoffset() is None:
            raise ValueError("FixedClock requires a timezone-aware datetime.")

    def now_utc(self) -> datetime:
        return self.current_time.astimezone(UTC)


def is_valid_iana_timezone(tz_name: str) -> bool:
    """Return True iff tz_name is a recognized IANA timezone identifier."""
    return bool(tz_name) and tz_name in _AVAILABLE_TIMEZONES


def resolve_timezone(
    practice_timezone: str,
    service_timezone: str | None = None,
) -> ZoneInfo:
    """Resolve the effective IANA timezone (service override if given, else practice default).

    Raises ValueError if the resolved timezone is not a valid IANA identifier.
    """
    candidate = service_timezone if service_timezone is not None else practice_timezone
    if not is_valid_iana_timezone(candidate):
        raise ValueError(f"Unknown or invalid IANA timezone: {candidate!r}")
    return ZoneInfo(candidate)


def local_today(clock: Clock, tz: ZoneInfo) -> date:
    """Compute the current calendar date in the target IANA timezone."""
    return clock.now_utc().astimezone(tz).date()


def add_one_calendar_year(d: date) -> date:
    """Add exactly one calendar year, clamping Feb 29 to Feb 28 in non-leap years."""
    try:
        return d.replace(year=d.year + 1)
    except ValueError:
        return date(d.year + 1, 2, 28)
