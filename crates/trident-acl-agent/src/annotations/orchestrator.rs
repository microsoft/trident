//! The Trident ACL agent's reconcile loop: watches the Node's request
//! annotation, drives Trident (stage/finalize/rollback/commit) over gRPC,
//! and writes the status annotation back, including post-reboot.
//!
//! Implements the node-side control flow (covering the trigger
//! mechanism, stage/finalize/rollback split with post-reboot commit, and
//! rollback). See the design doc for the full state-machine rationale;
//! keep it in sync with this file if the design changes.

use std::{collections::BTreeMap, future, future::Future, time::Duration};

use anyhow::{anyhow, Context, Error};
use backoff::{backoff::Backoff, ExponentialBackoffBuilder};
use chrono::{DateTime, Utc};
use futures::StreamExt;
use k8s_openapi::api::core::v1::Node;
use log::{debug, error, info, warn};
use semver::Version;
use serde::Deserialize;
use serde_json::Value;
use tokio::{pin, select, task, time};
use tokio_util::sync::CancellationToken;
use url::Url;
use uuid::Uuid;

use osutils::{dependencies::Dependency, machine_id};
use trident_api::error::{HealthChecksError, ServicingError};
use trident_proto::v1::{RebootStatus, ServicingKind};

use crate::{
    annotations::{
        k8s::{K8sClientError, NodeClient},
        state::{PendingCommit, PersistentState, StateStore},
        AnnotationKeys, Operation, RequestedOperation, StatusCode, UpdateRequest, UpdateStatus,
        SCHEMA_VERSION,
    },
    core::{
        config::{AgentConfig, KubernetesConfig},
        cosi_sha384,
        nebraska::{CheckOutcome, Client as NebraskaClient, CookieStore, ProgressEvent},
        trident::{CompletedResponse, TridentClient, TridentClientError},
        version::{current_active_version, FALLBACK_ALWAYS_VERSION},
    },
    IdSource,
};

const FINAL_STATUS_PATCH_RETRIES: usize = 3;
const FINAL_STATUS_PATCH_BACKOFF: Duration = Duration::from_secs(2);
/// Initial delay between attempts in `get_node_with_retry`, which retries
/// indefinitely with capped exponential backoff and jitter - see that
/// function's docs.
const NODE_READ_BACKOFF: Duration = Duration::from_secs(2);
/// Cap on the backoff delay in `get_node_with_retry`, so retries never
/// slow to an unreasonably long cadence during an extended outage.
const NODE_READ_BACKOFF_MAX: Duration = Duration::from_secs(30);

/// After a Node is confirmed gone, logging "still waiting" at every
/// backoff tick (as often as every ~30s) would be log spam across a
/// long maintenance window. Only re-announce the wait at this cadence,
/// so the fact that the agent is still alive and looking stays visible
/// without flooding journald.
const NODE_GONE_REANNOUNCE_INTERVAL: Duration = Duration::from_secs(5 * 60);

/// Delay before re-establishing the Node watch stream after it ends on its
/// own (which shouldn't normally happen). Without this, a stream that keeps
/// ending immediately would otherwise spin in a tight reconnect loop.
const WATCH_STREAM_RESTART_BACKOFF: Duration = Duration::from_secs(2);

/// The machine-id source used for every Nebraska request this module makes,
/// event reports included. Must match the source used by `handle_stage`'s
/// initial `check_for_update` so all requests for a given node present the
/// same instance identity to Nebraska.
const NEBRASKA_MACHINE_ID_SOURCE: IdSource = IdSource::MachineIdHashed;

/// A single Nebraska event report to send, decoupled from the async
/// machinery that sends it (see `Orchestrator::report_nebraska_event`) so
/// the "what to report" decision can be made by plain, unit-testable
/// functions (`stage_nebraska_report`, `finalize_nebraska_report`,
/// `commit_nebraska_report` below).
#[derive(Debug, Clone, PartialEq, Eq)]
enum NebraskaReport {
    /// An in-flight progress event; see `nebraska::ProgressEvent`. Sending
    /// one commits the instance to eventually reporting a terminal event
    /// (`Completed` or `Failed`) too.
    Progress {
        version: Version,
        event: ProgressEvent,
    },
    /// The terminal "success" event, sent after a reboot onto the new
    /// version.
    Completed { previous: Version, current: Version },
    /// The terminal "failure" event. Clears Nebraska's `update_in_progress`
    /// for the instance so a later check can grant an update again -
    /// required to avoid permanently wedging the instance after a progress
    /// event was already sent.
    Failed { previous: Version, current: Version },
}

impl NebraskaReport {
    /// A short label for logging.
    fn label(&self) -> &'static str {
        match self {
            NebraskaReport::Progress { event, .. } => event.label(),
            NebraskaReport::Completed { .. } => "completed",
            NebraskaReport::Failed { .. } => "failed",
        }
    }
}

pub struct Orchestrator {
    config: AgentConfig,
    /// The agent's own Node name, resolved once at construction time (see
    /// `from_config`'s retry-with-backoff resolution) and held fixed for
    /// the orchestrator's whole lifetime - the identity this process
    /// reconciles against doesn't change without a restart.
    node_name: String,
    k8s: NodeClient,
    state: StateStore,
    /// Persists Nebraska's load-balancer affinity cookie across requests
    /// and reboots. Deliberately separate from `state`: see
    /// `core::nebraska::CookieStore`'s docs for why.
    nebraska_cookie: CookieStore,
    annotation_keys: AnnotationKeys,
}

impl Orchestrator {
    /// Builds the orchestrator, including resolving `node_name` - retrying
    /// indefinitely with the same capped-exponential-backoff-with-jitter
    /// policy as `get_node_with_retry`/`await_node_recreation` if
    /// `node_name_source` is `kubelet-cert` and the cert isn't readable yet
    /// (see `resolve_node_name_with_retry`). Returns `Ok(None)` if
    /// `shutdown` fires during that retry, mirroring
    /// `recover_from_trident_state`/`await_node_recreation`'s own
    /// `Ok(None)`/`Ok(false)` so `main.rs` can exit promptly instead of
    /// blocking indefinitely.
    pub async fn from_config(
        config: AgentConfig,
        shutdown: &CancellationToken,
    ) -> Result<Option<Self>, Error> {
        let Some(node_name) =
            Self::resolve_node_name_with_retry(&config.kubernetes, shutdown).await?
        else {
            return Ok(None);
        };
        let k8s = NodeClient::new(&config.kubernetes).await?;
        let annotation_keys = AnnotationKeys::new(&config.kubernetes.annotation_prefix);
        Ok(Some(Self {
            state: StateStore::new(config.orchestration.state_path.clone()),
            nebraska_cookie: CookieStore::new(config.orchestration.cookie_path.clone()),
            config,
            node_name,
            k8s,
            annotation_keys,
        }))
    }

    /// Resolves `node_name` once, retrying indefinitely (capped exponential
    /// backoff + jitter, same `NODE_READ_BACKOFF`/`NODE_READ_BACKOFF_MAX`
    /// policy as `get_node_with_retry`) if resolution fails - e.g.
    /// `node_name_source=kubelet-cert` and kubelet hasn't finished writing
    /// its client cert yet. Treated the same way a missing Node object
    /// (`NodeGone`) already is: a plausible, expected startup race to wait
    /// out, not a reason to crash the process. Races every sleep against
    /// `shutdown`, returning `Ok(None)` if it fires first.
    async fn resolve_node_name_with_retry(
        kubernetes: &KubernetesConfig,
        shutdown: &CancellationToken,
    ) -> Result<Option<String>, Error> {
        let mut backoff = ExponentialBackoffBuilder::new()
            .with_initial_interval(NODE_READ_BACKOFF)
            .with_max_interval(NODE_READ_BACKOFF_MAX)
            .with_multiplier(2.0)
            .with_randomization_factor(1.0)
            .with_max_elapsed_time(None)
            .build();
        loop {
            match kubernetes.resolve_node_name_once() {
                Ok(node_name) => return Ok(Some(node_name)),
                Err(err) => {
                    // `max_elapsed_time(None)` means `next_backoff()` never
                    // returns `None` in practice, but fall back to the cap
                    // instead of unwrapping, so this can't panic even if
                    // that invariant ever changes.
                    let delay = backoff.next_backoff().unwrap_or(NODE_READ_BACKOFF_MAX);
                    warn!(
                        "failed to resolve node_name (node_name_source={:?}), retrying in \
                         {delay:?}: {err:#}",
                        kubernetes.node_name_source
                    );
                    select! {
                        _ = shutdown.cancelled() => return Ok(None),
                        _ = time::sleep(delay) => {}
                    }
                }
            }
        }
    }

    /// Issues a real `systemctl reboot`. Routed through the repo's
    /// centralized dependency runner so a missing systemctl binary or
    /// non-zero exit produces the same uniform, actionable error type used
    /// everywhere else in the codebase (see crates/trident/src/reboot.rs for
    /// the same pattern).
    fn reboot(
        &self,
        operation: Operation,
        operation_id: &str,
        boot_marker: &str,
    ) -> Result<(), Error> {
        info!(
            "requesting systemctl reboot: operation={operation:?}, \
             operation_id={operation_id}, boot_id={boot_marker}"
        );
        let started = time::Instant::now();
        let result = Dependency::Systemctl
            .cmd()
            .arg("reboot")
            .run_and_check()
            .context("failed to issue systemctl reboot");
        match &result {
            Ok(()) => info!(
                "systemctl reboot returned successfully after {}: operation={operation:?}, \
                 operation_id={operation_id}, boot_id={boot_marker}",
                humantime::format_duration(started.elapsed())
            ),
            Err(err) => error!(
                "systemctl reboot failed after {}: operation={operation:?}, \
                 operation_id={operation_id}, boot_id={boot_marker}: {err:#}",
                humantime::format_duration(started.elapsed())
            ),
        }
        result
    }

    /// Drives the agent until `shutdown` is cancelled (e.g. SIGTERM/SIGINT,
    /// see `main.rs`) or a reboot is armed. A Node 404 (`NodeGone`) is no
    /// longer treated as a reason to exit the process (see `await_node_recreation`
    /// for why, and `config::OrchestrationConfig::node_gone_max_wait` for the
    /// opt-in bound on how long this will wait before giving up): the
    /// orchestrator parks until the Node reappears (or was never really
    /// gone - a transient 404), then re-runs startup recovery and re-opens
    /// the watch from scratch. This is safe because nothing here caches k8s
    /// state across the gap: the Node snapshot is always re-read fresh, and
    /// `state.json` (pendingCommit / completed cache) is purely local and
    /// untouched by a 404.
    ///
    /// `recover_from_trident_state` and `reconcile_node` are themselves
    /// raced against `shutdown` below (rather than just awaited), so a
    /// SIGTERM/SIGINT during a long-running stage/finalize/rollback/commit
    /// RPC still makes `run()` return promptly instead of blocking for up
    /// to `OrchestrationConfig::stage_timeout`/`finalize_timeout`. Dropping
    /// that in-flight RPC this way is safe for the same reason an
    /// ungraceful kill of the agent already was before this change: every
    /// servicing operation is resumable from `state.json`
    /// (`PendingCommit`/completed cache) or reconstructable from tridentd's
    /// own state (see `resume_pending_commit` and
    /// `reconstruct_without_state`), and nothing here commits agent-local
    /// state until after the RPC returns - so there is no partial write to
    /// clean up, only a retry to make on next start.
    pub async fn run(&self, shutdown: CancellationToken) -> Result<(), Error> {
        loop {
            let recovery_result = select! {
                _ = shutdown.cancelled() => {
                    info!(
                        "shutdown requested while recovering trident state; exiting (any \
                         in-flight post-reboot commit resumes from state.json on next start)"
                    );
                    return Ok(());
                }
                result = self.recover_from_trident_state(&shutdown) => result,
            };
            match recovery_result {
                Ok(Some(LoopControl::Continue)) => {}
                Ok(Some(LoopControl::ExitForReboot)) => {
                    info!(
                        "exiting annotation loop after successful reboot invocation during startup recovery"
                    );
                    return Ok(());
                }
                Ok(None) => return Ok(()), // shutdown requested while recovering
                Err(err) => {
                    if self.is_node_gone_error(&err) {
                        if !self.await_node_recreation(&shutdown).await? {
                            return Ok(()); // shutdown requested while waiting
                        }
                        continue;
                    }
                    return Err(err);
                }
            }
            let mut stream = self.k8s.watch_node(self.node_name.clone());
            // Watch-stream errors are tolerated indefinitely, so a transient
            // reconnect hiccup doesn't abort the whole orchestrator the way a
            // bare `node?` would. No extra sleep here (unlike
            // `get_node_with_retry`): `kube::runtime::watcher`'s own
            // `default_backoff()` (see `k8s::NodeClient::watch_node`) already
            // delays before the stream's next reconnect attempt, so sleeping
            // here as well would only stack a second, redundant delay on top
            // of it.
            //
            // A bounded give-up-eventually budget for this loop was tried and
            // repeatedly found to be unsound: a long-lived watch has no clean
            // notion of "consecutive" failures like a one-shot retry does - a
            // quiet Node produces no stream item on a successful reconnect, so
            // there's no reliable signal to tell an isolated, otherwise-healthy
            // blip apart from a genuinely ongoing outage. Retrying forever here
            // is the simple, correct choice until a real need for a bound (and
            // a real recovery signal to bound it safely) arises. A running
            // `errors_since_last_node_event` count is still logged with every
            // failure - purely for operator visibility into an ongoing outage -
            // but nothing here decides anything based on it. Note this counts
            // errors since the last *Node event*, not truly consecutive
            // failures: a healthy reconnect between two errors produces no
            // stream item, so it wouldn't reset this counter either.
            let mut errors_since_last_node_event = 0u64;
            let mut node_gone = false;
            loop {
                let item = select! {
                    _ = shutdown.cancelled() => {
                        info!(
                            "shutdown requested while watching node {}",
                            self.node_name
                        );
                        return Ok(());
                    }
                    item = stream.next() => item,
                };
                let Some(item) = item else {
                    break; // stream ended on its own
                };
                let node = match item {
                    Ok(node) => {
                        errors_since_last_node_event = 0;
                        node
                    }
                    Err(err) => {
                        let err: Error = err.into();
                        if self.is_node_gone_error(&err) {
                            node_gone = true;
                            break;
                        }
                        errors_since_last_node_event += 1;
                        warn!(
                            "transient error watching node {} (errors since last node event: {errors_since_last_node_event}): {err:#}",
                            self.node_name
                        );
                        continue;
                    }
                };
                let reconcile_result = select! {
                    _ = shutdown.cancelled() => {
                        info!(
                            "shutdown requested while reconciling node {}; exiting (any \
                             in-flight stage/finalize/rollback/commit resumes from \
                             state.json on next start)",
                            self.node_name
                        );
                        return Ok(());
                    }
                    result = self.reconcile_node(&node) => result,
                };
                match reconcile_result {
                    Ok(LoopControl::Continue) => {}
                    Ok(LoopControl::ExitForReboot) => {
                        info!(
                            "exiting annotation loop after successful reboot invocation during node reconciliation"
                        );
                        return Ok(());
                    }
                    Err(err) => {
                        if self.is_node_gone_error(&err) {
                            node_gone = true;
                            break;
                        }
                        return Err(err);
                    }
                }
            }
            if node_gone {
                if !self.await_node_recreation(&shutdown).await? {
                    return Ok(());
                }
                continue;
            }
            // Stream ended on its own (shouldn't normally happen). Back off
            // briefly before re-establishing it defensively, so a stream that
            // keeps ending immediately doesn't spin in a tight retry loop.
            select! {
                _ = shutdown.cancelled() => return Ok(()),
                _ = time::sleep(WATCH_STREAM_RESTART_BACKOFF) => {}
            }
        }
    }

