use std::collections::{HashMap, HashSet};
use std::fs::OpenOptions;
use std::io::Write;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use futures_util::stream::{FuturesUnordered, StreamExt};
use tokio::sync::{mpsc, OwnedSemaphorePermit, Semaphore};
use tokio_util::sync::CancellationToken;

use crate::install_root::{ContentPath, Directory, InstallRoot};
use crate::manifest::ManifestFile;
use crate::planner::{
    chunk_offsets, copy_coalesced_runs_in, create_symlink_scoped, file_mtime_ns, load_chunk_idx,
    metadata_mtime_ns, plan_file_reuse_in, probe_file_sha1, reconcile_executable,
    remove_stale_symlink, sync_and_rename, verify_file_sha1_counted, verify_open_file_sha1, Cas,
    ChunkSource, ReuseRequest, SymlinkOutcome,
};
use crate::types::{DepotFileFlags, DepotKey};

use super::chunk_cache::ChunkDedupCache;
use super::routing::LazyFetcher;
use super::types::OmegaEvent;

const CHUNK_WINDOW: usize = 48;
/// Minimum file size for per-file Phase events (hashing/planning). Small
/// files hash/plan in milliseconds; only large files can leave the UI/driver
/// silent long enough to need a phase heartbeat.
const PHASE_EVENT_MIN_BYTES: u64 = 32 * 1024 * 1024;
/// Throttle for mid-file Progress events emitted from the chunk path.
const PROGRESS_INTERVAL_MS: u64 = 250;
/// Hash-probe outcome: (skipped mtime if the installed file is already
/// valid, exact bytes hashed, per-chunk positional matches for the planner
/// when the probe ran but the file differs).
type ProbeOutcome = std::result::Result<(Option<Option<u128>>, u64, Option<Vec<bool>>), String>;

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

pub(super) enum FileOutcome {
    Completed {
        name: String,
        bytes: u64,
        mtime_ns: Option<u128>,
    },
    Skipped {
        name: String,
        bytes: u64,
        mtime_ns: Option<u128>,
    },
}

// Keep capabilities AND the installation lease alive inside blocking work,
// which Tokio cannot abort once started (even when its awaiting task is gone).
pub(super) struct FileScope {
    pub(super) _root: Arc<InstallRoot>,
    pub(super) content: ContentPath,
    pub(super) staging: Arc<Directory>,
    pub(super) _file_permit: OwnedSemaphorePermit,
}

pub(super) struct FileTask {
    pub(super) depot_id: u32,
    pub(super) file_idx: usize,
    pub(super) file: ManifestFile,
    pub(super) norm_name: String,
    pub(super) rel_path: PathBuf,
    pub(super) scope: Arc<FileScope>,
    pub(super) dest_path: PathBuf,
    pub(super) output_dir: PathBuf,
    pub(super) key: Arc<DepotKey>,
    pub(super) cas: Arc<Cas>,
    pub(super) fetcher: Arc<LazyFetcher>,
    pub(super) depot_cancel: CancellationToken,
    pub(super) dedup: Arc<ChunkDedupCache>,
    pub(super) cpu_sem: Arc<Semaphore>,
    pub(super) max_open_reuse_sources: usize,
    pub(super) events: mpsc::Sender<OmegaEvent>,
    pub(super) completed_bytes: Arc<AtomicU64>,
    pub(super) progress_last_ms: Arc<AtomicU64>,
    pub(super) verified_bytes: Arc<AtomicU64>,
    pub(super) job_verified_bytes: Arc<AtomicU64>,
    pub(super) reused_bytes_total: Arc<AtomicU64>,
    pub(super) planned_wire_bytes: Arc<AtomicU64>,
    pub(super) completed_wire_bytes: Arc<AtomicU64>,
    pub(super) planned_files: Arc<AtomicU64>,
    pub(super) total_bytes: u64,
    pub(super) journal_skip_files: Arc<HashSet<String>>,
    pub(super) stat_hints: Arc<HashMap<String, (u64, u128)>>,
    pub(super) verify: bool,
    pub(super) non_atomic: bool,
    pub(super) available_space_override: Option<u64>,
}

#[cfg(unix)]
fn available_space_bytes(f: &std::fs::File) -> Option<u64> {
    let st = rustix::fs::fstatvfs(f).ok()?;
    let unit = if st.f_frsize > 0 {
        st.f_frsize
    } else {
        st.f_bsize
    };
    Some(st.f_bavail.saturating_mul(unit))
}

