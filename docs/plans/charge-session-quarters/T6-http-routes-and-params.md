# T6: HTTP routes and query parameters (JSON)

**Goal:** expose `GET /api/charge-sessions` and `GET /api/charge-sessions/{session_id}` on the Monitor API, with strict query-parameter parsing.

**Depends on:** T5. **Used by:** T7, T8, T9.

Read [README.md](README.md) first, especially the Endpoints section.

## Files

- `ocpp_2w_proxy/monitor/charge_sessions/query_params.py` (new)
- `tests/test_charge_session_params.py` (new)
- `ocpp_2w_proxy/monitor/api.py`
- `tests/test_monitor_api.py`

## Shared contracts

```python
# queries.py (T3)
class ReadTooLarge(ReadTimeLimit): ...
# InvalidCursor already exists in queries.py

# session_locator.py (T3)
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

# charge_session_query.py (T5)
DEFAULT_TZ = "Europe/Brussels"
ChargeSessionQuery(filter, status, quarters, format, csv_style, tz)
ChargeSessionDetailQuery(format, csv_style, tz)
LIST_RENDERERS, DETAIL_RENDERERS
def list_charge_sessions(conn, query, *, now, clock=time.thread_time) -> Rendered
def charge_session_detail(conn, session_id: int, query, *, now, clock=time.thread_time) -> Rendered | None
```

## `query_params.py`

Follow `exchange_filters.py:24-91`:
- reuse `INTEGER` and `SQLITE_INTEGER_RANGE` (`:20-21`);
- follow the `_bad` pattern (`:75`) and the `_PARSERS` dispatch table (`:79`);
- import `HttpError` with `from ...minihttp import HttpError`.

**Constants:** `DEFAULT_LIMIT = 50`, `MAX_LIMIT = 200`. `DEFAULT_TZ` comes from `charge_session_query`.

**Functions**

```python
def parse_charge_session_query(params) -> ChargeSessionQuery
def parse_charge_session_detail_query(params) -> ChargeSessionDetailQuery
```

**General rules**
- An unknown key gives 400 `unknown query parameter 'x'`.
- Empty values are ignored.
- Parse `tz` first, because `since` and `until` depend on it. Call `ZoneInfo(name)`; catching `(ZoneInfoNotFoundError, ValueError)` gives 400 "tz must be an IANA time zone".

**`since` / `until`**
- A value matching `^-?[0-9]+(\.[0-9]+)?$` is an epoch.
- Anything else goes through `datetime.fromisoformat`. A date-only value parses to naive midnight. A naive value gets `replace(tzinfo=tz)`, which makes the result DST-safe.
- A value that cannot be parsed gives 400. So does `since >= until`.

**Other list parameters**

| Parameter | Rule |
|---|---|
| `charger` | text |
| `connector` | integer, at least 1 |
| `status` | `running` or `stopped` |
| `quarters` | `0` or `1` |
| `format` | a key of `LIST_RENDERERS` |
| `csv_style` | `rfc` or `eu` |
| `limit` | integer, at least 1, silently clamped to 200 |
| `before` | text |

- Then set `quarters = quarters or format == "csv"`.
- The detail accepts only `format` (a key of `DETAIL_RENDERERS`), `csv_style` and `tz`.

## `api.py`

```python
async def _charge_sessions(self, request, match) -> Content:
    query = parse_charge_session_query(request.query)
    try:
        rendered = await self._reader.run(partial(list_charge_sessions, now=self._clock()), query)
    except InvalidCursor:
        raise HttpError(400, "bad_request", "before is not a cursor from next") from None
    return _rendered(rendered)

async def _charge_session(self, request, match) -> Content:
    session_id = _stored_integer(match["session_id"], "charge session")
    query = parse_charge_session_detail_query(request.query)
    rendered = await self._reader.run(partial(charge_session_detail, now=self._clock()), session_id, query)
    return _rendered(_found(rendered, "charge session"))
```

- Add `_rendered(r: Rendered) -> Content`, which returns `Content(200, r.body, r.content_type, JSON_HEADERS + r.headers)`. `JSON_HEADERS` (`minihttp.py:33`) adds nosniff and no-store, which suit CSV too.
- Widen the type hint of `_found` (`api.py:153`) so it accepts `Rendered | None`.
- Add two entries to `ROUTES` (`api.py:109-117`):
  - `r"/api/charge-sessions"` → `_charge_sessions`
  - `r"/api/charge-sessions/(?P<session_id>[0-9]{1,19})"` → `_charge_session`
- In `MonitorApi.handle`, catch `ReadTooLarge` **before** the `ReadTimeLimit` handler (`:66-69`), because it is a subclass. Answer 503 with code `query_too_large` and the message "too many meter values; narrow the filters".
- Check how the existing handlers name and read `self._reader` and `self._clock`, and match them.

## Tests

### Parameters (`tests/test_charge_session_params.py`)

- **Defaults:** limit 50, tz Europe/Brussels, format json, quarters False.
- `limit=500` gives 200.
- **400 for each of:** `format=xml`, `connector=0`, `status=x`, `csv_style=x`, `tz=Nope/Zone`, `tz=../etc`, `since=abc`, `since >= until`, and an unknown key.
- `since=2026-03-29&until=2026-03-30` (Brussels) give 1774738800.0 and 1774821600.0. That is a 23-hour day, because of the switch to summer time.
- ISO with `Z`, naive ISO read in `tz`, and epoch values all parse.
- `format=csv` implies quarters. This only needs to pass once T7 has registered `csv`; until then, test it by monkeypatching a `csv` entry into `LIST_RENDERERS`.

### API (`tests/test_monitor_api.py`)

- The list gives 200 with JSON and the documented keys.
- `quarters=1` returns the worked example's quarters.
- The detail gives 200.
- An unknown id gives 404, and so does the id of a MeterValues exchange.
- A bad `before` cursor gives 400.
- `/api/sessions/10216` still works.
- Monkeypatching `api.list_charge_sessions` to raise `ReadTooLarge` gives 503 `query_too_large`.
- Add the new route to the nosniff/no-store test (`tests/test_monitor_api.py:214`).

## Verify

```
uv run pytest tests/test_charge_session_params.py tests/test_monitor_api.py
uv run pytest
uvx ruff check . && uvx ruff format --check .
```

## Conventions

- `uv run pytest` and ruff (check and format) pass.
- Make atomic commits (parameter parsing, then routes), each green on its own.
- Use dispatch tables for the parameter parsers; otherwise match the existing style.
- End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not push.
