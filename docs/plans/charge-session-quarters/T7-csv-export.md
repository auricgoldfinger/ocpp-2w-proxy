# T7: CSV export

**Goal:** a CSV renderer with one row per quarter, for spreadsheet bill checks. It is selected with `format=csv`, and `csv_style=eu` suits Belgian and Dutch Excel.

**Depends on:** T6. **Used by:** T8.

Read [README.md](README.md) first.

## Files

- `ocpp_2w_proxy/monitor/charge_sessions/csv_export.py` (new)
- `ocpp_2w_proxy/monitor/charge_sessions/charge_session_query.py`: register `"csv"` in both `LIST_RENDERERS` and `DETAIL_RENDERERS`
- `tests/test_charge_session_csv.py` (new)
- `tests/test_monitor_api.py`

## Shared contracts

```python
# rendered.py (T5)
@dataclass(frozen=True, slots=True)
class Rendered:
    body: bytes
    content_type: str
    headers: tuple[tuple[str, str], ...] = ()

# renderer signatures
def render_list(sessions: Sequence[ChargeSession], next_cursor: str | None, query: ChargeSessionQuery) -> Rendered
def render_detail(session: ChargeSession, query: ChargeSessionDetailQuery) -> Rendered
```

`ChargeSession`, `ChargeSessionQuery` and `ChargeSessionDetailQuery` are defined in T5. `iso_utc` and `local_label` come from T4's `charger_time.py`.

## Output

- Write with `csv.writer(StringIO(), delimiter=sep, lineterminator="\r\n")` and encode the result as UTF-8. The content type is `text/csv; charset=utf-8`.
- Choose the style from a dispatch table:
  - `rfc`: `,` separator and `.` decimal point.
  - `eu`: `;` separator and `,` decimal comma, made by `str.replace(".", ",")` on the formatted numbers.
- **Headers:**
  - `Content-Disposition: attachment; filename="charge-sessions.csv"`, or `charge-session-{id}.csv` for the detail.
  - `X-Next-Cursor: <cursor>` when there is a next page.

## Columns

```
session_id, charger_id, connector_id, transaction_id, id_tag,
session_started_at, session_stopped_at, stop_reason, session_energy_wh, session_energy_kwh,
in_progress, stop_missing, incomplete, anomaly, clock_suspect,
quarter_start, quarter_end, local_day, local_time, covered_from, covered_to,
energy_wh, energy_kwh, quality, max_gap_s
```

`local_time` is the local start of the quarter, written as `YYYY-MM-DD HH:MM`, so Excel recognises it as a date and time.

## Rows and values

- Write one row per quarter, repeating the session columns. A session with no quarters gets one row with the quarter columns empty.
- **Values:**
  - booleans as `true` / `false`;
  - None as an empty cell;
  - kWh with 3 decimals (`0.960`), `max_gap_s` with 1 decimal, Wh as an int;
  - timestamps through `iso_utc`.
- **Formula-injection guard:** every `str` cell that starts with `=`, `+`, `-`, `@`, `\t` or `\r` gets a `'` prefix. Numbers are never prefixed, so negative numbers stay untouched. Apply the guard to every string cell, not only id_tag.

## Tests

**`tests/test_charge_session_csv.py`**
- **Worked example:** 3 rows with `energy_kwh` `0.960`, `1.800` and `0.180`, and the quarters' Wh add up to the session's Wh.
- `csv_style="eu"` gives `;` separators and `0,960`.
- A session without quarters gives exactly one row.
- `=cmd` becomes `'=cmd`, and a value starting with a tab is guarded too.
- The output round-trips through `csv.reader`, with `\r\n` line endings.

**`tests/test_monitor_api.py`**
- The correct content type and attachment header are sent.
- With `limit=1` and 2 sessions, the `X-Next-Cursor` header is present.
- `format=csv` on the detail gives 200.

## Verify

```
uv run pytest tests/test_charge_session_csv.py tests/test_monitor_api.py
uv run pytest
uvx ruff check . && uvx ruff format --check .
```

## Conventions

- `uv run pytest` and ruff (check and format) pass.
- Make atomic commits, each green on its own.
- Use small single-responsibility functions and a dispatch table for the CSV styles; otherwise match the existing style.
- End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not push.
