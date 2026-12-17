# T2: Pure quarter allocation (`charge_sessions/quarter_allocation.py`)

**Goal:** a pure, stdlib-only function that spreads a session's energy over clock-aligned UTC quarter-hours. It interpolates the cumulative register linearly between readings and rounds so the quarters add up exactly.

**Depends on:** none. **Used by:** T5.

Read [README.md](README.md) first for context and decisions.

## Files

- `ocpp_2w_proxy/monitor/charge_sessions/__init__.py`: create it with exactly the content below if it does not exist. If it exists (T3 created it), leave it alone.
- `ocpp_2w_proxy/monitor/charge_sessions/quarter_allocation.py` (new)
- `tests/test_charge_session_quarters.py` (new)

## Shared contracts

```python
# charge_sessions/__init__.py: exact content
"""Charge sessions and their energy per clock quarter-hour, reconstructed on read from the monitor store."""

# quarter_allocation.py
MeterPoint(at: float, wh: float)
QuarterEnergy(start: float, covered_from: float, covered_to: float, energy_wh: int, measured: bool, max_gap_s: float)
Allocation(energy_wh: int | None, quarters: tuple[QuarterEnergy, ...], anomaly: bool,
           covered_from: float | None, covered_to: float | None)
def allocate(start: MeterPoint, readings: Sequence[MeterPoint], stop: MeterPoint | None) -> Allocation
```

All three are `@dataclass(frozen=True, slots=True)`. Constants: `QUARTER_SECONDS = 900`, `MEASURED_GAP_SECONDS = 120.0`. `at` is a UTC epoch in seconds and `wh` is the cumulative register in Wh. A `stop` of None means the session is still running.

## Algorithm

Copy this into the module docstring.

1. **Edge cases**, when `stop` is given:
   - `stop.wh < start.wh` → `Allocation(None, (), True, start.at, stop.at)`.
   - `stop.at < start.at` → energy `round(stop.wh - start.wh)`, no quarters, `anomaly`.
   - `stop.at == start.at` → energy `round(stop.wh - start.wh)`, no quarters; `anomaly` only when the energy is not zero.
2. **Sort and dedupe.** Sort the readings by `(at, wh)`, and silently drop exact `(at, wh)` duplicates.
3. **Accept readings** in order, starting with `accepted = [start]`. Apply the first rule that matches each reading `r`. "Drop!" means drop the reading **and set `anomaly`**.
   1. `r.at < start.at`, or there is a stop and `r.at > stop.at` → drop!
   2. `r.at == start.at`: drop silently when `r.wh == start.wh`, otherwise drop!
   3. There is a stop and `r.at == stop.at`: drop silently when `r.wh == stop.wh`, otherwise drop!
   4. There is a stop and `r.wh > stop.wh` → drop!
   5. `r.wh < accepted[-1].wh` → drop!
   6. `r.at == accepted[-1].at`. Given the sort, `r.wh` is larger. Replace `accepted[-1]` with `r` and set `anomaly`.
   7. Otherwise append `r`.
4. **Points.** `points = accepted + [stop]`, with the stop only when given, and `end = points[-1]`. If there is only one point, return `Allocation(0, (), anomaly, start.at, start.at)`.
5. **Total.** `total = round(end.wh - start.wh)`.
6. **Spread, computed exactly.** For each consecutive pair `(p, q)`, `dt = q.at - p.at`, which is greater than 0.
   - For each quarter index `k`, starting at `floor(p.at / 900)` and continuing while `k*900 < q.at`:
     - `overlap = min(k*900 + 900, q.at) - max(k*900, p.at)`;
     - when `overlap > 0`, add the share `(Fraction(q.wh) - Fraction(p.wh)) * Fraction(overlap) / Fraction(dt)`, and set `gap[k] = max(gap[k], dt)`.
   - The quarters run from `floor(start.at / 900)` to the last `k` with `k*900 < end.at`. Quarters with zero energy are included.
   - No empty quarter follows an end that lies exactly on a boundary.
   - Each quarter's `covered_from` is `max(k*900, start.at)` and its `covered_to` is `min(k*900 + 900, end.at)`.
   - Unparsable or non-finite numbers never reach this function; the caller filters them out.
7. **Largest remainder**, over the Fractions:
   - floor each share;
   - hand out `total - Σfloors`, clamped to `0..n`, as +1 to the quarters with the largest fractional parts, the earlier quarter first on an exact tie;
   - assert that the sum equals `total`.
8. **Measured.** A boundary `b` is measured when:
   - it equals `start.at`, `end.at` or the `at` of any point; or
   - the segment `p.at < b < q.at` that contains it has `dt <= 120`.

   A quarter is measured when both its `covered_from` and its `covered_to` are measured. `max_gap_s = float(gap[k])`.

**Known limitation**, also for the docstring: a register that resets per session makes every reading fall below meterStart. Those readings are all dropped, so the result is one straight line from start to stop, with `anomaly` set.

Keep each step a small private function: `_edge_case`, `_accepted_points`, `_shares`, `_largest_remainder`, `_measured_boundaries`.

## Tests

Use real UTC epochs, for example `datetime(2026, 12, 17, 10, 7, tzinfo=UTC).timestamp()`.

**Worked example**
- Start 10:07:00 at 1,000,000 Wh; readings 10:14 at 1,000,840 and 10:22 at 1,001,800; stop 10:31:30 at 1,002,940.
- Expect:
  - energies 960 / 1800 / 180, total 2940;
  - all three quarters estimated;
  - `max_gap_s` 480 / 570 / 570;
  - covered 10:07–10:15, 10:15–10:30 and 10:30–10:31:30.

**Splits and rounding**
- **Dense readings:** start 10:00 at 0, +100 Wh every 60 s, stop 10:30 at 3000 → 1500 / 1500, both measured, gap 60.
- **Tie:** start 10:10 at 0, stop 10:20 at 1001 → 501 / 500.
- **Thirds:** start 10:00 at 0, stop 10:45 at 1000 → 334 / 333 / 333.
- **End on a boundary:** start 10:00, stop 10:15 → exactly one quarter.
- **Zero quarter:** a flat middle quarter gives 0 and is still listed.
- **Uneven splits**, for example thirds of 1000 over 7-minute segments, are deterministic: the same input always gives the same output.

**Running sessions** (no stop)
- A reading at 10:14 at +840 → one quarter of 840, covered to 10:14.
- No readings → energy 0, no quarters.

**Data problems**
- **Each rule 3.1–3.6** gets its own test: `anomaly` is set and the sum still equals the total.
- **Silent drops:** a duplicate `(at, wh)`, and a reading equal to the start or the stop, do not set `anomaly`.
- **Edge case 1:** `meterStop < meterStart` → `energy_wh` None.
- **Register reset:** every reading below meterStart → one straight line, `anomaly`.

**Quality**
- A reading exactly at 10:15 makes that boundary measured.

**Property test**
- 200 random monotone sessions, generated with `random.Random(1)`. For each one:
  - the quarters sum to the total;
  - every quarter is at least 0;
  - the quarter starts step by 900.

## Acceptance

- No imports outside the standard library.
- The algorithm is in the docstring.
- All tests pass.

## Verify

```
uv run pytest tests/test_charge_session_quarters.py
uvx ruff check . && uvx ruff format --check .
```

## Conventions

- `uv run pytest` and ruff (check and format) pass.
- Make atomic commits, each green on its own.
- Use small single-responsibility functions; otherwise match the existing style.
- End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not push.
