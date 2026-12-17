"""The reader-thread entry points for charge sessions: SQL inside the read transaction, the rest after it."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from sqlite3 import Connection
from zoneinfo import ZoneInfo

from .. import queries
from . import csv_export, json_view, session_locator
from .rendered import Rendered
from .session_assembly import ChargeSession, assemble
from .session_locator import Anchor, RawSession, SessionFilter, find_anchor, find_anchors, load_sessions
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
        raws = _load(conn, anchors, with_readings=query.quarters, now=now, window=query.window)
    assembled = (assemble(raw, with_quarters=query.quarters, now=now, window=query.window) for raw in raws)
    inside = [s for s in assembled if s is not None and _reaches_into(s, query.window, now)]
    sessions = _with_status(inside, query.status)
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
    return None if session is None else DETAIL_RENDERERS[query.format](session, query)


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