#[cfg(not(unix))]
fn available_space_bytes(_f: &std::fs::File) -> Option<u64> {
    None
}

pub(super) async fn process_one_file(task: FileTask) -> std::result::Result<FileOutcome, String> {
    if task.depot_cancel.is_cancelled() {
        return Err("cancelled".to_owned());
    }

    let flags = DepotFileFlags::from_bits_retain(task.file.flags);
    if flags.is_symlink() || task.file.link_target.is_some() {
        let dest = task.dest_path.clone();
        let target = task.file.link_target.clone();
        let depth = task
            .rel_path
            .parent()
            .map(|p| p.components().count())
            .unwrap_or(0) as isize;
        let scope = task.scope.clone();
        let outcome = tokio::task::spawn_blocking(move || {
            let _scope = scope;
            create_symlink_scoped(&dest, target.as_deref(), depth)
        })
        .await
        .map_err(|e| format!("symlink task failed: {e}"))?
        .map_err(|e| format!("symlink {}: {e}", task.norm_name))?;
        task.planned_files.fetch_add(1, Ordering::Relaxed);
        return Ok(match outcome {
            SymlinkOutcome::Created => FileOutcome::Completed {
                name: task.norm_name,
                bytes: 0,
                mtime_ns: None,
            },
            SymlinkOutcome::Unchanged | SymlinkOutcome::Skipped => FileOutcome::Skipped {
                name: task.norm_name,
                bytes: 0,
                mtime_ns: None,
            },
        });
    }

    if task.file.size == 0 && task.file.chunks.is_empty() {
        let dest = task.dest_path.clone();
        let scope = task.scope.clone();
        let (already_empty, mtime_ns) = tokio::task::spawn_blocking(
            move || -> std::result::Result<(bool, Option<u128>), String> {
                let _scope = scope;
                if let Ok(meta) = std::fs::symlink_metadata(&dest) {
                    if meta.file_type().is_file() && meta.len() == 0 {
                        reconcile_executable(&dest, flags)
                            .map_err(|e| format!("chmod {}: {e}", dest.display()))?;
                        return Ok((true, file_mtime_ns(&dest)));
                    }
                }
                remove_stale_symlink(&dest)
                    .map_err(|e| format!("unlink {}: {e}", dest.display()))?;
                // Replace the inode, never truncate it: the old destination may
                // be hard-linked to a file outside this installation.
                crate::depot_config::write_content_atomic(&dest, &[])
                    .map_err(|e| format!("write {}: {e}", dest.display()))?;
                reconcile_executable(&dest, flags)
                    .map_err(|e| format!("chmod {}: {e}", dest.display()))?;
                Ok((false, file_mtime_ns(&dest)))
            },
        )
        .await
        .map_err(|e| format!("empty file task panicked: {e}"))??;

        task.planned_files.fetch_add(1, Ordering::Relaxed);
        return Ok(if already_empty {
            FileOutcome::Skipped {
                name: task.norm_name,
                bytes: 0,
                mtime_ns,
            }
        } else {
            FileOutcome::Completed {
                name: task.norm_name,
                bytes: 0,
                mtime_ns,
            }
        });
    }

    // Fast-skip via interrupted journal OR completed (size, mtime_ns) hint
    // when `!verify`, falling back to streaming whole-file SHA-1 check.
    let can_journal_skip = !task.verify && task.journal_skip_files.contains(&task.norm_name);
    let stat_hint = if !task.verify {
        task.stat_hints.get(&task.norm_name).copied()
    } else {
        None
    };
    let expected_size = task.file.size;
    let sha_content = task.file.sha_content;
    let dest_check = task.dest_path.clone();
    let offsets = chunk_offsets(&task.file);

    // Large files can spend tens of seconds hashing/planning on slow local
    // disks before any byte progress exists; announce the phase so drivers
    // can show liveness instead of a frozen bar.
    if expected_size >= PHASE_EVENT_MIN_BYTES {
        let _ = task
            .events
            .send(OmegaEvent::Phase {
                depot_id: task.depot_id,
                filename: task.norm_name.clone(),
                phase: "hashing".to_owned(),
            })
            .await;
    }

    let (skipped_mtime, initial_hashed_bytes, dest_positional) = {
        let _cpu = task
            .cpu_sem
            .acquire()
            .await
            .map_err(|_| "cpu pool closed".to_owned())?;
        let probe_chunks = task.file.chunks.clone();
        let probe_offsets = offsets.clone();
        let scope = task.scope.clone();
        tokio::task::spawn_blocking(move || -> ProbeOutcome {
            let _scope = scope;
            if can_journal_skip {
                if let Ok(meta) = std::fs::symlink_metadata(&dest_check) {
                    if meta.file_type().is_file() && meta.len() == expected_size {
                        reconcile_executable(&dest_check, flags)
                            .map_err(|e| format!("chmod {}: {e}", dest_check.display()))?;
                        return Ok((Some(file_mtime_ns(&dest_check)), 0, None));
                    }
                }
            }
            if let Some((hint_size, hint_mtime)) = stat_hint {
                if hint_size == expected_size {
                    if let Ok(meta) = std::fs::symlink_metadata(&dest_check) {
                        if meta.file_type().is_file()
                            && meta.len() == expected_size
                            && metadata_mtime_ns(&meta) == Some(hint_mtime)
                        {
                            reconcile_executable(&dest_check, flags)
                                .map_err(|e| format!("chmod {}: {e}", dest_check.display()))?;
                            return Ok((Some(file_mtime_ns(&dest_check)), 0, None));
                        }
                    }
                }
            }
            // Single-pass probe: one sequential read yields both the
            // whole-file verdict and per-chunk positional matches, so a
            // changed-but-reusable file is not re-read by the planner.
            if let Some(probe) = probe_file_sha1(
                &dest_check,
                expected_size,
                sha_content.as_ref(),
                &probe_chunks,
                &probe_offsets,
            ) {
                if probe.whole_matches {
                    reconcile_executable(&dest_check, flags)
                        .map_err(|e| format!("chmod {}: {e}", dest_check.display()))?;
                    return Ok((Some(file_mtime_ns(&dest_check)), probe.hashed_bytes, None));
                }
                return Ok((None, probe.hashed_bytes, Some(probe.positional)));
            }
            let (matched, hashed_bytes) =
                verify_file_sha1_counted(&dest_check, expected_size, sha_content.as_ref());
            if matched {
                reconcile_executable(&dest_check, flags)
                    .map_err(|e| format!("chmod {}: {e}", dest_check.display()))?;
                return Ok((Some(file_mtime_ns(&dest_check)), hashed_bytes, None));
            }
            Ok((None, hashed_bytes, None))
        })
        .await
        .map_err(|e| format!("verify task panicked: {e}"))??
    };
    if initial_hashed_bytes > 0 {
        task.verified_bytes
            .fetch_add(initial_hashed_bytes, Ordering::Relaxed);
        task.job_verified_bytes
            .fetch_add(initial_hashed_bytes, Ordering::Relaxed);
    }

    if let Some(mtime_ns) = skipped_mtime {
        task.planned_files.fetch_add(1, Ordering::Relaxed);
        task.completed_bytes
            .fetch_add(expected_size, Ordering::Relaxed);
        return Ok(FileOutcome::Skipped {
            name: task.norm_name,
            bytes: expected_size,
            mtime_ns,
        });
    }

    // Prepare output/staging file + reuse plan on blocking pool.
    let (output_path, idx_path) = if task.non_atomic {
        (task.dest_path.clone(), None)
    } else {
        (
            task.scope
                .staging
                .path()
                .join(format!("{}.part", task.file_idx)),
            Some(
                task.scope
                    .staging
                    .path()
                    .join(format!("{}.idx", task.file_idx)),
            ),
        )
    };

    struct PreparedFilePlan {
        out_file: Arc<std::fs::File>,
        idx_file: Option<Arc<std::sync::Mutex<std::fs::File>>>,
        plan: Vec<ChunkSource>,
    }

    if expected_size >= PHASE_EVENT_MIN_BYTES {
        let _ = task
            .events
            .send(OmegaEvent::Phase {
                depot_id: task.depot_id,
                filename: task.norm_name.clone(),
                phase: "planning".to_owned(),
            })
            .await;
    }

    let PreparedFilePlan {
        out_file,
        idx_file,
        plan,
    } = {
        let _cpu = task
            .cpu_sem
            .acquire()
            .await
            .map_err(|_| "cpu pool closed".to_owned())?;
        let out_p = output_path.clone();
        let idx_p = idx_path.clone();
        let dest_p = task.dest_path.clone();
        let install_dir = task.output_dir.clone();
        let cas = task.cas.clone();
        let chunks = task.file.chunks.clone();
        let offsets_c = offsets.clone();
        let dest_pos = dest_positional;
        let non_atomic = task.non_atomic;
        let avail_override = task.available_space_override;
        let max_open_sources = task.max_open_reuse_sources;
        let norm_name_space = task.norm_name.clone();
        let scope = task.scope.clone();

        tokio::task::spawn_blocking(move || -> std::result::Result<PreparedFilePlan, String> {
            let _scope = scope;
            if non_atomic {
                remove_stale_symlink(&out_p)
                    .map_err(|e| format!("unlink {}: {e}", out_p.display()))?;
            }
            let part_existed = out_p.exists();
            let f = crate::install_root::open_content(
                &out_p,
                OpenOptions::new()
                    .create(true)
                    .read(true)
                    .write(true)
                    .truncate(false),
            )
            .map_err(|e| format!("open {}: {e}", out_p.display()))?;
            let out_meta = f
                .metadata()
                .map_err(|e| format!("stat {}: {e}", out_p.display()))?;
            let orig_len = out_meta.len();
            if expected_size > 0 {
                #[cfg(unix)]
                let already_allocated = {
                    use std::os::unix::fs::MetadataExt;
                    out_meta.blocks().saturating_mul(512).min(expected_size)
                };
                #[cfg(not(unix))]
                let already_allocated = if part_existed {
                    orig_len.min(expected_size)
                } else {
                    0
                };
                let needed_space = expected_size.saturating_sub(already_allocated);
                if needed_space > 0 {
                    if let Some(avail) = avail_override.or_else(|| available_space_bytes(&f)) {
                        if avail < needed_space {
                            drop(f);
                            if !part_existed {
                                let _ = std::fs::remove_file(&out_p);
                            }
                            return Err(format!(
                                "insufficient disk space to stage '{norm_name_space}' ({needed_space} bytes needed, {avail} bytes free)"
                            ));
                        }
                    }
                }
            }
            f.set_len(expected_size)
                .map_err(|e| format!("set_len {}: {e}", out_p.display()))?;

            // Only use `.idx` hint when staging `.part` already existed AND `.idx` exists.
            let hint = if part_existed {
                idx_p.as_deref().and_then(load_chunk_idx)
            } else {
                None
            };

            let mut reuse = plan_file_reuse_in(
                &ReuseRequest {
                    out: &f,
                    out_len: orig_len,
                    dest_path: &dest_p,
                    output_path: &out_p,
                    install_dir: &install_dir,
                    cas: &cas,
                    chunks: &chunks,
                    offsets: &offsets_c,
                    in_place_hint: hint.as_ref(),
                    dest_positional_hint: dest_pos.as_deref(),
                    max_open_sources: Some(max_open_sources),
                },
                &_scope._root,
            );
            copy_coalesced_runs_in(&mut reuse, &f, &chunks, &offsets_c, Some(&_scope._root))
                .map_err(|e| format!("copy reuse {}: {e}", out_p.display()))?;

            let idx_handle = match idx_p {
                Some(p) => {
                    let idxf = crate::install_root::open_private(
                        &p,
                        OpenOptions::new().create(true).append(true),
                    )
                    .map_err(|e| format!("open {}: {e}", p.display()))?;
                    Some(Arc::new(std::sync::Mutex::new(idxf)))
                }
                None => None,
            };
            Ok(PreparedFilePlan {
                out_file: Arc::new(f),
                idx_file: idx_handle,
                plan: reuse.plan,
            })
        })
        .await
        .map_err(|e| format!("plan task panicked: {e}"))??
    };

    // Account for reused chunks (InPlace + CopyFrom) immediately.
    let mut reused_bytes = 0u64;
    let mut fetch_indices = Vec::new();
    for (i, c) in task.file.chunks.iter().enumerate() {
        if plan[i] == ChunkSource::Fetch {
            fetch_indices.push(i);
        } else {
            reused_bytes += u64::from(c.uncompressed_size);
        }
    }
    if reused_bytes > 0 {
        task.completed_bytes
            .fetch_add(reused_bytes, Ordering::Relaxed);
        task.reused_bytes_total
            .fetch_add(reused_bytes, Ordering::Relaxed);
    }
    let fetch_wire_bytes: u64 = fetch_indices.iter().fold(0u64, |acc, &i| {
        let c = &task.file.chunks[i];
        acc.saturating_add(u64::from(c.compressed_size.unwrap_or(c.uncompressed_size)))
    });
    task.planned_wire_bytes
        .fetch_add(fetch_wire_bytes, Ordering::Relaxed);
    let planned_files_now = task.planned_files.fetch_add(1, Ordering::Relaxed) + 1;
    let _ = task
        .events
        .send(OmegaEvent::FilePlan {
            depot_id: task.depot_id,
            filename: task.norm_name.clone(),
            fetch_chunks: fetch_indices.len() as u64,
            fetch_wire_bytes,
            reused_bytes,
        })
        .await;
    // Reused/planned bytes just moved the counters; surface them now
    // (throttled) instead of waiting for a whole file to finish.
    if try_claim_progress_slot(&task.progress_last_ms, now_ms()) {
        let _ = task
            .events
            .send(OmegaEvent::Progress {
                depot_id: task.depot_id,
                completed_bytes: task.completed_bytes.load(Ordering::Relaxed),
                total_bytes: task.total_bytes,
                wire_bytes_total: task.fetcher.wire_bytes(),
                verified_bytes: task.verified_bytes.load(Ordering::Relaxed),
                reused_bytes: task.reused_bytes_total.load(Ordering::Relaxed),
                planned_wire_bytes: task.planned_wire_bytes.load(Ordering::Relaxed),
                completed_wire_bytes: task.completed_wire_bytes.load(Ordering::Relaxed),
                planned_files: planned_files_now,
                speed_limit_bps: task.fetcher.speed_limit(),
                current_concurrency: task.fetcher.current_concurrency(),
            })
            .await;
    }

    // Fetch, dedup, decrypt, and write missing chunks through a bounded sliding
    // window (`CHUNK_WINDOW`) so even a 30+ GB file keeps flat memory.
    let mut chunk_futs = FuturesUnordered::new();
    let mut fetch_iter = fetch_indices.into_iter().peekable();
    while fetch_iter.peek().is_some() || !chunk_futs.is_empty() {
        while chunk_futs.len() < CHUNK_WINDOW && !task.depot_cancel.is_cancelled() {
            let Some(i) = fetch_iter.next() else {
                break;
            };
            let c = task.file.chunks[i].clone();
            let off = offsets[i];
            let depot_id = task.depot_id;
            let key = task.key.clone();
            let fetcher = task.fetcher.clone();
            let dedup = task.dedup.clone();
            let cpu_sem = task.cpu_sem.clone();
            let events = task.events.clone();
            let out_file = out_file.clone();
            let idx_file = idx_file.clone();
            let completed_bytes = task.completed_bytes.clone();
            let progress_last = task.progress_last_ms.clone();
            let verified_c = task.verified_bytes.clone();
            let reused_c = task.reused_bytes_total.clone();
            let planned_c = task.planned_wire_bytes.clone();
            let completed_wire_c = task.completed_wire_bytes.clone();
            let planned_files_c = task.planned_files.clone();
            let depot_cancel = task.depot_cancel.clone();
            let total_bytes = task.total_bytes;
            let scope = task.scope.clone();

            chunk_futs.push(async move {
                if depot_cancel.is_cancelled() {
                    return Err("cancelled".to_owned());
                }
                let plain = tokio::select! {
                    biased;
                    _ = depot_cancel.cancelled() => return Err("cancelled".to_owned()),
                    result = dedup.get_or_fetch(depot_id, &key, &c, &fetcher, &cpu_sem, &events) => result?,
                };
                let written = plain.len() as u64;
                let chunk_wire = u64::from(c.compressed_size.unwrap_or(c.uncompressed_size));
                {
                    let _cpu = cpu_sem
                        .acquire()
                        .await
                        .map_err(|_| "cpu pool closed".to_owned())?;
                    tokio::task::spawn_blocking(move || -> std::io::Result<()> {
                        let _scope = scope;
                        crate::planner::pwrite_all(&out_file, plain.as_ref(), off)?;
                        if let Some(ref idx_mtx) = idx_file {
                            if let Ok(mut f) = idx_mtx.lock() {
                                let _ = f.write_all(&(i as u32).to_le_bytes());
                            }
                        }
                        Ok(())
                    })
                    .await
                    .map_err(|e| format!("pwrite task panicked: {e}"))?
                    .map_err(|e| format!("write chunk: {e}"))?;
                }
                let done = completed_bytes.fetch_add(written, Ordering::Relaxed) + written;
                let done_wire =
                    completed_wire_c.fetch_add(chunk_wire, Ordering::Relaxed) + chunk_wire;
                let _ = events
                    .send(OmegaEvent::ChunkCompleted {
                        depot_id,
                        bytes: written,
                        wire_bytes_total: fetcher.wire_bytes(),
                        useful_wire_bytes: chunk_wire,
                    })
                    .await;
                // Mid-file Progress (throttled): previously drivers only
                // heard from a depot when a whole file finished, so a single
                // multi-GB file sat at 1% for minutes and then jumped to done.
                if try_claim_progress_slot(&progress_last, now_ms()) {
                    let _ = events
                        .send(OmegaEvent::Progress {
                            depot_id,
                            completed_bytes: done,
                            total_bytes,
                            wire_bytes_total: fetcher.wire_bytes(),
                            verified_bytes: verified_c.load(Ordering::Relaxed),
                            reused_bytes: reused_c.load(Ordering::Relaxed),
                            planned_wire_bytes: planned_c.load(Ordering::Relaxed),
                            completed_wire_bytes: done_wire,
                            planned_files: planned_files_c.load(Ordering::Relaxed),
                            speed_limit_bps: fetcher.speed_limit(),
                            current_concurrency: fetcher.current_concurrency(),
                        })
                        .await;
                }
                Ok::<(), String>(())
            });
        }
        if let Some(res) = chunk_futs.next().await {
            res?;
        } else if task.depot_cancel.is_cancelled() {
            return Err("cancelled".to_owned());
        }
    }
    drop(idx_file);

    // Verify assembled file SHA-1, promote from staging, and reconcile flags.
    let _cpu = task
        .cpu_sem
        .acquire()
        .await
        .map_err(|_| "cpu pool closed".to_owned())?;
    let out_p = output_path.clone();
    let idx_p = idx_path.clone();
    let scope = task.scope.clone();
    let dest_p = task.dest_path.clone();
    let rel_commit = task.rel_path.clone();
    let non_atomic = task.non_atomic;
    let name_for_err = task.norm_name.clone();
    let verified_counter = task.verified_bytes.clone();
    let job_verified_counter = task.job_verified_bytes.clone();

    let mtime_ns =
        tokio::task::spawn_blocking(move || -> std::result::Result<Option<u128>, String> {
            if let Some(expected_sha) = sha_content.as_ref() {
                let ok = verify_open_file_sha1(&out_file, expected_size, expected_sha)
                    .map_err(|e| format!("verify {name_for_err}: {e}"))?;
                verified_counter.fetch_add(expected_size, Ordering::Relaxed);
                job_verified_counter.fetch_add(expected_size, Ordering::Relaxed);
                if !ok {
                    drop(out_file);
                    let _ = std::fs::remove_file(&out_p);
                    if let Some(ref ip) = idx_p {
                        let _ = std::fs::remove_file(ip);
                    }
                    return Err(format!(
                        "assembled file '{name_for_err}' failed SHA-1 verification"
                    ));
                }
            }
            drop(out_file);
            let current = scope
                ._root
                .content(&rel_commit, false)
                .map_err(|e| format!("recheck destination {name_for_err}: {e}"))?;
            if current.identity().map_err(|e| e.to_string())?
                != scope.content.identity().map_err(|e| e.to_string())?
            {
                return Err(format!(
                    "destination directory changed while downloading {name_for_err}"
                ));
            }
            if !non_atomic {
                sync_and_rename(&out_p, &dest_p)
                    .map_err(|e| format!("commit {name_for_err}: {e}"))?;
                scope
                    .content
                    .sync_parent()
                    .map_err(|e| format!("sync parent {name_for_err}: {e}"))?;
                if let Some(ref ip) = idx_p {
                    let _ = std::fs::remove_file(ip);
                }
            }
            reconcile_executable(&dest_p, flags)
                .map_err(|e| format!("chmod {name_for_err}: {e}"))?;
            Ok(file_mtime_ns(&dest_p))
        })
        .await
        .map_err(|e| format!("commit task panicked: {e}"))??;

    Ok(FileOutcome::Completed {
        name: task.norm_name,
        bytes: expected_size,
        mtime_ns,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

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
