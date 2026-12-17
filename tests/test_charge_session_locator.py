import itertools
import time

import pytest
from monitor_events import charge_meter_values, charge_start, charge_stop, iso, store, withheld_start

from ocpp_2w_proxy.monitor import db
from ocpp_2w_proxy.monitor.charge_sessions.session_locator import (
    _STOP,
    MAX_SESSION_SECONDS,
    RECEIVE_SLACK_SECONDS,
    SessionFilter,
    anchor_query,
    find_anchor,
    find_anchors,
    late_start_query,
    load_sessions,
)
from ocpp_2w_proxy.monitor.gaps import Gap
from ocpp_2w_proxy.monitor.queries import InvalidCursor, ReadTooLarge, read_transaction
from ocpp_2w_proxy.monitor.rows import WriteBatch

T0 = 1_700_000_000.0
OTHER = "cp2"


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


def anchors(conn, **filters):
    with read_transaction(conn, time.thread_time):
        return find_anchors(conn, SessionFilter(**filters))


def load(conn, found, *, with_readings=True, now=T0 + 10 * 86400, **options):
    with read_transaction(conn, time.thread_time):
        return load_sessions(conn, found, with_readings=with_readings, now=now, **options)


def one_session(conn, exchange_id, **options):
    with read_transaction(conn, time.thread_time):
        anchor = find_anchor(conn, exchange_id)
    (session,) = load(conn, [anchor], **options)
    return session


def started_ats(conn, **filters):
    return [anchor.started_at - T0 for anchor in anchors(conn, **filters)[0]]


@pytest.fixture
def three_starts(put):
    put(charge_start(T0 + 100, wire="a", tx=1))
    put(charge_start(T0 + 200, wire="b", tx=2, connector=2))
    put(charge_start(T0 + 300, wire="c", tx=3, charger=OTHER))


# --- anchors -----------------------------------------------------------------------------


def test_anchors_come_back_newest_first(monitor_conn, three_starts):
    assert started_ats(monitor_conn) == [300.0, 200.0, 100.0]


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"charger": "cp"}, [200.0, 100.0]),
        ({"connector": 2}, [200.0]),
        ({"since": T0 + 200}, [300.0, 200.0, 100.0]),  # 100 is the last start on its connector before since
        ({"since": T0 + 250}, [300.0, 200.0, 100.0]),
        ({"until": T0 + 200}, [100.0]),
    ],
)
def test_anchor_filters(monitor_conn, three_starts, filters, expected):
    assert started_ats(monitor_conn, **filters) == expected


def test_since_carries_over_only_the_last_start_before_it_on_each_connector(monitor_conn, put):
    put(charge_start(T0 + 100, wire="a", tx=1))
    put(charge_start(T0 + 200, wire="b", tx=2))
    put(charge_start(T0 + 300, wire="c", tx=3))
    put(charge_start(T0 - MAX_SESSION_SECONDS, wire="d", tx=4, connector=2))

    assert started_ats(monitor_conn, since=T0 + 250) == [300.0, 200.0]


def test_since_carries_over_a_start_at_most_the_longest_session_before_it(monitor_conn, put):
    put(charge_start(T0, wire="a", tx=1))

    assert started_ats(monitor_conn, since=T0 + MAX_SESSION_SECONDS) == [0.0]
    assert started_ats(monitor_conn, since=T0 + MAX_SESSION_SECONDS + 1) == []


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_keyset_paging_visits_each_session_once(monitor_conn, three_starts, limit):
    seen, cursor = [], None
    while True:
        page, cursor = anchors(monitor_conn, limit=limit, before=cursor)
        seen += [anchor.started_at - T0 for anchor in page]
        if cursor is None:
            break

    assert seen == [300.0, 200.0, 100.0]


def test_an_invalid_cursor_is_refused(monitor_conn):
    with pytest.raises(InvalidCursor):
        anchors(monitor_conn, before="nonsense")


def test_a_withheld_start_is_not_a_session(monitor_conn, put):
    kept = put(charge_start(T0, wire="a"))
    withheld = put(withheld_start(T0 + 50))

    assert [anchor.exchange_id for anchor in anchors(monitor_conn)[0]] == [kept]
    with read_transaction(monitor_conn, time.thread_time):
        assert find_anchor(monitor_conn, withheld) is None


# --- attribution -------------------------------------------------------------------------


def test_a_reused_transaction_id_attributes_each_session_only_its_own_rows(monitor_conn, put):
    first = put(charge_start(T0, wire="s1"))
    put(charge_meter_values(T0 + 60, "m1", [(iso(T0 + 60), 1)]))
    put(charge_stop(T0 + 120, "p1", meter_stop=10))
    second = put(charge_start(T0 + 86400, wire="s2"))
    put(charge_meter_values(T0 + 86460, "m2", [(iso(T0 + 86460), 2)]))
    put(charge_stop(T0 + 86520, "p2", meter_stop=20))
    elsewhere = put(charge_start(T0 + 30, wire="s3", charger=OTHER))
    put(charge_meter_values(T0 + 90, "m3", [(iso(T0 + 90), 3)], charger=OTHER))
    put(charge_stop(T0 + 150, "p3", meter_stop=30, charger=OTHER))

    def owned(exchange_id):
        session = one_session(monitor_conn, exchange_id)
        return session.stop.started_at - T0, [mv.started_at - T0 for mv in session.meter_values]

    assert owned(first) == (120.0, [60.0])
    assert owned(second) == (86520.0, [86460.0])
    assert owned(elsewhere) == (150.0, [90.0])


