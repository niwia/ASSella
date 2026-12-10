//! Smart CDN chunk fetcher: replaces DepotDownloader's blind retry loop.
//!
//! Responsibilities:
//! - Dynamically resizable global concurrency gate (`Control::set_limit`) +
//!   cooperative pause (`Control::set_paused`) — no SIGSTOP hacks.
//! - Token-bucket speed limiter (`Control::throttle`) applied while streaming.
//! - Scored server pool: weighted-load order, top-4 probing, EWMA throughput &
//!   latency tracking, persisted host hints, adaptive per-attempt deadlines,
//!   exponential cooldown + `Retry-After`, and per-`(server, depot)` auth marks.
//! - Optional `TokenBroker`: on `401/403`, lazily mints a `(depot, host)` CDN
//!   token and retries the host once before rotating away.
//! - End-game hedging: when <= 2 fetches remain in flight (and no proxy is set),
//!   duplicates a straggler chunk onto a second host after 2× latency EWMA.

use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use bytes::Bytes;
use futures_util::StreamExt;
use steamroom::depot::{ChunkId, DepotId};
use steamroom_client::download::{BoxError, ChunkFetcher};
use tokio::sync::{Mutex, Notify};
use tokio_util::sync::CancellationToken;

use crate::cdn::{HostHint, Server};
use crate::error::OmegaError;
use crate::session::TokenBroker;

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
// Server pool with EWMA throughput + latency scoring, cooldown, and per-depot auth
// ---------------------------------------------------------------------------

