use crate::dispatch_guard::DispatchGuardOutcome;
use crate::executor::{ExecutionResult, ExecutorError, NodeExecutor};
use crate::heartbeat::spawn_heartbeat;
use crate::node_guard;
use chrono::Utc;

/// Cap a provider-supplied Retry-After so an untrusted/huge value can't overflow
/// the timestamp math or push the backoff into the past. One hour is plenty.
const MAX_RETRY_AFTER_SECS: u64 = 3_600;

use jamjet_agents::AgentRegistry;
use jamjet_core::workflow::ExecutionId;
use jamjet_ir::workflow::{NodeDef, WorkflowIr};
use jamjet_policy::engine::node_kind_tag;
use jamjet_state::artifact_threshold;
use jamjet_state::backend::{StateBackend, StateBackendError, WorkItem, WorkItemId};
use jamjet_state::budget::BudgetState;
use jamjet_state::event::EventKind;
use jamjet_state::spill_bytes;
use jamjet_telemetry::{gen_ai_attrs, metrics, record_gen_ai_usage};
use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;
use tracing::{info, instrument, warn, Instrument};

/// A JamJet worker process.
///
/// Workers pull work items from the queue, execute them, and report results.
pub struct Worker {
    pub worker_id: String,
    backend: Arc<dyn StateBackend>,
    /// Optional agent registry — required for autonomy enforcement.
    agents: Option<Arc<dyn AgentRegistry>>,
    queue_types: Vec<String>,
    poll_interval: Duration,
    executors: HashMap<String, Arc<dyn NodeExecutor>>,
    /// Seals the approval requests this worker raises into the audit chain.
    sealer: Option<Arc<dyn jamjet_state::approvals::ApprovalSealer>>,
    /// Items this worker took to the end without panicking, whatever their
    /// outcome. The pool reads it to tell a panic that every item hits from
    /// one bad item.
    finished: std::sync::atomic::AtomicU64,
}

/// What [`Worker::await_or_claim_effect`] found for an idempotency key.
enum EffectClaim {
    /// The reservation is this attempt's: fire.
    Ours,
    /// Another attempt recorded its result: replay it.
    Recorded(serde_json::Value),
    /// Another attempt holds the reservation until this time (RFC 3339) and
    /// no result appeared.
    HeldUntil(String),
}

/// Rebuild an [`ExecutionResult`] from a recorded `tool_effects` row.
///
/// Shared by BOTH replay paths — the one that finds a committed result up front,
/// and the one that waited for another worker to produce it. They must
/// reconstruct identically, or "replayed" would mean something different
/// depending on which path got there.
fn replayed_result(rec: &serde_json::Value) -> ExecutionResult {
    ExecutionResult {
        output: rec
            .get("output")
            .cloned()
            .unwrap_or_else(|| serde_json::json!({})),
        state_patch: rec
            .get("state_patch")
            .cloned()
            .unwrap_or_else(|| serde_json::json!({})),
        duration_ms: rec.get("duration_ms").and_then(|v| v.as_u64()).unwrap_or(0),
        gen_ai_system: rec
            .get("gen_ai_system")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        gen_ai_model: rec
            .get("gen_ai_model")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        input_tokens: rec.get("input_tokens").and_then(|v| v.as_u64()),
        output_tokens: rec.get("output_tokens").and_then(|v| v.as_u64()),
        finish_reason: rec
            .get("finish_reason")
            .and_then(|v| v.as_str())
            .map(str::to_string),
        // A record from before costs were recorded has none: `None`, which a
        // dollar cap reads as unpriced, never as free.
        cost_usd: rec.get("cost_usd").and_then(|v| v.as_f64()),
    }
}

impl Worker {
    pub fn new(
        worker_id: String,
        backend: Arc<dyn StateBackend>,
        queue_types: Vec<String>,
    ) -> Self {
        Self {
            worker_id,
            backend,
            agents: None,
            queue_types,
            poll_interval: Duration::from_millis(500),
            executors: HashMap::new(),
            sealer: None,
            finished: std::sync::atomic::AtomicU64::new(0),
        }
    }

    /// Seal the approval requests this worker raises into the signed audit
    /// chain (the server passes its `AuditEnricher`).
    pub fn with_sealer(mut self, sealer: Arc<dyn jamjet_state::approvals::ApprovalSealer>) -> Self {
        self.sealer = Some(sealer);
        self
    }

    /// Attach an agent registry for autonomy enforcement.
    pub fn with_agents(mut self, agents: Arc<dyn AgentRegistry>) -> Self {
        self.agents = Some(agents);
        self
    }

    pub fn register_executor(
        mut self,
        kind: impl Into<String>,
        executor: Arc<dyn NodeExecutor>,
    ) -> Self {
        self.executors.insert(kind.into(), executor);
        self
    }

    pub async fn run(&self) {
        // A sender that is never used: the worker runs until aborted.
        let (_never, stop) = tokio::sync::watch::channel(false);
        self.run_until(stop).await
    }

    /// [`run`](Self::run) until `stop` turns true. The item in hand is
    /// finished first: the check sits between items, so a shutdown never
    /// abandons a node mid-execution, and no new item is claimed after it.
    pub async fn run_until(&self, mut stop: tokio::sync::watch::Receiver<bool>) {
        info!(
            worker_id = %self.worker_id,
            queues = ?self.queue_types,
            "Worker started"
        );
        while !*stop.borrow() {
            let idle = match self.poll_and_execute().await {
                Ok(true) => false,
                Ok(false) => true,
                Err(e) => {
                    warn!(worker_id = %self.worker_id, "Worker error: {e}");
                    true
                }
            };
            if idle {
                tokio::select! {
                    _ = tokio::time::sleep(self.poll_interval) => {}
                    // A dropped sender (`run`, `spawn`) disables this arm.
                    Ok(()) = stop.changed() => {}
                }
            }
        }
        info!(worker_id = %self.worker_id, "Worker stopped");
    }

    /// One iteration of [`run`](Self::run): claim one item and execute it.
    /// `Ok(false)` when there was nothing to claim.
    #[instrument(skip(self), fields(worker_id = %self.worker_id))]
    pub async fn poll_and_execute(&self) -> Result<bool, Box<dyn std::error::Error + Send + Sync>> {
        let queue_refs: Vec<&str> = self.queue_types.iter().map(|s| s.as_str()).collect();
        let item = self
            .backend
            .claim_work_item(&self.worker_id, &queue_refs)
            .await?;
        let Some(item) = item else { return Ok(false) };
        info!(
            worker_id = %self.worker_id,
            execution_id = %item.execution_id,
            node_id = %item.node_id,
            attempt = item.attempt,
            "Claimed work item"
        );
        let done = self.execute_item(item).await;
        self.finished
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        done?;
        Ok(true)
    }

    /// Items this worker took to the end without panicking.
    pub fn items_finished(&self) -> u64 {
        self.finished.load(std::sync::atomic::Ordering::SeqCst)
    }

