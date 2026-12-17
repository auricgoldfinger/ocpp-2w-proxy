# Charge sessions with kWh per quarter-hour

This is a Monitor web service that lists past charge sessions with their information. For each session it gives the energy delivered in every clock-aligned quarter-hour (:00, :15, :30, :45, counting from 00:00), so the owner can check dynamic-tariff bills and capacity-tariff peaks.

This folder is an implementation plan split into self-contained tasks. Each `T*.md` file can be handed to a separate agent. Read this README first, then only your own task file.

## How this plan was produced

1. A functional analyst and a data analyst worked in parallel.
2. A domain expert in OCPP 1.6 metering answered their open questions.
3. The owner decided the business questions.
4. A senior developer wrote the task breakdown.
5. An independent reviewer checked the breakdown against the code. Its findings are folded in.

## Why compute on read

The proxy's built-in Monitor already stores every StartTransaction, MeterValues and StopTransaction in SQLite (`ocpp_2w_proxy/monitor/db.py`). It also has an energy-register parser (`monitor/meter_values.py`) and a basic session summary (`monitor/queries.py:122`).

So everything is computed when a request reads the data, inside the Monitor's read-only SqliteWorker. The relay path does not change, and no new persistent tables are needed. Relay latency keeps absolute priority (`docs/plans/flow-monitor.md`).

## Decisions

| Topic | Decision |
|---|---|
| Where | Extend the Monitor API and compute on the fly in the read-only SqliteWorker. |
| History | The Monitor's 90-day retention is enough. **No new persistent tables** (owner). |
| Rejected sessions | **Exclude** withheld sessions, and starts answered with anything other than Accepted (owner). |
| Formats | **JSON and CSV** (owner). `format=csv` gives one row per quarter. `csv_style=eu` uses a `;` separator and a decimal comma, for Excel with Belgian or Dutch regional settings. |
| Time zone | Quarter boundaries are UTC instants, output as UTC ISO with a `Z` suffix. `tz` (default Europe/Brussels) only sets the local labels and how naive or date-only `since`/`until` values are read. |
| Allocation | Linear interpolation of the cumulative Energy.Active.Import.Register between readings, computed exactly with `fractions.Fraction`. Largest-remainder rounding makes the quarters add up exactly to meterStop − meterStart. Quarters with zero energy are included. |
| Quality | A boundary is measured when the readings either side of it are at most 120 s apart. A quarter is measured when both of its boundaries are. Each quarter exposes `max_gap_s`. |
| Phases | When there is no total value, sum L1+L2+L3. This fixes the first-phase bug at `meter_values.py:51`. Prefer location Outlet, then Inlet. Skip SignedData. |
| Timestamps | Use the charger's timestamps, never the receive time. Flag `clock_suspect` when the median skew is over 120 s. |
| Identity | `session_id` is the StartTransaction exchange id. Never look up by `transaction_id` alone. The existing `session_summary` collision goes on the ROADMAP. |
| Anchors | Sessions are found **only through their StartTransaction**. A session whose Start has been purged by retention is not listed. |
| ClockAlignedDataInterval=900 | The proxy will not set it. When the charger does send Sample.Clock readings, the algorithm uses them like any other reading. |

## Prerequisites

- The Monitor must be enabled with `[monitor] enabled = true`. It is off by default.
- Data only exists from the moment the Monitor was enabled. History is limited to retention, which defaults to 90 days.
- The Monitor listens on 127.0.0.1 by default (`monitor_config.py:21`). The Bruno `production` environment assumes it listens on the LAN at 192.168.0.10.

## Tasks and dependencies

| Task | File | Depends on |
|---|---|---|
| T1 | [T1-meter-register-phase-sum.md](T1-meter-register-phase-sum.md): fix energy register selection | none |
| T2 | [T2-quarter-allocation.md](T2-quarter-allocation.md): pure quarter allocation | none |
| T3 | [T3-index-migration-and-session-locator.md](T3-index-migration-and-session-locator.md): migration, read helpers, SQL locator, test builders | none |
| T4 | [T4-timestamp-and-register-parsing.md](T4-timestamp-and-register-parsing.md): timestamp and register parsing | T1 |
| T5 | [T5-session-assembly-query-json.md](T5-session-assembly-query-json.md): assembly, orchestration, JSON | T2, T3, T4 |
| T6 | [T6-http-routes-and-params.md](T6-http-routes-and-params.md): HTTP routes and parameters | T5 |
| T7 | [T7-csv-export.md](T7-csv-export.md): CSV export | T6 |
| T8 | [T8-docs-and-bruno.md](T8-docs-and-bruno.md): docs and Bruno | T6, T7 |
| T9 | [T9-latency-perf-guard.md](T9-latency-perf-guard.md): latency and performance guard | T6 |

