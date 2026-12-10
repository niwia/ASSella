//! Smart CDN chunk fetcher: replaces DepotDownloader's blind retry loop.
//!
//! Responsibilities:
//! - A dynamically resizable global concurrency gate (`Control::set_limit`),
//!   which doubles as cooperative pause (acquire blocks while paused) — no
//!   SIGSTOP-the-process hacks needed by callers.
//! - A token-bucket speed limiter (`Control::throttle`) applied while streaming.
//! - A scored server pool: weighted-load order from the directory, initial
//!   sampling of untried hosts, EWMA throughput scoring (`ewma_bps / ((1 +
//!   in_flight) * (1 + failures))`), exponential cooldown + `Retry-After`, and
//!   per-`(server, depot_id)` auth-required tracking.
//! - Structured failure taxonomy: `Cancelled`, `AuthRequired` (all hosts
//!   401/403 for this depot), `NotFound` (all hosts 404), and `Transient`.

use std::collections::HashSet;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use bytes::Bytes;
use futures_util::StreamExt;
use steamroom::depot::{ChunkId, DepotId};
use steamroom_client::download::{BoxError, ChunkFetcher};
use tokio::sync::{Mutex, Notify};
use tokio_util::sync::CancellationToken;

use crate::cdn::Server;
use crate::error::OmegaError;

// ---------------------------------------------------------------------------
// Control: pause / cancel / live limits shared with the embedding caller.
// ---------------------------------------------------------------------------

struct Bucket {
    tokens: f64,
    last: Instant,
}

/// Live job control. Cheap to clone (all `Arc` internals); the stdio worker
/// mutates it from a stdin-command thread while downloads run.
pub struct Control {
    paused: AtomicBool,
    limit: AtomicUsize,
    speed_bps: AtomicU64,
    cancel: CancellationToken,
    notify: Notify,
    active: std::sync::Mutex<usize>,
    bucket: std::sync::Mutex<Bucket>,
}

pub struct Permit {
    control: Arc<Control>,
}

impl Drop for Permit {
    fn drop(&mut self) {
        if let Ok(mut active) = self.control.active.lock() {
            *active = active.saturating_sub(1);
        }
        self.control.notify.notify_waiters();
    }
}

impl Control {
    pub fn new(limit: usize) -> Arc<Self> {
        Arc::new(Self {
            paused: AtomicBool::new(false),
            limit: AtomicUsize::new(limit.max(1)),
            speed_bps: AtomicU64::new(0),
            cancel: CancellationToken::new(),
            notify: Notify::new(),
            active: std::sync::Mutex::new(0),
            bucket: std::sync::Mutex::new(Bucket {
                tokens: 0.0,
                last: Instant::now(),
            }),
        })
    }

    pub fn cancel_token(&self) -> CancellationToken {
        self.cancel.clone()
    }

    pub fn is_cancelled(&self) -> bool {
        self.cancel.is_cancelled()
    }

    pub fn cancel(&self) {
        self.cancel.cancel();
        self.notify.notify_waiters();
    }

    pub fn set_paused(&self, paused: bool) {
        self.paused.store(paused, Ordering::SeqCst);
        self.notify.notify_waiters();
    }

    pub fn is_paused(&self) -> bool {
        self.paused.load(Ordering::SeqCst)
    }

    pub fn set_limit(&self, limit: usize) {
        self.limit.store(limit.max(1), Ordering::SeqCst);
        self.notify.notify_waiters();
    }

    pub fn limit(&self) -> usize {
        self.limit.load(Ordering::SeqCst)
    }

    pub fn active_count(&self) -> usize {
        self.active.lock().map(|g| *g).unwrap_or(0)
    }

    /// 0 = unlimited.
    pub fn set_speed_limit(&self, bps: u64) {
        self.speed_bps.store(bps, Ordering::SeqCst);
        if let Ok(mut b) = self.bucket.lock() {
            b.tokens = 0.0;
            b.last = Instant::now();
        }
        self.notify.notify_waiters();
    }

    pub fn speed_limit(&self) -> u64 {
        self.speed_bps.load(Ordering::SeqCst)
    }

