"""The query string of the charge-session routes parsed into query dataclasses; anything malformed is a 400.

An empty value means the parameter is not set. ``tz`` is read first because it fixes how a naive ``since`` or
``until`` is understood. ``since`` and ``until`` are ISO date-times with at least the hour; a bare date or an epoch
is refused, so a client always says which instant it means.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping
from datetime import datetime
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ...minihttp import HttpError
from ..exchange_filters import INTEGER, SQLITE_INTEGER_RANGE
from .charge_session_query import (
    DEFAULT_TZ,
    DETAIL_RENDERERS,
    LIST_RENDERERS,
    ChargeSessionDetailQuery,
    ChargeSessionQuery,
)
from .session_locator import SessionFilter
from .session_window import Window

MAX_LIMIT = 200
STATUSES = frozenset({"running", "stopped"})
CSV_STYLES = frozenset({"rfc", "eu"})
FLAGS = {"1": True, "0": False}
DATE_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}")  # an extended ISO date and at least the hour
FILTER_FIELDS = ("charger", "connector", "since", "until", "before", "limit")


def parse_charge_session_query(params: Mapping[str, str]) -> ChargeSessionQuery:
    zone = _zone(params)
    parsers = {
        **_LIST_PARSERS,
        "format": _choice(LIST_RENDERERS),
        "since": partial(_instant, zone=zone),
        "until": partial(_instant, zone=zone),
    }
    fields = _parse(params, parsers)
    selection = SessionFilter(**{name: fields.pop(name) for name in FILTER_FIELDS if name in fields})
    _check_order(selection.since, selection.until)
    fields["quarters"] = fields.get("quarters", False) or fields.get("format") == "csv"
    return ChargeSessionQuery(filter=selection, tz=zone, **fields)


def parse_charge_session_detail_query(params: Mapping[str, str]) -> ChargeSessionDetailQuery:
    zone = _zone(params)
    parsers = {
        **_DETAIL_PARSERS,
        "format": _choice(DETAIL_RENDERERS),
        "since": partial(_instant, zone=zone),
        "until": partial(_instant, zone=zone),
    }
    fields = _parse(params, parsers)
    window = Window(fields.pop("since", None), fields.pop("until", None))
    _check_order(window.since, window.until)
    return ChargeSessionDetailQuery(tz=zone, window=window, **fields)


def _check_order(since: float | None, until: float | None) -> None:
    if since is not None and until is not None and since >= until:
        raise _bad("since must be before until")


def _parse(params: Mapping[str, str], parsers: Mapping[str, Callable[[str, str], Any]]) -> dict[str, Any]:
    unknown = params.keys() - parsers.keys() - {"tz"}
    if unknown:
        raise _bad(f"unknown query parameter {min(unknown)!r}")
    return {name: parsers[name](name, value) for name, value in params.items() if value and name != "tz"}


def _zone(params: Mapping[str, str]) -> ZoneInfo:
    name = params.get("tz") or DEFAULT_TZ
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError, ValueError, OSError:
        raise _bad("tz must be an IANA time zone") from None


def _text(name: str, value: str) -> str:
    return value


def _choice(options: Collection[str]) -> Callable[[str, str], str]:
    def parse(name: str, value: str) -> str:
        if value not in options:
            raise _bad(f"{name} must be one of {', '.join(sorted(options))}")
        return value

    return parse


def _flag(name: str, value: str) -> bool:
    if value not in FLAGS:
        raise _bad(f"{name} must be 1 or 0")
    return FLAGS[value]


def _integer(name: str, value: str) -> int:
    if not INTEGER.fullmatch(value) or int(value) not in SQLITE_INTEGER_RANGE:
        raise _bad(f"{name} must be an integer")
    return int(value)


def _at_least_one(name: str, value: str) -> int:
    number = _integer(name, value)
    if number < 1:
        raise _bad(f"{name} must be at least 1")
    return number


def _limit(name: str, value: str) -> int:
    return min(_at_least_one(name, value), MAX_LIMIT)


def _instant(name: str, value: str, *, zone: ZoneInfo) -> float:
    """Epoch seconds from an ISO date-time with at least the hour; a naive one is local time in ``zone``."""
    problem = f"{name} must be an ISO date and time with at least the hour, such as 2026-12-17T10:00"
    if not DATE_TIME.match(value):
        raise _bad(problem)
    try:
        return _local_instant(value, zone)
    except ValueError, OverflowError:
        raise _bad(problem) from None


def _local_instant(value: str, zone: ZoneInfo) -> float:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)  # a zone rather than a fixed offset, so DST is honoured
    return moment.timestamp()


def _bad(message: str) -> HttpError:
    return HttpError(400, "bad_request", message)


_DETAIL_PARSERS: Mapping[str, Callable[[str, str], Any]] = {
    "csv_style": _choice(CSV_STYLES),
}
_LIST_PARSERS: Mapping[str, Callable[[str, str], Any]] = {
    **_DETAIL_PARSERS,
    "charger": _text,
    "connector": _at_least_one,
    "status": _choice(STATUSES),
    "quarters": _flag,
    "limit": _limit,
    "before": _text,  # a malformed cursor surfaces as InvalidCursor when the query runs
}