    /// Parks here while the agent's own Node object doesn't exist, polling
    /// with the same capped-exponential-backoff-with-jitter policy used by
    /// `get_node_with_retry`, until either the Node reappears (`Ok(true)`),
    /// `shutdown` is cancelled (`Ok(false)`), or
    /// `config.orchestration.node_gone_max_wait` elapses without the Node
    /// coming back (`Err`, preserving the old fail-fast/exit behavior as an
    /// opt-in bound - see that field's docs). With no bound configured
    /// (the default), this waits indefinitely: at most one cheap GET every
    /// `NODE_READ_BACKOFF_MAX`, an acceptable idle cost in exchange for not
    /// permanently killing the agent on a transient 404 or a delete+recreate.
    async fn await_node_recreation(&self, shutdown: &CancellationToken) -> Result<bool, Error> {
        let node_name = &self.node_name;
        info!("node {node_name} no longer exists; waiting for it to reappear");
        let started = time::Instant::now();
        let mut last_announced = started;
        let max_wait = self.config.orchestration.node_gone_max_wait;
        // Fixed deadline derived once up front, rather than re-deriving a
        // "remaining time" from `started.elapsed()` on every iteration: lets
        // us cap each sleep to the remaining budget below, so `max_wait`
        // behaves as a true upper bound instead of being exceedable by up to
        // one backoff interval.
        let deadline = max_wait.map(|m| started + m);
        let mut backoff = ExponentialBackoffBuilder::new()
            .with_initial_interval(NODE_READ_BACKOFF)
            .with_max_interval(NODE_READ_BACKOFF_MAX)
            .with_multiplier(2.0)
            .with_randomization_factor(1.0)
            .with_max_elapsed_time(None)
            .build();
        loop {
            let delay = backoff.next_backoff().unwrap_or(NODE_READ_BACKOFF_MAX);
            let delay = match deadline {
                Some(deadline) => {
                    let now = time::Instant::now();
                    if now >= deadline {
                        return Err(Self::node_gone_deadline_error(node_name, max_wait));
                    }
                    delay.min(deadline - now)
                }
                None => delay,
            };
            select! {
                _ = shutdown.cancelled() => {
                    info!("shutdown requested while waiting for node {node_name} to reappear");
                    return Ok(false);
                }
                _ = time::sleep(delay) => {}
            }
            let get_result = select! {
                _ = shutdown.cancelled() => {
                    info!("shutdown requested while polling for node {node_name} recreation");
                    return Ok(false);
                }
                // Also bound the GET itself by the deadline, not just the
                // pre-sleep check above: without this branch, a stalled API
                // server could hold this future past `max_wait` indefinitely,
                // defeating the whole point of `node_gone_max_wait` as an
                // upper bound.
                _ = Self::until_deadline(deadline) => {
                    return Err(Self::node_gone_deadline_error(node_name, max_wait));
                }
                result = self.k8s.get_node(node_name) => result,
            };
            match get_result {
                Ok(_) => {
                    info!(
                        "node {node_name} reappeared after {}; resuming",
                        humantime::format_duration(started.elapsed())
                    );
                    return Ok(true);
                }
                Err(K8sClientError::NodeGone) => {
                    if last_announced.elapsed() >= NODE_GONE_REANNOUNCE_INTERVAL {
                        info!(
                            "still waiting for node {node_name} to reappear ({} elapsed)",
                            humantime::format_duration(started.elapsed())
                        );
                        last_announced = time::Instant::now();
                    }
                }
                Err(err) => {
                    warn!("transient error polling for node {node_name} recreation: {err:#}");
                }
            }
        }
    }

    /// Resolves to nothing until `deadline` (if any) is reached, so it can
    /// be used as a `select!` branch that bounds another future by a
    /// possibly-absent deadline. Never resolves when `deadline` is `None`
    /// (an unconfigured `node_gone_max_wait` means "wait indefinitely"),
    /// mirroring the same `Option` semantics used for the pre-sleep check
    /// above.
    async fn until_deadline(deadline: Option<time::Instant>) {
        match deadline {
            Some(deadline) => time::sleep_until(deadline).await,
            None => future::pending().await,
        }
    }

    /// Builds the "gave up waiting for the node to reappear" error, shared
    /// between the pre-sleep deadline check and the deadline branch that
    /// bounds the recreation GET itself, so the message can't drift between
    /// the two call sites.
    fn node_gone_deadline_error(node_name: &str, max_wait: Option<Duration>) -> Error {
        anyhow!(
            "node {node_name} did not reappear within {} (TRIDENT_ACL_AGENT_ORCHESTRATION_NODE_GONE_MAX_WAIT); giving up",
            humantime::format_duration(
                max_wait.expect("deadline is only set when max_wait is set")
            )
        )
    }

    /// Startup recovery. Order matters: a pending post-reboot `commit()` is
    /// resumed *before* the first Kubernetes call, since `commit()` is a
    /// purely local `tridentd` gRPC call and is exactly the time-sensitive
    /// step a k8s outage must not block (a node left uncommitted risks a
    /// second reboot silently falling back to the old slot). Only
    /// *publishing* the resulting status annotation needs k8s, and that
    /// publish is already best-effort/retried (see
    /// `best_effort_publish_terminal`), so deferring the k8s read this far
    /// costs nothing when k8s is healthy and avoids a crash-loop when it
    /// isn't. Returns `Ok(None)` if `shutdown` fires while retrying the
    /// Node read, mirroring `await_node_recreation`'s `Ok(false)` so `run()`
    /// can exit promptly instead of blocking on an indefinite retry loop.
    async fn recover_from_trident_state(
        &self,
        shutdown: &CancellationToken,
    ) -> Result<Option<LoopControl>, Error> {
        let persisted = self.state.load()?;

        if let Some(pending) = persisted.pending_commit.clone() {
            self.resume_pending_commit(pending).await?;
            return Ok(Some(LoopControl::Continue));
        }

        let Some(node) = self.get_node_with_retry(&self.node_name, shutdown).await? else {
            return Ok(None); // shutdown requested while retrying
        };
        let snapshot = Snapshot::from_node(&node, &self.annotation_keys);

        if let Some(request) = snapshot.request.clone() {
            if let Some(entry) = persisted.completed.get(&request.operation_id) {
                if let Some(commit) = entry.commit.clone() {
                    let matches = snapshot
                        .commit_status
                        .as_ref()
                        .is_some_and(|current| current.same_content(&commit));
                    if !matches {
                        self.publish_status(&commit).await?;
                    }
                }
                if let Some(operation) = entry.operation.clone() {
                    let matches = snapshot
                        .operation_status
                        .as_ref()
                        .is_some_and(|current| current.same_content(&operation));
                    if !matches {
                        self.publish_status(&operation).await?;
                    }
                    return Ok(Some(LoopControl::Continue));
                }
            }
        }

        if let Some(request) = snapshot.request {
            return self
                .reconstruct_without_pending_record(&request, snapshot.operation_status.as_ref())
                .await
                .map(Some);
        }
        Ok(Some(LoopControl::Continue))
    }

    async fn reconcile_node(&self, node: &Node) -> Result<LoopControl, Error> {
        let snapshot = Snapshot::from_node(node, &self.annotation_keys);
        debug!(
            "received node update: request={:?} operation_status={:?} commit_status={:?}",
            snapshot.request, snapshot.operation_status, snapshot.commit_status
        );
        let persisted = self.state.load()?;

        if let Some(invalid) = snapshot.invalid_request {
            if let Some(status) = invalid.status_to_publish(&persisted) {
                self.record_and_publish(status).await?;
            }
            return Ok(LoopControl::Continue);
        }

        let Some(request) = snapshot.request.clone() else {
            return Ok(LoopControl::Continue);
        };

        let cached = persisted
            .completed
            .get(&request.operation_id)
            .and_then(|entry| entry.operation.clone());
        if let Some(status) = cached {
            let matches = snapshot
                .operation_status
                .as_ref()
                .is_some_and(|current| current.same_content(&status));
            if !matches {
                self.publish_status(&status).await?;
            }
            return Ok(LoopControl::Continue);
        }

        if let Some(pending) = persisted.pending_commit.as_ref() {
            // Reject on operationId, not nodeUpdateId: the actual conflict
            // this guard exists to prevent is "a second finalize/rollback
            // starts while one is still waiting for its post-reboot
            // commit" (the in-flight conflict rule).
            // Keying on nodeUpdateId alone let a retried/re-issued request
            // that reused the same nodeUpdateId but a new operationId slip
            // through this guard entirely and re-enter handle_finalize/
            // handle_rollback concurrently with the still-outstanding
            // original operation.
            if request.operation_id != pending.request.operation_id {
                let started = Utc::now();
                let status = UpdateStatus::new(
                    &request,
                    request.operation.into(),
                    request.operation_id.clone(),
                    StatusCode::InvalidRequest,
                    format!(
                        "another finalize/rollback (operationId {}) is waiting for post-reboot commit",
                        pending.request.operation_id
                    ),
                    pending.from_version.clone(),
                    pending.to_version.clone(),
                    started,
                    Some(Utc::now()),
                );
                self.record_and_publish(status).await?;
                return Ok(LoopControl::Continue);
            }
            // Same operationId as the outstanding pendingCommit: this is a
            // retry/re-issue of the operation already armed and waiting on
            // (or ready to resume) its post-reboot commit, not a new
            // finalize/rollback to drive from scratch. Falling through to
            // handle_finalize/handle_rollback below would re-run
            // UpdateFinalize/RollbackFinalize against a boot that may
            // already be armed or in flight, and on failure would
            // clear_pending_commit and discard a boot the firmware still
            // has queued. Resume it the same way startup recovery does
            // instead.
            self.resume_pending_commit(pending.clone()).await?;
            return Ok(LoopControl::Continue);
        }

        match request.operation {
            RequestedOperation::Stage => {
                self.handle_stage(request).await?;
                Ok(LoopControl::Continue)
            }
            RequestedOperation::Finalize => self.handle_finalize(request).await,
            RequestedOperation::Rollback => self.handle_rollback(request).await,
        }
    }

    /// Resolves which Nebraska endpoint to use for `request`: its own
    /// `server` field. Every Nebraska call this `nodeUpdateId` makes -
    /// stage's update check plus every progress/completion event report -
    /// must go through this resolver rather than reading
    /// `self.config.nebraska.endpoint` directly, since Nebraska's
    /// per-instance state is tied to one specific server: mixing endpoints
    /// across one update's lifecycle would split that state across two
    /// servers.
    ///
    /// `stage`/`finalize` requests must
    /// carry `server` and there is deliberately no static-config fallback
    /// here: a fallback would let a node update from a source AKS-RP did
    /// not choose. `UpdateRequest::validate()` already rejects a
    /// stage/finalize missing it with `InvalidRequest` before the
    /// orchestrator ever reaches this resolver, so `None` here should not
    /// happen in practice; callers still treat it as absent (rather than
    /// panicking) as defense in depth.
    fn resolve_nebraska_endpoint(&self, request: &UpdateRequest) -> Option<Url> {
        request.server.clone()
    }

    /// Resolves which Nebraska app id to use for `request`: its own `appId`
    /// field. Same stage/finalize-required, no-fallback rules as
    /// [`resolve_nebraska_endpoint`] - see its docs.
    fn resolve_nebraska_app_id(&self, request: &UpdateRequest) -> Option<String> {
        request.app_id.clone()
    }

    /// Resolves which Nebraska track to use for `request`: its own `track`
    /// field. Same stage/finalize-required, no-fallback rules as
    /// [`resolve_nebraska_endpoint`] - see its docs.
    fn resolve_nebraska_track(&self, request: &UpdateRequest) -> Option<String> {
        request.track.clone()
    }

    async fn handle_stage(&self, request: UpdateRequest) -> Result<(), Error> {
        let started = Utc::now();
        let from_version = Some(current_active_version()?);
        let to_version = request.target_version.clone();
        if from_version == to_version {
            let status = UpdateStatus::new(
                &request,
                Operation::Stage,
                request.operation_id.clone(),
                StatusCode::AlreadyAtTarget,
                "node already running requested target version",
                from_version,
                to_version,
                started,
                Some(Utc::now()),
            );
            self.record_and_publish(status).await?;
            return Ok(());
        }

        let in_progress = UpdateStatus::new(
            &request,
            Operation::Stage,
            request.operation_id.clone(),
            StatusCode::InProgress,
            "staging update",
            from_version.clone(),
            to_version.clone(),
            started,
            None,
        );
        self.publish_status(&in_progress).await?;
        // UpdateRequest::validate() already requires server/appId/track for
        // stage/finalize before this handler is ever reached (see
        // resolve_nebraska_endpoint's docs), so treat a missing one here as
        // an agent-internal error rather than silently defaulting - there
        // is deliberately no static-config fallback for the annotation flow.
        let endpoint = self.resolve_nebraska_endpoint(&request).ok_or_else(|| {
            anyhow!(
                "stage request has no request.server despite passing validation (nodeUpdateId {})",
                request.node_update_id
            )
        })?;
        let app_id = self.resolve_nebraska_app_id(&request).ok_or_else(|| {
            anyhow!(
                "stage request has no request.appId despite passing validation (nodeUpdateId {})",
                request.node_update_id
            )
        })?;
        let track = self.resolve_nebraska_track(&request).ok_or_else(|| {
            anyhow!(
                "stage request has no request.track despite passing validation (nodeUpdateId {})",
                request.node_update_id
            )
        })?;
        let machine_id = crate::build_machine_id(NEBRASKA_MACHINE_ID_SOURCE)?;
        let current_version = parse_nebraska_version(&from_version, "stage current version")
            .unwrap_or_else(|| {
                Version::parse(FALLBACK_ALWAYS_VERSION)
                    .expect("invariant: FALLBACK_ALWAYS_VERSION is valid semver")
            });
        let cookie_enabled = self.config.orchestration.cookie_enabled;
        let cookie_store = self.nebraska_cookie.clone();
        let cookie_lifetime = self.config.orchestration.cookie_lifetime;
        let outcome = task::spawn_blocking({
            let current_version = current_version.clone();
            move || {
                let mut client = NebraskaClient::new(endpoint, app_id, track, machine_id);
                if cookie_enabled {
                    client = client.with_cookie_store(cookie_store, cookie_lifetime);
                }
                client.check_for_update(&current_version)
            }
        })
        .await
        .context("Nebraska query task panicked")?
        .context("Nebraska query failed")?;
        let offered = match outcome {
            CheckOutcome::UpToDate => {
                let status = UpdateStatus::new(
                    &request,
                    Operation::Stage,
                    request.operation_id.clone(),
                    StatusCode::OperationFailed,
                    "Nebraska currently offers no update for the requested target",
                    from_version,
                    to_version,
                    started,
                    Some(Utc::now()),
                );
                self.record_and_publish(status).await?;
                return Ok(());
            }
            CheckOutcome::UpdateInProgress => {
                // A prior stage attempt reported DownloadStarted to
                // Nebraska (below) but never followed up with a terminal
                // event - e.g. the agent was killed, or the node rebooted,
                // mid-download, before update_stage returned. Nebraska's
                // update_in_progress flag for this instance never clears
                // on its own: its documented self-heal only fires once the
                // instance checks in *at the new version*, which can't
                // happen because the update never actually installed. Left
                // alone, every later stage attempt would hit this same
                // branch forever with no way out. Send the compensating
                // Failed event (documented at nebraska::client as clearing
                // update_in_progress and re-arming the instance) before
                // reporting failure, so a subsequent stage (new
                // operationId) has a real chance to succeed instead of
                // being permanently wedged.
                self.report_nebraska_event(
                    &request,
                    NebraskaReport::Failed {
                        previous: current_version.clone(),
                        current: current_version.clone(),
                    },
                )
                .await;
                let status = UpdateStatus::new(
                    &request,
                    Operation::Stage,
                    request.operation_id.clone(),
                    StatusCode::OperationFailed,
                    "Nebraska reported an update already in progress for this instance; cleared the stuck in-progress state so a retried stage can succeed",
                    from_version,
                    to_version,
                    started,
                    Some(Utc::now()),
                );
                self.record_and_publish(status).await?;
                return Ok(());
            }
            CheckOutcome::UpdateAvailable(offer) => offer,
        };
        if request.target_version.as_deref() != Some(offered.version.to_string().as_str()) {
            let status = UpdateStatus::new(
                &request,
                Operation::Stage,
                request.operation_id.clone(),
                StatusCode::InvalidRequest,
                format!(
                    "requested target version {:?} but Nebraska offers {}",
                    request.target_version, offered.version
                ),
                from_version,
                to_version,
                started,
                Some(Utc::now()),
            );
            self.record_and_publish(status).await?;
            return Ok(());
        }

        // Nebraska's reported hash is required, not optional: it is Trident's
        // only signal to verify the downloaded image's identity before
        // installing it, so a missing/unusable hash is a hard failure here
        // rather than a silently-skipped check. Checked before the
        // DownloadStarted event below so a bad hash fails the request instead
        // of reporting a download that will never usefully start.
        let hash = match cosi_sha384::resolve_cosi_sha384(
            &offered.primary,
            self.config.cosi_sha384.source,
        )
        .map_err(|err| err.to_string())
        {
            Ok(hash) => hash,
            Err(err) => {
                let status = UpdateStatus::new(
                    &request,
                    Operation::Stage,
                    request.operation_id.clone(),
                    StatusCode::OperationFailed,
                    format!(
                        "Nebraska did not report a usable package hash for '{}': {err}",
                        offered.primary.name
                    ),
                    from_version,
                    to_version,
                    started,
                    Some(Utc::now()),
                );
                self.record_and_publish(status).await?;
                return Ok(());
            }
        };

        let current_ver = parse_nebraska_version(&from_version, "stage");
        if let Some(ref v) = current_ver {
            self.report_nebraska_event(
                &request,
                NebraskaReport::Progress {
                    version: v.clone(),
                    event: ProgressEvent::DownloadStarted,
                },
            )
            .await;
        }

        let mut client = TridentClient::connect(&self.config.trident.socket).await?;
        let result = self
            .run_with_status_heartbeat(
                in_progress,
                client.update_stage(
                    &offered.primary.url,
                    Some(hash.as_str()),
                    self.config.orchestration.stage_timeout,
                ),
            )
            .await;
        if let Some(ref v) = current_ver {
            self.report_nebraska_event(&request, stage_nebraska_report(v, &result))
                .await;
        }
        let status = stage_result_to_status(&request, from_version, to_version, started, result);
        self.record_and_publish(status).await
    }

