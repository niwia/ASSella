use std::fs::OpenOptions;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;
use std::sync::Arc;

use futures_util::stream::{FuturesUnordered, StreamExt};
use tokio::sync::OwnedSemaphorePermit;

use crate::install_root::{ContentPath, Directory, InstallRoot};
use crate::manifest::ManifestFile;
use crate::planner::{
    chunk_offsets, copy_coalesced_runs_in, create_symlink_scoped, file_mtime_ns, load_chunk_idx,
    metadata_mtime_ns, plan_file_reuse_in, probe_file_sha1_cancellable, reconcile_executable,
    remove_stale_symlink, sync_and_rename, verify_file_sha1_counted_cancellable,
    verify_open_file_sha1_cancellable, ChunkSource, ReuseRequest, SymlinkOutcome,
};
use crate::types::DepotFileFlags;

use super::chunk_cache::acquire_cpu_permit;
use super::depot::DepotShared;
use super::types::OmegaEvent;

const CHUNK_WINDOW: usize = 48;
/// Minimum file size for per-file Phase events (hashing/planning). Small
/// files hash/plan in milliseconds; only large files can leave the UI/driver
/// silent long enough to need a phase heartbeat.
const PHASE_EVENT_MIN_BYTES: u64 = 32 * 1024 * 1024;
/// Hash-probe outcome: (skipped mtime if the installed file is already
/// valid, exact bytes hashed, per-chunk positional matches for the planner
/// when the probe ran but the file differs).
type ProbeOutcome = std::result::Result<(Option<Option<u128>>, u64, Option<Vec<bool>>), String>;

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
    pub(super) file_idx: usize,
    pub(super) file: ManifestFile,
    pub(super) norm_name: String,
    pub(super) rel_path: PathBuf,
    pub(super) scope: Arc<FileScope>,
    pub(super) dest_path: PathBuf,
    pub(super) shared: Arc<DepotShared>,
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
    if task.shared.depot_cancel.is_cancelled() {
        return Err("cancelled".to_owned());
    }

    let flags = DepotFileFlags::from_bits_retain(task.file.flags);
    if flags.is_symlink() || task.file.link_target.is_some() {
        return handle_symlink(task).await;
    }

    if task.file.size == 0 && task.file.chunks.is_empty() {
        return handle_empty_file(task, flags).await;
    }

    let offsets = chunk_offsets(&task.file);
    let (skipped_mtime, dest_positional) = probe_existing_file(&task, flags, &offsets).await?;
    if let Some(mtime_ns) = skipped_mtime {
        task.shared
            .metrics
            .planned_files
            .fetch_add(1, Ordering::Relaxed);
        task.shared
            .metrics
            .completed_bytes
            .fetch_add(task.file.size, Ordering::Relaxed);
        return Ok(FileOutcome::Skipped {
            name: task.norm_name,
            bytes: task.file.size,
            mtime_ns,
        });
    }

    let output_path = task
        .scope
        .staging
        .path()
        .join(format!("{}.part", task.file_idx));
    let idx_path = task
        .scope
        .staging
        .path()
        .join(format!("{}.idx", task.file_idx));

    let PreparedFilePlan {
        out_file,
        idx_file,
        plan,
    } = prepare_staging_and_reuse(&task, &output_path, &idx_path, &offsets, dest_positional)
        .await?;
    fetch_and_write_chunks(&task, &offsets, &plan, &out_file, &idx_file).await?;
    drop(idx_file);
    let mtime_ns = verify_and_commit(&task, out_file, &output_path, &idx_path, flags).await?;
    Ok(FileOutcome::Completed {
        name: task.norm_name,
        bytes: task.file.size,
        mtime_ns,
    })
}

async fn handle_symlink(task: FileTask) -> std::result::Result<FileOutcome, String> {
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
    task.shared
        .metrics
        .planned_files
        .fetch_add(1, Ordering::Relaxed);
    Ok(match outcome {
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
    })
}

async fn handle_empty_file(
    task: FileTask,
    flags: DepotFileFlags,
) -> std::result::Result<FileOutcome, String> {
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
            remove_stale_symlink(&dest).map_err(|e| format!("unlink {}: {e}", dest.display()))?;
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

    task.shared
        .metrics
        .planned_files
        .fetch_add(1, Ordering::Relaxed);
    Ok(if already_empty {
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
    })
}

