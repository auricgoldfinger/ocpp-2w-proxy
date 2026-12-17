import itertools
import json
import time
from zoneinfo import ZoneInfo

import pytest
from monitor_events import charge_meter_values, charge_start, charge_stop, iso, store, withheld_start
from test_monitor_queries import clock_expiring_on_call

from ocpp_2w_proxy.monitor import db, payload_blob, queries
from ocpp_2w_proxy.monitor.charge_sessions import session_locator
from ocpp_2w_proxy.monitor.charge_sessions.charge_session_query import (
    ChargeSessionDetailQuery,
    ChargeSessionQuery,
    charge_session_detail,
    list_charge_sessions,
)
from ocpp_2w_proxy.monitor.charge_sessions.session_assembly import assemble
from ocpp_2w_proxy.monitor.charge_sessions.session_locator import SessionFilter, find_anchor, load_sessions
from ocpp_2w_proxy.monitor.gaps import Gap
from ocpp_2w_proxy.monitor.queries import ReadTooLarge, read_transaction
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


def test_a_long_running_session_is_listed_without_reading_every_meter_values(monitor_conn, put, monkeypatch):
    monkeypatch.setattr(session_locator, "MAX_METER_FRAMES", 3)
    start = put(charge_start(T0))
    for n in range(10):
        put(charge_meter_values(T0 + 60 * (n + 1), f"m{n}", [(iso(T0 + 60 * (n + 1)), 1_000_000 + 100 * (n + 1))]))

    rendered = list_charge_sessions(monitor_conn, ChargeSessionQuery(), now=T0 + 3600)

    (session,) = json.loads(rendered.body)["sessions"]
    assert session["session_id"] == str(start)
    assert session["energy_wh"] == 1000
    assert session["in_progress"] is True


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


def test_readings_with_a_non_integer_transaction_id_are_used_like_those_without_one(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_meter_values(T0 + 420, "m1", [(iso(T0 + 420), 1_001_000)], tx="10216"))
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


@pytest.mark.parametrize("meter_start", [float("nan"), float("inf"), "nan", "-Infinity"])
def test_a_non_finite_meter_start_counts_as_missing(monitor_conn, put, meter_start):
    start = put(charge_start(T0, meter_start=meter_start))
    put(charge_meter_values(T0 + 60, "m1", [(iso(T0 + 60), 1_000_100)]))
    put(charge_stop(T0 + 840, "p", meter_stop=1_000_900))

    listed = assembled(monitor_conn, start, quarters=False)
    detailed = assembled(monitor_conn, start)

    assert (listed.meter_start_wh, listed.energy_wh, listed.anomaly) == (None, None, True)
    assert (detailed.meter_start_wh, detailed.energy_wh, detailed.anomaly) == (1_000_100, 800, True)


@pytest.mark.parametrize("meter_stop", [float("nan"), float("-inf"), "inf"])
def test_a_non_finite_meter_stop_counts_as_missing(monitor_conn, put, meter_stop):
    start = put(charge_start(T0))
    put(charge_stop(T0 + 840, "p", meter_stop=meter_stop))

    for quarters in (False, True):
        session = assembled(monitor_conn, start, quarters=quarters)
        assert (session.meter_stop_wh, session.anomaly) == (None, True)


def test_registers_too_large_to_subtract_as_floats_are_listed(monitor_conn, put):
    start = put(charge_start(T0, meter_start=-1e308))
    put(charge_stop(T0 + 840, "p", meter_stop=1e308))

    assert assembled(monitor_conn, start, quarters=False).energy_wh == 2 * int(1e308)


def test_a_listing_with_a_non_finite_meter_start_still_renders(monitor_conn, put):
    put(charge_start(T0, meter_start=float("nan")))
    put(charge_stop(T0 + 840, "p", meter_stop=float("inf")))

    for quarters in (False, True):
        rendered = list_charge_sessions(monitor_conn, ChargeSessionQuery(quarters=quarters), now=T0 + 86400)
        (session,) = json.loads(rendered.body)["sessions"]
        assert session["energy_wh"] is None


# --- implausible charger clocks ------------------------------------------------------------


def test_a_start_stamped_in_1970_falls_back_to_the_receive_time(monitor_conn, put):
    start = put(charge_start(T0, timestamp="1970-01-01T00:00:00Z"))
    put(charge_meter_values(T0 + 420, "m1", [(iso(T0 + 420), 1_000_840)]))
    put(charge_stop(T0 + 1470, "p", meter_stop=1_002_940))

    session = assembled(monitor_conn, start)

    assert session.started_at == T0
    assert session.clock_suspect
    assert len(session.quarters) == 3
    assert session.energy_wh == 2940


