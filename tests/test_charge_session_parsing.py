import time
from zoneinfo import ZoneInfo

import pytest

from ocpp_2w_proxy.monitor.charge_sessions.charger_time import ChargerTime, iso_utc, local_label, parse_charger_time
from ocpp_2w_proxy.monitor.charge_sessions.energy_register import Reading, energy_readings

T0 = 1797502020.0  # 2026-12-17T10:07:00Z


def test_parses_z_offset_and_nanosecond_fraction():
    assert parse_charger_time("2026-12-17T10:07:00Z") == ChargerTime(T0, False)
    assert parse_charger_time("2026-12-17T11:07:00+01:00") == ChargerTime(T0, False)
    parsed = parse_charger_time("2026-12-17T10:07:00.250000000Z")
    assert parsed is not None and parsed.at == pytest.approx(T0 + 0.25)


def test_naive_value_is_utc_and_flagged_whatever_the_host_zone(monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        assert parse_charger_time("2026-12-17T10:07:00") == ChargerTime(T0, True)
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize("value", ["garbage", 12345, None])
def test_unparseable_timestamp_is_none(value):
    assert parse_charger_time(value) is None


def test_iso_utc():
    assert iso_utc(T0) == "2026-12-17T10:07:00Z"
    assert iso_utc(T0 + 0.25) == "2026-12-17T10:07:00.250Z"


@pytest.mark.parametrize(
    ("utc", "expected"),
    [
        ("2026-03-29T00:45:00Z", ("2026-03-29", "2026-03-29T01:45:00+01:00")),
        ("2026-03-29T01:00:00Z", ("2026-03-29", "2026-03-29T03:00:00+02:00")),
        ("2026-10-25T00:45:00Z", ("2026-10-25", "2026-10-25T02:45:00+02:00")),
        ("2026-10-25T01:00:00Z", ("2026-10-25", "2026-10-25T02:00:00+01:00")),
    ],
)
def test_local_label_across_brussels_dst(utc, expected):
    parsed = parse_charger_time(utc)
    assert parsed is not None
    assert local_label(parsed.at, ZoneInfo("Europe/Brussels")) == expected


def entry(timestamp, *sampled):
    return {"timestamp": timestamp, "sampledValue": list(sampled)}


def sv(value, **fields):
    return {"value": value, **fields}


def test_kwh_is_scaled_to_wh():
    readings = energy_readings([entry("2026-12-17T10:07:00Z", sv("1.5", unit="kWh"))])
    assert readings == [Reading(T0, 1500.0, False)]


def test_three_phase_sum():
    phases = [sv("100", phase=p) for p in ("L1", "L2", "L3")]
    assert [r.wh for r in energy_readings([entry("2026-12-17T10:07:00Z", *phases)])] == [300.0]


def test_power_only_entry_gives_nothing():
    assert energy_readings([entry("2026-12-17T10:07:00Z", sv("7000", measurand="Power.Active.Import"))]) == []


def test_bad_timestamp_is_skipped_and_two_entries_give_two_readings():
    readings = energy_readings(
        [
            entry("nope", sv("1")),
            entry("2026-12-17T10:07:00Z", sv("1")),
            entry("2026-12-17T10:08:00Z", sv("2")),
        ]
    )
    assert [r.wh for r in readings] == [1.0, 2.0]


def test_non_list_gives_nothing():
    assert energy_readings({"timestamp": "x"}) == []
    assert energy_readings(None) == []
