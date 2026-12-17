"""All the SQL behind charge sessions: finds the StartTransaction anchors and loads each session's raw rows.

Every function runs inside ``queries.read_transaction`` and opens no transaction of its own. It only runs SQL and
returns undecoded rows (payloads are still ``payload_blob`` bytes); decoding happens after the transaction, outside
the read time limit.

A session is found only through its StartTransaction. A Start without a transaction id (withheld, or never
answered) is not a session. The Stop and the MeterValues are matched on charger, transaction id and receive-time
window, because chargers and primaries reuse transaction ids.

``since`` selects the sessions that may still run at ``since``: those started from then on, plus the last one
started before it on each connector (within ``MAX_SESSION_SECONDS``). ``until`` selects on receive time too, so
``find_late_starts`` offers the starts received after it, which a charger that was offline may have made before it.
For a session reaching outside the period, only the MeterValues received in the period are loaded, plus the nearest
one on each side to interpolate from.
A session without a Stop that is listed without readings loads only its first and last MeterValues: enough for its
energy so far, however long the car stays plugged in.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import groupby
from typing import Any

from ..queries import ReadTooLarge, format_cursor, parse_cursor
from .session_window import RECEIVE_SLACK_SECONDS, UNBOUNDED, Window

MAX_SESSION_SECONDS = 31 * 86400
MAX_METER_FRAMES = 5_000

_EXCHANGE_COLUMNS = "id, exchange_id, charger_id, started_at, transaction_id, connector_id, id_tag, incomplete"
_ANCHOR_COLUMNS = "id, exchange_id, charger_id, started_at, transaction_id"
# Written as action = '...', not IN (...): the planner ignores the partial start indexes for IN.
_ANCHORED = "action = 'StartTransaction' AND transaction_id IS NOT NULL"

# Started at most MAX_SESSION_SECONDS before since, and no later session on its connector started before since.
# A session started from since on passes the NOT EXISTS trivially, as any later start is after since too.
_STILL_RUNNING_AT_SINCE = (
    "started_at >= ? AND NOT EXISTS (SELECT 1 FROM exchanges n WHERE n.action = 'StartTransaction'"
    " AND n.transaction_id IS NOT NULL AND n.charger_id = exchanges.charger_id"
    " AND n.connector_id IS exchanges.connector_id AND (n.started_at, n.id) > (exchanges.started_at, exchanges.id)"
    " AND n.started_at < ?)"
)
type _Filters = tuple[tuple[str, str, Callable[[Any], tuple[Any, ...]]], ...]
_SCOPE_FILTERS: _Filters = (
    ("charger", "charger_id = ?", lambda value: (value,)),
    ("connector", "connector_id = ?", lambda value: (value,)),
)
_ANCHOR_FILTERS: _Filters = (
    *_SCOPE_FILTERS,
    ("since", _STILL_RUNNING_AT_SINCE, lambda since: (since - MAX_SESSION_SECONDS, since)),
    ("until", "started_at < ?", lambda value: (value,)),
)

_NEXT_START = (
    f"SELECT started_at, transaction_id FROM exchanges WHERE {_ANCHORED} AND charger_id = ? AND connector_id IS ?"
    " AND (started_at, id) > (?, ?) ORDER BY started_at, id LIMIT 1"
)
# The unary + keeps the planner on the exchanges_transaction index.
_STOP = (
    f"SELECT {_EXCHANGE_COLUMNS} FROM exchanges"
    " WHERE transaction_id = ? AND +charger_id = ? AND action = 'StopTransaction'"
    " AND +started_at >= ? AND +started_at < ? ORDER BY started_at, id LIMIT 1"
)
_METER_VALUES_FROM = (
    "SELECT e.id, e.exchange_id, e.charger_id, e.started_at, e.transaction_id, e.connector_id, e.id_tag,"
    " e.incomplete, f.at, f.dir, f.msg_type, f.payload"
    " FROM exchanges e JOIN frames f ON f.exchange_rowid = e.id"
    " WHERE e.charger_id = ? AND e.action = 'MeterValues' AND e.started_at {range}"
    " AND (e.transaction_id = ? OR (e.transaction_id IS NULL AND e.connector_id = ?))"
    " AND f.peer = 'charger' AND f.dir = 'in' AND f.msg_type = 'call'"
)
_METER_VALUES = _METER_VALUES_FROM.format(range="BETWEEN ? AND ?") + " ORDER BY e.started_at, e.id LIMIT ?"
_METER_VALUE_BEFORE = (
    _METER_VALUES_FROM.format(range=">= ? AND e.started_at < ?") + " ORDER BY e.started_at DESC, e.id DESC LIMIT 1"
)
_METER_VALUE_AFTER = (
    _METER_VALUES_FROM.format(range="> ? AND e.started_at <= ?") + " ORDER BY e.started_at, e.id LIMIT 1"
)
_METER_VALUE_FIRST = _METER_VALUES_FROM.format(range="BETWEEN ? AND ?") + " ORDER BY e.started_at, e.id LIMIT 1"
_METER_VALUE_LAST = (
    _METER_VALUES_FROM.format(range="BETWEEN ? AND ?") + " ORDER BY e.started_at DESC, e.id DESC LIMIT 1"
)
_GAP = "SELECT 1 FROM monitor_gaps WHERE charger_id = ? AND from_at <= ? AND to_at >= ? LIMIT 1"


@dataclass(frozen=True, slots=True)
class SessionFilter:
    charger: str | None = None
    connector: int | None = None
    since: float | None = None
    until: float | None = None
    before: str | None = None
    limit: int = 50


@dataclass(frozen=True, slots=True)
class Anchor:
    rowid: int
    exchange_id: int
    charger_id: str
    started_at: float
    transaction_id: int


@dataclass(frozen=True, slots=True)
class RawFrame:
    at: float
    dir: str
    msg_type: str
    payload: bytes | None  # still encoded by payload_blob


@dataclass(frozen=True, slots=True)
class RawExchange:
    """One stored exchange with only its ``peer = 'charger'`` frames, ordered by ``at, rowid``."""

    rowid: int
    exchange_id: int
    charger_id: str
    started_at: float
    transaction_id: int | None
    connector_id: int | None
    id_tag: str | None
    incomplete: bool
    frames: tuple[RawFrame, ...]


@dataclass(frozen=True, slots=True)
class RawSession:
    anchor: Anchor
    start: RawExchange
    stop: RawExchange | None
    meter_values: tuple[RawExchange, ...] | None  # None when not loaded
    next_start_at: float | None  # the next session on the same connector
    gap_overlap: bool  # the monitor lost events while the session may have been running


# --- anchors -----------------------------------------------------------------------------


def anchor_query(filter: SessionFilter) -> tuple[str, list[Any]]:
    """The keyset page of anchors, newest first, asking for one row more than ``filter.limit``."""
    clauses, params = _filtered(filter, _ANCHOR_FILTERS)
    if filter.before is not None:
        clauses.append("(started_at, id) < (?, ?)")
        params.extend(parse_cursor(filter.before))
    sql = (
        f"SELECT {_ANCHOR_COLUMNS} FROM exchanges WHERE {' AND '.join(clauses)}"
        " ORDER BY started_at DESC, id DESC LIMIT ?"
    )
    return sql, [*params, filter.limit + 1]


def find_anchors(conn: sqlite3.Connection, filter: SessionFilter) -> tuple[list[Anchor], str | None]:
    """The sessions of one page and the cursor of the next, None on the last page."""
    sql, params = anchor_query(filter)
    anchors = [Anchor(*row) for row in conn.execute(sql, params).fetchall()]
    page = anchors[: filter.limit]
    next_cursor = format_cursor(page[-1].started_at, page[-1].rowid) if len(anchors) > filter.limit else None
    return page, next_cursor


def late_start_query(filter: SessionFilter, until: float) -> tuple[str, list[Any]]:
    """The anchors received in the longest session after ``until``, newest first, on the filter's chargers."""
    clauses, params = _filtered(filter, _SCOPE_FILTERS)
    sql = (
        f"SELECT {_ANCHOR_COLUMNS} FROM exchanges WHERE {' AND '.join(clauses)} AND started_at >= ? AND started_at < ?"
        " ORDER BY started_at DESC, id DESC"
    )
    return sql, [*params, until, until + MAX_SESSION_SECONDS]


