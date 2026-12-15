use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Instant;

use tokio::sync::{mpsc, Mutex, OwnedSemaphorePermit, Semaphore};
use tokio::task::JoinSet;

use crate::depot_config::DepotConfig;
use crate::fetcher::Control;
use crate::filter::FileFilter;
use crate::install_root::InstallRoot;
use crate::journal::{file_stat_hints, incomplete_completed_files, JournalWriter, Record};
use crate::manifest::{DepotManifest, ManifestFile};
use crate::planner::{build_cas, load_previous_manifest, sanitize_rel_path};
use crate::types::{DepotFileFlags, DepotId, DepotKey, ManifestId};

use super::chunk_cache::ChunkDedupCache;
use super::file_worker::{process_one_file, FileOutcome, FileScope, FileTask};
use super::routing::LazyFetcher;
use super::types::{DepotReport, DepotSpec, OmegaEvent};
use super::FILE_WINDOW;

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
    pub(super) file_sem: Arc<Semaphore>,
    pub(super) prior_records: Arc<Vec<Record>>,
    pub(super) filelist_lines: Option<Vec<String>>,
    pub(super) path_owners: Arc<HashMap<PathBuf, u32>>,
    pub(super) job_verified_bytes: Arc<AtomicU64>,
    pub(super) available_space_override: Option<u64>,
    pub(super) verify: bool,
    pub(super) non_atomic: bool,
}

pub(super) struct DepotRunResult {
    pub(super) report: DepotReport,
    pub(super) records: Vec<Record>,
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
    let cas = Arc::new(old_manifest.as_ref().map(build_cas).unwrap_or_default());

    let journal_skip_files: Arc<HashSet<String>> = if ctx.verify {
        Arc::new(HashSet::new())
    } else {
        Arc::new(incomplete_completed_files(
            &ctx.prior_records,
            ctx.spec.depot_id,
            ctx.spec.manifest_id,
        ))
    };
    let stat_hints: Arc<HashMap<String, (u64, u128)>> = if ctx.verify {
        Arc::new(HashMap::new())
    } else {
        Arc::new(file_stat_hints(
            &ctx.prior_records,
            ctx.spec.depot_id,
            ctx.spec.manifest_id,
        ))
    };
    let mut depot_records: Vec<Record> = vec![Record::depot_started(
        ctx.spec.depot_id,
        ctx.spec.manifest_id,
    )];

    let staging_dir = match ctx.root.staging(ctx.spec.depot_id) {
        Ok(dir) => dir,
        Err(e) => return ctx.fail(format!("create staging dir: {e}")).await,
    };

    let completed_bytes = Arc::new(AtomicU64::new(0));
    // Shared throttle slot for mid-file Progress events from chunk tasks.
    let progress_last_ms = Arc::new(AtomicU64::new(0));
    // Phase counters for speed/ETA honesty: whole-file hash verify work,
    // local reuse satisfaction, and planned fetch wire bytes.
    let verified_bytes = Arc::new(AtomicU64::new(0));
    let reused_bytes_total = Arc::new(AtomicU64::new(0));
    let planned_wire_bytes = Arc::new(AtomicU64::new(0));
    let completed_wire_bytes = Arc::new(AtomicU64::new(0));
    let planned_files = Arc::new(AtomicU64::new(0));
    let mut files_completed = 0u64;
    let mut files_skipped = 0u64;
    let mut bytes_downloaded = 0u64;
    let mut last_progress = Instant::now();
    let mut last_pct: i64 = -1;

    // Dropping a job/depot aborts its file tasks instead of detaching writers.
    let mut active = JoinSet::new();
    let mut file_iter = manifest.files.iter().enumerate().peekable();
    let mut fatal_err: Option<String> = None;

    let key = Arc::new(key);
    let staging_dir = Arc::new(staging_dir);
    let depot_cancel = ctx.control.cancel_token().child_token();
    let mut pending_file: Option<(usize, &ManifestFile, PathBuf, String)> = None;

