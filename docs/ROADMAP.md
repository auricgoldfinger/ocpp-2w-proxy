# Roadmap

Follow-up work for ocpp-2w-proxy (currently 0.3.0) after the 0.2.0 rewrite. Each item lists the problem, the
intended design, where it goes, and what "done" means, so it can be picked up cold.

Status legend: `[ ]` open, `[x]` done.

## Context for a new session

**Goal.** Any OCPP 1.6J Charger connects to this vendor-neutral proxy. The proxy connects
to one Primary Backend and zero or more Secondary Backends with independent forwarding and
command policies. All Billing Messages reach the Primary Backend; permitted messages also
reach each configured Secondary Backend. Only primary replies reach the Charger.
Secondary Backends must not disturb charging or override authorization or another backend's
Exclusive Commands. Deployment: Docker on TrueNAS SCALE, LAN only, image loaded via `docker load`.

The requirements catalog and use case specifications define the intended behavior. Implementation
references below describe follow-up work, not completed support for those requirements.

**Module map** (`ocpp_2w_proxy/`, one responsibility each):

| Module | Responsibility |
|---|---|
| `ocpp.py` | OCPP-J frame model, parse/validate/serialize, the OCPP 1.6 action vocabulary |
| `config.py` | TOML config → frozen dataclasses; secrets from env vars |
| `config_error.py` | The error raised for any invalid configuration |
| `command_assignments.py` | Cross-backend rules on who may command the charger (BR-007, BR-008) |
| `policy.py` | Per-backend command policy (forward / answer / error) + canned answers |
| `charger_auth.py` | Handshake auth: path → charger id, allowlist, Basic auth |
| `backend_auth.py` | Upstream URL + Authorization header per backend auth mode |
| `backend_link.py` | One WebSocket to a backend; `call()` with reply correlation, `serve()` read loop; why it went down |
| `durations.py` | Short durations for log lines and link notes (`1.8s`, `7m01s`) |
| `message_classes.py` | How a charger message is kept while a backend is away (durable / latest / droppable / live) |
| `queue_overflow.py` | Which queued item to drop when a durable queue is full |
| `backoff.py` | Exponential backoff with jitter for reconnects and retries |
| `charger_context.py` | Per-charger state and channels, which outlive individual charger sessions |
| `primary_channel.py` | Reconnecting Primary Backend link and durable outbox for selected charger messages |
| `boot_replay.py` | Replays the cached BootNotification to the primary on every reconnection, unless it is back within `boot_replay_grace` |
| `primary_outage.py` | Mirrors a primary outage to the charger once it outlasts the grace period |
| `secondary_channel.py` | Reconnecting store-and-forward link to each secondary backend (boot replay, durable per-backend queue) |
| `synthetic_heartbeat.py` | Heartbeats invented for a secondary that does not receive the charger's own |
| `session_routing.py` | Which charger session a channel routes its backend's commands to |
| `restartable_worker.py` | A channel's background task: start on demand, restart, stop on close |
| `transactions.py` | primary ↔ secondary transactionId mapping and payload rewriting |
| `command_router.py` | Proxy-unique ids for backend→charger commands; routes replies back |
| `state.py` | Atomic JSON persistence per charger (`<state_dir>/<id>.json`), queued-call serialisation |
| `session.py` | One charger session wiring the primary and secondary channels |
| `server.py` | WebSocket server, handshake hook, one session per charger id, persistent outbox workers |
| `redact.py`, `traffic_log.py` | Safe logging |

**Conventions.**
- Dispatch on action names uses dicts of functions (see `_FORWARD_TRANSFORMS`,
  `_TO_SECONDARY`, `_RESULT_HANDLERS`), not if/elif chains. New concerns get new modules.
- Tests: `uv run pytest`. `tests/fakes.py` has `FakeCsms` (scriptable backend, `.call()` to
  send commands, `.wait_for_call()`) and `FakeCharger`. `conftest.start_proxy` starts a proxy on
  a random port with a shared `tmp_path` state dir; `fast_reconnect` shrinks retry delays.
- Lint/format: `uvx ruff check . && uvx ruff format --check .` (line length 120).
- Commits: small, each green on its own, dependency order (types → logic → wiring → docs).

---

## Phase 0: Generic interoperability validation