def find_late_starts(conn: sqlite3.Connection, filter: SessionFilter, until: float) -> list[tuple[Anchor, RawExchange]]:
    """The candidates of ``late_start_query``, each with its Start exchange to read the charger's start time from."""
    sql, params = late_start_query(filter, until)
    anchors = [Anchor(*row) for row in conn.execute(sql, params).fetchall()]
    if not anchors:
        return []
    starts = _exchange_rows(conn, [anchor.rowid for anchor in anchors])
    frames = _charger_frames(conn, list(starts))
    return [(anchor, _exchange(starts[anchor.rowid], frames)) for anchor in anchors]


def _filtered(filter: SessionFilter, filters: _Filters) -> tuple[list[str], list[Any]]:
    clauses = [_ANCHORED]
    params: list[Any] = []
    for name, clause, values in filters:
        value = getattr(filter, name)
        if value is not None:
            clauses.append(clause)
            params.extend(values(value))
    return clauses, params


def find_anchor(conn: sqlite3.Connection, exchange_id: int) -> Anchor | None:
    row = conn.execute(
        f"SELECT {_ANCHOR_COLUMNS} FROM exchanges WHERE {_ANCHORED} AND exchange_id = ?", (exchange_id,)
    ).fetchone()
    return None if row is None else Anchor(*row)