    async fn handle_finalize(&self, request: UpdateRequest) -> Result<LoopControl, Error> {
        let started = Utc::now();
        let from_version = Some(current_active_version()?);
        let to_version = request.target_version.clone();
        if from_version == to_version {
            let status = UpdateStatus::new(
                &request,
                Operation::Finalize,
                request.operation_id.clone(),
                StatusCode::AlreadyAtTarget,
                "node already running requested target version",
                from_version,
                to_version,
                started,
                Some(Utc::now()),
            );
            self.record_and_publish(status).await?;
            return Ok(LoopControl::Continue);
        }

        let completed = self.state.load()?.completed;
        let staged = completed
            .values()
            .filter_map(|entry| entry.operation.as_ref())
            .find(|status| {
                status.node_update_id == request.node_update_id
                    && status.operation == Operation::Stage
                    && matches!(
                        status.code,
                        StatusCode::Success | StatusCode::AlreadyAtTarget
                    )
            });
        let staged = match staged {
            None => {
                let status = UpdateStatus::new(
                    &request,
                    Operation::Finalize,
                    request.operation_id.clone(),
                    StatusCode::NotStaged,
                    "finalize requested without prior successful stage for nodeUpdateId",
                    from_version,
                    to_version,
                    started,
                    Some(Utc::now()),
                );
                self.record_and_publish(status).await?;
                return Ok(LoopControl::Continue);
            }
            Some(staged) => staged,
        };
        if staged.to_version != to_version {
            let status = UpdateStatus::new(
            &request,
            Operation::Finalize,
            request.operation_id.clone(),
            StatusCode::InvalidRequest,
            format!(
                "finalize targetVersion {:?} does not match the version staged for this nodeUpdateId ({:?})",
                to_version, staged.to_version
            ),
            from_version,
            to_version,
            started,
            Some(Utc::now()),
        );
            self.record_and_publish(status).await?;
            return Ok(LoopControl::Continue);
        }

        let in_progress = UpdateStatus::new(
            &request,
            Operation::Finalize,
            request.operation_id.clone(),
            StatusCode::InProgress,
            "finalizing update",
            from_version.clone(),
            to_version.clone(),
            started,
            None,
        );
        self.publish_status(&in_progress).await?;
        let current_ver = parse_nebraska_version(&from_version, "finalize");
        let mut client = TridentClient::connect(&self.config.trident.socket).await?;
        let result = self
            .run_with_status_heartbeat(
                in_progress,
                client.update_finalize(self.config.orchestration.finalize_timeout),
            )
            .await;
        match &result {
            Ok(response) => info!(
                "Trident update finalize returned: operation_id={}, reboot_status={:?}",
                request.operation_id, response.reboot_status
            ),
            Err(err) => error!(
                "Trident update finalize failed: operation_id={}: {err:#}",
                request.operation_id
            ),
        }
        if let Some(ref v) = current_ver {
            self.report_nebraska_event(&request, finalize_nebraska_report(v, &result))
                .await;
        }
        match result {
            Ok(response) if response.reboot_status == RebootStatus::RebootRequired => {
                let boot_marker = current_boot_marker()?;
                self.state.set_pending_commit(PendingCommit {
                    request: request.clone(),
                    operation_id: request.operation_id.clone(),
                    operation: Operation::Finalize,
                    from_version: from_version.clone(),
                    to_version: to_version.clone(),
                    started_utc: started,
                    boot_marker: boot_marker.clone(),
                })?;
                let terminal = finalize_success_status(
                    &request,
                    from_version.clone(),
                    to_version.clone(),
                    started,
                );
                if let Err(err) = self.state.remember_completed(terminal.clone()) {
                    warn!("failed to record finalize completion in state.json: {err}");
                }
                self.best_effort_publish_terminal(&terminal).await;
                match self.reboot(Operation::Finalize, &request.operation_id, &boot_marker) {
                    Ok(()) => Ok(LoopControl::ExitForReboot),
                    Err(err) => {
                        if let Some(ref v) = current_ver {
                            self.report_nebraska_event(
                                &request,
                                NebraskaReport::Failed {
                                    previous: v.clone(),
                                    current: v.clone(),
                                },
                            )
                            .await;
                        }
                        let status = UpdateStatus::new(
                            &request,
                            Operation::Finalize,
                            request.operation_id.clone(),
                            StatusCode::AgentInternalError,
                            format!("finalize succeeded but reboot failed: {err}"),
                            from_version,
                            to_version,
                            started,
                            Some(Utc::now()),
                        );
                        self.state
                            .remember_completed_and_clear_pending(status.clone())?;
                        self.best_effort_publish_terminal(&status).await;
                        Ok(LoopControl::Continue)
                    }
                }
            }
            Ok(_) => {
                // update_finalize returned success but did not report a
                // reboot as required - nothing was actually armed (e.g.
                // nothing staged to finalize; mirrors handle_rollback's
                // ManualRollbackAb check below). Trident's own response is
                // the authoritative signal for whether a reboot was armed;
                // treating any Ok(_) here as "boot armed" would let a no-op
                // finalize produce a false-positive Success with no reboot
                // ever following it.
                let status = UpdateStatus::new(
                    &request,
                    Operation::Finalize,
                    request.operation_id.clone(),
                    StatusCode::NotStaged,
                    "finalize completed without arming a reboot (nothing to finalize)",
                    from_version,
                    to_version,
                    started,
                    Some(Utc::now()),
                );
                self.record_and_publish(status).await?;
                Ok(LoopControl::Continue)
            }
            Err(err) => {
                self.state.clear_pending_commit()?;
                let status =
                    finalize_failure_status(&request, from_version, to_version, started, &err);
                self.record_and_publish(status).await?;
                Ok(LoopControl::Continue)
            }
        }
    }

    async fn handle_rollback(&self, request: UpdateRequest) -> Result<LoopControl, Error> {
        let started = Utc::now();
        let from_version = Some(current_active_version()?);

        let mut client = TridentClient::connect(&self.config.trident.socket).await?;

        let staging = UpdateStatus::new(
            &request,
            Operation::Rollback,
            request.operation_id.clone(),
            StatusCode::InProgress,
            "staging rollback",
            from_version.clone(),
            None,
            started,
            None,
        );
        self.publish_status(&staging).await?;

        let stage_response = match self
            .run_with_status_heartbeat(
                staging,
                client.rollback_stage(self.config.orchestration.stage_timeout),
            )
            .await
        {
            Ok(response) => response,
            Err(err) => {
                let status = rollback_stage_failure_status(&request, from_version, started, &err);
                self.record_and_publish(status).await?;
                return Ok(LoopControl::Continue);
            }
        };

        if !matches!(
            stage_response.servicing_kind,
            Some(ServicingKind::ManualRollbackAb)
        ) {
            let status = UpdateStatus::new(
                &request,
                Operation::Rollback,
                request.operation_id.clone(),
                StatusCode::OperationFailed,
                "no AB rollback available to perform for this node",
                from_version,
                None,
                started,
                Some(Utc::now()),
            );
            self.record_and_publish(status).await?;
            return Ok(LoopControl::Continue);
        }

        let finalizing = UpdateStatus::new(
            &request,
            Operation::Rollback,
            request.operation_id.clone(),
            StatusCode::InProgress,
            "finalizing rollback",
            from_version.clone(),
            None,
            started,
            None,
        );
        self.publish_status(&finalizing).await?;
        match self
            .run_with_status_heartbeat(
                finalizing,
                client.rollback_finalize(self.config.orchestration.finalize_timeout),
            )
            .await
        {
            Ok(_) => {
                let boot_marker = current_boot_marker()?;
                self.state.set_pending_commit(PendingCommit {
                    request: request.clone(),
                    operation_id: request.operation_id.clone(),
                    operation: Operation::Rollback,
                    from_version: from_version.clone(),
                    to_version: None,
                    started_utc: started,
                    boot_marker: boot_marker.clone(),
                })?;
                let terminal =
                    rollback_finalize_success_status(&request, from_version.clone(), started);
                if let Err(err) = self.state.remember_completed(terminal.clone()) {
                    warn!("failed to record rollback completion in state.json: {err}");
                }
                self.best_effort_publish_terminal(&terminal).await;
                match self.reboot(Operation::Rollback, &request.operation_id, &boot_marker) {
                    Ok(()) => Ok(LoopControl::ExitForReboot),
                    Err(err) => {
                        let status = UpdateStatus::new(
                            &request,
                            Operation::Rollback,
                            request.operation_id.clone(),
                            StatusCode::AgentInternalError,
                            format!("rollback finalize succeeded but reboot failed: {err}"),
                            from_version,
                            None,
                            started,
                            Some(Utc::now()),
                        );
                        self.state
                            .remember_completed_and_clear_pending(status.clone())?;
                        self.best_effort_publish_terminal(&status).await;
                        Ok(LoopControl::Continue)
                    }
                }
            }
            Err(err) => {
                self.state.clear_pending_commit()?;
                let status =
                    rollback_finalize_failure_status(&request, from_version, started, &err);
                self.record_and_publish(status).await?;
                Ok(LoopControl::Continue)
            }
        }
    }

    async fn resume_pending_commit(&self, pending: PendingCommit) -> Result<(), Error> {
        let current_boot = current_boot_marker()?;
        info!(
            "recovering pending commit: operation={:?}, operation_id={}, \
             previous_boot_id={}, current_boot_id={current_boot}",
            pending.operation, pending.operation_id, pending.boot_marker
        );
        if current_boot == pending.boot_marker {
            // No reboot has happened since finalize/rollback armed this
            // boot - the agent restarted (crash, watchdog, crash-loop)
            // without the reboot ever taking effect. Re-issue it instead of
            // just logging and returning: otherwise a reboot inhibited or
            // delayed past the original process exit would leave the node
            // armed-but-never-rebooting forever, showing `finalize: Success`
            // with no commit until an external watchdog eventually wiped it.
            info!(
                "pending commit {} is still waiting for the reboot to happen; re-issuing reboot",
                pending.operation_id
            );
            if let Err(err) = self.reboot(pending.operation, &pending.operation_id, &current_boot) {
                let now = Utc::now();
                let status = UpdateStatus::new(
                    &pending.request,
                    pending.operation,
                    pending.operation_id.clone(),
                    StatusCode::AgentInternalError,
                    format!("armed update is waiting for reboot, but re-issuing it failed: {err}"),
                    pending.from_version.clone(),
                    pending.to_version.clone(),
                    pending.started_utc,
                    Some(now),
                );
                self.state
                    .remember_completed_and_clear_pending(status.clone())?;
                self.best_effort_publish_terminal(&status).await;
            }
            return Ok(());
        }

        let mut client = match TridentClient::connect(&self.config.trident.socket).await {
            Ok(client) => client,
            Err(err) => {
                let status = self
                    .reconstruct_without_state(
                        &pending.request,
                        pending.from_version.clone(),
                        Some(err.to_string()),
                    )
                    .await;
                self.state
                    .remember_completed_and_clear_pending(status.clone())?;
                self.best_effort_publish_terminal(&status).await;
                return Ok(());
            }
        };
        let in_progress = UpdateStatus::new(
            &pending.request,
            Operation::Commit,
            pending.operation_id.clone(),
            StatusCode::InProgress,
            "committing post-reboot state",
            pending.from_version.clone(),
            pending.to_version.clone(),
            pending.started_utc,
            None,
        );
        self.publish_status(&in_progress).await?;
        let result = client
            .commit(self.config.orchestration.finalize_timeout)
            .await;
        if pending.operation == Operation::Finalize {
            if let (Some(previous), Some(current)) = (
                parse_nebraska_version(&pending.from_version, "post-reboot commit"),
                parse_nebraska_version(&pending.to_version, "post-reboot commit"),
            ) {
                self.report_nebraska_event(
                    &pending.request,
                    commit_nebraska_report(&previous, &current, &result),
                )
                .await;
            }
        }
        let status = commit_result_to_status(&pending, result);
        self.state
            .remember_completed_and_clear_pending(status.clone())?;
        self.best_effort_publish_terminal(&status).await;
        Ok(())
    }

