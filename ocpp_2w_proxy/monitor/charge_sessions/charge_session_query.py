"""The reader-thread entry points for charge sessions: SQL inside the read transaction, the rest after it."""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from sqlite3 import Connection
from zoneinfo import ZoneInfo

from .. import queries
from . import csv_export, json_view, session_locator
from .rendered import Rendered
from .session_assembly import ChargeSession, assemble, charger_started_at
from .session_locator import (
    Anchor,
    RawSession,
    SessionFilter,
    find_anchor,
    find_anchors,
    find_late_starts,
    load_sessions,
)
from .session_window import UNBOUNDED, Window

DEFAULT_TZ = "Europe/Brussels"


def default_zone() -> ZoneInfo:
    return ZoneInfo(DEFAULT_TZ)


@dataclass(frozen=True, slots=True)
class ChargeSessionQuery:
    filter: SessionFilter = SessionFilter()
    status: str | None = None
    quarters: bool = False
    format: str = "json"
    csv_style: str = "rfc"
    tz: ZoneInfo = field(default_factory=default_zone)

    @property
    def window(self) -> Window:
        return Window(self.filter.since, self.filter.until)


@dataclass(frozen=True, slots=True)
class ChargeSessionDetailQuery:
    format: str = "json"
    csv_style: str = "rfc"
    tz: ZoneInfo = field(default_factory=default_zone)
    window: Window = UNBOUNDED


_STATUS: dict[str | None, Callable[[ChargeSession], bool]] = {
    None: lambda s: True,
    "running": lambda s: s.in_progress,
    "stopped": lambda s: not s.in_progress,
}
LIST_RENDERERS = {"json": json_view.render_list, "csv": csv_export.render_list}
DETAIL_RENDERERS = {"json": json_view.render_detail, "csv": csv_export.render_detail}


def list_charge_sessions(
    conn: Connection, query: ChargeSessionQuery, *, now: float, clock: Callable[[], float] = time.thread_time
) -> Rendered:
    with queries.read_transaction(conn, clock):
        anchors, next_cursor = find_anchors(conn, query.filter)
        raws = _load(
            conn,
            [*_late_starts(conn, query.filter), *anchors],
            with_readings=query.quarters,
            now=now,
            window=query.window,
        )
    assembled = (assemble(raw, with_quarters=query.quarters, now=now, window=query.window) for raw in raws)
    inside = [s for s in assembled if s is not None and s.energy_wh != 0 and _reaches_into(s, query.window, now)]
    sessions = [_charged_quarters(s) for s in _with_status(inside, query.status)]
    return LIST_RENDERERS[query.format](sessions, next_cursor, query)


def charge_session_detail(
    conn: Connection,
    session_id: int,
    query: ChargeSessionDetailQuery,
    *,
    now: float,
    clock: Callable[[], float] = time.thread_time,
) -> Rendered | None:
    with queries.read_transaction(conn, clock):
        anchor = find_anchor(conn, session_id)
        if anchor is None:
            return None
        (raw,) = _load(conn, [anchor], with_readings=True, now=now, window=query.window)
    session = assemble(raw, with_quarters=True, now=now, window=query.window)
    return None if session is None else DETAIL_RENDERERS[query.format](_charged_quarters(session), query)


def _late_starts(conn: Connection, filter: SessionFilter) -> list[Anchor]:
    """On the first page, the starts received after ``until`` that the charger made before it: it was offline and
    queued them. Received later than the whole page, they come first.

    Their Start payloads are decoded inside the read transaction, one small payload each, to keep the others out
    of the page before their readings are read.
    """
    if filter.until is None or filter.before is not None:
        return []
    return [
        anchor
        for anchor, start in find_late_starts(conn, filter, filter.until)
        if charger_started_at(start) < filter.until
    ]


def _reaches_into(session: ChargeSession, window: Window, now: float) -> bool:
    """False for a session started before ``since`` that was over by then: it was found only as a candidate."""
    if window.since is None or session.started_at >= window.since:
        return True
    if session.stopped_at is not None:
        end = session.stopped_at
    elif session.in_progress:
        end = now
    else:  # its Stop is missing: it ran at least until its last reading
        end = session.covered_to if session.covered_to is not None else session.started_at
    return end > window.since


def _charged_quarters(session: ChargeSession) -> ChargeSession:
    """The session without its quarters that used no energy; its totals still count the whole allocation."""
    if session.quarters is None:
        return session
    return dataclasses.replace(session, quarters=tuple(q for q in session.quarters if q.energy_wh != 0))


def _with_status(sessions: Sequence[ChargeSession], status: str | None) -> list[ChargeSession]:
    return [s for s in sessions if _STATUS[status](s)]


def _load(
    conn: Connection, anchors: Sequence[Anchor], *, with_readings: bool, now: float, window: Window
) -> list[RawSession]:
    # Read at call time, not as load_sessions' default argument, so one limit governs every request.
    return load_sessions(
        conn,
        anchors,
        with_readings=with_readings,
        now=now,
        max_meter_frames=session_locator.MAX_METER_FRAMES,
        window=window,
    )
