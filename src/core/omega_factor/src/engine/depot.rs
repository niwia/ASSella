use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use tokio::sync::{mpsc, Mutex, OwnedSemaphorePermit, Semaphore};
use tokio::task::JoinSet;
use tokio_util::sync::CancellationToken;

use crate::depot_config::DepotConfig;
use crate::fetcher::Control;
use crate::filter::FileFilter;
use crate::install_root::{Directory, InstallRoot};
use crate::journal::{file_stat_hints, incomplete_completed_files, JournalWriter, Record};
use crate::manifest::{DepotManifest, ManifestFile};
use crate::planner::{build_cas, load_previous_manifest, sanitize_rel_path, Cas};
use crate::types::{DepotFileFlags, DepotId, DepotKey, ManifestId};

use super::chunk_cache::ChunkDedupCache;
use super::file_worker::{process_one_file, FileOutcome, FileScope, FileTask};
use super::routing::LazyFetcher;
use super::types::{DepotReport, DepotSpec, OmegaEvent};

/// Throttle for mid-file Progress events emitted from the chunk path.
const PROGRESS_INTERVAL_MS: u64 = 250;
fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

/// Atomically claim the right to emit a throttled Progress event: succeeds
/// for the first caller and then at most once per PROGRESS_INTERVAL_MS
/// (per depot, via a shared atomic). `now` is injected for testability.
fn try_claim_progress_slot(last_ms: &AtomicU64, now: u64) -> bool {
    loop {
        let prev = last_ms.load(Ordering::Relaxed);
        if prev != 0 && now.saturating_sub(prev) < PROGRESS_INTERVAL_MS {
            return false;
        }
        if last_ms
            .compare_exchange_weak(prev, now, Ordering::Relaxed, Ordering::Relaxed)
            .is_ok()
        {
            return true;
        }
    }
}

pub(super) struct DepotCtx {
    pub(super) install_order: u64,
    pub(super) spec: DepotSpec,
    pub(super) key: DepotKey,
    pub(super) manifest_bytes: Vec<u8>,
    pub(super) manifest: DepotManifest,
    pub(super) output_dir: PathBuf,
    pub(super) root: Arc<InstallRoot>,
    pub(super) fetcher: Arc<LazyFetcher>,
    pub(super) control: Arc<Control>,
    pub(super) events: mpsc::Sender<OmegaEvent>,
    pub(super) journal: Arc<Mutex<JournalWriter>>,
    pub(super) config_lock: Arc<Mutex<()>>,
    pub(super) dedup: Arc<ChunkDedupCache>,
    pub(super) cpu_sem: Arc<Semaphore>,
    pub(super) max_open_reuse_sources: usize,
    pub(super) file_window: usize,
    pub(super) file_sem: Arc<Semaphore>,
    pub(super) prior_records: Arc<Vec<Record>>,
    pub(super) filelist_lines: Option<Vec<String>>,
    pub(super) path_owners: Arc<HashMap<PathBuf, u32>>,
    pub(super) job_verified_bytes: Arc<AtomicU64>,
    pub(super) available_space_override: Option<u64>,
    pub(super) verify: bool,
}

pub(super) struct DepotRunResult {
    pub(super) report: DepotReport,
    pub(super) records: Vec<Record>,
}

/// Phase counters for speed/ETA honesty: whole-file hash verify work,
/// local reuse satisfaction, and planned fetch wire bytes.
pub(super) struct DepotMetrics {
    pub(super) total_bytes: u64,
    pub(super) total_files: u64,
    pub(super) completed_bytes: AtomicU64,
    // Shared throttle slot for mid-file Progress events from chunk tasks.
    progress_last_ms: AtomicU64,
    pub(super) verified_bytes: AtomicU64,
    // In-flight probe-hash bytes right now (not cumulative); probes add
    // per buffer and subtract their total on every exit path.
    pub(super) hashing_bytes: AtomicU64,
    job_verified_bytes: Arc<AtomicU64>,
    pub(super) reused_bytes_total: AtomicU64,
    pub(super) planned_wire_bytes: AtomicU64,
    pub(super) completed_wire_bytes: AtomicU64,
    pub(super) planned_files: AtomicU64,
}

