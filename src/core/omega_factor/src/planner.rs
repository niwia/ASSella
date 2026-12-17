//! File planning, content-addressed reuse, and POSIX/Windows safe file ops.

use std::collections::{HashMap, HashSet, VecDeque};
use std::fs::File;
use std::io::{self, Read};
use std::path::{Component, Path, PathBuf};

use crate::depot_config::DepotConfig;
use crate::manifest::{DepotManifest, ManifestChunk, ManifestFile};
use crate::types::{ChunkId, DepotFileFlags, DepotId, DepotKey, ManifestId};
use sha1::{Digest, Sha1};
use tokio_util::sync::CancellationToken;

use crate::error::{OmegaError, Result};

const HASH_READ_BUFFER: usize = 1 << 20;
const REUSE_BUFFER_CAP: usize = 4 << 20;
/// Logical source paths tracked per file (no FD held once evicted).
const MAX_REUSE_SOURCES: usize = 4096;
/// Ceiling on simultaneously open reuse-source FDs per planning worker.
const MAX_REUSE_OPEN_HANDLES: usize = 32;
/// Conservative per-worker open-handle fallback when RLIMIT_NOFILE is unknown.
const DEFAULT_REUSE_OPEN_HANDLES: usize = 16;
/// Headroom reserved for active `FILE_WINDOW` files, staging/idx/journal FDs,
/// pinned `InstallRoot` dirs, and network sockets.
const BASELINE_FD_HEADROOM: usize = 256;

fn soft_nofile_limit() -> Option<usize> {
    #[cfg(unix)]
    {
        // rustix maps RLIM_INFINITY to `None` in `Rlimit.current`.
        rustix::process::getrlimit(rustix::process::Resource::Nofile)
            .current
            .and_then(|v| usize::try_from(v).ok())
    }
    #[cfg(not(unix))]
    {
        None
    }
}

/// Max files in flight per depot (the engine pipeline window); also the
/// cap `FdBudget` derives the live window from under FD pressure.
pub(crate) const FILE_WINDOW: usize = 32;

/// Job-wide file-descriptor budget derived from the process NOFILE limit.
///
/// Fixed reserve (32) covers the pinned `InstallRoot` dirs (6), journal,
/// stdio, runtime, and CM socket, plus slack; staging dirs reserve one
/// fd per depot; the network reserve is `max_concurrency.clamp(8, 64) * 2`
/// (in-flight + idle pooled connections). Of what remains, half goes to
/// the per-depot file window (3 fds per active file: content dir +
/// staging `.part` + `.idx`) and the rest to reuse-source pools split
/// across CPU planning workers. At generous limits this yields the
/// legacy `(FILE_WINDOW, MAX_REUSE_OPEN_HANDLES)` = (32, 32).
pub(crate) struct FdBudget {
    pub file_window: usize,
    pub max_open_reuse_sources: usize,
}

impl FdBudget {
    pub(crate) fn for_limit(
        nofile: Option<usize>,
        cpu_threads: usize,
        depot_count: usize,
        max_concurrency: usize,
    ) -> Self {
        let Some(limit) = nofile else {
            return Self {
                file_window: FILE_WINDOW,
                max_open_reuse_sources: DEFAULT_REUSE_OPEN_HANDLES,
            };
        };
        let fixed = 32 + depot_count + max_concurrency.clamp(8, 64) * 2;
        let remaining = limit.saturating_sub(fixed);
        let file_window = (remaining / 2 / 3).clamp(2, FILE_WINDOW);
        let reuse_pool = remaining.saturating_sub(file_window * 3);
        Self {
            file_window,
            max_open_reuse_sources: (reuse_pool / cpu_threads.max(1))
                .clamp(1, MAX_REUSE_OPEN_HANDLES),
        }
    }

    pub(crate) fn current(cpu_threads: usize, depot_count: usize, max_concurrency: usize) -> Self {
        Self::for_limit(
            soft_nofile_limit(),
            cpu_threads,
            depot_count,
            max_concurrency,
        )
    }
}

fn max_open_reuse_handles_for_limit(nofile: Option<usize>, concurrent_planners: usize) -> usize {
    let workers = concurrent_planners.max(1);
    match nofile {
        Some(limit) => {
            let slack = limit.saturating_sub(BASELINE_FD_HEADROOM);
            // Leave half of spare descriptors above baseline for bursty
            // sockets/opens across files and workers.
            (slack / 2 / workers).clamp(1, MAX_REUSE_OPEN_HANDLES)
        }
        None => DEFAULT_REUSE_OPEN_HANDLES.min(MAX_REUSE_OPEN_HANDLES),
    }
}

pub(crate) fn max_open_reuse_handles(concurrent_planners: usize) -> usize {
    max_open_reuse_handles_for_limit(soft_nofile_limit(), concurrent_planners)
}

/// Normalize a manifest path (`\` -> `/`) and reject traversal (`..`), root
/// prefixes, or empty components.
pub fn sanitize_rel_path(raw: &str) -> Result<PathBuf> {
    let norm = raw.replace('\\', "/");
    let mut clean = PathBuf::new();
    for comp in Path::new(&norm).components() {
        match comp {
            Component::Normal(part) => clean.push(part),
            Component::CurDir => {}
            Component::ParentDir | Component::RootDir | Component::Prefix(_) => {
                return Err(OmegaError::Manifest(format!(
                    "unsafe path in manifest: '{raw}'"
                )));
            }
        }
    }
    if clean.as_os_str().is_empty() {
        return Err(OmegaError::Manifest(format!(
            "empty path in manifest: '{raw}'"
        )));
    }
    // Reject the engine's own reserved namespaces *after* normalizing `.`
    // components so `./.omega/journal.log` cannot slip past `.omega/...`.
    if let Some(Component::Normal(first)) = clean.components().next() {
        let first_s = first.to_string_lossy();
        if first_s.eq_ignore_ascii_case(".omega")
            || first_s.eq_ignore_ascii_case(".depotdownloader")
        {
            return Err(OmegaError::Manifest(format!(
                "path in reserved engine namespace: '{raw}'"
            )));
        }
    }
    Ok(clean)
}

fn check_existing_dir_contained(root_canon: &Path, path: &Path) -> io::Result<()> {
    let resolved = std::fs::canonicalize(path).map_err(|e| {
        if e.kind() == io::ErrorKind::NotFound {
            io::Error::new(
                io::ErrorKind::PermissionDenied,
                format!("unresolvable/dangling directory link at {}", path.display()),
            )
        } else {
            e
        }
    })?;
    if !resolved.starts_with(root_canon) {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            format!(
                "path {} resolves outside install directory ({})",
                path.display(),
                resolved.display()
            ),
        ));
    }
    Ok(())
}

