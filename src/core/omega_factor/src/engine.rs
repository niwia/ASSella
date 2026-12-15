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

use std::collections::{HashMap, HashSet, VecDeque};
use std::fs::OpenOptions;
use std::future::Future;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use bytes::Bytes;
use futures_util::stream::{FuturesUnordered, StreamExt};
use serde::{Deserialize, Serialize};
use sha1::{Digest, Sha1};

use crate::chunk;
use crate::depot_config::DepotConfig;
use crate::filter::FileFilter;
use crate::manifest::{DepotManifest, ManifestChunk, ManifestFile};
use crate::types::{ChunkId, DepotFileFlags, DepotId, DepotKey, ManifestId};
use tokio::sync::{mpsc, Mutex, OnceCell, OwnedSemaphorePermit, Semaphore};
use tokio::task::JoinSet;
use tokio_util::sync::CancellationToken;

use crate::cdn::{
    default_dir_cache_path, fetch_directory_cached_from, save_host_hints, HostHint, Server,
    DIRECTORY_URL,
};
use crate::error::{OmegaError, Result};
use crate::fetcher::{
    build_client, spawn_aimd_controller, Control, FetchError, LancacheFallback,
    LancacheFallbackResult, SmartFetcher,
};
use crate::install_root::{ContentPath, Directory, InstallRoot};
use crate::jobspec::{
    job_segment, save_job_spec_in, save_job_spec_in_with_filelist, InstallIntent,
};
use crate::journal::{
    compact_journal, file_stat_hints, incomplete_completed_files, replay, JournalWriter, Record,
};
use crate::planner::{
    build_cas, chunk_offsets, copy_coalesced_runs_in, create_symlink_scoped, file_mtime_ns,
    load_chunk_idx, load_previous_manifest, max_open_reuse_handles, metadata_mtime_ns,
    plan_file_reuse_in, probe_file_sha1, prune_removed_files_in, reconcile_executable,
    remove_stale_symlink, sanitize_rel_path, sync_and_rename, verify_file_sha1_counted,
    verify_open_file_sha1, Cas, ChunkSource, ReuseRequest, SymlinkOutcome,
};
use crate::session::{AnonymousTokenBroker, TokenBroker};

/// Non-atomic (direct in-place) writes are rejected before any install or
/// network work: with moved-chunk reuse the output and the source are the
/// same inode (`[A, B] -> [B, A]`), so copying B over A destroys the source
/// chunk still needed for the later copy, and the assembled-file SHA-1
/// failure path then unlinks the installed destination itself. Atomic
/// staging + rename is the only supported mode; this flag is retained only
/// so old specs/commands fail loudly with an actionable retry instead of
/// silently corrupting data.
pub const NON_ATOMIC_REJECTED: &str = "-non-atomic is rejected: direct in-place writes are unsafe with moved-chunk reuse (same-inode reorder destroys source chunks and can delete the destination); retry atomically without -non-atomic (staging + rename)";

const FILE_WINDOW: usize = 32;
const CHUNK_WINDOW: usize = 48;
/// Job-wide declared payload budget, not a bound on RSS or actual HTTP body sizes.
const CHUNK_PAYLOAD_BUDGET_BYTES: usize = 128 * 1024 * 1024;
const DEDUP_LRU_CAP: usize = 32;
const DEDUP_LRU_BYTES: usize = 32 * 1024 * 1024;
/// Minimum file size for per-file Phase events (hashing/planning). Small
/// files hash/plan in milliseconds; only large files can leave the UI/driver
/// silent long enough to need a phase heartbeat.
const PHASE_EVENT_MIN_BYTES: u64 = 32 * 1024 * 1024;
/// Throttle for mid-file Progress events emitted from the chunk path.
const PROGRESS_INTERVAL_MS: u64 = 250;
/// Cadence for job-wide wire-byte snapshots while network chunks are in flight.
const WIRE_PROGRESS_INTERVAL_MS: u64 = 350;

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

/// One depot to download: a local manifest file plus its hex depot key.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct DepotSpec {
    pub depot_id: u32,
    pub manifest_id: u64,
    pub manifest_path: PathBuf,
    pub key_hex: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub enum ServerSource {
    /// Steam public directory for `cell_id` (0 = caller geolocation).
    Directory { cell_id: u32 },
    /// Explicit ordered server list (LAN cache fixtures, tests).
    Explicit(Vec<Server>),
    /// LAN-cache host detected via `lancache.steamcontent.com` DNS.
    Lancache,
}

#[derive(Clone)]
pub struct JobRequest {
    pub app_id: u32,
    pub depots: Vec<DepotSpec>,
    pub output_dir: PathBuf,
    /// Global network concurrency (live-adjustable via [`Control`]).
    pub max_concurrency: usize,
    /// Optional live AIMD range `(min, max)` adjusting `Control::set_limit`.
    pub auto_concurrency: Option<(usize, usize)>,
    /// Initial job-global download speed cap override in bytes/sec
    /// (`Some(0)` = explicitly unlimited, `None` = unspecified, the
    /// [`JobRequest::new`] default). Resolution happens exactly once at
    /// [`run_job`] start, before any install-lease or network work, and
    /// the resolved effective value is written back into this field —
    /// it is the single source persisted in the job spec and reported
    /// in events:
    /// - Resolution is a single atomic `initialize_speed_limit_if_unset`
    ///   under the Control's speed lock: an already-initialized Control
    ///   (constructed via `Control::new_with_speed_limit` or any prior
    ///   `set_speed_limit`) keeps its value; an uninitialized one adopts
    ///   `Some(v)` (including explicit `Some(0)`), or its current value
    ///   for `None`. A live setter racing startup always wins — it is
    ///   either observed by initialization or overwrites it afterwards,
    ///   never the reverse.
    ///
    /// The persisted spec stores the resolved plain u64 (0 = unlimited;
    /// not a secret). One limiter governs the whole job across all
    /// depots, files, and server-rotation retries; live
    /// `set_speed_limit` changes still win while the job runs.
    pub speed_limit_bps: Option<u64>,
    /// SHA-verify every chunk/file on disk, ignoring journal shortcuts.
    pub verify: bool,
    /// Requested direct in-place writes instead of staging+rename.
    /// **Always rejected** by [`run_job`] before touching the install or
    /// network (see [`NON_ATOMIC_REJECTED`]); retained so persisted specs
    /// carrying it fail loudly instead of silently changing semantics.
    pub non_atomic: bool,
    /// Optional filelist path (`regex:` prefixes supported by the filter).
    pub filelist: Option<PathBuf>,
    pub servers: ServerSource,
    /// Download region cell ID used when `servers` is `ServerSource::Lancache`
    /// and no cache is found or a broken cache falls back to the public directory.
    pub fallback_cell_id: u32,
    pub proxy: Option<String>,
    /// Optional path for the directory + EWMA hint cache (None disables caching).
    pub dir_cache_path: Option<PathBuf>,
    /// Optional custom LAN-cache resolution override (`Some(Some(srv))` forces
    /// detected cache, `Some(None)` simulates no cache, `None` uses system DNS).
    pub lancache_override: Option<Option<Server>>,
    /// Optional custom public directory base URL override (primarily for tests).
    pub directory_url_override: Option<String>,
    /// Optional free-space override in bytes for staging checks (primarily for tests).
    pub available_space_override: Option<u64>,
    /// Optional job-wide transient chunk payload budget override in bytes (primarily for tests).
    pub payload_budget_bytes_override: Option<usize>,
    /// Optional CDN auth-token broker for `401/403` fallback. When `None`,
    /// `ServerSource::Directory` without `-proxy` lazily uses an anonymous CM
    /// session only if a host returns `401/403`.
    pub token_broker: Option<Arc<dyn TokenBroker>>,
    /// Allow lazy anonymous CM session fallback on `401/403` when using
    /// `ServerSource::Directory` without `-proxy`.
    pub allow_anonymous_session: bool,
    /// Persist depot keys in the on-disk job spec (`.omega/job.json`) so a
    /// job can resume without re-supplying keys. Default false: keys are
    /// fingerprinted only and must be re-supplied on resume.
    pub persist_keys: bool,
    /// Optional caller whole-installation intent (staged outside the
    /// install, validated, then persisted under `.omega` and bound into
    /// the spec by `intent_id` + this run's generated `job_id` before any
    /// content work). `None` keeps pre-intent behavior exactly.
    pub install_intent: Option<InstallIntent>,
    /// Resume guard: the *previous* saved Rust `job_id` this dispatch
    /// expects to find. Checked under the install lease in [`run_job`]
    /// against the on-disk spec before anything is overwritten, so a
    /// stale dispatch (another attempt already finished) cannot mutate
    /// the install. `None` (the default) skips the check.
    pub expected_job_id: Option<String>,
    /// Resume guard paired with `expected_job_id`: the caller intent id
    /// the saved spec must bind, checked under the install lease in
    /// [`run_job`] alongside the job-id check. `None` skips that check.
    pub expected_intent_id: Option<String>,
    /// Recovery-only execution: skip depots that already have a durable
    /// `depot_completed` for the previous saved job+manifest, executing
    /// only the missing subset, while retaining completed sibling
    /// evidence in the new spec and compacted journal lineage. The full
    /// requested `depots` scope is still reported and persisted.
    pub recover_incomplete: bool,
    /// Bound manifest bytes for resume depots, keyed by depot_id (the CLI
    /// binds every consumed depot's bytes on `resume`, including
    /// `--resume-manifest` replacements). When a depot has bound bytes,
    /// [`run_job`] consumes exactly those bytes under the install lease —
    /// it never re-opens `DepotSpec::manifest_path` for that depot (the
    /// path is still persisted for future resumes) — and strictly
    /// validates the bound bytes' depot/GID identity (present and equal)
    /// before persisting the running spec, refusing unknown-depot,
    /// unparseable, wrong-identity, or absent-identity bindings with the
    /// saved spec untouched. Unbound depots keep the legacy tolerant
    /// path-read + absent-identity behavior. Never persisted.
    pub resume_manifest_bytes: HashMap<u32, Vec<u8>>,
    /// Sticky requirement that this job must not go direct (saved spec or
    /// install intent). Survives a per-attempt direct consent; never
    /// persisted as consent itself.
    pub proxy_required: bool,
    /// Per-attempt explicit consent to resume direct despite a sticky
    /// proxy requirement. Execution-local only; never persisted.
    pub allow_direct_resume: bool,
}

