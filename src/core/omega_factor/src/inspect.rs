//! Read-only inspection APIs: manifest diff, install plan, and installed-tree
//! verification.
//!
//! Strictly read-only guarantee: no directory/file creation, no `.omega`
//! creation, no install-lock acquisition (existing directories are pinned), no chmod
//! (`reconcile_executable` is never called), no staging files, and no
//! deletes (`candidate_removals` reports what pruning *would* remove).

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::time::Instant;

use serde::Serialize;
#[cfg(test)]
use sha1::{Digest, Sha1};
use tokio_util::sync::CancellationToken;

use crate::depot_config::DepotConfig;
use crate::engine::DepotSpec;
use crate::filter::FileFilter;
use crate::install_plan::InstallPlan;
#[cfg(test)]
use crate::install_root::InstallRoot;
use crate::install_root::{ContentPath, ReadRoot};
use crate::manifest::{DepotManifest, ManifestFile};
use crate::planner::{
    build_cas, candidate_removals, chunk_offsets, load_previous_manifest, max_open_reuse_handles,
    metadata_mtime_ns, plan_file_reuse, plan_file_reuse_in, probe_file_sha1_cancellable,
    sanitize_rel_path, verify_file_sha1_counted_cancellable, Cas, ChunkSource, ReuseRequest,
};
use crate::types::{DepotFileFlags, DepotId, DepotKey, ManifestId};

fn load_manifest_bytes(
    bytes: &[u8],
    key: Option<&DepotKey>,
    label: &str,
) -> Result<DepotManifest, String> {
    let mut manifest = DepotManifest::parse(bytes).map_err(|e| e.to_string())?;
    manifest.validate_structure().map_err(|e| e.to_string())?;
    if manifest.filenames_encrypted {
        let key = key.ok_or_else(|| {
            format!("manifest for {label} has encrypted filenames but no depot key was provided")
        })?;
        manifest.decrypt_filenames(key).map_err(|e| e.to_string())?;
    }
    for file in &manifest.files {
        sanitize_rel_path(&file.filename).map_err(|e| e.to_string())?;
    }
    Ok(manifest)
}

fn spec_key(spec: &DepotSpec) -> Result<Option<DepotKey>, String> {
    let hex = spec.key_hex.trim();
    if hex.is_empty() {
        Ok(None)
    } else {
        crate::engine::parse_depot_key(hex)
            .map(Some)
            .map_err(|e| e.to_string())
    }
}

struct LoadedDepot {
    spec: DepotSpec,
    key: Option<DepotKey>,
    manifest: DepotManifest,
}

fn load_spec(spec: &DepotSpec) -> Result<LoadedDepot, String> {
    let key = spec_key(spec)?;
    let bytes = std::fs::read(&spec.manifest_path).map_err(|e| {
        format!(
            "cannot read manifest {} for depot {}: {e}",
            spec.manifest_path.display(),
            spec.depot_id
        )
    })?;
    let manifest = load_manifest_bytes(&bytes, key.as_ref(), &format!("depot {}", spec.depot_id))?;
    if !manifest.matches_identity(DepotId(spec.depot_id), ManifestId(spec.manifest_id)) {
        return Err(format!(
            "manifest identity mismatch for depot {} manifest {}",
            spec.depot_id, spec.manifest_id
        ));
    }
    Ok(LoadedDepot {
        spec: spec.clone(),
        key,
        manifest,
    })
}

/// Shared ownership resolution for `plan_install`/`verify_install`:
/// loads every spec manifest, then resolves installed-tree ownership
/// read-only (last requested depot wins on a new tree).
struct OwnedInputs {
    root: Option<ReadRoot>,
    depots: Vec<LoadedDepot>,
    owners: HashMap<PathBuf, u32>,
    keep_files: HashSet<PathBuf>,
    unknown_legacy: Vec<u32>,
}

fn load_ownership(
    output_dir: &Path,
    depots: &[DepotSpec],
    filter: Option<&FileFilter>,
) -> Result<OwnedInputs, String> {
    let mut loaded = Vec::new();
    for spec in depots {
        loaded.push(load_spec(spec)?);
    }
    let root = ReadRoot::open(output_dir).map_err(|e| e.to_string())?;
    match root {
        Some(root) => {
            let installed = root
                .config
                .as_ref()
                .map(|d| DepotConfig::load_in(d.path()))
                .transpose()
                .map_err(|e| e.to_string())?
                .unwrap_or_default();
            let inputs: Vec<(u32, &DepotManifest)> = loaded
                .iter()
                .map(|l| (l.spec.depot_id, &l.manifest))
                .collect();
            let filter_none = FileFilter::None;
            let effective_filter = filter.unwrap_or(&filter_none);
            let plan = InstallPlan::build_readonly(
                &root,
                &installed,
                &inputs,
                effective_filter,
                filter.is_some(),
            )
            .map_err(|e| e.to_string())?;
            Ok(OwnedInputs {
                root: Some(root),
                depots: loaded,
                owners: plan.owners,
                keep_files: plan.keep_files,
                unknown_legacy: plan.unknown_legacy,
            })
        }
        None => {
            let mut owners: HashMap<PathBuf, u32> = HashMap::new();
            for loaded_depot in &loaded {
                for file in &loaded_depot.manifest.files {
                    if let Some(f) = filter {
                        if !f.matches(&file.filename) {
                            continue;
                        }
                    }
                    let rel = sanitize_rel_path(&file.filename).map_err(|e| e.to_string())?;
                    owners.insert(rel, loaded_depot.spec.depot_id);
                }
            }
            Ok(OwnedInputs {
                root: None,
                depots: loaded,
                owners,
                keep_files: HashSet::new(),
                unknown_legacy: Vec::new(),
            })
        }
    }
}

fn resolve_dest(root: Option<&ReadRoot>, rel: &Path) -> Result<Option<ContentPath>, String> {
    let Some(root) = root else { return Ok(None) };
    match root.content(rel, false) {
        Ok(path) => Ok(Some(path)),
        Err(e)
            if matches!(
                e.kind(),
                std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
            ) =>
        {
            Ok(None)
        }
        Err(e) => Err(e.to_string()),
    }
}

fn planner_threads() -> usize {
    std::thread::available_parallelism()
        .map(|n| n.get().saturating_sub(1).max(1))
        .unwrap_or(2)
}

fn is_directory_file(file: &ManifestFile) -> bool {
    DepotFileFlags::from_bits_retain(file.flags).is_directory()
}

fn is_link_file(file: &ManifestFile) -> bool {
    DepotFileFlags::from_bits_retain(file.flags).is_symlink() || file.link_target.is_some()
}

// ---------------------------------------------------------------------------
// diff_manifests
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize)]
pub struct DiffReport {
    pub old_depot_id: Option<u32>,
    pub old_manifest_id: Option<u64>,
    pub new_depot_id: Option<u32>,
    pub new_manifest_id: Option<u64>,
    pub added_files: Vec<String>,
    pub removed_files: Vec<String>,
    pub modified_files: Vec<String>,
    pub unchanged_files: Vec<String>,
    pub total_new_bytes: u64,
    pub reused_bytes: u64,
    pub download_uncompressed_bytes: u64,
    pub download_compressed_bytes: u64,
    pub files_added: u64,
    pub files_removed: u64,
    pub files_modified: u64,
}

