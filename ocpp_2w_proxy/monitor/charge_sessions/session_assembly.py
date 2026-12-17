"""One raw session to a ``ChargeSession``: decoding, the Accepted filter, reading attribution, flags and energy.

Everything here runs after the read transaction, so decoding payloads does not count against the read time limit.
"""

from __future__ import annotations

import statistics
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .. import payload_blob
from ..meter_values import number
from .charger_time import parse_charger_time
from .energy_register import Reading, energy_readings
from .quarter_allocation import Allocation, MeterPoint, QuarterEnergy, allocate, register_rise
from .session_locator import MAX_SESSION_SECONDS, RawExchange, RawFrame, RawSession
from .session_window import UNBOUNDED, Window, clip

MAX_CLOCK_SKEW_SECONDS = 120.0
# A charger time further ahead of its receive time than this is a broken clock, never a queued message.
MAX_CLOCK_LEAD_SECONDS = 86400.0
DECODE_SLICE = 200  # payloads decoded between two yields of the GIL to the relay
_ACCEPTED = "Accepted"


@dataclass(frozen=True, slots=True)
class ChargeSession:
    session_id: str
    charger_id: str
    connector_id: int | None
    transaction_id: int
    id_tag: str | None
    started_at: float
    stopped_at: float | None
    stop_reason: str | None
    meter_start_wh: float | None
    meter_stop_wh: float | None
    energy_wh: int | None
    covered_from: float | None
    covered_to: float | None
    in_progress: bool
    stop_missing: bool
    incomplete: bool
    anomaly: bool
    clock_suspect: bool
    zone_assumed: bool
    clock_skew_s: float | None
    quarters: tuple[QuarterEnergy, ...] | None
    clipped: bool = False  # cut down to the requested period: energy and covered span count only that part


@dataclass(frozen=True, slots=True)
class _Request:
    """A Start or Stop request with its charger timestamp resolved."""

    payload: dict[str, Any]
    at: float
    received: float
    zone_assumed: bool
    fell_back: bool  # the charger's timestamp was unusable or implausible, so the receive time stands in
    skew: float | None


@dataclass(frozen=True, slots=True)
class _MeterValuesCall:
    transaction_id: int | None  # as stored: an integer transactionId, else None
    readings: list[Reading]
    skew: float | None
    implausible: bool  # readings were dropped because their timestamp cannot be right


def assemble(raw: RawSession, *, with_quarters: bool, now: float, window: Window = UNBOUNDED) -> ChargeSession | None:
    """The session, or None when it is excluded (its Start was not answered with Accepted).

    With readings loaded, a session reaching outside ``window`` keeps only its quarters inside it.
    """
    if not _accepted(raw.start):
        return None
    start = _request(raw.start)
    stop = None if raw.stop is None else _request(raw.stop)
    in_progress = stop is None and raw.next_start_at is None
    stop_missing = stop is None and raw.next_start_at is not None
    calls = _meter_value_calls(raw)
    readings = _attributed_readings(raw, calls, start, stop, now=now)
    stop_data_implausible = False
    if stop is not None:
        stop_data, stop_data_implausible = _plausible_readings(stop.payload.get("transactionData"), stop.received)
        readings += stop_data
    readings.sort(key=lambda reading: reading.at)
    zone_assumed = _zone_assumed(start, stop, readings)
    meter_start = number(start.payload.get("meterStart"))
    anomaly = False
    if meter_start is None and raw.meter_values is not None and readings:
        meter_start, readings, anomaly = readings[0].wh, readings[1:], True
    meter_stop = None if stop is None else number(stop.payload.get("meterStop"))
    allocation = _allocation(raw, start, stop, meter_start, meter_stop, readings)
    clipped = False
    if raw.meter_values is not None:
        allocation, clipped = clip(allocation, window)
    skew = _clock_skew([start, stop, *calls])
    return ChargeSession(
        session_id=str(raw.anchor.exchange_id),
        charger_id=raw.anchor.charger_id,
        connector_id=raw.start.connector_id,
        transaction_id=raw.anchor.transaction_id,
        id_tag=raw.start.id_tag,
        started_at=start.at,
        stopped_at=None if stop is None else stop.at,
        stop_reason=_text(None if stop is None else stop.payload.get("reason")),
        meter_start_wh=meter_start,
        meter_stop_wh=meter_stop,
        energy_wh=allocation.energy_wh,
        covered_from=allocation.covered_from,
        covered_to=allocation.covered_to,
        in_progress=in_progress,
        stop_missing=stop_missing,
        incomplete=raw.gap_overlap or raw.start.incomplete or (raw.stop is not None and raw.stop.incomplete),
        anomaly=anomaly or allocation.anomaly or (meter_start is None) or (stop is not None and meter_stop is None),
        clock_suspect=(
            start.fell_back
            or (stop is not None and stop.fell_back)
            or stop_data_implausible
            or any(call.implausible for call in calls)
            or _skewed(skew)
        ),
        zone_assumed=zone_assumed,
        clock_skew_s=skew,
        quarters=allocation.quarters if with_quarters and raw.meter_values is not None else None,
        clipped=clipped,
    )


def charger_started_at(start: RawExchange) -> float:
    """When the session started by the charger's clock, as ``ChargeSession.started_at`` reports it."""
    return _request(start).at


# --- decoding ----------------------------------------------------------------------------


def _first_frame(exchange: RawExchange, direction: str, msg_type: str) -> RawFrame | None:
    return next((f for f in exchange.frames if f.dir == direction and f.msg_type == msg_type), None)


