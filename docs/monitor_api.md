# Flow Monitor HTTP API

This is the contract between the monitor backend (`ocpp_2w_proxy/monitor/api.py`) and the browser UI
(`ocpp_2w_proxy/monitor/static/`).

All routes are `GET` and return JSON (the charge-session routes can also return CSV). Any other method gets 405. A request whose `Origin` header differs
from its `Host` gets 403. A read whose SQL exceeds the store's time limit gets 503 `query_too_slow`; narrower
filters help. Timestamps are Unix epoch seconds as floats.

**Exchange ids are JSON strings**, because they can exceed the integers JavaScript represents safely.

## Names

- **Peers:** `"charger"`, the primary backend's name, and each secondary backend's name.
- **Origins:** `"charger"`, a backend name, `"proxy"` (replayed or synthetic) or `"debug"`. An orphan reply
  (one that matched no known exchange) has `origin: null` and `action: null`.
- **Outcomes:** `delivered`, `answered_by_proxy`, `queued`, `withheld`, `dropped`, `failed`, or `null`
  while a leg is still open.
- **Reason codes:** the names of `ocpp_2w_proxy.reasons.Reason`.

## Exchange summary

Used in lists and in SSE `exchange` events:

```json
{
  "id": "4611686018427387905",
  "charger_id": "99224881",
  "origin": "charger",
  "action": "MeterValues",
  "started_at": 1760536931.21,
  "last_at": 1760536931.30,
  "outcome": "delivered",
  "problem": false,
  "incomplete": false,
  "transaction_id": 10216,
  "connector_id": 1,
  "id_tag": "***4F2A",
  "headline": "7.4 kW · 1234.5 kWh",
  "not_sent": ["stats"],
  "legs": [
    {
      "peer": "primary",
      "wire_id": "c0ffee-1",
      "outcome": "delivered",
      "reason": null,
      "reason_text": null,
      "reply": "result",
      "error_code": null,
      "replied_by": "peer",
      "sent_at": 1760536931.22,
      "replied_at": 1760536931.26,
      "rewritten": [],
      "late": false,
      "duplicate": false
    },
    {
      "peer": "homeassistant",
      "wire_id": "7f3a…",
      "outcome": "delivered",
      "reason": null,
      "reason_text": null,
      "reply": "result",
      "error_code": null,
      "replied_by": "peer",
      "sent_at": 1760536931.23,
      "replied_at": 1760536931.30,
      "rewritten": [{"field": "tx", "from": 10216, "to": 1791822333}],
      "late": false,
      "duplicate": false
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `outcome` | The exchange's overall outcome: the worst leg outcome, ranked failed > dropped > withheld > queued > open (`null`) > answered_by_proxy > delivered. |
| `problem` | True when any leg's reason `is_problem`, or a peer replied with a CallError. |
| `incomplete` | The exchange was open during a monitor gap. |
| `legs[].outcome` / `reason` | Where the leg ended. `null` while still open. |
| Delivered after queueing | A leg keeps its earlier reason when its reply arrives: `outcome: "delivered"` with `reason: "QUEUED"` (or `KEPT_LATEST`) means it was delivered late, after `sent_at − started_at`. |
| Blocked / refused command | The proxy's answer sits on the `"charger"` leg of the backend's exchange, with `replied_by: "proxy"`. |
| `legs[].reply` | `"result"`, `"error"` or `null`. |
| `legs[].replied_by` | `"peer"`, `"proxy"` or `null`. A proxy CallResult is shown as "blocked"; a proxy CallError as "refused". |
| `legs[].rewritten[].field` | `"id"` (the idTag), `"tx"` or `"profile"`. `to: null` means the field was removed. Wire ids differ per leg by design and are not a rewrite. |
| Unknown (monitor gap) | A leg with `outcome: null` and `reason_text: "Unknown (monitor gap)"`: the exchange is incomplete, or the leg has been open longer than 120 s. |

For an exchange that originates from a backend, the leg toward the charger has `peer: "charger"`. When
`origin` is `"proxy"`, the decisions say why the proxy sent it (e.g. `BOOT_FROM_CACHE`).

## Routes

### `GET /api/chargers`
Returns `{"chargers": [{"id": "99224881", "connected": true}]}`.

### `GET /api/config`
Returns:

```json
{"primary": "primary", "secondaries": [{"name": "homeassistant", "forward_actions": ["MeterValues"]}],
 "chargers": ["99224881"], "retention_days": 90}
