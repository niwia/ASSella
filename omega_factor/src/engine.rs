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
use std::io::Write;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use bytes::Bytes;
use futures_util::stream::{FuturesUnordered, StreamExt};
use serde::Serialize;
use steamroom::depot::chunk::{self, ChunkError};
use steamroom::depot::manifest::{DepotManifest, ManifestChunk, ManifestFile};
use steamroom::depot::{ChunkId, DepotId, DepotKey, ManifestId};
use steamroom::enums::DepotFileFlags;
use steamroom::util::checksum::Sha1Hash;
use steamroom_client::depot_config::DepotConfig;
use steamroom_client::download::FileFilter;
use tokio::sync::{mpsc, Mutex, OnceCell, Semaphore};
use tokio::task::JoinSet;
use tokio_util::sync::CancellationToken;

use crate::cdn::Server;
use crate::error::{OmegaError, Result};
use crate::fetcher::{build_client, spawn_aimd_controller, Control, FetchError, SmartFetcher};
use crate::journal::{incomplete_completed_files, replay, JournalWriter, Record};
use crate::planner::{
    build_cas, chunk_offsets, copy_coalesced_runs, create_symlink, file_matches_sha1,
    load_chunk_idx, load_previous_manifest, plan_file_reuse, prune_removed_files,
    reconcile_executable, remove_stale_symlink, replace_file, sanitize_rel_path,
    verify_open_file_sha1, Cas, ChunkSource, ReuseRequest, SymlinkOutcome,
};

const FILE_WINDOW: usize = 32;
const CHUNK_WINDOW: usize = 48;
const DEDUP_LRU_CAP: usize = 32;

/// One depot to download: a local manifest file plus its hex depot key.
#[derive(Clone, Debug)]
pub struct DepotSpec {
    pub depot_id: u32,
    pub manifest_id: u64,
    pub manifest_path: PathBuf,
    pub key_hex: String,
}

#[derive(Clone, Debug)]
pub enum ServerSource {
    /// Steam public directory for `cell_id` (0 = caller geolocation).
    Directory { cell_id: u32 },
    /// Explicit ordered server list (LAN cache fixtures, tests).
    Explicit(Vec<Server>),
    /// LAN-cache host detected via `lancache.steamcontent.com` DNS.
    Lancache,
}

#[derive(Clone, Debug)]
pub struct JobRequest {
    pub app_id: u32,
    pub depots: Vec<DepotSpec>,
    pub output_dir: PathBuf,
    /// Global network concurrency (live-adjustable via [`Control`]).
    pub max_concurrency: usize,
    /// Optional live AIMD range `(min, max)` adjusting `Control::set_limit`.
    pub auto_concurrency: Option<(usize, usize)>,
    /// SHA-verify every chunk/file on disk, ignoring journal shortcuts.
    pub verify: bool,
    /// Write directly into destination files instead of staging+rename.
    pub non_atomic: bool,
    /// Optional filelist path (`regex:` prefixes supported by the filter).
    pub filelist: Option<PathBuf>,
    pub servers: ServerSource,
    pub proxy: Option<String>,
}

