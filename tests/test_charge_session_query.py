import itertools
import time

import pytest
from monitor_events import charge_meter_values, charge_start, charge_stop, iso, store, withheld_start

from ocpp_2w_proxy.monitor import db
from ocpp_2w_proxy.monitor.charge_sessions.session_assembly import assemble
from ocpp_2w_proxy.monitor.charge_sessions.session_locator import find_anchor, load_sessions
from ocpp_2w_proxy.monitor.gaps import Gap
from ocpp_2w_proxy.monitor.queries import read_transaction
from ocpp_2w_proxy.monitor.rows import WriteBatch

DAY = 1_797_465_600.0  # 2026-12-17T00:00:00Z
T0 = DAY + 10 * 3600 + 7 * 60  # 10:07:00Z


@pytest.fixture
def ids():
    return itertools.count(1).__next__


@pytest.fixture
def put(monitor_conn, ids):
    """Stores one exchange of ``events`` and returns its exchange id."""

    def put(events):
        exchange_id = ids()
        store(monitor_conn, exchange_id, events)
        return exchange_id

    return put


def assembled(conn, exchange_id, *, quarters=True, now=T0 + 86400):
    with read_transaction(conn, time.thread_time):
        anchor = find_anchor(conn, exchange_id)
        if anchor is None:
            return None
        (raw,) = load_sessions(conn, [anchor], with_readings=quarters, now=now)
    return assemble(raw, with_quarters=quarters, now=now)


def put_worked_example(put, **changes):
    """Start 10:07:00 at 1,000,000 Wh; readings 10:14 and 10:22; stop 10:31:30 at 1,002,940 Wh."""
    start = put(charge_start(T0, **changes))
    put(charge_meter_values(T0 + 420, "m1", [(iso(T0 + 420), 1_000_840)]))
    put(charge_meter_values(T0 + 900, "m2", [(iso(T0 + 900), 1_001_800)]))
    put(charge_stop(T0 + 1470, "p", meter_stop=1_002_940))
    return start


def energies(session):
    return [quarter.energy_wh for quarter in session.quarters]


# --- worked example ------------------------------------------------------------------------


def test_worked_example_splits_into_three_quarters(monitor_conn, put):
    session = assembled(monitor_conn, put_worked_example(put))

    assert energies(session) == [960, 1800, 180]
    assert session.energy_wh == 2940
    assert (session.meter_start_wh, session.meter_stop_wh) == (1_000_000, 1_002_940)
    assert (session.started_at, session.stopped_at, session.stop_reason) == (T0, T0 + 1470, "Local")
    assert (session.covered_from, session.covered_to) == (T0, T0 + 1470)
    assert session.clock_skew_s == 0.0


def test_listing_without_quarters_has_the_energy_from_the_two_registers(monitor_conn, put):
    session = assembled(monitor_conn, put_worked_example(put), quarters=False)

    assert session.quarters is None
    assert session.energy_wh == 2940
    assert (session.covered_from, session.covered_to) == (T0, T0 + 1470)
    flags = (
        session.in_progress,
        session.stop_missing,
        session.incomplete,
        session.anomaly,
        session.clock_suspect,
        session.zone_assumed,
    )
    assert all(isinstance(flag, bool) for flag in flags)
    assert not any(flags)


def test_a_negative_register_difference_has_no_energy_and_is_an_anomaly(monitor_conn, put):
    start = put(charge_start(T0, meter_start=500))
    put(charge_stop(T0 + 60, "p", meter_stop=100))

    session = assembled(monitor_conn, start, quarters=False)

    assert session.energy_wh is None
    assert session.anomaly


# --- exclusions ----------------------------------------------------------------------------


def test_a_start_the_primary_did_not_accept_is_excluded(monitor_conn, put):
    start = put(charge_start(T0, status="Blocked"))

    assert assembled(monitor_conn, start) is None


def test_a_withheld_start_is_not_a_session(monitor_conn, put):
    withheld = put(withheld_start(T0))

    assert assembled(monitor_conn, withheld) is None


# --- readings ------------------------------------------------------------------------------


def test_readings_reported_per_phase_only_are_summed(monitor_conn, put):
    phases = [
        {"value": str(wh), "measurand": "Energy.Active.Import.Register", "unit": "Wh", "phase": phase}
        for phase, wh in (("L1", 300_000), ("L2", 400_000), ("L3", 301_000))
    ]
    start = put(charge_start(T0))
    put(charge_meter_values(T0 + 420, "m1", [(iso(T0 + 420), phases)]))
    put(charge_stop(T0 + 840, "p", meter_stop=1_002_000))

    session = assembled(monitor_conn, start)

    assert session.energy_wh == 2000
    assert sum(energies(session)) == 2000


def test_transaction_data_of_the_stop_is_used_as_readings(monitor_conn, put):
    data = [{"timestamp": iso(T0 + 420), "sampledValue": [{"value": "1000840", "unit": "Wh"}]}]
    start = put(charge_start(T0))
    put(charge_stop(T0 + 1470, "p", meter_stop=1_002_940, transaction_data=data))

    session = assembled(monitor_conn, start)

    assert energies(session) == [960, 1800, 180]


def test_connector_zero_readings_are_dropped(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_meter_values(T0 + 420, "m1", [(iso(T0 + 420), 9_999_999)], connector=0))
    put(charge_stop(T0 + 840, "p", meter_stop=1_001_000))

    assert sum(energies(assembled(monitor_conn, start))) == 1000


