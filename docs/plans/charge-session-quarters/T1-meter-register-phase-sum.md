# T1: Energy register selection fix (`meter_values.py`)

**Goal:** choose the right energy or power value from a `sampledValue` list. When a charger reports per phase only, sum L1+L2+L3; today the code takes the first phase (`meter_values.py:51`). Expose this as `register_value`, which T4 uses for the quarter allocation.

**Depends on:** none. **Used by:** T4.

Read [README.md](README.md) first for context and decisions.

## Files

- `ocpp_2w_proxy/monitor/meter_values.py` (change)
- `tests/test_monitor_headline.py` (`latest_reading` tests at `:70-80`)

## Reuse

- `number` (`meter_values.py:16`)
- `_in_base_unit` (`:59`)
- `_UNIT_FACTORS` and `_DEFAULT_UNIT` (`:12-13`)
- `ENERGY` and `POWER` (`:7-8`)

## Shared contract

```python
def register_value(sampled: Any, measurand: str) -> float | None     # Wh / W
```

## Implementation

`register_value(sampled, measurand) -> float | None`:

1. Keep the `dict` entries whose measurand matches and whose format is not `"SignedData"`. A missing measurand defaults to `ENERGY`; a missing format defaults to `"Raw"`. A `sampled` value that is not a list gives None.
2. Filter by location, where a missing location counts as `"Outlet"`:
   - keep the Outlet entries;
   - if there are none, keep the Inlet entries;
   - always drop EV, Body and Cable.
3. The first entry without a phase whose value converts wins.
4. Otherwise sum the first convertible value of each phase over (`L1`, `L2`, `L3`). If none of those are present, use (`L1-N`, `L2-N`, `L3-N`) instead. Ignore `N` and line-to-line phases such as `L1-L2`.
5. Return None when nothing converts.

Rewrite `_reading` (`:42`) to use `register_value`, so `latest_reading` and through it `headline.py:40-41` and `queries.session_summary` all get the phase sum.

Constants: `_PHASE_SETS = (("L1","L2","L3"), ("L1-N","L2-N","L3-N"))`, `_LOCATION_PREFERENCE = ("Outlet", "Inlet")`, `_DEFAULT_LOCATION = "Outlet"`, `_SIGNED = "SignedData"`. Keep the step functions small: filter, then choose a location, then the phase-less value, then the phase sum.

## Tests (table-driven, `pytest.mark.parametrize`)

| Case | Input | Expected |
|---|---|---|
| Power, 3 phases | `Power.Active.Import` W on L1/L2/L3 = 230/231/229 | 690 |
| Energy, 3 phases in kWh | `"1.5"` kWh on each of L1/L2/L3 | 4500.0 |
| A phase-less value beats the phases | total 1000 plus L1/L2/L3 | 1000 |
| Only some phases present | L1 = 100, L2 = 200 | 300 |
| Phase-to-neutral fallback | L1-N/L2-N/L3-N = 1/2/3 | 6 |
| N is ignored | L1 = 5, N = 99 | 5 |
| EV location only | location `EV` | None |
| Inlet when there is no Outlet | Inlet = 7 | 7 |
| Outlet beats Inlet | Inlet = 7, Outlet = 9 | 9 |
| Missing location counts as Outlet | no location (8), Inlet = 7 | 8 |
| SignedData skipped | SignedData plus Raw = 3 | 3 |
| Unknown unit skipped | `unit: "furlong"` only | None |

- Update `test_latest_reading_falls_back_to_a_phase_when_no_total_exists`: it now expects the sum.
- The existing malformed-payload test must stay green.

## Acceptance

- `test_session_summary` in `tests/test_monitor_queries.py` still gives 7421.
- The commit message states the behaviour change: "new headlines and `/api/sessions` energy now sum the phases when no total is reported". Headlines that are already stored do not change.

## Verify

```
uv run pytest tests/test_monitor_headline.py tests/test_monitor_queries.py
uvx ruff check . && uvx ruff format --check .
```

## Conventions

- `uv run pytest` and ruff (check and format) pass.
- Make atomic commits, each green on its own.
- Use small single-responsibility functions; otherwise match the existing style.
- End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not push.