def test_meter_values_without_a_transaction_id_belong_to_their_connector(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_meter_values(T0 + 60, "same", [(iso(T0 + 60), 1)], tx=None))
    put(charge_meter_values(T0 + 61, "other", [(iso(T0 + 61), 1)], tx=None, connector=2))

    session = one_session(monitor_conn, start)

    assert [mv.started_at - T0 for mv in session.meter_values] == [60.0]


def test_meter_values_shortly_after_the_stop_belong_to_the_session(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_stop(T0 + 100, "p", meter_stop=10))
    put(charge_meter_values(T0 + 300, "late", [(iso(T0 + 90), 1)]))
    put(charge_meter_values(T0 + 100 + RECEIVE_SLACK_SECONDS + 100, "later", [(iso(T0 + 95), 1)]))

    session = one_session(monitor_conn, start)

    assert [mv.started_at - T0 for mv in session.meter_values] == [300.0]


def test_a_stopped_session_loads_readings_only_when_asked(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_meter_values(T0 + 60, "m", [(iso(T0 + 60), 1)]))
    put(charge_stop(T0 + 100, "p", meter_stop=10))

    assert one_session(monitor_conn, start, with_readings=False).meter_values is None
    assert len(one_session(monitor_conn, start, with_readings=True).meter_values) == 1


def test_the_frames_of_a_start_are_the_chargers(monitor_conn, put):
    start = put(charge_start(T0))

    raw = one_session(monitor_conn, start).start

    assert [(frame.dir, frame.msg_type) for frame in raw.frames] == [("in", "call"), ("out", "result")]
    assert (raw.transaction_id, raw.connector_id, raw.id_tag, raw.incomplete) == (10216, 1, "***4F2A", False)


# --- running sessions --------------------------------------------------------------------


def test_a_running_session_has_no_stop_and_loads_its_readings_regardless(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_meter_values(T0 + 60, "m", [(iso(T0 + 60), 1)]))

    session = one_session(monitor_conn, start, with_readings=False)

    assert session.stop is None
    assert session.next_start_at is None
    assert len(session.meter_values) == 1


def test_a_later_start_on_the_same_connector_ends_the_running_window(monitor_conn, put):
    first = put(charge_start(T0, wire="a"))
    put(charge_meter_values(T0 + 60, "m1", [(iso(T0 + 60), 1)]))
    put(charge_start(T0 + 1000, wire="b", tx=2))
    put(charge_meter_values(T0 + 1060, "m2", [(iso(T0 + 1060), 2)], tx=None))

    session = one_session(monitor_conn, first)

    assert session.next_start_at == T0 + 1000
    assert [mv.started_at - T0 for mv in session.meter_values] == [60.0]


def test_a_running_session_listed_without_readings_loads_only_its_first_and_last_meter_values(monitor_conn, put):
    start = put(charge_start(T0))
    for n in range(6):
        put(charge_meter_values(T0 + 60 * (n + 1), f"m{n}", [(iso(T0 + 60 * (n + 1)), n)]))

    session = one_session(monitor_conn, start, with_readings=False, max_meter_frames=2)

    assert [mv.started_at - T0 for mv in session.meter_values] == [60.0, 360.0]


def test_a_missing_stop_listed_without_readings_also_loads_its_last_meter_values_naming_the_transaction(
    monitor_conn, put
):
    first = put(charge_start(T0, wire="a"))
    for n in range(4):
        put(charge_meter_values(T0 + 60 * (n + 1), f"m{n}", [(iso(T0 + 60 * (n + 1)), n)]))
    put(charge_meter_values(T0 + 600, "loose", [(iso(T0 + 600), 9)], tx=None))
    put(charge_start(T0 + 1000, wire="b", tx=2))

    session = one_session(monitor_conn, first, with_readings=False, max_meter_frames=3)

    assert [mv.started_at - T0 for mv in session.meter_values] == [60.0, 240.0, 600.0]


def test_a_running_session_with_a_single_meter_values_loads_it_once(monitor_conn, put):
    start = put(charge_start(T0))
    put(charge_meter_values(T0 + 60, "m", [(iso(T0 + 60), 1)]))

    session = one_session(monitor_conn, start, with_readings=False, max_meter_frames=1)

    assert [mv.started_at - T0 for mv in session.meter_values] == [60.0]


def test_a_running_session_with_readings_asked_for_still_loads_them_all(monitor_conn, put):
    start = put(charge_start(T0))
    for n in range(4):
        put(charge_meter_values(T0 + 60 * (n + 1), f"m{n}", [(iso(T0 + 60 * (n + 1)), n)]))

    assert len(one_session(monitor_conn, start, with_readings=True).meter_values) == 4


# --- reused transaction ids --------------------------------------------------------------