```
T1 ──► T4 ──┐
T2 ─────────┼──► T5 ──► T6 ──┬──► T7 ──► T8
T3 ─────────┘                ├──────────► T8
                             └──► T9
```

T1, T2 and T3 can run in parallel. T7 and T9 can run in parallel.

## Architecture

### Facts verified against the code

- **The reply to the charger is stored.** It is recorded with `peer='charger'`, `dir='out'` and `msg_type='result'` (`session.py:248`, `:340-342`, `rows.py:99`). CallResult payloads are always stored in full, and redaction (`redact.py:71-78`) keeps `idTagInfo.status`.
- **Withheld starts have no transaction id.** Their `exchanges.transaction_id` is NULL (`projection.py:163-172`, `session.py:210-217`). So the condition `transaction_id IS NOT NULL` drops withheld and unanswered starts. Withheld Stop and MeterValues messages are never reached, because sessions are only found through their Start.
- **Starts rejected by the primary do have a transaction id.** They are excluded after the charger-out result has been decoded, so a page can hold fewer sessions than `limit`.
- **The phase fix changes other figures.** `meter_values.py:51` feeds `headline.py:40-41` and `session_summary` (`queries.py:140`). Headlines are written when an exchange is stored. So T1 changes **new** headlines and the energy in `/api/sessions`. Headlines that are already stored keep their old value.
- **Known collision.** `session_summary` filters on `transaction_id` alone (`queries.py:125-128`; `_latest` at `:349-354`). It goes on the ROADMAP and is not fixed here.
- **Read time limit.** `queries._reading` (`:195-218`) enforces a 250 ms CPU limit and raises `ReadTimeLimit`, which becomes a 503 response. An exception subclass raised from Python is re-raised at `:214`, and the rollback still runs. Payloads must therefore be decoded after the `with` block.
  - The test helper `clock_expiring_on_call(monkeypatch, owner, name)` lives in `tests/test_monitor_queries.py`. `tests` is on the pythonpath (`pyproject.toml:20`).
  - `check_every_step` in that module is a fixture. In new test modules, call `monkeypatch.setattr(queries, "_PROGRESS_STEPS", 1)` directly instead of importing the fixture: ruff flags an imported fixture as F401/F811.
- **Migrations** are an append-only list, `db.MIGRATIONS` (`db.py:87`), tracked with `user_version`, which is currently 2. They run at startup, before any charger connects.
- **SQLite query planner** (version 3.46, checked with and without ANALYZE):
  - A partial index with `WHERE action IN (...)` is not used. Write `action = '...'` instead.
  - The partial Start indexes are used for keyset listing.
  - A unary `+` forces the `exchanges_transaction` index for the per-transaction lookups.
  - For the main MeterValues query the planner picks `exchanges_charger_started` or `exchanges_started` depending on statistics. Do not assert its plan in tests.
- **tzdata.** The `python:3.14-slim` image (Debian trixie) ships no tzdata, so `ZoneInfo("Europe/Brussels")` would fail inside it. T5 adds the `tzdata` PyPI dependency. Never build a `ZoneInfo` at import time.
- **Exchange ids** are about 19 digits long (`randbits(30) << 32`, `ocpp.py:85`). They are emitted as strings in JSON. Excel loses their precision.
- **Commands:**
  - Tests: `uv run pytest`.
  - Lint and format: `uvx ruff check . && uvx ruff format --check .` (line length 120).
  - Performance tests: `-m perf`.

### New package `ocpp_2w_proxy/monitor/charge_sessions/`

| Module | Task | Responsibility |
|---|---|---|
| `__init__.py` | T2 or T3 | Docstring only (see shared contracts) |
| `quarter_allocation.py` | T2 | Pure, stdlib only: cleans the points, interpolates onto UTC quarters with Fraction, applies largest-remainder rounding, and works out quality and `max_gap_s` |
| `session_locator.py` | T3 | All the SQL: keyset Start anchors, Stop and next-start lookup, MeterValues candidates, gap overlap, frame budget. Returns undecoded `Raw*` dataclasses. Runs inside `queries.read_transaction` |
| `charger_time.py` | T4 | Pure: OCPP timestamp → epoch plus `zone_assumed`; `iso_utc`; `local_label` |
| `energy_register.py` | T4 | Pure: `meterValue[]` → timestamped register readings in Wh, through `meter_values.register_value` |
| `rendered.py` | T5 | The `Rendered` dataclass, shared by the query module and the renderers |
| `session_assembly.py` | T5 | `RawSession` → `ChargeSession`: decoding, the Accepted filter, reading attribution, baseline, flags, clock skew, `allocate` |
| `charge_session_query.py` | T5 | The reader-thread entry points `list_charge_sessions` and `charge_session_detail`, the status filter, and the renderer dispatch tables |
| `json_view.py` | T5 | JSON renderer → `Rendered` |
| `query_params.py` | T6 | HTTP query → query dataclasses, with 400 on bad input (follows the `exchange_filters.py` pattern) |
| `csv_export.py` | T7 | CSV renderer → `Rendered` |