impl std::fmt::Debug for JobRequest {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let bound_manifests: Vec<(u32, usize)> = self
            .resume_manifest_bytes
            .iter()
            .map(|(depot_id, bytes)| (*depot_id, bytes.len()))
            .collect();
        f.debug_struct("JobRequest")
            .field("app_id", &self.app_id)
            .field("depots", &self.depots)
            .field("output_dir", &self.output_dir)
            .field("max_concurrency", &self.max_concurrency)
            .field("auto_concurrency", &self.auto_concurrency)
            .field("speed_limit_bps", &self.speed_limit_bps)
            .field("verify", &self.verify)
            .field("non_atomic", &self.non_atomic)
            .field("servers", &self.servers)
            .field("fallback_cell_id", &self.fallback_cell_id)
            .field("proxy", &self.proxy)
            .field(
                "install_intent_id",
                &self.install_intent.as_ref().map(|i| &i.intent_id),
            )
            .field("expected_job_id", &self.expected_job_id)
            .field("expected_intent_id", &self.expected_intent_id)
            .field("recover_incomplete", &self.recover_incomplete)
            .field("resume_manifest_bytes", &bound_manifests)
            .field("proxy_required", &self.proxy_required)
            .field("allow_direct_resume", &self.allow_direct_resume)
            .finish()
    }
}

impl JobRequest {
    pub fn new(app_id: u32, output_dir: PathBuf) -> Self {
        Self {
            app_id,
            depots: Vec::new(),
            output_dir,
            max_concurrency: 16,
            auto_concurrency: None,
            speed_limit_bps: None,
            verify: false,
            non_atomic: false,
            filelist: None,
            servers: ServerSource::Directory { cell_id: 0 },
            fallback_cell_id: 0,
            proxy: None,
            dir_cache_path: default_dir_cache_path(),
            lancache_override: None,
            directory_url_override: None,
            available_space_override: None,
            payload_budget_bytes_override: None,
            token_broker: None,
            allow_anonymous_session: true,
            persist_keys: false,
            install_intent: None,
            expected_job_id: None,
            expected_intent_id: None,
            recover_incomplete: false,
            resume_manifest_bytes: HashMap::new(),
            proxy_required: false,
            allow_direct_resume: false,
        }
    }
}

/// Typed progress events emitted by the engine. Serialized 1:1 as NDJSON
/// by the stdio worker.
#[derive(Clone, Debug, Serialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum OmegaEvent {
    JobStarted {
        job_id: String,
        depots: usize,
        /// Caller intent bound to this job, when the job carries one.
        /// Emitted only after the intent file, journal start, and running
        /// spec are durable. Omitted from JSON when there is no intent.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        intent_id: Option<String>,
        /// Configured job-global speed cap (bytes/sec, 0 = unlimited) in
        /// effect from the first chunk read. This is the verbatim
        /// configured value for display — consumers must show it as-is
        /// rather than estimating a cap from observed throughput.
        speed_limit_bps: u64,
        /// Live concurrency limit at job start (the `Control` limit,
        /// which AIMD may adjust afterwards; see `Progress`).
        current_concurrency: usize,
        /// Cell ID requested for CDN directory discovery (0 = auto for a
        /// Directory route; 0 also for explicit server list / LAN cache,
        /// which request no cell at all). This is the *request*, never a
        /// claim about which cell the directory bound.
        requested_cell_id: u32,
        /// Effective server route kind: `"directory"`, `"explicit"`, or
        /// `"lancache"`. Lets label consumers distinguish a Directory
        /// cell-0 request (`"Auto"`) from non-Directory routes where no
        /// cell was requested (`"N/A"`) — the bare `requested_cell_id`
        /// 0 is ambiguous between those routes.
        server_source: &'static str,
    },
    /// Authoritative job-wide planned totals emitted once upfront after
    /// manifest parsing, filtering, and cross-depot ownership resolution.
    JobPlan {
        depots: usize,
        total_bytes: u64,
        total_compressed_bytes: u64,
        total_files: u64,
    },
    DepotStarted {
        depot_id: u32,
        manifest_id: u64,
        total_bytes: u64,
        /// Upper bound on network bytes for this depot (manifest metadata
        /// compressed total; exact fetch wire is refined by `FilePlan`).
        total_compressed_bytes: u64,
        total_files: u64,
    },
    /// Coarse work phase for a large file (hashing / planning), emitted so
    /// drivers can show liveness during local-disk stages that produce no
    /// byte progress. Values are free-form strings for forward compatibility.
    Phase {
        depot_id: u32,
        filename: String,
        phase: String,
    },
    /// Per-file plan known once reuse decisions are made: exact network
    /// bytes this file will fetch. Sum over files = exact depot wire total.
    FilePlan {
        depot_id: u32,
        filename: String,
        fetch_chunks: u64,
        fetch_wire_bytes: u64,
        reused_bytes: u64,
    },
    Progress {
        depot_id: u32,
        /// Assembled bytes (fetched + reused + skipped) vs total_bytes.
        completed_bytes: u64,
        total_bytes: u64,
        /// Job-global network bytes received so far (receive-time counted,
        /// includes failed/hedge-duplicate transfers).
        wire_bytes_total: u64,
        /// Bytes hashed by whole-file SHA-1 verification (fast-skip check
        /// and final assembled-file verify) for this depot. This is local
        /// disk work, *not* download progress — speed consumers must not
        /// fold it into network rate.
        verified_bytes: u64,
        /// Bytes satisfied from local reuse (in-place/copy) for this depot.
        reused_bytes: u64,
        /// Cumulative planned fetch wire bytes (sum of `FilePlan` so far).
        planned_wire_bytes: u64,
        /// Cumulative useful planned wire bytes whose chunk writes have
        /// finished (retries and duplicates excluded), for incremental ETA.
        #[serde(default)]
        completed_wire_bytes: u64,
        /// Files in this depot whose local planning/skip decision is done.
        #[serde(default)]
        planned_files: u64,
        /// Configured job-global speed cap in bytes/sec currently in
        /// effect (0 = unlimited), reported verbatim for display.
        speed_limit_bps: u64,
        /// Live concurrency limit currently in effect (AIMD-adjusted).
        current_concurrency: usize,
    },
    FileCompleted {
        depot_id: u32,
        filename: String,
    },
    FileSkipped {
        depot_id: u32,
        filename: String,
    },
    FileRemoved {
        depot_id: u32,
        filename: String,
    },
    ChunkCompleted {
        depot_id: u32,
        bytes: u64,
        wire_bytes_total: u64,
        #[serde(default)]
        useful_wire_bytes: u64,
    },
    /// Periodic job-wide snapshot of received network bytes while chunks are still in flight.
    WireProgress {
        wire_bytes_total: u64,
    },
    ChunkFailed {
        depot_id: u32,
        message: String,
    },
    DepotFinished {
        depot_id: u32,
        files_completed: u64,
        files_skipped: u64,
        files_removed: u64,
        bytes_downloaded: u64,
    },
    DepotFailed {
        depot_id: u32,
        message: String,
    },
    JobFinished {
        job_id: String,
        success: bool,
        wire_bytes: u64,
        chunks_fetched: u64,
        retries: u64,
        #[serde(default)]
        verified_bytes: u64,
        requested_route: &'static str,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        effective_route: Option<&'static str>,
        requested_cell_id: u32,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        lancache_detected: Option<bool>,
        fallback_occurred: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        fallback_reason: Option<&'static str>,
        auth_needed: bool,
        auth_recovery_count: u64,
    },
    /// Emitted when network server selection completes (or transitions on
    /// cache fallback). Never emitted for entirely local/no-wire jobs.
    RouteResolved {
        requested_route: &'static str,
        effective_route: &'static str,
        requested_cell_id: u32,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        lancache_detected: Option<bool>,
        fallback_occurred: bool,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        fallback_reason: Option<&'static str>,
        auth_needed: bool,
        auth_recovery_count: u64,
    },
}

