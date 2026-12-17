"""A MeterValues ``meterValue[]`` list as timestamped energy-register readings in Wh."""

from __future__ import annotations

import math
from dataclasses import dataclass

from ocpp_2w_proxy.monitor.charge_sessions.charger_time import parse_charger_time
from ocpp_2w_proxy.monitor.meter_values import ENERGY, register_value


@dataclass(frozen=True, slots=True)
class Reading:
    at: float
    wh: float
    zone_assumed: bool


def energy_readings(meter_values: object) -> list[Reading]:
    if not isinstance(meter_values, list):
        return []
    readings = []
    for entry in meter_values:
        if not isinstance(entry, dict):
            continue
        when = parse_charger_time(entry.get("timestamp"))
        wh = register_value(entry.get("sampledValue"), ENERGY)
        if when is None or wh is None or not math.isfinite(wh):
            continue
        readings.append(Reading(when.at, wh, when.zone_assumed))
    return readings
