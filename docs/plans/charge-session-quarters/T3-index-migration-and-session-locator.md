# T3: Index migration, read helpers, session locator, test builders

**Goal:** all the SQL for charge sessions. Covers:
- two partial indexes, added by migration v3;
- public read helpers in `queries.py`;
- `session_locator.py`, which finds sessions and loads their raw rows inside the read time limit;
- test builders that later tasks reuse.

**Depends on:** none. **Used by:** T5 and later tasks; the test builders are used by T5–T9.

Read [README.md](README.md) first for context and decisions.

## Files

- `ocpp_2w_proxy/monitor/db.py`
- `ocpp_2w_proxy/monitor/queries.py`
- `ocpp_2w_proxy/monitor/charge_sessions/__init__.py`: create it with exactly the content below if it does not exist. If it exists (T2 created it), leave it alone.
- `ocpp_2w_proxy/monitor/charge_sessions/session_locator.py` (new)
- `tests/monitor_events.py`
- `tests/test_monitor_db.py`
- `tests/test_charge_session_locator.py` (new)

## Shared contracts

```python
# charge_sessions/__init__.py: exact content
"""Charge sessions and their energy per clock quarter-hour, reconstructed on read from the monitor store."""

# queries.py
def read_transaction(conn, clock) -> ContextManager[None]          # renamed from _reading
def parse_cursor(text: str) -> tuple[float, int]                    # renamed from _parse_cursor; raises InvalidCursor
def format_cursor(started_at: float, rowid: int) -> str
class ReadTooLarge(ReadTimeLimit): ...

# session_locator.py: every field has a default
@dataclass(frozen=True, slots=True)
class SessionFilter:
    charger: str | None = None
    connector: int | None = None
    since: float | None = None
    until: float | None = None
    before: str | None = None
    limit: int = 50
```

## Commit 1: migration v3

Add `_SESSION_INDEXES_V3` after `_LINK_NOTES_V2` (`db.py:84`):

```sql
CREATE INDEX exchanges_starts ON exchanges (started_at) WHERE action = 'StartTransaction';
CREATE INDEX exchanges_charger_starts ON exchanges (charger_id, started_at) WHERE action = 'StartTransaction';
```

Then set `MIGRATIONS = (_SCHEMA_V1, _LINK_NOTES_V2, _SESSION_INDEXES_V3)`.

Write `action = '...'`, not `IN (...)`: the SQLite 3.46 planner ignores a partial index written with `IN`.

**Test,** modelled on `test_a_version_1_database_keeps_its_links_and_gains_their_note` (`tests/test_monitor_db.py:48`): a version-2 database migrates to version 3, keeps its rows, and has both indexes (check `sqlite_master`).

## Commit 2: `queries.py` helpers (no behaviour change)

- Rename `_reading` to `read_transaction` (`:195`). Its call sites are `:80`, `:107`, `:124` and `:160`.
- Rename `_parse_cursor` to `parse_cursor` (`:294`).
- Add `format_cursor(started_at, rowid)` and use it inside `_cursor` (`:289`).
- Add `class ReadTooLarge(ReadTimeLimit)` with the docstring "A read that would load more rows than a request may decode." It is raised from Python inside the read transaction, so the existing re-raise at `:214` covers it, and the rollback still runs.
- `_PROGRESS_STEPS` stays in `queries.py`.
- Update any tests that refer to the old names.

## Commit 3: `session_locator.py`

Every function here runs **inside** `queries.read_transaction` and opens no transaction of its own. It only runs SQL and returns undecoded rows; T5 does the decoding after the transaction.

**Constants:** `RECEIVE_SLACK_SECONDS = 300.0`, `MAX_SESSION_SECONDS = 31 * 86400`, `MAX_METER_FRAMES = 10_000`.

