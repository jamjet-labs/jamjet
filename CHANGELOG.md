# Changelog

All notable changes to JamJet will be documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
JamJet uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Security

- `serde_json` 1.0.157 fixes RUSTSEC-2026-0649, RUSTSEC-2026-0650 and RUSTSEC-2026-0659.
- `ed25519-dalek` 3 with `curve25519-dalek` 5.1.0 fixes RUSTSEC-2026-0620. Audit signatures
  made before the upgrade still verify.

### Fixed

- An approval or condition step cut off mid-step, as by a database restart, no longer waits
  out the dead attempt's reservation (up to 300 s) before it runs again. Steps that act on
  anything outside the engine still wait, so an effect is not run twice. An executor says
  which it is with `NodeExecutor::has_outside_effect`, `true` unless it says otherwise.

## 0.6.0 - 2026-11-24

### Added

- `/health` reports the commit the engine was built from (`commit`, null when the build had no
  record of it, and `commit_source`: `build-env`, `git`, `crate-package` or `none`) and a `features` list a
  client can check before it relies on a newer route. A build with `JAMJET_BUILD_COMMIT` set
  to anything but 40 hex characters fails. The Docker image takes it as a build argument, and
  the release builds pass it, including the cross-compiled one (`runtime/Cross.toml` passes
  the variable through).
- `JAMJET_STOP_TIMEOUT_SECS` says how long the platform waits between SIGTERM and SIGKILL.
  On a platform that sets `K_SERVICE` it is 10 s.
- `GET /approvals` lists pending approvals across runs, oldest first, with the digest to echo
  and the deadline. It reads the approvals read model, which can lag the log by one projector
  tick; the approve route still decides.
- `GET /executions/:id` says what the run is waiting for: `approval`, `step`, `worker`,
  `engine`, or null once it has ended. `GET /executions?waiting_for=worker` lists by it.
- The approve answer carries `repeat`, `sequence` and `waiting_for`.
- The approve route and the MCP approve tool take an optional `request_sequence`: the request
  the decision answers. A decision that would answer another request is a 409. Send it when
  you retry. A node can ask again with the same digest, and a retry without it decides the new
  request.
- Python: `client.list_pending_approvals(limit=None, after=None)`, and `request_sequence` on
  `client.approve()`.
- **Approvals carry a choice and a note.** A `human_approval` node can declare up to ten
  `options`; approving it needs a `choice` among them. The choice and the note are sealed
  into the audit entry and written to `state.__approvals.<node>`, so a condition can route
  on the choice. The pending request lists the options, in its `context` and as `options` on
  the item. A decided request in `GET /executions/:id/approvals` shows its `choice` and
  `note`. The YAML compiler reads `options`. `jamjet approve` takes `--choice` and `--note`.
  The `ApprovalReceived` event gains an optional `choice`. An older build ignores it, so a
  condition on the choice never matches there: do not roll back while such a run is live.
- `GET /executions/:id` carries `usage`: `input_tokens`, `output_tokens`, `cost_usd`,
  `billable_steps` (steps that name a model or report tokens or a cost), `cost_unknown_steps`,
  `tokens_unknown_steps`, and the same count for input and output tokens alone
  (`input_tokens_unknown_steps`, `output_tokens_unknown_steps`).
  It is counted from the run's event log by the fold the caps use. It covers the segment
  asked for and the `continue_as_new` segments before it, not later ones: ask for the latest
  segment's id for the whole run. It is null when the log holds an event this build cannot read. The MCP
  `jamjet_get_execution` tool carries it too.
- **A run's own worker can make its model calls.** A `model` node with `executor: worker` is
  handed, by execution, to the worker that started the run, with its budget left. The engine
  still checks the model against the allow list, the caps and every tool call, and writes the
  step's state itself from the worker's answer. The step goes to a new built-in queue,
  `model_worker`, which only a claim naming the run is given. See "Model steps run by the
  run's own worker" in the deployment guide, which also says what the engine trusts the
  worker for and what it checks.
- The claim of such a step carries `budget_left` beside the payload: what each cap leaves,
  counted from the read of the run's log that decided the step may fire, null for a cap the
  run does not have, 0 for a cap the engine cannot check. The payload is
  the request the engine built from the run's state: the node's prompt, or for a node with no
  prompt, the conversation in `state.messages`. A step whose request has no prompt to send
  fails at claim with the in-process executor's words (`blocked`).
- `POST /work-items/:id/complete` takes `model_result` for such a step: `content`,
  `finish_reason`, `model`, `tool_calls` as a flat `{id, name, arguments}` list, both token
  counts, and an optional `cost_usd`. It refuses, in order: a caller who may not claim the
  item (404); no fence or a stale one (409); an `output`, a `state_patch`, usage beside the
  answer, or no answer (400); an answer that does not parse (422); a token count left out or
  a cost that cannot be counted (400); a model id that is empty, long or holds an invisible
  character, more than 256 calls, a `finish_reason` that disagrees with the calls, an empty or
  repeated call id, or a call to a tool the node does not offer (422); a gate or block put on
  after the claim (409); a reported model off an allow list (409, a `PolicyViolation`, and the
  step fails for good). The engine builds the output and the state patch with the in-process
  executor's function, so both executors record the same step.
- Under any cap, an answer without both token counts fails the step for good, and under a
  dollar cap so does a cost that cannot be counted: the step may have paid, and a retry would
  pay again with nothing recorded. Without a cap it is a plain 400. Usage that does not parse
  (a negative, fractional or string token count, a cost that is not a number) is treated the
  same way under a cap that reads it, and is a 422 without one. So is an answer that does not
  parse and leaves out a token count, under any cap, whatever else is wrong with it.
- A cost left out is not a cost that cannot be counted. Under a dollar cap, an answer that is
  otherwise valid and sends no `cost_usd` is accepted (200) and recorded with its cost
  unknown, and the scheduler then fails the run with `cost_not_reported`. The answer is
  recorded, so the worker must not send it again (a second send is a 409). A negative cost,
  or one over the ceiling, is a 400: the answer is not recorded, and under a dollar cap the
  step fails for good.
- An answer sent after the step's lease ran out is a 409 and records nothing, also before
  the scheduler or another claim takes the step back: the lease is read on the store's clock.
- A long output is moved to the artifact store, as the in-process worker moves it, so both
  executors record the same event.
- `/health` lists `worker_model_steps` in `features` once the engine runs model steps for a
  run's own worker. A client checks it before it registers a worker model node, and the
  Python SDK does in drive mode. An engine that does not list it ignores `executor`.
- **The engine can run with its loops off.** With `JAMJET_BACKGROUND=off` it starts no
  scheduler, projector, in-process workers, audit outbox drain or cron. A scheduler calls
  `POST /ops/tick` (operator role) about once a minute, and each write advances its run
  before it answers. This is for a serverless container platform that gives an instance no
  CPU between requests. See "Request-driven mode" in docs/guides/deployment.md.
  - `POST /ops/tick` does once what the loops do: it reclaims lapsed leases, seals the audit
    outbox on Postgres, advances each running run from where the last tick stopped, runs the
    engine steps still on the queues (model and eval calls among them, waited for past the
    budget), and projects approvals. It answers with a report, or with `{"ran": false,
    "reason": "busy"}` while another tick holds the lease. Two ticks never run at once, on
    one engine or on several sharing a store. The lease is 30 s, and a running tick renews it
    every 10 s, so a tick that died frees it within 30 s. The body can only lower the budget
    (`{"budget_ms": n}`, at least 100), and an unknown field is a 400. It is a 503 while the
    server stops, and a 409 on an engine with the loops on and no embedded workers.
  - After `POST /executions`, approve, cancel, an external event, a work item's complete or
    fail, and the MCP tools that start, approve and cancel a run, the engine dispatches the
    run's next steps and runs its own quick steps (`condition`, `human_approval`,
    `limit_exceeded`) within `JAMJET_INLINE_ADVANCE_MS`, as the engine and not as the
    caller. It never changes the answer, and the answer waits for it for at most
    `JAMJET_INLINE_ADVANCE_MS` and 1 s more, and not past a stop signal; past either the
    advance goes on as work the shutdown waits for. With the loops on it does nothing.
  - Settings: `JAMJET_TICK_INTERVAL_SECS` (60), `JAMJET_TICK_BUDGET_MS` (45000),
    `JAMJET_INLINE_ADVANCE_MS` (2000) and `JAMJET_TICK_ENGINE_CONCURRENCY` (4).
  - `/health` carries `background` (`on` or `off`) and `tick_overdue`: true when the loops
    are off, no tick has finished for three intervals and none holds a live lease, null with
    the loops on or when the store could not be read. `status` is unchanged. While a tick is
    overdue, a request logs one error line, at most once every 5 minutes. `GET /ops/status`,
    for any role, returns the stored tick state and the last tick's report.
  - `features` in `/health` lists `ops_tick`. `jamjet ops tick` checks for it.

### Changed

- With `K_SERVICE` set, the server refuses a SQLite file, because such platforms lose their
  disk when an instance stops. `JAMJET_ALLOW_EPHEMERAL_STORE=1` allows it with a warning.
  Only `serve` checks. Nothing changes off such a platform.
- The shutdown fits the stop timeout: on a platform the default grace is 4 s, not 20 s, and a
  grace that does not fit stops startup. A by-execution claim that is waiting when the stop
  signal arrives answers `{"claimed": false, "reason": "draining"}` within half a second. A claim that
  arrives after draining has started gets `{"claimed": false}` with no reason; a client
  should ask again after about a second, and the next claim usually lands on another instance.
- Docker images are pushed for `crates-v*` tags only, and `latest` is the newest release. A
  manual run of the image workflow on a branch fails before it builds.
- Sending the same decision twice answers 200 with the first decision's sequence and records
  nothing. A different decision on a decided request is still 409. A decision on a decided
  request by another principal now says it was already decided, not that nothing is pending.
- The approve answer's `execution_id` is always the `exec_<uuid>` form `POST /executions`
  returns. It used to echo the id as sent, so a client that sends a bare UUID and compares
  the echo gets a different string.
- An approval sent again by the same principal without its `action_digest`, on a run that
  has ended, is now 400 (the digest is required), not 409 (the run has ended). The repeat
  check runs before the run's status is read. With the digest it answers 200.
- A decision without `node_id` that matches the caller's decision on another node, while a
  request is pending, is now 400 ("specify node_id"). It could be a retry or a decision on
  the pending request. Before, it decided the pending request.
