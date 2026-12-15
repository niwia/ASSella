//! Job orchestration and global chunk scheduler.
//!
//! Replaces `steamroom-client`'s sequential `DepotJob` loop with omega_factor's
//! own bounded-window, cross-file & cross-depot deduplicating scheduler:
//! - Multiple depots run concurrently sharing one `SmartFetcher`, one scored
//!   server pool, one live-resizable `Control` gate, one CPU blocking pool,
//!   and one job-global `ChunkDedupCache`.
//! - Each depot pipelines up to `FILE_WINDOW` files concurrently so thousands
//!   of small files saturate the network instead of serializing 1 file at a time.
//! - Already-valid destination files are skipped via streaming SHA-1 (or
//!   journal fast-skip on interrupted runs) without copying into staging.
//! - Staging files live under `.omega/staging/{depot_id}/{file_idx}.part` so
//!   concurrent depots never collide and interrupted large files resume in place.

mod chunk_cache;
mod depot;
mod file_worker;
mod preflight;

use depot::{run_depot, DepotCtx, DepotRunResult};
mod routing;
mod types;

use preflight::{recovery_plan, validate_resume_manifest_bytes, PreparedDepot};

use routing::{requested_cell_for, route_kind, validate_server_source, LazyFetcher};

use chunk_cache::{ChunkCacheKey, ChunkDedupCache, PayloadBudget, CHUNK_PAYLOAD_BUDGET_BYTES};

pub use types::{
    list_manifest, load_manifest, manifest_file, parse_depot_key, DepotReport, DepotSpec, FileInfo,
    JobReport, JobRequest, OmegaEvent, ServerSource, NON_ATOMIC_REJECTED,
};

use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use crate::depot_config::DepotConfig;
use crate::filter::FileFilter;
use crate::manifest::{DepotManifest, ManifestFile};
use crate::types::{DepotId, ManifestId};
use tokio::sync::{mpsc, Mutex, Semaphore};
use tokio::task::JoinSet;

use crate::error::{OmegaError, Result};
use crate::fetcher::Control;
use crate::install_root::InstallRoot;
use crate::jobspec::{save_job_spec_in, save_job_spec_in_with_filelist};
use crate::journal::{compact_journal, replay, JournalWriter, Record};
use crate::planner::{max_open_reuse_handles, prune_removed_files_in, sanitize_rel_path};

pub(super) const FILE_WINDOW: usize = 32;
fn job_id_now() -> String {
    let millis = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    format!("omega-{}-{}", millis, std::process::id())
}