struct ServerState {
    server: Server,
    failures: u32,
    cooldown_until: Option<Instant>,
    in_flight: usize,
    ewma_bps: f64,
    ewma_latency_ms: f64,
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
        Self::new_with_hints(servers, control, &HashMap::new())
    }

    pub fn new_with_hints(
        servers: Vec<Server>,
        control: Arc<Control>,
        hints: &HashMap<String, HostHint>,
    ) -> Self {
        let len = servers.len();
        Self {
            inner: Mutex::new(PoolInner {
                states: servers
                    .into_iter()
                    .map(|server| {
                        let hint = hints.get(&server.host);
                        let ewma_bps = hint.map(|h| h.ewma_bps).unwrap_or(0.0);
                        let ewma_latency_ms = hint.map(|h| h.ewma_latency_ms).unwrap_or(0.0);
                        ServerState {
                            server,
                            failures: 0,
                            cooldown_until: None,
                            in_flight: 0,
                            ewma_bps,
                            ewma_latency_ms,
                            samples: if ewma_bps > 0.0 { 1 } else { 0 },
                            auth_depots: HashSet::new(),
                        }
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

    pub async fn eligible_count(&self, depot_id: u32) -> usize {
        self.inner
            .lock()
            .await
            .states
            .iter()
            .filter(|st| !st.auth_depots.contains(&depot_id))
            .count()
    }

    pub async fn export_hints(&self) -> HashMap<String, HostHint> {
        let inner = self.inner.lock().await;
        let mut out = HashMap::new();
        for st in &inner.states {
            if st.samples > 0 && st.ewma_bps > 0.0 {
                out.insert(
                    st.server.host.clone(),
                    HostHint {
                        ewma_bps: st.ewma_bps,
                        ewma_latency_ms: st.ewma_latency_ms,
                    },
                );
            }
        }
        out
    }

    fn per_host_cap(&self, _eligible_n: usize) -> usize {
        let global = self.control.limit().max(1);
        ((global * 3).div_ceil(4)).max(8)
    }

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
            None => Pick::Wait {
                duration: Duration::from_millis(25),
            },
        }
    }

    /// Pick a second distinct host for end-game hedging without failing if none
    /// is immediately ready.
    async fn pick_hedge_peer(&self, depot_id: u32, primary_idx: usize) -> Option<usize> {
        let mut inner = self.inner.lock().await;
        let n = inner.states.len();
        let now = Instant::now();
        let cap = self.per_host_cap(n);
        let mut best: Option<(usize, f64)> = None;
        for (idx, st) in inner.states.iter().enumerate() {
            if idx == primary_idx || st.auth_depots.contains(&depot_id) {
                continue;
            }
            if st.cooldown_until.is_some_and(|u| u > now) || st.in_flight >= cap {
                continue;
            }
            let base = if st.samples > 0 && st.ewma_bps > 0.0 {
                st.ewma_bps
            } else {
                5_000_000.0 / (1.0 + idx as f64 * 0.25)
            };
            let score =
                base / ((1.0 + st.in_flight as f64 * 0.5) * (1.0 + st.failures as f64 * 2.0));
            if best.is_none_or(|(_, s)| score > s) {
                best = Some((idx, score));
            }
        }
        if let Some((idx, _)) = best {
            inner.states[idx].in_flight += 1;
            Some(idx)
        } else {
            None
        }
    }

    async fn server(&self, idx: usize) -> Server {
        self.inner.lock().await.states[idx].server.clone()
    }

    async fn attempt_deadline(&self, idx: usize) -> Duration {
        let inner = self.inner.lock().await;
        let lat = inner.states[idx].ewma_latency_ms;
        if lat > 0.0 {
            Duration::from_millis((lat * 4.0).clamp(4_000.0, 60_000.0) as u64)
        } else if self.len <= 1 {
            // Single-host pools (e.g. LanCache) have nowhere to rotate, so
            // tolerate slower initial links before timing out.
            Duration::from_secs(30)
        } else {
            Duration::from_secs(15)
        }
    }

    async fn hedge_delay(&self, idx: usize) -> Duration {
        let inner = self.inner.lock().await;
        let lat = inner.states[idx].ewma_latency_ms;
        if lat > 0.0 {
            Duration::from_millis((lat * 2.0).clamp(1_000.0, 10_000.0) as u64)
        } else {
            Duration::from_millis(1_500)
        }
    }

    async fn release_neutral(&self, idx: usize) {
        let mut inner = self.inner.lock().await;
        let st = &mut inner.states[idx];
        st.in_flight = st.in_flight.saturating_sub(1);
    }

    /// Record a latency sample without success/failure bookkeeping (used
    /// for attempt-deadline expiries so slow hosts learn longer deadlines).
    async fn record_latency(&self, idx: usize, latency_ms: f64) {
        if latency_ms <= 0.0 {
            return;
        }
        let mut inner = self.inner.lock().await;
        let st = &mut inner.states[idx];
        st.ewma_latency_ms = if st.ewma_latency_ms == 0.0 {
            latency_ms
        } else {
            st.ewma_latency_ms * 0.8 + latency_ms * 0.2
        };
    }

    async fn report_success(&self, idx: usize, bps: f64, latency_ms: f64) {
        let mut inner = self.inner.lock().await;
        let st = &mut inner.states[idx];
        st.in_flight = st.in_flight.saturating_sub(1);
        st.failures = 0;
        st.cooldown_until = None;
        st.samples += 1;
        if bps > 0.0 {
            st.ewma_bps = if st.ewma_bps == 0.0 {
                bps
            } else {
                st.ewma_bps * 0.8 + bps * 0.2
            };
        }
        if latency_ms > 0.0 {
            st.ewma_latency_ms = if st.ewma_latency_ms == 0.0 {
                latency_ms
            } else {
                st.ewma_latency_ms * 0.8 + latency_ms * 0.2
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
    pub ewma_latency_ms: u64,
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
    // NOTE: no client-wide total timeout. Attempt deadlines govern chunk
    // requests, and a total cap here would kill legitimate large chunks
    // under a low speed limit (body is throttled after headers arrive).
    let mut builder = reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(4))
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
// SmartFetcher: scored pool + adaptive timeouts + token broker + hedging
// ---------------------------------------------------------------------------

enum AttemptOutcome {
    Success {
        bytes: Bytes,
        bps: f64,
        latency_ms: f64,
    },
    Retryable {
        message: String,
        retry_after: Option<Duration>,
        auth_required: bool,
        not_found: bool,
        /// True when an attempt deadline expired (headers or body). The
        /// elapsed time is fed back as a latency sample so the *next*
        /// attempt on this host gets a longer deadline instead of the
        /// same untried-host default — otherwise slow links can never
        /// learn their way past the initial deadline.
        timed_out: bool,
        latency_ms: f64,
    },
    Cancelled,
}

pub struct SmartFetcher {
    client: reqwest::Client,
    pool: Arc<Pool>,
    control: Arc<Control>,
    app_id: u32,
    allow_hedging: bool,
    token_broker: Option<Arc<dyn TokenBroker>>,
    tokens: Mutex<HashMap<(u32, String), String>>,
    wire_bytes: Arc<AtomicU64>,
    fetched_chunks: Arc<AtomicU64>,
    retries: Arc<AtomicU64>,
    /// Concurrent hedged duplicate requests currently in flight (cap 2).
    hedge_inflight: Arc<AtomicUsize>,
}

impl SmartFetcher {
    pub fn new(
        client: reqwest::Client,
        servers: Vec<Server>,
        app_id: u32,
        control: Arc<Control>,
    ) -> Self {
        Self::new_configured(client, servers, app_id, control, HashMap::new(), None, true)
    }

    pub fn new_configured(
        client: reqwest::Client,
        servers: Vec<Server>,
        app_id: u32,
        control: Arc<Control>,
        hints: HashMap<String, HostHint>,
        token_broker: Option<Arc<dyn TokenBroker>>,
        allow_hedging: bool,
    ) -> Self {
        let servers: Vec<Server> = servers
            .into_iter()
            .filter(|s| s.serves_app(app_id))
            .collect();
        Self {
            client,
            pool: Arc::new(Pool::new_with_hints(servers, control.clone(), &hints)),
            control,
            app_id,
            allow_hedging,
            token_broker,
            tokens: Mutex::new(HashMap::new()),
            wire_bytes: Arc::new(AtomicU64::new(0)),
            fetched_chunks: Arc::new(AtomicU64::new(0)),
            retries: Arc::new(AtomicU64::new(0)),
            hedge_inflight: Arc::new(AtomicUsize::new(0)),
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

    pub async fn export_hints(&self) -> HashMap<String, HostHint> {
        self.pool.export_hints().await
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
                ewma_latency_ms: st.ewma_latency_ms as u64,
                auth_depots: st.auth_depots.iter().copied().collect(),
                cooldown_secs: st
                    .cooldown_until
                    .map(|t| t.saturating_duration_since(now).as_secs_f64())
                    .unwrap_or(0.0),
            })
            .collect()
    }

    async fn cached_token(&self, depot_id: u32, host: &str) -> String {
        self.tokens
            .lock()
            .await
            .get(&(depot_id, host.to_owned()))
            .cloned()
            .unwrap_or_default()
    }

    async fn attempt(
        &self,
        server: &Server,
        depot_id: DepotId,
        chunk_id: &ChunkId,
        token_suffix: &str,
        deadline: Duration,
    ) -> AttemptOutcome {
        let started = Instant::now();
        let url = server.chunk_url(depot_id.0, &chunk_id.to_string(), token_suffix);
        let mut req = self.client.get(&url);
        if server.vhost != server.host {
            req = req.header(reqwest::header::HOST, &server.vhost);
        }

        let resp = tokio::select! {
            biased;
            _ = self.control.cancel.cancelled() => return AttemptOutcome::Cancelled,
            r = tokio::time::timeout(deadline, req.send()) => match r {
                Ok(Ok(r)) => r,
                Ok(Err(e)) => return AttemptOutcome::Retryable {
                    // without_url(): reqwest embeds the full request URL in
                    // its Display, which would leak ?__token__=… into logs.
                    message: format!("transport error from {}: {}", server.host, e.without_url()),
                    retry_after: None,
                    auth_required: false,
                    not_found: false,
                    timed_out: false,
                    latency_ms: 0.0,
                },
                Err(_) => return AttemptOutcome::Retryable {
                    message: format!("header deadline ({:.1}s) expired on {}", deadline.as_secs_f64(), server.host),
                    retry_after: None,
                    auth_required: false,
                    not_found: false,
                    timed_out: true,
                    latency_ms: deadline.as_secs_f64() * 1000.0,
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
                timed_out: false,
                latency_ms: 0.0,
            };
        }

        let cap = resp.content_length().unwrap_or(0).min(4 * 1024 * 1024) as usize;
        let mut body: Vec<u8> = Vec::with_capacity(cap);
        let mut stream = resp.bytes_stream();
        loop {
            let remaining_deadline = deadline.saturating_sub(started.elapsed());
            if remaining_deadline.is_zero() && self.control.speed_limit() == 0 {
                return AttemptOutcome::Retryable {
                    message: format!("body deadline expired on {}", server.host),
                    retry_after: None,
                    auth_required: false,
                    not_found: false,
                    timed_out: true,
                    latency_ms: started.elapsed().as_secs_f64() * 1000.0,
                };
            }
            let piece_timeout = if self.control.speed_limit() == 0 {
                remaining_deadline
            } else {
                Duration::from_secs(60)
            };
            let piece = tokio::select! {
                biased;
                _ = self.control.cancel.cancelled() => return AttemptOutcome::Cancelled,
                p = tokio::time::timeout(piece_timeout, stream.next()) => match p {
                    Ok(item) => item,
                    Err(_) => return AttemptOutcome::Retryable {
                        message: format!("stream stalled on {}", server.host),
                        retry_after: None,
                        auth_required: false,
                        not_found: false,
                        timed_out: true,
                        latency_ms: started.elapsed().as_secs_f64() * 1000.0,
                    },
                }
            };
            match piece {
                Some(Ok(bytes)) => {
                    // Receive-time wire accounting: bytes counts the moment
                    // they arrive, so failed attempts and dropped hedge
                    // losers are honestly included in wire totals.
                    self.wire_bytes
                        .fetch_add(bytes.len() as u64, Ordering::Relaxed);
                    if let Err(e) = self.control.throttle(bytes.len()).await {
                        return match e {
                            FetchError::Cancelled => AttemptOutcome::Cancelled,
                            other => AttemptOutcome::Retryable {
                                message: other.to_string(),
                                retry_after: None,
                                auth_required: false,
                                not_found: false,
                                timed_out: false,
                                latency_ms: 0.0,
                            },
                        };
                    }
                    body.extend_from_slice(&bytes);
                }
                Some(Err(e)) => {
                    return AttemptOutcome::Retryable {
                        message: format!("stream error from {}: {}", server.host, e.without_url()),
                        retry_after: None,
                        auth_required: false,
                        not_found: false,
                        timed_out: false,
                        latency_ms: 0.0,
                    };
                }
                None => break,
            }
        }

        let elapsed = started.elapsed();
        let latency_ms = elapsed.as_secs_f64() * 1000.0;
        let bps = body.len() as f64 / elapsed.as_secs_f64().max(0.001);
        AttemptOutcome::Success {
            bytes: Bytes::from(body),
            bps,
            latency_ms,
        }
    }

    /// Try to take one of the (max 2) global hedge slots. Hedging is gated
    /// by *slot availability*, not total concurrency: a slow chunk may be
    /// duplicated whenever a slot is free, even mid-download at high
    /// limits, while total duplicate traffic stays bounded.
    fn try_acquire_hedge_slot(&self) -> bool {
        if self.hedge_inflight.fetch_add(1, Ordering::SeqCst) < 2 {
            true
        } else {
            self.hedge_inflight.fetch_sub(1, Ordering::SeqCst);
            false
        }
    }

    fn release_hedge_slot(&self) {
        let _ = self
            .hedge_inflight
            .try_update(Ordering::SeqCst, Ordering::SeqCst, |v| {
                Some(v.saturating_sub(1))
            });
    }

    async fn attempt_with_optional_hedge(
        &self,
        idx1: usize,
        depot_id: DepotId,
        chunk_id: &ChunkId,
    ) -> (usize, AttemptOutcome) {
        let server1 = self.pool.server(idx1).await;
        let tok1 = self.cached_token(depot_id.0, &server1.vhost).await;
        let deadline1 = self.pool.attempt_deadline(idx1).await;

        // NOTE: the hedge slot is only taken after the hedge delay actually
        // fires (below), not up front — taking it eagerly lets fast chunks
        // that complete within the delay starve genuinely slow ones.
        let can_hedge = self.allow_hedging
            && self.control.speed_limit() == 0
            && self.pool.eligible_count(depot_id.0).await >= 2;

        if !can_hedge {
            let outcome = self
                .attempt(&server1, depot_id, chunk_id, &tok1, deadline1)
                .await;
            return (idx1, outcome);
        }

        let hedge_delay = self.pool.hedge_delay(idx1).await;
        let fut1 = self.attempt(&server1, depot_id, chunk_id, &tok1, deadline1);
        tokio::pin!(fut1);

        tokio::select! {
            biased;
            res1 = &mut fut1 => return (idx1, res1),
            _ = tokio::time::sleep(hedge_delay) => {}
        }

        // Primary is genuinely straggling: now compete for a hedge slot.
        if !self.try_acquire_hedge_slot() {
            let res = fut1.await;
            return (idx1, res);
        }
        // Hedge slot held from here; every exit path below releases it.

        let Some(idx2) = self.pool.pick_hedge_peer(depot_id.0, idx1).await else {
            let res = fut1.await;
            self.release_hedge_slot();
            return (idx1, res);
        };

        let server2 = self.pool.server(idx2).await;
        let tok2 = self.cached_token(depot_id.0, &server2.vhost).await;
        let deadline2 = self.pool.attempt_deadline(idx2).await;
        let fut2 = self.attempt(&server2, depot_id, chunk_id, &tok2, deadline2);
        tokio::pin!(fut2);

        let result = tokio::select! {
            res1 = &mut fut1 => {
                self.pool.release_neutral(idx2).await;
                (idx1, res1)
            }
            res2 = &mut fut2 => {
                self.pool.release_neutral(idx1).await;
                (idx2, res2)
            }
        };
        self.release_hedge_slot();
        result
    }

    /// Fetch raw encrypted chunk bytes using the scored pool, adaptive timeouts,
    /// lazy token minting on 401/403, and end-game hedging.
    pub async fn fetch_chunk_ex(
        &self,
        depot_id: DepotId,
        chunk_id: &ChunkId,
    ) -> Result<Bytes, FetchError> {
        let _permit = self.control.acquire().await?;

        let pool_len = self.pool.len().max(1);
        let max_attempts = (pool_len * 2).clamp(3, 16);
        let mut tried: Vec<usize> = Vec::new();
        let mut minted_for_host: HashSet<String> = HashSet::new();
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
                            "all CDN servers require an auth token for depot {}",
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

            let (used_idx, outcome) = self
                .attempt_with_optional_hedge(idx, depot_id, chunk_id)
                .await;

            match outcome {
                AttemptOutcome::Success {
                    bytes,
                    bps,
                    latency_ms,
                } => {
                    // wire_bytes counted at receive time inside attempt().
                    self.fetched_chunks.fetch_add(1, Ordering::Relaxed);
                    self.pool.report_success(used_idx, bps, latency_ms).await;
                    return Ok(bytes);
                }
                AttemptOutcome::Cancelled => {
                    self.pool
                        .report_failure(used_idx, depot_id.0, Some(Duration::from_secs(1)), false)
                        .await;
                    return Err(FetchError::Cancelled);
                }
                AttemptOutcome::Retryable {
                    message,
                    retry_after,
                    auth_required,
                    not_found,
                    timed_out,
                    latency_ms,
                } => {
                    last_message = message;
                    if timed_out && latency_ms > 0.0 {
                        self.pool.record_latency(used_idx, latency_ms).await;
                    }
                    if auth_required {
                        if let Some(ref broker) = self.token_broker {
                            let server = self.pool.server(used_idx).await;
                            if !minted_for_host.contains(&server.vhost) {
                                minted_for_host.insert(server.vhost.clone());
                                if let Ok(Some(suffix)) = broker
                                    .get_token(self.app_id, depot_id.0, &server.vhost)
                                    .await
                                {
                                    if !suffix.is_empty() {
                                        self.tokens.lock().await.insert(
                                            (depot_id.0, server.vhost.clone()),
                                            suffix.clone(),
                                        );
                                        // Retry the same host immediately once with the fresh token.
                                        self.retries.fetch_add(1, Ordering::Relaxed);
                                        let dl = self.pool.attempt_deadline(used_idx).await;
                                        match self
                                            .attempt(&server, depot_id, chunk_id, &suffix, dl)
                                            .await
                                        {
                                            AttemptOutcome::Success {
                                                bytes,
                                                bps,
                                                latency_ms,
                                            } => {
                                                self.fetched_chunks.fetch_add(1, Ordering::Relaxed);
                                                self.pool
                                                    .report_success(used_idx, bps, latency_ms)
                                                    .await;
                                                return Ok(bytes);
                                            }
                                            AttemptOutcome::Cancelled => {
                                                self.pool
                                                    .report_failure(
                                                        used_idx,
                                                        depot_id.0,
                                                        Some(Duration::from_secs(1)),
                                                        false,
                                                    )
                                                    .await;
                                                return Err(FetchError::Cancelled);
                                            }
                                            AttemptOutcome::Retryable {
                                                message: m2,
                                                retry_after: ra2,
                                                auth_required: auth2,
                                                not_found: nf2,
                                                timed_out: to2,
                                                latency_ms: lat2,
                                            } => {
                                                last_message = m2;
                                                if to2 && lat2 > 0.0 {
                                                    self.pool.record_latency(used_idx, lat2).await;
                                                }
                                                if nf2 {
                                                    not_found_servers.insert(used_idx);
                                                }
                                                self.pool
                                                    .report_failure(
                                                        used_idx, depot_id.0, ra2, auth2,
                                                    )
                                                    .await;
                                                continue;
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }

                    if not_found {
                        not_found_servers.insert(used_idx);
                    }
                    self.pool
                        .report_failure(used_idx, depot_id.0, retry_after, auth_required)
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

            if d_bytes < 256 * 1024 && d_retries == 0 {
                continue;
            }
            let cur_bps = d_bytes as f64 / dt;
            let cur_n = control.limit();

            let next_n = if d_retries >= 4 {
                ((cur_n as f64 * 0.75).floor() as usize).clamp(min_n, max_n)
            } else if let Some(prev) = prev_bps {
                if cur_bps >= prev * 1.03 && d_retries == 0 {
                    (cur_n + 2).min(max_n)
                } else if cur_bps < prev * 0.85 {
                    ((cur_n as f64 * 0.85).floor() as usize).clamp(min_n, max_n)
                } else if d_retries == 0 && cur_n < max_n {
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

        let p0 = match pool.pick(480, &[]).await {
            Pick::Ready { idx } => idx,
            _ => panic!("expected ready"),
        };
        let p1 = match pool.pick(480, &[]).await {
            Pick::Ready { idx } => idx,
            _ => panic!("expected ready"),
        };
        assert_ne!(p0, p1);
        pool.report_success(p0, 500_000.0, 200.0).await;
        pool.report_success(p1, 50_000_000.0, 20.0).await;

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

        pool.report_failure(0, 100, None, true).await;
        pool.report_failure(1, 100, None, true).await;
        assert!(matches!(pool.pick(100, &[]).await, Pick::AllAuthRequired));
        assert!(matches!(pool.pick(200, &[]).await, Pick::Ready { .. }));
    }

    #[tokio::test]
    async fn pool_computes_adaptive_deadline_from_latency_ewma() {
        let control = Control::new(4);
        let s0 = Server::parse_explicit("http://s0.example:80").unwrap();
        let single = Pool::new(vec![s0.clone()], control.clone());
        assert_eq!(single.attempt_deadline(0).await, Duration::from_secs(30));

        let s1 = Server::parse_explicit("http://s1.example:80").unwrap();
        let pool = Pool::new(vec![s0, s1], control);
        assert_eq!(pool.attempt_deadline(0).await, Duration::from_secs(15));
        let idx = match pool.pick(480, &[]).await {
            Pick::Ready { idx } => idx,
            _ => panic!("ready"),
        };
        pool.report_success(idx, 10_000_000.0, 1_500.0).await;
        assert_eq!(
            pool.attempt_deadline(idx).await,
            Duration::from_millis(6_000)
        );
        assert_eq!(pool.hedge_delay(idx).await, Duration::from_millis(3_000));
    }

    #[tokio::test]
    async fn pool_records_timeout_latency_for_deadline() {
        // A deadline expiry must teach the pool a latency sample, otherwise
        // slow-link hosts stay pinned at the untried 15s deadline forever.
        let control = Control::new(4);
        let s0 = Server::parse_explicit("http://s0.example:80").unwrap();
        let s1 = Server::parse_explicit("http://s1.example:80").unwrap();
        let pool = Pool::new(vec![s0, s1], control);
        assert_eq!(pool.attempt_deadline(0).await, Duration::from_secs(15));
        pool.record_latency(0, 15_000.0).await;
        // 4x the learned 15s latency, clamped to the 60s ceiling.
        assert_eq!(pool.attempt_deadline(0).await, Duration::from_secs(60));
    }
}