#[derive(Clone, Debug, Serialize)]
pub struct DepotReport {
    pub depot_id: u32,
    pub manifest_id: u64,
    pub ok: bool,
    pub message: String,
    pub files_completed: u64,
    pub files_skipped: u64,
    pub files_removed: u64,
    pub bytes_downloaded: u64,
}

#[derive(Clone, Debug, Serialize)]
pub struct JobReport {
    pub job_id: String,
    pub depots: Vec<DepotReport>,
    pub wire_bytes: u64,
    pub chunks_fetched: u64,
    pub retries: u64,
}

impl JobReport {
    pub fn success(&self) -> bool {
        !self.depots.is_empty() && self.depots.iter().all(|d| d.ok)
    }
    pub fn has_failures(&self) -> bool {
        self.depots.iter().any(|d| !d.ok)
    }
}

fn job_id_now() -> String {
    let millis = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    format!("omega-{}-{}", millis, std::process::id())
}

/// Parse a 64-char hex depot key into steamroom's `DepotKey`.
pub fn parse_depot_key(hex: &str) -> Result<DepotKey> {
    let hex = hex.trim();
    // ASCII-hexdigit check first: byte-length alone is not enough — a
    // 64-byte string with multi-byte UTF-8 would panic on the slicing
    // below at a non-char-boundary index.
    if hex.len() != 64 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(OmegaError::InvalidKey(format!(
            "expected 64 hex chars, got {}",
            hex.len()
        )));
    }
    let mut key = [0u8; 32];
    for i in 0..32 {
        // Safe: all-ASCII input, every byte index is a char boundary.
        let byte = u8::from_str_radix(&hex[i * 2..i * 2 + 2], 16)
            .map_err(|_| OmegaError::InvalidKey(format!("bad hex at position {}", i * 2)))?;
        key[i] = byte;
    }
    Ok(DepotKey(key))
}

/// Load, parse, and (when needed) filename-decrypt a manifest file.
pub fn load_manifest(bytes: &[u8], key: &DepotKey) -> Result<DepotManifest> {
    let mut manifest =
        DepotManifest::parse(bytes).map_err(|e| OmegaError::Manifest(e.to_string()))?;
    if manifest.filenames_encrypted {
        manifest
            .decrypt_filenames(key)
            .map_err(|e| OmegaError::Manifest(format!("filename decryption failed: {e}")))?;
    }
    manifest
        .validate_structure()
        .map_err(|e| OmegaError::Manifest(e.to_string()))?;
    Ok(manifest)
}

/// Public file listing for a manifest (the `manifest-only` operation).
/// Returns normalized filenames; performs no network or disk writes.
pub async fn list_manifest(
    manifest_path: &std::path::Path,
    key_hex: &str,
) -> Result<Vec<FileInfo>> {
    let key = parse_depot_key(key_hex)?;
    let bytes = std::fs::read(manifest_path).map_err(|_| OmegaError::ReadFile {
        path: manifest_path.to_path_buf(),
    })?;
    let manifest = load_manifest(&bytes, &key)?;
    Ok(manifest
        .files
        .iter()
        .map(|f| FileInfo {
            filename: f.normalized_path(),
            size: f.size,
            flags: f.flags,
            chunks: f.chunks.len() as u64,
            sha1: f.sha_content.map(hex_bytes),
            link_target: f.link_target.clone(),
        })
        .collect())
}

fn hex_bytes(bytes: [u8; 20]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

#[derive(Clone, Debug, Serialize)]
pub struct FileInfo {
    pub filename: String,
    pub size: u64,
    pub flags: u32,
    pub chunks: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub sha1: Option<String>,
    pub link_target: Option<String>,
}

#[derive(Clone, Debug, Default)]
struct RouteState {
    requested_route: &'static str,
    effective_route: Option<&'static str>,
    requested_cell_id: u32,
    effective_cell_id: u32,
    lancache_detected: Option<bool>,
    fallback_occurred: bool,
    fallback_reason: Option<&'static str>,
}

fn route_kind(source: &ServerSource) -> &'static str {
    match source {
        ServerSource::Directory { .. } => "directory",
        ServerSource::Explicit(_) => "explicit",
        ServerSource::Lancache => "lancache",
    }
}

fn requested_cell_for(req: &JobRequest) -> u32 {
    match &req.servers {
        ServerSource::Directory { cell_id } => *cell_id,
        ServerSource::Lancache => req.fallback_cell_id,
        ServerSource::Explicit(_) => 0,
    }
}

struct InitialServers {
    servers: Vec<Server>,
    hints: HashMap<String, HostHint>,
    effective_route: &'static str,
    effective_cell_id: u32,
    lancache_detected: Option<bool>,
    fallback_occurred: bool,
    fallback_reason: Option<&'static str>,
    attach_fallback_hook: bool,
}

struct ResolveCtx<'a> {
    client: &'a reqwest::Client,
    fallback_cell_id: u32,
    lancache_override: &'a Option<Option<Server>>,
    dir_base_url: &'a str,
    app_id: u32,
    proxy: Option<&'a str>,
    dir_cache_path: Option<&'a std::path::Path>,
}

async fn resolve_servers(ctx: &ResolveCtx<'_>, source: &ServerSource) -> Result<InitialServers> {
    let resolved = match source {
        ServerSource::Explicit(list) => InitialServers {
            servers: list.clone(),
            hints: HashMap::new(),
            effective_route: "explicit",
            effective_cell_id: 0,
            lancache_detected: None,
            fallback_occurred: false,
            fallback_reason: None,
            attach_fallback_hook: false,
        },
        ServerSource::Lancache => {
            if ctx.proxy.is_some() {
                return Err(OmegaError::Config(
                    "cannot use -use-lancache together with -proxy (local DNS probe would bypass proxy)"
                        .to_owned(),
                ));
            }
            let detected = match ctx.lancache_override {
                Some(over) => over.clone(),
                None => crate::cdn::lancache_detect().map(crate::cdn::lancache_server),
            };
            match detected {
                Some(cache_srv) => InitialServers {
                    servers: vec![cache_srv],
                    hints: HashMap::new(),
                    effective_route: "lancache",
                    effective_cell_id: 0,
                    lancache_detected: Some(true),
                    fallback_occurred: false,
                    fallback_reason: None,
                    attach_fallback_hook: true,
                },
                None => {
                    let (servers, hints) = fetch_directory_cached_from(
                        ctx.client,
                        ctx.dir_base_url,
                        ctx.fallback_cell_id,
                        ctx.proxy,
                        ctx.dir_cache_path,
                    )
                    .await?;
                    InitialServers {
                        servers,
                        hints,
                        effective_route: "directory",
                        effective_cell_id: ctx.fallback_cell_id,
                        lancache_detected: Some(false),
                        fallback_occurred: true,
                        fallback_reason: Some("no_cache"),
                        attach_fallback_hook: false,
                    }
                }
            }
        }
        ServerSource::Directory { cell_id } => {
            let (servers, hints) = fetch_directory_cached_from(
                ctx.client,
                ctx.dir_base_url,
                *cell_id,
                ctx.proxy,
                ctx.dir_cache_path,
            )
            .await?;
            InitialServers {
                servers,
                hints,
                effective_route: "directory",
                effective_cell_id: *cell_id,
                lancache_detected: None,
                fallback_occurred: false,
                fallback_reason: None,
                attach_fallback_hook: false,
            }
        }
    };
    let servers: Vec<Server> = resolved
        .servers
        .into_iter()
        .filter(|s| s.serves_app(ctx.app_id))
        .collect();
    if servers.is_empty() {
        return Err(OmegaError::NoServers);
    }
    Ok(InitialServers {
        servers,
        ..resolved
    })
}

fn validate_server_source(source: &ServerSource, has_proxy: bool) -> Result<()> {
    if matches!(source, ServerSource::Lancache) && has_proxy {
        return Err(OmegaError::Config(
            "cannot use -use-lancache together with -proxy (local DNS probe would bypass proxy)"
                .to_owned(),
        ));
    }
    Ok(())
}

struct EngineLancacheFallback {
    client: reqwest::Client,
    dir_base_url: String,
    cell_id: u32,
    app_id: u32,
    proxy: Option<String>,
    dir_cache_path: Option<PathBuf>,
    token_broker: Option<Arc<dyn TokenBroker>>,
    allow_anonymous_session: bool,
    control: Arc<Control>,
    events: mpsc::Sender<OmegaEvent>,
    route_state: Arc<std::sync::Mutex<RouteState>>,
    anon_broker: Arc<std::sync::Mutex<Option<Arc<AnonymousTokenBroker>>>>,
}

