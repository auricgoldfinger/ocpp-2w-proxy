"""The charge-session query string: defaults, bounds and what is a 400."""

from zoneinfo import ZoneInfo

import pytest

from ocpp_2w_proxy.minihttp import HttpError
from ocpp_2w_proxy.monitor.charge_sessions import charge_session_query
from ocpp_2w_proxy.monitor.charge_sessions.json_view import render_list
from ocpp_2w_proxy.monitor.charge_sessions.query_params import (
    parse_charge_session_detail_query,
    parse_charge_session_query,
)
from ocpp_2w_proxy.monitor.charge_sessions.session_window import Window

BRUSSELS = ZoneInfo("Europe/Brussels")


def test_defaults():
    query = parse_charge_session_query({})

    assert (query.filter.limit, query.tz, query.format, query.quarters) == (50, BRUSSELS, "json", False)
    assert (query.filter.since, query.status, query.csv_style) == (None, None, "rfc")


def test_empty_values_are_ignored():
    assert parse_charge_session_query({"charger": "", "limit": "", "format": ""}) == parse_charge_session_query({})


def test_a_limit_above_the_maximum_is_clamped():
    assert parse_charge_session_query({"limit": "500"}).filter.limit == 200


def test_every_parameter_is_read():
    query = parse_charge_session_query(
        {"charger": "cp", "connector": "2", "status": "stopped", "quarters": "1", "csv_style": "eu", "before": "c",
         "tz": "UTC", "since": "2026-12-17T10:00Z", "until": "2026-12-17T11:00Z", "limit": "5"}
    )  # fmt: skip

    assert query.filter.charger == "cp"
    assert (query.filter.connector, query.filter.since, query.filter.until) == (2, 1797501600.0, 1797505200.0)
    assert (query.filter.before, query.filter.limit) == ("c", 5)
    assert (query.status, query.quarters, query.csv_style, query.tz) == ("stopped", True, "eu", ZoneInfo("UTC"))


@pytest.mark.parametrize(
    "params",
    [
        {"format": "xml"},
        {"connector": "0"},
        {"connector": "x"},
        {"status": "x"},
        {"quarters": "2"},
        {"csv_style": "x"},
        {"limit": "0"},
        {"tz": "Nope/Zone"},
        {"tz": "../etc"},
        {"tz": "Europe"},
        {"since": "abc"},
        {"until": "2026-13-45T10"},
        {"since": "2026-12-17T11:00", "until": "2026-12-17T10:00"},
        {"since": "2026-12-17T10:00", "until": "2026-12-17T10:00"},
        {"since": "9" * 400},
        {"since": "1797501600"},
        {"since": "1797501600.5"},
        {"since": "20261217"},
        {"since": "20261217T10"},
        {"since": "2026-12-17"},
        {"until": "2026-12-17T"},
        {"unknown": "1"},
    ],
)
def test_a_bad_value_is_400(params):
    with pytest.raises(HttpError) as raised:
        parse_charge_session_query(params)

    assert (raised.value.status, raised.value.code) == (400, "bad_request")


def test_local_midnights_around_the_summer_time_switch_are_23_hours_apart():
    query = parse_charge_session_query({"since": "2026-03-29T00:00", "until": "2026-03-30T00"})

    assert (query.filter.since, query.filter.until) == (1774738800.0, 1774821600.0)


def test_iso_with_zone_and_naive_iso_both_parse():
    query = parse_charge_session_query({"since": "2026-12-17T10:00:00Z", "until": "2026-12-17 12:00:00"})
    assert (query.filter.since, query.filter.until) == (1797501600.0, 1797505200.0)  # until is 12:00 Brussels = 11:00Z

    assert parse_charge_session_query({"since": "2026-12-17T10:00:00.5Z"}).filter.since == 1797501600.5


def test_the_tz_decides_how_a_naive_value_is_read():
    query = parse_charge_session_query({"since": "2026-12-17T10:00:00", "tz": "UTC"})

    assert query.filter.since == 1797501600.0


def test_csv_implies_quarters(monkeypatch):
    monkeypatch.setitem(charge_session_query.LIST_RENDERERS, "csv", render_list)

    assert parse_charge_session_query({"format": "csv"}).quarters is True


def test_the_detail_takes_only_format_csv_style_tz_since_and_until():
    query = parse_charge_session_detail_query(
        {"format": "json", "csv_style": "eu", "tz": "UTC", "since": "2026-12-17T10", "until": "2026-12-17T11"}
    )

    assert (query.format, query.csv_style, query.tz) == ("json", "eu", ZoneInfo("UTC"))
    assert (query.window.since, query.window.until) == (1797501600.0, 1797505200.0)
    assert parse_charge_session_detail_query({}).window == Window()
    bad = (
        {"limit": "5"},
        {"format": "xml"},
        {"tz": "Nope/Zone"},
        {"since": "2026-12-17"},
        {"since": "2026-12-17T11", "until": "2026-12-17T10"},
    )
    for params in bad:
        with pytest.raises(HttpError):
            parse_charge_session_detail_query(params)