Use OCPP test peers for repeatable validation; optionally repeat with real Chargers and
Backends whose connection details are available. An unavailable vendor endpoint does not
block the project.

- [ ] **0.1 Select test peers.** Use a Charger simulator and configurable Primary and
  Secondary Backends with known connection addresses and authentication requirements.
- [ ] **0.2 Capture the charger handshake.** Run the proxy (`[logging] level = "INFO"`), point
  the charger at it and record the `handshake from …` line: path, username (= charger id?),
  password present/length, subprotocol, User-Agent. Decide the primary `auth` mode:
  - password present and the Primary Backend needs it → `auth = "forward"`;
  - no password → `auth = "none"`;
  - if a selected backend needs a client certificate (Security Profile 3), document the
    unsupported authentication requirement rather than treating that vendor as mandatory.
- [ ] **0.3 Certificate acceptance.**
  1. Quick test: let the proxy terminate TLS with a self-signed cert (`tls_cert`/`tls_key`). If
     the charger connects, no public cert is needed.
  2. Otherwise: DuckDNS name → LAN IP, Nginx Proxy Manager with a Let's Encrypt DNS-01 cert, and
     a router DNS-rebind whitelist (see README).
- [ ] **0.4 Primary-only run.** Configure only a Primary Backend. Verify Card Authorization,
  transaction starts/stops, meter readings and permitted commands. Record a redacted DEBUG
  log of one complete Transaction.
- [ ] **0.5 Add Secondary Backends.** Configure independently named Secondary Backends.
  Do one full Transaction and record:
  - whether each Secondary Backend accepts the proxy's BootNotification;
  - every command each sends and what the proxy answers (look for `answered by proxy (policy)`).
    Feeds item 6.1;
  - that each configured backend records correct energy and Transaction start/stop times.
- [ ] **0.6 Outage drill.** During a Transaction, interrupt one Secondary Backend for
  10+ minutes, then restore it. Verify ordered Billing Message delivery with complete meter
  data and no interruption to other backends. Restart the container and verify retention again.

---

## Phase 4: Robustness (known limitations found in 0.2.0)

- [x] **4.1 Retain undelivered durable Billing Messages.**
  *Was:* `SecondaryChannel._send_head` dropped a message after timeouts or a backend rejection.
  *Now:* a timeout ends the connection (`BackendUnavailable`), and the message is sent again
  after reconnecting, with no attempt limit; the wait is at least the message-retry backoff,
  which only resets after a delivered message. A CallError keeps the message and retries it
  with that backoff; after `MAX_CALL_ERROR_ATTEMPTS` (5) CallErrors in a row it is dropped and
  logged (OCPP 1.6 TransactionMessageAttempts), so one bad message cannot block the queue for
  ever. The count is in memory only. A stop without a transaction link is dropped at once: in
  an ordered queue the link can no longer appear. A queued message whose type the backend no
  longer forwards is dropped and logged. Exactly-once receipt is not guaranteed: a timed-out
  answer can follow a message the backend already received.

- [x] **4.2 Retry a Pending/Rejected live BootNotification.**
  *Now:* `_accept_boot` sends a boot until the backend accepts it, at the `interval` it names
  (minimum 10 s, default 60 s), for both the cached boot on connect and a boot the charger sends
  while connected; nothing else is sent before it. `sleep` is injected into
  `SecondaryChannel`, so the unit test does not wait.

- [ ] **4.3 De-duplicate StartTransaction replays.**
  *Problem:* if the Primary Backend drops after a Secondary Backend already got a `StartTransaction`, the Charger replays
  that start on reconnect and the Secondary Backend records the Transaction twice.
  *Design:* in `TransactionMap`, keep a small persisted map
  `start_fingerprints: {fingerprint: secondary_tx}`. The fingerprint is a hash of `connectorId`,
  `idTag`, `meterStart` and `timestamp`. `SecondaryChannel.submit` checks it for
  `StartTransaction`: on a hit, don't enqueue; pair the new `start_ref` with the known
  secondary tx (`secondary_started(start_ref, tx)`). Cap it at ~100 entries like the pending
  maps.
  *Done when:* a test where the primary drops after the secondary answered StartTransaction,
  followed by the Charger replaying the identical start, shows the Secondary Backend gets exactly one
  StartTransaction, and MeterValues/StopTransaction carry its transaction id.