- The MCP tool text no longer says to filter by `paused` to find approvals. A run waiting for
  one stays `running`. `jamjet_get_execution` now carries `waiting_for`, as
  `GET /executions/:id` does.
- A decision's note (`comment`) is at most 4 KiB. It refuses control characters other than
  newline, carriage return and tab, and invisible format characters: zero-width joiners and
  spaces, soft hyphens, bidi controls. A `comment` with one of them was accepted before and is
  now a 400: an emoji sequence joined by a zero-width joiner, Persian text with a zero-width
  non-joiner, a soft hyphen pasted from a word processor. The MCP approve tool refuses a
  `comment` that is not a string; it used to drop it. Each decision reads the run's workflow
  once more, to check the options.
- A request raised by an older build, for a version whose stored definition has options, is
  answered 409 `OptionsChanged` by every decision, a rejection included.
- Migration 0017 adds an index for the approvals list. A build from before it will not open
  a store that has run it, so there is no rollback past this release.
- A step is counted when it names a model or reports tokens or a cost. One that reports none
  of these is not counted under any cap, so a `python_fn` that calls a model and returns no
  usage keys is never stopped.
- Under `cost_budget_usd`, a counted step that reports no cost stops the run. The built-in
  provider adapters report none; the model sidecar does, for a model litellm can price. Under
  a token cap, a counted step that reports no count for the tokens the cap reads stops the
  run: report both counts, 0 included. The trip carries a `reason` (`cost_not_reported`,
  `tokens_not_reported`, or `cost_cap_invalid`), and `jamjet audit` shows it.
- Upgrading with runs in flight: a run under `cost_budget_usd` that already ran a model step
  in process fails on its next pass with `cost_not_reported`, because the older worker
  recorded that step with no cost. A run under a token cap with an HTTP step that reported
  one of its two token counts fails the same way, with `tokens_not_reported`, when the cap
  reads the other. Drain such runs before upgrading.
- A budget trip no longer rolls a `continue_as_new` run over to a new segment; it fails the
  run. `continue_as_new` is not read. A step refused at its cap fails for good, and a claim
  that names the run is told `budget`. A named claim retried after that refusal reads
  `blocked`, because the node has already failed for good.
- A `continue_as_new` rollover cut short by a crash on the older build ends with both
  segments `Failed`, not the parent `LimitExceeded`. Nothing needs repair by hand.
- `cost_budget_usd` must be between 0 and 10,000 when a new version is registered (400
  otherwise). A version already stored with a cap outside that range still re-registers
  unchanged (200). `on_budget_exceeded` is still accepted and is read by nothing. A stored workflow whose
  `cost_budget_usd` is negative, NaN or above 10,000 now fails its run on the first pass, with
  reason `cost_cap_invalid`. Before, infinity meant no limit and a large finite value was
  compared as it stood.
- `__budget` is no longer read. The in-process worker still writes it, for display, and its
  `total_cost_usd` now counts the step's cost (it passed none before).
- A cap trip is recorded at claim with the refused step's name, and when the scheduler fails
  a run it names the last step that spent, in any segment of the run.
- A run whose earlier segment holds an event this build cannot read stalls: with a cap set
  it is not advanced, and one `RunStalled` is recorded.
- Recorded usage differs by transport in one case. A step that finishes after its run has
  failed on a cap is withdrawn over HTTP (409), so its spend is not recorded. In process it
  is recorded after the failure, and counted.
- Public crate API: `ModelResponse` and `ExecutionResult` gain `cost_usd` (and
  `ExecutionResult` gains `Default`); `CostBudgetExceeded` and `TokenBudgetExceeded` gain an
  optional `reason`; `DispatchGuardOutcome` gains `Spent`; `guard_item` takes one more
  parameter; `BudgetState::exhausted` is deprecated, and the worker's
  `check_budget_before_execution` and `check_budget_after_execution` are gone. A malformed
  sidecar cost, or one that is not in USD, fails the step for every model registry caller;
  an eval judge's scorer fails instead. `tool_effects` records gain `cost_usd`, and older
  records replay with no cost. An agent card's `cost_budget_usd` now counts the sidecar's
  cost in process. The complete route answers 400 for a cost above 10,000 or a currency other
  than USD. Its text for a bad cost is now "cost_usd must be a number from 0 to 10000" (it was
  "cost_usd must be a non-negative number"). Under a dollar cap, a fenced completion whose
  cost cannot be counted also fails the step for good in the same write, and the 400 says so
  ("...; the run has a dollar cap, so the step failed"): the step may have paid, and a retry
  would pay again with nothing recorded. When the store cannot be read or that write fails,
  the answer is 503 and the item stays claimed, so the client sends the completion again.
- The Ollama adapter fails a call whose answer has a token count that is not a whole number,
  or leaves a count out of an answer that is not final (`done` is not `true`). It used to
  record 0, which a token cap reads as known. A count left out of a final answer is still 0:
  Ollama leaves a count of zero out.
- Removed: `rollover_segment` (its caller was the budget trip), with its five tests, and the
  worker's pre-call budget check with four more tests it carried, nine worker tests in all.
  Their cases are covered by the caps unit tests and `run_caps`.
- `model_worker` is a built-in queue name: a new `external_fn` version may no longer name it
  (400). A version already stored with it still re-registers.
- `executor` on any node kind but `model` is refused when a new version is registered, and
  `claim` on a `model` node is refused too. Write `executor` only for `worker`:
  `"executor": null` is refused on every kind. An older engine drops `executor` and makes the
  call itself, so check the engine's version before you rely on it. The YAML compiler does not
  write it yet. The Python SDK writes it for `agent.run_durable(drive=True)`.
- A model node that an older engine stored with `executor: "worker"`, which it ignored, now
  hashes differently, since the field is now part of the definition. Such a stored version
  switches to worker execution on upgrade: an approval bound to it before the upgrade is
  asked again, its new steps go to `model_worker`, and its runs wait there until the run's
  worker claims them. A stored model node with an `executor` value this build does not know
  no longer parses, and its runs fail closed.
- `POST /work-items` refuses a worker model node (400): its payload is the request the claim
  hands out, and only the engine builds it.