**Dataclasses** (frozen, slots):
- `SessionFilter`, as in the contract.
- `RawFrame(at, dir, msg_type, payload)`. The payload is still encoded by `payload_blob`.
- `RawExchange(rowid, exchange_id, charger_id, started_at, transaction_id, connector_id, id_tag, incomplete, frames: tuple[RawFrame, ...])`. It holds only `peer='charger'` frames, ordered by `at, rowid`.
- `Anchor(rowid, exchange_id, charger_id, started_at, transaction_id)`.
- `RawSession(anchor, start: RawExchange, stop: RawExchange | None, meter_values: tuple[RawExchange, ...] | None, next_start_at: float | None, gap_overlap: bool)`.

**Functions:**

```python
def find_anchors(conn, filter: SessionFilter) -> tuple[list[Anchor], str | None]   # (anchors, next cursor)
def find_anchor(conn, exchange_id: int) -> Anchor | None
def load_sessions(conn, anchors, *, with_readings: bool, now: float,
                  max_meter_frames: int = MAX_METER_FRAMES) -> list[RawSession]
```

### Anchors

```sql
SELECT id, exchange_id, charger_id, started_at, transaction_id FROM exchanges
WHERE action = 'StartTransaction' AND transaction_id IS NOT NULL
  [AND charger_id = ?] [AND connector_id = ?] [AND started_at >= ?] [AND started_at < ?] [AND (started_at, id) < (?, ?)]
ORDER BY started_at DESC, id DESC LIMIT ?        -- limit + 1
```

- Build the optional conditions from a table, the way `queries._EQUALS` does (`:225-231`).
- `before` is parsed with `queries.parse_cursor`, which raises `InvalidCursor`.
- When more than `limit` rows come back, keep `limit` of them and set the next cursor to `format_cursor(started_at, id)` of the last one kept.
- `find_anchor` uses the same fixed conditions with `exchange_id = ?`. `transaction_id IS NOT NULL` excludes withheld starts.

### For each anchor

- **Exchange rows and frames.** Load the exchange rows. Then load the charger frames of every start and stop rowid in one query: `... FROM frames WHERE exchange_rowid IN (...) AND peer = 'charger' ORDER BY exchange_rowid, at, rowid`.
- **Next start**, the next session on the same connector:
  ```sql
  SELECT started_at FROM exchanges
  WHERE action = 'StartTransaction' AND transaction_id IS NOT NULL AND charger_id = ? AND connector_id IS ?
    AND (started_at, id) > (?, ?) ORDER BY started_at, id LIMIT 1
  ```
- **Stop:**
  ```sql
  SELECT ... FROM exchanges
  WHERE transaction_id = ? AND +charger_id = ? AND action = 'StopTransaction'
    AND +started_at >= ? AND +started_at < ? ORDER BY started_at, id LIMIT 1
  ```
  - The unary `+` forces the `exchanges_transaction` index.
  - The lower bound is the start's `started_at`.
  - The upper bound is `next_start_at + RECEIVE_SLACK_SECONDS` when there is a next start, otherwise `start + MAX_SESSION_SECONDS`.
  - Matching on charger and on the time window prevents transaction-id collisions.
- **Receive-time window** for the MeterValues:
  - `lo = start.started_at`;
  - `hi = stop.started_at + RECEIVE_SLACK_SECONDS` when there is a stop;
  - otherwise `hi = min(next_start_at or now, lo + MAX_SESSION_SECONDS)`.

### MeterValues

Load them when `with_readings` is set, or when there is no stop:

```sql
SELECT e.id, e.exchange_id, e.charger_id, e.started_at, e.transaction_id, e.connector_id, e.id_tag,
       e.incomplete, f.at, f.dir, f.msg_type, f.payload
FROM exchanges e JOIN frames f ON f.exchange_rowid = e.id
WHERE e.charger_id = ? AND e.action = 'MeterValues' AND e.started_at BETWEEN ? AND ?
  AND (e.transaction_id = ? OR (e.transaction_id IS NULL AND e.connector_id = ?))
  AND f.peer = 'charger' AND f.dir = 'in' AND f.msg_type = 'call'
ORDER BY e.started_at, e.id LIMIT ?
```