impl DepotMetrics {
    fn new(total_bytes: u64, total_files: u64, job_verified_bytes: Arc<AtomicU64>) -> Self {
        Self {
            total_bytes,
            total_files,
            completed_bytes: AtomicU64::new(0),
            progress_last_ms: AtomicU64::new(0),
            verified_bytes: AtomicU64::new(0),
            hashing_bytes: AtomicU64::new(0),
            job_verified_bytes,
            reused_bytes_total: AtomicU64::new(0),
            planned_wire_bytes: AtomicU64::new(0),
            completed_wire_bytes: AtomicU64::new(0),
            planned_files: AtomicU64::new(0),
        }
    }

    pub(super) fn record_verified(&self, bytes: u64) {
        if bytes > 0 {
            self.verified_bytes.fetch_add(bytes, Ordering::Relaxed);
            self.job_verified_bytes.fetch_add(bytes, Ordering::Relaxed);
        }
    }

    pub(super) fn add_hashing_bytes(&self, bytes: u64) {
        if bytes > 0 {
            self.hashing_bytes.fetch_add(bytes, Ordering::Relaxed);
        }
    }

    pub(super) fn sub_hashing_bytes(&self, bytes: u64) {
        if bytes > 0 {
            // Saturating: a probe must never underflow the counter even
            // if adds/subtracts race across concurrent file tasks.
            let _ = self
                .hashing_bytes
                .try_update(Ordering::Relaxed, Ordering::Relaxed, |v| {
                    Some(v.saturating_sub(bytes))
                });
        }
    }

    pub(super) fn progress_event(
        &self,
        depot_id: u32,
        wire_bytes_total: u64,
        speed_limit_bps: u64,
        current_concurrency: usize,
    ) -> OmegaEvent {
        OmegaEvent::Progress {
            depot_id,
            completed_bytes: self.completed_bytes.load(Ordering::Relaxed),
            total_bytes: self.total_bytes,
            wire_bytes_total,
            verified_bytes: self.verified_bytes.load(Ordering::Relaxed),
            hashing_bytes: self.hashing_bytes.load(Ordering::Relaxed),
            reused_bytes: self.reused_bytes_total.load(Ordering::Relaxed),
            planned_wire_bytes: self.planned_wire_bytes.load(Ordering::Relaxed),
            completed_wire_bytes: self.completed_wire_bytes.load(Ordering::Relaxed),
            planned_files: self.planned_files.load(Ordering::Relaxed),
            speed_limit_bps,
            current_concurrency,
        }
    }

    pub(super) fn final_progress_event(
        &self,
        depot_id: u32,
        wire_bytes_total: u64,
        speed_limit_bps: u64,
        current_concurrency: usize,
    ) -> OmegaEvent {
        OmegaEvent::Progress {
            depot_id,
            completed_bytes: self.total_bytes,
            total_bytes: self.total_bytes,
            wire_bytes_total,
            verified_bytes: self.verified_bytes.load(Ordering::Relaxed),
            hashing_bytes: self.hashing_bytes.load(Ordering::Relaxed),
            reused_bytes: self.reused_bytes_total.load(Ordering::Relaxed),
            planned_wire_bytes: self.planned_wire_bytes.load(Ordering::Relaxed),
            completed_wire_bytes: self.completed_wire_bytes.load(Ordering::Relaxed),
            planned_files: self.total_files,
            speed_limit_bps,
            current_concurrency,
        }
    }

    pub(super) async fn maybe_emit_progress(
        &self,
        depot_id: u32,
        fetcher: &LazyFetcher,
        events: &mpsc::Sender<OmegaEvent>,
    ) {
        if try_claim_progress_slot(&self.progress_last_ms, now_ms()) {
            let _ = events
                .send(self.progress_event(
                    depot_id,
                    fetcher.wire_bytes(),
                    fetcher.speed_limit(),
                    fetcher.current_concurrency(),
                ))
                .await;
        }
    }

    /// Synchronous variant for blocking closures (probe hashing): record
    /// verified bytes and best-effort emit a throttled Progress snapshot
    /// without awaiting. Drops the event under channel backpressure —
    /// progress telemetry is lossy by design here.
    pub(super) fn record_verified_progress(
        &self,
        depot_id: u32,
        delta: u64,
        fetcher: &LazyFetcher,
        events: &mpsc::Sender<OmegaEvent>,
    ) {
        self.record_verified(delta);
        if try_claim_progress_slot(&self.progress_last_ms, now_ms()) {
            let _ = events.try_send(self.progress_event(
                depot_id,
                fetcher.wire_bytes(),
                fetcher.speed_limit(),
                fetcher.current_concurrency(),
            ));
        }
    }
}