def _payload(frame: RawFrame | None) -> dict[str, Any]:
    if frame is None or frame.payload is None:
        return {}
    decoded = payload_blob.decode(frame.payload)
    return decoded if isinstance(decoded, dict) else {}


def _accepted(start: RawExchange) -> bool:
    """A missing reply or status counts as accepted."""
    info = _payload(_first_frame(start, "out", "result")).get("idTagInfo")
    status = info.get("status") if isinstance(info, dict) else None
    return not isinstance(status, str) or status == _ACCEPTED


def _request(exchange: RawExchange) -> _Request:
    frame = _first_frame(exchange, "in", "call")
    payload = _payload(frame)
    frame_at = exchange.started_at if frame is None else frame.at
    parsed = parse_charger_time(payload.get("timestamp"))
    if parsed is None:
        return _Request(payload, frame_at, frame_at, False, True, None)
    skew = frame_at - parsed.at
    if not _plausible(parsed.at, frame_at):
        return _Request(payload, frame_at, frame_at, False, True, skew)
    return _Request(payload, parsed.at, frame_at, parsed.zone_assumed, False, skew)


def _plausible(at: float, received: float) -> bool:
    """Whether a charger time can be right for a message received at ``received``.

    A charger may queue messages while offline, so a time well before the receive time is fine, up to the longest
    session. A clock reset to 1970 or set years ahead is not, and would make the quarters span decades.
    """
    return received - MAX_SESSION_SECONDS <= at <= received + MAX_CLOCK_LEAD_SECONDS


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


# --- readings ----------------------------------------------------------------------------


def _meter_value_calls(raw: RawSession) -> list[_MeterValuesCall]:
    calls = []
    for number_decoded, exchange in enumerate(raw.meter_values or (), start=1):
        if number_decoded % DECODE_SLICE == 0:
            time.sleep(0)  # lets the event loop's thread take the GIL: relay latency outranks this read
        frame = _first_frame(exchange, "in", "call")
        payload = _payload(frame)
        if frame is None or payload.get("connectorId") == 0:
            continue
        entries = payload.get("meterValue")
        readings, implausible = _plausible_readings(entries, frame.at)
        calls.append(_MeterValuesCall(exchange.transaction_id, readings, _entries_skew(frame.at, entries), implausible))
    return calls


def _plausible_readings(entries: object, received: float) -> tuple[list[Reading], bool]:
    """The readings of ``entries`` whose time can be right, and whether any were dropped."""
    readings = energy_readings(entries)
    plausible = [reading for reading in readings if _plausible(reading.at, received)]
    return plausible, len(plausible) < len(readings)


def _entries_skew(frame_at: float, entries: object) -> float | None:
    """Receive time minus the latest charger timestamp of a MeterValues call."""
    if not isinstance(entries, list):
        return None
    stamps = [
        parsed.at
        for entry in entries
        if isinstance(entry, dict) and (parsed := parse_charger_time(entry.get("timestamp"))) is not None
    ]
    return frame_at - max(stamps) if stamps else None


def _attributed_readings(
    raw: RawSession, calls: Sequence[_MeterValuesCall], start: _Request, stop: _Request | None, *, now: float
) -> list[Reading]:
    """Every reading naming the transaction, plus those without a transaction id inside the session's window."""
    matched = [r for call in calls if call.transaction_id == raw.anchor.transaction_id for r in call.readings]
    loose = [r for call in calls if call.transaction_id is None for r in call.readings]
    upper = _loose_upper_bound(raw, stop, matched, now)
    if upper is None:
        return matched
    return matched + [r for r in loose if start.at <= r.at <= upper]


def _loose_upper_bound(raw: RawSession, stop: _Request | None, matched: Sequence[Reading], now: float) -> float | None:
    if stop is not None:
        return stop.at
    if raw.next_start_at is None:
        return now
    return max((r.at for r in matched), default=None)


def _zone_assumed(start: _Request, stop: _Request | None, readings: Sequence[Reading]) -> bool:
    return start.zone_assumed or (stop is not None and stop.zone_assumed) or any(r.zone_assumed for r in readings)


# --- clock skew --------------------------------------------------------------------------


def _clock_skew(sources: Sequence[_Request | _MeterValuesCall | None]) -> float | None:
    samples = [source.skew for source in sources if source is not None and source.skew is not None]
    return round(statistics.median(samples), 1) if samples else None


def _skewed(skew: float | None) -> bool:
    return skew is not None and abs(skew) > MAX_CLOCK_SKEW_SECONDS


# --- energy ------------------------------------------------------------------------------


def _allocation(
    raw: RawSession,
    start: _Request,
    stop: _Request | None,
    meter_start: float | None,
    meter_stop: float | None,
    readings: Sequence[Reading],
) -> Allocation:
    if meter_start is None:
        return Allocation(None, (), False, None, None)
    if raw.meter_values is None:
        return _register_difference(start, stop, meter_start, meter_stop)
    stop_point = None if stop is None or meter_stop is None else MeterPoint(stop.at, meter_stop)
    points = [MeterPoint(r.at, r.wh) for r in readings]
    return allocate(MeterPoint(start.at, meter_start), points, stop_point)


def _register_difference(
    start: _Request, stop: _Request | None, meter_start: float, meter_stop: float | None
) -> Allocation:
    """A stopped session listed without quarters: only the two registers are known."""
    if stop is None or meter_stop is None:
        return Allocation(None, (), False, None, None)
    energy = register_rise(meter_start, meter_stop)
    if energy < 0:
        return Allocation(None, (), True, start.at, stop.at)
    return Allocation(energy, (), False, start.at, stop.at)