- The `LIMIT` is the remaining budget plus 1.
- Keep a running total across all anchors of the request. When it goes over `max_meter_frames`, raise `ReadTooLarge("too many meter values; narrow the filters")`.
- When `meter_values` is not loaded, it is None.

### Gaps

```sql
SELECT 1 FROM monitor_gaps WHERE charger_id = ? AND from_at <= ? AND to_at >= ? LIMIT 1
```

The parameters are `(charger, hi, lo)`. A hit sets `gap_overlap = True`.

## Test builders (`tests/monitor_events.py`)

Reuse `received`, `sent` and `decided` (`:20-29`) and `store` (`:56`).

- `iso(epoch) -> str`: UTC ISO with a `Z` suffix and milliseconds, the way the real charger writes it.
- `charge_start(at, *, wire="st", tx=10216, connector=1, meter_start=1_000_000, timestamp=None, status="Accepted", charger=CP)` writes:
  - the charger call, with idTag `***4F2A` and `timestamp` defaulting to `iso(at)`;
  - the primary leg, and its result `{"transactionId": tx, "idTagInfo": {"status": status}}`;
  - `sent(at + 0.03, "charger", CallResult(...))`, the reply to the charger.
- `withheld_start(at, *, wire="ws", tx=FIRST_WITHHELD_TX, connector=1)` writes the call, a `WITHHELD_UNAUTHORIZED` decision, and the Invalid result sent to the charger.
- `charge_meter_values(at, wire, samples, *, tx=10216, connector=1, charger=CP)`:
  - each sample is `(timestamp_str, sampledValue_list)`, or the shorthand `(timestamp_str, wh)`, which becomes one Energy.Active.Import.Register value in Wh;
  - `tx=None` leaves out `transactionId`.
- `charge_stop(at, wire, *, tx=10216, meter_stop, timestamp=None, reason="Local", transaction_data=None)`.

Look at how the existing builders produce `ExchangeEvent`s and mirror them. Each builder returns events that `store(...)` can write.

## Tests (`tests/test_charge_session_locator.py`)

Use the `monitor_conn` fixture (`tests/conftest.py:124`). Wrap each call in `with read_transaction(conn, time.thread_time):`.

**Anchors**
- They come back newest first.
- The charger, connector, `since` and `until` filters each work; `until` is exclusive.
- Keyset paging with limit 1, 2 and 3 visits each of 3 sessions exactly once.
- An invalid `before` raises `InvalidCursor`.
- A withheld start is not an anchor, for both `find_anchors` and `find_anchor`.

**Attribution**
- **Transaction-id reuse:** two sessions with tx 10216 on one charger (a day apart) and one on another charger each get only their own Stop and MeterValues.
- A tx-less MeterValues on the same connector inside the window is included; one on another connector is not.
- A MeterValues 200 s after the Stop is included; one 400 s after is not.

**Running sessions**
- A running session has `next_start_at` None and loads its MeterValues even with `with_readings=False`.
- When a later start exists on the same connector, `next_start_at` is set.

**Gaps and budget**
- `gap_overlap` is set when a `Gap` row overlaps the session. Write the row with `db.write_batch(WriteBatch(gaps=[...]))`.
- `max_meter_frames=3` with 4 frames raises `ReadTooLarge`, and `conn.in_transaction` is False afterwards.

**EXPLAIN QUERY PLAN**
- The anchor query uses `exchanges_charger_starts` with a charger filter and `exchanges_starts` without one.
- The Stop lookup uses `exchanges_transaction`.
- Do **not** assert the plan of the MeterValues query: it changes with statistics.

## Acceptance

- The existing query tests still pass after the renames.
- The new package has no SQL outside `session_locator.py`.

## Verify

```
uv run pytest tests/test_monitor_db.py tests/test_monitor_queries.py tests/test_charge_session_locator.py
uvx ruff check . && uvx ruff format --check .
```

## Conventions

- `uv run pytest` and ruff (check and format) pass.
- Make atomic commits: migration, then helpers, then locator plus builders. Each must be green on its own.
- Use small single-responsibility functions and dispatch tables; otherwise match the existing style.
- End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not push.