**Existing files that change:**
- `meter_values.py` (T1).
- `queries.py` (T3): renames to `read_transaction` and `parse_cursor`; adds `format_cursor` and `ReadTooLarge`.
- `db.py` (T3): migration v3.
- `api.py` (T6): two routes, and `ReadTooLarge` mapped to 503 `query_too_large`.
- `pyproject.toml` and `uv.lock` (T5): `tzdata`.
- `http_routes.py` does **not** change, because `/api` already dispatches through `ROUTES` (`api.py:109-117`).

### Data flow

```
GET /api/charge-sessions
  → parse_charge_session_query
  → await reader.run(partial(list_charge_sessions, now=clock()), query)
  [reader thread]
     with read_transaction: find_anchors + load_sessions   (SQL only; 250 ms limit; ReadTooLarge over the frame budget)
     then assemble (decode, allocate) → status filter → LIST_RENDERERS[format] → Rendered
  → Content(200, body, content_type, JSON_HEADERS + headers)
```

### Shared contracts

Each task file copies the contracts it touches. If you change a contract, update this section and every task file that copies it.

```python
# charge_sessions/__init__.py: exact content, byte-identical whichever task creates it (T2 or T3):
"""Charge sessions and their energy per clock quarter-hour, reconstructed on read from the monitor store."""

# queries.py (T3)
def read_transaction(conn, clock) -> ContextManager[None]          # renamed from _reading
def parse_cursor(text: str) -> tuple[float, int]                    # renamed from _parse_cursor; raises InvalidCursor
def format_cursor(started_at: float, rowid: int) -> str
class ReadTooLarge(ReadTimeLimit): ...

# meter_values.py (T1)
def register_value(sampled: Any, measurand: str) -> float | None     # Wh / W

# quarter_allocation.py (T2)
MeterPoint(at: float, wh: float)
QuarterEnergy(start: float, covered_from: float, covered_to: float, energy_wh: int, measured: bool, max_gap_s: float)
Allocation(energy_wh: int | None, quarters: tuple[QuarterEnergy, ...], anomaly: bool,
           covered_from: float | None, covered_to: float | None)
def allocate(start: MeterPoint, readings: Sequence[MeterPoint], stop: MeterPoint | None) -> Allocation

# session_locator.py (T3): every field has a default
@dataclass(frozen=True, slots=True)
class SessionFilter:
    charger: str | None = None
    connector: int | None = None
    since: float | None = None
    until: float | None = None
    before: str | None = None
    limit: int = 50

# rendered.py (T5)
@dataclass(frozen=True, slots=True)
class Rendered:
    body: bytes
    content_type: str
    headers: tuple[tuple[str, str], ...] = ()

# renderer signatures (T5 json_view, T7 csv_export)
def render_list(sessions: Sequence[ChargeSession], next_cursor: str | None, query: ChargeSessionQuery) -> Rendered
def render_detail(session: ChargeSession, query: ChargeSessionDetailQuery) -> Rendered
```

### Endpoints

- **`GET /api/charge-sessions`**
  - `charger`: charger id.
  - `connector`: an integer, at least 1.
  - `since` / `until`: an epoch, or an ISO date or datetime. Naive values and plain dates are read in `tz`, so a date means local midnight. `until` is exclusive. Both filter on the **receive time** of the StartTransaction.
  - `status`: `running` or `stopped`.
  - `quarters`: `0` or `1`.
  - `before`: a cursor taken from `next`.
  - `limit`: default 50, at most 200. The cost is bounded by a budget of 5,000 MeterValues frames per request (halved from 10,000 by the T9 fallback); going over it gives 503 `query_too_large`.
  - `format`: `json` or `csv`. `csv` implies quarters.
  - `csv_style`: `rfc` (default) or `eu`.
  - `tz`: an IANA time zone, default Europe/Brussels.
  - An unknown key gives 400. Empty values are ignored.