fn same_file_identity(a: &ManifestFile, b: &ManifestFile) -> bool {
    a.size == b.size
        && a.sha_content == b.sha_content
        && a.flags == b.flags
        && a.link_target == b.link_target
        && a.chunks
            .iter()
            .map(|c| c.id.0)
            .eq(b.chunks.iter().map(|c| c.id.0))
}

/// Diff two manifest payloads (ZIP-wrapped or raw) by normalized path.
///
/// Reuse accounting rule (consistent for compressed and uncompressed):
/// new-manifest chunk ids are counted **once per unique id** across the
/// whole new manifest — a chunk shared by two new files is downloaded (or
/// reused) only once. Zero-id chunks have no identity, so they are always
/// counted per occurrence as downloads. `download_uncompressed_bytes` uses
/// this same unique-id accounting (not `total_new_bytes - reused_bytes`,
/// which would count shared chunks per occurrence).
pub fn diff_manifests(
    old_bytes: &[u8],
    old_key: Option<&DepotKey>,
    new_bytes: &[u8],
    new_key: Option<&DepotKey>,
    filter: Option<&FileFilter>,
) -> Result<DiffReport, String> {
    let old = load_manifest_bytes(old_bytes, old_key, "old manifest")?;
    let new = load_manifest_bytes(new_bytes, new_key, "new manifest")?;

    let included = |file: &ManifestFile| filter.is_none_or(|f| f.matches(&file.filename));
    let old_map: HashMap<String, &ManifestFile> = old
        .files
        .iter()
        .filter(|f| included(f))
        .map(|f| (f.normalized_path(), f))
        .collect();
    let new_map: HashMap<String, &ManifestFile> = new
        .files
        .iter()
        .filter(|f| included(f))
        .map(|f| (f.normalized_path(), f))
        .collect();

    let mut added_files: Vec<String> = Vec::new();
    let mut removed_files: Vec<String> = Vec::new();
    let mut modified_files: Vec<String> = Vec::new();
    let mut unchanged_files: Vec<String> = Vec::new();
    for (path, new_file) in &new_map {
        match old_map.get(path) {
            None => added_files.push(path.clone()),
            Some(old_file) => {
                if same_file_identity(old_file, new_file) {
                    unchanged_files.push(path.clone());
                } else {
                    modified_files.push(path.clone());
                }
            }
        }
    }
    for path in old_map.keys() {
        if !new_map.contains_key(path) {
            removed_files.push(path.clone());
        }
    }
    added_files.sort();
    removed_files.sort();
    modified_files.sort();
    unchanged_files.sort();

    let total_new_bytes: u64 = new_map
        .values()
        .map(|f| f.size)
        .fold(0u64, |acc, s| acc.saturating_add(s));

    let old_cas = build_cas(&old);
    let unidentified = [0u8; 20];
    let mut seen_chunks: HashSet<[u8; 20]> = HashSet::new();
    let mut reused_bytes: u64 = 0;
    let mut download_uncompressed_bytes: u64 = 0;
    let mut download_compressed_bytes: u64 = 0;
    for file in new_map.values() {
        for chunk in &file.chunks {
            let uncomp = u64::from(chunk.uncompressed_size);
            let comp = u64::from(chunk.compressed_size.unwrap_or(chunk.uncompressed_size));
            if chunk.id.0 == unidentified {
                download_uncompressed_bytes = download_uncompressed_bytes.saturating_add(uncomp);
                download_compressed_bytes = download_compressed_bytes.saturating_add(comp);
                continue;
            }
            if !seen_chunks.insert(chunk.id.0) {
                continue;
            }
            if old_cas.contains_key(&chunk.id.0) {
                reused_bytes = reused_bytes.saturating_add(uncomp);
            } else {
                download_uncompressed_bytes = download_uncompressed_bytes.saturating_add(uncomp);
                download_compressed_bytes = download_compressed_bytes.saturating_add(comp);
            }
        }
    }

    Ok(DiffReport {
        old_depot_id: old.depot_id.map(|d| d.0),
        old_manifest_id: old.manifest_id.map(|m| m.0),
        new_depot_id: new.depot_id.map(|d| d.0),
        new_manifest_id: new.manifest_id.map(|m| m.0),
        files_added: added_files.len() as u64,
        files_removed: removed_files.len() as u64,
        files_modified: modified_files.len() as u64,
        added_files,
        removed_files,
        modified_files,
        unchanged_files,
        total_new_bytes,
        reused_bytes,
        download_uncompressed_bytes,
        download_compressed_bytes,
    })
}

// ---------------------------------------------------------------------------
// plan_install
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize)]
pub struct PlanDepotReport {
    pub depot_id: u32,
    pub manifest_id: u64,
    pub total_files: u64,
    pub total_bytes: u64,
    pub skipped_bytes: u64,
    pub reused_bytes: u64,
    pub fetch_chunks: u64,
    pub fetch_wire_bytes: u64,
}

#[derive(Debug, Clone, Serialize)]
pub struct PlanReport {
    pub depots: Vec<PlanDepotReport>,
    pub total_files: u64,
    pub total_bytes: u64,
    pub skipped_bytes: u64,
    pub reused_bytes: u64,
    pub fetch_chunks: u64,
    pub fetch_wire_bytes: u64,
    /// Upper bound on staging footprint: sum of planned Fetch chunks'
    /// uncompressed bytes across all owned files (as if every staged file
    /// were held simultaneously at full size).
    pub staging_peak_bytes: u64,
    pub would_remove: Vec<String>,
    pub pruning_deferred: bool,
    pub unknown_legacy: Vec<u32>,
}

