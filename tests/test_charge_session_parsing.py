import time
from zoneinfo import ZoneInfo

import pytest

from ocpp_2w_proxy.monitor.charge_sessions.charger_time import ChargerTime, iso_utc, local_label, parse_charger_time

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