    /// Block until a concurrency slot is free, the job is resumed, or the
    /// job is cancelled. The returned permit releases the slot on drop.
    pub async fn acquire(self: &Arc<Self>) -> Result<Permit, FetchError> {
        loop {
            if self.cancel.is_cancelled() {
                return Err(FetchError::Cancelled);
            }
            {
                let mut active = self
                    .active
                    .lock()
                    .map_err(|_| FetchError::Transient("concurrency gate poisoned".to_owned()))?;
                if !self.paused.load(Ordering::SeqCst) && *active < self.limit() {
                    *active += 1;
                    return Ok(Permit {
                        control: self.clone(),
                    });
                }
            }
            tokio::select! {
                biased;
                _ = self.cancel.cancelled() => return Err(FetchError::Cancelled),
                _ = self.notify.notified() => {}
                _ = tokio::time::sleep(Duration::from_millis(100)) => {}
            }
        }
    }

    /// Token-bucket throttle called per streamed piece. No-op when unlimited.
    pub async fn throttle(&self, n: usize) -> Result<(), FetchError> {
        let mut remaining = n as f64;
        if remaining <= 0.0 {
            return Ok(());
        }
        loop {
            if self.cancel.is_cancelled() {
                return Err(FetchError::Cancelled);
            }
            let rate = self.speed_bps.load(Ordering::SeqCst);
            if rate == 0 {
                return Ok(());
            }
            let wait_bytes = {
                let mut b = self
                    .bucket
                    .lock()
                    .map_err(|_| FetchError::Transient("speed bucket poisoned".to_owned()))?;
                let now = Instant::now();
                let elapsed = now.duration_since(b.last).as_secs_f64();
                b.last = now;
                // Allow a 0.25s micro-burst (minimum 64 KiB) so small chunks
                // don't stall, while keeping average throughput accurate.
                let max_burst = (rate as f64 * 0.25).max(65_536.0);
                b.tokens = (b.tokens + elapsed * rate as f64).min(max_burst);
                if b.tokens >= remaining {
                    b.tokens -= remaining;
                    return Ok(());
                }
                if b.tokens > 0.0 {
                    remaining -= b.tokens;
                    b.tokens = 0.0;
                }
                remaining
            };
            // Sleep in <= 0.5s slices so speed-limit changes / cancel wake promptly.
            let sleep = Duration::from_secs_f64((wait_bytes / rate as f64).clamp(0.001, 0.5));
            tokio::select! {
                biased;
                _ = self.cancel.cancelled() => return Err(FetchError::Cancelled),
                _ = self.notify.notified() => {}
                _ = tokio::time::sleep(sleep) => {}
            }
        }
    }
}

fn box_io(msg: &str) -> BoxError {
    std::io::Error::other(msg.to_owned()).into()
}

// ---------------------------------------------------------------------------
// Error taxonomy for chunk fetches
// ---------------------------------------------------------------------------

#[derive(Clone, Debug, thiserror::Error)]
pub enum FetchError {
    #[error("cancelled")]
    Cancelled,
    #[error("{0}")]
    AuthRequired(String),
    #[error("{0}")]
    NotFound(String),
    #[error("{0}")]
    Transient(String),
}

// ---------------------------------------------------------------------------
// Server pool with EWMA throughput scoring, cooldown, and per-depot auth marks
// ---------------------------------------------------------------------------

struct ServerState {
    server: Server,
    failures: u32,
    cooldown_until: Option<Instant>,
    in_flight: usize,
    ewma_bps: f64,
    samples: u64,
    auth_depots: HashSet<u32>,
}

struct PoolInner {
    states: Vec<ServerState>,
    cursor: usize,
    pick_counter: u64,
}

pub struct Pool {
    inner: Mutex<PoolInner>,
    control: Arc<Control>,
    len: usize,
}

enum Pick {
    Ready { idx: usize },
    Wait { duration: Duration },
    AllAuthRequired,
}

impl Pool {
    pub fn new(servers: Vec<Server>, control: Arc<Control>) -> Self {
        let len = servers.len();
        Self {
            inner: Mutex::new(PoolInner {
                states: servers
                    .into_iter()
                    .map(|server| ServerState {
                        server,
                        failures: 0,
                        cooldown_until: None,
                        in_flight: 0,
                        ewma_bps: 0.0,
                        samples: 0,
                        auth_depots: HashSet::new(),
                    })
                    .collect(),
                cursor: 0,
                pick_counter: 0,
            }),
            control,
            len,
        }
    }