/// Read-only install plan: what a download job *would* fetch/skip/reuse and
/// remove, without creating, writing, hashing-forcing (beyond probes), or
/// deleting anything. Never calls `reconcile_executable` (no chmod).
pub async fn plan_install(
    output_dir: &Path,
    depots: &[DepotSpec],
    filter: Option<&FileFilter>,
    verify: bool,
    cancel: CancellationToken,
) -> Result<PlanReport, String> {
    let ownership = load_ownership(output_dir, depots, filter)?;
    let defer_pruning = filter.is_some() || !ownership.unknown_legacy.is_empty();
    let max_open = max_open_reuse_handles(planner_threads());

    // Journal hints only when not verifying (mirrors engine/depot.rs);
    // metadata reads only — no reconcile/chmod on hint hits.
    let journal_records: Vec<crate::journal::Record> = if !verify {
        match ownership.root.as_ref().and_then(|r| r.omega.as_ref()) {
            Some(omega) => crate::journal::replay(&omega.path().join("journal.log"))
                .map(|(records, _)| records)
                .unwrap_or_default(),
            None => Vec::new(),
        }
    } else {
        Vec::new()
    };

    let mut depot_reports = Vec::new();
    let mut old_manifests_for_prune: Vec<(u32, DepotManifest)> = Vec::new();
    let mut staging_peak_bytes: u64 = 0;

    for loaded in &ownership.depots {
        let spec = &loaded.spec;
        let mut report = PlanDepotReport {
            depot_id: spec.depot_id,
            manifest_id: spec.manifest_id,
            total_files: 0,
            total_bytes: 0,
            skipped_bytes: 0,
            reused_bytes: 0,
            fetch_chunks: 0,
            fetch_wire_bytes: 0,
        };

        let previous = match (
            ownership.root.as_ref().and_then(|r| r.config.as_ref()),
            &loaded.key,
        ) {
            (Some(config), Some(key)) => load_previous_manifest(
                config.path(),
                ownership
                    .root
                    .as_ref()
                    .and_then(|r| r.manifests.as_ref())
                    .unwrap_or(config)
                    .path(),
                DepotId(spec.depot_id),
                ManifestId(spec.manifest_id),
                key,
            ),
            _ => None,
        };
        if let Some(prev) = &previous {
            old_manifests_for_prune.push((spec.depot_id, prev.clone()));
        }
        let cas: Cas = previous.as_ref().map(build_cas).unwrap_or_default();

        let journal_skip: HashSet<String> = if verify {
            HashSet::new()
        } else {
            crate::journal::incomplete_completed_files(
                &journal_records,
                spec.depot_id,
                spec.manifest_id,
            )
        };
        let stat_hints = if verify {
            HashMap::new()
        } else {
            crate::journal::file_stat_hints(&journal_records, spec.depot_id, spec.manifest_id)
        };

        for file in &loaded.manifest.files {
            if cancel.is_cancelled() {
                return Err("cancelled".to_owned());
            }
            let Ok(rel) = sanitize_rel_path(&file.filename) else {
                continue;
            };
            if ownership.owners.get(&rel) != Some(&spec.depot_id) {
                continue;
            }
            if let Some(f) = filter {
                if !f.matches(&file.filename) {
                    continue;
                }
            }
            report.total_files += 1;
            report.total_bytes = report.total_bytes.saturating_add(file.size);

            if is_directory_file(file) {
                // Local mkdir at install time; no wire bytes.
                continue;
            }
            if is_link_file(file) {
                report.skipped_bytes = report.skipped_bytes.saturating_add(file.size);
                continue;
            }
            if file.size == 0 && file.chunks.is_empty() {
                continue;
            }

            let pinned = resolve_dest(ownership.root.as_ref(), &rel)?;
            // A missing parent has no destination to open; CAS reuse is still possible.
            let dest = pinned
                .as_ref()
                .map(ContentPath::path)
                .unwrap_or(Path::new(""));
            let norm = file.normalized_path();
            let offsets = chunk_offsets(file);

            // Whole-file skip: journal/stat hints (metadata only, no chmod),
            // then single-pass probe, then counted-hash fallback — mirroring
            // file_worker::probe_existing_file minus reconcile_executable.
            let mut whole_skipped = false;
            let mut positional: Option<Vec<bool>> = None;
            if !verify {
                if journal_skip.contains(&norm) {
                    if let Ok(meta) = std::fs::symlink_metadata(dest) {
                        if meta.file_type().is_file() && meta.len() == file.size {
                            whole_skipped = true;
                        }
                    }
                }
                if !whole_skipped {
                    if let Some((hint_size, hint_mtime)) = stat_hints.get(&norm) {
                        if *hint_size == file.size {
                            if let Ok(meta) = std::fs::symlink_metadata(dest) {
                                if meta.file_type().is_file()
                                    && meta.len() == file.size
                                    && metadata_mtime_ns(&meta) == Some(*hint_mtime)
                                {
                                    whole_skipped = true;
                                }
                            }
                        }
                    }
                }
            }
            if !whole_skipped {
                match probe_file_sha1_cancellable(
                    dest,
                    file.size,
                    file.sha_content.as_ref(),
                    &file.chunks,
                    &offsets,
                    Some(&cancel),
                    None,
                ) {
                    Err(()) => return Err("cancelled".to_owned()),
                    Ok(Some(probe)) if probe.whole_matches => whole_skipped = true,
                    Ok(Some(probe)) => positional = Some(probe.positional),
                    Ok(None) => {
                        match verify_file_sha1_counted_cancellable(
                            dest,
                            file.size,
                            file.sha_content.as_ref(),
                            Some(&cancel),
                            None,
                        ) {
                            Err(()) => return Err("cancelled".to_owned()),
                            Ok((matched, _)) => {
                                if matched {
                                    whole_skipped = true;
                                }
                            }
                        }
                    }
                }
            }
            if whole_skipped {
                // Mirrors engine: completed/skipped bytes only on whole-file
                // skip; positional-only reuse is counted in reused_bytes.
                report.skipped_bytes = report.skipped_bytes.saturating_add(file.size);
                continue;
            }

            let req = ReuseRequest {
                out: None,
                out_len: 0,
                dest_path: dest,
                output_path: Path::new(""),
                install_dir: output_dir,
                cas: &cas,
                chunks: &file.chunks,
                offsets: &offsets,
                in_place_hint: None,
                dest_positional_hint: positional.as_deref(),
                max_open_sources: Some(max_open),
            };
            // A nonexistent installation has no CAS or destination to read.
            let reuse = match &ownership.root {
                Some(root) => match plan_file_reuse_in(&req, root, Some(&cancel)) {
                    Ok(reuse) => reuse,
                    Err(e) if e.kind() == std::io::ErrorKind::Interrupted => {
                        return Err("cancelled".to_owned());
                    }
                    Err(e) => return Err(e.to_string()),
                },
                None => plan_file_reuse(&req),
            };
            for (idx, source) in reuse.plan.iter().enumerate() {
                let chunk = &file.chunks[idx];
                match source {
                    ChunkSource::Fetch => {
                        report.fetch_chunks += 1;
                        report.fetch_wire_bytes = report.fetch_wire_bytes.saturating_add(
                            u64::from(chunk.compressed_size.unwrap_or(chunk.uncompressed_size)),
                        );
                        staging_peak_bytes =
                            staging_peak_bytes.saturating_add(u64::from(chunk.uncompressed_size));
                    }
                    _ => {
                        report.reused_bytes = report
                            .reused_bytes
                            .saturating_add(u64::from(chunk.uncompressed_size));
                    }
                }
            }
        }

        depot_reports.push(report);
    }

    let would_remove: Vec<String> = if defer_pruning {
        Vec::new()
    } else {
        match &ownership.root {
            Some(root) => {
                let mut rels: Vec<String> =
                    candidate_removals(root, &old_manifests_for_prune, &ownership.keep_files)
                        .map_err(|e| e.to_string())?
                        .into_iter()
                        .map(|(_, rel)| rel.to_string_lossy().replace('\\', "/"))
                        .collect();
                rels.sort();
                rels.dedup();
                rels
            }
            None => Vec::new(),
        }
    };

    let total_files = depot_reports.iter().map(|d| d.total_files).sum();
    let total_bytes = depot_reports.iter().map(|d| d.total_bytes).sum();
    let skipped_bytes = depot_reports.iter().map(|d| d.skipped_bytes).sum();
    let reused_bytes = depot_reports.iter().map(|d| d.reused_bytes).sum();
    let fetch_chunks = depot_reports.iter().map(|d| d.fetch_chunks).sum();
    let fetch_wire_bytes = depot_reports.iter().map(|d| d.fetch_wire_bytes).sum();

    Ok(PlanReport {
        depots: depot_reports,
        total_files,
        total_bytes,
        skipped_bytes,
        reused_bytes,
        fetch_chunks,
        fetch_wire_bytes,
        staging_peak_bytes,
        would_remove,
        pruning_deferred: defer_pruning,
        unknown_legacy: ownership.unknown_legacy,
    })
}

