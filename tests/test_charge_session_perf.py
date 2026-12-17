"""Charge-session reads stay inside the read time limit, and bounded by the meter-frame budget.

The default suite checks a realistic store (20 sessions of 240 three-phase MeterValues) against the real CPU-time
limit, and that a lowered frame budget refuses the same read. ``-m perf`` times decoding a full budget of frames.
"""

import itertools
import json
import time

import pytest
from monitor_events import charge_meter_values, charge_start, charge_stop, iso, store

from ocpp_2w_proxy.monitor.charge_sessions import session_locator
from ocpp_2w_proxy.monitor.charge_sessions.charge_session_query import ChargeSessionQuery, list_charge_sessions
from ocpp_2w_proxy.monitor.charge_sessions.session_locator import MAX_METER_FRAMES, SessionFilter
from ocpp_2w_proxy.monitor.queries import ReadTooLarge

T0 = 1_797_501_600.0  # 2026-12-17T10:00:00Z
READING_EVERY_S = 15
SESSION_SPACING_S = 4 * 3600
WH_PER_READING = 60
DECODE_SECONDS_AT_MOST = 0.5
FULL_PAGE_SESSIONS = 200  # the largest page
FULL_PAGE_READINGS = MAX_METER_FRAMES // FULL_PAGE_SESSIONS - 1  # just under the frame budget


def three_phase(register_wh: int) -> list[dict]:
    """What a three-phase charger sends per reading: the register plus voltage, current and power per phase."""
    sampled = [{"value": str(register_wh), "measurand": "Energy.Active.Import.Register", "unit": "Wh"}]
    for phase in ("L1", "L2", "L3"):
        sampled += [
            {"value": "231.4", "measurand": "Voltage", "unit": "V", "phase": f"{phase}-N"},
            {"value": "15.98", "measurand": "Current.Import", "unit": "A", "phase": phase},
            {"value": "3698.5", "measurand": "Power.Active.Import", "unit": "W", "phase": phase},
        ]
    return sampled


def store_sessions(conn, sessions: int, readings: int) -> None:
    """Complete sessions of one charger, each with ``readings`` MeterValues frames, one reading every 15 s."""
    ids = itertools.count(1)
    for session in range(sessions):
        started, wire, tx = T0 + session * SESSION_SPACING_S, f"s{session}", 1000 + session
        store(conn, next(ids), charge_start(started, wire=wire, tx=tx, meter_start=0))
        for reading in range(1, readings + 1):
            at = started + reading * READING_EVERY_S
            samples = [(iso(at), three_phase(reading * WH_PER_READING))]
            store(conn, next(ids), charge_meter_values(at, f"{wire}m{reading}", samples, tx=tx))
        ended = started + (readings + 1) * READING_EVERY_S
        store(conn, next(ids), charge_stop(ended, wire, tx=tx, meter_stop=(readings + 1) * WH_PER_READING))


def list_with_quarters(conn, sessions: int) -> bytes:
    query = ChargeSessionQuery(filter=SessionFilter(limit=sessions), quarters=True)
    return list_charge_sessions(conn, query, now=T0 + (sessions + 1) * SESSION_SPACING_S).body


@pytest.fixture
def realistic_store(monitor_conn):
    store_sessions(monitor_conn, sessions=20, readings=240)
    return monitor_conn


def test_a_realistic_page_stays_inside_the_read_time_limit_and_its_quarters_add_up(realistic_store):
    body = json.loads(list_with_quarters(realistic_store, sessions=20))

    assert len(body["sessions"]) == 20
    for session in body["sessions"]:
        assert session["energy_wh"] == 241 * WH_PER_READING
        assert sum(quarter["energy_wh"] for quarter in session["quarters"]) == session["energy_wh"]


def test_a_lowered_frame_budget_refuses_the_same_read(realistic_store, monkeypatch):
    monkeypatch.setattr(session_locator, "MAX_METER_FRAMES", 4000)

    with pytest.raises(ReadTooLarge):
        list_with_quarters(realistic_store, sessions=20)


@pytest.mark.perf
def test_decoding_a_full_frame_budget_takes_at_most_half_a_second_of_cpu(monitor_conn):
    """The largest page at just under MAX_METER_FRAMES.

    Measured: 0.36-0.45 s of thread time (SQL, decode, allocation and JSON), up to 0.65 s on a loaded machine.
    """
    store_sessions(monitor_conn, FULL_PAGE_SESSIONS, FULL_PAGE_READINGS)

    started = time.thread_time()
    list_with_quarters(monitor_conn, sessions=FULL_PAGE_SESSIONS)
    elapsed = time.thread_time() - started

    print(f"decoded {FULL_PAGE_SESSIONS * FULL_PAGE_READINGS} frames in {elapsed:.3f} s of thread time")
    assert elapsed <= DECODE_SECONDS_AT_MOST
