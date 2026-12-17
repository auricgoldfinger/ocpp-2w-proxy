"""Charge sessions as JSON."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from .. import compact_json
from .charger_time import iso_utc, local_label
from .quarter_allocation import QUARTER_SECONDS, QuarterEnergy
from .rendered import Rendered
from .session_assembly import ChargeSession

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

    from .charge_session_query import ChargeSessionDetailQuery, ChargeSessionQuery

CONTENT_TYPE = "application/json"


def render_list(sessions: Sequence[ChargeSession], next_cursor: str | None, query: ChargeSessionQuery) -> Rendered:
    body = {"sessions": [_session(s, query.tz) for s in sessions], "next": next_cursor, "tz": query.tz.key}
    return _rendered(body)


def render_detail(session: ChargeSession, query: ChargeSessionDetailQuery) -> Rendered:
    return _rendered({**_session(session, query.tz), "tz": query.tz.key})


def _rendered(body: dict[str, Any]) -> Rendered:
    return Rendered(compact_json.dumps_bytes(body), CONTENT_TYPE)


def _session(session: ChargeSession, tz: ZoneInfo) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "charger_id": session.charger_id,
        "connector_id": session.connector_id,
        "transaction_id": session.transaction_id,
        "id_tag": session.id_tag,
        "started_at": iso_utc(session.started_at),
        "stopped_at": _instant(session.stopped_at),
        "stop_reason": session.stop_reason,
        "meter_start_wh": _whole(session.meter_start_wh),
        "meter_stop_wh": _whole(session.meter_stop_wh),
        "energy_wh": session.energy_wh,
        "energy_kwh": _kwh(session.energy_wh),
        "covered_from": _instant(session.covered_from),
        "covered_to": _instant(session.covered_to),
        "clipped": session.clipped,
        "in_progress": session.in_progress,
        "stop_missing": session.stop_missing,
        "incomplete": session.incomplete,
        "anomaly": session.anomaly,
        "clock_suspect": session.clock_suspect,
        "zone_assumed": session.zone_assumed,
        "clock_skew_s": session.clock_skew_s,
        "quarters": None if session.quarters is None else [_quarter(q, tz) for q in session.quarters],
    }


def _quarter(quarter: QuarterEnergy, tz: ZoneInfo) -> dict[str, Any]:
    local_day, local_start = local_label(quarter.start, tz)
    return {
        "start": iso_utc(quarter.start),
        "end": iso_utc(quarter.start + QUARTER_SECONDS),
        "local_day": local_day,
        "local_start": local_start,
        "covered_from": iso_utc(quarter.covered_from),
        "covered_to": iso_utc(quarter.covered_to),
        "energy_wh": quarter.energy_wh,
        "energy_kwh": _kwh(quarter.energy_wh),
        "quality": "measured" if quarter.measured else "estimated",
        "max_gap_s": round(quarter.max_gap_s, 1),
    }


def _instant(epoch: float | None) -> str | None:
    return None if epoch is None else iso_utc(epoch)


def _kwh(wh: int | None) -> float | None:
    return None if wh is None else round(wh / 1000, 3)


def _whole(value: float | None) -> int | float | None:
    return int(value) if value is not None and value.is_integer() else value
