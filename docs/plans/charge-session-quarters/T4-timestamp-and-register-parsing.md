# T4: Timestamp and register parsing (pure)

**Goal:** two small pure modules:
- one turns OCPP timestamps into UTC epochs and formats epochs back out;
- one turns a `meterValue[]` list into timestamped energy-register readings in Wh.

**Depends on:** T1 (`meter_values.register_value`). **Used by:** T5, T7.

Read [README.md](README.md) first for context and decisions.

## Files

- `ocpp_2w_proxy/monitor/charge_sessions/charger_time.py` (new)
- `ocpp_2w_proxy/monitor/charge_sessions/energy_register.py` (new)
- `tests/test_charge_session_parsing.py` (new)

The package `__init__.py` is created by T2 or T3.

## Shared contract used

```python
# meter_values.py (T1)
def register_value(sampled: Any, measurand: str) -> float | None     # Wh / W
```

## `charger_time.py`

- **`ChargerTime(at: float, zone_assumed: bool)`**, a frozen slots dataclass.
- **`parse_charger_time(value: object) -> ChargerTime | None`**
  - It accepts only `str`. It calls `datetime.fromisoformat(value.strip())` and returns None on `ValueError`.
  - Python 3.11 and later accept `Z` and date-only values, so no extra branches are needed.
  - A naive result gets `replace(tzinfo=UTC)` and `zone_assumed=True`. Never call `.timestamp()` on a naive datetime, because that uses the host's zone.
  - Reject results that are not finite.
- **`iso_utc(epoch: float) -> str`**: uses `timespec="seconds"` when the epoch is integral, otherwise `"milliseconds"`, and replaces `+00:00` with `Z`.
- **`local_label(epoch: float, tz: ZoneInfo) -> tuple[str, str]`**: returns `(local_day "YYYY-MM-DD", local_start ISO with offset)`, from `datetime.fromtimestamp(epoch, tz)`, at seconds precision.

## `energy_register.py`

- **`Reading(at: float, wh: float, zone_assumed: bool)`**, a frozen slots dataclass.
- **`energy_readings(meter_values: object) -> list[Reading]`**
  - A value that is not a list gives `[]`.
  - For each `dict` entry: parse `entry.get("timestamp")` with `parse_charger_time`, then compute `wh = register_value(entry.get("sampledValue"), ENERGY)`.
  - Skip the entry when either is None or not finite.

## Tests

**Timestamps**
- `Z`, `+01:00` and a nanosecond fraction all parse to the right epoch.
- A naive value is flagged `zone_assumed` and read as UTC, even under `TZ=America/New_York`. Set this with `monkeypatch.setenv("TZ", ...)` and `time.tzset()`, and restore it afterwards.
- Garbage, a number and None all give None.

**Formatting**
- `iso_utc(1797502020.0) == "2026-12-17T10:07:00Z"`.
- A fractional epoch keeps milliseconds, for example `...T10:07:00.250Z`.

**Brussels DST** (`ZoneInfo("Europe/Brussels")`)

| UTC | `local_label` |
|---|---|
| 2026-03-29 00:45Z | `("2026-03-29", "2026-03-29T01:45:00+01:00")` |
| 2026-03-29 01:00Z | `("2026-03-29", "2026-03-29T03:00:00+02:00")` |
| 2026-10-25 00:45Z | `("2026-10-25", "2026-10-25T02:45:00+02:00")` |
| 2026-10-25 01:00Z | `("2026-10-25", "2026-10-25T02:00:00+01:00")` |

**Readings**
- A kWh value is multiplied by 1000.
- The three-phase sum works.
- A Power-only entry gives `[]`.
- An entry with a bad timestamp is skipped.
- Two entries give two readings.
- A value that is not a list gives `[]`.

## Acceptance

- Both modules are pure: no I/O and no SQL.
- No `ZoneInfo` is built at module import time.

## Verify

```
uv run pytest tests/test_charge_session_parsing.py
uvx ruff check . && uvx ruff format --check .
```

## Conventions

- `uv run pytest` and ruff (check and format) pass.
- Make atomic commits, each green on its own.
- Use small single-responsibility functions; otherwise match the existing style.
- End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not push.