    pub fn len(&self) -> usize {
        self.len
    }

    pub fn is_empty(&self) -> bool {
        self.len == 0
    }

    fn per_host_cap(&self, _eligible_n: usize) -> usize {
        let global = self.control.limit().max(1);
        // Allow fast local edge hosts to carry most of the concurrency (up to
        // 75% of global, min 8) instead of spreading small bursts across 20+
        // distant hosts with separate TLS handshakes.
        ((global * 3).div_ceil(4)).max(8)
    }

    /// Pick the best available server for `depot_id` (excluding any servers
    /// in `exclude_indices` when alternatives exist for a retry).
    async fn pick(&self, depot_id: u32, exclude: &[usize]) -> Pick {
        let mut inner = self.inner.lock().await;
        let n = inner.states.len();
        if n == 0 {
            return Pick::AllAuthRequired;
        }
        let eligible_n = inner
            .states
            .iter()
            .filter(|st| !st.auth_depots.contains(&depot_id))
            .count();
        if eligible_n == 0 {
            return Pick::AllAuthRequired;
        }

        let cap = self.per_host_cap(eligible_n);
        let now = Instant::now();
        inner.pick_counter = inner.pick_counter.wrapping_add(1);
        let start = inner.cursor;
        inner.cursor = (inner.cursor + 1) % n;

        // Concentrate initial probing on the top 4 lowest-weighted-load hosts
        // (by directory order) before spilling to higher-load / distant edges.
        let top_probe_limit = n.min(4);
        let top_measured = inner
            .states
            .iter()
            .take(top_probe_limit)
            .filter(|s| s.samples > 0 && !s.auth_depots.contains(&depot_id))
            .count();

        let mut best_non_excl: Option<(usize, f64)> = None;
        let mut best_any: Option<(usize, f64)> = None;
        let mut earliest_wait: Option<Instant> = None;

        let best_known_bps = inner
            .states
            .iter()
            .map(|s| s.ewma_bps)
            .fold(10_000_000.0_f64, f64::max);

        for offset in 0..n {
            let idx = (start + offset) % n;
            let st = &inner.states[idx];
            if st.auth_depots.contains(&depot_id) {
                continue;
            }
            if let Some(until) = st.cooldown_until {
                if until > now {
                    if earliest_wait.is_none_or(|e| until < e) {
                        earliest_wait = Some(until);
                    }
                    continue;
                }
            }
            if st.in_flight >= cap {
                continue;
            }

            // Score:
            // - Measured servers use their real EWMA throughput.
            // - Untried top-4 servers get an optimistic prior so the best local
            //   edges are sampled without interrupting already-proven hosts.
            // - Untried servers outside top-4 get a conservative prior so we
            //   only spill to distant regions when top hosts are busy or down.
            let base_bps = if st.samples > 0 && st.ewma_bps > 0.0 {
                st.ewma_bps
            } else if idx < top_probe_limit || top_measured == 0 {
                let load_penalty = 1.0 + (idx as f64) * 0.25;
                best_known_bps / load_penalty
            } else {
                best_known_bps * 0.15 / (1.0 + (idx as f64) * 0.1)
            };
            let denom = (1.0 + st.in_flight as f64 * 0.5) * (1.0 + st.failures as f64 * 2.0);
            let score = base_bps / denom;

            if best_any.is_none_or(|(_, s)| score > s) {
                best_any = Some((idx, score));
            }
            if !exclude.contains(&idx) && best_non_excl.is_none_or(|(_, s)| score > s) {
                best_non_excl = Some((idx, score));
            }
        }

        if let Some((idx, _)) = best_non_excl.or(best_any) {
            inner.states[idx].in_flight += 1;
            return Pick::Ready { idx };
        }

        match earliest_wait {
            Some(until) => Pick::Wait {
                duration: until.saturating_duration_since(now),
            },
            // All eligible hosts are currently at `per_host_cap`; wait briefly.
            None => Pick::Wait {
                duration: Duration::from_millis(25),
            },
        }
    }

    async fn server(&self, idx: usize) -> Server {
        self.inner.lock().await.states[idx].server.clone()
    }