impl JobRequest {
    pub fn new(app_id: u32, output_dir: PathBuf) -> Self {
        Self {
            app_id,
            depots: Vec::new(),
            output_dir,
            max_concurrency: 16,
            auto_concurrency: None,
            verify: false,
            non_atomic: false,
            filelist: None,
            servers: ServerSource::Directory { cell_id: 0 },
            proxy: None,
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
    },
    DepotStarted {
        depot_id: u32,
        manifest_id: u64,
        total_bytes: u64,
        total_files: u64,
    },
    Progress {
        depot_id: u32,
        completed_bytes: u64,
        total_bytes: u64,
        wire_bytes_total: u64,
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
    if hex.len() != 64 {
        return Err(OmegaError::InvalidKey(format!(
            "expected 64 hex chars, got {}",
            hex.len()
        )));
    }
    let mut key = [0u8; 32];
    for i in 0..32 {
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

async fn resolve_servers(
    client: &reqwest::Client,
    source: &ServerSource,
    app_id: u32,
    has_proxy: bool,
) -> Result<Vec<Server>> {
    let servers = match source {
        ServerSource::Explicit(list) => list.clone(),
        ServerSource::Lancache => {
            if has_proxy {
                return Err(OmegaError::Config(
                    "cannot use -use-lancache together with -proxy (local DNS probe would bypass proxy)"
                        .to_owned(),
                ));
            }
            let ip = steamroom::cdn::lancache::detect().ok_or_else(|| {
                OmegaError::Config(
                    "LAN cache requested but lancache.steamcontent.com did not resolve \
                     to a private/LAN address"
                        .to_owned(),
                )
            })?;
            vec![Server {
                host: ip.to_string(),
                vhost: "lancache.steamcontent.com".to_owned(),
                port: 80,
                https: false,
                weighted_load: 0.0,
                allowed_app_ids: Vec::new(),
                kind: "lancache".to_owned(),
            }]
        }
        ServerSource::Directory { cell_id } => {
            crate::cdn::fetch_directory(client, *cell_id).await?
        }
    };
    let servers: Vec<Server> = servers
        .into_iter()
        .filter(|s| s.serves_app(app_id))
        .collect();
    if servers.is_empty() {
        return Err(OmegaError::NoServers);
    }
    Ok(servers)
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

struct LazyFetcher {
    app_id: u32,
    source: ServerSource,
    proxy: Option<String>,
    control: Arc<Control>,
    auto_concurrency: Option<(usize, usize)>,
    inner: OnceCell<Arc<SmartFetcher>>,
    aimd_stop: CancellationToken,
    aimd_handle: std::sync::Mutex<Option<tokio::task::JoinHandle<()>>>,
}

impl LazyFetcher {
    fn new(
        app_id: u32,
        source: ServerSource,
        proxy: Option<String>,
        control: Arc<Control>,
        auto_concurrency: Option<(usize, usize)>,
    ) -> Self {
        Self {
            app_id,
            source,
            proxy,
            control,
            auto_concurrency,
            inner: OnceCell::new(),
            aimd_stop: CancellationToken::new(),
            aimd_handle: std::sync::Mutex::new(None),
        }
    }

    async fn get(&self) -> std::result::Result<&Arc<SmartFetcher>, FetchError> {
        self.inner
            .get_or_try_init(|| async {
                let http = build_client(self.proxy.as_deref())
                    .map_err(|e| FetchError::Transient(e.to_string()))?;
                let servers = resolve_servers(&http, &self.source, self.app_id, self.proxy.is_some())
                    .await
                    .map_err(|e| FetchError::Transient(e.to_string()))?;
                let sf = Arc::new(SmartFetcher::new(
                    http,
                    servers,
                    self.app_id,
                    self.control.clone(),
                ));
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
                Ok(sf)
            })
            .await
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

    async fn shutdown(&self) {
        self.aimd_stop.cancel();
        let h = self.aimd_handle.lock().ok().and_then(|mut s| s.take());
        if let Some(h) = h {
            let _ = h.await;
        }
    }
}

// ---------------------------------------------------------------------------
// Job-global chunk deduplication cache (in-flight coalescing + count-gated LRU)
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Eq, PartialEq, Hash)]
struct ChunkCacheKey {
    sha1: [u8; 20],
    size: u32,
    checksum: u32,
}

type SharedChunkCell = Arc<OnceCell<std::result::Result<Bytes, String>>>;

struct DedupState {
    inflight: HashMap<(u32, ChunkCacheKey), SharedChunkCell>,
    recent_order: VecDeque<ChunkCacheKey>,
    recent_map: HashMap<ChunkCacheKey, Bytes>,
    /// Remaining occurrences across all depots in this job; only chunks with
    /// remaining uses > 0 are retained in `recent_map` (unique chunks use 0 RAM).
    remaining_uses: HashMap<ChunkCacheKey, u32>,
}

struct ChunkDedupCache {
    state: std::sync::Mutex<DedupState>,
}

impl ChunkDedupCache {
    fn new(remaining_uses: HashMap<ChunkCacheKey, u32>) -> Self {
        Self {
            state: std::sync::Mutex::new(DedupState {
                inflight: HashMap::new(),
                recent_order: VecDeque::new(),
                recent_map: HashMap::new(),
                remaining_uses,
            }),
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
    ) -> std::result::Result<Bytes, String> {
        let unidentified = chunk_meta.id.0 == [0u8; 20];
        if unidentified {
            return fetch_decrypt_verify(depot_id, depot_key, chunk_meta, fetcher, cpu_sem, events)
                .await;
        }

        let key = ChunkCacheKey {
            sha1: chunk_meta.id.0,
            size: chunk_meta.uncompressed_size,
            checksum: chunk_meta.checksum,
        };

        let cell: SharedChunkCell = {
            let mut st = self.state.lock().map_err(|_| "dedup lock poisoned".to_owned())?;
            if let Some(cached) = st.recent_map.get(&key).cloned() {
                if let Some(rem) = st.remaining_uses.get_mut(&key) {
                    *rem = rem.saturating_sub(1);
                    if *rem == 0 {
                        st.recent_map.remove(&key);
                        st.remaining_uses.remove(&key);
                    }
                }
                return Ok(cached);
            }
            st.inflight
                .entry((depot_id, key))
                .or_insert_with(|| Arc::new(OnceCell::new()))
                .clone()
        };

        let res = cell
            .get_or_init(|| async {
                fetch_decrypt_verify(depot_id, depot_key, chunk_meta, fetcher, cpu_sem, events)
                    .await
            })
            .await
            .clone();

        {
            if let Ok(mut st) = self.state.lock() {
                if let Some(cur) = st.inflight.get(&(depot_id, key)) {
                    if Arc::ptr_eq(cur, &cell) {
                        st.inflight.remove(&(depot_id, key));
                    }
                }
                if let Ok(ref bytes) = res {
                    let rem = st.remaining_uses.get(&key).copied().unwrap_or(0);
                    // Only retain if this chunk appears > 1 time in the job.
                    if rem > 1 && !st.recent_map.contains_key(&key) {
                        st.remaining_uses.insert(key, rem - 1);
                        if st.recent_order.len() >= DEDUP_LRU_CAP {
                            if let Some(old) = st.recent_order.pop_front() {
                                st.recent_map.remove(&old);
                            }
                        }
                        st.recent_order.push_back(key);
                        st.recent_map.insert(key, bytes.clone());
                    } else if rem <= 1 {
                        st.remaining_uses.remove(&key);
                    }
                }
            }
        }

        res
    }
}

/// Fetch one chunk, decrypt/decompress/verify on the CPU blocking pool.
/// Retries once on crypto/checksum corruption (bad CDN edge response) before
/// failing fast for wrong depot key / permanent corruption.
async fn fetch_decrypt_verify(
    depot_id: u32,
    depot_key: &DepotKey,
    chunk_meta: &ManifestChunk,
    fetcher: &Arc<LazyFetcher>,
    cpu_sem: &Arc<Semaphore>,
    events: &mpsc::Sender<OmegaEvent>,
) -> std::result::Result<Bytes, String> {
    let smart = match fetcher.get().await {
        Ok(f) => f,
        Err(e) => return Err(e.to_string()),
    };
    let did = DepotId(depot_id);
    for attempt in 0..2 {
        let raw = match smart.fetch_chunk_ex(did, &chunk_meta.id).await {
            Ok(b) => b,
            Err(FetchError::Cancelled) => return Err("cancelled".to_owned()),
            Err(FetchError::AuthRequired(m)) | Err(FetchError::NotFound(m)) => return Err(m),
            Err(FetchError::Transient(m)) => {
                let _ = events
                    .send(OmegaEvent::ChunkFailed {
                        depot_id,
                        message: m.clone(),
                    })
                    .await;
                return Err(m);
            }
        };

        let _cpu_permit = cpu_sem
            .acquire()
            .await
            .map_err(|_| "cpu pool closed".to_owned())?;
        let key_clone = depot_key.clone();
        let expected_size = chunk_meta.uncompressed_size;
        let expected_checksum = chunk_meta.checksum;
        let expected_id = chunk_meta.id.clone();

        let processed = tokio::task::spawn_blocking(move || -> std::result::Result<Bytes, (bool, String)> {
            let plain = match chunk::process_chunk(&raw, &key_clone, expected_size, expected_checksum) {
                Ok(p) => p,
                Err(e) => {
                    let is_crypto = matches!(
                        e,
                        ChunkError::Crypto(_)
                            | ChunkError::ChecksumMismatch { .. }
                            | ChunkError::SizeMismatch { .. }
                    );
                    return Err((is_crypto, e.to_string()));
                }
            };
            if expected_id != ChunkId([0u8; 20]) {
                let actual = Sha1Hash::compute(&plain).0;
                if actual != expected_id.0 {
                    return Err((true, format!("chunk SHA-1 mismatch for {expected_id}")));
                }
            }
            Ok(Bytes::from(plain))
        })
        .await
        .map_err(|e| format!("decrypt task panicked: {e}"))?;

        match processed {
            Ok(bytes) => return Ok(bytes),
            Err((retryable_corrupt, msg)) => {
                let _ = events
                    .send(OmegaEvent::ChunkFailed {
                        depot_id,
                        message: msg.clone(),
                    })
                    .await;
                if !retryable_corrupt || attempt == 1 {
                    return Err(format!(
                        "chunk decryption/verification failed (wrong depot key or corrupt chunk): {msg}"
                    ));
                }
            }
        }
    }
    Err("chunk decryption/verification exhausted".to_owned())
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

/// Run a full job. Events are streamed on `events`; the returned report is
/// the authoritative result. Cancellation/pause/concurrency/speed are
/// driven through `control` while this future runs.
pub async fn run_job(
    req: JobRequest,
    control: Arc<Control>,
    events: mpsc::Sender<OmegaEvent>,
) -> Result<JobReport> {
    if req.depots.is_empty() {
        return Err(OmegaError::Config("job has no depots".to_owned()));
    }
    validate_server_source(&req.servers, req.proxy.is_some())?;

    let job_id = job_id_now();
    std::fs::create_dir_all(&req.output_dir)?;
    let _ = events
        .send(OmegaEvent::JobStarted {
            job_id: job_id.clone(),
            depots: req.depots.len(),
        })
        .await;

    let fetcher = Arc::new(LazyFetcher::new(
        req.app_id,
        req.servers.clone(),
        req.proxy.clone(),
        control.clone(),
        req.auto_concurrency,
    ));

    let journal_path = req.output_dir.join(".omega").join("journal.log");
    let prior_records = replay(&journal_path).map(|(r, _)| r).unwrap_or_default();
    let journal = Arc::new(Mutex::new(
        JournalWriter::create(&journal_path).map_err(OmegaError::Io)?,
    ));
    {
        let mut j = journal.lock().await;
        let _ = j.write_record(&Record::job_started(&job_id, req.depots.len()));
        let _ = j.sync();
    }

    let filelist_lines: Option<Vec<String>> = match &req.filelist {
        Some(path) => {
            let text = std::fs::read_to_string(path)
                .map_err(|_| OmegaError::ReadFile { path: path.clone() })?;
            Some(
                text.lines()
                    .map(|l| l.trim().to_owned())
                    .filter(|l| !l.is_empty() && !l.starts_with('#'))
                    .collect(),
            )
        }
        None => None,
    };

    // Parse manifests upfront so we can count duplicate chunks across all
    // depots (unique chunks take 0 bytes in the dedup cache). Invalid depots
    // are isolated and reported cleanly without aborting siblings.
    let mut prepared: Vec<PreparedDepot> = Vec::new();
    let mut early_reports: Vec<DepotReport> = Vec::new();
    let mut chunk_counts: HashMap<ChunkCacheKey, u32> = HashMap::new();

    for spec in &req.depots {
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
        let manifest_bytes = match std::fs::read(&spec.manifest_path) {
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
        };
        let manifest = match load_manifest(&manifest_bytes, &key) {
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
        for f in &manifest.files {
            for c in &f.chunks {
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
        prepared.push(PreparedDepot {
            spec: spec.clone(),
            key,
            manifest_bytes,
            manifest,
        });
    }
    // Drop entries with count == 1 so unique chunks occupy zero cache entries.
    chunk_counts.retain(|_, count| *count > 1);

    let config_lock = Arc::new(Mutex::new(()));
    let dedup = Arc::new(ChunkDedupCache::new(chunk_counts));
    let cpu_threads = std::thread::available_parallelism()
        .map(|n| n.get().saturating_sub(1).max(1))
        .unwrap_or(2);
    let cpu_sem = Arc::new(Semaphore::new(cpu_threads));
    let prior_records = Arc::new(prior_records);

    let mut set: JoinSet<DepotReport> = JoinSet::new();
    for prep in prepared {
        let ctx = DepotCtx {
            spec: prep.spec,
            key: prep.key,
            manifest_bytes: prep.manifest_bytes,
            manifest: prep.manifest,
            output_dir: req.output_dir.clone(),
            fetcher: fetcher.clone(),
            control: control.clone(),
            events: events.clone(),
            journal: journal.clone(),
            config_lock: config_lock.clone(),
            dedup: dedup.clone(),
            cpu_sem: cpu_sem.clone(),
            prior_records: prior_records.clone(),
            filelist_lines: filelist_lines.clone(),
            verify: req.verify,
            non_atomic: req.non_atomic,
        };
        set.spawn(async move { run_depot(ctx).await });
    }

    let mut reports: Vec<DepotReport> = early_reports;
    while let Some(joined) = set.join_next().await {
        match joined {
            Ok(report) => reports.push(report),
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
    reports.sort_by_key(|r| r.depot_id);

    fetcher.shutdown().await;

    let report = JobReport {
        job_id: job_id.clone(),
        depots: reports,
        wire_bytes: fetcher.wire_bytes(),
        chunks_fetched: fetcher.fetched_chunks(),
        retries: fetcher.retries(),
    };
    {
        let mut j = journal.lock().await;
        let _ = j.write_record(&Record::job_finished(&job_id, report.success()));
        let _ = j.sync();
    }
    let _ = events
        .send(OmegaEvent::JobFinished {
            job_id,
            success: report.success(),
            wire_bytes: report.wire_bytes,
            chunks_fetched: report.chunks_fetched,
            retries: report.retries,
        })
        .await;
    Ok(report)
}

struct DepotCtx {
    spec: DepotSpec,
    key: DepotKey,
    manifest_bytes: Vec<u8>,
    manifest: DepotManifest,
    output_dir: PathBuf,
    fetcher: Arc<LazyFetcher>,
    control: Arc<Control>,
    events: mpsc::Sender<OmegaEvent>,
    journal: Arc<Mutex<JournalWriter>>,
    config_lock: Arc<Mutex<()>>,
    dedup: Arc<ChunkDedupCache>,
    cpu_sem: Arc<Semaphore>,
    prior_records: Arc<Vec<Record>>,
    filelist_lines: Option<Vec<String>>,
    verify: bool,
    non_atomic: bool,
}

impl DepotCtx {
    async fn fail(&self, message: String) -> DepotReport {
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
        DepotReport {
            depot_id: self.spec.depot_id,
            manifest_id: self.spec.manifest_id,
            ok: false,
            message,
            files_completed: 0,
            files_skipped: 0,
            files_removed: 0,
            bytes_downloaded: 0,
        }
    }
}

enum FileOutcome {
    Completed { name: String, bytes: u64 },
    Skipped { name: String, bytes: u64 },
}

async fn run_depot(ctx: DepotCtx) -> DepotReport {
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

    let total_bytes: u64 = manifest
        .files
        .iter()
        .filter(|f| filter.matches(&f.filename))
        .map(|f| f.size)
        .sum();
    let total_files: u64 = manifest
        .files
        .iter()
        .filter(|f| filter.matches(&f.filename))
        .count() as u64;

    let _ = ctx
        .events
        .send(OmegaEvent::DepotStarted {
            depot_id: ctx.spec.depot_id,
            manifest_id: ctx.spec.manifest_id,
            total_bytes,
            total_files,
        })
        .await;
    {
        let mut j = ctx.journal.lock().await;
        let _ = j.write_record(&Record::depot_started(
            ctx.spec.depot_id,
            ctx.spec.manifest_id,
        ));
    }

    // Load previous manifest + CAS safely under config_lock.
    let old_manifest: Option<DepotManifest> = {
        let _guard = ctx.config_lock.lock().await;
        let prev =
            load_previous_manifest(&ctx.output_dir, depot_id, manifest_id, &key);
        let mut cfg = DepotConfig::load(&ctx.output_dir);
        cfg.set_installing(depot_id, manifest_id, &key);
        let _ = cfg.save(&ctx.output_dir);
        prev
    };
    let cas = Arc::new(
        old_manifest
            .as_ref()
            .map(build_cas)
            .unwrap_or_default(),
    );

    let journal_skip_files: Arc<HashSet<String>> = if ctx.verify {
        Arc::new(HashSet::new())
    } else {
        Arc::new(incomplete_completed_files(
            &ctx.prior_records,
            ctx.spec.depot_id,
            ctx.spec.manifest_id,
        ))
    };

    let staging_dir = ctx
        .output_dir
        .join(".omega")
        .join("staging")
        .join(ctx.spec.depot_id.to_string());
    if !ctx.non_atomic {
        if let Err(e) = std::fs::create_dir_all(&staging_dir) {
            return ctx.fail(format!("create staging dir: {e}")).await;
        }
    }

    let completed_bytes = Arc::new(AtomicU64::new(0));
    let mut dir_cache: HashSet<PathBuf> = HashSet::new();
    let mut files_completed = 0u64;
    let mut files_skipped = 0u64;
    let mut bytes_downloaded = 0u64;
    let mut last_progress = Instant::now();
    let mut last_pct: i64 = -1;

    let mut active = FuturesUnordered::new();
    let mut file_iter = manifest.files.iter().enumerate().peekable();
    let mut fatal_err: Option<String> = None;

    let key = Arc::new(key);
    let staging_dir = Arc::new(staging_dir);
    let depot_cancel = ctx.control.cancel_token().child_token();

    while (file_iter.peek().is_some() && fatal_err.is_none() && !depot_cancel.is_cancelled())
        || !active.is_empty()
    {
        while active.len() < FILE_WINDOW && fatal_err.is_none() && !depot_cancel.is_cancelled() {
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
            let dest_path = ctx.output_dir.join(&rel);
            let flags = DepotFileFlags::from_bits_retain(file.flags);

            // Handle directories eagerly so parent directories exist cleanly.
            if flags.is_directory() {
                if !dir_cache.contains(&dest_path) {
                    if let Err(e) = std::fs::create_dir_all(&dest_path) {
                        fatal_err = Some(format!("mkdir {}: {e}", dest_path.display()));
                        break;
                    }
                    dir_cache.insert(dest_path);
                }
                continue;
            }
            if let Some(parent) = dest_path.parent() {
                if !dir_cache.contains(parent) {
                    if let Err(e) = std::fs::create_dir_all(parent) {
                        fatal_err = Some(format!("mkdir {}: {e}", parent.display()));
                        break;
                    }
                    dir_cache.insert(parent.to_path_buf());
                }
            }

            let file = file.clone();
            let output_dir = ctx.output_dir.clone();
            let staging_dir = staging_dir.clone();
            let key = key.clone();
            let cas = cas.clone();
            let fetcher = ctx.fetcher.clone();
            let dedup = ctx.dedup.clone();
            let cpu_sem = ctx.cpu_sem.clone();
            let events = ctx.events.clone();
            let journal_skip_files = journal_skip_files.clone();
            let completed_bytes_c = completed_bytes.clone();
            let depot_cancel_c = depot_cancel.clone();
            let depot_id_u32 = ctx.spec.depot_id;
            let verify = ctx.verify;
            let non_atomic = ctx.non_atomic;

            active.push(tokio::spawn(async move {
                process_one_file(FileTask {
                    depot_id: depot_id_u32,
                    file_idx,
                    file,
                    norm_name,
                    dest_path,
                    output_dir,
                    staging_dir,
                    key,
                    cas,
                    fetcher,
                    depot_cancel: depot_cancel_c,
                    dedup,
                    cpu_sem,
                    events,
                    completed_bytes: completed_bytes_c,
                    total_bytes,
                    journal_skip_files,
                    verify,
                    non_atomic,
                })
                .await
            }));
        }

        if let Some(joined) = active.next().await {
            match joined {
                Ok(Ok(FileOutcome::Completed { name, bytes })) => {
                    files_completed += 1;
                    bytes_downloaded += bytes;
                    {
                        let mut j = ctx.journal.lock().await;
                        let _ = j.write_record(&Record::file_completed(
                            ctx.spec.depot_id,
                            ctx.spec.manifest_id,
                            &name,
                        ));
                    }
                    let _ = ctx
                        .events
                        .send(OmegaEvent::FileCompleted {
                            depot_id: ctx.spec.depot_id,
                            filename: name,
                        })
                        .await;
                }
                Ok(Ok(FileOutcome::Skipped { name, bytes })) => {
                    files_skipped += 1;
                    bytes_downloaded += bytes;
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
                    })
                    .await;
            }
        }
    }

    if ctx.control.is_cancelled() && fatal_err.is_none() {
        fatal_err = Some("cancelled".to_owned());
    }

    if let Some(err) = fatal_err {
        // Clear installing marker cleanly under lock, preserve staging for resume.
        let _guard = ctx.config_lock.lock().await;
        let mut cfg = DepotConfig::load(&ctx.output_dir);
        if let Some(info) = cfg.depots.get_mut(&ctx.spec.depot_id) {
            info.installing = None;
        }
        let _ = cfg.save(&ctx.output_dir);
        return ctx.fail(err).await;
    }

    // Remove staging dir for this completed depot.
    if !ctx.non_atomic {
        let _ = std::fs::remove_dir_all(&*staging_dir);
    }

    // Prune stale files from old manifest.
    let mut files_removed = 0u64;
    if let Some(old) = &old_manifest {
        let removed = prune_removed_files(&ctx.output_dir, old, &manifest);
        files_removed = removed.len() as u64;
        for name in removed {
            let _ = ctx
                .events
                .send(OmegaEvent::FileRemoved {
                    depot_id: ctx.spec.depot_id,
                    filename: name,
                })
                .await;
        }
    }

    // Final progress 100% + journal + DepotConfig update.
    let _ = ctx
        .events
        .send(OmegaEvent::Progress {
            depot_id: ctx.spec.depot_id,
            completed_bytes: total_bytes,
            total_bytes,
            wire_bytes_total: ctx.fetcher.wire_bytes(),
        })
        .await;
    {
        let mut j = ctx.journal.lock().await;
        let _ = j.write_record(&Record::depot_completed(
            ctx.spec.depot_id,
            ctx.spec.manifest_id,
            bytes_downloaded,
        ));
        let _ = j.sync();
    }
    {
        let _guard = ctx.config_lock.lock().await;
        let _ = DepotConfig::save_manifest_decompressed(
            &ctx.output_dir,
            depot_id,
            manifest_id,
            &manifest_bytes,
        );
        let mut cfg = DepotConfig::load(&ctx.output_dir);
        cfg.set_installed(depot_id, manifest_id, &key);
        let _ = cfg.save(&ctx.output_dir);
    }
    let _ = ctx
        .events
        .send(OmegaEvent::DepotFinished {
            depot_id: ctx.spec.depot_id,
            files_completed,
            files_skipped,
            files_removed,
            bytes_downloaded,
        })
        .await;

    DepotReport {
        depot_id: ctx.spec.depot_id,
        manifest_id: ctx.spec.manifest_id,
        ok: true,
        message: String::new(),
        files_completed,
        files_skipped,
        files_removed,
        bytes_downloaded,
    }
}

struct FileTask {
    depot_id: u32,
    file_idx: usize,
    file: ManifestFile,
    norm_name: String,
    dest_path: PathBuf,
    output_dir: PathBuf,
    staging_dir: Arc<PathBuf>,
    key: Arc<DepotKey>,
    cas: Arc<Cas>,
    fetcher: Arc<LazyFetcher>,
    depot_cancel: CancellationToken,
    dedup: Arc<ChunkDedupCache>,
    cpu_sem: Arc<Semaphore>,
    events: mpsc::Sender<OmegaEvent>,
    completed_bytes: Arc<AtomicU64>,
    total_bytes: u64,
    journal_skip_files: Arc<HashSet<String>>,
    verify: bool,
    non_atomic: bool,
}

async fn process_one_file(task: FileTask) -> std::result::Result<FileOutcome, String> {
    if task.depot_cancel.is_cancelled() {
        return Err("cancelled".to_owned());
    }

    let flags = DepotFileFlags::from_bits_retain(task.file.flags);
    if flags.is_symlink() || task.file.link_target.is_some() {
        let install_dir = task.output_dir.clone();
        let dest = task.dest_path.clone();
        let target = task.file.link_target.clone();
        let outcome =
            tokio::task::spawn_blocking(move || create_symlink(&install_dir, &dest, target.as_deref()))
                .await
                .map_err(|e| format!("symlink task failed: {e}"))?
                .map_err(|e| format!("symlink {}: {e}", task.norm_name))?;
        return Ok(match outcome {
            SymlinkOutcome::Created => FileOutcome::Completed {
                name: task.norm_name,
                bytes: 0,
            },
            SymlinkOutcome::Unchanged | SymlinkOutcome::Skipped => FileOutcome::Skipped {
                name: task.norm_name,
                bytes: 0,
            },
        });
    }

    if task.file.size == 0 && task.file.chunks.is_empty() {
        let dest = task.dest_path.clone();
        let verify = task.verify;
        let already_empty = tokio::task::spawn_blocking(move || -> std::result::Result<bool, String> {
            if let Ok(meta) = std::fs::symlink_metadata(&dest) {
                if meta.file_type().is_file() && meta.len() == 0 {
                    reconcile_executable(&dest, flags)
                        .map_err(|e| format!("chmod {}: {e}", dest.display()))?;
                    if verify {
                        return Ok(true);
                    }
                    return Ok(true);
                }
            }
            remove_stale_symlink(&dest).map_err(|e| format!("unlink {}: {e}", dest.display()))?;
            std::fs::write(&dest, []).map_err(|e| format!("write {}: {e}", dest.display()))?;
            reconcile_executable(&dest, flags)
                .map_err(|e| format!("chmod {}: {e}", dest.display()))?;
            Ok(false)
        })
        .await
        .map_err(|e| format!("empty file task panicked: {e}"))??;

        return Ok(if already_empty {
            FileOutcome::Skipped {
                name: task.norm_name,
                bytes: 0,
            }
        } else {
            FileOutcome::Completed {
                name: task.norm_name,
                bytes: 0,
            }
        });
    }

    // Fast-skip via interrupted journal (when !verify) OR whole-file SHA-1 match.
    let can_journal_skip = !task.verify && task.journal_skip_files.contains(&task.norm_name);
    let expected_size = task.file.size;
    let sha_content = task.file.sha_content;
    let dest_check = task.dest_path.clone();

    let skipped_unchanged = {
        let _cpu = task
            .cpu_sem
            .acquire()
            .await
            .map_err(|_| "cpu pool closed".to_owned())?;
        tokio::task::spawn_blocking(move || -> std::result::Result<bool, String> {
            if can_journal_skip {
                if let Ok(meta) = std::fs::symlink_metadata(&dest_check) {
                    if meta.file_type().is_file() && meta.len() == expected_size {
                        reconcile_executable(&dest_check, flags)
                            .map_err(|e| format!("chmod {}: {e}", dest_check.display()))?;
                        return Ok(true);
                    }
                }
            }
            if file_matches_sha1(&dest_check, expected_size, sha_content.as_ref()) {
                reconcile_executable(&dest_check, flags)
                    .map_err(|e| format!("chmod {}: {e}", dest_check.display()))?;
                return Ok(true);
            }
            Ok(false)
        })
        .await
        .map_err(|e| format!("verify task panicked: {e}"))??
    };

    if skipped_unchanged {
        task.completed_bytes
            .fetch_add(expected_size, Ordering::Relaxed);
        return Ok(FileOutcome::Skipped {
            name: task.norm_name,
            bytes: expected_size,
        });
    }

    // Prepare output/staging file + reuse plan on blocking pool.
    let (output_path, idx_path) = if task.non_atomic {
        (task.dest_path.clone(), None)
    } else {
        (
            task.staging_dir.join(format!("{}.part", task.file_idx)),
            Some(task.staging_dir.join(format!("{}.idx", task.file_idx))),
        )
    };

    struct PreparedFilePlan {
        out_file: Arc<std::fs::File>,
        idx_file: Option<Arc<std::sync::Mutex<std::fs::File>>>,
        plan: Vec<ChunkSource>,
    }

    let offsets = chunk_offsets(&task.file);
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
        let non_atomic = task.non_atomic;

        tokio::task::spawn_blocking(move || -> std::result::Result<PreparedFilePlan, String> {
            if non_atomic {
                remove_stale_symlink(&out_p)
                    .map_err(|e| format!("unlink {}: {e}", out_p.display()))?;
            }
            let part_existed = out_p.exists();
            let f = OpenOptions::new()
                .create(true)
                .read(true)
                .write(true)
                .truncate(false)
                .open(&out_p)
                .map_err(|e| format!("open {}: {e}", out_p.display()))?;
            let orig_len = f
                .metadata()
                .map_err(|e| format!("stat {}: {e}", out_p.display()))?
                .len();
            f.set_len(expected_size)
                .map_err(|e| format!("set_len {}: {e}", out_p.display()))?;

            // Only use `.idx` hint when staging `.part` already existed AND `.idx` exists.
            let hint = if part_existed {
                idx_p.as_deref().and_then(load_chunk_idx)
            } else {
                None
            };

            let reuse = plan_file_reuse(&ReuseRequest {
                out: &f,
                out_len: orig_len,
                dest_path: &dest_p,
                output_path: &out_p,
                install_dir: &install_dir,
                cas: &cas,
                chunks: &chunks,
                offsets: &offsets_c,
                in_place_hint: hint.as_ref(),
            });
            copy_coalesced_runs(&reuse.sources, &f, &chunks, &offsets_c, &reuse.plan)
                .map_err(|e| format!("copy reuse {}: {e}", out_p.display()))?;

            let idx_handle = match idx_p {
                Some(p) => {
                    let idxf = OpenOptions::new()
                        .create(true)
                        .append(true)
                        .open(&p)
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
            let depot_cancel = task.depot_cancel.clone();
            let total_bytes = task.total_bytes;

            chunk_futs.push(async move {
                if depot_cancel.is_cancelled() {
                    return Err("cancelled".to_owned());
                }
                let plain = dedup
                    .get_or_fetch(depot_id, &key, &c, &fetcher, &cpu_sem, &events)
                    .await?;
                let written = plain.len() as u64;
                {
                    let _cpu = cpu_sem
                        .acquire()
                        .await
                        .map_err(|_| "cpu pool closed".to_owned())?;
                    tokio::task::spawn_blocking(move || -> std::io::Result<()> {
                        crate::planner::pwrite_all(&out_file, &plain, off)?;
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
                let _ = events
                    .send(OmegaEvent::ChunkCompleted {
                        depot_id,
                        bytes: written,
                        wire_bytes_total: fetcher.wire_bytes(),
                    })
                    .await;
                if total_bytes > 0 {
                    let _ = done;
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
    let dest_p = task.dest_path.clone();
    let non_atomic = task.non_atomic;
    let name_for_err = task.norm_name.clone();

    tokio::task::spawn_blocking(move || -> std::result::Result<(), String> {
        if let Some(expected_sha) = sha_content.as_ref() {
            let ok = verify_open_file_sha1(&out_file, expected_size, expected_sha)
                .map_err(|e| format!("verify {name_for_err}: {e}"))?;
            if !ok {
                drop(out_file);
                let _ = std::fs::remove_file(&out_p);
                if let Some(ref ip) = idx_p {
                    let _ = std::fs::remove_file(ip);
                }
                return Err(format!("assembled file '{name_for_err}' failed SHA-1 verification"));
            }
        }
        drop(out_file);
        if !non_atomic {
            replace_file(&out_p, &dest_p)
                .map_err(|e| format!("commit {name_for_err}: {e}"))?;
            if let Some(ref ip) = idx_p {
                let _ = std::fs::remove_file(ip);
            }
        }
        reconcile_executable(&dest_p, flags)
            .map_err(|e| format!("chmod {name_for_err}: {e}"))?;
        Ok(())
    })
    .await
    .map_err(|e| format!("commit task panicked: {e}"))??;

    Ok(FileOutcome::Completed {
        name: task.norm_name,
        bytes: expected_size,
    })
}

/// Helper used by tests/callers to build a manifest file list entry.
pub fn manifest_file(name: &str, size: u64) -> ManifestFile {
    ManifestFile::new(name.replace('/', "\\"), size)
}