def test_each_session_keeps_its_own_energy_when_the_transaction_id_is_reused_days_apart(monitor_conn, put):
    # queries.session_summary filters on the transaction id alone and would merge these two sessions.
    first = put(charge_start(T0, wire="a", tx=7))
    put(charge_meter_values(T0 + 420, "m1", [(iso(T0 + 420), 1_000_840)], tx=7))
    put(charge_stop(T0 + 840, "p", tx=7, meter_stop=1_001_680))
    later = T0 + 3 * 86400
    second = put(charge_start(later, wire="b", tx=7, meter_start=5_000_000))
    put(charge_meter_values(later + 420, "m2", [(iso(later + 420), 5_000_420)], tx=7))
    put(charge_stop(later + 840, "q", tx=7, meter_stop=5_000_840))

    assert assembled(monitor_conn, first).energy_wh == 1680
    assert assembled(monitor_conn, second).energy_wh == 840


# --- running and missing stop --------------------------------------------------------------


def test_a_session_without_stop_or_next_start_is_in_progress(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_meter_values(T0 + 420, "m1", [(iso(T0 + 420), 1_000_840)]))

    session = assembled(monitor_conn, start, now=T0 + 600)

    assert session.in_progress
    assert not session.stop_missing
    assert session.stopped_at is None
    assert session.energy_wh == 840


def test_a_later_start_marks_the_missing_stop_and_ignores_later_readings_without_transaction_id(monitor_conn, put):
    start = put(charge_start(T0, wire="a", tx=1))
    put(charge_meter_values(T0 + 420, "m1", [(iso(T0 + 420), 1_000_840)], tx=1))
    put(charge_meter_values(T0 + 1500, "m2", [(iso(T0 + 1500), 1_003_000)], tx=None))  # after the last matching one
    put(charge_start(T0 + 3600, wire="b", tx=2))

    session = assembled(monitor_conn, start)

    assert session.stop_missing
    assert not session.in_progress
    assert energies(session) == [840]


def test_readings_without_transaction_id_inside_the_window_are_used(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_meter_values(T0 + 420, "m1", [(iso(T0 + 420), 1_001_000)], tx=None))
    put(charge_meter_values(T0 + 3000, "m2", [(iso(T0 + 3000), 1_009_000)], tx=None))  # after the stop
    put(charge_stop(T0 + 840, "p", meter_stop=1_001_680))

    assert energies(assembled(monitor_conn, start)) == [1097, 583]


# --- missing meterStart --------------------------------------------------------------------


def test_the_earliest_reading_becomes_the_baseline_when_meter_start_is_missing(monitor_conn, put):
    start = put(charge_start(T0, meter_start=None))
    put(charge_meter_values(T0 + 60, "m1", [(iso(T0 + 60), 1_000_100)]))
    put(charge_stop(T0 + 840, "p", meter_stop=1_000_900))

    session = assembled(monitor_conn, start)

    assert session.meter_start_wh == 1_000_100
    assert session.energy_wh == 800
    assert session.anomaly


def test_missing_meter_start_without_readings_has_no_energy(monitor_conn, put):
    start = put(charge_start(T0, meter_start=None))

    session = assembled(monitor_conn, start)

    assert session.energy_wh is None
    assert session.quarters == ()
    assert session.anomaly


# --- flags ---------------------------------------------------------------------------------


def test_a_monitor_gap_during_the_session_marks_it_incomplete(monitor_conn, put):
    start = put_worked_example(put)
    db.write_batch(monitor_conn, WriteBatch(gaps=[Gap(charger_id="cp", from_at=T0 + 100, to_at=T0 + 110, dropped=3)]))

    assert assembled(monitor_conn, start).incomplete


def test_a_ten_minute_clock_skew_makes_the_clock_suspect(monitor_conn, put):
    start = put(charge_start(T0, timestamp=iso(T0 - 600)))
    put(charge_stop(T0 + 840, "p", meter_stop=1_001_000, timestamp=iso(T0 + 240)))

    session = assembled(monitor_conn, start)

    assert session.clock_skew_s == 600.0
    assert session.clock_suspect


def test_an_unusable_timestamp_falls_back_to_the_receive_time_and_is_suspect(monitor_conn, put):
    start = put(charge_start(T0, timestamp="yesterday"))

    session = assembled(monitor_conn, start)

    assert session.started_at == T0
    assert session.clock_suspect
    assert session.clock_skew_s is None


def test_a_timestamp_without_zone_is_read_as_utc_and_flagged(monitor_conn, put):
    start = put(charge_start(T0, timestamp="2026-12-17T10:07:00"))

    session = assembled(monitor_conn, start)

    assert session.started_at == T0
    assert session.zone_assumed


# --- DST -----------------------------------------------------------------------------------


def test_a_session_over_the_autumn_dst_change_has_four_distinct_local_quarters(monitor_conn, put):
    begin = 1_792_888_200.0  # 2026-10-25T00:30:00Z, 02:30 in Brussels (+02:00)
    start = put(charge_start(begin))
    put(charge_stop(begin + 3600, "p", meter_stop=1_004_000))

    session = assembled(monitor_conn, start)

    assert [quarter.start for quarter in session.quarters] == [begin + 900 * n for n in range(4)]
    assert energies(session) == [1000] * 4