    async fn report_success(&self, idx: usize, bps: f64) {
        let mut inner = self.inner.lock().await;
        let st = &mut inner.states[idx];
        st.in_flight = st.in_flight.saturating_sub(1);
        st.failures = 0;
        st.cooldown_until = None;
        if bps > 0.0 {
            st.samples += 1;
            st.ewma_bps = if st.ewma_bps == 0.0 {
                bps
            } else {
                st.ewma_bps * 0.8 + bps * 0.2
            };
        }
    }

    async fn report_failure(
        &self,
        idx: usize,
        depot_id: u32,
        retry_after: Option<Duration>,
        auth_required: bool,
    ) {
        let mut inner = self.inner.lock().await;
        let st = &mut inner.states[idx];
        st.in_flight = st.in_flight.saturating_sub(1);
        st.failures += 1;
        if auth_required {
            st.auth_depots.insert(depot_id);
            return;
        }
        let cooldown = retry_after.unwrap_or_else(|| {
            let secs = (2u64 << st.failures.min(4)).min(30);
            Duration::from_secs(secs)
        });
        st.cooldown_until = Some(Instant::now() + cooldown);
    }
}

/// Per-server stats snapshot (for worker `stats` reporting / debugging).
#[derive(Clone, Debug, serde::Serialize)]
pub struct ServerStats {
    pub host: String,
    pub failures: u32,
    pub in_flight: usize,
    pub ewma_bps: u64,
    pub auth_depots: Vec<u32>,
    pub cooldown_secs: f64,
}

// ---------------------------------------------------------------------------
// HTTP client construction.
// ---------------------------------------------------------------------------

/// Build the shared reqwest client. Installs the ring rustls provider
/// (steamroom is built with `rustls-no-provider`) exactly once.
#[allow(deprecated)] // ring provider has no PQ hybrids; acceptable for CDN chunk TLS
pub fn build_client(proxy: Option<&str>) -> Result<reqwest::Client, OmegaError> {
    let _ = rustls::crypto::ring::default_provider().install_default();
    let mut builder = reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(4))
        .timeout(Duration::from_secs(60))
        .tcp_keepalive(Duration::from_secs(60))
        .pool_max_idle_per_host(16)
        .user_agent("omega_factor/0.1.0");
    if let Some(p) = proxy {
        let proxy = reqwest::Proxy::all(p)
            .map_err(|e| OmegaError::Config(format!("invalid proxy '{p}': {e}")))?;
        builder = builder.proxy(proxy);
    }
    builder
        .build()
        .map_err(|e| OmegaError::Config(format!("HTTP client build failed: {e}")))
}

// ---------------------------------------------------------------------------
// SmartFetcher: scored pool + structured failure handling
// ---------------------------------------------------------------------------

enum AttemptOutcome {
    Success(Bytes, f64),
    Retryable {
        message: String,
        retry_after: Option<Duration>,
        auth_required: bool,
        not_found: bool,
    },
    Cancelled,
}

pub struct SmartFetcher {
    client: reqwest::Client,
    pool: Arc<Pool>,
    control: Arc<Control>,
    wire_bytes: Arc<AtomicU64>,
    fetched_chunks: Arc<AtomicU64>,
    retries: Arc<AtomicU64>,
}

impl SmartFetcher {
    pub fn new(
        client: reqwest::Client,
        servers: Vec<Server>,
        app_id: u32,
        control: Arc<Control>,
    ) -> Self {
        let servers: Vec<Server> = servers
            .into_iter()
            .filter(|s| s.serves_app(app_id))
            .collect();
        Self {
            client,
            pool: Arc::new(Pool::new(servers, control.clone())),
            control,
            wire_bytes: Arc::new(AtomicU64::new(0)),
            fetched_chunks: Arc::new(AtomicU64::new(0)),
            retries: Arc::new(AtomicU64::new(0)),
        }
    }

    pub fn control(&self) -> &Arc<Control> {
        &self.control
    }

    pub fn wire_bytes(&self) -> u64 {
        self.wire_bytes.load(Ordering::Relaxed)
    }

    pub fn fetched_chunks(&self) -> u64 {
        self.fetched_chunks.load(Ordering::Relaxed)
    }