impl LancacheFallback for EngineLancacheFallback {
    fn resolve_directory(
        &self,
        reason_category: &'static str,
    ) -> Pin<
        Box<
            dyn Future<Output = std::result::Result<LancacheFallbackResult, FetchError>>
                + Send
                + '_,
        >,
    > {
        Box::pin(async move {
            let (servers, hints) = fetch_directory_cached_from(
                &self.client,
                &self.dir_base_url,
                self.cell_id,
                self.proxy.as_deref(),
                self.dir_cache_path.as_deref(),
            )
            .await
            .map_err(|e| FetchError::Transient(e.to_string()))?;
            let servers: Vec<Server> = servers
                .into_iter()
                .filter(|s| s.serves_app(self.app_id))
                .collect();
            if servers.is_empty() {
                return Err(FetchError::Transient(OmegaError::NoServers.to_string()));
            }
            let broker: Option<Arc<dyn TokenBroker>> = if let Some(ref b) = self.token_broker {
                Some(b.clone())
            } else if self.allow_anonymous_session {
                let anon = Arc::new(
                    AnonymousTokenBroker::new(self.cell_id, None)
                        .with_proxy(self.proxy.clone())
                        .with_cancel(self.control.cancel_token()),
                );
                if let Ok(mut slot) = self.anon_broker.lock() {
                    *slot = Some(anon.clone());
                }
                Some(anon)
            } else {
                None
            };
            let ev = {
                let mut st = self.route_state.lock().unwrap_or_else(|p| p.into_inner());
                st.effective_route = Some("directory");
                st.effective_cell_id = self.cell_id;
                st.fallback_occurred = true;
                st.fallback_reason = Some(reason_category);
                OmegaEvent::RouteResolved {
                    requested_route: st.requested_route,
                    effective_route: "directory",
                    requested_cell_id: st.effective_cell_id,
                    lancache_detected: st.lancache_detected,
                    fallback_occurred: true,
                    fallback_reason: Some(reason_category),
                    auth_needed: false,
                    auth_recovery_count: 0,
                }
            };
            let _ = self.events.send(ev).await;
            Ok(LancacheFallbackResult {
                servers,
                hints,
                token_broker: broker,
            })
        })
    }
}

struct LazyFetcher {
    app_id: u32,
    source: ServerSource,
    fallback_cell_id: u32,
    lancache_override: Option<Option<Server>>,
    directory_url_override: Option<String>,
    proxy: Option<String>,
    dir_cache_path: Option<PathBuf>,
    token_broker: Option<Arc<dyn TokenBroker>>,
    allow_anonymous_session: bool,
    control: Arc<Control>,
    auto_concurrency: Option<(usize, usize)>,
    events: mpsc::Sender<OmegaEvent>,
    route_state: Arc<std::sync::Mutex<RouteState>>,
    anon_broker: Arc<std::sync::Mutex<Option<Arc<AnonymousTokenBroker>>>>,
    inner: OnceCell<Arc<SmartFetcher>>,
    aimd_stop: CancellationToken,
    aimd_handle: std::sync::Mutex<Option<tokio::task::JoinHandle<()>>>,
    wire_handle: std::sync::Mutex<Option<tokio::task::JoinHandle<()>>>,
}

impl LazyFetcher {
    fn new(req: &JobRequest, control: Arc<Control>, events: mpsc::Sender<OmegaEvent>) -> Self {
        let requested_route = route_kind(&req.servers);
        let req_cell = requested_cell_for(req);
        Self {
            app_id: req.app_id,
            source: req.servers.clone(),
            fallback_cell_id: req.fallback_cell_id,
            lancache_override: req.lancache_override.clone(),
            directory_url_override: req.directory_url_override.clone(),
            proxy: req.proxy.clone(),
            dir_cache_path: req.dir_cache_path.clone(),
            token_broker: req.token_broker.clone(),
            allow_anonymous_session: req.allow_anonymous_session,
            control,
            auto_concurrency: req.auto_concurrency,
            events,
            route_state: Arc::new(std::sync::Mutex::new(RouteState {
                requested_route,
                effective_route: None,
                requested_cell_id: req_cell,
                effective_cell_id: req_cell,
                lancache_detected: None,
                fallback_occurred: false,
                fallback_reason: None,
            })),
            anon_broker: Arc::new(std::sync::Mutex::new(None)),
            inner: OnceCell::new(),
            aimd_stop: CancellationToken::new(),
            aimd_handle: std::sync::Mutex::new(None),
            wire_handle: std::sync::Mutex::new(None),
        }
    }

    async fn get(&self) -> std::result::Result<&Arc<SmartFetcher>, FetchError> {
        let initialize = self.inner.get_or_try_init(|| async {
            let http = build_client(self.proxy.as_deref())
                .map_err(|e| FetchError::NetConfig(e.to_string()))?;
            let dir_base = self
                .directory_url_override
                .as_deref()
                .unwrap_or(DIRECTORY_URL);
            let resolved = resolve_servers(
                &ResolveCtx {
                    client: &http,
                    fallback_cell_id: self.fallback_cell_id,
                    lancache_override: &self.lancache_override,
                    dir_base_url: dir_base,
                    app_id: self.app_id,
                    proxy: self.proxy.as_deref(),
                    dir_cache_path: self.dir_cache_path.as_deref(),
                },
                &self.source,
            )
            .await
            .map_err(|e| FetchError::Transient(e.to_string()))?;

            let broker: Option<Arc<dyn TokenBroker>> = if let Some(ref b) = self.token_broker {
                Some(b.clone())
            } else if self.allow_anonymous_session && resolved.effective_route == "directory" {
                let anon = Arc::new(
                    AnonymousTokenBroker::new(resolved.effective_cell_id, None)
                        .with_proxy(self.proxy.clone())
                        .with_cancel(self.control.cancel_token()),
                );
                if let Ok(mut slot) = self.anon_broker.lock() {
                    *slot = Some(anon.clone());
                }
                Some(anon)
            } else {
                None
            };

            let allow_hedging = self.proxy.is_none();
            let mut sf_val = SmartFetcher::new_configured(
                http.clone(),
                resolved.servers,
                self.app_id,
                self.control.clone(),
                resolved.hints,
                broker,
                allow_hedging,
            );
            if resolved.attach_fallback_hook {
                sf_val = sf_val.with_lancache_fallback(Arc::new(EngineLancacheFallback {
                    client: http,
                    dir_base_url: dir_base.to_owned(),
                    cell_id: self.fallback_cell_id,
                    app_id: self.app_id,
                    proxy: self.proxy.clone(),
                    dir_cache_path: self.dir_cache_path.clone(),
                    token_broker: self.token_broker.clone(),
                    allow_anonymous_session: self.allow_anonymous_session,
                    control: self.control.clone(),
                    events: self.events.clone(),
                    route_state: self.route_state.clone(),
                    anon_broker: self.anon_broker.clone(),
                }));
            }
            let sf = Arc::new(sf_val);
            if let Some((min_n, max_n)) = self.auto_concurrency {
                let h = spawn_aimd_controller(
                    sf.clone(),
                    self.control.clone(),
                    min_n,
                    max_n,
                    self.aimd_stop.clone(),
                );
                if let Ok(mut slot) = self.aimd_handle.lock() {
                    *slot = Some(h);
                }
            }
            {
                let sf_w = sf.clone();
                let events_w = self.events.clone();
                let stop_w = self.aimd_stop.clone();
                let cancel_w = self.control.cancel_token();
                let wh = tokio::spawn(async move {
                    let period = Duration::from_millis(WIRE_PROGRESS_INTERVAL_MS);
                    let mut tick =
                        tokio::time::interval_at(tokio::time::Instant::now() + period, period);
                    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                    let mut last_sent = 0u64;
                    loop {
                        tokio::select! {
                            biased;
                            _ = stop_w.cancelled() => break,
                            _ = cancel_w.cancelled() => break,
                            _ = tick.tick() => {
                                let cur = sf_w.wire_bytes();
                                if cur > last_sent && events_w.try_send(OmegaEvent::WireProgress {
                                    wire_bytes_total: cur,
                                }).is_ok() {
                                    last_sent = cur;
                                }
                            }
                        }
                    }
                });
                if let Ok(mut slot) = self.wire_handle.lock() {
                    *slot = Some(wh);
                }
            }

            {
                let mut st = self.route_state.lock().unwrap_or_else(|p| p.into_inner());
                st.effective_route = Some(resolved.effective_route);
                st.effective_cell_id = resolved.effective_cell_id;
                st.lancache_detected = resolved.lancache_detected;
                st.fallback_occurred = resolved.fallback_occurred;
                st.fallback_reason = resolved.fallback_reason;
            }
            let _ = self
                .events
                .send(OmegaEvent::RouteResolved {
                    requested_route: route_kind(&self.source),
                    effective_route: resolved.effective_route,
                    requested_cell_id: if resolved.effective_route == "directory" {
                        resolved.effective_cell_id
                    } else {
                        0
                    },
                    lancache_detected: resolved.lancache_detected,
                    fallback_occurred: resolved.fallback_occurred,
                    fallback_reason: resolved.fallback_reason,
                    auth_needed: false,
                    auth_recovery_count: 0,
                })
                .await;

            Ok(sf)
        });
        let cancel = self.control.cancel_token();
        tokio::select! {
            biased;
            _ = cancel.cancelled() => Err(FetchError::Cancelled),
            result = initialize => result,
        }
    }