/// Immutable per-depot state shared across all `FileTask`s.
pub(super) struct DepotShared {
    pub(super) depot_id: u32,
    pub(super) output_dir: PathBuf,
    pub(super) key: DepotKey,
    pub(super) cas: Cas,
    pub(super) fetcher: Arc<LazyFetcher>,
    pub(super) depot_cancel: CancellationToken,
    pub(super) dedup: Arc<ChunkDedupCache>,
    pub(super) cpu_sem: Arc<Semaphore>,
    pub(super) max_open_reuse_sources: usize,
    pub(super) events: mpsc::Sender<OmegaEvent>,
    pub(super) metrics: DepotMetrics,
    pub(super) journal_skip_files: HashSet<String>,
    pub(super) stat_hints: HashMap<String, (u64, u128)>,
    pub(super) verify: bool,
    pub(super) available_space_override: Option<u64>,
}

impl DepotCtx {
    async fn fail(&self, message: String) -> DepotRunResult {
        {
            let mut j = self.journal.lock().await;
            let _ = j.write_record(&Record::depot_failed(self.spec.depot_id, &message));
            let _ = j.sync();
        }
        let _ = self
            .events
            .send(OmegaEvent::DepotFailed {
                depot_id: self.spec.depot_id,
                message: message.clone(),
            })
            .await;
        DepotRunResult {
            report: DepotReport {
                depot_id: self.spec.depot_id,
                manifest_id: self.spec.manifest_id,
                ok: false,
                message,
                files_completed: 0,
                files_skipped: 0,
                files_removed: 0,
                bytes_downloaded: 0,
            },
            records: Vec::new(),
        }
    }
}

struct LoopState {
    files_completed: u64,
    files_skipped: u64,
    bytes_downloaded: u64,
    last_progress: Instant,
    last_pct: i64,
    fatal_err: Option<String>,
    depot_records: Vec<Record>,
}

impl LoopState {
    #[allow(clippy::too_many_arguments)]
    fn spawn_file(
        &mut self,
        ctx: &DepotCtx,
        shared: &Arc<DepotShared>,
        staging_dir: &Arc<Directory>,
        active: &mut JoinSet<std::result::Result<FileOutcome, String>>,
        file_idx: usize,
        file: &ManifestFile,
        rel: PathBuf,
        norm_name: String,
        permit: OwnedSemaphorePermit,
    ) {
        match ctx.root.content(&rel, true) {
            Ok(content_path) => {
                let dest_path = content_path.path().to_path_buf();
                let scope = Arc::new(FileScope {
                    _root: ctx.root.clone(),
                    content: content_path,
                    staging: staging_dir.clone(),
                    _file_permit: permit,
                });
                let task = FileTask {
                    file_idx,
                    file: file.clone(),
                    norm_name,
                    rel_path: rel,
                    scope,
                    dest_path,
                    shared: shared.clone(),
                };
                active.spawn(async move { process_one_file(task).await });
            }
            Err(e) => {
                drop(permit);
                self.fatal_err = Some(format!("resolve {}: {e}", rel.display()));
                shared.depot_cancel.cancel();
            }
        }
    }