    pub fn retries(&self) -> u64 {
        self.retries.load(Ordering::Relaxed)
    }

    pub async fn server_stats(&self) -> Vec<ServerStats> {
        let inner = self.pool.inner.lock().await;
        let now = Instant::now();
        inner
            .states
            .iter()
            .map(|st| ServerStats {
                host: st.server.host.clone(),
                failures: st.failures,
                in_flight: st.in_flight,
                ewma_bps: st.ewma_bps as u64,
                auth_depots: st.auth_depots.iter().copied().collect(),
                cooldown_secs: st
                    .cooldown_until
                    .map(|t| t.saturating_duration_since(now).as_secs_f64())
                    .unwrap_or(0.0),
            })
            .collect()
    }

    async fn attempt(
        &self,
        server: &Server,
        depot_id: DepotId,
        chunk_id: &ChunkId,
    ) -> AttemptOutcome {
        let started = Instant::now();
        let url = server.chunk_url(depot_id.0, &chunk_id.to_string(), "");
        let mut req = self.client.get(&url);
        if server.vhost != server.host {
            req = req.header(reqwest::header::HOST, &server.vhost);
        }
        let resp = tokio::select! {
            biased;
            _ = self.control.cancel.cancelled() => return AttemptOutcome::Cancelled,
            r = req.send() => match r {
                Ok(r) => r,
                Err(e) => return AttemptOutcome::Retryable {
                    message: format!("transport error from {}: {e}", server.host),
                    retry_after: None,
                    auth_required: false,
                    not_found: false,
                },
            }
        };
        let status = resp.status();
        if !status.is_success() {
            let retry_after = resp
                .headers()
                .get(reqwest::header::RETRY_AFTER)
                .and_then(|v| v.to_str().ok())
                .and_then(|s| s.trim().parse::<u64>().ok())
                .map(|s| Duration::from_secs(s.min(60)));
            let auth = status == reqwest::StatusCode::FORBIDDEN
                || status == reqwest::StatusCode::UNAUTHORIZED;
            let not_found = status == reqwest::StatusCode::NOT_FOUND;
            return AttemptOutcome::Retryable {
                message: format!("HTTP {} from {}", status.as_u16(), server.host),
                retry_after,
                auth_required: auth,
                not_found,
            };
        }
        let cap = resp.content_length().unwrap_or(0).min(4 * 1024 * 1024) as usize;
        let mut body: Vec<u8> = Vec::with_capacity(cap);
        let mut stream = resp.bytes_stream();
        loop {
            let piece = tokio::select! {
                biased;
                _ = self.control.cancel.cancelled() => return AttemptOutcome::Cancelled,
                p = stream.next() => p,
            };
            match piece {
                Some(Ok(bytes)) => {
                    if let Err(e) = self.control.throttle(bytes.len()).await {
                        return match e {
                            FetchError::Cancelled => AttemptOutcome::Cancelled,
                            other => AttemptOutcome::Retryable {
                                message: other.to_string(),
                                retry_after: None,
                                auth_required: false,
                                not_found: false,
                            },
                        };
                    }
                    body.extend_from_slice(&bytes);
                }
                Some(Err(e)) => {
                    return AttemptOutcome::Retryable {
                        message: format!("stream error from {}: {e}", server.host),
                        retry_after: None,
                        auth_required: false,
                        not_found: false,
                    };
                }
                None => break,
            }
        }
        let elapsed = started.elapsed().as_secs_f64().max(0.001);
        let bps = body.len() as f64 / elapsed;
        AttemptOutcome::Success(Bytes::from(body), bps)
    }