```

### `GET /api/exchanges`
Query parameters, all optional; a duplicate key gets 400:

| Parameter | Meaning |
|---|---|
| `charger` | charger id |
| `action` | exact action name |
| `outcome` | one of the outcomes |
| `peer` | exchanges with a leg to this peer |
| `problem` | `1` |
| `tx` | primary transaction id |
| `q` | substring of a wire id, exchange id, masked idTag or transaction id |
| `exclude` | comma-separated actions, e.g. `Heartbeat` |
| `since` | epoch seconds |
| `before` | keyset cursor taken from `next` |
| `limit` | default 200, at most 200 |

Returns `{"exchanges": [summary, …], "next": "<cursor>" | null}`, newest first. It also counts the
Heartbeats that matched the other filters: `"hidden": {"Heartbeat": 312}`. That count is only bounded by
`since`, so the UI always sends a time window.

### `GET /api/exchanges/{id}`
Returns the summary plus the fields below; 404 when the id is unknown:

```json
{
  "payload": {"connectorId": 1, "transactionId": 10216, "meterValue": []},
  "frames": [
    {"at": 1760536931.21, "peer": "charger", "dir": "in", "msg_type": "call", "wire_id": "c0ffee-1",
     "payload": {}, "same_as_origin": true, "error": null}
  ],
  "decisions": [
    {"at": 1760536931.22, "peer": "stats", "reason": "QUEUED", "text": "Queued for stats during an outage; acknowledged locally",
     "detail": null}
  ]
}
```

| Field | Meaning |
|---|---|
| `payload` | The origin payload (redacted). |
| `frames[].dir` | `"in"` means received by the proxy; `"out"` means sent by it. |
| `frames[].msg_type` | `"call"`, `"result"` or `"error"`. |
| `frames[].payload` | Always filled in; it is the origin payload when `same_as_origin` is true. |
| `frames[].error` | `{"code", "description"}` for CallError frames, otherwise `null`. |

### `GET /api/sessions/{tx}`
Returns the aggregate for a primary transaction id:

```json
{"transaction_id": 10216, "charger_id": "99224881", "connector_id": 1, "id_tag": "***4F2A",
 "started_at": 1760530000.0, "stopped_at": null, "energy_wh": 7421, "exchanges": 412, "problems": 0}