/// Verify that every existing ancestor directory of `rel_dir` under
/// `install_dir` stays contained inside `canonicalize(install_dir)` (rejecting
/// symlinks pointing outside the install tree while allowing intra-depot links).
pub fn verify_contained_existing_dirs(install_dir: &Path, rel_dir: &Path) -> io::Result<()> {
    let root_canon = std::fs::canonicalize(install_dir)?;
    let mut cur = install_dir.to_path_buf();
    for comp in rel_dir.components() {
        let Component::Normal(part) = comp else {
            continue;
        };
        cur.push(part);
        match std::fs::symlink_metadata(&cur) {
            Ok(meta) => {
                if meta.file_type().is_symlink() || meta.is_dir() {
                    check_existing_dir_contained(&root_canon, &cur)?;
                }
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => break,
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

/// Create `install_dir/rel_dir` component-by-component, refusing to traverse
/// or create subdirectories inside any symlink that resolves outside `install_dir`.
pub fn ensure_contained_dir(install_dir: &Path, rel_dir: &Path) -> io::Result<()> {
    if rel_dir.as_os_str().is_empty() {
        return Ok(());
    }
    let root_canon = std::fs::canonicalize(install_dir)?;
    let mut cur = install_dir.to_path_buf();
    for comp in rel_dir.components() {
        let Component::Normal(part) = comp else {
            continue;
        };
        cur.push(part);
        match std::fs::symlink_metadata(&cur) {
            Ok(meta) => {
                if meta.file_type().is_symlink() || meta.is_dir() {
                    check_existing_dir_contained(&root_canon, &cur)?;
                } else {
                    return Err(io::Error::new(
                        io::ErrorKind::AlreadyExists,
                        format!("non-directory {} blocks subdirectory", cur.display()),
                    ));
                }
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => match std::fs::create_dir(&cur) {
                Ok(()) => {}
                Err(ce) if ce.kind() == io::ErrorKind::AlreadyExists => {
                    check_existing_dir_contained(&root_canon, &cur)?;
                }
                Err(ce) => return Err(ce),
            },
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

#[derive(Clone, Debug)]
pub struct CasLoc {
    pub rel_path: PathBuf,
    pub offset: u64,
    pub size: u32,
}

pub type Cas = HashMap<[u8; 20], CasLoc>;

pub fn build_cas(old: &DepotManifest) -> Cas {
    let mut cas = Cas::new();
    for f in &old.files {
        if f.chunks.is_empty() {
            continue;
        }
        let Ok(rel_path) = sanitize_rel_path(&f.filename) else {
            continue;
        };
        let mut running = 0u64;
        for c in &f.chunks {
            let offset = c.offset.unwrap_or(running);
            running = offset.saturating_add(u64::from(c.uncompressed_size));
            if c.id == ChunkId([0u8; 20]) {
                continue;
            }
            cas.entry(c.id.0).or_insert_with(|| CasLoc {
                rel_path: rel_path.clone(),
                offset,
                size: c.uncompressed_size,
            });
        }
    }
    cas
}

/// Load a previously-installed manifest for delta reuse from either:
/// 1. `steamroom`'s `.DepotDownloader/depot.json` + `manifests/{depot}_{gid}.manifest`
/// 2. ASSella's `.DepotDownloader/{depot}_{gid}.manifest` sidecar layout.
pub(crate) fn load_previous_manifest(
    config_dir: &Path,
    manifests_dir: &Path,
    depot_id: DepotId,
    target_manifest_id: ManifestId,
    current_key: &DepotKey,
) -> Option<DepotManifest> {
    let cfg = DepotConfig::load_in(config_dir).ok()?;
    if let Some((old_id, old_key)) = cfg.get_installed(depot_id) {
        if old_id != target_manifest_id {
            if let Ok(bytes) = crate::install_root::read_private(
                &manifests_dir.join(format!("{}_{}.manifest", depot_id.0, old_id.0)),
            ) {
                if let Ok(mut old) = DepotManifest::parse(&bytes) {
                    if old.filenames_encrypted {
                        let _ = old.decrypt_filenames(&old_key);
                    }
                    if !old.filenames_encrypted && old.matches_identity(depot_id, old_id) {
                        return Some(old);
                    }
                }
            }
        }
    }

    // Fallback: ASSella sidecar layout `.DepotDownloader/{depot}_{gid}.manifest`.
    let ddm_dir = config_dir;
    let prefix = format!("{}_", depot_id.0);
    let entries = std::fs::read_dir(ddm_dir).ok()?;
    let mut candidates: Vec<(u64, PathBuf)> = Vec::new();
    for entry in entries.flatten() {
        let p = entry.path();
        if !p.is_file() {
            continue;
        }
        let Some(name) = p.file_name().and_then(|n| n.to_str()) else {
            continue;
        };
        if let Some(rest) = name
            .strip_prefix(&prefix)
            .and_then(|s| s.strip_suffix(".manifest"))
        {
            if let Ok(gid) = rest.parse::<u64>() {
                if gid != target_manifest_id.0 {
                    candidates.push((gid, p));
                }
            }
        }
    }
    candidates.sort_by_key(|(gid, _)| *gid);
    let (gid, path) = candidates.pop()?;
    let bytes = crate::install_root::read_private(&path).ok()?;
    let mut old = DepotManifest::parse(&bytes).ok()?;
    if old.filenames_encrypted {
        let _ = old.decrypt_filenames(current_key);
    }
    if old.filenames_encrypted || !old.matches_identity(depot_id, ManifestId(gid)) {
        return None;
    }
    Some(old)
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum ChunkSource {
    InPlace,
    CopyFrom { source: usize, src_offset: u64 },
    Fetch,
}

pub fn chunk_offsets(file: &ManifestFile) -> Vec<u64> {
    let mut offsets = Vec::with_capacity(file.chunks.len());
    let mut running = 0u64;
    for c in &file.chunks {
        let off = c.offset.unwrap_or(running);
        offsets.push(off);
        running = off.saturating_add(u64::from(c.uncompressed_size));
    }
    offsets
}

struct SourceSpec {
    direct_path: PathBuf,
    rel_path: Option<PathBuf>,
}

/// Bounded open-descriptor cache over logical local reuse sources.
///
/// Tracks source identities in `specs` up to `MAX_REUSE_SOURCES` while keeping
/// at most `max_open` underlying `File` descriptors open simultaneously in an
/// MRU/LRU cache. Eviction closes the old descriptor *before* opening a new
/// one so concurrent planning passes never spike past `RLIMIT_NOFILE`.
pub struct ReuseSourcePool {
    specs: Vec<SourceSpec>,
    by_key: HashMap<PathBuf, usize>,
    open: HashMap<usize, File>,
    lru: VecDeque<usize>,
    max_open: usize,
    target_missing: bool,
    #[cfg(test)]
    peak_open: usize,
}

impl ReuseSourcePool {
    fn new(max_open: usize) -> Self {
        Self {
            specs: Vec::new(),
            by_key: HashMap::new(),
            open: HashMap::new(),
            lru: VecDeque::new(),
            max_open: max_open.max(1),
            target_missing: false,
            #[cfg(test)]
            peak_open: 0,
        }
    }

    fn touch_lru(&mut self, idx: usize) {
        self.lru.retain(|&x| x != idx);
        self.lru.push_front(idx);
    }

    fn evict_before_open(&mut self) {
        while self.open.len() >= self.max_open {
            let Some(victim) = self.lru.pop_back() else {
                break;
            };
            self.open.remove(&victim);
        }
    }

    fn insert_open(&mut self, idx: usize, file: File) {
        self.open.insert(idx, file);
        self.touch_lru(idx);
        #[cfg(test)]
        {
            self.peak_open = self.peak_open.max(self.open.len());
        }
    }

    fn register_direct(&mut self, path: PathBuf) -> usize {
        if let Some(&idx) = self.by_key.get(&path) {
            return idx;
        }
        let idx = self.specs.len();
        self.by_key.insert(path.clone(), idx);
        self.specs.push(SourceSpec {
            direct_path: path,
            rel_path: None,
        });
        idx
    }

    fn with_file<R>(
        &mut self,
        idx: usize,
        root: Option<&crate::install_root::InstallRoot>,
        f: impl FnOnce(&File) -> R,
    ) -> io::Result<R> {
        if self.open.contains_key(&idx) {
            self.touch_lru(idx);
            return Ok(f(&self.open[&idx]));
        }
        self.evict_before_open();
        let file = {
            let spec = &self.specs[idx];
            match (&spec.rel_path, root) {
                (Some(rel), Some(root)) => {
                    let source = root.content(rel, false)?;
                    open_regular_readonly_io(source.path())?
                }
                _ => open_regular_readonly_io(&spec.direct_path)?,
            }
        };
        let out = f(&file);
        self.insert_open(idx, file);
        Ok(out)
    }

    fn ensure_cas_source(
        &mut self,
        abs: &Path,
        rel: &Path,
        root: Option<&crate::install_root::InstallRoot>,
    ) -> Option<usize> {
        if let Some(&idx) = self.by_key.get(abs) {
            return Some(idx);
        }
        if self.specs.len() >= MAX_REUSE_SOURCES {
            return None;
        }
        self.evict_before_open();
        let file = if let Some(root) = root {
            let source = root.content(rel, false).ok()?;
            open_regular_readonly_io(source.path()).ok()?
        } else {
            open_regular_readonly_io(abs).ok()?
        };
        let idx = self.specs.len();
        let key = abs.to_path_buf();
        self.by_key.insert(key.clone(), idx);
        self.specs.push(SourceSpec {
            direct_path: key,
            rel_path: Some(rel.to_path_buf()),
        });
        self.insert_open(idx, file);
        Some(idx)
    }

    #[cfg(test)]
    pub(crate) fn peak_open_handles(&self) -> usize {
        self.peak_open
    }

    #[cfg(test)]
    pub(crate) fn registered_sources(&self) -> usize {
        self.specs.len()
    }
}

pub struct ReusePlan {
    pub plan: Vec<ChunkSource>,
    pub sources: ReuseSourcePool,
}

pub struct ReuseRequest<'a> {
    /// Staging output file for in-place checks. `None` for read-only
    /// planning (no staging file yet): in-place-from-`out` sources are
    /// unavailable, but destination-positional and CAS reuse still plan.
    pub out: Option<&'a File>,
    pub out_len: u64,
    pub dest_path: &'a Path,
    pub output_path: &'a Path,
    pub install_dir: &'a Path,
    pub cas: &'a Cas,
    pub chunks: &'a [ManifestChunk],
    pub offsets: &'a [u64],
    /// When `Some`, only verify in-place chunks present in this set (skips
    /// reading gigabytes of zeroed sparse holes on crash/cancel resume).
    pub in_place_hint: Option<&'a HashSet<usize>>,
    /// Per-chunk positional match results for the destination file from a
    /// single-pass SHA-1 probe (see `probe_file_sha1`) run just before
    /// planning. When present it is trusted for step 2 instead of re-reading
    /// and re-hashing every chunk of the existing file a second time; the
    /// assembled-file SHA-1 check after staging writes remains authoritative.
    pub dest_positional_hint: Option<&'a [bool]>,
    /// Maximum simultaneous open source-file handles during planning/copying
    /// (`None` infers dynamically from `RLIMIT_NOFILE`).
    pub max_open_sources: Option<usize>,
}

fn cancel_requested(cancel: Option<&CancellationToken>) -> bool {
    cancel.is_some_and(|t| t.is_cancelled())
}

fn cancelled_error() -> io::Error {
    io::Error::new(io::ErrorKind::Interrupted, "cancelled")
}

pub fn plan_file_reuse(req: &ReuseRequest<'_>) -> ReusePlan {
    plan_file_reuse_with(req, None, None)
        .expect("uncancellable reuse planning cannot fail: cancel is None")
}

pub(crate) fn plan_file_reuse_in(
    req: &ReuseRequest<'_>,
    root: &crate::install_root::InstallRoot,
    cancel: Option<&CancellationToken>,
) -> io::Result<ReusePlan> {
    plan_file_reuse_with(req, Some(root), cancel)
}

fn plan_file_reuse_with(
    req: &ReuseRequest<'_>,
    root: Option<&crate::install_root::InstallRoot>,
    cancel: Option<&CancellationToken>,
) -> io::Result<ReusePlan> {
    let ReuseRequest {
        out,
        out_len,
        dest_path,
        output_path,
        install_dir,
        cas,
        chunks,
        offsets,
        in_place_hint,
        dest_positional_hint,
        max_open_sources,
    } = *req;
    let cap = chunks
        .iter()
        .map(|c| c.uncompressed_size as usize)
        .max()
        .unwrap_or(0)
        .min(REUSE_BUFFER_CAP);
    let mut buf = vec![0u8; cap];
    let unidentified = [0u8; 20];

    let max_open = max_open_sources.unwrap_or_else(|| max_open_reuse_handles(1));
    let mut plan = Vec::with_capacity(chunks.len());
    let mut sources = ReuseSourcePool::new(max_open);

    // Existing destination file (registered lazily so fresh installs / all-false
    // probes perform zero opens until a chunk actually reads or copies from it).
    let target_src = if dest_path != output_path {
        Some(sources.register_direct(dest_path.to_path_buf()))
    } else {
        None
    };

    for (chunk_idx, (chunk_meta, &offset)) in chunks.iter().zip(offsets.iter()).enumerate() {
        if cancel_requested(cancel) {
            return Err(cancelled_error());
        }
        let size = chunk_meta.uncompressed_size as usize;
        if size == 0 || size > cap || chunk_meta.id.0 == unidentified {
            plan.push(ChunkSource::Fetch);
            continue;
        }
        let id = &chunk_meta.id.0;
        let end = offset.saturating_add(size as u64);

        // 1. Already valid at its offset in the output/staging file (resume or in-place).
        //    When a sparse `.idx` hint is present, only hash chunks actually written.
        let check_in_place = match in_place_hint {
            Some(hint) => hint.contains(&chunk_idx),
            None => true,
        };
        let in_place_match = match out {
            Some(out_file) => {
                check_in_place
                    && end <= out_len
                    && chunk_matches(out_file, &mut buf[..size], offset, id)
            }
            None => false,
        };
        if in_place_match {
            plan.push(ChunkSource::InPlace);
            continue;
        }

        // 2. Positional match in the currently-installed destination file.
        // A probe hint (single-pass hash done by the caller) is trusted when
        // present so unchanged chunks are not re-read/re-hashed here.
        if let Some(ti) = target_src {
            let positional_match = match dest_positional_hint.and_then(|h| h.get(chunk_idx)) {
                Some(&hinted) => hinted,
                None if sources.target_missing => false,
                None => match sources
                    .with_file(ti, None, |f| chunk_matches(f, &mut buf[..size], offset, id))
                {
                    Ok(matched) => matched,
                    Err(_) => {
                        sources.target_missing = true;
                        false
                    }
                },
            };
            if positional_match {
                plan.push(ChunkSource::CopyFrom {
                    source: ti,
                    src_offset: offset,
                });
                continue;
            }
        }

        // 3. Content-addressed match anywhere in the old install.
        if let Some(loc) = cas.get(id) {
            if loc.size as usize == size {
                let abs = install_dir.join(&loc.rel_path);
                if abs != output_path {
                    if let Some(idx) = sources.ensure_cas_source(&abs, &loc.rel_path, root) {
                        let matched = sources
                            .with_file(idx, root, |f| {
                                chunk_matches(f, &mut buf[..size], loc.offset, id)
                            })
                            .unwrap_or(false);
                        if matched {
                            plan.push(ChunkSource::CopyFrom {
                                source: idx,
                                src_offset: loc.offset,
                            });
                            continue;
                        }
                    }
                }
            }
        }

        plan.push(ChunkSource::Fetch);
    }

    Ok(ReusePlan { plan, sources })
}

/// Coalesce contiguous `CopyFrom` chunks from the same source file into larger
/// copy runs to minimize pread/pwrite syscall overhead.
pub fn copy_coalesced_runs(
    reuse: &mut ReusePlan,
    out: &File,
    chunks: &[ManifestChunk],
    offsets: &[u64],
) -> io::Result<u64> {
    copy_coalesced_runs_in(reuse, out, chunks, offsets, None, None)
}

pub(crate) fn copy_coalesced_runs_in(
    reuse: &mut ReusePlan,
    out: &File,
    chunks: &[ManifestChunk],
    offsets: &[u64],
    root: Option<&crate::install_root::InstallRoot>,
    cancel: Option<&CancellationToken>,
) -> io::Result<u64> {
    struct Run {
        src_idx: usize,
        src_off: u64,
        dst_off: u64,
        len: usize,
    }

    let mut runs: Vec<Run> = Vec::new();
    for (i, c) in chunks.iter().enumerate() {
        if let ChunkSource::CopyFrom { source, src_offset } = reuse.plan[i] {
            let dst_off = offsets[i];
            let sz = c.uncompressed_size as usize;
            if let Some(last) = runs.last_mut() {
                if last.src_idx == source
                    && last.src_off.saturating_add(last.len as u64) == src_offset
                    && last.dst_off.saturating_add(last.len as u64) == dst_off
                    && last.len + sz <= 8 * 1024 * 1024
                {
                    last.len += sz;
                    continue;
                }
            }
            runs.push(Run {
                src_idx: source,
                src_off: src_offset,
                dst_off,
                len: sz,
            });
        }
    }

    // Group runs by source index so each source file is read in a single pass
    // even when low descriptor limits restrict `max_open` to 1.
    runs.sort_by_key(|r| (r.src_idx, r.src_off, r.dst_off));

    let max_len = runs.iter().map(|r| r.len).max().unwrap_or(0);
    // Fallback buffer is allocated lazily on first fallback use; the
    // copy_file_range fast path (Linux/Android) needs no buffer at all.
    let mut buf: Option<Vec<u8>> = None;
    #[cfg(any(target_os = "linux", target_os = "android"))]
    let mut use_cfr = true;
    #[cfg(not(any(target_os = "linux", target_os = "android")))]
    #[allow(unused_mut)]
    let mut use_cfr = false;
    let mut copied_bytes = 0u64;
    for r in runs {
        if cancel_requested(cancel) {
            return Err(cancelled_error());
        }
        reuse
            .sources
            .with_file(r.src_idx, root, |src| {
                copy_one_run(
                    src,
                    r.src_off,
                    out,
                    r.dst_off,
                    r.len,
                    &mut buf,
                    max_len,
                    cancel,
                    &mut use_cfr,
                )
            })
            .and_then(|res| res)?;
        copied_bytes += r.len as u64;
    }
    Ok(copied_bytes)
}

/// Copy one coalesced run: `copy_file_range` fast path where available
/// (Linux/Android), falling back to pread/pwrite per run. `use_cfr` is
/// latched off for the rest of the call after the first
/// fallback-eligible error (cross-filesystem, unsupported, …).
#[allow(clippy::too_many_arguments)]
fn copy_one_run(
    src: &File,
    src_off: u64,
    out: &File,
    dst_off: u64,
    len: usize,
    buf: &mut Option<Vec<u8>>,
    max_len: usize,
    cancel: Option<&CancellationToken>,
    use_cfr: &mut bool,
) -> io::Result<()> {
    #[cfg(any(target_os = "linux", target_os = "android"))]
    if *use_cfr {
        // The kernel advances *off_in/*off_out in place (rustix passes the
        // pointers through to copy_file_range(2)), so track only the
        // not-yet-copied remainder and never advance offsets manually.
        let mut cur_src = src_off;
        let mut cur_dst = dst_off;
        let mut remaining = len;
        while remaining > 0 {
            if cancel_requested(cancel) {
                return Err(cancelled_error());
            }
            match rustix::fs::copy_file_range(
                src,
                Some(&mut cur_src),
                out,
                Some(&mut cur_dst),
                remaining,
            ) {
                Ok(0) => {
                    return Err(io::Error::new(
                        io::ErrorKind::UnexpectedEof,
                        "short copy_file_range",
                    ));
                }
                Ok(n) => remaining -= n,
                Err(e) => {
                    let e = io::Error::from(e);
                    if e.kind() == io::ErrorKind::Interrupted {
                        continue;
                    }
                    if copy_range_fallback_eligible(&e) {
                        *use_cfr = false;
                        break;
                    }
                    return Err(e);
                }
            }
        }
        if remaining == 0 {
            return Ok(());
        }
        // Fallback-eligible error part-way through: finish the remaining
        // slice (cur_src/cur_dst already advanced by completed bytes).
        return copy_run_fallback(src, cur_src, out, cur_dst, remaining, buf, max_len, cancel);
    }
    #[cfg(not(any(target_os = "linux", target_os = "android")))]
    let _ = use_cfr;
    copy_run_fallback(src, src_off, out, dst_off, len, buf, max_len, cancel)
}

/// Errors after which pread/pwrite fallback is preferable to failing:
/// cross-filesystem (EXDEV), syscall unavailable (ENOSYS), unsupported
/// operation (EOPNOTSUPP), and invalid argument (EINVAL, e.g. ranges the
/// kernel rejects for copy_file_range).
fn copy_range_fallback_eligible(error: &io::Error) -> bool {
    error.kind() == io::ErrorKind::Unsupported
        || matches!(error.raw_os_error(), Some(18 | 38 | 95 | 22))
}

#[allow(clippy::too_many_arguments)]
fn copy_run_fallback(
    src: &File,
    src_off: u64,
    out: &File,
    dst_off: u64,
    len: usize,
    buf: &mut Option<Vec<u8>>,
    max_len: usize,
    cancel: Option<&CancellationToken>,
) -> io::Result<()> {
    if cancel_requested(cancel) {
        return Err(cancelled_error());
    }
    let buffer = buf.get_or_insert_with(|| vec![0u8; max_len]);
    pread_exact(src, &mut buffer[..len], src_off)?;
    pwrite_all(out, &buffer[..len], dst_off)
}

fn open_regular_readonly_io(path: &Path) -> io::Result<File> {
    let mut options = std::fs::OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(
            (rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK).bits() as i32,
        );
    }
    let file = options.open(path)?;
    if !file.metadata()?.is_file() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "reuse source is not a regular file",
        ));
    }
    Ok(file)
}

fn open_regular_readonly(path: &Path) -> Option<File> {
    open_regular_readonly_io(path).ok()
}

fn chunk_matches(f: &File, buf: &mut [u8], off: u64, id: &[u8; 20]) -> bool {
    pread_exact(f, buf, off).is_ok() && <[u8; 20]>::from(Sha1::digest(buf)) == *id
}

/// True only when `path` is a regular file with exact size + SHA-1 match.
/// Also returns the exact number of bytes read and hashed.
pub fn verify_file_sha1_counted(
    path: &Path,
    expected_size: u64,
    sha_content: Option<&[u8; 20]>,
) -> (bool, u64) {
    // Err is unreachable: no token supplied.
    verify_file_sha1_counted_cancellable(path, expected_size, sha_content, None, None)
        .unwrap_or_default()
}

/// Cancellable core of [`verify_file_sha1_counted`]: checks `cancel`
/// before every buffer read; `Err(())` means cancelled. `progress`, when
/// present, is invoked synchronously after each buffer is hashed with
/// that buffer's byte count (its sum equals the returned hashed bytes).
pub(crate) fn verify_file_sha1_counted_cancellable(
    path: &Path,
    expected_size: u64,
    sha_content: Option<&[u8; 20]>,
    cancel: Option<&CancellationToken>,
    progress: Option<&(dyn Fn(u64) + Send + Sync)>,
) -> std::result::Result<(bool, u64), ()> {
    let Some(expected_sha) = sha_content else {
        return Ok((false, 0));
    };
    let Ok(meta) = std::fs::symlink_metadata(path) else {
        return Ok((false, 0));
    };
    if !meta.file_type().is_file() || meta.len() != expected_size {
        return Ok((false, 0));
    }
    let Some(mut f) = open_regular_readonly(path) else {
        return Ok((false, 0));
    };
    let mut hasher = Sha1::new();
    let mut buf = vec![0u8; HASH_READ_BUFFER];
    let mut hashed_bytes = 0u64;
    loop {
        if cancel_requested(cancel) {
            return Err(());
        }
        match f.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                hasher.update(&buf[..n]);
                hashed_bytes = hashed_bytes.saturating_add(n as u64);
                if let Some(cb) = progress {
                    cb(n as u64);
                }
            }
            Err(_) => return Ok((false, hashed_bytes)),
        }
    }
    let actual: [u8; 20] = hasher.finalize().into();
    Ok((actual == *expected_sha, hashed_bytes))
}

/// True only when `path` is a regular file with exact size + SHA-1 match.
pub fn file_matches_sha1(path: &Path, expected_size: u64, sha_content: Option<&[u8; 20]>) -> bool {
    verify_file_sha1_counted(path, expected_size, sha_content).0
}

/// Result of a single-pass file probe: whole-file digest outcome, exact byte
/// count actually read/hashed, plus per-manifest chunk positional match flags.
pub struct Sha1Probe {
    pub whole_matches: bool,
    pub positional: Vec<bool>,
    pub hashed_bytes: u64,
}

/// One sequential read feeding both the whole-file SHA-1 and every chunk's
/// SHA-1, for files whose chunks contiguously cover `[0..sum(sizes))`.
/// This replaces the old two-pass behaviour (whole-file hash, then
/// `plan_file_reuse` re-reading the destination chunk-by-chunk), halving
/// local-disk reads for changed-but-mostly-reusable files on updates.
///
/// Returns `None` when the caller should fall back to `file_matches_sha1`
/// (incomplete digest evidence or a non-contiguous chunk layout).
/// A missing/unreadable/short destination yields an all-`false` positional
/// vector rather than `None`: it is still a definitive "no reuse" answer
/// for the chunks that could not be read.
pub fn probe_file_sha1(
    path: &Path,
    expected_size: u64,
    sha_content: Option<&[u8; 20]>,
    chunks: &[ManifestChunk],
    offsets: &[u64],
) -> Option<Sha1Probe> {
    // Err is unreachable: no token supplied.
    probe_file_sha1_cancellable(
        path,
        expected_size,
        sha_content,
        chunks,
        offsets,
        None,
        None,
    )
    .unwrap_or_default()
}

/// Cancellable core of [`probe_file_sha1`]: checks `cancel` before every
/// buffer read; `Err(())` means cancelled. `None` conditions unchanged.
/// `progress`, when present, is invoked synchronously after each buffer
/// is hashed with that buffer's byte count (its sum equals the returned
/// `hashed_bytes` on every `Ok` path).
pub(crate) fn probe_file_sha1_cancellable(
    path: &Path,
    expected_size: u64,
    sha_content: Option<&[u8; 20]>,
    chunks: &[ManifestChunk],
    offsets: &[u64],
    cancel: Option<&CancellationToken>,
    progress: Option<&(dyn Fn(u64) + Send + Sync)>,
) -> std::result::Result<Option<Sha1Probe>, ()> {
    if sha_content.is_none() && (chunks.is_empty() || chunks.iter().any(|c| c.id.0 == [0; 20])) {
        return Ok(None);
    }
    if chunks.len() != offsets.len() {
        return Ok(None);
    }
    let mut running = 0u64;
    for (chunk, &offset) in chunks.iter().zip(offsets.iter()) {
        if offset != running {
            return Ok(None);
        }
        running = running.saturating_add(u64::from(chunk.uncompressed_size));
    }
    let total_planned = running;
    let mut positional = vec![false; chunks.len()];

    let meta = match std::fs::symlink_metadata(path) {
        Ok(meta) if meta.file_type().is_file() => meta,
        _ => {
            return Ok(Some(Sha1Probe {
                whole_matches: false,
                positional,
                hashed_bytes: 0,
            }));
        }
    };
    let file_len = meta.len();
    let Some(mut f) = open_regular_readonly(path) else {
        return Ok(Some(Sha1Probe {
            whole_matches: false,
            positional,
            hashed_bytes: 0,
        }));
    };

    let unidentified = [0u8; 20];
    let mut whole_hasher = Sha1::new();
    let mut buf = vec![0u8; HASH_READ_BUFFER];
    let mut hashed_bytes = 0u64;
    let mut read_failed = false;
    for (idx, chunk) in chunks.iter().enumerate() {
        if read_failed {
            break;
        }
        let mut chunk_hasher = Sha1::new();
        let mut remaining = u64::from(chunk.uncompressed_size);
        let mut chunk_ok = true;
        while remaining > 0 {
            if cancel_requested(cancel) {
                return Err(());
            }
            let want = remaining.min(buf.len() as u64) as usize;
            match f.read(&mut buf[..want]) {
                Ok(0) | Err(_) => {
                    chunk_ok = false;
                    read_failed = true;
                    break;
                }
                Ok(n) => {
                    if sha_content.is_some() {
                        whole_hasher.update(&buf[..n]);
                    }
                    chunk_hasher.update(&buf[..n]);
                    hashed_bytes = hashed_bytes.saturating_add(n as u64);
                    if let Some(cb) = progress {
                        cb(n as u64);
                    }
                    remaining -= n as u64;
                }
            }
        }
        if chunk_ok && chunk.id.0 != unidentified {
            positional[idx] = <[u8; 20]>::from(chunk_hasher.finalize()) == chunk.id.0;
        }
    }

    let whole_matches = !read_failed
        && file_len == expected_size
        && total_planned == expected_size
        && match sha_content {
            Some(expected) => <[u8; 20]>::from(whole_hasher.finalize()) == *expected,
            None => positional.iter().all(|&matched| matched),
        };
    Ok(Some(Sha1Probe {
        whole_matches,
        positional,
        hashed_bytes,
    }))
}

/// Stream-verify an open output file `[0..file_size)` against `expected_sha`.
pub fn verify_open_file_sha1(
    file: &File,
    file_size: u64,
    expected_sha: &[u8; 20],
) -> io::Result<bool> {
    verify_open_file_sha1_cancellable(file, file_size, expected_sha, None)
}

/// Cancellable core of [`verify_open_file_sha1`]: checks `cancel` before
/// every `pread_exact`; cancellation yields `ErrorKind::Interrupted`.
pub(crate) fn verify_open_file_sha1_cancellable(
    file: &File,
    file_size: u64,
    expected_sha: &[u8; 20],
    cancel: Option<&CancellationToken>,
) -> io::Result<bool> {
    let mut hasher = Sha1::new();
    let mut buf = vec![0u8; HASH_READ_BUFFER];
    let mut pos = 0u64;
    while pos < file_size {
        if cancel_requested(cancel) {
            return Err(cancelled_error());
        }
        let want = (file_size - pos).min(buf.len() as u64) as usize;
        pread_exact(file, &mut buf[..want], pos)?;
        hasher.update(&buf[..want]);
        pos += want as u64;
    }
    let actual: [u8; 20] = hasher.finalize().into();
    Ok(actual == *expected_sha)
}

pub fn pread_exact(file: &File, buf: &mut [u8], offset: u64) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::FileExt;
        file.read_exact_at(buf, offset)
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::FileExt;
        let mut total = 0;
        while total < buf.len() {
            let n = file.seek_read(&mut buf[total..], offset + total as u64)?;
            if n == 0 {
                return Err(io::Error::new(
                    io::ErrorKind::UnexpectedEof,
                    "failed to fill buffer",
                ));
            }
            total += n;
        }
        Ok(())
    }
    #[cfg(not(any(unix, windows)))]
    compile_error!("pread_exact requires unix or windows");
}

