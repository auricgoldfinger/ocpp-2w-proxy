# T5: Session assembly, query orchestration, JSON view

**Goal:** turn the raw rows from T3 into `ChargeSession` values. That covers decoding, the Accepted filter, attributing readings, flags, and allocating energy with T2. Then orchestrate the reader-thread entry points and render JSON.

**Depends on:** T2, T3, T4. **Used by:** T6, T7.

Read [README.md](README.md) first, especially the JSON example and the facts about the read time limit.

## Files

- `pyproject.toml` and `uv.lock`: add `tzdata` to `[project].dependencies`. Pin an exact version that was released at least 7 days ago (the `dependency-updates` skill), then run `uv lock`.
- `ocpp_2w_proxy/monitor/charge_sessions/rendered.py` (new)
- `ocpp_2w_proxy/monitor/charge_sessions/session_assembly.py` (new)
- `ocpp_2w_proxy/monitor/charge_sessions/charge_session_query.py` (new)
- `ocpp_2w_proxy/monitor/charge_sessions/json_view.py` (new)
- `tests/test_charge_session_query.py` (new)

**Why tzdata:** the `python:3.14-slim` image has no system zone data, so without the package `ZoneInfo("Europe/Brussels")` raises inside Docker.

## Shared contracts

```python
# queries.py (T3)
def read_transaction(conn, clock) -> ContextManager[None]
class ReadTooLarge(ReadTimeLimit): ...

# quarter_allocation.py (T2)
MeterPoint(at: float, wh: float)
QuarterEnergy(start: float, covered_from: float, covered_to: float, energy_wh: int, measured: bool, max_gap_s: float)
Allocation(energy_wh: int | None, quarters: tuple[QuarterEnergy, ...], anomaly: bool,
           covered_from: float | None, covered_to: float | None)
def allocate(start: MeterPoint, readings: Sequence[MeterPoint], stop: MeterPoint | None) -> Allocation

# session_locator.py (T3)
@dataclass(frozen=True, slots=True)
class SessionFilter:
    charger: str | None = None
    connector: int | None = None
    since: float | None = None
    until: float | None = None
    before: str | None = None
    limit: int = 50
# also: RawFrame, RawExchange, Anchor, RawSession, find_anchors, find_anchor, load_sessions, MAX_METER_FRAMES

# rendered.py (this task)
@dataclass(frozen=True, slots=True)
class Rendered:
    body: bytes
    content_type: str
    headers: tuple[tuple[str, str], ...] = ()

# renderer signatures (this task: json_view; T7: csv_export)
def render_list(sessions: Sequence[ChargeSession], next_cursor: str | None, query: ChargeSessionQuery) -> Rendered
def render_detail(session: ChargeSession, query: ChargeSessionDetailQuery) -> Rendered
```

T4 provides `parse_charger_time`, `iso_utc`, `local_label` and `energy_readings`.

## `ChargeSession` (in `session_assembly.py`, frozen, slots)

```
session_id: str, charger_id, connector_id, transaction_id, id_tag,
started_at: float, stopped_at: float | None, stop_reason: str | None,
meter_start_wh: float | None, meter_stop_wh: float | None, energy_wh: int | None,
covered_from: float | None, covered_to: float | None,
in_progress: bool, stop_missing: bool, incomplete: bool, anomaly: bool,
clock_suspect: bool, zone_assumed: bool, clock_skew_s: float | None,
quarters: tuple[QuarterEnergy, ...] | None
```

## `assemble(raw: RawSession, *, with_quarters: bool, now: float) -> ChargeSession | None`

None means the session is excluded.