- The completion of every other kind is unchanged: `output` and `state_patch` are still
  required (422), and `model_result` on one is 400. Complete, fail and heartbeat now read
  whether an item is claimable only by its run from the registered node as well as the
  item's marker, so an item enqueued without the marker is still its run's alone. A step of
  a worker model node that the engine holds (put on the engine's `model` queue by hand) is
  not the worker's to complete or fail (403). One thing moved: a run, workflow or node
  that cannot be read is now answered (503 or 409) before a bad cost (400) or a zero fence
  (409). The statuses are the same.
- What a worker model step does not do yet:
  - It writes no `__budget` display counters, and it has no `jamjet.node` span, GenAI
    attributes or `gen_ai.client.token.usage` metric: those count steps the engine runs.
    Its usage is on the log and in `usage`.
  - The spend of a step that fails for good is not counted, as for any failed attempt. That
    includes a step whose reported model is off an allow list: only its `NodeFailed` is on
    the log, so the run's usage leaves that call out.
  - A model off an allow list, reported after the run was cancelled, records its
    `PolicyViolation` in the cancelled run's log before the answer is 409.
  - If another claim takes the lease back between the engine's last read of it and the write
    of that violation, the violation is recorded for a step the new holder then runs.
- `JAMJET_BACKGROUND` defaults to `on`, so nothing changes until it is set. It takes `on` or
  `off`. Any other value, `0`, `false` and empty included, stops the server. With it `off`,
  `JAMJET_EMBED_CRON=1` stops the server (the Docker image sets it, so pass
  `JAMJET_EMBED_CRON=0`), `JAMJET_EMBED_WORKERS` is ignored, and on Postgres
  `JAMJET_TICK_ENGINE_CONCURRENCY` must be below `JAMJET_PG_POOL_SIZE - 1`. With the loops
  on, on a platform that sets `K_SERVICE`, the server logs one warning that they need CPU
  between requests.
- A value of `JAMJET_TICK_INTERVAL_SECS`, `JAMJET_TICK_BUDGET_MS`, `JAMJET_INLINE_ADVANCE_MS`
  or `JAMJET_TICK_ENGINE_CONCURRENCY` that is set but not valid stops the server, with the
  loops on too.
- With the loops off, only a tick runs the projector, so `GET /approvals` can lag the log by
  one tick interval. A model or eval step the engine runs waits for a tick.
- `GET /executions/:id/approvals` reads the approvals read model only when it has caught up
  with the run's log, and reads the log otherwise, with the loops on or off. A run that ended
  after the projector's last pass, or a request raised or decided since, no longer lists a
  decided request as pending or leaves a new one out.
- `StateBackend` gains `begin_tick`, `renew_tick`, `finish_tick` and `tick_status`. Their
  defaults refuse ("this backend cannot coordinate ticks"), so a backend outside this
  repository still compiles, and `POST /ops/tick` on it is a 500.
- SQLite gains an `engine_ticks` table, created when the store opens and not through a
  migration, so a file still opens on the build before this one.
- Postgres gains migration `0003_engine_ticks.sql`. A build from before it refuses a database
  that has run it, so do not roll back below this release once it has run.
- New public API: `TickBegin`, `TickOutcome`, `TickStatus` and `MAX_TICK_LEASE` in
  `jamjet_state`; the `jamjet_api::driver` module, and `Background`, `DriverConfig` and
  `background_plan` in `jamjet_api::startup`; `Scheduler::advance_one` and `reclaim_once`,
  with `PassReport`, `Dispatched` and `Reclaimed`; `Worker::run_item_for`;
  `Shutdown::track` and `stopping`.

### Fixed

- **Run caps hold on every transport.** A run's tokens and cost are now counted from its own
  event log, across continue-as-new segments, and both `token_budget` and `cost_budget_usd`
  are enforced for in-process and HTTP workers alike. A step that would start on a spent run
  is refused. A run past its cap fails before anything after it runs. Steps already running
  when the cap is reached still finish. In process their spend is recorded and counted, so a
  run can end above its cap by the steps that were in flight: with parallel branches, by
  their width. Over HTTP a step that completes after the run has failed is withdrawn (409),
  and its spend is not recorded.
- A cap trip after a model call no longer throws the paid result away and pays for it again
  on retry. A failed read of the log at the cap no longer lets the step through.
- A failed attempt's spend is still not counted: the fail route takes no usage. Under a
  dollar cap, a completion refused before its cost is read (a string cost, a number that does
  not parse) or sent unfenced with a bad cost leaves the step to retry, and the first
  attempt's spend goes uncounted. An `eval` judge and a remote agent called by `agent_tool`
  report no spend, so they are held at the cap but not counted.
- A `coordinator` node's LLM tiebreaker now reports its tokens and cost on the step, so the
  run caps count them. It named its model and reported neither, so under a cap the step
  read as unknown spend and failed the run.
- A completion sent without its lease fence settles only an item that is still claimed. Sent
  again, it is 409 ("the work item is not claimed") and records nothing. On SQLite each
  repeat used to record the step again, cost included, so three sends of one $0.40 step read
  as $1.20. An unfenced completion of an item no worker has claimed, or of an unknown item id,
  is 409 too (it was 200, or 404 for an unknown id on SQLite).
  `StateBackend::complete_work_item` now returns `bool`, `false` for an item that is not
  claimed, as `complete_work_item_fenced` does.
- Python: a model call that litellm cannot price reports no cost, not $0. `cost_usd` is
  `None` on `ModelResponse` and `ModelCallRecord` (now `float | None`), and the model sidecar
  sends `null`, so under `cost_budget_usd` the run stops after that step. `BudgetMiddleware`
  adds nothing to its own cost total for such a call, and under a dollar cap it denies the
  next call, as the engine does: the spend is unknown. `BudgetExceededError` gains
  `cost_unknown`. A token-only budget still counts the call's tokens and goes on.
- Python: the workflow compiler holds `cost_budget_usd` to the range registration accepts,
  0 to 10,000. It now compiles 0, which it refused, and refuses a cap above 10,000, NaN or
  infinity, which it compiled for the engine to refuse.
- **An engine no longer drops a request when a worker task has moved threads.** A worker held
  a node's tracing span open across its awaits (and the A2A step did the same), so when the
  runtime moved the task to another thread the first thread kept a span that had closed.
  With `tracing-subscriber` 0.3.21 and later, that thread then panicked the next time it
  asked for the current span, in whatever request it was serving, and the caller saw a
  connection closed with no answer. The span is now attached to the work, not held open, so
  every thread leaves a span where it entered it. This showed up about once in six runs of
  the two-engine tests on a busy machine, and the tests now fail if an engine thread panics.

### Security

- **Engram: scope ids, categories and search text are bound parameters, not SQL text.**
  The SQLite and Postgres stores wrote these values into the query with their
  single quotes doubled. That is not an escape on a Postgres server with
  `standard_conforming_strings` off: a scope id containing `\'` closed its own
  literal, so `delete_scope_data` for one organisation deleted every
  organisation's facts, and a listing by scope returned them. SQLite, and Postgres
  with the default setting (on), were not affected. The graph store's
  `delete_by_scope` and `neighbors` and the fact store's `list_facts`,
  `delete_scope_data` and `delete_scope_returning` bind every value now.

- **Engram on Postgres: `update_fact` works.** It bound every value as text,
  and Postgres has no `uuid = text`, so every patch failed with "operator does
  not exist". Consolidation ignores that error in places, so superseded-by
  links and the summarized marker were never saved on Postgres. Each value is
  bound as its column's type now.

- **SQLite 3.54.1, through `sqlx` 0.9.1** (RUSTSEC-2026-0459, CVE-2026-119375:
  SQLite before 3.54.0 can return uninitialized memory when it opens a database
  beside a crafted `-wal` file). `libsqlite3-sys` moves from 0.30.1 to 0.40.0.
  sqlx 0.9 no longer brings in `rsa`, so RUSTSEC-2023-0071 leaves the tree too,
  and the dependency audit runs with no advisory suppressed.
  The crates that use sqlx require `libsqlite3-sys` 0.39.0 or later, so a
  project that upgrades them with an older lockfile gets the fixed SQLite too.
  **The minimum Rust version is now 1.94**, up from 1.89: sqlx 0.9 requires it.

- **Approvals are bound to the approver, the run's initiator and the exact action.**
  Behaviour changes to plan for when upgrading:
  - The MCP bridge requires a Bearer token outside dev mode, for every method.
  - The recorded approver is the API token (`token:<id>`), never a body `user_id`.
    `reviewer` tokens may now approve.
  - The token that started a run cannot approve it (403). A run with no recorded
    initiator (started in dev mode, or before this release) cannot be approved
    outside dev mode. `JAMJET_ALLOW_SELF_APPROVAL=1` turns both checks off.
    Separation of duties distinguishes tokens, not people: issue one token per human.
  - An approval covers one action: run, node occurrence, node definition and the
    payload the node is dispatched with (its `input`, for function nodes). If any of
    those change, the node asks again. The payload, not the run's materialized
    state: the two disagree on nested objects, so binding the state showed the
    reviewer one input while the node ran on another. Outside dev mode an `approved`
    decision must echo the pending request's `action_digest` (or `calls_hash` for an
    agent tool dispatch): missing is 400, stale is 409. The pending listing shows the
    payload and node the digest covers (`action_basis.payload`).
  - An agent tool dispatch approval binds the run, the occurrence and the node
    definition as well as the tool calls: its request carries an `action_digest`
    built by the same function as every other node's. A dispatch node that
    completed and is dispatched again with the same calls asks again instead of
    firing on the first approval. A dispatch approval from before this release
    (bound to `calls_hash` only) authorises nothing by itself; the node asks again.
  - The ADK dispatcher no longer takes the code it runs from run state. It used to
    import whatever `module:function` the run's `tools` map named for a call and
    follow any attribute path, and the run's state is the initiator's to seed, so
    a call named `lookup` could run a blocked `send_wire` (directly, through
    `send_wire.__call__`, or through a re-export). `jamjet.agents.tool_runtime` now
    accepts a `tools` entry only when it names a `@tool` registered under the
    called name and is exactly that tool's own `module:qualname` (what the SDK
    compiler writes); anything else is refused and nothing runs. An entry may
    still select a same-named `@tool` from another importable module, but never
    code the engine did not see: the engine matches the call on that handler and
    binds it into the approval. A call with no entry resolves through the `@tool`
    registry by name. Checking an entry may import its module (running its
    top-level code); a refused entry leaves the registry as it found it.
  - The engine also matches each call on the handler its `tools` entry names (as
    written and in dotted form) and on that function's own name, binds the handler
    into a per-call approval, and blocks the batch when an entry is not a
    `module:function` string, has a function-path segment starting with `_`
    (`send_wire.__call__`), or a module segment starting with `__`. This is
    defence in depth: a pattern still binds a name, not code, and only a catch-all
    binds an author who writes their own IR.
  - Behaviour changes for ADK users:
    - SDK-started runs carry the compiler's `tools` map, so their calls are now also
      matched on handler and function name (`blocked_tools: ["delete"]` blocks a
      tool `archive` whose function is `delete`; `payments.*` catches tools defined
      in `payments.tools`).
    - A `tools` entry must name a `@tool`. A plain function in the map, or a path to
      a tool under another name (a re-export, an alias, an attribute such as
      `.__call__`), is refused.
    - A stale entry is refused rather than silently replaced by the registry: after a
      tool module is renamed, recompile the agent so its map matches.
    - A tool whose function name starts with `_` is refused by the engine when the
      map names it; rename it.
    - A tool defined in `__main__` is refused; define tools in an importable module,
      as the examples do.
    - Tools defined inside a function (a factory or closure) and `@staticmethod`
      over `@tool` resolve when the tool is registered in the worker (the factory
      has run, or the class's module has been imported); otherwise their entry
      cannot be walked and is refused.
  - A decision carrying a `state_patch` is refused with 400. The edit never reached
    the executed action, so recording it was a false record.
  - The worker protocol evaluates the same policy and approval rules as the
    in-process worker, for every node kind: a gated or blocked node is withheld from
    `POST /work-items/claim`, and `POST /work-items/:id/complete` refuses a result
    for a gated node with no approval for its current occurrence. `POST /work-items`
    is operator-only.
  - The tenant routes are operator-only, reads included, and an operator can read or
    change only the tenant of their own token. Before this, any developer could
    `PUT /tenants/:id` and drop a tenant-level approval gate. The route/role table
    is in docs/guides/security.md.
  - Neither a run's initial input nor a worker's reported `state_patch` can write
    the engine's bookkeeping key `__budget`; `start_run` (REST, MCP and cron) and
    `POST /work-items/:id/complete` drop it. It was a way to reset a
    run's budget and to change later nodes' input outside any approval.
  - `agent_tool_dispatch: true` is refused at `POST /workflows` on any node that is
    not the ADK dispatcher (`jamjet.agents.tool_runtime:dispatch_tool_calls`), and on
    every `java_fn`. The flag used to send a node's policy straight to the per-call
    guard, so an author could flag an ordinary function, present no tool calls, and
    pass a tenant `["*"]` gate. Every node's own names are now checked first,
    dispatch nodes included; a dispatcher matched by a gate is held with an approval
    of its full payload even when it has no calls, and that approval covers its calls.
  - A tenant policy is parsed strictly. `PUT /tenants/:id` refuses a policy that is
    not an object of `blocked_tools`, `require_approval_for` and `model_allowlist`
    with the right types (400), so a misspelt field can no longer be dropped. A
    stored policy that does not parse (written by an older build or by hand) now
    blocks every node of the tenant with a rule naming the fix, on the claim route
    and in-process alike, where it used to read as no tenant policy at all.
    To fix one, `PUT /tenants/:id` with a corrected policy, or `{"policy": {}}` to
    clear it; a `null` or missing policy keeps the stored one.
  - Tenant policy now applies to nodes the embedded workers run on SQLite. The base
    SQLite backend, which the scheduler and the embedded pool use, could not read a
    tenant record, so a tenant's `blocked_tools`, `require_approval_for` and
    `model_allowlist` never applied to in-process kinds (`tool`, `mcp_tool`,
    `a2a_task`, `model`, `agent`), while the claim route applied them. Behaviour
    changes for a SQLite deployment with embedded workers and a policy on its
    `default` tenant row:
    - `model_allowlist` now applies to in-process model nodes, so a model outside it
      fails the node (and the run);
    - `require_approval_for: ["*"]` now holds every in-process `tool`, `mcp_tool`,
      `a2a_task` and `agent` node; runs started by a cron job with no recorded
      creator have no initiator, so those holds can never be approved outside dev
      mode;
    - a `default` row whose policy (or timestamp) cannot be read now refuses every
      node: a policy that does not parse blocks it (see above), and a row the
      backend cannot read at all leaves every node unavailable to retry until the
      row is fixed.
  - A node blocked by policy fails its run. Both transports settle the item and
    record `NodeFailed { retryable: false }` in one fenced commit, so the scheduler
    fails the run on its next tick. Before, a block on `POST /work-items/claim` left
    the run `Running` forever, and the in-process worker retried the blocked node
    until its attempts ran out, recording a violation each time. A node whose IR the
    engine cannot evaluate is failed the same way.
  - `python_fn`, `java_fn` and `external_fn` nodes can now be gated and blocked.
    Their policy names are the handler reference (`module:function`,
    `class/method`, `queue/handler`) and the node id. Before, these kinds had no
    name, so no pattern matched them. Behaviour change: an existing policy whose
    pattern matches one of these names, `["*"]` in particular, now gates or blocks
    these nodes where it used to let them through. The node id counts as a name,
    so a `blocked_tools` pattern written for tools can now hit a function node:
    `blocked_tools: ["delete_*"]` blocks a `python_fn` node with id
    `delete_temp_files`. Because a blocked node now fails its run (see below), such
    a run fails where it used to complete. Check `blocked_tools` patterns against
    your function node ids before upgrading. Python and Java handlers also
    match in canonical dotted form, so `payments.transfer:send` and
    `payments:transfer.send` are one name. This also widens existing patterns,
    toward refusing: the module/function boundary disappears, so
    `blocked_tools: ["db:drop*"]` now also blocks `db.dropdown:load`, and
    `myapp.payments:*` covers every submodule (`myapp.payments.audit:log`). Since a
    block fails the run, review handler patterns before upgrading. A pattern still
    binds a name, not code: a
    re-export reaches the same function under another path, so only a catch-all
    binds an author who writes their own IR.
  - `mcp_tool` nodes are now matched on their tool. The policy engine read a
    `tool_name` field the kind does not have, so no `blocked_tools` or
    `require_approval_for` pattern ever applied to an `mcp_tool` node. Behaviour
    change: an existing pattern that names an MCP tool now gates or blocks it.
  - Node ids must be 1 to 128 ASCII letters, digits, `_`, `.` or `-`, and a node's `id`
    must equal its key in `nodes`; `POST /workflows` refuses anything else (400). Node ids are author-chosen and are printed into the
    approve command a reviewer pastes. Behaviour change for IR with other ids; every
    id the SDK compilers generate, and every example in this repo, already conforms.
  - A registered workflow version is immutable: an identical re-register is a 200
    no-op, a different IR under the same version is a 409. Identity is the
    canonical content hash, so key order and whitespace do not matter.
    For anything that re-registers its workflows at boot (PAS does): an edited
    graph under an unchanged version now fails boot with 409, where before the
    new IR silently replaced the old one. The first boot after upgrading also
    fails if the database already holds a copy of an unchanged version that
    differs from what the code now builds (a past edit made without a version
    bump). Remedy: bump the workflow's version, which is the supported fix and
    keeps runs of the old version readable; or, if no run of that version still
    needs its old definition, delete the stale row
    (`DELETE FROM workflow_definitions WHERE tenant_id = ? AND workflow_id = ? AND version = ?`;
    PAS runs in the `default` tenant)
    and boot again.
  - The embedded cron scheduler starts runs in-process instead of POSTing to
    `/executions` without a token, which failed with 401 outside dev mode. A cron
    job records the token that created it (`created_by`, migration 0013), and its
    runs take that token as initiator, so the creator cannot approve them. Jobs
    created before this upgrade have no creator; their runs cannot be approved
    outside dev mode until the job is recreated.
  - `jamjet-timers` public API changes (a breaking release for that crate, so the
    next crates.io publish needs a major-compatible bump, 0.5 to 0.6):
    `CronStore::delete` now takes `(tenant_id, name)` and `CronStore::disable` takes
    the job id; `CronStore::list_for_tenant` is new; `CronJob` gains `created_by`
    and `tenant_id`; `HttpCronLauncher` and `CronScheduler::new` are removed.
  - The unused HTTP cron launcher (`HttpCronLauncher`, `CronScheduler::new`) is
    removed. It POSTed `/executions` with no token, so it failed outside dev mode,
    and giving it a token would have made that service the initiator of every cron
    run. Cron runs through the server's embedded scheduler.
  - Cron jobs belong to a tenant. `POST`, `GET` and `DELETE /cron` act on the
    caller's tenant only, a job name is unique per tenant (migration 0013 rebuilds
    `cron_jobs` with `UNIQUE (tenant_id, name)`), and a job's runs start in its own
    tenant. Before, jobs were global: any tenant could list them with their input,
    and replace or delete one by name, and every run started in `default`.
  - The runtime is single-tenant, and now says so. On SQLite token validation
    never read a token's tenant and put every token in `default`; it now reads
    it, and a token of any other tenant is refused with 403 ("multi-tenant
    tokens are not supported by this runtime yet"), on REST and MCP. The API
    layer is tenant-scoped but the engine under it is not, so such a token could
    register a workflow version that the default tenant's runs were scheduled
    from, and its own runs lost their tenant and tenant policy after the start
    node. `JAMJET_TENANT_TOKENS_AS_DEFAULT=1` (read once at startup) restores the
    old behaviour, where such a token acts in `default`; it gives no isolation.
    Upgrade note: a deployment that inserted non-default tokens by hand gets 403
    for them until it sets that variable or moves the tokens to `default`.
    The embedded cron launcher follows the same rule: a job in any other tenant
    starts no run (a warning is logged at each due time), unless the opt-out is
    set, in which case it runs in `default`.

- **Approval requests can expire.** A tenant, workflow or node policy may set
  `approval_timeout_secs` (1 s to 1 year) and `escalate_after_secs` (shorter, same
  policy). Every level is a ceiling: the shortest timeout and the shortest escalation
  any of tenant, workflow and node sets apply, so a workflow or node can only shorten
  the tenant's deadline (an escalation that would not come first is dropped and
  logged; the timeout is never extended). A request records `expires_at` and `escalate_at` (UTC) in its context, and the pending
  listing shows them. When a request expires, the scheduler records `approval_expired`
  and treats it as a rejection by `system:deadline`: the node and the run fail as on a
  rejection; nothing is ever approved by a deadline. At `escalate_at` it records
  `approval_escalated` once, for notifiers. A decision after the deadline is 409 and
  records nothing. A decision and the expiry of one request cannot both land: each
  appends through the new `StateBackend::append_event_if` (a trait method a custom
  backend must implement) under the condition that the request is still pending.
  Invalid deadlines are refused at registration and at `PUT /tenants`. The dead
  `timeouts.approval_timeout` field is removed and a non-null value is refused when a
  NEW version is registered, since nothing ever enforced it; a version already stored
  with it still re-registers idempotently (and still has no deadline: register a new
  version with `approval_timeout_secs` to get one).

