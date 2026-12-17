"""Charge sessions as CSV: one row per quarter-hour, with the session columns repeated on each row."""

from __future__ import annotations

import csv
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from io import StringIO
from typing import TYPE_CHECKING

from .charger_time import iso_utc, local_label
from .quarter_allocation import QUARTER_SECONDS, QuarterEnergy
from .rendered import Rendered
from .session_assembly import ChargeSession

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

    from .charge_session_query import ChargeSessionDetailQuery, ChargeSessionQuery

CONTENT_TYPE = "text/csv; charset=utf-8"
COLUMNS = (
    "session_id", "charger_id", "connector_id", "transaction_id", "id_tag",
    "session_started_at", "session_stopped_at", "stop_reason", "session_energy_wh", "session_energy_kwh",
    "in_progress", "stop_missing", "incomplete", "anomaly", "clock_suspect", "clipped",
    "quarter_start", "quarter_end", "local_day", "local_time", "covered_from", "covered_to",
    "energy_wh", "energy_kwh", "quality", "max_gap_s",
)  # fmt: skip
QUARTER_COLUMN_COUNT = 10
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


@dataclass(frozen=True, slots=True)
class Style:
    separator: str
    decimal_point: str


@dataclass(frozen=True, slots=True)
class Number:
    """A formatted decimal: kept apart from text so the formula guard never touches it."""

    text: str


STYLES = {"rfc": Style(",", "."), "eu": Style(";", ",")}
Cell = str | int | bool | Number | None


def render_list(sessions: Sequence[ChargeSession], next_cursor: str | None, query: ChargeSessionQuery) -> Rendered:
    headers = (("Content-Disposition", _attachment("charge-sessions")),)
    if next_cursor is not None:
        headers += (("X-Next-Cursor", next_cursor),)
    return _rendered(sessions, query.csv_style, query.tz, headers)


def render_detail(session: ChargeSession, query: ChargeSessionDetailQuery) -> Rendered:
    headers = (("Content-Disposition", _attachment(f"charge-session-{session.session_id}")),)
    return _rendered([session], query.csv_style, query.tz, headers)


def _rendered(
    sessions: Iterable[ChargeSession], style_name: str, tz: ZoneInfo, headers: tuple[tuple[str, str], ...]
) -> Rendered:
    style = STYLES[style_name]
    out = StringIO()
    writer = csv.writer(out, delimiter=style.separator, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for session in sessions:
        for row in _rows(session, tz):
            writer.writerow(_text(cell, style) for cell in row)
    return Rendered(out.getvalue().encode("utf-8"), CONTENT_TYPE, headers)


def _attachment(name: str) -> str:
    return f'attachment; filename="{name}.csv"'


def _rows(session: ChargeSession, tz: ZoneInfo) -> list[list[Cell]]:
    prefix = _session_cells(session)
    if not session.quarters:
        return [prefix + [None] * QUARTER_COLUMN_COUNT]
    return [prefix + _quarter_cells(quarter, tz) for quarter in session.quarters]


def _session_cells(s: ChargeSession) -> list[Cell]:
    return [
        s.session_id, s.charger_id, s.connector_id, s.transaction_id, s.id_tag,
        _instant(s.started_at), _instant(s.stopped_at), s.stop_reason, s.energy_wh, _kwh(s.energy_wh),
        s.in_progress, s.stop_missing, s.incomplete, s.anomaly, s.clock_suspect, s.clipped,
    ]  # fmt: skip


def _quarter_cells(quarter: QuarterEnergy, tz: ZoneInfo) -> list[Cell]:
    local_day, local_start = local_label(quarter.start, tz)
    return [
        _instant(quarter.start), _instant(quarter.start + QUARTER_SECONDS), local_day,
        f"{local_day} {local_start[11:16]}", _instant(quarter.covered_from), _instant(quarter.covered_to),
        quarter.energy_wh, _kwh(quarter.energy_wh), "measured" if quarter.measured else "estimated",
        Number(f"{quarter.max_gap_s:.1f}"),
    ]  # fmt: skip


def _instant(epoch: float | None) -> str | None:
    return None if epoch is None else iso_utc(epoch)


def _kwh(wh: int | None) -> Number | None:
    return None if wh is None else Number(f"{wh / 1000:.3f}")


def _guarded(text: str) -> str:
    return "'" + text if text.startswith(FORMULA_STARTS) else text


_FORMATTERS: dict[type, Callable[[object, Style], str]] = {
    type(None): lambda cell, style: "",
    bool: lambda cell, style: "true" if cell else "false",
    int: lambda cell, style: str(cell),
    Number: lambda cell, style: cell.text.replace(".", style.decimal_point),  # type: ignore[attr-defined]
    str: lambda cell, style: _guarded(cell),  # type: ignore[arg-type]
}


def _text(cell: Cell, style: Style) -> str:
    return _FORMATTERS[type(cell)](cell, style)
