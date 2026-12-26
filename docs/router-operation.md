# Headless router operation

The optional [MCP bridge](mcp.md) reuses these controls and saved request envelopes.
Direct LAD starts require an existing server-local project `request.md` with the
intended bytes; missing input yields workflow-owned `INTAKE_MISSING`.
MCP v2 supports draft Apply with optional guarded continuation. See
[Publish and choose how to continue](#publish-and-choose-how-to-continue)
for the default staging flow and the opt-in.

Millrace OS 0.23.3 maps `/api/v1/router` to public Plus and Core controls. Core owns graph semantics, durable instances, runs, receipts, planes, and effective writer facts. The [stock dashboard](dashboard.md) and headless client use the same authenticated API.

Install `millrace-os[router]==0.23.3` on Python 3.12 or newer. The extra selects `millrace-plus[router]>=0.23.2,<0.24.0` and installs Core transitively. The release pairs Core 0.23.3, Plus 0.23.5, and OS 0.23.3. Router operations require the `millrace-router-execution/v2` contract. The base package provides service health, trust, and recovery independently.

On Linux, start the foreground service with an explicit Core state home:

```bash
millrace-os serve --no-pid-file --router-state-home main=/absolute/path/to/core-state
```

On macOS, start the service with native process identity for `millrace-os stop`:

```bash
millrace-os serve --router-state-home main=/absolute/path/to/core-state
```

Repeat `--router-state-home NAME=PATH` for additional homes. Names must be unique. The service refuses canonical path aliases. `MILLRACE_OS_ROUTER_STATE_HOMES` accepts an equivalent JSON object mapping names to paths. HTTP clients select a configured name.

## Inspect and submit

```bash
millrace-os router instances --home main
millrace-os router inspect --home main --instance INSTANCE_ID
millrace-os router inspect --home main --instance INSTANCE_ID --run RUN_ID
millrace-os router validate --home main --instance INSTANCE_ID --run RUN_ID
millrace-os router request --home main --file saved-request.json
millrace-os router request --home main --request-id REQUEST_ID --instance INSTANCE_ID --run RUN_ID
```

Request files contain the exact public `millrace-router-request/v2` envelope. Its fields are `format`, `operation`, `instance_id`, `run_id`, `plane_id`, `request_id`, `expected_state_version`, and `payload`. Preserve the file for explicit replay. OS never refreshes a stale version or invents a plane target.

Run and plane pause/cancel use a null expected version. Other controls use the applicable positive instance-settings or run-state version. Create uses version zero and null target IDs. Core validates operation payloads, targeting, idempotency, and refusal rules.

HTTP 202 reports a queued Core receipt or an owned OS call whose receipt is not yet available. HTTP 200 can report an applied or refused receipt while its holder call remains active. Inspect the receipt and call phase separately. Returning an HTTP response never releases controller ownership.

`GET /api/v1/router/requests/{request_id}` observes an existing call. Optional known `instance_id` and `run_id` permit public receipt lookup after OS observation loss. This GET never replays a request. An unavailable observation returns `observation_unavailable`, which does not claim Core lost the request.

Each instance has one foreground slot. While a sibling plane's holder call occupies it, `resume_plane`, `retry_invocation`, and `redirect_plane` can return HTTP 429 `router_busy`. Wait for that call to return and join, inspect the current Core version, then submit the intended request explicitly. OS does not refresh versions or retry controls automatically.

Core reads have `authority: core-state-home`, their exact public data, and an observation time. Receipt stop targets remain immutable lists of invocation-ID and plane-ID strings at the receipt version. A later run inspection reports current writer facts separately.

## Author without a model

```bash
millrace-os router catalog list --home main
millrace-os router catalog init --home main --selector bundled:NAME --destination /absolute/path/to/workflow
millrace-os router draft create --home main
millrace-os router draft put --home main --draft DRAFT_ID --path workflow.json --file ./workflow.json
millrace-os router draft put --home main --draft DRAFT_ID --path scripts/check.py --file ./scripts/check.py
millrace-os router draft read --home main --draft DRAFT_ID
millrace-os router catalog copy --home main --draft DRAFT_ID --destination /absolute/path/to/independent-workflow
```

Choose a selector returned by `catalog list`. Catalog init/copy calls Plus's public ownership checks. Draft files live under the OS state directory, outside watched workflow and project folders. Initial authoring copies the draft to an independent folder, then uses a normal Core create request. Core supplies graph diagnostics.

Catalog endpoints report Plus catalog refusals as `catalog_*` HTTP 409 errors. A catalog ownership refusal inside `execute_request` currently surfaces as generic `router_call_failed` HTTP 503; that response does not establish a Core receipt.

Uploads contain `{path, content_base64}` entries. Names must be plain relative regular-file paths. Traversal, symlinks, case aliases, nonregular files, and `.millrace-router-owner` paths are refused. File-set and per-file PUT routes accept at most 1 MiB of encoded JSON. Ordinary mutations retain the 4096-byte limit. Split larger authoring changes into bounded per-file requests.

## Publish and choose how to continue

Use an existing instance for settings context and a run ID for compatibility validation:

```bash
millrace-os router draft validate --home main --draft DRAFT_ID --instance INSTANCE_ID --run RUN_ID
millrace-os router draft apply --home main --draft DRAFT_ID --instance INSTANCE_ID --run RUN_ID --base-state-version VERSION --request-id REQUEST_ID
```

Apply freezes the complete file set and records its target and hash. It acquires the shared publication lock, requests public pause, and waits for the exact applied receipt, stopped effective writers, and final owned-call drain. With Core 0.23.2 or later it also waits until no other service's Core controller holds the instance, because a closing controller refuses new controls. After 30 seconds it reports `publication_controller_busy`. A pause or submit that a live controller leaves queued for 30 seconds reports the same and keeps the marker for repair; one whose controller died is entered again. With Core 0.23.2 or later, Apply reports `publication_writer_unresolved` if the controller dies while it still runs a command. It validates the frozen draft against the observed run version before writing watched files. Published validation must produce the same candidate hash before Core submission.

A closing controller can still refuse the pause or submit. Core settles that refusal for good and marks it `retryable`. Apply then sends the same step under a new request ID, at most three times in all. The first submit uses the Apply's request ID, so read `submit_request` for the ID that was applied. `receipts` keeps every refusal.

Published files are replaced with mode 0600; newly created directories use 0700. Existing workflow directories must belong to the service user and disallow group/other writes; read/execute access for others is permitted. An unsafe directory can cause `unsafe_path` after earlier files were written, leaving the frozen publication for repair.

Ordinary Apply leaves the run paused with a pending revision. To continue eligible work as part of Apply, add `--continue-after-apply` or set `continue_after_apply: true` in the HTTP or MCP v2 Apply body. The opt-in requires Core 0.23.3 or a compatible later 0.23 release and a live-edit run. A locked run or an unconfirmed Core version blocks the opt-in before watched files are written.

After staging, OS verifies that its exact pause established the run gate at the Apply version, the validated candidate is still pending, and the effective writers have stopped. Core requires a null state version in a pause envelope. OS confirms the pause's version change and checks the same-run control history through the exact submit. It then sends a separate `accept_revision` with that candidate, the staged state version, and the submit request ID as `expected_previous_request_id`. A later same-run control can block acceptance with `previous_request_mismatch`, even if a later pause reported `already_paused` at the same version. The pending candidate remains available for explicit action after a refusal.

Core acceptance can itself continue runnable planes. Apply checks the exact accept receipt and resulting run and sends no additional continuation control. Continued execution then belongs to its own foreground call, readable by `accept_request_id`. Apply releases publication admission when Core settles that receipt. If another service's controller took the request and has not settled it after 30 seconds, Apply releases admission and reports `uncertain` with `accept_receipt_unavailable`; the queued accept then blocks another opted-in Apply with `controls_pending` until a controller settles it. Apply gives a short continued run at most one second to settle, and then reports the progress it observes while any longer run continues. Another live edit can be applied during that work. A service that is already closing does not dispatch acceptance and reports `accept_not_dispatched`. An earlier run pause stays in effect and independently paused planes remain paused. To act on a deliberate pause, inspect the current run, its gates and the pending revision, then send the intended explicit control with the current state version.

An opted-in result includes a timestamped `continuation` observation. `progress_observed` records a revised invocation or transition after exact acceptance. `accepted` records acceptance with progress still unconfirmed. `blocked` identifies a known refusal or stop, and `uncertain` identifies incomplete or ambiguous evidence. The observation includes a reason, next step, and available receipt, gate, revision and writer facts. The publication status `paused_pending` describes the staging milestone. Use `continuation.run` for the observed pending candidate and active revision.

A long Apply returns HTTP 202 with a local owned-call observation. Repeat the exact Apply body and request ID to retrieve its final result while that observation remains available. This reports the same call and does not repeat publication. Local observations last only within the service lifetime. Completed observations expire 300 seconds after call return, and the cache retains at most the last 128 joined calls. Active owned calls do not expire.

Read the local call for a cached response and its observation time. Publication records and frozen files are durable evidence separate from that cache. An exact opted-in Apply repeat after restart and the publication-status read can re-observe its saved identity and the exact Core receipt. The receipt of a known accept request can also be read through the request observation API. Re-observation sends no publish, submit or accept. Reusing the Apply ID with a different draft, target, base version or opt-in value returns `request_id_reused`. An interruption keeps its original reason across a restart. The reason `accept_dispatch_unconfirmed` means that staging completed but no decision about acceptance is recorded. The Apply may still be active, or its service ended there. Observe again before an explicit accept. Whenever an in-progress marker remains, the next step names `repair-publication`. A repair that outlasts its initial response also returns an observation. Use the publication-status read to inspect completion.

A partial publication retains an in-progress marker and frozen bytes. Ordinary cooperating OS mutations refuse `publication_incomplete`. Repair uses only that recorded snapshot:

```bash
millrace-os router draft repair-publication --home main --instance INSTANCE_ID
```

Nonterminal repair repeats pause, quiescence, validation, install, hash verification, and submission. It replaces a pause or submit that Core refused with a new request. It stays paused/pending. If cancellation made the target terminal, repair validates files for a fresh run and preserves the terminal results. It never submits or resumes that terminal run. Missing or corrupt frozen evidence refuses repair.

If Apply encounters an uncertain writer, it can report `publication_writer_unresolved` and retain an existing marker. Verify that exact writer has stopped, then submit public `reconcile_invocation` with the current version and the operator's evidence. If the controller died, submit `pause_run` first: Core then records the interrupted invocation as uncertain under a new state version. Read the run again and reconcile at that version. Reconciliation bypasses the publication guard while retaining its control slot and normal closing-intake restriction. Explicit repair can finish staging, including after an opted-in Apply. It leaves acceptance and continuation to separate operator controls.

All cooperating OS services share `<state_home>/os-client/publications/<instance_id>/`. Run each service in its own process: shutdown treats a command as its own work when its process holds Core's controller for that instance. Ordinary control admission holds the publication lock until its exact Core receipt or resolved call outcome establishes ordering. Pause, cancel, reconciliation, and read bypass this lock. Admission may create a local publication directory for a nonexistent 32-hex instance ID before Core refuses it. Non-hex IDs receive OS `invalid_instance_id`. Concurrent direct-Core or file edits during OS publication are unsupported.

## Stop and recover

The first SIGTERM/SIGINT closes ordinary router intake and starts one drain coordinator. Reads, diagnostics, and stop requests remain available. Every potential holder stays owned until its public call returns and is joined. Core's frozen invocation timeout or earlier run deadline governs dispatched work. Drain pauses the runs of calls that own work. It also pauses a run that one of its calls executes for another caller, as long as that call holds Core's controller. A repeated Apply or stop that only observes another service's work is joined without a pause or cancel of that run.

When Core exposes `millrace.router.execution.holds_controller`, shutdown uses that process-local observation. A failed query keeps the drain open for another read. Only older Core releases without the query use the legacy controller lock probe. Remove that probe when the minimum supported Core provides the query.

It sends a stop again when a closing controller refused it, when its controller died before applying it, or when the stop failed before Core recorded it. If the controller died after applying the stop while a command was still in flight, shutdown sends the stop once more; Core then records that invocation as uncertain, and it needs reconciliation before the run continues. A resume or acceptance that returned `queued` belongs to the controller that took it: that service executes the run and stops it when it shuts down itself. Shutdown here does not wait for it. If that controller died, the control stays queued in Core until the next control enters. A queued start can remain unresolved without a live holder, for example after a competing holder was killed. Its watcher keeps shutdown waiting, and a second signal cannot target a run ID that does not yet exist. Submit a public pause/cancel on that instance so a controller enters, processes the queued start, and stops its run. A persistently unreadable Core store also keeps shutdown closing until readable truth is restored; a read failure never means writers stopped. Exact `core_unknown_run` and `core_invalid_id` refusals identify no matching target, but every actual owned call must still return and join. `core_instance_integrity` can mean an absent or corrupt instance, so it remains unknown and keeps shutdown closing while reads and stop intake remain available.

A second deliberate signal requests Core cancellation, except for a run that another service has continued since this service last stopped it. OS never directly kills native children. Forced process death leaves Core's normal uncertainty and holds visible. The retained OS SQLite foundation refuses crash WAL/SHM sidecars and exposes its recovery shell instead of normal router routes. It preserves those files. An operator can explicitly select a fresh owned OS state directory with the same configured Core home to inspect and recover Core state. This does not recover old OS drafts or sessions automatically. The shared Core-home publication marker still blocks incomplete publication across OS state directories. No worker is recreated from an OS observation.

On Linux, press Ctrl+C in the serving terminal to start drain. On macOS with a PID file, run `millrace-os stop --timeout SECONDS` to verify the recorded daemon identity and observe exit. If the observation times out, drain can still be running. The client reports a timeout and leaves the service to finish its drain.

## Use the stock dashboard

In 0.23.1, the browser pages covered trust setup and recovery. For that
version's headless operations, see the
[0.23.1 router guide](https://github.com/tim-osterhus/millrace-os/blob/v0.23.1/docs/router-operation.md).

The optional stock dashboard lists configured homes and instances. Select a run
to inspect its planes, captured read-only graph, reports, blockers, and active or
pending revisions. The Graph view's Revisions panel shows validation diagnostics
when available. See [bounded router views](router-views.md) for the read API.

Review the exact request and target before sending a control. Core receipts
list the request status (`queued`, `applied`, or `refused`). The dashboard
uses call/v1 to show the receipt and OS call phase. A returned call records
the worker's return. Use call/v2 to check whether the worker and receipt
watcher both joined. See [router call observations](router-call-observations.md).

To confirm writer closure, inspect fresh Core evidence of quiescence, stopped
recorded and effective writers, and no in-flight work.

For the [owned demo](demo.md), the same run view shows its report and offers
**Finish** on the bound run. After selecting **Finish**, wait for the terminal
to confirm export and shutdown.

The OS packages include the prebuilt dashboard. Maintainers use Node to rebuild
the frontend assets. Precision, Command, and Studio share the same controls and
inspection views. The service shares saved theme, density, and panel preferences
through `config_dir/presentation.json`. Unsaved layout stays in the browser.
See [shared presentation preferences](presentation.md).