pub fn pwrite_all(file: &File, buf: &[u8], offset: u64) -> io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::FileExt;
        file.write_all_at(buf, offset)
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::FileExt;
        let mut total = 0;
        while total < buf.len() {
            let n = file.seek_write(&buf[total..], offset + total as u64)?;
            if n == 0 {
                return Err(io::Error::new(
                    io::ErrorKind::WriteZero,
                    "failed to write whole buffer",
                ));
            }
            total += n;
        }
        Ok(())
    }
    #[cfg(not(any(unix, windows)))]
    compile_error!("pwrite_all requires unix or windows");
}

#[derive(Copy, Clone, Eq, PartialEq, Debug)]
pub enum SymlinkOutcome {
    Created,
    Unchanged,
    Skipped,
}

#[cfg(unix)]
pub fn create_symlink(
    install_dir: &Path,
    path: &Path,
    target: Option<&str>,
) -> io::Result<SymlinkOutcome> {
    let rel_parent = path
        .parent()
        .unwrap_or(install_dir)
        .strip_prefix(install_dir)
        .map_err(|_| {
            io::Error::new(
                io::ErrorKind::PermissionDenied,
                "symlink outside installation",
            )
        })?;
    ensure_contained_dir(install_dir, rel_parent)?;
    create_symlink_scoped(path, target, rel_parent.components().count() as isize)
}