// ---------------------------------------------------------------------------
// verify_install
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize)]
pub struct VerifyReport {
    pub intact: bool,
    pub total_files: u64,
    pub ok_files: u64,
    pub missing_files: u64,
    pub size_mismatch_files: u64,
    pub corrupt_files: u64,
    pub symlink_mismatch_files: u64,
    pub verified_bytes: u64,
    pub missing: Vec<String>,
    pub size_mismatch: Vec<String>,
    pub corrupt: Vec<String>,
    pub symlink_mismatch: Vec<String>,
    pub finding_depots: HashMap<String, u32>,
}

/// One throttled progress snapshot of a read-only verify.
///
/// `bytes_checked` counts the logical manifest bytes of every file examined
/// so far (missing and size-mismatched files included); `hashed_bytes` counts
/// only bytes actually read and hashed, so it never includes missing files
/// and never exceeds `bytes_checked`.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize)]
pub struct VerifyProgress {
    pub files_checked: u64,
    pub files_total: u64,
    pub bytes_checked: u64,
    pub bytes_total: u64,
    pub hashed_bytes: u64,
    pub missing: u64,
    pub corrupt: u64,
    pub elapsed_ms: u64,
}

/// Minimum spacing between non-final progress callbacks.
const VERIFY_PROGRESS_INTERVAL_MS: u128 = 250;

#[derive(Default)]
struct VerifyProgressState {
    files_checked: u64,
    bytes_checked: u64,
    hashed_bytes: u64,
    /// Last findings snapshot; refreshed at file boundaries so the hashing
    /// callbacks can report them without borrowing the report.
    missing: u64,
    corrupt: u64,
    last_emit_ms: Option<u128>,
}

/// Progress sink shared by the verify loop and the hashing callbacks.
///
/// The hashing callbacks only accept `Fn(u64)` closures, so the mutable
/// counters live behind a mutex (cheap next to hashing the same bytes).
struct VerifyProgressSink<'a> {
    cb: &'a (dyn Fn(VerifyProgress) + Send + Sync),
    started: Instant,
    files_total: u64,
    bytes_total: u64,
    state: Mutex<VerifyProgressState>,
}

impl<'a> VerifyProgressSink<'a> {
    fn new(
        cb: &'a (dyn Fn(VerifyProgress) + Send + Sync),
        files_total: u64,
        bytes_total: u64,
    ) -> Self {
        Self {
            cb,
            started: Instant::now(),
            files_total,
            bytes_total,
            state: Mutex::new(VerifyProgressState::default()),
        }
    }

    fn update(&self, report: &VerifyReport, f: impl FnOnce(&mut VerifyProgressState)) {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        f(&mut state);
        state.missing = report.missing_files;
        state.corrupt = report
            .corrupt_files
            .saturating_add(report.size_mismatch_files);
        self.maybe_emit(&mut state, false);
    }

    fn add_hashed(&self, delta: u64) {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        state.hashed_bytes = state.hashed_bytes.saturating_add(delta);
        self.maybe_emit(&mut state, false);
    }

    fn maybe_emit(&self, state: &mut VerifyProgressState, force: bool) {
        let elapsed_ms = self.started.elapsed().as_millis();
        if !force {
            if let Some(last) = state.last_emit_ms {
                if elapsed_ms.saturating_sub(last) < VERIFY_PROGRESS_INTERVAL_MS {
                    return;
                }
            }
        }
        state.last_emit_ms = Some(elapsed_ms);
        (self.cb)(VerifyProgress {
            files_checked: state.files_checked,
            files_total: self.files_total,
            bytes_checked: state.bytes_checked,
            bytes_total: self.bytes_total,
            hashed_bytes: state.hashed_bytes,
            missing: state.missing,
            corrupt: state.corrupt,
            elapsed_ms: elapsed_ms as u64,
        });
    }

    /// Emit the initial snapshot immediately.
    fn emit_initial(&self) {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        self.maybe_emit(&mut state, true);
    }

    /// Emit the final snapshot regardless of the throttle.
    fn finish(&self) {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        self.maybe_emit(&mut state, true);
    }
}

fn verify_content(
    path: &Path,
    file: &ManifestFile,
    cancel: &CancellationToken,
    progress: Option<&(dyn Fn(u64) + Send + Sync)>,
) -> Result<(bool, u64), String> {
    if file.sha_content.is_some() {
        return verify_file_sha1_counted_cancellable(
            path,
            file.size,
            file.sha_content.as_ref(),
            Some(cancel),
            progress,
        )
        .map_err(|()| "cancelled".to_owned());
    }
    if file.size == 0 {
        return Ok((true, 0));
    }
    let probe = probe_file_sha1_cancellable(
        path,
        file.size,
        None,
        &file.chunks,
        &chunk_offsets(file),
        Some(cancel),
        progress,
    )
    .map_err(|()| "cancelled".to_owned())?
    .ok_or_else(|| {
        format!(
            "cannot verify '{}': missing file or chunk digest",
            file.filename
        )
    })?;
    Ok((probe.whole_matches, probe.hashed_bytes))
}

/// Read-only verification of the installed tree against the given manifests:
/// always hashes regular files (no journal/stat shortcuts), never writes.
pub async fn verify_install(
    output_dir: &Path,
    depots: &[DepotSpec],
    filter: Option<&FileFilter>,
    cancel: CancellationToken,
) -> Result<VerifyReport, String> {
    verify_install_with_progress(output_dir, depots, filter, cancel, None).await
}