/// Run a full job. Events are streamed on `events`; the returned report is
/// the authoritative result. Cancellation/pause/concurrency/speed are
/// driven through `control` while this future runs.
pub async fn run_job(
    mut req: JobRequest,
    control: Arc<Control>,
    events: mpsc::Sender<OmegaEvent>,
) -> Result<JobReport> {
    if req.depots.is_empty() {
        return Err(OmegaError::Config("job has no depots".to_owned()));
    }
    let mut depot_ids = HashSet::new();
    if req.depots.iter().any(|d| !depot_ids.insert(d.depot_id)) {
        return Err(OmegaError::Config("duplicate depot ID in job".to_owned()));
    }
    // Reject non-atomic mode before opening the install root (install
    // lease/private state) or creating any network fetcher: the request
    // must leave the destination completely untouched. This also covers
    // requests restored from a saved spec that recorded `-non-atomic`.
    if req.non_atomic {
        return Err(OmegaError::Config(NON_ATOMIC_REJECTED.to_owned()));
    }
    validate_server_source(&req.servers, req.proxy.is_some())?;
    // Sticky proxy requirement (saved spec / install intent): go direct
    // only with a proxy in hand or explicit per-attempt consent. Pure
    // config check, before the lease; `run_job` re-enforces what
    // jobspec conversion already checked for resume paths.
    let intent_proxy_required = req
        .install_intent
        .as_ref()
        .is_some_and(|intent| intent.proxy_required);
    if (req.proxy_required || intent_proxy_required)
        && req.proxy.is_none()
        && !req.allow_direct_resume
    {
        return Err(OmegaError::Config(
            "job requires a proxy (proxy_required install intent/spec); pass a proxy or explicitly consent with --allow-direct-resume"
                .to_owned(),
        ));
    }
    // Initial speed cap resolution, exactly once, BEFORE the install
    // lease, server resolution, or any chunk read (see the field docs):
    // a single atomic `initialize_speed_limit_if_unset` under the same
    // lock live setters take. An already-initialized Control (the CLI
    // constructs it that way before accepting live stdin commands)
    // keeps its value; an uninitialized one (plain `Control::new`)
    // adopts the request override — including `Some(0)` — or its
    // current value for `None`. A live setter racing this call always
    // wins (observed here or applied after), never overwritten. The
    // resolved effective cap is written back into `req` as the single
    // source for the persisted spec and telemetry (refreshed from the
    // live Control at each spec save).
    let effective_speed_limit_bps = match req.speed_limit_bps {
        Some(v) => control.initialize_speed_limit_if_unset(v),
        None => control.initialize_speed_limit_if_unset(control.speed_limit()),
    };
    req.speed_limit_bps = Some(effective_speed_limit_bps);

    let job_id = job_id_now();
    let root = Arc::new(InstallRoot::open(&req.output_dir)?);

    // Everything below runs UNDER the install lease: expected-job and
    // intent binding checks, recovery planning, journal start, and the
    // durable running spec. Nothing content-facing happens before the
    // stale-dispatch checks pass, so a racing/stale attempt cannot
    // overwrite the saved intent/spec or touch files.
    let existing_spec = crate::jobspec::load_job_spec_in(root.omega()).ok();
    if req.expected_job_id.is_some() || req.expected_intent_id.is_some() {
        if let Some(expected) = &req.expected_job_id {
            let current = existing_spec.as_ref().and_then(|s| s.job_id.as_deref());
            if current != Some(expected.as_str()) {
                return Err(OmegaError::Config(format!(
                    "stale resume dispatch: expected previous job '{expected}' but the saved spec under the install lease is '{}'; refusing to touch the install",
                    current.unwrap_or("<none>")
                )));
            }
        }
        if let Some(expected_intent) = &req.expected_intent_id {
            let current_intent = existing_spec
                .as_ref()
                .and_then(|s| s.install_intent.as_ref())
                .map(|intent| intent.intent_id.as_str());
            if current_intent != Some(expected_intent.as_str()) {
                return Err(OmegaError::Config(format!(
                    "stale resume dispatch: expected intent '{expected_intent}' but the saved spec under the install lease binds '{}'; refusing to touch the install",
                    current_intent.unwrap_or("<none>")
                )));
            }
        }
    }

    // Bound resume-manifest bytes are validated under the lease before
    // anything is persisted: a replacement manifest whose identity is
    // wrong/absent must never reach the durable running spec.
    validate_resume_manifest_bytes(&req)?;

    // An already-acknowledged (finalized) attempt must never be *resumed*
    // again: the durable ack binds the exact saved job (+intent when
    // present). Checked under the lease before any intent adoption or
    // journal work — but only for a resume dispatch (an expected
    // job/intent binding, or recovery-only execution of the saved
    // attempt), never for a fresh download/verify/update. A fresh job
    // carries no such binding and supersedes the acked attempt safely:
    // persisting its running spec under a new job_id drops the stale ack
    // bound to the old (intent, job) pair (see `save_job_spec_in`).
    let is_resume_dispatch =
        req.expected_job_id.is_some() || req.expected_intent_id.is_some() || req.recover_incomplete;
    {
        let ack_path = root.omega().join(crate::jobspec::FINALIZATION_ACK_FILENAME);
        if let Ok(bytes) = crate::install_root::read_private(&ack_path) {
            if let Ok(ack) = serde_json::from_slice::<serde_json::Value>(&bytes) {
                let ack_job = ack.get("worker_job_id").and_then(|v| v.as_str());
                let ack_intent = ack.get("intent_id").and_then(|v| v.as_str());
                let spec_job = existing_spec.as_ref().and_then(|s| s.job_id.as_deref());
                let spec_intent = existing_spec
                    .as_ref()
                    .and_then(|s| s.install_intent.as_ref())
                    .map(|i| i.intent_id.as_str());
                let matches = spec_job.is_some()
                    && ack_job == spec_job
                    && match (ack_intent, spec_intent) {
                        (None, None) => true,
                        (Some(a), Some(s)) => a == s,
                        _ => false,
                    };
                if matches && is_resume_dispatch {
                    // Suppression relies on this ack being durable, not
                    // merely visible: prove the parent directory entry
                    // with a pinned-dir fsync first. A sync failure
                    // propagates as io (not a finalized suppression) and
                    // the ack is left intact for a later retry.
                    crate::jobspec::fsync_pinned_dir(root.omega()).map_err(OmegaError::Io)?;
                    return Err(OmegaError::Config(format!(
                        "attempt already finalized (ack on disk for job '{}'); refusing to rerun it",
                        spec_job.unwrap_or_default()
                    )));
                }
            }
        }
    }

    let journal_path = root.omega().join("journal.log");
    let prior_records = replay(&journal_path).map(|(r, _)| r).unwrap_or_default();
    let (recovery_completed, recovery_seed_reports, recovery_lineage_records) =
        recovery_plan(&req, existing_spec.as_ref(), &prior_records);

    // Adopt the saved intent ONLY for a *resume* of the saved attempt
    // (`is_resume_dispatch`) when this attempt stages none — never for a
    // fresh job superseding a completed one. A staged
    // intent with a different id than the saved one is a
    // stale/mismatched dispatch while that saved job is unfinished
    // (running/failed) and must never overwrite the bound intent under
    // the lease. A *completed* saved spec may legitimately be superseded
    // by a fresh job — staging a new intent, or staging none (plain
    // download/verify/update): the fresh job must NOT inherit the
    // completed attempt's intent, whose manifest map pins the old build
    // and would reject a changed-GID update. The new binding (if any)
    // replaces the old atomically with the new running spec, so a crash
    // there can never read as completed.
    if let Some(existing_intent) = existing_spec
        .as_ref()
        .and_then(|s| s.install_intent.as_ref())
    {
        match &req.install_intent {
            Some(staged)
                if staged.intent_id != existing_intent.intent_id
                    && existing_spec
                        .as_ref()
                        .is_some_and(|s| s.status != "completed") =>
            {
                return Err(OmegaError::Config(format!(
                    "staged install intent '{}' does not match the saved intent '{}' for this install; refusing to overwrite it under the install lease",
                    staged.intent_id, existing_intent.intent_id
                )));
            }
            None if is_resume_dispatch => req.install_intent = Some(existing_intent.clone()),
            None => {}
            Some(_) => {}
        }
    }
    // Read `-filelist` once under the install lease and share that exact
    // byte/text snapshot across intent validation, `.omega/filelist.txt`
    // persistence, and `FileFilter` construction (no TOCTOU window).
    struct FilelistSnapshot {
        bytes: Vec<u8>,
        text: String,
    }
    let filelist_snapshot: Option<FilelistSnapshot> = match &req.filelist {
        Some(path) => {
            let bytes =
                std::fs::read(path).map_err(|_| OmegaError::ReadFile { path: path.clone() })?;
            let text = std::str::from_utf8(&bytes)
                .map_err(|e| {
                    OmegaError::Config(format!(
                        "filelist {} is not valid UTF-8: {e}",
                        path.display()
                    ))
                })?
                .to_owned();
            Some(FilelistSnapshot { bytes, text })
        }
        None => None,
    };

    if let Some(intent) = &req.install_intent {
        intent
            .validate_against_filelist(&req, filelist_snapshot.as_ref().map(|s| s.text.as_str()))
            .map_err(OmegaError::Config)?;
    }
    // The staged intent's worker_job_id (null/absent on fresh staging, or
    // the previous attempt's when restaged) is never trusted as an
    // override: bind the intent to THIS run's generated job_id.
    if let Some(intent) = &mut req.install_intent {
        intent.worker_job_id = Some(job_id.clone());
    }

    let fetcher = Arc::new(LazyFetcher::new(&req, control.clone(), events.clone()));

    let journal = Arc::new(Mutex::new(
        JournalWriter::create(&journal_path).map_err(OmegaError::Io)?,
    ));
    {
        let mut j = journal.lock().await;
        j.write_record(&Record::job_started(&job_id, req.depots.len()))?;
        j.sync()?;
    }
    // Persist the intent file (inside save_job_spec_in: 0600 atomic, before
    // the spec) and the running spec binding intent_id + this run's
    // worker-generated job_id, so the job can be resumed after this
    // process (or the embedding app) exits. Keys/proxy secrets are not
    // stored unless persist_keys was opted into; see jobspec.rs.
    // Refresh the request cap from the live Control right before the
    // save: persistence and the JobStarted event below report the one
    // effective cap (including any live command already applied), and
    // the engine never writes a stale request value back over it.
    req.speed_limit_bps = Some(control.speed_limit());
    let started_speed_limit_bps = req.speed_limit_bps.unwrap_or(0);
    save_job_spec_in_with_filelist(
        root.omega(),
        &req,
        "running",
        Some(job_id.clone()),
        filelist_snapshot.as_ref().map(|s| s.bytes.as_slice()),
    )
    .map_err(OmegaError::Io)?;
    // Terminal saves must keep the durable snapshot, not reopen the caller's temporary file.
    if req.filelist.is_some() {
        req.filelist = Some(req.output_dir.join(".omega/filelist.txt"));
    }
    // JobStarted follows durable journal start + running spec (including
    // the bound intent): consumers never see a started job whose durable
    // state does not yet exist.
    let _ = events
        .send(OmegaEvent::JobStarted {
            job_id: job_id.clone(),
            depots: req.depots.len(),
            intent_id: req
                .install_intent
                .as_ref()
                .map(|intent| intent.intent_id.clone()),
            speed_limit_bps: started_speed_limit_bps,
            current_concurrency: control.limit(),
            requested_cell_id: requested_cell_for(&req),
            server_source: route_kind(&req.servers),
        })
        .await;

    let filelist_lines: Option<Vec<String>> = filelist_snapshot.map(|snap| {
        snap.text
            .lines()
            .map(|l| l.trim().to_owned())
            .filter(|l| !l.is_empty() && !l.starts_with('#'))
            .collect()
    });

    // Parse manifests upfront so we can count duplicate chunks across all
    // depots (unique chunks take 0 bytes in the dedup cache). Invalid depots
    // are isolated and reported cleanly without aborting siblings.
    let mut prepared: Vec<PreparedDepot> = Vec::new();
    let mut early_reports: Vec<DepotReport> = Vec::new();
    let mut chunk_counts: HashMap<ChunkCacheKey, u32> = HashMap::new();
    // Bound resume bytes (already identity-validated under the lease
    // above) are consumed exactly as supplied — never re-opened from
    // `manifest_path`, so a swapped file cannot change what executes.
    let mut bound_manifest_bytes = std::mem::take(&mut req.resume_manifest_bytes);

    for spec in &req.depots {
        // Recovery-only: durably completed depots from the previous job are
        // carried as seed reports, never re-parsed or re-executed.
        if recovery_completed.contains(&(spec.depot_id, spec.manifest_id)) {
            continue;
        }
        let key = match parse_depot_key(&spec.key_hex) {
            Ok(k) => k,
            Err(e) => {
                let msg = e.to_string();
                let mut j = journal.lock().await;
                let _ = j.write_record(&Record::depot_failed(spec.depot_id, &msg));
                let _ = events
                    .send(OmegaEvent::DepotFailed {
                        depot_id: spec.depot_id,
                        message: msg.clone(),
                    })
                    .await;
                early_reports.push(DepotReport {
                    depot_id: spec.depot_id,
                    manifest_id: spec.manifest_id,
                    ok: false,
                    message: msg,
                    files_completed: 0,
                    files_skipped: 0,
                    files_removed: 0,
                    bytes_downloaded: 0,
                });
                continue;
            }
        };
        let bound_bytes = bound_manifest_bytes.remove(&spec.depot_id);
        let is_bound_replacement = bound_bytes.is_some();
        let manifest_bytes = match bound_bytes {
            Some(b) => b,
            None => match std::fs::read(&spec.manifest_path) {
                Ok(b) => b,
                Err(e) => {
                    let msg = format!("cannot read manifest {}: {e}", spec.manifest_path.display());
                    let mut j = journal.lock().await;
                    let _ = j.write_record(&Record::depot_failed(spec.depot_id, &msg));
                    let _ = events
                        .send(OmegaEvent::DepotFailed {
                            depot_id: spec.depot_id,
                            message: msg.clone(),
                        })
                        .await;
                    early_reports.push(DepotReport {
                        depot_id: spec.depot_id,
                        manifest_id: spec.manifest_id,
                        ok: false,
                        message: msg,
                        files_completed: 0,
                        files_skipped: 0,
                        files_removed: 0,
                        bytes_downloaded: 0,
                    });
                    continue;
                }
            },
        };
        // The parsed manifest must actually be the depot/GID the caller
        // asked for: a wrong or appended manifest file would otherwise
        // download with this spec's key and have its bytes saved under the
        // spec GID, poisoning later CAS/delta reuse.
        let manifest = match load_manifest(&manifest_bytes, &key).and_then(|m| {
            if is_bound_replacement {
                // Bound replacement bytes were identity-validated under
                // the lease before persistence; re-assert strict identity
                // on the exact parsed manifest being consumed (absent
                // identity is a hard mismatch here, unlike unbound legacy
                // manifests below).
                if m.depot_id != Some(DepotId(spec.depot_id))
                    || m.manifest_id != Some(ManifestId(spec.manifest_id))
                {
                    return Err(OmegaError::Manifest(format!(
                        "resume manifest override for depot {} identity does not match saved depot {} manifest {}",
                        spec.depot_id, spec.depot_id, spec.manifest_id
                    )));
                }
            } else {
                if let Some(d) = m.depot_id {
                    if d.0 != spec.depot_id {
                        return Err(OmegaError::Manifest(format!(
                            "manifest depot_id {} does not match requested depot {}",
                            d.0, spec.depot_id
                        )));
                    }
                }
                if let Some(g) = m.manifest_id {
                    if g.0 != spec.manifest_id {
                        return Err(OmegaError::Manifest(format!(
                            "manifest_id {} does not match requested manifest {}",
                            g.0, spec.manifest_id
                        )));
                    }
                }
            }
            Ok(m)
        }) {
            Ok(m) => m,
            Err(e) => {
                let msg = e.to_string();
                let mut j = journal.lock().await;
                let _ = j.write_record(&Record::depot_failed(spec.depot_id, &msg));
                let _ = events
                    .send(OmegaEvent::DepotFailed {
                        depot_id: spec.depot_id,
                        message: msg.clone(),
                    })
                    .await;
                early_reports.push(DepotReport {
                    depot_id: spec.depot_id,
                    manifest_id: spec.manifest_id,
                    ok: false,
                    message: msg,
                    files_completed: 0,
                    files_skipped: 0,
                    files_removed: 0,
                    bytes_downloaded: 0,
                });
                continue;
            }
        };
        prepared.push(PreparedDepot {
            spec: spec.clone(),
            key,
            manifest_bytes,
            manifest,
        });
    }

    // Installation-wide ownership: new depots take request-order overlay
    // precedence, retained across partial updates/resumes. Resolve aliases
    // before scheduling writers to avoid racing for one physical destination.
    // Validate selective filelist upfront so an invalid regex fails closed
    // before ownership planning instead of degrading to FileFilter::None.
    let ownership_filter = match filelist_lines.as_deref() {
        Some(lines) => FileFilter::from_filelist(lines)
            .map_err(|e| OmegaError::Config(format!("invalid filelist: {e}")))?,
        None => FileFilter::None,
    };
    // A corrupt config is reported by every affected run_depot before any
    // content writes; never save this planning fallback over installed state.
    let installed = DepotConfig::load_in(root.config()).unwrap_or_default();
    let inputs: Vec<_> = prepared
        .iter()
        .map(|p| (p.spec.depot_id, &p.manifest))
        .collect();
    let plan = crate::install_plan::InstallPlan::build(
        &root,
        &installed,
        &inputs,
        &ownership_filter,
        filelist_lines.is_some(),
    )?;
    // Persist migration of legacy overlay order too, so an unrequested
    // sibling cannot receive a different precedence on the next partial job.
    if let Ok(mut state) = DepotConfig::load_in(root.config()) {
        let mut changed = false;
        for (&id, info) in &mut state.depots {
            if info.install_order == 0 {
                info.install_order = plan.orders[&id];
                changed = true;
            }
        }
        if changed {
            state.save_in(root.config())?;
        }
    }
    let path_owners_map = plan.owners;
    let mut job_total_bytes = 0u64;
    let mut job_total_compressed_bytes = 0u64;
    let mut job_total_files = 0u64;
    for prep in &prepared {
        for f in &prep.manifest.files {
            if !ownership_filter.matches(&f.filename) {
                continue;
            }
            if let Ok(rel) = sanitize_rel_path(&f.filename) {
                if path_owners_map.get(&rel) != Some(&prep.spec.depot_id) {
                    continue;
                }
            }
            job_total_bytes = job_total_bytes.saturating_add(f.size);
            job_total_files = job_total_files.saturating_add(1);
            for c in &f.chunks {
                job_total_compressed_bytes = job_total_compressed_bytes
                    .saturating_add(u64::from(c.compressed_size.unwrap_or(c.uncompressed_size)));
                if c.id.0 == [0u8; 20] {
                    continue;
                }
                let k = ChunkCacheKey {
                    sha1: c.id.0,
                    size: c.uncompressed_size,
                    checksum: c.checksum,
                };
                let entry = chunk_counts.entry(k).or_insert(0);
                *entry = entry.saturating_add(1);
            }
        }
    }
    let _ = events
        .send(OmegaEvent::JobPlan {
            depots: prepared.len(),
            total_bytes: job_total_bytes,
            total_compressed_bytes: job_total_compressed_bytes,
            total_files: job_total_files,
        })
        .await;
    // Drop entries with count == 1 so unique chunks occupy zero cache entries.
    chunk_counts.retain(|_, count| *count > 1);
    let path_owners = Arc::new(path_owners_map);

    let keep_files = plan.keep_files;
    // A selective job must never retire unselected files. Keep its pending
    // deletions until a later full-depot reconciliation.
    let defer_pruning = filelist_lines.is_some() || !plan.unknown_legacy.is_empty();
    if !plan.unknown_legacy.is_empty() {
        eprintln!("omega_factor: pruning deferred: legacy depots {:?} have no installed ownership state; include them in a job to reconcile", plan.unknown_legacy);
    }

    let config_lock = Arc::new(Mutex::new(()));
    let payload_budget = Arc::new(PayloadBudget::new(
        req.payload_budget_bytes_override
            .unwrap_or(CHUNK_PAYLOAD_BUDGET_BYTES),
    ));
    let dedup = Arc::new(ChunkDedupCache::new(chunk_counts, payload_budget));
    let cpu_threads = std::thread::available_parallelism()
        .map(|n| n.get().saturating_sub(1).max(1))
        .unwrap_or(2);
    let max_open_reuse_sources = max_open_reuse_handles(cpu_threads);
    let cpu_sem = Arc::new(Semaphore::new(cpu_threads));
    let file_sem = Arc::new(Semaphore::new(FILE_WINDOW));
    let prior_records = Arc::new(prior_records);

    let job_verified_bytes = Arc::new(AtomicU64::new(0));
    let mut set: JoinSet<DepotRunResult> = JoinSet::new();
    for prep in prepared {
        let install_order = plan.orders[&prep.spec.depot_id];
        let ctx = DepotCtx {
            install_order,
            spec: prep.spec,
            key: prep.key,
            manifest_bytes: prep.manifest_bytes,
            manifest: prep.manifest,
            output_dir: req.output_dir.clone(),
            root: root.clone(),
            fetcher: fetcher.clone(),
            control: control.clone(),
            events: events.clone(),
            journal: journal.clone(),
            config_lock: config_lock.clone(),
            dedup: dedup.clone(),
            cpu_sem: cpu_sem.clone(),
            max_open_reuse_sources,
            file_sem: file_sem.clone(),
            prior_records: prior_records.clone(),
            filelist_lines: filelist_lines.clone(),
            path_owners: path_owners.clone(),
            job_verified_bytes: job_verified_bytes.clone(),
            available_space_override: req.available_space_override,
            verify: req.verify,
            non_atomic: req.non_atomic,
        };
        set.spawn(async move { run_depot(ctx).await });
    }

    let mut reports: Vec<DepotReport> = recovery_seed_reports;
    reports.extend(early_reports);
    let mut compacted_records: Vec<Record> = vec![Record::job_started(&job_id, req.depots.len())];
    // Completed-sibling lineage (prior segment records) rides into the new
    // compacted journal so recovery evidence survives repeated retries.
    compacted_records.extend(recovery_lineage_records);

    while let Some(joined) = set.join_next().await {
        match joined {
            Ok(res) => {
                if res.report.ok {
                    compacted_records.extend(res.records);
                }
                reports.push(res.report);
            }
            Err(e) => reports.push(DepotReport {
                depot_id: 0,
                manifest_id: 0,
                ok: false,
                message: format!("depot task panicked/failed to join: {e}"),
                files_completed: 0,
                files_skipped: 0,
                files_removed: 0,
                bytes_downloaded: 0,
            }),
        }
    }

    // Pending deletions were persisted before any file promotion/config
    // commit. Reload them even when this is a retry after the new manifest
    // was installed: a crash must not forget the old file set.
    if reports.iter().any(|r| r.ok) {
        let finalized = (|| -> std::io::Result<Vec<(u32, String)>> {
            // Deletion authority is the durable pending set, not an optional
            // manifest cache used for chunk reuse.
            let mut old_manifests: Vec<(u32, DepotManifest)> = Vec::new();
            let mut config = DepotConfig::load_in(root.config())?;
            for r in reports.iter().filter(|r| r.ok) {
                if let Some(info) = config.depots.get(&r.depot_id) {
                    let files = info
                        .pending_prune
                        .iter()
                        .map(|p| ManifestFile::new(p.clone(), 0))
                        .collect();
                    old_manifests.push((r.depot_id, DepotManifest::new(files)));
                }
            }
            let removed = if defer_pruning {
                Vec::new()
            } else {
                prune_removed_files_in(&root, &old_manifests, &keep_files)?
            };
            if !defer_pruning {
                for r in reports.iter().filter(|r| r.ok) {
                    if let Some(info) = config.depots.get_mut(&r.depot_id) {
                        info.pending_prune.clear();
                    }
                }
            }
            config.save_in(root.config())?;
            Ok(removed)
        })();
        match finalized {
            Ok(removed) => {
                for (depot_id, name) in removed {
                    if let Some(r) = reports.iter_mut().find(|r| r.depot_id == depot_id) {
                        r.files_removed += 1;
                    }
                    let _ = events
                        .send(OmegaEvent::FileRemoved {
                            depot_id,
                            filename: name,
                        })
                        .await;
                }
            }
            Err(e) => {
                for r in reports.iter_mut().filter(|r| r.ok) {
                    r.ok = false;
                    r.message = format!("finalize installation: {e}");
                    let mut writer = journal.lock().await;
                    let _ = writer.write_record(&Record::depot_failed(r.depot_id, &r.message));
                    let _ = writer.sync();
                    drop(writer);
                    let _ = events
                        .send(OmegaEvent::DepotFailed {
                            depot_id: r.depot_id,
                            message: r.message.clone(),
                        })
                        .await;
                }
            }
        }
    }

    for r in &mut reports {
        if r.ok {
            // Completion is a commit point, not merely the end of fetching:
            // metadata and stale-file reconciliation have succeeded first.
            let record = Record::depot_completed(r.depot_id, r.manifest_id, r.bytes_downloaded);
            let result = {
                let mut writer = journal.lock().await;
                writer.write_record(&record).and_then(|()| writer.sync())
            };
            if let Err(e) = result {
                r.ok = false;
                r.message = format!("persist journal completion: {e}");
                let _ = events
                    .send(OmegaEvent::DepotFailed {
                        depot_id: r.depot_id,
                        message: r.message.clone(),
                    })
                    .await;
                continue;
            }
            compacted_records.push(record);
            // Completion is already durable. Scratch cleanup is best-effort
            // and never changes whether installed content is committed.
            let _ = root.cleanup_staging(r.depot_id);
            let _ = events
                .send(OmegaEvent::DepotFinished {
                    depot_id: r.depot_id,
                    files_completed: r.files_completed,
                    files_skipped: r.files_skipped,
                    files_removed: r.files_removed,
                    bytes_downloaded: r.bytes_downloaded,
                })
                .await;
        }
    }
    reports.sort_by_key(|r| r.depot_id);

    fetcher.shutdown().await;

    let report = JobReport {
        job_id: job_id.clone(),
        depots: reports,
        wire_bytes: fetcher.wire_bytes(),
        chunks_fetched: fetcher.fetched_chunks(),
        retries: fetcher.retries(),
    };
    // Terminal housekeeping begins here. Every depot has already reached a
    // durable, REQUIRED outcome above: per-depot install-state persistence
    // gates `run_depot`, and each `depot_completed`/`depot_failed` journal
    // record is written + synced before it counts (a failure there flips
    // the depot to failed). Journal compaction and the final job-spec save
    // only *record* that outcome, so their failure must not retroactively
    // fail a completed job or strand it as `running` with no incomplete
    // depots: warn, leave the durable journal state reconciled as far as
    // the filesystem allows, and return the report.
    let mut housekeeping_warnings: Vec<String> = Vec::new();
    if report.success() {
        compacted_records.push(Record::job_finished(&job_id, true));
        drop(journal);
        if let Err(e) = compact_journal(&journal_path, &compacted_records) {
            // Fallback reconciliation: append the terminal record to the
            // uncompacted journal so replay still sees a finished job
            // (compaction is only bounded-size housekeeping).
            let fallback = (|| -> std::io::Result<()> {
                let mut writer = JournalWriter::create(&journal_path)?;
                writer.write_record(&Record::job_finished(&job_id, true))?;
                writer.sync()
            })();
            match fallback {
                Ok(()) => housekeeping_warnings.push(format!(
                    "terminal journal compaction failed ({e}); appended job_finished to the uncompacted journal instead - durable per-depot completions stand, no re-download needed"
                )),
                Err(fe) => housekeeping_warnings.push(format!(
                    "terminal journal compaction failed ({e}) and appending job_finished also failed ({fe}); per-depot journal completions are already durable"
                )),
            }
        }
    } else {
        let mut j = journal.lock().await;
        let res = j
            .write_record(&Record::job_finished(&job_id, false))
            .and_then(|()| j.sync());
        if let Err(e) = res {
            housekeeping_warnings.push(format!(
                "failed to append terminal job_failed record ({e}); per-depot journal records are already durable"
            ));
        }
    }
    let spec_status = if report.success() {
        "completed"
    } else {
        "failed"
    };
    // Final save refreshes from the live Control again (same one-source
    // rule as the running save): the persisted cap is the effective cap
    // at save time, never a stale startup snapshot.
    req.speed_limit_bps = Some(control.speed_limit());
    if let Err(e) = save_job_spec_in(root.omega(), &req, spec_status, Some(job_id.clone())) {
        housekeeping_warnings.push(format!(
            "failed to persist final job spec (status={spec_status}: {e}); terminal housekeeping only - per-depot journal records are durable and reconcilable without re-downloading committed content"
        ));
    }
    for warning in &housekeeping_warnings {
        eprintln!("omega_factor: warning: {warning}");
    }
    let (route_st, auth_needed, auth_recovery_count) = fetcher.route_snapshot();
    let _ = events
        .send(OmegaEvent::JobFinished {
            job_id,
            success: report.success(),
            wire_bytes: report.wire_bytes,
            chunks_fetched: report.chunks_fetched,
            retries: report.retries,
            verified_bytes: job_verified_bytes.load(Ordering::Relaxed),
            requested_route: route_st.requested_route,
            effective_route: route_st.effective_route,
            requested_cell_id: route_st.requested_cell_id,
            lancache_detected: route_st.lancache_detected,
            fallback_occurred: route_st.fallback_occurred,
            fallback_reason: route_st.fallback_reason,
            auth_needed,
            auth_recovery_count,
        })
        .await;
    Ok(report)
}