def test_a_stop_stamped_years_ahead_falls_back_to_the_receive_time(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_stop(T0 + 1470, "p", meter_stop=1_002_940, timestamp="9999-12-31T23:59:59Z"))

    session = assembled(monitor_conn, start)

    assert session.stopped_at == T0 + 1470
    assert session.clock_suspect
    assert sum(energies(session)) == 2940
    rendered = charge_session_detail(monitor_conn, start, ChargeSessionDetailQuery(), now=T0 + 86400)
    assert len(json.loads(rendered.body)["quarters"]) == 3


def test_a_reading_stamped_far_ahead_of_its_receive_time_is_dropped(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_meter_values(T0 + 420, "m1", [(iso(T0 + 420), 1_000_840)]))
    put(charge_meter_values(T0 + 480, "m2", [("2090-01-01T00:00:00Z", 1_000_900)]))

    session = assembled(monitor_conn, start, now=T0 + 600)

    assert session.in_progress
    assert session.clock_suspect
    assert (session.energy_wh, energies(session)) == (840, [840])


def test_a_reading_queued_offline_for_a_day_is_kept(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_meter_values(T0 + 86400, "late", [(iso(T0 + 420), 1_000_840)]))
    put(charge_stop(T0 + 86460, "p", meter_stop=1_000_900, timestamp=iso(T0 + 840)))

    session = assembled(monitor_conn, start)

    assert session.energy_wh == 900
    assert sum(energies(session)) == 900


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


# --- the entry points and the JSON view ----------------------------------------------------


def listing(conn, *, now=T0 + 86400, **options):
    filter_options = {key: options.pop(key) for key in ("charger", "limit") if key in options}
    query = ChargeSessionQuery(filter=SessionFilter(**filter_options), **options)
    return json.loads(list_charge_sessions(conn, query, now=now).body)


def detail(conn, session_id, *, now=T0 + 86400):
    rendered = charge_session_detail(conn, session_id, ChargeSessionDetailQuery(), now=now)
    return None if rendered is None else json.loads(rendered.body)


def test_worked_example_detail_json(monitor_conn, put):
    start = put_worked_example(put)

    body = detail(monitor_conn, start)

    assert body["tz"] == "Europe/Brussels"
    assert body["session_id"] == str(start)
    assert body["started_at"] == "2026-12-17T10:07:00Z"
    assert body["energy_wh"] == 2940
    assert body["energy_kwh"] == 2.94
    assert (body["meter_start_wh"], body["meter_stop_wh"]) == (1_000_000, 1_002_940)
    assert [q["energy_wh"] for q in body["quarters"]] == [960, 1800, 180]
    first = body["quarters"][0]
    assert first["start"] == "2026-12-17T10:00:00Z"
    assert first["end"] == "2026-12-17T10:15:00Z"
    assert first["local_day"] == "2026-12-17"
    assert first["local_start"] == "2026-12-17T11:00:00+01:00"
    assert first["quality"] == "estimated"
    assert first["max_gap_s"] == 480.0


def test_listing_without_quarters_has_null_quarters_and_boolean_flags(monitor_conn, put):
    put_worked_example(put)

    body = listing(monitor_conn)

    (session,) = body["sessions"]
    assert session["quarters"] is None
    assert session["energy_wh"] == 2940
    assert body["next"] is None
    flags = ("in_progress", "stop_missing", "incomplete", "anomaly", "clock_suspect", "zone_assumed")
    assert all(isinstance(session[flag], bool) for flag in flags)


def test_listing_with_quarters_includes_them(monitor_conn, put):
    put_worked_example(put)

    (session,) = listing(monitor_conn, quarters=True)["sessions"]

    assert [q["energy_wh"] for q in session["quarters"]] == [960, 1800, 180]


def test_a_blocked_start_is_not_listed_and_has_no_detail(monitor_conn, put):
    start = put(charge_start(T0, status="Blocked"))

    assert listing(monitor_conn)["sessions"] == []
    assert detail(monitor_conn, start) is None


def test_a_withheld_session_is_not_listed(monitor_conn, put):
    put(withheld_start(T0))

    assert listing(monitor_conn)["sessions"] == []


def test_the_status_filter_separates_running_from_stopped(monitor_conn, put):
    stopped = put(charge_start(T0, wire="a", tx=1))
    put(charge_stop(T0 + 100, "p", tx=1, meter_stop=1_000_100))
    running = put(charge_start(T0 + 3600, wire="b", tx=2, connector=2))
    put(charge_meter_values(T0 + 3700, "mb", [(iso(T0 + 3700), 1_000_500)], tx=2, connector=2))

    def ids_of(status):
        return [s["session_id"] for s in listing(monitor_conn, status=status)["sessions"]]

    assert ids_of("running") == [str(running)]
    assert ids_of("stopped") == [str(stopped)]
    assert ids_of(None) == [str(running), str(stopped)]


