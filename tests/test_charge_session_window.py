"""since/until select the sessions overlapping the period and report only the part inside it."""

import itertools
import json
import time

import pytest
from monitor_events import charge_meter_values, charge_start, charge_stop, iso, store

from ocpp_2w_proxy.monitor.charge_sessions import session_locator
from ocpp_2w_proxy.monitor.charge_sessions.charge_session_query import (
    ChargeSessionDetailQuery,
    ChargeSessionQuery,
    charge_session_detail,
    list_charge_sessions,
)
from ocpp_2w_proxy.monitor.charge_sessions.charger_time import iso_utc
from ocpp_2w_proxy.monitor.charge_sessions.session_locator import SessionFilter, find_anchor, load_sessions
from ocpp_2w_proxy.monitor.charge_sessions.session_window import Window
from ocpp_2w_proxy.monitor.queries import ReadTooLarge, read_transaction

DAY = 1_797_465_600.0  # 2026-12-17T00:00:00Z
HOUR = 3600.0
WH_PER_HOUR = 1000


@pytest.fixture
def put(monitor_conn):
    ids = itertools.count(1).__next__

    def put(events):
        exchange_id = ids()
        store(monitor_conn, exchange_id, events)
        return exchange_id

    return put


def put_hourly_session(put, start_at, hours, *, stopped=True, tx=1, wire="s"):
    """A session charging 1 kWh an hour, with a reading every hour, from ``start_at`` for ``hours`` hours."""
    start = put(charge_start(start_at, wire=f"{wire}-start", tx=tx, meter_start=0))
    for hour in range(1, hours):
        at = start_at + hour * HOUR
        put(charge_meter_values(at, f"{wire}-m{hour}", [(iso(at), hour * WH_PER_HOUR)], tx=tx))
    if stopped:
        put(charge_stop(start_at + hours * HOUR, f"{wire}-stop", tx=tx, meter_stop=hours * WH_PER_HOUR))
    return start


def put_session_queued_over_midnight(put):
    """A session the charger started at 23:30 while offline until 01:00: its Start and the readings up to 01:00
    arrive just after 01:00. It charges 2 kWh before midnight and 2 kWh after."""
    start = put(charge_start(DAY + HOUR, wire="q-start", tx=7, meter_start=0, timestamp=iso(DAY - 1800)))
    queued = [
        (DAY - 900, 1000),
        (DAY, 2000),
        (DAY + 900, 2250),
        (DAY + 1800, 2500),
        (DAY + 2700, 2750),
        (DAY + HOUR, 3000),
    ]
    for n, (at, wh) in enumerate(queued, start=1):
        put(charge_meter_values(DAY + HOUR + n, f"q-m{n}", [(iso(at), wh)], tx=7))
    put(charge_stop(DAY + 2 * HOUR, "q-stop", tx=7, meter_stop=4000))
    return start


def listing(conn, *, now, quarters=False, **window):
    query = ChargeSessionQuery(filter=SessionFilter(**window), quarters=quarters)
    return json.loads(list_charge_sessions(conn, query, now=now).body)["sessions"]


def detail(conn, session_id, *, now, **window):
    query = ChargeSessionDetailQuery(window=Window(**window))
    return json.loads(charge_session_detail(conn, session_id, query, now=now).body)


def test_a_session_running_through_the_period_counts_only_the_part_inside_it(monitor_conn, put):
    put_hourly_session(put, DAY - 12 * HOUR, 72)

    (session,) = listing(monitor_conn, now=DAY + 5 * 86400, since=DAY, until=DAY + 24 * HOUR)

    assert session["clipped"] is True
    assert session["energy_wh"] == 24 * WH_PER_HOUR
    assert (session["covered_from"], session["covered_to"]) == (iso_utc(DAY), iso_utc(DAY + 24 * HOUR))
    assert session["quarters"] is None
    assert (session["meter_start_wh"], session["meter_stop_wh"]) == (0, 72 * WH_PER_HOUR)


def test_the_quarters_of_a_clipped_session_are_those_inside_the_period(monitor_conn, put):
    put_hourly_session(put, DAY - 12 * HOUR, 72)

    (session,) = listing(monitor_conn, now=DAY + 5 * 86400, quarters=True, since=DAY, until=DAY + 2 * HOUR)

    assert [q["start"] for q in session["quarters"]] == [iso_utc(DAY + n * 900) for n in range(8)]
    assert [q["energy_wh"] for q in session["quarters"]] == [250] * 8
    assert session["energy_wh"] == 2000


def test_a_quarter_straddling_a_bound_counts_in_full(monitor_conn, put):
    put_hourly_session(put, DAY - 12 * HOUR, 72)

    (session,) = listing(monitor_conn, now=DAY + 5 * 86400, quarters=True, since=DAY + 600, until=DAY + HOUR + 60)

    assert [q["start"] for q in session["quarters"]] == [iso_utc(DAY + n * 900) for n in range(5)]
    assert session["energy_wh"] == 1250
    assert (session["covered_from"], session["covered_to"]) == (iso_utc(DAY), iso_utc(DAY + HOUR + 900))