    async fn execute_item(
        &self,
        item: WorkItem,
    ) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
        let node_span = tracing::info_span!(
            "jamjet.node",
            "jamjet.execution.id" = %item.execution_id,
            "jamjet.node.id" = %item.node_id,
            "jamjet.attempt" = item.attempt,
            "jamjet.worker.id" = %self.worker_id,
            "jamjet.workflow.id" = tracing::field::Empty,
            "jamjet.workflow.version" = tracing::field::Empty,
            "jamjet.node.kind" = tracing::field::Empty,
            "gen_ai.system" = tracing::field::Empty,
            "gen_ai.request.model" = tracing::field::Empty,
            "gen_ai.response.model" = tracing::field::Empty,
            "gen_ai.operation.name" = tracing::field::Empty,
            "gen_ai.usage.input_tokens" = tracing::field::Empty,
            "gen_ai.usage.output_tokens" = tracing::field::Empty,
            "gen_ai.response.finish_reasons" = tracing::field::Empty,
        );
        // The span goes on the future, which enters it at each poll and leaves
        // it before the poll returns. A guard held across an `.await` is
        // entered on the thread that took the first poll and left on whichever
        // thread takes the last, so the first thread's stack keeps a span that
        // has closed, and the registry panics the next time that thread asks
        // for the current span.
        self.execute_item_in(item, node_span.clone())
            .instrument(node_span)
            .await
    }

    /// The body of [`execute_item`](Self::execute_item), run inside `node_span`.
    async fn execute_item_in(
        &self,
        item: WorkItem,
        node_span: tracing::Span,
    ) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
        let start = std::time::Instant::now();
        let execution_id = item.execution_id.clone();
        let node_id = item.node_id.clone();
        let tenant_id = item.tenant_id.clone();
        let attempt = item.attempt;
        let max_attempts = item.max_attempts;
        let item_id = item.id;
        let lease_fence = item.lease_fence;

        // AUTHORITY. The workflow this item runs under, and so the policy and
        // the node definition, come from its EXECUTION record, never from the
        // payload, as on the claim route (`gate_claimed_item`). `POST
        // /work-items` copies a caller's payload verbatim, so a payload naming
        // another workflow, where the same node id is a `condition`, could
        // otherwise run a `human_approval` node's item with no gate. A payload
        // that disagrees with its execution is not the engine's: the node
        // fails, before the item runs anything.
        let (workflow_id, workflow_version) = match self
            .backend
            .get_execution(&execution_id)
            .await?
        {
            Some(exec) => (exec.workflow_id, exec.workflow_version),
            None => {
                warn!(execution_id = %execution_id, node_id = %node_id, "execution not found; settling the item");
                self.backend
                    .fail_work_item(item_id, "execution not found")
                    .await?;
                return Ok(());
            }
        };
        let payload_disagrees = |key: &str, authoritative: &str| {
            item.payload
                .get(key)
                .and_then(|v| v.as_str())
                .is_some_and(|claimed| claimed != authoritative)
        };
        if payload_disagrees("workflow_id", &workflow_id)
            || payload_disagrees("workflow_version", &workflow_version)
        {
            let reason = format!(
                "work item payload coordinates disagree with execution {workflow_id} \
                 v{workflow_version}"
            );
            warn!(execution_id = %execution_id, node_id = %node_id, %reason, "failing a work item that is not the engine's");
            // Fail the node visibly, in one fenced commit, rather than settle
            // the item quietly: a hand-enqueued item came with its own
            // `NodeScheduled`, and a quiet settle left the scheduler waiting on
            // a node it believed dispatched, so the run hung.
            let terminal = jamjet_state::Event::new(
                execution_id.clone(),
                0,
                EventKind::NodeFailed {
                    node_id: node_id.clone(),
                    error: reason,
                    attempt,
                    retryable: false,
                },
            );
            return match self
                .backend
                .commit_turn(item_id, lease_fence, terminal, false)
                .await
            {
                Ok(_) | Err(StateBackendError::FenceLost(_)) => Ok(()),
                Err(e) => Err(Box::new(e)),
            };
        }

        // Emit NodeStarted.
        let seq = self.backend.latest_sequence(&execution_id).await? + 1;
        self.backend
            .append_event(jamjet_state::Event::new(
                execution_id.clone(),
                seq,
                EventKind::NodeStarted {
                    node_id: node_id.clone(),
                    worker_id: self.worker_id.clone(),
                    attempt,
                },
            ))
            .await?;

        // Spawn heartbeat.
        let heartbeat = spawn_heartbeat(
            Arc::clone(&self.backend),
            item_id,
            self.worker_id.clone(),
            item.lease_fence,
            Duration::from_secs(15),
        );

        // Load workflow IR.
        node_span.record(gen_ai_attrs::JAMJET_WORKFLOW_ID, workflow_id.as_str());
        node_span.record(
            gen_ai_attrs::JAMJET_WORKFLOW_VERSION,
            workflow_version.as_str(),
        );

        // Idempotency key computed inside the node branch; used on NodeCompleted.
        let mut computed_key: Option<String> = None;

        let result: Result<ExecutionResult, ExecutorError> = match self
            .load_ir(&workflow_id, &workflow_version)
            .await
        {
            Err(e) => Err(ExecutorError::Fatal(format!("failed to load IR: {e}"))),
            Ok(ir) => match ir.node(&node_id) {
                None => Err(ExecutorError::Fatal(format!(
                    "node {node_id} not found in IR"
                ))),
                // FAIL CLOSED on a kind this worker has no executor for. Until
                // 2026-11 such a node completed with an empty output ("No
                // executor; using stub"), so a `human_approval` node passed
                // unapproved and a `tool` node reported success without running.
                // Checked before the policy guard, so nothing that cannot run
                // asks a human for approval first. Not retryable: another
                // attempt on this worker finds the same registry.
                Some(node_def) if !self.executors.contains_key(&node_kind_tag(&node_def.kind)) => {
                    let kind_tag = node_kind_tag(&node_def.kind);
                    node_span.record(gen_ai_attrs::JAMJET_NODE_KIND, kind_tag.as_str());
                    warn!(
                        execution_id = %execution_id,
                        node_id = %node_id,
                        kind = %kind_tag,
                        "No executor for this node kind; failing the node"
                    );
                    Err(ExecutorError::Fatal(format!(
                        "no executor for node kind {kind_tag}"
                    )))
                }
                Some(node_def) => {
                    let kind = &node_def.kind;
                    let kind_tag = node_kind_tag(kind);
                    node_span.record(gen_ai_attrs::JAMJET_NODE_KIND, kind_tag.as_str());

                    // The policy, approval and cap gate. A spent run's step
                    // is refused here, before anything is paid for.
                    if let Some(r) = self
                        .check_policy(
                            &execution_id,
                            item_id,
                            lease_fence,
                            attempt,
                            &node_id,
                            &tenant_id,
                            node_def,
                            &ir,
                            &item.payload,
                        )
                        .await
                    {
                        heartbeat.abort();
                        return r;
                    }

                    // Compute deterministic idempotency key: content_hash({run, segment, step, node, input_hash}).
                    // step = count of NodeCompleted events for this node_id in the event log.
                    // Retries do not complete, so the count is stable across retries and advances
                    // exactly once per successful loop occurrence — making recorded results replay-stable.
                    //
                    // Exactly-once-COMMIT is delivered by the lease fence (a committed node settles
                    // and the scheduler never re-dispatches it; a zombie's commit is fence-rejected).
                    // This replay cache activates on (a) replaying a recorded run and (b) loop
                    // re-entry / manual or API re-enqueue, where it returns the recorded result
                    // instead of re-firing. A node that fired but crashed BEFORE commit has no
                    // recorded result, so a reclaim re-fires (at-least-once-fire, the documented
                    // v1 limit). [I1]
                    //
                    // input_hash is content_hash(current_state) at fire time; for concurrent sibling
                    // nodes a sibling's state_patch landing between fire and replay changes
                    // current_state and thus the key, so zero-outbound replay is exact for linear
                    // runs in v1 (parallel-sibling replay exactness is a follow-up, see F-2c-3). [I2]
                    // Shared with the claim route: one function derives the
                    // key for BOTH transports, so `step` and the input hash
                    // cannot drift between them. Two copies that disagreed
                    // would leave the replay guard filing effects under a key
                    // no reader asks for.
                    let key = jamjet_state::derive_idempotency_key(
                        self.backend.as_ref(),
                        &execution_id,
                        &node_id,
                    )
                    .await?;
                    computed_key = Some(key.clone());

                    // Replay-or-fire: if a result was already committed for this key,
                    // reconstruct ExecutionResult from it and skip the executor entirely.
                    let mut lease_lost = false;
                    let exec_result = match self.backend.get_tool_effect(&key).await? {
                        Some(rec) => {
                            info!(
                                execution_id = %execution_id,
                                node_id = %node_id,
                                %key,
                                "Replaying recorded result; executor skipped"
                            );
                            Ok(replayed_result(&rec))
                        }
                        None => {
                            // No recorded result. Before firing, CLAIM the key.
                            //
                            // `get_tool_effect` above only answers "did this
                            // already run to completion". Two live items for one
                            // node both read None and both fire, and the effect
                            // happens twice — check-then-fire. Duplicate items
                            // are not hypothetical: a retry crash window, an
                            // approval-hold resurrection, or the public
                            // POST /work-items can all produce them.
                            // Bind the result BEFORE `?`: the heartbeat is
                            // already running, and every other early return in
                            // this function aborts it first. Propagating straight
                            // out would leave a detached task renewing the lease
                            // forever, so the item could never be reclaimed —
                            // turning a contended key into a permanent wedge,
                            // which is strictly worse than the double-fire the
                            // reservation prevents.
                            let limit = node_timeout(&ir, node_def);
                            let ttl = Self::reservation_ttl(limit);
                            // Whether the reservation is this attempt's. Not
                            // so when it runs beside a dead attempt's.
                            let mut ours = true;
                            let claimed = match self
                                .await_or_claim_effect(
                                    &key,
                                    &execution_id,
                                    &node_id,
                                    lease_fence,
                                    ttl,
                                )
                                .await
                            {
                                Ok(EffectClaim::Ours) => None,
                                Ok(EffectClaim::Recorded(rec)) => Some(rec),
                                // Held, and no result appeared, but the step
                                // acts on nothing outside: running it again
                                // repeats nothing, and the fence still lets
                                // only this lease commit the item. Waiting out
                                // a dead holder's reservation held an approved
                                // run for up to 300 s after a database restart.
                                Ok(EffectClaim::HeldUntil(_))
                                    if self
                                        .executors
                                        .get(&kind_tag)
                                        .is_some_and(|e| !e.has_outside_effect()) =>
                                {
                                    ours = false;
                                    None
                                }
                                // Held, and no result appeared. Back to pending
                                // until the holder's reservation lapses, with
                                // no attempt charged: a crash mid-effect left
                                // this worker's own reservation (the fence
                                // keeps a new attempt out until then), and
                                // giving up let the lease expire into charged
                                // retries that dead-lettered the node long
                                // before the reservation lapsed.
                                Ok(EffectClaim::HeldUntil(expires_at)) => {
                                    heartbeat.abort();
                                    return match self
                                        .backend
                                        .park_work_item(item_id, lease_fence, &expires_at, attempt)
                                        .await
                                    {
                                        Ok(_) => Ok(()),
                                        Err(e) => Err(e.into()),
                                    };
                                }
                                Err(e) => {
                                    heartbeat.abort();
                                    return Err(e);
                                }
                            };
                            if let Some(outcome) = claimed {
                                // Someone else ran it and we read their result.
                                info!(
                                    execution_id = %execution_id,
                                    node_id = %node_id,
                                    %key,
                                    "Replaying another worker's recorded result; executor skipped"
                                );
                                Ok(replayed_result(&outcome))
                            } else {
                                // The key is ours — fire the executor, under
                                // the node's timeout. A timed-out node fails
                                // terminally like any fatal error: its effect
                                // may have happened, so it is not retried.
                                let fire = async {
                                    match self.executors.get(&kind_tag) {
                                        Some(executor) if kind_tag == "agent_tool" => {
                                            let (tx, mut rx) =
                                                tokio::sync::mpsc::channel::<serde_json::Value>(64);
                                            let backend = Arc::clone(&self.backend);
                                            let eid = execution_id.clone();
                                            let receiver_handle =
                                                tokio::spawn(async move {
                                                    while let Some(event) = rx.recv().await {
                                                        backend
                                                    .patch_append_array(
                                                        &eid,
                                                        "agent_tool_events",
                                                        event,
                                                    )
                                                    .await
                                                    .map_err(|e| {
                                                        format!("patch_append_array failed: {e}")
                                                    })?;
                                                    }
                                                    Ok::<(), String>(())
                                                });
                                            let result =
                                                executor.execute_streaming(&item, tx).await;
                                            match receiver_handle.await {
                                                Ok(Err(e)) => Err(ExecutorError::Fatal(e)),
                                                Err(e) => Err(ExecutorError::Fatal(format!(
                                                    "Receiver task panicked: {e}"
                                                ))),
                                                Ok(Ok(())) => result,
                                            }
                                        }
                                        Some(executor) => executor.execute(&item).await,
                                        // Checked above; kept total, and closed.
                                        None => Err(ExecutorError::Fatal(format!(
                                            "no executor for node kind {kind_tag}"
                                        ))),
                                    }
                                };
                                match limit {
                                    // No limit: renew the reservation while it
                                    // runs, as the heartbeat renews the lease.
                                    None => {
                                        // Only while the lease is held. When
                                        // the heartbeat stops, the lease is
                                        // read: lost, the effect is abandoned
                                        // with nothing recorded (its next
                                        // holder fires it once the reservation
                                        // lapses; waiting on it let both fire).
                                        // Still held, the heartbeat gave up on
                                        // errors (a busy database), so it is
                                        // started again and the node goes on.
                                        // A reservation another worker took
                                        // over is lost as before.
                                        let renew = async {
                                            let mut restarted: Option<crate::heartbeat::Heartbeat> =
                                                None;
                                            loop {
                                                tokio::time::sleep(ttl / 3).await;
                                                let stopped = restarted
                                                    .as_ref()
                                                    .map_or(heartbeat.is_finished(), |h| {
                                                        h.is_finished()
                                                    });
                                                if stopped {
                                                    if self.lease_held(item_id, lease_fence).await
                                                        == Some(false)
                                                    {
                                                        warn!(
                                                            execution_id = %execution_id,
                                                            node_id = %node_id,
                                                            "lease lost while the node ran: abandoned, nothing recorded"
                                                        );
                                                        lease_lost = true;
                                                        return ExecutorError::Fatal(
                                                            "the lease was lost while the node ran"
                                                                .to_string(),
                                                        );
                                                    }
                                                    restarted = Some(spawn_heartbeat(
                                                        Arc::clone(&self.backend),
                                                        item_id,
                                                        self.worker_id.clone(),
                                                        lease_fence,
                                                        Duration::from_secs(15),
                                                    ));
                                                }
                                                match self
                                                    .backend
                                                    .reserve_tool_effect(
                                                        &key,
                                                        &execution_id,
                                                        &node_id,
                                                        &self.worker_id,
                                                        lease_fence,
                                                        ttl,
                                                    )
                                                    .await
                                                {
                                                    Ok(jamjet_state::ReserveOutcome::Acquired) => {}
                                                    Ok(jamjet_state::ReserveOutcome::Held {
                                                        ..
                                                    }) if !ours => {}
                                                    Ok(jamjet_state::ReserveOutcome::Held {
                                                        owner,
                                                        ..
                                                    }) => {
                                                        return ExecutorError::Fatal(format!(
                                                            "the effect reservation was taken over by {owner}; abandoned"
                                                        ));
                                                    }
                                                    Err(e) => warn!(
                                                        execution_id = %execution_id,
                                                        node_id = %node_id,
                                                        error = %e,
                                                        "could not renew the effect reservation"
                                                    ),
                                                }
                                            }
                                        };
                                        tokio::select! {
                                            result = fire => result,
                                            lost = renew => Err(lost),
                                        }
                                    }
                                    Some(limit) => match tokio::time::timeout(limit, fire).await {
                                        Ok(result) => result,
                                        Err(_) => {
                                            warn!(
                                                execution_id = %execution_id,
                                                node_id = %node_id,
                                                timeout_secs = limit.as_secs(),
                                                "Node timed out"
                                            );
                                            Err(ExecutorError::Fatal(format!(
                                                "node {node_id} timed out after {}s",
                                                limit.as_secs()
                                            )))
                                        }
                                    },
                                }
                            }
                        }
                    };

                    // The lease was lost while the node ran: abandoned. No
                    // terminal failure is recorded (the fence may still pass
                    // until the sweep moves it): the sweep retries the item.
                    if lease_lost {
                        heartbeat.abort();
                        return Ok(());
                    }

                    match exec_result {
                        Ok(mut result) => {
                            // Approval records are the engine's: only the
                            // approval node itself writes one. Any other
                            // executor's patch loses the key, so no step can
                            // forge the record a later condition reads.
                            if kind_tag != "human_approval" {
                                if let Some(patch) = result.state_patch.as_object_mut() {
                                    if patch
                                        .remove(jamjet_state::approvals::APPROVALS_STATE_KEY)
                                        .is_some()
                                    {
                                        warn!(
                                            execution_id = %execution_id,
                                            node_id = %node_id,
                                            "dropped an approval record from a node's state_patch"
                                        );
                                    }
                                }
                            }
                            // The run's counters in its state, `__budget`, for
                            // display only: the caps read the log. A paid
                            // result is always kept; a run past its cap fails
                            // in the scheduler's pass, and its next spending
                            // step is refused at claim.
                            let mut budget = self.load_budget_state(&execution_id).await;
                            budget.accumulate(
                                result.input_tokens,
                                result.output_tokens,
                                result.cost_usd,
                            );
                            budget.patch_into_snapshot_state(&mut result.state_patch);
                            Ok(result)
                        }
                        Err(e) => Err(e),
                    }
                }
            },
        };

        let duration_ms = start.elapsed().as_millis() as u64;
        heartbeat.abort();

        match result {
            Ok(exec_result) => {
                if let (Some(system), Some(model), Some(input), Some(output)) = (
                    &exec_result.gen_ai_system,
                    &exec_result.gen_ai_model,
                    exec_result.input_tokens,
                    exec_result.output_tokens,
                ) {
                    record_gen_ai_usage(&node_span, system, model, input, output);
                    node_span.record(gen_ai_attrs::OPERATION_NAME, "chat");
                    // The executor surfaces the requested model; record it as the
                    // response model too until a distinct response model is exposed.
                    node_span.record(gen_ai_attrs::RESPONSE_MODEL, model.as_str());
                    metrics::gen_ai_token_usage(system, model, "chat", input, output);
                }
                if let Some(finish_reason) = &exec_result.finish_reason {
                    node_span.record(
                        gen_ai_attrs::RESPONSE_FINISH_REASONS,
                        finish_reason.as_str(),
                    );
                }

                // Spill the event output to the artifact store if above the
                // threshold. The threshold is read from JAMJET_ARTIFACT_THRESHOLD_BYTES
                // (default 8 KiB). Write-order invariant: the artifact is persisted
                // BEFORE the NodeCompleted event that references it. A crash
                // between put_artifact and commit_turn produces an orphaned
                // artifact (benign, write-once) but NEVER a dangling ref in an
                // event, because commit_turn has not been called yet.
                //
                // SCOPE: only the EVENT output is spilled here. state_patch
                // stays inline so the materializer + replay path (which reads
                // state_patch to advance current_state) are completely
                // unaffected. Snapshot / state spill is F-2i-snapshot.
                let event_output = {
                    let maybe_bytes = spill_bytes(&exec_result.output, artifact_threshold());
                    if let Some(bytes) = maybe_bytes {
                        match self
                            .backend
                            .put_artifact(&bytes, Some("application/json"))
                            .await
                        {
                            Ok(artifact_ref) => artifact_ref.to_sentinel(),
                            Err(e) => return Err(Box::new(e)),
                        }
                    } else {
                        exec_result.output
                    }
                };

                let terminal = jamjet_state::Event::new(
                    execution_id.clone(),
                    0, // sequence assigned atomically inside commit_turn
                    EventKind::NodeCompleted {
                        node_id: node_id.clone(),
                        output: event_output,
                        state_patch: exec_result.state_patch,
                        duration_ms,
                        gen_ai_system: exec_result.gen_ai_system,
                        gen_ai_model: exec_result.gen_ai_model,
                        input_tokens: exec_result.input_tokens,
                        output_tokens: exec_result.output_tokens,
                        finish_reason: exec_result.finish_reason,
                        cost_usd: exec_result.cost_usd,
                        provenance: None,
                        idempotency_key: computed_key,
                    },
                );
                // Snapshot is computed inside commit_turn's BEGIN IMMEDIATE
                // transaction — after the terminal event is inserted — by reading
                // the latest snapshot + events since it and folding with
                // apply_events_seeded. This avoids write-skew from concurrent
                // sibling commits each seeing a stale pre-tx state.
                match self
                    .backend
                    .commit_turn(item_id, lease_fence, terminal, true)
                    .await
                {
                    Ok(_) => {
                        info!(execution_id = %execution_id, node_id = %node_id, duration_ms, "Node completed");
                    }
                    Err(StateBackendError::FenceLost(_)) => {
                        // This worker's lease was stolen (stall/failover). Another
                        // worker owns the item now. Stop quietly; emit nothing.
                        warn!(execution_id = %execution_id, node_id = %node_id, "Fence lost on commit; abandoning (lease stolen)");
                        return Ok(());
                    }
                    Err(e) => return Err(Box::new(e)),
                }
            }
            Err(ExecutorError::Fatal(msg)) => {
                // Non-retryable failure — terminal NodeFailed via the fenced commit path.
                let terminal = jamjet_state::Event::new(
                    execution_id.clone(),
                    0, // sequence assigned atomically inside commit_node_terminal
                    EventKind::NodeFailed {
                        node_id: node_id.clone(),
                        error: msg.clone(),
                        attempt,
                        retryable: false,
                    },
                );
                match self
                    .backend
                    .commit_turn(item_id, lease_fence, terminal, false)
                    .await
                {
                    Ok(_) => {
                        warn!(execution_id = %execution_id, node_id = %node_id, attempt, error = %msg, "Node failed");
                    }
                    Err(StateBackendError::FenceLost(_)) => {
                        warn!(execution_id = %execution_id, node_id = %node_id, "Fence lost on failure commit; abandoning");
                        return Ok(());
                    }
                    Err(e) => return Err(Box::new(e)),
                }
            }
            Err(ExecutorError::RateLimited { retry_after_secs }) => {
                let next_attempt = attempt + 1;
                if next_attempt >= max_attempts {
                    // Max attempts exhausted — terminal NodeFailed; never parked.
                    let terminal = jamjet_state::Event::new(
                        execution_id.clone(),
                        0,
                        EventKind::NodeFailed {
                            node_id: node_id.clone(),
                            error: format!("rate limited: exhausted {max_attempts} attempts"),
                            attempt,
                            retryable: false,
                        },
                    );
                    match self
                        .backend
                        .commit_turn(item_id, lease_fence, terminal, false)
                        .await
                    {
                        Ok(_) => {
                            warn!(
                                execution_id = %execution_id,
                                node_id = %node_id,
                                attempt,
                                max_attempts,
                                "Node failed: rate limited and max attempts exhausted"
                            );
                        }
                        Err(StateBackendError::FenceLost(_)) => {
                            warn!(
                                execution_id = %execution_id,
                                node_id = %node_id,
                                "Fence lost on rate-limit terminal commit; abandoning"
                            );
                            return Ok(());
                        }
                        Err(e) => return Err(Box::new(e)),
                    }
                } else {
                    // Park the work item — reset to pending with a future not-before time.
                    // retry_after uses the wall clock: this is a scheduling hint for
                    // future claim visibility, not replayed durable state, so real time is correct.
                    // Clamp the provider-supplied value so a malicious or buggy huge value
                    // cannot overflow the chrono DateTime addition or cast negative via as i64.
                    let retry_after_secs = retry_after_secs.min(MAX_RETRY_AFTER_SECS);
                    let retry_after = (Utc::now()
                        + chrono::Duration::seconds(retry_after_secs as i64))
                    .to_rfc3339();

                    // Fence-guarded reset to pending with retry_after backoff.
                    // Park first; only append NodeParked if the park actually succeeds.
                    // A stale-fence park (Ok(false)) must NOT produce a false audit record.
                    match self
                        .backend
                        .park_work_item(item_id, lease_fence, &retry_after, next_attempt)
                        .await
                    {
                        Ok(true) => {
                            // Park landed, so this attempt is over WITHOUT having
                            // recorded an effect: give the key back. Ordering
                            // matters — releasing BEFORE the park would free the
                            // key even when the park is rejected on a stale
                            // fence, letting another item acquire it while this
                            // one is still claimed.
                            //
                            // Guarded by owner AND fence: `reserve_tool_effect`
                            // is reentrant for the same worker id and REPLACES
                            // the reservation with the newer lease, so an older
                            // attempt finishing late would otherwise delete the
                            // newer attempt's claim.
                            //
                            // Latency, not correctness: the reservation lapses on
                            // its TTL regardless, which is why a failure here is
                            // logged and swallowed rather than failing the node.
                            if let Some(k) = computed_key.as_deref() {
                                if let Err(e) = self
                                    .backend
                                    .release_tool_reservation(k, &self.worker_id, lease_fence)
                                    .await
                                {
                                    warn!(
                                        execution_id = %execution_id,
                                        node_id = %node_id,
                                        "could not release the reservation on park; it will lapse on its TTL: {e}"
                                    );
                                }
                            }

                            // Park succeeded — now record the audit event.
                            let seq = match self.backend.latest_sequence(&execution_id).await {
                                Ok(s) => s + 1,
                                Err(e) => {
                                    warn!(
                                        execution_id = %execution_id,
                                        node_id = %node_id,
                                        "Failed to get latest sequence for NodeParked; abandoning: {e}"
                                    );
                                    return Ok(());
                                }
                            };
                            if let Err(e) = self
                                .backend
                                .append_event(jamjet_state::Event::new(
                                    execution_id.clone(),
                                    seq,
                                    EventKind::NodeParked {
                                        node_id: node_id.clone(),
                                        attempt: next_attempt,
                                        retry_after: retry_after.clone(),
                                    },
                                ))
                                .await
                            {
                                warn!(
                                    execution_id = %execution_id,
                                    node_id = %node_id,
                                    "Failed to append NodeParked event; abandoning: {e}"
                                );
                                return Ok(());
                            }
                            info!(
                                execution_id = %execution_id,
                                node_id = %node_id,
                                attempt = next_attempt,
                                %retry_after,
                                "Node parked on rate limit; will retry after backoff"
                            );
                        }
                        Ok(false) => {
                            // Stale fence — a newer attempt already owns this item.
                            // Do NOT append NodeParked: the park didn't succeed for this attempt.
                            warn!(
                                execution_id = %execution_id,
                                node_id = %node_id,
                                "Stale fence on park; a newer attempt already owns this item — abandoning"
                            );
                        }
                        Err(e) => return Err(Box::new(e)),
                    }
                }
            }
        }
        Ok(())
    }

    /// Turn a guard decision into the worker's lifecycle answer: `None` to run,
    /// `Some(Err)` to fail the attempt, `Some(Ok)` once the item is settled
    /// (held, or failed for good on a policy block or a spent cap).
    async fn settle_outcome(
        &self,
        execution_id: &ExecutionId,
        node_id: &str,
        item_id: WorkItemId,
        lease_fence: i64,
        attempt: u32,
        outcome: node_guard::GuardOutcome,
    ) -> Option<Result<(), Box<dyn std::error::Error + Send + Sync>>> {
        match outcome {
            DispatchGuardOutcome::Allow => None,
            // A block is a decision, not a fault: retrying cannot change it.
            // Settle the item and record a terminal `NodeFailed` in one fenced
            // commit, as a non-retryable executor failure does, so the
            // scheduler fails the run on its next tick. Returning an error here
            // used to leave the item leased until expiry, then retried it to
            // exhaustion, recording a violation on every attempt.
            //
            // KNOWN, cosmetic: this is `commit_turn`, not
            // `commit_turn_unless_terminal`, so a block decided while the run is
            // being cancelled can append `NodeFailed` after `WorkflowCancelled`.
            // Nothing runs either way; the run stays cancelled.
            DispatchGuardOutcome::Blocked { reason } => {
                self.fail_for_good(
                    execution_id,
                    node_id,
                    item_id,
                    lease_fence,
                    attempt,
                    format!("policy blocked: {reason}"),
                )
                .await
            }
            // A spent cap is settled as a block is: retrying cannot unspend
            // it, and a step left to retry would only be refused again.
            DispatchGuardOutcome::Spent { reason } => {
                self.fail_for_good(execution_id, node_id, item_id, lease_fence, attempt, reason)
                    .await
            }
            // Not a denial: the decision could not be made or recorded, so the
            // node fails and is retried rather than being audited as blocked.
            DispatchGuardOutcome::Unavailable { reason } => Some(Err(reason.into())),
            // Settle cleanly so the lease never expires into the retry path.
            // The node stays parked in the scheduler fold's `scheduled` set.
            DispatchGuardOutcome::Held { .. } => {
                self.settle_held(execution_id, node_id, item_id, lease_fence)
                    .await
            }
        }
    }

    /// Fail the node for good: settle the item and record a terminal
    /// `NodeFailed { retryable: false }` with `error` in one fenced commit.
    async fn fail_for_good(
        &self,
        execution_id: &ExecutionId,
        node_id: &str,
        item_id: WorkItemId,
        lease_fence: i64,
        attempt: u32,
        error: String,
    ) -> Option<Result<(), Box<dyn std::error::Error + Send + Sync>>> {
        let terminal = jamjet_state::Event::new(
            execution_id.clone(),
            0,
            EventKind::NodeFailed {
                node_id: node_id.to_string(),
                error: error.clone(),
                attempt,
                retryable: false,
            },
        );
        match self
            .backend
            .commit_turn(item_id, lease_fence, terminal, false)
            .await
        {
            Ok(_) => {
                warn!(execution_id = %execution_id, node_id, %error, "Node failed for good");
                Some(Ok(()))
            }
            Err(StateBackendError::FenceLost(_)) => {
                warn!(execution_id = %execution_id, node_id, "Fence lost on the commit that fails the node; abandoning");
                Some(Ok(()))
            }
            Err(e) => Some(Err(Box::new(e))),
        }
    }

    /// Settle a held work item, FENCED, not a plain settle. The claim-side
    /// lease expiry can requeue an item this worker still believes it owns, so
    /// a second worker may hold it by now — an unfenced settle would complete
    /// work that is currently running under a newer fence. A lost fence is not
    /// an error: the item is simply not ours, so leave it to its owner and stop.
    async fn settle_held(
        &self,
        execution_id: &ExecutionId,
        node_id: &str,
        item_id: WorkItemId,
        lease_fence: i64,
    ) -> Option<Result<(), Box<dyn std::error::Error + Send + Sync>>> {
        match self
            .backend
            .complete_work_item_fenced(item_id, lease_fence)
            .await
        {
            Ok(true) => Some(Ok(())),
            Ok(false) => {
                warn!(
                    execution_id = %execution_id,
                    node_id,
                    "lease fence lost while settling a held item — another worker owns it"
                );
                Some(Ok(()))
            }
            Err(e) => Some(Err(format!("failed to settle held work item: {e}").into())),
        }
    }

    /// How long a reservation is honoured before it is presumed dead.
    ///
    /// Only ever consulted when the reserving worker did NOT commit — a normal
    /// run records its effect and every later reader replays that instead. So
    /// this is the "worker died mid-tool" recovery window, and it is generous on
    /// purpose: expiring sooner than a slow-but-alive tool would reintroduce the
    /// double-fire the reservation exists to prevent.
    const RESERVATION_TTL: std::time::Duration = std::time::Duration::from_secs(300);

    /// How far past the node's timeout a reservation reaches.
    const RESERVATION_MARGIN: std::time::Duration = std::time::Duration::from_secs(60);

    /// How long a reservation for a node under `limit` lasts: past the
    /// node's own timeout, with a margin, and never less than
    /// [`Self::RESERVATION_TTL`]. A fixed 300 s let a node allowed 600 s
    /// outlive its reservation, so a duplicate item could take the key and
    /// fire the effect again. A node with no limit gets the floor and renews
    /// it while it runs.
    fn reservation_ttl(limit: Option<std::time::Duration>) -> std::time::Duration {
        match limit {
            Some(t) => t
                .saturating_add(Self::RESERVATION_MARGIN)
                .max(Self::RESERVATION_TTL),
            None => Self::RESERVATION_TTL,
        }
    }

    /// How long to wait for the winner's result before giving the item back.
    const RESULT_POLL_INTERVAL: std::time::Duration = std::time::Duration::from_millis(250);
    const RESULT_POLL_ATTEMPTS: u32 = 40; // 10s

    /// Claim `key`, or return the winner's already-committed result.
    ///
    /// [`EffectClaim::Ours`] means the caller must run the effect.
    /// [`EffectClaim::Recorded`] is another attempt's recorded output, to be
    /// replayed rather than repeated.
    ///
    /// Losing the race is retried ONCE before waiting, because the overwhelmingly
    /// common reason to lose is that the winner finished microseconds ago: the
    /// retry re-reads the committed effect and takes the fast path. Only a
    /// genuinely concurrent run reaches the poll.
    ///
    /// Giving up is deliberate and safe: [`EffectClaim::HeldUntil`] names when
    /// the reservation lapses, the caller parks the item until then without
    /// charging an attempt, and a later attempt takes the key over, so a dead
    /// winner delays the node rather than stranding or dead-lettering it.
    async fn await_or_claim_effect(
        &self,
        key: &str,
        execution_id: &ExecutionId,
        node_id: &str,
        lease_fence: i64,
        ttl: std::time::Duration,
    ) -> Result<EffectClaim, Box<dyn std::error::Error + Send + Sync>> {
        let mut held_until = String::new();
        for attempt in 0..2 {
            match self
                .backend
                .reserve_tool_effect(
                    key,
                    execution_id,
                    node_id,
                    &self.worker_id,
                    lease_fence,
                    ttl,
                )
                .await?
            {
                jamjet_state::ReserveOutcome::Acquired => return Ok(EffectClaim::Ours),
                jamjet_state::ReserveOutcome::Held { owner, expires_at } => {
                    // The winner may have committed between our read and our
                    // claim. Check before deciding to wait.
                    if let Some(rec) = self.backend.get_tool_effect(key).await? {
                        return Ok(EffectClaim::Recorded(rec));
                    }
                    held_until = expires_at.clone();
                    if attempt == 0 {
                        continue; // the one retry
                    }
                    warn!(
                        execution_id = %execution_id,
                        node_id,
                        %key,
                        %owner,
                        %expires_at,
                        "idempotency key reserved by another worker — awaiting its result \
                         instead of running the effect twice"
                    );
                }
            }
        }

        for _ in 0..Self::RESULT_POLL_ATTEMPTS {
            tokio::time::sleep(Self::RESULT_POLL_INTERVAL).await;
            if let Some(rec) = self.backend.get_tool_effect(key).await? {
                return Ok(EffectClaim::Recorded(rec));
            }
        }

        // No result: the item goes back until the reservation lapses, rather
        // than firing. The caller parks it there, uncharged.
        Ok(EffectClaim::HeldUntil(held_until))
    }

    /// Whether this worker still holds `item_id` under `lease_fence`; `None`
    /// when the item cannot be read.
    async fn lease_held(&self, item_id: uuid::Uuid, lease_fence: i64) -> Option<bool> {
        match self.backend.get_work_item(item_id).await {
            Ok(Some(wi)) => Some(
                wi.lease_fence == lease_fence && wi.worker_id.as_deref() == Some(&self.worker_id),
            ),
            Ok(None) => Some(false),
            Err(_) => None,
        }
    }

    // ── Policy check ──────────────────────────────────────────────────────────

    /// Policy, approval and cap gate for one item, for every node kind. The
    /// decision is `node_guard::guard_item`, the same function the HTTP claim
    /// route runs, so the two transports cannot enforce different rules; this
    /// method owns only the settle.
    #[allow(clippy::too_many_arguments)]
    async fn check_policy(
        &self,
        execution_id: &ExecutionId,
        item_id: WorkItemId,
        lease_fence: i64,
        attempt: u32,
        node_id: &str,
        tenant_id: &str,
        node_def: &NodeDef,
        ir: &WorkflowIr,
        payload: &serde_json::Value,
    ) -> Option<Result<(), Box<dyn std::error::Error + Send + Sync>>> {
        let outcome = node_guard::guard_item(
            self.backend.as_ref(),
            node_guard::GuardMode::Fire,
            execution_id,
            node_id,
            tenant_id,
            ir.policy.as_ref(),
            node_def,
            payload,
            self.sealer.as_deref(),
            node_guard::AgentScope {
                workflow_agent: ir.agent_ref.as_deref(),
                remote_agents: Some(&ir.remote_agents),
                registry: self.agents.as_deref(),
            },
            Some(item_id),
            // The in-process worker holds its lease for the whole step.
            None,
            Some(&jamjet_state::RunCaps {
                token_budget: ir.token_budget.clone(),
                cost_budget_usd: ir.cost_budget_usd,
            }),
        )
        .await;
        self.settle_outcome(
            execution_id,
            node_id,
            item_id,
            lease_fence,
            attempt,
            outcome,
        )
        .await
    }

    // ── Budget display ────────────────────────────────────────────────────────

    /// The `__budget` counters in the run's latest snapshot. Display only:
    /// nothing decides from them, the caps read the run's log.
    async fn load_budget_state(&self, execution_id: &ExecutionId) -> BudgetState {
        self.backend
            .latest_snapshot(execution_id)
            .await
            .ok()
            .flatten()
            .map(|s| BudgetState::from_snapshot_state(&s.state))
            .unwrap_or_default()
    }

    // ── IR loading ────────────────────────────────────────────────────────────

    async fn load_ir(
        &self,
        workflow_id: &str,
        workflow_version: &str,
    ) -> Result<WorkflowIr, String> {
        let def = self
            .backend
            .get_workflow(workflow_id, workflow_version)
            .await
            .map_err(|e| e.to_string())?
            .ok_or_else(|| format!("workflow {workflow_id} v{workflow_version} not found"))?;
        serde_json::from_value(def.ir).map_err(|e| e.to_string())
    }

    // ── Request-driven mode ───────────────────────────────────────────────────

    /// Claim the item `filter` names and run it, as
    /// [`poll_and_execute`](Self::poll_and_execute) runs the oldest one: the
    /// driver runs one engine step inside a request this way. `Ok(None)` when
    /// no pending item matched, with nothing written.
    ///
    /// A claim that names an execution leases the item already marked as
    /// gating (`GateMark::Gating`), for the HTTP claim route to read. This
    /// path never does: the policy, approval and cap gate runs inside
    /// `execute_item` (`check_policy`), on the log, so the mark decides
    /// nothing here and the next lease of the item starts unmarked.
    #[instrument(skip(self, filter), fields(worker_id = %self.worker_id))]
    pub async fn run_item_for(
        &self,
        filter: &jamjet_state::ClaimFilter,
    ) -> Result<Option<()>, Box<dyn std::error::Error + Send + Sync>> {
        let queue_refs: Vec<&str> = self.queue_types.iter().map(|s| s.as_str()).collect();
        let item = self
            .backend
            .claim_work_item_filtered(&self.worker_id, &queue_refs, None, filter)
            .await?;
        let Some(item) = item else { return Ok(None) };
        info!(
            worker_id = %self.worker_id,
            execution_id = %item.execution_id,
            node_id = %item.node_id,
            attempt = item.attempt,
            "Claimed work item for one run"
        );
        mid_engine_step().await?;
        let done = self.execute_item(item).await;
        self.finished
            .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
        done?;
        Ok(Some(()))
    }
}

/// The seam between an inline engine step's claim and its run. An error a
/// test arms here leaves the step as an engine that stopped there would: the
/// item leased and nothing recorded, for the lease sweep to take back.
async fn mid_engine_step() -> Result<(), jamjet_state::StateBackendError> {
    jamjet_state::fault_point!("inline.mid_engine_step", 1);
    Ok(())
}

/// How long a node's executor may run: the node's `node_timeout_secs`, else
/// the workflow's `timeouts.node_timeout`. `None`, or zero, is no limit.
///
/// An IR with no `timeouts` key gets [`jamjet_core::timeout::TimeoutConfig`]'s
/// default of 300 s; one with `timeouts: {}` (what the Python compiler emits)
/// gets none. Until 2026-11 neither value was read.
///
/// This bounds the executor call on the engine's own workers. A human
/// approval wait is not an executor call (the guard holds the node), so its
/// deadline is the approval's own `timeout_secs`, not this.
///
/// Held to [`MAX_NODE_TIMEOUT`]: registration refuses more, and a workflow
/// stored before it did must not overflow the reservation math.
pub(crate) fn node_timeout(ir: &WorkflowIr, node_def: &NodeDef) -> Option<Duration> {
    node_def
        .node_timeout_secs
        .map(Duration::from_secs)
        .or(ir.timeouts.node_timeout)
        .filter(|d| !d.is_zero())
        .map(|d| {
            // Registration refuses more; a workflow stored before it did is
            // capped here, said so rather than silently.
            if d > MAX_NODE_TIMEOUT {
                warn!(
                    workflow_id = %ir.workflow_id,
                    node_id = %node_def.id,
                    timeout_secs = d.as_secs(),
                    "node timeout over 7 days; capped at 7 days"
                );
            }
            d.min(MAX_NODE_TIMEOUT)
        })
}

/// The longest node timeout a workflow may set: 7 days. `POST /workflows`
/// refuses more. A run that needs longer waits on a timer or an approval, not
/// in one executor call.
pub const MAX_NODE_TIMEOUT: Duration = Duration::from_secs(7 * 24 * 60 * 60);