    fn route_snapshot(&self) -> (RouteState, bool, u64) {
        let st = self
            .route_state
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .clone();
        let sf_auth = self.inner.get().map(|sf| sf.auth_needed()).unwrap_or(false);
        let anon_auth = self
            .anon_broker
            .lock()
            .ok()
            .and_then(|g| g.as_ref().map(|b| b.auth_needed()))
            .unwrap_or(false);
        let sf_rec = self
            .inner
            .get()
            .map(|sf| sf.auth_recovery_count())
            .unwrap_or(0);
        let anon_rec = self
            .anon_broker
            .lock()
            .ok()
            .and_then(|g| g.as_ref().map(|b| b.recovery_count()))
            .unwrap_or(0);
        (st, sf_auth || anon_auth, sf_rec.max(anon_rec))
    }

    fn wire_bytes(&self) -> u64 {
        self.inner.get().map(|f| f.wire_bytes()).unwrap_or(0)
    }

    fn fetched_chunks(&self) -> u64 {
        self.inner.get().map(|f| f.fetched_chunks()).unwrap_or(0)
    }

    fn retries(&self) -> u64 {
        self.inner.get().map(|f| f.retries()).unwrap_or(0)
    }

    /// Configured speed cap currently in effect on the shared `Control`
    /// (0 = unlimited), for truthful `Progress` telemetry.
    fn speed_limit(&self) -> u64 {
        self.control.speed_limit()
    }

    /// Live concurrency limit currently in effect on the shared
    /// `Control` (AIMD-adjusted), for truthful `Progress` telemetry.
    fn current_concurrency(&self) -> usize {
        self.control.limit()
    }

    async fn shutdown(&self) {
        self.aimd_stop.cancel();
        let h = self.aimd_handle.lock().ok().and_then(|mut s| s.take());
        if let Some(h) = h {
            let _ = h.await;
        }
        let wh = self.wire_handle.lock().ok().and_then(|mut s| s.take());
        if let Some(wh) = wh {
            let _ = wh.await;
        }
        let (eff_route, eff_cell) = {
            let st = self.route_state.lock().unwrap_or_else(|p| p.into_inner());
            (st.effective_route, st.effective_cell_id)
        };
        if let (Some(sf), Some("directory")) = (self.inner.get(), eff_route) {
            let hints = sf.export_hints().await;
            save_host_hints(
                self.dir_cache_path.as_deref(),
                eff_cell,
                self.proxy.as_deref(),
                hints,
            );
        }
    }
}

impl Drop for LazyFetcher {
    fn drop(&mut self) {
        self.aimd_stop.cancel();
    }
}

// ---------------------------------------------------------------------------
// Job-global transient chunk payload memory budget & deduplication cache
// ---------------------------------------------------------------------------

/// Byte-weighted backpressure budget for transient chunk payloads across a job.
///
/// Covers each network-fetched chunk from *before* HTTP allocation/download
/// (`Control` permit and response buffer) through CPU decrypt/decompress until
/// its plaintext buffer completes blocking `pwrite_all` (or is dropped on
/// error/cancellation).
///
/// Outside this budget (explicitly bounded elsewhere):
/// - `ChunkDedupCache::recent_map` (capped separately at `DEDUP_LRU_BYTES` = 32 MiB)
/// - Up to 2 active end-game hedge duplicate requests (`try_acquire_hedge_slot`)
/// - Brief `raw` + `decrypted` + `plain` overlap on active `cpu_sem` decode threads
/// - File probe/hash buffers (`probe_file_sha1`), manifest metadata, and TLS sockets.
struct PayloadBudget {
    sem: Arc<Semaphore>,
    capacity: usize,
}

#[derive(Clone)]
struct TrackedBytes {
    bytes: Bytes,
    _permit: Arc<OwnedSemaphorePermit>,
}

impl TrackedBytes {
    fn len(&self) -> usize {
        self.bytes.len()
    }
}

impl AsRef<[u8]> for TrackedBytes {
    fn as_ref(&self) -> &[u8] {
        &self.bytes
    }
}

impl PayloadBudget {
    fn new(capacity_bytes: usize) -> Self {
        let max_permits = Semaphore::MAX_PERMITS.min(u32::MAX as usize);
        let capacity = capacity_bytes.clamp(1, max_permits);
        Self {
            sem: Arc::new(Semaphore::new(capacity)),
            capacity,
        }
    }

    fn charge_for(chunk: &ManifestChunk) -> usize {
        usize::try_from(
            chunk
                .uncompressed_size
                .max(chunk.compressed_size.unwrap_or(0)),
        )
        .unwrap_or(usize::MAX)
    }

    async fn acquire(
        &self,
        bytes: usize,
        cancel: &CancellationToken,
    ) -> std::result::Result<OwnedSemaphorePermit, &'static str> {
        // Clamp any legal chunk larger than the job budget to `self.capacity`
        // so it drains active work and acquires the full budget rather than
        // waiting forever on an unsatisfiable semaphore count.
        let units = u32::try_from(bytes.min(self.capacity)).unwrap_or(u32::MAX);
        let fut = self.sem.clone().acquire_many_owned(units);
        let permit = tokio::select! {
            biased;
            _ = cancel.cancelled() => return Err("cancelled"),
            res = fut => res.map_err(|_| "payload budget closed")?,
        };
        Ok(permit)
    }

    #[cfg(test)]
    fn capacity(&self) -> usize {
        self.capacity
    }

    #[cfg(test)]
    fn available(&self) -> usize {
        self.sem.available_permits()
    }
}

#[derive(Clone, Copy, Eq, PartialEq, Hash)]
struct ChunkCacheKey {
    sha1: [u8; 20],
    size: u32,
    checksum: u32,
}

type SharedChunkCell = Arc<OnceCell<std::result::Result<TrackedBytes, String>>>;

struct DedupState {
    inflight: HashMap<ChunkCacheKey, (u32, SharedChunkCell)>,
    recent_order: VecDeque<ChunkCacheKey>,
    recent_map: HashMap<ChunkCacheKey, TrackedBytes>,
    remaining_uses: HashMap<ChunkCacheKey, u32>,
}

struct ChunkDedupCache {
    state: std::sync::Mutex<DedupState>,
    cache_bytes: Arc<Semaphore>,
    payload_budget: Arc<PayloadBudget>,
}

impl ChunkDedupCache {
    fn new(
        remaining_uses: HashMap<ChunkCacheKey, u32>,
        payload_budget: Arc<PayloadBudget>,
    ) -> Self {
        Self {
            state: std::sync::Mutex::new(DedupState {
                inflight: HashMap::new(),
                recent_order: VecDeque::new(),
                recent_map: HashMap::new(),
                remaining_uses,
            }),
            cache_bytes: Arc::new(Semaphore::new(DEDUP_LRU_BYTES)),
            payload_budget,
        }
    }

    async fn get_or_fetch(
        &self,
        depot_id: u32,
        depot_key: &DepotKey,
        chunk_meta: &ManifestChunk,
        fetcher: &Arc<LazyFetcher>,
        cpu_sem: &Arc<Semaphore>,
        events: &mpsc::Sender<OmegaEvent>,
    ) -> std::result::Result<TrackedBytes, String> {
        let unidentified = chunk_meta.id.0 == [0u8; 20];
        if unidentified {
            return fetch_decrypt_verify(
                depot_id,
                depot_key,
                chunk_meta,
                fetcher,
                cpu_sem,
                &self.payload_budget,
                events,
            )
            .await;
        }

        let key = ChunkCacheKey {
            sha1: chunk_meta.id.0,
            size: chunk_meta.uncompressed_size,
            checksum: chunk_meta.checksum,
        };

        let (leader_depot, cell): (u32, SharedChunkCell) = {
            let mut st = self
                .state
                .lock()
                .map_err(|_| "dedup lock poisoned".to_owned())?;
            if let Some(cached) = st.recent_map.get(&key).cloned() {
                if let Some(rem) = st.remaining_uses.get_mut(&key) {
                    *rem = rem.saturating_sub(1);
                    if *rem == 0 {
                        st.recent_map.remove(&key);
                        st.recent_order.retain(|k| k != &key);
                        st.remaining_uses.remove(&key);
                    }
                }
                return Ok(cached);
            }
            let entry = st
                .inflight
                .entry(key)
                .or_insert_with(|| (depot_id, Arc::new(OnceCell::new())));
            (entry.0, entry.1.clone())
        };

        let res = cell
            .get_or_init(|| async {
                fetch_decrypt_verify(
                    depot_id,
                    depot_key,
                    chunk_meta,
                    fetcher,
                    cpu_sem,
                    &self.payload_budget,
                    events,
                )
                .await
            })
            .await
            .clone();

        {
            if let Ok(mut st) = self.state.lock() {
                if let Some((_, cur)) = st.inflight.get(&key) {
                    if Arc::ptr_eq(cur, &cell) {
                        st.inflight.remove(&key);
                    }
                }
                if res.is_ok() {
                    if let Some(rem) = st.remaining_uses.get_mut(&key) {
                        *rem = rem.saturating_sub(1);
                        if *rem == 0 {
                            st.remaining_uses.remove(&key);
                            if st.recent_map.remove(&key).is_some() {
                                st.recent_order.retain(|k| k != &key);
                            }
                        } else if !st.recent_map.contains_key(&key) {
                            if let Ok(ref tracked) = res {
                                // Cache hits retain their charge through the last write, even after eviction.
                                while tracked.len() <= DEDUP_LRU_BYTES
                                    && (st.recent_map.len() >= DEDUP_LRU_CAP
                                        || self.cache_bytes.available_permits() < tracked.len())
                                {
                                    let Some(old) = st.recent_order.pop_front() else {
                                        break;
                                    };
                                    st.recent_map.remove(&old);
                                }
                                if let Ok(permit) = self
                                    .cache_bytes
                                    .clone()
                                    .try_acquire_many_owned(tracked.len() as u32)
                                {
                                    st.recent_order.push_back(key);
                                    st.recent_map.insert(
                                        key,
                                        TrackedBytes {
                                            bytes: tracked.bytes.clone(),
                                            _permit: Arc::new(permit),
                                        },
                                    );
                                }
                            }
                        }
                    }
                }
            }
        }

        // Cross-depot error isolation: if another depot failed (e.g. its own
        // wrong key or 403), retry independently with this depot's key.
        if res.is_err() && leader_depot != depot_id {
            return fetch_decrypt_verify(
                depot_id,
                depot_key,
                chunk_meta,
                fetcher,
                cpu_sem,
                &self.payload_budget,
                events,
            )
            .await;
        }

        res
    }
}