# --- sessions ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Located:
    """An anchor with its exchange rows, before frames and readings are attached."""

    anchor: Anchor
    start: tuple
    stop: tuple | None
    next_start: tuple[float, int | None] | None  # when the next session on the connector started, and its id

    @property
    def next_start_at(self) -> float | None:
        return None if self.next_start is None else self.next_start[0]


class _FrameBudget:
    """The MeterValues frames a whole request may load."""

    def __init__(self, maximum: int):
        self._left = maximum

    @property
    def query_limit(self) -> int:
        return self._left + 1  # one more than allowed tells that the budget is exceeded

    def spend(self, frames: int) -> None:
        self._left -= frames
        if self._left < 0:
            raise ReadTooLarge("too many meter values; narrow the period with since and until")


def load_sessions(
    conn: sqlite3.Connection,
    anchors: Sequence[Anchor],
    *,
    with_readings: bool,
    now: float,
    max_meter_frames: int = MAX_METER_FRAMES,
    window: Window = UNBOUNDED,
) -> list[RawSession]:
    """The raw rows of each anchor's session.

    MeterValues are loaded when ``with_readings``, or when the session may reach outside ``window``; then only
    those that can carry readings inside ``window``. A session without a Stop otherwise gets only its first and
    last MeterValues.
    """
    if not anchors:
        return []
    located = _locate(conn, anchors)
    frames = _charger_frames(conn, [rowid for item in located for rowid in _exchange_rowids(item)])
    budget = _FrameBudget(max_meter_frames)
    sessions = []
    for item in located:
        low, high = _window(item, now)
        reported = window.receive_range(low, high)
        readings = None
        if with_readings or window.crosses(low, _receive_end(item, high)):
            readings = _meter_values(conn, item, (low, high), reported, budget)
        elif item.stop is None:
            readings = _meter_value_ends(conn, item, (low, high), budget)
        sessions.append(
            RawSession(
                item.anchor,
                _exchange(item.start, frames),
                None if item.stop is None else _exchange(item.stop, frames),
                readings,
                item.next_start_at,
                _gap_overlaps(conn, item.anchor.charger_id, *reported),
            )
        )
    return sessions


def _locate(conn: sqlite3.Connection, anchors: Sequence[Anchor]) -> list[_Located]:
    starts = _exchange_rows(conn, [anchor.rowid for anchor in anchors])
    located = []
    for anchor in anchors:
        start = starts[anchor.rowid]
        next_start = _next_start(conn, anchor, connector_id=start[5])
        located.append(_Located(anchor, start, _stop_row(conn, anchor, next_start), next_start))
    return located


def _exchange_rows(conn: sqlite3.Connection, rowids: Sequence[int]) -> dict[int, tuple]:
    marks = ", ".join("?" * len(rowids))
    rows = conn.execute(f"SELECT {_EXCHANGE_COLUMNS} FROM exchanges WHERE id IN ({marks})", rowids).fetchall()
    return {row[0]: row for row in rows}


def _next_start(
    conn: sqlite3.Connection, anchor: Anchor, *, connector_id: int | None
) -> tuple[float, int | None] | None:
    """When the next session on the same connector started, and its transaction id."""
    return conn.execute(_NEXT_START, (anchor.charger_id, connector_id, anchor.started_at, anchor.rowid)).fetchone()


def _stop_row(conn: sqlite3.Connection, anchor: Anchor, next_start: tuple[float, int | None] | None) -> tuple | None:
    """The session's Stop: received before the next session started, or a little after when that one has another
    transaction id. With the same id, a Stop after the next Start is the next session's own."""
    if next_start is None:
        upper = anchor.started_at + MAX_SESSION_SECONDS
    elif _reuses_id(anchor, next_start):
        upper = next_start[0]
    else:
        upper = next_start[0] + RECEIVE_SLACK_SECONDS
    return conn.execute(_STOP, (anchor.transaction_id, anchor.charger_id, anchor.started_at, upper)).fetchone()


def _reuses_id(anchor: Anchor, next_start: tuple[float, int | None]) -> bool:
    """Whether the next session has the same transaction id, so its rows from its Start on are not this one's."""
    return next_start[1] == anchor.transaction_id