    /// Reconstructs the post-reboot outcome for `request` when `state.json`
    /// has no `pendingCommit` for it but a reboot is already known (by the
    /// caller) to have happened - either because `resume_pending_commit`'s
    /// boot-marker check already confirmed it (its `connect()` failure
    /// branch below), or because [`reconstruct_without_pending_record`]
    /// independently confirmed the swap via `current_active_version()`
    /// before ever calling this. In that situation it's safe to call
    /// `commit()` unconditionally: tridentd's own (ServicingKind/
    /// RebootStatus/Result) response distinguishes "already committed"
    /// from "target armed but firmware fell back" reliably. Do not call
    /// this when a reboot has *not* been confirmed - see
    /// [`reconstruct_without_pending_record`] for that (genuinely
    /// ambiguous) case, which must never call `commit()` speculatively.
    async fn reconstruct_without_state(
        &self,
        request: &UpdateRequest,
        from_version: Option<String>,
        connect_error: Option<String>,
    ) -> UpdateStatus {
        if let Some(status) =
            reconstruct_precheck_status(request, from_version.clone(), connect_error.as_deref())
        {
            return status;
        }

        let mut client = match TridentClient::connect(&self.config.trident.socket).await {
            Ok(client) => client,
            Err(err) => {
                return UpdateStatus::new(
                    request,
                    request.operation.into(),
                    request.operation_id.clone(),
                    StatusCode::AgentInternalError,
                    format!("state.json missing after reboot and tridentd unreachable: {err}"),
                    from_version,
                    request.target_version.clone(),
                    Utc::now(),
                    Some(Utc::now()),
                );
            }
        };

        let started = Utc::now();
        let result = client
            .commit(self.config.orchestration.finalize_timeout)
            .await;
        // Same rationale as resume_pending_commit: only Finalize is a
        // Nebraska-tracked update; this degraded path is only reached for
        // Finalize|Rollback (reconstruct_precheck_status above), so
        // Rollback is implicitly excluded here too.
        if matches!(request.operation, RequestedOperation::Finalize) {
            if let (Some(previous), Some(current)) = (
                parse_nebraska_version(&from_version, "reconstructed post-reboot commit"),
                parse_nebraska_version(&request.target_version, "reconstructed post-reboot commit"),
            ) {
                self.report_nebraska_event(
                    request,
                    commit_nebraska_report(&previous, &current, &result),
                )
                .await;
            }
        }
        reconstruct_commit_result_to_status(request, from_version, started, result)
    }

    /// Reconstructs whether a reboot even happened for `request` when
    /// `state.json` carries no `pendingCommit` at all for it (missing
    /// entirely, or lost across the reboot) - see design doc 2.3's
    /// degraded-recovery path. This is the genuinely ambiguous case:
    /// unlike `resume_pending_commit`'s boot-marker check, there is no
    /// local record proving a reboot occurred, so `commit()` - which is
    /// state-changing and can discard an armed-but-unbooted update, or
    /// silently report `Success` for a no-op - must never be called
    /// speculatively here.
    ///
    /// If `operation_status` is entirely absent, *or* it exists but belongs
    /// to a different `operationId` than `request` (e.g. a still-lingering
    /// terminal status annotation from an earlier, unrelated operation that
    /// hasn't been overwritten yet), the agent has no evidence this
    /// specific request was ever touched (its own status is set to
    /// `InProgress` immediately on dispatch, before anything else) - so the
    /// request is always run fresh rather than considered for `commit()`.
    /// A version match alone isn't enough proof here either: the node
    /// could already be on `targetVersion` for an unrelated reason (a
    /// prior, already-completed operation; a manually re-imaged node), in
    /// which case `handle_finalize`/`handle_rollback`'s own
    /// `AlreadyAtTarget` check produces the correct status without ever
    /// needing `commit()`.
    ///
    /// With an `operation_status` in hand, a reboot is considered confirmed
    /// (safe to call `commit()` via [`reconstruct_without_state`]) when
    /// either:
    /// - **active version == target version**: the swap already happened
    ///   (the active version only changes via the post-finalize swap), or
    /// - **the system's current boot started after `operation_status`'s
    ///   `finished_utc`** (see [`reboot_confirmed_since_arming`]):
    ///   `operation_status` is the finalize/rollback's own terminal status,
    ///   already published to the Node's `update-status` annotation
    ///   *before* the reboot was triggered (see the caller-handled-reboot
    ///   ordering in module docs), so it survives independent of local
    ///   disk state. If the node's current boot demonstrably started after
    ///   that timestamp, a reboot has happened since, whatever version the
    ///   node ended up on - so it's safe to call `commit()` and let
    ///   Trident's own response (already handled by
    ///   `reconstruct_commit_result_to_status`'s `indicates_target_boot_failed`
    ///   check) distinguish a successful commit from a firmware fallback.
    ///
    /// If neither is true, the request is run fresh instead of guessed at
    /// further - always safe (never touches `commit()` on an unconfirmed
    /// boot), though it means an *unconfirmable* firmware fallback (e.g.
    /// `operation_status` has no `finished_utc`, i.e. it's stuck at
    /// `InProgress`) is retried as a fresh finalize/rollback rather than
    /// reported as `TargetBootFailed`. Closing that last corner fully would
    /// need Trident's own boot history (`get rollback-chain` / `get
    /// last-error`), which isn't exposed over gRPC today, only via the CLI.
    ///
    /// `rollback` requests carry no explicit `targetVersion` (the target is
    /// implicit: whatever the previous partition was), so the version
    /// comparison can never match for them - they rely entirely on the
    /// boot-time check above. If that's also inconclusive, a
    /// state.json-missing rollback recovery falls to "run fresh", which is
    /// still safe: `handle_rollback`'s own `stage_response.servicing_kind`
    /// check already reports `OperationFailed` if the rollback already
    /// happened and nothing is left to roll back to, rather than a false
    /// `Success`.
    async fn reconstruct_without_pending_record(
        &self,
        request: &UpdateRequest,
        operation_status: Option<&UpdateStatus>,
    ) -> Result<LoopControl, Error> {
        if !matches!(
            request.operation,
            RequestedOperation::Finalize | RequestedOperation::Rollback
        ) {
            return Ok(LoopControl::Continue);
        }

        let operation_status =
            operation_status.filter(|status| status.operation_id == request.operation_id);
        let Some(operation_status) = operation_status else {
            return self.run_request_fresh(request).await;
        };

        let now = Utc::now();
        let current_version = match current_active_version() {
            Ok(version) => version,
            Err(err) => {
                let status = UpdateStatus::new(
                    request,
                    request.operation.into(),
                    request.operation_id.clone(),
                    StatusCode::AgentInternalError,
                    format!(
                        "unable to determine current active version to reconstruct recovery state: {err}"
                    ),
                    None,
                    request.target_version.clone(),
                    now,
                    Some(now),
                );
                self.record_and_publish(status).await?;
                return Ok(LoopControl::Continue);
            }
        };

        let already_at_target = request.target_version.as_deref() == Some(current_version.as_str());
        if already_at_target || reboot_confirmed_since_arming(Some(operation_status)) {
            let status = self.reconstruct_without_state(request, None, None).await;
            self.record_and_publish(status).await?;
            return Ok(LoopControl::Continue);
        }

        self.run_request_fresh(request).await
    }

    async fn run_request_fresh(&self, request: &UpdateRequest) -> Result<LoopControl, Error> {
        match request.operation {
            RequestedOperation::Finalize => self.handle_finalize(request.clone()).await,
            RequestedOperation::Rollback => self.handle_rollback(request.clone()).await,
            RequestedOperation::Stage => Ok(LoopControl::Continue),
        }
    }

    async fn record_and_publish(&self, status: UpdateStatus) -> Result<(), Error> {
        let status = status.refreshed_for_write();
        self.state.remember_completed(status.clone())?;
        self.best_effort_publish_terminal(&status).await;
        Ok(())
    }

    async fn publish_status(&self, status: &UpdateStatus) -> Result<(), Error> {
        let status = status.refreshed_for_write();
        let mut annotations = BTreeMap::new();
        let annotation_key = match status.operation {
            Operation::Commit => &self.annotation_keys.commit_status,
            _ => &self.annotation_keys.status,
        };
        annotations.insert(
            annotation_key.to_string(),
            Some(serde_json::to_string(&status)?),
        );
        info!(
            "sending {annotation_key} annotation to node {}: {status:?}",
            self.node_name
        );
        self.k8s
            .patch_node_metadata(&self.node_name, BTreeMap::new(), annotations)
            .await?;
        Ok(())
    }

    async fn best_effort_publish_terminal(&self, status: &UpdateStatus) {
        for _ in 0..FINAL_STATUS_PATCH_RETRIES {
            match self.publish_status(status).await {
                Ok(()) => return,
                Err(err) if self.is_node_gone_error(&err) => {
                    info!(
                        "stopping terminal status publish because node {} no longer exists",
                        self.node_name
                    );
                    return;
                }
                Err(_) => time::sleep(FINAL_STATUS_PATCH_BACKOFF).await,
            }
        }
    }

    /// Reads the agent's own Node object, retrying indefinitely with capped
    /// exponential backoff and full jitter between attempts, so a transient
    /// Kubernetes hiccup at startup recovery doesn't propagate the first
    /// error straight into a process exit / crash-loop the way a bare
    /// `self.k8s.get_node(...).await?` would, and repeated retries don't
    /// pile onto an API server that's already struggling. Only used by
    /// `recover_from_trident_state`'s "no pending commit to resume" branch;
    /// the pending-commit resume itself never touches k8s at all (see that
    /// function's docs).
    ///
    /// `NodeGone` is returned immediately without retrying, rather than
    /// being retried like other errors - but it is *not* terminal for the
    /// agent as a whole: the caller (`run()`) treats it as a signal to pause
    /// via `await_node_recreation` rather than exiting. Both the GET itself
    /// and the backoff sleep are raced against `shutdown`, so a SIGTERM/
    /// SIGINT during startup recovery returns promptly (`Ok(None)`) instead
    /// of blocking process exit on an in-flight retry loop.
    async fn get_node_with_retry(
        &self,
        name: &str,
        shutdown: &CancellationToken,
    ) -> Result<Option<Node>, K8sClientError> {
        let mut backoff = ExponentialBackoffBuilder::new()
            .with_initial_interval(NODE_READ_BACKOFF)
            .with_max_interval(NODE_READ_BACKOFF_MAX)
            .with_multiplier(2.0)
            .with_randomization_factor(1.0)
            .with_max_elapsed_time(None)
            .build();
        loop {
            let get_result = select! {
                _ = shutdown.cancelled() => return Ok(None),
                result = self.k8s.get_node(name) => result,
            };
            match get_result {
                Ok(node) => return Ok(Some(node)),
                Err(err @ K8sClientError::NodeGone) => return Err(err),
                Err(err) => {
                    // `max_elapsed_time(None)` means `next_backoff()` never
                    // returns `None` in practice, but fall back to the cap
                    // instead of unwrapping, so this can't panic even if
                    // that invariant ever changes.
                    let delay = backoff.next_backoff().unwrap_or(NODE_READ_BACKOFF_MAX);
                    warn!(
                        "transient error reading node {name} during startup recovery, retrying in {delay:?}: {err:#}"
                    );
                    select! {
                        _ = shutdown.cancelled() => return Ok(None),
                        _ = time::sleep(delay) => {}
                    }
                }
            }
        }
    }

    fn is_node_gone_error(&self, err: &Error) -> bool {
        matches!(
            err.downcast_ref::<K8sClientError>(),
            Some(K8sClientError::NodeGone)
        )
    }

    async fn run_with_status_heartbeat<F>(&self, status: UpdateStatus, future: F) -> F::Output
    where
        F: Future,
    {
        pin!(future);
        let mut interval = time::interval(self.config.orchestration.heartbeat_interval);
        interval.tick().await;
        let mut stop_heartbeats = false;
        loop {
            select! {
                result = &mut future => return result,
                _ = interval.tick(), if !stop_heartbeats => {
                    if let Err(err) = self.publish_status(&status).await {
                        if self.is_node_gone_error(&err) {
                            info!(
                                "stopping heartbeats because node {} no longer exists",
                                self.node_name
                            );
                            stop_heartbeats = true;
                        } else {
                            warn!("failed to refresh in-progress status heartbeat: {err}");
                        }
                    }
                }
            }
        }
    }

    /// Sends a single Nebraska event report, logging (but never
    /// propagating) failure.
    ///
    /// This is deliberately best-effort: per the `nebraska` module's own
    /// docs, an instance that sends **no** events at all is always safe
    /// (Nebraska self-heals to Complete on the instance's next check at the
    /// new version), so a failed report here must never fail - or even
    /// delay past its own retries - the underlying Trident operation it
    /// describes. `complete_after_reboot` reports already retry internally
    /// (see `nebraska::Client::complete_after_reboot`); everything else is a
    /// single attempt, on the theory that the next stage/finalize/commit
    /// step (or self-heal) will re-establish correct Nebraska state anyway.
    ///
    /// Runs on a dedicated blocking thread: the nebraska client's
    /// `reqwest::blocking`-based transport cannot safely be dropped from
    /// inside an already-running async task (see the same rationale on
    /// `handle_stage`'s `check_for_update` call).
    async fn report_nebraska_event(&self, request: &UpdateRequest, report: NebraskaReport) {
        let Some(endpoint) = self.resolve_nebraska_endpoint(request) else {
            // Should not happen in practice: UpdateRequest::validate()
            // already requires request.server for stage/finalize before
            // the orchestrator ever reaches here, and there is
            // deliberately no static-config fallback (see
            // resolve_nebraska_endpoint's docs). Guard anyway since this is
            // best-effort telemetry, not something worth panicking over.
            warn!(
                "skipping Nebraska '{}' report: request has no server (nodeUpdateId {})",
                report.label(),
                request.node_update_id
            );
            return;
        };
        let Some(app_id) = self.resolve_nebraska_app_id(request) else {
            warn!(
                "skipping Nebraska '{}' report: request has no appId (nodeUpdateId {})",
                report.label(),
                request.node_update_id
            );
            return;
        };
        let Some(track) = self.resolve_nebraska_track(request) else {
            warn!(
                "skipping Nebraska '{}' report: request has no track (nodeUpdateId {})",
                report.label(),
                request.node_update_id
            );
            return;
        };
        let machine_id = match crate::build_machine_id(NEBRASKA_MACHINE_ID_SOURCE) {
            Ok(id) => id,
            Err(err) => {
                warn!(
                    "skipping Nebraska '{}' report: failed to build machine id: {err}",
                    report.label()
                );
                return;
            }
        };
        let label = report.label();
        let cookie_enabled = self.config.orchestration.cookie_enabled;
        let cookie_store = self.nebraska_cookie.clone();
        let cookie_lifetime = self.config.orchestration.cookie_lifetime;
        let result = task::spawn_blocking(move || {
            let mut client = NebraskaClient::new(endpoint, app_id, track, machine_id);
            if cookie_enabled {
                client = client.with_cookie_store(cookie_store, cookie_lifetime);
            }
            match report {
                NebraskaReport::Progress { version, event } => {
                    client.report_progress(&version, event)
                }
                NebraskaReport::Completed { previous, current } => client
                    .complete_after_reboot(&previous, &current)
                    .map(|_| ()),
                NebraskaReport::Failed { previous, current } => {
                    client.report_failure(&previous, &current)
                }
            }
        })
        .await;
        match result {
            Ok(Ok(())) => debug!("reported Nebraska '{label}' event"),
            Ok(Err(err)) => warn!("Nebraska '{label}' event report failed: {err}"),
            Err(err) => warn!("Nebraska '{label}' event report task panicked: {err}"),
        }
    }
}