    async fn handle_joined(
        &mut self,
        ctx: &DepotCtx,
        shared: &DepotShared,
        joined: std::result::Result<
            std::result::Result<FileOutcome, String>,
            tokio::task::JoinError,
        >,
    ) {
        match joined {
            Ok(Ok(FileOutcome::Completed {
                name,
                bytes,
                mtime_ns,
            })) => {
                self.files_completed += 1;
                self.bytes_downloaded += bytes;
                let rec = Record::file_completed(
                    ctx.spec.depot_id,
                    ctx.spec.manifest_id,
                    &name,
                    bytes,
                    mtime_ns,
                );
                let written = ctx.journal.lock().await.write_record(&rec);
                if let Err(e) = written {
                    self.fatal_err = Some(format!("persist file completion: {e}"));
                    shared.depot_cancel.cancel();
                }
                self.depot_records.push(rec);
                let _ = ctx
                    .events
                    .send(OmegaEvent::FileCompleted {
                        depot_id: ctx.spec.depot_id,
                        filename: name,
                    })
                    .await;
            }
            Ok(Ok(FileOutcome::Skipped {
                name,
                bytes,
                mtime_ns,
            })) => {
                self.files_skipped += 1;
                self.bytes_downloaded += bytes;
                self.depot_records.push(Record::file_completed(
                    ctx.spec.depot_id,
                    ctx.spec.manifest_id,
                    &name,
                    bytes,
                    mtime_ns,
                ));
                let _ = ctx
                    .events
                    .send(OmegaEvent::FileSkipped {
                        depot_id: ctx.spec.depot_id,
                        filename: name,
                    })
                    .await;
            }
            Ok(Err(e)) => {
                if self.fatal_err.is_none() {
                    self.fatal_err = Some(e);
                    shared.depot_cancel.cancel();
                }
            }
            Err(e) => {
                if self.fatal_err.is_none() {
                    self.fatal_err = Some(format!("file task panicked: {e}"));
                    shared.depot_cancel.cancel();
                }
            }
        }

        let done = shared.metrics.completed_bytes.load(Ordering::Relaxed);
        let pct = if shared.metrics.total_bytes > 0 {
            ((done as f64 / shared.metrics.total_bytes as f64) * 100.0) as i64
        } else {
            100
        };
        if pct != self.last_pct || self.last_progress.elapsed().as_millis() >= 250 {
            self.last_pct = pct;
            self.last_progress = Instant::now();
            let _ = ctx
                .events
                .send(shared.metrics.progress_event(
                    ctx.spec.depot_id,
                    ctx.fetcher.wire_bytes(),
                    ctx.control.speed_limit(),
                    ctx.control.limit(),
                ))
                .await;
        }
    }
}

/// Largest-files-first dispatch order: directories first (cheap local
/// mkdirs unblock nothing but cost no window time), then descending size
/// so long-tail files start early, ties keep manifest order. Original
/// manifest indices are preserved (staging `.part`/`.idx` naming depends
/// on them). Symlinks sort as regular files by size.
fn order_manifest_files(files: &[ManifestFile]) -> Vec<(usize, &ManifestFile)> {
    let mut ordered: Vec<(usize, &ManifestFile)> = files.iter().enumerate().collect();
    ordered.sort_by(|(ia, a), (ib, b)| {
        let da = DepotFileFlags::from_bits_retain(a.flags).is_directory();
        let db = DepotFileFlags::from_bits_retain(b.flags).is_directory();
        db.cmp(&da)
            .then_with(|| b.size.cmp(&a.size))
            .then_with(|| ia.cmp(ib))
    });
    ordered
}