def _window(item: _Located, now: float) -> tuple[float, float]:
    """The receive times that can belong to the session, for its MeterValues and for gaps. A session stopped
    shortly before the next one started with the same transaction id ends at that Start, not after the slack."""
    low = item.anchor.started_at
    if item.stop is None:
        return low, min(item.next_start_at or now, low + MAX_SESSION_SECONDS)
    high = item.stop[3] + RECEIVE_SLACK_SECONDS
    if item.next_start is not None and _reuses_id(item.anchor, item.next_start):
        high = min(high, item.next_start[0])
    return low, high


def _receive_end(item: _Located, high: float) -> float:
    """When the session's Stop was received, else the end of its window."""
    return high if item.stop is None else item.stop[3]


def _exchange_rowids(item: _Located) -> list[int]:
    return [item.start[0]] if item.stop is None else [item.start[0], item.stop[0]]


# --- rows to dataclasses -----------------------------------------------------------------


def _charger_frames(conn: sqlite3.Connection, rowids: Sequence[int]) -> dict[int, tuple[RawFrame, ...]]:
    marks = ", ".join("?" * len(rowids))
    rows = conn.execute(
        "SELECT exchange_rowid, at, dir, msg_type, payload FROM frames"
        f" WHERE exchange_rowid IN ({marks}) AND peer = 'charger' ORDER BY exchange_rowid, at, rowid",
        rowids,
    ).fetchall()
    by_exchange = groupby(rows, key=lambda row: row[0])
    return {rowid: tuple(RawFrame(*row[1:]) for row in group) for rowid, group in by_exchange}


def _exchange(row: tuple, frames: dict[int, tuple[RawFrame, ...]]) -> RawExchange:
    *fields, incomplete = row
    return RawExchange(*fields, bool(incomplete), frames.get(row[0], ()))


# --- meter values and gaps ---------------------------------------------------------------


def _meter_values(
    conn: sqlite3.Connection,
    item: _Located,
    session: tuple[float, float],
    reported: tuple[float, float],
    budget: _FrameBudget,
) -> tuple[RawExchange, ...]:
    """The session's MeterValues received in ``reported``, plus the nearest one on each side within ``session``.

    A MeterValues is the session's when the charger's call names its transaction, or names none on its connector.
    """
    match = (item.anchor.transaction_id, item.start[5])
    charger = item.anchor.charger_id
    (low, high), (reported_low, reported_high) = session, reported
    rows = conn.execute(_METER_VALUES, (charger, reported_low, reported_high, *match, budget.query_limit)).fetchall()
    if reported_low > low:
        rows = conn.execute(_METER_VALUE_BEFORE, (charger, low, reported_low, *match)).fetchall() + rows
    if reported_high < high:
        rows += conn.execute(_METER_VALUE_AFTER, (charger, reported_high, high, *match)).fetchall()
    budget.spend(len(rows))
    return _meter_exchanges(rows)


def _meter_value_ends(
    conn: sqlite3.Connection, item: _Located, session: tuple[float, float], budget: _FrameBudget
) -> tuple[RawExchange, ...]:
    """The session's first and last MeterValues, and its last one naming the transaction: its energy so far without
    loading every reading in between. That last one bounds the readings without a transaction id after a missing
    Stop."""
    transaction_id, connector_id = item.anchor.transaction_id, item.start[5]
    charger = item.anchor.charger_id
    lookups = (
        (_METER_VALUE_FIRST, connector_id),
        (_METER_VALUE_LAST, connector_id),
        (_METER_VALUE_LAST, None),  # connector_id = NULL matches nothing: only rows naming the transaction
    )
    rows = [
        row
        for sql, connector in lookups
        for row in conn.execute(sql, (charger, *session, transaction_id, connector)).fetchall()
    ]
    unique = sorted(set(rows), key=lambda row: (row[3], row[0], row[8]))
    budget.spend(len(unique))
    return _meter_exchanges(unique)


def _meter_exchanges(rows: Sequence[tuple]) -> tuple[RawExchange, ...]:
    """One exchange per run of joined rows: the first 8 columns are the exchange, the rest one frame."""
    exchanges = []
    for rowid, group in groupby(rows, key=lambda row: row[0]):
        group = list(group)
        frames = tuple(RawFrame(*row[8:]) for row in group)
        exchanges.append(_exchange(group[0][:8], {rowid: frames}))
    return tuple(exchanges)


def _gap_overlaps(conn: sqlite3.Connection, charger_id: str, low: float, high: float) -> bool:
    return conn.execute(_GAP, (charger_id, high, low)).fetchone() is not None
