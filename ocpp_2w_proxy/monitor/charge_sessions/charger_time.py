"""OCPP timestamps to UTC epochs, and epochs back out as UTC or local labels."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class ChargerTime:
    at: float
    zone_assumed: bool


def parse_charger_time(value: object) -> ChargerTime | None:
    """The charger's timestamp as a UTC epoch; a value without a zone is read as UTC and flagged."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    zone_assumed = parsed.tzinfo is None
    if zone_assumed:
        # Never .timestamp() a naive datetime: that would use the host's zone.
        parsed = parsed.replace(tzinfo=UTC)
    try:
        at = parsed.timestamp()
    except OverflowError, OSError, ValueError:
        return None
    return ChargerTime(at, zone_assumed) if math.isfinite(at) else None


def iso_utc(epoch: float) -> str:
    timespec = "seconds" if float(epoch).is_integer() else "milliseconds"
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec=timespec).replace("+00:00", "Z")


def local_label(epoch: float, tz: ZoneInfo) -> tuple[str, str]:
    """``(local day, local ISO time with offset)`` of an instant."""
    local = datetime.fromtimestamp(epoch, tz)
    return local.date().isoformat(), local.isoformat(timespec="seconds")