```

Transaction ids are issued by the primary backend per charger and can repeat across chargers or after a reset,
so this aggregate can mix sessions. Use `/api/charge-sessions` for per-session figures: it identifies a session by
the exchange id of its StartTransaction.

### `GET /api/links`
Returns the live snapshot taken from the channels, plus the last 24 h of link history:

```json
{
  "chargers": [
    {"id": "99224881", "connected": true, "since": 1760500000.0,
     "peers": [{"name": "primary", "role": "primary", "up": true, "since": 1760500001.0,
                "queued": 0, "messages_last_hour": 1210}],
     "monitor": {"dropped": 0, "last_drop_at": null}}
  ],
  "monitor": {"fanout_failures": 0, "dropped_batches": 0},
  "history": [{"charger_id": "99224881", "peer": "primary", "at": 1760530000.0, "up": false,
               "note": "closed by primary: 1000 (OK) · up 29m58s · last frame 7m01s ago"}],
  "gaps": [{"charger_id": "99224881", "from_at": 1760536922.0, "to_at": 1760536924.0, "dropped": 37}]
}
```

A history entry's `note` (string or `null`) says why a backend link went down: `closed by <backend>:
<close code>`, `closed by proxy: <cause>` or `dropped without close frame`, then its uptime and
the time since its last frame. On a primary link coming up it says whether the charger's boot was
replayed (`boot replayed`) or skipped after a short outage (`boot replay skipped: down 1.8s`).
Changes of the charger's own link, and rows recorded before notes existed, have `null`.

### `GET /api/events` (Server-Sent Events)

| Event | `data` |
|---|---|
| `exchange` | an exchange summary, sent when it is created or changes |
| `link` | `{"charger_id", "peer", "at", "up", "note"}`, as a history entry in `/api/links` |
| `gap` | a gap object, as in `/api/links` |
| `reset` | empty. The client was too slow; re-fetch everything and reconnect. |

A comment line `: ping` is sent every 15 s.

## Charge sessions

Past charge sessions with the energy they used in every clock-aligned quarter-hour (:00, :15, :30, :45), for
checking dynamic-tariff bills and capacity-tariff peaks. It is computed when requested, from the stored
StartTransaction, MeterValues and StopTransaction messages. Nothing extra is stored.

**Prerequisites**
- `[monitor] enabled = true`; the Monitor is off by default.
- Data exists only from the moment the Monitor was enabled, and only within retention (default 90 days).
- The Monitor listens on 127.0.0.1 by default; set its listen address to reach it from the LAN.
- A session is found through its StartTransaction. A session whose start was purged is not listed.

**Sessions left out.** Starts withheld from every backend, and starts the primary answered with anything but
`Accepted`, are not sessions. A reply without a status counts as accepted. The listing also leaves out sessions that charged 0 kWh
(`energy_wh` 0, after any cut to `since`/`until`); a session whose energy is unknown (`null`) stays. This filter runs after the page is
read, so a page can hold fewer sessions than `limit` (even none, with a `next`): keep following `next`.

### `GET /api/charge-sessions`
Query parameters, all optional; empty values are ignored and an unknown parameter gets 400:

| Parameter | Meaning |
|---|---|
| `charger` | charger id |
| `connector` | connector id, an integer of at least 1 |
| `since` | an ISO date and time with at least the hour, such as `2026-12-01T00:00`; without an offset it is read in `tz`. A bare date or an epoch gets 400 |
| `until` | same format, exclusive; must be after `since` |
| `status` | `running` or `stopped` |
| `quarters` | `1` adds the quarters to each session, `0` (default) omits them |
| `before` | keyset cursor taken from `next` |
| `limit` | default 50, at most 200 |
| `format` | `json` (default) or `csv`; `csv` always includes quarters |
| `csv_style` | `rfc` (default) or `eu` |
| `tz` | an IANA time zone, default `Europe/Brussels`; bad values get 400 |

`until` and the cursor select on the **receive time** of the StartTransaction, newest first. A start the
charger queued while offline is listed in the period it arrived in, and also in the period it was made in: on the
first page of a listing with `until`, the starts received in the 31 days after `until` whose charger time lies
before it come first, cut down to the period like any session reaching past `until`. So the first page can hold
more than `limit` sessions, and a session split over two periods counts each part once.

**Sessions that run past the period.** `since` also lists a session started before it that may still run at
`since`: on each connector, the last session started in the 31 days before `since`. A session that turns out to be
over by `since` is left out after the page is read, like an excluded start. A session reaching outside the
period is cut down to the part inside it and gets `"clipped": true`: `energy_wh`, `covered_from`, `covered_to` and
the quarters then count only the quarters that overlap the period, and a quarter straddling `since` or `until`
counts in full. `meter_start_wh`, `meter_stop_wh`, `started_at` and `stopped_at` stay those of the whole session.
So a three-day session asked for its first two days reports the energy of those two days. Only the MeterValues
received in the period (plus five minutes either side, and the nearest one beyond each end to interpolate from)
are read for it.

Returns `{"sessions": [session, …], "next": "<cursor>" | null, "tz": "Europe/Brussels"}`. As CSV, the cursor is
sent in the `X-Next-Cursor` response header (absent on the last page).

### `GET /api/charge-sessions/{session_id}`
One session, always with its quarters. Takes `format`, `csv_style`, `tz`, `since` and `until`. With `since` or
`until`, the session is cut down to that period as described above (and is returned even if it lies wholly
outside it, with no quarters and `energy_wh` 0), so a session too long for one request can be read in parts. Gets
404 when the id is unknown or the session is left out (see above). `session_id` is the decimal exchange id of the
StartTransaction.

### Session and quarter fields

Timestamps in these responses are ISO 8601 in UTC with a `Z` suffix, whereas the rest of the API uses epoch
floats. `session_id` is a string, like every exchange id. `started_at` and `stopped_at` are the charger's
timestamps; if the charger's timestamp cannot be read, the receive time stands in.

```json
{"sessions":[{"session_id":"4611686018427390001","charger_id":"99224881","connector_id":1,"transaction_id":10216,
 "id_tag":"***4F2A","started_at":"2026-12-17T10:07:00Z","stopped_at":"2026-12-17T10:31:30Z","stop_reason":"Local",
 "meter_start_wh":1000000,"meter_stop_wh":1002940,"energy_wh":2940,"energy_kwh":2.94,
 "covered_from":"2026-12-17T10:07:00Z","covered_to":"2026-12-17T10:31:30Z","clipped":false,
 "in_progress":false,"stop_missing":false,"incomplete":false,"anomaly":false,
 "clock_suspect":false,"zone_assumed":false,"clock_skew_s":0.4,
 "quarters":[
  {"start":"2026-12-17T10:00:00Z","end":"2026-12-17T10:15:00Z","local_day":"2026-12-17","local_start":"2026-12-17T11:00:00+01:00",
   "covered_from":"2026-12-17T10:07:00Z","covered_to":"2026-12-17T10:15:00Z","energy_wh":960,"energy_kwh":0.96,"quality":"estimated","max_gap_s":480.0},
  {"start":"2026-12-17T10:15:00Z","end":"2026-12-17T10:30:00Z","local_day":"2026-12-17","local_start":"2026-12-17T11:15:00+01:00",
   "covered_from":"2026-12-17T10:15:00Z","covered_to":"2026-12-17T10:30:00Z","energy_wh":1800,"energy_kwh":1.8,"quality":"estimated","max_gap_s":570.0},
  {"start":"2026-12-17T10:30:00Z","end":"2026-12-17T10:45:00Z","local_day":"2026-12-17","local_start":"2026-12-17T11:30:00+01:00",
   "covered_from":"2026-12-17T10:30:00Z","covered_to":"2026-12-17T10:31:30Z","energy_wh":180,"energy_kwh":0.18,"quality":"estimated","max_gap_s":570.0}]}],
 "next":null,"tz":"Europe/Brussels"}