def test_a_missing_stop_is_not_taken_from_a_quick_next_session_with_the_same_transaction_id(monitor_conn, put):
    first = put(charge_start(T0, wire="a", tx=1))
    second = put(charge_start(T0 + 1000, wire="b", tx=1))
    put(charge_stop(T0 + 1120, "p", tx=1, meter_stop=10))

    assert one_session(monitor_conn, first).stop is None
    assert one_session(monitor_conn, second).stop.started_at == T0 + 1120


def test_meter_values_of_a_quick_next_session_with_the_same_transaction_id_are_not_the_stopped_ones(monitor_conn, put):
    first = put(charge_start(T0, wire="a", tx=1))
    put(charge_meter_values(T0 + 60, "m1", [(iso(T0 + 60), 1)], tx=1))
    put(charge_stop(T0 + 120, "p1", tx=1, meter_stop=10))
    put(charge_start(T0 + 180, wire="b", tx=1))
    put(charge_meter_values(T0 + 200, "m2", [(iso(T0 + 200), 11)], tx=1))

    session = one_session(monitor_conn, first)

    assert [mv.started_at - T0 for mv in session.meter_values] == [60.0]


def test_a_stop_received_just_after_a_next_session_with_another_transaction_id_is_kept(monitor_conn, put):
    first = put(charge_start(T0, wire="a", tx=1))
    put(charge_start(T0 + 1000, wire="b", tx=2))
    put(charge_stop(T0 + 1060, "p", tx=1, meter_stop=10))

    assert one_session(monitor_conn, first).stop.started_at == T0 + 1060


# --- gaps and budget ---------------------------------------------------------------------


def test_a_monitor_gap_during_the_session_is_flagged(monitor_conn, put):
    during = put(charge_start(T0, wire="a"))
    put(charge_stop(T0 + 100, "p", meter_stop=10))
    after = put(charge_start(T0 + 5000, wire="b", tx=2))
    put(charge_stop(T0 + 5100, "q", meter_stop=10, tx=2))
    db.write_batch(monitor_conn, WriteBatch(gaps=[Gap(charger_id="cp", from_at=T0 + 50, to_at=T0 + 60, dropped=3)]))

    assert one_session(monitor_conn, during).gap_overlap is True
    assert one_session(monitor_conn, after).gap_overlap is False


def test_more_meter_value_frames_than_the_budget_is_refused_and_the_transaction_closed(monitor_conn, put):
    start = put(charge_start(T0))
    for n in range(4):
        put(charge_meter_values(T0 + 10 + n, f"m{n}", [(iso(T0 + 10 + n), n)]))
    with read_transaction(monitor_conn, time.thread_time):
        anchor = find_anchor(monitor_conn, start)

    with pytest.raises(ReadTooLarge):
        load(monitor_conn, [anchor], max_meter_frames=3)
    assert not monitor_conn.in_transaction
    assert len(load(monitor_conn, [anchor], max_meter_frames=4)[0].meter_values) == 4


def test_the_frame_budget_is_shared_by_all_sessions_of_a_request(monitor_conn, put):
    for n, tx in enumerate((1, 2)):
        put(charge_start(T0 + n * 1000, wire=f"s{n}", tx=tx))
        put(charge_meter_values(T0 + n * 1000 + 10, f"m{n}", [(iso(T0 + n * 1000 + 10), 1)], tx=tx))
        put(charge_stop(T0 + n * 1000 + 20, f"p{n}", tx=tx, meter_stop=1))
    found, _ = anchors(monitor_conn)

    with pytest.raises(ReadTooLarge):
        load(monitor_conn, found, max_meter_frames=1)
    assert len(load(monitor_conn, found, max_meter_frames=2)) == 2


# --- query plans -------------------------------------------------------------------------


def plan(conn, sql, params):
    return " ".join(row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params))


def test_the_anchor_query_uses_the_partial_start_indexes(monitor_conn):
    sql, params = anchor_query(SessionFilter(charger="cp"))
    assert "exchanges_charger_starts" in plan(monitor_conn, sql, params)

    sql, params = anchor_query(SessionFilter())
    assert "exchanges_starts" in plan(monitor_conn, sql, params)


def test_the_since_filter_keeps_to_the_start_indexes(monitor_conn):
    sql, params = anchor_query(SessionFilter(since=T0))
    steps = plan(monitor_conn, sql, params)
    assert "SEARCH exchanges USING INDEX exchanges_starts" in steps
    assert "SEARCH n USING INDEX exchanges_charger_starts" in steps  # the later start on the connector


def test_the_late_start_query_uses_the_partial_start_indexes(monitor_conn):
    sql, params = late_start_query(SessionFilter(charger="cp"), T0)
    assert "exchanges_charger_starts" in plan(monitor_conn, sql, params)

    sql, params = late_start_query(SessionFilter(), T0)
    assert "exchanges_starts" in plan(monitor_conn, sql, params)


def test_the_stop_lookup_uses_the_transaction_index(monitor_conn):
    params = (1, "cp", 0.0, 1.0)

    assert "exchanges_transaction" in plan(monitor_conn, _STOP, params)
