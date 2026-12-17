# Use Case: Retrieve Charge Session Energy

## Overview

**Use Case ID:** UC-009  
**Use Case Name:** Retrieve Charge Session Energy  
**Primary Actor:** Proxy Administrator  
**Secondary Actors:** None  
**Goal:** The Proxy Administrator sees past Charge Sessions with the energy each used in every clock Quarter-Hour, to check dynamic-tariff bills and capacity-tariff peaks.  
**Trigger:** The Proxy Administrator requests the Charge Sessions of a period from the Monitor API, in a browser, with curl or from a spreadsheet.  
**Status:** Draft  

**Requirements:** [FR-029, NFR-017, NFR-018, NFR-016](../requirements.md)

## Preconditions

- The Monitor is enabled in the configuration (UC-001); it is off by default.
- The Proxy Administrator's device can reach the Monitor's listen address.
- The Monitor was enabled while the Charge Sessions took place; only sessions inside the retention period (default 90 days) can be found.

## Main Success Scenario

1. Proxy Administrator requests the list of Charge Sessions, optionally limited by Charger, connector, period and running or stopped.
2. System lists the matching Charge Sessions newest first, each with its Charger, connector, card (masked), start and stop, energy, and flags that tell how complete the data is. When more sessions match, System gives a cursor for the next page.
3. Proxy Administrator picks a Charge Session and requests its detail.
4. System shows the Quarter Energy of every Quarter-Hour the session touched, with the time covered, whether the quarter is measured or estimated, and the longest gap between readings.
5. Proxy Administrator requests the period as CSV, with one row per Quarter-Hour.
6. System returns the CSV, in the requested style for a spreadsheet, and the cursor of the next page in a header.

## Alternative Flows

### A1: Running session

**Trigger:** The Charge Session has no StopTransaction yet (step 2 or 4)  
**Flow:**

1. System marks the session as in progress and spreads the energy up to the latest reading.
2. Use case continues at the step where it branched.

### A2: Incomplete session or missing stop

**Trigger:** Flow Events were lost during the session (Monitor Gap), or the Charger started a new Transaction without stopping this one (step 2 or 4)  
**Flow:**

1. System marks the session as incomplete or as stop missing, and reports what it has.
2. Use case continues at the step where it branched.

### A3: Rejected and withheld sessions

**Trigger:** A StartTransaction was answered with anything other than Accepted, or was withheld from every Backend (step 2)  
**Flow:**

1. System leaves the session out of the list, so a page can hold fewer sessions than the limit.
2. Proxy Administrator follows the cursor to the next page.
3. Use case continues at step 2.

### A4: Request too large or too slow

**Trigger:** The request needs more than 5,000 MeterValues, or its query takes too long (step 1, 3 or 5)  
**Flow:**

1. System refuses with 503 `query_too_large` or `query_too_slow` and changes nothing.
2. Proxy Administrator narrows the period or the filters and repeats the request.
3. Use case continues at step 1.

### A5: Nothing stored for the period

**Trigger:** The period lies outside the retention period, or the Monitor was disabled then (step 2)  
**Flow:**

1. System returns an empty list.
2. Use case ends.

## Postconditions

### Success Postconditions

- The Proxy Administrator knows how much energy a Charge Session used in each Quarter-Hour, and how reliable each figure is.
- Nothing was changed: no message, connection or Backend, and the Monitor database was only read.

### Failure Postconditions

- Relaying between the Charger and the Backends was never delayed by the request.

## Business Rules

### BR-001: Quarter alignment

Quarter-Hours are aligned on UTC instants at :00, :15, :30 and :45, counted from 00:00. For a time zone whose offset is a multiple of 15 minutes, such as Europe/Brussels, this equals the local alignment. The time zone only sets the local labels and how a date and time without offset is read. The period is given as an ISO date and time with at least the hour; a bare date or an epoch is refused.

### BR-002: Interpolation

The energy of a Charge Session is the difference between the Energy Register at its start and at its stop. It is spread over the Quarter-Hours by linear interpolation of the register between consecutive readings. Quarters without energy are included.

### BR-003: Rounding

Quarter Energy is a whole number of Wh. Rounding uses the largest remainder, so the quarters of a stopped session add up exactly to meterStop − meterStart.

### BR-004: Quality

A boundary is measured when it coincides with a reading, or the readings either side of it are at most 120 seconds apart. A quarter is `measured` when both of its boundaries are, and `estimated` otherwise. Each quarter gives its longest gap between readings.

### BR-005: Charger timestamps

Times come from the Charger's own timestamps, not from when the proxy received the messages. A session is flagged `clock_suspect` when the Charger's clock is more than 120 seconds off. The period filter and the cursor use the receive time of the StartTransaction. A session started before the period that still runs at its start is listed too.

### BR-006: Retention and anchoring

A Charge Session is found through its StartTransaction. A session whose StartTransaction has been purged by retention is not listed, and there is no history beyond the retention period.

### BR-007: Excluded sessions

Only starts the Primary Backend answered with Accepted are Charge Sessions. A reply without a status counts as accepted.

### BR-008: Sessions reaching outside the period

A Charge Session that reaches outside the requested period is reported only for the part inside it and flagged `clipped`: its energy and covered span count only the Quarter-Hours that overlap the period, and a Quarter-Hour straddling a bound counts in full. One long Charge Session can be read in parts by giving its detail a period.