#[cfg(test)]
mod tests {
    use super::*;
    use crate::executor::{ExecutionResult, ExecutorError, NodeExecutor};
    use chrono::Utc;
    use jamjet_core::workflow::{ExecutionId, WorkflowExecution, WorkflowStatus};
    use jamjet_state::content_hash;
    use jamjet_state::{
        backend::{StateBackend, WorkItem, WorkflowDefinition},
        event::EventKind,
        ArtifactRef, InMemoryBackend,
    };
    use std::sync::Arc;
    use uuid::Uuid;

    // ── Helpers ───────────────────────────────────────────────────────────────

    /// Minimal workflow IR with one tool node. A test that wants it to run
    /// registers an executor for "tool" ([`NoopExecutor`]); with none the
    /// worker fails the node.
    fn minimal_ir_json() -> serde_json::Value {
        serde_json::json!({
            "workflow_id": "test-wf",
            "version": "1.0.0",
            "state_schema": "{}",
            "start_node": "n1",
            "nodes": {
                "n1": {
                    "id": "n1",
                    "kind": {
                        "type": "tool",
                        "tool_ref": "stub",
                        "input_mapping": {},
                        "output_schema": "{}"
                    }
                }
            },
            "edges": [],
            "retry_policies": {},
            "models": {},
            "tools": {},
            "mcp_servers": {},
            "remote_agents": {}
        })
    }

    fn sample_execution(eid: &ExecutionId) -> WorkflowExecution {
        let now = Utc::now();
        WorkflowExecution {
            execution_id: eid.clone(),
            workflow_id: "test-wf".into(),
            workflow_version: "1.0.0".into(),
            status: WorkflowStatus::Running,
            initial_input: serde_json::json!({}),
            current_state: serde_json::json!({}),
            started_at: now,
            updated_at: now,
            completed_at: None,
            session_type: None,
            parent_execution_id: None,
            segment_number: 0,
        }
    }

    fn sample_item(eid: &ExecutionId) -> WorkItem {
        WorkItem {
            id: Uuid::new_v4(),
            execution_id: eid.clone(),
            node_id: "n1".into(),
            queue_type: "default".into(),
            payload: serde_json::json!({
                "workflow_id": "test-wf",
                "workflow_version": "1.0.0"
            }),
            attempt: 0,
            max_attempts: 3,
            created_at: Utc::now(),
            lease_expires_at: None,
            worker_id: None,
            tenant_id: "default".into(),
            lease_fence: 0,
        }
    }

