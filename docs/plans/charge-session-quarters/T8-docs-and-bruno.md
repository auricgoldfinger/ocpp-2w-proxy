# T8: Documentation and Bruno

**Goal:** document the new endpoints and their requirements, and add Bruno requests for them.

**Depends on:** T6, T7.

Read [README.md](README.md) first. It holds the endpoint description, the JSON example, the decisions and the risks you will document.

## `docs/monitor_api.md`: new section "Charge sessions"

- **Prerequisites:**
  - `[monitor] enabled = true`;
  - data exists only from the moment the Monitor was enabled;
  - history is limited to retention, which defaults to 90 days;
  - the default listen address is 127.0.0.1.
- **Reference material:** both endpoints and all their parameters, the JSON example, the CSV columns, and `csv_style`.
- **Behaviour:**
  - `since` and `until` select on receive time, so a start the charger queued while offline lands in the period it arrived in.
  - Pages can be short; follow `next`.
  - Quarters are aligned on UTC instants. For Brussels this matches local quarter alignment.
  - Define the quality values and every flag, and explain the 120 s rule.
  - Explain the 10,000-frame budget, and the difference between 503 `query_too_large` ("use a smaller date range") and `query_too_slow`.
- **Format notes:**
  - Timestamps here are ISO with a `Z` suffix, whereas elsewhere in the API they are epoch floats.
  - Excel loses precision on the 19-digit `session_id`.
  - How to import the `rfc` style through Data → From Text.
- **Known limitation:** a register that resets per session (flagged as anomaly).
- **Caveat** under `/api/sessions/{tx}`: transaction ids can collide.

## `docs/requirements.md`

The next free ids are FR-029, NFR-017 and NFR-018.

- **FR-029** Report Charge Session Energy per Quarter (High, Open). "As a Proxy Administrator, I want past charge sessions listed with the energy they used in each clock quarter-hour, as JSON or CSV, so that I can check bills and capacity-tariff peaks."
- **NFR-017** Charge Session Read Bounds (Performance, High):
  - the SQL runs within the 250 ms limit;
  - at most 10,000 MeterValues are decoded per request;
  - beyond either bound the response is 503;
  - no added relay latency (NFR-016).
- **NFR-018** Quarter Energy Accuracy (Accuracy, High). Energy per quarter is an integer number of Wh, and for a stopped session the quarters add up exactly to meterStop − meterStart.

## `docs/use_cases/UC-009-retrieve-charge-session-energy.md`

Use the same format as the existing `docs/use_cases/UC-008-*.md`.

- **Actor:** Proxy Administrator.
- **Main flow:** list the sessions, pick one, read its quarters, export CSV.
- **Alternative flows:**
  - A1: a running session.
  - A2: an incomplete session, or one whose stop is missing.
  - A3: rejected and withheld sessions are excluded.
  - A4: the request is too large or too slow (503).
  - A5: the period is outside retention, or the Monitor was disabled (empty result).
- **Business rules:** quarter alignment, interpolation, rounding, quality, charger timestamps, retention.

## Other docs

- **`docs/use_cases.puml`:** add `usecase "UC-009\nRetrieve Charge Session Energy" as UC009` and `admin --> UC009`. Match the actor alias used in the file.
- **`docs/glossary.md`:** add Charge Session, Quarter-Hour, Quarter Energy and Energy Register.
- **`docs/ROADMAP.md`:** add three entries:
  - the transaction-id collision in `session_summary` (`queries.py:122-153`);
  - history beyond Monitor retention, which the owner has declined for now;
  - sessions whose Start was purged are not listed.
- **`docs/plans/flow-monitor.md`:** add the two new indexes (`exchanges_starts`, `exchanges_charger_starts`) and the routes.

## Bruno

1. **Environments.** Add `monitorUrl` and `sessionId` to `bruno/environments/local.bru` (`http://127.0.0.1:8323`) and to `production.bru` (`http://192.168.0.10:8323`).
2. **`bruno/README.md`.** Note that the production environment only works when the Monitor's listen address is set to the LAN.
3. **Requests.** Create these, in the format of `bruno/chargers/list-chargers.bru`, each with `assert res.status eq 200` and a docs block:
   - `bruno/monitor/list-charge-sessions.bru`
   - `bruno/monitor/list-charge-sessions-quarters.bru` (`?quarters=1`)
   - `bruno/monitor/charge-sessions-month-csv.bru`, using `?since=2026-12-01&until=2027-01-01&format=csv&csv_style=eu&limit=200`
   - `bruno/monitor/charge-session-detail.bru` (`/{{sessionId}}`)
4. **Tests.** In `tests/test_bruno_collection.py`, check that every `bruno/monitor/*.bru` has a GET url starting with `{{monitorUrl}}/api/charge-sessions`, and that both environments define `monitorUrl`.

## Verify

```
uv run pytest tests/test_bruno_collection.py
uv run pytest
uvx ruff check . && uvx ruff format --check .
```

Optionally run the `aiup-spec-review` skill over `docs/`.

## Conventions

- `uv run pytest` and ruff (check and format) pass.
- Make atomic commits, for example: requirements with the use case, then the API docs, then Bruno.
- End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not push.