async fn probe_existing_file(
    task: &FileTask,
    flags: DepotFileFlags,
    offsets: &[u64],
) -> std::result::Result<(Option<Option<u128>>, Option<Vec<bool>>), String> {
    // Fast-skip via interrupted journal OR completed (size, mtime_ns) hint
    // when `!verify`, falling back to streaming whole-file SHA-1 check.
    let can_journal_skip =
        !task.shared.verify && task.shared.journal_skip_files.contains(&task.norm_name);
    let stat_hint = if !task.shared.verify {
        task.shared.stat_hints.get(&task.norm_name).copied()
    } else {
        None
    };
    let expected_size = task.file.size;
    let sha_content = task.file.sha_content;
    let dest_check = task.dest_path.clone();

    // Large files can spend tens of seconds hashing/planning on slow local
    // disks before any byte progress exists; announce the phase so drivers
    // can show liveness instead of a frozen bar.
    if expected_size >= PHASE_EVENT_MIN_BYTES {
        let _ = task
            .shared
            .events
            .send(OmegaEvent::Phase {
                depot_id: task.shared.depot_id,
                filename: task.norm_name.clone(),
                phase: "hashing".to_owned(),
            })
            .await;
    }

    // Gradual verified accounting: the probe callback records each hashed
    // buffer synchronously (atomic + throttled try_send), so Progress
    // events carrying verified_bytes advance DURING a long hash instead
    // of only landing as one lump at probe end. The post-closure
    // remainder below keeps the total identical.
    let reported = std::sync::Arc::new(std::sync::atomic::AtomicU64::new(0));
    let (skipped_mtime, initial_hashed_bytes, dest_positional) = {
        let _cpu = acquire_cpu_permit(&task.shared.cpu_sem, &task.shared.depot_cancel).await?;
        let probe_chunks = task.file.chunks.clone();
        let probe_offsets = offsets.to_vec();
        let scope = task.scope.clone();
        let depot_cancel = task.shared.depot_cancel.clone();
        let shared_cb = task.shared.clone();
        let reported_cb = reported.clone();
        let depot_id_cb = task.shared.depot_id;
        let progress_cb = move |delta: u64| {
            reported_cb.fetch_add(delta, Ordering::Relaxed);
            shared_cb.metrics.add_hashing_bytes(delta);
            shared_cb.metrics.record_verified_progress(
                depot_id_cb,
                delta,
                &shared_cb.fetcher,
                &shared_cb.events,
            );
        };
        let outcome = tokio::task::spawn_blocking(move || -> ProbeOutcome {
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
            match probe_file_sha1_cancellable(
                &dest_check,
                expected_size,
                sha_content.as_ref(),
                &probe_chunks,
                &probe_offsets,
                Some(&depot_cancel),
                Some(&progress_cb),
            ) {
                Err(()) => return Err("cancelled".to_owned()),
                Ok(Some(probe)) => {
                    if probe.whole_matches {
                        reconcile_executable(&dest_check, flags)
                            .map_err(|e| format!("chmod {}: {e}", dest_check.display()))?;
                        return Ok((Some(file_mtime_ns(&dest_check)), probe.hashed_bytes, None));
                    }
                    return Ok((None, probe.hashed_bytes, Some(probe.positional)));
                }
                Ok(None) => {}
            }
            let (matched, hashed_bytes) = match verify_file_sha1_counted_cancellable(
                &dest_check,
                expected_size,
                sha_content.as_ref(),
                Some(&depot_cancel),
                Some(&progress_cb),
            ) {
                Err(()) => return Err("cancelled".to_owned()),
                Ok(result) => result,
            };
            if matched {
                reconcile_executable(&dest_check, flags)
                    .map_err(|e| format!("chmod {}: {e}", dest_check.display()))?;
                return Ok((Some(file_mtime_ns(&dest_check)), hashed_bytes, None));
            }
            Ok((None, hashed_bytes, None))
        })
        .await
        .map_err(|e| format!("verify task panicked: {e}"));
        // Return this probe's in-flight hashing bytes on EVERY exit (Ok,
        // cancel, panic) before propagating any error, so the depot
        // counter ends at 0 and journal/stat skips (reported == 0) are
        // unaffected. The verified remainder below is Ok-path only.
        let probe_reported = reported.load(Ordering::Relaxed);
        task.shared.metrics.sub_hashing_bytes(probe_reported);
        outcome??
    };
    // Callback already recorded every hashed buffer incrementally; only
    // the unreported remainder (e.g. journal/stat skips return 0 here)
    // still lands as one lump, keeping totals identical to the old path.
    let reported_total = reported.load(Ordering::Relaxed);
    if initial_hashed_bytes > reported_total {
        task.shared
            .metrics
            .record_verified(initial_hashed_bytes - reported_total);
    }
    Ok((skipped_mtime, dest_positional))
}

struct PreparedFilePlan {
    out_file: Arc<std::fs::File>,
    idx_file: Arc<std::sync::Mutex<std::fs::File>>,
    plan: Vec<ChunkSource>,
}