    async fn setup_backend() -> (Arc<InMemoryBackend>, ExecutionId) {
        let backend = Arc::new(InMemoryBackend::new());
        let eid = ExecutionId::new();
        backend
            .create_execution(sample_execution(&eid))
            .await
            .unwrap();
        backend
            .store_workflow(WorkflowDefinition {
                workflow_id: "test-wf".into(),
                version: "1.0.0".into(),
                ir: minimal_ir_json(),
                created_at: Utc::now(),
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        backend.enqueue_work_item(sample_item(&eid)).await.unwrap();
        (backend, eid)
    }

    fn make_worker(backend: Arc<InMemoryBackend>) -> Worker {
        Worker::new("test-worker".into(), backend, vec!["default".into()])
    }

    /// Completes any node with an empty output: what the worker used to do
    /// for a node with no executor, now registered explicitly where a test
    /// needs a node to run.
    struct NoopExecutor;

    #[async_trait::async_trait]
    impl NodeExecutor for NoopExecutor {
        async fn execute(
            &self,
            _item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            Ok(ExecutionResult {
                output: serde_json::json!({}),
                state_patch: serde_json::json!({}),
                duration_ms: 0,
                gen_ai_system: None,
                gen_ai_model: None,
                input_tokens: None,
                output_tokens: None,
                finish_reason: None,
                cost_usd: None,
            })
        }
    }

    /// Sleeps far past any timeout a test sets, then completes.
    struct SleepExecutor;

    #[async_trait::async_trait]
    impl NodeExecutor for SleepExecutor {
        async fn execute(
            &self,
            _item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            tokio::time::sleep(Duration::from_secs(3600)).await;
            NoopExecutor.execute(_item).await
        }
    }

    /// `minimal_ir_json` with `timeouts` and the node's `node_timeout_secs`
    /// set as given (`None` leaves the key out).
    async fn backend_with_timeouts(
        timeouts: Option<serde_json::Value>,
        node_timeout_secs: Option<u64>,
    ) -> (Arc<InMemoryBackend>, ExecutionId) {
        let backend = Arc::new(InMemoryBackend::new());
        let eid = ExecutionId::new();
        backend
            .create_execution(sample_execution(&eid))
            .await
            .unwrap();
        let mut ir = minimal_ir_json();
        if let Some(t) = timeouts {
            ir["timeouts"] = t;
        }
        if let Some(secs) = node_timeout_secs {
            ir["nodes"]["n1"]["node_timeout_secs"] = serde_json::json!(secs);
        }
        backend
            .store_workflow(WorkflowDefinition {
                workflow_id: "test-wf".into(),
                version: "1.0.0".into(),
                ir,
                created_at: Utc::now(),
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        backend.enqueue_work_item(sample_item(&eid)).await.unwrap();
        (backend, eid)
    }

    /// Run `n1` on a worker whose `tool` executor sleeps for an hour, and
    /// return the node's terminal events as (completed, failed error, retryable).
    async fn run_sleeping(backend: &Arc<InMemoryBackend>, eid: &ExecutionId) -> Vec<String> {
        let worker =
            make_worker(Arc::clone(backend)).register_executor("tool", Arc::new(SleepExecutor));
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("claimable");
        worker.execute_item(item).await.unwrap();
        backend
            .get_events(eid)
            .await
            .unwrap()
            .iter()
            .filter_map(|e| match &e.kind {
                EventKind::NodeCompleted { .. } => Some("completed".to_string()),
                EventKind::NodeFailed {
                    error, retryable, ..
                } => Some(format!("failed retryable={retryable}: {error}")),
                _ => None,
            })
            .collect()
    }

    /// `node_timeout_secs` bounds the executor: the node fails, not
    /// retryably, when it passes. Until 2026-11 nothing read it and the node
    /// ran for the full hour.
    #[tokio::test(start_paused = true)]
    async fn a_node_past_its_timeout_fails_terminally() {
        let (backend, eid) = backend_with_timeouts(Some(serde_json::json!({})), Some(5)).await;
        let started = tokio::time::Instant::now();
        let outcome = run_sleeping(&backend, &eid).await;
        assert_eq!(
            outcome,
            vec!["failed retryable=false: node n1 timed out after 5s".to_string()]
        );
        assert!(
            started.elapsed() < Duration::from_secs(60),
            "{:?}",
            started.elapsed()
        );
    }

    /// The workflow's `timeouts.node_timeout` applies to a node with no
    /// timeout of its own.
    #[tokio::test(start_paused = true)]
    async fn the_workflow_node_timeout_applies_when_the_node_sets_none() {
        let (backend, eid) =
            backend_with_timeouts(Some(serde_json::json!({ "node_timeout": 7 })), None).await;
        let outcome = run_sleeping(&backend, &eid).await;
        assert_eq!(
            outcome,
            vec!["failed retryable=false: node n1 timed out after 7s".to_string()]
        );
    }

    /// An IR with no `timeouts` key gets the declared default of 300 s.
    #[tokio::test(start_paused = true)]
    async fn an_ir_without_timeouts_gets_the_default_node_timeout() {
        let (backend, eid) = backend_with_timeouts(None, None).await;
        let outcome = run_sleeping(&backend, &eid).await;
        assert_eq!(
            outcome,
            vec!["failed retryable=false: node n1 timed out after 300s".to_string()]
        );
    }

    /// `timeouts: {}` and no node timeout: no limit, so the node completes.
    #[tokio::test(start_paused = true)]
    async fn no_timeout_lets_the_node_complete() {
        let (backend, eid) = backend_with_timeouts(Some(serde_json::json!({})), None).await;
        assert_eq!(run_sleeping(&backend, &eid).await, vec!["completed"]);
    }

    /// A node timeout of 0 is no limit, even under a workflow node timeout.
    #[tokio::test(start_paused = true)]
    async fn a_zero_node_timeout_is_no_limit() {
        let (backend, eid) =
            backend_with_timeouts(Some(serde_json::json!({ "node_timeout": 7 })), Some(0)).await;
        assert_eq!(run_sleeping(&backend, &eid).await, vec!["completed"]);
    }

    /// The effect reservation's expiry as another worker would find it, while
    /// `n1` runs (`None`: not reserved).
    async fn reservation_expiry(backend: &Arc<InMemoryBackend>, eid: &ExecutionId) -> String {
        reservation_expiry_in(backend.as_ref(), eid).await
    }

    async fn reservation_expiry_in(backend: &dyn StateBackend, eid: &ExecutionId) -> String {
        let key = jamjet_state::derive_idempotency_key(backend, eid, "n1")
            .await
            .unwrap();
        match backend
            .reserve_tool_effect(&key, eid, "n1", "another-worker", 0, Duration::from_secs(1))
            .await
            .unwrap()
        {
            jamjet_state::ReserveOutcome::Held { expires_at, .. } => expires_at,
            other => panic!("the key is not reserved: {other:?}"),
        }
    }

    /// A node allowed 600 s holds its effect reservation past 600 s. The
    /// reservation was a fixed 300 s, so a duplicate item that came after
    /// that could take the key and fire the effect a second time. (The expiry
    /// is wall-clock, which paused time does not move, so the recorded expiry
    /// is what is checked.)
    #[tokio::test(start_paused = true)]
    async fn an_effect_reservation_outlasts_the_node_timeout() {
        let (backend, eid) = backend_with_timeouts(None, Some(600)).await;
        let worker =
            make_worker(Arc::clone(&backend)).register_executor("tool", Arc::new(SleepExecutor));
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .unwrap();
        let run = tokio::spawn(async move { worker.execute_item(item).await });
        tokio::time::sleep(Duration::from_secs(1)).await;
        let expires =
            chrono::DateTime::parse_from_rfc3339(&reservation_expiry(&backend, &eid).await)
                .unwrap()
                .with_timezone(&Utc);
        let left = expires - Utc::now();
        assert!(left >= chrono::Duration::seconds(600), "{left:?}");
        run.abort();
    }

    /// A node with no time limit renews its reservation while it runs, as
    /// the heartbeat renews its lease.
    #[tokio::test(start_paused = true)]
    async fn an_unlimited_node_renews_its_reservation() {
        let (backend, eid) =
            backend_with_timeouts(Some(serde_json::json!({ "node_timeout": 7 })), Some(0)).await;
        let worker =
            make_worker(Arc::clone(&backend)).register_executor("tool", Arc::new(SleepExecutor));
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .unwrap();
        let run = tokio::spawn(async move { worker.execute_item(item).await });
        tokio::time::sleep(Duration::from_secs(1)).await;
        let first = reservation_expiry(&backend, &eid).await;
        // Past a third of the 300 s reservation: one renewal.
        tokio::time::sleep(Duration::from_secs(110)).await;
        let second = reservation_expiry(&backend, &eid).await;
        assert!(second > first, "not renewed: {first} then {second}");
        run.abort();
    }

    /// Each layer of the overflow fix on its own: the TTL saturates, and a
    /// stored timeout is held to the cap.
    #[test]
    fn a_reservation_ttl_saturates_and_a_timeout_is_capped() {
        assert_eq!(Worker::reservation_ttl(Some(Duration::MAX)), Duration::MAX);
        let mut ir_json = minimal_ir_json();
        ir_json["nodes"]["n1"]["node_timeout_secs"] = serde_json::json!(u64::MAX);
        let ir: WorkflowIr = serde_json::from_value(ir_json).unwrap();
        assert_eq!(
            node_timeout(&ir, ir.node("n1").unwrap()),
            Some(MAX_NODE_TIMEOUT)
        );
    }

    /// A node timeout near `u64::MAX` used to overflow the reservation math
    /// and panic the worker task, which nothing started again.
    #[tokio::test]
    async fn a_huge_node_timeout_does_not_kill_the_worker() {
        for secs in [u64::MAX, 10_000_000_000_000] {
            let (backend, eid) = backend_with_timeouts(None, Some(secs)).await;
            let worker =
                make_worker(Arc::clone(&backend)).register_executor("tool", Arc::new(NoopExecutor));
            let item = backend
                .claim_work_item("test-worker", &["default"])
                .await
                .unwrap()
                .unwrap();
            let joined = tokio::spawn(async move { worker.execute_item(item).await }).await;
            assert!(
                !joined.as_ref().is_err_and(|e| e.is_panic()),
                "{secs}: the worker task panicked"
            );
            assert!(joined.unwrap().is_ok(), "{secs}");
            let events = backend.get_events(&eid).await.unwrap();
            assert!(
                events
                    .iter()
                    .any(|e| matches!(e.kind, EventKind::NodeCompleted { .. })),
                "{secs}: {events:?}"
            );
        }
    }

    /// Panics on the first item it runs.
    struct PanicOnce(std::sync::atomic::AtomicBool);

    #[async_trait::async_trait]
    impl NodeExecutor for PanicOnce {
        async fn execute(
            &self,
            item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            if !self.0.swap(true, std::sync::atomic::Ordering::SeqCst) {
                panic!("an executor bug");
            }
            NoopExecutor.execute(item).await
        }
    }

    /// A pool worker whose task panics is started again and takes the next
    /// item. The task used to end for good, so one bad item emptied the pool.
    #[tokio::test]
    async fn a_worker_that_panics_is_started_again() {
        let (backend, first) = backend_with_timeouts(None, None).await;
        let second = ExecutionId::new();
        backend
            .create_execution(sample_execution(&second))
            .await
            .unwrap();
        backend
            .enqueue_work_item(sample_item(&second))
            .await
            .unwrap();
        let pool = crate::pool::WorkerPool::new(Arc::clone(&backend) as Arc<dyn StateBackend>)
            .with_group(crate::pool::WorkerGroupConfig::new(
                "t",
                1,
                vec!["default".into()],
            ))
            .with_executor("tool", Arc::new(PanicOnce(Default::default())));
        let handles = pool.spawn();
        let completed = |events: &[jamjet_state::Event]| {
            events
                .iter()
                .any(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
        };
        let deadline = std::time::Instant::now() + Duration::from_secs(15);
        let mut done = false;
        while std::time::Instant::now() < deadline {
            let a = backend.get_events(&first).await.unwrap();
            let b = backend.get_events(&second).await.unwrap();
            if completed(&a) || completed(&b) {
                done = true;
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        for h in handles {
            h.abort();
        }
        assert!(done, "no item ran after the worker panicked");
    }

    /// Panics on every item it runs.
    struct AlwaysPanics;

    #[async_trait::async_trait]
    impl NodeExecutor for AlwaysPanics {
        async fn execute(
            &self,
            _item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            panic!("a bug every item hits");
        }
    }

    /// The wait before a pool worker is started again doubles from a second
    /// and stops at a minute. It was a second every time.
    #[test]
    fn the_restart_wait_backs_off_to_a_minute() {
        use crate::pool::restart_wait;
        let secs: Vec<u64> = (1..=9).map(|n| restart_wait(n).as_secs()).collect();
        assert_eq!(secs, [1, 2, 4, 8, 16, 32, 60, 60, 60]);
    }

    /// A reservation the same worker left under an older fence (a crash or a
    /// deploy mid-effect) holds the retry back without charging it: the item
    /// is parked until the reservation lapses, then fires once. Giving up let
    /// the lease expire into charged retries, and the node was dead-lettered
    /// minutes before the reservation lapsed.
    #[tokio::test(start_paused = true)]
    async fn a_reservation_left_by_a_crash_parks_the_retry_until_it_lapses() {
        let (backend, eid) = backend_with_timeouts(None, None).await;
        let key = jamjet_state::derive_idempotency_key(backend.as_ref(), &eid, "n1")
            .await
            .unwrap();
        // Older than any lease this item gets from here on, as a crashed
        // attempt's fence is.
        let old_fence = -1;
        let ttl = Duration::from_secs(300);
        assert_eq!(
            backend
                .reserve_tool_effect(&key, &eid, "n1", "test-worker", old_fence, ttl)
                .await
                .unwrap(),
            jamjet_state::ReserveOutcome::Acquired
        );
        let fired = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let worker = Worker::new(
            "test-worker".into(),
            Arc::clone(&backend) as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor(
            "tool",
            Arc::new(CountingSleep(Duration::from_millis(10), fired.clone())),
        );
        // Every 40 s until the reservation's 300 s are up.
        for round in 0..7 {
            let item = backend
                .claim_work_item("test-worker", &["default"])
                .await
                .unwrap()
                .unwrap_or_else(|| panic!("round {round}: nothing to claim"));
            let id = item.id;
            let _ = worker.execute_item(item).await;
            // A lease still held (given up on) expires and is swept.
            let held = backend.get_work_item(id).await.unwrap();
            if held.is_some_and(|wi| wi.worker_id.is_some()) {
                backend.force_lease_expired_for_test(id);
            }
            let swept = backend.reclaim_expired_leases().await.unwrap();
            assert!(swept.exhausted.is_empty(), "round {round}: dead-lettered");
            tokio::time::sleep(Duration::from_secs(40)).await;
        }
        assert_eq!(fired.load(std::sync::atomic::Ordering::SeqCst), 0);
        // The reservation lapses (renewed by its own attempt with no time
        // left), and the next attempt fires once.
        backend
            .reserve_tool_effect(&key, &eid, "n1", "test-worker", old_fence, Duration::ZERO)
            .await
            .unwrap();
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .unwrap();
        worker.execute_item(item).await.unwrap();
        assert_eq!(fired.load(std::sync::atomic::Ordering::SeqCst), 1);
        let events = backend.get_events(&eid).await.unwrap();
        assert!(
            events
                .iter()
                .any(|e| matches!(e.kind, EventKind::NodeCompleted { .. })),
            "{events:?}"
        );
    }

    /// [`CountingSleep`], for a step that acts on nothing outside.
    struct CountingPure(CountingSleep);

    #[async_trait::async_trait]
    impl NodeExecutor for CountingPure {
        fn has_outside_effect(&self) -> bool {
            false
        }

        async fn execute(
            &self,
            item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            self.0.execute(item).await
        }
    }

    /// Run `n1` once while a crashed attempt's 300 s reservation is live, and
    /// `recorded` (if any) shows up as its result 2 s in. How often the step
    /// fired, the outputs its completions carry, and the seconds it took.
    async fn retry_under_a_left_reservation(
        executor: impl FnOnce(CountingSleep) -> Arc<dyn NodeExecutor>,
        recorded: Option<serde_json::Value>,
    ) -> (usize, Vec<serde_json::Value>, u64) {
        let (backend, eid) = backend_with_timeouts(None, None).await;
        retry_on(backend, eid, Duration::from_millis(10), executor, recorded).await
    }

    /// [`retry_under_a_left_reservation`] on `backend`, with a step that runs
    /// for `runs_for`.
    async fn retry_on(
        backend: Arc<InMemoryBackend>,
        eid: ExecutionId,
        runs_for: Duration,
        executor: impl FnOnce(CountingSleep) -> Arc<dyn NodeExecutor>,
        recorded: Option<serde_json::Value>,
    ) -> (usize, Vec<serde_json::Value>, u64) {
        let key = jamjet_state::derive_idempotency_key(backend.as_ref(), &eid, "n1")
            .await
            .unwrap();
        backend
            .reserve_tool_effect(&key, &eid, "n1", "dead", -1, Duration::from_secs(300))
            .await
            .unwrap();
        let fired = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let sleep = CountingSleep(runs_for, fired.clone());
        let worker = make_worker(Arc::clone(&backend)).register_executor("tool", executor(sleep));
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .unwrap();
        if let Some(result) = recorded {
            let backend = Arc::clone(&backend);
            tokio::spawn(async move {
                tokio::time::sleep(Duration::from_secs(2)).await;
                backend.seed_tool_effect_for_test(key, result);
            });
        }
        let started = tokio::time::Instant::now();
        worker.execute_item(item).await.unwrap();
        let took = started.elapsed().as_secs();
        let outputs = backend
            .get_events(&eid)
            .await
            .unwrap()
            .into_iter()
            .filter_map(|e| match e.kind {
                EventKind::NodeCompleted { output, .. } => Some(output),
                _ => None,
            })
            .collect();
        (
            fired.load(std::sync::atomic::Ordering::SeqCst),
            outputs,
            took,
        )
    }

    /// A step that acts on nothing outside does not wait out a reservation a
    /// crashed attempt left: it looks for a result as any step does, then
    /// runs. It waited the full 300 s.
    #[tokio::test(start_paused = true)]
    async fn a_step_without_an_effect_does_not_wait_out_a_dead_reservation() {
        let (fired, outputs, took) =
            retry_under_a_left_reservation(|s| Arc::new(CountingPure(s)), None).await;
        assert_eq!((fired, outputs.len()), (1, 1));
        assert!((10..15).contains(&took), "{took} s");
    }

    /// With no time limit the step renews the reservation while it runs. One
    /// that runs beside a dead attempt's does not own it, and being refused
    /// the renewal is no reason to fail the step.
    #[tokio::test(start_paused = true)]
    async fn a_long_step_without_an_effect_outlasts_a_dead_reservation() {
        let (backend, eid) = backend_with_timeouts(Some(serde_json::json!({})), None).await;
        let (fired, outputs, took) = retry_on(
            backend,
            eid,
            Duration::from_secs(250),
            |s| Arc::new(CountingPure(s)),
            None,
        )
        .await;
        assert_eq!((fired, outputs.len()), (1, 1));
        assert!(took >= 250, "{took} s");
    }

    /// The same step under the same reservation, with an effect: not fired.
    #[tokio::test(start_paused = true)]
    async fn a_step_with_an_effect_still_waits_out_a_dead_reservation() {
        let (fired, outputs, _) = retry_under_a_left_reservation(|s| Arc::new(s), None).await;
        assert_eq!((fired, outputs.len()), (0, 0));
    }

    /// A result the holder records meanwhile is replayed, not run again, for
    /// a step without an effect too.
    #[tokio::test(start_paused = true)]
    async fn a_step_without_an_effect_replays_a_result_that_appears() {
        let recorded = serde_json::json!({ "output": { "by": "the holder" }, "state_patch": {} });
        let (fired, outputs, _) =
            retry_under_a_left_reservation(|s| Arc::new(CountingPure(s)), Some(recorded)).await;
        assert_eq!(fired, 0);
        assert_eq!(outputs, vec![serde_json::json!({ "by": "the holder" })]);
    }

    /// The steps that only read the run say so; the default says otherwise.
    #[test]
    fn the_reading_steps_say_they_have_no_effect() {
        use crate::executors::*;
        let backend: Arc<dyn StateBackend> = Arc::new(InMemoryBackend::new());
        assert!(!ConditionNodeExecutor::new().has_outside_effect());
        assert!(!HumanApprovalExecutor::new(backend).has_outside_effect());
        assert!(!LimitExceededExecutor.has_outside_effect());
        assert!(NoopExecutor.has_outside_effect(), "the default");
    }

    /// Aborting a pool worker's handle stops the worker. It ran in a task of
    /// its own under the handle, which an abort detached, and it went on
    /// claiming.
    #[tokio::test(start_paused = true)]
    async fn an_aborted_pool_worker_claims_nothing_more() {
        let (backend, first) = backend_with_timeouts(None, None).await;
        let pool = crate::pool::WorkerPool::new(Arc::clone(&backend) as Arc<dyn StateBackend>)
            .with_group(crate::pool::WorkerGroupConfig::new(
                "t",
                1,
                vec!["default".into()],
            ))
            .with_executor("tool", Arc::new(NoopExecutor));
        let handles = pool.spawn();
        // Running: it takes the first item.
        for _ in 0..100 {
            let events = backend.get_events(&first).await.unwrap();
            if events
                .iter()
                .any(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        for h in handles {
            h.abort();
            let _ = h.await;
        }
        let second = ExecutionId::new();
        backend
            .create_execution(sample_execution(&second))
            .await
            .unwrap();
        let item = sample_item(&second);
        let id = item.id;
        backend.enqueue_work_item(item).await.unwrap();
        tokio::time::sleep(Duration::from_secs(60)).await;
        let still = backend.get_work_item(id).await.unwrap().unwrap();
        assert!(still.worker_id.is_none(), "claimed after the abort");
    }

    /// A worker that panics on every item stops being started again after a
    /// few panics in a row, waiting longer each time, and does not run the
    /// queue into the dead-letter queue. It was started again after a second,
    /// forever, and took every item to its last attempt.
    #[tokio::test(start_paused = true)]
    async fn a_worker_that_panics_on_every_item_is_not_restarted_forever() {
        let (backend, first) = backend_with_timeouts(None, None).await;
        let mut ids = Vec::new();
        for _ in 0..4 {
            let eid = ExecutionId::new();
            backend
                .create_execution(sample_execution(&eid))
                .await
                .unwrap();
            let item = sample_item(&eid);
            ids.push(item.id);
            backend.enqueue_work_item(item).await.unwrap();
        }
        let _ = (first, ids);
        let pool = crate::pool::WorkerPool::new(Arc::clone(&backend) as Arc<dyn StateBackend>)
            .with_group(crate::pool::WorkerGroupConfig::new(
                "t",
                1,
                vec!["default".into()],
            ))
            .with_executor("tool", Arc::new(AlwaysPanics));
        let handles = pool.spawn();
        let mut dead = 0;
        for _ in 0..6 {
            // Long enough for every restart wait, and for the leases.
            tokio::time::sleep(Duration::from_secs(600)).await;
            for id in backend.work_item_ids_for_test() {
                backend.force_lease_expired_for_test(id);
            }
            dead += backend
                .reclaim_expired_leases()
                .await
                .unwrap()
                .exhausted
                .len();
        }
        let stopped = handles.iter().all(|h| h.is_finished());
        for h in handles {
            h.abort();
        }
        assert!(stopped, "the worker is still being started again");
        assert!(dead < 5, "{dead} of 5 items dead-lettered");
    }

    /// With no time limit, the reservation is renewed only while the lease
    /// is held. Once the lease is lost, renewing kept the key from the item's
    /// next holder until a restart.
    #[tokio::test(start_paused = true)]
    async fn a_dead_heartbeat_stops_the_reservation_renewal() {
        let backend = Arc::new(crate::test_support::FailingGetEvents::failing_renew());
        let eid = ExecutionId::new();
        backend
            .create_execution(sample_execution(&eid))
            .await
            .unwrap();
        let mut ir = minimal_ir_json();
        ir["nodes"]["n1"]["node_timeout_secs"] = serde_json::json!(0);
        backend
            .store_workflow(WorkflowDefinition {
                workflow_id: "test-wf".into(),
                version: "1.0.0".into(),
                ir,
                created_at: Utc::now(),
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        backend.enqueue_work_item(sample_item(&eid)).await.unwrap();
        let worker = Worker::new(
            "test-worker".into(),
            Arc::clone(&backend) as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor("tool", Arc::new(SleepExecutor));
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .unwrap();
        let id = item.id;
        let run = tokio::spawn(async move { worker.execute_item(item).await });
        tokio::time::sleep(Duration::from_secs(1)).await;
        let first = reservation_expiry_in(backend.as_ref(), &eid).await;
        // The heartbeat has given up; then the sweep takes the lease.
        tokio::time::sleep(Duration::from_secs(49)).await;
        backend.inner().force_lease_expired_for_test(id);
        backend.reclaim_expired_leases().await.unwrap();
        tokio::time::sleep(Duration::from_secs(61)).await;
        let second = reservation_expiry_in(backend.as_ref(), &eid).await;
        assert_eq!(first, second, "renewed after the lease was lost");
        run.abort();
    }

    /// Sleeps `0`, then counts one effect.
    struct CountingSleep(Duration, Arc<std::sync::atomic::AtomicUsize>);

    #[async_trait::async_trait]
    impl NodeExecutor for CountingSleep {
        async fn execute(
            &self,
            item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            tokio::time::sleep(self.0).await;
            self.1.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            NoopExecutor.execute(item).await
        }
    }

    /// A node with no limit whose heartbeat gave up, set up to run for
    /// `ran_for`: the backend fails every lease renewal.
    async fn heartbeat_gives_up(
        ran_for: Duration,
    ) -> (
        Arc<crate::test_support::FailingGetEvents>,
        ExecutionId,
        Worker,
        WorkItem,
        Arc<std::sync::atomic::AtomicUsize>,
    ) {
        let backend = Arc::new(crate::test_support::FailingGetEvents::failing_renew());
        let eid = ExecutionId::new();
        backend
            .create_execution(sample_execution(&eid))
            .await
            .unwrap();
        let mut ir = minimal_ir_json();
        ir["nodes"]["n1"]["node_timeout_secs"] = serde_json::json!(0);
        backend
            .store_workflow(WorkflowDefinition {
                workflow_id: "test-wf".into(),
                version: "1.0.0".into(),
                ir,
                created_at: Utc::now(),
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        backend.enqueue_work_item(sample_item(&eid)).await.unwrap();
        let fired = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let worker = Worker::new(
            "test-worker".into(),
            Arc::clone(&backend) as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor("tool", Arc::new(CountingSleep(ran_for, fired.clone())));
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .unwrap();
        (backend, eid, worker, item, fired)
    }

    fn failed_for_good(events: &[jamjet_state::Event]) -> bool {
        events.iter().any(|e| {
            matches!(
                e.kind,
                EventKind::NodeFailed {
                    retryable: false,
                    ..
                }
            )
        })
    }

    /// Once the lease is lost the effect is abandoned, not waited on: the
    /// reservation lapses and the item's next holder fires it, so a fire that
    /// ran on would make two. The renewal used to stop and wait while the
    /// first fire carried on. Nothing terminal is recorded: the sweep retries
    /// the item. A `NodeFailed { retryable: false }` used to land while the
    /// fence still passed.
    #[tokio::test(start_paused = true)]
    async fn a_lost_lease_abandons_the_effect() {
        let ran_for = Worker::RESERVATION_TTL;
        let (backend, eid, worker, item, fired) = heartbeat_gives_up(ran_for).await;
        let id = item.id;
        let started = tokio::time::Instant::now();
        let run = tokio::spawn(async move { worker.execute_item(item).await });
        // The heartbeat has given up; then the sweep takes the lease.
        tokio::time::sleep(Duration::from_secs(50)).await;
        backend.inner().force_lease_expired_for_test(id);
        backend.reclaim_expired_leases().await.unwrap();
        let _ = run.await.unwrap();
        assert!(
            started.elapsed() < ran_for,
            "waited {:?} for a fire whose lease was lost",
            started.elapsed()
        );
        tokio::time::sleep(ran_for * 2).await;
        assert_eq!(
            fired.load(std::sync::atomic::Ordering::SeqCst),
            0,
            "the first fire ran on after its lease was lost"
        );
        let events = backend.recorded(&eid).await;
        assert!(!failed_for_good(&events), "{events:?}");
    }

    /// A heartbeat that gave up on a busy database, while the lease is still
    /// held, does not end the node: it is started again and the node runs to
    /// its end. It used to be failed for good, with a message saying the
    /// lease was lost.
    #[tokio::test(start_paused = true)]
    async fn a_busy_database_does_not_fail_the_node() {
        let ran_for = Worker::RESERVATION_TTL;
        let (backend, eid, worker, item, fired) = heartbeat_gives_up(ran_for).await;
        let _ = worker.execute_item(item).await;
        assert_eq!(fired.load(std::sync::atomic::Ordering::SeqCst), 1);
        let events = backend.recorded(&eid).await;
        assert!(!failed_for_good(&events), "{events:?}");
        assert!(
            events
                .iter()
                .any(|e| matches!(e.kind, EventKind::NodeCompleted { .. })),
            "{events:?}"
        );
    }

    /// A renewal that fails with anything but a lost fence is retried, three
    /// times with backoff, before the heartbeat gives up. One busy database
    /// used to end it.
    #[tokio::test(start_paused = true)]
    async fn a_heartbeat_retries_a_transient_error_before_giving_up() {
        let backend = Arc::new(crate::test_support::FailingGetEvents::failing_renew());
        let heartbeat = crate::heartbeat::spawn_heartbeat(
            Arc::clone(&backend) as Arc<dyn StateBackend>,
            Uuid::new_v4(),
            "w".into(),
            1,
            Duration::from_secs(10),
        );
        tokio::time::sleep(Duration::from_secs(60)).await;
        assert!(heartbeat.is_finished());
        assert_eq!(
            backend.renewals.load(std::sync::atomic::Ordering::SeqCst),
            4,
            "one renewal and three retries"
        );
    }

    /// Takes `0` to run each item.
    struct SlowExecutor(Duration);

    #[async_trait::async_trait]
    impl NodeExecutor for SlowExecutor {
        async fn execute(
            &self,
            item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            tokio::time::sleep(self.0).await;
            NoopExecutor.execute(item).await
        }
    }

    /// Shutdown lets the item in hand finish and claims nothing more. The
    /// workers were detached tasks and the server stopped only on Ctrl-C, so
    /// SIGTERM killed whatever was running.
    #[tokio::test(start_paused = true)]
    async fn shutdown_finishes_the_item_in_hand_and_claims_no_more() {
        let (backend, eid) = backend_with_timeouts(Some(serde_json::json!({})), None).await;
        // A second item for the same run, waiting behind the first.
        let mut second = sample_item(&eid);
        second.node_id = "n1".into();
        backend.enqueue_work_item(second).await.unwrap();

        let (trigger, shutdown) = crate::shutdown::shutdown();
        let handles = crate::pool::WorkerPool::new(backend.clone() as Arc<dyn StateBackend>)
            .with_group(crate::pool::WorkerGroupConfig::new(
                "w",
                1,
                vec!["default".into()],
            ))
            .with_executor("tool", Arc::new(SlowExecutor(Duration::from_secs(10))))
            .with_shutdown(shutdown)
            .spawn();

        let started = |events: &[jamjet_state::Event]| {
            events
                .iter()
                .filter(|e| matches!(e.kind, EventKind::NodeStarted { .. }))
                .count()
        };
        while started(&backend.get_events(&eid).await.unwrap()) == 0 {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        let left = trigger.stop_and_drain(Duration::from_secs(60)).await;
        assert_eq!(left, 0, "the worker drained within the grace period");
        for h in handles {
            h.await.unwrap();
        }
        let events = backend.get_events(&eid).await.unwrap();
        assert_eq!(started(&events), 1, "nothing is claimed after shutdown");
        assert_eq!(
            events
                .iter()
                .filter(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
                .count(),
            1,
            "the item in hand completed"
        );
    }

    /// The grace period bounds the wait: a worker still busy when it ends is
    /// reported, not waited for.
    #[tokio::test(start_paused = true)]
    async fn shutdown_reports_a_worker_still_busy_after_the_grace_period() {
        let (backend, eid) = backend_with_timeouts(Some(serde_json::json!({})), None).await;
        let (trigger, shutdown) = crate::shutdown::shutdown();
        let _handles = crate::pool::WorkerPool::new(backend.clone() as Arc<dyn StateBackend>)
            .with_group(crate::pool::WorkerGroupConfig::new(
                "w",
                1,
                vec!["default".into()],
            ))
            .with_executor("tool", Arc::new(SlowExecutor(Duration::from_secs(600))))
            .with_shutdown(shutdown)
            .spawn();
        while !backend
            .get_events(&eid)
            .await
            .unwrap()
            .iter()
            .any(|e| matches!(e.kind, EventKind::NodeStarted { .. }))
        {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        assert_eq!(trigger.stop_and_drain(Duration::from_secs(5)).await, 1);
    }

    /// An early `?` return after the heartbeat started must stop it. A bare
    /// `JoinHandle` detached its task on drop, so the lease was renewed
    /// forever and the item could never be reclaimed.
    #[tokio::test(start_paused = true)]
    async fn an_early_error_return_stops_the_heartbeat() {
        use crate::test_support::FailingGetEvents;
        use std::sync::atomic::Ordering;
        // `count_node_completions` fails, so deriving the idempotency key
        // returns early with `?`.
        let backend = Arc::new(FailingGetEvents::failing_step_count());
        let eid = ExecutionId::new();
        backend
            .create_execution(sample_execution(&eid))
            .await
            .unwrap();
        backend
            .store_workflow(WorkflowDefinition {
                workflow_id: "test-wf".into(),
                version: "1.0.0".into(),
                ir: minimal_ir_json(),
                created_at: Utc::now(),
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        backend.enqueue_work_item(sample_item(&eid)).await.unwrap();
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor("tool", Arc::new(NoopExecutor));
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("claimable");
        assert!(
            worker.execute_item(item).await.is_err(),
            "the key cannot be derived"
        );
        // Let any heartbeat that is still alive tick a few times.
        tokio::time::sleep(Duration::from_millis(10)).await;
        let at_return = backend.renewals.load(Ordering::SeqCst);
        tokio::time::sleep(Duration::from_secs(120)).await;
        assert_eq!(
            backend.renewals.load(Ordering::SeqCst),
            at_return,
            "the heartbeat kept renewing after execute_item returned"
        );
    }

    /// A node of a kind this worker has no executor for fails, terminally,
    /// and never completes. Until 2026-11 the worker completed it with an
    /// empty output ("No executor; using stub"), so a `human_approval` node
    /// passed unapproved and a `tool` node reported success without running.
    #[tokio::test]
    async fn a_node_with_no_executor_fails_and_never_completes() {
        let (backend, eid) = setup_backend().await;
        let worker = make_worker(Arc::clone(&backend));
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");
        worker.execute_item(item).await.unwrap();

        let events = backend.get_events(&eid).await.unwrap();
        assert!(
            !events
                .iter()
                .any(|e| matches!(e.kind, EventKind::NodeCompleted { .. })),
            "a node nothing ran must not complete: {events:#?}"
        );
        let failed: Vec<(&str, bool)> = events
            .iter()
            .filter_map(|e| match &e.kind {
                EventKind::NodeFailed {
                    error, retryable, ..
                } => Some((error.as_str(), *retryable)),
                _ => None,
            })
            .collect();
        assert_eq!(failed, vec![("no executor for node kind tool", false)]);
    }

    // ── Tests ─────────────────────────────────────────────────────────────────

    /// Happy path: the worker routes completion through `commit_node_terminal`
    /// (fenced), producing exactly one `NodeCompleted` event.
    ///
    /// Note: this test checks that a single NodeCompleted is emitted; it is NOT
    /// the fence-bypass guard. The old unfenced path (`complete_work_item` +
    /// `append_event`) also emitted exactly one NodeCompleted, so reverting to
    /// it would not break this assertion. The real fence-bypass guard is
    /// `zombie_commit_is_rejected_emits_no_node_completed`, which exercises the
    /// stale-fence rejection path.
    #[tokio::test]
    async fn happy_path_emits_exactly_one_node_completed() {
        let (backend, eid) = setup_backend().await;
        let worker =
            make_worker(Arc::clone(&backend)).register_executor("tool", Arc::new(NoopExecutor));

        // Claim the item so we have a valid leased item to pass to execute_item.
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");

        // execute_item is private but accessible from this child module.
        worker.execute_item(item).await.unwrap();

        let events = backend.get_events(&eid).await.unwrap();
        let completed_count = events
            .iter()
            .filter(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
            .count();
        assert_eq!(
            completed_count, 1,
            "expected exactly one NodeCompleted event; got {completed_count}"
        );
    }

    // ── Spans stay on the thread that entered them ───────────────────────────

    /// Tells where each span is entered and left, without a registry: a span
    /// entered on one thread and left on another is the shape that leaves a
    /// closed span on the first thread's stack.
    #[derive(Default)]
    struct SpanThreads(Arc<SpanThreadsLog>);

    #[derive(Default)]
    struct SpanThreadsLog {
        next: std::sync::atomic::AtomicU64,
        /// How many times each span is entered on each thread right now.
        inside: std::sync::Mutex<HashMap<(u64, std::thread::ThreadId), usize>>,
        /// Each exit that did not match an enter on the same thread, and each
        /// enter that was never left.
        strays: std::sync::Mutex<Vec<String>>,
    }

    impl tracing::Subscriber for SpanThreads {
        fn enabled(&self, _: &tracing::Metadata<'_>) -> bool {
            true
        }
        fn new_span(&self, _: &tracing::span::Attributes<'_>) -> tracing::span::Id {
            let n = self
                .0
                .next
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            tracing::span::Id::from_u64(n + 1)
        }
        fn record(&self, _: &tracing::span::Id, _: &tracing::span::Record<'_>) {}
        fn record_follows_from(&self, _: &tracing::span::Id, _: &tracing::span::Id) {}
        fn event(&self, _: &tracing::Event<'_>) {}
        fn enter(&self, id: &tracing::span::Id) {
            let at = (id.into_u64(), std::thread::current().id());
            *self.0.inside.lock().unwrap().entry(at).or_default() += 1;
        }
        fn exit(&self, id: &tracing::span::Id) {
            let at = (id.into_u64(), std::thread::current().id());
            let mut inside = self.0.inside.lock().unwrap();
            match inside.get_mut(&at) {
                Some(n) if *n > 1 => *n -= 1,
                Some(_) => {
                    inside.remove(&at);
                }
                None => self.0.strays.lock().unwrap().push(format!(
                    "span {} left on {:?}, which did not enter it",
                    at.0, at.1
                )),
            }
        }
    }

    /// Yields many times, so a task that holds a span across the wait is moved
    /// between threads by the runtime.
    struct YieldingExecutor;

    #[async_trait::async_trait]
    impl NodeExecutor for YieldingExecutor {
        async fn execute(
            &self,
            item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            for _ in 0..200 {
                tokio::task::yield_now().await;
            }
            NoopExecutor.execute(item).await
        }
    }

    /// The node's span is entered by the future at each poll, never by a guard
    /// that outlives one. A guard held across an `.await` is entered on one
    /// thread and left on another when the runtime moves the task, which leaves
    /// a stale span on the first thread: with tracing-subscriber 0.3.21 and
    /// later, that thread panics when it next asks for the current span, in
    /// whatever request it is serving.
    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    async fn a_node_span_is_left_on_the_thread_that_entered_it() {
        use tracing::instrument::WithSubscriber;

        let subscriber = SpanThreads::default();
        let log = Arc::clone(&subscriber.0);
        let dispatch = tracing::Dispatch::new(subscriber);

        let mut runs = Vec::new();
        for _ in 0..32 {
            let (backend, _) = setup_backend().await;
            let worker = make_worker(Arc::clone(&backend))
                .register_executor("tool", Arc::new(YieldingExecutor));
            let item = backend
                .claim_work_item("test-worker", &["default"])
                .await
                .unwrap()
                .expect("item must be claimable");
            runs.push(tokio::spawn(
                async move { worker.execute_item(item).await }.with_subscriber(dispatch.clone()),
            ));
        }
        for run in runs {
            run.await.unwrap().unwrap();
        }

        let mut strays = log.strays.lock().unwrap().clone();
        strays.extend(
            log.inside
                .lock()
                .unwrap()
                .keys()
                .map(|(id, thread)| format!("span {id} still entered on {thread:?}")),
        );
        assert!(
            strays.is_empty(),
            "{} spans were not left where they were entered, such as: {}",
            strays.len(),
            strays.first().unwrap()
        );
    }

    // ── Failure-path executor stub ────────────────────────────────────────────

    /// A stub executor that always returns an error.  Used to drive the
    /// `Err(error)` arm inside `execute_item`, which must emit exactly one
    /// `NodeFailed` event via the fenced `commit_node_terminal` path.
    struct FailingExecutor;

    #[async_trait::async_trait]
    impl NodeExecutor for FailingExecutor {
        async fn execute(
            &self,
            _item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            Err("boom".into())
        }
    }

    /// Failure path: when the executor returns `Err`, `execute_item` must emit
    /// exactly one `NodeFailed` event through the fenced `commit_node_terminal`
    /// path and return `Ok(())` (node failure is not a worker error).
    #[tokio::test]
    async fn failure_path_emits_exactly_one_node_failed() {
        let (backend, eid) = setup_backend().await;
        // Register a failing executor for "tool" — the kind_tag of the node in
        // minimal_ir_json. This drives the Err(error) arm in execute_item.
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor("tool", Arc::new(FailingExecutor));

        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");

        // execute_item returns Ok(()) even when the node fails — node failure is
        // surfaced as a NodeFailed event, not a worker-level error.
        worker.execute_item(item).await.unwrap();

        let events = backend.get_events(&eid).await.unwrap();
        let failed_count = events
            .iter()
            .filter(|e| matches!(e.kind, EventKind::NodeFailed { .. }))
            .count();
        assert_eq!(
            failed_count, 1,
            "expected exactly one NodeFailed event; got {failed_count}"
        );
    }

    /// After a successful node completion the worker must write a per-turn
    /// snapshot through `commit_turn`.  The snapshot must (a) record the
    /// just-completed node in `completed_nodes` and (b) carry the real
    /// `at_sequence` assigned to the `NodeCompleted` event.
    #[tokio::test]
    async fn success_writes_snapshot_with_completed_node() {
        let (backend, eid) = setup_backend().await;
        let worker =
            make_worker(Arc::clone(&backend)).register_executor("tool", Arc::new(NoopExecutor));

        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");

        worker.execute_item(item).await.unwrap();

        // Snapshot must exist.
        let snap = backend
            .latest_snapshot(&eid)
            .await
            .unwrap()
            .expect("snapshot must be Some after successful node completion");

        // n1 must appear in completed_nodes.
        assert!(
            snap.completed_nodes.contains_key("n1"),
            "snapshot must record n1 in completed_nodes; got {:?}",
            snap.completed_nodes.keys().collect::<Vec<_>>()
        );

        // at_sequence must match the NodeCompleted event's sequence.
        let events = backend.get_events(&eid).await.unwrap();
        let completed_seq = events
            .iter()
            .find(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
            .map(|e| e.sequence)
            .expect("NodeCompleted event must exist");
        assert_eq!(
            snap.at_sequence, completed_seq,
            "snapshot.at_sequence must equal the NodeCompleted event's sequence"
        );
    }

    /// Zombie path: a worker holding a stale fence (F1) tries to commit after
    /// the lease was stolen (the item now carries fence F2). The fenced
    /// `commit_node_terminal` must reject the zombie's write with FenceLost;
    /// the worker abandons quietly and emits zero `NodeCompleted` events.
    ///
    /// This is the key fence-bypass guard: even if two workers race to complete
    /// the same work item, only one can commit — the one whose fence matches the
    /// current lease. The zombie returns `Ok(())` (silent abandon) rather than
    /// double-writing.
    #[tokio::test]
    async fn zombie_commit_is_rejected_emits_no_node_completed() {
        let (backend, eid) = setup_backend().await;
        let worker = make_worker(Arc::clone(&backend));

        // Worker A claims the item and gets fence F1.
        let item_a = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");
        let f1 = item_a.lease_fence;
        assert!(f1 > 0, "fence must be non-zero after claim");

        // Steal the lease: it lapses, and the next claim poll re-queues the
        // item with a bumped epoch. (This used `fail_work_item`, which on
        // memory only freed the item; it now settles it, as on SQLite.)
        backend.force_lease_expired_for_test(item_a.id);

        // Worker B claims and gets fence F2 > F1.
        let item_b = backend
            .claim_work_item("worker-B", &["default"])
            .await
            .unwrap()
            .expect("item must be re-claimable after fail");
        assert!(item_b.lease_fence > f1, "F2 must be > F1");

        // Drive Worker A's completion with the stale item (fence F1).
        // The fenced commit must detect the mismatch and return Ok(()) quietly.
        let result = worker.execute_item(item_a).await;
        assert!(
            result.is_ok(),
            "zombie execute_item must not propagate FenceLost as error"
        );

        // No NodeCompleted event must have been written by the zombie.
        let events = backend.get_events(&eid).await.unwrap();
        let completed_count = events
            .iter()
            .filter(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
            .count();
        assert_eq!(
            completed_count, 0,
            "zombie must not emit NodeCompleted; got {completed_count}"
        );
    }

    // ── Replay executor ───────────────────────────────────────────────────────

    /// Executor that records whether it was called. Used to assert the replay
    /// path skips executor invocation entirely.
    struct TrackingExecutor {
        was_called: Arc<std::sync::atomic::AtomicBool>,
    }

    #[async_trait::async_trait]
    impl NodeExecutor for TrackingExecutor {
        async fn execute(
            &self,
            _item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            self.was_called
                .store(true, std::sync::atomic::Ordering::SeqCst);
            Err("TrackingExecutor fired — replay must prevent this".into())
        }
    }

    /// Replay path: when a tool_effect is already recorded for the computed
    /// idempotency key, the worker must skip the executor, reconstruct the
    /// ExecutionResult from the cached record, and emit NodeCompleted with the
    /// replayed output.
    ///
    /// Construction: we pre-seed the backend's idempotency cache with the key
    /// that the worker will compute for this execution+node at step=0 (one
    /// NodeStarted event in the log after the worker emits it → count=1 →
    /// step=0). A TrackingExecutor registered for "tool" asserts it is never
    /// invoked.
    #[tokio::test]
    async fn replay_skips_executor_when_result_recorded() {
        use jamjet_state::content_hash;

        let (backend, eid) = setup_backend().await;

        // Compute the key that the worker will derive at step=0.
        // At key-computation time no NodeCompleted for n1 exists in the log,
        // so NodeCompleted count = 0 → step = 0.
        // The execution was seeded with current_state = {} in setup_backend.
        let input_hash = content_hash(&serde_json::json!({}));
        let expected_key = content_hash(&serde_json::json!({
            "run": eid.to_string(),
            "segment": 0,
            "step": 0u64,
            "node": "n1",
            "input": input_hash,
        }));

        // Pre-seed the idempotency cache with a known output for that key.
        let seeded_output = serde_json::json!({"answer": 42});
        backend.seed_tool_effect_for_test(
            expected_key.clone(),
            serde_json::json!({
                "output": seeded_output,
                "state_patch": serde_json::json!({}),
                "duration_ms": 7u64,
                "gen_ai_system": serde_json::Value::Null,
                "gen_ai_model": serde_json::Value::Null,
                "input_tokens": serde_json::Value::Null,
                "output_tokens": serde_json::Value::Null,
                "finish_reason": serde_json::Value::Null,
            }),
        );

        // Register a tracking executor for the "tool" kind. If the replay path
        // is missing, execute() will be called and set was_called=true.
        let was_called = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor(
            "tool",
            Arc::new(TrackingExecutor {
                was_called: Arc::clone(&was_called),
            }),
        );

        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");

        // Run: replay path must take over; executor must not be called.
        worker.execute_item(item).await.unwrap();

        assert!(
            !was_called.load(std::sync::atomic::Ordering::SeqCst),
            "executor must not be called when a recorded result exists"
        );

        // The replayed output must appear in the NodeCompleted event.
        let events = backend.get_events(&eid).await.unwrap();
        let completed = events
            .iter()
            .find(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
            .expect("NodeCompleted must be emitted even on replay");
        if let EventKind::NodeCompleted { output, .. } = &completed.kind {
            assert_eq!(
                output, &seeded_output,
                "replayed output must match the seeded record"
            );
        }
    }

    // ── Retry-After clamp ────────────────────────────────────────────────────

    /// Verify that `MAX_RETRY_AFTER_SECS` bounds a u64::MAX value so the chrono
    /// cast is always safe and the resulting timestamp is in the future.
    #[test]
    fn capped_retry_after_clamps_huge_value() {
        let huge: u64 = u64::MAX;
        let capped = huge.min(MAX_RETRY_AFTER_SECS);
        assert_eq!(capped, MAX_RETRY_AFTER_SECS);
        // Safe to cast — 3600 << i64::MAX.
        let duration = chrono::Duration::seconds(capped as i64);
        let ts = chrono::Utc::now() + duration;
        let now = chrono::Utc::now();
        assert!(ts > now, "parked timestamp must be in the future");
    }

    // ── Rate-limit executor ───────────────────────────────────────────────────

    /// A stub executor that always returns `ExecutorError::RateLimited`. Used to
    /// drive the park path and the max-attempts exhaustion path.
    struct RateLimitingExecutor {
        retry_after_secs: u64,
    }

    #[async_trait::async_trait]
    impl NodeExecutor for RateLimitingExecutor {
        async fn execute(
            &self,
            _item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            Err(ExecutorError::RateLimited {
                retry_after_secs: self.retry_after_secs,
            })
        }
    }

    /// Park path: when the executor returns `RateLimited` and `attempt + 1 < max_attempts`,
    /// the worker must:
    /// 1. Emit exactly one `NodeParked` event (non-terminal — no commit_turn).
    /// 2. Reset the work item to pending via `park_work_item` with incremented attempt.
    /// 3. NOT emit `NodeFailed` or `NodeCompleted`.
    ///
    /// The in-memory backend does not enforce the `retry_after` not-before window,
    /// so the item is immediately re-claimable in this test.
    /// A parked node gives its idempotency key back.
    ///
    /// Asserted at the WORKER level on purpose: the backend-level release tests
    /// exercise `release_tool_reservation` directly, so a regression that removed
    /// or misplaced the call in `execute_item` would leave them all green while
    /// the key stayed held for the whole five-minute TTL.
    ///
    /// Verified by taking the key afterwards as a DIFFERENT worker — the holder
    /// could re-take it either way, since reservations are reentrant, so
    /// re-reserving as the same worker would prove nothing.
    #[tokio::test]
    async fn parking_releases_the_idempotency_key() {
        let (backend, eid) = setup_backend().await;
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor(
            "tool",
            Arc::new(RateLimitingExecutor {
                retry_after_secs: 5,
            }),
        );

        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");
        worker.execute_item(item).await.unwrap();

        // The park happened...
        assert!(
            backend
                .get_events(&eid)
                .await
                .unwrap()
                .iter()
                .any(|e| matches!(e.kind, EventKind::NodeParked { .. })),
            "precondition: the node must have parked"
        );

        // ...and it left no reservation standing. Reconstruct the key the worker
        // computed: content_hash({run, segment, step, node, input_hash}) with
        // step = 0, since a parked node never completed.
        let current_state = backend
            .get_execution(&eid)
            .await
            .unwrap()
            .map(|e| e.current_state)
            .unwrap_or_else(|| serde_json::json!({}));
        let key = jamjet_state::content_hash(&serde_json::json!({
            "run": eid.to_string(),
            "segment": 0,
            "step": 0,
            "node": "n1",
            // The field is "input", not "input_hash" — see the key construction
            // in `execute_item`. Getting it wrong here does not fail loudly: it
            // reserves a key nobody ever took, so the assertion below passes for
            // the wrong reason. This test was briefly doing exactly that.
            "input": jamjet_state::content_hash(&current_state),
        }));

        assert_eq!(
            backend
                .reserve_tool_effect(
                    &key,
                    &eid,
                    "n1",
                    "another-worker",
                    99,
                    std::time::Duration::from_secs(300)
                )
                .await
                .unwrap(),
            jamjet_state::ReserveOutcome::Acquired,
            "a parked node must release its key — another worker had to wait out \
             the whole TTL for work nobody was doing"
        );
    }

    #[tokio::test]
    async fn park_on_rate_limit_under_max_attempts() {
        let (backend, eid) = setup_backend().await; // item: attempt=0, max_attempts=3
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor(
            "tool",
            Arc::new(RateLimitingExecutor {
                retry_after_secs: 5,
            }),
        );

        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");

        worker.execute_item(item).await.unwrap();

        let events = backend.get_events(&eid).await.unwrap();

        // Must emit exactly one NodeParked event.
        let parked_count = events
            .iter()
            .filter(|e| matches!(e.kind, EventKind::NodeParked { .. }))
            .count();
        assert_eq!(
            parked_count, 1,
            "expected exactly one NodeParked event; got {parked_count}"
        );

        // Must NOT emit NodeFailed.
        let failed_count = events
            .iter()
            .filter(|e| matches!(e.kind, EventKind::NodeFailed { .. }))
            .count();
        assert_eq!(
            failed_count, 0,
            "NodeFailed must not be emitted for a parked item; got {failed_count}"
        );

        // Must NOT emit NodeCompleted.
        let completed_count = events
            .iter()
            .filter(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
            .count();
        assert_eq!(
            completed_count, 0,
            "NodeCompleted must not be emitted for a parked item; got {completed_count}"
        );

        // NodeParked must carry the incremented attempt and a future RFC3339 retry_after.
        let parked_event = events
            .iter()
            .find(|e| matches!(e.kind, EventKind::NodeParked { .. }))
            .unwrap();
        if let EventKind::NodeParked {
            node_id,
            attempt,
            retry_after,
        } = &parked_event.kind
        {
            assert_eq!(node_id, "n1", "NodeParked.node_id must be n1");
            assert_eq!(*attempt, 1, "NodeParked.attempt must be next_attempt (1)");
            // retry_after must parse as RFC3339 and be in the future.
            let ra = chrono::DateTime::parse_from_rfc3339(retry_after)
                .expect("retry_after must be valid RFC3339");
            assert!(
                ra > Utc::now(),
                "retry_after must be in the future; got {retry_after}"
            );
        }

        // Work item must be re-claimable with incremented attempt (the in-memory
        // backend does not enforce the not-before window, so the item is
        // immediately claimable for test purposes).
        let re_claimed = backend
            .claim_work_item("worker-2", &["default"])
            .await
            .unwrap();
        assert!(
            re_claimed.is_some(),
            "work item must be re-claimable after park"
        );
        assert_eq!(
            re_claimed.unwrap().attempt,
            1,
            "re-claimed item must have attempt=1 after park"
        );
    }

    /// Exhaustion path: when the executor returns `RateLimited` and
    /// `attempt + 1 >= max_attempts`, the worker must emit a terminal
    /// `NodeFailed { retryable: false }` via `commit_turn` and must NOT park
    /// the item.
    #[tokio::test]
    async fn rate_limit_fails_terminally_at_max_attempts() {
        let backend = Arc::new(InMemoryBackend::new());
        let eid = ExecutionId::new();
        backend
            .create_execution(sample_execution(&eid))
            .await
            .unwrap();
        backend
            .store_workflow(jamjet_state::backend::WorkflowDefinition {
                workflow_id: "test-wf".into(),
                version: "1.0.0".into(),
                ir: minimal_ir_json(),
                created_at: Utc::now(),
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        // Item at attempt=2: next_attempt=3 >= max_attempts=3 → terminal.
        backend
            .enqueue_work_item(jamjet_state::backend::WorkItem {
                id: Uuid::new_v4(),
                execution_id: eid.clone(),
                node_id: "n1".into(),
                queue_type: "default".into(),
                payload: serde_json::json!({
                    "workflow_id": "test-wf",
                    "workflow_version": "1.0.0"
                }),
                attempt: 2,
                max_attempts: 3,
                created_at: Utc::now(),
                lease_expires_at: None,
                worker_id: None,
                tenant_id: "default".into(),
                lease_fence: 0,
            })
            .await
            .unwrap();

        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor(
            "tool",
            Arc::new(RateLimitingExecutor {
                retry_after_secs: 5,
            }),
        );

        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");

        worker.execute_item(item).await.unwrap();

        let events = backend.get_events(&eid).await.unwrap();

        // Must emit exactly one NodeFailed with retryable=false.
        let failed = events
            .iter()
            .find(|e| matches!(e.kind, EventKind::NodeFailed { .. }))
            .expect("NodeFailed must be emitted at max attempts");
        if let EventKind::NodeFailed { retryable, .. } = &failed.kind {
            assert!(
                !retryable,
                "NodeFailed must have retryable=false at max attempts"
            );
        }

        // Must NOT emit NodeParked.
        let parked_count = events
            .iter()
            .filter(|e| matches!(e.kind, EventKind::NodeParked { .. }))
            .count();
        assert_eq!(
            parked_count, 0,
            "NodeParked must not be emitted at max attempts; got {parked_count}"
        );

        // Must NOT emit NodeCompleted.
        let completed_count = events
            .iter()
            .filter(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
            .count();
        assert_eq!(
            completed_count, 0,
            "NodeCompleted must not be emitted at max attempts; got {completed_count}"
        );
    }

    /// Record-replay exactly-once: pre-seed the idempotency cache for the step=0
    /// key (simulating a crash after the effect was recorded but before
    /// NodeCompleted was committed). Re-run the node with a counting executor.
    /// The counter must stay at 0 (replay path — zero outbound calls).
    /// The output emitted in NodeCompleted must match the cached record, not
    /// what the executor would have returned.
    #[tokio::test]
    async fn record_replay_zero_outbound_calls() {
        use std::sync::atomic::{AtomicU32, Ordering};

        struct CountingExecutor {
            count: Arc<AtomicU32>,
        }

        #[async_trait::async_trait]
        impl NodeExecutor for CountingExecutor {
            async fn execute(
                &self,
                _item: &jamjet_state::backend::WorkItem,
            ) -> Result<ExecutionResult, ExecutorError> {
                self.count.fetch_add(1, Ordering::SeqCst);
                Ok(ExecutionResult {
                    output: serde_json::json!({"fresh": true}),
                    state_patch: serde_json::json!({}),
                    duration_ms: 1,
                    gen_ai_system: None,
                    gen_ai_model: None,
                    input_tokens: None,
                    output_tokens: None,
                    finish_reason: None,
                    cost_usd: None,
                })
            }
        }

        use jamjet_state::content_hash;

        let (backend, eid) = setup_backend().await;

        // Compute the idempotency key for step=0: no NodeCompleted events exist yet.
        // current_state = {} as seeded in setup_backend.
        let input_hash = content_hash(&serde_json::json!({}));
        let expected_key = content_hash(&serde_json::json!({
            "run": eid.to_string(),
            "segment": 0,
            "step": 0u64,
            "node": "n1",
            "input": input_hash,
        }));

        // Simulate: executor ran and its result was recorded in the idempotency
        // cache, but NodeCompleted was never committed (crash before commit_turn).
        let recorded_output = serde_json::json!({"cached": true});
        backend.seed_tool_effect_for_test(
            expected_key,
            serde_json::json!({
                "output": recorded_output,
                "state_patch": serde_json::json!({}),
                "duration_ms": 5u64,
                "gen_ai_system": serde_json::Value::Null,
                "gen_ai_model": serde_json::Value::Null,
                "input_tokens": serde_json::Value::Null,
                "output_tokens": serde_json::Value::Null,
                "finish_reason": serde_json::Value::Null,
            }),
        );

        let call_count = Arc::new(AtomicU32::new(0));
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor(
            "tool",
            Arc::new(CountingExecutor {
                count: Arc::clone(&call_count),
            }),
        );

        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");

        worker.execute_item(item).await.unwrap();

        assert_eq!(
            call_count.load(Ordering::SeqCst),
            0,
            "executor must not be called when a cached result exists (exactly-once replay)"
        );

        // NodeCompleted must carry the cached output, not the executor's output.
        let events = backend.get_events(&eid).await.unwrap();
        let completed = events
            .iter()
            .find(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
            .expect("NodeCompleted must be emitted even on replay");
        if let EventKind::NodeCompleted { output, .. } = &completed.kind {
            assert_eq!(
                output, &recorded_output,
                "replayed output must match the cached record"
            );
        }
    }

    // ── Task 2f-4: exhaustion boundary complement ─────────────────────────────

    /// Penultimate-attempt boundary: when the executor returns `RateLimited` at
    /// the last attempt index that is still BELOW `max_attempts`, the worker must
    /// park (not fail terminally).
    ///
    /// Complements the two existing exhaustion tests:
    ///   - `park_on_rate_limit_under_max_attempts` uses attempt=0 (far from the boundary).
    ///   - `rate_limit_fails_terminally_at_max_attempts` uses attempt=2 (max_attempts-1 → fails).
    ///
    /// Here we use attempt=1, max_attempts=3 so next_attempt=2, which satisfies
    /// `2 < 3` → parks.  This covers the off-by-one: the penultimate attempt must
    /// produce a `NodeParked` event, NOT a terminal `NodeFailed`.
    #[tokio::test]
    async fn rate_limit_parks_at_penultimate_attempt() {
        let backend = Arc::new(InMemoryBackend::new());
        let eid = ExecutionId::new();
        backend
            .create_execution(sample_execution(&eid))
            .await
            .unwrap();
        backend
            .store_workflow(jamjet_state::backend::WorkflowDefinition {
                workflow_id: "test-wf".into(),
                version: "1.0.0".into(),
                ir: minimal_ir_json(),
                created_at: Utc::now(),
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        // attempt=1 (penultimate), max_attempts=3: next_attempt=2 < 3 → parks.
        backend
            .enqueue_work_item(jamjet_state::backend::WorkItem {
                id: Uuid::new_v4(),
                execution_id: eid.clone(),
                node_id: "n1".into(),
                queue_type: "default".into(),
                payload: serde_json::json!({
                    "workflow_id": "test-wf",
                    "workflow_version": "1.0.0"
                }),
                attempt: 1,
                max_attempts: 3,
                created_at: Utc::now(),
                lease_expires_at: None,
                worker_id: None,
                tenant_id: "default".into(),
                lease_fence: 0,
            })
            .await
            .unwrap();

        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor(
            "tool",
            Arc::new(RateLimitingExecutor {
                retry_after_secs: 30,
            }),
        );

        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");

        worker.execute_item(item).await.unwrap();

        let events = backend.get_events(&eid).await.unwrap();

        // Must emit exactly one NodeParked (not NodeFailed) at the penultimate attempt.
        let parked_count = events
            .iter()
            .filter(|e| matches!(e.kind, EventKind::NodeParked { .. }))
            .count();
        assert_eq!(
            parked_count, 1,
            "penultimate attempt must emit NodeParked, not NodeFailed; got {parked_count}"
        );

        // Must NOT emit NodeFailed.
        let failed_count = events
            .iter()
            .filter(|e| matches!(e.kind, EventKind::NodeFailed { .. }))
            .count();
        assert_eq!(
            failed_count, 0,
            "penultimate attempt must NOT emit NodeFailed; got {failed_count}"
        );

        // NodeParked must carry attempt=2 (next_attempt after attempt=1).
        let parked_event = events
            .iter()
            .find(|e| matches!(e.kind, EventKind::NodeParked { .. }))
            .unwrap();
        if let EventKind::NodeParked { attempt, .. } = &parked_event.kind {
            assert_eq!(
                *attempt, 2,
                "NodeParked.attempt must be 2 (next after penultimate)"
            );
        }

        // Item must be re-claimable with attempt=2 (in-memory ignores retry_after window).
        let re_claimed = backend
            .claim_work_item("worker-2", &["default"])
            .await
            .unwrap();
        assert!(
            re_claimed.is_some(),
            "item must be re-claimable after penultimate park"
        );
        assert_eq!(
            re_claimed.unwrap().attempt,
            2,
            "re-claimed item must be at attempt=2"
        );
    }

    // ── Run caps, in process ──────────────────────────────────────────────────

    /// Counts every executor invocation and reports 2 input tokens. A refused
    /// node must leave the count at 0: that count is the money.
    struct CountingSpender {
        calls: Arc<std::sync::atomic::AtomicU32>,
    }

    impl CountingSpender {
        fn new() -> (Self, Arc<std::sync::atomic::AtomicU32>) {
            let calls = Arc::new(std::sync::atomic::AtomicU32::new(0));
            (
                Self {
                    calls: calls.clone(),
                },
                calls,
            )
        }
    }

    #[async_trait::async_trait]
    impl NodeExecutor for CountingSpender {
        async fn execute(
            &self,
            _item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            Ok(ExecutionResult {
                input_tokens: Some(2),
                output_tokens: Some(0),
                gen_ai_model: Some("m".into()),
                ..Default::default()
            })
        }
    }

    /// `n1`, a node of `kind`, alone in workflow `caps-wf`, with the keys of
    /// `caps` set on the workflow.
    fn caps_ir_json(kind: serde_json::Value, caps: serde_json::Value) -> serde_json::Value {
        let mut ir = serde_json::json!({
            "workflow_id": "caps-wf",
            "version": "1.0.0",
            "state_schema": "{}",
            "start_node": "n1",
            "nodes": { "n1": { "id": "n1", "kind": kind } },
            "edges": [],
            "retry_policies": {},
            "models": {},
            "tools": {},
            "mcp_servers": {},
            "remote_agents": {}
        });
        for (key, value) in caps.as_object().unwrap() {
            ir[key] = value.clone();
        }
        ir
    }

    fn tool_kind() -> serde_json::Value {
        serde_json::json!({ "type": "tool", "tool_ref": "stub", "input_mapping": {}, "output_schema": "{}" })
    }

    /// A completed step that spent `input_tokens`, as a model step records it.
    fn spent_step(eid: &ExecutionId, node: &str, input_tokens: u64) -> jamjet_state::Event {
        jamjet_state::Event::new(
            eid.clone(),
            0,
            EventKind::NodeCompleted {
                node_id: node.into(),
                output: serde_json::json!({}),
                state_patch: serde_json::json!({}),
                duration_ms: 1,
                gen_ai_system: Some("test".into()),
                gen_ai_model: Some("m".into()),
                input_tokens: Some(input_tokens),
                output_tokens: Some(0),
                finish_reason: None,
                cost_usd: None,
                provenance: None,
                idempotency_key: None,
            },
        )
    }

    /// A run of `caps-wf` under `ir`, segment 0, Running, with nothing in its
    /// log yet.
    async fn caps_run(ir: serde_json::Value) -> (Arc<InMemoryBackend>, ExecutionId) {
        let backend = Arc::new(InMemoryBackend::new());
        let eid = ExecutionId::new();
        let now = Utc::now();
        backend
            .create_execution(WorkflowExecution {
                execution_id: eid.clone(),
                workflow_id: "caps-wf".into(),
                workflow_version: "1.0.0".into(),
                status: WorkflowStatus::Running,
                initial_input: serde_json::json!({}),
                current_state: serde_json::json!({}),
                started_at: now,
                updated_at: now,
                completed_at: None,
                session_type: None,
                parent_execution_id: None,
                segment_number: 0,
            })
            .await
            .unwrap();
        backend
            .store_workflow(jamjet_state::backend::WorkflowDefinition {
                workflow_id: "caps-wf".into(),
                version: "1.0.0".into(),
                ir,
                created_at: now,
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        (backend, eid)
    }

    /// An item for `n1` of `eid` on the `default` queue.
    async fn enqueue_n1(backend: &InMemoryBackend, eid: &ExecutionId) {
        backend
            .enqueue_work_item(jamjet_state::backend::WorkItem {
                id: Uuid::new_v4(),
                execution_id: eid.clone(),
                node_id: "n1".into(),
                queue_type: "default".into(),
                payload: serde_json::json!({ "workflow_id": "caps-wf", "workflow_version": "1.0.0" }),
                attempt: 0,
                max_attempts: 3,
                created_at: Utc::now(),
                lease_expires_at: None,
                worker_id: None,
                tenant_id: "default".into(),
                lease_fence: 0,
            })
            .await
            .unwrap();
    }

    /// Claim the one item on `default` and run it on a worker whose executor
    /// for `kind_tag` counts its calls. Returns the worker's answer.
    async fn run_capped_n1(
        backend: &Arc<InMemoryBackend>,
        kind_tag: &str,
        executor: CountingSpender,
    ) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor(kind_tag, Arc::new(executor));
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("the item is claimable");
        worker.execute_item(item).await
    }

    /// Each `NodeFailed` of `eid` as `(node, error, retryable)`.
    async fn failures(backend: &InMemoryBackend, eid: &ExecutionId) -> Vec<(String, String, bool)> {
        backend
            .get_events(eid)
            .await
            .unwrap()
            .into_iter()
            .filter_map(|e| match e.kind {
                EventKind::NodeFailed {
                    node_id,
                    error,
                    retryable,
                    ..
                } => Some((node_id, error, retryable)),
                _ => None,
            })
            .collect()
    }

    /// Each cap trip of `eid`, as JSON.
    async fn trips(backend: &InMemoryBackend, eid: &ExecutionId) -> Vec<serde_json::Value> {
        backend
            .get_events(eid)
            .await
            .unwrap()
            .into_iter()
            .filter(|e| {
                matches!(
                    e.kind,
                    EventKind::TokenBudgetExceeded { .. } | EventKind::CostBudgetExceeded { .. }
                )
            })
            .map(|e| serde_json::to_value(&e.kind).unwrap())
            .collect()
    }

    /// The trip a spent `total_tokens` cap of 1 records against `n1`.
    fn n1_trip(limit: u64, current: u64) -> serde_json::Value {
        serde_json::json!({
            "type": "token_budget_exceeded",
            "node_id": "n1",
            "kind": "total_tokens",
            "limit": limit,
            "current": current
        })
    }

    /// A run whose log already holds a step that spent its whole
    /// `total_tokens: 1` makes ZERO executor calls for its next step: the
    /// claim is refused by the shared guard, the item is settled, and the node
    /// fails for good in one fenced write, so nothing retries it. The trip is
    /// on the record, and the run does not roll over though `continue_as_new`
    /// is set: rolling over a spent run is the runaway itself.
    ///
    /// A `tool` node on purpose: the guard is not a model allowlist. It
    /// replaces `exhausted_budget_makes_no_executor_call`, which read the
    /// `__budget` key from the run's state instead of its log.
    #[tokio::test]
    async fn a_spent_run_makes_no_model_call_in_process() {
        let (backend, eid) = caps_run(caps_ir_json(
            tool_kind(),
            serde_json::json!({ "token_budget": { "total_tokens": 1 }, "continue_as_new": true }),
        ))
        .await;
        backend
            .append_event(spent_step(&eid, "earlier", 1))
            .await
            .unwrap();
        enqueue_n1(&backend, &eid).await;
        let (executor, calls) = CountingSpender::new();

        let result = run_capped_n1(&backend, "tool", executor).await;

        assert!(result.is_ok(), "the refusal settles the item: {result:?}");
        assert_eq!(
            calls.load(std::sync::atomic::Ordering::SeqCst),
            0,
            "a spent run must not pay for one more call"
        );
        assert_eq!(
            failures(&backend, &eid).await,
            vec![(
                "n1".to_string(),
                "token budget reached: total_tokens 1 of 1".to_string(),
                false
            )]
        );
        assert_eq!(trips(&backend, &eid).await, vec![n1_trip(1, 1)]);
        // Settled, not still leased: a claim also finds nothing while the
        // refusal's lease runs, and the item would retry once it ran out.
        let open = backend.open_work_items(&eid).await.unwrap();
        assert!(
            open.is_empty(),
            "the refused item is settled, not left to retry: {open:?}"
        );
        let events = backend.get_events(&eid).await.unwrap();
        assert!(
            !events
                .iter()
                .any(|e| matches!(e.kind, EventKind::SegmentBoundary { .. })),
            "a refused step must not roll the run over: {events:?}"
        );
    }

    /// A run with no cap has nothing to count, so its log is not folded for
    /// one: an event this build cannot read does not hold its step, which
    /// fires and completes. Under a cap the same log holds it
    /// (`an_unreadable_usage_fold_holds_the_step`).
    #[tokio::test]
    async fn a_run_without_caps_fires_whatever_its_log_holds() {
        let (backend, eid) = caps_run(caps_ir_json(tool_kind(), serde_json::json!({}))).await;
        backend
            .append_event(jamjet_state::Event::new(eid.clone(), 0, EventKind::Unknown))
            .await
            .unwrap();
        enqueue_n1(&backend, &eid).await;
        let (executor, calls) = CountingSpender::new();

        run_capped_n1(&backend, "tool", executor).await.unwrap();

        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);
        assert_eq!(failures(&backend, &eid).await, vec![]);
        assert_eq!(trips(&backend, &eid).await, Vec::<serde_json::Value>::new());
        let events = backend.get_events(&eid).await.unwrap();
        assert!(
            events.iter().any(
                |e| matches!(&e.kind, EventKind::NodeCompleted { node_id, .. } if node_id == "n1")
            ),
            "the step's result is recorded: {events:?}"
        );
    }

    /// A `condition` node cannot spend, so a run exactly at its cap still
    /// takes it (it is often the run's way to its end). Nothing is recorded
    /// against the cap.
    #[tokio::test]
    async fn a_condition_node_runs_at_the_cap() {
        let (backend, eid) = caps_run(caps_ir_json(
            serde_json::json!({ "type": "condition", "branches": [] }),
            serde_json::json!({ "token_budget": { "total_tokens": 1 } }),
        ))
        .await;
        backend
            .append_event(spent_step(&eid, "earlier", 1))
            .await
            .unwrap();
        enqueue_n1(&backend, &eid).await;
        let (executor, calls) = CountingSpender::new();

        run_capped_n1(&backend, "condition", executor)
            .await
            .unwrap();

        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);
        assert_eq!(failures(&backend, &eid).await, vec![]);
        assert_eq!(trips(&backend, &eid).await, Vec::<serde_json::Value>::new());
    }

    /// An `eval` node can spend (an LLM judge calls a model), so it is held
    /// to the cap like any other step: refused at the cap, run under it.
    #[tokio::test]
    async fn an_eval_node_is_refused_at_the_cap() {
        let eval = serde_json::json!({
            "type": "eval", "scorers": [], "on_fail": "halt", "input_expr": null
        });
        let caps = serde_json::json!({ "token_budget": { "total_tokens": 1 } });

        let (backend, eid) = caps_run(caps_ir_json(eval.clone(), caps.clone())).await;
        backend
            .append_event(spent_step(&eid, "earlier", 1))
            .await
            .unwrap();
        enqueue_n1(&backend, &eid).await;
        let (executor, calls) = CountingSpender::new();
        run_capped_n1(&backend, "eval", executor).await.unwrap();
        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 0);
        assert_eq!(
            failures(&backend, &eid).await,
            vec![(
                "n1".to_string(),
                "token budget reached: total_tokens 1 of 1".to_string(),
                false
            )]
        );
        assert_eq!(trips(&backend, &eid).await, vec![n1_trip(1, 1)]);

        // Under the cap it runs.
        let (backend, eid) = caps_run(caps_ir_json(eval, caps)).await;
        enqueue_n1(&backend, &eid).await;
        let (executor, calls) = CountingSpender::new();
        run_capped_n1(&backend, "eval", executor).await.unwrap();
        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);
        assert_eq!(failures(&backend, &eid).await, vec![]);
    }

    /// A spent run never asks anyone to approve: the cap is checked before
    /// the approval path, so a node the tenant gates is refused with no
    /// `ToolApprovalRequired`. An approval request for a step that can never
    /// run would wait on a person for nothing.
    #[tokio::test]
    async fn caps_are_checked_before_an_approval_is_requested() {
        let (backend, eid) = caps_run(caps_ir_json(
            tool_kind(),
            serde_json::json!({ "token_budget": { "total_tokens": 1 } }),
        ))
        .await;
        let now = Utc::now();
        backend
            .create_tenant(jamjet_state::Tenant {
                id: "default".into(),
                name: "default".into(),
                status: jamjet_state::TenantStatus::Active,
                policy: Some(serde_json::json!({
                    "blocked_tools": [],
                    "require_approval_for": ["*"],
                    "model_allowlist": []
                })),
                limits: None,
                created_at: now,
                updated_at: now,
            })
            .await
            .unwrap();
        backend
            .append_event(spent_step(&eid, "earlier", 1))
            .await
            .unwrap();
        enqueue_n1(&backend, &eid).await;
        let (executor, calls) = CountingSpender::new();

        run_capped_n1(&backend, "tool", executor).await.unwrap();

        let events = backend.get_events(&eid).await.unwrap();
        assert!(
            !events
                .iter()
                .any(|e| matches!(e.kind, EventKind::ToolApprovalRequired { .. })),
            "a spent run asked for an approval: {events:?}"
        );
        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 0);
        assert_eq!(
            failures(&backend, &eid).await,
            vec![(
                "n1".to_string(),
                "token budget reached: total_tokens 1 of 1".to_string(),
                false
            )]
        );
    }

    /// A run an older engine rolled over: its root segment spent the whole
    /// `total_tokens: 1` and wrote no `__budget` key, then a second segment
    /// started. The second segment's first step is refused: usage is folded
    /// over every segment, root first, so a rollover child inherits the spend.
    #[tokio::test]
    async fn a_rollover_child_from_an_old_log_inherits_the_spend() {
        let (backend, root) = caps_run(caps_ir_json(
            tool_kind(),
            serde_json::json!({ "token_budget": { "total_tokens": 1 }, "continue_as_new": true }),
        ))
        .await;
        backend
            .append_event(spent_step(&root, "n1", 1))
            .await
            .unwrap();
        let carried = jamjet_state::materialize(backend.as_ref(), &root)
            .await
            .unwrap();
        let child = jamjet_state::start_next_segment(
            backend.as_ref(),
            &root,
            &carried,
            "caps-wf",
            "1.0.0",
            1,
            "n1",
            "default",
            serde_json::json!({ "workflow_id": "caps-wf", "workflow_version": "1.0.0" }),
            3,
            "default",
        )
        .await
        .unwrap();
        backend
            .append_event(jamjet_state::Event::new(
                root.clone(),
                0,
                EventKind::SegmentBoundary {
                    segment_number: 1,
                    next_execution_id: child.to_string(),
                },
            ))
            .await
            .unwrap();
        backend
            .update_execution_status(&root, WorkflowStatus::LimitExceeded)
            .await
            .unwrap();
        let (executor, calls) = CountingSpender::new();

        run_capped_n1(&backend, "tool", executor).await.unwrap();

        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 0);
        assert_eq!(
            failures(&backend, &child).await,
            vec![(
                "n1".to_string(),
                "token budget reached: total_tokens 1 of 1".to_string(),
                false
            )]
        );
        assert_eq!(trips(&backend, &child).await, vec![n1_trip(1, 1)]);
    }

    /// Runs from before the caps read the log kept a `__budget` key in their
    /// state, and it can disagree with the log. The log decides: a snapshot
    /// that says nothing was spent does not let a run whose log shows 5000
    /// tokens under a cap of 5000 take another step, and a snapshot that says
    /// 5000 does not stop a run whose log shows nothing.
    #[tokio::test]
    async fn old_runs_whose_budget_key_disagrees_with_the_log_follow_the_log() {
        let caps = serde_json::json!({ "token_budget": { "total_tokens": 5000 } });
        for (snapshot_tokens, log_tokens, runs) in [(0u64, Some(5000u64), 0u32), (5000, None, 1)] {
            let (backend, eid) = caps_run(caps_ir_json(tool_kind(), caps.clone())).await;
            let mut state = serde_json::json!({});
            jamjet_state::budget::BudgetState {
                total_input_tokens: snapshot_tokens,
                ..Default::default()
            }
            .patch_into_snapshot_state(&mut state);
            assert_eq!(
                state["__budget"]["total_input_tokens"], snapshot_tokens,
                "the old key is in the snapshot"
            );
            backend
                .write_snapshot(jamjet_state::Snapshot::new(eid.clone(), 0, state))
                .await
                .unwrap();
            if let Some(tokens) = log_tokens {
                backend
                    .append_event(spent_step(&eid, "earlier", tokens))
                    .await
                    .unwrap();
            }
            enqueue_n1(&backend, &eid).await;
            let (executor, calls) = CountingSpender::new();

            run_capped_n1(&backend, "tool", executor).await.unwrap();

            assert_eq!(
                calls.load(std::sync::atomic::Ordering::SeqCst),
                runs,
                "snapshot {snapshot_tokens}, log {log_tokens:?}"
            );
        }
    }

    // ── Artifact spill tests ──────────────────────────────────────────────────

    /// Stub executor that returns a fixed `output` value and an empty
    /// `state_patch`. Used to drive the spill path without a real model adapter.
    struct FixedOutputExecutor {
        output: serde_json::Value,
    }

    #[async_trait::async_trait]
    impl NodeExecutor for FixedOutputExecutor {
        async fn execute(
            &self,
            _item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            Ok(ExecutionResult {
                output: self.output.clone(),
                state_patch: serde_json::json!({}),
                duration_ms: 0,
                gen_ai_system: None,
                gen_ai_model: None,
                input_tokens: None,
                output_tokens: None,
                finish_reason: None,
                cost_usd: None,
            })
        }
    }

    /// Minimal workflow IR whose single node has kind `"model"`. The executor
    /// registered under `"model"` is what `execute_item` dispatches to.
    fn model_ir_json() -> serde_json::Value {
        serde_json::json!({
            "workflow_id": "model-wf",
            "version": "1.0.0",
            "state_schema": "{}",
            "start_node": "n1",
            "nodes": {
                "n1": {
                    "id": "n1",
                    "kind": {
                        "type": "model",
                        "model_ref": "fake",
                        "prompt_ref": "",
                        "output_schema": "{}"
                    }
                }
            },
            "edges": [],
            "retry_policies": {},
            "models": {},
            "tools": {},
            "mcp_servers": {},
            "remote_agents": {}
        })
    }

    /// Set up an in-memory backend with a `model-wf` workflow and one enqueued
    /// work item whose `queue_type` is `"model"`.
    async fn setup_model_backend() -> (Arc<InMemoryBackend>, ExecutionId) {
        let backend = Arc::new(InMemoryBackend::new());
        let eid = ExecutionId::new();
        let now = Utc::now();
        backend
            .create_execution(jamjet_core::workflow::WorkflowExecution {
                execution_id: eid.clone(),
                workflow_id: "model-wf".into(),
                workflow_version: "1.0.0".into(),
                status: WorkflowStatus::Running,
                initial_input: serde_json::json!({}),
                current_state: serde_json::json!({}),
                started_at: now,
                updated_at: now,
                completed_at: None,
                session_type: None,
                parent_execution_id: None,
                segment_number: 0,
            })
            .await
            .unwrap();
        backend
            .store_workflow(WorkflowDefinition {
                workflow_id: "model-wf".into(),
                version: "1.0.0".into(),
                ir: model_ir_json(),
                created_at: Utc::now(),
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        backend
            .enqueue_work_item(WorkItem {
                id: Uuid::new_v4(),
                execution_id: eid.clone(),
                node_id: "n1".into(),
                queue_type: "model".into(),
                // What the scheduler writes for a model node: its resolved
                // model, which the guard checks against the allowlists.
                payload: serde_json::json!({
                    "workflow_id": "model-wf",
                    "workflow_version": "1.0.0",
                    "model": "anthropic/claude-sonnet-4-6"
                }),
                attempt: 0,
                max_attempts: 3,
                created_at: Utc::now(),
                lease_expires_at: None,
                worker_id: None,
                tenant_id: "default".into(),
                lease_fence: 0,
            })
            .await
            .unwrap();
        (backend, eid)
    }

    /// Runs a model turn, counting the runs.
    struct CountingModel {
        runs: Arc<std::sync::atomic::AtomicUsize>,
    }

    #[async_trait::async_trait]
    impl NodeExecutor for CountingModel {
        async fn execute(
            &self,
            _item: &jamjet_state::backend::WorkItem,
        ) -> Result<ExecutionResult, ExecutorError> {
            self.runs.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            Ok(ExecutionResult {
                output: serde_json::json!({ "content": "ok" }),
                state_patch: serde_json::json!({}),
                duration_ms: 0,
                gen_ai_system: None,
                gen_ai_model: None,
                input_tokens: None,
                output_tokens: None,
                finish_reason: None,
                cost_usd: None,
            })
        }
    }

    /// A model node a tenant `require_approval_for: ["*"]` holds: it does not
    /// run, and once the request is approved and the scheduler dispatches it
    /// again, it runs, once.
    #[tokio::test]
    async fn a_held_model_node_runs_once_approved() {
        let (backend, eid) = setup_model_backend().await;
        let now = Utc::now();
        backend
            .create_tenant(jamjet_state::Tenant {
                id: "default".into(),
                name: "default".into(),
                status: jamjet_state::TenantStatus::Active,
                policy: Some(serde_json::json!({
                    "blocked_tools": [],
                    "require_approval_for": ["*"],
                    "model_allowlist": []
                })),
                limits: None,
                created_at: now,
                updated_at: now,
            })
            .await
            .unwrap();
        let runs = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["model".into()],
        )
        .register_executor("model", Arc::new(CountingModel { runs: runs.clone() }));

        let item = backend
            .claim_work_item("test-worker", &["model"])
            .await
            .unwrap()
            .unwrap();
        let payload = item.payload.clone();
        worker.execute_item(item).await.unwrap();
        assert_eq!(runs.load(std::sync::atomic::Ordering::SeqCst), 0, "held");
        let events = backend.get_events(&eid).await.unwrap();
        let digest = events
            .iter()
            .find_map(|e| match &e.kind {
                EventKind::ToolApprovalRequired {
                    node_id, context, ..
                } if node_id == "n1" => context["action_digest"].as_str().map(String::from),
                _ => None,
            })
            .expect("an approval request for the model turn");

        // The approve route's record, bound to the request's digest.
        let seq = backend.latest_sequence(&eid).await.unwrap() + 1;
        backend
            .append_event(jamjet_state::Event::new(
                eid.clone(),
                seq,
                serde_json::from_value(serde_json::json!({
                    "type": "approval_received",
                    "node_id": "n1",
                    "user_id": "approver",
                    "decision": "approved",
                    "comment": null,
                    "state_patch": null,
                    "approved_digest": digest,
                }))
                .unwrap(),
            ))
            .await
            .unwrap();
        // Dispatched again, as the scheduler does once the node is approved.
        backend
            .enqueue_work_item(WorkItem {
                id: Uuid::new_v4(),
                execution_id: eid.clone(),
                node_id: "n1".into(),
                queue_type: "model".into(),
                payload,
                attempt: 0,
                max_attempts: 3,
                created_at: Utc::now(),
                lease_expires_at: None,
                worker_id: None,
                tenant_id: "default".into(),
                lease_fence: 0,
            })
            .await
            .unwrap();
        let item = backend
            .claim_work_item("test-worker", &["model"])
            .await
            .unwrap()
            .unwrap();
        worker.execute_item(item).await.unwrap();
        assert_eq!(
            runs.load(std::sync::atomic::Ordering::SeqCst),
            1,
            "ran once approved"
        );
        let events = backend.get_events(&eid).await.unwrap();
        assert!(
            events.iter().any(|e| matches!(
                &e.kind,
                EventKind::NodeCompleted { node_id, .. } if node_id == "n1"
            )),
            "{events:?}"
        );
    }

    /// A model-node output that exceeds the spill threshold (default 8 KiB, set
    /// via `JAMJET_ARTIFACT_THRESHOLD_BYTES`) must be spilled to the artifact
    /// store. The NodeCompleted event must carry an ArtifactRef sentinel (not
    /// the inline 32 KiB payload). A round-trip via `backend.get_artifact` must
    /// restore the original value exactly. The state_patch must remain inline
    /// (never spilled) so the replay path is unaffected.
    #[tokio::test]
    async fn large_model_output_is_spilled_to_artifact_store() {
        // 32 KiB content string — well above the default 8 KiB threshold.
        let large_content = "x".repeat(32 * 1024);
        let large_output = serde_json::json!({ "content": large_content });

        let (backend, eid) = setup_model_backend().await;
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["model".into()],
        )
        .register_executor(
            "model",
            Arc::new(FixedOutputExecutor {
                output: large_output.clone(),
            }),
        );

        let item = backend
            .claim_work_item("test-worker", &["model"])
            .await
            .unwrap()
            .expect("item must be claimable");
        worker.execute_item(item).await.unwrap();

        // Locate the NodeCompleted event.
        let events = backend.get_events(&eid).await.unwrap();
        let event = events
            .iter()
            .find(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
            .expect("NodeCompleted event must exist");

        let (event_output, state_patch) = match &event.kind {
            EventKind::NodeCompleted {
                output,
                state_patch,
                ..
            } => (output, state_patch),
            _ => unreachable!(),
        };

        // Event output must be a sentinel — NOT the inline 32 KiB value.
        assert!(
            event_output.get("$artifact").is_some(),
            "expected ArtifactRef sentinel in NodeCompleted.output; got: {event_output}"
        );

        // Round-trip: bytes fetched from the store must deserialize to the original output.
        let artifact_ref =
            ArtifactRef::from_sentinel(event_output).expect("sentinel must parse as ArtifactRef");
        let stored_bytes = backend
            .get_artifact(&artifact_ref.hash)
            .await
            .unwrap()
            .expect("artifact must be present in the store after spill");
        let restored: serde_json::Value =
            serde_json::from_slice(&stored_bytes).expect("stored bytes must round-trip to Value");
        assert_eq!(
            restored, large_output,
            "round-trip fidelity: restored value must equal the original output"
        );

        // state_patch stays inline — the replay/materializer path must be unaffected.
        assert!(
            state_patch.get("$artifact").is_none(),
            "state_patch must not be spilled; got: {state_patch}"
        );
    }

    /// A model-node output below the spill threshold stays inline in the
    /// NodeCompleted event — no spill, no sentinel.
    #[tokio::test]
    async fn small_model_output_stays_inline() {
        let small_output = serde_json::json!({ "content": "short response" });

        let (backend, eid) = setup_model_backend().await;
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["model".into()],
        )
        .register_executor(
            "model",
            Arc::new(FixedOutputExecutor {
                output: small_output.clone(),
            }),
        );

        let item = backend
            .claim_work_item("test-worker", &["model"])
            .await
            .unwrap()
            .expect("item must be claimable");
        worker.execute_item(item).await.unwrap();

        let events = backend.get_events(&eid).await.unwrap();
        let event = events
            .iter()
            .find(|e| matches!(e.kind, EventKind::NodeCompleted { .. }))
            .expect("NodeCompleted event must exist");

        let event_output = match &event.kind {
            EventKind::NodeCompleted { output, .. } => output,
            _ => unreachable!(),
        };

        // Small output must be stored inline — no ArtifactRef sentinel.
        assert!(
            event_output.get("$artifact").is_none(),
            "small output must stay inline; got sentinel: {event_output}"
        );
        assert_eq!(
            *event_output, small_output,
            "inline output must equal the original value"
        );
    }

    // ── C1: agent tool-dispatch policy enforcement ────────────────────────────

    /// Records every tool dispatch so a test can prove one never happened.
    #[derive(Clone, Default)]
    struct CountingDispatchExecutor {
        calls: Arc<std::sync::atomic::AtomicUsize>,
    }

    #[async_trait::async_trait]
    impl NodeExecutor for CountingDispatchExecutor {
        async fn execute(&self, _item: &WorkItem) -> Result<ExecutionResult, ExecutorError> {
            self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            Ok(ExecutionResult {
                output: serde_json::json!({}),
                state_patch: serde_json::json!({}),
                duration_ms: 0,
                gen_ai_system: None,
                gen_ai_model: None,
                input_tokens: None,
                output_tokens: None,
                finish_reason: None,
                cost_usd: None,
            })
        }
    }

    /// IR with a single marked agent tool-dispatch node under a workflow policy.
    fn dispatch_ir_json(
        kind_type: &str,
        marked: bool,
        blocked: &[&str],
        approval: &[&str],
    ) -> serde_json::Value {
        let kind = if kind_type == "java_fn" {
            serde_json::json!({
                "type": "java_fn",
                "class_name": "C",
                "method": "dispatch",
                "output_schema": "",
                "agent_tool_dispatch": marked
            })
        } else {
            serde_json::json!({
                "type": "python_fn",
                "module": "jamjet.agents.tool_runtime",
                "function": "dispatch_tool_calls",
                "output_schema": "",
                "agent_tool_dispatch": marked
            })
        };
        serde_json::json!({
            "workflow_id": "adk-wf",
            "version": "1.0.0",
            "state_schema": "{}",
            "start_node": "n1",
            "nodes": { "n1": { "id": "n1", "kind": kind } },
            "edges": [],
            "retry_policies": {},
            "models": {},
            "tools": {},
            "mcp_servers": {},
            "remote_agents": {},
            "policy": {
                "blocked_tools": blocked,
                "require_approval_for": approval,
                "model_allowlist": []
            }
        })
    }

    /// A policed `python_fn` that is a real application function, not the ADK
    /// dispatch coroutine — the narrowness fixture.
    fn ordinary_python_fn_ir_json(blocked: &[&str]) -> serde_json::Value {
        let mut ir = dispatch_ir_json("python_fn", false, blocked, &[]);
        ir["nodes"]["n1"]["kind"]["module"] = serde_json::json!("my_app.tasks");
        ir["nodes"]["n1"]["kind"]["function"] = serde_json::json!("resize_image");
        ir
    }

    /// Drive one marked dispatch node and return (result, events, dispatch count).
    ///
    /// `seed` events are appended before the item is claimed, which is how a test
    /// stages an already-settled approval for the node.
    /// A run of the dispatch workflow `ir`, with nothing dispatched yet.
    async fn dispatch_setup(ir: serde_json::Value) -> (Arc<InMemoryBackend>, ExecutionId) {
        let backend = Arc::new(InMemoryBackend::new());
        let eid = ExecutionId::new();
        let now = Utc::now();
        backend
            .create_execution(WorkflowExecution {
                execution_id: eid.clone(),
                workflow_id: "adk-wf".into(),
                workflow_version: "1.0.0".into(),
                status: WorkflowStatus::Running,
                initial_input: serde_json::json!({}),
                current_state: serde_json::json!({}),
                started_at: now,
                updated_at: now,
                completed_at: None,
                session_type: None,
                parent_execution_id: None,
                segment_number: 0,
            })
            .await
            .unwrap();
        backend
            .store_workflow(WorkflowDefinition {
                workflow_id: "adk-wf".into(),
                version: "1.0.0".into(),
                ir,
                created_at: now,
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        (backend, eid)
    }

    /// Enqueue, claim and run one item for the dispatch node `n1`. Returns the
    /// worker's result and how many times the executor ran.
    async fn dispatch_run_once(
        backend: &Arc<InMemoryBackend>,
        eid: &ExecutionId,
        input: serde_json::Value,
    ) -> (Result<(), Box<dyn std::error::Error + Send + Sync>>, usize) {
        backend
            .enqueue_work_item(WorkItem {
                id: Uuid::new_v4(),
                execution_id: eid.clone(),
                node_id: "n1".into(),
                queue_type: "default".into(),
                payload: serde_json::json!({
                    "workflow_id": "adk-wf",
                    "workflow_version": "1.0.0",
                    "input": input
                }),
                attempt: 0,
                max_attempts: 1,
                created_at: Utc::now(),
                lease_expires_at: None,
                worker_id: None,
                tenant_id: "default".into(),
                lease_fence: 0,
            })
            .await
            .unwrap();

        let exec = CountingDispatchExecutor::default();
        let counter = exec.calls.clone();
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor("python_fn", Arc::new(exec.clone()))
        .register_executor("java_fn", Arc::new(exec));

        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");
        let result = worker.execute_item(item).await;
        (result, counter.load(std::sync::atomic::Ordering::SeqCst))
    }

    async fn run_dispatch_node_seeded(
        ir: serde_json::Value,
        input: serde_json::Value,
        seed: Vec<EventKind>,
    ) -> (
        Result<(), Box<dyn std::error::Error + Send + Sync>>,
        Vec<jamjet_state::Event>,
        usize,
    ) {
        let (backend, eid) = dispatch_setup(ir).await;
        for kind in seed {
            // InMemoryBackend assigns the sequence itself, so 0 is a placeholder.
            backend
                .append_event(jamjet_state::Event::new(eid.clone(), 0, kind))
                .await
                .unwrap();
        }
        let (result, count) = dispatch_run_once(&backend, &eid, input).await;
        let events = backend.get_events(&eid).await.unwrap();
        (result, events, count)
    }

    async fn run_dispatch_node(
        ir: serde_json::Value,
        input: serde_json::Value,
    ) -> (
        Result<(), Box<dyn std::error::Error + Send + Sync>>,
        Vec<jamjet_state::Event>,
        usize,
    ) {
        run_dispatch_node_seeded(ir, input, Vec::new()).await
    }

    fn one_call(name: &str) -> serde_json::Value {
        serde_json::json!({"id": "c1", "name": name, "arguments": {}})
    }

    /// Pin WHICH guard denied. `is_err()` alone is satisfied by any failure,
    /// including an unrelated IR-load or backend error, so a fail-closed test
    /// that only asserts `is_err()` can pass without the guard ever running.
    ///
    /// A denial is either an error (the decision could not be made, so the
    /// attempt fails and retries) or, for a policy block, a settled item with a
    /// terminal `NodeFailed` carrying the reason (a block cannot be retried
    /// away, so the node fails for good and the run fails).
    fn assert_denied_because(
        result: Result<(), Box<dyn std::error::Error + Send + Sync>>,
        events: &[jamjet_state::Event],
        needle: &str,
    ) {
        let reason = match result {
            Err(e) => e.to_string(),
            Ok(()) => events
                .iter()
                .find_map(|e| match &e.kind {
                    EventKind::NodeFailed {
                        error,
                        retryable: false,
                        ..
                    } => Some(error.clone()),
                    _ => None,
                })
                .expect("the node must be denied"),
        };
        assert!(
            reason.contains(needle),
            "expected the denial reason to contain {needle:?}; got {reason:?}"
        );
    }

    fn has_policy_violation(events: &[jamjet_state::Event], rule_needle: &str) -> bool {
        events.iter().any(|e| match &e.kind {
            EventKind::PolicyViolation { rule, decision, .. } => {
                rule.contains(rule_needle) && decision == "blocked"
            }
            _ => false,
        })
    }

    /// The availability dual of the whole feature, and the most common
    /// production shape: an ADK agent calling a permitted tool while a real
    /// policy is in force. An implementation that denied on `Allow` would pass
    /// every deny test in this module but fail here.
    #[tokio::test]
    async fn allowed_tool_in_marked_dispatch_runs() {
        let (result, events, count) = run_dispatch_node(
            // A non-trivial policy that simply does not name `read_file`, so the
            // Allow arm is reached through real rule evaluation rather than
            // through the `sets.is_empty()` short-circuit.
            dispatch_ir_json("python_fn", true, &["send_wire"], &["wire_batch"]),
            serde_json::json!({"tool_calls": [one_call("read_file")]}),
        )
        .await;
        assert!(result.is_ok(), "a permitted tool must run; got {result:?}");
        assert_eq!(count, 1, "the permitted dispatch must execute exactly once");
        assert!(
            !events
                .iter()
                .any(|e| matches!(e.kind, EventKind::PolicyViolation { .. })),
            "a permitted dispatch must record no PolicyViolation"
        );
        assert!(
            !events
                .iter()
                .any(|e| matches!(e.kind, EventKind::ToolApprovalRequired { .. })),
            "a permitted dispatch must not be held for approval"
        );
    }

    /// `Some(vec![])` (genuinely nothing to run) must stay distinct from `None`
    /// (unreadable) at THIS seam, not only inside `pending_tool_calls`. A single
    /// `unwrap_or_default` on that Option would erase the difference in the
    /// other direction and turn every unreadable payload into an allow.
    #[tokio::test]
    async fn empty_tool_call_list_is_allowed_not_unreadable() {
        let (result, _, count) = run_dispatch_node(
            dispatch_ir_json("python_fn", true, &["send_wire"], &[]),
            serde_json::json!({"tool_calls": []}),
        )
        .await;
        assert!(
            result.is_ok(),
            "an empty call list is nothing to run, not unreadable; got {result:?}"
        );
        assert_eq!(count, 1, "the node itself must still run");
    }

    /// C1 core: a blocked tool must never execute.
    #[tokio::test]
    async fn blocked_tool_in_dispatch_never_executes() {
        let (result, events, count) = run_dispatch_node(
            dispatch_ir_json("python_fn", true, &["send_wire"], &[]),
            serde_json::json!({"tool_calls": [one_call("send_wire")]}),
        )
        .await;
        assert_eq!(count, 0, "the blocked tool dispatch must not run");
        assert_denied_because(result, &events, "matches blocked pattern 'send_wire'");
        assert!(
            events
                .iter()
                .any(|e| matches!(e.kind, EventKind::PolicyViolation { .. })),
            "a PolicyViolation must be recorded"
        );
    }

    /// C1 core: an approval-gated tool must hold, not fire.
    #[tokio::test]
    async fn approval_gated_tool_in_dispatch_holds_and_never_executes() {
        let (_, events, count) = run_dispatch_node(
            dispatch_ir_json("python_fn", true, &[], &["send_wire"]),
            serde_json::json!({"tool_calls": [one_call("send_wire")]}),
        )
        .await;
        assert_eq!(count, 0, "a gated tool dispatch must not run");
        assert!(
            events
                .iter()
                .any(|e| matches!(e.kind, EventKind::ToolApprovalRequired { .. })),
            "a ToolApprovalRequired must be recorded"
        );
    }

    /// An unreadable tenant record must fail the node, not silently drop the
    /// tenant policy layer.
    ///
    /// `.ok().flatten()` collapsed "this tenant has no policy" with "we could not
    /// find out". When the tenant layer is the only one carrying a rule for the
    /// node, that empties the policy chain and the node RUNS, evaluated against a
    /// set that is missing rules which do exist — a blocked tool executing on a
    /// transient backend blip.
    ///
    /// This is the ordinary (non-dispatch) branch. The agent-dispatch branch was
    /// fixed earlier; this is the copy that was left behind.
    #[tokio::test]
    async fn an_unreadable_tenant_fails_the_node_on_the_ordinary_path() {
        use crate::test_support::FailingGetEvents;

        let backend = Arc::new(FailingGetEvents::failing_tenant());
        let eid = ExecutionId::new();
        let now = Utc::now();
        backend
            .create_execution(WorkflowExecution {
                execution_id: eid.clone(),
                // The run of the workflow the item names: the worker reads the
                // workflow from the execution, not the payload.
                workflow_id: "adk-wf".into(),
                workflow_version: "1.0.0".into(),
                status: jamjet_core::workflow::WorkflowStatus::Running,
                initial_input: serde_json::json!({}),
                current_state: serde_json::json!({}),
                started_at: now,
                updated_at: now,
                completed_at: None,
                session_type: None,
                parent_execution_id: None,
                segment_number: 0,
            })
            .await
            .unwrap();

        // An ORDINARY python_fn (not an ADK dispatch), with a workflow policy so
        // the chain is non-empty and the tenant read is actually reached.
        let ir = ordinary_python_fn_ir_json(&["send_wire"]);
        backend
            .store_workflow(jamjet_state::backend::WorkflowDefinition {
                workflow_id: "adk-wf".into(),
                version: "1.0.0".into(),
                ir,
                created_at: now,
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        backend
            .enqueue_work_item(jamjet_state::backend::WorkItem {
                id: uuid::Uuid::new_v4(),
                execution_id: eid.clone(),
                node_id: "n1".into(),
                queue_type: "default".into(),
                payload: serde_json::json!({
                    "workflow_id": "adk-wf",
                    "workflow_version": "1.0.0",
                    "input": {}
                }),
                attempt: 0,
                max_attempts: 3,
                created_at: now,
                lease_expires_at: None,
                worker_id: None,
                tenant_id: "default".into(),
                lease_fence: 0,
            })
            .await
            .unwrap();

        let exec = CountingDispatchExecutor::default();
        let counter = exec.calls.clone();
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor("python_fn", Arc::new(exec));

        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("claimable");
        let result = worker.execute_item(item).await;

        assert_eq!(
            counter.load(std::sync::atomic::Ordering::SeqCst),
            0,
            "the node must NOT run while its policy chain is known-incomplete"
        );
        let err = result.expect_err("an unreadable tenant must fail the node");
        assert!(
            err.to_string().contains("tenant policy unavailable"),
            "the reason must name the unreadable tenant; got {err}"
        );
    }

    /// A worker that lost its lease must not settle the held item.
    ///
    /// The approval-hold path used a plain `complete_work_item`, which settles by
    /// id alone. Combined with the claim-side lease expiry — which can requeue an
    /// item this worker still believes it owns — that let a stale worker complete
    /// an item a NEWER worker is actively running, so the live claimant's work
    /// was settled out from under it.
    ///
    /// The HTTP claim route already fenced its equivalent settle; this is the
    /// in-process path catching up.
    #[tokio::test]
    async fn a_stale_worker_does_not_settle_a_held_item_it_no_longer_owns() {
        let backend = Arc::new(InMemoryBackend::new());
        let eid = ExecutionId::new();
        let now = Utc::now();
        backend
            .create_execution(WorkflowExecution {
                execution_id: eid.clone(),
                workflow_id: "adk-wf".into(),
                workflow_version: "1.0.0".into(),
                status: jamjet_core::workflow::WorkflowStatus::Running,
                initial_input: serde_json::json!({}),
                current_state: serde_json::json!({}),
                started_at: now,
                updated_at: now,
                completed_at: None,
                session_type: None,
                parent_execution_id: None,
                segment_number: 0,
            })
            .await
            .unwrap();
        let ir = dispatch_ir_json("python_fn", true, &[], &["send_wire"]);
        backend
            .store_workflow(jamjet_state::backend::WorkflowDefinition {
                workflow_id: "adk-wf".into(),
                version: "1.0.0".into(),
                ir,
                created_at: now,
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        let item_id = uuid::Uuid::new_v4();
        backend
            .enqueue_work_item(jamjet_state::backend::WorkItem {
                id: item_id,
                execution_id: eid.clone(),
                node_id: "n1".into(),
                queue_type: "default".into(),
                payload: serde_json::json!({
                    "workflow_id": "adk-wf",
                    "workflow_version": "1.0.0",
                    "input": {"tool_calls": [one_call("send_wire")]}
                }),
                attempt: 0,
                max_attempts: 3,
                created_at: now,
                lease_expires_at: None,
                worker_id: None,
                tenant_id: "default".into(),
                lease_fence: 0,
            })
            .await
            .unwrap();

        // Worker A claims, then loses the lease.
        let item_a = backend
            .claim_work_item("worker-A", &["default"])
            .await
            .unwrap()
            .expect("claimable");
        backend.force_lease_expired_for_test(item_a.id);

        // Worker B takes it with a strictly greater fence.
        let item_b = backend
            .claim_work_item("worker-B", &["default"])
            .await
            .unwrap()
            .expect("re-claimable");
        assert!(item_b.lease_fence > item_a.lease_fence);

        // Worker A now runs its stale item. The node is approval-gated, so it
        // reaches the hold-and-settle path with a fence that is no longer valid.
        let exec = CountingDispatchExecutor::default();
        let worker = Worker::new(
            "worker-A".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor("python_fn", Arc::new(exec.clone()))
        .register_executor("java_fn", Arc::new(exec));
        let _ = worker.execute_item(item_a).await;

        // B still owns it. An unfenced settle would have completed B's item.
        let stolen = backend
            .complete_work_item_fenced(item_b.id, item_b.lease_fence)
            .await
            .unwrap();
        assert!(
            stolen,
            "worker B must still own the item — a stale worker settled it out \
             from under the live claimant"
        );
    }

    /// One gated call holds the whole batch; none of the three run.
    #[tokio::test]
    async fn one_gated_call_holds_the_whole_batch() {
        let (_, events, count) = run_dispatch_node(
            dispatch_ir_json("python_fn", true, &[], &["send_wire"]),
            serde_json::json!({"tool_calls": [
                one_call("read_file"), one_call("send_wire"), one_call("log")
            ]}),
        )
        .await;
        assert_eq!(count, 0, "no call in a held batch may run");
        assert!(events
            .iter()
            .any(|e| matches!(e.kind, EventKind::ToolApprovalRequired { .. })));
    }

    /// Fail closed: unreadable pending calls must block, not pass — and the
    /// refusal must be visible to audit like any other policy denial.
    #[tokio::test]
    async fn unreadable_tool_calls_block() {
        let (result, events, count) = run_dispatch_node(
            dispatch_ir_json("python_fn", true, &["send_wire"], &[]),
            serde_json::json!({"tool_calls": "not-an-array"}),
        )
        .await;
        assert_eq!(count, 0);
        assert_denied_because(result, &events, "agent dispatch tool calls unreadable");
        assert!(
            has_policy_violation(&events, "agent dispatch tool calls unreadable"),
            "a fail-closed refusal must still record a PolicyViolation"
        );
    }

    /// Fail closed: a call we cannot name is a call we cannot police.
    #[tokio::test]
    async fn nameless_call_blocks() {
        let (result, events, count) = run_dispatch_node(
            dispatch_ir_json("python_fn", true, &["send_wire"], &[]),
            serde_json::json!({"tool_calls": [{"id": "c1", "arguments": {}}]}),
        )
        .await;
        assert_eq!(count, 0);
        assert_denied_because(result, &events, "agent dispatch tool calls unreadable");
        assert!(has_policy_violation(
            &events,
            "agent dispatch tool calls unreadable"
        ));
    }

    /// Fail closed: the payload's `input` is where the frozen calls live. Reading
    /// the whole payload instead would make both call keys absent and read as
    /// "nothing to run", allowing every tool through while looking like a
    /// correct allow. A missing `input` must therefore block, not allow.
    #[tokio::test]
    async fn missing_payload_input_blocks() {
        let backend = Arc::new(InMemoryBackend::new());
        let eid = ExecutionId::new();
        let now = Utc::now();
        backend
            .create_execution(WorkflowExecution {
                execution_id: eid.clone(),
                workflow_id: "adk-wf".into(),
                workflow_version: "1.0.0".into(),
                status: WorkflowStatus::Running,
                initial_input: serde_json::json!({}),
                current_state: serde_json::json!({}),
                started_at: now,
                updated_at: now,
                completed_at: None,
                session_type: None,
                parent_execution_id: None,
                segment_number: 0,
            })
            .await
            .unwrap();
        backend
            .store_workflow(WorkflowDefinition {
                workflow_id: "adk-wf".into(),
                version: "1.0.0".into(),
                ir: dispatch_ir_json("python_fn", true, &["send_wire"], &[]),
                created_at: now,
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        backend
            .enqueue_work_item(WorkItem {
                id: Uuid::new_v4(),
                execution_id: eid.clone(),
                node_id: "n1".into(),
                queue_type: "default".into(),
                // No "input" key at all, but a top-level tool_calls decoy: if the
                // worker read the whole payload this would be readable and allow.
                payload: serde_json::json!({
                    "workflow_id": "adk-wf",
                    "workflow_version": "1.0.0",
                    "tool_calls": []
                }),
                attempt: 0,
                max_attempts: 1,
                created_at: now,
                lease_expires_at: None,
                worker_id: None,
                tenant_id: "default".into(),
                lease_fence: 0,
            })
            .await
            .unwrap();

        let exec = CountingDispatchExecutor::default();
        let counter = exec.calls.clone();
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor("python_fn", Arc::new(exec));

        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("item must be claimable");
        let result = worker.execute_item(item).await;
        let events = backend.get_events(&eid).await.unwrap();
        assert_eq!(counter.load(std::sync::atomic::Ordering::SeqCst), 0);
        assert_denied_because(result, &events, "agent dispatch tool calls unreadable");
    }

    /// Narrowness: an ordinary python_fn is unaffected by the new branch.
    ///
    /// "Ordinary" means the coordinates too. A node at
    /// `jamjet.agents.tool_runtime::dispatch_tool_calls` is an agent dispatch
    /// whether or not it carries the marker — see
    /// `unmarked_adk_dispatch_is_still_enforced` below — so this fixture uses a
    /// genuine application function. Using the dispatch coordinates here would
    /// assert the fail-open instead of narrowness.
    #[tokio::test]
    async fn unmarked_python_fn_is_unaffected() {
        let (result, _, count) = run_dispatch_node(
            ordinary_python_fn_ir_json(&["send_wire"]),
            serde_json::json!({"tool_calls": [one_call("send_wire")]}),
        )
        .await;
        assert_eq!(count, 1, "a non-ADK python_fn must still run");
        assert!(result.is_ok());
    }

    /// An IR stored before the marker existed deserializes to `false`, and only
    /// the registration route re-validates. Enforcement therefore keys on the
    /// dispatch coordinates as well, so a pre-marker workflow is still policed
    /// on the in-process path.
    #[tokio::test]
    async fn unmarked_adk_dispatch_is_still_enforced() {
        let (result, events, count) = run_dispatch_node(
            dispatch_ir_json("python_fn", false, &["send_wire"], &[]),
            serde_json::json!({"tool_calls": [one_call("send_wire")]}),
        )
        .await;
        assert_eq!(count, 0, "the blocked tool must never dispatch");
        assert_denied_because(result, &events, "send_wire");
    }

    /// The approval must be bound to the calls it authorises.
    #[tokio::test]
    async fn approval_context_carries_resolved_calls_and_hash() {
        let (_, events, _) = run_dispatch_node(
            dispatch_ir_json("python_fn", true, &[], &["send_wire"]),
            serde_json::json!({"tool_calls": [one_call("send_wire")]}),
        )
        .await;
        let ctx = events
            .iter()
            .find_map(|e| match &e.kind {
                EventKind::ToolApprovalRequired { context, .. } => Some(context.clone()),
                _ => None,
            })
            .expect("ToolApprovalRequired must exist");
        assert_eq!(ctx["gated_tools"][0], "send_wire");
        assert!(
            ctx["calls_hash"].as_str().is_some_and(|h| !h.is_empty()),
            "the approval must be bound to a hash of the resolved calls"
        );
    }

    /// The Java dispatch arm has the identical hole and the identical fix.
    #[tokio::test]
    async fn blocked_tool_in_java_dispatch_never_executes() {
        let (result, events, count) = run_dispatch_node(
            dispatch_ir_json("java_fn", true, &["send_wire"], &[]),
            serde_json::json!({"tool_calls": [one_call("send_wire")]}),
        )
        .await;
        assert_eq!(count, 0, "the blocked Java tool dispatch must not run");
        assert_denied_because(result, &events, "matches blocked pattern 'send_wire'");
    }

    /// The exact `calls_json` shape the enforcement hashes. Both the recorded
    /// approval context and the re-fire check must hash this same shape, or the
    /// binding never matches and an approved node can never proceed.
    fn calls_json_for(names: &[&str]) -> serde_json::Value {
        serde_json::json!(names
            .iter()
            .map(|n| serde_json::json!({"name": n, "arguments": {}}))
            .collect::<Vec<_>>())
    }

    /// An approval authorises a specific set of calls, not the node forever.
    #[tokio::test]
    async fn approval_does_not_authorise_a_different_call_set() {
        // The node was already approved for `read_file`. It now re-fires with
        // `send_wire` pending — a different call set, so the settled approval
        // must not carry over.
        let approved_hash = content_hash(&calls_json_for(&["read_file"]));
        let (result, events, count) = run_dispatch_node_seeded(
            dispatch_ir_json("python_fn", true, &[], &["send_wire", "read_file"]),
            serde_json::json!({"tool_calls": [one_call("send_wire")]}),
            vec![
                EventKind::ToolApprovalRequired {
                    node_id: "n1".into(),
                    tool_name: "read_file".into(),
                    approver: "human".into(),
                    context: serde_json::json!({
                        "node_id": "n1",
                        "gated_tools": ["read_file"],
                        "calls": calls_json_for(&["read_file"]),
                        "calls_hash": approved_hash,
                    }),
                },
                EventKind::ApprovalReceived {
                    node_id: "n1".into(),
                    user_id: "approver".into(),
                    decision: jamjet_state::event::ApprovalDecision::Approved,
                    comment: None,
                    state_patch: None,
                    principal: None,
                    approved_digest: None,
                    request_sequence: None,
                    choice: None,
                },
            ],
        )
        .await;
        assert_eq!(
            count, 0,
            "an approval for one call set must not release a different one"
        );
        assert_denied_because(
            result,
            &events,
            "approved tool calls do not match pending calls",
        );
        assert!(
            has_policy_violation(&events, "approved tool calls do not match pending calls"),
            "the approval-binding denial is the highest-value audit record here \
             and must reach the event log"
        );
    }

    /// The approved hash must come from the LATEST request for the node, and an
    /// absent hash on that request must block.
    ///
    /// `node_approval_status` resets to Pending on every new
    /// `ToolApprovalRequired`, so an `Approved` status always refers to the
    /// latest request. A lookup that scans backwards for the first event
    /// *yielding a hash* — rather than for the latest matching event — walks
    /// straight past a hash-less latest request and inherits the hash of an
    /// older, already-superseded one. That is a fail-open: an approval settled
    /// against an unbound request would authorise the older request's calls.
    ///
    /// Latent while no in-tree producer writes a hash-less request for a marked
    /// dispatch node; live the moment a second writer (the claim route) exists.
    #[tokio::test]
    async fn hashless_latest_request_does_not_inherit_an_older_hash() {
        // The pending calls deliberately MATCH the OLD request's hash. A lookup
        // that skipped back to it would find a match and allow, so this test
        // only passes when the lookup stops at the latest (hash-less) request.
        let old_hash = content_hash(&calls_json_for(&["read_file"]));
        let (result, events, count) = run_dispatch_node_seeded(
            dispatch_ir_json("python_fn", true, &[], &["read_file"]),
            serde_json::json!({"tool_calls": [one_call("read_file")]}),
            vec![
                // Older request: carries a hash for exactly these calls.
                EventKind::ToolApprovalRequired {
                    node_id: "n1".into(),
                    tool_name: "read_file".into(),
                    approver: "human".into(),
                    context: serde_json::json!({
                        "node_id": "n1",
                        "gated_tools": ["read_file"],
                        "calls": calls_json_for(&["read_file"]),
                        "calls_hash": old_hash,
                    }),
                },
                // Newer request: supersedes the one above and carries NO hash.
                EventKind::ToolApprovalRequired {
                    node_id: "n1".into(),
                    tool_name: "read_file".into(),
                    approver: "human".into(),
                    context: serde_json::json!({"node_id": "n1"}),
                },
                // The approval settles the NEWER, unbound request.
                EventKind::ApprovalReceived {
                    node_id: "n1".into(),
                    user_id: "approver".into(),
                    decision: jamjet_state::event::ApprovalDecision::Approved,
                    comment: None,
                    state_patch: None,
                    principal: None,
                    approved_digest: None,
                    request_sequence: None,
                    choice: None,
                },
            ],
        )
        .await;
        assert_eq!(
            count, 0,
            "an approval settled against an unbound request must authorise nothing"
        );
        assert_denied_because(
            result,
            &events,
            "approved tool calls do not match pending calls",
        );
        assert!(has_policy_violation(
            &events,
            "approved tool calls do not match pending calls"
        ));
    }

    /// The dual: the approval DOES release the exact call set it authorised.
    /// Without this, the binding check could be satisfied by blocking always.
    /// The approval is the one the approve route records: bound to the
    /// request's `action_digest` (run, occurrence, definition, calls).
    #[tokio::test]
    async fn approval_releases_the_call_set_it_authorised() {
        let (backend, eid) =
            dispatch_setup(dispatch_ir_json("python_fn", true, &[], &["send_wire"])).await;
        let input = serde_json::json!({"tool_calls": [one_call("send_wire")]});
        let (_, count) = dispatch_run_once(&backend, &eid, input.clone()).await;
        assert_eq!(count, 0, "held for approval first");
        let digest = backend
            .get_events(&eid)
            .await
            .unwrap()
            .iter()
            .find_map(|e| match &e.kind {
                EventKind::ToolApprovalRequired { context, .. } => {
                    context["action_digest"].as_str().map(String::from)
                }
                _ => None,
            })
            .expect("the request carries an action_digest");
        let approval: EventKind = serde_json::from_value(serde_json::json!({
            "type": "approval_received",
            "node_id": "n1",
            "user_id": "approver",
            "decision": "approved",
            "comment": null,
            "state_patch": null,
            "approved_digest": digest,
        }))
        .unwrap();
        backend
            .append_event(jamjet_state::Event::new(eid.clone(), 0, approval))
            .await
            .unwrap();

        let (result, count) = dispatch_run_once(&backend, &eid, input).await;
        assert!(result.is_ok(), "an approved, matching call set must run");
        assert_eq!(count, 1, "the approved dispatch must execute exactly once");
    }

    // ── Approval bound to the exact action (digest) ───────────────────────────
    //
    // A plain node's approval used to be bound only to `{node_id}`: after an
    // approval the node fired on whatever state existed by then, and a node
    // visited again saw the old `Approved` status and fired with no new
    // approval. The hold now records `action_digest` (run, occurrence step,
    // node, definition, dispatched payload) and the resume fires only if the approval's
    // `approved_digest` equals the digest recomputed now.

    /// One tool node `n1` gated by a node-level `require_approval_for`.
    fn gated_ir_json() -> serde_json::Value {
        let mut ir = minimal_ir_json();
        ir["nodes"]["n1"]["policy"] = serde_json::json!({
            "blocked_tools": [],
            "require_approval_for": ["stub"],
            "model_allowlist": []
        });
        ir
    }

    /// The definition hash the worker binds for `n1` in `gated_ir_json`.
    fn n1_definition() -> String {
        jamjet_state::approvals::definition_hash(&serde_json::to_value(gated_node_def()).unwrap())
    }

    fn gated_node_def() -> NodeDef {
        serde_json::from_value(gated_ir_json()["nodes"]["n1"].clone()).unwrap()
    }

    async fn gated_setup() -> (
        Arc<InMemoryBackend>,
        ExecutionId,
        Worker,
        CountingDispatchExecutor,
    ) {
        let backend = Arc::new(InMemoryBackend::new());
        let eid = ExecutionId::new();
        backend
            .create_execution(sample_execution(&eid))
            .await
            .unwrap();
        backend
            .store_workflow(WorkflowDefinition {
                workflow_id: "test-wf".into(),
                version: "1.0.0".into(),
                ir: gated_ir_json(),
                created_at: Utc::now(),
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        let exec = CountingDispatchExecutor::default();
        let worker =
            make_worker(Arc::clone(&backend)).register_executor("tool", Arc::new(exec.clone()));
        (backend, eid, worker, exec)
    }

    /// Enqueue, claim and run one item for `n1`.
    async fn run_n1(backend: &Arc<InMemoryBackend>, eid: &ExecutionId, worker: &Worker) {
        run_n1_on(backend, eid, worker, None).await
    }

    /// The payload the engine would dispatch `n1` with, carrying `input`.
    fn n1_payload(input: Option<serde_json::Value>) -> serde_json::Value {
        let mut payload = sample_item(&ExecutionId::new()).payload;
        if let Some(input) = input {
            payload["input"] = input;
        }
        payload
    }

    /// [`run_n1`] with an item dispatched with `input`, as the scheduler
    /// builds it from the run's state at dispatch time.
    async fn run_n1_on(
        backend: &Arc<InMemoryBackend>,
        eid: &ExecutionId,
        worker: &Worker,
        input: Option<serde_json::Value>,
    ) {
        let mut item = sample_item(eid);
        item.payload = n1_payload(input);
        backend.enqueue_work_item(item).await.unwrap();
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("claimable");
        worker.execute_item(item).await.unwrap();
    }

    async fn append(backend: &Arc<InMemoryBackend>, eid: &ExecutionId, kind: EventKind) {
        let seq = backend.latest_sequence(eid).await.unwrap() + 1;
        backend
            .append_event(jamjet_state::Event::new(eid.clone(), seq, kind))
            .await
            .unwrap();
    }

    /// An `ApprovalReceived` built from JSON, so `approved_digest` can be set
    /// or left out exactly as a writer would.
    fn approval(approved_digest: Option<&str>) -> EventKind {
        let mut v = serde_json::json!({
            "type": "approval_received",
            "node_id": "n1",
            "user_id": "approver",
            "decision": "approved",
            "comment": null,
            "state_patch": null,
        });
        if let Some(d) = approved_digest {
            v["approved_digest"] = serde_json::json!(d);
        }
        serde_json::from_value(v).unwrap()
    }

    /// `action_digest` of every `ToolApprovalRequired` for `n1`, in order.
    async fn request_digests(
        backend: &Arc<InMemoryBackend>,
        eid: &ExecutionId,
    ) -> Vec<Option<String>> {
        backend
            .get_events(eid)
            .await
            .unwrap()
            .into_iter()
            .filter_map(|e| match e.kind {
                EventKind::ToolApprovalRequired {
                    node_id, context, ..
                } if node_id == "n1" => Some(
                    context
                        .get("action_digest")
                        .and_then(|d| d.as_str())
                        .map(String::from),
                ),
                _ => None,
            })
            .collect()
    }

    fn fired(exec: &CountingDispatchExecutor) -> usize {
        exec.calls.load(std::sync::atomic::Ordering::SeqCst)
    }

    /// Hold `n1` once and approve exactly what was requested.
    async fn hold_and_approve(
        backend: &Arc<InMemoryBackend>,
        eid: &ExecutionId,
        worker: &Worker,
    ) -> String {
        hold_and_approve_on(backend, eid, worker, None).await
    }

    /// [`hold_and_approve`] for an item dispatched with `input`.
    async fn hold_and_approve_on(
        backend: &Arc<InMemoryBackend>,
        eid: &ExecutionId,
        worker: &Worker,
        input: Option<serde_json::Value>,
    ) -> String {
        run_n1_on(backend, eid, worker, input).await;
        let digest = request_digests(backend, eid).await[0]
            .clone()
            .expect("the hold must carry an action_digest");
        append(backend, eid, approval(Some(&digest))).await;
        digest
    }

    #[tokio::test]
    async fn the_hold_records_an_action_digest() {
        let (backend, eid, worker, exec) = gated_setup().await;
        run_n1(&backend, &eid, &worker).await;
        let digests = request_digests(&backend, &eid).await;
        assert_eq!(digests.len(), 1);
        assert!(
            digests[0].as_deref().is_some_and(|d| d.len() == 64),
            "a sha256 hex action_digest in the request context: {digests:?}"
        );
        assert_eq!(fired(&exec), 0);
    }

    #[tokio::test]
    async fn an_approval_for_the_requested_action_fires_once() {
        let (backend, eid, worker, exec) = gated_setup().await;
        hold_and_approve(&backend, &eid, &worker).await;

        run_n1(&backend, &eid, &worker).await;

        assert_eq!(fired(&exec), 1);
        assert_eq!(
            request_digests(&backend, &eid).await.len(),
            1,
            "no re-request"
        );
    }

    /// The scheduler builds each item's payload from the run's state when it
    /// dispatches it. A state change after the decision that reaches the
    /// node's input reaches its payload, so the approval no longer covers it.
    #[tokio::test]
    async fn an_input_changed_after_approval_does_not_fire_and_re_requests() {
        let (backend, eid, worker, exec) = gated_setup().await;
        let approved = hold_and_approve_on(
            &backend,
            &eid,
            &worker,
            Some(serde_json::json!({ "amount": 10 })),
        )
        .await;

        run_n1_on(
            &backend,
            &eid,
            &worker,
            Some(serde_json::json!({ "amount": 1_000_000 })),
        )
        .await;

        assert_eq!(fired(&exec), 0, "the approval did not cover this input");
        let digests = request_digests(&backend, &eid).await;
        assert_eq!(digests.len(), 2, "a fresh request for the new input");
        assert_ne!(digests[1].as_deref(), Some(approved.as_str()));
        assert!(
            backend
                .claim_work_item("test-worker", &["default"])
                .await
                .unwrap()
                .is_none(),
            "the re-requesting item was settled, not left leased or requeued"
        );
    }

    /// The approval binds what the node is dispatched with, not the run's
    /// whole state: a sibling's write that does not reach this node's payload
    /// is not a change to this action.
    #[tokio::test]
    async fn a_state_change_outside_the_payload_does_not_void_the_approval() {
        let (backend, eid, worker, exec) = gated_setup().await;
        hold_and_approve_on(
            &backend,
            &eid,
            &worker,
            Some(serde_json::json!({ "amount": 10 })),
        )
        .await;
        append(
            &backend,
            &eid,
            EventKind::NodeCompleted {
                node_id: "sibling".into(),
                output: serde_json::json!({}),
                state_patch: serde_json::json!({ "unrelated": true }),
                duration_ms: 0,
                gen_ai_system: None,
                gen_ai_model: None,
                input_tokens: None,
                output_tokens: None,
                finish_reason: None,
                cost_usd: None,
                provenance: None,
                idempotency_key: None,
            },
        )
        .await;

        run_n1_on(
            &backend,
            &eid,
            &worker,
            Some(serde_json::json!({ "amount": 10 })),
        )
        .await;

        assert_eq!(fired(&exec), 1);
        assert_eq!(request_digests(&backend, &eid).await.len(), 1);
    }

    /// A sibling that completes in-process writes the engine's `__budget`
    /// bookkeeping into state. That is not a change to what the gated node
    /// would do, so it must not void the approval: on a busy parallel branch
    /// it would otherwise re-request forever.
    #[tokio::test]
    async fn engine_bookkeeping_after_approval_does_not_force_a_re_request() {
        let (backend, eid, worker, exec) = gated_setup().await;
        hold_and_approve_on(
            &backend,
            &eid,
            &worker,
            Some(serde_json::json!({ "amount": 10 })),
        )
        .await;

        // The sibling's bookkeeping lands in the state the next dispatch is
        // built from, so it is in this item's input.
        run_n1_on(
            &backend,
            &eid,
            &worker,
            Some(serde_json::json!({
                "amount": 10,
                "__budget": { "total_input_tokens": 512, "tool_call_count": 3 }
            })),
        )
        .await;

        assert_eq!(
            fired(&exec),
            1,
            "budget bookkeeping is not a change to the action"
        );
        assert_eq!(
            request_digests(&backend, &eid).await.len(),
            1,
            "no re-request"
        );
    }

    /// The exclusion is exactly the engine's keys, not every `__` key: user
    /// state may use the prefix, and a change to it still voids the approval.
    #[tokio::test]
    async fn a_user_key_with_the_engine_prefix_still_forces_a_re_request() {
        let (backend, eid, worker, exec) = gated_setup().await;
        hold_and_approve_on(
            &backend,
            &eid,
            &worker,
            Some(serde_json::json!({ "amount": 10 })),
        )
        .await;

        run_n1_on(
            &backend,
            &eid,
            &worker,
            Some(serde_json::json!({ "amount": 10, "__limits": {} })),
        )
        .await;

        assert_eq!(fired(&exec), 0);
        assert_eq!(request_digests(&backend, &eid).await.len(), 2);
    }

    #[tokio::test]
    async fn a_second_visit_needs_a_new_approval() {
        let (backend, eid, worker, exec) = gated_setup().await;
        hold_and_approve(&backend, &eid, &worker).await;
        run_n1(&backend, &eid, &worker).await;
        assert_eq!(fired(&exec), 1);

        // The node is visited again (a loop, or any re-enqueue). Same state, but
        // a later occurrence: the old approval must not replay.
        run_n1(&backend, &eid, &worker).await;

        assert_eq!(fired(&exec), 1, "no fire on the old approval");
        assert_eq!(request_digests(&backend, &eid).await.len(), 2);
    }

    #[tokio::test]
    async fn a_second_visit_on_identical_state_still_needs_a_new_approval() {
        // Isolates the occurrence component. In the test above the node's own
        // completion also changes the state (budget bookkeeping), which would
        // hide a digest that ignored the step. Here the completion is seeded
        // with an empty patch, so ONLY the step differs between the approved
        // occurrence and this one.
        let (backend, eid, worker, exec) = gated_setup().await;
        let first = jamjet_state::approvals::derive_action_digest(
            backend.as_ref(),
            &eid,
            "n1",
            &n1_definition(),
            &n1_payload(None),
        )
        .await
        .unwrap();
        append(
            &backend,
            &eid,
            EventKind::ToolApprovalRequired {
                node_id: "n1".into(),
                tool_name: "stub".into(),
                approver: "human".into(),
                context: serde_json::json!({ "node_id": "n1", "action_digest": first }),
            },
        )
        .await;
        append(&backend, &eid, approval(Some(&first))).await;
        append(
            &backend,
            &eid,
            EventKind::NodeCompleted {
                node_id: "n1".into(),
                output: serde_json::json!({}),
                state_patch: serde_json::json!({}),
                duration_ms: 0,
                gen_ai_system: None,
                gen_ai_model: None,
                input_tokens: None,
                output_tokens: None,
                finish_reason: None,
                cost_usd: None,
                provenance: None,
                idempotency_key: None,
            },
        )
        .await;
        let state_now = jamjet_state::materialize(backend.as_ref(), &eid)
            .await
            .unwrap()
            .current_state;
        assert_eq!(
            state_now,
            serde_json::json!({}),
            "precondition: state unchanged"
        );

        run_n1(&backend, &eid, &worker).await;

        assert_eq!(
            fired(&exec),
            0,
            "the first occurrence's approval must not replay"
        );
        assert_eq!(request_digests(&backend, &eid).await.len(), 2);
    }

    #[tokio::test]
    async fn a_legacy_approval_without_a_digest_re_requests() {
        let (backend, eid, worker, exec) = gated_setup().await;
        run_n1(&backend, &eid, &worker).await;
        append(&backend, &eid, approval(None)).await;

        run_n1(&backend, &eid, &worker).await;

        assert_eq!(fired(&exec), 0);
        assert_eq!(request_digests(&backend, &eid).await.len(), 2);
    }

    #[tokio::test]
    async fn an_approval_for_a_different_digest_re_requests() {
        let (backend, eid, worker, exec) = gated_setup().await;
        run_n1(&backend, &eid, &worker).await;
        append(&backend, &eid, approval(Some(&"0".repeat(64)))).await;

        run_n1(&backend, &eid, &worker).await;

        assert_eq!(fired(&exec), 0);
        assert_eq!(request_digests(&backend, &eid).await.len(), 2);
    }

    /// The approval was for the same run, occurrence, node id and state, but a
    /// different node BODY (another tool under the same id, as a re-registered
    /// IR would have had). It must not cover this node.
    #[tokio::test]
    async fn an_approval_for_a_different_node_definition_re_requests() {
        let (backend, eid, worker, exec) = gated_setup().await;
        run_n1(&backend, &eid, &worker).await;

        let ctx = backend
            .get_events(&eid)
            .await
            .unwrap()
            .into_iter()
            .find_map(|e| match e.kind {
                EventKind::ToolApprovalRequired { context, .. } => Some(context),
                _ => None,
            })
            .unwrap();
        assert_eq!(
            ctx["action_definition"],
            n1_definition(),
            "the request names the body"
        );

        let mut other = serde_json::to_value(gated_node_def()).unwrap();
        other["kind"]["tool_ref"] = serde_json::json!("payments.refund");
        let other_digest = jamjet_state::approvals::derive_action_digest(
            backend.as_ref(),
            &eid,
            "n1",
            &jamjet_state::approvals::definition_hash(&other),
            &n1_payload(None),
        )
        .await
        .unwrap();
        append(&backend, &eid, approval(Some(&other_digest))).await;

        run_n1(&backend, &eid, &worker).await;

        assert_eq!(
            fired(&exec),
            0,
            "an approval of another body must not fire this one"
        );
        assert_eq!(request_digests(&backend, &eid).await.len(), 2);
    }

    /// The digest cannot be computed (the node's occurrence count is
    /// unreadable): the node must not run, and no request is recorded for an
    /// action nobody can describe.
    async fn run_gated_on_failing_step_count(approve_first: bool) -> (usize, usize, bool) {
        use crate::test_support::FailingGetEvents;
        let backend = Arc::new(FailingGetEvents::failing_step_count());
        let eid = ExecutionId::new();
        backend
            .create_execution(sample_execution(&eid))
            .await
            .unwrap();
        backend
            .store_workflow(WorkflowDefinition {
                workflow_id: "test-wf".into(),
                version: "1.0.0".into(),
                ir: gated_ir_json(),
                created_at: Utc::now(),
                tenant_id: "default".into(),
            })
            .await
            .unwrap();
        if approve_first {
            for (seq, kind) in [
                EventKind::ToolApprovalRequired {
                    node_id: "n1".into(),
                    tool_name: "stub".into(),
                    approver: "human".into(),
                    context: serde_json::json!({ "action_digest": "d" }),
                },
                approval(Some("d")),
            ]
            .into_iter()
            .enumerate()
            {
                backend
                    .append_event(jamjet_state::Event::new(eid.clone(), seq as i64 + 1, kind))
                    .await
                    .unwrap();
            }
        }
        backend.enqueue_work_item(sample_item(&eid)).await.unwrap();
        let exec = CountingDispatchExecutor::default();
        let counter = exec.calls.clone();
        let worker = Worker::new(
            "test-worker".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor("tool", Arc::new(exec));
        let item = backend
            .claim_work_item("test-worker", &["default"])
            .await
            .unwrap()
            .expect("claimable");
        let result = worker.execute_item(item).await;
        let requests = backend
            .recorded(&eid)
            .await
            .iter()
            .filter(|e| matches!(e.kind, EventKind::ToolApprovalRequired { .. }))
            .count();
        (
            counter.load(std::sync::atomic::Ordering::SeqCst),
            requests,
            result.is_err(),
        )
    }

    #[tokio::test]
    async fn an_unreadable_occurrence_never_fires_an_approved_node() {
        let (fired, requests, errored) = run_gated_on_failing_step_count(true).await;
        assert_eq!(fired, 0, "fail closed: no digest, no fire");
        assert_eq!(requests, 1, "nothing new recorded");
        assert!(errored, "the item fails and retries rather than settling");
    }

    #[tokio::test]
    async fn an_unreadable_occurrence_records_no_request() {
        let (fired, requests, errored) = run_gated_on_failing_step_count(false).await;
        assert_eq!(fired, 0);
        assert_eq!(requests, 0, "no request without a digest");
        assert!(errored);
    }

    // ── run_item_for: one named item, run by the engine inside a request ──────

    fn only(eid: &ExecutionId, node: &str) -> jamjet_state::ClaimFilter {
        jamjet_state::ClaimFilter {
            execution_id: Some(eid.clone()),
            node_id: Some(node.to_string()),
        }
    }

    /// The nodes of `eid` that recorded a `NodeCompleted`, in order.
    async fn completed_nodes(backend: &Arc<InMemoryBackend>, eid: &ExecutionId) -> Vec<String> {
        backend
            .get_events(eid)
            .await
            .unwrap()
            .into_iter()
            .filter_map(|e| match e.kind {
                EventKind::NodeCompleted { node_id, .. } => Some(node_id.to_string()),
                _ => None,
            })
            .collect()
    }

    /// A second run of the same workflow, with its own `n1` item pending.
    async fn second_run(backend: &Arc<InMemoryBackend>) -> ExecutionId {
        let other = ExecutionId::new();
        backend
            .create_execution(sample_execution(&other))
            .await
            .unwrap();
        backend
            .enqueue_work_item(sample_item(&other))
            .await
            .unwrap();
        other
    }

    #[tokio::test]
    async fn run_item_for_runs_the_named_item_and_no_other() {
        // Eight runs, each with its own `n1` pending. The memory store
        // claims in no particular order, so a claim that ignored the run
        // named would take another one almost every time.
        let (backend, first) = setup_backend().await;
        let mut runs = vec![first];
        for _ in 0..7 {
            runs.push(second_run(&backend).await);
        }
        let worker = Worker::new(
            "engine-test".into(),
            backend.clone() as Arc<dyn StateBackend>,
            vec!["default".into()],
        )
        .register_executor("tool", Arc::new(NoopExecutor));

        // Newest first, one at a time: after each call exactly the runs
        // named so far have completed `n1`.
        for (done, run) in runs.iter().rev().enumerate() {
            assert_eq!(
                worker.run_item_for(&only(run, "n1")).await.unwrap(),
                Some(())
            );
            for (i, other) in runs.iter().rev().enumerate() {
                let expected: Vec<String> = if i <= done { vec!["n1".into()] } else { vec![] };
                assert_eq!(
                    completed_nodes(&backend, other).await,
                    expected,
                    "after naming {done} runs, run {i} (newest first)"
                );
            }
            // The named item is settled: naming it again finds nothing.
            assert_eq!(worker.run_item_for(&only(run, "n1")).await.unwrap(), None);
        }
        assert!(
            backend
                .claim_work_item("probe", &["default"])
                .await
                .unwrap()
                .is_none(),
            "every item was run"
        );
    }

    #[tokio::test]
    async fn run_item_for_with_no_matching_item_writes_nothing() {
        let (backend, a) = setup_backend().await;
        let worker = make_worker(backend.clone()).register_executor("tool", Arc::new(NoopExecutor));
        let before = backend.get_events(&a).await.unwrap().len();

        let ran = worker.run_item_for(&only(&a, "elsewhere")).await.unwrap();

        assert_eq!(ran, None);
        assert_eq!(backend.get_events(&a).await.unwrap().len(), before);
        assert_eq!(worker.items_finished(), 0, "nothing was taken to the end");
        assert!(
            backend
                .claim_work_item("probe", &["default"])
                .await
                .unwrap()
                .is_some(),
            "the item is still pending"
        );
    }

    #[tokio::test]
    async fn run_item_for_counts_the_item_it_finished() {
        let (backend, a) = setup_backend().await;
        let worker = make_worker(backend.clone()).register_executor("tool", Arc::new(NoopExecutor));
        worker.run_item_for(&only(&a, "n1")).await.unwrap();
        assert_eq!(worker.items_finished(), 1);
    }

    /// A node held for approval is raised once, and fires once when the
    /// approval for exactly that action is there. The filtered claim leaves
    /// the claim gate's mark on the item (`GateMark::Gating`); only the HTTP
    /// claim route reads it, and this path does not, so the second step is
    /// decided on the approval and nothing else.
    #[tokio::test]
    async fn run_item_for_holds_a_gated_node_once_and_fires_it_once_when_approved() {
        let (backend, eid, worker, exec) = gated_setup().await;
        backend.enqueue_work_item(sample_item(&eid)).await.unwrap();
        assert_eq!(
            worker.run_item_for(&only(&eid, "n1")).await.unwrap(),
            Some(())
        );
        let digests = request_digests(&backend, &eid).await;
        assert_eq!(digests.len(), 1, "one request");
        assert_eq!(fired(&exec), 0, "held, not fired");

        append(
            &backend,
            &eid,
            approval(Some(digests[0].as_deref().expect("a digest"))),
        )
        .await;
        backend.enqueue_work_item(sample_item(&eid)).await.unwrap();
        assert_eq!(
            worker.run_item_for(&only(&eid, "n1")).await.unwrap(),
            Some(())
        );

        assert_eq!(fired(&exec), 1, "fired once, on the approval");
        assert_eq!(
            request_digests(&backend, &eid).await.len(),
            1,
            "no re-request"
        );
    }
}