- **Approval requests are sealed into the audit chain.** Only the decision was sealed;
  the request a worker or the claim route raised was in the event log alone, so what
  was asked could be rewritten unnoticed. Every `tool_approval_required`,
  `approval_expired` and `approval_escalated` is now sealed into the signed,
  hash-chained audit log with its action digest and deadline. Requests are recorded
  through one helper shared by both guards and both transports; the in-process worker
  pool and the scheduler take the server's `AuditEnricher` (`with_sealer`) through the
  new `ApprovalSealer` trait. Every record is sealed under the run's own tenant; the
  scheduler reads it from the execution row through the new
  `StateBackend::execution_tenant` (a trait method a custom backend must implement). A
  seal that fails is recorded in the run's log as `audit_seal_failed` (naming the
  unsealed event) and counted (`AuditEnricher::seal_failures`), since `verify_chain`
  cannot see an entry that was never written. `ApprovalSealer::seal_approval_record`
  returns a `Result`.

- **Clients can approve what they reviewed.** `jamjet approvals` prints each pending
  request's digest, what it covers and the exact approve command (`--show-basis` prints
  the bound payload). The command is printed alone on its line with every argument
  shell-quoted, and is omitted for a value holding control characters, so it is safe to
  paste. The Java SDK's `approve` overload that takes an action digest is listed under
  the Java SDK changes below.