    /// Fetch raw encrypted chunk bytes using the scored pool and global
    /// concurrency gate (`Control::acquire`).
    pub async fn fetch_chunk_ex(
        &self,
        depot_id: DepotId,
        chunk_id: &ChunkId,
    ) -> Result<Bytes, FetchError> {
        let _permit = self.control.acquire().await?;

        let pool_len = self.pool.len().max(1);
        // Try at least 3 attempts on single-server pools (e.g., LanCache or
        // explicit mirror) for transient errors, up to 16 rotations on large pools.
        let max_attempts = (pool_len * 2).clamp(3, 16);
        let mut tried: Vec<usize> = Vec::new();
        let mut not_found_servers: HashSet<usize> = HashSet::new();
        let mut last_message = String::from("no CDN servers to try");

        for attempt in 0..max_attempts {
            if self.control.is_cancelled() {
                return Err(FetchError::Cancelled);
            }
            let idx = loop {
                match self.pool.pick(depot_id.0, &tried).await {
                    Pick::AllAuthRequired => {
                        return Err(FetchError::AuthRequired(format!(
                            "all CDN servers require an auth token for depot {} \
                             (tokenless mode exhausted; a session layer that mints \
                             CDN tokens is not enabled)",
                            depot_id.0
                        )));
                    }
                    Pick::Ready { idx } => break idx,
                    Pick::Wait { duration } => {
                        tokio::select! {
                            biased;
                            _ = self.control.cancel.cancelled() => return Err(FetchError::Cancelled),
                            _ = tokio::time::sleep(duration) => {}
                        }
                    }
                }
            };

            if attempt > 0 {
                self.retries.fetch_add(1, Ordering::Relaxed);
            }
            if !tried.contains(&idx) {
                tried.push(idx);
            }
            let server = self.pool.server(idx).await;
            match self.attempt(&server, depot_id, chunk_id).await {
                AttemptOutcome::Success(bytes, bps) => {
                    self.wire_bytes
                        .fetch_add(bytes.len() as u64, Ordering::Relaxed);
                    self.fetched_chunks.fetch_add(1, Ordering::Relaxed);
                    self.pool.report_success(idx, bps).await;
                    return Ok(bytes);
                }
                AttemptOutcome::Cancelled => {
                    self.pool
                        .report_failure(idx, depot_id.0, Some(Duration::from_secs(1)), false)
                        .await;
                    return Err(FetchError::Cancelled);
                }
                AttemptOutcome::Retryable {
                    message,
                    retry_after,
                    auth_required,
                    not_found,
                } => {
                    last_message = message;
                    if not_found {
                        not_found_servers.insert(idx);
                    }
                    self.pool
                        .report_failure(idx, depot_id.0, retry_after, auth_required)
                        .await;
                    if not_found && not_found_servers.len() >= pool_len {
                        return Err(FetchError::NotFound(format!(
                            "chunk {chunk_id} returned 404 on all {pool_len} server(s)"
                        )));
                    }
                    let pause_ms = 50 + ((chunk_id.0[0] as u64 + attempt as u64 * 37) % 100);
                    tokio::select! {
                        biased;
                        _ = self.control.cancel.cancelled() => return Err(FetchError::Cancelled),
                        _ = tokio::time::sleep(Duration::from_millis(pause_ms)) => {}
                    }
                }
            }
        }
        Err(FetchError::Transient(last_message))
    }
}

impl ChunkFetcher for SmartFetcher {
    async fn fetch_chunk(&self, depot_id: DepotId, chunk_id: &ChunkId) -> Result<Bytes, BoxError> {
        self.fetch_chunk_ex(depot_id, chunk_id)
            .await
            .map_err(|e| box_io(&e.to_string()))
    }
}

// ---------------------------------------------------------------------------
// Live AIMD concurrency controller (optional)
// ---------------------------------------------------------------------------