/// The caller holds a verified parent directory handle for `path`.
#[cfg(unix)]
pub(crate) fn create_symlink_scoped(
    path: &Path,
    target: Option<&str>,
    mut depth: isize,
) -> io::Result<SymlinkOutcome> {
    let Some(raw_target) = target else {
        return Ok(SymlinkOutcome::Skipped);
    };
    let norm_target = raw_target.replace('\\', "/");
    if norm_target.is_empty() || norm_target.starts_with('/') {
        return Ok(SymlinkOutcome::Skipped);
    }
    for comp in Path::new(&norm_target).components() {
        match comp {
            Component::ParentDir => depth -= 1,
            Component::Normal(_) => depth += 1,
            Component::CurDir => {}
            Component::RootDir | Component::Prefix(_) => return Ok(SymlinkOutcome::Skipped),
        }
        if depth < 0 {
            return Ok(SymlinkOutcome::Skipped);
        }
    }

    if let Ok(meta) = std::fs::symlink_metadata(path) {
        if meta.file_type().is_symlink() {
            if let Ok(cur) = std::fs::read_link(path) {
                if cur.to_string_lossy() == norm_target {
                    return Ok(SymlinkOutcome::Unchanged);
                }
            }
            std::fs::remove_file(path)?;
        } else if meta.is_dir() {
            // Never recursively delete a directory to make room for a
            // symlink: a manifest symlink entry colliding with a
            // pre-existing non-empty directory must refuse, not wipe it.
            // An empty directory is safe to replace.
            let mut entries = std::fs::read_dir(path)?;
            if entries.next().is_some() {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!(
                        "refusing to replace non-empty directory with symlink: {}",
                        path.display()
                    ),
                ));
            }
            std::fs::remove_dir(path)?;
        } else {
            std::fs::remove_file(path)?;
        }
    }
    std::os::unix::fs::symlink(&norm_target, path)?;
    Ok(SymlinkOutcome::Created)
}

