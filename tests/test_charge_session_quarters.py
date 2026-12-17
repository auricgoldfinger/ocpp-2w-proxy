import random
from datetime import UTC, datetime

import pytest

from ocpp_2w_proxy.monitor.charge_sessions.quarter_allocation import MAX_SPAN_SECONDS, MeterPoint, allocate


def at(hour: int, minute: int, second: int = 0) -> float:
    return datetime(2026, 12, 17, hour, minute, second, tzinfo=UTC).timestamp()


def point(hour: int, minute: int, wh: float, second: int = 0) -> MeterPoint:
    return MeterPoint(at(hour, minute, second), wh)


def energies(result):
    return [q.energy_wh for q in result.quarters]


def test_worked_example():
    result = allocate(
        point(10, 7, 1_000_000),
        [point(10, 14, 1_000_840), point(10, 22, 1_001_800)],
        point(10, 31, 1_002_940, second=30),
    )

    assert result.energy_wh == 2940
    assert energies(result) == [960, 1800, 180]
    assert [q.measured for q in result.quarters] == [False, False, False]
    assert [q.max_gap_s for q in result.quarters] == [480, 570, 570]
    assert [(q.covered_from, q.covered_to) for q in result.quarters] == [
        (at(10, 7), at(10, 15)),
        (at(10, 15), at(10, 30)),
        (at(10, 30), at(10, 31, 30)),
    ]
    assert [q.start for q in result.quarters] == [at(10, 0), at(10, 15), at(10, 30)]
    assert (result.covered_from, result.covered_to) == (at(10, 7), at(10, 31, 30))
    assert not result.anomaly


def test_dense_readings_are_measured():
    readings = [point(10, minute, minute * 100) for minute in range(1, 30)]

    result = allocate(point(10, 0, 0), readings, point(10, 30, 3000))

    assert energies(result) == [1500, 1500]
    assert all(q.measured and q.max_gap_s == 60 for q in result.quarters)


def test_tie_goes_to_the_earlier_quarter():
    assert energies(allocate(point(10, 10, 0), [], point(10, 20, 1001))) == [501, 500]


def test_thirds_add_up():
    assert energies(allocate(point(10, 0, 0), [], point(10, 45, 1000))) == [334, 333, 333]


def test_stop_on_a_boundary_adds_no_empty_quarter():
    result = allocate(point(10, 0, 0), [], point(10, 15, 500))

    assert energies(result) == [500]


def test_flat_middle_quarter_is_listed_with_zero():
    readings = [point(10, 14, 500), point(10, 31, 500)]

    result = allocate(point(10, 0, 0), readings, point(10, 45, 1000))

    assert energies(result)[1] == 0
    assert len(result.quarters) == 3


def test_uneven_splits_are_deterministic():
    readings = [point(10, 7 * n, 0) for n in range(1, 4)]
    args = (point(10, 0, 0), readings, point(10, 28, 1000))

    assert allocate(*args) == allocate(*args)


def test_running_session_stops_at_the_last_reading():
    result = allocate(point(10, 0, 0), [point(10, 14, 840)], None)

    assert energies(result) == [840]
    assert result.quarters[0].covered_to == at(10, 14)
    assert result.energy_wh == 840


def test_a_span_beyond_any_session_has_the_energy_without_quarters():
    start = MeterPoint(0.0, 1_000)  # a charger clock reset to 1970
    stop = MeterPoint(at(10, 0), 3_000)

    result = allocate(start, [], stop)

    assert stop.at - start.at > MAX_SPAN_SECONDS
    assert (result.energy_wh, result.quarters, result.anomaly) == (2_000, (), True)


def test_a_running_session_with_a_reading_far_in_the_future_has_no_quarters():
    result = allocate(point(10, 0, 0), [point(10, 14, 840), MeterPoint(253_402_300_000.0, 900)], None)

    assert (result.energy_wh, result.quarters, result.anomaly) == (900, (), True)


def test_registers_too_large_to_subtract_as_floats_still_give_an_exact_energy():
    result = allocate(point(10, 0, -1e308), [], point(10, 30, 1e308))

    assert result.energy_wh == 2 * int(1e308)
    assert sum(energies(result)) == result.energy_wh