```

The detail route returns the session object itself, with `tz` added.

| Field | Meaning |
|---|---|
| `energy_wh` | Integer Wh, authoritative; `energy_kwh` is the same in kWh. `null` when it cannot be known (no start register, a running session listed without quarters, or a negative difference). |
| `meter_start_wh`, `meter_stop_wh` | The registers of the start and stop; `meter_stop_wh` is `null` while running. |
| `covered_from`, `covered_to` | The period the energy was spread over. |
| `clipped` | The session reaches outside the requested `since`/`until`, so `energy_wh`, the covered span and the quarters count only the part inside it. |
| `quarters` | `null` when not requested; otherwise one entry per quarter the session touched in which it used energy; quarters with `energy_wh` 0 are left out. |
| `clock_skew_s` | Median of receive time minus the charger's timestamp; `null` without samples. |

Quarter fields: `start`/`end` are UTC instants; `local_day` and `local_start` are the labels in `tz`;
`covered_from`/`covered_to` is the part of the quarter inside the session; `energy_wh` is an integer.

**Quarter quality.** `measured` or `estimated`. The energy of a quarter is interpolated linearly between the two
meter readings around each boundary. A boundary is measured when it coincides with a reading, or the readings
either side of it are at most 120 s apart. A quarter is `measured` when both of its boundaries are, and
`estimated` otherwise. `max_gap_s` is the longest gap between readings among the segments that contribute to the quarter. The quarters of a
stopped session add up exactly to meterStop − meterStart (largest-remainder rounding).

**Flags** (all booleans):

| Flag | True when |
|---|---|
| `in_progress` | no StopTransaction yet and no later start on the same connector |
| `stop_missing` | no StopTransaction, but the charger has since started another transaction |
| `incomplete` | the Monitor lost events during the session (a Monitor Gap), or a start or stop exchange is itself incomplete |
| `anomaly` | the data is inconsistent: a reading that is out of order, goes backwards or lies outside the session, a missing start or stop register, a stop below the start, or a register that restarts per session (see below) |
| `clock_suspect` | a charger timestamp was unusable or implausible, or the median clock skew is over 120 s |
| `zone_assumed` | a timestamp had no UTC offset and was read as UTC |

A charger timestamp is implausible when it lies more than a day after the message was received, or more than 31
days before it (a clock reset to 1970, say). A start or stop then takes the receive time instead, and such a reading
is dropped. A start or stop register that is not a finite number (`NaN`, `Infinity`) counts as missing.

Quarter alignment uses UTC instants. For Brussels this equals local quarter alignment, because its offset is a
multiple of 15 minutes.

### CSV

`format=csv` returns `text/csv; charset=utf-8` with a `Content-Disposition` attachment, a header row and one row
per quarter, so session columns repeat. A session without quarters gets one row with empty quarter columns.

Columns: `session_id`, `charger_id`, `connector_id`, `transaction_id`, `id_tag`, `session_started_at`,
`session_stopped_at`, `stop_reason`, `session_energy_wh`, `session_energy_kwh`, `in_progress`, `stop_missing`,
`incomplete`, `anomaly`, `clock_suspect`, `clipped`, `quarter_start`, `quarter_end`, `local_day`, `local_time`, `covered_from`,
`covered_to`, `energy_wh`, `energy_kwh`, `quality`, `max_gap_s`.

| `csv_style` | Separator | Decimals | For |
|---|---|---|---|
| `rfc` (default) | `,` | point | scripts and tools; CRLF line ends |
| `eu` | `;` | comma | Excel with Belgian or Dutch regional settings |

Booleans are `true` or `false`. Text starting with `=`, `+`, `-` or `@` is prefixed with `'` so a spreadsheet does not
run it as a formula.