- [ ] **4.4 Send cached StatusNotifications after the durable backlog.**
  *Problem:* on reconnect, current statuses are sent *before* replaying hours-old
  `StartTransaction`/`StopTransaction`, so the Secondary Backend's final view of the connector can be stale.
  *Design:* in `_sync_and_drain`: boot → drain only the durable items present at connect time
  → send cached statuses → normal draining.
  *Done when:* the outage test in `test_proxy_integration.py` asserts StatusNotification comes
  after StopTransaction.

- [x] **4.5 Log failed relay tasks.**
  *Now:* `ChargerSession._relay_finished` is a done-callback that logs a relay task's
  exception with `logger.error` (cancelled tasks are skipped).

- [ ] **4.6 Reload the TLS certificate without a restart** (only when the proxy terminates TLS).
  *Design:* a background task in `ProxyServer` checks the mtime of `tls_cert`/`tls_key` every
  hour and calls `load_cert_chain` on the existing `SSLContext` (applies to new handshakes).
  Log reload failures and keep the old cert.
  *Done when:* a unit test with a temp cert pair shows the context reloads after an mtime change.

- [x] **4.7 Retain selected Primary Backend updates during outages.**
  `PrimaryChannel` keeps established Charger sessions open and acknowledges locally. It queues
  `StopTransaction` and transaction `MeterValues` durably and replays them in order; it keeps only
  the newest status/firmware/diagnostics report per connector and sends it after the queue
  empties; it answers `Heartbeat` itself and drops `MeterValues` outside a transaction
  (`message_classes.py`). `StartTransaction` is refused until the queue is empty. It retries
  indefinitely with exponential backoff and jitter, and the per-Charger queue survives restarts
  with a limit of at least 10,000 calls.

- [ ] **4.8 Move StateStore json/fsync off the event loop.**
  *Problem:* `StateStore._write` runs `json.dumps` and `os.fsync` on the event loop
  (`state.py:170-179`), on the StartTransaction path, so a slow disk stalls every relay of that
  proxy. Found by the Flow Monitor performance review; unrelated to the monitor.
  *Design:* snapshot the state on the loop, then serialize and write it in a dedicated
  single-thread executor (not the default one, which serves `getaddrinfo`), keeping the atomic
  tmp-file + `replace` (NFR-006) and the coalescing `_flush_later`.
  *Done when:* a test with a slow fake write shows the loop is never blocked over 5 ms, and the
  existing state round-trip and crash-safety tests still pass.

## Phase 5: Observability and operations

- [ ] **5.1 Health endpoint.**
  *Design:* in `ProxyServer._process_request`, answer `GET /healthz` (no WebSocket upgrade)
  with `200` and a minimal JSON. Per charger: `connected`, `primary_connected`,
  `secondary_connected`, `secondary_queue`. No ids, tags or URLs beyond the charger id.
  `SecondaryChannel` exposes `connected` and a new `queue_depth`; sessions register a status
  provider in the server. Switch the Dockerfile `HEALTHCHECK` to this endpoint
  (`urllib.request`). The container stays healthy when the secondary is down: report it, don't
  fail on it.
  *Done when:* integration tests cover idle, connected, and secondary-down.

- [ ] **5.2 Billing-at-risk warnings.**
  *Design:* log a WARNING when the secondary has been unreachable for more than
  `[secondary] warn_offline_after` seconds (default 900), repeated hourly, including the queue
  depth. Log an ERROR at 80 % of `max_queue`. These lines are what to alert on in TrueNAS or
  Loki.

- [ ] **5.3 State inspection command.**
  *Design:* `python -m ocpp_2w_proxy state --config … [--charger ID]` prints, read-only and
  redacted, the transaction map, pending starts, queue (action + timestamp) and cached
  boot/status. Put it in a new `cli_state.py`; keep `__main__.py` as a thin dispatcher with
  argparse subcommands (`serve` as default).
  For use in the TrueNAS shell: `docker exec ocpp-2w-proxy python -m ocpp_2w_proxy state`.

## Phase 6: Policy tuning from field data (depends on 0.4/0.5)

- [ ] **6.1 Review configuration commands.** Verify forwarding and standard refusal responses
  against each backend's configured policy. Configuration-key permissions must preserve
  exclusive ownership and reserve authorization settings for the Primary Backend.