def test_a_session_inside_the_period_is_not_clipped(monitor_conn, put):
    put_hourly_session(put, DAY + HOUR, 3)

    (session,) = listing(monitor_conn, now=DAY + 86400, since=DAY, until=DAY + 86400)

    assert session["clipped"] is False
    assert session["energy_wh"] == 3 * WH_PER_HOUR


def test_a_session_over_before_since_is_not_listed(monitor_conn, put):
    put_hourly_session(put, DAY - 5 * HOUR, 3)

    assert listing(monitor_conn, now=DAY + 86400, since=DAY) == []


def test_a_running_session_started_before_since_is_listed_from_since(monitor_conn, put):
    put_hourly_session(put, DAY - 10 * HOUR, 13, stopped=False)  # last reading at DAY + 2h

    (session,) = listing(monitor_conn, now=DAY + 2 * HOUR + 60, since=DAY)

    assert session["in_progress"] is True
    assert session["clipped"] is True
    assert session["energy_wh"] == 2 * WH_PER_HOUR
    assert session["covered_from"] == iso_utc(DAY)


def test_only_the_readings_of_the_period_and_one_on_each_side_are_loaded(monitor_conn, put):
    start = put_hourly_session(put, DAY - 12 * HOUR, 72)
    window = Window(DAY, DAY + 24 * HOUR)

    with read_transaction(monitor_conn, time.thread_time):
        anchor = find_anchor(monitor_conn, start)
        (raw,) = load_sessions(monitor_conn, [anchor], with_readings=False, now=DAY + 5 * 86400, window=window)

    received = [exchange.started_at for exchange in raw.meter_values]
    assert received == [DAY - HOUR + n * HOUR for n in range(27)]  # 25 inside, one before and one after


def test_the_detail_of_a_long_session_can_be_read_in_parts(monitor_conn, put, monkeypatch):
    start = put_hourly_session(put, DAY, 72)
    monkeypatch.setattr(session_locator, "MAX_METER_FRAMES", 30)
    now = DAY + 5 * 86400

    with pytest.raises(ReadTooLarge):
        detail(monitor_conn, start, now=now)
    parts = [detail(monitor_conn, start, now=now, since=DAY + d * 86400, until=DAY + (d + 1) * 86400) for d in range(3)]

    assert [part["energy_wh"] for part in parts] == [24 * WH_PER_HOUR] * 3
    assert all(part["clipped"] for part in parts)


def test_a_session_received_after_until_is_cut_with_its_queued_readings(monitor_conn, put):
    start = put_session_queued_over_midnight(put)

    before = detail(monitor_conn, start, now=DAY + 86400, until=DAY)
    after = detail(monitor_conn, start, now=DAY + 86400, since=DAY)

    assert [q["energy_wh"] for q in before["quarters"]] == [1000, 1000]
    assert (before["energy_wh"], after["energy_wh"]) == (2000, 2000)


def test_a_session_queued_over_the_period_end_is_split_between_both_periods(monitor_conn, put):
    put_session_queued_over_midnight(put)
    now = DAY + 86400

    (before,) = listing(monitor_conn, now=now, quarters=True, since=DAY - 86400, until=DAY)
    (after,) = listing(monitor_conn, now=now, quarters=True, since=DAY, until=DAY + 86400)

    assert [q["start"] for q in before["quarters"]] == [iso_utc(DAY - 1800), iso_utc(DAY - 900)]
    assert (before["energy_wh"], after["energy_wh"]) == (2000, 2000)
    assert before["clipped"] and after["clipped"]


def test_a_session_received_and_started_after_until_is_not_listed(monitor_conn, put):
    put_hourly_session(put, DAY + HOUR, 2)

    assert listing(monitor_conn, now=DAY + 86400, until=DAY) == []


def test_a_late_start_is_listed_on_the_first_page_only(monitor_conn, put):
    put_session_queued_over_midnight(put)
    put_hourly_session(put, DAY - 6 * HOUR, 1, tx=2, wire="a")
    put_hourly_session(put, DAY - 4 * HOUR, 1, tx=3, wire="b")
    query = ChargeSessionQuery(filter=SessionFilter(until=DAY, limit=1))

    first = json.loads(list_charge_sessions(monitor_conn, query, now=DAY + 86400).body)
    second_query = ChargeSessionQuery(filter=SessionFilter(until=DAY, limit=1, before=first["next"]))
    second = json.loads(list_charge_sessions(monitor_conn, second_query, now=DAY + 86400).body)

    assert [s["transaction_id"] for s in first["sessions"]] == [7, 3]
    assert [s["transaction_id"] for s in second["sessions"]] == [2]