/// Fetch one chunk, decrypt/decompress/verify on the CPU blocking pool.
/// Retries once on any decode/verify failure (bad CDN edge response),
/// penalizing the serving host, before failing for wrong depot key /
/// permanent corruption.
async fn fetch_decrypt_verify(
    depot_id: u32,
    depot_key: &DepotKey,
    chunk_meta: &ManifestChunk,
    fetcher: &Arc<LazyFetcher>,
    cpu_sem: &Arc<Semaphore>,
    payload_budget: &Arc<PayloadBudget>,
    events: &mpsc::Sender<OmegaEvent>,
) -> std::result::Result<TrackedBytes, String> {
    if chunk_meta.uncompressed_size > chunk::MAX_CHUNK_UNCOMPRESSED_BYTES {
        return Err("manifest chunk exceeds the 64 MiB uncompressed ceiling".to_owned());
    }
    let smart = match fetcher.get().await {
        Ok(f) => f,
        Err(e) => return Err(e.to_string()),
    };
    let did = DepotId(depot_id);
    // Hard cap on the wire body from the manifest's expected compressed
    // size (+ slack for padding/framing variance). The fetcher also has a
    // generous default when a manifest omits compressed sizes.
    let max_wire_bytes = chunk_meta.compressed_size.map(|s| {
        (s as usize)
            .saturating_add(1024 * 1024)
            .max(4 * 1024 * 1024)
    });
    let charge_bytes = PayloadBudget::charge_for(chunk_meta);
    let cancel = smart.control().cancel_token();
    let mut decode_attempt = 0u8;
    let mut broker_retried = false;
    loop {
        // Acquire memory budget BEFORE entering `Control::acquire()` or allocating
        // HTTP receive buffers, so slow disk writes never accumulate unbounded
        // downloaded chunks or pin network permits while waiting for memory.
        let payload_permit = payload_budget
            .acquire(charge_bytes, &cancel)
            .await
            .map_err(str::to_owned)?;
        let (raw, used_idx) = match smart
            .fetch_chunk_ex_with_host(did, &chunk_meta.id, max_wire_bytes)
            .await
        {
            Ok(pair) => pair,
            Err(FetchError::Cancelled) => return Err("cancelled".to_owned()),
            Err(FetchError::AuthRequired(m))
            | Err(FetchError::NotFound(m))
            | Err(FetchError::NetConfig(m)) => return Err(m),
            Err(FetchError::BrokerTransient(message)) if !broker_retried => {
                drop(payload_permit);
                broker_retried = true;
                let _ = events
                    .send(OmegaEvent::ChunkFailed { depot_id, message })
                    .await;
                tokio::select! {
                    biased;
                    _ = cancel.cancelled() => return Err("cancelled".to_owned()),
                    _ = tokio::time::sleep(Duration::from_millis(250)) => {}
                }
                continue;
            }
            Err(FetchError::Transient(m) | FetchError::BrokerTransient(m)) => {
                let _ = events
                    .send(OmegaEvent::ChunkFailed {
                        depot_id,
                        message: m.clone(),
                    })
                    .await;
                return Err(m);
            }
        };

        let cpu_permit = cpu_sem
            .clone()
            .acquire_owned()
            .await
            .map_err(|_| "cpu pool closed".to_owned())?;
        let key_clone = depot_key.clone();
        let expected_size = chunk_meta.uncompressed_size;
        let expected_checksum = chunk_meta.checksum;
        let expected_id = chunk_meta.id;

        let processed =
            tokio::task::spawn_blocking(move || -> std::result::Result<TrackedBytes, String> {
                // Dropping the async waiter cannot interrupt a running decoder.
                let _cpu = cpu_permit;
                let plain =
                    chunk::process_chunk(&raw, &key_clone, expected_size, expected_checksum)
                        .map_err(|e| e.to_string())?;
                if expected_id != ChunkId([0u8; 20]) {
                    let actual: [u8; 20] = Sha1::digest(&plain).into();
                    if actual != expected_id.0 {
                        return Err(format!("chunk SHA-1 mismatch for {expected_id}"));
                    }
                }
                Ok(TrackedBytes {
                    bytes: Bytes::from(plain),
                    _permit: Arc::new(payload_permit),
                })
            })
            .await
            .map_err(|e| format!("decrypt task panicked: {e}"))?;

        match processed {
            Ok(bytes) => return Ok(bytes),
            Err(msg) => {
                let _ = events
                    .send(OmegaEvent::ChunkFailed {
                        depot_id,
                        message: msg.clone(),
                    })
                    .await;
                smart.report_host_failure(used_idx).await;
                if decode_attempt >= 1 {
                    return Err(format!(
                        "chunk decryption/verification failed (wrong depot key or corrupt chunk): {msg}"
                    ));
                }
                decode_attempt += 1;
            }
        }
    }
}

// ---------------------------------------------------------------------------
// Job entry point
// ---------------------------------------------------------------------------

struct PreparedDepot {
    spec: DepotSpec,
    key: DepotKey,
    manifest_bytes: Vec<u8>,
    manifest: DepotManifest,
}

/// Recovery-only planning (called under the install lease): depots whose
/// previous saved job segment already holds a durable `depot_completed`
/// for the exact requested depot+manifest are complete and must not be
/// re-executed. Returns (completed depot+manifest keys, seed reports for
/// them, and their prior journal lineage records excluding the terminal
/// completion — re-pushed under the new job so compaction retains the
/// evidence across retries). Empty unless `req.recover_incomplete`.
fn recovery_plan(
    req: &JobRequest,
    existing_spec: Option<&crate::jobspec::JobSpecFile>,
    prior_records: &[Record],
) -> (HashSet<(u32, u64)>, Vec<DepotReport>, Vec<Record>) {
    let empty = || (HashSet::new(), Vec::new(), Vec::new());
    if !req.recover_incomplete {
        return empty();
    }
    let Some(previous_job_id) = req
        .expected_job_id
        .as_deref()
        .or_else(|| existing_spec.and_then(|s| s.job_id.as_deref()))
    else {
        return empty();
    };
    let segment = job_segment(prior_records, previous_job_id);
    let mut completed: HashSet<(u32, u64)> = HashSet::new();
    for rec in segment {
        if rec.kind == "depot_completed" {
            if let (Some(depot_id), Some(manifest_id)) = (rec.depot_id, rec.manifest_id) {
                completed.insert((depot_id, manifest_id));
            }
        }
    }
    if completed.is_empty() {
        return empty();
    }
    let manifest_matches = |rec: &Record, depot_id: u32, manifest_id: u64| {
        rec.depot_id == Some(depot_id)
            && (rec.manifest_id.is_none() || rec.manifest_id == Some(manifest_id))
    };
    let mut seed_reports = Vec::new();
    for depot in &req.depots {
        if !completed.contains(&(depot.depot_id, depot.manifest_id)) {
            continue;
        }
        let mut files: HashSet<&str> = HashSet::new();
        for rec in segment {
            if rec.kind == "file_completed"
                && manifest_matches(rec, depot.depot_id, depot.manifest_id)
            {
                if let Some(name) = &rec.name {
                    files.insert(name.as_str());
                }
            }
        }
        seed_reports.push(DepotReport {
            depot_id: depot.depot_id,
            manifest_id: depot.manifest_id,
            ok: true,
            message: String::new(),
            files_completed: files.len() as u64,
            files_skipped: 0,
            files_removed: 0,
            bytes_downloaded: 0,
        });
    }
    let lineage_records: Vec<Record> = segment
        .iter()
        .filter(|rec| {
            rec.kind != "depot_completed"
                && rec.depot_id.is_some_and(|depot_id| {
                    rec.manifest_id
                        .is_none_or(|m| completed.contains(&(depot_id, m)))
                        && completed.iter().any(|(d, _)| *d == depot_id)
                })
        })
        .cloned()
        .collect();
    (completed, seed_reports, lineage_records)
}