- [ ] **6.2 Review remote start/stop.** Verify that only the Primary Backend can forward
  remote starts, while permitted Secondary Backends can stop or adjust an existing
  Transaction without bypassing primary authorization.
- [ ] **6.3 Review metering settings.** Verify that configured metering intervals and
  stop data provide the information required by the selected billing backends, without
  allowing conflicting configuration changes.

## Phase 7: Deployment polish

- [ ] **7.1 `scripts/build-image.sh <version>`**: runs `docker build --platform linux/amd64`,
  `docker save | gzip` and prints the `scp`/`docker load` commands. Read the version from
  `pyproject.toml` when no argument is given.
- [ ] **7.2 Verify the image** (Docker wasn't available when 0.2.0 was written):
  - build succeeds;
  - the container starts as uid 568 with a read-only root filesystem;
  - `/data` is writable;
  - the healthcheck turns healthy;
  - SIGTERM shuts down within the timeout.
- [ ] **7.3 Backups:** document a TrueNAS periodic snapshot task on the `data` dataset. It holds
  the transaction map and undelivered billing messages.

## Phase 8: Charger-specific current control

- [ ] **8.1 Current control through the KEBA UDP interface.**
  *Problem:* the SolarEdge ONE EV Pro stores OCPP charging profiles but never applies them, and
  every profile change clicks its relay.
  *Design and gate test:* see [plans/keba-udp-current-control.md](plans/keba-udp-current-control.md).
  *Done when:* HA can limit and pause charging through the proxy with the cable in and the Tap
  session open, within the plan's relay and flash guard.

## Phase 9: Flow Monitor

An optional, read-only web Monitor built into the proxy that shows every Exchange with its Legs and
why a Leg was or was not delivered (FR-023…FR-028, NFR-013…NFR-016, C-005, UC-008). Relaying always
wins: the monitor drops events rather than delay a frame.
*Design:* see [plans/flow-monitor.md](plans/flow-monitor.md); HTTP contract in
[monitor_api.md](monitor_api.md).

- [ ] **9.1 Masking for logs and monitor** (plan §6): `REDACT_ACTIONS`, AuthorizationKey values,
  URL credentials, ICCID/IMSI and DataTransfer data. Also fixes the AuthorizationKey log leak.
- [ ] **9.2 Emission and correlation:** `Call.exchange_id`, `FanOut` with exception isolation, and
  `decided`/`link_changed` at every decision site.
- [ ] **9.3 Store and API:** recorder, writer, SQLite with 90-day retention, `minihttp` extensions,
  SSE live hub and the GET-only `[monitor]` listener.
- [ ] **9.4 Latency guard:** `tests/test_monitor_latency.py` and hook micro-benchmarks (NFR-016).
- [ ] **9.5 Frontend MVP:** topology header, Exchanges list with live follow and gap rows, detail
  drawer, Links view; no build step (C-005).
- [ ] **9.6 Should / Could:** `?tx=` session header and the MeterValues, Status, Boot and
  Configuration cards; then the SetChargingProfile chart, topology pulses and JSON export.

*Done when:* the plan's Verification section passes, including the manual check that no unmasked
idTag, AuthorizationKey or URL password appears in the UI or in `monitor.sqlite`.

### Charge sessions follow-ups

Found while building the charge-session energy report (FR-029, UC-009, [plans/charge-session-quarters](plans/charge-session-quarters/README.md)).

- [ ] **Transaction-id collision in `session_summary`:** `queries.py:122-153` (`GET /api/sessions/{tx}`) filters on
  `transaction_id` alone, so two chargers, or a charger after a reset, can share one aggregate. Identify a session
  by the exchange id of its StartTransaction, as `/api/charge-sessions` does.
  *Done when:* `/api/sessions/{tx}` no longer mixes sessions, or is replaced by the charge-session detail.
- [ ] **History beyond Monitor retention:** the report only covers the retention period (default 90 days). The
  owner has declined persistent session tables for now; revisit if bills need to be checked after more than 90 days.
- [ ] **Sessions whose Start was purged are not listed:** sessions are found only through their StartTransaction.
  A session whose start was purged while its MeterValues remain is accepted as lost.
