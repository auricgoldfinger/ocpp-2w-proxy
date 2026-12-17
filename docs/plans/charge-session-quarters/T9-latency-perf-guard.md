# T9: Latency and performance guard

**Goal:** prove that a realistic charge-session request stays within the read time limit, and that heavy charge-session reads do not hurt relay latency. Relay latency has absolute priority (`docs/plans/flow-monitor.md`).

**Depends on:** T6. This task makes JSON requests only, so it does not need T7.

Read [README.md](README.md) first.

## Files

- `tests/test_charge_session_perf.py` (new)
- `tests/test_monitor_latency.py`

From `tests/test_monitor_latency.py`, reuse `debug_loop` (`:49`), `relayed_charger` (`:168`), `back_to_back` (`:185`) and `p99` (`:195`). Build stores with the T3 builders in `tests/monitor_events.py`.

## Shared contracts used

```python
# queries.py (T3)
class ReadTooLarge(ReadTimeLimit): ...
# session_locator.py (T3)
MAX_METER_FRAMES = 10_000
# charge_session_query.py (T5)
def list_charge_sessions(conn, query, *, now, clock=time.thread_time) -> Rendered
```

## Default suite

- **(a) Realistic size.**
  - Store 20 sessions with 240 three-phase MeterValues each. The payloads are realistic in size, so some are compressed (200 bytes or more).
  - Call `list_charge_sessions` with `quarters=True` and `limit=20`, using the real `time.thread_time`.
  - It raises no `ReadTimeLimit`, and every session's quarters add up to its energy.
- **(b) Budget.** On the same store, a lowered budget (monkeypatch `session_locator.MAX_METER_FRAMES`) makes the call raise `ReadTooLarge`.

## `-m perf`

- **(c) Decode cost.** Decoding and assembling `MAX_METER_FRAMES` frames takes at most 0.5 s of `thread_time`. Record the measured value in the test's docstring.
- **(d) Relay latency.**
  - Measure relay p99 while a background task requests `/api/charge-sessions?quarters=1&limit=200` back to back.
  - Compare it with relay p99 while the Monitor is on but idle.
  - It must be no more than 1 ms worse.
  - Alternate blocks of 500 messages, as the existing perf test does.
- **If (d) fails,** apply one or both of these fixes, and document the choice in `docs/monitor_api.md` and NFR-017:
  - in `session_assembly.py`, call `time.sleep(0)` every `DECODE_SLICE = 200` payloads to yield the GIL;
  - lower `MAX_METER_FRAMES` to 5,000.

## Verify

```
uv run pytest tests/test_charge_session_perf.py
uv run pytest -m perf tests/test_monitor_latency.py tests/test_charge_session_perf.py
uvx ruff check . && uvx ruff format --check .
```

## Conventions

- `uv run pytest` and ruff (check and format) pass.
- Make atomic commits, each green on its own.
- End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not push.
