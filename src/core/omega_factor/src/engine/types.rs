use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;

use serde::{Deserialize, Serialize};

use crate::cdn::{default_dir_cache_path, Server};
use crate::error::{OmegaError, Result};
use crate::jobspec::InstallIntent;
use crate::manifest::{DepotManifest, ManifestFile};
use crate::session::TokenBroker;
use crate::types::DepotKey;

/// Non-atomic (direct in-place) writes are rejected before any install or
/// network work: with moved-chunk reuse the output and the source are the
/// same inode (`[A, B] -> [B, A]`), so copying B over A destroys the source
/// chunk still needed for the later copy, and the assembled-file SHA-1
/// failure path then unlinks the installed destination itself. Atomic
/// staging + rename is the only supported mode; this flag is retained only
/// so old specs/commands fail loudly with an actionable retry instead of
/// silently corrupting data.
pub const NON_ATOMIC_REJECTED: &str = "-non-atomic is rejected: direct in-place writes are unsafe with moved-chunk reuse (same-inode reorder destroys source chunks and can delete the destination); retry atomically without -non-atomic (staging + rename)";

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
    /// Per-file assembly and planned transfer sizes after reuse decisions.
    FilePlan {
        depot_id: u32,
        filename: String,
        /// Uncompressed file size, including reused bytes.
        total_bytes: u64,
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
        /// Bytes being hashed by in-flight probes right now (not
        /// cumulative): rises during a probe hash, returns to 0 when it
        /// ends. Lets drivers credit probe work without the cumulative
        /// verified_bytes counter saturating the bar.
        #[serde(default)]
        hashing_bytes: u64,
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
        /// Normalized path matching FilePlan within this depot.
        filename: String,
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

/// Helper used by tests/callers to build a manifest file list entry.
pub fn manifest_file(name: &str, size: u64) -> ManifestFile {
    ManifestFile::new(name.replace('/', "\\"), size)
}

#[cfg(test)]
mod tests {
    use super::*;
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
            hashing_bytes: 0,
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