def test_running_session_without_readings_has_no_energy():
    result = allocate(point(10, 0, 0), [], None)

    assert result.energy_wh == 0
    assert result.quarters == ()
    assert not result.anomaly


@pytest.mark.parametrize(
    "reading",
    [
        point(9, 59, 10),  # before the start
        point(10, 31, 600),  # after the stop
        point(10, 0, 5),  # at the start with another value
        point(10, 30, 900),  # at the stop with another value
        point(10, 20, 2000),  # above the stop value
    ],
)
def test_dropped_readings_set_anomaly(reading):
    result = allocate(point(10, 0, 0), [reading], point(10, 30, 1000))

    assert result.anomaly
    assert energies(result) == [500, 500]
    assert sum(energies(result)) == result.energy_wh == 1000


def test_reading_below_the_previous_one_is_dropped():
    readings = [point(10, 10, 400), point(10, 20, 300)]

    result = allocate(point(10, 0, 0), readings, point(10, 30, 1000))

    assert result.anomaly
    assert sum(energies(result)) == 1000


def test_second_reading_at_the_same_time_replaces_the_first():
    readings = [point(10, 10, 300), point(10, 10, 400)]

    result = allocate(point(10, 0, 0), readings, point(10, 30, 1000))

    assert result.anomaly
    assert sum(energies(result)) == 1000
    assert result.quarters[0].energy_wh == 550


def test_exact_duplicates_and_start_stop_twins_are_silent():
    readings = [point(10, 10, 400), point(10, 10, 400), point(10, 0, 0), point(10, 30, 1000)]

    result = allocate(point(10, 0, 0), readings, point(10, 30, 1000))

    assert not result.anomaly
    assert sum(energies(result)) == 1000


def test_stop_below_start_has_no_energy():
    result = allocate(point(10, 0, 500), [], point(10, 30, 400))

    assert result.energy_wh is None
    assert result.quarters == ()
    assert result.anomaly


def test_stop_before_start_keeps_the_energy_without_quarters():
    result = allocate(point(10, 30, 0), [], point(10, 0, 100))

    assert (result.energy_wh, result.quarters, result.anomaly) == (100, (), True)


def test_stop_at_start_is_anomalous_only_with_energy():
    assert not allocate(point(10, 0, 5), [], point(10, 0, 5)).anomaly
    assert allocate(point(10, 0, 5), [], point(10, 0, 9)).anomaly


def test_register_reset_gives_one_straight_line():
    readings = [point(10, 10, 20), point(10, 20, 40)]

    result = allocate(point(10, 0, 1000), readings, point(10, 30, 2000))

    assert result.anomaly
    assert energies(result) == [500, 500]


def test_reading_on_a_boundary_makes_it_measured():
    readings = [point(10, 15, 500)]

    result = allocate(point(10, 14, 0), readings, point(10, 16, 600))

    assert all(q.measured for q in result.quarters)
    assert [q.max_gap_s for q in result.quarters] == [60, 60]


def test_boundary_inside_a_long_segment_is_not_measured():
    result = allocate(point(10, 0, 0), [point(10, 10, 100)], point(10, 20, 200))

    assert [q.measured for q in result.quarters] == [False, False]


def test_random_monotone_sessions_add_up():
    rng = random.Random(1)
    for _ in range(200):
        begin = rng.uniform(1.7e9, 1.8e9)
        wh = rng.uniform(0, 1e6)
        start = MeterPoint(begin, wh)
        readings = []
        clock = begin
        for _ in range(rng.randint(0, 12)):
            clock += rng.uniform(1, 1500)
            wh += rng.uniform(0, 3000)
            readings.append(MeterPoint(clock, wh))
        stop = MeterPoint(clock + rng.uniform(1, 1500), wh + rng.uniform(0, 3000))

        result = allocate(start, readings, stop)

        assert sum(energies(result)) == result.energy_wh
        assert all(e >= 0 for e in energies(result))
        starts = [q.start for q in result.quarters]
        assert all(b - a == 900 for a, b in zip(starts, starts[1:], strict=False))