/// [`verify_install`] with an optional throttled progress callback.
///
/// The callback runs synchronously on the verify thread: it receives an
/// initial snapshot immediately, further snapshots at most every ~250 ms
/// (file boundaries and the hashing read loop), and a final snapshot before
/// the report is returned.
pub async fn verify_install_with_progress(
    output_dir: &Path,
    depots: &[DepotSpec],
    filter: Option<&FileFilter>,
    cancel: CancellationToken,
    progress: Option<&(dyn Fn(VerifyProgress) + Send + Sync)>,
) -> Result<VerifyReport, String> {
    let ownership = load_ownership(output_dir, depots, filter)?;

    // Scope predicate shared by the totals pre-pass and the main loop, so
    // files_total/bytes_total can never drift from what is actually checked.
    let in_scope = |spec: &DepotSpec, file: &ManifestFile| -> Option<PathBuf> {
        let rel = sanitize_rel_path(&file.filename).ok()?;
        if ownership.owners.get(&rel) != Some(&spec.depot_id) {
            return None;
        }
        if let Some(f) = filter {
            if !f.matches(&file.filename) {
                return None;
            }
        }
        Some(rel)
    };
    let mut files_total = 0u64;
    let mut bytes_total = 0u64;
    for loaded in &ownership.depots {
        for file in &loaded.manifest.files {
            if in_scope(&loaded.spec, file).is_some() {
                files_total += 1;
                bytes_total = bytes_total.saturating_add(file.size);
            }
        }
    }

    let sink = progress.map(|cb| VerifyProgressSink::new(cb, files_total, bytes_total));
    if let Some(sink) = &sink {
        sink.emit_initial();
    }

    let mut report = VerifyReport {
        intact: false,
        total_files: 0,
        ok_files: 0,
        missing_files: 0,
        size_mismatch_files: 0,
        corrupt_files: 0,
        symlink_mismatch_files: 0,
        verified_bytes: 0,
        missing: Vec::new(),
        size_mismatch: Vec::new(),
        corrupt: Vec::new(),
        symlink_mismatch: Vec::new(),
        finding_depots: HashMap::new(),
    };

    for loaded in &ownership.depots {
        let spec = &loaded.spec;
        for file in &loaded.manifest.files {
            if cancel.is_cancelled() {
                return Err("cancelled".to_owned());
            }
            let Some(rel) = in_scope(spec, file) else {
                continue;
            };
            let norm = file.normalized_path();
            report.total_files += 1;
            if let Some(sink) = &sink {
                sink.update(&report, |state| {
                    state.files_checked += 1;
                    state.bytes_checked = state.bytes_checked.saturating_add(file.size);
                });
            }
            let Some(pinned) = resolve_dest(ownership.root.as_ref(), &rel)? else {
                report.missing_files += 1;
                report.missing.push(norm);
                if let Some(sink) = &sink {
                    sink.update(&report, |_| {});
                }
                continue;
            };
            let dest = pinned.path();

            if is_directory_file(file) {
                if ownership
                    .root
                    .as_ref()
                    .is_some_and(|root| root.content_directory(&rel, false).is_ok())
                {
                    report.ok_files += 1;
                } else {
                    report.missing_files += 1;
                    report.missing.push(norm);
                }
                if let Some(sink) = &sink {
                    sink.update(&report, |_| {});
                }
                continue;
            }

            if is_link_file(file) {
                match std::fs::symlink_metadata(dest) {
                    Err(_) => {
                        report.missing_files += 1;
                        report.missing.push(norm);
                    }
                    Ok(meta) if meta.file_type().is_symlink() => {
                        let want = file
                            .link_target
                            .clone()
                            .unwrap_or_default()
                            .replace('\\', "/");
                        match std::fs::read_link(dest) {
                            Ok(target) if target.to_string_lossy().replace('\\', "/") == want => {
                                report.ok_files += 1;
                            }
                            _ => {
                                report.symlink_mismatch_files += 1;
                                report.symlink_mismatch.push(norm);
                            }
                        }
                    }
                    Ok(_) => {
                        report.symlink_mismatch_files += 1;
                        report.symlink_mismatch.push(norm);
                    }
                }
                if let Some(sink) = &sink {
                    sink.update(&report, |_| {});
                }
                continue;
            }

            match std::fs::symlink_metadata(dest) {
                Err(_) => {
                    report.missing_files += 1;
                    report.missing.push(norm);
                }
                Ok(meta) if !meta.file_type().is_file() => {
                    report.corrupt_files += 1;
                    report.corrupt.push(norm);
                }
                Ok(meta) if meta.len() != file.size => {
                    report.size_mismatch_files += 1;
                    report.size_mismatch.push(norm);
                }
                Ok(_) => {
                    let hash_cb = |delta: u64| {
                        if let Some(sink) = &sink {
                            sink.add_hashed(delta);
                        }
                    };
                    let hash_progress: Option<&(dyn Fn(u64) + Send + Sync)> =
                        if sink.is_some() { Some(&hash_cb) } else { None };
                    let (matched, read_bytes) =
                        verify_content(dest, file, &cancel, hash_progress)?;
                    report.verified_bytes = report.verified_bytes.saturating_add(read_bytes);
                    if matched {
                        report.ok_files += 1;
                    } else {
                        report.corrupt_files += 1;
                        report.corrupt.push(norm);
                    }
                }
            }
            if let Some(sink) = &sink {
                sink.update(&report, |_| {});
            }
        }
    }

    for path in report
        .missing
        .iter()
        .chain(&report.size_mismatch)
        .chain(&report.corrupt)
        .chain(&report.symlink_mismatch)
    {
        let rel = sanitize_rel_path(path).map_err(|e| e.to_string())?;
        report
            .finding_depots
            .insert(path.clone(), ownership.owners[&rel]);
    }
    report.missing.sort();
    report.size_mismatch.sort();
    report.corrupt.sort();
    report.symlink_mismatch.sort();
    report.intact = report.missing.is_empty()
        && report.size_mismatch.is_empty()
        && report.corrupt.is_empty()
        && report.symlink_mismatch.is_empty();

    if let Some(sink) = &sink {
        sink.finish();
    }
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn varint(out: &mut Vec<u8>, mut v: u64) {
        loop {
            if v < 0x80 {
                out.push(v as u8);
                break;
            }
            out.push((v as u8 & 0x7F) | 0x80);
            v >>= 7;
        }
    }
    fn tag(out: &mut Vec<u8>, field: u32, wire: u32) {
        varint(out, ((field << 3) | wire) as u64);
    }
    fn len_field(out: &mut Vec<u8>, field: u32, payload: &[u8]) {
        tag(out, field, 2);
        varint(out, payload.len() as u64);
        out.extend_from_slice(payload);
    }
    fn varint_field(out: &mut Vec<u8>, field: u32, v: u64) {
        tag(out, field, 0);
        varint(out, v);
    }
    fn fixed32_field(out: &mut Vec<u8>, field: u32, v: u32) {
        tag(out, field, 5);
        out.extend_from_slice(&v.to_le_bytes());
    }

    #[derive(Clone)]
    struct TChunk {
        id: [u8; 20],
        uncomp: u32,
        comp: u32,
    }

    #[derive(Clone)]
    struct TFile {
        name: String,
        size: u64,
        flags: u32,
        sha: Option<[u8; 20]>,
        chunks: Vec<TChunk>,
        link: Option<String>,
    }

    impl TFile {
        fn new(name: &str, size: u64, chunks: Vec<TChunk>) -> Self {
            Self {
                name: name.into(),
                size,
                flags: 0,
                sha: None,
                chunks,
                link: None,
            }
        }
        fn with_sha(mut self, sha: [u8; 20]) -> Self {
            self.sha = Some(sha);
            self
        }
    }

    fn tc(byte: u8, uncomp: u32, comp: u32) -> TChunk {
        TChunk {
            id: [byte; 20],
            uncomp,
            comp,
        }
    }

    fn manifest_bytes(depot: u32, gid: u64, files: &[TFile], encrypted: bool) -> Vec<u8> {
        let mut payload = Vec::new();
        for f in files {
            let mut mapping = Vec::new();
            len_field(&mut mapping, 1, f.name.as_bytes());
            varint_field(&mut mapping, 2, f.size);
            varint_field(&mut mapping, 3, u64::from(f.flags));
            if let Some(sha) = &f.sha {
                len_field(&mut mapping, 5, sha);
            }
            let mut offset = 0u64;
            for c in &f.chunks {
                let mut chunk = Vec::new();
                len_field(&mut chunk, 1, &c.id);
                fixed32_field(&mut chunk, 2, 0x1122_3344);
                varint_field(&mut chunk, 3, offset);
                varint_field(&mut chunk, 4, u64::from(c.uncomp));
                varint_field(&mut chunk, 5, u64::from(c.comp));
                offset += u64::from(c.uncomp);
                len_field(&mut mapping, 6, &chunk);
            }
            if let Some(link) = &f.link {
                len_field(&mut mapping, 7, link.as_bytes());
            }
            len_field(&mut payload, 1, &mapping);
        }
        let mut metadata = Vec::new();
        varint_field(&mut metadata, 1, u64::from(depot));
        varint_field(&mut metadata, 2, gid);
        if encrypted {
            varint_field(&mut metadata, 4, 1);
        }
        varint_field(&mut metadata, 5, files.iter().map(|f| f.size).sum::<u64>());
        varint_field(
            &mut metadata,
            6,
            files
                .iter()
                .flat_map(|f| f.chunks.iter())
                .map(|c| u64::from(c.comp))
                .sum::<u64>(),
        );
        let mut out = Vec::new();
        for (magic, section) in [(0x1B81_B817u32, &payload), (0x1F4D_B10Bu32, &metadata)] {
            out.extend_from_slice(&magic.to_le_bytes());
            out.extend_from_slice(&(section.len() as u32).to_le_bytes());
            out.extend_from_slice(section);
        }
        out.extend_from_slice(&0xD64B_F064u32.to_le_bytes());
        out
    }

    fn encrypt_name(plain: &[u8], key: &[u8; 32]) -> String {
        use aes::cipher::{BlockModeEncrypt, KeyIvInit};
        use base64::Engine as _;
        let iv = [3u8; 16];
        let mut padded = plain.to_vec();
        padded.push(0);
        let enc_iv = cbc::Encryptor::<aes::Aes256>::new_from_slices(key, &[0u8; 16])
            .unwrap()
            .encrypt_padded_vec::<aes::cipher::block_padding::NoPadding>(&iv);
        let enc_name = cbc::Encryptor::<aes::Aes256>::new_from_slices(key, &iv)
            .unwrap()
            .encrypt_padded_vec::<aes::cipher::block_padding::Pkcs7>(&padded);
        let mut blob = enc_iv;
        blob.extend_from_slice(&enc_name);
        base64::engine::general_purpose::STANDARD.encode(&blob)
    }

    fn sha_of(data: &[u8]) -> [u8; 20] {
        Sha1::digest(data).into()
    }

    fn write_spec(dir: &Path, depot: u32, gid: u64, bytes: &[u8], key_hex: &str) -> DepotSpec {
        std::fs::create_dir_all(dir).unwrap();
        let path = dir.join(format!("{depot}_{gid}.manifest"));
        std::fs::write(&path, bytes).unwrap();
        DepotSpec {
            depot_id: depot,
            manifest_id: gid,
            manifest_path: path,
            key_hex: key_hex.into(),
        }
    }

    #[test]
    fn diff_added_removed_modified_unchanged_and_cas_accounting() {
        let old_files = vec![
            TFile::new("keep.txt", 4, vec![tc(1, 4, 4)]).with_sha([1; 20]),
            TFile::new("mod.txt", 4, vec![tc(2, 4, 4)]).with_sha([2; 20]),
            TFile::new("gone.txt", 4, vec![tc(3, 4, 4)]).with_sha([3; 20]),
        ];
        let new_files = vec![
            TFile::new("keep.txt", 4, vec![tc(1, 4, 4)]).with_sha([1; 20]),
            TFile::new("mod.txt", 4, vec![tc(2, 4, 4)]).with_sha([9; 20]),
            TFile::new("added1.txt", 8, vec![tc(5, 4, 3), tc(5, 4, 3)]),
            TFile::new("added2.txt", 6, vec![tc(5, 4, 3), tc(0, 2, 2)]),
        ];
        let old_bytes = manifest_bytes(481, 111, &old_files, false);
        let new_bytes = manifest_bytes(481, 222, &new_files, false);
        let report = diff_manifests(&old_bytes, None, &new_bytes, None, None).unwrap();
        assert_eq!(report.old_depot_id, Some(481));
        assert_eq!(report.old_manifest_id, Some(111));
        assert_eq!(report.new_manifest_id, Some(222));
        assert_eq!(report.added_files, vec!["added1.txt", "added2.txt"]);
        assert_eq!(report.removed_files, vec!["gone.txt"]);
        assert_eq!(report.modified_files, vec!["mod.txt"]);
        assert_eq!(report.unchanged_files, vec!["keep.txt"]);
        assert_eq!(report.total_new_bytes, 22);
        // Unique ids 1,2 reused (4+4); id 5 downloaded once (4 uncomp / 3 comp)
        // despite two occurrences; zero-id chunk counted per occurrence (2/2).
        assert_eq!(report.reused_bytes, 8);
        assert_eq!(report.download_uncompressed_bytes, 6);
        assert_eq!(report.download_compressed_bytes, 5);
        assert_eq!(report.files_added, 2);
        assert_eq!(report.files_removed, 1);
        assert_eq!(report.files_modified, 1);
    }

    #[test]
    fn diff_filter_excludes_files() {
        let old_files = vec![TFile::new("keep.txt", 4, vec![tc(1, 4, 4)])];
        let new_files = vec![
            TFile::new("keep.txt", 4, vec![tc(1, 4, 4)]),
            TFile::new("extra.txt", 4, vec![tc(2, 4, 4)]),
        ];
        let old_bytes = manifest_bytes(481, 111, &old_files, false);
        let new_bytes = manifest_bytes(481, 222, &new_files, false);
        let filter = FileFilter::from_filelist(&["keep.txt".into()]).unwrap();
        let report = diff_manifests(&old_bytes, None, &new_bytes, None, Some(&filter)).unwrap();
        assert_eq!(report.unchanged_files, vec!["keep.txt"]);
        assert!(report.added_files.is_empty());
        assert_eq!(report.total_new_bytes, 4);
        assert_eq!(report.reused_bytes, 4);
        assert_eq!(report.download_uncompressed_bytes, 0);
    }

    #[test]
    fn diff_encrypted_without_key_errors_and_with_key_decrypts() {
        let key_arr = [0x5Au8; 32];
        let key = DepotKey(key_arr);
        let enc_name = encrypt_name(b"dir\\file.txt", &key_arr);
        let mut enc_file = TFile::new(&enc_name, 3, vec![tc(7, 3, 3)]);
        enc_file.name = enc_name;
        let enc_bytes = manifest_bytes(481, 222, &[enc_file], true);
        let plain_bytes = manifest_bytes(
            481,
            111,
            &[TFile::new("dir\\file.txt", 3, vec![tc(7, 3, 3)])],
            false,
        );
        let err = diff_manifests(&plain_bytes, None, &enc_bytes, None, None).unwrap_err();
        assert!(
            err.contains("encrypted") && err.contains("no depot key"),
            "{err}"
        );
        let report = diff_manifests(&plain_bytes, None, &enc_bytes, Some(&key), None).unwrap();
        assert_eq!(report.unchanged_files, vec!["dir/file.txt"]);
    }

    #[tokio::test]
    async fn plan_nonexistent_dir_all_fetch_and_creates_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let files = vec![
            TFile::new("game.bin", 8, vec![tc(1, 4, 4), tc(2, 4, 4)]).with_sha(sha_of(b"aaaabbbb")),
            TFile::new("other.bin", 4, vec![tc(3, 4, 4)]),
        ];
        let spec = write_spec(
            &dir.path().join("inputs"),
            481,
            222,
            &manifest_bytes(481, 222, &files, false),
            &"ab".repeat(32),
        );
        let output = dir.path().join("nope");
        let report = plan_install(&output, &[spec], None, false, CancellationToken::new())
            .await
            .unwrap();
        assert_eq!(report.total_files, 2);
        assert_eq!(report.skipped_bytes, 0);
        assert_eq!(report.reused_bytes, 0);
        assert_eq!(report.fetch_chunks, 3);
        assert_eq!(report.fetch_wire_bytes, 12);
        assert_eq!(report.staging_peak_bytes, 12);
        assert!(report.would_remove.is_empty());
        assert!(!report.pruning_deferred);
        assert!(report.unknown_legacy.is_empty());
        assert!(!output.exists());
        assert!(!dir.path().join(".omega").exists());
    }

    #[tokio::test]
    async fn plan_existing_partial_skips_reused_and_reports_would_remove() {
        let dir = tempfile::tempdir().unwrap();
        let install = dir.path().join("install");
        std::fs::create_dir_all(&install).unwrap();
        // Existing on-disk content: game.bin intact, stale.txt from previous.
        std::fs::write(install.join("game.bin"), b"aaaabbbb").unwrap();
        std::fs::write(install.join("stale.txt"), b"bye").unwrap();

        let root = InstallRoot::open(&install).unwrap();
        let key_hex = "ab".repeat(32);
        // Previous installed state: depot 481 @100 with files stale+game.
        let prev_files = vec![
            TFile::new("game.bin", 8, vec![tc(1, 4, 4), tc(2, 4, 4)]),
            TFile::new("stale.txt", 3, vec![tc(9, 3, 3)]),
        ];
        let prev_bytes = manifest_bytes(481, 100, &prev_files, false);
        let mut cfg = DepotConfig::default();
        cfg.depots.insert(
            481,
            crate::depot_config::DepotInfo {
                manifest_id: 100,
                depot_key: key_hex.clone(),
                installing: None,
                install_order: 1,
                files: Some(vec!["game.bin".into(), "stale.txt".into()]),
                pending_prune: Vec::new(),
            },
        );
        cfg.save_in(root.config()).unwrap();
        std::fs::write(root.manifests().join("481_100.manifest"), &prev_bytes).unwrap();
        drop(root);

        let new_files = vec![
            TFile::new("game.bin", 8, vec![tc(1, 4, 4), tc(2, 4, 4)]).with_sha(sha_of(b"aaaabbbb")),
            TFile::new("other.bin", 4, vec![tc(3, 4, 4)]),
        ];
        let spec = write_spec(
            &dir.path().join("inputs"),
            481,
            222,
            &manifest_bytes(481, 222, &new_files, false),
            &key_hex,
        );
        let report = plan_install(&install, &[spec], None, false, CancellationToken::new())
            .await
            .unwrap();
        assert_eq!(report.total_files, 2);
        assert_eq!(report.skipped_bytes, 8); // game.bin whole-probe match
        assert_eq!(report.fetch_chunks, 1); // other.bin only
        assert_eq!(report.fetch_wire_bytes, 4);
        assert_eq!(report.would_remove, vec!["stale.txt"]);
        assert!(!report.pruning_deferred);
        // Read-only: stale file still present afterwards.
        assert!(install.join("stale.txt").exists());
    }

    #[tokio::test]
    async fn plan_pruning_deferred_with_filter() {
        let dir = tempfile::tempdir().unwrap();
        let files = vec![TFile::new("game.bin", 4, vec![tc(1, 4, 4)])];
        let spec = write_spec(
            &dir.path().join("inputs"),
            481,
            222,
            &manifest_bytes(481, 222, &files, false),
            &"ab".repeat(32),
        );
        let filter = FileFilter::from_filelist(&["game.bin".into()]).unwrap();
        let report = plan_install(
            &dir.path().join("nope"),
            &[spec],
            Some(&filter),
            false,
            CancellationToken::new(),
        )
        .await
        .unwrap();
        assert!(report.pruning_deferred);
        assert!(report.would_remove.is_empty());
    }

    #[cfg(unix)]
    fn file_mode_mtime(path: &Path) -> (u32, Option<u128>) {
        use std::os::unix::fs::PermissionsExt;
        let meta = std::fs::symlink_metadata(path).unwrap();
        let mtime = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(std::time::SystemTime::UNIX_EPOCH).ok())
            .map(|d| d.as_nanos());
        (meta.permissions().mode(), mtime)
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn verify_classifies_and_preserves_metadata() {
        let dir = tempfile::tempdir().unwrap();
        let install = dir.path().join("install");
        std::fs::create_dir_all(&install).unwrap();
        std::fs::write(install.join("ok.bin"), b"aaaa").unwrap();
        std::fs::write(install.join("size.bin"), b"aa").unwrap();
        std::fs::write(install.join("corrupt.bin"), b"bbbx").unwrap();
        std::fs::create_dir(install.join("somedir")).unwrap();
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink("ok.bin", install.join("linkmatch.bin")).unwrap();
            std::os::unix::fs::symlink("nope.bin", install.join("linkbad.bin")).unwrap();
        }
        let before = file_mode_mtime(&install.join("ok.bin"));

        let mut link = TFile::new("linkmatch.bin", 0, vec![]);
        link.flags = 0x200;
        link.link = Some("ok.bin".into());
        let mut link_bad = TFile::new("linkbad.bin", 0, vec![]);
        link_bad.flags = 0x200;
        link_bad.link = Some("ok.bin".into());
        let mut dir_file = TFile::new("somedir", 0, vec![]);
        dir_file.flags = 0x40;
        let files = vec![
            dir_file,
            TFile::new("ok.bin", 4, vec![tc(1, 4, 4)]).with_sha(sha_of(b"aaaa")),
            TFile::new("missing.bin", 4, vec![tc(2, 4, 4)]).with_sha(sha_of(b"zzzz")),
            TFile::new("size.bin", 4, vec![tc(3, 4, 4)]).with_sha(sha_of(b"cccc")),
            TFile::new("corrupt.bin", 4, vec![tc(4, 4, 4)]).with_sha(sha_of(b"bbbb")),
            link,
            link_bad,
        ];
        let spec = write_spec(
            &dir.path().join("inputs"),
            481,
            222,
            &manifest_bytes(481, 222, &files, false),
            &"ab".repeat(32),
        );
        let report = verify_install(&install, &[spec], None, CancellationToken::new())
            .await
            .unwrap();
        assert!(!report.intact);
        assert_eq!(report.total_files, 7);
        // somedir + ok.bin + linkmatch.bin
        assert_eq!(report.ok_files, 3);
        assert_eq!(report.missing, vec!["missing.bin"]);
        assert_eq!(report.size_mismatch, vec!["size.bin"]);
        assert_eq!(report.corrupt, vec!["corrupt.bin"]);
        assert_eq!(report.symlink_mismatch, vec!["linkbad.bin"]);
        // Only ok.bin (4) and corrupt.bin (4) were hashed.
        assert_eq!(report.verified_bytes, 8);
        assert_eq!(file_mode_mtime(&install.join("ok.bin")), before);
    }

    #[tokio::test]
    async fn verify_intact_tree() {
        let dir = tempfile::tempdir().unwrap();
        let install = dir.path().join("install");
        std::fs::create_dir_all(&install).unwrap();
        std::fs::write(install.join("ok.bin"), b"aaaa").unwrap();
        let files = vec![TFile::new("ok.bin", 4, vec![tc(1, 4, 4)]).with_sha(sha_of(b"aaaa"))];
        let spec = write_spec(
            &dir.path().join("inputs"),
            481,
            222,
            &manifest_bytes(481, 222, &files, false),
            &"ab".repeat(32),
        );
        let report = verify_install(&install, &[spec], None, CancellationToken::new())
            .await
            .unwrap();
        assert!(report.intact);
        assert_eq!(report.ok_files, 1);
        assert_eq!(report.verified_bytes, 4);
    }

    #[tokio::test]
    async fn inspection_binds_identity_paths_and_chunk_only_integrity() {
        let dir = tempfile::tempdir().unwrap();
        let mut chunk = tc(1, 4, 4);
        chunk.id = sha_of(b"good");
        let mut files = [TFile::new("test", 4, vec![chunk])];
        let spec = write_spec(dir.path(), 1, 10, &manifest_bytes(1, 10, &files, false), "");
        let check = || {
            verify_install(
                dir.path(),
                std::slice::from_ref(&spec),
                None,
                CancellationToken::new(),
            )
        };
        std::fs::write(dir.path().join("test"), b"bad!").unwrap();
        let result = check().await.unwrap();
        assert_eq!(result.corrupt, ["test"]);
        assert_eq!(result.verified_bytes, 4);
        std::fs::write(dir.path().join("test"), b"good").unwrap();
        assert!(check().await.unwrap().intact);
        for (did, gid) in [(2, 10), (1, 11)] {
            std::fs::write(&spec.manifest_path, manifest_bytes(did, gid, &files, false)).unwrap();
            assert!(check().await.unwrap_err().contains("identity mismatch"));
        }
        files[0].chunks[0].id = [0; 20];
        std::fs::write(&spec.manifest_path, manifest_bytes(1, 10, &files, false)).unwrap();
        assert!(check().await.unwrap_err().contains("digest"));
        files[0].name = "../test".into();
        std::fs::write(&spec.manifest_path, manifest_bytes(1, 10, &files, false)).unwrap();
        assert!(check().await.is_err());
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn legacy_inspection_pins_parents_and_uses_install_precedence() {
        let dir = tempfile::tempdir().unwrap();
        let out = dir.path().join("install");
        std::fs::create_dir_all(out.join("real")).unwrap();
        std::fs::write(out.join("real/test"), b"good").unwrap();
        let specs: Vec<_> = [1, 2]
            .into_iter()
            .map(|id| {
                let sha = sha_of(if id == 2 { b"good" } else { b"bad!" });
                let files = [TFile::new("link/test", 4, vec![tc(1, 4, 4)]).with_sha(sha)];
                write_spec(
                    dir.path(),
                    id,
                    10,
                    &manifest_bytes(id, 10, &files, false),
                    "",
                )
            })
            .collect();
        let check = || verify_install(&out, &specs, None, CancellationToken::new());
        assert_eq!(check().await.unwrap().finding_depots["link/test"], 2);
        std::os::unix::fs::symlink("real", out.join("link")).unwrap();
        assert!(check().await.unwrap().intact);
        std::fs::remove_file(out.join("link")).unwrap();
        std::os::unix::fs::symlink("..", out.join("link")).unwrap();
        assert!(check().await.is_err());
        assert!(
            plan_install(&out, &specs, None, false, CancellationToken::new())
                .await
                .is_err()
        );
        assert!(!out.join(".omega").exists());
    }

    #[tokio::test]
    async fn verify_pre_cancelled_errors() {
        let dir = tempfile::tempdir().unwrap();
        let files = vec![TFile::new("ok.bin", 4, vec![tc(1, 4, 4)])];
        let spec = write_spec(
            &dir.path().join("inputs"),
            481,
            222,
            &manifest_bytes(481, 222, &files, false),
            &"ab".repeat(32),
        );
        let cancel = CancellationToken::new();
        cancel.cancel();
        let err = verify_install(&dir.path().join("install"), &[spec], None, cancel)
            .await
            .unwrap_err();
        assert_eq!(err, "cancelled");
    }

    #[tokio::test]
    async fn verify_progress_counts_missing_files_without_hashing_them() {
        let dir = tempfile::tempdir().unwrap();
        let install = dir.path().join("install");
        std::fs::create_dir_all(&install).unwrap();
        std::fs::write(install.join("ok.bin"), b"aaaa").unwrap();
        let files = vec![
            TFile::new("ok.bin", 4, vec![tc(1, 4, 4)]).with_sha(sha_of(b"aaaa")),
            TFile::new("missing.bin", 6, vec![tc(2, 6, 6)]).with_sha(sha_of(b"zzzzzz")),
        ];
        let spec = write_spec(
            &dir.path().join("inputs"),
            481,
            222,
            &manifest_bytes(481, 222, &files, false),
            &"ab".repeat(32),
        );
        let events = std::sync::Mutex::new(Vec::new());
        let report = {
            let cb = |p: VerifyProgress| events.lock().unwrap().push(p);
            verify_install_with_progress(
                &install,
                &[spec],
                None,
                CancellationToken::new(),
                Some(&cb),
            )
            .await
            .unwrap()
        };
        let events = events.into_inner().unwrap();
        assert!(events.len() >= 2, "expected initial + final events");
        let first = events.first().unwrap();
        assert_eq!((first.files_checked, first.files_total), (0, 2));
        assert_eq!((first.bytes_checked, first.bytes_total), (0, 10));
        assert_eq!(first.hashed_bytes, 0);
        for pair in events.windows(2) {
            assert!(pair[1].files_checked >= pair[0].files_checked);
            assert!(pair[1].bytes_checked >= pair[0].bytes_checked);
            assert!(pair[1].hashed_bytes >= pair[0].hashed_bytes);
            assert!(pair[1].elapsed_ms >= pair[0].elapsed_ms);
        }
        for event in &events {
            assert!(event.hashed_bytes <= event.bytes_checked);
        }
        let last = events.last().unwrap();
        assert_eq!((last.files_checked, last.files_total), (2, 2));
        assert_eq!((last.bytes_checked, last.bytes_total), (10, 10));
        assert_eq!(last.missing, 1);
        assert_eq!(last.corrupt, 0);
        // Only ok.bin was hashed; the missing file's logical bytes are not.
        assert_eq!(last.hashed_bytes, 4);
        // The returned report is unchanged by progress reporting.
        assert!(!report.intact);
        assert_eq!(report.total_files, 2);
        assert_eq!(report.missing, vec!["missing.bin"]);
        assert_eq!(report.verified_bytes, 4);
    }
}