    macro_rules! spawn_with_permit {
        ($file_idx:expr, $file:expr, $rel:expr, $norm_name:expr, $permit:expr) => {{
            let _permit: OwnedSemaphorePermit = $permit;
            match ctx.root.content(&$rel, true) {
                Ok(content_path) => {
                    let dest_path = content_path.path().to_path_buf();
                    let scope = Arc::new(FileScope {
                        _root: ctx.root.clone(),
                        content: content_path,
                        staging: staging_dir.clone(),
                        _file_permit: _permit,
                    });
                    let task = FileTask {
                        depot_id: ctx.spec.depot_id,
                        file_idx: $file_idx,
                        file: $file.clone(),
                        norm_name: $norm_name,
                        rel_path: $rel,
                        scope,
                        dest_path,
                        output_dir: ctx.output_dir.clone(),
                        key: key.clone(),
                        cas: cas.clone(),
                        fetcher: ctx.fetcher.clone(),
                        depot_cancel: depot_cancel.clone(),
                        dedup: ctx.dedup.clone(),
                        cpu_sem: ctx.cpu_sem.clone(),
                        max_open_reuse_sources: ctx.max_open_reuse_sources,
                        events: ctx.events.clone(),
                        completed_bytes: completed_bytes.clone(),
                        progress_last_ms: progress_last_ms.clone(),
                        verified_bytes: verified_bytes.clone(),
                        job_verified_bytes: ctx.job_verified_bytes.clone(),
                        reused_bytes_total: reused_bytes_total.clone(),
                        planned_wire_bytes: planned_wire_bytes.clone(),
                        completed_wire_bytes: completed_wire_bytes.clone(),
                        planned_files: planned_files.clone(),
                        total_bytes,
                        journal_skip_files: journal_skip_files.clone(),
                        stat_hints: stat_hints.clone(),
                        verify: ctx.verify,
                        non_atomic: ctx.non_atomic,
                        available_space_override: ctx.available_space_override,
                    };
                    active.spawn(async move { process_one_file(task).await });
                }
                Err(e) => {
                    drop(_permit);
                    fatal_err = Some(format!("resolve {}: {e}", $rel.display()));
                    depot_cancel.cancel();
                }
            }
        }};
    }