pub(super) async fn run_depot(ctx: DepotCtx) -> DepotRunResult {
    let depot_id = DepotId(ctx.spec.depot_id);
    let manifest_id = ManifestId(ctx.spec.manifest_id);
    let key = ctx.key.clone();
    let manifest_bytes = ctx.manifest_bytes.clone();
    let manifest = ctx.manifest.clone();

    let filter = match &ctx.filelist_lines {
        Some(lines) => match FileFilter::from_filelist(lines) {
            Ok(f) => f,
            Err(e) => return ctx.fail(format!("invalid filelist: {e}")).await,
        },
        None => FileFilter::None,
    };

    let is_owned = |f: &ManifestFile| -> bool {
        sanitize_rel_path(&f.filename)
            .ok()
            .is_none_or(|rel| ctx.path_owners.get(&rel) == Some(&ctx.spec.depot_id))
    };

    // Saturating: file sizes are manifest-controlled u64s; a plain sum
    // panics (debug) or wraps (release) on crafted near-u64::MAX values.
    let total_bytes: u64 = manifest
        .files
        .iter()
        .filter(|f| filter.matches(&f.filename) && is_owned(f))
        .fold(0u64, |acc, f| acc.saturating_add(f.size));
    let total_files: u64 = manifest
        .files
        .iter()
        .filter(|f| filter.matches(&f.filename) && is_owned(f))
        .count() as u64;

    let _ = ctx
        .events
        .send(OmegaEvent::DepotStarted {
            depot_id: ctx.spec.depot_id,
            manifest_id: ctx.spec.manifest_id,
            total_bytes,
            total_compressed_bytes: manifest.total_compressed_size.unwrap_or(0),
            total_files,
        })
        .await;
    let started = {
        let mut j = ctx.journal.lock().await;
        j.write_record(&Record::depot_started(
            ctx.spec.depot_id,
            ctx.spec.manifest_id,
        ))
        .and_then(|()| j.sync())
    };
    if let Err(e) = started {
        return ctx.fail(format!("persist depot start: {e}")).await;
    }

    // Load previous manifest + CAS safely under config_lock.
    let old_manifest: Option<DepotManifest> = {
        let _guard = ctx.config_lock.lock().await;
        let prev = load_previous_manifest(
            ctx.root.config(),
            ctx.root.manifests(),
            depot_id,
            manifest_id,
            &key,
        );
        let mut cfg = match DepotConfig::load_in(ctx.root.config()) {
            Ok(cfg) => cfg,
            Err(e) => return ctx.fail(format!("read depot config: {e}")).await,
        };
        cfg.set_installing(depot_id, manifest_id, &key);
        let info = cfg
            .depots
            .get_mut(&ctx.spec.depot_id)
            .expect("just inserted");
        info.install_order = ctx.install_order;
        // Native ownership is authoritative even when the optional delta
        // manifest is missing/corrupt. Never let that cache invent deletions.
        if let Some(files) = &info.files {
            info.pending_prune.extend(files.iter().cloned());
        } else if let Some(old) = &prev {
            for file in &old.files {
                if let Ok(path) = sanitize_rel_path(&file.filename) {
                    info.pending_prune.push(path.to_string_lossy().into_owned());
                }
            }
        }
        info.pending_prune.sort();
        info.pending_prune.dedup();
        let mut paths = if ctx.filelist_lines.is_some() {
            info.files.take().unwrap_or_default()
        } else {
            Vec::new()
        };
        paths.extend(
            manifest
                .files
                .iter()
                .filter(|f| filter.matches(&f.filename))
                .filter_map(|f| sanitize_rel_path(&f.filename).ok())
                .map(|p| p.to_string_lossy().into_owned()),
        );
        paths.sort();
        paths.dedup();
        info.files = Some(paths);
        if let Err(e) = cfg.save_in(ctx.root.config()) {
            return ctx.fail(format!("persist installing state: {e}")).await;
        }
        prev
    };
    let cas = old_manifest.as_ref().map(build_cas).unwrap_or_default();

    let journal_skip_files: HashSet<String> = if ctx.verify {
        HashSet::new()
    } else {
        incomplete_completed_files(&ctx.prior_records, ctx.spec.depot_id, ctx.spec.manifest_id)
    };
    let stat_hints: HashMap<String, (u64, u128)> = if ctx.verify {
        HashMap::new()
    } else {
        file_stat_hints(&ctx.prior_records, ctx.spec.depot_id, ctx.spec.manifest_id)
    };

    let staging_dir = match ctx.root.staging(ctx.spec.depot_id) {
        Ok(dir) => dir,
        Err(e) => return ctx.fail(format!("create staging dir: {e}")).await,
    };

    let depot_cancel = ctx.control.cancel_token().child_token();
    let shared = Arc::new(DepotShared {
        depot_id: ctx.spec.depot_id,
        output_dir: ctx.output_dir.clone(),
        key: key.clone(),
        cas,
        fetcher: ctx.fetcher.clone(),
        depot_cancel: depot_cancel.clone(),
        dedup: ctx.dedup.clone(),
        cpu_sem: ctx.cpu_sem.clone(),
        max_open_reuse_sources: ctx.max_open_reuse_sources,
        events: ctx.events.clone(),
        metrics: DepotMetrics::new(total_bytes, total_files, ctx.job_verified_bytes.clone()),
        journal_skip_files,
        stat_hints,
        verify: ctx.verify,
        available_space_override: ctx.available_space_override,
    });
    let mut state = LoopState {
        files_completed: 0,
        files_skipped: 0,
        bytes_downloaded: 0,
        last_progress: Instant::now(),
        last_pct: -1,
        fatal_err: None,
        depot_records: vec![Record::depot_started(
            ctx.spec.depot_id,
            ctx.spec.manifest_id,
        )],
    };

    // Dropping a job/depot aborts its file tasks instead of detaching writers.
    let mut active = JoinSet::new();
    let ordered_files = order_manifest_files(&manifest.files);
    let mut file_iter = ordered_files.into_iter().peekable();

    let staging_dir = Arc::new(staging_dir);
    let mut pending_file: Option<(usize, &ManifestFile, PathBuf, String)> = None;

    while (pending_file.is_some()
        || (file_iter.peek().is_some()
            && state.fatal_err.is_none()
            && !depot_cancel.is_cancelled()))
        || !active.is_empty()
    {
        if state.fatal_err.is_some() || depot_cancel.is_cancelled() {
            pending_file = None;
        }
        while active.len() < ctx.file_window
            && state.fatal_err.is_none()
            && !depot_cancel.is_cancelled()
        {
            if pending_file.is_none() {
                let Some((file_idx, file)) = file_iter.next() else {
                    break;
                };
                let norm_name = file.normalized_path();
                if !filter.matches(&file.filename) {
                    state.files_skipped += 1;
                    let _ = ctx
                        .events
                        .send(OmegaEvent::FileSkipped {
                            depot_id: ctx.spec.depot_id,
                            filename: norm_name,
                        })
                        .await;
                    continue;
                }
                let rel = match sanitize_rel_path(&file.filename) {
                    Ok(r) => r,
                    Err(e) => {
                        state.fatal_err = Some(e.to_string());
                        break;
                    }
                };
                if ctx.path_owners.get(&rel) != Some(&ctx.spec.depot_id) {
                    state.files_skipped += 1;
                    continue;
                }
                let flags = DepotFileFlags::from_bits_retain(file.flags);
                if flags.is_directory() {
                    if let Err(e) = ctx.root.content_directory(&rel, true) {
                        state.fatal_err = Some(format!("mkdir {}: {e}", rel.display()));
                        break;
                    }
                    shared.metrics.planned_files.fetch_add(1, Ordering::Relaxed);
                    continue;
                }
                pending_file = Some((file_idx, file, rel, norm_name));
            }

            if let Ok(permit) = ctx.file_sem.clone().try_acquire_owned() {
                let (file_idx, file, rel, norm_name) = pending_file.take().expect("just populated");
                state.spawn_file(
                    &ctx,
                    &shared,
                    &staging_dir,
                    &mut active,
                    file_idx,
                    file,
                    rel,
                    norm_name,
                    permit,
                );
            } else {
                break;
            }
        }

        if state.fatal_err.is_some() {
            depot_cancel.cancel();
            pending_file = None;
        }

        if let Some((file_idx, file, rel, norm_name)) = pending_file.take() {
            if active.len() < ctx.file_window
                && !depot_cancel.is_cancelled()
                && state.fatal_err.is_none()
            {
                tokio::select! {
                    biased;
                    _ = depot_cancel.cancelled() => {}
                    Some(joined) = active.join_next(), if !active.is_empty() => {
                        pending_file = Some((file_idx, file, rel, norm_name));
                        state.handle_joined(&ctx, &shared, joined).await;
                    }
                    res = ctx.file_sem.clone().acquire_owned() => match res {
                        Ok(permit) => {
                            state.spawn_file(
                            &ctx,
                            &shared,
                            &staging_dir,
                            &mut active,
                            file_idx,
                            file,
                            rel,
                            norm_name,
                            permit,
                        );
                        }
                        Err(_) => {
                            state.fatal_err.get_or_insert_with(|| "file semaphore closed".to_owned());
                            depot_cancel.cancel();
                        }
                    }
                }
                continue;
            }
        }

        if let Some(joined) = active.join_next().await {
            state.handle_joined(&ctx, &shared, joined).await;
        }
    }

    if ctx.control.is_cancelled() && state.fatal_err.is_none() {
        state.fatal_err = Some("cancelled".to_owned());
    }

    if let Some(err) = state.fatal_err {
        // Clear installing marker cleanly under lock, preserve staging for resume.
        let _guard = ctx.config_lock.lock().await;
        // Keep the installing marker for recovery; never erase evidence of
        // an interrupted update before the final commit.
        return ctx.fail(err).await;
    }

    // Final progress 100% + journal + DepotConfig update (pruning + DepotFinished
    // are finalized at job level across the union of all depots' files).
    let _ = ctx
        .events
        .send(shared.metrics.final_progress_event(
            ctx.spec.depot_id,
            ctx.fetcher.wire_bytes(),
            ctx.control.speed_limit(),
            ctx.control.limit(),
        ))
        .await;
    let cfg_err: Option<std::io::Error> = {
        let _guard = ctx.config_lock.lock().await;
        if let Err(e) = crate::depot_config::write_atomic(
            &ctx.root
                .manifests()
                .join(format!("{}_{}.manifest", depot_id.0, manifest_id.0)),
            &manifest_bytes,
        ) {
            return ctx.fail(format!("persist installed manifest: {e}")).await;
        }
        // ASSella/DepotDownloaderMod compat artifacts: flat
        // `.DepotDownloader/{depot}_{gid}.manifest` + 20-byte raw SHA-1
        // `.manifest.sha` sidecar, read by ASSella's update-check,
        // verify flow, and delta seeding. Best-effort: ASSella's seeder
        // can still reconstruct these from depotcache if this fails.
        {
            use sha1::{Digest, Sha1};
            let cfg_dir = ctx.root.config();
            {
                let flat = cfg_dir.join(format!("{}_{}.manifest", depot_id.0, manifest_id.0));
                if crate::depot_config::write_atomic(&flat, &manifest_bytes).is_ok() {
                    let digest = Sha1::digest(&manifest_bytes);
                    let mut sha_path = flat.into_os_string();
                    sha_path.push(".sha");
                    let _ = crate::depot_config::write_atomic(Path::new(&sha_path), &digest);
                }
            }
        }
        let mut cfg = match DepotConfig::load_in(ctx.root.config()) {
            Ok(cfg) => cfg,
            Err(e) => return ctx.fail(format!("read depot config: {e}")).await,
        };
        cfg.set_installed(depot_id, manifest_id, &key);
        cfg.save_in(ctx.root.config()).err()
    };
    if let Some(e) = cfg_err {
        return ctx.fail(format!("persist depot config: {e}")).await;
    }

    DepotRunResult {
        report: DepotReport {
            depot_id: ctx.spec.depot_id,
            manifest_id: ctx.spec.manifest_id,
            ok: true,
            message: String::new(),
            files_completed: state.files_completed,
            files_skipped: state.files_skipped,
            files_removed: 0,
            bytes_downloaded: state.bytes_downloaded,
        },
        records: state.depot_records,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn order_manifest_files_dirs_first_largest_first_stable() {
        let small = ManifestFile::new("small.bin".into(), 10);
        let big = ManifestFile::new("big.bin".into(), 10_000);
        let mut dir_a = ManifestFile::new("dir_a".into(), 0);
        dir_a.flags = DepotFileFlags::DIRECTORY;
        let mid = ManifestFile::new("mid.bin".into(), 500);
        let mut link = ManifestFile::new("link.bin".into(), 500);
        link.flags = DepotFileFlags::SYMLINK;
        let mut dir_b = ManifestFile::new("dir_b".into(), 0);
        dir_b.flags = DepotFileFlags::DIRECTORY;
        let files = vec![
            small.clone(),
            big.clone(),
            dir_a.clone(),
            mid.clone(),
            link.clone(),
            dir_b.clone(),
            small.clone(),
        ];
        // small & dup-small share size 10 (indices 0 and 6, stable);
        // mid/link tie at 500 (indices 3,4, stable).
        let ordered = order_manifest_files(&files);
        let indices: Vec<usize> = ordered.iter().map(|(i, _)| *i).collect();
        assert_eq!(indices, vec![2, 5, 1, 3, 4, 0, 6]);
        // Every original index preserved exactly once.
        let mut sorted = indices.clone();
        sorted.sort_unstable();
        assert_eq!(sorted, vec![0, 1, 2, 3, 4, 5, 6]);
    }

    #[test]
    fn progress_slot_throttles_to_interval() {
        let last = AtomicU64::new(0);
        assert!(try_claim_progress_slot(&last, 1_000));
        assert!(!try_claim_progress_slot(&last, 1_000));
        assert!(!try_claim_progress_slot(
            &last,
            1_000 + PROGRESS_INTERVAL_MS - 1
        ));
        assert!(try_claim_progress_slot(&last, 1_000 + PROGRESS_INTERVAL_MS));
        // Clock going backwards never re-opens the slot spuriously.
        assert!(!try_claim_progress_slot(&last, 500));
    }
}