#[cfg(not(unix))]
pub fn create_symlink(
    _install_dir: &Path,
    _path: &Path,
    _target: Option<&str>,
) -> io::Result<SymlinkOutcome> {
    Ok(SymlinkOutcome::Skipped)
}

#[cfg(not(unix))]
pub(crate) fn create_symlink_scoped(
    _path: &Path,
    _target: Option<&str>,
    _depth: isize,
) -> io::Result<SymlinkOutcome> {
    Ok(SymlinkOutcome::Skipped)
}

/// Read a staging `.idx` sidecar containing 4-byte LE `u32` chunk indices
/// written to `.part` before crash/cancel. Truncates nothing; ignores trailing
/// partial bytes cleanly.
pub fn load_chunk_idx(idx_path: &Path) -> Option<HashSet<usize>> {
    let bytes = std::fs::read(idx_path).ok()?;
    let mut set = HashSet::with_capacity(bytes.len() / 4);
    for chunk in bytes.as_chunks::<4>().0 {
        let idx = u32::from_le_bytes(*chunk) as usize;
        set.insert(idx);
    }
    Some(set)
}

pub fn remove_stale_symlink(path: &Path) -> io::Result<()> {
    match std::fs::symlink_metadata(path) {
        Ok(meta) if meta.file_type().is_symlink() => std::fs::remove_file(path),
        _ => Ok(()),
    }
}

#[cfg(unix)]
pub fn reconcile_executable(path: &Path, flags: DepotFileFlags) -> io::Result<bool> {
    use std::os::unix::fs::PermissionsExt;
    let Some(file) = open_regular_readonly(path) else {
        return Ok(false);
    };
    let meta = file.metadata()?;
    let want_exec = flags.is_executable();
    let mode = meta.permissions().mode();
    let has_exec = mode & 0o111 != 0;
    if want_exec == has_exec {
        return Ok(false);
    }
    let new_mode = if want_exec {
        mode | 0o111
    } else {
        mode & !0o111
    };
    use std::os::unix::fs::MetadataExt;
    if meta.nlink() != 1 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "refusing chmod of a shared hard-linked inode",
        ));
    }
    let mut perms = meta.permissions();
    perms.set_mode(new_mode);
    file.set_permissions(perms)?;
    file.sync_all()?;
    Ok(true)
}

#[cfg(not(unix))]
pub fn reconcile_executable(_path: &Path, _flags: DepotFileFlags) -> io::Result<bool> {
    Ok(false)
}

pub(crate) fn sync_and_rename(src: &Path, dst: &Path) -> io::Result<()> {
    // Durability: journal records claiming `file_completed` are fsync'd, so
    // the staged file's data must reach disk before the rename that makes
    // it visible — otherwise a power loss after the journal sync can leave
    // the destination missing/torn at the right size while the journal
    // durably claims completion (and the size-only journal skip trusts
    // it). Sync the file before rename, then the parent directory after.
    crate::install_root::open_private(src, std::fs::OpenOptions::new().read(true))?.sync_all()?;
    let result: io::Result<()> = {
        #[cfg(unix)]
        {
            // rename(2) atomically replaces an existing destination: concurrent
            // depots committing the same filename (e.g. OS-variant depots with
            // overlapping file sets) never observe a missing-file window, and a
            // crash mid-commit leaves either the old or the new file, not none.
            std::fs::rename(src, dst)
        }
        #[cfg(not(unix))]
        {
            if std::fs::symlink_metadata(dst).is_ok() {
                #[cfg(windows)]
                {
                    if let Ok(meta) = std::fs::metadata(dst) {
                        let mut perms = meta.permissions();
                        #[allow(clippy::permissions_set_readonly_false)]
                        if perms.readonly() {
                            perms.set_readonly(false);
                            let _ = std::fs::set_permissions(dst, perms);
                        }
                    }
                }
                std::fs::remove_file(dst)?;
            }
            std::fs::rename(src, dst)
        }
    };
    if result.is_ok() {
        if let Some(parent) = dst.parent() {
            // Best-effort: some filesystems/platforms refuse directory fsync.
            let _ = std::fs::File::open(parent).map(|d| d.sync_all());
        }
    }
    result
}

pub fn replace_file(src: &Path, dst: &Path) -> io::Result<()> {
    if let Some(parent) = dst.parent() {
        std::fs::create_dir_all(parent)?;
    }
    sync_and_rename(src, dst)
}

/// Like `replace_file`, enforcing parent-directory symlink containment under
/// `install_dir` for relative path `rel`.
pub fn replace_file_in(install_dir: &Path, rel: &Path, src: &Path, dst: &Path) -> io::Result<()> {
    if let Some(rel_parent) = rel.parent() {
        ensure_contained_dir(install_dir, rel_parent)?;
    }
    sync_and_rename(src, dst)
}

pub fn metadata_mtime_ns(meta: &std::fs::Metadata) -> Option<u128> {
    meta.modified()
        .ok()
        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
}

pub fn file_mtime_ns(path: &Path) -> Option<u128> {
    let meta = std::fs::symlink_metadata(path).ok()?;
    metadata_mtime_ns(&meta)
}

/// Remove files present in `old_manifests` (`(depot_id, old_manifest)`) that
/// are absent from `keep_files` (the union of all depots' new manifests in the
/// job), then prune empty parent directories bottom-up.
pub fn prune_removed_files(
    install_dir: &Path,
    old_manifests: &[(u32, DepotManifest)],
    keep_files: &HashSet<PathBuf>,
) -> Vec<(u32, String)> {
    crate::install_root::InstallRoot::open(install_dir)
        .and_then(|root| prune_removed_files_in(&root, old_manifests, keep_files))
        .unwrap_or_default()
}

/// Files `prune_removed_files_in` would remove: present in `old_manifests`,
/// absent from `keep_files`, and not aliasing a retained (kept) identity.
/// Pure computation over directory entries — deletes nothing.
pub(crate) fn candidate_removals(
    root: &crate::install_root::InstallRoot,
    old_manifests: &[(u32, DepotManifest)],
    keep_files: &HashSet<PathBuf>,
) -> io::Result<Vec<(u32, PathBuf)>> {
    let mut retained = HashSet::new();
    for rel in keep_files {
        match root.content(rel, false) {
            Ok(path) => {
                retained.insert(path.identity()?);
            }
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
                ) => {}
            Err(e) => return Err(e),
        }
    }
    let mut candidates = Vec::new();
    let mut seen_paths: HashSet<PathBuf> = HashSet::new();

    for (depot_id, old) in old_manifests {
        for f in &old.files {
            let Ok(rel) = sanitize_rel_path(&f.filename) else {
                continue;
            };
            if keep_files.contains(&rel) || !seen_paths.insert(rel.clone()) {
                continue;
            }
            let path = match root.content(&rel, false) {
                Ok(path) => path,
                // No stale child can exist below a missing/non-directory parent.
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
                    ) =>
                {
                    continue
                }
                Err(e) => return Err(e),
            };
            if retained.contains(&path.identity()?) {
                continue;
            }
            candidates.push((*depot_id, rel));
        }
    }

    Ok(candidates)
}