**Excel.** Excel rounds the 19-digit `session_id` to 15 digits. Do not double-click an `rfc` file: use Data → From
Text/CSV, set the delimiter to comma and the `session_id` column to Text. The `eu` style opens directly in Excel
with a Belgian or Dutch region, but also turns `session_id` into a number; set that column to Text on import too.

### Limits and errors

- 400 `bad_request`: an unknown or malformed parameter, `since` not before `until`, a bad `tz`, or a `before` that
  is not a cursor from `next`.
- 404 `not_found`: an unknown or excluded `session_id`.
- 503 `query_too_slow`: the SQL ran over the 250 ms read limit. Narrow the filters.
- 503 `query_too_large`: the period holds more than 5,000 MeterValues frames (a request decodes at most that many, and yields to the relay every 200 while decoding).
  A listing without `quarters` reads only the first and last MeterValues of a session without a stop, so a car left
  plugged in for days does not trigger this.
  Use a smaller `since`/`until` period or a lower `limit`; for one long session, read its detail in parts. This differs from `query_too_slow`, which is about SQL time and not
  about volume.

**Known limitation.** A charger whose register restarts at 0 for each session is flagged `anomaly`: every reading
falls below meterStart and is dropped, so the energy is spread as one straight line from start to stop.

**Known limitation.** When the next session on the same connector reuses the transaction id, a session's stop is
looked for only before that next start. A stop that arrives after it belongs to the next session, so the earlier
session is then shown as `stop_missing`.