def test_the_listing_leaves_out_sessions_that_charged_nothing(monitor_conn, put):
    empty = put(charge_start(T0, wire="a", tx=1))
    put(charge_stop(T0 + 100, "p", tx=1, meter_stop=1_000_000))
    charged = put(charge_start(T0 + 3600, wire="b", tx=2))
    put(charge_stop(T0 + 3700, "q", tx=2, meter_stop=1_000_100))

    ids = [s["session_id"] for s in listing(monitor_conn)["sessions"]]

    assert ids == [str(charged)]
    assert str(empty) not in ids


def put_idle_then_charging(put):
    """Start 10:07; the register stays at 1,000,000 Wh until 10:30, then rises to 1,000,700 Wh by the 10:44 stop."""
    start = put(charge_start(T0))
    idle = [T0 + 420, T0 + 540, T0 + 1320, T0 + 1380]  # 10:14, 10:16, 10:29, 10:30
    for n, at in enumerate(idle):
        put(charge_meter_values(at, f"m{n}", [(iso(at), 1_000_000)]))
    put(charge_meter_values(T0 + 1980, "m9", [(iso(T0 + 1980), 1_000_500)]))  # 10:40
    put(charge_stop(T0 + 2220, "p", meter_stop=1_000_700))
    return start


def test_the_listing_leaves_out_quarters_that_used_no_energy(monitor_conn, put):
    put_idle_then_charging(put)

    (session,) = listing(monitor_conn, quarters=True)["sessions"]

    assert [q["start"] for q in session["quarters"]] == ["2026-12-17T10:30:00Z"]
    assert [q["energy_wh"] for q in session["quarters"]] == [700]
    assert session["energy_wh"] == 700


def test_the_detail_leaves_out_quarters_that_used_no_energy(monitor_conn, put):
    start = put_idle_then_charging(put)

    body = detail(monitor_conn, start)

    assert [q["energy_wh"] for q in body["quarters"]] == [700]


def test_the_listing_pages_with_a_cursor(monitor_conn, put):
    for n in range(3):
        put(charge_start(T0 + n * 100, wire=f"s{n}", tx=n + 1))
        put(charge_stop(T0 + n * 100 + 50, f"p{n}", tx=n + 1, meter_stop=1_000_100))

    page = listing(monitor_conn, limit=2)

    assert len(page["sessions"]) == 2
    assert page["next"] is not None


def test_a_detail_of_an_unknown_session_is_none(monitor_conn):
    assert detail(monitor_conn, 12345) is None


def test_the_dst_night_has_four_local_labels_with_two_offsets(monitor_conn, put):
    begin = 1_792_888_200.0  # 2026-10-25T00:30:00Z
    start = put(charge_start(begin))
    put(charge_stop(begin + 3600, "p", meter_stop=1_004_000))

    labels = [q["local_start"][11:] for q in detail(monitor_conn, start)["quarters"]]

    assert labels == ["02:30:00+02:00", "02:45:00+02:00", "02:00:00+01:00", "02:15:00+01:00"]
    assert len({label[-6:] for label in labels}) == 2


def test_the_tz_parameter_only_changes_the_local_labels(monitor_conn, put):
    start = put_worked_example(put)
    query = ChargeSessionDetailQuery(tz=ZoneInfo("UTC"))

    body = json.loads(charge_session_detail(monitor_conn, start, query, now=T0 + 86400).body)

    assert body["tz"] == "UTC"
    assert body["quarters"][0]["local_start"] == "2026-12-17T10:00:00+00:00"
    assert body["quarters"][0]["start"] == "2026-12-17T10:00:00Z"


def test_brussels_zone_data_is_available():
    assert ZoneInfo("Europe/Brussels").key == "Europe/Brussels"


def test_decoding_does_not_count_against_the_time_limit(monitor_conn, put, monkeypatch):
    put_worked_example(put)
    query = ChargeSessionQuery(quarters=True)
    expected = list_charge_sessions(monitor_conn, query, now=T0 + 86400)
    monkeypatch.setattr(queries, "_PROGRESS_STEPS", 1)
    clock = clock_expiring_on_call(monkeypatch, payload_blob, "decode")

    assert list_charge_sessions(monitor_conn, query, now=T0 + 86400, clock=clock) == expected


def test_too_many_meter_frames_propagate_as_read_too_large(monitor_conn, put, monkeypatch):
    put(charge_start(T0))
    for n in range(3):
        put(charge_meter_values(T0 + 10 + n, f"m{n}", [(iso(T0 + 10 + n), 1_000_000 + n)]))
    monkeypatch.setattr(session_locator, "MAX_METER_FRAMES", 1)

    with pytest.raises(ReadTooLarge):
        list_charge_sessions(monitor_conn, ChargeSessionQuery(quarters=True), now=T0 + 86400)