- **The tool-effect idempotency key is derived by the engine, not taken from the request
  body** (#130). `POST /work-items/:id/complete` persisted the caller's
  `idempotency_key` verbatim, so a worker holding item B's lease could complete B while
  echoing item A's key: the backend filed B's output under A, and a later replay for A
  returned a result A never produced. The key is now derived from the coordinates the
  engine recorded for the item — `StateBackend::get_work_item` was added so the route
  can ask rather than believe the body, and the tenant-scoped backend filters that
  lookup by tenant.

  A worker that omits the field now gets replay coverage anyway, since the engine
  derives it either way.

  Derivation runs before `commit_turn` appends the `NodeCompleted`, so a linear run
  reproduces the claim's key exactly. A node running beside a sibling whose
  `state_patch` landed in between derives a different key and loses replay exactness —
  already v1's documented posture (`F-2c-3`), and why a mismatch warns rather than
  failing the completion.

- **Dropped `hyper 0.14` and `h2 0.3.x` from the tree** (RUSTSEC-2026-0258, h2 unbounded
  empty DATA frames). The OTLP stack moved from opentelemetry 0.22 / tonic 0.11 to
  opentelemetry 0.32 / tonic 0.14, which was the only thing holding the pre-1.x hyper
  line in. The `cargo audit` suppression is removed, and the unused workspace `tonic`
  dependency is gone with it.

  The suppression's own risk note was too generous: it read the advisory as not
  flagging the `h2 0.4.15` used by the inbound-facing servers, but the advisory patches
  at `>= 0.4.16` with no unaffected range, so those were in scope too. The tree now
  resolves `h2 0.4.18`.

  CI's tripwire is replaced rather than deleted: it used to police the *exception*, and
  now asserts the *fix* — `h2 0.3.x` and `hyper 0.14` must stay out of the tree, so a
  future dependency bump cannot quietly bring the line back.

- **A log holding an event kind this build cannot read fails closed.** `EventKind`
  gains a `#[serde(other)]` `Unknown` variant, so such a log still loads and lists
  (`GET /executions/:id/events` shows the event as `unknown`). Nothing acts on it: the
  approval state of every node in that run is indeterminate, so no approval covers
  anything, no request is raised and no decision is accepted (409, "event log contains
  event kinds this build cannot read"), and the scheduler does not advance the run,
  recording `run_stalled` once. Downgrade note: an older build refuses to act on a log
  a newer build wrote rather than ignoring what it cannot read. Builds from before
  this release cannot load a log holding `approval_expired`, `approval_escalated`,
  `audit_seal_failed` or `run_stalled` at all, so do not roll back past this release on
  a store a newer build has written.

- **An agent's `allowed_tools` is enforced.** The Agent Card's
  `constraints.allowed_tools` (RFC-005) was stored and never checked, while the security
  guide said the runtime enforced it. A workflow or node now names the agent it acts for
  with `agent_ref` (the card's `uri`) in its IR, and the shared guard that both
  transports run (`POST /work-items/claim` and the in-process worker, and the
  completion gate) refuses any node whose tool is not on that agent's list. The refusal
  is a `PolicyViolation` with scope `agent` and a rule starting `agent allowed_tools`,
  and the node fails like any other policy block.
  - What is matched: an `mcp_tool`, `tool` or `finalizer` node's tool, an `a2a_task`
    skill, an `agent` node's agent, an `agent_tool` node's explicit agent, and a
    function node's handler, never its node id. For an ADK agent's tool dispatch, each
    call's name and the code its `tools` entry resolves to must both be on the list. A
    pattern with a path in it (`app.tools:*`, `bank.wires.send_wire`) is matched against
    the handler as written and in dotted form; a bare name pattern only against the
    function's own name, so `read_*` does not reach `read_utils:delete_everything`.
    `["search_web"]` allows the compiler's `search_web -> app.tools:search_web` and
    refuses a call named `search_web` whose code is a function with another name. A
    tool registered under a custom name needs its function listed too, but only while
    the run's `tools` map has an entry for it: whoever starts the run seeds that map,
    and a call with no entry is matched on its name alone. Nodes that choose their
    target at run time (`coordinator`, `agent_discovery`, an `auto` agent tool) are
    refused under a list. Model and condition nodes are not tool uses.
  - A `finalizer` node is now named by its `tool_ref`, for policy too: it runs that
    tool, and had no name, so neither `blocked_tools` nor `require_approval_for` could
    match it.
  - An absent or empty list restricts nothing. The card cannot tell "not set" from
    "set to nothing", and stored cards carry `[]` meaning "not set". To refuse every
    tool, use a policy `blocked_tools: ["*"]`.
  - It is an additional restriction: tenant, workflow and node policy still apply,
    and a policy that allows a tool does not override the list. A node acting for two
    agents (workflow and node `agent_ref`) must be on both lists.
  - Fails closed: a node acting for an agent that is not registered, or run by a
    worker with no agent registry, is refused; an unreadable registry holds the node
    without recording a denial. `WorkerPool::with_agents` hands the registry to every
    worker, and the server now does so for its embedded workers, which also turns on
    their autonomy limit checks for `agent` nodes.
  - `AutonomyConstraints` fields are all optional on input now, so a card can carry
    only `allowed_tools`. The in-memory agent registry refuses a second card at a URI
    already registered, as the SQLite registry already did, so a later card cannot
    shadow the one that restricts a node.
  - The card's own `blocked_tools` and `require_approval_for` are enforced at the same
    step, matched the same way (a call by its name or its resolved code; bare names
    against a function's own name). A card block refuses the node even if the tool is
    on the card's `allowed_tools`, and records a violation with scope `agent` and a rule
    starting `agent blocked_tools`. A card gate holds the node through the ordinary
    approval request (bound to the action digest, with the policy chain's deadline),
    including a node no policy gates. For an ADK dispatch, gated calls go through the
    per-call request a chain gate raises: it lists every gated call (card and chain) with
    its arguments and binds them, and a chain block on any call in the batch refuses it
    before anyone is asked. Both are additional to tenant, workflow and node policy. A
    node that picks its target at run time is treated as named by any non-empty card
    list: a card block list refuses it, a card gate list gates it.
  - The card's `allowed_delegations` is enforced at the same step. A delegation is an
    `agent` node (its `agent_ref`), an `agent_tool` with an explicit target (that URI)
    or an `a2a_task` (the URL its `remote_agent` maps to in the workflow's
    `remote_agents`, since the author writes both the name and the mapping; a name with
    no entry is refused); the target must match a pattern on a non-empty list, or the node is refused
    with a rule starting `agent allowed_delegations`. A coordinator, agent discovery or
    `auto` agent tool picks its target at run time and is refused under a list. An
    empty list restricts nothing. A subgraph runs a child workflow, not an agent, and
    is not checked.
  - Known limits: the agent's status is not consulted (a deactivated agent's nodes run
    under its list). Cards are global, not per tenant, and the first card registered at
    a URI wins, including one registered through `POST /agents/discover`; this engine
    accepts only the `default` tenant, so whoever can register agents is as trusted as
    whoever registers workflows. Attribution does not carry into a subgraph's child
    workflow. In the Python SDK, `Agent(agent_ref=...)` and YAML `agent_ref:` (workflow)
    / `acts_for:` (node) set it.
  - The card's limits are enforced too: see the next entry.

- **An agent's autonomy limits are enforced.** `max_iterations` and `max_tool_calls`
  were compared with counters nothing incremented, `time_budget_secs` was never read,
  the circuit breaker never tripped, and `token_budget` and `cost_budget_usd` were
  checked only for a `bounded_autonomous` card on an `agent` node in the in-process
  worker. Every limit is now checked at the shared guard, at every autonomy level, on
  the HTTP claim route and the in-process worker, for every node acting for the agent
  and for an `agent` node calling it.
  - The counts come from the run's event log, not from in-memory or snapshot counters:
    each admitted step is recorded as a new `agent_step_admitted` event (its agents and
    tool calls), and tokens, cost and failures are read from the step's `node_completed`
    / `node_failed`. They survive a restart and a continue-as-new rollover, and a node's
    `state_patch` cannot reset them. The step is recorded in a compare-and-set that
    re-checks the limits, so two claims cannot both take the last step.
  - An iteration is a step: a node acting for the agent that was let fire, retries
    included. A tool call is one per step whose node uses a tool, plus each call of an
    ADK dispatch batch; model steps count none. The time budget runs from the agent's
    first step in the run. The circuit breaker counts the agent's failed steps since its
    last completed one (new card field `max_consecutive_errors`, default 3) and applies
    even to a card with no constraints.
  - On a limit the node is refused and fails for good, recording
    `autonomy_limit_reached` or `circuit_breaker_tripped`. New card field
    `on_limit_exceeded: escalate_to_human` holds the node for an ordinary approval
    instead (same digest binding, the policy chain's deadline, the limit shown under
    `autonomy_limit`). Each approval of such a request releases one step: a retry of a failed step or a duplicate item asks again, and an approval given for another gate before the limit was reached does not count. `escalate_to_supervisor`
    is not implemented and a card that asks for it is refused.
  - `POST /work-items/:id/complete` accepts `cost_usd` (a negative or non-finite one is
    400), and records a result for a node acting for an agent only for an item the claim
    route admitted (409 otherwise). The Python worker forwards `input_tokens`,
    `output_tokens` and `cost_usd` from a node's output, and `JamjetClient.complete_work_item`
    takes them. No executor in this runtime computes a cost, so a cost budget counts
    only what workers report.
  - Behaviour changes to plan for: a card that never tripped can now refuse nodes,
    including through the default circuit breaker; an item claimed by an earlier build
    for a node acting for an agent cannot be completed over HTTP (its lease lapses and
    the node is claimed again); the worker no longer runs its own autonomy check, and
    `BudgetState`'s iteration, tool call and error counters are documented as unused.
    A build that predates this release reads `agent_step_admitted` as an unknown event
    and stops advancing the run, so do not roll back past it on a store it has written.
    See "Autonomy limits" in docs/guides/agent-model-guide.md.

- **The audit log can be signed with Ed25519, so a third party can verify it.** HMAC
  signing uses one shared key, so anyone who can verify the log can also forge it. With
  `JAMJET_AUDIT_SIGNING_MODE=ed25519` and a 32-byte seed in
  `JAMJET_AUDIT_ED25519_KEY_FILE` (or `JAMJET_AUDIT_ED25519_KEY`), every entry is signed
  with a key only the runtime holds, and the public key is published in
  `/.well-known/did.json` (`#audit-key`). `jamjet.runtime_audit` in the Python SDK and
  `AuditSigner::ed25519_verifier` in Rust verify a `GET /audit` export offline. The
  signature covers a JCS statement naming the entry hash, the key id and
  `jamjet.audit.entry/v1`. HMAC stays the default and is unchanged; a bad Ed25519 key
  leaves entries unsigned rather than falling back to HMAC, and the key is never logged
  or served. Prefer the key file: an inline key stays in the environment child
  processes inherit, and a key file others can read draws a warning. An entry verifies
  only under the key that signed it, so keep old public keys after a rotation. See
  docs/guides/security.md, "Signing the audit log".

- **`jamjet dev` checks the engine download.** The downloaded `jamjet-server` is
  checked against the release's `SHA256SUMS` file before it is used. A release with no
  `SHA256SUMS` is refused. `jamjet dev` also downloads the engine release that matches the installed SDK
  version (`python-sdk-v<version>`), and `JAMJET_SERVER_PATH` names a binary to use
  instead.

### Added

- **Start a run by key.** `POST /executions` takes `run_key` and `reuse` (`never` by
  default, or `failed_only`). The same key with the same workflow, version and input
  answers 200 with the same run; with anything else it is 409. `GET /executions?run_key=`
  finds it. Keys are per tenant, 1 to 200 bytes of `A-Z a-z 0-9 . _ : / @ + = -`. The
  Python client takes `run_key` and `reuse` on `start_execution`, and raises if the
  engine does not echo the key, because an older engine drops it and starts a second run.
  - Migration `0018_run_keys.sql` adds a table. An older build will not open a store after
    it, so do not roll back below this release once it has run.
  - `WorkflowStarted` gains an optional `run_key`. Old logs read as before.
  - `GET /executions?run_key=` takes no other filter. It answers
    `{"run_key": ..., "executions": [...]}`. In that row `execution_id` is the
    hyphenated id of the first run and `current_execution_id` is the `exec_` form of
    the segment running now.
- **`python_fn` nodes take `claim: by_execution`**, as `external_fn` nodes do. Only a
  worker that names the run can claim the step. `compile_agent_to_ir(...,
  claim_by_execution=True)` sets it on the tool-dispatch nodes. A `python_fn` node
  without `claim` keeps its definition hash, so approvals in flight stay valid. An older
  build refuses `claim` on `python_fn` at registration.
  - `claim` on any other kind is still refused at registration, and the message changed
    to name `external_fn` and `python_fn`.
  - `POST /work-items` now marks `python_fn` items from the node's kind.
  - The Python `jamjet worker` and `claim_work_item` do not claim by execution yet, so
    they never get these steps and the run waits with no error. The run's own worker has
    to call `POST /work-items/claim` with `execution_id`.

- **`examples/venue-booking-agent/`, the code-along series.** Nine steps that build one
  venue-booking agent, pinned to jamjet 0.13.0. Every step runs with no API key on the
  scripted model; `VENUE_MODEL` picks a real one. The prompts ask for the deposit
  outright and the instructions ask for short plain-text answers, so every step also
  behaves on a real model (checked on Claude Sonnet 5.5). `solutions/` holds the
  answers to the episode 1 and 2 challenges: a weather tool, and approval only for
  deposits over 300 (a second payment tool whose code refuses more).
- **A scripted model, for running an agent with no API key.** Set
  `model="scripted/<path to YAML>"` and each model call is answered from the file. Only
  the model is scripted: policy, approval, budget and durability are the real ones. A
  relative path resolves against the working directory of the process that reads it,
  which for a durable run is the sidecar that `jamjet dev` starts. See the Python README.

- **`jamjet executions`** lists runs, and `AgentResult.execution_id` gives the id of a
  durable run. Ids print as `exec_<hex>` in text output.

- **`jamjet approvals` with no id** lists the runs waiting for approval (it checks up to 1000 runs per status), each with a
  command you can paste to approve it.

- **`jamjet approve <id> -d approved --as <name>`** records who approved. A dev-mode
  engine records the name you give; with an API token the engine records the token's
  name.

- **`jamjet audit <id>`** prints a run's audit trail as text, or as JSON with `--json`:
  what the model asked for, what ran, what was blocked, and who approved.

- `jamjet dev --db PATH` creates the folder for the database.

- **Postgres store (preview).** Set `DATABASE_URL=postgres://...` and the engine keeps runs,
  events, the work queue, leases, tokens, agents and the audit log in one Postgres database,
  through one connection pool. Several engines can share the database: claims skip rows
  another engine holds, and leases and approval deadlines follow the database's clock. Run
  `jamjet-server migrate` before you start a new version. The server refuses a schema older
  or newer than it was built for. Cron is not supported on Postgres yet. SQLite stays the
  default and does not change. The server logs `Postgres store (preview)` once at start. See
  docs/guides/deployment.md, "Postgres (preview)".
  - `jamjet-server migrate` applies the pending migrations and exits 0. Two runs at once
    take turns: the second waits and then applies nothing. `jamjet-server migrate --check`
    changes nothing. Both exit 3 when the database is newer than this build and 4 when a
    migration is half done or differs from this build's; `--check` exits 2 when the schema
    is behind or empty. Any other failure exits 1. On SQLite, `migrate` migrates the file
    as the server does when it opens it, and `--check` is refused.
  - The server checks the schema at start and refuses one that is empty, behind, newer,
    half done or changed, naming what to do.
  - With `JAMJET_EMBED_CRON=1` the server stops at start on Postgres, since each engine
    would fire every schedule, and the message says to set `JAMJET_EMBED_CRON=0` or unset
    it. The Docker image sets `JAMJET_EMBED_CRON=1`, so pass `-e JAMJET_EMBED_CRON=0` with
    a Postgres URL. In dev mode the cron scheduler is skipped with a warning and `/cron`
    answers 400, as with `STORAGE_BACKEND=memory`.
  - `jamjet-server token create` and `token revoke` work against a migrated Postgres
    database with the same `DATABASE_URL`. A token is accepted by every engine on it.
  - One audit chain for every engine on the database. An append locks the chain's head
    row, so two engines never link two entries to one head. Entries are dated by the
    database's clock. Every engine and every `token` command must use the same audit
    signing settings.
  - An approval request, decision, expiry or escalation is appended with an outbox row in
    the same write. The engine still seals it right after. A row whose seal was lost (the
    engine stopped between the two, or the audit write failed) is sealed by a drain that
    each engine runs at start and every 2 seconds. After three failed seals of one event,
    the run's log records the gap (`AuditSealFailed`) while the drain keeps trying. Each
    event's gap is recorded once, whether the engine's own seal or a drain records it, and
    never not at all. A row that cannot be read, or whose seal keeps failing, does not hold
    up the rows behind it.
  - Agents are kept in the same database (`jamjet_agents::PgAgentRegistry`).
  - A write into a run locks the run's row first, claims use `FOR UPDATE SKIP LOCKED`,
    and leases and approval deadlines are decided on the database's clock.
  - `jamjet_state::postgres::migrate` creates or updates the schema. `PgBackend::connect`
    runs no migration and refuses a schema that is empty, behind, ahead, half applied or
    changed. `PgBackend::for_tenant` gives one tenant's view, on the same pool. Each
    statement a tenant's view sends filters by its tenant, including the ones that already
    run under that tenant's run lock: the sequence and log reads, the terminal status
    update, the scheduler pass's checks, the state patch and the snapshot upsert. Token
    validation is the one exception: it finds the tenant from the token, as on SQLite.
  - Settings, read by `PgSettings::from_env`, which refuses one that is set but not
    valid: `JAMJET_PG_POOL_SIZE` (10, at least 2), `JAMJET_PG_ACQUIRE_TIMEOUT_MS` (5000),
    `JAMJET_PG_STATEMENT_TIMEOUT_MS` (30000), `JAMJET_PG_LOCK_TIMEOUT_MS` (10000),
    `JAMJET_PG_IDLE_IN_TX_TIMEOUT_MS` (60000).
  - A deadlock, a lock timeout or a connection lost before the commit is retried from the
    start of the transaction. An error from the commit itself is never retried: its
    outcome is unknown, and the call answers `Unavailable`. So is a pool with no connection
    free within the acquire timeout.
  - Where it differs from SQLite:
    - Events, snapshots, tool effects, approval rows and projector checkpoints that the
      unscoped store writes into a run carry the run's tenant. SQLite's unscoped store
      writes `default`.
    - A lapsed lease is not renewed. Its holder gets it back only by re-attach, after a
      reclaim and before anyone else claims it.
    - A park keeps the caller's retry time while the engine's clock and the database's
      agree within a second. Otherwise the delay is applied to the database's clock.
    - Claims take items in the order they were queued, by the database's clock. SQLite
      orders by the item's `created_at`.
    - Enqueueing an item for a run that does not exist, or finalizing a rollover of one,
      is `NotFound`.
    - Text cannot hold a NUL. A node id, queue, worker id, error text, key or name with one
      is refused with `Database("text contains a NUL character")`, and nothing is written.
      JSON is stored as text, so a `\u0000` inside a run's input or state reads back as
      written. A `GET /audit` filter with a NUL matches nothing, as on SQLite.
    - A pending-approvals cursor whose time or run id does not parse is a `Database` error.
    - Node ids sort bytewise, whatever the database's collation.
    - A token's `created_at` is the database's time. Stored times keep microseconds.
  - The Postgres tests run when `JAMJET_TEST_POSTGRES_URL` names a server
    (`runtime/scripts/pg-test.sh up` starts one in Docker) and skip otherwise.
    `JAMJET_REQUIRE_POSTGRES_TESTS=1` makes a missing URL a failure, as in CI. The tenant
    check, `pg_scope`, runs the conformance suite once more on a tenant's view. On Postgres
    the log order case runs eight writers of 250 appends each, not 2,000: each conditional
    append reads the whole log, so its cost grows with the square of the count.

### Fixed

- **A durable agent keeps its tool results.** After a tool ran, the next model call
  could be made without the result. The engine now keeps it.

- **Plain `def` tools work with `@tool`.**

- **LiteLLM's debug banner is silent.** It no longer prints on every model call. Set
  `JAMJET_LITELLM_DEBUG=1` to see it.

- **`run_durable` waits through an engine restart.** If the engine stops while a run is
  waiting, the call prints `jamjet: lost the engine at <url>; waiting for it to come back
  (execution <id>)`, then `jamjet: the engine is back; resuming the wait`. A worker that
  is killed in the middle of a tool still fails the run. If the engine does not come
  back within `timeout_seconds`, `run_durable` raises `TimeoutError` (with the connection
  error as its cause) instead of `httpx.ConnectError`.

- Pass completed step results to subsequent steps of the local
  `plan-and-execute` strategy so dependent steps can use earlier outputs.

- Allow scoped local `DurableAgent` runs without the optional Engram package
  when memory is absent, disabled, or configured with the `none` backend.

- Reject malformed LLM judge ratings instead of coercing them or accepting scores
  outside the documented 1–5 scale.

- Fail trajectory evaluations when their event log cannot be fetched, instead of
  silently passing them based on output scorers alone. Output-only evaluations
  retain best-effort event collection.

- Preserve dataset trajectory assertions when running experiment grids, so each
  condition and seed is scored against the expected tool usage.

- Preserve registry agents' reasoning modes during coordinator discovery so
  matching `preferred_reasoning_modes` contributes to capability scores.

- Generate JSON Schema objects for typed `@tool` parameters instead of bare
  type-name strings, including when compiling tools into an agent specification.

- **Python SDK: `@tool` parameters that are not plain scalars get a real schema.**
  `list[str]`, `dict[str, float]`, `Optional[...]`, `Literal[...]` and Pydantic
  model parameters were all offered to the model as `{"type": "object"}`, so a
  model was told to send an object where the tool takes a list. Pydantic now
  describes them, with model definitions under `$defs` at the root of the
  schema. A parameter with no annotation is `{}` (any value) instead of
  `object`. Plain `str`, `int`, `float`, `bool` and `dict` parameters are
  unchanged.

- **Runtime: an unmatched API request is a JSON 404, not the web UI.** The SPA
  fallback answered every unmatched path, for every method, with `200 text/html`
  (`index.html`). A client on a wrong path saw a success, failed to parse the body,
  and the integrations above it logged a warning and carried on with no durability
  and no audit. Any non-GET request, and any path under `/api/`, now gets
  `404 {"error": "not found", "hint": "..."}`, with a hint naming the real routes.
  A GET or HEAD page load still serves `index.html`, and no route was added.
- **Web companion: fetch the runtime's real routes and read their real shapes.** It
  requested `/api/executions`, which the runtime has never served, so every fetch got
  HTML and the list read "No executions". It now uses the bare paths, and its types
  match what the runtime sends: executions carry `execution_id` (not `id`), the event
  routes answer `{"events": [...]}`, and the coordinator and agent-tool event fields
  follow `runtime/state/src/event.rs`. A response of the wrong shape becomes a query
  error, and each pane has an error boundary, so a render error shows a message in
  that pane instead of a blank page. In auth mode the companion still sends no token
  and shows the 401.
- **Java SDK (`jamjet-sdk` 0.5.1): `JamjetClient` now drives the runtime.** Every call
  went to `/api/v1/...`, which the runtime has never served, so only `health()`
  worked. All calls now use the runtime's routes, and several request shapes were
  wrong beyond the prefix:
  - `createWorkflow` sends `{"ir": ...}` instead of the raw IR.
  - `startExecution` posts `{workflow_id, workflow_version?, input}` to
    `/executions`, not to `/workflows/{id}/execute`. A new overload takes the
    workflow version.
  - `sendExternalEvent` posts to `/executions/{id}/external-event`, not `/events`.
  - `listWorkflows()` is deprecated and throws `UnsupportedOperationException`
    without calling the runtime, which has no route for it.
  - New `getApprovals(executionId)` reads `GET /executions/{id}/approvals`, and a new
    `approve(executionId, decision, nodeId, actionDigest, comment)` overload sends the
    reviewed action's digest.
  - IDs are percent-encoded as path segments, and an HTML reply is reported as a
    wrong base URL or path instead of a JSON parse failure.
  - A failed call's exception message carries the runtime's reason (its `error`
    field, or the raw body text, capped at 500 characters), so `jamjet` CLI errors
    read `JamJet API error 404 on /executions: workflow research v1.0.0` instead of
    stopping at the status. The full body is still on `JamjetApiException.body()`.
  - The `User-Agent` is `jamjet-java-sdk/<version>` again, with the version Maven
    stamped into the build, and `jamjet -V` prints that version too (it said `0.1.0`).

  `jamjet-cli` picks these up, so `jamjet executions` and `jamjet agents` now reach
  the runtime, and `jamjet run` starts an execution of a registered workflow. `run`
  gains `--workflow-version`: without it the runtime runs version `1.0.0`, but the
  Java `Workflow` builder defaults to `0.1.0`, so a builder workflow needs
  `--workflow-version 0.1.0` (or `startExecution(id, ir.version(), input)` in code).
  A started Java workflow does not execute its steps on the runtime: they are queued
  for a `python_tool` worker, and there is no Java worker. A new CI job runs the
  client against a runtime built from the same commit.
- **A run's start node is scheduled once.** Starting a run was four writes (the
  execution row, `WorkflowStarted`, the start node's `NodeScheduled`, its work item),
  and a scheduler tick landing between the first and third saw a live run with its
  start node unscheduled and scheduled it again, so the start node ran twice under
  load. The four are now one write, `StateBackend::start_execution_atomic`, on every
  backend (a new trait method: a custom backend must implement it). A run whose start
  node does not exist is now refused before anything is written.
- **A node is dispatched once.** The scheduler wrote a node's `NodeScheduled` event and
  its work item as two writes. Two schedulers on one database could both dispatch the
  node, and a crash between the writes left it scheduled with no work item, so the run
  waited for ever. Skips, rejections and the run's end went the same way. A scheduler
  pass is one write now: `StateBackend::commit_scheduler_pass` refuses it when the
  run's log has moved on, when a node it dispatches already has a pending or claimed
  item, or when the run is finished, and the scheduler folds the log again.
- **Lease reclaims and worker failures record their events in the same write.** A crash
  after a dead-letter left the node scheduled and the run stuck. The scheduler's sweep
  and the fail route each settle the item and write its events in one transaction
  (`reclaim_expired_leases_recorded`, `fail_work_item_fenced_recorded`).
- **`patch_append_array` on SQLite keeps every value.** It read the run's state and
  wrote it back in two statements, so two appends at once could each write back only
  their own value, and one was lost. The read and the write are one transaction now.
- **Approval read-model rows only move forward.** A late projector batch could put a
  decided approval back to pending, and move the projector's checkpoint back. A row or a
  checkpoint is now kept when the stored one is newer, on every store.
- **The projector reads every running run.** It paged through running runs by offset, so
  each run that finished behind the walk made it skip one. It walks them by id now.
- **A tenant-scoped SQLite store no longer writes into another tenant's run.** A scoped
  `append_event` could append to a run of another tenant. It now answers `NotFound`, as
  for a run that does not exist. Commits, snapshots, queued items, approval projections
  and run starts that name such a run are refused the same way.

### Changed

- `StateBackend` has three new methods, `commit_scheduler_pass`,
  `reclaim_expired_leases_recorded` and `fail_work_item_fenced_recorded`. Each has a
  default that keeps the old two-step behaviour, so a backend outside this repository
  still compiles and behaves as before. A backend that runs with more than one engine
  must override them. New public items: `SchedulerPass`, `PassCommit`, the
  `jamjet_state::lease_events` module and `Scheduler::stale_passes`.
- `POST /work-items` answers 409 for a node that already has a pending or claimed item,
  and for a run that has finished.
- A failure report that races a cancel answers 409 and records nothing.
- The scheduler's sweep records nothing for an item of a finished run. It settles the
  item as failed. A lease renewed after the sweep read it is no longer taken.
- Work items and scheduler events on SQLite carry the run's tenant. Unscoped SQLite
  used to stamp `default` on events written by the scheduler's pass and by the sweep,
  and on dead-letter rows.
- `StateBackendError` has a new variant, `Unavailable(String)`: the store cannot answer
  now, and the call may be tried again. A downstream exhaustive `match` on the enum stops
  compiling. The API answers it with 503 and `Retry-After: 1`.
- `StateBackend::store_now()` is the store's clock. Its default is the process clock, which
  SQLite and memory keep; Postgres answers the database's time. Approval deadlines are
  stamped and checked with it: the scheduler's deadline sweep, the approve route's
  deadline check, and the guards that stamp a request's deadline. The guard's check that
  a lease is still held before it admits a step, and an agent's time budget, read it too.
  So with several engines on one Postgres database, a deadline or a lease does not depend
  on which engine's clock reads it.
- `StateBackend::finalize_rollover_fenced` settles only a claimed item of the run it
  names, on every store. A fence of 0 used to settle a pending item, and a run could
  settle another run's item.
- `StateBackend::apply_approval_projection`, `apply_approval_projection_batch` and
  `set_projector_checkpoint` are forward only: a caller can no longer move a checkpoint
  back. Writing the same sequence again still writes.
- When the store cannot be reached, the token check on every authenticated route, the
  approve route and `GET /audit` answer 503 with `Retry-After: 1`. They answered 500.
- `waiting_for` in `GET /executions/:id`, `GET /executions?waiting_for=` and the approve
  answer is read on the store's clock, as approval deadlines are.
- The audit enricher reads the chain's head inside the append now, so a head it cannot
  read is reported as "audit log write failed: ..." (it was "audit log head unreadable:
  ..."). A store clock it cannot read is "audit clock unreadable: ...".
- New public API, for the audit log on Postgres: `AuditBackend::append_sealed` and
  `AuditBackend::now`, both with defaults that keep the old behaviour; `SealOntoHead`;
  `jamjet_audit::PgAuditBackend`; the `jamjet_audit::outbox` module (`drain`); and
  `jamjet_state::approvals::SEALED_EVENT_KINDS` and `try_record_seal_gap`.
- `AuditError` has a new variant, `Unavailable(String)`. A downstream exhaustive `match`
  on it stops compiling. The Postgres audit log answers it on every path (append, head,
  `now`, query, count) when no connection is free or the connection is lost before the
  commit; an error from the commit itself is a `Database` error, "commit outcome unknown".
  `AuditError` also converts from `StateBackendError`, as a `Database` error.
- `jamjet_api::approvals::SubmitError` has a new variant, `Unavailable(String)`, answered
  with 503. A downstream exhaustive `match` on it stops compiling.
- `jamjet_state::postgres::migrate` returns `MigrateError` (`Refused` with the schema's
  state, or `Failed`) instead of a `String`. New: `migrate_with`, `schema_state_at`,
  `MIGRATE_LOCK`, `SchemaState::can_migrate`, `OutboxRow`, and `statement_error`, now
  public. `migrate` runs sqlx's migrator through `run_direct`, a hidden sqlx API checked at
  sqlx 0.9.1; a sqlx upgrade must check it again.
- Test builds only: `jamjet-server` arms `JAMJET_TEST_CRASH_AT` at start, and there are new
  fault points `dispatch.after_commit`, `audit.seal.before_commit` and
  `decision.after_append_before_seal` (on the REST approve route and the MCP approve tool
  alike). A release build has no test hooks, and CI fails the build if
  `jamjet-server` names `JAMJET_TEST_CRASH_AT`.

---

## 0.5.0 - 2026-08-22

Durability and enforcement hardening across the engine seam. Everything below is
about the boundary where an external worker meets the engine — the path that
carries every ADK tool call, since `python_tool` and `java_tool` nodes run with
no in-process worker.

### Fixed

- **A worker-reported tool failure no longer strands its workflow.** `POST /work-items/:id/fail`
  wrote a status no sweep selects and emitted nothing, so the scheduler kept the node
  scheduled and the execution never reached a terminal state. It is now fenced and
  emits `NodeFailed` / `RetryScheduled` with real retry semantics.
- **`/work-items/:id/complete` settles and emits in one transaction.** It was four
  disjoint operations; a crash between the settle and the append wedged the execution
  permanently.
- **A forged zero lease fence can no longer complete an unclaimed item.** `commit_turn`
  had no `status = 'claimed'` guard and pending rows carry `lease_fence = 0`.
- **Duplicate completions closed on the external HTTP path**, which was unfenced while
  the in-process path was not.
- **Approval-hold settles are fenced**, and a zombie `NodeStarted` from a worker whose
  lease was stolen no longer wedges a run forever.
- **Claim-side lease expiry consumes an attempt** and the reclaim writes are guarded, so
  an item cannot retry indefinitely without counting.
- **Fail closed when a tenant record is unreadable** rather than resolving to allow.
- **A provider-only allowlist entry matches on the durable path**, so `["anthropic"]`
  means the same thing in-process and durable.
- **NaN cost no longer slips past a budget ceiling.**

### Added

- **Reserve-before-fire.** An idempotency key is reserved before its effect fires, with
  a lease-like TTL; a worker that loses the race retries once, then polls for the
  winner's result.
- **Idempotency keys for the external tool tier.** The claim derives and hands out the
  key, the worker echoes it on completion, and the effect is recorded against it — so
  the replay guard covers both transports rather than the in-process one only. Both
  paths derive the key through one shared function.
- **`java_tool` queue and `JavaFn` node**, enabling durable Java tool execution.

### Changed

- Workspace crates move to 0.5.0 together; sibling dependencies are pinned exactly.

---

## 0.10.2 - 2026-06-12

### Fixed

- `jamjet dev`: server binary cache is now keyed by SDK version (`~/.jamjet/bin/<version>/jamjet-server`) so upgrading via `pip install -U jamjet` always fetches the matching runtime binary. Previously a cached binary was reused indefinitely regardless of SDK version.
- `jamjet approvals` table: title uses `-` instead of an em dash; missing comment cells render as empty instead of an em dash character.

---

## 0.10.0 - 2026-06-12

### SDK

- `jamjet approvals EXECUTION_ID` - table of pending (node_id, tool_name, approver) and decided (node_id, status, user_id, comment) entries; friendly empty-state message when nothing is on record.
- `jamjet approve EXECUTION_ID --decision approved|rejected` - posts to the runtime approve endpoint, prints resolved node_id on success; `--node-id` and `--comment` are optional. Validated decision values give a clean parameter error instead of a traceback. HTTP 4xx from the server prints the `error` field and exits 1 without a traceback.
- `client.list_approvals(execution_id)` - GETs `/executions/{id}/approvals`, returns `{"pending": [...], "decided": [...]}`.
- `client.approve()` gains an optional `node_id` parameter; the runtime infers the node when exactly one approval is pending.
- `jamjet --version` reads the installed package version via `importlib.metadata` instead of the hardcoded string.

---

## Runtime 0.4.0 - 2026-06-12

### Added
- Approval/HITL loop end-to-end: nodes gated by `require_approval_for` policy park durably; `POST /executions/:id/approve` resumes or fails them through the normal scheduler path; rejected approvals fail closed with decider and comment recorded in the event log.
- `GET /executions/:id/approvals` returns `{"pending": [...], "decided": [...]}` with node_id, tool_name, approver, context, and sequence for each entry.
- `jamjet_approve` MCP tool routes through the same approve path.
- Validated approve API contract: 409 when nothing is pending or already decided or the execution is terminal; 400 when the node is ambiguous (multiple pending without a node_id); response includes the resolved node_id.
- OTel GenAI semantic conventions emitted on model-node spans (model, system, input/output tokens, finish reason).
- SQLite `BEGIN IMMEDIATE` on read-then-write transactions to prevent SQLITE_BUSY under concurrent worker load.

---

## 0.8.3 — 2026-05-11

### Added
- `jamjet.integrations.openai_guardrail` — JamJet policy as an OpenAI Agents SDK tool guardrail. Same `policy.yaml`, same v1 audit JSONL as `@jamjet/claude-code-hook` / `@jamjet/mcp-shim` / `@jamjet/openai-guardrail` (TS).
- New exceptions: `JamjetPolicyBlocked`, `JamjetApprovalRequired`.

### Notes
- Approval flow surfaces as `JamjetApprovalRequired` exception in v0.1. Full approval flow with `jamjet approve <run-id>` integrates with the OpenAI Agents SDK approval API in v0.2.

---

## 0.8.2 — 2026-05-11

### Added
- `jamjet demo` audit events now emit the v1 portable schema: `adapter: "python-sdk"`, `host: "python"`, `schema_version: 1`, `policy_version: "1"`, `rule_kind`. Plus `args`, `server`, and the `ts` field (replaces `timestamp`).
- Audit events from `jamjet` now share the same JSONL shape as `@jamjet/claude-code-hook`, `@jamjet/mcp-shim`, and `@jamjet/cloud` — `cat ~/.jamjet/audit/<YYYY-MM-DD>/*.jsonl` gives a unified view across every JamJet adapter.

### Changed
- Internal `DemoAuditEvent.timestamp` field renamed to `ts`. The `timestamp` key is preserved on serialized output as an alias for backward compatibility with anything reading jamjet 0.8.1 audit JSON.

### Notes
- Foundation for Phase 2's "one policy, one audit trail" claim. Other JamJet adapters (claude-code-hook, mcp-shim, openai-guardrail) live in [`jamjet-labs/jamjet-policy`](https://github.com/jamjet-labs/jamjet-policy).

---

## [0.8.1] — 2026-05-11

### Added
- `jamjet demo` CLI: 4 zero-setup safety demos — `unsafe-tool-call`, `approval`, `budget-cap`, `mcp-tool-policy`.
  All demos run with no API key, no Docker, no cloud. Mock agent named `DeterministicDemoAgent`. Every output ends with "The model is mocked. The enforcement path is real."
- `--json` flag on every demo emits a machine-readable audit event.
- Audit events written to `.jamjet-demo/runs/<run-id>.json` for inspection.
- Examples 01–04 in `examples/` mirror the demo CLI commands.

### Changed
- PyPI description rewritten from "agent-native runtime and framework" to "safety layer for AI agents".
- README hero rewritten to lead with the 60-second safety demo.

### Notes
- This release is SDK-based. **JamJet Gateway** — an MCP proxy applying the same policy to MCP traffic from Claude Desktop, Cursor, and other MCP clients — is the next major milestone. See [jamjet.dev/gateway](https://jamjet.dev/gateway).

---

## [0.1.0] — 2026-03-08

First public release. JamJet is a performance-first, agent-native runtime for AI agents — built in Rust, authored in Python.

### Runtime Core (Rust)

- **Durable graph execution** — event-sourced state machine; crash the process and execution resumes exactly where it stopped
- **IR (Intermediate Representation)** — typed graph compiled from YAML or Python; both authoring surfaces compile to the same IR
- **Rust async scheduler** — Tokio-based worker pool with distributed lease semantics; prevents double-execution across multiple runtime instances
- **7 node types**: `model`, `tool`, `http`, `branch`, `parallel`, `wait`, `eval`
- **State machine** — typed state schema (JSON Schema), per-node state patches, full event log
- **PostgreSQL + SQLite** — production-grade durable storage with automatic schema migration; SQLite for local dev (zero config)
- **Event sourcing + snapshots** — every state transition recorded; periodic snapshots for fast recovery
- **REST API** — submit executions, poll status, resume waiting nodes, inspect full event timeline
- **OpenTelemetry** — spans for every node execution, GenAI semantic conventions for model calls, Prometheus metrics

### Protocol Layer

- **MCP client** — connect to any MCP server over `stdio` or `http+sse`; tool discovery, typed invocation, auto-retry
- **MCP server** — expose your agent's tools and resources to external MCP clients
- **A2A client** — discover external agents via Agent Cards, delegate tasks, stream SSE progress
- **A2A server** — publish an Agent Card at `.well-known/agent.json`, accept tasks from any A2A-compatible agent, stream events

### Agent System

- **Agent Cards** — machine-readable identity for every agent (id, name, capabilities, input/output schema, endpoint)
- **Agent registry** — local registry for managing and discovering agents
- **Autonomy modes** — `guided`, `supervised`, `autonomous` with configurable cost and iteration limits

### Eval Harness

- **`eval` node type** — inline quality scoring in any workflow; LLM-judge, assertions, latency, cost scorers
- **`on_fail: retry_with_feedback`** — scorer feedback auto-injected into the next model call
- **Python eval runner** — `EvalDataset`, `EvalRunner`, `BaseScorer` for custom scorers
- **`jamjet eval run`** — CLI command for batch eval; JSONL dataset support, rich table output, `--fail-below` for CI gates

### Python SDK

- **Decorator API** — `@workflow`, `@node` for building workflows as Python classes
- **Builder API** — `WorkflowBuilder`, `ModelNode`, `ToolNode`, `BranchNode`, `ParallelNode`, `EvalNode`
- **`JamJetClient`** — async client for submitting, polling, inspecting, and streaming executions
- **Full type stubs** — compatible with mypy strict mode and Pyright

### CLI

- `jamjet init [name]` — scaffold new project or add JamJet to existing project (like `git init`)
- `jamjet dev` — start local runtime with SQLite; zero config
- `jamjet validate <workflow>` — compile and validate a workflow file without running it
- `jamjet run <workflow> --input <json>` — submit and wait for completion
- `jamjet run ... --stream` — stream execution events as they happen
- `jamjet inspect <exec-id>` — full execution state, event timeline, token usage, cost
- `jamjet ls` — list recent executions with status and duration
- `jamjet resume <exec-id>` — resume a waiting or failed execution
- `jamjet cancel <exec-id>` — cancel a running execution
- `jamjet tools list / call` — inspect and test MCP tool servers
- `jamjet agents inspect` — inspect A2A agent cards
- `jamjet eval run` — run a batch eval dataset

### Packaging

- Python wheel bundles the `jamjet-server` Rust binary (maturin) — `pip install jamjet` gives you everything
- Platform wheels: macOS arm64, macOS x86_64, Linux x86_64, Linux aarch64, Windows x86_64
- Published to PyPI via GitHub Actions on version tags

### Developer Experience

- 8 ready-to-run examples in [jamjet-labs/examples](https://github.com/jamjet-labs/examples)
- Full documentation at [jamjet.dev/docs](https://jamjet.dev/docs/quickstart)
- `justfile` for common dev tasks (`just test`, `just lint`, `just build`)

---

## [0.2.0] — Planned

- Go SDK
- TypeScript SDK
- Hosted runtime plane (zero-ops deployment)
- Enhanced policy engine with multi-tenant isolation
- NATS/Kafka queue backend for high-throughput workloads

---

[Unreleased]: https://github.com/jamjet-labs/jamjet/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/jamjet-labs/jamjet/releases/tag/v0.1.0
