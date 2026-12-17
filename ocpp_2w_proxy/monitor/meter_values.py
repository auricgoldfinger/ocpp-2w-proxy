"""Reading key figures out of an OCPP 1.6 MeterValues payload, tolerating the sloppy data chargers send."""

from __future__ import annotations

import math
from typing import Any

ENERGY = "Energy.Active.Import.Register"
POWER = "Power.Active.Import"

# OCPP 1.6 sampledValue defaults when the charger leaves the field out.
_DEFAULT_MEASURAND = ENERGY
_UNIT_FACTORS = {"Wh": 1.0, "kWh": 1000.0, "W": 1.0, "kW": 1000.0}
_DEFAULT_UNIT = {ENERGY: "Wh", POWER: "W"}
_DEFAULT_FORMAT = "Raw"
_SIGNED = "SignedData"
_DEFAULT_LOCATION = "Outlet"
_LOCATION_PREFERENCE = ("Outlet", "Inlet")
_PHASE_SETS = (("L1", "L2", "L3"), ("L1-N", "L2-N", "L3-N"))


def number(value: Any) -> float | None:
    """A finite number, also from a numeric string with stray whitespace (``' 1.2'``); None for anything else,
    NaN and infinity included (``json.loads`` accepts them, and they break any later arithmetic)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        parsed = _float(value)
    elif isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed is not None and math.isfinite(parsed) else None


def _float(value: int | float) -> float | None:
    try:
        return float(value)
    except OverflowError:  # an int beyond the float range
        return None


def latest_reading(payload: Any, measurand: str) -> float | None:
    """The newest total (phase-less, or the sum of the phases when only phases exist) of ``measurand`` in Wh or W."""
    meter_values = payload.get("meterValue") if isinstance(payload, dict) else None
    if not isinstance(meter_values, list):
        return None
    for meter_value in reversed(meter_values):
        reading = _reading(meter_value, measurand)
        if reading is not None:
            return reading
    return None


def _reading(meter_value: Any, measurand: str) -> float | None:
    sampled = meter_value.get("sampledValue") if isinstance(meter_value, dict) else None
    return register_value(sampled, measurand)


def register_value(sampled: Any, measurand: str) -> float | None:
    """One ``measurand`` value in Wh or W from a ``sampledValue`` list: the total, else the sum of the phases, taken
    from the first location by preference that has a usable value."""
    if not isinstance(sampled, list):
        return None
    entries = _matching(sampled, measurand)
    for location in _locations_by_preference(entries):
        at_location = [entry for entry in entries if _location(entry) == location]
        total = _total(at_location, measurand)
        value = total if total is not None else _phase_sum(at_location, measurand)
        if value is not None:
            return value
    return None


def _matching(sampled: list[Any], measurand: str) -> list[dict[str, Any]]:
    """The usable entries of ``measurand``: an entry whose location is not text cannot be placed, so it is skipped."""
    return [
        value
        for value in sampled
        if isinstance(value, dict)
        and value.get("measurand", _DEFAULT_MEASURAND) == measurand
        and value.get("format", _DEFAULT_FORMAT) != _SIGNED
        and _location(value) is not None
    ]


def _location(entry: dict[str, Any]) -> str | None:
    location = entry.get("location", _DEFAULT_LOCATION)
    return location if isinstance(location, str) else None


def _locations_by_preference(entries: list[dict[str, Any]]) -> list[str | None]:
    """Outlet, then Inlet, then any other location (EV, Cable, ...) in the order the charger sent them."""
    present = list(dict.fromkeys(_location(entry) for entry in entries))
    preferred = [location for location in _LOCATION_PREFERENCE if location in present]
    return preferred + [location for location in present if location not in _LOCATION_PREFERENCE]


def _total(entries: list[dict[str, Any]], measurand: str) -> float | None:
    return _first_convertible([entry for entry in entries if "phase" not in entry], measurand)


def _phase_sum(entries: list[dict[str, Any]], measurand: str) -> float | None:
    for phases in _PHASE_SETS:
        readings = [
            _first_convertible([entry for entry in entries if entry.get("phase") == phase], measurand)
            for phase in phases
        ]
        present = [reading for reading in readings if reading is not None]
        if present:
            return sum(present)
    return None


def _first_convertible(entries: list[dict[str, Any]], measurand: str) -> float | None:
    for entry in entries:
        reading = _in_base_unit(entry, measurand)
        if reading is not None:
            return reading
    return None


def _in_base_unit(sampled_value: dict[str, Any], measurand: str) -> float | None:
    amount = number(sampled_value.get("value"))
    unit = sampled_value.get("unit", _DEFAULT_UNIT.get(measurand, ""))
    factor = _UNIT_FACTORS.get(unit) if isinstance(unit, str) else None
    if amount is None or factor is None:
        return None
    return amount * factor
