import csv
from dataclasses import replace
from io import StringIO
from zoneinfo import ZoneInfo

from ocpp_2w_proxy.monitor.charge_sessions.charge_session_query import ChargeSessionDetailQuery, ChargeSessionQuery
from ocpp_2w_proxy.monitor.charge_sessions.csv_export import COLUMNS, render_detail, render_list
from ocpp_2w_proxy.monitor.charge_sessions.quarter_allocation import MeterPoint, allocate
from ocpp_2w_proxy.monitor.charge_sessions.session_assembly import ChargeSession

DAY = 1_797_465_600.0  # 2026-12-17T00:00:00Z
T0 = DAY + 10 * 3600 + 7 * 60  # 10:07:00Z
BRUSSELS = ZoneInfo("Europe/Brussels")


def worked_example(**changes) -> ChargeSession:
    """Start 10:07:00 at 1,000,000 Wh; readings 10:14 and 10:22; stop 10:31:30 at 1,002,940 Wh."""
    allocation = allocate(
        MeterPoint(T0, 1_000_000),
        [MeterPoint(T0 + 420, 1_000_840), MeterPoint(T0 + 900, 1_001_800)],
        MeterPoint(T0 + 1470, 1_002_940),
    )
    session = ChargeSession(
        session_id="4611686018427390001", charger_id="99224881", connector_id=1, transaction_id=10216,
        id_tag="***4F2A", started_at=T0, stopped_at=T0 + 1470, stop_reason="Local", meter_start_wh=1_000_000,
        meter_stop_wh=1_002_940, energy_wh=allocation.energy_wh, covered_from=allocation.covered_from,
        covered_to=allocation.covered_to, in_progress=False, stop_missing=False, incomplete=False, anomaly=False,
        clock_suspect=False, zone_assumed=False, clock_skew_s=0.4, quarters=allocation.quarters,
    )  # fmt: skip
    return replace(session, **changes)


def parsed(rendered, delimiter=","):
    return list(csv.DictReader(StringIO(rendered.body.decode("utf-8"), newline=""), delimiter=delimiter))


def list_csv(sessions, style="rfc", next_cursor=None):
    return render_list(sessions, next_cursor, ChargeSessionQuery(format="csv", csv_style=style, tz=BRUSSELS))


def test_the_worked_example_is_three_rows_adding_up_to_the_session_energy():
    rows = parsed(list_csv([worked_example()]))

    assert [row["energy_kwh"] for row in rows] == ["0.960", "1.800", "0.180"]
    assert sum(int(row["energy_wh"]) for row in rows) == int(rows[0]["session_energy_wh"]) == 2940
    assert rows[0]["quarter_start"] == "2026-12-17T10:00:00Z"
    assert (rows[0]["local_day"], rows[0]["local_time"]) == ("2026-12-17", "2026-12-17 11:00")
    assert (rows[0]["in_progress"], rows[0]["quality"], rows[0]["max_gap_s"]) == ("false", "estimated", "480.0")
    assert rows[0]["session_energy_kwh"] == "2.940"


def test_the_eu_style_uses_semicolons_and_decimal_commas():
    rendered = list_csv([worked_example()], style="eu")

    rows = parsed(rendered, delimiter=";")
    assert (rows[0]["energy_kwh"], rows[0]["max_gap_s"]) == ("0,960", "480,0")
    assert rendered.body.decode().splitlines()[0] == ";".join(COLUMNS)


def test_a_session_without_quarters_is_one_row_with_empty_quarter_columns():
    rows = parsed(list_csv([worked_example(quarters=None)]))

    assert len(rows) == 1
    assert rows[0]["session_id"] == "4611686018427390001"
    assert {rows[0][column] for column in COLUMNS[COLUMNS.index("quarter_start") :]} == {""}


def test_text_cells_that_could_start_a_formula_are_guarded_but_numbers_are_not():
    rows = parsed(list_csv([worked_example(id_tag="=cmd", stop_reason="\tTab", charger_id="-1", meter_start_wh=-5.0)]))

    assert (rows[0]["id_tag"], rows[0]["stop_reason"], rows[0]["charger_id"]) == ("'=cmd", "'\tTab", "'-1")
    negative = parsed(list_csv([worked_example(energy_wh=-40)]))
    assert negative[0]["session_energy_wh"] == "-40"
    assert negative[0]["session_energy_kwh"] == "-0.040"


def test_the_output_round_trips_with_crlf_line_endings_and_names_its_headers():
    rendered = list_csv([worked_example(id_tag='a,"b";c')], next_cursor="cursor-1")

    assert rendered.content_type == "text/csv; charset=utf-8"
    assert rendered.body.count(b"\r\n") == 4 and rendered.body.count(b"\n") == 4
    assert parsed(rendered)[0]["id_tag"] == 'a,"b";c'
    assert dict(rendered.headers) == {
        "Content-Disposition": 'attachment; filename="charge-sessions.csv"',
        "X-Next-Cursor": "cursor-1",
    }


def test_the_detail_is_named_after_the_session_and_has_no_next_cursor():
    rendered = render_detail(worked_example(), ChargeSessionDetailQuery(format="csv", tz=BRUSSELS))

    assert dict(rendered.headers) == {
        "Content-Disposition": 'attachment; filename="charge-session-4611686018427390001.csv"'
    }
    assert len(parsed(rendered)) == 3