async fn prepare_staging_and_reuse(
    task: &FileTask,
    output_path: &Path,
    idx_path: &Path,
    offsets: &[u64],
    dest_positional: Option<Vec<bool>>,
) -> std::result::Result<PreparedFilePlan, String> {
    let expected_size = task.file.size;
    if expected_size >= PHASE_EVENT_MIN_BYTES {
        let _ = task
            .shared
            .events
            .send(OmegaEvent::Phase {
                depot_id: task.shared.depot_id,
                filename: task.norm_name.clone(),
                phase: "planning".to_owned(),
            })
            .await;
    }

    let prepared = {
        let _cpu = acquire_cpu_permit(&task.shared.cpu_sem, &task.shared.depot_cancel).await?;
        let out_p = output_path.to_path_buf();
        let idx_p = idx_path.to_path_buf();
        let dest_p = task.dest_path.clone();
        let install_dir = task.shared.output_dir.clone();
        let cas = task.shared.cas.clone();
        let chunks = task.file.chunks.clone();
        let offsets_c = offsets.to_vec();
        let dest_pos = dest_positional;
        let avail_override = task.shared.available_space_override;
        let max_open_sources = task.shared.max_open_reuse_sources;
        let norm_name_space = task.norm_name.clone();
        let scope = task.scope.clone();
        let cancel = task.shared.depot_cancel.clone();

        tokio::task::spawn_blocking(move || -> std::result::Result<PreparedFilePlan, String> {
            let _scope = scope;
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
                load_chunk_idx(&idx_p)
            } else {
                None
            };

            let mut reuse = match plan_file_reuse_in(
                &ReuseRequest {
                    out: Some(&f),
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
                Some(&cancel),
            ) {
                Ok(reuse) => reuse,
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => {
                    return Err("cancelled".to_owned());
                }
                Err(e) => return Err(format!("plan reuse {}: {e}", out_p.display())),
            };
            match copy_coalesced_runs_in(
                &mut reuse,
                &f,
                &chunks,
                &offsets_c,
                Some(&_scope._root),
                Some(&cancel),
            ) {
                Ok(_) => {}
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => {
                    return Err("cancelled".to_owned());
                }
                Err(e) => return Err(format!("copy reuse {}: {e}", out_p.display())),
            }

            let idxf = crate::install_root::open_private(
                &idx_p,
                OpenOptions::new().create(true).append(true),
            )
            .map_err(|e| format!("open {}: {e}", idx_p.display()))?;
            let idx_handle = Arc::new(std::sync::Mutex::new(idxf));
            Ok(PreparedFilePlan {
                out_file: Arc::new(f),
                idx_file: idx_handle,
                plan: reuse.plan,
            })
        })
        .await
        .map_err(|e| format!("plan task panicked: {e}"))??
    };
    Ok(prepared)
}