1. **Decode** with `from .. import payload_blob` and `payload_blob.decode(...)`, written as a module-attribute call so the time-limit test can patch it. Ignore payloads that are not dicts.
2. **Start request and reply.** The Start request is the first `in`/`call` frame of the start exchange. The reply (conf) is its first `out`/`result` frame.
3. **Accepted filter.** If `conf["idTagInfo"]["status"]` is a string other than `"Accepted"`, return None. A missing reply or status counts as accepted.
4. **Start point.** Use `parse_charger_time(req["timestamp"])`. If it cannot be parsed, use the frame's `at` and set `clock_suspect`.
5. **Baseline.** `meter_start = number(req.get("meterStart"))` (`meter_values.py:16`).
   - If it is None, use the earliest reading as the baseline, remove that reading from the list, and set `anomaly`.
   - If there are no readings either, energy is None and there are no quarters.
6. **Stop.** From the Stop request, read `timestamp`, `meterStop` and `reason`, and add the `transactionData` readings to the reading list. A timestamp that cannot be parsed falls back to the frame's `at` and sets `clock_suspect`.
7. **Status.**
   - `in_progress = stop is None and next_start_at is None`.
   - `stop_missing = stop is None and next_start_at is not None`.
8. **Readings** come from every MeterValues `meterValue` and from `transactionData`.
   - Drop any whose `connectorId == 0`.
   - Readings whose `transactionId` matches all go to `allocate`, which flags any that fall outside the session.
   - Readings without a `transactionId` are accepted only inside:
     - `[start, stop]` when there is a stop;
     - `[start, now]` when `in_progress`;
     - `[start, last tx-matching reading]` when `stop_missing`. If there is no tx-matching reading, every tx-less reading is ignored.

     Readings outside those windows are ignored silently.
9. **Clock skew**, a small private function in this module, with `MAX_CLOCK_SKEW_SECONDS = 120.0`.
   - Collect samples of `frame.at - charger_ts` for the start request, the stop request, and each MeterValues frame (using the latest entry of each).
   - `clock_skew_s = round(statistics.median(samples), 1)`, or None when there are no samples.
   - `clock_suspect |= abs(clock_skew_s) > 120`.
10. **`zone_assumed`** is True when any timestamp that was used had no zone.
11. **`incomplete`** = `gap_overlap or start.incomplete or (stop is not None and stop.incomplete)`.
12. **Energy**, which depends on whether readings were loaded:
    - **Without loaded readings** (`raw.meter_values is None`, a stopped session in a listing without quarters):
      - energy = `round(meterStop - meterStart)`; when that is negative, energy is None and `anomaly` is set;
      - covered from start to stop;
      - `quarters` is None.
    - **With loaded readings:** call `allocate(MeterPoint(start_at, meter_start), readings, stop_point_or_None)`. Take its energy and covered range, and OR its anomaly into `anomaly`. Fill `quarters` only when `with_quarters` is set; otherwise leave it None.

Every flag is a plain `bool`. Only `clock_skew_s` can be None.

## Orchestration (`charge_session_query.py`)

**Query dataclasses**

```python
DEFAULT_TZ = "Europe/Brussels"

def default_zone() -> ZoneInfo:
    return ZoneInfo(DEFAULT_TZ)

@dataclass(frozen=True, slots=True)
class ChargeSessionQuery:
    filter: SessionFilter = SessionFilter()
    status: str | None = None
    quarters: bool = False
    format: str = "json"
    csv_style: str = "rfc"
    tz: ZoneInfo = field(default_factory=default_zone)

@dataclass(frozen=True, slots=True)
class ChargeSessionDetailQuery:
    format: str = "json"
    csv_style: str = "rfc"
    tz: ZoneInfo = field(default_factory=default_zone)
```

No `ZoneInfo` is built at import time.

**Entry points**

```python
def list_charge_sessions(conn, query: ChargeSessionQuery, *, now: float, clock=time.thread_time) -> Rendered
def charge_session_detail(conn, session_id: int, query: ChargeSessionDetailQuery, *, now: float,
                          clock=time.thread_time) -> Rendered | None
```

- Only the SQL runs inside `queries.read_transaction(conn, clock)`: `find_anchors` or `find_anchor`, then `load_sessions`.
  - The list loads readings when `query.quarters` is set.
  - The detail always loads readings.