/// Validate bound resume-manifest bytes under the install lease (the
/// engine is the sole identity-check owner for consumed manifests; the
/// CLI only supplies the bytes). Every bound depot must be in this job
/// and its bytes must parse with depot/GID identity *present* and equal
/// to the requested depot/manifest — absent identity is rejected here
/// even though unbound legacy manifests may omit it. Called before any
/// journal/spec persistence, so a refusal leaves the saved spec (and any
/// prior finalization ack) untouched and the replacement path in the
/// request is never persisted unvalidated.
fn validate_resume_manifest_bytes(req: &JobRequest) -> Result<()> {
    for (depot_id, bytes) in &req.resume_manifest_bytes {
        let Some(spec) = req.depots.iter().find(|d| d.depot_id == *depot_id) else {
            return Err(OmegaError::Config(format!(
                "resume manifest override for depot {depot_id} is not in this job; refusing to persist an unknown replacement"
            )));
        };
        let parsed = DepotManifest::parse(bytes).map_err(|e| {
            OmegaError::Config(format!(
                "cannot parse resume manifest override for depot {} at {}: {e}",
                spec.depot_id,
                spec.manifest_path.display()
            ))
        })?;
        if parsed.depot_id != Some(DepotId(spec.depot_id))
            || parsed.manifest_id != Some(ManifestId(spec.manifest_id))
        {
            return Err(OmegaError::Config(format!(
                "resume manifest override for depot {} identity does not match saved depot {} manifest {} (manifest carries depot {:?} manifest {:?}; replacement manifests must carry exact depot/GID identity)",
                spec.depot_id,
                spec.depot_id,
                spec.manifest_id,
                parsed.depot_id.map(|d| d.0),
                parsed.manifest_id.map(|m| m.0),
            )));
        }
    }
    Ok(())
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

struct DepotCtx {
    install_order: u64,
    spec: DepotSpec,
    key: DepotKey,
    manifest_bytes: Vec<u8>,
    manifest: DepotManifest,
    output_dir: PathBuf,
    root: Arc<InstallRoot>,
    fetcher: Arc<LazyFetcher>,
    control: Arc<Control>,
    events: mpsc::Sender<OmegaEvent>,
    journal: Arc<Mutex<JournalWriter>>,
    config_lock: Arc<Mutex<()>>,
    dedup: Arc<ChunkDedupCache>,
    cpu_sem: Arc<Semaphore>,
    max_open_reuse_sources: usize,
    file_sem: Arc<Semaphore>,
    prior_records: Arc<Vec<Record>>,
    filelist_lines: Option<Vec<String>>,
    path_owners: Arc<HashMap<PathBuf, u32>>,
    job_verified_bytes: Arc<AtomicU64>,
    available_space_override: Option<u64>,
    verify: bool,
    non_atomic: bool,
}

struct DepotRunResult {
    report: DepotReport,
    records: Vec<Record>,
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

enum FileOutcome {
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

async fn run_depot(ctx: DepotCtx) -> DepotRunResult {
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

// Keep capabilities AND the installation lease alive inside blocking work,
// which Tokio cannot abort once started (even when its awaiting task is gone).
struct FileScope {
    _root: Arc<InstallRoot>,
    content: ContentPath,
    staging: Arc<Directory>,
    _file_permit: OwnedSemaphorePermit,
}

struct FileTask {
    depot_id: u32,
    file_idx: usize,
    file: ManifestFile,
    norm_name: String,
    rel_path: PathBuf,
    scope: Arc<FileScope>,
    dest_path: PathBuf,
    output_dir: PathBuf,
    key: Arc<DepotKey>,
    cas: Arc<Cas>,
    fetcher: Arc<LazyFetcher>,
    depot_cancel: CancellationToken,
    dedup: Arc<ChunkDedupCache>,
    cpu_sem: Arc<Semaphore>,
    max_open_reuse_sources: usize,
    events: mpsc::Sender<OmegaEvent>,
    completed_bytes: Arc<AtomicU64>,
    progress_last_ms: Arc<AtomicU64>,
    verified_bytes: Arc<AtomicU64>,
    job_verified_bytes: Arc<AtomicU64>,
    reused_bytes_total: Arc<AtomicU64>,
    planned_wire_bytes: Arc<AtomicU64>,
    completed_wire_bytes: Arc<AtomicU64>,
    planned_files: Arc<AtomicU64>,
    total_bytes: u64,
    journal_skip_files: Arc<HashSet<String>>,
    stat_hints: Arc<HashMap<String, (u64, u128)>>,
    verify: bool,
    non_atomic: bool,
    available_space_override: Option<u64>,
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

async fn process_one_file(task: FileTask) -> std::result::Result<FileOutcome, String> {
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

/// Helper used by tests/callers to build a manifest file list entry.
pub fn manifest_file(name: &str, size: u64) -> ManifestFile {
    ManifestFile::new(name.replace('/', "\\"), size)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_wire_chunk(key_bytes: &[u8; 32], plaintext: &[u8]) -> (ManifestChunk, Vec<u8>) {
        use aes::cipher::BlockModeEncrypt;
        use aes::Aes256;
        use cbc::cipher::block_padding::{NoPadding, Pkcs7};
        use cbc::cipher::KeyIvInit;
        use sha1::{Digest, Sha1};

        let compressed = zstd::bulk::compress(plaintext, 3).expect("zstd compress");
        let crc = crate::journal::crc32_ieee(&compressed);
        let mut frame = Vec::new();
        frame.extend_from_slice(b"VSZa");
        frame.extend_from_slice(&crc.to_le_bytes());
        frame.extend_from_slice(&compressed);
        frame.extend_from_slice(&crc.to_le_bytes());
        frame.extend_from_slice(&(plaintext.len() as u64).to_le_bytes());
        frame.extend_from_slice(b"zsv");

        let iv = [5u8; 16];
        let enc_iv = cbc::Encryptor::<Aes256>::new_from_slices(key_bytes, &[0u8; 16])
            .unwrap()
            .encrypt_padded_vec::<NoPadding>(&iv);
        let enc_body = cbc::Encryptor::<Aes256>::new_from_slices(key_bytes, &iv)
            .unwrap()
            .encrypt_padded_vec::<Pkcs7>(&frame);
        let mut wire = enc_iv;
        wire.extend_from_slice(&enc_body);

        let sha1: [u8; 20] = Sha1::digest(plaintext).into();
        let meta = ManifestChunk {
            id: ChunkId(sha1),
            checksum: crate::chunk::steam_adler32(plaintext),
            offset: Some(0),
            compressed_size: Some(wire.len() as u32),
            uncompressed_size: plaintext.len() as u32,
        };
        (meta, wire)
    }

    #[tokio::test]
    async fn dedup_cache_coalesces_concurrent_get_or_fetch_and_drops_when_exhausted() {
        use std::sync::atomic::AtomicUsize;
        use wiremock::matchers::{method, path_regex};
        use wiremock::{Mock, MockServer, Request, Respond, ResponseTemplate};

        let key_bytes = [0x42u8; 32];
        let key = DepotKey(key_bytes);
        let plaintext = b"shared-chunk-payload-across-tasks-123456";
        let (chunk_meta, wire) = test_wire_chunk(&key_bytes, plaintext);

        struct CountingResponder {
            body: Vec<u8>,
            hits: Arc<AtomicUsize>,
        }
        impl Respond for CountingResponder {
            fn respond(&self, _req: &Request) -> ResponseTemplate {
                self.hits.fetch_add(1, Ordering::Relaxed);
                ResponseTemplate::new(200)
                    .set_delay(std::time::Duration::from_millis(60))
                    .set_body_bytes(self.body.clone())
            }
        }

        let server = MockServer::start().await;
        let hits = Arc::new(AtomicUsize::new(0));
        Mock::given(method("GET"))
            .and(path_regex(r"^/depot/731/chunk/.*$"))
            .respond_with(CountingResponder {
                body: wire,
                hits: hits.clone(),
            })
            .mount(&server)
            .await;

        let uri = server.uri();
        let host_port = uri.trim_start_matches("http://");
        let (host, port_s) = host_port.split_once(':').unwrap();
        let explicit_server = Server {
            host: host.to_owned(),
            vhost: host.to_owned(),
            port: port_s.parse().unwrap(),
            https: false,
            weighted_load: 1.0,
            allowed_app_ids: Vec::new(),
            kind: "SteamCache".to_owned(),
        };

        let mut req = JobRequest::new(730, PathBuf::from("."));
        req.servers = ServerSource::Explicit(vec![explicit_server]);
        req.allow_anonymous_session = false;
        let (tx, _rx) = mpsc::channel(16);
        let fetcher = Arc::new(LazyFetcher::new(&req, Control::new(4), tx.clone()));
        let cpu_sem = Arc::new(Semaphore::new(2));

        let cache_key = ChunkCacheKey {
            sha1: chunk_meta.id.0,
            size: chunk_meta.uncompressed_size,
            checksum: chunk_meta.checksum,
        };

        // Case A: 2 concurrent callers with remaining_uses = 2 -> 1 HTTP fetch, then empty cache.
        let mut counts = HashMap::new();
        counts.insert(cache_key, 2u32);
        let budget = Arc::new(PayloadBudget::new(PayloadBudget::charge_for(&chunk_meta)));
        let cache = ChunkDedupCache::new(counts, budget.clone());
        let (r1, r2) = tokio::join!(
            cache.get_or_fetch(731, &key, &chunk_meta, &fetcher, &cpu_sem, &tx),
            cache.get_or_fetch(731, &key, &chunk_meta, &fetcher, &cpu_sem, &tx),
        );
        let r1 = r1.unwrap();
        let r2 = r2.unwrap();
        assert_eq!(r1.as_ref(), plaintext);
        assert_eq!(r2.as_ref(), plaintext);
        assert_eq!(hits.load(Ordering::Relaxed), 1);
        // Shared in-flight dedup consumes only one chunk permit and keeps it
        // held until the last consumer drops its payload buffer.
        assert_eq!(budget.available(), 0);
        drop(r1);
        assert_eq!(budget.available(), 0);
        drop(r2);
        assert_eq!(budget.available(), budget.capacity());
        {
            let st = cache.state.lock().unwrap();
            assert!(st.recent_map.is_empty());
            assert!(st.recent_order.is_empty());
            assert!(st.remaining_uses.is_empty());
            assert!(st.inflight.is_empty());
        }

        // Case B: 2 concurrent + 1 sequential caller with remaining_uses = 3 -> still 1 HTTP fetch,
        // cached for the 3rd caller, then evicted completely after the 3rd consumes it.
        hits.store(0, Ordering::Relaxed);
        let mut counts3 = HashMap::new();
        counts3.insert(cache_key, 3u32);
        let budget3 = Arc::new(PayloadBudget::new(PayloadBudget::charge_for(&chunk_meta)));
        let cache3 = ChunkDedupCache::new(counts3, budget3.clone());
        let (b1, b2) = tokio::join!(
            cache3.get_or_fetch(731, &key, &chunk_meta, &fetcher, &cpu_sem, &tx),
            cache3.get_or_fetch(731, &key, &chunk_meta, &fetcher, &cpu_sem, &tx),
        );
        let b1 = b1.unwrap();
        let b2 = b2.unwrap();
        assert_eq!(b1.as_ref(), plaintext);
        assert_eq!(b2.as_ref(), plaintext);
        assert_eq!(hits.load(Ordering::Relaxed), 1);
        assert_eq!(budget3.available(), 0);
        drop((b1, b2));
        // Retention in recent_map does not pin transient transfer permits,
        // so sequential hits proceed cleanly without stalling the budget.
        assert_eq!(budget3.available(), budget3.capacity());
        {
            let st = cache3.state.lock().unwrap();
            assert_eq!(st.recent_map.len(), 1);
            assert_eq!(st.remaining_uses.get(&cache_key).copied(), Some(1));
        }
        let b3 = cache3
            .get_or_fetch(731, &key, &chunk_meta, &fetcher, &cpu_sem, &tx)
            .await
            .unwrap();
        assert_eq!(b3.as_ref(), plaintext);
        assert_eq!(hits.load(Ordering::Relaxed), 1);
        assert_eq!(budget3.available(), budget3.capacity());
        {
            let st = cache3.state.lock().unwrap();
            assert!(st.recent_map.is_empty());
            assert!(st.recent_order.is_empty());
            assert!(st.remaining_uses.is_empty());
            assert!(st.inflight.is_empty());
        }
        assert_eq!(
            cache3.cache_bytes.available_permits(),
            DEDUP_LRU_BYTES - b3.len()
        );
        drop(b3);
        assert_eq!(cache3.cache_bytes.available_permits(), DEDUP_LRU_BYTES);
        fetcher.shutdown().await;
    }

    #[tokio::test]
    async fn payload_budget_enforces_capacity_clamps_oversized_and_releases_on_cancel() {
        let cancel = CancellationToken::new();
        let budget = Arc::new(PayloadBudget::new(100));
        assert_eq!(budget.available(), 100);

        // Normal capacity enforcement.
        let p1 = budget.acquire(60, &cancel).await.unwrap();
        assert_eq!(budget.available(), 40);
        assert!(
            tokio::time::timeout(Duration::from_millis(25), budget.acquire(50, &cancel))
                .await
                .is_err()
        );

        // Dropping an unpolled wait does not consume permits.
        assert_eq!(budget.available(), 40);

        // Cancellation returns cleanly without leaking permits.
        let child_cancel = CancellationToken::new();
        let b_clone = budget.clone();
        let cc = child_cancel.clone();
        let waiter = tokio::spawn(async move { b_clone.acquire(50, &cc).await });
        tokio::time::sleep(Duration::from_millis(15)).await;
        child_cancel.cancel();
        assert_eq!(waiter.await.unwrap().err(), Some("cancelled"));

        // Oversized chunk clamps to budget.capacity() and drains once existing holds drop.
        let b_big = budget.clone();
        let c_big = cancel.clone();
        let big_waiter = tokio::spawn(async move { b_big.acquire(250, &c_big).await });
        tokio::time::sleep(Duration::from_millis(15)).await;
        assert!(!big_waiter.is_finished());

        drop(p1);
        let p_big = big_waiter.await.unwrap().unwrap();
        assert_eq!(budget.available(), 0);
        drop(p_big);
        assert_eq!(budget.available(), 100);

        // Accounting unit picks max(uncompressed, compressed).
        let normal = ManifestChunk {
            id: ChunkId([1u8; 20]),
            checksum: 0,
            offset: None,
            compressed_size: Some(400),
            uncompressed_size: 1024,
        };
        assert_eq!(PayloadBudget::charge_for(&normal), 1024);
        let larger_wire = ManifestChunk {
            compressed_size: Some(1100),
            ..normal.clone()
        };
        assert_eq!(PayloadBudget::charge_for(&larger_wire), 1100);
        let missing_wire = ManifestChunk {
            compressed_size: None,
            ..normal
        };
        assert_eq!(PayloadBudget::charge_for(&missing_wire), 1024);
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

    #[test]
    fn job_request_default_speed_limit_is_unspecified() {
        // Backwards compat: existing `JobRequest::new` callers get None
        // (unspecified), which the engine resolves against the caller's
        // Control — never an invented cap, and `Some(0)` stays available
        // as the explicit-unlimited override.
        let req = JobRequest::new(480, PathBuf::from("."));
        assert_eq!(req.speed_limit_bps, None);
        assert_eq!(req.max_concurrency, 16);
    }

    #[test]
    fn job_started_and_progress_serialize_configured_telemetry() {
        // Machine consumers display the *configured* cap and the live
        // concurrency from these fields verbatim — they must be present
        // and truthful (0 = unlimited), not left for callers to guess.
        let started = OmegaEvent::JobStarted {
            job_id: "job-1".to_owned(),
            depots: 2,
            intent_id: None,
            speed_limit_bps: 262_144,
            current_concurrency: 16,
            requested_cell_id: 7,
            server_source: "directory",
        };
        let json = serde_json::to_value(&started).unwrap();
        assert_eq!(json["type"], "job_started");
        assert_eq!(json["speed_limit_bps"], 262_144);
        assert_eq!(json["current_concurrency"], 16);
        assert_eq!(json["requested_cell_id"], 7);
        assert_eq!(json["server_source"], "directory");

        let progress = OmegaEvent::Progress {
            depot_id: 731,
            completed_bytes: 10,
            total_bytes: 100,
            wire_bytes_total: 10,
            verified_bytes: 0,
            reused_bytes: 0,
            planned_wire_bytes: 100,
            completed_wire_bytes: 0,
            planned_files: 1,
            speed_limit_bps: 262_144,
            current_concurrency: 3,
        };
        let json = serde_json::to_value(&progress).unwrap();
        assert_eq!(json["speed_limit_bps"], 262_144);
        assert_eq!(json["current_concurrency"], 3);

        // Unlimited is reported explicitly as 0, never omitted/guessed.
        let unlimited = serde_json::to_value(&OmegaEvent::JobStarted {
            job_id: "job-2".to_owned(),
            depots: 1,
            intent_id: None,
            speed_limit_bps: 0,
            current_concurrency: 1,
            requested_cell_id: 0,
            server_source: "lancache",
        })
        .unwrap();
        assert_eq!(unlimited["speed_limit_bps"], 0);
        // Non-Directory routes report cell 0 AND their route kind, so
        // consumers show N/A rather than a directory Auto.
        assert_eq!(unlimited["requested_cell_id"], 0);
        assert_eq!(unlimited["server_source"], "lancache");
    }
}