async fn fetch_and_write_chunks(
    task: &FileTask,
    offsets: &[u64],
    plan: &[ChunkSource],
    out_file: &Arc<std::fs::File>,
    idx_file: &Arc<std::sync::Mutex<std::fs::File>>,
) -> std::result::Result<(), String> {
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
        task.shared
            .metrics
            .completed_bytes
            .fetch_add(reused_bytes, Ordering::Relaxed);
        task.shared
            .metrics
            .reused_bytes_total
            .fetch_add(reused_bytes, Ordering::Relaxed);
    }
    let fetch_wire_bytes: u64 = fetch_indices.iter().fold(0u64, |acc, &i| {
        let c = &task.file.chunks[i];
        acc.saturating_add(u64::from(c.compressed_size.unwrap_or(c.uncompressed_size)))
    });
    task.shared
        .metrics
        .planned_wire_bytes
        .fetch_add(fetch_wire_bytes, Ordering::Relaxed);
    task.shared
        .metrics
        .planned_files
        .fetch_add(1, Ordering::Relaxed);
    let _ = task
        .shared
        .events
        .send(OmegaEvent::FilePlan {
            depot_id: task.shared.depot_id,
            filename: task.norm_name.clone(),
            total_bytes: task.file.size,
            fetch_chunks: fetch_indices.len() as u64,
            fetch_wire_bytes,
            reused_bytes,
        })
        .await;
    // Reused/planned bytes just moved the counters; surface them now
    // (throttled) instead of waiting for a whole file to finish.
    task.shared
        .metrics
        .maybe_emit_progress(
            task.shared.depot_id,
            &task.shared.fetcher,
            &task.shared.events,
        )
        .await;

    // Fetch, dedup, decrypt, and write missing chunks through a bounded sliding
    // window (`CHUNK_WINDOW`) so even a 30+ GB file keeps flat memory.
    let mut chunk_futs = FuturesUnordered::new();
    let mut fetch_iter = fetch_indices.into_iter().peekable();
    while fetch_iter.peek().is_some() || !chunk_futs.is_empty() {
        while chunk_futs.len() < CHUNK_WINDOW && !task.shared.depot_cancel.is_cancelled() {
            let Some(i) = fetch_iter.next() else {
                break;
            };
            let c = task.file.chunks[i].clone();
            let off = offsets[i];
            let depot_id = task.shared.depot_id;
            let key = task.shared.key.clone();
            let fetcher = task.shared.fetcher.clone();
            let dedup = task.shared.dedup.clone();
            let cpu_sem = task.shared.cpu_sem.clone();
            let events = task.shared.events.clone();
            let out_file = out_file.clone();
            let idx_file = idx_file.clone();
            let shared = task.shared.clone();
            let depot_cancel = task.shared.depot_cancel.clone();
            let scope = task.scope.clone();
            let filename = &task.norm_name;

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
                    let _cpu = acquire_cpu_permit(&cpu_sem, &depot_cancel).await?;
                    tokio::task::spawn_blocking(move || -> std::io::Result<()> {
                        let _scope = scope;
                        crate::planner::pwrite_all(&out_file, plain.as_ref(), off)?;
                        if let Ok(mut f) = idx_file.lock() {
                            let _ = f.write_all(&(i as u32).to_le_bytes());
                        }
                        Ok(())
                    })
                    .await
                    .map_err(|e| format!("pwrite task panicked: {e}"))?
                    .map_err(|e| format!("write chunk: {e}"))?;
                }
                shared
                    .metrics
                    .completed_bytes
                    .fetch_add(written, Ordering::Relaxed);
                shared
                    .metrics
                    .completed_wire_bytes
                    .fetch_add(chunk_wire, Ordering::Relaxed);
                let _ = events
                    .send(OmegaEvent::ChunkCompleted {
                        depot_id,
                        filename: filename.clone(),
                        bytes: written,
                        wire_bytes_total: fetcher.wire_bytes(),
                        useful_wire_bytes: chunk_wire,
                    })
                    .await;
                // Mid-file Progress (throttled): previously drivers only
                // heard from a depot when a whole file finished, so a single
                // multi-GB file sat at 1% for minutes and then jumped to done.
                shared.metrics.maybe_emit_progress(
                    depot_id,
                    &shared.fetcher,
                    &shared.events,
                )
                .await;
                Ok::<(), String>(())
            });
        }
        if let Some(res) = chunk_futs.next().await {
            res?;
        } else if task.shared.depot_cancel.is_cancelled() {
            return Err("cancelled".to_owned());
        }
    }
    Ok(())
}

async fn verify_and_commit(
    task: &FileTask,
    out_file: Arc<std::fs::File>,
    output_path: &Path,
    idx_path: &Path,
    flags: DepotFileFlags,
) -> std::result::Result<Option<u128>, String> {
    let expected_size = task.file.size;
    let sha_content = task.file.sha_content;
    // Verify assembled file SHA-1, promote from staging, and reconcile flags.
    let _cpu = acquire_cpu_permit(&task.shared.cpu_sem, &task.shared.depot_cancel).await?;
    let out_p = output_path.to_path_buf();
    let idx_p = idx_path.to_path_buf();
    let scope = task.scope.clone();
    let dest_p = task.dest_path.clone();
    let rel_commit = task.rel_path.clone();
    let name_for_err = task.norm_name.clone();
    let shared = task.shared.clone();
    let cancel = task.shared.depot_cancel.clone();

    let mtime_ns =
        tokio::task::spawn_blocking(move || -> std::result::Result<Option<u128>, String> {
            if let Some(expected_sha) = sha_content.as_ref() {
                let ok = match verify_open_file_sha1_cancellable(
                    &out_file,
                    expected_size,
                    expected_sha,
                    Some(&cancel),
                ) {
                    Ok(ok) => ok,
                    // Cancelled mid-verify: staging .part/.idx survive for resume.
                    Err(e) if e.kind() == std::io::ErrorKind::Interrupted => {
                        return Err("cancelled".to_owned());
                    }
                    Err(e) => return Err(format!("verify {name_for_err}: {e}")),
                };
                // Probe-only hashing counter: commit verify deliberately
                // does NOT increment hashing_bytes — completed_bytes
                // already counts these written bytes.
                shared.metrics.record_verified(expected_size);
                if !ok {
                    drop(out_file);
                    let _ = std::fs::remove_file(&out_p);
                    let _ = std::fs::remove_file(&idx_p);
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
            sync_and_rename(&out_p, &dest_p).map_err(|e| format!("commit {name_for_err}: {e}"))?;
            scope
                .content
                .sync_parent()
                .map_err(|e| format!("sync parent {name_for_err}: {e}"))?;
            let _ = std::fs::remove_file(&idx_p);
            reconcile_executable(&dest_p, flags)
                .map_err(|e| format!("chmod {name_for_err}: {e}"))?;
            Ok(file_mtime_ns(&dest_p))
        })
        .await
        .map_err(|e| format!("commit task panicked: {e}"))??;
    Ok(mtime_ns)
}