/// Spawns a lightweight background loop that adjusts `control.set_limit` using
/// AIMD based on measured wire throughput and retry rate. Stops automatically
/// when `stop` is cancelled.
pub fn spawn_aimd_controller(
    fetcher: Arc<SmartFetcher>,
    control: Arc<Control>,
    min_concurrency: usize,
    max_concurrency: usize,
    stop: CancellationToken,
) -> tokio::task::JoinHandle<()> {
    let min_n = min_concurrency.max(1);
    let max_n = max_concurrency.max(min_n);
    tokio::spawn(async move {
        let mut prev_bytes = fetcher.wire_bytes();
        let mut prev_retries = fetcher.retries();
        let mut prev_bps: Option<f64> = None;
        let mut last_tick = Instant::now();
        let tick = Duration::from_secs(3);

        let control_cancel = control.cancel_token();
        loop {
            tokio::select! {
                biased;
                _ = stop.cancelled() => break,
                _ = control_cancel.cancelled() => break,
                _ = tokio::time::sleep(tick) => {}
            }
            if control.is_paused() || control.speed_limit() > 0 {
                last_tick = Instant::now();
                prev_bytes = fetcher.wire_bytes();
                prev_retries = fetcher.retries();
                continue;
            }
            let now = Instant::now();
            let dt = now.duration_since(last_tick).as_secs_f64().max(0.5);
            last_tick = now;

            let cur_bytes = fetcher.wire_bytes();
            let cur_retries = fetcher.retries();
            let d_bytes = cur_bytes.saturating_sub(prev_bytes);
            let d_retries = cur_retries.saturating_sub(prev_retries);
            prev_bytes = cur_bytes;
            prev_retries = cur_retries;

            // Ignore idle intervals (< 256 KiB moved).
            if d_bytes < 256 * 1024 && d_retries == 0 {
                continue;
            }
            let cur_bps = d_bytes as f64 / dt;
            let cur_n = control.limit();

            let next_n = if d_retries >= 4 {
                // Error spike: multiplicative backoff.
                ((cur_n as f64 * 0.75).floor() as usize).clamp(min_n, max_n)
            } else if let Some(prev) = prev_bps {
                if cur_bps >= prev * 1.03 && d_retries == 0 {
                    (cur_n + 2).min(max_n)
                } else if cur_bps < prev * 0.85 {
                    ((cur_n as f64 * 0.85).floor() as usize).clamp(min_n, max_n)
                } else if d_retries == 0 && cur_n < max_n {
                    // Gently probe upward on stable zero-error intervals.
                    (cur_n + 1).min(max_n)
                } else {
                    cur_n
                }
            } else {
                (cur_n + 2).min(max_n)
            };

            prev_bps = Some(match prev_bps {
                Some(p) => p * 0.4 + cur_bps * 0.6,
                None => cur_bps,
            });
            if next_n != cur_n {
                control.set_limit(next_n);
            }
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn throttle_honors_slow_limit_across_large_piece() {
        let control = Control::new(4);
        // 50 KB/s limit, 100 KB piece => should take ~1.5-2.0s (not 0.5s!).
        control.set_speed_limit(50_000);
        let t0 = Instant::now();
        control.throttle(100_000).await.unwrap();
        let elapsed = t0.elapsed();
        assert!(
            elapsed >= Duration::from_millis(1200),
            "throttle returned too quickly: {elapsed:?}"
        );
    }

    #[tokio::test]
    async fn pool_prefers_faster_server_by_ewma() {
        let control = Control::new(8);
        let s_slow = Server::parse_explicit("http://slow.example:80").unwrap();
        let s_fast = Server::parse_explicit("http://fast.example:80").unwrap();
        let pool = Pool::new(vec![s_slow, s_fast], control);

        // First two picks sample both untried servers.
        let p0 = match pool.pick(480, &[]).await {
            Pick::Ready { idx } => idx,
            _ => panic!("expected ready"),
        };
        let p1 = match pool.pick(480, &[]).await {
            Pick::Ready { idx } => idx,
            _ => panic!("expected ready"),
        };
        assert_ne!(p0, p1);
        pool.report_success(p0, 500_000.0).await; // 0.5 MB/s
        pool.report_success(p1, 50_000_000.0).await; // 50 MB/s

        // Next pick with 0 in_flight should pick the fast server (`p1`).
        let best = match pool.pick(480, &[]).await {
            Pick::Ready { idx } => idx,
            _ => panic!("expected ready"),
        };
        assert_eq!(best, p1);
    }

    #[tokio::test]
    async fn pool_isolates_auth_required_per_depot() {
        let control = Control::new(4);
        let s0 = Server::parse_explicit("http://s0.example:80").unwrap();
        let s1 = Server::parse_explicit("http://s1.example:80").unwrap();
        let pool = Pool::new(vec![s0, s1], control);

        // Ban s0 for depot 100 only.
        pool.report_failure(0, 100, None, true).await;
        // Ban s1 for depot 100 -> depot 100 should now see AllAuthRequired.
        pool.report_failure(1, 100, None, true).await;
        assert!(matches!(pool.pick(100, &[]).await, Pick::AllAuthRequired));

        // Depot 200 must still be able to use both servers!
        assert!(matches!(pool.pick(200, &[]).await, Pick::Ready { .. }));
    }
}