- **`GET /api/charge-sessions/{session_id}`**: always includes the quarters. Takes `format`, `csv_style` and `tz`. Returns 404 when the session is not found or is excluded.
- `session_id` is the decimal exchange id of the StartTransaction.
- Pagination is keyset on `(exchanges.started_at, id)` of the Start, which is the receive time. It runs newest first and uses the same cursor format as `queries._cursor`. For CSV, the next cursor is sent in the `X-Next-Cursor` header.
- `/api/sessions/{tx}` is unchanged.

### JSON example

This is the worked example used throughout the tests:
- start at 10:07:00 with the register at 1,000,000 Wh;
- readings at 10:14 (1,000,840 Wh) and 10:22 (1,001,800 Wh);
- stop at 10:31:30 with 1,002,940 Wh.

```json
{"sessions":[{"session_id":"4611686018427390001","charger_id":"99224881","connector_id":1,"transaction_id":10216,
 "id_tag":"***4F2A","started_at":"2026-12-17T10:07:00Z","stopped_at":"2026-12-17T10:31:30Z","stop_reason":"Local",
 "meter_start_wh":1000000,"meter_stop_wh":1002940,"energy_wh":2940,"energy_kwh":2.94,
 "covered_from":"2026-12-17T10:07:00Z","covered_to":"2026-12-17T10:31:30Z",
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

- `quarters` is null when quarters were not requested.
- **Every flag is a plain boolean**, computed from whatever was loaded. Only `clock_skew_s` can be null, when there are no skew samples.
- `energy_wh` is an integer and is authoritative.
- In the JSON, `started_at` is the charger's timestamp. The cursor and `since`/`until` use the receive time.

## Risks

1. **GIL contention while decoding.** Bounded by the frame budget and measured in T9, with a yield fallback.
2. **Short pages** after the Accepted and status filters. This is documented; clients follow `next`.
3. **`since`/`until` use the receive time.** A start that the charger queued while offline lands in the period it arrived in. Mitigated: the first page of a listing with `until` also lists the starts received in the 31 days after it whose charger time lies before it, cut down to the period, so no energy falls between two periods.
4. **Offline queues inflate the measured skew.** The median tolerates a minority of such samples.
5. **Migration v3** builds two indexes once at startup, before any charger connects.
6. **T1 changes energy figures.** New headlines and the energy in `/api/sessions` change for chargers that only report per phase. Stored headlines do not change.
7. **Sessions whose Start was purged** are not listed. This is accepted.
8. **tzdata** becomes a runtime dependency, because the slim image has no zone data.
9. **An unknown or missing `idTagInfo.status`** counts as accepted.
10. **A register that resets per session** is flagged as `anomaly` and spread as one straight line.

## End-to-end verification (after all tasks)

1. `uv run pytest`, then `uvx ruff check . && uvx ruff format --check .`, then `uv run pytest -m perf tests/test_monitor_latency.py tests/test_charge_session_perf.py`.
2. **Manual database.** A throwaway scratchpad script uses `db.prepare_writer` and the `tests/monitor_events` builders to store the worked example. Point `[monitor] db_path` at that database.
3. **Live run.** Set `[monitor] enabled = true` (port 8323) and run `uv run python -m ocpp_2w_proxy`. Drive one session: a StartTransaction, three-phase MeterValues every 60 s for about 20 minutes, then a StopTransaction. Add one withheld start (`idTag "0000"`); it must not appear.
4. **curl checks:**
   - `/api/charge-sessions?quarters=1` and `/api/charge-sessions/<id>`: the quarters add up to meterStop − meterStart.
   - `?since=2026-12-01&format=csv&csv_style=eu&limit=1`: CSV with `;`, decimal commas and an `X-Next-Cursor` header.
   - A foreign `Origin` header gives 403. `tz=Nope/Zone` gives 400.
5. **Docker image.** Build it, then run `python -c "from zoneinfo import ZoneInfo; ZoneInfo('Europe/Brussels')"` inside it.
6. **Bruno.** Run the `monitor/` folder against the `local` environment.
7. **Old endpoint.** `/api/sessions/<tx>` still answers, and returns the phase sum for a charger that only reports per phase.

## Conventions (every task)

- `uv run pytest` and `uvx ruff check . && uvx ruff format --check .` pass.
- Make atomic commits as each unit is finished. Every commit must build and pass on its own (the `atomic-commits` skill).
- Keep modules small with one responsibility each. Use dispatch tables instead of long if/elif chains (the `clean-code-principles` skill). Otherwise match the style of the existing code.
- End every commit message with:
  ```
  Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
  ```
- Do not push. Do not touch files outside your task's list unless the task says so.