pub(crate) fn prune_removed_files_in(
    root: &crate::install_root::InstallRoot,
    old_manifests: &[(u32, DepotManifest)],
    keep_files: &HashSet<PathBuf>,
) -> io::Result<Vec<(u32, String)>> {
    let candidates = candidate_removals(root, old_manifests, keep_files)?;
    // Retained identities again for the empty-dir phase below.
    let mut retained = HashSet::new();
    for rel in keep_files {
        match root.content(rel, false) {
            Ok(path) => {
                retained.insert(path.identity()?);
            }
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
                ) => {}
            Err(e) => return Err(e),
        }
    }
    let mut removed = Vec::new();
    let mut candidate_dirs: Vec<PathBuf> = Vec::new();

    for (depot_id, rel) in &candidates {
        let path = match root.content(rel, false) {
            Ok(path) => path,
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
                ) =>
            {
                continue
            }
            Err(e) => return Err(e),
        };
        match std::fs::symlink_metadata(path.path()) {
            Ok(meta) => {
                let result = if meta.is_dir() {
                    std::fs::remove_dir(path.path())
                } else {
                    std::fs::remove_file(path.path())
                };
                match result {
                    Ok(()) => {
                        path.sync_parent()?;
                        removed.push((*depot_id, rel.to_string_lossy().replace('\\', "/")));
                    }
                    Err(e) if e.kind() == io::ErrorKind::DirectoryNotEmpty => {}
                    Err(e) => return Err(e),
                }
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(e),
        }
        let mut cur = rel.parent();
        while let Some(d) = cur {
            if d.as_os_str().is_empty() {
                break;
            }
            candidate_dirs.push(d.to_path_buf());
            cur = d.parent();
        }
    }

    candidate_dirs.sort_by_key(|d| std::cmp::Reverse(d.as_os_str().len()));
    candidate_dirs.dedup();
    for dir in candidate_dirs {
        if keep_files.contains(&dir) {
            continue;
        }
        if let Ok(path) = root.content(&dir, false) {
            if !retained.contains(&path.identity()?) && std::fs::remove_dir(path.path()).is_ok() {
                path.sync_parent()?;
            }
        }
    }

    Ok(removed)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitize_rejects_reserved_engine_namespaces() {
        // A manifest entry must never land on the engine's own state.
        assert!(sanitize_rel_path(".omega/journal.log").is_err());
        assert!(sanitize_rel_path("./.omega/journal.log").is_err());
        assert!(sanitize_rel_path(".//.DepotDownloader/depot.json").is_err());
        assert!(sanitize_rel_path(".omega/job.json").is_err());
        assert!(sanitize_rel_path(".DepotDownloader/depot.json").is_err());
        assert!(sanitize_rel_path(".depotdownloader/manifests/x.manifest").is_err());
        assert!(sanitize_rel_path("game/.omega2/file.bin").is_ok());
        assert!(sanitize_rel_path("game/bin/game.exe").is_ok());
    }

    #[cfg(unix)]
    #[test]
    fn ensure_contained_dir_blocks_external_symlinks_and_allows_internal_links() {
        let dir = tempfile::tempdir().unwrap();
        let install = dir.path().join("install");
        let outside = dir.path().join("outside");
        std::fs::create_dir_all(&install).unwrap();
        std::fs::create_dir_all(&outside).unwrap();

        // Pre-existing external directory symlink: must be refused before creating subdirs.
        std::os::unix::fs::symlink(&outside, install.join("assets")).unwrap();
        let err = ensure_contained_dir(&install, Path::new("assets/sub")).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::PermissionDenied);
        assert!(!outside.join("sub").exists());

        // Pruning stale files must also refuse traversing into outside/.
        std::fs::write(outside.join("precious.txt"), b"keep").unwrap();
        let old = DepotManifest::new(vec![ManifestFile::new("assets/precious.txt".into(), 4)]);
        let removed = prune_removed_files(&install, &[(1, old)], &HashSet::new());
        assert!(removed.is_empty());
        assert!(outside.join("precious.txt").exists());

        // Intra-depot symlink (`lib -> lib64`) stays within install and is allowed.
        std::fs::create_dir_all(install.join("lib64")).unwrap();
        std::os::unix::fs::symlink("lib64", install.join("lib")).unwrap();
        ensure_contained_dir(&install, Path::new("lib/plugins")).unwrap();
        assert!(install.join("lib64/plugins").is_dir());
    }

    #[cfg(unix)]
    #[test]
    fn symlinks_normalize_skip_unchanged_and_contain() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        let sub = root.join("bin");
        std::fs::create_dir_all(&sub).unwrap();
        let link_path = sub.join("libfoo.so");

        // Backslash target normalized + created.
        let r1 = create_symlink(root, &link_path, Some("sub\\libfoo.so.1")).unwrap();
        assert_eq!(r1, SymlinkOutcome::Created);
        assert_eq!(
            std::fs::read_link(&link_path).unwrap().to_str().unwrap(),
            "sub/libfoo.so.1"
        );

        // Second pass skips unchanged symlink.
        let r2 = create_symlink(root, &link_path, Some("sub/libfoo.so.1")).unwrap();
        assert_eq!(r2, SymlinkOutcome::Unchanged);

        // Escaping install_dir via .. or absolute target is refused.
        let esc = create_symlink(root, &link_path, Some("../../etc/passwd")).unwrap();
        assert_eq!(esc, SymlinkOutcome::Skipped);
        let abs = create_symlink(root, &link_path, Some("/etc/passwd")).unwrap();
        assert_eq!(abs, SymlinkOutcome::Skipped);
    }

    fn chunk_for(data: &[u8]) -> ManifestChunk {
        ManifestChunk::new(
            ChunkId(<[u8; 20]>::from(Sha1::digest(data))),
            0,
            data.len() as u32,
        )
    }

    #[test]
    fn probe_single_pass_whole_and_positional() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("f.bin");
        let a = b"aaaa";
        let b = b"bbbb";
        let c = b"cccc";
        // Middle chunk corrupted on disk; whole content apart from that.
        std::fs::write(&path, b"aaaaxxxxcccc").unwrap();
        let chunks = vec![chunk_for(a), chunk_for(b), chunk_for(c)];
        let offsets = vec![0, 4, 8];
        let whole_sha: [u8; 20] = Sha1::digest(b"aaaabbbbcccc").into();
        let probe = probe_file_sha1(&path, 12, Some(&whole_sha), &chunks, &offsets).unwrap();
        assert!(!probe.whole_matches);
        assert_eq!(probe.positional, vec![true, false, true]);
        assert_eq!(probe.hashed_bytes, 12);

        // Intact file: whole digest and every chunk match.
        std::fs::write(&path, b"aaaabbbbcccc").unwrap();
        let probe = probe_file_sha1(&path, 12, Some(&whole_sha), &chunks, &offsets).unwrap();
        assert!(probe.whole_matches);
        assert_eq!(probe.positional, vec![true, true, true]);
        assert_eq!(probe.hashed_bytes, 12);

        // A full set of chunk digests suffices even without a whole-file SHA.
        assert!(probe_file_sha1(&path, 12, Some(&whole_sha), &chunks, &[0, 8, 16]).is_none());
        assert!(
            probe_file_sha1(&path, 12, None, &chunks, &offsets)
                .unwrap()
                .whole_matches
        );
        // Missing file: definitive all-false probe, 0 bytes hashed.
        let missing = dir.path().join("missing.bin");
        let probe = probe_file_sha1(&missing, 12, Some(&whole_sha), &chunks, &offsets).unwrap();
        assert!(!probe.whole_matches);
        assert_eq!(probe.positional, vec![false, false, false]);
        assert_eq!(probe.hashed_bytes, 0);
    }

    #[test]
    fn plan_reuse_trusts_positional_hint() {
        let dir = tempfile::tempdir().unwrap();
        let dest = dir.path().join("f.bin");
        // On-disk bytes do NOT hash to the chunk IDs; a trusted hint must
        // still produce CopyFrom (the probe verified these bytes earlier,
        // and the assembled-file SHA-1 gate remains authoritative).
        std::fs::write(&dest, b"xxxxxxxx").unwrap();
        let staging = dir.path().join("f.part");
        std::fs::write(&staging, b"").unwrap();
        let out = File::open(&staging).unwrap();
        let chunks = vec![chunk_for(b"aaaa"), chunk_for(b"bbbb")];
        let offsets = vec![0, 4];
        let cas = Cas::new();
        let plan = plan_file_reuse(&ReuseRequest {
            out: Some(&out),
            out_len: 0,
            dest_path: &dest,
            output_path: &staging,
            install_dir: dir.path(),
            cas: &cas,
            chunks: &chunks,
            offsets: &offsets,
            in_place_hint: None,
            dest_positional_hint: Some(&[true, false]),
            max_open_sources: None,
        });
        assert!(matches!(plan.plan[0], ChunkSource::CopyFrom { .. }));
        assert_eq!(plan.plan[1], ChunkSource::Fetch);
        // Trusting the positional hint avoids opening dest during planning.
        assert_eq!(plan.sources.peak_open_handles(), 0);
    }

    #[test]
    fn plan_reuse_readonly_without_out_file() {
        let dir = tempfile::tempdir().unwrap();
        let dest = dir.path().join("f.bin");
        std::fs::write(&dest, b"aaaabbbb").unwrap();
        let staging = dir.path().join("f.part");
        let chunks = vec![chunk_for(b"aaaa"), chunk_for(b"bbbb")];
        let offsets = vec![0, 4];
        let cas = Cas::new();
        let plan = plan_file_reuse(&ReuseRequest {
            out: None,
            out_len: 0,
            dest_path: &dest,
            output_path: &staging,
            install_dir: dir.path(),
            cas: &cas,
            chunks: &chunks,
            offsets: &offsets,
            in_place_hint: None,
            dest_positional_hint: None,
            max_open_sources: None,
        });
        // Destination-positional reuse still plans from dest_path reads;
        // no staging file is created.
        assert!(matches!(plan.plan[0], ChunkSource::CopyFrom { .. }));
        assert!(matches!(plan.plan[1], ChunkSource::CopyFrom { .. }));
        assert!(!staging.exists());
    }

    #[test]
    fn cancellable_cores_honor_pre_cancelled_token() {
        let dir = tempfile::tempdir().unwrap();
        let dest = dir.path().join("f.bin");
        std::fs::write(&dest, b"aaaabbbb").unwrap();
        let chunks = vec![chunk_for(b"aaaa"), chunk_for(b"bbbb")];
        let offsets = vec![0, 4];
        let whole_sha: [u8; 20] = Sha1::digest(b"aaaabbbb").into();
        let cancel = CancellationToken::new();
        cancel.cancel();

        assert!(probe_file_sha1_cancellable(
            &dest,
            8,
            Some(&whole_sha),
            &chunks,
            &offsets,
            Some(&cancel),
            None,
        )
        .is_err());
        assert!(verify_file_sha1_counted_cancellable(
            &dest,
            8,
            Some(&whole_sha),
            Some(&cancel),
            None
        )
        .is_err());
        let f = File::open(&dest).unwrap();
        let err = verify_open_file_sha1_cancellable(&f, 8, &whole_sha, Some(&cancel)).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::Interrupted);

        let root = crate::install_root::InstallRoot::open(dir.path()).unwrap();
        let cas = Cas::new();
        let req = ReuseRequest {
            out: None,
            out_len: 0,
            dest_path: &dest,
            output_path: &dest,
            install_dir: dir.path(),
            cas: &cas,
            chunks: &chunks,
            offsets: &offsets,
            in_place_hint: None,
            dest_positional_hint: None,
            max_open_sources: None,
        };
        match plan_file_reuse_in(&req, &root, Some(&cancel)) {
            Err(e) => assert_eq!(e.kind(), io::ErrorKind::Interrupted),
            Ok(_) => panic!("pre-cancelled planning must fail"),
        }
    }

    fn multi_run_fixture(dir: &Path) -> (Vec<ManifestChunk>, Vec<u64>, Vec<u8>, PathBuf, PathBuf) {
        let src_a = dir.join("a.bin");
        let src_b = dir.join("b.bin");
        std::fs::write(&src_a, b"0123456789ABCDEF").unwrap();
        std::fs::write(&src_b, b"wxyz").unwrap();
        // Interleaved chunks: A[2..6], B[1..4] (whole file), A[6..10].
        let chunks = vec![chunk_for(b"2345"), chunk_for(b"xyz"), chunk_for(b"6789")];
        let offsets = vec![0, 4, 7];
        let expected = b"2345xyz6789".to_vec();
        (chunks, offsets, expected, src_a, src_b)
    }

    fn multi_run_plan(src_a: &Path, src_b: &Path) -> ReusePlan {
        let mut sources = ReuseSourcePool::new(4);
        let ia = sources.register_direct(src_a.to_path_buf());
        let ib = sources.register_direct(src_b.to_path_buf());
        ReusePlan {
            plan: vec![
                ChunkSource::CopyFrom {
                    source: ia,
                    src_offset: 2,
                },
                ChunkSource::CopyFrom {
                    source: ib,
                    src_offset: 1,
                },
                ChunkSource::CopyFrom {
                    source: ia,
                    src_offset: 6,
                },
            ],
            sources,
        }
    }

    #[test]
    fn copy_coalesced_multi_run_assembles_expected_bytes() {
        let dir = tempfile::tempdir().unwrap();
        let (chunks, offsets, expected, src_a, src_b) = multi_run_fixture(dir.path());
        let out_path = dir.path().join("out.bin");
        let out = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(true)
            .open(&out_path)
            .unwrap();
        out.set_len(expected.len() as u64).unwrap();
        let mut reuse = multi_run_plan(&src_a, &src_b);
        let copied = copy_coalesced_runs(&mut reuse, &out, &chunks, &offsets).unwrap();
        assert_eq!(copied, expected.len() as u64);
        drop(out);
        assert_eq!(std::fs::read(&out_path).unwrap(), expected);
    }

    #[test]
    fn copy_run_fallback_parity_with_coalesced_copy() {
        let dir = tempfile::tempdir().unwrap();
        let (chunks, offsets, expected, src_a, src_b) = multi_run_fixture(dir.path());
        // Fast path (copy_file_range on Linux) via the pub wrapper.
        let out_fast_path = dir.path().join("out_fast.bin");
        let out_fast = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(true)
            .open(&out_fast_path)
            .unwrap();
        out_fast.set_len(expected.len() as u64).unwrap();
        let mut reuse = multi_run_plan(&src_a, &src_b);
        copy_coalesced_runs(&mut reuse, &out_fast, &chunks, &offsets).unwrap();
        drop(out_fast);

        // Direct fallback helper, one chunk slice at a time.
        let out_fb_path = dir.path().join("out_fb.bin");
        let out_fb = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(true)
            .open(&out_fb_path)
            .unwrap();
        out_fb.set_len(expected.len() as u64).unwrap();
        let file_a = File::open(&src_a).unwrap();
        let file_b = File::open(&src_b).unwrap();
        let mut buf: Option<Vec<u8>> = None;
        copy_run_fallback(&file_a, 2, &out_fb, 0, 4, &mut buf, 8, None).unwrap();
        copy_run_fallback(&file_b, 1, &out_fb, 4, 3, &mut buf, 8, None).unwrap();
        copy_run_fallback(&file_a, 6, &out_fb, 7, 4, &mut buf, 8, None).unwrap();
        drop(out_fb);

        assert_eq!(std::fs::read(&out_fast_path).unwrap(), expected);
        assert_eq!(std::fs::read(&out_fb_path).unwrap(), expected);
    }

    #[test]
    fn copy_beyond_source_eof_is_unexpected_eof() {
        let dir = tempfile::tempdir().unwrap();
        let src = dir.path().join("short.bin");
        std::fs::write(&src, b"tiny").unwrap();
        let out_path = dir.path().join("out.bin");
        let out = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(true)
            .open(&out_path)
            .unwrap();
        out.set_len(10).unwrap();
        let chunks = vec![chunk_for(b"0123456789")];
        let offsets = vec![0];
        let mut sources = ReuseSourcePool::new(2);
        let idx = sources.register_direct(src.clone());
        let mut reuse = ReusePlan {
            plan: vec![ChunkSource::CopyFrom {
                source: idx,
                src_offset: 0,
            }],
            sources,
        };
        let err = copy_coalesced_runs(&mut reuse, &out, &chunks, &offsets).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::UnexpectedEof);
    }

    #[test]
    fn probe_cancellable_interrupts_mid_hash() {
        use std::sync::mpsc;
        use std::time::{Duration, Instant};

        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("big.bin");
        let size: u64 = 256 * 1024 * 1024;
        {
            let f = File::create(&path).unwrap();
            f.set_len(size).unwrap();
        }
        // Expected whole-file SHA-1 of `size` zero bytes, streamed.
        let mut hasher = Sha1::new();
        let zeros = [0u8; 1 << 20];
        let mut remaining = size;
        while remaining > 0 {
            let n = remaining.min(zeros.len() as u64) as usize;
            hasher.update(&zeros[..n]);
            remaining -= n as u64;
        }
        let sha: [u8; 20] = hasher.finalize().into();
        let chunks = vec![ManifestChunk::new(
            ChunkId(sha),
            0,
            u32::try_from(size).unwrap(),
        )];
        let offsets = vec![0];

        // Calibrate: the uninterrupted probe takes measurably long.
        let t0 = Instant::now();
        let probe = probe_file_sha1(&path, size, Some(&sha), &chunks, &offsets).unwrap();
        assert!(probe.whole_matches);
        let uninterrupted = t0.elapsed();
        assert!(
            uninterrupted > Duration::from_millis(20),
            "probe finished too fast to test mid-loop cancel: {uninterrupted:?}"
        );

        let cancel = CancellationToken::new();
        let (tx, rx) = mpsc::channel();
        let thread = {
            let path = path.clone();
            let chunks = chunks.clone();
            let offsets = offsets.clone();
            let cancel = cancel.clone();
            std::thread::spawn(move || {
                let interrupted = probe_file_sha1_cancellable(
                    &path,
                    size,
                    Some(&sha),
                    &chunks,
                    &offsets,
                    Some(&cancel),
                    None,
                )
                .is_err();
                let _ = tx.send(interrupted);
            })
        };
        std::thread::sleep(Duration::from_millis(20));
        let cancel_at = Instant::now();
        cancel.cancel();
        let interrupted = rx
            .recv_timeout(Duration::from_secs(10))
            .expect("probe thread must report within 10s");
        thread.join().unwrap();
        assert!(interrupted, "probe must return Err(()) on cancel");
        assert!(
            cancel_at.elapsed() < uninterrupted,
            "cancelled probe took {:?}, not faster than uninterrupted {:?}",
            cancel_at.elapsed(),
            uninterrupted
        );
    }

    #[test]
    fn copy_coalesced_cancellable_interrupts_mid_copy() {
        use std::sync::mpsc;
        use std::time::Duration;

        let dir = tempfile::tempdir().unwrap();
        // Sparse 512 MiB source/dest: copy_file_range of 512 MiB cannot
        // finish within the 20ms pre-cancel delay on any realistic fs.
        let src_path = dir.path().join("src.bin");
        let size: u64 = 512 * 1024 * 1024;
        File::create(&src_path).unwrap().set_len(size).unwrap();
        let out_path = dir.path().join("out.bin");
        let out = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(true)
            .open(&out_path)
            .unwrap();
        out.set_len(size).unwrap();

        let chunk_len: u32 = 4 * 1024 * 1024;
        let n_chunks = (size / u64::from(chunk_len)) as usize;
        let chunks: Vec<ManifestChunk> = (0..n_chunks)
            .map(|i| ManifestChunk::new(ChunkId([(i % 251) as u8; 20]), 0, chunk_len))
            .collect();
        let offsets: Vec<u64> = (0..n_chunks as u64)
            .map(|i| i * u64::from(chunk_len))
            .collect();
        let mut sources = ReuseSourcePool::new(4);
        let idx = sources.register_direct(src_path.clone());
        let mut reuse = ReusePlan {
            plan: (0..n_chunks)
                .map(|i| ChunkSource::CopyFrom {
                    source: idx,
                    src_offset: i as u64 * u64::from(chunk_len),
                })
                .collect(),
            sources,
        };

        let cancel = CancellationToken::new();
        let (tx, rx) = mpsc::channel();
        let thread = {
            let cancel = cancel.clone();
            std::thread::spawn(move || {
                let result = copy_coalesced_runs_in(
                    &mut reuse,
                    &out,
                    &chunks,
                    &offsets,
                    None,
                    Some(&cancel),
                );
                let kind = result.err().map(|e| e.kind());
                let _ = tx.send(kind);
            })
        };
        std::thread::sleep(Duration::from_millis(20));
        cancel.cancel();
        let kind = rx
            .recv_timeout(Duration::from_secs(10))
            .expect("copy thread must report within 10s");
        thread.join().unwrap();
        assert_eq!(
            kind,
            Some(io::ErrorKind::Interrupted),
            "mid-copy cancel must surface Interrupted"
        );
    }

    #[test]
    fn probe_progress_callback_fires_before_cancel_abort() {
        use std::sync::atomic::{AtomicU64, Ordering};

        let dir = tempfile::tempdir().unwrap();
        let dest = dir.path().join("f.bin");
        let data = vec![0xCDu8; 3 * 1024 * 1024];
        std::fs::write(&dest, &data).unwrap();
        let sha: [u8; 20] = Sha1::digest(&data).into();
        let chunks = vec![ManifestChunk::new(ChunkId(sha), 0, data.len() as u32)];
        let offsets = vec![0];

        // The callback cancels the token on its first invocation: the
        // probe must abort with Err on the next buffer check, having
        // already fired at least once (no panic, no hang).
        let cancel = CancellationToken::new();
        let calls = std::sync::Arc::new(AtomicU64::new(0));
        let cancel_cb = cancel.clone();
        let calls_cb = calls.clone();
        let cb = move |_delta: u64| {
            calls_cb.fetch_add(1, Ordering::Relaxed);
            cancel_cb.cancel();
        };
        let result = probe_file_sha1_cancellable(
            &dest,
            data.len() as u64,
            Some(&sha),
            &chunks,
            &offsets,
            Some(&cancel),
            Some(&cb),
        );
        assert!(result.is_err(), "probe must abort once callback cancels");
        assert!(
            calls.load(Ordering::Relaxed) >= 1,
            "callback must fire at least once before the abort"
        );
    }

    #[test]
    fn probe_progress_callback_sums_to_hashed_bytes() {
        use std::sync::atomic::{AtomicU64, Ordering};

        let dir = tempfile::tempdir().unwrap();
        let dest = dir.path().join("f.bin");
        let data = vec![0xABu8; 3 * 1024 * 1024];
        std::fs::write(&dest, &data).unwrap();
        let sha: [u8; 20] = Sha1::digest(&data).into();
        let chunks = vec![ManifestChunk::new(ChunkId(sha), 0, data.len() as u32)];
        let offsets = vec![0];

        let reported = std::sync::Arc::new(AtomicU64::new(0));
        let calls = std::sync::Arc::new(AtomicU64::new(0));
        let (rep2, calls2) = (reported.clone(), calls.clone());
        let cb = move |n: u64| {
            rep2.fetch_add(n, Ordering::Relaxed);
            calls2.fetch_add(1, Ordering::Relaxed);
        };
        let probe = probe_file_sha1_cancellable(
            &dest,
            data.len() as u64,
            Some(&sha),
            &chunks,
            &offsets,
            None,
            Some(&cb),
        )
        .unwrap()
        .unwrap();
        assert!(probe.whole_matches);
        assert_eq!(probe.hashed_bytes, data.len() as u64);
        assert_eq!(reported.load(Ordering::Relaxed), probe.hashed_bytes);
        assert!(
            calls.load(Ordering::Relaxed) > 1,
            "expected per-buffer callbacks for a 3 MiB file"
        );

        let reported2 = std::sync::Arc::new(AtomicU64::new(0));
        let rep3 = reported2.clone();
        let cb2 = move |n: u64| {
            rep3.fetch_add(n, Ordering::Relaxed);
        };
        let (matched, hashed) = verify_file_sha1_counted_cancellable(
            &dest,
            data.len() as u64,
            Some(&sha),
            None,
            Some(&cb2),
        )
        .unwrap();
        assert!(matched);
        assert_eq!(hashed, data.len() as u64);
        assert_eq!(reported2.load(Ordering::Relaxed), hashed);
    }

    #[test]
    fn copy_coalesced_runs_pre_cancelled_leaves_dest_unchanged() {
        let dir = tempfile::tempdir().unwrap();
        let dest = dir.path().join("f.bin");
        std::fs::write(&dest, b"aaaa").unwrap();
        let staging = dir.path().join("f.part");
        std::fs::write(&staging, b"ZZZZ").unwrap();
        let out = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(&staging)
            .unwrap();
        let chunks = vec![chunk_for(b"aaaa")];
        let offsets = vec![0];
        let cas = Cas::new();
        let mut reuse = plan_file_reuse(&ReuseRequest {
            out: Some(&out),
            out_len: 4,
            dest_path: &dest,
            output_path: &staging,
            install_dir: dir.path(),
            cas: &cas,
            chunks: &chunks,
            offsets: &offsets,
            in_place_hint: None,
            dest_positional_hint: Some(&[true]),
            max_open_sources: None,
        });
        assert!(matches!(reuse.plan[0], ChunkSource::CopyFrom { .. }));
        let cancel = CancellationToken::new();
        cancel.cancel();
        let err = copy_coalesced_runs_in(&mut reuse, &out, &chunks, &offsets, None, Some(&cancel))
            .unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::Interrupted);
        drop(out);
        assert_eq!(std::fs::read(&staging).unwrap(), b"ZZZZ");
    }

    #[test]
    fn reuse_handle_pool_bounds_concurrent_fds_and_preserves_full_copy() {
        let dir = tempfile::tempdir().unwrap();
        let install_dir = dir.path();
        let out_part = install_dir.join("assembled.part");
        let dest = install_dir.join("assembled.bin");

        let mut cas = Cas::new();
        let mut chunks = Vec::new();
        let mut offsets = Vec::new();
        let mut expected = Vec::new();
        // 40 distinct source files with a strict cap of 4 open handles.
        for i in 0..40usize {
            let payload = format!("chunk-{i:03}-data").into_bytes();
            let rel = PathBuf::from(format!("old/f{i:02}.bin"));
            let full = install_dir.join(&rel);
            std::fs::create_dir_all(full.parent().unwrap()).unwrap();
            std::fs::write(&full, &payload).unwrap();
            let sha1: [u8; 20] = Sha1::digest(&payload).into();
            cas.insert(
                sha1,
                CasLoc {
                    rel_path: rel,
                    offset: 0,
                    size: payload.len() as u32,
                },
            );
            chunks.push(ManifestChunk {
                id: ChunkId(sha1),
                checksum: 0,
                offset: Some(expected.len() as u64),
                compressed_size: Some(payload.len() as u32),
                uncompressed_size: payload.len() as u32,
            });
            offsets.push(expected.len() as u64);
            expected.extend_from_slice(&payload);
        }

        let out = std::fs::OpenOptions::new()
            .create(true)
            .read(true)
            .write(true)
            .truncate(true)
            .open(&out_part)
            .unwrap();
        out.set_len(expected.len() as u64).unwrap();

        let mut reuse = plan_file_reuse(&ReuseRequest {
            out: Some(&out),
            out_len: 0,
            dest_path: &dest,
            output_path: &out_part,
            install_dir,
            cas: &cas,
            chunks: &chunks,
            offsets: &offsets,
            in_place_hint: None,
            dest_positional_hint: None,
            max_open_sources: Some(4),
        });
        assert!(reuse
            .plan
            .iter()
            .all(|s| matches!(s, ChunkSource::CopyFrom { .. })));
        assert_eq!(reuse.sources.registered_sources(), 41);
        assert_eq!(reuse.sources.peak_open_handles(), 4);

        let copied = copy_coalesced_runs(&mut reuse, &out, &chunks, &offsets).unwrap();
        assert_eq!(copied, expected.len() as u64);
        assert!(reuse.sources.peak_open_handles() <= 4);
        drop(out);
        assert_eq!(std::fs::read(&out_part).unwrap(), expected);

        // Adaptive NOFILE budgeting scales safely across low-limit and capable hosts.
        assert_eq!(max_open_reuse_handles_for_limit(Some(256), 8), 1);
        assert_eq!(max_open_reuse_handles_for_limit(Some(1024), 16), 24);
        assert_eq!(max_open_reuse_handles_for_limit(Some(1_048_576), 16), 32);
        assert_eq!(
            max_open_reuse_handles_for_limit(None, 8),
            DEFAULT_REUSE_OPEN_HANDLES
        );
    }

    #[test]
    fn fd_budget_defaults_and_generous_limits_match_legacy() {
        let none = FdBudget::for_limit(None, 7, 1, 16);
        assert_eq!(none.file_window, 32);
        assert_eq!(none.max_open_reuse_sources, 16);

        let huge = FdBudget::for_limit(Some(1_048_576), 7, 1, 16);
        assert_eq!(huge.file_window, 32);
        assert_eq!(huge.max_open_reuse_sources, 32);

        // Pinned tight-limit numbers: fixed reserve 32+depots+conc*2,
        // window = (remaining/2)/3 clamped [2,32], reuse = rest/threads clamp [1,32].
        let tight = FdBudget::for_limit(Some(256), 7, 1, 16);
        assert_eq!(tight.file_window, 31);
        assert_eq!(tight.max_open_reuse_sources, 14);

        let mid = FdBudget::for_limit(Some(1024), 7, 1, 16);
        assert_eq!(mid.file_window, 32);
        assert_eq!(mid.max_open_reuse_sources, 32);
    }

    #[test]
    fn fd_budget_never_exceeds_limit_on_tight_cases() {
        for (limit, threads, depots, conc) in [
            (256usize, 7usize, 1usize, 16usize),
            (256, 7, 10, 16),
            (512, 7, 50, 16),
            (1024, 7, 10, 32),
        ] {
            let budget = FdBudget::for_limit(Some(limit), threads, depots, conc);
            assert!(
                (2..=32).contains(&budget.file_window),
                "file_window {} out of range for limit {limit}",
                budget.file_window
            );
            assert!(
                (1..=32).contains(&budget.max_open_reuse_sources),
                "reuse {} out of range for limit {limit}",
                budget.max_open_reuse_sources
            );
            let fixed = 32 + depots + conc.clamp(8, 64) * 2;
            let total = fixed + budget.file_window * 3 + budget.max_open_reuse_sources * threads;
            assert!(
                total <= limit,
                "budget total {total} exceeds limit {limit} (threads={threads} depots={depots} conc={conc})"
            );
        }
    }

    #[test]
    fn replace_file_overwrites_existing_destination() {
        let dir = tempfile::tempdir().unwrap();
        let src = dir.path().join("stage.part");
        let dst = dir.path().join("sub").join("game.bin");
        std::fs::create_dir_all(dst.parent().unwrap()).unwrap();
        std::fs::write(&dst, b"old").unwrap();
        std::fs::write(&src, b"new-content").unwrap();
        replace_file(&src, &dst).unwrap();
        assert_eq!(std::fs::read(&dst).unwrap(), b"new-content");
        assert!(!src.exists());
    }

    #[cfg(unix)]
    #[test]
    fn reconcile_executable_tolerates_missing_path() {
        let dir = tempfile::tempdir().unwrap();
        let missing = dir.path().join("nope.bin");
        let flags = DepotFileFlags::from_bits_retain(0);
        assert!(!reconcile_executable(&missing, flags).unwrap());
    }

    #[test]
    fn prune_respects_union_keep_files() {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path();
        std::fs::write(root.join("shared.dll"), b"keep").unwrap();
        std::fs::write(root.join("stale.txt"), b"bye").unwrap();

        let old_a = DepotManifest::new(vec![
            ManifestFile::new("shared.dll".into(), 4),
            ManifestFile::new("stale.txt".into(), 3),
        ]);
        let mut keep = HashSet::new();
        keep.insert(PathBuf::from("shared.dll"));

        let removed = prune_removed_files(root, &[(10, old_a)], &keep);
        assert_eq!(removed, vec![(10, "stale.txt".to_owned())]);
        assert!(root.join("shared.dll").exists());
        assert!(!root.join("stale.txt").exists());
    }
}