    macro_rules! handle_joined_file {
        ($joined:expr) => {{
            match $joined {
                Ok(Ok(FileOutcome::Completed {
                    name,
                    bytes,
                    mtime_ns,
                })) => {
                    files_completed += 1;
                    bytes_downloaded += bytes;
                    let rec = Record::file_completed(
                        ctx.spec.depot_id,
                        ctx.spec.manifest_id,
                        &name,
                        bytes,
                        mtime_ns,
                    );
                    let written = ctx.journal.lock().await.write_record(&rec);
                    if let Err(e) = written {
                        fatal_err = Some(format!("persist file completion: {e}"));
                        depot_cancel.cancel();
                    }
                    depot_records.push(rec);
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
                    files_skipped += 1;
                    bytes_downloaded += bytes;
                    depot_records.push(Record::file_completed(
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
                    if fatal_err.is_none() {
                        fatal_err = Some(e);
                        depot_cancel.cancel();
                    }
                }
                Err(e) => {
                    if fatal_err.is_none() {
                        fatal_err = Some(format!("file task panicked: {e}"));
                        depot_cancel.cancel();
                    }
                }
            }

            let done = completed_bytes.load(Ordering::Relaxed);
            let pct = if total_bytes > 0 {
                ((done as f64 / total_bytes as f64) * 100.0) as i64
            } else {
                100
            };
            if pct != last_pct || last_progress.elapsed().as_millis() >= 250 {
                last_pct = pct;
                last_progress = Instant::now();
                let _ = ctx
                    .events
                    .send(OmegaEvent::Progress {
                        depot_id: ctx.spec.depot_id,
                        completed_bytes: done,
                        total_bytes,
                        wire_bytes_total: ctx.fetcher.wire_bytes(),
                        verified_bytes: verified_bytes.load(Ordering::Relaxed),
                        reused_bytes: reused_bytes_total.load(Ordering::Relaxed),
                        planned_wire_bytes: planned_wire_bytes.load(Ordering::Relaxed),
                        completed_wire_bytes: completed_wire_bytes.load(Ordering::Relaxed),
                        planned_files: planned_files.load(Ordering::Relaxed),
                        speed_limit_bps: ctx.control.speed_limit(),
                        current_concurrency: ctx.control.limit(),
                    })
                    .await;
            }
        }};
    }

    while (pending_file.is_some()
        || (file_iter.peek().is_some() && fatal_err.is_none() && !depot_cancel.is_cancelled()))
        || !active.is_empty()
    {
        if fatal_err.is_some() || depot_cancel.is_cancelled() {
            pending_file = None;
        }
        while active.len() < FILE_WINDOW && fatal_err.is_none() && !depot_cancel.is_cancelled() {
            if pending_file.is_none() {
                let Some((file_idx, file)) = file_iter.next() else {
                    break;
                };
                let norm_name = file.normalized_path();
                if !filter.matches(&file.filename) {
                    files_skipped += 1;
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
                        fatal_err = Some(e.to_string());
                        break;
                    }
                };
                if ctx.path_owners.get(&rel) != Some(&ctx.spec.depot_id) {
                    files_skipped += 1;
                    continue;
                }
                let flags = DepotFileFlags::from_bits_retain(file.flags);
                if flags.is_directory() {
                    if let Err(e) = ctx.root.content_directory(&rel, true) {
                        fatal_err = Some(format!("mkdir {}: {e}", rel.display()));
                        break;
                    }
                    planned_files.fetch_add(1, Ordering::Relaxed);
                    continue;
                }
                pending_file = Some((file_idx, file, rel, norm_name));
            }

            if let Ok(permit) = ctx.file_sem.clone().try_acquire_owned() {
                let (file_idx, file, rel, norm_name) = pending_file.take().expect("just populated");
                spawn_with_permit!(file_idx, file, rel, norm_name, permit);
            } else {
                break;
            }
        }

        if fatal_err.is_some() {
            depot_cancel.cancel();
            pending_file = None;
        }

        if let Some((file_idx, file, rel, norm_name)) = pending_file.take() {
            if active.len() < FILE_WINDOW && !depot_cancel.is_cancelled() && fatal_err.is_none() {
                tokio::select! {
                    biased;
                    _ = depot_cancel.cancelled() => {}
                    Some(joined) = active.join_next(), if !active.is_empty() => {
                        pending_file = Some((file_idx, file, rel, norm_name));
                        handle_joined_file!(joined);
                    }
                    res = ctx.file_sem.clone().acquire_owned() => match res {
                        Ok(permit) => {
                            spawn_with_permit!(file_idx, file, rel, norm_name, permit);
                        }
                        Err(_) => {
                            fatal_err.get_or_insert_with(|| "file semaphore closed".to_owned());
                            depot_cancel.cancel();
                        }
                    }
                }
                continue;
            }
        }

        if let Some(joined) = active.join_next().await {
            handle_joined_file!(joined);
        }
    }

    if ctx.control.is_cancelled() && fatal_err.is_none() {
        fatal_err = Some("cancelled".to_owned());
    }

    if let Some(err) = fatal_err {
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
        .send(OmegaEvent::Progress {
            depot_id: ctx.spec.depot_id,
            completed_bytes: total_bytes,
            total_bytes,
            wire_bytes_total: ctx.fetcher.wire_bytes(),
            verified_bytes: verified_bytes.load(Ordering::Relaxed),
            reused_bytes: reused_bytes_total.load(Ordering::Relaxed),
            planned_wire_bytes: planned_wire_bytes.load(Ordering::Relaxed),
            completed_wire_bytes: completed_wire_bytes.load(Ordering::Relaxed),
            planned_files: total_files,
            speed_limit_bps: ctx.control.speed_limit(),
            current_concurrency: ctx.control.limit(),
        })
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
            files_completed,
            files_skipped,
            files_removed: 0,
            bytes_downloaded,
        },
        records: depot_records,
    }
}
