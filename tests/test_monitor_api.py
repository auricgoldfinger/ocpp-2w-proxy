"""The monitor API over minihttp, against a real SQLite store, checked against docs/monitor_api.md."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from conftest import CHARGER_ID, make_raw_config
from fakes import http_exchange, open_event_stream
from monitor_events import (
    CP,
    blocked,
    charge_meter_values,
    charge_start,
    charge_stop,
    heartbeat,
    iso,
    meter_values,
    start,
    store,
)

from ocpp_2w_proxy.config import parse
from ocpp_2w_proxy.monitor import api, db
from ocpp_2w_proxy.monitor.api import MonitorApi
from ocpp_2w_proxy.monitor.gaps import Gap
from ocpp_2w_proxy.monitor.live_hub import MAX_SUBSCRIBERS, LiveHub
from ocpp_2w_proxy.monitor.queries import ReadTimeLimit, ReadTooLarge
from ocpp_2w_proxy.monitor.rows import LinkRow, WriteBatch
from ocpp_2w_proxy.monitor.sqlite_worker import SqliteWorker

NOW = 100_000.0
T0 = 1_797_465_600.0 + 10 * 3600 + 7 * 60  # 2026-12-17T10:07:00Z, the worked example's start
SESSION_ID = "1001"
SUMMARY_KEYS = {
    "id", "charger_id", "origin", "action", "started_at", "last_at", "outcome", "problem", "incomplete",
    "transaction_id", "connector_id", "id_tag", "headline", "not_sent", "legs",
}  # fmt: skip
LEG_KEYS = {
    "peer", "wire_id", "outcome", "reason", "reason_text", "reply", "error_code", "replied_by", "sent_at",
    "replied_at", "rewritten", "late", "duplicate",
}  # fmt: skip
SNAPSHOT = {
    "chargers": [
        {
            "id": CHARGER_ID,
            "connected": True,
            "since": 99_000.0,
            "peers": [
                {"name": "primary", "role": "primary", "up": True, "since": 99_001.0, "queued": 0,
                 "messages_last_hour": 12}
            ],
            "monitor": {"dropped": 0, "last_drop_at": None},
        }
    ],
    "monitor": {"fanout_failures": 0, "dropped_batches": 0},
}  # fmt: skip


def write_store(conn):
    store(conn, 1, start(NOW - 500))
    store(conn, 2, meter_values(NOW - 400, 2), not_sent=("stats",))
    store(conn, 3, heartbeat(NOW - 300, 3))
    store(conn, 4, blocked(NOW - 200))
    store(conn, 5, meter_values(NOW - 100, 5))
    db.write_batch(
        conn,
        WriteBatch(
            links=[LinkRow(CP, "stats", 10.0, False), LinkRow(CP, "stats", NOW - 50, True, "boot replayed")],
            gaps=[Gap(CP, NOW - 40, NOW - 39, 37)],
        ),
    )


def write_worked_example(conn):
    """Start 10:07:00 at 1,000,000 Wh; readings 10:14 and 10:22; stop 10:31:30 at 1,002,940 Wh."""
    store(conn, int(SESSION_ID), charge_start(T0))
    store(conn, 1002, charge_meter_values(T0 + 420, "m1", [(iso(T0 + 420), 1_000_840)]))
    store(conn, 1003, charge_meter_values(T0 + 900, "m2", [(iso(T0 + 900), 1_001_800)]))
    store(conn, 1004, charge_stop(T0 + 1470, "p", meter_stop=1_002_940))


async def serve_monitor(tmp_path, serve_http, populate, clock):
    raw = make_raw_config("ws://primary", ["ws://stats"], tmp_path, secondary={"forward_actions": ["MeterValues"]})
    raw["monitor"] = {"retention_days": 30}
    config = parse(raw, {"TAP_PASSWORD": "secret"})
    path = tmp_path / "monitor.sqlite"
    writer = SqliteWorker(path, readonly=False)
    reader = SqliteWorker(path, readonly=True)
    await writer.run(db.prepare_writer)
    await writer.run(populate)
    hub = LiveHub()
    connected = {CHARGER_ID}
    api = MonitorApi(config, reader, hub, lambda: SNAPSHOT, lambda: connected, clock=clock)
    port = await serve_http(api.handle, max_connections=16)
    return SimpleNamespace(port=port, hub=hub, connected=connected), reader, writer


@pytest.fixture
async def monitor(tmp_path, serve_http):
    served, reader, writer = await serve_monitor(tmp_path, serve_http, write_store, lambda: NOW)
    yield served
    served.hub.close()
    await reader.close()
    await writer.close()


@pytest.fixture
async def charge_monitor(tmp_path, serve_http):
    def populate(conn):
        write_store(conn)
        write_worked_example(conn)

    served, reader, writer = await serve_monitor(tmp_path, serve_http, populate, lambda: T0 + 86400)
    yield served
    served.hub.close()
    await reader.close()
    await writer.close()


async def get(monitor, path, headers=None):
    return await http_exchange(monitor.port, "GET", path, headers=headers)


async def get_json(monitor, path):
    reply = await get(monitor, path)
    assert reply.status == 200, reply.body
    assert reply.headers["content-type"] == "application/json"
    return reply.json()


async def test_chargers_lists_the_configured_chargers_and_whether_each_is_connected(monitor):
    assert await get_json(monitor, "/api/chargers") == {"chargers": [{"id": CHARGER_ID, "connected": True}]}

    monitor.connected.clear()

    assert await get_json(monitor, "/api/chargers") == {"chargers": [{"id": CHARGER_ID, "connected": False}]}


async def test_config_names_the_peers_their_forwarded_actions_and_the_retention(monitor):
    assert await get_json(monitor, "/api/config") == {
        "primary": "primary",
        "secondaries": [{"name": "tap", "forward_actions": ["MeterValues"]}],
        "chargers": [CHARGER_ID],
        "retention_days": 30,
    }


async def test_exchanges_are_summaries_newest_first(monitor):
    body = await get_json(monitor, "/api/exchanges")

    assert body.keys() == {"exchanges", "next", "hidden"}
    assert [summary["id"] for summary in body["exchanges"]] == ["5", "4", "3", "2", "1"]
    assert body["next"] is None
    for summary in body["exchanges"]:
        assert summary.keys() == SUMMARY_KEYS
        for leg in summary["legs"]:
            assert leg.keys() == LEG_KEYS
    assert body["exchanges"][3]["not_sent"] == ["stats"]


async def test_exchange_filters_and_the_hidden_heartbeat_count(monitor):
    body = await get_json(monitor, "/api/exchanges?action=MeterValues&exclude=Heartbeat")
    assert [summary["id"] for summary in body["exchanges"]] == ["5", "2"]
    assert body["hidden"] == {"Heartbeat": 0}

    body = await get_json(monitor, f"/api/exchanges?exclude=Heartbeat&since={NOW - 350}")
    assert [summary["id"] for summary in body["exchanges"]] == ["5", "4"]
    assert body["hidden"] == {"Heartbeat": 1}


async def test_exchanges_page_through_the_next_cursor(monitor):
    seen, path = [], "/api/exchanges?limit=2"
    while path:
        body = await get_json(monitor, path)
        seen += [summary["id"] for summary in body["exchanges"]]
        path = body["next"] and f"/api/exchanges?limit=2&before={body['next']}"

    assert seen == ["5", "4", "3", "2", "1"]


async def test_exchange_detail_adds_payload_frames_and_decisions(monitor):
    detail = await get_json(monitor, "/api/exchanges/4")

    assert detail.keys() == SUMMARY_KEYS | {"payload", "frames", "decisions"}
    assert detail["payload"] == {"connectorId": 1, "csChargingProfiles": {}}
    assert detail["frames"][0].keys() == {
        "at", "peer", "dir", "msg_type", "wire_id", "payload", "same_as_origin", "error"
    }  # fmt: skip
    assert [decision["reason"] for decision in detail["decisions"]] == ["POLICY_ANSWERED"]
    assert detail["decisions"][0].keys() == {"at", "peer", "reason", "text", "detail"}


async def test_session_is_the_transaction_aggregate(monitor):
    session = await get_json(monitor, "/api/sessions/10216")

    assert session.keys() == {
        "transaction_id", "charger_id", "connector_id", "id_tag", "started_at", "stopped_at", "energy_wh",
        "exchanges", "problems",
    }  # fmt: skip
    assert (session["transaction_id"], session["charger_id"]) == (10216, CP)


async def test_links_merge_the_live_snapshot_with_the_last_day_of_history(monitor):
    assert await get_json(monitor, "/api/links") == {
        **SNAPSHOT,
        "history": [{"charger_id": CP, "peer": "stats", "at": NOW - 50, "up": True, "note": "boot replayed"}],
        "gaps": [{"charger_id": CP, "from_at": NOW - 40, "to_at": NOW - 39, "dropped": 37}],
    }


@pytest.mark.parametrize(
    "path",
    [
        "/api/exchanges/999",
        "/api/exchanges/99999999999999999999",
        "/api/exchanges/abc",
        "/api/sessions/4242",
        "/api/sessions/99999999999999999999",
        "/api/nothing",
        "/api/exchanges/",
    ],
)
async def test_unknown_is_404(monitor, path):
    reply = await get(monitor, path)
    assert (reply.status, reply.json()["error"]) == (404, "not_found")


@pytest.mark.parametrize("query", ["outcome=lost", "before=nonsense"])  # a filter and a cursor
async def test_a_bad_query_is_400(monitor, query):
    reply = await get(monitor, f"/api/exchanges?{query}")
    assert (reply.status, reply.json()["error"]) == (400, "bad_request")


async def test_only_get_is_allowed(monitor):
    reply = await http_exchange(monitor.port, "POST", "/api/exchanges", {})
    assert (reply.status, reply.json()["error"]) == (405, "method_not_allowed")


@pytest.mark.parametrize("origin", ["http://evil.example", "http://localhost.evil.example", "null"])
async def test_a_foreign_origin_is_403(monitor, origin):
    reply = await get(monitor, "/api/config", {"Origin": origin})
    assert (reply.status, reply.json()["error"]) == (403, "origin_forbidden")


async def test_the_monitor_own_origin_is_allowed(monitor):
    reply = await get(monitor, "/api/config", {"Origin": "http://localhost"})  # Host is localhost
    assert reply.status == 200


@pytest.mark.parametrize(
    "path",
    [
        "/api/config",
        "/api/exchanges",
        "/api/exchanges/999",
        "/api/charge-sessions",
        f"/api/charge-sessions/{SESSION_ID}",
    ],
)
async def test_api_json_is_never_sniffed_or_cached(charge_monitor, path):
    reply = await get(charge_monitor, path)
    assert reply.headers["x-content-type-options"] == "nosniff"
    assert reply.headers["cache-control"] == "no-store"


async def test_events_stream_what_the_hub_publishes(monitor):
    reader, writer, head = await open_event_stream(monitor.port)
    try:
        assert head.startswith("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n")

        monitor.hub.publish("link", json.dumps({"charger_id": CP, "peer": "stats", "at": NOW, "up": True}).encode())

        frame = await asyncio.wait_for(reader.readuntil(b"\n\n"), 5)
    finally:
        writer.close()
    assert frame == b'event: link\ndata: {"charger_id": "cp", "peer": "stats", "at": 100000.0, "up": true}\n\n'


async def test_a_subscriber_beyond_the_limit_is_503(monitor):
    streams = [await open_event_stream(monitor.port) for _ in range(MAX_SUBSCRIBERS)]
    try:
        reply = await get(monitor, "/api/events")
    finally:
        for _, writer, _ in streams:
            writer.close()
    assert (reply.status, reply.json()["error"]) == (503, "too_many_subscribers")


async def test_a_read_past_the_time_limit_is_503_and_logged_without_query_values(monitor, monkeypatch, caplog):
    def too_slow(*_, **__):
        raise ReadTimeLimit("interrupted")

    monkeypatch.setattr(api, "list_exchanges", too_slow)

    reply = await get(monitor, "/api/exchanges?q=SECRET-TAG&charger=CP1")
    assert (reply.status, reply.json()["error"]) == (503, "query_too_slow")
    assert "['charger', 'q']" in caplog.text
    assert "SECRET-TAG" not in caplog.text


LISTED_KEYS = {
    "session_id", "charger_id", "connector_id", "transaction_id", "id_tag", "started_at", "stopped_at", "stop_reason",
    "meter_start_wh", "meter_stop_wh", "energy_wh", "energy_kwh", "covered_from", "covered_to", "clipped",
    "in_progress", "stop_missing", "incomplete", "anomaly", "clock_suspect", "zone_assumed", "clock_skew_s", "quarters",
}  # fmt: skip


async def test_charge_sessions_lists_the_worked_example_without_quarters(charge_monitor):
    body = await get_json(charge_monitor, "/api/charge-sessions")

    assert body.keys() == {"sessions", "next", "tz"}
    session = next(session for session in body["sessions"] if session["session_id"] == SESSION_ID)
    assert session.keys() == LISTED_KEYS
    assert (session["session_id"], session["energy_wh"], session["quarters"]) == (SESSION_ID, 2940, None)
    assert (body["next"], body["tz"]) == (None, "Europe/Brussels")


async def test_charge_sessions_with_quarters_split_the_worked_example(charge_monitor):
    body = await get_json(charge_monitor, "/api/charge-sessions?quarters=1")

    quarters = next(s for s in body["sessions"] if s["session_id"] == SESSION_ID)["quarters"]
    assert [quarter["energy_wh"] for quarter in quarters] == [960, 1800, 180]
    assert quarters[0]["start"] == "2026-12-17T10:00:00Z"


async def test_a_charge_session_detail_includes_the_quarters(charge_monitor):
    session = await get_json(charge_monitor, f"/api/charge-sessions/{SESSION_ID}")

    assert session["session_id"] == SESSION_ID
    assert [quarter["energy_wh"] for quarter in session["quarters"]] == [960, 1800, 180]


@pytest.mark.parametrize("session_id", ["4242", "1002", "99999999999999999999"])  # unknown, a MeterValues, too large
async def test_an_unknown_charge_session_is_404(charge_monitor, session_id):
    reply = await get(charge_monitor, f"/api/charge-sessions/{session_id}")

    assert (reply.status, reply.json()["error"]) == (404, "not_found")


@pytest.mark.parametrize(
    "path",
    [
        "/api/charge-sessions?before=nonsense",
        "/api/charge-sessions?before=1.0:99999999999999999999",  # a row id SQLite cannot hold
        "/api/charge-sessions?tz=Nope/Zone",
    ],
)
async def test_a_bad_charge_session_query_is_400(charge_monitor, path):
    reply = await get(charge_monitor, path)

    assert (reply.status, reply.json()["error"]) == (400, "bad_request")


async def test_the_exchange_based_session_summary_is_unchanged(charge_monitor):
    session = await get_json(charge_monitor, "/api/sessions/10216")

    assert session["transaction_id"] == 10216


async def test_a_listing_over_the_frame_budget_is_503_query_too_large(charge_monitor, monkeypatch):
    def too_large(conn, query, *, now):
        raise ReadTooLarge

    monkeypatch.setattr(api, "list_charge_sessions", too_large)

    reply = await get(charge_monitor, "/api/charge-sessions")

    assert (reply.status, reply.json()["error"]) == (503, "query_too_large")


async def test_a_csv_listing_is_an_attachment_with_a_row_per_quarter(charge_monitor):
    reply = await get(charge_monitor, "/api/charge-sessions?format=csv&csv_style=eu")

    assert reply.status == 200
    assert reply.headers["content-type"] == "text/csv; charset=utf-8"
    assert reply.headers["content-disposition"] == 'attachment; filename="charge-sessions.csv"'
    lines = reply.body.decode().splitlines()
    assert lines[0].startswith("session_id;charger_id;")
    cells = [line.split(";") for line in lines[1:]]
    assert [row[23] for row in cells if row[0] == SESSION_ID] == ["0,960", "1,800", "0,180"]


async def test_a_csv_page_names_its_next_cursor_in_a_header(tmp_path, serve_http):
    def populate(conn):
        write_worked_example(conn)
        store(conn, 2001, charge_start(T0 + 3600))

    served, reader, writer = await serve_monitor(tmp_path, serve_http, populate, lambda: T0 + 86400)
    try:
        reply = await get(served, "/api/charge-sessions?format=csv&limit=1")
    finally:
        served.hub.close()
        await reader.close()
        await writer.close()

    assert reply.status == 200
    assert reply.headers["x-next-cursor"]


async def test_a_csv_detail_is_200(charge_monitor):
    reply = await get(charge_monitor, f"/api/charge-sessions/{SESSION_ID}?format=csv")

    assert reply.status == 200
    assert reply.headers["content-disposition"] == f'attachment; filename="charge-session-{SESSION_ID}.csv"'
    assert len(reply.body.decode().splitlines()) == 4