/// Uses the kernel boot ID as the reboot marker because it changes on every
/// successful reboot but remains stable for the lifetime of the current boot.
/// That makes it a simple, durable fence for deciding whether a pending
/// finalize/rollback has crossed the reboot boundary yet.
fn current_boot_marker() -> Result<String, Error> {
    machine_id::boot_id()
}

/// Returns whether the system has rebooted since `operation_status` (the
/// finalize/rollback's own previously-published terminal status) was
/// recorded as finished, by comparing the current boot's start time
/// (`machine_id::boot_time()`, read from `/proc/stat`'s `btime` - no local
/// state persisted across the reboot required) against that status's
/// `finished_utc`. If the current boot started after the reboot was armed,
/// a reboot has definitely happened since - whatever version the node
/// ended up on. Never speculatively assumes a reboot happened: returns
/// `false` if there's no status to compare against, its `finished_utc` is
/// absent, or the boot time can't be read.
fn reboot_confirmed_since_arming(operation_status: Option<&UpdateStatus>) -> bool {
    let Some(finished_utc) = operation_status.and_then(|status| status.finished_utc) else {
        return false;
    };
    let Ok(boot_time_secs) = machine_id::boot_time() else {
        return false;
    };
    let Some(boot_time) = DateTime::from_timestamp(boot_time_secs, 0) else {
        return false;
    };
    boot_time > finished_utc
}

/// Parses `version` (e.g. an `UpdateStatus::from_version`/`to_version`
/// field) as a semver [`Version`] for use in a Nebraska event report,
/// logging and returning `None` rather than failing if it's absent or not
/// valid semver. Nebraska event reporting is best-effort telemetry (see
/// `Orchestrator::report_nebraska_event`), so a malformed/missing version
/// string must only skip the report, never the Trident operation it
/// describes.
fn parse_nebraska_version(version: &Option<String>, context: &str) -> Option<Version> {
    let raw = version.as_deref()?;
    match Version::parse(raw) {
        Ok(v) => Some(v),
        Err(err) => {
            warn!(
                "skipping Nebraska event report for {context}: {raw:?} is not valid semver: {err}"
            );
            None
        }
    }
}

/// A request that failed decoding or validation but can still be attributed
/// to an operation. Unlike a runnable request, it is only used to report
/// InvalidRequest.
#[derive(Debug, Clone)]
struct InvalidRequest {
    node_update_id: Uuid,
    operation_id: String,
    operation: Operation,
    reason: String,
}

impl InvalidRequest {
    fn recover(raw: &str, typed_error: serde_json::Error) -> Result<Self, Error> {
        let value: Value = serde_json::from_str(raw).context("invalid JSON")?;
        let object = value.as_object().context("expected a JSON object")?;
        let operation_id = object
            .get("operationId")
            .and_then(Value::as_str)
            .filter(|id| !id.is_empty())
            .context("operationId must be a nonempty string")?;
        let operation = object
            .get("operation")
            .filter(|value| value.is_string())
            .and_then(|value| RequestedOperation::deserialize(value).ok())
            .context("operation must be stage, finalize, or rollback")?;
        let node_update_id = object
            .get("nodeUpdateId")
            .and_then(Value::as_str)
            .and_then(|id| Uuid::parse_str(id).ok())
            .unwrap_or_else(Uuid::nil);

        Ok(Self {
            node_update_id,
            operation_id: operation_id.to_string(),
            operation: operation.into(),
            reason: typed_error.to_string(),
        })
    }

    fn status_to_publish(self, persisted: &PersistentState) -> Option<UpdateStatus> {
        // Only publish once per operationId, and never overwrite a completion
        // when a malformed request reuses its ID.
        if persisted.completed.contains_key(&self.operation_id) {
            return None;
        }

        let now = Utc::now();
        Some(UpdateStatus {
            schema_version: SCHEMA_VERSION.to_string(),
            node_update_id: self.node_update_id,
            operation_id: self.operation_id,
            operation: self.operation,
            code: StatusCode::InvalidRequest,
            message: self.reason,
            trident_error: None,
            from_version: None,
            to_version: None,
            trident_version: Some(crate::AGENT_VERSION.to_string()),
            started_utc: now,
            last_updated_utc: now,
            finished_utc: Some(now),
        })
    }
}

#[derive(Debug, Clone, Default)]
struct Snapshot {
    request: Option<UpdateRequest>,
    invalid_request: Option<InvalidRequest>,
    operation_status: Option<UpdateStatus>,
    commit_status: Option<UpdateStatus>,
}