- Assembly and rendering happen after the `with` block.
- The detail returns None when `find_anchor` or `assemble` returns None. The list keeps only the sessions that are not None.

**Dispatch tables**

```python
_STATUS = {None: lambda s: True, "running": lambda s: s.in_progress, "stopped": lambda s: not s.in_progress}
LIST_RENDERERS = {"json": json_view.render_list}
DETAIL_RENDERERS = {"json": json_view.render_detail}
```

T7 adds `"csv"` to both renderer tables.

## `json_view.py`

- Field names and order follow the JSON example in the README.
- Timestamps go through `iso_utc`.
- `energy_kwh = round(wh / 1000, 3)`, or None.
- `meter_*_wh` is an `int` when the value is integral.
- `session_id` is a string.
- Each quarter contains:
  - `start`, and `end` = start + 900;
  - `local_day` and `local_start`, from `local_label(start, query.tz)`;
  - `covered_from`, `covered_to`, `energy_wh` and `energy_kwh`;
  - `quality`: `"measured"` or `"estimated"`;
  - `max_gap_s`, rounded to 0.1.
- `quarters` is null when the session has none loaded.
- A list returns `{"sessions": [...], "next": cursor_or_null, "tz": query.tz.key}`. A detail returns the session object plus `"tz"`.
- Serialize with `compact_json.dumps_bytes` (`compact_json.py:14`), with content type `application/json`.

## Tests (`tests/test_charge_session_query.py`)

Build stores with the T3 builders (`charge_start`, `charge_meter_values`, `charge_stop`, `withheld_start`) and the `monitor_conn` fixture.

**Worked example and listing**
- **Worked example, detail:** quarters 960 / 1800 / 180, the first `local_start` is `2026-12-17T11:00:00+01:00`, `energy_wh` 2940, `energy_kwh` 2.94.
- **Listing without quarters:** `quarters` is null, and every flag is a `bool`.
- **Listing with quarters:** the quarters are present.

**Exclusions**
- A start answered `Blocked` is not listed, and its detail is None.
- A withheld session is excluded.

**Readings**
- Readings reported per phase only are summed.

**Running and missing stop**
- A running session has `in_progress`.
- `status=running` and `status=stopped` filter correctly.
- A later start sets `stop_missing`. Tx-less readings after the last tx-matching reading are ignored, so no extra quarters appear.

**Missing meterStart**
- The earliest reading becomes the baseline, and `anomaly` is set.

**Flags**
- `incomplete` is set by a gap row.
- A 10-minute clock skew sets `clock_suspect`.
- A naive timestamp sets `zone_assumed`.

**Transaction-id collision days apart**
- Each session keeps its own energy. Add a comment that `queries.session_summary` would merge them.

**DST night**
- Session from 2026-10-25 00:30Z to 01:30Z: 4 quarters with local starts `02:30+02:00`, `02:45+02:00`, `02:00+01:00` and `02:15+01:00`. That is four distinct local times but only two distinct offsets.

**Time limit**
- `monkeypatch.setattr(queries, "_PROGRESS_STEPS", 1)` together with `clock_expiring_on_call(monkeypatch, payload_blob, "decode")`, imported from `test_monitor_queries`. The result is unchanged, which proves decoding happens outside the limit.
- `ReadTooLarge` propagates out of `list_charge_sessions` when `session_locator.MAX_METER_FRAMES` is monkeypatched low.

**Time zone**
- `ZoneInfo("Europe/Brussels")` resolves, which shows tzdata is available.

## Verify

```
uv run pytest tests/test_charge_session_query.py
uv run pytest
uvx ruff check . && uvx ruff format --check .
```

## Conventions

- `uv run pytest` and ruff (check and format) pass.
- Make atomic commits, each green on its own. Suggested order: the tzdata dependency, then `rendered.py` with assembly and its tests, then orchestration with the JSON view.
- Use small single-responsibility functions and dispatch tables; otherwise match the existing style.
- End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not push.