impl Snapshot {
    fn from_node(node: &Node, keys: &AnnotationKeys) -> Self {
        let annotations = node.metadata.annotations.as_ref();
        let raw_request = annotations.and_then(|a| a.get(&keys.request));
        let (request, invalid_request) = match raw_request {
            None => (None, None),
            Some(raw) => match serde_json::from_str::<UpdateRequest>(raw) {
                Ok(candidate) => match candidate.clone().validate() {
                    Ok(valid) => (Some(valid), None),
                    Err(reason) => (
                        None,
                        Some(InvalidRequest {
                            node_update_id: candidate.node_update_id,
                            operation_id: candidate.operation_id,
                            operation: candidate.operation.into(),
                            reason: reason.to_string(),
                        }),
                    ),
                },
                Err(err) => match InvalidRequest::recover(raw, err) {
                    Ok(invalid) => (None, Some(invalid)),
                    Err(reason) => {
                        warn!("ignoring malformed {} annotation: {reason:#}", keys.request);
                        (None, None)
                    }
                },
            },
        };
        let operation_status = annotations
            .and_then(|a| a.get(&keys.status))
            .and_then(|v| serde_json::from_str::<UpdateStatus>(v).ok());
        let commit_status = annotations
            .and_then(|a| a.get(&keys.commit_status))
            .and_then(|v| serde_json::from_str::<UpdateStatus>(v).ok());
        Self {
            request,
            invalid_request,
            operation_status,
            commit_status,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum LoopControl {
    Continue,
    ExitForReboot,
}

/// Decides which Nebraska event a stage() result should produce, given the
/// instance's currently-running version (which - for stage - is the same
/// version on both success and failure; only the post-reboot commit ever
/// changes it). Pure function - see `stage_result_to_status` for rationale.
fn stage_nebraska_report(
    current_version: &Version,
    result: &Result<CompletedResponse, TridentClientError>,
) -> NebraskaReport {
    match result {
        Ok(_) => NebraskaReport::Progress {
            version: current_version.clone(),
            event: ProgressEvent::DownloadFinished,
        },
        Err(_) => NebraskaReport::Failed {
            previous: current_version.clone(),
            current: current_version.clone(),
        },
    }
}

/// Decides which Nebraska event a finalize() result should produce. Pure
/// function - see `stage_result_to_status` for rationale. (Used at the
/// finalize *RPC* call site only; the `Installed` progress event for a
/// success is sent directly at the call site since it doesn't depend on the
/// result shape.)
fn finalize_nebraska_report(
    current_version: &Version,
    result: &Result<CompletedResponse, TridentClientError>,
) -> NebraskaReport {
    match result {
        Ok(_) => NebraskaReport::Progress {
            version: current_version.clone(),
            event: ProgressEvent::Installed,
        },
        Err(_) => NebraskaReport::Failed {
            previous: current_version.clone(),
            current: current_version.clone(),
        },
    }
}

/// Decides which Nebraska event a post-reboot commit() result should
/// produce, discharging the commitment made by the progress events sent
/// during stage/finalize. Pure function - see `stage_result_to_status` for
/// rationale.
///
/// - A clean commit success reports `Completed`, moving the instance to the
///   new version.
/// - A commit asking for *another* reboot is not a state Nebraska has any
///   representation for; treat it as not-yet-complete and report `Failed`
///   (previous == current, since the instance is still effectively on the
///   old version from Nebraska's point of view) so a later check can grant
///   again rather than leaving the instance wedged in progress forever.
/// - A commit result indicating the update was reverted (health/reboot
///   check failure) or any other failure both report `Failed` for the same
///   reason: the instance did not end up on the new version.
fn commit_nebraska_report(
    previous_version: &Version,
    new_version: &Version,
    result: &Result<CompletedResponse, TridentClientError>,
) -> NebraskaReport {
    match result {
        Ok(response) if response.reboot_status == RebootStatus::RebootRequired => {
            NebraskaReport::Failed {
                previous: previous_version.clone(),
                current: previous_version.clone(),
            }
        }
        Ok(_) => NebraskaReport::Completed {
            previous: previous_version.clone(),
            current: new_version.clone(),
        },
        Err(_) => NebraskaReport::Failed {
            previous: previous_version.clone(),
            current: previous_version.clone(),
        },
    }
}

/// Maps a stage() result to the terminal `UpdateStatus` for that stage
/// attempt. Pure function: no I/O, no side effects - exists so tests can
/// exercise the full success/failure matrix against a fake tridentd without
/// needing a real Kubernetes API or state store.
fn stage_result_to_status(
    request: &UpdateRequest,
    from_version: Option<String>,
    to_version: Option<String>,
    started: DateTime<Utc>,
    result: Result<CompletedResponse, TridentClientError>,
) -> UpdateStatus {
    match result {
        Ok(_) => UpdateStatus::new(
            request,
            Operation::Stage,
            request.operation_id.clone(),
            StatusCode::Success,
            "stage completed",
            from_version,
            to_version,
            started,
            Some(Utc::now()),
        ),
        Err(err) => UpdateStatus::new(
            request,
            Operation::Stage,
            request.operation_id.clone(),
            StatusCode::OperationFailed,
            format!("stage failed: {err}"),
            from_version,
            to_version,
            started,
            Some(Utc::now()),
        )
        .with_trident_error(&err),
    }
}

/// Builds the terminal `UpdateStatus` for a successful finalize() call. Pure
/// function - see `stage_result_to_status` for rationale.
fn finalize_success_status(
    request: &UpdateRequest,
    from_version: Option<String>,
    to_version: Option<String>,
    started: DateTime<Utc>,
) -> UpdateStatus {
    UpdateStatus::new(
        request,
        Operation::Finalize,
        request.operation_id.clone(),
        StatusCode::Success,
        "finalize completed; rebooting for commit",
        from_version,
        to_version,
        started,
        Some(Utc::now()),
    )
}

/// Builds the terminal `UpdateStatus` for a failed finalize() call. Pure
/// function - see `stage_result_to_status` for rationale.
fn finalize_failure_status(
    request: &UpdateRequest,
    from_version: Option<String>,
    to_version: Option<String>,
    started: DateTime<Utc>,
    err: &TridentClientError,
) -> UpdateStatus {
    // Pre-reboot status: TargetBootFailed is reserved for the post-reboot
    // commit status (see map_trident_commit_failure's docs), so this always
    // reports OperationFailed regardless of the error's subkind.
    UpdateStatus::new(
        request,
        Operation::Finalize,
        request.operation_id.clone(),
        StatusCode::OperationFailed,
        format!("finalize failed: {err}"),
        from_version,
        to_version,
        started,
        Some(Utc::now()),
    )
    .with_trident_error(err)
}

/// Maps a `commit()` (or `update_finalize()`/`rollback_finalize()` sharing
/// the same reboot-check error subkinds) failure to a status code, for the
/// **post-reboot `commit` status only**. Per the status-code contract,
/// `TargetBootFailed` means the firmware fell back to the previous slot
/// after a real boot attempt, and is reserved for the `commit` key -
/// callers writing a pre-reboot `finalize`/`rollback` status must use
/// [`StatusCode::OperationFailed`] directly instead of this function, even
/// though the underlying Trident error subkinds are shared plumbing.
fn map_trident_commit_failure(error: &TridentClientError) -> StatusCode {
    if indicates_target_boot_failed(error) {
        StatusCode::TargetBootFailed
    } else {
        StatusCode::OperationFailed
    }
}

fn indicates_target_boot_failed(error: &TridentClientError) -> bool {
    error
        .remote()
        .map(|remote| {
            // "ab-update-reboot-check"/"ab-update-health-check-commit-check"
            // are the forward-update (finalize/commit) reboot-check
            // subkinds (ServicingError::AbUpdateRebootCheck /
            // HealthChecksError::AbUpdateHealthCheckCommitCheck).
            // "manual-rollback-reboot-check" is the *rollback*-specific
            // sibling (ServicingError::ManualRollbackRebootCheck), emitted
            // when a post-rollback reboot's firmware A/B fallback lands on
            // the wrong slot. It is a distinct enum variant with its own
            // kebab-case serde subkind, not a copy of the forward-update
            // one - both must be checked here, or a real rollback
            // boot-fallback silently reports as generic OperationFailed
            // instead of TargetBootFailed.
            remote.subkind == ServicingError::AB_UPDATE_REBOOT_CHECK_SUBKIND
                || remote.subkind == HealthChecksError::AB_UPDATE_HEALTH_CHECK_COMMIT_CHECK_SUBKIND
                || remote.subkind == ServicingError::AB_UPDATE_HYPERVISOR_COMMIT_CHECK_SUBKIND
                || remote.subkind == ServicingError::MANUAL_ROLLBACK_REBOOT_CHECK_SUBKIND
        })
        .unwrap_or(false)
}

/// Pre-flight checks for the state.json-missing degraded reconstruction
/// path. Returns `Some(status)` when reconstruction
/// cannot proceed (tridentd already known-unreachable, or the outstanding
/// request isn't a finalize/rollback), or `None` when the caller should go
/// on to call tridentd's commit() to determine the real outcome.
fn reconstruct_precheck_status(
    request: &UpdateRequest,
    from_version: Option<String>,
    connect_error: Option<&str>,
) -> Option<UpdateStatus> {
    if let Some(err) = connect_error {
        return Some(UpdateStatus::new(
            request,
            request.operation.into(),
            request.operation_id.clone(),
            StatusCode::AgentInternalError,
            format!("state.json missing after reboot and tridentd unreachable: {err}"),
            from_version,
            request.target_version.clone(),
            Utc::now(),
            Some(Utc::now()),
        ));
    }

    if !matches!(
        request.operation,
        RequestedOperation::Finalize | RequestedOperation::Rollback
    ) {
        return Some(UpdateStatus::new(
            request,
            request.operation.into(),
            request.operation_id.clone(),
            StatusCode::AgentInternalError,
            "unable to reconstruct operation without state.json",
            from_version,
            request.target_version.clone(),
            Utc::now(),
            Some(Utc::now()),
        ));
    }

    None
}

/// Maps tridentd's commit() result to the terminal status for the
/// state.json-missing degraded reconstruction path. Always reports
/// under the original operationId, mirroring the
/// normal post-reboot commit path in `commit_result_to_status`.
fn reconstruct_commit_result_to_status(
    request: &UpdateRequest,
    from_version: Option<String>,
    started: DateTime<Utc>,
    result: Result<CompletedResponse, TridentClientError>,
) -> UpdateStatus {
    match result {
        Ok(response) if response.reboot_status == RebootStatus::RebootRequired => UpdateStatus::new(
            request,
            Operation::Commit,
            request.operation_id.clone(),
            StatusCode::AgentInternalError,
            "state.json missing after reboot; commit requested another reboot",
            from_version,
            request.target_version.clone(),
            started,
            Some(Utc::now()),
        ),
        // servicing_kind == NoneRequired means commit() found nothing to
        // commit (e.g. the node was already on its target with no armed
        // update to promote) - reporting Success here would tell AKS-RP a
        // real update completed when nothing actually did.
        Ok(response) if response.servicing_kind == Some(ServicingKind::NoneRequired) => {
            UpdateStatus::new(
                request,
                Operation::Commit,
                request.operation_id.clone(),
                StatusCode::OperationFailed,
                "state.json missing after reboot; commit() reported nothing to commit",
                from_version,
                request.target_version.clone(),
                started,
                Some(Utc::now()),
            )
        }
        Ok(_) => UpdateStatus::new(
            request,
            Operation::Commit,
            request.operation_id.clone(),
            StatusCode::Success,
            "state.json missing after reboot; commit() confirmed the swap and completed",
            from_version,
            request.target_version.clone(),
            started,
            Some(Utc::now()),
        ),
        Err(err) if indicates_target_boot_failed(&err) => UpdateStatus::new(
            request,
            Operation::Commit,
            request.operation_id.clone(),
            StatusCode::TargetBootFailed,
            format!(
                "state.json missing after reboot; commit detected rollback to previous version: {err}"
            ),
            from_version,
            request.target_version.clone(),
            started,
            Some(Utc::now()),
        )
        .with_trident_error(&err),
        Err(err) => UpdateStatus::new(
            request,
            Operation::Commit,
            request.operation_id.clone(),
            map_trident_commit_failure(&err),
            format!("state.json missing after reboot; commit failed: {err}"),
            from_version,
            request.target_version.clone(),
            started,
            Some(Utc::now()),
        )
        .with_trident_error(&err),
    }
}

/// Maps a post-reboot commit RPC outcome to the status annotation. Pure
/// function so tests can exercise it directly (with a mock-tridentd-driven
/// `Result`) without needing a full `Orchestrator` instance. See
/// `stage_result_to_status` for rationale.
fn commit_result_to_status(
    pending: &PendingCommit,
    result: Result<CompletedResponse, TridentClientError>,
) -> UpdateStatus {
    match result {
        Ok(response) if response.reboot_status == RebootStatus::RebootRequired => {
            UpdateStatus::new(
                &pending.request,
                Operation::Commit,
                pending.operation_id.clone(),
                StatusCode::AgentInternalError,
                "commit requested another reboot",
                pending.from_version.clone(),
                pending.to_version.clone(),
                pending.started_utc,
                Some(Utc::now()),
            )
        }
        // See reconstruct_commit_result_to_status's comment: a
        // NoneRequired servicing_kind means nothing was actually
        // committed, which must not be reported as Success even though
        // this path is normally only reached with a confirmed pending
        // commit (defense in depth against a stale/corrupted state.json
        // entry naming a commit that Trident no longer has anything armed
        // for).
        Ok(response) if response.servicing_kind == Some(ServicingKind::NoneRequired) => {
            UpdateStatus::new(
                &pending.request,
                Operation::Commit,
                pending.operation_id.clone(),
                StatusCode::OperationFailed,
                "commit() reported nothing to commit",
                pending.from_version.clone(),
                pending.to_version.clone(),
                pending.started_utc,
                Some(Utc::now()),
            )
        }
        Ok(_) => UpdateStatus::new(
            &pending.request,
            Operation::Commit,
            pending.operation_id.clone(),
            StatusCode::Success,
            "commit completed",
            pending.from_version.clone(),
            pending.to_version.clone(),
            pending.started_utc,
            Some(Utc::now()),
        ),
        Err(err) if indicates_target_boot_failed(&err) => UpdateStatus::new(
            &pending.request,
            Operation::Commit,
            pending.operation_id.clone(),
            StatusCode::TargetBootFailed,
            format!("commit detected rollback to previous version: {err}"),
            pending.from_version.clone(),
            pending.to_version.clone(),
            pending.started_utc,
            Some(Utc::now()),
        )
        .with_trident_error(&err),
        Err(err) => UpdateStatus::new(
            &pending.request,
            Operation::Commit,
            pending.operation_id.clone(),
            map_trident_commit_failure(&err),
            format!("commit failed: {err}"),
            pending.from_version.clone(),
            pending.to_version.clone(),
            pending.started_utc,
            Some(Utc::now()),
        )
        .with_trident_error(&err),
    }
}

/// Builds the terminal `UpdateStatus` for a failed rollback_stage() call.
/// Pure function - see `stage_result_to_status` for rationale.
fn rollback_stage_failure_status(
    request: &UpdateRequest,
    from_version: Option<String>,
    started: DateTime<Utc>,
    err: &TridentClientError,
) -> UpdateStatus {
    // Pre-reboot status: see finalize_failure_status's comment -
    // TargetBootFailed is reserved for the post-reboot commit status.
    UpdateStatus::new(
        request,
        Operation::Rollback,
        request.operation_id.clone(),
        StatusCode::OperationFailed,
        format!("rollback stage failed: {err}"),
        from_version,
        None,
        started,
        Some(Utc::now()),
    )
    .with_trident_error(err)
}

/// Builds the terminal `UpdateStatus` for a successful rollback_finalize()
/// call. Pure function - see `stage_result_to_status` for rationale.
fn rollback_finalize_success_status(
    request: &UpdateRequest,
    from_version: Option<String>,
    started: DateTime<Utc>,
) -> UpdateStatus {
    UpdateStatus::new(
        request,
        Operation::Rollback,
        request.operation_id.clone(),
        StatusCode::Success,
        "rollback finalize completed; rebooting for commit",
        from_version,
        None,
        started,
        Some(Utc::now()),
    )
}

/// Builds the terminal `UpdateStatus` for a failed rollback_finalize() call.
/// Pure function - see `stage_result_to_status` for rationale.
fn rollback_finalize_failure_status(
    request: &UpdateRequest,
    from_version: Option<String>,
    started: DateTime<Utc>,
    err: &TridentClientError,
) -> UpdateStatus {
    // Pre-reboot status: see finalize_failure_status's comment -
    // TargetBootFailed is reserved for the post-reboot commit status.
    UpdateStatus::new(
        request,
        Operation::Rollback,
        request.operation_id.clone(),
        StatusCode::OperationFailed,
        format!("rollback finalize failed: {err}"),
        from_version,
        None,
        started,
        Some(Utc::now()),
    )
    .with_trident_error(err)
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::sync::{Arc, Mutex};

    use chrono::Utc;
    use serde_json::json;
    use uuid::Uuid;

    use crate::core::{
        config::{CookieLifetime, NodeNameSource},
        trident::mock::{connect_mock_client, MockTridentdConfig, Outcome},
    };

    const MOCK_RPC_TIMEOUT: Duration = Duration::from_secs(5);

    async fn cookie_orchestrator(
        dir: &std::path::Path,
        enabled: bool,
        lifetime: CookieLifetime,
    ) -> Orchestrator {
        use crate::core::config::{KubernetesConfig, OrchestrationConfig};

        let kubeconfig = dir.join("kubeconfig");
        std::fs::write(
            &kubeconfig,
            "apiVersion: v1\nkind: Config\ncurrent-context: test\ncontexts:\n- name: test\n  context:\n    cluster: test\n    user: test\nclusters:\n- name: test\n  cluster:\n    server: http://127.0.0.1:1\nusers:\n- name: test\n  user: {}\n",
        )
        .unwrap();
        let config = AgentConfig {
            kubernetes: KubernetesConfig {
                kubeconfig,
                ..Default::default()
            },
            orchestration: OrchestrationConfig {
                state_path: dir.join("state.json"),
                cookie_path: dir.join("nebraska-cookie"),
                cookie_enabled: enabled,
                cookie_lifetime: lifetime,
                ..Default::default()
            },
            ..Default::default()
        };
        let shutdown = CancellationToken::new();
        Orchestrator::from_config(config, &shutdown)
            .await
            .unwrap()
            .unwrap()
    }

    #[tokio::test]
    async fn per_update_cookie_is_not_reloaded_when_initial_check_sets_none() {
        use mockito::Matcher;

        let mut server = mockito::Server::new_async().await;
        for (enabled, lifetime) in [
            (true, CookieLifetime::PerUpdate),
            (true, CookieLifetime::PerMessage),
            (false, CookieLifetime::PerUpdate),
        ] {
            let dir = tempfile::tempdir().unwrap();
            let orchestrator = cookie_orchestrator(dir.path(), enabled, lifetime).await;
            orchestrator
                .nebraska_cookie
                .save("ASLBSA=previous")
                .unwrap();
            let expected_cookie = if enabled && lifetime == CookieLifetime::PerMessage {
                Matcher::Exact("ASLBSA=previous".to_string())
            } else {
                Matcher::Missing
            };
            let response = r#"<response protocol="3.0" server="n"><app appid="app-1" status="ok"><event status="ok"/><updatecheck status="noupdate"/></app></response>"#;
            let check = server
                .mock("POST", "/v1/update/")
                .match_header("cookie", expected_cookie.clone())
                .match_body(Matcher::Regex("<updatecheck".to_string()))
                .with_status(200)
                .with_body(response)
                .expect(1)
                .create_async()
                .await;
            let endpoint = Url::parse(&format!("{}/v1/update/", server.url())).unwrap();
            initial_cookie_check(&orchestrator, endpoint.clone()).await;
            check.assert_async().await;

            let progress = server
                .mock("POST", "/v1/update/")
                .match_header("cookie", expected_cookie)
                .match_body(Matcher::Regex("<event ".to_string()))
                .with_status(200)
                .with_header("set-cookie", "ASLBSA=progress; Path=/")
                .with_body(response)
                .expect(1)
                .create_async()
                .await;
            let mut request = request(RequestedOperation::Stage);
            request.server = Some(endpoint);
            request.app_id = Some("app-1".to_string());
            request.track = Some("stable".to_string());
            orchestrator
                .report_nebraska_event(
                    &request,
                    NebraskaReport::Progress {
                        version: Version::new(1, 0, 0),
                        event: ProgressEvent::DownloadStarted,
                    },
                )
                .await;
            progress.assert_async().await;
            assert_eq!(
                orchestrator.nebraska_cookie.load().unwrap().as_deref(),
                if enabled && lifetime == CookieLifetime::PerUpdate {
                    None
                } else if enabled {
                    Some("ASLBSA=progress")
                } else {
                    Some("ASLBSA=previous")
                },
            );
        }
    }

    async fn initial_cookie_check(orchestrator: &Orchestrator, endpoint: Url) {
        let store = orchestrator.nebraska_cookie.clone();
        let enabled = orchestrator.config.orchestration.cookie_enabled;
        let lifetime = orchestrator.config.orchestration.cookie_lifetime;
        task::spawn_blocking(move || {
            let mut client = NebraskaClient::new(
                endpoint,
                "app-1",
                "stable",
                crate::core::nebraska::MachineId::new("mid-1").unwrap(),
            );
            if enabled {
                client = client.with_cookie_store(store, lifetime);
            }
            client.check_for_update(&Version::new(1, 0, 0)).unwrap();
        })
        .await
        .unwrap();
    }

    #[tokio::test]
    async fn per_update_cookie_resets_when_an_unfinished_stage_restarts() {
        let mut server = mockito::Server::new_async().await;
        let endpoint = Url::parse(&format!("{}/v1/update/", server.url())).unwrap();
        let response = r#"<response protocol="3.0" server="n"><app appid="app-1" status="ok"><event status="ok"/><updatecheck status="noupdate"/></app></response>"#;
        let dir = tempfile::tempdir().unwrap();
        let orchestrator = cookie_orchestrator(dir.path(), true, CookieLifetime::PerUpdate).await;
        let first = server
            .mock("POST", "/v1/update/")
            .match_header("cookie", mockito::Matcher::Missing)
            .with_status(200)
            .with_header("set-cookie", "ASLBSA=first-attempt; Path=/")
            .with_body(response)
            .expect(1)
            .create_async()
            .await;
        initial_cookie_check(&orchestrator, endpoint.clone()).await;
        first.assert_async().await;
        drop(orchestrator);

        let restarted = cookie_orchestrator(dir.path(), true, CookieLifetime::PerUpdate).await;
        assert_eq!(
            restarted.nebraska_cookie.load().unwrap().as_deref(),
            Some("ASLBSA=first-attempt"),
        );
        let completion = server
            .mock("POST", "/v1/update/")
            .match_header("cookie", "ASLBSA=first-attempt")
            .with_status(200)
            .with_header("set-cookie", "ASLBSA=ignored; Path=/")
            .with_body(response)
            .expect(1)
            .create_async()
            .await;
        let mut request = request(RequestedOperation::Finalize);
        request.server = Some(endpoint.clone());
        request.app_id = Some("app-1".to_string());
        request.track = Some("stable".to_string());
        restarted
            .report_nebraska_event(
                &request,
                NebraskaReport::Completed {
                    previous: Version::new(1, 0, 0),
                    current: Version::new(2, 0, 0),
                },
            )
            .await;
        completion.assert_async().await;
        assert_eq!(
            restarted.nebraska_cookie.load().unwrap().as_deref(),
            Some("ASLBSA=first-attempt")
        );

        let next = server
            .mock("POST", "/v1/update/")
            .match_header("cookie", mockito::Matcher::Missing)
            .with_status(200)
            .with_header("set-cookie", "ASLBSA=second-attempt; Path=/")
            .with_body(response)
            .expect(1)
            .create_async()
            .await;
        initial_cookie_check(&restarted, endpoint).await;
        next.assert_async().await;
        assert_eq!(
            restarted.nebraska_cookie.load().unwrap().as_deref(),
            Some("ASLBSA=second-attempt"),
        );
    }

    #[tokio::test]
    async fn disabled_cookie_is_not_adopted_by_completion_report_retries() {
        let dir = tempfile::tempdir().unwrap();
        let orchestrator = cookie_orchestrator(dir.path(), false, CookieLifetime::PerUpdate).await;
        orchestrator
            .nebraska_cookie
            .save("ASLBSA=previous")
            .unwrap();
        let mut server = mockito::Server::new_async().await;
        let first = server
            .mock("POST", "/v1/update/")
            .match_header("cookie", mockito::Matcher::Missing)
            .with_status(200)
            .with_header("set-cookie", "ASLBSA=fresh; Path=/")
            .with_body(r#"<response protocol="3.0" server="n"><app appid="app-1" status="error-updateInProgressOnInstance"><event status="ok"/><updatecheck status="error-internal"/></app></response>"#)
            .expect(1)
            .create_async()
            .await;
        let retry = server
            .mock("POST", "/v1/update/")
            .match_header("cookie", mockito::Matcher::Missing)
            .with_status(200)
            .with_body(r#"<response protocol="3.0" server="n"><app appid="app-1" status="ok"><event status="ok"/><updatecheck status="noupdate"/></app></response>"#)
            .expect(1)
            .create_async()
            .await;
        let mut request = request(RequestedOperation::Finalize);
        request.server = Some(Url::parse(&format!("{}/v1/update/", server.url())).unwrap());
        request.app_id = Some("app-1".to_string());
        request.track = Some("stable".to_string());
        orchestrator
            .report_nebraska_event(
                &request,
                NebraskaReport::Completed {
                    previous: Version::new(1, 0, 0),
                    current: Version::new(2, 0, 0),
                },
            )
            .await;
        first.assert_async().await;
        retry.assert_async().await;
        assert_eq!(
            orchestrator.nebraska_cookie.load().unwrap().as_deref(),
            Some("ASLBSA=previous"),
        );
    }

    // --- node_name resolution retry (microsoft/trident#839 follow-up) ---

    /// Proves resolve_node_name_with_retry actually *retries* (keeps
    /// looping/sleeping) rather than bailing out with an error on the
    /// first failed resolution attempt - the whole point of treating an
    /// unreadable kubelet-cert as a transient startup race, analogous to
    /// the Node object itself not existing yet, rather than a fatal
    /// condition. Points kubelet_cert_path at a guaranteed-missing tempdir
    /// path rather than relying on DEFAULT_KUBELET_CLIENT_CERT being absent
    /// on whatever machine runs this test, so KubeletCert source fails
    /// deterministically every attempt regardless of host state; cancelling
    /// shutdown shortly after starting (well under NODE_READ_BACKOFF's 2s
    /// initial interval) and asserting Ok(None) - not an Err - proves the
    /// loop was still patiently retrying (parked in its backoff sleep)
    /// rather than having already given up.
    #[tokio::test]
    async fn resolve_node_name_with_retry_keeps_retrying_instead_of_erroring() {
        let dir = tempfile::tempdir().unwrap();
        let kubernetes = KubernetesConfig {
            node_name_source: NodeNameSource::KubeletCert,
            kubelet_cert_path: dir.path().join("kubelet-client-current.pem"),
            ..Default::default()
        };
        let shutdown = CancellationToken::new();
        let shutdown_clone = shutdown.clone();
        tokio::spawn(async move {
            time::sleep(Duration::from_millis(50)).await;
            shutdown_clone.cancel();
        });
        let result = Orchestrator::resolve_node_name_with_retry(&kubernetes, &shutdown).await;
        assert!(
            matches!(result, Ok(None)),
            "expected Ok(None) (shutdown interrupted an in-progress retry), got {result:?}"
        );
    }

    /// Hostname source must resolve immediately on the very first attempt -
    /// no retry loop, no backoff sleep - since hostname_node_name() always
    /// succeeds (it has its own internal fallback). Bounds the whole call
    /// well under NODE_READ_BACKOFF's 2s initial interval to prove no sleep
    /// was entered at all.
    #[tokio::test]
    async fn resolve_node_name_with_retry_hostname_source_resolves_without_retrying() {
        let kubernetes = KubernetesConfig::default(); // Hostname is the default source
        let shutdown = CancellationToken::new();
        let result = time::timeout(
            Duration::from_millis(500),
            Orchestrator::resolve_node_name_with_retry(&kubernetes, &shutdown),
        )
        .await
        .expect("must resolve well under one NODE_READ_BACKOFF interval")
        .unwrap();
        assert!(matches!(result, Some(name) if !name.is_empty()));
    }

    /// An explicit override must resolve immediately too, regardless of
    /// node_name_source - same "no retry needed" guarantee as the hostname
    /// case above, via a different code path
    /// (KubernetesConfig::resolve_node_name_once's override branch).
    #[tokio::test]
    async fn resolve_node_name_with_retry_explicit_override_resolves_without_retrying() {
        let kubernetes = KubernetesConfig {
            node_name_override: Some("node-42".to_string()),
            node_name_source: NodeNameSource::KubeletCert,
            ..Default::default()
        };
        let shutdown = CancellationToken::new();
        let result = time::timeout(
            Duration::from_millis(500),
            Orchestrator::resolve_node_name_with_retry(&kubernetes, &shutdown),
        )
        .await
        .expect("must resolve well under one NODE_READ_BACKOFF interval")
        .unwrap();
        assert_eq!(result, Some("node-42".to_string()));
    }

    fn request(operation: RequestedOperation) -> UpdateRequest {
        UpdateRequest {
            schema_version: SCHEMA_VERSION.to_string(),
            node_update_id: Uuid::new_v4(),
            operation_id: "op-1".to_string(),
            operation,
            target_version: Some("2.0.0".to_string()),
            server: None,
            app_id: None,
            track: None,
        }
    }

    fn node_with_request(keys: &AnnotationKeys, raw: String) -> Node {
        let mut node = Node::default();
        node.metadata.annotations = Some(BTreeMap::from([(keys.request.clone(), raw)]));
        node
    }

    #[test]
    fn invalid_request_unknown_field_preserves_attribution_and_terminal_fields() {
        let keys = AnnotationKeys::default();
        for operation in [
            RequestedOperation::Stage,
            RequestedOperation::Finalize,
            RequestedOperation::Rollback,
        ] {
            let mut request = request(operation);
            // Attribution only requires a nonempty string; preserve it verbatim.
            request.operation_id = " external step ID ".to_string();
            let mut raw = serde_json::to_value(&request).unwrap();
            raw["unexpectedField"] = json!(true);
            let node = node_with_request(&keys, raw.to_string());
            let snapshot = Snapshot::from_node(&node, &keys);
            assert!(
                snapshot.request.is_none(),
                "{operation:?} would be runnable"
            );
            let status = snapshot
                .invalid_request
                .unwrap()
                .status_to_publish(&PersistentState::default())
                .unwrap()
                .refreshed_for_write();

            assert_eq!(status.code, StatusCode::InvalidRequest);
            assert_eq!(status.schema_version, "1.0");
            assert_eq!(status.operation_id, request.operation_id);
            assert_eq!(status.operation, Operation::from(operation));
            assert_eq!(status.node_update_id, request.node_update_id);
            assert!(status.message.contains("unknown field `unexpectedField`"));
            assert_eq!(status.finished_utc, Some(status.started_utc));
            let wire_status = serde_json::to_value(status).unwrap();
            for field in ["tridentError", "fromVersion", "toVersion"] {
                assert!(wire_status.get(field).is_none(), "{field} must be omitted");
            }
        }
    }

    #[test]
    fn invalid_request_uses_nil_for_unusable_node_update_id() {
        let keys = AnnotationKeys::default();
        let request = request(RequestedOperation::Finalize);
        for node_update_id in [Some(json!("not-a-uuid")), Some(json!(42)), None] {
            let mut raw = serde_json::to_value(&request).unwrap();
            match node_update_id {
                Some(id) => raw["nodeUpdateId"] = id,
                None => {
                    raw.as_object_mut().unwrap().remove("nodeUpdateId");
                }
            }
            let raw = raw.to_string();
            let typed_error = serde_json::from_str::<UpdateRequest>(&raw)
                .unwrap_err()
                .to_string();
            let node = node_with_request(&keys, raw);
            let snapshot = Snapshot::from_node(&node, &keys);
            assert!(snapshot.request.is_none());
            let status = snapshot
                .invalid_request
                .unwrap()
                .status_to_publish(&PersistentState::default())
                .unwrap();
            assert_eq!(status.code, StatusCode::InvalidRequest);
            assert_eq!(status.operation_id, request.operation_id);
            assert_eq!(status.operation, Operation::Finalize);
            assert_eq!(status.node_update_id, Uuid::nil());
            assert_eq!(status.message, typed_error);
        }
    }

    #[test]
    fn invalid_request_does_not_accept_duplicate_request_fields() {
        let keys = AnnotationKeys::default();
        let valid = UpdateRequest {
            operation_id: Uuid::new_v4().to_string(),
            target_version: None,
            ..request(RequestedOperation::Rollback)
        }
        .validate()
        .unwrap();
        let valid_raw = serde_json::to_string(&valid).unwrap();
        let raw = format!(r#"{{"operation":"rollback",{}"#, &valid_raw[1..]);
        let node = node_with_request(&keys, raw);
        let snapshot = Snapshot::from_node(&node, &keys);
        assert!(snapshot.request.is_none());
        let invalid = snapshot.invalid_request.unwrap();
        assert_eq!(invalid.operation_id, valid.operation_id);
        assert!(invalid.reason.contains("duplicate field `operation`"));
    }

    #[test]
    fn invalid_request_ignores_unattributable_input_and_accepts_next_request() {
        let keys = AnnotationKeys::default();
        let valid = UpdateRequest {
            operation_id: Uuid::new_v4().to_string(),
            target_version: None,
            ..request(RequestedOperation::Rollback)
        };
        let valid_raw = serde_json::to_string(&valid).unwrap();
        let malformed = [
            r#"{"operationId":"step","operation":"stage","unfinished":"#,
            r#"[{"operationId":"step","operation":"stage"}]"#,
            r#"{"operation":"stage"}"#,
            r#"{"operationId":"","operation":"stage"}"#,
            r#"{"operationId":42,"operation":"stage"}"#,
            r#"{"operationId":"step"}"#,
            r#"{"operationId":"step","operation":"unknown"}"#,
            r#"{"operationId":"step","operation":"commit"}"#,
            r#"{"operationId":"step","operation":42}"#,
            r#"{"operationId":"step","operation":{"stage":null}}"#,
        ];
        for raw in malformed {
            let mut node = node_with_request(&keys, raw.to_string());
            let snapshot = Snapshot::from_node(&node, &keys);
            assert!(snapshot.request.is_none(), "{raw}");
            assert!(snapshot.invalid_request.is_none(), "{raw}");

            node.metadata
                .annotations
                .as_mut()
                .unwrap()
                .insert(keys.request.clone(), valid_raw.clone());
            let snapshot = Snapshot::from_node(&node, &keys);
            assert_eq!(snapshot.request.as_ref(), Some(&valid));
            assert!(snapshot.invalid_request.is_none());
        }
    }

    #[test]
    fn invalid_request_is_published_once_and_does_not_replace_a_completion() {
        let keys = AnnotationKeys::default();
        let dir = tempfile::tempdir().unwrap();
        let state = StateStore::new(dir.path().join("state.json"));
        let mut request = request(RequestedOperation::Stage);
        request.operation_id = Uuid::new_v4().to_string();
        let node_for = |request: &UpdateRequest| {
            let mut raw = serde_json::to_value(request).unwrap();
            raw["unexpectedField"] = json!(true);
            node_with_request(&keys, raw.to_string())
        };
        let status_to_publish = |node| {
            Snapshot::from_node(node, &keys)
                .invalid_request
                .unwrap()
                .status_to_publish(&state.load().unwrap())
        };

        let node = node_for(&request);
        let mut decisions = Vec::new();
        for _ in 0..3 {
            if let Some(status) = status_to_publish(&node) {
                let status = status.refreshed_for_write();
                state.remember_completed(status.clone()).unwrap();
                decisions.push(status);
            }
        }
        assert_eq!(decisions.len(), 1);
        let published = decisions.pop().unwrap();
        assert_eq!(published.code, StatusCode::InvalidRequest);
        let completed = state.load().unwrap().completed[&request.operation_id]
            .operation
            .clone()
            .unwrap();
        assert!(published.same_content(&completed));

        request.operation_id = Uuid::new_v4().to_string();
        let now = Utc::now();
        let success = UpdateStatus::new(
            &request,
            Operation::Stage,
            request.operation_id.clone(),
            StatusCode::Success,
            "already completed",
            None,
            request.target_version.clone(),
            now,
            Some(now),
        );
        state.remember_completed(success).unwrap();
        let before = state.load().unwrap();
        assert!(status_to_publish(&node_for(&request)).is_none());
        assert_eq!(state.load().unwrap(), before);
    }

    fn pending(operation: Operation) -> PendingCommit {
        PendingCommit {
            request: request(RequestedOperation::Finalize),
            operation_id: "op-1".to_string(),
            operation,
            from_version: Some("1.0.0".to_string()),
            to_version: Some("2.0.0".to_string()),
            started_utc: Utc::now(),
            boot_marker: "boot-1".to_string(),
        }
    }

    // --- rollback ---

    #[tokio::test]
    async fn rollback_stage_failure_maps_to_operation_failed() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            rollback_stage: Some(Outcome::Failure {
                subkind: "some-rollback-stage-error",
                message: "disk full",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.rollback_stage(MOCK_RPC_TIMEOUT).await;

        let request = request(RequestedOperation::Rollback);
        let status = rollback_stage_failure_status(
            &request,
            Some("2.0.0".to_string()),
            Utc::now(),
            &result.unwrap_err(),
        );

        assert_eq!(status.code, StatusCode::OperationFailed);
        assert_eq!(status.operation, Operation::Rollback);
        assert!(status.message.contains("rollback stage failed"));
    }

    /// Regression coverage for the "rollback with nothing to roll back"
    /// fix: RollbackStage's response must carry the real ServicingKind
    /// (ManualRollbackAb for a real rollback, NoneRequired for a no-op) so
    /// handle_rollback() in this module can distinguish the two before
    /// finalizing/rebooting - see the `matches!(stage_response.servicing_kind, ..)`
    /// check there. This test pins the wire plumbing `TridentClient`
    /// depends on: a mocked RollbackStage response's servicing_kind must
    /// survive unchanged into `CompletedResponse`.
    #[tokio::test]
    async fn rollback_stage_success_reports_servicing_kind() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            rollback_stage: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootNotRequired,
                servicing_kind: Some(ServicingKind::ManualRollbackAb),
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let response = client
            .rollback_stage(MOCK_RPC_TIMEOUT)
            .await
            .expect("mocked rollback_stage should succeed");
        assert_eq!(
            response.servicing_kind,
            Some(ServicingKind::ManualRollbackAb)
        );
    }

    #[tokio::test]
    async fn rollback_stage_noop_reports_none_required_servicing_kind() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            rollback_stage: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootNotRequired,
                servicing_kind: Some(ServicingKind::NoneRequired),
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let response = client
            .rollback_stage(MOCK_RPC_TIMEOUT)
            .await
            .expect("mocked rollback_stage should succeed");
        assert_eq!(response.servicing_kind, Some(ServicingKind::NoneRequired));
    }

    #[tokio::test]
    async fn rollback_finalize_success_maps_to_success_status() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            rollback_finalize: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootRequired,
                servicing_kind: None,
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.rollback_finalize(MOCK_RPC_TIMEOUT).await;
        result.expect("mocked rollback_finalize should succeed");

        let request = request(RequestedOperation::Rollback);
        let status =
            rollback_finalize_success_status(&request, Some("2.0.0".to_string()), Utc::now());

        assert_eq!(status.code, StatusCode::Success);
        assert_eq!(status.operation, Operation::Rollback);
        assert_eq!(status.to_version, None);
    }

    #[tokio::test]
    async fn rollback_finalize_failure_maps_to_operation_failed() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            rollback_finalize: Some(Outcome::Failure {
                subkind: "some-rollback-finalize-error",
                message: "boom",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.rollback_finalize(MOCK_RPC_TIMEOUT).await;

        let request = request(RequestedOperation::Rollback);
        let status = rollback_finalize_failure_status(
            &request,
            Some("2.0.0".to_string()),
            Utc::now(),
            &result.unwrap_err(),
        );

        assert_eq!(status.code, StatusCode::OperationFailed);
        assert_eq!(status.operation, Operation::Rollback);
        assert!(status.message.contains("rollback finalize failed"));
    }

    #[tokio::test]
    async fn rollback_finalize_reboot_check_subkind_maps_to_operation_failed() {
        // Pre-reboot rollback-finalize failures always report
        // OperationFailed now, even with a boot-check subkind -
        // TargetBootFailed is reserved for the post-reboot commit status.
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            rollback_finalize: Some(Outcome::Failure {
                subkind: "ab-update-reboot-check",
                message: "reverted",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.rollback_finalize(MOCK_RPC_TIMEOUT).await;

        let request = request(RequestedOperation::Rollback);
        let status = rollback_finalize_failure_status(
            &request,
            Some("2.0.0".to_string()),
            Utc::now(),
            &result.unwrap_err(),
        );

        assert_eq!(status.code, StatusCode::OperationFailed);
    }

    // --- stage ---

    #[tokio::test]
    async fn stage_success_maps_to_success_status() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            stage: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootNotRequired,
                servicing_kind: None,
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client
            .update_stage(
                &"http://example.test/image".parse().unwrap(),
                None,
                MOCK_RPC_TIMEOUT,
            )
            .await;

        let request = request(RequestedOperation::Stage);
        let status = stage_result_to_status(
            &request,
            Some("1.0.0".to_string()),
            Some("2.0.0".to_string()),
            Utc::now(),
            result,
        );

        assert_eq!(status.code, StatusCode::Success);
        assert_eq!(status.operation, Operation::Stage);
        assert_eq!(status.from_version, Some("1.0.0".to_string()));
        assert_eq!(status.to_version, Some("2.0.0".to_string()));
    }

    #[tokio::test]
    async fn stage_failure_maps_to_operation_failed() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            stage: Some(Outcome::Failure {
                subkind: "some-stage-error",
                message: "disk full",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client
            .update_stage(
                &"http://example.test/image".parse().unwrap(),
                None,
                MOCK_RPC_TIMEOUT,
            )
            .await;

        let request = request(RequestedOperation::Stage);
        let status = stage_result_to_status(&request, None, None, Utc::now(), result);

        assert_eq!(status.code, StatusCode::OperationFailed);
        assert!(status.message.contains("stage failed"));
        assert!(status.message.contains("disk full"));
    }

    #[tokio::test]
    async fn stage_nebraska_report_success_is_download_finished() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            stage: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootNotRequired,
                servicing_kind: None,
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client
            .update_stage(
                &"http://example.test/image".parse().unwrap(),
                None,
                MOCK_RPC_TIMEOUT,
            )
            .await;

        let version = Version::new(1, 0, 0);
        let report = stage_nebraska_report(&version, &result);
        assert_eq!(
            report,
            NebraskaReport::Progress {
                version,
                event: ProgressEvent::DownloadFinished,
            }
        );
    }

    #[tokio::test]
    async fn stage_nebraska_report_failure_releases_wedge() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            stage: Some(Outcome::Failure {
                subkind: "some-stage-error",
                message: "disk full",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client
            .update_stage(
                &"http://example.test/image".parse().unwrap(),
                None,
                MOCK_RPC_TIMEOUT,
            )
            .await;

        let version = Version::new(1, 0, 0);
        let report = stage_nebraska_report(&version, &result);
        assert_eq!(
            report,
            NebraskaReport::Failed {
                previous: version.clone(),
                current: version,
            }
        );
    }

    // --- finalize ---

    #[tokio::test]
    async fn finalize_success_maps_to_success_status() {
        let status = finalize_success_status(
            &request(RequestedOperation::Finalize),
            Some("1.0.0".to_string()),
            Some("2.0.0".to_string()),
            Utc::now(),
        );

        assert_eq!(status.code, StatusCode::Success);
        assert_eq!(status.operation, Operation::Finalize);
        assert!(status.message.contains("rebooting"));
    }

    #[tokio::test]
    async fn finalize_failure_with_generic_error_maps_to_operation_failed() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            finalize: Some(Outcome::Failure {
                subkind: "some-finalize-error",
                message: "partition swap failed",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let err = client.update_finalize(MOCK_RPC_TIMEOUT).await.unwrap_err();

        let status = finalize_failure_status(
            &request(RequestedOperation::Finalize),
            None,
            None,
            Utc::now(),
            &err,
        );

        assert_eq!(status.code, StatusCode::OperationFailed);
        assert!(status.message.contains("finalize failed"));
        assert!(status.message.contains("partition swap failed"));
    }

    #[tokio::test]
    async fn finalize_failure_with_reboot_check_subkind_maps_to_operation_failed() {
        // Pre-reboot finalize failures always report OperationFailed now,
        // even when the underlying Trident error carries a boot-check
        // subkind - TargetBootFailed is reserved for the post-reboot
        // commit status (see finalize_failure_status's doc comment).
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            finalize: Some(Outcome::Failure {
                subkind: "ab-update-reboot-check",
                message: "boot did not land on target partition",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let err = client.update_finalize(MOCK_RPC_TIMEOUT).await.unwrap_err();

        let status = finalize_failure_status(
            &request(RequestedOperation::Finalize),
            None,
            None,
            Utc::now(),
            &err,
        );

        assert_eq!(status.code, StatusCode::OperationFailed);
    }

    #[tokio::test]
    async fn finalize_nebraska_report_success_is_installed() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            finalize: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootRequired,
                servicing_kind: None,
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.update_finalize(MOCK_RPC_TIMEOUT).await;

        let version = Version::new(1, 0, 0);
        let report = finalize_nebraska_report(&version, &result);
        assert_eq!(
            report,
            NebraskaReport::Progress {
                version,
                event: ProgressEvent::Installed,
            }
        );
    }

    #[tokio::test]
    async fn finalize_nebraska_report_failure_releases_wedge() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            finalize: Some(Outcome::Failure {
                subkind: "some-finalize-error",
                message: "partition swap failed",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.update_finalize(MOCK_RPC_TIMEOUT).await;

        let version = Version::new(1, 0, 0);
        let report = finalize_nebraska_report(&version, &result);
        assert_eq!(
            report,
            NebraskaReport::Failed {
                previous: version.clone(),
                current: version,
            }
        );
    }

    // --- commit ---

    #[tokio::test]
    async fn commit_success_maps_to_success_status() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootNotRequired,
                servicing_kind: None,
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let status = commit_result_to_status(&pending(Operation::Finalize), result);

        assert_eq!(status.code, StatusCode::Success);
        assert_eq!(status.operation, Operation::Commit);
    }

    #[tokio::test]
    async fn commit_success_with_none_required_servicing_kind_does_not_report_success() {
        // A NoneRequired servicing_kind means commit() found nothing to
        // commit - reporting Success here would tell AKS-RP a real update
        // completed when nothing actually did.
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootNotRequired,
                servicing_kind: Some(ServicingKind::NoneRequired),
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let status = commit_result_to_status(&pending(Operation::Finalize), result);

        assert_ne!(status.code, StatusCode::Success);
        assert_eq!(status.operation, Operation::Commit);
    }

    #[tokio::test]
    async fn commit_success_but_reboot_required_maps_to_agent_internal_error() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootRequired,
                servicing_kind: None,
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let status = commit_result_to_status(&pending(Operation::Finalize), result);

        assert_eq!(status.code, StatusCode::AgentInternalError);
        assert!(status.message.contains("another reboot"));
    }

    #[tokio::test]
    async fn commit_failure_with_generic_error_maps_to_operation_failed() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Failure {
                subkind: "some-commit-error",
                message: "commit rpc failed",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let status = commit_result_to_status(&pending(Operation::Finalize), result);

        assert_eq!(status.code, StatusCode::OperationFailed);
        assert!(status.message.contains("commit failed"));
    }

    #[tokio::test]
    async fn commit_failure_with_reboot_check_subkind_maps_to_reverted() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Failure {
                subkind: "ab-update-reboot-check",
                message: "boot did not land on target partition",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let status = commit_result_to_status(&pending(Operation::Finalize), result);

        assert_eq!(status.code, StatusCode::TargetBootFailed);
    }

    #[tokio::test]
    async fn commit_failure_with_health_check_subkind_maps_to_reverted() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Failure {
                subkind: "ab-update-health-check-commit-check",
                message: "post-commit health check failed",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let status = commit_result_to_status(&pending(Operation::Finalize), result);

        assert_eq!(status.code, StatusCode::TargetBootFailed);
    }

    #[tokio::test]
    async fn commit_nebraska_report_success_is_completed_with_new_version() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootNotRequired,
                servicing_kind: None,
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let previous = Version::new(1, 0, 0);
        let current = Version::new(2, 0, 0);
        let report = commit_nebraska_report(&previous, &current, &result);
        assert_eq!(report, NebraskaReport::Completed { previous, current });
    }

    #[tokio::test]
    async fn commit_nebraska_report_reboot_required_reports_failed_not_completed() {
        // A commit asking for another reboot is not really "complete" from
        // Nebraska's point of view: the instance hasn't landed on the new
        // version, so this must not report Completed (which would tell
        // Nebraska the fleet's instance count moved when it hasn't).
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootRequired,
                servicing_kind: None,
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let previous = Version::new(1, 0, 0);
        let current = Version::new(2, 0, 0);
        let report = commit_nebraska_report(&previous, &current, &result);
        assert_eq!(
            report,
            NebraskaReport::Failed {
                previous: previous.clone(),
                current: previous,
            }
        );
    }

    #[tokio::test]
    async fn commit_nebraska_report_reverted_reports_failed() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Failure {
                subkind: "ab-update-reboot-check",
                message: "boot did not land on target partition",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let previous = Version::new(1, 0, 0);
        let current = Version::new(2, 0, 0);
        let report = commit_nebraska_report(&previous, &current, &result);
        assert_eq!(
            report,
            NebraskaReport::Failed {
                previous: previous.clone(),
                current: previous,
            }
        );
    }

    // --- reconstruct_without_state (state.json missing after reboot) ---

    #[test]
    fn reconstruct_precheck_reports_agent_internal_error_when_tridentd_unreachable() {
        let request = request(RequestedOperation::Finalize);
        let status = reconstruct_precheck_status(
            &request,
            Some("1.0.0".to_string()),
            Some("connection refused"),
        )
        .expect("connect error should short-circuit reconstruction");

        assert_eq!(status.code, StatusCode::AgentInternalError);
        assert!(status.message.contains("tridentd unreachable"));
        assert_eq!(status.operation_id, request.operation_id);
    }

    #[test]
    fn reconstruct_precheck_reports_agent_internal_error_for_non_finalize_rollback_operation() {
        let request = request(RequestedOperation::Stage);
        let status = reconstruct_precheck_status(&request, None, None)
            .expect("stage requests cannot be reconstructed without state.json");

        assert_eq!(status.code, StatusCode::AgentInternalError);
        assert!(status
            .message
            .contains("unable to reconstruct operation without state.json"));
    }

    #[test]
    fn reconstruct_precheck_allows_finalize_and_rollback_through() {
        for operation in [RequestedOperation::Finalize, RequestedOperation::Rollback] {
            let request = request(operation);
            assert!(
                reconstruct_precheck_status(&request, None, None).is_none(),
                "expected {operation:?} to proceed to commit() reconstruction"
            );
        }
    }

    #[tokio::test]
    async fn reconstruct_commit_result_success_maps_to_success_status() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootNotRequired,
                servicing_kind: None,
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let request = request(RequestedOperation::Finalize);
        let status = reconstruct_commit_result_to_status(
            &request,
            Some("1.0.0".to_string()),
            Utc::now(),
            result,
        );

        assert_eq!(status.code, StatusCode::Success);
        assert_eq!(status.operation, Operation::Commit);
        assert_eq!(status.operation_id, request.operation_id.clone());
        assert!(status.message.contains("commit() confirmed the swap"));
    }

    #[tokio::test]
    async fn reconstruct_commit_result_none_required_servicing_kind_does_not_report_success() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootNotRequired,
                servicing_kind: Some(ServicingKind::NoneRequired),
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let request = request(RequestedOperation::Finalize);
        let status = reconstruct_commit_result_to_status(
            &request,
            Some("1.0.0".to_string()),
            Utc::now(),
            result,
        );

        assert_ne!(status.code, StatusCode::Success);
        assert_eq!(status.operation, Operation::Commit);
    }

    #[tokio::test]
    async fn reconstruct_commit_result_reboot_required_maps_to_agent_internal_error() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Success {
                reboot_status: RebootStatus::RebootRequired,
                servicing_kind: None,
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let request = request(RequestedOperation::Finalize);
        let status = reconstruct_commit_result_to_status(&request, None, Utc::now(), result);

        assert_eq!(status.code, StatusCode::AgentInternalError);
        assert!(status.message.contains("requested another reboot"));
    }

    #[tokio::test]
    async fn reconstruct_commit_result_reverted_subkind_maps_to_reverted_to_previous() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Failure {
                subkind: "ab-update-reboot-check",
                message: "boot did not land on target partition",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let request = request(RequestedOperation::Rollback);
        let status = reconstruct_commit_result_to_status(&request, None, Utc::now(), result);

        assert_eq!(status.code, StatusCode::TargetBootFailed);
        assert!(status.message.contains("detected rollback"));
    }

    #[tokio::test]
    async fn reconstruct_commit_result_generic_failure_maps_to_operation_failed() {
        let config = Arc::new(Mutex::new(MockTridentdConfig {
            commit: Some(Outcome::Failure {
                subkind: "some-commit-error",
                message: "commit rpc failed",
            }),
            ..Default::default()
        }));
        let mut client = connect_mock_client(config).await;
        let result = client.commit(MOCK_RPC_TIMEOUT).await;

        let request = request(RequestedOperation::Finalize);
        let status = reconstruct_commit_result_to_status(&request, None, Utc::now(), result);

        assert_eq!(status.code, StatusCode::OperationFailed);
        assert!(status.message.contains("commit failed"));
        // Regression check for DR-003: the generic-failure branch must use the
        // same Operation::Commit / shared operationId as every other
        // branch of this function, matching commit_result_to_status and the
        // doc comment above reconstruct_commit_result_to_status.
        assert_eq!(status.operation, Operation::Commit);
        assert_eq!(status.operation_id, request.operation_id.clone());
    }

    // --- parse_nebraska_version ---

    #[test]
    fn parse_nebraska_version_parses_valid_semver() {
        assert_eq!(
            parse_nebraska_version(&Some("1.2.3".to_string()), "test"),
            Some(Version::new(1, 2, 3))
        );
    }

    #[test]
    fn parse_nebraska_version_returns_none_for_missing_version() {
        assert_eq!(parse_nebraska_version(&None, "test"), None);
    }

    #[test]
    fn parse_nebraska_version_returns_none_for_invalid_semver() {
        assert_eq!(
            parse_nebraska_version(&Some("not-a-version".to_string()), "test"),
            None
        );
    }

    // --- reboot_confirmed_since_arming ---

    #[test]
    fn reboot_confirmed_since_arming_true_for_ancient_finished_utc() {
        // Any real boot time is long after 1970 - a finished_utc from the
        // epoch must always read as "a reboot happened since".
        let epoch = DateTime::from_timestamp(0, 0).unwrap();
        let status = UpdateStatus::new(
            &request(RequestedOperation::Finalize),
            Operation::Finalize,
            "op-1".to_string(),
            StatusCode::Success,
            "finalize completed",
            Some("1.0.0".to_string()),
            Some("2.0.0".to_string()),
            epoch,
            Some(epoch),
        );

        assert!(reboot_confirmed_since_arming(Some(&status)));
    }

    #[test]
    fn reboot_confirmed_since_arming_false_for_far_future_finished_utc() {
        let far_future = DateTime::from_timestamp(32_503_680_000, 0).unwrap(); // ~year 3000
        let status = UpdateStatus::new(
            &request(RequestedOperation::Finalize),
            Operation::Finalize,
            "op-1".to_string(),
            StatusCode::Success,
            "finalize completed",
            Some("1.0.0".to_string()),
            Some("2.0.0".to_string()),
            far_future,
            Some(far_future),
        );

        assert!(!reboot_confirmed_since_arming(Some(&status)));
    }

    #[test]
    fn reboot_confirmed_since_arming_false_when_no_status() {
        assert!(!reboot_confirmed_since_arming(None));
    }

    #[test]
    fn reboot_confirmed_since_arming_false_when_finished_utc_absent() {
        let status = UpdateStatus::new(
            &request(RequestedOperation::Finalize),
            Operation::Finalize,
            "op-1".to_string(),
            StatusCode::InProgress,
            "finalizing",
            Some("1.0.0".to_string()),
            Some("2.0.0".to_string()),
            Utc::now(),
            None,
        );

        assert!(!reboot_confirmed_since_arming(Some(&status)));
    }
}
